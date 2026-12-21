"""Baselines, the gradient-boosted model and walk-forward scoring.

All models are fitted for absolute error, the measure they are scored on, and on flows divided by
the average daily deposits of the year before the forecast (`unit`), so a $10bn day in 2012 and
in 2025 are compared fairly. Errors are reported back in $ billions.
"""
from __future__ import annotations

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingRegressor
from scipy.stats import norm
from sklearn.linear_model import QuantileRegressor, Ridge

from .features import CAL, FEATURES, HIST

DEV_YEARS = range(2014, 2022)
TEST_YEARS = range(2022, 2027)
GBM = dict(max_iter=400, learning_rate=0.05, min_samples_leaf=40, l2_regularization=1.0)
CAL_YEARS = 6
DUMMIES = ["dow", "mo", "dom", "bdom", "bdom_rev", "tax_est", "tax_corp", "tax_apr"]
FLAGS = ["pay1", "pay3", "wed2", "wed3", "wed4", "fye"]


def split(p: pd.DataFrame, year: int):
    """Train on targets whose statement was out before 1 January (published the next business
    day, so the last target allowed is two business days before); test on origins in the year."""
    start = pd.Timestamp(f"{year}-01-01")
    known = p[p.y_net.notna()]
    tr = known[known.target < start - pd.tseries.offsets.BDay(1)]
    te = known[(known.origin >= start) & (known.origin < start + pd.DateOffset(years=1))]
    return tr, te


def _design(p: pd.DataFrame, cols: list[str], levels: dict | None = None, hist: bool = False):
    levels = levels or {c: sorted(p[c].unique()) for c in cols}
    parts = [np.column_stack([(p[c].to_numpy() == v) for v in levels[c][1:]]) for c in cols]
    parts.append(p[FLAGS].to_numpy())
    if hist:
        for c in ("ly_bd", "ly_rev", "ly2_bd", "lm_bd"):
            parts += [p[c].fillna(0).clip(-15, 15).to_numpy()[:, None], p[c].isna().to_numpy()[:, None]]
    return np.column_stack(parts).astype(float), levels


class Calendar:
    """Median (absolute-error) regression of the day's flow on calendar dummies, last 6 years.
    With hist=True it also sees last year's and last month's flow on the matching day."""

    def __init__(self, hist: bool = False, loss: str = "absolute_error"):
        self.hist, self.loss = hist, loss

    def fit(self, tr: pd.DataFrame):
        one = tr[tr.h == (1 if not self.hist else tr.h)]            # each day once for the pure calendar
        one = one[one.target >= one.target.max() - pd.DateOffset(years=CAL_YEARS)]
        if self.hist:
            one = one.sample(min(len(one), 12000), random_state=0)
        X, self.levels = _design(one, DUMMIES, hist=self.hist)
        self.m = (QuantileRegressor(quantile=0.5, alpha=1e-4, solver="highs") if self.loss == "absolute_error"
                  else Ridge(alpha=1.0)).fit(X, one.y_net)
        return self

    def predict(self, p):
        return self.m.predict(_design(p, DUMMIES, self.levels, self.hist)[0])


def gbm(seed=0, loss="absolute_error", **kw):
    return HistGradientBoostingRegressor(loss=loss, random_state=seed, early_stopping=False, **{**GBM, **kw})


def predict_year(p: pd.DataFrame, year: int, seeds: int = 1, ranges: bool = False, split_flows: bool = False,
                 loss: str = "squared_error", **kw):
    tr, te = split(p, year)
    out = te[["origin", "target", "h", "unit", "y_net"]].copy()
    out["zero"] = 0.0
    out["last_year"] = te.ly_bd.fillna(te.ly_rev).fillna(0).to_numpy()
    out["calendar"] = Calendar(loss=loss).fit(tr).predict(te)
    out["calendar_ly"] = Calendar(hist=True, loss=loss).fit(tr).predict(te)
    X, Z = tr[FEATURES].astype(float), te[FEATURES].astype(float)
    if split_flows:
        f = lambda y: np.mean([gbm(s, loss, **kw).fit(X, tr[y]).predict(Z) for s in range(seeds)], axis=0)
        out["model"] = f("y_dep") - f("y_wd")
    else:
        out["model"] = np.mean([gbm(s, loss, **kw).fit(X, tr.y_net).predict(Z) for s in range(seeds)], axis=0)
    out["blend"] = 0.5 * out.model + 0.5 * out.calendar        # the published forecast (see tune.py)
    if ranges:
        for q, c in ((0.1, "low"), (0.9, "high")):
            out[c] = gbm(0, "quantile", quantile=q, **kw).fit(X, tr.y_net).predict(Z)
    cols = [c for c in out if c in SCORERS + ("low", "high")] + ["y_net"]
    out[cols] = out[cols].mul(out.unit, axis=0)            # back to $ billions
    return out.rename(columns={"y_net": "actual"})


SCORERS = ("zero", "last_year", "calendar", "calendar_ly", "model", "blend")


def path_error(p: pd.DataFrame, cols=SCORERS) -> pd.Series:
    """Main measure: error in the projected change of the cash balance, averaged over horizons 1-20.
    For each origin, the cumulative flow to day h is compared with the forecast cumulative flow."""
    q = p.sort_values(["origin", "h"])
    full = q.groupby("origin").h.transform("size") == q.h.max()
    q = q[full]
    cum = q.groupby("origin")[["actual", *cols]].cumsum()
    return pd.Series({c: (cum.actual - cum[c]).abs().mean() for c in cols})


