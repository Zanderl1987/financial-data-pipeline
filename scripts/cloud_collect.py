"""
Run the cloud pipelines (GitHub Actions) and upload their raw files to the landing dataset.

Each pipeline in cloud_jobs.CLOUD_PIPELINES runs on its own through run_all.py with curated,
validation and the HF sync turned off (those stay on the PC). Every Parquet file it writes
under storage/raw/ is uploaded to cloud_jobs.LANDING_REPO (the private STORE_REPO for the
Schwab group) at <prefix>/<same path>, in one
commit with a manifest (runs/<stamp>.json) of each pipeline's result. Logs are NOT uploaded:
the dataset is public and a log can echo an API key; they stay in the Actions log, where
GitHub masks secrets.

With --trials-only, a group of TRIAL pipelines runs instead, with its output discarded, to see
whether they work on GitHub's servers. A trial failure never fails the job.

Usage:
    python scripts/cloud_collect.py --shard 1        # the scheduled run: group 1, uploads to raw/
    python scripts/cloud_collect.py --shard 1 --prefix test  # a test run the PC never pulls
    python scripts/cloud_collect.py --shard 1 --no-upload    # run only (local check)
    python scripts/cloud_collect.py --trials-only 1  # trial group 1 of cloud_jobs.TRIAL_SHARDS
Exit: 1 if a cloud pipeline failed or the upload failed, else 0.
"""

import argparse
import datetime
import json
import os
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

import cloud_jobs  # noqa: E402

RAW = REPO / "storage" / "raw"


def missing_env(name: str) -> list[str]:
    """Keys the pipeline needs that aren't set. run_all reports those as SKIP and exits 0."""
    import run_all

    spec = next(p for p in run_all.PIPELINES if p.name == name)
    return [k for k in spec.requires_env if not os.environ.get(k)]


def run_one(name: str) -> str:
    """Run one pipeline through run_all; return PASS or FAIL (exit code)."""
    missing = missing_env(name)
    if missing:
        return f"FAIL (missing secret {', '.join(missing)})"
    cmd = [sys.executable, "run_all.py", "--only", name, "--no-validate", "--no-compact", "--no-hf-sync"]
    print(f"::group::{name}", flush=True)
    code = subprocess.run(cmd, cwd=REPO).returncode
    print("::endgroup::", flush=True)
    return "PASS" if code == 0 else f"FAIL (exit {code})"


def raw_files() -> list[Path]:
    return sorted(RAW.rglob("*.parquet")) if RAW.exists() else []


def clear_raw() -> None:
    """Delete the Parquet this run wrote. main() refuses to start on a non-empty store."""
    for p in raw_files():
        p.unlink()


def upload(files: list[Path], manifest: dict, prefix: str, stamp: str, repo: str) -> None:
    from huggingface_hub import CommitOperationAdd, HfApi

    api = HfApi(token=os.environ["HF_TOKEN"])
    for attempt in range(1, 6):
        ops = [CommitOperationAdd(f"{prefix}/{p.relative_to(RAW).as_posix()}", str(p)) for p in files]
        ops.append(CommitOperationAdd(f"runs/{stamp}.json", json.dumps(manifest, indent=2).encode()))
        try:
            api.create_commit(
                repo_id=repo, repo_type="dataset", operations=ops,
                commit_message=f"cloud collect {stamp}: {len(files)} file(s) to {prefix}/",
            )
            return
        except Exception as exc:  # noqa: BLE001 -- the groups commit in parallel and can collide
            if attempt == 5:
                raise
            print(f"Upload attempt {attempt} failed ({type(exc).__name__}); retrying.")
            time.sleep(20 * attempt)


def write_schwab_token() -> None:
    """Put the Schwab login from the SCHWAB_TOKENS_DB secret where the pipelines look for it."""
    if os.environ.get("SCHWAB_TOKENS_DB"):
        import cloud_universe_prices
        cloud_universe_prices.restore_tokens()


def summary(lines: list[str]) -> None:
    print("\n".join(lines))
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")


def run_trials(names: list[str]) -> list[str]:
    """Run each trial and discard its output; return a Markdown table of what it produced."""
    import pyarrow.parquet as pq

    lines = ["", "### Trials (output discarded)", "",
             "| Pipeline | Result | Seconds | Files (rows) |", "|---|---|---|---|"]
    for name in names:
        start = time.monotonic()
        result = run_one(name)
        # A pipeline can exit 0 with nothing fetched, so report rows, not just the exit code.
        got = [f"{p.name} ({pq.ParquetFile(p).metadata.num_rows})" for p in raw_files()]
        lines.append(f"| {name} | {result} | {time.monotonic() - start:.0f} | {', '.join(got) or 'NONE'} |")
        clear_raw()
    return lines


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("--prefix", default="raw", help="folder in the landing dataset (default raw)")
    ap.add_argument("--no-upload", action="store_true", help="run only; upload nothing")
    ap.add_argument("--trials-only", type=int, metavar="K", help="run only trial group K; upload nothing")
    ap.add_argument("--shard", type=int, metavar="K",
                    help="run group K of cloud_jobs.COLLECT_SHARDS")
    args = ap.parse_args()

    now = datetime.datetime.now(datetime.timezone.utc)
    stamp = now.strftime("%Y-%m-%dT%H%M%SZ") + (f"-group{args.shard}" if args.shard else "")
    if raw_files():
        # On the PC this would upload (and then delete) the whole local store.
        print(f"Refusing to run: {RAW} already holds Parquet. cloud_collect runs only in a fresh checkout.")
        return 2

    if not args.trials_only and not args.shard:
        ap.error("--shard or --trials-only is required")
    if args.trials_only:
        write_schwab_token()
        summary(run_trials(cloud_jobs.trial_shard(args.trials_only)))
        return 0  # a trial failure is information, not a broken job

    repo = cloud_jobs.collect_repo(args.shard)
    write_schwab_token()
    results: dict[str, str] = {}
    for name in cloud_jobs.collect_shard(args.shard, now.date()):
        before = len(raw_files())
        results[name] = run_one(name)
        if results[name] == "PASS" and len(raw_files()) == before and name not in cloud_jobs.MAY_BE_EMPTY:
            results[name] = "FAIL (wrote no files)"  # exit 0 with nothing fetched is not a PASS
    files = raw_files()
    manifest = {"stamp": stamp, "prefix": args.prefix, "pipelines": results,
                "files": [p.relative_to(RAW).as_posix() for p in files]}
    lines = [f"## Cloud collect {stamp}", "", "| Pipeline | Result |", "|---|---|"]
    lines += [f"| {n} | {r} |" for n, r in results.items()]
    lines += ["", f"{len(files)} raw file(s)."]

    upload_ok = True
    if args.no_upload:
        lines.append("Upload skipped (--no-upload).")
    elif files:
        try:
            upload(files, manifest, args.prefix, stamp, repo)
            lines.append(f"Uploaded to {repo}/{args.prefix}/.")
        except Exception as exc:  # noqa: BLE001 -- reported, and fails the job
            upload_ok = False
            lines.append(f"UPLOAD FAILED: {type(exc).__name__}: {exc}")

    summary(lines)
    return 0 if upload_ok and all(r == "PASS" for r in results.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
