"""Converts a fallback source's daily bars (not adjusted for dividends) onto the adjusted basis of the stored Yahoo history, for the sessions Yahoo has no bar for. Pure: no files, database or network."""
from dataclasses import dataclass
from typing import Mapping, Optional

import numpy as np
import pandas as pd

from constants import DAILY_BAR_COLUMNS, DAILY_DIVIDEND_COLUMN

PRICE_COLUMNS = ["Open", "High", "Low", "Close"]
OVERLAP_BARS = 20
MIN_OVERLAP_BARS = 5
# A source prints Yahoo's closes once Yahoo's booked dividends are applied, so a median ratio away from 1 is a split (finviz and LSE Data restate their whole history) or another listing.
RATIO_TOLERANCE = 0.005
RATIO_SPREAD_TOLERANCE = 0.01
# Share of the shared bars that must lie within RATIO_SPREAD_TOLERANCE. LSE Data derives its own UK closes: single ones miss Yahoo's auction close by more, and one of them must not block a ticker for 20 sessions.
AGREEING_SHARE = {"lsedata": 0.8}


@dataclass(frozen=True)
class FilledBar:
    bar_date: str
    close: float
    close_ratio: float
    volume_ratio: float
    dividend_factor: Optional[float]


def iso_days(frame: pd.DataFrame) -> np.ndarray:
    return np.asarray(pd.DatetimeIndex(frame.index).strftime("%Y-%m-%d"))


def scale_prices(frame: pd.DataFrame, rows, factor: float) -> None:
    frame.loc[rows, PRICE_COLUMNS] = frame.loc[rows, PRICE_COLUMNS].to_numpy(float) * factor


def yahoo_part(stored: pd.DataFrame, open_fills: Mapping[str, Optional[float]]) -> pd.DataFrame:
    """The stored bars up to Yahoo's newest one, on Yahoo's own basis: the fills after it are left out and their dividend factors taken out of the bars before them."""
    is_fill = np.isin(iso_days(stored), list(open_fills))
    if not is_fill.any():
        return stored
    if is_fill.all():
        return stored.iloc[:0]
    end = int(np.flatnonzero(~is_fill)[-1]) + 1
    part = stored.iloc[:end].copy()
    factor = float(np.prod([open_fills[day] or 1.0 for day in iso_days(stored)[end:]]))
    if factor != 1.0:
        scale_prices(part, part.index, 1.0 / factor)
    return part


def yahoo_bars(stored: pd.DataFrame, open_fills: Mapping[str, Optional[float]]) -> pd.DataFrame:
    """Only the bars Yahoo supplied, for comparing a source with Yahoo rather than with its own fills."""
    part = yahoo_part(stored, open_fills)
    return part[~np.isin(iso_days(part), list(open_fills))]


def _as_yahoo_adjusted(source_close: pd.Series, yahoo: pd.DataFrame, source_dividends: list[dict]) -> pd.Series:
    """Source closes with the dividends Yahoo booked in `yahoo` folded into the closes before each ex-date. Yahoo lists special dividends but adjusts prices for the ordinary part only, and only the source splits the two."""
    adjusted = source_close.copy()
    if DAILY_DIVIDEND_COLUMN not in yahoo.columns:
        return adjusted
    dividends = pd.Series(yahoo[DAILY_DIVIDEND_COLUMN].to_numpy(float), index=iso_days(yahoo))
    ordinary = {dividend["ex_date"]: dividend["ordinary"] or 0.0 for dividend in source_dividends}
    for ex_day, booked in dividends[dividends > 0].items():
        amount = ordinary.get(ex_day, booked)
        before = source_close.index < ex_day
        if before.any():
            adjusted[before] *= 1.0 - amount / source_close[before].iloc[-1]
    return adjusted


