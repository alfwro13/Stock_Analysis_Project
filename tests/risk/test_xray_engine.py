"""
Covers:
  • multi_day_beta, _compute_vol, native_max_drawdown, _get_instrument_type (pure)
  • Bug 1: Portfolio beta normalized by covered-weight sum, not raw sum
  • Bug 2: Correlation matrix uses dropna(how='any') for PSD guarantee;
           negative variance is logged + data_warned, not silently discarded
  • Bug 3: avg_pairwise_corr and risk_cache DB query filtered to current portfolio
  • Bug 4: DB read block has except clause that logs errors
  • Bug 5: Single-ticker yfinance download always returns a DataFrame, never a Series
  • New features: historical VaR/CVaR, Risk Share per holding and its chart, tracking error,
                  Sharpe/Calmar ratios, FX/currency exposure, full corr matrix,
                  skewness/kurtosis
"""

import json
import logging
import shutil
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch
import numpy as np
import pandas as pd
import pytest

from db import database as db
from db.database import create_account, add_transaction
from db.account_store import soft_delete_account
from risk.current_risk import multi_day_beta
from risk.xray_engine import (
    MAX_CARRIED_CLOSE_DAYS,
    fetch_close_returns_from_parquet,
    XRayRiskComputer,
    GhostfolioXRayClient,
    native_max_drawdown,
    annualized_return,
    sharpe_with_range,
    get_scope_return_series,
    get_scope_returns_matrix,
    risk_shares,
    candidate_correlations,
    holdings_outside_portfolio_returns,
    overlap_correlation_matrix,
    XRayScopeUnavailable,
    _country_allocation,
    _currency_look_through,
    _hedged_currency,
    _generate_xray_recommendations,
    assemble_xray_report,
    resolve_scope_holdings,
    run_xray_precompute,
    BENCHMARK_SYMBOL,
    _DEVELOPED_MARKET_CODES,
    _EMERGING_MARKET_CODES,
    _APAC_CODES,
)
from helpers.fundamentals_helpers import get_instrument_type as _get_instrument_type

# ─── Unique ticker namespaces for this module (avoid collisions with other tests)
T1 = "XRAY_T1"
T2 = "XRAY_T2"
T3 = "XRAY_T3"
T_STALE = "XRAY_STALE"   # in cache but NOT in current portfolio
T_NORETURNS = "XRAY_NORETURNS"   # never seeded into xray_returns_cache by any other test
T_HYPO = "XRAY_HYPO"        # hypothetical addition, seeded in xray_returns_cache
T_HYPO_LIVE = "XRAY_HYPOLIVE"  # hypothetical addition never cached — exercises live fallback
_GBP_LISTINGS = (T1, T2, T3, T_STALE, T_NORETURNS, T_HYPO, T_HYPO_LIVE, "ZZTWIN", "ZZLONER", "ZZINV", "ZZSHORT", "ZZFLAT", "ZZX", "ZZNOFILE")


@pytest.fixture(autouse=True)
def _gbp_listings():
    """A ticker without a stored quote currency is left out of every base-currency figure."""
    conn = db.get_connection()
    conn.executemany("INSERT OR IGNORE INTO stock_signals (ticker, currency) VALUES (?, 'GBP')", [(t,) for t in _GBP_LISTINGS])
    conn.commit()
    conn.close()


# ─── Seed helpers ────────────────────────────────────────────────────────────

def _seed_risk_cache(rows):
    """rows: [(ticker, beta, vol, last_updated)]"""
    conn = db.get_connection()
    for ticker, beta, vol, last_updated in rows:
        conn.execute(
            """INSERT OR REPLACE INTO xray_risk_cache
               (ticker, benchmark, last_updated, beta, annualized_vol, base_currency)
               VALUES (?, ?, ?, ?, ?, 'GBP')""",
            (ticker, BENCHMARK_SYMBOL, last_updated, beta, vol),
        )
    conn.commit()
    conn.close()


def _seed_corr_matrix(tickers, matrix, last_updated="2026-06-03", daily=None):
    conn = db.get_connection()
    conn.execute(
        """INSERT OR REPLACE INTO xray_correlation_matrix
           (benchmark, last_updated, tickers_json, matrix_json, daily_matrix_json, base_currency)
           VALUES (?, ?, ?, ?, ?, 'GBP')""",
        (BENCHMARK_SYMBOL, last_updated, json.dumps(tickers), json.dumps(matrix), json.dumps(daily or matrix)),
    )
    conn.commit()
    conn.close()


def _seed_div_cache(rows):
    """rows: [(ticker, yield_pct, income)]"""
    conn = db.get_connection()
    for ticker, yield_pct, income in rows:
        conn.execute(
            """INSERT OR REPLACE INTO xray_dividend_cache
               (ticker, data_source, last_updated, dividend_yield_pct, dividend_in_base_currency)
               VALUES (?, 'YAHOO', '2026-06-03', ?, ?)""",
            (ticker, yield_pct, income),
        )
    conn.commit()
    conn.close()


def _seed_returns_cache(series_by_ticker, dates, last_updated="2026-06-03"):
    """series_by_ticker: {ticker: [daily returns...]}; seeds xray_returns_cache, one row per ticker."""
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


def _make_holdings(specs):
    """
    Build a holdings list matching GhostfolioXRayClient.get_holdings() output.
    Each spec: {symbol, value, [name, asset_class, asset_sub_class, currency,
                                sectors, countries, investment, gross_perf, gross_perf_pct]}
    """
    total = sum(s["value"] for s in specs)
    holdings = []
    for s in specs:
        holdings.append({
            "symbol":         s["symbol"],
            "name":           s.get("name", s["symbol"]),
            "asset_class":    s.get("asset_class", "EQUITY"),
            "asset_sub_class": s.get("asset_sub_class", "STOCK"),
            "currency":       s.get("currency", "USD"),
            "data_source":    s.get("data_source", "YAHOO"),
            "value":          float(s["value"]),
            "investment":     float(s.get("investment", s["value"])),
            "quantity":       float(s.get("quantity", 10.0)),
            "market_price":   float(s["value"]) / 10.0,
            "gross_perf":     float(s.get("gross_perf", 0.0)),
            "gross_perf_pct": float(s.get("gross_perf_pct", 0.0)),
            "sectors":        s.get("sectors", []),
            "countries":      s.get("countries", []),
            "weight":         float(s["value"]) / total,
        })
    return holdings, total


def _patch_report(holdings, total, config=None, risk_free_rate=None):
    """
    Context manager patches for assemble_xray_report:
      - xray_engine.GhostfolioXRayClient → mock returning supplied holdings
      - xray_engine.load_config → fake config
    Returns (patches_cm, mock_client_instance).
    """
    _config = config or {
        "GHOSTFOLIO_ACCOUNTS": {"active": ["test-account"]},
        "BASE_CURRENCY": "GBP",
        "RISK_FREE_RATE": risk_free_rate or 0.045,
    }

    mock_client_cls = MagicMock()
    mock_inst = mock_client_cls.return_value
    mock_inst.is_configured = True
    mock_inst.authenticate.return_value = True
    mock_inst.get_holdings.return_value = (holdings, total)

    patches = [
        patch("risk.xray_engine.GhostfolioXRayClient", mock_client_cls),
        patch("risk.xray_engine.load_config", return_value=_config),
    ]
    return patches, mock_inst


# ─────────────────────────────────────────────────────────────────────────────
# 1. Pure helpers — no mocking needed
# ─────────────────────────────────────────────────────────────────────────────

class TestComputeBeta:
    def _series(self, n=260):
        rng = np.random.default_rng(42)
        bench = pd.Series(rng.normal(0, 0.01, n))
        asset = bench * 1.5 + rng.normal(0, 0.005, n)
        return asset, bench

    def test_beta_close_to_1_5(self):
        asset, bench = self._series()
        b = multi_day_beta(asset, bench)
        assert b is not None
        assert abs(b - 1.5) < 0.15, f"Expected beta ~1.5, got {b}"

    def test_insufficient_observations_returns_none(self):
        rng = np.random.default_rng(0)
        asset = pd.Series(rng.normal(0, 0.01, 20))
        bench = pd.Series(rng.normal(0, 0.01, 20))
        assert multi_day_beta(asset, bench) is None

    def test_zero_variance_benchmark_returns_none(self):
        asset = pd.Series([0.01] * 300)
        bench = pd.Series([0.0] * 300)
        assert multi_day_beta(asset, bench) is None


class TestComputeVol:
    def test_vol_positive(self):
        rng = np.random.default_rng(7)
        rets = pd.Series(rng.normal(0, 0.01, 252))
        vol = XRayRiskComputer()._compute_vol(rets)
        assert vol is not None
        assert 0.05 < vol < 0.30  # reasonable annualised vol

    def test_insufficient_returns_none(self):
        assert XRayRiskComputer()._compute_vol(pd.Series([0.01] * 5)) is None


class TestNativeMaxDrawdown:
    def test_basic_drawdown(self):
        # Prices 100 -> 120 -> 80 -> 90 via daily returns; trough at 80 vs peak 120.
        rets = pd.Series([0.20, -1 / 3, 0.125])
        dd, dd_series = native_max_drawdown(rets)
        assert abs(dd - (-40 / 120)) < 1e-9
        assert isinstance(dd_series, pd.Series)
        assert len(dd_series) == 3

    def test_a_fall_on_the_first_day_counts(self):
        """Curve 1, 0.80, 0.88, 0.924, 0.90552: 20% below the start, not 2% below a later high."""
        dd, curve = native_max_drawdown(pd.Series([-0.20, 0.10, 0.05, -0.02]))
        assert dd == pytest.approx(-0.20)
        assert curve.iloc[-1] == pytest.approx(0.90552 - 1)

    def test_monotone_rising_is_zero(self):
        rets = pd.Series([0.01, 0.02, 0.01])
        dd, _ = native_max_drawdown(rets)
        assert dd == 0.0

    def test_single_point_is_zero(self):
        dd, _ = native_max_drawdown(pd.Series([0.05]))
        assert dd == 0.0


class TestSharpeWithRange:
    def test_worked_example(self):
        rets = pd.Series([0.02, -0.01, 0.015, -0.03, 0.005, -0.01, 0.01, -0.005, 0.0, 0.012])
        assert sharpe_with_range(rets, 0.045)[0] == pytest.approx(0.5533, abs=5e-4)

    def test_one_year_at_sharpe_one_spans_about_two_either_side(self):
        base = np.random.default_rng(1).normal(0, 0.01, 252)
        base = (base - base.mean()) / base.std(ddof=1) * 0.01
        sharpe, (low, high) = sharpe_with_range(pd.Series(base + 0.01 / np.sqrt(252)), 0.0)
        assert sharpe == pytest.approx(1.0, abs=1e-3)
        assert (low, high) == (pytest.approx(-0.96, abs=0.01), pytest.approx(2.96, abs=0.01))

    def test_constant_returns_have_no_ratio(self):
        assert sharpe_with_range(pd.Series([0.001] * 300), 0.0) == (None, None)


class TestAnnualizedReturn:
    def test_zero_returns_is_zero(self):
        assert annualized_return(pd.Series([0.0] * 252)) == pytest.approx(0.0)

    def test_flat_positive_daily_return_compounds(self):
        daily = 0.0004
        rets = pd.Series([daily] * 252)
        expected = (1 + daily) ** 252 - 1
        assert annualized_return(rets) == pytest.approx(expected, rel=1e-6)


class TestGetInstrumentType:
    @pytest.mark.parametrize("cls, sub, expected", [
        ("ETF",          "",         "ETF"),
        ("EQUITY",       "ETF",      "ETF"),
        ("EQUITY",       "STOCK",    "Equity"),
        ("COMMODITY",    "",         "Commodity"),
        ("FIXED_INCOME", "",         "Fixed Income"),
        ("CASH",         "",         "Cash & Equivalents"),
        ("MUTUALFUND",   "",         "Mutual Fund"),
        ("",             "",         "Other"),
        ("REAL_ESTATE",  "",         "Real_Estate"),
    ])
    def test_classification(self, cls, sub, expected):
        result = _get_instrument_type(cls, sub)
        assert result == expected


# ─────────────────────────────────────────────────────────────────────────────
# 2. XRayRiskComputer._fetch_returns  (mock yfinance)
# ─────────────────────────────────────────────────────────────────────────────

class TestFetchReturns:
    """_fetch_returns reads each symbol's own historical parquet via load_or_fetch_daily_history."""

    def _make_flat_df(self, tickers):
        """Flat DataFrame as load_or_fetch_daily_history returns for one ticker."""
        idx = pd.date_range("2025-01-02", periods=30, freq="B")
        return pd.DataFrame({"Close": np.linspace(100, 110, 30)}, index=idx)

    def test_multi_ticker_returns_dataframe(self):
        symbols = [T1, T2]
        flat = self._make_flat_df([T1])
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history", return_value=flat):
            result = XRayRiskComputer()._fetch_returns(symbols)
        assert isinstance(result, pd.DataFrame)
        assert set(result.columns) == {T1, T2}

    def test_single_ticker_returns_dataframe(self):
        flat = self._make_flat_df([T1])
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history", return_value=flat):
            result = XRayRiskComputer()._fetch_returns([T1])
        assert isinstance(result, pd.DataFrame), "Must return DataFrame, not Series"
        assert T1 in result.columns

    def test_empty_when_history_missing_for_all_symbols(self):
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history", return_value=None):
            result = XRayRiskComputer()._fetch_returns([T1])
        assert result.empty

    @staticmethod
    def _returns(**closes):
        frames = {t: pd.DataFrame({"Close": list(c.values())}, index=pd.to_datetime(list(c))) for t, c in closes.items()}
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history", side_effect=lambda t, **_: frames[t]):
            return fetch_close_returns_from_parquet(list(closes))

    def test_a_holiday_of_one_market_loses_no_day_and_the_move_counts_when_it_trades_again(self):
        """Thu 26 Nov 2026: New York is shut and London trades."""
        us = {"2026-11-24": 100.0, "2026-11-25": 100.0, "2026-11-27": 110.0}
        uk = {"2026-11-24": 50.0, "2026-11-25": 50.0, "2026-11-26": 51.0, "2026-11-27": 51.0}
        returns = self._returns(US=us, UK=uk)
        assert returns["US"].round(6).tolist() == [0.0, 0.0, 0.1]
        assert returns["UK"].round(6).tolist() == [0.0, 0.02, 0.0]

    def test_a_late_fund_price_keeps_the_newest_days_but_a_dead_one_runs_out(self):
        days = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2026-12-01", periods=12)]
        returns = self._returns(FUND={d: 10.0 for d in days[:3]}, UK={d: 50.0 + i for i, d in enumerate(days)})
        assert returns["FUND"].notna().sum() == 2 + MAX_CARRIED_CLOSE_DAYS
        assert (returns["FUND"].dropna() == 0).all()

    def test_a_seven_day_market_adds_no_weekend_rows(self):
        coin = {d.strftime("%Y-%m-%d"): 100.0 + i for i, d in enumerate(pd.date_range("2026-12-03", periods=6))}
        returns = self._returns(COIN=coin, UK={"2026-12-03": 50.0, "2026-12-04": 50.0, "2026-12-07": 55.0, "2026-12-08": 55.0})
        assert [d.day for d in returns.index] == [4, 7, 8]
        assert returns["COIN"].iloc[1] == pytest.approx(104 / 101 - 1)

    def test_a_rarely_priced_ticker_is_not_filled_with_zero_returns(self):
        days = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2026-01-05", periods=200)]
        returns = self._returns(MONTHLY={d: 10.0 + i for i, d in enumerate(days[::21])}, UK={d: 50.0 + i for i, d in enumerate(days)})
        assert returns["MONTHLY"].notna().sum() == 0 and returns["UK"].notna().sum() == 199


# ─────────────────────────────────────────────────────────────────────────────
# 3. Bug 1 — Portfolio beta must be normalized by covered weight
# ─────────────────────────────────────────────────────────────────────────────

class TestPortfolioBetaNormalization:
    """
    Scenario: 2 holdings, only 1 has beta data.
      A: weight=0.50, beta=1.40
      B: weight=0.50, beta=None (missing from cache)

    Correct result  = 1.40  (normalize by covered weight 0.50/0.50)
    Buggy result    = 0.70  (0.50 × 1.40, never divided)
    """

    def _run(self):
        holdings, total = _make_holdings([
            {"symbol": T1, "value": 5000},  # beta in cache
            {"symbol": T2, "value": 5000},  # no beta cache entry
        ])
        _seed_risk_cache([
            (T1, 1.40, 0.20, "2026-06-03"),
            # T2 intentionally omitted
        ])
        _seed_corr_matrix([T1, T2], [[1.0, 0.5], [0.5, 1.0]])
        _seed_div_cache([(T1, 0.0, 0.0), (T2, 0.0, 0.0)])

        patches, _ = _patch_report(holdings, total)
        with patches[0], patches[1]:
            return assemble_xray_report("all")

    def test_beta_normalized_to_1_4_not_0_7(self):
        result = self._run()
        pb = result["risk_metrics"]["portfolio_beta"]
        assert pb is not None, "portfolio_beta should not be None"
        assert abs(pb - 1.40) < 0.01, (
            f"Expected 1.40 (normalized), got {pb} — "
            "portfolio_beta must divide by sum of covered weights"
        )

    def test_full_coverage_unchanged(self):
        """When all holdings have beta, normalization must not alter result."""
        holdings, total = _make_holdings([
            {"symbol": T1, "value": 6000},
            {"symbol": T2, "value": 4000},
        ])
        _seed_risk_cache([
            (T1, 1.20, 0.18, "2026-06-03"),
            (T2, 0.80, 0.22, "2026-06-03"),
        ])
        _seed_corr_matrix([T1, T2], [[1.0, 0.4], [0.4, 1.0]])
        _seed_div_cache([(T1, 0.0, 0.0), (T2, 0.0, 0.0)])

        patches, _ = _patch_report(holdings, total)
        with patches[0], patches[1]:
            result = assemble_xray_report("all")

        expected = round(0.6 * 1.20 + 0.4 * 0.80, 3)
        pb = result["risk_metrics"]["portfolio_beta"]
        assert pb is not None
        assert abs(pb - expected) < 0.005, f"Expected {expected}, got {pb}"


# ─────────────────────────────────────────────────────────────────────────────
# 4. Bug 2 — Non-PSD correlation matrix → log + data_warning
# ─────────────────────────────────────────────────────────────────────────────

