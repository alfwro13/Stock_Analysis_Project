# GUI name: "Data Source Check". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.
"""Compares what other sources report with the app's Yahoo values for Portfolio/Watchlist tickers, field by field within fixed tolerances; alert-only (Data Sources plan D4)."""
import logging
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

import pandas as pd

from constants import (DAILY_DIVIDEND_COLUMN, DATA_SOURCE_CHECK_DIGEST_MAX_LINES, DATA_SOURCE_CHECK_SNAPSHOT_MAX_SESSIONS,
                       DATA_SOURCE_CHECK_UK_DAYS)
from data_sources import bar_fills, collector, finviz, lsedata, provenance, router
from data_sources.registry import market_of
from data_sources.splice import yahoo_bars
from data_sources.types import Dataset, Market
from data_sources.yahoo_equivalents import FINANCIAL_SECTOR
from db import data_source_checks as checks
from db import data_sources as store
from helpers.fundamentals_helpers import debt_to_equity_percent_scale, yahoo_sector_name
from time_engine import exchange_local_date, home_exchange_local_date, parse_stored_utc, trading_days_since, utc_to_exchange_local

logger = logging.getLogger(__name__)

NOTIFICATION_SOURCE = "data_source_disagreement"
AGREE, DISAGREE, NOT_COMPARED = "agree", "disagree", "not_compared"
US_EXCHANGE = "NYSE"


@dataclass(frozen=True)
class FieldCheck:
    field: str
    label: str
    tolerance: Optional[float]
    floor: float = 0.0
    scaled: bool = False
    notifies: bool = True
    convert: Optional[Callable] = None


# Tolerances from the probe medians in audit/data_sources/1x_map_*.md (D39). `floor` is an absolute difference that always agrees,
# for values near zero; `scaled` fields move with the price, so finviz's value is moved to the Yahoo dump's price first;
# fields that do not notify differ by definition, analyst panel or update time and are stored and shown only (D37).
FINVIZ_FIELDS = (
    FieldCheck("price", "Price", 0.005),
    FieldCheck("fifty_two_week_high", "52W High", 0.005, notifies=False),
    FieldCheck("fifty_two_week_low", "52W Low", 0.005, notifies=False),
    FieldCheck("market_cap", "Market Cap", 0.03, scaled=True),
    FieldCheck("trailing_pe", "P/E", 0.03, scaled=True, notifies=False),
    FieldCheck("forward_pe", "Forward P/E", 0.03, scaled=True, notifies=False),
    FieldCheck("price_to_sales", "P/S", 0.03, scaled=True),
    FieldCheck("price_to_book", "P/B", 0.03, scaled=True, notifies=False),
    FieldCheck("profit_margin", "Profit Margin", 0.05, floor=0.005),
    FieldCheck("roe", "ROE", 0.05, floor=0.005, notifies=False),
    FieldCheck("revenue_growth", "Sales Q/Q", 0.05, floor=0.005),
    FieldCheck("current_ratio", "Current Ratio", 0.05, floor=0.02),
    FieldCheck("debt_to_equity", "Debt/Eq", 0.05, floor=1.0, convert=debt_to_equity_percent_scale, notifies=False),
    FieldCheck("target_price", "Target Price", 0.05, notifies=False),
    FieldCheck("dividend_yield", "Dividend Est. Yield", 0.10, floor=0.0005, notifies=False),
    FieldCheck("ex_dividend_date", "Dividend Ex-Date", None),
    FieldCheck("sector", "Sector", None, convert=yahoo_sector_name),
    FieldCheck("beta", "Beta", 0.25, notifies=False),
    FieldCheck("short_interest", "Short Float", 0.25, floor=0.005, notifies=False),
    FieldCheck("institutional_ownership", "Inst Own", 0.25, floor=0.01, notifies=False),
    FieldCheck("recommendation_mean", "Recom", 0.25, notifies=False),
)
UK_CLOSE = FieldCheck("close", "Close", 0.02)
# Yahoo nets a lender's interest expense out of revenue and finviz does not, and a financial company's balance sheet has no current/non-current split.
FINANCIALS_NOT_COMPARED = frozenset({"profit_margin", "price_to_sales", "revenue_growth", "current_ratio"})
# Yahoo gives 0 for a margin it does not publish (losses many times revenue) and for no declared dividend, where finviz shows a figure or an estimate.
YAHOO_ZERO_NOT_COMPARED = frozenset({"profit_margin", "dividend_yield"})
FIELD_LABELS = {**{c.field: c.label for c in FINVIZ_FIELDS}, UK_CLOSE.field: "Daily close"}


