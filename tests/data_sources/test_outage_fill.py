"""US daily prices during a declared Yahoo outage: the extra finviz pages, what they feed, what stays blank, and the catch-up afterwards."""
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from constants import OUTAGE_FILL_BATCH
from data_sources import bar_fills, collector, outage, outage_fill
from db import data_source_stores as stores
from db import data_sources as store
from db.database import get_connection
from time_engine import exchange_sessions, first_missing_session

pytestmark = pytest.mark.restore_tables("alert_state", "data_source_outages", "daily_bar_fills", "quant_signals", "stock_signals", "fundamentals_snapshots", "insider_transactions", "market_universe", "system_notifications")
OPEN = {"source": "yahoo", "started_at": "2026-12-07 21:00:00"}
SETTLED = timedelta(minutes=15)


def run_sql(sql, rows):
    conn = get_connection()
    try:
        conn.executemany(sql, rows)
        conn.commit()
    finally:
        conn.close()


def query(sql, params=()):
    conn = get_connection()
    try:
        return [tuple(r) for r in conn.execute(sql, params)]
    finally:
        conn.close()


@pytest.fixture
def outage_open(monkeypatch):
    monkeypatch.setattr(outage, "current", lambda: dict(OPEN))


@pytest.fixture
def extra(monkeypatch):
    """collect() with the page fetch, the fill and the scoring stood in; every page is stored and filled."""
    seen = SimpleNamespace(pages=[], scored=[], events=set(), unavailable=lambda: None, tickers=[f"ZZ{i}" for i in range(OUTAGE_FILL_BATCH + 5)])
    monkeypatch.setattr(outage_fill, "extra_tickers", lambda done: [t for t in seen.tickers if t not in done])
    monkeypatch.setattr(outage_fill, "score", lambda tickers: seen.scored.append(list(tickers)))
    monkeypatch.setattr(store, "redirected_symbols", lambda source, tickers: {})
    monkeypatch.setattr(collector, "finviz_unavailable", lambda: seen.unavailable())
    monkeypatch.setattr(collector, "skip_reason", lambda ticker, redirected, now: None)

    def page(ticker, counts, now, events=True):
        seen.pages.append(ticker)
        seen.events.add(events)
        counts["stored"] += 1
        return SimpleNamespace(ticker=ticker)

    def fill(page, counts):
        counts["bar_tickers_filled"] += 1
        return 1

    monkeypatch.setattr(collector, "collect_ticker", page)
    monkeypatch.setattr(collector, "fill_from_page", fill)
    return seen


class TestExtraPages:
    def test_no_outage_means_no_extra_page(self, extra, monkeypatch):
        monkeypatch.setattr(outage, "current", lambda: None)
        counts = collector.empty_counts()
        outage_fill.collect(set(), counts)
        assert extra.pages == [] and extra.scored == [] and counts == collector.empty_counts()

    def test_every_share_is_asked_once_without_events_and_scored_in_batches(self, extra, outage_open):
        counts = collector.empty_counts()
        outage_fill.collect({"ZZ0"}, counts)
        assert extra.pages == extra.tickers[1:] and extra.events == {False}
        assert [t for batch in extra.scored for t in batch] == extra.pages and len(extra.scored[0]) == OUTAGE_FILL_BATCH
        assert (counts["outage_tickers"], counts["outage_pages"], counts["outage_filled"]) == (len(extra.pages),) * 3
        assert counts["stored"] == 0 and counts["bar_tickers_filled"] == 0

    def test_a_refusal_stops_the_run_and_what_was_filled_is_still_scored(self, extra, outage_open):
        extra.unavailable = lambda: "finviz is cooling down" if len(extra.pages) == 3 else None
        counts = collector.empty_counts()
        outage_fill.collect(set(), counts)
        assert extra.pages == extra.tickers[:3] and extra.scored == [extra.tickers[:3]] and counts["outage_stopped"] == "finviz is cooling down"

    def test_it_stops_when_yahoo_is_back(self, extra, monkeypatch):
        monkeypatch.setattr(outage, "current", lambda: None if len(extra.pages) == 2 else dict(OPEN))
        counts = collector.empty_counts()
        outage_fill.collect(set(), counts)
        assert len(extra.pages) == 2 and "back" in counts["outage_stopped"]

    def test_index_members_come_first_then_the_most_traded(self, monkeypatch):
        monkeypatch.setattr("db.helpers.get_stock_signal_tickers", lambda: ["SMALL", "BIG", "MEMBA", "MEMBB", "HELD", "ZZ.L", "NOVOL", "SPY"])
        monkeypatch.setattr("db.helpers.get_index_member_tickers", lambda: {"MEMBA", "MEMBB"})
        monkeypatch.setattr("db.helpers.average_value_traded", lambda tickers: {t: v for t, v in {"SMALL": 1.0, "BIG": 9.0, "MEMBA": 2.0, "MEMBB": 3.0, "HELD": 99.0}.items() if t in tickers})
        assert outage_fill.extra_tickers({"HELD"}) == ["MEMBB", "MEMBA", "BIG", "SMALL"]
        monkeypatch.setattr(outage_fill, "OUTAGE_FILL_MAX_PAGES", 3)
        assert outage_fill.extra_tickers({"HELD"}) == ["MEMBB", "MEMBA", "BIG"]


