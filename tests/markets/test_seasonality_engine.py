"""Seasonal Windows engine: session rules, abnormal returns, statistics, badges, cone percentiles and storage."""
import math
from datetime import date

import numpy as np
import pandas as pd
import pytest

from constants import SEASONAL_DRIFT_MIN_SESSIONS, SEASONAL_MIN_YEARS
from db.database import get_connection
from markets import seasonality_engine as eng
from markets.seasonality_engine import WINDOWS_BY_ID, window_instances

pytestmark = pytest.mark.restore_tables("seasonal_window_stats", "seasonal_window_years", "seasonal_window_paths")


def bdays(start, end, drop=()):
    dates = pd.bdate_range(start, end)
    return dates.drop(pd.DatetimeIndex(list(drop))) if drop else dates


def spans(window_id, dates, partial_end=False):
    return [(dates[i.start].date(), dates[i.end].date()) for i in window_instances(WINDOWS_BY_ID[window_id], dates, partial_end)]


def random_closes(start, end, seed=1, drift=0.0003, vol=0.01):
    dates = pd.bdate_range(start, end)
    rng = np.random.default_rng(seed)
    return pd.Series(100 * np.exp(np.cumsum(rng.normal(drift, vol, len(dates)))), index=dates)


def plant(closes, window_id, bump):
    """Adds `bump` (log) to the first session of every occurrence of the window, leaving all earlier bars alone."""
    window = WINDOWS_BY_ID[window_id]
    log = np.log(closes.values)
    steps = np.diff(log, prepend=log[0])
    for inst in window_instances(window, closes.index):
        steps[inst.start] += bump
    return pd.Series(np.exp(log[0] + np.cumsum(steps)), index=closes.index)


def hand_rows(years, hits, abnormal, raw=None):
    raw = raw if raw is not None else abnormal
    return [{"year": y, "hit": h, "abnormal_return": a, "raw_return": r, "path": np.array([math.log1p(r)])}
            for y, h, a, r in zip(years, hits, abnormal, raw)]


