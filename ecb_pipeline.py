#!/usr/bin/env python3
"""
ECB (European Central Bank) Data Pipeline.

Fetches Eurozone financial and monetary data from the ECB Data Portal API.
Completely keyless — no API key required.

Series collected:
  Policy rates    ECB main refinancing, deposit facility, marginal lending (daily)
  Interbank rates Euribor 1M, 3M, 6M, 12M (monthly)
  Exchange rates  EUR/USD, EUR/GBP, EUR/JPY, EUR/CHF, EUR/CNY (daily)
  Inflation       HICP all items, energy, food, core YoY (monthly, HICP dataflow)
  Yield curve     Eurozone 2Y, 5Y, 10Y, 20Y AAA govt bond yields (business daily)

Exit code: 1 when any series is missing, unparsable, or stale (newest
observation older than MAX_AGE_DAYS for its frequency).

CLI:
  python ecb_pipeline.py             # last 5 years
  python ecb_pipeline.py --backfill  # full available history (1999+)

Outputs:
  storage/raw/ecb/ecb_rates_{mode}_{YYYYMMDD}.parquet
"""

import argparse
import datetime
import io
import os
import sys
import time

import pandas as pd
import requests
from storage_utils import write_partitioned

BASE_URL        = "https://data-api.ecb.europa.eu/service/data"
ECB_DIR         = os.path.join("storage", "raw", "ecb")
REQUEST_INTERVAL = 1.0
MAX_RETRIES     = 3

# (flow, key, series_name, unit). The first key component is the frequency
# (D daily, B business-daily, M monthly), which sets the staleness limit below.
#
# Fixed 2026-12-14 -- every one of these was silently wrong while the step PASSed:
#   - the three key rates and Euribor 12M 404'd on every run and were never stored
#     (key rates have no monthly series: D gives the rate in force each day; the
#     codes are MRR_RT -- minimum bid rate before 2008-10, fixed rate after; MRR_FR
#     starts 2008-10 -- and MLFR, not MLF_RT;
#     Euribor 12M is EURIBOR1YD_, not EURIBOR12MD_);
#   - HICP froze at 2025-12: the ECB moved it from the ICP dataflow to HICP
#     (COICOP 2018, suffix 4D0) and the old keys still answer 200 with old data;
#   - "HICP Energy YoY" was item 050000, which is furnishings and household
#     equipment in both classifications. Energy is the NRGY00 special aggregate.
SERIES = [
    # ECB policy rates: the rate in force on each calendar day
    ("FM", "D.U2.EUR.4F.KR.MRR_RT.LEV",    "ECB Main Refinancing Rate",    "Percent per annum"),
    ("FM", "D.U2.EUR.4F.KR.DFR.LEV",        "ECB Deposit Facility Rate",    "Percent per annum"),
    ("FM", "D.U2.EUR.4F.KR.MLFR.LEV",       "ECB Marginal Lending Rate",    "Percent per annum"),
    # Euribor (monthly average)
    ("FM", "M.U2.EUR.RT.MM.EURIBOR1MD_.HSTA",  "Euribor 1M",  "Percent per annum"),
    ("FM", "M.U2.EUR.RT.MM.EURIBOR3MD_.HSTA",  "Euribor 3M",  "Percent per annum"),
    ("FM", "M.U2.EUR.RT.MM.EURIBOR6MD_.HSTA",  "Euribor 6M",  "Percent per annum"),
    ("FM", "M.U2.EUR.RT.MM.EURIBOR1YD_.HSTA",  "Euribor 12M", "Percent per annum"),
    # Eurozone govt bond yields — AAA-rated (monthly, yield curve model)
    ("YC", "B.U2.EUR.4F.G_N_A.SV_C_YM.SR_2Y",  "Eurozone AAA Govt Bond 2Y",  "Percent per annum"),
    ("YC", "B.U2.EUR.4F.G_N_A.SV_C_YM.SR_5Y",  "Eurozone AAA Govt Bond 5Y",  "Percent per annum"),
    ("YC", "B.U2.EUR.4F.G_N_A.SV_C_YM.SR_10Y", "Eurozone AAA Govt Bond 10Y", "Percent per annum"),
    ("YC", "B.U2.EUR.4F.G_N_A.SV_C_YM.SR_20Y", "Eurozone AAA Govt Bond 20Y", "Percent per annum"),
    # EUR exchange rates (daily spot vs EUR base)
    ("EXR", "D.USD.EUR.SP00.A", "EUR/USD Exchange Rate", "USD per EUR"),
    ("EXR", "D.GBP.EUR.SP00.A", "EUR/GBP Exchange Rate", "GBP per EUR"),
    ("EXR", "D.JPY.EUR.SP00.A", "EUR/JPY Exchange Rate", "JPY per EUR"),
    ("EXR", "D.CHF.EUR.SP00.A", "EUR/CHF Exchange Rate", "CHF per EUR"),
    ("EXR", "D.CNY.EUR.SP00.A", "EUR/CNY Exchange Rate", "CNY per EUR"),
    # HICP inflation (monthly, euro area, annual rate of change)
    ("HICP", "M.U2.N.000000.4D0.ANR", "HICP All Items YoY", "Percent change"),
    ("HICP", "M.U2.N.NRGY00.4D0.ANR", "HICP Energy YoY",    "Percent change"),
    ("HICP", "M.U2.N.010000.4D0.ANR", "HICP Food and Non-alcoholic Beverages YoY", "Percent change"),
    ("HICP", "M.U2.N.XEF000.4D0.ANR", "HICP Core (ex Energy, Food, Alcohol, Tobacco) YoY", "Percent change"),
]

