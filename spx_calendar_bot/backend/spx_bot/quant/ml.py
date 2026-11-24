"""
Supervised learning: probability that a calendar-spread opportunity ends profitable after costs.

Why this model: the dataset is small (tens to a few thousand correlated opportunities), so the right
tool is a REGULARISED LOGISTIC REGRESSION on a dozen standardised, financially meaningful features
(trend alignment, moneyness in expected moves, realized/implied vol, term structure, costs, Greeks per
dollar, model EV). It is interpretable (each coefficient says which condition helps or hurts), hard to
overfit, and calibrated. Tree ensembles / neural networks / reinforcement learning would need far more
data than a paper-trading prototype produces and would mostly memorise noise.

Evaluation is out-of-sample only, against the "climatology" baseline (always predicting the base win
rate): Brier skill score = 1 - Brier(model) / Brier(base rate). A model with no skill is not used.

The fitted model is stored as plain numbers (feature means/scales, coefficients) so the live bot can
use it without pickles, and so every version in the database is inspectable.
"""
from __future__ import annotations

import math
from typing import Dict, List, Optional, Sequence

import numpy as np

from .features import ML_FEATURES


def _matrix(rows: Sequence[Dict], features: List[str], fill: Optional[Dict] = None) -> np.ndarray:
    X = np.array([[np.nan if r.get(f) is None else float(r.get(f)) for f in features] for r in rows], dtype=float)
    if fill:
        for j, f in enumerate(features):
            X[np.isnan(X[:, j]), j] = fill.get(f, 0.0)
    return X


class WinModel:
    def __init__(self, features: Optional[List[str]] = None, C: float = 0.3):
        self.features = list(features or ML_FEATURES)
        self.C = C
        self.mean: Optional[np.ndarray] = None
        self.scale: Optional[np.ndarray] = None
        self.coef: Optional[np.ndarray] = None
        self.intercept = 0.0
        self.base_rate = 0.5
        self.n_train = 0

    # ------------------------------------------------------------------ fit / predict
    def fit(self, rows: Sequence[Dict], y: Sequence[int]) -> "WinModel":
        from sklearn.linear_model import LogisticRegression
        X = _matrix(rows, self.features)
        med = np.nanmedian(X, axis=0)
        med = np.where(np.isnan(med), 0.0, med)
        self._fill = {f: float(m) for f, m in zip(self.features, med)}
        X = _matrix(rows, self.features, self._fill)
        self.mean = X.mean(axis=0)
        self.scale = np.where(X.std(axis=0) > 1e-9, X.std(axis=0), 1.0)
        Z = (X - self.mean) / self.scale
        y = np.asarray(y, dtype=int)
        clf = LogisticRegression(C=self.C, max_iter=1000)
        clf.fit(Z, y)
        self.coef, self.intercept = clf.coef_[0], float(clf.intercept_[0])
        self.base_rate, self.n_train = float(y.mean()), int(y.size)
        return self

    def predict(self, rows: Sequence[Dict]) -> np.ndarray:
        X = _matrix(rows, self.features, self._fill)
        z = ((X - self.mean) / self.scale) @ self.coef + self.intercept
        return 1.0 / (1.0 + np.exp(-z))

    def predict_one(self, row: Dict) -> float:
        return float(self.predict([row])[0])

    # ------------------------------------------------------------------ evaluation
    @staticmethod
    def evaluate(p: Sequence[float], y: Sequence[int], base_rate: float) -> Dict:
        p, y = np.asarray(p, float), np.asarray(y, int)
        if y.size == 0:
            return {"n": 0}
        brier = float(((p - y) ** 2).mean())
        brier_base = float(((base_rate - y) ** 2).mean())
        out = {"n": int(y.size), "win_rate": round(float(y.mean()), 4), "brier": round(brier, 5),
               "brier_base": round(brier_base, 5),
               "brier_skill": round(1 - brier / brier_base, 4) if brier_base > 0 else None,
               "log_loss": round(float(-(y * np.log(np.clip(p, 1e-6, 1)) +
                                         (1 - y) * np.log(np.clip(1 - p, 1e-6, 1))).mean()), 5)}
        if 0 < y.sum() < y.size:
            from sklearn.metrics import roc_auc_score
            out["auc"] = round(float(roc_auc_score(y, p)), 4)
        else:
            out["auc"] = None
        return out

    def explain(self) -> List[Dict]:
        """Standardised coefficients: + means the condition raises the modelled win probability."""
        if self.coef is None:
            return []
        rows = [{"feature": f, "coef": round(float(c), 4)} for f, c in zip(self.features, self.coef)]
        return sorted(rows, key=lambda r: -abs(r["coef"]))

    # ------------------------------------------------------------------ storage
    def to_dict(self) -> Dict:
        return {"type": "logistic_regression", "features": self.features, "C": self.C,
                "mean": [float(x) for x in self.mean], "scale": [float(x) for x in self.scale],
                "coef": [float(x) for x in self.coef], "intercept": self.intercept, "fill": self._fill,
                "base_rate": self.base_rate, "n_train": self.n_train}

    @classmethod
    def from_dict(cls, d: Dict) -> "WinModel":
        m = cls(d["features"], d.get("C", 0.3))
        m.mean, m.scale = np.array(d["mean"]), np.array(d["scale"])
        m.coef, m.intercept = np.array(d["coef"]), float(d["intercept"])
        m._fill, m.base_rate, m.n_train = d.get("fill", {}), d.get("base_rate", 0.5), d.get("n_train", 0)
        return m


def bucket_key(f: Dict) -> str:
    """Market regime buckets for Bayesian win-rate tracking (side x trend x volatility regime)."""
    side = "call" if f.get("is_call") else "put"
    trend = "with trend" if (f.get("trend_aligned") or 0) > 0.25 else (
        "against trend" if (f.get("trend_aligned") or 0) < -0.25 else "no trend")
    vol = "calm (RV < 0.8 IV)" if (f.get("rv_iv") or 1.0) < 0.8 else "active (RV >= 0.8 IV)"
    return f"{side} · {trend} · {vol}"


def logit(p: float) -> float:
    p = min(max(p, 1e-6), 1 - 1e-6)
    return math.log(p / (1 - p))
