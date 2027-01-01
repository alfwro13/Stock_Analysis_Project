"""Unit tests for data_sources/yahoo_transport.py: sessions, retry patching, the 429 breaker on the Yahoo ProviderGate and the call accounting.

No real network calls; curl_cffi Session is mocked throughout.
"""
import contextlib
import json
import logging
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
import requests

import data_sources.yahoo_engine as yahoo_engine
import data_sources.yahoo_transport as yt
import tools.network_engine as ne
from data_sources import gate as gate_module
from db.database import get_connection

pytestmark = pytest.mark.restore_tables("data_source_state", "data_source_call_stats", "data_source_call_log")


@pytest.fixture(autouse=True)
def reset_global_state():
    """Reset the IPv6 latch, the Yahoo gate (process-wide: a tripped breaker or stored cooldown would leak into later tests), the routing counter and the cached-session pool before and after every test; a stale cached MagicMock from an earlier test would otherwise satisfy a later `is mock_session` assertion for the wrong reason."""
    def reset():
        gate_module.flush()
        ne.GLOBAL_IPV6_STATUS.update({"is_failing": False, "last_error": "", "last_fail_time": 0.0})
        ne._latch_initialized = False
        ne._routing_counter = 0
        yt._session_cache.clear()
        yt.GATE._ready = threading.Event()
        yt.GATE._ready.set()
        yt.GATE._trips = 0
        yt.GATE._trips_since_ok = 0
        yt.GATE._has_refusals = False
        yt.GATE._last_success_persist = None
        yt.GATE._loaded = True

    reset()
    yield
    reset()


# ── yahoo_connection_boundary ─────────────────────────────────────────────────

