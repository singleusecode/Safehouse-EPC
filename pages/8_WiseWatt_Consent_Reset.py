from __future__ import annotations

import re
import time
from datetime import date
from typing import Any, Optional

import pandas as pd
from uuid import UUID
import requests
import streamlit as st


# ============================================================
# WINDOWS SSL TRUST
# ============================================================

try:
    import truststore

    truststore.inject_into_ssl()
except ImportError:
    pass


# ============================================================
# PAGE
# ============================================================

st.set_page_config(
    page_title="WiseWatt Consent Management",
    page_icon="✅",
    layout="wide",
)

st.title("✅ WiseWatt Consent Management")

st.caption(
    "Review, withdraw, create and activate consent records."
)


# ============================================================
# SECRETS
# ============================================================

def read_secret(name: str, default: str = "") -> str:
    try:
        return str(st.secrets.get(name, default)).strip()
    except Exception as exc:
        st.error(f"Unable to read Streamlit secrets ({type(exc).__name__}). Check the project directory and TOML syntax.")
        return default


API_URL = read_secret("WISEWATT_API_URL").rstrip("/")
API_KEY = read_secret("WISEWATT_API_KEY")


if not API_URL:
    st.error("WISEWATT_API_URL is missing from Streamlit secrets.")
    st.stop()

if not API_KEY:
    st.error("WISEWATT_API_KEY is missing from Streamlit secrets.")
    st.stop()


# ============================================================
# ENDPOINTS
# ============================================================

INVENTORY_ENDPOINT = f"{API_URL}/inventory/manual"
MANUAL_CONSENT_ENDPOINT = f"{API_URL}/consent/manual"
CONSENT_ENDPOINT = f"{API_URL}/consent"


# ============================================================
# HEADERS
# ============================================================

HEADERS = {
    "wisewatt-api-key-token": f"Bearer {API_KEY}",
    "Content-Type": "application/json",
    "Accept": "application/json",
}


REQUEST_TIMEOUT = 90


# ============================================================
# CLEANING
# ============================================================

def clean_address(value: str) -> str:
    value = str(value or "").strip()
    value = re.sub(r"\s+", " ", value)
    value = re.sub(r"\s*,\s*", ", ", value)
    return value.strip(" ,")


def clean_postcode(value: str) -> str:
    value = str(value or "").upper().strip()
    value = re.sub(r"\s+", "", value)

    if len(value) >= 5:
        value = f"{value[:-3]} {value[-3:]}"

    return value


def clean_device_id(value: str) -> str:
    """
    Accept either:
        31-99-25-58-29-CB-B9-FD

    or:
        3199255829CBB9FD

    and convert to WiseWatt's expected hyphenated format.
    """

    value = str(value or "").strip()

    # Remove non-hex separators
    value = re.sub(
        r"[^0-9A-Fa-f]",
        "",
        value,
    )

    if len(value) != 16:
        return ""

    parts = [
        value[i:i + 2]
        for i in range(0, 16, 2)
    ]

    return "-".join(parts).upper()


# ============================================================
# ERROR PARSING
# ============================================================

def find_value_recursive(
    obj: Any,
    keys: list[str],
) -> Optional[Any]:

    wanted = {
        key.lower()
        for key in keys
    }

    if isinstance(obj, dict):

        for key, value in obj.items():

            if (
                key.lower() in wanted
                and value not in (
                    None,
                    "",
                    [],
                    {},
                )
            ):
                return value

        for value in obj.values():

            found = find_value_recursive(
                value,
                keys,
            )

            if found not in (
                None,
                "",
                [],
                {},
            ):
                return found

    elif isinstance(obj, list):

        for item in obj:

            found = find_value_recursive(
                item,
                keys,
            )

            if found not in (
                None,
                "",
                [],
                {},
            ):
                return found

    return None


def extract_error(
    data: Any,
    raw_text: str,
) -> tuple[
    Optional[str],
    Optional[str],
]:

    error_code = None
    error_message = None

    if isinstance(
        data,
        (dict, list),
    ):

        error_code = find_value_recursive(
            data,
            [
                "errorCode",
                "status",
                "code",
                "reasonCode",
            ],
        )

        error_message = find_value_recursive(
            data,
            [
                "message",
                "errorMessage",
                "detail",
                "description",
                "reason",
            ],
        )

    if error_code is not None:
        error_code = str(error_code)

    if error_message is not None:
        error_message = str(error_message)

    if not error_message and raw_text:
        error_message = raw_text.strip()

    return (
        error_code,
        error_message,
    )


