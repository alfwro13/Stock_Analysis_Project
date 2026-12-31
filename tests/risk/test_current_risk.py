"""Base-currency risk figures: recent-volatility VaR, risk-weighted correlation, the Heat Index colour rules and the Pre-Trade Check."""

import copy
import datetime
import json
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from config import DEFAULT_CONFIG
from db.database import get_connection
from db.schema import migrate_db
from pages.page_helpers import get_portfolio_heat_row
from risk.current_risk import RiskInputs, ewma_volatility, fill_closed_days, refresh_sector_volatilities
from risk.risk_orchestrator_engine import (
    _PreTradeScope,
    _thresholds,
    compute_portfolio_heat,
    evaluate_pretrade_check,
    method_change_note,
    persist_heat_index,
)
from risk.stress_engine import _get_betas
from risk.xray_engine import (
    BENCHMARK_SYMBOL,
    XRayRiskComputer,
    assemble_xray_report,
    base_currency_converter,
    get_scope_return_series,
    risky_weights,
    scope_risk_inputs,
)
from tools.monte_carlo_engine import _load_corr_and_vols

pytestmark = pytest.mark.restore_tables(
    "asset_profiles", "macro_indicators", "portfolio_heat_index", "portfolio_heat_index_history", "pretrade_check_log",
    "sector_volatility", "stock_signals", "xray_correlation_matrix", "xray_returns_cache", "xray_risk_cache",
)

# Passed explicitly: an empty config would read config.json, which other tests save
DEFAULTS = {"SCHEDULING": copy.deepcopy(DEFAULT_CONFIG["SCHEDULING"])}
DAYS = 400
DATES = pd.bdate_range("2024-01-01", periods=DAYS)


def _random_returns(seed, days=DAYS, vol=0.01):
    return pd.Series(np.random.default_rng(seed).normal(0, vol, days), index=DATES[-days:])


def _wave(phase, size=0.01):
    """Returns whose 5-day log sums are a sinusoid of period 21: two a quarter period apart are uncorrelated over 504 rows."""
    return pd.Series(np.expm1(size * np.cos(2 * np.pi * np.arange(600) / 21 + phase)), index=pd.bdate_range("2023-01-02", periods=600))


def _execute(sql, rows=((),)):
    conn = get_connection()
    try:
        conn.executemany(sql, rows)
        conn.commit()
    finally:
        conn.close()


def _query(sql, params=()):
    conn = get_connection()
    try:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def _seed_listing(ticker, currency="GBP", quote_type="EQUITY", sector=None, market_cap=None, sector_weightings=None):
    _execute(
        "INSERT OR REPLACE INTO stock_signals (ticker, currency, quote_type, sector, market_cap, sector_weightings) VALUES (?, ?, ?, ?, ?, ?)",
        [(ticker, currency, quote_type, sector, market_cap, sector_weightings)],
    )


def _seed_returns(series_by_ticker):
    for ticker in series_by_ticker:
        if ticker != BENCHMARK_SYMBOL:
            _execute("INSERT OR IGNORE INTO stock_signals (ticker, currency) VALUES (?, 'GBP')", [(ticker,)])
    _execute(
        "INSERT OR REPLACE INTO xray_returns_cache (ticker, benchmark, last_updated, dates_json, returns_json) VALUES (?, ?, '2026-06-03', ?, ?)",
        [(t, BENCHMARK_SYMBOL, json.dumps([d.strftime("%Y-%m-%d") for d in s.index]), json.dumps(s.tolist())) for t, s in series_by_ticker.items()],
    )


def _holding(symbol, value, total, asset_class="EQUITY", sub_class="STOCK", sectors=()):
    return {
        "symbol": symbol, "name": symbol, "value": value, "weight": value / total, "asset_class": asset_class,
        "asset_sub_class": sub_class, "currency": "GBP", "data_source": "YAHOO", "investment": value, "quantity": 1.0,
        "market_price": value, "gross_perf": 0.0, "gross_perf_pct": 0.0, "sectors": list(sectors), "countries": [],
    }


def _book(**values):
    total = float(sum(values.values()))
    return [_holding(symbol, float(v), total) for symbol, v in values.items()], total


def _patched_scope(holdings, total):
    resolved = (holdings, total)
    return (patch("risk.xray_engine.resolve_scope_holdings", return_value=resolved),
            patch("risk.risk_orchestrator_engine.resolve_scope_holdings", return_value=resolved))


# ── Recent-volatility VaR ────────────────────────────────────────────────────