# Newest observation older than this (days) means the series stopped updating.
# Monthly: on 12-14 some HICP items still end at 10-01 (74 days) until the full
# November release mid-December, so 100. Daily/business-daily: TARGET holidays.
MAX_AGE_DAYS = {"D": 10, "B": 10, "M": 100, "Q": 200}


def _today():
    return datetime.datetime.utcnow().date()


def stale_reason(freq, df, today):
    """Why a series looks frozen, or None. `df` has ISO `date` strings."""
    limit = MAX_AGE_DAYS.get(freq)
    if limit is None or df.empty:
        return None
    newest = datetime.date.fromisoformat(max(df["date"]))
    age = (today - newest).days
    if age > limit:
        return f"newest observation {newest} is {age} days old (limit {limit} for {freq})"
    return None


def _get_csv(flow, key, start_period):
    url  = f"{BASE_URL}/{flow}/{key}"
    params = {
        "format":      "csvdata",
        "startPeriod": start_period,
    }
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = requests.get(url, params=params, timeout=60)
            if resp.status_code == 200:
                return resp.text
            if resp.status_code == 429:
                time.sleep(60 * attempt)
            elif resp.status_code in (404, 400):
                print(f"  {resp.status_code} for {flow}/{key}")
                return None
            else:
                print(f"  HTTP {resp.status_code}: {resp.text[:120]}")
                return None
        except requests.RequestException as exc:
            print(f"  Request error (attempt {attempt}): {exc}")
            time.sleep(15 * attempt)
    return None


def _parse_period(period_str):
    """Convert ECB period string (2024-Q1, 2024-01, 2024-01-15) to YYYY-MM-DD."""
    if not period_str:
        return None
    p = period_str.strip()
    if "-Q" in p:
        yr, q = p.split("-Q")
        return f"{yr}-{(int(q) - 1) * 3 + 1:02d}-01"
    if len(p) == 7:  # 2024-01
        return f"{p}-01"
    return p  # already YYYY-MM-DD


def csv_to_df(csv_text, flow, key, series_name, unit, fetched_at):
    if not csv_text or len(csv_text.strip()) < 10:
        return pd.DataFrame()
    try:
        df_raw = pd.read_csv(io.StringIO(csv_text))
    except Exception as exc:
        print(f"  CSV parse error: {exc}")
        return pd.DataFrame()

    # ECB CSV columns: KEY, FREQ, ..., TIME_PERIOD, OBS_VALUE, ...
    if "TIME_PERIOD" not in df_raw.columns or "OBS_VALUE" not in df_raw.columns:
        return pd.DataFrame()

    df_raw = df_raw[["TIME_PERIOD", "OBS_VALUE"]].copy()
    df_raw = df_raw.dropna(subset=["OBS_VALUE"])
    df_raw["OBS_VALUE"] = pd.to_numeric(df_raw["OBS_VALUE"], errors="coerce")
    df_raw = df_raw.dropna(subset=["OBS_VALUE"])

    rows = []
    for _, row in df_raw.iterrows():
        date_str = _parse_period(str(row["TIME_PERIOD"]))
        rows.append({
            "series_id":   f"{flow}/{key}",
            "series_name": series_name,
            "flow":        flow,
            "key":         key,
            "date":        date_str,
            "value":       float(row["OBS_VALUE"]),
            "unit":        unit,
            "fetched_at":  fetched_at,
        })
    return pd.DataFrame(rows)


def main(argv=None):
    """Returns 1 when any series is missing, unparsable or stale; the series that
    did arrive are still written."""
    parser = argparse.ArgumentParser(description="ECB data portal pipeline (keyless)")
    parser.add_argument("--backfill", action="store_true",
                        help="Full history since 1999 (ECB launch)")
    args = parser.parse_args(argv)

    now        = datetime.datetime.utcnow()
    today_str  = now.strftime("%Y%m%d")
    fetched_at = now.isoformat()
    mode       = "backfill" if args.backfill else "incremental"
    start      = "1999-01" if args.backfill else f"{now.year - 5}-01"

    print(f"ECB Pipeline  mode={mode}  start={start}  series={len(SERIES)}")
    os.makedirs(ECB_DIR, exist_ok=True)

    all_frames = []
    problems = []
    today = _today()
    for flow, key, series_name, unit in SERIES:
        short_name = series_name[:45]
        print(f"  [{flow}/{key[:20]}...]  {short_name}")
        csv_text = _get_csv(flow, key, start)
        time.sleep(REQUEST_INTERVAL)
        if not csv_text:
            print(f"    ! no data returned")
            problems.append(f"{series_name}: no data returned ({flow}/{key})")
            continue
        df = csv_to_df(csv_text, flow, key, series_name, unit, fetched_at)
        if df.empty:
            print(f"    ! no data parsed")
            problems.append(f"{series_name}: no data parsed ({flow}/{key})")
            continue
        all_frames.append(df)
        print(f"    {len(df):,} observations")
        reason = stale_reason(key.split(".", 1)[0], df, today)
        if reason:
            print(f"    ! STALE: {reason}")
            problems.append(f"{series_name}: {reason}")

    if not all_frames:
        print("\n! FAIL: no data returned.")
        return 1

    combined = (
        pd.concat(all_frames, ignore_index=True)
        .drop_duplicates(subset=["series_id", "date"])
        .sort_values(["series_id", "date"])
        .reset_index(drop=True)
    )

    path = write_partitioned(combined, ECB_DIR, f"ecb_rates_{mode}_{today_str}.parquet")
    print(f"\n-> {path}  ({len(combined):,} rows, {combined['series_id'].nunique()} series)")
    if problems:
        print(f"\n! FAIL: {len(problems)} series problem(s):")
        for p in problems:
            print(f"!   {p}")
        return 1
    print("\n--- ECB PIPELINE COMPLETE ---")
    return 0


if __name__ == "__main__":
    sys.exit(main())
