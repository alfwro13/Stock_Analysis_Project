import logging
import os
import sqlite3
import threading
import time
from typing import Dict, List, Optional, Sequence

import numpy as np
import pandas as pd

from config import HISTORICAL_DIR
from constants import DAILY_BAR_COLUMNS, DAILY_DIVIDEND_COLUMN, DAILY_HISTORY_HOLD_MAX_NEW_BARS, DEAD_QUOTE_MIN_BARS, PLAUSIBLE_DIVIDEND_SHARE
from data_sources import bar_fills, recent_bars
from data_sources.splice import AGREEING_SHARE, iso_days, scale_prices, splice
from db.database import upsert_instrument_session
from markets.market_session_helpers import cached_registry_exchange_map, has_reported_session, reported_session, resolve_ticker_exchange, stored_sessions
from ops.price_repair_engine import apply_saved_repairs, repaired_dates
from quant.indicators import PRICE_JUMP_LASTING_RATIO, lasting_price_jumps
from utils import contained_ticker_path, is_currency_code, is_daily_bar_still_forming, is_excluded_from_yahoo_fetch, safe_ticker_filename, write_parquet_atomic
from data_sources.yahoo_engine import REPAIRED_DAYS_ATTR, unusable_price_rows, yahoo_engine
import time_engine

logger = logging.getLogger(__name__)

SESSION_REFRESH_SECONDS = 30 * 86400
SESSION_RETRY_SECONDS = 3600
HISTORY_YEARS = 2
UNIT_FLIP_RATIO_RANGE = (70.0, 150.0)
UNIT_FLIP_PERSISTENT_BARS = 20
LISTING_BREAK_RATIO = 150.0
LISTING_BREAK_MIN_ZERO_VOLUME_BARS = 5
# Yahoo can serve a line's daily history as one dead quote (same close, no volume) for months, with only its newest bar live and reverted by the next download; RSI then reads that one bar as a run of pure gains. A suspended share that resumes keeps trading, so its jump stops being the newest bar and its history is kept.
DEAD_QUOTE_JUMP_RATIO = 1.25
# A London bar without a trade can carry a price in another currency (steps of about 1.2-1.35, the pound's rate to the euro or dollar).
OFF_SCALE_BAR_RATIO = 1.15
OFF_SCALE_RETURN_RATIO = 1.1
# Bad traded bars sit at 1.27x and more; below that they mix with real moves of volatile products and thinly traded shares.
OFF_SCALE_TRADED_BAR_RATIO = 1.25
# Overlapping closes within this band are the same listing re-adjusted for dividends; outside it (split, unit flip, reissued symbol) they cannot be joined.
STORED_PREFIX_RATIO_RANGE = (0.9, 1.1)
# yfinance's repair rebuilds a day Yahoo left out from hourly bars, which misses the closing auction and can miss hours; a stored bar further than this from it is kept only when it fits the days around it at least as well.
REBUILT_BAR_TOLERANCE = 0.05
MAX_REBUILT_RUN = 5
MAX_UNUSABLE_BARS = 3
_PRICE_COLUMNS = ("Open", "High", "Low", "Close")

_session_lookup_failed: Dict[str, float] = {}
# Every write reads the stored file first; two interleaved writers would drop the other's bars.
_history_write_lock = threading.Lock()
# File name without suffix -> when an answer for it was last held back; such an answer leaves the file's own time alone.
_held_back_at: Dict[str, float] = {}


def history_exchange(ticker: str) -> str:
    """Registry exchange first (^FTSE is LSE, not NYSE), then the ticker suffix; never HOME_EXCHANGE, which would judge AAPL's bar against the operator's home session."""
    return resolve_ticker_exchange(ticker, registry_exchange_map=cached_registry_exchange_map(), suffix_only=True)


def exchange_is_known(ticker: str) -> bool:
    """False for a currency, future, rate, coin or unknown suffix, which history_exchange() answers with New York although its sessions say nothing about the ticker's bars."""
    if has_reported_session(ticker) or ("-" in ticker and is_currency_code(ticker.rpartition("-")[2])):
        return False
    return "." not in ticker or ticker in cached_registry_exchange_map() or time_engine.ticker_exchange_or_none(ticker) is not None


def _learn_reported_session(ticker: str) -> None:
    """Runs from prepare_daily_history so every history writer learns a session on the refresh that first needs it; a failed lookup is retried after SESSION_RETRY_SECONDS and the last stored session survives it."""
    if not has_reported_session(ticker) or is_excluded_from_yahoo_fetch(ticker):
        return
    now = time.time()
    stored = stored_sessions().get(ticker)
    if stored and now - stored["updated_at"] < SESSION_REFRESH_SECONDS:
        return
    if now - _session_lookup_failed.get(ticker, 0.0) < SESSION_RETRY_SECONDS:
        return
    shape = yahoo_engine.get_session_shape(ticker)
    try:
        regular_end = time_engine.local_hm_from_epoch(shape["regular_end"], shape["tz"]) if shape else None
    except Exception as e:
        logger.error("Unusable session for %s: %s", ticker, e)
        regular_end = None
    if regular_end is None:
        _session_lookup_failed[ticker] = now
        return
    if upsert_instrument_session(ticker, shape["tz"], regular_end):
        stored_sessions()[ticker] = {"tz": shape["tz"], "regular_end": regular_end, "updated_at": now}