class TestYahooConnectionBoundary:
    _ipv4_only_cfg = {"YAHOO_IPV6_ADDRESS": "", "YAHOO_USE_IPV4": True, "YAHOO_USE_IPV6": False}
    _ipv6_only_cfg = {"YAHOO_IPV6_ADDRESS": "::1", "YAHOO_USE_IPV4": False, "YAHOO_USE_IPV6": True}
    _dual_cfg      = {"YAHOO_IPV6_ADDRESS": "::1", "YAHOO_USE_IPV4": True,  "YAHOO_USE_IPV6": True}

    def test_yields_standard_session_when_no_ipv6_configured(self):
        mock_session = MagicMock()
        with patch("data_sources.yahoo_transport.load_config", return_value=self._ipv4_only_cfg), \
             patch("data_sources.yahoo_transport.cffi_requests.Session", return_value=mock_session), \
             patch("data_sources.yahoo_transport._patch_session_with_retries"), \
             patch("data_sources.yahoo_transport._maybe_restore_latch"), \
             patch("data_sources.yahoo_transport.GATE.record_call"):
            with yt.yahoo_connection_boundary("test") as session:
                assert session is mock_session
        mock_session.close.assert_not_called()

    def test_ipv4_session_is_reused_across_calls(self):
        mock_session = MagicMock()
        with patch("data_sources.yahoo_transport.load_config", return_value=self._ipv4_only_cfg), \
             patch("data_sources.yahoo_transport.cffi_requests.Session", return_value=mock_session) as mock_ctor, \
             patch("data_sources.yahoo_transport._patch_session_with_retries"), \
             patch("data_sources.yahoo_transport._maybe_restore_latch"), \
             patch("data_sources.yahoo_transport.GATE.record_call"):
            with yt.yahoo_connection_boundary("first") as session_a:
                assert session_a is mock_session
            with yt.yahoo_connection_boundary("second") as session_b:
                assert session_b is mock_session
        mock_ctor.assert_called_once()
        mock_session.close.assert_not_called()

    def test_ipv4_only_failover_session_never_reused(self):
        # The IPv6-only failover branch is deliberately excluded from session caching (see
        # _session_cache's module docstring) — each call must still build (and close) its own
        # fresh session.
        mock_session_1 = MagicMock()
        mock_session_2 = MagicMock()
        with patch("data_sources.yahoo_transport.load_config", return_value=self._ipv6_only_cfg), \
             patch("data_sources.yahoo_transport.create_failover_session", side_effect=[mock_session_1, mock_session_2]) as mock_cfs, \
             patch("data_sources.yahoo_transport._maybe_restore_latch"), \
             patch("data_sources.yahoo_transport.GATE.record_call"):
            with yt.yahoo_connection_boundary("first") as session_a:
                assert session_a is mock_session_1
            with yt.yahoo_connection_boundary("second") as session_b:
                assert session_b is mock_session_2
        assert mock_cfs.call_count == 2
        mock_session_1.close.assert_called_once()
        mock_session_2.close.assert_called_once()

    def test_falls_back_to_standard_when_latch_is_set(self):
        ne.GLOBAL_IPV6_STATUS["is_failing"] = True
        mock_session = MagicMock()
        with patch("data_sources.yahoo_transport.load_config", return_value=self._ipv6_only_cfg), \
             patch("data_sources.yahoo_transport.cffi_requests.Session", return_value=mock_session), \
             patch("data_sources.yahoo_transport._patch_session_with_retries"), \
             patch("data_sources.yahoo_transport._maybe_restore_latch"), \
             patch("data_sources.yahoo_transport.GATE.record_call"):
            with yt.yahoo_connection_boundary("test") as session:
                assert session is mock_session

    def test_calls_create_failover_session_when_ipv6_only(self):
        mock_session = MagicMock()
        with patch("data_sources.yahoo_transport.load_config", return_value=self._ipv6_only_cfg), \
             patch("data_sources.yahoo_transport.create_failover_session", return_value=mock_session) as mock_cfs, \
             patch("data_sources.yahoo_transport._maybe_restore_latch"), \
             patch("data_sources.yahoo_transport.GATE.record_call"):
            with yt.yahoo_connection_boundary("test") as session:
                assert session is mock_session
        mock_cfs.assert_called_once_with("::1", "test", self._ipv6_only_cfg, defer_retry=False)
        mock_session.close.assert_called_once()

    def test_ipv6_only_defers_the_retry_to_the_caller_when_asked_to_raise_on_transient(self):
        mock_session = MagicMock()
        mock_session._transient_failures = 0
        with patch("data_sources.yahoo_transport.load_config", return_value=self._ipv6_only_cfg), \
             patch("data_sources.yahoo_transport.create_failover_session", return_value=mock_session) as mock_cfs, \
             patch("data_sources.yahoo_transport._maybe_restore_latch"), \
             patch("data_sources.yahoo_transport.GATE.record_call"):
            with yt.yahoo_connection_boundary("test", raise_on_transient=True):
                pass
        mock_cfs.assert_called_once_with("::1", "test", self._ipv6_only_cfg, defer_retry=True)

    def test_dual_mode_uses_plain_ipv6_session(self):
        mock_session = MagicMock()
        ne._routing_counter = 1  # force ipv6 on first call (odd counter → ipv6)
        with patch("data_sources.yahoo_transport.load_config", return_value=self._dual_cfg), \
             patch("data_sources.yahoo_transport.cffi_requests.Session", return_value=mock_session), \
             patch("data_sources.yahoo_transport._patch_session_with_retries") as mock_patch, \
             patch("data_sources.yahoo_transport._maybe_restore_latch"), \
             patch("data_sources.yahoo_transport.GATE.record_call"):
            with yt.yahoo_connection_boundary("test") as session:
                assert session is mock_session
        mock_patch.assert_called_once()

    def test_dual_mode_uses_ipv4_session(self):
        mock_session = MagicMock()
        ne._routing_counter = 0  # force ipv4 (even counter → ipv4)
        with patch("data_sources.yahoo_transport.load_config", return_value=self._dual_cfg), \
             patch("data_sources.yahoo_transport.cffi_requests.Session", return_value=mock_session), \
             patch("data_sources.yahoo_transport._patch_session_with_retries") as mock_patch, \
             patch("data_sources.yahoo_transport._maybe_restore_latch"), \
             patch("data_sources.yahoo_transport.GATE.record_call"):
            with yt.yahoo_connection_boundary("test") as session:
                assert session is mock_session
        mock_patch.assert_called_once()

    def test_stat_incremented_on_success(self):
        mock_session = MagicMock()
        with patch("data_sources.yahoo_transport.load_config", return_value=self._ipv4_only_cfg), \
             patch("data_sources.yahoo_transport.cffi_requests.Session", return_value=mock_session), \
             patch("data_sources.yahoo_transport._patch_session_with_retries"), \
             patch("data_sources.yahoo_transport._maybe_restore_latch"), \
             patch("data_sources.yahoo_transport.GATE.record_call") as mock_inc:
            with yt.yahoo_connection_boundary("test"):
                pass
        mock_inc.assert_called_once_with("ipv4", "ok", dataset=None, action_context="test", lib_logged_errors=0, problem=None, counts=True)

    def test_stat_incremented_as_error_on_exception(self):
        mock_session = MagicMock()
        with patch("data_sources.yahoo_transport.load_config", return_value=self._ipv4_only_cfg), \
             patch("data_sources.yahoo_transport.cffi_requests.Session", return_value=mock_session), \
             patch("data_sources.yahoo_transport._patch_session_with_retries"), \
             patch("data_sources.yahoo_transport._maybe_restore_latch"), \
             patch("data_sources.yahoo_transport.GATE.record_call") as mock_inc:
            with pytest.raises(RuntimeError):
                with yt.yahoo_connection_boundary("test"):
                    raise RuntimeError("boom")
        mock_inc.assert_called_once_with("ipv4", "failed", dataset=None, action_context="test", lib_logged_errors=0, problem=None, counts=True)

    def test_stat_incremented_as_429_on_rate_limit(self):
        mock_session = MagicMock()
        with patch("data_sources.yahoo_transport.load_config", return_value=self._ipv4_only_cfg), \
             patch("data_sources.yahoo_transport.cffi_requests.Session", return_value=mock_session), \
             patch("data_sources.yahoo_transport._patch_session_with_retries"), \
             patch("data_sources.yahoo_transport._maybe_restore_latch"), \
             patch("data_sources.yahoo_transport.GATE.record_call") as mock_inc:
            with pytest.raises(yt._RateLimitedError):
                with yt.yahoo_connection_boundary("test"):
                    raise yt._RateLimitedError("rate limited")
        mock_inc.assert_called_once_with("ipv4", "rate_limited", dataset=None, action_context="test", lib_logged_errors=0, problem=None, counts=True)

    def test_stat_incremented_as_429_when_breaker_trips_without_raising(self):
        mock_session = MagicMock()
        with patch("data_sources.yahoo_transport.load_config", return_value=self._ipv4_only_cfg), \
             patch("data_sources.yahoo_transport.cffi_requests.Session", return_value=mock_session), \
             patch("data_sources.yahoo_transport._patch_session_with_retries"), \
             patch("data_sources.yahoo_transport._maybe_restore_latch"), \
             patch("data_sources.yahoo_transport.yahoo_rate_limit_trips", side_effect=[4, 5]), \
             patch("data_sources.yahoo_transport.GATE.record_call") as mock_inc:
            with yt.yahoo_connection_boundary("test"):
                pass
        mock_inc.assert_called_once_with("ipv4", "rate_limited", dataset=None, action_context="test", lib_logged_errors=0, problem=None, counts=True)

    def test_stat_is_429_when_a_refused_call_is_swallowed_during_a_cooldown(self):
        yt.GATE._ready.clear()
        with patch("data_sources.yahoo_transport.load_config", return_value=self._ipv4_only_cfg), \
             patch("data_sources.yahoo_transport.cffi_requests.Session", return_value=MagicMock()), \
             patch("data_sources.yahoo_transport._patch_session_with_retries"), \
             patch("data_sources.yahoo_transport._maybe_restore_latch"), \
             patch("data_sources.yahoo_transport.GATE.record_call") as mock_inc:
            with yt.yahoo_connection_boundary("test"):
                pass
        yt.GATE._ready.set()
        mock_inc.assert_called_once_with("ipv4", "rate_limited", dataset=None, action_context="test", lib_logged_errors=0, problem=None, counts=True)

    def test_stat_stays_success_when_no_trip_happened(self):
        mock_session = MagicMock()
        with patch("data_sources.yahoo_transport.load_config", return_value=self._ipv4_only_cfg), \
             patch("data_sources.yahoo_transport.cffi_requests.Session", return_value=mock_session), \
             patch("data_sources.yahoo_transport._patch_session_with_retries"), \
             patch("data_sources.yahoo_transport._maybe_restore_latch"), \
             patch("data_sources.yahoo_transport.yahoo_rate_limit_trips", side_effect=[4, 4]), \
             patch("data_sources.yahoo_transport.GATE.record_call") as mock_inc:
            with yt.yahoo_connection_boundary("test"):
                pass
        mock_inc.assert_called_once_with("ipv4", "ok", dataset=None, action_context="test", lib_logged_errors=0, problem=None, counts=True)

    def test_stat_stays_error_when_a_trip_overlaps_a_raised_failure(self):
        mock_session = MagicMock()
        with patch("data_sources.yahoo_transport.load_config", return_value=self._ipv4_only_cfg), \
             patch("data_sources.yahoo_transport.cffi_requests.Session", return_value=mock_session), \
             patch("data_sources.yahoo_transport._patch_session_with_retries"), \
             patch("data_sources.yahoo_transport._maybe_restore_latch"), \
             patch("data_sources.yahoo_transport.yahoo_rate_limit_trips", side_effect=[4, 5]), \
             patch("data_sources.yahoo_transport.GATE.record_call") as mock_inc:
            with pytest.raises(RuntimeError):
                with yt.yahoo_connection_boundary("test"):
                    raise RuntimeError("boom")
        mock_inc.assert_called_once_with("ipv4", "failed", dataset=None, action_context="test", lib_logged_errors=0, problem=None, counts=True)

    def test_yfinance_logged_errors_counted_without_being_raised(self):
        import logging as _logging
        mock_session = MagicMock()
        with patch("data_sources.yahoo_transport.load_config", return_value=self._ipv4_only_cfg), \
             patch("data_sources.yahoo_transport.cffi_requests.Session", return_value=mock_session), \
             patch("data_sources.yahoo_transport._patch_session_with_retries"), \
             patch("data_sources.yahoo_transport._maybe_restore_latch"), \
             patch("data_sources.yahoo_transport.GATE.record_call") as mock_inc:
            with yt.yahoo_connection_boundary("test"):
                _logging.getLogger("yfinance").error("$FAKE.L: possibly delisted; no price data found")
        mock_inc.assert_called_once_with("ipv4", "ok", dataset=None, action_context="test", lib_logged_errors=1, problem=None, counts=True)


