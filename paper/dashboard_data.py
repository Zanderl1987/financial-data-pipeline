"""Pure helpers for the Streamlit dashboard. No network, no streamlit."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path

from paper import sessions as cal
from paper import store as st
from paper.accounts import LOSS_LIMIT_USD, AccountSpec

HORIZON = 63
LIMIT_VERDICT = "HIT YOUR LOSS LIMIT"


def load_ranges(path: str | Path | None = None) -> dict:
    p = Path(path) if path else Path(__file__).with_name("expected_ranges.json")
    return json.loads(p.read_text(encoding="utf-8"))


def band_row(band: dict, day_index: int) -> tuple[float, float, float]:
    """(p5, p50, p95) at h = min(day_index, 63); day 0 uses h=1."""
    i = max(min(day_index, HORIZON), 1) - 1
    return band["p5"][i], band["p50"][i], band["p95"][i]


def account_status(day_index: int, ret: float, band: dict, stopped: bool) -> str:
    """Card status while running. `stopped` = the job's latch (a stop is on
    record), not the live distance to the limit."""
    if stopped:
        return "stopped (hit your loss limit)"
    p5, _, p95 = band_row(band, day_index)
    if ret < p5:
        return "behind"
    if ret > p95:
        return "above"
    return "on track"


def verdict(final_ret: float, band_63: tuple[float, float]) -> str:
    """Band verdict on the frozen day-63 return (loss-limit hits are judged
    first, by final_verdict)."""
    lo, hi = band_63
    if final_ret < lo:
        return "FAIL"
    if final_ret > hi:
        return "PASS (flagged: above range)"
    return "PASS"


def band_position(ret: float, lo: float, hi: float) -> str:
    if ret < lo:
        return "below range"
    if ret > hi:
        return "above range"
    return "inside range"


def equity_at(day: date, hist_t: list[date], hist_e: list[float]) -> float | None:
    pts = [(t, e) for t, e in zip(hist_t, hist_e) if t <= day]
    return max(pts, key=lambda x: x[0])[1] if pts else None


def loss_limit_hit(days: list[date], hist_t: list[date], hist_e: list[float],
                   start_equity: float, stop_dates: list[date],
                   limit: float = LOSS_LIMIT_USD) -> date | None:
    """First date the account hit its loss limit within the 63-day test:
    a close (days[:63]) with equity <= start - limit, or a recorded stop dated
    on/before day 63 (any date while day 63 is still ahead). None if neither."""
    window = days[:HORIZON]
    inwin = set(window)
    floor = start_equity - limit
    breaches = sorted(t for t, e in zip(hist_t, hist_e)
                      if t in inwin and e <= floor)
    stops = sorted(stop_dates)
    if len(days) >= HORIZON:
        stops = [s for s in stops if s <= days[HORIZON - 1]]
    cands = breaches[:1] + stops[:1]
    return min(cands) if cands else None


def final_verdict(days: list[date], hist_t: list[date], hist_e: list[float],
                  start_equity: float, band: dict,
                  stop_dates: list[date]) -> dict | None:
    """Spec 5 outcome. (a) loss limit hit by day 63 -> HIT YOUR LOSS LIMIT,
    with where the return stood against the band that day; (b) otherwise the
    frozen day-63 return against the day-63 band. Nothing after
    day 63 changes it. None while pending. `days` = settled sessions since
    launch."""
    hit = loss_limit_hit(days, hist_t, hist_e, start_equity, stop_dates)
    if hit is not None:
        h = min(sum(1 for d in days if d < hit) + 1, HORIZON)
        eq = equity_at(hit, hist_t, hist_e)
        ret = None if eq is None else (
            (eq - start_equity) / start_equity)
        p5, _, p95 = band_row(band, h)
        return {"verdict": LIMIT_VERDICT, "date": hit, "day": h, "return": ret,
                "band": (p5, p95),
                "vs_band": None if ret is None else band_position(ret, p5, p95)}
    veq = equity_at(days[HORIZON - 1], hist_t, hist_e) if len(days) >= HORIZON else None
    if veq is None:
        return None
    ret = (veq - start_equity) / start_equity
    p5, p95 = band["p5"][HORIZON - 1], band["p95"][HORIZON - 1]
    return {"verdict": verdict(ret, (p5, p95)), "date": days[HORIZON - 1],
            "day": HORIZON, "return": ret, "band": (p5, p95),
            "vs_band": band_position(ret, p5, p95)}


def describe_verdict(v: dict | None) -> str:
    if not v:
        return ""
    lo, hi = v["band"]
    ret = "return n/a" if v["return"] is None else f"{v['return']:+.2%}"
    where = f", {v['vs_band']}" if v["vs_band"] else ""
    return f"day {v['day']} ({v['date']:%Y-%m-%d}): {ret}{where} [{lo:+.2%}, {hi:+.2%}]"


def scale_band(band: dict, start_equity: float, n: int) -> dict:
    """Fraction band -> dollar band for the first n horizons."""
    return {k: [start_equity * (1 + v) for v in band[k][:n]] for k in ("p5", "p50", "p95")}


def limit_distance(start_equity: float, adj_equity: float,
                   limit: float = LOSS_LIMIT_USD) -> float:
    """Dollars of room left before the loss limit (negative = breached)."""
    return adj_equity - (start_equity - limit)


# ---- reading the ledger ------------------------------------------------------

def launch_of(files: dict) -> date | None:
    rec = files.get(st.LAUNCH_PATH)
    return date.fromisoformat(rec["launch"]) if rec else None


def settled_days(files: dict) -> list[date]:
    pre = st.fills_path("")[:-len(".json")]
    return sorted(date.fromisoformat(p[len(pre):-len(".json")])
                  for p in files if p.startswith(pre))


def account_view(files: dict, a: AccountSpec) -> dict:
    """One account's history, oldest first, from the fills files."""
    days = settled_days(files)
    recs = [files[st.fills_path(d)]["accounts"][a.key] for d in days]
    state = recs[-1]["state"] if recs else {"equity": a.start_equity, "positions": [],
                                            "stopped_on": None}
    stop = state["stopped_on"]
    return {"days": days, "equity": [r["state"]["equity"] for r in recs],
            "missed": [d for d, r in zip(days, recs) if r["status"] == "missed"],
            "positions": state["positions"],
            "stop_dates": [date.fromisoformat(stop)] if stop else [],
            "fills": [{"date": d, **f} for d, r in zip(days, recs) for f in r["fills"]],
            "trades": [t for r in recs for t in r["trades"]],
            "notes": [(d, n) for d, r in zip(days, recs) for n in r["notes"]]}


