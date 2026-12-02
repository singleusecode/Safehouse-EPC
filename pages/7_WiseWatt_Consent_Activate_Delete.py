from __future__ import annotations

import re
import time
from datetime import date
from typing import Any, Optional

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
    page_title="WiseWatt Manual Consent",
    page_icon="✅",
    layout="wide",
)

st.title("✅ WiseWatt Manual Consent")

st.caption(
    "Retrieve the electricity MPAN for a property, create a manual "
    "WiseWatt consent record, and activate the resulting consentKey."
)


# ============================================================
# SECRETS
# ============================================================

def read_secret(name: str, default: str = "") -> str:
    try:
        return str(st.secrets.get(name, default)).strip()
    except Exception:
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


# ============================================================
# ADDITION — CONSENT MANAGEMENT
# ============================================================
import pandas as pd
import hashlib
from uuid import UUID


def consent_identity(address, postcode=""):
    address = str(address).strip()
    match = re.search(r"\b([A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2})\s*$", address, re.I)
    embedded = clean_postcode(match.group(1)) if match else ""
    postcode = clean_postcode(postcode) if postcode else embedded
    if embedded and postcode != embedded:
        return ("", "")
    if match:
        address = address[:match.start()]
    return (re.sub(r"[^a-z0-9]+", "", address.lower()), postcode)


def valid_key(value):
    try:
        return str(UUID(str(value))) == str(value).lower()
    except (ValueError, TypeError, AttributeError):
        return False


def manager_call(method, endpoint, payload=None):
    result = call_wisewatt(method, endpoint, payload=payload)
    st.session_state.setdefault("cm_logs", []).append((method + " " + endpoint.split(API_URL)[-1], result))
    return result


def list_consents():
    records = []
    # Discover the server's initial page number rather than assuming 0 or 1.
    result = manager_call("GET", CONSENT_ENDPOINT + "?pageSize=100")
    seen = set()
    while True:
        data = result.get("data")
        
        
        
        
        if not result["success"] or not isinstance(data, dict):
            raise ValueError("Consent listing failed: " + str(result.get("error_message")))
        page, pages, total = (data.get(k) for k in ("page", "pages", "total"))
        batch = data.get("records")
        st.write("HTTP status:", result.get("status_code"))

        st.write("Response keys:", list(data.keys()))

        st.write("Page:", page, type(page).__name__)
        st.write("Pages:", pages, type(pages).__name__)
        st.write("Total:", total, type(total).__name__)

        st.write("Records type:", type(batch).__name__)
        st.write("Previously seen pages:", seen)

        if isinstance(batch, list):
            st.write("Number of records:", len(batch))

        with st.expander("Raw consent API response"):
            st.json(data)
        
        
        
        if not isinstance(batch, list) or not all(isinstance(x, dict) for x in batch) or not all(isinstance(x, int) for x in (page, pages, total)) or page in seen:
            raise ValueError("Unexpected consent pagination response; no changes allowed.")
        seen.add(page)
        records.extend(batch)
        if len(records) == total:
            if len({r.get("consentKey") for r in records}) != total:
                raise ValueError("Duplicate consent keys in listing; refresh required.")
            return records
        if len(records) > total or len(seen) >= pages or not batch:
            raise ValueError("Incomplete consent listing; no changes allowed.")
        result = manager_call("GET", CONSENT_ENDPOINT + f"?page={page+1}&pageSize=100")


def match_properties(frame, records, address_col, postcode_col):
    rows = []
    for _, row in frame.iterrows():
        address = str(row[address_col])
        postcode = str(row[postcode_col]) if postcode_col else ""
        identity = consent_identity(address, postcode)
        matches = [r for r in records if all(identity) and consent_identity(r.get("address") or "", r.get("postcode") or "") == identity]
        if not matches:
            rows.append(dict(Address=address, Postcode=identity[1], Match="Unmatched — review", Status="Unknown", ConsentKey=""))
        else:
            for r in matches:
                rows.append(dict(Address=address, Postcode=identity[1], Match="Exact" if len(matches)==1 else "Multiple — review", Status=r.get("consentStatus", "Unknown"), ConsentKey=r.get("consentKey", "")))
    return pd.DataFrame(rows).drop_duplicates()


