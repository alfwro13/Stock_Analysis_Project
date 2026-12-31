"""
tests/test_portfolio_optimizer_engine.py — Portfolio Optimizer engine tests

Covers:
  • Closed-form Min-Variance weights and frontier against analytically-known answers
  • Singular-matrix pseudo-inverse fallback
  • Negative-weight surfacing (never clipped)
  • The shrunk covariance that chooses long-only Steadiest Mix weights, while every shown volatility
    stays on the plain one
  • The two-tier returns-matrix read (xray_returns_cache + parquet fallback for
    never-held/Watchlist-only tickers)
  • optimize_portfolio()/list_candidates() integration, seeding data the same way
    tests/risk/test_performance_analytics_engine.py does
"""

import json
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from db import database as db
from db.database import create_account, add_transaction
from db.account_store import get_watchlist_account, add_watchlist_item, remove_watchlist_ticker
from risk.xray_engine import BENCHMARK_SYMBOL
from backtesting.portfolio_optimizer_engine import (
    MIN_TICKERS_WARNING,
    MODE_LONG_ONLY,
    NOT_ENOUGH_DATA_WARNING,
    cap_infeasible_warning,
    _drop_short_history,
    _history_days,
    _long_only_frontier,
    _unconstrained_frontier,
    _unconstrained_min_variance,
    _long_only_min_variance,
    cap_is_infeasible,
    long_only_max_sharpe,
    long_only_steadiest_mix,
    _max_return_weights,
    _returns_matrix_for_candidates,
    _validated_solution,
    list_candidates,
    optimize_portfolio,
    steadier_covariance,
)

pytestmark = [pytest.mark.restore_tables("watchlist_target_changes", "account_transactions", "asset_profiles", "xray_returns_cache", "data_source_call_log", "data_source_call_stats", "macro_indicators"), pytest.mark.usefixtures("offline_yahoo")]

T1 = "POE_T1"
T2 = "POE_T2"
T3 = "POE_T3"
RM_T1 = "POE_RM_T1"
RM_T2 = "POE_RM_T2"
RM_T3 = "POE_RM_T3"
FX_T1 = "POE_FX_T1"
FX_T2 = "POE_FX_T2"
FX_T3 = "POE_FX_T3"
FX_T4 = "POE_FX_T4"


def _seed_asset_profile(ticker, company_name, quote_type="EQUITY"):
    conn = db.get_connection()
    conn.execute(
        "INSERT OR REPLACE INTO asset_profiles (ticker, company_name, quote_type) VALUES (?, ?, ?)",
        (ticker, company_name, quote_type),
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


def _bdate_strings(n, start="2025-01-01"):
    return [d.strftime("%Y-%m-%d") for d in pd.bdate_range(start, periods=n)]


@pytest.fixture(autouse=True)
def _base_currency_quotes():
    with patch("backtesting.portfolio_optimizer_engine.native_currencies", side_effect=lambda tickers: {t: "GBP" for t in tickers}):
        yield


# ─────────────────────────────────────────────────────────────────────────────
# 1. Closed-form Min-Variance and frontier — analytically-known answers
# ─────────────────────────────────────────────────────────────────────────────

class TestUnconstrainedMinVariance:
    def test_min_variance_is_inverse_variance_weighted(self):
        # Uncorrelated assets: MV weight ratio = inverse-variance ratio (sigma1^2=1, sigma2^2=4).
        w_mv, _, warnings = _unconstrained_min_variance(np.array([0.1, 0.1]), np.diag([1.0, 4.0]))
        assert w_mv == pytest.approx([0.8, 0.2], abs=1e-4)
        assert warnings == []

    def test_negative_weight_is_not_clipped(self):
        # raw = inv(cov) @ 1 is proportional to [4 - 1.8, 1 - 1.8] = [2.2, -0.8].
        w_mv, _, _ = _unconstrained_min_variance(np.array([0.1, 0.1]), np.array([[1.0, 1.8], [1.8, 4.0]]))
        assert w_mv == pytest.approx([2.2 / 1.4, -0.8 / 1.4], abs=1e-4)

    def test_singular_matrix_falls_back_to_pseudo_inverse(self):
        with patch("numpy.linalg.inv", side_effect=np.linalg.LinAlgError):
            w_mv, _, warnings = _unconstrained_min_variance(np.array([0.1, 0.1]), np.ones((2, 2)))
        assert sum(w_mv) == pytest.approx(1.0)
        assert any("pseudo-inverse fallback" in w for w in warnings)


class TestUnconstrainedFrontier:
    def _points(self, mu, cov):
        w_mv, shift, _ = _unconstrained_min_variance(mu, cov)
        return w_mv, shift, _unconstrained_frontier(w_mv, shift, mu, cov)

    def test_two_uncorrelated_assets_end_at_the_better_ticker(self):
        """With two tickers the return target fixes the mix, so the last point is 100% of the 20% ticker."""
        _, shift, points = self._points(np.array([0.1, 0.2]), np.diag([0.01, 0.04]))
        assert shift.sum() == pytest.approx(0.0, abs=1e-9)
        assert points[0] == {"return": 0.12, "volatility": pytest.approx(0.0894, abs=1e-4)}
        assert points[-1] == {"return": 0.2, "volatility": 0.2}

    @pytest.mark.parametrize("shift_mu", [0.0, -0.6])
    def test_curve_rises_and_is_never_beaten_by_a_random_mix(self, shift_mu):
        """Returns all below the risk-free rate (or below zero) must not flip the curve (E9)."""
        mu, cov = _random_problem(5)
        mu = mu + shift_mu
        w_mv, _, points = self._points(mu, cov)
        returns = [p["return"] for p in points]
        vols = [p["volatility"] for p in points]
        assert len(points) == 25
        assert returns == sorted(returns) and vols == sorted(vols)
        assert returns[0] == pytest.approx(float(w_mv @ mu), abs=1e-4)
        assert returns[-1] == pytest.approx(float(mu.max()), abs=1e-4)
        rng = np.random.default_rng(4)
        for w in rng.dirichlet(np.ones(5), 200):
            if w @ mu >= returns[0]:
                assert (w @ cov @ w) ** 0.5 >= np.interp(w @ mu, returns, vols) - 1e-3

    def test_equal_returns_collapse_to_the_min_variance_point(self):
        assert len(self._points(np.array([0.1, 0.1]), np.diag([0.01, 0.04]))[2]) == 1

    def test_nearly_equal_returns_do_not_explode(self):
        points = self._points(np.array([0.1, 0.1 + 1e-5]), np.diag([0.01, 0.04]))[2]
        assert max(p["volatility"] for p in points) <= 0.2 + 1e-4

    def test_short_positions_lifting_min_variance_above_every_ticker_still_draws_a_curve(self):
        mu = np.array([0.2, 0.0])
        w_mv, _, points = self._points(mu, np.array([[0.01, 0.018], [0.018, 0.04]]))
        assert w_mv @ mu > mu.max()
        assert len(points) == 25 and points[-1]["return"] > points[0]["return"]


# ─────────────────────────────────────────────────────────────────────────────
# 2. _returns_matrix_for_candidates — cache + parquet fallback merge
# ─────────────────────────────────────────────────────────────────────────────

class TestReturnsMatrixForCandidates:
    def test_all_cached_returns_combined_df(self):
        dates = _bdate_strings(40)
        rng = np.random.default_rng(1)
        _seed_returns_cache(
            {RM_T1: rng.normal(0, 0.01, 40).tolist(), RM_T2: rng.normal(0, 0.01, 40).tolist()}, dates
        )
        df, warnings, _ = _returns_matrix_for_candidates([RM_T1, RM_T2])
        assert df is not None
        assert set(df.columns) == {RM_T1, RM_T2}
        assert len(df) >= 30

    def test_missing_ticker_falls_back_to_parquet(self):
        dates = _bdate_strings(40)
        rng = np.random.default_rng(2)
        _seed_returns_cache({RM_T1: rng.normal(0, 0.01, 40).tolist()}, dates)

        parquet_index = pd.bdate_range("2025-01-01", periods=40)
        fallback_df = pd.DataFrame(
            {RM_T3: rng.normal(0, 0.01, 40)}, index=parquet_index
        )
        with patch(
            "backtesting.portfolio_optimizer_engine.fetch_close_returns_from_parquet",
            return_value=fallback_df,
        ):
            df, warnings, _ = _returns_matrix_for_candidates([RM_T1, RM_T3])

        assert df is not None
        assert set(df.columns) == {RM_T1, RM_T3}

    def test_an_uncached_ticker_keeps_a_day_only_a_cached_one_trades(self):
        index = pd.bdate_range("2024-12-31", periods=41)
        dates = [d.strftime("%Y-%m-%d") for d in index[1:]]
        _seed_returns_cache({RM_T1: np.random.default_rng(3).normal(0, 0.01, 40).tolist()}, dates)
        close = pd.Series(np.linspace(100.0, 140.0, 41), index=index)
        holiday = index[20]
        frames = {RM_T1: close, RM_T3: close.drop(holiday)}
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history",
                   side_effect=lambda t, **_: pd.DataFrame({"Close": frames[t]})):
            df, _, _ = _returns_matrix_for_candidates([RM_T1, RM_T3])

        assert df.at[holiday, RM_T3] == 0
        assert df.at[index[21], RM_T3] == pytest.approx(close.iloc[21] / close.iloc[19] - 1)

    def test_short_history_ticker_removed_and_named(self):
        dates = _bdate_strings(60)
        rng = np.random.default_rng(4)
        _seed_returns_cache(
            {RM_T1: rng.normal(0, 0.01, 60).tolist(), RM_T2: rng.normal(0, 0.01, 60).tolist()}, dates
        )
        short = pd.Series(rng.normal(0, 0.01, 10), index=pd.to_datetime(dates[-10:]))
        fallback_df = pd.DataFrame({"POE_RM_SHORT": short}, index=pd.to_datetime(dates))
        with patch(
            "backtesting.portfolio_optimizer_engine.fetch_close_returns_from_parquet",
            return_value=fallback_df,
        ):
            df, _, removed = _returns_matrix_for_candidates([RM_T1, RM_T2, "POE_RM_SHORT"])

        assert df is not None
        assert set(df.columns) == {RM_T1, RM_T2}
        assert removed == [("POE_RM_SHORT", 10)]

    def test_no_data_anywhere_returns_none(self):
        with patch(
            "backtesting.portfolio_optimizer_engine.fetch_close_returns_from_parquet",
            return_value=pd.DataFrame(),
        ):
            df, warnings, _ = _returns_matrix_for_candidates(["NOPE1", "NOPE2"])
        assert df is None


