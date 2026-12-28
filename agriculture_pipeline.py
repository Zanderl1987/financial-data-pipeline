#!/usr/bin/env python3
"""
Agriculture pipeline: daily OHLCV for 13 agricultural futures via yfinance (keyless).

Keeps the `agriculture` table current. It was built on 2026-10-26 by the backtester's
`ag_data_refresh.py` (outside this repo, for its AgProvider ag_seasonal work) and
published by hand, with nothing refreshing it afterwards, so it stopped at 2026-10-23.
This pipeline is that script brought into the nightly run, with the same layout,
symbol names, price guard and merge rule.

Layout (kept from the original store, NOT write_partitioned's year=/month= folders,
so the existing 143 files and every new one share one schema):
  storage/raw/agriculture/agriculture_YYYY-MM.parquet   one file per calendar month
  storage/raw/agriculture/agriculture.parquet           every row, merged

Merge rule: fresh rows win on (symbol, date); stored rows outside the fetched range
are kept. Only the months the fetch touched are rewritten.

Guards:
  - A close outside AG_PRICE_RANGES refuses the whole write (the 2026-09-10 build
    shipped cocoa under "soybean_meal" and RBOB gasoline under "live_cattle").
  - Today's bar is a session still in progress and is never stored.
  - A symbol that errors or returns nothing makes the run exit 1, after the other
    symbols are written, so the nightly report shows it instead of a quiet PASS.

Usage:
  python agriculture_pipeline.py              # from 14 days before the newest stored day
  python agriculture_pipeline.py --backfill   # from 2015-01-01
  python agriculture_pipeline.py --start 2024-01-01 [--end 2024-06-30]
"""

import argparse
import json
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd

RAW_DIR = Path(__file__).resolve().parent / "storage" / "raw" / "agriculture"
START_DEFAULT = "2015-01-01"
OVERLAP_DAYS = 14  # re-fetch recent days so late settlement revisions land
REQUEST_INTERVAL = 1.0

# Copied from the backtester's data_fetcher.AgProvider (C:\Users\zande, not importable
# here). The names are the table's `symbol` values, so they must not change.
AG_SYMBOLS = {
    "corn": "ZC=F",
    "wheat": "ZW=F",
    "soybeans": "ZS=F",
    "soybean_meal": "ZM=F",
    "soybean_oil": "ZL=F",
    "cotton": "CT=F",
    "sugar": "SB=F",
    "cocoa": "CC=F",
    "coffee": "KC=F",
    "orange_juice": "OJ=F",
    "live_cattle": "LE=F",
    "lean_hogs": "HE=F",
    "feeder_cattle": "GF=F",
}

# Plausible close bounds in each ticker's own quote convention (grains USc/bu,
# meal $/ton, softs and livestock USc/lb). Wide enough for 2015-2026, narrow
# enough to catch a wrong-ticker swap.
AG_PRICE_RANGES = {
    "corn": (100.0, 1000.0),
    "wheat": (200.0, 1600.0),
    "soybeans": (600.0, 2000.0),
    "soybean_meal": (150.0, 900.0),
    "soybean_oil": (15.0, 100.0),
    "cotton": (40.0, 200.0),
    "sugar": (8.0, 60.0),
    "cocoa": (1000.0, 18000.0),
    "coffee": (80.0, 600.0),
    "orange_juice": (80.0, 700.0),
    "live_cattle": (70.0, 350.0),
    "lean_hogs": (35.0, 160.0),
    "feeder_cattle": (100.0, 420.0),
}

COLUMNS = ["symbol", "date", "open", "high", "low", "close", "volume", "fetched_at"]


def fetch_ticker(ticker, start, end, max_retries=3, retry_delay=2.0):
    import yfinance as yf

    for attempt in range(max_retries):
        try:
            data = yf.Ticker(ticker).history(start=start, end=end, interval="1d", auto_adjust=False)
            time.sleep(REQUEST_INTERVAL)
            return data
        except Exception:
            if attempt == max_retries - 1:
                raise
            time.sleep(retry_delay * (attempt + 1))


