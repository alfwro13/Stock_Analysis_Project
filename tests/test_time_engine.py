"""Tests for time_engine public API."""
import json
import pytest
from datetime import datetime, time as dtime, timedelta, timezone
from zoneinfo import ZoneInfo
from unittest.mock import patch

import time_engine
from time_engine import (
    ticker_exchange,
    ticker_exchange_from_suffix,
    ticker_exchange_or_none,
    market_window_utc,
    is_market_open,
    is_trading_session,
    last_fx_trading_instant,
    last_session_open_utc,
    last_settled_session_close_utc,
    last_reported_session_end_utc,
    local_hm_from_epoch,
    reported_bar_still_forming,
    reported_window_open,
    is_exchange_holiday,
    reset_cron_trigger_params,
    exchange_tz,
    to_local,
    fmt_time,
    fmt_datetime,
    fmt_stored_utc,
    parse_stored_utc,
    fmt_reset_time,
    EXCHANGE_HOURS,
    _load_exchange_registry,
    reload_exchange_registry,
    _BUILTIN_EXCHANGE_HOURS,
)


# ---------------------------------------------------------------------------
# Helpers — fake datetime for DST pinning
# ---------------------------------------------------------------------------

def _fake_datetime(fixed_utc: datetime):
    """Return a datetime subclass whose .now() always returns fixed_utc."""
    class _Fake(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_utc.astimezone(tz) if tz else fixed_utc
        @classmethod
        def combine(cls, *a, **kw):
            return datetime.combine(*a, **kw)
    return _Fake


_SUMMER_UTC = datetime(2026, 7, 15, 12, 0, 0, tzinfo=timezone.utc)  # EDT (UTC-4)
_WINTER_UTC = datetime(2026, 1, 15, 12, 0, 0, tzinfo=timezone.utc)  # EST (UTC-5)


# ---------------------------------------------------------------------------
# ticker_exchange
# ---------------------------------------------------------------------------

class TestTickerExchange:
    def test_dot_l_suffix_returns_lse(self):
        assert ticker_exchange("SMGB.L") == "LSE"

    def test_gbp_currency_returns_lse(self):
        assert ticker_exchange("TLW", currency="GBP") == "LSE"

    def test_gbp_pence_currency_returns_lse(self):
        assert ticker_exchange("BATS", currency="GBp") == "LSE"

    def test_dot_de_suffix_returns_xetra(self):
        assert ticker_exchange("SAP.DE") == "XETRA"

    def test_eur_currency_returns_xetra(self):
        assert ticker_exchange("ADS", currency="EUR") == "XETRA"

    def test_dot_t_suffix_returns_tse(self):
        assert ticker_exchange("7203.T") == "TSE"

    def test_usd_currency_returns_nyse(self):
        assert ticker_exchange("AAPL", currency="USD") == "NYSE"

    def test_ambiguous_falls_back_to_home_exchange(self):
        with patch("time_engine._load_config", return_value={"HOME_EXCHANGE": "LSE"}):
            assert ticker_exchange("UNKNOWN") == "LSE"

    def test_ambiguous_uses_fallback_when_no_home_exchange(self):
        with patch("time_engine._load_config", return_value={}):
            assert ticker_exchange("UNKNOWN") == "NYSE"  # _FALLBACK_EXCHANGE


class TestTickerExchangeFromSuffix:
    """Suffix-only variant — never falls back to HOME_EXCHANGE; used where crediting an
    unrecognised ticker to the operator's home exchange would be wrong (e.g. ETF constituent
    exchange inference in ml/etf_predictor_engine.py)."""

    def test_dot_l_suffix_returns_lse(self):
        assert ticker_exchange_from_suffix("SMGB.L") == "LSE"

    def test_krx_suffix_returns_krx(self):
        assert ticker_exchange_from_suffix("005930.KS") == "KRX"

    def test_plain_ticker_defaults_to_nyse(self):
        assert ticker_exchange_from_suffix("AAPL") == "NYSE"

    def test_unrecognised_suffix_defaults_to_nyse(self):
        assert ticker_exchange_from_suffix("XYZ.UNKNOWN") == "NYSE"


class TestTickerExchangeOrNone:
    """Suffix-only, null-preserving variant — used by markets_engine.resolve_benchmark_for_holdings
    so an unrecognised suffix is skipped rather than silently misattributed to NYSE."""

    def test_dot_l_suffix_returns_lse(self):
        assert ticker_exchange_or_none("SMGB.L") == "LSE"

    def test_krx_suffix_returns_krx(self):
        assert ticker_exchange_or_none("005930.KS") == "KRX"

    def test_unrecognised_suffix_returns_none(self):
        assert ticker_exchange_or_none("XYZ.UNKNOWN") is None

    def test_plain_ticker_with_no_dot_returns_none(self):
        # Deliberately does NOT default plain tickers to NYSE — the caller (markets_engine)
        # applies that convention itself so it isn't silently baked into this primitive.
        assert ticker_exchange_or_none("AAPL") is None


# ---------------------------------------------------------------------------
# market_window_utc — invariants and DST correctness
# ---------------------------------------------------------------------------

class TestMarketWindowUtc:
    @pytest.mark.parametrize("fixed_utc", [_SUMMER_UTC, _WINTER_UTC])
    def test_session_duration_for_all_exchanges(self, fixed_utc):
        with patch("time_engine.datetime", _fake_datetime(fixed_utc)):
            for exchange, info in EXCHANGE_HOURS.items():
                open_utc, close_utc = market_window_utc(exchange)
                actual = (datetime.combine(fixed_utc.date(), close_utc)
                          - datetime.combine(fixed_utc.date(), open_utc)) % timedelta(days=1)
                expected = (datetime.combine(fixed_utc.date(), time_engine._parse_hm(info["close"]))
                            - datetime.combine(fixed_utc.date(), time_engine._parse_hm(info["open"])))
                assert actual == expected, f"{exchange}: session duration mismatch"

    def test_asx_daylight_saving_session_crosses_utc_midnight(self):
        with patch("time_engine.datetime", _fake_datetime(_WINTER_UTC)):
            open_utc, close_utc = market_window_utc("ASX")
        assert open_utc == dtime(23, 0)
        assert close_utc == dtime(5, 0)

    def test_nyse_summer_open_is_1330_utc(self):
        with patch("time_engine.datetime", _fake_datetime(_SUMMER_UTC)):
            open_utc, _ = market_window_utc("NYSE")
        assert open_utc == dtime(13, 30)

    def test_nyse_summer_close_is_2000_utc(self):
        with patch("time_engine.datetime", _fake_datetime(_SUMMER_UTC)):
            _, close_utc = market_window_utc("NYSE")
        assert close_utc == dtime(20, 0)

    def test_nyse_winter_open_is_1430_utc(self):
        with patch("time_engine.datetime", _fake_datetime(_WINTER_UTC)):
            open_utc, _ = market_window_utc("NYSE")
        assert open_utc == dtime(14, 30)

    def test_nyse_premarket_open_is_earlier_than_regular(self):
        open_regular, _ = market_window_utc("NYSE", include_premarket=False)
        open_premarket, _ = market_window_utc("NYSE", include_premarket=True)
        assert open_premarket < open_regular

    def test_lse_no_premarket_key_so_include_premarket_has_no_effect(self):
        open_regular, _ = market_window_utc("LSE", include_premarket=False)
        open_premarket, _ = market_window_utc("LSE", include_premarket=True)
        assert open_regular == open_premarket

    def test_unknown_exchange_falls_back_to_nyse(self):
        # Pinned to an ordinary NYSE day: NYSE now sources its window from exchange_calendars,
        # which would diverge from this static-only fallback on a real NYSE early-close day.
        with patch("time_engine.datetime", _fake_datetime(_SUMMER_UTC)):
            open_utc, close_utc = market_window_utc("INVALID_EXCHANGE")
            nyse_open, nyse_close = market_window_utc("NYSE")
        assert open_utc == nyse_open
        assert close_utc == nyse_close


# ---------------------------------------------------------------------------
# market_window_utc — exchange_calendars session override (early closes, half-days)
# ---------------------------------------------------------------------------

class TestSessionWindowOverride:
    def test_calendar_hours_match_static_hours_for_all_mapped_exchanges(self):
        """Regression guard: catches the static exchange_hours.json entry silently drifting
        away from exchange_calendars' real session hours again (as it had for BOVESPA/OMXH/
        OSE/TASE before this feature), on an ordinary trading day with no early close."""
        with patch("time_engine.datetime", _fake_datetime(_SUMMER_UTC)):
            for exchange in time_engine._EXCHANGE_CALENDAR_CODES:
                open_utc, close_utc = market_window_utc(exchange)
                info = EXCHANGE_HOURS.get(exchange, EXCHANGE_HOURS[time_engine._FALLBACK_EXCHANGE])
                tz = ZoneInfo(info["tz"])
                today = _SUMMER_UTC.astimezone(tz).date()
                expected_open = datetime.combine(today, time_engine._parse_hm(info["open"]), tzinfo=tz).astimezone(timezone.utc).time()
                expected_close = datetime.combine(today, time_engine._parse_hm(info["close"]), tzinfo=tz).astimezone(timezone.utc).time()
                assert open_utc == expected_open, f"{exchange}: open mismatch"
                assert close_utc == expected_close, f"{exchange}: close mismatch"

    def test_nyse_early_close_day_after_thanksgiving(self):
        day_after_thanksgiving = datetime(2026, 11, 27, 12, 0, 0, tzinfo=timezone.utc)
        with patch("time_engine.datetime", _fake_datetime(day_after_thanksgiving)):
            open_utc, close_utc = market_window_utc("NYSE")
        assert open_utc == dtime(14, 30)
        assert close_utc == dtime(18, 0), "NYSE closes early (13:00 ET) the day after Thanksgiving"

    def test_nyse_early_close_christmas_eve(self):
        christmas_eve = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)
        with patch("time_engine.datetime", _fake_datetime(christmas_eve)):
            _, close_utc = market_window_utc("NYSE")
        assert close_utc == dtime(18, 0), "NYSE closes early (13:00 ET) on Christmas Eve"

    def test_is_market_open_false_after_early_close_but_before_old_normal_close(self):
        # 19:00 UTC on 2026-11-27 is after the real 18:00 UTC early close, but still before the
        # old (pre-calendar) normal 21:00 UTC close — the exact window this feature fixes.
        after_early_close = datetime(2026, 11, 27, 19, 0, 0, tzinfo=timezone.utc)
        with patch("time_engine.datetime", _fake_datetime(after_early_close)):
            assert is_market_open("NYSE") is False

    def test_falls_back_to_static_hours_when_no_calendar_mapping(self):
        with patch("time_engine._get_exchange_calendar", return_value=None):
            with patch("time_engine.datetime", _fake_datetime(_SUMMER_UTC)):
                open_utc, close_utc = market_window_utc("NYSE")
        assert open_utc == dtime(13, 30)
        assert close_utc == dtime(20, 0)