class TestSessionRules:
    def test_santa_claus_rally_is_the_last_five_december_sessions_and_the_first_two_of_january(self):
        dates = bdays("2021-01-01", "2023-06-30")
        found = spans("santa_claus_rally", dates)
        assert (date(2021, 12, 27), date(2022, 1, 4)) in found
        # 31 Dec 2022 is a Saturday, so the window crosses the weekend.
        assert (date(2022, 12, 26), date(2023, 1, 3)) in found
        assert all(s.month == 12 for s, _ in found)

    def test_santa_claus_rally_without_the_following_january_is_not_an_occurrence(self):
        dates = bdays("2021-01-01", "2021-12-31")
        assert spans("santa_claus_rally", dates) == []

    def test_turn_of_the_month_is_the_last_session_and_the_first_three_of_the_next(self):
        dates = bdays("2021-12-01", "2022-04-29")
        found = spans("turn_of_the_month", dates)
        assert (date(2022, 1, 31), date(2022, 2, 3)) in found
        assert (date(2022, 2, 28), date(2022, 3, 3)) in found
        inst = window_instances(WINDOWS_BY_ID["turn_of_the_month"], dates)[0]
        assert inst.end - inst.start + 1 == 4

    def test_january_effect_is_the_first_ten_sessions_of_january(self):
        dates = bdays("2021-06-01", "2022-03-31")
        assert spans("january_effect", dates) == [(date(2022, 1, 3), date(2022, 1, 14))]

    def test_best_six_months_crosses_the_year_end(self):
        dates = bdays("2020-06-01", "2022-08-31")
        found = spans("best_six_months", dates)
        assert (date(2020, 11, 2), date(2021, 4, 30)) in found
        assert (date(2021, 11, 1), date(2022, 4, 29)) in found

    def test_a_date_range_window_whose_end_is_not_yet_in_the_data_is_incomplete(self):
        dates = bdays("2019-01-01", "2022-09-15")
        assert not any(s.year == 2022 for s, _ in spans("september_effect", dates))
        assert (date(2022, 9, 1), date(2022, 9, 15)) in spans("september_effect", dates, partial_end=True)

    @pytest.mark.parametrize("year,day", [(2022, date(2022, 9, 10)), (2023, date(2023, 9, 16)), (2024, date(2024, 9, 14)), (2025, date(2025, 9, 13)), (2026, date(2026, 9, 12))])
    def test_st_legers_day_is_the_saturday_from_10_to_16_september(self, year, day):
        assert eng.st_leger_day(year).date() == day
        assert day.weekday() == 5 and 10 <= day.day <= 16

    def test_sell_in_may_to_st_leger_runs_from_the_first_may_session_to_the_friday_before_the_race(self):
        dates = bdays("2021-01-01", "2025-12-31")
        found = spans("sell_in_may_st_leger", dates)
        assert (date(2022, 5, 2), date(2022, 9, 9)) in found
        assert (date(2023, 5, 1), date(2023, 9, 15)) in found
        assert (date(2024, 5, 1), date(2024, 9, 13)) in found
        assert (date(2025, 5, 1), date(2025, 9, 12)) in found

    def test_sell_in_may_to_st_leger_ends_on_the_last_session_on_or_before_the_race_day(self):
        dates = bdays("2024-01-01", "2024-12-31", drop=["2024-09-13"])
        assert (date(2024, 5, 1), date(2024, 9, 12)) in spans("sell_in_may_st_leger", dates)

    def test_sell_in_may_to_st_leger_is_measured_on_the_ftse_indices_only(self):
        assert WINDOWS_BY_ID["sell_in_may_st_leger"].indices == ("^FTSE", "^FTMC")

    def test_sell_in_may_to_st_leger_before_the_race_is_incomplete_unless_partial_end_keeps_it(self):
        dates = bdays("2021-01-01", "2024-08-20")
        assert not any(s.year == 2024 for s, _ in spans("sell_in_may_st_leger", dates))
        assert (date(2024, 5, 1), date(2024, 8, 20)) in spans("sell_in_may_st_leger", dates, partial_end=True)

    def test_post_triple_witching_is_the_five_sessions_after_the_third_friday(self):
        dates = bdays("2021-01-01", "2022-03-31")
        found = spans("post_triple_witching", dates)
        assert (date(2021, 12, 20), date(2021, 12, 24)) in found
        assert (date(2021, 3, 22), date(2021, 3, 26)) in found

    def test_post_triple_witching_survives_a_third_friday_missing_from_the_dates(self):
        dates = bdays("2021-01-01", "2022-03-31", drop=["2021-12-17"])
        assert (date(2021, 12, 20), date(2021, 12, 24)) in spans("post_triple_witching", dates)

    def test_post_triple_witching_needs_all_five_sessions(self):
        dates = bdays("2021-01-01", "2021-12-22")
        assert all(e.month != 12 for _, e in spans("post_triple_witching", dates))

    def test_pre_holiday_is_the_two_sessions_before_a_removed_weekday(self):
        dates = bdays("2021-06-01", "2021-08-31", drop=["2021-07-14"])
        assert spans("pre_holiday_drift", dates) == [(date(2021, 7, 12), date(2021, 7, 13))]

    def test_pre_holiday_ignores_ordinary_weekends(self):
        assert spans("pre_holiday_drift", bdays("2021-06-01", "2021-08-31")) == []

    def test_pre_holiday_before_a_friday_holiday_ends_on_the_thursday(self):
        dates = bdays("2021-06-01", "2021-08-31", drop=["2021-07-02"])
        assert spans("pre_holiday_drift", dates) == [(date(2021, 6, 30), date(2021, 7, 1))]

    def test_election_window_is_the_calendar_year_before_a_presidential_year(self):
        dates = bdays("2018-01-01", "2021-03-31")
        found = spans("pre_election_year", dates)
        assert found == [(date(2019, 1, 1), date(2019, 12, 31))]

    def test_barometer_outcome_ends_on_the_last_december_session(self):
        dates = bdays("2020-01-01", "2023-01-10")
        by_year = {dates[i.start].year: (i, dates[i.outcome_end].date()) for i in window_instances(WINDOWS_BY_ID["santa_claus_barometer"], dates)}
        assert set(by_year) == {2020, 2021}
        inst, outcome = by_year[2021]
        assert outcome == date(2022, 12, 30)
        assert (dates[inst.start].date(), dates[inst.end].date()) == (date(2021, 12, 27), date(2022, 1, 4))

    def test_january_and_first_five_days_barometers_cover_the_right_sessions(self):
        dates = bdays("2020-01-01", "2023-01-10")
        assert (date(2022, 1, 3), date(2022, 1, 7)) in spans("first_five_days", dates)
        assert (date(2022, 1, 3), date(2022, 1, 31)) in spans("january_barometer", dates)

    def test_a_barometer_whose_december_is_not_complete_is_excluded_unless_partial_end_keeps_it(self):
        dates = bdays("2020-01-01", "2022-12-30")
        assert not any(s.year == 2022 for s, _ in spans("january_barometer", dates))
        assert any(s.year == 2022 for s, _ in spans("january_barometer", dates, partial_end=True))

    def test_too_few_dates_give_no_occurrence(self):
        assert window_instances(WINDOWS_BY_ID["santa_claus_rally"], bdays("2021-12-01", "2021-12-02")) == []


