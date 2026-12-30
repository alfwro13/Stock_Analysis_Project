import re
import threading
import time
from typing import Annotated, Any, Callable, Literal, Optional

from pydantic import Field

from constants import COMPOSITE_SCORE_MAX, MCP_DISCOVERY_CACHE_SECONDS, MCP_DISCOVERY_MAX_ROWS, MCP_DISCOVERY_NAME_MAX_CHARS, MCP_DISCOVERY_TEXT_MAX_CHARS
from db.helpers import get_portfolio_tickers, get_universe_tickers, get_watchlist_only_tickers
from helpers.portfolio_service import get_rate_to_base
from reports.reports_engine import report_data_stamp
from scheduling.scheduler_engine import JOB_GRAPH, get_all_job_last_runs
from time_engine import home_exchange_local_date
from utils import clean_display_text, normalize_currency_bucket, price_in_major_unit

from .envelope import FRACTION_PLACES, PERCENT_PLACES, PRICE_PLACES, PROBABILITY_PLACES, RATIO_PLACES, SCORE_PLACES, rounded_fields

ScopeArg = Annotated[Literal["all", "new", "watchlist", "portfolio"], Field(description="all, or only tickers that are new (neither held nor watched), watched-only, or held")]
LimitArg = Annotated[int, Field(ge=1, le=MCP_DISCOVERY_MAX_ROWS)]
Score = Annotated[float, Field(ge=0, le=100)]
TextArg = Annotated[str, Field(min_length=1, max_length=MCP_DISCOVERY_TEXT_MAX_CHARS)]
CompositeScore = Annotated[float, Field(ge=-COMPOSITE_SCORE_MAX, le=COMPOSITE_SCORE_MAX)]
GradeArg = Literal["A", "B", "C"]
PriceFloorArg = Annotated[float, Field(gt=0, le=10_000, allow_inf_nan=False)]
MarketCapArg = Annotated[float, Field(gt=0, le=10_000_000, allow_inf_nan=False)]
GRADE_RANK = {"A": 3, "B": 2, "C": 1, "D": 0}


_REPORT_TABLES = {"quant_signals", "stock_signals", "reverse_dcf", "market_universe", "asset_profiles"}
_REPORT_PRODUCERS = tuple(sorted(job_id for job_id, node in JOB_GRAPH.items() if _REPORT_TABLES & set(node.get("produces", ()))))
_cache: dict = {}
_cache_lock = threading.Lock()


def cached_report_data(name: str, loader: Callable[..., Any], *args) -> Any:
    """loader(*args), reused until the date changes, a table behind the screener and reports is written, one of their producing jobs runs again, or MCP_DISCOVERY_CACHE_SECONDS pass. Callers must not change the value. Concurrent misses wait for the first so a burst of calls loads once."""
    runs = get_all_job_last_runs()
    # The date is part of the key because days to earnings and the ML/sentiment freshness cut-offs move at midnight
    stamp = (home_exchange_local_date(), report_data_stamp(), tuple((runs.get(job_id) or {}).get("last_run") for job_id in _REPORT_PRODUCERS))
    with _cache_lock:
        now = time.monotonic()
        for key in [key for key, entry in _cache.items() if entry[1] <= now]:
            del _cache[key]
        entry = _cache.get((name, args))
        if entry is not None and entry[0] == stamp:
            return entry[2]
        value = loader(*args)
        _cache[(name, args)] = (stamp, now + MCP_DISCOVERY_CACHE_SECONDS, value)
        return value


def list_flags() -> dict[str, str]:
    """Rule 14: a held ticker is `portfolio` even when it is also watched; a watched-only ticker is `watchlist`."""
    return {**{t: "watchlist" for t in get_watchlist_only_tickers()}, **{t: "portfolio" for t in get_portfolio_tickers()}}


OWN_LIST_SOURCES = ("portfolio", "watchlist", "both")


def article_list(row: dict, flags: dict[str, str]) -> Optional[str]:
    """A news row's `list` label: the current list for a stored own-list source, the stored label (index, market) otherwise."""
    return flags.get(row["ticker"].upper()) if row["source_list"] in OWN_LIST_SOURCES else row["source_list"]


def scoped_rows(rows: list[dict], scope: str) -> tuple[list[dict], int]:
    """Adds `list` to every ticker row and keeps the rows of `scope`; a `new` row must be in the market universe the Settings Freetrade switch allows, and the count of those it dropped is returned so an empty universe read is visible."""
    flags = list_flags()
    buyable = set(get_universe_tickers())
    kept, excluded = [], 0
    for row in rows:
        flag = flags.get(row["ticker"], "new")
        if scope not in ("all", flag):
            continue
        if flag == "new" and row["ticker"] not in buyable:
            excluded += 1
            continue
        kept.append({**row, "list": flag})
    return kept, excluded


