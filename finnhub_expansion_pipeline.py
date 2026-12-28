#!/usr/bin/env python3
"""
Finnhub Expansion Pipeline -- alternative data + extended endpoints.

    1. Insider Sentiment        /stock/insider-sentiment
    2. SEC Filings Metadata     /stock/filings
    3. Lobbying                 /stock/lobbying
    4. USA Spending             /stock/usa-spending
    5. USPTO Patents            /stock/uspto-patent
    6. Visa Applications        /stock/visa-application

Six more feeds were removed 2026-12-17: /stock/esg, /congressional-trading,
/supply-chain, /social-sentiment, /earnings-quality-score and /economic-calendar
all return HTTP 403 on the free plan, so their tables never held a row while this
step showed PASS (151 refused calls a night). Restore from git history with a
paid key.

Exits 1 if insider sentiment or SEC filings gets nothing: both return rows for
every Dow stock in a 90-day window, so empty means refused or down. The other
four can be empty on a given night: patents/contracts are sparse, and lobbying
and visa data run months behind (2026-12-17: newest lobbying is year 2025,
newest MSFT visa filing 2026-06-23). A 90-day window caught none of either, so
those two look back 365 days on incremental runs.

Reuses the shared RateLimiter + get_with_backoff from finnhub_pipeline.py.

CLI:
  python finnhub_expansion_pipeline.py
  python finnhub_expansion_pipeline.py --backfill

Outputs (all under storage/raw/finnhub/):
  insider_sentiment/insider_sentiment_{mode}_{YYYYMMDD}.parquet
  sec_filings/sec_filings_{mode}_{YYYYMMDD}.parquet
  lobbying/lobbying_{mode}_{YYYYMMDD}.parquet
  usa_spending/usa_spending_{mode}_{YYYYMMDD}.parquet
  uspto_patents/uspto_patents_{mode}_{YYYYMMDD}.parquet
  visa_applications/visa_applications_{mode}_{YYYYMMDD}.parquet
"""

import os
import sys
import datetime
import argparse
import pandas as pd

from storage_utils import write_partitioned
from finnhub_pipeline import (
    FINNHUB_API_KEY,
    get_with_backoff,
    get_dji_symbols,
)

OUTPUT_BASE = os.path.join("storage", "raw", "finnhub")

DIRS = {
    "insider_sentiment":    os.path.join(OUTPUT_BASE, "insider_sentiment"),
    "sec_filings":          os.path.join(OUTPUT_BASE, "sec_filings"),
    "lobbying":             os.path.join(OUTPUT_BASE, "lobbying"),
    "usa_spending":         os.path.join(OUTPUT_BASE, "usa_spending"),
    "uspto_patents":        os.path.join(OUTPUT_BASE, "uspto_patents"),
    "visa_applications":    os.path.join(OUTPUT_BASE, "visa_applications"),
}

# Date windows (days back for incremental / backfill)
LOOKBACK = {
    "incremental": 90,
    "backfill":    365 * 3,   # 3 years
}

# Incremental window per feed where 90 days is too short: lobbying disclosures
# post quarterly and Finnhub's visa data runs months behind, so a 90-day window
# came back empty for every Dow stock (checked 2026-12-17). Re-fetching the year
# each night is cheap; curated dedups on the natural key.
INCREMENTAL_LOOKBACK = {
    "lobbying":          365,
    "visa_applications": 365,
}

# Renames for consistent snake_case columns
INSIDER_SENTIMENT_RENAME = {
    "mspr":           "mspr",
    "mspr_numeric":   "mspr_numeric",
    "sentiment":      "sentiment_change",
    "change":         "share_change",
    # NOTE: never name output columns "month"/"year" -- Hive partitioning
    # exposes those as virtual columns and silently overwrites them with the
    # fetch date (see CLAUDE.md hard-won gotchas). Use obs_month/obs_year.
    "month":          "obs_month",
    "year":           "obs_year",
}

FILING_RENAME = {
    # Finnhub's actual stock/filings response uses filedDate/reportUrl/filingUrl,
    # not filingDate/url/primaryDocument -- verified against cached raw data 2026-07-26.
    "filedDate":      "filing_date",
    "acceptedDate":   "accepted_date",
    "form":           "form_type",
    "accessNumber":   "access_number",
    "reportUrl":      "report_url",
    "filingUrl":      "filing_url",
}

LOBBYING_RENAME = {
    # Verified live 2026-08-22 against the real /stock/lobbying response --
    # the old map assumed startDate/lobbyingFirm/etc, none of which exist.
    "name":               "client_name",
    "description":        "description",
    "country":            "country",
    "year":               "obs_year",   # never a bare `year`: see INSIDER_SENTIMENT_RENAME
    "period":             "period",
    "documentUrl":        "document_url",
    "income":             "income",
    "expenses":           "expenses",
    "postedName":         "posted_name",
    "date":               "posted_date",
    "clientId":           "client_id",
    "registrantId":       "registrant_id",
    "senateId":           "senate_id",
    "houseRegistrantId":  "house_registrant_id",
}

