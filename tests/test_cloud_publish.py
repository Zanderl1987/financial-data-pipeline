"""scripts/cloud_publish.py: which raw files feed a table, what is rebuilt, what is refused."""

import glob
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

import curated
import query

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def pub():
    spec = importlib.util.spec_from_file_location("cloud_publish", ROOT / "scripts/cloud_publish.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_glob_regex_picks_the_same_files_as_glob(pub, tmp_path):
    paths = ["a/x_1.parquet", "a/year=2026/month=12/x_2.parquet", "a/year=2026/y_1.parquet",
             "ab/x_3.parquet", "a/x_4.parquet.partial"]
    for p in paths:
        (tmp_path / p).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / p).write_bytes(b"")
    for pattern in ("a/**/*.parquet", "a/**/x_*.parquet", "a/*.parquet", "**/x_*.parquet"):
        want = {Path(p).relative_to(tmp_path).as_posix()
                for p in glob.glob(f"{tmp_path.as_posix()}/{pattern}", recursive=True)}
        assert {p for p in paths if pub.glob_regex(pattern).match(p)} == want, pattern


def test_every_raw_table_is_covered_and_iceberg_ones_are_not(pub):
    tables = pub.table_globs()
    assert {t for t in query.CATALOG if "/storage/iceberg/" not in query.CATALOG[t]} == set(tables)
    assert "price_backadjust/**/*.parquet" in tables["prices"]  # curated.py corrects prices with it


def test_backadjust_files_are_where_curated_reads_them():
    for path in (curated._BACKADJUST_GLOB, curated._CLOSE_CORRECTIONS_PATH):
        assert Path(path).parts[:3] == ("storage", "raw", "price_backadjust")


def test_fingerprint_changes_with_a_new_or_rewritten_file(pub):
    one = {"a/1.parquet": ("r", 10)}
    two = {**one, "a/2.parquet": ("r", 5)}
    rewritten = {"a/1.parquet": ("r", 11)}
    prints = {pub.fingerprint(sorted(x), x) for x in (one, two, rewritten)}
    assert len(prints) == 3


def test_groups_hold_every_table_once(pub):
    sizes = {f"t{i}": i * 10_000_000 for i in range(20)}
    groups = pub.split_groups(sizes, 4)
    assert sorted(t for g in groups for t in g) == sorted(sizes)
    loads = [sum(sizes[t] for t in g) for g in groups]
    assert max(loads) < 1.3 * min(loads)


def test_a_table_that_would_lose_rows_is_refused(pub):
    assert pub.problem_with(100, 100) is None and pub.problem_with(5, None) is None
    assert "lose rows" in pub.problem_with(99, 100)
    assert pub.problem_with(None, 100) == "rebuild failed"


def test_refuses_a_checkout_that_holds_data(pub, tmp_path, monkeypatch):
    (tmp_path / "t").mkdir()
    (tmp_path / "t" / "keep.parquet").write_bytes(b"x")
    monkeypatch.setattr(pub, "RAW", tmp_path)
    monkeypatch.setattr(pub, "_api", lambda: pytest.fail("went ahead"))
    assert pub.run(["prices"], publish=False) == 2
    assert (tmp_path / "t" / "keep.parquet").exists()


def test_one_bad_table_fails_the_job_but_not_the_other_tables(pub, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(pub, "RAW", tmp_path / "raw")
    monkeypatch.setattr(pub, "CURATED", tmp_path / "curated")
    monkeypatch.setattr(pub, "_api", lambda: SimpleNamespace(list_repo_files=lambda *a, **k: []))
    monkeypatch.setattr(pub, "list_raw", lambda api: {})
    monkeypatch.setattr(pub, "table_globs", lambda: {"good": ["g/*.parquet"]})
    monkeypatch.setattr(pub, "fetch", lambda files, listing, bundles: None)
    monkeypatch.setattr(pub, "published_rows", lambda t: 5)
    monkeypatch.setattr(pub, "rebuild", lambda t: 6)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    assert pub.run(["typo", "good"], publish=False) == 1
    out = capsys.readouterr().out
    assert "| typo | FAIL" in out and "| good | ok | 5 | 6 |" in out


def test_fetch_uses_the_bundle_and_downloads_only_new_or_rewritten_files(pub, tmp_path, monkeypatch):
    src = tmp_path / "pc" / "a"
    (src / "year=2026").mkdir(parents=True)
    for name, data in (("same", b"1"), ("rewritten", b"old"), ("pruned", b"x"), ("other", b"y")):
        (src / "year=2026" / f"{name}.parquet").write_bytes(data)
    monkeypatch.setattr(pub, "WORK", tmp_path / "work")
    monkeypatch.setattr(pub, "RAW", tmp_path / "raw")
    (tmp_path / "work" / "bundles").mkdir(parents=True)
    assert pub.make_bundle(src, tmp_path / "work" / "bundles" / "a.tar") == 4
    got = []
    monkeypatch.setattr(pub, "download", lambda repo, path, local_dir, tries=8: got.append(path))
    listing = {f"a/year=2026/{n}.parquet": ("store", size)
               for n, size in (("same", 1), ("rewritten", 9), ("new", 5), ("other", 1))}
    want = [f for f in listing if "other" not in f]
    pub.fetch(want, listing, {"a"})
    assert sorted(got) == ["raw/a/year=2026/new.parquet", "raw/a/year=2026/rewritten.parquet"]
    # Not "pruned" (gone from the store) nor "other" (another table's file).
    assert [p.name for p in (tmp_path / "raw").rglob("*.parquet")] == ["same.parquet"]
