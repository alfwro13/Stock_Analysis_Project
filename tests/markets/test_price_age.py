"""The age of a stored price: the resolver's veto, the writers' price times and the "old prices" verdict."""
import json
from datetime import date, datetime, timedelta, timezone

import pytest

from db.database import get_connection
from db.helpers import resolve_live_price
from markets import price_age
from risk.xray_engine import BENCHMARK_SYMBOL

pytestmark = pytest.mark.restore_tables("stock_signals", "xray_returns_cache")

HOUR = 3600
FRIDAY_CLOSE = datetime(2026, 12, 4, 21, 0, tzinfo=timezone.utc)
MONDAY_NOON = datetime(2026, 12, 7, 17, 0, tzinfo=timezone.utc)
MONDAY_SCAN = datetime(2026, 12, 7, 23, 30, tzinfo=timezone.utc)


def _text(moment):
    return moment.strftime("%Y-%m-%d %H:%M:%S")


def _resolve(quote_made=MONDAY_NOON, price_time=FRIDAY_CLOSE, scanned=MONDAY_SCAN, **kwargs):
    return resolve_live_price(
        101.0, MONDAY_NOON.timestamp(), 99.0, _text(scanned), 6 * HOUR,
        live_quote_epoch=quote_made.timestamp() if quote_made else None, fallback_price_time_utc=_text(price_time) if price_time else None, **kwargs,
    )


def test_old_bar_written_today_never_beats_a_newer_quote():
    assert _resolve() == (101.0, False)
    assert _resolve(live_floor_epoch=MONDAY_NOON.timestamp() + HOUR) == (101.0, False)


def test_unknown_times_keep_the_write_time_rule():
    assert _resolve(quote_made=None) == (99.0, True)
    assert _resolve(price_time=None) == (99.0, True)


def test_a_newer_bar_still_beats_the_quote():
    assert _resolve(price_time=MONDAY_NOON + timedelta(hours=4)) == (99.0, True)


def test_closing_auction_print_does_not_count_as_newer():
    """A trade reported up to about an hour after the close is the same session's price, so the verified close still wins."""
    assert _resolve(quote_made=FRIDAY_CLOSE + timedelta(minutes=70)) == (99.0, True)


@pytest.mark.parametrize("ticker, currency, day, expected", [
    ("ZZAGE", "USD", date(2026, 12, 4), "2026-12-04 21:00:00"),
    ("ZZAGE", "USD", date(2026, 11, 27), "2026-11-27 18:00:00"),
    ("ZZAGE.L", "GBp", date(2026, 12, 4), "2026-12-04 16:30:00"),
])
def test_bar_price_time_is_the_session_close(ticker, currency, day, expected):
    assert price_age.bar_price_time(ticker, currency, day) == expected


def test_bar_price_time_uses_the_window_yahoo_reports(monkeypatch):
    monkeypatch.setattr(price_age, "reported_session", lambda ticker: ("America/New_York", "17:00"))
    assert price_age.bar_price_time("ZZ=F", "USD", date(2026, 12, 4)) == "2026-12-04 22:00:00"


def test_bar_price_time_is_never_in_the_future():
    assert price_age.bar_price_time("ZZAGE", "USD", (datetime.now(timezone.utc) + timedelta(days=5)).date()) <= _text(datetime.now(timezone.utc))


def test_quote_price_time_without_a_time_is_unknown():
    assert price_age.quote_price_time(None) is None
    assert price_age.quote_price_time("soon") is None
    assert price_age.quote_price_time(FRIDAY_CLOSE.timestamp()) == _text(FRIDAY_CLOSE)


def test_day_change_lasts_over_the_weekend_and_no_longer():
    close = FRIDAY_CLOSE.timestamp()
    assert not price_age.change_is_old(close - HOUR, "NYSE", close)
    assert price_age.change_is_old(close - 24 * HOUR, "NYSE", close)
    monday_close = datetime(2026, 12, 7, 21, 0, tzinfo=timezone.utc).timestamp()
    assert price_age.change_is_old(close, "NYSE", monday_close)


def _store(rows):
    conn = get_connection()
    conn.executemany("INSERT OR REPLACE INTO stock_signals (ticker, currency, quote_type, current_price, price_time) VALUES (?, 'USD', 'EQUITY', 10, ?)", rows)
    conn.commit()
    conn.close()


@pytest.fixture
def due(monkeypatch):
    monkeypatch.setattr(price_age, "due_close_epoch", lambda exchange, cutoff=None: FRIDAY_CLOSE.timestamp())


def test_one_thin_holding_does_not_mark_the_portfolio(due):
    _store([("ZZA", _text(FRIDAY_CLOSE)), ("ZZB", _text(FRIDAY_CLOSE)), ("ZZC", "2026-11-02 21:00:00")])
    age = price_age.stored_price_age(["ZZA", "ZZB", "ZZC"])
    assert (age.judged, age.behind, age.text) == (3, ["ZZC"], None)


