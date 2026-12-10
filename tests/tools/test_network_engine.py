"""Unit tests for tools/network_engine.py.

Covers the one-time IPv6 latch (trigger, dedup, restore), interface selection and the routing setting.
"""
import json
import time
from unittest.mock import patch

import pytest

import tools.network_engine as ne

pytestmark = pytest.mark.restore_tables("data_source_call_stats", "data_source_call_log")


@pytest.fixture(autouse=True)
def reset_global_state():
    """Reset the IPv6 latch, its init-guard and the routing counter before and after every test."""
    original_flag = ne._IPV6_FAULT_FLAG
    ne.GLOBAL_IPV6_STATUS.update({"is_failing": False, "last_error": "", "last_fail_time": 0.0})
    ne._latch_initialized = False
    ne._routing_counter = 0
    yield
    ne.GLOBAL_IPV6_STATUS.update({"is_failing": False, "last_error": "", "last_fail_time": 0.0})
    ne._latch_initialized = False
    ne._routing_counter = 0
    ne._IPV6_FAULT_FLAG = original_flag


# ── _trigger_fallback_alert ───────────────────────────────────────────────────

class TestTriggerFallbackAlert:
    def _call(self, tmp_path):
        ne._IPV6_FAULT_FLAG = tmp_path / "fault.flag"
        with patch("tools.network_engine.notify") as mock_notify:
            ne._trigger_fallback_alert("::1", "test-ctx", "err-summary", "trace-detail", {})
        return mock_notify

    def test_sets_is_failing_latch(self, tmp_path):
        self._call(tmp_path)
        assert ne.GLOBAL_IPV6_STATUS["is_failing"] is True

    def test_records_error_and_fail_time(self, tmp_path):
        self._call(tmp_path)
        assert ne.GLOBAL_IPV6_STATUS["last_error"] == "err-summary"
        assert ne.GLOBAL_IPV6_STATUS["last_fail_time"] > 0

    def test_dispatches_notification_through_router(self, tmp_path):
        mock_notify = self._call(tmp_path)
        mock_notify.assert_called_once()
        args, kwargs = mock_notify.call_args
        assert args[0] == "network_fault"
        assert args[1] == "Network Fault"
        assert "test-ctx" in args[2]
        assert "err-summary" in args[2]

    def test_writes_flag_file_with_timestamp(self, tmp_path):
        self._call(tmp_path)
        flag = tmp_path / "fault.flag"
        assert flag.exists()
        data = json.loads(flag.read_text())
        assert "timestamp" in data
        assert data["error"] == "err-summary"

    def test_second_call_is_noop(self, tmp_path):
        ne.GLOBAL_IPV6_STATUS["is_failing"] = True
        ne._IPV6_FAULT_FLAG = tmp_path / "fault.flag"
        with patch("tools.network_engine.notify") as mock_notify:
            ne._trigger_fallback_alert("::1", "ctx", "err", "trace", {})
        mock_notify.assert_not_called()


# ── _maybe_restore_latch ──────────────────────────────────────────────────────

class TestMaybeRestoreLatch:
    def test_sets_latch_for_recent_fault_flag(self, tmp_path):
        flag = tmp_path / "fault.flag"
        flag.write_text(json.dumps({"timestamp": time.time() - 60, "error": "recent"}))
        ne._IPV6_FAULT_FLAG = flag
        ne._maybe_restore_latch()
        assert ne.GLOBAL_IPV6_STATUS["is_failing"] is True

    def test_ignores_flag_older_than_one_hour(self, tmp_path):
        flag = tmp_path / "fault.flag"
        flag.write_text(json.dumps({"timestamp": time.time() - 7200, "error": "old"}))
        ne._IPV6_FAULT_FLAG = flag
        ne._maybe_restore_latch()
        assert ne.GLOBAL_IPV6_STATUS["is_failing"] is False

    def test_missing_flag_file_is_safe(self, tmp_path):
        ne._IPV6_FAULT_FLAG = tmp_path / "nonexistent.flag"
        ne._maybe_restore_latch()
        assert ne.GLOBAL_IPV6_STATUS["is_failing"] is False

    def test_corrupted_flag_file_is_safe(self, tmp_path):
        flag = tmp_path / "fault.flag"
        flag.write_text("{ not valid json")
        ne._IPV6_FAULT_FLAG = flag
        ne._maybe_restore_latch()
        assert ne.GLOBAL_IPV6_STATUS["is_failing"] is False

    def test_initialises_only_once_per_process(self, tmp_path):
        flag = tmp_path / "fault.flag"
        flag.write_text(json.dumps({"timestamp": time.time() - 60, "error": "test"}))
        ne._IPV6_FAULT_FLAG = flag
        ne._maybe_restore_latch()
        assert ne.GLOBAL_IPV6_STATUS["is_failing"] is True
        ne.GLOBAL_IPV6_STATUS["is_failing"] = False
        ne._maybe_restore_latch()
        assert ne.GLOBAL_IPV6_STATUS["is_failing"] is False, (
            "Second call must be a no-op — _latch_initialized guard failed"
        )



# ── _select_interface ─────────────────────────────────────────────────────────

class TestSelectInterface:
    def test_ipv4_only(self):
        assert ne._select_interface(True, False) == "ipv4"

    def test_ipv6_only(self):
        assert ne._select_interface(False, True) == "ipv6"

    def test_dual_alternates(self):
        ne._routing_counter = 0
        assert ne._select_interface(True, True) == "ipv4"
        assert ne._select_interface(True, True) == "ipv6"
        assert ne._select_interface(True, True) == "ipv4"

    def test_neither_defaults_to_ipv4(self):
        assert ne._select_interface(False, False) == "ipv4"



# ── call_stats (DB function) ─────────────────────────────────────────

