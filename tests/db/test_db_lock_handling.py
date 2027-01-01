"""
tests/db/test_db_lock_handling.py — "database is locked" and "disk I/O error" handling in db/connection.py.

Covers the open-write registry that names the holder of the write lock in the log, the
deferred-write queue that retries a write which lost the lock, and the writers that use it
(in-app notifications, FX quotes, Workflow Monitor run records, Pattern Detection results).
Also covers the write lock surviving a connection: unfinished statements at commit or close.
The queue's worker thread is replaced by direct calls to _run_due_deferred() so no thread
outlives a test.
"""

import gc
import logging
import os
import sqlite3
import subprocess
import sys
from unittest.mock import patch

import pytest


from db import database as _db
from db import connection as _conn
from db import helpers as db_helpers
from db import io_diagnostics
from markets import market_pulse_write
from notifications import notification_engine
from scheduling import scheduler_engine
from patterns.pattern_detection_engine import PatternDetectionEngine

_LOCKED = sqlite3.OperationalError("database is locked")
_FOREVER = float("inf")


@pytest.fixture
def deferred_queue(monkeypatch):
    monkeypatch.setattr(_conn, "_start_deferred_worker", lambda: None)
    monkeypatch.setattr(_conn, "_deferred", [])
    return _conn._deferred


def _raise_once_then(real):
    state = {"calls": 0}

    def wrapper(*args, **kwargs):
        state["calls"] += 1
        if state["calls"] == 1:
            raise _LOCKED
        return real(*args, **kwargs)

    return wrapper


def _tracked_connection(timeout=0.05):
    return sqlite3.connect(str(_db.DB_PATH), timeout=timeout, factory=_conn._RetryingConnection)


def _insert_score_row(conn, ticker):
    conn.execute("INSERT INTO score_history (ticker, date, score, signal) VALUES (?, '2099-01-02', 1, 'BUY')", (ticker,))


def _delete_score_rows(*tickers):
    conn = _db.get_connection()
    try:
        conn.executemany("DELETE FROM score_history WHERE ticker = ?", [(t,) for t in tickers])
        conn.commit()
    finally:
        conn.close()


@pytest.mark.db
class TestOpenWriteRegistry:
    @pytest.mark.parametrize("module_name", ["db.connection", "db.database"])
    def test_caller_skips_frames_of_the_connection_modules(self, module_name):
        namespace = {"__name__": module_name, "_caller": _conn._caller}
        exec("def inner():\n    return _caller()\n", namespace)
        assert namespace["inner"]().startswith("test_db_lock_handling.py:test_caller_skips_frames_of_the_connection_modules:")

    def test_long_write_transaction_is_logged_with_its_caller(self, monkeypatch, caplog):
        monkeypatch.setattr(_conn, "DB_WRITE_HOLD_WARN_SECONDS", 0)
        conn = _tracked_connection()
        try:
            _insert_score_row(conn, "TST_HOLD1")
            assert id(conn) in _conn._open_writes
            with caplog.at_level(logging.WARNING, logger="db.connection"):
                conn.commit()
        finally:
            conn.close()
            _delete_score_rows("TST_HOLD1")
        message = next(r.getMessage() for r in caplog.records if "write transaction held" in r.getMessage())
        assert "test_db_lock_handling.py:_insert_score_row" in message
        assert "INSERT INTO score_history" in message

    def test_short_write_transaction_is_not_logged(self, caplog):
        conn = _tracked_connection()
        try:
            _insert_score_row(conn, "TST_HOLD2")
            with caplog.at_level(logging.WARNING, logger="db.connection"):
                conn.commit()
        finally:
            conn.close()
            _delete_score_rows("TST_HOLD2")
        assert not [r for r in caplog.records if "write transaction held" in r.getMessage()]

    @pytest.mark.parametrize("release", ["commit", "rollback", "close"])
    def test_every_way_a_transaction_ends_clears_the_registry(self, release):
        conn = _tracked_connection()
        _insert_score_row(conn, "TST_HOLD3")
        assert id(conn) in _conn._open_writes
        getattr(conn, release)()
        try:
            assert id(conn) not in _conn._open_writes
        finally:
            if release != "close":
                conn.close()
            _delete_score_rows("TST_HOLD3")

    def test_read_only_connection_is_not_registered(self):
        conn = _tracked_connection()
        try:
            conn.execute("SELECT 1 FROM score_history LIMIT 1").fetchall()
            assert id(conn) not in _conn._open_writes
        finally:
            conn.close()

    def test_lock_error_names_the_holder(self, monkeypatch, caplog):
        monkeypatch.setattr(_conn, "_LOCK_RETRY_BASE_DELAY", 0.01)
        holder = _tracked_connection()
        waiter = _tracked_connection(timeout=0.05)
        try:
            _insert_score_row(holder, "TST_HOLD4")
            with caplog.at_level(logging.WARNING, logger="db.connection"):
                with pytest.raises(sqlite3.OperationalError, match="database is locked"):
                    _insert_score_row(waiter, "TST_HOLD5")
        finally:
            holder.rollback()
            holder.close()
            waiter.close()
        messages = [r.getMessage() for r in caplog.records if "write lock not obtained" in r.getMessage()]
        assert len(messages) == 2
        assert all("held" in m and "_insert_score_row" in m and "INSERT INTO score_history" in m for m in messages)
        assert "wait 1 of 4" in messages[0] and "wait 4 of 4" in messages[1]

    def test_lock_error_says_so_when_no_tracked_holder_exists(self, monkeypatch, caplog):
        monkeypatch.setattr(_conn, "_LOCK_RETRY_BASE_DELAY", 0.01)
        outsider = sqlite3.connect(str(_db.DB_PATH), timeout=0.1)
        waiter = _tracked_connection(timeout=0.05)
        try:
            outsider.execute("BEGIN IMMEDIATE")
            with caplog.at_level(logging.WARNING, logger="db.connection"):
                with pytest.raises(sqlite3.OperationalError):
                    _insert_score_row(waiter, "TST_HOLD6")
        finally:
            outsider.rollback()
            outsider.close()
            waiter.close()
        assert any("none tracked" in r.getMessage() for r in caplog.records)

    def test_abandoned_connection_is_not_reported_as_a_holder(self):
        conn = _tracked_connection()
        _insert_score_row(conn, "TST_HOLD7")
        key = id(conn)
        assert key in _conn._open_writes
        del conn
        gc.collect()
        assert "TST_HOLD7" not in _conn._describe_open_writes()
        assert key not in _conn._open_writes
        _delete_score_rows("TST_HOLD7")


