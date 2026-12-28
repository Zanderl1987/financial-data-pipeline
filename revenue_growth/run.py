"""Command line: build the panel, score the held-out years, forecast the next quarter.

    python -m revenue_growth.run build
    python -m revenue_growth.run test
    python -m revenue_growth.run forecast

FDP_STORAGE points at the storage/ folder (default: this checkout's). Output goes to
storage/ml/revenue_growth/, outside storage/curated/ so it is never published to HuggingFace.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path

import numpy as np
import pandas as pd
from joblib import Parallel, delayed

from . import model as M
from .panel import FEATURES, MAX_LAG, build_panel, load_facts

STORAGE = Path(os.environ.get("FDP_STORAGE", Path(__file__).resolve().parent.parent / "storage"))
OUT = STORAGE / "ml" / "revenue_growth"


def build() -> pd.DataFrame:
    d = build_panel(load_facts(str(STORAGE)))
    OUT.mkdir(parents=True, exist_ok=True)
    d.to_parquet(OUT / "panel.parquet")
    e = d[d.eligible]
    print(f"{len(e):,} forecastable company-quarters, {e.cik.nunique():,} companies, "
          f"filed {e.fd.min():%Y-%m-%d} to {e.fd.max():%Y-%m-%d}")
    return d


def report(p: pd.DataFrame) -> None:
    pd.set_option("display.width", 160)
    print(f"\n{len(p):,} forecasts, {p.cik.nunique():,} companies. Mean absolute error, points of log growth")
    print(M.mae(p).round(2).to_string())
    for b in ("line", "linear"):
        g, lo, hi = M.gain_interval(p, b)
        print(f"model vs {b}: {g:.2f} points less error (95% range {lo:.2f} to {hi:.2f}), "
              f"{100 * g / M.mae(p)[b]:.1f}% lower")
    groups = {
        "filing year": p.fd.dt.year,
        "company size (quarterly revenue)": pd.cut(p.value, [0, 5e7, 2.5e8, 1e9, np.inf],
                                                   labels=["<$50M", "$50-250M", "$250M-1B", ">$1B"]),
        "fourth quarters": np.where((p.derived == 1) | (p.y_derived == 1), "involves a calculated Q4", "both as stated"),
        "type": np.where(p.bank == 1, "bank-style revenue", "other"),
    }
    for name, key in groups.items():
        t = pd.DataFrame({k: M.mae(x) for k, x in p.groupby(key, observed=True)}).T.round(2)
        print(f"\nby {name}\n{t.assign(n=p.groupby(key, observed=True).size()).to_string()}")
    if "low" in p:
        print(f"\n80% range held the outcome {100 * p.y.between(p.low, p.high).mean():.1f}% of the time; "
              f"by year {(100 * p.y.between(p.low, p.high)).groupby(p.fd.dt.year).mean().round(1).to_dict()}")


def test() -> None:
    d = pd.read_parquet(OUT / "panel.parquet")
    p = pd.concat(Parallel(n_jobs=3)(delayed(M.predict_year)(d, y, seeds=3, ranges=True) for y in M.TEST_YEARS))
    p.to_parquet(OUT / "test_predictions.parquet")
    report(p)


def forecast() -> pd.DataFrame:
    d = pd.read_parquet(OUT / "panel.parquet")
    tr = d[d.eligible & d.y.notna()]
    now = d[d.eligible].sort_values("pe").drop_duplicates("cik", keep="last")
    now = now[now.y.isna() & ((d.fd.max() - now.fd).dt.days <= MAX_LAG)].copy()
    X, Z = tr[FEATURES].astype(float), now[FEATURES].astype(float)
    pred = np.mean([M.gbm(s).fit(X, tr.y).predict(Z) for s in range(3)], axis=0)
    pct = lambda x: 100 * (np.exp(x) - 1)
    now["forecast_pct"] = pct(pred)
    for q, c in ((0.1, "low_pct"), (0.9, "high_pct")):
        now[c] = pct(M.gbm(0, "quantile", quantile=q).fit(X, tr.y).predict(Z))
    now["latest_growth_pct"] = pct(now.g0)
    out = now[["symbol", "name", "cik", "pe", "fd", "value", "latest_growth_pct", "forecast_pct", "low_pct", "high_pct"]]
    out = out.rename(columns={"pe": "latest_quarter", "fd": "filed", "value": "latest_revenue"})
    out = out.sort_values("latest_revenue", ascending=False).round(2)
    out.to_csv(OUT / "forecast.csv", index=False)
    print(f"{len(out):,} companies -> {OUT / 'forecast.csv'}")
    return out


if __name__ == "__main__":
    a = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("step", choices=["build", "test", "forecast"])
    {"build": build, "test": test, "forecast": forecast}[a.parse_args().step]()
