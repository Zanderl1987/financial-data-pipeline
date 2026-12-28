"""Baselines, the gradient-boosted model, and year-by-year walk-forward scoring.

Everything is fitted for the metric it is scored on: mean absolute error in log growth.
A squared-error line scored on absolute error is a weak baseline and flatters the model.
"""
from __future__ import annotations

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingRegressor

from .panel import CLIP, FEATURES

DEV_YEARS = range(2014, 2022)    # every modelling choice is made here
TEST_YEARS = range(2022, 2027)   # scored once, after the choices are frozen
GBM = dict(max_iter=300, learning_rate=0.05, min_samples_leaf=200, l2_regularization=1.0)


def split(d: pd.DataFrame, year: int) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Train on outcomes already public on 1 January; forecast filings made during the year."""
    start = pd.Timestamp(f"{year}-01-01")
    e = d[d.eligible & d.y.notna()]
    return e[e.y_public < start], e[(e.fd >= start) & (e.fd < start + pd.DateOffset(years=1))]


def lad_fit(X: np.ndarray, y: np.ndarray, iters: int = 40, ridge: float = 1e-6) -> np.ndarray:
    """Least-absolute-error linear fit (iteratively reweighted least squares)."""
    A = np.column_stack([np.ones(len(X)), X])
    w = np.ones(len(y))
    for _ in range(iters):
        AW = A * w[:, None]
        b = np.linalg.solve(AW.T @ A + ridge * np.eye(A.shape[1]), AW.T @ y)
        w = 1 / np.maximum(np.abs(y - A @ b), 1e-3)
    return b


def lad_predict(b: np.ndarray, X: np.ndarray) -> np.ndarray:
    return b[0] + X @ b[1:]


class Linear:
    """All features, medians for blanks plus blank flags, standardised, absolute-error fit."""

    def _x(self, d):
        X = d[FEATURES].astype(float)
        m = X.isna()[self.flags].astype(float).to_numpy()
        fq = np.column_stack([(d.fq_next == k).astype(float) for k in (1, 2, 3)])
        Z = ((X.fillna(self.med) - self.med) / self.sd).clip(-5, 5).to_numpy()
        return np.column_stack([Z, m, fq])

    def fit(self, d):
        X = d[FEATURES].astype(float)
        self.med, self.sd = X.median(), X.std().replace(0, 1).fillna(1)
        self.flags = [c for c in FEATURES if X[c].isna().mean() > 0.01]
        self.b = lad_fit(self._x(d), d.y.to_numpy(), ridge=1.0)
        return self

    def predict(self, d):
        return lad_predict(self.b, self._x(d))


def gbm(seed: int = 0, loss: str = "absolute_error", **kw) -> HistGradientBoostingRegressor:
    return HistGradientBoostingRegressor(loss=loss, random_state=seed, early_stopping=False, **{**GBM, **kw})


def predict_year(d: pd.DataFrame, year: int, seeds: int = 1, ranges: bool = False, **kw) -> pd.DataFrame:
    tr, te = split(d, year)
    out = te[["cik", "name", "pe", "fd", "value", "g0", "y", "y_public", "bank", "derived", "y_derived", "size"]].copy()
    out["zero"] = 0.0
    out["repeat"] = te.g0
    b = lad_fit(tr[["g0"]].to_numpy(), tr.y.to_numpy())
    out["line"] = lad_predict(b, te[["g0"]].to_numpy())
    out["linear"] = Linear().fit(tr).predict(te)
    X, Z = tr[FEATURES].astype(float), te[FEATURES].astype(float)
    out["model"] = np.mean([gbm(s, **kw).fit(X, tr.y).predict(Z) for s in range(seeds)], axis=0)
    if ranges:
        for q, c in ((0.1, "low"), (0.9, "high")):
            out[c] = gbm(0, "quantile", quantile=q, **kw).fit(X, tr.y).predict(Z)
    for c in ("line", "linear", "model"):
        out[c] = out[c].clip(-CLIP, CLIP)
    return out


SCORERS = ("zero", "repeat", "line", "linear", "model")


def mae(p: pd.DataFrame, cols=SCORERS) -> pd.Series:
    """Mean absolute error in points of log growth (about percentage points when small)."""
    return pd.Series({c: 100 * (p.y - p[c]).abs().mean() for c in cols})


def gain_interval(p: pd.DataFrame, against: str, n: int = 1000, seed: int = 0) -> tuple[float, float, float]:
    """Error removed vs a baseline, 95% range from resampling whole companies."""
    diff = ((p.y - p[against]).abs() - (p.y - p.model).abs()) * 100
    g = diff.groupby(p.cik).agg(["sum", "size"]).to_numpy()
    rng = np.random.default_rng(seed)
    i = rng.integers(0, len(g), (n, len(g)))
    boot = g[i, 0].sum(1) / g[i, 1].sum(1)
    return (float(diff.mean()), *map(float, np.percentile(boot, [2.5, 97.5])))
