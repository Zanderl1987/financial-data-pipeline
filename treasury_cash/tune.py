"""Which changes improve the forecast, chosen without looking at the year being scored.

Every candidate is walked forward over 2014-2026 (each year trained only on what was public before
it). Each year Y, the candidate with the lowest balance-path error over Y-6..Y-1 is picked, and only
that pick is scored in Y. The main question, fixed before running: does the picked forecast beat the
calendar model over 2022-2026? Tested by resampling whole months and quarters and with Newey-West
p-values; 5% two-sided. Everything else printed is secondary.

    python -m treasury_cash.tune
"""
from __future__ import annotations

import numpy as np
import pandas as pd
from joblib import Parallel, delayed

from . import model as M
from .features import EXTRA, FEATURES
from .run import OUT

YEARS = range(2014, 2027)
LOOKBACK = 6
PANDEMIC = (pd.Timestamp("2020-03-01"), pd.Timestamp("2021-12-31"))

CANDIDATES = {
    "base": {},
    "calendar_inputs": {"features": FEATURES + EXTRA},
    "average_with_calendar": {"mode": "average"},
    "boost_on_calendar": {"mode": "residual"},
    "recent_years_weighted": {"weight": "recent"},
    "pandemic_down_weighted": {"weight": "pandemic"},
    "deposits_withdrawals_apart": {"mode": "split"},
    "slower_learning": {"kw": dict(learning_rate=0.03, max_iter=800)},
    "smaller_trees": {"kw": dict(max_leaf_nodes=15, min_samples_leaf=100)},
}


def _weights(tr: pd.DataFrame, start: pd.Timestamp, how: str | None):
    if how == "recent":                       # half the weight every 3 years back
        return 0.5 ** ((start - tr.target).dt.days / 365.25 / 3)
    if how == "pandemic":
        return np.where(tr.target.between(*PANDEMIC), 0.2, 1.0)
    return None


def run_one(p: pd.DataFrame, name: str, year: int) -> pd.DataFrame:
    c = CANDIDATES.get(name, {})
    tr, te = M.split(p, year)
    out = te[["origin", "target", "h", "unit", "y_net"]].copy()
    if name == "calendar":
        out["pred"] = M.Calendar(loss="squared_error").fit(tr).predict(te)
    else:
        f, kw = c.get("features", FEATURES), c.get("kw", {})
        X, Z = tr[f].astype(float), te[f].astype(float)
        w = _weights(tr, pd.Timestamp(f"{year}-01-01"), c.get("weight"))
        fit = lambda y: M.gbm(0, "squared_error", **kw).fit(X, y, sample_weight=w).predict(Z)
        mode = c.get("mode")
        if mode == "split":
            out["pred"] = fit(tr.y_dep) - fit(tr.y_wd)
        elif mode in ("average", "residual"):
            cal = M.Calendar(loss="squared_error").fit(tr)
            base = cal.predict(te)
            out["pred"] = (0.5 * fit(tr.y_net) + 0.5 * base if mode == "average"
                           else base + fit(tr.y_net - cal.predict(tr)))
        else:
            out["pred"] = fit(tr.y_net)
    out["actual"], out["pred"] = out.y_net * out.unit, out.pred * out.unit
    return out.assign(candidate=name).drop(columns=["y_net"])


def nested(loss: pd.DataFrame, names: list[str]) -> tuple[pd.Series, dict]:
    """Per forecast day, the error of the candidate picked on the previous LOOKBACK years."""
    yr = loss.index.year
    picked, choice = [], {}
    for y in sorted(set(yr)):
        past = loss[(yr >= y - LOOKBACK) & (yr < y)]
        if past.empty:
            continue
        best = past[names].mean().idxmin()
        choice[y] = best
        picked.append(loss.loc[yr == y, best])
    return pd.concat(picked), choice


def fmt(r: dict) -> str:
    return (f"{r['gain']:.2f} lower ({r['pct']:.1f}%), 95% range by month {r['lo_month']:.2f} to {r['hi_month']:.2f} "
            f"(p={r['p_month']:.3f}), by quarter {r['lo_quarter']:.2f} to {r['hi_quarter']:.2f} (p={r['p_quarter']:.3f}); "
            f"Newey-West p={r['p_hac20']:.3f} (lag 20), {r['p_hac60']:.3f} (lag 60); {r['days']} days")


def main() -> None:
    p = pd.read_parquet(OUT / "pairs.parquet")
    names = list(CANDIDATES)
    jobs = [(n, y) for n in ["calendar", *names] for y in YEARS]
    preds = pd.concat(Parallel(n_jobs=8)(delayed(run_one)(p, n, y) for n, y in jobs))
    (OUT / "tune").mkdir(parents=True, exist_ok=True)
    preds.to_parquet(OUT / "tune" / "predictions.parquet")
    wide = preds.pivot_table(index=["origin", "h"], columns="candidate", values="pred").reset_index()
    act = preds[preds.candidate == "calendar"][["origin", "h", "actual"]]
    wide = wide.merge(act, on=["origin", "h"])
    loss = M.origin_loss(wide, ["calendar", *names])
    loss["picked"], choice = nested(loss, names)
    test = loss[loss.index.year >= 2022]
    print("Picked each year (best on the previous 6 years):", choice)
    print("\nMAIN: picked forecast vs calendar model, balance-path error, 2022-2026")
    print(f"  calendar {test.calendar.mean():.2f}, picked {test.picked.mean():.2f}: {fmt(M.compare(test, 'calendar', 'picked'))}")
    print("\nSecondary (not corrected for the number of comparisons):")
    print(f"  base vs calendar, 2022-2026:   {fmt(M.compare(test, 'calendar', 'base'))}")
    print(f"  picked vs base, 2022-2026:     {fmt(M.compare(test, 'base', 'picked'))}")
    later = loss[loss.index.year >= 2017].dropna()
    print(f"  picked vs calendar, 2017-2026: {fmt(M.compare(later, 'calendar', 'picked'))}")
    print("\nEvery candidate, 2022-2026 (looked at after the pick, for information only):")
    t = test[["calendar", *names]].mean().to_frame("error")
    t["vs_calendar_%"] = 100 * (1 - t.error / test.calendar.mean())
    t["by_year"] = [test[c].groupby(test.index.year).mean().round(1).tolist() for c in t.index]
    print(t.round(2).to_string())
    print("\nEvery candidate, 2014-2021:")
    print(loss[loss.index.year < 2022][["calendar", *names]].mean().round(2).to_string())


if __name__ == "__main__":
    main()
