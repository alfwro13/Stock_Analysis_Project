"""Data Source Collector: verified finviz pages become point-in-time rows, unverified ones leave nothing, and the job, its schedule, its settings and its Run Now route."""
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit

import pandas as pd
import pytest
import requests
from starlette.background import BackgroundTasks

import config
import daily_history_writer
import data_engine
from constants import DATA_SOURCE_BAR_OVERLAP_DAYS, DATA_SOURCE_BAR_SETTLE_MINUTES, DATA_SOURCE_NOT_LISTED_RECHECK_DAYS, DATA_SOURCE_REDIRECT_RETRY_DAYS
from data_sources import bar_fills, collector, dividends, earnings, finviz, lsedata, statements
from data_sources import gate as gate_module
from data_sources.gate import ProviderGate
from data_sources.splice import FilledBar
from db import data_source_stores as stores
from db import data_sources as store
from db.database import get_connection
from scheduling import scheduler_engine, scheduler_jobs
from scheduling.scheduler_manifest import JOB_GRAPH, data_source_collector_scheduled, display_name_for_config_key

from .test_finviz import CAPTURED_AT, SCREENER, FakeFinviz, captured_clock, http_error, page
from .test_lsedata import KEY, FakeVendor, earnings_csv
from .test_lsedata import http_error as http_error_lse
from .test_splice import DAYS, GAP, YAHOO_DAYS, iso, source_frame, yahoo_frame

STORES = ("fundamentals_snapshots", "analyst_actions", "insider_transactions", "earnings_events")
pytestmark = pytest.mark.restore_tables(*STORES, "data_source_call_stats", "data_source_call_log", "data_source_state",
                                        "data_source_symbols", "alert_state", "system_notifications", "scheduler_run_log", "daily_bar_fills", "data_provenance", "bond_yields")

LIMITS = {"enabled": True, "calls_per_minute": 13}
LSE_LIMITS = {"enabled": True, "calls_per_minute": 0, "rows_per_day": 0, "concurrent_downloads": 0}
REAL_FINVIZ_CALENDAR = earnings.collect_finviz_calendar
REAL_INSIDER_FEED = collector._collect_insider_feed
REAL_UK_BAR_GAPS = collector._uk_bar_gaps
REAL_ANALYST_ESTIMATES = collector._collect_analyst_estimates


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    fresh = ProviderGate("finviz", cooldown_seconds=120, persist_cooldown=False)
    monkeypatch.setattr(fresh, "pace", lambda interval=None: None)
    monkeypatch.setattr(finviz, "GATE", fresh)
    monkeypatch.setattr(finviz, "load_config", lambda: {"DATA_SOURCES": {"finviz": dict(LIMITS)}})
    monkeypatch.setattr(finviz.time, "time", lambda: CAPTURED_AT)
    monkeypatch.setattr(lsedata, "load_config", lambda: {"DATA_SOURCES": {"lsedata": {**LSE_LIMITS, "enabled": False}}})
    monkeypatch.setattr(earnings, "collect_finviz_calendar", lambda now: 0)
    monkeypatch.setattr(collector, "_collect_insider_feed", lambda counts: None)
    monkeypatch.setattr(statements, "collection_due", lambda ticker, now: False)
    monkeypatch.setattr(dividends, "collectable", lambda ticker: False)
    monkeypatch.setattr(collector, "_uk_bar_gaps", lambda tickers: [])
    monkeypatch.setattr(collector, "_collect_analyst_estimates", lambda tickers, counts: None)
    saved_config = config.SECRETS_PATH.read_bytes() if config.SECRETS_PATH.exists() else None
    conn = get_connection()
    try:
        for table in (*STORES, "data_source_call_stats", "data_source_call_log", "data_source_state", "data_source_symbols"):
            conn.execute("DELETE FROM %s" % table)
        conn.commit()
    finally:
        conn.close()
    yield
    gate_module.flush()
    # A settings save writes config.json and registers cron jobs from it; both outlive the test.
    if saved_config is None:
        config.SECRETS_PATH.unlink(missing_ok=True)
    else:
        config.SECRETS_PATH.write_bytes(saved_config)
    config._clear_config_cache()
    scheduler_engine.scheduler.remove_all_jobs()


@pytest.fixture
def calendar_on(monkeypatch, captured_clock):
    """The tests about finviz's earnings calendar run the real fetch; the others stand it in."""
    monkeypatch.setattr(earnings, "collect_finviz_calendar", REAL_FINVIZ_CALENDAR)


@pytest.fixture
def lsedata_on(monkeypatch):
    fresh = ProviderGate("lsedata", cooldown_seconds=60, persist_cooldown=False)
    monkeypatch.setattr(lsedata, "GATE", fresh)
    monkeypatch.setattr(lsedata, "_auth_refused", False)
    monkeypatch.setenv("LSE_DATA_API_KEY", KEY)
    monkeypatch.setattr(lsedata, "load_config", lambda: {"DATA_SOURCES": {"lsedata": dict(LSE_LIMITS)}})
    yield
    gate_module.flush()


def serve_lsedata(monkeypatch, *responses):
    fake = FakeVendor(*responses)
    monkeypatch.setattr(lsedata, "fetch_body", fake)
    return fake


def serve(monkeypatch, *responses):
    fake = FakeFinviz(*responses)
    monkeypatch.setattr(finviz, "fetch_body", fake)
    return fake


@pytest.fixture
def aapl_closes(monkeypatch):
    """The local daily closes equal the saved page's own bars, so the price check agrees."""
    serve(monkeypatch, page("AAPL.html"))
    closes = finviz.quote_page("AAPL").bars["Close"]
    return pd.Series(closes.values, index=pd.DatetimeIndex(closes.index, tz="UTC"))


def history_of(closes):
    """A stored daily history whose closes are `closes` (the other columns only need to exist)."""
    return pd.DataFrame({"Open": closes, "High": closes, "Low": closes, "Close": closes, "Volume": 1_000_000.0, "Dividends": 0.0})


@pytest.fixture
def local_data(monkeypatch, aapl_closes):
    names = {"AAPL": "Apple Inc.", "SPY": "SPDR S&P 500 ETF Trust"}
    monkeypatch.setattr("db.helpers.get_company_names", lambda tickers: {t: names[t] for t in tickers if t in names})
    history = history_of(aapl_closes)
    monkeypatch.setattr(collector, "_stored_history", lambda ticker: history)
    gate_module.flush()
    return {"names": names, "closes": aapl_closes, "history": history}


def rows(table, ticker="AAPL"):
    conn = get_connection()
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM %s WHERE ticker = ?" % table, (ticker,)).fetchall()]
    finally:
        conn.close()


def count(table):
    conn = get_connection()
    try:
        return conn.execute("SELECT COUNT(*) FROM %s" % table).fetchone()[0]
    finally:
        conn.close()


def symbol(ticker="AAPL"):
    return store.get_symbol(ticker, "finviz")


def seed_lse_symbol(ticker="BP.L", status="verified", days_ago=0):
    checked = datetime.now(timezone.utc) - timedelta(days=days_ago)
    store.save_symbol(ticker, "lsedata", "BP.", "GBp", status, store.utc_stamp(checked))


@pytest.fixture
def fresh_lse_symbol():
    seed_lse_symbol()


@pytest.fixture
def finviz_off(monkeypatch):
    monkeypatch.setattr(finviz, "load_config", lambda: {"DATA_SOURCES": {"finviz": {**LIMITS, "enabled": False}}})


def stub_verify(monkeypatch, *statuses, after=None):
    """Stands in for lsedata.verify_symbol: answers from a queue, stores a row like the real one (none for a failed lookup) and records the tickers."""
    queue, calls = list(statuses), []

    def fake(ticker):
        calls.append(ticker)
        status = queue.pop(0)
        if status != "failed":
            seed_lse_symbol(ticker, status)
        if after:
            after()
        return status

    monkeypatch.setattr(lsedata, "verify_symbol", fake)
    return calls


