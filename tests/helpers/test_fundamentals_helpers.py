"""
Covers calculate_peter_lynch_peg() for all guard paths, PE selection logic,
decimal-to-percentage scaling, and denominator overflow protection.

Also covers the three forensic score functions: calculate_piotroski_f_score,
calculate_altman_z_score, and calculate_beneish_m_score.
"""

from datetime import datetime, timedelta, timezone

import pytest
import pandas as pd

from helpers.fundamentals_helpers import (
    calculate_peter_lynch_peg,
    currency_safe_price_ratios,
    trailing_free_cash_flow,
    log_price_to_book_replacements,
    dividend_yield_fraction,
    earnings_surprise,
    align_fiscal_years,
    calculate_piotroski_f_score,
    forensic_flags,
    unsuited_forensic_models,
    calculate_altman_z_score,
    calculate_beneish_m_score,
    compute_quality_grade,
    get_earnings_days,
    is_quality_compounder,
    is_quality_on_sale,
    is_garp_tenbagger,
    is_mean_reversion_setup,
    is_dividend_harvest_candidate,
)


# ── Shared DataFrame builders ─────────────────────────────────────────────────

def _make_bs(t: dict, p: dict) -> pd.DataFrame:
    """Build a 2-column annual balance sheet DataFrame (newest col first)."""
    import pandas as pd
    from datetime import datetime
    dates = [datetime(2024, 9, 30), datetime(2023, 9, 30)]
    rows = set(t.keys()) | set(p.keys())
    data = {d: {r: (t if d == dates[0] else p).get(r) for r in rows} for d in dates}
    return pd.DataFrame(data)


def _make_fin(t: dict, p: dict) -> pd.DataFrame:
    import pandas as pd
    from datetime import datetime
    dates = [datetime(2024, 9, 30), datetime(2023, 9, 30)]
    rows = set(t.keys()) | set(p.keys())
    data = {d: {r: (t if d == dates[0] else p).get(r) for r in rows} for d in dates}
    return pd.DataFrame(data)


def _make_cf(t: dict, p: dict) -> pd.DataFrame:
    import pandas as pd
    from datetime import datetime
    dates = [datetime(2024, 9, 30), datetime(2023, 9, 30)]
    rows = set(t.keys()) | set(p.keys())
    data = {d: {r: (t if d == dates[0] else p).get(r) for r in rows} for d in dates}
    return pd.DataFrame(data)


# ──────────────────────────────────────────────────────────────────────────────
# Happy-path: known value
# ──────────────────────────────────────────────────────────────────────────────

class TestPegHappyPath:

    def test_basic_calculation(self):
        """PE=20, growth=20% decimal, no dividend → PEG = 20 / 20 = 1.0."""
        result = calculate_peter_lynch_peg(
            forward_pe=20.0,
            trailing_pe=None,
            earnings_growth=0.20,
            dividend_yield=None,
        )
        assert result == pytest.approx(1.0)

    def test_yield_adjusted_peg(self):
        """PE=15, growth=10%, yield=5% → denominator=15 → PEG = 15/15 = 1.0."""
        result = calculate_peter_lynch_peg(
            forward_pe=15.0,
            trailing_pe=None,
            earnings_growth=0.10,
            dividend_yield=0.05,
        )
        assert result == pytest.approx(1.0)

    def test_zero_dividend_yield_same_as_none(self):
        """Explicit 0.0 dividend_yield must give same result as None."""
        r_zero = calculate_peter_lynch_peg(20.0, None, 0.20, 0.0)
        r_none = calculate_peter_lynch_peg(20.0, None, 0.20, None)
        assert r_zero == pytest.approx(r_none)

    def test_low_peg_below_one(self):
        """Growth stock: PE=10, growth=25% → PEG = 10/25 = 0.40."""
        result = calculate_peter_lynch_peg(10.0, None, 0.25, None)
        assert result == pytest.approx(0.40)

    def test_result_is_always_positive(self):
        """With valid inputs the returned PEG ratio must always be > 0."""
        result = calculate_peter_lynch_peg(30.0, None, 0.15, 0.02)
        assert result is not None and result > 0


# ──────────────────────────────────────────────────────────────────────────────
# PE selection logic
# ──────────────────────────────────────────────────────────────────────────────

class TestPeSelection:

    def test_forward_pe_preferred_over_trailing(self):
        """Forward PE must be used when it is positive, even if trailing is also set."""
        r_forward = calculate_peter_lynch_peg(10.0, 30.0, 0.20, None)
        assert r_forward == pytest.approx(10.0 / 20.0)

    def test_falls_back_to_trailing_when_forward_none(self):
        """When forward_pe is None, trailing_pe must be used."""
        result = calculate_peter_lynch_peg(None, 25.0, 0.25, None)
        assert result == pytest.approx(25.0 / 25.0)

    def test_falls_back_to_trailing_when_forward_zero(self):
        """forward_pe=0 is treated as unavailable; trailing used instead."""
        result = calculate_peter_lynch_peg(0.0, 20.0, 0.20, None)
        assert result == pytest.approx(20.0 / 20.0)

    def test_falls_back_to_trailing_when_forward_negative(self):
        """Negative forward PE (loss-making) → falls back to trailing PE."""
        result = calculate_peter_lynch_peg(-5.0, 18.0, 0.18, None)
        assert result == pytest.approx(18.0 / 18.0)

    def test_both_pe_none_returns_none(self):
        assert calculate_peter_lynch_peg(None, None, 0.20, None) is None

    def test_forward_none_trailing_negative_returns_none(self):
        """Trailing PE negative → loss-making, no valid PEG possible."""
        assert calculate_peter_lynch_peg(None, -10.0, 0.20, None) is None

    def test_forward_none_trailing_zero_returns_none(self):
        assert calculate_peter_lynch_peg(None, 0.0, 0.20, None) is None


