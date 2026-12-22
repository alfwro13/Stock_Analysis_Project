"""Upcoming earnings dates: the stores' newest-fetch rule, the resolver's source order per market, and the LSE Data collection and research hook that feed it."""
from datetime import datetime, timedelta, timezone

import pytest

from data_sources import earnings, lsedata
from data_sources import gate as gate_module
from data_sources.gate import ProviderGate
from db import data_source_stores as stores
from db import data_sources as store
from db.database import get_connection

from .test_lsedata import KEY, FakeVendor, earnings_csv

pytestmark = pytest.mark.restore_tables("earnings_events", "data_source_call_stats", "data_source_call_log", "data_source_state",
                                        "data_source_symbols", "alert_state", "system_notifications")

US, UK, OTHER = "ZZEARN", "ZZEARN.L", "ZZEARN.DE"
NOW = datetime.now(timezone.utc)


def day(offset):
    return (NOW + timedelta(days=offset)).strftime("%Y-%m-%d")


def stamp(days_ago=0):
    return store.utc_stamp(NOW - timedelta(days=days_ago))


def yahoo_info(offset):
    moment = datetime.fromisoformat(day(offset)).replace(hour=12, tzinfo=timezone.utc)
    return {"earningsTimestamp": int(moment.timestamp())}


def seed(ticker, source, report_date, days_ago=0, **fields):
    row = (report_date, fields.get("timing"), None, None, fields.get("eps_est"), fields.get("eps_act"), None, None, None, fields.get("currency"))
    stores.save_earnings_events(ticker, source, stamp(days_ago), [row])


def stored(ticker):
    conn = get_connection()
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM earnings_events WHERE ticker = ? ORDER BY report_date, source", (ticker,)).fetchall()]
    finally:
        conn.close()


@pytest.fixture(autouse=True)
def _clean():
    conn = get_connection()
    try:
        conn.execute("DELETE FROM earnings_events WHERE ticker LIKE 'ZZEARN%'")
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def lsedata_on(monkeypatch):
    fresh = ProviderGate("lsedata", cooldown_seconds=60, persist_cooldown=False)
    monkeypatch.setattr(lsedata, "GATE", fresh)
    monkeypatch.setattr(lsedata, "_auth_refused", False)
    monkeypatch.setenv("LSE_DATA_API_KEY", KEY)
    monkeypatch.setattr(lsedata, "load_config", lambda: {"DATA_SOURCES": {"lsedata": {"enabled": True, "calls_per_minute": 0, "rows_per_day": 0, "concurrent_downloads": 0}}})
    yield
    gate_module.flush()


class TestStores:
    def test_a_calendar_row_keeps_the_estimates_of_the_same_report(self):
        seed(US, "finviz", day(5), days_ago=2, eps_est=1.5, eps_act=None, timing="AMC", currency="USD")
        stores.save_earnings_calendar("finviz", stamp(), [(US, day(5), None)])
        [row] = stored(US)
        assert row["eps_est"] == 1.5 and row["timing"] == "AMC" and row["currency"] == "USD" and row["fetched_at"] == stamp()

    def test_a_calendar_row_fills_a_missing_timing_and_counts_new_rows(self):
        assert stores.save_earnings_calendar("finviz", stamp(), [(US, day(5), "BMO"), (UK, day(6), None)]) == 2
        assert stores.save_earnings_calendar("finviz", stamp(), [(US, day(5), "AMC"), (UK, day(6), "BMO")]) == 0
        assert [(r["ticker"], r["timing"]) for r in stored(US) + stored(UK)] == [(US, "AMC"), (UK, "BMO")]

    def test_a_moved_date_in_an_older_fetch_is_ignored(self):
        seed(US, "finviz", day(3), days_ago=2)
        seed(US, "finviz", day(9), days_ago=0)
        assert stores.upcoming_earnings(US, day(0), stamp(4)) == {"finviz": (day(9), stamp())}

    def test_the_earliest_upcoming_date_of_the_newest_fetch_wins_and_past_dates_do_not_count(self):
        seed(US, "lsedata", day(-20))
        stores.save_earnings_events(US, "lsedata", stamp(), [(day(40), None, None, None, None, None, None, None, None, None),
                                                              (day(12), None, None, None, None, None, None, None, None, None)])
        assert stores.upcoming_earnings(US, day(0), stamp(4))["lsedata"][0] == day(12)

    def test_fetches_older_than_seen_since_are_ignored_per_source(self):
        seed(US, "finviz", day(5), days_ago=10)
        seed(US, "lsedata", day(7), days_ago=1)
        assert set(stores.upcoming_earnings(US, day(0), stamp(4))) == {"lsedata"}

    def test_history_and_event_read_finviz_first(self):
        seed(US, "lsedata", day(-30), eps_est=1.0, eps_act=1.1, timing="BMO", currency="GBP")
        seed(US, "finviz", day(-30), eps_est=2.0, eps_act=2.2, currency="USD")
        [last] = stores.earnings_history(US, 1)
        assert (last["source"], last["eps_act"]) == ("finviz", 2.2)
        assert stores.earnings_event(US, day(-30)) == {"timing": "BMO", "eps_est": 2.0, "currency": "USD"}
        assert stores.earnings_event(US, day(-31)) == {}