class TestReturnsMatrixCurrencyConversion:
    def _fx(self, level_for_dates, dates):
        return pd.Series(level_for_dates, index=pd.to_datetime(dates))

    def test_usd_series_is_compounded_with_the_dated_fx_move(self):
        dates = _bdate_strings(40)
        rng = np.random.default_rng(11)
        gbp = rng.normal(0, 0.01, 40)
        usd = rng.normal(0, 0.01, 40)
        _seed_returns_cache({FX_T1: gbp.tolist(), FX_T2: usd.tolist()}, dates)
        fx_levels = 0.8 * np.cumprod(1 + rng.normal(0, 0.004, 40))
        fx_close = self._fx(fx_levels, dates)
        quotes = {FX_T1: "GBP", FX_T2: "USD"}
        with patch("backtesting.portfolio_optimizer_engine.native_currencies", return_value=quotes), \
             patch("backtesting.portfolio_optimizer_engine._cached_fx_close", return_value=fx_close) as loader:
            df, warnings, _ = _returns_matrix_for_candidates([FX_T1, FX_T2])
        loader.assert_called_once_with("USDGBP=X")
        assert df is not None and warnings == []
        expected = (1 + usd[1:]) * (fx_levels[1:] / fx_levels[:-1]) - 1
        assert df[FX_T2].to_numpy() == pytest.approx(expected)
        assert df[FX_T1].to_numpy() == pytest.approx(gbp[1:])

    def test_pence_and_pound_quotes_need_no_fx(self):
        dates = _bdate_strings(40)
        rng = np.random.default_rng(12)
        _seed_returns_cache({FX_T1: rng.normal(0, 0.01, 40).tolist(), FX_T2: rng.normal(0, 0.01, 40).tolist()}, dates)
        with patch("backtesting.portfolio_optimizer_engine.native_currencies", return_value={FX_T1: "GBp", FX_T2: "GBP"}), \
             patch("backtesting.portfolio_optimizer_engine._cached_fx_close") as loader:
            df, warnings, _ = _returns_matrix_for_candidates([FX_T1, FX_T2])
        loader.assert_not_called()
        assert df is not None and len(df) == 40

    def test_missing_fx_history_excludes_the_ticker_with_a_reason(self):
        dates = _bdate_strings(40)
        rng = np.random.default_rng(13)
        _seed_returns_cache({FX_T1: rng.normal(0, 0.01, 40).tolist(), FX_T2: rng.normal(0, 0.01, 40).tolist(),
                             FX_T3: rng.normal(0, 0.01, 40).tolist()}, dates)
        quotes = {FX_T1: "GBP", FX_T2: "GBP", FX_T3: "EUR"}
        with patch("backtesting.portfolio_optimizer_engine.native_currencies", return_value=quotes), \
             patch("backtesting.portfolio_optimizer_engine._cached_fx_close", return_value=None), \
             patch("backtesting.portfolio_optimizer_engine.fetch_close_returns_from_parquet", return_value=pd.DataFrame()) as fallback:
            df, warnings, _ = _returns_matrix_for_candidates([FX_T1, FX_T2, FX_T3])
        assert set(df.columns) == {FX_T1, FX_T2}
        assert any(FX_T3 in w and "EURGBP=X" in w for w in warnings)
        fallback.assert_not_called()

    def test_unknown_quote_currency_is_excluded_not_assumed(self):
        dates = _bdate_strings(40)
        rng = np.random.default_rng(14)
        _seed_returns_cache({FX_T1: rng.normal(0, 0.01, 40).tolist(), FX_T2: rng.normal(0, 0.01, 40).tolist(),
                             FX_T3: rng.normal(0, 0.01, 40).tolist()}, dates)
        with patch("backtesting.portfolio_optimizer_engine.native_currencies", return_value={FX_T1: "GBP", FX_T2: "GBP"}):
            df, warnings, _ = _returns_matrix_for_candidates([FX_T1, FX_T2, FX_T3])
        assert set(df.columns) == {FX_T1, FX_T2}
        assert any(FX_T3 in w and "unknown" in w for w in warnings)

    def test_parquet_fallback_converts_prices_before_returns(self):
        dates = _bdate_strings(40)
        rng = np.random.default_rng(15)
        _seed_returns_cache({FX_T1: rng.normal(0, 0.01, 40).tolist(), FX_T2: rng.normal(0, 0.01, 40).tolist()}, dates)
        index = pd.bdate_range("2025-01-01", periods=41)
        usd_close = pd.Series(100 * np.cumprod(1 + rng.normal(0, 0.01, 41)), index=index)
        fx_close = pd.Series(0.8 * np.cumprod(1 + rng.normal(0, 0.004, 41)), index=index)
        history = pd.DataFrame({"Close": usd_close})
        quotes = {FX_T1: "GBP", FX_T2: "GBP", FX_T4: "USD"}
        with patch("backtesting.portfolio_optimizer_engine.native_currencies", return_value=quotes), \
             patch("backtesting.portfolio_optimizer_engine._cached_fx_close", return_value=fx_close), \
             patch("helpers.price_history_helpers.load_or_fetch_daily_history", return_value=history):
            df, warnings, _ = _returns_matrix_for_candidates([FX_T1, FX_T2, FX_T4])
        expected = (usd_close * fx_close).pct_change().dropna()
        assert df[FX_T4].to_numpy() == pytest.approx(expected.reindex(df.index).to_numpy())


