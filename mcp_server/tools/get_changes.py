import logging
import math
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Any, Callable, Literal, NamedTuple, Optional

import pandas as pd
from pydantic import Field

from accounts.accounts_engine import native_currencies
from config import load_config
from constants import (
    QUANT_SCAN_MIN_BARS,
    ACCOUNT_NAME_MAX_CHARS, CHANGE_HISTORY_RETENTION_DAYS, MCP_ALERT_TEXT_MAX_CHARS, MCP_ALERTS_MAX_ROWS, MCP_CHANGES_ALERT_MAX_ROWS, MCP_CHANGES_ALERT_ROW_TYPES, MCP_CHANGES_ALERT_TEXT_MAX_CHARS,
    MCP_CHANGES_BIG_MOVE_SIGMA, MCP_CHANGES_FLIPS_MAX_ROWS, MCP_CHANGES_LOG_MAX_ROWS, MCP_CHANGES_MAX_DAYS, MCP_CHANGES_NEWS_TICKERS, MCP_CHANGES_TOP_MOVERS,
)
from db.account_store import get_accounts as get_db_accounts, get_transactions_since
from db.change_history import first_change_at, get_changes_since, heat_index_scopes, history_window
from db.helpers import (
    count_alert_notifications_by_type, get_latest_hist_vol, get_news_counts_since, get_portfolio_watchlist_tickers,
    get_recent_alert_notifications, get_tracked_since,
)
from pages.page_helpers import get_portfolio_heat_row
from helpers.price_history_helpers import load_daily_close, pct_from_anchor, short_history_tickers
from news.sentiment_engine import bucket_fear_greed
from time_engine import home_exchange_day_start_utc, home_exchange_local_date
from utils import clean_display_text, is_synthetic_ticker

from ..envelope import NIGHTLY_STALE_AFTER_SECONDS, PRICE_PLACES, ExpectedGap, date_epoch, dated_part, envelope, iso_from_stored_utc, iso_utc, rounded, split_units, without_null_keys
from ..events import WRITE_MESSAGE_TYPE
from ..freshness import pending
from ..server import READ_ONLY, server

logger = logging.getLogger(__name__)

DaysArg = Annotated[int, Field(ge=1, le=MCP_CHANGES_MAX_DAYS)]
SectionName = Literal[
    "alerts", "signal_flips", "buy_recommendation_flips", "big_moves", "heat_index", "regime", "watchlist_and_targets", "transactions", "account_values", "news",
]
SectionsArg = Annotated[Optional[list[SectionName]], Field(
    min_length=1, max_length=10, description="only these parts, for a much shorter answer (left out: all ten); a part not asked for is absent, which says nothing about whether it changed",
)]

_STORED_FORMAT = "%Y-%m-%d %H:%M:%S"
_TRADING_DAYS_PER_YEAR = 252
_FIRST_SCORE_MAX_DAYS = 5  # a followed ticker is scored on the next weeknight; the rest covers a long weekend
_PRICE_TAIL_BARS = 80  # a 30-day window holds about 21 sessions; the rest covers holidays and a window start that falls on a gap
_TRANSACTION_TYPES = ("Buy", "Sell", "Dividend")
_NAMED_LIMIT = 10

