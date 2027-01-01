"""
tests/test_alert_dedup.py  ── ALERT DEDUPLICATION SYSTEM

Tests for the alert_state-based deduplication logic added to IntradayOrchestrator:

  _condition_fingerprint   - stable hash of condition class, ignoring numeric detail
  _dedup_settings          - config knob resolution with safe fallbacks
  _evaluate_alert_gate     - all 7 suppression decision branches
  record_alert_fired       - state persistence after confirmed dispatch

All tests use the session-level temp DB created by conftest.py (init_db() has
already run, so alert_state exists). Engine instances are mocked to avoid any
network calls; load_config is patched to a controlled dict so knob values are
deterministic across environments.

The db_conn fixture provides a single SQLite connection per test that is passed
to the methods that now require an explicit connection (M2 refactor).
"""

import sys
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from alerts.crash_engine import CRASH_TRIGGER_KINDS
from alerts.intraday_orchestrator import (
    holding_limit_fingerprint,
    restamp_holding_limit_alert_state,
    restamp_trigger_kind_alert_state,
    stored_trigger_kinds,
    trigger_kinds_fingerprint,
)
from alerts.moonshot_engine import MOONSHOT_TRIGGER_KINDS
from db import database as _db


# ── shared helpers ────────────────────────────────────────────────────────────

TEST_TICKER = "_DEDUP_TEST"   # unlikely to collide with real data

TODAY = YESTERDAY = None


@pytest.fixture(autouse=True)
def _dates(monkeypatch):
    now = datetime.now(timezone.utc)
    monkeypatch.setitem(globals(), "TODAY", now.strftime("%Y-%m-%d"))
    monkeypatch.setitem(globals(), "YESTERDAY", (now - timedelta(days=1)).strftime("%Y-%m-%d"))


TEST_CONFIG = {
    "NOTIFICATIONS": {
        "CRASH_ALERTS": {
            "COOLDOWN_MINUTES": 120.0,
            "RETRIGGER_PERCENT": 2.0,
            "REARM_PERCENT": 3.0,
        },
        "MOONSHOT_ALERTS": {
            "COOLDOWN_MINUTES": 120.0,
            "RETRIGGER_PERCENT": 2.0,
            "REARM_PERCENT": 3.0,
        },
        "MACRO_ALERTS": {
            "COOLDOWN_MINUTES": 120.0,
            "RETRIGGER_PERCENT": 2.0,
            "REARM_PERCENT": 3.0,
        },
        "TRAP_MONITOR_ALERTS": {
            "COOLDOWN_MINUTES": 120.0,
            "RETRIGGER_PERCENT": 3.0,
            "REARM_PERCENT": 5.0,
        },
        "RISK_ORCHESTRATOR_ALERTS": {
            "COOLDOWN_MINUTES": 120.0,
            "RETRIGGER_PERCENT": 5.0,
            "REARM_PERCENT": 10.0,
        },
    }
}


def _conn():
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def _seed_alert_state(engine, ticker, fingerprint, last_price, last_fired_utc, armed,
                      state_date, fire_count=1):
    conn = _conn()
    conn.execute(
        "INSERT OR REPLACE INTO alert_state "
        "(engine, ticker, fingerprint, last_price, last_fired_utc, armed, fire_count, state_date) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (engine, ticker, fingerprint, last_price, last_fired_utc, armed, fire_count, state_date),
    )
    conn.commit()
    conn.close()