# ─────────────────────────────────────────────────────────────────────────────
# 3. optimize_portfolio() / list_candidates() — integration
# ─────────────────────────────────────────────────────────────────────────────

class TestOptimizePortfolio:
    def test_empty_scope_returns_error(self):
        aid = create_account("PoeEmptyAcc", "GBP")
        with patch("risk.xray_engine.load_config", return_value=_builtin_config()):
            report = optimize_portfolio(f"acct:{aid}")
        assert report["status"] == "error"

    def test_fewer_than_two_tickers_warns(self):
        _seed_asset_profile(T1, "Company One")
        aid = create_account("PoeOneTickerAcc", "GBP")
        add_transaction(aid, "Buy", "2026-01-05", ticker=T1, currency="GBP",
                         quantity=10, unit_price=80, exchange_rate=1.0)
        with patch("risk.xray_engine.load_config", return_value=_builtin_config()), \
             patch("backtesting.portfolio_optimizer_engine.load_config", return_value=_builtin_config()):
            report = optimize_portfolio(f"acct:{aid}")
        assert report["status"] == "success"
        assert report["weights"] is None
        assert MIN_TICKERS_WARNING in report["data_warnings"]

    def test_not_enough_history_warns(self):
        _seed_asset_profile(T1, "Company One")
        _seed_asset_profile(T2, "Company Two")
        aid = create_account("PoeNoHistoryAcc", "GBP")
        add_transaction(aid, "Buy", "2026-01-05", ticker=T1, currency="GBP",
                         quantity=10, unit_price=80, exchange_rate=1.0)
        add_transaction(aid, "Buy", "2026-01-05", ticker=T2, currency="GBP",
                         quantity=5, unit_price=50, exchange_rate=1.0)
        with patch("risk.xray_engine.load_config", return_value=_builtin_config()), \
             patch("backtesting.portfolio_optimizer_engine.load_config", return_value=_builtin_config()):
            report = optimize_portfolio(f"acct:{aid}")
        assert report["status"] == "success"
        assert report["weights"] is None
        assert NOT_ENOUGH_DATA_WARNING in report["data_warnings"]

    def test_full_report_includes_weights_and_frontier(self):
        _seed_asset_profile(T1, "Company One")
        _seed_asset_profile(T2, "Company Two")
        aid = create_account("PoeFullAcc", "GBP")
        add_transaction(aid, "Buy", "2026-01-05", ticker=T1, currency="GBP",
                         quantity=10, unit_price=80, exchange_rate=1.0)
        add_transaction(aid, "Buy", "2026-01-05", ticker=T2, currency="GBP",
                         quantity=5, unit_price=50, exchange_rate=1.0)

        rng = np.random.default_rng(7)
        dates = _bdate_strings(252)
        _seed_returns_cache(
            {T1: rng.normal(0.0004, 0.012, 252).tolist(), T2: rng.normal(0.0003, 0.009, 252).tolist()},
            dates,
        )

        with patch("risk.xray_engine.load_config", return_value=_builtin_config()), \
             patch("backtesting.portfolio_optimizer_engine.load_config", return_value=_builtin_config()):
            report = optimize_portfolio(f"acct:{aid}")

        assert report["status"] == "success"
        assert len(report["weights"]) == 2
        symbols = {w["symbol"] for w in report["weights"]}
        assert symbols == {T1, T2}
        for w in report["weights"]:
            assert w["suggested_weight_mv"] is not None
            assert w["current_weight"] > 0
            assert w["is_new_addition"] is False
        assert report["efficient_frontier"] is not None
        assert len(report["efficient_frontier"]["points"]) == 25
        assert report["efficient_frontier"]["current"] is not None
        assert "return" in report["efficient_frontier"]["current"]
        assert "volatility" in report["efficient_frontier"]["current"]

    def test_watchlist_only_ticker_included_with_zero_current_weight(self):
        _seed_asset_profile(T1, "Company One")
        _seed_asset_profile(T3, "Company Three")
        aid = create_account("PoeWatchlistAcc", "GBP")
        add_transaction(aid, "Buy", "2026-01-05", ticker=T1, currency="GBP",
                         quantity=10, unit_price=80, exchange_rate=1.0)

        rng = np.random.default_rng(9)
        dates = _bdate_strings(252)
        _seed_returns_cache(
            {T1: rng.normal(0.0004, 0.012, 252).tolist(), T3: rng.normal(0.0003, 0.009, 252).tolist()},
            dates,
        )

        with patch("risk.xray_engine.load_config", return_value=_builtin_config()), \
             patch("backtesting.portfolio_optimizer_engine.load_config", return_value=_builtin_config()):
            report = optimize_portfolio(f"acct:{aid}", include_tickers=[T1, T3])

        assert report["status"] == "success"
        by_symbol = {w["symbol"]: w for w in report["weights"]}
        assert by_symbol[T3]["current_weight"] == 0.0
        assert by_symbol[T3]["is_new_addition"] is True
        assert by_symbol[T1]["current_weight"] > 0

    def test_list_candidates_marks_held_and_watchlist(self):
        _seed_asset_profile(T1, "Company One")
        _seed_asset_profile(T2, "Company Two")
        aid = create_account("PoeCandidatesAcc", "GBP")
        add_transaction(aid, "Buy", "2026-01-05", ticker=T1, currency="GBP",
                         quantity=10, unit_price=80, exchange_rate=1.0)

        watchlist_account = get_watchlist_account()
        add_watchlist_item(watchlist_account["id"], T2, company_name="Company Two")
        try:
            with patch("risk.xray_engine.load_config", return_value=_builtin_config()):
                result = list_candidates(f"acct:{aid}")

            assert result["status"] == "success"
            by_symbol = {c["symbol"]: c for c in result["candidates"]}
            assert by_symbol[T1]["held"] is True
            assert by_symbol[T1]["current_weight"] > 0
            assert by_symbol[T2]["held"] is False
            assert by_symbol[T2]["current_weight"] == 0.0
            assert all(isinstance(c["history_days"], int) for c in result["candidates"])
        finally:
            remove_watchlist_ticker(watchlist_account["id"], T2)