_UNITS = {
    "days/since/through": f"look-back window, 1 to {MCP_CHANGES_MAX_DAYS} days: since is the local date (home exchange calendar) that many days before through (today). Each part compares the latest stored value with the value at or before since; a history that starts later uses its earliest row in the window (missing says where it starts); under 2 stored points the change is null. Histories start the first night the dashboard recorded them",
    "null": "unavailable or not comparable, never zero or unchanged; a null change always has a line in missing",
    "alerts": f"alerts raised since the start of since, total and counts cover every type over the window; rows list only {', '.join(MCP_CHANGES_ALERT_ROW_TYPES)} alerts, the newest {MCP_CHANGES_ALERT_MAX_ROWS} (id, UTC time, type, text cut to {MCP_CHANGES_ALERT_TEXT_MAX_CHARS} characters; get_alerts has the full text), truncated says more of those matched; other types are counted only (get_alerts has their rows); registered alert families only, without the MCP Write Access notices of changes made over MCP (watchlist_and_targets lists those changes; get_alerts has detail)",
    "signal_flips": f"Portfolio and Watchlist tickers whose Buy/Hold/Sell signal differs between the start and the latest score (score_history, integer scores): flips are the {MCP_CHANGES_FLIPS_MAX_ROWS} with the largest score change, flips_total and flip_pairs ('from->to': count) cover every flip, flips_truncated says more flipped; score_moves are the {MCP_CHANGES_TOP_MOVERS} largest score changes among tickers whose signal held. from_date and to_date: earliest start and latest end among the compared tickers; a row carries its own from_date or to_date only when it differs",
    "buy_recommendation_flips": f"Portfolio and Watchlist tickers whose Buy Recommendation (recommended) differs between the start and the latest daily snapshot, with rr_ratio (reward-to-risk, null when unavailable) and Pillar Confluence direction at both ends; confluence_changes lists changed confluence_direction (null direction = no confluence, not missing data), reversals between two directions first, at most {MCP_CHANGES_FLIPS_MAX_ROWS}; confluence_total and confluence_pairs ('from->to': count, none = no confluence) cover every change, confluence_truncated says more changed. from_date and to_date: the dates most rows share; a row carries its own only when it differs. notes describes a history shorter than the window",
    "big_moves": f"move_pct: percent change in the stored daily close from the last close at or before since (from_date) to the latest (to_date), in the ticker's quote currency (GBp = pence); a row carries its own from_date or to_date only when it differs from the section's. normal_move_pct: hist_vol_20 (annualised standard deviation of daily log returns over 20 sessions) / sqrt({_TRADING_DAYS_PER_YEAR}) x sqrt(sessions between the closes), in percent. sigma = move_pct / normal_move_pct (signed); big when |sigma| >= {MCP_CHANGES_BIG_MOVE_SIGMA:g}. rows holds every big mover, top_movers the {MCP_CHANGES_TOP_MOVERS} largest |move_pct| among the rest; no hist_vol_20 means null sigma, never big. Held and watched tickers only; Treasury Bills and Pension tickers are skipped (no price history)",
    "heat_index": "per scope ('all' and each Trading account): phi_score is the 0-100 Portfolio Heat Index (higher is hotter), tier GREEN, YELLOW or RED, with the VaR, correlation and drawdown tiers, at the start and now; phi_change is latest minus start (null before any history exists). notes describes a history shorter than the window",
    "regime": "start and latest Market Regime (HMM: Bull, Chop, High Volatility), US and UK turbulence class (Normal, Volatile, Crash), Market Stress score (0-1, higher is more abnormal; no label) and Fear & Greed (0-100 with its bucket); changed is true when the label differs, change is latest minus start",
    "watchlist_and_targets": f"Watchlist (watchlist_add, watchlist_remove) and Position Target (target_set, target_clear) changes since the start of since, newest first, at most {MCP_CHANGES_LOG_MAX_ROWS} (truncated); old_*/new_* are the low (buy) and high (sell) target prices in the quote currency (GBp = pence), each omitted when unset; source is dashboard, mcp, automatic or maintenance; reason only for automatic clearing; account is the account's name or Watchlist",
    "transactions": f"Trading-account Buy, Sell and Dividend rows dated on or after since, newest first, at most {MCP_ALERTS_MAX_ROWS} (truncated), as stored: unit_price per share in currency (in pence when price_in_pence is true), fee in currency, quantity in shares; Treasury Bill rows included",
    "account_values": "per Trading account: total_value (cash plus holdings, base currency) from the nightly snapshot at the start and latest, change and change_pct; deposits and withdrawals are not removed, so this is not performance (get_accounts has that)",
    "news": f"stored articles of all feeds published since the start of since, counted per Portfolio and Watchlist ticker; the {MCP_CHANGES_NEWS_TICKERS} busiest listed with newest_at (UTC); no headlines (get_news has them). Articles are kept for the news age setting (7 days by default), so a longer window is partly covered (missing says how many days)",
    "note": "present only when a row cap hides rows in alerts, signal_flips, buy_recommendation_flips, watchlist_and_targets or transactions: how many are shown and what counts or lists the rest, if anything does",
    "as_of": "newest data date behind the snapshot parts; each part has its own as_of. Event parts (alerts, watchlist_and_targets, transactions, news) carry their newest row's time",
}

_LABELS = {
    "alerts": "Alerts", "signal_flips": "Signal history", "buy_recommendation_flips": "Buy Recommendation history", "big_moves": "Price moves",
    "heat_index": "Portfolio Heat Index history", "regime": "Market regime history", "watchlist_and_targets": "Watchlist and Position Target change log",
    "transactions": "Account transactions", "account_values": "Account value history", "news": "News counts",
}


