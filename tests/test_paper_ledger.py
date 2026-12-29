"""The ledger and the daily job, driven through DirStore with a fake clock."""
import json
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from paper import daily, ledger
from paper import sessions as cal
from paper import store as st
from paper.accounts import ACCOUNTS
from paper.sim import simulate_account
from paper.strategies import StrategySpec

LAUNCH = date(2026, 3, 2)
FIRST = date(2025, 11, 3)


def make_frames(n_syms=12, seed=3, end=date(2026, 7, 31), drift=0.0):
    rng = np.random.default_rng(seed)
    idx = pd.DatetimeIndex([pd.Timestamp(d) for d in cal.sessions(FIRST, end)])
    n, out = len(idx), {}
    for i in range(n_syms):
        c = rng.uniform(15, 60) * np.exp(np.cumsum(rng.normal(drift, 0.02, n)))
        out[f"S{i:02d}"] = pd.DataFrame({
            "open": c, "high": c * 1.01, "low": c * 0.99, "close": c,
            "volume": rng.uniform(1e5, 1e6, n), "sig_long": rng.random(n) < 0.10,
            "sig_short": rng.random(n) < 0.06, "xf": rng.random(n) < 0.15}, index=idx)
    return out


def fake_spec(max_hold=8):
    def held_exit(df):
        xf = df["xf"].to_numpy(bool)
        return lambda j, sig_i, ep, side: bool(xf[j]) or (j - sig_i) >= max_hold
    return StrategySpec("fake", lambda df: {"long": df["sig_long"], "short": df["sig_short"]},
                        held_exit)


@pytest.fixture(autouse=True)
def specs(monkeypatch):
    monkeypatch.setattr(daily, "STRATEGIES", {a.slug: fake_spec() for a in ACCOUNTS})


def fetcher(frames):
    def fetch(symbols, start, end, today):
        return {s: frames[s][frames[s].index < pd.Timestamp(today)].copy()
                for s in symbols if s in frames}
    return fetch


def at(d, hour, minute=0):
    return lambda: datetime(d.year, d.month, d.day, hour, minute, tzinfo=cal.NY)


def job(tmp_path, frames, clock, symbols=None):
    return daily.run(st.DirStore(tmp_path), LAUNCH, fetch=fetcher(frames), clock=clock,
                     symbols=symbols or sorted(frames))


def fills(tmp_path, d):
    return st.DirStore(tmp_path).load()[st.fills_path(d)]["accounts"]


def orders(tmp_path, d):
    return st.DirStore(tmp_path).load()[st.orders_path(d)]["accounts"]


def go(tmp_path, frames, last, skip=()):
    """One run at 21:00 before each session, through the settling of `last`."""
    for d in [cal.prev_session(LAUNCH)] + cal.sessions(LAUNCH, last):
        if d not in skip:
            job(tmp_path, frames, at(d, 21))


# ---- the ledger is the backtest's simulator, one day at a time ---------------

def test_ledger_matches_simulator_trades_and_daily_equity(tmp_path):
    frames = make_frames()
    last = date(2026, 6, 30)
    go(tmp_path, frames, last)
    days = cal.sessions(LAUNCH, last)
    recs = st.DirStore(tmp_path).load()
    first_signal = cal.prev_session(LAUNCH)
    for a in ACCOUNTS[0], ACCOUNTS[3]:          # 5 and 10 slots
        # the simulator needs one bar past the end to fill the last exit signal
        sim = simulate_account(frames, fake_spec(), start_equity=a.start_equity,
                               slots=a.slots, start=f"{first_signal}", end=f"{last}")
        mine = [t for d in days for t in recs[st.fills_path(d)]["accounts"][a.key]["trades"]]
        assert len(mine) > 40 and {t["side"] for t in mine} == {"long", "short"}
        key = lambda t: (t[0], t[1])
        got = sorted(((t["symbol"], t["entry_date"], t["exit_date"], t["shares"],
                       round(t["net_pnl"], 6)) for t in mine), key=key)
        want = sorted(((t.symbol, f"{t.entry_date:%Y-%m-%d}", f"{t.exit_date:%Y-%m-%d}",
                        t.shares, round(t.net_pnl, 6)) for t in sim.trades.itertuples()), key=key)
        assert got == want
        eq = [recs[st.fills_path(d)]["accounts"][a.key]["state"]["equity"] for d in days]
        sim_eq = sim.equity.loc[pd.Timestamp(LAUNCH):].tolist()
        assert eq == pytest.approx(sim_eq, abs=1e-6)