# ─────────────────────────────────────────────────────────────────────────────
# 4. Long-Only solver helpers — hand-computable answers and invariants
# ─────────────────────────────────────────────────────────────────────────────

def _random_problem(n, seed=3):
    rng = np.random.default_rng(seed)
    rets = rng.normal(0.0005, 0.01, (252, n)) * np.linspace(0.5, 2.0, n)
    return rets.mean(axis=0) * 252, np.cov(rets.T) * 252


def _linked_returns(n_days=60, seed=6):
    """Five tickers driven by one common factor, so that shrinking their links changes the solved mix."""
    rng = np.random.default_rng(seed)
    factor = rng.normal(0, 0.01, (n_days, 1))
    betas = np.array([0.4, 0.7, 1.0, 1.3, 1.6])
    own = rng.normal(0, [0.004, 0.005, 0.006, 0.007, 0.008], (n_days, 5))
    return pd.DataFrame(0.0004 + factor * betas + own, columns=[f"T{i}" for i in range(5)])


def _volatility(w, cov):
    return float(np.sqrt(w @ cov @ w))


def _assert_feasible(w, cap, budget):
    assert w is not None
    assert np.all(np.isfinite(w))
    assert w.sum() == pytest.approx(budget, abs=1e-6)
    assert w.min() >= 0.0
    assert w.max() <= cap + 1e-9


class TestLongOnlyHelpers:
    def test_min_variance_uncapped_matches_inverse_variance(self):
        w = _long_only_min_variance(np.diag([1.0, 4.0]), cap=1.0, budget=1.0)
        assert w == pytest.approx([0.8, 0.2], abs=1e-6)

    def test_min_variance_binding_cap(self):
        w = _long_only_min_variance(np.diag([1.0, 4.0]), cap=0.6, budget=1.0)
        assert w == pytest.approx([0.6, 0.4], abs=1e-6)

    def test_min_variance_with_cash_reserve_scales_budget(self):
        w = _long_only_min_variance(np.diag([1.0, 4.0]), cap=1.0, budget=0.8)
        assert w == pytest.approx([0.64, 0.16], abs=1e-6)

    def test_max_sharpe_two_assets_matches_closed_form_when_long(self):
        w, warning = long_only_max_sharpe(
            np.array([0.1, 0.2]), np.diag([1.0, 4.0]), rf=0.0, cap=1.0, budget=1.0
        )
        assert warning is None
        assert w == pytest.approx([2 / 3, 1 / 3], abs=1e-5)

    def test_max_sharpe_never_shorts_a_losing_ticker(self):
        mu, cov = np.array([-0.05, 0.2]), np.eye(2)
        w, warning = long_only_max_sharpe(mu, cov, rf=0.0, cap=1.0, budget=1.0)
        assert warning is None
        assert w == pytest.approx([0.0, 1.0], abs=1e-6)

    def test_max_sharpe_unavailable_when_no_mix_beats_risk_free(self):
        w, warning = long_only_max_sharpe(
            np.array([0.01, 0.02]), np.eye(2), rf=0.05, cap=1.0, budget=1.0
        )
        assert w is None
        assert "above the risk-free rate" in warning

    def test_max_sharpe_unavailable_when_cap_forces_negative_excess(self):
        # Only 20% may go to the single positive-excess ticker; the rest must sit in losers.
        mu = np.array([0.30, -0.10, -0.10, -0.10, -0.10])
        w, warning = long_only_max_sharpe(mu, np.eye(5), rf=0.0, cap=0.2, budget=1.0)
        assert w is None
        assert "above the risk-free rate" in warning

    def test_max_sharpe_unavailable_for_zero_volatility_solution(self):
        w, warning = long_only_max_sharpe(
            np.array([0.10, 0.05]), np.diag([0.0, 1.0]), rf=0.0, cap=1.0, budget=1.0
        )
        assert w is None
        assert "zero historical volatility" in warning

    def test_min_variance_handles_singular_covariance(self):
        w = _long_only_min_variance(np.array([[1.0, 1.0], [1.0, 1.0]]), cap=1.0, budget=1.0)
        _assert_feasible(w, 1.0, 1.0)

    @pytest.mark.parametrize("cap,budget", [(0.2, 1.0), (0.15, 0.9), (1.0, 1.0)])
    def test_many_assets_respect_bounds_and_budget(self, cap, budget):
        mu, cov = _random_problem(12)
        _assert_feasible(_long_only_min_variance(cov, cap, budget), cap, budget)
        w_ms, warning = long_only_max_sharpe(mu, cov, rf=0.0, cap=cap, budget=budget)
        assert warning is None
        _assert_feasible(w_ms, cap, budget)

    def test_max_sharpe_is_at_least_as_good_as_equal_weight(self):
        mu, cov = _random_problem(10)
        w_ms, _ = long_only_max_sharpe(mu, cov, rf=0.0, cap=0.25, budget=1.0)
        w_ew = np.full(10, 0.1)

        def sharpe(w):
            return (w @ mu) / np.sqrt(w @ cov @ w)

        assert sharpe(w_ms) >= sharpe(w_ew) - 1e-9

    def test_max_return_weights_fills_best_tickers_to_cap(self):
        w = _max_return_weights(np.array([0.1, 0.3, 0.2]), cap=0.4, budget=1.0)
        assert w == pytest.approx([0.2, 0.4, 0.4])

    def test_validated_solution_rejects_instead_of_repairing(self):
        assert _validated_solution(SimpleNamespace(success=False, x=np.array([0.5, 0.5])), 1.0, 1.0) is None
        assert _validated_solution(SimpleNamespace(success=True, x=np.array([0.7, 0.7])), 1.0, 1.0) is None
        assert _validated_solution(SimpleNamespace(success=True, x=np.array([-0.1, 1.1])), 1.0, 1.0) is None
        assert _validated_solution(SimpleNamespace(success=True, x=np.array([0.6, 0.4])), 0.5, 1.0) is None
        assert _validated_solution(SimpleNamespace(success=True, x=np.array([np.nan, 1.0])), 1.0, 1.0) is None
        ok = _validated_solution(SimpleNamespace(success=True, x=np.array([-1e-9, 1.0])), 1.0, 1.0)
        assert ok == pytest.approx([0.0, 1.0])

    def test_frontier_respects_bounds_and_spans_min_variance_to_max_return(self):
        mu, cov = _random_problem(8)
        cap, budget = 0.3, 1.0
        w_mv = _long_only_min_variance(cov, cap, budget)
        points = _long_only_frontier(mu, cov, cov, w_mv, cap, budget, cash_return=0.0)
        mv_ret = float(w_mv @ mu)
        mv_vol = float(np.sqrt(w_mv @ cov @ w_mv))
        max_ret = float(_max_return_weights(mu, cap, budget) @ mu)

        assert len(points) >= 20
        for p in points:
            assert mv_ret - 1e-3 <= p["return"] <= max_ret + 1e-3
            assert p["volatility"] >= mv_vol - 1e-3
        vols = [p["volatility"] for p in points]
        assert vols == sorted(vols)

        for target in np.linspace(mv_ret, max_ret, 5):
            w = _long_only_min_variance(cov, cap, budget, mu=mu, target_return=float(target), x0=w_mv)
            _assert_feasible(w, cap, budget)
            assert float(w @ mu) == pytest.approx(target, abs=1e-6)

    def test_frontier_collapses_to_one_point_when_cap_forces_equal_weight(self):
        mu, cov = _random_problem(4)
        w_mv = _long_only_min_variance(cov, 0.25, 1.0)
        assert w_mv == pytest.approx([0.25] * 4, abs=1e-6)
        assert len(_long_only_frontier(mu, cov, cov, w_mv, 0.25, 1.0, cash_return=0.0)) == 1

    def test_frontier_returns_include_cash_at_risk_free(self):
        mu, cov = _random_problem(5)
        w_mv = _long_only_min_variance(cov, 1.0, 0.9)
        points = _long_only_frontier(mu, cov, cov, w_mv, 1.0, 0.9, cash_return=0.1 * 0.05)
        assert points[0]["return"] == pytest.approx(float(w_mv @ mu) + 0.005, abs=1e-4)

    def testcap_infeasible_warning_names_minimum_cap(self):
        msg = cap_infeasible_warning(3, 0.2, 0.1)
        assert "3 × 20% = 60%" in msg
        assert "90% to be invested after the 10% Cash Reserve" in msg
        assert "at least 30%" in msg
        assert "at least 33.4%" in cap_infeasible_warning(3, 0.2, 0.0)


