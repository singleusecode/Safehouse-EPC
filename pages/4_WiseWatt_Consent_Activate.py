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