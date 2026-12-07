import logging
import math
from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Any, Callable, NamedTuple, Optional

import pandas as pd
from pydantic import Field

from accounts.accounts_engine import native_currencies
from config import load_config
from constants import (
    QUANT_SCAN_MIN_BARS,
    ACCOUNT_NAME_MAX_CHARS, CHANGE_HISTORY_RETENTION_DAYS, MCP_ALERT_TEXT_MAX_CHARS, MCP_ALERTS_MAX_ROWS, MCP_CHANGES_BIG_MOVE_SIGMA,
    MCP_CHANGES_MAX_DAYS, MCP_CHANGES_NEWS_TICKERS, MCP_CHANGES_TOP_MOVERS,
)
from db.account_store import get_accounts as get_db_accounts, get_transactions_since
from db.change_history import get_changes_since, heat_index_scopes, history_window
from db.helpers import (
    count_alert_notifications_by_type, get_latest_hist_vol, get_news_counts_since, get_portfolio_watchlist_tickers,
    get_recent_alert_notifications,
)
from pages.page_helpers import get_portfolio_heat_row
from helpers.price_history_helpers import load_daily_close, pct_from_anchor, short_history_tickers
from news.sentiment_engine import bucket_fear_greed
from time_engine import home_exchange_day_start_utc, home_exchange_local_date
from utils import clean_display_text, is_synthetic_ticker

from ..envelope import NIGHTLY_STALE_AFTER_SECONDS, ExpectedGap, date_epoch, dated_part, envelope, iso_from_stored_utc, iso_utc, split_units
from ..freshness import pending
from ..server import READ_ONLY, server

logger = logging.getLogger(__name__)

DaysArg = Annotated[int, Field(ge=1, le=MCP_CHANGES_MAX_DAYS)]

_STORED_FORMAT = "%Y-%m-%d %H:%M:%S"
_TRADING_DAYS_PER_YEAR = 252
_PRICE_TAIL_BARS = 80  # a 30-day window holds about 21 sessions; the rest covers holidays and a window start that falls on a gap
_TRANSACTION_TYPES = ("Buy", "Sell", "Dividend")
_NAMED_LIMIT = 10