class TestDeferredWriteQueue:
    def test_write_that_succeeds_is_not_queued(self, deferred_queue):
        calls = []
        assert _conn.write_or_defer("probe", lambda: calls.append(1)) is True
        assert calls == [1]
        assert deferred_queue == []

    def test_lock_error_queues_the_write_and_a_later_run_completes_it(self, deferred_queue, caplog):
        calls = []

        def write():
            calls.append(1)
            if len(calls) == 1:
                raise _LOCKED

        with caplog.at_level(logging.WARNING, logger="db.connection"):
            assert _conn.write_or_defer("probe write", write) is False
            assert len(deferred_queue) == 1
            assert _conn._run_due_deferred(now=_FOREVER) is None
        assert calls == [1, 1]
        assert deferred_queue == []
        texts = [r.getMessage() for r in caplog.records]
        assert any("Write deferred" in t and "probe write" in t for t in texts)
        assert any("Deferred write completed on retry 1" in t and "probe write" in t for t in texts)

    def test_replay_flag_is_set_only_while_a_queued_write_runs(self, deferred_queue):
        seen = []

        def write():
            seen.append(_conn.replaying_deferred_write())
            if len(seen) == 1:
                raise _LOCKED

        assert _conn.replaying_deferred_write() is False
        _conn.write_or_defer("probe", write)
        _conn._run_due_deferred(now=_FOREVER)
        assert seen == [False, True]
        assert _conn.replaying_deferred_write() is False

    def test_other_errors_propagate_and_are_never_queued(self, deferred_queue):
        def write():
            raise sqlite3.OperationalError("no such table: missing")

        with pytest.raises(sqlite3.OperationalError, match="no such table"):
            _conn.write_or_defer("probe", write)
        assert deferred_queue == []

    def test_write_that_stays_locked_is_retried_then_abandoned(self, deferred_queue, caplog):
        calls = []

        def write():
            calls.append(1)
            raise _LOCKED

        _conn.write_or_defer("stuck write", write)
        with caplog.at_level(logging.WARNING, logger="db.connection"):
            for _ in range(len(_conn.DB_DEFERRED_WRITE_RETRY_SECONDS)):
                _conn._run_due_deferred(now=_FOREVER)
        assert len(calls) == 1 + len(_conn.DB_DEFERRED_WRITE_RETRY_SECONDS)
        assert deferred_queue == []
        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert len(errors) == 1 and "abandoned" in errors[0].getMessage() and "stuck write" in errors[0].getMessage()
        assert sum("still blocked" in r.getMessage() for r in caplog.records) == len(_conn.DB_DEFERRED_WRITE_RETRY_SECONDS) - 1

    def test_non_lock_failure_on_retry_abandons_at_once(self, deferred_queue, caplog):
        calls = []

        def write():
            calls.append(1)
            raise _LOCKED if len(calls) == 1 else RuntimeError("boom")

        _conn.write_or_defer("flaky write", write)
        with caplog.at_level(logging.ERROR, logger="db.connection"):
            _conn._run_due_deferred(now=_FOREVER)
        assert deferred_queue == []
        assert any("abandoned after 1 failed retries" in r.getMessage() and "boom" in r.getMessage() for r in caplog.records)

    def test_a_write_is_not_retried_before_it_is_due(self, deferred_queue):
        calls = []
        _conn.defer_write("later", lambda: calls.append(1), "database is locked")
        wait = _conn._run_due_deferred()
        assert calls == []
        assert 0 < wait <= _conn.DB_DEFERRED_WRITE_RETRY_SECONDS[0]

    def test_full_queue_drops_the_new_write_and_logs_it(self, deferred_queue, monkeypatch, caplog):
        monkeypatch.setattr(_conn, "DB_DEFERRED_WRITE_QUEUE_MAX", 2)
        with caplog.at_level(logging.ERROR, logger="db.connection"):
            for index in range(3):
                _conn.defer_write(f"write {index}", lambda: None, "database is locked")
        assert [item["description"] for item in deferred_queue] == ["write 0", "write 1"]
        assert any("queue is full" in r.getMessage() and "write 2" in r.getMessage() for r in caplog.records)

    def _price(self, done, label, value_time=None, key="price A"):
        _conn.defer_write(label, lambda: done.append(label), "database is locked", latest_key=key, value_time=value_time)

    def test_one_write_per_key_waits_and_keeps_its_due_time_with_fresh_retries(self, deferred_queue):
        done = []
        self._price(done, "first", 100.0)
        deferred_queue[0]["retries"] = 4
        due = deferred_queue[0]["due"]
        self._price(done, "second", 200.0)
        self._price(done, "no time", None)
        self._price(done, "other ticker", 1.0, key="price B")
        assert [(i["description"], i["retries"]) for i in deferred_queue] == [("no time", 0), ("other ticker", 0)]
        assert deferred_queue[0]["due"] == due
        _conn._run_due_deferred(now=_FOREVER)
        assert done == ["no time", "other ticker"]

    def test_an_older_value_never_replaces_the_waiting_one(self, deferred_queue):
        done = []
        self._price(done, "newer quote", 200.0)
        self._price(done, "older quote", 100.0)
        assert [i["description"] for i in deferred_queue] == ["newer quote"]

    @pytest.mark.parametrize("arriving_time, kept", [(200.0, "arrived meanwhile"), (50.0, "replayed")])
    def test_a_failed_retry_meets_a_value_that_arrived_meanwhile(self, deferred_queue, arriving_time, kept):
        def write():
            self._price([], "arrived meanwhile", arriving_time)
            raise _LOCKED

        _conn.defer_write("replayed", write, "database is locked", latest_key="price A", value_time=100.0)
        _conn._run_due_deferred(now=_FOREVER)
        assert [i["description"] for i in deferred_queue] == [kept]

    def test_full_queue_gives_up_the_longest_waiting_price_for_another_write(self, deferred_queue, monkeypatch, caplog):
        monkeypatch.setattr(_conn, "DB_DEFERRED_WRITE_QUEUE_MAX", 3)
        _conn.defer_write("marker 1", lambda: None, "database is locked")
        self._price([], "price A", key="A")
        self._price([], "price B", key="B")
        with caplog.at_level(logging.WARNING, logger="db.connection"):
            self._price([], "price C", key="C")
            for index in (2, 3, 4):
                _conn.defer_write(f"marker {index}", lambda: None, "database is locked")
        assert [i["description"] for i in deferred_queue] == ["marker 1", "marker 2", "marker 3"]
        texts = [r.getMessage() for r in caplog.records]
        assert [t for t in texts if "gave up" in t] == [
            "Deferred-write queue is full; gave up price A for: marker 2", "Deferred-write queue is full; gave up price B for: marker 3"]
        assert [t for t in texts if "dropped" in t] == [
            "Deferred-write queue is full; dropped: price C", "Deferred-write queue is full; dropped: marker 4"]

    def test_live_prices_of_one_ticker_share_one_place(self, deferred_queue, monkeypatch):
        from markets import market_pulse_write

        def locked():
            raise _LOCKED

        monkeypatch.setattr(market_pulse_write, "get_connection", locked)
        monkeypatch.setattr(market_pulse_write, "_in_regular_session", lambda ticker: False)
        for ticker, quote_time in (("QA", 100.0), ("QA", 200.0), ("QB", None)):
            market_pulse_write.upsert_live_price(ticker, ticker, 10.0, 9.0, quote_time=quote_time)
        assert [(i["latest_key"], i["value_time"]) for i in deferred_queue] == [("live price QA", 200.0), ("live price QB", None)]


