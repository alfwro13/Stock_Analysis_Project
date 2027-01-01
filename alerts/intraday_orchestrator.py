import hashlib
import ipaddress
import re
import time
import logging
import sqlite3
from pathlib import Path
from typing import Any, Dict, FrozenSet, Iterable, List, NamedTuple, Optional, Tuple
from urllib.parse import urlparse
import pandas as pd
from datetime import datetime, timedelta, timezone
from config import load_config, INTRADAY_DIR, HISTORICAL_DIR, PORT, SERVER_URL
from data_sources.health import NOTIFICATION_SOURCE as DATA_SOURCE_HEALTH_ENGINE
from data_sources import lsedata, outage, router
from data_sources.providers import PROVIDERS
from data_sources.types import Dataset
from data_sources.yahoo_engine import yahoo_engine
import time_engine
from markets import markets_engine
from utils import cached_fundamentals_extra, contained_ticker_path, format_currency, is_missing_sector, normalize_ticker, is_daily_bar_still_forming, is_synthetic_ticker, ignored_tickers_set, safe_ticker_filename, write_parquet_atomic
from db.database import get_connection, get_mutual_fund_tickers
from db.helpers import get_intraday_volume_coverage, get_latest_sentiment_scores, get_latest_var, ml_fresh_since, save_intraday_volume_coverage
from constants import ANOMALY_ALERT_MIN_PAST_DAYS, ANOMALY_ALERT_REARM_GAP, FORENSIC_ALERT_ENGINE, HOLDING_LIMIT_REARM_PCT, HOLDING_LIMIT_REFIRE_PCT, INTRADAY_VOLUME_COVERAGE_MAX_CV, INTRADAY_VOLUME_COVERAGE_MIN_SESSIONS, INTRADAY_VOLUME_COVERAGE_SESSIONS
from accounts import accounts_engine
from db.account_store import clear_reached_holding_price_limit, get_all_holding_price_limits, get_accounts
from alerts import price_alert_status
from alerts.crash_engine import CRASH_TRIGGER_KINDS, CrashEngine
from alerts.moonshot_engine import MOONSHOT_TRIGGER_KINDS, MoonshotEngine
from ml.anomaly_engine import AnomalyEngine
from notifications.notification_engine import NOTIFICATION_SOURCES, notify
from markets import market_session_helpers
from markets.live_price_stream import STREAM
from markets.market_pulse_write import BackupPrice, backup_prices, hold_back, store_stream_prices, upsert_live_price
from helpers.percentile_helpers import whole_percent
from helpers.price_history_helpers import pct_from_anchor, previous_settled_close

logger = logging.getLogger(__name__)

# GUI name: "Crash & Moonshot Alerts". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.
_ALERT_SOURCES = {"Crash": "crash_alert", "Moonshot": "moonshot_alert", "Anomaly": "anomaly_alert", "Macro": "macro_yield_alert", "HoldingLimit": "holding_limit_alert", "AtrStopBreach": "risk_orchestrator_stop_breach"}


def holding_limit_fingerprint(limit: float) -> str:
    """alert_state.fingerprint of a fired Position Target alert: the target itself, so an edited target re-arms."""
    return f"target:{limit!r}"


_TRIGGER_KINDS_PREFIX = "kinds:"


def trigger_kinds_fingerprint(kinds: Iterable[str]) -> str:
    """alert_state.fingerprint of a fired Crash/Moonshot alert: the trigger kinds seen since the row last armed, so flipping between them stays quiet."""
    return _TRIGGER_KINDS_PREFIX + ",".join(sorted(set(kinds)))


def anomaly_reason(anomaly: dict) -> str:
    """One sentence for an AnomalyEngine.score_live() answer."""
    percentile, days = anomaly['percentile'], anomaly['days']
    share = f"all of its {days}" if percentile == 1 else f"{whole_percent(percentile)}% of its {days}"
    return (
        f"An unusual day for this ticker: more unusual than {share} past days "
        f"(price {anomaly['daily_return_pct']:+.1f}% today). Unusual does not mean bad."
    )


def stored_trigger_kinds(fingerprint: Optional[str]) -> Optional[FrozenSet[str]]:
    if not fingerprint or not fingerprint.startswith(_TRIGGER_KINDS_PREFIX):
        return None
    return frozenset(k for k in fingerprint[len(_TRIGGER_KINDS_PREFIX):].split(",") if k)


def restamp_trigger_kind_alert_state(cursor: sqlite3.Cursor) -> int:
    """One-off: stamps fired Crash/Moonshot rows with every trigger kind so a kind flip at deploy does not fire; the row's next re-arm resets the set."""
    restamped = 0
    for engine, kinds in (("Crash", CRASH_TRIGGER_KINDS), ("Moonshot", MOONSHOT_TRIGGER_KINDS)):
        cursor.execute(
            "UPDATE alert_state SET fingerprint = ? WHERE engine = ? AND armed = 0",
            (trigger_kinds_fingerprint(kinds), engine),
        )
        restamped += cursor.rowcount
    return restamped


def restamp_holding_limit_alert_state(cursor: sqlite3.Cursor) -> int:
    """One-off: stamps each daily-gate HoldingLimit row with its current target so breached targets stay quiet; drops rows whose target is gone."""
    cursor.execute("SELECT account_id, ticker, low_limit, high_limit FROM holding_price_limits")
    limits = {(str(r["account_id"]), r["ticker"]): r for r in cursor.fetchall()}
    restamped = 0
    for row in cursor.execute("SELECT ticker FROM alert_state WHERE engine = 'HoldingLimit'").fetchall():
        account_id, _, rest = row["ticker"].partition(":")
        ticker, _, direction = rest.rpartition(":")
        lim = limits.get((account_id, ticker))
        limit = lim[f"{direction}_limit"] if lim is not None and direction in ("low", "high") else None
        if limit is None:
            cursor.execute("DELETE FROM alert_state WHERE engine = 'HoldingLimit' AND ticker = ?", (row["ticker"],))
        else:
            cursor.execute(
                "UPDATE alert_state SET fingerprint = ? WHERE engine = 'HoldingLimit' AND ticker = ?",
                (holding_limit_fingerprint(limit), row["ticker"]),
            )
            restamped += 1
    return restamped

_STALE_SECONDS        = 5400   # 90 min: market closed / asset halted circuit breaker
_INTRADAY_BAR_SECONDS = 300     # 5m bar width — Yahoo returns the still-filling current bucket as the last row
_CORP_ACTION_GAP_PCT  = 10.0   # price gap % that triggers a corporate action lookup
_MACRO_YIELD_SURGE_PCT = 1.5   # intraday yield spike % that fires a systemic macro alert
# Last settled close each ticker's coverage fetch was tried for, so a ticker Yahoo or the parquet cannot cover is retried next session rather than every scan.
_coverage_attempted: Dict[str, datetime] = {}
# N alerts × 1 s blocks the APScheduler thread and holds the DB connection; consider a digest for large portfolios.
_DISPATCH_SLEEP_SECONDS = 1


def _source_label(source: str) -> str:
    return PROVIDERS[source].label if source in PROVIDERS else source


class _ActionToday(NamedTuple):
    split: bool
    dividend: float  # per share, in the quote currency


class _FoundAlerts(NamedTuple):
    """(ticker, alert, currency, metadata) per alert to send; holding_limit has the tuples of _check_holding_limits()."""
    crash: list
    moonshot: list
    anomaly: list
    atr_stop_breach: list
    holding_limit: list


def build_stock_url(server_url: str, port: int, ticker: str) -> str:
    """Build stock detail URL; appends port only for IP/localhost, drops it for domain/proxy."""
    base = str(server_url).rstrip('/')
    parsed = urlparse(base if "://" in base else f"http://{base}")
    hostname = parsed.hostname or ""

    is_ip_or_local = hostname == "localhost"
    if not is_ip_or_local:
        try:
            ipaddress.ip_address(hostname)
            is_ip_or_local = True
        except ValueError:
            pass

    has_port = parsed.port is not None

    if is_ip_or_local and not has_port:
        return f"{base}:{port}/stock/{ticker}"
    return f"{base}/stock/{ticker}"