class TestPatchSessionWithRetries:
    def test_success_response_returned_as_is(self):
        session = MagicMock()
        ok_response = MagicMock(status_code=200)
        session.request = MagicMock(return_value=ok_response)
        yt._patch_session_with_retries(session, "test-ctx", timeout=5)
        assert session.request("GET", "http://example.com") is ok_response
        assert session._transient_failures == 0

    def test_500_raises_at_once_without_sleeping_and_is_recorded(self):
        session = MagicMock()
        original = MagicMock(return_value=MagicMock(status_code=500))
        session.request = original
        yt._patch_session_with_retries(session, "test-ctx", timeout=5)
        with patch("time.sleep") as mock_sleep:
            with pytest.raises(ne._TransientHTTPError, match="test-ctx"):
                session.request("GET", "http://example.com")
        mock_sleep.assert_not_called()
        assert original.call_count == 1
        assert session._transient_failures == 1

    def test_timeout_is_recorded_and_reraised_without_sleeping(self):
        session = MagicMock()
        session.request = MagicMock(side_effect=Exception("curl: (28) Operation timed out"))
        yt._patch_session_with_retries(session, "test-ctx", timeout=5)
        with patch("time.sleep") as mock_sleep:
            with pytest.raises(Exception, match="timed out"):
                session.request("GET", "http://example.com")
        mock_sleep.assert_not_called()
        assert session._transient_failures == 1
        assert "timed out" in session._last_transient_error

    def test_http2_framing_error_is_recorded_as_transient(self):
        session = MagicMock()
        session.request = MagicMock(side_effect=Exception(
            "Failed to perform, curl: (16) Error in the HTTP2 framing layer."))
        yt._patch_session_with_retries(session, "test-ctx", timeout=5)
        with pytest.raises(Exception, match="HTTP2 framing"):
            session.request("GET", "http://example.com")
        assert session._transient_failures == 1
        assert "curl: (16)" in session._last_transient_error

    def test_other_libcurl_codes_are_not_transient(self):
        session = MagicMock()
        session.request = MagicMock(side_effect=Exception("curl: (60) SSL certificate problem"))
        yt._patch_session_with_retries(session, "test-ctx", timeout=5)
        with pytest.raises(Exception, match="SSL certificate"):
            session.request("GET", "http://example.com")
        assert session._transient_failures == 0

    def test_non_transient_error_is_not_recorded(self):
        session = MagicMock()
        session.request = MagicMock(side_effect=ValueError("bad url"))
        yt._patch_session_with_retries(session, "test-ctx", timeout=5)
        with pytest.raises(ValueError):
            session.request("GET", "http://example.com")
        assert session._transient_failures == 0

    def test_429_raises_rate_limited_error_without_retry(self):
        session = MagicMock()
        original = MagicMock(return_value=MagicMock(status_code=429))
        session.request = original
        with patch("data_sources.yahoo_transport._enter_yahoo_rate_limit") as mock_enter:
            yt._patch_session_with_retries(session, "test-ctx", timeout=5)
            with pytest.raises(yt._RateLimitedError):
                session.request("GET", "http://example.com")
        mock_enter.assert_called_once_with("test-ctx")
        assert original.call_count == 1
        assert session._transient_failures == 0

    def test_request_is_not_sent_while_the_rate_limit_cooldown_is_open(self):
        session = MagicMock()
        original = MagicMock(return_value=MagicMock(status_code=200))
        session.request = original
        yt._patch_session_with_retries(session, "test-ctx", timeout=5)
        yt.GATE._ready.clear()
        with pytest.raises(yt._RateLimitedError, match="not sent"):
            session.request("GET", "http://example.com")
        original.assert_not_called()
        assert session._transient_failures == 0
        yt.GATE._ready.set()
        assert session.request("GET", "http://example.com").status_code == 200

    def test_second_call_does_not_rewrap_a_reused_session(self):
        session = MagicMock()
        session.request = MagicMock(return_value=MagicMock(status_code=200))
        yt._patch_session_with_retries(session, "first-ctx", timeout=5)
        wrapped_once = session.request
        yt._patch_session_with_retries(session, "second-ctx", timeout=5)
        assert session.request is wrapped_once

    def test_reused_session_error_reports_latest_action_context(self):
        session = MagicMock()
        session.request = MagicMock(return_value=MagicMock(status_code=500))
        yt._patch_session_with_retries(session, "first-ctx", timeout=5)
        yt._patch_session_with_retries(session, "second-ctx", timeout=5)
        with pytest.raises(ne._TransientHTTPError, match="second-ctx"):
            session.request("GET", "http://example.com")

    def test_worker_thread_failure_is_recorded_on_the_session(self):
        session = MagicMock()
        session.request = MagicMock(side_effect=Exception("curl: (28) Operation timed out"))
        yt._patch_session_with_retries(session, "history:AAPL", timeout=5)

        def worker():
            with pytest.raises(Exception, match="timed out"):
                session.request("GET", "http://example.com")

        thread = threading.Thread(target=worker)
        thread.start()
        thread.join()
        assert session._transient_failures == 1


