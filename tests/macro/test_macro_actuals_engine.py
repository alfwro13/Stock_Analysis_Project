"""
tests/macro/test_macro_actuals_engine.py  ── MACRO ACTUALS ENGINE

Tests for the released events' actuals from FRED vintages, ONS and the Bank of England:

  _series_as_of()           — the first vintage published on or after the release day
  resolve_actual()          — a release's result from its source series
  has_actual_source()       — which events carry a source
  _load_actual_series()     — one read per source series
  fill_released_actuals()   — DB fill of the released events still without an actual
  backfill_release_history() — the one-time store of past releases from LSE Data
"""

import logging
import os
import sqlite3
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import pandas as pd
import pytest

from constants import MACRO_ACTUALS_BACKFILL_DAYS
from data_sources import gate as gate_module
from data_sources import lsedata, provenance
from data_sources.gate import ProviderGate
from data_sources.types import Dataset
from db.database import get_connection
from macro.macro_actuals_engine import (
    ACTUAL_SOURCES, LSEDATA_COUNTRIES, LSEDATA_EVENTS, _load_actual_series, _series_as_of, actual_due_at, backfill_release_history, fill_released_actuals, has_actual_source, resolve_actual,
)
from macro.macro_calendar_engine import upsert_calendar_events
from tests.data_sources.test_lsedata import KEY, LIMITS
from time_engine import parse_stored_utc

pytestmark = pytest.mark.restore_tables("macro_calendar")

_CAL_DDL = """
    CREATE TABLE macro_calendar (
        event_id          TEXT PRIMARY KEY,
        event_date        TEXT,
        currency          TEXT,
        impact            TEXT,
        event_name        TEXT,
        forecast_val      REAL,
        previous_val      REAL,
        actual_val        REAL,
        post_event_spy_gap REAL,
        is_event_passed   INTEGER DEFAULT 0,
        alert_dispatched  INTEGER DEFAULT 0,
        forecast_text     TEXT,
        previous_text     TEXT,
        actual_text       TEXT
    )
"""


@pytest.fixture
def cal_db_path(tmp_path):
    """Temp-file SQLite DB so tests can open a fresh connection after upsert closes its own."""
    db_file = tmp_path / "cal_test.db"
    conn = sqlite3.connect(str(db_file))
    conn.execute(_CAL_DDL)
    conn.commit()
    conn.close()
    return str(db_file)


def _make_row(event_id="abc", actual=None):
    return (event_id, "2026-06-07 08:30:00", "USD", "High", "CPI", 3.1, 3.0, actual, None, 0, 0, None, None, None)


def _utc(year, month, day, hour=12):
    return datetime(year, month, day, hour, tzinfo=timezone.utc)


FOREVER = date(9999, 12, 31)


def _vint(period, start, value, end=FOREVER):
    freq = "Q" if "Q" in period else "M"
    return (pd.Period(period, freq), start, end, value)


def _spec(currency, name):
    return ACTUAL_SOURCES[(currency, name)]


def _month_before(moment):
    return pd.Period(moment.strftime("%Y-%m"), "M") - 1


class TestSeriesAsOf:

    def test_the_earliest_vintage_on_or_after_the_release_day_is_used(self):
        rows = [
            _vint("2026Q3", date(2026, 10, 29), 2.1, end=date(2026, 11, 25)),
            _vint("2026Q3", date(2026, 11, 26), 2.3, end=date(2026, 12, 22)),
            _vint("2026Q3", date(2026, 12, 23), 2.5),
        ]
        assert _series_as_of({"S": rows}, "S", date(2026, 11, 26)) == {pd.Period("2026Q3", "Q"): 2.3}
        assert _series_as_of({"S": rows}, "S", date(2026, 10, 29)) == {pd.Period("2026Q3", "Q"): 2.1}

    def test_a_vintage_starting_the_day_after_the_release_day_is_used(self):
        rows = [_vint("2026-10", date(2026, 11, 19), 4.2)]
        assert _series_as_of({"S": rows}, "S", date(2026, 11, 18)) == {pd.Period("2026-10", "M"): 4.2}

    def test_no_vintage_yet_is_empty(self):
        rows = [_vint("2026-09", date(2026, 10, 10), 4.1)]
        assert _series_as_of({"S": rows}, "S", date(2026, 11, 6)) == {}
        assert _series_as_of({"S": []}, "S", date(2026, 11, 6)) == {}
        assert _series_as_of({}, "S", date(2026, 11, 6)) == {}

    def test_the_vintage_holds_every_period_in_force_on_its_first_day(self):
        rows = [
            _vint("2026-09", date(2026, 10, 10), 100.0, end=date(2026, 11, 5)),
            _vint("2026-09", date(2026, 11, 6), 100.2),
            _vint("2026-10", date(2026, 11, 6), 100.5),
        ]
        assert _series_as_of({"S": rows}, "S", date(2026, 11, 6)) == {pd.Period("2026-09", "M"): 100.2, pd.Period("2026-10", "M"): 100.5}

    def test_a_print_that_repeated_the_last_estimate_uses_the_vintage_in_force_on_the_release_day(self):
        rows = [_vint("2030Q1", date(2030, 1, 1), 1.0, end=date(2030, 4, 9)), _vint("2030Q1", date(2030, 4, 10), 1.2)]
        quarter = pd.Period("2030Q1", "Q")
        assert _series_as_of({"S": rows}, "S", date(2030, 3, 28)) == {quarter: 1.0}
        assert _series_as_of({"S": rows}, "S", date(2030, 4, 3)) == {quarter: 1.2}
        assert _series_as_of({"S": rows}, "S", date(2030, 4, 5)) == {quarter: 1.2}
        assert _series_as_of({"S": rows}, "S", date(2030, 4, 11)) == {}

    def test_plain_series_are_returned_as_they_are(self):
        assert _series_as_of({"D7G7": {pd.Period("2026-10", "M"): 3.6}}, "D7G7", date(2026, 11, 18)) == {pd.Period("2026-10", "M"): 3.6}
        assert _series_as_of({}, "D7G7", date(2026, 11, 18)) == {}

    def test_a_derived_series_is_the_difference_of_the_same_vintage(self):
        data = {
            "RSAFS": [_vint("2026-10", date(2026, 11, 17), 700.0), _vint("2026-09", date(2026, 11, 17), 690.0)],
            "RSMVPD": [_vint("2026-10", date(2026, 11, 17), 120.0)],
        }
        assert _series_as_of(data, "RSAFS-RSMVPD", date(2026, 11, 17)) == {pd.Period("2026-10", "M"): 580.0}