# ---------------------------------------------------------------------------
# is_market_open
# ---------------------------------------------------------------------------

class TestIsMarketOpen:
    def test_returns_true_during_nyse_session(self):
        # 17:00 UTC in summer = 13:00 EDT — mid NYSE session
        mid_session = datetime(2026, 7, 15, 17, 0, 0, tzinfo=timezone.utc)
        with patch("time_engine.datetime", _fake_datetime(mid_session)):
            assert is_market_open("NYSE") is True

    def test_returns_false_after_nyse_close(self):
        # 22:00 UTC in summer = 18:00 EDT — after NYSE close at 20:00 UTC
        after_close = datetime(2026, 7, 15, 22, 0, 0, tzinfo=timezone.utc)
        with patch("time_engine.datetime", _fake_datetime(after_close)):
            assert is_market_open("NYSE") is False

    def test_returns_false_before_nyse_open(self):
        # 10:00 UTC in summer = 06:00 EDT — before NYSE open at 13:30 UTC
        pre_open = datetime(2026, 7, 15, 10, 0, 0, tzinfo=timezone.utc)
        with patch("time_engine.datetime", _fake_datetime(pre_open)):
            assert is_market_open("NYSE") is False

    def test_returns_bool(self):
        assert isinstance(is_market_open("NYSE"), bool)


# ---------------------------------------------------------------------------
# is_exchange_holiday
# ---------------------------------------------------------------------------

class TestIsExchangeHoliday:
    def teardown_method(self):
        # Each test may populate the module-level calendar cache with a mocked entry.
        time_engine._calendar_cache.pop("BOGUS_EXCHANGE", None)
        time_engine._uncovered_calendar_warned.discard("BOGUS_EXCHANGE")

    def test_new_years_day_is_a_holiday(self):
        # 2026-01-01 is a Thursday (weekday), NYSE closed for New Year's Day
        new_years = datetime(2026, 1, 1, 15, 0, 0, tzinfo=timezone.utc)
        with patch("time_engine.datetime", _fake_datetime(new_years)):
            assert is_exchange_holiday("NYSE") is True

    def test_july_4th_observed_friday_is_a_holiday(self):
        # 2026-07-04 falls on a Saturday; NYSE observes it Friday 2026-07-03 (AGENTS.md example)
        observed = datetime(2026, 7, 3, 15, 0, 0, tzinfo=timezone.utc)
        with patch("time_engine.datetime", _fake_datetime(observed)):
            assert is_exchange_holiday("NYSE") is True

    def test_ordinary_weekday_is_not_a_holiday(self):
        with patch("time_engine.datetime", _fake_datetime(_SUMMER_UTC)):
            assert is_exchange_holiday("NYSE") is False

    def test_lse_holiday_uses_its_own_calendar(self):
        # 2026-01-01 is also a UK bank holiday (New Year's Day)
        new_years = datetime(2026, 1, 1, 11, 0, 0, tzinfo=timezone.utc)
        with patch("time_engine.datetime", _fake_datetime(new_years)):
            assert is_exchange_holiday("LSE") is True

    def test_unmapped_exchange_fails_open_and_warns_once(self, caplog):
        with caplog.at_level("WARNING", logger="time_engine"):
            assert is_exchange_holiday("BOGUS_EXCHANGE") is False
            assert is_exchange_holiday("BOGUS_EXCHANGE") is False
        warnings = [r for r in caplog.records if "BOGUS_EXCHANGE" in r.getMessage()]
        assert len(warnings) == 1

    def test_none_exchange_uses_home_exchange_config(self):
        with patch("time_engine._load_config", return_value={"HOME_EXCHANGE": "NYSE"}):
            with patch("time_engine.datetime", _fake_datetime(_SUMMER_UTC)):
                assert is_exchange_holiday(None) is False


