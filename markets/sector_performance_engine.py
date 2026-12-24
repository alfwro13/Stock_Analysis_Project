# GUI name: "Sector & Industry Performance". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.
"""finviz's returns and valuation of every US sector and industry, over all US-listed companies: one row per group and trading session, overwritten while the session runs and final once it closed."""
import logging
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Optional

import time_engine
from constants import DATA_SOURCE_BAR_SETTLE_MINUTES, SECTOR_CLOSING_RUN_GRACE_MINUTES, SECTOR_ROTATION_TRAIL_SESSIONS
from data_sources import finviz
from db.data_sources import utc_stamp
from db.database import get_connection

logger = logging.getLogger(__name__)

SOURCE = finviz.SOURCE
EXCHANGE = finviz.EXCHANGE
FIGURES = tuple(finviz.GROUP_COLUMNS.values())
RETURNS = ("change_pct", "perf_week", "perf_month", "perf_quarter", "perf_half", "perf_year", "perf_ytd")
# Rotation map: strength over the longer window across, the recent move up, both against the whole market.
ROTATION_X, ROTATION_Y = "perf_quarter", "perf_month"

_UNAVAILABLE_TEXT = {"disabled": "Finviz is switched off in Settings → Data Sources", "cooling down": "Finviz refused requests and is cooling down"}


def unavailable() -> Optional[str]:
    """Why finviz cannot be asked at the moment, as a fixed sentence; None when it can."""
    reason = finviz.ADAPTER.unavailable()
    return _UNAVAILABLE_TEXT.get(reason, reason) if reason else None


def _settled_at(session: date) -> datetime:
    return time_engine.session_close_utc(EXCHANGE, session) + timedelta(minutes=DATA_SOURCE_BAR_SETTLE_MINUTES)


def described_session() -> tuple[str, bool]:
    """(ISO date, whether its figures are final) of the US session finviz's pages describe right now: today's once it opened, else the last one held."""
    days = time_engine.session_neighbours(EXCHANGE)
    if days["last_session"] == days["today"]:
        return days["today"].isoformat(), datetime.now(timezone.utc) >= _settled_at(days["today"])
    if days["trading_day"] and time_engine.is_market_open(EXCHANGE):
        return days["today"].isoformat(), False
    return days["last_session"].isoformat(), True


def _has_final(session_date: str) -> bool:
    conn = None
    try:
        conn = get_connection()
        return conn.execute("SELECT 1 FROM sector_performance WHERE session_date = ? AND source = ? AND is_final = 1 LIMIT 1",
                            (session_date, SOURCE)).fetchone() is not None
    finally:
        if conn:
            conn.close()


def _industry_sectors(conn) -> dict[str, str]:
    """Each industry's sector, as most stored company profiles have it (finviz and Yahoo share the industry names)."""
    sectors: dict[str, str] = {}
    for row in conn.execute("""SELECT industry, sector FROM asset_profiles
                               WHERE industry IS NOT NULL AND industry != '' AND sector IS NOT NULL AND sector != ''
                               GROUP BY industry, sector ORDER BY COUNT(*) DESC, sector"""):
        sectors.setdefault(row["industry"], row["sector"])
    return sectors


def _store(session_date: str, is_final: bool, sectors: list[dict], industries: list[dict]) -> None:
    columns = ("group_type", "name", "session_date", "source", "sector", *FIGURES, "is_final", "fetched_at")
    fetched_at = utc_stamp(datetime.now(timezone.utc))
    conn = None
    try:
        conn = get_connection()
        parents = _industry_sectors(conn)
        rows = [(kind, row["name"], session_date, SOURCE, row["name"] if kind == "sector" else parents.get(row["name"]),
                 *(row[figure] for figure in FIGURES), int(is_final), fetched_at)
                for kind, group in (("sector", sectors), ("industry", industries)) for row in group]
        conn.executemany(f"INSERT OR REPLACE INTO sector_performance ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})", rows)
        conn.commit()
    finally:
        if conn:
            conn.close()


def run_fetch(force: bool = False) -> dict:
    """One run on a job thread (two paced requests); both pages or nothing, so a stored session never mixes two fetch times."""
    reason = unavailable()
    if reason:
        logger.info("Sector & Industry Performance did not run: %s.", reason)
        return {"outcome": "stopped", "reason": reason}
    session_date, is_final = described_session()
    if not force and _has_final(session_date):
        return {"outcome": "current", "session_date": session_date}
    sectors = finviz.group_performance("Sector")
    industries = finviz.group_performance("Industry") if sectors else None
    if not sectors or not industries:
        return {"outcome": "failed", "session_date": session_date}
    _store(session_date, is_final, sectors, industries)
    result = {"outcome": "stored", "session_date": session_date, "is_final": is_final, "sectors": len(sectors), "industries": len(industries)}
    logger.info("%s", summary(result))
    return result


