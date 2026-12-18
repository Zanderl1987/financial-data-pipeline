"""
fund_holdings_pipeline.fetch_mutual_fund_holdings: resolve the ticker to its
SEC class ID before calling EdgarTools' Fund().

Found 2026-12-18: EdgarTools 5.35 reads any identifier starting with "C" as a
class ID, so CWGIX never resolved and every nightly logged
"[MF:CWGIX] FAILED: 'Fund' object has no attribute '_series'"; CWGIX never
stored a row. The fake Fund below reproduces that behaviour. No network.
"""

import os
import re
import sys
import types

import pandas as pd
import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

import fund_holdings_pipeline as fh  # noqa: E402

MF_TICKERS = pd.DataFrame({
    "cik": [894005, 44201],
    "seriesId": ["S000009001", "S000009228"],
    "classId": ["C000024477", "C000025064"],
    "ticker": ["CWGIX", "AGTHX"],
})
FUNDS = {"C000024477": "Capital World Growth & Income Fund",
         "C000025064": "Growth Fund of America"}


class _Report:
    def __init__(self, name):
        self.name, self.cik, self.reporting_period = name, 894005, "2026-08-31"

    def securities_data(self):
        return pd.DataFrame({"name": ["Microsoft Corp"], "ticker": ["MSFT"],
                             "cusip": ["594918104"], "isin": ["US5949181045"],
                             "value_usd": [1.0], "pct_value": [0.5], "balance": [10]})


class _Fund:
    """EdgarTools 5.35: a class ID or a non-"C" ticker resolves; a ticker that
    starts with "C" does not, and the half-built object fails on first use."""
    calls = []

    def __init__(self, identifier):
        _Fund.calls.append(identifier)
        if re.fullmatch(r"C\d+", identifier):
            self._name = FUNDS[identifier]
        elif identifier.startswith("C"):
            self._name = None
        else:
            cid = MF_TICKERS.loc[MF_TICKERS.ticker == identifier, "classId"].iloc[0]
            self._name = FUNDS[cid]

    def get_latest_report(self):
        if self._name is None:
            raise AttributeError("'Fund' object has no attribute '_series'")
        return _Report(self._name)


@pytest.fixture
def fake_edgar(monkeypatch):
    edgar = types.ModuleType("edgar")
    edgar.Fund = _Fund
    edgar.set_identity = lambda _ua: None
    tickers = types.ModuleType("edgar.reference.tickers")
    tickers.get_mutual_fund_tickers = lambda: MF_TICKERS
    reference = types.ModuleType("edgar.reference")
    reference.tickers = tickers
    edgar.reference = reference
    monkeypatch.setitem(sys.modules, "edgar", edgar)
    monkeypatch.setitem(sys.modules, "edgar.reference", reference)
    monkeypatch.setitem(sys.modules, "edgar.reference.tickers", tickers)
    _Fund.calls = []
    return _Fund


@pytest.mark.parametrize("ticker,name", [("CWGIX", "Capital World Growth & Income Fund"),
                                         ("AGTHX", "Growth Fund of America")])
def test_ticker_resolves_through_its_class_id(fake_edgar, ticker, name):
    out = fh.fetch_mutual_fund_holdings(ticker)
    assert fake_edgar.calls == [MF_TICKERS.loc[MF_TICKERS.ticker == ticker, "classId"].iloc[0]]
    assert out["fund_name"].unique().tolist() == [name]
    assert out["fund_ticker"].unique().tolist() == [ticker]
    assert out["holding_ticker"].tolist() == ["MSFT"]


def test_ticker_missing_from_sec_list_passes_through(fake_edgar):
    assert fh._edgar_fund_id("ZZZZX") == "ZZZZX"

