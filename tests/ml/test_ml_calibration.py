"""
tests/ml/test_ml_calibration.py — exchange-rank Beta calibration

Covers:
  • rank_quantile is uniform on (0, 1) within each date's exchange cross-section, ignores a shift of one
    exchange's raw scores, and ranks WHOLE_DATE rows against the whole date
  • fit_beta keeps a, b >= 0, is monotonic in u, returns ~0.5 when the outcome is independent of u, and
    recovers an increasing relationship
  • calibrate uses POOLED for WHOLE_DATE rows and unseen exchanges, the exchange's own parameters otherwise
  • ExchangeRankBetaEnsemble.probabilities is unaffected by a shift of one exchange's raw scores and spreads
    over many values instead of a plateau
"""

import numpy as np
import pandas as pd
import pytest

from ml.ml_calibration import (
    POOLED, ExchangeRankBetaEnsemble, apply_beta, calibrate, fit_beta, fit_exchange_calibrators, rank_quantile,
)
from ml.ml_features import WHOLE_DATE


def _frame(per_exchange=50, n_dates=3, exchanges=("A", "B")):
    dates, groups = [], []
    for d in range(n_dates):
        for exchange in exchanges:
            dates += [f"2026-01-{d + 1:02d}"] * per_exchange
            groups += [exchange] * per_exchange
    return pd.Series(dates), pd.Series(groups)


class TestRankQuantile:
    def test_is_uniform_within_each_date_and_exchange(self):
        dates, groups = _frame()
        raw = np.random.default_rng(0).normal(size=len(dates))
        u = pd.Series(rank_quantile(raw, dates, groups))
        n = 50
        expected = (np.arange(1, n + 1) - 0.5) / n
        for _, part in u.groupby([dates, groups]):
            assert np.sort(part.to_numpy()) == pytest.approx(expected)

    def test_a_constant_shift_of_one_exchange_leaves_its_ranks_unchanged(self):
        dates, groups = _frame()
        raw = np.random.default_rng(1).normal(size=len(dates))
        shifted = raw + np.where(groups == "B", 3.0, 0.0)
        assert rank_quantile(shifted, dates, groups) == pytest.approx(rank_quantile(raw, dates, groups))

    def test_whole_date_rows_are_ranked_against_the_whole_date(self):
        dates = pd.Series(["d"] * 6)
        groups = pd.Series(["A", "A", WHOLE_DATE, WHOLE_DATE, WHOLE_DATE, WHOLE_DATE])
        raw = np.array([10.0, 20.0, 1.0, 2.0, 30.0, 15.0])
        u = rank_quantile(raw, dates, groups)
        assert u[:2] == pytest.approx([0.25, 0.75])
        assert u[2:] == pytest.approx([(1 - 0.5) / 6, (2 - 0.5) / 6, (6 - 0.5) / 6, (4 - 0.5) / 6])


class TestFitBeta:
    @staticmethod
    def _data(slope, n=4000, seed=0):
        rng = np.random.default_rng(seed)
        u = rng.uniform(0.001, 0.999, n)
        p = 1.0 / (1.0 + np.exp(-slope * (u - 0.5)))
        return u, (rng.uniform(size=n) < p).astype(int)

    def test_parameters_are_non_negative_and_output_is_monotonic(self):
        u, y = self._data(slope=-4.0)
        a, b, c = fit_beta(u, y)
        assert a >= 0 and b >= 0
        grid = np.linspace(0.01, 0.99, 99)
        assert (np.diff(apply_beta((a, b, c), grid)) >= -1e-12).all()

    def test_an_outcome_independent_of_u_gives_probabilities_near_one_half(self):
        rng = np.random.default_rng(2)
        u = rng.uniform(0.001, 0.999, 4000)
        y = rng.integers(0, 2, 4000)
        probs = apply_beta(fit_beta(u, y), np.linspace(0.05, 0.95, 19))
        assert np.abs(probs - 0.5).max() < 0.06

    def test_recovers_an_increasing_relationship(self):
        u, y = self._data(slope=4.0)
        probs = apply_beta(fit_beta(u, y), np.array([0.05, 0.5, 0.95]))
        assert probs[0] < 0.4 < 0.6 < probs[2]
        assert probs[1] == pytest.approx(0.5, abs=0.06)


