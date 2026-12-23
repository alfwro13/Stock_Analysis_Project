# GUI name: "Seasonal Radar" (Markets page) and "Seasonal Calendar" (Tools). Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.
# Read side of Seasonal Windows: stored statistics plus each window's live state from the exchange calendar; never fetches.

import logging
from collections import defaultdict
from datetime import date, timedelta
from typing import Dict, List, Optional

import numpy as np
import pandas as pd

import time_engine
from constants import SEASONAL_RADAR_HORIZON_SESSIONS
from db.database import get_connection
from helpers.price_history_helpers import load_daily_close
from markets.market_pulse import get_index_tickers
from markets.market_session_helpers import cached_registry_exchange_map, resolve_ticker_exchange
from markets.seasonality_engine import (
    BAROMETER, SEASONAL_WINDOWS, WINDOWS_BY_ID, SeasonalWindow, benchmark_for, measured_series, window_instances,
)

logger = logging.getLogger(__name__)


class UnknownSeasonalWindow(ValueError):
    pass


def index_exchange(index: str) -> str:
    return resolve_ticker_exchange(index, registry_exchange_map=cached_registry_exchange_map(), suffix_only=True)


def index_name(index: str) -> str:
    return get_index_tickers().get(index) or index


def _query(sql: str, params: tuple = ()) -> List[dict]:
    conn = None
    try:
        conn = get_connection()
        cur = conn.execute(sql, params)
        names = [c[0] for c in cur.description]
        rows = [dict(zip(names, r)) for r in cur.fetchall()]
        cur.close()
        return rows
    finally:
        if conn:
            conn.close()


def _stats_by_key() -> Dict[tuple, dict]:
    return {(r["window_id"], r["index_ticker"]): r for r in _query("SELECT * FROM seasonal_window_stats")}


def _session_dates(exchange: str, today: date) -> pd.DatetimeIndex:
    # Every window opening this year or next has ended by the end of the year after, so none is cut short.
    return pd.DatetimeIndex(time_engine.exchange_sessions(exchange, date(today.year - 1, 1, 1), date(today.year + 3, 1, 31)))


def _label(day: date) -> str:
    return day.strftime("%a %d %b %Y")


def _occurrences(window: SeasonalWindow, dates: pd.DatetimeIndex) -> List[dict]:
    return [{"start": dates[i.start].date(), "end": dates[i.end].date(), "sessions": i.end - i.start + 1}
            for i in window_instances(window, dates)]


def live_state(window: SeasonalWindow, index: str, today: Optional[date] = None, dates: Optional[pd.DatetimeIndex] = None) -> dict:
    """Whether the window is open today (day k of n) and when it next opens, counted in exchange sessions."""
    exchange = index_exchange(index)
    today = today or time_engine.exchange_local_date(exchange)
    dates = dates if dates is not None else _session_dates(exchange, today)
    occurrences = _occurrences(window, dates)
    session_days = [d.date() for d in dates]
    active = next((o for o in occurrences if o["start"] <= today <= o["end"]), None)
    upcoming = next((o for o in occurrences if o["start"] > today), None)
    previous = next((o for o in reversed(occurrences) if o["end"] < today), None)
    state: dict = {"exchange": exchange, "today": today.isoformat(), "status": "active" if active else ("upcoming" if upcoming else "unknown")}
    if active:
        day = sum(1 for d in session_days if active["start"] <= d <= today)
        state.update(start=active["start"].isoformat(), end=active["end"].isoformat(), day=day, sessions=active["sessions"],
                     text=f"Day {day} of {active['sessions']}")
    if upcoming:
        until = sum(1 for d in session_days if today < d <= upcoming["start"])
        state["next"] = {"start": upcoming["start"].isoformat(), "end": upcoming["end"].isoformat(), "sessions": upcoming["sessions"],
                         "sessions_until": until, "start_label": _label(upcoming["start"]),
                         "text": f"Opens in {until} session{'s' if until != 1 else ''} ({_label(upcoming['start'])})"}
        if not active:
            state["text"] = state["next"]["text"]
    if previous:
        state["previous"] = {"start": previous["start"].isoformat(), "end": previous["end"].isoformat()}
    state["this_year"] = [{"start": o["start"].isoformat(), "end": o["end"].isoformat()} for o in occurrences
                          if o["end"].year == today.year or o["start"].year == today.year]
    return state