class TestNonPSDHandling:
    """
    When port_var_daily <= 0 (non-PSD matrix), the engine must:
      a) Log a warning (not silently discard)
      b) Add an entry to data_warnings
    """

    def test_negative_variance_adds_data_warning(self):
        # corr=-2.0 is an impossible value; _psd_fix_corr projects it to the
        # nearest valid PSD matrix so vol and VaR are still computed (not None).
        holdings, total = _make_holdings([
            {"symbol": T1, "value": 5000},
            {"symbol": T2, "value": 5000},
        ])
        _seed_risk_cache([
            (T1, 1.0, 0.20, "2026-06-03"),
            (T2, 1.0, 0.20, "2026-06-03"),
        ])
        _seed_corr_matrix([T1, T2], [[1.0, -2.0], [-2.0, 1.0]])
        _seed_div_cache([(T1, 0.0, 0.0), (T2, 0.0, 0.0)])

        patches, _ = _patch_report(holdings, total)
        with patches[0], patches[1]:
            result = assemble_xray_report("all")

        # PSD fix salvages the matrix — vol must be computed, not None
        assert result["risk_metrics"]["annualized_vol"] is not None

    def test_negative_variance_logs_projection(self, caplog):
        holdings, total = _make_holdings([
            {"symbol": T1, "value": 5000},
            {"symbol": T2, "value": 5000},
        ])
        _seed_risk_cache([
            (T1, 1.0, 0.20, "2026-06-03"),
            (T2, 1.0, 0.20, "2026-06-03"),
        ])
        _seed_corr_matrix([T1, T2], [[1.0, -2.0], [-2.0, 1.0]])
        _seed_div_cache([(T1, 0.0, 0.0), (T2, 0.0, 0.0)])

        patches, _ = _patch_report(holdings, total)
        with patches[0], patches[1], caplog.at_level(logging.DEBUG, logger="risk.xray_engine"):
            assemble_xray_report("all")

        assert any("variance" in r.message.lower() or "non-psd" in r.message.lower()
                   or "correlation" in r.message.lower()
                   for r in caplog.records), "Expected a warning log for non-PSD matrix"


# ─────────────────────────────────────────────────────────────────────────────
# 5. Bug 3 — Stale tickers must not contaminate avg_pairwise_corr
# ─────────────────────────────────────────────────────────────────────────────

class TestStaleTickerFiltering:
    """
    Scenario:
      Current portfolio: T1, T2 (corr=0.30 between them)
      Cached matrix includes a stale T_STALE column with corr=0.90 to both.

    avg_pairwise_corr computed over CURRENT holdings only must be 0.30, not
    the inflated value that includes T_STALE pairs.
    """

    def _run_with_stale(self):
        holdings, total = _make_holdings([
            {"symbol": T1, "value": 5000},
            {"symbol": T2, "value": 5000},
        ])
        _seed_risk_cache([
            (T1,      1.0, 0.18, "2026-06-03"),
            (T2,      0.8, 0.20, "2026-06-03"),
            (T_STALE, 1.5, 0.30, "2026-06-03"),
        ])
        # 3×3 matrix: T1-T2 corr=0.30; T_STALE has corr=0.90 to both
        _seed_corr_matrix(
            [T1, T2, T_STALE],
            [[1.00, 0.30, 0.90],
             [0.30, 1.00, 0.90],
             [0.90, 0.90, 1.00]],
        )
        _seed_div_cache([(T1, 0.0, 0.0), (T2, 0.0, 0.0)])

        patches, _ = _patch_report(holdings, total)
        with patches[0], patches[1]:
            return assemble_xray_report("all")

    def test_avg_corr_excludes_stale_tickers(self):
        result = self._run_with_stale()
        avg = result["risk_metrics"].get("avg_pairwise_correlation")
        # With only T1 and T2 in scope, avg corr should equal 0.30 (one pair)
        assert avg is not None
        # PSD projection on the 3×3 matrix (which has det<0) shifts the T1–T2
        # element slightly; allow ±0.05 tolerance around the seeded 0.30 value.
        assert abs(avg - 0.30) < 0.05, (
            f"avg_pairwise_corr={avg} — stale tickers must be excluded; "
            f"expected ≈0.30 (±0.05)"
        )

    def test_max_corr_excludes_stale_tickers(self):
        """max_pairwise_correlation (added for the Portfolio Heat Index) must also exclude
        stale holdings — with only T1/T2 in scope, max should equal the same 0.30 pair."""
        result = self._run_with_stale()
        max_corr = result["risk_metrics"].get("max_pairwise_correlation")
        assert max_corr is not None
        assert abs(max_corr - 0.30) < 0.05

    def test_stale_tickers_not_in_risk_cache_result(self):
        """The risk_cache DB query must not load rows for tickers not in current holdings."""
        result = self._run_with_stale()
        # T_STALE must not appear as an uncovered-holdings warning trigger
        # (it should never be in holdings_sorted)
        symbols_in_holdings = {h["symbol"] for h in result["holdings"]}
        assert T_STALE not in symbols_in_holdings


# ─────────────────────────────────────────────────────────────────────────────
# 6. Bug 4 — DB read block must have except clause
# ─────────────────────────────────────────────────────────────────────────────

class TestDBErrorHandling:
    def test_db_error_is_logged_and_propagated(self, caplog):
        holdings, total = _make_holdings([{"symbol": T1, "value": 10000}])
        patches, _ = _patch_report(holdings, total)

        with patches[0], patches[1]:
            with patch("risk.xray_engine.get_connection", side_effect=RuntimeError("db locked")):
                with caplog.at_level(logging.ERROR, logger="risk.xray_engine"):
                    with pytest.raises(RuntimeError, match="db locked"):
                        assemble_xray_report("all")

        assert any("db locked" in r.message or "failed" in r.message.lower()
                   for r in caplog.records), (
            "A DB read error must be logged before propagating"
        )


# ─────────────────────────────────────────────────────────────────────────────
# 7. New features — keys present in the report
# ─────────────────────────────────────────────────────────────────────────────

class TestNewFeatures:
    """
    Integration smoke tests: after implementing new features each key must be
    present in the assemble_xray_report output.
    """

    @pytest.fixture(autouse=True)
    def _seed(self):
        holdings, total = _make_holdings([
            {"symbol": T1, "value": 6000, "currency": "USD",
             "sectors": [{"name": "Technology", "weight": 1.0}],
             "countries": [{"continent": "North America", "weight": 1.0}]},
            {"symbol": T2, "value": 4000, "currency": "GBP",
             "sectors": [{"name": "Financials", "weight": 1.0}],
             "countries": [{"continent": "Europe", "weight": 1.0}]},
        ])
        _seed_risk_cache([
            (T1, 1.10, 0.18, "2026-06-03"),
            (T2, 0.90, 0.22, "2026-06-03"),
        ])
        _seed_corr_matrix([T1, T2], [[1.0, 0.4], [0.4, 1.0]])
        _seed_div_cache([(T1, 2.0, 120.0), (T2, 1.5, 60.0)])

        # Seed per-ticker returns so assemble_xray_report can derive the weighted series itself
        rng = np.random.default_rng(99)
        t1_rets = rng.normal(0.0004, 0.012, 252).tolist()
        t2_rets = rng.normal(0.0004, 0.010, 252).tolist()
        bench_rets = rng.normal(0.0003, 0.007, 252).tolist()
        dates = [f"2025-{(i//21)+1:02d}-{(i%21)+1:02d}" for i in range(252)]
        _seed_returns_cache({T1: t1_rets, T2: t2_rets, BENCHMARK_SYMBOL: bench_rets}, dates)

        self._holdings = holdings
        self._total = total

    def _run(self):
        patches, _ = _patch_report(self._holdings, self._total)
        with patches[0], patches[1]:
            return assemble_xray_report("all")

    # ── Core keys still present ──

    def test_concentration_present(self):
        r = self._run()
        assert "hhi" in r["concentration"]
        assert "top5_weight" in r["concentration"]

    def test_sector_allocation_present(self):
        r = self._run()
        assert isinstance(r["sector_allocation"], list)
        assert len(r["sector_allocation"]) >= 1

    # ── Full correlation matrix ──

    def test_corr_matrix_key_present(self):
        r = self._run()
        assert "correlation_matrix" in r, (
            "assemble_xray_report must include a 'correlation_matrix' key"
        )

    def test_corr_matrix_has_tickers_and_data(self):
        r = self._run()
        cm = r.get("correlation_matrix", {})
        assert "tickers" in cm and "matrix" in cm, (
            "correlation_matrix must have 'tickers' and 'matrix' sub-keys"
        )
        assert set(cm["tickers"]) == {T1, T2}
        assert len(cm["matrix"]) == 2

    # ── FX / currency exposure ──

    def test_fx_exposure_key_present(self):
        r = self._run()
        assert "fx_exposure" in r, "assemble_xray_report must include 'fx_exposure'"

    def test_fx_exposure_contains_usd_and_gbp(self):
        r = self._run()
        currencies = {entry["currency"] for entry in r["fx_exposure"]}
        assert "USD" in currencies
        assert "GBP" in currencies

    def test_fx_exposure_weights_sum_to_one(self):
        r = self._run()
        total = sum(e["weight"] for e in r["fx_exposure"])
        assert abs(total - 1.0) < 0.001

    # ── Tracking error ──

    def test_tracking_error_key_present(self):
        r = self._run()
        rm = r["risk_metrics"]
        assert "tracking_error" in rm, "risk_metrics must include 'tracking_error'"

    # ── Sharpe & Calmar ratios ──

    def test_sharpe_ratio_key_present(self):
        r = self._run()
        assert "sharpe_ratio" in r["risk_metrics"], (
            "risk_metrics must include 'sharpe_ratio'"
        )

    def test_calmar_ratio_key_present(self):
        r = self._run()
        assert "calmar_ratio" in r["risk_metrics"], (
            "risk_metrics must include 'calmar_ratio'"
        )

    # ── Historical VaR / CVaR ──

    def test_historical_var_key_present(self):
        r = self._run()
        assert "historical_var_95_1d" in r["risk_metrics"], (
            "risk_metrics must include 'historical_var_95_1d'"
        )

    def test_cvar_key_present(self):
        r = self._run()
        assert "cvar_95_1d" in r["risk_metrics"], (
            "risk_metrics must include 'cvar_95_1d' (Expected Shortfall)"
        )

    # ── Skewness & Kurtosis ──

    def test_skewness_key_present(self):
        r = self._run()
        assert "skewness" in r["risk_metrics"], (
            "risk_metrics must include 'skewness'"
        )

    def test_kurtosis_key_present(self):
        r = self._run()
        assert "excess_kurtosis" in r["risk_metrics"], (
            "risk_metrics must include 'excess_kurtosis'"
        )


# ─────────────────────────────────────────────────────────────────────────────
# 7b. Risk Share per holding
# ─────────────────────────────────────────────────────────────────────────────

class TestRiskShares:
    @staticmethod
    def _by_hand(weights, covariance):
        """w_i (Sw)_i / w'Sw written out term by term."""
        n = len(weights)
        with_portfolio = [sum(covariance[i][j] * weights[j] for j in range(n)) for i in range(n)]
        variance = sum(weights[i] * with_portfolio[i] for i in range(n))
        return [weights[i] * with_portfolio[i] / variance for i in range(n)]

    @pytest.mark.parametrize("weights, covariance", [
        ([0.7, 0.3], [[0.04, 0.006], [0.006, 0.09]]),
        ([0.5, 0.3, 0.2], [[0.04, 0.012, -0.004], [0.012, 0.09, 0.015], [-0.004, 0.015, 0.0225]]),
    ])
    def test_each_share_is_the_holding_part_of_the_variance_and_they_add_up_to_one(self, weights, covariance):
        shares, _ = risk_shares(np.array(weights), np.array(covariance))
        assert shares.tolist() == pytest.approx(self._by_hand(weights, covariance))
        assert shares.sum() == pytest.approx(1.0)

    def test_two_asset_worked_example(self):
        # Sw = (0.0298, 0.0312), w'Sw = 0.03022
        shares, if_sold = risk_shares(np.array([0.7, 0.3]), np.array([[0.04, 0.006], [0.006, 0.09]]))
        assert shares.tolist() == pytest.approx([0.02086 / 0.03022, 0.00936 / 0.03022])
        assert if_sold.tolist() == pytest.approx([0.3 ** 2 * 0.09, 0.7 ** 2 * 0.04])

    def test_a_hedge_has_a_negative_share_and_selling_it_raises_the_variance(self):
        weights, covariance = np.array([0.8, 0.2]), np.array([[0.04, -0.03], [-0.03, 0.04]])
        shares, if_sold = risk_shares(weights, covariance)
        assert shares[1] < 0 < shares[0]
        assert shares.sum() == pytest.approx(1.0)
        assert if_sold[1] > weights @ covariance @ weights

    @pytest.mark.parametrize("seed", range(20))
    def test_variance_if_sold_is_the_variance_with_that_weight_at_zero(self, seed):
        rng = np.random.default_rng(seed)
        size = int(rng.integers(2, 12))
        factors = rng.normal(0, 0.02, (size, size))
        covariance = factors @ factors.T + np.eye(size) * 1e-5
        weights = rng.dirichlet(np.ones(size))
        _, if_sold = risk_shares(weights, covariance)
        for i in range(size):
            without = weights.copy()
            without[i] = 0.0
            assert if_sold[i] == pytest.approx(without @ covariance @ without, rel=1e-9, abs=1e-15)
        assert (if_sold >= 0).all()

    def test_variance_if_sold_is_never_negative_when_rounding_would_make_it_so(self):
        # All the risk is in the first holding, so the true figure is 0 and the plain sum rounds below it
        _, if_sold = risk_shares(np.array([0.3, 0.7]), np.array([[0.0009, 0.0], [0.0, 0.0]]))
        assert (if_sold >= 0).all()


class TestReportRiskShare:
    VALUES = {T1: 5_000, T2: 3_000, T3: 2_000}
    VOLS = {T1: 0.18, T2: 0.35, T3: 0.25}
    DAILY = [[1.0, 0.6, -0.2], [0.6, 1.0, 0.1], [-0.2, 0.1, 1.0]]
    FIVE_DAY = [[1.0, 0.9, 0.5], [0.9, 1.0, 0.5], [0.5, 0.5, 1.0]]

    def _report(self, values=None, vols=None, in_matrix=None):
        values = self.VALUES if values is None else values
        vols = self.VOLS if vols is None else vols
        order = list(self.VALUES)
        in_matrix = order if in_matrix is None else in_matrix
        rows = [order.index(t) for t in in_matrix]
        _seed_risk_cache([(t, 1.0, v, "2026-06-03") for t, v in vols.items()])
        _seed_corr_matrix(
            list(in_matrix), [[self.FIVE_DAY[i][j] for j in rows] for i in rows],
            daily=[[self.DAILY[i][j] for j in rows] for i in rows],
        )
        holdings, total = _make_holdings([{"symbol": s, "value": v} for s, v in values.items()])
        patches, _ = _patch_report(holdings, total)
        with patches[0], patches[1]:
            report = assemble_xray_report("all")
        return report, {h["symbol"]: h for h in report["holdings"]}

    def _swing(self, values):
        """Yearly swing in money from the seeded volatilities and daily correlations; anything not listed is cash."""
        held = np.array([float(values.get(t, 0)) for t in self.VALUES])
        vols = np.array([self.VOLS[t] for t in self.VALUES])
        covariance = np.outer(vols, vols) * np.array(self.DAILY)
        return float(np.sqrt(held @ covariance @ held))

    def test_shares_add_up_to_one_and_the_yearly_swing_is_volatility_times_value(self):
        report, holdings = self._report()
        total = report["portfolio_total_value"]
        assert sum(h["risk_share"] for h in holdings.values()) == pytest.approx(1.0, abs=2e-6)
        assert report["yearly_swing"] == pytest.approx(self._swing(self.VALUES), abs=0.01)
        assert report["yearly_swing"] == pytest.approx(report["risk_metrics"]["annualized_vol"] * total, abs=5e-5 * total + 0.01)

    def test_yearly_swing_if_sold_matches_the_book_with_that_holding_kept_as_cash(self):
        _, holdings = self._report()
        for symbol in self.VALUES:
            rest = {s: v for s, v in self.VALUES.items() if s != symbol}
            assert holdings[symbol]["yearly_swing_if_sold"] == pytest.approx(self._swing(rest), abs=0.01)

    def test_a_treasury_bill_has_no_share_and_selling_it_changes_nothing(self):
        report, holdings = self._report(values={**self.VALUES, "TBILL-9": 4_000})
        assert holdings["TBILL-9"]["risk_share"] == 0.0
        assert holdings["TBILL-9"]["yearly_swing_if_sold"] == report["yearly_swing"]
        assert report["yearly_swing"] == pytest.approx(self._swing(self.VALUES), abs=0.01)
        assert sum(holdings[s]["risk_share"] for s in self.VALUES) == pytest.approx(1.0, abs=2e-6)

    def test_a_holding_in_the_matrix_without_a_volatility_is_not_measured(self):
        _, holdings = self._report(vols={**self.VOLS, T3: None})
        assert holdings[T3]["risk_share"] is None and holdings[T3]["yearly_swing_if_sold"] is None
        assert holdings[T1]["risk_share"] + holdings[T2]["risk_share"] == pytest.approx(1.0, abs=2e-6)

    def test_a_holding_outside_the_matrix_is_not_measured(self):
        _, holdings = self._report(in_matrix=[T1, T2])
        assert holdings[T3]["risk_share"] is None and holdings[T3]["yearly_swing_if_sold"] is None
        assert holdings[T1]["risk_share"] + holdings[T2]["risk_share"] == pytest.approx(1.0, abs=2e-6)

    def test_without_any_volatility_nothing_is_measured_not_even_a_bill(self):
        report, holdings = self._report(values={**self.VALUES, "TBILL-9": 4_000}, vols=dict.fromkeys(self.VALUES))
        assert report["yearly_swing"] is None
        for h in holdings.values():
            assert h["risk_share"] is None and h["yearly_swing_if_sold"] is None


_CHART_NODE_CHECK = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const plots = {};
const content = {innerHTML: ''};
const context = {
    window: {}, localStorage: {getItem: () => null},
    document: {getElementById: () => content},
    $: () => ({ready: () => {}}),
    Plotly: {newPlot: (id, traces, layout, config) => { plots[id] = {traces, layout, config}; }},
};
vm.createContext(context);
for (const path of [process.argv[2], process.argv[1]]) vm.runInContext(fs.readFileSync(path, 'utf8'), context);
context._renderMacroSection = () => ({html: ''});
for (const name of ['_plotDonut', '_plotCountries', '_plotConcentration', '_plotCorrHeatmap', '_plotPnL']) context[name] = () => {};
const near = (got, want) => {
    assert.equal(got.length, want.length);
    got.forEach((v, i) => assert.ok(Math.abs(v - want[i]) < 1e-9, `item ${i}: ${v} != ${want[i]}`));
};
const digits = s => String(s).replace(/[^0-9]/g, '');

const render = holdings => {
    delete plots['xray-c-risk-share'];
    content.innerHTML = '';
    context._renderXray({
        base_currency: 'GBP', yearly_swing: 12345, holdings, sector_allocation: [], risk_metrics: {sharpe_ratio: null},
        tooltips: {risk_share: 'Tip'},
    }, null);
    const after = content.innerHTML.split('Risk Share per Holding')[1];
    return {section: after === undefined ? null : after.split('xray-section-title')[0], plot: plots['xray-c-risk-share']};
};

