from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
from scipy.optimize import minimize
from scipy.special import expit

from ml.ml_features import WHOLE_DATE, within_exchange

POOLED = "pooled"
_U_CLIP = 1e-6

BetaParams = Tuple[float, float, float]


def rank_quantile(raw: np.ndarray, dates: pd.Series, groups: pd.Series) -> np.ndarray:
    """(rank - 0.5) / n within each date's exchange cross-section: uniform on (0, 1) every day on every exchange, so a market-wide shift in the raw scores cannot move the calibrated scores."""
    return within_exchange(
        pd.Series(raw, index=dates.index), dates, groups, lambda s: (s.rank() - 0.5) / len(s),
    ).to_numpy()


def _beta_inputs(u: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    u = np.clip(np.asarray(u, dtype=float), _U_CLIP, 1.0 - _U_CLIP)
    return np.log(u), -np.log1p(-u)


def fit_beta(u: np.ndarray, y: np.ndarray) -> BetaParams:
    """Beta calibration (Kull, Silva Filho & Flach 2017): sigmoid(a ln u - b ln(1 - u) + c) with a, b >= 0 stays smooth and monotonic yet fits unequal tails, where isotonic steps pool most of the universe onto one value."""
    log_u, log_1mu = _beta_inputs(u)
    y = np.asarray(y, dtype=float)

    def loss(params: np.ndarray) -> Tuple[float, np.ndarray]:
        a, b, c = params
        z = a * log_u + b * log_1mu + c
        residual = expit(z) - y
        value = float(np.mean(np.logaddexp(0.0, z) - y * z))
        return value, np.array([np.mean(residual * log_u), np.mean(residual * log_1mu), np.mean(residual)])

    result = minimize(loss, x0=np.array([1.0, 1.0, 0.0]), jac=True, method="L-BFGS-B",
                      bounds=[(0.0, None), (0.0, None), (None, None)])
    a, b, c = result.x
    return float(a), float(b), float(c)


def apply_beta(params: BetaParams, u: np.ndarray) -> np.ndarray:
    a, b, c = params
    log_u, log_1mu = _beta_inputs(u)
    return expit(a * log_u + b * log_1mu + c)


def fit_exchange_calibrators(u: np.ndarray, y: np.ndarray, groups: pd.Series) -> Dict[str, BetaParams]:
    """One Beta map per exchange plus POOLED (all rows) for WHOLE_DATE rows and exchanges unseen in calibration."""
    y = np.asarray(y)
    group_values = groups.to_numpy()
    calibrators = {POOLED: fit_beta(u, y)}
    for exchange in pd.unique(group_values):
        if exchange != WHOLE_DATE:
            mask = group_values == exchange
            calibrators[exchange] = fit_beta(u[mask], y[mask])
    return calibrators


def calibrate(calibrators: Dict[str, BetaParams], u: np.ndarray, groups: pd.Series) -> np.ndarray:
    group_values = groups.to_numpy()
    probs = apply_beta(calibrators[POOLED], u)
    for exchange, params in calibrators.items():
        mask = group_values == exchange
        if exchange != POOLED and mask.any():
            probs[mask] = apply_beta(params, u[mask])
    return probs


class ExchangeRankBetaEnsemble:
    """Soft vote of the uncalibrated RF + XGB, ranked within each date's exchange cross-section and mapped through that exchange's Beta calibration."""

    def __init__(self, estimators: List, calibrators: Dict[str, BetaParams], label: str):
        self.estimators_ = estimators
        self.calibrators_ = calibrators
        self.label_ = label

    def raw_scores(self, X: pd.DataFrame) -> np.ndarray:
        return np.mean([estimator.predict_proba(X)[:, 1] for estimator in self.estimators_], axis=0)

    def probabilities(self, X: pd.DataFrame, dates: pd.Series, groups: pd.Series, raw: Optional[np.ndarray] = None) -> np.ndarray:
        """Rows must be whole cross-sections (every scored ticker of each date), since a score is a rank among them. `raw` takes the raw_scores() of the same rows when the caller already has them."""
        return calibrate(self.calibrators_, rank_quantile(self.raw_scores(X) if raw is None else raw, dates, groups), groups)
