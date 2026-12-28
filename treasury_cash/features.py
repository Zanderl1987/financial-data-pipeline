"""Forecast inputs. A forecast is made at the close of origin day t (its statement is published the
next business day) for each of the next H business days. Inputs use only statement days <= t and the
calendar, which is known in advance."""
from __future__ import annotations

import numpy as np
import pandas as pd

from .data import business_days

H = 20          # business days ahead
SCALE_DAYS = 250


def _prior_bd(days: pd.DatetimeIndex, target: pd.Series) -> pd.Series:
    """Last business day on or before each target date (payments due on a non-business day move earlier)."""
    i = days.searchsorted(target, side="right") - 1
    return pd.Series(days[np.clip(i, 0, None)], index=target.index)


def _next_bd(days: pd.DatetimeIndex, target: pd.Series) -> pd.Series:
    """First business day on or after each date (tax deadlines on a non-business day move later)."""
    i = days.searchsorted(target, side="left")
    return pd.Series(days[np.clip(i, None, len(days) - 1)], index=target.index)


def calendar(start, end) -> pd.DataFrame:
    """Calendar facts for every business day between start and end."""
    days = business_days(pd.Timestamp(start) - pd.DateOffset(months=2), pd.Timestamp(end) + pd.DateOffset(months=2))
    c = pd.DataFrame({"d": days})
    ym = c.d.dt.to_period("M")
    c["dow"], c["mo"], c["dom"] = c.d.dt.dayofweek, c.d.dt.month, c.d.dt.day
    c["bdom"] = c.groupby(ym).cumcount() + 1
    c["bdom_rev"] = c.groupby(ym).d.transform("size") - c.bdom + 1
    months = pd.period_range(ym.min(), ym.max() + 1, freq="M").to_timestamp()
    m = pd.Series(months)
    flags = {
        # benefit and pay dates: 1st (SSI, VA, military, Medicare Advantage) and 3rd (older SSA
        # beneficiaries) move to the prior business day; SSA's 2nd/3rd/4th Wednesdays likewise
        "pay1": _prior_bd(days, m),
        "pay3": _prior_bd(days, m + pd.Timedelta(days=2)),
    }
    for k in (2, 3, 4):
        first_wed = m + pd.to_timedelta((2 - m.dt.dayofweek) % 7, unit="D")
        flags[f"wed{k}"] = _prior_bd(days, first_wed + pd.Timedelta(weeks=k - 1))
    for name, dates in flags.items():
        c[name] = c.d.isin(set(dates)).astype(int)
    # tax deadlines (15th) move to the next business day; receipts land on and after them
    due = m + pd.Timedelta(days=14)
    tax = pd.DataFrame({"due": _next_bd(days, due), "mo": m.dt.month})
    for name, mos in {"tax_est": (1, 4, 6, 9), "tax_corp": (3, 4, 6, 9, 10, 12), "tax_apr": (4,)}.items():
        dd = tax[tax.mo.isin(mos)].due.sort_values().to_numpy()
        i = np.searchsorted(dd, c.d.to_numpy(), side="right") - 1
        since = (c.d.to_numpy() - dd[np.clip(i, 0, None)]).astype("timedelta64[D]").astype(float)
        c[name] = np.where((i >= 0) & (since <= 10), since, -1)   # calendar days since the deadline
    c["fye"] = ((c.mo == 9) & (c.bdom_rev == 1)).astype(int)
    c["gap_prev"] = c.d.diff().dt.days          # calendar days since the last business day
    c["gap_next"] = -c.d.diff(-1).dt.days       # and until the next one
    c["qe"] = (c.mo.isin([3, 6, 9, 12]) & (c.bdom_rev == 1)).astype(int)
    return c[(c.d >= pd.Timestamp(start)) & (c.d <= pd.Timestamp(end))].reset_index(drop=True)


CAL = ["dow", "mo", "dom", "bdom", "bdom_rev", "pay1", "pay3", "wed2", "wed3", "wed4",
       "tax_est", "tax_corp", "tax_apr", "fye"]
