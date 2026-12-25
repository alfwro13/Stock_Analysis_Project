import logging
import os
import pandas as pd
from typing import Dict, Optional, List, Tuple
from datetime import date, datetime, timedelta, timezone
from constants import MACRO_ACTUALS_BACKFILL_DAYS, MACRO_ACTUALS_BOE_PUBLISHED_BY, MACRO_ACTUALS_FIRST_PRINT_DAYS, MACRO_ACTUALS_LSEDATA_SETTLE_MINUTES, MACRO_RELEASE_BACKFILL_END_DAYS, MACRO_RELEASE_HISTORY_YEARS
from data_sources import lsedata, provenance
from data_sources.types import Dataset, Fetched
from db.database import get_connection, write_or_defer
from macro.macro_data_engine import fetch_boe_data, fetch_fred_api, fetch_fred_vintages, fetch_ons_observations, get_retry_session
from time_engine import exchange_had_session, localize_naive_to_utc, parse_stored_utc, utc_to_exchange_local

logger = logging.getLogger(__name__)

# GUI name: "Macroeconomic Automation Schedulers (Calendar)". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.

STAMP_FORMAT = "%Y-%m-%d %H:%M:%S"
FED_TARGET_SERIES = "DFEDTARU"
BOE_RATE_SERIES = "IUDBEDR"
US_GDP_SERIES = "A191RL1Q225SBEA"
US_REAL_GDP_LEVEL_SERIES = "GDPC1"
CORE_RETAIL_SERIES = "RSAFS-RSMVPD"
DERIVED_SERIES = {CORE_RETAIL_SERIES: ("RSAFS", "RSMVPD")}
# (source, series, how, reference period). "alfred" reads the FRED vintage published on the release day, so a late fill
# still stores the first print the forecast refers to; ONS has no vintage query, so its latest values are read.
# ONS keys a 3-month labour-market figure by the window's middle month (MGSX) or end month (KAC3), so their references differ.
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
    ("USD", "Unemployment Claims"): ("alfred", "ICSA", "level", "W-1"),
    ("USD", "Federal Funds Rate"): ("fred", FED_TARGET_SERIES, "level", "D+1"),
    ("GBP", "CPI y/y"): ("ons", "D7G7", "level", "M-1"),
    ("GBP", "GDP m/m"): ("ons", "ECYX", "level", "M-2"),
    ("GBP", "Claimant Count Change"): ("ons", "BCJD", "change", "M-1"),
    ("GBP", "Unemployment Rate"): ("ons", "MGSX", "level", "M-3"),
    ("GBP", "Average Earnings Index 3m/y"): ("ons", "KAC3", "level", "M-2"),
    ("GBP", "Official Bank Rate"): ("boe", BOE_RATE_SERIES, "level", "D+0"),
}