# ============================================================
# GENERIC API CALL
# ============================================================

def call_wisewatt(
    method: str,
    endpoint: str,
    *,
    payload: Optional[dict] = None,
) -> dict:

    started = time.perf_counter()

    try:

        response = requests.request(
            method=method,
            url=endpoint,
            headers=HEADERS,
            json=payload,
            timeout=REQUEST_TIMEOUT,
        )

        elapsed = (
            time.perf_counter()
            - started
        )

        raw_text = response.text or ""

        try:
            data = response.json()
        except ValueError:
            data = None

        error_code, error_message = (
            extract_error(
                data,
                raw_text,
            )
        )

        return {
            "success": response.ok,
            "status_code": response.status_code,
            "elapsed_seconds": elapsed,
            "data": data,
            "raw_text": raw_text,
            "error_code": error_code,
            "error_message": error_message,
            "payload": payload,
        }

    except requests.exceptions.RequestException as exc:

        return {
            "success": False,
            "status_code": None,
            "elapsed_seconds": (
                time.perf_counter()
                - started
            ),
            "data": None,
            "raw_text": "",
            "error_code": "REQUEST_ERROR",
            "error_message": str(exc),
            "payload": payload,
        }


# ============================================================
# INVENTORY LOOKUP
# ============================================================

def get_electricity_inventory(
    address: str,
    postcode: str,
) -> dict:

    payload = {
        "postCode": postcode,
        "addressIdentifier": address,
        "meterType": "electricity",
    }

    return call_wisewatt(
        "POST",
        INVENTORY_ENDPOINT,
        payload=payload,
    )


# ============================================================
# MANUAL CONSENT
# ============================================================

def create_manual_consent(
    mpan: str,
    device_id: str,
    move_in_date: date,
) -> dict:

    payload = {
        "mpan": str(mpan).strip(),
        "deviceId": str(device_id).strip(),
        "moveInDate": move_in_date.isoformat(),
    }

    return call_wisewatt(
        "POST",
        MANUAL_CONSENT_ENDPOINT,
        payload=payload,
    )


# ============================================================
# ACTIVATE CONSENT
# ============================================================

def activate_consent(
    consent_key: str,
) -> dict:

    endpoint = (
        f"{CONSENT_ENDPOINT}/"
        f"{consent_key}"
    )

    return call_wisewatt(
        "PUT",
        endpoint,
    )


# ============================================================
# GET CONSENT DETAILS
# ============================================================

def get_consent(
    consent_key: str,
) -> dict:

    endpoint = (
        f"{CONSENT_ENDPOINT}/"
        f"{consent_key}"
    )

    return call_wisewatt(
        "GET",
        endpoint,
    )


# ============================================================
# DEBUG DISPLAY
# ============================================================

def show_debug(
    title: str,
    result: dict,
):

    with st.expander(
        f"Diagnostics — {title}"
    ):

        st.write(
            "**HTTP status:**",
            result.get("status_code"),
        )

        elapsed = result.get(
            "elapsed_seconds"
        )

        if elapsed is not None:

            st.write(
                "**Elapsed:**",
                f"{elapsed * 1000:.1f} ms",
            )

        st.write(
            "**Error code:**",
            result.get(
                "error_code"
            ),
        )

        st.write(
            "**Error message:**",
            result.get(
                "error_message"
            ),
        )

        if result.get(
            "payload"
        ) is not None:

            st.write(
                "**Request payload:**"
            )

            st.json(
                result["payload"]
            )

        st.write(
            "**Response:**"
        )

        if result.get(
            "data"
        ) is not None:

            st.json(
                result["data"]
            )

        else:

            st.code(
                result.get(
                    "raw_text",
                    "",
                )
            )



TARGETS = {"active", "pending"}
LIMIT = 50  # Current commercial allowance; not an API-reported limit.


def status(record):
    return str(record.get("consentStatus", "")).strip().lower()


