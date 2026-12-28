"""Cloud collect (cloud_jobs.py, scripts/cloud_collect.py, cloud_landing_pipeline.py)."""

import datetime
import importlib.util
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

import cloud_jobs
import cloud_landing_pipeline as landing
import run_all

ROOT = Path(__file__).resolve().parents[1]
UTC = datetime.timezone.utc
SPECS = {p.name: p for p in run_all.PIPELINES}
WORKFLOW = (ROOT / ".github/workflows/cloud-collect.yml").read_text(encoding="utf-8")


# -- the cloud list stays in step with run_all, the workflow and the PC's job lists ----------

@pytest.mark.parametrize("name", cloud_jobs.CLOUD_PIPELINES + cloud_jobs.TRIAL_PIPELINES)
def test_cloud_pipelines_do_not_read_the_store(name):
    # stage 3 reads the store; stage 2 is Schwab
    assert SPECS[name].stage in ((1, 2) if name in cloud_jobs.SCHWAB_PIPELINES else (1,))


@pytest.mark.parametrize("name", cloud_jobs.CLOUD_PIPELINES + cloud_jobs.TRIAL_PIPELINES)
def test_workflow_passes_every_key_the_pipeline_needs(name):
    collect, trials = WORKFLOW.split("\n  trials:")
    job = collect if name in cloud_jobs.CLOUD_PIPELINES else trials
    passed = set(re.findall(r"^ +(\w+): \$\{\{ (?:matrix\.group == 5 && )?secrets\.\1\b", job, re.M))
    assert set(SPECS[name].requires_env) <= passed


def test_collect_groups_cover_every_pipeline_and_match_the_workflow():
    n = cloud_jobs.COLLECT_SHARDS
    sunday, monday = datetime.date(2026, 12, 27), datetime.date(2026, 12, 28)
    got = [p for k in range(1, n + 1) for p in cloud_jobs.collect_shard(k, sunday)]
    assert sorted(got) == sorted(cloud_jobs.CLOUD_PIPELINES) and len(got) == len(set(got))
    weekday = {p for k in range(1, n + 1) for p in cloud_jobs.collect_shard(k, monday)}
    assert set(got) - weekday == cloud_jobs.SUNDAY_ONLY
    groups = re.search(r"group: \[([\d, ]+)\]", WORKFLOW).group(1)
    assert [int(g) for g in groups.split(",")] == list(range(1, n + 1))


def test_schwab_runs_alone_in_the_last_group_and_stays_private():
    n, day = cloud_jobs.COLLECT_SHARDS, datetime.date(2026, 12, 28)
    assert cloud_jobs.collect_shard(n, day) == cloud_jobs.SCHWAB_PIPELINES
    assert cloud_jobs.collect_repo(n) == cloud_jobs.STORE_REPO != cloud_jobs.LANDING_REPO
    assert all(cloud_jobs.collect_repo(k) == cloud_jobs.LANDING_REPO for k in range(1, n))
    assert f"matrix.group == {n} && secrets.SCHWAB_TOKENS_DB" in WORKFLOW
    # Every folder those pipelines write is one the PC copies from the store.
    import query
    for name in cloud_jobs.SCHWAB_PIPELINES:
        for table in SPECS[name].tables:
            assert ("raw/" + query.CATALOG[table].split("/storage/raw/")[1]).startswith(cloud_jobs.STORE_LANDING)


def test_landing_takes_only_the_schwab_folders_from_the_store(tmp_path):
    files = ["raw/schwab/options/a.parquet", "raw/cfpb/complaints/pruned.parquet",
             "test/schwab/options/b.parquet", "bundles/schwab.tar"]
    assert landing.store_files(files, tmp_path) == ["raw/schwab/options/a.parquet"]


def test_a_pipeline_that_writes_nothing_fails_the_collect(collect, tmp_path, monkeypatch):
    lines = []
    monkeypatch.setattr(collect, "RAW", tmp_path)
    monkeypatch.setattr(collect, "run_one", lambda name: "PASS")
    monkeypatch.setattr(collect, "summary", lines.extend)
    monkeypatch.setattr("sys.argv", ["cloud_collect.py", "--shard", "1", "--no-upload"])
    assert collect.main() == 1
    assert "FAIL (wrote no files)" in "\n".join(lines)


