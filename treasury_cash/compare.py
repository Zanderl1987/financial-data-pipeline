"""Compare model families on the longer history (2005-10 onward), and test the differences.

    python -m treasury_cash.compare fit --models xgboost,catboost      # one group per process
    python -m treasury_cash.compare summary                             # tests + report data
    python -m treasury_cash.compare longer                              # 2010+ vs 2005+ training

Fixed BEFORE the run (2026-12-21):
- Main question: does the published forecast ("blend", frozen in commit d03ee61) beat the calendar
  model on balance-path error over origins 2007-2013? Those years were never scored by any model:
  2007-2009 are new data and 2010-2013 were only ever training data.
- Every model sees the same inputs and is trained only on targets published before its test year.
- Tests: month/quarter block bootstrap, Newey-West (lag 20 and 60) with the Harvey-Leybourne-Newbold
  small-sample correction, Holm correction across models, and Hansen-Lunde-Nason model confidence
  sets (max statistic, moving-block bootstrap, 60-day blocks, 10% level).
"""
from __future__ import annotations

import argparse
import json

import numpy as np
import pandas as pd
from joblib import Parallel, delayed
from scipy.stats import t as student_t

from . import model as M
from .features import DUMMY_COLS, FEATURES
from .run import OUT

YEARS = range(2007, 2027)
PERIODS = {"fresh 2007-2013": (2007, 2013), "2014-2021": (2014, 2021), "2022-2026": (2022, 2026),
           "all 2007-2026": (2007, 2026)}
MAIN = ("calendar", "blend", "fresh 2007-2013")
GROUPS = {"core": ["zero", "last_year", "calendar", "calendar_ly", "model", "blend"],
          "xgboost": ["xgboost"], "catboost": ["catboost"], "random_forest": ["random_forest"],
          "neural_net": ["neural_net"], "calendar_ar": ["calendar_ar"]}
COMBO = ["model", "xgboost", "catboost", "random_forest", "neural_net", "calendar"]
DIR = OUT / "compare"


def _xgb():
    from xgboost import XGBRegressor
    return XGBRegressor(n_estimators=600, learning_rate=0.05, max_depth=6, subsample=0.8,
                        colsample_bytree=0.8, min_child_weight=20, tree_method="hist", n_jobs=2, random_state=0)


def _cat():
    from catboost import CatBoostRegressor
    return CatBoostRegressor(iterations=800, learning_rate=0.05, depth=6, loss_function="RMSE",
                             verbose=0, thread_count=2, random_seed=0, allow_writing_files=False)


def _forest():
    from sklearn.ensemble import RandomForestRegressor
    return RandomForestRegressor(n_estimators=300, min_samples_leaf=20, max_features=0.5, n_jobs=2, random_state=0)


def _net():
    from sklearn.compose import ColumnTransformer
    from sklearn.impute import SimpleImputer
    from sklearn.neural_network import MLPRegressor
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import OneHotEncoder, StandardScaler
    num = [c for c in FEATURES if c not in DUMMY_COLS]
    prep = ColumnTransformer([
        ("cat", OneHotEncoder(handle_unknown="ignore"), DUMMY_COLS),
        ("num", make_pipeline(SimpleImputer(strategy="median", add_indicator=True), StandardScaler()), num)])
    return make_pipeline(prep, MLPRegressor(hidden_layer_sizes=(128, 64), alpha=1e-3, early_stopping=True,
                                            max_iter=200, random_state=0))


def _calendar_ar(p: pd.DataFrame, tr: pd.DataFrame, te: pd.DataFrame, lags: int = 5) -> np.ndarray:
    """Calendar model plus an AR(5) on its day-ahead misses: misses up to the origin are known."""
    cal = M.Calendar(loss="squared_error").fit(tr)
    one = p[(p.h == 1) & p.y_net.notna()].sort_values("target")
    one = one[one.target <= te.origin.max()]
    res = pd.Series(one.y_net.to_numpy() - cal.predict(one), index=one.target.to_numpy())
    fit_res = res[(res.index < tr.target.max()) & (res.index >= tr.target.max() - pd.DateOffset(years=M.CAL_YEARS))]
    X = np.column_stack([fit_res.shift(k) for k in range(1, lags + 1)])[lags:]
    phi = np.linalg.lstsq(np.column_stack([np.ones(len(X)), X]), fit_res.to_numpy()[lags:], rcond=None)[0]
    out = cal.predict(te)
    for origin, idx in te.groupby("origin").groups.items():
        hist = list(res[res.index <= origin].to_numpy()[-lags:][::-1])
        if len(hist) < lags:
            continue
        rows = te.loc[idx].sort_values("h")
        path = []
        for _ in range(int(rows.h.max())):
            nxt = phi[0] + phi[1:] @ np.array(hist[:lags])
            path.append(nxt)
            hist.insert(0, nxt)
        out[te.index.get_indexer(rows.index)] += np.array(path)[rows.h.to_numpy() - 1]
    return out