def _drop_in_progress_last_bar(df_daily: pd.DataFrame, df_live: Optional[pd.DataFrame], ticker: Optional[str] = None) -> pd.DataFrame:
    """Yahoo's daily endpoint often includes today's still-forming bar when queried mid-session; trim it so the stored daily history never stores a partial-session close as if it were final (same comparison market_pulse_write.fetch_and_save_pulse already makes against its own live feed). Unlike the intraday scanners' own use of is_daily_bar_still_forming(), this runs at arbitrary times of day (nightly Quantamental Analysis Engine, on-demand single-ticker fetch) rather than only while an exchange is confirmed open, so ticker must be passed to resolve whether its exchange has already closed for the day — otherwise a same-day post-close fetch is indistinguishable from a genuine mid-session one."""
    if df_live is None or df_live.empty or len(df_daily) < 2:
        return df_daily
    exchange_open = time_engine.is_market_open(history_exchange(ticker)) if ticker else None
    if is_daily_bar_still_forming(df_daily.index[-1].date(), df_live.index[-1].date(), exchange_open):
        return df_daily.iloc[:-1]
    return df_daily


def fix_unit_flips(ticker: str, df: pd.DataFrame) -> pd.DataFrame:
    """Yahoo intermittently quotes LSE bars in pounds inside a pence history (or the reverse): a Close step of 70-150x or its reciprocal is a unit flip, and every bar is rescaled to one unit: the latest run's when it lasts UNIT_FLIP_PERSISTENT_BARS bars, else the unit most bars use when the series has stepped both ways; a series that only ever stepped one way and ends in a short run may be a real change and is left alone."""
    if not ticker.endswith(".L") or len(df) < 3:
        return df
    close = df["Close"].to_numpy(float)
    previous, current = close[:-1], close[1:]
    with np.errstate(divide="ignore", invalid="ignore"):
        ratio = current / previous
    usable = (previous > 0) & (current > 0)
    low, high = UNIT_FLIP_RATIO_RANGE
    up = usable & (ratio >= low) & (ratio <= high)
    down = usable & (ratio <= 1 / low) & (ratio >= 1 / high)
    steps = np.concatenate(([0], up.astype(int) - down.astype(int)))
    if not steps.any():
        return df
    level = np.cumsum(steps)
    if len(level) - np.flatnonzero(steps)[-1] >= UNIT_FLIP_PERSISTENT_BARS:
        anchor = level[-1]
    elif up.any() and down.any():
        levels, counts = np.unique(level, return_counts=True)
        tied = levels[counts == counts.max()]
        anchor = level[-1] if level[-1] in tied else tied[-1]
    else:
        return df
    shift = level - anchor
    if not shift.any():
        return df
    columns = [c for c in _PRICE_COLUMNS if c in df.columns]
    fixed = df.copy()
    fixed[columns] = df[columns].to_numpy(float) / (100.0 ** shift)[:, None]
    if DAILY_DIVIDEND_COLUMN in df.columns:
        # A dividend can be in the rescaled bar's unit or already in the other one; only the first is an impossible share of the new price.
        low, high = PLAUSIBLE_DIVIDEND_SHARE
        for i in np.flatnonzero((shift != 0) & (df[DAILY_DIVIDEND_COLUMN].to_numpy(float) > 0) & (fixed["Close"].to_numpy(float) > 0)):
            paid, price = float(df[DAILY_DIVIDEND_COLUMN].iloc[i]), float(fixed["Close"].iloc[i])
            rescaled = paid / 100.0 ** shift[i]
            if not low <= paid / price <= high and low <= rescaled / price <= high:
                fixed.loc[df.index[i], DAILY_DIVIDEND_COLUMN] = rescaled
    return fixed


def _without_bars(df: pd.DataFrame, keep: np.ndarray) -> pd.DataFrame:
    kept = df[keep].copy()
    if DAILY_DIVIDEND_COLUMN in df.columns:
        # A dividend booked on a dropped day moves to the next bar, or pending_dividend_adjustment() would apply it a second time.
        for i in np.flatnonzero(~keep[:-1]):
            paid = df[DAILY_DIVIDEND_COLUMN].iloc[i]
            later = np.flatnonzero(keep[i + 1:])
            if paid > 0 and len(later):
                kept.loc[df.index[i + 1 + later[0]], DAILY_DIVIDEND_COLUMN] = paid
    return kept


def drop_closed_day_bars(ticker: str, df: pd.DataFrame) -> pd.DataFrame:
    """Yahoo can send thin off-exchange prints as the daily bar of a day the exchange was shut. Only a ticker whose exchange is certain is judged: currencies, futures, rates and unknown suffixes would otherwise be read as New York listings."""
    # A baseline file is named after no ticker (FTSE_BASELINE), so its name cannot tell its exchange.
    if df.empty or ticker.endswith("_BASELINE") or not exchange_is_known(ticker):
        return df
    index = pd.DatetimeIndex(df.index)
    closed = time_engine.closed_days(history_exchange(ticker), index.tz_localize(None).normalize())
    if not closed.any():
        return df
    return _without_bars(df, ~closed)