def test_no_pipeline_is_both_cloud_and_trial():
    assert not set(cloud_jobs.CLOUD_PIPELINES) & set(cloud_jobs.TRIAL_PIPELINES)


def test_cloud_landing_claims_the_cloud_tables_and_runs_first():
    want = {t for n in cloud_jobs.CLOUD_PIPELINES for t in SPECS[n].tables}
    assert set(SPECS["cloud_landing"].tables) == want
    assert run_all.PIPELINES[0].name == "cloud_landing"


def _accumulator_names():
    body = (ROOT / "scripts/daily_accumulators.ps1").read_text(encoding="utf-8")
    return set(re.search(r'run_all\.py --only ([\w,]+) >', body).group(1).split(","))  # the command, not a comment


def _nightly_skips():
    body = (ROOT / "scripts/daily_pipelines.ps1").read_text(encoding="utf-8")
    block = re.sub(r"#[^\n]*", "", re.search(r"\$skip\s*=\s*@\((.*?)\)\s*-join", body, re.S).group(1))
    return set(re.findall(r'"([^"]+)"', block))


@pytest.mark.parametrize("name", cloud_jobs.CLOUD_PIPELINES)
def test_pc_jobs_do_not_also_run_cloud_pipelines(name):
    # Both fetching the same day doubles it: tv_ratings has no curated key to dedup on.
    assert name in _nightly_skips()
    assert name not in _accumulator_names()


def test_morning_accumulators_pull_the_cloud_files():
    assert "cloud_landing" in _accumulator_names()
    assert "cloud_landing" not in _nightly_skips()


def test_workflow_runs_after_first_run_time_and_before_accumulators():
    assert '"0 11 * * *"' in WORKFLOW and cloud_jobs.FIRST_RUN.hour == 11


# -- cloud_landing_pipeline ------------------------------------------------------------------

def test_new_files_skips_existing_and_non_raw(tmp_path):
    (tmp_path / "a" / "year=2026").mkdir(parents=True)
    (tmp_path / "a" / "year=2026" / "old.parquet").write_bytes(b"x")
    files = ["raw/a/year=2026/old.parquet", "raw/a/year=2026/new.parquet", "test/a/x.parquet",
             "runs/2026-12-09.json", "README.md"]
    assert landing.new_files(files, tmp_path) == ["raw/a/year=2026/new.parquet"]


def test_copy_new_places_files_at_the_raw_layout(tmp_path):
    src = tmp_path / "cache.parquet"
    src.write_bytes(b"data")
    raw = tmp_path / "raw"
    n = landing.copy_new(["raw/t/year=2026/month=12/f.parquet"], raw, lambda f: str(src))
    assert n == 1
    assert (raw / "t/year=2026/month=12/f.parquet").read_bytes() == b"data"
    assert not list(raw.rglob("*.part"))


def _commit(title, when):
    return SimpleNamespace(title=title, created_at=when)


def test_last_raw_upload_ignores_test_uploads_and_other_commits():
    t1, t2, t3 = (datetime.datetime(2026, 12, d, 11, tzinfo=UTC) for d in (10, 11, 12))
    commits = [_commit("cloud collect x: 8 file(s) to raw/", t1),
               _commit("cloud collect y: 8 file(s) to test/", t3),
               _commit("cloud collect z: 9 file(s) to raw/", t2),
               _commit("Update README.md", t3)]
    assert landing.last_raw_upload(commits) == t2


def test_staleness():
    first = cloud_jobs.FIRST_RUN
    assert landing.staleness_problem(None, first) is None  # before the first run: fine
    assert "never" in landing.staleness_problem(None, first + datetime.timedelta(days=2))
    assert landing.staleness_problem(first, first + datetime.timedelta(hours=30)) is None
    assert "over" in landing.staleness_problem(first, first + datetime.timedelta(hours=40))


# -- scripts/cloud_collect.py ----------------------------------------------------------------