class _Window(NamedTuple):
    days: int
    since: str
    through: str
    since_stamp: str
    since_epoch: float
    tickers: list


def _named(items) -> str:
    items = sorted(items)
    return ", ".join(items[:_NAMED_LIMIT]) + (f" and {len(items) - _NAMED_LIMIT} more" if len(items) > _NAMED_LIMIT else "")


def _days_between(first: str, last: str) -> int:
    return (date.fromisoformat(last) - date.fromisoformat(first)).days


def _history_notes(name: str, series: dict, window: _Window, unit: str, missing: list, recent: frozenset = frozenset(), new: frozenset = frozenset()) -> dict:
    """Adds the lines for a history that starts late or has too few points to `missing` (a list the caller may pass as the part's own notes), and returns the entries that can be compared; a late start of a key in `recent` (a recent listing) or `new` (followed only since the window began) is an expected gap."""
    if not series:
        missing.append(f"{name} history is empty, so no change can be computed")
        return {}
    last_date = max(v["last"]["date"] for v in series.values())
    late = {k: v["first"]["date"] for k, v in series.items() if not v["anchored"]}
    new = new - recent
    for group, gap, label in (
        ({k: d for k, d in late.items() if k not in recent and k not in new}, str, ""),
        ({k: d for k, d in late.items() if k in recent}, ExpectedGap, " (recent listings)"),
        ({k: d for k, d in late.items() if k in new}, ExpectedGap, " (added in this period)"),
    ):
        if not group:
            continue
        starts = sorted(set(group.values()))
        share, its = ("", "its") if len(group) == len(series) else (f" for {len(group)} of {len(series)} {unit}", "their")
        share += label
        if len(starts) == 1:
            missing.append(gap(f"{name} history starts on {starts[0]}{share}, so {its} change covers {_days_between(starts[0], last_date)} days"))
        else:
            missing.append(gap(f"{name} history starts between {starts[0]} and {starts[-1]}{share}, so {its} change covers fewer than {window.days} days"))
    single = [k for k, v in series.items() if v["first"]["date"] == v["last"]["date"]]
    for group, gap, label in (([k for k in single if k not in new], str, ""), ([k for k in single if k in new], ExpectedGap, " (added in this period)")):
        if group:
            missing.append(gap(f"{name} has a single stored point for {_named(str(k) or name for k in group)}{label}, so its change is null"))
    return {k: v for k, v in series.items() if v["first"]["date"] != v["last"]["date"]}


def _newest_note(shown: int, noun: str) -> str:
    return f"Showing the newest {shown} {noun}; older ones in the window are not listed"


def _followed_since_start(series: dict, window: _Window) -> frozenset:
    """The tickers added to the Watchlist or first traded inside the window whose history begins within _FIRST_SCORE_MAX_DAYS of that; any other late start stays a possible fault."""
    found = set()
    for ticker, since in get_tracked_since([k for k, v in series.items() if not v["anchored"]]).items():
        if since >= (window.since_stamp if len(since) > 10 else window.since) and abs(_days_between(since[:10], series[ticker]["first"]["date"])) <= _FIRST_SCORE_MAX_DAYS:
            found.add(ticker)
    return frozenset(found)


def _alerts(window: _Window, missing: list) -> dict:
    counts = count_alert_notifications_by_type(window.since_stamp, exclude_types=(WRITE_MESSAGE_TYPE,))
    row_total = sum(n for t, n in counts.items() if t in MCP_CHANGES_ALERT_ROW_TYPES)
    fetched = get_recent_alert_notifications(window.since_stamp, MCP_CHANGES_ALERT_MAX_ROWS, exclude_types=(WRITE_MESSAGE_TYPE,), include_types=MCP_CHANGES_ALERT_ROW_TYPES)
    rows = [
        {"id": r["id"], "at": iso_from_stored_utc(r["timestamp"]), "type": r["message_type"], "text": clean_display_text(r["message_text"], MCP_CHANGES_ALERT_TEXT_MAX_CHARS)}
        for r in fetched
    ]
    payload = {"total": sum(counts.values()), "counts": counts, "rows": rows, "truncated": row_total > MCP_CHANGES_ALERT_MAX_ROWS}
    if payload["truncated"]:
        payload["note"] = f"Showing {len(rows)} of {row_total} alerts; call get_alerts for the rest"
    return dated_part(None, payload, as_of=rows[0]["at"] if rows else None, ages=False)


