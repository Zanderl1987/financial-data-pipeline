#!/usr/bin/env python3
"""
Yahoo Finance Universe Backfill — chunked, resumable, split-adjusted daily
OHLCV for the Russell 3000 universe.

Built 2026-08-08 to close a real gap found auditing a TV-rating backtest: the
Schwab-sourced `prices` table (query.py CATALOG, ~27.7k symbols) has NO
adjusted-close columns and Schwab's price_history API returns unadjusted
closes -- unadjusted stock splits showed up as multi-million-percent single-
day "returns" in backtests run against it (see
experiments/2026-08-08_tv-technical-rating-signal-eval.md). yfinance provides
a correctly split-adjusted `adj_close` for free with no per-symbol quota
(unlike Tiingo's free tier, capped at 500 unique symbols/month -- confirmed
live 2026-08-08, a hard NO-GO for Russell-3000-scale coverage on that plan).
Verified live before building this: yfinance's bulk yf.download() handled 50
symbols in ~2s and correctly reproduced AAPL's 2020 4:1 split and CARE's
2014 split (no spike) with no throttling at that batch size.

Universe: Russell 3000 constituents from the `securities` Iceberg table
(is_russell3000=true, ~2,298 symbols as of 2026-08-08) -- not the full
~29k-symbol symbol_universe.csv Schwab's backfill used; this is scoped to
what full-universe backtesting actually needs.

Uses yf.download()'s bulk multi-ticker mode (not one Ticker.history() call
per symbol) for speed: ~50 symbols per request, full available history
(period="max") per batch. Progress-tracked so a run surviving interruption
resumes rather than re-fetching completed symbols.

CLI:
  python yfinance_universe_backfill.py              # resume/continue the one-shot backfill
  python yfinance_universe_backfill.py --batch-size 50
  python yfinance_universe_backfill.py --incremental   # nightly refresh (run_all.py)

Incremental refresh (--incremental, added 2026-12-18):
  The table had no refresh job: 2,282 of 2,570 symbols stopped at 2026-08-07 and the rest at
  2026-09-11. Appending new days is NOT enough, because adj_close is adjusted backwards: each
  new dividend or split changes adj_close for every earlier date (AAPL's 2026-09-11 adj_close
  was 332.27 when stored and 332.02 after its 11-12 dividend). Rows stored before and after an
  ex-date would then disagree, and the seam reads as a fake return.
  So each run fetches the last WINDOW_DAYS days for every symbol and compares the dates it
  shares with the stored table. If close and adj_close still match, only the new days are
  appended. If they differ (re-based: a dividend or split) or nothing overlaps (new symbol, or
  no run for a while), the symbol's full history is fetched again; curated keeps the newest
  fetch per (symbol, date), so the re-based history replaces the old one. Universe: current
  Russell 3000 plus every symbol already stored.
  A re-fetched history is written only if it starts no later than the stored one. For
  delisted or reassigned tickers Yahoo's "full history" is a stub (AES: 1 row; BBBY and
  MSGS from 2026-07-17, apparently a different company now), and writing it would splice a
  fragment, or another company, onto the stored series. Those symbols keep their stored
  history and are listed in the output.

Progress state: yfinance_universe_backfill_progress.json (symbols already
written are skipped on restart).

Output:
  storage/raw/yfinance/year=YYYY/month=MM/yfinance_universe_batch###_*.parquet
  (filename-prefixed so query.py's CATALOG glob for this table can't collide
  with the pre-existing market_history_*.parquet files in the same directory)
"""

import argparse
import datetime
import json
import os
import sys
import time

import numpy as np
import pandas as pd
import yfinance as yf

from storage_utils import write_partitioned

OUTPUT_DIR = os.path.join("storage", "raw", "yfinance")
PROGRESS_FILE = "yfinance_universe_backfill_progress.json"

DEFAULT_BATCH_SIZE = 50
BATCH_PAUSE = 1.0   # seconds between yf.download() batches -- be polite