def fit_year(p: pd.DataFrame, group: str, year: int) -> pd.DataFrame:
    tr, te = M.split(p, year)
    if group == "core":
        r = M.predict_year(p, year, seeds=3)
        return r[["origin", "target", "h", "unit", "actual", *GROUPS["core"]]]
    out = te[["origin", "target", "h", "unit", "y_net"]].copy()
    X, Z = tr[FEATURES].astype(float), te[FEATURES].astype(float)
    if group == "calendar_ar":
        pred = _calendar_ar(p, tr, te.reset_index(drop=True))
    else:
        make = {"xgboost": _xgb, "catboost": _cat, "random_forest": _forest, "neural_net": _net}[group]
        pred = make().fit(X, tr.y_net).predict(Z)
    out[group] = np.asarray(pred) * out.unit.to_numpy()
    out["actual"] = out.y_net * out.unit
    return out.drop(columns=["y_net"])


def fit(groups: list[str], jobs: int) -> None:
    p = pd.read_parquet(OUT / "pairs.parquet")
    DIR.mkdir(parents=True, exist_ok=True)
    for g in groups:
        r = pd.concat(Parallel(n_jobs=jobs)(delayed(fit_year)(p, g, y) for y in YEARS))
        r.to_parquet(DIR / f"pred_{g}.parquet")
        print(g, len(r), "forecasts")


# ---------------------------------------------------------------- tests

def hln_test(d: np.ndarray, h: int = 20, lag: int = 60) -> tuple[float, float]:
    """Newey-West t-statistic with the Harvey-Leybourne-Newbold small-sample factor, Student t."""
    t, _ = M.hac_test(d, lag)
    n = len(d)
    t *= np.sqrt((n + 1 - 2 * h + h * (h - 1) / n) / n)
    return float(t), float(2 * student_t.sf(abs(t), n - 1))