def _pair_counts(rows: list, start: str, end: str) -> dict:
    counts: dict = {}
    for r in rows:
        pair = f"{r[start] or 'none'}->{r[end] or 'none'}"
        counts[pair] = counts.get(pair, 0) + 1
    return dict(sorted(counts.items(), key=lambda item: (-item[1], item[0])))


def _share_dates(rows: list) -> dict:
    """The from_date and to_date most rows share, once for the section; each row keeps only a date that differs."""
    shared = {}
    for key in ("from_date", "to_date") if rows else ():
        shared[key] = Counter(r[key] for r in rows).most_common(1)[0][0]
        for row in rows:
            if row[key] == shared[key]:
                del row[key]
    return shared


def _split_short(tickers: list, missing: list, text) -> None:
    """Recent listings (fewer stored bars than the Quant Scan needs) are an expected gap; the other tickers a possible fault."""
    short = short_history_tickers(tickers)
    for group, gap in (([t for t in tickers if t not in short], str), ([t for t in tickers if t in short], ExpectedGap)):
        if group:
            missing.append(gap(text(_named(group), gap is ExpectedGap)))


def _signal_flips(window: _Window, missing: list) -> dict:
    series = history_window("score_history", window.since, window.tickers)
    absent = [t for t in window.tickers if t not in series]
    if series and absent:
        tracked = get_tracked_since(absent)
        unscored = [t for t in absent if t in tracked and _days_between(tracked[t][:10], window.through) <= _FIRST_SCORE_MAX_DAYS]
        if unscored:
            missing.append(ExpectedGap(f"No Signal history yet for {_named(unscored)} (added in this period), so their signal change is null; the Quant Scan scores them on its next weeknight run"))
            absent = [t for t in absent if t not in unscored]
        _split_short(absent, missing, lambda names, short: f"No Signal history for {names}, so their signal change is null; the Quant Scan scores a ticker only once it has {QUANT_SCAN_MIN_BARS} daily bars, so a recent listing has none" + ("; these have fewer stored bars" if short else ""))
    comparable = _history_notes("Signal", series, window, "tickers", missing, frozenset(short_history_tickers(list(series))), _followed_since_start(series, window))
    flips, moves = [], []
    from_date = min((v["first"]["date"] for v in comparable.values()), default=None)
    to_date = max((v["last"]["date"] for v in comparable.values()), default=None)
    for ticker, entry in comparable.items():
        first, last = entry["first"], entry["last"]
        row = {
            "ticker": ticker, "from_signal": first["signal"], "to_signal": last["signal"], "from_score": first["score"], "to_score": last["score"],
        }
        if first["date"] != from_date:
            row["from_date"] = first["date"]
        if last["date"] != to_date:
            row["to_date"] = last["date"]
        (flips if first["signal"] != last["signal"] else moves).append(row)
    by_score_change = lambda r: (-abs(r["to_score"] - r["from_score"]), r["ticker"])  # noqa: E731
    moves = [r for r in moves if r["to_score"] != r["from_score"]]
    last_date = max((v["last"]["date"] for v in series.values()), default=None)
    payload = {
        "tickers_compared": len(comparable), "flips_total": len(flips), "flip_pairs": _pair_counts(flips, "from_signal", "to_signal"),
        "flips": sorted(flips, key=by_score_change)[:MCP_CHANGES_FLIPS_MAX_ROWS], "flips_truncated": len(flips) > MCP_CHANGES_FLIPS_MAX_ROWS,
        "score_moves": sorted(moves, key=by_score_change)[:MCP_CHANGES_TOP_MOVERS],
    }
    if comparable:
        payload = {"from_date": from_date, "to_date": to_date, **payload}
    if payload["flips_truncated"]:
        payload["note"] = f"Showing {MCP_CHANGES_FLIPS_MAX_ROWS} of {len(flips)} flips, the largest score changes; flip_pairs counts them all"
    return dated_part(None if last_date is None else date_epoch(last_date), payload, as_of=last_date)


