import time
from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Any

from pydantic import Field

from config import load_config
from constants import MACRO_ACTUALS_LOOKBACK_DAYS, MACRO_RELEASE_HISTORY_YEARS, MACRO_RELEASE_MIN_MOVES, MACRO_RELEASE_MIN_RESULTS, MCP_CALENDAR_MAX_DAYS, MCP_CALENDAR_MAX_ROWS
from db.helpers import get_ex_dividend_dates, get_next_earnings_dates, get_upcoming_macro_events, parse_utc_epoch
from macro.macro_actuals_engine import actual_due_at, has_actual_source
from scheduling.scheduler_engine import get_all_job_last_runs, job_label
from time_engine import exchange_closures, exchange_had_session, exchange_tz, get_user_tz, now_local, parse_stored_utc
from utils import is_iso_date

from .. import freshness
from ..discovery import list_flags
from ..envelope import EARNINGS_ESTIMATE_UNITS, ENVELOPE_EXCHANGES, NIGHTLY_STALE_AFTER_SECONDS, PERCENT_PLACES, SEASONAL_FIGURES_UNITS, ExpectedGap, dated_part, envelope, iso_from_stored_utc, iso_utc, rounded, split_units, without_null_keys
from ..seasonal import FEATURE as SEASONAL_FEATURE, seasonal_part
from ..server import READ_ONLY, server

DaysArg = Annotated[int, Field(ge=1, le=MCP_CALENDAR_MAX_DAYS)]

MACRO_CALENDAR_JOB_ID = "macro_calendar_job"
ACTUAL_FILL_JOB_IDS = (MACRO_CALENDAR_JOB_ID, "macro_actuals_job")
MACRO_STALE_AFTER_SECONDS = 2 * 86400  # the Macro Calendar update runs daily

_STAMP = "%Y-%m-%d %H:%M:%S"

