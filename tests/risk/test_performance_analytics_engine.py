"""
Covers:
  • Per-metric pure helpers against synthetic pd.Series with analytically-known answers
  • assemble_performance_report() integration, seeding xray_returns_cache the same way
    tests/risk/test_xray_engine.py does (via database.create_account/add_transaction)
"""

import json
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from db import database as db
from db.database import create_account, add_transaction
from risk.xray_engine import BENCHMARK_SYMBOL, annualized_return, native_max_drawdown
from risk.performance_analytics_engine import (
    assemble_performance_report,
    compute_return_metrics,
    NOT_ENOUGH_DATA_WARNING,
    _calmar_ratio,
    _distribution_stats,
    _downside_deviation,
    _drawdown_stats,
    _max_consecutive,
    _monthly_heatmap_matrix,
    _monthly_returns,
    _omega_ratio,
    _profit_factor,
    _sortino_ratio,
    _win_loss_stats,
)

pytestmark = pytest.mark.restore_tables("account_transactions", "asset_profiles", "stock_signals", "xray_returns_cache")

T1 = "PAE_T1"


def _seed_stock_signal(ticker, price, currency):
    conn = db.get_connection()
    conn.execute(
        "INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency) VALUES (?, ?, ?)",
        (ticker, price, currency),
    )
    conn.commit()
    conn.close()


def _seed_asset_profile(ticker, sector, country, quote_type="EQUITY"):
    conn = db.get_connection()
    conn.execute(
        "INSERT OR REPLACE INTO asset_profiles (ticker, sector, country, quote_type) VALUES (?, ?, ?, ?)",
        (ticker, sector, country, quote_type),
    )
    conn.commit()
    conn.close()


def _seed_returns_cache(series_by_ticker, dates, last_updated="2026-06-03"):
    conn = db.get_connection()
    for ticker, rets in series_by_ticker.items():
        conn.execute(
            """INSERT OR REPLACE INTO xray_returns_cache
               (ticker, benchmark, last_updated, dates_json, returns_json)
               VALUES (?, ?, ?, ?, ?)""",
            (ticker, BENCHMARK_SYMBOL, last_updated, json.dumps(dates), json.dumps(rets)),
        )
    conn.commit()
    conn.close()


def _builtin_config(extra=None):
    cfg = {"GHOSTFOLIO_ACCOUNTS": {"active": []}, "BASE_CURRENCY": "GBP", "RISK_FREE_RATE": 0.045}
    cfg.update(extra or {})
    return cfg


def _dated_series(values, start="2025-01-01"):
    return pd.Series(values, index=pd.date_range(start, periods=len(values), freq="B"))


# ─────────────────────────────────────────────────────────────────────────────
# 1. Pure per-metric helpers — analytically-known answers
# ─────────────────────────────────────────────────────────────────────────────

class TestDownsideDeviation:
    def test_all_positive_returns_is_zero(self):
        assert _downside_deviation(pd.Series([0.01, 0.02, 0.03])) == 0.0

    def test_steady_equal_losses_are_risk(self):
        assert _downside_deviation(pd.Series([0.01, -0.02] * 20)) == pytest.approx(0.02 * np.sqrt(0.5 * 252))


class TestSortinoRatio:
    def test_no_downside_returns_none(self):
        rets = pd.Series([0.01] * 40)
        assert _sortino_ratio(rets, rf=0.045) is None

    def test_published_example_of_rollinger_and_hoffman(self):
        rets = pd.Series([0.17, 0.15, 0.23, -0.05, 0.12, 0.09, 0.13, -0.04])
        assert _sortino_ratio(rets, rf=0.0) / np.sqrt(252) == pytest.approx(4.417, abs=1e-3)

    def test_worked_example_with_a_risk_free_target(self):
        rets = pd.Series([0.02, -0.01, 0.015, -0.03, 0.005, -0.01, 0.01, -0.005, 0.0, 0.012])
        assert _sortino_ratio(rets, rf=0.045) == pytest.approx(0.1314 / 0.16985, abs=1e-3)


class TestOmegaRatio:
    def test_all_gains_returns_none(self):
        # No losses below the rf threshold → division by zero guarded → None
        rets = pd.Series([0.01] * 30)
        assert _omega_ratio(rets, rf=0.0) is None

    def test_balanced_gains_and_losses_near_one(self):
        rets = pd.Series([0.01, -0.01] * 20)
        result = _omega_ratio(rets, rf=0.0)
        assert result == pytest.approx(1.0, rel=0.05)


class TestProfitFactor:
    def test_no_losses_returns_none(self):
        assert _profit_factor(pd.Series([0.01, 0.02])) is None

    def test_double_the_gains_is_factor_two(self):
        rets = pd.Series([0.02, -0.01])
        assert _profit_factor(rets) == pytest.approx(2.0)


class TestCalmarRatio:
    def test_zero_drawdown_returns_none(self):
        assert _calmar_ratio(ann_return=0.1, max_dd=0.0) is None

    def test_known_ratio(self):
        assert _calmar_ratio(ann_return=0.20, max_dd=-0.10) == pytest.approx(2.0)