def drop_unusable_bars(ticker: str, df: pd.DataFrame) -> pd.DataFrame:
    """Drops up to MAX_UNUSABLE_BARS single bars with an impossible price (unusable_price_rows()); more of them, or two in a row, make the whole answer untrustworthy, so nothing is returned and the caller keeps the stored file."""
    bad = unusable_price_rows(ticker, df)
    if not bad.any():
        return df
    if bad.sum() > MAX_UNUSABLE_BARS or (bad[1:] & bad[:-1]).any():
        logger.error("Yahoo's daily bars of %s hold %s prices of 0 or less; the answer is not stored.", ticker, int(bad.sum()))
        return df.iloc[:0]
    logger.warning("Dropped %s daily bar(s) of %s with a price of 0 or less.", int(bad.sum()), ticker)
    return _without_bars(df, ~bad)


def drop_off_scale_bars(ticker: str, df: pd.DataFrame) -> pd.DataFrame:
    """Yahoo sends some London days as one flat bar in another currency's scale. An untraded one 15% or more away from the last good close is dropped when the next bar is back within OFF_SCALE_RETURN_RATIO; one with volume needs OFF_SCALE_TRADED_BAR_RATIO and the next traded bar back there too, because a real trade can sit between stale untraded quotes. A newest bar, or a traded one with no trade after it yet, is held back until one confirms it, except a trade that follows an untraded bar, which trim_listing_break() needs to see; a level that lasts is kept."""
    if not ticker.endswith(".L") or len(df) < 2 or not set(DAILY_BAR_COLUMNS) <= set(df.columns):
        return df
    close = df["Close"].to_numpy(float)
    volume = df["Volume"].to_numpy(float)
    flat = (close > 0) & (volume >= 0)
    for column in ("Open", "High", "Low"):
        flat &= df[column].to_numpy(float) == close

    def apart(value: float, reference: float, limit: float) -> bool:
        return not 1 / limit <= value / reference <= limit

    keep = np.ones(len(df), dtype=bool)
    for i in np.flatnonzero(flat):
        good = i - 1
        while good >= 0 and not (keep[good] and close[good] > 0):
            good -= 1
        traded = volume[i] > 0
        if good < 0 or not apart(close[i], close[good], OFF_SCALE_TRADED_BAR_RATIO if traded else OFF_SCALE_BAR_RATIO):
            continue
        next_trade = (np.flatnonzero(volume[i + 1:] > 0)[:1] + i + 1).tolist() if traded else []
        after = [i + 1, *next_trade] if i + 1 < len(df) else []
        keep[i] = any(apart(close[j], close[good], OFF_SCALE_RETURN_RATIO) for j in after) or (traded and not next_trade and volume[i - 1] == 0)
    if keep.all():
        return df
    logger.info("Dropped %s off-scale daily bar(s) for %s: %s.", int((~keep).sum()), ticker, ", ".join(str(d.date()) for d in df.index[~keep]))
    return _without_bars(df, keep)


def stored_cut(ticker: str) -> Optional[pd.Timestamp]:
    try:
        day = bar_fills.history_cut(ticker)
    except sqlite3.Error as e:
        logger.error("History cut of %s could not be read; its bars are stored without it: %s", ticker, e)
        return None
    return pd.Timestamp(day) if day else None


def after_cut(df: pd.DataFrame, cut: Optional[pd.Timestamp]) -> pd.DataFrame:
    if cut is None or df.empty:
        return df
    index = df.index.tz_localize(None) if df.index.tz is not None else df.index
    return df if index[0] >= cut else df[index >= cut]


def _record_cut(ticker: str, first_kept: pd.Timestamp, reason: str) -> None:
    try:
        bar_fills.record_history_cut(ticker, first_kept.date().isoformat(), reason)
    except sqlite3.Error as e:
        logger.error("History cut of %s could not be recorded; a later download may restore the dropped bars: %s", ticker, e)


def trim_listing_break(ticker: str, df: pd.DataFrame) -> pd.DataFrame:
    """A symbol reissued to another company keeps the earlier company's bars, then a run of zero-volume prints, then a jump of more than LISTING_BREAK_RATIO to the first traded bar; a dead quote is at least DEAD_QUOTE_MIN_BARS zero-volume bars at one close, then a newest bar traded more than DEAD_QUOTE_JUMP_RATIO away. The bars before either jump cannot be compared with the traded bar, so they are dropped, and the cut is stored so no later download or merge brings them back."""
    if len(df) < 2 or "Volume" not in df.columns:
        return df
    close = df["Close"].to_numpy(float)
    volume = df["Volume"].to_numpy(float)
    with np.errstate(divide="ignore", invalid="ignore"):
        ratio = close[1:] / close[:-1]
    usable = (close[:-1] > 0) & (close[1:] > 0) & (volume[1:] > 0)
    jumps = np.flatnonzero(usable & ((ratio > DEAD_QUOTE_JUMP_RATIO) | (ratio < 1 / DEAD_QUOTE_JUMP_RATIO))) + 1
    for i in jumps[::-1]:
        zero_bars = 0
        while zero_bars < i and volume[i - 1 - zero_bars] == 0:
            zero_bars += 1
        step = close[i] / close[i - 1]
        if zero_bars >= LISTING_BREAK_MIN_ZERO_VOLUME_BARS and (step > LISTING_BREAK_RATIO or step < 1 / LISTING_BREAK_RATIO):
            logger.info("Listing break for %s: dropped %s daily bars before %s.", ticker, i, df.index[i].date())
            _record_cut(ticker, df.index[i], "listing_break")
            return df.iloc[i:]
        if i == len(df) - 1 and zero_bars >= DEAD_QUOTE_MIN_BARS and np.allclose(close[i - zero_bars:i], close[i - 1], rtol=1e-9, atol=0.0):
            logger.info("Dead quote for %s: dropped %s daily bars before %s.", ticker, i, df.index[i].date())
            _record_cut(ticker, df.index[i], "dead_quote")
            return df.iloc[i:]
    return df


