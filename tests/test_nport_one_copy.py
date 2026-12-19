"""N-PORT holdings: one stored copy per filing.

Until 2026-12-19 four pipelines wrote the same quarterly N-PORT filing again
every night under that night's snapshot_date. Every overwrite leaves its old
data file on disk (fund_holdings' history), so curated held one full copy per
night: 12.6M of 34.7M rows were 221 fund-quarters stored 5,820 times.

Now rows are dated by reporting period, a filing that is already the live one
is not rewritten, and curated dates the old copies the same way.
"""
from datetime import date

import pandas as pd
import pyarrow as pa
import pytest

import iceberg_utils

Q2, Q3 = date(2026, 6, 30), date(2026, 9, 30)


def _nport(ticker="VOO", period=Q3, values=(10.0, 20.0, 30.0), snap=date(2026, 12, 18)):
    return pd.DataFrame({
        "snapshot_date": [snap] * len(values),
        "fund_ticker": ticker,
        "holding_name": [f"h{i}" for i in range(len(values))],
        "market_value_usd": list(values),
        "shares_held": [1.0] * len(values),
        "reporting_period_end": [period] * len(values),
        "source": f"edgar_nport:{ticker}",
    })


def _issuer(ticker="AGG", snap=date(2026, 12, 18)):
    return pd.DataFrame({
        "snapshot_date": [snap] * 2, "fund_ticker": ticker, "holding_name": ["a", "b"],
        "market_value_usd": [1.0, 2.0], "shares_held": [1.0, 1.0],
        "reporting_period_end": [None, None], "source": f"blackrock:{ticker}",
    })


class _FakeTable:
    def __init__(self, live=None, fail=False):
        self.live, self.fail = live, fail

    def scan(self, row_filter=None, selected_fields=()):
        if self.fail:
            raise OSError("catalog locked")
        live = self.live

        class _S:
            def to_pandas(self_inner):
                return live[list(selected_fields)]
        return _S()


class TestPrepareNportRows:
    def test_dates_nport_rows_by_period_and_leaves_others(self):
        df = pd.concat([_nport(), _issuer()], ignore_index=True)
        out, skipped = iceberg_utils.prepare_nport_rows(_FakeTable(df.iloc[0:0]), df)
        assert skipped == 0
        assert set(out[out.fund_ticker == "VOO"].snapshot_date) == {Q3}
        assert set(out[out.fund_ticker == "AGG"].snapshot_date) == {date(2026, 12, 18)}

    def test_filing_already_stored_is_skipped(self):
        # Live rows written the old way (fetch-day snapshot_date) still match.
        live = pd.concat([_nport(snap=date(2026, 12, 17)), _issuer()], ignore_index=True)
        df = pd.concat([_nport(values=(30.0, 10.0, 20.0)), _issuer()], ignore_index=True)
        out, skipped = iceberg_utils.prepare_nport_rows(_FakeTable(live), df)
        assert skipped == 3
        assert set(out.fund_ticker) == {"AGG"}   # issuer feeds are never skipped

    @pytest.mark.parametrize("new", [
        _nport(values=(10.0, 20.0, 31.0)),          # amended value
        _nport(values=(10.0, 20.0, 30.0, 40.0)),    # amended: extra holding
        _nport(period=date(2026, 12, 31)),          # next quarter, same values
    ], ids=["value", "row", "quarter"])
    def test_changed_filing_is_written(self, new):
        out, skipped = iceberg_utils.prepare_nport_rows(_FakeTable(_nport()), new)
        assert skipped == 0 and len(out) == len(new)

    def test_fund_not_yet_stored_is_written(self):
        out, skipped = iceberg_utils.prepare_nport_rows(_FakeTable(_nport("VTI")), _nport("VOO"))
        assert skipped == 0 and len(out) == 3

    def test_unreadable_live_rows_skip_nothing(self):
        # "Could not look" must not turn into "already stored".
        out, skipped = iceberg_utils.prepare_nport_rows(_FakeTable(fail=True), _nport())
        assert skipped == 0 and len(out) == 3
        assert set(out.snapshot_date) == {Q3}