@pytest.mark.db
class TestInAppNotifications:
    def _rows(self, text):
        conn = _db.get_connection()
        try:
            return conn.execute("SELECT timestamp, message_type, is_read FROM system_notifications WHERE message_text = ?", (text,)).fetchall()
        finally:
            conn.close()

    def _cleanup(self, text):
        conn = _db.get_connection()
        try:
            conn.execute("DELETE FROM system_notifications WHERE message_text = ?", (text,))
            conn.commit()
        finally:
            conn.close()

    def test_log_notification_is_retried_with_its_original_time(self, deferred_queue):
        text = "LR07 deferred standalone notification"
        try:
            with patch.object(_db, "insert_notification", _raise_once_then(_db.insert_notification)):
                _db.log_notification("Success", text)
                assert self._rows(text) == []
                with patch.object(_db, "datetime") as clock:
                    clock.now.side_effect = AssertionError("the original time must be reused")
                    _conn._run_due_deferred(now=_FOREVER)
            rows = self._rows(text)
            assert len(rows) == 1 and rows[0]["message_type"] == "Success" and rows[0]["is_read"] == 1
            assert len(rows[0]["timestamp"]) == 19
        finally:
            self._cleanup(text)

    def test_notify_with_a_caller_connection_defers_a_locked_insert(self, deferred_queue, monkeypatch):
        text = "LR07 deferred connection notification"

        class LockedConnection:
            committed = False

            def execute(self, *args):
                raise _LOCKED

            def commit(self):
                self.committed = True

        monkeypatch.setattr(notification_engine, "effective_routing", lambda source, config: {"log_file": False, "in_app": True, "nextcloud_talk": False})
        connection = LockedConnection()
        try:
            notification_engine._route("scheduler_status", "Error", text, None, "error", connection, {})
            assert len(deferred_queue) == 1 and not connection.committed
            _conn._run_due_deferred(now=_FOREVER)
            assert [row["message_type"] for row in self._rows(text)] == ["Error"]
        finally:
            self._cleanup(text)

    def test_notify_does_not_defer_when_only_the_commit_failed(self, deferred_queue, monkeypatch, caplog):
        class CommitFails:
            def execute(self, *args):
                return None

            def commit(self):
                raise _LOCKED

        monkeypatch.setattr(notification_engine, "effective_routing", lambda source, config: {"log_file": False, "in_app": True, "nextcloud_talk": False})
        with caplog.at_level(logging.ERROR, logger="notifications.notification_engine"):
            notification_engine._route("scheduler_status", "Error", "LR07 commit failure", None, "error", CommitFails(), {})
        assert deferred_queue == []
        assert any("in-app write failed" in r.getMessage() for r in caplog.records)


@pytest.mark.db
class TestFxQuoteWrites:
    PAIR = "ZZLOCKFX=X"

    def _cleanup(self):
        conn = _db.get_connection()
        try:
            conn.execute("DELETE FROM market_pulse_cache WHERE ticker = ?", (self.PAIR,))
            conn.commit()
        finally:
            conn.close()

    def test_retried_quote_never_replaces_a_newer_one(self, deferred_queue):
        try:
            db_helpers.upsert_fx_quote(self.PAIR, 0.9, 2000.0)
            with patch.object(db_helpers, "get_connection", _raise_once_then(_db.get_connection)):
                db_helpers.upsert_fx_quote(self.PAIR, 0.5, 1000.0)
            _conn._run_due_deferred(now=_FOREVER)
            assert db_helpers.get_cached_fx_quote(self.PAIR) == {"rate": 0.9, "updated_at": 2000.0, "stored_pair": self.PAIR}
            with patch.object(db_helpers, "get_connection", _raise_once_then(_db.get_connection)):
                db_helpers.upsert_fx_quote(self.PAIR, 0.95, 3000.0)
            _conn._run_due_deferred(now=_FOREVER)
            assert db_helpers.get_cached_fx_quote(self.PAIR) == {"rate": 0.95, "updated_at": 3000.0, "stored_pair": self.PAIR}
        finally:
            self._cleanup()

    def test_locked_quote_is_written_by_the_retry(self, deferred_queue):
        try:
            with patch.object(db_helpers, "get_connection", _raise_once_then(_db.get_connection)):
                db_helpers.upsert_fx_quote(self.PAIR, 0.8, 4000.0)
            assert db_helpers.get_cached_fx_quote(self.PAIR) is None
            _conn._run_due_deferred(now=_FOREVER)
            assert db_helpers.get_cached_fx_quote(self.PAIR) == {"rate": 0.8, "updated_at": 4000.0, "stored_pair": self.PAIR}
        finally:
            self._cleanup()

    def test_caller_connection_is_used_without_commit_or_deferral(self, deferred_queue):
        conn = _db.get_connection()
        try:
            db_helpers.upsert_fx_quote(self.PAIR, 0.7, 5000.0, conn=conn)
            conn.rollback()
            assert db_helpers.get_cached_fx_quote(self.PAIR) is None
        finally:
            conn.close()
            self._cleanup()
        assert deferred_queue == []


@pytest.mark.db
class TestSchedulerRunRecords:
    JOB = "lr07_test_job"

    def _log_row(self):
        conn = _db.get_connection()
        try:
            return conn.execute("SELECT last_run, last_status FROM scheduler_run_log WHERE job_id = ?", (self.JOB,)).fetchone()
        finally:
            conn.close()

    def _history_count(self):
        conn = _db.get_connection()
        try:
            return conn.execute("SELECT COUNT(*) FROM scheduler_run_history WHERE job_id = ?", (self.JOB,)).fetchone()[0]
        finally:
            conn.close()

    def _cleanup(self):
        conn = _db.get_connection()
        try:
            conn.execute("DELETE FROM scheduler_run_log WHERE job_id = ?", (self.JOB,))
            conn.execute("DELETE FROM scheduler_run_history WHERE job_id = ?", (self.JOB,))
            conn.commit()
        finally:
            conn.close()

    def test_retried_record_never_replaces_a_newer_run_time(self, deferred_queue):
        try:
            scheduler_engine._record_job_duration(self.JOB, "2030-01-01 10:00:00", "2030-01-01 10:00:05", 5.0, "success", "scheduled")
            with patch.object(scheduler_engine, "get_connection", _raise_once_then(_db.get_connection)):
                scheduler_engine._record_job_duration(self.JOB, "2029-01-01 10:00:00", "2029-01-01 10:00:05", 5.0, "error", "scheduled")
            _conn._run_due_deferred(now=_FOREVER)
            row = self._log_row()
            assert row["last_run"] == "2030-01-01 10:00:05" and row["last_status"] == "success"
            assert self._history_count() == 2
        finally:
            self._cleanup()

    def test_locked_duration_record_is_written_by_the_retry(self, deferred_queue):
        try:
            with patch.object(scheduler_engine, "get_connection", _raise_once_then(_db.get_connection)):
                scheduler_engine._record_job_duration(self.JOB, "2031-01-01 10:00:00", "2031-01-01 10:00:07", 7.0, "success", "manual")
            assert self._log_row() is None
            _conn._run_due_deferred(now=_FOREVER)
            assert self._log_row()["last_run"] == "2031-01-01 10:00:07"
            assert self._history_count() == 1
        finally:
            self._cleanup()

    def test_locked_run_time_is_written_by_the_retry_with_its_original_time(self, deferred_queue):
        try:
            with patch.object(scheduler_engine, "get_connection", _raise_once_then(_db.get_connection)):
                scheduler_engine.record_job_run(self.JOB)
            assert self._log_row() is None
            with patch.object(scheduler_engine, "datetime") as clock:
                clock.now.side_effect = AssertionError("the original time must be reused")
                _conn._run_due_deferred(now=_FOREVER)
            assert self._log_row() is not None
        finally:
            self._cleanup()


