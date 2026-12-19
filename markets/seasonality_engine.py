# GUI name: "Seasonal Windows". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.
# Window definitions, session rules and the historical statistics behind the Seasonal Radar and Seasonal Calendar.

import logging
import math
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
from scipy import stats

import daily_history_writer
from config import SEASONAL_HISTORY_DIR
from constants import (
    SEASONAL_DRIFT_MIN_SESSIONS, SEASONAL_DRIFT_SESSIONS, SEASONAL_FADING_DROP, SEASONAL_FADING_MIN_RATE,
    SEASONAL_FDR_Q, SEASONAL_HISTORY_PERIOD, SEASONAL_INDICES, SEASONAL_LONG_RATE_YEARS, SEASONAL_MIN_START_YEAR,
    SEASONAL_MIN_YEARS, SEASONAL_RECENT_HALF_LIFE_YEARS,
)
from db.data_sources import utc_stamp
from db.database import get_connection
from utils import safe_ticker_filename

logger = logging.getLogger(__name__)

BULLISH, BEARISH, VOLATILITY, BAROMETER = "bullish", "bearish", "volatility", "barometer"
BADGE_SIGNIFICANT, BADGE_FADING, BADGE_NOT_SIGNIFICANT, BADGE_FEW_YEARS = "Significant", "Fading", "Not significant", "Too few years"

US = ("^GSPC", "^NDX", "^RUT")
ALL = SEASONAL_INDICES


@dataclass(frozen=True)
class SeasonalWindow:
    id: str
    name: str
    kind: str
    rule: str
    params: tuple
    indices: tuple
    usual: str
    drivers: str
    pooled: bool = False
    benchmarks: tuple = ()
    info_only: bool = False