class TestYahooCallStats:
    def test_returns_empty_list_when_no_rows(self):
        from db import data_sources as ds
        rows = ds.call_stats("yahoo", days=8)
        assert isinstance(rows, list)

    def test_returns_inserted_rows(self):
        from db import data_sources as ds
        from db import database as db
        conn = db.get_connection()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO data_source_call_stats (date, source, interface, calls, ok, rate_limited, failed) "
                "VALUES ('2099-01-01', 'yahoo', 'ipv4', 3, 2, 1, 0)"
            )
            conn.execute(
                "INSERT OR REPLACE INTO data_source_call_stats (date, source, interface, calls, ok, rate_limited, failed) "
                "VALUES ('2099-01-01', 'yahoo', 'ipv6', 2, 2, 0, 0)"
            )
            conn.commit()
        finally:
            conn.close()
        rows = ds.call_stats("yahoo", days=8)
        dates = [r["date"] for r in rows]
        assert "2099-01-01" in dates
        row = next(r for r in rows if r["date"] == "2099-01-01")
        assert row["total_calls"] == 5
        assert row["ipv4_calls"] == 3
        assert row["ipv6_calls"] == 2
        assert row["rate_limited"] == 1
        assert row["failed"] == 0

    def test_respects_days_limit(self):
        from db import data_sources as ds
        from db import database as db
        conn = db.get_connection()
        try:
            for i in range(10):
                conn.execute(
                    "INSERT OR REPLACE INTO data_source_call_stats (date, source, interface, calls, ok, rate_limited, failed) "
                    "VALUES (?, 'yahoo', 'ipv4', 1, 1, 0, 0)",
                    ("2099-02-%02d" % (i + 1),),
                )
            conn.commit()
        finally:
            conn.close()
        rows = ds.call_stats("yahoo", days=3)
        assert len(rows) <= 3


class TestYahooCallLog:
    def test_returns_empty_list_for_unknown_date(self):
        from db import data_sources as ds
        assert ds.call_log("yahoo", "2099-04-01") == []

    def test_aggregates_by_minute_job_and_status(self):
        from db import data_sources as ds
        from db import database as db
        conn = db.get_connection()
        try:
            for _ in range(3):
                conn.execute(
                    "INSERT INTO data_source_call_log (call_time, date, source, interface, status, job_id, action_context) "
                    "VALUES ('2099-04-02 09:05:12', '2099-04-02', 'yahoo', 'ipv4', 'ok', 'quant_analysis_job', 'x')"
                )
            conn.commit()
        finally:
            conn.close()
        rows = ds.call_log("yahoo", "2099-04-02")
        assert len(rows) == 1
        assert rows[0]["minute_ts"] == "2099-04-02 09:05"
        assert rows[0]["job_id"] == "quant_analysis_job"
        assert rows[0]["status"] == "ok"
        assert rows[0]["call_count"] == 3


class TestNetworkRouting:
    """network_routing() is the one reader of the Advanced Network routing, shared by Yahoo, the network-status route and the Google News Fetcher."""

    @pytest.mark.parametrize("cfg,expected", [
        ({"YAHOO_IPV6_ADDRESS": "", "YAHOO_USE_IPV4": True, "YAHOO_USE_IPV6": False}, (True, False, False)),
        ({"YAHOO_IPV6_ADDRESS": "::1", "YAHOO_USE_IPV4": True, "YAHOO_USE_IPV6": True}, (True, True, True)),
        ({"YAHOO_IPV6_ADDRESS": "::1", "YAHOO_USE_IPV4": False, "YAHOO_USE_IPV6": True}, (False, True, False)),
        ({"YAHOO_IPV6_ADDRESS": "", "YAHOO_USE_IPV4": True, "YAHOO_USE_IPV6": True}, (True, False, False)),
        ({"YAHOO_IPV6_ADDRESS": " ::1 ", "YAHOO_USE_IPV4": True}, (True, True, True)),
        ({}, (True, False, False)),
    ])
    def test_reads_the_settings(self, cfg, expected):
        with patch("tools.network_engine._maybe_restore_latch"):
            routing = ne.network_routing(cfg)
        assert (routing.use_ipv4, routing.use_ipv6, routing.dual) == expected
        if routing.use_ipv6:
            assert routing.ipv6_address == "::1"

    def test_a_hard_ipv6_fault_leaves_ipv4_only(self):
        ne.GLOBAL_IPV6_STATUS["is_failing"] = True
        cfg = {"YAHOO_IPV6_ADDRESS": "::1", "YAHOO_USE_IPV4": False, "YAHOO_USE_IPV6": True}
        with patch("tools.network_engine._maybe_restore_latch"):
            routing = ne.network_routing(cfg)
            configured = ne.network_routing(cfg, apply_fault_latch=False)
        assert (routing.use_ipv4, routing.use_ipv6) == (True, False)
        assert (configured.use_ipv4, configured.use_ipv6) == (False, True)

    def test_restores_the_latch_from_the_flag_file_first(self):
        with patch("tools.network_engine._maybe_restore_latch") as restore:
            ne.network_routing({"YAHOO_USE_IPV4": True})
        restore.assert_called_once()


class TestSingleRoute:
    def test_ipv4_when_it_is_on(self):
        import socket
        with patch("tools.network_engine.network_routing", return_value=ne.NetworkRouting(True, True, "::1")):
            assert ne.single_route() == ("ipv4", socket.AF_INET, None)

    def test_ipv6_with_its_address_when_only_ipv6_is_on(self):
        import socket
        with patch("tools.network_engine.network_routing", return_value=ne.NetworkRouting(False, True, "2001:db8::1")):
            assert ne.single_route() == ("ipv6", socket.AF_INET6, "2001:db8::1")
