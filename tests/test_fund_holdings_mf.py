"""
fund_holdings_pipeline.fetch_mutual_fund_holdings: each fund's holdings come
from its OWN newest N-PORT filing, matched on SEC series ID.

Found 2026-12-19: EdgarTools' Fund(ticker).get_latest_report() returned the
newest NPORT-P of the whole trust, whichever fund filed it, so 44 of the 53
funds stored another fund's portfolio for part of their history, 38 of them in
the newest stored filing (FXAIX held the Series Total Market Index Fund's;
four Schwab index funds a 2010 target-date fund's). Earlier (2026-12-18)
CWGIX never resolved at all because EdgarTools reads a "C" ticker as a class ID;
the series lookup goes through SEC's ticker list, so it has no such trap.
No network: EDGAR and EdgarTools are faked.
"""

import os
import sys
import types

import pandas as pd
import pytest
import requests

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

import fund_holdings_pipeline as fh  # noqa: E402

MF_TICKERS = pd.DataFrame({
    "cik": [894005, 819118, 819118],
    "seriesId": ["S000009001", "S000006027", "S000006028"],
    "classId": ["C000024477", "C000100045", "C000100046"],
    "ticker": ["CWGIX", "FXAIX", "FSKAX"],
})

# accession -> (series_id, fund name) of the filing behind it
FILINGS = {
    "0001-26-000001": ("S000009001", "Capital World Growth & Income Fund"),
    "0002-26-000010": ("S000006027", "Fidelity 500 Index Fund"),
    "0002-26-000009": ("S000006027", "Fidelity 500 Index Fund (amended)"),
    "0002-26-000005": ("S000006027", "Fidelity 500 Index Fund (older)"),
    "0002-26-000099": ("S000006099", "Fidelity Series Total Market Index Fund"),
}

# series -> its filings, newest first, as EDGAR's browse lists them
SERIES_FEED = {
    "S000009001": [("NPORT-P", "0001-26-000001")],
    "S000006027": [("NPORT-P/A", "0002-26-000009"), ("NPORT-P", "0002-26-000010"),
                   ("NPORT-P", "0002-26-000005")],
    # A feed that lists the wrong series' filing: the check must refuse it.
    "S000006028": [("NPORT-P", "0002-26-000099")],
}


def _atom(series_id):
    entries = "".join(
        f"<entry><content><filing-type>{form}</filing-type>"
        f"<accession-number>{acc}</accession-number></content></entry>"
        for form, acc in SERIES_FEED.get(series_id, []))
    return f"<?xml version='1.0'?><feed>{entries}</feed>"


class _Resp:
    def __init__(self, text, status=200):
        self.text, self.status_code = text, status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code}")


class _Report:
    def __init__(self, series_id, name):
        self.series_id, self.name, self.cik, self.reporting_period = series_id, name, 819118, "2026-08-31"

    def securities_data(self):
        return pd.DataFrame({"name": ["Microsoft Corp"], "ticker": ["MSFT"],
                             "cusip": ["594918104"], "isin": ["US5949181045"],
                             "value_usd": [1.0], "pct_value": [0.5], "balance": [10]})


@pytest.fixture
def fake_edgar(monkeypatch):
    opened = []

    class _Filing:
        def __init__(self, acc):
            opened.append(acc)
            self.acc = acc

        def obj(self):
            return _Report(*FILINGS[self.acc])

    edgar = types.ModuleType("edgar")
    edgar.get_by_accession_number = _Filing
    edgar.set_identity = lambda _ua: None
    tickers = types.ModuleType("edgar.reference.tickers")
    tickers.get_mutual_fund_tickers = lambda: MF_TICKERS
    reference = types.ModuleType("edgar.reference")
    reference.tickers = tickers
    edgar.reference = reference
    monkeypatch.setitem(sys.modules, "edgar", edgar)
    monkeypatch.setitem(sys.modules, "edgar.reference", reference)
    monkeypatch.setitem(sys.modules, "edgar.reference.tickers", tickers)

    def fake_get(url, params=None, headers=None, timeout=None):
        assert url == fh.EDGAR_BROWSE_URL and params["type"] == "NPORT-P"
        assert headers and headers.get("User-Agent")
        return _Resp(_atom(params["CIK"]))

    monkeypatch.setattr(fh.requests, "get", fake_get)
    return opened


def test_newest_original_filing_of_the_funds_own_series(fake_edgar):
    out = fh.fetch_mutual_fund_holdings("FXAIX")
    assert fake_edgar == ["0002-26-000010"]   # not the amendment, not the older one
    assert out["fund_name"].unique().tolist() == ["Fidelity 500 Index Fund"]
    assert out["fund_ticker"].unique().tolist() == ["FXAIX"]
    assert out["holding_ticker"].tolist() == ["MSFT"]


def test_c_ticker_resolves(fake_edgar):
    out = fh.fetch_mutual_fund_holdings("CWGIX")
    assert out["fund_name"].unique().tolist() == ["Capital World Growth & Income Fund"]


def test_a_siblings_filing_is_refused(fake_edgar):
    with pytest.raises(RuntimeError, match="expected S000006028"):
        fh.fetch_mutual_fund_holdings("FSKAX")


def test_ticker_missing_from_sec_list_fails(fake_edgar):
    with pytest.raises(RuntimeError, match="not in SEC's mutual fund ticker list"):
        fh.fetch_mutual_fund_holdings("ZZZZX")


def test_edgar_error_fails_instead_of_returning_nothing(fake_edgar, monkeypatch):
    monkeypatch.setattr(fh.requests, "get", lambda *a, **k: _Resp("", status=429))
    with pytest.raises(requests.HTTPError):
        fh.fetch_mutual_fund_holdings("FXAIX")


def test_series_with_no_original_filing_fails(fake_edgar, monkeypatch):
    monkeypatch.setitem(SERIES_FEED, "S000009001", [("NPORT-P/A", "0001-26-000001")])
    with pytest.raises(RuntimeError, match="No NPORT-P filing listed"):
        fh.fetch_mutual_fund_holdings("CWGIX")