with st.expander("Consent manager — check, withdraw and add replacements", expanded=True):
    st.caption("Read-only checks first. Exact address/postcode matching only; unmatched or multiple records cannot be withdrawn here.")
    upload = st.file_uploader("Upload existing properties", type=["csv", "xlsx"], key="cm_upload")
    if upload is not None:
        try:
            frame = (pd.read_csv(upload, dtype=str, keep_default_na=False) if upload.name.lower().endswith(".csv") else pd.read_excel(upload, dtype=str, keep_default_na=False))
            cols = list(frame.columns)
            ac = st.selectbox("Address column", cols, index=next((i for i,c in enumerate(cols) if c.lower()=="address"),0), key="cm_ac")
            pc = st.selectbox("Postcode column (optional if included in address)", [None]+cols, index=next((i+1 for i,c in enumerate(cols) if c.lower().replace(" ","")=="postcode"),0), key="cm_pc")
            signature = (hashlib.sha256(upload.getvalue()).hexdigest(), ac, pc)
            if st.session_state.get("cm_signature") != signature:
                st.session_state.pop("cm_results", None)
                st.session_state["cm_signature"] = signature
            if st.button("Check consent status", key="cm_check"):
                st.session_state.pop("cm_results", None)
                with st.spinner("Retrieving all consent pages..."):
                    records = list_consents()
                    st.session_state["cm_results"] = match_properties(frame, records, ac, pc)
                    st.session_state["cm_counts"] = pd.Series([r.get("consentStatus", "Unknown") for r in records], dtype=str).value_counts().to_dict()
            results = st.session_state.get("cm_results")
            if results is not None:
                st.write("Account consent counts:", st.session_state.get("cm_counts"))
                st.dataframe(results, use_container_width=True)
                st.download_button("Download consent status CSV", results.to_csv(index=False), "consent_status.csv", "text/csv", key="cm_export")
                eligible = results[(results.Match=="Exact") & (results.Status.str.lower()=="active")]
                options = {r.ConsentKey: f"{r.Address} | {r.Postcode} | {r.ConsentKey}" for r in eligible.itertuples() if valid_key(r.ConsentKey)}
                selected = st.multiselect("Select active consents to withdraw", list(options), format_func=lambda k: options[k], key="cm_select")
                confirm = st.checkbox("I am authorised to withdraw these consents and understand collection will stop.", key="cm_confirm")
                phrase = st.text_input("Type WITHDRAW to confirm", key="cm_phrase")
                if st.button("Withdraw selected consents", disabled=not(selected and confirm and phrase=="WITHDRAW"), key="cm_delete"):
                    outcomes = []
                    for key in selected:
                        expected = eligible[eligible.ConsentKey==key].iloc[0]
                        check = manager_call("GET", f"{CONSENT_ENDPOINT}/{key}")
                        data = check.get("data") or {}
                        if not check["success"] or not isinstance(data,dict) or data.get("consentKey")!=key or str(data.get("consentStatus")).lower()!="active" or consent_identity(data.get("address") or "", data.get("postcode") or "")!=consent_identity(expected.Address, expected.Postcode):
                            outcomes.append((key,"Skipped: identity/status verification failed"))
                            continue
                        deletion = manager_call("DELETE", f"{CONSENT_ENDPOINT}/{key}")
                        after = manager_call("GET", f"{CONSENT_ENDPOINT}/{key}")
                        status = (after.get("data") or {}).get("consentStatus", "Unknown") if isinstance(after.get("data"),dict) else "Unknown"
                        outcomes.append((key, f"DELETE HTTP {deletion['status_code']}; verification HTTP {after['status_code']}; status {status}"))
                    st.session_state["cm_outcomes"] = outcomes
                    st.session_state.pop("cm_results", None)
                    st.rerun()
        except Exception as exc:
            st.error(str(exc))
    if st.session_state.get("cm_outcomes"):
        st.dataframe(pd.DataFrame(st.session_state["cm_outcomes"], columns=["ConsentKey","Outcome"]))
        st.warning("Refresh consent status before further changes. Withdrawal does not prove commercial capacity has been released.")
    st.subheader("Add replacement property")
    st.caption("Use a verified electricity MPAN and the consumer's actual IHD ID and move-in date. The original inventory lookup below can help identify the MPAN.")
    with st.form("cm_create_form"):
        new_mpan = st.text_input("Verified electricity MPAN")
        new_ihd = st.text_input("Consumer IHD device ID")
        new_date = st.date_input("Consumer move-in date", value=None, max_value=date.today())
        authorised = st.checkbox("Consumer consent evidence is held and the manual consent process is authorised by CGI.")
        if st.form_submit_button("Create replacement consent"):
            if not authorised or not re.fullmatch(r"[0-9]{13}",new_mpan.strip()) or not clean_device_id(new_ihd) or not new_date:
                st.error("Valid MPAN, IHD ID, move-in date and authorisation are required.")
            elif st.session_state.get("cm_created_key") or st.session_state.get("cm_create_uncertain"):
                st.error("Resolve the previous creation attempt before creating another consent.")
            else:
                st.session_state["cm_create_uncertain"] = True
                result = manager_call("POST", MANUAL_CONSENT_ENDPOINT, {"mpan":new_mpan.strip(),"deviceId":clean_device_id(new_ihd),"moveInDate":new_date.isoformat()})
                data = result.get("data") or {}
                key = data.get("consentKey") if isinstance(data,dict) else None
                if result["success"] and valid_key(key):
                    st.session_state["cm_created_key"] = key
                    st.session_state["cm_create_uncertain"] = False
                    st.success("Consent created. Review before activation.")
                else:
                    st.error("Creation not confirmed. Review diagnostics and reconcile with WiseWatt before retrying.")
    key = st.session_state.get("cm_created_key")
    if key:
        st.write("Replacement consent key:", key)
        if st.button("Check replacement consent", key="cm_new_check"):
            st.session_state["cm_new_status"] = manager_call("GET", f"{CONSENT_ENDPOINT}/{key}")
        if st.session_state.get("cm_new_status"):
            st.json(st.session_state["cm_new_status"].get("data"))
        accept = st.checkbox("Consumer has accepted consent for this replacement property.", key="cm_accept")
        if st.button("Activate replacement consent", disabled=not accept, key="cm_activate"):
            check = manager_call("GET", f"{CONSENT_ENDPOINT}/{key}")
            data = check.get("data") or {}
            if check["success"] and isinstance(data,dict) and data.get("consentKey")==key and str(data.get("consentStatus")).lower()=="pending":
                manager_call("PUT", f"{CONSENT_ENDPOINT}/{key}")
                st.session_state["cm_new_status"] = manager_call("GET", f"{CONSENT_ENDPOINT}/{key}")
                st.json(st.session_state["cm_new_status"].get("data"))
            else:
                st.warning("Activation skipped: consent is not verified as pending.")
    if key or st.session_state.get("cm_create_uncertain"):
        reconciled = st.checkbox("I have reconciled the previous attempt in WiseWatt and saved its consent key if created.", key="cm_reconciled")
        if st.button("Clear replacement workflow", disabled=not reconciled, key="cm_clear"):
            for name in ("cm_created_key","cm_create_uncertain","cm_new_status"):
                st.session_state.pop(name,None)
            st.rerun()
    if st.checkbox("Show consent manager API diagnostics", key="cm_debug"):
        for label, result in st.session_state.get("cm_logs", []):
            show_debug(label, result)