@pytest.mark.db
class TestPatternDetectionSave:
    TICKER = "PDLOCK1"

    @staticmethod
    def _row(scan_ts="2026-02-10 22:20:00", phase="CONFIRMED"):
        return {
            "ticker": TestPatternDetectionSave.TICKER, "pattern_family": "head_shoulders", "pattern_type": "regular", "phase": phase,
            "points": [{"label": "Head", "date": "2026-01-20", "price": 120.0}],
            "lines": [], "breakout_date": None, "breakout_price": None, "measured_target": 74.0,
            "volume_confirms": True, "rsi_divergence": False, "pattern_r2": 0.85, "prior_trend_pct": 12.0,
            "close_price": 90.0, "scan_ts": scan_ts,
        }

    def _saved(self):
        conn = _db.get_connection()
        try:
            return conn.execute("SELECT phase, scan_ts FROM pattern_detection_results WHERE ticker = ?", (self.TICKER,)).fetchone()
        finally:
            conn.close()

    def _cleanup(self):
        conn = _db.get_connection()
        try:
            conn.execute("DELETE FROM pattern_detection_results WHERE ticker = ?", (self.TICKER,))
            conn.execute("DELETE FROM pattern_detection_history WHERE ticker = ?", (self.TICKER,))
            conn.commit()
        finally:
            conn.close()

    def test_locked_save_is_written_by_the_retry(self, deferred_queue):
        engine = PatternDetectionEngine({})
        try:
            with patch.object(PatternDetectionEngine, "_write_results", _raise_once_then(PatternDetectionEngine._write_results)):
                engine._save_results([self._row()])
                assert self._saved() is None
                _conn._run_due_deferred(now=_FOREVER)
            assert self._saved()["phase"] == "CONFIRMED"
        finally:
            self._cleanup()

    def test_retried_save_does_not_replace_a_newer_scan(self, monkeypatch):
        monkeypatch.setattr("patterns.pattern_detection_engine.replaying_deferred_write", lambda: True)
        engine = PatternDetectionEngine({})
        try:
            engine._save_results([self._row(scan_ts="2030-01-01 22:20:00", phase="CONFIRMED")])
            engine._write_results([self._row(scan_ts="2029-01-01 22:20:00", phase="FORMING")], [], "2029-01-01 22:21:00")
            assert self._saved()["phase"] == "CONFIRMED"
        finally:
            self._cleanup()

    def test_retried_stale_clear_does_not_delete_a_newer_row(self, monkeypatch):
        monkeypatch.setattr("patterns.pattern_detection_engine.replaying_deferred_write", lambda: True)
        engine = PatternDetectionEngine({})
        try:
            engine._save_results([self._row(scan_ts="2030-01-01 22:20:00")])
            engine._write_results([], [(self.TICKER, "head_shoulders")], "2029-01-01 22:21:00")
            assert self._saved() is not None
            engine._write_results([], [(self.TICKER, "head_shoulders")], "2031-01-01 00:00:00")
            assert self._saved() is None
        finally:
            self._cleanup()

    def test_direct_save_is_unconditional(self):
        engine = PatternDetectionEngine({})
        try:
            engine._save_results([self._row(scan_ts="2030-01-01 22:20:00", phase="CONFIRMED")])
            engine._save_results([self._row(scan_ts="2029-01-01 22:20:00", phase="FORMING")])
            assert self._saved()["phase"] == "FORMING"
        finally:
            self._cleanup()


@pytest.fixture
def file_db(tmp_path, monkeypatch):
    path = tmp_path / "lock.db"
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA journal_mode=WAL").close()
        conn.execute("CREATE TABLE t (a INTEGER)")
        conn.commit()
    finally:
        conn.close()
    monkeypatch.setattr(_db, "DB_PATH", path)
    return path


def _write_from_another_connection(path):
    conn = sqlite3.connect(path, timeout=0.1)
    try:
        conn.execute("INSERT INTO t VALUES (99)")
        conn.commit()
    finally:
        conn.close()


@pytest.mark.db
class TestLeakedWriteLock:
    def test_close_with_an_unfinished_write_statement_releases_the_lock(self, file_db):
        conn = _db.get_connection()
        key = id(conn)
        try:
            cursor = conn.execute("INSERT INTO t VALUES (1), (2) RETURNING a")
            assert cursor.fetchone() is not None
            with pytest.raises(sqlite3.OperationalError, match="statements in progress"):
                conn.commit()
            assert key in _conn._open_writes
        finally:
            conn.close()
        assert key not in _conn._open_writes
        _write_from_another_connection(file_db)

    def test_failed_rollback_on_close_is_logged_and_stays_tracked(self, file_db, monkeypatch, caplog):
        class RollbackFails(sqlite3.Connection):
            def rollback(self):
                raise sqlite3.OperationalError("disk I/O error")

        # RollbackFails sits after _RetryingConnection in the MRO, so close()'s super().rollback() reaches it.
        class Failing(_conn._RetryingConnection, RollbackFails):
            pass

        monkeypatch.setattr(_db, "_RetryingConnection", Failing)
        gc.collect()
        live_before = _conn._live_connections
        conn = _db.get_connection()
        key = id(conn)
        try:
            conn.execute("INSERT INTO t VALUES (1)")
            with caplog.at_level(logging.ERROR, logger="db.connection"):
                conn.close()
                conn.close()
            errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
            assert len(errors) == 1
            assert "rollback on close failed" in errors[0] and "disk I/O error" in errors[0]
            assert "INSERT INTO t" in errors[0]
            assert key in _conn._open_writes
            assert _conn._live_connections == live_before
            with pytest.raises(sqlite3.ProgrammingError):
                conn.execute("SELECT 1")
        finally:
            _conn._open_writes.pop(key, None)

    @pytest.mark.parametrize("pragma", ["journal_size_limit", "journal_mode", "synchronous", "temp_store", "mmap_size"])
    def test_frames_held_during_a_connection_pragma_do_not_block_the_commit(self, file_db, monkeypatch, pragma):
        """A sys._current_frames() snapshot taken right after a PRAGMA executes keeps its cursor referenced."""
        held = []
        real_execute = _conn._RetryingCursor.execute

        def execute(cursor, sql, parameters=()):
            result = real_execute(cursor, sql, parameters)
            if sql.startswith(f"PRAGMA {pragma}"):
                held.append(sys._current_frames())
            return result

        monkeypatch.setattr(_conn._RetryingCursor, "execute", execute)
        conn = None
        try:
            conn = _db.get_connection()
            assert len(held) == 1
            conn.execute("INSERT INTO t VALUES (1)")
            conn.commit()
            _write_from_another_connection(file_db)
        finally:
            held.clear()
            if conn:
                conn.close()