class TestCollect:
    def test_a_verified_page_fills_all_four_tables(self, monkeypatch, local_data):
        fake = serve(monkeypatch, page("AAPL.html"))
        counts = collector.run_collector(["AAPL"])
        assert len(fake.calls) == 1
        assert counts["stored"] == 1 and counts["snapshots"] == 1 and counts["stopped"] is None
        assert count("fundamentals_snapshots") == 1 and count("analyst_actions") > 0
        assert count("insider_transactions") > 0 and count("earnings_events") > 0
        assert counts["analyst_actions"] == count("analyst_actions")
        assert counts["insider_transactions"] == count("insider_transactions")
        assert counts["earnings_events"] == count("earnings_events")
        snap = rows("fundamentals_snapshots")[0]
        assert snap["source"] == "finviz" and snap["as_of_date"] == "2026-12-09"
        assert json.loads(snap["payload_json"])["Company"] == "Apple Inc"
        assert symbol()["status"] == "verified" and symbol()["currency"] == "USD"

    def test_an_identical_second_run_only_moves_last_seen_at(self, monkeypatch, local_data):
        serve(monkeypatch, page("AAPL.html"))
        collector.run_collector(["AAPL"])
        before = {t: count(t) for t in STORES}
        first_seen = rows("fundamentals_snapshots")[0]
        later = datetime(2031, 1, 2, tzinfo=timezone.utc)
        serve(monkeypatch, page("AAPL.html"))

        class Later(datetime):
            @classmethod
            def now(cls, tz=None):
                return later

        with patch("data_sources.collector.datetime", Later):
            counts = collector.run_collector(["AAPL"])
        assert {t: count(t) for t in STORES} == before
        assert counts["stored"] == 1 and counts["snapshots"] == 0
        assert counts["analyst_actions"] == counts["insider_transactions"] == counts["earnings_events"] == 0
        again = rows("fundamentals_snapshots")[0]
        assert again["last_seen_at"] == "2031-01-02 00:00:00" and again["last_seen_at"] != first_seen["last_seen_at"]
        assert again["fetched_at"] == first_seen["fetched_at"] and again["payload_hash"] == first_seen["payload_hash"]

    def test_a_404_stores_not_found_and_is_not_asked_again_for_a_week(self, monkeypatch, local_data):
        fake = serve(monkeypatch, http_error(404))
        counts = collector.run_collector(["ZZZZ"])
        assert counts["not_listed"] == 1 and symbol("ZZZZ")["status"] == "not_found"
        assert [count(t) for t in STORES] == [0, 0, 0, 0]
        counts = collector.run_collector(["ZZZZ"])
        assert counts["skipped_not_listed"] == 1 and counts["not_listed"] == 0
        assert len(fake.calls) == 1

    def test_a_not_listed_ticker_is_asked_again_after_the_recheck_days(self, monkeypatch, local_data):
        fake = serve(monkeypatch, http_error(404), http_error(404))
        collector.run_collector(["ZZZZ"])
        old = store.utc_stamp(datetime.now(timezone.utc) - timedelta(days=DATA_SOURCE_NOT_LISTED_RECHECK_DAYS + 1))
        conn = get_connection()
        try:
            conn.execute("UPDATE data_source_symbols SET checked_at = ? WHERE ticker = 'ZZZZ'", (old,))
            conn.commit()
        finally:
            conn.close()
        counts = collector.run_collector(["ZZZZ"])
        assert len(fake.calls) == 2 and counts["not_listed"] == 1 and counts["skipped_not_listed"] == 0

    def _stamp_redirect(self, ticker, days_ago):
        store.mark_symbol_redirected(ticker, "finviz", store.utc_stamp(datetime.now(timezone.utc) - timedelta(days=days_ago)))

    def test_a_recently_redirected_ticker_is_not_asked_again(self, monkeypatch, local_data):
        fake = serve(monkeypatch, page("AAPL.html"))
        self._stamp_redirect("ZZZZ", DATA_SOURCE_REDIRECT_RETRY_DAYS - 1)
        counts = collector.run_collector(["ZZZZ", "AAPL"])
        assert counts["skipped_redirected"] == 1 and counts["failed"] == 0 and counts["stored"] == 1
        assert len(fake.calls) == 1 and "AAPL" in fake.calls[0]["url"]

    def test_a_redirected_ticker_is_asked_again_after_the_retry_days(self, monkeypatch, local_data):
        fake = serve(monkeypatch, http_error(404))
        self._stamp_redirect("ZZZZ", DATA_SOURCE_REDIRECT_RETRY_DAYS + 1)
        counts = collector.run_collector(["ZZZZ"])
        assert len(fake.calls) == 1 and counts["skipped_redirected"] == 0 and counts["not_listed"] == 1

    def test_the_summary_names_the_redirect_skips(self):
        counts = collector._empty_counts() | {"ran": True, "skipped_redirected": 2}
        assert "2 skipped (page redirected, re-checked weekly)" in collector.summary(counts)

    def test_a_name_mismatch_stores_nothing(self, monkeypatch, local_data):
        monkeypatch.setattr("db.helpers.get_company_names", lambda tickers: {"AAPL": "Barclays PLC"})
        serve(monkeypatch, page("AAPL.html"))
        counts = collector.run_collector(["AAPL"])
        assert counts["unverified"] == 1 and counts["stored"] == 0
        assert [count(t) for t in STORES] == [0, 0, 0, 0]
        assert symbol()["status"] == "name_mismatch"

    def test_a_price_mismatch_stores_nothing(self, monkeypatch, local_data):
        tripled = history_of(local_data["closes"] * 3)
        monkeypatch.setattr(collector, "_stored_history", lambda ticker: tripled)
        serve(monkeypatch, page("AAPL.html"))
        counts = collector.run_collector(["AAPL"])
        assert counts["unverified"] == 1 and counts["stored"] == 0
        assert [count(t) for t in STORES] == [0, 0, 0, 0]
        assert symbol()["status"] == "price_mismatch"

    def test_a_page_without_local_closes_is_unchecked_and_not_stored(self, monkeypatch, local_data):
        monkeypatch.setattr(collector, "_stored_history", lambda ticker: None)
        serve(monkeypatch, page("AAPL.html"))
        counts = collector.run_collector(["AAPL"])
        assert counts["unverified"] == 1 and symbol()["status"] == "unchecked"
        assert count("fundamentals_snapshots") == 0

    def test_a_failed_fetch_counts_and_leaves_no_symbol_row(self, monkeypatch, local_data):
        serve(monkeypatch, http_error(500))
        counts = collector.run_collector(["AAPL"])
        assert counts["failed"] == 1 and symbol() is None

    def test_finviz_off_makes_no_request(self, monkeypatch, local_data):
        monkeypatch.setattr(finviz, "load_config", lambda: {"DATA_SOURCES": {"finviz": {**LIMITS, "enabled": False}}})
        fake = serve(monkeypatch, page("AAPL.html"))
        counts = collector.run_collector(["AAPL"])
        assert fake.calls == [] and counts["tickers"] == 0 and counts["ran"] is False
        assert counts["stopped"] == f"{collector._FINVIZ_TEXT['disabled']}, and {collector._LSEDATA_TEXT['disabled']}"
        assert collector.summary(counts).startswith("Data Source Collector did not run")

    def test_a_cooldown_mid_run_stops_without_further_requests(self, monkeypatch, local_data):
        fake = serve(monkeypatch, page("AAPL.html"), http_error(403, {"cf-mitigated": "challenge"}), page("SPY.html"))
        counts = collector.run_collector(["AAPL", "MSFT", "SPY"])
        assert len(fake.calls) == 2
        assert counts["stored"] == 1 and counts["failed"] == 1 and counts["stopped"] == collector._FINVIZ_TEXT["cooling down"]
        assert counts["tickers"] == 3
        assert "stopped early" in collector.summary(counts)


def _bar_page(fetched_at, days=("2026-12-08", "2026-12-09")):
    bars = pd.DataFrame({"Open": 1.0, "High": 1.0, "Low": 1.0, "Close": [10.0 + i for i in range(len(days))], "Volume": 5.0}, index=pd.DatetimeIndex(days))
    return finviz.QuotePage(ticker="AAPL", found=True, fetched_at=fetched_at, bars=bars)


def _utc(text):
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp()


class TestSettledBars:
    """2026-12-09 is a NYSE session closing at 21:00 UTC."""

    def test_a_session_still_trading_when_the_page_was_fetched_is_dropped(self):
        bars = collector.settled_bars(_bar_page(_utc("2026-12-09 20:00:00")).bars, finviz.EXCHANGE, _utc("2026-12-09 20:00:00"))
        assert [d.strftime("%Y-%m-%d") for d in bars.index] == ["2026-12-08"]

    def test_a_session_closed_less_than_the_settle_minutes_ago_is_dropped(self):
        fetched = _utc("2026-12-09 21:00:00") + (DATA_SOURCE_BAR_SETTLE_MINUTES - 1) * 60
        assert len(collector.settled_bars(_bar_page(fetched).bars, finviz.EXCHANGE, fetched)) == 1

    def test_a_session_closed_for_the_settle_minutes_is_kept(self):
        fetched = _utc("2026-12-09 21:00:00") + DATA_SOURCE_BAR_SETTLE_MINUTES * 60 + 60
        assert len(collector.settled_bars(_bar_page(fetched).bars, finviz.EXCHANGE, fetched)) == 2

    def test_every_unsettled_session_is_dropped_from_the_end(self):
        bars = collector.settled_bars(_bar_page(_utc("2026-12-08 12:00:00")).bars, finviz.EXCHANGE, _utc("2026-12-08 12:00:00"))
        assert [d.strftime("%Y-%m-%d") for d in bars.index] == []

    @pytest.mark.parametrize("fetched, kept", [("2026-12-24 12:44:00", ["2026-12-23"]), ("2026-12-24 12:45:00", ["2026-12-23", "2026-12-24"])])
    def test_a_london_half_day_is_settled_after_its_early_close(self, fetched, kept):
        bars = _bar_page(0.0, days=("2026-12-23", "2026-12-24")).bars
        assert [d.strftime("%Y-%m-%d") for d in collector.settled_bars(bars, "LSE", _utc(fetched)).index] == kept


