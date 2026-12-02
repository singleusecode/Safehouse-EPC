
"""Safehouse EPC+ — WiseWatt batch history downloader.

Standalone Streamlit page.
Requires WISEWATT_API_KEY and WISEWATT_API_URL in secrets.toml.
"""

import io
import os
import re
import json
import time
import uuid
import queue
import zipfile
import hashlib
import calendar
import tempfile
import threading

from pathlib import Path
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from concurrent.futures import (
    ThreadPoolExecutor,
    as_completed,
    wait,
    FIRST_COMPLETED,
)

import pandas as pd
import requests
import streamlit as st
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


# ============================================================
# CONFIGURATION
# ============================================================

st.set_page_config(
    page_title="WiseWatt Batch History",
    page_icon="⚡",
    layout="wide",
)

FUEL = ("electricity", "gas")

OUTPUT_ROOT = Path.home() / "Downloads" / "WiseWatt_Batch"

TEST_DEVICE_ID = "98-B1-77-FF-FF-13-FA-6F"
TEST_MOVE_IN = date(2024, 10, 1)


# ============================================================
# GENERAL HELPERS
# ============================================================

def clean(value):
    return "" if pd.isna(value) else str(value).strip()


def slug(value):
    return (
        re.sub(r"[^A-Za-z0-9]+", "_", str(value))
        .strip("_")[:120]
        or "unknown"
    )


def normal(value):
    return re.sub(r"\s+", " ", clean(value)).casefold()


def column(df, *names):
    cols = {
        re.sub(r"[^a-z0-9]", "", str(c).lower()): c
        for c in df.columns
    }

    for name in names:
        found = cols.get(
            re.sub(r"[^a-z0-9]", "", name.lower())
        )
        if found:
            return found

    return None


def read_properties(path):
    path = Path(path)

    if path.suffix.lower() in (".xlsx", ".xlsm"):
        df = pd.read_excel(path, dtype=str)
    else:
        df = pd.read_csv(path, dtype=str)

    address_col = column(df, "Address", "Full Address")

    if not address_col:
        raise ValueError(
            "Input must contain an Address column"
        )

    id_col = column(
        df,
        "Property Identifier",
        "Property ID",
        "PropertyID",
        "UPRN",
    )

    seen = set()
    result = []

    for _, row in df.iterrows():
        address = clean(row[address_col])

        if not address or normal(address) in seen:
            continue

        seen.add(normal(address))

        pid = clean(row[id_col]) if id_col else ""

        if not pid:
            digest = hashlib.sha256(
                normal(address).encode()
            ).hexdigest()[:10].upper()

            pid = "ADDR_" + digest

        result.append({
            "address": address,
            "property_id": pid,
        })

    return result


# ============================================================
# ADDRESS PARSING
# ============================================================

def address_parts(address):
    """
    Examples:

    36, Mark Street, Cardiff, CF11 6LL
      -> CF11 6LL, 36, 36, Mark Street, Cardiff

    36 Mark Street, Cardiff, CF11 6LL
      -> CF11 6LL, 36, 36 Mark Street, Cardiff

    Only the house number is sent to WiseWatt
    when address_mode == "short".
    """

    match = re.search(
        r"\b([A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2})\s*$",
        address,
        re.I,
    )

    if not match:
        raise ValueError(
            f"UK postcode missing: {address}"
        )

    raw = match.group(1).upper().replace(" ", "")
    postcode = raw[:-3] + " " + raw[-3:]

    street = address[:match.start()].strip(" ,")

    number_match = re.match(
        r"^\s*(\d+[A-Za-z]?)\b",
        street,
    )

    if not number_match:
        raise ValueError(
            f"House number missing: {address}"
        )

    house_number = number_match.group(1)

    return postcode, house_number, street


# ============================================================
# DATE HELPERS
# ============================================================

def twelve_months_before(day):
    year = day.year - 1
    month = day.month

    last_day = calendar.monthrange(year, month)[1]

    return date(
        year,
        month,
        min(day.day, last_day),
    )


