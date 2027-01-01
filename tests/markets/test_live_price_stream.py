"""Live Price Stream: what a tick may change in market_pulse_cache, which tickers get a slot, when a connection opens and closes, and what the Stock Detail live view is sent. The vendor is a fake socket."""
import asyncio
import json
import sqlite3
import time
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from constants import LIVE_STREAM_AUCTION_SECONDS
from data_sources import lsedata, lsedata_stream
from data_sources.types import Dataset
from db import database as _db
from markets import live_price_stream as lps
from markets import live_price_view, market_pulse, market_pulse_write as writer
from time_engine import premarket_open_utc, session_window_utc

pytestmark = pytest.mark.restore_tables("market_pulse_cache", "data_provenance", "alert_state", "data_source_symbols")

UK, US = "ZZT.L", "ZZT"
KEY = "test-key-value"


def _rows(sql, args=()):
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(sql, args).fetchall()
        conn.commit()
        return rows
    finally:
        conn.close()


def _seed(ticker, price=100.0, change=1.0, fetched_at=None, quote_time=None, source=None, extended=None):
    _rows("INSERT OR REPLACE INTO market_pulse_cache (ticker, name, price, change_pts, change_pct, is_positive, last_updated, regular_quote_time, extended_price, extended_session, extended_quote_time) "
          "VALUES (?, ?, ?, ?, 1.0, 1, ?, ?, ?, ?, ?)", (ticker, ticker, price, change, fetched_at or time.time(), quote_time, extended, "post" if extended else None, time.time() if extended else None))
    if source:
        _rows("INSERT OR REPLACE INTO data_provenance (dataset, key, field, source, fetched_at) VALUES (?, ?, 'price', ?, '2026-12-01 00:00:00')", (Dataset.QUOTE_SNAPSHOT.value, ticker, source))


def _row(ticker):
    return _rows("SELECT * FROM market_pulse_cache WHERE ticker = ?", (ticker,))[0]


def _source(ticker):
    rows = _rows("SELECT source FROM data_provenance WHERE dataset = ? AND key = ? AND field = 'price'", (Dataset.QUOTE_SNAPSHOT.value, ticker))
    return rows[0]["source"] if rows else "yahoo"


@pytest.fixture
def session(monkeypatch):
    """A session of three hours either side of now, whatever the real clock says; call it with offsets in seconds to move it."""
    def at(opened=-10800, closed=10800, last_close=-60000):
        now = time.time()
        window = tuple(datetime.fromtimestamp(now + s, timezone.utc) for s in (opened, closed))
        monkeypatch.setattr(writer, "session_window_utc", lambda exchange, moment: window)
        monkeypatch.setattr(writer, "last_settled_session_close_utc", lambda exchange: datetime.fromtimestamp(now + last_close, timezone.utc))
        monkeypatch.setattr(writer, "is_exchange_open", lambda exchange: opened <= 0 < closed)
        return now
    return at