def clean_bars(ticker: str, df: pd.DataFrame) -> pd.DataFrame:
    sessions = drop_closed_day_bars(ticker, df)
    if len(sessions) < len(df):
        dropped = df.index.difference(sessions.index)
        logger.info("Dropped %s daily bar(s) for %s on days without a session: %s.", len(dropped), ticker, ", ".join(str(d.date()) for d in dropped[-5:]))
    return trim_listing_break(ticker, drop_off_scale_bars(ticker, fix_unit_flips(ticker, sessions)))


def prepare_daily_history(ticker: str, df: pd.DataFrame, df_live: Optional[pd.DataFrame], *, drop_missing_volume: bool = False) -> pd.DataFrame:
    """Single cleaning path for every daily-history writer so saved repairs survive any refresh; df_live=None means no live feed was fetched, so the exchange state and the bar's own date decide whether the last bar is still forming; a ticker with a Yahoo-reported session is judged by that window alone."""
    df = df[[c for c in (*DAILY_BAR_COLUMNS, DAILY_DIVIDEND_COLUMN) if c in df.columns]]
    # pandas saves attrs into parquet; the writers read this one before calling.
    df.attrs.pop(REPAIRED_DAYS_ATTR, None)
    df = df.dropna(subset=["Close", "Volume"] if drop_missing_volume else ["Close"])
    for col in ("Open", "High", "Low"):
        if col in df.columns:
            mask = (df[col] == 0) & (df["Close"] > 0)
            df.loc[mask, col] = df.loc[mask, "Close"]
    df = clean_bars(ticker, drop_unusable_bars(ticker, after_cut(df, stored_cut(ticker))))
    _learn_reported_session(ticker)
    session = reported_session(ticker)
    if session is not None:
        if not df.empty and time_engine.reported_bar_still_forming(df.index[-1].date(), *session):
            df = df.iloc[:-1]
    elif df_live is not None:
        df = _drop_in_progress_last_bar(df, df_live, ticker)
    elif not df.empty:
        exchange_open = time_engine.is_market_open(history_exchange(ticker))
        last_date = df.index[-1].date()
        if is_daily_bar_still_forming(last_date, last_date, exchange_open):
            df = df.iloc[:-1]
    return apply_saved_repairs(ticker, df)


def write_extended_history(tickers: List[str], period: str, directory) -> tuple[List[str], List[str]]:
    """Longer-than-2y daily history for a separate cache directory (never data/historical): one Yahoo download, the shared cleaning path, an atomic write per ticker; a ticker Yahoo does not answer keeps its stored file."""
    prepared, failed = [], []
    frames = yahoo_engine.get_price_history(tickers, period=period, interval="1d", force_refresh=True)
    os.makedirs(directory, exist_ok=True)
    for ticker in tickers:
        df = frames.get(ticker)
        filename = safe_ticker_filename(ticker)
        if df is None or df.empty or not filename:
            failed.append(ticker)
            continue
        df = df.copy()
        if df.index.tz is not None:
            df.index = df.index.tz_convert(None)
        df = prepare_daily_history(ticker, df, None)
        if df.empty:
            failed.append(ticker)
            continue
        write_parquet_atomic(df, os.path.join(str(directory), f"{filename}.parquet"))
        prepared.append(ticker)
    return prepared, failed


def _prepend_stored_bars(ticker: str, older: pd.DataFrame, stored: pd.DataFrame, df: pd.DataFrame) -> pd.DataFrame:
    """Yahoo can drop a new listing's first sessions from a full answer; the stored bars before its first bar are kept, rescaled to its adjustment, when the overlapping closes agree."""
    overlap = df.index.intersection(stored.index)
    if overlap.empty:
        return df
    stored_close = stored.loc[overlap, "Close"].to_numpy(float)
    answer_close = df.loc[overlap, "Close"].to_numpy(float)
    usable = (stored_close > 0) & (answer_close > 0)
    if not usable.any():
        return df
    ratio = float(np.median(answer_close[usable] / stored_close[usable]))
    low, high = STORED_PREFIX_RATIO_RANGE
    if not low <= ratio <= high:
        return df
    kept = older.copy()
    columns = [c for c in _PRICE_COLUMNS if c in kept.columns]
    kept[columns] = kept[columns].to_numpy(float) * ratio
    logger.info("Kept %s stored daily bars for %s before Yahoo's first bar %s.", len(kept), ticker, df.index[0].date())
    return trim_listing_break(ticker, pd.concat([kept, df]).sort_index())