def _buy_recommendation_flips(window: _Window, missing: list) -> dict:
    series = history_window("buy_recommendation_history", window.since, window.tickers)
    notes: list[str] = []
    comparable = _history_notes("Buy Recommendation", series, window, "tickers", notes) if series or not pending("buy_recommendation_history") else {}
    flips, confluence = [], []
    for ticker, entry in sorted(comparable.items()):
        first, last = entry["first"], entry["last"]
        dates = {"from_date": first["date"], "to_date": last["date"]}
        if bool(first["recommended"]) != bool(last["recommended"]):
            flips.append({
                "ticker": ticker, "from_recommended": bool(first["recommended"]), "to_recommended": bool(last["recommended"]),
                "from_rr_ratio": first["rr_ratio"], "to_rr_ratio": last["rr_ratio"],
                "from_confluence_direction": first["confluence_direction"], "to_confluence_direction": last["confluence_direction"], **dates,
            })
        if first["confluence_direction"] != last["confluence_direction"]:
            confluence.append({"ticker": ticker, "from_direction": first["confluence_direction"], "to_direction": last["confluence_direction"], **dates})
    last_date = max((v["last"]["date"] for v in series.values()), default=None)
    confluence.sort(key=lambda c: (c["from_direction"] is None or c["to_direction"] is None, c["ticker"]))
    pairs, truncated = _pair_counts(confluence, "from_direction", "to_direction"), len(confluence) > MCP_CHANGES_FLIPS_MAX_ROWS
    shown = confluence[:MCP_CHANGES_FLIPS_MAX_ROWS]
    payload = {
        "tickers_compared": len(comparable), **_share_dates(flips + shown), "flips": flips, "confluence_total": len(confluence), "confluence_pairs": pairs,
        "confluence_changes": shown, "confluence_truncated": truncated, "notes": notes,
    }
    if payload["confluence_truncated"]:
        payload["note"] = f"Showing {MCP_CHANGES_FLIPS_MAX_ROWS} of {len(confluence)} confluence changes, reversals first; confluence_pairs counts them all"
    return dated_part(None if last_date is None else date_epoch(last_date), payload, as_of=last_date, job_id="ml_inference_job")


def _mover_row(ticker: str, close: pd.Series, since: pd.Timestamp, vol: Optional[float], currency: Optional[str], late: list) -> Optional[dict]:
    before = close[close.index <= since]
    if before.empty:
        window_closes = close[close.index > since]
        if len(window_closes) < 2:
            return None
        start_date, start = window_closes.index[0], float(window_closes.iloc[0])
        late.append(ticker)
    else:
        start_date, start = before.index[-1], float(before.iloc[-1])
    end_date, end = close.index[-1], float(close.iloc[-1])
    if end_date <= start_date or start <= 0:
        return None
    sessions = int((close.index > start_date).sum())
    move = pct_from_anchor(end, start)
    normal = None if not vol or vol <= 0 else vol / math.sqrt(_TRADING_DAYS_PER_YEAR) * math.sqrt(sessions) * 100
    return {
        "ticker": ticker, "move_pct": round(move, 2), "normal_move_pct": None if normal is None else round(normal, 2),
        "sigma": None if normal is None else round(move / normal, 2), "from_date": start_date.date().isoformat(), "to_date": end_date.date().isoformat(),
        "from_close": round(start, 4), "to_close": round(end, 4), "currency": currency, "_big": normal is not None and abs(move) >= MCP_CHANGES_BIG_MOVE_SIGMA * normal,
    }


def _big_moves(window: _Window, missing: list) -> dict:
    tickers = [t for t in window.tickers if not is_synthetic_ticker(t)]
    vols = get_latest_hist_vol(tickers)
    currencies = native_currencies(tickers)
    since = pd.Timestamp(window.since)
    rows, no_history, late = [], [], []
    for ticker in tickers:
        close = load_daily_close(ticker, read_only=True, tail=_PRICE_TAIL_BARS)
        row = None if close is None else _mover_row(ticker, close, since, vols.get(ticker, (None, None))[0], currencies.get(ticker), late)
        if row is None:
            no_history.append(ticker)
        else:
            rows.append(row)
    if no_history:
        missing.append(f"No move for {_named(no_history)}: the stored daily closes do not give two closes inside or before the window")
    if late:
        _split_short(late, missing, lambda names, short: f"Daily close history starts after {window.since} for {names}, so their move covers fewer than {window.days} days" + ("; these are recent listings" if short else ""))
    no_vol = [r["ticker"] for r in rows if r["normal_move_pct"] is None]
    if no_vol:
        _split_short(no_vol, missing, lambda names, short: f"No hist_vol_20 for {names}, so their normal move and sigma are null and they are never flagged as big; hist_vol_20 comes from the Quant Scan, which scores a ticker only once it has {QUANT_SCAN_MIN_BARS} daily bars" + ("; these have fewer stored bars" if short else ""))
    ordered = sorted(rows, key=lambda r: (-abs(r["move_pct"]), r["ticker"]))
    clean = lambda r: {k: v for k, v in r.items() if k != "_big"}  # noqa: E731
    last_date = max((r["to_date"] for r in rows), default=None)
    big, movers = [clean(r) for r in ordered if r["_big"]], [clean(r) for r in ordered if not r["_big"]][:MCP_CHANGES_TOP_MOVERS]
    payload = {
        "sigma_threshold": MCP_CHANGES_BIG_MOVE_SIGMA, "tickers_compared": len(rows), **_share_dates(big + movers), "rows": big, "top_movers": movers,
    }
    return dated_part(None if last_date is None else date_epoch(last_date), payload, as_of=last_date)