class TestAbnormalReturn:
    window = WINDOWS_BY_ID["april_tailwind"]

    def rows_for(self, closes):
        series = eng.measured_series(self.window, "^GSPC", {"^GSPC": closes})
        return series, {r["year"]: r for r in eng.instance_rows(self.window, series)}

    def test_abnormal_return_is_the_window_log_return_minus_length_times_trailing_drift(self):
        closes = random_closes("2000-01-03", "2012-12-31", seed=7)
        series, rows = self.rows_for(closes)
        dates = series.index
        inst = next(i for i in window_instances(self.window, dates) if dates[i.start].year == 2010)
        s, e = inst.start, inst.end
        v = series.values
        lookback = 1260
        drift = (v[s - 1] - v[s - 1 - lookback]) / lookback
        expected = math.expm1((v[e] - v[s - 1]) - (e - s + 1) * drift)
        assert rows[2010]["abnormal_return"] == pytest.approx(expected)
        assert rows[2010]["raw_return"] == pytest.approx(math.expm1(v[e] - v[s - 1]))
        assert rows[2010]["hit"] == int(expected > 0)

    def test_only_the_trailing_drift_matters_not_bars_after_the_window(self):
        closes = random_closes("2000-01-03", "2012-12-31", seed=7)
        _, before = self.rows_for(closes)
        changed = closes.copy()
        changed[changed.index > "2010-04-30"] *= 3.0
        _, after = self.rows_for(changed)
        assert after[2010]["abnormal_return"] == pytest.approx(before[2010]["abnormal_return"])
        assert after[2010]["hit"] == before[2010]["hit"]
        assert after[2009]["abnormal_return"] == pytest.approx(before[2009]["abnormal_return"])

    def test_bars_inside_the_trailing_drift_period_do_change_it(self):
        closes = random_closes("2000-01-03", "2012-12-31", seed=7)
        _, before = self.rows_for(closes)
        changed = closes.copy()
        changed[(changed.index >= "2009-01-01") & (changed.index <= "2010-03-31")] *= 1.5
        _, after = self.rows_for(changed)
        assert after[2010]["abnormal_return"] != pytest.approx(before[2010]["abnormal_return"])

    def test_an_occurrence_with_fewer_than_the_minimum_earlier_sessions_is_dropped(self):
        assert SEASONAL_DRIFT_MIN_SESSIONS == 252
        end = "2005-06-30"
        short = pd.bdate_range(end="2005-03-31", periods=SEASONAL_DRIFT_MIN_SESSIONS)[0]
        closes_short = random_closes(short, end)
        closes_enough = random_closes(pd.bdate_range(end="2005-03-31", periods=SEASONAL_DRIFT_MIN_SESSIONS + 1)[0], end)
        # The April 2005 window's prior close is the 252nd bar (index 251) in one series and the 253rd in the other.
        assert 2005 not in self.rows_for(closes_short)[1]
        assert 2005 in self.rows_for(closes_enough)[1]

    def test_drift_lookback_is_capped_at_the_trailing_sessions_constant(self):
        closes = random_closes("1990-01-02", "2012-12-31", seed=3)
        series, rows = self.rows_for(closes)
        inst = next(i for i in window_instances(self.window, series.index) if series.index[i.start].year == 2012)
        v = series.values
        drift = (v[inst.start - 1] - v[inst.start - 1 - 1260]) / 1260
        assert rows[2012]["abnormal_return"] == pytest.approx(math.expm1((v[inst.end] - v[inst.start - 1]) - (inst.end - inst.start + 1) * drift))

    def test_a_bearish_window_hits_when_the_abnormal_return_is_negative(self):
        window = WINDOWS_BY_ID["september_effect"]
        closes = random_closes("2000-01-03", "2012-12-31", seed=11)
        rows = eng.instance_rows(window, eng.measured_series(window, "^GSPC", {"^GSPC": closes}))
        assert rows and all(r["hit"] == int(r["abnormal_return"] < 0) for r in rows)

    def test_volatility_window_compares_inside_volatility_with_the_year_before(self):
        window = WINDOWS_BY_ID["october_volatility"]
        calm = random_closes("2000-01-03", "2012-12-31", seed=5, vol=0.005)
        rows = eng.instance_rows(window, eng.measured_series(window, "^GSPC", {"^GSPC": calm}))
        assert rows and all(r["hit"] == int(r["abnormal_return"] > 0) for r in rows)
        wild = calm.copy()
        mask = (wild.index.month == 10) & (wild.index.year == 2008)
        wild[mask] = wild[mask] * np.exp(np.cumsum(np.random.default_rng(2).normal(0, 0.05, mask.sum())))
        wild_rows = {r["year"]: r for r in eng.instance_rows(window, eng.measured_series(window, "^GSPC", {"^GSPC": wild}))}
        assert wild_rows[2008]["abnormal_return"] > 1.0 and wild_rows[2008]["hit"] == 1

    def test_barometer_measures_the_rest_of_the_year_not_the_signal(self):
        window = WINDOWS_BY_ID["january_barometer"]
        closes = random_closes("2000-01-03", "2012-12-31", seed=9)
        series = eng.measured_series(window, "^GSPC", {"^GSPC": closes})
        rows = {r["year"]: r for r in eng.instance_rows(window, series)}
        v = series
        jan = v[(v.index.year == 2005) & (v.index.month == 1)]
        dec_last = v[v.index.year == 2005].iloc[-1]
        before_jan = v[v.index < jan.index[0]].iloc[-1]
        assert rows[2005]["raw_return"] == pytest.approx(math.expm1(jan.iloc[-1] - before_jan))
        assert rows[2005]["abnormal_return"] == pytest.approx(math.expm1(dec_last - jan.iloc[-1]))
        assert rows[2005]["hit"] == int((jan.iloc[-1] > before_jan) == (dec_last > jan.iloc[-1]))


