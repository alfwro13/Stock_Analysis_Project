"""Seasonal Windows read side: live state from the exchange calendar, radar, calendar and window detail."""
from datetime import date
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from markets import seasonality_engine as eng
from markets import seasonality_reads as reads
from markets.seasonality_engine import WINDOWS_BY_ID

pytestmark = pytest.mark.restore_tables("seasonal_window_stats", "seasonal_window_years", "seasonal_window_paths")

TODAY = date(2026, 12, 19)
SANTA = WINDOWS_BY_ID["santa_claus_rally"]


@pytest.fixture(autouse=True)
def _names():
    with patch("markets.seasonality_reads.get_index_tickers", return_value={"^GSPC": "S&P 500", "^RUT": "Russell 2000"}):
        yield


@pytest.fixture
def closes():
    dates = pd.bdate_range("2025-01-01", "2026-12-18")
    rng = np.random.default_rng(3)
    series = pd.Series(100 * np.exp(np.cumsum(rng.normal(0.0003, 0.01, len(dates)))), index=dates)
    with patch("markets.seasonality_reads.load_daily_close", side_effect=lambda ticker, cache_only=True: series):
        yield series


def stat_bucket(window_id, badge="Significant"):
    return {
        "stats": [{"window_id": window_id, "instances": 40, "years": 40, "first_year": 1980, "last_year": 2019, "hit_rate": 0.7,
                   "raw_positive_rate": 0.7, "median_return": 0.01, "winsorized_mean": 0.01, "p25_return": 0.0, "p75_return": 0.02,
                   "long_hit_rate": 0.7, "recent_hit_rate": 0.7, "p_value": 0.01, "q_value": 0.02, "badge": badge}],
        "years": [], "paths": [],
    }


def seed(index, *window_ids, extra_years=()):
    bucket = {"stats": [], "years": list(extra_years), "paths": []}
    for window_id in window_ids:
        b = stat_bucket(window_id)
        bucket["stats"] += b["stats"]
        bucket["years"].append({"window_id": window_id, "start": date(2019, 12, 24), "end": date(2020, 1, 2), "year": 2019,
                                "raw_return": 0.01, "abnormal_return": 0.005, "hit": 1})
        bucket["paths"].append({"window_id": window_id, "session_offset": 1, "p25": 0.0, "median": 0.01, "p75": 0.02, "failed_median": -0.01})
    eng.save({index: bucket})


class TestLiveState:
    def test_an_upcoming_window_counts_sessions_around_the_exchange_holiday(self):
        state = reads.live_state(SANTA, "^GSPC", TODAY)
        assert state["status"] == "upcoming"
        assert state["text"] == "Opens in 4 sessions (Thu 24 Dec 2026)"
        assert state["next"]["sessions_until"] == 4 and state["next"]["sessions"] == 7
        assert state["next"]["start"] == "2026-12-24" and state["next"]["end"] == "2027-01-05"

    def test_a_window_opening_next_session_is_singular(self):
        state = reads.live_state(SANTA, "^GSPC", date(2026, 12, 23))
        assert state["text"] == "Opens in 1 session (Thu 24 Dec 2026)"

    @pytest.mark.parametrize("today,text", [(date(2026, 12, 24), "Day 1 of 7"), (date(2026, 12, 29), "Day 3 of 7"), (date(2027, 1, 5), "Day 7 of 7")])
    def test_an_active_window_says_which_day_it_is_on(self, today, text):
        state = reads.live_state(SANTA, "^GSPC", today)
        assert state["status"] == "active" and state["text"] == text

    def test_a_holiday_and_a_weekend_inside_the_window_do_not_count_as_days(self):
        state = reads.live_state(SANTA, "^GSPC", date(2026, 12, 26))
        assert state["status"] == "active" and state["day"] == 1 and state["text"] == "Day 1 of 7"

    def test_the_previous_occurrence_is_reported(self):
        state = reads.live_state(SANTA, "^GSPC", TODAY)
        assert state["previous"]["end"].startswith("2026-01")

    def test_a_year_long_window_is_shown_whole(self):
        state = reads.live_state(WINDOWS_BY_ID["pre_election_year"], "^GSPC", date(2026, 12, 23))
        assert (state["next"]["start"], state["next"]["end"], state["next"]["sessions"]) == ("2027-01-04", "2027-12-31", 251)

    @pytest.mark.parametrize("today", [date(2026, 1, 5), date(2026, 6, 30), date(2026, 12, 31)])
    def test_no_window_is_cut_short_by_the_end_of_the_calendar(self, today):
        far = pd.bdate_range("2025-01-01", "2032-12-31")
        with patch("time_engine.exchange_sessions", side_effect=lambda exchange, start, end: [d.date() for d in pd.bdate_range(start, end)]):
            for window in (w for w in eng.SEASONAL_WINDOWS if w.rule != "election"):
                known, full = reads.live_state(window, window.indices[0], today), reads.live_state(window, window.indices[0], today, far)
                assert (known.get("next"), known.get("end")) == (full.get("next"), full.get("end")), window.id

    def test_dates_with_no_occurrence_give_an_unknown_status(self):
        dates = pd.bdate_range("2026-03-02", "2026-03-31")
        state = reads.live_state(SANTA, "^GSPC", date(2026, 3, 10), dates)
        assert state["status"] == "unknown" and "text" not in state