def _number(value) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def verdict(check: FieldCheck, value, yahoo_value) -> tuple[str, Optional[float]]:
    """(verdict, relative difference); a value missing on either side is not compared, never a disagreement."""
    if check.tolerance is None:
        if value in (None, "") or yahoo_value in (None, ""):
            return NOT_COMPARED, None
        return (AGREE if value == yahoo_value else DISAGREE), None
    a, b = _number(value), _number(yahoo_value)
    if a is None or b is None:
        return NOT_COMPARED, None
    gap = abs(a - b)
    relative = gap / abs(b) if b else None
    if gap <= check.floor or (relative is not None and relative <= check.tolerance):
        return AGREE, relative
    return DISAGREE, relative


def _not_compared(field: str, value, yahoo_value, sector: Optional[str], report_currency: Optional[str], as_of: str) -> bool:
    """A pair the two sources define differently, which is logged as not compared and never notifies."""
    if field in FINANCIALS_NOT_COMPARED and sector == FINANCIAL_SECTOR:
        return True
    if field == "revenue_growth" and report_currency not in (None, "USD"):
        return True  # finviz turns each quarter into USD first, Yahoo grows the reporting currency's figures
    if field in YAHOO_ZERO_NOT_COMPARED and _number(yahoo_value) == 0 and _number(value):
        return True
    if field == "ex_dividend_date" and value and yahoo_value:
        return (value > as_of) != (yahoo_value > as_of)  # one source has the next declared date, the other still the last one
    return False


def _close_on(closes: Optional[pd.Series], day: str) -> Optional[float]:
    if closes is None or closes.empty:
        return None
    index = pd.DatetimeIndex(closes.index).tz_localize(None).normalize()
    match = closes[index == pd.Timestamp(day)]
    return _number(match.iloc[-1]) if not match.empty else None


def _dump_price(info: Optional[dict]) -> Optional[float]:
    if not info:
        return None
    return _number(info.get("currentPrice")) or _number(info.get("regularMarketPrice"))


def _snapshot_is_current(seen_at: str) -> bool:
    seen = parse_stored_utc(seen_at)
    if seen is None:
        return False
    seen_day = utc_to_exchange_local(seen, US_EXCHANGE).date()
    return trading_days_since(seen_day, exchange_local_date(US_EXCHANGE), (US_EXCHANGE,)) <= DATA_SOURCE_CHECK_SNAPSHOT_MAX_SESSIONS


def finviz_rows(ticker: str, snapshot: dict, signals: dict, info: Optional[dict], closes: Optional[pd.Series], filled: frozenset = frozenset()) -> list[tuple]:
    """(field, as_of, value, yahoo_value, diff, tolerance, verdict, notifies) for one stored finviz snapshot. A field in filled has its stock_signals value from another source because Yahoo gave none: it is logged as not compared and never notifies, so its open disagreement closes; a plain missing value keeps it open."""
    payload, as_of = snapshot["payload"], snapshot["as_of_date"]
    finviz_price, dump_price = _number(payload.get("Price")), _dump_price(info)
    scale = dump_price / finviz_price if finviz_price and dump_price else None
    yahoo = {**signals, **dict.fromkeys(filled), "price": _close_on(closes, as_of), "recommendation_mean": (info or {}).get("recommendationMean")}
    sector = yahoo.get("sector") or yahoo_sector_name(payload.get("Sector"))
    report_currency = (info or {}).get("financialCurrency")
    rows = []
    for check in FINVIZ_FIELDS:
        value = payload.get(check.label)
        if check.convert is not None and value is not None:
            value = check.convert(value)
        if check.scaled:
            value = value * scale if _number(value) is not None and scale is not None else None
        if check.field in filled or _not_compared(check.field, value, yahoo.get(check.field), sector, report_currency, as_of):
            rows.append((check.field, as_of, value, yahoo.get(check.field), None, check.tolerance, NOT_COMPARED, 0))
            continue
        result, diff = verdict(check, value, yahoo.get(check.field))
        rows.append((check.field, as_of, value, yahoo.get(check.field), diff, check.tolerance, result, int(check.notifies)))
    return rows