class TestRelativeWindow:
    window = WINDOWS_BY_ID["january_effect"]

    def test_index_minus_benchmark_is_the_measured_return(self):
        rut = random_closes("2010-01-04", "2016-03-31", seed=21)
        spx = random_closes("2010-01-04", "2016-03-31", seed=22)
        series = eng.measured_series(self.window, "^RUT", {"^RUT": rut, "^GSPC": spx})
        rows = {r["year"]: r for r in eng.instance_rows(self.window, series)}
        inst = next(i for i in window_instances(self.window, series.index) if series.index[i.start].year == 2013)
        first, last, before = series.index[inst.start], series.index[inst.end], series.index[inst.start - 1]
        rut_ret = rut[last] / rut[before]
        spx_ret = spx[last] / spx[before]
        assert rows[2013]["abnormal_return"] == pytest.approx(rut_ret / spx_ret - 1)
        assert rows[2013]["hit"] == int(rut_ret > spx_ret)
        assert rows[2013]["start"] == first.date()

    def test_a_relative_window_needs_no_drift_history(self):
        rut = random_closes("2012-06-01", "2014-03-31", seed=1)
        spx = random_closes("2012-06-01", "2014-03-31", seed=2)
        series = eng.measured_series(self.window, "^RUT", {"^RUT": rut, "^GSPC": spx})
        assert {r["year"] for r in eng.instance_rows(self.window, series)} == {2013, 2014}

    def test_a_missing_benchmark_or_index_gives_no_series(self):
        closes = random_closes("2010-01-04", "2012-03-31")
        assert eng.measured_series(self.window, "^RUT", {"^RUT": closes}) is None
        assert eng.measured_series(self.window, "^RUT", {"^GSPC": closes}) is None
        assert eng.benchmark_for(self.window, "^RUT") == "^GSPC"
        assert eng.benchmark_for(WINDOWS_BY_ID["santa_claus_rally"], "^GSPC") is None


