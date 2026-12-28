#!/usr/bin/env python3
"""
World Bank Pipeline — Global Macroeconomic Indicators.

Pulls from the World Bank Open Data API (api.worldbank.org/v2).
No API key required. Returns annual data for 200+ countries.

Covers GDP, growth, inflation, trade, employment, debt, population,
poverty, financial development, and environmental/energy indicators
for major economies and key country groups.

CLI:
  python world_bank_pipeline.py             # fetch recent 10 years
  python world_bank_pipeline.py --backfill  # full history from 1960

Output:
  storage/raw/world_bank/world_bank_macro_{mode}_{YYYYMMDD}.parquet
"""

import argparse
import datetime
import os
import sys
import time

import pandas as pd
import requests
from dotenv import load_dotenv
from storage_utils import write_partitioned

load_dotenv()

BASE_URL = "https://api.worldbank.org/v2"
BASE_DIR = os.path.join("storage", "raw", "world_bank")
REQUEST_INTERVAL = 0.3
MAX_RETRIES = 3
PAGE_SIZE = 1000
# (connect, read) seconds per request.
REQUEST_TIMEOUT = (10, 30)
# Whole-run budget, kept under run_all's 900s kill. When the API is slow (502s,
# read timeouts) the run used to blow past 900s and was killed with nothing
# written; now it stops starting new requests here and saves what it has.
TIME_BUDGET_S = 720

# ---------------------------------------------------------------------------
# Countries / economies to pull
# ---------------------------------------------------------------------------

COUNTRIES = [
    # G7 + major economies
    "US", "CN", "JP", "DE", "GB", "FR", "IN", "CA", "AU", "KR",
    "BR", "MX", "RU", "IT", "ES", "NL", "CH", "SE", "NO", "SG",
    "HK", "TW", "SA", "ZA", "NG", "ID", "TR", "AR", "PL", "BE",
    # Country groups / aggregates
    "WLD",   # World
    "EUU",   # European Union
    "OED",   # OECD members
    "EAP",   # East Asia & Pacific
    "ECA",   # Europe & Central Asia
    "LAC",   # Latin America & Caribbean
    "MNA",   # Middle East & North Africa
    "SAS",   # South Asia
    "SSA",   # Sub-Saharan Africa
    "NAC",   # North America
    "HIC",   # High income
    "MIC",   # Middle income
    "LIC",   # Low income
]

# ---------------------------------------------------------------------------
# Indicator catalog — (indicator_code, human name, category)
# ---------------------------------------------------------------------------