_UNITS = {
    "days": f"look-ahead window, 1 to {MCP_CALENDAR_MAX_DAYS}; today is day 0 and the last day is included; each list holds at most {MCP_CALENDAR_MAX_ROWS} rows, soonest first, truncated says more matched (macro_events also reaches back, see there)",
    "earnings": f"next earnings date of each held (list portfolio) or watched-only (list watchlist) ticker, stored by the nightly Quant Scan; date YYYY-MM-DD, days_until from today (UTC). No known date: left out. estimated: {EARNINGS_ESTIMATE_UNITS}",
    "ex_dividends": "ex-dividend date of the same tickers as last reported, today or later only; a company that has not announced its next ex-date is left out, so an empty list does not mean no dividend is coming. date YYYY-MM-DD",
    "macro_events": f"High- and Medium-impact US (USD) and UK (GBP) releases and central-bank decisions (impact \"High\" or \"Medium\"; ISM, S&P PMIs and JOLTS are Medium), and the weekly US Unemployment Claims at any impact (often \"Low\"), from a current-week feed, starting {MACRO_ACTUALS_LOOKBACK_DAYS} days back, or at the previous LSE or NYSE session when that is earlier, so a release's actual stays visible. at is UTC (YYYY-MM-DDTHH:MM:SSZ). forecast, previous, actual are in the release's own unit (percent, persons, index level). actual is filled from the first print at FRED (US CPI, Core CPI, PPI, Core PCE, Retail Sales, Core Retail Sales, Unemployment Rate, Non-Farm Employment Change, Average Hourly Earnings, Unemployment Claims, GDP, Federal Funds Rate upper bound), ONS (UK CPI y/y, GDP m/m, Claimant Count Change, Unemployment Rate, Average Earnings Index 3m/y) and the Bank of England (Official Bank Rate), so it is omitted until the source publishes; LSE Data, where switched on, gives ISM, JOLTS, UoM, ADP and flash PMI figures and any of the others its source lacks a day later; other events (speeches, minutes, statements) never get one; missing names a released event whose actual is still due. A vote split such as 7-0-2 is not a number: that field is null (actual omitted) and forecast_text, previous_text or actual_text holds it (_text fields left out when empty)",
    "macro_events.covered_to": "last day (a Saturday) of the feed's newest week: it lists every High and Medium release of that week, so a window day up to it with no event has none (other Low releases are not listed; a holiday can move a weekly release to another day), and later releases are not published yet",
    "macro_events.note": "only on a weekend (your timezone) when the feed's week is over or ends before the window: next week's releases arrive with the Sunday evening or Monday run; not a fault",
    "macro_events.past_results": f"earlier releases of this name in the last {MACRO_RELEASE_HISTORY_YEARS} years: count of actuals above, in_line with and below forecast; a base rate, not a forecast, and above is not the same as good (unemployment); left out under {MACRO_RELEASE_MIN_RESULTS} results",
    "macro_events.past_spy_move": f"largest absolute SPY move in the 30 minutes after earlier releases of this name, percent, either direction, never a signal: median, min, max over releases; releases at the same time share it; left out under {MACRO_RELEASE_MIN_MOVES} releases",
    "seasonal_windows": f"calendar windows (Seasonal Windows) open today or opening within days, each on its main index, with uk for the FTSE 100 or 250 where also measured; {SEASONAL_FIGURES_UNITS}",
    "seasonal_windows.kind": "bullish, bearish or volatility (October: volatility against the year before, not direction)",
    "seasonal_windows.median_return": "fraction: median return against that drift (volatility: ratio minus 1); recent_hit_rate weights recent years more",
    "seasonal_windows.day": "open window: session day of sessions; upcoming: sessions_until it opens; start and end are session dates",
    "seasonal_windows.so_far": "open window: this occurrence's raw index return so far, fraction",
    "seasonal_windows.badge": "Significant, Fading (recent years far below), Not significant or Too few years (hit rates left out); pooled windows count every occurrence, several a year; context_only has no test",
    "market_closures": "weekdays in the window on which LSE or NYSE is shut all day, or closes early at closes_at (UTC); left out when there is none",
    "<part>.as_of": "oldest source time behind that part (last stock-row update, or last Macro Calendar run); seasonal_windows: when the statistics were computed",
}


def _limited(rows: list) -> dict:
    return {"rows": rows[:MCP_CALENDAR_MAX_ROWS], "truncated": len(rows) > MCP_CALENDAR_MAX_ROWS}


def _ticker_dates(readings: dict, field: str, lists: dict, updated: dict, today: str, last_day: str) -> tuple:
    rows, epochs = [], []
    for ticker, reading in readings.items():
        day = reading[field]
        if not is_iso_date(day) or not today <= day <= last_day:
            continue
        rows.append({
            "ticker": ticker, "company_name": reading["company_name"], "list": lists[ticker], "date": day,
            "days_until": (datetime.strptime(day, "%Y-%m-%d") - datetime.strptime(today, "%Y-%m-%d")).days,
            **({"estimated": True} if reading.get("next_earnings_is_estimate") else {}),
        })
        epochs.append(parse_utc_epoch(updated.get(ticker)) or None)
    rows.sort(key=lambda row: (row["date"], row["ticker"]))
    return rows, epochs


def _part(epochs: list, rows: list, stale_after: int) -> dict:
    known = [e for e in epochs if e is not None]
    return dated_part(min(known) if known else None, _limited(rows), stale_after=stale_after)


def _feed_week_end(latest: str) -> str:
    """The Saturday that ends the feed's Sunday-to-Saturday week holding the newest stored event."""
    day = datetime.strptime(latest[:10], "%Y-%m-%d")
    return (day + timedelta(days=(5 - day.weekday()) % 7)).strftime("%Y-%m-%d")


def _macro_start(today: date) -> date:
    """MACRO_ACTUALS_LOOKBACK_DAYS back, or the earlier of the previous LSE and NYSE sessions when that is further back, so a Monday still shows Friday's results."""
    previous = [next((d for d in (today - timedelta(days=n) for n in range(1, 15)) if exchange_had_session(m, d)), today) for m in ENVELOPE_EXCHANGES]
    return min(today - timedelta(days=MACRO_ACTUALS_LOOKBACK_DAYS), *previous)


