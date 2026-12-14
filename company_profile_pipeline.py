#!/usr/bin/env python3
"""
Company Profile Pipeline:
  Snapshot of company descriptive/reference data -- business description,
  sector, industry, website, employee count, HQ address -- for the broad
  S&P 500 universe (via symbol_universe.get_broad_universe()).

  Source: yfinance Ticker.info (free, keyless). Complements the existing
  `securities` reference table (name/sector/industry/market-cap/index
  membership) with the free-text business description and HQ details that
  no other pipeline in this repo captures. Finnhub's /stock/profile2
  (finnhub_profile table) does NOT include a description field.

  Snapshot-only, like schwab_quotes -- no history dimension, run this
  periodically to refresh. curated.py dedups to one row per symbol.

  The same Ticker.info reply also carries valuation and fundamentals fields
  (market cap, P/E, EPS, margins, beta, 52-week range, analyst targets). Those
  go to a second table, yfinance_overview, at no extra request cost. It replaces
  alpha_vantage_overview, whose OVERVIEW endpoint went premium-only on
  2026-10-07. Unlike company_profile it keeps one row per symbol per day
  (curated key symbol + snapshot_date), so the numbers build a history.

CLI:
  python company_profile_pipeline.py                    # broad universe (S&P 500)
  python company_profile_pipeline.py --symbols AAPL MSFT # override universe

Output:
  storage/raw/company_profile/year=YYYY/month=MM/company_profile_{YYYYMMDD}.parquet
  storage/raw/yfinance_overview/year=YYYY/month=MM/yfinance_overview_{YYYYMMDD}.parquet
  CATALOG tables: company_profile, yfinance_overview
"""

import argparse
import datetime
import math
import os
import sys
import time

import pandas as pd
import yfinance as yf

from storage_utils import write_partitioned

OUTPUT_DIR = os.path.join("storage", "raw", "company_profile")
OVERVIEW_DIR = os.path.join("storage", "raw", "yfinance_overview")

# yfinance_overview column -> Ticker.info key. Ratios (margins, returns,
# growth, payout) are fractions, as yfinance gives them. dividend_yield is not
# here: see overview_row().
OVERVIEW_NUMERIC = {
    "market_cap":                "marketCap",
    "enterprise_value":          "enterpriseValue",
    "price":                     "currentPrice",
    "trailing_pe":               "trailingPE",
    "forward_pe":                "forwardPE",
    "peg_ratio":                 "trailingPegRatio",
    "price_to_book":             "priceToBook",
    "price_to_sales_ttm":        "priceToSalesTrailing12Months",
    "ev_to_revenue":             "enterpriseToRevenue",
    "ev_to_ebitda":              "enterpriseToEbitda",
    "eps_ttm":                   "trailingEps",
    "eps_forward":               "forwardEps",
    "book_value_per_share":      "bookValue",
    "dividend_per_share":        "dividendRate",
    "payout_ratio":              "payoutRatio",
    "beta":                      "beta",
    "week52_high":               "fiftyTwoWeekHigh",
    "week52_low":                "fiftyTwoWeekLow",
    "ma_50d":                    "fiftyDayAverage",
    "ma_200d":                   "twoHundredDayAverage",
    "shares_outstanding":        "sharesOutstanding",
    "shares_float":              "floatShares",
    "revenue_ttm":               "totalRevenue",
    "revenue_per_share_ttm":     "revenuePerShare",
    "ebitda":                    "ebitda",
    "gross_margin":              "grossMargins",
    "operating_margin":          "operatingMargins",
    "profit_margin":             "profitMargins",
    "return_on_assets":          "returnOnAssets",
    "return_on_equity":          "returnOnEquity",
    "revenue_growth_yoy":        "revenueGrowth",
    "earnings_growth_yoy":       "earningsGrowth",
    "earnings_quarterly_growth": "earningsQuarterlyGrowth",
    "pct_insiders":              "heldPercentInsiders",
    "pct_institutions":          "heldPercentInstitutions",
    "analyst_target_price":      "targetMeanPrice",
    "recommendation_mean":       "recommendationMean",
    "analyst_count":             "numberOfAnalystOpinions",
}
OVERVIEW_DATES = {
    "ex_dividend_date": "exDividendDate",
    "dividend_date":    "dividendDate",
    "latest_quarter":   "mostRecentQuarter",
    "fiscal_year_end":  "lastFiscalYearEnd",
}

REQUEST_GAP = 0.3  # seconds between symbols -- be polite, avoid throttling
MAX_RETRIES = 3
BACKOFF_SECONDS = 15


def _yf_symbol(symbol: str) -> str:
    """Normalize a share-class ticker to Yahoo's hyphenated convention.

    symbol_universe.get_broad_universe() sources raw IVV holding_ticker
    values, which use a space for multi-class tickers (e.g. "BRK B",
    "BF B"). Yahoo's quoteSummary endpoint 404s on that form and expects
    a hyphen ("BRK-B", "BF-B") instead.
    """
    return symbol.replace(" ", "-")


