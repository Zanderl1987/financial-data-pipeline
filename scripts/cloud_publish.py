"""
Rebuild curated tables in the cloud (GitHub Actions) and publish them, one table at a time.

Raw files come from the private store (cloud_jobs.STORE_REPO, raw/) and the landing dataset the
cloud collect writes to (cloud_jobs.LANDING_REPO, raw/). A table is rebuilt only when its set of
raw files changed since it was last published: the store keeps a fingerprint per table under
state/published/. Each table is downloaded, compacted by curated.py in its own process, checked
and deleted before the next, so disk and memory follow the biggest table, not the whole store.

Hugging Face limits requests, and the store is ~25,000 small files, so the store also holds each
top folder of raw/ as one tar (bundles/<folder>.tar, made by `bundle` on the PC). A run unpacks
the tar and downloads only the files that are newer than it or were rewritten since.

A table that would lose rows against the published copy is never uploaded; the job fails and
names it. Tables fed by Iceberg (storage/iceberg/) are not handled here yet.

Usage:
    python scripts/cloud_publish.py plan --groups 6             # which tables, split in groups
    python scripts/cloud_publish.py run --tables a,b            # rebuild and compare only
    python scripts/cloud_publish.py run --tables a,b --publish  # and upload
    python scripts/cloud_publish.py bundle                      # on the PC: (re)make the tars
Exit: 1 if any table failed or would have lost rows, else 0.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

import cloud_jobs  # noqa: E402

RAW = REPO / "storage" / "raw"
CURATED = REPO / "storage" / "curated"
WORK = REPO / "storage" / "bundle_cache"
PUBLIC_REPO = "ZanderL1337/financial-data-pipeline"
STATE_DIR = "state/published"
BUNDLE_DIR = "bundles"
# curated.py reads these corrections besides the table's own files.
EXTRA_RAW = {"prices": ["price_backadjust/**/*.parquet"]}

Listing = dict[str, tuple[str, int]]  # path under raw/ -> (dataset it is in, bytes)


def glob_regex(pattern: str) -> re.Pattern:
    """A catalog glob ("dir/**/name_*.parquet") as a regex over paths under raw/."""
    out = ""
    for piece in re.split(r"(\*\*/|\*|\?)", pattern):
        out += {"**/": "(?:.*/)?", "*": "[^/]*", "?": "[^/]"}.get(piece, re.escape(piece))
    return re.compile(out + r"\Z")


def table_globs() -> dict[str, list[str]]:
    """Catalog tables stored under storage/raw/, with their globs relative to it."""
    import query

    root = RAW.as_posix() + "/"
    return {t: [g[len(root):], *EXTRA_RAW.get(t, [])]
            for t, g in query.CATALOG.items() if g.startswith(root)}


def files_for(globs: list[str], listing: Listing) -> list[str]:
    patterns = [glob_regex(g) for g in globs]
    return sorted(f for f in listing if any(p.match(f) for p in patterns))


def fingerprint(files: list[str], listing: Listing) -> str:
    return hashlib.sha256("\n".join(f"{f} {listing[f][1]}" for f in files).encode()).hexdigest()


def split_groups(sizes: dict[str, int], n: int) -> list[list[str]]:
    """Spread tables over n groups, biggest first into the emptiest group."""
    groups: list[list[str]] = [[] for _ in range(n)]
    load = [0] * n
    for t in sorted(sizes, key=lambda t: (-sizes[t], t)):
        i = load.index(min(load))
        groups[i].append(t)
        load[i] += sizes[t] + 5_000_000  # a small table still costs a download and a process
    return groups


def problem_with(new_rows: "int | None", published_rows: "int | None") -> "str | None":
    """Why this table must not be published, or None."""
    if new_rows is None:
        return "rebuild failed"
    if published_rows is not None and new_rows < published_rows:
        return f"would lose rows ({published_rows:,} -> {new_rows:,})"
    return None


def _api():
    from huggingface_hub import HfApi

    return HfApi(token=os.environ["HF_TOKEN"])


def list_raw(api) -> Listing:
    from huggingface_hub.hf_api import RepoFile

    listing: Listing = {}
    # The store last, so its copy wins when both hold a path.
    for repo in (cloud_jobs.LANDING_REPO, cloud_jobs.STORE_REPO):
        for f in api.list_repo_tree(repo, "raw", recursive=True, repo_type="dataset"):
            if isinstance(f, RepoFile) and f.path.endswith(".parquet"):
                listing[f.path[len("raw/"):]] = (repo, f.size)
    return listing


def published_state(api) -> dict[str, str]:
    from huggingface_hub import snapshot_download

    d = Path(snapshot_download(cloud_jobs.STORE_REPO, repo_type="dataset", token=api.token,
                               allow_patterns=[f"{STATE_DIR}/*.json"])) / STATE_DIR
    return {p.stem: json.loads(p.read_text())["fingerprint"] for p in d.glob("*.json")} if d.exists() else {}


def published_rows(table: str) -> "int | None":
    """Rows in the published copy, read from the file's footer; None if it isn't published."""
    import pyarrow.parquet as pq
    from huggingface_hub import HfFileSystem

    try:
        with HfFileSystem(token=os.environ["HF_TOKEN"]).open(
                f"datasets/{PUBLIC_REPO}/{table}/{table}.parquet", "rb") as f:
            return pq.read_metadata(f).num_rows
    except FileNotFoundError:
        return None


def download(repo: str, path: str, local_dir: Path, tries: int = 8) -> None:
    from huggingface_hub import hf_hub_download

    for attempt in range(1, tries + 1):
        try:
            # local_dir puts raw/<f> at storage/raw/<f>, with no second copy in a cache.
            hf_hub_download(repo, path, repo_type="dataset", local_dir=local_dir,
                            token=os.environ["HF_TOKEN"])
            return
        except Exception as exc:  # noqa: BLE001 -- network hiccup or rate limit
            if attempt == tries:
                raise
            # The request limit counts over 5 minutes, so a short wait only spends more of it.
            time.sleep(300 if "429" in str(exc) else 20 * attempt)


def unpack(tar_path: Path, wanted: dict[str, int], raw_dir: Path) -> set[str]:
    """Extract the wanted files (path under raw/ -> bytes) whose size is unchanged."""
    import tarfile

    done = set()
    with tarfile.open(tar_path) as tar:
        for m in tar:
            if m.isfile() and wanted.get(m.name) == m.size:
                dest = raw_dir / m.name
                dest.parent.mkdir(parents=True, exist_ok=True)
                with tar.extractfile(m) as src, open(dest, "wb") as out:
                    shutil.copyfileobj(src, out)
                done.add(m.name)
    return done


def fetch(files: list[str], listing: Listing, bundles: set[str]) -> None:
    from concurrent.futures import ThreadPoolExecutor

    have: set[str] = set()
    for folder in sorted({f.split("/")[0] for f in files} & bundles):
        tar = WORK / BUNDLE_DIR / f"{folder}.tar"
        if not tar.exists():  # kept for the group's other tables in this folder
            download(cloud_jobs.STORE_REPO, f"{BUNDLE_DIR}/{folder}.tar", WORK)
        have |= unpack(tar, {f: listing[f][1] for f in files if f.startswith(folder + "/")}, RAW)
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda f: download(listing[f][0], f"raw/{f}", REPO / "storage"),
                      [f for f in files if f not in have]))


def make_bundle(folder: Path, out: Path) -> int:
    """Tar a top folder of raw/ (Parquet only), in a fixed order; returns the file count."""
    import tarfile

    files = sorted(folder.rglob("*.parquet"))
    with tarfile.open(out, "w") as tar:
        for f in files:
            tar.add(f, arcname=f.relative_to(folder.parent).as_posix(), recursive=False)
    return len(files)


def bundle(only: list[str]) -> int:
    """Upload each top folder of the local raw store as one tar to the private store."""
    import tempfile

    from upload_huggingface import restricted_reason

    api = _api()
    if api.dataset_info(cloud_jobs.STORE_REPO).private is not True:
        print("STOP: the store dataset is not private.")
        return 1
    bad = [f for f in RAW.rglob("*.parquet") if restricted_reason(f)]
    if bad:
        print(f"STOP: {len(bad)} licensed file(s) under {RAW}, e.g. {bad[0]}")
        return 1
    for folder in sorted(d for d in RAW.iterdir() if d.is_dir() and (not only or d.name in only)):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / f"{folder.name}.tar"
            n = make_bundle(folder, out)
            if n:
                api.upload_file(path_or_fileobj=str(out), path_in_repo=f"{BUNDLE_DIR}/{folder.name}.tar",
                                repo_id=cloud_jobs.STORE_REPO, repo_type="dataset",
                                commit_message=f"Bundle {folder.name} ({n} files)")
                print(f"{folder.name}: {n} files, {out.stat().st_size / 1e6:.0f} MB", flush=True)
    return 0


def rebuild(table: str) -> "int | None":
    """Compact one table in its own process; rows in the result, or None if it failed."""
    import pyarrow.parquet as pq

    out = CURATED / table / f"{table}.parquet"
    subprocess.run([sys.executable, "-c",
                    f"import curated; curated.compact_all(tables=[{table!r}])"], cwd=REPO)
    return pq.read_metadata(out).num_rows if out.exists() else None


def plan(n: int, every_table: bool) -> int:
    api = _api()
    listing, state = list_raw(api), published_state(api)
    sizes = {}
    for table, globs in table_globs().items():
        files = files_for(globs, listing)
        if files and (every_table or state.get(table) != fingerprint(files, listing)):
            sizes[table] = sum(listing[f][1] for f in files)
    groups = [",".join(g) for g in split_groups(sizes, n) if g]
    print(f"{len(listing)} raw files; {len(sizes)} table(s) to rebuild, {sum(sizes.values()) / 1e9:.1f} GB raw.")
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.write(f"groups={json.dumps(groups)}\n")
    return 0


def run(tables: list[str], publish: bool) -> int:
    if RAW.exists() and any(RAW.rglob("*.parquet")):
        # It deletes raw files as it goes: on the PC that would be the whole local store.
        print(f"Refusing to run: {RAW} already holds Parquet. Run this only in a fresh checkout.")
        return 2
    from huggingface_hub import CommitOperationAdd

    from upload_huggingface import restricted_reason

    api = _api()
    listing, globs = list_raw(api), table_globs()
    bundles = {Path(f).stem for f in api.list_repo_files(cloud_jobs.STORE_REPO, repo_type="dataset")
               if f.startswith(BUNDLE_DIR + "/")}
    lines = ["| Table | Result | Published rows | Rebuilt rows | Seconds |", "|---|---|---|---|---|"]
    failed = False
    for table in tables:
        start = time.monotonic()
        old = new = None
        try:
            if table not in globs:
                raise ValueError("not a table stored under storage/raw/")
            files = files_for(globs[table], listing)
            fetch(files, listing, bundles)
            old, new = published_rows(table), rebuild(table)
            out = CURATED / table / f"{table}.parquet"
            problem = problem_with(new, old) or restricted_reason(out)
            if publish and not problem:
                api.create_commit(
                    PUBLIC_REPO, repo_type="dataset", commit_message=f"Update {table} ({new:,} rows)",
                    operations=[CommitOperationAdd(f"{table}/{table}.parquet", str(out))])
                api.create_commit(
                    cloud_jobs.STORE_REPO, repo_type="dataset", commit_message=f"Published {table}",
                    operations=[CommitOperationAdd(f"{STATE_DIR}/{table}.json", json.dumps(
                        {"fingerprint": fingerprint(files, listing), "rows": new}).encode())])
        except Exception as exc:  # noqa: BLE001 -- one table must not end the group
            problem = f"{type(exc).__name__}: {str(exc)[:150]}"
        failed |= bool(problem)
        result = f"FAIL: {problem}" if problem else ("published" if publish else "ok")
        lines.append(f"| {table} | {result} | {old} | {new} | {time.monotonic() - start:.0f} |")
        print(lines[-1], flush=True)
        shutil.rmtree(RAW, ignore_errors=True)
        shutil.rmtree(CURATED / table, ignore_errors=True)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    return 1 if failed else 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("plan")
    p.add_argument("--groups", type=int, default=6)
    p.add_argument("--all", action="store_true", help="every table, not only the changed ones")
    r = sub.add_parser("run")
    r.add_argument("--tables", required=True, help="comma-separated")
    r.add_argument("--publish", action="store_true", help="upload (default: rebuild and compare only)")
    b = sub.add_parser("bundle")
    b.add_argument("--only", default="", help="comma-separated top folders of raw/ (default: all)")
    args = ap.parse_args()
    if args.cmd == "bundle":
        return bundle([f for f in args.only.split(",") if f])
    if args.cmd == "plan":
        return plan(args.groups, args.all)
    return run([t for t in args.tables.split(",") if t], args.publish)


if __name__ == "__main__":
    sys.exit(main())