GROWTH = "A191RL1Q225SBEA"
RELEASE = date(2026, 12, 23)
BEFORE_RELEASE = date(2026, 12, 22)


def _growth():
    return [_vint("2026Q3", date(2026, 11, 25), 4.3)]


def _levels(q2=24407.0, q3=24663.360, start=RELEASE, end=FOREVER):
    return [_vint("2026Q2", start, q2, end=end), _vint("2026Q3", start, q3, end=end)]


class TestRepeatedGdpPrint:

    def _final(self, data):
        return resolve_actual(_spec("USD", "Final GDP q/q"), _utc(2026, 12, 23, 13), data)

    def test_the_estimate_in_force_is_the_actual_when_the_released_levels_give_the_same_growth(self):
        levels = _levels(q2=24300.0, start=date(2026, 11, 25), end=BEFORE_RELEASE) + _levels()
        assert self._final({GROWTH: _growth(), "GDPC1": levels}) == 4.3

    @pytest.mark.parametrize("levels", [
        [],
        _levels(start=date(2026, 11, 25), end=BEFORE_RELEASE),
        _levels(start=date(2026, 11, 25)),
        _levels(q2=24300.0),
        [_vint("2026Q3", RELEASE, 24663.360)],
    ], ids=["no_levels", "ended_before_release", "no_vintage_since_release", "other_growth", "previous_quarter_missing"])
    def test_an_unconfirmed_repeat_stays_empty(self, levels):
        assert self._final({GROWTH: _growth(), "GDPC1": levels}) is None

    def test_without_the_level_series_it_stays_empty(self):
        assert self._final({GROWTH: _growth()}) is None

    def test_an_advance_print_stays_empty_while_the_growth_series_lacks_the_new_quarter(self):
        release = date(2027, 1, 28)
        data = {GROWTH: _growth(), "GDPC1": _levels(start=release) + [_vint("2026Q4", release, 24900.0)]}
        assert resolve_actual(_spec("USD", "Advance GDP q/q"), _utc(2027, 1, 28, 13), data) is None

    def test_only_us_gdp_growth_is_confirmed_by_the_levels(self):
        data = {"S": _growth(), "UNRATE": [_vint("2026-11", date(2026, 12, 4), 4.3)], "GDPC1": _levels()}
        assert _series_as_of(data, "S", RELEASE) == {}
        assert resolve_actual(_spec("USD", "Unemployment Rate"), _utc(2026, 12, 23, 13), data) is None