class TestStoredPage:
    NOW = datetime.now(timezone.utc)

    def test_a_page_without_its_events_counts_for_fundamentals_only(self):
        stamp = store.utc_stamp(self.NOW)
        run_sql("INSERT INTO fundamentals_snapshots (ticker, source, as_of_date, payload_json, payload_hash, fetched_at, last_seen_at) VALUES ('ZZPAGE', 'finviz', ?, '{}', 'h', ?, ?)", [(stamp[:10], stamp, stamp)])
        since = store.utc_stamp(self.NOW - timedelta(days=1))
        assert stores.page_seen_since("ZZPAGE", "finviz", since, events=False) and not stores.page_seen_since("ZZPAGE", "finviz", since)


    def test_the_first_page_with_events_sets_the_start_of_the_insider_history(self):
        row = ("2026-12-01", "ZZ PERSON", "Buy", 10.0, "CEO", 1.0, 10.0, 10.0, None, None)
        run_sql("DELETE FROM insider_transactions WHERE ticker = ?", [("ZZFIRST",)])
        stores.save_page("ZZFIRST", "finviz", "2026-12-08", "2026-12-08 23:00:00", {"P/E": 10.0}, [], [], [], events_stored=False)
        stores.save_page("ZZFIRST", "finviz", "2026-12-10", "2026-12-10 23:00:00", {"P/E": 10.0}, [], [row], [])
        assert query("SELECT fetched_at, events_seen_at FROM fundamentals_snapshots WHERE ticker = 'ZZFIRST'") == [("2026-12-10 23:00:00", "2026-12-10 23:00:00")]
        assert stores.late_insider_trades("ZZFIRST", "finviz", "2026-12-09", "2026-11-01", first_page_only=True) == []


class TestScore:
    def test_a_filled_ticker_gets_its_row_and_its_score_and_a_bad_one_stops_nobody(self, monkeypatch):
        scanned, analysed = [], []

        def scan(cursor, ticker, spy, read_only):
            if ticker == "ZZBAD":
                raise ValueError("bad file")
            scanned.append((ticker, read_only))

        monkeypatch.setattr("ml.ml_backfill_engine.download_spy_benchmark", lambda: None)
        monkeypatch.setattr("quant.quant_engine.scan_ticker", scan)
        monkeypatch.setattr("quant.quant_signals.QuantEngine.analyze_ticker", lambda self, ticker: analysed.append(ticker))
        outage_fill.score(["ZZBAD", "ZZGOOD"])
        assert scanned == [("ZZGOOD", True)] and analysed == ["ZZGOOD"]


class TestFirstMissingSession:
    @pytest.mark.parametrize("last, through, expected", [
        (date(2026, 12, 8), date(2026, 12, 8), None),
        (date(2026, 12, 8), date(2026, 12, 10), date(2026, 12, 9)),
        (date(2026, 12, 11), date(2026, 12, 13), None),
        (date(2026, 12, 24), date(2026, 12, 25), None),
    ], ids=["same day", "two behind", "weekend", "New York holiday"])
    def test_only_sessions_count(self, last, through, expected):
        assert first_missing_session("NYSE", last, through, SETTLED) == expected


def ohlcv(days, seed=1):
    close = 100 * np.exp(np.cumsum(np.random.default_rng(seed).normal(0.0003, 0.01, len(days))))
    return pd.DataFrame({"Open": close, "High": close * 1.01, "Low": close * 0.99, "Close": close, "Volume": 1_000_000.0}, index=pd.DatetimeIndex(days, name="Date"))


SESSIONS = [pd.Timestamp(d) for d in exchange_sessions("NYSE", date(2025, 6, 2), date(2026, 12, 11))]


def spy_until(missing):
    from ml.ml_backfill_engine import spy_benchmark_frame
    return spy_benchmark_frame(ohlcv(SESSIONS[:len(SESSIONS) - missing], seed=2))