# ---- timing ------------------------------------------------------------------

def test_orders_window_and_settling_times():
    fri, mon = date(2026, 3, 6), date(2026, 3, 9)
    assert cal.order_target(at(fri, 15, 40)()) == fri
    assert cal.order_target(at(fri, 15, 41)()) is None
    assert cal.order_target(at(fri, 17, 59)()) is None
    assert cal.order_target(at(fri, 18, 0)()) == mon
    assert cal.order_target(at(date(2026, 3, 8), 12)()) == mon
    half = date(2026, 11, 27)                    # 13:00 close
    assert cal.order_target(at(half, 12, 40)()) == half
    assert cal.order_target(at(half, 12, 41)()) is None
    assert cal.next_session(date(2026, 4, 2)) == date(2026, 4, 6)    # Good Friday


def test_repeat_runs_change_nothing(tmp_path, capsys):
    frames, eve = make_frames(), cal.prev_session(LAUNCH)
    assert job(tmp_path, frames, at(eve, 21)) == 0
    before = st.DirStore(tmp_path).load()
    capsys.readouterr()
    for h in (22, 23):
        assert job(tmp_path, frames, at(eve, h)) == 0
    assert "nothing to do" in capsys.readouterr().out
    assert st.DirStore(tmp_path).load() == before


def test_orders_use_no_price_from_their_own_session(tmp_path):
    """Recording at noon on the day itself gives the same orders as the evening before."""
    frames, eve = make_frames(), cal.prev_session(LAUNCH)
    job(tmp_path / "a", frames, at(eve, 21))
    job(tmp_path / "b", frames, at(LAUNCH, 12))
    a, b = orders(tmp_path / "a", LAUNCH), orders(tmp_path / "b", LAUNCH)
    assert a == b and any(v["orders"] for v in a.values())


def test_missed_day_is_recorded_and_never_filled(tmp_path, capsys):
    frames, d2 = make_frames(), cal.next_session(LAUNCH)
    go(tmp_path, frames, LAUNCH)
    held = {k: v["state"]["positions"] for k, v in fills(tmp_path, LAUNCH).items()}
    for f in (tmp_path / "ledger" / "orders").glob(f"{d2}*"):
        f.unlink()                               # as if no run had come in time
    capsys.readouterr()
    assert job(tmp_path, frames, at(d2, 21)) == 1          # non-zero: GitHub emails
    assert f"MISSED {d2}" in capsys.readouterr().out
    for k, v in fills(tmp_path, d2).items():
        assert v["status"] == "missed" and v["fills"] == []
        assert [p["symbol"] for p in v["state"]["positions"]] == [p["symbol"] for p in held[k]]
    assert st.orders_path(d2) not in st.DirStore(tmp_path).load()


def test_long_outage_settles_every_day_in_order(tmp_path):
    frames = make_frames()
    go(tmp_path, frames, LAUNCH)
    back = date(2026, 3, 12)
    job(tmp_path, frames, at(back, 21))
    files = st.DirStore(tmp_path).load()
    days = cal.sessions(LAUNCH, back)
    assert all(st.fills_path(d) in files for d in days)
    status = [files[st.fills_path(d)]["accounts"]["joey_5k"]["status"] for d in days]
    assert status == ["ok", "ok"] + ["missed"] * (len(days) - 2)


def test_slow_download_past_the_cutoff_records_nothing(tmp_path):
    ticks = iter([at(LAUNCH, 15, 39)(), at(LAUNCH, 15, 41)()])
    assert job(tmp_path, make_frames(), lambda: next(ticks)) == 1
    assert st.orders_path(LAUNCH) not in st.DirStore(tmp_path).load()