def valid_key(key):
    try:
        return isinstance(key, str) and str(UUID(key)) == key.lower()
    except (ValueError, TypeError, AttributeError):
        return False


def checked(result):
    if not result["success"]:
        raise ValueError(f"HTTP {result['status_code']}: {result.get('error_message')}")
    return result["data"]


def list_consents():
    records = []
    page = 1
    expected = None
    while True:
        data = checked(call_wisewatt("GET", CONSENT_ENDPOINT + f"?page={page}&pageSize=100"))
        if not isinstance(data, dict):
            raise ValueError("Unexpected consent response")
        batch = data.get("data", data.get("records"))
        total, pages = data.get("total"), data.get("pages")
        if (type(total) is not int or type(pages) is not int or total < 0 or pages < 0
                or data.get("page") != page or not isinstance(batch, list)
                or not all(isinstance(r, dict) and valid_key(r.get("consentKey"))
                           and isinstance(r.get("consentStatus"), str) for r in batch)):
            raise ValueError("Unexpected pagination response; no changes allowed")
        if expected is None:
            expected = (total, pages)
        if expected != (total, pages):
            raise ValueError("Consent listing changed during retrieval")
        records.extend(batch)
        if len(records) > total:
            raise ValueError("Unexpected record count")
        if page >= pages:
            break
        if not batch:
            raise ValueError("Unexpected empty page")
        page += 1
    if len(records) != total or len({r["consentKey"].lower() for r in records}) != total:
        raise ValueError("Incomplete or duplicate consent listing")
    return records


def detail(key):
    data = checked(get_consent(key))
    if isinstance(data, dict) and isinstance(data.get("data"), dict):
        data = data["data"]
    if not isinstance(data, dict) or data.get("consentKey") != key:
        raise ValueError("Consent detail did not match requested key")
    return data


def identity(r):
    return (r.get("consentKey"), status(r), r.get("address"), clean_postcode(r.get("postcode")))


def refresh():
    st.session_state.cm_records = None
    st.session_state.cm_records = list_consents()
    st.session_state.cm_revision += 1


def safe_refresh():
    try:
        refresh()
    except Exception as exc:
        st.error(f"Refresh failed: {exc}")


for key, value in {"cm_records": None, "cm_revision": 0, "cm_results": [],
                   "cm_inventory": None, "cm_new_key": None, "cm_uncertain": False,
                   "cm_form_revision": 0, "cm_notice": ""}.items():
    if key not in st.session_state:
        st.session_state[key] = value

st.subheader("1. Retrieve and review existing consents")
if st.button("Retrieve / refresh all consents", type="primary"):
    safe_refresh()