class TestConcurrentCalendarBuild:
    def test_krx_calendar_builds_under_concurrent_first_use(self):
        """XKRX mutates a class-level Series while building; unlocked concurrent first use corrupted it (prod 2026-10-06..13)."""
        import threading
        previous = time_engine._calendar_cache.pop("KRX", None)
        results = []
        try:
            threads = [
                threading.Thread(target=lambda: results.append(time_engine._get_exchange_calendar("KRX")))
                for _ in range(8)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            assert len(results) == 8
            assert all(r is not None for r in results)
            assert len({id(r) for r in results}) == 1
        finally:
            time_engine._calendar_cache.pop("KRX", None)
            if previous is not None:
                time_engine._calendar_cache["KRX"] = previous


class TestExchangeHadSession:
    def test_ordinary_weekday_had_a_session(self):
        assert time_engine.exchange_had_session("LSE", datetime(2026, 3, 4).date()) is True

    def test_weekend_had_no_session(self):
        assert time_engine.exchange_had_session("LSE", datetime(2026, 3, 7).date()) is False

    def test_good_friday_is_a_lse_closure_but_not_a_weekday_rule(self):
        assert time_engine.exchange_had_session("LSE", datetime(2025, 4, 18).date()) is False
        assert time_engine.exchange_had_session("NYSE", datetime(2025, 4, 18).date()) is False

    def test_exchanges_follow_their_own_holidays(self):
        assert time_engine.exchange_had_session("LSE", datetime(2025, 7, 4).date()) is True
        assert time_engine.exchange_had_session("NYSE", datetime(2025, 7, 4).date()) is False

    def test_unmapped_exchange_falls_back_to_monday_to_friday(self):
        try:
            assert time_engine.exchange_had_session("BOGUS_EXCHANGE", datetime(2026, 3, 4).date()) is True
            assert time_engine.exchange_had_session("BOGUS_EXCHANGE", datetime(2026, 3, 7).date()) is False
        finally:
            time_engine._calendar_cache.pop("BOGUS_EXCHANGE", None)
            time_engine._uncovered_calendar_warned.discard("BOGUS_EXCHANGE")


class TestSessionNeighbours:
    @staticmethod
    def _at(utc, exchange):
        with patch("time_engine.datetime", _fake_datetime(utc)):
            return time_engine.session_neighbours(exchange)

    def test_a_sunday_has_no_session_and_points_at_friday_and_monday(self):
        near = self._at(datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc), "LSE")
        assert near["trading_day"] is False
        assert (near["last_session"], near["next_session"]) == (datetime(2026, 11, 20).date(), datetime(2026, 11, 23).date())

    def test_during_a_session_the_last_session_is_the_one_before_today(self):
        near = self._at(datetime(2026, 11, 20, 15, 0, tzinfo=timezone.utc), "NYSE")
        assert near["trading_day"] is True
        assert (near["last_session"], near["next_session"]) == (datetime(2026, 11, 19).date(), datetime(2026, 11, 23).date())

    def test_after_the_close_today_is_the_last_session(self):
        near = self._at(datetime(2026, 11, 20, 21, 30, tzinfo=timezone.utc), "NYSE")
        assert (near["last_session"], near["next_session"]) == (datetime(2026, 11, 20).date(), datetime(2026, 11, 23).date())

    def test_an_early_close_counts_today_once_it_has_passed(self):
        near = self._at(datetime(2026, 11, 27, 18, 30, tzinfo=timezone.utc), "NYSE")
        assert near["last_session"] == datetime(2026, 11, 27).date()

    def test_a_holiday_is_not_a_trading_day_even_after_the_usual_close(self):
        near = self._at(datetime(2026, 11, 26, 21, 30, tzinfo=timezone.utc), "NYSE")
        assert near["trading_day"] is False
        assert (near["last_session"], near["next_session"]) == (datetime(2026, 11, 25).date(), datetime(2026, 11, 27).date())

    def test_the_open_market_counts_today_after_its_close_on_the_other_markets_holiday(self):
        near = self._at(datetime(2026, 11, 26, 17, 0, tzinfo=timezone.utc), "LSE")
        assert near["trading_day"] is True and near["last_session"] == datetime(2026, 11, 26).date()


class TestTradingDaysSince:
    @pytest.fixture(autouse=True)
    def _home_lse(self):
        with patch.object(time_engine, "_load_config", return_value={"HOME_EXCHANGE": "LSE"}):
            yield

    def test_friday_to_monday_is_one_trading_day(self):
        assert time_engine.trading_days_since(datetime(2026, 11, 6).date(), datetime(2026, 11, 9).date()) == 1

    def test_weekend_days_do_not_count(self):
        friday = datetime(2026, 11, 6).date()
        assert time_engine.trading_days_since(friday, datetime(2026, 11, 7).date()) == 0
        assert time_engine.trading_days_since(friday, datetime(2026, 11, 8).date()) == 0

    def test_same_day_and_reversed_range_count_nothing(self):
        day = datetime(2026, 11, 9).date()
        assert time_engine.trading_days_since(day, day) == 0
        assert time_engine.trading_days_since(day, datetime(2026, 11, 2).date()) == 0

    def test_full_week_counts_five(self):
        assert time_engine.trading_days_since(datetime(2026, 11, 6).date(), datetime(2026, 11, 13).date()) == 5

    def test_day_counts_when_either_default_exchange_traded(self):
        thursday, friday = datetime(2025, 7, 3).date(), datetime(2025, 7, 4).date()
        assert time_engine.trading_days_since(thursday, friday) == 1
        assert time_engine.trading_days_since(thursday, friday, ("NYSE",)) == 0

    def test_holiday_weekend_skips_days_when_every_exchange_was_closed(self):
        thursday = datetime(2026, 4, 2).date()
        assert time_engine.trading_days_since(thursday, datetime(2026, 4, 5).date()) == 0
        assert time_engine.trading_days_since(thursday, datetime(2026, 4, 6).date()) == 1
        assert time_engine.trading_days_since(thursday, datetime(2026, 4, 6).date(), ("LSE",)) == 0