def _heat_entry(label: str, scope: str, entry: Optional[dict], window: _Window, missing: list, notes: list) -> dict:
    def point(row: dict, day: str) -> dict:
        return {key: row[key] for key in ("phi_score", "tier", "var_tier", "correlation_tier", "drawdown_tier")} | {"date": day}

    if entry is None:
        current = get_portfolio_heat_row(scope)
        if not pending("heat_index_method"):
            notes.append(f"Heat Index history is empty for {label} (recorded from the first Risk Orchestrator Scan after the history began), so its change is null")
        latest = None if current is None else point(current, iso_from_stored_utc(current["last_updated"])[:10])
        return {"scope": scope, "label": label, "start": None, "latest": latest, "phi_change": None}
    if entry["first"]["date"] == entry["last"]["date"]:
        return {"scope": scope, "label": label, "start": None, "latest": point(entry["last"], entry["last"]["date"]), "phi_change": None}
    first, last = entry["first"], entry["last"]
    change = None if first["phi_score"] is None or last["phi_score"] is None else round(last["phi_score"] - first["phi_score"], 2)
    if change is None:
        missing.append(f"Heat Index score is unavailable at the start or now for {label}, so phi_change is null")
    return {"scope": scope, "label": label, "start": point(first, first["date"]), "latest": point(last, last["date"]), "phi_change": change}


def _heat_index(window: _Window, missing: list) -> dict:
    scopes = heat_index_scopes()
    if not scopes:
        if not pending("heat_index_method"):
            missing.append("Portfolio Heat Index has not been computed yet")
        return dated_part(None, {"scopes": []}, as_of=None, ages=False)
    series = history_window("portfolio_heat_index_history", window.since)
    with_history = {s: series[s] for s, _ in scopes if s in series}
    notes: list[str] = []
    if with_history:
        _history_notes("Heat Index", with_history, window, "scopes", notes)
    entries = [_heat_entry(label, scope, series.get(scope), window, missing, notes) for scope, label in scopes]
    last_date = max((e["latest"]["date"] for e in entries if e["latest"]), default=None)
    return dated_part(None if last_date is None else date_epoch(last_date), {"scopes": entries, "notes": notes}, as_of=last_date, job_id="risk_orchestrator_job")


def _label_change(entry: dict, column: str) -> dict:
    first, last = entry["first"], entry["last"]
    return {"from": first[column], "to": last[column], "changed": first[column] != last[column], "from_date": first["date"], "to_date": last["date"]}


def _number_change(entry: dict, column: str) -> dict:
    first, last = entry["first"], entry["last"]
    return {"from": first[column], "to": last[column], "change": round(last[column] - first[column], 4), "from_date": first["date"], "to_date": last["date"]}


def _regime(window: _Window, missing: list) -> dict:
    sources = {
        "turbulence": ("market_regimes", "Market regime (turbulence class)"), "hmm": ("price_hmm_states", "Market Regime (HMM)"),
        "stress": ("market_stress_states", "Market Stress"), "fear_greed": ("fear_greed_history", "Fear & Greed"),
    }
    entries = {}
    for key, (table, name) in sources.items():
        series = history_window(table, window.since)
        entries[key] = _history_notes(name, series, window, "series", missing).get("")
    turbulence, hmm, stress, fear_greed = (entries[k] for k in sources)
    fear = None
    if fear_greed:
        fear = _number_change(fear_greed, "value") | {"from_label": bucket_fear_greed(fear_greed["first"]["value"]), "to_label": bucket_fear_greed(fear_greed["last"]["value"])}
    payload = {
        "market_regime": hmm and _label_change(hmm, "label"),
        "turbulence_class": turbulence and {"us": _label_change(turbulence, "us_regime_label"), "uk": _label_change(turbulence, "uk_regime_label")},
        "market_stress": stress and _number_change(stress, "score"),
        "fear_greed": fear,
    }
    last_dates = [e["last"]["date"] for e in entries.values() if e]
    last_date = max(last_dates, default=None)
    return dated_part(None if last_date is None else date_epoch(last_date), payload, as_of=last_date)