@pytest.fixture
def collect():
    spec = importlib.util.spec_from_file_location("cloud_collect", ROOT / "scripts/cloud_collect.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_collect_refuses_a_store_that_already_holds_parquet(collect, tmp_path, monkeypatch):
    # On the PC it would upload and then delete the whole local store.
    (tmp_path / "t").mkdir()
    (tmp_path / "t" / "keep.parquet").write_bytes(b"x")
    monkeypatch.setattr(collect, "RAW", tmp_path)
    monkeypatch.setattr(collect, "run_one", lambda name: pytest.fail("ran a pipeline"))
    monkeypatch.setattr("sys.argv", ["cloud_collect.py", "--no-upload"])
    assert collect.main() == 2
    assert (tmp_path / "t" / "keep.parquet").exists()


def test_collect_reports_a_missing_secret_as_failure(collect, monkeypatch):
    monkeypatch.delenv("FINNHUB_API_KEY", raising=False)
    assert collect.run_one("finnhub_events").startswith("FAIL (missing secret FINNHUB_API_KEY")


def test_trial_groups_cover_every_trial_once_and_match_the_workflow():
    n = cloud_jobs.TRIAL_SHARDS
    got = [name for k in range(1, n + 1) for name in cloud_jobs.trial_shard(k)]
    assert sorted(got) == sorted(cloud_jobs.TRIAL_PIPELINES) and len(got) == len(set(got))
    shards = re.search(r"shard: \[([\d, ]+)\]", WORKFLOW).group(1)
    assert [int(s) for s in shards.split(",")] == list(range(1, n + 1))
    with pytest.raises(ValueError):
        cloud_jobs.trial_shard(n + 1)


def test_trials_only_never_uploads(collect, tmp_path, monkeypatch):
    ran = []
    monkeypatch.setattr(collect, "RAW", tmp_path)
    monkeypatch.setattr(collect, "run_one", lambda name: ran.append(name) or "PASS")
    monkeypatch.setattr(collect, "upload", lambda *a: pytest.fail("uploaded"))
    monkeypatch.setattr(collect, "summary", lambda lines: None)
    monkeypatch.setattr("sys.argv", ["cloud_collect.py", "--trials-only", "2"])
    assert collect.main() == 0
    assert ran == cloud_jobs.trial_shard(2)


# -- universe price job (universe-prices.yml, scripts/cloud_universe_prices.py) ---------------

UNIVERSE_WORKFLOW = (ROOT / ".github/workflows/universe-prices.yml").read_text(encoding="utf-8")


@pytest.fixture
def universe():
    spec = importlib.util.spec_from_file_location("cloud_universe_prices", ROOT / "scripts/cloud_universe_prices.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_shards_cover_the_universe_once():
    import schwab_universe_backfill as b

    symbols = [f"S{i}" for i in range(101)]
    n = cloud_jobs.UNIVERSE_SHARDS
    parts = [b.shard_symbols(symbols, f"{k}/{n}") for k in range(1, n + 1)]
    assert sorted(s for p in parts for s in p) == sorted(symbols)
    assert max(map(len, parts)) - min(map(len, parts)) <= 1
    assert b.shard_symbols(symbols, None) == symbols
    with pytest.raises(ValueError):
        b.shard_symbols(symbols, "4/3")


def test_workflow_matrix_and_gate_match_the_shard_count():
    shards = re.search(r"shard: \[([\d, ]+)\]", UNIVERSE_WORKFLOW).group(1)
    assert [int(s) for s in shards.split(",")] == list(range(1, cloud_jobs.UNIVERSE_SHARDS + 1))
    assert f'"$ok" -ge {cloud_jobs.UNIVERSE_SHARDS}' in UNIVERSE_WORKFLOW
    assert "max-parallel: 1" in UNIVERSE_WORKFLOW


def test_universe_workflow_passes_the_schwab_and_hf_secrets():
    passed = set(re.findall(r"secrets\.(\w+)", UNIVERSE_WORKFLOW))
    assert {"SCHWAB_API_KEY", "SCHWAB_APP_SECRET", "SCHWAB_TOKENS_DB", "HF_TOKEN"} <= passed
    assert SPECS["prices"].requires_env == ["SCHWAB_API_KEY", "SCHWAB_APP_SECRET"]


def _shard(stamp, k, result="ok", prefix="raw", n=3):
    return f"runs/universe_prices/{prefix}/{stamp}/shard{k}of{n}-{result}.json"


def test_last_complete_run_needs_every_shard_ok_in_raw():
    a, b, c = "2026-12-15T223000Z", "2026-12-16T223000Z", "2026-12-17T223000Z"
    files = [_shard(a, k) for k in (1, 2, 3)]                        # complete
    files += [_shard(b, 1), _shard(b, 2), _shard(b, 3, "fail")]      # one shard failed
    files += [_shard(c, k, prefix="test") for k in (1, 2, 3)]        # test run
    files += ["raw/prices/year=2026/month=12/x.parquet", "runs/2026-12-16T110000Z.json"]
    assert cloud_jobs.last_complete_universe_run(files) == cloud_jobs.parse_universe_stamp(a)
    assert cloud_jobs.last_complete_universe_run(files[3:6]) is None


def test_window_reaches_back_past_the_last_complete_run():
    last = datetime.datetime(2026, 12, 1, 22, 30, tzinfo=UTC)
    now = datetime.datetime(2026, 12, 15, 22, 30, tzinfo=UTC)
    assert cloud_jobs.universe_window_days(last, now) == 14 + cloud_jobs.UNIVERSE_OVERLAP_DAYS
    assert cloud_jobs.universe_window_days(now, now) == cloud_jobs.UNIVERSE_MIN_DAYS
    # No cloud run yet: measured from the PC's last completed run.
    assert cloud_jobs.universe_window_days(None, now) == cloud_jobs.universe_window_days(
        cloud_jobs.UNIVERSE_PC_LAST_OK, now)


def test_judge_shard_results(universe):
    ok = "Universe: ...\nTotal done: 6700, empty: 2560, failed: 3\n"
    assert universe.judge(0, ok)[0] == "ok"
    assert universe.judge(0, ok)[2] == {"done": 6700, "empty": 2560, "failed": 3}
    result, reason, _ = universe.judge(2, "SCHWAB AUTH REQUIRED -- skipping run\n")
    assert result == "fail" and "login" in reason
    assert universe.judge(1, "Traceback ...\n")[0] == "fail"
    assert universe.judge(-9, ok)[0] == "fail"  # killed after printing totals is still a failure
    too_many = f"Total done: 1, empty: 1, failed: {universe.MAX_FAILED + 1}\n"
    assert universe.judge(0, too_many)[0] == "fail"


def test_cloud_file_names_never_collide_with_the_pcs_or_each_other(universe):
    def tag(run_id, shard):
        args = SimpleNamespace(days=14, shard=shard, run_id=run_id, max_symbols=None)
        cmd = universe.backfill_command(args)
        return cmd[cmd.index("--file-tag") + 1]

    tags = {tag(r, s) for r in ("111", "222") for s in (1, 2, 3)}
    assert len(tags) == 6
    assert not tags & {"incr", "universe"}  # the PC script's tags


def test_cloud_universe_run_refuses_a_store_that_already_holds_parquet(universe, tmp_path, monkeypatch):
    (tmp_path / "p").mkdir()
    (tmp_path / "p" / "keep.parquet").write_bytes(b"x")
    monkeypatch.setattr(universe, "RAW", tmp_path)
    monkeypatch.setattr(universe.subprocess, "Popen", lambda *a, **k: pytest.fail("fetched"))
    args = SimpleNamespace(shard=1, days=14, stamp="2026-12-15T223000Z", run_id="1", prefix="test",
                           max_symbols=None)
    assert universe.cmd_run(args) == 2
    assert (tmp_path / "p" / "keep.parquet").exists()


def test_universe_staleness():
    first = cloud_jobs.UNIVERSE_FIRST_RUN
    grace_over = first + cloud_jobs.UNIVERSE_STALE_AFTER + datetime.timedelta(hours=1)
    assert landing.universe_staleness_problem([], first) is None
    assert "never" in landing.universe_staleness_problem([], grace_over)
    stamp = cloud_jobs.universe_stamp(grace_over - datetime.timedelta(days=1))
    fresh = [_shard(stamp, k) for k in (1, 2, 3)]
    assert landing.universe_staleness_problem(fresh, grace_over) is None
    assert "over" in landing.universe_staleness_problem(fresh, grace_over + datetime.timedelta(days=4))


def test_universe_job_is_not_also_on_the_pc():
    # The old task's script stays for a manual run; no scheduled job may call it.
    for ps1 in (ROOT / "scripts").glob("*.ps1"):
        if ps1.name != "universe_prices.ps1":
            assert "schwab_universe_backfill" not in ps1.read_text(encoding="utf-8"), ps1.name