SEASONAL_WINDOWS: Tuple[SeasonalWindow, ...] = (
    SeasonalWindow("santa_claus_rally", "Santa Claus Rally", BULLISH, "month_edge", ((12,), 5, 2), ALL,
                   "Last 5 sessions of December + first 2 of January",
                   "Tax-loss selling ends, thin holiday order books amplify retail and bonus inflows, short-covering before year-end books close."),
    SeasonalWindow("best_six_months", "Best Six Months", BULLISH, "date_range", ((11, 1), (4, 30)), ALL,
                   "1 November to 30 April",
                   "Year-end performance chasing, bonuses, New Year pension allocations and spring tax-deadline inflows."),
    SeasonalWindow("turn_of_the_month", "Turn-of-the-Month", BULLISH, "month_edge", (tuple(range(1, 13)), 1, 3), ALL,
                   "Last session of each month + first 3 of the next",
                   "Payroll pension contributions, dividend reinvestment and monthly model-portfolio inflows arrive on fixed dates.", pooled=True),
    SeasonalWindow("january_effect", "January Effect", BULLISH, "month_edge", ((12,), 0, 10), ("^RUT", "^FTMC"),
                   "First 10 sessions of January (small/mid caps minus large caps)",
                   "Money harvested for tax losses returns to beaten-down smaller companies; much of it now starts in mid-December.",
                   benchmarks=(("^RUT", "^GSPC"), ("^FTMC", "^FTSE"))),
    SeasonalWindow("isa_sipp_season", "ISA & SIPP Season", BULLISH, "date_range", ((2, 20), (4, 15)), ("^FTMC", "^FTSE"),
                   "Late February to 15 April",
                   "UK ISA and SIPP allowances must be used by 5 April, and new-year allowances are often paid in on 6 April."),
    SeasonalWindow("april_tailwind", "April Tailwind", BULLISH, "date_range", ((4, 1), (4, 30)), US,
                   "1 to 30 April",
                   "IRA contribution deadline, tax refunds and the start of first-quarter earnings season."),
    SeasonalWindow("early_july_bounce", "Early-July Bounce", BULLISH, "month_edge", ((6,), 2, 10), US,
                   "Last 2 sessions of June + first 10 of July",
                   "Second-half capital deployment, quarter-end pension rebalancing and second-quarter earnings optimism."),
    SeasonalWindow("pre_holiday_drift", "Pre-Holiday Drift", BULLISH, "pre_holiday", (), ALL,
                   "The 2 sessions before each exchange holiday",
                   "Short sellers avoid carrying risk over a long weekend and option dealers buy back hedges as volatility falls.", pooled=True),
    SeasonalWindow("september_effect", "September Effect", BEARISH, "date_range", ((9, 1), (9, 30)), ALL,
                   "1 to 30 September",
                   "Fund fiscal-year-end tax selling, heavy corporate bond issuance draining cash and post-summer portfolio clean-up."),
    SeasonalWindow("sell_in_may", "Sell in May", BEARISH, "date_range", ((5, 1), (10, 31)), ALL,
                   "1 May to 31 October",
                   "Thinner summer order books and no pension or tax contribution deadlines."),
    SeasonalWindow("sell_in_may_st_leger", "Sell in May to St Leger", BEARISH, "st_leger", ((5, 1),), ("^FTSE", "^FTMC"),
                   "1 May to St Leger's Day (the Saturday from 10 to 16 September)",
                   "The UK form of the saying, 'sell in May and go away, come back on St Leger's Day': the same thin summer markets, with the return set at Doncaster's mid-September classic race."),
    SeasonalWindow("october_volatility", "October Volatility", VOLATILITY, "date_range", ((10, 1), (10, 28)), ALL,
                   "1 to 28 October (volatility, not direction)",
                   "Fund fiscal-year-end climax and third-quarter guidance resets; violent sell-offs here have often ended bear markets."),
    SeasonalWindow("post_triple_witching", "Post-Triple-Witching Week", BEARISH, "post_witching", ((3, 6, 9, 12), 5), US,
                   "5 sessions after the 3rd Friday of March, June, September and December",
                   "Large option positions expire and dealers stop hedging, exposing underlying weakness.", pooled=True),
    SeasonalWindow("february_slump", "February Slump", BEARISH, "date_range", ((2, 1), (2, 29)), ALL,
                   "1 to 28/29 February",
                   "January inflows are digested and full-year company guidance resets."),
    SeasonalWindow("pre_election_year", "Pre-Election Year", BULLISH, "election", (3,), US,
                   "Calendar year before a US presidential election",
                   "Mid-term uncertainty is resolved and policy leans accommodative ahead of the election; few cycles, so treat as context only.",
                   info_only=True),
    SeasonalWindow("santa_claus_barometer", "Santa Claus Barometer", BAROMETER, "barometer", ("santa",), ALL,
                   "Santa Claus Rally sign vs the rest of the new year",
                   "A Santa Claus Rally that fails has tended to precede weak Januarys and first quarters."),
    SeasonalWindow("first_five_days", "First Five Days", BAROMETER, "barometer", ("first5",), ALL,
                   "First 5 sessions of January vs the rest of the year",
                   "Early-January risk appetite as a first read on the year."),
    SeasonalWindow("january_barometer", "January Barometer", BAROMETER, "barometer", ("january",), ALL,
                   "January vs February to December",
                   "As January goes, so goes the year: January's sign compared with the rest of the year."),
)
WINDOWS_BY_ID: Dict[str, SeasonalWindow] = {w.id: w for w in SEASONAL_WINDOWS}


@dataclass(frozen=True)
class Instance:
    start: int
    end: int
    outcome_end: Optional[int] = None


def _month_bounds(dates: pd.DatetimeIndex) -> Dict[Tuple[int, int], Tuple[int, int]]:
    keys = dates.year * 12 + (dates.month - 1)
    bounds: Dict[Tuple[int, int], Tuple[int, int]] = {}
    change = np.flatnonzero(np.diff(keys)) + 1
    starts = np.concatenate(([0], change))
    ends = np.concatenate((change - 1, [len(dates) - 1]))
    for s, e in zip(starts, ends):
        bounds[(int(dates[s].year), int(dates[s].month))] = (int(s), int(e))
    return bounds


def _next_month(year: int, month: int) -> Tuple[int, int]:
    return (year + 1, 1) if month == 12 else (year, month + 1)


def _month_edge(dates: pd.DatetimeIndex, months: tuple, last_k: int, first_m: int) -> List[Instance]:
    bounds = _month_bounds(dates)
    out = []
    for (year, month), (first, last) in bounds.items():
        if month not in months:
            continue
        nxt = bounds.get(_next_month(year, month))
        if nxt is None or nxt[0] != last + 1:
            continue
        start = last - last_k + 1 if last_k else nxt[0]
        end = nxt[0] + first_m - 1
        # The data's first month may be partial, and a window needs the close before its first session.
        if start < 1 or (last_k and (start < first or first == 0)) or end > nxt[1]:
            continue
        out.append(Instance(start, end))
    return out


