"""
Universe price catch-up in GitHub Actions (.github/workflows/universe-prices.yml).

Replaced the PC's SchwabUniverseIncrementalPrices task (scripts/universe_prices.ps1) on
2026-12-14. The fetch is the same schwab_universe_backfill.py --incremental run, split into
cloud_jobs.UNIVERSE_SHARDS shards that run one after another, each well inside GitHub's 6-hour
job limit. Each shard uploads its raw Parquet to the landing dataset (cloud_jobs.LANDING_REPO)
at <prefix>/prices/..., where the PC's `cloud_landing` pipeline copies it into storage/raw/;
the PC's nightly run then rebuilds curated `prices` and publishes it, as it does every night.

Subcommands:
    window                     print the fetch window in days (and write it to GITHUB_OUTPUT)
    run --shard K --stamp S    fetch shard K of the run started at S, upload, record the result

Each shard records runs/universe_prices/<prefix>/<stamp>/shard<K>of<N>-<ok|fail>.json. The
window is measured from the newest run whose every shard was ok, so a failed or missed night
is fetched again by the next run (the PC script worked the same way).

The Schwab token comes from the SCHWAB_TOKENS_DB secret (base64 of the PC's tokens.db), which
scripts/schwab_reauth.py updates after each weekly login. Logs are never uploaded: the dataset
is public. They stay in the Actions log, where GitHub masks secrets.

Exit (run): 0 ok, 2 Schwab login needed, 1 any other failure.
"""

import argparse
import base64
import datetime
import json
import math
import os
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

import cloud_jobs  # noqa: E402

RAW = REPO / "storage" / "raw"
TOKENS = REPO / "tokens.db"
SKIP_EMPTY_FROM = "universe_known_empty.json"
# The PC script failed a night past 500 symbols with network errors; split across the shards.
MAX_FAILED = math.ceil(500 / cloud_jobs.UNIVERSE_SHARDS)
TOTALS = re.compile(r"^Total done: (\d+), empty: (\d+), failed: (\d+)")


def write_output(**values) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            for k, v in values.items():
                f.write(f"{k}={v}\n")


def landing_files() -> list[str]:
    from huggingface_hub import HfApi

    return HfApi(token=os.environ.get("HF_TOKEN")).list_repo_files(
        cloud_jobs.LANDING_REPO, repo_type="dataset")


def cmd_window(args) -> int:
    now = datetime.datetime.now(datetime.timezone.utc)
    last_ok = cloud_jobs.last_complete_universe_run(landing_files(), "raw")
    days = cloud_jobs.universe_window_days(last_ok, now)
    since = f"{last_ok:%Y-%m-%d %H:%M} UTC (cloud)" if last_ok else \
        f"{cloud_jobs.UNIVERSE_PC_LAST_OK:%Y-%m-%d} (last PC run)"
    print(f"Last complete run: {since}. Window: {days} days.")
    write_output(days=days, stamp=cloud_jobs.universe_stamp(now))
    return 0


def restore_tokens() -> None:
    """Write tokens.db from the SCHWAB_TOKENS_DB secret. Never prints the value."""
    if TOKENS.exists():
        return
    encoded = os.environ.get("SCHWAB_TOKENS_DB", "")
    if not encoded:
        return  # the backfill's preflight then reports the missing store and exits 2
    TOKENS.write_bytes(base64.b64decode(encoded))


def raw_files() -> list[Path]:
    return sorted(RAW.rglob("*.parquet")) if RAW.exists() else []


def backfill_command(args) -> list[str]:
    n = cloud_jobs.UNIVERSE_SHARDS
    cmd = [sys.executable, "-u", "schwab_universe_backfill.py", "--incremental",
           "--days", str(args.days), "--chunk-size", "250",
           "--skip-empty-from", SKIP_EMPTY_FROM,
           "--shard", f"{args.shard}/{n}",
           # Unique per run and shard: cloud_landing never overwrites a file it already has.
           "--file-tag", f"incr_gh{args.run_id}s{args.shard}"]
    if args.max_symbols:
        cmd += ["--max-symbols", str(args.max_symbols)]
    return cmd