# ---- prices that are late, missing or restated -------------------------------

def test_waits_for_prices_then_settles(tmp_path):
    frames = make_frames()
    job(tmp_path, frames, at(cal.prev_session(LAUNCH), 21))
    early = {s: f[f.index < pd.Timestamp(LAUNCH)] for s, f in frames.items()}
    assert job(tmp_path, early, at(LAUNCH, 18, 30)) == 0
    assert st.fills_path(LAUNCH) not in st.DirStore(tmp_path).load()
    assert job(tmp_path, frames, at(LAUNCH, 23)) == 0
    assert st.fills_path(LAUNCH) in st.DirStore(tmp_path).load()


def test_unpriced_order_waits_until_midnight_then_lapses(tmp_path):
    frames = make_frames(n_syms=30)
    job(tmp_path, frames, at(cal.prev_session(LAUNCH), 21))
    sym = orders(tmp_path, LAUNCH)["joey_5k"]["orders"][0]["symbol"]
    gap = {**frames, sym: frames[sym][frames[sym].index < pd.Timestamp(LAUNCH)]}
    job(tmp_path, gap, at(LAUNCH, 23))
    assert st.fills_path(LAUNCH) not in st.DirStore(tmp_path).load()
    assert job(tmp_path, gap, at(cal.next_session(LAUNCH), 3)) == 0
    a = fills(tmp_path, LAUNCH)["joey_5k"]
    assert f"no_price:{sym}" in a["notes"] and sym not in {f["symbol"] for f in a["fills"]}


def test_bar_without_a_close_counts_as_not_published():
    df = make_frames(1)["S00"].iloc[:30].copy()
    df.iloc[-1, df.columns.get_loc("close")] = np.nan
    assert len(daily._drop_unfinished({"S00": df})["S00"]) == 29


def split_history(frames, sym, ratio):
    f = frames[sym].copy()
    f[["open", "high", "low", "close"]] /= ratio
    f["volume"] *= ratio
    return {**frames, sym: f}


@pytest.mark.parametrize("ratio", [4.0, 0.1])
def test_split_while_held_changes_no_money(tmp_path, ratio):
    frames = make_frames()
    go(tmp_path / "a", frames, LAUNCH)
    go(tmp_path / "b", frames, LAUNCH)
    sym = fills(tmp_path / "a", LAUNCH)["joey_5k"]["state"]["positions"][0]["symbol"]
    after = split_history(frames, sym, ratio)
    for d in cal.sessions(cal.next_session(LAUNCH), date(2026, 3, 6)):
        job(tmp_path / "a", frames, at(d, 21))
        job(tmp_path / "b", after, at(d, 21))
        a, b = (fills(tmp_path / x, d)["joey_5k"] for x in "ab")
        if d == cal.next_session(LAUNCH):
            assert any(n.startswith(f"split:{sym}") for n in b["notes"])
            assert b["state"]["equity"] == pytest.approx(a["state"]["equity"], abs=1e-6)


def test_split_between_order_and_fill_rescales_the_order():
    a, d = ACCOUNTS[0], LAUNCH
    prev = cal.prev_session(d)
    df = make_frames(1)["S00"]
    ref = ledger.close_on(df, prev)
    o = {"status": "ok", "stopped": False, "prev": f"{prev}", "orders": [
        {"symbol": "S00", "side": "buy", "qty": 10, "action": "entry_long",
         "sig_date": f"{prev}", "ref_close": ref * 4}]}       # recorded before a 4:1 split
    r = ledger.settle_account(a, ledger.new_state(a), o, {"S00": df}, d)
    assert r["state"]["positions"][0]["shares"] == 40


# ---- the loss limit ----------------------------------------------------------