class TestATickInTheCache:
    @pytest.mark.parametrize("ticker", [UK, US])
    def test_a_newer_tick_replaces_yahoos_price_and_keeps_its_previous_close(self, session, ticker):
        now = session()
        _seed(ticker, price=100.0, change=2.0, fetched_at=now - 30, quote_time=now - 1000)
        assert writer.store_stream_prices({ticker: (103.0, now - 1)}) == 1
        row = _row(ticker)
        assert (row["price"], row["change_pts"], row["regular_quote_time"]) == (103.0, pytest.approx(5.0), now - 1)
        assert row["change_pct"] == pytest.approx(5.0 / 98.0 * 100)
        assert _source(ticker) == lsedata.SOURCE

    @pytest.mark.parametrize("price, age", [
        (103.0, 2000),    # older than Yahoo's quote
        (103.0, 20000),   # from before the open: the last tick a subscription replays
        (130.0, 1),       # too far from the stored price
        (1.0, 1),         # pounds against pence
    ])
    def test_a_tick_that_is_old_or_implausible_changes_nothing(self, session, price, age):
        now = session()
        _seed(UK, quote_time=now - 1000)
        assert writer.store_stream_prices({UK: (price, now - age)}) == 0
        assert _row(UK)["price"] == 100.0 and _source(UK) == "yahoo"

    @pytest.mark.parametrize("price", [70.0, 30.0])
    def test_a_confirmed_large_move_is_stored_with_its_day_change(self, session, price):
        now = session()
        _seed(UK, price=100.0, change=0.0, quote_time=now - 1000)
        assert writer.store_stream_prices({UK: (price, now - 1)}, confirmed=True) == 1
        assert (_row(UK)["price"], _row(UK)["change_pct"]) == (price, pytest.approx(price - 100.0))
        assert writer.store_stream_prices({UK: (price + 1, now)}) == 1, "the ticks after it are stored as they come"

    def test_a_tick_far_from_the_close_before_is_refused_when_the_stored_price_is_from_an_earlier_day(self, session, monkeypatch):
        now = session(opened=-60, last_close=-60000)
        monkeypatch.setattr(writer, "_daily_close_before", lambda *a: 300.0)
        _seed(UK, price=100.0, change=7.0, fetched_at=now - 70000, quote_time=now - 71000)
        assert writer.store_stream_prices({UK: (102.0, now - 1)}) == 0

    def test_a_ticker_without_a_stored_price_is_left_to_yahoo(self, session):
        now = session()
        assert writer.store_stream_prices({"ZZNONE.L": (10.0, now)}) == 0

    def test_nothing_is_stored_on_a_day_without_a_session(self, session, monkeypatch):
        now = session()
        _seed(US, quote_time=now - 1000)
        monkeypatch.setattr(writer, "session_window_utc", lambda exchange, moment: None)
        assert writer.store_stream_prices({US: (101.0, now)}) == 0

    def test_a_us_tick_after_the_close_is_never_stored(self, session):
        now = session(closed=-60)
        _seed(US, fetched_at=now - 300, quote_time=now - 300)
        assert writer.store_stream_prices({US: (101.0, now - 1)}) == 0
        assert writer.store_stream_prices({US: (101.0, now - 90)}) == 0

    def test_londons_closing_auction_is_stored_and_the_official_close_stays_due(self, session):
        now = session(closed=-300)
        _seed(UK, fetched_at=now - 400, quote_time=now - 1200)
        assert writer.store_stream_prices({UK: (101.0, now - 10)}) == 1
        assert _row(UK)["last_updated"] == pytest.approx(now - 301, abs=1)

    def test_the_auction_window_ends(self, session):
        now = session(closed=-LIVE_STREAM_AUCTION_SECONDS - 5)
        _seed(UK, fetched_at=now - 5000, quote_time=now - 5000)
        assert writer.store_stream_prices({UK: (101.0, now - 10)}) == 0

    def test_a_price_fetched_after_the_close_is_final(self, session):
        now = session(closed=-300)
        _seed(UK, fetched_at=now - 100, quote_time=now - 1200)
        assert writer.store_stream_prices({UK: (101.0, now - 10)}) == 0

    def test_the_first_tick_of_a_day_is_measured_from_the_settled_close(self, session):
        now = session(opened=-60, last_close=-60000)
        _seed(UK, price=100.0, change=7.0, fetched_at=now - 50000, quote_time=now - 60000)
        assert writer.store_stream_prices({UK: (102.0, now - 1)}) == 1
        assert _row(UK)["change_pts"] == pytest.approx(2.0)

    def test_the_first_tick_waits_for_yahoo_when_the_stored_price_is_from_mid_session(self, session):
        now = session(opened=-60, last_close=-60000)
        _seed(UK, price=100.0, change=7.0, fetched_at=now - 70000, quote_time=now - 71000)
        assert writer.store_stream_prices({UK: (102.0, now - 1)}) == 0


    def test_while_yahoo_does_not_answer_it_is_stored_without_a_day_change(self, session, monkeypatch):
        now = session(opened=-60, last_close=-60000)
        monkeypatch.setattr(writer, "_failed_at", {})
        monkeypatch.setattr(writer, "_daily_close_before", lambda *a: None)
        _seed(UK, price=100.0, change=7.0, fetched_at=now - 70000, quote_time=now - 71000)
        writer.hold_back([UK])
        assert writer.store_stream_prices({UK: (102.0, now - 10)}) == 1
        assert (_row(UK)["price"], _row(UK)["change_pts"], _row(UK)["change_pct"]) == (102.0, None, None)
        writer._failed_at.clear()
        assert writer.store_stream_prices({UK: (103.0, now - 1)}) == 1, "the day's next ticks go on without waiting"
        assert _row(UK)["price"] == 103.0

    def test_the_stored_daily_close_stands_in_for_a_missed_one(self, session, monkeypatch):
        now = session(opened=-60, last_close=-60000)
        monkeypatch.setattr(writer, "_daily_close_before", lambda *a: 101.0)
        _seed(UK, price=100.0, change=7.0, fetched_at=now - 70000, quote_time=now - 71000)
        assert writer.store_stream_prices({UK: (102.0, now - 1)}) == 1
        assert _row(UK)["change_pts"] == pytest.approx(1.0)


@pytest.mark.parametrize("bars, expected", [(["2026-12-22"], 50.0), (["2026-12-21"], None), (["2026-12-23"], None), (["2026-12-22", "2026-12-23"], 50.0)])
def test_only_the_daily_bar_of_the_session_before_is_a_previous_close(monkeypatch, bars, expected):
    monkeypatch.setattr(writer, "_closes_before", {})
    monkeypatch.setattr(writer, "_daily_closes", lambda ticker, count: [(datetime.fromisoformat(bar).date(), 50.0 + i) for i, bar in enumerate(bars)])
    opened = datetime(2026, 12, 23, 8, 0, tzinfo=timezone.utc).timestamp()
    assert writer._daily_close_before("ZZBAR.L", "LSE", opened) == expected


class TestTheFirstTickOfARealDay:
    """23 December 2026, a full session in New York and Paris after another one, with the operator's home exchange in London."""

    @pytest.mark.parametrize("ticker, exchange, tick_at, fetched_at, stored", [
        ("ZZT", "NYSE", (23, 14, 31), (22, 18, 0), 0),     # after London's close, in New York's session
        ("ZZT", "NYSE", (23, 14, 31), (22, 21, 5), 1),
        ("ZZT.PA", "Euronext", (23, 8, 1), (22, 16, 40), 0),   # Paris closed at 16:30 UTC, its delayed feed has not
        ("ZZT.PA", "Euronext", (23, 8, 1), (22, 16, 50), 1),
    ])
    def test_the_stored_price_must_be_from_after_the_tickers_own_close(self, monkeypatch, ticker, exchange, tick_at, fetched_at, stored):
        at = lambda parts: datetime(2026, 12, *parts, tzinfo=timezone.utc)
        opened, closed = {"NYSE": ((23, 14, 30), (22, 21, 0)), "Euronext": ((23, 8, 0), (22, 16, 30))}[exchange]
        closes = {exchange: at(closed), "LSE": at((22, 16, 45))}
        monkeypatch.setattr(writer, "ticker_exchange_from_suffix", lambda t: exchange)
        monkeypatch.setattr(writer, "last_settled_session_close_utc", lambda e: closes[e])
        monkeypatch.setattr(writer, "session_window_utc", lambda e, m: (at(opened), at((23, 21, 0))))
        monkeypatch.setattr(writer, "is_exchange_open", lambda e: True)
        monkeypatch.setattr(writer.time, "time", lambda: at(tick_at).timestamp() + 1)
        _seed(ticker, price=100.0, fetched_at=at(fetched_at).timestamp(), quote_time=at(fetched_at).timestamp() - 900)
        assert writer.store_stream_prices({ticker: (101.0, at(tick_at).timestamp())}) == stored


