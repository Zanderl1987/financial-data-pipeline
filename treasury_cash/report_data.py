"""Write the data files behind the interactive report: one JSON file per table, {rows, meta},
with this script's own text in meta so every number can be traced to the code that made it.

    python -m treasury_cash.report_data      # after compare fit + summary, and run forecast
"""
from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
import pandas as pd

from .compare import DIR
from .features import FEATURES
from .run import OUT

LABELS = {
    "zero": "No net flow", "last_year": "Same day last year", "calendar": "Calendar model",
    "calendar_ly": "Calendar + last year", "model": "Gradient boosting (initial model)",
    "blend": "Published: boosting + calendar average", "xgboost": "XGBoost", "catboost": "CatBoost",
    "random_forest": "Random forest", "neural_net": "Neural network",
    "calendar_ar": "Calendar + recent-miss correction", "combo_all": "Average of six models",
}
KIND = {"zero": "baseline", "last_year": "baseline", "calendar": "baseline", "calendar_ly": "baseline",
        "model": "machine learning", "blend": "combination", "xgboost": "machine learning",
        "catboost": "machine learning", "random_forest": "machine learning", "neural_net": "machine learning",
        "calendar_ar": "statistical", "combo_all": "combination"}
INPUTS = {
    "h": "Business days ahead (1-20)",
    "dow": "Weekday of the forecast day", "mo": "Month", "dom": "Day of the month",
    "bdom": "Business day number within the month", "bdom_rev": "Business days left in the month",
    "pay1": "Day that payments due on the 1st go out (moved earlier past weekends and holidays)",
    "pay3": "Day that payments due on the 3rd go out (older Social Security beneficiaries)",
    "wed2": "Social Security 2nd-Wednesday payment day", "wed3": "Social Security 3rd-Wednesday payment day",
    "wed4": "Social Security 4th-Wednesday payment day",
    "tax_est": "Calendar days since an estimated-tax deadline (15 Jan/Apr/Jun/Sep, moved past weekends)",
    "tax_corp": "Calendar days since a corporate-tax deadline", "tax_apr": "Calendar days since the April individual deadline",
    "fye": "Last business day of the fiscal year (September)",
    "ly_bd": "Net flow on the same business day of the month, one year earlier",
    "ly_rev": "Same, counting business days from the month's end",
    "ly2_bd": "Net flow on the same business day, two years earlier",
    "ly_dep": "Deposits on the same business day last year", "ly_wd": "Withdrawals on the same business day last year",
    "lm_bd": "Net flow on the same business day last month (only if already published)",
    "lm_dep": "Deposits on that day last month", "lm_wd": "Withdrawals on that day last month",
    "r20_dep": "Average deposits over the last 20 statement days", "r20_wd": "Average withdrawals over the last 20 days",
    "r20_net": "Average net flow over the last 20 days",
    "growth": "Growth of average daily deposits over the past year",
}


def clean(v):
    if isinstance(v, (float, np.floating)):
        return None if not math.isfinite(float(v)) else round(float(v), 4)
    if isinstance(v, (np.integer,)):
        return int(v)
    if isinstance(v, pd.Timestamp):
        return v.strftime("%Y-%m-%d")
    return v


def write(name: str, rows: list[dict], inputs: str, out: Path) -> None:
    code = Path(__file__).read_text(encoding="utf-8")
    meta = [{"label": "report_data.py", "value": code, "type": "code", "lang": "python"},
            {"label": "Input", "value": inputs}]
    rows = [{k: clean(v) for k, v in r.items()} for r in rows]
    (out / f"{name}.json").write_text(json.dumps({"rows": rows, "meta": meta}), encoding="utf-8")
    print(f"{name}: {len(rows)} rows")


