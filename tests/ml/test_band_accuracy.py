"""
tests/ml/test_band_accuracy.py — accuracy of the 10-Day Price Range on the training holdout

Covers:
  • pinball_loss against hand-worked values
  • the plain volatility range, the forecast errors and horizon_standard_error against hand-worked values
  • measure_band_accuracy: misses per side, one figure per date, day groups by volatility known at the
    forecast date and per exchange
  • save_band_accuracy / band_accuracy_text
"""

import numpy as np
import pandas as pd
import pytest

from db import database as _db_module
from ml.band_accuracy import (
    band_accuracy_text, horizon_standard_error, measure_band_accuracy, pinball_loss, plain_band_width, save_band_accuracy,
)
from ml.ml_features import WHOLE_DATE

pytestmark = pytest.mark.restore_tables("price_band_accuracy")


def _day(date, actuals, exchange="NYSE", volatility=0.2, q50=0.0, usual_return=0.0):
    return pd.DataFrame({
        "date": date, "exchange_group": exchange, "hist_vol_20": volatility,
        "actual": actuals, "q10": -0.1, "q50": q50, "q90": 0.1, "usual_return": usual_return,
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


def test_the_plain_range_is_the_volatility_scaled_to_the_horizon():
    # 1.2815516 (the 90% point of the normal distribution) * 0.2 * sqrt(10 / 252)
    assert plain_band_width(np.array([0.2]))[0] == pytest.approx(0.0510582, abs=1e-7)

    [row] = measure_band_accuracy(_day("2026-01-05", [-0.06, 0.0, 0.05, 0.2]))

    assert (row["plain_inside"], row["plain_below"], row["plain_above"]) == (0.5, 0.25, 0.25)
    width = 0.0510582
    low = [0.9 * (0.06 - width), 0.1 * width, 0.1 * (0.05 + width), 0.1 * (0.2 + width)]
    high = [0.1 * (width + 0.06), 0.1 * width, 0.1 * (width - 0.05), 0.9 * (0.2 - width)]
    assert row["plain_pinball_loss"] == pytest.approx((sum(low) + sum(high)) / 8, abs=1e-7)


def test_the_median_forecast_is_compared_with_no_change_and_with_the_usual_return():
    [row] = measure_band_accuracy(_day("2026-01-05", [0.05, -0.01], q50=0.02, usual_return=0.01))
    assert row["q50_error"] == pytest.approx(0.03)
    assert row["no_change_error"] == pytest.approx(0.03)
    assert row["usual_return_error"] == pytest.approx(0.03)
    [row] = measure_band_accuracy(_day("2026-01-05", [0.04, 0.02], q50=0.03, usual_return=-0.01))
    assert (row["q50_error"], row["no_change_error"], row["usual_return_error"]) == pytest.approx((0.01, 0.03, 0.04))


def test_the_standard_error_averages_the_variance_of_the_ten_non_overlapping_series():
    # Each of the 10 series is (0, 1): variance 0.5, over 2 outcomes 0.25, root 0.5.
    assert horizon_standard_error(np.array([0.0] * 10 + [1.0] * 10)) == pytest.approx(0.5)
    assert horizon_standard_error(np.zeros(19)) is None


def test_only_the_whole_period_has_a_standard_error_and_only_from_two_periods_on():
    days = pd.date_range("2026-01-01", periods=60).strftime("%Y-%m-%d")
    holdout = pd.concat([_day(day, [(0.0, 0.02, 0.01)[n // 20]], volatility=n, q50=0.02, usual_return=0.01)
                         for n, day in enumerate(days)])

    groups = _by_group(measure_band_accuracy(holdout))

    against_no_change = horizon_standard_error(np.array([0.02] * 20 + [-0.02] * 20 + [0.0] * 20))
    against_usual_return = horizon_standard_error(np.array([0.01] * 20 + [-0.01] * 20 + [0.01] * 20))
    assert against_no_change != pytest.approx(against_usual_return)
    assert groups["NYSE", "all"]["q50_vs_no_change_se"] == pytest.approx(against_no_change)
    assert groups["NYSE", "all"]["q50_vs_usual_return_se"] == pytest.approx(against_usual_return)
    for name in ("calm", "middle", "stressed"):
        assert groups["NYSE", name]["dates"] >= 20
        assert groups["NYSE", name]["q50_vs_no_change_se"] is None
        assert groups["NYSE", name]["q50_vs_usual_return_se"] is None
    [short] = measure_band_accuracy(_day("2026-01-05", [0.0]))
    assert short["q50_vs_no_change_se"] is None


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
    assert band_accuracy_text(accuracy) == " Test prices inside the range (target 80%): NYSE 75.0%."
    assert band_accuracy_text([]) == ""