class TestSwapGate:
    """database_swap_gate() holds new connections and waits for open ones, so a restore never has a connection spanning the file swap."""

    @staticmethod
    def _collect_until_released(expected, timeout=5.0):
        """The app's event-loop lag sampler snapshots sys._current_frames(); a snapshot taken inside
        get_connection() keeps that finished frame, and its conn local, alive until the sampler drops it,
        so the slot can be released a moment after the first collection."""
        import time
        deadline = time.monotonic() + timeout
        gc.collect()
        while _conn._live_connections != expected and time.monotonic() < deadline:
            time.sleep(0.05)
            gc.collect()
        return _conn._live_connections

    @pytest.fixture(autouse=True)
    def _settled(self):
        gc.collect()
        before = _conn._live_connections
        yield
        assert self._collect_until_released(before) == before

    def test_a_closed_connection_releases_its_slot(self):
        before = _conn._live_connections
        conn = _db.get_connection()
        assert _conn._live_connections == before + 1
        conn.close()
        assert _conn._live_connections == before
        gc.collect()
        assert _conn._live_connections == before

    def test_an_unclosed_connection_releases_its_slot_when_collected(self):
        before = _conn._live_connections
        conn = _db.get_connection()
        del conn
        assert self._collect_until_released(before) == before

    def test_a_failed_connect_does_not_leak_a_slot(self):
        before = _conn._live_connections
        with patch.object(_db.sqlite3, "connect", side_effect=sqlite3.OperationalError("unable to open")):
            with pytest.raises(sqlite3.OperationalError):
                _db.get_connection()
        assert _conn._live_connections == before

    def test_the_gate_waits_for_an_open_connection_to_close(self):
        import threading
        import time

        conn = _db.get_connection()
        entered = threading.Event()

        def _swap():
            with _conn.database_swap_gate(drain_timeout=5):
                entered.set()

        thread = threading.Thread(target=_swap)
        thread.start()
        time.sleep(0.2)
        assert not entered.is_set()
        conn.close()
        thread.join(5)
        assert entered.is_set()

    def test_the_gate_refuses_and_reopens_when_a_connection_stays_open(self):
        conn = _db.get_connection()
        try:
            with pytest.raises(_conn.DatabaseInUse):
                with _conn.database_swap_gate(drain_timeout=0.1):
                    pytest.fail("the gate must not open while a connection is live")
            assert not _conn._swap_gate_closed
        finally:
            conn.close()

    def test_a_new_connection_waits_for_the_gate_and_proceeds_after(self):
        import threading
        import time

        opened = []

        def _connect():
            conn = _db.get_connection()
            opened.append(time.monotonic())
            conn.close()

        with _conn.database_swap_gate(drain_timeout=5):
            thread = threading.Thread(target=_connect)
            thread.start()
            time.sleep(0.2)
            assert opened == []
            released = time.monotonic()
        thread.join(5)
        assert len(opened) == 1 and opened[0] >= released

    def test_a_connection_gives_up_with_a_clear_error_when_the_gate_stays_closed(self, monkeypatch):
        monkeypatch.setattr(_conn, "DB_SWAP_GATE_WAIT_SECONDS", 0.1)
        with _conn.database_swap_gate(drain_timeout=5):
            with pytest.raises(_conn.DatabaseSwapInProgress, match="being replaced by a backup restore"):
                _db.get_connection()

    def test_the_gate_reopens_when_the_body_raises(self):
        with pytest.raises(KeyError):
            with _conn.database_swap_gate(drain_timeout=5):
                raise KeyError("boom")
        assert not _conn._swap_gate_closed
        _db.get_connection().close()


def _io_error():
    return sqlite3.OperationalError("disk I/O error")