class TestRelativeStrength:
    COLUMNS = ["rel_strength_5d", "rel_strength_20d"]

    def frame(self, missing):
        from quant.indicators import compute_quant_indicator_frame
        return compute_quant_indicator_frame(ohlcv(SESSIONS), spy_until(missing))[self.COLUMNS]

    def test_in_an_outage_the_days_spy_lacks_are_blank_and_the_others_unchanged(self, outage_open):
        late, whole = self.frame(3), self.frame(0)
        assert late.iloc[-3:].isna().all().all()
        pd.testing.assert_frame_equal(late.iloc[:-3], whole.iloc[:-3])

    def test_outside_an_outage_a_late_spy_blanks_nothing(self, monkeypatch):
        monkeypatch.setattr(outage, "current", lambda: None)
        assert self.frame(1).iloc[-1].notna().all()


@pytest.fixture
def histories(monkeypatch):
    """Stored price files of SPY and ZZFILL, and the SPY benchmark made from the same sessions."""
    from ml import ml_backfill_engine as engine
    state = SimpleNamespace(engine=engine, spy_missing=0)
    monkeypatch.setattr(engine, "download_spy_benchmark", lambda: spy_until(state.spy_missing))
    monkeypatch.setattr(engine, "load_or_fetch_daily_history", lambda ticker, **kw: ohlcv(SESSIONS) if ticker == "ZZFILL" else None)
    monkeypatch.setattr(engine, "get_stock_signal_tickers", lambda: ["ZZFILL", "ZZNOFILE"])
    monkeypatch.setattr("macro.regime_engine.recompute_us_regimes", lambda since, through: 0)
    monkeypatch.setattr(engine, "RELATIVE_STRENGTH_REFILL_DAYS", (datetime.now(timezone.utc).date() - date(2026, 12, 1)).days)
    run_sql("DELETE FROM quant_signals WHERE ticker = ?", [("ZZFILL",)])
    return state


def stored(day):
    return query("SELECT rel_strength_5d, rel_strength_20d FROM quant_signals WHERE ticker = 'ZZFILL' AND date = ?", (day,))