class TestResolver:
    def test_us_finviz_beats_yahoo_and_lsedata(self):
        seed(US, "finviz", day(5))
        seed(US, "lsedata", day(6))
        got = earnings.next_earnings(US, yahoo_info(9))
        assert (got.value, got.source) == (day(5), "finviz")

    def test_us_yahoo_beats_lsedata(self):
        seed(US, "lsedata", day(6))
        got = earnings.next_earnings(US, yahoo_info(9))
        assert (got.value, got.source) == (day(9), "yahoo")

    def test_us_lsedata_fills_in_when_yahoo_has_nothing_upcoming(self):
        seed(US, "lsedata", day(6))
        got = earnings.next_earnings(US, {})
        assert (got.value, got.source) == (day(6), "lsedata")

    def test_uk_yahoo_beats_lsedata_and_finviz_rows_are_never_read(self):
        seed(UK, "lsedata", day(6))
        seed(UK, "finviz", day(2))
        got = earnings.next_earnings(UK, yahoo_info(9))
        assert (got.value, got.source) == (day(9), "yahoo")

    def test_uk_lsedata_fills_in_when_yahoo_has_nothing_upcoming(self):
        seed(UK, "lsedata", day(6))
        seed(UK, "finviz", day(2))
        got = earnings.next_earnings(UK, {})
        assert (got.value, got.source) == (day(6), "lsedata")

    def test_other_markets_never_read_the_stores(self, monkeypatch):
        seed(OTHER, "finviz", day(2))
        seed(OTHER, "lsedata", day(3))
        monkeypatch.setattr(earnings.stores, "upcoming_earnings", lambda *a: pytest.fail("the stores were read"))
        got = earnings.next_earnings(OTHER, yahoo_info(9))
        assert (got.value, got.source) == (day(9), "yahoo")

    def test_a_past_stored_date_is_ignored(self):
        seed(US, "finviz", day(-1))
        got = earnings.next_earnings(US, yahoo_info(9))
        assert (got.value, got.source) == (day(9), "yahoo")

    def test_a_stored_row_older_than_the_max_age_is_ignored(self):
        from constants import DATA_SOURCE_UPCOMING_EARNINGS_MAX_AGE_DAYS as max_age
        seed(US, "finviz", day(5), days_ago=max_age + 1)
        seed(UK, "lsedata", day(5), days_ago=max_age - 1)
        assert earnings.next_earnings(US, yahoo_info(9)).source == "yahoo"
        assert earnings.next_earnings(UK, {}).source == "lsedata"

    def test_with_nothing_upcoming_yahoos_last_report_date_is_kept(self):
        got = earnings.next_earnings(US, yahoo_info(-20))
        assert (got.value, got.source) == (day(-20), "yahoo")

    @pytest.mark.parametrize("flag, expected", [(True, 1), (False, 0), (None, None)])
    def test_yahoos_estimate_flag_goes_with_yahoos_upcoming_date(self, flag, expected):
        info = {**yahoo_info(9), "isEarningsDateEstimate": flag}
        assert earnings.next_earnings_is_estimate(earnings.next_earnings(US, info), info) == expected

    def test_the_estimate_flag_is_unknown_for_a_past_report_or_another_sources_date(self):
        past = {**yahoo_info(-20), "isEarningsDateEstimate": True}
        assert earnings.next_earnings_is_estimate(earnings.next_earnings(US, past), past) is None
        seed(US, "finviz", day(5))
        info = {**yahoo_info(9), "isEarningsDateEstimate": True}
        chosen = earnings.next_earnings(US, info)
        assert chosen.source == "finviz"
        assert earnings.next_earnings_is_estimate(chosen, info) is None

    def test_with_nothing_at_all_the_value_is_none_from_yahoo(self):
        got = earnings.next_earnings(US, {})
        assert (got.value, got.source) == (None, "yahoo")