class TestCalibrate:
    CALIBRATORS = {POOLED: (1.0, 1.0, 0.0), "A": (2.0, 0.5, 1.0)}

    def test_whole_date_and_unknown_exchanges_use_pooled_and_known_exchanges_their_own(self):
        u = np.array([0.3, 0.3, 0.3])
        groups = pd.Series(["A", WHOLE_DATE, "UNSEEN"])
        probs = calibrate(self.CALIBRATORS, u, groups)
        assert probs[0] == pytest.approx(apply_beta(self.CALIBRATORS["A"], u[:1])[0])
        pooled = apply_beta(self.CALIBRATORS[POOLED], u[:1])[0]
        assert probs[1] == pytest.approx(pooled) and probs[2] == pytest.approx(pooled)
        assert probs[0] != pytest.approx(pooled)

    def test_fit_exchange_calibrators_has_pooled_and_one_entry_per_real_exchange(self):
        rng = np.random.default_rng(3)
        groups = pd.Series(["A"] * 100 + ["B"] * 100 + [WHOLE_DATE] * 50)
        u = rng.uniform(0.01, 0.99, 250)
        y = rng.integers(0, 2, 250)
        assert set(fit_exchange_calibrators(u, y, groups)) == {POOLED, "A", "B"}


class _Estimator:
    def __init__(self, column):
        self.column = column

    def predict_proba(self, X):
        p = X[self.column].to_numpy()
        return np.column_stack([1 - p, p])


class TestExchangeRankBetaEnsemble:
    def _ensemble(self):
        return ExchangeRankBetaEnsemble(
            [_Estimator("f1"), _Estimator("f2")],
            {POOLED: (1.0, 1.0, 0.0), "A": (1.0, 1.0, 0.0), "B": (1.5, 0.5, 0.2)}, "label",
        )

    def test_raw_scores_handed_in_are_used_instead_of_being_computed_again(self):
        dates, groups = _frame()
        rng = np.random.default_rng(5)
        X = pd.DataFrame({"f1": rng.uniform(size=len(dates)), "f2": rng.uniform(size=len(dates))})
        model = self._ensemble()
        raw = model.raw_scores(X)
        expected = model.probabilities(X, dates, groups)
        model.estimators_ = []
        assert model.probabilities(X, dates, groups, raw=raw) == pytest.approx(expected)

    def test_shifting_one_exchanges_raw_scores_does_not_change_its_probabilities(self):
        dates, groups = _frame()
        rng = np.random.default_rng(4)
        X = pd.DataFrame({"f1": rng.uniform(size=len(dates)), "f2": rng.uniform(size=len(dates))})
        shifted = X.copy()
        shifted.loc[groups == "B", ["f1", "f2"]] = (shifted.loc[groups == "B", ["f1", "f2"]] * 0.1 + 0.9).to_numpy()
        model = self._ensemble()
        assert model.probabilities(shifted, dates, groups) == pytest.approx(model.probabilities(X, dates, groups))

    def test_scores_do_not_plateau_on_a_single_value(self):
        dates, groups = _frame(per_exchange=100)
        rng = np.random.default_rng(5)
        X = pd.DataFrame({"f1": rng.uniform(size=len(dates)), "f2": rng.uniform(size=len(dates))})
        probs = self._ensemble().probabilities(X, dates, groups)
        assert ((probs > 0) & (probs < 1)).all()
        assert pd.Series(probs).round(4).value_counts(normalize=True).iloc[0] < 0.1

    def test_an_exchange_without_a_calibrator_is_scored_through_the_pooled_map(self):
        """An exchange that grew past ML_EXCHANGE_MIN_TICKERS after training has no calibrator of its own: its rows rank within their exchange and take POOLED."""
        dates = pd.Series([0] * 4)
        groups = pd.Series(["NEW"] * 4)
        X = pd.DataFrame({"f1": [0.1, 0.2, 0.3, 0.4], "f2": [0.1, 0.2, 0.3, 0.4]})
        model = ExchangeRankBetaEnsemble(
            [_Estimator("f1"), _Estimator("f2")], {POOLED: (2.0, 1.0, 0.1), "A": (0.5, 0.5, -1.0)}, "label",
        )
        u = np.array([0.125, 0.375, 0.625, 0.875])
        assert model.probabilities(X, dates, groups) == pytest.approx(apply_beta((2.0, 1.0, 0.1), u))