def _account_names() -> dict:
    return {a["id"]: clean_display_text(a["name"], ACCOUNT_NAME_MAX_CHARS) for a in get_db_accounts(include_deleted=True)}


_CHANGE_LOG_OMITTED_WHEN_NULL = ("old_low", "old_high", "new_low", "new_high", "reason")


def _change_log(window: _Window, missing: list) -> dict:
    fetched = get_changes_since(window.since_stamp, MCP_CHANGES_LOG_MAX_ROWS + 1)
    names = _account_names()
    rows = [
        without_null_keys({
            "at": iso_from_stored_utc(r["changed_at"]), "kind": r["kind"],
            "account": "Watchlist" if r["account_id"] is None else names.get(r["account_id"], "Deleted account"), "ticker": r["ticker"],
            "old_low": r["old_low"], "old_high": r["old_high"], "new_low": r["new_low"], "new_high": r["new_high"],
            "source": r["source"], "reason": clean_display_text(r["reason"], MCP_ALERT_TEXT_MAX_CHARS),
        }, _CHANGE_LOG_OMITTED_WHEN_NULL)
        for r in fetched[:MCP_CHANGES_LOG_MAX_ROWS]
    ]
    if window.days > CHANGE_HISTORY_RETENTION_DAYS:
        missing.append("The change log is pruned before the start of the window")
    first = first_change_at()
    if first is not None and first > window.since_stamp:
        missing.append(ExpectedGap(f"Watchlist and Position Target change log starts on {iso_from_stored_utc(first)[:10]}, so changes before it are not listed"))
    payload = {"rows": rows, "truncated": len(fetched) > MCP_CHANGES_LOG_MAX_ROWS}
    if payload["truncated"]:
        payload["note"] = _newest_note(len(rows), "changes")
    return dated_part(None, payload, as_of=rows[0]["at"] if rows else None, ages=False)


def _transactions(window: _Window, missing: list) -> dict:
    fetched = get_transactions_since(window.since, _TRANSACTION_TYPES, MCP_ALERTS_MAX_ROWS + 1)
    names = _account_names()
    rows = [
        {
            "date": r["txn_date"], "account": names.get(r["account_id"]), "ticker": r["ticker"], "type": r["txn_type"], "shares": r["quantity"],
            "unit_price": rounded(r["unit_price"], PRICE_PLACES), "fee": r["fee"], "currency": r["currency"], "price_in_pence": bool(r["price_in_pence"]),
        }
        for r in fetched[:MCP_ALERTS_MAX_ROWS]
    ]
    payload = {"rows": rows, "truncated": len(fetched) > MCP_ALERTS_MAX_ROWS}
    if payload["truncated"]:
        payload["note"] = _newest_note(len(rows), "transactions")
    return dated_part(None, payload, as_of=rows[0]["date"] if rows else None, ages=False)


def _account_values(window: _Window, missing: list) -> dict:
    accounts = {a["id"]: a for a in get_db_accounts() if a["account_type"] == "Trading"}
    series = history_window("account_value_history", window.since, list(accounts))
    comparable = _history_notes("Account value", series, window, "accounts", missing)
    rows = []
    for account_id, entry in sorted(comparable.items()):
        first, last = entry["first"]["total_value"], entry["last"]["total_value"]
        rows.append({
            "account_id": account_id, "scope_id": f"acct:{account_id}", "name": clean_display_text(accounts[account_id]["name"], ACCOUNT_NAME_MAX_CHARS),
            "from_date": entry["first"]["date"], "to_date": entry["last"]["date"], "from_value": first, "to_value": last,
            "change": round(last - first, 2), "change_pct": None if not first else round((last / first - 1) * 100, 2),
        })
    unsnapped = [a["name"] for aid, a in accounts.items() if aid not in series]
    if unsnapped:
        missing.append(f"No Account value history for {_named(clean_display_text(n, ACCOUNT_NAME_MAX_CHARS) or 'an account' for n in unsnapped)}")
    last_date = max((v["last"]["date"] for v in series.values()), default=None)
    return dated_part(None if last_date is None else date_epoch(last_date), {"accounts": rows}, as_of=last_date)


