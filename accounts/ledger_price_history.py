"""Daily closes for the past values of an account. data/historical holds two years of dividend-adjusted bars, so an older day would have no price and a day before a dividend a price nobody paid; here each ticker an account ever held keeps its full history, adjusted for splits only, in data/ledger_prices, and a stored day is never lost."""
import logging
import math
from datetime import timedelta
from pathlib import Path
from typing import Callable, Optional

import pandas as pd

from config import DATA_DIR
from daily_history_writer import UNIT_FLIP_RATIO_RANGE, clean_bars, drop_unusable_bars
from data_sources.yahoo_engine import yahoo_engine
from utils import contained_ticker_path, is_excluded_from_yahoo_fetch, write_parquet_atomic

logger = logging.getLogger(__name__)

LEDGER_PRICES_DIR = DATA_DIR / "ledger_prices"
# Wide enough for an intraday fill against the day's close, far narrower than the 1.5x of the smallest split.
_SPLIT_PRICE_TOLERANCE = math.log(1.3)
SPLIT_CLOSE_MAX_GAP_DAYS = 7
_SPLITS = "Stock Splits"
_LEAD_DAYS = 14
_OVERLAP_BARS = 20


class PriceHistoryUnavailable(Exception):
    """The price source failed; another try can succeed. A ticker the source has nothing for is no failure."""


def splits_not_in_price(price: float, close: float, later: list) -> Optional[list]:
    """Which of the `later` splits [(day, ratio)] of a trade its price does not include, the close including them all; [] when it is on the scale of the close, None when it is on neither scale."""
    candidates = [(1.0, [])] + [(math.prod(v for _, v in later[i:]), later[i:]) for i in range(len(later))]
    factor, run = min(candidates, key=lambda c: abs(math.log(price / close / c[0])))
    return None if abs(math.log(price / close / factor)) > _SPLIT_PRICE_TOLERANCE else run


def close_near(closes: pd.Series, day: str) -> Optional[float]:
    """The last close on or up to SPLIT_CLOSE_MAX_GAP_DAYS before `day`."""
    when = pd.Timestamp(day)
    upto = closes[closes.index <= when]
    if upto.empty or (when - upto.index[-1]).days > SPLIT_CLOSE_MAX_GAP_DAYS:
        return None
    return float(upto.iloc[-1])


def _read(path) -> Optional[pd.DataFrame]:
    try:
        frame = pd.read_parquet(path)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        logger.warning("Price file %s cannot be read: %s", Path(path).name, e)
        return None
    if "Close" not in frame.columns:
        logger.warning("Price file %s has no closes.", Path(path).name)
        return None
    return frame.dropna(subset=["Close"]).sort_index()


def _on_scale_of(frame: pd.DataFrame, other: pd.DataFrame, *, only_unit: bool = False, tolerance: float = 0.02) -> pd.DataFrame:
    """`frame` in the units of `other`, measured on their newest shared days: a split or a pence and pound switch between two fetches moves every older close alike. `tolerance` is the difference that is no such move."""
    shared = frame.index.intersection(other.index)[-_OVERLAP_BARS:]
    if not len(shared):
        return frame
    ratio = float((other.loc[shared, "Close"] / frame.loc[shared, "Close"]).median())
    low, high = UNIT_FLIP_RATIO_RANGE
    if only_unit:
        ratio = 100.0 if low <= ratio <= high else 0.01 if low <= 1 / ratio <= high else 1.0
    return frame if abs(math.log(ratio)) <= tolerance else frame.assign(Close=frame["Close"] * ratio)


def _extended_with(stored: pd.DataFrame, regular: Optional[pd.DataFrame]) -> Optional[pd.DataFrame]:
    """The stored closes plus the newer regular ones, which spares a download; None when there are none or their scale moved since (a split, a large dividend)."""
    if regular is None:
        return None
    newer = regular.loc[regular.index > stored.index[-1], ["Close"]]
    if newer.empty or not len(stored.index.intersection(regular.index)) or _on_scale_of(regular, stored) is not regular:
        return None
    return pd.concat([stored, newer])


def _with_regular_gap_days(frame: pd.DataFrame, regular: Optional[pd.DataFrame]) -> pd.DataFrame:
    """`frame` plus the days only the regular file has: Yahoo leaves sessions out of a full history that the app has filled. Such a close follows the frame's level of the shared day before it, since the regular closes are dividend-adjusted."""
    if regular is None:
        return frame
    shared = frame.index.intersection(regular.index)
    missing = regular.index.difference(frame.index)
    missing = missing[missing > shared[0]] if len(shared) else missing[:0]
    if not len(missing):
        return frame
    level = (frame.loc[shared, "Close"] / regular.loc[shared, "Close"]).reindex(missing, method="ffill")
    return pd.concat([frame, pd.DataFrame({"Close": regular.loc[missing, "Close"] * level})]).sort_index()


def _fetch(ticker: str, first_day: str) -> Optional[pd.DataFrame]:
    """Yahoo's cleaned closes and splits from shortly before `first_day`; None when it has none. Raises PriceHistoryUnavailable when the request failed."""
    if is_excluded_from_yahoo_fetch(ticker):
        return None
    try:
        bars = yahoo_engine.get_unadjusted_history(ticker, raise_errors=True)
    except Exception as e:
        raise PriceHistoryUnavailable(ticker) from e
    if bars is None or bars.empty:
        return None
    if (fetched_on := bars.attrs.get("fetched_on")) is not None:
        bars = bars[bars.index < pd.Timestamp(fetched_on)]  # that day's bar may have been half a session
    bars = bars[bars.index >= pd.Timestamp(first_day) - timedelta(days=_LEAD_DAYS)]
    splits = bars[_SPLITS] if _SPLITS in bars.columns else pd.Series(0.0, index=bars.index)
    bars = clean_bars(ticker, drop_unusable_bars(ticker, bars[["Open", "High", "Low", "Close", "Volume"]].dropna(subset=["Close"])))
    if bars.empty:
        return None
    frame = pd.DataFrame({"Close": bars["Close"], _SPLITS: 0.0})
    for day, ratio in splits[splits > 0].items():
        # The bar of the split day itself may have been dropped.
        after = frame.index[frame.index >= day]
        if len(after):
            frame.loc[after[0], _SPLITS] = ratio
    return frame