# LSE Data's name of each release: the only source of those without an ACTUAL_SOURCES entry, the fallback of the others.
LSEDATA_COUNTRIES = {"USD": "US", "GBP": "UK"}
LSEDATA_EVENTS = {
    ("USD", "CPI m/m"): "Inflation Rate MoM",
    ("USD", "Core CPI m/m"): "Core Inflation Rate MoM",
    ("USD", "CPI y/y"): "Inflation Rate YoY",
    ("USD", "Core CPI y/y"): "Core Inflation Rate YoY",
    ("USD", "Unemployment Rate"): "Unemployment Rate",
    ("USD", "Non-Farm Employment Change"): "Non Farm Payrolls",
    ("USD", "Average Hourly Earnings m/m"): "Average Hourly Earnings MoM",
    ("USD", "PPI m/m"): "Producer Price Index MoM",
    ("USD", "Core PPI m/m"): "Core PPI MoM",
    ("USD", "Core PCE Price Index m/m"): "Core PCE Price Index MoM",
    ("USD", "Retail Sales m/m"): "Retail Sales MoM",
    ("USD", "Core Retail Sales m/m"): "Retail Sales Ex Autos MoM",
    ("USD", "Advance GDP q/q"): "GDP Growth Rate QoQ",
    ("USD", "Prelim GDP q/q"): "GDP Growth Rate QoQ",
    ("USD", "Final GDP q/q"): "GDP Growth Rate QoQ",
    ("USD", "Unemployment Claims"): "Initial Jobless Claims",
    ("USD", "Federal Funds Rate"): "Fed Interest Rate Decision",
    ("USD", "ADP Non-Farm Employment Change"): "ADP Employment Change",
    ("USD", "ISM Manufacturing PMI"): "ISM Manufacturing PMI",
    ("USD", "ISM Services PMI"): "ISM Services PMI",
    ("USD", "JOLTS Job Openings"): "JOLTs Job Openings",
    ("USD", "Prelim UoM Consumer Sentiment"): "Michigan Consumer Sentiment",
    ("USD", "Prelim UoM Inflation Expectations"): "Michigan 1 Year Inflation Expectations",
    ("GBP", "CPI y/y"): "Inflation Rate YoY",
    ("GBP", "GDP m/m"): "Gross Domestic Product MoM",
    ("GBP", "Claimant Count Change"): "Claimant Count Change",
    ("GBP", "Official Bank Rate"): "BoE Interest Rate Decision",
    ("GBP", "Retail Sales m/m"): "Retail Sales MoM",
    ("GBP", "Flash Manufacturing PMI"): "S&P Global Manufacturing PMI",
    ("GBP", "Flash Services PMI"): "S&P Global Services PMI",
}

# LSE Data files UK releases under GB up to early February 2026 and under UK since.
BACKFILL_COUNTRIES = (("USD", "US"), ("GBP", "GB"), ("GBP", "UK"))
# LSE Data names that cover several releases (every GDP estimate; preliminary and final surveys), so such a row cannot be told apart.
BACKFILL_AMBIGUOUS = {
    "GDP Growth Rate QoQ", "Michigan Consumer Sentiment", "Michigan 1 Year Inflation Expectations",
    "S&P Global Manufacturing PMI", "S&P Global Services PMI",
}
# Names LSE Data gives the same releases in its older rows, where they say which estimate or survey round it is.
BACKFILL_NAMES = {
    ("USD", "PPI MoM"): "PPI m/m",
    ("USD", "GDP Growth Rate QoQ Adv"): "Advance GDP q/q",
    ("USD", "GDP Growth Rate QoQ 2nd Est"): "Prelim GDP q/q",
    ("USD", "GDP Growth Rate QoQ Final"): "Final GDP q/q",
    ("USD", "Michigan Consumer Sentiment Prel"): "Prelim UoM Consumer Sentiment",
    ("GBP", "GDP MoM"): "GDP m/m",
    ("GBP", "S&P Global Manufacturing PMI Flash"): "Flash Manufacturing PMI",
    ("GBP", "S&P Global Services PMI Flash"): "Flash Services PMI",
    ("GBP", "Unemployment Rate"): "Unemployment Rate",
    ("GBP", "Average Earnings incl. Bonus (3Mo/Yr)"): "Average Earnings Index 3m/y",
    ("GBP", "Average Earnings incl. Bonus"): "Average Earnings Index 3m/y",
}

def has_actual_source(currency: str, event_name: str) -> bool:
    key = (currency, event_name)
    return key in ACTUAL_SOURCES or (key in LSEDATA_EVENTS and lsedata.configured())

def actual_due_at(currency: str, event_name: str, released: datetime) -> datetime:
    """When the source can first hold a released event's actual: the release itself, except the Bank of England's daily series, which gains a decision day on the next London working day."""
    spec = ACTUAL_SOURCES.get((currency, event_name))
    if spec is None or spec[0] != "boe":
        return released
    day = utc_to_exchange_local(released, "LSE").date() + timedelta(days=1)
    while not exchange_had_session("LSE", day):
        day += timedelta(days=1)
    return localize_naive_to_utc(datetime.combine(day, datetime.strptime(MACRO_ACTUALS_BOE_PUBLISHED_BY, "%H:%M").time()), "LSE")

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
            if US_GDP_SERIES in alfred_freq:
                alfred_freq[US_REAL_GDP_LEVEL_SERIES] = alfred_freq[US_GDP_SERIES]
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

