import json
import socket
import time
import random
import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from config import load_config, DATA_DIR
from notifications.notification_engine import notify

_IPV6_FAULT_FLAG = DATA_DIR / "ipv6_fault.flag"

logger = logging.getLogger(__name__)

# is_failing is a one-time latch — once True it stays True for the process lifetime; callers skip IPv6 on sight.
GLOBAL_IPV6_STATUS = {
    "is_failing": False,
    "last_error": "",
    "last_fail_time": 0.0,
}
_ipv6_status_lock = threading.Lock()
_latch_initialized = False
_latch_init_lock = threading.Lock()

_routing_lock = threading.Lock()
_routing_counter = 0


class _TransientHTTPError(Exception):
    """Raised after exhausting retries on a repeated Yahoo Finance 5xx; bypasses IPv6-fault handling like _RateLimitedError."""


class _TransientNetworkError(Exception):
    """Raised by yahoo_connection_boundary(raise_on_transient=True) after a call hit a retryable network error, so the caller can back off outside any lock and run the whole call again."""


TRANSIENT_MAX_RETRIES = 3
TRANSIENT_BASE_DELAY = 2.0

_TRANSIENT_ERROR_TERMS = ("timeout", "timed out", "connection reset", "curl: (28)", "(28)", "curl: (16)")
_IPV6_BIND_ERROR_TERMS = ("bind failed", "cannot assign requested address", "errno 99")
_TRANSIENT_ERROR_TYPES = {"timeout", "connectiontimeout", "connectionerror"}


def _is_transient_error(e: Exception, extra_terms: tuple = ()) -> bool:
    error_str = str(e).lower()
    return type(e).__name__.lower() in _TRANSIENT_ERROR_TYPES or any(
        term in error_str for term in _TRANSIENT_ERROR_TERMS + extra_terms
    )


def transient_backoff_seconds(attempt: int) -> float:
    return (TRANSIENT_BASE_DELAY ** attempt) + random.uniform(0.5, 1.5)


@dataclass(frozen=True)
class NetworkRouting:
    use_ipv4: bool
    use_ipv6: bool
    ipv6_address: str

    @property
    def dual(self) -> bool:
        return self.use_ipv4 and self.use_ipv6


def network_routing(config: Optional[dict] = None, apply_fault_latch: bool = True) -> NetworkRouting:
    """The Settings Advanced Network routing (IPv4, IPv6 or both round-robin); with apply_fault_latch an IPv6 hard fault this session turns IPv6 off, and IPv4 on when IPv6 was the only route."""
    if config is None:
        config = load_config()
    ipv6_addr = config.get("YAHOO_IPV6_ADDRESS", "").strip()
    use_ipv4 = bool(config.get("YAHOO_USE_IPV4", True))
    # A config written before YAHOO_USE_IPV6 existed means IPv6 is on when an address is set.
    use_ipv6 = bool(config.get("YAHOO_USE_IPV6", bool(ipv6_addr))) and bool(ipv6_addr)
    if apply_fault_latch:
        _maybe_restore_latch()
        if GLOBAL_IPV6_STATUS["is_failing"]:
            use_ipv4, use_ipv6 = True, False
    return NetworkRouting(use_ipv4, use_ipv6, ipv6_addr)


def single_route() -> tuple[str, int, Optional[str]]:
    """One route for a paced source that sends one request at a time: (interface label, socket family, IPv6 source address); IPv4 when it is on, else the configured IPv6 address."""
    routing = network_routing()
    if routing.use_ipv4:
        return "ipv4", socket.AF_INET, None
    return "ipv6", socket.AF_INET6, routing.ipv6_address


def _select_interface(use_ipv4: bool, use_ipv6: bool) -> str:
    global _routing_counter
    if use_ipv4 and use_ipv6:
        with _routing_lock:
            result = "ipv4" if _routing_counter % 2 == 0 else "ipv6"
            _routing_counter += 1
        return result
    return "ipv6" if use_ipv6 else "ipv4"


def _update_ipv6_status(failing: bool, error: str = "", fail_time: float = 0.0) -> None:
    with _ipv6_status_lock:
        GLOBAL_IPV6_STATUS["is_failing"] = failing
        GLOBAL_IPV6_STATUS["last_error"] = error
        GLOBAL_IPV6_STATUS["last_fail_time"] = fail_time


def _maybe_restore_latch() -> None:
    # Pre-sets the latch from the fault flag file so a restarted process silently skips IPv6 during an active fault window.
    global _latch_initialized
    with _latch_init_lock:
        if _latch_initialized:
            return
        _latch_initialized = True
    try:
        if not _IPV6_FAULT_FLAG.exists():
            return
        data = json.loads(_IPV6_FAULT_FLAG.read_text())
        fault_ts = data.get("timestamp", 0)
        age_secs = datetime.now(timezone.utc).timestamp() - fault_ts
        if age_secs < 3600:
            age_mins = int(age_secs // 60)
            _update_ipv6_status(
                failing=True,
                error=f"Latch restored from flag — last hard fault {age_mins}m ago.",
                fail_time=fault_ts,
            )
            logger.warning("IPv6 latch pre-set from flag file: last hard fault was %dm ago — skipping IPv6 this session.", age_mins)
    except Exception as e:
        logger.debug("Could not restore IPv6 latch from flag file: %s", e)


def _trigger_fallback_alert(ipv6_address: str, action_context: str, error_summary: str, detailed_trace: str, config: dict) -> None:
    # Atomically check-and-set ensures only the first concurrent caller fires the alert; all others see is_failing=True and return.
    with _ipv6_status_lock:
        if GLOBAL_IPV6_STATUS["is_failing"]:
            logger.warning("IPv6 already disabled — suppressing duplicate alert for: %s", error_summary)
            return
        GLOBAL_IPV6_STATUS["is_failing"] = True
        GLOBAL_IPV6_STATUS["last_error"] = error_summary
        GLOBAL_IPV6_STATUS["last_fail_time"] = time.time()

    # Survives process restarts; read by _maybe_restore_latch on next startup.
    try:
        _IPV6_FAULT_FLAG.write_text(json.dumps({
            "timestamp": GLOBAL_IPV6_STATUS["last_fail_time"],
            "error": error_summary,
        }))
    except Exception as flag_e:
        logger.debug("Could not write IPv6 fault flag: %s", flag_e)

    msg = (
        f"Critical Fault on {ipv6_address} while accessing Yahoo Finance for '{action_context}'.\n"
        f"Summary: {error_summary}\n"
        f"Details:\n{detailed_trace}"
    )
    alert_msg = (
        f"🚨 **CRITICAL NETWORK FAULT: YAHOO FINANCE** 🚨\n\n"
        f"The custom IPv6 socket (`{ipv6_address}`) experienced a hard failure while fetching data for `{action_context}`.\n"
        f"**Error:** {error_summary}\n\n"
        f"🔄 *IPv6 interface permanently disabled for this session. All subsequent requests will use standard IPv4 routing.*\n\n"
        f"*(Full stack trace has been written to the SQLite system_notifications table.)*"
    )
    notify("network_fault", "Network Fault", msg, nextcloud_text=alert_msg, level="error")