class IntradayOrchestrator:
    """Batches network/disk I/O for the 5-minute intraday scan and feeds context to the quant engines."""
    def __init__(self) -> None:
        self.config = load_config()
        # Instantiate engines with config so they don't reload it internally
        self.crash_engine = CrashEngine(self.config)
        self.moonshot_engine = MoonshotEngine(self.config)
        self.anomaly_engine = AnomalyEngine()
        # Keyed (ticker, date-str) so each ticker is fetched at most once per calendar day.
        self._corp_action_cache: Dict[tuple, _ActionToday] = {}

    def get_portfolio_tickers(self) -> List[str]:
        from accounts.accounts_engine import get_combined_holdings
        try:
            return [
                normalize_ticker(t) for t in get_combined_holdings().keys()
                if not is_synthetic_ticker(t)
            ]
        except Exception:
            logger.error("Failed to load portfolio tickers from accounts engine", exc_info=True)
            return []

    def get_asset_metadata(self, tickers: List[str]) -> Dict[str, Dict[str, Any]]:
        """Fetches currency, ATR stop loss, company name, ML, and Risk metrics in bulk SQLite queries."""
        if not tickers:
            return {}

        conn = None
        try:
            conn = get_connection()
            cursor = conn.cursor()
            placeholders = ','.join('?' for _ in tickers)

            query = f"""
                SELECT s.ticker, s.company_name, s.currency, s.atr_stop_loss, s.last_updated, s.beta,
                       s.quote_type, s.top_holdings, s.sector, ap.industry,
                       CASE WHEN q.ml_scored_at >= ? THEN q.ml_confidence_score END AS ml_confidence_score
                FROM stock_signals s
                LEFT JOIN asset_profiles ap ON ap.ticker = s.ticker
                LEFT JOIN quant_signals q ON s.ticker = q.ticker
                    AND q.date = (SELECT MAX(date) FROM quant_signals WHERE ticker = s.ticker)
                WHERE s.ticker IN ({placeholders})
            """
            cursor.execute(query, [ml_fresh_since(), *tickers])

            rows = cursor.fetchall()
            sentiment = get_latest_sentiment_scores(tickers)
            tail_risk = get_latest_var(tickers)
            metadata = {}
            for row in rows:
                var = tail_risk.get(row['ticker'], {})
                metadata[row['ticker']] = {
                    'company_name': row['company_name'],
                    'currency': row['currency'],
                    'atr_stop_loss': row['atr_stop_loss'],
                    'atr_last_updated': row['last_updated'],
                    'beta': row['beta'],
                    'quote_type': row['quote_type'],
                    'top_holdings': row['top_holdings'],
                    'peer_group': next((g for g in (row['industry'], row['sector']) if not is_missing_sector(g)), None),
                    'long_name': (cached_fundamentals_extra(row['ticker']) or {}).get('long_name') if row['quote_type'] == 'ETF' else None,
                    'ml_confidence_score': row['ml_confidence_score'],
                    'var_95': var.get('var_95'),
                    'cvar_95': var.get('cvar_95'),
                    'sentiment_score': sentiment.get(row['ticker']),
                }
            return metadata
        finally:
            if conn:
                conn.close()

    @staticmethod
    def _condition_fingerprint(reason: str) -> str:
        """Hashes the first 6 alphabetic tokens of reason so price fluctuations don't create spurious new fingerprints."""
        if not reason:
            return "generic"
        tokens = re.findall(r"[A-Za-z]+", reason.upper())
        descriptor = " ".join(tokens[:6])
        # 6 tokens: every distinct Crash/Moonshot trigger diverges within 3–4 words; no collision risk with current vocabulary.
        return hashlib.sha1(descriptor.encode("utf-8"), usedforsecurity=False).hexdigest()[:16]

    def _dedup_settings(self, engine: str) -> Dict[str, float]:
        """Pulls the per-engine dedup knobs with safe fallbacks."""
        if engine == "Crash":
            key = "CRASH_ALERTS"
        elif engine == "Moonshot":
            key = "MOONSHOT_ALERTS"
        elif engine == "Anomaly":
            key = "ANOMALY_ALERTS"
        elif engine == "AIContagion":
            key = "AI_CONTAGION"
        elif engine == "MarketStress":
            key = "MARKET_STRESS_ALERTS"
        elif engine == "TrapMonitor":
            key = "TRAP_MONITOR_ALERTS"
        elif engine == "PairsSpreadMonitor":
            key = "PAIRS_SPREAD_MONITOR_ALERTS"
        elif engine == "PatternDetector":
            key = "PATTERN_DETECTION_ALERTS"
        elif engine in ("PhiCritical", "CorrelationSpike", "AtrStopBreach"):
            key = "RISK_ORCHESTRATOR_ALERTS"
        else:  # Macro and any future engines
            key = "MACRO_ALERTS"
        block = self.config.get("NOTIFICATIONS", {}).get(key, {})
        return {
            "cooldown_minutes": float(block.get("COOLDOWN_MINUTES", 120.0)),
            "retrigger_percent": float(block.get("RETRIGGER_PERCENT", 2.0)),
            "rearm_percent": float(block.get("REARM_PERCENT", 3.0)),
        }

    @staticmethod
    def _touch_alert_state_date(engine: str, ticker: str, today: str, cursor: sqlite3.Cursor) -> None:
        """Bumps state_date to today without touching fingerprint/last_price/armed/last_fired_utc —
        keeps an ongoing, correctly-suppressed condition from aging out of _prune_alert_state's 7-day
        cutoff purely because it hasn't needed to fire again."""
        cursor.execute(
            "UPDATE alert_state SET state_date = ? WHERE engine = ? AND ticker = ?",
            (today, engine, ticker),
        )

    def _evaluate_alert_gate(
        self,
        engine: str,
        ticker: str,
        current_price: Optional[float],
        reason: str,
        conn: sqlite3.Connection,
        kinds: Optional[Iterable[str]] = None,
    ) -> bool:
        """Returns True (suppress) or False (fire): no-prior-state/new-condition/armed→fire; recovery re-arms; cooldown+worsening retriggers; with kinds, only an unseen trigger kind is a new condition."""
        settings = self._dedup_settings(engine)
        fingerprint = self._condition_fingerprint(reason)
        # state_date UTC so rollover is consistent; disagreement with exchange-local session bounds is only outside trading hours.
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

        try:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT fingerprint, last_price, last_fired_utc, armed, state_date "
                "FROM alert_state WHERE engine = ? AND ticker = ?",
                (engine, ticker),
            )
            row = cursor.fetchone()

            # Case 1: never fired before for this ticker/engine.
            if row is None:
                return False  # fire

            # Case 2: a different condition class -> treat as a new event.
            if kinds is not None:
                seen = stored_trigger_kinds(row["fingerprint"])
                if seen is None or not set(kinds) <= seen:
                    return False  # fire
            elif row["fingerprint"] != fingerprint:
                return False  # fire

            # Case 3: same condition and currently armed -> fire.
            if int(row["armed"]) == 1:
                return False  # fire

            # Case 4: same condition, suppressed. Need price to make decisions.
            last_price = row["last_price"]
            if current_price is None or last_price in (None, 0):
                self._touch_alert_state_date(engine, ticker, today, cursor)
                conn.commit()
                return True  # can't compare; stay safe and suppress

            if engine == "TrapMonitor":
                # current_price carries ema_distance (already a signed %) here, not a price —
                # compare the raw point delta rather than a relative pct-of-pct.
                worsened_pct = last_price - current_price
                recovered_pct = current_price - last_price
            else:
                pct_change = (current_price - last_price) / last_price * 100.0
                if engine == "Crash":
                    # Crash: price falling further is worsening; rising back is recovery.
                    worsened_pct = -pct_change
                    recovered_pct = pct_change
                elif engine == "Moonshot":
                    # Moonshot: price rising further is worsening; falling back is recovery.
                    worsened_pct = pct_change
                    recovered_pct = -pct_change
                elif engine == "AtrStopBreach":
                    # current_price here is a real price falling further below the stop is worsening.
                    worsened_pct = -pct_change
                    recovered_pct = pct_change
                elif engine in ("PhiCritical", "CorrelationSpike"):
                    # current_price here carries the PHI score / max correlation value, not a price — rising is worsening.
                    worsened_pct = pct_change
                    recovered_pct = -pct_change
                else:
                    # Macro (yield surge): yield rising further is worsening; falling back is recovery.
                    worsened_pct = pct_change
                    recovered_pct = -pct_change

            # Case 4a: event materially reversed — re-arm for a future breach, stay silent now.
            if recovered_pct >= settings["rearm_percent"]:
                cursor.execute(
                    "UPDATE alert_state SET armed = 1, state_date = ? WHERE engine = ? AND ticker = ?",
                    (today, engine, ticker),
                )
                conn.commit()
                return True  # suppress this scan; re-armed for next genuine breach

            # Case 4b: cooldown elapsed AND material deterioration.
            last_fired = time_engine.parse_stored_utc(row["last_fired_utc"])

            cooldown_ok = (
                last_fired is not None
                and (datetime.now(timezone.utc) - last_fired).total_seconds()
                >= settings["cooldown_minutes"] * 60.0
            )
            if cooldown_ok and worsened_pct >= settings["retrigger_percent"]:
                return False  # fire: enough time passed AND it materially worsened

            # Case 4c: still inside suppression window. Touch state_date so an ongoing-but-unchanged
            # condition is treated as "still live" by _prune_alert_state — otherwise a condition that
            # simply never fires again (because it's genuinely not worsening) goes >7 days without its
            # row being written and gets pruned, and the next scan sees "no prior state" (Case 1) and
            # fires as if brand new even though nothing changed. Found 2026-07-16: this produced a ~weekly
            # repeat of byte-identical Trap Monitor alerts for MSFT/META.
            self._touch_alert_state_date(engine, ticker, today, cursor)
            conn.commit()
            return True

        except Exception as e:
            logger.error("Alert gate evaluation failed for %s/%s: %s", engine, ticker, e)
            return True  # fail safe: suppress rather than risk spamming

    def rearm_recovered_trap(self, ticker: str, ema_distance: Optional[float], conn: sqlite3.Connection) -> bool:
        """Re-arms a fired Trap Monitor alert once its ticker, out of the alert phases, has recovered REARM_PERCENT points: the gate only sees tickers still in one, so it never sees that recovery. Returns True when a row was re-armed."""
        if ema_distance is None:
            return False
        try:
            rearmed = conn.execute(
                "UPDATE alert_state SET armed = 1, state_date = ? "
                "WHERE engine = 'TrapMonitor' AND ticker = ? AND armed = 0 AND ? - last_price >= ?",
                (datetime.now(timezone.utc).strftime("%Y-%m-%d"), ticker, ema_distance, self._dedup_settings("TrapMonitor")["rearm_percent"]),
            ).rowcount
            conn.commit()
            return rearmed > 0
        except Exception as e:
            logger.error("Trap Monitor re-arm failed for %s: %s", ticker, e)
            return False

    def _evaluate_anomaly_gate(self, ticker: str, percentile: float, alert_level: float, conn: sqlite3.Connection) -> bool:
        """Returns True (suppress) or False (fire). Called on every scored scan, also below the alert level: that fall is what re-arms a fired alert, while the price says nothing about how unusual the day is. A re-armed alert still waits for the cooldown."""
        if percentile >= alert_level:
            return not self._anomaly_alert_is_due(ticker, conn)
        try:
            conn.execute(
                "UPDATE alert_state SET armed = CASE WHEN ? <= ? THEN 1 ELSE armed END, state_date = ? WHERE engine = 'Anomaly' AND ticker = ?",
                (percentile, round(alert_level - ANOMALY_ALERT_REARM_GAP, 6), datetime.now(timezone.utc).strftime("%Y-%m-%d"), ticker),
            )
            conn.commit()
        except Exception as e:
            logger.error("Anomaly alert re-arm failed for %s: %s", ticker, e)
        return True

    def _anomaly_alert_is_due(self, ticker: str, conn: sqlite3.Connection) -> bool:
        try:
            cursor = conn.cursor()
            row = cursor.execute(
                "SELECT armed, last_fired_utc FROM alert_state WHERE engine = 'Anomaly' AND ticker = ?", (ticker,)
            ).fetchone()
            if row is None:
                return True
            last_fired = time_engine.parse_stored_utc(row["last_fired_utc"])
            cooldown = timedelta(minutes=self._dedup_settings("Anomaly")["cooldown_minutes"])
            if row["armed"] and (last_fired is None or datetime.now(timezone.utc) - last_fired >= cooldown):
                return True
            self._touch_alert_state_date("Anomaly", ticker, datetime.now(timezone.utc).strftime("%Y-%m-%d"), cursor)
            conn.commit()
        except Exception as e:
            logger.error("Anomaly alert gate evaluation failed for %s: %s", ticker, e)
        return False

    def _evaluate_daily_alert_gate(
        self, engine: str, key: str, conn: sqlite3.Connection, max_per_day: int = 1
    ) -> bool:
        """Returns True (suppress) once this engine/key has fired max_per_day times today (UTC).
        Used only by AIContagion (Rule 19 §3): the user asked for a fixed UTC-day re-arm because a
        rolling COOLDOWN_MINUTES window let alerts drift later each day."""
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        try:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT fire_count, state_date FROM alert_state WHERE engine = ? AND ticker = ?",
                (engine, key),
            )
            row = cursor.fetchone()
            if row is None or row["state_date"] != today:
                return False  # fire: no alerts recorded yet today
            return row["fire_count"] >= max_per_day
        except Exception as e:
            logger.error("Daily alert gate evaluation failed for %s/%s: %s", engine, key, e)
            return True  # fail safe: suppress rather than risk spamming

    def _evaluate_holding_limit_gate(
        self, key: str, direction: str, limit: float, current_price: float, conn: sqlite3.Connection
    ) -> Tuple[bool, Optional[float]]:
        """Rule 19 §4 presence ledger with hysteresis; returns (fire, price of the previous alert for this breach or None)."""
        low = direction == "low"
        breached = current_price <= limit if low else current_price >= limit
        try:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT fingerprint, last_price FROM alert_state WHERE engine = 'HoldingLimit' AND ticker = ?",
                (key,),
            )
            row = cursor.fetchone()
            if row is not None and row["fingerprint"] != holding_limit_fingerprint(limit):
                cursor.execute("DELETE FROM alert_state WHERE engine = 'HoldingLimit' AND ticker = ?", (key,))
                conn.commit()
                row = None
            if row is None:
                return breached, None
            rearm_level = limit * (1 + HOLDING_LIMIT_REARM_PCT) if low else limit * (1 - HOLDING_LIMIT_REARM_PCT)
            if (current_price >= rearm_level) if low else (current_price <= rearm_level):
                cursor.execute("DELETE FROM alert_state WHERE engine = 'HoldingLimit' AND ticker = ?", (key,))
                conn.commit()
                return False, None
            last_price = row["last_price"]
            if breached and last_price is not None:
                refire_level = last_price * (1 - HOLDING_LIMIT_REFIRE_PCT) if low else last_price * (1 + HOLDING_LIMIT_REFIRE_PCT)
                if (current_price <= refire_level) if low else (current_price >= refire_level):
                    return True, last_price
            self._touch_alert_state_date("HoldingLimit", key, datetime.now(timezone.utc).strftime("%Y-%m-%d"), cursor)
            conn.commit()
            return False, None
        except Exception as e:
            logger.error("Position Target alert gate evaluation failed for %s: %s", key, e)
            return False, None

    def record_alert_fired(
        self,
        engine: str,
        ticker: str,
        current_price: Optional[float],
        reason: str,
        conn: sqlite3.Connection,
        fingerprint: Optional[str] = None,
    ) -> None:
        """Stamps last_fired/price/fingerprint and sets armed=0 after a confirmed send; idempotent on (engine, ticker); conn is caller-scoped."""
        if fingerprint is None:
            fingerprint = self._condition_fingerprint(reason)
        _now = datetime.now(timezone.utc)
        now_utc = _now.strftime("%Y-%m-%d %H:%M:%S")
        today = _now.strftime("%Y-%m-%d")

        try:
            cursor = conn.cursor()
            cursor.execute(
                "INSERT INTO alert_state "
                "(engine, ticker, fingerprint, last_price, last_fired_utc, armed, fire_count, state_date) "
                "VALUES (?, ?, ?, ?, ?, 0, 1, ?) "
                "ON CONFLICT(engine, ticker) DO UPDATE SET "
                "  fingerprint=excluded.fingerprint, "
                "  last_price=excluded.last_price, "
                "  last_fired_utc=excluded.last_fired_utc, "
                "  armed=0, "
                "  fire_count=CASE WHEN alert_state.state_date=excluded.state_date "
                "             THEN alert_state.fire_count+1 ELSE 1 END, "
                "  state_date=excluded.state_date",
                (engine, ticker, fingerprint, current_price, now_utc, today),
            )
            conn.commit()
        except Exception as e:
            logger.error("Failed to record alert state for %s/%s: %s", engine, ticker, e)

    @staticmethod
    def _trigger_kinds_to_record(engine: str, ticker: str, kinds: Iterable[str], conn: sqlite3.Connection) -> str:
        """Adds the fired kinds to those stored since the row armed, so only a kind outside the union fires before a re-arm."""
        row = conn.execute(
            "SELECT fingerprint, armed FROM alert_state WHERE engine = ? AND ticker = ?", (engine, ticker)
        ).fetchone()
        seen = set(kinds)
        if row is not None and not int(row["armed"]):
            seen |= stored_trigger_kinds(row["fingerprint"]) or set()
        return trigger_kinds_fingerprint(seen)

    @staticmethod
    def _seconds_since(ts: pd.Timestamp) -> float:
        """Elapsed seconds to now (UTC); treats naive ts as UTC to match yfinance's stripped-zone convention and avoid BST-offset errors."""
        now_utc = pd.Timestamp.now(tz=timezone.utc)
        if ts.tzinfo is not None:
            return (now_utc - ts.tz_convert(timezone.utc)).total_seconds()
        return (now_utc - ts.tz_localize(timezone.utc)).total_seconds()

    def _enabled_price_alerts(self, has_targets: bool) -> Dict[str, str]:
        """{engine: notification label} of the price alerts that are switched on."""
        scheduling, notifications = self.config.get("SCHEDULING", {}), self.config.get("NOTIFICATIONS", {})
        enabled = {
            "Crash": scheduling.get("CRASH_ALERTS", {}).get("ENABLED", False),
            "Moonshot": scheduling.get("MOONSHOT_ALERTS", {}).get("ENABLED", False),
            "Anomaly": notifications.get("ANOMALY_ALERTS", {}).get("ENABLED", False),
            "HoldingLimit": has_targets,
            "AtrStopBreach": notifications.get("RISK_ORCHESTRATOR_ALERTS", {}).get("ENABLED", False),
        }
        return {engine: NOTIFICATION_SOURCES[_ALERT_SOURCES[engine]]["label"] for engine, on in enabled.items() if on}

    def _record_price_coverage(self, tickers: List[str], held: set, frames: Dict[str, pd.DataFrame], metadata: Dict[str, Dict[str, Any]], has_targets: bool, conn: sqlite3.Connection) -> Dict[str, BackupPrice]:
        """Tells price_alert_status which exchanges the scan has prices for, and returns the backup prices of those without. Regular sessions only: the scan's bars hold no pre-market trades, so a US ticker is rightly without a current price before the open."""
        due: Dict[str, List[str]] = {}
        for ticker in tickers:
            exchange = time_engine.ticker_exchange(ticker, metadata.get(ticker, {}).get("currency", "USD"))
            if market_session_helpers.is_quote_settled(exchange):
                due.setdefault(exchange, []).append(ticker)

        def priced(ticker: str) -> bool:
            close = frames[ticker]["Close"].dropna() if ticker in frames and "Close" in frames[ticker].columns else ()
            return len(close) > 0 and self._seconds_since(close.index[-1]) <= _STALE_SECONDS

        enabled = self._enabled_price_alerts(has_targets)
        backups: Dict[str, BackupPrice] = {}

        def find_backup(exchange: str) -> Optional[price_alert_status.BackupUse]:
            hold_back(due[exchange])
            STREAM.await_first_prices()
            prices = backup_prices(due[exchange])
            for ticker, (price, quoted_at) in STREAM.confirmed_moves(due[exchange]).items():
                stored = prices.get(ticker)
                # Finviz was asked for this very scan and has no 15% limit; the move may be half an hour old.
                if stored is not None and stored.source != lsedata.SOURCE:
                    continue
                prices[ticker] = BackupPrice(price, stored.previous_close if stored else None, lsedata.SOURCE, quoted_at)
            if not prices:
                return None
            backups.update(prices)
            on_daily_bars = any(t in held and self._reaches_last_session(self._daily_bars(t, exchange), exchange) for t in prices)
            working = [label for engine, label in enabled.items() if engine == "HoldingLimit" or (engine != "Anomaly" and on_daily_bars)]
            if not working:
                return None
            return price_alert_status.BackupUse(len(prices), sorted({_source_label(p.source) for p in prices.values()}), working, [label for label in enabled.values() if label not in working])

        price_alert_status.record_scan(
            {exchange: price_alert_status.Coverage(len(group), sum(map(priced, group))) for exchange, group in due.items()},
            list(enabled.values()), conn, find_backup)
        return backups

    def _volume_coverage(self, tickers: List[str], metadata: Dict[str, Dict[str, Any]]) -> Dict[str, Optional[float]]:
        """Each ticker's 5m-bar to daily-bar volume ratio, relearned from one bulk 1-month 5m fetch once per settled session of its exchange; a failed fetch keeps the stored ratios."""
        stored = get_intraday_volume_coverage(tickers)
        exchanges = {t: time_engine.ticker_exchange(t, metadata.get(t, {}).get('currency', 'USD')) for t in tickers}
        settled = {ex: time_engine.last_settled_session_close_utc(ex) for ex in set(exchanges.values())}
        stale = [
            t for t in tickers
            if (t not in stored or stored[t][1] is None or stored[t][1] < settled[exchanges[t]])
            and _coverage_attempted.get(t) != settled[exchanges[t]]
        ]
        if stale:
            for t in stale:
                _coverage_attempted[t] = settled[exchanges[t]]
            bars = yahoo_engine.get_intraday(stale, period="1mo", interval="5m")
            rows = []
            for t in stale:
                df5 = bars.get(t)
                if df5 is None or df5.empty or 'Volume' not in df5.columns:
                    continue
                coverage, sessions, dispersion = self._coverage_from_bars(t, df5, exchanges[t])
                rows.append((t, coverage, sessions, dispersion))
                stored[t] = (coverage, None)
            if rows:
                save_intraday_volume_coverage(rows, set(tickers))
        return {t: v[0] for t, v in stored.items()}

    @staticmethod
    def _coverage_from_bars(ticker: str, df5: pd.DataFrame, exchange: str) -> tuple:
        """(median per-session bars/daily ratio or None when too few or too dispersed, matched sessions, ratio std/mean) over the latest sessions in both the 5m bars and the daily parquet."""
        safe_ticker = safe_ticker_filename(ticker)
        hist_path = HISTORICAL_DIR / f"{safe_ticker}.parquet" if safe_ticker else None
        if hist_path is None or not hist_path.exists():
            return None, 0, None
        daily = pd.read_parquet(hist_path, columns=['Volume'])['Volume']
        daily.index = pd.DatetimeIndex(daily.index).date
        index = pd.DatetimeIndex(df5.index)
        if index.tz is None:
            index = index.tz_localize(timezone.utc)
        local_dates = index.tz_convert(time_engine.exchange_tz(exchange)).date
        totals = df5['Volume'].groupby(local_dates).sum()
        totals = totals[totals.index < time_engine.exchange_local_date(exchange)]
        matched = pd.concat([totals.rename('bars'), daily.rename('daily')], axis=1, join='inner')
        matched = matched[(matched['bars'] > 0) & (matched['daily'] > 0)].tail(INTRADAY_VOLUME_COVERAGE_SESSIONS)
        if len(matched) < INTRADAY_VOLUME_COVERAGE_MIN_SESSIONS:
            return None, len(matched), None
        ratios = matched['bars'] / matched['daily']
        dispersion = float(ratios.std(ddof=0) / ratios.mean())
        coverage = float(ratios.median()) if dispersion <= INTRADAY_VOLUME_COVERAGE_MAX_CV else None
        return coverage, len(matched), dispersion

    @staticmethod
    def _projected_volume(
        session_volume: Optional[float], exchange: str, quote_type: Optional[str],
        last_bar_start: pd.Timestamp, coverage: Optional[float],
    ) -> Optional[float]:
        """Full-day volume in daily-bar units, measured to the end of the last 5m bar so a delayed feed (LSE) is not read as a slow day."""
        now_utc = datetime.now(timezone.utc)
        open_t, close_t = time_engine.market_window_utc(exchange)
        session_open = datetime.combine(now_utc.date(), open_t, tzinfo=timezone.utc)
        session_close = datetime.combine(now_utc.date(), close_t, tzinfo=timezone.utc)
        bar_start = last_bar_start.tz_localize(timezone.utc) if last_bar_start.tzinfo is None else last_bar_start.tz_convert(timezone.utc)
        data_through = min(bar_start.to_pydatetime() + timedelta(seconds=_INTRADAY_BAR_SECONDS), now_utc)
        return market_session_helpers.projected_session_volume(
            session_volume, market_session_helpers.volume_curve_key(exchange, quote_type),
            session_open, session_close, data_through, coverage,
        )

    def _settled_close(self, df: pd.DataFrame) -> float:
        """The last row of a 5m bulk fetch is often the still-forming current bucket, whose Close
        is a transient print that can revise substantially once the bucket finishes filling (seen
        on MU: a scan mid-bucket wrote a Close ~5% off the settled value moments later). Mirrors
        the analogous iloc[-2] guard already used for 1m bars in alerts/intraday_bottom_engine.py."""
        if len(df) >= 2 and self._seconds_since(df.index[-1]) < _INTRADAY_BAR_SECONDS:
            return float(df['Close'].iloc[-2])
        return float(df['Close'].iloc[-1])

    def _bulk_change_pct(self, df_bulk: pd.DataFrame, download_list: List[str], ticker: str) -> Optional[float]:
        """Previous-close-to-latest % change for one ticker, sliced from the already-fetched bulk 5m frame; the same reference the crash trigger uses."""
        try:
            if isinstance(df_bulk.columns, pd.MultiIndex):
                if ticker not in df_bulk.columns.get_level_values(0):
                    return None
                m_df = df_bulk[ticker].copy()
            elif 'Close' in df_bulk.columns and len(download_list) == 1:
                m_df = df_bulk.copy()
            else:
                return None

            m_df.dropna(subset=['Close'], inplace=True)
            # 2 bars, not 5 — matches the per-ticker session_open bar-count requirement (line
            # ~716) so a benchmark comparison is available as early in the session as the crash
            # trigger itself can fire, instead of leaving a ~20-minute dead zone after open.
            if len(m_df) < 2 or self._seconds_since(m_df.index[-1]) > _STALE_SECONDS:
                return None

            prev_close = previous_settled_close(ticker, m_df.index[-1].date())
            return pct_from_anchor(self._settled_close(m_df), prev_close)
        except Exception:
            logger.error("Bulk change pct extraction failed for %s", ticker, exc_info=True)
        return None

    def _refresh_account_performance_cache(self) -> None:
        """Rides along on this scan cycle so account performance figures are refreshed server-side
        once, shared by every browser tab that later polls the account detail page, rather than
        each poll re-deriving MWRR/period-returns from scratch."""
        accounts_engine.refresh_all_trading_performance_caches()

    def _prune_alert_state(self, conn: sqlite3.Connection) -> None:
        """Deletes alert_state rows older than 7 days; only delisted/removed tickers accumulate; Data Source Health episodes stay until their source succeeds; the monthly Forensic ledger is kept by its own job; nothing is pruned while a market has no Yahoo prices, because no scan refreshes its rows then; conn is caller-scoped."""
        try:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM alert_state WHERE state_date < date('now', '-7 days') AND engine NOT IN (?, ?) AND NOT EXISTS "
                           "(SELECT 1 FROM alert_state WHERE engine = ? AND armed = 0 AND state_date >= date('now', '-7 days'))", (DATA_SOURCE_HEALTH_ENGINE, FORENSIC_ALERT_ENGINE, price_alert_status.SOURCE))
            pruned = cursor.rowcount
            conn.commit()
            if pruned:
                logger.info("Pruned %d stale alert_state row(s) older than 7 days.", pruned)
        except Exception as e:
            logger.error("Failed to prune alert_state: %s", e)

    def _corporate_action_explains(self, ticker: str, price: float, last_close: float) -> Optional[bool]:
        """Whether a split today, or a dividend worth at least half of the fall, explains the move from the last close; None when no source answered. An ordinary dividend must not silence the alert of a crash on the same day."""
        action = self._corporate_action_today(ticker)
        if action is None:
            return None
        fall = last_close - price
        return action.split or (fall > 0 and action.dividend >= fall / 2)

    def _corporate_action_today(self, ticker: str) -> Optional[_ActionToday]:
        """None when no source answered; what Yahoo, or LSE Data when Yahoo's call fails, reports for today. An answer is kept for the day; when no source answers the next scan asks again, so one failed call cannot let a split through as a crash all day."""
        today_date = datetime.now(timezone.utc).date()
        cache_key = (ticker, today_date.isoformat())
        if cache_key in self._corp_action_cache:
            return self._corp_action_cache[cache_key]

        try:
            fetched = router.get(Dataset.CORPORATE_ACTIONS, ticker, purpose="store")
            if fetched is None:
                logger.warning("No source answered whether %s has a dividend or split today", ticker)
                return None
            today = fetched.value[fetched.value.index.date == today_date] if not fetched.value.empty else fetched.value
            splits, dividends = (today[c].fillna(0.0) if c in today.columns else pd.Series(dtype=float) for c in ("Stock Splits", "Dividends"))
            dividend = float(dividends.sum())
            # Only LSE Data names its unit, which can be pounds for a pence quote; an amount that cannot be converted explains no fall.
            if dividend and fetched.currency:
                dividend *= lsedata.dividend_scale(fetched.currency, accounts_engine.native_currencies([ticker]).get(ticker)) or 0.0
            result = _ActionToday(bool((splits != 0).any()), dividend)
        except Exception:
            logger.error("Failed to check corporate actions for %s", ticker, exc_info=True)
            return None

        self._corp_action_cache[cache_key] = result
        return result

    def _dispatch_alerts(
        self,
        engine: str,
        alert_tuples: list,
        conn: sqlite3.Connection,
        msg_builder,   # (ticker, formatted_price, alert, ml_conf, var, sent, url) -> str
        feed_builder,  # (ticker, formatted_price, alert) -> str
    ) -> None:
        """Runs format→send→record→feed→sleep for each alert; msg_builder/feed_builder carry per-engine formatting differences."""
        for ticker, alert, currency, meta in alert_tuples:
            formatted_price = format_currency(alert['price'], currency) + alert.get('price_note', '')
            url = build_stock_url(SERVER_URL, PORT, ticker)
            # ml_confidence_score 0–100; var_95/cvar_95 are fractions 0–1 (multiply by 100 for display).
            ml_conf = f"{meta.get('ml_confidence_score'):.1f}%" if meta.get('ml_confidence_score') is not None else "N/A"
            var = f"{(meta.get('var_95') * 100):.2f}%" if meta.get('var_95') is not None else "N/A"
            sent = f"{meta.get('sentiment_score'):.3f}" if meta.get('sentiment_score') is not None else "N/A"
            msg = msg_builder(ticker, formatted_price, alert, ml_conf, var, sent, url)
            notify(_ALERT_SOURCES[engine], engine, feed_builder(ticker, formatted_price, alert), nextcloud_text=msg, conn=conn)
            fingerprint = self._trigger_kinds_to_record(engine, ticker, alert['kinds'], conn) if 'kinds' in alert else None
            self.record_alert_fired(engine, ticker, alert['price'], alert['reason'], conn, fingerprint=fingerprint)
            if 'anomaly_reason' in alert:
                self.record_alert_fired("Anomaly", ticker, alert['price'], alert['anomaly_reason'], conn)
            time.sleep(_DISPATCH_SLEEP_SECONDS)

    def _daily_bars(self, ticker: str, exchange: str) -> Optional[pd.DataFrame]:
        """The stored bars of completed sessions: today's, stored while it still forms, is no close to compare a price with."""
        path = contained_ticker_path(HISTORICAL_DIR, ticker, ".parquet")
        if path is None or not Path(path).exists():
            return None
        bars = pd.read_parquet(path)
        bars = bars[bars["Close"].notna() & (bars.index.date < time_engine.exchange_local_date(exchange))]
        return None if bars.empty else bars

    @staticmethod
    def _reaches_last_session(bars: Optional[pd.DataFrame], exchange: str) -> bool:
        """Whether the daily bars hold the last completed session; without it a move of several days would be told as today's."""
        if bars is None or len(bars) < 20:
            return False
        last = time_engine.last_settled_session_close_utc(exchange)
        return bars.index[-1].date() >= time_engine.utc_to_exchange_local(last, exchange).date()

    def _backup_move_note(self, ticker: str, backup: BackupPrice, bars: Optional[pd.DataFrame], bars_current: bool) -> Optional[Tuple[str, bool]]:
        """(what to say beside a backup price, whether a split is ruled out); None when a split or dividend explains the move, so nothing is evaluated."""
        note = f" (backup price from {_source_label(backup.source)})"
        if bars is None:
            return note, False
        last_close = float(bars["Close"].iloc[-1])
        if last_close <= 0:
            return note, False
        restated = bars_current and backup.previous_close and abs(backup.previous_close / last_close - 1) * 100 > _CORP_ACTION_GAP_PCT
        if abs(backup.price / last_close - 1) * 100 <= _CORP_ACTION_GAP_PCT:
            if backup.confirmed_at is None:
                return note, False
            # Bars already restated for a split put the new price near their close while the stored price is still on the old scale.
            today = self._corporate_action_today(ticker)
            return note, bool(bars_current and not restated and today is not None and not today.split)
        action = True if restated else self._corporate_action_explains(ticker, backup.price, last_close)
        if action:
            logger.info("Corporate action likely for %s; suppressing alert evaluation on its backup price.", ticker)
            return None
        if action is None or not bars_current:
            return note + " ⚠️ A share split could explain this move: no source could rule it out.", False
        return note, True

    def _evaluate_on_backup(self, backups: Dict[str, BackupPrice], held: set, metadata: Dict[str, Dict[str, Any]], limits: Dict[str, Dict[int, Dict[str, Optional[float]]]],
                            account_names: Dict[int, str], conn: sqlite3.Connection) -> None:
        """Position Targets for every ticker with a backup price; Crash, Moonshot and ATR stop for a held one whose daily bars reach the last session. Only a confirmed large move is stored as a live price, once a split is ruled out; no target is cleared, and no Yahoo call is made for context."""
        enabled = self._enabled_price_alerts(bool(limits))
        found = _FoundAlerts([], [], [], [], [])
        storable = {}
        for ticker, backup in backups.items():
            try:
                meta = metadata.get(ticker, {})
                currency, price = meta.get("currency"), backup.price
                exchange = time_engine.ticker_exchange(ticker, currency or "USD")
                bars = self._daily_bars(ticker, exchange)
                bars_current = self._reaches_last_session(bars, exchange)
                judged = self._backup_move_note(ticker, backup, bars, bars_current)
                if judged is None:
                    continue
                note, split_ruled_out = judged
                if backup.confirmed_at is not None and split_ruled_out:
                    storable[ticker] = (price, backup.confirmed_at)
                self._check_holding_limits(ticker, price, currency, limits, account_names, conn, found.holding_limit, price_note=note)
                if ticker not in held or not bars_current:
                    continue
                atr_stop = meta.get("atr_stop_loss")
                if "AtrStopBreach" in enabled and atr_stop is not None and price <= atr_stop:
                    reason = f"ATR STOP BREACH {ticker}"
                    if not self._evaluate_alert_gate("AtrStopBreach", ticker, price, reason, conn):
                        found.atr_stop_breach.append((ticker, {"price": price, "reason": reason, "price_note": note, "formatted_atr_stop": format_currency(atr_stop, currency)}, currency, meta))
                now = pd.Timestamp.now(tz=timezone.utc).tz_localize(None)
                combined = pd.concat([bars[["Close"]], pd.DataFrame({"Close": [price]}, index=[now])])
                for engine, evaluate, alerts in (
                    ("Crash", lambda: self.crash_engine.evaluate(ticker, price, combined, meta, bars), found.crash),
                    ("Moonshot", lambda: self.moonshot_engine.evaluate(ticker, price, combined, meta, bars), found.moonshot),
                ):
                    alert = evaluate() if engine in enabled else None
                    if alert and not self._evaluate_alert_gate(engine, ticker, price, alert["reason"], conn, kinds=alert["kinds"]):
                        alert.pop("context", None)
                        alert["price_note"] = note
                        alerts.append((ticker, alert, currency, meta))
            except Exception:
                logger.error("Error processing %s on its backup price", ticker, exc_info=True)
        self._dispatch_all(found, conn)
        if storable:
            conn.commit()  # the store below writes on its own connection
            try:
                store_stream_prices(storable, confirmed=True)
            except Exception:
                logger.error("Storing confirmed large moves failed", exc_info=True)

    def _dispatch_all(self, found: "_FoundAlerts", conn: sqlite3.Connection) -> None:
        self._dispatch_alerts(
            "Crash",
            found.crash,
            conn,
            lambda t, p, a, ml, v, s, u: (
                f"🚨 **INTRADAY CRASH ALERT: {t}** 🚨\n\n"
                f"**Price:** {p}\n"
                f"**Trigger:** {a['reason']}\n\n"
                f"📊 **Context:**\n"
                f"• ML Confidence (not proven): {ml}\n"
                f"• Downside Log-Return VaR: {v}\n"
                f"• NLP Sentiment: {s}\n\n"
                f"🔗 [View Breakdown]({u})"
            ),
            lambda t, p, a: (
                f"**Price:** {p} | Intraday Alert triggered for {t}. Reason: {a['reason']}"
            ),
        )
        self._dispatch_alerts(
            "Moonshot",
            found.moonshot,
            conn,
            lambda t, p, a, ml, v, s, u: (
                f"🚀 **MOONSHOT ALERT: {t}** 🚀\n\n"
                f"**Price:** {p}\n"
                f"**Trigger:** {a['reason']}\n\n"
                + "".join(f"⚠️ *{c}*\n" for c in a.get('cautions', []))
                + f"\n📊 **Context:**\n"
                f"• ML Confidence (not proven): {ml}\n"
                f"• Value at Risk (95%): {v}\n"
                f"• NLP Sentiment: {s}\n\n"
                f"🔗 [View Breakdown]({u})"
            ),
            lambda t, p, a: (
                f"**Price:** {p} | Moonshot triggered for {t}. Reason: {a['reason']}"
            ),
        )
        self._dispatch_alerts(
            "Anomaly",
            found.anomaly,
            conn,
            lambda t, p, a, ml, v, s, u: (
                f"⚠️ **ANOMALY ALERT: {t}** ⚠️\n\n"
                f"**Price:** {p}\n"
                f"**Anomaly Score:** {a['reason']}\n\n"
                f"📊 **Context:**\n"
                f"• ML Confidence (not proven): {ml}\n"
                f"• Downside Log-Return VaR: {v}\n"
                f"• NLP Sentiment: {s}\n\n"
                f"🔗 [View Breakdown]({u})"
            ),
            lambda t, p, a: (
                f"{t} at {p}: {a['reason']}"
            ),
        )
        self._dispatch_alerts(
            "AtrStopBreach",
            found.atr_stop_breach,
            conn,
            lambda t, p, a, ml, v, s, u: (
                f"🛑 **ATR STOP BREACHED: {t}** 🛑\n\n"
                f"**Price:** {p}\n"
                f"**Stop:** {a['formatted_atr_stop']}\n\n"
                f"🔗 [View Position]({u})"
            ),
            lambda t, p, a: (
                f"{t}: ATR stop of {a['formatted_atr_stop']} breached — current price {p}."
            ),
        )
        self._dispatch_holding_limit_alerts(found.holding_limit, conn)

    @staticmethod
    def _compute_target_only_tickers(held_set: set, holding_limits_by_ticker: Dict[str, Dict[int, Dict[str, Optional[float]]]]) -> List[str]:
        """Tickers with an active low/high target that aren't in held_set — e.g. a Watchlist-only
        ticker with a target set from the Stock Detail page's Position Targets box. Kept out of
        the main portfolio ticker list so they never enter Crash/Moonshot/Anomaly evaluation."""
        return sorted(t for t in holding_limits_by_ticker.keys() if t not in held_set)

    def _check_holding_limits(
        self,
        ticker: str,
        current_price: float,
        currency: Optional[str],
        holding_limits_by_ticker: Dict[str, Dict[int, Dict[str, Optional[float]]]],
        account_names: Dict[int, str],
        conn: sqlite3.Connection,
        alerts_to_send: list,
        price_note: Optional[str] = None,
    ) -> None:
        """Shared by the main portfolio loop and the target-only loop (e.g. watchlist tickers with
        a target but no holding) so the price-target check itself is never duplicated. `price_note`
        marks a backup price, which alerts but never clears a target: Yahoo's next price does that."""
        ticker_limits = holding_limits_by_ticker.get(ticker)
        if not ticker_limits:
            return
        for account_id, lim in ticker_limits.items():
            # account_names only holds active accounts, so absence here means skip.
            account_name = account_names.get(account_id)
            if account_name is None:
                continue
            for direction in ("low", "high"):
                limit = lim.get(f"{direction}_limit")
                if limit is None:
                    continue
                key = f"{account_id}:{ticker}:{direction}"
                breached = current_price <= limit if direction == "low" else current_price >= limit
                if breached and price_note is None and lim.get(f"{direction}_reset_on_reach"):
                    alerted = conn.execute(
                        "SELECT 1 FROM alert_state WHERE engine = 'HoldingLimit' AND ticker = ? AND fingerprint = ?",
                        (key, holding_limit_fingerprint(limit)),
                    ).fetchone()
                    alerts_to_send.append((key, account_id, ticker, account_name, direction, limit, current_price, currency, None,
                                           "reached_earlier" if alerted else "reached", None))
                    continue
                fire, previous_price = self._evaluate_holding_limit_gate(key, direction, limit, current_price, conn)
                if fire:
                    alerts_to_send.append((key, account_id, ticker, account_name, direction, limit, current_price, currency, previous_price, None, price_note))

    def _dispatch_holding_limit_alerts(self, alert_tuples: list, conn: sqlite3.Connection) -> None:
        """Position Targets: keys alert_state on a composite account_id:ticker:direction since targets are per-account; a reset target is cleared after its alert."""
        for key, account_id, ticker, account_name, direction, limit_price, current_price, currency, previous_price, reset, price_note in alert_tuples:
            formatted_limit = format_currency(limit_price, currency)
            formatted_price = format_currency(current_price, currency) + (price_note or "")
            url = build_stock_url(SERVER_URL, PORT, ticker)
            label = "Low Target" if direction == "low" else "High Target"
            reason = "LOW TARGET REACHED" if direction == "low" else "HIGH TARGET REACHED"
            if reset == "reached_earlier":
                title = f"{label} Cleared: {ticker}"
                feed_msg = (
                    f"{ticker} ({account_name}): {label} of {formatted_limit} was reached earlier and is now cleared "
                    f"(Reset when reached) — current price {formatted_price}."
                )
                extra_line = "**Target cleared** (reached earlier; Reset when reached)\n"
            elif reset == "reached":
                title = f"{label} Reached: {ticker}"
                feed_msg = (
                    f"{ticker} ({account_name}): {label} of {formatted_limit} reached — current price {formatted_price}. "
                    f"Target cleared (Reset when reached)."
                )
                extra_line = "**Target cleared** (Reset when reached)\n"
            elif previous_price is None:
                title = f"{label} Reached: {ticker}"
                feed_msg = f"{ticker} ({account_name}): {label} of {formatted_limit} reached — current price {formatted_price}."
                extra_line = ""
            else:
                formatted_previous = format_currency(previous_price, currency)
                move_pct = abs(current_price / previous_price - 1) * 100
                title = f"{label} Still Breached: {ticker}"
                feed_msg = (
                    f"{ticker} ({account_name}): still beyond its {label} of {formatted_limit} — current price "
                    f"{formatted_price}, {move_pct:.1f}% beyond the last alert at {formatted_previous}."
                )
                extra_line = f"**Last Alert Price:** {formatted_previous} ({move_pct:.1f}% further)\n"
            msg = (
                f"🎯 **{title}** ({account_name})\n\n"
                f"**Target:** {formatted_limit}\n"
                f"**Current Price:** {formatted_price}\n"
                f"{extra_line}\n"
                f"🔗 [View Position]({url})"
            )
            notify(_ALERT_SOURCES["HoldingLimit"], "HoldingLimit", feed_msg, nextcloud_text=msg, conn=conn)
            if reset:
                self._clear_reached_target(key, account_id, ticker, direction, limit_price, f"{label} reached", conn)
            else:
                self.record_alert_fired("HoldingLimit", key, current_price, reason, conn, fingerprint=holding_limit_fingerprint(limit_price))
            time.sleep(_DISPATCH_SLEEP_SECONDS)

    @staticmethod
    def _clear_reached_target(
        key: str, account_id: int, ticker: str, direction: str, limit: float, reason: str, conn: sqlite3.Connection
    ) -> None:
        """Clears the limit and its alert_state row in one commit, so the same target set again later alerts again."""
        try:
            cursor = conn.cursor()
            clear_reached_holding_price_limit(cursor, account_id, ticker, direction, limit, reason)
            cursor.execute("DELETE FROM alert_state WHERE engine = 'HoldingLimit' AND ticker = ?", (key,))
            conn.commit()
        except Exception as e:
            conn.rollback()
            logger.error("Failed to clear reached Position Target %s: %s", key, e)

    def run(self) -> None:
        # Opened here (not in __init__) so it is always on the correct APScheduler worker thread.
        conn = get_connection()
        try:
            self._run(conn)
            # After the scan, which gives each row still in use today's date. During an outage no scan does that.
            if outage.current() is None:
                self._prune_alert_state(conn)
        finally:
            conn.close()

    def _run(self, conn: sqlite3.Connection) -> None:
        logger.info("Scan initiated.")
        
        # START_TIME/END_TIME are entered in the Settings UI as USER_TIMEZONE wall-clock time (matching the
        # scheduler's own trigger in that zone), so they must be localized before comparing to UTC now.
        # When absent, derive from HOME_EXCHANGE via time_engine, which already returns UTC.
        sched_cfg = self.config.get("SCHEDULING", {}).get("INTRADAY_SCAN", {})
        today = datetime.now(timezone.utc).date()

        try:
            if sched_cfg.get("START_TIME") and sched_cfg.get("END_TIME"):
                user_tz = time_engine.get_user_tz()
                start_time = datetime.combine(today, datetime.strptime(sched_cfg["START_TIME"], "%H:%M").time(), tzinfo=user_tz).astimezone(timezone.utc).time().replace(tzinfo=None)
                end_time = datetime.combine(today, datetime.strptime(sched_cfg["END_TIME"], "%H:%M").time(), tzinfo=user_tz).astimezone(timezone.utc).time().replace(tzinfo=None)
            else:
                start_time, end_time = time_engine.market_window_utc()
            now = datetime.now(timezone.utc).time().replace(second=0, microsecond=0, tzinfo=None)  # a run due at the end minute starts some ms later
            if not (start_time <= now <= end_time):
                logger.info("Outside active bounds (%s-%s UTC). Aborted.", start_time, end_time)
                return
        except (ValueError, TypeError) as e:
            logger.error("Invalid schedule time config (%s): %s", sched_cfg, e)
            return

        tickers = self.get_portfolio_tickers()
        ignored = ignored_tickers_set(self.config)
        mutual_funds = get_mutual_fund_tickers(tickers)

        tickers = [t for t in tickers if t not in ignored and t not in mutual_funds]

        holding_limits_by_ticker: Dict[str, Dict[int, Dict[str, Optional[float]]]] = {}
        for (account_id, lim_ticker), lim in get_all_holding_price_limits(with_reset=True).items():
            if lim.get("low_limit") is None and lim.get("high_limit") is None:
                continue
            holding_limits_by_ticker.setdefault(lim_ticker, {})[account_id] = lim

        # A ticker with a target set (e.g. via the Watchlist row on the Stock Detail page) but not
        # actually held must still be scanned for the price-target check — but deliberately does
        # NOT join `tickers` itself, so it stays out of Crash/Moonshot/Anomaly evaluation below.
        held_set = set(tickers)
        target_only_tickers = self._compute_target_only_tickers(held_set, holding_limits_by_ticker)

        if not tickers and not target_only_tickers:
            logger.warning("No valid portfolio items found for intraday scan.")
            return

        metadata = self.get_asset_metadata(sorted(held_set | set(target_only_tickers)))
        account_names = {acc["id"]: acc["name"] for acc in get_accounts()}

        # Resolve, up front, which registry index (if any) each ETF's cached top holdings map
        # to, so it can be fetched in the same bulk call rather than crash_engine hitting Yahoo
        # per-alert. Non-ETFs and ETFs with no/unresolvable cached holdings contribute nothing.
        etf_benchmark_tickers: set = set()
        for t in tickers:
            resolved = markets_engine.resolve_etf_benchmark(metadata.get(t, {}))
            if resolved:
                etf_benchmark_tickers.add(resolved['ticker'])

        # SPY fetched here once so crash_engine never needs a per-scan HTTP call
        macro_tickers = ["^TYX", "SPY"]
        benchmark_index_tickers = sorted(etf_benchmark_tickers - set(macro_tickers))
        spy_change_pct: Optional[float] = None
        benchmark_changes: Dict[str, float] = {}
        download_list = sorted(set(tickers + target_only_tickers + macro_tickers + benchmark_index_tickers))
        
        logger.info("Performing bulk YF 5m fetch for %d assets & macro benchmarks.", len(download_list))
        ticker_dfs = yahoo_engine.get_intraday(download_list, period="1d", interval="5m")
        backups = self._record_price_coverage(tickers + target_only_tickers, held_set, ticker_dfs, metadata, bool(holding_limits_by_ticker), conn)
        if backups:
            self._evaluate_on_backup(backups, held_set, metadata, holding_limits_by_ticker, account_names, conn)
        if not ticker_dfs:
            logger.warning("Bulk intraday download returned no data.")
            return

        df_bulk = pd.concat(
            {t: df for t, df in ticker_dfs.items()},
            axis=1,
        )
        if df_bulk.empty:
            logger.warning("Bulk download returned empty DataFrame.")
            return

        for m_ticker in macro_tickers:
            try:
                if isinstance(df_bulk.columns, pd.MultiIndex):
                    if m_ticker not in df_bulk.columns.get_level_values(0):
                        continue
                    m_df = df_bulk[m_ticker].copy()
                else:
                    if 'Close' not in df_bulk.columns:
                        continue
                    if len(download_list) == 1:
                        m_df = df_bulk.copy()
                    else:
                        logger.warning(
                            "Flat columns from bulk fetch with %d tickers requested; "
                            "cannot map macro ticker %s reliably. Skipping macro eval.",
                            len(download_list), m_ticker,
                        )
                        continue
                    
                m_df.dropna(subset=['Close'], inplace=True)
                if len(m_df) < 5: 
                    continue

                if self._seconds_since(m_df.index[-1]) > _STALE_SECONDS:
                    continue
                
                m_open = float(m_df['Close'].iloc[0])
                m_curr = self._settled_close(m_df)

                if m_open > 0:
                    m_spike = ((m_curr - m_open) / m_open) * 100.0

                    if m_ticker == "SPY":
                        continue

                    # If yield spikes more than 1.5% intraday, it's a systemic shock
                    reason_macro = f"YIELD SURGE {m_ticker}"
                    if m_spike >= _MACRO_YIELD_SURGE_PCT and not self._evaluate_alert_gate(
                        "Macro", m_ticker, m_curr, reason_macro, conn
                    ):
                        name = "US 30Y Treasury" if m_ticker == "^TYX" else "UK 10Y Gilt"
                        msg = (
                            f"🚨 **SYSTEMIC MACRO ALERT: {name} SURGING** 🚨\n\n"
                            f"**Current Yield:** {m_curr:.3f}%\n"
                            f"**Intraday Spike:** +{m_spike:.2f}%\n\n"
                            f"⚠️ The cost of capital is experiencing a violent intraday shock. "
                            f"Expect immediate severe valuation compression across high-multiple and tech equities. "
                            f"Risk-Off environment detected."
                        )
                        notify(
                            _ALERT_SOURCES["Macro"],
                            "Macro",
                            f"Systemic Yield Surge detected on {m_ticker} (+{m_spike:.2f}%)",
                            nextcloud_text=msg,
                            conn=conn,
                        )
                        self.record_alert_fired("Macro", m_ticker, m_curr, reason_macro, conn)
            except Exception:
                logger.error("Macro eval failed for %s", m_ticker, exc_info=True)

        for bench_ticker in [*benchmark_index_tickers, "SPY"]:
            pct = self._bulk_change_pct(df_bulk, download_list, bench_ticker)
            if pct is not None:
                benchmark_changes[bench_ticker] = pct
        spy_change_pct = benchmark_changes.get("SPY")

        peer_changes: Dict[str, Dict[str, float]] = {}
        for t in tickers:
            group = metadata.get(t, {}).get('peer_group')
            if not group:
                continue
            pct = self._bulk_change_pct(df_bulk, download_list, t)
            if pct is not None:
                peer_changes.setdefault(group, {})[t] = pct

        # Inject pre-fetched SPY change + resolved ETF benchmark changes so crash_engine never
        # makes its own per-crash HTTP call
        self.crash_engine.spy_change_pct = spy_change_pct
        self.crash_engine.benchmark_changes = benchmark_changes
        self.crash_engine.peer_changes = peer_changes

        found = _FoundAlerts([], [], [], [], [])
        crash_alerts_to_send, moonshot_alerts_to_send, anomaly_alerts_to_send, atr_stop_breach_alerts_to_send, holding_limit_alerts_to_send = found

        # Check correct config paths for enablement (SCHEDULING, not NOTIFICATIONS)
        crash_enabled = self.config.get("SCHEDULING", {}).get("CRASH_ALERTS", {}).get("ENABLED", False)
        moonshot_enabled = self.config.get("SCHEDULING", {}).get("MOONSHOT_ALERTS", {}).get("ENABLED", False)
        anomaly_cfg = self.config.get("NOTIFICATIONS", {}).get("ANOMALY_ALERTS", {})
        anomaly_enabled = anomaly_cfg.get("ENABLED", False)
        anomaly_min_percentile = round(float(anomaly_cfg.get("MIN_PERCENTILE", 0.98)), 6)
        risk_orch_alerts_enabled = self.config.get("NOTIFICATIONS", {}).get("RISK_ORCHESTRATOR_ALERTS", {}).get("ENABLED", False)
        volume_coverage = self._volume_coverage(tickers, metadata) if (crash_enabled or moonshot_enabled or anomaly_enabled) else {}

        for ticker in tickers:
            safe_ticker = safe_ticker_filename(ticker)
            if not safe_ticker:
                logger.warning("Skipping intraday scan for unsafe ticker %r.", ticker)
                continue
            try:
                # Robust MultiIndex handling to prevent yfinance stripping bugs when mixing US/UK markets
                if isinstance(df_bulk.columns, pd.MultiIndex):
                    if ticker not in df_bulk.columns.get_level_values(0):
                        continue
                    df_intraday = df_bulk[ticker].copy()
                else:
                    if 'Close' not in df_bulk.columns:
                        continue
                    df_intraday = df_bulk.copy()

                if 'Close' in df_intraday.columns:
                    df_intraday.dropna(subset=['Close'], inplace=True)
                if len(df_intraday) < 2:
                    continue

                if self._seconds_since(df_intraday.index[-1]) > _STALE_SECONDS:
                    df_intraday.index = df_intraday.index.tz_localize(None)
                    write_parquet_atomic(df_intraday, INTRADAY_DIR / f"{safe_ticker}_intraday.parquet")
                    continue

                # Strip TZ before index arithmetic; parquet write deferred until after history validation.
                df_intraday.index = df_intraday.index.tz_localize(None)

                current_price = self._settled_close(df_intraday)
                session_open = float(df_intraday['Open'].iloc[0]) if 'Open' in df_intraday.columns else None

                asset_meta = metadata.get(ticker, {})
                currency = asset_meta.get('currency')
                ticker_exchange = time_engine.ticker_exchange(ticker, asset_meta.get('currency', 'USD'))
                if not market_session_helpers.is_quote_settled(ticker_exchange, include_premarket=(ticker_exchange == "NYSE")):
                    logger.debug("%s — %s quote not yet settled, skipping this cycle.", ticker, ticker_exchange)
                    continue

                hist_path = HISTORICAL_DIR / f"{safe_ticker}.parquet"
                if not hist_path.exists():
                    continue

                df_hist = pd.read_parquet(hist_path)
                # NaN last-close propagates into df_combined as prev_close, silently poisoning pct comparisons.
                df_hist = df_hist[df_hist['Close'].notna()]
                if df_hist.empty or len(df_hist) < 20:
                    continue

                write_parquet_atomic(df_intraday, INTRADAY_DIR / f"{safe_ticker}_intraday.parquet")

                last_hist_close = df_hist['Close'].iloc[-1]
                # A mid-session refresh can leave today's own still-forming bar as the parquet's last row.
                if is_daily_bar_still_forming(df_hist.index[-1].date(), df_intraday.index[-1].date()) and len(df_hist) >= 2:
                    last_hist_close = df_hist['Close'].iloc[-2]
                if last_hist_close > 0:
                    upsert_live_price(ticker, metadata.get(ticker, {}).get('company_name') or ticker, current_price, float(last_hist_close), conn=conn)
                    raw_gap_pct = abs((current_price - last_hist_close) / last_hist_close) * 100.0
                    if raw_gap_pct > _CORP_ACTION_GAP_PCT:
                        conn.commit()  # the check may wait on the network; the write lock must not wait with it
                        if self._corporate_action_explains(ticker, current_price, float(last_hist_close)):
                            logger.info("Corporate action detected for %s; suppressing alert evaluation.", ticker)
                            continue

                latest_dt = df_intraday.index[-1]
                latest_date_only = latest_dt.normalize()
                hist_last_date_only = df_hist.index[-1].normalize()
                
                if hist_last_date_only == latest_date_only:
                    df_combined = df_hist[['Close']].copy()
                    df_combined.loc[df_hist.index[-1], 'Close'] = current_price
                else:
                    new_row = pd.DataFrame({'Close': [current_price]}, index=[latest_dt])
                    df_combined = pd.concat([df_hist[['Close']], new_row])
                    df_combined.sort_index(inplace=True)

                self._check_holding_limits(
                    ticker, current_price, currency, holding_limits_by_ticker,
                    account_names, conn, holding_limit_alerts_to_send,
                )

                if risk_orch_alerts_enabled:
                    atr_stop = asset_meta.get("atr_stop_loss")
                    if atr_stop is not None and current_price <= atr_stop:
                        reason = f"ATR STOP BREACH {ticker}"
                        if not self._evaluate_alert_gate("AtrStopBreach", ticker, current_price, reason, conn):
                            atr_stop_breach_alerts_to_send.append(
                                (ticker, {"price": current_price, "reason": reason,
                                          "formatted_atr_stop": format_currency(atr_stop, currency)}, currency, asset_meta)
                            )

                session_volume = float(df_intraday['Volume'].sum()) if 'Volume' in df_intraday.columns else None
                projected_volume = self._projected_volume(
                    session_volume, ticker_exchange, asset_meta.get('quote_type'),
                    df_intraday.index[-1], volume_coverage.get(ticker),
                )

                coverage = volume_coverage.get(ticker)
                crash_session_volume = session_volume / coverage if session_volume is not None and coverage and coverage > 0 else None

                if crash_enabled:
                    crash_alert = self.crash_engine.evaluate(
                        ticker, current_price, df_combined, asset_meta, df_hist, session_open,
                        crash_session_volume, projected_volume,
                    )
                    if crash_alert and not self._evaluate_alert_gate(
                        "Crash", ticker, current_price, crash_alert.get("reason", ""), conn, kinds=crash_alert["kinds"]
                    ):
                        self.crash_engine.add_context(crash_alert)
                        crash_alerts_to_send.append((ticker, crash_alert, currency, asset_meta))

                if moonshot_enabled:
                    moonshot_alert = self.moonshot_engine.evaluate(
                        ticker, current_price, df_combined, asset_meta, df_hist, projected_volume
                    )
                    if moonshot_alert and not self._evaluate_alert_gate(
                        "Moonshot", ticker, current_price, moonshot_alert.get("reason", ""), conn, kinds=moonshot_alert["kinds"]
                    ):
                        moonshot_alerts_to_send.append((ticker, moonshot_alert, currency, asset_meta))

                if anomaly_enabled and projected_volume is not None:
                    try:
                        anomaly = self.anomaly_engine.score_live(ticker, df_hist, current_price, projected_volume, latest_dt)
                        if anomaly is not None:
                            try:
                                conn.execute(
                                    "UPDATE quant_signals SET anomaly_score = ? WHERE ticker = ? AND date = ?",
                                    (anomaly['percentile'], ticker, latest_dt.strftime("%Y-%m-%d")),
                                )
                                conn.commit()
                            except Exception as db_err:
                                logger.warning("anomaly_score DB write failed for %s: %s", ticker, db_err)

                            if anomaly['days'] >= ANOMALY_ALERT_MIN_PAST_DAYS:
                                reason = anomaly_reason(anomaly)
                                crash_alert = next((alert for t, alert, *_ in crash_alerts_to_send if t == ticker), None)
                                if crash_alert is not None and anomaly['percentile'] >= anomaly_min_percentile:
                                    crash_alert['reason'] += f"\n🤖 *Anomaly Score:* {reason}"
                                    crash_alert['anomaly_reason'] = reason
                                elif not self._evaluate_anomaly_gate(ticker, anomaly['percentile'], anomaly_min_percentile, conn):
                                    anomaly_alerts_to_send.append(
                                        (ticker, {'price': current_price, 'reason': reason}, currency, asset_meta)
                                    )
                    except Exception:
                        logger.error("Anomaly evaluation failed for %s", ticker, exc_info=True)

            except Exception:
                logger.error("Error processing %s", ticker, exc_info=True)

        for ticker in target_only_tickers:
            try:
                if isinstance(df_bulk.columns, pd.MultiIndex):
                    if ticker not in df_bulk.columns.get_level_values(0):
                        continue
                    df_intraday = df_bulk[ticker].copy()
                else:
                    if 'Close' not in df_bulk.columns:
                        continue
                    df_intraday = df_bulk.copy()

                if 'Close' in df_intraday.columns:
                    df_intraday.dropna(subset=['Close'], inplace=True)
                if df_intraday.empty:
                    continue

                df_intraday.index = df_intraday.index.tz_localize(None)
                if self._seconds_since(df_intraday.index[-1]) > _STALE_SECONDS:
                    continue

                current_price = self._settled_close(df_intraday)
                asset_meta = metadata.get(ticker, {})
                currency = asset_meta.get('currency')
                ticker_exchange = time_engine.ticker_exchange(ticker, asset_meta.get('currency', 'USD'))
                if not market_session_helpers.is_quote_settled(ticker_exchange, include_premarket=(ticker_exchange == "NYSE")):
                    logger.debug("%s — %s quote not yet settled, skipping this cycle.", ticker, ticker_exchange)
                    continue

                self._check_holding_limits(
                    ticker, current_price, currency, holding_limits_by_ticker,
                    account_names, conn, holding_limit_alerts_to_send,
                )
            except Exception:
                logger.error("Error processing target-only ticker %s", ticker, exc_info=True)

        self._dispatch_all(found, conn)

        self._refresh_account_performance_cache()

        logger.info(
            "Scan complete. Dispatched %d crashes, %d moonshots, %d anomalies, %d holding-limit alerts.",
            len(crash_alerts_to_send), len(moonshot_alerts_to_send), len(anomaly_alerts_to_send),
            len(holding_limit_alerts_to_send),
        )

if __name__ == "__main__":
    try:
        engine = IntradayOrchestrator()
        engine.run()
    except Exception:
        logger.critical("Orchestrator failed to start.", exc_info=True)
        raise