@pytest.mark.db
class TestDiskIoErrors:
    @pytest.fixture(autouse=True)
    def _no_wait(self, monkeypatch):
        self.waits = []
        monkeypatch.setattr(_conn.time, "sleep", self.waits.append)

    def _fail_statements(self, monkeypatch, times, statement="PRAGMA journal_mode", error=_io_error):
        """The first `times` statements starting with `statement` raise `error()` inside sqlite3."""
        real = _conn._retry_on_locked
        failed = []

        def flaky(call, *args, **kwargs):
            def attempt(*a, **k):
                if a and a[0].startswith(statement) and len(failed) < times:
                    failed.append(a[0])
                    raise error()
                return call(*a, **k)
            return real(attempt, *args, **kwargs)

        monkeypatch.setattr(_conn, "_retry_on_locked", flaky)
        return failed

    def test_opening_is_repeated_with_a_new_connection(self, file_db, monkeypatch, caplog):
        self._fail_statements(monkeypatch, times=2)
        slots = _conn._live_connections
        with caplog.at_level(logging.WARNING, logger="db.connection"):
            conn = _db.get_connection()
        try:
            assert conn.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 0
            assert _conn._live_connections == slots + 1
        finally:
            conn.close()
        assert _conn._live_connections == slots
        assert self.waits == [0.5, 1.0]
        messages = [r.getMessage() for r in caplog.records if "disk I/O error" in r.getMessage()]
        assert len(messages) == 2 and all("test_db_lock_handling.py:" in m for m in messages)

    def test_opening_gives_up_after_the_last_wait_and_frees_every_slot(self, file_db, monkeypatch):
        failed = self._fail_statements(monkeypatch, times=99)
        slots = _conn._live_connections
        with pytest.raises(sqlite3.OperationalError, match="disk I/O error") as raised:
            _db.get_connection()
        assert raised.value.opening_was_retried
        assert len(failed) == 4 and self.waits == [0.5, 1.0, 2.0]
        assert _conn._live_connections == slots

    def test_another_error_while_opening_is_not_repeated(self, file_db, monkeypatch):
        failed = self._fail_statements(monkeypatch, times=99, error=lambda: sqlite3.OperationalError("unable to open database file"))
        slots = _conn._live_connections
        with pytest.raises(sqlite3.OperationalError, match="unable to open"):
            _db.get_connection()
        assert len(failed) == 1 and self.waits == []
        assert _conn._live_connections == slots

    def test_a_failing_statement_is_logged_with_its_extended_code_and_not_repeated(self, file_db, monkeypatch, caplog):
        def with_code():
            error = _io_error()
            error.sqlite_errorname = "SQLITE_IOERR_SHMMAP"
            return error

        failed = self._fail_statements(monkeypatch, times=99, statement="INSERT", error=with_code)
        conn = _db.get_connection()
        try:
            with caplog.at_level(logging.WARNING, logger="db.connection"), pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
                conn.execute("INSERT INTO t VALUES (1)")
        finally:
            conn.close()
        assert len(failed) == 1
        assert any("SQLITE_IOERR_SHMMAP" in r.getMessage() for r in caplog.records)

    def test_a_write_that_failed_before_its_commit_is_queued_and_stored_once(self, file_db, deferred_queue, monkeypatch, caplog):
        self._fail_statements(monkeypatch, times=1, statement="INSERT")

        def write():
            conn = _db.get_connection()
            try:
                conn.execute("INSERT INTO t VALUES (7)")
                conn.commit()
            finally:
                conn.close()

        with caplog.at_level(logging.WARNING, logger="db.connection"):
            assert _conn.write_or_defer("probe", write) is False
        assert any("Write deferred after 'disk I/O error': probe" in r.getMessage() for r in caplog.records)
        assert _conn._run_due_deferred(now=_FOREVER) is None
        conn = _db.get_connection()
        try:
            assert [row["a"] for row in conn.execute("SELECT a FROM t").fetchall()] == [7]
        finally:
            conn.close()

    def test_a_write_whose_commit_failed_is_never_replayed(self, file_db, deferred_queue):
        class CommitFails(sqlite3.Connection):
            def commit(self):
                super().commit()
                raise _io_error()

        # CommitFails sits after _RetryingConnection in the MRO, so commit()'s super().commit() reaches it: the row is stored and the error still arrives.
        class Failing(_conn._RetryingConnection, CommitFails):
            pass

        def write():
            conn = sqlite3.connect(file_db, factory=Failing)
            try:
                conn.execute("INSERT INTO t VALUES (8)")
                conn.commit()
            finally:
                conn.close()

        with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
            _conn.write_or_defer("probe", write)
        assert deferred_queue == []

    def test_a_queued_write_whose_commit_fails_is_not_run_again_and_says_it_may_be_stored(self, deferred_queue, caplog):
        calls = []

        def write():
            calls.append(1)
            error = _io_error()
            error.commit_outcome_unknown = True
            raise error

        _conn.defer_write("probe", write, "disk I/O error")
        with caplog.at_level(logging.ERROR, logger="db.connection"):
            assert _conn._run_due_deferred(now=_FOREVER) is None
        assert calls == [1]
        assert any("may be stored" in r.getMessage() for r in caplog.records)

    def test_a_queued_write_waits_again_after_a_disk_error(self, deferred_queue):
        def write():
            raise _io_error()

        _conn.defer_write("probe", write, "disk I/O error")
        assert _conn._run_due_deferred(now=_FOREVER) is not None
        assert len(deferred_queue) == 1

    def test_notify_with_a_caller_connection_queues_the_row(self, deferred_queue, monkeypatch):
        class Failing:
            def execute(self, *args):
                raise _io_error()

        monkeypatch.setattr(notification_engine, "effective_routing", lambda source, config: {"log_file": False, "in_app": True, "nextcloud_talk": False})
        notification_engine._route("scheduler_status", "Error", "disk error row", None, "error", Failing(), {})
        assert len(deferred_queue) == 1


@pytest.mark.db
class TestWalKeptOnClose:
    @pytest.mark.skipif(sys.version_info < (3, 12), reason="Connection.setconfig needs Python 3.12")
    def test_the_last_close_leaves_the_wal_and_its_rows(self, file_db):
        wal = file_db.parent / (file_db.name + "-wal")
        assert not wal.exists()
        conn = _db.get_connection()
        try:
            assert conn.getconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE)
            conn.execute("INSERT INTO t VALUES (5)")
            conn.commit()
            _conn.release_wal_holder()
        finally:
            conn.close()
        assert wal.stat().st_size > 0
        assert (file_db.parent / (file_db.name + "-shm")).exists()
        conn = _db.get_connection()
        try:
            assert conn.execute("SELECT a FROM t").fetchone()[0] == 5
        finally:
            conn.close()

    def test_every_connection_limits_the_wal_size(self, file_db):
        conn = _db.get_connection()
        try:
            assert conn.execute("PRAGMA journal_size_limit").fetchone()[0] == 64 * 1024 * 1024
        finally:
            conn.close()


_OTHER_PROCESS_WRITES = "import sqlite3, sys; c = sqlite3.connect(sys.argv[1]); c.execute('INSERT INTO t VALUES (7)'); c.commit(); c.close()"