def judge(exit_code: int, output: str) -> tuple[str, str, dict]:
    """(result, reason, totals) for one shard from the backfill's exit code and output."""
    totals = {}
    for line in output.splitlines():
        m = TOTALS.match(line)
        if m:
            totals = dict(zip(("done", "empty", "failed"), map(int, m.groups())))
    if exit_code == 2 and "SCHWAB AUTH REQUIRED" in output:
        return "fail", "Schwab login needed: run scripts/schwab_reauth.py on the PC", totals
    if "Nothing left to do." in output and exit_code == 0:
        return "ok", "nothing to fetch", totals
    if exit_code != 0 or not totals:
        return "fail", f"backfill crashed (exit {exit_code}, no completion line)", totals
    if totals["failed"] > MAX_FAILED:
        return "fail", f"{totals['failed']} symbols failed with network errors", totals
    return "ok", "", totals


def upload(files: list[Path], manifest: dict, prefix: str, path_in_repo: str, title: str) -> None:
    from huggingface_hub import CommitOperationAdd, HfApi

    api = HfApi(token=os.environ["HF_TOKEN"])
    ops = [CommitOperationAdd(f"{prefix}/{p.relative_to(RAW).as_posix()}", str(p)) for p in files]
    ops.append(CommitOperationAdd(path_in_repo, json.dumps(manifest, indent=2).encode()))
    # Not "cloud collect ...": cloud_landing reads those titles to tell whether cloud-collect is alive.
    api.create_commit(repo_id=cloud_jobs.LANDING_REPO, repo_type="dataset",
                      operations=ops, commit_message=title)


def cmd_run(args) -> int:
    n = cloud_jobs.UNIVERSE_SHARDS
    if raw_files():
        print(f"Refusing to run: {RAW} already holds Parquet. This runs only in a fresh checkout.")
        return 2
    restore_tokens()

    cmd = backfill_command(args)
    print("$ " + " ".join(cmd[1:]), flush=True)
    proc = subprocess.Popen(cmd, cwd=REPO, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace")
    lines = []
    for line in proc.stdout:
        print(line, end="", flush=True)
        lines.append(line)
    code = proc.wait()
    result, reason, totals = judge(code, "".join(lines))

    files = raw_files()
    manifest = {"stamp": args.stamp, "shard": f"{args.shard}/{n}", "prefix": args.prefix,
                "run_id": args.run_id, "days": args.days, "result": result, "reason": reason,
                "exit": code, "totals": totals, "max_symbols": args.max_symbols,
                "files": [p.relative_to(RAW).as_posix() for p in files]}
    record = f"{cloud_jobs.UNIVERSE_RUNS_DIR}/{args.prefix}/{args.stamp}/shard{args.shard}of{n}-{result}.json"
    title = f"universe prices {args.stamp} shard {args.shard}/{n} {result}: {len(files)} file(s) to {args.prefix}/"
    # Upload even when the shard failed: every batch file is complete for its symbols, and the
    # failure record keeps the window reaching back for the rest.
    upload_error = None
    try:
        upload(files, manifest, args.prefix, record, title)
    except Exception as exc:  # noqa: BLE001 -- reported, and fails the job
        upload_error = f"{type(exc).__name__}: {exc}"

    lines = [f"## Universe prices, shard {args.shard}/{n}", "",
             f"- Window: {args.days} days; result: **{result}** {reason}".rstrip(),
             f"- Totals: {totals or 'none'}",
             f"- {len(files)} file(s) to {cloud_jobs.LANDING_REPO}/{args.prefix}/" if not upload_error
             else f"- UPLOAD FAILED: {upload_error}"]
    print("\n".join(lines))
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")

    if upload_error or result != "ok":
        return 2 if "login needed" in reason else 1
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("window", help="print the fetch window in days")
    r = sub.add_parser("run", help="fetch one shard and upload it")
    r.add_argument("--shard", type=int, required=True)
    r.add_argument("--days", type=int, required=True)
    r.add_argument("--stamp", required=True, help="the run's start, from `window`")
    r.add_argument("--run-id", default=os.environ.get("GITHUB_RUN_ID", "local"))
    r.add_argument("--prefix", default="raw", help="landing folder: raw (pulled by the PC) or test")
    r.add_argument("--max-symbols", type=int, default=None, help="test runs only")
    args = ap.parse_args()
    if args.cmd == "run" and not 1 <= args.shard <= cloud_jobs.UNIVERSE_SHARDS:
        ap.error(f"--shard must be 1..{cloud_jobs.UNIVERSE_SHARDS}")
    return cmd_window(args) if args.cmd == "window" else cmd_run(args)


if __name__ == "__main__":
    sys.exit(main())
