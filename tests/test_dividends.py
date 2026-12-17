"""
Dividends: analytics/events.py reads alpha_vantage_dividends, and the unwired
Finnhub dividend_pipeline.py exits 1 when it fetches nothing.

Found 2026-12-17: the Finnhub `dividends` table never held a row (/stock/dividend2
is paid-only and 403'd for all 30 symbols) while its nightly step showed PASS,
and dividend_history()/dividend_calendar() read that empty table. They would have
crashed even with rows: q.load(start=...) filters on a `date` column the table
did not have.
"""

import datetime
import os
import sys

import duckdb
import pandas as pd
import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

import query as q  # noqa: E402
from analytics import events  # noqa: E402

TODAY = datetime.date.today()


def _d(days):
    return (TODAY + datetime.timedelta(days=days)).isoformat()


@pytest.fixture
def av_dividends(monkeypatch):
    """A fresh DuckDB connection holding only a fake alpha_vantage_dividends,
    shaped like the real one (all VARCHAR, 'None' for unknown dates)."""
    rows = pd.DataFrame([
        # ticker, ex, decl, record, pay, amount, fetched_at
        ("AAPL", _d(-400), "None", "None", "None", "0.24", "2026-01-01T00:00:00"),
        ("AAPL", _d(-30), _d(-40), _d(-30), _d(-26), "0.26", "2026-11-01T00:00:00"),
        # same dividend fetched again later with a corrected amount: newest wins
        ("AAPL", _d(-30), _d(-40), _d(-30), _d(-26), "0.27", "2026-12-01T00:00:00"),
        ("MSFT", _d(10), _d(-20), _d(10), _d(30), "0.98", "2026-12-01T00:00:00"),
        ("KO", _d(90), _d(5), _d(90), _d(100), "0.53", "2026-12-01T00:00:00"),
        ("JPM", _d(-3), _d(-30), _d(-3), _d(20), "1.50", "2026-12-01T00:00:00"),
    ], columns=["ticker", "ex_dividend_date", "declaration_date", "record_date",
                "payment_date", "amount", "fetched_at"])
    con = duckdb.connect()
    con.register("_rows", rows)
    con.execute("CREATE TABLE alpha_vantage_dividends AS SELECT * FROM _rows")
    monkeypatch.setattr(q, "_CON", con)
    yield
    con.close()


def test_history_reads_alpha_vantage_with_the_documented_columns(av_dividends):
    df = events.dividend_history()
    assert list(df.columns) == ["symbol", "ex_date", "pay_date", "record_date",
                                "declaration_date", "amount"]
    assert len(df) == 5  # the refetched AAPL dividend appears once
    assert df["ex_date"].is_monotonic_decreasing


def test_history_keeps_the_newest_fetch_and_maps_none_to_null(av_dividends):
    df = events.dividend_history("aapl")
    assert df["amount"].tolist() == [0.27, 0.24]
    old = df.iloc[1]
    assert pd.isna(old["pay_date"]) and pd.isna(old["declaration_date"])


def test_history_filters_symbols_and_start(av_dividends):
    df = events.dividend_history(["AAPL", "MSFT"], start=_d(-60))
    assert sorted(df["symbol"]) == ["AAPL", "MSFT"]
    assert (df["ex_date"] >= _d(-60)).all()


def test_history_rejects_a_non_ticker(av_dividends):
    with pytest.raises(ValueError, match="Not a ticker"):
        events.dividend_history("AAPL' OR 1=1 --")


def test_calendar_window(av_dividends):
    df = events.dividend_calendar(days_ahead=60, days_back=7)
    assert list(df.columns) == ["symbol", "ex_date", "pay_date", "amount"]
    assert df["symbol"].tolist() == ["JPM", "MSFT"]  # KO is 90 days out; AAPL 30 back


def test_missing_table_returns_empty(monkeypatch):
    monkeypatch.setattr(q, "_CON", duckdb.connect())
    assert events.dividend_history().empty
    assert events.dividend_calendar().empty


def test_finnhub_dividends_table_is_gone_from_the_catalog():
    import run_all
    assert "dividends" not in q.CATALOG
    assert all("dividends" not in (s.tables or []) for s in run_all.PIPELINES)
    assert "alpha_vantage_dividends" in q.CATALOG


class TestDividendPipelineExitCode:
    @pytest.fixture
    def dp(self, monkeypatch, tmp_path):
        import dividend_pipeline as dp
        monkeypatch.setattr(dp, "FINNHUB_API_KEY", "test-key")
        monkeypatch.setattr(dp, "get_dji_symbols", lambda: ["AAPL", "MSFT"])
        monkeypatch.setattr(dp, "OUTPUT_DIR", str(tmp_path))
        written = {}
        monkeypatch.setattr(dp, "write_partitioned",
                            lambda df, d, f: written.setdefault("df", df) is not None and f)
        return dp, written

    def test_nothing_fetched_exits_1(self, dp, monkeypatch):
        mod, written = dp
        monkeypatch.setattr(mod, "fetch_dividends", lambda *a: None)  # every symbol 403'd
        assert mod.main([]) == 1
        assert "df" not in written

    def test_data_fetched_exits_0(self, dp, monkeypatch):
        mod, written = dp
        monkeypatch.setattr(mod, "fetch_dividends", lambda s, a, b: pd.DataFrame(
            {"symbol": [s], "ex_date": ["2026-11-12"], "amount": [0.27]}))
        assert mod.main([]) == 0
        assert len(written["df"]) == 2

    def test_missing_key_exits_1(self, dp, monkeypatch):
        mod, _ = dp
        monkeypatch.setattr(mod, "FINNHUB_API_KEY", None)
        assert mod.main([]) == 1