class TestCatchUp:
    LAST = SESSIONS[-1].strftime("%Y-%m-%d")

    def blank_row(self, mom_1m=0.1):
        run_sql("INSERT INTO quant_signals (ticker, date, close_price, mom_1m) VALUES ('ZZFILL', ?, 100.0, ?)", [(self.LAST, mom_1m)])

    def test_a_blank_relative_strength_is_filled_once_spy_has_the_session(self, histories, outage_open):
        from quant.indicators import compute_quant_indicator_frame
        self.blank_row()
        histories.spy_missing = 1
        assert histories.engine.refill_relative_strength() == 0 and stored(self.LAST) == [(None, None)]
        histories.spy_missing = 0
        assert histories.engine.refill_relative_strength() == 1
        expected = compute_quant_indicator_frame(ohlcv(SESSIONS), spy_until(0)).iloc[-1]
        assert stored(self.LAST)[0] == pytest.approx((expected["rel_strength_5d"], expected["rel_strength_20d"]))

    def test_it_waits_for_spy_after_the_outage_too(self, histories, monkeypatch):
        monkeypatch.setattr(outage, "current", lambda: None)
        self.blank_row()
        histories.spy_missing = 1
        monkeypatch.setattr(histories.engine, "load_or_fetch_daily_history", lambda *a, **kw: pytest.fail("no day is ready, so no file is read"))
        assert histories.engine.refill_relative_strength() == 0 and stored(self.LAST) == [(None, None)]

    def test_one_unreadable_ticker_does_not_stop_the_others(self, histories, monkeypatch):
        self.blank_row()
        run_sql("INSERT OR REPLACE INTO quant_signals (ticker, date, close_price, mom_1m) VALUES ('ZZAAA', ?, 1.0, 0.1)", [(self.LAST,)])
        load = histories.engine.load_or_fetch_daily_history
        monkeypatch.setattr(histories.engine, "load_or_fetch_daily_history", lambda ticker, **kw: pd.DataFrame({"Close": [1.0]}) if ticker == "ZZAAA" else load(ticker))
        assert histories.engine.refill_relative_strength() == 1

    def test_a_share_too_young_for_it_is_left_alone(self, histories):
        self.blank_row(mom_1m=None)
        with patch.object(histories.engine, "download_spy_benchmark", side_effect=AssertionError("not needed")):
            assert histories.engine.refill_relative_strength() == 0

    def outage_row(self, ended="2026-12-11 23:00:00"):
        run_sql("DELETE FROM data_source_outages WHERE source = ?", [("yahoo",)])
        run_sql("INSERT INTO data_source_outages (source, started_at, declared_at, ended_at) VALUES ('yahoo', '2026-12-08 21:00:00', '2026-12-09 21:00:00', ?)", [(ended,)])

    def days(self):
        return [d for (d,) in query("SELECT date FROM quant_signals WHERE ticker = 'ZZFILL' ORDER BY date")]

    def test_the_days_of_the_outage_are_added_once(self, histories):
        self.outage_row()
        assert histories.engine.add_missed_days() == 1
        assert self.days() == ["2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11"]
        assert store.outages_missing_signals("yahoo") == [] and histories.engine.add_missed_days() == 0

    def test_they_wait_while_spy_is_behind_and_while_the_outage_is_open(self, histories, monkeypatch):
        self.outage_row()
        histories.spy_missing = 1
        assert histories.engine.add_missed_days() == 0 and self.days() == [] and len(store.outages_missing_signals("yahoo")) == 1
        histories.spy_missing = 0
        self.outage_row(ended=None)
        assert histories.engine.add_missed_days() == 0 and self.days() == []


    @pytest.mark.parametrize("trouble", ["failing", "behind", "unreadable"])
    def test_they_run_again_when_too_many_tickers_failed_or_lack_the_days(self, histories, monkeypatch, trouble):
        self.outage_row()
        monkeypatch.setattr(histories.engine, "YAHOO_OUTAGE_REPAIR_WAIT_DAYS", 100_000)
        with monkeypatch.context() as bad:
            if trouble == "failing":
                bad.setattr(histories.engine, "rebuild_quant_history", lambda *a, **kw: 1 / 0)
            else:
                bad.setattr(histories.engine, "load_or_fetch_daily_history", lambda ticker, **kw: ohlcv(SESSIONS[:-2]) if ticker == "ZZFILL" and trouble == "behind" else None)
            histories.engine.add_missed_days()
            assert len(store.outages_missing_signals("yahoo")) == 1
            bad.setattr(histories.engine, "YAHOO_OUTAGE_REPAIR_WAIT_DAYS", 0)
            histories.engine.add_missed_days()
            assert store.outages_missing_signals("yahoo") == []
        self.outage_row()
        assert histories.engine.add_missed_days() == 1 and self.days()[-1] == self.LAST and store.outages_missing_signals("yahoo") == []

    def test_an_outage_opened_again_meanwhile_is_not_marked_done(self, histories, monkeypatch):
        self.outage_row()
        rebuild = histories.engine.rebuild_quant_history

        def reopening(*args, **kwargs):
            assert store.declare_outage("yahoo", "2026-12-08 21:00:00", "2026-12-12 21:00:00")
            return rebuild(*args, **kwargs)

        monkeypatch.setattr(histories.engine, "rebuild_quant_history", reopening)
        histories.engine.add_missed_days()
        assert query("SELECT ended_at, signals_rebuilt_at FROM data_source_outages WHERE source = 'yahoo'") == [(None, None)]

    def test_a_long_run_keeps_writing_log_lines(self, histories, monkeypatch, caplog):
        self.outage_row()
        monkeypatch.setattr(histories.engine, "_PROGRESS_EVERY", 1)
        with caplog.at_level("INFO", logger=histories.engine.logger.name):
            histories.engine.add_missed_days()
        assert "Days of the Yahoo outage: 3 of 3 ticker(s) done." in caplog.text


class TestMarketLeader:
    def tags(self, monkeypatch):
        from quant.quant_signals import QuantEngine
        rising = pd.DataFrame({c: np.linspace(50.0, 200.0, len(SESSIONS)) for c in ("Open", "High", "Low", "Close")} | {"Volume": 1_000_000.0}, index=pd.DatetimeIndex(SESSIONS))
        flat = rising.iloc[:-5].assign(Close=100.0)
        engine = QuantEngine()
        monkeypatch.setattr(engine, "load_parquet", lambda name: {"ZZLEAD": rising, "SP500_BASELINE": flat}.get(name))
        monkeypatch.setattr(engine, "load_fundamentals", lambda ticker: {"currency": "USD", "quoteType": "EQUITY"})
        saved = {}
        monkeypatch.setattr(engine, "save_to_db", lambda *args, **kwargs: saved.update(tags=args[-1]))
        monkeypatch.setattr("quant.quant_signals.log_score_event", lambda *a: None)
        monkeypatch.setattr("quant.quant_signals.NO_NEW_PRICE_MAX_SESSIONS", 100_000)
        engine.analyze_ticker("ZZLEAD")
        return saved["tags"]

    def test_only_an_outage_withholds_it_when_the_index_stopped(self, monkeypatch):
        monkeypatch.setattr(outage, "current", lambda: None)
        assert "Market Leader" in self.tags(monkeypatch)
        monkeypatch.setattr(outage, "current", lambda: dict(OPEN))
        assert "Market Leader" not in self.tags(monkeypatch)