def _read_alert_state(engine, ticker):
    conn = _conn()
    row = conn.execute(
        "SELECT * FROM alert_state WHERE engine = ? AND ticker = ?", (engine, ticker)
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def _clear_alert_state():
    conn = _conn()
    conn.execute("DELETE FROM alert_state WHERE ticker = ?", (TEST_TICKER,))
    conn.commit()
    conn.close()


# ── fixtures ──────────────────────────────────────────────────────────────────

@pytest.fixture
def orch():
    """IntradayOrchestrator with engines mocked and a controlled test config.

    Patches are held open for the duration of the test so that any accidental
    engine call during test execution is intercepted rather than hitting the
    network. Alert-state rows for TEST_TICKER are cleaned up after each test.
    """
    with (
        patch("alerts.intraday_orchestrator.CrashEngine"),
        patch("alerts.intraday_orchestrator.MoonshotEngine"),
        patch("alerts.intraday_orchestrator.load_config", return_value=TEST_CONFIG),
    ):
        from alerts.intraday_orchestrator import IntradayOrchestrator
        o = IntradayOrchestrator()
        yield o
    _clear_alert_state()


@pytest.fixture
def db_conn():
    """Provides a real SQLite connection for the duration of one test.

    Methods that previously opened their own connection now accept an explicit
    conn so the entire scan shares one connection (M2 refactor). Tests use this
    fixture to satisfy that requirement; the connection is closed after each test.
    """
    conn = _conn()
    yield conn
    conn.close()


# ── _condition_fingerprint ────────────────────────────────────────────────────

class TestConditionFingerprint:
    CRASH_REASON = "SESSION CRASH: -5.2% from open | ATR Stop Breached"

    def test_same_reason_is_deterministic(self, orch):
        fp1 = orch._condition_fingerprint(self.CRASH_REASON)
        fp2 = orch._condition_fingerprint(self.CRASH_REASON)
        assert fp1 == fp2

    def test_numeric_variation_does_not_change_fingerprint(self, orch):
        """Price fluctuations in the reason string must NOT change the fingerprint."""
        r1 = "SESSION CRASH: -5.2% from open"
        r2 = "SESSION CRASH: -7.8% from open"
        assert orch._condition_fingerprint(r1) == orch._condition_fingerprint(r2)

    def test_different_condition_class_gives_different_fingerprint(self, orch):
        r1 = "SESSION CRASH: -5.2% from open"
        r2 = "FLASH CRASH: exceeded ATR threshold today"
        assert orch._condition_fingerprint(r1) != orch._condition_fingerprint(r2)

    def test_empty_reason_returns_generic(self, orch):
        assert orch._condition_fingerprint("") == "generic"

    def test_result_is_16_hex_chars(self, orch):
        fp = orch._condition_fingerprint(self.CRASH_REASON)
        assert len(fp) == 16
        assert all(c in "0123456789abcdef" for c in fp)


# ── _dedup_settings ───────────────────────────────────────────────────────────

class TestDedupSettings:
    def test_crash_reads_crash_alerts_block(self, orch):
        s = orch._dedup_settings("Crash")
        assert s["cooldown_minutes"] == 120.0
        assert s["retrigger_percent"] == 2.0
        assert s["rearm_percent"] == 3.0

    def test_moonshot_reads_moonshot_alerts_block(self, orch):
        s = orch._dedup_settings("Moonshot")
        assert s["cooldown_minutes"] == 120.0
        assert s["retrigger_percent"] == 2.0
        assert s["rearm_percent"] == 3.0

    def test_macro_reads_dedicated_macro_alerts_block(self, orch):
        # Macro must use MACRO_ALERTS, not silently inherit MOONSHOT_ALERTS.
        orch.config = {
            "NOTIFICATIONS": {
                "MACRO_ALERTS": {"COOLDOWN_MINUTES": 240.0, "RETRIGGER_PERCENT": 1.5, "REARM_PERCENT": 2.0},
                "MOONSHOT_ALERTS": {"COOLDOWN_MINUTES": 999.0},  # must NOT be used
            }
        }
        s = orch._dedup_settings("Macro")
        assert s["cooldown_minutes"] == 240.0
        assert s["retrigger_percent"] == 1.5

    def test_market_stress_reads_market_stress_alerts_block(self, orch):
        orch.config = {
            "NOTIFICATIONS": {
                "MARKET_STRESS_ALERTS": {"COOLDOWN_MINUTES": 60.0, "RETRIGGER_PERCENT": 1.0, "REARM_PERCENT": 1.5},
                "MACRO_ALERTS": {"COOLDOWN_MINUTES": 999.0},  # must NOT be used
            }
        }
        s = orch._dedup_settings("MarketStress")
        assert s["cooldown_minutes"] == 60.0
        assert s["retrigger_percent"] == 1.0
        assert s["rearm_percent"] == 1.5

    def test_trap_monitor_reads_trap_monitor_alerts_block(self, orch):
        # TrapMonitor must use its own dedicated block, not silently inherit MACRO_ALERTS.
        orch.config = {
            "NOTIFICATIONS": {
                "TRAP_MONITOR_ALERTS": {"COOLDOWN_MINUTES": 90.0, "RETRIGGER_PERCENT": 3.0, "REARM_PERCENT": 5.0},
                "MACRO_ALERTS": {"COOLDOWN_MINUTES": 999.0},  # must NOT be used
            }
        }
        s = orch._dedup_settings("TrapMonitor")
        assert s["cooldown_minutes"] == 90.0
        assert s["retrigger_percent"] == 3.0
        assert s["rearm_percent"] == 5.0

    def test_risk_orchestrator_engines_share_one_block(self, orch):
        # PhiCritical/CorrelationSpike/AtrStopBreach all route to the same shared block.
        orch.config = {
            "NOTIFICATIONS": {
                "RISK_ORCHESTRATOR_ALERTS": {"COOLDOWN_MINUTES": 45.0, "RETRIGGER_PERCENT": 4.0, "REARM_PERCENT": 8.0},
                "MACRO_ALERTS": {"COOLDOWN_MINUTES": 999.0},  # must NOT be used
            }
        }
        for engine in ("PhiCritical", "CorrelationSpike", "AtrStopBreach"):
            s = orch._dedup_settings(engine)
            assert s["cooldown_minutes"] == 45.0
            assert s["retrigger_percent"] == 4.0
            assert s["rearm_percent"] == 8.0

    def test_missing_key_uses_safe_fallback(self, orch):
        orch.config = {"NOTIFICATIONS": {"CRASH_ALERTS": {}}}
        s = orch._dedup_settings("Crash")
        assert s["cooldown_minutes"] == 120.0
        assert s["retrigger_percent"] == 2.0
        assert s["rearm_percent"] == 3.0


# ── _evaluate_alert_gate ──────────────────────────────────────────────────────

CRASH_REASON = "SESSION CRASH from open today"
MOON_REASON = "FLASH SPIKE from session open"
OTHER_REASON = "FLASH CRASH exceeded ATR threshold"


class TestEvaluateAlertGateCrash:
    """All gate branches for the Crash engine."""

    def test_case1_no_prior_state_fires(self, orch, db_conn):
        """Case 1: no row exists → gate clears the alert."""
        assert orch._evaluate_alert_gate("Crash", TEST_TICKER, 100.0, CRASH_REASON, db_conn) is False

    def test_case1b_stale_row_from_yesterday_same_price_suppressed(self, orch, db_conn):
        """Regression: a UTC day rollover must NOT auto-fire an unchanged condition carried
        over from a prior day - only genuine deterioration should retrigger it."""
        fp = orch._condition_fingerprint(CRASH_REASON)
        _seed_alert_state("Crash", TEST_TICKER, fp, 100.0, YESTERDAY + " 10:00:00", 0, YESTERDAY)
        assert orch._evaluate_alert_gate("Crash", TEST_TICKER, 100.0, CRASH_REASON, db_conn) is True

    def test_case1b_stale_row_from_yesterday_worsened_fires(self, orch, db_conn):
        """A condition carried over from a prior day still fires once cooldown has elapsed
        AND the price has genuinely worsened further."""
        fp = orch._condition_fingerprint(CRASH_REASON)
        _seed_alert_state("Crash", TEST_TICKER, fp, 100.0, YESTERDAY + " 10:00:00", 0, YESTERDAY)
        # 100 → 97 = -3% further decline, exceeds RETRIGGER 2.0%; cooldown (>1 day) long elapsed
        assert orch._evaluate_alert_gate("Crash", TEST_TICKER, 97.0, CRASH_REASON, db_conn) is False

    def test_case2_different_fingerprint_fires(self, orch, db_conn):
        """Case 2: a different condition class fires even if still in cooldown."""
        # Seed a suppressed row for CRASH_REASON
        fp = orch._condition_fingerprint(CRASH_REASON)
        _seed_alert_state("Crash", TEST_TICKER, fp, 100.0, TODAY + " 10:00:00", 0, TODAY)
        # Ask the gate about a completely different reason
        assert orch._evaluate_alert_gate("Crash", TEST_TICKER, 100.0, OTHER_REASON, db_conn) is False

    def test_case3_same_fingerprint_armed_fires(self, orch, db_conn):
        """Case 3: same fingerprint but armed=1 → fires (first fire of a new event)."""
        fp = orch._condition_fingerprint(CRASH_REASON)
        _seed_alert_state("Crash", TEST_TICKER, fp, 100.0, TODAY + " 10:00:00", 1, TODAY)
        assert orch._evaluate_alert_gate("Crash", TEST_TICKER, 100.0, CRASH_REASON, db_conn) is False

    def test_case4a_recovery_suppresses_and_rearms(self, orch, db_conn):
        """Case 4a: price recovered >= REARM_PERCENT (3%) → suppress + flip armed=1."""
        fp = orch._condition_fingerprint(CRASH_REASON)
        _seed_alert_state("Crash", TEST_TICKER, fp, 100.0, TODAY + " 10:00:00", 0, TODAY)
        # 100 → 103.5 = +3.5% recovery for Crash (price rose back), exceeds REARM 3.0%
        result = orch._evaluate_alert_gate("Crash", TEST_TICKER, 103.5, CRASH_REASON, db_conn)
        assert result is True  # suppressed this scan
        row = _read_alert_state("Crash", TEST_TICKER)
        assert row["armed"] == 1  # re-armed for next genuine breach

    def test_case4a_borderline_recovery_just_below_rearm_stays_suppressed(self, orch, db_conn):
        """Case 4a boundary: 2.9% recovery < REARM 3.0% → stays in case 4b/4c, not re-armed."""
        fp = orch._condition_fingerprint(CRASH_REASON)
        recent_ts = (datetime.now(timezone.utc) - timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
        _seed_alert_state("Crash", TEST_TICKER, fp, 100.0, recent_ts, 0, TODAY)
        # +2.9% recovery, just below REARM threshold — does NOT re-arm
        result = orch._evaluate_alert_gate("Crash", TEST_TICKER, 102.9, CRASH_REASON, db_conn)
        assert result is True
        row = _read_alert_state("Crash", TEST_TICKER)
        assert row["armed"] == 0  # still suppressed, not re-armed

    def test_case4b_cooldown_elapsed_and_worsened_fires(self, orch, db_conn):
        """Case 4b: cooldown elapsed AND price fell further >= RETRIGGER (2%) → fires."""
        fp = orch._condition_fingerprint(CRASH_REASON)
        old_ts = (datetime.now(timezone.utc) - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
        _seed_alert_state("Crash", TEST_TICKER, fp, 100.0, old_ts, 0, TODAY)
        # 100 → 97 = -3.0% for Crash (worsened), exceeds RETRIGGER 2.0%
        assert orch._evaluate_alert_gate("Crash", TEST_TICKER, 97.0, CRASH_REASON, db_conn) is False

    def test_case4b_worsened_but_cooldown_not_elapsed_suppresses(self, orch, db_conn):
        """Case 4c: price worsened enough but cooldown hasn't elapsed → still suppressed."""
        fp = orch._condition_fingerprint(CRASH_REASON)
        recent_ts = (datetime.now(timezone.utc) - timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
        _seed_alert_state("Crash", TEST_TICKER, fp, 100.0, recent_ts, 0, TODAY)
        # Price fell 5% — clearly worsened — but only 30 min elapsed (< 120 min cooldown)
        assert orch._evaluate_alert_gate("Crash", TEST_TICKER, 95.0, CRASH_REASON, db_conn) is True

    def test_case4c_cooldown_elapsed_but_insufficient_deterioration_suppresses(self, orch, db_conn):
        """Case 4c: cooldown elapsed but price only moved 1% (< RETRIGGER 2%) → suppressed."""
        fp = orch._condition_fingerprint(CRASH_REASON)
        old_ts = (datetime.now(timezone.utc) - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
        _seed_alert_state("Crash", TEST_TICKER, fp, 100.0, old_ts, 0, TODAY)
        # 100 → 99 = only 1% worse, less than RETRIGGER 2.0%
        assert orch._evaluate_alert_gate("Crash", TEST_TICKER, 99.0, CRASH_REASON, db_conn) is True

    def test_no_price_with_suppressed_state_stays_suppressed(self, orch, db_conn):
        """Case 4 fallback: current_price=None when suppressed → suppress (safe side)."""
        fp = orch._condition_fingerprint(CRASH_REASON)
        _seed_alert_state("Crash", TEST_TICKER, fp, 100.0, TODAY + " 10:00:00", 0, TODAY)
        assert orch._evaluate_alert_gate("Crash", TEST_TICKER, None, CRASH_REASON, db_conn) is True


STOP_REASON = "ATR STOP BREACH _DEDUP_TEST"
PHI_REASON = "PHI_RED_all"
CORR_REASON = "CORRELATION_SPIKE_all"


class TestEvaluateAlertGateAtrStopBreach:
    """Pillar C2: directional logic mirrors Crash — price falling further below the stop is
    worsening, rising back above it is recovery — since current_price here is a real price."""

    def test_worsened_is_price_falling_further(self, orch, db_conn):
        fp = orch._condition_fingerprint(STOP_REASON)
        old_ts = (datetime.now(timezone.utc) - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
        _seed_alert_state("AtrStopBreach", TEST_TICKER, fp, 100.0, old_ts, 0, TODAY)
        # 100 → 93 = -7% further decline, exceeds RETRIGGER 5.0% (RISK_ORCHESTRATOR_ALERTS)
        assert orch._evaluate_alert_gate("AtrStopBreach", TEST_TICKER, 93.0, STOP_REASON, db_conn) is False

    def test_recovered_is_price_rising_back(self, orch, db_conn):
        fp = orch._condition_fingerprint(STOP_REASON)
        _seed_alert_state("AtrStopBreach", TEST_TICKER, fp, 100.0, TODAY + " 10:00:00", 0, TODAY)
        # 100 → 111 = +11% recovery, exceeds REARM 10.0%
        result = orch._evaluate_alert_gate("AtrStopBreach", TEST_TICKER, 111.0, STOP_REASON, db_conn)
        assert result is True
        row = _read_alert_state("AtrStopBreach", TEST_TICKER)
        assert row["armed"] == 1


class TestEvaluateAlertGatePhiCriticalAndCorrelationSpike:
    """Both carry a computed magnitude (PHI score / max correlation), not a price, in the
    current_price slot — directional logic mirrors Moonshot: rising further is worsening."""

    def test_phi_critical_worsened_is_score_rising(self, orch, db_conn):
        fp = orch._condition_fingerprint(PHI_REASON)
        old_ts = (datetime.now(timezone.utc) - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
        _seed_alert_state("PhiCritical", TEST_TICKER, fp, 80.0, old_ts, 0, TODAY)
        # 80 → 90 = +12.5% further deterioration, exceeds RETRIGGER 5.0%
        assert orch._evaluate_alert_gate("PhiCritical", TEST_TICKER, 90.0, PHI_REASON, db_conn) is False

    def test_correlation_spike_recovered_is_value_falling(self, orch, db_conn):
        fp = orch._condition_fingerprint(CORR_REASON)
        _seed_alert_state("CorrelationSpike", TEST_TICKER, fp, 0.9, TODAY + " 10:00:00", 0, TODAY)
        # 0.9 → 0.75 = -16.7% recovery, exceeds REARM 10.0%
        result = orch._evaluate_alert_gate("CorrelationSpike", TEST_TICKER, 0.75, CORR_REASON, db_conn)
        assert result is True
        row = _read_alert_state("CorrelationSpike", TEST_TICKER)
        assert row["armed"] == 1


class TestEvaluateAlertGateMoonshot:
    """Directional logic is mirrored for Moonshot: 'worsened' means price rose further."""

    def test_moonshot_worsened_is_price_rising(self, orch, db_conn):
        """Moonshot: price rising further past cooldown+retrigger threshold fires."""
        fp = orch._condition_fingerprint(MOON_REASON)
        old_ts = (datetime.now(timezone.utc) - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
        _seed_alert_state("Moonshot", TEST_TICKER, fp, 100.0, old_ts, 0, TODAY)
        # 100 → 103 = +3.0% further spike, exceeds RETRIGGER 2.0%
        assert orch._evaluate_alert_gate("Moonshot", TEST_TICKER, 103.0, MOON_REASON, db_conn) is False

    def test_moonshot_recovered_is_price_falling(self, orch, db_conn):
        """Moonshot: price falling back >= REARM_PERCENT → suppress + re-arm."""
        fp = orch._condition_fingerprint(MOON_REASON)
        _seed_alert_state("Moonshot", TEST_TICKER, fp, 100.0, TODAY + " 10:00:00", 0, TODAY)
        # 100 → 96.5 = -3.5% fall-back for Moonshot, exceeds REARM 3.0%
        result = orch._evaluate_alert_gate("Moonshot", TEST_TICKER, 96.5, MOON_REASON, db_conn)
        assert result is True
        row = _read_alert_state("Moonshot", TEST_TICKER)
        assert row["armed"] == 1

    def test_moonshot_no_prior_state_fires(self, orch, db_conn):
        assert orch._evaluate_alert_gate("Moonshot", TEST_TICKER, 150.0, MOON_REASON, db_conn) is False


class TestEvaluateAlertGateTrapMonitor:
    """TrapMonitor passes ema_distance (an already-signed percentage) instead of a price,
    so worsening/recovery is a raw point delta, not a relative pct-of-pct change."""

    TRAP_REASON = "TRAP MONITOR ACTIVE SELLOFF"

    def test_no_prior_state_fires(self, orch, db_conn):
        assert orch._evaluate_alert_gate("TrapMonitor", TEST_TICKER, -4.5, self.TRAP_REASON, db_conn) is False

    def test_unchanged_ema_distance_stays_suppressed(self, orch, db_conn):
        """No new data (ema_distance essentially unchanged) must not retrigger."""
        fp = orch._condition_fingerprint(self.TRAP_REASON)
        old_ts = (datetime.now(timezone.utc) - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
        _seed_alert_state("TrapMonitor", TEST_TICKER, fp, -4.5, old_ts, 0, TODAY)
        assert orch._evaluate_alert_gate("TrapMonitor", TEST_TICKER, -4.53, self.TRAP_REASON, db_conn) is True

    def test_deeper_ema_breach_past_cooldown_fires(self, orch, db_conn):
        fp = orch._condition_fingerprint(self.TRAP_REASON)
        old_ts = (datetime.now(timezone.utc) - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
        _seed_alert_state("TrapMonitor", TEST_TICKER, fp, -4.5, old_ts, 0, TODAY)
        # -4.5 → -8.0 = 3.5-point deeper breach, exceeds TRAP_MONITOR_ALERTS RETRIGGER (3.0 points)
        assert orch._evaluate_alert_gate("TrapMonitor", TEST_TICKER, -8.0, self.TRAP_REASON, db_conn) is False

    def test_recovery_suppresses_and_rearms(self, orch, db_conn):
        fp = orch._condition_fingerprint(self.TRAP_REASON)
        _seed_alert_state("TrapMonitor", TEST_TICKER, fp, -4.5, TODAY + " 10:00:00", 0, TODAY)
        # -4.5 → +1.0 = 5.5-point recovery, exceeds REARM (5.0 points)
        result = orch._evaluate_alert_gate("TrapMonitor", TEST_TICKER, 1.0, self.TRAP_REASON, db_conn)
        assert result is True
        row = _read_alert_state("TrapMonitor", TEST_TICKER)
        assert row["armed"] == 1

    @pytest.mark.parametrize("ema_distance, armed", [(2.26, 1), (-1.34, 1), (-1.4, 0), (-9.0, 0), (None, 0)])
    def test_a_ticker_out_of_the_alert_phases_rearms_only_after_a_full_recovery(self, orch, db_conn, ema_distance, armed):
        _seed_alert_state("TrapMonitor", TEST_TICKER, orch._condition_fingerprint(self.TRAP_REASON), -6.34, TODAY + " 10:00:00", 0, TODAY)
        assert orch.rearm_recovered_trap(TEST_TICKER, ema_distance, db_conn) is bool(armed)
        assert _read_alert_state("TrapMonitor", TEST_TICKER)["armed"] == armed

    def test_a_rearm_touches_no_other_engine_and_needs_a_fired_alert(self, orch, db_conn):
        assert orch.rearm_recovered_trap(TEST_TICKER, 5.0, db_conn) is False
        _seed_alert_state("Crash", TEST_TICKER, "x", -6.34, TODAY + " 10:00:00", 0, TODAY)
        assert orch.rearm_recovered_trap(TEST_TICKER, 5.0, db_conn) is False
        assert _read_alert_state("Crash", TEST_TICKER)["armed"] == 0


# ── record_alert_fired ────────────────────────────────────────────────────────

class TestRecordAlertFired:
    def test_creates_row_on_first_fire(self, orch, db_conn):
        orch.record_alert_fired("Crash", TEST_TICKER, 100.0, CRASH_REASON, db_conn)
        row = _read_alert_state("Crash", TEST_TICKER)
        assert row is not None
        assert row["armed"] == 0
        assert row["fire_count"] == 1
        assert row["last_price"] == 100.0
        assert row["state_date"] == TODAY

    def test_fingerprint_stored_matches_reason(self, orch, db_conn):
        orch.record_alert_fired("Crash", TEST_TICKER, 100.0, CRASH_REASON, db_conn)
        row = _read_alert_state("Crash", TEST_TICKER)
        assert row["fingerprint"] == orch._condition_fingerprint(CRASH_REASON)

    def test_increments_fire_count_on_same_day(self, orch, db_conn):
        orch.record_alert_fired("Crash", TEST_TICKER, 100.0, CRASH_REASON, db_conn)
        orch.record_alert_fired("Crash", TEST_TICKER, 97.0, CRASH_REASON, db_conn)
        row = _read_alert_state("Crash", TEST_TICKER)
        assert row["fire_count"] == 2
        assert row["last_price"] == 97.0

    def test_resets_fire_count_on_new_trading_day(self, orch, db_conn):
        fp = orch._condition_fingerprint(CRASH_REASON)
        _seed_alert_state("Crash", TEST_TICKER, fp, 100.0, YESTERDAY + " 10:00:00", 0, YESTERDAY, fire_count=5)
        orch.record_alert_fired("Crash", TEST_TICKER, 95.0, CRASH_REASON, db_conn)
        row = _read_alert_state("Crash", TEST_TICKER)
        assert row["fire_count"] == 1
        assert row["state_date"] == TODAY

    def test_last_fired_utc_is_recent(self, orch, db_conn):
        before = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        orch.record_alert_fired("Crash", TEST_TICKER, 100.0, CRASH_REASON, db_conn)
        after = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        row = _read_alert_state("Crash", TEST_TICKER)
        assert before <= row["last_fired_utc"] <= after

    def test_gate_suppresses_after_record(self, orch, db_conn):
        """End-to-end: fire → record → gate returns suppressed on next scan."""
        orch.record_alert_fired("Crash", TEST_TICKER, 100.0, CRASH_REASON, db_conn)
        # Same price, same reason, immediately after → must be suppressed
        result = orch._evaluate_alert_gate("Crash", TEST_TICKER, 100.0, CRASH_REASON, db_conn)
        assert result is True


# ── HoldingLimit (Set Targets) dedup + dispatch ─────────────────────────────────

HOLDING_LIMIT_ACCOUNT_ID = 999001
HOLDING_KEY_LOW = f"{HOLDING_LIMIT_ACCOUNT_ID}:{TEST_TICKER}:low"
HOLDING_KEY_HIGH = f"{HOLDING_LIMIT_ACCOUNT_ID}:{TEST_TICKER}:high"
LOW_REASON = "LOW TARGET REACHED"
HIGH_REASON = "HIGH TARGET REACHED"


def _clear_holding_limit_alert_state():
    conn = _conn()
    conn.execute(
        "DELETE FROM alert_state WHERE engine = 'HoldingLimit' AND ticker IN (?, ?)",
        (HOLDING_KEY_LOW, HOLDING_KEY_HIGH),
    )
    conn.commit()
    conn.close()


class TestEvaluateDailyAlertGateAIContagion:
    """AI Contagion uses the once-per-UTC-day gate with a configurable max_per_day: a fixed
    UTC-day boundary re-arms it, where a rolling cooldown window would drift later each day."""

    def teardown_method(self):
        conn = _conn()
        conn.execute("DELETE FROM alert_state WHERE engine = 'AIContagion' AND ticker = 'SECTOR'")
        conn.commit()
        conn.close()

    def test_no_prior_state_fires(self, orch, db_conn):
        assert orch._evaluate_daily_alert_gate("AIContagion", "SECTOR", db_conn) is False

    def test_already_fired_today_suppresses(self, orch, db_conn):
        orch.record_alert_fired("AIContagion", "SECTOR", 100.0, LOW_REASON, db_conn)
        assert orch._evaluate_daily_alert_gate("AIContagion", "SECTOR", db_conn) is True

    def test_fired_yesterday_fires_again_today(self, orch, db_conn):
        fp = orch._condition_fingerprint(LOW_REASON)
        _seed_alert_state("AIContagion", "SECTOR", fp, 100.0, YESTERDAY + " 10:00:00", 0, YESTERDAY)
        assert orch._evaluate_daily_alert_gate("AIContagion", "SECTOR", db_conn) is False

    def test_max_per_day_above_one_allows_multiple_fires(self, orch, db_conn):
        orch.record_alert_fired("AIContagion", "SECTOR", 100.0, LOW_REASON, db_conn)
        assert orch._evaluate_daily_alert_gate("AIContagion", "SECTOR", db_conn, max_per_day=3) is False
        orch.record_alert_fired("AIContagion", "SECTOR", 99.0, LOW_REASON, db_conn)
        assert orch._evaluate_daily_alert_gate("AIContagion", "SECTOR", db_conn, max_per_day=3) is False
        orch.record_alert_fired("AIContagion", "SECTOR", 98.0, LOW_REASON, db_conn)
        assert orch._evaluate_daily_alert_gate("AIContagion", "SECTOR", db_conn, max_per_day=3) is True

    def test_max_per_day_resets_on_new_day(self, orch, db_conn):
        fp = orch._condition_fingerprint(LOW_REASON)
        _seed_alert_state("AIContagion", "SECTOR", fp, 100.0, YESTERDAY + " 10:00:00", 0, YESTERDAY, fire_count=5)
        assert orch._evaluate_daily_alert_gate("AIContagion", "SECTOR", db_conn, max_per_day=1) is False


def _seed_holding_limit_state(key, limit, last_price, state_date=None):
    state_date = state_date or TODAY
    _seed_alert_state(
        "HoldingLimit", key, holding_limit_fingerprint(limit), last_price,
        state_date + " 10:00:00", 0, state_date,
    )


class TestEvaluateHoldingLimitGate:
    """_evaluate_holding_limit_gate is a presence ledger with hysteresis. A fired target stays
    on the ledger while the price is breached or within HOLDING_LIMIT_REARM_PCT of the target;
    it leaves the ledger once the price recovers past that margin. A breached target fires again
    only when the price is HOLDING_LIMIT_REFIRE_PCT beyond the last alert price. The ledger row
    carries the target in its fingerprint, so an edited target starts afresh."""

    pytestmark = pytest.mark.restore_tables("holding_price_limits", "alert_state")

    LIMIT = 100.0

    def teardown_method(self):
        _clear_holding_limit_alert_state()

    def _gate(self, orch, db_conn, direction, price, limit=None):
        key = HOLDING_KEY_LOW if direction == "low" else HOLDING_KEY_HIGH
        return orch._evaluate_holding_limit_gate(key, direction, self.LIMIT if limit is None else limit, price, db_conn)

    def _fire(self, orch, db_conn, direction, price, limit=None):
        key = HOLDING_KEY_LOW if direction == "low" else HOLDING_KEY_HIGH
        orch.record_alert_fired(
            "HoldingLimit", key, price, LOW_REASON if direction == "low" else HIGH_REASON, db_conn,
            fingerprint=holding_limit_fingerprint(self.LIMIT if limit is None else limit),
        )

    def test_first_crossing_fires(self, orch, db_conn):
        assert self._gate(orch, db_conn, "low", 99.0) == (True, None)
        assert self._gate(orch, db_conn, "low", 100.0) == (True, None)

    def test_not_breached_without_row_does_not_fire(self, orch, db_conn):
        assert self._gate(orch, db_conn, "low", 100.5) == (False, None)
        assert _read_alert_state("HoldingLimit", HOLDING_KEY_LOW) is None

    def test_same_breach_next_scan_suppressed_and_state_date_refreshed(self, orch, db_conn):
        _seed_holding_limit_state(HOLDING_KEY_LOW, self.LIMIT, 99.0, state_date=YESTERDAY)
        assert self._gate(orch, db_conn, "low", 98.5) == (False, None)
        row = _read_alert_state("HoldingLimit", HOLDING_KEY_LOW)
        assert row is not None
        assert row["state_date"] == TODAY

    def test_oscillation_inside_margin_stays_quiet(self, orch, db_conn):
        """Cross, recover to within 1% of the target, cross again: the row never leaves the
        ledger, so the second crossing does not notify."""
        assert self._gate(orch, db_conn, "low", 99.0)[0] is True
        self._fire(orch, db_conn, "low", 99.0)
        assert self._gate(orch, db_conn, "low", 100.5) == (False, None)
        assert _read_alert_state("HoldingLimit", HOLDING_KEY_LOW) is not None
        assert self._gate(orch, db_conn, "low", 99.5) == (False, None)

    def test_recovery_past_margin_deletes_row_and_next_crossing_fires(self, orch, db_conn):
        self._fire(orch, db_conn, "low", 99.0)
        assert self._gate(orch, db_conn, "low", 101.0) == (False, None)
        assert _read_alert_state("HoldingLimit", HOLDING_KEY_LOW) is None
        assert self._gate(orch, db_conn, "low", 99.0) == (True, None)

    def test_low_refires_after_further_five_percent_with_previous_price(self, orch, db_conn):
        self._fire(orch, db_conn, "low", 98.0)
        assert self._gate(orch, db_conn, "low", 98.0 * 0.95) == (True, 98.0)

    def test_low_four_percent_further_does_not_refire(self, orch, db_conn):
        self._fire(orch, db_conn, "low", 98.0)
        assert self._gate(orch, db_conn, "low", 98.0 * 0.96) == (False, None)

    def test_high_breach_fires_and_stays_quiet_inside_margin(self, orch, db_conn):
        assert self._gate(orch, db_conn, "high", 101.0) == (True, None)
        assert self._gate(orch, db_conn, "high", 99.9) == (False, None)
        self._fire(orch, db_conn, "high", 101.0)
        assert self._gate(orch, db_conn, "high", 99.5) == (False, None)
        assert _read_alert_state("HoldingLimit", HOLDING_KEY_HIGH) is not None
        assert self._gate(orch, db_conn, "high", 100.5) == (False, None)

    def test_high_recovery_past_margin_deletes_row(self, orch, db_conn):
        self._fire(orch, db_conn, "high", 101.0)
        assert self._gate(orch, db_conn, "high", 98.9) == (False, None)
        assert _read_alert_state("HoldingLimit", HOLDING_KEY_HIGH) is None
        assert self._gate(orch, db_conn, "high", 101.0) == (True, None)

    def test_high_refires_after_further_five_percent_with_previous_price(self, orch, db_conn):
        self._fire(orch, db_conn, "high", 102.0)
        assert self._gate(orch, db_conn, "high", 102.0 * 1.04) == (False, None)
        assert self._gate(orch, db_conn, "high", 102.0 * 1.05) == (True, 102.0)

    def test_edited_target_rearms(self, orch, db_conn):
        """The ledger row of the old target is dropped; a price breaching the new target fires
        at once, and a price that does not breach it leaves no row behind."""
        self._fire(orch, db_conn, "low", 99.0)
        assert self._gate(orch, db_conn, "low", 99.0, limit=105.0) == (True, None)
        assert _read_alert_state("HoldingLimit", HOLDING_KEY_LOW) is None
        self._fire(orch, db_conn, "low", 99.0)
        assert self._gate(orch, db_conn, "low", 99.0, limit=90.0) == (False, None)
        assert _read_alert_state("HoldingLimit", HOLDING_KEY_LOW) is None

    def test_legacy_daily_gate_row_does_not_fire_after_restamp(self, orch, db_conn):
        """A row written by the daily gate on an earlier day (condition fingerprint, yesterday)
        would have re-fired at the next UTC day; once restamped with its target it stays quiet
        while the price is still breached."""
        _seed_alert_state(
            "HoldingLimit", HOLDING_KEY_LOW, orch._condition_fingerprint(LOW_REASON), 99.0,
            YESTERDAY + " 10:00:00", 0, YESTERDAY,
        )
        conn = _conn()
        conn.execute(
            "INSERT OR REPLACE INTO holding_price_limits (account_id, ticker, low_limit, high_limit) VALUES (?, ?, ?, NULL)",
            (HOLDING_LIMIT_ACCOUNT_ID, TEST_TICKER, self.LIMIT),
        )
        restamp_holding_limit_alert_state(conn.cursor())
        conn.commit()
        conn.close()
        assert self._gate(orch, db_conn, "low", 99.0) == (False, None)
        assert _read_alert_state("HoldingLimit", HOLDING_KEY_LOW)["state_date"] == TODAY


class TestRestampHoldingLimitAlertState:
    """restamp_holding_limit_alert_state: stamps each HoldingLimit row with its current target
    and drops rows whose target no longer exists."""

    pytestmark = pytest.mark.restore_tables("holding_price_limits", "alert_state")

    def _limits(self, low, high):
        conn = _conn()
        conn.execute(
            "INSERT OR REPLACE INTO holding_price_limits (account_id, ticker, low_limit, high_limit) VALUES (?, ?, ?, ?)",
            (HOLDING_LIMIT_ACCOUNT_ID, TEST_TICKER, low, high),
        )
        conn.commit()
        conn.close()

    def _restamp(self):
        conn = _conn()
        try:
            count = restamp_holding_limit_alert_state(conn.cursor())
            conn.commit()
            return count
        finally:
            conn.close()

    def test_restamps_matching_rows(self, orch):
        self._limits(90.0, 120.0)
        for key in (HOLDING_KEY_LOW, HOLDING_KEY_HIGH):
            _seed_alert_state("HoldingLimit", key, "legacy", 80.0, YESTERDAY + " 10:00:00", 0, YESTERDAY)
        assert self._restamp() == 2
        assert _read_alert_state("HoldingLimit", HOLDING_KEY_LOW)["fingerprint"] == holding_limit_fingerprint(90.0)
        assert _read_alert_state("HoldingLimit", HOLDING_KEY_HIGH)["fingerprint"] == holding_limit_fingerprint(120.0)

    def test_deletes_rows_without_target_or_with_cleared_direction(self, orch):
        self._limits(90.0, None)
        _seed_alert_state("HoldingLimit", HOLDING_KEY_LOW, "legacy", 80.0, YESTERDAY + " 10:00:00", 0, YESTERDAY)
        _seed_alert_state("HoldingLimit", HOLDING_KEY_HIGH, "legacy", 130.0, YESTERDAY + " 10:00:00", 0, YESTERDAY)
        orphan = f"{HOLDING_LIMIT_ACCOUNT_ID + 1}:{TEST_TICKER}:low"
        _seed_alert_state("HoldingLimit", orphan, "legacy", 80.0, YESTERDAY + " 10:00:00", 0, YESTERDAY)
        assert self._restamp() == 1
        assert _read_alert_state("HoldingLimit", HOLDING_KEY_LOW) is not None
        assert _read_alert_state("HoldingLimit", HOLDING_KEY_HIGH) is None
        assert _read_alert_state("HoldingLimit", orphan) is None

    def test_other_engines_untouched(self, orch):
        self._limits(90.0, None)
        _seed_alert_state("Crash", TEST_TICKER, "fp", 80.0, YESTERDAY + " 10:00:00", 0, YESTERDAY)
        assert self._restamp() == 0
        assert _read_alert_state("Crash", TEST_TICKER)["fingerprint"] == "fp"


class TestDispatchHoldingLimitAlerts:
    """_dispatch_holding_limit_alerts: (key, account_id, ticker, account_name, direction, limit_price,
    current_price, currency, previous_price, reset, price_note) tuples -> notify() + record_alert_fired() on
    success only. A previous_price of None is a first crossing; otherwise a re-fire."""

    def teardown_method(self):
        _clear_holding_limit_alert_state()

    def test_successful_notify_records_alert_state(self, orch, db_conn):
        alert_tuples = [(HOLDING_KEY_LOW, HOLDING_LIMIT_ACCOUNT_ID, TEST_TICKER, "Trading", "low", 90.0, 85.0, "USD", None, None, None)]
        with patch("alerts.intraday_orchestrator.notify", return_value=True) as mock_notify:
            orch._dispatch_holding_limit_alerts(alert_tuples, db_conn)

        assert mock_notify.call_args.args[0] == "holding_limit_alert"
        assert "Low Target of" in mock_notify.call_args.args[2]
        assert "Still Breached" not in mock_notify.call_args.kwargs["nextcloud_text"]
        row = _read_alert_state("HoldingLimit", HOLDING_KEY_LOW)
        assert row is not None
        assert row["last_price"] == 85.0
        assert row["fingerprint"] == holding_limit_fingerprint(90.0)

    def test_an_unknown_currency_prints_bare_numbers(self, orch, db_conn):
        alert_tuples = [(HOLDING_KEY_LOW, HOLDING_LIMIT_ACCOUNT_ID, TEST_TICKER, "Trading", "low", 90.0, 85.0, None, None, None, None)]
        with patch("alerts.intraday_orchestrator.notify", return_value=True) as mock_notify:
            orch._dispatch_holding_limit_alerts(alert_tuples, db_conn)

        for text in (mock_notify.call_args.args[2], mock_notify.call_args.kwargs["nextcloud_text"]):
            assert "90.00" in text and "85.00" in text
            assert "$" not in text and "None" not in text

    def test_failed_talk_send_still_records_alert_state(self, orch, db_conn):
        alert_tuples = [(HOLDING_KEY_HIGH, HOLDING_LIMIT_ACCOUNT_ID, TEST_TICKER, "Trading", "high", 200.0, 210.0, "USD", None, None, None)]
        with patch("notifications.notification_engine.nextcloud_talk.send_text_message", return_value=False):
            orch._dispatch_holding_limit_alerts(alert_tuples, db_conn)

        row = _read_alert_state("HoldingLimit", HOLDING_KEY_HIGH)
        assert row is not None
        assert row["fingerprint"] == holding_limit_fingerprint(200.0)

    def test_refire_message_names_still_breached_and_last_alert_price(self, orch, db_conn):
        alert_tuples = [(HOLDING_KEY_LOW, HOLDING_LIMIT_ACCOUNT_ID, TEST_TICKER, "Trading", "low", 90.0, 80.0, "USD", 85.0, None, None)]
        with patch("alerts.intraday_orchestrator.notify", return_value=True) as mock_notify:
            orch._dispatch_holding_limit_alerts(alert_tuples, db_conn)

        feed_msg = mock_notify.call_args.args[2]
        talk_msg = mock_notify.call_args.kwargs["nextcloud_text"]
        assert "still beyond its Low Target" in feed_msg
        assert "85" in feed_msg
        assert "5.9%" in feed_msg
        assert "Still Breached" in talk_msg
        assert "Last Alert Price" in talk_msg
        assert _read_alert_state("HoldingLimit", HOLDING_KEY_LOW)["last_price"] == 80.0


class TestCheckHoldingLimits:
    """_check_holding_limits: shared by the main portfolio loop and the target-only loop
    (watchlist tickers with a target but no holding) so the price-target check itself is
    never duplicated between the two call sites."""

    def teardown_method(self):
        _clear_holding_limit_alert_state()

    def test_low_breach_appends_alert(self, orch, db_conn):
        alerts = []
        limits_by_ticker = {TEST_TICKER: {HOLDING_LIMIT_ACCOUNT_ID: {"low_limit": 90.0, "high_limit": None}}}
        names = {HOLDING_LIMIT_ACCOUNT_ID: "Watchlist"}
        orch._check_holding_limits(TEST_TICKER, 85.0, "USD", limits_by_ticker, names, db_conn, alerts)

        assert len(alerts) == 1
        key, _account_id, ticker, account_name, direction, limit_price, current_price, currency, previous_price, reset, price_note = alerts[0]
        assert key == HOLDING_KEY_LOW
        assert direction == "low"
        assert limit_price == 90.0
        assert account_name == "Watchlist"
        assert current_price == 85.0
        assert previous_price is None
        assert reset is None

    def test_high_breach_appends_alert(self, orch, db_conn):
        alerts = []
        limits_by_ticker = {TEST_TICKER: {HOLDING_LIMIT_ACCOUNT_ID: {"low_limit": None, "high_limit": 100.0}}}
        names = {HOLDING_LIMIT_ACCOUNT_ID: "Watchlist"}
        orch._check_holding_limits(TEST_TICKER, 110.0, "USD", limits_by_ticker, names, db_conn, alerts)

        assert len(alerts) == 1
        assert alerts[0][4] == "high"

    def test_no_limits_for_ticker_appends_nothing(self, orch, db_conn):
        alerts = []
        orch._check_holding_limits(TEST_TICKER, 100.0, "USD", {}, {}, db_conn, alerts)
        assert alerts == []

    def test_price_within_range_appends_nothing(self, orch, db_conn):
        alerts = []
        limits_by_ticker = {TEST_TICKER: {HOLDING_LIMIT_ACCOUNT_ID: {"low_limit": 50.0, "high_limit": 150.0}}}
        names = {HOLDING_LIMIT_ACCOUNT_ID: "Watchlist"}
        orch._check_holding_limits(TEST_TICKER, 100.0, "USD", limits_by_ticker, names, db_conn, alerts)
        assert alerts == []

    def test_unknown_account_id_skipped(self, orch, db_conn):
        """A holding_price_limits row for a soft-deleted account (missing from account_names)
        must not fire, even if its price threshold is technically breached."""
        alerts = []
        limits_by_ticker = {TEST_TICKER: {999999: {"low_limit": 90.0, "high_limit": None}}}
        orch._check_holding_limits(TEST_TICKER, 85.0, "USD", limits_by_ticker, {}, db_conn, alerts)
        assert alerts == []

    def test_recovered_price_clears_ledger_row_without_alert(self, orch, db_conn):
        """The gate runs for a target that is not breached, so a recovered price drops the row
        and the next crossing notifies."""
        _seed_holding_limit_state(HOLDING_KEY_LOW, 90.0, 85.0)
        alerts = []
        limits_by_ticker = {TEST_TICKER: {HOLDING_LIMIT_ACCOUNT_ID: {"low_limit": 90.0, "high_limit": None}}}
        names = {HOLDING_LIMIT_ACCOUNT_ID: "Watchlist"}
        orch._check_holding_limits(TEST_TICKER, 95.0, "USD", limits_by_ticker, names, db_conn, alerts)
        assert alerts == []
        assert _read_alert_state("HoldingLimit", HOLDING_KEY_LOW) is None
        orch._check_holding_limits(TEST_TICKER, 85.0, "USD", limits_by_ticker, names, db_conn, alerts)
        assert len(alerts) == 1

    def test_breach_on_ledger_further_five_percent_appends_refire(self, orch, db_conn):
        _seed_holding_limit_state(HOLDING_KEY_LOW, 90.0, 85.0)
        alerts = []
        limits_by_ticker = {TEST_TICKER: {HOLDING_LIMIT_ACCOUNT_ID: {"low_limit": 90.0, "high_limit": None}}}
        names = {HOLDING_LIMIT_ACCOUNT_ID: "Watchlist"}
        orch._check_holding_limits(TEST_TICKER, 80.0, "USD", limits_by_ticker, names, db_conn, alerts)
        assert len(alerts) == 1
        assert alerts[0][8] == 85.0


class TestHoldingLimitResetWhenReached:
    """Reset when reached: a reached target is notified once, then cleared from holding_price_limits
    together with its alert_state row, driven from real holding_price_limits rows."""

    pytestmark = pytest.mark.restore_tables("holding_price_limits", "alert_state", "watchlist_target_changes")

    def teardown_method(self):
        _clear_holding_limit_alert_state()

    @staticmethod
    def _seed(low, high, low_reset=1, high_reset=1):
        conn = _conn()
        conn.execute(
            "INSERT OR REPLACE INTO holding_price_limits "
            "(account_id, ticker, low_limit, high_limit, low_reset_on_reach, high_reset_on_reach) VALUES (?, ?, ?, ?, ?, ?)",
            (HOLDING_LIMIT_ACCOUNT_ID, TEST_TICKER, low, high, low_reset, high_reset),
        )
        conn.commit()
        conn.close()

    @staticmethod
    def _stored():
        conn = _conn()
        try:
            row = conn.execute(
                "SELECT low_limit, high_limit FROM holding_price_limits WHERE account_id = ? AND ticker = ?",
                (HOLDING_LIMIT_ACCOUNT_ID, TEST_TICKER),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    @staticmethod
    def _changes():
        conn = _conn()
        try:
            return [dict(r) for r in conn.execute(
                "SELECT kind, old_low, new_low, source, reason FROM watchlist_target_changes "
                "WHERE account_id = ? AND ticker = ? ORDER BY id", (HOLDING_LIMIT_ACCOUNT_ID, TEST_TICKER),
            ).fetchall()]
        finally:
            conn.close()

    @staticmethod
    def _scan(orch, price):
        """One scan + dispatch on fresh connections, reading the limits as the intraday scan does."""
        from db.account_store import get_all_holding_price_limits
        limits = {
            t: {a: lim} for (a, t), lim in get_all_holding_price_limits(with_reset=True).items()
            if a == HOLDING_LIMIT_ACCOUNT_ID and t == TEST_TICKER
        }
        conn = _conn()
        try:
            alerts = []
            orch._check_holding_limits(TEST_TICKER, price, "USD", limits, {HOLDING_LIMIT_ACCOUNT_ID: "Trading"}, conn, alerts)
            with patch("alerts.intraday_orchestrator.notify", return_value=True) as mock_notify, \
                    patch("alerts.intraday_orchestrator._DISPATCH_SLEEP_SECONDS", 0):
                orch._dispatch_holding_limit_alerts(alerts, conn)
            return alerts, mock_notify
        finally:
            conn.close()

    def test_reached_notifies_once_and_clears_the_limit(self, orch):
        self._seed(90.0, 120.0)
        alerts, mock_notify = self._scan(orch, 85.0)

        assert len(alerts) == 1 and alerts[0][9] == "reached"
        assert mock_notify.call_count == 1
        assert "Low Target Reached" in mock_notify.call_args.kwargs["nextcloud_text"]
        assert self._stored() == {"low_limit": None, "high_limit": 120.0}
        assert _read_alert_state("HoldingLimit", HOLDING_KEY_LOW) is None
        assert [(c["kind"], c["old_low"], c["new_low"], c["source"], c["reason"]) for c in self._changes()] == [
            ("target_set", 90.0, None, "automatic", "Low Target reached")
        ]

        alerts, mock_notify = self._scan(orch, 84.0)
        assert alerts == [] and mock_notify.call_count == 0

    def test_same_target_set_again_while_breached_alerts_again(self, orch):
        self._seed(90.0, 120.0)
        self._scan(orch, 85.0)
        self._seed(90.0, 120.0)
        alerts, mock_notify = self._scan(orch, 85.0)

        assert len(alerts) == 1 and alerts[0][9] == "reached"
        assert mock_notify.call_count == 1
        assert self._stored()["low_limit"] is None

    def test_earlier_fired_row_with_reset_on_notifies_cleared(self, orch):
        self._seed(90.0, None)
        _seed_holding_limit_state(HOLDING_KEY_LOW, 90.0, 85.0)
        alerts, mock_notify = self._scan(orch, 84.0)

        assert len(alerts) == 1 and alerts[0][9] == "reached_earlier"
        assert "Cleared" in mock_notify.call_args.kwargs["nextcloud_text"]
        assert self._stored()["low_limit"] is None
        assert _read_alert_state("HoldingLimit", HOLDING_KEY_LOW) is None

    def test_reset_off_keeps_ledger_behaviour(self, orch):
        self._seed(90.0, None, low_reset=0)
        alerts, mock_notify = self._scan(orch, 85.0)

        assert len(alerts) == 1 and alerts[0][9] is None
        assert mock_notify.call_count == 1
        assert self._stored()["low_limit"] == 90.0
        assert _read_alert_state("HoldingLimit", HOLDING_KEY_LOW)["last_price"] == 85.0
        assert self._changes() == []

        alerts, mock_notify = self._scan(orch, 85.5)
        assert alerts == [] and mock_notify.call_count == 0

        alerts, mock_notify = self._scan(orch, 80.0)
        assert len(alerts) == 1 and alerts[0][9] is None and alerts[0][8] == 85.0
        assert "Still Breached" in mock_notify.call_args.kwargs["nextcloud_text"]
        assert self._stored()["low_limit"] == 90.0

    def test_key_absent_from_limits_keeps_ledger_behaviour(self, orch, db_conn):
        alerts = []
        limits_by_ticker = {TEST_TICKER: {HOLDING_LIMIT_ACCOUNT_ID: {"low_limit": 90.0, "high_limit": None}}}
        orch._check_holding_limits(TEST_TICKER, 85.0, "USD", limits_by_ticker, {HOLDING_LIMIT_ACCOUNT_ID: "W"}, db_conn, alerts)
        assert len(alerts) == 1 and alerts[0][9] is None

    def test_clear_skipped_when_stored_value_changed_after_scan(self):
        from db.account_store import clear_reached_holding_price_limit
        self._seed(90.0, None)
        self._seed(88.0, None)
        conn = _conn()
        try:
            cursor = conn.cursor()
            assert clear_reached_holding_price_limit(cursor, HOLDING_LIMIT_ACCOUNT_ID, TEST_TICKER, "low", 90.0, "Low Target reached") is False
            conn.commit()
        finally:
            conn.close()
        assert self._stored()["low_limit"] == 88.0
        assert self._changes() == []

    def test_readers_add_reset_flags_only_on_request(self):
        from db.account_store import get_all_holding_price_limits, get_holding_price_limits_for_ticker
        self._seed(90.0, 120.0, low_reset=0, high_reset=1)
        plain = get_all_holding_price_limits()[(HOLDING_LIMIT_ACCOUNT_ID, TEST_TICKER)]
        assert plain == {"low_limit": 90.0, "high_limit": 120.0}
        flags = get_all_holding_price_limits(with_reset=True)[(HOLDING_LIMIT_ACCOUNT_ID, TEST_TICKER)]
        assert flags == {"low_limit": 90.0, "high_limit": 120.0, "low_reset_on_reach": False, "high_reset_on_reach": True}
        assert get_holding_price_limits_for_ticker(TEST_TICKER)[HOLDING_LIMIT_ACCOUNT_ID] == plain
        assert get_holding_price_limits_for_ticker(TEST_TICKER, with_reset=True)[HOLDING_LIMIT_ACCOUNT_ID] == flags


class TestComputeTargetOnlyTickers:
    """_compute_target_only_tickers: the set of tickers with an active target that aren't
    already in the held set — e.g. a Watchlist-only ticker with a Position Target set."""

    def test_ticker_with_target_not_held_is_included(self, orch):
        held = set()
        limits_by_ticker = {"ZZWATCH": {1: {"low_limit": 10.0, "high_limit": None}}}
        assert orch._compute_target_only_tickers(held, limits_by_ticker) == ["ZZWATCH"]

    def test_ticker_with_target_already_held_is_excluded(self, orch):
        held = {"AAPL"}
        limits_by_ticker = {"AAPL": {1: {"low_limit": 10.0, "high_limit": None}}}
        assert orch._compute_target_only_tickers(held, limits_by_ticker) == []

    def test_no_targets_returns_empty(self, orch):
        assert orch._compute_target_only_tickers({"AAPL"}, {}) == []

    def test_mixed_held_and_target_only(self, orch):
        held = {"AAPL"}
        limits_by_ticker = {
            "AAPL": {1: {"low_limit": 10.0, "high_limit": None}},
            "ZZWATCH": {2: {"low_limit": 5.0, "high_limit": None}},
        }
        assert orch._compute_target_only_tickers(held, limits_by_ticker) == ["ZZWATCH"]


# ── N2: alert_state pruning ───────────────────────────────────────────────────

class TestPruneAlertState:
    OLD_TICKER = "_PRUNE_OLD"
    RECENT_TICKER = "_PRUNE_RECENT"

    def teardown_method(self):
        conn = _conn()
        for t in (self.OLD_TICKER, self.RECENT_TICKER, TEST_TICKER):
            conn.execute("DELETE FROM alert_state WHERE ticker = ?", (t,))
        conn.commit()
        conn.close()

    def test_deletes_rows_older_than_7_days(self, orch, db_conn):
        eight_days_ago = (datetime.now(timezone.utc) - timedelta(days=8)).strftime("%Y-%m-%d")
        _seed_alert_state("Crash", self.OLD_TICKER, "abc", 100.0,
                          eight_days_ago + " 10:00:00", 0, eight_days_ago)
        orch._prune_alert_state(db_conn)
        assert _read_alert_state("Crash", self.OLD_TICKER) is None

    def test_retains_rows_within_7_days(self, orch, db_conn):
        three_days_ago = (datetime.now(timezone.utc) - timedelta(days=3)).strftime("%Y-%m-%d")
        _seed_alert_state("Crash", self.RECENT_TICKER, "abc", 100.0,
                          three_days_ago + " 10:00:00", 0, three_days_ago)
        orch._prune_alert_state(db_conn)
        assert _read_alert_state("Crash", self.RECENT_TICKER) is not None

    def test_retains_todays_rows(self, orch, db_conn):
        _seed_alert_state("Crash", TEST_TICKER, "abc", 100.0, TODAY + " 10:00:00", 0, TODAY)
        orch._prune_alert_state(db_conn)
        assert _read_alert_state("Crash", TEST_TICKER) is not None

    def test_prune_on_empty_table_does_not_raise(self, orch, db_conn):
        orch._prune_alert_state(db_conn)  # must not throw


# ── regression: a suppressed check must not go stale enough to be pruned ──────

class TestSuppressedGateRefreshesStateDate:
    """Found 2026-07-16: an unchanged, still-suppressed condition never touched state_date, so
    after 7 days of correctly staying silent, _prune_alert_state deleted its row and the next
    scan saw "no prior state" (Case 1) and fired as if brand new — producing a ~weekly repeat of
    a byte-identical Trap Monitor alert for MSFT/META. _evaluate_alert_gate must now touch
    state_date on every suppressed path, and _prune_alert_state must then leave that row alone."""

    TICKER = "_STATE_TOUCH_TEST"
    TRAP_REASON = "TRAP MONITOR ACTIVE SELLOFF"

    def teardown_method(self):
        conn = _conn()
        conn.execute("DELETE FROM alert_state WHERE ticker = ?", (self.TICKER,))
        conn.commit()
        conn.close()

    def test_case4c_suppression_bumps_state_date_to_today(self, orch, db_conn):
        fp = orch._condition_fingerprint(self.TRAP_REASON)
        old_ts = (datetime.now(timezone.utc) - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
        eight_days_ago = (datetime.now(timezone.utc) - timedelta(days=8)).strftime("%Y-%m-%d")
        _seed_alert_state("TrapMonitor", self.TICKER, fp, -4.5, old_ts, 0, eight_days_ago)
        # Unchanged ema_distance → Case 4c suppress, not a retrigger.
        result = orch._evaluate_alert_gate("TrapMonitor", self.TICKER, -4.53, self.TRAP_REASON, db_conn)
        assert result is True
        row = _read_alert_state("TrapMonitor", self.TICKER)
        assert row["state_date"] == TODAY

    def test_cannot_compare_suppression_bumps_state_date_to_today(self, orch, db_conn):
        eight_days_ago = (datetime.now(timezone.utc) - timedelta(days=8)).strftime("%Y-%m-%d")
        _seed_alert_state("TrapMonitor", self.TICKER, orch._condition_fingerprint(self.TRAP_REASON),
                          None, eight_days_ago + " 10:00:00", 0, eight_days_ago)
        result = orch._evaluate_alert_gate("TrapMonitor", self.TICKER, -4.53, self.TRAP_REASON, db_conn)
        assert result is True
        row = _read_alert_state("TrapMonitor", self.TICKER)
        assert row["state_date"] == TODAY

    def test_touched_row_survives_prune_and_stays_suppressed_next_day(self, orch, db_conn):
        """End-to-end: an 8-day-old but still-relevant row is (a) not pruned after being touched
        by a suppressed check, and (b) still correctly suppresses an unchanged condition."""
        fp = orch._condition_fingerprint(self.TRAP_REASON)
        old_ts = (datetime.now(timezone.utc) - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
        eight_days_ago = (datetime.now(timezone.utc) - timedelta(days=8)).strftime("%Y-%m-%d")
        _seed_alert_state("TrapMonitor", self.TICKER, fp, -4.5, old_ts, 0, eight_days_ago)

        orch._evaluate_alert_gate("TrapMonitor", self.TICKER, -4.53, self.TRAP_REASON, db_conn)
        orch._prune_alert_state(db_conn)
        assert _read_alert_state("TrapMonitor", self.TICKER) is not None

        # Same unchanged condition again — must still suppress, not fire as "no prior state".
        result = orch._evaluate_alert_gate("TrapMonitor", self.TICKER, -4.53, self.TRAP_REASON, db_conn)
        assert result is True

    def test_row_never_touched_still_prunes_after_7_days(self, orch, db_conn):
        """A genuinely dormant row (delisted ticker, no scan touching it at all) must still age
        out — only a row that keeps getting suppress-checked is protected."""
        eight_days_ago = (datetime.now(timezone.utc) - timedelta(days=8)).strftime("%Y-%m-%d")
        _seed_alert_state("TrapMonitor", self.TICKER, "abc", -4.5,
                          eight_days_ago + " 10:00:00", 0, eight_days_ago)
        orch._prune_alert_state(db_conn)
        assert _read_alert_state("TrapMonitor", self.TICKER) is None


# ── N3: Macro engine uses dedicated config and explicit direction ──────────────

class TestMacroEngine:
    MACRO_REASON = "YIELD SURGE ^TYX"

    def teardown_method(self):
        _clear_alert_state()

    def test_macro_gate_fires_on_no_prior_state(self, orch, db_conn):
        assert orch._evaluate_alert_gate("Macro", TEST_TICKER, 4.5, self.MACRO_REASON, db_conn) is False

    def test_macro_rising_yield_counts_as_worsened(self, orch, db_conn):
        """Macro: yield rising further past cooldown+retrigger fires (worsening = higher yield)."""
        fp = orch._condition_fingerprint(self.MACRO_REASON)
        old_ts = (datetime.now(timezone.utc) - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
        _seed_alert_state("Macro", TEST_TICKER, fp, 4.5, old_ts, 0, TODAY)
        # 4.5 → 4.62 = +2.67% rise in yield, exceeds RETRIGGER 2.0%
        assert orch._evaluate_alert_gate("Macro", TEST_TICKER, 4.62, self.MACRO_REASON, db_conn) is False

    def test_macro_falling_yield_triggers_rearm(self, orch, db_conn):
        """Macro: yield falling back >= REARM_PERCENT suppresses and re-arms."""
        fp = orch._condition_fingerprint(self.MACRO_REASON)
        _seed_alert_state("Macro", TEST_TICKER, fp, 4.5, TODAY + " 10:00:00", 0, TODAY)
        # 4.5 → 4.36 = -3.1% fall, exceeds REARM 3.0% → re-arm
        result = orch._evaluate_alert_gate("Macro", TEST_TICKER, 4.36, self.MACRO_REASON, db_conn)
        assert result is True
        row = _read_alert_state("Macro", TEST_TICKER)
        assert row["armed"] == 1

    def test_macro_uses_macro_alerts_config_not_moonshot(self, orch):
        """Macro cooldown must come from MACRO_ALERTS, not MOONSHOT_ALERTS."""
        orch.config = {
            "NOTIFICATIONS": {
                "MACRO_ALERTS": {"COOLDOWN_MINUTES": 240.0, "RETRIGGER_PERCENT": 1.5, "REARM_PERCENT": 2.0},
                "MOONSHOT_ALERTS": {"COOLDOWN_MINUTES": 999.0},
            }
        }
        s = orch._dedup_settings("Macro")
        assert s["cooldown_minutes"] == 240.0, "Macro is reading MOONSHOT_ALERTS instead of MACRO_ALERTS"


# ── N4: IntradayBottomEngine._disarm_alert stores parseable last_fired_utc ────

class TestDipRadarDisarmAlert:
    """
    REGRESSION: _disarm_alert previously used datetime.utcnow().isoformat() which
    produces "2026-06-07T15:30:00.123456". _evaluate_alert_gate parses with
    strptime(..., "%Y-%m-%d %H:%M:%S"), which raises ValueError on that format,
    so last_fired was always None and cooldowns never worked.
    """

    DIP_TICKER = "_DIP_DISARM_TEST"

    def teardown_method(self):
        conn = _conn()
        conn.execute("DELETE FROM alert_state WHERE ticker = ?", (self.DIP_TICKER,))
        conn.commit()
        conn.close()

    def test_disarm_stores_parseable_last_fired_utc(self):
        """last_fired_utc written by _disarm_alert must parse with %Y-%m-%d %H:%M:%S."""
        from alerts.intraday_bottom_engine import IntradayBottomEngine
        from db import database as _db_mod
        engine = IntradayBottomEngine.__new__(IntradayBottomEngine)
        engine._get_connection = lambda: _conn()
        # Arm first so there is a row to disarm
        engine.arm_alert(self.DIP_TICKER)
        engine._disarm_alert(self.DIP_TICKER)
        row = _read_alert_state("dip_radar", self.DIP_TICKER)
        assert row is not None
        assert row["armed"] == 0
        # The critical assertion: value must parse with the format _evaluate_alert_gate uses
        from datetime import datetime
        parsed = datetime.strptime(row["last_fired_utc"], "%Y-%m-%d %H:%M:%S")
        assert parsed is not None

    def test_disarm_uses_utc_date_for_state_date(self):
        """state_date must match today's UTC date, not local-clock date."""
        from datetime import datetime, timezone
        from alerts.intraday_bottom_engine import IntradayBottomEngine
        engine = IntradayBottomEngine.__new__(IntradayBottomEngine)
        engine._get_connection = lambda: _conn()
        engine.arm_alert(self.DIP_TICKER)
        engine._disarm_alert(self.DIP_TICKER)
        row = _read_alert_state("dip_radar", self.DIP_TICKER)
        expected = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        assert row["state_date"] == expected


class TestTriggerKindGate:
    """Crash/Moonshot gate with kinds: only a kind outside the stored set is a new condition."""

    BLEED = {"multi_day_bleed", "below_sma"}
    SESSION = {"session_crash"}

    def _fire(self, orch, conn, kinds, price=100.0):
        fp = orch._trigger_kinds_to_record("Crash", TEST_TICKER, kinds, conn)
        orch.record_alert_fired("Crash", TEST_TICKER, price, "reason", conn, fingerprint=fp)

    def _gate(self, orch, conn, kinds, price=100.0):
        return orch._evaluate_alert_gate("Crash", TEST_TICKER, price, "reason", conn, kinds=kinds)

    def test_kind_flip_is_suppressed_once_both_kinds_were_fired(self, orch, db_conn):
        self._fire(orch, db_conn, self.BLEED)
        assert self._gate(orch, db_conn, self.BLEED) is True
        assert self._gate(orch, db_conn, self.SESSION) is False
        self._fire(orch, db_conn, self.SESSION)
        assert _read_alert_state("Crash", TEST_TICKER)["fingerprint"] == trigger_kinds_fingerprint(self.BLEED | self.SESSION)
        assert self._gate(orch, db_conn, self.BLEED) is True
        assert self._gate(orch, db_conn, self.SESSION) is True
        assert self._gate(orch, db_conn, {"atr_floor"}) is False

    def test_legacy_hash_fingerprint_fires_when_kinds_given(self, orch, db_conn):
        fp = orch._condition_fingerprint(CRASH_REASON)
        _seed_alert_state("Crash", TEST_TICKER, fp, 100.0, TODAY + " 10:00:00", 0, TODAY)
        assert stored_trigger_kinds(fp) is None
        assert self._gate(orch, db_conn, self.SESSION) is False

    def test_rearmed_row_records_only_the_fired_kinds(self, orch, db_conn):
        _seed_alert_state(
            "Crash", TEST_TICKER, trigger_kinds_fingerprint(self.BLEED), 100.0, TODAY + " 10:00:00", 1, TODAY
        )
        assert orch._trigger_kinds_to_record("Crash", TEST_TICKER, self.SESSION, db_conn) == trigger_kinds_fingerprint(self.SESSION)

    def test_no_row_records_only_the_fired_kinds(self, orch, db_conn):
        assert orch._trigger_kinds_to_record("Crash", TEST_TICKER, self.BLEED, db_conn) == trigger_kinds_fingerprint(self.BLEED)

    def test_disarmed_row_with_legacy_fingerprint_records_only_the_fired_kinds(self, orch, db_conn):
        fp = orch._condition_fingerprint(CRASH_REASON)
        _seed_alert_state("Crash", TEST_TICKER, fp, 100.0, TODAY + " 10:00:00", 0, TODAY)
        assert orch._trigger_kinds_to_record("Crash", TEST_TICKER, self.SESSION, db_conn) == trigger_kinds_fingerprint(self.SESSION)

    def test_without_kinds_gate_keeps_hash_behaviour(self, orch, db_conn):
        fp = orch._condition_fingerprint(CRASH_REASON)
        _seed_alert_state("Crash", TEST_TICKER, fp, 100.0, TODAY + " 10:00:00", 0, TODAY)
        assert orch._evaluate_alert_gate("Crash", TEST_TICKER, 100.0, CRASH_REASON, db_conn) is True
        assert orch._evaluate_alert_gate("Crash", TEST_TICKER, 100.0, OTHER_REASON, db_conn) is False

    def test_fingerprint_roundtrip_ignores_order_and_duplicates(self):
        assert trigger_kinds_fingerprint(["b", "a", "b"]) == "kinds:a,b"
        assert stored_trigger_kinds("kinds:a,b") == frozenset({"a", "b"})
        assert stored_trigger_kinds(None) is None


class TestRestampTriggerKindAlertState:
    pytestmark = pytest.mark.restore_tables("alert_state")

    def test_stamps_disarmed_crash_and_moonshot_rows_only(self, orch):
        ts = TODAY + " 10:00:00"
        _seed_alert_state("Crash", TEST_TICKER, "legacyhash", 100.0, ts, 0, TODAY)
        _seed_alert_state("Moonshot", TEST_TICKER, "legacyhash", 100.0, ts, 0, TODAY)
        _seed_alert_state("Crash", TEST_TICKER + "_B", "legacyhash", 100.0, ts, 1, TODAY)
        _seed_alert_state("Macro", TEST_TICKER, "legacyhash", 100.0, ts, 0, TODAY)
        conn = _conn()
        try:
            count = restamp_trigger_kind_alert_state(conn.cursor())
            conn.commit()
        finally:
            conn.close()
        try:
            assert count >= 2
            assert _read_alert_state("Crash", TEST_TICKER)["fingerprint"] == trigger_kinds_fingerprint(CRASH_TRIGGER_KINDS)
            assert _read_alert_state("Moonshot", TEST_TICKER)["fingerprint"] == trigger_kinds_fingerprint(MOONSHOT_TRIGGER_KINDS)
            assert _read_alert_state("Crash", TEST_TICKER + "_B")["fingerprint"] == "legacyhash"
            assert _read_alert_state("Macro", TEST_TICKER)["fingerprint"] == "legacyhash"
        finally:
            c = _conn()
            c.execute("DELETE FROM alert_state WHERE ticker = ?", (TEST_TICKER + "_B",))
            c.commit()
            c.close()