st.divider()

# ============================================================
# SESSION STATE
# ============================================================
if (
    "manual_property_address"
    not in st.session_state
):
    st.session_state[
        "manual_property_address"
    ] = None


if (
    "manual_property_postcode"
    not in st.session_state
):
    st.session_state[
        "manual_property_postcode"
    ] = None
    
if "manual_mpan" not in st.session_state:
    st.session_state.manual_mpan = None

if "manual_consent_key" not in st.session_state:
    st.session_state.manual_consent_key = None

if "manual_inventory" not in st.session_state:
    st.session_state.manual_inventory = None


# ============================================================
# STEP 1 — PROPERTY
# ============================================================

st.subheader("1. Property and MPAN")

st.write(
    "Enter the full property address and postcode. "
    "WiseWatt will use these details to identify the "
    "electricity smart meter and retrieve the MPAN."
)

address = st.text_input(
    "Property address",
    placeholder="e.g. 29 Calluna Close, Merthyr Tydfil",
    key="property_address",
)

postcode = st.text_input(
    "Postcode",
    placeholder="e.g. CF47 9XX",
    key="property_postcode",
)

debug_mode = st.checkbox(
    "Show API diagnostics",
)


if st.button(
    "Find electricity smart meter",
    type="primary",
    use_container_width=True,
):

    # --------------------------------------------------------
    # CLEAN INPUT
    # --------------------------------------------------------

    cleaned_address = clean_address(
        address
    )

    cleaned_postcode = clean_postcode(
        postcode
    )

    # --------------------------------------------------------
    # VALIDATE
    # --------------------------------------------------------

    if not cleaned_address:

        st.error(
            "Enter the property address."
        )

        st.stop()

    if not cleaned_postcode:

        st.error(
            "Enter the postcode."
        )

        st.stop()

    # --------------------------------------------------------
    # CLEAR PREVIOUS PROPERTY
    # --------------------------------------------------------

    st.session_state[
        "manual_mpan"
    ] = None

    st.session_state[
        "manual_inventory"
    ] = None

    st.session_state[
        "manual_consent_key"
    ] = None

    # --------------------------------------------------------
    # INVENTORY LOOKUP
    # --------------------------------------------------------

    with st.spinner(
        "Searching WiseWatt/DCC inventory..."
    ):

        inventory_result = (
            get_electricity_inventory(
                address=cleaned_address,
                postcode=cleaned_postcode,
            )
        )

    st.session_state[
        "manual_inventory"
    ] = inventory_result

    # --------------------------------------------------------
    # DEBUG
    # --------------------------------------------------------

    if debug_mode:

        show_debug(
            "POST /inventory/manual",
            inventory_result,
        )

    # --------------------------------------------------------
    # FAILED
    # --------------------------------------------------------

    if not inventory_result[
        "success"
    ]:

        st.error(
            "WiseWatt could not identify an "
            "electricity smart meter for this property."
        )

        error_code = (
            inventory_result.get(
                "error_code"
            )
        )

        error_message = (
            inventory_result.get(
                "error_message"
            )
        )

        if error_code:

            st.write(
                "**WiseWatt/DCC error code:**",
                error_code,
            )

        if error_message:

            st.write(
                "**Error message:**",
                error_message,
            )

        st.stop()

    # --------------------------------------------------------
    # EXTRACT DEVICE
    # --------------------------------------------------------

    inventory_data = (
        inventory_result.get(
            "data"
        )
        or {}
    )

    device = (
        inventory_data.get(
            "device"
        )
        or {}
    )

    mpan = str(
        device.get(
            "importMpxn",
            "",
        )
    ).strip()

    # --------------------------------------------------------
    # CHECK MPAN
    # --------------------------------------------------------

    if not mpan:

        st.error(
            "WiseWatt found the property but "
            "did not return an electricity MPAN."
        )

        st.stop()

    # --------------------------------------------------------
    # STORE PROPERTY
    # --------------------------------------------------------

    st.session_state[
        "manual_mpan"
    ] = mpan

    st.session_state[
        "manual_property_address"
    ] = cleaned_address

    st.session_state[
        "manual_property_postcode"
    ] = cleaned_postcode

    st.success(
        "Electricity smart meter found."
    )

    st.rerun()