class TestMlScores:
    def frame(self):
        return pd.DataFrame({"ticker": ["ZZA", "ZZB", "ZZC", "ZZD.L", "ZZA"], "date": ["2026-12-09"] * 4 + ["2026-12-08"]})

    def kept(self, monkeypatch, *filled):
        from ml import ml_inference_engine as engine
        monkeypatch.setattr(engine, "_window_start", lambda: "2026-12-01")
        run_sql("DELETE FROM daily_bar_fills WHERE bar_date >= ?", [("2026-12-01",)])
        bar = lambda day: [bar_fills.FilledBar(day, 1.0, 1.0, 1.0, None)]
        for ticker in filled:
            bar_fills.record(ticker, "finviz", bar("2026-12-09"), 1_700_000_000.0)
        conn = get_connection()
        try:
            return list(engine._without_filled_dates(conn, self.frame()).itertuples(index=False, name=None))
        finally:
            conn.close()

    def test_a_date_made_mostly_of_fills_is_left_out_for_that_exchange_only(self, monkeypatch):
        assert self.kept(monkeypatch, "ZZA", "ZZB") == [("ZZD.L", "2026-12-09"), ("ZZA", "2026-12-08")]

    def test_a_few_fills_change_nothing(self, monkeypatch):
        assert len(self.kept(monkeypatch, "ZZA")) == 5

    def test_the_messages_name_the_outage(self, outage_open):
        from scheduling import scheduler_jobs
        with patch.object(scheduler_jobs, "log_sched_notification") as note:
            scheduler_jobs.notify_nothing_scored(["ZZA"])
        assert note.call_args.args[0] == "Warning" and "Yahoo Finance has not answered since" in note.call_args.args[1]


class TestLimitedList:
    @pytest.fixture
    def dates(self, monkeypatch):
        from markets import price_age
        monkeypatch.setattr(price_age, "due_close_epoch", lambda exchange: datetime(2026, 12, 9, 21, tzinfo=timezone.utc).timestamp())
        state = {"NYSE": ["2026-12-09", "2026-12-08", "2026-12-08"], "LSE": ["2026-12-01"]}
        monkeypatch.setattr(price_age, "newest_quant_dates_by_exchange", lambda: state)
        return state

    def test_it_counts_the_us_shares_with_the_last_session(self, dates, outage_open):
        from markets.price_age import limited_us_list
        assert limited_us_list().startswith("Limited US list: 1 of 3 US shares have prices from the last session")
        dates["NYSE"] = ["2026-12-09"] * 3
        assert limited_us_list() is None

    def test_it_says_nothing_outside_an_outage(self, dates, monkeypatch):
        from markets.price_age import limited_us_list
        monkeypatch.setattr(outage, "current", lambda: None)
        assert limited_us_list() is None

    def test_the_page_strip_carries_it(self, client, dates, outage_open):
        assert "Limited US list: 1 of 3" in client.get("/api/freshness").json()["outage"]["text"]

    def test_a_sector_average_never_mixes_sessions(self, monkeypatch):
        from reports.reports_engine import get_sector_trends
        today = datetime.now(timezone.utc).date()
        days = [(today - timedelta(days=n)).isoformat() for n in (1, 2)]
        for table in ("quant_signals", "market_universe"):
            run_sql(f"DELETE FROM {table} WHERE ticker LIKE ?", [("ZZSEC%",)])
        run_sql("INSERT INTO market_universe (ticker, sector, exchange) VALUES (?, 'ZZ Sector', 'ZZX')", [("ZZSEC1",), ("ZZSEC2",)])
        run_sql("INSERT INTO quant_signals (ticker, date, close_price, rsi_14) VALUES (?, ?, 10.0, ?)", [("ZZSEC1", days[0], 70.0), ("ZZSEC2", days[1], 30.0)])
        found = lambda: [(r["total_stocks"], r["avg_rsi"]) for r in get_sector_trends() if r["sector"] == "ZZ Sector"]
        monkeypatch.setattr(outage, "current", lambda: None)
        assert found() == [(2, 50.0)]
        monkeypatch.setattr(outage, "current", lambda: dict(OPEN))
        assert found() == [(1, 70.0)]