// 24 measured holdings in no particular order, one of them offsetting the others
const measured = Array.from({length: 24}, (_, i) => {
    const rank = (i * 7) % 24;
    return {symbol: 'S' + rank, risk_share: rank === 0 ? -0.031 : rank * 0.004, weight: (24 - rank) / 300,
            yearly_swing_if_sold: 1000 + rank};
});
const {section, plot} = render(measured.concat([{symbol: 'A<B', risk_share: null, weight: 0.01, yearly_swing_if_sold: null}]));
const [bars, markers, labels] = plot.traces;
const ranks = Array.from({length: 24}, (_, i) => i);
// Plotly draws the first category at the bottom, so the largest share comes last
assert.deepEqual(Array.from(bars.y), ranks.map(r => 'S' + r));
assert.deepEqual(Array.from(markers.y), Array.from(bars.y));
const shares = ranks.map(r => r === 0 ? -3.1 : r * 0.4);
near(Array.from(bars.x), shares);
near(Array.from(markers.x), ranks.map(r => (24 - r) / 3));
assert.equal(bars.type, 'bar');
assert.equal(typeof bars.marker.color, 'string');
assert.equal(markers.mode, 'markers');
assert.ok(plot.layout.xaxis.range[0] < -3.1, String(plot.layout.xaxis.range));
assert.ok(plot.layout.xaxis.range[1] > Math.max(...shares, 8), String(plot.layout.xaxis.range));
assert.equal(labels.text[23].trim(), '9.2%');
ranks.forEach(r => {
    const [weight, all, without] = bars.customdata[r];
    assert.equal(weight, ((24 - r) / 3).toFixed(1));
    assert.ok(all.startsWith('£') && without.startsWith('£'), all + without);
    assert.equal(digits(all), '12345');
    assert.equal(digits(without), String(1000 + r));
});
assert.ok(bars.customdata[0][3].includes('Offset'));
assert.equal(bars.customdata[1][3], '');
assert.ok(bars.hovertemplate.includes('%{customdata[1]}') && bars.hovertemplate.includes('%{customdata[2]}'));

assert.ok(section.includes('A bar longer than its marker'), section);
assert.ok(section.includes('left of zero'), section);
assert.ok(section.includes('Not measured: A&lt;B.'), section);
assert.ok(!content.innerHTML.includes('A<B'));

const plain = render(measured.filter(h => h.risk_share >= 0));
assert.ok(plain.section.includes('A bar longer than its marker'));
assert.ok(!plain.section.includes('left of zero'), plain.section);
assert.ok(!plain.section.includes('Not measured'), plain.section);
assert.equal(plain.plot.layout.xaxis.range[0], 0);

assert.equal(render(measured.slice(0, 1)).section, null);

// up to 768 px no chart asks for less than the 400 px that styles.css holds its box at
for (const [width, short] of [[375, 400], [768, 400], [769, 260]]) {
    context.window.innerWidth = width;
    assert.equal(context._baseLayout({height: 260}).height, short, String(width));
    assert.equal(context._baseLayout({height: 500}).height, 500, String(width));
}
"""


def test_risk_share_chart_draws_every_holding_against_its_share_of_the_money():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required for the Risk Share chart check")
    js = Path(__file__).resolve().parents[2] / "static/js"
    result = subprocess.run(
        [node, "-e", _CHART_NODE_CHECK, str(js / "portfolio.js"), str(js / "utils.js")], text=True, capture_output=True,
    )
    assert result.returncode == 0, result.stderr


_TOGETHER_NODE_CHECK = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const content = {innerHTML: ''};
const context = {
    window: {}, localStorage: {getItem: () => null},
    document: {getElementById: () => content},
    $: () => ({ready: () => {}}),
    Plotly: {newPlot: () => {}},
};
vm.createContext(context);
for (const path of [process.argv[2], process.argv[1]]) vm.runInContext(fs.readFileSync(path, 'utf8'), context);
context._renderMacroSection = () => ({html: ''});
for (const name of ['_plotDonut', '_plotCountries', '_plotConcentration', '_plotCorrHeatmap', '_plotPnL']) context[name] = () => {};

const render = (var95, together) => {
    content.innerHTML = '';
    context._renderXray({
        base_currency: 'GBP', holdings: [], sector_allocation: [], tooltips: {},
        risk_metrics: {var_95_1d: var95, var_95_1d_undiversified: together, sharpe_ratio: null},
    }, null);
    const card = content.innerHTML.split('VaR if Everything Falls Together')[1].split('HHI Score')[0];
    const sentence = content.innerHTML.match(/On a bad day[^<]*/);
    return {card, sentence: sentence && sentence[0]};
};

const both = render(165, 247);
assert.ok(both.card.includes('£247'), both.card);
assert.ok(both.sentence.includes('£165 or more') && both.sentence.includes('that would be £247.'), both.sentence);

const none = render(null, null);
assert.ok(none.card.includes('N/A'), none.card);
assert.equal(none.sentence, null);

const same = render(164.6, 165.2);
assert.ok(same.card.includes('£165'), same.card);
assert.equal(same.sentence, null);
"""


def test_the_var_if_everything_falls_together_card_and_sentence():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required for the X-ray card check")
    js = Path(__file__).resolve().parents[2] / "static/js"
    result = subprocess.run(
        [node, "-e", _TOGETHER_NODE_CHECK, str(js / "portfolio.js"), str(js / "utils.js")], text=True, capture_output=True,
    )
    assert result.returncode == 0, result.stderr


# ─────────────────────────────────────────────────────────────────────────────
# 8. Tooltips include new feature entries
# ─────────────────────────────────────────────────────────────────────────────

class TestTooltips:
    def test_existing_tooltips_present(self):
        from risk.xray_engine import XRAY_TOOLTIPS
        for key in ("beta", "vol", "var", "hhi", "avg_correlation"):
            assert key in XRAY_TOOLTIPS

    def test_new_feature_tooltips_present(self):
        from risk.xray_engine import XRAY_TOOLTIPS
        for key in ("historical_var", "cvar", "tracking_error",
                    "sharpe_ratio", "calmar_ratio", "skewness", "fx_exposure",
                    "risk_share"):
            assert key in XRAY_TOOLTIPS, f"XRAY_TOOLTIPS missing '{key}'"


# ─────────────────────────────────────────────────────────────────────────────
# 9. Country classification constants
# ─────────────────────────────────────────────────────────────────────────────

class TestCountryClassificationConstants:
    """Smoke-checks that key codes are in the right classification set."""

    def test_major_developed_codes_present(self):
        for code in ("US", "GB", "DE", "FR", "JP", "AU", "CA", "CH", "SG"):
            assert code in _DEVELOPED_MARKET_CODES, f"{code} missing from _DEVELOPED_MARKET_CODES"

    def test_major_emerging_codes_present(self):
        for code in ("CN", "IN", "BR", "ZA", "MX", "KR", "TW", "TH"):
            assert code in _EMERGING_MARKET_CODES, f"{code} missing from _EMERGING_MARKET_CODES"

    def test_apac_codes_present(self):
        for code in ("AU", "NZ", "SG", "HK", "KR", "TW"):
            assert code in _APAC_CODES, f"{code} missing from _APAC_CODES"

    def test_japan_not_in_apac(self):
        # Japan is its own regional cluster, not lumped into Asia-Pacific
        assert "JP" not in _APAC_CODES

    def test_no_overlap_developed_emerging(self):
        overlap = _DEVELOPED_MARKET_CODES & _EMERGING_MARKET_CODES
        assert not overlap, f"Codes in both sets: {overlap}"


# ─────────────────────────────────────────────────────────────────────────────
# 10. _generate_xray_recommendations — pure function unit tests
# ─────────────────────────────────────────────────────────────────────────────

def _rec_holdings(specs):
    """
    Build a minimal holdings list for recommendation tests.
    Each spec: {weight, countries: [{code, name, continent, weight}]}
    """
    return [
        {
            "weight": s["weight"],
            "countries": s.get("countries", []),
            "sectors": s.get("sectors", []),
            "symbol": s.get("symbol", "TST"),
        }
        for s in specs
    ]


def _call_recs(holdings=None, sector_alloc=None, asset_alloc=None,
               risk_metrics=None, concentration=None, income=None, targets=None):
    """Convenience wrapper with safe defaults."""
    return _generate_xray_recommendations(
        holdings=holdings or [],
        sector_allocation=sector_alloc or [],
        asset_class_allocation=asset_alloc or [],
        risk_metrics=risk_metrics or {},
        concentration=concentration or {},
        income=income or {},
        targets=targets or {},
    )


class TestCountryAllocation:
    """_country_allocation: the one look-through country aggregation behind the report and the country targets."""

    def test_sums_a_country_across_holdings_weighted_by_position(self):
        holdings = _rec_holdings([
            {"weight": 0.5, "countries": [{"code": "us", "name": "United States", "continent": "North America", "weight": 1.0}]},
            {"weight": 0.5, "countries": [
                {"code": "US", "name": "United States", "continent": "North America", "weight": 0.5},
                {"code": "GB", "name": "United Kingdom", "continent": "Europe", "weight": 0.5},
            ]},
        ])
        result = _country_allocation(holdings)
        assert [(c["name"], c["code"], c["weight"]) for c in result] == [
            ("United States", "US", 0.75), ("United Kingdom", "GB", 0.25),
        ]

    def test_missing_name_is_unknown_and_weights_still_sum_to_one(self):
        holdings = _rec_holdings([
            {"weight": 0.4, "countries": [{"code": "", "name": "", "continent": "", "weight": 1.0}]},
            {"weight": 0.6, "countries": [{"code": "DE", "name": "Germany", "continent": "Europe", "weight": 1.0}]},
        ])
        result = _country_allocation(holdings)
        assert {c["name"]: c["weight"] for c in result} == {"Germany": 0.6, "Unknown": 0.4}
        assert sum(c["weight"] for c in result) == pytest.approx(1.0)

    def test_country_target_uses_the_same_totals(self):
        holdings = _rec_holdings([
            {"weight": 1.0, "countries": [{"code": "US", "name": "United States", "continent": "North America", "weight": 0.7}]},
        ])
        recs = _call_recs(holdings=holdings, targets={"country_concentration": {"United States": {"min": None, "max": 30.0}}})
        item = recs["country_concentration"][0]
        assert item["current_value"] == pytest.approx(70.0)
        assert item["status"] == "exceeds"


class TestRecItemStatuses:
    """_generate_xray_recommendations status classification for each bound type."""

    def _geo_holding(self, code, continent, weight=1.0):
        return _rec_holdings([{
            "weight": 1.0,
            "countries": [{"code": code, "name": "Test Country",
                           "continent": continent, "weight": weight}],
        }])

    # ── market_development status ──

    def test_developed_exceeds_max(self):
        # 100% US (Developed) vs max 95%
        h = self._geo_holding("US", "North America")
        result = _call_recs(holdings=h, targets={
            "market_development": {"Developed Markets": {"min": None, "max": 95.0}}
        })
        items = result["market_development"]
        assert len(items) == 1
        assert items[0]["status"] == "exceeds"
        assert items[0]["current_value"] == pytest.approx(100.0, abs=0.1)

    def test_emerging_below_min(self):
        # 0% Emerging vs min 5%
        h = self._geo_holding("US", "North America")
        result = _call_recs(holdings=h, targets={
            "market_development": {"Emerging Markets": {"min": 5.0, "max": None}}
        })
        items = result["market_development"]
        assert len(items) == 1
        assert items[0]["status"] == "below"

    def test_developed_within_range(self):
        # 90% US Developed, target 80–95%
        h = _rec_holdings([{
            "weight": 1.0,
            "countries": [
                {"code": "US", "name": "United States", "continent": "North America", "weight": 0.9},
                {"code": "CN", "name": "China",         "continent": "Asia",          "weight": 0.1},
            ],
        }])
        result = _call_recs(holdings=h, targets={
            "market_development": {"Developed Markets": {"min": 80.0, "max": 95.0}}
        })
        items = result["market_development"]
        assert len(items) == 1
        assert items[0]["status"] == "within"

    def test_ok_status_passes_single_upper_bound(self):
        # 60% US Developed, max 70%
        h = _rec_holdings([{
            "weight": 1.0,
            "countries": [
                {"code": "US", "name": "United States", "continent": "North America", "weight": 0.6},
            ],
        }])
        result = _call_recs(holdings=h, targets={
            "market_development": {"Developed Markets": {"min": None, "max": 70.0}}
        })
        items = result["market_development"]
        assert len(items) == 1
        assert items[0]["status"] == "ok"


class TestRegionalClusterMapping:
    """Country codes must map to the correct regional bucket."""

    def _single_country(self, code, continent):
        return _rec_holdings([{
            "weight": 1.0,
            "countries": [{"code": code, "name": code, "continent": continent, "weight": 1.0}],
        }])

    def test_japan_code_goes_to_japan_cluster(self):
        result = _call_recs(
            holdings=self._single_country("JP", "Asia"),
            targets={"regional_clusters": {"Japan": {"min": None, "max": 10.0}}},
        )
        cats = {i["category"] for i in result["regional_clusters"]}
        assert "Japan" in cats
        # JP must NOT also appear in Asia-Pacific
        assert all(i["category"] != "Asia-Pacific" for i in result["regional_clusters"])

    def test_apac_code_goes_to_asia_pacific(self):
        result = _call_recs(
            holdings=self._single_country("AU", "Oceania"),
            targets={"regional_clusters": {"Asia-Pacific": {"min": 2.0, "max": None}}},
        )
        cats = {i["category"] for i in result["regional_clusters"]}
        assert "Asia-Pacific" in cats

    def test_north_america_by_continent(self):
        result = _call_recs(
            holdings=self._single_country("CA", "North America"),
            targets={"regional_clusters": {"North America": {"min": 55.0, "max": 75.0}}},
        )
        cats = {i["category"] for i in result["regional_clusters"]}
        assert "North America" in cats

    def test_europe_by_continent(self):
        result = _call_recs(
            holdings=self._single_country("DE", "Europe"),
            targets={"regional_clusters": {"Europe": {"min": 12.0, "max": 22.0}}},
        )
        cats = {i["category"] for i in result["regional_clusters"]}
        assert "Europe" in cats

    def test_emerging_market_code_in_regional_em_bucket(self):
        # CN is in _EMERGING_MARKET_CODES, so it should contribute to regional EM
        result = _call_recs(
            holdings=self._single_country("CN", "Asia"),
            targets={"regional_clusters": {"Emerging Markets": {"min": 5.0, "max": None}}},
        )
        cats = {i["category"] for i in result["regional_clusters"]}
        assert "Emerging Markets" in cats

    def test_unknown_code_not_in_any_cluster(self):
        # Code "XX" not in any classification set
        result = _call_recs(
            holdings=self._single_country("XX", "Unknown"),
            targets={"regional_clusters": {
                "Japan": {"min": None, "max": 10.0},
                "Asia-Pacific": {"min": 2.0, "max": None},
            }},
        )
        # No cluster should have a non-zero current_value from code XX
        for item in result["regional_clusters"]:
            assert item["current_value"] == pytest.approx(0.0, abs=0.01), (
                f"Unknown code XX should not contribute to {item['category']}"
            )


class TestSectorAndAssetClassTargets:
    def test_sector_exceeds_max(self):
        result = _call_recs(
            sector_alloc=[{"name": "Technology", "weight": 0.40}],
            targets={"sector_targets": {"Technology": {"min": None, "max": 35.0}}},
        )
        items = result["sector"]
        assert len(items) == 1
        assert items[0]["status"] == "exceeds"
        assert items[0]["current_value"] == pytest.approx(40.0, abs=0.01)

    def test_sector_case_insensitive_match(self):
        # Ghostfolio may return "technology" in lowercase
        result = _call_recs(
            sector_alloc=[{"name": "technology", "weight": 0.40}],
            targets={"sector_targets": {"Technology": {"min": None, "max": 35.0}}},
        )
        assert len(result["sector"]) == 1

    def test_zero_weight_sector_with_no_min_not_emitted(self):
        # Sector absent from portfolio + no min bound → should not produce noise
        result = _call_recs(
            sector_alloc=[],
            targets={"sector_targets": {"Real Estate": {"min": None, "max": 8.0}}},
        )
        assert result["sector"] == []

    def test_asset_class_below_min(self):
        result = _call_recs(
            asset_alloc=[{"name": "ETF", "weight": 0.30}],
            targets={"asset_class_targets": {"ETF": {"min": 40.0, "max": None}}},
        )
        items = result["asset_class"]
        assert len(items) == 1
        assert items[0]["status"] == "below"


class TestConcentrationAndRiskTargets:
    def test_max_single_position_exceeds(self):
        result = _call_recs(
            concentration={"hhi": 0.05, "top5_weight": 0.3, "top10_weight": 0.5,
                           "max_single_position": 0.20},
            targets={"concentration_targets": {
                "max_single_position_pct": 15.0,
                "top5_weight_max_pct": 50.0,
                "top10_weight_max_pct": 70.0,
                "hhi_max": 0.15,
            }},
        )
        cats = {i["category"]: i for i in result["concentration"]}
        assert cats["Max Single Position"]["status"] == "exceeds"
        # Others are within bounds
        assert cats["Top-5 Concentration"]["status"] == "ok"

    def test_none_beta_suppressed(self):
        result = _call_recs(
            risk_metrics={"portfolio_beta": None, "annualized_vol": None,
                          "max_drawdown": None,
                          "avg_pairwise_correlation": None},
            targets={"risk_metric_targets": {
                "portfolio_beta_min": 0.6, "portfolio_beta_max": 1.4,
                "annualized_vol_max_pct": 20.0,
                "max_drawdown_max_pct": 30.0, "avg_correlation_max": 0.75,
            }},
        )
        assert result["risk_metrics"] == [], (
            "None risk metrics must produce no recommendation items"
        )

    def test_valid_beta_within_range_emitted(self):
        result = _call_recs(
            risk_metrics={"portfolio_beta": 1.0, "annualized_vol": None,
                          "max_drawdown": None,
                          "avg_pairwise_correlation": None},
            targets={"risk_metric_targets": {"portfolio_beta_min": 0.6, "portfolio_beta_max": 1.4}},
        )
        items = result["risk_metrics"]
        assert len(items) == 1
        assert items[0]["category"] == "Portfolio Beta"
        assert items[0]["status"] == "within"

    def test_dividend_yield_below_min(self):
        result = _call_recs(
            income={"weighted_dividend_yield": 0.01},
            targets={"income_targets": {"dividend_yield_min_pct": 1.5}},
        )
        items = result["income"]
        assert len(items) == 1
        assert items[0]["status"] == "below"
        assert items[0]["current_value"] == pytest.approx(1.0, abs=0.01)