# ============================================================
# DISPLAY INVENTORY
# ============================================================

inventory_result = (
    st.session_state.get(
        "manual_inventory"
    )
)

mpan = (
    st.session_state.get(
        "manual_mpan"
    )
)

stored_address = (
    st.session_state.get(
        "manual_property_address"
    )
)

stored_postcode = (
    st.session_state.get(
        "manual_property_postcode"
    )
)


if (
    inventory_result
    and inventory_result.get(
        "success"
    )
):

    data = (
        inventory_result.get(
            "data"
        )
        or {}
    )

    device = (
        data.get(
            "device"
        )
        or {}
    )

    st.markdown(
        "### Property identified"
    )

    col1, col2 = (
        st.columns(2)
    )

    with col1:

        st.write(
            "**Input address:**",
            stored_address,
        )

        st.write(
            "**Input postcode:**",
            stored_postcode,
        )

        st.write(
            "**MPAN:**",
            mpan,
        )

    with col2:

        st.write(
            "**Device status:**",
            device.get(
                "deviceStatus"
            ),
        )

        st.write(
            "**Device ID:**",
            device.get(
                "deviceId"
            ),
        )

        st.write(
            "**Commissioned:**",
            device.get(
                "dateCommissioned"
            ),
        )

    st.write(
        "**DCC address:**",
        device.get(
            "addressIdentifier"
        ),
    )

    st.write(
        "**DCC postcode:**",
        (
            device.get(
                "postcode"
            )
            or device.get(
                "postCode"
            )
        ),
    )

    # Optional extra information

    with st.expander(
        "Smart meter details"
    ):

        st.write(
            "**Device type:**",
            device.get(
                "deviceType"
            ),
        )

        st.write(
            "**Manufacturer:**",
            device.get(
                "deviceManufacturer"
            ),
        )

        st.write(
            "**Model:**",
            device.get(
                "deviceModel"
            ),
        )

        st.write(
            "**SMETS version:**",
            device.get(
                "smetschtsVersion"
            ),
        )

        st.write(
            "**Firmware:**",
            device.get(
                "deviceFirmwareVersion"
            ),
        )

        st.write(
            "**CPL status:**",
            device.get(
                "cplStatus"
            ),
        )

        st.write(
            "**UPRN:**",
            device.get(
                "uprn"
            ),
        )