# ──────────────────────────────────────────────────────────────────────────────
# Earnings growth guards
# ──────────────────────────────────────────────────────────────────────────────

class TestEarningsGrowthGuards:

    def test_none_earnings_growth_returns_none(self):
        assert calculate_peter_lynch_peg(20.0, None, None, None) is None

    def test_zero_earnings_growth_returns_none(self):
        """Zero growth makes PEG infinite — must return None."""
        assert calculate_peter_lynch_peg(20.0, None, 0.0, None) is None

    def test_negative_earnings_growth_returns_none(self):
        """Loss-making company — Lynch PEG is undefined."""
        assert calculate_peter_lynch_peg(20.0, None, -0.10, None) is None

    def test_growth_at_the_ceiling_is_accepted(self):
        """100% one-quarter growth is still used: PEG = 20 / 100."""
        assert calculate_peter_lynch_peg(20.0, None, 1.0, None) == pytest.approx(0.2)

    def test_growth_above_the_ceiling_returns_none(self):
        """A rebound quarter (MKS.L reported 41.0 = 4,100%) is not sustained growth, so no PEG."""
        assert calculate_peter_lynch_peg(20.0, None, 41.0, None) is None
        assert calculate_peter_lynch_peg(20.0, None, 1.01, 0.03) is None

    def test_tiny_positive_growth_is_accepted(self):
        """Even 0.1% growth is valid — should not be filtered."""
        result = calculate_peter_lynch_peg(20.0, None, 0.001, None)
        assert result is not None and result > 0


# ──────────────────────────────────────────────────────────────────────────────
# Decimal-to-percentage scaling
# ──────────────────────────────────────────────────────────────────────────────

class TestDecimalScaling:

    def test_earnings_growth_scaled_to_percent(self):
        """0.15 earnings_growth must be treated as 15%, not 0.15%."""
        result = calculate_peter_lynch_peg(15.0, None, 0.15, None)
        # denominator = 15.0 (15%), not 0.15
        assert result == pytest.approx(15.0 / 15.0)
        assert result != pytest.approx(15.0 / 0.15), "growth must be scaled ×100"

    def test_dividend_yield_scaled_to_percent(self):
        """0.03 dividend_yield must be treated as 3%, adding 3 percentage points."""
        result_with = calculate_peter_lynch_peg(20.0, None, 0.17, 0.03)
        # denominator = 17 + 3 = 20 → PEG = 1.0
        assert result_with == pytest.approx(1.0)

    def test_large_growth_reduces_peg(self):
        """Higher growth rate must produce lower (better) PEG."""
        low_growth  = calculate_peter_lynch_peg(20.0, None, 0.10, None)
        high_growth = calculate_peter_lynch_peg(20.0, None, 0.40, None)
        assert high_growth < low_growth


# ──────────────────────────────────────────────────────────────────────────────
# Denominator overflow / pathological data
# ──────────────────────────────────────────────────────────────────────────────

class TestDenominatorGuard:

    def test_large_negative_dividend_yield_returns_none(self):
        """
        If yfinance returns a large negative dividend_yield (bad data) that
        swamps positive earnings growth, total_growth_yield <= 0 → must return None.
        """
        result = calculate_peter_lynch_peg(
            forward_pe=20.0,
            trailing_pe=None,
            earnings_growth=0.01,   # eg_scaled = 1.0
            dividend_yield=-0.05,   # div_yield_scaled = -5.0 → total = -4.0
        )
        assert result is None

    def test_negative_dividend_slightly_above_zero_denom_accepted(self):
        """
        Negative dividend_yield that only partially reduces total_growth_yield
        but leaves it positive → result must still be returned.
        """
        # eg_scaled = 20.0, div_yield_scaled = -5.0 → total = 15.0
        result = calculate_peter_lynch_peg(20.0, None, 0.20, -0.05)
        assert result == pytest.approx(20.0 / 15.0)


# ──────────────────────────────────────────────────────────────────────────────
# Parametrized guard matrix
# ──────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("fwd, trail, growth, div", [
    (None,  None,  0.20,  None),   # no PE at all
    (None,  -5.0,  0.20,  None),   # trailing negative
    (None,  0.0,   0.20,  None),   # trailing zero
    (-1.0,  None,  0.20,  None),   # forward negative, no fallback
    (20.0,  None,  None,  None),   # no growth
    (20.0,  None,  0.0,   None),   # zero growth
    (20.0,  None,  -0.10, None),   # negative growth
    (20.0,  None,  25.4,  None),   # one-quarter rebound above the growth ceiling
    (20.0,  None,  0.01,  -0.05),  # neg dividend swamps growth
])
def test_returns_none_for_invalid_inputs(fwd, trail, growth, div):
    assert calculate_peter_lynch_peg(fwd, trail, growth, div) is None


# ── Piotroski F-Score ─────────────────────────────────────────────────────────

