"""Safehouse EPC+ — standalone Streamlit WiseWatt batch page.
Place at pages/6_WiseWatt_Batch_Download.py.
Requires WISEWATT_API_KEY and WISEWATT_API_URL in .streamlit/secrets.toml.
"""
import io
import tempfile
import zipfile
import queue
from types import SimpleNamespace
from concurrent.futures import wait, FIRST_COMPLETED
import streamlit as st
import calendar
import hashlib
import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, date, timedelta, timezone
from pathlib import Path

import pandas as pd
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

FUEL = ('electricity', 'gas')
TLS = threading.local()


def clean(x):
    return '' if pd.isna(x) else str(x).strip()


def slug(s):
    return re.sub(r'[^A-Za-z0-9]+', '_', s).strip('_')[:120] or 'unknown'


def normal(s):
    return re.sub(r'\s+', ' ', clean(s)).casefold()


def column(df, *names):
    cols = {re.sub(r'[^a-z0-9]', '', str(c).lower()): c for c in df.columns}
    for name in names:
        found = cols.get(re.sub(r'[^a-z0-9]', '', name.lower()))
        if found:
            return found
    return None


def read_properties(path):
    p = Path(path)
    df = pd.read_excel(p, dtype=str) if p.suffix.lower() in ('.xlsx', '.xlsm') else pd.read_csv(p, dtype=str)
    ac = column(df, 'Address', 'Full Address')
    if not ac:
        raise ValueError('Input must contain an Address column')
    pc = column(df, 'Property Identifier', 'Property ID', 'PropertyID', 'UPRN')
    seen = set()
    result = []
    for _, row in df.iterrows():
        address = clean(row[ac])
        if not address or normal(address) in seen:
            continue
        seen.add(normal(address))
        # Stable deterministic ID when source has no property identifier.
        pid = clean(row[pc]) if pc else ''
        if not pid:
            pid = 'ADDR_' + hashlib.sha256(normal(address).encode()).hexdigest()[:10].upper()
        result.append({'address': address, 'property_id': pid})
    return result


def address_parts(address):
    m = re.search(r'\b([A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2})\s*$', address, re.I)
    if not m:
        raise ValueError(f'UK postcode missing from address: {address}')
    raw = m.group(1).upper().replace(' ', '')
    postcode = raw[:-3] + ' ' + raw[-3:]
    street = address[:m.start()].strip(' ,')
    # Accept both "36, Mark Street" and "36 Mark Street".
    # Exclude town/locality from the street identifier.
    first_line = street.split(',')[0].strip()
    number_only = re.fullmatch(r'(\d+[A-Za-z]?)', first_line)
    if number_only and ',' in street:
        segments = [x.strip() for x in street.split(',') if x.strip()]
        if len(segments) > 1:
            first_line = segments[0] + ' ' + segments[1]
    first_line = re.sub(r'^(\d+[A-Za-z]?)\s*,\s*', r'\1 ', first_line)
    first_line = re.sub(r'\s+', ' ', first_line).strip()
    return postcode, first_line, street


def twelve_months_before(day):
    y, m = day.year - 1, day.month
    return date(y, m, min(day.day, calendar.monthrange(y, m)[1]))


def iso(day):
    return day.isoformat() + 'T00:00:00Z'


def month_windows(start, end):
    cur = start
    while cur < end:
        y, m = cur.year, cur.month
        next_month = date(y + (m == 12), 1 if m == 12 else m + 1, 1)
        stop = min(end, next_month)
        yield cur, stop
        cur = stop


def session():
    s = requests.Session()
    # Retry GETs automatically; POST retries are handled only for safe history requests.
    retry = Retry(total=4, backoff_factor=1, status_forcelist=[429, 500, 502, 503, 504],
                  allowed_methods=frozenset(['GET']), respect_retry_after_header=True)
    s.mount('https://', HTTPAdapter(max_retries=retry))
    return s