def _closures(start: date, end: date, missing: list) -> list:
    rows = []
    for market in ENVELOPE_EXCHANGES:
        closures = exchange_closures(market, start, end)
        if closures is None:
            missing.append(f"The {market} holiday calendar is not available, so its closures and early closes are not listed")
            continue
        rows += [{"date": day.isoformat(), "market": market, **({"closes_at": iso_utc(close.timestamp())} if close else {})} for day, close in closures]
    return sorted(rows, key=lambda row: (row["date"], row["market"]))


def _actuals_schedule() -> str:
    macro = load_config().get("SCHEDULING", {}).get("MACRO_ENGINE", {})
    label = job_label(MACRO_CALENDAR_JOB_ID)
    if not macro.get("ENABLED", True):
        return f"actuals are filled by the {label} job, which is not scheduled"
    text = f"actuals are filled by the daily {label} run at {macro.get('CALENDAR_TIME') or '04:00'} {get_user_tz().key}"
    if macro.get("ACTUALS_ENABLED", True):
        text += (
            f" and by the {job_label(ACTUAL_FILL_JOB_IDS[1])} runs on weekdays at "
            f"{macro.get('ACTUALS_AM_TIME') or '09:15'} and {macro.get('ACTUALS_PM_TIME') or '11:00'} {exchange_tz('NYSE')}"
        )
    return text


def _past(history: dict) -> dict:
    part = {}
    if "results" in history:
        part["past_results"] = {"releases": history["results"], **{key: history[key] for key in ("above", "in_line", "below")}}
    if "moves" in history:
        part["past_spy_move"] = {"releases": history["moves"], **{key: rounded(history[f"move_{key}_pct"], PERCENT_PLACES) for key in ("median", "min", "max")}}
    return part


def _macro(start: str, end: str, last_day: str, missing: list) -> tuple:
    note = None
    result = get_upcoming_macro_events(start, end)
    last_run = (get_all_job_last_runs().get(MACRO_CALENDAR_JOB_ID) or {}).get("last_run")
    run_epoch = parse_utc_epoch(last_run) or None
    latest = result["latest_event_date"]
    covered_to = None
    if run_epoch is None:
        missing.append("The Macroeconomic Automation Schedulers (Calendar) job has no recorded run, so the age of the macro events is not known")
    if latest is None:
        missing.append("The macro calendar holds no events yet")
    else:
        covered_to = _feed_week_end(latest)
        if covered_to < last_day:
            line = f"The macro calendar feed covers the week ending Saturday {covered_to}; releases after that are not published yet"
            if covered_to < datetime.now(timezone.utc).strftime("%Y-%m-%d"):
                line += ", because the feed has not switched to the new week; the Macro Calendar job stores it on its Sunday evening run or its next daily run"
            else:
                line = ExpectedGap(line)
            if now_local().weekday() >= 5:
                note = line
            else:
                missing.append(line)
    now = datetime.now(timezone.utc)
    awaiting = [
        (f"{e['event_name']} ({e['event_date'][:10]})", actual_due_at(e["currency"], e["event_name"], released).strftime(_STAMP)) for e in result["events"]
        if (released := parse_stored_utc(e["event_date"])) and released <= now
        and e["actual_val"] is None and e["actual_text"] is None and has_actual_source(e["currency"], e["event_name"])
    ]
    last_fill = freshness.last_success_on_schedule(ACTUAL_FILL_JOB_IDS)
    for events, gap in (([n for n, at in awaiting if not last_fill or at <= last_fill], str), ([n for n, at in awaiting if last_fill and at > last_fill], ExpectedGap)):
        if events:
            missing.append(gap(f"The actual is not stored yet for released events: {', '.join(events)}; {_actuals_schedule()}"))
    rows = [
        without_null_keys({
            "at": iso_from_stored_utc(e["event_date"]), "currency": e["currency"], "impact": e["impact"], "name": e["event_name"],
            "forecast": e["forecast_val"], "previous": e["previous_val"], "actual": e["actual_val"],
            **{f"{field}_text": e[f"{field}_text"] for field in ("forecast", "previous", "actual") if e[f"{field}_text"] is not None},
            **_past(e["history"]),
        }, ("actual",))
        for e in result["events"]
    ]
    part = dated_part(
        run_epoch, {"covered_to": covered_to, **({"note": note} if note else {}), **_limited(rows)},
        stale_after=MACRO_STALE_AFTER_SECONDS, job_id=MACRO_CALENDAR_JOB_ID,
    )
    if run_epoch is None:
        part = {**part, "stale": True, "freshness": {**part["freshness"], "status": "behind", "reason": "The Macro Calendar job has no recorded run."}}
    return part, run_epoch