def _latest_ex_dividend(history: pd.DataFrame, info: Optional[dict]) -> Optional[pd.Timestamp]:
    """Yahoo's bars before this date are dividend-adjusted, LSE Data's are not, so only later dates are compared (D36)."""
    from utils import epoch_to_iso_date

    dates = []
    if DAILY_DIVIDEND_COLUMN in history.columns:
        paid = history.index[history[DAILY_DIVIDEND_COLUMN].fillna(0) > 0]
        if len(paid):
            dates.append(pd.Timestamp(paid.max()).tz_localize(None).normalize())
    for key in ("exDividendDate", "lastDividendDate"):
        iso = epoch_to_iso_date((info or {}).get(key))
        if iso:
            dates.append(pd.Timestamp(iso))
    newest = pd.DatetimeIndex(history.index).tz_localize(None).normalize().max() if len(history) else None
    dates = [d for d in dates if newest is None or d <= newest]
    return max(dates) if dates else None


def uk_close_rows(ticker: str, bars: pd.DataFrame, history: Optional[pd.DataFrame], info: Optional[dict]) -> list[tuple]:
    """One row per LSE Data bar date; a date Yahoo lacks or one before its latest ex-dividend date is not compared."""
    yahoo = history["Close"] if history is not None and "Close" in history.columns else None
    ex_date = _latest_ex_dividend(history, info) if history is not None else None
    rows = []
    for stamp, close in bars["Close"].dropna().items():
        day = pd.Timestamp(stamp).tz_localize(None).normalize()
        yahoo_close = None if ex_date is not None and day < ex_date else _close_on(yahoo, day.date().isoformat())
        result, diff = verdict(UK_CLOSE, _number(close), yahoo_close)
        rows.append((UK_CLOSE.field, day.date().isoformat(), _number(close), yahoo_close, diff, UK_CLOSE.tolerance, result, 1))
    return rows


def check_tickers() -> tuple[list[str], list[str]]:
    """(US tickers with finviz snapshots to compare, UK tickers with a verified LSE Data symbol), Portfolio first."""
    from db.helpers import get_portfolio_watchlist_tickers
    from utils import ignored_tickers_set, is_excluded_from_yahoo_fetch

    us = collector.collector_tickers()
    ignored = ignored_tickers_set()
    uk = []
    for ticker in get_portfolio_watchlist_tickers():
        if is_excluded_from_yahoo_fetch(ticker, ignored) or market_of(ticker) is not Market.UK:
            continue
        mapped = store.get_symbol(ticker, lsedata.SOURCE)
        if mapped and mapped["status"] == "verified":
            uk.append(ticker)
    return us, uk


def unavailable() -> Optional[str]:
    """Why there is nothing to check: neither finviz nor LSE Data is switched on."""
    if finviz.limits()["enabled"] or lsedata.limits()["enabled"]:
        return None
    return "finviz and LSE Data are both switched off in Settings → Data Sources"


def _empty_counts() -> dict:
    return {"tickers": 0, "agree": 0, "disagree": 0, "not_compared": 0, "opened": 0, "closed": 0,
            "stale_snapshots": 0, "uk_failed": 0, "stopped": None}


def _key(source: str, ticker: str, field: str) -> str:
    return f"{source}:{ticker}:{field}"


def _key_verdicts(rows: list[tuple]) -> dict:
    """Per source:ticker:field, the run's verdict: disagree if any date disagrees, agree if any agrees, else not compared."""
    out: dict = {}
    for row in rows:
        _, _, ticker, source, field, *_rest = row
        verdict_, notifies = row[10], row[11]
        if not notifies:
            continue
        key = (source, ticker, field)
        current = out.get(key, NOT_COMPARED)
        if verdict_ == DISAGREE or (verdict_ == AGREE and current == NOT_COMPARED):
            out[key] = verdict_
        else:
            out.setdefault(key, current)
    return out


def _digest(opened: list[tuple], rows: list[tuple]) -> str:
    newest = {}
    for row in rows:
        if row[10] == DISAGREE:
            newest.setdefault((row[3], row[2], row[4]), row)
    lines = []
    for key in opened[:DATA_SOURCE_CHECK_DIGEST_MAX_LINES]:
        row = newest[key]
        source, ticker, field = key
        apart = f"{row[8]:.1%} apart, tolerance {row[9]:.1%}" if row[8] is not None and row[9] is not None else "values differ"
        lines.append(f"- {ticker} {FIELD_LABELS.get(field, field)} ({source}, {row[5]}): {row[6]} vs Yahoo {row[7]} ({apart})")
    if len(opened) > DATA_SOURCE_CHECK_DIGEST_MAX_LINES:
        lines.append(f"- and {len(opened) - DATA_SOURCE_CHECK_DIGEST_MAX_LINES} more")
    return (f"Data Source Check: {len(opened)} new disagreement(s) between a data source and Yahoo, seen on two runs in a row. "
            "Details in the Data Source Check Log.\n" + "\n".join(lines))