WINDOW_DAYS = 14    # incremental: calendar days fetched per symbol to compare and append
REL_TOL = 1e-4      # incremental: stored vs fresh price difference that counts as re-based
                    # (a quarterly dividend moves adj_close by ~1e-3 or more)
MIN_COVERAGE = 0.5  # incremental: below this share of symbols returning data, exit 1


def load_progress(progress_file):
    if os.path.exists(progress_file):
        with open(progress_file) as f:
            return json.load(f)
    return {"done": [], "empty": [], "failed": [], "batch_num": 0}


def save_progress(progress, progress_file):
    with open(progress_file, "w") as f:
        json.dump(progress, f, indent=2)


def russell3000_symbols() -> "list[str]":
    import query as q
    df = q.sql("SELECT symbol FROM securities WHERE is_russell3000 = true")
    return sorted(df["symbol"].tolist())


def fetch_batch(symbols: "list[str]", start: "str | None" = None) -> "dict[str, pd.DataFrame]":
    """One bulk yf.download() call -> {symbol: tidy OHLCV frame}, empty dict
    entries omitted. auto_adjust=False so both raw `close` and split+dividend
    -adjusted `adj_close` are kept (matching tiingo_pipeline.py's convention
    -- analytics/technical.py::_load_ohlcv prefers adj_close when present).
    Full history by default; from `start` (YYYY-MM-DD) when given."""
    span = {"start": start} if start else {"period": "max"}
    raw = yf.download(symbols, auto_adjust=False, progress=False,
                      group_by="ticker", threads=True, **span)
    out = {}
    if raw.empty:
        return out
    # single-symbol download collapses the ticker level; normalize to the
    # same shape as the multi-symbol case so downstream code is uniform
    top_level = set(raw.columns.get_level_values(0)) if isinstance(raw.columns, pd.MultiIndex) else set()
    for sym in symbols:
        if isinstance(raw.columns, pd.MultiIndex):
            if sym not in top_level:
                continue
            df = raw[sym].copy()
        else:
            df = raw.copy() if len(symbols) == 1 else None
            if df is None:
                continue
        df = df.reset_index()
        df.columns = [str(c).strip().lower().replace(" ", "_") for c in df.columns]
        if "close" not in df.columns:
            continue
        df = df.dropna(subset=["close"])
        if df.empty:
            continue
        df["date"] = pd.to_datetime(df["date"], utc=True).dt.strftime("%Y-%m-%d")
        df["symbol"] = sym
        for col in ("open", "high", "low", "close", "adj_close", "volume"):
            if col not in df.columns:
                df[col] = pd.NA
            df[col] = pd.to_numeric(df[col], errors="coerce")
        out[sym] = df[["symbol", "date", "open", "high", "low", "close",
                       "adj_close", "volume"]]
    return out


def full_refetch_reason(stored: "pd.DataFrame | None", fresh: pd.DataFrame) -> "str | None":
    """Why a symbol's full history must be fetched again, or None to append new days.

    stored: the symbol's stored rows inside the window (date, close, adj_close), or None
    when the symbol has no stored rows at all. fresh: the window just fetched.
    """
    if stored is None:
        return "new symbol"
    both = fresh.merge(stored, on="date", suffixes=("", "_stored"))
    if both.empty:
        return "no overlap"
    for col, why in (("close", "close changed (split?)"), ("adj_close", "adj_close re-based")):
        a = both[col].to_numpy(dtype=float)
        b = both[f"{col}_stored"].to_numpy(dtype=float)
        if not np.allclose(a, b, rtol=REL_TOL, atol=0, equal_nan=True):
            return why
    return None


def stored_state(since: str):
    """({symbol: (first stored date, last stored date)},
    {symbol: stored rows on/after `since`})."""
    import query as q
    span = q.sql("SELECT symbol, MIN(date) AS first_date, MAX(date) AS last_date "
                 "FROM yfinance_universe_prices GROUP BY symbol")
    tail = q.sql("SELECT symbol, date, close, adj_close FROM yfinance_universe_prices "
                 f"WHERE date >= '{since}'")
    return ({s: (f, l) for s, f, l in zip(span["symbol"], span["first_date"], span["last_date"])},
            {s: g.drop(columns="symbol") for s, g in tail.groupby("symbol")})


