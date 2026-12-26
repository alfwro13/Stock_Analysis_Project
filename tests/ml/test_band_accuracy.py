"""
tests/ml/test_band_accuracy.py — accuracy of the Q10/Q90 price bands on the training holdout

Covers:
  • pinball_loss against hand-worked values
  • measure_band_accuracy: misses per side, one figure per date, day groups by volatility known at the
    forecast date and per exchange
  • save_band_accuracy / band_accuracy_text
"""

import numpy as np
import pandas as pd
import pytest

from db import database as _db_module
from ml.band_accuracy import band_accuracy_text, measure_band_accuracy, pinball_loss, save_band_accuracy
from ml.ml_features import WHOLE_DATE

pytestmark = pytest.mark.restore_tables("price_band_accuracy")


def _day(date, actuals, exchange="NYSE", volatility=0.2):
    return pd.DataFrame({
        "date": date, "exchange_group": exchange, "hist_vol_20": volatility,
        "actual": actuals, "q10": -0.1, "q90": 0.1,
    })


def _by_group(accuracy):
    return {(row["exchange"], row["market_days"]): row for row in accuracy}


def test_pinball_loss_weighs_the_two_sides_of_a_miss_by_the_quantile():
    actual = np.array([0.0, -0.3])
    assert pinball_loss(actual, np.array([-0.1, -0.1]), 0.10).tolist() == pytest.approx([0.01, 0.18])
    assert pinball_loss(actual, np.array([0.1, 0.1]), 0.90).tolist() == pytest.approx([0.01, 0.04])


def test_misses_are_counted_per_side_and_each_date_counts_once():
    holdout = pd.concat([_day("2026-01-05", [-0.2, 0.0]), _day("2026-01-06", [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.3])])

    [row] = measure_band_accuracy(holdout)

    assert (row["market_days"], row["dates"], row["rows"]) == ("all", 2, 10)
    assert (row["first_date"], row["last_date"]) == ("2026-01-05", "2026-01-06")
    assert row["below_q10"] == pytest.approx(0.25)
    assert row["above_q90"] == pytest.approx(1 / 16)
    assert row["inside"] == pytest.approx(1 - 0.25 - 1 / 16)


def test_a_price_on_the_edge_of_the_band_is_inside():
    [row] = measure_band_accuracy(_day("2026-01-05", [-0.1, 0.1]))
    assert row["inside"] == 1.0


def test_days_are_grouped_per_exchange_by_volatility_at_the_forecast_date_not_by_the_later_move():
    holdout = pd.concat(
        [_day(f"2026-01-{d:02d}", [-0.5 if d == 5 else 0.0], volatility=v) for d, v in zip(range(5, 11), (0.1, 0.1, 0.2, 0.2, 0.9, 0.9))]
        + [_day(f"2026-01-{d:02d}", [-0.5 if d == 5 else 0.0], "LSE", v) for d, v in zip(range(5, 11), (0.9, 0.9, 0.2, 0.2, 0.1, 0.1))]
    )

    groups = _by_group(measure_band_accuracy(holdout))

    assert {k: v["dates"] for k, v in groups.items()} == {
        (exchange, days): 6 if days == "all" else 2 for exchange in ("NYSE", "LSE") for days in ("all", "calm", "middle", "stressed")
    }
    assert groups["NYSE", "calm"]["below_q10"] == groups["LSE", "stressed"]["below_q10"] == 0.5
    assert groups["NYSE", "stressed"]["below_q10"] == groups["LSE", "calm"]["below_q10"] == 0.0


def test_tickers_judged_against_the_whole_date_are_no_exchange():
    holdout = pd.concat([_day("2026-01-05", [0.0]), _day("2026-01-05", [0.9], WHOLE_DATE)])
    assert [row["exchange"] for row in measure_band_accuracy(holdout)] == ["NYSE"]


def test_saved_rows_read_back_and_the_text_names_each_exchange_once():
    accuracy = measure_band_accuracy(pd.concat([_day(f"2026-01-0{d}", [0.0, 0.0, 0.0, -0.2], volatility=d) for d in range(5, 9)]))
    save_band_accuracy(accuracy)

    conn = None
    try:
        conn = _db_module.get_connection()
        rows = [dict(r) for r in conn.execute("SELECT * FROM price_band_accuracy")]
    finally:
        if conn:
            conn.close()
    assert len({r["trained_at"] for r in rows}) == 1
    assert _by_group(rows) == {k: {"trained_at": rows[0]["trained_at"], **v} for k, v in _by_group(accuracy).items()}
    assert band_accuracy_text(accuracy) == " Test prices inside the band (target 80%): NYSE 75.0%."
    assert band_accuracy_text([]) == ""