def history_days(ticker: str) -> set:
    path = contained_ticker_path(HISTORICAL_DIR, ticker, ".parquet")
    try:
        return set(pd.read_parquet(path, columns=["Close"]).index.date) if path else set()
    except (OSError, ValueError):
        return set()


def stored_days(ticker: str) -> set:
    """Days the writer can keep when Yahoo leaves them out: in the history file or in the app's own copy of the newest bars."""
    recent = recent_bars.load(ticker)
    return history_days(ticker) | (set() if recent is None else set(recent.index.date))


def rebuilt_days(answer: pd.DataFrame, repaired_days: Sequence[str]) -> set:
    """Days yfinance's repair may have rebuilt: at most MAX_REBUILT_RUN repaired days in a row. A longer run, or one that reaches the answer's first bar, is a dividend or split correction of Yahoo's own bars."""
    if not repaired_days:
        return set()
    repaired, rebuilt, run = set(repaired_days), set(), []
    days = list(iso_days(answer))
    for day in [*days, None]:
        if day in repaired:
            run.append(day)
            continue
        if run and run[0] != days[0] and len(run) <= MAX_REBUILT_RUN:
            rebuilt.update(run)
        run = []
    return rebuilt


def _own_recent_bars(ticker: str, cut: Optional[pd.Timestamp]) -> Optional[pd.DataFrame]:
    """The app's copy of the newest Yahoo bars without the days the operator corrected or removed in Repair Data."""
    recent = recent_bars.load(ticker)
    if recent is None:
        return None
    recent = after_cut(recent[~unusable_price_rows(ticker, recent)], cut)
    corrected = repaired_dates(ticker)
    return recent[[day not in corrected for day in iso_days(recent)]]


def _store_recent_bars(ticker: str, answer: pd.DataFrame, held: Optional[pd.DataFrame], fills: Dict[str, Optional[float]], rebuilt: set) -> None:
    """Only Yahoo's own bars enter; a held bar of a session the answer lacks or rebuilt stays, on the answer's basis. An answer with fewer bars that starts after the held ones (a symbol's last bar alone) changes nothing."""
    own = answer[[day not in rebuilt for day in iso_days(answer)]]
    if own.empty:
        return
    if held is not None and not held.empty:
        if own.index[0] > held.index[0] and len(own) < len(held):
            return
        own, _ = _keep_settled_bars(ticker, own, held, fills, set(), set())
    recent_bars.save(ticker, own)


def _fits_neighbours(df: pd.DataFrame, stamp: pd.Timestamp, close: float) -> bool:
    """True when *close* moves no more between the day before and the day after than the bar df holds for that day; False without both days."""
    at = df.index.get_loc(stamp)
    if not 0 < at < len(df) - 1:
        return False
    before, held, after = df["Close"].iloc[at - 1:at + 2].to_numpy(float)
    if not min(before, held, after, close) > 0:
        return False

    def movement(value: float) -> float:
        return abs(np.log(value / before)) + abs(np.log(after / value))

    return bool(movement(close) <= movement(held) + 1e-9)


def _keep_settled_bars(ticker: str, df: pd.DataFrame, stored: pd.DataFrame, fills: Dict[str, Optional[float]], rebuilt: set, replaceable: set) -> tuple[pd.DataFrame, List[str]]:
    """Yahoo can leave a finished session out of its answers for every US ticker at once; the stored bar of such a session stays, on the answer's basis, and also replaces the approximate bar yfinance rebuilt for it. A stored bar on a day without a session is not kept, so a phantom bar Yahoo withdraws still goes. The basis comes from days yfinance did not rebuild; the days it only rescaled count, because a changed quote unit marks the whole answer as repaired. `replaceable` are the rebuilt days not yet replaced. Returns the frame and the kept days."""
    days = iso_days(stored)
    answered = set(iso_days(df))
    candidates = stored[[day not in fills and (day not in answered or day in replaceable) for day in days]]
    candidates = candidates[candidates.index > df.index[0]]
    common = df.index.intersection(stored.index[~np.isin(days, [*fills, *rebuilt])])
    if candidates.empty or common.empty:
        return df, []
    sessions = set(time_engine.exchange_sessions(history_exchange(ticker), candidates.index[0].date(), candidates.index[-1].date()))
    low, high = STORED_PREFIX_RATIO_RANGE
    rows = []
    for stamp in candidates.index:
        before = common[common < stamp]
        if before.empty or stamp.date() not in sessions:
            continue
        basis = before[-1]
        dividend = candidates.at[stamp, DAILY_DIVIDEND_COLUMN] if DAILY_DIVIDEND_COLUMN in candidates.columns else 0.0
        if dividend > 0:
            # The day's own dividend lowers the closes before it, never its own bar.
            after = common[common > stamp]
            basis = after[0] if len(after) else None
        ratio = float(df.at[basis, "Close"] / stored.at[basis, "Close"]) if basis is not None else 1.0
        if not low <= ratio <= high:
            continue
        row = candidates.loc[[stamp], [c for c in df.columns if c in candidates.columns]].copy()
        scale_prices(row, row.index, ratio)
        if stamp in df.index:
            close = float(row["Close"].iloc[0])
            if abs(close / float(df.at[stamp, "Close"]) - 1) > REBUILT_BAR_TOLERANCE and not _fits_neighbours(df, stamp, close):
                continue
            if DAILY_DIVIDEND_COLUMN in df.columns:
                row[DAILY_DIVIDEND_COLUMN] = df.at[stamp, DAILY_DIVIDEND_COLUMN]
        elif DAILY_DIVIDEND_COLUMN in df.columns and DAILY_DIVIDEND_COLUMN not in row.columns:
            row[DAILY_DIVIDEND_COLUMN] = np.nan
        elif dividend > 0 and DAILY_DIVIDEND_COLUMN in df.columns:
            # A day without a bar has its dividend on a neighbour: the bar before (yfinance) or after (_without_bars()).
            for neighbour in (*df.index[df.index < stamp][-1:], *df.index[df.index > stamp][:1]):
                if np.isclose(df.at[neighbour, DAILY_DIVIDEND_COLUMN], dividend, rtol=1e-3):
                    df = df.copy()
                    df.loc[neighbour, DAILY_DIVIDEND_COLUMN] = 0.0
        rows.append(row)
    if not rows:
        return df, []
    kept = pd.concat(rows)
    # A bar stored from a one-bar answer never passed the off-scale test that dropped its day from this answer.
    merged = pd.concat([df[~df.index.isin(kept.index)], kept]).sort_index()
    cleaned = drop_off_scale_bars(ticker, merged)
    # The answer's newest bar was already accepted; a collapsed symbol's new level is never held back.
    if merged.index[-1] == df.index[-1] != cleaned.index[-1]:
        cleaned = pd.concat([cleaned, merged.iloc[-1:]])
    return cleaned, list(iso_days(kept))