def _gdp_repeats_estimate(data: Dict[str, object], release_day: date, in_force: dict) -> bool:
    """True when the real GDP levels released on or after `release_day` give the growth already in force; comparing the figures keeps a growth series FRED has yet to update from passing as a repeat."""
    if not in_force:
        return False
    levels = _series_as_of(data, US_REAL_GDP_LEVEL_SERIES, release_day)
    period = max(in_force)
    if period not in levels or period - 1 not in levels:
        return False
    return round(((levels[period] / levels[period - 1]) ** 4 - 1) * 100, 1) == in_force[period]

def _series_as_of(data: Dict[str, object], series: str, release_day: date) -> dict:
    """{period: value} of `series`; for FRED vintage rows, the first vintage published on or after `release_day` (the release's own print). A print that repeats the last estimate gets no vintage of its own, so the one in force on `release_day` counts when the next one comes over a week later, or for US GDP growth once the released levels confirm it."""
    if series in DERIVED_SERIES:
        minuend, subtrahend = (_series_as_of(data, part, release_day) for part in DERIVED_SERIES[series])
        return {period: value - subtrahend[period] for period, value in minuend.items() if period in subtrahend}
    rows = data.get(series)
    if not isinstance(rows, list):
        return rows or {}
    starts = [start for _, start, _, _ in rows if start >= release_day]
    in_force = {period: value for period, start, end, value in rows if start <= release_day <= end}
    if not starts:
        return in_force if series == US_GDP_SERIES and _gdp_repeats_estimate(data, release_day, in_force) else {}
    vintage = min(starts)
    if vintage > release_day + timedelta(days=7):
        return in_force
    return {period: value for period, start, end, value in rows if start <= vintage <= end}

def _reference_period(event_dt: datetime, reference: str) -> pd.Period:
    freq, back = reference.split("-")
    return pd.Period(event_dt.strftime("%Y-%m-%d"), freq=freq) - int(back)

def resolve_actual(spec: Tuple[str, str, str, str], event_dt: datetime, data: Dict[str, object]) -> Optional[float]:
    """A release's result from its source: the week, month or quarter its reference names, or a policy rate on the decision day plus the offset; None until the source holds it."""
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

def _first_print_first(spec: Optional[tuple], event_dt: datetime, now: datetime) -> bool:
    """A release whose official source may hold a revision by now: ONS serves only today's figures, and GDP estimates replace each other."""
    return spec is not None and (spec[0] == "ons" or spec[1] == US_GDP_SERIES) and now - event_dt > timedelta(days=MACRO_ACTUALS_FIRST_PRINT_DAYS)

def _lsedata_actuals(events: List[tuple], now: datetime) -> Dict[str, Optional[float]]:
    """{event_id: first print, None when LSE Data lists none yet}; an event whose country's call failed is left out."""
    from macro.macro_calendar_engine import clean_value

    found: Dict[str, Optional[float]] = {}
    for currency, country in LSEDATA_COUNTRIES.items():
        wanted = [e for e in events if e[2][0] == currency]
        if not wanted or lsedata.ADAPTER.unavailable():
            continue
        days = [event_dt.date() for _, event_dt, _ in wanted]
        rows = lsedata.ADAPTER.economic_calendar(country, min(days).isoformat(), max(days).isoformat())
        if rows is None:
            continue
        # The vendor adds a new row when a release is updated and keeps the old ones, so the newest row with an actual is the release's own.
        newest: Dict[tuple, tuple] = {}
        for row in rows:
            key, created = (row.get("datetime"), row.get("event")), row.get("created_at") or ""
            if row.get("actual") and created >= newest.get(key, ("",))[0]:
                newest[key] = (created, row["actual"])
        for event_id, event_dt, key in wanted:
            listed = newest.get((event_dt.strftime(STAMP_FORMAT), LSEDATA_EVENTS[key]))
            settled = now - event_dt >= timedelta(minutes=MACRO_ACTUALS_LSEDATA_SETTLE_MINUTES)
            found[event_id] = clean_value(listed[1], key[1]) if listed and settled else None
    return found

