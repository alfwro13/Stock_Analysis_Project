import json
from unittest.mock import patch

import numpy as np
import pytest

from db import database as _db
from db.database import get_connection
from risk.xray_engine import BENCHMARK_SYMBOL, XRayScopeUnavailable
from tools.monte_carlo_engine import _classify_asset_class, _load_corr_and_vols, run_simulation

pytestmark = pytest.mark.restore_tables(
    "accounts", "account_transactions", "asset_profiles", "stock_signals", "treasury_bills",
    "xray_correlation_matrix", "xray_risk_cache",
)

HORIZON = 10
BASE_ARGS = dict(
    portfolio_value=50_000.0,
    monthly_contribution=0.0,
    horizon_years=HORIZON,
    target_wealth=100_000.0,
    drift_overrides={},
    inflation_pct=2.5,
    seed=42,
)
FLAT_DRIFTS = {"Global Equity ETF": 0.0, "UK Equity": 0.0, "Bond/Fixed Income": 0.0, "Cash": 0.0}


def _holding(symbol, weight, asset_class="EQUITY", currency="USD", sub_class=""):
    return {"symbol": symbol, "name": symbol, "weight": weight, "asset_class": asset_class,
            "asset_sub_class": sub_class, "currency": currency}


def _run(holdings=None, **overrides):
    if holdings is None:
        scope = patch("tools.monte_carlo_engine.resolve_scope_holdings", side_effect=XRayScopeUnavailable("no_holdings"))
    else:
        scope = patch("tools.monte_carlo_engine.resolve_scope_holdings", return_value=(holdings, 1.0))
    with scope:
        return run_simulation(**{**BASE_ARGS, **overrides})


def _seed_risk(vols, matrix=None, tickers=None):
    """`matrix` is the daily one the simulation reads; the stored 5-day matrix differs so reading it would show."""
    conn = get_connection()
    conn.execute("DELETE FROM xray_risk_cache")
    conn.execute("DELETE FROM xray_correlation_matrix")
    conn.executemany(
        "INSERT INTO xray_risk_cache (ticker, benchmark, last_updated, beta, annualized_vol, base_currency) VALUES (?, ?, '2026-06-03', 1.0, ?, 'GBP')",
        [(t, BENCHMARK_SYMBOL, v) for t, v in vols.items()],
    )
    if matrix is not None:
        conn.execute(
            "INSERT INTO xray_correlation_matrix (benchmark, last_updated, tickers_json, matrix_json, daily_matrix_json, base_currency) "
            "VALUES (?, '2026-06-03', ?, ?, ?, 'GBP')",
            (BENCHMARK_SYMBOL, json.dumps(tickers or list(vols)), json.dumps(np.eye(len(matrix)).tolist()), json.dumps(matrix)),
        )
    conn.commit()
    conn.close()


def _equal_correlation(n, rho):
    return (np.full((n, n), rho) + (1 - rho) * np.eye(n)).tolist()


class TestResultShape:
    def test_every_series_covers_the_horizon(self):
        result = _run()
        for key in ("p5", "p25", "p50", "p75", "p95"):
            assert len(result["percentiles"][key]) == HORIZON + 1
            assert len(result["percentiles_real"][key]) == HORIZON + 1

    def test_percentiles_are_ordered(self):
        p = _run()["percentiles"]
        assert p["p5"][-1] < p["p25"][-1] < p["p50"][-1] < p["p75"][-1] < p["p95"][-1]

    def test_real_wealth_is_below_nominal(self):
        result = _run()
        for t in range(1, HORIZON + 1):
            assert result["percentiles_real"]["p50"][t] <= result["percentiles"]["p50"][t]

    def test_contributions_increase_the_median(self):
        assert _run(monthly_contribution=500.0)["median_final"] > _run()["median_final"]

    def test_no_target_gives_no_probability(self):
        assert _run(target_wealth=0.0)["probability_of_success"] is None

    def test_year_zero_is_the_portfolio_value(self):
        assert _run()["percentiles"]["p50"][0] == pytest.approx(50_000.0)


class TestClassifyAssetClass:
    @pytest.mark.parametrize("asset_class, currency, sub_class, expected", [
        ("CASH", "GBP", "", ("Cash", True)),
        ("FIXED_INCOME", "GBP", "", ("Bond/Fixed Income", True)),
        ("EQUITY", "USD", "BOND", ("Bond/Fixed Income", True)),
        ("EQUITY", "GBP", "", ("UK Equity", True)),
        ("EQUITY", "GBp", "STOCK", ("UK Equity", True)),
        ("EQUITY", "GBX", "", ("UK Equity", True)),
        ("EQUITY", "USD", "", ("Global Equity ETF", True)),
        # A world fund quoted in pence is not UK equity.
        ("EQUITY", "GBp", "ETF", ("Global Equity ETF", True)),
        ("ETF", "GBp", "", ("Global Equity ETF", False)),
        ("MUTUALFUND", "GBP", "", ("Global Equity ETF", False)),
        ("", "USD", "", ("Global Equity ETF", False)),
        (None, None, None, ("Global Equity ETF", False)),
    ])
    def test_class_and_whether_it_was_recognised(self, asset_class, currency, sub_class, expected):
        assert _classify_asset_class(asset_class, currency, sub_class) == expected


