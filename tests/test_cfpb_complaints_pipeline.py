"""cfpb_complaints_pipeline: raw keeps one snapshot, and pruning loses nothing.

Until 2026-12-16 every run's full ~17M-row copy was kept (57 GB). Pruning must
keep complaints CFPB has since removed and the narratives CFPB stopped
publishing on 2026-08-14.
"""

import os
import sys
import zipfile

import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import cfpb_complaints_pipeline as cfpb

NARR = cfpb.NARRATIVE_COL


@pytest.fixture(autouse=True)
def _never_touch_the_real_store(tmp_path, monkeypatch):
    # The pipeline's paths are relative to the repo root; pruning deletes
    # files. Run every test from a temp dir so no path can reach real data.
    monkeypatch.chdir(tmp_path)
    real = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "storage", "raw", "cfpb")
    real_remove = os.remove

    def guarded_remove(path, *a, **k):
        assert not cfpb._norm(str(path)).startswith(cfpb._norm(real)), path
        return real_remove(path, *a, **k)

    monkeypatch.setattr(cfpb.os, "remove", guarded_remove)


def _snapshot(directory, day, rows, mode="incremental", parts=1):
    """Write rows as one run's part files; returns their paths."""
    df = pd.DataFrame(rows).astype(str).replace("None", None)
    df["fetched_at"] = f"{day[:4]}-{day[4:6]}-{day[6:]}T07:00:00"
    part_dir = os.path.join(directory, f"year={day[:4]}", f"month={day[4:6]}")
    os.makedirs(part_dir, exist_ok=True)
    paths = []
    for i, chunk in enumerate(df.iloc[j::parts] for j in range(parts)):
        path = os.path.join(part_dir, f"cfpb_complaints_{mode}_{day}_part{i:04d}.parquet")
        chunk.to_parquet(path, index=False)
        paths.append(path)
    return paths


def _removed_files(directory):
    return sorted(os.path.join(r, f) for r, _d, fs in os.walk(directory)
                  for f in fs if f.startswith("cfpb_complaints_removed_"))


@pytest.fixture
def store(tmp_path):
    complaints = tmp_path / "complaints"
    narratives = tmp_path / "narratives" / "cfpb_complaint_narratives.parquet"
    # Two old snapshots with narratives, as before 2026-09-15.
    day1 = _snapshot(complaints, "20260901", [
        {"complaint_id": "1", "company_response": "A", NARR: "one, old text"},
        {"complaint_id": "3", "company_response": "A", NARR: None},
        {"complaint_id": "4", "company_response": "A", NARR: "four"},
    ])
    day2 = _snapshot(complaints, "20260910", [
        {"complaint_id": "1", "company_response": "B", NARR: "one, new text"},
        {"complaint_id": "2", "company_response": "B", NARR: "  "},
        {"complaint_id": "3", "company_response": "B", NARR: "three"},
    ], parts=2)
    # The current snapshot: no narrative column, 3 and 4 removed by CFPB.
    day3 = _snapshot(complaints, "20261216", [
        {"complaint_id": "1", "company_response": "C"},
        {"complaint_id": "2", "company_response": "C"},
    ], parts=2)
    return complaints, narratives, day1, day2, day3


def test_prune_keeps_removed_complaints_and_narratives(store):
    complaints, narratives, day1, day2, day3 = store
    deleted = cfpb.prune_old_snapshots(day3, "20261216", str(complaints), str(narratives))

    assert deleted == len(day1) + len(day2)
    assert not any(os.path.exists(p) for p in day1 + day2)
    assert all(os.path.exists(p) for p in day3)

    [removed_file] = _removed_files(complaints)
    removed = pd.read_parquet(removed_file).set_index("complaint_id")
    # Each removed complaint's latest version; the current snapshot's columns.
    assert sorted(removed.index) == ["3", "4"]
    assert removed.loc["3", "company_response"] == "B"
    assert removed.loc["4", "company_response"] == "A"
    assert NARR not in removed.columns
    assert set(removed.reset_index().columns) == {"complaint_id", "company_response", "fetched_at"}

    narr = pd.read_parquet(narratives).set_index("complaint_id")[NARR].to_dict()
    # Latest non-blank narrative per complaint, including complaints still listed.
    assert narr == {"1": "one, new text", "3": "three", "4": "four"}


def test_curated_view_of_pruned_raw_holds_every_complaint(store):
    complaints, narratives, _d1, _d2, day3 = store
    cfpb.prune_old_snapshots(day3, "20261216", str(complaints), str(narratives))
    raw = pd.concat(pd.read_parquet(p) for p in day3 + _removed_files(complaints))
    latest = raw.sort_values("fetched_at").drop_duplicates("complaint_id", keep="last")
    assert dict(zip(latest.complaint_id, latest.company_response)) == {
        "1": "C", "2": "C", "3": "B", "4": "A"}