def _covers(dates: pd.DatetimeIndex, end_idx: int, target: pd.Timestamp) -> bool:
    return end_idx < len(dates) - 1 or dates[end_idx] >= target


def st_leger_day(year: int) -> pd.Timestamp:
    """The Saturday from 10 to 16 September, the day Doncaster runs the St Leger."""
    tenth = pd.Timestamp(year, 9, 10)
    return tenth + pd.Timedelta(days=(5 - tenth.weekday()) % 7)


def _month_day_end(year: int, start_md: tuple, end_md: tuple) -> pd.Timestamp:
    end_year = year + 1 if end_md < start_md else year
    return pd.Timestamp(end_year, end_md[0], min(end_md[1], pd.Timestamp(end_year, end_md[0], 1).days_in_month))


def _date_range(dates: pd.DatetimeIndex, start_md: tuple, end_md: Optional[tuple], years=None, partial_end: bool = False,
                end_of_year=None) -> List[Instance]:
    out = []
    values = dates.values
    for year in range(dates[0].year, dates[-1].year + 1):
        if years is not None and year not in years:
            continue
        start_target = pd.Timestamp(year, *start_md)
        end_target = end_of_year(year) if end_of_year else _month_day_end(year, start_md, end_md)
        s = int(np.searchsorted(values, start_target.to_datetime64(), side="left"))
        e = int(np.searchsorted(values, end_target.to_datetime64(), side="right")) - 1
        if s == 0 or s >= len(dates) or e < s:
            continue
        if (dates[s] - start_target).days > 7:
            continue
        if not partial_end and ((end_target - dates[e]).days > 7 or not _covers(dates, e, end_target)):
            continue
        out.append(Instance(s, e))
    return out


def _pre_holiday(dates: pd.DatetimeIndex) -> List[Instance]:
    days = dates.values.astype("datetime64[D]")
    gaps = np.busday_count(days[:-1] + 1, days[1:])
    return [Instance(int(i) - 1, int(i)) for i in np.flatnonzero((gaps >= 1) & (gaps <= 2)) if i >= 2]


def _third_friday(year: int, month: int) -> pd.Timestamp:
    first = pd.Timestamp(year, month, 1)
    return first + pd.Timedelta(days=(4 - first.weekday()) % 7 + 14)


def _post_witching(dates: pd.DatetimeIndex, months: tuple, length: int) -> List[Instance]:
    out = []
    values = dates.values
    for year in range(dates[0].year, dates[-1].year + 1):
        for month in months:
            friday = _third_friday(year, month)
            w = int(np.searchsorted(values, friday.to_datetime64(), side="right")) - 1
            if w < 1 or (friday - dates[w]).days > 3 or w + length > len(dates) - 1:
                continue
            out.append(Instance(w + 1, w + length))
    return out


def _barometer(dates: pd.DatetimeIndex, kind: str, partial_end: bool = False) -> List[Instance]:
    bounds = _month_bounds(dates)
    out = []
    for (year, month), (first, last) in bounds.items():
        if month != 1:
            continue
        dec = bounds.get((year, 12))
        if partial_end:
            dec = dec or (first, len(dates) - 1)
        elif dec is None or dec[1] == len(dates) - 1:
            continue
        if kind == "santa":
            prev = bounds.get((year - 1, 12))
            if prev is None or prev[1] + 1 != first or prev[0] == 0 or first + 1 > last:
                continue
            start, end = prev[1] - 4, first + 1
        elif kind == "first5":
            start, end = first, first + 4
        else:
            start, end = first, last
        if start < 1 or end > len(dates) - 1 or (not partial_end and end >= dec[1]):
            continue
        out.append(Instance(start, end, dec[1]))
    return out