_UNITS = {
    "days/since/through": f"the look-back window, 1 to {MCP_CHANGES_MAX_DAYS} days: since is the local date (the home exchange's calendar) that many days before through (today). Every part compares the latest stored value with the value at or before since (its start); when a history does not reach back that far its earliest row inside the window is the start and missing says where it starts and how many days the change covers; with fewer than 2 stored points the change is null. The history behind this tool is recorded by the dashboard itself, so a part can only look back to the first night it was recorded",
    "null": "unavailable or not comparable, never zero or unchanged; a null change always has a line in missing",
    "alerts": f"alerts the dashboard raised since the start of the since date, counted per type over the whole window; rows are the newest {MCP_ALERTS_MAX_ROWS} (id, UTC time, type, text cut to {MCP_ALERT_TEXT_MAX_CHARS} characters) and truncated says more matched; only registered alert families are counted (get_alerts has the detail)",
    "signal_flips": f"Portfolio and Watchlist tickers whose Buy/Hold/Sell signal differs between the start and the latest stored score (score_history, integer scores); score_moves are the {MCP_CHANGES_TOP_MOVERS} largest score changes among tickers whose signal did not change",
    "buy_recommendation_flips": "Portfolio and Watchlist tickers whose Buy Recommendation (recommended) differs between the start and the latest daily snapshot, with the reward-to-risk ratio (rr_ratio, null when unavailable) and Pillar Confluence direction at both ends; confluence_changes lists every ticker whose confluence_direction differs (null direction means no confluence, not missing data). notes describes a history that is shorter than the window; this history is new, so it is listed in pending_features until Daily ML Inference first runs and is never counted as missing",
    "big_moves": f"move_pct is the percent change in the stored daily close from the last close at or before since (from_date) to the latest stored close (to_date), in the ticker's own quote currency (GBp means pence); normal_move_pct is the typical move over the sessions between the two closes: hist_vol_20 (annualised standard deviation of daily log returns over 20 sessions) divided by the square root of {_TRADING_DAYS_PER_YEAR}, times the square root of the number of sessions, in percent. sigma = move_pct / normal_move_pct (signed); a mover is big when |sigma| >= {MCP_CHANGES_BIG_MOVE_SIGMA:g}. rows holds every big mover, top_movers the {MCP_CHANGES_TOP_MOVERS} largest |move_pct| whether big or not; a ticker without hist_vol_20 has null normal_move_pct and sigma and is never big. Held and watched tickers only; Treasury Bills and Pension tickers have no price history and are skipped",
    "heat_index": "per scope ('all' and each Trading account): phi_score is the 0-100 Portfolio Heat Index (higher is hotter) and tier GREEN, YELLOW or RED, with the VaR, correlation and drawdown component tiers, at the start and now; phi_change is latest minus start. Before any history exists the latest value comes from the current Heat Index and the change is null. notes describes a history that is shorter than the window; this history is new, so it is listed in pending_features until the Risk Orchestrator Scan first runs and is never counted as missing",
    "regime": "start and latest values of the Market Regime (HMM label Bull, Chop or High Volatility), the US and UK turbulence class (Normal, Volatile, Crash), the Market Stress score (0-1, higher is more abnormal; no label is stored) and Fear & Greed (0-100 with its bucket label); changed is true when the label differs, change is latest minus start",
    "watchlist_and_targets": f"changes to the Watchlist (watchlist_add, watchlist_remove) and Position Targets (target_set, target_clear) since the start of the since date, newest first, at most {MCP_ALERTS_MAX_ROWS} rows (truncated); old_*/new_* are the low (buy) and high (sell) Position Target prices in the ticker's quote currency (GBp means pence), null when unset; source is dashboard, mcp, automatic or maintenance; reason is set for automatic clearing; account is the account's name or Watchlist",
    "transactions": f"Buy, Sell and Dividend rows of the Trading accounts dated on or after since, newest first, at most {MCP_ALERTS_MAX_ROWS} (truncated), as stored: unit_price per share in currency (stored in pence when price_in_pence is true), fee in currency, quantity in shares; Treasury Bill tickers are real ledger rows and are included",
    "account_values": "per Trading account: total_value (cash plus holdings, base currency) from the nightly snapshot at the start and latest, change and change_pct; deposits and withdrawals are not removed, so a change is not performance (get_accounts has the performance figures)",
    "news": f"stored articles of both feeds published since the start of the since date, counted per Portfolio and Watchlist ticker, the {MCP_CHANGES_NEWS_TICKERS} busiest tickers listed with newest_at (UTC time); headlines are not included (get_news has them). Articles are pruned after the MAX_AGE_DAYS setting (7 days by default), so a longer window is only partly covered and missing says how many days are kept",
    "as_of": "the newest data date behind the snapshot parts; every part has its own as_of, stale and freshness. Parts built from events (alerts, watchlist_and_targets, transactions, news) carry the time of their newest row",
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


def _history_notes(name: str, series: dict, window: _Window, unit: str, missing: list) -> dict:
    """Adds the lines for a history that starts late or has too few points to `missing` (a list the caller may pass as the part's own notes), and returns the entries that can be compared."""
    if not series:
        missing.append(f"{name} history is empty, so no change can be computed")
        return {}
    last_date = max(v["last"]["date"] for v in series.values())
    late = {k: v["first"]["date"] for k, v in series.items() if not v["anchored"]}
    if late:
        starts = sorted(set(late.values()))
        share = "" if len(late) == len(series) else f" ({len(late)} of {len(series)} {unit})"
        if len(starts) == 1:
            missing.append(f"{name} history starts on {starts[0]}, so its change covers {_days_between(starts[0], last_date)} days{share}")
        else:
            missing.append(f"{name} history starts between {starts[0]} and {starts[-1]}{share}, so its change covers fewer than {window.days} days")
    single = [k for k, v in series.items() if v["first"]["date"] == v["last"]["date"]]
    if single:
        missing.append(f"{name} has a single stored point for {_named(str(k) or name for k in single)}, so its change is null")
    return {k: v for k, v in series.items() if v["first"]["date"] != v["last"]["date"]}


def _alerts(window: _Window, missing: list) -> dict:
    counts = count_alert_notifications_by_type(window.since_stamp)
    fetched = get_recent_alert_notifications(window.since_stamp, MCP_ALERTS_MAX_ROWS + 1)
    rows = [
        {"id": r["id"], "at": iso_from_stored_utc(r["timestamp"]), "type": r["message_type"], "text": clean_display_text(r["message_text"], MCP_ALERT_TEXT_MAX_CHARS)}
        for r in fetched[:MCP_ALERTS_MAX_ROWS]
    ]
    return dated_part(None, {"total": sum(counts.values()), "counts": counts, "rows": rows, "truncated": len(fetched) > MCP_ALERTS_MAX_ROWS}, as_of=rows[0]["at"] if rows else None, ages=False)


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
        _split_short(absent, missing, lambda names, short: f"No Signal history for {names}, so their signal change is null; the Quant Scan scores a ticker only once it has {QUANT_SCAN_MIN_BARS} daily bars, so a recent listing has none" + ("; these have fewer stored bars" if short else ""))
    comparable = _history_notes("Signal", series, window, "tickers", missing)
    flips, moves = [], []
    for ticker, entry in comparable.items():
        first, last = entry["first"], entry["last"]
        row = {
            "ticker": ticker, "from_signal": first["signal"], "to_signal": last["signal"], "from_score": first["score"], "to_score": last["score"],
            "from_date": first["date"], "to_date": last["date"],
        }
        (flips if first["signal"] != last["signal"] else moves).append(row)
    by_score_change = lambda r: (-abs(r["to_score"] - r["from_score"]), r["ticker"])  # noqa: E731
    moves = [r for r in moves if r["to_score"] != r["from_score"]]
    last_date = max((v["last"]["date"] for v in series.values()), default=None)
    payload = {"tickers_compared": len(comparable), "flips": sorted(flips, key=by_score_change), "score_moves": sorted(moves, key=by_score_change)[:MCP_CHANGES_TOP_MOVERS]}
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
    payload = {"tickers_compared": len(comparable), "flips": flips, "confluence_changes": confluence, "notes": notes}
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
        missing.append(f"Daily close history starts after {window.since} for {_named(late)}, so their move covers fewer than {window.days} days")
    no_vol = [r["ticker"] for r in rows if r["normal_move_pct"] is None]
    if no_vol:
        _split_short(no_vol, missing, lambda names, short: f"No hist_vol_20 for {names}, so their normal move and sigma are null and they are never flagged as big; hist_vol_20 comes from the Quant Scan, which scores a ticker only once it has {QUANT_SCAN_MIN_BARS} daily bars" + ("; these have fewer stored bars" if short else ""))
    ordered = sorted(rows, key=lambda r: (-abs(r["move_pct"]), r["ticker"]))
    clean = lambda r: {k: v for k, v in r.items() if k != "_big"}  # noqa: E731
    last_date = max((r["to_date"] for r in rows), default=None)
    payload = {
        "sigma_threshold": MCP_CHANGES_BIG_MOVE_SIGMA, "tickers_compared": len(rows),
        "rows": [clean(r) for r in ordered if r["_big"]], "top_movers": [clean(r) for r in ordered[:MCP_CHANGES_TOP_MOVERS]],
    }
    return dated_part(None if last_date is None else date_epoch(last_date), payload, as_of=last_date)


def _heat_entry(label: str, scope: str, entry: Optional[dict], window: _Window, missing: list, notes: list) -> dict:
    def point(row: dict, day: str) -> dict:
        return {key: row[key] for key in ("phi_score", "tier", "var_tier", "correlation_tier", "drawdown_tier")} | {"date": day}

    if entry is None:
        current = get_portfolio_heat_row(scope)
        if not pending("heat_index_history"):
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


def _change_log(window: _Window, missing: list) -> dict:
    fetched = get_changes_since(window.since_stamp, MCP_ALERTS_MAX_ROWS + 1)
    names = _account_names()
    rows = [
        {
            "at": iso_from_stored_utc(r["changed_at"]), "kind": r["kind"],
            "account": "Watchlist" if r["account_id"] is None else names.get(r["account_id"], "Deleted account"), "ticker": r["ticker"],
            "old_low": r["old_low"], "old_high": r["old_high"], "new_low": r["new_low"], "new_high": r["new_high"],
            "source": r["source"], "reason": clean_display_text(r["reason"], MCP_ALERT_TEXT_MAX_CHARS),
        }
        for r in fetched[:MCP_ALERTS_MAX_ROWS]
    ]
    if window.days > CHANGE_HISTORY_RETENTION_DAYS:
        missing.append("The change log is pruned before the start of the window")
    return dated_part(None, {"rows": rows, "truncated": len(fetched) > MCP_ALERTS_MAX_ROWS}, as_of=rows[0]["at"] if rows else None, ages=False)


def _transactions(window: _Window, missing: list) -> dict:
    fetched = get_transactions_since(window.since, _TRANSACTION_TYPES, MCP_ALERTS_MAX_ROWS + 1)
    names = _account_names()
    rows = [
        {
            "date": r["txn_date"], "account": names.get(r["account_id"]), "ticker": r["ticker"], "type": r["txn_type"], "shares": r["quantity"],
            "unit_price": r["unit_price"], "fee": r["fee"], "currency": r["currency"], "price_in_pence": bool(r["price_in_pence"]),
        }
        for r in fetched[:MCP_ALERTS_MAX_ROWS]
    ]
    return dated_part(None, {"rows": rows, "truncated": len(fetched) > MCP_ALERTS_MAX_ROWS}, as_of=rows[0]["date"] if rows else None, ages=False)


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
_SNAPSHOT_PARTS = ("signal_flips", "buy_recommendation_flips", "big_moves", "heat_index", "regime", "account_values")


def _as_of_epoch(as_of: Optional[str]) -> Optional[float]:
    if not as_of:
        return None
    if len(as_of) == 10:
        return date_epoch(as_of)
    return datetime.strptime(as_of, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()


_DESCRIPTION_TEXT = "What changed over the last `days` days (default 7, at most 30): alerts raised, Buy/Hold/Sell signal flips and Buy Recommendation flips and big price moves (relative to each ticker's own volatility) for Portfolio and Watchlist tickers, Portfolio Heat Index, market regime, Market Stress and Fear & Greed, Watchlist and Position Target changes, Buy/Sell/Dividend transactions, account value and news counts. Each part compares the latest stored value with the value at the start of the window; a history that is shorter than the window is named in missing, except the Heat Index and Buy Recommendation histories, which are new: listed in pending_features until their job first runs, then described in that part's notes while they are still shorter than the window. Reading only, from the dashboard's stored history."
_DESCRIPTION, _INLINE_UNITS = split_units(_DESCRIPTION_TEXT, _UNITS)


@server.tool(name="get_changes", annotations=READ_ONLY, description=_DESCRIPTION)
def get_changes(days: DaysArg = 7) -> dict[str, Any]:
    today = home_exchange_local_date()
    since_date = today - timedelta(days=days)
    start_utc = home_exchange_day_start_utc(since_date)
    window = _Window(
        days, since_date.isoformat(), today.isoformat(), start_utc.strftime(_STORED_FORMAT), start_utc.timestamp(), get_portfolio_watchlist_tickers(),
    )
    missing: list[str] = []
    data: dict[str, Any] = {"days": days, "since": window.since, "through": window.through}
    for name, build in _PARTS.items():
        try:
            data[name] = build(window, missing)
        except Exception as e:
            logger.error("get_changes %s read failed: %s", name, e)
            missing.append(f"{_LABELS[name]} could not be read")
            data[name] = None
    epochs = [e for e in (_as_of_epoch((data[n] or {}).get("as_of")) for n in _SNAPSHOT_PARTS) if e is not None]
    return envelope(
        data, as_of=max(epochs) if epochs else None, units=_INLINE_UNITS, missing=missing, stale_after_seconds=NIGHTLY_STALE_AFTER_SECONDS,
        features=("heat_index_history", "buy_recommendation_history"),
    )