@pytest.mark.db
class TestWalHolder:
    """Without a connection that stays open, every open after an idle moment replays the -wal file that the last close left behind."""

    @staticmethod
    def _values():
        conn = _db.get_connection()
        try:
            return [r[0] for r in conn.execute("SELECT a FROM t ORDER BY a")]
        finally:
            conn.close()

    def test_one_connection_outlives_the_callers_and_is_reused(self, file_db):
        _db.get_connection().close()
        holder = _conn._wal_holder
        assert holder.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 0
        _db.get_connection().close()
        assert _conn._wal_holder is holder

    def test_it_follows_a_changed_database_path(self, file_db, monkeypatch, tmp_path):
        _db.get_connection().close()
        monkeypatch.setattr(_db, "DB_PATH", tmp_path / "other.db")
        _db.get_connection().close()
        assert _conn._wal_holder_files[0] == str(tmp_path / "other.db")

    def test_it_does_not_block_a_checkpoint(self, file_db):
        conn = _db.get_connection()
        try:
            conn.execute("INSERT INTO t VALUES (1)")
            conn.commit()
        finally:
            conn.close()
        other = sqlite3.connect(file_db, timeout=0.1)
        try:
            assert other.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
        finally:
            other.close()

    def test_the_swap_gate_closes_it_and_the_next_open_brings_it_back(self, file_db):
        _db.get_connection().close()
        with _db.database_swap_gate(5):
            assert _conn._wal_holder is None
        _db.get_connection().close()
        assert _conn._wal_holder is not None

    def test_deleted_wal_files_never_break_later_opens(self, file_db):
        _db.get_connection().close()
        holder = _conn._wal_holder
        for suffix in ("-wal", "-shm"):
            os.unlink(str(file_db) + suffix)
        subprocess.run([sys.executable, "-c", _OTHER_PROCESS_WRITES, str(file_db)], check=True, timeout=30)
        assert self._values() == [7]
        assert _conn._wal_holder is not holder

    def test_a_replaced_database_file_is_followed(self, file_db, tmp_path):
        _db.get_connection().close()
        replacement = tmp_path / "replacement.db"
        conn = sqlite3.connect(replacement)
        try:
            conn.execute("CREATE TABLE t (a INTEGER)")
            conn.execute("INSERT INTO t VALUES (42)")
            conn.commit()
        finally:
            conn.close()
        for suffix in ("-wal", "-shm"):
            os.unlink(str(file_db) + suffix)
        os.replace(replacement, file_db)
        assert self._values() == [42]

    def test_its_failure_leaves_the_callers_connection_working(self, file_db, monkeypatch, caplog):
        _conn.release_wal_holder()
        real = sqlite3.connect

        def connect(*args, **kwargs):
            if "factory" not in kwargs:
                raise sqlite3.OperationalError("disk I/O error")
            return real(*args, **kwargs)

        monkeypatch.setattr(_conn.sqlite3, "connect", connect)
        with caplog.at_level(logging.WARNING):
            assert self._values() == []
        assert _conn._wal_holder is None
        assert "Could not keep a connection to the database open" in caplog.text

    @pytest.mark.parametrize("held, opens", [(True, 2), (False, 1)])
    def test_not_a_database_is_retried_only_after_closing_the_held_connection(self, file_db, monkeypatch, held, opens):
        monkeypatch.setattr(_conn.time, "sleep", lambda seconds: None)
        _db.get_connection().close()
        if not held:
            _conn.release_wal_holder()
        calls = []

        def open_connection():
            calls.append(_conn._wal_holder)
            error = sqlite3.DatabaseError("file is not a database")
            error.sqlite_errorname = "SQLITE_NOTADB"
            raise error

        with pytest.raises(sqlite3.DatabaseError, match="not a database"):
            _conn.open_with_retry(open_connection)
        assert len(calls) == opens and calls[-1] is None

    def test_not_a_database_is_retried_when_another_thread_closed_the_held_connection(self, file_db, monkeypatch):
        monkeypatch.setattr(_conn.time, "sleep", lambda seconds: None)
        _db.get_connection().close()
        failures = [1]

        def open_connection():
            if not failures:
                return "opened"
            failures.pop()
            _conn.release_wal_holder()
            error = sqlite3.DatabaseError("file is not a database")
            error.sqlite_errorname = "SQLITE_NOTADB"
            raise error

        assert _conn.open_with_retry(open_connection) == "opened"


def _short_read():
    error = _io_error()
    error.sqlite_errorname = "SQLITE_IOERR_SHORT_READ"
    return error


@pytest.mark.db
class TestShortReadDiagnostics:
    @pytest.fixture(autouse=True)
    def _fresh_state(self, monkeypatch):
        monkeypatch.setattr(io_diagnostics, "_last_dump", None)
        monkeypatch.setattr(io_diagnostics, "_report_next_open", False)
        monkeypatch.setattr(_conn.time, "sleep", lambda seconds: None)

    def _fail_insert(self, conn):
        with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
            conn.execute("INSERT INTO t VALUES (?)", (123456,))

    @pytest.mark.parametrize("fetch", [
        lambda cursor: [cursor.fetchone() for _ in range(5000)], lambda cursor: cursor.fetchmany(5000),
        lambda cursor: cursor.fetchall(), lambda cursor: list(cursor),
    ], ids=["fetchone", "fetchmany", "fetchall", "iteration"])
    def test_a_short_read_while_rows_are_fetched_is_dumped(self, file_db, monkeypatch, caplog, fetch):
        dumped = []
        monkeypatch.setattr(io_diagnostics, "dump_short_read", lambda statement, *args: dumped.append(statement))
        writer = _db.get_connection()
        reader = None
        try:
            writer.execute("PRAGMA wal_autocheckpoint=0").close()
            writer.execute("CREATE TABLE big (v TEXT)")
            writer.executemany("INSERT INTO big VALUES (?)", [("x" * 2000,)] * 4000)
            writer.commit()
            reader = _db.get_connection()
            reader.execute("PRAGMA cache_size=10").close()
            cursor = reader.execute("SELECT v FROM big")
            os.truncate(f"{file_db}-wal", os.path.getsize(f"{file_db}-wal") // 2)
            with caplog.at_level(logging.WARNING, logger="db.connection"), pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
                fetch(cursor)
        finally:
            for conn in (reader, writer):
                if conn:
                    conn.close()
        assert dumped == ["SELECT v FROM big"]
        assert sum("SQLITE_IOERR_SHORT_READ" in r.getMessage() for r in caplog.records) == 1

    @pytest.mark.parametrize("end, action", [("rollback", "in rollback for"), ("close", "in rollback on close for")])
    def test_a_short_read_while_rolling_back_is_dumped(self, monkeypatch, caplog, end, action):
        dumped = []
        monkeypatch.setattr(io_diagnostics, "dump_short_read", lambda statement, *args: dumped.append(statement))

        class RollbackFails(sqlite3.Connection):
            def rollback(self):
                error = sqlite3.OperationalError("disk I/O error")
                error.sqlite_errorname = "SQLITE_IOERR_SHORT_READ"
                raise error

        class Failing(_conn._RetryingConnection, RollbackFails):
            pass

        conn = sqlite3.connect(":memory:", factory=Failing)
        try:
            conn.execute("CREATE TABLE t (v INTEGER)")
            conn.execute("INSERT INTO t VALUES (1)")
            with caplog.at_level(logging.WARNING, logger="db.connection"):
                if end == "close":
                    conn.close()
                else:
                    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
                        conn.rollback()
        finally:
            sqlite3.Connection.close(conn)
        assert len(dumped) == 1
        assert any(action in r.getMessage() for r in caplog.records)

    @staticmethod
    def _lines(caplog):
        return [r.getMessage() for r in caplog.records if r.name == "db.io_diagnostics"]

    @pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="needs /proc")
    def test_one_dump_per_burst_then_one_report_on_the_next_open(self, file_db, monkeypatch, caplog):
        holder = _db.get_connection()
        child = subprocess.Popen(
            [sys.executable, "-c", "import sqlite3, sys; c = sqlite3.connect(sys.argv[1]); c.execute('SELECT * FROM t').fetchall(); "
             "print(1, flush=True); sys.stdin.read()", str(file_db)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )
        try:
            assert child.stdout.readline().strip() == "1"
            holder.execute("SELECT * FROM t").fetchall()
            holder.execute("BEGIN IMMEDIATE")
            conn = _db.get_connection()
            try:
                TestDiskIoErrors._fail_statements(self, monkeypatch, times=2, statement="INSERT", error=_short_read)
                with caplog.at_level(logging.WARNING):
                    self._fail_insert(conn)
                    self._fail_insert(conn)
            finally:
                conn.close()
            lines = self._lines(caplog)
            assert all("\n" not in line for line in lines)
            header = [line for line in lines if "statement: INSERT INTO t VALUES (?)" in line]
            assert len(header) == 1 and f"pid={os.getpid()}" in header[0] and "live_connections=" in header[0] and "wal_held=True" in header[0]
            assert not any("123456" in line for line in lines)
            text = "\n".join(lines)
            for name in ("lock.db", "lock.db-wal", "lock.db-shm"):
                assert f"file {name}: inode=" in text
            for pid in (os.getpid(), child.pid):
                assert f"pid {pid} fd " in text and f"pid {pid} map " in text
            assert "child processes: " in text
            assert "open write transactions:" in text and "lock " in text

            caplog.clear()
            with caplog.at_level(logging.WARNING):
                _db.get_connection().close()
                _db.get_connection().close()
            again = self._lines(caplog)
            assert sum("first successful open" in line for line in again) == 1
            assert sum("file lock.db-wal:" in line for line in again) == 1
        finally:
            child.communicate(timeout=30)
            holder.close()

    @pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="needs /proc")
    def test_a_deleted_file_still_held_is_marked(self, file_db, caplog):
        conn = _db.get_connection()
        try:
            conn.execute("SELECT * FROM t").fetchall()
            os.unlink(str(file_db) + "-wal")
            with caplog.at_level(logging.WARNING):
                io_diagnostics.dump_short_read("SELECT 1", lambda: "none", 1)
        finally:
            conn.close()
        assert any("lock.db-wal (deleted): inode=" in line for line in self._lines(caplog))

    def test_another_io_error_dumps_nothing(self, file_db, monkeypatch, caplog):
        conn = _db.get_connection()
        try:
            TestDiskIoErrors._fail_statements(self, monkeypatch, times=1, statement="INSERT")
            with caplog.at_level(logging.WARNING):
                self._fail_insert(conn)
        finally:
            conn.close()
        assert self._lines(caplog) == []

    def test_without_proc_it_logs_what_it_can_and_never_raises(self, file_db, monkeypatch, caplog):
        def missing(*args, **kwargs):
            raise FileNotFoundError

        monkeypatch.setattr(io_diagnostics.os, "listdir", missing)
        monkeypatch.setattr(io_diagnostics.glob, "glob", missing)
        monkeypatch.setattr(io_diagnostics, "open", missing, raising=False)
        with caplog.at_level(logging.WARNING):
            io_diagnostics.dump_short_read("SELECT 1", missing, 0)
            io_diagnostics.after_successful_open()
        assert any("section unavailable: FileNotFoundError" in line for line in self._lines(caplog))