def _news_retention_days() -> int:
    scheduling = load_config().get("SCHEDULING", {})
    return min(int(scheduling.get(feed, {}).get("MAX_AGE_DAYS", 7)) for feed in ("NEWS_FEED", "GFETCHER"))


def _news(window: _Window, missing: list) -> dict:
    counts, oldest = get_news_counts_since(window.tickers, window.since_epoch)
    if oldest is None:
        missing.append("No news articles are stored, so the counts are unavailable")
    elif window.days > _news_retention_days():
        kept = _news_retention_days()
        missing.append(ExpectedGap(f"News is kept for {kept} days (oldest stored article {iso_utc(oldest)[:10]}), so its counts cover {kept} days"))
    rows = [{"ticker": c["ticker"], "articles": c["articles"], "newest_at": iso_utc(c["newest_at"])} for c in counts[:MCP_CHANGES_NEWS_TICKERS]]
    payload = {"articles": sum(c["articles"] for c in counts), "tickers_with_news": len(counts), "tickers": rows}
    return dated_part(None, payload, as_of=max((r["newest_at"] for r in rows), default=None), ages=False)


_PARTS: dict[str, Callable] = {
    "alerts": _alerts, "signal_flips": _signal_flips, "buy_recommendation_flips": _buy_recommendation_flips, "big_moves": _big_moves,
    "heat_index": _heat_index, "regime": _regime, "watchlist_and_targets": _change_log, "transactions": _transactions,
    "account_values": _account_values, "news": _news,
}
_PART_FEATURES = {"heat_index": "heat_index_method", "buy_recommendation_flips": "buy_recommendation_history"}
_SNAPSHOT_PARTS = ("signal_flips", "buy_recommendation_flips", "big_moves", "heat_index", "regime", "account_values")


def _as_of_epoch(as_of: Optional[str]) -> Optional[float]:
    if not as_of:
        return None
    if len(as_of) == 10:
        return date_epoch(as_of)
    return datetime.strptime(as_of, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()


_DESCRIPTION_TEXT = "What changed over the last `days` days (default 7, at most 30): alerts raised, Buy/Hold/Sell signal flips and Buy Recommendation flips and big price moves (relative to each ticker's own volatility) for Portfolio and Watchlist tickers, Portfolio Heat Index, market regime, Market Stress and Fear & Greed, Watchlist and Position Target changes, Buy/Sell/Dividend transactions, account value and news counts. Each part compares the latest stored value with the value at the start of the window; a history that is shorter than the window is named in missing (in expected when a ticker is new), except the Heat Index and Buy Recommendation histories, which are new: listed in pending_features until their job first runs, then described in that part's notes while they are still shorter than the window. Reading only, from the dashboard's stored history."
_DESCRIPTION, _INLINE_UNITS = split_units(_DESCRIPTION_TEXT, _UNITS)


@server.tool(name="get_changes", annotations=READ_ONLY, description=_DESCRIPTION)
def get_changes(days: DaysArg = 7, sections: SectionsArg = None) -> dict[str, Any]:
    parts = [name for name in _PARTS if sections is None or name in sections]
    today = home_exchange_local_date()
    since_date = today - timedelta(days=days)
    start_utc = home_exchange_day_start_utc(since_date)
    window = _Window(
        days, since_date.isoformat(), today.isoformat(), start_utc.strftime(_STORED_FORMAT), start_utc.timestamp(), get_portfolio_watchlist_tickers(),
    )
    missing: list[str] = []
    data: dict[str, Any] = {"days": days, "since": window.since, "through": window.through}
    for name in parts:
        try:
            data[name] = _PARTS[name](window, missing)
        except Exception as e:
            logger.error("get_changes %s read failed: %s", name, e)
            missing.append(f"{_LABELS[name]} could not be read")
            data[name] = None
    epochs = [e for e in (_as_of_epoch((data[n] or {}).get("as_of")) for n in _SNAPSHOT_PARTS if n in parts) if e is not None]
    units = _INLINE_UNITS and {key: text for key, text in _INLINE_UNITS.items() if key not in _PARTS or key in parts}
    return envelope(
        data, as_of=max(epochs) if epochs else None, freshness_as_of=min(epochs) if epochs else None, units=units, missing=missing, stale_after_seconds=NIGHTLY_STALE_AFTER_SECONDS,
        features=tuple(feature for part, feature in _PART_FEATURES.items() if part in parts),
    )