def _stamp() -> str:
    # A time-stamped name: a same-day rerun must not overwrite an earlier run's files
    # (write_partitioned replaces a same-name file), or curated could lose re-based history.
    return datetime.datetime.utcnow().strftime("%Y%m%dT%H%M%S")


def incremental(batch_size=DEFAULT_BATCH_SIZE, window_days=WINDOW_DAYS) -> int:
    """Nightly refresh; returns the exit code. See the module docstring."""
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    since = (datetime.date.today() - datetime.timedelta(days=window_days)).isoformat()
    span, tail = stored_state(since)
    last = {s: l for s, (f, l) in span.items()}
    universe = sorted(set(russell3000_symbols()) | set(last))
    now = datetime.datetime.utcnow()
    print(f"Incremental: {len(universe)} symbols (Russell 3000 + stored), window from {since}.")

    appended, full, reasons, no_data = [], [], {}, []
    for i in range(0, len(universe), batch_size):
        chunk = universe[i:i + batch_size]
        try:
            fetched = fetch_batch(chunk, start=since)
        except Exception as exc:
            print(f"  window batch starting {chunk[0]}: ERROR -- {exc}")
            fetched = {}
        for sym in chunk:
            fresh = fetched.get(sym)
            stored = tail.get(sym, pd.DataFrame(columns=["date", "close", "adj_close"])) \
                if sym in last else None
            if fresh is None:
                # No rows in the window. A new symbol still gets its full history tried;
                # a stored one is left alone (delisted, or a transient miss).
                if stored is None:
                    full.append(sym)
                    reasons["new symbol"] = reasons.get("new symbol", 0) + 1
                else:
                    no_data.append(sym)
                continue
            why = full_refetch_reason(stored, fresh)
            if why:
                full.append(sym)
                reasons[why] = reasons.get(why, 0) + 1
            else:
                new = fresh[fresh["date"] > last[sym]]
                if not new.empty:
                    appended.append(new)
        time.sleep(BATCH_PAUSE)

    covered = len(universe) - len(no_data)
    if appended:
        out = pd.concat(appended, ignore_index=True)
        out["fetched_at"] = now.isoformat()
        name = f"yfinance_universe_incr_{_stamp()}.parquet"
        write_partitioned(out, OUTPUT_DIR, name)
        print(f"  appended {len(out):,} new rows for {out['symbol'].nunique():,} symbols -> {name}")
    print(f"  full history needed for {len(full):,} symbols: "
          + (", ".join(f"{k} {v:,}" for k, v in sorted(reasons.items())) or "none"))

    full_ok, full_missing, partial = 0, [], []
    for n, i in enumerate(range(0, len(full), batch_size), 1):
        chunk = full[i:i + batch_size]
        try:
            fetched = fetch_batch(chunk)
        except Exception as exc:
            print(f"  full batch starting {chunk[0]}: ERROR -- {exc}")
            fetched = {}
        full_missing += [s for s in chunk if s not in fetched]
        for sym in [s for s in fetched if s in span]:
            if fetched[sym]["date"].min() > span[sym][0]:
                partial.append(f"{sym} from {fetched[sym]['date'].min()}")
                del fetched[sym]
        if fetched:
            out = pd.concat(fetched.values(), ignore_index=True)
            out["fetched_at"] = now.isoformat()
            name = f"yfinance_universe_full{n:03d}_{_stamp()}.parquet"
            write_partitioned(out, OUTPUT_DIR, name)
            full_ok += len(fetched)
        time.sleep(BATCH_PAUSE)
    if full:
        print(f"  full history written for {full_ok:,}; no data for {len(full_missing):,}"
              + (f" ({', '.join(full_missing[:10])}{' ...' if len(full_missing) > 10 else ''})"
                 if full_missing else ""))
    if partial:
        print(f"  kept stored history for {len(partial):,} whose Yahoo history starts later "
              f"(stub, or ticker reused): {', '.join(partial[:10])}"
              + (" ..." if len(partial) > 10 else ""))
    print(f"  no rows in the window for {len(no_data):,} stored symbols"
          + (f" ({', '.join(no_data[:10])}{' ...' if len(no_data) > 10 else ''})" if no_data else ""))

    # "Nothing found" vs "could not look": a mostly empty answer is an outage, not data.
    if covered < MIN_COVERAGE * len(universe):
        print(f"FAIL: only {covered:,} of {len(universe):,} symbols returned data "
              f"(need {MIN_COVERAGE:.0%}); Yahoo down or refusing.")
        return 1
    return 0


