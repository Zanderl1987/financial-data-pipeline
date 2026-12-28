#!/usr/bin/env python3
"""
Finnhub Fundamentals Pipeline -- earnings history and peers.

  1. Earnings History        /stock/earnings
  2. Peers                   /stock/peers

Eight more feeds were removed 2026-12-17: /stock/eps-estimate, /revenue-estimate,
/ownership, /split, /executive, /filings-sentiment, /transcripts/list and
/news-sentiment all return HTTP 403 on the free plan, so their tables never held
a row while this step showed PASS (240 refused calls a night). Restore from git
history with a paid key. Exits 1 if either remaining feed gets nothing: both
return rows for every Dow stock, so empty means refused or down.

Reuses the shared RateLimiter + get_with_backoff from finnhub_pipeline.py.

CLI:
  python finnhub_fundamentals_pipeline.py
  python finnhub_fundamentals_pipeline.py --backfill   (same fetch; the file is tagged backfill)

Outputs (all under storage/raw/finnhub/):
  earnings_history/earnings_history_{mode}_{YYYYMMDD}.parquet
  peers/peers_{mode}_{YYYYMMDD}.parquet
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
    "earnings_history":   os.path.join(OUTPUT_BASE, "earnings_history"),
    "peers":              os.path.join(OUTPUT_BASE, "peers"),
}


def _now_iso():
    return datetime.datetime.utcnow().isoformat()


# ============================================================
#  Per-symbol fetchers
# ============================================================

def fetch_earnings_history(symbol, limit=20):
    """Quarterly earnings surprise history (actual vs estimate EPS)."""
    data = get_with_backoff("stock/earnings", {"symbol": symbol, "limit": limit})
    if not data:
        return None
    rows = data if isinstance(data, list) else data.get("data", [])
    if not rows:
        return None
    df = pd.DataFrame(rows)
    # Finnhub's /stock/earnings response includes a literal "year" field.
    # Never leave that as a DataFrame column name -- Hive partitioning exposes
    # "year"/"month" as virtual columns and silently overwrites them with the
    # fetch date (see CLAUDE.md hard-won gotchas).
    if "year" in df.columns:
        df = df.rename(columns={"year": "obs_year"})
    if "symbol" not in df.columns:
        df["symbol"] = symbol
    df["fetched_at"] = _now_iso()
    return df


def fetch_peers(symbol):
    """Company peer list by sector/industry."""
    data = get_with_backoff("stock/peers", {"symbol": symbol})
    if not data:
        return None
    # Peers returns a list of ticker strings
    rows = data if isinstance(data, list) else data.get("data", [])
    if not rows:
        return None
    df = pd.DataFrame({"peer": rows})
    df["symbol"] = symbol
    df["fetched_at"] = _now_iso()
    return df


# ============================================================
#  Main
# ============================================================

FEEDS = [
    ("earnings_history", fetch_earnings_history),
    ("peers",            fetch_peers),
]


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Finnhub Fundamentals Pipeline -- earnings history, peers"
    )
    parser.add_argument(
        "--backfill",
        action="store_true",
        help="Tag the output as a backfill (both feeds return full history).",
    )
    args = parser.parse_args(argv)

    if not FINNHUB_API_KEY:
        print("CRITICAL ERROR: FINNHUB_API_KEY env variable is not set. Exiting.")
        return 1

    for path in DIRS.values():
        os.makedirs(path, exist_ok=True)

    mode = "backfill" if args.backfill else "incremental"
    today_str = datetime.datetime.utcnow().strftime("%Y%m%d")

    symbols = get_dji_symbols()
    total = len(symbols)
    collected = {key: [] for key, _ in FEEDS}

    print(f"[finnhub_fundamentals] {mode}: {today_str} ({total} symbols)")
    print("=" * 60)

    for i, symbol in enumerate(symbols, 1):
        print(f"\n[{i}/{total}] {symbol}")
        for key, fetch in FEEDS:
            df = fetch(symbol)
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
            n_syms = combined["symbol"].nunique() if "symbol" in combined.columns else 0
            print(f"  Saved {key} -> {out_path} ({len(combined):,} rows, {n_syms} symbols)")
        else:
            print(f"  Warning: No data collected for {key}")

    empty = [key for key, dfs in collected.items() if not dfs]
    if empty:
        print(f"\nFAILED: no data for {', '.join(empty)} from any of {total} symbols.")
        return 1
    print("\n--- PIPELINE RUN COMPLETE ---")
    return 0


if __name__ == "__main__":
    sys.exit(main())