class TestResolveActual:

    def test_month_over_month_reads_the_month_before_the_release_month(self):
        data = {"CPIAUCSL": [_vint("2026-09", date(2026, 11, 18), 100.0), _vint("2026-10", date(2026, 11, 18), 100.3), _vint("2026-11", date(2026, 11, 18), 150.0)]}
        assert resolve_actual(_spec("USD", "CPI m/m"), _utc(2026, 11, 18, 13), data) == pytest.approx(0.3)

    def test_year_over_year_compares_the_same_month_a_year_earlier(self):
        data = {"CPIAUCNS": [_vint("2025-10", date(2025, 11, 13), 100.0), _vint("2026-09", date(2026, 11, 18), 90.0), _vint("2026-10", date(2026, 11, 18), 103.6)]}
        assert resolve_actual(_spec("USD", "CPI y/y"), _utc(2026, 11, 18, 13), data) == pytest.approx(3.6)

    def test_a_january_release_reads_december_of_the_previous_year(self):
        data = {"CPIAUCSL": [_vint("2026-11", date(2027, 1, 13), 100.0), _vint("2026-12", date(2027, 1, 13), 99.0)]}
        assert resolve_actual(_spec("USD", "CPI m/m"), _utc(2027, 1, 13, 13), data) == pytest.approx(-1.0)

    def test_a_level_series_is_returned_as_published(self):
        data = {"UNRATE": [_vint("2026-10", date(2026, 11, 6), 4.2)]}
        assert resolve_actual(_spec("USD", "Unemployment Rate"), _utc(2026, 11, 6, 13), data) == 4.2
        assert resolve_actual(_spec("GBP", "CPI y/y"), _utc(2026, 11, 18, 7), {"D7G7": {pd.Period("2026-10", "M"): 3.6}}) == 3.6

    @pytest.mark.parametrize("released, value", [((2026, 11, 25), 189_000.0), ((2026, 12, 3), 181_000.0), ((2026, 12, 10), None)])
    def test_us_jobless_claims_read_the_first_print_of_the_week_before_the_release(self, released, value):
        def week(ending, start, claims, end=FOREVER):
            return (pd.Period(ending, "W"), start, end, claims)
        data = {"ICSA": [
            week("2026-11-14", date(2026, 11, 25), 202_000.0),
            week("2026-11-21", date(2026, 11, 25), 189_000.0, end=date(2026, 12, 2)), week("2026-11-21", date(2026, 12, 3), 191_000.0),
            week("2026-11-28", date(2026, 12, 3), 181_000.0),
        ]}
        assert resolve_actual(_spec("USD", "Unemployment Claims"), _utc(*released, 13), data) == value

    def test_payroll_change_is_in_persons_from_thousands(self):
        data = {"PAYEMS": [_vint("2026-09", date(2026, 11, 6), 159_000.0), _vint("2026-10", date(2026, 11, 6), 159_065.0)]}
        assert resolve_actual(_spec("USD", "Non-Farm Employment Change"), _utc(2026, 11, 6, 13), data) == 65_000.0

    def test_uk_claimant_count_change_is_in_persons_from_thousands(self):
        data = {"BCJD": {pd.Period("2026-09", "M"): 1600.0, pd.Period("2026-10", "M"): 1623.4}}
        assert resolve_actual(_spec("GBP", "Claimant Count Change"), _utc(2026, 11, 18, 7), data) == 23_400.0

    def test_uk_unemployment_rate_is_the_window_centred_three_months_before_the_release_month(self):
        data = {"MGSX": {pd.Period("2026-08", "M"): 4.6, pd.Period("2026-09", "M"): 4.7, pd.Period("2026-10", "M"): 9.9}}
        assert resolve_actual(_spec("GBP", "Unemployment Rate"), _utc(2026, 12, 15, 7), data) == 4.7

    def test_uk_average_earnings_is_the_window_ending_two_months_before_the_release_month(self):
        data = {"KAC3": {pd.Period("2026-09", "M"): 3.6, pd.Period("2026-10", "M"): 3.3, pd.Period("2026-11", "M"): 9.9}}
        assert resolve_actual(_spec("GBP", "Average Earnings Index 3m/y"), _utc(2026, 12, 15, 7), data) == 3.3

    def test_uk_labour_actuals_stay_empty_until_ons_holds_the_reference_month(self):
        assert resolve_actual(_spec("GBP", "Unemployment Rate"), _utc(2026, 12, 15, 7), {"MGSX": {pd.Period("2026-08", "M"): 4.6}}) is None
        assert resolve_actual(_spec("GBP", "Average Earnings Index 3m/y"), _utc(2026, 12, 15, 7), {"KAC3": {pd.Period("2026-09", "M"): 3.6}}) is None

    def test_a_flat_series_gives_zero_not_negative_zero(self):
        data = {"PPIFIS": [_vint("2026-09", date(2026, 11, 13), 100.0), _vint("2026-10", date(2026, 11, 13), 99.99)]}
        result = resolve_actual(_spec("USD", "PPI m/m"), _utc(2026, 11, 13, 13), data)
        assert result == 0.0 and str(result) == "0.0"

    def test_a_month_the_source_has_not_published_is_none_never_an_older_month(self):
        data = {"CPIAUCSL": [_vint("2026-08", date(2026, 11, 18), 99.0), _vint("2026-09", date(2026, 11, 18), 100.0)]}
        assert resolve_actual(_spec("USD", "CPI m/m"), _utc(2026, 11, 18, 13), data) is None

    def test_a_missing_prior_month_is_none(self):
        data = {"CPIAUCSL": [_vint("2026-10", date(2026, 11, 18), 100.3)]}
        assert resolve_actual(_spec("USD", "CPI m/m"), _utc(2026, 11, 18, 13), data) is None
        assert resolve_actual(_spec("USD", "CPI m/m"), _utc(2026, 11, 18, 13), {}) is None

    def test_a_pre_release_vintage_holding_the_period_is_never_used(self):
        advance = _vint("2026Q3", date(2026, 10, 29), 2.1, end=date(2026, 11, 25))
        spec = _spec("USD", "Prelim GDP q/q")
        event = _utc(2026, 11, 26, 13)
        assert resolve_actual(spec, event, {"A191RL1Q225SBEA": [advance]}) is None
        assert resolve_actual(spec, event, {"A191RL1Q225SBEA": [advance, _vint("2026Q3", date(2026, 11, 26), 2.3)]}) == 2.3

    def test_a_late_fill_stores_the_first_print_not_the_latest_revision(self):
        data = {"UNRATE": [
            _vint("2026-10", date(2026, 11, 6), 4.2, end=date(2026, 12, 3)),
            _vint("2026-10", date(2026, 12, 4), 4.3, end=date(2027, 1, 8)),
            _vint("2026-10", date(2027, 1, 9), 4.4),
        ]}
        assert resolve_actual(_spec("USD", "Unemployment Rate"), _utc(2026, 11, 6, 13), data) == 4.2

    def test_the_release_day_is_the_new_york_date_of_the_event(self):
        data = {"UNRATE": [_vint("2026-10", date(2026, 11, 5), 4.1, end=date(2026, 11, 5)), _vint("2026-10", date(2026, 11, 6), 4.2)]}
        assert resolve_actual(_spec("USD", "Unemployment Rate"), _utc(2026, 11, 6, 1), data) == 4.1

    @pytest.mark.parametrize("month, year, quarter", [(10, 2026, "2026Q3"), (11, 2026, "2026Q3"), (12, 2026, "2026Q3"), (1, 2027, "2026Q4"), (4, 2027, "2027Q1")])
    def test_gdp_releases_read_the_quarter_before_the_release_month(self, month, year, quarter):
        data = {"A191RL1Q225SBEA": [_vint(quarter, date(year, month, 27), 2.7)]}
        assert resolve_actual(_spec("USD", "Advance GDP q/q"), _utc(year, month, 27, 13), data) == 2.7

    def test_uk_gdp_reads_two_months_before_the_release_month(self):
        data = {"ECYX": {pd.Period("2026-08", "M"): 0.2, pd.Period("2026-09", "M"): 0.9}}
        assert resolve_actual(_spec("GBP", "GDP m/m"), _utc(2026, 10, 15, 6), data) == 0.2
        assert resolve_actual(_spec("GBP", "GDP m/m"), _utc(2026, 11, 13, 6), data) == 0.9
        assert resolve_actual(_spec("GBP", "GDP m/m"), _utc(2026, 12, 11, 6), data) is None

    def test_core_retail_sales_is_the_month_over_month_of_the_difference(self):
        data = {
            "RSAFS": [_vint("2026-09", date(2026, 11, 17), 700.0), _vint("2026-10", date(2026, 11, 17), 710.0)],
            "RSMVPD": [_vint("2026-09", date(2026, 11, 17), 100.0), _vint("2026-10", date(2026, 11, 17), 105.0)],
        }
        assert resolve_actual(_spec("USD", "Core Retail Sales m/m"), _utc(2026, 11, 17, 13), data) == round((605 / 600 - 1) * 100, 1)
        assert resolve_actual(_spec("USD", "Retail Sales m/m"), _utc(2026, 11, 17, 13), data) == round((710 / 700 - 1) * 100, 1)

    def test_the_fed_rate_is_the_value_on_the_day_after_the_decision(self):
        spec = _spec("USD", "Federal Funds Rate")
        assert resolve_actual(spec, _utc(2026, 9, 16, 19), {"DFEDTARU": {date(2026, 9, 16): 3.75, date(2026, 9, 17): 4.0}}) == 4.0
        assert resolve_actual(spec, _utc(2026, 9, 16, 19), {"DFEDTARU": {date(2026, 9, 16): 3.75}}) is None

    def test_the_bank_rate_is_the_value_on_the_decision_day(self):
        spec = _spec("GBP", "Official Bank Rate")
        assert resolve_actual(spec, _utc(2026, 11, 5, 12), {"IUDBEDR": {date(2026, 11, 4): 3.75, date(2026, 11, 5): 4.0}}) == 4.0

    @pytest.mark.parametrize("released, due", [
        (_utc(2026, 12, 17, 12), _utc(2026, 12, 18, 14)),
        (_utc(2026, 7, 30, 11), _utc(2026, 7, 31, 13)),
        (_utc(2026, 12, 18, 12), _utc(2026, 12, 21, 14)),
        (_utc(2026, 12, 24, 12), _utc(2026, 12, 29, 14)),
    ])
    def test_the_bank_rate_is_due_on_the_next_london_working_day(self, released, due):
        assert actual_due_at("GBP", "Official Bank Rate", released) == due

    def test_any_other_actual_is_due_at_its_release(self):
        for key in (("USD", "Federal Funds Rate"), ("GBP", "CPI y/y"), ("USD", "ISM Services PMI")):
            assert actual_due_at(*key, _utc(2026, 12, 17, 12)) == _utc(2026, 12, 17, 12)

    def test_has_actual_source_names_the_sourced_events_only(self):
        for key in (("USD", "CPI y/y"), ("GBP", "CPI y/y"), ("USD", "PPI m/m"), ("USD", "Final GDP q/q"), ("GBP", "GDP m/m"), ("GBP", "Claimant Count Change")):
            assert has_actual_source(*key)
        assert not has_actual_source("USD", "FOMC Meeting Minutes")
        assert not has_actual_source("GBP", "Unknown Event")

    def test_every_spec_is_a_four_tuple_with_a_known_source_and_reference(self):
        for spec in ACTUAL_SOURCES.values():
            assert len(spec) == 4
            assert spec[0] in {"alfred", "fred", "ons", "boe"}
            assert spec[3] in {"W-1", "M-1", "M-2", "M-3", "Q-1", "D+1", "D+0"}