class TestBoundaryRaiseOnTransient:
    @pytest.fixture
    def make_session(self):
        cfg = {"YAHOO_USE_IPV4": True, "YAHOO_USE_IPV6": False, "YAHOO_IPV6_ADDRESS": ""}
        holder = {}

        def build(request):
            session = MagicMock()
            session.request = request
            yt._patch_session_with_retries(session, "test-ctx", timeout=5)
            holder["session"] = session
            return session

        with patch("data_sources.yahoo_transport.load_config", return_value=cfg), \
             patch("data_sources.yahoo_transport._cached_plain_session", side_effect=lambda *a: holder["session"]), \
             patch("data_sources.yahoo_transport._maybe_restore_latch"), \
             patch("data_sources.yahoo_transport.GATE.record_call"):
            yield build

    def test_failure_swallowed_by_the_caller_still_raises_transient(self, make_session):
        session = make_session(MagicMock(side_effect=Exception("curl: (28) Operation timed out")))
        with pytest.raises(ne._TransientNetworkError, match="timed out"):
            with yt.yahoo_connection_boundary("test-ctx", raise_on_transient=True):
                try:
                    session.request("GET", "http://example.com")
                except Exception:
                    pass

    def test_http2_framing_error_swallowed_by_the_caller_raises_transient(self, make_session):
        session = make_session(MagicMock(side_effect=Exception("curl: (16) Error in the HTTP2 framing layer")))
        with pytest.raises(ne._TransientNetworkError, match="HTTP2 framing"):
            with yt.yahoo_connection_boundary("test-ctx", raise_on_transient=True):
                try:
                    session.request("GET", "http://example.com")
                except Exception:
                    pass

    def test_exception_from_the_body_is_converted(self, make_session):
        session = make_session(MagicMock(return_value=MagicMock(status_code=503)))
        with pytest.raises(ne._TransientNetworkError):
            with yt.yahoo_connection_boundary("test-ctx", raise_on_transient=True):
                session.request("GET", "http://example.com")

    def test_last_attempt_lets_the_original_exception_through(self, make_session):
        session = make_session(MagicMock(return_value=MagicMock(status_code=503)))
        with pytest.raises(ne._TransientHTTPError):
            with yt.yahoo_connection_boundary("test-ctx", raise_on_transient=False):
                session.request("GET", "http://example.com")

    def test_clean_call_does_not_raise(self, make_session):
        session = make_session(MagicMock(return_value=MagicMock(status_code=200)))
        with yt.yahoo_connection_boundary("test-ctx", raise_on_transient=True):
            session.request("GET", "http://example.com")

    def test_earlier_failures_on_a_reused_session_are_ignored(self, make_session):
        session = make_session(MagicMock(return_value=MagicMock(status_code=200)))
        session._transient_failures = 5
        with yt.yahoo_connection_boundary("test-ctx", raise_on_transient=True):
            session.request("GET", "http://example.com")


class TestClearYfinanceCrumb:
    """yfinance holds YfData._cookie_lock (a plain Lock) while it fetches the crumb, and a 429 on that very
    request reaches _clear_yfinance_crumb on the same thread: waiting for the lock hung prod's Yahoo callers."""

    @staticmethod
    def _instance():
        return SimpleNamespace(_cookie_lock=threading.Lock(), _crumb="crumb", _cookie="cookie")

    @staticmethod
    def _run_in_thread(target):
        finished = threading.Event()

        def wrapper():
            target()
            finished.set()

        threading.Thread(target=wrapper, daemon=True).start()
        return finished

    def test_clears_crumb_and_cookie_and_releases_the_lock(self):
        inst = self._instance()
        with patch("yfinance.data.YfData._instances", {"k": inst}):
            yt._clear_yfinance_crumb()
        assert inst._crumb is None and inst._cookie is None
        assert not inst._cookie_lock.locked()

    def test_does_not_wait_for_a_lock_the_calling_thread_holds(self):
        inst = self._instance()

        def hold_and_clear():
            with inst._cookie_lock:
                yt._clear_yfinance_crumb()

        with patch("yfinance.data.YfData._instances", {"k": inst}):
            assert self._run_in_thread(hold_and_clear).wait(5)
        assert inst._crumb == "crumb"

    def test_rate_limit_trip_from_a_thread_holding_the_crumb_lock_returns(self):
        inst = self._instance()

        def hold_and_trip():
            with inst._cookie_lock:
                yt._enter_yahoo_rate_limit("crumb fetch")

        with patch("yfinance.data.YfData._instances", {"k": inst}), \
             patch("data_sources.yahoo_transport.GATE.cooldown_seconds", 0):
            assert self._run_in_thread(hold_and_trip).wait(5)
            assert yt.GATE.wait_ready(5)


class TestRateLimitTripCounter:
    def test_a_429_response_counts_one_trip(self):
        session = MagicMock()
        session.request = MagicMock(return_value=MagicMock(status_code=429))
        yt._patch_session_with_retries(session, "test-ctx", timeout=5)
        before = yt.yahoo_rate_limit_trips()
        with patch("data_sources.yahoo_transport._clear_yfinance_crumb"), \
             patch("data_sources.yahoo_transport.GATE.cooldown_seconds", 0):
            with pytest.raises(yt._RateLimitedError):
                session.request("GET", "http://example.com")
            assert yt.GATE.wait_ready(5)
        assert yt.yahoo_rate_limit_trips() == before + 1

    def test_a_429_during_an_open_cooldown_is_not_another_trip(self):
        before = yt.yahoo_rate_limit_trips()
        yt.GATE._ready.clear()
        yt._enter_yahoo_rate_limit("test-ctx")
        assert yt.yahoo_rate_limit_trips() == before