class TestSessionCloseUtc:
    def test_regular_nyse_close_follows_daylight_saving(self):
        assert time_engine.session_close_utc("NYSE", datetime(2026, 1, 6).date()) == datetime(2026, 1, 6, 21, 0, tzinfo=timezone.utc)
        assert time_engine.session_close_utc("NYSE", datetime(2026, 7, 7).date()) == datetime(2026, 7, 7, 20, 0, tzinfo=timezone.utc)

    def test_early_close_is_honoured(self):
        assert time_engine.session_close_utc("NYSE", datetime(2025, 11, 28).date()) == datetime(2025, 11, 28, 18, 0, tzinfo=timezone.utc)

    def test_lse_close_is_utc_aware(self):
        close = time_engine.session_close_utc("LSE", datetime(2026, 7, 7).date())
        assert close.tzinfo is not None and close == datetime(2026, 7, 7, 15, 30, tzinfo=timezone.utc)

    def test_non_session_date_falls_back_to_static_hours(self):
        saturday = time_engine.session_close_utc("NYSE", datetime(2026, 1, 3).date())
        assert saturday == datetime(2026, 1, 3, 21, 0, tzinfo=timezone.utc)


class TestSessionOpenUtc:
    def test_regular_nyse_open(self):
        assert time_engine.session_open_utc("NYSE", datetime(2026, 1, 6).date()) == datetime(2026, 1, 6, 14, 30, tzinfo=timezone.utc)

    def test_the_first_session_after_a_clock_change(self):
        assert time_engine.session_open_utc("NYSE", datetime(2026, 3, 9).date()) == datetime(2026, 3, 9, 13, 30, tzinfo=timezone.utc)
        assert time_engine.session_open_utc("LSE", datetime(2026, 3, 30).date()) == datetime(2026, 3, 30, 7, 0, tzinfo=timezone.utc)

    def test_non_session_date_falls_back_to_static_hours(self):
        saturday = time_engine.session_open_utc("NYSE", datetime(2026, 1, 3).date())
        assert saturday == datetime(2026, 1, 3, 14, 30, tzinfo=timezone.utc)


class TestIsMarketOpenHolidayVeto:
    def test_holiday_overrides_otherwise_open_hours(self):
        # 15:00 UTC on 2026-01-01 (Thursday) = 10:00 EST, mid NYSE session hours were it a
        # trading day — but it's New Year's Day, so is_market_open must still return False.
        new_years_mid_session = datetime(2026, 1, 1, 15, 0, 0, tzinfo=timezone.utc)
        with patch("time_engine.datetime", _fake_datetime(new_years_mid_session)):
            assert is_market_open("NYSE") is False


# ---------------------------------------------------------------------------
# reset_cron_trigger_params
# ---------------------------------------------------------------------------

class TestResetCronTriggerParams:
    def test_nyse_fires_at_1605_et(self):
        params = reset_cron_trigger_params("NYSE")
        # NYSE close 16:00 ET + 5 min = 16:05 ET
        assert params["hour"] == 16
        assert params["minute"] == 5

    def test_lse_fires_at_1635_london(self):
        params = reset_cron_trigger_params("LSE")
        # LSE close 16:30 London + 5 min = 16:35 London
        assert params["hour"] == 16
        assert params["minute"] == 35

    def test_timezone_is_exchange_tz(self):
        assert reset_cron_trigger_params("NYSE")["timezone"] == "America/New_York"
        assert reset_cron_trigger_params("LSE")["timezone"] == "Europe/London"

    def test_day_of_week_is_weekdays(self):
        assert reset_cron_trigger_params("NYSE")["day_of_week"] == "mon-fri"

    def test_none_exchange_uses_home_exchange_config(self):
        with patch("time_engine._load_config", return_value={"HOME_EXCHANGE": "LSE"}):
            params = reset_cron_trigger_params(None)
        assert params["timezone"] == "Europe/London"


# ---------------------------------------------------------------------------
# _load_exchange_registry — self-healing fallback
# ---------------------------------------------------------------------------

class TestLoadExchangeRegistry:

    def _reset_cache(self):
        """Force next _load_exchange_registry() call to re-read from disk."""
        orig = time_engine._registry_cache
        time_engine._registry_cache = None
        return orig

    def test_missing_file_falls_back_to_builtin(self, tmp_path):
        with patch("time_engine._EXCHANGE_HOURS_PATH", str(tmp_path / "nonexistent.json")):
            saved = self._reset_cache()
            try:
                result = _load_exchange_registry()
            finally:
                time_engine._registry_cache = saved
        assert "NYSE" in result
        assert result == _BUILTIN_EXCHANGE_HOURS

    def test_malformed_json_falls_back_to_builtin(self, tmp_path):
        bad = tmp_path / "bad.json"
        bad.write_text("NOT JSON {{{")
        with patch("time_engine._EXCHANGE_HOURS_PATH", str(bad)):
            saved = self._reset_cache()
            try:
                result = _load_exchange_registry()
            finally:
                time_engine._registry_cache = saved
        assert result == _BUILTIN_EXCHANGE_HOURS

    def test_valid_json_file_is_loaded(self, tmp_path):
        custom = {"CUSTOM_X": {"open": "10:00", "close": "18:00", "tz": "UTC"}}
        p = tmp_path / "exchange_hours.json"
        p.write_text(json.dumps(custom))
        with patch("time_engine._EXCHANGE_HOURS_PATH", str(p)):
            saved = self._reset_cache()
            try:
                result = _load_exchange_registry()
            finally:
                time_engine._registry_cache = saved
        assert "CUSTOM_X" in result

    def test_reload_exchange_registry_invalidates_suffix_cache(self, tmp_path):
        custom = {
            "CUSTOM_EXCH": {
                "open": "09:00", "close": "17:00", "tz": "UTC",
                "currency": "XXX", "suffixes": [".XX"],
            }
        }
        p = tmp_path / "exchange_hours.json"
        p.write_text(json.dumps(custom))
        # Reload so the new registry and suffix map are active
        with patch("time_engine._EXCHANGE_HOURS_PATH", str(p)):
            reload_exchange_registry()
            result = ticker_exchange("TICKER.XX")
        # Reload back to real file for subsequent tests
        reload_exchange_registry()
        assert result == "CUSTOM_EXCH"


# ---------------------------------------------------------------------------
# ticker_exchange — multi-part suffix matching
# ---------------------------------------------------------------------------

class TestTickerExchangeMultiSuffix:

    def test_four_char_suffix_matched(self):
        # Inject a 4-char suffix directly into the suffix map for isolation
        fake_map = {".TWOO": "CUSTOM_EX", **{k: v for k, v in time_engine._SUFFIX_TO_EXCHANGE.items()}}
        with patch("time_engine._suffix_cache", fake_map):
            assert ticker_exchange("TICKER.TWOO") == "CUSTOM_EX"

    def test_two_char_suffix_still_works(self):
        # .DE is 2 chars — must still resolve via new length-priority loop
        assert ticker_exchange("SAP.DE") == "XETRA"

    def test_unknown_suffix_falls_through_to_currency(self):
        # .ZZ not in registry → should fall through to currency USD → NYSE
        assert ticker_exchange("FOO.ZZ", currency="USD") == "NYSE"


# ---------------------------------------------------------------------------
# is_trading_session
# ---------------------------------------------------------------------------

