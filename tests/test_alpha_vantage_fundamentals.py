"""alpha_vantage_fundamentals_pipeline: budget use and premium-only refusals, with HTTP faked."""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import alpha_vantage_fundamentals_pipeline as av  # noqa: E402

SYMBOLS = [f"S{i:02d}" for i in range(30)]
PREMIUM = {"Information": "Thank you for using Alpha Vantage! This is a premium endpoint. "
                          "You may subscribe to any of the premium plans."}


class _Resp:
    def __init__(self, payload=None, text="", status=200):
        self._payload, self.text, self.status_code = payload, text, status

    def json(self):
        return self._payload


def _server(premium=()):
    """A fake AV: records each function called; functions in `premium` refuse."""
    calls = []

    def get(url, params=None, timeout=None):
        fn = params["function"]
        calls.append(fn)
        if fn in premium:
            return _Resp(PREMIUM)
        if fn == "EARNINGS_CALENDAR":
            return _Resp(text="symbol,reportDate\nAAA,2026-12-20\n")
        if fn == "EARNINGS":
            return _Resp({"quarterlyEarnings": [{"fiscalDateEnding": "2026-09-30", "reportedEPS": "1"}]})
        if fn in ("DIVIDENDS", "INSIDER_TRANSACTIONS"):
            return _Resp({"data": [{"ex_dividend_date": "2026-11-01", "amount": "0.5"}]})
        if fn == "TOP_GAINERS_LOSERS":
            return _Resp({"top_gainers": [{"ticker": "AAA"}], "top_losers": [], "most_actively_traded": []})
        raise AssertionError(f"unexpected function {fn}")

    return get, calls


@pytest.fixture
def offline(monkeypatch, tmp_path):
    monkeypatch.setattr(av, "AV_API_KEY", "test-key")
    monkeypatch.setattr(av, "BASE_DIR", str(tmp_path))
    monkeypatch.setattr(av, "get_dji_symbols", lambda: list(SYMBOLS))
    monkeypatch.setattr(av.time, "sleep", lambda s: None)

    def install(premium=()):
        get, calls = _server(premium)
        monkeypatch.setattr(av.requests, "get", get)
        return calls

    return install


def test_incremental_run_skips_premium_endpoints_and_fits_the_budget(offline, tmp_path):
    calls = offline()
    assert av.run_pipeline(max_requests=av.DEFAULT_MAX_REQUESTS) == 0
    assert "OVERVIEW" not in calls and "NEWS_SENTIMENT" not in calls
    assert len(calls) <= av.DEFAULT_MAX_REQUESTS
    # Every section gets its share, including top gainers/losers, which the
    # premium calls used to crowd out of the budget.
    assert calls.count("EARNINGS") == av.INCREMENTAL_EARNINGS_N
    assert calls.count("DIVIDENDS") == av.INCREMENTAL_DIVIDENDS_N
    assert calls.count("INSIDER_TRANSACTIONS") == av.INCREMENTAL_INSIDER_N
    assert calls.count("TOP_GAINERS_LOSERS") == 1
    assert (tmp_path / "top_gainers_losers").exists()


def test_premium_refusal_fails_the_run_and_names_the_endpoint(offline, capsys):
    offline(premium={"DIVIDENDS"})
    assert av.run_pipeline(max_requests=av.DEFAULT_MAX_REQUESTS) == 1
    assert "premium-only on the free key, nothing fetched: DIVIDENDS" in capsys.readouterr().out


def test_refusals_do_not_leak_into_the_next_run(offline):
    offline(premium={"EARNINGS"})
    assert av.run_pipeline(max_requests=av.DEFAULT_MAX_REQUESTS) == 1
    offline()
    assert av.run_pipeline(max_requests=av.DEFAULT_MAX_REQUESTS) == 0


def test_rate_limit_information_is_not_a_premium_refusal(offline, monkeypatch):
    offline()
    av.PREMIUM_REFUSALS.clear()
    monkeypatch.setattr(av.requests, "get", lambda *a, **k: _Resp(
        {"Information": "We have detected your API key and our standard API rate limit is 25 requests per day."}))
    assert av.get_with_backoff({"function": "EARNINGS", "symbol": "AAA"}) is None
    assert av.PREMIUM_REFUSALS == []
