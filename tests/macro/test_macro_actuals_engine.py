"""
tests/macro/test_macro_actuals_engine.py  ── MACRO ACTUALS ENGINE

Tests for the released events' actuals from BLS, ONS, FRED and the Bank of England:

  resolve_actual()          — a release's result from its source series
  has_actual_source()       — which events carry a source
  _fetch_bls_series() / _fetch_ons_series() / _fetch_rate_series() / _load_actual_series() — source readers
  fill_released_actuals()   — DB fill of the released events still without an actual
"""

import os
import sqlite3
from datetime import date, datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from constants import MACRO_ACTUALS_BACKFILL_DAYS
from macro.macro_actuals_engine import (
    ACTUAL_SOURCES, _fetch_bls_series, _fetch_ons_series, _fetch_rate_series, _load_actual_series, _shift_month,
    fill_released_actuals, has_actual_source, resolve_actual,
)
from macro.macro_calendar_engine import upsert_calendar_events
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
        ai_volatility_warning REAL,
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
    return (event_id, "2026-06-07 08:30:00", "USD", "High", "CPI", 3.1, 3.0, actual, None, 0, 0, 0, None, None, None)


def _utc(year, month, day, hour=12):
    return datetime(year, month, day, hour, tzinfo=timezone.utc)


class TestResolveActual:

    def test_shift_month_crosses_the_year(self):
        assert _shift_month((2027, 1), 1) == (2026, 12)
        assert _shift_month((2026, 11), 12) == (2025, 11)
        assert _shift_month((2026, 3), 0) == (2026, 3)

    def test_month_over_month_reads_the_month_before_the_release_month(self):
        data = {"CUSR0000SA0": {(2026, 9): 100.0, (2026, 10): 100.3, (2026, 11): 150.0}}
        assert resolve_actual(ACTUAL_SOURCES[("USD", "CPI m/m")], _utc(2026, 11, 18), data) == pytest.approx(0.3)

    def test_year_over_year_compares_the_same_month_a_year_earlier(self):
        data = {"CUUR0000SA0": {(2025, 10): 100.0, (2026, 9): 90.0, (2026, 10): 103.6}}
        assert resolve_actual(ACTUAL_SOURCES[("USD", "CPI y/y")], _utc(2026, 11, 18), data) == pytest.approx(3.6)

    def test_a_january_release_reads_december_of_the_previous_year(self):
        data = {"CUSR0000SA0": {(2026, 11): 100.0, (2026, 12): 99.0}}
        assert resolve_actual(ACTUAL_SOURCES[("USD", "CPI m/m")], _utc(2027, 1, 13), data) == pytest.approx(-1.0)

    def test_a_level_series_is_returned_as_published(self):
        data = {"LNS14000000": {(2026, 10): 4.2}}
        assert resolve_actual(ACTUAL_SOURCES[("USD", "Unemployment Rate")], _utc(2026, 11, 6), data) == 4.2
        assert resolve_actual(ACTUAL_SOURCES[("GBP", "CPI y/y")], _utc(2026, 11, 18), {"D7G7": {(2026, 10): 3.6}}) == 3.6

    def test_payroll_change_is_in_persons_from_thousands(self):
        data = {"CES0000000001": {(2026, 9): 159_000.0, (2026, 10): 159_065.0}}
        assert resolve_actual(ACTUAL_SOURCES[("USD", "Non-Farm Employment Change")], _utc(2026, 11, 6), data) == 65_000.0

    def test_a_month_the_source_has_not_published_is_none_never_an_older_month(self):
        data = {"CUSR0000SA0": {(2026, 8): 99.0, (2026, 9): 100.0}}
        assert resolve_actual(ACTUAL_SOURCES[("USD", "CPI m/m")], _utc(2026, 11, 18), data) is None

    def test_a_missing_prior_month_is_none(self):
        data = {"CUSR0000SA0": {(2026, 10): 100.3}}
        assert resolve_actual(ACTUAL_SOURCES[("USD", "CPI m/m")], _utc(2026, 11, 18), data) is None
        assert resolve_actual(ACTUAL_SOURCES[("USD", "CPI m/m")], _utc(2026, 11, 18), {}) is None

    def test_the_fed_rate_is_the_value_on_the_day_after_the_decision(self):
        spec = ACTUAL_SOURCES[("USD", "Federal Funds Rate")]
        assert resolve_actual(spec, _utc(2026, 9, 16, 19), {"DFEDTARU": {date(2026, 9, 16): 3.75, date(2026, 9, 17): 4.0}}) == 4.0
        assert resolve_actual(spec, _utc(2026, 9, 16, 19), {"DFEDTARU": {date(2026, 9, 16): 3.75}}) is None

    def test_the_bank_rate_is_the_value_on_the_decision_day(self):
        spec = ACTUAL_SOURCES[("GBP", "Official Bank Rate")]
        assert resolve_actual(spec, _utc(2026, 11, 5, 12), {"IUDBEDR": {date(2026, 11, 4): 3.75, date(2026, 11, 5): 4.0}}) == 4.0

    def test_has_actual_source_names_only_the_core_events(self):
        assert has_actual_source("USD", "CPI y/y") and has_actual_source("GBP", "CPI y/y")
        assert not has_actual_source("USD", "FOMC Meeting Minutes")
        assert not has_actual_source("GBP", "GDP m/m")


