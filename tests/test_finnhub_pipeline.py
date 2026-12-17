"""
finnhub_pipeline: no calls to the paid-only endpoints, and an empty feed fails
the run.

Found 2026-12-17: /stock/price-target and /stock/upgrade-downgrade returned
HTTP 403 for all 30 symbols every night (60 wasted calls), their tables never
held a row, and the run printed "Warning: No data collected" and exited 0.
No network here: get_with_backoff is faked per endpoint.
"""

import os
import sys

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

import finnhub_pipeline as fp  # noqa: E402

GOOD = {
    "stock/profile2": lambda s: {"name": f"{s} Inc", "ticker": s},
    "quote": lambda s: {"o": 1, "h": 2, "l": 0.5, "c": 1.5, "pc": 1, "d": 0.5,
                        "dp": 50, "t": 1765900800},
    "stock/metric": lambda s: {"metric": {"beta": 1.1}},
    "stock/recommendation": lambda s: [{"symbol": s, "buy": 10, "period": "2026-12-01"}],
    "company-news": lambda s: [{"id": 1, "headline": "x", "datetime": 1765900800}],
}


@pytest.fixture
def api(monkeypatch, tmp_path):
    calls = []
    refused = set()

    def _get(endpoint, params=None):
        calls.append(endpoint)
        if endpoint in refused or endpoint not in GOOD:
            return None  # what get_with_backoff returns after a 403
        return GOOD[endpoint](params["symbol"])

    monkeypatch.setattr(fp, "get_with_backoff", _get)
    monkeypatch.setattr(fp, "FINNHUB_API_KEY", "test-key")
    monkeypatch.setattr(fp, "get_dji_symbols", lambda: ["AAPL", "MSFT"])
    monkeypatch.setattr(fp, "DIRS", {k: str(tmp_path / k) for k in fp.DIRS})
    saved = {}
    monkeypatch.setattr(fp, "write_partitioned",
                        lambda df, d, f: saved.setdefault(os.path.basename(d), df) is not None and f)
    return calls, refused, saved


def test_all_feeds_ok_exits_0_and_skips_paid_endpoints(api):
    calls, refused, saved = api
    assert fp.main([]) == 0
    assert not {"stock/price-target", "stock/upgrade-downgrade"} & set(calls)
    assert set(saved) == {"profile", "quotes", "metrics", "recommendations", "news"}


def test_a_refused_feed_fails_the_run_but_the_rest_is_saved(api):
    calls, refused, saved = api
    refused.add("stock/recommendation")
    assert fp.main([]) == 1
    assert "recommendations" not in saved
    assert set(saved) == {"profile", "quotes", "metrics", "news"}


def test_missing_key_exits_1(api, monkeypatch):
    monkeypatch.setattr(fp, "FINNHUB_API_KEY", None)
    assert fp.main([]) == 1


def test_news_backfill_with_nothing_exits_1(api):
    calls, refused, saved = api
    refused.add("company-news")
    assert fp.main(["--news-days", "5"]) == 1


def test_removed_tables_are_not_in_the_catalog():
    import query as q
    import run_all
    for t in ("finnhub_price_targets", "finnhub_upgrades"):
        assert t not in q.CATALOG
        assert all(t not in (s.tables or []) for s in run_all.PIPELINES)