_PLACES_BY_KIND = (
    (PRICE_PLACES, ("close_price", "sma_50", "sma_200", "macd_hist", "fifty_two_week_low")),
    (FRACTION_PLACES, ("implied_fcf_cagr", "expectation_gap", "implied_revenue_cagr", "week52_pct", "own_return", "peer_return", "roe", "dividend_yield")),
    (PERCENT_PLACES, ("roe_pct", "margin_pct", "revenue_growth_pct", "pct_above_52w_low", "distance_from_200d_pct", "relative_return_pp")),
    (RATIO_PLACES, ("trailing_pe", "forward_pe", "peter_lynch_peg", "debt_to_equity", "volume_surge")),
    (PROBABILITY_PLACES, ("sentiment_score",)),
    (SCORE_PLACES, ("rsi_14", "percentile", "composite_score", "ml_confidence_score")),
)
_DISCOVERY_PLACES = {field: places for places, fields in _PLACES_BY_KIND for field in fields}


OMITTED_WHEN_NULL = (
    "peter_lynch_peg", "sentiment_score", "implied_fcf_cagr", "expectation_gap", "dcf_verdict", "implied_revenue_cagr",
    "trailing_pe", "roe", "debt_to_equity", "quality_grade", "next_earnings_date", "earnings_days", "market_cap_m",
)


def rounded_discovery_row(row: dict) -> dict:
    return rounded_fields(row, _DISCOVERY_PLACES)


def market_cap_reader() -> Callable[[dict], Optional[float]]:
    """A reader of a row's market cap in millions of BASE_CURRENCY (None when unknown or without a cached FX rate) that looks each currency's rate up once. market_cap_currency can differ from the currency the stock is quoted in here."""
    rates: dict = {}

    def market_cap_m(row: dict) -> Optional[float]:
        if row.get("market_cap") is None:
            return None
        currency = row["market_cap_currency"]
        if not currency:
            return None
        if currency not in rates:
            rates[currency] = get_rate_to_base(currency, cache_only=True)
        return None if rates[currency] is None else round(row["market_cap"] * rates[currency] / 1e6, 1)

    return market_cap_m


def policy_floors(rows: list[dict], market_cap_m: Callable[[dict], Optional[float]], min_prices: dict[str, Optional[float]], min_market_cap_m: Optional[float]) -> tuple[list[dict], dict]:
    """The rows that pass the given floors, and the counts to show for each floor that was given. min_prices: currency to lowest price in its major unit; a currency without one is not tested."""
    prices = {currency: floor for currency, floor in min_prices.items() if floor is not None}
    counts = {f"excluded_by_min_price_{currency.lower()}": 0 for currency in prices}
    if min_market_cap_m is not None:
        counts.update(excluded_by_min_market_cap_m=0, market_cap_not_checked=0)
    kept = []
    for row in rows:
        if row.get("quote_type") == "EQUITY" and not is_fund(row):
            currency = normalize_currency_bucket(row["currency"])
            if currency in prices and price_in_major_unit(row["close_price"], row["currency"]) < prices[currency]:
                counts[f"excluded_by_min_price_{currency.lower()}"] += 1
                continue
            if min_market_cap_m is not None:
                cap = market_cap_m(row)
                if cap is None:
                    counts["market_cap_not_checked"] += 1
                elif cap < min_market_cap_m:
                    counts["excluded_by_min_market_cap_m"] += 1
                    continue
        kept.append(row)
    return kept, counts


_ETC_NAME = re.compile(r"\bET[CP]\b", re.IGNORECASE)


def is_fund(row: dict) -> bool:
    """An ETF, or an exchange-traded commodity, which Yahoo types EQUITY with no market cap."""
    return row.get("quote_type") == "ETF" or (row.get("market_cap") is None and (row.get("sector") == "Commodities" or bool(_ETC_NAME.search(row.get("company_name") or ""))))


def tie_break(row: dict, market_cap_m: Callable[[dict], Optional[float]]) -> tuple:
    """Order of rows equal on the asked sort: better quality grade (a fund has none and counts as B, as min_quality_grade treats it), then larger market cap, then ticker."""
    grade = GRADE_RANK["B"] if is_fund(row) else GRADE_RANK.get(row.get("quality_grade"), -1)
    return -grade, -(market_cap_m(row) or 0), row["ticker"]


def identity(row: dict) -> dict:
    return {
        "ticker": row["ticker"],
        "company_name": clean_display_text(row.get("company_name"), MCP_DISCOVERY_NAME_MAX_CHARS),
        "sector": clean_display_text(row.get("sector"), MCP_DISCOVERY_TEXT_MAX_CHARS),
        "exchange": clean_display_text(row.get("exchange"), MCP_DISCOVERY_TEXT_MAX_CHARS),
        "currency": row.get("currency"),
        "list": row["list"],
    }


def page(rows: list[dict], limit: int) -> dict:
    return {"total_matches": len(rows), "truncated": len(rows) > limit, "rows": rows[:limit]}
