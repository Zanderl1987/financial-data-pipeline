"""company_profile_pipeline: the profile and yfinance_overview rows, with yfinance faked."""

import os
import sys

import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import company_profile_pipeline as cp  # noqa: E402

# Shaped like yfinance 1.5.1's Ticker("AAPL").info on 2026-12-14 (trimmed).
INFO = {
    "longName": "Apple Inc.", "quoteType": "EQUITY", "sector": "Technology",
    "industry": "Consumer Electronics", "exchange": "NMS", "currency": "USD",
    "longBusinessSummary": "Designs phones.", "fullTimeEmployees": 166000,
    "marketCap": 4850697371648, "currentPrice": 333.79, "trailingPE": 37.17038,
    "forwardPE": 31.570217, "trailingEps": 8.98, "dividendRate": 1.08,
    "dividendYield": 0.32,  # a percent in yfinance 1.5, unlike the margins below
    "profitMargins": 0.27604, "beta": 1.071, "fiftyTwoWeekHigh": 360.83,
    "exDividendDate": 1794441600, "mostRecentQuarter": 1790380800,
    "numberOfAnalystOpinions": 38,
}


def test_overview_row_maps_yfinance_fields():
    row = cp.overview_row("AAPL", INFO, "2026-12-14", "2026-12-14T09:00:00")
    assert row["symbol"] == "AAPL" and row["snapshot_date"] == "2026-12-14"
    assert row["market_cap"] == 4850697371648
    assert row["trailing_pe"] == pytest.approx(37.17038)
    assert row["eps_ttm"] == pytest.approx(8.98)
    assert row["profit_margin"] == pytest.approx(0.27604)
    assert row["analyst_count"] == 38
    assert row["ex_dividend_date"] == "2026-11-12"
    assert row["latest_quarter"] == "2026-09-26"


def test_dividend_yield_is_a_fraction_computed_from_rate_and_price():
    row = cp.overview_row("AAPL", INFO, "2026-12-14", "t")
    assert row["dividend_yield"] == pytest.approx(1.08 / 333.79)
    assert row["dividend_yield"] < 0.01  # not yfinance's percent-scaled 0.32


def test_dividend_yield_zero_for_non_payers_and_none_without_a_price():
    assert cp.overview_row("X", {**INFO, "dividendRate": 0}, "d", "t")["dividend_yield"] == 0.0
    assert cp.overview_row("X", {**INFO, "currentPrice": None}, "d", "t")["dividend_yield"] is None


def test_unparseable_and_infinite_numbers_become_none():
    info = {**INFO, "trailingPE": "Infinity", "forwardPE": float("inf"), "beta": "n/a"}
    row = cp.overview_row("X", info, "d", "t")
    assert row["trailing_pe"] is None and row["forward_pe"] is None and row["beta"] is None


def test_missing_fields_are_none_and_no_hive_shadowed_columns():
    row = cp.overview_row("X", {"longName": "X Corp"}, "d", "t")
    assert row["market_cap"] is None and row["ex_dividend_date"] is None
    # year/month would be overwritten by Hive partition columns on read.
    assert not {"year", "month"} & set(row)


def test_main_writes_both_tables(tmp_path, monkeypatch):
    monkeypatch.setattr(cp, "OUTPUT_DIR", str(tmp_path / "company_profile"))
    monkeypatch.setattr(cp, "OVERVIEW_DIR", str(tmp_path / "yfinance_overview"))
    monkeypatch.setattr(cp, "REQUEST_GAP", 0)
    monkeypatch.setattr(cp, "fetch_info", lambda s: INFO if s != "GONE" else None)

    assert cp.main(["--symbols", "AAPL", "MSFT", "GONE"]) == 0

    prof = pd.concat(pd.read_parquet(p) for p in (tmp_path / "company_profile").rglob("*.parquet"))
    ov = pd.concat(pd.read_parquet(p) for p in (tmp_path / "yfinance_overview").rglob("*.parquet"))
    assert sorted(prof["symbol"]) == ["AAPL", "MSFT"]
    assert sorted(ov["symbol"]) == ["AAPL", "MSFT"]
    assert ov["snapshot_date"].nunique() == 1


def test_main_exits_nonzero_when_nothing_comes_back(tmp_path, monkeypatch):
    monkeypatch.setattr(cp, "OUTPUT_DIR", str(tmp_path / "a"))
    monkeypatch.setattr(cp, "OVERVIEW_DIR", str(tmp_path / "b"))
    monkeypatch.setattr(cp, "REQUEST_GAP", 0)
    monkeypatch.setattr(cp, "fetch_info", lambda s: None)
    assert cp.main(["--symbols", "AAPL"]) == 1
    assert not (tmp_path / "a").exists() and not (tmp_path / "b").exists()
