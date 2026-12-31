# GUI name: "Price Alerts Off". Part of Crash & Moonshot Alerts; canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.
import logging
import sqlite3
from datetime import datetime, timezone
from typing import Callable, Dict, List, NamedTuple, Optional

from constants import PRICE_ALERT_BLIND_SCANS, PRICE_ALERT_MIN_TICKERS
from notifications.notification_engine import notify

logger = logging.getLogger(__name__)

SOURCE = "price_alerts_off"
_OFF, _BACKUP = "off", "backup"
_MARKET_NAMES = {"NYSE": "US", "LSE": "London"}


class Coverage(NamedTuple):
    """Tickers of one exchange whose market is open, and how many of them the scan has a current Yahoo price for."""
    due: int
    priced: int


class BackupUse(NamedTuple):
    """What the stored backup prices of one exchange still cover."""
    priced: int
    sources: List[str]
    working: List[str]
    paused: List[str]


def _blind_exchanges(coverage: Dict[str, Coverage]) -> List[str]:
    """Exchanges without any price. One or two thin tickers can go hours without a trade, so a small group counts only when no open exchange has a price."""
    judged = [c for c in coverage.values() if c.due]
    all_blind = not any(c.priced for c in judged) and sum(c.due for c in judged) >= PRICE_ALERT_MIN_TICKERS
    return [exchange for exchange, c in coverage.items() if c.due and not c.priced and (all_blind or c.due >= PRICE_ALERT_MIN_TICKERS)]


def _text(market: str, blind: int, due: int, alerts: List[str], use: Optional[BackupUse]) -> str:
    if use is None:
        return (f"Price alerts are off for {market} tickers: the last {blind} scans found no current price for any of the {due} tickers. "
                f"Until prices return, a fall, a rise or a reached target sends no alert. Affected: {', '.join(alerts)}.")
    paused = f" Off until then: {', '.join(use.paused)}." if use.paused else ""
    return (f"Price alerts for {market} tickers run on backup prices from {' and '.join(use.sources)}: Yahoo Finance gave none in the last {blind} scans. "
            f"{use.priced} of the {due} tickers have a backup price; the others send no alert. Working: {', '.join(use.working)}.{paused} "
            "A target reached at a backup price sends an alert and stays set until Yahoo Finance returns.")


def _record_exchange(exchange: str, cover: Coverage, blind: bool, alerts: List[str], find_backup: Callable[[str], Optional[BackupUse]], conn: sqlite3.Connection) -> None:
    row = conn.execute("SELECT fire_count, armed, fingerprint FROM alert_state WHERE engine = ? AND ticker = ?", (SOURCE, exchange)).fetchone()
    market = _MARKET_NAMES.get(exchange, exchange)
    told_before = row is not None and not row["armed"]
    if cover.priced:
        if told_before:
            notify(SOURCE, "Info", f"Price alerts for {market} tickers are back on: the last scan found a current Yahoo Finance price for {cover.priced} of the {cover.due} tickers.", conn=conn)
        if row is not None:
            conn.execute("DELETE FROM alert_state WHERE engine = ? AND ticker = ?", (SOURCE, exchange))
            conn.commit()
        return
    if not blind:
        return
    scans = (row["fire_count"] if row is not None else 0) + 1
    # fingerprint = the state last told and for how many scans in a row another one has held since
    told, _, held = (row["fingerprint"] or "").partition(":") if told_before else ("", "", "")
    changed = 0
    now = datetime.now(timezone.utc)
    fired_at = None
    if scans >= PRICE_ALERT_BLIND_SCANS:
        use = find_backup(exchange)
        state = _BACKUP if use is not None else _OFF
        changed = int(held or 0) + 1 if state != told else 0
        if not told or changed >= PRICE_ALERT_BLIND_SCANS:
            notify(SOURCE, "Warning", _text(market, scans, cover.due, alerts, use), level="warning", conn=conn)
            told, changed, fired_at = state, 0, now.strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        "INSERT INTO alert_state (engine, ticker, fire_count, armed, fingerprint, last_fired_utc, state_date) VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(engine, ticker) DO UPDATE SET fire_count = excluded.fire_count, armed = excluded.armed, fingerprint = excluded.fingerprint, "
        "last_fired_utc = COALESCE(excluded.last_fired_utc, last_fired_utc), state_date = excluded.state_date",
        (SOURCE, exchange, scans, int(not told), f"{told}:{changed}" if told else None, fired_at, now.strftime("%Y-%m-%d")),
    )
    conn.commit()


def record_scan(coverage: Dict[str, Coverage], alerts: List[str], conn: sqlite3.Connection, find_backup: Callable[[str], Optional[BackupUse]]) -> None:
    """Judges each open exchange on its own, so a London without prices is not called back on when New York opens. After PRICE_ALERT_BLIND_SCANS scans in a row without a current price it asks `find_backup` for the exchange on every scan, and says once whether the alerts are off or run on backup prices (again only when the other state has held as many scans), and once when Yahoo prices are back."""
    if not alerts:
        return
    blind = _blind_exchanges(coverage)
    for exchange, cover in coverage.items():
        if not cover.due:
            continue
        try:
            _record_exchange(exchange, cover, exchange in blind, alerts, find_backup, conn)
        except Exception as e:
            logger.error("Could not update the Price Alerts Off state of %s: %s", exchange, e, exc_info=True)
