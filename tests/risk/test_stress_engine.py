"""
Covers:
 - _sector_mix           : a holding's sector weights, summing to 1
 - _get_betas            : DB look-up via xray_risk_cache
 - run_stress_test       : guard paths, core calculation, custom scenario, data warnings
"""

import pytest
from unittest.mock import patch

from db import database as _db_module
from risk.stress_engine import SCENARIOS, _crash_growth, _get_betas, _sector_mix, run_stress_test

pytestmark = [pytest.mark.stress, pytest.mark.restore_tables("sector_volatility", "xray_risk_cache")]


# ──────────────────────────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────────────────────────

def _make_holding(symbol: str, value: float, sectors=None, name: str = "Co", weight: float = 0.1):
    return {
        "symbol": symbol,
        "name": name,
        "value": value,
        "weight": weight,
        "sectors": sectors or [],
        "asset_class": "Equity",
        "asset_sub_class": "",
    }


def _seed_beta(ticker: str, beta: float) -> None:
    conn = _db_module.get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO xray_risk_cache "
            "(ticker, benchmark, last_updated, beta, annualized_vol, base_currency) VALUES (?, 'SPY', '2026-01-01', ?, 0.2, 'GBP')",
            (ticker, beta),
        )
        conn.commit()
    finally:
        conn.close()


def _clear_betas() -> None:
    conn = _db_module.get_connection()
    try:
        conn.execute("DELETE FROM xray_risk_cache")
        conn.execute("DELETE FROM sector_volatility")
        conn.commit()
    finally:
        conn.close()


_SECTOR_BETAS = {
    "Technology": 1.6, "Financial Services": 0.85, "Communication Services": 0.6, "Consumer Cyclical": 0.6, "Consumer Defensive": 0.1,
    "Healthcare": 0.4, "Industrials": 0.9, "Basic Materials": 0.7, "Energy": 0.75, "Utilities": 0.25, "Real Estate": 0.35,
}
_WORLD_FUND = [
    ("Technology", 0.26), ("Financial Services", 0.17), ("Industrials", 0.11), ("Consumer Cyclical", 0.10), ("Healthcare", 0.10),
    ("Communication Services", 0.08), ("Consumer Defensive", 0.06), ("Energy", 0.04), ("Basic Materials", 0.03), ("Utilities", 0.03), ("Real Estate", 0.02),
]


def _seed_sector_betas(betas=None) -> None:
    conn = _db_module.get_connection()
    try:
        conn.executemany(
            "INSERT OR REPLACE INTO sector_volatility (sector, base_currency, multi_day_vol, shares, last_updated, multi_day_beta) VALUES (?, 'GBP', 0.03, 20, '2026-01-01', ?)",
            list((_SECTOR_BETAS if betas is None else betas).items()),
        )
        conn.commit()
    finally:
        conn.close()


def _in(*sectors):
    return [{"name": name, "weight": weight} for name, weight in sectors]


# ──────────────────────────────────────────────────────────────────────────────
# 1. _sector_mix and the scenario data
# ──────────────────────────────────────────────────────────────────────────────

class TestSectorMix:

    @pytest.mark.parametrize("sectors, expected", [
        ([], [("Unknown", 1)]),
        (None, [("Unknown", 1)]),
        ([{"weight": 1.0}], [("Unknown", 1.0)]),
        (_in(("Technology", 0.75)), [("Technology", 0.75), ("Unknown", 0.25)]),
        (_in(("Technology", 1.5), ("Energy", 0.5)), [("Technology", 0.75), ("Energy", 0.25)]),
        (_in(("Technology", 1.0), ("Energy", None)), [("Technology", 1.0)]),
    ])
    def test_weights_sum_to_one(self, sectors, expected):
        assert _sector_mix({"sectors": sectors}) == expected


@pytest.mark.parametrize("scenario_id", [s for s in SCENARIOS if s != "custom"])
def test_every_sector_return_has_a_source_and_dates(scenario_id):
    scenario = SCENARIOS[scenario_id]
    assert scenario["start_date"] < scenario["end_date"]
    assert set(scenario["sector_returns"]) <= set(_SECTOR_BETAS)
    assert all(r["fund"] and r["return"] > -1 for r in scenario["sector_returns"].values())


# ──────────────────────────────────────────────────────────────────────────────
# 2. _get_betas
# ──────────────────────────────────────────────────────────────────────────────