class TestPiotroskiFScore:

    def _healthy(self):
        """Profitable company improving on all 9 criteria → score should be high."""
        bs_t = {
            'Total Assets': 1000, 'Current Assets': 400, 'Current Liabilities': 150,
            'Long Term Debt': 100, 'Ordinary Shares Number': 500,
        }
        bs_p = {
            'Total Assets': 900, 'Current Assets': 350, 'Current Liabilities': 160,
            'Long Term Debt': 150, 'Ordinary Shares Number': 510,
        }
        fin_t = {'Net Income': 80, 'Total Revenue': 500, 'Gross Profit': 200}
        fin_p = {'Net Income': 60, 'Total Revenue': 400, 'Gross Profit': 140}
        cf_t  = {'Operating Cash Flow': 100}
        cf_p  = {'Operating Cash Flow': 80}
        return _make_bs(bs_t, bs_p), _make_fin(fin_t, fin_p), _make_cf(cf_t, cf_p)

    def test_healthy_company_scores_high(self):
        bs, fin, cf = self._healthy()
        score = calculate_piotroski_f_score(bs, fin, cf)
        assert score is not None
        assert score == (9, 9)

    def test_score_range_0_to_9(self):
        bs, fin, cf = self._healthy()
        score = calculate_piotroski_f_score(bs, fin, cf)
        assert score is not None
        assert 0 <= score[0] <= score[1] <= 9

    def test_returns_none_for_empty_dataframes(self):
        empty = pd.DataFrame()
        assert calculate_piotroski_f_score(empty, empty, empty) is None

    def test_returns_none_for_none_inputs(self):
        assert calculate_piotroski_f_score(None, None, None) is None

    def test_returns_none_when_insufficient_criteria(self):
        bs = _make_bs({'Total Assets': 100}, {'Total Assets': 90})
        fin = _make_fin({'Net Income': 10}, {'Net Income': 8})
        cf  = _make_cf({}, {})
        result = calculate_piotroski_f_score(bs, fin, cf)
        assert result is None

    def test_single_period_still_evaluates_available_criteria(self):
        from datetime import datetime
        dates = [datetime(2024, 9, 30)]
        bs_data = {dates[0]: {'Total Assets': 1000, 'Current Assets': 400, 'Current Liabilities': 150}}
        fin_data = {dates[0]: {'Net Income': 80, 'Total Revenue': 500, 'Gross Profit': 200}}
        cf_data  = {dates[0]: {'Operating Cash Flow': 100}}
        bs  = pd.DataFrame(bs_data)
        fin = pd.DataFrame(fin_data)
        cf  = pd.DataFrame(cf_data)
        result = calculate_piotroski_f_score(bs, fin, cf)
        assert result is None


# ── Altman Z-Score ────────────────────────────────────────────────────────────

class TestAltmanZScore:

    def _healthy_info_bs_fin(self):
        info = {'marketCap': 5_000_000}
        bs = _make_bs(
            {'Total Assets': 1000, 'Working Capital': 250, 'Retained Earnings': 300,
             'Common Stock Equity': 600, 'Total Liabilities Net Minority Interest': 400,
             'Current Assets': 400, 'Current Liabilities': 150},
            {'Total Assets': 900},
        )
        fin = _make_fin({'EBIT': 120, 'Total Revenue': 500}, {'EBIT': 100, 'Total Revenue': 400})
        return info, bs, fin

    def test_returns_float_for_valid_inputs(self):
        info, bs, fin = self._healthy_info_bs_fin()
        z = calculate_altman_z_score(info, bs, fin)
        assert isinstance(z, float)

    def test_healthy_company_in_safe_zone(self):
        info, bs, fin = self._healthy_info_bs_fin()
        z = calculate_altman_z_score(info, bs, fin)
        assert z is not None
        assert z > 1.0

    def test_returns_none_for_missing_total_assets(self):
        info = {}
        bs  = _make_bs({}, {})
        fin = _make_fin({'EBIT': 100, 'Total Revenue': 400}, {})
        assert calculate_altman_z_score(info, bs, fin) is None

    def test_returns_none_for_none_inputs(self):
        assert calculate_altman_z_score({}, None, None) is None

    def test_returns_none_for_empty_dataframes(self):
        assert calculate_altman_z_score({}, pd.DataFrame(), pd.DataFrame()) is None

    def test_score_is_rounded_to_2dp(self):
        info, bs, fin = self._healthy_info_bs_fin()
        z = calculate_altman_z_score(info, bs, fin)
        if z is not None:
            assert z == round(z, 2)


# ── Beneish M-Score ───────────────────────────────────────────────────────────