# ── End to end against a real (temporary) Iceberg table ──────────────────────
_FIELDS = [
    ("snapshot_date", pa.date32()), ("fund_ticker", pa.string()), ("fund_name", pa.string()),
    ("fund_cik", pa.int64()), ("holding_ticker", pa.string()), ("holding_name", pa.string()),
    ("cusip", pa.string()), ("isin", pa.string()), ("figi", pa.string()), ("sedol", pa.string()),
    ("weight_pct", pa.float64()), ("market_value_usd", pa.float64()), ("shares_held", pa.float64()),
    ("asset_category", pa.string()), ("sector", pa.string()), ("country", pa.string()),
    ("issuer_name", pa.string()), ("filing_date", pa.date32()), ("reporting_period_end", pa.date32()),
    ("source", pa.string()), ("fetched_at", pa.timestamp("us", tz="UTC")), ("par_value", pa.float64()),
    ("maturity_date", pa.date32()), ("coupon_pct", pa.float64()), ("duration", pa.float64()),
    ("ytm_pct", pa.float64()),
]


@pytest.fixture
def vb(tmp_path, monkeypatch):
    from pyiceberg.catalog import load_catalog

    import vanguard_bond_holdings_pipeline as vb

    monkeypatch.setattr(vb, "ICEBERG_WAREHOUSE", tmp_path)
    monkeypatch.setattr(vb, "CATALOG_DB", tmp_path / "cat.db")
    cat = load_catalog("constituents", type="sql",
                       uri=f"sqlite:///{(tmp_path / 'cat.db').as_posix()}",
                       warehouse=f"file://{tmp_path.as_posix()}")
    cat.create_namespace("constituents")
    vb._table = cat.create_table("constituents.fund_holdings",
                                 schema=pa.schema([pa.field(n, t) for n, t in _FIELDS]))
    vb._files = lambda: sorted(tmp_path.rglob("*.parquet"))
    return vb


def test_second_night_writes_no_new_copy(vb):
    assert vb.write_to_iceberg([_nport(), _issuer()]) == 5
    files = vb._files()
    vb._table.refresh()
    live = vb._table.scan().to_pandas()
    assert set(live[live.fund_ticker == "VOO"].snapshot_date) == {Q3}

    # Same filing next night: only the issuer feed is rewritten.
    assert vb.write_to_iceberg([_nport(snap=date(2026, 12, 19)), _issuer(snap=date(2026, 12, 19))]) == 5
    new_files = [f for f in vb._files() if f not in files]
    assert len(new_files) == 1
    assert set(pd.read_parquet(new_files[0]).fund_ticker) == {"AGG"}


def test_new_quarter_is_written(vb):
    vb.write_to_iceberg([_nport(period=Q2)])
    vb.write_to_iceberg([_nport(period=Q3)])
    vb._table.refresh()
    live = vb._table.scan().to_pandas()
    assert set(live.reporting_period_end) == {Q3} and set(live.snapshot_date) == {Q3}
    assert len(vb._files()) == 2   # the Q2 file stays on disk as history


def test_nport_series_passes_when_every_filing_is_already_stored(vb, monkeypatch):
    import nport_series_holdings_pipeline as ns

    monkeypatch.setattr(ns, "write_to_iceberg", vb.write_to_iceberg)
    monkeypatch.setattr(ns, "fetch", lambda tickers: [_nport()])
    monkeypatch.setattr("sys.argv", ["x"])
    assert ns.main() == 0
    assert ns.main() == 0   # nothing written the second time, still a PASS
    assert len(vb._files()) == 1
    monkeypatch.setattr(ns, "fetch", lambda tickers: [])
    assert ns.main() == 1   # nothing fetched is still a FAIL