class TestRadar:
    def test_open_and_soon_to_open_windows_are_listed_active_first(self, closes):
        seed("^GSPC", "santa_claus_rally", "best_six_months")
        data = reads.radar(TODAY)
        names = [c["name"] for c in data["cards"]]
        assert names[0] == "Best Six Months"
        by_name = {c["name"]: c for c in data["cards"]}
        assert by_name["Santa Claus Rally"]["state"]["text"] == "Opens in 4 sessions (Thu 24 Dec 2026)"
        assert by_name["Best Six Months"]["state"]["status"] == "active"
        assert by_name["Santa Claus Rally"]["stats"]["badge"] == "Significant"
        assert by_name["Santa Claus Rally"]["index_name"] == "S&P 500"
        assert "Sell in May" not in by_name and "September Effect" not in by_name and "February Slump" not in by_name
        assert not any(c["kind"] == "barometer" for c in data["cards"])
        assert data["computed_at"] and data["horizon_sessions"] == 20

    def test_an_active_card_carries_the_current_occurrences_return(self, closes):
        data = reads.radar(TODAY)
        card = next(c for c in data["cards"] if c["name"] == "Best Six Months")
        before = closes[closes.index < "2026-11-02"].iloc[-1]
        assert card["current"]["through"] == "2026-12-18"
        assert card["current"]["return"] == pytest.approx(closes.iloc[-1] / before - 1)
        assert card["current"]["points"][0]["session_offset"] == 1

    def test_a_window_without_stored_statistics_still_shows_with_stats_none(self, closes):
        data = reads.radar(TODAY)
        assert next(c for c in data["cards"] if c["name"] == "Santa Claus Rally")["stats"] is None
        assert data["computed_at"] is None

    def test_cards_carry_the_info_only_flag(self, closes):
        data = reads.radar(TODAY)
        assert all(c["info_only"] is (c["window_id"] == "pre_election_year") for c in data["cards"])


class TestRadarUntilDays:
    def test_a_window_opening_inside_the_calendar_day_horizon_is_listed_and_one_beyond_is_not(self, closes):
        near = reads.radar(TODAY, until_days=5)
        assert "Santa Claus Rally" in [c["name"] for c in near["cards"]]
        far = reads.radar(TODAY, until_days=4)
        assert "Santa Claus Rally" not in [c["name"] for c in far["cards"]]

    def test_zero_days_keeps_only_the_open_windows(self, closes):
        cards = reads.radar(TODAY, until_days=0)["cards"]
        assert cards and all(c["state"]["status"] == "active" for c in cards)

    def test_a_long_horizon_reaches_windows_beyond_the_session_horizon(self, closes):
        default = {c["name"] for c in reads.radar(TODAY)["cards"]}
        wide = {c["name"] for c in reads.radar(TODAY, until_days=200)["cards"]}
        assert default < wide

    def test_the_default_horizon_stays_in_sessions(self, closes):
        assert reads.radar(TODAY, until_days=None) == reads.radar(TODAY)