class TestIsTradingSession:
    def test_returns_false_on_saturday(self):
        # 2026-06-13 is a Saturday; 15:00 UTC is within NYSE summer hours
        saturday_mid_session = datetime(2026, 6, 13, 15, 0, 0, tzinfo=timezone.utc)
        with patch("time_engine.datetime", _fake_datetime(saturday_mid_session)):
            assert is_trading_session("NYSE") is False

    def test_returns_false_on_sunday(self):
        sunday_mid_session = datetime(2026, 6, 14, 15, 0, 0, tzinfo=timezone.utc)
        with patch("time_engine.datetime", _fake_datetime(sunday_mid_session)):
            assert is_trading_session("NYSE") is False

    def test_returns_true_weekday_during_session(self):
        # 2026-06-11 is a Thursday; 17:00 UTC is mid-NYSE-session in summer
        thursday_mid = datetime(2026, 6, 11, 17, 0, 0, tzinfo=timezone.utc)
        with patch("time_engine.datetime", _fake_datetime(thursday_mid)):
            assert is_trading_session("NYSE") is True

    def test_returns_false_weekday_outside_session(self):
        # 2026-06-11 Thursday; 10:00 UTC is before NYSE opens in summer
        thursday_pre = datetime(2026, 6, 11, 10, 0, 0, tzinfo=timezone.utc)
        with patch("time_engine.datetime", _fake_datetime(thursday_pre)):
            assert is_trading_session("NYSE") is False

    def test_returns_bool(self):
        assert isinstance(is_trading_session("NYSE"), bool)


# ---------------------------------------------------------------------------
# exchange_tz
# ---------------------------------------------------------------------------

class TestExchangeTz:
    def test_nyse_returns_america_new_york(self):
        assert exchange_tz("NYSE") == "America/New_York"

    def test_lse_returns_europe_london(self):
        assert exchange_tz("LSE") == "Europe/London"

    def test_xetra_returns_europe_berlin(self):
        assert exchange_tz("XETRA") == "Europe/Berlin"

    def test_tse_returns_asia_tokyo(self):
        assert exchange_tz("TSE") == "Asia/Tokyo"

    def test_unknown_exchange_falls_back_to_nyse_tz(self):
        # Unrecognised exchange → fallback is NYSE
        assert exchange_tz("BOGUS") == "America/New_York"


class TestExchangeLocalDate:
    def test_new_york_date_lags_utc_after_midnight_utc(self):
        fixed = datetime(2026, 7, 16, 2, 0, 0, tzinfo=timezone.utc)
        with patch("time_engine.datetime", _fake_datetime(fixed)):
            assert time_engine.exchange_local_date("NYSE").isoformat() == "2026-07-15"

    def test_tokyo_date_leads_utc_late_evening(self):
        fixed = datetime(2026, 7, 15, 20, 0, 0, tzinfo=timezone.utc)
        with patch("time_engine.datetime", _fake_datetime(fixed)):
            assert time_engine.exchange_local_date("TSE").isoformat() == "2026-07-16"


# ---------------------------------------------------------------------------
# to_local / fmt_time / fmt_datetime
# ---------------------------------------------------------------------------

_UTC_NOON = datetime(2026, 1, 15, 12, 0, 0, tzinfo=timezone.utc)  # 12:00 UTC, winter


class TestToLocal:
    def test_aware_utc_converted_to_user_tz(self):
        _UTC_CONFIG = {"USER_TIMEZONE": "Europe/London"}
        with patch("time_engine._load_config", return_value=_UTC_CONFIG):
            local = to_local(_UTC_NOON)
        # Europe/London in January is UTC+0, so hour should be 12
        assert local.hour == 12
        assert local.tzinfo is not None

    def test_naive_datetime_treated_as_utc(self):
        naive = datetime(2026, 1, 15, 12, 0, 0)
        _UTC_CONFIG = {"USER_TIMEZONE": "America/New_York"}
        with patch("time_engine._load_config", return_value=_UTC_CONFIG):
            local = to_local(naive)
        # EST is UTC-5; noon UTC → 07:00 EST in January
        assert local.hour == 7

    def test_returns_aware_datetime(self):
        _UTC_CONFIG = {"USER_TIMEZONE": "Europe/London"}
        with patch("time_engine._load_config", return_value=_UTC_CONFIG):
            local = to_local(_UTC_NOON)
        assert local.tzinfo is not None


class TestFmtTime:
    def test_returns_string_with_time_and_tz_abbreviation(self):
        _UTC_CONFIG = {"USER_TIMEZONE": "Europe/London"}
        with patch("time_engine._load_config", return_value=_UTC_CONFIG):
            result = fmt_time(_UTC_NOON)
        # Should look like "12:00 GMT" in January
        assert ":" in result
        assert len(result) > 4

    def test_format_pattern_hhmm_tz(self):
        _UTC_CONFIG = {"USER_TIMEZONE": "Europe/London"}
        with patch("time_engine._load_config", return_value=_UTC_CONFIG):
            result = fmt_time(_UTC_NOON)
        parts = result.split(" ")
        assert len(parts) == 2
        assert ":" in parts[0]


class TestFmtDatetime:
    def test_includes_date_time_and_tz(self):
        _UTC_CONFIG = {"USER_TIMEZONE": "Europe/London"}
        with patch("time_engine._load_config", return_value=_UTC_CONFIG):
            result = fmt_datetime(_UTC_NOON)
        # Format: "2026-01-15 12:00 GMT"
        assert result.startswith("2026-01-15")
        assert "12:00" in result

    def test_returns_string(self):
        _UTC_CONFIG = {"USER_TIMEZONE": "Europe/London"}
        with patch("time_engine._load_config", return_value=_UTC_CONFIG):
            result = fmt_datetime(_UTC_NOON)
        assert isinstance(result, str)


class TestParseStoredUtc:
    def test_every_stored_form_gives_an_aware_utc_datetime(self):
        expected = datetime(2026, 1, 15, 12, 0, tzinfo=timezone.utc)
        assert parse_stored_utc("2026-01-15 12:00:00") == expected
        assert parse_stored_utc("2026-01-15 12:00") == expected
        assert parse_stored_utc("2026-01-15T12:00:00") == expected
        assert parse_stored_utc("2026-01-15T12:00:00.000000") == expected

    def test_result_is_aware_so_it_subtracts_from_now(self):
        parsed = parse_stored_utc("2026-01-15 12:00:00")
        assert parsed.tzinfo is timezone.utc
        assert (datetime.now(timezone.utc) - parsed).total_seconds() > 0

    def test_empty_or_unparseable_gives_none(self):
        assert parse_stored_utc(None) is None
        assert parse_stored_utc("") is None
        assert parse_stored_utc("not-a-date") is None
        assert parse_stored_utc("2026-01-15") is None


