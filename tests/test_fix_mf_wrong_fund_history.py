"""scripts/fix_mf_wrong_fund_history.py: the one-off repair that moves
mutual-fund N-PORT files stored under the wrong fund (2026-12-19).

It moves files, so: a sibling's file and a stale parse are moved (and labelled
which), a correct file stays, a file the live table reads is never moved, and
the fund's newest filing ends up live. Temporary Iceberg table, faked EDGAR.
"""
import csv
import sys
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import fix_mf_wrong_fund_history as fx  # noqa: E402
import fund_holdings_pipeline as fh  # noqa: E402
from tests.test_nport_one_copy import _FIELDS  # noqa: E402

Q2, Q3 = date(2026, 6, 30), date(2026, 9, 30)
OWN_NAME = "Fidelity 500 Index Fund"


def _frame(period, values, name=OWN_NAME):
    return pd.DataFrame({
        "snapshot_date": period, "fund_ticker": "FXAIX", "fund_name": name,
        "holding_name": [f"h{i}" for i in range(len(values))],
        "market_value_usd": list(values), "shares_held": 1.0,
        "reporting_period_end": period, "source": "edgar_nport:FXAIX",
    })


OWN = {Q3: _frame(Q3, [5.0, 6.0]), Q2: _frame(Q2, [1.0, 2.0, 3.0])}


@pytest.fixture
def world(tmp_path, monkeypatch):
    import pyarrow as pa
    from pyiceberg.catalog import load_catalog

    wh = tmp_path / "iceberg"
    wh.mkdir()
    monkeypatch.setattr(fh, "STORAGE_ROOT", tmp_path)
    monkeypatch.setattr(fh, "ICEBERG_WAREHOUSE", wh)
    monkeypatch.setattr(fh, "CATALOG_DB", wh / "cat.db")
    monkeypatch.setattr(fh, "EDGAR_SLEEP", 0)
    cat = load_catalog("constituents", type="sql", uri=f"sqlite:///{(wh / 'cat.db').as_posix()}",
                       warehouse=f"file://{wh.as_posix()}")
    cat.create_namespace("constituents")
    table = cat.create_table("constituents.fund_holdings",
                             schema=pa.schema([pa.field(n, t) for n, t in _FIELDS]))
    with table.update_spec() as spec:   # one partition per fund, as the real table
        spec.add_identity("fund_ticker")

    monkeypatch.setattr(fh, "_series_id", lambda t: "S000006027")
    monkeypatch.setattr(fh, "series_filings", lambda sid: [("NPORT-P", "q3"), ("NPORT-P/A", "x"),
                                                         ("NPORT-P", "q2")])
    monkeypatch.setattr(fh, "series_report", lambda t, sid, acc: acc)
    monkeypatch.setattr(fh, "mf_holdings_frame", lambda t, acc: OWN[{"q3": Q3, "q2": Q2}[acc]].copy())
    monkeypatch.setattr("sys.argv", ["x", "--tickers", "FXAIX"])

    def files():
        return sorted((wh / "constituents" / "fund_holdings" / "data").rglob("*.parquet"))
    return wh, files


def _write(frame):
    assert fh.write_to_iceberg([frame]) > 0


def test_dry_run_moves_and_writes_nothing(world):
    wh, files = world
    _write(_frame(Q2, [9.0], name="Fidelity Series Total Market Index Fund"))
    before = files()
    assert fx.main() == 0
    assert files() == before


def test_apply(world, monkeypatch):
    wh, files = world
    _write(_frame(Q2, [9.0], name="Fidelity Series Total Market Index Fund"))   # sibling
    _write(_frame(Q2, [1.0, 2.0]))                                              # stale parse
    _write(OWN[Q2])                                                             # correct
    _write(_frame(Q3, [7.0], name="Fidelity Series Total Market Index Fund"))   # sibling, live
    monkeypatch.setattr("sys.argv", ["x", "--tickers", "FXAIX", "--apply"])
    assert fx.main() == 0

    left = [pd.read_parquet(f) for f in files()]
    assert sorted((str(d.reporting_period_end.iloc[0]), len(d)) for d in left) == \
        [("2026-06-30", 3), ("2026-09-30", 2)]
    assert all(set(d.fund_name) == {OWN_NAME} for d in left)

    from pyiceberg.catalog import load_catalog
    cat = load_catalog("constituents", type="sql", uri=f"sqlite:///{(wh / 'cat.db').as_posix()}",
                       warehouse=f"file://{wh.as_posix()}")
    live = cat.load_table("constituents.fund_holdings").scan().to_pandas()
    assert set(live.reporting_period_end) == {Q3} and len(live) == 2   # newest is live

    q = wh.parent / "quarantine" / fx.QUARANTINE_NAME
    rows = list(csv.DictReader(open(q / "manifest.csv", encoding="utf-8")))
    assert sorted(r["reason"] for r in rows) == ["another fund", "another fund", "older parse of this fund"]
    assert len(list(q.rglob("*.parquet"))) == 3   # moved, not deleted


def test_live_file_is_never_moved(world, monkeypatch):
    wh, files = world
    _write(_frame(Q3, [7.0], name="Fidelity Series Total Market Index Fund"))
    monkeypatch.setattr(fh, "write_to_iceberg", lambda frames: 2)   # the write "succeeds" but changes nothing
    monkeypatch.setattr("sys.argv", ["x", "--tickers", "FXAIX", "--apply"])
    fx.main()
    assert len(files()) == 1


def test_failed_write_moves_nothing(world, monkeypatch):
    wh, files = world
    _write(_frame(Q2, [9.0], name="Fidelity Series Total Market Index Fund"))
    _write(OWN[Q3])
    before = files()
    monkeypatch.setattr(fh, "write_to_iceberg", lambda frames: 0)
    monkeypatch.setattr("sys.argv", ["x", "--tickers", "FXAIX", "--apply"])
    assert fx.main() == 1
    assert files() == before


def test_backfilled_older_quarter_does_not_end_up_live(world, monkeypatch):
    wh, files = world
    _write(_frame(Q2, [9.0], name="Fidelity Series Total Market Index Fund"))   # sibling, Q2
    _write(OWN[Q3])                                                             # correct, live
    monkeypatch.setattr("sys.argv", ["x", "--tickers", "FXAIX", "--apply"])
    assert fx.main() == 0

    from pyiceberg.catalog import load_catalog
    cat = load_catalog("constituents", type="sql", uri=f"sqlite:///{(wh / 'cat.db').as_posix()}",
                       warehouse=f"file://{wh.as_posix()}")
    live = cat.load_table("constituents.fund_holdings").scan().to_pandas()
    assert set(live.reporting_period_end) == {Q3}
    on_disk = sorted((str(pd.read_parquet(f).reporting_period_end.iloc[0]), len(pd.read_parquet(f)))
                     for f in files())
    assert ("2026-06-30", 3) in on_disk   # Q2 backfilled from the fund's own filing
