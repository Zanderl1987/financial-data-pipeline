#!/usr/bin/env python3
"""
CFPB Consumer Complaint Database Pipeline.

No API key required. CFPB publishes the entire complaint database as a single
always-current bulk CSV (regenerated daily), which is the intended way to get
full history -- not the paginated search API (which caps deep pagination and
would need ~17M rows / 100-per-page = far too many requests for a full pull).

Source: https://files.consumerfinance.gov/ccdb/complaints.csv.zip (~1.4 GB
compressed as of 2026-08, ~17.3M complaints back to 2011-12-01).

Rebuilt 2026-08-24: an earlier `cfpb_complaints` table existed on this
project's published HuggingFace dataset (6.7M rows) with no corresponding
pipeline file or git history anywhere in this repo -- the source code that
produced it was apparently never committed. This is a from-scratch rebuild,
not a restoration of the original code.

Because the source is one full snapshot file (not incremental), every run
re-downloads and re-writes the whole thing -- there is no meaningful
--backfill vs incremental distinction, matching the fao_pipeline.py bulk-ZIP
fallback pattern. The file is streamed in chunks (pandas chunksize) rather
than loaded whole, since 17M+ rows as one DataFrame risks exhausting memory;
each chunk is written as its own partitioned parquet file so the existing
glob-based catalog/dedup layer handles reassembly.

Raw keeps one snapshot (2026-12-16). Until then every run's full copy was
kept: ~106 copies, 57 GB, and the nightly dedup over them failed from
2026-09-08 on. After a snapshot is fully written, prune_old_snapshots()
deletes the earlier ones, first saving what only they hold:
  - complaints missing from the new snapshot (CFPB removed them), their
    latest version, into cfpb_complaints_removed_{YYYYMMDD}.parquet, so the
    curated table still holds every complaint ever seen;
  - complaint narratives. CFPB stopped publishing them on 2026-08-14 (our
    first snapshot without them is 2026-09-15); they are kept in a frozen
    table, cfpb_complaint_narratives, and left out of the removed file.

Outputs:
  storage/raw/cfpb/complaints/cfpb_complaints_{mode}_{YYYYMMDD}_part{NNNN}.parquet
  storage/raw/cfpb/complaints/cfpb_complaints_removed_{YYYYMMDD}.parquet
  storage/raw/cfpb/narratives/cfpb_complaint_narratives.parquet

CLI:
  python cfpb_complaints_pipeline.py              # full snapshot (only mode that exists)
  python cfpb_complaints_pipeline.py --backfill   # same as above; flag kept for CLI consistency
  python cfpb_complaints_pipeline.py --prune-only # no download: keep the newest snapshot, prune the rest
"""

import argparse
import datetime
import os
import re
import tempfile
import zipfile
from collections import defaultdict

import pandas as pd
import requests
from storage_utils import write_partitioned

BULK_URL = "https://files.consumerfinance.gov/ccdb/complaints.csv.zip"
BASE_DIR = os.path.join("storage", "raw", "cfpb")
COMPLAINTS_DIR = os.path.join(BASE_DIR, "complaints")
NARRATIVES_DIR = os.path.join(BASE_DIR, "narratives")
NARRATIVES_FILE = os.path.join(NARRATIVES_DIR, "cfpb_complaint_narratives.parquet")
NARRATIVE_COL = "consumer_complaint_narrative"
CHUNK_ROWS = 250_000
DOWNLOAD_TIMEOUT = 900

# One run's parts. The removed-complaints files do not match, so pruning never
# deletes them.
_SNAPSHOT_PART = re.compile(r"^cfpb_complaints_(?:incremental|backfill)_(\d{8})_part\d+\.parquet$")


def _snake(col: str) -> str:
    col = col.strip().lower().replace("-", "_").replace(" ", "_")
    return re.sub(r"[^a-z0-9_]", "", col)


def download_bulk_zip() -> "str | None":
    print(f"  Downloading {BULK_URL} ...")
    try:
        r = requests.get(BULK_URL, stream=True, timeout=DOWNLOAD_TIMEOUT)
    except requests.RequestException as e:
        print(f"  Request error: {e}")
        return None
    if r.status_code != 200:
        print(f"  HTTP {r.status_code}")
        return None
    total = int(r.headers.get("content-length", 0))
    print(f"  {total/1e6:.1f} MB to download...")
    fd, path = tempfile.mkstemp(suffix=".zip")
    written = 0
    with os.fdopen(fd, "wb") as f:
        for chunk in r.iter_content(chunk_size=1 << 20):
            f.write(chunk)
            written += len(chunk)
    print(f"  Downloaded {written/1e6:.1f} MB -> {path}")
    return path


