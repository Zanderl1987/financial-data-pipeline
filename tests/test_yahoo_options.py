"""yahoo_options: time budget, run log, and the nightly watch (added 2026-12-18).

On 2026-12-18 run_all killed yahoo_options at its 60-min timeout with AAPL at
1000/1126, and the kill threw away all of AAPL's fetched contracts. The pipeline
now stops itself at --time-budget, saves what it has, and exits 1; each run writes
a JSON line that scripts/yahoo_options_watch.py checks after the nightly run.
"""

import datetime
import importlib.util
import json
import os
import urllib.error

import pandas as pd
import pytest

import run_all
import yahoo_options_pipeline as yo

WATCH_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                          "scripts", "yahoo_options_watch.py")


def _load_watch():
    spec = importlib.util.spec_from_file_location("yahoo_options_watch", WATCH_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


watch = _load_watch()


# -- pipeline -------------------------------------------------------------------

def _contracts(symbol, n, oi=1000):
    return [{"contract_symbol": f"{symbol}C{i:04d}", "symbol": symbol, "contract_type": "CALL",
             "strike_price": 100 + i, "expiration_date": "2027-01-15", "open_interest": oi}
            for i in range(n)]


@pytest.fixture
def fake_run(monkeypatch, tmp_path):
    """Each contract fetch takes one second of awake time; writes are captured."""
    clock = {"t": 0.0}
    saved = []

    def fake_history(csym, range_str):
        clock["t"] += 1.0
        return pd.DataFrame([{"date": "2026-12-17", "open": 1.0, "high": 1.0,
                              "low": 1.0, "close": 1.0, "volume": 5}])

    def fake_write(df, directory, name):
        saved.append((name, df))
        return os.path.join(directory, name)

    monkeypatch.setattr(yo, "awake_seconds", lambda: clock["t"])
    monkeypatch.setattr(yo, "fetch_contract_history", fake_history)
    monkeypatch.setattr(yo, "write_partitioned", fake_write)
    monkeypatch.setattr(yo.time, "sleep", lambda s: None)
    monkeypatch.setattr(yo, "HISTORY_DIR", str(tmp_path / "hist"))
    monkeypatch.setattr(yo, "RUN_LOG", str(tmp_path / "runs.jsonl"))
    return {"clock": clock, "saved": saved, "runs": tmp_path / "runs.jsonl"}


def _records(path):
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines()]


def test_budget_stops_mid_symbol_and_saves_what_it_fetched(fake_run):
    stats = yo.fetch_all_histories(_contracts("AAPL", 10), "AAPL", "5d", "20261218",
                                   min_oi=500, deadline=5.5)
    assert stats["stopped_early"] is True
    assert stats["attempted"] == 6 and stats["planned"] == 10
    # The point of the budget: the contracts fetched before the stop are written,
    # where a timeout kill would have lost them all.
    (name, df), = fake_run["saved"]
    assert name == "options_history_AAPL_20261218.parquet"
    assert df["contract_symbol"].nunique() == 6


def test_main_skips_symbols_after_budget_records_and_exits_1(fake_run, monkeypatch, capsys):
    monkeypatch.setattr(yo, "init_session", lambda: (None, "crumb"))
    monkeypatch.setattr(yo, "fetch_chain", lambda s, o, c: _contracts(s, 10))
    monkeypatch.setattr(yo, "save_contracts_csv", lambda *a: "")
    with pytest.raises(SystemExit) as exc:
        yo.main(["--symbols", "NVDA,AAPL", "--range", "5d", "--min-oi", "500",
                 "--time-budget", "5"])
    assert exc.value.code == 1
    rec, = _records(fake_run["runs"])
    assert rec["stopped_early"] is True
    assert rec["skipped_symbols"] == ["AAPL"]
    assert [(s["symbol"], s["attempted"], s["planned"]) for s in rec["symbols"]] == [("NVDA", 5, 10)]
    assert rec["contracts_attempted"] == 5 and rec["time_budget_s"] == 5
    assert "BUDGET" in capsys.readouterr().out
    assert len(fake_run["saved"]) == 1   # NVDA's 5 contracts were kept


def test_main_within_budget_finishes_and_records_a_clean_run(fake_run, monkeypatch):
    monkeypatch.setattr(yo, "init_session", lambda: (None, "crumb"))
    monkeypatch.setattr(yo, "fetch_chain", lambda s, o, c: _contracts(s, 10))
    monkeypatch.setattr(yo, "save_contracts_csv", lambda *a: "")
    yo.main(["--symbols", "NVDA,AAPL", "--range", "5d", "--time-budget", "100"])
    rec, = _records(fake_run["runs"])
    assert rec["stopped_early"] is False and rec["skipped_symbols"] == []
    assert rec["contracts_planned"] == 20 and rec["contracts_attempted"] == 20
    assert rec["awake_s"] == 20.0