def _update_ledger(run_id: int, rows: list[tuple], now: datetime, counts: dict) -> None:
    """Rule 19 presence ledger: opens after two disagreeing runs, stays quiet while open, closes when the values agree or its row does not notify (silenced, filled or rule-excluded; a missing value keeps it), and only a closed entry can open again."""
    current = _key_verdicts(rows)
    silenced = {(row[3], row[2], row[4]) for row in rows if not row[11]}
    previous = checks.previous_verdicts(run_id)
    open_now = {tuple(k.split(":", 2)) for k in checks.open_keys(NOTIFICATION_SOURCE)}
    opening, kept, closed = [], [], []
    closed.extend(open_now & silenced)
    for key, result in current.items():
        if key in open_now:
            (closed if result == AGREE else kept).append(key)
        elif result == DISAGREE and previous.get(key) == DISAGREE:
            opening.append(key)
    stamp = store.utc_stamp(now)
    created = checks.update_ledger(NOTIFICATION_SOURCE, [_key(*k) for k in opening], [_key(*k) for k in kept],
                                   [_key(*k) for k in closed], stamp, stamp[:10])
    opened = [k for k in opening if _key(*k) in set(created)]
    counts["opened"], counts["closed"] = len(opened), len(closed)
    if opened:
        from notifications.notification_engine import notify
        notify(NOTIFICATION_SOURCE, "Warning", _digest(opened, rows))


def run_data_source_check() -> dict:
    """One nightly pass on a job thread; finviz values come from the stored snapshots (never a page fetch), LSE Data UK bars are fetched while it is on."""
    from data_engine import load_or_fetch_daily_history
    from utils import load_fundamentals_dump

    counts = _empty_counts()
    reason = unavailable()
    if reason:
        counts["stopped"] = reason
        return counts
    now = datetime.now(timezone.utc)
    checked_on = home_exchange_local_date().isoformat()
    run_id = checks.start_run(store.utc_stamp(now), checked_on)
    us, uk = check_tickers()
    signals = checks.signal_rows(us)
    rows: list[tuple] = []

    def add(ticker: str, source: str, found: list[tuple]) -> None:
        rows.extend((run_id, checked_on, ticker, source, field, *rest) for field, *rest in found)

    for ticker in us:
        snapshot = checks.newest_snapshot(ticker, finviz.SOURCE)
        if snapshot is None or not _snapshot_is_current(snapshot["last_seen_at"]):
            counts["stale_snapshots"] += 1
            continue
        counts["tickers"] += 1
        history = load_or_fetch_daily_history(ticker, read_only=True)
        closes = yahoo_bars(history, bar_fills.open_fills(ticker))["Close"] if history is not None and "Close" in history.columns else None
        add(ticker, finviz.SOURCE, finviz_rows(ticker, snapshot, signals.get(ticker, {}), load_fundamentals_dump(ticker), closes,
                                                frozenset(provenance.non_yahoo(Dataset.INFO, ticker))))

    if lsedata.ADAPTER.unavailable() is None:
        start = now.date() - timedelta(days=DATA_SOURCE_CHECK_UK_DAYS)
        for ticker in uk:
            fetched = router.get(Dataset.DAILY_BARS, ticker, purpose="check", only=lsedata.SOURCE, start=start.isoformat())
            if fetched is None:
                counts["uk_failed"] += 1
                continue
            counts["tickers"] += 1
            history = load_or_fetch_daily_history(ticker, read_only=True)
            if history is not None:
                history = yahoo_bars(history, bar_fills.open_fills(ticker))
            add(ticker, lsedata.SOURCE, uk_close_rows(ticker, fetched.value, history, load_fundamentals_dump(ticker)))

    checks.save_rows(rows)
    for row in rows:
        counts[row[10]] += 1
    _update_ledger(run_id, rows, now, counts)
    checks.finish_run(run_id, store.utc_stamp(datetime.now(timezone.utc)), counts)
    return counts


def summary(counts: dict) -> str:
    if counts["stopped"]:
        return f"Data Source Check did not run: {counts['stopped']}."
    text = (f"Data Source Check: {counts['tickers']} tickers, {counts['agree']} values agree, {counts['disagree']} disagree, "
            f"{counts['not_compared']} not compared; {counts['opened']} new and {counts['closed']} resolved disagreement(s)")
    extras = [f"{counts[k]} {label}" for k, label in (("stale_snapshots", "without a current finviz snapshot"),
                                                       ("uk_failed", "LSE Data fetches failed")) if counts[k]]
    if extras:
        text += "; " + ", ".join(extras)
    return text + "."