def _norm(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def snapshot_groups(directory: "str | None" = None) -> "dict[str, list[str]]":
    """Snapshot part files under directory, by the run date in their name."""
    # Defaults resolve at call time (not def time) so a patched COMPLAINTS_DIR
    # is honoured: a def-time default would prune the real store from a test.
    directory = directory or COMPLAINTS_DIR
    groups: "dict[str, list[str]]" = defaultdict(list)
    for root, _dirs, files in os.walk(directory):
        for name in files:
            m = _SNAPSHOT_PART.match(name)
            if m:
                groups[m.group(1)].append(os.path.join(root, name))
    return dict(groups)


def _sql_list(paths: "list[str]") -> str:
    return "[" + ", ".join("'" + p.replace("\\", "/").replace("'", "''") + "'" for p in paths) + "]"


def _copy_atomic(con, select_sql: str, out_path: str) -> None:
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    partial = out_path + ".partial"
    try:
        con.execute(f"COPY ({select_sql}) TO '{partial.replace(chr(92), '/')}' "
                    f"(FORMAT parquet, COMPRESSION zstd)")
        os.replace(partial, out_path)
    except BaseException:
        if os.path.exists(partial):
            os.remove(partial)
        raise


def prune_old_snapshots(current: "list[str]", today_str: str,
                        complaints_dir: "str | None" = None,
                        narratives_file: "str | None" = None) -> int:
    """Delete every snapshot but `current` (a complete one), after saving the
    complaints and narratives only the older ones hold. Returns the number of
    files deleted. Nothing is deleted unless both saves succeeded."""
    import duckdb

    complaints_dir = complaints_dir or COMPLAINTS_DIR
    narratives_file = narratives_file or NARRATIVES_FILE

    current_set = {_norm(p) for p in current}
    older = {d: [p for p in ps if _norm(p) not in current_set]
             for d, ps in snapshot_groups(complaints_dir).items()}
    older = {d: ps for d, ps in older.items() if ps}
    if not older:
        return 0

    # Caps as in curated._duckdb_connect: uncapped DuckDB froze this PC on 2026-12-15.
    # Spill goes to the system temp folder, as curated's does: the default is
    # .tmp/ in the working directory, i.e. the repo root.
    spill = os.path.join(tempfile.gettempdir(), "fdp_duckdb_spill")
    os.makedirs(spill, exist_ok=True)
    con = duckdb.connect(config={"memory_limit": "8GB", "max_temp_directory_size": "25GB",
                                 "temp_directory": spill, "preserve_insertion_order": False})
    try:
        def scan(paths):
            return f"read_parquet({_sql_list(paths)}, union_by_name=true, hive_partitioning=false)"

        def columns(paths):
            return [r[0] for r in con.execute(f"DESCRIBE SELECT * FROM {scan(paths)}").fetchall()]

        cols = [c for c in columns(current) if c != NARRATIVE_COL]
        con.execute(f"CREATE TEMP TABLE seen AS SELECT DISTINCT CAST(complaint_id AS VARCHAR) AS complaint_id "
                    f"FROM {scan(current)}")
        col_sql = ", ".join(f'"{c}" VARCHAR' for c in cols)
        con.execute(f"CREATE TEMP TABLE removed ({col_sql})")
        con.execute("CREATE TEMP TABLE narr (complaint_id VARCHAR, consumer_complaint_narrative VARCHAR, "
                    "fetched_at VARCHAR)")
        had_archive = os.path.exists(narratives_file)
        if had_archive:
            con.execute(f"INSERT INTO narr SELECT complaint_id, consumer_complaint_narrative, fetched_at "
                        f"FROM read_parquet('{narratives_file.replace(chr(92), '/')}')")
        narr_before = con.execute("SELECT count(*) FROM narr").fetchone()[0]

        # Newest first, so a complaint's first capture is its latest version.
        for day in sorted(older, reverse=True):
            paths = older[day]
            present = set(columns(paths))
            latest = (f"(SELECT * FROM {scan(paths)} QUALIFY row_number() OVER "
                      f"(PARTITION BY complaint_id ORDER BY fetched_at DESC) = 1)")
            pick = ", ".join(f'CAST(l."{c}" AS VARCHAR) AS "{c}"' if c in present
                             else f'NULL::VARCHAR AS "{c}"' for c in cols)
            con.execute(f"CREATE OR REPLACE TEMP TABLE batch AS SELECT {pick} FROM {latest} l "
                        f"ANTI JOIN seen s ON CAST(l.complaint_id AS VARCHAR) = s.complaint_id")
            con.execute("INSERT INTO removed SELECT * FROM batch")
            con.execute("INSERT INTO seen SELECT complaint_id FROM batch")
            if NARRATIVE_COL in present:
                # Only the three columns: the narrative text is most of a snapshot's bytes.
                latest_narr = (f"(SELECT complaint_id, {NARRATIVE_COL}, fetched_at FROM {scan(paths)} "
                               f"QUALIFY row_number() OVER (PARTITION BY complaint_id ORDER BY fetched_at DESC) = 1)")
                con.execute(f"INSERT INTO narr SELECT CAST(l.complaint_id AS VARCHAR), l.{NARRATIVE_COL}, "
                            f"CAST(l.fetched_at AS VARCHAR) FROM {latest_narr} l "
                            f"ANTI JOIN narr n ON CAST(l.complaint_id AS VARCHAR) = n.complaint_id "
                            f"WHERE nullif(trim(l.{NARRATIVE_COL}), '') IS NOT NULL")

        n_removed = con.execute("SELECT count(*) FROM removed").fetchone()[0]
        n_narr = con.execute("SELECT count(*) FROM narr").fetchone()[0]
        if n_removed:
            ts = datetime.datetime.strptime(today_str, "%Y%m%d")
            out = os.path.join(complaints_dir, f"year={ts.year}", f"month={ts.month:02d}",
                               f"cfpb_complaints_removed_{today_str}.parquet")
            if os.path.exists(out):
                # A second prune the same day: keep both days' captures.
                con.execute(f"INSERT INTO removed BY NAME SELECT r.* FROM read_parquet('{out.replace(chr(92), '/')}', hive_partitioning=false) "
                            f"r ANTI JOIN removed x ON r.complaint_id = x.complaint_id")
            _copy_atomic(con, "SELECT * FROM removed", out)
        if n_narr > narr_before:
            # No ORDER BY: on 2026-12-16 the sort of ~GBs of narrative text
            # crashed DuckDB (segfault) during the first, full-history prune.
            _copy_atomic(con, "SELECT * FROM narr", narratives_file)
    finally:
        con.close()

    deleted = 0
    for paths in older.values():
        for p in paths:
            os.remove(p)
            deleted += 1
    print(f"  Pruned {deleted} files from {len(older)} older snapshot(s); "
          f"{n_removed:,} removed complaint(s) kept, {n_narr - narr_before:,} narrative(s) archived "
          f"({n_narr:,} total)")
    return deleted


def main():
    parser = argparse.ArgumentParser(description="CFPB consumer complaints pipeline")
    parser.add_argument("--backfill", action="store_true",
                        help="No-op (source is always the full current snapshot) -- kept for CLI consistency")
    parser.add_argument("--prune-only", action="store_true",
                        help="Skip the download; keep the newest stored snapshot and prune the older ones")
    args = parser.parse_args()

    if args.prune_only:
        groups = snapshot_groups()
        if not groups:
            print("  No snapshots stored.")
            return 1
        newest = max(groups)
        print(f"CFPB Complaints Pipeline  prune-only, keeping snapshot {newest}\n")
        prune_old_snapshots(groups[newest], newest)
        return 0

    now = datetime.datetime.utcnow()
    today_str = now.strftime("%Y%m%d")
    mode = "backfill" if args.backfill else "incremental"

    print(f"CFPB Complaints Pipeline  mode={mode}\n")
    os.makedirs(COMPLAINTS_DIR, exist_ok=True)

    # Failures return 1: run_all.py only marks FAIL on a non-zero exit, and these
    # paths used to `return` (exit 0), so a dead download read as PASS.
    zip_path = download_bulk_zip()
    if zip_path is None:
        print("  Download failed.")
        return 1

    try:
        with zipfile.ZipFile(zip_path) as zf:
            csv_names = [n for n in zf.namelist() if n.endswith(".csv")]
            if not csv_names:
                print("  No CSV found inside the ZIP.")
                return 1
            csv_name = max(csv_names, key=lambda n: zf.getinfo(n).file_size)
            print(f"  Reading {csv_name} in {CHUNK_ROWS:,}-row chunks...")

            total_rows = 0
            part = 0
            written = []
            with zf.open(csv_name) as f:
                for chunk in pd.read_csv(f, chunksize=CHUNK_ROWS, low_memory=False, dtype=str):
                    chunk.columns = [_snake(c) for c in chunk.columns]
                    chunk["fetched_at"] = now.isoformat()
                    path = write_partitioned(
                        chunk, COMPLAINTS_DIR,
                        f"cfpb_complaints_{mode}_{today_str}_part{part:04d}.parquet",
                    )
                    written.append(path)
                    total_rows += len(chunk)
                    part += 1
                    if part % 10 == 0:
                        print(f"    ...{total_rows:,} rows written so far ({part} parts)")

            print(f"  -> {part} parquet parts, {total_rows:,} total rows")
            if total_rows == 0:
                print("  CSV had no rows.")
                return 1
            # Only after the whole snapshot is on disk: a failed run must not
            # leave raw without a complete copy.
            prune_old_snapshots(written, today_str)
    finally:
        try:
            os.remove(zip_path)
        except OSError:
            pass

    print("\n--- CFPB COMPLAINTS PIPELINE COMPLETE ---")
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
