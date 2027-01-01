"""Reverse DCF math helpers in fundamentals_helpers."""
import pytest

from helpers import fundamentals_helpers as fh

DISCOUNT, TERMINAL = 0.09, 0.025


class TestRoundTrip:
    @pytest.mark.parametrize("growth", [-0.30, -0.05, 0.0, 0.08, 0.20, 0.60, 1.2])
    def test_fcf_solver_inverts_forward_value(self, growth):
        market_cap = fh.reverse_dcf_value(100.0, growth, DISCOUNT, TERMINAL)
        solved = fh.solve_implied_growth(market_cap, 100.0, DISCOUNT, TERMINAL)
        assert solved == pytest.approx(growth, abs=1e-4)

    @pytest.mark.parametrize("growth", [-0.20, 0.0, 0.10, 0.70])
    def test_revenue_solver_inverts_forward_value(self, growth):
        market_cap = fh.revenue_dcf_value(1000.0, -0.02, 0.15, growth, DISCOUNT, TERMINAL)
        solved = fh.solve_implied_revenue_growth(market_cap, 1000.0, -0.02, 0.15, DISCOUNT, TERMINAL)
        assert solved == pytest.approx(growth, abs=1e-4)

    def test_value_rises_with_growth(self):
        assert fh.reverse_dcf_value(100, 0.1, DISCOUNT, TERMINAL) > fh.reverse_dcf_value(100, 0.0, DISCOUNT, TERMINAL)


class TestSolverGuards:
    def test_absurdly_large_market_cap_is_out_of_range(self):
        assert fh.solve_implied_growth(1e12, 100.0, DISCOUNT, TERMINAL) is None
        assert fh.solve_implied_revenue_growth(1e12, 1000.0, 0.05, 0.15, DISCOUNT, TERMINAL) is None

    def test_absurdly_small_market_cap_is_out_of_range(self):
        assert fh.solve_implied_growth(1e-3, 100.0, DISCOUNT, TERMINAL) is None
        assert fh.solve_implied_revenue_growth(1e-3, 1000.0, 0.05, 0.15, DISCOUNT, TERMINAL) is None

    def test_spread_guard_blocks_terminal_growth_near_discount_rate(self):
        assert fh.reverse_dcf_spread_ok(0.09, 0.08) is False
        assert fh.reverse_dcf_spread_ok(0.09, 0.0801) is False
        assert fh.reverse_dcf_spread_ok(0.09, 0.025) is True
        assert fh.solve_implied_growth(1500.0, 100.0, 0.09, 0.08) is None
        assert fh.solve_implied_revenue_growth(1500.0, 1000.0, 0.05, 0.15, 0.09, 0.08) is None

    @pytest.mark.parametrize("market_cap,fcf", [(1500.0, 0.0), (1500.0, -5.0), (0.0, 100.0), (-1.0, 100.0)])
    def test_non_positive_inputs_return_none(self, market_cap, fcf):
        assert fh.solve_implied_growth(market_cap, fcf, DISCOUNT, TERMINAL) is None

    @pytest.mark.parametrize("market_cap,revenue,target", [(0.0, 1000.0, 0.1), (1500.0, 0.0, 0.1), (1500.0, 1000.0, 0.0), (1500.0, 1000.0, -0.1)])
    def test_revenue_solver_non_positive_inputs_return_none(self, market_cap, revenue, target):
        assert fh.solve_implied_revenue_growth(market_cap, revenue, 0.02, target, DISCOUNT, TERMINAL) is None


class TestDiscountRate:
    def test_capm(self):
        assert fh.reverse_dcf_discount_rate(0.04, 1.0) == pytest.approx(0.09)

    def test_beta_clamped_low(self):
        assert fh.reverse_dcf_discount_rate(0.05, 0.1) == pytest.approx(0.05 + 0.6 * 0.05)

    def test_beta_clamped_high(self):
        assert fh.reverse_dcf_discount_rate(0.05, 5.0) == pytest.approx(0.05 + 2.0 * 0.05)

    def test_result_floor(self):
        assert fh.reverse_dcf_discount_rate(0.0, 0.6) == 0.065

    def test_result_cap(self):
        assert fh.reverse_dcf_discount_rate(0.10, 2.0) == 0.15

    @pytest.mark.parametrize("rf,beta", [(None, 1.0), (0.04, None), (None, None)])
    def test_none_inputs(self, rf, beta):
        assert fh.reverse_dcf_discount_rate(rf, beta) is None


class TestStatementCagr:
    def test_fewer_than_three_periods(self):
        assert fh.statement_cagr([100.0, 121.0]) is None
        assert fh.statement_cagr([]) is None

    def test_cagr_over_periods_minus_one(self):
        assert fh.statement_cagr([100.0, 110.0, 121.0]) == pytest.approx(0.10)

    @pytest.mark.parametrize("values", [[-5.0, 10.0, 20.0], [0.0, 10.0, 20.0], [10.0, 20.0, -1.0], [10.0, 20.0, 0.0]])
    def test_non_positive_endpoint(self, values):
        assert fh.statement_cagr(values) is None

    def test_none_endpoint(self):
        assert fh.statement_cagr([None, 10.0, 20.0]) is None
        assert fh.statement_cagr([10.0, 20.0, None]) is None

    def test_negative_middle_is_allowed(self):
        assert fh.statement_cagr([100.0, -50.0, 121.0]) == pytest.approx(0.10)