class API:
    def __init__(self, url, key, timeout=30, emit=None):
        self.base = url.rstrip('/')
        self.timeout = timeout
        self.emit = emit or (lambda *args: None)
        self.s = session()
        token = key if key.lower().startswith('bearer ') else 'Bearer ' + key
        self.headers = {'wisewatt-api-key-token': token, 'Accept': 'application/json', 'Content-Type': 'application/json'}

    def call(self, method, path, **kwargs):
        self.emit(f'{method} {path}')
        r = self.s.request(method, self.base + path, headers=self.headers, timeout=self.timeout, **kwargs)
        try:
            data = r.json()
        except ValueError:
            data = {'raw': r.text[:500]}
        if not r.ok or (isinstance(data, dict) and data.get('errorCode')):
            raise RuntimeError(f'{method} {path}: HTTP {r.status_code}: {str(data)[:350]}')
        return r.status_code, data

    def inventory(self, postcode, identifier, fuel):
        _, data = self.call('POST', '/inventory/manual', json={
            'postCode': postcode, 'addressIdentifier': identifier, 'meterType': fuel})
        return data

    def consent(self, key):
        _, data = self.call('GET', f'/consent/{key}')
        return data

    def create_consent(self, mpan, device_id, move_in):
        _, data = self.call('POST', '/consent/manual', json={
            'mpan': mpan, 'deviceId': device_id, 'moveInDate': move_in.isoformat()})
        return data

    def activate(self, key):
        return self.call('PUT', f'/consent/{key}')

    def start_history(self, key, fuel, start, end):
        _, data = self.call('POST', '/history', json={
            'consentKey': key, 'meterType': fuel, 'dataType': 'activeImport',
            'startDateTime': iso(start), 'endDateTime': iso(end)})
        history_key = data.get('historyKey') if isinstance(data, dict) else None
        if not history_key:
            raise RuntimeError(f'Missing historyKey: {data}')
        return history_key

    def poll_history(self, history_key, fuel, polls, delay):
        field = 'activeImportElec' if fuel == 'electricity' else 'activeImportGas'
        for _ in range(polls):
            status, data = self.call('GET', f'/history/{history_key}')
            if status == 202:
                time.sleep(delay)
                continue
            rows = data.get(field) if isinstance(data, dict) else None
            if not isinstance(rows, list):
                raise RuntimeError(f'History {history_key}: missing {field}: {str(data)[:200]}')
            return rows
        raise TimeoutError(f'History {history_key} still processing; rerun with --resume')


def write_json(path, data):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, indent=2, default=str), encoding='utf-8')
    tmp.replace(path)


