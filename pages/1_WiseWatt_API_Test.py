
import time
from datetime import date, datetime, time as dt_time, timezone

import pandas as pd
import requests
import streamlit as st
import truststore

truststore.inject_into_ssl()

st.set_page_config(
    page_title="WiseWatt Consent & History",
    page_icon="⚡",
    layout="wide",
)

DEFAULT_URL = "https://api.wisewatt.uk.cgi.com/api/v1"


# ---------------------------------------
# Configuration
# ---------------------------------------

def get_secret(name, default=""):
    try:
        return str(st.secrets.get(name, default)).strip()
    except Exception:
        return default


base_url = get_secret(
    "WISEWATT_API_URL", DEFAULT_URL
).rstrip("/")

api_key = get_secret("WISEWATT_API_KEY")

if not api_key:
    st.error("WISEWATT_API_KEY is missing.")
    st.stop()

if not api_key.lower().startswith("bearer "):
    api_key = f"Bearer {api_key}"

headers = {
    "wisewatt-api-key-token": api_key,
    "Accept": "application/json",
    "Content-Type": "application/json",
}


def api_request(method, endpoint, **kwargs):
    try:
        response = requests.request(
            method,
            f"{base_url}{endpoint}",
            headers=headers,
            timeout=45,
            verify=True,
            **kwargs,
        )

        try:
            body = response.json()
        except ValueError:
            body = {"rawResponse": response.text[:1000]}

        if not response.ok:
            raise RuntimeError(
                f"HTTP {response.status_code}: {body}"
            )

        if isinstance(body, dict) and body.get("errorCode"):
            raise RuntimeError(
                f"WiseWatt error: {body['errorCode']}"
            )

        return response.status_code, body

    except requests.RequestException as exc:
        raise RuntimeError(str(exc)) from exc


# ---------------------------------------
# Consent discovery
# ---------------------------------------

def get_all_consents():
    records = []
    page = 1

    while True:
        status, body = api_request(
            "GET",
            "/consent",
            params={
                "page": page,
                "pageSize": 100,
            },
        )

        if not isinstance(body, dict):
            raise RuntimeError(
                "Unexpected consent list response."
            )

        page_records = body.get("records", [])

        if not isinstance(page_records, list):
            raise RuntimeError(
                "Consent records are not a list."
            )

        records.extend(page_records)

        pages = int(body.get("pages", 1))

        if page >= pages:
            break

        page += 1

    return records


def get_consent_details(consent_key):
    status, body = api_request(
        "GET",
        f"/consent/{consent_key}",
    )
    return body


# ---------------------------------------
# History
# ---------------------------------------

def utc_iso(day):
    return datetime.combine(
        day, dt_time.min, tzinfo=timezone.utc
    ).isoformat().replace("+00:00", "Z")


def submit_history(consent_key, fuel, start, end):
    payload = {
        "consentKey": consent_key,
        "meterType": fuel,
        "dataType": "activeImport",
        "startDateTime": utc_iso(start),
        "endDateTime": utc_iso(end),
    }

    status, body = api_request(
        "POST",
        "/history",
        json=payload,
    )

    history_key = body.get("historyKey")

    if not history_key:
        raise RuntimeError(
            f"No historyKey returned: {body}"
        )

    return history_key


def fetch_history(history_key, fuel):
    expected_field = (
        "activeImportElec"
        if fuel == "electricity"
        else "activeImportGas"
    )

    for attempt in range(12):
        status, body = api_request(
            "GET",
            f"/history/{history_key}",
        )

        if status == 202:
            if attempt < 11:
                time.sleep(10)
            continue

        if not isinstance(body, dict):
            raise RuntimeError(
                "Unexpected history response."
            )

        readings = body.get(expected_field)

        if readings is None:
            raise RuntimeError(
                f"No {expected_field} field returned: {body}"
            )

        if not isinstance(readings, list):
            raise RuntimeError(
                "Unexpected readings format."
            )

        return pd.json_normalize(readings)

    raise RuntimeError(
        "History is still processing. Retry later."
    )


# ---------------------------------------
# Streamlit interface
# ---------------------------------------

st.title("⚡ WiseWatt Existing Consent Lookup")

st.caption(
    "Retrieve all existing consent records, "
    "inspect their status, and download meter history."
)

with st.sidebar:
    st.header("API configuration")
    st.code(base_url)
    st.success("API key configured")

    st.divider()

    start_date = st.date_input(
        "History start date",
        value=date(2026, 9, 1),
    )

    end_date = st.date_input(
        "History end date",
        value=date(2026, 10, 1),
    )

    fuel_choice = st.selectbox(
        "Meters",
        [
            "Electricity and gas",
            "Electricity only",
            "Gas only",
        ],
    )

fuel_types = {
    "Electricity and gas": ["electricity", "gas"],
    "Electricity only": ["electricity"],
    "Gas only": ["gas"],
}[fuel_choice]


# ---------------------------------------
# Step 1: List consent records
# ---------------------------------------

