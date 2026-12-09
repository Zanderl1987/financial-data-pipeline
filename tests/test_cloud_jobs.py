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
def test_cloud_pipelines_are_stage1_specs(name):
    assert name in SPECS and SPECS[name].stage == 1  # stage 2 is Schwab, stage 3 reads the store


@pytest.mark.parametrize("name", cloud_jobs.CLOUD_PIPELINES + cloud_jobs.TRIAL_PIPELINES)
def test_workflow_passes_every_key_the_pipeline_needs(name):
    passed = set(re.findall(r"secrets\.(\w+)", WORKFLOW))
    assert set(SPECS[name].requires_env) <= passed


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