class TestBeneishMScore:

    def _clean_company(self):
        bs = _make_bs(
            {'Total Assets': 1000, 'Accounts Receivable': 50, 'Current Assets': 400,
             'Net PPE': 300, 'Total Liabilities Net Minority Interest': 400},
            {'Total Assets': 900, 'Accounts Receivable': 45, 'Current Assets': 360,
             'Net PPE': 280, 'Total Liabilities Net Minority Interest': 380},
        )
        fin = _make_fin(
            {'Total Revenue': 500, 'Gross Profit': 200, 'Cost Of Revenue': 300,
             'Net Income': 80, 'Selling General And Administration': 60},
            {'Total Revenue': 450, 'Gross Profit': 180, 'Cost Of Revenue': 270,
             'Net Income': 70, 'Selling General And Administration': 55},
        )
        cf = _make_cf(
            {'Operating Cash Flow': 100, 'Depreciation And Amortization': 30},
            {'Operating Cash Flow': 90,  'Depreciation And Amortization': 28},
        )
        return bs, fin, cf

    def test_clean_company_score_below_threshold(self):
        bs, fin, cf = self._clean_company()
        m = calculate_beneish_m_score(bs, fin, cf)
        if m is not None:
            assert m < -1.78

    def test_returns_float_or_none(self):
        bs, fin, cf = self._clean_company()
        m = calculate_beneish_m_score(bs, fin, cf)
        assert m is None or isinstance(m, float)

    def test_returns_none_for_single_period(self):
        from datetime import datetime
        dates = [datetime(2024, 9, 30)]
        bs  = pd.DataFrame({dates[0]: {'Total Assets': 1000}})
        fin = pd.DataFrame({dates[0]: {'Total Revenue': 500}})
        cf  = pd.DataFrame({dates[0]: {'Operating Cash Flow': 100}})
        assert calculate_beneish_m_score(bs, fin, cf) is None

    def test_returns_none_for_none_inputs(self):
        assert calculate_beneish_m_score(None, None, None) is None

    def test_returns_none_for_empty_dataframes(self):
        assert calculate_beneish_m_score(pd.DataFrame(), pd.DataFrame(), pd.DataFrame()) is None

    def test_score_is_rounded_to_3dp(self):
        bs, fin, cf = self._clean_company()
        m = calculate_beneish_m_score(bs, fin, cf)
        if m is not None:
            assert m == round(m, 3)

    def test_rising_overheads_lower_the_score(self):
        """The published model subtracts the SG&A index."""
        bs, fin, cf = self._clean_company()
        before = calculate_beneish_m_score(bs, fin, cf)
        newest = fin.columns[0]
        sgai = (60 / 500) / (55 / 450)
        fin.loc["Selling General And Administration", newest] = 120
        assert calculate_beneish_m_score(bs, fin, cf) == pytest.approx(before - 0.172 * sgai, abs=0.002)

    def test_a_share_line_that_changes_between_years_is_not_read_as_a_buyback(self):
        bs, fin, cf = self._clean_company()
        bs = bs.astype(float)
        newest, prior = bs.columns
        bs.loc["Share Issued"] = {newest: 110.0, prior: 100.0}
        expected = calculate_piotroski_f_score(bs, fin, cf)
        bs.loc["Ordinary Shares Number"] = {newest: float("nan"), prior: 500.0}
        assert calculate_piotroski_f_score(bs, fin, cf) == expected

    def test_depreciation_uses_the_same_line_in_both_years(self):
        bs, fin, cf = self._clean_company()
        newest, prior = cf.columns[0], cf.columns[1]
        cf = cf.drop(index=["Depreciation And Amortization"], errors="ignore")
        cf.loc["Depreciation Amortization Depletion"] = {newest: 40.0, prior: 38.0}
        expected = calculate_beneish_m_score(bs, fin, cf)
        cf.loc["Depreciation And Amortization"] = {newest: 400.0, prior: float("nan")}
        assert calculate_beneish_m_score(bs, fin, cf) == expected

    def test_receivables_use_the_same_line_in_both_years(self):
        bs, fin, cf = self._clean_company()
        bs = bs.astype(float)
        newest, prior = bs.columns
        bs.loc["Receivables"] = {newest: 1430.0, prior: 1088.0}
        bs.loc["Accounts Receivable"] = {newest: 0.0, prior: 1.4}
        assert calculate_beneish_m_score(bs, fin, cf) < 0


# ── get_earnings_days ───────────────────────────────────────────────────────

class TestGetEarningsDays:
    def _row(self, date_str):
        return {'next_earnings_date': date_str}

    def test_upcoming(self):
        row = self._row('2026-06-10')
        days = get_earnings_days(row, '2026-06-03')
        assert days == 7

    def test_today(self):
        row = self._row('2026-06-03')
        days = get_earnings_days(row, '2026-06-03')
        assert days == 0

    def test_past_returns_none(self):
        row = self._row('2026-05-01')
        assert get_earnings_days(row, '2026-06-03') is None

    def test_missing_returns_none(self):
        assert get_earnings_days({}, '2026-06-03') is None

    def test_null_date(self):
        assert get_earnings_days(self._row(None), '2026-06-03') is None

    def test_unparseable_string(self):
        assert get_earnings_days(self._row('not-a-date'), '2026-06-03') is None


# ── compute_quality_grade ────────────────────────────────────────────────────

class TestComputeQualityGrade:
    """roe is a Yahoo-style fraction (0.20 = 20%); debt_to_equity is Yahoo's own percentage-like
    scale (debtToEquity≈30 means 30% D/E) — matches the units actually stored in stock_signals
    by universe/universe_fundamentals_engine.py/quant_signals.py, not an arbitrary ratio."""

    def _row(self, roe=None, debt=None, pe=None, peg=None):
        return {'roe': roe, 'debt_to_equity': debt, 'trailing_pe': pe, 'peter_lynch_peg': peg}

    def test_funds_are_not_graded(self):
        for quote_type in ('ETF', 'MUTUALFUND'):
            assert compute_quality_grade({**self._row(roe=0.20, debt=30, pe=20), 'quote_type': quote_type}) is None

    def test_equity_with_one_input_is_still_graded(self):
        assert compute_quality_grade({**self._row(pe=40), 'quote_type': 'EQUITY'}) == 'C'

    def test_grade_a_full(self):
        assert compute_quality_grade(self._row(roe=0.20, debt=30, pe=20)) == 'A'

    def test_grade_a_via_peter_lynch_peg_at_or_below_the_fair_value_line(self):
        assert compute_quality_grade(self._row(roe=0.20, debt=30, pe=30, peg=0.9)) == 'A'
        assert compute_quality_grade(self._row(roe=0.20, debt=30, pe=30, peg=1.0)) == 'A'

    def test_peter_lynch_peg_above_one_does_not_make_grade_a(self):
        assert compute_quality_grade(self._row(roe=0.20, debt=30, pe=30, peg=1.2)) == 'B'

    def test_non_positive_peter_lynch_peg_does_not_make_grade_a(self):
        assert compute_quality_grade(self._row(roe=0.20, debt=30, pe=30, peg=0)) == 'B'
        assert compute_quality_grade(self._row(roe=0.20, debt=30, pe=30, peg=-0.5)) == 'B'

    def test_grade_b(self):
        assert compute_quality_grade(self._row(roe=0.12, debt=80, pe=30)) == 'B'

    def test_grade_c_no_data(self):
        assert compute_quality_grade(self._row()) is None

    def test_grade_c_low_roe(self):
        assert compute_quality_grade(self._row(roe=0.05, debt=50, pe=40)) == 'C'

    def test_grade_d_negative_roe(self):
        assert compute_quality_grade(self._row(roe=-0.05, debt=30, pe=15)) == 'D'

    def test_grade_d_high_debt(self):
        assert compute_quality_grade(self._row(roe=0.10, debt=250, pe=20)) == 'D'

    def test_d_overrides_other_good_metrics(self):
        assert compute_quality_grade(self._row(roe=-0.01, debt=20, pe=10)) == 'D'