class TestStoredStats:
    def test_keys_are_window_and_index_pairs_with_public_figures(self):
        seed("^GSPC", "santa_claus_rally")
        seed("^FTSE", "santa_claus_rally")
        stats = reads.stored_stats()
        assert {("santa_claus_rally", "^GSPC"), ("santa_claus_rally", "^FTSE")} <= set(stats)
        figures = stats[("santa_claus_rally", "^GSPC")]
        assert figures["badge"] == "Significant" and figures["hit_rate"] == 0.7 and figures["computed_at"]
        assert "window_id" not in figures

    def test_no_stored_statistics_give_an_empty_mapping(self):
        assert reads.stored_stats() == {}


class TestCalendar:
    def test_every_window_measured_on_the_index_is_listed_with_barometers_apart(self, closes):
        seed("^GSPC", "santa_claus_rally")
        data = reads.calendar("^GSPC", TODAY)
        ids = {c["window_id"] for c in data["windows"]}
        assert "santa_claus_rally" in ids and "isa_sipp_season" not in ids and "january_effect" not in ids
        assert {c["window_id"] for c in data["barometers"]} == {"santa_claus_barometer", "first_five_days", "january_barometer"}
        assert data["index_name"] == "S&P 500" and data["today"] == "2026-12-19"
        assert any(i["index"] == "^FTMC" for i in data["indices"])

    def test_a_relative_window_names_its_benchmark(self, closes):
        data = reads.calendar("^RUT", TODAY)
        card = next(c for c in data["windows"] if c["window_id"] == "january_effect")
        assert card["benchmark"] == "^GSPC"

    def test_a_barometer_reading_splits_the_years_by_the_signal(self, closes):
        years = [{"window_id": "santa_claus_barometer", "start": date(2000 + i, 12, 24), "end": date(2001 + i, 1, 2), "year": 2000 + i,
                  "raw_return": raw, "abnormal_return": rest, "hit": 1}
                 for i, (raw, rest) in enumerate([(0.01, 0.05), (0.02, 0.03), (0.01, -0.02), (-0.01, -0.04)])]
        eng.save({"^GSPC": {"stats": [], "years": years, "paths": []}})
        card = next(c for c in reads.calendar("^GSPC", TODAY)["barometers"] if c["window_id"] == "santa_claus_barometer")
        reading = card["reading"]
        assert reading["after_up"]["count"] == 3 and reading["after_up"]["rest_up_rate"] == pytest.approx(2 / 3)
        assert reading["after_down"]["count"] == 1 and reading["after_down"]["rest_up_rate"] == 0
        assert reading["this_year"]["complete"] is True

    def test_an_unknown_index_is_refused(self):
        with pytest.raises(reads.UnknownSeasonalWindow):
            reads.calendar("^ZZZ", TODAY)


class TestWindowDetail:
    def test_detail_carries_years_cone_current_path_and_the_other_indices(self, closes):
        seed("^GSPC", "best_six_months")
        detail = reads.window_detail("best_six_months", "^GSPC", TODAY)
        assert detail["years"][0]["year"] == 2019 and detail["cone"][0]["session_offset"] == 1
        assert detail["current"]["active"] is True and detail["current"]["start"] == "2026-11-02"
        assert {i["index"] for i in detail["other_indices"]} >= {"^GSPC", "^FTSE"}
        assert detail["stats"]["badge"] == "Significant" and detail["usual"]

    def test_a_window_not_yet_open_shows_the_previous_occurrence(self, closes):
        detail = reads.window_detail("santa_claus_rally", "^GSPC", TODAY)
        assert detail["state"]["status"] == "upcoming"
        assert detail["current"] is None or detail["current"]["active"] is False

    @pytest.mark.parametrize("window_id,index", [("nope", "^GSPC"), ("santa_claus_rally", "^ZZZ"), ("isa_sipp_season", "^GSPC")])
    def test_an_unknown_window_or_a_window_not_measured_on_the_index_is_refused(self, window_id, index):
        with pytest.raises(reads.UnknownSeasonalWindow):
            reads.window_detail(window_id, index, TODAY)