def _keep_own_bars(ticker: str, df: pd.DataFrame, recent: Optional[pd.DataFrame], fills: Dict[str, Optional[float]], rebuilt: set) -> tuple[pd.DataFrame, set]:
    """Keeps the bars of the app's own copy and returns the rebuilt days it could not replace; a fault in the copy never stops the history write."""
    if recent is None:
        return df, rebuilt
    try:
        kept, days = _keep_settled_bars(ticker, df, recent, fills, rebuilt, rebuilt)
    except Exception as e:
        logger.error("The recent daily bars of %s could not be used: %s", ticker, e)
        return df, rebuilt
    _log_kept(ticker, days, "the app's own copy")
    return kept, rebuilt - set(days)


def _log_kept(ticker: str, days: Sequence[str], origin: str) -> None:
    if days:
        logger.info("Kept %s stored daily bar(s) for %s that Yahoo left out or rebuilt, from %s: %s.", len(days), ticker, origin, ", ".join(days))


def _open_fills(ticker: str) -> Optional[Dict[str, Optional[float]]]:
    """None when the ledger cannot be read, so no stored bar can be told apart from a fallback fill."""
    try:
        return bar_fills.open_fills(ticker)
    except sqlite3.Error as e:
        logger.error("Daily bar fills of %s could not be read; Yahoo's bars are stored without them: %s", ticker, e)
        return None


def _keep_open_fills(ticker: str, df: pd.DataFrame, stored: pd.DataFrame, fills: Dict[str, Optional[float]]) -> pd.DataFrame:
    """Filled bars Yahoo's answer still lacks stay in the history, on the answer's basis, so a refresh during an outage does not reopen the gap. Fills after Yahoo's newest bar keep their prices and the answer takes their dividend factors; an older one follows the bar before it."""
    answered = set(iso_days(df))
    days = iso_days(stored)
    kept = stored[[day in fills and day not in answered for day in days]]
    kept = kept[kept.index > df.index[0]]
    common = df.index.intersection(stored.index[~np.isin(days, list(fills))])
    if kept.empty or common.empty:
        return df
    low, high = STORED_PREFIX_RATIO_RANGE
    factor = float(np.prod([fills[day] or 1.0 for day in iso_days(kept[kept.index > df.index[-1]])]))
    scaled = df.copy()
    scale_prices(scaled, scaled.index, factor)
    rows = []
    for stamp in kept.index:
        before = common[common < stamp]
        if before.empty:
            continue
        ratio = float(scaled.at[before[-1], "Close"] / stored.at[before[-1], "Close"])
        if not low <= ratio <= high:
            logger.info("Dropped the filled daily bar of %s on %s: Yahoo restated the bars before it.", ticker, stamp.date())
            return df
        row = kept.loc[[stamp]].copy()
        if stamp < df.index[-1]:
            scale_prices(row, row.index, ratio)
        rows.append(row)
    return pd.concat([scaled, *rows]).sort_index() if rows else df


def _mark_replaced_fills(ticker: str, answer: pd.DataFrame, fills: Dict[str, Optional[float]]) -> None:
    closes = {day: float(close) for day, close in zip(iso_days(answer), answer["Close"]) if day in fills}
    if not closes:
        return
    try:
        bar_fills.mark_replaced(ticker, closes)
    except sqlite3.Error as e:
        logger.error("Daily bar fills of %s replaced by Yahoo could not be marked: %s", ticker, e)