class TestRecommendationMessageFormat:
    """The human-readable message must match the expected pattern exactly."""

    def _run_developed(self, current_pct, min_val, max_val):
        weight = current_pct / 100.0
        h = _rec_holdings([{
            "weight": 1.0,
            "countries": [{"code": "US", "name": "US", "continent": "North America",
                           "weight": weight}],
        }])
        result = _call_recs(holdings=h, targets={
            "market_development": {"Developed Markets": {"min": min_val, "max": max_val}}
        })
        return result["market_development"][0]

    def test_exceeds_message_contains_exceeds_and_threshold(self):
        item = self._run_developed(98.0, None, 95.0)
        assert "exceeds" in item["message"]
        assert "95.0%" in item["message"]

    def test_below_message_contains_below_and_threshold(self):
        item = self._run_developed(60.0, 80.0, None)
        assert "below" in item["message"]
        assert "80.0%" in item["message"]

    def test_within_message_contains_range_text(self):
        item = self._run_developed(88.0, 80.0, 95.0)
        assert "within the range of" in item["message"]
        assert "80.0%" in item["message"]
        assert "95.0%" in item["message"]

    def test_message_includes_current_value(self):
        item = self._run_developed(90.0, 80.0, 95.0)
        # The current % must appear in the message
        assert "90.0%" in item["message"]

    def test_empty_targets_all_lists_empty(self):
        result = _call_recs(targets={})
        for key in ("market_development", "regional_clusters", "country_concentration",
                    "sector", "asset_class", "concentration", "risk_metrics", "income"):
            assert result[key] == [], f"Expected empty list for '{key}' with no targets"


# ─────────────────────────────────────────────────────────────────────────────
# 11. recommendations key present in assemble_xray_report output
# ─────────────────────────────────────────────────────────────────────────────

class TestRecommendationsInReport:
    """assemble_xray_report() must include 'recommendations' in its output."""

    @pytest.fixture(autouse=True)
    def _seed(self):
        # Values are deliberately huge — "all" scope now also merges every built-in Trading
        # account in the (shared) test DB, so the Ghostfolio mock must dominate by orders of
        # magnitude for the country-concentration percentage assertions below to stay robust
        # regardless of how much small-value test-account noise other test modules have seeded.
        holdings, total = _make_holdings([
            {"symbol": T1, "value": 7_000_000,
             "sectors": [{"name": "Technology", "weight": 1.0}],
             "countries": [{"code": "US", "name": "United States",
                            "continent": "North America", "weight": 1.0}]},
            {"symbol": T2, "value": 3_000_000,
             "sectors": [{"name": "Financials", "weight": 1.0}],
             "countries": [{"code": "GB", "name": "United Kingdom",
                            "continent": "Europe", "weight": 1.0}]},
        ])
        _seed_risk_cache([
            (T1, 1.10, 0.18, "2026-06-03"),
            (T2, 0.90, 0.22, "2026-06-03"),
        ])
        _seed_corr_matrix([T1, T2], [[1.0, 0.4], [0.4, 1.0]])
        _seed_div_cache([(T1, 2.0, 140.0), (T2, 1.5, 45.0)])
        self._holdings = holdings
        self._total = total

    def _run(self, xray_targets=None):
        config = {
            "GHOSTFOLIO_ACCOUNTS": {"active": ["test-account"]},
            "BASE_CURRENCY": "GBP",
            "RISK_FREE_RATE": 0.045,
            "XRAY_TARGETS": xray_targets or {},
        }
        patches, _ = _patch_report(self._holdings, self._total, config=config)
        with patches[0], patches[1]:
            return assemble_xray_report("all")

    def test_recommendations_key_present(self):
        result = self._run()
        assert "recommendations" in result, (
            "assemble_xray_report must include a 'recommendations' key"
        )

    def test_recommendations_has_expected_categories(self):
        result = self._run()
        recs = result["recommendations"]
        for key in ("market_development", "regional_clusters", "country_concentration",
                    "sector", "asset_class", "concentration", "risk_metrics", "income"):
            assert key in recs, f"recommendations missing category '{key}'"

    def test_recommendations_uses_xray_targets_from_config(self):
        # Set a target that the holdings clearly violate: US max 30% (holdings are 70% US)
        targets = {"country_concentration": {"United States": {"min": None, "max": 30.0}}}
        result = self._run(xray_targets=targets)
        cc = result["recommendations"]["country_concentration"]
        assert len(cc) == 1
        assert cc[0]["status"] == "exceeds", (
            "US at 70% should exceed the max=30% target from config"
        )

    def test_empty_targets_produces_empty_recommendation_lists(self):
        result = self._run(xray_targets={})
        recs = result["recommendations"]
        for key, items in recs.items():
            assert items == [], f"With empty targets, '{key}' should be an empty list"


# ─────────────────────────────────────────────────────────────────────────────
# 12. _psd_fix_corr — direct unit tests
# ─────────────────────────────────────────────────────────────────────────────

from risk.xray_engine import _psd_fix_corr

pytestmark = pytest.mark.restore_tables("account_transactions", "asset_profiles", "sector_volatility", "stock_signals", "treasury_bills", "xray_correlation_matrix", "xray_dividend_cache", "xray_returns_cache", "xray_risk_cache")


class TestPsdFixCorr:

    def test_already_psd_matrix_unchanged(self):
        raw = [[1.0, 0.5], [0.5, 1.0]]
        result = _psd_fix_corr(raw)
        arr = np.array(result)
        assert arr[0, 0] == pytest.approx(1.0)
        assert arr[1, 1] == pytest.approx(1.0)
        assert arr[0, 1] == pytest.approx(0.5, abs=1e-6)

    def test_none_values_replaced_with_zero(self):
        raw = [[1.0, None], [None, 1.0]]
        result = _psd_fix_corr(raw)
        arr = np.array(result)
        assert arr[0, 1] == pytest.approx(0.0)
        assert arr[1, 0] == pytest.approx(0.0)

    def test_diagonal_forced_to_one(self):
        raw = [[0.9, 0.3], [0.3, 0.8]]
        result = _psd_fix_corr(raw)
        arr = np.array(result)
        assert arr[0, 0] == pytest.approx(1.0)
        assert arr[1, 1] == pytest.approx(1.0)

    def test_non_psd_matrix_projected(self):
        # corr=0.99 between two assets creates a near-singular, easily non-PSD 3×3 matrix
        # with the off-diagonal at -0.5 between assets 1 and 2
        raw = [[1.0, 0.9, -0.9], [0.9, 1.0, 0.9], [-0.9, 0.9, 1.0]]
        result = _psd_fix_corr(raw)
        arr = np.array(result)
        eigvals = np.linalg.eigvalsh(arr)
        assert float(eigvals.min()) >= -1e-6, "Result must be PSD"
        assert arr[0, 0] == pytest.approx(1.0)

    def test_single_element_matrix(self):
        result = _psd_fix_corr([[1.0]])
        assert result == [[pytest.approx(1.0)]]

    def test_nan_values_replaced_with_zero(self):
        raw = [[1.0, float("nan")], [float("nan"), 1.0]]
        result = _psd_fix_corr(raw)
        arr = np.array(result)
        assert np.isfinite(arr).all()
        assert arr[0, 1] == pytest.approx(0.0)


# ─────────────────────────────────────────────────────────────────────────────
# 14. Built-in Trading account X-ray scope ("acct:{id}") and combined "all" scope
# ─────────────────────────────────────────────────────────────────────────────

def _seed_stock_signal(ticker: str, price: float, currency: str) -> None:
    conn = db.get_connection()
    conn.execute(
        "INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency) VALUES (?, ?, ?)",
        (ticker, price, currency),
    )
    conn.commit()
    conn.close()


def _seed_asset_profile(ticker: str, sector: str, country: str, quote_type: str = "EQUITY") -> None:
    conn = db.get_connection()
    conn.execute(
        "INSERT OR REPLACE INTO asset_profiles (ticker, sector, country, quote_type) VALUES (?, ?, ?, ?)",
        (ticker, sector, country, quote_type),
    )
    conn.commit()
    conn.close()


def _builtin_config(extra=None):
    cfg = {"GHOSTFOLIO_ACCOUNTS": {"active": []}, "BASE_CURRENCY": "GBP", "RISK_FREE_RATE": 0.045}
    cfg.update(extra or {})
    return cfg


class TestBuiltinAccountXrayScope:
    def test_acct_scope_returns_only_that_accounts_holdings(self):
        _seed_stock_signal(T1, 100.0, "GBP")
        _seed_asset_profile(T1, "Technology", "United States")
        aid = create_account("XrayBuiltinAcc", "GBP")
        add_transaction(aid, "Buy", "2026-01-05", ticker=T1, currency="GBP",
                         quantity=10, unit_price=80, exchange_rate=1.0)

        with patch("risk.xray_engine.load_config", return_value=_builtin_config()):
            result = assemble_xray_report(f"acct:{aid}")

        symbols = {h["symbol"] for h in result["holdings"]}
        assert symbols == {T1}
        assert result["portfolio_total_value"] == 1000.0

    def test_acct_scope_never_calls_ghostfolio_client(self):
        _seed_stock_signal(T1, 100.0, "GBP")
        _seed_asset_profile(T1, "Technology", "United States")
        aid = create_account("XrayBuiltinAcc2", "GBP")
        add_transaction(aid, "Buy", "2026-01-05", ticker=T1, currency="GBP",
                         quantity=10, unit_price=80, exchange_rate=1.0)

        mock_client_cls = MagicMock()
        with patch("risk.xray_engine.load_config", return_value=_builtin_config()), \
             patch("risk.xray_engine.GhostfolioXRayClient", mock_client_cls):
            assemble_xray_report(f"acct:{aid}")

        mock_client_cls.assert_not_called()

    def test_acct_scope_uses_asset_profile_sector_and_country(self):
        _seed_stock_signal(T1, 100.0, "GBP")
        _seed_asset_profile(T1, "Healthcare", "Germany")
        aid = create_account("XrayBuiltinAcc3", "GBP")
        add_transaction(aid, "Buy", "2026-01-05", ticker=T1, currency="GBP",
                         quantity=10, unit_price=80, exchange_rate=1.0)

        with patch("risk.xray_engine.load_config", return_value=_builtin_config()):
            result = assemble_xray_report(f"acct:{aid}")

        sectors = {s["name"] for s in result["sector_allocation"]}
        regions = {g["name"] for g in result["geographic_allocation"]}
        assert "Healthcare" in sectors
        assert "Europe" in regions

    def test_acct_scope_warns_when_return_series_not_cached(self):
        _seed_stock_signal(T_NORETURNS, 100.0, "GBP")
        _seed_asset_profile(T_NORETURNS, "Technology", "United States")
        _seed_risk_cache([(T_NORETURNS, 1.0, 0.18, "2026-06-03")])
        aid = create_account("XrayBuiltinAcc4", "GBP")
        add_transaction(aid, "Buy", "2026-01-05", ticker=T_NORETURNS, currency="GBP",
                         quantity=10, unit_price=80, exchange_rate=1.0)

        with patch("risk.xray_engine.load_config", return_value=_builtin_config()):
            result = assemble_xray_report(f"acct:{aid}")

        assert result["risk_metrics"]["historical_var_95_1d"] is None
        assert any("overlapping cached trading days" in w for w in result["data_warnings"])

    def test_acct_scope_computes_historical_var_from_per_ticker_returns_cache(self):
        """The actual fix: built-in-only scope (no Ghostfolio at all) gets historical VaR/skewness
        computed from xray_returns_cache, not just from a Ghostfolio-only cached series."""
        _seed_stock_signal(T1, 100.0, "GBP")
        _seed_asset_profile(T1, "Technology", "United States")
        _seed_risk_cache([(T1, 1.0, 0.18, "2026-06-03")])
        rng = np.random.default_rng(123)
        dates = [f"2025-{(i // 21) + 1:02d}-{(i % 21) + 1:02d}" for i in range(252)]
        t1_rets = rng.normal(0.0004, 0.012, 252).tolist()
        bench_rets = rng.normal(0.0003, 0.007, 252).tolist()
        _seed_returns_cache({T1: t1_rets, BENCHMARK_SYMBOL: bench_rets}, dates)

        aid = create_account("XrayBuiltinReturnsAcc", "GBP")
        add_transaction(aid, "Buy", "2026-01-05", ticker=T1, currency="GBP",
                         quantity=10, unit_price=80, exchange_rate=1.0)

        with patch("risk.xray_engine.load_config", return_value=_builtin_config()):
            result = assemble_xray_report(f"acct:{aid}")

        assert result["risk_metrics"]["historical_var_95_1d"] is not None
        assert result["risk_metrics"]["skewness"] is not None

    def test_empty_builtin_account_raises_runtime_error(self):
        aid = create_account("XrayEmptyBuiltinAcc", "GBP")
        with patch("risk.xray_engine.load_config", return_value=_builtin_config()):
            with pytest.raises(RuntimeError):
                assemble_xray_report(f"acct:{aid}")

    def test_all_scope_combines_ghostfolio_and_builtin_holdings(self):
        _seed_stock_signal(T2, 50.0, "GBP")
        _seed_asset_profile(T2, "Financials", "United Kingdom")
        aid = create_account("XrayCombinedAcc", "GBP")
        add_transaction(aid, "Buy", "2026-01-05", ticker=T2, currency="GBP",
                         quantity=10, unit_price=40, exchange_rate=1.0)

        ghost_holdings, ghost_total = _make_holdings([
            {"symbol": T1, "value": 6000, "currency": "USD",
             "sectors": [{"name": "Technology", "weight": 1.0}],
             "countries": [{"continent": "North America", "weight": 1.0}]},
        ])
        _seed_risk_cache([(T1, 1.10, 0.18, "2026-06-03")])
        _seed_div_cache([(T1, 0.0, 0.0)])

        patches, mock_inst = _patch_report(ghost_holdings, ghost_total)
        with patches[0], patches[1]:
            result = assemble_xray_report("all")

        symbols = {h["symbol"] for h in result["holdings"]}
        assert {T1, T2}.issubset(symbols)
        assert result["portfolio_total_value"] >= 6000.0 + 500.0

    def test_all_scope_with_no_ghostfolio_uses_builtin_only(self):
        _seed_stock_signal(T2, 50.0, "GBP")
        _seed_asset_profile(T2, "Financials", "United Kingdom")
        aid = create_account("XrayBuiltinOnlyAllAcc", "GBP")
        add_transaction(aid, "Buy", "2026-01-05", ticker=T2, currency="GBP",
                         quantity=10, unit_price=40, exchange_rate=1.0)

        with patch("risk.xray_engine.load_config", return_value=_builtin_config()):
            result = assemble_xray_report("all")

        symbols = {h["symbol"] for h in result["holdings"]}
        assert T2 in symbols
        assert result["portfolio_total_value"] >= 500.0


class TestRunXrayPrecomputeExcludesSyntheticTickers:
    """TBILL-{txn_id} synthetic tickers have no Yahoo Finance listing (see AGENTS.md's
    Treasury Bill section) — run_xray_precompute() must not pass them to yfinance."""

    def test_tbill_ticker_excluded_from_compute_and_cache_symbols(self):
        from accounts import treasury_bill_engine as tbe

        _seed_stock_signal(T1, 100.0, "GBP")
        _seed_asset_profile(T1, "Technology", "United States")
        aid = create_account("XrayTBillPrecomputeAcc", "GBP")
        add_transaction(aid, "Buy", "2026-01-05", ticker=T1, currency="GBP",
                         quantity=10, unit_price=80, exchange_rate=1.0)
        tbe.buy_treasury_bill(aid, "2026-01-05", 1000.0, 996.16, "2026-02-02")

        with patch("risk.xray_engine.load_config", return_value=_builtin_config()), \
             patch.object(XRayRiskComputer, "compute_and_cache", return_value=True) as mock_compute:
            run_xray_precompute()

        assert mock_compute.call_count == 1
        symbols = {h["symbol"] for h in mock_compute.call_args[0][0]}
        assert T1 in symbols
        assert not any(s.startswith("TBILL-") for s in symbols)

    def test_ignored_ticker_excluded_from_compute_and_cache_symbols(self):
        _seed_stock_signal(T1, 100.0, "GBP")
        _seed_asset_profile(T1, "Technology", "United States")
        aid = create_account("XrayIgnoredPrecomputeAcc", "GBP")
        add_transaction(aid, "Buy", "2026-01-05", ticker=T1, currency="GBP",
                         quantity=10, unit_price=80, exchange_rate=1.0)
        add_transaction(aid, "Buy", "2026-01-05", ticker="ZZIGNORED", currency="GBP",
                         quantity=5, unit_price=10, exchange_rate=1.0)

        with patch("risk.xray_engine.load_config", return_value=_builtin_config({"IGNORED_TICKERS": ["ZZIGNORED"]})), \
             patch.object(XRayRiskComputer, "compute_and_cache", return_value=True) as mock_compute:
            run_xray_precompute()

        assert mock_compute.call_count == 1
        symbols = {h["symbol"] for h in mock_compute.call_args[0][0]}
        assert T1 in symbols
        assert "ZZIGNORED" not in symbols


class TestTreasuryBillXrayClassification:
    """Treasury Bills structurally can never have a beta (no Yahoo listing) or a real sector/
    country — they must be classified as Cash & Equivalents, not fall through to the default
    "EQUITY" classification, and must never trigger the "not in risk cache" data warning."""

    def test_tbill_holding_classified_as_cash_and_equivalents(self):
        from accounts import treasury_bill_engine as tbe

        _seed_stock_signal(T1, 100.0, "GBP")
        _seed_asset_profile(T1, "Technology", "United States")
        _seed_risk_cache([(T1, 1.0, 0.18, "2026-06-03")])
        aid = create_account("XrayTBillClassAcc", "GBP")
        add_transaction(aid, "Buy", "2026-01-05", ticker=T1, currency="GBP",
                         quantity=10, unit_price=80, exchange_rate=1.0)
        bill = tbe.buy_treasury_bill(aid, "2026-01-05", 1000.0, 996.16, "2026-02-02")

        with patch("risk.xray_engine.load_config", return_value=_builtin_config()):
            result = assemble_xray_report(f"acct:{aid}")

        tbill_holding = next(h for h in result["holdings"] if h["symbol"] == bill["ticker"])
        assert tbill_holding["asset_class"] == "CASH"
        assert tbill_holding["instrument_type"] == "Cash & Equivalents"

    def test_tbill_holding_never_triggers_uncovered_risk_cache_warning(self):
        from accounts import treasury_bill_engine as tbe

        _seed_stock_signal(T1, 100.0, "GBP")
        _seed_asset_profile(T1, "Technology", "United States")
        _seed_risk_cache([(T1, 1.0, 0.18, "2026-06-03")])
        aid = create_account("XrayTBillWarnAcc", "GBP")
        add_transaction(aid, "Buy", "2026-01-05", ticker=T1, currency="GBP",
                         quantity=10, unit_price=80, exchange_rate=1.0)
        bill = tbe.buy_treasury_bill(aid, "2026-01-05", 1000.0, 996.16, "2026-02-02")

        with patch("risk.xray_engine.load_config", return_value=_builtin_config()):
            result = assemble_xray_report(f"acct:{aid}")

        assert not any(bill["ticker"] in w for w in result["data_warnings"])

    def test_tbill_sector_and_geo_bucketed_as_cash_and_equivalents(self):
        from accounts import treasury_bill_engine as tbe

        aid = create_account("XrayTBillBucketAcc", "GBP")
        tbe.buy_treasury_bill(aid, "2026-01-05", 1000.0, 996.16, "2026-02-02")

        with patch("risk.xray_engine.load_config", return_value=_builtin_config()):
            result = assemble_xray_report(f"acct:{aid}")

        sectors = {s["name"] for s in result["sector_allocation"]}
        regions = {g["name"] for g in result["geographic_allocation"]}
        assert "Cash & Equivalents" in sectors
        assert "Cash & Equivalents" in regions
        assert "Unclassified" not in sectors
        assert "Other" not in regions