def fetch_info(symbol: str) -> dict | None:
    """Ticker.info for one symbol, or None when Yahoo has no such company."""
    yf_symbol = _yf_symbol(symbol)
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            info = yf.Ticker(yf_symbol).info
            if not info or not info.get("longName"):
                return None
            return info
        except Exception as e:
            if attempt == MAX_RETRIES:
                print(f"  {symbol} ({yf_symbol}): ERROR -- {e}")
                return None
            time.sleep(BACKOFF_SECONDS)
    return None


def profile_row(symbol: str, info: dict, fetched_at: str) -> dict:
    return {
        "symbol":       symbol,
        "company_name": info.get("longName") or info.get("shortName"),
        "description":  info.get("longBusinessSummary"),
        "sector":       info.get("sector"),
        "industry":     info.get("industry"),
        "website":      info.get("website"),
        "employees":    info.get("fullTimeEmployees"),
        "address":      info.get("address1"),
        "city":         info.get("city"),
        "state":        info.get("state"),
        "country":      info.get("country"),
        "exchange":     info.get("exchange"),
        "currency":     info.get("currency"),
        "fetched_at":   fetched_at,
    }


def _number(value) -> float | None:
    """A finite float, or None. Yahoo sends 'Infinity' strings for some ratios."""
    if value is None or isinstance(value, bool):
        return None
    try:
        x = float(value)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _epoch_date(value) -> str | None:
    x = _number(value)
    if x is None:
        return None
    return datetime.datetime.fromtimestamp(x, datetime.timezone.utc).date().isoformat()


def overview_row(symbol: str, info: dict, snapshot_date: str, fetched_at: str) -> dict:
    row = {
        "symbol":        symbol,
        "snapshot_date": snapshot_date,
        "company_name":  info.get("longName") or info.get("shortName"),
        "quote_type":    info.get("quoteType"),
        "sector":        info.get("sector"),
        "industry":      info.get("industry"),
        "exchange":      info.get("exchange"),
        "currency":      info.get("currency"),
    }
    for col, key in OVERVIEW_NUMERIC.items():
        row[col] = _number(info.get(key))
    for col, key in OVERVIEW_DATES.items():
        row[col] = _epoch_date(info.get(key))
    # Forward dividend / price, a fraction. Computed rather than read: yfinance's
    # own dividendYield has been both a fraction and a percent across versions
    # (1.5 sends 0.32 for a 0.32% yield, while its margins are fractions).
    rate, price = row["dividend_per_share"], row["price"]
    row["dividend_yield"] = rate / price if rate is not None and price else None
    row["fetched_at"] = fetched_at
    return row


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Company profile / description pipeline (yfinance, no API key)")
    parser.add_argument("--symbols", nargs="+", default=None,
                         help="Specific symbols to fetch (default: broad S&P 500 universe).")
    args = parser.parse_args(argv)

    if args.symbols:
        symbols = [s.strip().upper() for s in args.symbols]
    else:
        from symbol_universe import get_broad_universe
        symbols = get_broad_universe()

    print(f"Company Profile Pipeline  symbols={len(symbols)}\n")

    now = datetime.datetime.utcnow()
    fetched_at, snapshot_date = now.isoformat(), now.date().isoformat()
    rows, overview = [], []
    for i, symbol in enumerate(symbols, 1):
        info = fetch_info(symbol)
        if info:
            rows.append(profile_row(symbol, info, fetched_at))
            overview.append(overview_row(symbol, info, snapshot_date, fetched_at))
        else:
            print(f"  {symbol}: no data")
        if i % 50 == 0:
            print(f"  Progress: {i}/{len(symbols)}")
        time.sleep(REQUEST_GAP)

    if not rows:
        print("! FAIL: no data retrieved")
        return 1

    df = pd.DataFrame(rows)
    today_str = now.strftime("%Y%m%d")
    out_path = write_partitioned(df, OUTPUT_DIR, f"company_profile_{today_str}.parquet")
    ov = pd.DataFrame(overview)
    ov_path = write_partitioned(ov, OVERVIEW_DIR, f"yfinance_overview_{today_str}.parquet")

    print(f"\n--- COMPANY PROFILE PIPELINE COMPLETE ---")
    print(f"Saved {len(df)} rows -> {out_path}")
    with_desc = df["description"].notna().sum()
    print(f"  {with_desc}/{len(df)} rows have a business description")
    print(f"Saved {len(ov)} rows -> {ov_path}")
    print(f"  {ov['market_cap'].notna().sum()}/{len(ov)} rows have a market cap")
    return 0


if __name__ == "__main__":
    sys.exit(main())