class TestDailyBarFill:
    @pytest.fixture
    def lacking(self, monkeypatch, local_data):
        """Yahoo's stored history ends one session before the page's newest settled bar."""
        state = {"history": local_data["history"].iloc[:-1]}
        monkeypatch.setattr(collector, "_stored_history", lambda ticker: state["history"])
        state["full"] = local_data["history"]
        return state

    def test_a_page_with_a_newer_bar_asks_yahoo_first_and_fills_nothing_when_yahoo_has_it(self, monkeypatch, lacking):
        serve(monkeypatch, page("AAPL.html"))

        def yahoo_answers(self, tickers):
            lacking["history"] = lacking["full"]

        with patch("data_engine.DataEngine.bulk_download_historical", yahoo_answers), \
             patch("daily_history_writer.persist_fallback_bars") as persist:
            counts = collector.run_collector(["AAPL"])
        persist.assert_not_called()
        assert counts["stored"] == 1 and counts["bar_gaps"] == 1 and counts["bars_filled"] == 0 and counts["bar_gaps_left"] == 0
        assert not collector.trouble(counts)

    def test_the_bar_is_filled_when_yahoo_still_lacks_it_and_the_summary_says_so(self, monkeypatch, lacking):
        serve(monkeypatch, page("AAPL.html"))
        with patch("data_engine.DataEngine.bulk_download_historical") as yahoo, \
             patch("daily_history_writer.persist_fallback_bars", return_value=1) as persist:
            counts = collector.run_collector(["AAPL"])
        yahoo.assert_called_once_with(["AAPL"])
        assert persist.call_args.args[:2] == ("AAPL", "finviz")
        assert counts["bars_filled"] == 1 and counts["bar_tickers_filled"] == 1 and counts["bar_gaps_left"] == 0
        assert "1 daily bar(s) Yahoo lacks filled for 1 ticker(s)" in collector.summary(counts)
        assert not collector.trouble(counts)

    def test_a_gap_left_open_is_trouble_and_in_the_summary(self, monkeypatch, lacking):
        serve(monkeypatch, page("AAPL.html"))
        with patch("data_engine.DataEngine.bulk_download_historical"), \
             patch("daily_history_writer.persist_fallback_bars", return_value=0):
            counts = collector.run_collector(["AAPL"])
        assert counts["bar_gaps_left"] == 1 and counts["bars_filled"] == 0
        assert collector.trouble(counts)
        assert "1 ticker(s) still without the newest daily bar" in collector.summary(counts)

    def test_no_gap_means_no_yahoo_retry(self, monkeypatch, local_data):
        serve(monkeypatch, page("AAPL.html"))
        with patch("data_engine.DataEngine.bulk_download_historical") as yahoo:
            counts = collector.run_collector(["AAPL"])
        yahoo.assert_not_called()
        assert counts["bar_gaps"] == 0 and not collector.trouble(counts)

    def test_a_page_is_verified_against_yahoos_bars_not_against_the_fills(self, monkeypatch, local_data):
        history = local_data["history"].copy()
        filled_days = list(history.index[-20:])
        history.loc[filled_days, ["Open", "High", "Low", "Close"]] *= 3
        monkeypatch.setattr(collector, "_stored_history", lambda ticker: history)
        bar_fills.record("AAPL", "finviz", [FilledBar(d.strftime("%Y-%m-%d"), 1.0, 1.0, 1.0, None) for d in filled_days], 1_700_000_000.0)
        serve(monkeypatch, page("AAPL.html"))
        counts = collector.run_collector(["AAPL"])
        assert counts["stored"] == 1 and counts["unverified"] == 0
        assert symbol()["status"] == "verified"


def candles_csv(frame):
    """A daily frame in the vendor's candle layout."""
    lines = ['"%s",%r,%r,%r,%r,%r,12,"%s"' % (iso(day), float(bar.Open), float(bar.High), float(bar.Low), float(bar.Close), float(bar.Volume), iso(day))
             for day, bar in frame.iterrows()]
    return '"time","open","high","low","close","volume","trades","date"\n' + "\n".join(lines) + "\n"


def factors_json(*dividends_listed):
    return json.dumps({"dividends": {"unit": "GBX", "rows": list(dividends_listed)}, "splits": []})


class UkVendor:
    """Stands in for fetch_body: answers by (endpoint, symbol). A call nobody expects raises, which the fill swallows, so every test asserts `asked`."""

    def __init__(self):
        self.answers = {}
        self.calls = []

    def offer(self, symbol, candles=None, factors=None):
        self.answers[("export", symbol)] = candles if candles is not None else candles_csv(source_frame())
        self.answers[("factors", symbol)] = factors if factors is not None else factors_json()

    def __call__(self, url, headers, **kwargs):
        parts = urlsplit(url)
        params = dict(parse_qsl(parts.query))
        endpoint = parts.path.rsplit("/", 1)[-1]
        self.calls.append((endpoint, params))
        answer = self.answers[(endpoint, params["symbol"])]
        if isinstance(answer, Exception):
            raise answer
        return answer

    @property
    def asked(self):
        return [(endpoint, params["symbol"]) for endpoint, params in self.calls]