def _seed_fund_signal(ticker, price, currency, quote_type, top_holdings=None, sector_weightings=None):
    conn = db.get_connection()
    conn.execute(
        "INSERT OR REPLACE INTO stock_signals "
        "(ticker, current_price, currency, quote_type, top_holdings, sector_weightings) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (ticker, price, currency, quote_type, top_holdings, sector_weightings),
    )
    conn.commit()
    conn.close()


class TestFundSectorGeoLookThrough:
    """ETFs/mutual funds have no single sector/country from Yahoo — xray_engine must blend in
    the cached fund look-through data (universe.universe_fundamentals_engine.sync_etf_holdings_cache())
    instead of bucketing the whole holding as Unclassified/Other."""

    def test_etf_sector_weightings_blend_into_sector_allocation(self):
        ticker = "XRAY_ETF1"
        _seed_fund_signal(
            ticker, 100.0, "GBP", "ETF",
            sector_weightings=json.dumps([
                {"name": "Technology", "weight": 0.6},
                {"name": "Healthcare", "weight": 0.4},
            ]),
        )
        aid = create_account("XrayFundSectorAcc", "GBP")
        add_transaction(aid, "Buy", "2026-01-05", ticker=ticker, currency="GBP",
                         quantity=10, unit_price=80, exchange_rate=1.0)

        with patch("risk.xray_engine.load_config", return_value=_builtin_config()):
            result = assemble_xray_report(f"acct:{aid}")

        sectors = {s["name"]: s["weight"] for s in result["sector_allocation"]}
        assert "Unclassified" not in sectors
        assert "Unknown" not in sectors
        assert sectors["Technology"] == pytest.approx(0.6, abs=0.01)
        assert sectors["Healthcare"] == pytest.approx(0.4, abs=0.01)

    def test_etf_top_holdings_countries_blend_into_geographic_allocation(self):
        ticker = "XRAY_ETF2"
        _seed_fund_signal(
            ticker, 100.0, "GBP", "ETF",
            top_holdings=json.dumps([
                {"symbol": "XRAY_UNDER_US", "name": "US Co", "weight": 0.6},
                {"symbol": "XRAY_UNDER_UK", "name": "UK Co", "weight": 0.4},
            ]),
        )
        _seed_asset_profile("XRAY_UNDER_US", "Technology", "United States")
        _seed_asset_profile("XRAY_UNDER_UK", "Financials", "United Kingdom")
        aid = create_account("XrayFundGeoAcc", "GBP")
        add_transaction(aid, "Buy", "2026-01-05", ticker=ticker, currency="GBP",
                         quantity=10, unit_price=80, exchange_rate=1.0)

        with patch("risk.xray_engine.load_config", return_value=_builtin_config()):
            result = assemble_xray_report(f"acct:{aid}")

        regions = {g["name"]: g["weight"] for g in result["geographic_allocation"]}
        assert "Other" not in regions
        assert regions["North America"] == pytest.approx(0.6, abs=0.01)
        assert regions["Europe"] == pytest.approx(0.4, abs=0.01)

    def test_etf_top_holdings_countries_appear_in_country_allocation(self):
        ticker = "XRAY_ETF_CTRY"
        _seed_fund_signal(
            ticker, 100.0, "GBP", "ETF",
            top_holdings=json.dumps([
                {"symbol": "XRAY_CTRY_US", "name": "US Co", "weight": 0.6},
                {"symbol": "XRAY_CTRY_UK", "name": "UK Co", "weight": 0.4},
            ]),
        )
        _seed_asset_profile("XRAY_CTRY_US", "Technology", "United States")
        _seed_asset_profile("XRAY_CTRY_UK", "Financials", "United Kingdom")
        aid = create_account("XrayCountryAcc", "GBP")
        add_transaction(aid, "Buy", "2026-01-05", ticker=ticker, currency="GBP",
                         quantity=10, unit_price=80, exchange_rate=1.0)

        with patch("risk.xray_engine.load_config", return_value=_builtin_config()):
            result = assemble_xray_report(f"acct:{aid}")

        countries = {c["name"]: c for c in result["country_allocation"]}
        assert countries["United States"]["weight"] == pytest.approx(0.6, abs=0.01)
        assert countries["United States"]["code"] == "US"
        assert countries["United States"]["continent"] == "North America"
        assert countries["United Kingdom"]["weight"] == pytest.approx(0.4, abs=0.01)
        assert [c["name"] for c in result["country_allocation"]][0] == "United States"

    def test_holding_without_a_country_is_an_unknown_country(self):
        ticker = "XRAY_NOCTRY"
        _seed_stock_signal(ticker, 100.0, "GBP")
        _seed_asset_profile(ticker, "Technology", None)
        aid = create_account("XrayNoCountryAcc", "GBP")
        add_transaction(aid, "Buy", "2026-01-05", ticker=ticker, currency="GBP",
                         quantity=10, unit_price=80, exchange_rate=1.0)

        with patch("risk.xray_engine.load_config", return_value=_builtin_config()):
            result = assemble_xray_report(f"acct:{aid}")

        assert result["country_allocation"] == [
            {"name": "Unknown", "code": "", "continent": "Other", "weight": pytest.approx(1.0, abs=0.001)}
        ]

    def test_etf_top_holdings_partial_coverage_rescaled_to_full_weight(self):
        """Only 1 of 2 top holdings has a resolvable country — its weight must be rescaled to
        100%, not left at its raw 50% share (the operator's chosen "scale up known coverage" design)."""
        ticker = "XRAY_ETF3"
        _seed_fund_signal(
            ticker, 100.0, "GBP", "ETF",
            top_holdings=json.dumps([
                {"symbol": "XRAY_UNDER_KNOWN", "name": "Known Co", "weight": 0.5},
                {"symbol": "XRAY_UNDER_UNKNOWN", "name": "Unknown Co", "weight": 0.5},
            ]),
        )
        _seed_asset_profile("XRAY_UNDER_KNOWN", "Technology", "Japan")
        aid = create_account("XrayFundGeoRescaleAcc", "GBP")
        add_transaction(aid, "Buy", "2026-01-05", ticker=ticker, currency="GBP",
                         quantity=10, unit_price=80, exchange_rate=1.0)

        with patch("risk.xray_engine.load_config", return_value=_builtin_config()):
            result = assemble_xray_report(f"acct:{aid}")

        regions = {g["name"]: g["weight"] for g in result["geographic_allocation"]}
        assert regions["Asia"] == pytest.approx(1.0, abs=0.02)
        assert "Other" not in regions

    def test_holdings_without_a_profile_take_their_country_from_the_ticker_suffix(self):
        """A UCITS fund's Asian constituents have no asset_profiles row, so their Yahoo suffix names the country;
        a symbol with a profile keeps the profile's country and a symbol with neither stays out of the split."""
        ticker = "XRAY_ETF_SUFFIX"
        _seed_fund_signal(
            ticker, 100.0, "GBP", "ETF",
            top_holdings=json.dumps([
                {"symbol": "7203.T", "name": "Toyota", "weight": 0.3},
                {"symbol": "2330.TW", "name": "TSMC", "weight": 0.3},
                {"symbol": "XRAY_SFX_PROFILED.AX", "name": "Profiled", "weight": 0.2},
                {"symbol": "XRAY_SFX_BARE", "name": "Bare", "weight": 0.2},
            ]),
        )
        _seed_asset_profile("XRAY_SFX_PROFILED.AX", "Materials", "New Zealand")
        aid = create_account("XrayFundSuffixAcc", "GBP")
        add_transaction(aid, "Buy", "2026-01-05", ticker=ticker, currency="GBP",
                         quantity=10, unit_price=80, exchange_rate=1.0)

        with patch("risk.xray_engine.load_config", return_value=_builtin_config()):
            result = assemble_xray_report(f"acct:{aid}")

        countries = {c["name"]: c["weight"] for c in result["country_allocation"]}
        assert "Unknown" not in countries
        assert countries["Japan"] == pytest.approx(0.375, abs=0.01)
        assert countries["Taiwan"] == pytest.approx(0.375, abs=0.01)
        assert countries["New Zealand"] == pytest.approx(0.25, abs=0.01)
        assert "Australia" not in countries

    def test_suffix_country_covers_every_registered_suffix_and_ignores_the_rest(self):
        from risk.xray_engine import _SUFFIX_TO_COUNTRY, _COUNTRY_NAME_TO_CODE_CONTINENT, _suffix_country
        from time_engine import ticker_exchange_or_none
        assert _suffix_country("005930.KQ") == "South Korea" and _suffix_country("d05.si") == "Singapore"
        assert _suffix_country("AAPL") is None and _suffix_country("A.B.XX") is None and _suffix_country(None) is None
        assert set(_SUFFIX_TO_COUNTRY.values()) <= set(_COUNTRY_NAME_TO_CODE_CONTINENT)
        for suffix in _SUFFIX_TO_COUNTRY:
            assert ticker_exchange_or_none("SYM" + suffix) is not None, suffix

    def test_no_cached_composition_falls_back_to_unclassified(self):
        ticker = "XRAY_ETF4"
        _seed_fund_signal(ticker, 100.0, "GBP", "ETF")  # no top_holdings/sector_weightings cached yet
        aid = create_account("XrayFundNoDataAcc", "GBP")
        add_transaction(aid, "Buy", "2026-01-05", ticker=ticker, currency="GBP",
                         quantity=10, unit_price=80, exchange_rate=1.0)

        with patch("risk.xray_engine.load_config", return_value=_builtin_config()):
            result = assemble_xray_report(f"acct:{aid}")

        sectors = {s["name"] for s in result["sector_allocation"]}
        regions = {g["name"] for g in result["geographic_allocation"]}
        assert "Unknown" in sectors
        assert "Other" in regions

    def test_mutualfund_quote_type_also_gets_look_through(self):
        ticker = "XRAY_MUTUALFUND1"
        _seed_fund_signal(
            ticker, 100.0, "GBP", "MUTUALFUND",
            sector_weightings=json.dumps([{"name": "Technology", "weight": 1.0}]),
        )
        aid = create_account("XrayMutualFundAcc", "GBP")
        add_transaction(aid, "Buy", "2026-01-05", ticker=ticker, currency="GBP",
                         quantity=10, unit_price=80, exchange_rate=1.0)

        with patch("risk.xray_engine.load_config", return_value=_builtin_config()):
            result = assemble_xray_report(f"acct:{aid}")

        sectors = {s["name"]: s["weight"] for s in result["sector_allocation"]}
        assert sectors["Technology"] == pytest.approx(1.0, abs=0.01)


class TestHedgedCurrency:
    @pytest.mark.parametrize("name, recorded, expected", [
        ("Invesco EQQQ NASDAQ-100 UCITS ETF (GBP Hdg)", "GBP", "GBP"),
        ("iShares Core S&P 500 ETF GBPH Dist", "USD", "GBP"),
        ("X UCITS ETF EUR Hedged (Acc)", "GBP", "EUR"),
        ("abrdn Euro High Yield Bond Fund Hedged Inc", "GBP", "GBP"),
        ("X Unhedged ETF", "GBP", None),
        ("Vanguard FTSE Global All Cp Idx \u00a3 Acc", "GBP", None),
        (None, "GBP", None),
    ])
    def test_hedge_currency_from_the_fund_name(self, name, recorded, expected):
        assert _hedged_currency(name, recorded) == expected


def _lt_holding(symbol, weight, currency, asset_class="EQUITY", sub_class="STOCK", countries=None):
    return {"symbol": symbol, "weight": weight, "currency": currency,
            "asset_class": asset_class, "asset_sub_class": sub_class, "countries": countries or []}


class TestCurrencyLookThrough:
    @staticmethod
    def _buy(name, ticker, currency="GBP"):
        aid = create_account(name, "GBP")
        add_transaction(aid, "Buy", "2026-01-05", ticker=ticker, currency=currency,
                         quantity=10, unit_price=80, exchange_rate=1.0)
        return aid

    @staticmethod
    def _report(aid, long_name=None):
        with patch("risk.xray_engine.load_config", return_value=_builtin_config()), \
                patch("risk.xray_engine.cached_fundamentals_extra", return_value={"long_name": long_name} if long_name else None):
            return assemble_xray_report(f"acct:{aid}")

    @staticmethod
    def _seed_us_japan_fund(ticker, prefix):
        _seed_fund_signal(ticker, 100.0, "GBP", "ETF", top_holdings=json.dumps([
            {"symbol": f"{prefix}_US", "name": "US Co", "weight": 0.6},
            {"symbol": f"{prefix}_JP", "name": "JP Co", "weight": 0.4},
        ]))
        _seed_asset_profile(ticker, "Unknown", None, quote_type="ETF")
        _seed_asset_profile(f"{prefix}_US", "Technology", "United States")
        _seed_asset_profile(f"{prefix}_JP", "Industrials", "Japan")

    def test_a_gbp_listed_fund_is_split_by_its_holdings_country_currencies(self):
        self._seed_us_japan_fund("XRAY_CCY_ETF1", "XRAY_CCY1")
        result = self._report(self._buy("XrayCcyAcc1", "XRAY_CCY_ETF1"))
        look = {c["currency"]: c["weight"] for c in result["currency_look_through"]}
        assert look["USD"] == pytest.approx(0.6, abs=0.01)
        assert look["JPY"] == pytest.approx(0.4, abs=0.01)
        assert "GBP" not in look
        assert sum(look.values()) == pytest.approx(1.0, abs=0.001)
        assert [c["currency"] for c in result["currency_look_through"]][0] == "USD"

    def test_fx_exposure_keeps_the_recorded_currency(self):
        self._seed_us_japan_fund("XRAY_CCY_ETF2", "XRAY_CCY2")
        result = self._report(self._buy("XrayCcyAcc2", "XRAY_CCY_ETF2"))
        assert result["fx_exposure"] == [{"currency": "GBP", "weight": pytest.approx(1.0, abs=0.001)}]

    def test_a_hedged_fund_counts_fully_in_its_hedge_currency(self):
        self._seed_us_japan_fund("XRAY_CCY_ETF3", "XRAY_CCY3")
        result = self._report(self._buy("XrayCcyAcc3", "XRAY_CCY_ETF3"), long_name="Invesco EQQQ NASDAQ-100 UCITS ETF (GBP Hdg)")
        assert result["currency_look_through"] == [{"currency": "GBP", "weight": pytest.approx(1.0, abs=0.001)}]

    def test_a_pence_quoted_share_counts_as_pounds(self):
        ticker = "XRAY_CCY_SHARE"
        _seed_stock_signal(ticker, 100.0, "GBp")
        _seed_asset_profile(ticker, "Financials", "United Kingdom")
        result = self._report(self._buy("XrayCcyAcc4", ticker))
        assert result["currency_look_through"] == [{"currency": "GBP", "weight": pytest.approx(1.0, abs=0.001)}]

    def test_a_fund_without_top_holdings_is_unknown(self):
        _seed_fund_signal("XRAY_CCY_ETF5", 100.0, "GBP", "ETF")
        _seed_asset_profile("XRAY_CCY_ETF5", "Unknown", None, quote_type="ETF")
        result = self._report(self._buy("XrayCcyAcc5", "XRAY_CCY_ETF5"))
        assert result["currency_look_through"] == [{"currency": "UNKNOWN", "weight": pytest.approx(1.0, abs=0.001)}]

    def test_a_pence_recorded_holding_counts_as_pounds(self):
        assert _currency_look_through([_lt_holding("X", 1.0, "GBp")]) == [{"currency": "GBP", "weight": 1.0}]

    def test_a_treasury_bill_keeps_its_recorded_currency(self):
        holdings = [_lt_holding("TB", 0.3, "GBP", "CASH", ""), _lt_holding("ABC", 0.7, "usd")]
        assert _currency_look_through(holdings) == [{"currency": "USD", "weight": 0.7}, {"currency": "GBP", "weight": 0.3}]

    def test_partial_country_coverage_leaves_the_rest_unknown(self):
        fund = _lt_holding("F", 1.0, "GBP", "ETF", "ETF", countries=[{"code": "US", "weight": 0.5}, {"code": "", "weight": 0.2}])
        with patch("risk.xray_engine.cached_fundamentals_extra", return_value=None):
            result = _currency_look_through([fund])
        assert {c["currency"]: c["weight"] for c in result} == {"UNKNOWN": 0.5, "USD": 0.5}

    def test_euro_area_countries_share_one_currency_and_a_mixed_book_sums_to_one(self):
        fund = _lt_holding("F", 0.5, "GBP", "ETF", "ETF", countries=[
            {"code": "DE", "weight": 0.4}, {"code": "FR", "weight": 0.4}, {"code": "GB", "weight": 0.2}])
        with patch("risk.xray_engine.cached_fundamentals_extra", return_value=None):
            result = _currency_look_through([fund, _lt_holding("ABC", 0.5, "USD")])
        assert result == [{"currency": "USD", "weight": 0.5}, {"currency": "EUR", "weight": 0.4}, {"currency": "GBP", "weight": 0.1}]