def window_instances(window: SeasonalWindow, dates: pd.DatetimeIndex, partial_end: bool = False) -> List[Instance]:
    """Session-index spans of every complete occurrence of *window* in *dates* (sorted session dates); `partial_end` keeps an occurrence the dates end inside (a future one past the calendar's range)."""
    if len(dates) < 3:
        return []
    rule, p = window.rule, window.params
    if rule == "month_edge":
        return _month_edge(dates, *p)
    if rule == "date_range":
        return _date_range(dates, *p, partial_end=partial_end)
    if rule == "st_leger":
        return _date_range(dates, p[0], None, partial_end=partial_end, end_of_year=st_leger_day)
    if rule == "election":
        return _date_range(dates, (1, 1), (12, 31), years={y for y in range(dates[0].year, dates[-1].year + 1) if y % 4 == p[0]}, partial_end=partial_end)
    if rule == "pre_holiday":
        return _pre_holiday(dates)
    if rule == "post_witching":
        return _post_witching(dates, *p)
    return _barometer(dates, p[0], partial_end)


def benchmark_for(window: SeasonalWindow, index: str) -> Optional[str]:
    return dict(window.benchmarks).get(index)


def measured_series(window: SeasonalWindow, index: str, closes: Dict[str, pd.Series]) -> Optional[pd.Series]:
    """Log closes the window is measured on: the index itself, or the index minus its benchmark for a relative window."""
    own = closes.get(index)
    if own is None or own.empty:
        return None
    series = np.log(own)
    bench = benchmark_for(window, index)
    if bench is None:
        return series
    other = closes.get(bench)
    if other is None or other.empty:
        return None
    joined = pd.concat([series, np.log(other)], axis=1, join="inner").dropna()
    return joined.iloc[:, 0] - joined.iloc[:, 1]


def _instance_row(window: SeasonalWindow, series: pd.Series, inst: Instance) -> Optional[dict]:
    values = series.values
    s, e = inst.start, inst.end
    if s < 1:
        return None
    log_return = float(values[e] - values[s - 1])
    row = {"start": series.index[s].date(), "end": series.index[e].date(), "year": int(series.index[s].year),
           "raw_return": math.expm1(log_return), "path": values[s:e + 1] - values[s - 1]}
    if window.kind == BAROMETER:
        outcome = float(values[inst.outcome_end] - values[e])
        row["abnormal_return"] = math.expm1(outcome)
        row["hit"] = int((log_return > 0) == (outcome > 0))
        return row
    if window.benchmarks:
        row["abnormal_return"] = math.expm1(log_return)
        row["hit"] = int(log_return > 0)
        return row
    if s - 1 < SEASONAL_DRIFT_MIN_SESSIONS:
        return None
    lookback = min(SEASONAL_DRIFT_SESSIONS, s - 1)
    if window.kind == VOLATILITY:
        before = np.diff(values[s - 1 - SEASONAL_DRIFT_MIN_SESSIONS:s])
        inside = np.diff(values[s - 1:e + 1])
        if len(inside) < 2 or before.std(ddof=1) == 0:
            return None
        ratio = float(inside.std(ddof=1) / before.std(ddof=1))
        row["abnormal_return"] = ratio - 1.0
        row["hit"] = int(ratio > 1.0)
        return row
    drift = (values[s - 1] - values[s - 1 - lookback]) / lookback
    abnormal = log_return - (e - s + 1) * drift
    row["abnormal_return"] = math.expm1(abnormal)
    row["hit"] = int(abnormal > 0) if window.kind == BULLISH else int(abnormal < 0)
    return row


def instance_rows(window: SeasonalWindow, series: pd.Series) -> List[dict]:
    rows = []
    for inst in window_instances(window, pd.DatetimeIndex(series.index)):
        row = _instance_row(window, series, inst)
        if row is not None and row["year"] >= SEASONAL_MIN_START_YEAR:
            rows.append(row)
    return rows


def _wilcoxon(values: np.ndarray, kind: str) -> Optional[float]:
    if len(values) < 6 or not np.any(values):
        return None
    try:
        return float(stats.wilcoxon(values, alternative="less" if kind == BEARISH else "greater").pvalue)
    except ValueError:
        return None