def process(prop, args, key, emit=None):
    emit = emit or (lambda *args: None)
    def update(stage):
        emit(prop['property_id'], stage)
    update('Starting property')
    address, pid = prop['address'], prop['property_id']
    stem = f'{slug(pid)}__{slug(address)}'
    out = Path(args.output)
    state_path = out / 'state' / f'{stem}.json'
    file_path = out / 'properties' / f'{stem}.csv'
    for sub in ('state', 'chunks', 'properties'):
        (out / sub).mkdir(parents=True, exist_ok=True)
    state = json.loads(state_path.read_text(encoding='utf-8')) if args.resume and state_path.exists() else {}
    result = {'property_id': pid, 'address': address, 'file': str(file_path), 'status': '', 'electricity_rows': 0, 'gas_rows': 0, 'errors': ''}
    if args.resume and state.get('completed') and file_path.exists():
        update('Skipped: already completed')
        result.update(status='skipped_completed')
        return result
    try:
        postcode, short_id, full_id = address_parts(address)
        identifier = full_id if args.address_mode == 'full' else short_id
        if not args.live:
            update('Preview only')
            result.update(status='dry_run', lookup_postcode=postcode, lookup_identifier=identifier)
            return result
        api = API(args.url, key, timeout=args.timeout, emit=update)
        inventory = state.get('inventory', {})
        for fuel in FUEL:
            if fuel not in inventory:
                try:
                    inventory[fuel] = api.inventory(postcode, identifier, fuel)
                except Exception as e:
                    inventory[fuel] = {'error': str(e)}
                state['inventory'] = inventory
                write_json(state_path, state)
        elec = inventory.get('electricity', {})
        device = elec.get('device', {}) if isinstance(elec, dict) else {}
        mpan = clean(device.get('importMpxn'))
        if not re.fullmatch(r'\d{13}', mpan):
            raise ValueError(f'No valid 13-digit electricity MPAN from inventory: {str(elec)[:250]}')
        consent_key = state.get('consent_key')
        if not consent_key:
            created = api.create_consent(mpan, args.test_device_id, date.fromisoformat(args.move_in))
            consent_key = created.get('consentKey')
            if not consent_key:
                raise ValueError(f'Missing consentKey in create response: {created}')
            state.update(consent_key=consent_key, consent_created_at=datetime.now(timezone.utc).isoformat(),
                         placeholder_device_id=args.test_device_id, placeholder_move_in=args.move_in,
                         consent_create_response=created)
            write_json(state_path, state)
        details = api.consent(consent_key)
        if str(details.get('consentStatus', '')).lower() != 'active':
            # May have already been activated; inspect before retrying to avoid duplicate writes.
            api.activate(consent_key)
            details = api.consent(consent_key)
        if str(details.get('consentStatus', '')).lower() != 'active':
            raise RuntimeError(f'Consent is not Active: {details.get("consentStatus")}')
        state['consent_status'] = details.get('consentStatus')
        write_json(state_path, state)
        # Use actual creation date, not hardcoded today's date on resume.
        created_at = state.get('consent_created_at')
        if not created_at:
            raise RuntimeError('Cannot establish consent creation date from checkpoint')
        consent_day = datetime.fromisoformat(created_at).date()
        earliest = max(twelve_months_before(consent_day), date.fromisoformat(args.move_in))
        # End is exclusive. Default: through today, including current partial day.
        end = date.fromisoformat(args.end) if args.end else datetime.now(timezone.utc).date() + timedelta(days=1)
        if earliest >= end:
            raise ValueError(f'No permitted period: {earliest} >= {end}')
        state['requested_window'] = {'start': earliest.isoformat(), 'end_exclusive': end.isoformat()}
        write_json(state_path, state)
        history_state = state.setdefault('history', {})
        errors = []
        all_rows = []
        for fuel in FUEL:
            for start, finish in month_windows(earliest, end):
                update(f'{fuel}: {start} to {finish}')
                tag = f'{fuel}:{start}:{finish}'
                record = history_state.setdefault(tag, {})
                cache = out / 'chunks' / f'{stem}__{fuel}__{start}__{finish}.json'
                try:
                    if cache.exists():
                        readings = json.loads(cache.read_text(encoding='utf-8'))
                    else:
                        hkey = record.get('history_key')
                        if not hkey:
                            hkey = api.start_history(consent_key, fuel, start, finish)
                            record['history_key'] = hkey
                            write_json(state_path, state)
                        readings = api.poll_history(hkey, fuel, args.polls, args.poll_delay)
                        write_json(cache, readings)
                    record['rows'] = len(readings)
                    record['complete'] = True
                    write_json(state_path, state)
                    for row in readings:
                        if isinstance(row, dict):
                            all_rows.append({'property_id': pid, 'address': address, 'fuel': fuel, **row})
                except Exception as e:
                    update(f'ERROR {tag}: {str(e)[:130]}')
                    errors.append(f'{tag}: {e}')
                    record['error'] = str(e)
                    write_json(state_path, state)
        if all_rows:
            df = pd.json_normalize(all_rows)
            time_col = column(df, 'timeStamp', 'timestamp')
            if time_col:
                ts = pd.to_datetime(df[time_col], utc=True, errors='coerce')
                df['interval_end_utc'] = ts
                df['interval_start_utc'] = ts - pd.Timedelta(minutes=30)
                # API returns interval-end stamps; keep only the requested intervals.
                left = pd.Timestamp(earliest, tz='UTC')
                right = pd.Timestamp(end, tz='UTC')
                df = df[(df['interval_start_utc'] >= left) & (df['interval_start_utc'] < right)]
                df = df.drop_duplicates(subset=['fuel', 'interval_start_utc']).sort_values(['interval_start_utc', 'fuel'])
            val_col = column(df, 'primaryValue')
            if val_col:
                values = pd.to_numeric(df[val_col], errors='coerce')
                df['consumption_kwh_electricity'] = (values / 1000).where(df.fuel == 'electricity')
                df['consumption_m3_gas'] = values.where(df.fuel == 'gas')
            df.to_csv(file_path, index=False)
            for fuel in FUEL:
                result[f'{fuel}_rows'] = int((df.fuel == fuel).sum())
        state['completed'] = not errors and bool(all_rows)
        write_json(state_path, state)
        result['status'] = 'partial' if errors else ('complete' if all_rows else 'no_data')
        result['errors'] = ' | '.join(errors)
        result['start'] = earliest.isoformat()
        result['end_exclusive'] = end.isoformat()
        return result
    except Exception as e:
        update(f'FAILED: {str(e)[:130]}')
        result['status'] = 'failed'
        result['errors'] = str(e)
        return result