st.subheader("1. Find existing consent records")

if st.button(
    "Retrieve all consent records",
    type="primary",
):
    try:
        with st.spinner(
            "Retrieving consent records from WiseWatt..."
        ):
            records = get_all_consents()

        st.session_state["consent_records"] = records

        st.success(
            f"Retrieved {len(records)} consent records."
        )

    except RuntimeError as exc:
        st.error(str(exc))


records = st.session_state.get(
    "consent_records", []
)

if records:
    df = pd.DataFrame(records)

    # Display records, but do not expose consent keys
    # in the overview table.
    display_df = df.drop(
        columns=["consentKey"],
        errors="ignore",
    )

    st.dataframe(
        display_df,
        use_container_width=True,
    )

    if "consentStatus" in df.columns:
        st.write("Consent status summary")
        st.dataframe(
            df["consentStatus"]
            .value_counts(dropna=False)
            .rename_axis("Status")
            .reset_index(name="Count"),
            use_container_width=True,
        )

    # Select the record by index, retaining its key internally.
    options = list(range(len(records)))

    def record_label(index):
        record = records[index]

        return (
            f"{record.get('address', 'Unknown address')} | "
            f"{record.get('postcode', '')} | "
            f"{record.get('consentStatus', 'Unknown')}"
        )

    selected_index = st.selectbox(
        "Select the property",
        options=options,
        format_func=record_label,
    )

    selected_record = records[selected_index]
    selected_key = selected_record.get("consentKey")

    # ---------------------------------------
    # Step 2: Inspect consent
    # ---------------------------------------

    st.subheader("2. Inspect selected consent")

    if st.button("Get consent details"):
        if not selected_key:
            st.error(
                "Selected record has no consentKey."
            )
        else:
            try:
                with st.spinner(
                    "Retrieving consent details..."
                ):
                    details = get_consent_details(
                        selected_key
                    )

                st.session_state[
                    "selected_consent_details"
                ] = details

                st.session_state[
                    "selected_consent_key"
                ] = selected_key

            except RuntimeError as exc:
                st.error(str(exc))

    details = st.session_state.get(
        "selected_consent_details"
    )

    details_key = st.session_state.get(
        "selected_consent_key"
    )

    # Only show details if they belong to the
    # currently selected record.
    if details and details_key == selected_key:
        st.json({
            k: v
            for k, v in details.items()
            if k != "consentKey"
        })

        status = details.get(
            "consentStatus",
            selected_record.get("consentStatus"),
        )

        if status == "Active":
            st.success("Consent is Active.")
        else:
            st.warning(
                f"Consent status: {status}. "
                "Historical access may not be permitted."
            )

        # ---------------------------------------
        # Step 3: Download consumption
        # ---------------------------------------

        st.subheader("3. Download historical consumption")

        if st.button(
            "Request and download consumption",
            type="primary",
        ):
            if status != "Active":
                st.error(
                    "The selected consent is not Active."
                )
            elif start_date >= end_date:
                st.error(
                    "End date must be after start date."
                )
            else:
                st.session_state["history_downloads"] = {}
                st.session_state["history_keys"] = {}

                for fuel in fuel_types:
                    try:
                        with st.spinner(
                            f"Requesting {fuel} history..."
                        ):
                            history_key = submit_history(
                                selected_key,
                                fuel,
                                start_date,
                                end_date,
                            )

                        st.session_state[
                            "history_keys"
                        ][fuel] = history_key

                        st.info(
                            f"{fuel.title()} request accepted."
                        )

                        with st.spinner(
                            f"Retrieving {fuel} readings..."
                        ):
                            data = fetch_history(
                                history_key,
                                fuel,
                            )

                        if data.empty:
                            st.warning(
                                f"No {fuel} readings returned."
                            )
                            continue

                        st.success(
                            f"{fuel.title()}: "
                            f"{len(data)} readings retrieved."
                        )

                        st.dataframe(
                            data.head(20),
                            use_container_width=True,
                        )

                        st.session_state[
                            "history_downloads"
                        ][fuel] = data.to_csv(
                            index=False
                        ).encode("utf-8")

                    except RuntimeError as exc:
                        st.error(
                            f"{fuel.title()}: {exc}"
                        )

        downloads = st.session_state.get(
            "history_downloads", {}
        )

        if downloads:
            st.subheader("4. Download CSV files")

            for fuel, csv_bytes in downloads.items():
                st.download_button(
                    f"Download {fuel.title()} CSV",
                    data=csv_bytes,
                    file_name=(
                        f"wisewatt_{fuel}_history.csv"
                    ),
                    mime="text/csv",
                    key=f"download_{fuel}",
                )

        history_keys = st.session_state.get(
            "history_keys", {}
        )

        if history_keys:
            with st.expander(
                "History request identifiers"
            ):
                st.json(history_keys)

elif "consent_records" in st.session_state:
    st.warning(
        "WiseWatt returned zero consent records "
        "for this API account."
    )