class TestActualReaders:

    def _post(self, body=None, error=None):
        response = MagicMock()
        response.json.return_value = body
        if error:
            return patch("macro.macro_actuals_engine.requests.post", side_effect=error)
        return patch("macro.macro_actuals_engine.requests.post", return_value=response)

    def test_bls_series_are_keyed_by_year_and_month_and_annual_rows_are_skipped(self):
        body = {"status": "REQUEST_SUCCEEDED", "Results": {"series": [{"seriesID": "LNS14000000", "data": [
            {"year": "2026", "period": "M10", "value": "4.2"},
            {"year": "2026", "period": "M13", "value": "4.0"},
            {"year": "2026", "period": "M09", "value": "-"},
        ]}]}}
        with self._post(body) as post:
            assert _fetch_bls_series(["LNS14000000"], 2026, 2026) == {"LNS14000000": {(2026, 10): 4.2}}
        assert post.call_args.kwargs["json"]["startyear"] == "2024"
        assert post.call_args.kwargs["json"]["endyear"] == "2026"

    def test_a_refused_or_failed_bls_request_is_empty(self):
        import requests
        with self._post({"status": "REQUEST_NOT_PROCESSED", "message": ["daily threshold"]}):
            assert _fetch_bls_series(["X"], 2026, 2026) == {}
        with self._post(error=requests.ConnectionError("down")):
            assert _fetch_bls_series(["X"], 2026, 2026) == {}

    def test_ons_series_are_keyed_by_year_and_month(self):
        observations = {pd.Period("2026-10", "M"): 3.6, pd.Period("2026-09", "M"): 3.8}
        with patch("macro.macro_actuals_engine.get_retry_session"), \
                patch("macro.macro_actuals_engine.fetch_ons_observations", return_value=observations) as read:
            assert _fetch_ons_series(["D7G7"]) == {"D7G7": {(2026, 10): 3.6, (2026, 9): 3.8}}
        assert read.call_args.args[1] == "D7G7"

    def test_the_fed_rate_is_skipped_without_a_fred_key_and_the_bank_rate_is_still_read(self):
        boe = pd.DataFrame({"IUDBEDR": [4.0]}, index=pd.to_datetime(["2026-11-05"]))
        with patch.dict(os.environ, {"FRED_API_KEY": ""}), patch("macro.macro_actuals_engine.get_retry_session"), \
                patch("macro.macro_actuals_engine.fetch_fred_api") as fred, patch("macro.macro_actuals_engine.fetch_boe_data", return_value=boe) as boe_read:
            out = _fetch_rate_series({"fred", "boe"}, _utc(2026, 11, 1), _utc(2026, 11, 6))
        fred.assert_not_called()
        assert out == {"IUDBEDR": {date(2026, 11, 5): 4.0}}
        assert boe_read.call_args.kwargs["lag_days"] == 0
        assert boe_read.call_args.args[2] == _utc(2026, 10, 25)

    def test_the_fed_rate_is_keyed_by_observation_date(self):
        fed = pd.DataFrame({"DFEDTARU": [3.75, 4.0]}, index=pd.to_datetime(["2026-09-16", "2026-09-17"]))
        with patch.dict(os.environ, {"FRED_API_KEY": "key"}), patch("macro.macro_actuals_engine.get_retry_session"), \
                patch("macro.macro_actuals_engine.fetch_fred_api", return_value=fed):
            out = _fetch_rate_series({"fred"}, _utc(2026, 9, 10), _utc(2026, 9, 20))
        assert out == {"DFEDTARU": {date(2026, 9, 16): 3.75, date(2026, 9, 17): 4.0}}

    def test_only_the_sources_an_event_needs_are_read(self):
        with patch("macro.macro_actuals_engine._fetch_bls_series", return_value={}) as bls, patch("macro.macro_actuals_engine._fetch_ons_series", return_value={}) as ons, \
                patch("macro.macro_actuals_engine._fetch_rate_series", return_value={}) as rates:
            _load_actual_series({ACTUAL_SOURCES[("GBP", "CPI y/y")]}, _utc(2026, 11, 1), _utc(2026, 11, 19))
        bls.assert_not_called()
        ons.assert_called_once_with(["D7G7"])
        assert rates.call_args.args == ({"ons"}, _utc(2026, 11, 1), _utc(2026, 11, 19))

    def test_the_ons_reader_receives_the_cpi_series_for_the_gbp_cpi_spec(self):
        with patch("macro.macro_actuals_engine._fetch_ons_series", return_value={}) as ons, patch("macro.macro_actuals_engine._fetch_rate_series", return_value={}):
            _load_actual_series({ACTUAL_SOURCES[("GBP", "CPI y/y")]}, _utc(2026, 11, 1), _utc(2026, 11, 19))
        assert ons.call_args.args == (["D7G7"],)

    def test_bls_is_read_from_two_years_before_the_earliest_event(self):
        with patch("macro.macro_actuals_engine._fetch_bls_series", return_value={}) as bls, patch("macro.macro_actuals_engine._fetch_rate_series", return_value={}):
            _load_actual_series({ACTUAL_SOURCES[("USD", "CPI y/y")]}, _utc(2026, 1, 13), _utc(2026, 11, 19))
        assert bls.call_args.args == (["CUUR0000SA0"], 2026, 2026)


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

    def _actuals(self, db_path):
        conn = sqlite3.connect(db_path)
        out = dict(conn.execute("SELECT event_id, actual_val FROM macro_calendar").fetchall())
        conn.close()
        return out

    def test_released_events_still_without_an_actual_get_it_and_nothing_else_changes(self, cal_db_path):
        recent = datetime.now(timezone.utc) - timedelta(days=1)
        earlier = datetime.now(timezone.utc) - timedelta(days=40)
        ref = _shift_month((recent.year, recent.month), 1)
        earlier_ref = _shift_month((earlier.year, earlier.month), 1)
        self._seed(cal_db_path, [
            ("rate", self._stamp(1), "USD", "Unemployment Rate", None, None),
            ("backfill", self._stamp(40), "USD", "Unemployment Rate", None, None),
            ("speech", self._stamp(1), "USD", "Fed Chairman Warsh Speaks", None, None),
            ("known", self._stamp(1), "USD", "CPI y/y", 3.3, None),
            ("beyond", self._stamp(MACRO_ACTUALS_BACKFILL_DAYS + 5), "USD", "Unemployment Rate", None, None),
            ("future", self._stamp(-1), "USD", "Unemployment Rate", None, None),
            ("split", self._stamp(1), "GBP", "Official Bank Rate", None, "6-0-3"),
        ])
        with patch("macro.macro_actuals_engine.get_connection", side_effect=self._conn(cal_db_path)), \
                patch("macro.macro_actuals_engine._load_actual_series", return_value={"LNS14000000": {ref: 4.2, earlier_ref: 4.4}}) as load:
            assert fill_released_actuals() == 2
        assert self._actuals(cal_db_path) == {"rate": 4.2, "backfill": 4.4, "speech": None, "known": 3.3, "beyond": None, "future": None, "split": None}
        assert load.call_args.args[0] == {ACTUAL_SOURCES[("USD", "Unemployment Rate")]}
        assert load.call_args.args[1] == parse_stored_utc(self._stamp(40))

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
        recent = datetime.now(timezone.utc) - timedelta(days=1)
        ref = _shift_month((recent.year, recent.month), 1)
        self._seed(cal_db_path, [("rate", self._stamp(1), "USD", "Unemployment Rate", None, None)])
        with patch("macro.macro_actuals_engine.get_connection", side_effect=self._conn(cal_db_path)), \
                patch("macro.macro_calendar_engine.get_connection", side_effect=self._conn(cal_db_path)), \
                patch("macro.macro_actuals_engine._load_actual_series", return_value={"LNS14000000": {ref: 4.2}}):
            fill_released_actuals()
            upsert_calendar_events([_make_row(event_id="rate", actual=None)])
        assert self._actuals(cal_db_path)["rate"] == 4.2