st.set_page_config(page_title="WiseWatt batch", page_icon="⚡", layout="wide")
st.title("⚡ WiseWatt batch history")
st.caption("Pre-production | API credentials and URL read only from Streamlit secrets")

with st.sidebar:
    st.header("Batch configuration")
    upload = st.file_uploader("Property CSV / Excel", type=["csv", "xlsx", "xlsm"])
    live = st.radio("Mode", ["Preview (no API calls)", "Live API"], index=0) == "Live API"
    limit = st.number_input("Maximum properties (0 = all)", min_value=0, value=2, step=1)
    workers = st.slider("Concurrent properties", 1, 10, 3)
    address_mode = st.selectbox("Inventory address identifier", ["short", "full"],
        help="short = house number + street (recommended); full = all address components before postcode")
    st.subheader("Consent placeholders — pre-production")
    device_id = st.text_input("CGI-approved test device ID", "98-B1-77-FF-FF-13-FA-6F")
    move_in = st.date_input("Test move-in date", date(2024, 10, 1))
    st.subheader("History and reliability")
    end = st.date_input("Exclusive end date (UTC)", datetime.now(timezone.utc).date() + timedelta(days=1))
    timeout = st.slider("HTTP request timeout (seconds)", 10, 120, 30)
    polls = st.slider("Maximum history polls per chunk", 2, 60, 12)
    poll_delay = st.slider("Seconds between polls", 2, 30, 5)
    resume = st.checkbox("Resume checkpoints", value=True)
    output_dir = st.text_input("Server output directory", "wisewatt_batch_output")
    confirmed = st.checkbox("I confirm CGI approval for the test placeholders and manual consent workflow")

try:
    api_key = str(st.secrets["WISEWATT_API_KEY"]).strip()
    api_url = str(st.secrets["WISEWATT_API_URL"]).strip().rstrip("/")
except (KeyError, FileNotFoundError):
    api_key, api_url = "", ""

if not api_key or not api_url:
    st.warning("Configure both WISEWATT_API_KEY and WISEWATT_API_URL in .streamlit/secrets.toml before live processing.")

if upload is None:
    st.info("Upload a property list in the sidebar. The app deduplicates properties by address.")
    st.stop()

try:
    suffix = Path(upload.name).suffix.lower()
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        tmp.write(upload.getvalue())
        source_path = Path(tmp.name)
    try:
        properties = read_properties(source_path)
    finally:
        source_path.unlink(missing_ok=True)
except Exception as exc:
    st.error(f"Unable to read properties: {exc}")
    st.stop()

selected = properties[:int(limit)] if limit else properties
preview = []
for prop in selected:
    try:
        postcode, short, full = address_parts(prop["address"])
        preview.append({**prop, "postcode": postcode, "short_identifier": short,
                        "lookup_identifier": short if address_mode == "short" else full, "validation": "OK"})
    except Exception as exc:
        preview.append({**prop, "validation": str(exc)})
st.write(f"**{len(properties)} unique properties** in upload; **{len(selected)} selected**. Set limit to 0 for all.")
st.dataframe(pd.DataFrame(preview), use_container_width=True, hide_index=True)

if not selected:
    st.stop()

if live:
    st.warning("Live mode can create/activate consents and request history. Review the address identifiers above.")
    confirmation = st.text_input("Type RUN BATCH to confirm", value="")