def _median_ratio(yahoo: pd.Series, source: pd.Series) -> Optional[tuple[float, pd.Series]]:
    joined = pd.concat([yahoo.rename("yahoo"), source.rename("source")], axis=1, join="inner")
    joined = joined[(joined["yahoo"] > 0) & (joined["source"] > 0)]
    if len(joined) < MIN_OVERLAP_BARS:
        return None
    ratios = joined["yahoo"] / joined["source"]
    return float(ratios.median()), ratios


def _gap_dividends(dividends: list[dict], gap_days: list[str], last_yahoo_day: str) -> dict[str, tuple[float, float]]:
    """{filled day: (ordinary, full) dividend per share}; an ex-date without a bar counts on the next filled day."""
    amounts: dict[str, tuple[float, float]] = {}
    for dividend in dividends:
        ordinary = dividend["ordinary"] or 0.0
        full = ordinary + (dividend["special"] or 0.0)
        day = next((d for d in gap_days if d >= dividend["ex_date"]), None)
        if full > 0 and dividend["ex_date"] > last_yahoo_day and day is not None:
            before = amounts.get(day, (0.0, 0.0))
            amounts[day] = (before[0] + ordinary, before[1] + full)
    return amounts


def splice(stored: pd.DataFrame, open_fills: Mapping[str, Optional[float]], source_bars: pd.DataFrame,
           source_dividends: list[dict], agreeing_share: float = 1.0) -> Optional[tuple[pd.DataFrame, list[FilledBar]]]:
    """(history with every source session after Yahoo's newest bar filled, the filled bars); None when there is nothing to fill or the source does not line up with Yahoo's bars. A dividend inside the gap scales every earlier bar, by its ordinary part as Yahoo does once it books it."""
    base = yahoo_part(stored, open_fills)
    if base.empty:
        return None
    source = source_bars[list(DAILY_BAR_COLUMNS)].dropna()
    source = source[source["Close"] > 0]
    source.index = pd.Index(iso_days(source))
    last_yahoo_day = iso_days(base)[-1]
    gap = source[source.index > last_yahoo_day]
    if gap.empty:
        return None

    overlap = yahoo_bars(stored, open_fills).tail(OVERLAP_BARS)
    overlap_days = iso_days(overlap)
    price = _median_ratio(pd.Series(overlap["Close"].to_numpy(float), index=overlap_days), _as_yahoo_adjusted(source["Close"], overlap, source_dividends))
    volume = _median_ratio(pd.Series(overlap["Volume"].to_numpy(float), index=overlap_days), source["Volume"])
    if price is None or volume is None:
        return None
    close_ratio, ratios = price
    if abs(close_ratio - 1.0) > RATIO_TOLERANCE or ((ratios / close_ratio - 1.0).abs() <= RATIO_SPREAD_TOLERANCE).mean() < agreeing_share:
        return None
    volume_ratio = volume[0]

    filled = gap.copy()
    filled[PRICE_COLUMNS] *= close_ratio
    filled["Volume"] = (filled["Volume"] * volume_ratio).round()
    if DAILY_DIVIDEND_COLUMN in base.columns:
        filled[DAILY_DIVIDEND_COLUMN] = 0.0
    filled.index = pd.DatetimeIndex(filled.index, name=base.index.name)
    frame = pd.concat([base, filled.astype(float)])

    factors: dict[str, float] = {}
    for day, (ordinary, full) in _gap_dividends(source_dividends, list(gap.index), last_yahoo_day).items():
        factor = 1.0 - ordinary / float(source["Close"][source.index < day].iloc[-1])
        if factor <= 0:
            return None
        factors[day] = factor
        scale_prices(frame, frame.index < pd.Timestamp(day), factor)
        if DAILY_DIVIDEND_COLUMN in frame.columns:
            frame.loc[pd.Timestamp(day), DAILY_DIVIDEND_COLUMN] = full
    closes = frame["Close"].tail(len(gap)).to_numpy(float)
    rows = [FilledBar(day, float(close), close_ratio, volume_ratio, factors.get(day)) for day, close in zip(gap.index, closes)]
    return frame, rows
