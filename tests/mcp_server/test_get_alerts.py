"""get_alerts tool: alert-only notifications, Trap Monitor phases, Referee confidence, day and row caps, empty log, read-only."""
import sqlite3
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from alerts.alert_referee_engine import CONFLUENCE_ENGINE, TRAP_MONITOR_ENGINE, get_recent_evaluations as real_get_recent_evaluations, log_veto_evaluation
from constants import MCP_ALERT_DETAIL_TEXT_MAX_CHARS, MCP_ALERT_TEXT_MAX_CHARS, MCP_ALERTS_MAX_DAYS, MCP_ALERTS_MAX_ROWS, MCP_ALERTS_REFEREE_SUMMARY_ROWS, MCP_ALERTS_SUMMARY_ROWS
from db.database import get_connection
from db.helpers import parse_utc_epoch
from notifications.notification_engine import ALERT_MESSAGE_TYPES
from scheduling.scheduler_engine import job_label

from .helpers import call, emptied_tables, rpc, table_counts, tool_data

_STAMP = "%Y-%m-%d %H:%M:%S"
_TABLES = ("system_notifications", "trap_monitor_results", "alert_referee_log")
NOT_ALERT_TYPES = ("Info", "Success", "Scheduler", "Warning", "Error", "Maintenance", "Network Fault", "CSV Import — Skipped Rows")


def _ago(**delta):
    return (datetime.now(timezone.utc) - timedelta(**delta)).strftime(_STAMP)


def _notify(message_type, text, timestamp, status="sent"):
    conn = get_connection()
    try:
        cursor = conn.execute(
            "INSERT INTO system_notifications (timestamp, message_type, message_text, status) VALUES (?, ?, ?, ?)",
            (timestamp, message_type, text, status),
        )
        conn.commit()
        return cursor.lastrowid
    finally:
        conn.close()


def _trap(ticker, phase, scan_ts, ema=-4.5, rsi=31.0):
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO trap_monitor_results (ticker, phase, bull_trap_level, bear_trap_level, cap_level, wyckoff_level, ema_distance, rsi, scan_ts) "
            "VALUES (?, ?, 'ELEVATED_RISK', 'SAFE', 'SAFE', 'SAFE', ?, ?, ?)",
            (ticker, phase, ema, rsi, scan_ts),
        )
        conn.commit()
    finally:
        conn.close()


def _referee(engine, ticker, phase, probability, would_veto, mode, scan_ts, direction=None, features=None):
    conn = get_connection()
    try:
        log_veto_evaluation(engine, ticker, phase, probability, would_veto, mode, None, conn, direction=direction, features=features)
        conn.execute("UPDATE alert_referee_log SET scan_ts = ? WHERE id = (SELECT MAX(id) FROM alert_referee_log)", (scan_ts,))
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def alert_tables():
    with emptied_tables(*_TABLES):
        yield