class TestFmtStoredUtc:
    _LONDON = {"USER_TIMEZONE": "Europe/London"}
    _NEW_YORK = {"USER_TIMEZONE": "America/New_York"}

    def test_seconds_format_converted_to_user_tz(self):
        with patch("time_engine._load_config", return_value=self._NEW_YORK):
            assert fmt_stored_utc("2026-01-15 12:00:00") == "2026-01-15 07:00 EST"

    def test_minutes_format_accepted(self):
        with patch("time_engine._load_config", return_value=self._LONDON):
            assert fmt_stored_utc("2026-06-08 14:30") == "2026-06-08 15:30 BST"

    def test_iso_forms_accepted(self):
        with patch("time_engine._load_config", return_value=self._LONDON):
            assert fmt_stored_utc("2026-01-15T12:00:00") == "2026-01-15 12:00 GMT"
            assert fmt_stored_utc("2026-01-15T12:00:00.123456") == "2026-01-15 12:00 GMT"

    def test_matches_fmt_datetime_of_the_utc_instant(self):
        with patch("time_engine._load_config", return_value=self._NEW_YORK):
            assert fmt_stored_utc("2026-01-15 12:00:00") == fmt_datetime(_UTC_NOON)

    def test_empty_gives_fallback(self):
        assert fmt_stored_utc(None) is None
        assert fmt_stored_utc("") is None
        assert fmt_stored_utc("", fallback="Never") == "Never"
        assert fmt_stored_utc(None, fallback="") == ""

    def test_unparseable_returned_unchanged(self):
        assert fmt_stored_utc("not-a-date") == "not-a-date"
        assert fmt_stored_utc("Never", fallback="x") == "Never"


# ---------------------------------------------------------------------------
# fmt_reset_time
# ---------------------------------------------------------------------------

class TestFmtResetTime:
    def test_returns_string(self):
        _UTC_CONFIG = {"USER_TIMEZONE": "Europe/London", "HOME_EXCHANGE": "NYSE"}
        with patch("time_engine._load_config", return_value=_UTC_CONFIG):
            result = fmt_reset_time("NYSE")
        assert isinstance(result, str)

    def test_contains_colon(self):
        _UTC_CONFIG = {"USER_TIMEZONE": "Europe/London", "HOME_EXCHANGE": "NYSE"}
        with patch("time_engine._load_config", return_value=_UTC_CONFIG):
            result = fmt_reset_time("NYSE")
        assert ":" in result

    def test_lse_reset_is_after_close(self):
        # LSE closes at 16:30; reset fires at 16:35 Europe/London
        # In UTC+0 (winter) this should be "16:35 GMT"
        _UTC_CONFIG = {"USER_TIMEZONE": "Europe/London", "HOME_EXCHANGE": "LSE"}
        with patch("time_engine._load_config", return_value=_UTC_CONFIG):
            result = fmt_reset_time("LSE")
        assert "16:35" in result


class TestLastSettledSessionClose:
    @pytest.mark.parametrize("now,expected", [
        (datetime(2026, 7, 15, 15, 50, tzinfo=timezone.utc), datetime(2026, 7, 15, 15, 45, tzinfo=timezone.utc)),
        (datetime(2026, 7, 15, 15, 40, tzinfo=timezone.utc), datetime(2026, 7, 14, 15, 45, tzinfo=timezone.utc)),
        (datetime(2026, 7, 18, 12, 0, tzinfo=timezone.utc), datetime(2026, 7, 17, 15, 45, tzinfo=timezone.utc)),
        (datetime(2026, 12, 28, 10, 0, tzinfo=timezone.utc), datetime(2026, 12, 24, 12, 45, tzinfo=timezone.utc)),
    ], ids=["after-delayed-close", "before-delayed-close", "weekend", "holiday-after-early-close"])
    def test_lse_calendar_close_plus_quote_delay(self, now, expected):
        with patch("time_engine.datetime", _fake_datetime(now)):
            assert last_settled_session_close_utc("LSE") == expected

    def test_static_hours_fallback_skips_weekend(self):
        with patch("time_engine.datetime", _fake_datetime(datetime(2026, 7, 18, 12, 0, tzinfo=timezone.utc))), \
             patch("time_engine._get_exchange_calendar", return_value=None):
            assert last_settled_session_close_utc("LSE") == datetime(2026, 7, 17, 15, 45, tzinfo=timezone.utc)


class TestLastFxTradingInstant:
    FRIDAY_CLOSE = datetime(2026, 12, 11, 22, 0, tzinfo=timezone.utc)

    @pytest.mark.parametrize("now,expected", [
        (datetime(2026, 12, 9, 3, 0, tzinfo=timezone.utc), None),
        (datetime(2026, 12, 11, 21, 59, tzinfo=timezone.utc), None),
        (datetime(2026, 12, 11, 22, 30, tzinfo=timezone.utc), FRIDAY_CLOSE),
        (datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc), FRIDAY_CLOSE),
        (datetime(2026, 12, 13, 21, 59, tzinfo=timezone.utc), FRIDAY_CLOSE),
        (datetime(2026, 12, 13, 22, 0, tzinfo=timezone.utc), None),
        (datetime(2026, 7, 11, 12, 0, tzinfo=timezone.utc), datetime(2026, 7, 10, 21, 0, tzinfo=timezone.utc)),
        (datetime(2026, 3, 8, 21, 0, tzinfo=timezone.utc), None),
    ], ids=["weekday", "friday before the close", "friday after the close", "saturday", "sunday before reopening", "sunday reopening", "summer time", "sunday the clocks change"])
    def test_now_or_fridays_new_york_close(self, now, expected):
        assert last_fx_trading_instant(now) == (expected or now)


class TestLastSessionOpen:
    @pytest.mark.parametrize("now,expected", [
        (datetime(2026, 12, 4, 14, 29, tzinfo=timezone.utc), datetime(2026, 12, 3, 14, 30, tzinfo=timezone.utc)),
        (datetime(2026, 12, 4, 14, 30, tzinfo=timezone.utc), datetime(2026, 12, 4, 14, 30, tzinfo=timezone.utc)),
        (datetime(2026, 12, 4, 20, 0, tzinfo=timezone.utc), datetime(2026, 12, 4, 14, 30, tzinfo=timezone.utc)),
        (datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc), datetime(2026, 12, 4, 14, 30, tzinfo=timezone.utc)),
        (datetime(2026, 11, 27, 8, 0, tzinfo=timezone.utc), datetime(2026, 11, 25, 14, 30, tzinfo=timezone.utc)),
    ], ids=["before-open", "at-open-minute", "after-open", "monday-morning", "after-thanksgiving"])
    def test_nyse_open_of_the_latest_started_session(self, now, expected):
        with patch("time_engine.datetime", _fake_datetime(now)):
            assert last_session_open_utc("NYSE") == expected

    def test_lse_open(self):
        with patch("time_engine.datetime", _fake_datetime(datetime(2026, 12, 4, 9, 0, tzinfo=timezone.utc))):
            assert last_session_open_utc("LSE") == datetime(2026, 12, 4, 8, 0, tzinfo=timezone.utc)

    def test_static_hours_fallback_skips_weekend(self):
        with patch("time_engine.datetime", _fake_datetime(datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc))), \
             patch("time_engine._get_exchange_calendar", return_value=None):
            assert last_session_open_utc("LSE") == datetime(2026, 12, 4, 8, 0, tzinfo=timezone.utc)