def main() -> None:
    out = OUT / "report"
    out.mkdir(parents=True, exist_ok=True)
    s = json.load(open(DIR / "summary.json", encoding="utf-8"))
    models = s["models"]

    rows = []
    for period, per in s["periods"].items():
        for m in models:
            t = per["vs_calendar"].get(m, {})
            rows.append({"period": period, "model": m, "label": LABELS[m], "kind": KIND[m], "days": per["days"],
                         "path_error": per["path"][m], "daily_error": per["daily"][m],
                         "pct_vs_calendar": t.get("pct", 0.0) if m != "calendar" else 0.0,
                         "gain_low": t.get("lo_month"), "gain_high": t.get("hi_month"), "gain": t.get("gain"),
                         "p_bootstrap": t.get("p_month"), "p_hln": t.get("p_hln"), "p_holm": t.get("p_holm"),
                         "mcs_p": per["mcs_p"].get(m), "in_best_set": (per["mcs_p"].get(m) or 0) >= 0.10})
    write("models_by_period", rows, "storage/ml/treasury_cash/compare/summary.json", out)

    write("by_year", [{"year": int(y), "model": m, "label": LABELS[m], "path_error": v}
                      for y, d in s["by_year"].items() for m, v in d.items()], "compare/summary.json", out)
    write("by_horizon", [{"h": i + 1, "model": m, "label": LABELS[m], "path_error": s["by_horizon_path"][m][i],
                          "daily_error": s["by_horizon_daily"][m][i]} for m in models for i in range(20)],
          "compare/summary.json", out)

    lg = json.load(open(DIR / "longer.json", encoding="utf-8"))
    write("retrain", [{"period": name, "forecast": k, "label": LABELS[k], "days": per["days"],
                       "error_2010_start": per["path"][f"{k}_2010"], "error_2005_start": per["path"][f"{k}_2005"],
                       "gain": per[k]["gain"], "pct_lower": per[k]["pct"], "p_hln": per[k]["p_hln"],
                       "daily_2010_start": per["daily"][f"{k}_2010"], "daily_2005_start": per["daily"][f"{k}_2005"]}
                      for name, per in lg["periods"].items() for k in ("model", "blend")],
          "storage/ml/treasury_cash/compare/longer.json", out)
    write("retrain_by_year", [{"year": int(y), "forecast": k, "label": LABELS[k],
                               "error_2010_start": v[f"{k}_2010"], "error_2005_start": v[f"{k}_2005"]}
                              for y, v in lg["by_year"].items() for k in ("model", "blend")],
          "compare/longer.json", out)

    d = pd.read_parquet(OUT / "daily.parquet")
    g = d.groupby(d.d.dt.year)
    write("data_years", [{"year": int(y), "statement_days": int(len(x)), "deposits_bn": x.dep.sum(),
                          "withdrawals_bn": x.wd.sum(), "net_bn": x.net.sum(),
                          "added_2026_12_21": bool(y <= 2009)} for y, x in g],
          "storage/ml/treasury_cash/daily.parquet (from curated treasury_dts_operating_cash)", out)

    f = pd.read_csv(OUT / "forecast.csv")
    write("forecast", f.to_dict("records"), "storage/ml/treasury_cash/forecast.csv", out)

    pr = pd.read_parquet(DIR / "predictions.parquet").sort_values(["origin", "h"])
    full = pr[pr.groupby("origin").h.transform("size") == 20]
    last = full.origin.max()
    ex = full[full.origin == last].copy()
    for c in ("actual", "blend", "calendar", "model"):
        ex[f"cum_{c}"] = ex[c].cumsum()
    write("example_path", ex[["origin", "target", "h", "actual", "blend", "calendar", "model",
                              "cum_actual", "cum_blend", "cum_calendar", "cum_model"]].to_dict("records"),
          "storage/ml/treasury_cash/compare/predictions.parquet (latest origin with 20 published days)", out)

    write("inputs", [{"input": k, "meaning": v, "group": "calendar" if i < 15 else "history"}
                     for i, (k, v) in enumerate((k, INPUTS[k]) for k in FEATURES)], "treasury_cash/features.py", out)


if __name__ == "__main__":
    main()
