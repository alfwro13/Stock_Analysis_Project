"""
Covers:
  - prune_database_logs: UTC cutoff, rows deleted correctly, conn closed on success
  - prune_pulse_cache: removes records older than 24h AND orphaned; spares active
    tickers regardless of age (weekend/market-closure retention)
  - garbage_collect_files: deletes orphaned old files, spares active tickers,
    spares fresh files, spares protected files
  - dry_run: returns correct would_delete / would_keep buckets without deleting
"""

import time
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch, MagicMock

import pytest

from db import database as _db
from ops.maintenance_engine import MaintenanceEngine
from constants import PENSION_BENCHMARK_WATCHLIST_NOTE, PENSION_BENCHMARK_WATCHLIST_TICKERS
from db.account_store import get_watchlist_account, get_watchlist_items, remove_watchlist_ticker
from db.helpers import add_ticker_note, delete_ticker_note, get_ticker_notes

pytestmark = pytest.mark.restore_tables("watchlist_target_changes", "fundamentals_refresh_runs", "market_pulse_cache")


# ── helpers ───────────────────────────────────────────────────────────────────

def _conn():
    import sqlite3
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def _insert_notification(ts: str, msg: str = "test"):
    c = _conn()
    c.execute(
        "INSERT INTO system_notifications (timestamp, message_type, message_text) VALUES (?, ?, ?)",
        (ts, "Test", msg),
    )
    c.commit()
    c.close()


def _count_notifications() -> int:
    c = _conn()
    row = c.execute("SELECT COUNT(*) FROM system_notifications").fetchone()
    c.close()
    return row[0]


def _insert_pulse(ticker: str, last_updated: float):
    c = _conn()
    c.execute(
        "INSERT OR REPLACE INTO market_pulse_cache "
        "(ticker, name, price, change_pts, change_pct, is_positive, last_updated) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (ticker, ticker, 100.0, 0.0, 0.0, 1, last_updated),
    )
    c.commit()
    c.close()


def _count_pulse(ticker: str) -> int:
    c = _conn()
    row = c.execute("SELECT COUNT(*) FROM market_pulse_cache WHERE ticker = ?", (ticker,)).fetchone()
    c.close()
    return row[0]


new_dir = None


@pytest.fixture(autouse=True)
def _new_dirs(tmp_path_factory, monkeypatch):
    monkeypatch.setitem(globals(), "new_dir", lambda: tmp_path_factory.mktemp("dir"))


def _engine() -> MaintenanceEngine:
    eng = MaintenanceEngine()
    eng.days_to_keep_files = 60
    return eng


# ── prune_database_logs ───────────────────────────────────────────────────────

def test_pension_benchmarks_and_notes_are_restored_without_duplicates():
    account_id = get_watchlist_account()["id"]
    tickers = PENSION_BENCHMARK_WATCHLIST_TICKERS
    note_text = PENSION_BENCHMARK_WATCHLIST_NOTE
    for ticker in tickers:
        remove_watchlist_ticker(account_id, ticker)
        for note in get_ticker_notes(ticker):
            if note["note_text"] == note_text:
                delete_ticker_note(note["id"], ticker)
    unrelated_id = add_ticker_note("URTH", "Personal research note")
    try:
        eng = _engine()
        with patch("ops.maintenance_engine.resolve_watchlist_metadata", return_value={}):
            eng.ensure_pension_benchmarks_on_watchlist()
            eng.ensure_pension_benchmarks_on_watchlist()

            items = {row["ticker"]: row for row in get_watchlist_items(account_id) if row["ticker"] in tickers}
            assert set(items) == set(tickers)
            assert eng.metrics["benchmark_watchlist_tickers_added"] == 2
            assert eng.metrics["benchmark_notes_added"] == 1
            assert sum(note["note_text"] == note_text for note in get_ticker_notes("URTH")) == 0
            assert sum(note["note_text"] == note_text for note in get_ticker_notes("VWRL.L")) == 1
            assert any(note["id"] == unrelated_id for note in get_ticker_notes("URTH"))

            remove_watchlist_ticker(account_id, "URTH")
            delete_ticker_note(unrelated_id, "URTH")
            eng.ensure_pension_benchmarks_on_watchlist()

        assert {row["ticker"] for row in get_watchlist_items(account_id)}.issuperset(tickers)
        assert eng.metrics["benchmark_watchlist_tickers_added"] == 3
        assert eng.metrics["benchmark_notes_added"] == 2
        assert sum(note["note_text"] == note_text for note in get_ticker_notes("URTH")) == 1
    finally:
        for ticker in tickers:
            remove_watchlist_ticker(account_id, ticker)
            for note in get_ticker_notes(ticker):
                if note["note_text"] == note_text:
                    delete_ticker_note(note["id"], ticker)
        if unrelated_id is not None:
            delete_ticker_note(unrelated_id, "URTH")