class TestFillClosedDays:
    INDEX = pd.bdate_range("2025-01-06", periods=10)

    def _frame(self, missing):
        return pd.DataFrame({"A": [np.nan if i in missing else 0.01 for i in range(10)]}, index=self.INDEX)

    def test_a_closed_day_inside_the_history_is_a_zero_return(self):
        assert fill_closed_days(self._frame({3}), 5)["A"].iloc[3] == 0.0

    def test_a_day_the_native_series_has_stays_missing(self):
        # Day 2 is a closed day; days 5 and 6 are in the native series but were lost in conversion
        frame = self._frame({2, 5, 6})
        native = {"A": pd.Series(0.01, index=self.INDEX.delete(2)), "NOT_IN_FRAME": pd.Series(0.01, index=self.INDEX)}
        filled = fill_closed_days(frame, 5, native)["A"]
        assert filled.iloc[2] == 0.0
        assert filled.iloc[[5, 6]].isna().all()
        assert filled.iloc[[0, 1, 3, 4, 7, 8, 9]].tolist() == [0.01] * 7
        assert (fill_closed_days(frame, 5)["A"].iloc[[2, 5, 6]] == 0.0).all()

    def test_only_the_first_days_of_a_gap_up_to_the_limit_are_filled(self):
        filled = fill_closed_days(self._frame({2, 3, 4, 5}), 2)["A"]
        assert filled.iloc[[2, 3]].tolist() == [0.0, 0.0] and filled.iloc[[4, 5]].isna().all()

    def test_days_before_the_first_and_after_the_last_return_stay_missing(self):
        filled = fill_closed_days(self._frame({0, 1, 8, 9}), 5, {"A": pd.Series(0.01, index=self.INDEX[2:8])})["A"]
        assert filled.iloc[[0, 1, 8, 9]].isna().all()


class TestScopeRiskInputsFxGap:
    def test_a_day_lost_to_an_fx_gap_is_dropped_not_counted_as_zero(self):
        _seed_listing("FGUSD", "USD")
        _seed_listing("FGGBP", "GBP")
        closed = DATES[300]
        _seed_returns({"FGUSD": _random_returns(40).drop(closed), "FGGBP": _random_returns(41)})
        gap = DATES[350:356]  # longer than the days a rate is carried
        fx = pd.Series(0.8, index=DATES.drop(gap))
        holdings, _ = _book(FGUSD=1, FGGBP=1)
        with patch("risk.xray_engine.load_daily_close", return_value=fx):
            inputs, _ = scope_risk_inputs(holdings)

        lost = DATES[351:357]  # a rate is carried for 3 calendar days (one row here); the day after the gap has no previous rate
        assert not inputs.daily.index.isin(lost).any()
        assert inputs.daily.loc[closed, "FGUSD"] == 0.0
        assert inputs.daily.index.isin([DATES[350], DATES[357]]).sum() == 2


class TestEwmaVolatility:
    def test_returns_of_one_size_give_that_size(self):
        assert ewma_volatility(np.tile([0.01, -0.01], 100)) == pytest.approx(0.01)

    def test_under_120_returns_there_is_no_figure(self):
        assert ewma_volatility(np.full(119, 0.01)) is None
        assert ewma_volatility(np.full(120, 0.01)) == pytest.approx(0.01)

    def test_each_later_day_takes_3_percent_of_the_weight(self):
        assert ewma_volatility(np.r_[np.zeros(120), 0.1]) == pytest.approx((0.03 * 0.01) ** 0.5)

    def test_a_recent_burst_raises_it_more_than_an_old_one(self):
        calm = np.full(370, 0.01)
        old, recent = calm.copy(), calm.copy()
        old[130:150] = 0.05
        recent[-20:] = 0.05
        assert ewma_volatility(recent) > ewma_volatility(old) > ewma_volatility(calm)


# ── Risk-Weighted Correlation ────────────────────────────────────────────────

def _inputs(series, funds=None, sector_vols=None):
    return RiskInputs(pd.DataFrame(series), funds or {}, sector_vols or {})