class TestAnotherSourceAgainstAStreamedPrice:
    def _streamed(self, now, ticker=UK, age=5):
        _seed(ticker, price=105.0, change=5.0, fetched_at=now, quote_time=now - age, source=lsedata.SOURCE)

    def _yahoo(self, ticker, price=101.0, quote_time=None, **more):
        quote = writer._Quote(price, 1.0, 1.0, regular_previous_close=price - 1.0)._replace(quote_time=quote_time, **more)
        conn = sqlite3.connect(_db.DB_PATH, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            writer._write_pulse_row(conn.cursor(), conn, ticker, ticker, quote, time.time())
            conn.commit()
        finally:
            conn.close()

    def test_a_delayed_yahoo_quote_does_not_replace_it(self, session):
        now = session()
        self._streamed(now)
        self._yahoo(UK, quote_time=now - 900, market_state="REGULAR")
        row = _row(UK)
        assert (row["price"], row["market_state"], row["regular_quote_time"]) == (105.0, "REGULAR", now - 5)
        assert row["change_pts"] == pytest.approx(5.0), "measured from the previous close Yahoo just gave"
        assert _source(UK) == lsedata.SOURCE

    def test_a_newer_yahoo_quote_does(self, session):
        now = session()
        self._streamed(now, age=600)
        self._yahoo(UK, quote_time=now - 60)
        assert _row(UK)["price"] == 101.0 and _source(UK) == "yahoo"

    def test_a_quote_without_a_time_is_as_old_as_the_exchanges_delay(self, session):
        now = session()
        self._streamed(now, age=600)
        writer.upsert_live_price(UK, UK, 101.0, 100.0)
        assert _row(UK)["price"] == 105.0
        self._streamed(now, age=1000)
        writer.upsert_live_price(UK, UK, 101.0, 100.0)
        assert _row(UK)["price"] == 101.0

    def test_the_official_close_always_wins(self, session):
        now = session(closed=-1000)
        self._streamed(now, age=900)
        self._yahoo(UK, quote_time=now - 1000)
        assert _row(UK)["price"] == 101.0 and _source(UK) == "yahoo"

    def test_two_yahoo_quotes_are_stored_as_they_come(self, session):
        now = session()
        _seed(UK, price=105.0, quote_time=now)
        self._yahoo(UK, quote_time=now - 900)
        assert _row(UK)["price"] == 101.0


def test_a_streamed_price_carries_its_source_and_no_stand_in_badge(session):
    now = session()
    _seed(UK, quote_time=now, source=lsedata.SOURCE)
    assert market_pulse._quote_sources()[UK] == (lsedata.SOURCE, None)


class TestTheCalendar:
    @pytest.mark.parametrize("exchange, moment, closes", [
        ("LSE", "2026-12-24T09:00:00+00:00", "2026-12-24T12:30:00+00:00"),
        ("NYSE", "2026-12-24T15:00:00+00:00", "2026-12-24T18:00:00+00:00"),
        ("NYSE", "2026-12-23T23:30:00+00:00", "2026-12-23T21:00:00+00:00"),
        ("LSE", "2026-12-23T09:00:00+00:00", "2026-12-23T16:30:00+00:00"),
    ])
    def test_the_close_is_the_days_own(self, exchange, moment, closes):
        assert session_window_utc(exchange, datetime.fromisoformat(moment))[1] == datetime.fromisoformat(closes)

    def test_a_holiday_has_no_session(self):
        assert session_window_utc("LSE", datetime(2026, 12, 25, 10, tzinfo=timezone.utc)) is None

    def test_only_new_york_has_a_premarket(self):
        moment = datetime(2026, 12, 23, 15, tzinfo=timezone.utc)
        assert premarket_open_utc("NYSE", moment) == datetime(2026, 12, 23, 9, tzinfo=timezone.utc)
        assert premarket_open_utc("LSE", moment) is None

    def test_ticks_are_placed_by_their_own_time(self):
        day = lps._day("NYSE", datetime(2026, 12, 24, 15, tzinfo=timezone.utc).timestamp())
        at = lambda *hm: datetime(2026, 12, 24, *hm, tzinfo=timezone.utc).timestamp()
        assert [lps._session_of(day, at(*hm)) for hm in ((8, 59), (9, 0), (14, 30), (17, 59), (18, 0), (21, 59), (22, 0))] == [None, "pre", "regular", "regular", "post", "post", None]


class TestRouting:
    def test_the_host_follows_the_market(self, monkeypatch):
        monkeypatch.setattr(lsedata_stream, "ticker_exchange_or_none", lambda t: {"PA": "Euronext", "MI": "MIL", "OL": "OSE", "DE": "XETRA"}.get(t.rsplit(".", 1)[-1]))
        routes = {t: lsedata_stream.route_for(t) for t in ("BT-A.L", "BRK-B", "AIR.PA", "ENI.MI", "EQNR.OL", "SAP.DE", "^GSPC", "GC=F", "EURUSD=X", "0P00018XAR.L")}
        assert routes == {"BT-A.L": ("london", "BT-A.L"), "BRK-B": ("us", "BRK.B"), "AIR.PA": ("london", "AIR.EU"), "ENI.MI": ("london", "ENI.EU"),
                          "EQNR.OL": ("london", "EQNR.EU"), "SAP.DE": None, "^GSPC": None, "GC=F": None, "EURUSD=X": None, "0P00018XAR.L": None}

    def test_both_timestamp_forms_are_read(self):
        parse = lsedata_stream._parse_tick
        assert parse({"symbol": "a.eu", "price": 5, "ts": "2026-12-23T12:00:00.123456789Z"}).symbol == "A.EU"
        assert parse({"symbol": "A", "price": 5, "ts": "2026-12-23T12:00:00.250000+00:00"}).ts == pytest.approx(datetime(2026, 12, 23, 12, tzinfo=timezone.utc).timestamp() + 0.25)
        assert parse({"symbol": "A", "price": None, "ts": "2026-12-23T12:00:00Z"}) is None
        assert parse({"symbol": "A", "price": 0, "ts": "2026-12-23T12:00:00Z"}) is None
        assert parse({"symbol": "A", "price": 5, "ts": "yesterday"}) is None


class FakeSocket:
    """Speaks the vendor's protocol: `ticks` come once their symbol is subscribed, `refuse` answers the login with an error."""

    def __init__(self, listed, limit=16, refuse=None, ticks=()):
        self.sent, self.listed, self.limit, self.refuse, self.ticks = [], listed, limit, refuse, list(ticks)
        self.inbox = deque([{"type": "welcome"}])

    async def send(self, raw):
        message = json.loads(raw)
        self.sent.append(message)
        if message["action"] == "auth":
            self.inbox.append({"type": "error", "code": self.refuse} if self.refuse else
                              {"type": "authenticated", "max_subscriptions": self.limit, "symbols": [{"symbol": s, "name": n} for s, n in self.listed.items()]})
        elif message["action"] == "subscribe":
            self.inbox.extend(t for t in self.ticks if t["symbol"] == message["symbol"])

    async def recv(self):
        while not self.inbox:
            await asyncio.sleep(0.005)
        return json.dumps(self.inbox.popleft())

    def symbols(self, action):
        return [m["symbol"] for m in self.sent if m["action"] == action]


@pytest.fixture
def stream(monkeypatch):
    """A LivePriceStream that believes every market is open, LSE Data is on and a page was just looked at."""
    s = lps.LivePriceStream()
    s._thread = object()
    settings = {"allowed": True, "full_session": False, "idle": 120}
    monkeypatch.setattr(s, "_settings", lambda: settings)
    now = time.time()
    day = lps._Day(now - 9000, now - 7200, now + 7200, now + 9000)
    monkeypatch.setattr(lps, "_day", lambda exchange, moment: day)
    s.settings = settings
    s.set_day = lambda *offsets: (s._memo.clear(), monkeypatch.setattr(lps, "_day", lambda e, m: lps._Day(*(time.time() + o for o in offsets))))
    s.touch()
    return s


def _companies(s, *tickers, price=100.0):
    for ticker in tickers:
        host, symbol = lsedata_stream.route_for(ticker)
        s._companies[ticker] = lps._Company(host, symbol, "NYSE" if host == "us" else "LSE", ticker + " Company", price)
    s._ranked = [*s._ranked, *tickers]


def _socket(s, host, limit=16, names=None):
    socket = lsedata_stream.StreamSocket(host, lambda _: None, lambda _: None)
    socket.listed = names or {c.symbol: c.name for c in s._companies.values()}
    socket.max_symbols, socket.ready = limit, True
    s._hosts[host].socket = socket
    return socket


class TestSlots:
    def test_the_open_page_comes_first_and_the_last_ranked_ticker_loses_its_slot(self, stream):
        _companies(stream, "AA", "BB", "CC")
        host, socket = stream._hosts["us"], _socket(stream, "us", limit=2)
        assert stream._symbols(host, socket) == ["AA", "BB"]
        assert stream.open_view("CC", stream._companies["CC"])
        assert stream._symbols(host, socket) == ["CC", "AA"]
        stream.close_view("CC")
        assert stream._symbols(host, socket) == ["CC", "AA"], "a reconnecting page finds its slot"
        stream._view_until["CC"] = time.monotonic() - 1
        assert stream._symbols(host, socket) == ["AA", "BB"]

    def test_holdings_are_ranked_by_value_before_the_watchlist(self, stream, monkeypatch):
        monkeypatch.setattr(lps, "get_combined_holdings", lambda: {"AA": {"global_shares": 1}, "BB.L": {"global_shares": 1000}, "CC": {"global_shares": 5}})
        monkeypatch.setattr(lps, "get_watchlist_only_tickers", lambda: ["DD", "^VIX", "FF"])
        monkeypatch.setattr(lps, "current_price_map", lambda tickers: {t: (100.0, "GBp" if t.endswith(".L") else "USD") for t in tickers if t != "FF"})
        monkeypatch.setattr(lps, "get_rate_to_base", lambda currency, cache_only: 0.01 if currency == "GBp" else 0.8)
        monkeypatch.setattr(lps, "get_company_names", lambda tickers: {})
        monkeypatch.setattr(lps, "get_mutual_fund_tickers", lambda tickers: set())
        stream.load_ranking()
        assert stream._ranked == ["BB.L", "CC", "AA", "DD"], "FF has no stored price to check a tick against"

    def test_an_unlisted_or_differently_named_symbol_gets_no_slot(self, stream):
        _companies(stream, "AA", "BB")
        assert stream._symbols(stream._hosts["us"], _socket(stream, "us", names={"BB": "Unrelated Mining"})) == []

    def test_an_eu_symbol_needs_both_names(self, stream):
        socket = _socket(stream, "london", names={"SAN.EU": "Sanofi", "AIR.EU": ""})
        company = lps._Company("london", "SAN.EU", "Euronext", "Sanofi SA", 80.0)
        assert stream._listed(socket, company)
        assert not stream._listed(socket, company._replace(name="Banco Santander"))
        assert not stream._listed(socket, company._replace(name=""))
        assert not stream._listed(socket, company._replace(symbol="AIR.EU"))

    def test_nothing_is_due_once_prices_are_no_longer_looked_at(self, stream):
        _companies(stream, "AA")
        host = stream._hosts["us"]
        assert stream._due(host, time.time())
        stream._last_use = time.monotonic() - 121
        assert not stream._due(host, time.time())
        stream.settings["full_session"] = True
        assert stream._due(host, time.time())
        stream.settings["allowed"] = False
        assert not stream._due(host, time.time())

    def test_extended_hours_open_the_stream_for_a_live_page_only(self, stream):
        _companies(stream, "AA", "BB")
        stream.set_day(-20000, -15000, -3000, 9000)
        assert not stream._due(stream._hosts["us"], time.time())
        stream.open_view("BB", stream._companies["BB"])
        assert [t for t, _ in stream._in_order(stream._hosts["us"], time.time())] == ["BB"]

    def test_only_so_many_live_views(self, stream):
        assert all(stream.open_view(f"T{i}", None) for i in range(lps.MAX_VIEWS))
        assert not stream.open_view("ONE", None)

    def test_an_expired_linger_is_dropped_while_the_stream_is_off(self, stream):
        stream.settings["allowed"] = False
        stream.open_view("AA", None)
        stream.close_view("AA")
        stream._view_until["AA"] = time.monotonic() - 1
        stream.open_view("BB", None)
        assert stream._view_until == {}


class TestTicks:
    def _tick(self, s, price, age, symbol="AA"):
        s._on_tick(s._hosts["us"], lsedata_stream.Tick(symbol, price, time.time() - age))

    @pytest.fixture
    def subscribed(self, stream):
        _companies(stream, "AA")
        stream._symbols(stream._hosts["us"], _socket(stream, "us"))
        return stream

    def test_a_regular_tick_is_drawn_and_waits_to_be_stored(self, subscribed):
        self._tick(subscribed, 101.0, 5)
        ticks, sequence = subscribed.ticks_after("AA", 0)
        assert [(t[1], t[2]) for t in ticks] == [(101.0, "regular")]
        assert subscribed._pending["AA"][0] == 101.0
        assert subscribed.ticks_after("AA", sequence)[0] == []

    @pytest.mark.parametrize("offsets, name", [((-9000, 3600, 7200, 9000), "pre"), ((-20000, -15000, -3000, 9000), "post")])
    def test_an_extended_hours_tick_is_drawn_and_never_stored(self, subscribed, offsets, name):
        subscribed.set_day(*offsets)
        self._tick(subscribed, 130.0, 5)
        assert subscribed.ticks_after("AA", 0)[0][0][2] == name
        assert subscribed._pending == {}

    def test_old_out_of_order_foreign_and_far_off_ticks_are_dropped(self, subscribed):
        self._tick(subscribed, 101.0, 20000)
        self._tick(subscribed, 120.0, 5)
        self._tick(subscribed, 101.0, 5, symbol="OTHER")
        self._tick(subscribed, 101.0, 5)
        self._tick(subscribed, 99.0, 50)
        assert [t[1] for t in subscribed.ticks_after("AA", 0)[0]] == [101.0]

    def test_one_tick_per_second_is_kept(self, subscribed):
        base = int(time.time()) - 5
        for i in range(5):
            subscribed._on_tick(subscribed._hosts["us"], lsedata_stream.Tick("AA", 100.0 + i, base + i / 10))
        assert [t[1] for t in subscribed.ticks_after("AA", 0)[0]] == [104.0]


class TestLargeMoves:
    T = "ZZJ.L"

    @pytest.fixture
    def send(self, stream):
        _companies(stream, self.T)
        host = stream._hosts["london"]
        stream._symbols(host, _socket(stream, "london"))

        def go(*ticks):
            """(price, ask, seconds ago) each; returns what an alert scan would get."""
            for price, ask, age in ticks:
                stream._on_tick(host, lsedata_stream.Tick(self.T, price, time.time() - age, ask))
            return {t: price for t, (price, _) in stream.confirmed_moves([self.T]).items()}
        stream._matched.add(self.T)
        return go

    FALL = ((62.0, 62.5, 100), (60.0, 60.5, 60), (58.0, 58.5, 5))

    def test_a_fall_several_ticks_agree_on_is_confirmed_at_the_newest_price(self, send, stream):
        assert send(*self.FALL) == {self.T: 58.0}
        assert stream._pending == {} and stream.ticks_after(self.T, 0)[0] == [], "only the alert scan stores it"

    def test_a_rise_is_confirmed_too(self, send):
        assert send((140.0, 160.0, 100), (141.0, 161.0, 60), (142.0, 162.0, 5)) == {self.T: 142.0}

    @pytest.mark.parametrize("ticks", [
        ((60.0, 60.5, 5),),
        ((60.0, 60.5, 100), (60.0, 60.5, 100), (60.0, 60.5, 100)),
        ((60.0, 60.5, 20), (60.0, 60.5, 10), (60.0, 60.5, 5)),
        ((60.0, 60.5, 100), (100.0, 100.5, 60), (60.0, 60.5, 30), (60.0, 60.5, 5)),
        ((60.0, 60.5, 100), (40.0, 40.5, 60), (60.0, 60.5, 5)),
        ((60.0, 99.0, 100), (60.0, 99.0, 60), (60.0, 99.0, 5)),
        ((60.0, None, 100), (60.0, None, 60), (60.0, None, 5)),
        ((1.0, 1.01, 100), (1.0, 1.01, 60), (1.0, 1.01, 5)),
        ((10000.0, 10001.0, 100), (10000.0, 10001.0, 60), (10000.0, 10001.0, 5)),
        ((60.0, 60.5, 4000), (60.0, 60.5, 3900), (60.0, 60.5, 3800)),
        ((60.0, 60.5, 4000), (60.0, 60.5, 3900), (60.0, 60.5, 5)),
    ], ids=["one bad print", "one tick sent again", "too quick", "back in between", "no agreement", "only the buyers left", "no ask", "pounds for pence", "pence for pounds", "old", "a long gap"])
    def test_what_does_not_confirm_a_move(self, send, ticks):
        assert send(*ticks) == {}

    def test_a_lost_connection_does_not_start_the_count_again(self, send, stream):
        send(*self.FALL[:2])
        host = stream._hosts["london"]
        host.tickers = {}
        stream._symbols(host, _socket(stream, "london"))
        assert send(self.FALL[1], self.FALL[2]) == {self.T: 58.0}

    def test_a_wrong_symbol_agrees_with_itself_and_is_not_used(self, send, stream):
        stream._matched.clear()
        assert send(*self.FALL) == {}
        _rows("INSERT OR REPLACE INTO data_source_symbols (ticker, source, source_symbol, status, checked_at) VALUES (?, 'lsedata', 'ZZJ', 'verified', '2026-12-01 00:00:00')", (self.T,))
        assert send() == {self.T: 58.0}

    def test_a_tick_near_the_stored_price_proves_the_symbol(self, send, stream):
        stream._matched.clear()
        assert send((99.0, 99.5, 200), *self.FALL) == {self.T: 58.0}

    def test_the_ask_is_read_from_the_message(self):
        message = {"symbol": "ZZJ.L", "price": 60.0, "ts": "2026-12-21T10:00:00+00:00"}
        assert lsedata_stream._parse_tick({**message, "ask": "60.5"}).ask == 60.5
        assert lsedata_stream._parse_tick({**message, "ask": None}).ask is None


class TestConnections:
    def _run(self, s, fake, monkeypatch, host="us", steps=1):
        opened = []

        @asynccontextmanager
        async def connect():
            yield fake

        monkeypatch.setattr(lsedata_stream, "_open", lambda name: opened.append(name) or connect())
        monkeypatch.setenv("LSE_DATA_API_KEY", KEY)
        real = s._symbols
        calls = iter(range(steps))
        monkeypatch.setattr(s, "_symbols", lambda h, sock: real(h, sock) if next(calls, None) is not None else None)
        monkeypatch.setattr(lsedata_stream.StreamSocket, "_read", self._short_read)
        asyncio.run(s._host_step(s._hosts[host]))
        return opened

    @staticmethod
    async def _short_read(self, ws, seconds):
        while ws.inbox:
            self._handle(json.loads(await ws.recv()))

    def test_it_logs_in_subscribes_and_takes_ticks(self, stream, monkeypatch):
        _companies(stream, "AA", "BRK-B")
        stamp = datetime.now(timezone.utc).isoformat()
        fake = FakeSocket({"AA": "AA Company", "BRK.B": "BRK-B Company"}, ticks=[{"type": "tick", "symbol": "BRK.B", "price": 101.5, "ts": stamp}])
        assert self._run(stream, fake, monkeypatch) == ["us"]
        assert fake.symbols("subscribe") == ["AA", "BRK.B"]
        assert stream._pending["BRK-B"][0] == 101.5
        assert stream._hosts["us"].tickers == {}, "a closed connection holds no subscriptions"

    def test_a_ticker_that_lost_its_slot_is_unsubscribed_before_the_new_one_is_added(self, monkeypatch):
        fake = FakeSocket({})
        socket = lsedata_stream.StreamSocket("us", lambda _: None, lambda _: None)
        socket.subscribed = ["AA", "BB"]
        asyncio.run(socket._subscribe_to(fake, ["CC", "AA"]))
        assert [(m["action"], m["symbol"]) for m in fake.sent] == [("unsubscribe", "BB"), ("subscribe", "CC")]

    def test_a_rejected_symbol_is_dropped_and_asked_for_again_after_a_pause(self, monkeypatch, caplog):
        clock = [1000.0]
        monkeypatch.setattr(lsedata_stream.time, "monotonic", lambda: clock[0])
        fake = FakeSocket({})
        socket = lsedata_stream.StreamSocket("us", lambda _: None, lambda _: None)
        with caplog.at_level("INFO", logger=lsedata_stream.logger.name):
            asyncio.run(socket._subscribe_to(fake, ["AA", "BB", "CC"]))
            socket._handle({"type": "subscribed", "symbol": "AA", "count": 1, "max": 16})
            socket._handle({"type": "error", "code": "LIMIT_REACHED", "message": "Max 16 symbols on this key."})
            socket._handle({"type": "subscribed", "symbol": "CC", "count": 2, "max": 16})
        assert socket.subscribed == ["AA", "CC"] and "LIMIT_REACHED for BB" in caplog.text
        assert socket.rejected("BB") and not socket.rejected("AA")

        clock[0] += lsedata_stream.REJECTED_RETRY_SECONDS - 1
        asyncio.run(socket._subscribe_to(fake, ["AA", "BB", "CC"]))
        assert fake.symbols("subscribe") == ["AA", "BB", "CC"]
        clock[0] += 1
        asyncio.run(socket._subscribe_to(fake, ["AA", "BB", "CC"]))
        assert fake.symbols("subscribe") == ["AA", "BB", "CC", "BB"]
        assert not socket.rejected("BB") and fake.symbols("unsubscribe") == []

    def test_an_error_with_every_request_answered_drops_nothing(self):
        socket = lsedata_stream.StreamSocket("us", lambda _: None, lambda _: None)
        asyncio.run(socket._subscribe_to(FakeSocket({}), ["AA"]))
        socket._handle({"type": "subscribed", "symbol": "AA", "count": 1, "max": 16})
        socket._handle({"type": "error", "code": "SOMETHING"})
        assert socket.subscribed == ["AA"] and not socket.rejected("AA")

    def test_a_confirmation_takes_back_a_wrongly_blamed_symbol(self):
        fake = FakeSocket({})
        socket = lsedata_stream.StreamSocket("us", lambda _: None, lambda _: None)
        asyncio.run(socket._subscribe_to(fake, ["AA"]))
        socket._handle({"type": "error", "code": "SOMETHING"})
        socket._handle({"type": "subscribed", "symbol": "AA", "count": 1, "max": 16})
        assert socket.subscribed == ["AA"] and not socket.rejected("AA")
        asyncio.run(socket._subscribe_to(fake, []))
        assert fake.symbols("unsubscribe") == ["AA"]

    def test_a_late_confirmation_of_an_unsubscribed_symbol_does_not_restore_it(self):
        fake = FakeSocket({})
        socket = lsedata_stream.StreamSocket("us", lambda _: None, lambda _: None)
        asyncio.run(socket._subscribe_to(fake, ["AA"]))
        asyncio.run(socket._subscribe_to(fake, []))
        socket._handle({"type": "subscribed", "symbol": "AA", "count": 1, "max": 16})
        assert socket.subscribed == []

    def test_a_rejected_ticker_is_not_shown_as_live(self, stream):
        _companies(stream, "AA")
        host = stream._hosts["us"]
        host.socket = lsedata_stream.StreamSocket("us", lambda _: None, lambda _: None)
        host.socket.ready, host.socket.listed, host.tickers = True, {"AA": "AA Company"}, {"AA": "AA"}
        assert stream.view_state("AA") == "live"
        asyncio.run(host.socket._subscribe_to(FakeSocket({}), ["AA"]))
        host.socket._handle({"type": "error", "code": "LIMIT_REACHED"})
        assert stream.view_state("AA") == "connecting"

    def test_nothing_connects_when_nothing_is_due(self, stream, monkeypatch):
        monkeypatch.setattr(lps.asyncio, "sleep", self._no_sleep)
        assert self._run(stream, FakeSocket({}), monkeypatch) == []

    @staticmethod
    async def _no_sleep(seconds):
        return None

    def test_a_second_connection_refused_pauses_that_host_only(self, stream, monkeypatch, caplog):
        _companies(stream, "AA", "BB.L")
        refused = []
        monkeypatch.setattr(lsedata, "refuse_key", refused.append)
        self._run(stream, FakeSocket({}, refuse="TOO_MANY_CONNECTIONS"), monkeypatch)
        assert stream._hosts["us"].blocked_until > time.time() + 500 and stream._hosts["london"].blocked_until == 0
        assert refused == [] and stream.view_state("AA") == "refused"
        assert KEY not in caplog.text

    def test_a_refused_key_stops_every_use_of_it(self, stream, monkeypatch, caplog):
        _companies(stream, "AA")
        refused = []
        monkeypatch.setattr(lsedata, "refuse_key", refused.append)
        self._run(stream, FakeSocket({}, refuse="INVALID_KEY"), monkeypatch)
        assert refused == ["INVALID_KEY"] and KEY not in caplog.text

    @pytest.mark.parametrize("fails_in, stage", [("_open", "connecting"), ("_log_in", "logging in")])
    def test_the_log_names_what_a_failed_connection_was_doing(self, stream, monkeypatch, caplog, fails_in, stage):
        async def fail(*args):
            raise TimeoutError
        _companies(stream, "AA")
        with caplog.at_level("INFO"):
            if fails_in == "_open":
                monkeypatch.setattr(lsedata_stream, "_open", MagicMock(side_effect=TimeoutError))
                asyncio.run(stream._host_step(stream._hosts["us"]))
            else:
                monkeypatch.setattr(lsedata_stream.StreamSocket, fails_in, fail)
                self._run(stream, FakeSocket({}), monkeypatch)
        assert f"lost its connection while {stage} (TimeoutError)" in caplog.text

    def test_a_lost_connection_is_retried_later_and_later(self, stream, monkeypatch):
        _companies(stream, "AA")
        waits = []
        for _ in range(3):
            stream._hosts["us"].blocked_until = 0
            asyncio.run(stream._host_step(stream._hosts["us"]))   # conftest's guard refuses the socket with an OSError
            waits.append(round(stream._hosts["us"].blocked_until - time.time()))
        assert waits == [5, 10, 20]
        assert stream.view_state("AA") == "connecting", "a dropped connection is retried, not reported as a refusal"

    def test_ticks_do_not_outlive_their_connection(self, stream, monkeypatch):
        _companies(stream, "AA")
        stamp = datetime.now(timezone.utc).isoformat()
        drawn = []
        real = stream._on_tick
        monkeypatch.setattr(stream, "_on_tick", lambda host, tick: (real(host, tick), drawn.extend(stream.ticks_after("AA", 0)[0])))
        self._run(stream, FakeSocket({"AA": "AA Company"}, ticks=[{"type": "tick", "symbol": "AA", "price": 101.0, "ts": stamp}]), monkeypatch)
        assert drawn and stream.ticks_after("AA", 0)[0] == []

    def test_a_connection_without_ticks_ends_the_wait_for_first_prices(self, stream):
        _companies(stream, "AA")
        stream._ranking_read = True
        host = stream._hosts["us"]
        stream._symbols(host, _socket(stream, "us"))
        assert stream._warming()
        host.write_at = time.monotonic()
        asyncio.run(stream._write_step())
        assert host.warm and not stream._warming()

    def test_an_mcp_answer_waits_only_while_a_connection_is_opening(self, stream, monkeypatch):
        monkeypatch.setattr(lps, "LIVE_STREAM_FIRST_PRICES_WAIT_SECONDS", 0.2)
        _companies(stream, "AA")
        started = time.monotonic()
        stream.await_first_prices()
        assert time.monotonic() - started >= 0.2
        stream._ranking_read = True
        started = time.monotonic()
        stream.await_first_prices()
        assert time.monotonic() - started >= 0.2, "the ranking is read, the connection is still opening"
        stream._mark_warm(stream._hosts["us"])
        started = time.monotonic()
        stream.await_first_prices()
        assert time.monotonic() - started < 0.1

    def test_the_newest_ticks_are_stored_and_the_connection_counts_as_warm(self, stream, monkeypatch):
        stored = []
        monkeypatch.setattr(lps, "store_stream_prices", stored.append)
        stream._pending = {"AA": (101.0, 1000.0)}
        stream._hosts["us"].write_at = time.monotonic() - 1
        asyncio.run(stream._write_step())
        assert stored == [{"AA": (101.0, 1000.0)}] and stream._pending == {}
        assert stream._hosts["us"].warm and stream._hosts["us"].write_at is None

    def test_a_refused_key_closes_the_stream_until_one_is_saved(self, monkeypatch):
        monkeypatch.setattr(lsedata, "configured", lambda: True)
        monkeypatch.setattr(lsedata, "_auth_refused", False)
        assert lsedata.stream_allowed()
        monkeypatch.setattr(lsedata, "_auth_refused", True)
        assert not lsedata.stream_allowed()

    def test_it_starts_and_stops(self, monkeypatch):
        s = lps.LivePriceStream()
        monkeypatch.setattr(s, "_settings", lambda: {"allowed": False, "full_session": False, "idle": 120})
        s.start()
        time.sleep(0.2)
        thread = s._thread
        s.stop()
        assert not thread.is_alive()


class TestTheLiveView:
    def _events(self, s, monkeypatch, states, bars=((1, 1.0, 2.0, 0.5, 1.5),)):
        monkeypatch.setattr(live_price_view, "STREAM", s)
        monkeypatch.setattr(s, "company_of", lambda ticker: None)
        monkeypatch.setattr(live_price_view, "todays_bars", lambda ticker: [list(b) for b in bars])
        states = iter(states)
        monkeypatch.setattr(s, "view_state", lambda ticker: next(states))
        real_sleep = asyncio.sleep
        monkeypatch.setattr(live_price_view.asyncio, "sleep", lambda seconds: real_sleep(0))

        async def collect():
            return [e async for e in live_price_view.live_events("AA")]
        return asyncio.run(collect())

    def test_it_sends_the_bars_then_ticks_then_the_reason_it_ended(self, stream, monkeypatch):
        stream._sequence = 1
        stream._buffers["AA"] = deque([(1, 1000.0, 100.0, "regular")])
        events = self._events(stream, monkeypatch, ["live", "closed"])
        assert events[0].startswith("event: start\n")
        start = json.loads(events[0].split("data: ", 1)[1])
        assert start["bars"] == [[1, 1.0, 2.0, 0.5, 1.5]] and start["ticks"] == [[1000.0, 100.0, "regular"]]
        assert events[-1].startswith("event: unavailable\n") and "market is closed" in events[-1]
        assert "AA" in stream._view_until and stream._views == {}

    def test_unreadable_bars_leave_the_view_with_none(self, monkeypatch):
        def broken(ticker):
            raise ValueError("no file")
        monkeypatch.setattr(live_price_view, "todays_bars", broken)
        assert live_price_view._bars_or_none("AA") == []

    def test_only_todays_bars_are_sent(self, monkeypatch):
        now = pd.Timestamp.now("UTC").floor("5min")
        window = (now.to_pydatetime() - pd.Timedelta(hours=1), now.to_pydatetime() + pd.Timedelta(hours=1))
        monkeypatch.setattr(live_price_view, "session_window_utc", lambda exchange, moment: window)
        monkeypatch.setattr(live_price_view, "premarket_open_utc", lambda exchange, moment: None)
        index = pd.DatetimeIndex([now - pd.Timedelta(days=1), now - pd.Timedelta(minutes=5), now]).tz_localize(None)
        frame = pd.DataFrame({"Open": [1.0, 2.0, 3.0], "High": [1.0, 2.0, 3.0], "Low": [1.0, 2.0, 3.0], "Close": [1.0, 2.0, None], "Volume": 0}, index=index)
        monkeypatch.setattr(live_price_view, "load_or_fetch_intraday_history", lambda ticker: frame)
        assert live_price_view.todays_bars(UK) == [[int((now - pd.Timedelta(minutes=5)).timestamp()), 2.0, 2.0, 2.0, 2.0]]


class TestTheRoute:
    def test_a_ticker_no_host_carries_is_answered_at_once(self, client):
        response = client.get("/api/live-prices/%5EGSPC/stream")
        assert response.headers["content-type"].startswith("text/event-stream")
        assert response.headers["x-accel-buffering"] == "no"
        assert response.text.startswith("event: unavailable\n") and "does not stream this ticker" in response.text

    def test_with_the_stream_off_the_page_gets_the_reason(self, client, monkeypatch):
        stream = lps.LivePriceStream()   # the app's own one stays stopped once any test has run the app's shutdown
        monkeypatch.setattr(live_price_view, "STREAM", stream)
        monkeypatch.setattr(live_price_view, "todays_bars", lambda ticker: [])
        body = client.get(f"/api/live-prices/{UK}/stream").text
        assert body.startswith("event: start\n") and "event: unavailable\n" in body
        assert stream._views == {}

    def test_it_needs_a_login(self):
        from fastapi.testclient import TestClient
        from main import app
        response = TestClient(app, base_url="http://localhost").get(f"/api/live-prices/{UK}/stream", follow_redirects=False)
        assert response.status_code in (302, 303, 307, 401)

    def test_a_page_asking_for_its_prices_keeps_the_stream_in_use(self, client, monkeypatch):
        touched = []
        monkeypatch.setattr(lps.STREAM, "touch", lambda: touched.append(1))
        with patch("api.routes_system.fetch_and_save_pulse"):
            client.post("/api/market-pulse", json={"tickers": []})
            assert touched == []
            client.post("/api/market-pulse", json={"tickers": [UK]})
        assert touched == [1]

    def test_the_selector_shows_only_where_the_ticker_can_be_streamed(self, client, monkeypatch):
        monkeypatch.setattr(lsedata, "configured", lambda: True)
        _rows("INSERT OR REPLACE INTO stock_signals (ticker, company_name, currency, quote_type, current_price) VALUES (?, 'Test', 'GBp', 'EQUITY', 100.0)", (UK,))
        try:
            page = client.get(f"/stock/{UK}").text
            assert [page.count(f'data-view="{view}"') for view in ("chart", "closes", "ticks", "candles")] == [1, 1, 1, 1]
            assert "live_price_chart.js" in page
            monkeypatch.setattr(lsedata, "configured", lambda: False)
            page = client.get(f"/stock/{UK}").text
            assert 'id="intraday-view"' not in page and "live_price_chart.js" not in page
        finally:
            _rows("DELETE FROM stock_signals WHERE ticker = ?", (UK,))