VISA_RENAME = {
    "year": "obs_year",   # never a bare `year`: see INSIDER_SENTIMENT_RENAME
}

USA_SPENDING_RENAME = {
    # Verified live 2026-08-22 against the real /stock/usa-spending response --
    # the old map assumed startDate/awardingAgency/amount/etc, none of which exist.
    "recipientName":                   "recipient_name",
    "recipientParentName":             "recipient_parent_name",
    "country":                         "country",
    "totalValue":                      "total_value",
    "outlayedAmount":                  "outlayed_amount",
    "obligatedAmount":                 "obligated_amount",
    "potentialAmount":                 "potential_amount",
    "actionDate":                      "action_date",
    "performanceStartDate":            "performance_start_date",
    "performanceEndDate":              "performance_end_date",
    "awardingAgencyName":              "awarding_agency",
    "awardingSubAgencyName":           "awarding_sub_agency",
    "awardingOfficeName":              "awarding_office",
    "performanceCountry":              "performance_country",
    "performanceCity":                 "performance_city",
    "performanceCounty":               "performance_county",
    "performanceState":                "performance_state",
    "performanceZipCode":              "performance_zip",
    "performanceCongressionalDistrict":"performance_congressional_district",
    "awardDescription":                "description",
    "naicsCode":                       "naics_code",
    "permalink":                       "permalink",
    "lastModifiedDate":                "last_modified_date",
}


def _now_iso():
    return datetime.datetime.utcnow().isoformat()


def _fmt(dt):
    return dt.strftime("%Y-%m-%d")


# ============================================================
#  Per-symbol fetchers
# ============================================================

def fetch_insider_sentiment(symbol, start_date, end_date):
    """Insider sentiment (MSPR scores) over a date range."""
    data = get_with_backoff(
        "stock/insider-sentiment",
        {"symbol": symbol, "from": start_date, "to": end_date},
    )
    if not data:
        return None
    rows = data.get("data", []) if isinstance(data, dict) else data
    if not rows:
        return None
    df = pd.DataFrame(rows)
    df = df.rename(columns=INSIDER_SENTIMENT_RENAME)
    if "symbol" not in df.columns:
        df["symbol"] = symbol
    df["fetched_at"] = _now_iso()
    return df


def fetch_sec_filings(symbol, start_date, end_date):
    """SEC filing metadata (10-K, 10-Q, 8-K, etc.)."""
    data = get_with_backoff(
        "stock/filings",
        {"symbol": symbol, "from": start_date, "to": end_date},
    )
    if not data:
        return None
    rows = data if isinstance(data, list) else []
    if not rows:
        return None
    df = pd.DataFrame(rows)
    df = df.rename(columns=FILING_RENAME)
    if "symbol" not in df.columns:
        df["symbol"] = symbol
    df["fetched_at"] = _now_iso()
    return df


def fetch_lobbying(symbol, start_date, end_date):
    """Lobbying expenditure data for a company."""
    data = get_with_backoff(
        "stock/lobbying",
        {"symbol": symbol, "from": start_date, "to": end_date},
    )
    if not data or not data.get("data"):
        return None
    rows = data["data"]
    df = pd.DataFrame(rows)
    df = df.rename(columns=LOBBYING_RENAME)
    if "symbol" not in df.columns:
        df["symbol"] = symbol
    df["fetched_at"] = _now_iso()
    return df


def fetch_usa_spending(symbol, start_date, end_date):
    """US government contract wins for a company."""
    data = get_with_backoff(
        "stock/usa-spending",
        {"symbol": symbol, "from": start_date, "to": end_date},
    )
    if not data or not data.get("data"):
        return None
    rows = data["data"]
    df = pd.DataFrame(rows)
    df = df.rename(columns=USA_SPENDING_RENAME)
    if "symbol" not in df.columns:
        df["symbol"] = symbol
    df["fetched_at"] = _now_iso()
    return df


def fetch_uspto_patents(symbol, start_date, end_date):
    """USPTO patent applications (up to 250 per call)."""
    data = get_with_backoff(
        "stock/uspto-patent",
        {"symbol": symbol, "from": start_date, "to": end_date},
    )
    if not data or not data.get("data"):
        return None
    rows = data["data"]
    df = pd.DataFrame(rows)
    if "symbol" not in df.columns:
        df["symbol"] = symbol
    df["fetched_at"] = _now_iso()
    return df