def incremental_start(out_dir):
    combined = Path(out_dir) / "agriculture.parquet"
    if not combined.exists():
        return START_DEFAULT
    newest = pd.read_parquet(combined, columns=["date"])["date"].max()
    return (pd.Timestamp(newest) - timedelta(days=OVERLAP_DAYS)).strftime("%Y-%m-%d")


def _normalize(name, data, today, fetched_at):
    df = data.reset_index().rename(columns={"Date": "date"})
    df = df[["date", "Open", "High", "Low", "Close", "Volume"]].dropna(subset=["Close"])
    df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
    df = df[df["date"] < today]
    df.columns = [c.lower() for c in df.columns]
    df["symbol"] = name
    df["fetched_at"] = fetched_at
    df["volume"] = df["volume"].fillna(0).round().astype("int64")
    return df[COLUMNS]


def refresh(start, end, out_dir, fetch=None, today=None):
    """Fetch every symbol over [start, end), merge into out_dir, return a report."""
    fetch = fetch or fetch_ticker
    out_dir = Path(out_dir)
    today = today or datetime.now().strftime("%Y-%m-%d")
    fetched_at = datetime.now().astimezone().isoformat(timespec="seconds")
    report = {"start": start, "end": end, "symbols": {}}
    frames = []

    for name, ticker in AG_SYMBOLS.items():
        try:
            data = fetch(ticker, start, end)
        except Exception as exc:
            report["symbols"][name] = {"error": f"{ticker}: {exc}"}
            continue
        df = _normalize(name, data, today, fetched_at) if not data.empty else data
        if df.empty:
            report["symbols"][name] = {"no_data": ticker}
            continue

        lo, hi = AG_PRICE_RANGES[name]
        if not df["close"].between(lo, hi).all():
            raise ValueError(
                f"{name} ({ticker}) has closes outside ({lo}, {hi}): "
                f"min={df['close'].min():.2f} max={df['close'].max():.2f} "
                "-- refusing to write mislabeled data"
            )
        frames.append(df)
        report["symbols"][name] = {"ticker": ticker, "rows": len(df),
                                   "first": df["date"].min(), "last": df["date"].max()}

    if not frames:
        report["written_months"] = []
        return report

    new = pd.concat(frames, ignore_index=True)
    touched = sorted(set(new["date"].str[:7]))
    combined_path = out_dir / "agriculture.parquet"
    parts = [pd.read_parquet(combined_path)] if combined_path.exists() else []
    merged = (
        pd.concat(parts + [new], ignore_index=True)
        .sort_values("fetched_at", kind="stable")
        .drop_duplicates(["symbol", "date"], keep="last")
        .sort_values(["symbol", "date"])
        .reset_index(drop=True)
    )

    out_dir.mkdir(parents=True, exist_ok=True)
    months = merged["date"].str[:7]
    for ym in touched:
        merged[months == ym].to_parquet(out_dir / f"agriculture_{ym}.parquet", index=False)
    merged.to_parquet(combined_path, index=False)

    report["total_rows"] = len(merged)
    report["written_months"] = touched
    return report


def problems(report):
    """Symbols that errored or returned nothing."""
    return sorted(n for n, r in report["symbols"].items() if "error" in r or "no_data" in r)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--backfill", action="store_true", help=f"fetch from {START_DEFAULT}")
    p.add_argument("--start", help="YYYY-MM-DD (overrides --backfill)")
    p.add_argument("--end", help="YYYY-MM-DD, exclusive (default today)")
    args = p.parse_args(argv)

    start = args.start or (START_DEFAULT if args.backfill else incremental_start(RAW_DIR))
    end = args.end or datetime.now().strftime("%Y-%m-%d")
    print(f"Agriculture futures: {len(AG_SYMBOLS)} symbols, {start} -> {end}")
    report = refresh(start, end, RAW_DIR, fetch=fetch_ticker)
    print(json.dumps(report, indent=2, default=str))

    bad = problems(report)
    if bad:
        print(f"! FAIL: no data for {', '.join(bad)}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
