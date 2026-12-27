import logging
from datetime import datetime, timezone
from typing import Any, Dict, List

import numpy as np
import pandas as pd

from db.database import get_connection
from ml.ml_features import WHOLE_DATE

logger = logging.getLogger(__name__)

Q_LOW, Q_HIGH = 0.10, 0.90
ALL_DAYS = "all"
DAY_GROUPS = ("calm", "middle", "stressed")
_MEASURES = ["inside", "below_q10", "above_q90", "pinball_loss"]


def pinball_loss(actual: np.ndarray, predicted: np.ndarray, quantile: float) -> np.ndarray:
    miss = actual - predicted
    return np.maximum(quantile * miss, (quantile - 1.0) * miss)


def measure_band_accuracy(holdout: pd.DataFrame) -> List[Dict[str, Any]]:
    """One row per exchange for all its days and for its calm, middle and stressed days, each day counting once. `holdout` holds date, exchange_group, hist_vol_20, actual, q10 and q90 (returns). Days are grouped by the median hist_vol_20 of the forecast date: grouping them by the later price move would show extra misses even for perfect bands."""
    rows = holdout[holdout['exchange_group'] != WHOLE_DATE]
    actual, q10, q90 = (rows[c].to_numpy(dtype=float) for c in ('actual', 'q10', 'q90'))
    measured = rows[['exchange_group', 'date', 'hist_vol_20']].assign(
        inside=(actual >= q10) & (actual <= q90), below_q10=actual < q10, above_q90=actual > q90,
        pinball_loss=(pinball_loss(actual, q10, Q_LOW) + pinball_loss(actual, q90, Q_HIGH)) / 2.0,
    )
    by_day = measured.groupby(['exchange_group', 'date'])
    days = by_day[_MEASURES].mean().assign(volatility=by_day['hist_vol_20'].median(), rows=by_day.size())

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
                **{measure: float(group[measure].mean()) for measure in _MEASURES},
            })
    return result


def log_band_accuracy(accuracy: List[Dict[str, Any]]) -> None:
    for row in accuracy:
        logger.info(
            'Price band accuracy %s, %s days (%s to %s, %s dates): inside %.1f%%, below Q10 %.1f%%, above Q90 %.1f%%, pinball loss %.5f',
            row['exchange'], row['market_days'], row['first_date'], row['last_date'], row['dates'],
            100 * row['inside'], 100 * row['below_q10'], 100 * row['above_q90'], row['pinball_loss'],
        )


def save_band_accuracy(accuracy: List[Dict[str, Any]]) -> None:
    trained_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    conn = None
    try:
        conn = get_connection()
        conn.executemany(
            """INSERT INTO price_band_accuracy
               (trained_at, exchange, market_days, first_date, last_date, dates, rows, inside, below_q10, above_q90, pinball_loss)
               VALUES (:trained_at, :exchange, :market_days, :first_date, :last_date, :dates, :rows, :inside, :below_q10, :above_q90, :pinball_loss)""",
            [{'trained_at': trained_at, **row} for row in accuracy],
        )
        conn.commit()
    finally:
        if conn:
            conn.close()


def band_accuracy_text(accuracy: List[Dict[str, Any]]) -> str:
    shares = [f"{row['exchange']} {row['inside']:.1%}" for row in accuracy if row['market_days'] == ALL_DAYS]
    return f" Test prices inside the band (target {Q_HIGH - Q_LOW:.0%}): {', '.join(shares)}." if shares else ""
