"""
Run the cloud pipelines (GitHub Actions) and upload their raw files to the landing dataset.

Each pipeline in cloud_jobs.CLOUD_PIPELINES runs on its own through run_all.py with curated,
validation and the HF sync turned off (those stay on the PC). Every Parquet file it writes
under storage/raw/ is uploaded to cloud_jobs.LANDING_REPO at <prefix>/<same path>, in one
commit with a manifest (runs/<stamp>.json) of each pipeline's result. Logs are NOT uploaded:
the dataset is public and a log can echo an API key; they stay in the Actions log, where
GitHub masks secrets.

Then each TRIAL pipeline runs with its output discarded, to see whether the source blocks
GitHub's servers. A trial failure never fails the job.

Usage:
    python scripts/cloud_collect.py                  # the scheduled run: uploads to raw/
    python scripts/cloud_collect.py --prefix test    # a test run the PC never pulls
    python scripts/cloud_collect.py --no-upload      # run only (local check)
Exit: 1 if a cloud pipeline failed or the upload failed, else 0.
"""

import argparse
import datetime
import json
import os
import subprocess
import sys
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


def upload(files: list[Path], manifest: dict, prefix: str, stamp: str) -> None:
    from huggingface_hub import CommitOperationAdd, HfApi

    api = HfApi(token=os.environ["HF_TOKEN"])
    ops = [CommitOperationAdd(f"{prefix}/{p.relative_to(RAW).as_posix()}", str(p)) for p in files]
    ops.append(CommitOperationAdd(f"runs/{stamp}.json", json.dumps(manifest, indent=2).encode()))
    api.create_commit(
        repo_id=cloud_jobs.LANDING_REPO, repo_type="dataset", operations=ops,
        commit_message=f"cloud collect {stamp}: {len(files)} file(s) to {prefix}/",
    )


def summary(lines: list[str]) -> None:
    print("\n".join(lines))
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("--prefix", default="raw", help="folder in the landing dataset (default raw)")
    ap.add_argument("--no-upload", action="store_true", help="run only; upload nothing")
    ap.add_argument("--skip-trials", action="store_true")
    args = ap.parse_args()

    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H%M%SZ")
    if raw_files():
        # On the PC this would upload (and then delete) the whole local store.
        print(f"Refusing to run: {RAW} already holds Parquet. cloud_collect runs only in a fresh checkout.")
        return 2

    results = {name: run_one(name) for name in cloud_jobs.CLOUD_PIPELINES}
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
            upload(files, manifest, args.prefix, stamp)
            lines.append(f"Uploaded to {cloud_jobs.LANDING_REPO}/{args.prefix}/.")
        except Exception as exc:  # noqa: BLE001 -- reported, and fails the job
            upload_ok = False
            lines.append(f"UPLOAD FAILED: {type(exc).__name__}: {exc}")

    if not args.skip_trials and cloud_jobs.TRIAL_PIPELINES:
        clear_raw()
        lines += ["", "### Trials (output discarded)", "", "| Pipeline | Result | Files |", "|---|---|---|"]
        for name in cloud_jobs.TRIAL_PIPELINES:
            result = run_one(name)
            lines.append(f"| {name} | {result} | {len(raw_files())} |")
            clear_raw()

    summary(lines)
    return 0 if upload_ok and all(r == "PASS" for r in results.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
