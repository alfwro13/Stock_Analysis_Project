"""Data Source Health: one warning per problem episode, closed by the source's next success, never by a day rollover."""
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from constants import FINVIZ_SYMBOL_REDIRECTS_AS_LAYOUT
from data_sources import finviz, health, lsedata
from data_sources import gate as gate_module
from data_sources.gate import ProviderGate
from data_sources.registry import ADAPTERS
from db import data_sources as store
from db.database import get_connection
from notifications.notification_engine import clear_job_source, current_job_source, set_job_source
from tests.data_sources import test_finviz as tf
from tests.data_sources import test_lsedata as tl

pytestmark = pytest.mark.restore_tables(
    "alert_state", "data_source_state", "data_source_call_stats", "data_source_call_log", "system_notifications", "data_source_symbols")

KEY = "sentinel-key-77c1d0e9"


@pytest.fixture
def notes(monkeypatch):
    sent = []
    monkeypatch.setattr("notifications.notification_engine.notify", lambda source, level, text, *a, **kw: sent.append((source, level, text)))
    return sent


def alert_rows():
    conn = get_connection()
    try:
        return sorted(r["ticker"] for r in conn.execute("SELECT ticker FROM alert_state WHERE engine = 'data_source_health'").fetchall())
    finally:
        conn.close()


@pytest.fixture
def finviz_env(monkeypatch):
    fresh = ProviderGate("finviz", cooldown_seconds=120, persist_cooldown=False)
    monkeypatch.setattr(fresh, "pace", lambda interval=None: None)
    monkeypatch.setattr(finviz, "GATE", fresh)
    monkeypatch.setattr(finviz, "load_config", lambda: {"DATA_SOURCES": {"finviz": dict(tf.LIMITS)}})
    monkeypatch.setattr(finviz.time, "time", lambda: tf.CAPTURED_AT)
    yield
    gate_module.flush()


@pytest.fixture
def lse_env(monkeypatch):
    monkeypatch.setattr(lsedata, "GATE", ProviderGate("lsedata", cooldown_seconds=60, persist_cooldown=False))
    monkeypatch.setattr(lsedata, "_auth_refused", False)
    monkeypatch.setenv("LSE_DATA_API_KEY", KEY)
    monkeypatch.setattr(lsedata, "load_config", lambda: {"DATA_SOURCES": {"lsedata": dict(tl.LIMITS)}})
    yield
    gate_module.flush()