INDICATORS = [
    # --- GDP & Growth ---
    ("NY.GDP.MKTP.CD",    "GDP Current USD",                "gdp"),
    ("NY.GDP.MKTP.KD",    "GDP Constant 2015 USD",          "gdp"),
    ("NY.GDP.MKTP.KD.ZG", "GDP Growth Annual Pct",          "gdp"),
    ("NY.GDP.PCAP.CD",    "GDP Per Capita Current USD",     "gdp"),
    ("NY.GDP.PCAP.KD.ZG", "GDP Per Capita Growth Pct",     "gdp"),
    ("NV.AGR.TOTL.ZS",    "Agriculture Value Added Pct GDP","gdp"),
    ("NV.IND.TOTL.ZS",    "Industry Value Added Pct GDP",  "gdp"),
    ("NV.SRV.TOTL.ZS",    "Services Value Added Pct GDP",  "gdp"),
    ("NE.CON.PRVT.ZS",    "Household Consumption Pct GDP", "gdp"),
    ("NE.GDI.TOTL.ZS",    "Gross Capital Formation Pct GDP","gdp"),
    # --- Inflation & Prices ---
    ("FP.CPI.TOTL.ZG",    "Inflation CPI Annual Pct",       "inflation"),
    ("FP.CPI.TOTL",       "CPI Index 2010=100",             "inflation"),
    ("NY.GDP.DEFL.KD.ZG", "GDP Deflator Annual Pct",        "inflation"),
    # --- Trade ---
    ("NE.EXP.GNFS.ZS",    "Exports Pct GDP",                "trade"),
    ("NE.IMP.GNFS.ZS",    "Imports Pct GDP",                "trade"),
    ("NE.EXP.GNFS.CD",    "Exports Current USD",            "trade"),
    ("NE.IMP.GNFS.CD",    "Imports Current USD",            "trade"),
    ("BN.CAB.XOKA.CD",    "Current Account Balance USD",    "trade"),
    ("BN.CAB.XOKA.GD.ZS", "Current Account Balance Pct GDP","trade"),
    ("BX.KLT.DINV.CD.WD", "FDI Net Inflows USD",            "trade"),
    ("BM.KLT.DINV.CD.WD", "FDI Net Outflows USD",           "trade"),
    # --- Labor ---
    ("SL.UEM.TOTL.ZS",    "Unemployment Total Pct",         "labor"),
    ("SL.UEM.TOTL.NE.ZS", "Unemployment NE Pct",           "labor"),
    ("SL.TLF.CACT.ZS",    "Labor Force Participation Pct",  "labor"),
    ("SL.EMP.TOTL.SP.ZS", "Employment to Population Pct",  "labor"),
    ("SL.GDP.PCAP.EM.KD", "GDP Per Worker Constant USD",   "labor"),
    # --- Fiscal & Government ---
    ("GC.DOD.TOTL.GD.ZS", "Central Govt Debt Pct GDP",     "fiscal"),
    # Replaced 2026-12-17 (the old codes never returned a row, which went unnoticed
    # until failures were reported): GC.REV.TOTL.GD.ZS does not exist, and
    # GC.BAL.CASH.GD.ZS was archived.
    ("GC.REV.XGRT.GD.ZS", "Revenue Excluding Grants Pct GDP","fiscal"),
    ("GC.XPN.TOTL.GD.ZS", "Expenditure Pct GDP",           "fiscal"),
    ("GC.NLD.TOTL.GD.ZS", "Net Lending Borrowing Pct GDP", "fiscal"),
    # --- Financial ---
    ("FR.INR.RINR",        "Real Interest Rate Pct",        "financial"),
    ("FR.INR.LNDP",        "Interest Rate Spread",          "financial"),
    ("CM.MKT.LCAP.GD.ZS",  "Market Capitalization Pct GDP", "financial"),
    ("CM.MKT.TRNR",        "Stocks Traded Turnover Pct",   "financial"),
    ("FS.AST.DOMS.GD.ZS",  "Domestic Credit Pct GDP",      "financial"),
    ("FD.AST.PRVT.GD.ZS",  "Private Sector Credit Pct GDP","financial"),
    # --- Population & Development ---
    ("SP.POP.TOTL",        "Population Total",              "demographics"),
    ("SP.POP.GROW",        "Population Growth Annual Pct",  "demographics"),
    ("SP.URB.TOTL.IN.ZS",  "Urban Population Pct",         "demographics"),
    ("NY.GNP.PCAP.CD",     "GNI Per Capita USD",           "demographics"),
    ("SI.POV.GINI",        "Gini Coefficient",             "demographics"),
    ("SI.POV.NAHC",        "Poverty Headcount Ratio",      "demographics"),
    # --- Energy & Environment ---
    ("EG.USE.PCAP.KG.OE",  "Energy Use Per Capita kg",     "energy"),
    ("EG.ELC.ACCS.ZS",     "Access to Electricity Pct",   "energy"),
    # Replaced 2026-12-17: EN.ATM.CO2E.PC was archived (never returned a row here).
    ("EN.GHG.CO2.PC.CE.AR5", "CO2 Emissions Per Capita t (excl LULUCF)", "energy"),
    ("EG.FEC.RNEW.ZS",     "Renewable Energy Pct Total",   "energy"),
    # --- Technology ---
    ("IT.NET.USER.ZS",     "Internet Users Pct Population","technology"),
    ("IT.CEL.SETS.P2",     "Mobile Subscriptions Per 100", "technology"),
    ("GB.XPD.RSDV.GD.ZS",  "R&D Expenditure Pct GDP",     "technology"),
]


def _sleep_before_retry(wait, deadline):
    """Sleep `wait` seconds unless that would pass the deadline. Return False if
    there is no time left for another attempt."""
    if deadline is not None and time.monotonic() + wait >= deadline:
        return False
    time.sleep(wait)
    return True


def get_with_backoff(url, params=None, deadline=None):
    """GET and return the parsed JSON, or None if it could not be fetched.

    429, 5xx and network errors are retried (the API throws bursts of 502s and
    read timeouts); other HTTP errors are not. No attempt starts past `deadline`
    (a time.monotonic() value)."""
    for attempt in range(1, MAX_RETRIES + 1):
        if deadline is not None and time.monotonic() >= deadline:
            return None
        try:
            resp = requests.get(url, params=params, timeout=REQUEST_TIMEOUT)
        except requests.RequestException as exc:
            print(f"  Request error (attempt {attempt}): {exc}")
            wait = 10 * attempt
        else:
            if resp.status_code == 200:
                try:
                    return resp.json()
                except ValueError:
                    print(f"  Bad JSON (attempt {attempt}): {resp.text[:120]!r}")
                    wait = 10 * attempt
            elif resp.status_code == 429:
                wait = 30 * attempt
                print(f"  429 (attempt {attempt}). Waiting {wait}s.")
            elif resp.status_code >= 500:
                wait = 10 * attempt
                print(f"  HTTP {resp.status_code} (attempt {attempt}). Waiting {wait}s.")
            else:
                print(f"  HTTP {resp.status_code}: {resp.text[:120]!r}")
                return None
        if attempt == MAX_RETRIES or not _sleep_before_retry(wait, deadline):
            return None
    return None