def test_next_prune_adds_a_removed_file_and_keeps_the_archive(store):
    complaints, narratives, _d1, _d2, day3 = store
    cfpb.prune_old_snapshots(day3, "20261216", str(complaints), str(narratives))
    first_removed = _removed_files(complaints)
    archive_mtime = os.stat(narratives).st_mtime_ns

    day4 = _snapshot(complaints, "20261217", [{"complaint_id": "1", "company_response": "D"}])
    assert cfpb.prune_old_snapshots(day4, "20261217", str(complaints), str(narratives)) == len(day3)

    removed = _removed_files(complaints)
    assert first_removed[0] in removed and len(removed) == 2
    newest = pd.read_parquet([p for p in removed if p not in first_removed][0])
    assert newest.complaint_id.tolist() == ["2"]
    assert os.stat(narratives).st_mtime_ns == archive_mtime


def test_same_day_prune_merges_into_the_days_removed_file(store):
    complaints, narratives, _d1, _d2, day3 = store
    cfpb.prune_old_snapshots(day3, "20261216", str(complaints), str(narratives))
    rerun = _snapshot(complaints, "20261216", [{"complaint_id": "1", "company_response": "C"}],
                      mode="backfill")
    cfpb.prune_old_snapshots(rerun, "20261216", str(complaints), str(narratives))
    [removed_file] = _removed_files(complaints)
    assert sorted(pd.read_parquet(removed_file).complaint_id) == ["2", "3", "4"]


def test_null_id_in_current_snapshot_does_not_hide_removed_complaints(tmp_path):
    # With NOT IN, one NULL in the subquery makes every row's test NULL and
    # nothing would be saved before the delete.
    complaints = tmp_path / "complaints"
    _snapshot(complaints, "20261215", [{"complaint_id": "7", "company_response": "A"}])
    current = _snapshot(complaints, "20261216", [{"complaint_id": None, "company_response": "A"}])
    cfpb.prune_old_snapshots(current, "20261216", str(complaints), str(tmp_path / "n.parquet"))
    [removed_file] = _removed_files(complaints)
    assert pd.read_parquet(removed_file).complaint_id.tolist() == ["7"]


def test_nothing_deleted_when_a_save_fails(store, monkeypatch):
    complaints, narratives, day1, day2, day3 = store

    def fail(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(cfpb, "_copy_atomic", fail)
    with pytest.raises(OSError):
        cfpb.prune_old_snapshots(day3, "20261216", str(complaints), str(narratives))
    assert all(os.path.exists(p) for p in day1 + day2 + day3)


def _fake_zip(tmp_path, csv_text):
    path = tmp_path / "complaints.csv.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("complaints.csv", csv_text)
    return str(path)


CSV = "Date received,Product,Company,Complaint ID\n2026-12-15,Mortgage,Acme,10\n2026-12-15,Mortgage,Acme,11\n"


def test_main_prunes_only_after_the_whole_snapshot_is_written(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    old = _snapshot(cfpb.COMPLAINTS_DIR, "20261101", [{"complaint_id": "10", "company_response": "A"}])
    monkeypatch.setattr(cfpb, "download_bulk_zip", lambda: _fake_zip(tmp_path, CSV))
    monkeypatch.setattr(sys, "argv", ["cfpb_complaints_pipeline.py"])
    assert cfpb.main() == 0
    assert not os.path.exists(old[0])
    groups = cfpb.snapshot_groups()
    assert len(groups) == 1
    assert sum(len(pd.read_parquet(p)) for p in next(iter(groups.values()))) == 2


def test_main_keeps_old_snapshots_when_the_read_fails(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    old = _snapshot(cfpb.COMPLAINTS_DIR, "20261101", [{"complaint_id": "10", "company_response": "A"}])
    monkeypatch.setattr(cfpb, "download_bulk_zip", lambda: _fake_zip(tmp_path, CSV))
    monkeypatch.setattr(sys, "argv", ["cfpb_complaints_pipeline.py"])
    real_read_csv = pd.read_csv

    def one_chunk_then_fail(*a, **k):
        reader = real_read_csv(*a, **{**k, "chunksize": 1})
        yield next(reader)
        raise ConnectionResetError("download cut off")

    monkeypatch.setattr(cfpb.pd, "read_csv", one_chunk_then_fail)
    with pytest.raises(ConnectionResetError):
        cfpb.main()
    assert os.path.exists(old[0])


def test_prune_only_keeps_the_newest_snapshot(store, monkeypatch, tmp_path):
    complaints, narratives, day1, day2, day3 = store
    monkeypatch.setattr(cfpb, "COMPLAINTS_DIR", str(complaints))
    monkeypatch.setattr(cfpb, "NARRATIVES_FILE", str(narratives))
    monkeypatch.setattr(sys, "argv", ["cfpb_complaints_pipeline.py", "--prune-only"])
    assert cfpb.main() == 0
    assert all(os.path.exists(p) for p in day3)
    assert not any(os.path.exists(p) for p in day1 + day2)