class TestVolatilityAndCorrelation:
    def test_volatility_and_correlation_stored_by_xray_are_used(self):
        """25 equal holdings, 25% volatility, correlation 0.5: analytic volatility is 0.25 * sqrt(0.5 + 0.5 / 25)."""
        tickers = [f"T{i}" for i in range(25)]
        _seed_risk({t: 0.25 for t in tickers}, _equal_correlation(25, 0.5))
        result = _run([_holding(t, 0.04) for t in tickers])
        assert result["portfolio_volatility"] == pytest.approx(0.25 * np.sqrt(0.5 + 0.5 / 25), rel=1e-6)
        assert result["warnings"] == []

    def test_the_simulated_spread_matches_the_analytic_volatility(self):
        """One year, no drift: the wealth variance of a sum of lognormals is sum of w_i w_j (exp(rho s_i s_j) - 1)."""
        vols, weights, rho = np.array([0.30, 0.10]), np.array([0.6, 0.4]), 0.7
        _seed_risk({"AAA": 0.30, "BBB": 0.10}, _equal_correlation(2, rho))
        result = _run(
            [_holding("AAA", 0.6), _holding("BBB", 0.4)],
            drift_overrides=FLAT_DRIFTS, horizon_years=1, portfolio_value=1.0, n_sims=200_000,
        )
        cov = np.exp(np.outer(vols, vols) * np.array([[1, rho], [rho, 1]])) - 1
        log_sd = np.sqrt(np.log1p(weights @ cov @ weights))
        p = result["percentiles"]
        assert np.log(p["p95"][1] / p["p5"][1]) / (2 * 1.6449) == pytest.approx(log_sd, rel=0.02)

    def test_a_single_holding_needs_no_correlation(self):
        _seed_risk({"AAA": 0.15})
        result = _run([_holding("AAA", 1.0)])
        assert result["warnings"] == []
        assert result["portfolio_volatility"] == pytest.approx(0.15)

    def test_missing_volatility_is_named(self):
        _seed_risk({"AAA": 0.15}, _equal_correlation(2, 0.5), ["AAA", "BBB"])
        result = _run([_holding("AAA", 0.5), _holding("BBB", 0.5)])
        assert result["warnings"] == ["No measured volatility for BBB: 20% a year is assumed."]
        assert {a["symbol"]: a["volatility_measured"] for a in result["assumptions"]} == {"AAA": True, "BBB": False}

    @pytest.mark.parametrize("matrix", [None, [[1.0, None], [None, 1.0]]])
    def test_missing_correlation_is_named(self, matrix):
        _seed_risk({"AAA": 0.15, "BBB": 0.15}, matrix)
        result = _run([_holding("AAA", 0.5), _holding("BBB", 0.5)])
        assert len(result["warnings"]) == 1
        assert result["warnings"][0].startswith("No measured correlation for AAA/BBB:")

    def test_a_null_pair_between_correlated_holdings_still_simulates(self):
        """Zero for AAA/CCC beside two 0.9 pairs is not a valid correlation matrix."""
        tickers = ["AAA", "BBB", "CCC"]
        _seed_risk({t: 0.2 for t in tickers}, [[1.0, 0.9, None], [0.9, 1.0, 0.9], [None, 0.9, 1.0]])
        result = _run([_holding(t, 1 / 3) for t in tickers])
        assert len(result["warnings"]) == 1
        assert result["warnings"][0].startswith("No measured correlation for AAA/CCC:")

    def test_a_null_pair_loads_as_zero_and_not_measured(self):
        _seed_risk({}, [[1.0, 0.4, None], [0.4, 1.0, None], [None, None, 1.0]], ["AAA", "BBB", "CCC"])
        corr, _ = _load_corr_and_vols()
        assert np.isfinite(corr["matrix"]).all()
        assert corr["matrix"][0][2] == pytest.approx(0.0, abs=1e-6)
        assert corr["measured"].tolist() == [[True, True, False], [True, True, False], [False, False, True]]