records = st.session_state.cm_records
if records is not None:
    active = sum(status(r) == "active" for r in records)
    pending = sum(status(r) == "pending" for r in records)
    cols = st.columns(4)
    for col, label, value in zip(cols, ["Total", "Active", "Pending", "Indicative free slots"],
                                 [len(records), active, pending, max(0, LIMIT-active)]):
        col.metric(label, value)
    st.caption("Free slots are estimated from the configured 50-property allowance, not confirmed by CGI.")
    st.download_button("Download all consent records", pd.DataFrame(records).to_csv(index=False),
                       "wisewatt_consent_backup.csv", "text/csv")
    filters = st.multiselect("Status filter", ["Active", "Pending"], default=["Active", "Pending"])
    query = st.text_input("Search address or postcode").strip().lower()
    visible = [r for r in records if status(r) in {s.lower() for s in filters}
               and query in f"{r.get('address', '')} {r.get('postcode', '')}".lower()]
    st.dataframe(pd.DataFrame(visible), use_container_width=True)
    by_key = {r["consentKey"]: r for r in visible}
    rev = st.session_state.cm_revision
    # Include filters in widget identity so hidden selections cannot persist.
    selection_id = f"{rev}:{','.join(filters)}:{query}"
    all_visible = st.checkbox("Select all displayed records", key="all:"+selection_id)
    selected = list(by_key) if all_visible else st.multiselect(
        "Select properties to withdraw", list(by_key),
        format_func=lambda k: f"{by_key[k].get('address')} | {by_key[k].get('postcode')} | {by_key[k].get('consentStatus')} | {k}",
        key="select:"+selection_id)
    st.write(f"Selected for withdrawal: {len(selected)}")
    st.warning("Withdrawal is not a temporary pause. Only withdraw consents you are authorised to withdraw.")
    auth = st.checkbox("I am authorised to withdraw these selected consents", key=f"auth:{rev}")
    phrase = st.text_input("Type WITHDRAW to confirm", key=f"confirm:{rev}")
    if st.button("Withdraw selected consents", disabled=not(selected and auth and phrase == "WITHDRAW")):
        results = []
        st.session_state.cm_records = None
        try:
            fresh = {r["consentKey"]: r for r in list_consents()}
            for k in selected:
                if k not in fresh or identity(fresh[k]) != identity(by_key[k]):
                    raise ValueError("A selected record changed; refresh and review again")
            progress = st.progress(0)
            for i, k in enumerate(selected):
                current = detail(k)
                if identity(current) != identity(fresh[k]) or status(current) not in TARGETS:
                    raise ValueError("Consent detail changed or differs from listing; stopped")
                result = call_wisewatt("DELETE", f"{CONSENT_ENDPOINT}/{k}")
                row = {"consentKey": k, "address": current.get("address"),
                       "previousStatus": status(current), "HTTP": result["status_code"],
                       "response": result["raw_text"], "verifiedStatus": "Unknown"}
                results.append(row)
                if not result["success"]:
                    raise ValueError("Withdrawal failed or uncertain; stopped remaining requests")
                # A successful HTTP response is not proof of withdrawal.
                check = get_consent(k)
                if check["status_code"] == 404:
                    row["verifiedStatus"] = "Not found"
                elif check["success"]:
                    d = check["data"]
                    if isinstance(d, dict) and isinstance(d.get("data"), dict):
                        d = d["data"]
                    if isinstance(d, dict) and d.get("consentKey") == k:
                        row["verifiedStatus"] = status(d)
                progress.progress((i+1)/len(selected))
                if row["verifiedStatus"] not in {"Not found", "withdrawn", "inactive", "deleted", "optedout", "opted out", "revoked"}:
                    raise ValueError("Withdrawal not yet verified; stopped remaining requests")
                time.sleep(0.5)
        except Exception as exc:
            st.session_state.cm_notice = str(exc)
        else:
            st.session_state.cm_notice = "Selected withdrawal requests completed; review refreshed listing."
        st.session_state.cm_results = results
        safe_refresh()
        st.rerun()

if st.session_state.cm_notice:
    st.info(st.session_state.cm_notice)
if st.session_state.cm_results:
    df = pd.DataFrame(st.session_state.cm_results)
    st.dataframe(df, use_container_width=True)
    st.download_button("Download withdrawal results", df.to_csv(index=False), "withdrawal_results.csv", "text/csv")

st.divider()
st.subheader("2. Add a new property")
st.caption("Use consumer-provided IHD details and move-in date under the CGI-approved consent process.")
rev = st.session_state.cm_form_revision
address = st.text_input("Property address / address identifier", key=f"address:{rev}")
postcode = st.text_input("Postcode", key=f"postcode:{rev}")
lookup_identity = (clean_address(address), clean_postcode(postcode))
if st.button("Find electricity MPAN", disabled=not all(lookup_identity) or st.session_state.cm_uncertain or bool(st.session_state.cm_new_key)):
    st.session_state.cm_inventory = None
    try:
        result = get_electricity_inventory(*lookup_identity)
        data = checked(result)
        device = data.get("device", {})
        mpan = str(device.get("importMpxn", ""))
        if not re.fullmatch(r"[0-9]{13}", mpan):
            raise ValueError("Inventory did not return a valid electricity MPAN")
        st.session_state.cm_inventory = (lookup_identity, device, mpan)
    except Exception as exc:
        st.error(str(exc))
