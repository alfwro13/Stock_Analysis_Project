import logging
import math
from datetime import datetime, timezone
from statistics import NormalDist
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

from constants import PREDICTION_HORIZON_DAYS
from db.database import get_connection
from ml.ml_features import WHOLE_DATE

logger = logging.getLogger(__name__)

Q_LOW, Q_HIGH = 0.10, 0.90
ALL_DAYS = "all"
DAY_GROUPS = ("calm", "middle", "stressed")
PLAIN_BAND_Z = NormalDist().inv_cdf(Q_HIGH)
_BAND_MEASURES = ["inside", "below_q10", "above_q90", "pinball_loss"]
_PLAIN_MEASURES = ["plain_inside", "plain_below", "plain_above", "plain_pinball_loss"]
_ERRORS = ["q50_error", "no_change_error", "usual_return_error"]
_STANDARD_ERRORS = ["q50_vs_no_change_se", "q50_vs_usual_return_se"]
_COLUMNS = _BAND_MEASURES + _PLAIN_MEASURES + _ERRORS + _STANDARD_ERRORS


def pinball_loss(actual: np.ndarray, predicted: np.ndarray, quantile: float) -> np.ndarray:
    miss = actual - predicted
    return np.maximum(quantile * miss, (quantile - 1.0) * miss)


def plain_band_width(hist_vol_20: np.ndarray) -> np.ndarray:
    """Half-width, as a return, of a band without a model: the annualised 20-day volatility scaled to the horizon."""
    return PLAIN_BAND_Z * hist_vol_20 * math.sqrt(PREDICTION_HORIZON_DAYS / 252.0)


def horizon_standard_error(daily: np.ndarray) -> Optional[float]:
    """Standard error of the mean of a daily series of overlapping outcomes: the average variance of its PREDICTION_HORIZON_DAYS non-overlapping sub-series. None below two outcomes per sub-series."""
    if len(daily) < 2 * PREDICTION_HORIZON_DAYS:
        return None
    phases = [daily[start::PREDICTION_HORIZON_DAYS] for start in range(PREDICTION_HORIZON_DAYS)]
    return float(np.sqrt(np.mean([phase.var(ddof=1) / len(phase) for phase in phases])))


def _band_measures(actual: np.ndarray, low: np.ndarray, high: np.ndarray) -> List[np.ndarray]:
    loss = (pinball_loss(actual, low, Q_LOW) + pinball_loss(actual, high, Q_HIGH)) / 2.0
    return [(actual >= low) & (actual <= high), actual < low, actual > high, loss]


def measure_band_accuracy(holdout: pd.DataFrame) -> List[Dict[str, Any]]:
    """One row per exchange for all its days and for its calm, middle and stressed days, each day counting once. `holdout` holds date, exchange_group, hist_vol_20, actual, q10, q50, q90 and usual_return (the exchange's median return in the training rows), all returns. Days are grouped by the median hist_vol_20 of the forecast date: grouping them by the later price move would show extra misses even for perfect bands."""
    rows = holdout[holdout['exchange_group'] != WHOLE_DATE]
    actual, q10, q50, q90, usual = (rows[c].to_numpy(dtype=float) for c in ('actual', 'q10', 'q50', 'q90', 'usual_return'))
    width = plain_band_width(rows['hist_vol_20'].to_numpy(dtype=float))
    values = _band_measures(actual, q10, q90) + _band_measures(actual, -width, width) + [np.abs(actual - q50), np.abs(actual), np.abs(actual - usual)]
    measured = rows[['exchange_group', 'date', 'hist_vol_20']].assign(**dict(zip(_BAND_MEASURES + _PLAIN_MEASURES + _ERRORS, values)))
    by_day = measured.groupby(['exchange_group', 'date'])
    days = by_day[_BAND_MEASURES + _PLAIN_MEASURES + _ERRORS].mean().assign(volatility=by_day['hist_vol_20'].median(), rows=by_day.size())

    result = []
    for exchange, part in days.groupby(level='exchange_group'):
        groups = [(ALL_DAYS, part)]
        if len(part) >= len(DAY_GROUPS):
            third = pd.qcut(part['volatility'].rank(method='first'), len(DAY_GROUPS), labels=list(DAY_GROUPS))
            groups += [(name, part[third == name]) for name in DAY_GROUPS]
        for name, group in groups:
            dates = group.index.get_level_values('date')
            result.append({
                'exchange': exchange, 'market_days': name, 'first_date': dates.min(), 'last_date': dates.max(),
                'dates': len(group), 'rows': int(group['rows'].sum()),
                **{measure: float(group[measure].mean()) for measure in _BAND_MEASURES + _PLAIN_MEASURES + _ERRORS},
                # The day groups are not consecutive dates, so only the whole period has a valid standard error.
                'q50_vs_no_change_se': horizon_standard_error((group['q50_error'] - group['no_change_error']).to_numpy()) if name == ALL_DAYS else None,
                'q50_vs_usual_return_se': horizon_standard_error((group['q50_error'] - group['usual_return_error']).to_numpy()) if name == ALL_DAYS else None,
            })
    return result


def log_band_accuracy(accuracy: List[Dict[str, Any]]) -> None:
    """The plain range and the Q50 errors are stored but not logged: their tests allow no look at interim results."""
    for row in accuracy:
        logger.info(
            '10-Day Price Range accuracy %s, %s days (%s to %s, %s dates): inside %.1f%%, below Q10 %.1f%%, above Q90 %.1f%%, pinball loss %.5f',
            row['exchange'], row['market_days'], row['first_date'], row['last_date'], row['dates'],
            100 * row['inside'], 100 * row['below_q10'], 100 * row['above_q90'], row['pinball_loss'],
        )


def save_band_accuracy(accuracy: List[Dict[str, Any]]) -> None:
    trained_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    conn = None
    try:
        conn = get_connection()
        conn.executemany(
            f"""INSERT INTO price_band_accuracy
                (trained_at, exchange, market_days, first_date, last_date, dates, rows, {', '.join(_COLUMNS)})
                VALUES (:trained_at, :exchange, :market_days, :first_date, :last_date, :dates, :rows, {', '.join(':' + c for c in _COLUMNS)})""",
            [{'trained_at': trained_at, **row} for row in accuracy],
        )
        conn.commit()
    finally:
        if conn:
            conn.close()


def latest_band_accuracy() -> List[Dict[str, Any]]:
    """The newest training run's accuracy per exchange over all its test dates; [] until a training run has stored one."""
    conn = None
    try:
        conn = get_connection()
        return [dict(row) for row in conn.execute(
            """SELECT trained_at, exchange, first_date, last_date, dates, rows, inside, below_q10, above_q90
               FROM price_band_accuracy
               WHERE market_days = ? AND trained_at = (SELECT MAX(trained_at) FROM price_band_accuracy)
               ORDER BY exchange""",
            (ALL_DAYS,),
        )]
    finally:
        if conn:
            conn.close()


def band_accuracy_text(accuracy: List[Dict[str, Any]]) -> str:
    shares = [f"{row['exchange']} {row['inside']:.1%}" for row in accuracy if row['market_days'] == ALL_DAYS]
    return f" Test prices inside the range (target {Q_HIGH - Q_LOW:.0%}): {', '.join(shares)}." if shares else ""