def summary(result: dict) -> str:
    if result["outcome"] == "stopped":
        return f"Sector & Industry Performance did not run: {result['reason']}."
    if result["outcome"] == "current":
        return f"Sector & Industry Performance: final figures of {result['session_date']} are stored already."
    if result["outcome"] == "failed":
        return "Sector & Industry Performance: Finviz gave no usable answer; the stored figures stay as they are."
    return (f"Sector & Industry Performance: {result['sectors']} sectors and {result['industries']} industries stored for {result['session_date']} "
            f"({'final' if result['is_final'] else 'session in progress'}).")


def market_return(rows: list[dict], period: str) -> Optional[float]:
    """The whole market's return over `period`: the sectors' returns weighted by their market value at the start of it."""
    known = [row for row in rows if row[period] is not None and row[period] > -1 and row["market_cap"]]
    start = sum(row["market_cap"] / (1 + row[period]) for row in known)
    return sum(row["market_cap"] for row in known) / start - 1 if start else None


def rotation(sector_rows: list[dict]) -> list[dict]:
    """Every sector's path on the rotation map, oldest session first; the last point is its current position."""
    by_session: dict = defaultdict(list)
    for row in sector_rows:
        by_session[row["session_date"]].append(row)
    paths: dict = defaultdict(list)
    for session_date in sorted(by_session):
        rows = by_session[session_date]
        market_x, market_y = market_return(rows, ROTATION_X), market_return(rows, ROTATION_Y)
        for row in rows:
            if None not in (market_x, market_y, row[ROTATION_X], row[ROTATION_Y]):
                paths[row["name"]].append({"session_date": session_date, "x": row[ROTATION_X] - market_x, "y": row[ROTATION_Y] - market_y})
    return [{"name": name, "points": points} for name, points in sorted(paths.items())]


def _is_behind(latest: Optional[str], is_final: bool) -> bool:
    """Whether a finished session's closing figures are missing: it is newer than the stored one, or the stored one is not final although the run that should have closed it is overdue (or no run is scheduled)."""
    from scheduling.scheduler_engine import last_due_run_epoch
    last_session = time_engine.session_neighbours(EXCHANGE)["last_session"]
    if not latest or latest > last_session.isoformat():
        return False
    if latest < last_session.isoformat():
        return True
    overdue_by = datetime.now(timezone.utc) - timedelta(minutes=SECTOR_CLOSING_RUN_GRACE_MINUTES)
    settled = _settled_at(last_session)
    if is_final or overdue_by < settled:
        return False
    due = last_due_run_epoch("sector_performance_job", now=overdue_by)
    return due is None or due >= settled.timestamp()


def assemble_payload() -> dict:
    """The newest stored session of every sector and industry, the market's own returns and the sectors' rotation paths."""
    conn = None
    try:
        conn = get_connection()
        latest = conn.execute("SELECT MAX(session_date) AS day FROM sector_performance WHERE source = ?", (SOURCE,)).fetchone()["day"]
        groups = [dict(row) for row in conn.execute(
            "SELECT * FROM sector_performance WHERE source = ? AND session_date = ? ORDER BY name", (SOURCE, latest))] if latest else []
        history = [dict(row) for row in conn.execute(
            f"""SELECT name, session_date, market_cap, {ROTATION_X}, {ROTATION_Y} FROM sector_performance
                WHERE source = ? AND group_type = 'sector' AND session_date IN (
                    SELECT DISTINCT session_date FROM sector_performance
                    WHERE source = ? AND group_type = 'sector' AND (is_final = 1 OR session_date = ?)
                    ORDER BY session_date DESC LIMIT ?)""",
            (SOURCE, SOURCE, latest, SECTOR_ROTATION_TRAIL_SESSIONS + 1))] if latest else []
    finally:
        if conn:
            conn.close()
    sectors = [row for row in groups if row["group_type"] == "sector"]
    newest = groups[0] if groups else {}
    return {
        "session_date": latest,
        "is_final": bool(newest.get("is_final")),
        "is_behind": _is_behind(latest, bool(newest.get("is_final"))),
        "fetched_at": newest.get("fetched_at"),
        "fetched_at_text": time_engine.fmt_stored_utc(newest.get("fetched_at")),
        "unavailable": unavailable(),
        "market": {period: market_return(sectors, period) for period in RETURNS},
        "groups": [{key: row[key] for key in ("group_type", "name", "sector", *FIGURES)} for row in groups],
        "rotation": rotation(history),
    }
