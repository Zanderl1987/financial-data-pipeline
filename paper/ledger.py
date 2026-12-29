"""Our own scorekeeping: fill recorded orders at the official close, charge the
backtest's costs, and carry each account forward one session at a time.

The money rules are those of paper/sim.py, which the expected ranges were built
with: a fill is at the session's close, both sides' costs are booked at the exit,
and a short accrues the borrow fee per calendar day. tests/test_paper_ledger.py
holds the two to the same trades and the same daily equity.

An account's state is plain JSON, so it is stored as is.
"""
from __future__ import annotations

import math
from datetime import date

import numpy as np
import pandas as pd

from paper.accounts import BORROW_FEE_BPS_YR, COMMISSION_BPS, SLOT_USD, AccountSpec
from paper.decide import Held

# yfinance rewrites a stock's whole history when it splits. A recorded price that
# differs from today's version of the same bar by more than this is a split.
SPLIT_TOL = 0.02


class Waiting(Exception):
    """The prices needed are not published yet; a later run should try again."""


def new_state(acct: AccountSpec) -> dict:
    return {"equity": acct.start_equity, "realized": 0.0, "positions": [],
            "exited": [], "stopped_on": None}


def close_on(df: pd.DataFrame | None, d) -> float | None:
    if df is None:
        return None
    i = df.index.get_indexer([pd.Timestamp(d)])[0]
    if i < 0:
        return None
    px = float(df["close"].iloc[i])
    return px if math.isfinite(px) and px > 0 else None


def _split_factor(recorded: float, df, d) -> float:
    """Shares now per share then (2.0 after a 2:1 split); 1.0 if no split."""
    now = close_on(df, d)
    if now is None or abs(recorded / now - 1) <= SPLIT_TOL:
        return 1.0
    return recorded / now


def rebase_positions(positions: list[dict], frames: dict) -> tuple[list[dict], list[str]]:
    """Positions restated on today's price basis; their dollar value is unchanged."""
    out, notes = [], []
    for p in positions:
        p = dict(p)
        f = _split_factor(p["entry_price"], frames.get(p["symbol"]), p["entry_date"])
        if f != 1.0:
            p.update(shares=p["shares"] * f, entry_price=p["entry_price"] / f,
                     mark=p["mark"] / f)
            notes.append(f"split:{p['symbol']}:{f:.4g}")
        out.append(p)
    return out, notes


def to_held(positions: list[dict]) -> list[Held]:
    return [Held(p["symbol"], p["side"], max(round(p["shares"]), 1), p["entry_price"],
                 date.fromisoformat(p["sig_date"]), date.fromisoformat(p["entry_date"]))
            for p in positions]


def cost_rate(df: pd.DataFrame, session: date) -> float:
    """One side's cost as a fraction: commission + the backtest's market impact."""
    import event_backtest as eb
    from evaluation.trades import _compute_adv_impact_arrays
    d = df.loc[:pd.Timestamp(session)]
    vol = d["volume"].astype(float) if "volume" in d else pd.Series(0.0, index=d.index)
    imp, _ = _compute_adv_impact_arrays(d["close"].astype(float), vol, SLOT_USD,
                                        eb.ADV_SQRT_LAW_K, len(d))
    return COMMISSION_BPS / 1e4 + float(np.nan_to_num(imp[-1], nan=0.0, posinf=0.0, neginf=0.0))


def borrow_fee(p: dict, session: date) -> float:
    if p["side"] != "short":
        return 0.0
    days = (session - date.fromisoformat(p["entry_date"])).days
    return p["shares"] * p["entry_price"] * BORROW_FEE_BPS_YR / 1e4 * days / 365.0


def gross_pnl(p: dict, px: float) -> float:
    return (1 if p["side"] == "long" else -1) * p["shares"] * (px - p["entry_price"])


def check_prices(symbols: set[str], frames: dict, session: date, final: bool) -> None:
    """Raise Waiting while a needed symbol's bar may still arrive. `final`: stop
    waiting (the market day is over everywhere); what is missing did not trade."""
    if final:
        return
    late = [s for s in symbols if close_on(frames.get(s), session) is None and (
        frames.get(s) is None or frames[s].index[-1] < pd.Timestamp(session))]
    if late:
        raise Waiting(f"{len(late)} needed prices missing for {session}")


def settle_account(acct: AccountSpec, state: dict, orders: dict | None, frames: dict,
                   session: date) -> dict:
    """One account's record for `session`. `orders`: its part of that session's
    orders file, or None if nothing was recorded in time (a missed day)."""
    positions, notes = rebase_positions(state["positions"], frames)
    by_sym = {p["symbol"]: p for p in positions}
    realized, stopped_on = state["realized"], state["stopped_on"]
    fills, trades, exited = [], [], []
    todo = orders["orders"] if orders else []

    for o in sorted(todo, key=lambda o: o["action"].startswith("entry")):   # exits first
        sym, px = o["symbol"], close_on(frames.get(o["symbol"]), session)
        if px is None:
            notes.append(f"no_price:{sym}")          # order lapses; exits are retried
            continue
        entry = o["action"].startswith("entry")
        if entry:
            qty = round(o["qty"] * _split_factor(o["ref_close"], frames[sym], orders["prev"]))
            if qty < 1 or sym in by_sym:
                notes.append(f"entry_lapsed:{sym}")
                continue
        else:
            p = by_sym.pop(sym, None)
            if p is None:
                notes.append(f"nothing_to_close:{sym}")
                continue
            qty = p["shares"]
        cost = qty * px * cost_rate(frames[sym], session)
        fills.append({"symbol": sym, "action": o["action"], "side": o["side"],
                      "qty": qty, "price": px, "cost_usd": cost})
        if entry:
            by_sym[sym] = {"symbol": sym, "side": "long" if o["side"] == "buy" else "short",
                           "shares": qty, "entry_price": px, "sig_date": o["sig_date"],
                           "entry_date": f"{session}", "entry_cost": cost, "mark": px}
            continue
        gross, fee = gross_pnl(p, px), borrow_fee(p, session)
        net = gross - p["entry_cost"] - cost - fee
        realized += net
        exited.append(sym)
        trades.append({"symbol": sym, "side": p["side"], "shares": qty,
                       "sig_date": p["sig_date"], "entry_date": p["entry_date"],
                       "entry_price": p["entry_price"], "exit_date": f"{session}",
                       "exit_price": px, "gross_pnl": gross,
                       "cost_usd": p["entry_cost"] + cost, "borrow_usd": fee, "net_pnl": net})

    equity = acct.start_equity + realized
    for p in by_sym.values():
        px = close_on(frames.get(p["symbol"]), session)
        if px is None:
            notes.append(f"old_price:{p['symbol']}")
        else:
            p["mark"] = px
        equity += gross_pnl(p, p["mark"]) - borrow_fee(p, session)

    if orders and orders["stopped"] and stopped_on is None:
        stopped_on = f"{session}"
    return {"status": orders["status"] if orders else "missed", "notes": notes,
            "fills": fills, "trades": trades,
            "state": {"equity": equity, "realized": realized,
                      "positions": [by_sym[s] for s in sorted(by_sym)],
                      "exited": sorted(exited), "stopped_on": stopped_on}}