class TestUkDailyBarFill:
    """London's last settled session is the last of GAP; the stored Yahoo history ends before the gap."""

    @pytest.fixture
    def uk(self, monkeypatch, tmp_path, lsedata_on, finviz_off):
        monkeypatch.setattr(collector, "_uk_bar_gaps", REAL_UK_BAR_GAPS)
        monkeypatch.setattr(daily_history_writer, "HISTORICAL_DIR", tmp_path)
        monkeypatch.setattr(data_engine, "HISTORICAL_DIR", tmp_path)
        settled = datetime.fromisoformat(GAP[-1] + "T16:45:00+00:00")
        monkeypatch.setattr(collector, "last_settled_session_close_utc", lambda exchange: settled)
        state = {"vendor": UkVendor(), "yahoo_asked": [], "yahoo_answers": {}, "earnings": [], "dir": tmp_path}
        monkeypatch.setattr(lsedata, "fetch_body", state["vendor"])
        monkeypatch.setattr(earnings, "collect_lsedata_earnings", lambda ticker, now: state["earnings"].append(ticker) or 0)

        def bulk(self, tickers):
            state["yahoo_asked"].append(list(tickers))
            for ticker, frame in state["yahoo_answers"].items():
                frame.to_parquet(tmp_path / f"{ticker}.parquet")

        monkeypatch.setattr(data_engine.DataEngine, "bulk_download_historical", bulk)
        return state

    @staticmethod
    def listed(uk, ticker, status="verified", frame=None):
        store.save_symbol(ticker, "lsedata", ticker[:-2], "GBp", status, store.utc_stamp(datetime.now(timezone.utc)))
        (yahoo_frame() if frame is None else frame).to_parquet(uk["dir"] / f"{ticker}.parquet")

    @staticmethod
    def stored(uk, ticker="ZZA.L"):
        return pd.read_parquet(uk["dir"] / f"{ticker}.parquet")

    def test_the_gap_is_filled_into_the_history_the_ledger_and_the_summary(self, uk):
        self.listed(uk, "ZZA.L")
        uk["vendor"].offer("ZZA")
        counts = collector.run_collector(["ZZA.L"])
        assert uk["yahoo_asked"] == [["ZZA.L"]]
        assert uk["vendor"].asked == [("export", "ZZA"), ("factors", "ZZA")]
        history = self.stored(uk)
        assert [iso(d) for d in history.index[-3:]] == GAP and len(history) == 33
        assert history["Close"].tail(3).tolist() == pytest.approx(source_frame()["Close"].tail(3).tolist())
        filled = rows("daily_bar_fills", "ZZA.L")
        assert sorted(r["bar_date"] for r in filled) == GAP and {r["source"] for r in filled} == {"lsedata"}
        assert (counts["uk_bars_filled"], counts["uk_bar_tickers_filled"], counts["uk_bar_gaps_left"], counts["uk_bars_failed"]) == (3, 1, 0, 0)
        assert counts["finviz_off"] and uk["earnings"] == ["ZZA.L"] and not collector.trouble(counts)
        text = collector.summary(counts)
        assert "finviz skipped" in text and "3 UK daily bar(s) Yahoo lacks filled for 1 ticker(s)" in text

    def test_no_gap_asks_neither_yahoo_nor_lse_data(self, uk):
        self.listed(uk, "ZZA.L", frame=yahoo_frame(DAYS[:33]))
        counts = collector.run_collector(["ZZA.L"])
        assert uk["yahoo_asked"] == [] and uk["vendor"].asked == []
        assert counts["uk_bars_filled"] == 0 and uk["earnings"] == ["ZZA.L"] and not collector.trouble(counts)

    def test_a_bar_yahoo_delivers_on_the_second_ask_leaves_lse_data_unasked(self, uk):
        self.listed(uk, "ZZA.L")
        uk["yahoo_answers"]["ZZA.L"] = yahoo_frame(DAYS[:33])
        counts = collector.run_collector(["ZZA.L"])
        assert uk["yahoo_asked"] == [["ZZA.L"]] and uk["vendor"].asked == []
        assert counts["uk_bars_filled"] == 0 and rows("daily_bar_fills", "ZZA.L") == [] and not collector.trouble(counts)

    def test_only_verified_uk_tickers_are_asked_for(self, uk):
        self.listed(uk, "ZZA.L")
        self.listed(uk, "ZZB.L", status="price_mismatch")
        self.listed(uk, "ZZC.L", status="not_found")
        yahoo_frame().to_parquet(uk["dir"] / "AAPL.parquet")
        store.save_symbol("AAPL", "lsedata", "AAPL", "USD", "verified", store.utc_stamp(datetime.now(timezone.utc)))
        uk["vendor"].offer("ZZA")
        collector.run_collector(["AAPL", "ZZA.L", "ZZB.L", "ZZC.L"])
        assert uk["yahoo_asked"] == [["ZZA.L"]]
        assert uk["vendor"].asked == [("export", "ZZA"), ("factors", "ZZA")]

    def test_the_candle_window_starts_before_yahoos_newest_bar_not_before_a_fill(self, uk):
        self.listed(uk, "ZZA.L")
        assert daily_history_writer.persist_fallback_bars("ZZA.L", "lsedata", source_frame(DAYS[:31]), [], 1_700_000_000.0) == 1
        uk["vendor"].offer("ZZA")
        counts = collector.run_collector(["ZZA.L"])
        params = uk["vendor"].calls[0][1]
        assert params["from"] == (YAHOO_DAYS[-1].date() - timedelta(days=DATA_SOURCE_BAR_OVERLAP_DAYS)).isoformat()
        assert (params["market"], params["timeframe"]) == ("uk_stocks", "1d")
        assert counts["uk_bars_filled"] == 2 and len(self.stored(uk)) == 33

    def test_a_session_not_published_yet_is_waited_for(self, uk):
        self.listed(uk, "ZZA.L")
        uk["vendor"].offer("ZZA", candles=candles_csv(source_frame(YAHOO_DAYS)))
        counts = collector.run_collector(["ZZA.L"])
        assert uk["vendor"].asked == [("export", "ZZA")]
        assert counts["uk_bar_gaps_waiting"] == 1 and counts["uk_bar_gaps_left"] == 0 and not collector.trouble(counts)
        assert "1 UK ticker(s) waiting for a usable newest daily bar from LSE Data" in collector.summary(counts)

    def test_a_newest_bar_repeating_the_one_before_is_waited_for(self, uk):
        self.listed(uk, "ZZA.L")
        candles = source_frame(DAYS[:31])
        candles.iloc[-1] = candles.iloc[-2]
        uk["vendor"].offer("ZZA", candles=candles_csv(candles))
        counts = collector.run_collector(["ZZA.L"])
        assert uk["vendor"].asked == [("export", "ZZA")] and rows("daily_bar_fills", "ZZA.L") == []
        assert counts["uk_bar_gaps_waiting"] == 1 and not collector.trouble(counts)

    @pytest.mark.parametrize("failing", ["candles", "factors"])
    def test_a_failed_request_is_counted_and_is_trouble(self, uk, failing):
        self.listed(uk, "ZZA.L")
        uk["vendor"].offer("ZZA", **{failing: http_error_lse(500)})
        counts = collector.run_collector(["ZZA.L"])
        assert uk["vendor"].asked == [("export", "ZZA"), ("factors", "ZZA")][:1 if failing == "candles" else 2]
        assert counts["uk_bars_failed"] == 1 and counts["uk_bar_gaps_left"] == 0 and collector.trouble(counts)
        assert "1 UK ticker(s) whose daily bars could not be fetched" in collector.summary(counts)
        assert len(self.stored(uk)) == 30

    def test_a_special_dividend_in_the_gap_leaves_the_history_untouched(self, uk):
        self.listed(uk, "ZZA.L")
        path = uk["dir"] / "ZZA.L.parquet"
        before = path.read_bytes()
        uk["vendor"].offer("ZZA", factors=factors_json({"ex_date": GAP[1], "amount": 5.0, "special": True}))
        counts = collector.run_collector(["ZZA.L"])
        assert uk["vendor"].asked == [("export", "ZZA"), ("factors", "ZZA")]
        assert counts["uk_bar_gaps_left"] == 1 and counts["uk_bars_filled"] == 0 and collector.trouble(counts)
        assert "1 UK ticker(s) still without the newest daily bar" in collector.summary(counts)
        assert path.read_bytes() == before and rows("daily_bar_fills", "ZZA.L") == []

    def test_an_error_on_one_ticker_does_not_stop_the_next(self, uk):
        self.listed(uk, "ZZA.L")
        self.listed(uk, "ZZB.L")
        uk["vendor"].offer("ZZA", candles=RuntimeError("invented"))
        uk["vendor"].offer("ZZB")
        counts = collector.run_collector(["ZZA.L", "ZZB.L"])
        assert uk["vendor"].asked == [("export", "ZZA"), ("export", "ZZB"), ("factors", "ZZB")]
        assert (counts["uk_bar_gaps_left"], counts["uk_bar_tickers_filled"]) == (1, 1)
        assert len(self.stored(uk, "ZZB.L")) == 33 and uk["earnings"] == ["ZZA.L", "ZZB.L"]

    def test_lse_data_becoming_unavailable_stops_the_fill_and_the_rest_of_its_part(self, uk):
        self.listed(uk, "ZZA.L")
        self.listed(uk, "ZZB.L")
        uk["vendor"].offer("ZZA", candles=http_error_lse(429, "rate-limit-exceeded", retry_after=60))
        uk["vendor"].offer("ZZB")
        counts = collector.run_collector(["ZZA.L", "ZZB.L"])
        assert uk["vendor"].asked == [("export", "ZZA")]
        assert counts["lsedata_stopped"] == collector._LSEDATA_TEXT["cooling down"] and uk["earnings"] == []
        assert collector.trouble(counts) and f"stopped early: {collector._LSEDATA_TEXT['cooling down']}" in collector.summary(counts)


class TestEarningsRows:
    def test_sales_are_in_dollars_in_usd_and_timing_sits_on_the_snapshot_date(self, monkeypatch, local_data):
        serve(monkeypatch, page("AAPL.html"))
        parsed = finviz.quote_page("AAPL")
        serve(monkeypatch, page("AAPL.html"))
        collector.run_collector(["AAPL"])
        stored = {r["report_date"]: r for r in rows("earnings_events")}
        assert len(stored) == len(parsed.earnings)
        timed = parsed.snapshot["Earnings"]
        assert timed in stored and stored[timed]["timing"] == parsed.snapshot["Earnings Timing"] == "AMC"
        assert [d for d, r in stored.items() if r["timing"] is not None] == [timed]
        for event in parsed.earnings:
            row = stored[event["date"]]
            assert row["currency"] == "USD"
            assert row["rev_act"] == (event["sales_actual"] * 1e6 if event["sales_actual"] is not None else None)
            assert row["rev_est"] == (event["sales_estimate"] * 1e6 if event["sales_estimate"] is not None else None)
        latest = stored["2026-11-02"]
        assert latest["eps_surprise"] == pytest.approx((2.1 - 1.9894) / 1.9894)
        assert latest["rev_act"] == pytest.approx(114477.0e6)


