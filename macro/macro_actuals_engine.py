import logging
import os
import pandas as pd
from typing import Dict, Optional, List, Tuple
from datetime import date, datetime, timedelta, timezone
from constants import MACRO_ACTUALS_BACKFILL_DAYS
from db.database import get_connection, write_or_defer
from macro.macro_data_engine import fetch_boe_data, fetch_fred_api, fetch_fred_vintages, fetch_ons_observations, get_retry_session
from time_engine import parse_stored_utc, utc_to_exchange_local

logger = logging.getLogger(__name__)

# GUI name: "Macroeconomic Automation Schedulers (Calendar)". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.

STAMP_FORMAT = "%Y-%m-%d %H:%M:%S"
FED_TARGET_SERIES = "DFEDTARU"
BOE_RATE_SERIES = "IUDBEDR"
US_GDP_SERIES = "A191RL1Q225SBEA"
CORE_RETAIL_SERIES = "RSAFS-RSMVPD"
DERIVED_SERIES = {CORE_RETAIL_SERIES: ("RSAFS", "RSMVPD")}
# (source, series, how, reference period). "alfred" reads the FRED vintage published on the release day, so a late fill
# still stores the first print the forecast refers to; ONS has no vintage query, so its latest values are read.
ACTUAL_SOURCES = {
    ("USD", "CPI m/m"): ("alfred", "CPIAUCSL", "mom", "M-1"),
    ("USD", "Core CPI m/m"): ("alfred", "CPILFESL", "mom", "M-1"),
    ("USD", "CPI y/y"): ("alfred", "CPIAUCNS", "yoy", "M-1"),
    ("USD", "Core CPI y/y"): ("alfred", "CPILFENS", "yoy", "M-1"),
    ("USD", "Unemployment Rate"): ("alfred", "UNRATE", "level", "M-1"),
    ("USD", "Non-Farm Employment Change"): ("alfred", "PAYEMS", "change", "M-1"),
    ("USD", "Average Hourly Earnings m/m"): ("alfred", "CES0500000003", "mom", "M-1"),
    ("USD", "PPI m/m"): ("alfred", "PPIFIS", "mom", "M-1"),
    ("USD", "Core PPI m/m"): ("alfred", "PPIFES", "mom", "M-1"),
    ("USD", "Core PCE Price Index m/m"): ("alfred", "PCEPILFE", "mom", "M-1"),
    ("USD", "Retail Sales m/m"): ("alfred", "RSAFS", "mom", "M-1"),
    ("USD", "Core Retail Sales m/m"): ("alfred", CORE_RETAIL_SERIES, "mom", "M-1"),
    ("USD", "Advance GDP q/q"): ("alfred", US_GDP_SERIES, "level", "Q-1"),
    ("USD", "Prelim GDP q/q"): ("alfred", US_GDP_SERIES, "level", "Q-1"),
    ("USD", "Final GDP q/q"): ("alfred", US_GDP_SERIES, "level", "Q-1"),
    ("USD", "Federal Funds Rate"): ("fred", FED_TARGET_SERIES, "level", "D+1"),
    ("GBP", "CPI y/y"): ("ons", "D7G7", "level", "M-1"),
    ("GBP", "GDP m/m"): ("ons", "ECYX", "level", "M-2"),
    ("GBP", "Claimant Count Change"): ("ons", "BCJD", "change", "M-1"),
    ("GBP", "Official Bank Rate"): ("boe", BOE_RATE_SERIES, "level", "D+0"),
}

def has_actual_source(currency: str, event_name: str) -> bool:
    return (currency, event_name) in ACTUAL_SOURCES

def _daily_values(frame: pd.DataFrame, column: str) -> Dict[date, float]:
    if frame.empty or column not in frame.columns:
        return {}
    return {stamp.date(): float(value) for stamp, value in frame[column].items() if pd.notna(value)}