class TestDrawdownStats:
    def test_monotone_rising_has_zero_underwater_time(self):
        rets = _dated_series([0.01] * 10)
        cumulative = (1 + rets).cumprod()
        dd_series = cumulative / cumulative.cummax() - 1
        stats = _drawdown_stats(dd_series)
        assert stats["longest_drawdown_days"] == 0
        assert stats["time_underwater_days"] == 0
        assert stats["ulcer_index"] == 0.0

    def test_single_drawdown_has_nonzero_duration(self):
        # Up, then down for several days — a genuine underwater streak.
        rets = _dated_series([0.05, -0.01, -0.01, -0.01, -0.01, 0.02])
        cumulative = (1 + rets).cumprod()
        dd_series = cumulative / cumulative.cummax() - 1
        stats = _drawdown_stats(dd_series)
        assert stats["longest_drawdown_days"] > 0
        assert stats["ulcer_index"] > 0


    def test_duration_counts_from_the_peak_to_the_recovery(self):
        """Peak on Mon 6 Jan 2025, two days below it, recovered on Thu 9 Jan."""
        rets = _dated_series([0.05, -0.02, 0.01, 0.02], start="2025-01-06")
        stats = _drawdown_stats(native_max_drawdown(rets)[1])
        assert stats["longest_drawdown_days"] == 3
        assert stats["time_underwater_days"] == 0

    @pytest.mark.parametrize("seed", range(5))
    def test_longest_drawdown_is_never_shorter_than_the_current_one(self, seed):
        rets = _dated_series(np.random.default_rng(seed).normal(-0.0005, 0.01, 90).tolist())
        stats = _drawdown_stats(native_max_drawdown(rets)[1])
        assert stats["longest_drawdown_days"] >= stats["time_underwater_days"]


class TestWinLossStats:
    def test_all_wins(self):
        result = _win_loss_stats(pd.Series([0.01, 0.02, 0.03]))
        assert result["win_rate"] == 1.0
        assert result["avg_loss"] is None
        assert result["payoff_ratio"] is None

    def test_known_win_rate(self):
        rets = pd.Series([0.01, -0.01, 0.01, -0.01, 0.01])
        result = _win_loss_stats(rets)
        assert result["win_rate"] == pytest.approx(0.6)


class TestMaxConsecutive:
    def test_alternating_never_exceeds_one(self):
        rets = pd.Series([0.01, -0.01, 0.01, -0.01])
        result = _max_consecutive(rets)
        assert result["max_consecutive_wins"] == 1
        assert result["max_consecutive_losses"] == 1

    def test_streak_detected(self):
        rets = pd.Series([0.01, 0.01, 0.01, -0.01])
        result = _max_consecutive(rets)
        assert result["max_consecutive_wins"] == 3
        assert result["max_consecutive_losses"] == 1


class TestDistributionStats:
    def test_best_worst_day(self):
        rets = _dated_series([0.05, -0.03, 0.01, -0.001])
        result = _distribution_stats(rets)
        assert result["best_day"] == pytest.approx(0.05)
        assert result["worst_day"] == pytest.approx(-0.03)


class TestMonthlyReturnsAndHeatmap:
    def test_monthly_returns_compounds_within_month(self):
        rets = _dated_series([0.01, 0.01], start="2025-01-01")
        monthly = _monthly_returns(rets)
        assert len(monthly) == 1
        assert monthly.iloc[0] == pytest.approx((1.01 * 1.01) - 1)

    def test_heatmap_matrix_shape(self):
        rets = _dated_series([0.01] * 40, start="2025-01-01")
        hm = _monthly_heatmap_matrix(rets)
        assert hm["months"] == list(range(1, 13))
        assert len(hm["matrix"]) == len(hm["years"])
        assert all(len(row) == 12 for row in hm["matrix"])


# ─────────────────────────────────────────────────────────────────────────────
# 2. assemble_performance_report() — integration
# ─────────────────────────────────────────────────────────────────────────────