class TestStatistics:
    def summarize(self, window_id, closes):
        window = WINDOWS_BY_ID[window_id]
        rows = eng.instance_rows(window, eng.measured_series(window, "^GSPC", {"^GSPC": closes}))
        return eng.summarize(window, rows)

    def test_a_planted_santa_effect_is_significant(self):
        closes = plant(random_closes("1980-01-01", "2020-03-31", seed=4, vol=0.008), "santa_claus_rally", 0.02)
        summary = self.summarize("santa_claus_rally", closes)
        assert summary["years"] >= 39 and summary["hit_rate"] > 0.7
        assert summary["p_value"] < 0.001 and summary["median_return"] > 0.01
        summaries = {("santa_claus_rally", "^GSPC"): summary}
        eng.assign_badges(summaries)
        assert summary["q_value"] == pytest.approx(summary["p_value"])
        assert summary["badge"] == eng.BADGE_SIGNIFICANT

    def test_pure_noise_is_not_significant(self):
        closes = random_closes("1980-01-01", "2020-03-31", seed=6, drift=0.0003, vol=0.008)
        summary = self.summarize("santa_claus_rally", closes)
        assert summary["p_value"] > 0.05
        summaries = {("santa_claus_rally", "^GSPC"): summary}
        eng.assign_badges(summaries)
        assert summary["badge"] == eng.BADGE_NOT_SIGNIFICANT

    def test_the_summary_fields(self):
        rows = hand_rows(range(1990, 2020), [1] * 30, [0.01 + 0.001 * i for i in range(30)])
        summary = eng.summarize(WINDOWS_BY_ID["santa_claus_rally"], rows)
        assert (summary["instances"], summary["years"], summary["first_year"], summary["last_year"]) == (30, 30, 1990, 2019)
        assert summary["hit_rate"] == 1.0 and summary["long_hit_rate"] == 1.0 and summary["recent_hit_rate"] == 1.0
        assert summary["median_return"] == pytest.approx(np.median([0.01 + 0.001 * i for i in range(30)]))
        assert summary["p25_return"] < summary["median_return"] < summary["p75_return"]
        assert summary["q_value"] is None and summary["badge"] is None

    def test_winsorized_mean_tames_an_outlier(self):
        values = [0.01] * 29 + [5.0]
        summary = eng.summarize(WINDOWS_BY_ID["santa_claus_rally"], hand_rows(range(1990, 2020), [1] * 30, values))
        assert summary["winsorized_mean"] == pytest.approx(0.01)
        assert np.mean(values) > 0.1

    def test_long_rate_covers_the_last_twenty_years_and_recent_rate_weights_recent_years(self):
        hits = [1] * 10 + [0] * 10 + [1] * 10
        years = list(range(1990, 2020))
        summary = eng.summarize(WINDOWS_BY_ID["santa_claus_rally"], hand_rows(years, hits, [0.01] * 30))
        assert summary["long_hit_rate"] == pytest.approx(0.5)
        assert summary["hit_rate"] == pytest.approx(20 / 30)
        assert summary["recent_hit_rate"] > summary["hit_rate"]

    def test_no_rows_give_no_summary(self):
        assert eng.summarize(WINDOWS_BY_ID["santa_claus_rally"], []) is None

    def test_wilcoxon_needs_six_nonzero_values(self):
        assert eng._wilcoxon(np.array([0.1] * 5), eng.BULLISH) is None
        assert eng._wilcoxon(np.zeros(10), eng.BULLISH) is None
        assert eng._wilcoxon(np.array([0.1, 0.2, 0.3, 0.4, 0.5, 0.6]), eng.BULLISH) < 0.05

    def test_a_bearish_window_uses_the_less_alternative(self):
        negatives = np.array([-0.01 * (i + 1) for i in range(12)])
        assert eng._wilcoxon(negatives, eng.BEARISH) < 0.01
        assert eng._wilcoxon(negatives, eng.BULLISH) > 0.99