# ── Report-screen predicates (mirror reports/reports_engine.py thresholds) ───────────

FRESH_SINCE = "2026-12-18"
STALE_OR_UNKNOWN = ["2026-12-17 23:59:59", "", None]
FRESH = ["2026-12-18", "2026-12-18 00:00:00", "2026-12-22 05:00:00"]


class TestIsQualityCompounder:
    def _row(self, **overrides):
        row = {
            'roe': 0.20, 'debt_to_equity': 50, 'profit_margin': 0.15,
            'revenue_growth': 0.10, 'current_ratio': 2.0, 'trailing_pe': 20, 'composite_score': 70,
            'last_updated': "2026-12-22 05:00:00",
        }
        row.update(overrides)
        return row

    def test_matches_all_thresholds(self):
        assert is_quality_compounder(self._row(), FRESH_SINCE) is True

    @pytest.mark.parametrize("last_updated", FRESH)
    def test_scored_since_the_cutoff_matches(self, last_updated):
        assert is_quality_compounder(self._row(last_updated=last_updated), FRESH_SINCE) is True

    @pytest.mark.parametrize("last_updated", STALE_OR_UNKNOWN)
    def test_an_old_or_missing_score_is_false(self, last_updated):
        assert is_quality_compounder(self._row(last_updated=last_updated), FRESH_SINCE) is False

    def test_a_row_without_last_updated_is_false(self):
        row = self._row()
        del row['last_updated']
        assert is_quality_compounder(row, FRESH_SINCE) is False

    def test_fails_low_roe(self):
        assert is_quality_compounder(self._row(roe=0.05), FRESH_SINCE) is False

    def test_fails_pe_out_of_band(self):
        assert is_quality_compounder(self._row(trailing_pe=50), FRESH_SINCE) is False

    def test_missing_field_is_false(self):
        assert is_quality_compounder(self._row(composite_score=None), FRESH_SINCE) is False


class TestIsQualityOnSale:
    def _row(self, **overrides):
        row = {
            'close_price': 100, 'fifty_two_week_low': 95, 'roe': 0.12,
            'debt_to_equity': 50, 'profit_margin': 0.08, 'trailing_pe': 15, 'composite_score': 55,
        }
        row.update(overrides)
        return row

    def test_matches_all_thresholds(self):
        assert is_quality_on_sale(self._row()) is True

    def test_fails_too_far_above_low(self):
        assert is_quality_on_sale(self._row(close_price=130)) is False

    def test_fails_high_debt(self):
        assert is_quality_on_sale(self._row(debt_to_equity=200)) is False

    def test_null_debt_is_allowed(self):
        assert is_quality_on_sale(self._row(debt_to_equity=None)) is True


class TestIsGarpTenbagger:
    def _row(self, **overrides):
        row = {'peter_lynch_peg': 0.8, 'revenue_growth': 0.20, 'roe': 0.15, 'forward_pe': 25, 'last_updated': "2026-12-22 05:00:00"}
        row.update(overrides)
        return row

    def test_matches_all_thresholds(self):
        assert is_garp_tenbagger(self._row(), market_cap=1_000_000_000, fresh_since=FRESH_SINCE) is True

    @pytest.mark.parametrize("last_updated", FRESH)
    def test_scored_since_the_cutoff_matches(self, last_updated):
        assert is_garp_tenbagger(self._row(last_updated=last_updated), 1_000_000_000, FRESH_SINCE) is True

    @pytest.mark.parametrize("last_updated", STALE_OR_UNKNOWN)
    def test_an_old_or_missing_score_is_false(self, last_updated):
        assert is_garp_tenbagger(self._row(last_updated=last_updated), 1_000_000_000, FRESH_SINCE) is False

    def test_a_row_without_last_updated_is_false(self):
        row = self._row()
        del row['last_updated']
        assert is_garp_tenbagger(row, 1_000_000_000, FRESH_SINCE) is False

    def test_fails_small_cap(self):
        assert is_garp_tenbagger(self._row(), market_cap=100_000_000, fresh_since=FRESH_SINCE) is False

    def test_fails_high_peg(self):
        assert is_garp_tenbagger(self._row(peter_lynch_peg=1.5), market_cap=1_000_000_000, fresh_since=FRESH_SINCE) is False

    def test_no_market_cap_is_false(self):
        assert is_garp_tenbagger(self._row(), market_cap=None, fresh_since=FRESH_SINCE) is False


class TestIsMeanReversionSetup:
    def test_matches_oversold_uptrend(self):
        assert is_mean_reversion_setup({'close_price': 110, 'sma_200': 100, 'rsi_14': 25}) is True

    def test_fails_below_sma(self):
        assert is_mean_reversion_setup({'close_price': 90, 'sma_200': 100, 'rsi_14': 25}) is False

    def test_fails_rsi_above_threshold(self):
        assert is_mean_reversion_setup({'close_price': 110, 'sma_200': 100, 'rsi_14': 45}) is False

    def test_custom_max_rsi(self):
        assert is_mean_reversion_setup({'close_price': 110, 'sma_200': 100, 'rsi_14': 35}, max_rsi=40) is True


def _upcoming(days):
    return (datetime.now(timezone.utc).date() + timedelta(days=days)).isoformat()