def pending_orders(files: dict, a: AccountSpec) -> tuple[date, list[dict]] | None:
    """Orders on record for a session that has not been settled yet."""
    pre = st.orders_path("")[:-len(".json")]
    paths = [p for p in files if p.startswith(pre)]
    if not paths:
        return None
    o = files[max(paths)]
    d = date.fromisoformat(o["session"])
    if st.fills_path(d) in files:
        return None
    return d, o["accounts"][a.key]["orders"]


def problems(files: dict, now: datetime) -> list[str]:
    """What is overdue: signs that the cloud job has stopped running."""
    launch = launch_of(files)
    if launch is None:
        return []
    out = []
    late = [d for d in cal.sessions(launch, cal.last_settleable(now))
            if st.fills_path(d) not in files
            and now > cal.close_of(d) + timedelta(hours=22)]
    if late:
        out.append(f"{len(late)} closed day(s) not settled, first {late[0]}. "
                   "The daily job may have stopped.")
    today = now.astimezone(cal.NY).date()
    if today >= launch and cal.close_of(today) and st.orders_path(today) not in files:
        if now > cal.cutoff(today):
            out.append(f"No orders were recorded for {today}: a missed day.")
        elif now > cal.cutoff(today) - timedelta(hours=6):
            out.append(f"No orders are recorded for {today} yet "
                       f"(deadline {cal.cutoff(today):%H:%M} New York time).")
    return out


def live_positions(positions: list[dict], last: dict[str, float], today: date) -> list[dict]:
    """Open positions at the latest price (or the last close), shorts net of
    the borrow fee so far."""
    from paper.ledger import borrow_fee, gross_pnl
    out = []
    for p in positions:
        px = last.get(p["symbol"], p["mark"])
        out.append({"symbol": p["symbol"], "side": p["side"], "shares": p["shares"],
                    "opened": p["entry_date"], "entry": p["entry_price"], "last": px,
                    "pnl": gross_pnl(p, px) - borrow_fee(p, today)})
    return out