class TestBadges:
    def summary(self, window_id, years, hits, abnormal):
        rows = hand_rows(years, hits, abnormal)
        return eng.summarize(WINDOWS_BY_ID[window_id], rows)

    def test_fewer_than_the_minimum_years_is_too_few_years_with_no_q_value(self):
        n = SEASONAL_MIN_YEARS - 1
        summary = self.summary("santa_claus_rally", range(2000, 2000 + n), [1] * n, [0.02 + 0.001 * i for i in range(n)])
        summaries = {("santa_claus_rally", "^GSPC"): summary}
        eng.assign_badges(summaries)
        assert summary["badge"] == eng.BADGE_FEW_YEARS and summary["q_value"] is None

    def test_exactly_the_minimum_years_is_measured(self):
        summary = self.summary("santa_claus_rally", range(2000, 2000 + SEASONAL_MIN_YEARS), [1] * SEASONAL_MIN_YEARS,
                               [0.02 + 0.001 * i for i in range(SEASONAL_MIN_YEARS)])
        eng.assign_badges({("santa_claus_rally", "^GSPC"): summary})
        assert summary["badge"] == eng.BADGE_SIGNIFICANT

    def test_a_high_long_rate_with_a_collapsed_recent_rate_is_fading(self):
        hits = [1] * 24 + [0] * 6
        summary = self.summary("santa_claus_rally", range(1990, 2020), hits, [0.01 + 0.001 * i for i in range(30)])
        assert summary["long_hit_rate"] >= 0.6 and summary["recent_hit_rate"] <= summary["long_hit_rate"] - 0.2
        eng.assign_badges({("santa_claus_rally", "^GSPC"): summary})
        assert summary["badge"] == eng.BADGE_FADING

    def test_a_steady_rate_is_not_fading(self):
        summary = self.summary("santa_claus_rally", range(1990, 2020), [1] * 30, [0.01 + 0.001 * i for i in range(30)])
        eng.assign_badges({("santa_claus_rally", "^GSPC"): summary})
        assert summary["badge"] == eng.BADGE_SIGNIFICANT

    def test_a_bearish_window_is_significant_on_consistently_negative_abnormal_returns(self):
        negatives = [-0.01 - 0.001 * i for i in range(30)]
        bearish = self.summary("september_effect", range(1990, 2020), [1] * 30, negatives)
        wrong_way = self.summary("santa_claus_rally", range(1990, 2020), [0] * 30, negatives)
        eng.assign_badges({("september_effect", "^GSPC"): bearish, ("santa_claus_rally", "^GSPC"): wrong_way})
        assert bearish["badge"] == eng.BADGE_SIGNIFICANT
        assert wrong_way["badge"] == eng.BADGE_NOT_SIGNIFICANT

    def test_a_small_q_with_a_median_against_the_direction_is_not_significant(self):
        stat = {"years": 30, "p_value": 0.001, "q_value": None, "long_hit_rate": 0.5, "recent_hit_rate": 0.5, "median_return": -0.01}
        eng.assign_badges({("santa_claus_rally", "^GSPC"): stat})
        assert stat["badge"] == eng.BADGE_NOT_SIGNIFICANT

    def test_barometers_never_get_a_significance_badge(self):
        summary = self.summary("january_barometer", range(1990, 2020), [1] * 30, [0.05 + 0.001 * i for i in range(30)])
        assert summary["p_value"] is None
        eng.assign_badges({("january_barometer", "^GSPC"): summary})
        assert summary["badge"] is None

    def test_an_info_only_window_has_no_p_value_and_no_badge(self):
        window = WINDOWS_BY_ID["pre_election_year"]
        assert window.info_only
        summary = eng.summarize(window, hand_rows(range(1990, 2020), [1] * 30, [0.02 + 0.001 * i for i in range(30)]))
        assert summary["p_value"] is None
        eng.assign_badges({("pre_election_year", "^GSPC"): summary})
        assert summary["badge"] is None and summary["q_value"] is None

    def test_an_info_only_window_with_too_few_years_is_too_few_years(self):
        summary = eng.summarize(WINDOWS_BY_ID["pre_election_year"], hand_rows(range(2000, 2008), [1] * 8, [0.02] * 8))
        eng.assign_badges({("pre_election_year", "^GSPC"): summary})
        assert summary["badge"] == eng.BADGE_FEW_YEARS

    def test_an_info_only_window_is_left_out_of_the_false_discovery_correction(self):
        info = eng.summarize(WINDOWS_BY_ID["pre_election_year"], hand_rows(range(1990, 2020), [1] * 30, [0.02] * 30))
        tested = {"years": 30, "p_value": 0.04, "q_value": None, "long_hit_rate": 0.5, "recent_hit_rate": 0.5, "median_return": 0.01}
        eng.assign_badges({("pre_election_year", "^GSPC"): info, ("santa_claus_rally", "^GSPC"): tested})
        assert tested["q_value"] == pytest.approx(0.04)

    def test_q_values_are_benjamini_hochberg_across_all_tested_windows(self):
        def stat(p, years=30):
            return {"years": years, "p_value": p, "q_value": None, "long_hit_rate": 0.5, "recent_hit_rate": 0.5, "median_return": 0.01}
        summaries = {("santa_claus_rally", "^GSPC"): stat(0.01), ("april_tailwind", "^GSPC"): stat(0.04),
                     ("early_july_bounce", "^GSPC"): stat(0.03), ("pre_holiday_drift", "^GSPC"): stat(0.001, years=5)}
        eng.assign_badges(summaries)
        assert summaries[("santa_claus_rally", "^GSPC")]["q_value"] == pytest.approx(0.03)
        assert summaries[("early_july_bounce", "^GSPC")]["q_value"] == pytest.approx(0.04)
        assert summaries[("april_tailwind", "^GSPC")]["q_value"] == pytest.approx(0.04)
        assert summaries[("pre_holiday_drift", "^GSPC")]["q_value"] is None
        assert summaries[("santa_claus_rally", "^GSPC")]["badge"] == eng.BADGE_SIGNIFICANT
        assert summaries[("april_tailwind", "^GSPC")]["badge"] == eng.BADGE_SIGNIFICANT