class TestSaveHelpers:
    def test_a_changed_snapshot_on_a_later_date_adds_a_row_and_on_the_same_date_replaces_it(self):
        stores.save_page("ZZSNAP", "finviz", "2031-01-02", "2031-01-02 10:00:00", {"P/E": 10.0}, [], [], [])
        assert stores.save_page("ZZSNAP", "finviz", "2031-01-03", "2031-01-03 10:00:00", {"P/E": 11.0}, [], [], [])["snapshot"] is True
        assert [r["as_of_date"] for r in rows("fundamentals_snapshots", "ZZSNAP")] == ["2031-01-02", "2031-01-03"]
        assert stores.save_page("ZZSNAP", "finviz", "2031-01-03", "2031-01-03 12:00:00", {"P/E": 12.0}, [], [], [])["snapshot"] is True
        stored = rows("fundamentals_snapshots", "ZZSNAP")
        assert len(stored) == 2 and json.loads(stored[1]["payload_json"]) == {"P/E": 12.0}
        assert stored[1]["fetched_at"] == "2031-01-03 12:00:00" and json.loads(stored[0]["payload_json"]) == {"P/E": 10.0}

    def test_a_corrected_event_row_updates_and_is_not_counted_new(self):
        key = ("2031-01-02", "Firm", "Upgrade")
        stores.save_page("ZZEVT", "finviz", "2031-01-02", "2031-01-02 10:00:00", {}, [(*key, "Hold", "Buy", None, 100.0)], [], [])
        new = stores.save_page("ZZEVT", "finviz", "2031-01-02", "2031-01-02 11:00:00", {}, [(*key, "Hold", "Buy", None, 120.0)], [], [])
        assert new["analyst_actions"] == 0
        [row] = rows("analyst_actions", "ZZEVT")
        assert row["pt_to"] == 120.0 and row["first_seen_at"] == "2031-01-02 10:00:00"

    def test_a_corrected_insider_and_earnings_row_updates(self):
        insider = ("2031-01-02", "Doe Jane", "Sale", 10.0, "CFO", 5.0, 50.0, 90.0, None, None)
        earn = ("2031-01-30", "AMC", "2031Q1", "2030-12-31", 1.0, 1.1, 0.1, 1e9, 1.1e9, "USD")
        stores.save_page("ZZEVT", "finviz", "2031-01-02", "2031-01-02 10:00:00", {}, [], [insider], [earn])
        fixed_insider = (*insider[:5], 6.0, *insider[6:])
        fixed_earn = ("2031-01-30", None, "2031Q1", "2030-12-31", 1.0, 1.2, 0.2, 1e9, 1.2e9, "USD")
        new = stores.save_page("ZZEVT", "finviz", "2031-01-03", "2031-01-03 10:00:00", {}, [], [fixed_insider], [fixed_earn])
        assert new["insider_transactions"] == 0 and new["earnings_events"] == 0
        assert rows("insider_transactions", "ZZEVT")[0]["price"] == 6.0
        event = rows("earnings_events", "ZZEVT")[0]
        assert event["eps_act"] == 1.2 and event["timing"] == "AMC"


class TestCollectorTickers:
    def test_only_us_symbols_are_kept(self, monkeypatch):
        tickers = ["AAPL", "BP.L", "^GSPC", "GBPUSD=X", "TBILL-UK-2031-01-01", "MSFT"]
        monkeypatch.setattr("db.helpers.get_portfolio_watchlist_tickers", lambda: tickers)
        assert collector.collector_tickers() == ["AAPL", "MSFT"]

    def test_ignored_tickers_are_dropped(self, monkeypatch):
        monkeypatch.setattr("db.helpers.get_portfolio_watchlist_tickers", lambda: ["AAPL", "MSFT"])
        monkeypatch.setattr("utils.ignored_tickers_set", lambda: {"MSFT"})
        assert collector.collector_tickers() == ["AAPL"]


class TestRunner:
    @pytest.fixture(autouse=True)
    def _no_chained_check(self):
        with patch("scheduling.scheduler_jobs.chain_after_run"):
            yield

    def test_the_runner_records_the_run_and_notifies(self):
        counts = {**collector._empty_counts(), "ran": True, "tickers": 2, "stored": 2}
        sent = []
        with patch("scheduling.scheduler_jobs.run_child_job", return_value=counts), \
             patch("scheduling.scheduler_jobs.log_sched_notification", side_effect=lambda t, m: sent.append((t, m))), \
             patch("scheduling.scheduler_jobs.record_job_run") as recorded:
            scheduler_jobs.run_data_source_collector_job()
        assert sent == [("Success", collector.summary(counts))] and "2 of 2 finviz pages stored" in sent[0][1]
        recorded.assert_called_once_with("data_source_collector_job")

    def test_failed_pages_are_a_warning(self):
        counts = {**collector._empty_counts(), "ran": True, "tickers": 2, "stored": 1, "failed": 1}
        with patch("scheduling.scheduler_jobs.run_child_job", return_value=counts), \
             patch("scheduling.scheduler_jobs.log_sched_notification") as notify, patch("scheduling.scheduler_jobs.record_job_run"):
            scheduler_jobs.run_data_source_collector_job()
        assert notify.call_args.args[0] == "Warning"

    def test_a_pass_that_never_started_is_a_warning(self):
        counts = {**collector._empty_counts(), "stopped": "Finviz refused requests and is cooling down"}
        with patch("scheduling.scheduler_jobs.run_child_job", return_value=counts), \
             patch("scheduling.scheduler_jobs.log_sched_notification") as notify, patch("scheduling.scheduler_jobs.record_job_run"):
            scheduler_jobs.run_data_source_collector_job()
        assert notify.call_args.args == ("Warning", "Data Source Collector did not run: Finviz refused requests and is cooling down.")

    def test_a_crash_is_an_error_and_still_records_the_run(self):
        with patch("scheduling.scheduler_jobs.run_child_job", side_effect=RuntimeError("boom")), \
             patch("scheduling.scheduler_jobs.log_sched_notification") as notify, patch("scheduling.scheduler_jobs.record_job_run") as recorded:
            scheduler_jobs.run_data_source_collector_job()
        notify.assert_called_once_with("Error", "Data Source Collector failed: boom")
        recorded.assert_called_once_with("data_source_collector_job")

    def test_the_pass_runs_in_the_collector_child(self):
        counts = {**collector._empty_counts(), "ran": True}
        with patch("scheduling.scheduler_jobs.run_child_job", return_value=counts) as child, \
             patch("scheduling.scheduler_jobs.log_sched_notification"), patch("scheduling.scheduler_jobs.record_job_run"):
            scheduler_jobs.run_data_source_collector_job()
        child.assert_called_once_with("data_source_collector")

    def test_a_child_that_sent_no_counts_is_an_error_and_queues_no_check(self):
        with patch("scheduling.scheduler_jobs.run_child_job", return_value=None), \
             patch("scheduling.scheduler_jobs.log_sched_notification") as notify, patch("scheduling.scheduler_jobs.record_job_run") as recorded, \
             patch("scheduling.scheduler_jobs.chain_after_run") as chain:
            scheduler_jobs.run_data_source_collector_job()
        assert notify.call_args.args[0] == "Error" and "without sending its result" in notify.call_args.args[1]
        recorded.assert_called_once_with("data_source_collector_job")
        chain.assert_not_called()

    def test_a_failed_child_is_an_error_with_its_reason(self):
        from job_process import ChildJobFailed
        with patch("scheduling.scheduler_jobs.run_child_job", side_effect=ChildJobFailed("the process was killed (signal 9)")), \
             patch("scheduling.scheduler_jobs.log_sched_notification") as notify, patch("scheduling.scheduler_jobs.record_job_run"):
            scheduler_jobs.run_data_source_collector_job()
        notify.assert_called_once_with("Error", "Data Source Collector failed: the process was killed (signal 9)")

    def test_a_pass_that_ran_queues_the_chained_check(self):
        counts = {**collector._empty_counts(), "ran": True, "tickers": 1, "stored": 1}
        with patch("scheduling.scheduler_jobs.run_child_job", return_value=counts), \
             patch("scheduling.scheduler_jobs.log_sched_notification"), patch("scheduling.scheduler_jobs.record_job_run"), \
             patch("scheduling.scheduler_jobs.chain_after_run") as chain:
            scheduler_jobs.run_data_source_collector_job()
        chain.assert_called_once_with(scheduler_jobs._run_chained_data_source_check)

    def test_the_counts_keep_their_summary_through_the_child_result_channel(self):
        import json
        counts = {key: (3 if isinstance(value, int) and not isinstance(value, bool) else value) for key, value in collector._empty_counts().items()}
        counts.update(ran=True, stopped="Finviz refused requests and is cooling down", finviz_off="Finviz is switched off", calendar_dates=5, calendar_failed=True,
                      lsedata_off="LSE Data is switched off", lsedata_stopped="LSE Data refused requests")
        received = json.loads(json.dumps(counts))
        assert received == counts
        assert collector.summary(received) == collector.summary(counts) and collector.trouble(received) == collector.trouble(counts)


def _config(collector_enabled, finviz_enabled):
    return {"SCHEDULING": {"DATA_SOURCE_COLLECTOR": {"ENABLED": collector_enabled, "TIME": "21:45"}},
            "DATA_SOURCES": {"finviz": {"enabled": finviz_enabled}}}


class TestScheduling:
    @pytest.mark.parametrize("collector_on, finviz_on, registered", [(True, True, True), (True, False, False), (False, True, False), (False, False, False)])
    def test_registered_only_when_both_switches_are_on(self, collector_on, finviz_on, registered):
        try:
            with patch("scheduling.scheduler_engine.load_config", return_value=_config(collector_on, finviz_on)):
                scheduler_engine.reload_scheduler()
                job = scheduler_engine.scheduler.get_job("data_source_collector_job")
            assert (job is not None) is registered
            if job:
                fields = {f.name: str(f) for f in job.trigger.fields}
                assert (fields["day_of_week"], fields["hour"], fields["minute"]) == ("mon-fri", "21", "45")
        finally:
            scheduler_engine.reload_scheduler()

    def test_the_manifest_names_the_job_once(self):
        assert JOB_GRAPH["data_source_collector_job"]["label"] == "Data Source Collector"
        assert display_name_for_config_key("DATA_SOURCE_COLLECTOR") == "Data Source Collector"