def mae(p: pd.DataFrame, cols=SCORERS) -> pd.Series:
    return pd.Series({c: (p.actual - p[c]).abs().mean() for c in cols})


def cumulative(p: pd.DataFrame, days: int, cols=SCORERS) -> pd.DataFrame:
    """Total over the next `days` business days from each origin (complete windows only)."""
    w = p[p.h <= days].groupby("origin")
    s = w[["actual", *cols]].sum()
    return s[w.size() == days]


def gain_interval(p: pd.DataFrame, against: str, n: int = 1000, seed: int = 0):
    """Balance-path error removed vs a baseline ($bn), with a 95% range from resampling whole months."""
    q = p.sort_values(["origin", "h"])
    q = q[q.groupby("origin").h.transform("size") == q.h.max()]
    cum = q.groupby("origin")[["actual", against, "model"]].cumsum()
    diff = (cum.actual - cum[against]).abs() - (cum.actual - cum.model).abs()
    g = diff.groupby(q.origin.dt.to_period("M")).agg(["sum", "size"]).to_numpy()
    i = np.random.default_rng(seed).integers(0, len(g), (n, len(g)))
    boot = g[i, 0].sum(1) / g[i, 1].sum(1)
    return float(diff.mean()), *map(float, np.percentile(boot, [2.5, 97.5]))


RANGE_YEARS = 3


def with_cumulative(p: pd.DataFrame, col: str = "blend") -> pd.DataFrame:
    """Complete 20-day windows only, with the running totals of actual and forecast."""
    q = p.sort_values(["origin", "h"])
    q = q[q.groupby("origin").h.transform("size") == q.h.max()].copy()
    q["cum_actual"] = q.groupby("origin").actual.cumsum()
    q["cum_model"] = q.groupby("origin")[col].cumsum()
    q["fc"] = q[col]
    return q


def error_ranges(past: pd.DataFrame, col: str = "blend") -> pd.DataFrame:
    """10th and 90th percentile of past forecast errors by horizon, for the day and the running total.
    The quantile model's own 80% range held only 57% of 2022-2026 days, so ranges come from errors."""
    q = with_cumulative(past, col)
    e = pd.DataFrame({"h": q.h, "day": q.actual - q.fc, "cum": q.cum_actual - q.cum_model})
    return e.groupby("h").quantile([0.1, 0.9]).unstack()


def range_coverage(p: pd.DataFrame, years, col: str = "blend") -> pd.DataFrame:
    """Share of outcomes inside the 80% range built from the previous RANGE_YEARS years' errors."""
    q = with_cumulative(p, col)
    out = {}
    for y in years:
        past = p[(p.origin.dt.year >= y - RANGE_YEARS) & (p.origin.dt.year < y)]
        cur = q[q.origin.dt.year == y]
        if past.empty or cur.empty:
            continue
        r = error_ranges(past, col)
        inside = lambda k, a, m: (cur[a] - cur[m]).between(cur.h.map(r[(k, 0.1)]), cur.h.map(r[(k, 0.9)]))
        out[y] = {"day": 100 * inside("day", "actual", "fc").mean(),
                  "running total": 100 * inside("cum", "cum_actual", "cum_model").mean()}
    return pd.DataFrame(out).T


def origin_loss(p: pd.DataFrame, cols) -> pd.DataFrame:
    """Per forecast day: balance-path error averaged over horizons 1-20 (complete windows only)."""
    q = p.sort_values(["origin", "h"])
    q = q[q.groupby("origin").h.transform("size") == q.h.max()]
    cum = q.groupby("origin")[["actual", *cols]].cumsum()
    err = cum[list(cols)].sub(cum.actual, axis=0).abs()
    return err.groupby(q.origin.to_numpy()).mean()


def hac_test(d: np.ndarray, lag: int) -> tuple[float, float]:
    """Mean of a loss difference, with a Newey-West variance (Bartlett weights): consecutive forecast
    days share most of their 20-day windows, so their errors are far from independent."""
    d = np.asarray(d, float)
    n, e = len(d), d - d.mean()
    v = e @ e / n
    for k in range(1, lag + 1):
        v += 2 * (1 - k / (lag + 1)) * (e[k:] @ e[:-k]) / n
    t = d.mean() / np.sqrt(v / n)
    return float(t), float(2 * norm.sf(abs(t)))


def compare(loss: pd.DataFrame, a: str, b: str, n: int = 2000, seed: int = 0) -> dict:
    """How much lower b's error is than a's, with a 95% range from resampling whole months
    (and whole quarters) and Newey-West p-values at several lags."""
    d = (loss[a] - loss[b]).sort_index()
    out = {"gain": d.mean(), "pct": 100 * d.mean() / loss[a].mean(), "days": len(d)}
    rng = np.random.default_rng(seed)
    for name, per in (("month", "M"), ("quarter", "Q")):
        g = d.groupby(d.index.to_period(per)).agg(["sum", "size"]).to_numpy()
        i = rng.integers(0, len(g), (n, len(g)))
        boot = g[i, 0].sum(1) / g[i, 1].sum(1)
        out[f"lo_{name}"], out[f"hi_{name}"] = np.percentile(boot, [2.5, 97.5])
        out[f"p_{name}"] = float(min(1, 2 * min((boot <= 0).mean(), (boot >= 0).mean())))
    for lag in (20, 60):
        out[f"t_hac{lag}"], out[f"p_hac{lag}"] = hac_test(d.to_numpy(), lag)
    return out
