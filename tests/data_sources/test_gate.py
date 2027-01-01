"""ProviderGate: pacing without a lock held while sleeping, breaker, persisted cooldown, bounded stats queue and call log."""
import queue
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from data_sources import gate as gate_module
from data_sources.gate import BreakerOpenError, GateBusyError, ProviderGate
from db.database import get_connection

pytestmark = pytest.mark.restore_tables("data_source_state", "data_source_call_stats", "data_source_call_log")


def _rows(sql, args=()):
    conn = get_connection()
    try:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


@pytest.fixture(autouse=True)
def _clean_tables():
    conn = get_connection()
    try:
        for table in ("data_source_state", "data_source_call_stats", "data_source_call_log"):
            conn.execute("DELETE FROM %s" % table)
        conn.commit()
    finally:
        conn.close()
    yield
    gate_module.flush()


class TestPacing:
    def test_second_thread_gets_its_slot_while_the_first_sleeps(self):
        gate = ProviderGate("t_pace", cooldown_seconds=1, min_interval_seconds=3.0)
        gate.pace()
        first_done = threading.Event()
        threading.Thread(target=lambda: (gate.pace(), first_done.set()), daemon=True).start()
        time.sleep(0.1)
        assert not first_done.is_set()
        assert gate._pace_lock.acquire(timeout=2), "pace() sleeps while holding its lock"
        gate._pace_lock.release()
        assert first_done.wait(10)

    def test_slots_are_spaced_by_the_interval(self):
        gate = ProviderGate("t_pace2", cooldown_seconds=1, min_interval_seconds=0.15)
        stamps = []
        start = time.monotonic()
        threads = [threading.Thread(target=lambda: (gate.pace(), stamps.append(time.monotonic()))) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        stamps.sort()
        assert len(stamps) == 3
        assert stamps[1] - start >= 0.14 and stamps[2] - start >= 0.29

    def test_no_interval_never_sleeps(self):
        gate = ProviderGate("t_pace3", cooldown_seconds=1)
        start = time.monotonic()
        for _ in range(50):
            gate.pace()
        assert time.monotonic() - start < 2


class TestPaceInterval:
    def test_interval_overrides_the_gate_default(self):
        gate = ProviderGate("t_iv", cooldown_seconds=1, min_interval_seconds=5.0)
        start = time.monotonic()
        gate.pace(0.0)
        gate.pace(0.0)
        assert time.monotonic() - start < 1

    def test_interval_spaces_the_next_slot(self):
        gate = ProviderGate("t_iv2", cooldown_seconds=1)
        gate.pace(0.2)
        start = time.monotonic()
        gate.pace(0.2)
        assert time.monotonic() - start >= 0.18


class TestConcurrency:
    def test_second_caller_waits_then_enters_after_release(self):
        gate = ProviderGate("t_conc", cooldown_seconds=1)
        entered = threading.Event()
        release = threading.Event()
        second_in = threading.Event()

        def first():
            with gate.concurrency(1, 5):
                entered.set()
                release.wait(5)

        def second():
            with gate.concurrency(1, 5):
                second_in.set()

        threading.Thread(target=first, daemon=True).start()
        assert entered.wait(5)
        t2 = threading.Thread(target=second, daemon=True)
        t2.start()
        assert not second_in.wait(0.2)
        release.set()
        assert second_in.wait(5)
        t2.join(5)

    def test_timeout_raises_gate_busy(self):
        gate = ProviderGate("t_conc2", cooldown_seconds=1)
        with gate.concurrency(1, 5):
            with pytest.raises(GateBusyError):
                with gate.concurrency(1, 0.1):
                    pass

    def test_a_released_slot_is_reusable_and_failures_release_it(self):
        gate = ProviderGate("t_conc3", cooldown_seconds=1)
        with pytest.raises(RuntimeError):
            with gate.concurrency(1, 1):
                raise RuntimeError("boom")
        with gate.concurrency(1, 0.1):
            pass

    def test_limit_zero_never_blocks(self):
        gate = ProviderGate("t_conc4", cooldown_seconds=1)
        with gate.concurrency(0, 0.01), gate.concurrency(0, 0.01), gate.concurrency(0, 0.01):
            pass

    def test_a_waiting_caller_does_not_block_the_pace_lock(self):
        gate = ProviderGate("t_conc5", cooldown_seconds=1)
        with gate.concurrency(1, 5):
            waiter = threading.Thread(target=lambda: _swallow(gate), daemon=True)
            waiter.start()
            time.sleep(0.1)
            start = time.monotonic()
            gate.pace(0.0)
            assert time.monotonic() - start < 0.5
        waiter.join(5)


def _swallow(gate):
    try:
        with gate.concurrency(1, 0.5):
            pass
    except GateBusyError:
        pass


class TestRowsInStats:
    def test_rows_are_summed_per_day_and_interface(self):
        gate = ProviderGate("t_rows", cooldown_seconds=1)
        gate.record_call("ipv4", "ok", rows=40)
        gate.record_call("ipv4", "ok", rows=2)
        gate.record_call("ipv4", "failed")
        assert gate_module.flush()
        assert _rows("SELECT rows FROM data_source_call_stats WHERE source = 't_rows'")[0]["rows"] == 42
        assert [r["rows"] for r in _rows("SELECT rows FROM data_source_call_log WHERE source = 't_rows' ORDER BY id")] == [40, 2, 0]


class TestBreaker:
    def test_fail_fast_while_cooling_and_waiters_released_after(self):
        gate = ProviderGate("t_brk", cooldown_seconds=1.5)
        gate.raise_if_cooling()
        assert gate.trip("429") is True
        assert gate.cooling
        with pytest.raises(BreakerOpenError) as excinfo:
            gate.raise_if_cooling()
        assert str(excinfo.value) == "t_brk cooldown open; request not sent"
        assert gate.wait_ready(timeout=0.05) is False
        assert gate.wait_ready(timeout=10) is True
        assert not gate.cooling
        gate.raise_if_cooling()

    def test_only_the_first_concurrent_trip_returns_true(self):
        gate = ProviderGate("t_trip", cooldown_seconds=2)
        barrier = threading.Barrier(8)
        results = []

        def worker():
            barrier.wait()
            results.append(gate.trip("429"))

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        assert results.count(True) == 1
        assert gate.trips == 1
        gate.wait_ready(10)
        assert gate.trip("429") is True
        assert gate.trips == 2

    def test_trips_since_ok_grows_with_each_pause_and_a_success_clears_it(self):
        gate = ProviderGate("t_since_ok", cooldown_seconds=0.02)
        for expected in (1, 2):
            assert gate.trip("429")
            assert gate.trips_since_ok == expected
            assert gate.wait_ready(10)
        gate.record_call("ipv4", "rate_limited")
        assert gate.trips_since_ok == 2
        gate.record_call("ipv4", "ok")
        assert gate.trips_since_ok == 0 and gate.trips == 2

    def test_waiters_block_on_the_event_until_reset(self):
        gate = ProviderGate("t_wait", cooldown_seconds=1)
        gate.trip("429")
        released = []
        waiter = threading.Thread(target=lambda: released.append(gate.wait_ready(timeout=10)))
        waiter.start()
        waiter.join(10)
        assert released == [True]


class TestPersistedCooldown:
    def test_new_instance_starts_closed_and_reopens(self):
        first = ProviderGate("t_persist", cooldown_seconds=4, persist_cooldown=True)
        assert first.trip("captcha")
        assert gate_module.flush()
        row = _rows("SELECT * FROM data_source_state WHERE source = 't_persist'")[0]
        assert row["reason"] == "captcha" and row["consecutive_refusals"] == 1 and row["cooldown_until"]
        second = ProviderGate("t_persist", cooldown_seconds=4, persist_cooldown=True)
        assert second.cooling
        assert second.trip("captcha") is False
        assert second.wait_ready(timeout=10)

    def test_stored_cooldown_is_read_on_first_use_not_at_construction(self, monkeypatch):
        reads = []
        monkeypatch.setattr(gate_module.store, "get_state", lambda source: reads.append(source))
        gate = ProviderGate("t_lazy", cooldown_seconds=1, persist_cooldown=True)
        assert reads == []
        assert not gate.cooling
        assert not gate.cooling
        assert reads == ["t_lazy"]

    def test_a_cooldown_another_process_stored_is_honoured_after_the_reread_interval(self, monkeypatch):
        gate = ProviderGate("t_other_process", cooldown_seconds=1, persist_cooldown=True)
        assert not gate.cooling
        until = (datetime.now(timezone.utc) + timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
        monkeypatch.setattr(gate_module.store, "get_state", lambda source: {"consecutive_refusals": 1, "cooldown_until": until})
        assert not gate.cooling
        gate._last_reread -= gate_module.STORED_COOLDOWN_REREAD_SECS
        assert gate.cooling
        with pytest.raises(BreakerOpenError):
            gate.raise_if_cooling()

    def test_the_first_call_after_a_pause_is_not_refused_by_the_stored_end_time(self, monkeypatch):
        """The stored end is a whole second; a reread right after the release must not find it still ahead."""
        gate = ProviderGate("t_same_end", cooldown_seconds=0.3, persist_cooldown=True)
        monkeypatch.setattr(gate_module, "STORED_COOLDOWN_REREAD_SECS", 0.0)
        while not 0.05 < time.time() % 1 < 0.35:
            time.sleep(0.01)
        assert gate.trip("429")
        assert gate_module.flush()
        assert gate.wait_ready(timeout=10)
        gate.raise_if_cooling()

    def test_a_stale_reset_thread_does_not_reopen_a_newer_cooldown(self):
        gate = ProviderGate("t_stale", cooldown_seconds=0.2)
        old = gate._ready
        assert gate.trip("x")
        gate._ready = threading.Event()
        assert old.wait(timeout=10)
        assert not gate._ready.is_set()

    def test_expired_stored_cooldown_starts_open(self):
        past = (datetime.now(timezone.utc) - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
        conn = get_connection()
        try:
            conn.execute("INSERT INTO data_source_state (source, cooldown_until, reason, consecutive_refusals) VALUES ('t_old', ?, 'x', 2)", (past,))
            conn.commit()
        finally:
            conn.close()
        assert not ProviderGate("t_old", cooldown_seconds=1, persist_cooldown=True).cooling

    def test_refusals_accumulate_and_success_resets_them(self):
        gate = ProviderGate("t_ref", cooldown_seconds=0.05, persist_cooldown=True)
        gate.trip("a")
        gate.wait_ready(10)
        gate.trip("b")
        assert gate_module.flush()
        assert _rows("SELECT consecutive_refusals FROM data_source_state WHERE source = 't_ref'")[0]["consecutive_refusals"] == 2
        gate.wait_ready(10)
        gate.record_call("ipv4", "ok")
        assert gate_module.flush()
        row = _rows("SELECT * FROM data_source_state WHERE source = 't_ref'")[0]
        assert row["consecutive_refusals"] == 0 and row["last_success_at"]

    def test_success_stamps_are_throttled_and_not_written_by_the_caller(self):
        gate = ProviderGate("t_thr", cooldown_seconds=1, persist_cooldown=True)
        before = _rows("SELECT COUNT(*) AS n FROM data_source_state")[0]["n"]
        gate.record_call("ipv4", "ok")
        gate.record_call("ipv4", "ok")
        assert gate_module.flush()
        assert _rows("SELECT COUNT(*) AS n FROM data_source_state")[0]["n"] == before + 1

    def test_non_persisting_gate_writes_no_state(self):
        gate = ProviderGate("t_mem", cooldown_seconds=0.05)
        gate.trip("a")
        gate.record_call("ipv4", "ok")
        assert gate_module.flush()
        assert _rows("SELECT * FROM data_source_state WHERE source = 't_mem'") == []


class TestStatsAndLog:
    def test_counts_and_log_rows(self):
        gate = ProviderGate("t_stats", cooldown_seconds=1)
        gate.record_call("ipv4", "ok", dataset="quote_snapshot", job_id="job_a", action_context="quote AAPL")
        gate.record_call("ipv4", "ok")
        gate.record_call("ipv4", "rate_limited", lib_logged_errors=2)
        gate.record_call("ipv6", "failed", lib_logged_errors=1)
        assert gate_module.flush()
        stats = {r["interface"]: r for r in _rows("SELECT * FROM data_source_call_stats WHERE source = 't_stats'")}
        assert (stats["ipv4"]["calls"], stats["ipv4"]["ok"], stats["ipv4"]["rate_limited"], stats["ipv4"]["failed"], stats["ipv4"]["lib_logged_errors"]) == (3, 2, 1, 0, 2)
        assert (stats["ipv6"]["calls"], stats["ipv6"]["ok"], stats["ipv6"]["failed"], stats["ipv6"]["lib_logged_errors"]) == (1, 0, 1, 1)
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        assert stats["ipv4"]["date"] == today
        log = _rows("SELECT * FROM data_source_call_log WHERE source = 't_stats' ORDER BY id")
        assert [r["status"] for r in log] == ["ok", "ok", "rate_limited", "failed"]
        first = log[0]
        assert (first["job_id"], first["action_context"], first["dataset"], first["date"]) == ("job_a", "quote AAPL", "quote_snapshot", today)
        assert first["call_time"][:10] == today and len(first["call_time"]) == 19
        assert log[2]["lib_logged_errors"] == 2

    def test_unknown_status_is_rejected(self):
        with pytest.raises(ValueError):
            ProviderGate("t_bad", cooldown_seconds=1).record_call("ipv4", "429")

    def test_job_id_defaults_to_the_calling_job(self, monkeypatch):
        monkeypatch.setattr("notifications.notification_engine.current_job_source", lambda: "running_job")
        ProviderGate("t_job", cooldown_seconds=1).record_call("ipv4", "ok")
        assert gate_module.flush()
        assert _rows("SELECT job_id FROM data_source_call_log WHERE source = 't_job'")[0]["job_id"] == "running_job"

    @pytest.mark.parametrize("commit_failed,stored", [(False, 1), (True, 0)])
    def test_a_record_hit_by_a_disk_error_is_stored_once_unless_its_commit_failed(self, monkeypatch, commit_failed, stored):
        real, calls = gate_module.store.record_call, []

        def flaky(*args):
            calls.append(args)
            if len(calls) == 1:
                error = sqlite3.OperationalError("disk I/O error")
                error.commit_outcome_unknown = commit_failed
                raise error
            return real(*args)

        monkeypatch.setattr(gate_module.store, "record_call", flaky)
        monkeypatch.setattr(gate_module, "STORE_RETRY_SECS", 0)
        ProviderGate("t_io", cooldown_seconds=1).record_call("ipv4", "ok")
        assert gate_module.flush()
        assert len(_rows("SELECT * FROM data_source_call_log WHERE source = 't_io'")) == stored
        assert len(calls) == 1 + stored

    @pytest.mark.parametrize("message", ["disk I/O error", "database is locked"])
    def test_a_record_is_not_repeated_when_get_connection_has_retried_already(self, monkeypatch, message):
        calls = []

        def failing(*args):
            calls.append(args)
            error = sqlite3.OperationalError(message)
            error.opening_was_retried = "disk" in message
            raise error

        monkeypatch.setattr(gate_module.store, "record_call", failing)
        ProviderGate("t_io2", cooldown_seconds=1).record_call("ipv4", "ok")
        assert gate_module.flush()
        assert len(calls) == 1

    def test_full_queue_drops_the_record_without_blocking(self, monkeypatch):
        monkeypatch.setattr(gate_module, "_queue", queue.Queue(maxsize=1))
        monkeypatch.setattr(gate_module, "_writer_started", True)
        monkeypatch.setattr(gate_module, "_dropped", 0)
        gate = ProviderGate("t_full", cooldown_seconds=1)
        start = time.monotonic()
        for _ in range(5):
            gate.record_call("ipv4", "ok")
        assert time.monotonic() - start < 5
        assert gate_module._queue.qsize() == 1
        assert gate_module.dropped_records() == 4
        gate_module._queue.get_nowait()
        gate_module._queue.task_done()  # teardown flushes this queue and would wait out its timeout

    def test_call_log_prune_keeps_eight_days_and_never_prunes_stats(self, monkeypatch):
        old = (datetime.now(timezone.utc) - timedelta(days=9)).strftime("%Y-%m-%d")
        recent = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%d")
        conn = get_connection()
        try:
            for day in (old, recent):
                conn.execute("INSERT INTO data_source_call_log (call_time, date, source, interface, status) VALUES (?, ?, 't_prune', 'ipv4', 'ok')", (day + " 10:00:00", day))
                conn.execute("INSERT INTO data_source_call_stats (date, source, interface, calls, ok) VALUES (?, 't_prune', 'ipv4', 1, 1)", (day,))
            conn.commit()
        finally:
            conn.close()
        monkeypatch.setattr(gate_module, "_last_prune", 0.0)
        ProviderGate("t_prune", cooldown_seconds=1).record_call("ipv4", "ok")
        assert gate_module.flush()
        assert [r["date"] for r in _rows("SELECT date FROM data_source_call_log WHERE source = 't_prune' AND date IN (?, ?)", (old, recent))] == [recent]
        assert len(_rows("SELECT * FROM data_source_call_stats WHERE source = 't_prune' AND date IN (?, ?)", (old, recent))) == 2

    def test_prune_runs_at_most_once_per_interval(self, monkeypatch):
        calls = []
        monkeypatch.setattr(gate_module.store, "prune_call_log", lambda cutoff: calls.append(cutoff) or 0)
        monkeypatch.setattr(gate_module, "_last_prune", 0.0)
        gate = ProviderGate("t_once", cooldown_seconds=1)
        for _ in range(3):
            gate.record_call("ipv4", "ok")
        assert gate_module.flush()
        assert len(calls) == 1


def test_the_writer_is_flushed_at_exit(monkeypatch):
    registered = []
    monkeypatch.setattr(gate_module, "_writer_started", False)
    monkeypatch.setattr(gate_module, "_writer", lambda: None)
    monkeypatch.setattr(gate_module.atexit, "register", registered.append)
    gate_module._ensure_writer()
    assert registered == [gate_module.flush]
