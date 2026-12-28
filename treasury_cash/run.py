"""Command line: build the forecast rows, score the held-out years, forecast the next 20 business days.

    python -m treasury_cash.run build
    python -m treasury_cash.run test
    python -m treasury_cash.run forecast

FDP_STORAGE points at the storage/ folder (default: this checkout's). Output goes to
storage/ml/treasury_cash/, outside storage/curated/ so it is never published to HuggingFace.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path

import numpy as np
import pandas as pd
from joblib import Parallel, delayed

from . import model as M
from .data import business_days, load_daily
from .features import FEATURES, pairs

STORAGE = Path(os.environ.get("FDP_STORAGE", Path(__file__).resolve().parent.parent / "storage"))
OUT = STORAGE / "ml" / "treasury_cash"


def build() -> pd.DataFrame:
    d = load_daily(str(STORAGE).replace("\\", "/"))
    OUT.mkdir(parents=True, exist_ok=True)
    d.to_parquet(OUT / "daily.parquet")
    cal = business_days(d.d.min(), d.d.max())
    off = set(cal).symmetric_difference(d.d)
    print(f"calendar vs statement days: {len(off)} mismatches {sorted(off)[:5]}")
    p = pairs(d)
    p.to_parquet(OUT / "pairs.parquet")
    print(f"{len(d):,} statement days {d.d.min():%Y-%m-%d} to {d.d.max():%Y-%m-%d}; {len(p):,} forecast rows")
    return p


def report(r: pd.DataFrame) -> None:
    pd.set_option("display.width", 160)
    print(f"\n{r.origin.nunique():,} forecast days, {len(r):,} daily forecasts, "
          f"{r.origin.min():%Y-%m-%d} to {r.origin.max():%Y-%m-%d}. $ billions.")
    print("\nMain measure: error in the projected cash-balance change, averaged over 1-20 business days")
    print(M.path_error(r).round(2).to_string())
    loss = M.origin_loss(r, M.SCORERS)
    for a, b in (("calendar", "blend"), ("calendar", "model"), ("last_year", "blend"), ("calendar_ly", "blend")):
        c = M.compare(loss, a, b)
        print(f"{b} vs {a}: {c['gain']:.2f} lower ({c['pct']:.1f}%), 95% range by month {c['lo_month']:.2f} to "
              f"{c['hi_month']:.2f}, p={c['p_month']:.3f}; Newey-West p={c['p_hac60']:.3f} (lag 60)")
    print("\nBy year (balance path)")
    print(pd.DataFrame({y: M.path_error(g) for y, g in r.groupby(r.origin.dt.year)}).T.round(1).to_string())
    print("\nDaily flow, mean absolute error by horizon")
    print(pd.DataFrame({k: M.mae(g) for k, g in r.groupby(pd.cut(r.h, [0, 1, 5, 20]), observed=True)}).T.round(2).to_string())
    for k in (5, 20):
        c = M.cumulative(r, k)
        print(f"\n{k}-day total: typical size {c.actual.abs().mean():.1f}; error "
              + ", ".join(f"{s} {(c.actual - c[s]).abs().mean():.1f}" for s in M.SCORERS))
    if "low" in r:
        inside = r.actual.between(r.low, r.high)
        print(f"\nQuantile model's daily 80% range held {100 * inside.mean():.1f}% (not used: too narrow)")


def test() -> None:
    """Walk forward over every year; the headline is scored on TEST_YEARS only. Earlier years give
    the past errors that the 80% ranges are built from."""
    p = pd.read_parquet(OUT / "pairs.parquet")
    years = [*M.DEV_YEARS, *M.TEST_YEARS]
    r = pd.concat(Parallel(n_jobs=7)(delayed(M.predict_year)(p, y, seeds=3, ranges=y in M.TEST_YEARS) for y in years))
    r.to_parquet(OUT / "walk_forward.parquet")
    report(r[r.origin.dt.year >= min(M.TEST_YEARS)])
    print("\n80% range from the previous 3 years' errors, % of outcomes inside")
    print(M.range_coverage(r, range(min(M.DEV_YEARS) + M.RANGE_YEARS, max(M.TEST_YEARS) + 1)).round(1).to_string())


def forecast() -> pd.DataFrame:
    p = pd.read_parquet(OUT / "pairs.parquet")
    last = p.origin.max()
    tr, now = p[p.y_net.notna()], p[p.origin == last].copy()
    X, Z = tr[FEATURES].astype(float), now[FEATURES].astype(float)
    gb = np.mean([M.gbm(s, "squared_error").fit(X, tr.y_net).predict(Z) for s in range(3)], axis=0)
    now["forecast"] = (0.5 * gb + 0.5 * M.Calendar(loss="squared_error").fit(tr).predict(now)) * now.unit
    now["cumulative"] = now.forecast.cumsum()
    wf = pd.read_parquet(OUT / "walk_forward.parquet")
    rng = M.error_ranges(wf[wf.origin > wf.origin.max() - pd.DateOffset(years=M.RANGE_YEARS)])
    for k, col in (("day", "forecast"), ("cum", "cumulative")):
        now[f"{col}_low"] = now[col] + now.h.map(rng[(k, 0.1)])
        now[f"{col}_high"] = now[col] + now.h.map(rng[(k, 0.9)])
    out = now[["origin", "target", "h", "forecast", "forecast_low", "forecast_high",
               "cumulative", "cumulative_low", "cumulative_high"]].round(1)
    out = out.rename(columns={"origin": "data_through", "target": "day", "h": "business_days_ahead"})
    stamp = f"{last:%Y-%m-%d}"
    (OUT / "forecasts").mkdir(parents=True, exist_ok=True)
    out.to_csv(OUT / "forecasts" / f"forecast_{stamp}.csv", index=False)   # kept, to grade later
    out.to_csv(OUT / "forecast.csv", index=False)
    print(f"Net cash flow, $bn, data through {stamp} -> {OUT / 'forecast.csv'}")
    print(out.to_string(index=False))
    return out


if __name__ == "__main__":
    a = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("step", choices=["build", "test", "forecast"])
    {"build": build, "test": test, "forecast": forecast}[a.parse_args().step]()
