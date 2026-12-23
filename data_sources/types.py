from dataclasses import dataclass
from enum import Enum
from typing import Generic, Optional, TypedDict, TypeVar

T = TypeVar("T")


class Dataset(str, Enum):
    """Router datasets, keyed as stored in data_provenance; each value keeps yahoo_engine's shape and other adapters convert into it."""

    QUOTE_SNAPSHOT = "quote_snapshot"  # QuoteSnapshot
    DAILY_BARS = "daily_bars"  # DataFrame indexed by date: Open, High, Low, Close, Volume (Yahoo split+dividend adjusted)
    INTRADAY_BARS = "intraday_bars"  # DataFrame indexed by bar time: Open, High, Low, Close, Volume
    INFO = "info"  # raw yfinance .info dict
    EARNINGS_DATES = "earnings_dates"  # yfinance earnings_dates DataFrame
    INSIDER_TX = "insider_tx"  # yfinance insider_transactions DataFrame
    ANALYST_ACTIONS = "analyst_actions"  # yfinance upgrades_downgrades DataFrame
    ANALYST_ESTIMATES = "analyst_estimates"  # Yahoo quoteSummary modules recommendationTrend, earningsTrend, earningsHistory in one dict
    OPTIONS_CHAIN = "options_chain"  # (calls DataFrame, puts DataFrame) for one expiry; provenance of implied_move_pct, options_volume and iv_call_skew
    NEWS = "news"  # list of yfinance news items (read with news_item_text / news_item_published_at)
    FX_RATE = "fx_rate"  # float: units of the quote currency per unit of the base currency
    CORPORATE_ACTIONS = "corporate_actions"  # DataFrame indexed by ex-date: Dividends (per share), Stock Splits (new shares per old), 0 when none
    PROFILE = "profile"  # asset_profiles sector, industry, country, business_summary (provenance only, not routed)
    MACRO_EVENT = "macro_event"  # macro_calendar, keyed by event_id (provenance only, not routed)
    MACRO_REGIME = "macro_regime"  # macro_regimes yields, keyed by date (provenance only, not routed)
    STATEMENTS = "statements"  # (balance sheet, income statement, cash flow) annual DataFrames, any may be None


UNROUTED = frozenset({Dataset.PROFILE, Dataset.MACRO_EVENT, Dataset.MACRO_REGIME})


class Market(str, Enum):
    US = "US"
    UK = "UK"
    OTHER = "OTHER"


class QuoteSnapshot(TypedDict):
    market_state: Optional[str]
    regular_price: float
    regular_change: Optional[float]
    regular_change_pct: Optional[float]
    regular_previous_close: Optional[float]
    regular_market_time: Optional[float]
    pre_market_price: Optional[float]
    pre_market_change: Optional[float]
    pre_market_change_pct: Optional[float]
    pre_market_time: Optional[float]
    post_market_price: Optional[float]
    post_market_change: Optional[float]
    post_market_change_pct: Optional[float]
    post_market_time: Optional[float]


@dataclass(frozen=True)
class Fetched(Generic[T]):
    """One source's answer: an empty value is that source's authoritative "none"; a failed fetch is no Fetched at all."""

    value: T
    source: str
    fetched_at: float
    as_of: Optional[float] = None
    currency: Optional[str] = None