HIST = ["ly_bd", "ly_rev", "ly2_bd", "ly_dep", "ly_wd", "lm_bd", "lm_dep", "lm_wd",
        "r20_dep", "r20_wd", "r20_net", "growth"]
TRAIL = ["r20_dep", "r20_wd", "r20_net", "growth"]
FEATURES = ["h"] + CAL + HIST
DUMMY_COLS = ["dow", "mo", "bdom", "bdom_rev", "dom"]   # categories, for models that need them one-hot
EXTRA = ["gap_prev", "gap_next", "qe"]          # tried in tune.py, not in the base model


def history(daily: pd.DataFrame) -> pd.DataFrame:
    """Per statement day: flows divided by the average daily deposits of the 250 days BEFORE it,
    so years of different size compare, plus that unit and the trailing averages as of the day."""
    d = daily.sort_values("d").reset_index(drop=True).copy()
    d["unit"] = d.dep.shift(1).rolling(SCALE_DAYS, min_periods=120).mean()
    for c in ("dep", "wd", "net"):
        d[f"z_{c}"] = d[c] / d.unit
    unit_close = d.dep.rolling(SCALE_DAYS, min_periods=120).mean()   # known at the close of the day
    for c in ("dep", "wd", "net"):
        d[f"r20_{c}"] = d[c].rolling(20).mean() / unit_close
    d["growth"] = np.log(unit_close / unit_close.shift(SCALE_DAYS))
    d["unit_close"] = unit_close
    return d


def pairs(daily: pd.DataFrame, origins=None, horizon: int = H, end=None) -> pd.DataFrame:
    """One row per (origin day, target business day). Target columns y_* are NaN when not yet known."""
    hd = history(daily)
    end = end or hd.d.max() + pd.Timedelta(days=45)
    cal = calendar(hd.d.min(), end)
    cal = cal.merge(hd[["d", "z_net", "z_dep", "z_wd", "net", "dep", "wd"]], on="d", how="left")
    ym = cal.d.dt.year * 12 + cal.d.dt.month
    key = lambda shift, col: cal.assign(k=ym + shift).set_index(["k", col])
    # the same business day of the month last year / two years ago / last month
    look = {}
    for name, shift, col, val in (("ly_bd", 12, "bdom", "z_net"), ("ly_rev", 12, "bdom_rev", "z_net"),
                                  ("ly2_bd", 24, "bdom", "z_net"), ("ly_dep", 12, "bdom", "z_dep"),
                                  ("ly_wd", 12, "bdom", "z_wd"), ("lm_bd", 1, "bdom", "z_net"),
                                  ("lm_dep", 1, "bdom", "z_dep"), ("lm_wd", 1, "bdom", "z_wd")):
        src = key(shift, col)
        idx = pd.MultiIndex.from_arrays([ym, cal[col]])
        look[name] = src[val].reindex(idx).to_numpy()
        look[name + "_d"] = src["d"].reindex(idx).to_numpy()
    o = hd[hd.unit_close.notna()] if origins is None else hd[hd.d.isin(origins)]
    pos = cal.d.searchsorted(o.d.to_numpy(), side="right")
    rows = []
    for h in range(1, horizon + 1):
        j = pos + h - 1
        ok = j < len(cal)
        r = o[ok][["d", "unit_close", *TRAIL]].rename(
            columns={"d": "origin", "unit_close": "unit"}).reset_index(drop=True)
        jj = j[ok]
        r["h"] = h
        r = pd.concat([r, cal.iloc[jj][["d"] + CAL + EXTRA + ["net", "dep", "wd"]].reset_index(drop=True)], axis=1)
        for name in ("ly_bd", "ly_rev", "ly2_bd", "ly_dep", "ly_wd", "lm_bd", "lm_dep", "lm_wd"):
            v, when = look[name][jj], look[name + "_d"][jj]
            r[name] = np.where(pd.to_datetime(when) <= r.origin.to_numpy(), v, np.nan)   # only if already public
        rows.append(r)
    p = pd.concat(rows, ignore_index=True)
    for c in ("net", "dep", "wd"):
        p[f"y_{c}"] = p[c] / p.unit
    return p.drop(columns=["net", "dep", "wd"]).rename(columns={"d": "target"})