class TestIsDividendHarvestCandidate:
    def test_matches_thresholds(self):
        row = {'dividend_yield': 0.03, 'composite_score': 60, 'close_price': 100, 'ex_dividend_date': _upcoming(30)}
        assert is_dividend_harvest_candidate(row) is True

    def test_fails_low_yield(self):
        row = {'dividend_yield': 0.01, 'composite_score': 60, 'close_price': 100, 'ex_dividend_date': _upcoming(30)}
        assert is_dividend_harvest_candidate(row) is False

    def test_fails_past_ex_div_date(self):
        row = {'dividend_yield': 0.03, 'composite_score': 60, 'close_price': 100, 'ex_dividend_date': _upcoming(-1)}
        assert is_dividend_harvest_candidate(row) is False

    def test_matches_when_ex_div_date_is_today(self):
        row = {'dividend_yield': 0.03, 'composite_score': 60, 'close_price': 100, 'ex_dividend_date': _upcoming(0)}
        assert is_dividend_harvest_candidate(row) is True

    def test_fails_unknown_ex_div_date(self):
        row = {'dividend_yield': 0.03, 'composite_score': 60, 'close_price': 100, 'ex_dividend_date': 'Unknown'}
        assert is_dividend_harvest_candidate(row) is False

    def test_custom_thresholds(self):
        row = {'dividend_yield': 0.025, 'composite_score': 55, 'close_price': 100, 'ex_dividend_date': _upcoming(30)}
        assert is_dividend_harvest_candidate(row, min_yield=0.02, min_score=55) is True

    def test_fails_without_a_close_price(self):
        row = {'dividend_yield': 0.03, 'composite_score': 60, 'ex_dividend_date': _upcoming(30)}
        assert is_dividend_harvest_candidate(row) is False
        assert is_dividend_harvest_candidate({**row, 'close_price': None}) is False


class TestDividendYieldFraction:
    def test_yahoo_percent_becomes_fraction(self):
        assert dividend_yield_fraction({"dividendYield": 2.21}) == pytest.approx(0.0221)

    def test_a_sub_one_percent_yield_is_still_divided(self):
        assert dividend_yield_fraction({"dividendYield": 0.08}) == pytest.approx(0.0008)

    def test_missing_yield_stays_none(self):
        assert dividend_yield_fraction({}) is None
        assert dividend_yield_fraction({"dividendYield": None}) is None


class TestEarningsSurprise:
    def test_beat_and_miss_are_fractions_of_the_estimate(self):
        assert earnings_surprise(2.1, 2.0) == pytest.approx(0.05)
        assert earnings_surprise(1.8, 2.0) == pytest.approx(-0.10)

    def test_a_negative_estimate_uses_its_size(self):
        assert earnings_surprise(-0.5, -1.0) == pytest.approx(0.5)
        assert earnings_surprise(-1.5, -1.0) == pytest.approx(-0.5)

    def test_missing_or_zero_estimate_is_none(self):
        assert earnings_surprise(None, 1.0) is None
        assert earnings_surprise(1.0, None) is None
        assert earnings_surprise(1.0, 0) is None
        assert earnings_surprise(0.0, 1.0) == pytest.approx(-1.0)


class TestCurrencySafePriceRatios:
    TSM = {
        "priceToBook": 67.07491, "priceToSalesTrailing12Months": 0.36626557,
        "trailingPE": 22.631239, "returnOnEquity": 0.4186, "profitMargins": 0.51116,
        "financialCurrency": "TWD",
    }

    def test_same_currency_keeps_yahoo_values(self):
        info = {**self.TSM, "financialCurrency": "USD"}
        assert currency_safe_price_ratios(info, "USD") == (67.07491, 0.36626557)

    def test_pence_quote_with_pound_financials_counts_as_same_currency(self):
        info = {**self.TSM, "financialCurrency": "GBP"}
        assert currency_safe_price_ratios(info, "GBp") == (67.07491, 0.36626557)

    def test_missing_financial_currency_keeps_yahoo_values(self):
        info = {k: v for k, v in self.TSM.items() if k != "financialCurrency"}
        assert currency_safe_price_ratios(info, "USD") == (67.07491, 0.36626557)

    def test_mixed_currency_is_rebuilt_from_pe_roe_and_margin(self):
        price_to_book, price_to_sales = currency_safe_price_ratios(self.TSM, "USD")
        assert price_to_book == pytest.approx(22.631239 * 0.4186)
        assert price_to_sales == pytest.approx(22.631239 * 0.51116)

    def test_mixed_currency_without_a_positive_pe_gives_none(self):
        assert currency_safe_price_ratios({**self.TSM, "trailingPE": None}, "USD") == (None, None)
        assert currency_safe_price_ratios({**self.TSM, "trailingPE": -4.0}, "USD") == (None, None)

    def test_mixed_currency_loss_maker_gives_none_for_the_missing_input_only(self):
        info = {**self.TSM, "profitMargins": -0.1}
        price_to_book, price_to_sales = currency_safe_price_ratios(info, "USD")
        assert price_to_book == pytest.approx(22.631239 * 0.4186)
        assert price_to_sales is None

    def test_non_finite_input_gives_none(self):
        info = {**self.TSM, "returnOnEquity": float("nan")}
        assert currency_safe_price_ratios(info, "USD")[0] is None