class TestUndiversifiedVolatility:
    def test_it_is_the_weighted_sum_of_the_holdings_own_volatilities(self):
        flip = np.tile([1.0, -1.0], DAYS // 2)
        inputs = _inputs({"A": pd.Series(0.01 * flip, index=DATES), "B": pd.Series(-0.03 * flip, index=DATES)})
        assert inputs.volatility({"A": 0.5, "B": 0.5}) == pytest.approx(0.01)
        assert inputs.undiversified_volatility({"A": 0.5, "B": 0.5}) == pytest.approx(0.02)

    def test_holdings_that_already_move_as_one_have_nothing_to_lose(self):
        a = _random_returns(2)
        inputs, weights = _inputs({"A": a, "B": 2 * a}), {"A": 0.3, "B": 0.7}
        assert inputs.undiversified_volatility(weights) == pytest.approx(inputs.volatility(weights))

    def test_it_is_never_below_the_volatility_and_a_bill_adds_nothing(self):
        inputs = _inputs({t: _random_returns(i, vol=0.005 * (i + 1)) for i, t in enumerate("ABC")})
        weights = {"A": 0.2, "B": 0.2, "C": 0.2}
        assert inputs.undiversified_volatility(weights) > inputs.volatility(weights)
        assert inputs.undiversified_volatility(weights) == pytest.approx(0.6 * inputs.undiversified_volatility({t: 1 / 3 for t in "ABC"}))

    def test_a_holding_left_out_for_short_history_has_its_share_scaled_onto_the_others(self):
        a = _random_returns(7)
        inputs = _inputs({"A": a, "NEW": _random_returns(8, days=100)})
        assert inputs.undiversified_volatility({"A": 0.6, "NEW": 0.4}) == pytest.approx(ewma_volatility(a.to_numpy()))

    def test_too_little_measured_weight_gives_no_figure(self):
        inputs = _inputs({"A": _random_returns(5), "NEW": _random_returns(6, days=100)})
        assert inputs.undiversified_volatility({"A": 0.49, "NEW": 0.51}) is None


class TestReportNamesTheUndiversifiedVar:
    def test_amount_and_absence(self):
        _seed_returns({"RWA": _random_returns(50), "RWB": _random_returns(51)})
        for symbols, present in ((("RWA", "RWB"), True), (("NOHIST1", "NOHIST2"), False)):
            holdings, total = _book(**{s: 500 for s in symbols})
            with _patched_scope(holdings, total)[0]:
                metrics = assemble_xray_report("all")["risk_metrics"]
            if not present:
                assert metrics["var_95_1d"] is None and metrics["var_95_1d_undiversified"] is None
                continue
            inputs, _ = scope_risk_inputs(holdings)
            expected = 1.6449 * inputs.undiversified_volatility(risky_weights(holdings)) * total
            assert metrics["var_95_1d_undiversified"] == pytest.approx(expected, abs=0.01)
            assert metrics["var_95_1d_undiversified"] > metrics["var_95_1d"]


class TestWeightedCorrelation:
    def test_one_share_is_one(self):
        assert _inputs({"A": _random_returns(1)}).weighted_correlation({"A": 1.0}) == pytest.approx(1.0)

    def test_two_identical_series_are_one(self):
        a = _random_returns(2)
        assert _inputs({"A": a, "B": a}).weighted_correlation({"A": 0.3, "B": 0.7}) == pytest.approx(1.0)

    def test_two_unrelated_series_of_equal_volatility_are_a_half(self):
        inputs = _inputs({"A": _wave(0.0), "B": _wave(-np.pi / 2)})
        assert inputs.weighted_correlation({"A": 0.5, "B": 0.5}) == pytest.approx(0.5, abs=1e-9)

    def _fund(self, known_weight, sector_multiple=2.0):
        own = _wave(0.0)
        five_day_vol = float(np.log1p(own).rolling(5).sum().dropna().tail(504).std())
        sectors = [{"name": "Technology", "weight": known_weight}, {"name": "Other", "weight": 1 - known_weight}]
        return _inputs({"F": own}, {"F": sectors}, {"Technology": sector_multiple * five_day_vol})

    @pytest.mark.parametrize("known_weight", [0.8, 1.0])
    def test_a_fund_is_measured_against_the_shares_inside_it(self, known_weight):
        inputs = self._fund(known_weight)
        assert inputs.weighted_correlation({"F": 1.0}) == pytest.approx(0.25)
        assert inputs.contents_unknown == []

    def test_a_fund_more_volatile_than_its_shares_keeps_its_own_volatility(self):
        assert self._fund(1.0, sector_multiple=0.5).weighted_correlation({"F": 1.0}) == pytest.approx(1.0)

    def test_a_fund_with_under_80_percent_known_sectors_falls_back_and_is_named(self):
        inputs = self._fund(0.79)
        assert inputs.weighted_correlation({"F": 1.0}) == pytest.approx(1.0)
        assert inputs.contents_unknown == ["F"]
        assert inputs.warnings({"F": 1.0}) == [
            "Fund contents unknown for F: each counts as one holding, so the risk-weighted correlation can read too high."]

    def test_treasury_bills_do_not_change_it_but_do_lower_the_volatility(self):
        inputs = _inputs({"A": _random_returns(3), "B": _random_returns(4)})
        all_shares, with_bills = {"A": 0.5, "B": 0.5}, {"A": 0.3, "B": 0.3}
        assert inputs.weighted_correlation(with_bills) == pytest.approx(inputs.weighted_correlation(all_shares))
        assert inputs.volatility(with_bills) == pytest.approx(0.6 * inputs.volatility(all_shares))

    def test_under_half_measured_weight_there_is_no_figure(self):
        inputs = _inputs({"A": _random_returns(5), "NEW": _random_returns(6, days=100)})
        assert inputs.weighted_correlation({"A": 0.49, "NEW": 0.51}) is None
        assert inputs.volatility({"A": 0.49, "NEW": 0.51}) is None
        assert inputs.weighted_correlation({"A": 0.5, "NEW": 0.5}) == pytest.approx(1.0)

    def test_a_short_history_holding_is_left_out_and_named(self):
        inputs = _inputs({"A": _random_returns(7), "NEW": _random_returns(8, days=100), "YEAR": _random_returns(9, days=253)})
        warnings = inputs.warnings({"A": 0.4, "NEW": 0.3, "YEAR": 0.3})
        assert warnings == [
            "Left out of recent-volatility VaR for having fewer than 120 recent daily returns: NEW",
            "Left out of the risk-weighted correlation for having fewer than 254 recent daily returns: NEW, YEAR",
        ]
        assert inputs.warnings({"A": 1.0}) == []

    def test_254_daily_returns_are_enough(self):
        inputs = _inputs({"A": _random_returns(10), "B": _random_returns(11, days=254)})
        assert inputs.no_correlation == []

    def test_a_stored_funds_sectors_are_matched_to_the_stored_sector_volatilities(self):
        _seed_listing("RW.FUND", quote_type="ETF", sector_weightings=json.dumps([{"name": "Financial Services", "weight": 1.0}]))
        _seed_returns({"RW.FUND": _wave(0.0)})
        _execute("DELETE FROM sector_volatility")
        _execute("INSERT INTO sector_volatility VALUES ('Financial Services', 'GBP', 1.0, 10, '2026-06-03', NULL)")
        candidate_only, _ = _book(HELD=1)

        inputs, _ = scope_risk_inputs(candidate_only, "RW.FUND")

        assert inputs.standalone["RW.FUND"] == 1.0 and inputs.contents_unknown == []

    def test_a_held_fund_without_a_profile_is_still_looked_through(self):
        _seed_listing("RW.FUND", quote_type="ETF")
        _seed_returns({"RW.FUND": _wave(0.0)})
        holdings, _ = _book(**{"RW.FUND": 1})

        inputs, _ = scope_risk_inputs(holdings)

        assert inputs.contents_unknown == ["RW.FUND"]


class TestRefreshSectorVolatilities:
    def test_stores_the_median_of_sectors_with_ten_shares_in_the_base_currency(self):
        _execute("DELETE FROM stock_signals")
        _execute("DELETE FROM sector_volatility")
        _execute("INSERT INTO sector_volatility VALUES ('Energy', 'GBP', 0.5, 12, '2026-01-01', 0.7)")
        fx = pd.Series(0.8 * np.cumprod(1 + np.random.default_rng(1).normal(0, 0.004, DAYS)), index=DATES)
        closes = {}
        for sector, count in (("Technology", 10), ("Energy", 9)):
            for i in range(count):
                ticker = f"RW{sector[:2]}{i}"
                _seed_listing(ticker, "USD", sector=sector, market_cap=2e10)
                closes[ticker] = 100 * (1 + _random_returns(100 + i, vol=0.005 * (i + 1))).cumprod()
        closes[BENCHMARK_SYMBOL] = 50 * (1 + _random_returns(99, vol=0.01)).cumprod()
        _seed_listing("RWSMALL", "USD", sector="Technology", market_cap=1e9)
        closes["RWSMALL"] = closes["RWTe0"]

        with patch("risk.current_risk.load_daily_close", side_effect=lambda ticker, **_: closes[ticker]):
            written = refresh_sector_volatilities(lambda tickers: base_currency_converter(tickers, lambda pair: fx), BENCHMARK_SYMBOL, 5)

        assert written == 1
        stored = {r["sector"]: r for r in _query("SELECT * FROM sector_volatility")}
        expected = np.median([np.log(closes[f"RWTe{i}"] * fx).diff(5).std() for i in range(10)])
        assert stored["Technology"]["multi_day_vol"] == pytest.approx(expected)
        assert (stored["Technology"]["shares"], stored["Technology"]["base_currency"]) == (10, "GBP")
        bench = np.log(closes[BENCHMARK_SYMBOL]).diff(5).dropna().tail(504)
        shares = [np.log(closes[f"RWTe{i}"] * fx).diff(5).dropna().tail(504) for i in range(10)]
        assert stored["Technology"]["multi_day_beta"] == pytest.approx(np.median([np.cov(s, bench)[0, 1] / bench.var() for s in shares]))
        assert (stored["Energy"]["multi_day_vol"], stored["Energy"]["multi_day_beta"]) == (0.5, 0.7)

    def test_a_missing_benchmark_keeps_the_stored_beta(self):
        _execute("DELETE FROM stock_signals")
        _execute("DELETE FROM sector_volatility")
        _execute("INSERT INTO sector_volatility VALUES ('Technology', 'GBP', 0.5, 12, '2026-01-01', 1.4)")
        closes = {}
        for i in range(10):
            _seed_listing(f"RWTe{i}", "USD", sector="Technology", market_cap=2e10)
            closes[f"RWTe{i}"] = 100 * (1 + _random_returns(100 + i)).cumprod()
        fx = pd.Series(0.8, index=DATES)

        with patch("risk.current_risk.load_daily_close", side_effect=lambda ticker, **_: closes.get(ticker)):
            refresh_sector_volatilities(lambda tickers: base_currency_converter(tickers, lambda pair: fx), BENCHMARK_SYMBOL, 5)

        [row] = _query("SELECT * FROM sector_volatility")
        assert row["multi_day_vol"] != 0.5 and row["multi_day_beta"] == 1.4

    def test_a_holiday_on_one_side_counts_as_a_flat_day_in_the_sector_beta(self):
        _execute("DELETE FROM stock_signals")
        _execute("DELETE FROM sector_volatility")
        bench = 50 * (1 + _random_returns(99)).cumprod()
        closes = {BENCHMARK_SYMBOL: bench.drop(DATES[13::7])}
        for i in range(10):
            _seed_listing(f"RWTe{i}", "USD", sector="Technology", market_cap=2e10)
            closes[f"RWTe{i}"] = (100 * (1 + _random_returns(100 + i)).cumprod()).drop(DATES[10::7])
        fx = pd.Series(0.8, index=DATES)

        with patch("risk.current_risk.load_daily_close", side_effect=lambda ticker, **_: closes[ticker]):
            refresh_sector_volatilities(lambda tickers: base_currency_converter(tickers, lambda pair: fx), BENCHMARK_SYMBOL, 5)

        def five_day(close):
            return np.log(close.reindex(DATES).ffill()).diff(5).dropna().tail(504)

        market = five_day(closes[BENCHMARK_SYMBOL])
        expected = np.median([np.cov(five_day(closes[f"RWTe{i}"]), market)[0, 1] / market.var() for i in range(10)])
        [row] = _query("SELECT * FROM sector_volatility")
        assert row["multi_day_beta"] == pytest.approx(expected)

    def test_migrate_db_adds_the_sector_beta_column_and_keeps_the_stored_volatility(self):
        _execute("DELETE FROM sector_volatility")
        _execute("ALTER TABLE sector_volatility DROP COLUMN multi_day_beta")
        _execute("INSERT INTO sector_volatility VALUES ('Energy', 'GBP', 0.5, 12, '2026-01-01')")
        conn = get_connection()
        try:
            migrate_db(conn, conn.cursor())
            conn.commit()
        finally:
            conn.close()

        [row] = _query("SELECT * FROM sector_volatility")
        assert (row["multi_day_vol"], row["multi_day_beta"]) == (0.5, None)


class TestPrecomputeInTheBaseCurrency:
    def test_figures_are_of_the_converted_series_and_the_cache_keeps_the_native_one(self):
        _seed_listing("RWUSD", "USD")
        _seed_listing("RWGBP", "GBP")
        _seed_listing("RWEUR", "EUR")
        frame = pd.DataFrame({
            "RWUSD": _random_returns(20), "RWGBP": _random_returns(21), "RWEUR": _random_returns(22),
            BENCHMARK_SYMBOL: _random_returns(23, vol=0.008),
        })
        fx = pd.Series(0.8 * np.cumprod(1 + np.random.default_rng(24).normal(0, 0.005, DAYS)), index=DATES)
        computer = XRayRiskComputer()
        with patch.object(computer, "_fetch_returns", return_value=frame), \
             patch("risk.xray_engine.cached_fx_close", side_effect=lambda pair: fx if pair == "USDGBP=X" else None):
            assert computer.compute_and_cache([{"symbol": s} for s in ("RWUSD", "RWGBP", "RWEUR")])

        converted = ((1 + frame["RWUSD"]) * (fx / fx.shift(1)) - 1).dropna()
        five_day = np.log1p(pd.DataFrame({"a": converted, "b": frame[BENCHMARK_SYMBOL]})).rolling(5).sum().dropna()
        risk = {r["ticker"]: r for r in _query("SELECT * FROM xray_risk_cache WHERE ticker LIKE 'RW%'")}
        assert set(risk) == {"RWUSD", "RWGBP"}
        assert risk["RWUSD"]["base_currency"] == "GBP"
        assert risk["RWUSD"]["annualized_vol"] == pytest.approx(converted.tail(252).std() * np.sqrt(252))
        assert risk["RWUSD"]["beta"] == pytest.approx(five_day.cov().iloc[0, 1] / five_day["b"].var())
        cached = _query("SELECT returns_json FROM xray_returns_cache WHERE ticker = 'RWUSD'")[0]
        assert json.loads(cached["returns_json"]) == pytest.approx(frame["RWUSD"].tolist())
        matrix = _query("SELECT * FROM xray_correlation_matrix WHERE benchmark = ?", (BENCHMARK_SYMBOL,))[0]
        assert sorted(json.loads(matrix["tickers_json"])) == ["RWGBP", "RWUSD"] and matrix["base_currency"] == "GBP"
        assert json.loads(matrix["daily_matrix_json"])[0][1] == pytest.approx(converted.tail(252).corr(frame["RWGBP"].tail(252)))
        assert json.loads(matrix["matrix_json"])[0][1] != pytest.approx(json.loads(matrix["daily_matrix_json"])[0][1])

        holdings, total = _book(RWGBP=1, RWEUR=1)
        with patch("risk.xray_engine.load_daily_close", return_value=None):
            series, _, warnings = get_scope_return_series(holdings, total)
        assert series.to_numpy() == pytest.approx(frame["RWGBP"].tail(252).to_numpy())
        assert any("RWEUR" in w and "EURGBP=X" in w for w in warnings)


class TestRowsOfAnotherCurrencyAreMissing:
    @pytest.fixture(params=["USD", None])
    def stale(self, request):
        _execute("DELETE FROM xray_risk_cache")
        _execute("DELETE FROM xray_correlation_matrix")
        _execute(
            "INSERT INTO xray_risk_cache (ticker, benchmark, last_updated, beta, annualized_vol, base_currency) VALUES (?, ?, '2026-06-03', 1.3, 0.2, ?)",
            [(t, BENCHMARK_SYMBOL, request.param) for t in ("RWA", "RWB")],
        )
        _execute(
            "INSERT INTO xray_correlation_matrix (benchmark, last_updated, tickers_json, matrix_json, daily_matrix_json, base_currency) "
            "VALUES (?, '2026-06-03', ?, ?, ?, ?)",
            [(BENCHMARK_SYMBOL, '["RWA", "RWB"]', "[[1, 0.5], [0.5, 1]]", "[[1, 0.5], [0.5, 1]]", request.param)],
        )

    def test_xray_report(self, stale):
        holdings, total = _book(RWA=1, RWB=1)
        with _patched_scope(holdings, total)[0]:
            report = assemble_xray_report("all")
        rm = report["risk_metrics"]
        assert (rm["portfolio_beta"], rm["annualized_vol"], rm["avg_pairwise_correlation"]) == (None, None, None)

    def test_stress_test_betas(self, stale):
        conn = get_connection()
        try:
            assert _get_betas(["RWA", "RWB"], conn) == {}
        finally:
            conn.close()

    def test_monte_carlo_inputs(self, stale):
        assert _load_corr_and_vols() == ({}, {})


class TestReportUsesBothMatrices:
    def test_volatility_reads_the_daily_matrix_and_the_shown_pairs_the_five_day_one(self):
        _execute("DELETE FROM xray_risk_cache")
        _execute(
            "INSERT INTO xray_risk_cache (ticker, benchmark, last_updated, beta, annualized_vol, base_currency) VALUES (?, ?, '2026-06-03', 1.0, 0.2, 'GBP')",
            [(t, BENCHMARK_SYMBOL) for t in ("RWA", "RWB")],
        )
        _execute(
            "INSERT OR REPLACE INTO xray_correlation_matrix (benchmark, last_updated, tickers_json, matrix_json, daily_matrix_json, base_currency) "
            "VALUES (?, '2026-06-03', ?, ?, ?, 'GBP')",
            [(BENCHMARK_SYMBOL, '["RWA", "RWB"]', "[[1, 0.9], [0.9, 1]]", "[[1, 0.1], [0.1, 1]]")],
        )
        holdings, total = _book(RWA=1, RWB=1)
        with _patched_scope(holdings, total)[0]:
            report = assemble_xray_report("all")

        expected = (0.25 * 0.04 * 2 + 2 * 0.25 * 0.04 * 0.1) ** 0.5
        assert report["risk_metrics"]["annualized_vol"] == pytest.approx(expected, abs=1e-4)
        assert sum(h["risk_share"] for h in report["holdings"]) == pytest.approx(1.0, abs=2e-6)
        assert report["yearly_swing"] == pytest.approx(expected * total, abs=0.01)
        assert report["risk_metrics"]["avg_pairwise_correlation"] == pytest.approx(0.9)


class TestTreasuryBillInTheScope:
    def test_a_bill_leaves_the_correlation_and_scales_the_volatility(self):
        _seed_returns({"RWA": _random_returns(50), "RWB": _random_returns(51)})
        shares, _ = _book(RWA=3, RWB=3)
        with_bill, _ = _book(**{"RWA": 3, "RWB": 3, "TBILL-9": 4})

        figures = []
        for holdings in (shares, with_bill):
            inputs, warnings = scope_risk_inputs(holdings)
            assert warnings == []
            weights = risky_weights(holdings)
            figures.append((inputs.weighted_correlation(weights), inputs.volatility(weights)))

        assert figures[1][0] == pytest.approx(figures[0][0])
        assert figures[1][1] == pytest.approx(0.6 * figures[0][1])


# ── Heat Index ───────────────────────────────────────────────────────────────

# (VaR as a fraction of the total, risk-weighted correlation, max drawdown) under the default limits
_GREEN = (0.010, 0.1, -0.01)
_YELLOW = (0.029, 0.6, -0.14)
_RED = (0.035, 0.6, -0.14)
_UNSCORED = (None, 0.1, -0.01)


def _scan(figures, day=datetime.date(2026, 12, 1), config=None, **metrics):
    var, correlation, drawdown = figures
    report = {
        "risk_metrics": {"var_95_1d": None if var is None else var * 10000, "weighted_correlation": correlation,
                         "max_drawdown": drawdown, **metrics},
        "portfolio_total_value": 10000.0, "holdings": [],
    }
    with patch("risk.risk_orchestrator_engine.assemble_xray_report", return_value=report), \
         patch("risk.risk_orchestrator_engine.home_exchange_local_date", return_value=day):
        result = compute_portfolio_heat("all", "All Accounts", config or DEFAULTS)
        persist_heat_index(result)
    return result


def _shown(*scans):
    _execute("DELETE FROM portfolio_heat_index_history")
    start = datetime.date(2026, 12, 1)
    return [_scan(figures, start + datetime.timedelta(days=i))["tier"] for i, figures in enumerate(scans)]


class TestHeatIndexColour:
    @pytest.mark.parametrize("var, tier", [(0.02999, "GREEN"), (0.03, "RED")])
    def test_var_of_3_percent_is_red_whatever_the_score(self, var, tier):
        _execute("DELETE FROM portfolio_heat_index_history")
        result = _scan((var, 0.1, -0.01))
        assert result["phi_score"] < 40
        assert (result["raw_tier"], result["tier"]) == (tier, tier)

    def test_a_hotter_colour_shows_at_once(self):
        assert _shown(_GREEN, _YELLOW, _RED) == ["GREEN", "YELLOW", "RED"]

    def test_a_cooler_colour_shows_after_three_scans(self):
        assert _shown(_RED, _GREEN, _GREEN, _GREEN) == ["RED", "RED", "RED", "GREEN"]

    def test_it_steps_down_to_the_hottest_of_the_three(self):
        assert _shown(_RED, _YELLOW, _GREEN, _GREEN) == ["RED", "RED", "RED", "YELLOW"]

    def test_a_hot_scan_restarts_the_count(self):
        assert _shown(_RED, _GREEN, _GREEN, _RED, _GREEN, _GREEN, _GREEN) == ["RED"] * 6 + ["GREEN"]

    def test_scans_without_a_score_are_skipped(self):
        assert _shown(_RED, _GREEN, _UNSCORED, _GREEN, _GREEN) == ["RED", "RED", None, "RED", "GREEN"]

    def test_the_held_colour_is_stored_beside_the_scans_own_one(self):
        _shown(_RED, _GREEN)
        row = get_portfolio_heat_row("all")
        assert (row["tier"], row["raw_tier"]) == ("RED", "GREEN")
        assert row["breakdown"][0] == "This scan alone would be GREEN; the colour steps down after cooler scans on 3 days in a row"

    def test_a_colour_of_an_earlier_method_is_not_held(self):
        _execute("DELETE FROM portfolio_heat_index_history")
        _execute(
            "INSERT INTO portfolio_heat_index_history (scope, snapshot_date, phi_score, tier, raw_tier, method_version, recorded_at) "
            "VALUES ('all', ?, 90, 'RED', 'RED', ?, '2026-11-01 00:00:00')",
            [("2026-11-28", None), ("2026-11-29", 1)],
        )
        assert _scan(_GREEN)["tier"] == "GREEN"

    def test_saved_limits_without_the_newer_keys_still_work(self):
        old = {"SCHEDULING": {"RISK_ORCHESTRATOR": {"THRESHOLDS": {
            "PHI_YELLOW": 30, "PHI_RED": 75, "VAR_PCT_YELLOW": 2.0, "VAR_PCT_RED": 4.0,
            "MAX_CORR_YELLOW": 0.5, "MAX_CORR_RED": 0.75, "DRAWDOWN_PCT_YELLOW": 5.0, "DRAWDOWN_PCT_RED": 10.0,
        }}}}
        thresholds = _thresholds(old)
        assert (thresholds["PHI_YELLOW"], thresholds["VAR_PCT_INDEX_RED"], thresholds["PORTFOLIO_DRAWDOWN_PCT_RED"]) == (30, 3.0, 20.0)
        _execute("DELETE FROM portfolio_heat_index_history")
        # 29 on VaR + 21 + 21 = 71, against the saved Yellow limit of 30
        assert _scan(_YELLOW, config=old)["phi_score"] == 71.0

    def test_the_stored_breakdown_names_the_holdings_left_out(self):
        _seed_returns({"RWA": _random_returns(30), "RWNEW": _random_returns(31, days=100), BENCHMARK_SYMBOL: _random_returns(32)})
        holdings, total = _book(RWA=3, RWNEW=1)
        with _patched_scope(holdings, total)[0]:
            persist_heat_index(compute_portfolio_heat("all", "All Accounts", DEFAULTS))
        breakdown = get_portfolio_heat_row("all")["breakdown"]
        assert "Left out of recent-volatility VaR for having fewer than 120 recent daily returns: RWNEW" in breakdown


class TestMethodChangeNote:
    def _history(self, *rows):
        _execute("DELETE FROM portfolio_heat_index_history")
        _execute(
            "INSERT INTO portfolio_heat_index_history (scope, snapshot_date, phi_score, tier, method_version, recorded_at) "
            "VALUES ('all', ?, 50, 'YELLOW', ?, '2026-12-01 00:00:00')", rows,
        )

    def _note(self, today):
        with patch("risk.risk_orchestrator_engine.home_exchange_local_date", return_value=today):
            return method_change_note()

    def test_shown_for_30_days_after_the_first_scan_of_the_new_method(self):
        self._history(("2026-11-30", None), ("2026-12-01", 2), ("2026-12-02", 2))
        assert "since 2026-12-01" in self._note(datetime.date(2026, 12, 31))
        assert self._note(datetime.date(2027, 1, 1)) is None

    def test_absent_without_scores_of_an_earlier_method(self):
        self._history(("2026-12-01", 2))
        assert self._note(datetime.date(2026, 12, 2)) is None


# ── Pre-Trade Check ──────────────────────────────────────────────────────────

class TestPreTradeOnOneMatrix:
    def _seed(self, candidate_days=DAYS):
        for ticker in ("RWA", "RWB", "RWC"):
            _execute("INSERT OR REPLACE INTO asset_profiles (ticker, quote_type) VALUES (?, 'EQUITY')", [(ticker,)])
        series = {"RWA": _random_returns(40), "RWB": _random_returns(41), "RWC": _random_returns(42, days=candidate_days),
                  BENCHMARK_SYMBOL: _random_returns(43)}
        _seed_returns(series)
        return series

    def test_size_zero_gives_the_before_figures(self):
        self._seed()
        holdings, total = _book(RWA=6000, RWB=4000)
        xray, orchestrator = _patched_scope(holdings, total)
        with xray, orchestrator:
            heat = compute_portfolio_heat("all", "All Accounts", DEFAULTS)
            result = evaluate_pretrade_check("all", "RWC", 0.0, config=DEFAULTS)
        assert (result["var_pct_of_equity"], result["weighted_correlation"]) == (heat["var_pct_of_equity"], heat["weighted_correlation"])
        assert (result["phi_score"], result["tier"]) == (result["phi_score_before"], result["tier_before"])
        assert result["phi_score"] == heat["phi_score"]

    def test_before_and_after_are_measured_on_the_days_the_candidate_has(self):
        series = self._seed(candidate_days=300)
        holdings, total = _book(RWA=6000, RWB=4000)
        with _patched_scope(holdings, total)[1]:
            what_if = _PreTradeScope("all", "RWC", True, _thresholds(DEFAULTS), {"VAR": 0.4, "CORRELATION": 0.3, "DRAWDOWN": 0.3})
        before, after = what_if.at(0.0, 0.0, 1.0), what_if.at(10000.0, 0.0, 1.0)

        def figure(days, **weights):
            five_day = np.log1p(pd.DataFrame({t: series[t] for t in weights}).tail(days)).rolling(5).sum().dropna()
            w = np.array(list(weights.values()))
            return float(w @ five_day.cov().to_numpy() @ w) / float(w @ five_day.std().to_numpy()) ** 2

        assert before["weighted_correlation"] == pytest.approx(figure(300, RWA=0.6, RWB=0.4), abs=5e-4)
        assert after["weighted_correlation"] == pytest.approx(figure(300, RWA=0.3, RWB=0.2, RWC=0.5), abs=5e-4)
        assert abs(figure(300, RWA=0.6, RWB=0.4) - figure(400, RWA=0.6, RWB=0.4)) > 5e-3
        assert len(what_if.inputs.multi_day) == 296

    @pytest.mark.parametrize("profile", ["ETF", None])
    def test_a_candidate_that_may_be_a_fund_without_sectors_is_named(self, profile):
        _seed_returns({"RWA": _random_returns(44), "RWFUND": _random_returns(45), BENCHMARK_SYMBOL: _random_returns(46)})
        _execute("DELETE FROM asset_profiles WHERE ticker = 'RWFUND'")
        if profile:
            _execute("INSERT INTO asset_profiles (ticker, quote_type) VALUES ('RWFUND', ?)", [(profile,)])
        holdings, total = _book(RWA=1000)
        xray, orchestrator = _patched_scope(holdings, total)
        with xray, orchestrator:
            result = evaluate_pretrade_check("all", "RWFUND", 100.0, config=DEFAULTS)
        assert any(w.startswith("Fund contents unknown for RWFUND") for w in result["data_warnings"])


# ── Schema ───────────────────────────────────────────────────────────────────

_OLD_TABLES = {
    "portfolio_heat_index": (
        "scope TEXT PRIMARY KEY, scope_label TEXT NOT NULL, phi_score REAL, tier TEXT, var_pct_of_equity REAL, var_tier TEXT, "
        "max_correlation REAL, correlation_tier TEXT, drawdown_pct REAL, drawdown_tier TEXT, breakdown_json TEXT, last_updated TEXT NOT NULL",
        {"weighted_correlation", "raw_tier", "fund_contents_unknown", "method_version"},
    ),
    "portfolio_heat_index_history": (
        "scope TEXT NOT NULL, snapshot_date TEXT NOT NULL, phi_score REAL, tier TEXT, var_pct_of_equity REAL, var_tier TEXT, "
        "max_correlation REAL, correlation_tier TEXT, drawdown_pct REAL, drawdown_tier TEXT, recorded_at TEXT NOT NULL, "
        "PRIMARY KEY (scope, snapshot_date)",
        {"weighted_correlation", "raw_tier", "method_version"},
    ),
    "xray_risk_cache": (
        "ticker TEXT NOT NULL, benchmark TEXT NOT NULL, last_updated TEXT NOT NULL, beta REAL, annualized_vol REAL, PRIMARY KEY (ticker, benchmark)",
        {"base_currency"},
    ),
    "xray_correlation_matrix": (
        "benchmark TEXT PRIMARY KEY, last_updated TEXT NOT NULL, tickers_json TEXT NOT NULL, matrix_json TEXT NOT NULL",
        {"daily_matrix_json", "base_currency"},
    ),
    "pretrade_check_log": (
        "id INTEGER PRIMARY KEY AUTOINCREMENT, ticker TEXT NOT NULL, scope TEXT NOT NULL, proposed_value REAL NOT NULL, "
        "verdict TEXT NOT NULL, breached_constraint TEXT, phi_score REAL, var_pct_of_equity REAL, max_correlation REAL, "
        "suggested_reduced_value REAL, created_at TEXT NOT NULL",
        {"weighted_correlation"},
    ),
}


class TestMigration:
    def test_old_tables_gain_the_columns_and_an_old_heat_row_is_not_served(self):
        conn = get_connection()
        try:
            for table, (columns, _) in _OLD_TABLES.items():
                conn.execute(f"DROP TABLE {table}")
                conn.execute(f"CREATE TABLE {table} ({columns})")
            conn.execute(
                "INSERT INTO portfolio_heat_index (scope, scope_label, phi_score, tier, last_updated) "
                "VALUES ('all', 'All Accounts', 80, 'RED', '2026-12-01 00:00:00')"
            )
            conn.commit()
            migrate_db(conn, conn.cursor())
            for table, (_, added) in _OLD_TABLES.items():
                assert added <= {c["name"] for c in conn.execute(f"PRAGMA table_info({table})")}, table
        finally:
            conn.close()
        assert len(_query("SELECT * FROM portfolio_heat_index WHERE scope = 'all'")) == 1
        assert get_portfolio_heat_row("all") is None