class TestReportedSession:
    """Windows Yahoo reports for instruments no exchange calendar models: FX (London day), futures (New York day), CBOE rates (Chicago 07:20-14:00)."""

    @pytest.mark.parametrize("now,bar_date,tz,end,expected", [
        (datetime(2026, 10, 9, 21, 33, tzinfo=timezone.utc), "2026-10-09", "Europe/London", "23:59", True),
        (datetime(2026, 10, 9, 21, 33, tzinfo=timezone.utc), "2026-10-08", "Europe/London", "23:59", False),
        (datetime(2026, 10, 9, 23, 30, tzinfo=timezone.utc), "2026-10-09", "Europe/London", "23:59", False),
        (datetime(2026, 10, 9, 23, 30, tzinfo=timezone.utc), "2026-10-10", "Europe/London", "23:59", True),
        (datetime(2026, 10, 10, 2, 0, tzinfo=timezone.utc), "2026-10-09", "America/New_York", "23:59", True),
        (datetime(2026, 10, 10, 5, 0, tzinfo=timezone.utc), "2026-10-09", "America/New_York", "23:59", False),
        (datetime(2026, 10, 9, 18, 30, tzinfo=timezone.utc), "2026-10-09", "America/Chicago", "14:00", True),
        (datetime(2026, 10, 9, 19, 30, tzinfo=timezone.utc), "2026-10-09", "America/Chicago", "14:00", False),
    ], ids=["fx-after-nyse-close", "fx-prior-day", "fx-after-london-midnight", "fx-new-day-bar",
            "futures-new-york-evening", "futures-after-new-york-midnight", "rates-in-session", "rates-after-close"])
    def test_bar_still_forming(self, now, bar_date, tz, end, expected):
        from datetime import date
        with patch("time_engine.datetime", _fake_datetime(now)):
            assert reported_bar_still_forming(date.fromisoformat(bar_date), tz, end) is expected

    @pytest.mark.parametrize("now,tz,end,expected", [
        (datetime(2026, 10, 9, 21, 33, tzinfo=timezone.utc), "Europe/London", "23:59", True),
        (datetime(2026, 10, 10, 2, 0, tzinfo=timezone.utc), "America/New_York", "23:59", True),
        (datetime(2026, 10, 9, 18, 30, tzinfo=timezone.utc), "America/Chicago", "14:00", True),
        (datetime(2026, 10, 9, 19, 30, tzinfo=timezone.utc), "America/Chicago", "14:00", False),
    ], ids=["fx-after-nyse-close", "futures-new-york-evening", "rates-in-session", "rates-after-close"])
    def test_window_open(self, now, tz, end, expected):
        with patch("time_engine.datetime", _fake_datetime(now)):
            assert reported_window_open(tz, end) is expected

    @pytest.mark.parametrize("now,tz,end", [
        (datetime(2026, 10, 10, 10, 0, tzinfo=timezone.utc), "America/Chicago", "14:00"),
        (datetime(2026, 10, 10, 10, 0, tzinfo=timezone.utc), "Europe/London", "23:59"),
        (datetime(2026, 10, 10, 10, 0, tzinfo=timezone.utc), "America/New_York", "23:59"),
        (datetime(2026, 10, 11, 10, 0, tzinfo=timezone.utc), "America/Chicago", "14:00"),
    ], ids=["rates-saturday", "fx-saturday", "futures-saturday", "rates-sunday"])
    def test_window_is_open_all_weekend_by_decision(self, now, tz, end):
        """Accepted 2026-10-16: the stored session carries no weekday or holiday, so the weekend refresh of an unchanged price is pinned, not a bug; a veto needs an instrument-kind signal because FX and futures reopen Sunday evening."""
        with patch("time_engine.datetime", _fake_datetime(now)):
            assert reported_window_open(tz, end) is True

    @pytest.mark.parametrize("now,tz,end,expected", [
        (datetime(2026, 10, 9, 18, 30, tzinfo=timezone.utc), "America/Chicago", "14:00", datetime(2026, 10, 8, 19, 0, tzinfo=timezone.utc)),
        (datetime(2026, 10, 9, 19, 30, tzinfo=timezone.utc), "America/Chicago", "14:00", datetime(2026, 10, 9, 19, 0, tzinfo=timezone.utc)),
        (datetime(2026, 10, 9, 21, 33, tzinfo=timezone.utc), "Europe/London", "23:59", datetime(2026, 10, 8, 22, 59, tzinfo=timezone.utc)),
        (datetime(2026, 10, 10, 14, 0, tzinfo=timezone.utc), "Europe/London", "23:59", datetime(2026, 10, 9, 22, 59, tzinfo=timezone.utc)),
    ], ids=["rates-before-end", "rates-after-end", "fx-before-end", "fx-weekend"])
    def test_last_session_end(self, now, tz, end, expected):
        with patch("time_engine.datetime", _fake_datetime(now)):
            assert last_reported_session_end_utc(tz, end) == expected

    def test_local_hm_from_epoch_reads_the_window_end_in_the_exchange_timezone(self):
        assert local_hm_from_epoch(1791572400, "America/Chicago") == "14:00"
        assert local_hm_from_epoch(1791586740, "Europe/London") == "23:59"


class TestHomeExchangeDayStart:
    def test_the_start_of_a_date_on_the_home_exchange_in_utc_with_dst(self):
        from datetime import date
        with patch("time_engine._load_config", return_value={"HOME_EXCHANGE": "NYSE"}):
            assert time_engine.home_exchange_day_start_utc(date(2026, 1, 15)) == datetime(2026, 1, 15, 5, 0, tzinfo=timezone.utc)
            assert time_engine.home_exchange_day_start_utc(date(2026, 7, 15)) == datetime(2026, 7, 15, 4, 0, tzinfo=timezone.utc)
        with patch("time_engine._load_config", return_value={"HOME_EXCHANGE": "LSE"}):
            assert time_engine.home_exchange_day_start_utc(date(2026, 7, 15)) == datetime(2026, 7, 14, 23, 0, tzinfo=timezone.utc)


class TestExchangeSessions:
    def test_an_exchange_holiday_and_the_weekend_are_skipped(self):
        sessions = time_engine.exchange_sessions("NYSE", datetime(2026, 12, 23).date(), datetime(2026, 12, 28).date())
        assert sessions == [datetime(2026, 12, 23).date(), datetime(2026, 12, 24).date(), datetime(2026, 12, 28).date()]

    def test_an_unmapped_exchange_falls_back_to_every_weekday(self):
        sessions = time_engine.exchange_sessions("NO_SUCH_EXCHANGE", datetime(2026, 12, 24).date(), datetime(2026, 12, 28).date())
        assert sessions == [datetime(2026, 12, 24).date(), datetime(2026, 12, 25).date(), datetime(2026, 12, 28).date()]

    def test_a_range_outside_the_calendar_gives_no_sessions(self):
        assert time_engine.exchange_sessions("NYSE", datetime(1900, 1, 1).date(), datetime(1900, 1, 10).date()) == []

    def test_a_range_starting_before_the_calendar_is_clipped_to_it(self):
        sessions = time_engine.exchange_sessions("NYSE", datetime(1900, 1, 1).date(), datetime(2026, 12, 28).date())
        assert sessions and sessions[0].year > 1900 and sessions[-1] == datetime(2026, 12, 28).date()


