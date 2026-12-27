"""
Cloud landing pipeline: copy the raw files the cloud collect uploaded into storage/raw/.

The pipelines in cloud_jobs.CLOUD_PIPELINES run in GitHub Actions and upload their raw
Parquet to the public landing dataset (cloud_jobs.LANDING_REPO) under raw/, keeping the
storage/raw/ layout. This copies every file not yet here; run_all then rebuilds curated for
those pipelines' tables (this spec's `tables`) and syncs HF as usual. Files are never
overwritten, so reruns are safe.

It also fails when the cloud collect has gone quiet: no upload to raw/ for STALE_AFTER means
the cloud job is broken, and those tables would go stale with nothing else saying so.

The Schwab group's files come from the private store instead (cloud_jobs.STORE_REPO, only the
STORE_LANDING folders), which needs HF_TOKEN.

The universe price job (universe-prices.yml, Schwab) lands its files here too, under
raw/prices/. They are not in this spec's `tables`: the nightly run's own `prices` pipeline
rebuilds curated `prices` after this copies them in, so listing it here would only add a
second ~47M-row rebuild to the morning run. This fails when that job has had no complete run
for cloud_jobs.UNIVERSE_STALE_AFTER.

Outputs:
  storage/raw/<path under raw/ in the landing dataset>

Usage:
  python cloud_landing_pipeline.py             # copy new files
  python cloud_landing_pipeline.py --backfill  # same: every run checks every file
  python cloud_landing_pipeline.py --dry-run   # list what would be copied
"""

import argparse
import datetime
import os
import shutil
import sys
from pathlib import Path

from dotenv import load_dotenv

import cloud_jobs

REPO = Path(__file__).resolve().parent
RAW = REPO / "storage" / "raw"
STALE_AFTER = datetime.timedelta(hours=36)


def new_files(repo_files: list[str], raw_dir: Path) -> list[str]:
    """Landing paths under raw/ whose local copy doesn't exist yet."""
    return sorted(
        f for f in repo_files
        if f.startswith("raw/") and f.endswith(".parquet") and not (raw_dir / f[len("raw/"):]).exists()
    )


def store_files(repo_files: list[str], raw_dir: Path) -> list[str]:
    """New files of the Schwab group in the private store, which also holds everything else."""
    return new_files([f for f in repo_files if f.startswith(cloud_jobs.STORE_LANDING)], raw_dir)


def last_raw_upload(commits) -> datetime.datetime | None:
    """Time of the newest cloud-collect commit that uploaded to raw/."""
    times = [c.created_at for c in commits if c.title.startswith("cloud collect") and "to raw/" in c.title]
    return max(times) if times else None


def staleness_problem(last: datetime.datetime | None, now: datetime.datetime,
                      first_run: datetime.datetime = cloud_jobs.FIRST_RUN) -> str | None:
    """Why the landing data is too old, or None if it is fine."""
    if last is None:
        if now < first_run + STALE_AFTER:
            return None  # the first scheduled cloud run hasn't happened yet
        return "the cloud collect has never uploaded to raw/"
    if now - last > STALE_AFTER:
        return f"the last cloud upload to raw/ was {last:%Y-%m-%d %H:%M} UTC, over {STALE_AFTER} ago"
    return None


def universe_staleness_problem(repo_files: list[str], now: datetime.datetime) -> str | None:
    """Why the universe price job (universe-prices.yml) looks broken, or None if it is fine."""
    if now < cloud_jobs.UNIVERSE_FIRST_RUN + cloud_jobs.UNIVERSE_STALE_AFTER:
        return None  # the first scheduled cloud run hasn't had its chance yet
    last = cloud_jobs.last_complete_universe_run(repo_files, "raw")
    if last is None:
        return "the universe-prices job has never completed a run"
    if now - last > cloud_jobs.UNIVERSE_STALE_AFTER:
        return (f"the last complete universe-prices run started {last:%Y-%m-%d %H:%M} UTC, "
                f"over {cloud_jobs.UNIVERSE_STALE_AFTER.days} days ago")
    return None


def copy_new(paths: list[str], raw_dir: Path, download) -> int:
    """Download each landing path and copy it into raw_dir. Returns the count copied."""
    for f in paths:
        dest = raw_dir / f[len("raw/"):]
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(".part")
        shutil.copyfile(download(f), tmp)
        tmp.replace(dest)  # a half-copied file never looks like data
        print(f"  + {f[len('raw/'):]}")
    return len(paths)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("--backfill", action="store_true", help="same as a normal run")
    ap.add_argument("--dry-run", action="store_true", help="list files to copy; copy nothing")
    args = ap.parse_args()

    from huggingface_hub import HfApi, hf_hub_download

    api = HfApi()
    repo = cloud_jobs.LANDING_REPO
    files = api.list_repo_files(repo, repo_type="dataset")
    todo = new_files(files, RAW)
    print(f"{repo}: {sum(f.startswith('raw/') for f in files)} file(s) under raw/, {len(todo)} new.")
    if args.dry_run:
        for f in todo:
            print(f"  would copy {f}")
    else:
        copy_new(todo, RAW, lambda f: hf_hub_download(repo, f, repo_type="dataset"))

    load_dotenv(REPO / ".env")
    token = os.environ.get("HF_TOKEN")
    store = cloud_jobs.STORE_REPO
    todo = store_files(api.list_repo_files(store, repo_type="dataset", token=token), RAW)
    print(f"{store}: {len(todo)} new Schwab file(s).")
    if args.dry_run:
        for f in todo:
            print(f"  would copy {f}")
    else:
        copy_new(todo, RAW, lambda f: hf_hub_download(store, f, repo_type="dataset", token=token))

    now = datetime.datetime.now(datetime.timezone.utc)
    failed = False
    problem = staleness_problem(last_raw_upload(
        api.list_repo_commits(store, repo_type="dataset", token=token)), now, cloud_jobs.SCHWAB_FIRST_RUN)
    if problem:
        print(f"FAIL (Schwab): {problem}. Check group 5 of the cloud-collect workflow "
              "(a Schwab login that lapsed is the usual cause: scripts/schwab_reauth.py).")
        failed = True
    problem = staleness_problem(last_raw_upload(api.list_repo_commits(repo, repo_type="dataset")), now)
    if problem:
        print(f"FAIL: {problem}. Check the cloud-collect workflow in GitHub Actions.")
        failed = True
    problem = universe_staleness_problem(files, now)
    if problem:
        print(f"FAIL: {problem}. Check the universe-prices workflow in GitHub Actions "
              "(a Schwab login that lapsed is the usual cause: scripts/schwab_reauth.py).")
        failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