def _recent_closes(window: SeasonalWindow, index: str) -> Dict[str, pd.Series]:
    closes = {}
    for ticker in filter(None, (index, benchmark_for(window, index))):
        close = load_daily_close(ticker, cache_only=True)
        if close is not None and not close.empty:
            closes[ticker] = close
    return closes


def occurrence_path(window: SeasonalWindow, index: str, start: str, end: str) -> Optional[dict]:
    """Cumulative raw return of one occurrence from the 2-year daily history (the close before `start` = 0)."""
    series = measured_series(window, index, _recent_closes(window, index))
    if series is None:
        return None
    s_ts, e_ts = pd.Timestamp(start), pd.Timestamp(end)
    before = series[series.index < s_ts]
    inside = series[(series.index >= s_ts) & (series.index <= e_ts)]
    if before.empty or inside.empty:
        return None
    values = np.expm1(inside.values - before.iloc[-1])
    return {"start": start, "end": end, "through": inside.index[-1].date().isoformat(), "return": float(values[-1]),
            "points": [{"session_offset": i + 1, "value": float(v)} for i, v in enumerate(values)]}


def _card(window: SeasonalWindow, index: str, stat: Optional[dict], state: dict) -> dict:
    return {
        "window_id": window.id, "name": window.name, "kind": window.kind, "pooled": window.pooled, "info_only": window.info_only,
        "index": index, "index_name": index_name(index), "benchmark": benchmark_for(window, index),
        "benchmark_name": index_name(benchmark_for(window, index)) if benchmark_for(window, index) else None,
        "usual": window.usual, "drivers": window.drivers, "state": state, "stats": _public_stats(stat),
    }


def _public_stats(stat: Optional[dict]) -> Optional[dict]:
    if stat is None:
        return None
    return {k: stat[k] for k in ("instances", "years", "first_year", "last_year", "hit_rate", "raw_positive_rate", "median_return",
                                 "winsorized_mean", "p25_return", "p75_return", "long_hit_rate", "recent_hit_rate",
                                 "p_value", "q_value", "badge", "computed_at")}


def _computed_at(stats: Dict[tuple, dict]) -> Optional[str]:
    stamps = [s["computed_at"] for s in stats.values() if s.get("computed_at")]
    return max(stamps) if stamps else None


def stored_stats() -> Dict[tuple, dict]:
    """Public statistics of every measured (window_id, index) pair."""
    return {key: _public_stats(stat) for key, stat in _stats_by_key().items()}


def radar(today: Optional[date] = None, until_days: Optional[int] = None) -> dict:
    """Markets page: windows open now or opening within the horizon, each on its primary index; `until_days` sets the horizon in calendar days instead of sessions."""
    stats = _stats_by_key()
    cards = []
    dates_cache: Dict[str, pd.DatetimeIndex] = {}
    for window in SEASONAL_WINDOWS:
        if window.kind == BAROMETER:
            continue
        index = window.indices[0]
        exchange = index_exchange(index)
        local_today = today or time_engine.exchange_local_date(exchange)
        if exchange not in dates_cache:
            dates_cache[exchange] = _session_dates(exchange, local_today)
        state = live_state(window, index, local_today, dates_cache[exchange])
        nxt = state.get("next")
        if until_days is None:
            beyond = nxt is None or nxt["sessions_until"] > SEASONAL_RADAR_HORIZON_SESSIONS
        else:
            beyond = nxt is None or date.fromisoformat(nxt["start"]) > local_today + timedelta(days=until_days)
        if state["status"] != "active" and beyond:
            continue
        card = _card(window, index, stats.get((window.id, index)), state)
        if state["status"] == "active":
            card["current"] = occurrence_path(window, index, state["start"], state["end"])
        cards.append(card)
    cards.sort(key=lambda c: (c["state"]["status"] != "active", c["state"].get("next", {}).get("sessions_until", 0), c["name"]))
    return {"cards": cards, "computed_at": _computed_at(stats), "computed_at_text": time_engine.fmt_stored_utc(_computed_at(stats)),
            "horizon_sessions": SEASONAL_RADAR_HORIZON_SESSIONS}


