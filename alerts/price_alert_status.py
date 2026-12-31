# GUI name: "Price Alerts Off". Part of Crash & Moonshot Alerts; canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.
import logging
import sqlite3
from datetime import datetime, timezone
from typing import List

from constants import PRICE_ALERT_BLIND_SCANS, PRICE_ALERT_MIN_TICKERS
from notifications.notification_engine import notify

logger = logging.getLogger(__name__)

SOURCE = "price_alerts_off"
_KEY = "SCAN"


def record_scan(due: int, priced: int, alerts: List[str], conn: sqlite3.Connection) -> None:
    """Says once that the price alerts are off, after PRICE_ALERT_BLIND_SCANS scans in a row found no current price for any of the `due` tickers (those whose market is open), and once when they are back. A scan with every market shut, or without a price for fewer than PRICE_ALERT_MIN_TICKERS tickers, changes nothing."""
    if not due or not alerts or (not priced and due < PRICE_ALERT_MIN_TICKERS):
        return
    try:
        row = conn.execute("SELECT fire_count, armed FROM alert_state WHERE engine = ? AND ticker = ?", (SOURCE, _KEY)).fetchone()
        told = row is not None and not row["armed"]
        if priced:
            if told:
                notify(SOURCE, "Info", f"Price alerts are back on: the last scan found a current price for {priced} of the {due} tickers whose market is open.", conn=conn)
            if row is not None:
                conn.execute("DELETE FROM alert_state WHERE engine = ? AND ticker = ?", (SOURCE, _KEY))
                conn.commit()
            return
        blind = (row["fire_count"] if row is not None else 0) + 1
        now = datetime.now(timezone.utc)
        fired_at = None
        if not told and blind >= PRICE_ALERT_BLIND_SCANS:
            notify(
                SOURCE, "Warning",
                f"Price alerts are off: the last {blind} scans found no current price for any of the {due} tickers whose market is open. "
                f"Until prices return, a fall, a rise or a reached target sends no alert. Affected: {', '.join(alerts)}.",
                level="warning", conn=conn,
            )
            told, fired_at = True, now.strftime("%Y-%m-%d %H:%M:%S")
        conn.execute(
            "INSERT INTO alert_state (engine, ticker, fire_count, armed, last_fired_utc, state_date) VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(engine, ticker) DO UPDATE SET fire_count = excluded.fire_count, armed = excluded.armed, "
            "last_fired_utc = COALESCE(excluded.last_fired_utc, last_fired_utc), state_date = excluded.state_date",
            (SOURCE, _KEY, blind, int(not told), fired_at, now.strftime("%Y-%m-%d")),
        )
        conn.commit()
    except Exception as e:
        logger.error("Could not update the Price Alerts Off state: %s", e)