class TestChooseFcfBase:
    def test_ttm_used_when_close_to_normalised(self):
        assert fh.choose_fcf_base(100.0, 1000.0, [0.09, 0.10, 0.11]) == (100.0, "ttm")

    def test_ttm_at_exactly_the_band_edge_is_kept(self):
        assert fh.choose_fcf_base(150.0, 1000.0, [0.1, 0.1, 0.1]) == (150.0, "ttm")

    def test_lumpy_high_ttm_switches_to_normalised(self):
        base, kind = fh.choose_fcf_base(200.0, 1000.0, [0.1, 0.1, 0.1])
        assert kind == "normalised_3y" and base == pytest.approx(100.0)

    def test_lumpy_low_ttm_switches_to_normalised(self):
        base, kind = fh.choose_fcf_base(40.0, 1000.0, [0.1, 0.1, 0.1])
        assert kind == "normalised_3y" and base == pytest.approx(100.0)

    def test_negative_ttm_with_positive_median_is_normalised(self):
        base, kind = fh.choose_fcf_base(-30.0, 1000.0, [-0.05, 0.08, 0.12])
        assert kind == "normalised_3y" and base == pytest.approx(80.0)

    def test_none_ttm_with_statements_is_normalised(self):
        base, kind = fh.choose_fcf_base(None, 1000.0, [0.1, 0.1, 0.1])
        assert kind == "normalised_3y" and base == pytest.approx(100.0)

    def test_uses_last_three_margins_only(self):
        base, _ = fh.choose_fcf_base(None, 1000.0, [0.9, 0.9, 0.05, 0.06, 0.07])
        assert base == pytest.approx(60.0)

    def test_no_statements_positive_ttm_kept(self):
        assert fh.choose_fcf_base(50.0, 1000.0, []) == (50.0, "ttm")

    def test_no_statements_negative_ttm(self):
        assert fh.choose_fcf_base(-50.0, 1000.0, []) == (None, None)

    def test_fewer_than_three_margins_cannot_normalise(self):
        assert fh.choose_fcf_base(-50.0, 1000.0, [0.1, 0.1]) == (None, None)

    def test_negative_median_cannot_normalise(self):
        assert fh.choose_fcf_base(-50.0, 1000.0, [-0.1, -0.05, 0.2]) == (None, None)

    def test_missing_revenue_cannot_normalise(self):
        assert fh.choose_fcf_base(None, None, [0.1, 0.1, 0.1]) == (None, None)
        assert fh.choose_fcf_base(80.0, None, [0.1, 0.1, 0.1]) == (80.0, "ttm")


class TestExpectationVerdict:
    @pytest.mark.parametrize("growth,gap,expected", [
        (None, 0.5, None),
        (-0.01, None, fh.VERDICT_DECLINE),
        (-0.01, 0.5, fh.VERDICT_DECLINE),
        (0.26, None, fh.VERDICT_PERFECTION),
        (0.25, None, fh.VERDICT_STRETCHED),
        (0.12, 0.11, fh.VERDICT_PERFECTION),
        (0.10, 0.10, fh.VERDICT_STRETCHED),
        (0.19, None, fh.VERDICT_STRETCHED),
        (0.18, None, fh.VERDICT_REASONABLE),
        (0.10, 0.06, fh.VERDICT_STRETCHED),
        (0.10, 0.05, fh.VERDICT_REASONABLE),
        (0.025, None, fh.VERDICT_LOW_HURDLE),
        (0.0, None, fh.VERDICT_LOW_HURDLE),
        (0.026, None, fh.VERDICT_REASONABLE),
        (0.10, -0.03, fh.VERDICT_LOW_HURDLE),
        (0.10, -0.0299, fh.VERDICT_REASONABLE),
        (0.10, 0.0, fh.VERDICT_REASONABLE),
        (0.0, 0.30, fh.VERDICT_REASONABLE),
        (0.02, 0.021, fh.VERDICT_REASONABLE),
        (0.05, 0.30, fh.VERDICT_REASONABLE),
        (0.051, 0.30, fh.VERDICT_STRETCHED),
        (0.10, 0.30, fh.VERDICT_STRETCHED),
        (0.101, 0.30, fh.VERDICT_PERFECTION),
        (0.02, 0.02, fh.VERDICT_LOW_HURDLE),
    ])
    def test_tiers(self, growth, gap, expected):
        assert fh.expectation_verdict(growth, gap) == expected

    def test_the_verdict_never_falls_as_the_price_of_a_shrinking_company_rises(self):
        order = [fh.VERDICT_REASONABLE, fh.VERDICT_STRETCHED, fh.VERDICT_PERFECTION]
        tiers = [order.index(fh.expectation_verdict(g / 1000, g / 1000 + 0.20)) for g in range(0, 300)]
        assert tiers == sorted(tiers) and set(tiers) == {0, 1, 2}

    def test_custom_terminal_growth_moves_low_hurdle_edge(self):
        assert fh.expectation_verdict(0.04, None, terminal_growth=0.04) == fh.VERDICT_LOW_HURDLE
        assert fh.expectation_verdict(0.04, None) == fh.VERDICT_REASONABLE

    def test_every_verdict_is_listed(self):
        assert set(fh.REVERSE_DCF_VERDICTS) == {
            fh.VERDICT_DECLINE, fh.VERDICT_LOW_HURDLE, fh.VERDICT_REASONABLE, fh.VERDICT_STRETCHED, fh.VERDICT_PERFECTION,
        }