def test_half_the_prices_old_is_said_with_the_oldest_date(due):
    _store([("ZZA", _text(FRIDAY_CLOSE)), ("ZZB", "2026-12-03 21:00:00")])
    text = price_age.stored_price_age(["ZZA", "ZZB"]).text
    assert "1 of 2" in text and "2026-12-03" in text


def test_unknown_price_time_is_not_judged(due):
    _store([("ZZA", None)])
    assert price_age.stored_price_age(["ZZA", "ZZMISSING"]).text is None
    assert price_age.stored_price_age([]).text is None


@pytest.mark.parametrize("now, expected", [
    (datetime(2026, 12, 5, 2, 0, tzinfo=timezone.utc), date(2026, 12, 3)),   # the nightly scan has not had its chance yet
    (datetime(2026, 12, 5, 16, 0, tzinfo=timezone.utc), date(2026, 12, 4)),
    (datetime(2026, 12, 7, 17, 0, tzinfo=timezone.utc), date(2026, 12, 4)),  # Monday during the session
    (datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc), date(2026, 11, 25)),  # after Thanksgiving
])
def test_due_close(now, expected, monkeypatch):
    _pin(monkeypatch, now)
    assert datetime.fromtimestamp(price_age.due_close_epoch("NYSE"), timezone.utc).date() == expected


def _pin(monkeypatch, now):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz else now.replace(tzinfo=None)

    monkeypatch.setattr(price_age, "datetime", Clock)


def test_scan_date_behind(due):
    assert price_age.scan_date_behind("2026-12-04") is None
    assert price_age.scan_date_behind(None) is None
    assert "2026-12-02" in price_age.scan_date_behind("2026-12-02")


@pytest.mark.parametrize("now, thursday_is_old", [
    (datetime(2026, 12, 5, 16, 0, tzinfo=timezone.utc), False),  # Saturday: Friday's rows come with Monday's run
    (datetime(2026, 12, 6, 23, 0, tzinfo=timezone.utc), False),
    (datetime(2026, 12, 7, 11, 0, tzinfo=timezone.utc), False),
    (datetime(2026, 12, 7, 20, 0, tzinfo=timezone.utc), True),
])
def test_a_weekend_does_not_make_the_scan_old(now, thursday_is_old, monkeypatch):
    _pin(monkeypatch, now)
    assert (price_age.scan_date_behind("2026-12-03") is not None) is thursday_is_old
    assert price_age.scan_date_behind("2026-12-02") is not None


def test_held_note_never_breaks_its_caller(monkeypatch):
    def broken():
        raise RuntimeError("database is locked")

    monkeypatch.setattr(price_age, "get_portfolio_tickers", broken)
    assert price_age.held_price_note() is None


def _store_returns(written, dates):
    conn = get_connection()
    conn.execute("DELETE FROM xray_returns_cache")
    conn.executemany("INSERT INTO xray_returns_cache (ticker, benchmark, last_updated, dates_json, returns_json) VALUES (?, ?, ?, ?, '[0.01, 0.01]')",
                     [(ticker, BENCHMARK_SYMBOL, written, json.dumps(["2026-11-02", last])) for ticker, last in dates.items()])
    conn.commit()
    conn.close()


@pytest.mark.parametrize("written, last, old", [
    ("2026-12-04", "2026-12-03", False),  # Friday's run before the close: seen on Friday, over the weekend and on Monday
    ("2026-12-04", "2026-12-04", False),
    ("2026-12-07", "2026-12-04", False),
    ("2026-11-27", "2026-11-25", False),  # the day after Thanksgiving
    ("2026-12-04", "2026-12-01", True),   # Friday's run on the old bars of an outage
])
def test_returns_must_reach_the_session_before_their_run(written, last, old):
    _store_returns(written, {"ZZA": last, "ZZB": last})
    assert (price_age.stored_return_age(["ZZA", "ZZB"]).text is not None) is old


def test_risk_figures_stay_old_after_the_prices_have_recovered(monkeypatch):
    _pin(monkeypatch, datetime(2026, 12, 5, 16, 0, tzinfo=timezone.utc))
    _store([("ZZA", _text(FRIDAY_CLOSE)), ("ZZB", _text(FRIDAY_CLOSE))])
    _store_returns("2026-12-04", {"ZZA": "2026-12-01", "ZZB": "2026-12-01"})
    assert price_age.stored_price_age(["ZZA", "ZZB"]).text is None
    note = price_age.risk_price_note(["ZZA", "ZZB"])
    assert "2 of 2" in note and "2026-12-01" in note