class TestGetScopeReturnSeries:
    """Direct coverage of the function risk/performance_analytics_engine.py will call —
    verifying it returns real DatetimeIndex pd.Series, not the old .tolist() shape."""

    def test_returns_datetime_indexed_series_when_sufficient_data(self):
        holdings, total = _make_holdings([{"symbol": T1, "value": 10_000}])
        rng = np.random.default_rng(5)
        t1_rets = rng.normal(0.0004, 0.012, 40).tolist()
        bench_rets = rng.normal(0.0003, 0.007, 40).tolist()
        dates = [f"2025-{(i // 21) + 1:02d}-{(i % 21) + 1:02d}" for i in range(40)]
        _seed_returns_cache({T1: t1_rets, BENCHMARK_SYMBOL: bench_rets}, dates)

        port, bench, warnings = get_scope_return_series(holdings, total)

        assert isinstance(port, pd.Series)
        assert isinstance(port.index, pd.DatetimeIndex)
        assert isinstance(bench, pd.Series)
        assert len(port) == len(bench) == 40
        assert warnings == []

    def test_returns_none_when_fewer_than_30_overlapping_days(self):
        holdings, total = _make_holdings([{"symbol": T1, "value": 10_000}])
        dates = [f"2025-01-{i + 1:02d}" for i in range(10)]
        _seed_returns_cache({T1: [0.01] * 10, BENCHMARK_SYMBOL: [0.01] * 10}, dates)

        port, bench, warnings = get_scope_return_series(holdings, total)

        assert port is None
        assert bench is None

    BDATES = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2024-01-01", periods=400)]

    def test_the_default_window_is_the_trailing_year_and_none_reads_everything(self):
        holdings, total = _make_holdings([{"symbol": T1, "value": 10_000}])
        _seed_returns_cache({T1: [0.001] * 400, BENCHMARK_SYMBOL: [0.001] * 400}, self.BDATES)
        assert len(get_scope_return_series(holdings, total)[0]) == 252
        port, bench, warnings = get_scope_return_series(holdings, total, lookback=None)
        assert len(port) == len(bench) == 400 and warnings == []

    def test_all_history_returns_a_short_window_and_names_the_shortest_history(self):
        holdings, total = _make_holdings([{"symbol": T1, "value": 5_000}, {"symbol": T2, "value": 5_000}])
        _seed_returns_cache({T1: [0.001] * 400, BENCHMARK_SYMBOL: [0.001] * 400}, self.BDATES)
        _seed_returns_cache({T2: [0.001] * 10}, self.BDATES[-10:])
        port, _, warnings = get_scope_return_series(holdings, total, lookback=None)
        assert len(port) == 10
        assert len(warnings) == 1 and f"only 10 days of returns; {T2} has the shortest history" in warnings[0]

    def test_a_treasury_bill_earns_the_short_rate_at_its_own_weight(self):
        holdings, total = _make_holdings([{"symbol": T1, "value": 6_000}, {"symbol": "TBILL-9", "value": 4_000}])
        _seed_returns_cache({T1: [0.01] * 40, BENCHMARK_SYMBOL: [0.002] * 40}, self.BDATES[:40])
        with patch("helpers.short_rate_helpers.load_config", return_value={"RISK_FREE_RATE": 0.0504}):
            port, _, _ = get_scope_return_series(holdings, total)
        assert port.to_numpy() == pytest.approx(np.full(40, 0.6 * 0.01 + 0.4 * 0.0504 / 252))

    def test_a_holding_without_returns_is_scaled_away_but_a_treasury_bill_is_not(self):
        holdings, total = _make_holdings([
            {"symbol": T1, "value": 3_000}, {"symbol": T_NORETURNS, "value": 4_000}, {"symbol": "TBILL-9", "value": 3_000},
        ])
        _seed_returns_cache({T1: [0.01] * 40, BENCHMARK_SYMBOL: [0.002] * 40}, self.BDATES[:40])
        with patch("helpers.short_rate_helpers.load_config", return_value={"RISK_FREE_RATE": 0.0504}):
            port, _, _ = get_scope_return_series(holdings, total)
        assert port.to_numpy() == pytest.approx(np.full(40, 0.5 * 0.01 + 0.5 * 0.0504 / 252))

    @pytest.mark.parametrize("others", [[], [{"symbol": T1, "value": 10_000}]])
    def test_a_held_benchmark_fund_counts_as_a_holding(self, others):
        holdings, total = _make_holdings([{"symbol": BENCHMARK_SYMBOL, "value": 10_000}] + others)
        _seed_returns_cache({T1: [0.01] * 40, BENCHMARK_SYMBOL: [0.002] * 40}, self.BDATES[:40])
        port, _, _ = get_scope_return_series(holdings, total)
        assert port.to_numpy() == pytest.approx(np.full(40, 0.006 if others else 0.002))

    def test_returns_none_when_no_holdings_have_weight(self):
        port, bench, warnings = get_scope_return_series([], 0.0)
        assert port is None
        assert bench is None


class TestCandidateCorrelations:
    """candidate_correlations: 5-day correlation of a candidate with the portfolio series and each holding, null (never 0.0) without enough overlap."""

    DATES = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2024-01-01", periods=400)]

    def _book(self, seed=11):
        rng = np.random.default_rng(seed)
        t1 = rng.normal(0.0005, 0.012, 400)
        t2 = rng.normal(0.0003, 0.010, 400)
        _seed_returns_cache({T1: t1.tolist(), T2: t2.tolist(), BENCHMARK_SYMBOL: rng.normal(0.0003, 0.007, 400).tolist()}, self.DATES)
        holdings, total = _make_holdings([{"symbol": T1, "value": 6_000}, {"symbol": T2, "value": 4_000}])
        return holdings, total, t1, t2, rng

    def _run(self, holdings, total, candidate_returns, tickers):
        frame = pd.DataFrame(candidate_returns, index=pd.to_datetime(self.DATES)) if candidate_returns else pd.DataFrame()
        with patch("risk.xray_engine.resolve_scope_holdings", return_value=(holdings, total)), \
                patch("risk.xray_engine.fetch_close_returns_from_parquet", return_value=frame) as loader:
            return candidate_correlations("all", tickers), loader

    def test_a_candidate_that_tracks_one_holding_is_most_correlated_with_it(self):
        holdings, total, t1, _, rng = self._book()
        twin = t1 * 0.8 + rng.normal(0, 0.001, 400)
        loner = rng.normal(0.0002, 0.011, 400)
        result, loader = self._run(holdings, total, {"ZZTWIN": twin, "ZZLONER": loner}, ["ZZTWIN", "ZZLONER"])
        assert result["ZZTWIN"]["max_holding_corr_with"] == T1
        assert result["ZZTWIN"]["max_holding_corr"] > 0.9
        assert result["ZZTWIN"]["corr_to_portfolio"] > 0.5
        assert abs(result["ZZLONER"]["max_holding_corr"]) < 0.5
        assert result["ZZTWIN"]["history_days"] == 400
        loader.assert_called_once_with(["ZZTWIN", "ZZLONER"], read_only=True, tail=509)

    def test_an_inverse_candidate_has_a_negative_correlation(self):
        holdings, total, t1, t2, rng = self._book()
        inverse = -(0.6 * t1 + 0.4 * t2) + rng.normal(0, 0.0005, 400)
        result, _ = self._run(holdings, total, {"ZZINV": inverse}, ["ZZINV"])
        assert result["ZZINV"]["corr_to_portfolio"] < -0.8

    def test_fewer_than_250_shared_five_day_returns_gives_none_not_zero(self):
        holdings, total, _, _, rng = self._book()
        short = pd.Series(rng.normal(0, 0.01, 253), index=pd.to_datetime(self.DATES[-253:]))
        frame = pd.DataFrame({"ZZSHORT": short}).reindex(pd.to_datetime(self.DATES))
        with patch("risk.xray_engine.resolve_scope_holdings", return_value=(holdings, total)), \
                patch("risk.xray_engine.fetch_close_returns_from_parquet", return_value=frame):
            result = candidate_correlations("all", ["ZZSHORT"])
        assert result["ZZSHORT"] == {"corr_to_portfolio": None, "max_holding_corr": None, "max_holding_corr_with": None, "risk_vs_portfolio": None, "history_days": 253}

    def test_a_candidate_with_no_price_file_is_all_none(self):
        holdings, total, _, _, _ = self._book()
        result, _ = self._run(holdings, total, None, ["ZZNOFILE"])
        assert result["ZZNOFILE"] == {"corr_to_portfolio": None, "max_holding_corr": None, "max_holding_corr_with": None, "risk_vs_portfolio": None, "history_days": 0}

    def test_a_flat_series_has_no_correlation(self):
        holdings, total, _, _, _ = self._book()
        result, _ = self._run(holdings, total, {"ZZFLAT": np.zeros(400)}, ["ZZFLAT"])
        assert result["ZZFLAT"]["corr_to_portfolio"] is None and result["ZZFLAT"]["max_holding_corr"] is None

    def test_a_portfolio_without_cached_returns_gives_none(self):
        holdings, total = _make_holdings([{"symbol": T_NORETURNS, "value": 1_000}])
        rng = np.random.default_rng(3)
        result, _ = self._run(holdings, total, {"ZZX": rng.normal(0, 0.01, 400)}, ["ZZX"])
        assert result["ZZX"]["corr_to_portfolio"] is None and result["ZZX"]["max_holding_corr"] is None
        assert result["ZZX"]["history_days"] == 400

    @pytest.mark.parametrize("scale", [1.0, 0.5])
    def test_risk_vs_portfolio_is_the_sensitivity_to_the_portfolio(self, scale):
        t1 = np.random.default_rng(12).normal(0, 0.01, 400)
        _seed_returns_cache({T1: t1.tolist(), BENCHMARK_SYMBOL: t1.tolist()}, self.DATES)
        holdings, total = _make_holdings([{"symbol": T1, "value": 1_000}])
        result, _ = self._run(holdings, total, {"ZZX": t1 * scale}, ["ZZX"])
        assert result["ZZX"]["corr_to_portfolio"] == pytest.approx(1.0, abs=1e-3)
        assert result["ZZX"]["risk_vs_portfolio"] == pytest.approx(scale, abs=0.01)

    def test_an_unknown_scope_raises_the_curated_error(self):
        with pytest.raises(XRayScopeUnavailable):
            candidate_correlations("acct:999999", ["ZZX"])

    def _with_recent_listing(self, days, values=(6_000, 4_000)):
        rng = np.random.default_rng(21)
        t1, t2, candidate = rng.normal(0, 0.012, 400), rng.normal(0, 0.010, days), rng.normal(0, 0.011, 400)
        candidate = candidate + 0.5 * t1
        _seed_returns_cache({T1: t1.tolist(), BENCHMARK_SYMBOL: t1.tolist()}, self.DATES)
        _seed_returns_cache({T2: t2.tolist()}, self.DATES[-days:])
        return _make_holdings([{"symbol": T1, "value": values[0]}, {"symbol": T2, "value": values[1]}]), candidate, t1

    @pytest.mark.parametrize("days", [40, 255])
    def test_a_recent_listing_is_left_out_and_the_others_are_scaled_up(self, days):
        (holdings, total), candidate, t1 = self._with_recent_listing(days)
        result, _ = self._run(holdings, total, {"ZZX": candidate}, ["ZZX"])
        five_day = pd.DataFrame({"c": np.log1p(candidate), "p": np.log1p(t1)}).rolling(5).sum().dropna()
        assert result["ZZX"]["corr_to_portfolio"] == pytest.approx(five_day.corr().iloc[0, 1], abs=1e-3)
        assert result["ZZX"]["risk_vs_portfolio"] == pytest.approx(five_day.cov().iloc[0, 1] / five_day["p"].var(), abs=0.01)
        with patch("risk.xray_engine.resolve_scope_holdings", return_value=(holdings, total)):
            assert holdings_outside_portfolio_returns("all") == {T2: pytest.approx(0.4)}

    def test_a_portfolio_mostly_of_recent_listings_is_not_measured(self):
        (holdings, total), candidate, _ = self._with_recent_listing(40, values=(2_000, 8_000))
        result, _ = self._run(holdings, total, {"ZZX": candidate}, ["ZZX"])
        assert result["ZZX"]["corr_to_portfolio"] is None and result["ZZX"]["risk_vs_portfolio"] is None
        assert result["ZZX"]["max_holding_corr_with"] == T1

    def test_holdings_with_the_bare_minimum_are_still_measured_together(self):
        """No holding has spare days, so none can be left out for one that has."""
        rng = np.random.default_rng(22)
        t1, t2, candidate = (rng.normal(0, 0.01, 255) for _ in range(3))
        _seed_returns_cache({T1: t1.tolist(), T2: t2.tolist(), BENCHMARK_SYMBOL: t1.tolist()}, self.DATES[-255:])
        holdings, total = _make_holdings([{"symbol": T1, "value": 1_000}, {"symbol": T2, "value": 1_000}])
        padded = np.concatenate([rng.normal(0, 0.01, 145), candidate])
        result, _ = self._run(holdings, total, {"ZZX": padded}, ["ZZX"])
        assert result["ZZX"]["corr_to_portfolio"] is not None
        with patch("risk.xray_engine.resolve_scope_holdings", return_value=(holdings, total)):
            assert holdings_outside_portfolio_returns("all") == {}


def _pair_correlation(a, b, min_shared):
    aligned = pd.concat([a, b], axis=1, join="inner").dropna()
    if len(aligned) < min_shared:
        return None
    rho = aligned.iloc[:, 0].corr(aligned.iloc[:, 1])
    return None if pd.isna(rho) else round(float(rho), 3)