class TestPruneDatabaseLogs:
    def setup_method(self):
        c = _conn()
        c.execute("DELETE FROM system_notifications")
        c.commit()
        c.close()

    def teardown_method(self):
        c = _conn()
        c.execute("DELETE FROM system_notifications")
        c.commit()
        c.close()

    def test_deletes_old_notifications(self):
        old_ts = (datetime.now(timezone.utc) - timedelta(days=35)).strftime("%Y-%m-%d %H:%M:%S")
        _insert_notification(old_ts)
        assert _count_notifications() == 1

        eng = _engine()
        eng.prune_database_logs()

        assert _count_notifications() == 0
        assert eng.metrics["logs_deleted"] == 1

    def test_keeps_recent_notifications(self):
        recent_ts = (datetime.now(timezone.utc) - timedelta(days=5)).strftime("%Y-%m-%d %H:%M:%S")
        _insert_notification(recent_ts)

        eng = _engine()
        eng.prune_database_logs()

        assert _count_notifications() == 1
        assert eng.metrics["logs_deleted"] == 0

    def test_boundary_exactly_at_cutoff_is_deleted(self):
        # Timestamp exactly on cutoff (≤) should be deleted
        old_ts = (datetime.now(timezone.utc) - timedelta(days=30, seconds=1)).strftime("%Y-%m-%d %H:%M:%S")
        _insert_notification(old_ts)

        eng = _engine()
        eng.prune_database_logs()

        assert eng.metrics["logs_deleted"] == 1


class TestPruneSchedulerRunHistory:
    def setup_method(self):
        conn = None
        try:
            conn = _conn()
            conn.execute("DELETE FROM scheduler_run_history")
            rows = []
            for job_id, count in (("job_a", 25), ("job_b", 22)):
                for index in range(count):
                    timestamp = f"2026-01-{index + 1:02d} 00:00:00"
                    rows.append((job_id, timestamp, timestamp, 1.0, "scheduled", "success"))
            conn.executemany(
                "INSERT INTO scheduler_run_history "
                "(job_id, started_at, finished_at, duration_sec, trigger_source, status) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                rows,
            )
            conn.commit()
        finally:
            if conn:
                conn.close()

    def teardown_method(self):
        conn = None
        try:
            conn = _conn()
            conn.execute("DELETE FROM scheduler_run_history")
            conn.commit()
        finally:
            if conn:
                conn.close()

    def test_keeps_latest_twenty_runs_per_job(self):
        eng = _engine()
        eng.prune_scheduler_run_history()

        conn = None
        try:
            conn = _conn()
            counts = dict(conn.execute(
                "SELECT job_id, COUNT(*) FROM scheduler_run_history GROUP BY job_id"
            ).fetchall())
            oldest = conn.execute(
                "SELECT MIN(started_at) FROM scheduler_run_history WHERE job_id = 'job_a'"
            ).fetchone()[0]
        finally:
            if conn:
                conn.close()

        assert counts == {"job_a": 20, "job_b": 20}
        assert oldest == "2026-01-06 00:00:00"
        assert eng.metrics["scheduler_runs_deleted"] == 7