class TestLseDataCollection:
    def test_events_are_stored_with_the_reporting_currency_and_surprise(self, monkeypatch, lsedata_on):
        vendor = FakeVendor(earnings_csv(("2020-12-05", "0.5", "0.55", "100", "110", "2020-12-06 08:00:00"),
                                         ("2099-03-20", "0.6", "\\N", "\\N", "\\N", "2099-01-01 08:00:00")))
        monkeypatch.setattr(lsedata, "fetch_body", vendor)
        monkeypatch.setattr(earnings, "cached_fundamentals_extra", lambda ticker: {"financial_currency": "GBP"})
        assert earnings.collect_lsedata_earnings(UK, NOW) == 2
        past, future = stored(UK)
        assert past["source"] == "lsedata" and past["currency"] == "GBP" and past["eps_surprise"] == pytest.approx(0.1)
        assert (past["rev_est"], past["rev_act"]) == (100.0, 110.0) and future["eps_act"] is None and future["eps_surprise"] is None

    def test_an_unknown_currency_is_null_and_a_failed_call_stores_nothing(self, monkeypatch, lsedata_on):
        from .test_lsedata import http_error
        vendor = FakeVendor(earnings_csv(("2099-03-20", "0.6", "\\N", "\\N", "\\N", "2099-01-01 08:00:00")), http_error(500))
        monkeypatch.setattr(lsedata, "fetch_body", vendor)
        monkeypatch.setattr(earnings, "cached_fundamentals_extra", lambda ticker: None)
        assert earnings.collect_lsedata_earnings(UK, NOW) == 1 and stored(UK)[0]["currency"] is None
        assert earnings.collect_lsedata_earnings(US, NOW) is None and stored(US) == []


class TestResearchUkEarnings:
    def test_a_london_ticker_exports_its_calendar_once(self, monkeypatch, lsedata_on):
        vendor = FakeVendor(earnings_csv(("2099-03-20", "0.6", "\\N", "\\N", "\\N", "2099-01-01 08:00:00")))
        monkeypatch.setattr(lsedata, "fetch_body", vendor)
        earnings.research_uk_earnings(UK.lower())
        assert len(vendor.calls) == 1 and "dataset=earnings_calendar" in vendor.calls[0]["url"] and len(stored(UK.lower())) == 1

    def test_a_us_ticker_never_calls_lsedata(self, monkeypatch, lsedata_on):
        vendor = FakeVendor()
        monkeypatch.setattr(lsedata, "fetch_body", vendor)
        earnings.research_uk_earnings("AAPL")
        assert vendor.calls == []

    def test_a_london_ticker_is_skipped_while_lsedata_is_unavailable(self, monkeypatch):
        vendor = FakeVendor()
        monkeypatch.setattr(lsedata, "fetch_body", vendor)
        monkeypatch.setattr(lsedata, "load_config", lambda: {"DATA_SOURCES": {"lsedata": {"enabled": False}}})
        earnings.research_uk_earnings(UK)
        assert vendor.calls == [] and stored(UK) == []