def test_loss_limit_closes_everything_and_stays_stopped(tmp_path):
    frames, d1 = make_frames(), date(2026, 3, 10)
    go(tmp_path, frames, d1)
    held = {p["symbol"]: p["side"]
            for p in fills(tmp_path, d1)["joey_5k"]["state"]["positions"]}
    assert len(held) >= 3
    d2 = cal.next_session(d1)
    d3 = cal.next_session(d2)
    crash = {}
    for s, f in frames.items():                  # held longs collapse, shorts jump
        f = f.copy()
        f.loc[f.index >= pd.Timestamp(d2), ["open", "high", "low", "close"]] *= (
            1.7 if held.get(s) == "short" else 0.3)
        crash[s] = f
    job(tmp_path, crash, at(d2, 21))
    after = fills(tmp_path, d2)["joey_5k"]["state"]
    assert after["equity"] <= 4000 and after["positions"]
    o = orders(tmp_path, d3)["joey_5k"]
    assert o["stopped"] and {x["action"] for x in o["orders"]} == {"stop_all"}
    assert len(o["orders"]) == len(after["positions"])
    last = date(2026, 3, 20)
    for d in cal.sessions(d3, last):
        job(tmp_path, crash, at(d, 21))
    end = fills(tmp_path, last)["joey_5k"]
    assert end["state"]["positions"] == [] and end["state"]["stopped_on"] == f"{d3}"
    assert end["status"] == "stopped" and end["fills"] == []


def test_stopped_account_stays_stopped_when_prices_recover(tmp_path):
    frames, d1 = make_frames(), date(2026, 3, 10)
    go(tmp_path, frames, d1)
    held = {p["symbol"]: p["side"]
            for p in fills(tmp_path, d1)["joey_5k"]["state"]["positions"]}
    d2 = cal.next_session(d1)
    dip = {s: f.copy() for s, f in frames.items()}         # one bad close, then back
    for s, f in dip.items():
        f.loc[pd.Timestamp(d2), ["open", "high", "low", "close"]] *= (
            1.7 if held.get(s) == "short" else 0.3)
    last = date(2026, 3, 20)
    for d in cal.sessions(d2, last):
        job(tmp_path, dip, at(d, 21))
    assert fills(tmp_path, d2)["joey_5k"]["state"]["equity"] <= 4000
    for d in cal.sessions(cal.next_session(d2), last):
        a = fills(tmp_path, d)["joey_5k"]
        assert a["state"]["equity"] > 4000 and a["status"] == "stopped"
        assert a["state"]["positions"] == []


# ---- launch record -----------------------------------------------------------

def test_launch_date_is_fixed_once_recorded(tmp_path):
    frames = make_frames()
    job(tmp_path, frames, at(cal.prev_session(LAUNCH), 21))
    with pytest.raises(SystemExit):
        daily.run(st.DirStore(tmp_path), date(2026, 3, 9), fetch=fetcher(frames),
                  clock=at(LAUNCH, 21), symbols=sorted(frames))


@pytest.mark.parametrize("bad", [date(2026, 2, 27), date(2026, 3, 7)])   # past, Saturday
def test_launch_must_be_a_future_trading_day(tmp_path, bad):
    with pytest.raises(SystemExit):
        daily.run(st.DirStore(tmp_path), bad, clock=at(LAUNCH, 12))
    assert st.DirStore(tmp_path).load() == {}


def test_nothing_before_the_launch_window(tmp_path, capsys):
    assert job(tmp_path, make_frames(), at(date(2026, 2, 20), 21)) == 0
    assert list(st.DirStore(tmp_path).load()) == [st.LAUNCH_PATH]