class TestReport:
    def test_fires_once_per_source_and_kind(self, notes):
        for _ in range(3):
            health.report("finviz", health.COOLDOWN, "paused")
        assert notes == [("data_source_health", "Warning", "paused")]
        assert alert_rows() == ["finviz:cooldown"]

    def test_a_restart_with_the_row_present_does_not_fire_again(self, notes, monkeypatch):
        health.report("finviz", health.COOLDOWN, "paused")
        monkeypatch.setattr(health, "_open", None)
        health.report("finviz", health.COOLDOWN, "paused")
        assert len(notes) == 1

    def test_another_process_with_a_stale_open_set_is_stopped_by_the_row(self, notes, monkeypatch):
        store.latch_health_alert("data_source_health", "finviz", "cooldown", "2026-12-10 05:00:00")
        monkeypatch.setattr(health, "_open", set())
        health.report("finviz", health.COOLDOWN, "paused")
        assert notes == []

    def test_the_first_read_does_not_hold_the_lock_and_is_repeated_after_a_failure(self, notes, monkeypatch):
        store.latch_health_alert("data_source_health", "finviz", "cooldown", "2026-12-10 05:00:00")
        read = store.health_alerts
        locked = []

        def failing(source):
            locked.append(health._lock.locked())
            raise RuntimeError("database is locked")

        monkeypatch.setattr(store, "health_alerts", failing)
        health.recovered("finviz")
        assert (locked, notes, alert_rows()) == ([False], [], ["finviz:cooldown"])
        monkeypatch.setattr(store, "health_alerts", read)
        health.recovered("finviz")
        assert [level for _, level, _ in notes] == ["Info"]
        assert alert_rows() == []

    def test_a_different_kind_or_source_fires_separately(self, notes):
        health.report("finviz", health.COOLDOWN, "a")
        health.report("finviz", health.LAYOUT, "b")
        health.report("lsedata", health.COOLDOWN, "c")
        assert [n[2] for n in notes] == ["a", "b", "c"]
        assert alert_rows() == ["finviz:cooldown", "finviz:layout", "lsedata:cooldown"]

    def test_recovered_closes_the_episode_and_the_next_report_fires(self, notes):
        health.report("finviz", health.COOLDOWN, "first")
        health.recovered("finviz")
        assert alert_rows() == []
        health.report("finviz", health.COOLDOWN, "second")
        assert [n[1:] for n in notes] == [("Warning", "first"), ("Info", "Finviz is answering normally again."), ("Warning", "second")]

    def test_recovered_can_close_without_a_notice_and_says_nothing_when_nothing_is_open(self, notes):
        health.recovered("finviz", stored=True)
        health.report("finviz", health.KEY_REFUSED, "refused")
        health.recovered("finviz", (health.KEY_REFUSED,), notice=False)
        assert [n[2] for n in notes] == ["refused"] and alert_rows() == []

    def test_recovered_leaves_other_sources_and_the_layout_episode(self, notes):
        health.report("finviz", health.COOLDOWN, "a")
        health.report("finviz", health.LAYOUT, "b")
        health.report("lsedata", health.COOLDOWN, "c")
        health.recovered("finviz")
        assert alert_rows() == ["finviz:layout", "lsedata:cooldown"]

    def test_a_day_rollover_does_not_fire_again(self, notes, monkeypatch):
        health.report("finviz", health.COOLDOWN, "paused")
        conn = get_connection()
        try:
            conn.execute("UPDATE alert_state SET state_date = '2020-01-01', last_fired_utc = '2020-01-01 00:00:00' WHERE engine = 'data_source_health'")
            conn.commit()
        finally:
            conn.close()
        monkeypatch.setattr(health, "_open", None)
        health.report("finviz", health.COOLDOWN, "paused")
        assert len(notes) == 1

    def test_a_store_failure_neither_raises_nor_notifies(self, notes, monkeypatch):
        def boom(*args, **kwargs):
            raise RuntimeError("db down")
        monkeypatch.setattr(store, "latch_health_alert", boom)
        health.report("finviz", health.COOLDOWN, "paused")
        assert notes == []

    def test_the_warning_reaches_the_notification_log_as_a_data_source_health_warning(self):
        health.report("finviz", health.COOLDOWN, "finviz paused for a test")
        conn = get_connection()
        try:
            rows = conn.execute("SELECT * FROM system_notifications WHERE message_text LIKE '%finviz paused for a test%'").fetchall()
        finally:
            conn.close()
        assert len(rows) == 1


class TestParseFailures:
    def test_fires_only_at_the_third_consecutive_failure(self, notes):
        health.parse_failed("finviz", "finviz")
        health.parse_failed("finviz", "finviz")
        assert notes == []
        health.parse_failed("finviz", "finviz")
        assert len(notes) == 1 and "3 times in a row" in notes[0][2]
        assert alert_rows() == ["finviz:layout"]
        health.parse_failed("finviz", "finviz")
        assert len(notes) == 1

    def test_a_success_resets_the_counter_and_closes_layout(self, notes):
        health.parse_failed("finviz", "finviz")
        health.parse_failed("finviz", "finviz")
        health.parse_ok("finviz")
        health.parse_failed("finviz", "finviz")
        health.parse_failed("finviz", "finviz")
        assert notes == []
        health.parse_failed("finviz", "finviz")
        assert alert_rows() == ["finviz:layout"]
        health.parse_ok("finviz")
        assert alert_rows() == []

    def test_counters_are_per_source(self, notes):
        for source in ("finviz", "lsedata"):
            health.parse_failed(source, source)
            health.parse_failed(source, source)
        assert notes == []


class TestGateRecovery:
    def test_an_ok_call_closes_cooldown_and_key_refused_but_not_layout(self, notes):
        for kind in (health.COOLDOWN, health.KEY_REFUSED, health.LAYOUT):
            health.report("x", kind, kind)
        ProviderGate("x", cooldown_seconds=60, persist_cooldown=False).record_call("ipv4", "ok")
        gate_module.flush()
        assert alert_rows() == ["x:layout"]

    @pytest.mark.parametrize("status", ["failed", "rate_limited"])
    def test_a_failed_call_closes_nothing(self, notes, status):
        health.report("x", health.COOLDOWN, "c")
        ProviderGate("x", cooldown_seconds=60, persist_cooldown=False).record_call("ipv4", status)
        gate_module.flush()
        assert alert_rows() == ["x:cooldown"]

    def test_yahoo_rate_limits_and_a_single_failure_report_nothing(self, live_provider_health, notes):
        yahoo = ProviderGate("yahoo", cooldown_seconds=60, persist_cooldown=False)
        yahoo.record_call("ipv4", "ok")
        for _ in range(3):
            yahoo.record_call("ipv4", "rate_limited")
        yahoo.record_call("ipv4", "failed")
        gate_module.flush()
        assert store.get_state("yahoo")["consecutive_failures"] == 1
        assert alert_rows() == [] and notes == []

    def test_the_yahoo_transport_has_no_health_calls(self):
        from pathlib import Path
        import data_sources.yahoo_transport as yt
        assert "health" not in Path(yt.__file__).read_text(encoding="utf-8")