# ─────────────────────────────────────────────────────────────────────────────
# 5. optimize_portfolio() — Long-Only mode and Equal Weight integration
# ─────────────────────────────────────────────────────────────────────────────

LO_TICKERS = [f"POE_LO{i}" for i in range(6)]


def _seed_long_only_account(name, tickers, seed=21, n_days=252):
    for t in tickers:
        _seed_asset_profile(t, f"{t} plc")
    aid = create_account(name, "GBP")
    for i, t in enumerate(tickers):
        add_transaction(aid, "Buy", "2026-01-05", ticker=t, currency="GBP",
                         quantity=10 + i, unit_price=50 + 5 * i, exchange_rate=1.0)
    rng = np.random.default_rng(seed)
    dates = _bdate_strings(n_days)
    _seed_returns_cache(
        {t: rng.normal(0.0004 + 0.0001 * i, 0.008 + 0.002 * i, n_days).tolist()
         for i, t in enumerate(tickers)},
        dates,
    )
    return aid


def _run(aid, **kwargs):
    with patch("risk.xray_engine.load_config", return_value=_builtin_config()), \
         patch("backtesting.portfolio_optimizer_engine.load_config", return_value=_builtin_config()):
        return optimize_portfolio(f"acct:{aid}", **kwargs)


class TestSharedLongOnlyEntryPoints:
    def test_both_mixes_stay_within_the_rules(self):
        mu, cov = _random_problem(4)
        w_mv, _ = long_only_steadiest_mix(cov, cov, 0.5, 0.9)
        w_ms, ms_warning = long_only_max_sharpe(mu, cov, 0.02, 0.5, 0.9)
        assert ms_warning is None
        for w in (w_mv, w_ms):
            _assert_feasible(w, 0.5, 0.9)
        assert w_mv == pytest.approx(_long_only_min_variance(cov, 0.5, 0.9), abs=1e-8)

    def test_max_sharpe_unavailable_is_reported_but_min_variance_still_returned(self):
        mu = np.array([0.01, 0.02])
        cov = np.array([[0.04, 0.0], [0.0, 0.09]])
        w_mv, _ = long_only_steadiest_mix(cov, cov, 1.0, 1.0)
        w_ms, warning = long_only_max_sharpe(mu, cov, 0.5, 1.0, 1.0)
        assert w_mv is not None and w_ms is None
        assert "risk-free" in warning

    def test_singular_covariance_warns(self):
        cov = np.array([[1.0, 1.0], [1.0, 1.0]])
        _, warnings = long_only_steadiest_mix(cov, cov, 1.0, 1.0)
        assert any("near-singular" in w for w in warnings)

    def test_cap_feasibility_boundary(self):
        assert cap_is_infeasible(4, 0.2, 1.0) is True
        assert cap_is_infeasible(5, 0.2, 1.0) is False
        assert cap_is_infeasible(5, 0.2, 0.9) is False

    def test_weights_come_from_the_second_matrix(self):
        w, warnings = long_only_steadiest_mix(np.diag([4.0, 1.0]), np.diag([1.0, 4.0]), 1.0, 1.0)
        assert w == pytest.approx([0.8, 0.2], abs=1e-6)
        assert warnings == []

    def test_singular_check_reads_the_first_matrix(self):
        singular = np.array([[1.0, 1.0], [1.0, 1.0]])
        _, warnings = long_only_steadiest_mix(singular, np.diag([1.0, 4.0]), 1.0, 1.0)
        assert any("near-singular" in w for w in warnings)
        _, warnings = long_only_steadiest_mix(np.diag([1.0, 4.0]), singular, 1.0, 1.0)
        assert warnings == []


class TestSteadierCovariance:
    def test_variances_are_kept_and_every_link_shrinks_by_one_factor(self):
        returns = _linked_returns()
        plain = returns.cov().to_numpy()
        steadier = steadier_covariance(returns)
        assert np.diag(steadier) == pytest.approx(np.diag(plain), rel=1e-10)
        ratios = (steadier / plain)[~np.eye(5, dtype=bool)]
        assert ratios == pytest.approx(np.full(20, ratios[0]), rel=1e-10)
        assert 0.0 < ratios[0] < 1.0

    def test_matches_the_ledoit_wolf_formula_on_standardised_returns(self):
        returns = _linked_returns()
        x = returns.to_numpy()
        n, p = x.shape
        std = x.std(axis=0, ddof=1)
        z = (x - x.mean(axis=0)) / std
        sample = z.T @ z / n
        target = np.trace(sample) / p * np.eye(p)
        dispersion = ((sample - target) ** 2).sum()
        noise = sum(((np.outer(row, row) - sample) ** 2).sum() for row in z) / n ** 2
        k = min(noise, dispersion) / dispersion
        shrunk = (1 - k) * sample + k * target

        assert 0.0 < k < 1.0
        assert steadier_covariance(returns) == pytest.approx(shrunk * n / (n - 1) * np.outer(std, std), rel=1e-10)

    def test_rescaling_one_ticker_only_rescales_its_row_and_column(self):
        returns = _linked_returns()
        scaled = returns.copy()
        scaled["T1"] *= 7.0
        scale = np.array([1.0, 7.0, 1.0, 1.0, 1.0])
        assert steadier_covariance(scaled) == pytest.approx(
            steadier_covariance(returns) * np.outer(scale, scale), rel=1e-10
        )

    def test_flat_ticker_falls_back_to_the_plain_covariance(self):
        returns = _linked_returns()
        returns["T2"] = 0.0
        assert np.array_equal(steadier_covariance(returns), returns.cov().to_numpy())