inv = st.session_state.cm_inventory
if inv and inv[0] == lookup_identity:
    st.write("Returned electricity meter:", {k: inv[1].get(k) for k in ("addressIdentifier", "postCode", "uprn", "importMpxn")})
    ihd = st.text_input("Consumer IHD device ID", key=f"ihd:{rev}")
    move = st.date_input("Consumer move-in date", value=None, max_value=date.today(), key=f"move:{rev}")
    approved = st.checkbox("I verified the meter, checked for an existing consent and hold valid consumer consent evidence; CGI authorises manual creation", key=f"approved:{rev}")
    device_id = clean_device_id(ihd) if re.fullmatch(r"[0-9A-Fa-f:\-\s]+", ihd) else ""
    if st.button("Create pending consent", disabled=not(approved and device_id and move) or st.session_state.cm_uncertain or bool(st.session_state.cm_new_key)):
        try:
            fresh = list_consents()
            # Same-postcode records are shown for manual review; listing has no MPAN.
            same = [r for r in fresh if clean_postcode(r.get("postcode")) == lookup_identity[1] and status(r) in TARGETS]
            if same and not st.session_state.get(f"review:{rev}", False):
                st.warning("Existing Active/Pending consents share this postcode. Review them before creation.")
                st.dataframe(pd.DataFrame(same))
            else:
                st.session_state.cm_uncertain = True
                data = checked(create_manual_consent(inv[2], device_id, move))
                if isinstance(data, dict) and isinstance(data.get("data"), dict):
                    data = data["data"]
                key = data.get("consentKey") if isinstance(data, dict) else None
                if not valid_key(key):
                    raise ValueError("Creation outcome uncertain; reconcile before retrying")
                st.session_state.cm_new_key = key
                st.session_state.cm_uncertain = False
                safe_refresh()
                st.success("Consent record created. Verify and activate below.")
        except Exception as exc:
            st.error(str(exc))
    st.checkbox("I reviewed any existing consents at this postcode and confirmed this is not a duplicate", key=f"review:{rev}")

st.subheader("3. Activate a pending consent")
records = st.session_state.cm_records or []
pending_by_key = {r["consentKey"]: r for r in records if status(r) == "pending"}
new_key = st.session_state.cm_new_key
if new_key and new_key not in pending_by_key:
    pending_by_key[new_key] = {"address": "Newly created consent", "postcode": ""}
key = st.selectbox("Pending consent", [None]+list(pending_by_key), format_func=lambda k: "Select a consent" if k is None else f"{pending_by_key[k].get('address')} | {pending_by_key[k].get('postcode')} | {k}", key=f"activate:{st.session_state.cm_revision}")
confirmed = st.checkbox("I confirm valid consumer consent and the correct property", key=f"activate_auth:{st.session_state.cm_revision}:{key}")
if st.button("Verify and activate selected consent", disabled=not(key and confirmed) or st.session_state.cm_uncertain):
    try:
        fresh = list_consents()
        current = detail(key)
        listed = next((r for r in fresh if r["consentKey"] == key), None)
        if listed is None or identity(current) != identity(listed) or status(current) != "pending":
            raise ValueError("Pending consent could not be verified")
        if sum(status(r) == "active" for r in fresh) >= LIMIT:
            raise ValueError("Active allowance reached; withdraw an authorised consent first")
        st.session_state.cm_uncertain = True
        checked(activate_consent(key))
        if status(detail(key)) != "active":
            raise ValueError("Activation not yet verified; reconcile before retrying")
        st.session_state.cm_uncertain = False
        st.session_state.cm_notice = "Activation verified as Active."
        if key == new_key:
            st.session_state.cm_new_key = None
            st.session_state.cm_inventory = None
            st.session_state.cm_form_revision += 1
        safe_refresh()
        st.rerun()
    except Exception as exc:
        st.error(str(exc))

if st.session_state.cm_uncertain or st.session_state.cm_new_key:
    st.warning("An outstanding creation or activation exists. Refresh and reconcile it before starting another property.")
    if st.session_state.cm_new_key:
        st.write("Created consent key:", st.session_state.cm_new_key)
    reconciled = st.checkbox("I have checked the current API records and reconciled the outstanding operation", key=f"reconcile:{rev}")
    if st.button("Clear outstanding workflow / start another property", disabled=not reconciled):
        st.session_state.cm_uncertain = False
        st.session_state.cm_new_key = None
        st.session_state.cm_inventory = None
        st.session_state.cm_form_revision += 1
        safe_refresh()
        st.rerun()