def persist_fallback_bars(ticker: str, source: str, bars: pd.DataFrame, dividends: List[dict], fetched_at: float, *, second_source_agreed: bool = False) -> int:
    """Fills the settled sessions after Yahoo's newest stored bar from another source's bars (not adjusted for dividends) and returns how many are new. The file keeps its modification time, the age of Yahoo's last answer, so readers still ask Yahoo for the real bars."""
    path = contained_ticker_path(HISTORICAL_DIR, ticker, ".parquet")
    if path is None or (ticker == bar_fills.BENCHMARK and not second_source_agreed):
        return 0
    try:
        before = os.stat(path)
        stored = pd.read_parquet(path)
    except (OSError, ValueError):
        return 0
    stored = stored[~unusable_price_rows(ticker, stored)]
    spliced = splice(stored, bar_fills.open_fills(ticker), bars, dividends, AGREEING_SHARE.get(source, 1.0))
    if spliced is None:
        return 0
    frame, filled = spliced
    frame = prepare_daily_history(ticker, frame, None)
    kept_days, held_days = set(iso_days(frame)), set(iso_days(stored))
    filled = [bar for bar in filled if bar.bar_date in kept_days]
    new = [bar.bar_date for bar in filled if bar.bar_date not in held_days]
    if not new:
        return 0
    bar_fills.record(ticker, source, filled, fetched_at)
    with _history_write_lock:
        now = os.stat(path)
        if (now.st_ino, now.st_mtime_ns) != (before.st_ino, before.st_mtime_ns):
            logger.info("Daily bars of %s not filled: the history was rewritten meanwhile.", ticker)
            return 0
        write_parquet_atomic(frame, path)
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    logger.info("Filled %s daily bar(s) of %s from %s: %s.", len(new), ticker, source, ", ".join(new))
    return len(new)


def _held_back(ticker: str, df: pd.DataFrame, path, fills: Optional[Dict[str, Optional[float]]]) -> Optional[pd.DataFrame]:
    """The stored history when the answer must not replace it, else None. Yahoo applies some reverse splits only to its newer bars and repairs them only on request, so an answer can bring back a jump the stored file does not have; a move on a day not stored yet is never judged."""
    if ticker.startswith("^") or "=" in ticker or ticker.endswith("_BASELINE"):
        return None
    jumps = lasting_price_jumps(df["Close"], window=None)
    if not jumps:
        return None
    try:
        stored = pd.read_parquet(path)
    except (OSError, ValueError):
        return None
    if "Close" not in stored.columns or stored.empty:
        return None
    # A fallback fill moves the file's last bar on while the answer is held, so it must not postpone the release.
    own = stored.index[~np.isin(list(iso_days(stored)), list(fills or ()))]
    if own.empty or int((df.index > own[-1]).sum()) > DAILY_HISTORY_HOLD_MAX_NEW_BARS:
        return None
    close = stored["Close"]
    for i, ratio in jumps:
        day, before = df.index[i], df.index[i - 1]
        # One ratio on the same two days, not lasting_price_jumps(stored): a real move that was the newest bar when stored is not confirmed there yet.
        if day in close.index and before in close.index and close[before] > 0 and close[day] / close[before] < PRICE_JUMP_LASTING_RATIO:
            logger.warning("Kept the stored daily history of %s unchanged: Yahoo's answer has a %.1fx price jump on %s that the stored bars lack.", ticker, ratio, day.date())
            return stored
    return None


def held_back_at(safe_ticker: str) -> float:
    """When this process last held back Yahoo's answer for the ticker; 0.0 when it never did."""
    return _held_back_at.get(safe_ticker, 0.0)


def write_daily_history(df: pd.DataFrame, path, repaired_days: Sequence[str] = ()) -> pd.DataFrame:
    """Stores one Yahoo answer: marks the fallback fills it replaces and keeps the ones it still lacks. repaired_days are the days yfinance's repair marked (REPAIRED_DAYS_ATTR). Returns the frame written, or the stored one when the answer is held back."""
    ticker = os.path.basename(path)[:-len(".parquet")]
    with _history_write_lock:
        fills = _open_fills(ticker)
        held = _held_back(ticker, df, path, fills)
        if held is not None:
            _held_back_at[ticker] = time.time()
            return held
        written = _merge_and_write(ticker, df, path, fills, repaired_days)
        if fills:
            _mark_replaced_fills(ticker, df, fills)
    return written


def _keep_full_future_bars(ticker: str, df: pd.DataFrame, stored: Optional[pd.DataFrame]) -> pd.DataFrame:
    """Yahoo gives a signed-out visitor only the close of a future's newest bar; a stored bar of that day with its range stays."""
    if stored is None or not ticker.endswith("=F") or not {"Open", "High", "Low"} <= set(stored.columns) & set(df.columns):
        return df
    days = df.index[df["High"] == df["Low"]].intersection(stored.index[stored["High"] > stored["Low"]])
    if not len(days):
        return df
    df = df.copy()
    columns = [c for c in DAILY_BAR_COLUMNS if c in df.columns and c in stored.columns]
    df[columns] = df[columns].astype(float)
    df.loc[days, columns] = stored.loc[days, columns].astype(float)
    return df