class TestSettingsAndRoute:
    def test_settings_save_round_trips_the_block(self, client, step_up_headers):
        import config as _config
        block = {"ENABLED": False, "TIME": "22:15"}
        resp = client.post("/api/settings", json={"SCHEDULING": {"DATA_SOURCE_COLLECTOR": block}}, headers=step_up_headers)
        assert resp.status_code == 200, resp.text
        assert _config.load_config()["SCHEDULING"]["DATA_SOURCE_COLLECTOR"] == block

    @pytest.mark.parametrize("time_value", ["7am", "25:00", "23:60"])
    def test_a_bad_time_is_refused(self, client, step_up_headers, time_value):
        resp = client.post("/api/settings", json={"SCHEDULING": {"DATA_SOURCE_COLLECTOR": {"TIME": time_value}}}, headers=step_up_headers)
        assert resp.status_code == 422

    def test_run_now_is_busy_while_the_job_runs(self, client):
        with patch("scheduling.scheduler_engine.is_job_running", return_value=True), patch.object(BackgroundTasks, "add_task") as add_task:
            resp = client.post("/api/data-sources/collector/run")
        assert resp.status_code == 409 and resp.json()["status"] == "busy"
        add_task.assert_not_called()

    def test_run_now_is_refused_while_finviz_is_off(self, client, monkeypatch):
        monkeypatch.setattr(finviz, "load_config", lambda: {"DATA_SOURCES": {"finviz": {**LIMITS, "enabled": False}}})
        with patch.object(BackgroundTasks, "add_task") as add_task:
            resp = client.post("/api/data-sources/collector/run")
        assert resp.status_code == 409
        assert resp.json()["message"] == f"{collector._FINVIZ_TEXT['disabled']}, and {collector._LSEDATA_TEXT['disabled']}."
        add_task.assert_not_called()

    def test_run_now_is_queued_while_only_lsedata_is_on(self, client, monkeypatch, lsedata_on):
        monkeypatch.setattr(finviz, "load_config", lambda: {"DATA_SOURCES": {"finviz": {**LIMITS, "enabled": False}}})
        with patch.object(BackgroundTasks, "add_task") as add_task:
            resp = client.post("/api/data-sources/collector/run")
        assert resp.status_code == 200
        add_task.assert_called_once()

    def test_run_now_queues_the_job(self, client):
        with patch.object(BackgroundTasks, "add_task") as add_task:
            resp = client.post("/api/data-sources/collector/run")
        assert resp.status_code == 200 and resp.json()["status"] == "success"
        assert add_task.call_args.args[1:] == ("data_source_collector_job", scheduler_jobs.run_data_source_collector_job)

    def test_the_settings_page_renders_the_collector_controls(self, client):
        html = client.get("/settings").text
        for needle in ("DATA_SOURCE_COLLECTOR_ENABLED", "DATA_SOURCE_COLLECTOR_TIME", "data-source-collector-run"):
            assert needle in html


class TestFinvizCalendar:
    def test_the_calendar_follows_the_quote_pages_into_earnings_events(self, monkeypatch, calendar_on):
        fake = serve(monkeypatch, *[page(SCREENER)] * 4)
        counts = collector.run_collector([])
        assert len(fake.calls) == 4 and all("/screener/stocks" in c["url"] for c in fake.calls)
        assert counts["calendar_dates"] == 80 and counts["calendar_failed"] is False and counts["ran"] is True
        [row] = [r for r in rows("earnings_events", "ZDGE")]
        assert row["source"] == "finviz" and row["report_date"] == "2026-12-14" and row["timing"] == "BMO"
        assert row["eps_est"] is None and row["eps_act"] is None
        assert "finviz earnings calendar: 80 upcoming dates" in collector.summary(counts)
        assert not collector.trouble(counts)

    def test_a_failed_calendar_is_trouble_and_stores_nothing(self, monkeypatch, calendar_on):
        serve(monkeypatch, requests.Timeout("slow"))
        counts = collector.run_collector([])
        assert counts["calendar_failed"] is True and counts["calendar_dates"] is None and count("earnings_events") == 0
        assert collector.trouble(counts) and "finviz earnings calendar failed" in collector.summary(counts)

    def test_a_cooldown_before_the_calendar_skips_it(self, monkeypatch, local_data, calendar_on):
        fake = serve(monkeypatch, http_error(403, {"cf-mitigated": "challenge"}))
        counts = collector.run_collector(["AAPL"])
        assert len(fake.calls) == 1 and counts["stopped"] == collector._FINVIZ_TEXT["cooling down"] and counts["calendar_dates"] is None


FEED_ON = {"FINVIZ_INSIDER_FEED": {"BUY": True, "SALE": True, "OPTION_EXERCISE": False, "PROPOSED_SALE": False}}
FEED_OFF = {"FINVIZ_INSIDER_FEED": {"BUY": False, "SALE": False, "OPTION_EXERCISE": False, "PROPOSED_SALE": False}}
SAME_TRADE_AS_AAPL_PAGE = (
    '<table><tr><th>Ticker</th><th>Owner</th><th>Relationship</th><th>Date</th><th>Transaction</th><th>Cost</th><th>#Shares</th><th>Value ($)</th><th>#Shares Total</th><th>SEC Form 4</th></tr>'
    '<tr><td data-boxover-ticker="AAPL"><span>A</span><a href="stock?t=AAPL&amp;b=2">AAPL</a></td><td><a href="insidertrading?oc=1780525&amp;tc=7">Newstead Jennifer</a></td>'
    "<td>SVP, GC and Government Affairs</td><td>Dec 01 '26</td><td>Sale</td><td>350.93</td><td>2,398</td><td>841,530</td><td>20,404</td>"
    '<td><a href="http://www.sec.gov/Archives/edgar/data/320193/000114036126046868/xslF345X06/form4.xml">Dec 03 06:35 PM</a></td></tr></table>'
)


@pytest.fixture
def insider_on(monkeypatch):
    monkeypatch.setattr(collector, "_collect_insider_feed", REAL_INSIDER_FEED)
    monkeypatch.setattr(collector, "load_config", lambda: FEED_ON)


def feed_rows():
    conn = get_connection()
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM insider_transactions WHERE source = 'finviz' ORDER BY ticker, trade_date, insider").fetchall()]
    finally:
        conn.close()


class TestInsiderFeed:
    def test_insider_trades_since_lists_one_sources_trades_newest_first(self):
        stores.save_insider_feed("finviz", "2026-12-10 00:00:00", [
            ("AAA", "2026-12-01", "Ann", "Buy", 10.0, "CEO", 2.0, 20.0, 10.0, None, None),
            ("BBB", "2026-12-05", "Bob", "Sale", 5.0, "CFO", 3.0, 15.0, 5.0, None, None),
            ("CCC", "2026-11-01", "Cy", "Buy", 1.0, "Dir", 1.0, 1.0, 1.0, None, None)])
        assert [r["ticker"] for r in stores.insider_trades_since("finviz", "2026-11-15")] == ["BBB", "AAA"]
        assert stores.insider_trades_since("other", "2026-01-01") == []

    def test_the_market_wide_lists_follow_the_calendar_into_insider_transactions(self, monkeypatch, insider_on, captured_clock):
        fake = serve(monkeypatch, page("insider_latest.html"), page("insider_latest.html"), page("insider_latest.html"), page("insider_latest.html"))
        counts = collector.run_collector([])
        assert len(fake.calls) == 4 and all("/insidertrading" in c["url"] for c in fake.calls)
        stored = feed_rows()
        assert [(r["ticker"], r["txn_type"]) for r in stored] == [("API", "Buy"), ("API", "Buy"), ("DAL", "Sale")]
        assert counts["insider_feed_rows"] == 3 and counts["insider_feed_new"] == 3 and counts["insider_feed_failed"] == 0
        assert "finviz market-wide insider trades: 3 read (3 new)" in collector.summary(counts)
        assert not collector.trouble(counts)

    def test_a_second_run_stores_no_new_rows(self, monkeypatch, insider_on, captured_clock):
        serve(monkeypatch, *[page("insider_latest.html")] * 8)
        collector.run_collector([])
        counts = collector.run_collector([])
        assert counts["insider_feed_new"] == 0 and len(feed_rows()) == 3

    def test_a_trade_on_the_quote_page_and_in_the_feed_is_one_row(self, monkeypatch, local_data, insider_on, captured_clock):
        serve(monkeypatch, page("AAPL.html"))
        collector.collect_ticker("AAPL", collector._empty_counts(), datetime.now(timezone.utc))
        def same_trade():
            return [r for r in rows("insider_transactions") if r["insider"] == "Newstead Jennifer" and r["trade_date"] == "2026-12-01" and r["txn_type"] == "Sale"]
        assert len(same_trade()) == 1
        monkeypatch.setattr(collector, "load_config", lambda: {"FINVIZ_INSIDER_FEED": {**FEED_ON["FINVIZ_INSIDER_FEED"], "BUY": False}})
        serve(monkeypatch, SAME_TRADE_AS_AAPL_PAGE, SAME_TRADE_AS_AAPL_PAGE)
        counts = collector._empty_counts()
        collector._collect_insider_feed(counts)
        assert counts["insider_feed_rows"] == 1 and counts["insider_feed_new"] == 0
        assert len(same_trade()) == 1

    def test_finviz_off_fetches_nothing(self, monkeypatch, insider_on):
        monkeypatch.setattr(finviz, "load_config", lambda: {"DATA_SOURCES": {"finviz": {**LIMITS, "enabled": False}}})
        fake = serve(monkeypatch)
        counts = collector._empty_counts()
        collector._collect_insider_feed(counts)
        assert fake.calls == [] and counts["insider_feed_rows"] is None and feed_rows() == []

    def test_every_switch_off_fetches_nothing(self, monkeypatch, insider_on):
        monkeypatch.setattr(collector, "load_config", lambda: FEED_OFF)
        fake = serve(monkeypatch)
        counts = collector._empty_counts()
        collector._collect_insider_feed(counts)
        assert fake.calls == [] and counts["insider_feed_rows"] is None
        assert "market-wide insider" not in collector.summary({**counts, "ran": True, "finviz_off": None, "lsedata_off": "off"})

    def test_a_failed_list_is_trouble_and_leaves_the_stored_rows_untouched(self, monkeypatch, insider_on, captured_clock):
        serve(monkeypatch, page("insider_latest.html"), page("insider_latest.html"), page("insider_latest.html"), page("insider_latest.html"))
        collector.run_collector([])
        stored = feed_rows()
        serve(monkeypatch, requests.Timeout("slow"))
        counts = collector.run_collector([])
        assert counts["insider_feed_failed"] == 4 and counts["insider_feed_new"] == 0
        assert collector.trouble(counts) and "4 insider list(s) failed" in collector.summary(counts)
        assert feed_rows() == stored

    def test_the_runner_notifies_the_feed_in_the_summary(self, monkeypatch, insider_on, captured_clock):
        serve(monkeypatch, *[page("insider_latest.html")] * 4)
        sent = []
        with patch("scheduling.scheduler_jobs.chain_after_run"), patch("scheduling.scheduler_jobs.record_job_run"), \
             patch("scheduling.scheduler_jobs.run_child_job", side_effect=lambda name: collector.run_collector([])), \
             patch("scheduling.scheduler_jobs.log_sched_notification", side_effect=lambda t, m: sent.append((t, m))):
            scheduler_jobs.run_data_source_collector_job()
        assert len(feed_rows()) == 3
        assert sent[0][0] == "Success" and "market-wide insider trades: 3 read (3 new)" in sent[0][1]