@pytest.mark.db
@pytest.mark.restore_tables("market_pulse_cache", "data_provenance", "alert_state")
class TestLivePriceDeferral:
    TICKER = "ZZDEFER"
    PAIR = "ZZDEFER=X"

    @pytest.fixture(autouse=True)
    def _closed_market(self, monkeypatch):
        monkeypatch.setattr(market_pulse_write, "is_exchange_open", lambda exchange: False)

    @staticmethod
    def _row(ticker):
        conn = _db.get_connection()
        try:
            return conn.execute("SELECT * FROM market_pulse_cache WHERE ticker = ?", (ticker,)).fetchone()
        finally:
            conn.close()

    def _upsert_failing(self, ticker, price, at, error=_LOCKED, **kwargs):
        with patch.object(market_pulse_write.time, "time", lambda: at), \
                patch.object(market_pulse_write, "get_connection", side_effect=error):
            market_pulse_write.upsert_live_price(ticker, ticker, price, 100.0, **kwargs)

    def _upsert_at(self, ticker, price, at, **kwargs):
        with patch.object(market_pulse_write.time, "time", lambda: at):
            market_pulse_write.upsert_live_price(ticker, ticker, price, 100.0, **kwargs)

    @pytest.mark.parametrize("error", [_LOCKED, sqlite3.OperationalError("disk I/O error")])
    def test_a_failed_write_is_stored_later_with_its_own_time(self, deferred_queue, error):
        self._upsert_failing(self.TICKER, 101.0, 1000.0, error=error)
        assert self._row(self.TICKER) is None and len(deferred_queue) == 1
        _conn._run_due_deferred(now=_FOREVER)
        row = self._row(self.TICKER)
        assert (row["price"], row["last_updated"]) == (101.0, 1000.0)
        assert deferred_queue == []

    def test_an_io_error_from_the_commit_is_queued_too(self, deferred_queue, monkeypatch):
        real = _conn._RetryingConnection.commit
        failures = [sqlite3.OperationalError("disk I/O error") for _ in range(2)]

        def commit(conn):
            if failures:
                error = failures.pop()
                error.commit_outcome_unknown = True
                raise error
            return real(conn)

        monkeypatch.setattr(_conn._RetryingConnection, "commit", commit)
        self._upsert_at(self.TICKER, 101.0, 1000.0)
        assert len(deferred_queue) == 1
        _conn._run_due_deferred(now=_FOREVER)
        assert len(deferred_queue) == 1
        _conn._run_due_deferred(now=_FOREVER)
        assert self._row(self.TICKER)["price"] == 101.0

    def test_a_retry_never_replaces_a_newer_row(self, deferred_queue):
        self._upsert_failing(self.TICKER, 101.0, 1000.0)
        self._upsert_at(self.TICKER, 105.0, 2000.0)
        _conn._run_due_deferred(now=_FOREVER)
        assert self._row(self.TICKER)["price"] == 105.0

    def test_a_retry_never_replaces_a_newer_quote_time(self, deferred_queue):
        self._upsert_failing(self.TICKER, 101.0, 1000.0, quote_time=900.0)
        self._upsert_at(self.TICKER, 105.0, 999.0, quote_time=950.0)
        _conn._run_due_deferred(now=_FOREVER)
        assert self._row(self.TICKER)["price"] == 105.0

    def test_a_retry_never_replaces_a_newer_exchange_rate(self, deferred_queue):
        self._upsert_failing(self.PAIR, 1.1, 1000.0)
        db_helpers.upsert_fx_quote(self.PAIR, 1.3, 2000.0)
        conn = _db.get_connection()
        try:
            conn.execute("UPDATE market_pulse_cache SET last_updated = 500 WHERE ticker = ?", (self.PAIR,))
            conn.commit()
        finally:
            conn.close()
        _conn._run_due_deferred(now=_FOREVER)
        row = self._row(self.PAIR)
        assert (row["price"], row["fx_rate"], row["fx_updated_at"]) == (1.1, 1.3, 2000.0)

    def test_a_caller_connection_is_not_deferred(self, deferred_queue, caplog):
        conn = _db.get_connection()
        conn.close()
        market_pulse_write.upsert_live_price(self.TICKER, self.TICKER, 101.0, 100.0, conn=conn)
        assert deferred_queue == []
        assert "Failed to upsert live price" in caplog.text