def _full_history(ticker: str, first_day: str, last_day: str, regular: Optional[pd.DataFrame], fits: Callable[[pd.DataFrame], bool]) -> tuple[Optional[pd.DataFrame], bool]:
    """(closes and splits, whether they are complete). `fits` tells whether the trades' prices are on the scale of a frame: a later split the stored closes do not know of moves a trade that was imported again."""
    path = contained_ticker_path(LEDGER_PRICES_DIR, ticker, ".parquet")
    if path is None:
        return None, True
    stored = _read(path)
    if stored is not None and stored.index[0] <= pd.Timestamp(first_day) and fits(stored):
        if stored.index[-1] >= pd.Timestamp(last_day):
            return stored, True
        extended = _extended_with(stored, regular)
        if extended is not None:
            write_parquet_atomic(extended, path)
            return extended, True
    try:
        answer = _fetch(ticker, first_day)
    except PriceHistoryUnavailable as e:
        logger.warning("The full price history of %s could not be fetched: %s", ticker, e.__cause__)
        return (stored if stored is not None and fits(stored) else None), False
    if answer is not None:
        if regular is not None:
            answer = _on_scale_of(answer, regular, only_unit=True)
        merged = answer
        if stored is not None:
            older = _on_scale_of(stored, answer)
            merged = pd.concat([older[~older.index.isin(answer.index)], answer]).sort_index()
        merged = _with_regular_gap_days(merged, regular)
    elif regular is None:
        return stored, True
    elif stored is None:
        merged = regular[["Close"]]
    elif _on_scale_of(stored, regular, tolerance=_SPLIT_PRICE_TOLERANCE) is not stored:
        # Only the full history says which split moved the regular closes.
        return stored, False
    else:
        merged = pd.concat([stored, regular.loc[regular.index > stored.index[-1], ["Close"]]])
    if merged.empty:
        return None, True
    LEDGER_PRICES_DIR.mkdir(parents=True, exist_ok=True)
    write_parquet_atomic(merged, path)
    return merged, True


def _later_splits(frame: pd.DataFrame, day: str) -> list:
    if _SPLITS not in frame.columns:
        return []
    return [(when.date().isoformat(), float(ratio)) for when, ratio in frame[_SPLITS].dropna().items() if ratio > 0 and when > pd.Timestamp(day)]


def _splits_not_in_trade(frame: pd.DataFrame, trade: dict, base_rate: Callable[[str], Optional[float]]) -> tuple[bool, Optional[list]]:
    """(whether the trade's price can be compared with the closes, splits_not_in_price() of it)."""
    close, rate = close_near(frame["Close"], trade["txn_date"]), base_rate(trade["txn_date"])
    paid = (trade["unit_price"] or 0.0) * (trade["exchange_rate"] if trade["exchange_rate"] is not None else 1.0)
    if not close or not rate or paid <= 0:
        return False, None
    return True, splits_not_in_price(paid, close * rate, _later_splits(frame, trade["txn_date"]))


def _in_ledger_units(ticker: str, frame: pd.DataFrame, trades: list, base_rate: Callable[[str], Optional[float]]) -> pd.Series:
    """The closes a share of the ledger had: Yahoo restates every close for a later split, the ledger keeps the quantity as traded, unless an import or the user restated it."""
    closes = frame["Close"].dropna()
    factors = pd.Series(1.0, index=closes.index)
    for trade in trades:
        if not _later_splits(frame, trade["txn_date"]):
            break
        comparable, run = _splits_not_in_trade(frame, trade, base_rate)
        if run is None:
            # Free shares, or a price on no side of the split: the units stay those of the trade before it.
            if comparable:
                logger.warning("A trade of %s on %s has a price that fits no side of its later split.", ticker, trade["txn_date"])
            continue
        since = factors.index >= pd.Timestamp(trade["txn_date"])
        factors[since] = [math.prod(ratio for split, ratio in run if pd.Timestamp(split) > day) for day in factors.index[since]]
    return closes * factors


def closes_for_ledger(ticker: str, trades: list, last_day: str, regular_path, base_rate: Callable[[str], Optional[float]]) -> tuple[Optional[pd.Series], bool]:
    """(closes by day in the ledger's share units and the ticker's quote currency, or None; whether they are complete). `trades` are the ticker's Buy and Sell rows in date order, `last_day` the last day its price is needed, `base_rate` gives the quote currency's rate to the base currency on a day. After a failed read only stored full closes are answered with, never the regular file's, which are adjusted for dividends."""
    def fits(frame: pd.DataFrame) -> bool:
        return all(run is not None or not comparable for comparable, run in (_splits_not_in_trade(frame, trade, base_rate) for trade in trades))

    regular = _read(regular_path)
    try:
        frame, complete = _full_history(ticker, trades[0]["txn_date"], last_day, regular, fits)
    except OSError as e:
        logger.warning("The price store of %s could not be written: %s", ticker, e)
        return None, False
    if frame is None and regular is None and Path(regular_path).exists():
        # Its price file is there and cannot be read, which a repair or a new download ends.
        complete = False
    return (None if frame is None or frame.empty else _in_ledger_units(ticker, frame, trades, base_rate)), complete