def calendar_indices() -> List[dict]:
    seen = []
    for window in SEASONAL_WINDOWS:
        for index in window.indices:
            if index not in seen:
                seen.append(index)
    return [{"index": i, "name": index_name(i)} for i in seen]


def _barometer_reading(window: SeasonalWindow, index: str, years: List[dict], state: dict) -> dict:
    up = [y for y in years if y["raw_return"] > 0]
    down = [y for y in years if y["raw_return"] <= 0]
    reading = {
        "after_up": {"count": len(up), "rest_up_rate": sum(1 for y in up if y["abnormal_return"] > 0) / len(up) if up else None},
        "after_down": {"count": len(down), "rest_up_rate": sum(1 for y in down if y["abnormal_return"] > 0) / len(down) if down else None},
        "this_year": None,
    }
    spans = []
    if state["status"] == "active":
        spans.append({"start": state["start"], "end": state["end"]})
    if state.get("previous"):
        spans.append(state["previous"])
    span = next((o for o in spans if o["end"][:4] == state["today"][:4]), None)
    if span:
        path = occurrence_path(window, index, span["start"], span["end"])
        if path:
            reading["this_year"] = {"signal_return": path["return"], "complete": state["status"] != "active", "through": path["through"]}
    return reading


def calendar(index: str, today: Optional[date] = None) -> dict:
    """Seasonal Calendar: every window measured on `index`, with its stats, this year's dates and the next opening."""
    if not any(index in w.indices for w in SEASONAL_WINDOWS):
        raise UnknownSeasonalWindow(index)
    stats = _stats_by_key()
    exchange = index_exchange(index)
    local_today = today or time_engine.exchange_local_date(exchange)
    dates = _session_dates(exchange, local_today)
    barometer_years = defaultdict(list)
    for row in _query("SELECT window_id, raw_return, abnormal_return FROM seasonal_window_years WHERE index_ticker = ? AND window_id IN ({})".format(
            ", ".join("?" * sum(1 for w in SEASONAL_WINDOWS if w.kind == BAROMETER))),
            (index, *(w.id for w in SEASONAL_WINDOWS if w.kind == BAROMETER))):
        barometer_years[row["window_id"]].append(row)
    windows, barometers = [], []
    for window in SEASONAL_WINDOWS:
        if index not in window.indices:
            continue
        state = live_state(window, index, local_today, dates)
        card = _card(window, index, stats.get((window.id, index)), state)
        if window.kind == BAROMETER:
            card["reading"] = _barometer_reading(window, index, barometer_years[window.id], state)
            barometers.append(card)
        else:
            windows.append(card)
    return {"index": index, "index_name": index_name(index), "today": local_today.isoformat(), "windows": windows,
            "barometers": barometers, "indices": calendar_indices(),
            "computed_at": _computed_at(stats), "computed_at_text": time_engine.fmt_stored_utc(_computed_at(stats))}


def window_detail(window_id: str, index: str, today: Optional[date] = None) -> dict:
    """Detail modal: year-by-year results, the historical cone and this (or the last) occurrence's path."""
    window = WINDOWS_BY_ID.get(window_id)
    if window is None or index not in window.indices:
        raise UnknownSeasonalWindow(window_id)
    stat = _stats_by_key().get((window_id, index))
    years = _query("SELECT start_date, end_date, year, raw_return, abnormal_return, hit FROM seasonal_window_years "
                   "WHERE window_id = ? AND index_ticker = ? ORDER BY start_date", (window_id, index))
    paths = _query("SELECT session_offset, p25, median, p75, failed_median FROM seasonal_window_paths "
                   "WHERE window_id = ? AND index_ticker = ? ORDER BY session_offset", (window_id, index))
    state = live_state(window, index, today)
    span = ({"start": state["start"], "end": state["end"]} if state["status"] == "active" else state.get("previous"))
    current = occurrence_path(window, index, span["start"], span["end"]) if span else None
    if current:
        current["active"] = state["status"] == "active"
    card = _card(window, index, stat, state)
    card.update(years=years, cone=paths, current=current,
                other_indices=[{"index": i, "name": index_name(i)} for i in window.indices])
    return card