def main(batch_size=DEFAULT_BATCH_SIZE, progress_file=PROGRESS_FILE):
    os.makedirs(OUTPUT_DIR, exist_ok=True)

    all_symbols = russell3000_symbols()
    progress = load_progress(progress_file)
    # `empty` symbols are RETRIED on every run: a bulk yf.download() can
    # transiently return no rows for a valid symbol (the 2026-08-08 run wrongly
    # marked real large caps like THO/TREX/SMG as empty), so empty is not a
    # terminal state. Only done/failed are skipped during resume.
    already_handled = set(progress["done"]) | set(progress["failed"])
    remaining = [s for s in all_symbols if s not in already_handled]

    print(f"Russell 3000 universe: {len(all_symbols)} symbols total, "
         f"{len(already_handled)} already handled, {len(remaining)} remaining.")
    if not remaining:
        print("Nothing left to do.")
        return

    now = datetime.datetime.utcnow()
    today = now.strftime("%Y%m%d")

    for chunk_start in range(0, len(remaining), batch_size):
        chunk = remaining[chunk_start:chunk_start + batch_size]
        try:
            fetched = fetch_batch(chunk)
        except Exception as exc:
            print(f"  batch starting {chunk[0]}: ERROR — {exc}")
            progress["failed"].extend(chunk)
            save_progress(progress, progress_file)
            time.sleep(BATCH_PAUSE)
            continue

        results = []
        for sym in chunk:
            if sym in fetched:
                results.append(fetched[sym])
                progress["done"].append(sym)
            else:
                progress["empty"].append(sym)

        if results:
            combined = pd.concat(results, ignore_index=True)
            combined["fetched_at"] = now.isoformat()
            progress["batch_num"] += 1
            filename = f"yfinance_universe_batch{progress['batch_num']:04d}_{today}.parquet"
            write_partitioned(combined, OUTPUT_DIR, filename)
            print(f"  batch {progress['batch_num']}: {len(combined):,} rows, "
                 f"{len(results)}/{len(chunk)} symbols -> {filename}")
        else:
            print(f"  batch starting {chunk[0]}: 0/{len(chunk)} symbols returned data")

        save_progress(progress, progress_file)
        total_done = len(progress["done"]) + len(progress["empty"])
        print(f"  progress: {total_done}/{len(all_symbols)} symbols handled "
             f"({len(progress['done'])} with data, {len(progress['empty'])} empty, "
             f"{len(progress['failed'])} failed)")
        time.sleep(BATCH_PAUSE)

    print("\n--- YFINANCE UNIVERSE BACKFILL COMPLETE (this run) ---")
    print(f"Total done: {len(progress['done'])}, empty: {len(progress['empty'])}, "
         f"failed: {len(progress['failed'])}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Chunked/resumable Yahoo Finance Russell 3000 adjusted-close backfill")
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE,
                        help=f"Symbols per yf.download() batch (default {DEFAULT_BATCH_SIZE})")
    parser.add_argument("--progress-file", default=PROGRESS_FILE,
                        help=f"Progress state JSON (default {PROGRESS_FILE})")
    parser.add_argument("--incremental", action="store_true",
                        help="Nightly refresh: append new days, re-fetch full history for "
                             "symbols whose prices were re-based (see the module docstring)")
    args = parser.parse_args()
    if args.incremental:
        sys.exit(incremental(batch_size=args.batch_size))
    main(batch_size=args.batch_size, progress_file=args.progress_file)