class TestFrontierTwoMatrices:
    def _frontier(self, returns, second):
        """Each point must show the plain volatility of the weights solved on the second matrix."""
        mu = returns.mean().to_numpy() * 252
        cov = returns.cov().to_numpy() * 252
        w_mv = _long_only_min_variance(second, 1.0, 1.0)

        points = _long_only_frontier(mu, cov, second, w_mv, 1.0, 1.0, cash_return=0.0)

        targets = np.linspace(w_mv @ mu, _max_return_weights(mu, 1.0, 1.0) @ mu, 25)
        assert len(points) == len(targets)
        x0, plain_x0, from_plain, from_second = w_mv, w_mv, [], []
        for point, target in zip(points, targets):
            x0 = _long_only_min_variance(second, 1.0, 1.0, mu=mu, target_return=float(target), x0=x0)
            plain_x0 = _long_only_min_variance(cov, 1.0, 1.0, mu=mu, target_return=float(target), x0=plain_x0)
            assert point["volatility"] == pytest.approx(_volatility(x0, cov), abs=1e-4)
            from_plain.append(abs(point["volatility"] - _volatility(plain_x0, cov)))
            from_second.append(abs(point["volatility"] - _volatility(x0, second)))
        assert max(from_second) > 1e-3
        return max(from_plain)

    def test_points_on_the_shrunk_matrix_show_the_plain_volatility(self):
        returns = _linked_returns()
        self._frontier(returns, steadier_covariance(returns) * 252)

    def test_points_are_solved_on_the_second_matrix(self):
        """A diagonal second matrix (every link removed) moves the volatility far beyond the rounding of a point."""
        returns = _linked_returns()
        assert self._frontier(returns, np.diag(np.diag(returns.cov().to_numpy() * 252))) > 1e-3


class TestOptimizePortfolioLongOnly:
    def test_long_only_weights_respect_cap_and_budget(self):
        aid = _seed_long_only_account("PoeLoCapAcc", LO_TICKERS)
        report = _run(aid, mode=MODE_LONG_ONLY, max_weight=0.2)

        assert report["status"] == "success"
        assert report["mode"] == MODE_LONG_ONLY
        assert report["max_weight"] == 0.2
        assert report["cash_reserve"] == 0.0
        for key in ("current_weight", "suggested_weight_mv", "suggested_weight_ew"):
            ws = [w[key] for w in report["weights"]]
            assert sum(ws) == pytest.approx(1.0, abs=1e-3)
            assert min(ws) >= 0.0
            if key != "current_weight":
                assert max(ws) <= 0.2 + 1e-4
        assert all(w["is_short"] is False for w in report["weights"])
        assert all(w["suggested_weight_ew"] == pytest.approx(1 / 6, abs=1e-4) for w in report["weights"])

        frontier = report["efficient_frontier"]
        assert frontier["points"]
        assert frontier["min_variance"] is not None
        assert frontier["equal_weight"] is not None
        assert frontier["current"] is not None
        assert report["estimation_window"]["trading_days"] == 252
        assert report["estimation_window"]["start"] < report["estimation_window"]["end"]

    def test_cash_reserve_lowers_invested_sum(self):
        aid = _seed_long_only_account("PoeLoCashAcc", LO_TICKERS, seed=22)
        report = _run(aid, mode=MODE_LONG_ONLY, max_weight=0.3, cash_reserve=0.1)

        assert report["cash_reserve"] == 0.1
        for key in ("suggested_weight_mv", "suggested_weight_ew"):
            assert sum(w[key] for w in report["weights"]) == pytest.approx(0.9, abs=1e-3)
        assert all(w["suggested_weight_ew"] == pytest.approx(0.15, abs=1e-4) for w in report["weights"])

    def test_cash_earns_the_stored_bank_rate_of_the_estimation_window(self):
        aid = _seed_long_only_account("PoeLoRateAcc", LO_TICKERS, seed=26)
        conn = db.get_connection()
        conn.execute("DELETE FROM macro_indicators")
        conn.commit()
        assumed = _run(aid, mode=MODE_LONG_ONLY, max_weight=0.3, cash_reserve=0.1)
        assert any("is assumed for 252 of 252 days" in w for w in assumed["data_warnings"])
        conn.executemany("INSERT INTO macro_indicators (date, uk_base_rate) VALUES (?, 10.0)", [(d,) for d in _bdate_strings(252)])
        conn.commit()
        conn.close()

        report = _run(aid, mode=MODE_LONG_ONLY, max_weight=0.3, cash_reserve=0.1)

        assert report["risk_free_rate"] == pytest.approx(0.10)
        assert not any("is assumed for" in w for w in report["data_warnings"])

    def test_infeasible_cap_returns_no_weights_with_warning(self):
        aid = _seed_long_only_account("PoeLoInfeasibleAcc", LO_TICKERS[:3], seed=23)
        report = _run(aid, mode=MODE_LONG_ONLY, max_weight=0.2)

        assert report["status"] == "success"
        assert report["weights"] is None
        assert report["efficient_frontier"] is None
        assert any("can't be met with 3 tickers" in w for w in report["data_warnings"])
        assert report["estimation_window"]["trading_days"] == 252

    def test_feasibility_uses_tickers_left_after_exclusions(self):
        aid = _seed_long_only_account("PoeLoExclusionAcc", LO_TICKERS[:2], seed=24)
        with patch("backtesting.portfolio_optimizer_engine.fetch_close_returns_from_parquet", return_value=pd.DataFrame()):
            report = _run(aid, include_tickers=LO_TICKERS[:2] + ["POE_LO_NOHIST"],
                          mode=MODE_LONG_ONLY, max_weight=0.4)

        assert report["weights"] is None
        assert any("excluded" in w and "POE_LO_NOHIST" in w for w in report["data_warnings"])
        assert any("can't be met with 2 tickers" in w for w in report["data_warnings"])

    def test_two_assets_uncapped_long_only(self):
        aid = _seed_long_only_account("PoeLoTwoAcc", LO_TICKERS[:2], seed=25)
        report = _run(aid, mode=MODE_LONG_ONLY, max_weight=1.0)
        assert len(report["weights"]) == 2
        assert sum(w["suggested_weight_mv"] for w in report["weights"]) == pytest.approx(1.0, abs=1e-3)

    def test_duplicate_series_warns_ill_conditioned_but_still_solves(self):
        tickers = ["POE_LO_DUP1", "POE_LO_DUP2", "POE_LO_DUP3"]
        aid = _seed_long_only_account("PoeLoDupAcc", tickers, seed=26)
        rets = np.random.default_rng(27).normal(0.0005, 0.01, 252).tolist()
        _seed_returns_cache({t: rets for t in tickers}, _bdate_strings(252))
        report = _run(aid, mode=MODE_LONG_ONLY, max_weight=0.5)

        assert any("near-singular" in w for w in report["data_warnings"])
        ws = [w["suggested_weight_mv"] for w in report["weights"]]
        assert sum(ws) == pytest.approx(1.0, abs=1e-3)
        assert max(ws) <= 0.5 + 1e-4

    def test_steadiest_mix_is_solved_on_the_shrunk_matrix_and_shown_on_the_plain_one(self):
        tickers = LO_TICKERS[:5]
        aid = _seed_long_only_account("PoeLoShrunkAcc", tickers, seed=32)
        _seed_returns_cache(
            {t: values.tolist() for t, (_, values) in zip(tickers, _linked_returns().items())}, _bdate_strings(60)
        )

        with patch("backtesting.portfolio_optimizer_engine._long_only_frontier", wraps=_long_only_frontier) as frontier:
            report = _run(aid, mode=MODE_LONG_ONLY, max_weight=1.0, strategy="min_variance")

        df, _, _ = _returns_matrix_for_candidates(tickers)
        cov = df.cov().to_numpy() * 252
        assert frontier.call_args.args[1] == pytest.approx(cov)
        assert frontier.call_args.args[2] == pytest.approx(steadier_covariance(df) * 252)
        expected = _long_only_min_variance(steadier_covariance(df) * 252, 1.0, 1.0)
        assert np.abs(expected - _long_only_min_variance(cov, 1.0, 1.0)).max() > 0.01
        by_symbol = {w["symbol"]: w for w in report["weights"]}
        for i, ticker in enumerate(df.columns):
            row = by_symbol[ticker]
            assert row["suggested_weight_mv"] == pytest.approx(float(expected[i]), abs=1e-4)
            assert row["suggested_weight_strategy"] == pytest.approx(row["suggested_weight_mv"], abs=1e-3)
        assert report["efficient_frontier"]["min_variance"]["volatility"] == pytest.approx(
            _volatility(expected, cov), abs=1e-4
        )

    @pytest.mark.parametrize("mode", [MODE_LONG_ONLY, "unconstrained"])
    def test_returns_below_the_risk_free_rate_still_give_a_full_report_without_max_sharpe(self, mode):
        tickers = ["POE_LO_NEG1", "POE_LO_NEG2"]
        aid = _seed_long_only_account(f"PoeLoNegAcc{mode}", tickers, seed=28)
        rng = np.random.default_rng(29)
        _seed_returns_cache(
            {t: rng.normal(-0.002, 0.01, 252).tolist() for t in tickers}, _bdate_strings(252)
        )
        report = _run(aid, mode=mode, max_weight=1.0)

        assert all(w["suggested_weight_mv"] is not None and "suggested_weight_ms" not in w for w in report["weights"])
        assert set(report["efficient_frontier"]) == {"points", "min_variance", "equal_weight", "current"}
        assert [s["key"] for s in report["growth"]["series"]] == ["current", "mv", "ew"]
        assert not any("Reward-for-Risk" in w or "risk-free" in w for w in report["data_warnings"])

    def test_unconstrained_default_keeps_closed_form_weights(self):
        aid = _seed_long_only_account("PoeUncAcc", LO_TICKERS[:3], seed=30)
        report = _run(aid)

        assert report["mode"] == "unconstrained"
        assert report["max_weight"] is None
        assert report["cash_reserve"] is None
        assert len(report["efficient_frontier"]["points"]) == 25

        df, _, _ = _returns_matrix_for_candidates(LO_TICKERS[:3])
        expected, _, _ = _unconstrained_min_variance(df.mean(axis=0).to_numpy() * 252, df.cov().to_numpy() * 252)
        by_symbol = {w["symbol"]: w for w in report["weights"]}
        for i, t in enumerate(df.columns):
            assert by_symbol[t]["suggested_weight_mv"] == pytest.approx(round(float(expected[i]), 4))
            assert by_symbol[t]["suggested_weight_ew"] == pytest.approx(round(1 / 3, 4))

    def test_unconstrained_ignores_cap_and_cash_arguments(self):
        aid = _seed_long_only_account("PoeUncIgnoreAcc", LO_TICKERS[:3], seed=31)
        plain = _run(aid)
        with_args = _run(aid, max_weight=0.2, cash_reserve=0.5)
        assert with_args["weights"] == plain["weights"]
        assert with_args["max_weight"] is None and with_args["cash_reserve"] is None