def iso(day):
    return day.isoformat() + "T00:00:00Z"


def three_month_windows(start, end):
    """
    Split into windows of up to three calendar months.
    Used only when the full-range request is rejected.
    """

    current = start

    while current < end:
        month_index = (
            current.year * 12
            + current.month - 1
            + 3
        )

        boundary = date(
            month_index // 12,
            month_index % 12 + 1,
            1,
        )

        stop = min(end, boundary)

        yield current, stop

        current = stop


# ============================================================
# HTTP CLIENT
# ============================================================

def create_session():
    session = requests.Session()

    retry = Retry(
        total=4,
        backoff_factor=1,
        status_forcelist=[
            429, 500, 502, 503, 504
        ],
        allowed_methods=frozenset(["GET"]),
        respect_retry_after_header=True,
    )

    session.mount(
        "https://",
        HTTPAdapter(max_retries=retry),
    )

    return session


class WiseWattAPI:

    def __init__(
        self,
        url,
        key,
        timeout=30,
        emit=None,
    ):
        self.base = url.rstrip("/")
        self.timeout = timeout
        self.emit = emit or (lambda message: None)

        self.session = create_session()

        token = (
            key
            if key.lower().startswith("bearer ")
            else "Bearer " + key
        )

        self.headers = {
            "wisewatt-api-key-token": token,
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    def call(self, method, path, **kwargs):
        self.emit(f"{method} {path}")

        response = self.session.request(
            method,
            self.base + path,
            headers=self.headers,
            timeout=self.timeout,
            **kwargs,
        )

        try:
            data = response.json()
        except ValueError:
            data = {
                "raw": response.text[:500]
            }

        if (
            not response.ok
            or (
                isinstance(data, dict)
                and data.get("errorCode")
            )
        ):
            raise RuntimeError(
                f"{method} {path}: "
                f"HTTP {response.status_code}: "
                f"{str(data)[:350]}"
            )

        return response.status_code, data

    def inventory(self, postcode, identifier, fuel):
        _, data = self.call(
            "POST",
            "/inventory/manual",
            json={
                "postCode": postcode,
                "addressIdentifier": identifier,
                "meterType": fuel,
            },
        )
        return data

    def get_consent(self, consent_key):
        _, data = self.call(
            "GET",
            f"/consent/{consent_key}",
        )
        return data

    def create_consent(
        self,
        mpan,
        device_id,
        move_in,
    ):
        _, data = self.call(
            "POST",
            "/consent/manual",
            json={
                "mpan": mpan,
                "deviceId": device_id,
                "moveInDate": move_in.isoformat(),
            },
        )
        return data

    def activate_consent(self, consent_key):
        return self.call(
            "PUT",
            f"/consent/{consent_key}",
        )

    def start_history(
        self,
        consent_key,
        fuel,
        start,
        end,
    ):
        _, data = self.call(
            "POST",
            "/history",
            json={
                "consentKey": consent_key,
                "meterType": fuel,
                "dataType": "activeImport",
                "startDateTime": iso(start),
                "endDateTime": iso(end),
            },
        )

        history_key = data.get("historyKey")

        if not history_key:
            raise RuntimeError(
                f"Missing historyKey: {data}"
            )

        return history_key

    def poll_history(
        self,
        history_key,
        fuel,
        polls,
        delay,
    ):
        field = (
            "activeImportElec"
            if fuel == "electricity"
            else "activeImportGas"
        )

        for attempt in range(polls):
            self.emit(
                f"{fuel}: polling "
                f"{attempt + 1}/{polls}"
            )

            status, data = self.call(
                "GET",
                f"/history/{history_key}",
            )

            if status == 202:
                if attempt < polls - 1:
                    time.sleep(delay)
                continue

            rows = data.get(field)

            if not isinstance(rows, list):
                raise RuntimeError(
                    f"Missing {field}: "
                    f"{str(data)[:200]}"
                )

            return rows

        raise TimeoutError(
            f"History {history_key} still processing. "
            "Resume later using saved checkpoints."
        )


# ============================================================
# CHECKPOINT WRITING
# ============================================================

def write_json(path, data):
    """
    Atomic checkpoint write with unique temporary file.
    Helps avoid temporary Windows file-lock conflicts.
    """

    path = Path(path)
    path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    temp_path = path.with_name(
        f"{path.stem}.{uuid.uuid4().hex}.tmp"
    )

    try:
        temp_path.write_text(
            json.dumps(
                data,
                indent=2,
                default=str,
            ),
            encoding="utf-8",
        )

        for attempt in range(8):
            try:
                os.replace(temp_path, path)
                return

            except PermissionError:
                if attempt == 7:
                    raise

                time.sleep(
                    min(0.2 * 2 ** attempt, 2)
                )

    finally:
        try:
            temp_path.unlink(missing_ok=True)
        except PermissionError:
            pass


# ============================================================
# HISTORY FALLBACK DETECTION
# ============================================================

def full_range_rejected(exc):
    """
    Only fallback when WiseWatt explicitly rejects
    the requested range/size.

    Do not fallback on 500 errors or timeouts.
    """

    message = str(exc).lower()

    validation_error = any(
        code in message
        for code in (
            "http 400",
            "http 413",
            "http 422",
        )
    )

    range_error = any(
        term in message
        for term in (
            "range",
            "period",
            "limit",
            "large",
            "long",
            "maximum",
            "size",
            "duration",
            "date",
        )
    )

    return validation_error and range_error


# ============================================================
# FETCH ONE FUEL
# ============================================================

def fetch_history_fuel(
    fuel,
    earliest,
    end,
    consent_key,
    args,
    api_key,
    state,
    state_path,
    output_root,
    stem,
    update,
    state_lock,
):
    """
    Electricity and gas execute independently.

    Each fuel has its own HTTP session.
    """

    api = WiseWattAPI(
        args.url,
        api_key,
        timeout=args.timeout,
        emit=lambda stage: update(
            f"{fuel}: {stage}"
        ),
    )

    history_state = state["history"]

    def fetch_window(start, finish):
        tag = f"{fuel}:{start}:{finish}"

        cache = (
            output_root
            / "chunks"
            / (
                f"{stem}__{fuel}__"
                f"{start}__{finish}.json"
            )
        )

        with state_lock:
            record = history_state.setdefault(
                tag, {}
            )

            history_key = record.get(
                "history_key"
            )

        # Reuse completed historical data.
        if args.resume and cache.exists():
            update(
                f"{fuel}: cached "
                f"{start} to {finish}"
            )

            return json.loads(
                cache.read_text(encoding="utf-8")
            )

        # Submit only if there is no existing history key.
        if not history_key:
            update(
                f"{fuel}: submitting "
                f"{start} to {finish}"
            )

            history_key = api.start_history(
                consent_key,
                fuel,
                start,
                finish,
            )

            with state_lock:
                record["history_key"] = history_key
                write_json(state_path, state)

        update(
            f"{fuel}: polling "
            f"{start} to {finish}"
        )

        readings = api.poll_history(
            history_key,
            fuel,
            args.polls,
            args.poll_delay,
        )

        write_json(cache, readings)

        with state_lock:
            record["rows"] = len(readings)
            record["complete"] = True
            record.pop("error", None)

            write_json(state_path, state)

        update(
            f"{fuel}: received "
            f"{len(readings)} readings"
        )

        return readings

    all_readings = []
    errors = []

    full_tag = (
        f"{fuel}:{earliest}:{end}"
    )

    with state_lock:
        fallback_known = (
            history_state.get(full_tag, {})
            .get("fallback_3_months", False)
        )

    # First attempt the entire permitted period.
    if not fallback_known:
        try:
            all_readings.extend(
                fetch_window(earliest, end)
            )

            return all_readings, errors

        except Exception as exc:
            with state_lock:
                accepted = bool(
                    history_state.get(
                        full_tag, {}
                    ).get("history_key")
                )

            # A previously accepted history request
            # must be resumed, not duplicated.
            if accepted or not full_range_rejected(exc):
                return [], [
                    f"{full_tag}: {exc}"
                ]

            with state_lock:
                record = history_state.setdefault(
                    full_tag, {}
                )

                record["fallback_3_months"] = True
                record["error"] = str(exc)

                write_json(state_path, state)

            update(
                f"{fuel}: full range rejected; "
                "using three-month chunks"
            )

    # Fallback to three-month windows.
    for start, finish in three_month_windows(
        earliest, end
    ):
        try:
            all_readings.extend(
                fetch_window(start, finish)
            )

        except Exception as exc:
            error = (
                f"{fuel}:{start}:{finish}: {exc}"
            )

            errors.append(error)

            with state_lock:
                record = history_state.setdefault(
                    f"{fuel}:{start}:{finish}",
                    {},
                )

                record["error"] = str(exc)

                write_json(state_path, state)

    return all_readings, errors


# ============================================================
# PROCESS ONE PROPERTY
# ============================================================

def process_property(
    prop,
    args,
    api_key,
    emit=None,
):
    emit = emit or (
        lambda property_id, stage: None
    )

    def update(stage):
        emit(prop["property_id"], stage)

    update("Starting property")

    address = prop["address"]
    pid = prop["property_id"]

    stem = (
        f"{slug(pid)}__{slug(address)}"
    )

    root = Path(args.output)

    state_path = (
        root / "state" / f"{stem}.json"
    )

    file_path = (
        root / "properties" / f"{stem}.csv"
    )

    for folder in (
        "state",
        "chunks",
        "properties",
    ):
        (root / folder).mkdir(
            parents=True,
            exist_ok=True,
        )

    state = {}

    if args.resume and state_path.exists():
        state = json.loads(
            state_path.read_text(
                encoding="utf-8"
            )
        )

    result = {
        "property_id": pid,
        "address": address,
        "file": str(file_path),
        "status": "",
        "electricity_rows": 0,
        "gas_rows": 0,
        "errors": "",
    }

    if (
        args.resume
        and state.get("completed")
        and file_path.exists()
    ):
        update("Skipped: already completed")

        result["status"] = "skipped_completed"
        return result

    try:
        postcode, short_id, full_id = (
            address_parts(address)
        )

        identifier = (
            full_id
            if args.address_mode == "full"
            else short_id
        )

        if not args.live:
            update("Preview only")

            result.update({
                "status": "dry_run",
                "lookup_postcode": postcode,
                "lookup_identifier": identifier,
            })

            return result

        api = WiseWattAPI(
            args.url,
            api_key,
            timeout=args.timeout,
            emit=update,
        )

        # ----------------------------------------------------
        # Inventory
        # ----------------------------------------------------

        inventory = state.get(
            "inventory", {}
        )

        for fuel in FUEL:
            # Retry previously failed inventory lookups.
            if (
                fuel not in inventory
                or (
                    isinstance(inventory[fuel], dict)
                    and "error" in inventory[fuel]
                )
            ):
                try:
                    update(
                        f"{fuel}: inventory lookup"
                    )

                    inventory[fuel] = api.inventory(
                        postcode,
                        identifier,
                        fuel,
                    )

                except Exception as exc:
                    inventory[fuel] = {
                        "error": str(exc)
                    }

                state["inventory"] = inventory

                write_json(
                    state_path, state
                )

        electricity = inventory.get(
            "electricity", {}
        )

        device = electricity.get(
            "device", {}
        )

        mpan = clean(
            device.get("importMpxn")
        )

        if not re.fullmatch(
            r"\d{13}", mpan
        ):
            raise ValueError(
                "No valid electricity MPAN: "
                f"{str(electricity)[:250]}"
            )

        # ----------------------------------------------------
        # Consent
        # ----------------------------------------------------

        consent_key = state.get(
            "consent_key"
        )

        if not consent_key:
            update("Creating manual consent")

            created = api.create_consent(
                mpan,
                args.test_device_id,
                date.fromisoformat(
                    args.move_in
                ),
            )

            consent_key = created.get(
                "consentKey"
            )

            if not consent_key:
                raise ValueError(
                    f"Missing consentKey: {created}"
                )

            state.update({
                "consent_key": consent_key,
                "consent_created_at": (
                    datetime.now(
                        timezone.utc
                    ).isoformat()
                ),
                "placeholder_device_id": (
                    args.test_device_id
                ),
                "placeholder_move_in": (
                    args.move_in
                ),
                "consent_create_response": created,
            })

            write_json(
                state_path, state
            )

        update("Checking consent")

        details = api.get_consent(
            consent_key
        )

        if (
            str(
                details.get(
                    "consentStatus", ""
                )
            ).lower()
            != "active"
        ):
            update("Activating consent")

            api.activate_consent(
                consent_key
            )

            details = api.get_consent(
                consent_key
            )

        if (
            str(
                details.get(
                    "consentStatus", ""
                )
            ).lower()
            != "active"
        ):
            raise RuntimeError(
                "Consent is not Active: "
                f"{details.get('consentStatus')}"
            )

        state["consent_status"] = "Active"

        write_json(
            state_path, state
        )

        # ----------------------------------------------------
        # Historical window
        # ----------------------------------------------------

        created_at = state.get(
            "consent_created_at"
        )

        if not created_at:
            raise RuntimeError(
                "Consent creation date missing"
            )

        consent_day = (
            datetime.fromisoformat(
                created_at
            ).date()
        )

        earliest = max(
            twelve_months_before(
                consent_day
            ),
            date.fromisoformat(
                args.move_in
            ),
        )

        end = date.fromisoformat(
            args.end
        )

        if earliest >= end:
            raise ValueError(
                "No permitted history window"
            )

        state["requested_window"] = {
            "start": earliest.isoformat(),
            "end_exclusive": end.isoformat(),
        }

        state.setdefault(
            "history", {}
        )

        write_json(
            state_path, state
        )

        # ----------------------------------------------------
        # Concurrent electricity and gas history
        # ----------------------------------------------------

        errors = []
        all_rows = []

        state_lock = threading.RLock()

        update(
            "Submitting electricity and gas "
            "history concurrently"
        )

        with ThreadPoolExecutor(
            max_workers=2
        ) as fuel_pool:

            futures = {
                fuel_pool.submit(
                    fetch_history_fuel,
                    fuel,
                    earliest,
                    end,
                    consent_key,
                    args,
                    api_key,
                    state,
                    state_path,
                    root,
                    stem,
                    update,
                    state_lock,
                ): fuel
                for fuel in FUEL
            }

            for future in as_completed(
                futures
            ):
                fuel = futures[future]

                try:
                    readings, fuel_errors = (
                        future.result()
                    )

                    errors.extend(
                        fuel_errors
                    )

                    all_rows.extend(
                        {
                            "property_id": pid,
                            "address": address,
                            "fuel": fuel,
                            **row,
                        }
                        for row in readings
                        if isinstance(row, dict)
                    )

                    update(
                        f"{fuel}: finished "
                        f"({len(readings)} readings)"
                    )

                except Exception as exc:
                    errors.append(
                        f"{fuel}: {exc}"
                    )

                    update(
                        f"{fuel}: FAILED"
                    )

        # ----------------------------------------------------
        # Combined property CSV
        # ----------------------------------------------------

        if all_rows:
            df = pd.json_normalize(
                all_rows
            )

            time_col = column(
                df,
                "timeStamp",
                "timestamp",
            )

            if time_col:
                timestamps = pd.to_datetime(
                    df[time_col],
                    utc=True,
                    errors="coerce",
                )

                df["interval_end_utc"] = (
                    timestamps
                )

                df["interval_start_utc"] = (
                    timestamps
                    - pd.Timedelta(
                        minutes=30
                    )
                )

                left = pd.Timestamp(
                    earliest,
                    tz="UTC",
                )

                right = pd.Timestamp(
                    end,
                    tz="UTC",
                )

                df = df[
                    (
                        df["interval_start_utc"]
                        >= left
                    )
                    &
                    (
                        df["interval_start_utc"]
                        < right
                    )
                ]

                df = (
                    df.drop_duplicates(
                        subset=[
                            "fuel",
                            "interval_start_utc",
                        ]
                    )
                    .sort_values(
                        [
                            "interval_start_utc",
                            "fuel",
                        ]
                    )
                )

            value_col = column(
                df,
                "primaryValue",
            )

            if value_col:
                values = pd.to_numeric(
                    df[value_col],
                    errors="coerce",
                )

                df[
                    "consumption_kwh_electricity"
                ] = (
                    values / 1000
                ).where(
                    df.fuel == "electricity"
                )

                df[
                    "consumption_m3_gas"
                ] = values.where(
                    df.fuel == "gas"
                )

            df.to_csv(
                file_path,
                index=False,
            )

            for fuel in FUEL:
                result[
                    f"{fuel}_rows"
                ] = int(
                    (
                        df.fuel == fuel
                    ).sum()
                )

        state["completed"] = (
            not errors
            and bool(all_rows)
        )

        write_json(
            state_path, state
        )

        result["status"] = (
            "partial"
            if errors
            else (
                "complete"
                if all_rows
                else "no_data"
            )
        )

        result["errors"] = (
            " | ".join(errors)
        )

        result["start"] = (
            earliest.isoformat()
        )

        result["end_exclusive"] = (
            end.isoformat()
        )

        return result

    except Exception as exc:
        update(
            f"FAILED: {str(exc)[:130]}"
        )

        result["status"] = "failed"
        result["errors"] = str(exc)

        return result


# ============================================================
# STREAMLIT INTERFACE
# ============================================================

st.title("⚡ WiseWatt Batch History Downloader")

st.caption(
    "Safehouse EPC+ | Pre-production validation"
)

with st.sidebar:
    st.header("Batch configuration")

    upload = st.file_uploader(
        "Property CSV / Excel",
        type=[
            "csv",
            "xlsx",
            "xlsm",
        ],
    )

    live = (
        st.radio(
            "Mode",
            [
                "Preview (no API calls)",
                "Live API",
            ],
        )
        == "Live API"
    )

    limit = st.number_input(
        "Maximum properties (0 = all)",
        min_value=0,
        value=2,
        step=1,
    )

    workers = st.slider(
        "Concurrent properties",
        min_value=1,
        max_value=10,
        value=3,
    )

    address_mode = st.selectbox(
        "Inventory address identifier",
        ["short", "full"],
        help=(
            "short = house number only. "
            "full = entire address before postcode."
        ),
    )

    st.subheader(
        "Consent placeholders — pre-production"
    )

    device_id = st.text_input(
        "CGI-approved test device ID",
        TEST_DEVICE_ID,
    )

    move_in = st.date_input(
        "Test move-in date",
        TEST_MOVE_IN,
    )

    st.subheader(
        "History and reliability"
    )

    end = st.date_input(
        "Exclusive end date (UTC)",
        datetime.now(
            timezone.utc
        ).date()
        + timedelta(days=1),
    )

    timeout = st.slider(
        "HTTP request timeout (seconds)",
        10,
        120,
        30,
    )

    polls = st.slider(
        "Maximum history polls",
        2,
        60,
        12,
    )

    poll_delay = st.slider(
        "Seconds between polls",
        2,
        30,
        5,
    )

    st.caption(
        "One full-range request per fuel, "
        "processed concurrently. "
        "Automatic three-month fallback "
        "for rejected date ranges."
    )

    resume = st.checkbox(
        "Resume checkpoints",
        value=True,
    )

    output_dir = st.text_input(
        "Server output directory",
        value=str(OUTPUT_ROOT),
    )

    confirmed = st.checkbox(
        "I confirm CGI approval for the "
        "test placeholders and manual "
        "consent workflow."
    )


# ============================================================
# SECRETS
# ============================================================

try:
    api_key = str(
        st.secrets["WISEWATT_API_KEY"]
    ).strip()

    api_url = str(
        st.secrets["WISEWATT_API_URL"]
    ).strip().rstrip("/")

except (KeyError, FileNotFoundError):
    api_key = ""
    api_url = ""

if not api_key or not api_url:
    st.warning(
        "Configure WISEWATT_API_KEY and "
        "WISEWATT_API_URL in secrets.toml."
    )


# ============================================================
# PROPERTY UPLOAD AND PREVIEW
# ============================================================

if upload is None:
    st.info(
        "Upload a property list in the sidebar."
    )
    st.stop()

try:
    suffix = Path(
        upload.name
    ).suffix.lower()

    with tempfile.NamedTemporaryFile(
        suffix=suffix,
        delete=False,
    ) as tmp:
        tmp.write(
            upload.getvalue()
        )

        source_path = Path(
            tmp.name
        )

    try:
        properties = read_properties(
            source_path
        )

    finally:
        source_path.unlink(
            missing_ok=True
        )

except Exception as exc:
    st.error(
        f"Unable to read properties: {exc}"
    )
    st.stop()


selected = (
    properties[:int(limit)]
    if limit
    else properties
)

preview = []

for prop in selected:
    try:
        postcode, short_id, full_id = (
            address_parts(
                prop["address"]
            )
        )

        preview.append({
            **prop,
            "postcode": postcode,
            "house_number": short_id,
            "lookup_identifier": (
                short_id
                if address_mode == "short"
                else full_id
            ),
            "validation": "OK",
        })

    except Exception as exc:
        preview.append({
            **prop,
            "validation": str(exc),
        })

st.write(
    f"**{len(properties)} unique properties** "
    f"in upload; **{len(selected)} selected**."
)

st.caption(
    "Set Maximum properties to 0 "
    "to process all properties."
)

st.dataframe(
    pd.DataFrame(preview),
    use_container_width=True,
    hide_index=True,
)

if not selected:
    st.stop()


# ============================================================
# RUN CONFIRMATION
# ============================================================

if live:
    st.warning(
        "Live mode creates or activates "
        "manual consents and requests "
        "historical data."
    )

    confirmation = st.text_input(
        "Type RUN BATCH to confirm",
        value="",
    )

else:
    confirmation = "RUN BATCH"

run = st.button(
    (
        "Start live batch"
        if live
        else "Run preview"
    ),
    type="primary",
    disabled=(
        live
        and (
            not confirmed
            or confirmation != "RUN BATCH"
            or not api_key
            or not api_url
        )
    ),
)


# ============================================================
# BATCH EXECUTION
# ============================================================

if run:
    root = (
        Path(output_dir)
        .expanduser()
        .resolve()
    )

    root.mkdir(
        parents=True,
        exist_ok=True,
    )

    args = SimpleNamespace(
        output=str(root),
        resume=resume,
        address_mode=address_mode,
        live=live,
        url=api_url,
        timeout=timeout,
        test_device_id=device_id.strip(),
        move_in=move_in.isoformat(),
        end=end.isoformat(),
        polls=polls,
        poll_delay=float(poll_delay),
    )

    event_queue = queue.Queue()

    status_by_id = {
        p["property_id"]: {
            "property_id": p["property_id"],
            "address": p["address"],
            "stage": "Queued",
            "elapsed_s": 0,
        }
        for p in selected
    }

    started_at = {}
    results = []

    progress = st.progress(0)

    info = st.empty()
    live_table = st.empty()
    result_table = st.empty()

    began = time.monotonic()

    def emit(pid, stage):
        event_queue.put(
            (
                pid,
                stage,
                time.monotonic(),
            )
        )

    with ThreadPoolExecutor(
        max_workers=workers
    ) as executor:

        futures = {}
        iterator = iter(selected)

        def submit_next():
            try:
                prop = next(iterator)

            except StopIteration:
                return False

            pid = prop["property_id"]

            started_at[pid] = (
                time.monotonic()
            )

            status_by_id[pid][
                "stage"
            ] = "Worker started"

            future = executor.submit(
                process_property,
                prop,
                args,
                api_key,
                emit,
            )

            futures[future] = prop

            return True

        # Start only as many properties as workers.
        for _ in range(
            min(workers, len(selected))
        ):
            submit_next()

        while futures:
            done, _ = wait(
                set(futures),
                timeout=0.5,
                return_when=FIRST_COMPLETED,
            )

            # Collect progress events.
            while True:
                try:
                    pid, stage, when = (
                        event_queue.get_nowait()
                    )

                except queue.Empty:
                    break

                if pid in status_by_id:
                    status_by_id[pid][
                        "stage"
                    ] = stage

            now = time.monotonic()

            # Update elapsed time for active workers.
            for pid, row in (
                status_by_id.items()
            ):
                if (
                    pid in started_at
                    and row["stage"] not in (
                        "Completed",
                        "Failed",
                        "Partial",
                        "Skipped",
                    )
                ):
                    row["elapsed_s"] = round(
                        now - started_at[pid],
                        1,
                    )

            # Collect completed properties.
            for future in done:
                prop = futures.pop(
                    future
                )

                pid = prop[
                    "property_id"
                ]

                try:
                    result = (
                        future.result()
                    )

                except Exception as exc:
                    result = {
                        "property_id": pid,
                        "address": prop[
                            "address"
                        ],
                        "status": "failed",
                        "errors": str(exc),
                    }

                results.append(result)

                status_by_id[pid][
                    "stage"
                ] = (
                    result["status"]
                    .title()
                )

                status_by_id[pid][
                    "elapsed_s"
                ] = round(
                    now - started_at[pid],
                    1,
                )

                # Save progress after every property.
                pd.DataFrame(
                    results
                ).to_csv(
                    root / "batch_summary.csv",
                    index=False,
                )

                # Start next queued property.
                submit_next()

            progress.progress(
                len(results)
                / len(selected)
            )

            info.write(
                f"Completed **{len(results)}"
                f"/{len(selected)}** | "
                f"Remaining: "
                f"**{len(selected) - len(results)}** | "
                f"Elapsed: "
                f"**{round(now - began)}s**"
            )

            live_table.dataframe(
                pd.DataFrame(
                    status_by_id.values()
                ),
                use_container_width=True,
                hide_index=True,
            )

            if results:
                result_table.dataframe(
                    pd.DataFrame(results),
                    use_container_width=True,
                    hide_index=True,
                )

    st.session_state[
        "wise_batch_dir"
    ] = str(root)

    st.success(
        "Batch finished. "
        "Failed or partial properties "
        "can be retried with Resume enabled."
    )


# ============================================================
# SAVED RESULTS AND DOWNLOADS
# ============================================================

root = Path(
    st.session_state.get(
        "wise_batch_dir",
        output_dir,
    )
).expanduser()

summary_path = (
    root / "batch_summary.csv"
)

if summary_path.exists():
    st.subheader(
        "Saved batch results"
    )

    summary_df = pd.read_csv(
        summary_path
    )

    st.dataframe(
        summary_df,
        use_container_width=True,
        hide_index=True,
    )

    st.download_button(
        "Download batch summary",
        data=summary_path.read_bytes(),
        file_name="batch_summary.csv",
        mime="text/csv",
    )

    property_dir = (
        root / "properties"
    )

    files = (
        sorted(
            property_dir.glob("*.csv")
        )
        if property_dir.exists()
        else []
    )

    if files:
        buffer = io.BytesIO()

        with zipfile.ZipFile(
            buffer,
            "w",
            zipfile.ZIP_DEFLATED,
        ) as archive:

            for file in files:
                archive.write(
                    file,
                    arcname=file.name,
                )

            archive.write(
                summary_path,
                arcname="batch_summary.csv",
            )

        st.download_button(
            f"Download {len(files)} "
            "property CSVs (ZIP)",
            data=buffer.getvalue(),
            file_name=(
                "wisewatt_property_histories.zip"
            ),
            mime="application/zip",
        )