_DESCRIPTION_TEXT = "What is coming up in the next `days` days (default 7, at most 30): earnings and ex-dividend dates of the Portfolio and Watchlist tickers, and the High- and Medium-impact US and UK macro releases (central-bank decisions, CPI, jobs, PMIs; each row's impact is High or Medium, Low for US jobless claims) with forecast, previous value, the actual once a source holds it (US CPI, jobs, UK CPI, policy rates) and, with enough earlier releases, how often they came in above forecast; and the seasonal calendar windows open or opening, with their historical hit rates; macro events also reach back to the previous session so a recent release shows its result; and New York and London market holidays and early closes. Reading only. The macro calendar covers the current week, so later releases are not listed yet: an expected entry says so (a missing one if the feed has not moved to the new week; on a Saturday or Sunday, macro_events.note instead)."
_DESCRIPTION, _INLINE_UNITS = split_units(_DESCRIPTION_TEXT, _UNITS, inline=True)  # most chats never call this tool, so its units stay out of tools/list


@server.tool(name="get_calendar", annotations=READ_ONLY, description=_DESCRIPTION)
def get_calendar(days: DaysArg = 7) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    today = now.strftime("%Y-%m-%d")
    last_day = (now + timedelta(days=days)).strftime("%Y-%m-%d")
    lists = list_flags()
    tickers = sorted(lists)
    missing: list[str] = []
    ex_dividends = get_ex_dividend_dates(tickers)
    updated = {ticker: reading["last_updated"] for ticker, reading in ex_dividends.items()}
    earnings_rows, earnings_epochs = _ticker_dates(get_next_earnings_dates(tickers), "next_earnings_date", lists, updated, today, last_day)
    ex_div_rows, ex_div_epochs = _ticker_dates(ex_dividends, "ex_dividend_date", lists, updated, today, last_day)
    macro, macro_epoch = _macro(f"{_macro_start(now.date())} 00:00:00", f"{last_day} 23:59:59", last_day, missing)
    data = {
        "days": days, "from": today, "to": last_day,
        "earnings": _part(earnings_epochs, earnings_rows, NIGHTLY_STALE_AFTER_SECONDS),
        "ex_dividends": _part(ex_div_epochs, ex_div_rows, NIGHTLY_STALE_AFTER_SECONDS),
        "macro_events": macro,
    }
    closures = _closures(now.date(), now.date() + timedelta(days=days), missing)
    if closures:
        data["market_closures"] = closures
    # weekly statistics carry their own freshness against seasonality_job, so they do not age the answer
    seasonal = seasonal_part(missing, days)
    data["seasonal_windows"] = {**seasonal, **_limited(seasonal["rows"])}
    known = [e for e in (*earnings_epochs, *ex_div_epochs, macro_epoch) if e is not None]
    return envelope(data, as_of=max(known) if known else None, freshness_as_of=min(known) if known else None, units=_INLINE_UNITS, missing=missing, stale_after_seconds=NIGHTLY_STALE_AFTER_SECONDS, features=(SEASONAL_FEATURE,))
