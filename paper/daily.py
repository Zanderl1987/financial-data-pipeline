"""The paper-trading job (GitHub Actions). Each run does whatever is due:

1. settle every closed session not settled yet: fill its orders at the close;
2. record orders for the next session, if its cutoff has not passed.

It is safe to run any number of times: files already written are never redone.
A session whose orders were not recorded in time is a missed day; it is never
filled in afterwards. stdout is public (public repo): counts and statuses only.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import sys
import traceback
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd

from paper import sessions as cal
from paper import store as st
from paper.accounts import ACCOUNTS
from paper.data import fetch_daily_bars
from paper.decide import decide_orders
from paper.ledger import (Waiting, check_prices, close_on, new_state, rebase_positions,
                          settle_account, to_held)
from paper.strategies import STRATEGIES

HERE = Path(__file__).parent
HISTORY = timedelta(days=5 * 365)
MIN_COVERAGE = 0.9


def universe() -> list[str]:
    return [s.strip() for s in (HERE / "universe.txt").read_text().splitlines() if s.strip()]


def _sha(name: str) -> str:
    # line endings differ between Windows and the runner; the content must not
    data = (HERE / name).read_bytes().replace(b"\r\n", b"\n")
    return hashlib.sha256(data).hexdigest()


def _meta(now: datetime) -> dict:
    return {"recorded_at": now.isoformat(timespec="seconds"),
            "run_id": os.environ.get("GITHUB_RUN_ID", ""),
            "code": os.environ.get("GITHUB_SHA", "")}


def _drop_unfinished(frames: dict) -> dict:
    """Cut trailing bars without a usable close, so they count as not published."""
    out = {}
    for s, df in frames.items():
        good = (df["close"] > 0).to_numpy()
        if good.any():
            out[s] = df.iloc[:len(good) - int(good[::-1].argmax())]
    return out


def load_prices(fetch, symbols: list[str], needed: set[str], last: date) -> dict:
    """Bars through session `last`; needed symbols that failed are tried once more."""
    window = dict(start=last - HISTORY, end=last + timedelta(days=1),
                  today=last + timedelta(days=1))
    frames = fetch(symbols, **window)
    missing = sorted(needed - set(frames))
    if missing:
        frames.update(fetch(missing, **window))
    return _drop_unfinished(frames)


def _states(files: dict, last_done: date | None) -> dict:
    if last_done is None:
        return {a.key: new_state(a) for a in ACCOUNTS}
    accts = files[st.fills_path(last_done)]["accounts"]
    return {k: v["state"] for k, v in accts.items()}


def settle(states: dict, orders: dict | None, frames: dict, session: date,
           now: datetime, n_universe: int) -> dict:
    """The fills file for one session."""
    ts = pd.Timestamp(session)
    have = sum(1 for df in frames.values() if df.index[-1] >= ts)
    if have < MIN_COVERAGE * n_universe:
        raise Waiting(f"only {have}/{n_universe} prices for {session}")
    needed = {p["symbol"] for s in states.values() for p in s["positions"]}
    if orders:
        needed |= {o["symbol"] for a in orders["accounts"].values() for o in a["orders"]}
    check_prices(needed, frames, session, final=now.astimezone(cal.NY).date() > session)
    return {"session": f"{session}", **_meta(now),
            "accounts": {a.key: settle_account(
                a, states[a.key], orders and {**orders["accounts"][a.key], "prev": orders["prev"]},
                frames, session) for a in ACCOUNTS}}


def decide(states: dict, frames: dict, target: date, prev: date, now: datetime,
           n_universe: int) -> dict:
    """The orders file for `target`, from prices through `prev`."""
    out = {}
    for a in ACCOUNTS:
        s = states[a.key]
        positions, notes = rebase_positions(s["positions"], frames)
        d = decide_orders(a, STRATEGIES[a.slug], frames, to_held(positions), prev, s["equity"],
                          lambda sym: True, set(s["exited"]), n_universe,
                          stop_latched=s["stopped_on"] is not None)
        if d.status not in ("ok", "stopped"):
            raise Waiting(f"{d.status} for {prev}")
        out[a.key] = {"status": d.status, "stopped": d.stopped, "notes": notes + d.notes,
                      "orders": [{"symbol": o.symbol, "side": o.side, "qty": o.qty,
                                  "action": o.action, "sig_date": f"{o.sig_date}",
                                  "ref_close": close_on(frames.get(o.symbol), prev)}
                                 for o in d.orders]}
    return {"session": f"{target}", "prev": f"{prev}", **_meta(now), "accounts": out}


def _launch(files: dict, store, launch: date, now: datetime) -> None:
    """Write the launch record on the first run; later runs must agree with it."""
    rec = files.get(st.LAUNCH_PATH)
    if rec is not None:
        if rec["launch"] != f"{launch}":
            raise SystemExit("PAPER_LAUNCH_DATE differs from the recorded launch date")
        return
    if cal.close_of(launch) is None:
        raise SystemExit("PAPER_LAUNCH_DATE is not a trading day")
    if now > cal.cutoff(launch):
        raise SystemExit("PAPER_LAUNCH_DATE has already passed: pick a future trading day")
    store.create(st.LAUNCH_PATH, {"launch": f"{launch}", **_meta(now),
                                  "expected_ranges_sha256": _sha("expected_ranges.json"),
                                  "universe_sha256": _sha("universe.txt")})


def _report(kind: str, session: date, accounts: dict, key: str) -> None:
    for k, v in accounts.items():
        print(f"{kind} {session} {k}: {v['status']}, {len(v[key])} {key}")


def run(store, launch: date, fetch=fetch_daily_bars, clock=None, symbols=None) -> int:
    clock = clock or (lambda: datetime.now(cal.NY))
    now = clock()
    files = store.load()
    _launch(files, store, launch, now)

    last = cal.last_settleable(now)
    target = cal.order_target(now)
    if target is not None and (target < launch or st.orders_path(target) in files):
        target = None
    due = [d for d in cal.sessions(launch, last) if st.fills_path(d) not in files]
    if not due and target is None:
        print("nothing to do")
        return 0

    done = [d for d in cal.sessions(launch, last) if st.fills_path(d) in files]
    states = _states(files, done[-1] if done else None)
    symbols = symbols or universe()
    needed = {p["symbol"] for s in states.values() for p in s["positions"]}
    for d in due:
        o = files.get(st.orders_path(d))
        if o:
            needed |= {x["symbol"] for a in o["accounts"].values() for x in a["orders"]}
    frames = load_prices(fetch, symbols, needed, last)

    rc = 0
    try:
        for d in due:
            orders = files.get(st.orders_path(d))
            rec = settle(states, orders, frames, d, now, len(symbols))
            store.create(st.fills_path(d), rec)
            _report("settled", d, rec["accounts"], "fills")
            states = {k: v["state"] for k, v in rec["accounts"].items()}
            if orders is None:
                print(f"MISSED {d}: no orders were recorded in time")
                rc = 1
        if target is not None:
            rec = decide(states, frames, target, last, now, len(symbols))
            now = clock()                    # the download can take long
            if now > cal.cutoff(target):
                print(f"too late to record orders for {target}")
                return 1
            store.create(st.orders_path(target), {**rec, **_meta(now)})
            _report("orders", target, rec["accounts"], "orders")
    except Waiting as e:
        print(f"waiting: {e}")
        # an early run can wait for the next one; on the trading day itself, alert
        return 1 if target == now.astimezone(cal.NY).date() else rc
    return rc


def dry_run(store, fetch=fetch_daily_bars, clock=None, symbols=None) -> int:
    """Decide from empty accounts and record nothing. Also tests the log repo."""
    now = (clock or (lambda: datetime.now(cal.NY)))()
    if store is None:
        print("log repo: not configured")
    else:
        store.load()
        store.create(f"checks/{now:%Y%m%dT%H%M%S}.json", _meta(now))
        print("log repo: read and write OK")
    symbols = symbols or universe()
    last = cal.last_settleable(now)
    frames = load_prices(fetch, symbols, set(), last)
    print(f"prices through {last}: {len(frames)}/{len(symbols)} symbols")
    target = cal.next_session(last)
    rec = decide({a.key: new_state(a) for a in ACCOUNTS}, frames, target, last, now, len(symbols))
    _report("dry run", target, rec["accounts"], "orders")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--store-dir", help="use a local folder instead of the log repo")
    a = ap.parse_args(argv)
    repo, token = os.environ.get("PAPER_LOG_REPO"), os.environ.get("PAPER_LOG_TOKEN")
    launch = os.environ.get("PAPER_LAUNCH_DATE", "").strip()
    try:
        if a.store_dir:
            store = st.DirStore(a.store_dir)
        else:
            store = st.GitHubStore(repo, token) if repo and token else None
        if a.dry_run:
            return dry_run(store)
        if not launch:
            print("not launched: PAPER_LAUNCH_DATE is not set")
            return 0
        if store is None:
            print("PAPER_LOG_REPO / PAPER_LOG_TOKEN are not set")
            return 1
        return run(store, date.fromisoformat(launch))
    except Exception as e:
        # public log: where it failed and the error type, never the message
        at = traceback.extract_tb(e.__traceback__)[-1]
        print(f"failed: {type(e).__name__} at {Path(at.filename).name}:{at.lineno}",
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