class TestExchangeClosures:
    @staticmethod
    def _closures(exchange, start, end):
        rows = time_engine.exchange_closures(exchange, datetime.fromisoformat(start).date(), datetime.fromisoformat(end).date())
        return [(day.isoformat(), close and close.strftime("%Y-%m-%d %H:%M")) for day, close in rows]

    def test_london_at_the_turn_of_the_year(self):
        assert self._closures("LSE", "2026-12-21", "2027-01-05") == [
            ("2026-12-24", "2026-12-24 12:30"), ("2026-12-25", None), ("2026-12-28", None), ("2026-12-31", "2026-12-31 12:30"), ("2027-01-01", None),
        ]

    def test_new_york_at_the_turn_of_the_year(self):
        assert self._closures("NYSE", "2026-12-21", "2027-01-05") == [("2026-12-24", "2026-12-24 18:00"), ("2026-12-25", None), ("2027-01-01", None)]

    def test_an_ordinary_week_and_a_weekend_have_none(self):
        assert self._closures("NYSE", "2026-12-07", "2026-12-13") == []
        assert self._closures("NYSE", "2026-12-12", "2026-12-13") == []

    def test_an_exchange_without_a_calendar_is_unknown_not_open(self):
        assert time_engine.exchange_closures("NO_SUCH_EXCHANGE", datetime(2026, 12, 24).date(), datetime(2026, 12, 28).date()) is None


class TestCalendarRange:
    @pytest.fixture(autouse=True)
    def _fresh_calendars(self):
        saved = [dict(x) for x in (time_engine._calendar_cache, time_engine._calendar_built_year)]
        yield
        for live, old in zip((time_engine._calendar_cache, time_engine._calendar_built_year), saved):
            live.clear()
            live.update(old)

    def test_the_calendar_reaches_the_end_of_the_second_year_ahead(self):
        year = datetime.now(timezone.utc).year
        time_engine._calendar_cache.pop("NYSE", None)
        assert time_engine._get_exchange_calendar("NYSE").last_session.year == year + 3

    def test_a_calendar_built_in_an_earlier_year_is_built_again(self):
        old = time_engine._get_exchange_calendar("LSE")
        assert time_engine._get_exchange_calendar("LSE") is old
        time_engine._calendar_built_year["LSE"] = datetime.now(timezone.utc).year - 1
        with patch("time_engine._build_calendar", return_value="rebuilt") as build:
            assert time_engine._get_exchange_calendar("LSE") == "rebuilt"
            assert time_engine._get_exchange_calendar("LSE") == "rebuilt"
        build.assert_called_once()

    def test_a_failed_new_year_build_keeps_the_calendar_in_use(self):
        old = time_engine._get_exchange_calendar("LSE")
        time_engine._calendar_built_year["LSE"] = datetime.now(timezone.utc).year - 1
        with patch("time_engine._build_calendar", side_effect=RuntimeError("boom")) as build:
            assert time_engine._get_exchange_calendar("LSE") is old
            assert time_engine._get_exchange_calendar("LSE") is old
        build.assert_called_once()

    def test_an_exchange_the_library_bounds_gets_its_default_range(self):
        with patch("time_engine.xcals.get_calendar", side_effect=[ValueError("end too late"), "bounded"]):
            assert time_engine._build_calendar("XSHG", 2026) == "bounded"

    def test_past_the_end_of_its_calendar_an_exchange_falls_back_to_monday_to_friday(self, caplog, monkeypatch):
        import exchange_calendars
        monkeypatch.setattr(time_engine, "_uncovered_calendar_warned", set())
        time_engine._calendar_cache["SSE"] = exchange_calendars.get_calendar("XSHG", start="2020-01-01", end="2026-06-30")
        time_engine._calendar_built_year.pop("SSE", None)
        tuesday = datetime(2026, 8, 4, 3, 0, tzinfo=timezone.utc)
        with patch("time_engine.datetime", _fake_datetime(tuesday)), caplog.at_level("WARNING", logger="time_engine"):
            assert time_engine.exchange_had_session("SSE", tuesday.date()) is True
            assert time_engine.exchange_had_session("SSE", datetime(2026, 8, 8).date()) is False
            assert is_exchange_holiday("SSE") is False
            assert isinstance(time_engine.is_market_open("SSE"), bool)
            assert time_engine.session_neighbours("SSE")["next_session"] == datetime(2026, 8, 5).date()
            assert last_session_open_utc("SSE") <= tuesday
            assert time_engine.last_settled_session_close_utc("SSE") <= tuesday
        assert [r.levelname for r in caplog.records] == ["WARNING"]

    def test_the_evening_of_a_calendars_last_day_logs_no_error(self, caplog):
        import exchange_calendars
        time_engine._calendar_cache["SSE"] = exchange_calendars.get_calendar("XSHG", start="2020-01-01", end="2026-06-30")
        time_engine._calendar_built_year.pop("SSE", None)
        evening = datetime(2026, 6, 30, 22, 0, tzinfo=timezone.utc)
        with patch("time_engine.datetime", _fake_datetime(evening)):
            assert last_session_open_utc("SSE").date() == evening.date()
            assert time_engine.last_settled_session_close_utc("SSE").date() == evening.date()
        assert not [r for r in caplog.records if r.levelname == "ERROR"]

    def test_the_days_before_the_end_of_a_calendar_still_know_its_holidays(self):
        assert time_engine.exchange_had_session("SSE", datetime(2026, 10, 1).date()) is False

    def test_last_session_open_can_be_asked_for_an_earlier_moment(self):
        assert last_session_open_utc("NYSE", datetime(2026, 12, 23, 9, 30, tzinfo=timezone.utc)) == datetime(2026, 12, 22, 14, 30, tzinfo=timezone.utc)
        assert last_session_open_utc("NYSE", datetime(2026, 12, 23, 15, 0, tzinfo=timezone.utc)) == datetime(2026, 12, 23, 14, 30, tzinfo=timezone.utc)


@pytest.mark.parametrize("day,sessions,expected", [
    ("2026-12-29", 1, "2026-12-24"),  # 25 and 28 December 2026: London was shut
    ("2026-12-29", 5, "2026-12-18"),
    ("2026-12-27", 1, "2026-12-24"),
])
def test_session_before_counts_sessions_not_days(day, sessions, expected):
    from datetime import date
    assert time_engine.session_before("LSE", date.fromisoformat(day), sessions) == date.fromisoformat(expected)


def test_session_before_counts_weekdays_past_the_end_of_the_calendar():
    from datetime import date
    with patch("time_engine._calendar_covering", return_value=None):
        assert time_engine.session_before("SSE", date(2027, 1, 12), 5) == date(2027, 1, 5)