class TestGetAlerts:
    def _alerts(self, mcp_client, **arguments):
        return tool_data(call(mcp_client, "get_alerts", arguments))

    def test_envelope_units_and_default_window(self, mcp_client, alert_tables):
        _trap("ZZAL1", "ACTIVE_SELLOFF", _ago(minutes=10))
        data = self._alerts(mcp_client)
        assert set(data) == {"as_of", "age_seconds", "market_state", "session", "freshness", "pending_features", "base_currency", "units", "stale", "incomplete", "missing", "dip_radar", "data"}
        assert {"days", "summary", "notifications", "trap_monitor", "referee"} <= set(data["units"])
        assert data["data"]["days"] == 7 and data["data"]["summary"] is True
        assert set(data["data"]) == {"days", "since", "summary", "notifications", "trap_monitor", "referee"}
        assert data["as_of"] is not None and data["missing"] == []

    def test_notifications_are_alerts_only_newest_first_and_inside_the_window(self, mcp_client, alert_tables):
        _notify("Crash", "**ZZAL1** crashed", _ago(days=2))
        _notify("TrapMonitor", "**ZZAL2** — Phase: BULL TRAP RISK", _ago(hours=1), status="sent")
        _notify("Moonshot", "too old to count", _ago(days=9))
        for index, status_type in enumerate(NOT_ALERT_TYPES):
            _notify(status_type, f"job status {index}: Traceback (most recent call last)", _ago(minutes=index + 1))
        rows = self._alerts(mcp_client)["data"]["notifications"]["rows"]
        assert [r["type"] for r in rows] == ["TrapMonitor", "Crash"]
        assert rows[0]["text"] == "**ZZAL2** — Phase: BULL TRAP RISK" and rows[0]["status"] == "sent"
        assert rows[0]["at"].endswith("Z")
        assert "Traceback" not in str(rows)

    def test_every_registered_alert_type_is_returned(self, mcp_client, alert_tables):
        for index, alert_type in enumerate(ALERT_MESSAGE_TYPES):
            _notify(alert_type, f"alert {index}", _ago(minutes=index))
        part = self._alerts(mcp_client)["data"]["notifications"]
        assert {r["type"] for r in part["rows"]} == set(ALERT_MESSAGE_TYPES) and part["truncated"] is False

    def test_a_new_unregistered_type_is_hidden_until_registered(self, mcp_client, alert_tables):
        _notify("BrandNewStatus", "raw Traceback (most recent call last)", _ago(minutes=1))
        assert self._alerts(mcp_client)["data"]["notifications"]["rows"] == []

    def test_days_widens_and_narrows_the_window(self, mcp_client, alert_tables):
        _notify("Crash", "old", _ago(days=9))
        _notify("Crash", "recent", _ago(hours=2))
        assert [r["text"] for r in self._alerts(mcp_client, days=1)["data"]["notifications"]["rows"]] == ["recent"]
        assert [r["text"] for r in self._alerts(mcp_client, days=10)["data"]["notifications"]["rows"]] == ["recent", "old"]

    @pytest.mark.parametrize("days", [0, -1, MCP_ALERTS_MAX_DAYS + 1, 365])
    def test_days_outside_the_cap_is_refused(self, mcp_client, alert_tables, days):
        result = call(mcp_client, "get_alerts", {"days": days}).json()["result"]
        assert result["isError"] is True

    def test_the_cap_itself_is_accepted(self, mcp_client, alert_tables):
        assert self._alerts(mcp_client, days=MCP_ALERTS_MAX_DAYS)["data"]["days"] == MCP_ALERTS_MAX_DAYS

    def test_notification_rows_are_capped_and_flagged_truncated(self, mcp_client, alert_tables):
        for index in range(MCP_ALERTS_SUMMARY_ROWS + 3):
            _notify("Crash", f"ZZAL{index}", _ago(minutes=index))
        part = self._alerts(mcp_client)["data"]["notifications"]
        assert len(part["rows"]) == MCP_ALERTS_SUMMARY_ROWS and part["truncated"] is True
        assert part["rows"][0]["text"] == "ZZAL0"

    def test_exactly_the_cap_is_not_truncated(self, mcp_client, alert_tables):
        for index in range(MCP_ALERTS_SUMMARY_ROWS):
            _notify("Crash", f"ZZAL{index}", _ago(minutes=index))
        part = self._alerts(mcp_client)["data"]["notifications"]
        assert len(part["rows"]) == MCP_ALERTS_SUMMARY_ROWS and part["truncated"] is False

    def test_notification_text_is_one_line_and_length_capped(self, mcp_client, alert_tables):
        _notify("Crash", "line one\nline two\x00‮" + "x" * (MCP_ALERT_TEXT_MAX_CHARS * 2), _ago(minutes=1))
        text = self._alerts(mcp_client)["data"]["notifications"]["rows"][0]["text"]
        assert text.startswith("line one line two") and len(text) == MCP_ALERT_TEXT_MAX_CHARS and text.endswith("…")
        assert not any(c in text for c in "\n\x00‮")

    def test_trap_monitor_lists_alert_phases_most_severe_first(self, mcp_client, alert_tables):
        _trap("ZZALB", "BEAR_TRAP_RISK", _ago(minutes=5))
        _trap("ZZALA", "ACTIVE_SELLOFF", _ago(minutes=6), ema=-8.25, rsi=22.5)
        _trap("ZZALC", "BULL_TRAP_RISK", _ago(minutes=7))
        _trap("ZZALD", "ACCUMULATION", _ago(minutes=5))
        _trap("ZZALE", "NEUTRAL", _ago(minutes=5))
        _trap("ZZALF", "CAUTION", _ago(minutes=5))
        data = self._alerts(mcp_client)
        trap = data["data"]["trap_monitor"]
        assert [r["ticker"] for r in trap["rows"]] == ["ZZALA", "ZZALC", "ZZALB"]
        first = trap["rows"][0]
        assert first["phase"] == "ACTIVE_SELLOFF" and first["phase_label"] == "Active Selloff"
        assert (first["ema_distance_pct"], first["rsi"]) == (-8.25, 22.5)
        assert set(first) == {"ticker", "phase", "phase_label", "bull_trap_level", "bear_trap_level", "capitulation_level", "wyckoff_level", "ema_distance_pct", "rsi", "at"}
        assert trap["truncated"] is False and trap["last_scan_at"] == data["as_of"]

    def test_trap_monitor_rows_outside_the_window_are_left_out_and_reported(self, mcp_client, alert_tables):
        _trap("ZZALOLD", "ACTIVE_SELLOFF", _ago(days=12))
        data = self._alerts(mcp_client, days=3)
        assert data["data"]["trap_monitor"]["rows"] == []
        assert data["data"]["trap_monitor"]["last_scan_at"] is not None
        assert any("before the requested window" in line for line in data["missing"]) and data["incomplete"] is True

    def test_a_last_scan_that_was_the_last_scheduled_one_names_the_next_scan(self, mcp_client, alert_tables):
        scan = _ago(days=12)
        _trap("ZZALOLD", "ACTIVE_SELLOFF", scan)
        due = parse_utc_epoch(scan) - 60
        with patch("mcp_server.tools.get_alerts.last_due_run_epoch", return_value=due), patch("mcp_server.tools.get_alerts.next_run_epoch", return_value=1_900_000_000.0):
            data = self._alerts(mcp_client, days=3)
        line = next(m for m in data["missing"] if "before the requested window" in m)
        assert line.startswith(f"{job_label('trap_monitor_job')} last scanned at ") and "last scheduled scan before the window" in line
        assert "next scan is due at 2030-03-17T17:46:40Z" in line

    def test_a_missed_scan_is_not_explained_by_the_schedule(self, mcp_client, alert_tables):
        scan = _ago(days=12)
        _trap("ZZALOLD", "ACTIVE_SELLOFF", scan)
        due = parse_utc_epoch(scan) + 3600
        with patch("mcp_server.tools.get_alerts.last_due_run_epoch", return_value=due), patch("mcp_server.tools.get_alerts.next_run_epoch", return_value=1_900_000_000.0):
            data = self._alerts(mcp_client, days=3)
        line = next(m for m in data["missing"] if "before the requested window" in m)
        assert "last scheduled scan" not in line and line.endswith("before the requested window")

    def test_no_trap_monitor_results_is_marked_missing(self, mcp_client, alert_tables):
        data = self._alerts(mcp_client)
        assert data["data"]["trap_monitor"] == {"last_scan_at": None, "phase_counts": {}, "rows": [], "truncated": False}
        assert data["as_of"] is None
        assert any("no results yet" in line for line in data["missing"]) and data["incomplete"] is True

    def test_trap_monitor_rows_are_capped(self, mcp_client, alert_tables):
        for index in range(MCP_ALERTS_SUMMARY_ROWS + 2):
            _trap(f"ZZAL{index:03d}", "BULL_TRAP_RISK", _ago(minutes=index))
        part = self._alerts(mcp_client)["data"]["trap_monitor"]
        assert len(part["rows"]) == MCP_ALERTS_SUMMARY_ROWS and part["truncated"] is True
        assert part["phase_counts"] == {"BULL_TRAP_RISK": MCP_ALERTS_SUMMARY_ROWS + 2}

    def test_trap_monitor_phase_counts_cover_every_flagged_ticker_by_phase(self, mcp_client, alert_tables):
        _trap("ZZALA", "ACTIVE_SELLOFF", _ago(minutes=5))
        _trap("ZZALB", "BULL_TRAP_RISK", _ago(minutes=5))
        _trap("ZZALC", "BULL_TRAP_RISK", _ago(minutes=5))
        _trap("ZZALD", "NEUTRAL", _ago(minutes=5))
        assert self._alerts(mcp_client)["data"]["trap_monitor"]["phase_counts"] == {"ACTIVE_SELLOFF": 1, "BULL_TRAP_RISK": 2}

    def test_ticker_filtered_trap_monitor_keeps_the_full_cap(self, mcp_client, alert_tables):
        _trap("ZZAL1", "ACTIVE_SELLOFF", _ago(minutes=5))
        data = self._alerts(mcp_client, ticker="ZZAL1")["data"]
        assert data["summary"] is False and [r["ticker"] for r in data["trap_monitor"]["rows"]] == ["ZZAL1"]

    def test_referee_is_listed_per_engine_with_the_veto_meaning(self, mcp_client, alert_tables):
        _referee(TRAP_MONITOR_ENGINE, "ZZAL1", "BULL_TRAP_RISK", 0.21, True, "shadow", _ago(minutes=3))
        _referee(TRAP_MONITOR_ENGINE, "ZZAL2", "ACTIVE_SELLOFF", 0.84, False, "active", _ago(minutes=2))
        _referee(CONFLUENCE_ENGINE, "ZZAL3", "bullish", 0.55, False, "shadow", _ago(minutes=1), direction="bullish")
        _referee(TRAP_MONITOR_ENGINE, "ZZAL4", "ACTIVE_SELLOFF", 0.1, True, "shadow", _ago(days=20))
        referee = self._alerts(mcp_client)["data"]["referee"]
        assert set(referee) == {TRAP_MONITOR_ENGINE, CONFLUENCE_ENGINE}
        trap_rows = referee[TRAP_MONITOR_ENGINE]["rows"]
        assert [(r["ticker"], r["would_veto"], r["mode"]) for r in trap_rows] == [("ZZAL2", False, "active"), ("ZZAL1", True, "shadow")]
        assert trap_rows[1]["fire_probability"] == 0.21 and trap_rows[1]["phase"] == "BULL_TRAP_RISK"
        assert [r["phase"] for r in referee[CONFLUENCE_ENGINE]["rows"]] == ["bullish"]
        assert referee[TRAP_MONITOR_ENGINE]["truncated"] is False

    def test_referee_rows_are_capped_per_engine(self, mcp_client, alert_tables):
        total = MCP_ALERTS_REFEREE_SUMMARY_ROWS + 4
        for index in range(total):
            _referee(TRAP_MONITOR_ENGINE, f"ZZAL{index}", "BULL_TRAP_RISK", 0.5, index % 2 == 0, "shadow", _ago(minutes=index), features={"rsi": 40.0})
        referee = self._alerts(mcp_client)["data"]["referee"]
        part = referee[TRAP_MONITOR_ENGINE]
        assert len(part["rows"]) == MCP_ALERTS_REFEREE_SUMMARY_ROWS and part["truncated"] is True
        assert (part["evaluations"], part["would_veto"]) == (total, (total + 1) // 2)
        assert all("features" not in r for r in part["rows"]) and part["rows"][0]["ticker"] == f"ZZAL{total - 1}"
        assert referee[CONFLUENCE_ENGINE] == {"evaluations": 0, "would_veto": 0, "rows": [], "truncated": False}

    def test_referee_counts_only_cover_the_window(self, mcp_client, alert_tables):
        _referee(TRAP_MONITOR_ENGINE, "ZZAL1", "BULL_TRAP_RISK", 0.2, True, "shadow", _ago(hours=1))
        _referee(TRAP_MONITOR_ENGINE, "ZZAL2", "BULL_TRAP_RISK", 0.8, False, "shadow", _ago(hours=2))
        _referee(TRAP_MONITOR_ENGINE, "ZZAL3", "BULL_TRAP_RISK", 0.2, True, "shadow", _ago(days=3))
        part = self._alerts(mcp_client, days=1)["data"]["referee"][TRAP_MONITOR_ENGINE]
        assert (part["evaluations"], part["would_veto"]) == (2, 1)

    def test_ticker_filtered_referee_keeps_features_the_full_cap_and_no_counts(self, mcp_client, alert_tables):
        for index in range(MCP_ALERTS_MAX_ROWS + 2):
            _referee(TRAP_MONITOR_ENGINE, "ZZAL1", "BULL_TRAP_RISK", 0.5, False, "shadow", _ago(minutes=index), features={"rsi": 40.0})
        data = self._alerts(mcp_client, ticker="ZZAL1")["data"]
        part = data["referee"][TRAP_MONITOR_ENGINE]
        assert len(part["rows"]) == MCP_ALERTS_MAX_ROWS and part["truncated"] is True
        assert set(part) == {"rows", "truncated"} and part["rows"][0]["features"] == {"rsi": 40.0}
        assert data["summary"] is False and "phase_counts" in data["trap_monitor"]

    def test_alert_id_call_is_still_a_summary_but_returns_the_alert_in_full(self, mcp_client, alert_tables):
        note_id = _notify("Crash", "ZZAL1 crashed", _ago(minutes=2))
        data = self._alerts(mcp_client, alert_id=note_id)["data"]
        assert data["summary"] is True and [r["id"] for r in data["notifications"]["rows"]] == [note_id]

    def test_empty_log_returns_empty_lists_not_errors(self, mcp_client, alert_tables):
        data = self._alerts(mcp_client)["data"]
        assert data["notifications"] == {"rows": [], "truncated": False}
        assert data["referee"][TRAP_MONITOR_ENGINE] == {"evaluations": 0, "would_veto": 0, "rows": [], "truncated": False}

    def test_a_failed_referee_read_is_missing_not_an_empty_list(self, mcp_client, alert_tables):
        _notify("Crash", "ZZAL1 crashed", _ago(minutes=5))
        _trap("ZZAL1", "ACTIVE_SELLOFF", _ago(minutes=1))
        _referee(CONFLUENCE_ENGINE, "ZZAL2", "bullish", 0.55, False, "shadow", _ago(minutes=1), direction="bullish")

        def fail_for_trap_monitor(engine, **kwargs):
            if engine == TRAP_MONITOR_ENGINE:
                raise sqlite3.OperationalError("database is locked")
            return real_get_recent_evaluations(engine, **kwargs)

        with patch("mcp_server.tools.get_alerts.get_recent_evaluations", side_effect=fail_for_trap_monitor):
            data = self._alerts(mcp_client)
        assert data["data"]["referee"][TRAP_MONITOR_ENGINE] is None
        assert [r["ticker"] for r in data["data"]["referee"][CONFLUENCE_ENGINE]["rows"]] == ["ZZAL2"]
        assert data["missing"] == [f"Alert Confidence Referee log for {TRAP_MONITOR_ENGINE} could not be read"]
        assert data["incomplete"] is True
        assert "locked" not in str(data)
        assert [n["text"] for n in data["data"]["notifications"]["rows"]] == ["ZZAL1 crashed"]
        assert [r["ticker"] for r in data["data"]["trap_monitor"]["rows"]] == ["ZZAL1"]

    def test_reading_changes_nothing_and_leaves_alert_state_alone(self, mcp_client, alert_tables):
        _notify("Crash", "ZZAL1", _ago(minutes=1))
        _trap("ZZAL1", "ACTIVE_SELLOFF", _ago(minutes=1))
        _referee(TRAP_MONITOR_ENGINE, "ZZAL1", "ACTIVE_SELLOFF", 0.4, False, "shadow", _ago(minutes=1))
        conn = get_connection()
        try:
            state_before = [tuple(r) for r in conn.execute("SELECT * FROM alert_state ORDER BY engine, ticker")]
            unread_before = conn.execute("SELECT COUNT(*) FROM system_notifications WHERE is_read = 0").fetchone()[0]
        finally:
            conn.close()
        counts = table_counts()
        self._alerts(mcp_client)
        self._alerts(mcp_client, days=30)
        assert table_counts() == counts
        conn = get_connection()
        try:
            assert [tuple(r) for r in conn.execute("SELECT * FROM alert_state ORDER BY engine, ticker")] == state_before
            assert conn.execute("SELECT COUNT(*) FROM system_notifications WHERE is_read = 0").fetchone()[0] == unread_before
        finally:
            conn.close()

    def test_notification_and_referee_rows_carry_ids_and_features(self, mcp_client, alert_tables):
        note_id = _notify("Crash", "ZZAL1 crashed", _ago(minutes=5))
        _referee(TRAP_MONITOR_ENGINE, "ZZAL1", "BULL_TRAP_RISK", 0.3, True, "shadow", _ago(minutes=1), features={"rsi": 41.0, "ema_distance": None})
        _referee(TRAP_MONITOR_ENGINE, "ZZAL1", "BULL_TRAP_RISK", 0.3, True, "shadow", _ago(minutes=2))
        data = self._alerts(mcp_client, ticker="ZZAL1")["data"]
        assert data["notifications"]["rows"][0]["id"] == note_id
        rows = data["referee"][TRAP_MONITOR_ENGINE]["rows"]
        assert isinstance(rows[0]["id"], int)
        assert rows[1]["features"] == {"rsi": 41.0, "ema_distance": None} and rows[0]["features"] is None

    def test_alert_id_returns_only_that_alert_with_the_long_text(self, mcp_client, alert_tables):
        _notify("Crash", "ZZAL9 other", _ago(minutes=1))
        note_id = _notify("Crash", "ZZAL1 " + "x" * (MCP_ALERT_DETAIL_TEXT_MAX_CHARS * 2), _ago(minutes=2))
        _trap("ZZAL1", "ACTIVE_SELLOFF", _ago(minutes=1))
        data = self._alerts(mcp_client, alert_id=note_id)["data"]
        rows = data["notifications"]["rows"]
        assert len(rows) == 1 and rows[0]["id"] == note_id and data["notifications"]["truncated"] is False
        assert len(rows[0]["text"]) == MCP_ALERT_DETAIL_TEXT_MAX_CHARS > MCP_ALERT_TEXT_MAX_CHARS
        assert [r["ticker"] for r in data["trap_monitor"]["rows"]] == ["ZZAL1"]

    def test_alert_id_older_than_days_is_still_found(self, mcp_client, alert_tables):
        note_id = _notify("Crash", "ZZAL1 crashed", _ago(days=20))
        rows = self._alerts(mcp_client, alert_id=note_id, days=1)["data"]["notifications"]["rows"]
        assert [r["id"] for r in rows] == [note_id]

    def test_unknown_alert_id_is_refused_without_echo(self, mcp_client, alert_tables):
        response = call(mcp_client, "get_alerts", {"alert_id": 987654321})
        text = str(response.json())
        assert "No alert with that id in the last 30 days." in text and "987654321" not in text

    def test_alert_id_of_a_non_alert_notification_is_refused(self, mcp_client, alert_tables):
        note_id = _notify("Scheduler", "job failed: Traceback secret", _ago(minutes=1))
        text = str(call(mcp_client, "get_alerts", {"alert_id": note_id}).json())
        assert "No alert with that id" in text and "Traceback" not in text

    def test_alert_id_below_one_is_refused(self, mcp_client, alert_tables):
        assert "error" in str(call(mcp_client, "get_alerts", {"alert_id": 0}).json()).lower()

    def test_alert_id_with_a_ticker_requires_the_alert_to_name_it(self, mcp_client, alert_tables):
        note_id = _notify("Crash", "ZZAL1 crashed", _ago(minutes=1))
        assert len(self._alerts(mcp_client, alert_id=note_id, ticker="ZZAL1")["data"]["notifications"]["rows"]) == 1
        assert "No alert with that id" in str(call(mcp_client, "get_alerts", {"alert_id": note_id, "ticker": "ZZAL2"}).json())

    def test_ticker_matches_whole_words_only(self, mcp_client, alert_tables):
        _notify("Crash", "**VOD.L** fell 6%", _ago(minutes=1))
        _notify("Crash", "VOD.LX fell", _ago(minutes=2))
        _notify("Crash", "XVOD.L fell", _ago(minutes=3))
        _notify("Crash", "AAPLX fell", _ago(minutes=4))
        _notify("Crash", "AAPL fell", _ago(minutes=5))
        _notify("Crash", "(AAPL), then more", _ago(minutes=6))
        _notify("Crash", "aapl lowercase", _ago(minutes=7))
        _notify("Crash", "AAPL-B and ^AAPL", _ago(minutes=8))
        _notify("Crash", "BRK-B rose; BRK-BX no", _ago(minutes=9))
        _notify("Crash", "Crash alert on AAPL.", _ago(minutes=10))
        texts = lambda ticker: [r["text"] for r in self._alerts(mcp_client, ticker=ticker)["data"]["notifications"]["rows"]]
        assert texts("VOD.L") == ["**VOD.L** fell 6%"]
        assert texts("AAPL") == ["AAPL fell", "(AAPL), then more", "Crash alert on AAPL."]
        assert texts("BRK-B") == ["BRK-B rose; BRK-BX no"]

    def test_ticker_with_like_wildcards_matches_literally(self, mcp_client, alert_tables):
        _notify("Crash", "ZZ_L fell", _ago(minutes=1))
        _notify("Crash", "ZZAL fell", _ago(minutes=2))
        rows = self._alerts(mcp_client, ticker="ZZ_L")["data"]["notifications"]["rows"]
        assert [r["text"] for r in rows] == ["ZZ_L fell"]

    def test_ticker_filter_keeps_the_row_cap(self, mcp_client, alert_tables):
        for index in range(MCP_ALERTS_MAX_ROWS + 1):
            _notify("Crash", "ZZAL1 crashed", _ago(minutes=index + 1))
        part = self._alerts(mcp_client, ticker="ZZAL1")["data"]["notifications"]
        assert len(part["rows"]) == MCP_ALERTS_MAX_ROWS and part["truncated"] is True

    def test_ticker_filters_trap_monitor_and_referee_rows(self, mcp_client, alert_tables):
        _trap("ZZAL1", "ACTIVE_SELLOFF", _ago(minutes=1))
        _trap("ZZAL2", "BULL_TRAP_RISK", _ago(minutes=1))
        _referee(TRAP_MONITOR_ENGINE, "ZZAL1", "BULL_TRAP_RISK", 0.3, True, "shadow", _ago(minutes=1))
        _referee(TRAP_MONITOR_ENGINE, "ZZAL1X", "BULL_TRAP_RISK", 0.3, True, "shadow", _ago(minutes=1))
        _referee(CONFLUENCE_ENGINE, "ZZAL2", "bullish", 0.5, False, "shadow", _ago(minutes=1), direction="bullish")
        data = self._alerts(mcp_client, ticker="ZZAL1")["data"]
        assert [r["ticker"] for r in data["trap_monitor"]["rows"]] == ["ZZAL1"]
        assert [r["ticker"] for r in data["referee"][TRAP_MONITOR_ENGINE]["rows"]] == ["ZZAL1"]
        assert data["referee"][CONFLUENCE_ENGINE]["rows"] == []

    @pytest.mark.parametrize("ticker", ["", "bad ticker!", "A" * 200])
    def test_invalid_ticker_is_refused_without_echo(self, mcp_client, alert_tables, ticker):
        text = str(call(mcp_client, "get_alerts", {"ticker": ticker}).json())
        assert "Invalid ticker" in text or "error" in text.lower()
        if ticker.strip():
            assert ticker not in text

    def test_tool_is_listed_with_a_bounded_days_argument(self, mcp_client):
        tools = {t["name"]: t for t in rpc(mcp_client, "tools/list").json()["result"]["tools"]}
        days = tools["get_alerts"]["inputSchema"]["properties"]["days"]
        assert (days["minimum"], days["maximum"], days["default"]) == (1, MCP_ALERTS_MAX_DAYS, 7)
        assert tools["get_alerts"]["annotations"]["readOnlyHint"] is True