class TestCreateFailoverSession:
    def test_does_not_send_while_the_rate_limit_cooldown_is_open(self):
        mock_session = MagicMock()
        original = MagicMock(return_value=MagicMock(status_code=200))
        mock_session.request = original
        with patch("data_sources.yahoo_transport.cffi_requests.Session", return_value=mock_session):
            session = yt.create_failover_session("::1", "test-ctx", {})
            yt.GATE._ready.clear()
            with pytest.raises(yt._RateLimitedError, match="not sent"):
                session.request("GET", "http://example.com")
        original.assert_not_called()

    def test_a_500_is_recorded_and_raised_without_sleeping_or_retrying(self):
        mock_session = MagicMock()
        original = MagicMock(return_value=MagicMock(status_code=500))
        mock_session.request = original
        with patch("data_sources.yahoo_transport.cffi_requests.Session", return_value=mock_session), \
             patch("time.sleep") as mock_sleep, \
             patch("data_sources.yahoo_transport._trigger_fallback_alert") as mock_alert:
            session = yt.create_failover_session("::1", "test-ctx", {})
            with pytest.raises(ne._TransientHTTPError, match="test-ctx"):
                session.request("GET", "http://example.com")
        assert original.call_count == 1
        assert session._transient_failures == 1
        mock_sleep.assert_not_called()
        mock_alert.assert_not_called()

    @pytest.mark.parametrize("message", [
        "curl: (16) Error in the HTTP2 framing layer",
        "curl: (28) Operation timed out",
        "bind failed: Cannot assign requested address",
    ])
    def test_a_transient_libcurl_error_is_recorded_and_reraised_when_the_retry_is_deferred(self, message):
        mock_session = MagicMock()
        original = MagicMock(side_effect=Exception(message))
        mock_session.request = original
        with patch("data_sources.yahoo_transport.cffi_requests.Session", return_value=mock_session), \
             patch("time.sleep") as mock_sleep, \
             patch("data_sources.yahoo_transport._trigger_fallback_alert") as mock_alert:
            session = yt.create_failover_session("::1", "test-ctx", {}, defer_retry=True)
            with pytest.raises(Exception, match=message.split(":")[0]):
                session.request("GET", "http://example.com")
        assert original.call_count == 1
        assert session._transient_failures == 1
        assert session._last_transient_error == message
        assert not session.fallback_triggered
        mock_sleep.assert_not_called()
        mock_alert.assert_not_called()

    def test_a_transient_error_on_the_last_attempt_trips_the_latch_and_falls_back_to_ipv4(self):
        ok_response = MagicMock(status_code=200)
        primary_request = MagicMock(side_effect=Exception("bind failed: Cannot assign requested address"))
        primary = MagicMock()
        primary.request = primary_request
        fallback = MagicMock()
        fallback.request = MagicMock(return_value=ok_response)
        with patch("data_sources.yahoo_transport.cffi_requests.Session", side_effect=[primary, fallback]), \
             patch("time.sleep") as mock_sleep, \
             patch("data_sources.yahoo_transport._clear_yfinance_crumb"), \
             patch("data_sources.yahoo_transport._trigger_fallback_alert") as mock_alert:
            session = yt.create_failover_session("::1", "test-ctx", {}, defer_retry=False)
            result = session.request("GET", "http://example.com")
        assert result is ok_response
        assert primary_request.call_count == 1
        mock_alert.assert_called_once()
        mock_sleep.assert_not_called()
        fallback.close.assert_called_once()

    def test_a_non_transient_error_trips_the_latch_even_when_the_retry_is_deferred(self):
        ok_response = MagicMock(status_code=200)
        primary = MagicMock()
        primary.request = MagicMock(side_effect=Exception("Network is unreachable"))
        fallback = MagicMock()
        fallback.request = MagicMock(return_value=ok_response)
        with patch("data_sources.yahoo_transport.cffi_requests.Session", side_effect=[primary, fallback]), \
             patch("data_sources.yahoo_transport._clear_yfinance_crumb"), \
             patch("data_sources.yahoo_transport._trigger_fallback_alert") as mock_alert:
            session = yt.create_failover_session("::1", "test-ctx", {}, defer_retry=True)
            assert session.request("GET", "http://example.com") is ok_response
        mock_alert.assert_called_once()
        assert session._transient_failures == 0

    def test_boundary_turns_a_swallowed_ipv6_failure_into_a_transient_error_for_the_caller(self):
        mock_session = MagicMock()
        mock_session.request = MagicMock(side_effect=Exception("curl: (28) Operation timed out"))
        cfg = {"YAHOO_IPV6_ADDRESS": "::1", "YAHOO_USE_IPV4": False, "YAHOO_USE_IPV6": True}
        with patch("data_sources.yahoo_transport.load_config", return_value=cfg), \
             patch("data_sources.yahoo_transport.cffi_requests.Session", return_value=mock_session), \
             patch("data_sources.yahoo_transport._maybe_restore_latch"), \
             patch("data_sources.yahoo_transport.GATE.record_call"), \
             patch("data_sources.yahoo_transport._trigger_fallback_alert") as mock_alert:
            with pytest.raises(ne._TransientNetworkError, match="timed out"):
                with yt.yahoo_connection_boundary("test-ctx", raise_on_transient=True) as session:
                    try:
                        session.request("GET", "http://example.com")
                    except Exception:
                        pass
        mock_alert.assert_not_called()

    def test_concurrent_worker_failures_never_touch_the_lock_the_caller_holds(self):
        lock = threading.Lock()
        mock_session = MagicMock()
        mock_session.request = MagicMock(side_effect=Exception("curl: (28) Operation timed out"))
        with patch("data_sources.yahoo_transport.cffi_requests.Session", return_value=mock_session), \
             patch("data_sources.yahoo_transport._trigger_fallback_alert"):
            session = yt.create_failover_session("::1", "test-ctx", {}, defer_retry=True)

            def worker():
                try:
                    session.request("GET", "http://example.com")
                except Exception:
                    pass

            with lock:
                threads = [threading.Thread(target=worker) for _ in range(6)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(5)
                assert lock.locked()
        assert not lock.locked()
        assert session._transient_failures == 6


class TestYfErrorNoiseFilter:
    def setup_method(self):
        yt._ensure_yf_error_filter()
        yt._yf_logged_error_local.count = 0

    def test_demotes_delisted_message_while_suppression_active(self):
        record = logging.LogRecord("yfinance", logging.ERROR, __file__, 1, "$FAKE.L: possibly delisted; no price data found", None, None)
        yt.suppress_yf_delisted_noise(True)
        try:
            keep = yt._YfErrorNoiseFilter().filter(record)
        finally:
            yt.suppress_yf_delisted_noise(False)
        assert keep is True
        assert record.levelno == logging.DEBUG
        assert yt._yf_logged_error_local.count == 1

    def test_leaves_delisted_message_at_error_when_suppression_inactive(self):
        record = logging.LogRecord("yfinance", logging.ERROR, __file__, 1, "$FAKE.L: possibly delisted; no price data found", None, None)
        yt.suppress_yf_delisted_noise(False)
        keep = yt._YfErrorNoiseFilter().filter(record)
        assert keep is True
        assert record.levelno == logging.ERROR
        assert yt._yf_logged_error_local.count == 1

    def test_leaves_unrelated_error_message_untouched_even_when_suppressed(self):
        record = logging.LogRecord("yfinance", logging.ERROR, __file__, 1, "HTTP Error 404: something else entirely", None, None)
        yt.suppress_yf_delisted_noise(True)
        try:
            yt._YfErrorNoiseFilter().filter(record)
        finally:
            yt.suppress_yf_delisted_noise(False)
        assert record.levelno == logging.ERROR
        assert yt._yf_logged_error_local.count == 1


class TestNoFundamentalsNoise:
    MESSAGE = 'HTTP Error 404: {"quoteSummary":{"error":{"description":"No fundamentals data found for symbol: TSTNOCOV"}}}'

    def setup_method(self):
        yt._yf_logged_error_local.count = 0

    def _filtered(self, message=MESSAGE):
        record = logging.LogRecord("yfinance", logging.ERROR, __file__, 1, message, None, None)
        assert yt._YfErrorNoiseFilter().filter(record) is True
        return record

    def test_demoted_inside_the_block_and_still_counted(self):
        with yt.suppress_yf_no_fundamentals_noise():
            record = self._filtered()
        assert (record.levelno, record.levelname) == (logging.DEBUG, "DEBUG")
        assert yt._yf_logged_error_local.count == 1

    @pytest.mark.parametrize("message", ["HTTP Error 401: Invalid Crumb", "$TSTNOCOV: possibly delisted; no price data found"])
    def test_other_errors_stay_errors_inside_the_block(self, message):
        with yt.suppress_yf_no_fundamentals_noise():
            record = self._filtered(message)
        assert record.levelno == logging.ERROR

    def test_off_after_the_block(self):
        with yt.suppress_yf_no_fundamentals_noise():
            pass
        assert self._filtered().levelno == logging.ERROR

    def test_off_after_an_exception(self):
        with pytest.raises(RuntimeError):
            with yt.suppress_yf_no_fundamentals_noise():
                raise RuntimeError("boom")
        assert self._filtered().levelno == logging.ERROR

    def test_another_thread_is_not_affected(self):
        records = []
        with yt.suppress_yf_no_fundamentals_noise():
            thread = threading.Thread(target=lambda: records.append(self._filtered()))
            thread.start()
            thread.join(5)
        assert records[0].levelno == logging.ERROR


_IPV4_CFG = {"YAHOO_IPV6_ADDRESS": "", "YAHOO_USE_IPV4": True, "YAHOO_USE_IPV6": False}
_IPV6_CFG = {"YAHOO_IPV6_ADDRESS": "::1", "YAHOO_USE_IPV4": False, "YAHOO_USE_IPV6": True}


def _rows(sql, args=()):
    conn = get_connection()
    try:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


@pytest.fixture
def empty_stat_tables():
    conn = get_connection()
    try:
        for table in ("data_source_state", "data_source_call_stats", "data_source_call_log"):
            conn.execute("DELETE FROM %s" % table)
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def offline_session():
    """Yahoo patched out: the session factory hands back a mock and no request is ever sent."""
    with patch("data_sources.yahoo_transport.cffi_requests.Session", return_value=MagicMock()), \
         patch("data_sources.yahoo_transport._patch_session_with_retries"), \
         patch("data_sources.yahoo_transport._maybe_restore_latch"), \
         patch("data_sources.yahoo_transport._clear_yfinance_crumb"), \
         patch("notifications.notification_engine.current_job_source", return_value="quant_analysis_job"), \
         patch("data_sources.yahoo_transport.GATE.cooldown_seconds", 0.2):
        yield


def _old_stat_totals(calls):
    """What the retired yahoo_api_stats writer produced for the same calls: one total per call, a 429 or error count by status, interface split by name."""
    return {
        "total_calls": len(calls),
        "ipv4_calls": sum(1 for c in calls if c[0] == "ipv4"),
        "ipv6_calls": sum(1 for c in calls if c[0] == "ipv6"),
        "rate_limited": sum(1 for c in calls if c[1] == "429"),
        "failed": sum(1 for c in calls if c[1] == "error"),
        "lib_logged_errors": sum(c[2] for c in calls),
    }


class TestGateAccounting:
    @pytest.mark.parametrize("swallowed", [True, False])
    def test_a_call_that_keeps_hitting_network_errors_adds_one_to_the_failure_streak(self, empty_stat_tables, offline_session, swallowed):
        def fetch(session):
            session._faults.add("https://q.example/quote/AAA", "Timeout", network=True)
            session._transient_failures += 1
            if not swallowed:
                raise RuntimeError("timed out")

        session = MagicMock(_transient_failures=0)
        session.__dict__["_faults"] = yt._Faults()
        with patch("data_sources.yahoo_transport.load_config", return_value=_IPV4_CFG), \
             patch("data_sources.yahoo_engine.time.sleep"), \
             patch("data_sources.yahoo_transport._cached_plain_session", return_value=session):
            if swallowed:
                yahoo_engine._yahoo_attempts("Ticker Info: AAA", fetch, locked=False, dataset=None)
            else:
                with pytest.raises(RuntimeError):
                    yahoo_engine._yahoo_attempts("Ticker Info: AAA", fetch, locked=False, dataset=None)
        gate_module.flush()

        assert _rows("SELECT calls, failed FROM data_source_call_stats WHERE source = 'yahoo'") == [{"calls": 4, "failed": 4}]
        assert _rows("SELECT consecutive_failures FROM data_source_state WHERE source = 'yahoo'") == [{"consecutive_failures": 1}]

    @pytest.mark.parametrize("answer, status, interrupted, failed", [
        ({}, 500, False, True), ({}, 200, False, False), ({"a": 1}, 500, False, False),
    ], ids=["refused and empty", "answered and empty", "data beside a refusal"])
    def test_an_empty_answer_of_a_refused_request_is_a_failed_call(self, empty_stat_tables, offline_session, answer, status, interrupted, failed):
        session = MagicMock(_transient_failures=0)
        session.__dict__["_faults"] = yt._Faults()
        with patch("data_sources.yahoo_transport.load_config", return_value=_IPV4_CFG), \
             patch("data_sources.yahoo_transport._cached_plain_session", return_value=session):
            with yt.yahoo_connection_boundary("Trailing Cash Flow: AAA"):
                session._faults.answered("https://q.example/timeseries/AAA", status)
                yt.note_answer(bool(answer))
        assert (yt.last_call_interrupted(), yt.last_call_failed()) == (interrupted, failed)

    def test_a_404_is_counted_as_failed_but_not_toward_the_failure_streak(self, empty_stat_tables, offline_session):
        error = requests.HTTPError("unknown symbol", response=MagicMock(status_code=404))
        with patch("data_sources.yahoo_transport.load_config", return_value=_IPV4_CFG):
            for raised in (error, yt.YFDataException("ZZZZ: No Fund data found."), yt.YFTickerMissingError("ZZZZ", "delisted"), RuntimeError("boom")):
                with pytest.raises(type(raised)):
                    with yt.yahoo_connection_boundary("Fund Holdings: ZZZZ"):
                        raise raised
        gate_module.flush()

        assert _rows("SELECT failed FROM data_source_call_stats WHERE source = 'yahoo'") == [{"failed": 4}]
        assert _rows("SELECT consecutive_failures FROM data_source_state WHERE source = 'yahoo'") == [{"consecutive_failures": 1}]

    def _run_scripted_sequence(self, interface, cfg, first_trip_checks=False):
        """Returns the (interface, old status, yfinance errors) of each call made."""
        calls = []
        with patch("data_sources.yahoo_transport.load_config", return_value=cfg):
            with yt.yahoo_connection_boundary("Quote Snapshot: AAA", dataset="quote_snapshot"):
                logging.getLogger("yfinance").error("$AAA: possibly delisted; no price data found")
            calls.append((interface, "success", 1))

            with pytest.raises(yt._RateLimitedError):
                with yt.yahoo_connection_boundary("Price History 1y/1d", dataset="daily_bars"):
                    raise yt._RateLimitedError("HTTP 429. URL: https://example.com")
            calls.append((interface, "429", 0))

            with pytest.raises(RuntimeError):
                with yt.yahoo_connection_boundary("Search: bbb"):
                    raise RuntimeError("boom")
            calls.append((interface, "error", 0))

            if first_trip_checks:
                gate_module.flush()
                assert _rows("SELECT * FROM data_source_state WHERE source = 'yahoo' AND cooldown_until IS NOT NULL") == []
            with yt.yahoo_connection_boundary("Price History 5y/1d", dataset="daily_bars"):
                yt._enter_yahoo_rate_limit("Price History 5y/1d")
            calls.append((interface, "429", 0))
            assert yt.GATE.wait_ready(5)
        gate_module.flush()
        return calls

    @pytest.mark.parametrize("interface,cfg", [("ipv4", _IPV4_CFG), ("ipv6", _IPV6_CFG)])
    def test_stats_and_call_log_match_the_retired_mapping(self, empty_stat_tables, offline_session, interface, cfg):
        calls = self._run_scripted_sequence(interface, cfg, first_trip_checks=True)

        today = _rows("SELECT date FROM data_source_call_stats")[0]["date"]
        from db.data_sources import call_stats
        stats = call_stats("yahoo", days=1)[0]
        assert {k: stats[k] for k in _old_stat_totals(calls)} == _old_stat_totals(calls)
        per_interface = _rows("SELECT interface, calls, ok, rate_limited, failed, lib_logged_errors FROM data_source_call_stats WHERE source = 'yahoo' AND date = ?", (today,))
        assert per_interface == [{"interface": interface, "calls": 4, "ok": 1, "rate_limited": 2, "failed": 1, "lib_logged_errors": 1}]

        log = _rows("SELECT interface, status, job_id, action_context, dataset, lib_logged_errors, source FROM data_source_call_log ORDER BY id")
        assert log == [
            {"interface": interface, "status": "ok", "job_id": "quant_analysis_job", "action_context": "Quote Snapshot: AAA", "dataset": "quote_snapshot", "lib_logged_errors": 1, "source": "yahoo"},
            {"interface": interface, "status": "rate_limited", "job_id": "quant_analysis_job", "action_context": "Price History 1y/1d", "dataset": "daily_bars", "lib_logged_errors": 0, "source": "yahoo"},
            {"interface": interface, "status": "failed", "job_id": "quant_analysis_job", "action_context": "Search: bbb", "dataset": None, "lib_logged_errors": 0, "source": "yahoo"},
            {"interface": interface, "status": "rate_limited", "job_id": "quant_analysis_job", "action_context": "Price History 5y/1d", "dataset": "daily_bars", "lib_logged_errors": 0, "source": "yahoo"},
        ]

        state = _rows("SELECT * FROM data_source_state WHERE source = 'yahoo'")
        assert len(state) == 1 and state[0]["consecutive_refusals"] == 1
        assert "Price History 5y/1d" in state[0]["reason"]

    def test_a_429_on_another_thread_marks_the_in_flight_call(self, empty_stat_tables, offline_session):
        inside, release = threading.Event(), threading.Event()

        def in_flight():
            with patch("data_sources.yahoo_transport.load_config", return_value=_IPV4_CFG):
                with yt.yahoo_connection_boundary("Bulk History", dataset="daily_bars"):
                    inside.set()
                    release.wait(5)

        worker = threading.Thread(target=in_flight, daemon=True)
        worker.start()
        assert inside.wait(5)
        yt._enter_yahoo_rate_limit("another call")
        release.set()
        worker.join(5)
        assert yt.GATE.wait_ready(5)
        gate_module.flush()
        assert [r["status"] for r in _rows("SELECT status FROM data_source_call_log")] == ["rate_limited"]

    def test_a_cooldown_row_is_written_only_by_a_real_trip(self, empty_stat_tables, offline_session):
        with patch("data_sources.yahoo_transport.load_config", return_value=_IPV4_CFG):
            with yt.yahoo_connection_boundary("ok call"):
                pass
        gate_module.flush()
        assert _rows("SELECT * FROM data_source_state WHERE source = 'yahoo' AND cooldown_until IS NOT NULL") == []


class TestRateLimitAwareLock:
    def test_lock_waits_for_the_yahoo_breaker(self):
        from data_sources import yahoo_engine as ye
        yt.GATE._ready.clear()
        entered = threading.Event()

        def take_lock():
            with ye._yf_singleton_lock:
                entered.set()

        threading.Thread(target=take_lock, daemon=True).start()
        assert not entered.wait(0.3)
        yt.GATE._ready.set()
        assert entered.wait(5)


class _Yahoo(yt.cffi_requests.Session):
    """A real session with scripted answers, so yfinance's own error handling runs: it swallows a refused or failed request and returns an empty result."""

    def __init__(self, answer):
        super().__init__(impersonate="chrome")
        self.answer = answer

    def request(self, method, url, **kwargs):
        status, body = self.answer(url)
        response = yt.cffi_requests.Response()
        response.status_code, response.url, response.content = status, url, body.encode()
        response.reason, response.ok = "scripted", status < 400
        return response


def _chart(stamps):
    prices = {k: [10.0] * len(stamps) for k in ("open", "high", "low", "close")}
    return json.dumps({"chart": {"error": None, "result": [{
        "meta": {"currency": "USD", "symbol": "AAA", "exchangeTimezoneName": "America/New_York", "instrumentType": "EQUITY", "priceHint": 2,
                 "regularMarketPrice": 10.0, "validRanges": ["1d", "5d", "1mo"], "dataGranularity": "1d", "range": "5d", "gmtoffset": -18000,
                 "currentTradingPeriod": {k: {"timezone": "EST", "start": stamps[0], "end": stamps[-1] + 23400, "gmtoffset": -18000} for k in ("pre", "regular", "post")}},
        "timestamp": stamps, "indicators": {"quote": [{**prices, "volume": [100] * len(stamps)}], "adjclose": [{"adjclose": [10.0] * len(stamps)}]},
    }]}})


_GOOD = _chart([1767364200, 1767623400, 1767709800])
_EMPTY = '{"chart": {"result": [], "error": null}}'


def _refused_first():
    seen = []

    def answer(url):
        if "/chart/" not in url:
            return 200, "crumb"
        seen.append(url)
        return (401, "{}") if len(seen) == 1 else (200, _GOOD)
    return answer


def _refused_then_empty():
    seen = []

    def answer(url):
        if "/chart/" not in url:
            return 200, "crumb"
        seen.append(url)
        return (401, "{}") if len(seen) == 1 else (200, _EMPTY)
    return answer


def _unreachable(url):
    raise ConnectionRefusedError("curl: (7) Failed to connect")


class TestWhatCountsAsASuccess:
    @pytest.fixture(autouse=True)
    def _fresh_yfinance(self, empty_stat_tables):
        data = yt.yfinance_state()
        before = {name: getattr(data, name) for name in yt.YF_STATE}
        yield
        for name, value in before.items():
            setattr(data, name, value)
        data.cache_get.cache_clear()

    @pytest.mark.parametrize("status_code, answer", [(403, None), (200, {})], ids=["refused", "none"])
    def test_a_statement_asked_for_twice_keeps_a_refusal_apart_from_none(self, status_code, answer):
        engine = yahoo_engine.YahooEngine()
        reply = lambda url: (status_code, '{"timeseries": {"result": []}}') if "/timeseries/" in url else (200, "crumb")
        with patch("data_sources.yahoo_transport.load_config", return_value=_IPV4_CFG), \
             patch("data_sources.yahoo_transport.cffi_requests.Session", side_effect=lambda **kwargs: _Yahoo(reply)):
            assert [engine.get_trailing_cash_flow("AAA") for _ in range(2)] == [answer, answer]

    @pytest.mark.parametrize("call", ["download", "history"])
    @pytest.mark.parametrize("answer, status, problem", [
        (lambda url: (403, "Forbidden"), "failed", "HTTP 403"),
        (_unreachable, "failed", "ConnectionRefusedError"),
        (lambda url: (200, _EMPTY if "/chart/" in url else "crumb"), "empty", None),
        (lambda url: (404, _EMPTY) if "/chart/" in url else (200, "crumb"), "empty", None),
        (_refused_first(), "ok", None),
        (lambda url: (200, _GOOD if "/chart/" in url else "crumb"), "ok", None),
    ], ids=["refused", "unreachable", "empty", "unknown symbol", "refused then answered", "answered"])
    def test_real_yfinance_calls(self, call, answer, status, problem):
        engine = yahoo_engine.YahooEngine()
        if getattr(answer, "__closure__", None):
            answer = _refused_first()
        with patch("data_sources.yahoo_transport.load_config", return_value=_IPV4_CFG), \
             patch("data_sources.yahoo_transport.cffi_requests.Session", side_effect=lambda **kwargs: _Yahoo(answer)), \
             patch("data_sources.yahoo_transport.GATE.persist_cooldown", True):
            frame = engine.get_price_history(["AAA"], period="5d").get("AAA") if call == "download" else engine.get_single_ticker_history("AAA", period="5d")
        gate_module.flush()

        assert (frame is not None and not frame.empty) is (status == "ok")
        assert [r["status"] for r in _rows("SELECT status FROM data_source_call_log")] == [status]
        state = _rows("SELECT consecutive_failures, last_failure, last_success_at FROM data_source_state WHERE source = 'yahoo'")
        if status == "empty":
            assert state == []
        elif status == "ok":
            assert state[0]["last_success_at"]
        else:
            assert (state[0]["consecutive_failures"], state[0]["last_failure"], state[0]["last_success_at"]) == (1, problem, None)

    @pytest.mark.parametrize("answer, status", [
        (lambda url: (403, "Forbidden"), "failed"), (_unreachable, "failed"),
        (lambda url: (404, _EMPTY) if "/chart/" in url else (200, "crumb"), "empty"),
        (lambda url: (200, _GOOD if "/chart/" in url else "crumb"), "ok"),
    ], ids=["refused", "unreachable", "unknown symbol", "answered"])
    def test_chart_metadata_calls(self, answer, status):
        """yfinance hands back a mapping that is never empty, whatever Yahoo answered."""
        with patch("data_sources.yahoo_transport.load_config", return_value=_IPV4_CFG), \
             patch("data_sources.yahoo_transport.cffi_requests.Session", side_effect=lambda **kwargs: _Yahoo(answer)):
            yahoo_engine.YahooEngine()._quote_snapshot_from_chart_meta("AAA", "k", "RuntimeError")
        gate_module.flush()
        assert [r["status"] for r in _rows("SELECT status FROM data_source_call_log")] == [status]

    @pytest.mark.parametrize("answer, status", [
        ((403, "Forbidden"), "failed"), ((200, '{"quotes": []}'), "empty"), ((200, '{"quotes": [{"symbol": "A.PA"}]}'), "ok"),
    ], ids=["refused", "no listing", "answered"])
    def test_isin_listing_calls(self, answer, status):
        with patch("data_sources.yahoo_transport.load_config", return_value=_IPV4_CFG), \
             patch("data_sources.yahoo_transport.cffi_requests.Session", side_effect=lambda **kwargs: _Yahoo(lambda url: answer)), \
             contextlib.suppress(yt.cffi_requests.exceptions.HTTPError):
            yahoo_engine.YahooEngine().isin_listings(f"XX{status}")
        gate_module.flush()
        assert [r["status"] for r in _rows("SELECT status FROM data_source_call_log")] == [status]

    def test_a_refusal_answered_on_the_next_try_is_no_failure(self):
        answer = _refused_then_empty()
        with patch("data_sources.yahoo_transport.load_config", return_value=_IPV4_CFG), \
             patch("data_sources.yahoo_transport.cffi_requests.Session", side_effect=lambda **kwargs: _Yahoo(answer)):
            yahoo_engine.YahooEngine().get_single_ticker_history("AAA", period="5d")
        gate_module.flush()
        assert [r["status"] for r in _rows("SELECT status FROM data_source_call_log")] == ["empty"]

    def test_faults_are_kept_per_address_until_answered(self):
        faults = yt._Faults()
        faults.add("https://q1.example/chart/A?crumb=x", "HTTP 401")
        before = faults.count
        faults.add("https://q1.example/chart/B", "DNSError", network=True)
        faults.answered("https://q1.example/chart/C", 403)
        assert faults.since(0) == [("HTTP 401", False), ("DNSError", True), ("HTTP 403", False)]
        assert faults.since(before) == [("DNSError", True), ("HTTP 403", False)]
        faults.answered("https://q2.example/chart/B?crumb=y", 200)
        faults.answered("https://q1.example/chart/C", 404)
        assert faults.since(before) == []

    def test_an_empty_answer_neither_ends_nor_extends_a_failure_streak(self):
        for status in ("failed", "failed", "empty"):
            yt.GATE.record_call("ipv4", status)
        gate_module.flush()
        assert _rows("SELECT consecutive_failures FROM data_source_state WHERE source = 'yahoo'") == [{"consecutive_failures": 2}]
        yt.GATE.record_call("ipv4", "ok")
        gate_module.flush()
        assert _rows("SELECT consecutive_failures FROM data_source_state WHERE source = 'yahoo'") == [{"consecutive_failures": 0}]
        assert _rows("SELECT calls, ok, failed FROM data_source_call_stats") == [{"calls": 4, "ok": 1, "failed": 2}]

    @pytest.mark.parametrize("answer, brought", [
        ({"trailingPegRatio": None}, False), ({"trailingPegRatio": 1.2}, False), ({"regularMarketPrice": 1.0}, True), ({}, False), (None, False), ([], False), ([1], True),
        (pd.DataFrame(), False), ((None, pd.DataFrame({"a": [1]})), True),
    ])
    def test_what_an_answer_brought(self, answer, brought):
        assert yahoo_engine._brought_data(answer) is brought