class TestGetBetas:

    def setup_method(self):
        _clear_betas()

    def test_empty_tickers_returns_empty_dict(self):
        conn = _db_module.get_connection()
        try:
            assert _get_betas([], conn) == {}
        finally:
            conn.close()

    def test_returns_correct_beta_for_known_ticker(self):
        _seed_beta("AAPL", 1.25)
        conn = _db_module.get_connection()
        try:
            result = _get_betas(["AAPL"], conn)
            assert result["AAPL"] == pytest.approx(1.25, abs=0.001)
        finally:
            conn.close()

    def test_unknown_ticker_absent_from_result(self):
        conn = _db_module.get_connection()
        try:
            result = _get_betas(["UNKNOWN"], conn)
            assert "UNKNOWN" not in result
        finally:
            conn.close()

    def test_multiple_tickers_resolved(self):
        _seed_beta("MSFT", 0.9)
        _seed_beta("TSLA", 2.1)
        conn = _db_module.get_connection()
        try:
            result = _get_betas(["MSFT", "TSLA"], conn)
            assert result["MSFT"] == pytest.approx(0.9, abs=0.001)
            assert result["TSLA"] == pytest.approx(2.1, abs=0.001)
        finally:
            conn.close()


# ──────────────────────────────────────────────────────────────────────────────
# 3. run_stress_test — guard paths
# ──────────────────────────────────────────────────────────────────────────────

_CONFIG = {
    "GHOSTFOLIO_ACCOUNTS": {"active": ["acc1"]},
    "BASE_CURRENCY": "GBP",
}


class TestRunStressTestGuards:

    def test_unknown_scenario_raises_value_error(self):
        with pytest.raises(ValueError, match="Unknown scenario"):
            run_stress_test("all", "nonexistent_scenario")

    def test_custom_scenario_without_drop_raises_value_error(self):
        with pytest.raises(ValueError, match="custom_drop"):
            run_stress_test("all", "custom")

    def test_propagates_runtime_error_from_resolve_scope_holdings(self):
        # run_stress_test no longer resolves accounts itself — it delegates entirely to
        # xray_engine.resolve_scope_holdings (shared with Monte Carlo), so any RuntimeError
        # from that resolver (empty scope, Ghostfolio down, etc.) must propagate unchanged.
        with patch("risk.stress_engine.load_config", return_value=_CONFIG), \
             patch("risk.stress_engine.resolve_scope_holdings", side_effect=RuntimeError("No holdings found for this scope.")):
            with pytest.raises(RuntimeError, match="No holdings found"):
                run_stress_test("all", "covid_2020")


# ──────────────────────────────────────────────────────────────────────────────
# 4. run_stress_test — core calculation
# ──────────────────────────────────────────────────────────────────────────────