class TestLseDataPart:
    def test_finviz_off_and_lsedata_on_runs_only_the_lsedata_part(self, monkeypatch, lsedata_on, fresh_lse_symbol):
        monkeypatch.setattr(finviz, "load_config", lambda: {"DATA_SOURCES": {"finviz": {**LIMITS, "enabled": False}}})
        finviz_fake = serve(monkeypatch)
        vendor = serve_lsedata(monkeypatch, earnings_csv(("2020-12-05", "0.3", "0.28", "\\N", "\\N", "2020-12-06 08:00:00"),
                                                         ("2099-03-20", "0.5", "\\N", "\\N", "\\N", "2099-01-01 08:00:00")))
        counts = collector.run_collector(["BP.L"])
        assert finviz_fake.calls == [] and counts["ran"] is True and counts["finviz_off"] == collector._FINVIZ_TEXT["disabled"]
        assert len(vendor.calls) == 1 and "symbol=BP.L" in vendor.calls[0]["url"]
        assert (counts["lsedata_tickers"], counts["lsedata_stored"], counts["lsedata_events"], counts["lsedata_failed"]) == (1, 1, 2, 0)
        assert sorted(r["report_date"] for r in rows("earnings_events", "BP.L")) == ["2020-12-05", "2099-03-20"]
        assert {r["source"] for r in rows("earnings_events", "BP.L")} == {"lsedata"}
        text = collector.summary(counts)
        assert f"finviz skipped ({collector._FINVIZ_TEXT['disabled']})" in text and "LSE Data earnings events for 1 of 1 tickers (2 new reports)" in text
        assert not collector.trouble(counts)

    def test_lsedata_off_makes_no_lsedata_request(self, monkeypatch, local_data):
        serve(monkeypatch, page("AAPL.html"))
        counts = collector.run_collector(["AAPL"])
        assert counts["ran"] is True and counts["lsedata_off"] == collector._LSEDATA_TEXT["disabled"] and counts["lsedata_tickers"] == 0
        assert f"LSE Data skipped ({collector._LSEDATA_TEXT['disabled']})" in collector.summary(counts)

    def test_both_parts_run_and_the_summary_names_each(self, monkeypatch, local_data, lsedata_on, calendar_on, fresh_lse_symbol):
        serve(monkeypatch, page("AAPL.html"), *[page(SCREENER)] * 4)
        body = earnings_csv(("2020-12-05", "0.3", "0.28", "\\N", "\\N", "2020-12-06 08:00:00"))
        serve_lsedata(monkeypatch, body, body)
        counts = collector.run_collector(["AAPL", "BP.L"])
        assert counts["tickers"] == 1 and counts["lsedata_tickers"] == 2
        text = collector.summary(counts)
        assert "1 of 1 finviz pages stored" in text and "LSE Data earnings events for" in text and "finviz earnings calendar" in text

    def test_a_failed_lsedata_call_is_counted_and_is_trouble(self, monkeypatch, lsedata_on, fresh_lse_symbol):
        serve_lsedata(monkeypatch, http_error_lse(500))
        counts = collector.run_collector(["BP.L"])
        assert counts["lsedata_failed"] == 1 and counts["lsedata_stored"] == 0 and collector.trouble(counts)
        assert "1 failed" in collector.summary(counts)

    def test_lsedata_tickers_are_uk_and_us_only(self, monkeypatch):
        monkeypatch.setattr("db.helpers.get_portfolio_watchlist_tickers", lambda: ["AAPL", "BP.L", "^GSPC", "SAP.DE", "GBPUSD=X"])
        assert collector.lsedata_tickers() == ["AAPL", "BP.L"]


class TestBondYields:
    CLOSES = '"date","close"\n"2030-01-09",4.50\n'

    def test_a_full_run_collects_both_series_and_a_tickers_run_does_not(self, monkeypatch, lsedata_on, finviz_off):
        monkeypatch.setattr(collector, "lsedata_tickers", lambda: [])
        vendor = serve_lsedata(monkeypatch, self.CLOSES, self.CLOSES)
        counts = collector.run_collector()
        assert [c["url"].split("symbol=")[1].split("&")[0] for c in vendor.calls] == ["UK10Y", "US10Y"]
        assert (counts["yields_stored"], counts["yields_failed"]) == (2, 0) and not collector.trouble(counts)
        counts = collector.run_collector([])
        assert len(vendor.calls) == 2 and counts["yields_stored"] == 0

    def test_a_failed_series_is_trouble_and_in_the_summary(self, monkeypatch, lsedata_on, finviz_off):
        monkeypatch.setattr(collector, "lsedata_tickers", lambda: [])
        serve_lsedata(monkeypatch, self.CLOSES, http_error_lse(500))
        counts = collector.run_collector()
        assert (counts["yields_stored"], counts["yields_failed"]) == (1, 1) and collector.trouble(counts)
        assert "1 bond yield series failed" in collector.summary(counts)