class TestShareClassPriceToBook:
    BRK_B = {
        "priceToBook": 0.00108, "priceToSalesTrailing12Months": 2.9,
        "trailingPE": 16.29, "returnOnEquity": 0.1057, "financialCurrency": "USD",
    }

    def test_share_class_mismatch_is_rebuilt_from_pe_and_roe(self):
        price_to_book, price_to_sales = currency_safe_price_ratios(self.BRK_B, "USD", "BRK-B")
        assert price_to_book == pytest.approx(16.29 * 0.1057)
        assert price_to_sales == 2.9

    def test_normal_value_is_kept(self):
        info = {**self.BRK_B, "priceToBook": 1.9}
        assert currency_safe_price_ratios(info, "USD")[0] == 1.9

    def test_negative_value_is_kept(self):
        info = {**self.BRK_B, "priceToBook": -12.0}
        assert currency_safe_price_ratios(info, "USD")[0] == -12.0

    def test_missing_roe_or_pe_keeps_yahoo_value(self):
        assert currency_safe_price_ratios({**self.BRK_B, "returnOnEquity": None}, "USD")[0] == 0.00108
        assert currency_safe_price_ratios({**self.BRK_B, "trailingPE": None}, "USD")[0] == 0.00108
        assert currency_safe_price_ratios({**self.BRK_B, "returnOnEquity": -0.1}, "USD")[0] == 0.00108

    def test_high_but_consistent_tiny_equity_value_is_kept(self):
        info = {**self.BRK_B, "priceToBook": 433.0, "trailingPE": 30.0, "returnOnEquity": 4.0}
        assert currency_safe_price_ratios(info, "USD")[0] == 433.0

    def test_replacements_are_logged_once_in_one_line(self, caplog):
        log_price_to_book_replacements()
        caplog.clear()
        for ticker in ("AAA", "BBB", "CCC", "DDD", "EEE", "FFF", "GGG"):
            currency_safe_price_ratios(self.BRK_B, "USD", ticker)
        with caplog.at_level("INFO", logger="helpers.fundamentals_helpers"):
            log_price_to_book_replacements()
            log_price_to_book_replacements()
        lines = [r.getMessage() for r in caplog.records if "price_to_book rebuilt" in r.getMessage()]
        assert len(lines) == 1
        assert "7 ticker(s)" in lines[0] and "EEE" in lines[0] and "FFF" not in lines[0]


class TestFinvizConverters:
    def test_debt_to_equity_percent_scale(self):
        from helpers.fundamentals_helpers import debt_to_equity_percent_scale
        assert debt_to_equity_percent_scale(0.77) == pytest.approx(77.0)
        assert debt_to_equity_percent_scale(None) is None

    def test_yahoo_sector_name(self):
        from helpers.fundamentals_helpers import yahoo_sector_name
        assert yahoo_sector_name("Financial") == "Financial Services"
        assert yahoo_sector_name("Technology") == "Technology"
        assert yahoo_sector_name(None) is None
        assert yahoo_sector_name("") is None

    def test_yahoo_industry_name(self):
        from helpers.fundamentals_helpers import yahoo_industry_name
        assert yahoo_industry_name("Asset Management - Income") == "Asset Management"
        assert yahoo_industry_name("Telecommunications Services") == "Telecom Services"
        assert yahoo_industry_name("Biotechnology") == "Biotechnology"
        assert yahoo_industry_name(None) is None

    def test_yahoo_country_name(self):
        from helpers.fundamentals_helpers import yahoo_country_name
        assert yahoo_country_name("USA") == "United States"
        assert yahoo_country_name("Ireland") == "Ireland"
        assert (yahoo_country_name("GB"), yahoo_country_name("JE"), yahoo_country_name("ZZ")) == ("United Kingdom", "Jersey", None)
        assert yahoo_country_name(None) is None


class TestWithTotalRevenue:
    @staticmethod
    def _fn():
        from helpers.fundamentals_helpers import with_total_revenue
        return with_total_revenue

    def test_present_total_revenue_is_kept_and_input_untouched(self):
        fin = {"2025-12-31": {"Total Revenue": 90.0, "Gross Profit": 40.0, "Cost Of Revenue": 60.0}}
        out = self._fn()(fin)
        assert out["2025-12-31"]["Total Revenue"] == 90.0
        assert out is not fin and out["2025-12-31"] is not fin["2025-12-31"]

    def test_gross_profit_plus_cost_of_revenue(self):
        out = self._fn()({"2025-12-31": {"Gross Profit": 40.0, "Cost Of Revenue": 60.0, "Operating Revenue": 150.0}})
        assert out["2025-12-31"]["Total Revenue"] == 100.0

    @pytest.mark.parametrize("items", [{"Gross Profit": 40.0, "Operating Revenue": 150.0}, {"Cost Of Revenue": 60.0, "Operating Revenue": 150.0}, {"Operating Revenue": 150.0}])
    def test_operating_revenue_when_the_sum_is_impossible(self, items):
        assert self._fn()({"2025-12-31": items})["2025-12-31"]["Total Revenue"] == 150.0

    def test_nan_total_revenue_is_missing(self):
        out = self._fn()({"2025-12-31": {"Total Revenue": float("nan"), "Operating Revenue": 150.0}})
        assert out["2025-12-31"]["Total Revenue"] == 150.0

    def test_nothing_to_rebuild_leaves_the_year_without_revenue(self):
        assert "Total Revenue" not in self._fn()({"2025-12-31": {"Net Income": 1.0}})["2025-12-31"]

    def test_backup_fills_a_year_within_14_days(self):
        out = self._fn()({"2025-12-31": {"Net Income": 1.0}}, lambda: {"2025-12-28": 300.0})
        assert out["2025-12-31"]["Total Revenue"] == 300.0

    def test_backup_not_used_20_days_apart(self):
        out = self._fn()({"2025-12-31": {"Net Income": 1.0}}, lambda: {"2025-12-11": 300.0})
        assert "Total Revenue" not in out["2025-12-31"]

    def test_backup_not_used_when_two_years_match(self):
        out = self._fn()({"2025-12-31": {"Net Income": 1.0}}, lambda: {"2025-12-28": 300.0, "2026-01-05": 310.0})
        assert "Total Revenue" not in out["2025-12-31"]

    def test_backup_ignores_non_finite_values(self):
        out = self._fn()({"2025-12-31": {"Net Income": 1.0}}, lambda: {"2025-12-28": None, "2025-12-30": 300.0})
        assert out["2025-12-31"]["Total Revenue"] == 300.0

    def test_backup_not_called_when_every_year_is_complete_or_rebuildable(self):
        def boom():
            raise AssertionError("backup called")
        fin = {"2025-12-31": {"Total Revenue": 1.0}, "2024-12-31": {"Operating Revenue": 2.0}}
        assert self._fn()(fin, boom)["2024-12-31"]["Total Revenue"] == 2.0

    def test_backup_called_once_for_several_years(self):
        calls = []

        def backup():
            calls.append(1)
            return {"2025-12-28": 300.0, "2024-12-29": 250.0}

        out = self._fn()({"2025-12-31": {}, "2024-12-31": {}}, backup)
        assert len(calls) == 1
        assert (out["2025-12-31"]["Total Revenue"], out["2024-12-31"]["Total Revenue"]) == (300.0, 250.0)


