"""
Finviz screener rows come from the page's embedded JSON (since ~2026-10-17).

screener.ashx now redirects to /screener/stocks, which has no <table>: the grid is
rendered client-side from <script type="application/json" data-ssr-props=...>. The
HTML-table parser found nothing, so movers/screener/financials wrote no rows from
2026-10-17 to 2026-12-11 while run_all showed finviz as PASS. Fixture shapes below were
captured live on 2026-12-11 (one row each, ads/settings trimmed).
"""

import json
import os
import sys
from types import SimpleNamespace

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

import finviz_pipeline as fv  # noqa: E402

OVERVIEW_ROW = {
    "text": {"ticker": "AAPL", "company": "Apple Inc", "sector": "Technology",
             "industry": "Consumer Electronics", "securityType": "Stock", "country": "USA",
             "www": "http://www.apple.com", "type": "stock", "cardIndustry": "Consumer Electronics"},
    "numbers": {"marketCap": 4012345.6, "PE": 39.2, "prevClose": 341.0, "price": 342.0,
                "change": 0.29, "volume": 39767160, "order": 1},
    "logo": {"fileName": "AAPL", "bgColor": "#000000"},
}
FINANCIAL_ROW = {
    "text": {"ticker": "A", "company": "Agilent Technologies Inc", "industry": "Diagnostics & Research",
             "securityType": "Stock", "country": "USA", "earningsDate": "2026-11-23T16:30:00",
             "type": "stock"},
    "numbers": {"marketCap": 49971.9, "grossMargin": 57.63, "operMargin": 24.39, "netMargin": 19.3,
                "roa": 10.74, "roe": 20.03, "roi": 13.42, "curRatio": 1.73, "quickRatio": 1.34,
                "ltdebtEq": 0.39, "debtEq": 0.47, "dividendYield": 0.59, "prevClose": 176.63,
                "price": 177.3, "change": 0.38, "volume": 438965, "order": 0},
}


def _page(rows, total):
    props = {"url": "/screener/stocks", "settings": {"name": ""}, "data": {
        "rows": rows, "totalCount": total, "firstRow": 0, "pageSize": 20}}
    return ('<html><body><script type="application/json" data-ssr-props="ssr-island-0">'
            '{"other": 1}</script><div data-ssr-island="Screener" id="ssr-island-1"></div>'
            f'<script type="application/json" data-ssr-props="ssr-island-1">{json.dumps(props)}'
            "</script></body></html>")


def test_overview_columns_match_history():
    df, total = fv._screener_json(_page([OVERVIEW_ROW], 503), "111")
    assert total == 503
    out = fv._coerce_numerics(fv._normalize_cols(df))
    assert list(out.columns) == ["ticker", "company", "sector", "industry", "country",
                                 "market_cap", "p_e", "price", "change", "volume"]
    row = out.iloc[0]
    assert row["ticker"] == "AAPL" and row["p_e"] == 39.2 and row["volume"] == 39767160
    assert row["market_cap"] == pytest.approx(4012345.6)  # $ millions


def test_financial_columns_match_history():
    df, _ = fv._screener_json(_page([FINANCIAL_ROW], 503), "161")
    out = fv._coerce_numerics(fv._normalize_cols(df))
    assert list(out.columns) == ["ticker", "market_cap", "dividend", "roa", "roe", "roic", "curr_r",
                                 "quick_r", "ltdebt_eq", "debt_eq", "gross_m", "oper_m", "profit_m",
                                 "earnings", "price", "change", "volume"]
    row = out.iloc[0]
    assert (row["roic"], row["profit_m"], row["curr_r"]) == (13.42, 19.3, 1.73)


def test_page_without_data_block_returns_none():
    assert fv._screener_json("<html><table><tr><td>x</td></tr></table></html>", "111") is None


def test_scrape_paginates_and_raises_on_layout_change(monkeypatch):
    pages = {None: _page([OVERVIEW_ROW], 25),
             21: _page([{**OVERVIEW_ROW, "text": {**OVERVIEW_ROW["text"], "ticker": "MSFT"}}], 25)}
    calls = []

    def fake_get(url, params=None):
        calls.append(params)
        return SimpleNamespace(text=pages[(params or {}).get("r")], url=url)

    monkeypatch.setattr(fv, "_get", fake_get)
    monkeypatch.setattr(fv, "PAGE_SIZE", 20)
    monkeypatch.setattr(fv.time, "sleep", lambda s: None)
    df = fv._scrape_screener("u", {"v": "111", "f": "idx_sp500"})
    assert list(df["Ticker"]) == ["AAPL", "MSFT"]
    assert calls[1]["r"] == 21

    monkeypatch.setattr(fv, "_get", lambda url, params=None: SimpleNamespace(text="<html></html>", url=url))
    with pytest.raises(RuntimeError, match="layout changed"):
        fv._scrape_screener("u", {"v": "111"})