class TestLoadActualSeries:

    def _load(self, specs, since=None, now=None, fred_key="key", vintages=None, ons=None):
        since = since or _utc(2026, 1, 10)
        now = now or _utc(2026, 11, 19)
        with patch.dict(os.environ, {"FRED_API_KEY": fred_key}), patch("macro.macro_actuals_engine.get_retry_session"), \
                patch("macro.macro_actuals_engine.fetch_fred_vintages", return_value=vintages or []) as fv, \
                patch("macro.macro_actuals_engine.fetch_fred_api", return_value=pd.DataFrame()) as fa, \
                patch("macro.macro_actuals_engine.fetch_ons_observations", return_value=ons or {}) as fo, \
                patch("macro.macro_actuals_engine.fetch_boe_data", return_value=pd.DataFrame()) as fb:
            data = _load_actual_series(specs, since, now)
        return data, fv, fa, fo, fb

    def test_without_a_fred_key_it_warns_and_reads_no_fred_series(self, caplog):
        specs = {_spec("USD", "CPI m/m"), _spec("USD", "Federal Funds Rate"), _spec("GBP", "CPI y/y")}
        with caplog.at_level(logging.WARNING):
            data, fv, fa, fo, _ = self._load(specs, fred_key="", ons={pd.Period("2026-10", "M"): 3.6})
        fv.assert_not_called()
        fa.assert_not_called()
        assert "FRED_API_KEY is not configured" in caplog.text
        assert data == {"D7G7": {pd.Period("2026-10", "M"): 3.6}}

    def test_each_series_is_fetched_once_even_when_several_events_share_it(self):
        specs = {_spec("USD", "Advance GDP q/q"), _spec("USD", "Prelim GDP q/q"), _spec("USD", "Final GDP q/q"), _spec("USD", "CPI m/m")}
        _, fv, _, _, _ = self._load(specs)
        assert sorted(call.args[1] for call in fv.call_args_list) == ["A191RL1Q225SBEA", "CPIAUCSL", "GDPC1"]

    def test_vintage_windows_start_a_week_before_since_and_500_days_of_observations_earlier(self):
        _, fv, _, _, _ = self._load({_spec("USD", "Unemployment Rate")}, since=_utc(2026, 1, 10))
        call = fv.call_args
        assert call.args[2] == "M"
        assert call.args[3] == date(2026, 1, 10) - timedelta(days=500)
        assert call.args[4] == date(2026, 1, 3)
        assert call.args[5] == "key"

    def test_quarterly_series_are_read_with_the_quarterly_frequency(self):
        _, fv, _, _, _ = self._load({_spec("USD", "Advance GDP q/q")})
        assert {call.args[1]: call.args[2] for call in fv.call_args_list} == {"A191RL1Q225SBEA": "Q", "GDPC1": "Q"}

    def test_real_gdp_levels_are_not_read_without_a_gdp_event(self):
        _, fv, _, _, _ = self._load({_spec("USD", "CPI m/m"), _spec("GBP", "GDP m/m")})
        assert [call.args[1] for call in fv.call_args_list] == ["CPIAUCSL"]

    def test_a_derived_series_fetches_its_parts_and_not_the_combined_name(self):
        data, fv, _, _, _ = self._load({_spec("USD", "Core Retail Sales m/m")}, vintages=[_vint("2026-10", date(2026, 11, 17), 1.0)])
        assert sorted(call.args[1] for call in fv.call_args_list) == ["RSAFS", "RSMVPD"]
        assert set(data) == {"RSAFS", "RSMVPD"}

    def test_a_shared_part_of_a_derived_series_is_fetched_once(self):
        _, fv, _, _, _ = self._load({_spec("USD", "Core Retail Sales m/m"), _spec("USD", "Retail Sales m/m")})
        assert sorted(call.args[1] for call in fv.call_args_list) == ["RSAFS", "RSMVPD"]

    def test_each_ons_series_is_read_once(self):
        specs = {_spec("GBP", "CPI y/y"), _spec("GBP", "GDP m/m"), _spec("GBP", "Claimant Count Change"),
                 _spec("GBP", "Unemployment Rate"), _spec("GBP", "Average Earnings Index 3m/y")}
        _, fv, _, fo, _ = self._load(specs)
        fv.assert_not_called()
        assert sorted(call.args[1] for call in fo.call_args_list) == ["BCJD", "D7G7", "ECYX", "KAC3", "MGSX"]

    def test_the_fed_rate_is_keyed_by_observation_date_and_the_bank_rate_is_read_without_lag(self):
        fed = pd.DataFrame({"DFEDTARU": [3.75, 4.0]}, index=pd.to_datetime(["2026-09-16", "2026-09-17"]))
        boe = pd.DataFrame({"IUDBEDR": [4.0]}, index=pd.to_datetime(["2026-11-05"]))
        with patch.dict(os.environ, {"FRED_API_KEY": "key"}), patch("macro.macro_actuals_engine.get_retry_session"), \
                patch("macro.macro_actuals_engine.fetch_fred_api", return_value=fed), \
                patch("macro.macro_actuals_engine.fetch_boe_data", return_value=boe) as boe_read:
            data = _load_actual_series({_spec("USD", "Federal Funds Rate"), _spec("GBP", "Official Bank Rate")}, _utc(2026, 11, 1), _utc(2026, 11, 6))
        assert data == {"DFEDTARU": {date(2026, 9, 16): 3.75, date(2026, 9, 17): 4.0}, "IUDBEDR": {date(2026, 11, 5): 4.0}}
        assert boe_read.call_args.kwargs["lag_days"] == 0
        assert boe_read.call_args.args[2] == _utc(2026, 10, 25)

    def test_only_the_sources_an_event_needs_are_read(self):
        _, fv, fa, fo, fb = self._load({_spec("GBP", "CPI y/y")})
        fv.assert_not_called()
        fa.assert_not_called()
        fb.assert_not_called()
        fo.assert_called_once()