def _merge_and_write(ticker: str, df: pd.DataFrame, path, fills: Optional[Dict[str, Optional[float]]], repaired_days: Sequence[str]) -> pd.DataFrame:
    """Yahoo answers with a symbol's last bar alone once its listing is gone or damaged (found 2026-10-16: replacing the file erased 475-508 stored bars for 23 tickers); when the answer fails to cover at least as many stored in-window bars as it carries, the stored bars are kept and the answer is merged in. Returns the frame written."""
    try:
        stored = pd.read_parquet(path)
    except (OSError, ValueError):
        stored = None
    if stored is not None and "Close" not in stored.columns:
        stored = None
    if stored is not None:
        stored = drop_closed_day_bars(ticker, stored[~unusable_price_rows(ticker, stored)])
    cut = stored_cut(ticker)
    if cut is not None:
        if stored is not None:
            stored = after_cut(stored, cut)
        cut_answer = after_cut(df, cut)
        df = cut_answer if not cut_answer.empty else df
    answer = df
    recent = None
    rebuilt = rebuilt_days(answer, repaired_days)
    if fills is not None and not df.empty:
        try:
            recent = _own_recent_bars(ticker, cut)
        except Exception as e:
            logger.error("The recent daily bars of %s could not be used: %s", ticker, e)
    if stored is not None and not stored.empty and not df.empty:
        window_start = df.index[-1] - pd.DateOffset(years=HISTORY_YEARS)
        uncovered = len(stored[(stored.index >= window_start) & (stored.index < df.index[0])])
        if uncovered >= len(df):
            merged = pd.concat([stored[~stored.index.isin(df.index)], df]).sort_index()
            merged = merged[merged.index >= merged.index[-1] - pd.DateOffset(years=HISTORY_YEARS)]
            cleaned = drop_off_scale_bars(ticker, merged)
            # The newest bar is not held back here: a collapsed symbol gets one bar a night, so a level that lasts would never be stored.
            if cleaned.index[-1] != merged.index[-1]:
                cleaned = pd.concat([cleaned, merged.iloc[-1:]])
            df = trim_listing_break(ticker, cleaned)
            logger.info("Kept %s stored daily bars for %s: Yahoo returned only its newest bar(s).", uncovered, ticker)
        elif uncovered:
            df = _prepend_stored_bars(ticker, stored[(stored.index >= window_start) & (stored.index < df.index[0])], stored, df)
        if fills is not None:
            # The app's own copy first, because the file may hold a rebuilt bar where the copy holds Yahoo's.
            df, still_rebuilt = _keep_own_bars(ticker, df, recent, fills, rebuilt)
            df, days = _keep_settled_bars(ticker, df, stored, fills, rebuilt, still_rebuilt)
            _log_kept(ticker, days, "the history file")
        if fills:
            df = _keep_open_fills(ticker, df, stored, fills)
        stored_in_window = stored[stored.index >= df.index[-1] - pd.DateOffset(years=HISTORY_YEARS)]
        if len(df) < len(stored_in_window):
            logger.warning(
                "Daily history for %s shrank from %s to %s bars in the %s-year window (first bar %s -> %s).",
                ticker, len(stored_in_window), len(df), HISTORY_YEARS,
                stored_in_window.index[0].date(), df.index[0].date(),
            )
    elif recent is not None:
        df, _ = _keep_own_bars(ticker, df, recent, fills, rebuilt)
    df = _keep_full_future_bars(ticker, df, stored)
    write_parquet_atomic(df, path)
    if fills is not None and not answer.empty:
        try:
            _store_recent_bars(ticker, answer, recent, fills, rebuilt)
        except Exception as e:
            logger.error("The recent daily bars of %s could not be updated: %s", ticker, e)
    return df


def persist_daily_history(ticker: str, df: pd.DataFrame, df_live: Optional[pd.DataFrame]) -> bool:
    safe_ticker = safe_ticker_filename(ticker)
    if not safe_ticker:
        logger.warning("Skipping historical write for unsafe ticker %r.", ticker)
        return False
    history_root = os.path.realpath(HISTORICAL_DIR)
    path = os.path.realpath(os.path.join(history_root, f"{safe_ticker}.parquet"))
    if not path.startswith(history_root + os.sep):
        logger.warning("Skipping historical path outside cache root for ticker %r.", ticker)
        return False
    repaired_days = df.attrs.get(REPAIRED_DAYS_ATTR, ())
    df = prepare_daily_history(ticker, df, df_live, drop_missing_volume=True)
    if df.empty:
        return False
    write_daily_history(df, path, repaired_days)
    return True


def fetch_daily_history(ticker: str, *, force_refresh=False):
    safe_ticker = safe_ticker_filename(ticker)
    if not safe_ticker or is_excluded_from_yahoo_fetch(ticker):
        return None
    history_root = os.path.realpath(HISTORICAL_DIR)
    path = os.path.realpath(os.path.join(history_root, f"{safe_ticker}.parquet"))
    if not path.startswith(history_root + os.sep):
        logger.error("Refusing historical path outside cache root for ticker %r.", ticker)
        return None
    if force_refresh:
        data = yahoo_engine.get_price_history([ticker], period="2y", interval="1d", force_refresh=True, repair=True)
    else:
        data = yahoo_engine.get_price_history([ticker], period="2y", interval="1d", repair=True)
    df = data.get(ticker)
    if df is None or df.empty:
        return None
    df = df.copy()
    if df.index.tz is not None:
        df.index = df.index.tz_convert(None)
    repaired_days = df.attrs.get(REPAIRED_DAYS_ATTR, ())
    df = prepare_daily_history(ticker, df, None)
    if df.empty:
        return None
    return write_daily_history(df, path, repaired_days)