class TestFinviz:
    def test_a_block_reports_a_cooldown(self, notes, finviz_env, monkeypatch):
        tf.serve(monkeypatch, tf.http_error(429, {"retry-after": "30"}))
        assert finviz.quote_page("AAPL") is None
        assert [(n[0], n[1]) for n in notes] == [("data_source_health", "Warning")]
        assert "HTTP 429" in notes[0][2] and "30 s" in notes[0][2]
        assert alert_rows() == ["finviz:cooldown"]

    def test_a_cloudflare_block_page_has_no_status_in_the_text(self, notes, finviz_env, monkeypatch):
        tf.serve(monkeypatch, tf.http_error(403, {"cf-mitigated": "challenge"}))
        finviz.quote_page("AAPL")
        assert alert_rows() == ["finviz:cooldown"]

    def test_a_single_redirect_reports_nothing(self, notes, finviz_env, monkeypatch):
        tf.serve(monkeypatch, tf.FetchRedirected("redirect", "https://finviz.com/elsewhere"))
        assert finviz.statements("AAPL") is None
        assert alert_rows() == [] and notes == []

    def test_two_redirects_in_a_row_report_nothing_and_the_third_reports_layout(self, notes, finviz_env, monkeypatch):
        moved = tf.FetchRedirected("redirect", "https://finviz.com/elsewhere")
        tf.serve(monkeypatch, moved, moved)
        finviz.statements("AAPL")
        finviz.statements("AAPL")
        assert alert_rows() == [] and notes == []
        tf.serve(monkeypatch, moved)
        finviz.statements("AAPL")
        assert alert_rows() == ["finviz:layout"]
        assert len(notes) == 1
        assert "redirected 3 requests in a row" in notes[0][2]

    def test_an_answered_request_resets_the_redirect_count(self, notes, finviz_env, monkeypatch):
        moved = tf.FetchRedirected("redirect", "https://finviz.com/elsewhere")
        tf.serve(monkeypatch, moved, moved)
        finviz.statements("AAPL")
        finviz.statements("AAPL")
        tf.serve(monkeypatch, tf.page("AAPL.html"))
        assert finviz.quote_page("AAPL") is not None
        tf.serve(monkeypatch, moved)
        finviz.statements("AAPL")
        assert alert_rows() == [] and notes == []

    def test_a_404_between_redirects_resets_the_redirect_count(self, notes, finviz_env, monkeypatch):
        moved = tf.FetchRedirected("redirect", "https://finviz.com/elsewhere")
        tf.serve(monkeypatch, moved, moved)
        finviz.statements("AAPL")
        finviz.statements("AAPL")
        tf.serve(monkeypatch, tf.http_error(404))
        finviz.statements("AAPL")
        tf.serve(monkeypatch, moved)
        finviz.statements("AAPL")
        assert alert_rows() == [] and notes == []

    def test_redirects_and_layout_changes_leave_the_failure_streak_alone(self, live_provider_health, notes, finviz_env, monkeypatch):
        moved = tf.FetchRedirected("redirect", "https://finviz.com/elsewhere")
        tf.serve(monkeypatch, moved, moved, moved)
        for _ in range(3):
            finviz.statements("AAPL")
        gate_module.flush()
        assert not (store.get_state("finviz") or {}).get("consecutive_failures")
        assert alert_rows() == ["finviz:layout"] and len(notes) == 1

    def test_redirected_quote_pages_of_symbols_never_report_layout(self, notes, finviz_env, monkeypatch):
        moved = tf.FetchRedirected("redirect", "https://finviz.com/elsewhere")
        tf.serve(monkeypatch, moved, moved, moved, moved)
        for symbol in ("GLMD", "PHGE", "YYGH", "GLMD"):
            assert finviz.quote_page(symbol) is None
        assert alert_rows() == [] and notes == []

    def test_a_long_run_of_symbol_redirects_counts_as_an_address_change(self, notes, finviz_env, monkeypatch):
        moved = tf.FetchRedirected("redirect", "https://finviz.com/elsewhere")
        runs = FINVIZ_SYMBOL_REDIRECTS_AS_LAYOUT + 2
        tf.serve(monkeypatch, *([moved] * runs))
        for i in range(runs):
            finviz.quote_page(f"S{i}")
        assert alert_rows() == ["finviz:layout"]

    def test_an_answered_quote_page_restarts_the_symbol_redirect_run(self, notes, finviz_env, monkeypatch):
        moved = tf.FetchRedirected("redirect", "https://finviz.com/elsewhere")
        for _ in range(3):
            tf.serve(monkeypatch, *([moved] * (FINVIZ_SYMBOL_REDIRECTS_AS_LAYOUT - 1)))
            for i in range(FINVIZ_SYMBOL_REDIRECTS_AS_LAYOUT - 1):
                finviz.quote_page(f"S{i}")
            tf.serve(monkeypatch, tf.http_error(404))
            finviz.quote_page("GONE")
        assert alert_rows() == []

    def test_a_symbol_redirect_neither_adds_to_the_layout_count_nor_resets_it(self, notes, finviz_env, monkeypatch):
        moved = tf.FetchRedirected("redirect", "https://finviz.com/elsewhere")
        tf.serve(monkeypatch, moved, moved)
        finviz.statements("AAPL")
        finviz.statements("AAPL")
        tf.serve(monkeypatch, moved, moved)
        finviz.quote_page("GLMD")
        finviz.quote_page("PHGE")
        assert alert_rows() == []
        tf.serve(monkeypatch, moved)
        finviz.statements("AAPL")
        assert alert_rows() == ["finviz:layout"]

    def test_a_symbol_redirect_stamps_the_ticker_without_touching_its_status(self, notes, finviz_env, monkeypatch):
        store.save_symbol("GLMD", "finviz", "GLMD", "USD", "verified", "2026-12-01 05:00:00")
        tf.serve(monkeypatch, tf.FetchRedirected("redirect", "https://finviz.com/elsewhere"), tf.FetchRedirected("redirect", "https://finviz.com/elsewhere"))
        finviz.quote_page("GLMD")
        finviz.quote_page("PHGE")
        kept, fresh = store.get_symbol("GLMD", "finviz"), store.get_symbol("PHGE", "finviz")
        assert kept["status"] == "verified" and kept["source_symbol"] == "GLMD" and kept["redirected_at"]
        assert fresh["status"] == "unchecked" and fresh["redirected_at"]

    def test_three_unparseable_quote_pages_report_layout_and_a_good_one_closes_it(self, notes, finviz_env, monkeypatch):
        broken = tf.page("AAPL.html").replace(">Prev Close<", ">Previous Close<", 1)
        tf.serve(monkeypatch, broken, broken)
        finviz.quote_page("AAPL")
        finviz.quote_page("AAPL")
        assert notes == [] and alert_rows() == []
        tf.serve(monkeypatch, broken)
        finviz.quote_page("AAPL")
        assert alert_rows() == ["finviz:layout"]
        tf.serve(monkeypatch, tf.page("AAPL.html"))
        assert finviz.quote_page("AAPL") is not None
        assert alert_rows() == []

    def test_a_successful_call_ends_a_cooldown_episode(self, notes, finviz_env, monkeypatch):
        health.report("finviz", health.COOLDOWN, "paused")
        tf.serve(monkeypatch, tf.page("AAPL.html"))
        assert finviz.quote_page("AAPL") is not None
        assert alert_rows() == []


