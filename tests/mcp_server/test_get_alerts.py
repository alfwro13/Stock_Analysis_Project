"""get_alerts tool: alert-only notifications, Trap Monitor phases, day and row caps, empty log, read-only."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from constants import MCP_ALERT_DETAIL_TEXT_MAX_CHARS, MCP_ALERT_TEXT_MAX_CHARS, MCP_ALERTS_MAX_DAYS, MCP_ALERTS_MAX_ROWS, MCP_ALERTS_SUMMARY_ROWS
from db.database import get_connection
from db.helpers import parse_utc_epoch
from notifications.notification_engine import ALERT_MESSAGE_TYPES
from scheduling.scheduler_engine import job_label

from .helpers import call, emptied_tables, rpc, table_counts, tool_data, tool_units

_STAMP = "%Y-%m-%d %H:%M:%S"
_TABLES = ("system_notifications", "trap_monitor_results")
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
        assert set(data) == {"as_of", "age_seconds", "market_state", "session", "freshness", "pending_features", "base_currency", "stale", "incomplete", "missing", "expected", "dip_radar", "data"}
        assert {"days", "summary", "notifications", "trap_monitor", "forensic_flags"} <= set(tool_units(mcp_client, "get_alerts"))
        assert data["data"]["days"] == 7 and data["data"]["summary"] is True
        assert set(data["data"]) == {"days", "since", "summary", "notifications", "trap_monitor", "forensic_flags"}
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
        assert first["phase"] == "ACTIVE_SELLOFF" and first["bull_trap_level"] == "ELEVATED_RISK"
        assert (first["ema_distance_pct"], first["rsi"]) == (-8.25, 22.5)
        assert set(first) == {"ticker", "phase", "bull_trap_level", "ema_distance_pct", "rsi"}
        assert trap["truncated"] is False and trap["last_scan_at"] == data["as_of"]

    def test_a_row_carries_its_own_time_only_when_an_older_scan_made_it(self, mcp_client, alert_tables):
        _trap("ZZALA", "ACTIVE_SELLOFF", _ago(minutes=5))
        _trap("ZZALC", "BULL_TRAP_RISK", _ago(minutes=6))
        _trap("ZZALB", "BEAR_TRAP_RISK", _ago(minutes=15))
        trap = self._alerts(mcp_client)["data"]["trap_monitor"]
        newest, same_scan, older = trap["rows"]
        assert "at" not in newest and "at" not in same_scan and older["at"] < trap["last_scan_at"]

    def test_a_level_that_was_not_measured_stays_null(self, mcp_client, alert_tables):
        _trap("ZZALA", "ACTIVE_SELLOFF", _ago(minutes=5))
        conn = get_connection()
        try:
            conn.execute("UPDATE trap_monitor_results SET cap_level = NULL, wyckoff_level = 'NONE' WHERE ticker = 'ZZALA'")
            conn.commit()
        finally:
            conn.close()
        row = self._alerts(mcp_client)["data"]["trap_monitor"]["rows"][0]
        assert row["capitulation_level"] is None and "wyckoff_level" not in row

    def test_trap_monitor_rows_outside_the_window_are_left_out_and_reported(self, mcp_client, alert_tables):
        _trap("ZZALOLD", "ACTIVE_SELLOFF", _ago(days=12))
        data = self._alerts(mcp_client, days=3)
        assert data["data"]["trap_monitor"]["rows"] == []
        assert data["data"]["trap_monitor"]["last_scan_at"] is not None
        assert any("before the requested window" in line for line in data["missing"]) and data["incomplete"] is True
        assert not any("before the requested window" in line for line in data["expected"])

    def test_a_last_scan_that_was_the_last_scheduled_one_names_the_next_scan(self, mcp_client, alert_tables):
        scan = _ago(days=12)
        _trap("ZZALOLD", "ACTIVE_SELLOFF", scan)
        due = parse_utc_epoch(scan) - 60
        with patch("mcp_server.tools.get_alerts.last_due_run_epoch", return_value=due), patch("mcp_server.tools.get_alerts.next_run_epoch", return_value=1_900_000_000.0):
            data = self._alerts(mcp_client, days=3)
        line = next(m for m in data["expected"] if "before the requested window" in m)
        assert line.startswith(f"{job_label('trap_monitor_job')} last scanned at ") and "last scheduled scan before the window" in line
        assert "next scan is due at 2030-03-17T17:46:40Z" in line
        assert not any("before the requested window" in m for m in data["missing"]) and data["incomplete"] is False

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

    def test_held_tickers_come_first_and_survive_the_cap(self, mcp_client, alert_tables):
        for index in range(MCP_ALERTS_SUMMARY_ROWS + 5):
            _trap(f"ZZAL{index:03d}", "ACTIVE_SELLOFF", _ago(minutes=5))
        _trap("ZZALH1", "BEAR_TRAP_RISK", _ago(minutes=5))
        _trap("ZZALH2", "BULL_TRAP_RISK", _ago(minutes=5))
        with patch("mcp_server.tools.get_alerts.get_portfolio_tickers", return_value=["ZZALH1", "ZZALH2"]):
            rows = self._alerts(mcp_client)["data"]["trap_monitor"]["rows"]
        assert [(r["ticker"], r["held"]) for r in rows[:2]] == [("ZZALH2", True), ("ZZALH1", True)]
        assert len(rows) == MCP_ALERTS_SUMMARY_ROWS and not any("held" in r for r in rows[2:])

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

    def test_alert_id_call_is_still_a_summary_but_returns_the_alert_in_full(self, mcp_client, alert_tables):
        note_id = _notify("Crash", "ZZAL1 crashed", _ago(minutes=2))
        data = self._alerts(mcp_client, alert_id=note_id)["data"]
        assert data["summary"] is True and [r["id"] for r in data["notifications"]["rows"]] == [note_id]

    def test_summary_counts_cover_rows_past_the_cap_and_only_alerts_in_the_window(self, mcp_client, alert_tables):
        for index in range(MCP_ALERTS_SUMMARY_ROWS + 3):
            _notify("Crash", f"ZZAL{index}", _ago(minutes=index + 1))
        _notify("Moonshot", "ZZAL1 up", _ago(minutes=1))
        _notify("Earnings", "ZZAL2 reports", _ago(minutes=2))
        _notify("Earnings", "ZZAL3 reports", _ago(minutes=3))
        _notify("Moonshot", "too old", _ago(days=9))
        _notify("Scheduler", "job done", _ago(minutes=1))
        part = self._alerts(mcp_client)["data"]["notifications"]
        crashes = MCP_ALERTS_SUMMARY_ROWS + 3
        assert len(part["rows"]) == MCP_ALERTS_SUMMARY_ROWS and part["truncated"] is True
        assert part["total"] == crashes + 3
        assert part["type_counts"] == {"Crash": crashes, "Earnings": 2, "Moonshot": 1}
        assert list(part["type_counts"]) == ["Crash", "Earnings", "Moonshot"]

    def test_summary_type_counts_break_ties_by_type_name(self, mcp_client, alert_tables):
        _notify("Moonshot", "a", _ago(minutes=1))
        _notify("Crash", "b", _ago(minutes=2))
        _notify("Earnings", "c", _ago(minutes=3))
        part = self._alerts(mcp_client)["data"]["notifications"]
        assert list(part["type_counts"]) == ["Crash", "Earnings", "Moonshot"] and part["total"] == 3

    def test_ticker_counts_cover_only_rows_naming_the_ticker(self, mcp_client, alert_tables):
        _notify("Crash", "ZZAL1 fell", _ago(minutes=1))
        _notify("Crash", "ZZAL1 fell again", _ago(minutes=2))
        _notify("Moonshot", "ZZAL1 rose", _ago(minutes=3))
        _notify("Crash", "ZZAL1X fell", _ago(minutes=4))
        _notify("Earnings", "ZZAL2 reports", _ago(minutes=5))
        part = self._alerts(mcp_client, ticker="ZZAL1")["data"]["notifications"]
        assert part["total"] == 3 and part["type_counts"] == {"Crash": 2, "Moonshot": 1}
        assert len(part["rows"]) == 3 and part["truncated"] is False

    def test_alert_id_notifications_carry_no_counts(self, mcp_client, alert_tables):
        note_id = _notify("Crash", "ZZAL1 crashed", _ago(minutes=2))
        _notify("Crash", "ZZAL2 crashed", _ago(minutes=1))
        part = self._alerts(mcp_client, alert_id=note_id)["data"]["notifications"]
        assert set(part) == {"rows", "truncated"}

    def test_alert_id_trap_monitor_keeps_phase_counts_without_rows(self, mcp_client, alert_tables):
        note_id = _notify("Crash", "ZZAL1 crashed", _ago(minutes=2))
        _trap("ZZAL5", "BULL_TRAP_RISK", _ago(minutes=3))
        _trap("ZZAL6", "BULL_TRAP_RISK", _ago(minutes=3))
        _trap("ZZAL7", "NEUTRAL", _ago(minutes=3))
        trap = self._alerts(mcp_client, alert_id=note_id)["data"]["trap_monitor"]
        assert trap["rows"] == [] and trap["truncated"] is True
        assert trap["phase_counts"] == {"BULL_TRAP_RISK": 2} and trap["last_scan_at"] is not None

    def test_alert_id_without_flagged_tickers_is_not_truncated(self, mcp_client, alert_tables):
        note_id = _notify("Crash", "ZZAL1 crashed", _ago(minutes=2))
        _trap("ZZAL7", "NEUTRAL", _ago(minutes=3))
        trap = self._alerts(mcp_client, alert_id=note_id)["data"]["trap_monitor"]
        assert trap["rows"] == [] and trap["truncated"] is False

    def test_alert_id_with_ticker_keeps_that_tickers_trap_row(self, mcp_client, alert_tables):
        note_id = _notify("Crash", "ZZAL1 crashed", _ago(minutes=2))
        _trap("ZZAL1", "ACTIVE_SELLOFF", _ago(minutes=1))
        _trap("ZZAL2", "BULL_TRAP_RISK", _ago(minutes=1))
        trap = self._alerts(mcp_client, alert_id=note_id, ticker="ZZAL1")["data"]["trap_monitor"]
        assert [r["ticker"] for r in trap["rows"]] == ["ZZAL1"]

    def test_empty_log_returns_empty_lists_not_errors(self, mcp_client, alert_tables):
        data = self._alerts(mcp_client)["data"]
        assert data["notifications"] == {"total": 0, "type_counts": {}, "rows": [], "truncated": False}

    def test_reading_changes_nothing_and_leaves_alert_state_alone(self, mcp_client, alert_tables):
        _notify("Crash", "ZZAL1", _ago(minutes=1))
        _trap("ZZAL1", "ACTIVE_SELLOFF", _ago(minutes=1))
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

    def test_notification_rows_carry_ids(self, mcp_client, alert_tables):
        note_id = _notify("Crash", "ZZAL1 crashed", _ago(minutes=5))
        data = self._alerts(mcp_client, ticker="ZZAL1")["data"]
        assert data["notifications"]["rows"][0]["id"] == note_id

    def test_alert_id_returns_only_that_alert_with_the_long_text(self, mcp_client, alert_tables):
        _notify("Crash", "ZZAL9 other", _ago(minutes=1))
        note_id = _notify("Crash", "ZZAL1 " + "x" * (MCP_ALERT_DETAIL_TEXT_MAX_CHARS * 2), _ago(minutes=2))
        _trap("ZZAL1", "ACTIVE_SELLOFF", _ago(minutes=1))
        data = self._alerts(mcp_client, alert_id=note_id)["data"]
        rows = data["notifications"]["rows"]
        assert len(rows) == 1 and rows[0]["id"] == note_id and data["notifications"]["truncated"] is False
        assert len(rows[0]["text"]) == MCP_ALERT_DETAIL_TEXT_MAX_CHARS > MCP_ALERT_TEXT_MAX_CHARS
        assert data["trap_monitor"]["rows"] == [] and data["trap_monitor"]["truncated"] is True
        assert data["trap_monitor"]["phase_counts"] == {"ACTIVE_SELLOFF": 1}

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

    def test_ticker_filters_trap_monitor_rows(self, mcp_client, alert_tables):
        _trap("ZZAL1", "ACTIVE_SELLOFF", _ago(minutes=1))
        _trap("ZZAL2", "BULL_TRAP_RISK", _ago(minutes=1))
        data = self._alerts(mcp_client, ticker="ZZAL1")["data"]
        assert [r["ticker"] for r in data["trap_monitor"]["rows"]] == ["ZZAL1"]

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


@pytest.mark.restore_tables("system_notifications", "trap_monitor_results", "stock_signals")
class TestForensicFlags:
    def _data(self, mcp_client, **arguments):
        with patch("mcp_server.tools.get_alerts.get_portfolio_tickers", return_value=["ZZAH"]), \
             patch("mcp_server.tools.get_alerts.get_watchlist_only_tickers", return_value=["ZZAW", "ZZAC"]):
            return tool_data(call(mcp_client, "get_alerts", arguments))

    def _seed(self, rows):
        conn = get_connection()
        try:
            conn.execute("UPDATE stock_signals SET forensic_flags = NULL")
            conn.executemany("INSERT INTO stock_signals (ticker, forensic_flags) VALUES (?, ?)", rows)
            conn.commit()
        finally:
            conn.close()

    def test_current_flags_are_listed_without_an_alert(self, mcp_client):
        self._seed([("ZZAH", "altman,beneish"), ("ZZAW", "altman"), ("ZZAC", ""), ("ZZAX", "altman")])
        assert self._data(mcp_client)["data"]["forensic_flags"] == {"held": {"altman": ["ZZAH"], "beneish": ["ZZAH"]}, "watchlist": {"altman": ["ZZAW"]}}
        assert self._data(mcp_client, ticker="ZZAW")["data"]["forensic_flags"] == {"held": {}, "watchlist": {"altman": ["ZZAW"]}}

    def test_a_ticker_scored_but_not_judged_is_not_passed_off_as_clean(self, mcp_client):
        self._seed([("ZZAH", "altman")])
        conn = get_connection()
        try:
            conn.execute("INSERT INTO stock_signals (ticker, forensic_last_updated) VALUES ('ZZAW', '2026-12-01 07:00:00')")
            conn.commit()
        finally:
            conn.close()
        assert any("not a clean result" in line for line in self._data(mcp_client)["expected"])
        assert not any("not a clean result" in line for line in self._data(mcp_client, ticker="ZZAH").get("expected", []))

    def test_a_company_without_an_industry_is_named_as_not_judged(self, mcp_client):
        self._seed([("ZZAH", ""), ("ZZAW", "altman")])
        conn = get_connection()
        try:
            conn.execute("UPDATE stock_signals SET forensic_unsuited = 'piotroski,altman,beneish,industry_unknown' WHERE ticker = 'ZZAH'")
            conn.commit()
        finally:
            conn.close()
        assert any("industry is missing (ZZAH)" in line for line in self._data(mcp_client)["expected"])
        assert not any("industry is missing" in line for line in self._data(mcp_client, ticker="ZZAW").get("expected", []))

    def test_flags_not_judged_yet_are_expected_not_a_fault(self, mcp_client):
        self._seed([])
        answer = self._data(mcp_client)
        assert answer["data"]["forensic_flags"] is None
        assert any("Forensic flags" in line for line in answer["expected"]) and not any("Forensic" in line for line in answer["missing"])
