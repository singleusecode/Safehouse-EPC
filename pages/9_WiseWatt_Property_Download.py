import streamlit as st
import requests
import pandas as pd
import time
import re

from datetime import datetime, timezone
from pathlib import Path


# Configuration
API_URL = st.secrets["WISEWATT_API_URL"].rstrip("/")
API_KEY = st.secrets["WISEWATT_API_KEY"]

HEADERS = {
    "wisewatt-api-key-token": f"Bearer {API_KEY}",
    "Content-Type": "application/json",
    "Accept": "application/json"
}

MONTHS = 12
POLL_INTERVAL = 60
MAX_POLLS = 10

OUTPUT_DIR = Path("downloads")


# API request
def api_call(method, endpoint, **kwargs):

    response = requests.request(
        method,
        API_URL + endpoint,
        headers=HEADERS,
        timeout=90,
        **kwargs
    )

    response.raise_for_status()
    data = response.json()

    if isinstance(data, dict) and data.get("errorCode"):
        raise RuntimeError(str(data))

    return response.status_code, data


# Find active consent
def find_consent(house_number, postcode):

    postcode = postcode.replace(" ", "").upper()
    house_number = house_number.strip().upper()

    records = []
    page = 1

    while True:

        _, data = api_call(
            "GET",
            "/consent",
            params={"page": page, "pageSize": 100}
        )

        batch = data.get("data", data.get("records"))

        if not isinstance(batch, list):
            raise ValueError("Invalid consent response.")

        if data["page"] != page:
            raise ValueError("Unexpected page number.")

        records.extend(batch)

        if page >= data["pages"]:
            break

        page += 1

    if len(records) != data["total"]:
        raise ValueError("Incomplete consent listing.")

    matches = []

    for record in records:

        address = record.get("address", "").upper()

        number = re.match(
            r"^\s*(\d+[A-Z]?)(?=\s|,|$)",
            address
        )

        if (
            number
            and number.group(1) == house_number
            and record.get("postcode", "").replace(
                " ", ""
            ).upper() == postcode
            and record.get(
                "consentStatus", ""
            ).lower() == "active"
        ):
            matches.append(record)

    if len(matches) != 1:
        raise ValueError(
            f"Expected one active consent, "
            f"found {len(matches)}."
        )

    return matches[0]


# Download one monthly batch
def download_month(consent_key, fuel, start, end):

    _, data = api_call(
        "POST",
        "/history",
        json={
            "consentKey": consent_key,
            "meterType": fuel,
            "dataType": "activeImport",
            "startDateTime": start.isoformat().replace(
                "+00:00", "Z"
            ),
            "endDateTime": end.isoformat().replace(
                "+00:00", "Z"
            )
        }
    )

    history_key = data["historyKey"]

    field = (
        "activeImportElec"
        if fuel == "electricity"
        else "activeImportGas"
    )

    for attempt in range(MAX_POLLS):

        status, data = api_call(
            "GET",
            f"/history/{history_key}"
        )

        if status == 200:
            return data[field]

        if status == 202:
            time.sleep(POLL_INTERVAL)
        else:
            raise RuntimeError(
                f"Unexpected status: {status}"
            )

    raise TimeoutError(
        f"History request timed out: {history_key}"
    )


# Download property data
def download_property(house_number, postcode):

    record = find_consent(house_number, postcode)
    consent_key = record["consentKey"]

    _, details = api_call(
        "GET",
        f"/consent/{consent_key}"
    )

    if details.get("consentStatus", "").lower() != "active":
        raise ValueError("Consent is not active.")

    st.success(f"Property found: {record['address']}")

    fuels = []

    if details.get("electricityMeterPresent") is True:
        fuels.append("electricity")

    if details.get("gasMeterPresent") is True:
        fuels.append("gas")

    if not fuels:
        raise ValueError("No available meters.")

    # Automatically calculate dates at runtime
    end_date = pd.Timestamp(
        datetime.now(timezone.utc)
    ).normalize()

    start_date = end_date - pd.DateOffset(months=MONTHS)

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    property_name = (
        house_number.strip().upper()
        + "_"
        + postcode.replace(" ", "").upper()
    )

    for fuel in fuels:

        cursor = start_date
        rows = []

        filename = OUTPUT_DIR / (
            f"{property_name}_{fuel}.csv"
        )

        while cursor < end_date:

            finish = min(
                cursor + pd.DateOffset(months=1),
                end_date
            )

            st.write(
                f"Downloading {fuel}: "
                f"{cursor.date()} to {finish.date()}"
            )

            batch = download_month(
                consent_key,
                fuel,
                cursor,
                finish
            )

            rows.extend(batch)

            # Save after every successful monthly batch
            pd.DataFrame(rows).drop_duplicates().to_csv(
                filename,
                index=False
            )

            cursor = finish

        st.success(
            f"Saved {fuel}: {filename}"
        )


# Streamlit interface
st.title("WiseWatt Property Data Download")

house_number = st.text_input("House number")
postcode = st.text_input("Postcode")

if st.button("Download Data", type="primary"):

    if not re.fullmatch(
        r"\d+[A-Za-z]?", house_number.strip()
    ) or not postcode.strip():

        st.error("Enter a valid house number and postcode.")

    else:

        try:
            with st.spinner("Downloading property data..."):

                download_property(
                    house_number,
                    postcode
                )

            st.success("Download completed.")

        except Exception as e:
            st.error(str(e))