def test_request_errors_are_counted_but_404s_are_not(monkeypatch, tmp_path):
    monkeypatch.setattr(yo.time, "sleep", lambda s: None)
    monkeypatch.setattr(yo, "HISTORY_DIR", str(tmp_path))
    calls = {"n": 0}

    def flaky(req, timeout):
        calls["n"] += 1
        if calls["n"] % 2:
            raise TimeoutError("The read operation timed out")
        raise urllib.error.HTTPError(req.full_url, 404, "Not Found", None, None)

    monkeypatch.setattr(yo.urllib.request, "urlopen", flaky)
    stats = yo.fetch_all_histories(_contracts("MSFT", 6), "MSFT", "5d", "20261218")
    assert stats["errors"] == 3 and stats["with_data"] == 0


def test_run_all_timeout_leaves_room_above_the_budget():
    spec, = [s for s in run_all.PIPELINES if s.name == "yahoo_options"]
    args = spec.incremental_args
    budget = int(args[args.index("--time-budget") + 1])
    # The pipeline must stop and save before run_all kills it.
    assert spec.timeout - budget >= 300


def test_awake_clock_moves_forward():
    a = yo.awake_seconds()
    b = yo.awake_seconds()
    assert isinstance(a, float) and b >= a


# -- watch ----------------------------------------------------------------------

SINCE = "2026-12-19T01:00:00Z"


def _run(day, **kw):
    r = {"started_at": f"2026-12-{day:02d}T02:00:00Z", "time_budget_s": 4800,
         "awake_s": 2300.0, "contracts_planned": 5200, "contracts_attempted": 5200,
         "request_errors": 10, "stopped_early": False, "skipped_symbols": [],
         "no_chain": [], "symbols": []}
    r.update(kw)
    return r


@pytest.fixture
def watch_files(tmp_path):
    paths = {"runs": tmp_path / "runs.jsonl", "flag": tmp_path / "WATCH.txt",
             "log": tmp_path / "watch_log.txt"}

    def run(records, since=SINCE):
        paths["runs"].write_text("".join(json.dumps(r) + "\n" for r in records),
                                 encoding="utf-8")
        code = watch.main(["--since", since, "--runs", str(paths["runs"]),
                           "--flag", str(paths["flag"]), "--log", str(paths["log"])])
        flag = paths["flag"].read_text(encoding="utf-8") if paths["flag"].exists() else ""
        return code, flag

    paths["run"] = run
    return paths


HISTORY = [_run(d) for d in range(11, 19)]


def test_watch_clean_run_clears_the_flag(watch_files):
    watch_files["flag"].write_text("old warning\n", encoding="utf-8")
    code, flag = watch_files["run"](HISTORY + [_run(19)])
    assert code == 0 and flag == ""
    assert "OK" in watch_files["log"].read_text(encoding="utf-8")


def test_watch_flags_a_missing_run(watch_files):
    code, flag = watch_files["run"](HISTORY)        # nothing since 12-19 01:00
    assert code == 1 and "No yahoo_options run record" in flag


def test_watch_flags_a_run_stopped_at_budget(watch_files):
    stopped = _run(19, stopped_early=True, awake_s=4801.0, skipped_symbols=[],
                   symbols=[{"symbol": "AAPL", "attempted": 1000, "planned": 1126,
                             "stopped_early": True}])
    code, flag = watch_files["run"](HISTORY + [stopped])
    assert code == 1 and "Stopped at its time budget" in flag and "AAPL 1000/1126" in flag


def test_watch_flags_a_run_close_to_budget(watch_files):
    code, flag = watch_files["run"](HISTORY + [_run(19, awake_s=0.8 * 4800)])
    assert code == 1 and "Used 80% of its time budget" in flag


def test_watch_flags_many_request_errors(watch_files):
    code, flag = watch_files["run"](HISTORY + [_run(19, request_errors=156)])
    assert code == 1 and "156 of 5200 chart requests failed" in flag


def test_watch_flags_a_jump_in_contracts(watch_files):
    # Weeknights before 2026-12-10 planned ~50 contracts; then ~5,200 every night.
    small = [_run(d, contracts_planned=50, contracts_attempted=50) for d in range(11, 19)]
    code, flag = watch_files["run"](small + [_run(19)])
    assert code == 1 and "Planned 5,200 contracts" in flag


def test_watch_logs_a_persisting_warning_once(watch_files):
    runs = HISTORY + [_run(19, request_errors=156)]
    watch_files["run"](runs)
    watch_files["run"](runs)
    log = watch_files["log"].read_text(encoding="utf-8").splitlines()
    assert len([l for l in log if "| WARN |" in l]) == 1


def test_watch_accepts_bare_file_names(tmp_path, monkeypatch):
    # Found on the first live run: a --log with no folder crashed os.makedirs("").
    monkeypatch.chdir(tmp_path)
    (tmp_path / "runs.jsonl").write_text(json.dumps(_run(19)) + "\n", encoding="utf-8")
    code = watch.main(["--since", SINCE, "--runs", "runs.jsonl", "--flag", "W.txt",
                       "--log", "log.txt"])
    assert code == 0