class TestSensitivity:
    def test_grid_shape_and_centre(self):
        market_cap = fh.reverse_dcf_value(100.0, 0.07, DISCOUNT, TERMINAL)
        grid = fh.reverse_dcf_sensitivity(market_cap, 100.0, DISCOUNT, TERMINAL)
        assert len(grid) == 3 and all(len(r["cells"]) == 3 for r in grid)
        assert [r["discount_rate"] for r in grid] == pytest.approx([DISCOUNT - 0.01, DISCOUNT, DISCOUNT + 0.01])
        assert [c["terminal_growth"] for c in grid[1]["cells"]] == pytest.approx([TERMINAL - 0.005, TERMINAL, TERMINAL + 0.005])
        centre = grid[1]["cells"][1]["growth"]
        assert centre == pytest.approx(fh.solve_implied_growth(market_cap, 100.0, DISCOUNT, TERMINAL))
        assert centre == pytest.approx(0.07, abs=1e-4)

    def test_higher_discount_rate_needs_more_growth(self):
        market_cap = fh.reverse_dcf_value(100.0, 0.07, DISCOUNT, TERMINAL)
        grid = fh.reverse_dcf_sensitivity(market_cap, 100.0, DISCOUNT, TERMINAL)
        assert grid[0]["cells"][1]["growth"] < grid[1]["cells"][1]["growth"] < grid[2]["cells"][1]["growth"]

    def test_unsolvable_cell_is_none(self):
        grid = fh.reverse_dcf_sensitivity(1e12, 100.0, DISCOUNT, TERMINAL)
        assert all(c["growth"] is None for r in grid for c in r["cells"])


class TestLongTermCagr:
    VALUES = [100.0] * 3 + [150.0] * 4 + [200.0] * 3

    def test_ten_years_from_the_three_year_averages(self):
        assert fh.long_term_cagr(self.VALUES) == pytest.approx(2 ** (1 / 7) - 1)

    def test_a_spike_in_an_end_year_moves_it_less_than_the_endpoint_cagr(self):
        spiked = self.VALUES[:-1] + [400.0]
        moved = fh.long_term_cagr(spiked) - fh.long_term_cagr(self.VALUES)
        assert 0 < moved < fh.statement_cagr(spiked) - fh.statement_cagr(self.VALUES)

    def test_seven_years_are_enough_and_six_are_not(self):
        assert fh.long_term_cagr([100.0] * 4 + [200.0] * 3) == pytest.approx(2 ** (1 / 4) - 1)
        assert fh.long_term_cagr([100.0] * 3 + [200.0] * 3) is None

    @pytest.mark.parametrize("values", [
        [-100.0, 50.0, 50.0] + [200.0] * 4, [100.0] * 4 + [-200.0, 100.0, 100.0], [-10.0] * 3 + [200.0] * 4,
    ], ids=["first-zero", "last-zero", "first-negative"])
    def test_a_non_positive_average_gives_none(self, values):
        assert fh.long_term_cagr(values) is None


@pytest.mark.parametrize("growth, long_gap, recent_gap, expected", [
    (-0.01, 0.0, 0.0, fh.READING_DECLINE),
    (0.07, 0.0, 0.0, fh.READING_BOTH),
    (0.07, -0.05, 0.08, fh.READING_RECOVERY),
    (0.07, 0.08, -0.05, fh.READING_SURGE),
    (0.07, 0.08, 0.08, fh.READING_NEITHER),
    (0.01, 0.07, 0.04, fh.READING_RECOVERY),
    (0.05, 0.07, 0.30, fh.READING_RECOVERY),
    (0.051, 0.07, 0.30, fh.READING_NEITHER),
    (0.04, 0.0, 0.30, fh.READING_RECOVERY),
    (0.01, 0.07, 0.01, fh.READING_SURGE),
    (0.20, -0.05, -0.05, fh.READING_NEITHER),
    (None, 0.0, 0.0, None),
    (0.07, None, 0.0, None),
    (0.07, 0.0, None, None),
])
def test_horizon_reading(growth, long_gap, recent_gap, expected):
    assert fh.horizon_reading(growth, long_gap, recent_gap) == expected
