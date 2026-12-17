"""
finnhub_expansion_pipeline and finnhub_fundamentals_pipeline: no calls to the
paid-only endpoints, and an empty required feed fails the run.

Found 2026-12-17: 14 of their endpoints returned HTTP 403 for all 30 symbols
every night (~390 wasted calls), their tables never held a row, and both runs
printed "Warning: No data collected" and exited 0. No network here:
get_with_backoff is faked per endpoint.
"""

import os
import sys

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

import finnhub_expansion_pipeline as fx  # noqa: E402
import finnhub_fundamentals_pipeline as ff  # noqa: E402

PAID_ONLY = {
    "stock/esg", "stock/congressional-trading", "stock/supply-chain",
    "stock/social-sentiment", "stock/earnings-quality-score", "economic-calendar",
    "stock/eps-estimate", "stock/revenue-estimate", "stock/ownership", "stock/split",
    "stock/executive", "stock/filings-sentiment", "stock/transcripts/list",
    "news-sentiment",
}

GOOD = {
    "stock/insider-sentiment": lambda s: {"data": [{"symbol": s, "year": 2026, "month": 11,
                                                    "change": 10, "mspr": 5.0}]},
    "stock/filings": lambda s: [{"symbol": s, "filedDate": "2026-11-01", "form": "10-Q"}],
    "stock/lobbying": lambda s: {"data": [{"symbol": s, "name": "X", "year": 2025, "period": "q4"}]},
    "stock/usa-spending": lambda s: {"data": [{"symbol": s, "actionDate": "2026-10-01",
                                               "awardingAgencyName": "DoD"}]},
    "stock/uspto-patent": lambda s: {"data": [{"symbol": s, "patentNumber": "1"}]},
    "stock/visa-application": lambda s: {"data": [{"symbol": s, "caseNumber": "1"}]},
    "stock/earnings": lambda s: [{"symbol": s, "year": 2026, "quarter": 3, "actual": 1.0}],
    "stock/peers": lambda s: [s, "PEER"],
}


def _fake_api(monkeypatch, module, tmp_path):
    calls, empty = [], set()

    def _get(endpoint, params=None):
        calls.append(endpoint)
        if endpoint in PAID_ONLY:
            return None  # what get_with_backoff returns after a 403
        if endpoint in empty:
            return {"data": []}
        return GOOD[endpoint](params["symbol"])

    monkeypatch.setattr(module, "get_with_backoff", _get)
    monkeypatch.setattr(module, "FINNHUB_API_KEY", "test-key")
    monkeypatch.setattr(module, "get_dji_symbols", lambda: ["AAPL", "MSFT"])
    monkeypatch.setattr(module, "DIRS", {k: str(tmp_path / k) for k in module.DIRS})
    saved = {}
    monkeypatch.setattr(module, "write_partitioned",
                        lambda df, d, f: saved.setdefault(os.path.basename(d), df) is not None and f)
    return calls, empty, saved


@pytest.fixture
def expansion(monkeypatch, tmp_path):
    return _fake_api(monkeypatch, fx, tmp_path)


@pytest.fixture
def fundamentals(monkeypatch, tmp_path):
    return _fake_api(monkeypatch, ff, tmp_path)


def test_expansion_skips_paid_endpoints_and_saves_six_feeds(expansion):
    calls, empty, saved = expansion
    assert fx.main([]) == 0
    assert not PAID_ONLY & set(calls)
    assert set(saved) == {"insider_sentiment", "sec_filings", "lobbying", "usa_spending",
                          "uspto_patents", "visa_applications"}


@pytest.mark.parametrize("endpoint", ["stock/lobbying", "stock/visa-application",
                                      "stock/uspto-patent", "stock/usa-spending"])
def test_expansion_lagging_feed_may_be_empty(expansion, endpoint):
    calls, empty, saved = expansion
    empty.add(endpoint)
    assert fx.main([]) == 0


@pytest.mark.parametrize("endpoint", ["stock/insider-sentiment", "stock/filings"])
def test_expansion_empty_required_feed_fails(expansion, endpoint):
    calls, empty, saved = expansion
    empty.add(endpoint)
    assert fx.main([]) == 1
    assert len(saved) == 5  # the rest is still written


def test_fundamentals_skips_paid_endpoints_and_saves_two_feeds(fundamentals):
    calls, empty, saved = fundamentals
    assert ff.main([]) == 0
    assert not PAID_ONLY & set(calls)
    assert set(saved) == {"earnings_history", "peers"}
    assert "obs_year" in saved["earnings_history"].columns  # never a bare `year`


@pytest.mark.parametrize("endpoint", ["stock/earnings", "stock/peers"])
def test_fundamentals_empty_feed_fails(fundamentals, endpoint):
    calls, empty, saved = fundamentals
    empty.add(endpoint)
    assert ff.main([]) == 1


@pytest.mark.parametrize("module", [fx, ff])
def test_missing_key_exits_1(module, monkeypatch):
    monkeypatch.setattr(module, "FINNHUB_API_KEY", None)
    assert module.main([]) == 1


def test_removed_tables_are_not_in_the_catalog():
    import query as q
    import run_all
    gone = ["finnhub_esg", "finnhub_supply_chain", "finnhub_social_sentiment",
            "finnhub_earnings_quality", "finnhub_economic_calendar",
            "finnhub_eps_estimates", "finnhub_revenue_estimates", "finnhub_ownership",
            "finnhub_splits", "finnhub_executives", "finnhub_filing_sentiment",
            "finnhub_transcripts", "finnhub_company_news_sentiment"]
    produced = {t for s in run_all.PIPELINES for t in (s.tables or [])}
    for t in gone:
        assert t not in q.CATALOG
        assert t not in produced