class TestComputeReturnMetrics:
    def _returns(self, days=252):
        rng = np.random.default_rng(21)
        return pd.Series(rng.normal(0.0005, 0.01, days), index=pd.bdate_range("2025-01-06", periods=days))

    def test_a_record_under_a_year_is_not_annualised(self):
        ann, metrics, _ = compute_return_metrics(self._returns(251), 0.04)
        ratios = metrics["risk_adjusted_ratios"]
        assert ann is None and ratios["sortino_ratio"] is None and ratios["calmar_ratio"] is None
        assert ratios["omega_ratio"] is not None and metrics["drawdown_analytics"]["max_drawdown"] < 0

    def test_the_caller_can_lower_the_annualising_floor(self):
        ann, metrics, _ = compute_return_metrics(self._returns(60), 0.04, min_annualised=30)
        assert ann is not None and metrics["risk_adjusted_ratios"]["sortino_ratio"] is not None

    def test_matches_the_individual_helpers(self):
        rets = self._returns()
        ann, metrics, drawdown = compute_return_metrics(rets, 0.04)
        assert ann == pytest.approx(annualized_return(rets))
        max_dd, curve = native_max_drawdown(rets)
        assert metrics["drawdown_analytics"]["max_drawdown"] == round(max_dd, 4)
        assert metrics["risk_adjusted_ratios"]["sortino_ratio"] == _sortino_ratio(rets, 0.04)
        assert metrics["risk_adjusted_ratios"]["calmar_ratio"] == _calmar_ratio(ann, max_dd)
        pd.testing.assert_series_equal(drawdown, curve)
        assert set(metrics) == {"risk_adjusted_ratios", "drawdown_analytics", "distribution_tail_stats", "win_loss_stats"}

    def test_hand_computed_drawdown(self):
        rets = pd.Series([0.1, -0.1] * 10, index=pd.bdate_range("2026-01-05", periods=20))
        ann, metrics, drawdown = compute_return_metrics(rets, 0.0)
        assert metrics["drawdown_analytics"]["max_drawdown"] == pytest.approx(0.99 ** 10 / 1.1 - 1, abs=1e-4)
        assert drawdown.iloc[0] == 0.0


class TestAssemblePerformanceReport:
    def test_not_enough_data_warns_and_leaves_metrics_none(self):
        _seed_stock_signal(T1, 100.0, "GBP")
        _seed_asset_profile(T1, "Technology", "United States")
        aid = create_account("PaeNoDataAcc", "GBP")
        add_transaction(aid, "Buy", "2026-01-05", ticker=T1, currency="GBP",
                         quantity=10, unit_price=80, exchange_rate=1.0)

        with patch("risk.xray_engine.load_config", return_value=_builtin_config()), \
             patch("risk.performance_analytics_engine.load_config", return_value=_builtin_config()):
            report = assemble_performance_report(f"acct:{aid}")

        assert report["status"] == "success"
        assert report["metrics"] is None
        assert NOT_ENOUGH_DATA_WARNING in report["data_warnings"]

    @pytest.mark.parametrize("days, has_metrics", [(12, False), (60, True)])
    def test_a_short_window_reports_its_days_and_names_the_shortest_history(self, days, has_metrics):
        _seed_stock_signal(T1, 100.0, "GBP")
        _seed_asset_profile(T1, "Technology", "United States")
        aid = create_account(f"PaeShortAcc{days}", "GBP")
        add_transaction(aid, "Buy", "2026-01-05", ticker=T1, currency="GBP",
                         quantity=10, unit_price=80, exchange_rate=1.0)
        dates = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2025-01-06", periods=300)]
        rets = np.random.default_rng(3).normal(0.0004, 0.01, 300).tolist()
        _seed_returns_cache({BENCHMARK_SYMBOL: rets}, dates)
        _seed_returns_cache({T1: rets[-days:]}, dates[-days:])

        with patch("risk.xray_engine.load_config", return_value=_builtin_config()), \
             patch("risk.performance_analytics_engine.load_config", return_value=_builtin_config()):
            report = assemble_performance_report(f"acct:{aid}")

        assert report["return_days"] == days and report["annualized_return"] is None
        assert (report["metrics"] is not None) is has_metrics
        assert any(T1 in w and f"only {days} days" in w for w in report["data_warnings"])

    def test_empty_scope_returns_error_status(self):
        aid = create_account("PaeEmptyAcc", "GBP")
        with patch("risk.xray_engine.load_config", return_value=_builtin_config()):
            report = assemble_performance_report(f"acct:{aid}")
        assert report["status"] == "error"

    def test_full_report_populates_all_metric_groups(self):
        _seed_stock_signal(T1, 100.0, "GBP")
        _seed_asset_profile(T1, "Technology", "United States")
        aid = create_account("PaeFullAcc", "GBP")
        add_transaction(aid, "Buy", "2026-01-05", ticker=T1, currency="GBP",
                         quantity=10, unit_price=80, exchange_rate=1.0)

        rng = np.random.default_rng(21)
        t1_rets = rng.normal(0.0004, 0.012, 252).tolist()
        bench_rets = rng.normal(0.0003, 0.007, 252).tolist()
        dates = [f"2025-{(i // 21) + 1:02d}-{(i % 21) + 1:02d}" for i in range(252)]
        _seed_returns_cache({T1: t1_rets, BENCHMARK_SYMBOL: bench_rets}, dates)

        with patch("risk.xray_engine.load_config", return_value=_builtin_config()), \
             patch("risk.performance_analytics_engine.load_config", return_value=_builtin_config()):
            report = assemble_performance_report(f"acct:{aid}")

        assert report["status"] == "success"
        assert report["annualized_return"] is not None
        assert report["return_days"] == 252
        for group in ("risk_adjusted_ratios", "drawdown_analytics",
                      "distribution_tail_stats", "win_loss_stats"):
            assert group in report["metrics"]
        for chart in ("underwater", "cumulative_growth", "monthly_heatmap", "histogram"):
            assert chart in report["charts"]
        assert len(report["charts"]["underwater"]) == 252
        assert len(report["charts"]["histogram"]["returns"]) == 252