class TestLseData:
    def test_a_429_reports_a_cooldown_once(self, notes, lse_env, monkeypatch):
        tl.vendor(monkeypatch, tl.http_error(429, "rate-limit-exceeded", retry_after=120))
        with pytest.raises(lsedata.LseDataError):
            lsedata.request("pairs", {}, dataset="pairs")
        assert alert_rows() == ["lsedata:cooldown"]
        assert "HTTP 429" in notes[0][2] and "120 s" in notes[0][2]
        assert len(notes) == 1

    def test_a_key_refusal_reports_key_refused(self, notes, lse_env, monkeypatch):
        tl.vendor(monkeypatch, tl.http_error(401, "key-unknown"))
        with pytest.raises(lsedata.LseDataError):
            lsedata.request("pairs", {}, dataset="pairs")
        assert alert_rows() == ["lsedata:key_refused"]
        assert "Settings" in notes[0][2]

    def test_clear_auth_refusal_closes_key_refused_only(self, notes, lse_env):
        health.report("lsedata", health.KEY_REFUSED, "k")
        health.report("lsedata", health.COOLDOWN, "c")
        lsedata.clear_auth_refusal()
        assert alert_rows() == ["lsedata:cooldown"]

    def test_the_api_key_is_never_in_a_warning(self, notes, lse_env, monkeypatch):
        tl.vendor(monkeypatch, tl.http_error(429, "rate-limit-exceeded", retry_after=5), tl.http_error(401, "key-unknown"))
        monkeypatch.setattr(lsedata.GATE, "raise_if_cooling", lambda: None)
        for _ in range(2):
            with pytest.raises(lsedata.LseDataError):
                lsedata.request("pairs", {}, dataset="pairs")
        assert len(notes) == 2
        assert all(KEY not in n[2] for n in notes)


