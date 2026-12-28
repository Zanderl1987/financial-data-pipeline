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


# --- Lobbying and visa windows, 2026-12-17 -------------------------------------
# Both feeds run months behind, so the 90-day window came back empty for every
# Dow stock. Their stored `year` also read back as the fetch year (Hive's
# year= folder overwrites a bare `year` column), and curated's keys were wrong:
# visa kept one case per symbol per fetch (15,120 raw rows -> 245 curated).

def _windows(monkeypatch, argv):
    import datetime
    seen = {}
    fake = fx.get_with_backoff

    def _get(endpoint, params=None):
        seen[endpoint] = (datetime.date.fromisoformat(params["from"]),
                          datetime.date.fromisoformat(params["to"]))
        return fake(endpoint, params)

    monkeypatch.setattr(fx, "get_with_backoff", _get)
    assert fx.main(argv) == 0
    return {e: (to - frm).days for e, (frm, to) in seen.items()}


def test_lobbying_and_visa_look_back_a_year(expansion, monkeypatch):
    days = _windows(monkeypatch, [])
    assert days["stock/lobbying"] == days["stock/visa-application"] == 365
    for e in ["stock/insider-sentiment", "stock/filings", "stock/usa-spending",
              "stock/uspto-patent"]:
        assert days[e] == 90, e


def test_backfill_window_is_three_years_for_every_feed(expansion, monkeypatch):
    days = _windows(monkeypatch, ["--backfill"])
    assert set(days.values()) == {365 * 3}


def test_lobbying_and_visa_store_obs_year_not_year(expansion):
    calls, empty, saved = expansion
    assert fx.main([]) == 0
    for key in ["lobbying", "visa_applications"]:
        cols = set(saved[key].columns)
        assert "year" not in cols, key
    assert saved["lobbying"]["obs_year"].tolist() == [2025, 2025]


def test_curated_keeps_every_visa_case_and_lobbying_filing():
    import pandas as pd
    import curated

    visa = pd.DataFrame({
        "symbol": ["MSFT"] * 3 + ["MSFT"],
        "caseNumber": ["I-1", "I-2", "I-3", "I-1"],
        "caseStatus": ["Pending", "Certified", "Certified", "Certified"],
        "fetched_at": ["2026-12-16T00:00:00"] * 3 + ["2026-12-17T00:00:00"],
    })
    out = curated.dedup("finnhub_visa_applications", visa).sort_values("caseNumber")
    assert out["caseNumber"].tolist() == ["I-1", "I-2", "I-3"]
    assert out["caseStatus"].tolist()[0] == "Certified"  # newest fetch wins

    lob = pd.DataFrame({
        "symbol": ["BA", "BA", "BA"],
        "document_url": ["u1", "u2", "u1"],
        "client_name": ["BOEING", "BOEING", "BOEING"],
        "income": [1.0, 2.0, 3.0],
        "fetched_at": ["2026-12-16T00:00:00", "2026-12-16T00:00:00", "2026-12-17T00:00:00"],
    })
    assert curated._dedup_subset("finnhub_lobbying", lob) == ["symbol", "document_url"]
    assert len(curated.dedup("finnhub_lobbying", lob)) == 2


# --- Visa 500-row cap, 2026-12-18 ----------------------------------------------
# /stock/visa-application returns only the latest 500 rows by beginDate in the
# window, so GOOGL/AAPL/JPM/MSFT lost the earlier months of a 365-day pull.

def _capped_visa_api(monkeypatch, cases, fail=lambda frm, to: False):
    """Fake endpoint: rows with beginDate in [from, to], newest 500 only."""
    import datetime
    calls = []

    def _get(endpoint, params=None):
        assert endpoint == "stock/visa-application"
        frm = datetime.date.fromisoformat(params["from"])
        to = datetime.date.fromisoformat(params["to"])
        calls.append((frm, to))
        if fail(frm, to):
            return None
        hits = [c for c in cases if frm <= datetime.date.fromisoformat(c["beginDate"]) <= to]
        hits.sort(key=lambda c: c["beginDate"], reverse=True)
        return {"data": hits[:500]}  # the real cap, not fx.VISA_ROW_CAP

    monkeypatch.setattr(fx, "get_with_backoff", _get)
    return calls


def _cases(per_day, days, start="2026-01-01"):
    import datetime
    d0 = datetime.date.fromisoformat(start)
    return [{"symbol": "MSFT", "caseNumber": f"I-{i}-{k}",
             "beginDate": (d0 + datetime.timedelta(days=i)).isoformat()}
            for i in range(days) for k in range(per_day)]


def test_visa_window_over_the_cap_is_split_until_complete(monkeypatch):
    cases = _cases(per_day=4, days=365)  # 1,460 cases, ~3x the cap
    calls = _capped_visa_api(monkeypatch, cases)
    df = fx.fetch_visa_applications("MSFT", "2026-01-01", "2026-12-31")
    assert sorted(df["caseNumber"]) == sorted(c["caseNumber"] for c in cases)
    assert len(calls) < 20


def test_visa_window_under_the_cap_is_one_call(monkeypatch):
    calls = _capped_visa_api(monkeypatch, _cases(per_day=1, days=300))
    df = fx.fetch_visa_applications("MSFT", "2026-01-01", "2026-12-31")
    assert len(df) == 300 and len(calls) == 1


def test_visa_single_day_at_the_cap_stops_and_warns(monkeypatch, capsys):
    calls = _capped_visa_api(monkeypatch, _cases(per_day=600, days=1, start="2026-03-03"))
    df = fx.fetch_visa_applications("MSFT", "2026-03-01", "2026-03-05")
    assert len(df) == 500
    assert len(calls) < 10
    assert "at the cap" in capsys.readouterr().out


def test_visa_failed_piece_is_reported_and_the_rest_kept(monkeypatch, capsys):
    import datetime
    cases = _cases(per_day=4, days=365)
    first, last = datetime.date(2026, 1, 1), datetime.date(2026, 12, 31)
    # the whole window answers (at the cap); its first half fails
    _capped_visa_api(monkeypatch, cases, fail=lambda frm, to: frm == first and to < last)
    df = fx.fetch_visa_applications("MSFT", "2026-01-01", "2026-12-31")
    assert sorted(df["caseNumber"]) == sorted(
        c["caseNumber"] for c in cases if c["beginDate"] > "2026-07-02")
    assert "request failed" in capsys.readouterr().out