class TestLseDataSymbolVerification:
    CSV = earnings_csv(("2020-12-05", "0.3", "0.28", "\\N", "\\N", "2020-12-06 08:00:00"))

    def test_a_uk_ticker_without_a_row_is_verified_once_and_the_earnings_export_still_runs(self, monkeypatch, lsedata_on, finviz_off):
        calls = stub_verify(monkeypatch, "verified")
        vendor = serve_lsedata(monkeypatch, self.CSV)
        counts = collector.run_collector(["BP.L"])
        assert calls == ["BP.L"]
        assert (counts["symbols_checked"], counts["symbols_verified"], counts["symbols_failed"]) == (1, 1, 0)
        assert len(vendor.calls) == 1 and counts["lsedata_stored"] == 1 and count("earnings_events") == 1
        assert not collector.trouble(counts)

    def test_a_row_checked_two_days_ago_is_not_checked_again(self, monkeypatch, lsedata_on, finviz_off):
        seed_lse_symbol(days_ago=2)
        calls = stub_verify(monkeypatch)
        serve_lsedata(monkeypatch, self.CSV)
        counts = collector.run_collector(["BP.L"])
        assert calls == [] and counts["symbols_checked"] == 0 and counts["lsedata_stored"] == 1

    def test_a_row_checked_eight_days_ago_is_checked_again(self, monkeypatch, lsedata_on, finviz_off):
        seed_lse_symbol(days_ago=8)
        calls = stub_verify(monkeypatch, "verified")
        serve_lsedata(monkeypatch, self.CSV)
        counts = collector.run_collector(["BP.L"])
        assert calls == ["BP.L"] and counts["symbols_checked"] == 1 and counts["symbols_verified"] == 1

    def test_a_non_verified_status_counts_as_checked_but_not_verified(self, monkeypatch, lsedata_on, finviz_off):
        stub_verify(monkeypatch, "name_mismatch")
        serve_lsedata(monkeypatch, self.CSV)
        counts = collector.run_collector(["BP.L"])
        assert (counts["symbols_checked"], counts["symbols_verified"], counts["symbols_failed"]) == (1, 0, 0)
        assert not collector.trouble(counts)

    def test_a_us_ticker_is_never_verified(self, monkeypatch, lsedata_on, finviz_off):
        calls = stub_verify(monkeypatch)
        serve_lsedata(monkeypatch, self.CSV)
        counts = collector.run_collector(["AAPL"])
        assert calls == [] and counts["symbols_checked"] == 0 and counts["lsedata_tickers"] == 1

    def test_a_failed_verification_is_trouble_and_is_retried_the_next_run(self, monkeypatch, lsedata_on, finviz_off):
        calls = stub_verify(monkeypatch, "failed", "verified")
        serve_lsedata(monkeypatch, self.CSV, self.CSV)
        first = collector.run_collector(["BP.L"])
        assert (first["symbols_checked"], first["symbols_verified"], first["symbols_failed"]) == (1, 0, 1)
        assert collector.trouble(first) and store.get_symbol("BP.L", "lsedata") is None
        assert "1 lookups failed" in collector.summary(first)
        second = collector.run_collector(["BP.L"])
        assert calls == ["BP.L", "BP.L"] and second["symbols_verified"] == 1 and not collector.trouble(second)

    def test_lsedata_becoming_unavailable_stops_before_the_earnings_part(self, monkeypatch, lsedata_on, finviz_off):
        def switch_off():
            monkeypatch.setattr(lsedata, "load_config", lambda: {"DATA_SOURCES": {"lsedata": {**LSE_LIMITS, "enabled": False}}})

        calls = stub_verify(monkeypatch, "verified", after=switch_off)
        vendor = serve_lsedata(monkeypatch)
        counts = collector.run_collector(["BP.L", "SHEL.L"])
        assert calls == ["BP.L"] and counts["symbols_checked"] == 1
        assert counts["lsedata_stopped"] == collector._LSEDATA_TEXT["disabled"]
        assert counts["lsedata_tickers"] == 0 and vendor.calls == [] and count("earnings_events") == 0
        assert collector.trouble(counts)

    def test_lsedata_off_verifies_nothing(self, monkeypatch, local_data):
        calls = stub_verify(monkeypatch)
        serve(monkeypatch, page("AAPL.html"))
        counts = collector.run_collector(["AAPL", "BP.L"])
        assert calls == [] and counts["symbols_checked"] == 0 and counts["lsedata_off"] == collector._LSEDATA_TEXT["disabled"]

    def test_the_summary_names_the_checked_symbols_only_when_some_were_checked(self):
        counts = collector._empty_counts() | {"ran": True, "finviz_off": "off", "lsedata_tickers": 2, "lsedata_stored": 2}
        assert "LSE Data symbols" not in collector.summary(counts)
        counts |= {"symbols_checked": 3, "symbols_verified": 2}
        text = collector.summary(counts)
        assert "LSE Data symbols checked for 3 UK tickers (2 verified), LSE Data earnings events for 2 of 2 tickers" in text
        counts["symbols_failed"] = 1
        assert "LSE Data symbols checked for 3 UK tickers (2 verified, 1 lookups failed), " in collector.summary(counts)


class TestSchedulingFlag:
    @pytest.mark.parametrize("finviz_on, lsedata_on, expected", [(True, False, True), (False, True, True), (True, True, True), (False, False, False)])
    def test_scheduled_while_either_source_is_on(self, finviz_on, lsedata_on, expected):
        config = {"SCHEDULING": {"DATA_SOURCE_COLLECTOR": {"ENABLED": True}},
                  "DATA_SOURCES": {"finviz": {"enabled": finviz_on}, "lsedata": {"enabled": lsedata_on}}}
        assert data_source_collector_scheduled(config) is expected

    def test_never_scheduled_while_the_collector_is_off(self):
        config = {"SCHEDULING": {"DATA_SOURCE_COLLECTOR": {"ENABLED": False}}, "DATA_SOURCES": {"lsedata": {"enabled": True}}}
        assert data_source_collector_scheduled(config) is False


class TestAnnualStatements:
    """The LSE Data part ends with the due annual statements; a company Yahoo has none for is scored from them at once."""

    @pytest.fixture
    def collected(self, monkeypatch, lsedata_on, finviz_off):
        from universe import forensic_engine

        scored, answers = [], {"AAPL": 10, "BP.L": 10, "ZZFUND": 10, "ZZFAIL": None, "ZZEMPTY": 0}
        monkeypatch.setattr(earnings, "collect_lsedata_earnings", lambda ticker, now: 0)
        monkeypatch.setattr(collector, "symbol_check_due", lambda ticker, now: False)
        monkeypatch.setattr(statements, "collection_due", lambda ticker, now: ticker != "ZZFRESH")
        monkeypatch.setattr(statements, "collect", lambda ticker, now: answers[ticker])
        monkeypatch.setattr(forensic_engine, "non_equity_tickers", lambda: {"ZZFUND"})
        monkeypatch.setattr(forensic_engine, "has_yahoo_statements", lambda ticker: ticker == "AAPL")
        monkeypatch.setattr(forensic_engine, "score_ticker", lambda ticker, stamp: scored.append(ticker))
        return scored

    def test_due_companies_are_stored_and_only_those_without_yahoo_statements_are_scored(self, collected):
        counts = collector.run_collector(["AAPL", "BP.L", "ZZFUND", "ZZFRESH", "ZZFAIL", "ZZEMPTY"])
        assert (counts["statements_stored"], counts["statements_failed"]) == (3, 1) and collected == ["BP.L"]
        assert collector.trouble(counts) and "annual statements for 3 tickers (1 failed)" in collector.summary(counts)

    def test_a_scoring_failure_does_not_stop_the_collector(self, collected, monkeypatch):
        from universe import forensic_engine

        monkeypatch.setattr(forensic_engine, "score_ticker", lambda ticker, stamp: 1 / 0)
        assert collector.run_collector(["BP.L", "ZZEMPTY"])["statements_stored"] == 2


def test_dividends_are_collected_for_verified_uk_tickers_and_a_failure_is_trouble(monkeypatch):
    monkeypatch.setattr(dividends, "collectable", lambda ticker: ticker.endswith(".L"))
    monkeypatch.setattr(collector, "_lsedata_unavailable", lambda: None)
    monkeypatch.setattr(dividends, "collect", lambda ticker: None if ticker == "BBB.L" else 3)
    counts = {**collector._empty_counts(), "ran": True, "lsedata_tickers": 3, "lsedata_stored": 3}
    collector._collect_dividends(["AAA", "AAA.L", "BBB.L"], counts)
    assert (counts["dividends_stored"], counts["dividends_failed"]) == (1, 1)
    assert collector.trouble(counts) and "dividends for 1 UK tickers (1 failed)" in collector.summary(counts)


def test_analyst_estimates_are_collected_for_every_portfolio_and_watchlist_share(monkeypatch):
    monkeypatch.setattr(collector, "_collect_analyst_estimates", REAL_ANALYST_ESTIMATES)
    monkeypatch.setattr(collector, "_portfolio_watchlist", lambda markets: [t for t in ("AAA", "BBB.L", "CCC.PA", "FUND") if market_of_test(t) in markets])
    monkeypatch.setattr(collector, "collector_tickers", lambda: [])
    monkeypatch.setattr("db.helpers.filter_equity_tickers", lambda tickers: [t for t in tickers if t != "FUND"])
    asked = []

    def refresh(ticker, **params):
        asked.append((ticker, params))
        if ticker == "CCC.PA":
            raise ValueError("odd answer")
        return True if ticker == "AAA" else None

    monkeypatch.setattr(collector.analyst, "refresh_estimates", refresh)
    counts = collector.run_collector()
    assert asked == [(t, {"retry_rate_limit": True}) for t in ("AAA", "BBB.L", "CCC.PA")]
    assert (counts["estimates_stored"], counts["estimates_failed"]) == (1, 2)
    assert "Yahoo analyst estimates for 1 tickers (2 without an answer)" in collector.summary(counts)


@pytest.mark.parametrize("stored, failed, expected", [(0, 3, True), (5, 1, False), (0, 0, False)])
def test_only_a_run_without_any_analyst_estimates_is_trouble(stored, failed, expected):
    counts = {**collector._empty_counts(), "estimates_stored": stored, "estimates_failed": failed}
    assert collector.trouble(counts) is expected


def market_of_test(ticker):
    from data_sources.registry import market_of
    return market_of(ticker)