class TestCurrentWeightsRescaled:
    def test_unticked_holding_rescales_table_dot_growth_and_trades(self):
        """Holdings worth 500, 605, 720 with the third unticked: the other two must read as 500/1105 and 605/1105 everywhere."""
        aid = _seed_long_only_account("PoeRescaleAcc", LO_TICKERS[:3], seed=60)
        ticked = LO_TICKERS[:2]
        report = _run(aid, include_tickers=ticked, mode=MODE_LONG_ONLY, max_weight=1.0, strategy="rebalanced_ew")

        rows = {w["symbol"]: w for w in report["weights"]}
        weights = {LO_TICKERS[0]: 500 / 1105, LO_TICKERS[1]: 605 / 1105}
        for t in ticked:
            assert rows[t]["current_weight"] == pytest.approx(weights[t], abs=1e-4)
            assert rows[t]["trade_value"] == pytest.approx((0.5 - weights[t]) * 1105, abs=0.02)

        df, _, _ = _returns_matrix_for_candidates(ticked)
        daily = sum(df[t] * weights[t] for t in ticked)
        current = report["efficient_frontier"]["current"]
        assert current["return"] == pytest.approx(daily.mean() * 252, abs=1e-4)
        assert current["volatility"] == pytest.approx(daily.std() * 252 ** 0.5, abs=1e-4)
        line = next(s for s in report["growth"]["series"] if s["key"] == "current")
        assert line["values"][-1] == pytest.approx(100 * (1 + daily).prod(), abs=0.01)
        assert any("60.5% of your current portfolio" in w for w in report["data_warnings"])

    def test_whole_portfolio_ticked_gives_no_rescale_warning(self):
        aid = _seed_long_only_account("PoeNoRescaleAcc", LO_TICKERS[:3], seed=61)
        assert not any("rescaled" in w for w in _run(aid)["data_warnings"])


class TestSoldTickerCacheRow:
    def test_stale_row_is_ignored_and_the_full_window_comes_from_parquet(self):
        aid = _seed_long_only_account("PoeSoldAcc", LO_TICKERS[:2], seed=62)
        dates = _bdate_strings(252)
        rng = np.random.default_rng(63)
        _seed_returns_cache({"POE_SOLD": rng.normal(0, 0.01, 100).tolist()}, dates[:100], last_updated="2025-06-03")
        parquet = pd.DataFrame({"POE_SOLD": rng.normal(0, 0.01, 252)}, index=pd.to_datetime(dates))
        with patch("backtesting.portfolio_optimizer_engine.fetch_close_returns_from_parquet", return_value=parquet):
            report = _run(aid, include_tickers=LO_TICKERS[:2] + ["POE_SOLD"])

        assert "POE_SOLD" in {w["symbol"] for w in report["weights"]}
        assert report["estimation_window"]["trading_days"] == 252


class TestDropShortHistory:
    def _frame(self, lengths, n_days=60):
        idx = pd.bdate_range("2025-01-01", periods=n_days)
        rng = np.random.default_rng(5)
        return pd.DataFrame({
            t: pd.Series(rng.normal(0, 0.01, n), index=idx[-n:]) for t, n in lengths.items()
        }, index=idx)

    def test_keeps_everything_when_overlap_is_enough(self):
        df, removed = _drop_short_history(self._frame({"A": 60, "B": 40}))
        assert list(df.columns) == ["A", "B"]
        assert removed == []

    def test_removes_only_as_many_as_needed_shortest_first(self):
        df, removed = _drop_short_history(self._frame({"A": 60, "B": 60, "C": 12, "D": 20, "E": 45}))
        assert removed == [("C", 12), ("D", 20)]
        assert set(df.columns) == {"A", "B", "E"}
        assert len(df.dropna(how="any")) >= 30

    def test_ties_break_on_ticker(self):
        _, removed = _drop_short_history(self._frame({"A": 60, "Z": 10, "M": 10}))
        assert removed == [("M", 10), ("Z", 10)]

    def test_stops_at_one_ticker(self):
        df, removed = _drop_short_history(self._frame({"A": 20, "B": 10}))
        assert removed == [("B", 10)]
        assert list(df.columns) == ["A"]