def _write_actuals(updates: List[Tuple[float, str]], lsedata_ids: frozenset) -> None:
    conn = None
    try:
        conn = get_connection()
        fetched_at = datetime.now(timezone.utc).timestamp()
        for actual, event_id in updates:
            written = conn.execute("UPDATE macro_calendar SET actual_val = ? WHERE event_id = ? AND actual_val IS NULL", (actual, event_id)).rowcount
            if written and event_id in lsedata_ids:
                provenance.record(conn, Dataset.MACRO_EVENT, event_id, {"actual_val": Fetched(value=actual, source=lsedata.SOURCE, fetched_at=fetched_at)})
        conn.commit()
    finally:
        if conn:
            conn.close()

def fill_released_actuals() -> int:
    """The feed carries no actual, so every released event of the last MACRO_ACTUALS_BACKFILL_DAYS days that still has none gets it from FRED (the first print), ONS and the Bank of England, or from LSE Data: at once for a release only it has, the day after for one its official source still lacks, and first for a late UK or US GDP fill (_first_print_first). Returns the number filled."""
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
        key = (row["currency"], row["event_name"])
        event_dt = parse_stored_utc(row["event_date"])
        if event_dt and has_actual_source(*key):
            pending.append((row["event_id"], event_dt, key))
    if not pending:
        return 0

    use_lsedata = lsedata.configured()
    # An event without an LSE Data name has no second source: it is read from the official source whatever its age.
    named = [e for e in pending if e[2] in LSEDATA_EVENTS]
    late = [e for e in named if use_lsedata and _first_print_first(ACTUAL_SOURCES.get(e[2]), e[1], now)]
    actuals = _lsedata_actuals(late, now)
    # A late fill whose LSE Data call failed waits for the next run rather than storing a figure that may be revised.
    waiting = {event_id for event_id, _, _ in late if event_id not in actuals}
    official = [(event_id, event_dt, ACTUAL_SOURCES[key]) for event_id, event_dt, key in pending
                if key in ACTUAL_SOURCES and event_id not in waiting and actuals.get(event_id) is None]
    from_lsedata = {event_id for event_id, actual in actuals.items() if actual is not None}
    if official:
        data = _load_actual_series({spec for _, _, spec in official}, min(event_dt for _, event_dt, _ in official), now)
        actuals.update({event_id: resolve_actual(spec, event_dt, data) for event_id, event_dt, spec in official})
    if use_lsedata:
        asked = {event_id for event_id, _, _ in late}
        rest = [e for e in named if e[0] not in asked and actuals.get(e[0]) is None
                and (e[2] not in ACTUAL_SOURCES or e[1].date() < now.date())]
        fallback = {event_id: actual for event_id, actual in _lsedata_actuals(rest, now).items() if actual is not None}
        actuals.update(fallback)
        from_lsedata |= set(fallback)
    updates = [(actual, event_id) for event_id, actual in actuals.items() if actual is not None]
    if updates:
        write_or_defer("Macro calendar actuals", lambda: _write_actuals(updates, frozenset(from_lsedata)))
    logger.info("Macro actuals: %s of %s released events filled, %s from LSE Data.", len(updates), len(pending), len(from_lsedata))
    return len(updates)