def test_source_status_lists_open_warnings(notes):
    health.report("finviz", health.COOLDOWN, "a")
    health.report("finviz", health.LAYOUT, "b")
    rows = {r["source"]: r for r in health.source_status()}
    assert rows["finviz"]["warnings"] == ["cooldown", "layout"]
    assert rows["lsedata"]["warnings"] == []
    assert set(rows) == set(ADAPTERS)


def test_the_seven_day_alert_state_prune_keeps_open_episodes(notes):
    from alerts.intraday_orchestrator import IntradayOrchestrator
    conn = get_connection()
    try:
        conn.execute("INSERT INTO alert_state (engine, ticker, last_fired_utc, state_date) VALUES (?, ?, ?, ?)",
                     (health.NOTIFICATION_SOURCE, "finviz:cooldown", "2000-01-01 00:00:00", "2000-01-01"))
        conn.execute("INSERT INTO alert_state (engine, ticker, last_fired_utc, state_date) VALUES ('Crash', '_PRUNE_OLD', '2000-01-01 00:00:00', '2000-01-01')")
        conn.commit()
        IntradayOrchestrator._prune_alert_state(None, conn)
    finally:
        conn.close()
    assert alert_rows() == ["finviz:cooldown"]
    conn = get_connection()
    try:
        conn.execute("DELETE FROM alert_state WHERE ticker = '_PRUNE_OLD'")
        conn.commit()
    finally:
        conn.close()


class TestNoticeThread:
    @pytest.fixture
    def pool(self, monkeypatch):
        with ThreadPoolExecutor(max_workers=1) as notices:
            monkeypatch.setattr(health, "_notices", notices)
            yield notices

    def test_a_slow_notice_holds_neither_the_reporting_nor_the_recovering_thread(self, pool, monkeypatch):
        release, sent = threading.Event(), []

        def slow(source, message_type, text):
            assert release.wait(10)
            sent.append((message_type, threading.current_thread() is not caller))

        caller = threading.current_thread()
        monkeypatch.setattr("notifications.notification_engine.notify", slow)
        try:
            health.report("finviz", health.COOLDOWN, "paused")
            health.recovered("finviz")
            assert sent == [] and alert_rows() == []
        finally:
            release.set()
        pool.shutdown()
        assert sent == [("Warning", True), ("Info", True)]

    def test_a_notice_after_the_pool_stopped_is_sent_by_the_caller(self, pool, notes):
        pool.shutdown()
        health.report("finviz", health.COOLDOWN, "paused")
        assert notes == [("data_source_health", "Warning", "paused")]

    def test_a_notice_keeps_the_job_of_the_thread_that_raised_it(self, pool, monkeypatch):
        seen = []
        monkeypatch.setattr("notifications.notification_engine.notify", lambda *args: seen.append(current_job_source()))
        set_job_source("quant_analysis_job")
        try:
            health.report("finviz", health.COOLDOWN, "paused")
        finally:
            clear_job_source()
        health.recovered("finviz")
        pool.shutdown()
        assert seen == ["quant_analysis_job", None]

    def test_a_failing_notice_reaches_neither_the_fetch_nor_the_next_notice(self, monkeypatch):
        def boom(*args):
            raise OSError("talk down")
        monkeypatch.setattr("notifications.notification_engine.notify", boom)
        health.report("finviz", health.COOLDOWN, "paused")
        health.recovered("finviz")
        assert alert_rows() == []
