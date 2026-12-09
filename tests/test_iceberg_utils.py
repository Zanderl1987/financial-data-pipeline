"""iceberg_utils.expire_old_snapshots: short retention, and history files stay on disk.

Why short: pyiceberg 0.11.1 deep-copies the whole table metadata (every snapshot) dozens of
times per staged overwrite. fund_holdings gains ~400 snapshots a night, and at 7,537
snapshots one fund's overwrite took 26 s (0.37 s with 50), so nport_series_holdings and
schwab_holdings timed out every night from 2026-11-21 (found 2026-12-09).
"""

import datetime
import re
from pathlib import Path

import pyarrow as pa
import pytest

import iceberg_utils

ROOT = Path(__file__).resolve().parents[1]


def _table(tmp_path):
    from pyiceberg.catalog.sql import SqlCatalog
    from pyiceberg.expressions import EqualTo

    cat = SqlCatalog("t", uri=f"sqlite:///{(tmp_path / 'cat.db').as_posix()}",
                     warehouse=f"file://{tmp_path.as_posix()}")  # two slashes, as the pipelines use
    cat.create_namespace("ns")
    data = pa.table({"fund_ticker": ["A", "B"], "v": [1, 2]})
    table = cat.create_table("ns.t", schema=data.schema)
    table.append(data)
    for v in (3, 4):
        table.overwrite(pa.table({"fund_ticker": ["A"], "v": [v]}), overwrite_filter=EqualTo("fund_ticker", "A"))
    return table


def _data_files(tmp_path):
    return sorted(p.name for p in tmp_path.rglob("*.parquet"))


def test_default_retention_is_short():
    assert iceberg_utils.RETAIN_DAYS <= 2


def test_expiry_keeps_current_snapshot_and_every_data_file(tmp_path, monkeypatch):
    table = _table(tmp_path)
    files_before = _data_files(tmp_path)
    assert len(table.metadata.snapshots) > 1

    # Pretend the run happens RETAIN_DAYS + 1 days later, so every snapshot is old.
    later = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=iceberg_utils.RETAIN_DAYS + 1)

    class _Later(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return later

    monkeypatch.setattr(iceberg_utils.datetime, "datetime", _Later)
    expired = iceberg_utils.expire_old_snapshots(table)

    table.refresh()
    assert expired > 0
    assert len(table.metadata.snapshots) == 1
    assert sorted(table.scan().to_arrow()["v"].to_pylist()) == [2, 4]
    # Retired files are the history that query.py/curated read: expiry must not delete them.
    assert _data_files(tmp_path) == files_before


def test_recent_snapshots_are_kept(tmp_path):
    table = _table(tmp_path)
    n = len(table.metadata.snapshots)
    assert iceberg_utils.expire_old_snapshots(table) == 0
    table.refresh()
    assert len(table.metadata.snapshots) == n


@pytest.mark.parametrize("path", sorted(ROOT.glob("*_pipeline.py")), ids=lambda p: p.name)
def test_pipelines_use_the_shared_retention(path):
    src = path.read_text(encoding="utf-8")
    assert not re.search(r"expire_old_snapshots\([^)]*retain_days", src), (
        f"{path.name} passes its own retain_days; use iceberg_utils.RETAIN_DAYS")