def _past_releases(currency: str, rows: List[dict]) -> List[dict]:
    """One dict per past release with both a consensus and an actual; LSE Data lists a release several times, so the newest row that has the figure counts."""
    from macro.macro_calendar_engine import clean_value

    names = {vendor: name for (cur, name), vendor in LSEDATA_EVENTS.items() if cur == currency and vendor not in BACKFILL_AMBIGUOUS}
    names.update({vendor: name for (cur, vendor), name in BACKFILL_NAMES.items() if cur == currency})
    releases: Dict[tuple, dict] = {}
    for row in sorted(rows, key=lambda r: r.get("created_at") or ""):
        vendor = row.get("event") or ""
        period = row.get("period_hint")
        if period:
            vendor = vendor.removesuffix(f" {period}")
        event_dt = parse_stored_utc(row.get("datetime"))
        if vendor not in names or event_dt is None:
            continue
        release = releases.setdefault((names[vendor], event_dt.date()), {"currency": currency, "name": names[vendor]})
        release["at"] = event_dt.strftime(STAMP_FORMAT)
        for field, column in (("forecast", "consensus"), ("previous", "previous"), ("actual", "actual")):
            value = clean_value(row.get(column), vendor)
            if value is not None:
                release[field] = value
    return [r for r in releases.values() if "forecast" in r and "actual" in r]


def _write_past_releases(releases: List[dict]) -> int:
    from macro.macro_calendar_engine import generate_event_id

    conn = None
    try:
        conn = get_connection()
        fetched_at = datetime.now(timezone.utc).timestamp()
        stored = {tuple(row) for row in conn.execute("SELECT currency, event_name, date(event_date) FROM macro_calendar")}
        added = 0
        for r in releases:
            if (r["currency"], r["name"], r["at"][:10]) in stored:
                continue
            event_id = generate_event_id(r["at"], r["currency"], r["name"])
            conn.execute(
                "INSERT INTO macro_calendar (event_id, event_date, currency, event_name, forecast_val, previous_val, actual_val, is_event_passed, alert_dispatched) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 1, 1)",
                (event_id, r["at"], r["currency"], r["name"], r["forecast"], r.get("previous"), r["actual"]),
            )
            provenance.record(conn, Dataset.MACRO_EVENT, event_id, {
                f"{field}_val": Fetched(value=r[field], source=lsedata.SOURCE, fetched_at=fetched_at)
                for field in ("forecast", "previous", "actual") if field in r
            })
            added += 1
        conn.commit()
        return added
    finally:
        if conn:
            conn.close()


def backfill_release_history() -> int:
    """Stores the releases of the last MACRO_RELEASE_HISTORY_YEARS years that predate the calendar feed, once, from LSE Data (its consensus as the forecast, impact NULL because it has none). Returns the number added."""
    if not lsedata.configured() or lsedata.ADAPTER.unavailable():
        return 0
    now = datetime.now(timezone.utc)
    conn = None
    try:
        conn = get_connection()
        filled = conn.execute(
            "SELECT 1 FROM macro_calendar WHERE event_date < ? LIMIT 1", ((now - timedelta(days=2 * 365)).strftime(STAMP_FORMAT),)
        ).fetchone()
    finally:
        if conn:
            conn.close()
    if filled:
        return 0

    start = (now - timedelta(days=365 * MACRO_RELEASE_HISTORY_YEARS)).date().isoformat()
    end = (now - timedelta(days=MACRO_RELEASE_BACKFILL_END_DAYS)).date().isoformat()
    rows_by_currency: Dict[str, List[dict]] = {}
    for currency, country in BACKFILL_COUNTRIES:
        rows = lsedata.ADAPTER.economic_calendar(country, start, end)
        # An empty answer counts as a failure: storing the other countries would end the backfill without this one.
        if not rows:
            logger.warning("Macro release history: LSE Data returned nothing for %s; the next run asks again.", country)
            return 0
        rows_by_currency.setdefault(currency, []).extend(rows)
    releases = [r for currency, rows in rows_by_currency.items() for r in _past_releases(currency, rows)]
    added: List[int] = []
    write_or_defer("Macro release history", lambda: added.append(_write_past_releases(releases)))
    logger.info("Macro release history: %d past release(s) added from LSE Data.", sum(added))
    return sum(added)