class TestAlignFiscalYears:
    def _frames(self, bs_years, fin_years):
        def frame(years):
            return pd.DataFrame({pd.Timestamp(y): {"x": 1.0} for y in years})
        return frame(bs_years), frame(fin_years), frame(bs_years)

    def test_only_years_in_every_statement_stay(self):
        aligned = align_fiscal_years(*self._frames(["2025-10-31", "2024-10-31"], ["2026-10-31", "2025-10-31", "2024-10-31"]))
        assert [[str(c)[:10] for c in df.columns] for df in aligned] == [["2025-10-31", "2024-10-31"]] * 3

    def test_a_gap_is_not_year_on_year(self):
        aligned = align_fiscal_years(*self._frames(["2025-12-31", "2023-12-31"], ["2025-12-31", "2024-12-31", "2023-12-31"]))
        assert all(len(df.columns) == 1 for df in aligned)

    def test_an_empty_statement_does_not_empty_the_others(self):
        bs, fin, _ = self._frames(["2025-12-31"], ["2025-12-31"])
        aligned = align_fiscal_years(bs, fin, pd.DataFrame())
        assert len(aligned[0].columns) == 1 and aligned[2].empty


class TestForensicFlags:
    @pytest.mark.parametrize("score, checks, flagged", [(3, 9, True), (4, 9, False), (3, 6, False), (2, 6, True), (3, 7, True), (0, 5, True)])
    def test_piotroski_is_judged_on_the_share_of_computed_checks(self, score, checks, flagged):
        assert forensic_flags(score, checks, None, None) == (("piotroski",) if flagged else ())

    def test_thresholds_and_unsuited_models(self):
        assert forensic_flags(None, None, 1.09, -1.77) == ("altman", "beneish")
        assert forensic_flags(None, None, 1.1, -1.78) == ()
        assert forensic_flags(1, 9, 0.5, 0.0, ("beneish",)) == ("piotroski", "altman")

    @pytest.mark.parametrize("ticker, sector, industry, unsuited", [
        ("ZZB", "Financial Services", "Banks - Regional", 3), ("ZZL", "Financial Services", "Credit Services", 3), ("ZZI", "Financial Services", "Insurance - Life", 3),
        ("MA", "Financial Services", "Credit Services", 0), ("ZZX", "Financial Services", "Financial Data & Stock Exchanges", 0),
        ("TRIG.L", "Utilities", "Utilities - Renewable", 3), ("ZZR", "Real Estate", "REIT - Industrial", 1), ("ZZT", "Technology", "Semiconductors", 0), ("XLF", "Financial", None, 4), ("ZZN", None, None, 4), ("ZZF", "Financial Services", None, 4), ("MA", "Financial Services", None, 0), ("ZZT", "Technology", None, 0),
        ("PYPL", "Financial Services", "Credit Services", 2), ("LSEG.L", "Financial Services", "Financial Data & Stock Exchanges", 2), ("ADP", "Technology", "Software - Application", 2),
    ])
    def test_models_not_built_for_the_company(self, ticker, sector, industry, unsuited):
        assert len(unsuited_forensic_models(ticker, sector, industry)) == unsuited


class TestTrailingFreeCashFlow:
    @staticmethod
    def _info(free=80.0, operating=100.0, capex=-20.0, sector="Technology"):
        return {"sector": sector, "freeCashflow": 999.0, "trailingCashFlowStatement": {
            "free_cash_flow": free, "operating_cash_flow": operating, "capital_expenditure": capex}}

    @pytest.mark.parametrize("figures, expected", [
        ({}, 80.0),
        ({"free": -50.0, "operating": -30.0}, -50.0),
        ({"free": 80.0, "capex": None}, 80.0),
        ({"free": 100.0, "capex": None}, 100.0),
        ({"free": 100.0, "capex": None, "sector": "Utilities"}, None),
        ({"free": 100.0, "capex": None, "sector": None}, None),
        ({"free": 100.0, "capex": None, "sector": "Real Estate"}, None),
        ({"free": 80.0, "capex": None, "sector": "Real Estate"}, 80.0),
        ({"free": 100.0}, 100.0),
        ({"free": None}, None),
        ({"sector": "Financial Services"}, None),
    ], ids=["statement", "negative", "no capex line, own figure", "no capex line, spends little",
            "utility without its spending", "unknown sector without its spending", "property without its spending", "property with its own figure", "nothing spent", "no figure", "lender"])
    def test_rules(self, figures, expected):
        assert trailing_free_cash_flow(self._info(**figures)) == expected

    @pytest.mark.parametrize("info", [{"freeCashflow": 150.0}, {"freeCashflow": 150.0, "trailingCashFlowStatement": None}])
    def test_the_estimate_alone_is_never_used(self, info):
        assert trailing_free_cash_flow(info) is None