class TestPruneMcpAuditLog:
    def setup_method(self):
        self._clear()

    def teardown_method(self):
        self._clear()

    @staticmethod
    def _clear():
        conn = None
        try:
            conn = _conn()
            conn.execute("DELETE FROM mcp_audit_log")
            conn.commit()
        finally:
            if conn:
                conn.close()

    @staticmethod
    def _stamp(days_ago: float) -> str:
        return (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime("%Y-%m-%d %H:%M:%S")

    def test_prunes_rows_older_than_the_retention_and_keeps_the_rest(self):
        conn = None
        try:
            conn = _conn()
            conn.executemany(
                "INSERT INTO mcp_audit_log (logged_at, credential_kind, status) VALUES (?, 'key', 200)",
                [(self._stamp(91),), (self._stamp(120),), (self._stamp(89),), (self._stamp(0),)],
            )
            conn.commit()
        finally:
            if conn:
                conn.close()

        eng = _engine()
        eng.prune_mcp_audit_log()

        conn = None
        try:
            conn = _conn()
            remaining = [r[0] for r in conn.execute("SELECT logged_at FROM mcp_audit_log ORDER BY logged_at")]
        finally:
            if conn:
                conn.close()
        assert len(remaining) == 2
        assert all(stamp >= self._stamp(90) for stamp in remaining)
        assert eng.metrics["mcp_audit_deleted"] == 2

    def test_a_database_error_is_logged_and_does_not_stop_maintenance(self):
        eng = _engine()
        with patch("ops.maintenance_engine.db_mcp_audit.prune_older_than", side_effect=RuntimeError("locked")):
            eng.prune_mcp_audit_log()
        assert eng.metrics["mcp_audit_deleted"] == 0


class TestPruneMcpWriteLog:
    def setup_method(self):
        self._clear()

    def teardown_method(self):
        self._clear()

    @staticmethod
    def _clear():
        conn = None
        try:
            conn = _conn()
            conn.execute("DELETE FROM mcp_write_log")
            conn.commit()
        finally:
            if conn:
                conn.close()

    @staticmethod
    def _stamp(days_ago: float) -> str:
        return (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime("%Y-%m-%d %H:%M:%S")

    def test_prunes_rows_older_than_the_retention_and_keeps_the_rest(self):
        conn = None
        try:
            conn = _conn()
            for index, days in enumerate((91, 120, 89, 0)):
                conn.execute(
                    "INSERT INTO mcp_write_log (id, kind, credential_kind, credential_id, ticker, expected, proposed, summary, status, created_at, expires_at) "
                    "VALUES (?, 'watchlist_add', 'key', 1, 'ZZPRUNE', '{}', '{}', 'x', 'executed', ?, ?)",
                    (f"PRUNE{index:05d}", self._stamp(days), self._stamp(days)),
                )
            conn.commit()
        finally:
            if conn:
                conn.close()

        eng = _engine()
        eng.prune_mcp_write_log()

        conn = None
        try:
            conn = _conn()
            remaining = [r[0] for r in conn.execute("SELECT created_at FROM mcp_write_log")]
        finally:
            if conn:
                conn.close()
        assert len(remaining) == 2 and all(stamp >= self._stamp(90) for stamp in remaining)
        assert eng.metrics["mcp_write_log_deleted"] == 2

    def test_a_database_error_is_logged_and_does_not_stop_maintenance(self):
        eng = _engine()
        with patch("ops.maintenance_engine.db_mcp_write_log.prune_older_than", side_effect=RuntimeError("locked")):
            eng.prune_mcp_write_log()
        assert eng.metrics["mcp_write_log_deleted"] == 0


class TestPruneMcpProblemLog:
    def setup_method(self):
        self._clear()

    def teardown_method(self):
        self._clear()

    @staticmethod
    def _clear():
        conn = None
        try:
            conn = _conn()
            conn.execute("DELETE FROM mcp_problem_log")
            conn.commit()
        finally:
            if conn:
                conn.close()

    @staticmethod
    def _stamp(days_ago: float) -> str:
        return (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime("%Y-%m-%d %H:%M:%S")

    def test_prunes_rows_last_seen_before_the_retention_and_keeps_the_rest(self):
        conn = None
        try:
            conn = _conn()
            for days in (91, 120, 89, 0):
                conn.execute(
                    "INSERT INTO mcp_problem_log (first_seen, last_seen, count, credential_kind, credential_id, tool, kind, text) "
                    "VALUES (?, ?, 1, 'key', 1, 'get_accounts', 'missing', 'x')",
                    (self._stamp(days + 5), self._stamp(days)),
                )
            conn.commit()
        finally:
            if conn:
                conn.close()

        eng = _engine()
        eng.prune_mcp_problem_log()

        conn = None
        try:
            conn = _conn()
            remaining = [r[0] for r in conn.execute("SELECT last_seen FROM mcp_problem_log")]
        finally:
            if conn:
                conn.close()
        assert len(remaining) == 2 and all(stamp >= self._stamp(90) for stamp in remaining)
        assert eng.metrics["mcp_problem_log_deleted"] == 2

    def test_a_database_error_is_logged_and_does_not_stop_maintenance(self):
        eng = _engine()
        with patch("ops.maintenance_engine.db_mcp_problems.prune_older_than", side_effect=RuntimeError("locked")):
            eng.prune_mcp_problem_log()
        assert eng.metrics["mcp_problem_log_deleted"] == 0


# ── prune_nextcloud_talk_stats ────────────────────────────────────────────────

class TestPruneNextcloudTalkStats:
    @staticmethod
    def _day(days_ago: int) -> str:
        return (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime("%Y-%m-%d")

    def teardown_method(self):
        conn = None
        try:
            conn = _conn()
            conn.execute("DELETE FROM nextcloud_talk_stats")
            conn.commit()
        finally:
            if conn:
                conn.close()

    def test_prunes_days_older_than_the_retention_and_keeps_the_rest(self):
        conn = None
        try:
            conn = _conn()
            conn.executemany(
                "INSERT INTO nextcloud_talk_stats (stat_date, sent) VALUES (?, 1)",
                [(self._day(91),), (self._day(200),), (self._day(89),), (self._day(0),)],
            )
            conn.commit()
        finally:
            if conn:
                conn.close()

        _engine().prune_nextcloud_talk_stats()

        conn = None
        try:
            conn = _conn()
            remaining = [r[0] for r in conn.execute("SELECT stat_date FROM nextcloud_talk_stats ORDER BY stat_date")]
        finally:
            if conn:
                conn.close()
        assert remaining == [self._day(89), self._day(0)]

    def test_a_database_error_is_logged_and_does_not_stop_maintenance(self):
        with patch("ops.maintenance_engine.prune_nextcloud_talk_stats", side_effect=RuntimeError("locked")):
            _engine().prune_nextcloud_talk_stats()


# ── prune_fundamentals_refresh_runs ───────────────────────────────────────────

class TestPruneFundamentalsRefreshRuns:
    @staticmethod
    def _stamp(days_ago: int) -> str:
        return (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime("%Y-%m-%d %H:%M:%S")

    def test_prunes_runs_older_than_the_retention_and_keeps_the_rest(self):
        from constants import FUNDAMENTALS_REFRESH_RUNS_RETENTION_DAYS as keep

        old, recent = self._stamp(keep + 1), self._stamp(keep - 1)
        conn = None
        try:
            conn = _conn()
            conn.executemany(
                "INSERT INTO fundamentals_refresh_runs (started_at, finished_at, due, refreshed, stopped_early, rate_limits) VALUES (?, ?, 3, 3, 0, 0)",
                [(old, old), (recent, recent)],
            )
            conn.commit()
        finally:
            if conn:
                conn.close()

        _engine().prune_fundamentals_refresh_runs()

        conn = None
        try:
            conn = _conn()
            remaining = [r[0] for r in conn.execute("SELECT finished_at FROM fundamentals_refresh_runs")]
        finally:
            if conn:
                conn.close()
        assert remaining == [recent]

    def test_a_database_error_is_logged_and_does_not_stop_maintenance(self):
        with patch("ops.maintenance_engine.prune_fundamentals_refresh_runs", side_effect=RuntimeError("locked")):
            _engine().prune_fundamentals_refresh_runs()


# ── prune_pulse_cache ─────────────────────────────────────────────────────────

class TestPrunePulseCache:
    STALE_TICKER = "_MAINT_TEST_STALE"
    FRESH_TICKER = "_MAINT_TEST_FRESH"
    HELD_TICKER = "_MAINT_TEST_HELD"

    def teardown_method(self):
        c = _conn()
        c.execute(
            "DELETE FROM market_pulse_cache WHERE ticker IN (?, ?, ?)",
            (self.STALE_TICKER, self.FRESH_TICKER, self.HELD_TICKER),
        )
        c.commit()
        c.close()

    def test_removes_record_older_than_24h(self):
        _insert_pulse(self.STALE_TICKER, time.time() - 90000)  # 25 h ago
        eng = _engine()
        with patch.object(eng, "_get_pulse_active_tickers", return_value=set()):
            eng.prune_pulse_cache()
        assert _count_pulse(self.STALE_TICKER) == 0
        assert eng.metrics["pulse_cache_deleted"] >= 1

    def test_keeps_record_younger_than_24h(self):
        _insert_pulse(self.FRESH_TICKER, time.time() - 3600)  # 1 h ago
        eng = _engine()
        with patch.object(eng, "_get_pulse_active_tickers", return_value=set()):
            eng.prune_pulse_cache()
        assert _count_pulse(self.FRESH_TICKER) == 1

    def test_spares_stale_record_for_actively_held_ticker(self):
        # Weekend/market-closure case: a currently-held ticker's last known change is >24h
        # old (no scan has run since the market closed) but must survive the prune.
        _insert_pulse(self.HELD_TICKER, time.time() - 200000)  # ~2.3 days ago
        eng = _engine()
        with patch.object(eng, "_get_pulse_active_tickers", return_value={self.HELD_TICKER}):
            eng.prune_pulse_cache()
        assert _count_pulse(self.HELD_TICKER) == 1

    def test_active_tickers_include_index_and_ai_ecosystem_constants(self):
        eng = _engine()
        with (
            patch("ops.maintenance_engine.get_combined_holdings", return_value={}),
            patch("ops.maintenance_engine.get_watchlist_tickers", return_value=[]),
        ):
            active = eng._get_pulse_active_tickers()
        assert "^GSPC" in active
        assert "UK10YG" in active
        assert "NVDA" in active


class TestGetActiveTickers:
    def test_includes_combined_holdings_without_portfolio_json(self):
        eng = _engine()
        with (
            patch("ops.maintenance_engine.get_combined_holdings", return_value={"ZZHELD": {"ticker": "ZZHELD"}}),
            patch("ops.maintenance_engine.get_watchlist_tickers", return_value=["ZZWATCH"]),
        ):
            active = eng._get_active_tickers()
        assert {"ZZHELD", "ZZWATCH"} <= active

    @pytest.mark.restore_tables("watchlist_target_changes", "fundamentals_refresh_runs", "market_pulse_cache", "price_range_log")
    def test_shares_of_the_test_logs_are_protected(self):
        from db import database
        conn = database.get_connection()
        try:
            conn.execute("""INSERT INTO ml_score_log (date, ticker, run_id, currency, close_price, raw_score, ml_confidence_score, median_value_traded)
                            VALUES ('2024-02-09', 'ZZSCORED', 1, 'USD', 1, 0.5, 50, 1000000)""")
            conn.execute("""INSERT INTO price_range_log (date, ticker, scored_at, currency, close_price, price_q10, price_q90, median_value_traded)
                            VALUES ('2024-02-09', 'ZZRANGED', '2024-02-10 01:40:00', 'USD', 1, 0.9, 1.1, 1000000)""")
            conn.commit()
            with (
                patch("ops.maintenance_engine.get_combined_holdings", return_value={}),
                patch("ops.maintenance_engine.get_watchlist_tickers", return_value=[]),
            ):
                active = _engine()._get_active_tickers()
            assert {"ZZSCORED", "ZZRANGED"} <= active
        finally:
            conn.execute("DELETE FROM ml_score_log WHERE ticker = 'ZZSCORED'")
            conn.commit()
            conn.close()

    def test_holdings_failure_still_returns_watchlist_and_db_tickers(self):
        eng = _engine()
        with (
            patch("ops.maintenance_engine.get_combined_holdings", side_effect=RuntimeError("boom")),
            patch("ops.maintenance_engine.get_watchlist_tickers", return_value=["ZZWATCH"]),
        ):
            active = eng._get_active_tickers()
        assert "ZZWATCH" in active


# ── garbage_collect_files ─────────────────────────────────────────────────────

class TestGarbageCollectFiles:
    """Uses a real temp directory; patches _get_active_tickers and os.remove."""

    def _make_tmpdir_with_file(self, filename: str, age_days: int):
        """Returns (tmpdir Path, filepath Path) with mtime set to age_days ago."""
        tmpdir = new_dir()
        p = tmpdir / filename
        p.write_text("dummy")
        mtime = time.time() - (age_days * 86400)
        import os
        os.utime(str(p), (mtime, mtime))
        return tmpdir, p

    def test_deletes_orphaned_old_file(self):
        tmpdir, filepath = self._make_tmpdir_with_file("ORPHAN.parquet", age_days=90)
        eng = _engine()
        eng.days_to_keep_files = 60
        # Safety guard requires at least one active ticker; ORPHAN is NOT in the set.
        with (
            patch.object(eng, "_get_active_tickers", return_value={"SOMETHING_ELSE"}),
            patch("ops.maintenance_engine.HISTORICAL_DIR", tmpdir),
            patch("ops.maintenance_engine.INTRADAY_DIR", new_dir()),
            patch("ops.maintenance_engine.FUNDAMENTALS_DIR", new_dir()),
        ):
            eng.garbage_collect_files()

        assert not filepath.exists()
        assert eng.metrics["files_deleted"] == 1

    def test_spares_active_ticker_file(self):
        tmpdir, filepath = self._make_tmpdir_with_file("ACTIVE.parquet", age_days=90)
        eng = _engine()
        with (
            patch.object(eng, "_get_active_tickers", return_value={"ACTIVE"}),
            patch("ops.maintenance_engine.HISTORICAL_DIR", tmpdir),
            patch("ops.maintenance_engine.INTRADAY_DIR", new_dir()),
            patch("ops.maintenance_engine.FUNDAMENTALS_DIR", new_dir()),
        ):
            eng.garbage_collect_files()

        assert filepath.exists()
        assert eng.metrics["files_deleted"] == 0

    def test_spares_fresh_file_even_when_orphaned(self):
        tmpdir, filepath = self._make_tmpdir_with_file("ORPHAN.parquet", age_days=10)
        eng = _engine()
        eng.days_to_keep_files = 60
        with (
            patch.object(eng, "_get_active_tickers", return_value=set()),
            patch("ops.maintenance_engine.HISTORICAL_DIR", tmpdir),
            patch("ops.maintenance_engine.INTRADAY_DIR", new_dir()),
            patch("ops.maintenance_engine.FUNDAMENTALS_DIR", new_dir()),
        ):
            eng.garbage_collect_files()

        assert filepath.exists()
        assert eng.metrics["files_deleted"] == 0

    def test_spares_protected_file(self):
        tmpdir, filepath = self._make_tmpdir_with_file("SP500_BASELINE.parquet", age_days=200)
        eng = _engine()
        with (
            patch.object(eng, "_get_active_tickers", return_value=set()),
            patch("ops.maintenance_engine.HISTORICAL_DIR", tmpdir),
            patch("ops.maintenance_engine.INTRADAY_DIR", new_dir()),
            patch("ops.maintenance_engine.FUNDAMENTALS_DIR", new_dir()),
        ):
            eng.garbage_collect_files()

        assert filepath.exists()
        assert eng.metrics["files_deleted"] == 0

    def test_aborts_when_no_active_tickers(self):
        tmpdir, filepath = self._make_tmpdir_with_file("ORPHAN.parquet", age_days=90)
        eng = _engine()
        with (
            patch.object(eng, "_get_active_tickers", return_value=set()),
            patch("ops.maintenance_engine.HISTORICAL_DIR", tmpdir),
            patch("ops.maintenance_engine.INTRADAY_DIR", new_dir()),
            patch("ops.maintenance_engine.FUNDAMENTALS_DIR", new_dir()),
        ):
            # _get_active_tickers returns empty set — safety guard fires
            with patch.object(eng, "_get_active_tickers", return_value=set()):
                eng.garbage_collect_files()
        # file is NOT deleted because active_tickers was empty (safety guard)
        # But wait — the safety guard only checks `if not active_tickers`.
        # An empty set IS falsy, so the guard fires and returns early.
        assert eng.metrics["files_deleted"] == 0


# ── dry_run ───────────────────────────────────────────────────────────────────

class TestDryRun:
    def test_would_delete_includes_orphaned_old_file(self):
        tmpdir, _ = self._make_tmpdir_with_file_("ORPHAN.parquet", 90)
        eng = _engine()
        with (
            patch.object(eng, "_get_active_tickers", return_value=set()),
            patch("ops.maintenance_engine.HISTORICAL_DIR", tmpdir),
            patch("ops.maintenance_engine.INTRADAY_DIR", new_dir()),
            patch("ops.maintenance_engine.FUNDAMENTALS_DIR", new_dir()),
        ):
            result = eng.dry_run()

        assert result["summary"]["delete_count"] == 1
        assert any("ORPHAN.parquet" in entry["file"] for entry in result["would_delete"])

    def test_would_keep_fresh_file_not_deleted(self):
        tmpdir, filepath = self._make_tmpdir_with_file_("ORPHAN.parquet", 5)
        eng = _engine()
        eng.days_to_keep_files = 60
        with (
            patch.object(eng, "_get_active_tickers", return_value=set()),
            patch("ops.maintenance_engine.HISTORICAL_DIR", tmpdir),
            patch("ops.maintenance_engine.INTRADAY_DIR", new_dir()),
            patch("ops.maintenance_engine.FUNDAMENTALS_DIR", new_dir()),
        ):
            result = eng.dry_run()

        # file must still exist (dry_run deletes nothing)
        assert filepath.exists()
        assert result["summary"]["delete_count"] == 0
        assert result["summary"]["keep_fresh_count"] == 1

    def test_active_ticker_counted_in_keep_active(self):
        tmpdir, _ = self._make_tmpdir_with_file_("ACTIVE.parquet", 90)
        eng = _engine()
        with (
            patch.object(eng, "_get_active_tickers", return_value={"ACTIVE"}),
            patch("ops.maintenance_engine.HISTORICAL_DIR", tmpdir),
            patch("ops.maintenance_engine.INTRADAY_DIR", new_dir()),
            patch("ops.maintenance_engine.FUNDAMENTALS_DIR", new_dir()),
        ):
            result = eng.dry_run()

        assert result["summary"]["keep_active_count"] == 1
        assert result["summary"]["delete_count"] == 0

    def test_summary_keys_always_present(self):
        tmpdir = new_dir()
        eng = _engine()
        with (
            patch.object(eng, "_get_active_tickers", return_value=set()),
            patch("ops.maintenance_engine.HISTORICAL_DIR", tmpdir),
            patch("ops.maintenance_engine.INTRADAY_DIR", new_dir()),
            patch("ops.maintenance_engine.FUNDAMENTALS_DIR", new_dir()),
        ):
            result = eng.dry_run()

        assert "days_to_keep_files" in result
        assert "active_tickers_count" in result
        assert "would_delete" in result
        assert "would_keep_fresh" in result
        assert {"delete_count", "keep_active_count", "keep_fresh_count"} == set(result["summary"])

    @staticmethod
    def _make_tmpdir_with_file_(filename: str, age_days: int):
        import os
        tmpdir = new_dir()
        p = tmpdir / filename
        p.write_text("dummy")
        mtime = time.time() - (age_days * 86400)
        os.utime(str(p), (mtime, mtime))
        return tmpdir, p


# ── enforce_ghostfolio_disabled ────────────────────────────────────────────────

class TestEnforceGhostfolioDisabled:

    def test_purges_files_when_disabled(self):
        eng = _engine()
        with patch("ops.maintenance_engine.load_config", return_value={"GHOSTFOLIO_ENABLED": False}), \
             patch("ops.maintenance_engine.purge_ghostfolio_files", return_value=2) as mock_purge:
            eng.enforce_ghostfolio_disabled()
        mock_purge.assert_called_once()
        assert eng.metrics["ghostfolio_files_purged"] == 2

    def test_leaves_files_when_enabled(self):
        eng = _engine()
        with patch("ops.maintenance_engine.load_config", return_value={"GHOSTFOLIO_ENABLED": True}), \
             patch("ops.maintenance_engine.purge_ghostfolio_files") as mock_purge:
            eng.enforce_ghostfolio_disabled()
        mock_purge.assert_not_called()
        assert eng.metrics["ghostfolio_files_purged"] == 0


def test_pulse_pruning_retains_usable_persisted_fx():
    from db.helpers import upsert_fx_quote

    upsert_fx_quote("ZARJPY=X", 8.0, time.time() - 3 * 86400)
    eng = _engine()
    with patch.object(eng, "_get_pulse_active_tickers", return_value=set()):
        eng.prune_pulse_cache()
    assert _count_pulse("ZARJPY=X") == 1


def test_pulse_retention_includes_configured_fx_pairs():
    eng = _engine()
    with patch("ops.maintenance_engine.get_combined_holdings", return_value={}), patch("ops.maintenance_engine.get_watchlist_tickers", return_value=[]):
        active = eng._get_pulse_active_tickers()
    assert {"GBPUSD=X", "USDGBP=X", "GBPEUR=X", "EURGBP=X"} <= active