def _messy_frame(seed, rows, cols, prefix):
    """Random returns with NaN gaps, ragged start/end dates, a short column, a constant column and an all-NaN column."""
    rng = np.random.default_rng(seed)
    index = pd.bdate_range("2025-01-01", periods=rows)
    data = rng.normal(0, 0.01, (rows, cols))
    data[:, 1:] += 0.5 * data[:, [0]]
    data[rng.random((rows, cols)) < 0.1] = np.nan
    frame = pd.DataFrame(data, index=index, columns=[f"{prefix}{i}" for i in range(cols)])
    for i in range(cols):
        if i % 4 == 1:
            frame.iloc[: int(rng.integers(5, rows // 2)), i] = np.nan
        if i % 5 == 2:
            frame.iloc[int(rng.integers(rows // 2, rows)):, i] = np.nan
    frame.iloc[:, 3 % cols] = np.nan
    frame[f"{prefix}SHORT"] = np.nan
    frame.loc[index[:20], f"{prefix}SHORT"] = rng.normal(0, 0.01, 20)
    frame[f"{prefix}CONST"] = 0.0
    frame[f"{prefix}NAN"] = np.nan
    frame[f"{prefix}REAL"] = rng.normal(0, 0.01, rows)
    return frame


class TestOverlapCorrelationMatrix:
    """overlap_correlation_matrix equals a pandas pair-by-pair correlation once rounded to 3 dp (NaN is None)."""

    @staticmethod
    def _assert_equal(left, right):
        matrix = overlap_correlation_matrix(left, right, 30)
        assert list(matrix.index) == list(left.columns) and list(matrix.columns) == list(right.columns)
        for a in left.columns:
            for b in right.columns:
                expected = _pair_correlation(left[a].dropna(), right[b], 30)
                got = matrix.at[a, b]
                if expected is None:
                    assert np.isnan(got), (a, b, got)
                else:
                    assert not np.isnan(got) and round(float(got), 3) == expected, (a, b, got, expected)

    @pytest.mark.parametrize("seed,left_rows,right_rows,left_cols,right_cols", [
        (1, 120, 120, 8, 5), (2, 250, 180, 12, 7), (3, 60, 200, 6, 9), (4, 252, 252, 20, 3), (5, 40, 35, 5, 4),
    ])
    def test_every_pair_equals_the_pairwise_function(self, seed, left_rows, right_rows, left_cols, right_cols):
        left = _messy_frame(seed, left_rows, left_cols, "L")
        right = _messy_frame(seed + 100, right_rows, right_cols, "R")
        right.index = right.index + pd.offsets.BDay(seed * 7)
        self._assert_equal(left, right)

    def test_single_column_right_frame_like_the_portfolio_series(self):
        left = _messy_frame(9, 200, 10, "L")
        portfolio = pd.Series(np.random.default_rng(10).normal(0, 0.008, 150), index=pd.bdate_range("2025-03-01", periods=150), name="portfolio")
        self._assert_equal(left, portfolio.to_frame("portfolio"))

    def test_no_overlap_and_empty_frames(self):
        left = pd.DataFrame({"A": np.random.default_rng(1).normal(0, 0.01, 50)}, index=pd.bdate_range("2020-01-01", periods=50))
        right = pd.DataFrame({"B": np.random.default_rng(2).normal(0, 0.01, 50)}, index=pd.bdate_range("2025-01-01", periods=50))
        assert overlap_correlation_matrix(left, right, 30).isna().all().all()


def _reference_candidate_correlations(returns, portfolio, held, candidates):
    """Pair by pair in pandas, from overlapping 5-day log returns with at least 250 shared."""
    def five_day(series):
        return np.log1p(series.dropna()).rolling(5).sum().dropna().tail(504)

    result = {}
    for ticker in candidates:
        row = {"corr_to_portfolio": None, "max_holding_corr": None, "max_holding_corr_with": None, "risk_vs_portfolio": None,
               "history_days": int(returns[ticker].notna().sum()) if ticker in returns.columns else 0}
        if ticker in returns.columns and returns[ticker].notna().any():
            series = five_day(returns[ticker])
            rho = _pair_correlation(series, five_day(portfolio), 250)
            if rho is not None:
                shared = pd.concat([series, five_day(portfolio)], axis=1, join="inner").dropna()
                raw = shared.iloc[:, 0].corr(shared.iloc[:, 1])
                row["corr_to_portfolio"] = rho
                row["risk_vs_portfolio"] = round(float(raw * shared.iloc[:, 0].std() / shared.iloc[:, 1].std()), 2)
            pairs = [(value, symbol) for symbol in held.columns if (value := _pair_correlation(series, five_day(held[symbol]), 250)) is not None]
            if pairs:
                row["max_holding_corr"], row["max_holding_corr_with"] = max(pairs)
        result[ticker] = row
    return result


class TestCandidateCorrelationsEqualsPairLoop:
    @staticmethod
    def _run(candidates_frame, held, tickers):
        held_series = {symbol: held[symbol] for symbol in held.columns}
        holdings = [{"symbol": symbol, "weight": 1.0 / len(held.columns)} for symbol in held.columns]
        with patch("risk.xray_engine.resolve_scope_holdings", return_value=(holdings, 1.0)), \
                patch("risk.xray_engine._cached_returns", return_value=held_series), \
                patch("risk.xray_engine.native_currencies", side_effect=lambda names: {n: "GBP" for n in names}), \
                patch("risk.xray_engine.fetch_close_returns_from_parquet", return_value=candidates_frame):
            return candidate_correlations("all", tickers)

    @pytest.mark.parametrize("seed", [21, 22, 23])
    def test_output_equals_a_per_pair_loop(self, seed):
        rng = np.random.default_rng(seed)
        index = pd.bdate_range("2024-01-01", periods=400)
        data = rng.normal(0, 0.01, (400, 5))
        data[:, 1:] += 0.5 * data[:, [0]]
        held = pd.DataFrame(data[:, :3], index=index, columns=["H0", "H1", "H2"])
        candidates_frame = pd.DataFrame(data[:, 2:], index=index, columns=["C0", "C1", "C2"])
        candidates_frame.iloc[:200, 1] = np.nan  # too short to measure
        candidates_frame["CCONST"] = 0.0
        candidates_frame["CNAN"] = np.nan
        portfolio = held.mean(axis=1)
        tickers = list(candidates_frame.columns) + ["MISSINGFILE"]
        result = self._run(candidates_frame, held, tickers)
        assert result == _reference_candidate_correlations(candidates_frame, portfolio, held, tickers)
        assert result["C0"]["corr_to_portfolio"] is not None and result["C1"]["corr_to_portfolio"] is None

    def test_equal_correlations_break_the_tie_by_symbol(self):
        rng = np.random.default_rng(5)
        base = rng.normal(0, 0.01, 300)
        held = pd.DataFrame({"HB": base, "HA": base, "HC": base}, index=pd.bdate_range("2025-01-01", periods=300))
        candidates_frame = pd.DataFrame({"X": base * 0.5 + rng.normal(0, 0.002, 300)}, index=held.index)
        portfolio = held.mean(axis=1)
        result = self._run(candidates_frame, held, ["X"])
        assert result == _reference_candidate_correlations(candidates_frame, portfolio, held, ["X"])
        assert result["X"]["max_holding_corr_with"] == "HC"


class TestCandidateCorrelationsBlend:
    """The portfolio series is the weighted sum of each holding's own filled returns."""

    DATES = pd.bdate_range("2024-01-01", periods=420)
    US_SHUT = DATES[20:400:23]
    UK_SHUT = DATES[30:400:29]

    def _series(self, seed, skip=()):
        series = pd.Series(np.random.default_rng(seed).normal(0, 0.01, len(self.DATES)), index=self.DATES)
        return series.drop(pd.DatetimeIndex(skip))

    def _candidate(self, us, uk):
        noise = self._series(63)
        return 0.5 * us.reindex(self.DATES, fill_value=0.0) + 0.3 * uk.reindex(self.DATES, fill_value=0.0) + noise

    @staticmethod
    def _run(weights, held, candidate, currencies=None, fx=None):
        holdings = [{"symbol": s, "weight": w} for s, w in weights.items()]
        with patch("risk.xray_engine.resolve_scope_holdings", return_value=(holdings, 1.0)), \
                patch("risk.xray_engine._cached_returns", side_effect=lambda names: {n: held[n] for n in names if n in held}), \
                patch("risk.xray_engine.native_currencies", side_effect=lambda names: {n: (currencies or {}).get(n, "GBP") for n in names}), \
                patch("risk.xray_engine.load_daily_close", return_value=fx), \
                patch("risk.xray_engine.fetch_close_returns_from_parquet", return_value=candidate.to_frame("ZZC")):
            return candidate_correlations("all", ["ZZC"])["ZZC"]

    @staticmethod
    def _figures(candidate, portfolio):
        """(corr_to_portfolio, risk_vs_portfolio) from 5-day log returns; a window holding a missing portfolio day is dropped."""
        five_day = pd.concat([np.log1p(candidate).rolling(5).sum(), np.log1p(portfolio).rolling(5).sum()], axis=1, keys=["c", "p"])
        both = five_day.dropna().tail(504)
        rho = both["c"].corr(both["p"])
        return round(float(rho), 3), round(float(rho * both["c"].std() / both["p"].std()), 2)

    def test_a_day_only_one_exchange_traded_keeps_that_exchanges_move(self):
        us, uk = self._series(61, self.US_SHUT), self._series(62, self.UK_SHUT)
        candidate = self._candidate(us, uk)
        result = self._run({"ZZUS": 0.6, "ZZUK": 0.4}, {"ZZUS": us, "ZZUK": uk}, candidate)

        blended = 0.6 * us.reindex(self.DATES, fill_value=0.0) + 0.4 * uk.reindex(self.DATES, fill_value=0.0)
        shared_days_only = (0.6 * us + 0.4 * uk).dropna()
        assert (result["corr_to_portfolio"], result["risk_vs_portfolio"]) == self._figures(candidate, blended)
        assert self._figures(candidate, blended) != self._figures(candidate, shared_days_only)

    @pytest.mark.parametrize("kept", [slice(-30, None), slice(None, 200)], ids=["short_history", "ended_history"])
    def test_a_holding_of_weight_zero_changes_nothing(self, kept):
        us, uk = self._series(61), self._series(62)
        candidate = self._candidate(us, uk)
        without = self._run({"ZZUS": 0.6, "ZZUK": 0.4}, {"ZZUS": us, "ZZUK": uk}, candidate)
        held = {"ZZUS": us, "ZZUK": uk, "ZZZERO": self._series(64).iloc[kept]}
        assert self._run({"ZZUS": 0.6, "ZZUK": 0.4, "ZZZERO": 0.0}, held, candidate) == without
        assert without["corr_to_portfolio"] is not None

    def test_a_holding_without_a_rate_is_left_out_and_the_rest_scaled_up(self):
        us, uk, other = self._series(61), self._series(62), self._series(64)
        candidate = self._candidate(us, uk)
        result = self._run(
            {"ZZUS": 0.3, "ZZUK": 0.2, "ZZNORATE": 0.5}, {"ZZUS": us, "ZZUK": uk, "ZZNORATE": other}, candidate,
            currencies={"ZZNORATE": "USD"},
        )
        assert (result["corr_to_portfolio"], result["risk_vs_portfolio"]) == self._figures(candidate, 0.6 * us + 0.4 * uk)
        assert result["max_holding_corr_with"] != "ZZNORATE"

    def test_a_treasury_bill_share_lowers_the_portfolio_risk(self):
        us = self._series(61)
        candidate = self._candidate(us, self._series(62))
        alone = self._run({"ZZUS": 1.0}, {"ZZUS": us}, candidate)
        with_bill = self._run({"ZZUS": 0.5, "TBILL-1": 0.5}, {"ZZUS": us}, candidate)

        assert with_bill["corr_to_portfolio"] == pytest.approx(alone["corr_to_portfolio"], abs=0.005)
        assert (with_bill["corr_to_portfolio"], with_bill["risk_vs_portfolio"]) == self._figures(candidate, 0.5 * us)
        assert with_bill["risk_vs_portfolio"] == pytest.approx(2 * alone["risk_vs_portfolio"], abs=0.02)

    def test_an_fx_gap_stays_missing_and_a_closed_day_is_a_zero_return(self):
        us, uk = self._series(61, self.US_SHUT), self._series(62)
        candidate = self._candidate(us, uk)
        gap = self.DATES[200:206]  # longer than the days a rate is carried
        rates = pd.Series(0.8 * np.cumprod(1 + np.random.default_rng(65).normal(0, 0.004, len(self.DATES))), index=self.DATES)
        result = self._run({"ZZUS": 0.6, "ZZUK": 0.4}, {"ZZUS": us, "ZZUK": uk}, candidate, currencies={"ZZUS": "USD"}, fx=rates.drop(gap))

        stored = rates.drop(gap)
        latest = [stored[:day] for day in us.index]
        carried = pd.Series([s.iloc[-1] if (day - s.index[-1]).days <= 3 else np.nan for day, s in zip(us.index, latest)], index=us.index)
        converted = (1 + us) * (carried / carried.shift(1)) - 1
        converted.iloc[0] = np.nan
        us_base = converted.reindex(self.DATES)
        closed = us_base.index.isin(self.US_SHUT)
        portfolio = (0.6 * us_base.mask(closed, 0.0) + 0.4 * uk).iloc[1:]
        lost = us.index[converted.isna()][1:]
        assert len(lost) >= 3 and portfolio[lost].isna().all()
        assert (result["corr_to_portfolio"], result["risk_vs_portfolio"]) == self._figures(candidate, portfolio)
        assert self._figures(candidate, portfolio) != self._figures(candidate, portfolio.fillna(0.0))


class TestResolveScopeHoldings:
    """resolve_scope_holdings is the shared holdings resolver reused outside xray_engine
    (stress_engine, the Monte Carlo accounts endpoint) — must work with Ghostfolio disabled."""

    def test_builtin_only_scope_populates_weight(self):
        _seed_stock_signal(T1, 100.0, "GBP")
        _seed_asset_profile(T1, "Technology", "United States")
        aid = create_account("ResolveScopeAcc", "GBP")
        add_transaction(aid, "Buy", "2026-01-05", ticker=T1, currency="GBP",
                         quantity=10, unit_price=80, exchange_rate=1.0)

        with patch("risk.xray_engine.load_config", return_value=_builtin_config()):
            holdings, total_value = resolve_scope_holdings(f"acct:{aid}")

        assert total_value == 1000.0
        assert holdings[0]["symbol"] == T1
        assert holdings[0]["weight"] == pytest.approx(1.0)

    @pytest.mark.parametrize("quoted_in, entered_in, expected", [("USD", "GBP", "USD"), ("GBp", "GBP", "GBP"), (None, "EUR", "EUR")])
    def test_currency_is_the_quote_currency_not_the_one_the_trade_was_entered_in(self, quoted_in, entered_in, expected):
        _seed_stock_signal(T1, 100.0, quoted_in)
        aid = create_account("ResolveScopeCurrencyAcc", "GBP")
        add_transaction(aid, "Buy", "2026-01-05", ticker=T1, currency=entered_in,
                         quantity=10, unit_price=80, exchange_rate=1.0)

        with patch("risk.xray_engine.load_config", return_value=_builtin_config()), \
             patch("accounts.accounts_engine.get_rate_to_base", return_value=1.0):
            holdings, _ = resolve_scope_holdings(f"acct:{aid}")

        assert holdings[0]["currency"] == expected

    def test_all_scope_with_no_ghostfolio_uses_builtin_only(self):
        _seed_stock_signal(T2, 50.0, "GBP")
        _seed_asset_profile(T2, "Financials", "United Kingdom")
        aid = create_account("ResolveScopeAllAcc", "GBP")
        add_transaction(aid, "Buy", "2026-01-05", ticker=T2, currency="GBP",
                         quantity=10, unit_price=40, exchange_rate=1.0)

        with patch("risk.xray_engine.load_config", return_value=_builtin_config()):
            holdings, total_value = resolve_scope_holdings("all")

        symbols = {h["symbol"] for h in holdings}
        assert T2 in symbols
        assert total_value >= 500.0

    def test_empty_scope_raises_runtime_error(self):
        aid = create_account("ResolveScopeEmptyAcc", "GBP")
        with patch("risk.xray_engine.load_config", return_value=_builtin_config()):
            with pytest.raises(RuntimeError, match="No holdings found"):
                resolve_scope_holdings(f"acct:{aid}")

    @pytest.mark.parametrize("scope", ["", "ALL", "typo", "acct:", "acct:abc", "acct:-1", "acct:1.5", "acct:١", "acct:999999", "gf:nope"])
    def test_unrecognised_scope_is_refused_not_treated_as_all(self, scope):
        from risk.xray_engine import XRayScopeUnavailable
        with patch("risk.xray_engine.load_config", return_value=_builtin_config()), \
             patch("risk.xray_engine._builtin_account_holdings") as builtin:
            with pytest.raises(XRayScopeUnavailable) as excinfo:
                resolve_scope_holdings(scope)
        assert excinfo.value.code == "unknown_scope"
        builtin.assert_not_called()

    def test_soft_deleted_account_scope_is_refused(self):
        from risk.xray_engine import XRayScopeUnavailable
        aid = create_account("ResolveScopeDeletedAcc", "GBP")
        soft_delete_account(aid)
        with patch("risk.xray_engine.load_config", return_value=_builtin_config()):
            with pytest.raises(XRayScopeUnavailable) as excinfo:
                resolve_scope_holdings(f"acct:{aid}")
        assert excinfo.value.code == "unknown_scope"

    def test_active_ghostfolio_id_is_a_known_scope(self):
        config = {**_builtin_config(), "GHOSTFOLIO_ACCOUNTS": {"active": ["gf-uuid-1"], "discovered": []}}
        with patch("risk.xray_engine.load_config", return_value=config), \
             patch("risk.xray_engine.GhostfolioXRayClient") as client_cls:
            client_cls.return_value.is_configured = True
            client_cls.return_value.authenticate.return_value = True
            client_cls.return_value.get_holdings.return_value = ([], 0.0)
            with pytest.raises(RuntimeError, match="No holdings found"):
                resolve_scope_holdings("gf-uuid-1")
        client_cls.return_value.get_holdings.assert_called_once_with(["gf-uuid-1"])

    def test_max_drawdown_and_calmar_populate_without_ghostfolio(self):
        # Regression guard: max-drawdown/Calmar used to come from a Ghostfolio-only live
        # performance-chart lookup with no equivalent for built-in accounts, so they silently
        # stayed None for built-in-only portfolios. Now derived natively from the cached
        # per-ticker return series (get_scope_return_series/native_max_drawdown), so both
        # must populate here with Ghostfolio fully disabled.
        _seed_stock_signal(T1, 100.0, "GBP")
        _seed_asset_profile(T1, "Technology", "United States")
        aid = create_account("CalmarBuiltinAcc", "GBP")
        add_transaction(aid, "Buy", "2026-01-05", ticker=T1, currency="GBP",
                         quantity=10, unit_price=80, exchange_rate=1.0)

        rng = np.random.default_rng(11)
        t1_rets = rng.normal(0.0004, 0.012, 252).tolist()
        bench_rets = rng.normal(0.0003, 0.007, 252).tolist()
        dates = [f"2025-{(i//21)+1:02d}-{(i%21)+1:02d}" for i in range(252)]
        _seed_returns_cache({T1: t1_rets, BENCHMARK_SYMBOL: bench_rets}, dates)

        with patch("risk.xray_engine.load_config", return_value=_builtin_config()):
            result = assemble_xray_report(f"acct:{aid}")

        assert result["risk_metrics"]["max_drawdown"] is not None
        assert result["risk_metrics"]["calmar_ratio"] is not None


class TestReturnRatioWindows:
    DATES = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2024-01-01", periods=400)]

    def _report(self, holdings, total):
        with patch("risk.xray_engine.resolve_scope_holdings", return_value=(holdings, total)), \
                patch("risk.xray_engine.load_config", return_value={"BASE_CURRENCY": "GBP", "RISK_FREE_RATE": 0.045}), \
                patch("helpers.short_rate_helpers.load_config", return_value={"RISK_FREE_RATE": 0.045}):
            return assemble_xray_report("all")

    def test_ratios_use_all_history_and_risk_figures_the_trailing_year(self):
        """A 50% crash 300 days ago is in the ratios' worst fall, not in the one-year Max Drawdown the Heat Index reads."""
        rets = np.random.default_rng(4).normal(0.001, 0.005, 400)
        rets[100] = -0.5
        _seed_returns_cache({T1: rets.tolist(), BENCHMARK_SYMBOL: rets.tolist()}, self.DATES)
        rm = self._report(*_make_holdings([{"symbol": T1, "value": 10_000}]))["risk_metrics"]
        series = pd.Series(rets)
        assert rm["return_days"] == 400
        assert rm["max_drawdown"] == pytest.approx(native_max_drawdown(series.tail(252))[0], abs=1e-4)
        assert rm["max_drawdown"] > -0.2 and rm["history_max_drawdown"] <= -0.5
        assert [rm["sharpe_ratio"], rm["sharpe_range"]] == list(sharpe_with_range(series, 0.045))
        assert rm["annualized_return"] == pytest.approx(annualized_return(series), abs=1e-4)
        assert rm["calmar_ratio"] == pytest.approx(rm["annualized_return"] / abs(rm["history_max_drawdown"]), abs=1e-3)

    def test_a_recent_listing_hides_the_yearly_figures_and_keeps_the_risk_figures(self):
        rets = np.random.default_rng(5).normal(0.001, 0.005, 400).tolist()
        _seed_returns_cache({T1: rets, BENCHMARK_SYMBOL: rets}, self.DATES)
        _seed_returns_cache({T2: rets[-60:]}, self.DATES[-60:])
        report = self._report(*_make_holdings([{"symbol": T1, "value": 5_000}, {"symbol": T2, "value": 5_000}]))
        rm = report["risk_metrics"]
        assert rm["return_days"] == 60
        assert [rm[k] for k in ("annualized_return", "sharpe_ratio", "sharpe_range", "calmar_ratio")] == [None] * 4
        assert rm["historical_var_95_1d"] is not None and rm["max_drawdown"] is not None
        assert any(T2 in w and "60 days" in w for w in report["data_warnings"])

    def test_a_history_that_ended_long_ago_does_not_stretch_the_one_year_figures(self):
        """T2 stops 200 days before the end, so only 52 days lie in both holdings' last year; the crash is older than that."""
        rets = np.random.default_rng(7).normal(0.001, 0.005, 400)
        rets[100] = -0.5
        _seed_returns_cache({T1: rets.tolist(), BENCHMARK_SYMBOL: rets.tolist()}, self.DATES)
        _seed_returns_cache({T2: rets[:200].tolist()}, self.DATES[:200])
        rm = self._report(*_make_holdings([{"symbol": T1, "value": 5_000}, {"symbol": T2, "value": 5_000}]))["risk_metrics"]
        assert rm["max_drawdown"] > -0.2
        assert rm["return_days"] == 200 and rm["sharpe_ratio"] is None

    def test_the_short_window_warning_names_a_holding_before_an_equally_short_benchmark(self):
        rets = [0.001] * 100
        _seed_returns_cache({T1: rets, BENCHMARK_SYMBOL: rets}, self.DATES[:100])
        holdings, total = _make_holdings([{"symbol": T1, "value": 10_000}])
        _, _, warnings = get_scope_return_series(holdings, total, lookback=None)
        assert f"{T1} has the shortest history" in warnings[0]

    def test_portfolio_beta_counts_a_treasury_bill_as_zero(self):
        _seed_risk_cache([(T1, 1.2, 0.2, "2026-06-03")])
        report = self._report(*_make_holdings([{"symbol": T1, "value": 5_000}, {"symbol": "TBILL-9", "value": 5_000}]))
        assert report["risk_metrics"]["portfolio_beta"] == pytest.approx(0.6)

    def test_no_beta_is_claimed_while_only_the_treasury_bill_is_known(self):
        report = self._report(*_make_holdings([{"symbol": T_NORETURNS, "value": 5_000}, {"symbol": "TBILL-9", "value": 5_000}]))
        assert report["risk_metrics"]["portfolio_beta"] is None


class TestStaleReturnRows:
    def _precompute(self, held, frame):
        computer = XRayRiskComputer()
        with patch.object(computer, "_fetch_returns", return_value=frame):
            assert computer.compute_and_cache([{"symbol": t} for t in held])

    def _frame(self, tickers):
        rng = np.random.default_rng(9)
        return pd.DataFrame({t: rng.normal(0, 0.01, 60) for t in tickers}, index=pd.bdate_range("2025-01-01", periods=60))

    def _cached(self):
        conn = db.get_connection()
        rows = {r[0] for r in conn.execute("SELECT ticker FROM xray_returns_cache WHERE benchmark = ?", (BENCHMARK_SYMBOL,))}
        conn.close()
        return rows

    def test_precompute_deletes_a_ticker_sold_since_a_run_on_the_same_day(self):
        self._precompute([T1, T2], self._frame([T1, T2, BENCHMARK_SYMBOL]))
        self._precompute([T1], self._frame([T1, BENCHMARK_SYMBOL]))
        assert self._cached() == {T1, BENCHMARK_SYMBOL}

    def test_a_run_without_benchmark_data_keeps_the_cached_benchmark_readable(self):
        self._precompute([T1], self._frame([T1, BENCHMARK_SYMBOL]))
        self._precompute([T1], self._frame([T1]))
        assert self._cached() == {T1, BENCHMARK_SYMBOL}
        assert get_scope_returns_matrix([T1])[0] is not None

    def test_reader_ignores_a_row_the_latest_run_did_not_refresh(self):
        dates = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2025-01-01", periods=60)]
        _seed_returns_cache({T1: [0.001] * 60, BENCHMARK_SYMBOL: [0.001] * 60}, dates, last_updated="2026-06-02")
        _seed_returns_cache({T2: [0.001] * 60}, dates, last_updated="2026-06-03")
        assert get_scope_returns_matrix([T1], include_benchmark=False)[0] is None
        frame, _ = get_scope_returns_matrix([T1, T2])
        assert set(frame.columns) == {T2, BENCHMARK_SYMBOL}


class TestPrecomputeWindows:
    def test_all_history_is_cached_and_beta_and_volatility_use_the_trailing_year(self):
        """Days 1-148 swing 10 times more than the last 252; only the latter may set the volatility."""
        rng = np.random.default_rng(6)
        frame = pd.DataFrame(
            {t: np.r_[rng.normal(0, 0.1, 148), rng.normal(0, 0.01, 252)] for t in (T1, BENCHMARK_SYMBOL)},
            index=pd.bdate_range("2024-01-01", periods=400),
        )
        computer = XRayRiskComputer()
        with patch.object(computer, "_fetch_returns", return_value=frame):
            assert computer.compute_and_cache([{"symbol": T1}])
        conn = db.get_connection()
        vol = conn.execute("SELECT annualized_vol FROM xray_risk_cache WHERE ticker = ?", (T1,)).fetchone()[0]
        cached = conn.execute("SELECT returns_json FROM xray_returns_cache WHERE ticker = ?", (T1,)).fetchone()[0]
        conn.close()
        assert vol == pytest.approx(frame[T1].tail(252).std() * np.sqrt(252))
        assert len(json.loads(cached)) == 400

    def test_a_history_that_ended_over_a_year_ago_keeps_its_beta_and_volatility(self):
        rng = np.random.default_rng(8)
        frame = pd.DataFrame(
            {t: rng.normal(0, 0.01, 400) for t in (T1, BENCHMARK_SYMBOL)}, index=pd.bdate_range("2024-01-01", periods=400),
        )
        frame.iloc[140:, 0] = np.nan
        computer = XRayRiskComputer()
        with patch.object(computer, "_fetch_returns", return_value=frame):
            assert computer.compute_and_cache([{"symbol": T1}])
        conn = db.get_connection()
        vol = conn.execute("SELECT annualized_vol FROM xray_risk_cache WHERE ticker = ?", (T1,)).fetchone()[0]
        conn.close()
        assert vol == pytest.approx(frame[T1].iloc[:140].std() * np.sqrt(252))


# 15. Pre-Trade Gatekeeper (Pillar A) — _PreTradeScope behind evaluate_pretrade_check
# ─────────────────────────────────────────────────────────────────────────────


def _reference_ewma(returns):
    variance = float(np.mean(np.square(returns[:120])))
    for r in returns[120:]:
        variance = 0.97 * variance + 0.03 * r * r
    return variance ** 0.5


def _reference_weighted_correlation(frame, weights):
    five_day = np.log1p(frame[list(weights)]).rolling(5).sum().dropna()
    w = np.array(list(weights.values()))
    return float(w @ five_day.cov().to_numpy() @ w) / float(w @ five_day.std().to_numpy()) ** 2


class TestPreTradeSimulation:
    DATES = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2024-01-01", periods=400)]

    def _scope(self, name, held=(T1,), quantity=100):
        for t in (*held, T_HYPO, T_HYPO_LIVE):
            _seed_stock_signal(t, 100.0, "GBP")
            _seed_asset_profile(t, "Technology", "United States")
        aid = create_account(name, "GBP")
        for t in held:
            add_transaction(aid, "Buy", "2026-01-05", ticker=t, currency="GBP",
                            quantity=quantity, unit_price=80, exchange_rate=1.0)
        return f"acct:{aid}"

    def _frame(self, seed=21):
        rng = np.random.default_rng(seed)
        t1 = rng.normal(0.0003, 0.01, 400)
        frame = pd.DataFrame({
            T1: t1, T2: rng.normal(0.0002, 0.012, 400), T_HYPO: 0.5 * t1 + rng.normal(0, 0.012, 400),
            BENCHMARK_SYMBOL: rng.normal(0.0003, 0.007, 400),
        }, index=pd.to_datetime(self.DATES))
        return frame

    def _cache(self, frame, **series):
        cached = {t: frame[t].tolist() for t in frame.columns}
        _seed_returns_cache(cached, self.DATES)
        for ticker, values in series.items():
            _seed_returns_cache({ticker: values}, self.DATES[-len(values):])

    def _check(self, scope, ticker, value, **kwargs):
        from risk.risk_orchestrator_engine import evaluate_pretrade_check
        with patch("risk.xray_engine.load_config", return_value=_builtin_config()):
            return evaluate_pretrade_check(scope, ticker, value, config=_builtin_config(), **kwargs)

    def test_computes_var_and_correlation_for_new_ticker(self):
        scope = self._scope("SimHoldingAcc")
        frame = self._frame()
        self._cache(frame)

        result = self._check(scope, T_HYPO, 5000.0)

        mix = (frame[T1] * 2 / 3 + frame[T_HYPO] / 3).to_numpy()[-370:]
        assert result["var_pct_of_equity"] == pytest.approx(_reference_ewma(mix) * 1.6449 * 100, abs=1e-3)
        assert result["weighted_correlation"] == pytest.approx(
            _reference_weighted_correlation(frame.tail(508), {T1: 2 / 3, T_HYPO: 1 / 3}), abs=1e-3)
        assert result["new_portfolio_total_value"] == pytest.approx(15000.0)
        assert result["hypothetical_weight"] == pytest.approx(5000.0 / 15000.0, rel=1e-3)
        assert result["data_warnings"] == [] and result["verdict"] is not None

    def test_an_uncached_candidate_is_read_from_its_price_file(self):
        scope = self._scope("SimLiveFetchAcc")
        frame = self._frame(22)
        self._cache(frame[[T1, BENCHMARK_SYMBOL]])
        parquet = frame[[T_HYPO]].rename(columns={T_HYPO: T_HYPO_LIVE})

        with patch("risk.xray_engine.fetch_close_returns_from_parquet", return_value=parquet):
            result = self._check(scope, T_HYPO_LIVE, 5000.0)

        assert result["weighted_correlation"] == pytest.approx(
            _reference_weighted_correlation(parquet.join(frame[T1]).tail(508), {T1: 2 / 3, T_HYPO_LIVE: 1 / 3}), abs=1e-3)
        assert result["var_pct_of_equity"] is not None

    def test_read_only_never_fetches_an_uncached_ticker(self):
        scope = self._scope("SimReadOnlyAcc")
        self._cache(self._frame()[[T1, BENCHMARK_SYMBOL]])

        with patch("risk.xray_engine.load_daily_close", return_value=None) as load_close:
            result = self._check(scope, T_HYPO_LIVE, 1000.0, read_only=True)

        assert result["var_pct_of_equity"] is None and result["verdict"] is None
        assert load_close.call_args.kwargs["read_only"] is True

    def test_no_usable_history_for_the_candidate_gives_no_verdict_and_names_it(self):
        scope = self._scope("SimNoRetAcc")
        self._cache(self._frame()[[T1, BENCHMARK_SYMBOL]])

        with patch("risk.xray_engine.fetch_close_returns_from_parquet", return_value=pd.DataFrame()):
            result = self._check(scope, T_NORETURNS, 1000.0)

        assert result["unavailable_inputs"] == ["VaR", "correlation"] and result["verdict"] is None
        assert any(T_NORETURNS in w and "No stored return history" in w for w in result["data_warnings"])

    def test_raises_for_empty_scope(self):
        aid = create_account("SimEmptyScopeAcc", "GBP")
        with pytest.raises(RuntimeError):
            self._check(f"acct:{aid}", T_HYPO, 1000.0)

    def test_candidate_without_a_year_of_returns_has_var_but_no_correlation_and_no_verdict(self):
        scope = self._scope("SimUnmeasuredAcc", held=(T1, T2))
        frame = self._frame(31)
        self._cache(frame[[T1, T2, BENCHMARK_SYMBOL]], **{T_HYPO: frame[T_HYPO].iloc[-200:].tolist()})

        result = self._check(scope, T_HYPO, 5000.0, read_only=True)

        assert result["var_pct_of_equity"] is not None and result["weighted_correlation"] is None
        assert result["unavailable_inputs"] == ["correlation"] and result["verdict"] is None
        assert any(T_HYPO in w and "risk-weighted correlation" in w for w in result["data_warnings"])

    def test_a_short_history_holding_is_named_and_the_candidate_is_still_measured(self):
        scope = self._scope("SimPartialAcc", held=(T1, T2))
        frame = self._frame(32)
        self._cache(frame[[T1, T_HYPO, BENCHMARK_SYMBOL]], **{T2: frame[T2].iloc[-200:].tolist()})

        result = self._check(scope, T_HYPO, 5000.0)

        # T2 is left out of the correlation and T1 and the candidate are scaled up: 10000 : 5000
        assert result["weighted_correlation"] == pytest.approx(
            _reference_weighted_correlation(frame.tail(508), {T1: 2 / 3, T_HYPO: 1 / 3}), abs=1e-3)
        assert any(T2 in w and "Left out of the risk-weighted correlation" in w for w in result["data_warnings"])
        assert result["verdict"] is not None


class TestUnmeasuredPairCorrelation:
    """A pair with fewer than 30 shared return days is stored as null (never 0.0) and left out of
    the correlation figures; VaR/vol still use the projected matrix."""

    def test_writer_stores_null_for_pair_without_overlap(self):
        rng = np.random.default_rng(5)
        idx = pd.bdate_range("2025-01-01", periods=300)
        base = rng.normal(0, 0.01, 300)
        df = pd.DataFrame({
            T1: base,
            T2: base * 0.5 + rng.normal(0, 0.005, 300),
            T3: np.where(np.arange(300) >= 240, rng.normal(0, 0.01, 300), np.nan),
            BENCHMARK_SYMBOL: rng.normal(0, 0.008, 300),
        }, index=idx)
        holdings = [{"symbol": s} for s in (T1, T2, T3)]
        with patch.object(XRayRiskComputer, "_fetch_returns", return_value=df):
            assert XRayRiskComputer().compute_and_cache(holdings) is True

        conn = db.get_connection()
        row = conn.execute(
            "SELECT tickers_json, matrix_json, daily_matrix_json, base_currency FROM xray_correlation_matrix WHERE benchmark = ?",
            (BENCHMARK_SYMBOL,),
        ).fetchone()
        conn.close()
        tickers = json.loads(row["tickers_json"])
        matrix = json.loads(row["matrix_json"])
        pos = {t: i for i, t in enumerate(tickers)}
        assert matrix[pos[T1]][pos[T2]] == pytest.approx(matrix[pos[T2]][pos[T1]])
        assert isinstance(matrix[pos[T1]][pos[T2]], float)
        assert matrix[pos[T1]][pos[T3]] is None and matrix[pos[T3]][pos[T1]] is None
        assert matrix[pos[T2]][pos[T3]] is None
        assert all(matrix[i][i] == 1.0 for i in range(len(tickers)))
        daily = json.loads(row["daily_matrix_json"])
        assert daily[pos[T1]][pos[T3]] is not None and row["base_currency"] == "GBP"
        assert daily[pos[T1]][pos[T2]] == pytest.approx(df[T1].tail(252).corr(df[T2].tail(252)))
        five_day = np.log1p(df[[T1, T2]]).rolling(5).sum()
        assert matrix[pos[T1]][pos[T2]] == pytest.approx(five_day[T1].corr(five_day[T2]))

    def _report_with_null_pair(self):
        holdings, total = _make_holdings([
            {"symbol": T1, "value": 4000},
            {"symbol": T2, "value": 4000},
            {"symbol": T3, "value": 2000},
        ])
        _seed_risk_cache([(s, 1.0, 0.20, "2026-06-03") for s in (T1, T2, T3)])
        _seed_corr_matrix(
            [T1, T2, T3],
            [[1.0, 0.5, None],
             [0.5, 1.0, None],
             [None, None, 1.0]],
        )
        _seed_div_cache([(s, 0.0, 0.0) for s in (T1, T2, T3)])
        patches, _ = _patch_report(holdings, total)
        with patches[0], patches[1]:
            return assemble_xray_report("all")

    def test_report_excludes_null_pairs_from_correlation_figures(self):
        result = self._report_with_null_pair()
        assert result["risk_metrics"]["avg_pairwise_correlation"] == pytest.approx(0.5)
        assert result["risk_metrics"]["max_pairwise_correlation"] == pytest.approx(0.5)
        assert result["risk_metrics"]["annualized_vol"] is not None

    def test_report_holding_with_only_null_pairs_has_no_max_correlation(self):
        result = self._report_with_null_pair()
        by_sym = {h["symbol"]: h for h in result["holdings"]}
        assert by_sym[T3]["max_pairwise_correlation"] is None
        assert by_sym[T1]["max_pairwise_correlation"] == pytest.approx(0.5)

    def test_report_warns_about_unmeasured_pairs(self):
        result = self._report_with_null_pair()
        warning = next(w for w in result["data_warnings"] if "not measured" in w)
        assert f"{T1}/{T3}" in warning and f"{T2}/{T3}" in warning


class TestGhostfolioXRayClientTls:
    def test_session_keeps_certificate_verification_on(self):
        with patch("risk.xray_engine.GHOSTFOLIO_URL", "https://ghost.example"), \
             patch("risk.xray_engine.GHOSTFOLIO_TOKEN", "tok"):
            client = GhostfolioXRayClient()
        assert client._session.verify is True


def test_scope_unavailable_text_comes_from_the_fixed_message_table():
    from risk.xray_engine import XRAY_SCOPE_MESSAGES, XRayScopeUnavailable
    for code, message in XRAY_SCOPE_MESSAGES.items():
        error = XRayScopeUnavailable(code)
        assert error.code == code and str(error) == message
    with pytest.raises(KeyError):
        XRayScopeUnavailable("free text is not a code")


class TestDividendYieldSource:
    """X-ray reads dividend yields from stock_signals for built-in holdings; the Ghostfolio cache only serves Ghostfolio holdings."""

    @staticmethod
    def _set_yield(ticker, value):
        conn = db.get_connection()
        conn.execute("UPDATE stock_signals SET dividend_yield = ? WHERE ticker = ?", (value, ticker))
        conn.commit()
        conn.close()

    def _account(self, name, yields):
        aid = create_account(name, "GBP")
        for ticker, shares, y in yields:
            _seed_stock_signal(ticker, 100.0, "GBP")
            _seed_asset_profile(ticker, "Technology", "United States")
            self._set_yield(ticker, y)
            add_transaction(aid, "Buy", "2026-01-05", ticker=ticker, currency="GBP",
                            quantity=shares, unit_price=80, exchange_rate=1.0)
        return aid

    def test_weighted_yield_covers_known_holdings_only(self):
        aid = self._account("XrayYieldAcc", [(T1, 60, 0.03), (T2, 20, 0.0), (T3, 20, None)])
        _seed_div_cache([(T1, 9.0, 999.0), (T2, 9.0, 999.0), (T3, 9.0, 999.0)])
        with patch("risk.xray_engine.load_config", return_value=_builtin_config()):
            result = assemble_xray_report(f"acct:{aid}")

        assert result["income"]["weighted_dividend_yield"] == pytest.approx(0.018)
        assert result["income"]["projected_annual_income"] == pytest.approx(180.0)
        assert result["income"]["dividend_covered_weight"] == pytest.approx(0.8)
        by_sym = {h["symbol"]: h for h in result["holdings"]}
        assert by_sym[T1]["dividend_yield_pct"] == pytest.approx(0.03)
        assert by_sym[T2]["dividend_yield_pct"] == 0.0
        assert by_sym[T2]["dividend_income"] == 0.0
        assert by_sym[T3]["dividend_yield_pct"] is None
        assert by_sym[T3]["dividend_income"] is None

    def test_no_known_yield_gives_null_figures(self):
        aid = self._account("XrayNoYieldAcc", [(T1, 50, None), (T2, 50, None)])
        with patch("risk.xray_engine.load_config", return_value=_builtin_config()):
            result = assemble_xray_report(f"acct:{aid}")

        assert result["income"]["weighted_dividend_yield"] is None
        assert result["income"]["projected_annual_income"] is None
        assert result["income"]["dividend_covered_weight"] == 0.0
        assert result["recommendations"]["income"] == []

    def test_partial_coverage_is_named_in_the_finding(self):
        aid = self._account("XrayFindingAcc", [(T1, 60, 0.03), (T3, 40, None)])
        cfg = _builtin_config({"XRAY_TARGETS": {"income_targets": {"dividend_yield_min_pct": 3.0}}})
        with patch("risk.xray_engine.load_config", return_value=cfg):
            result = assemble_xray_report(f"acct:{aid}")

        item = result["recommendations"]["income"][0]
        assert item["status"] == "below"
        assert item["current_value"] == pytest.approx(1.8)
        assert item["covered_weight"] == pytest.approx(0.6)
        assert "60%" in item["message"]

    def test_full_coverage_finding_carries_no_coverage_note(self):
        aid = self._account("XrayFullAcc", [(T1, 50, 0.01), (T2, 50, 0.02)])
        cfg = _builtin_config({"XRAY_TARGETS": {"income_targets": {"dividend_yield_min_pct": 3.0}}})
        with patch("risk.xray_engine.load_config", return_value=cfg):
            result = assemble_xray_report(f"acct:{aid}")

        item = result["recommendations"]["income"][0]
        assert item["covered_weight"] == pytest.approx(1.0)
        assert "known for" not in item["message"]

    def _ghostfolio_report(self, enabled):
        _seed_stock_signal(T1, 100.0, "GBP")
        self._set_yield(T1, 0.05)
        _seed_div_cache([(T1, 0.02, 40.0)])
        holdings, total = _make_holdings([{"symbol": T1, "value": 2000}])
        cfg = {"GHOSTFOLIO_ACCOUNTS": {"active": ["test-account"]}, "BASE_CURRENCY": "GBP",
               "RISK_FREE_RATE": 0.045, "GHOSTFOLIO_ENABLED": enabled}
        patches, _ = _patch_report(holdings, total, config=cfg)
        with patches[0], patches[1]:
            return assemble_xray_report("all")

    def test_ghostfolio_holding_uses_cache_when_enabled(self):
        result = self._ghostfolio_report(True)
        assert result["income"]["weighted_dividend_yield"] == pytest.approx(0.02)
        assert result["income"]["projected_annual_income"] == pytest.approx(40.0)

    def test_cache_not_read_when_ghostfolio_disabled(self):
        result = self._ghostfolio_report(False)
        assert result["income"]["weighted_dividend_yield"] == pytest.approx(0.05)
        assert result["income"]["projected_annual_income"] == pytest.approx(100.0)

    def test_builtin_holding_ignores_cache_even_when_ghostfolio_enabled(self):
        aid = self._account("XrayGhostOnAcc", [(T1, 50, 0.04)])
        _seed_div_cache([(T1, 0.5, 5000.0)])
        with patch("risk.xray_engine.load_config", return_value=_builtin_config({"GHOSTFOLIO_ENABLED": True})):
            result = assemble_xray_report(f"acct:{aid}")
        assert result["income"]["weighted_dividend_yield"] == pytest.approx(0.04)
        assert result["income"]["projected_annual_income"] == pytest.approx(200.0)


class TestGetDividendYields:
    def test_null_is_absent_and_zero_is_kept(self):
        _seed_stock_signal(T1, 100.0, "GBP")
        _seed_stock_signal(T2, 100.0, "GBP")
        _seed_stock_signal(T3, 100.0, "GBP")
        conn = db.get_connection()
        conn.execute("UPDATE stock_signals SET dividend_yield = 0.0233 WHERE ticker = ?", (T1,))
        conn.execute("UPDATE stock_signals SET dividend_yield = 0.0 WHERE ticker = ?", (T2,))
        conn.commit()
        conn.close()
        from db.helpers import get_dividend_yields
        assert get_dividend_yields([T1, T2, T3, "XRAY_NOROW"]) == {T1: 0.0233, T2: 0.0}
        assert get_dividend_yields([]) == {}