# /stock/visa-application returns at most this many rows per call: the latest
# by beginDate (the job start date, which is what from/to filter on, both ends
# inclusive). Checked 2026-12-17: GOOGL, AAPL, JPM and MSFT hit it on a 365-day
# window, and MSFT hits it within a single month (Dec 2025).
VISA_ROW_CAP = 500


def _visa_rows(symbol, start, end):
    """All rows with beginDate in [start, end] (dates). A window that comes
    back at the cap is split in half until each piece is under it."""
    data = get_with_backoff(
        "stock/visa-application",
        {"symbol": symbol, "from": _fmt(start), "to": _fmt(end)},
    )
    if data is None:
        print(f"  ! visa_applications {symbol} {_fmt(start)}..{_fmt(end)}: request failed")
        return []
    rows = data.get("data") or []
    if len(rows) < VISA_ROW_CAP:
        return rows
    if start >= end:
        print(f"  ! visa_applications {symbol} {_fmt(start)}: {len(rows)} rows on one "
              f"day, at the cap; some may be missing")
        return rows
    mid = start + (end - start) // 2
    return (_visa_rows(symbol, start, mid)
            + _visa_rows(symbol, mid + datetime.timedelta(days=1), end))


def fetch_visa_applications(symbol, start_date, end_date):
    """H1-B and permanent visa applications filed by a company."""
    rows = _visa_rows(symbol,
                      datetime.date.fromisoformat(start_date),
                      datetime.date.fromisoformat(end_date))
    if not rows:
        return None
    df = pd.DataFrame(rows)
    df = df.rename(columns=VISA_RENAME)
    if "symbol" not in df.columns:
        df["symbol"] = symbol
    df["fetched_at"] = _now_iso()
    return df


# ============================================================
#  Main
# ============================================================

# (key, fetcher, required). A required feed returns rows for every Dow stock,
# so if it is empty for all of them the run fails.
FEEDS = [
    ("insider_sentiment", fetch_insider_sentiment, True),
    ("sec_filings",       fetch_sec_filings,       True),
    ("lobbying",          fetch_lobbying,          False),
    ("usa_spending",      fetch_usa_spending,      False),
    ("uspto_patents",     fetch_uspto_patents,     False),
    ("visa_applications", fetch_visa_applications, False),
]


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Finnhub Expansion Pipeline -- insider sentiment, filings, lobbying, contracts, patents, visas"
    )
    parser.add_argument(
        "--backfill",
        action="store_true",
        help="Fetch 3 years of history instead of 90 days.",
    )
    args = parser.parse_args(argv)

    if not FINNHUB_API_KEY:
        print("CRITICAL ERROR: FINNHUB_API_KEY env variable is not set. Exiting.")
        return 1

    for path in DIRS.values():
        os.makedirs(path, exist_ok=True)

    mode = "backfill" if args.backfill else "incremental"
    today = datetime.datetime.utcnow()
    today_str = today.strftime("%Y%m%d")
    start_str = _fmt(today - datetime.timedelta(days=LOOKBACK[mode]))
    end_str = _fmt(today)
    starts = {key: start_str for key, _, _ in FEEDS}
    if mode == "incremental":
        for key, days in INCREMENTAL_LOOKBACK.items():
            starts[key] = _fmt(today - datetime.timedelta(days=days))

    symbols = get_dji_symbols()
    total = len(symbols)
    collected = {key: [] for key, _, _ in FEEDS}

    print(f"[finnhub_expansion] {mode}: {start_str} -> {end_str} ({total} symbols)")
    for key in INCREMENTAL_LOOKBACK if mode == "incremental" else ():
        print(f"  {key}: from {starts[key]}")
    print("=" * 60)

    for i, symbol in enumerate(symbols, 1):
        print(f"\n[{i}/{total}] {symbol}")
        for key, fetch, _ in FEEDS:
            df = fetch(symbol, starts[key], end_str)
            if df is not None:
                collected[key].append(df)
                print(f"  + {key} ({len(df)} rows)")

    print("\n" + "=" * 60)
    print("Saving collected data to Parquet...")

    for key, dfs in collected.items():
        if dfs:
            combined = pd.concat(dfs, ignore_index=True)
            filename = f"{key}_{mode}_{today_str}.parquet"
            out_path = write_partitioned(combined, DIRS[key], filename)
            print(f"  Saved {key} -> {out_path} ({len(combined):,} rows, "
                  f"{combined['symbol'].nunique()} symbols)")
        else:
            print(f"  No data collected for {key}")

    empty_required = [key for key, _, required in FEEDS if required and not collected[key]]
    if empty_required:
        print(f"\nFAILED: no data for {', '.join(empty_required)} from any of "
              f"{total} symbols.")
        return 1
    print("\n--- PIPELINE RUN COMPLETE ---")
    return 0


if __name__ == "__main__":
    sys.exit(main())