def block_indices(n: int, block: int, reps: int, seed: int = 0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    starts = rng.integers(0, n - block + 1, (reps, -(-n // block)))
    return (starts[:, :, None] + np.arange(block)).reshape(reps, -1)[:, :n]


def mcs(loss: pd.DataFrame, alpha: float = 0.10, block: int = 60, reps: int = 2000) -> pd.Series:
    """Model confidence set (Hansen, Lunde and Nason 2011), max statistic. Returns each model's MCS
    p-value; models with p >= alpha are in the set of best models."""
    L = loss.to_numpy()
    idx = block_indices(len(L), block, reps)
    names, alive, pval, running = list(loss.columns), list(range(L.shape[1])), {}, 0.0
    while len(alive) > 1:
        sub = L[:, alive]
        d = sub - sub.mean(1, keepdims=True)                 # loss relative to the set's average
        dbar = d.mean(0)
        boot = d[idx].mean(1)                                # reps x models
        se = boot.std(0)
        tstat = dbar / se
        tmax_b = ((boot - dbar) / se).max(1)
        p = float((tmax_b >= tstat.max()).mean())
        running = max(running, p)                            # no stop at alpha: every model gets its own p
        worst = alive[int(np.argmax(tstat))]
        pval[names[worst]] = running
        alive.remove(worst)
    pval[names[alive[0]]] = 1.0
    return pd.Series(pval)[names]


def holm(p: dict) -> dict:
    items = sorted(p.items(), key=lambda kv: kv[1])
    out, running, m = {}, 0.0, len(items)
    for i, (k, v) in enumerate(items):
        running = max(running, min(1.0, (m - i) * v))
        out[k] = running
    return out


def summary() -> dict:
    preds = None
    for g in GROUPS:
        r = pd.read_parquet(DIR / f"pred_{g}.parquet")
        keep = ["origin", "target", "h", "unit", "actual"] if preds is None else ["origin", "target"]
        r = r[keep + GROUPS[g]]
        preds = r if preds is None else preds.merge(r, on=["origin", "target"], how="inner")
    preds["combo_all"] = preds[COMBO].mean(1)
    models = [c for g in GROUPS for c in GROUPS[g]] + ["combo_all"]
    preds.to_parquet(DIR / "predictions.parquet")
    loss = M.origin_loss(preds, models)
    yr = loss.index.year
    res = {"models": models, "periods": {}}
    for name, (a, b) in PERIODS.items():
        L = loss[(yr >= a) & (yr <= b)]
        q = preds[preds.origin.dt.year.between(a, b)]
        per = {"days": int(len(L)), "path": L.mean().round(3).to_dict(),
               "daily": {m: float((q.actual - q[m]).abs().mean()) for m in models}}
        tests = {}
        for m in models:
            if m == "calendar":
                continue
            c = M.compare(L, "calendar", m)
            c["t_hln"], c["p_hln"] = hln_test((L.calendar - L[m]).to_numpy())
            tests[m] = {k: float(v) for k, v in c.items()}
        adj = holm({m: v["p_hln"] for m, v in tests.items() if m not in ("zero",)})
        for m in adj:
            tests[m]["p_holm"] = adj[m]
        per["vs_calendar"] = tests
        per["mcs_p"] = mcs(L[[m for m in models if m != "zero"]]).round(4).to_dict()
        res["periods"][name] = per
    by_year = loss.groupby(yr).mean()
    res["by_year"] = {int(y): by_year.loc[y].round(2).to_dict() for y in by_year.index}
    hz = preds.assign(err=0).groupby("h")
    res["by_horizon_daily"] = {m: [float(v) for v in hz.apply(lambda g: (g.actual - g[m]).abs().mean())] for m in models}
    cum = preds.sort_values(["origin", "h"])
    cum = cum[cum.groupby("origin").h.transform("size") == 20]
    cc = cum.groupby("origin")[["actual", *models]].cumsum()
    res["by_horizon_path"] = {m: [float(v) for v in (cc[m] - cc.actual).abs().groupby(cum.h.to_numpy()).mean()] for m in models}
    json.dump(res, open(DIR / "summary.json", "w", encoding="utf-8"), indent=1, default=float)
    a, b, period = MAIN
    m = res["periods"][period]["vs_calendar"][b]
    print(f"MAIN ({period}): {b} {res['periods'][period]['path'][b]:.2f} vs {a} {res['periods'][period]['path'][a]:.2f}: "
          f"{m['gain']:.2f} lower ({m['pct']:.1f}%), month range {m['lo_month']:.2f} to {m['hi_month']:.2f} "
          f"p={m['p_month']:.4f}; Newey-West+HLN p={m['p_hln']:.4f}; {m['days']:.0f} days")
    for name, per in res["periods"].items():
        print(f"\n== {name} ({per['days']} days) balance-path error, % vs calendar, Holm p, in best set (MCS p)")
        for mdl in sorted(models, key=lambda k: per["path"][k]):
            t = per["vs_calendar"].get(mdl, {})
            print(f"  {mdl:14s} {per['path'][mdl]:7.2f}  {t.get('pct', 0):6.1f}%  p_holm={t.get('p_holm', float('nan')):.4f}"
                  f"  mcs_p={per['mcs_p'].get(mdl, float('nan')):.3f}")
    return res


def _core_from(p: pd.DataFrame, year: int, first: str) -> pd.DataFrame:
    """The initial model and the published forecast, trained only on targets from `first` onward."""
    q = p[p.target >= pd.Timestamp(first)]
    r = M.predict_year(q, year, seeds=3)
    return r[["origin", "target", "h", "actual", "model", "blend"]]


def longer(jobs: int) -> dict:
    """Retrain the initial model on 2010+ (the history it had before the backfill) and compare it
    with the 2005+ retrain over the years both can be scored on. Same code, seeds and test days."""
    p = pd.read_parquet(OUT / "pairs.parquet")
    years = range(2014, 2027)
    old = pd.concat(Parallel(n_jobs=jobs)(delayed(_core_from)(p, y, "2010-01-01") for y in years))
    new = pd.read_parquet(DIR / "pred_core.parquet")
    new = new[new.origin.dt.year >= 2014][["origin", "target", "h", "model", "blend"]]
    m = old.merge(new, on=["origin", "target", "h"], suffixes=("_2010", "_2005"))
    assert len(m) == len(old) == len(new), "the two runs must score the same forecasts"
    cols = ["model_2010", "model_2005", "blend_2010", "blend_2005"]
    loss = M.origin_loss(m, cols)
    loss = loss[loss.n == 20].drop(columns="n") if "n" in loss else loss
    res = {"periods": {}, "by_year": {}}
    for name, (a, b) in {"2014-2021": (2014, 2021), "2022-2026": (2022, 2026), "2014-2026": (2014, 2026)}.items():
        L = loss[(loss.index.year >= a) & (loss.index.year <= b)]
        per = {"days": int(len(L)), "path": L.mean().round(3).to_dict()}
        q = m[(m.origin.dt.year >= a) & (m.origin.dt.year <= b)]
        per["daily"] = {c: float((q.actual - q[c]).abs().mean()) for c in cols}
        for k in ("model", "blend"):
            d = (L[f"{k}_2010"] - L[f"{k}_2005"]).to_numpy()
            t, pv = hln_test(d)
            per[k] = {"gain": float(d.mean()), "pct": float(100 * d.mean() / L[f"{k}_2010"].mean()), "p_hln": pv}
        res["periods"][name] = per
    res["by_year"] = {int(y): v for y, v in loss.groupby(loss.index.year).mean().round(2).to_dict("index").items()}
    json.dump(res, open(DIR / "longer.json", "w", encoding="utf-8"), indent=1, default=float)
    for name, per in res["periods"].items():
        print(f"{name} ({per['days']} days): " + "; ".join(
            f"{k} {per['path'][k + '_2010']:.2f} -> {per['path'][k + '_2005']:.2f} ({per[k]['pct']:.1f}% lower, p={per[k]['p_hln']:.4f})"
            for k in ("model", "blend")))
    return res


if __name__ == "__main__":
    a = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("step", choices=["fit", "summary", "longer"])
    a.add_argument("--models", default=",".join(GROUPS))
    a.add_argument("--jobs", type=int, default=4)
    args = a.parse_args()
    {"fit": lambda: fit(args.models.split(","), args.jobs), "summary": summary,
     "longer": lambda: longer(args.jobs)}[args.step]()