class TestRunStressTestCalculation:

    def setup_method(self):
        _clear_betas()

    def _run(self, holdings, total_value=10_000.0, scenario="covid_2020", custom_drop=None):
        with patch("risk.stress_engine.load_config", return_value=_CONFIG), \
             patch("risk.stress_engine.resolve_scope_holdings", return_value=(holdings, total_value)):
            return run_stress_test("all", scenario, custom_drop=custom_drop)

    def test_result_has_required_keys(self):
        h = [_make_holding("AAPL", 10_000.0, sectors=[{"name": "Technology", "weight": 1.0}])]
        result = self._run(h)
        for key in ("scenario", "holdings", "sector_impact", "estimated_loss",
                    "estimated_loss_pct", "portfolio_value", "data_warnings", "generated_at"):
            assert key in result, f"Missing key: {key}"

    def _drop(self, beta, *sectors, scenario="gfc_2008"):
        _seed_beta("X", beta)
        return self._run([_make_holding("X", 1000.0, sectors=_in(*sectors))], scenario=scenario)["holdings"][0]["estimated_drop_pct"]

    def test_a_share_with_its_sectors_beta_falls_as_the_sector_did(self):
        _seed_sector_betas()
        assert self._drop(1.6, ("Technology", 1.0)) == pytest.approx(-52.19)

    def test_a_beta_above_the_sectors_adds_to_the_loss(self):
        # 1 - 0.4781 x 0.4322^0.4 = 65.8%
        _seed_sector_betas()
        assert self._drop(2.0, ("Technology", 1.0)) == pytest.approx(-65.8, abs=0.1)

    def test_a_calm_share_of_a_volatile_sector_does_not_look_safe(self):
        # The sector's fall and its beta gap alone would give about -6%; its beta alone gives 1 - 0.4322^0.8.
        _seed_sector_betas()
        assert self._drop(0.8, ("Technology", 1.0)) == pytest.approx((0.4322 ** 0.8 - 1) * 100, abs=0.01)

    def test_a_share_of_a_calm_sector_does_not_fall_more_than_both_its_sector_and_its_beta_say(self):
        # The sector fell 30.6%; the beta gap alone would make it about -54%, beta alone gives 1 - 0.4322^0.6.
        _seed_sector_betas()
        assert self._drop(0.6, ("Consumer Defensive", 1.0)) == pytest.approx((0.4322 ** 0.6 - 1) * 100, abs=0.01)

    def test_a_sector_that_rose_keeps_its_gain(self):
        _seed_sector_betas()
        assert self._drop(0.75, ("Energy", 1.0), scenario="inflation_2022") == pytest.approx(40.02)
        assert self._drop(0.2, ("Energy", 1.0), scenario="inflation_2022") == pytest.approx(40.02)

    @pytest.mark.parametrize("scenario_id", [s for s in SCENARIOS if s != "custom"])
    def test_a_world_fund_with_beta_one_lands_near_the_market(self, scenario_id):
        _seed_sector_betas()
        assert self._drop(1.0, *_WORLD_FUND, scenario=scenario_id) == pytest.approx(SCENARIOS[scenario_id]["market_drop"] * 100, abs=5)

    @pytest.mark.parametrize("scenario_id", [s for s in SCENARIOS if s != "custom"])
    @pytest.mark.parametrize("beta", [-2.0, 0.0, 1.0, 6.0])
    def test_no_loss_passes_100_percent_and_every_estimate_stays_between_its_limits(self, scenario_id, beta):
        market = SCENARIOS[scenario_id]["market_drop"]
        for name, r in SCENARIOS[scenario_id]["sector_returns"].items():
            growth = _crash_growth(1 + r["return"], _SECTOR_BETAS[name], beta, market)
            limits = sorted((1 + r["return"], (1 + market) ** beta))
            assert growth > 0 and limits[0] <= growth <= limits[1]

    def test_a_holding_without_sector_data_falls_by_its_beta_alone(self):
        _seed_sector_betas()
        assert self._drop(0.5) == pytest.approx((0.4322 ** 0.5 - 1) * 100, abs=0.01)

    def test_a_sector_no_fund_tracked_falls_by_its_beta_alone_and_is_named(self):
        _seed_sector_betas()
        _seed_beta("X", 1.2)
        result = self._run([_make_holding("X", 1000.0, sectors=_in(("Communication Services", 1.0)))], scenario="dotcom_2000")
        assert result["holdings"][0]["estimated_drop_pct"] == pytest.approx((0.5085 ** 1.2 - 1) * 100, abs=0.01)
        assert result["holdings"][0]["sector_drop_pct"] is None
        [warning] = result["data_warnings"]
        assert "Communication Services" in warning

    def test_before_sector_betas_are_measured_holdings_fall_by_their_beta_alone_and_a_warning_says_so(self):
        _seed_beta("X", 1.0)
        result = self._run([_make_holding("X", 1000.0, sectors=_in(("Technology", 1.0)))], scenario="gfc_2008")
        assert result["holdings"][0]["estimated_drop_pct"] == pytest.approx(-56.78)
        [warning] = result["data_warnings"]
        assert "No measured sector beta" in warning and "Technology" in warning

    def test_a_holding_without_a_beta_falls_as_its_sector_did_and_is_named(self):
        _seed_sector_betas()
        result = self._run([_make_holding("NOBETA", 1000.0, sectors=_in(("Technology", 1.0)))], scenario="gfc_2008")
        row = result["holdings"][0]
        assert row["beta"] is None and row["estimated_drop_pct"] == pytest.approx(-52.19)
        [warning] = result["data_warnings"]
        assert "NOBETA" in warning

    def test_a_holding_without_beta_and_sector_falls_as_the_market_did(self):
        _seed_sector_betas()
        assert self._run([_make_holding("NOBETA", 1000.0)], scenario="gfc_2008")["holdings"][0]["estimated_drop_pct"] == pytest.approx(-56.78)

    @pytest.mark.parametrize("drop", [-1.0, -1.5])
    def test_a_custom_drop_of_100_percent_or_more_is_refused(self, drop):
        with pytest.raises(ValueError, match="above -1"):
            self._run([_make_holding("X", 1000.0)], scenario="custom", custom_drop=drop)

    def test_sector_impact_splits_a_fund_and_adds_up_to_the_loss(self):
        _seed_sector_betas()
        _seed_beta("FUND", 1.0)
        _seed_beta("SHARE", 0.8)
        result = self._run([
            _make_holding("FUND", 6000.0, sectors=_in(("Technology", 0.5), ("Energy", 0.3)), weight=0.6),
            _make_holding("SHARE", 4000.0, sectors=_in(("Technology", 1.0)), weight=0.4),
        ])
        impact = {s["sector"]: s for s in result["sector_impact"]}
        assert {name: s["weight"] for name, s in impact.items()} == pytest.approx({"Technology": 0.7, "Energy": 0.18, "Unknown": 0.12})
        assert sum(s["estimated_loss"] for s in impact.values()) == pytest.approx(result["estimated_loss"], abs=0.05)
        assert next(r for r in result["holdings"] if r["symbol"] == "FUND")["sector_weight"] == 0.5

    def test_a_treasury_bill_loses_nothing_and_needs_no_beta(self):
        result = self._run([_make_holding("TBILL-7", 10_000.0)], scenario="gfc_2008")
        assert result["estimated_loss"] == 0 and result["holdings"][0]["beta"] == 0.0
        assert str(result["holdings"][0]["estimated_drop_pct"]) == "0.0"
        assert result["data_warnings"] == []

    def test_estimated_loss_is_sum_of_holding_losses(self):
        _seed_beta("A", 1.0)
        _seed_beta("B", 1.0)
        h = [
            _make_holding("A", 6000.0, sectors=[{"name": "Healthcare", "weight": 1.0}]),
            _make_holding("B", 4000.0, sectors=[{"name": "Healthcare", "weight": 1.0}]),
        ]
        result = self._run(h, total_value=10_000.0)
        total = sum(r["estimated_loss"] for r in result["holdings"])
        assert result["estimated_loss"] == pytest.approx(total, abs=0.01)

    def test_custom_scenario_uses_provided_drop(self):
        _seed_beta("AAPL", 1.0)
        h = [_make_holding("AAPL", 1000.0)]
        result = self._run(h, scenario="custom", custom_drop=-0.20)
        # A custom drop uses beta alone
        row = result["holdings"][0]
        assert row["estimated_drop_pct"] == pytest.approx(-20.0, abs=0.1)
        assert row["sector_drop_pct"] is None and result["sector_return_source"] is None

    def test_custom_scenario_name_includes_percentage(self):
        h = [_make_holding("AAPL", 1000.0)]
        result = self._run(h, scenario="custom", custom_drop=-0.30)
        assert "-30.0%" in result["scenario"]["name"]

    def test_account_id_passed_through_to_resolve_scope_holdings(self):
        h = [_make_holding("AAPL", 1000.0)]
        with patch("risk.stress_engine.load_config", return_value=_CONFIG), \
             patch("risk.stress_engine.resolve_scope_holdings", return_value=(h, 1000.0)) as mock_resolve:
            run_stress_test("acct:5", "gfc_2008")
        mock_resolve.assert_called_once_with("acct:5")

    def test_sector_impact_groups_by_sector(self):
        _seed_beta("A", 1.0)
        _seed_beta("B", 1.0)
        h = [
            _make_holding("A", 5000.0, sectors=[{"name": "Technology", "weight": 1.0}], weight=0.5),
            _make_holding("B", 5000.0, sectors=[{"name": "Technology", "weight": 1.0}], weight=0.5),
        ]
        result = self._run(h)
        sectors = [s["sector"] for s in result["sector_impact"]]
        assert sectors.count("Technology") == 1

    def test_holdings_sorted_ascending_by_estimated_loss(self):
        _seed_beta("A", 1.0)
        _seed_beta("B", 0.5)
        h = [
            _make_holding("A", 5000.0, sectors=[{"name": "Energy", "weight": 1.0}], weight=0.5),
            _make_holding("B", 5000.0, sectors=[{"name": "Consumer Defensive", "weight": 1.0}], weight=0.5),
        ]
        result = self._run(h)
        losses = [r["estimated_loss"] for r in result["holdings"]]
        assert losses == sorted(losses)