def test_not_launched_does_nothing(monkeypatch, capsys):
    for k in ("PAPER_LAUNCH_DATE", "PAPER_LOG_REPO", "PAPER_LOG_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    assert daily.main([]) == 0 and "not launched" in capsys.readouterr().out


# ---- public output -----------------------------------------------------------

def test_stdout_shows_no_symbols_or_money(tmp_path, capsys):
    frames = make_frames()
    go(tmp_path, frames, date(2026, 3, 4))
    out = capsys.readouterr().out
    assert "joey_5k: ok" in out and "S0" not in out and "$" not in out


def test_failures_print_no_message(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("PAPER_LAUNCH_DATE", "2026-03-02")
    monkeypatch.setattr(daily, "run", lambda *a: 1 / 0 if "secret" else 0)
    assert daily.main(["--store-dir", str(tmp_path)]) == 1
    err = capsys.readouterr().err
    assert "ZeroDivisionError" in err and "division by zero" not in err


def test_workflow_is_gated_and_read_only():
    import re
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent / ".github" / "workflows"
    text = (root / "paper_trade.yml").read_text(encoding="utf-8")
    assert "vars.PAPER_LAUNCH_DATE" in text and "timeout-minutes" in text
    assert re.search(r"permissions:\n  contents: read\n", text)
    assert "github.event_name == 'push'" in text and "APCA" not in text


# ---- GitHub store ------------------------------------------------------------

class Resp:
    def __init__(self, code, content=b""):
        self.status_code, self.content = code, content

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


def test_github_store_reads_only_ledger_files(monkeypatch):
    import io
    import tarfile
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        for name, data in (("o-r-abc/README.md", b"x"), ("o-r-abc/checks/a.json", b"{}"),
                           ("o-r-abc/ledger/launch.json", b'{"launch": "2027-01-04"}')):
            i = tarfile.TarInfo(name)
            i.size = len(data)
            t.addfile(i, io.BytesIO(data))
    monkeypatch.setattr(st.requests, "get", lambda *a, **k: Resp(200, buf.getvalue()))
    assert st.GitHubStore("o/r", "t").load() == {st.LAUNCH_PATH: {"launch": "2027-01-04"}}


def test_github_store_never_replaces_a_file(monkeypatch):
    sent = []

    def put(url, headers, json, timeout):
        sent.append(json)
        return Resp(422)
    monkeypatch.setattr(st.requests, "put", put)
    monkeypatch.setattr(st.requests, "get", lambda *a, **k: Resp(200))
    with pytest.raises(st.AlreadyExists):
        st.GitHubStore("o/r", "t").create("ledger/x.json", {})
    assert "sha" not in sent[0]
    monkeypatch.setattr(st.requests, "get", lambda *a, **k: Resp(404))
    with pytest.raises(RuntimeError):            # any other refusal is an error
        st.GitHubStore("o/r", "t").create("ledger/x.json", {})


def test_dir_store_never_replaces_a_file(tmp_path):
    s = st.DirStore(tmp_path)
    s.create(st.LAUNCH_PATH, {"a": 1})
    with pytest.raises(st.AlreadyExists):
        s.create(st.LAUNCH_PATH, {"a": 2})
    assert s.load() == {st.LAUNCH_PATH: {"a": 1}}


# ---- dashboard over a real ledger --------------------------------------------

def test_dashboard_reads_the_ledger(tmp_path):
    from paper import dashboard_data as dd
    frames = make_frames()
    last = date(2026, 3, 13)
    go(tmp_path, frames, last)
    files = json.loads(json.dumps(st.DirStore(tmp_path).load()))
    a = ACCOUNTS[0]
    v = dd.account_view(files, a)
    assert dd.launch_of(files) == LAUNCH and v["days"] == cal.sessions(LAUNCH, last)
    assert v["missed"] == [] and v["fills"] and v["trades"]
    assert dd.pending_orders(files, a)[0] == cal.next_session(last)
    assert dd.problems(files, at(last, 21)()) == []
    # at the recorded marks, live P&L plus realized is the recorded equity
    state = files[st.fills_path(last)]["accounts"][a.key]["state"]
    live = sum(p["pnl"] for p in dd.live_positions(v["positions"], {}, last))
    assert a.start_equity + state["realized"] + live == pytest.approx(state["equity"])


def test_dashboard_warns_when_the_job_stops(tmp_path):
    from paper import dashboard_data as dd
    go(tmp_path, make_frames(), LAUNCH)
    files = st.DirStore(tmp_path).load()
    d2 = cal.next_session(LAUNCH)
    assert dd.problems(files, at(d2, 12)()) == []
    d3 = cal.next_session(d2)
    assert "No orders are recorded" in dd.problems(files, at(d3, 12)())[0]
    text = " ".join(dd.problems(files, at(d3, 16)()))
    assert "not settled" in text and "a missed day" in text
    assert dd.problems({}, at(d3, 16)()) == []