# ============================================================
# STEP 3 — ACTIVATE
# ============================================================

consent_key = (
    st.session_state.get(
        "manual_consent_key"
    )
)


if consent_key:

    st.divider()

    st.subheader(
        "3. Activate consent"
    )

    st.write(
        "**Consent key:**",
        consent_key,
    )

    activation_confirmed = (
        st.checkbox(
            (
                "The consumer has accepted consent "
                "and this record can now be activated."
            ),
            key="activation_confirmed",
        )
    )

    if st.button(
        "Activate WiseWatt consent",
        type="primary",
        use_container_width=True,
    ):

        if not activation_confirmed:

            st.error(
                "Confirm consumer acceptance "
                "before activating consent."
            )

            st.stop()

        with st.spinner(
            "Activating consent..."
        ):

            activate_result = (
                activate_consent(
                    consent_key
                )
            )

        if debug_mode:

            show_debug(
                "PUT /consent/{consentKey}",
                activate_result,
            )

        if not activate_result[
            "success"
        ]:

            st.error(
                "WiseWatt consent activation failed."
            )

            st.write(
                activate_result.get(
                    "error_message"
                )
            )

            st.stop()

        st.success(
            "Consent activation request succeeded."
        )

        # -----------------------------------------------
        # Confirm actual consent status
        # -----------------------------------------------

        with st.spinner(
            "Confirming consent status..."
        ):

            check_result = (
                get_consent(
                    consent_key
                )
            )

        if debug_mode:

            show_debug(
                "GET /consent/{consentKey}",
                check_result,
            )

        if check_result[
            "success"
        ]:

            consent_data = (
                check_result.get(
                    "data"
                )
                or {}
            )

            consent_status = (
                consent_data.get(
                    "consentStatus"
                )
            )

            st.write(
                "**Consent status:**",
                consent_status,
            )

            if (
                str(
                    consent_status
                ).lower()
                == "active"
            ):

                st.success(
                    "✅ WiseWatt consent is ACTIVE."
                )

                st.info(
                    "This consentKey can now be "
                    "used with POST /history to "
                    "request smart-meter consumption data."
                )

            else:

                st.warning(
                    "The activation request succeeded, "
                    "but the consent record is not yet "
                    "reporting ACTIVE."
                )

        else:

            st.warning(
                "Activation succeeded, but the "
                "consent status could not be "
                "confirmed automatically."
            )


# ============================================================
# RESET
# ============================================================
if st.button(
    "Clear current property / consent"
):

    st.session_state[
        "manual_mpan"
    ] = None

    st.session_state[
        "manual_inventory"
    ] = None

    st.session_state[
        "manual_consent_key"
    ] = None

    st.session_state[
        "manual_property_address"
    ] = None

    st.session_state[
        "manual_property_postcode"
    ] = None

    st.rerun()


# st.divider()

# with st.expander(
#     "Reset"
# ):

#     st.caption(
#         "This clears local Streamlit state only. "
#         "It does not delete anything from WiseWatt."
#     )

#     if st.button(
#         "Clear current property / consent"
#     ):

#         st.session_state[
#             "manual_mpan"
#         ] = None

#         st.session_state[
#             "manual_inventory"
#         ] = None

#         st.session_state[
#             "manual_consent_key"
#         ] = None

#         st.rerun()