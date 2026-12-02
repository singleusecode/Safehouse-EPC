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

    if not response.ok:
        st.error(f"HTTP Status: {response.status_code}")

        try:
            st.json(response.json())
        except ValueError:
            st.code(response.text)

     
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

    # Display information returned by WiseWatt
    st.subheader("Consent information")

    st.json({
        "address": record.get("address"),
        "postcode": record.get("postcode"),
        "consentStatus": details.get("consentStatus"),
        "consentStartDate": record.get("startDate"),
        "consentExpiry": record.get("consentExpiry"),
        "moveInDate": details.get("moveInDate"),
        "electricityMeterPresent": details.get(
            "electricityMeterPresent"
        ),
        "gasMeterPresent": details.get(
            "gasMeterPresent"
        )
    })

    if details.get("consentStatus", "").lower() != "active":
        raise ValueError("Consent is not active.")

    fuels = []

    if details.get("electricityMeterPresent") is True:
        fuels.append("electricity")

    if details.get("gasMeterPresent") is True:
        fuels.append("gas")

    if not fuels:
        raise ValueError("No available meters.")

    move_in_date = pd.to_datetime(
        details["moveInDate"], utc=True
    )

    consent_start_date = pd.to_datetime(
        record["startDate"], utc=True
    )

    if pd.isna(move_in_date) or pd.isna(consent_start_date):
        raise ValueError("Missing consent or move-in date.")

    end_date = pd.Timestamp(
        datetime.now(timezone.utc)
    ).normalize()

    earliest_date = max(
        move_in_date,
        consent_start_date - pd.DateOffset(months=12),
        end_date - pd.DateOffset(months=12)
    )

    if earliest_date >= end_date:
        raise ValueError("No valid historical date range.")

    st.write(f"Latest date: {end_date}")
    st.write(f"Earliest requested date: {earliest_date}")

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    property_name = (
        house_number.strip().upper()
        + "_"
        + postcode.replace(" ", "").upper()
    )

    results = []

    for fuel in fuels:

        st.subheader(f"{fuel.capitalize()} download")

        cursor = end_date
        rows = []
        successful_batches = 0
        earliest_downloaded = None
        error = None

        filename = OUTPUT_DIR / (
            f"{property_name}_{fuel}.csv"
        )

        while cursor > earliest_date:

            start = max(
                cursor - pd.DateOffset(months=1),
                earliest_date
            )
            
            # Do not allow a single request to cross
            # the consent start date.
            if start < consent_start_date < cursor:
                start = consent_start_date
            
            
            
            st.write(
                f"Downloading {fuel}: "
                f"{start.date()} to {cursor.date()}"
            )

            try:
                batch = download_month(
                    consent_key,
                    fuel,
                    start,
                    cursor
                )

                if batch:
                    rows = batch + rows

                    df = pd.DataFrame(rows).drop_duplicates()

                    df.to_csv(filename, index=False)

                    earliest_downloaded = start
                    successful_batches += 1

                    st.success(
                        f"Saved {fuel}: "
                        f"{len(df):,} total readings"
                    )

                else:
                    st.warning("No readings returned.")

                cursor = start

            except Exception as e:

                error = str(e)

                st.error(
                    f"Stopped {fuel} download: "
                    f"{start.date()} to {cursor.date()}"
                )

                st.error(error)

                break

        results.append({
            "Fuel": fuel,
            "Successful batches": successful_batches,
            "Readings": len(
                pd.DataFrame(rows).drop_duplicates()
            ),
            "Earliest successful batch": (
                str(earliest_downloaded.date())
                if earliest_downloaded is not None
                else "None"
            ),
            "Status": (
                "Partial" if error and successful_batches
                else "Failed" if error
                else "Completed" if successful_batches
                else "No data"
            ),
            "Error": error or ""
        })

    st.subheader("Download summary")
    st.dataframe(pd.DataFrame(results))

    return results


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