class TestCone:
    def rows(self):
        paths = [[0.01, 0.02, 0.03], [0.02, 0.04, 0.06], [-0.01, -0.02, -0.03], [0.0, 0.01]]
        return [{"path": np.log1p(p), "hit": h} for p, h in zip(paths, [1, 1, 0, 0])]

    def test_percentiles_by_session_offset(self):
        cone = eng.cone(self.rows())
        assert [c["session_offset"] for c in cone] == [1, 2, 3]
        first = cone[0]
        assert first["p25"] == pytest.approx(-0.0025) and first["median"] == pytest.approx(0.005) and first["p75"] == pytest.approx(0.0125)
        assert first["failed_median"] == pytest.approx(-0.005)
        assert cone[2]["median"] == pytest.approx(0.03) and cone[2]["failed_median"] == pytest.approx(-0.03)

    def test_the_cone_stops_when_fewer_than_half_the_instances_reach_an_offset(self):
        rows = [{"path": np.log1p([0.01, 0.02, 0.03]), "hit": 1}] + [{"path": np.log1p([0.01, 0.02]), "hit": 1} for _ in range(5)]
        assert [c["session_offset"] for c in eng.cone(rows)] == [1, 2]

    def test_failed_median_is_none_when_every_instance_hit(self):
        rows = [{"path": np.log1p([0.01, 0.02]), "hit": 1} for _ in range(4)]
        assert all(c["failed_median"] is None for c in eng.cone(rows))

    def test_no_rows_give_no_cone(self):
        assert eng.cone([]) == []


def _bucket(window_id, badge="Significant", year=2019):
    return {
        "stats": [{"window_id": window_id, "instances": 20, "years": 20, "first_year": 2000, "last_year": year, "hit_rate": 0.7,
                   "raw_positive_rate": 0.7, "median_return": 0.01, "winsorized_mean": 0.01, "p25_return": 0.0, "p75_return": 0.02,
                   "long_hit_rate": 0.7, "recent_hit_rate": 0.7, "p_value": 0.01, "q_value": 0.02, "badge": badge}],
        "years": [{"window_id": window_id, "start": date(year, 12, 24), "end": date(year + 1, 1, 2), "year": year,
                   "raw_return": 0.01, "abnormal_return": 0.005, "hit": 1}],
        "paths": [{"window_id": window_id, "session_offset": 1, "p25": 0.0, "median": 0.01, "p75": 0.02, "failed_median": None}],
    }