def summarize(window: SeasonalWindow, rows: List[dict]) -> Optional[dict]:
    """Aggregates for one (window, index); q_value and badge are set later across all windows."""
    if not rows:
        return None
    years = np.array([r["year"] for r in rows])
    hits = np.array([r["hit"] for r in rows], dtype=float)
    abnormal = np.array([r["abnormal_return"] for r in rows], dtype=float)
    raw = np.array([r["raw_return"] for r in rows], dtype=float)
    last_year = int(years.max())
    long_mask = years > last_year - SEASONAL_LONG_RATE_YEARS
    weights = 0.5 ** ((last_year - years) / SEASONAL_RECENT_HALF_LIFE_YEARS)
    measured = raw if window.kind == BAROMETER else abnormal
    return {
        "instances": len(rows), "years": int(len(np.unique(years))),
        "first_year": int(years.min()), "last_year": last_year,
        "hit_rate": float(hits.mean()), "raw_positive_rate": float((raw > 0).mean()),
        "median_return": float(np.median(measured)),
        "winsorized_mean": float(np.mean(stats.mstats.winsorize(measured, limits=(0.1, 0.1)))),
        "p25_return": float(np.percentile(measured, 25)), "p75_return": float(np.percentile(measured, 75)),
        "long_hit_rate": float(hits[long_mask].mean()),
        "recent_hit_rate": float(np.average(hits, weights=weights)),
        "p_value": None if window.kind == BAROMETER or window.info_only else _wilcoxon(np.log1p(abnormal), window.kind),
        "q_value": None, "badge": None,
    }


def assign_badges(summaries: Dict[Tuple[str, str], dict]) -> None:
    """Benjamini-Hochberg q-values across every tested (window, index), then one badge per row."""
    tested = [(key, s["p_value"]) for key, s in summaries.items()
              if s["p_value"] is not None and s["years"] >= SEASONAL_MIN_YEARS]
    if tested:
        qs = stats.false_discovery_control([p for _, p in tested], method="bh")
        for (key, _), q in zip(tested, qs):
            summaries[key]["q_value"] = float(q)
    for (window_id, _), s in summaries.items():
        window = WINDOWS_BY_ID[window_id]
        if s["years"] < SEASONAL_MIN_YEARS:
            s["badge"] = BADGE_FEW_YEARS
        elif window.kind == BAROMETER or window.info_only:
            s["badge"] = None
        elif s["long_hit_rate"] >= SEASONAL_FADING_MIN_RATE and s["recent_hit_rate"] <= s["long_hit_rate"] - SEASONAL_FADING_DROP:
            s["badge"] = BADGE_FADING
        elif s["q_value"] is not None and s["q_value"] < SEASONAL_FDR_Q and _median_agrees(window.kind, s["median_return"]):
            s["badge"] = BADGE_SIGNIFICANT
        else:
            s["badge"] = BADGE_NOT_SIGNIFICANT


def _median_agrees(kind: str, median: float) -> bool:
    return median < 0 if kind == BEARISH else median > 0