class TestShortHistoryWarningInReport:
    def test_report_names_removed_ticker_and_still_optimizes(self):
        aid = _seed_long_only_account("PoeShortHistAcc", LO_TICKERS[:3], seed=40)
        dates = _bdate_strings(252)
        short = pd.Series(np.random.default_rng(41).normal(0, 0.01, 15), index=pd.to_datetime(dates[-15:]))
        with patch(
            "backtesting.portfolio_optimizer_engine.fetch_close_returns_from_parquet",
            return_value=pd.DataFrame({"POE_NEWLIST": short}),
        ):
            report = _run(aid, include_tickers=LO_TICKERS[:3] + ["POE_NEWLIST"])

        assert {w["symbol"] for w in report["weights"]} == set(LO_TICKERS[:3])
        assert any(w.startswith("Removed POE_NEWLIST (15 days)") for w in report["data_warnings"])
        assert not any("no aligned return history" in w for w in report["data_warnings"])


class TestMinHistoryDays:
    def _returns(self, lengths, n_days=60):
        idx = pd.bdate_range("2025-01-01", periods=n_days)
        rng = np.random.default_rng(6)
        return pd.DataFrame({
            t: pd.Series(rng.normal(0, 0.01, n), index=idx[-n:]) for t, n in lengths.items()
        }, index=idx)

    def test_history_days_counts_cached_returns_without_fetching(self):
        with patch(
            "backtesting.portfolio_optimizer_engine.fetch_close_returns_from_parquet",
            return_value=self._returns({"A": 60, "B": 12}),
        ) as fetch:
            days = _history_days(["A", "B", "NOPE"])
        assert days == {"A": 60, "B": 12, "NOPE": 0}
        assert fetch.call_args.kwargs == {"cache_only": True}

    def test_tickers_below_minimum_are_removed_and_named(self):
        aid = _seed_long_only_account("PoeMinHistAcc", LO_TICKERS[:3], seed=50)
        fake_days = {LO_TICKERS[0]: 251, LO_TICKERS[1]: 251, LO_TICKERS[2]: 80}
        with patch("backtesting.portfolio_optimizer_engine._history_days", side_effect=lambda ts: {t: fake_days[t] for t in ts}):
            report = _run(aid, min_history_days=100)

        assert {w["symbol"] for w in report["weights"]} == set(LO_TICKERS[:2])
        assert report["data_warnings"][0] == f"Removed {LO_TICKERS[2]} (80 days) — below the 100-day Min Days of History."

    def test_minimum_leaving_fewer_than_two_tickers_returns_no_result(self):
        aid = _seed_long_only_account("PoeMinHistAllAcc", LO_TICKERS[:2], seed=51)
        with patch("backtesting.portfolio_optimizer_engine._history_days", side_effect=lambda ts: {t: 40 for t in ts}):
            report = _run(aid, min_history_days=100)

        assert report["weights"] is None
        assert report["data_warnings"][0].startswith("Removed ")
        assert MIN_TICKERS_WARNING in report["data_warnings"]

    def test_zero_minimum_skips_history_lookup(self):
        aid = _seed_long_only_account("PoeMinHistOffAcc", LO_TICKERS[:2], seed=52)
        with patch("backtesting.portfolio_optimizer_engine._history_days") as lookup:
            report = _run(aid)
        lookup.assert_not_called()
        assert len(report["weights"]) == 2


class TestOptimizePortfolioStrategy:
    def test_strategy_adds_target_weights_and_trades(self):
        aid = _seed_long_only_account("PoeStrategyAcc", LO_TICKERS, seed=31)
        report = _run(aid, mode=MODE_LONG_ONLY, max_weight=0.3, strategy="inverse_vol")

        assert report["strategy"]["id"] == "inverse_vol"
        assert report["strategy"]["available"] is True
        assert report["base_currency"] == "GBP"
        targets = [w["suggested_weight_strategy"] for w in report["weights"]]
        assert sum(targets) == pytest.approx(1.0, abs=1e-3)
        assert sum(w["trade_value"] for w in report["weights"]) == pytest.approx(0.0, abs=1.0)

    def test_trade_value_is_target_minus_current_times_scope_value(self):
        aid = _seed_long_only_account("PoeStrategyTradeAcc", LO_TICKERS, seed=32)
        report = _run(aid, mode=MODE_LONG_ONLY, max_weight=0.3, strategy="rebalanced_ew")
        total = sum((10 + i) * (50 + 5 * i) for i in range(len(LO_TICKERS)))
        for w in report["weights"]:
            expected = (w["suggested_weight_strategy"] - w["current_weight"]) * total
            assert w["trade_value"] == pytest.approx(expected, abs=1.0)

    def test_without_strategy_the_extra_fields_are_empty(self):
        aid = _seed_long_only_account("PoeNoStrategyAcc", LO_TICKERS, seed=33)
        report = _run(aid, mode=MODE_LONG_ONLY, max_weight=0.3)

        assert report["strategy"] is None
        assert all(w["suggested_weight_strategy"] is None and w["trade_value"] is None for w in report["weights"])

    def test_unavailable_strategy_warns_and_leaves_columns_empty(self):
        aid = _seed_long_only_account("PoeStrategyNoneAcc", LO_TICKERS, seed=34)
        with patch("backtesting.strategy_backtest_strategies.snapshot_target", return_value=(None, "no mix")):
            report = _run(aid, mode=MODE_LONG_ONLY, max_weight=0.3, strategy="min_variance")
        assert report["strategy"]["available"] is False
        assert report["strategy"]["reason"] == "no mix"
        assert any("no mix" in w for w in report["data_warnings"])
        assert all(w["trade_value"] is None for w in report["weights"])


class TestGrowthSeries:
    def test_one_line_per_mix_starting_near_100(self):
        aid = _seed_long_only_account("PoeGrowthAcc", LO_TICKERS, seed=41)
        report = _run(aid, mode=MODE_LONG_ONLY, max_weight=0.3, strategy="inverse_vol")

        growth = report["growth"]
        assert [s["key"] for s in growth["series"]] == ["current", "mv", "ew", "strategy"]
        assert len(growth["dates"]) == report["estimation_window"]["trading_days"]
        for line in growth["series"]:
            assert len(line["values"]) == len(growth["dates"])
            assert 90 < line["values"][0] < 110

    def test_equal_weight_line_compounds_the_daily_equal_weight_return(self):
        aid = _seed_long_only_account("PoeGrowthEwAcc", LO_TICKERS, seed=42)
        report = _run(aid, mode=MODE_LONG_ONLY, max_weight=0.3)
        rng = np.random.default_rng(42)
        n = 252
        rets = np.column_stack([rng.normal(0.0004 + 0.0001 * i, 0.008 + 0.002 * i, n) for i in range(len(LO_TICKERS))])
        expected = 100 * np.cumprod(1 + rets.mean(axis=1))[-1]

        ew = next(s for s in report["growth"]["series"] if s["key"] == "ew")
        assert ew["values"][-1] == pytest.approx(expected, rel=0.02)

    def test_no_strategy_line_without_a_strategy(self):
        aid = _seed_long_only_account("PoeGrowthNoStratAcc", LO_TICKERS, seed=43)
        report = _run(aid, mode=MODE_LONG_ONLY, max_weight=0.3)
        assert "strategy" not in [s["key"] for s in report["growth"]["series"]]