class TestFillReleasedActuals:

    def _conn(self, db_path):
        def connect():
            conn = sqlite3.connect(db_path)
            conn.row_factory = sqlite3.Row
            return conn
        return connect

    def _stamp(self, days_ago):
        return (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime("%Y-%m-%d %H:%M:%S")

    def _seed(self, db_path, rows):
        conn = sqlite3.connect(db_path)
        conn.executemany("INSERT INTO macro_calendar (event_id, event_date, currency, impact, event_name, actual_val, actual_text) VALUES (?, ?, ?, 'High', ?, ?, ?)", rows)
        conn.commit()
        conn.close()

    def _unrate(self, days_ago, value):
        event = datetime.now(timezone.utc) - timedelta(days=days_ago)
        return _vint(str(_month_before(event)), event.date(), value)

    def _actuals(self, db_path):
        conn = sqlite3.connect(db_path)
        out = dict(conn.execute("SELECT event_id, actual_val FROM macro_calendar").fetchall())
        conn.close()
        return out

    def test_released_events_still_without_an_actual_get_it_and_nothing_else_changes(self, cal_db_path):
        backfill_stamp = self._stamp(40)
        self._seed(cal_db_path, [
            ("rate", self._stamp(1), "USD", "Unemployment Rate", None, None),
            ("backfill", backfill_stamp, "USD", "Unemployment Rate", None, None),
            ("speech", self._stamp(1), "USD", "Fed Chairman Warsh Speaks", None, None),
            ("known", self._stamp(1), "USD", "CPI y/y", 3.3, None),
            ("beyond", self._stamp(MACRO_ACTUALS_BACKFILL_DAYS + 5), "USD", "Unemployment Rate", None, None),
            ("future", self._stamp(-1), "USD", "Unemployment Rate", None, None),
            ("split", self._stamp(1), "GBP", "Official Bank Rate", None, "6-0-3"),
        ])
        with patch("macro.macro_actuals_engine.get_connection", side_effect=self._conn(cal_db_path)), \
                patch("macro.macro_actuals_engine._load_actual_series", return_value={"UNRATE": [self._unrate(1, 4.2), self._unrate(40, 4.4)]}) as load:
            assert fill_released_actuals() == 2
        assert self._actuals(cal_db_path) == {"rate": 4.2, "backfill": 4.4, "speech": None, "known": 3.3, "beyond": None, "future": None, "split": None}
        assert load.call_args.args[0] == {ACTUAL_SOURCES[("USD", "Unemployment Rate")]}
        assert load.call_args.args[1] == parse_stored_utc(backfill_stamp)

    def test_a_source_without_the_value_leaves_the_actual_null_for_the_next_run(self, cal_db_path):
        self._seed(cal_db_path, [("rate", self._stamp(1), "USD", "Unemployment Rate", None, None)])
        with patch("macro.macro_actuals_engine.get_connection", side_effect=self._conn(cal_db_path)), \
                patch("macro.macro_actuals_engine._load_actual_series", return_value={}):
            assert fill_released_actuals() == 0
        assert self._actuals(cal_db_path) == {"rate": None}

    def test_no_pending_event_reads_no_source(self, cal_db_path):
        self._seed(cal_db_path, [("speech", self._stamp(1), "USD", "Fed Chairman Warsh Speaks", None, None)])
        with patch("macro.macro_actuals_engine.get_connection", side_effect=self._conn(cal_db_path)), \
                patch("macro.macro_actuals_engine._load_actual_series") as load:
            assert fill_released_actuals() == 0
        load.assert_not_called()

    def test_a_later_feed_upsert_without_an_actual_keeps_the_filled_one(self, cal_db_path):
        self._seed(cal_db_path, [("rate", self._stamp(1), "USD", "Unemployment Rate", None, None)])
        with patch("macro.macro_actuals_engine.get_connection", side_effect=self._conn(cal_db_path)), \
                patch("macro.macro_calendar_engine.get_connection", side_effect=self._conn(cal_db_path)), \
                patch("macro.macro_actuals_engine._load_actual_series", return_value={"UNRATE": [self._unrate(1, 4.2)]}):
            fill_released_actuals()
            upsert_calendar_events([_make_row(event_id="rate", actual=None)])
        assert self._actuals(cal_db_path)["rate"] == 4.2


class TestLseDataMappings:

    def test_every_lsedata_event_has_a_known_country(self):
        assert {currency for currency, _ in LSEDATA_EVENTS} <= set(LSEDATA_COUNTRIES)

    def test_every_officially_sourced_event_has_an_lsedata_name_except_the_uk_labour_releases(self):
        assert set(ACTUAL_SOURCES) - set(LSEDATA_EVENTS) == {("GBP", "Unemployment Rate"), ("GBP", "Average Earnings Index 3m/y")}


NOW = datetime(2030, 6, 12, 15, 0, tzinfo=timezone.utc)
STAMP = "%Y-%m-%d %H:%M:%S"
MAY = pd.Period("2030-05", "M")
APRIL = pd.Period("2030-04", "M")


class FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW


class TestLseDataFill:
    """fill_released_actuals() against the shared test DB, the clock frozen so no case depends on the hour; LSE Data answers from `lse` by country (None = the call failed), the official sources from `official`."""

    pytestmark = pytest.mark.restore_tables("macro_calendar", "data_provenance")

    @pytest.fixture(autouse=True)
    def world(self, monkeypatch):
        monkeypatch.setattr("macro.macro_actuals_engine.datetime", FrozenDatetime)
        monkeypatch.setattr(lsedata, "GATE", ProviderGate("lsedata", cooldown_seconds=60, persist_cooldown=False))
        monkeypatch.setattr(lsedata, "_auth_refused", False)
        monkeypatch.setenv("LSE_DATA_API_KEY", KEY)
        monkeypatch.setattr(lsedata, "load_config", lambda: {"DATA_SOURCES": {"lsedata": dict(LIMITS)}})
        self.lse = {"US": [], "UK": []}
        self.official = {}
        self.lse_calls, self.official_calls = [], []

        def economic_calendar(country, start, end):
            self.lse_calls.append(country)
            return self.lse[country]

        def load(specs, since, now):
            self.official_calls.append(specs)
            return self.official

        monkeypatch.setattr(lsedata.ADAPTER, "economic_calendar", economic_calendar)
        monkeypatch.setattr("macro.macro_actuals_engine._load_actual_series", load)
        conn = get_connection()
        try:
            conn.execute("DELETE FROM macro_calendar")
            conn.commit()
        finally:
            conn.close()
        yield
        gate_module.flush()

    def seed(self, event_id, currency, name, ago):
        """An unfilled event `ago` before NOW; returns its datetime."""
        when = NOW - ago
        conn = get_connection()
        try:
            conn.execute("INSERT INTO macro_calendar (event_id, event_date, currency, impact, event_name) VALUES (?, ?, ?, 'High', ?)", (event_id, when.strftime(STAMP), currency, name))
            conn.commit()
        finally:
            conn.close()
        return when

    def listed(self, country, when, event, actual, created="2030-06-12 00:00:00"):
        self.lse[country].append({"datetime": when.strftime(STAMP), "event": event, "created_at": created, "actual": actual})

    def actuals(self):
        conn = get_connection()
        try:
            return dict(conn.execute("SELECT event_id, actual_val FROM macro_calendar").fetchall())
        finally:
            conn.close()

    def source(self, event_id):
        return provenance.non_yahoo(Dataset.MACRO_EVENT, event_id).get("actual_val")

    def test_the_newest_row_with_an_actual_wins_and_the_text_is_parsed(self):
        ism = self.seed("ism", "USD", "ISM Manufacturing PMI", timedelta(hours=2))
        jolts = self.seed("jolts", "USD", "JOLTS Job Openings", timedelta(hours=2, minutes=5))
        sentiment = self.seed("uom", "USD", "Prelim UoM Inflation Expectations", timedelta(hours=3))
        self.listed("US", ism, "ISM Manufacturing PMI", "52.3", "2030-06-12 11:00:00")
        self.listed("US", ism, "ISM Manufacturing PMI", "", "2030-06-12 12:00:00")
        self.listed("US", ism, "ISM Manufacturing PMI", "50.1", "2030-06-12 10:00:00")
        self.listed("US", jolts, "JOLTs Job Openings", "7.739M")
        self.listed("US", sentiment, "Michigan 1 Year Inflation Expectations", "0.2%")
        assert fill_released_actuals() == 3
        assert self.actuals() == {"ism": 52.3, "jolts": pytest.approx(7_739_000), "uom": 0.2}

    def test_uk_retail_sales_is_filled_from_lsedata_in_percent_points(self):
        sales = self.seed("sales", "GBP", "Retail Sales m/m", timedelta(hours=2))
        self.listed("UK", sales, "Retail Sales MoM", "0.3%")
        self.listed("UK", sales, "Retail Sales YoY", "4.2%")
        assert has_actual_source("GBP", "Retail Sales m/m")
        assert fill_released_actuals() == 1
        assert self.actuals() == {"sales": 0.3}
        assert self.source("sales") == "lsedata"

    def test_an_lsedata_only_event_is_filled_once_30_minutes_have_passed(self):
        early = self.seed("early", "USD", "ISM Manufacturing PMI", timedelta(minutes=29))
        settled = self.seed("settled", "USD", "ISM Services PMI", timedelta(minutes=30))
        self.listed("US", early, "ISM Manufacturing PMI", "50.0")
        self.listed("US", settled, "ISM Services PMI", "51.0")
        assert fill_released_actuals() == 1
        assert self.actuals() == {"early": None, "settled": 51.0}
        assert self.source("settled") == "lsedata" and self.source("early") is None

    def test_an_official_value_wins_and_leaves_no_lsedata_provenance(self):
        today = self.seed("today", "USD", "Unemployment Rate", timedelta(hours=2))
        self.official = {"UNRATE": [_vint(str(MAY), today.date(), 4.2)]}
        self.listed("US", today, "Unemployment Rate", "4.3%")
        assert fill_released_actuals() == 1
        assert self.actuals() == {"today": 4.2} and self.lse_calls == [] and self.source("today") is None

    def test_without_an_official_value_lsedata_fills_the_day_after_not_on_the_release_day(self):
        today = self.seed("today", "USD", "Unemployment Rate", timedelta(hours=2))
        yesterday = self.seed("yesterday", "USD", "Unemployment Rate", timedelta(days=1, hours=2))
        self.listed("US", today, "Unemployment Rate", "4.3%")
        self.listed("US", yesterday, "Unemployment Rate", "4.4%")
        assert fill_released_actuals() == 1
        assert self.actuals() == {"today": None, "yesterday": 4.4}
        assert self.source("yesterday") == "lsedata" and self.source("today") is None

    def test_a_late_gdp_or_claimant_fill_takes_lsedata_first_and_does_not_read_the_official_source(self):
        uk = self.seed("uk", "GBP", "GDP m/m", timedelta(days=10))
        us = self.seed("us", "USD", "Final GDP q/q", timedelta(days=10))
        self.official = {"ECYX": {APRIL: 0.9}, "A191RL1Q225SBEA": [_vint("2030Q1", (NOW - timedelta(days=10)).date(), 9.9)]}
        self.listed("UK", uk, "Gross Domestic Product MoM", "0.3%")
        self.listed("US", us, "GDP Growth Rate QoQ", "2.1%")
        assert fill_released_actuals() == 2
        assert self.actuals() == {"uk": 0.3, "us": 2.1} and self.official_calls == []
        assert self.source("uk") == self.source("us") == "lsedata"

    def test_a_gdp_print_repeating_the_last_estimate_is_filled_from_the_official_source(self):
        when = self.seed("us", "USD", "Final GDP q/q", timedelta(hours=2))
        self.official = {
            "A191RL1Q225SBEA": [_vint("2030Q1", date(2030, 5, 28), 4.3)],
            "GDPC1": [_vint("2029Q4", when.date(), 24407.0), _vint("2030Q1", when.date(), 24663.360)],
        }
        assert fill_released_actuals() == 1
        assert self.actuals() == {"us": 4.3} and self.lse_calls == [] and self.source("us") is None

    def test_a_late_fill_lsedata_has_no_figure_for_is_filled_by_the_official_source(self):
        self.seed("uk", "GBP", "GDP m/m", timedelta(days=10))
        self.official = {"ECYX": {APRIL: 0.5}}
        assert fill_released_actuals() == 1
        assert self.actuals() == {"uk": 0.5} and self.source("uk") is None

    def test_a_late_fill_whose_lsedata_call_fails_stays_empty_and_other_events_still_fill(self):
        self.seed("uk", "GBP", "GDP m/m", timedelta(days=10))
        rate = self.seed("rate", "USD", "Unemployment Rate", timedelta(days=1, hours=2))
        self.official = {"ECYX": {APRIL: 0.5}, "UNRATE": [_vint(str(MAY), rate.date(), 4.2)]}
        self.lse["UK"] = None
        assert fill_released_actuals() == 1
        assert self.actuals() == {"uk": None, "rate": 4.2}

    def test_uk_labour_releases_with_no_lsedata_name_are_filled_from_ons_even_when_late(self):
        self.seed("unemp", "GBP", "Unemployment Rate", timedelta(days=10))
        self.seed("earn", "GBP", "Average Earnings Index 3m/y", timedelta(days=10))
        self.official = {"MGSX": {pd.Period("2030-02", "M"): 4.6, pd.Period("2030-03", "M"): 4.7},
                         "KAC3": {pd.Period("2030-03", "M"): 3.6, pd.Period("2030-04", "M"): 3.3}}
        assert fill_released_actuals() == 2
        assert self.actuals() == {"unemp": 4.7, "earn": 3.3}
        assert self.source("unemp") is None and self.source("earn") is None and self.lse_calls == []

    def test_a_recent_uk_release_takes_the_official_source_first(self):
        uk = self.seed("uk", "GBP", "GDP m/m", timedelta(days=3))
        self.official = {"ECYX": {APRIL: 0.5}}
        self.listed("UK", uk, "Gross Domestic Product MoM", "0.9%")
        assert fill_released_actuals() == 1
        assert self.actuals() == {"uk": 0.5} and self.lse_calls == [] and self.source("uk") is None

    def test_with_lsedata_off_only_the_official_sources_fill(self, monkeypatch):
        monkeypatch.setattr(lsedata, "load_config", lambda: {"DATA_SOURCES": {"lsedata": {**LIMITS, "enabled": False}}})
        self.seed("ism", "USD", "ISM Manufacturing PMI", timedelta(hours=2))
        self.seed("uk", "GBP", "GDP m/m", timedelta(days=10))
        self.official = {"ECYX": {APRIL: 0.5}}
        assert fill_released_actuals() == 1
        assert self.actuals() == {"ism": None, "uk": 0.5} and self.lse_calls == []

    def test_an_lsedata_only_event_has_a_source_only_while_lsedata_is_configured(self, monkeypatch):
        assert has_actual_source("USD", "ISM Manufacturing PMI") and has_actual_source("USD", "CPI y/y")
        monkeypatch.setattr(lsedata, "load_config", lambda: {"DATA_SOURCES": {"lsedata": {**LIMITS, "enabled": False}}})
        assert not has_actual_source("USD", "ISM Manufacturing PMI") and has_actual_source("USD", "CPI y/y")


class TestBackfillReleaseHistory:
    """backfill_release_history() against the shared test DB with the clock frozen at NOW; LSE Data answers from `lse` by country code (None = the call failed)."""

    pytestmark = pytest.mark.restore_tables("macro_calendar", "data_provenance")

    @pytest.fixture(autouse=True)
    def world(self, monkeypatch):
        monkeypatch.setattr("macro.macro_actuals_engine.datetime", FrozenDatetime)
        monkeypatch.setattr(lsedata, "GATE", ProviderGate("lsedata", cooldown_seconds=60, persist_cooldown=False))
        monkeypatch.setattr(lsedata, "_auth_refused", False)
        monkeypatch.setenv("LSE_DATA_API_KEY", KEY)
        monkeypatch.setattr(lsedata, "load_config", lambda: {"DATA_SOURCES": {"lsedata": dict(LIMITS)}})
        # An empty answer counts as a failed call, so each country starts with a row the app has no name for.
        self.lse = {"US": [], "GB": [], "UK": []}
        for country in self.lse:
            self.listed(country, "Unknown Release")
        self.calls = []

        def economic_calendar(country, start, end):
            self.calls.append((country, start, end))
            return self.lse[country]

        monkeypatch.setattr(lsedata.ADAPTER, "economic_calendar", economic_calendar)
        conn = get_connection()
        try:
            conn.execute("DELETE FROM macro_calendar")
            conn.commit()
        finally:
            conn.close()
        yield
        gate_module.flush()

    def listed(self, country, event, ago=timedelta(days=100), consensus="3.0%", actual="3.2%", previous="2.9%",
               created="2030-01-01 00:00:00", period=None):
        self.lse[country].append({
            "datetime": (NOW - ago).strftime(STAMP), "event": event, "created_at": created, "consensus": consensus,
            "actual": actual, "previous": previous, "period_hint": period,
        })

    def rows(self):
        conn = get_connection()
        try:
            return [dict(r) for r in conn.execute("SELECT * FROM macro_calendar ORDER BY currency, event_name, event_date")]
        finally:
            conn.close()

    def names(self):
        return [(r["currency"], r["event_name"]) for r in self.rows()]

    def seed_stored(self, ago, currency="USD", name="CPI y/y", forecast=9.0):
        conn = get_connection()
        try:
            conn.execute(
                "INSERT INTO macro_calendar (event_id, event_date, currency, impact, event_name, forecast_val) VALUES ('stored', ?, ?, 'High', ?, ?)",
                ((NOW - ago).strftime(STAMP), currency, name, forecast),
            )
            conn.commit()
        finally:
            conn.close()

    def test_asks_each_country_for_three_years_up_to_thirty_days_back(self):
        assert backfill_release_history() == 0
        start = (NOW - timedelta(days=3 * 365)).date().isoformat()
        end = (NOW - timedelta(days=30)).date().isoformat()
        assert self.calls == [("US", start, end), ("GB", start, end), ("UK", start, end)]

    def test_a_release_is_stored_as_a_passed_event_with_no_impact_and_its_provenance(self):
        self.listed("US", "Inflation Rate YoY")
        assert backfill_release_history() == 1
        (row,) = self.rows()
        assert (row["currency"], row["event_name"], row["impact"]) == ("USD", "CPI y/y", None)
        assert (row["forecast_val"], row["actual_val"], row["previous_val"]) == (3.0, 3.2, 2.9)
        assert (row["is_event_passed"], row["alert_dispatched"]) == (1, 1)
        assert row["event_date"] == (NOW - timedelta(days=100)).strftime(STAMP)
        sources = provenance.non_yahoo(Dataset.MACRO_EVENT, row["event_id"])
        assert sources == {"forecast_val": "lsedata", "previous_val": "lsedata", "actual_val": "lsedata"}

    def test_a_gb_row_and_a_uk_row_of_the_same_release_are_stored_under_the_apps_name(self):
        self.listed("GB", "Inflation Rate YoY", ago=timedelta(days=400))
        self.listed("UK", "Inflation Rate YoY", ago=timedelta(days=100))
        self.listed("GB", "GDP MoM", ago=timedelta(days=200))
        self.listed("UK", "GDP MoM", ago=timedelta(days=200))
        assert backfill_release_history() == 3
        assert self.names() == [("GBP", "CPI y/y"), ("GBP", "CPI y/y"), ("GBP", "GDP m/m")]

    def test_names_that_say_the_estimate_are_stored_and_the_bare_ones_are_left_out(self):
        self.listed("UK", "S&P Global Services PMI Flash", consensus="50.0", actual="51.0")
        self.listed("UK", "S&P Global Services PMI", ago=timedelta(days=90))
        self.listed("US", "GDP Growth Rate QoQ Adv")
        self.listed("US", "GDP Growth Rate QoQ", ago=timedelta(days=90))
        self.listed("US", "Michigan Consumer Sentiment", ago=timedelta(days=80))
        self.listed("US", "Something Else", ago=timedelta(days=70))
        assert backfill_release_history() == 2
        assert self.names() == [("GBP", "Flash Services PMI"), ("USD", "Advance GDP q/q")]

    def test_the_period_suffix_is_removed_from_the_vendor_name(self):
        self.listed("US", "Inflation Rate YoY DEC/27", period="DEC/27")
        assert backfill_release_history() == 1
        assert self.names() == [("USD", "CPI y/y")]

    def test_the_newest_row_that_has_each_figure_counts(self):
        self.listed("US", "Inflation Rate YoY", consensus="3.1%", actual="", created="2030-03-01 00:00:00")
        self.listed("US", "Inflation Rate YoY", consensus="", actual="3.4%", previous="", created="2030-04-01 00:00:00")
        self.listed("US", "Inflation Rate YoY", consensus="2.0%", actual="2.0%", previous="1.0%", created="2030-02-01 00:00:00")
        assert backfill_release_history() == 1
        (row,) = self.rows()
        assert (row["forecast_val"], row["actual_val"], row["previous_val"]) == (3.1, 3.4, 2.9)

    def test_a_release_without_both_a_consensus_and_an_actual_is_left_out(self):
        self.listed("US", "Inflation Rate YoY", consensus="")
        self.listed("US", "Inflation Rate MoM", actual="")
        assert backfill_release_history() == 0
        assert self.rows() == []

    def test_a_stored_release_is_left_as_it_is_and_a_second_run_adds_nothing(self):
        self.seed_stored(timedelta(days=100))
        self.listed("US", "Inflation Rate YoY")
        self.listed("US", "Inflation Rate MoM")
        assert backfill_release_history() == 1
        stored = next(r for r in self.rows() if r["event_id"] == "stored")
        assert (stored["forecast_val"], stored["actual_val"], stored["impact"]) == (9.0, None, "High")
        assert backfill_release_history() == 0
        assert len(self.rows()) == 2

    def test_once_something_older_than_two_years_is_stored_nothing_is_asked(self):
        self.listed("US", "Inflation Rate YoY", ago=timedelta(days=800))
        assert backfill_release_history() == 1
        self.calls.clear()
        assert backfill_release_history() == 0
        assert self.calls == []

    @pytest.mark.parametrize("answer", [None, []])
    @pytest.mark.parametrize("failing", ["US", "GB", "UK"])
    def test_one_failed_or_empty_country_answer_writes_nothing(self, failing, answer):
        for country in ("US", "GB", "UK"):
            self.listed(country, "Inflation Rate YoY")
        self.lse[failing] = answer
        assert backfill_release_history() == 0
        assert self.rows() == []

    @pytest.mark.parametrize("reason", ["switched off", "no key", "key refused"])
    def test_nothing_is_asked_while_lsedata_cannot_be_used(self, reason, monkeypatch):
        if reason == "switched off":
            monkeypatch.setattr(lsedata, "load_config", lambda: {"DATA_SOURCES": {"lsedata": {**LIMITS, "enabled": False}}})
        elif reason == "no key":
            monkeypatch.delenv("LSE_DATA_API_KEY")
        else:
            monkeypatch.setattr(lsedata, "_auth_refused", True)
        self.listed("US", "Inflation Rate YoY")
        assert backfill_release_history() == 0
        assert self.calls == [] and self.rows() == []