def cone(rows: List[dict]) -> List[dict]:
    """Percentiles of the cumulative raw return by session offset (1 = first window session), kept while at least half the instances reach that offset."""
    if not rows:
        return []
    longest = max(len(r["path"]) for r in rows)
    needed = max(1, len(rows) // 2)
    out = []
    for offset in range(1, longest + 1):
        reached = [r for r in rows if len(r["path"]) >= offset]
        if len(reached) < needed:
            break
        values = np.expm1([r["path"][offset - 1] for r in reached])
        failed = np.expm1([r["path"][offset - 1] for r in reached if not r["hit"]])
        out.append({"session_offset": offset, "p25": float(np.percentile(values, 25)), "median": float(np.median(values)),
                    "p75": float(np.percentile(values, 75)), "failed_median": float(np.median(failed)) if len(failed) else None})
    return out


def history_path(ticker: str):
    filename = safe_ticker_filename(ticker)
    return SEASONAL_HISTORY_DIR / f"{filename}.parquet" if filename else None


def load_long_closes() -> Dict[str, pd.Series]:
    closes = {}
    for ticker in SEASONAL_INDICES:
        path = history_path(ticker)
        if path is None or not path.exists():
            continue
        try:
            close = pd.read_parquet(path, columns=["Close"])["Close"].dropna()
        except Exception as e:
            logger.error("Seasonal Windows: failed to read %s long history: %s", ticker, e)
            continue
        close = close[close > 0]
        if not close.empty:
            closes[ticker] = close.sort_index()
    return closes


def compute(closes: Dict[str, pd.Series]) -> Dict[str, dict]:
    """Per index: summaries, year rows and cone rows for every window measured on it."""
    summaries: Dict[Tuple[str, str], dict] = {}
    detail: Dict[Tuple[str, str], Tuple[List[dict], List[dict]]] = {}
    for window in SEASONAL_WINDOWS:
        for index in window.indices:
            series = measured_series(window, index, closes)
            if series is None:
                continue
            rows = instance_rows(window, series)
            summary = summarize(window, rows)
            if summary is None:
                continue
            summaries[(window.id, index)] = summary
            detail[(window.id, index)] = (rows, cone(rows))
    assign_badges(summaries)
    per_index: Dict[str, dict] = {}
    for (window_id, index), summary in summaries.items():
        rows, paths = detail[(window_id, index)]
        bucket = per_index.setdefault(index, {"stats": [], "years": [], "paths": []})
        bucket["stats"].append({"window_id": window_id, **summary})
        bucket["years"].extend({"window_id": window_id, **{k: r[k] for k in ("start", "end", "year", "raw_return", "abnormal_return", "hit")}} for r in rows)
        bucket["paths"].extend({"window_id": window_id, **p} for p in paths)
    return per_index


_STATS_COLUMNS = ("window_id", "index_ticker", "instances", "years", "first_year", "last_year", "hit_rate", "raw_positive_rate",
                  "median_return", "winsorized_mean", "p25_return", "p75_return", "long_hit_rate", "recent_hit_rate",
                  "p_value", "q_value", "badge", "computed_at")


def save(per_index: Dict[str, dict]) -> None:
    """Replaces each measured index's rows in one transaction; an index not measured this run keeps its stored rows."""
    computed_at = utc_stamp(datetime.now(timezone.utc))
    for index, bucket in per_index.items():
        conn = None
        try:
            conn = get_connection()
            for table in ("seasonal_window_stats", "seasonal_window_years", "seasonal_window_paths"):
                conn.execute(f"DELETE FROM {table} WHERE index_ticker = ?", (index,))
            conn.executemany(
                f"INSERT INTO seasonal_window_stats ({', '.join(_STATS_COLUMNS)}) VALUES ({', '.join('?' * len(_STATS_COLUMNS))})",
                [tuple({**s, "index_ticker": index, "computed_at": computed_at}[c] for c in _STATS_COLUMNS) for s in bucket["stats"]])
            conn.executemany(
                "INSERT INTO seasonal_window_years (window_id, index_ticker, start_date, end_date, year, raw_return, abnormal_return, hit) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [(y["window_id"], index, y["start"].isoformat(), y["end"].isoformat(), y["year"], y["raw_return"], y["abnormal_return"], y["hit"]) for y in bucket["years"]])
            conn.executemany(
                "INSERT INTO seasonal_window_paths (window_id, index_ticker, session_offset, p25, median, p75, failed_median) VALUES (?, ?, ?, ?, ?, ?, ?)",
                [(p["window_id"], index, p["session_offset"], p["p25"], p["median"], p["p75"], p["failed_median"]) for p in bucket["paths"]])
            conn.commit()
        finally:
            if conn:
                conn.close()


def run_seasonality() -> dict:
    """Seasonal Windows run: refresh the long-history cache, then recompute and store every window's statistics."""
    try:
        _, failed = daily_history_writer.write_extended_history(list(SEASONAL_INDICES), SEASONAL_HISTORY_PERIOD, SEASONAL_HISTORY_DIR)
    except Exception as e:
        logger.error("Seasonal Windows: long-history download failed: %s", e)
        failed = list(SEASONAL_INDICES)
    closes = load_long_closes()
    per_index = compute(closes)
    save(per_index)
    return {"measured": sorted(per_index), "fetch_failed": sorted(failed),
            "missing": sorted(set(SEASONAL_INDICES) - set(per_index)),
            "windows": sum(len(b["stats"]) for b in per_index.values())}


def summary_text(result: dict) -> str:
    text = f"Seasonal Windows complete — {result['windows']} window statistics for {len(result['measured'])} index(es)."
    if result["fetch_failed"]:
        text += " Long history not refreshed for " + ", ".join(result["fetch_failed"]) + " (stored history used)."
    if result["missing"]:
        text += " No history for " + ", ".join(result["missing"]) + "."
    return text