def _count(table, index):
    conn = get_connection()
    try:
        return conn.execute(f"SELECT COUNT(*) FROM {table} WHERE index_ticker = ?", (index,)).fetchone()[0]
    finally:
        conn.close()


class TestSave:
    def test_a_save_replaces_the_rows_of_the_measured_index_only(self):
        eng.save({"^GSPC": _bucket("santa_claus_rally"), "^NDX": _bucket("april_tailwind")})
        eng.save({"^GSPC": _bucket("september_effect", badge="Fading", year=2020)})
        conn = get_connection()
        try:
            gspc = conn.execute("SELECT window_id, badge, computed_at FROM seasonal_window_stats WHERE index_ticker = '^GSPC'").fetchall()
            ndx = conn.execute("SELECT window_id FROM seasonal_window_stats WHERE index_ticker = '^NDX'").fetchall()
        finally:
            conn.close()
        assert [(r[0], r[1]) for r in gspc] == [("september_effect", "Fading")] and gspc[0][2]
        assert [r[0] for r in ndx] == ["april_tailwind"]
        for table in ("seasonal_window_years", "seasonal_window_paths"):
            assert _count(table, "^GSPC") == 1 and _count(table, "^NDX") == 1

    def test_a_save_without_an_index_leaves_its_stored_rows(self):
        eng.save({"^FTSE": _bucket("santa_claus_rally")})
        eng.save({"^GSPC": _bucket("santa_claus_rally")})
        assert _count("seasonal_window_stats", "^FTSE") == 1

    def test_year_rows_are_stored_with_iso_dates(self):
        eng.save({"^GSPC": _bucket("santa_claus_rally")})
        conn = get_connection()
        try:
            row = conn.execute("SELECT start_date, end_date, year, hit FROM seasonal_window_years WHERE index_ticker = '^GSPC'").fetchone()
        finally:
            conn.close()
        assert tuple(row) == ("2019-12-24", "2020-01-02", 2019, 1)


class TestHistoryPath:
    def test_an_unsafe_ticker_has_no_history_path(self, tmp_path, monkeypatch):
        monkeypatch.setattr(eng, "SEASONAL_HISTORY_DIR", tmp_path)
        assert eng.history_path("^GSPC") == tmp_path / (eng.safe_ticker_filename("^GSPC") + ".parquet")
        assert eng.history_path("../etc/passwd") is None


class TestCompute:
    def test_compute_groups_every_measured_window_by_index_and_assigns_badges(self):
        closes = {"^GSPC": plant(random_closes("1975-01-01", "2020-03-31", seed=12, vol=0.008), "santa_claus_rally", 0.02),
                  "^RUT": random_closes("1975-01-01", "2020-03-31", seed=13)}
        per_index = eng.compute(closes)
        assert set(per_index) == {"^GSPC", "^RUT"}
        gspc = {s["window_id"]: s for s in per_index["^GSPC"]["stats"]}
        assert gspc["santa_claus_rally"]["badge"] == eng.BADGE_SIGNIFICANT
        assert "isa_sipp_season" not in gspc and "january_effect" not in gspc
        assert "january_effect" in {s["window_id"] for s in per_index["^RUT"]["stats"]}
        assert all(s["badge"] is not None or WINDOWS_BY_ID[s["window_id"]].kind == eng.BAROMETER for s in gspc.values())
        assert {y["window_id"] for y in per_index["^GSPC"]["years"]} == set(gspc)

    def test_compute_then_save_round_trips_into_the_tables(self):
        per_index = eng.compute({"^GSPC": random_closes("1975-01-01", "2020-03-31", seed=14)})
        eng.save(per_index)
        assert _count("seasonal_window_stats", "^GSPC") == len(per_index["^GSPC"]["stats"])
        assert _count("seasonal_window_years", "^GSPC") == len(per_index["^GSPC"]["years"])
        assert _count("seasonal_window_paths", "^GSPC") == len(per_index["^GSPC"]["paths"])

    def test_an_index_with_no_closes_is_not_measured(self):
        assert eng.compute({}) == {}

    def test_summary_text_names_unrefreshed_and_missing_indices(self):
        text = eng.summary_text({"windows": 40, "measured": ["^GSPC"], "fetch_failed": ["^NDX"], "missing": ["^FTSE"]})
        assert "40 window statistics for 1 index" in text and "^NDX" in text and "^FTSE" in text