def _load_actual_series(specs: set, since: datetime, now: datetime) -> Dict[str, object]:
    """Per series: the FRED vintage rows of an "alfred" series, else {period or day: value}."""
    session = get_retry_session()
    data: Dict[str, object] = {}
    alfred_freq: Dict[str, str] = {}
    for source, series, _, reference in specs:
        if source == "alfred":
            for part in DERIVED_SERIES.get(series, (series,)):
                alfred_freq[part] = reference[0]
    sources = {source for source, _, _, _ in specs}
    if sources & {"alfred", "fred"}:
        api_key = os.environ.get("FRED_API_KEY", "")
        if not api_key:
            logger.warning("FRED_API_KEY is not configured: the USD actuals cannot be read.")
        else:
            # Vintages already in force before the first release are clipped to realtime_start, so start a week earlier.
            realtime_start = (since - timedelta(days=7)).date()
            observation_start = (since - timedelta(days=500)).date()
            for series, freq in sorted(alfred_freq.items()):
                data[series] = fetch_fred_vintages(session, series, freq, observation_start, realtime_start, api_key)
            if "fred" in sources:
                data[FED_TARGET_SERIES] = _daily_values(fetch_fred_api(session, FED_TARGET_SERIES, since - timedelta(days=7), now, api_key), FED_TARGET_SERIES)
    for source, series, _, _ in specs:
        if source == "ons" and series not in data:
            data[series] = fetch_ons_observations(session, series)
    if "boe" in sources:
        data[BOE_RATE_SERIES] = _daily_values(fetch_boe_data(session, BOE_RATE_SERIES, since - timedelta(days=7), now, lag_days=0), BOE_RATE_SERIES)
    return data

def _series_as_of(data: Dict[str, object], series: str, release_day: date) -> dict:
    """{period: value} of `series`; for FRED vintage rows, the first vintage published on or after `release_day` (the release's own print)."""
    if series in DERIVED_SERIES:
        minuend, subtrahend = (_series_as_of(data, part, release_day) for part in DERIVED_SERIES[series])
        return {period: value - subtrahend[period] for period, value in minuend.items() if period in subtrahend}
    rows = data.get(series)
    if not isinstance(rows, list):
        return rows or {}
    starts = [start for _, start, _, _ in rows if start >= release_day]
    if not starts:
        return {}
    vintage = min(starts)
    return {period: value for period, start, end, value in rows if start <= vintage <= end}

def _reference_period(event_dt: datetime, reference: str) -> pd.Period:
    freq, back = reference.split("-")
    return pd.Period(event_dt.strftime("%Y-%m"), freq="M").asfreq(freq) - int(back)

def resolve_actual(spec: Tuple[str, str, str, str], event_dt: datetime, data: Dict[str, object]) -> Optional[float]:
    """A release's result from its source: the month or quarter its reference names, or a policy rate on the decision day plus the offset; None until the source holds it."""
    source, series, how, reference = spec
    release_day = utc_to_exchange_local(event_dt, "NYSE").date() if source == "alfred" else event_dt.date()
    values = _series_as_of(data, series, release_day)
    if reference.startswith("D"):
        return values.get(event_dt.date() + timedelta(days=int(reference[1:])))
    period = _reference_period(event_dt, reference)
    current = values.get(period)
    if current is None or how == "level":
        return current
    prior = values.get(period - (12 if how == "yoy" else 1))
    if prior is None:
        return None
    if how == "change":
        return float(round((current - prior) * 1000))
    # + 0.0 turns a rounded -0.0 into 0.0, the way the feed prints it.
    return round((current / prior - 1) * 100, 1) + 0.0

def _write_actuals(updates: List[Tuple[float, str]]) -> None:
    conn = None
    try:
        conn = get_connection()
        conn.executemany("UPDATE macro_calendar SET actual_val = ? WHERE event_id = ? AND actual_val IS NULL", updates)
        conn.commit()
    finally:
        if conn:
            conn.close()

def fill_released_actuals() -> int:
    """The feed carries no actual, so every released event of the last MACRO_ACTUALS_BACKFILL_DAYS days that still has none gets it from FRED (the first print), ONS and the Bank of England; returns the number filled."""
    now = datetime.now(timezone.utc)
    since = (now - timedelta(days=MACRO_ACTUALS_BACKFILL_DAYS)).replace(hour=0, minute=0, second=0, microsecond=0)
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            "SELECT event_id, event_date, currency, event_name FROM macro_calendar "
            "WHERE actual_val IS NULL AND actual_text IS NULL AND event_date BETWEEN ? AND ?",
            (since.strftime(STAMP_FORMAT), now.strftime(STAMP_FORMAT)),
        ).fetchall()
    finally:
        if conn:
            conn.close()
    pending = []
    for row in rows:
        spec = ACTUAL_SOURCES.get((row["currency"], row["event_name"]))
        event_dt = parse_stored_utc(row["event_date"])
        if spec and event_dt:
            pending.append((row["event_id"], event_dt, spec))
    if not pending:
        return 0
    data = _load_actual_series({spec for _, _, spec in pending}, min(event_dt for _, event_dt, _ in pending), now)
    updates = []
    for event_id, event_dt, spec in pending:
        actual = resolve_actual(spec, event_dt, data)
        if actual is not None:
            updates.append((actual, event_id))
    if updates:
        write_or_defer("Macro calendar actuals", lambda: _write_actuals(updates))
    logger.info("Macro actuals: %s of %s released events filled.", len(updates), len(pending))
    return len(updates)