class TestDrift:
    def test_a_blank_drift_uses_the_default_in_percent(self):
        """Global equity at 7%, no volatility: 1.0 grows to exp(0.07) in a year."""
        _seed_risk({"AAA": 0.0})
        result = _run([_holding("AAA", 1.0)], horizon_years=1, portfolio_value=1.0)
        assert result["median_final"] == pytest.approx(np.exp(0.07))

    def test_the_glossary_example_holds(self):
        """100,000 for 20 years at 15% volatility: median near 324,000 at 7% drift and 217,000 at 5%."""
        _seed_risk({"AAA": 0.15})
        for drift, median in ((7.0, 323_814), (5.0, 217_059)):
            result = _run([_holding("AAA", 1.0)], drift_overrides={"Global Equity ETF": drift},
                          horizon_years=20, portfolio_value=100_000.0, n_sims=100_000)
            assert result["median_final"] == pytest.approx(median, rel=0.02)

    def test_cash_has_no_volatility_and_grows_at_its_long_run_default(self):
        _seed_risk({})
        result = _run([_holding("TBILL-1", 1.0, "CASH", "GBP")], horizon_years=1, portfolio_value=1.0)
        assert result["p5_final"] == pytest.approx(result["percentiles"]["p95"][-1])
        assert result["median_final"] == pytest.approx(np.exp(0.03), abs=1e-4)
        assert result["warnings"] == []
        assert result["assumptions"][0]["drift_class"] == "Cash"

    def test_by_default_bonds_beat_cash_over_the_long_run(self):
        """The bond holding has the 7.8% volatility published for gilts, so its median carries a realistic drag."""
        _seed_risk({"GILTS": 0.078})
        args = dict(horizon_years=20, portfolio_value=100_000.0, n_sims=20_000)
        bonds = _run([_holding("GILTS", 1.0, "FIXED_INCOME", "GBP")], **args)
        cash = _run([_holding("TBILL-1", 1.0, "CASH", "GBP")], **args)
        assert bonds["assumptions"][0]["drift_class"] == "Bond/Fixed Income"
        assert bonds["median_final"] > cash["median_final"] * 1.2

    def test_an_unrecognised_fund_is_marked(self):
        _seed_risk({"BONDETF.L": 0.05})
        assumption = _run([_holding("BONDETF.L", 1.0, "ETF", "GBp")])["assumptions"][0]
        assert assumption["drift_class"] == "Global Equity ETF"
        assert assumption["class_recognised"] is False
        assert assumption["drift_pct"] == pytest.approx(7.0)


class TestTarget:
    def test_a_target_in_todays_money_is_harder_to_reach(self):
        _seed_risk({"AAA": 0.15})
        nominal = _run([_holding("AAA", 1.0)])
        real = _run([_holding("AAA", 1.0)], target_in_todays_money=True)
        assert 0 < real["probability_of_success"] < nominal["probability_of_success"] < 1
        assert real["target_in_todays_money"] is True

    def test_without_inflation_both_targets_agree(self):
        _seed_risk({"AAA": 0.15})
        nominal = _run([_holding("AAA", 1.0)], inflation_pct=0.0)
        real = _run([_holding("AAA", 1.0)], inflation_pct=0.0, target_in_todays_money=True)
        assert real["probability_of_success"] == nominal["probability_of_success"]


class TestScope:
    def _account(self, name, ticker):
        conn = get_connection()
        conn.execute("INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency) VALUES (?, 100.0, 'GBP')", (ticker,))
        conn.commit()
        conn.close()
        account_id = _db.create_account(name, "GBP")
        _db.add_transaction(account_id, "Buy", "2026-01-05", ticker=ticker, currency="GBP",
                            quantity=10, unit_price=80, exchange_rate=1.0)
        return f"acct:{account_id}"

    def test_an_account_is_simulated_with_its_own_holdings(self):
        calm, wild = self._account("MC Calm", "MCCALM"), self._account("MC Wild", "MCWILD")
        _seed_risk({"MCCALM": 0.05, "MCWILD": 0.60}, _equal_correlation(2, 0.0))
        results = {scope: run_simulation(**BASE_ARGS, account_id=scope) for scope in (calm, wild)}
        assert [a["symbol"] for a in results[calm]["assumptions"]] == ["MCCALM"]
        assert results[calm]["portfolio_volatility"] == pytest.approx(0.05)
        assert results[wild]["portfolio_volatility"] == pytest.approx(0.60)

    def test_uk_equity_follows_the_quote_currency_not_the_trade_currency(self):
        scope = self._account("MC Foreign", "MCFOREIGN")
        conn = get_connection()
        conn.execute("UPDATE stock_signals SET currency = 'USD' WHERE ticker = 'MCFOREIGN'")
        conn.commit()
        conn.close()
        with patch("accounts.accounts_engine.get_rate_to_base", return_value=0.8):
            result = run_simulation(**BASE_ARGS, account_id=scope)
        assert result["assumptions"][0]["drift_class"] == "Global Equity ETF"

    def test_a_scope_worth_nothing_is_unavailable(self):
        with pytest.raises(XRayScopeUnavailable):
            _run([_holding("AAA", 0.0)], account_id="acct:1")

    def test_an_empty_portfolio_is_simulated_as_global_equity_with_a_warning(self):
        result = _run()
        assert result["warnings"][0].startswith("No holdings found")

    @pytest.mark.parametrize("scope, code", [("acct:1", "no_holdings"), ("all", "ghostfolio_auth_failed")])
    def test_an_unavailable_scope_is_an_error(self, scope, code):
        with patch("tools.monte_carlo_engine.resolve_scope_holdings", side_effect=XRayScopeUnavailable(code)):
            with pytest.raises(XRayScopeUnavailable):
                run_simulation(**BASE_ARGS, account_id=scope)