else:
    confirmation = "RUN BATCH"

run = st.button("Run preview" if not live else "Start live batch", type="primary",
    disabled=live and (not confirmed or confirmation != "RUN BATCH" or not api_key or not api_url))

if run:
    root = Path(output_dir).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    args = SimpleNamespace(output=str(root), resume=resume, address_mode=address_mode,
        live=live, url=api_url, timeout=timeout, test_device_id=device_id.strip(),
        move_in=move_in.isoformat(), end=end.isoformat(), polls=polls, poll_delay=float(poll_delay))

    event_queue = queue.Queue()
    status_by_id = {p["property_id"]: {"property_id": p["property_id"],
        "address": p["address"], "stage": "Queued", "elapsed_s": 0} for p in selected}
    started_at = {}
    results = []
    progress = st.progress(0)
    info = st.empty()
    live_table = st.empty()
    result_table = st.empty()
    began = time.monotonic()

    def emit(pid, stage):
        event_queue.put((pid, stage, time.monotonic()))

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {}
        # Submit up to workers initially, then add a new property as each finishes.
        iterator = iter(selected)
        def submit_next():
            try:
                prop = next(iterator)
            except StopIteration:
                return False
            pid = prop["property_id"]
            started_at[pid] = time.monotonic()
            status_by_id[pid]["stage"] = "Worker started"
            futures[executor.submit(process, prop, args, api_key, emit)] = prop
            return True
        for _ in range(min(workers, len(selected))):
            submit_next()

        while futures:
            done, _ = wait(set(futures), timeout=0.5, return_when=FIRST_COMPLETED)
            while True:
                try:
                    pid, stage, when = event_queue.get_nowait()
                except queue.Empty:
                    break
                if pid in status_by_id:
                    status_by_id[pid]["stage"] = stage
            now = time.monotonic()
            for pid, row in status_by_id.items():
                if pid in started_at and row["stage"] not in ("Completed", "Failed", "Partial", "Skipped"):
                    row["elapsed_s"] = round(now - started_at[pid], 1)
            for future in done:
                prop = futures.pop(future)
                pid = prop["property_id"]
                try:
                    result = future.result()
                except Exception as exc:
                    result = {"property_id": pid, "address": prop["address"],
                              "status": "failed", "errors": str(exc)}
                results.append(result)
                status_by_id[pid]["stage"] = result["status"].title()
                status_by_id[pid]["elapsed_s"] = round(now - started_at[pid], 1)
                # Save interim summary so an interrupted run retains completed results.
                pd.DataFrame(results).to_csv(root / "batch_summary.csv", index=False)
                submit_next()
            progress.progress(len(results) / len(selected))
            info.write(f"Completed **{len(results)}/{len(selected)}** | Running/queued: **{len(selected)-len(results)}** | Elapsed **{round(now-began)}s**")
            live_table.dataframe(pd.DataFrame(status_by_id.values()), use_container_width=True, hide_index=True)
            if results:
                result_table.dataframe(pd.DataFrame(results), use_container_width=True, hide_index=True)

    st.session_state["wise_batch_dir"] = str(root)
    st.session_state["wise_batch_summary"] = pd.DataFrame(results).to_csv(index=False).encode("utf-8")
    st.success("Batch finished. Failed/partial properties can be retried with Resume enabled.")

root = Path(st.session_state.get("wise_batch_dir", output_dir)).expanduser()
summary_path = root / "batch_summary.csv"
if summary_path.exists():
    st.subheader("Saved results")
    st.dataframe(pd.read_csv(summary_path), use_container_width=True, hide_index=True)
    st.download_button("Download summary", summary_path.read_bytes(), file_name="batch_summary.csv", mime="text/csv")
    property_dir = root / "properties"
    files = sorted(property_dir.glob("*.csv")) if property_dir.exists() else []
    if files:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            for f in files:
                archive.write(f, arcname=f.name)
            archive.write(summary_path, arcname="batch_summary.csv")
        st.download_button(f"Download {len(files)} property CSVs (ZIP)", buffer.getvalue(),
            file_name="wisewatt_property_histories.zip", mime="application/zip")