def fetch_indicator(indicator_code, countries, start_year, end_year, deadline=None):
    """Fetch one indicator for all specified countries in one paginated call.

    Returns (rows, complete). complete is False when a page could not be
    fetched, so the caller can tell "no data" from "could not look"."""
    country_str = ";".join(countries)
    url = f"{BASE_URL}/country/{country_str}/indicator/{indicator_code}"
    params = {
        "format": "json",
        "per_page": PAGE_SIZE,
        "date": f"{start_year}:{end_year}",
        "page": 1,
    }

    all_rows = []
    while True:
        data = get_with_backoff(url, params, deadline)
        if data is None:
            return all_rows, False
        if not isinstance(data, list) or len(data) < 2:
            # The API answers a bad request with 200 and [{"message": [...]}].
            print(f"  Unexpected response: {str(data)[:160]}")
            return all_rows, False
        meta = data[0] or {}
        records = data[1] or []
        if not records:
            break

        for r in records:
            val = r.get("value")
            if val is None:
                continue
            all_rows.append({
                "country_code": r.get("countryiso3code") or r.get("country", {}).get("id", ""),
                "country_name": r.get("country", {}).get("value", ""),
                "indicator":    indicator_code,
                "date":         r.get("date"),
                "value":        float(val),
            })

        total_pages = meta.get("pages", 1)
        if params["page"] >= total_pages:
            break
        params["page"] += 1
        time.sleep(REQUEST_INTERVAL)

    return all_rows, True


def main(argv=None):
    parser = argparse.ArgumentParser(description="World Bank global macro pipeline")
    parser.add_argument("--backfill", action="store_true",
                        help="Fetch full history from 1960")
    args = parser.parse_args(argv)

    now = datetime.datetime.utcnow()
    today_str = now.strftime("%Y%m%d")
    mode = "backfill" if args.backfill else "incremental"
    end_year = now.year
    start_year = 1960 if args.backfill else end_year - 10

    print(f"World Bank Pipeline  mode={mode}  years={start_year}-{end_year}")
    print(f"  {len(COUNTRIES)} countries/groups  x  {len(INDICATORS)} indicators")
    print(f"  (No API key required)\n")

    os.makedirs(BASE_DIR, exist_ok=True)

    all_rows = []
    failed = []
    deadline = time.monotonic() + TIME_BUDGET_S
    # Fetch by indicator, batching all countries per request (WB supports multi-country)
    total = len(INDICATORS)
    for i, (code, name, category) in enumerate(INDICATORS, 1):
        if time.monotonic() >= deadline:
            skipped = [c for c, _, _ in INDICATORS[i - 1:]]
            print(f"  Time budget ({TIME_BUDGET_S}s) used up; skipping {len(skipped)} "
                  f"indicator(s).")
            failed.extend(skipped)
            break
        print(f"  [{i:02d}/{total}] {code} — {name}...")
        rows, complete = fetch_indicator(code, COUNTRIES, start_year, end_year, deadline)
        if not complete:
            failed.append(code)
        for row in rows:
            row["indicator_name"] = name
            row["category"] = category
        all_rows.extend(rows)
        time.sleep(REQUEST_INTERVAL)

    if not all_rows:
        print("No data returned.")
        return 1 if failed else 0

    df = pd.DataFrame(all_rows)
    df["value"] = pd.to_numeric(df["value"], errors="coerce")
    df = df.dropna(subset=["value"])
    df["fetched_at"] = now.isoformat()
    df = df.sort_values(["indicator", "country_code", "date"])

    path = write_partitioned(
        df, BASE_DIR,
        f"world_bank_macro_{mode}_{today_str}.parquet",
    )
    print(f"\n-> {path}")
    print(f"   {len(df):,} rows  |  {df['indicator'].nunique()} indicators  "
          f"|  {df['country_code'].nunique()} countries")
    if failed:
        # Rows fetched are saved above; earlier runs' values for the failed
        # indicators stay in raw, so curated keeps them.
        print(f"\nFAILED to fetch {len(failed)} of {total} indicator(s): "
              f"{', '.join(failed)}")
        return 1
    print("\n--- WORLD BANK PIPELINE COMPLETE ---")
    return 0


if __name__ == "__main__":
    sys.exit(main())
