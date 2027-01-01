# GUI name: "Finviz". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.
import json
import logging
import math
import re
import time
import warnings
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, NamedTuple, Optional
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

import pandas as pd
import requests
from finvizfinance import util as finviz_util
from finvizfinance.exceptions import FinvizError as LibraryError
from finvizfinance.forex import Forex
from finvizfinance.future import Future
from finvizfinance.group.custom import Custom as GroupCustom
from finvizfinance.news import News
from finvizfinance.quote import Statements, finvizfinance
from finvizfinance.screener.custom import Custom
from finvizfinance.screener.financial import Financial

from config import load_config
from constants import DATA_SOURCE_FINVIZ_PAGE_MAX_AGE_DAYS, FINVIZ_INSIDER_FEED_TYPES, DATA_SOURCE_PACING_HEADROOM, DATA_SOURCE_SLOT_TIMEOUT_SECONDS, FINVIZ_MIN_REQUEST_INTERVAL_SECONDS, FINVIZ_SYMBOL_REDIRECTS_AS_LAYOUT
from data_sources import health
from data_sources.gate import BreakerOpenError, GateBusyError, ProviderGate
from data_sources.types import Dataset, Fetched, Market, QuoteSnapshot
from db.data_sources import mark_symbol_redirected, utc_stamp, verified_symbols
from helpers.fundamentals_helpers import yahoo_country_name, yahoo_sector_name
from helpers.outbound_fetch_helpers import FetchRedirected, FetchRefused, fetch_body
from time_engine import localize_naive_to_utc, utc_to_exchange_local
from tools.network_engine import single_route
from utils import publisher_from_url

logger = logging.getLogger(__name__)

SOURCE = "finviz"
LABEL = "Finviz"
HOST = "finviz.com"
EXCHANGE = "NYSE"  # finviz lists NYSE, NASDAQ and AMEX only; all share NYSE's calendar and Eastern time
COOLDOWN_SECONDS = 120.0
MAX_COOLDOWN_SECONDS = 86400
MAX_BODY_BYTES = 4 * 1024 * 1024
# The paths finvizfinance builds, as finviz serves them today: its old paths answer with two redirects, each a request finviz counts.
PATH_REWRITES = {"/quote.ashx": "/stock", "/api/statement.ashx": "/api/statement", "/screener.ashx": "/screener/stocks", "/screener/etf": "/screener/etf",
                 "/forex_performance.ashx": "/forex/performance", "/futures_performance.ashx": "/futures/performance", "/news.ashx": "/news",
                 "/groups.ashx": "/groups", "/insidertrading": "/insidertrading"}
# Yahoo ticker -> finviz symbol; data_sources.futures converts the price onto Yahoo's contract.
FUTURES = {"ES=F": "ES", "NQ=F": "NQ", "YM=F": "YM", "RTY=F": "ER2", "CL=F": "CL", "BZ=F": "QA", "GC=F": "GC", "SI=F": "SI", "HG=F": "HG", "NIY=F": "NKD"}
FOREX = {f"{pair}=X": pair for pair in ("AUDUSD", "EURGBP", "EURUSD", "GBPJPY", "GBPUSD", "NZDUSD", "USDCAD", "USDCHF", "USDJPY")}
QUOTE_SCREENS = (Custom.url, f"https://{HOST}/screener/etf")  # the stock screener leaves ETFs out
QUOTE_COLUMNS = (1, 65, 66, 81)  # Ticker, Price, Change, Previous Close
NEWS_VIEW = "321"  # the screener view listing each ticker's 10 newest headlines
NEWS_PAGE_TICKERS = 5
SWEEP_DATASET = "fundamentals_sweep"
BANK_ROWS = ("Net Interest Income After Loan Loss Provision", "Non-Interest Income")  # together they are the revenue Yahoo shows for a lender
# stored key -> statement row
INCOME_ROWS = {"total_revenue": "Total Revenue", "net_income": "Net Income", "consolidated_net_income": "Consolidated Net Income"}
PER_SHARE_ROWS = {"eps_diluted": "EPS (Diluted)"}  # in dollars, every other row in millions
BALANCE_ROWS = {"short_term_debt": "Short Term Debt Incl. Current Port. of LT Debt", "long_term_debt": "Long Term Debt", "total_equity": "Total Equity",
                "minority_interest": "Accumulated Minority Interest"}
STATEMENT_QUARTERS = 8
SWEEP_COLUMNS = (1, 3, 4, 5, 6, 7, 8, 10, 11, 14, 16, 23, 24, 28, 30, 33, 35, 37, 38, 41, 48, 57, 58, 62, 65, 68, 69)  # the Custom view's column ids of the headers below
SWEEP_TEXTS = ("Sector", "Industry", "Country")
# screener header -> the quote-page payload's key
SWEEP_NUMBERS = {"Market Cap": "Market Cap", "P/E": "P/E", "Fwd P/E": "Forward P/E", "P/S": "P/S", "P/B": "P/B", "Dividend Yield": "Dividend Est. Yield",
                 "EPS": "EPS (ttm)", "Sales Q/Q": "Sales Q/Q", "Outstanding": "Shs Outstand", "Inst Own": "Inst Own", "Short Float": "Short Float", "ROE": "ROE",
                 "Curr R": "Current Ratio", "LTDebt/Eq": "LT Debt/Eq", "Debt/Eq": "Debt/Eq", "Profit M": "Profit Margin", "Beta": "Beta", "Recom": "Recom",
                 "Price": "Price", "Target Price": "Target Price"}
SWEEP_RANGE = ("52W High", "52W Low")  # the screener gives each as the price's distance from it
SWEEP_HEADERS = ("Ticker", *SWEEP_TEXTS, *SWEEP_NUMBERS, *SWEEP_RANGE, "Earnings")
_QUOTE_PATHS = frozenset({"/quote", "/quote.ashx", "/stock"})
QUOTE_EMPTY_ROUND_TICKERS = 5  # an empty answer for fewer tickers than this may be delistings, for this many it is a changed page
# Yahoo-style US symbols (class shares as BRK-B); anything else never reaches finviz.
_SYMBOL = re.compile(r"[A-Z][A-Z0-9]{0,5}(-[A-Z]{1,2})?")
_WALL_MARKERS = ("Just a moment", "cf-chl", "challenge-platform")
# The options page's contract fields -> yahoo_engine's chain columns, then the Greeks, which only finviz has.
OPTION_COLUMNS = {"strike": "strike", "lastClose": "lastPrice", "bidPrice": "bid", "askPrice": "ask", "lastVolume": "volume", "openInterest": "openInterest",
                  "iv": "impliedVolatility", "delta": "delta", "gamma": "gamma", "theta": "theta", "vega": "vega"}
_NEVER_TRADED = "2000-01-01"
# The groups page's custom view -> stored figures; every percentage is a fraction, perf_* are returns up to the page's session.
GROUP_COLUMNS = {"Market Cap": "market_cap", "Stocks": "stocks", "Change %": "change_pct", "Perf Week": "perf_week", "Perf Month": "perf_month", "Perf Quart": "perf_quarter",
                 "Perf Half": "perf_half", "Perf Year": "perf_year", "Perf YTD": "perf_ytd", "P/E": "pe", "Fwd P/E": "forward_pe", "PEG": "peg", "P/S": "ps", "P/B": "pb",
                 "P/C": "pc", "P/FCF": "pfcf", "Dividend": "dividend_yield", "EPS past 5Y": "eps_past_5y", "EPS next 5Y": "eps_next_5y", "Sales past 5Y": "sales_past_5y",
                 "Float Short": "short_float", "Recom": "analyst_rating", "Avg Volume": "avg_volume", "Rel Volume": "rel_volume", "Volume": "volume"}
GROUP_MINIMUM = {"Sector": 11, "Industry": 100}  # fewer rows than this means finviz changed the page
# Quote-page fields every listed stock and ETF carries; a page without them means finviz changed its HTML.
REQUIRED_SNAPSHOT_FIELDS = ("Price", "Prev Close", "52W High", "52W Low", "Volume")
STATEMENT_KINDS = frozenset({"I", "B", "C"})
STATEMENT_PERIODS = frozenset({"A", "Q"})
# The earnings screener's furthest windows: together they cover the next 7 to 13 days, beyond the Earnings alert's look-ahead.
INSIDER_URL = f"https://{HOST}/insidertrading"
INSIDER_QUERIES = {  # finvizfinance's insider lists: the newest 200 trades of a kind, and the week's largest (from $100,000)
    "latest buys": "?tc=1", "top week buys": "?or=-10&tv=100000&tc=1&o=-transactionValue",
    "latest sales": "?tc=2", "top week sales": "?or=-10&tv=100000&tc=2&o=-transactionValue",
    "latest": "", "top week": "?or=-10&tv=100000&tc=7&o=-transactionValue",
}
CALENDAR_PERIODS = ("This Week", "Next Week")
_CALENDAR_TIMING = {"b": "BMO", "a": "AMC"}

GATE = ProviderGate(SOURCE, cooldown_seconds=COOLDOWN_SECONDS, persist_cooldown=True)

_MULTIPLIERS = {"K": 1e3, "M": 1e6, "B": 1e9, "T": 1e12}
_UNPARSED = object()
_TEXT_FIELDS = frozenset({"Company", "Sector", "Industry", "Country", "Exchange"})
_DATE_FIELDS = frozenset({"Dividend Ex-Date", "IPO"})
_PRICE_AND_DISTANCE = frozenset({"52W High", "52W Low"})
_AMOUNT_AND_YIELD = frozenset({"Dividend Est.", "Dividend TTM"})
_PERCENT_PAIRS = {
    "Dividend Gr. 3/5Y": ("Dividend Gr. 3Y", "Dividend Gr. 5Y"),
    "EPS past 3/5Y": ("EPS past 3Y", "EPS past 5Y"),
    "Sales past 3/5Y": ("Sales past 3Y", "Sales past 5Y"),
    "EPS/Sales Surpr.": ("EPS Surpr.", "Sales Surpr."),
}
_DROPPED_FIELDS = frozenset({"Trades"})  # the page prints only blank lines there


class FinvizError(Exception):
    """A failed finviz request; the text carries only the HTTP status and a short reason, never a URL or body."""

    def __init__(self, status: Optional[int], reason: str):
        super().__init__("finviz request failed (HTTP %s, %s)" % (status if status is not None else "none", reason))
        self.status = status
        self.reason = reason


class FinvizSymbolRedirected(FinvizError):
    """A symbol's quote page redirected: a fault of that symbol (renamed, delisted), not of finviz's addresses."""

    def __init__(self) -> None:
        super().__init__(None, "symbol-redirected")


class FinvizNotListed(Exception):
    """finviz answered 404: the symbol is not listed there (OTC, delisted, non-US)."""


def limits() -> dict:
    return load_config()["DATA_SOURCES"][SOURCE]


def stored_page_current(ticker: str, events: bool = True) -> bool:
    """Whether readers of the stored page datasets (insider trades, analyst actions) should use finviz's rows for the ticker: finviz is on and its newest quote page is at most DATA_SOURCE_FINVIZ_PAGE_MAX_AGE_DAYS old (a page fetch stores its tables, even empty ones). events=False is for a reader of the fundamentals snapshot only: a page fetched for an outage has no analyst and insider rows."""
    from db import data_source_stores as stores
    from db.data_sources import utc_stamp

    if not limits()["enabled"]:
        return False
    seen_since = utc_stamp(datetime.now(timezone.utc) - timedelta(days=DATA_SOURCE_FINVIZ_PAGE_MAX_AGE_DAYS))
    return stores.page_seen_since(ticker, SOURCE, seen_since, events)


def request_interval() -> float:
    per_minute = limits()["calls_per_minute"]
    return max(FINVIZ_MIN_REQUEST_INTERVAL_SECONDS, 60.0 / (per_minute * DATA_SOURCE_PACING_HEADROOM))


def _retry_after(headers: dict) -> Optional[float]:
    try:
        seconds = float((headers.get("retry-after") or "").strip())
    except ValueError:
        return None
    return seconds if 0 < seconds < float("inf") else None


def _is_wall(status: int, headers: dict, body: str) -> bool:
    if status not in (403, 429, 503):
        return False
    return headers.get("cf-mitigated") == "challenge" or any(marker in body for marker in _WALL_MARKERS)


def _current_url(url: str, params: Optional[dict]) -> str:
    parts = urlsplit(url)
    path = PATH_REWRITES.get(parts.path)
    if parts.scheme != "https" or parts.hostname != HOST or path is None:
        raise FinvizError(None, "unexpected-url")
    query = parts.query
    if params:
        query = "&".join(q for q in (query, urlencode(params)) if q)
    return f"https://{HOST}{path}" + (f"?{query}" if query else "")


_symbol_redirect_streak = 0  # consecutive symbol-page redirects; read and written only inside GATE.concurrency(1)


def _reset_symbol_redirect_streak() -> None:
    global _symbol_redirect_streak
    _symbol_redirect_streak = 0


def _is_symbol_page(url: str) -> bool:
    parts = urlsplit(url)
    return parts.path in _QUOTE_PATHS and bool(parse_qs(parts.query).get("t"))


class _Response:
    """The parts of a requests.Response finvizfinance reads from a successful answer."""

    status_code = 200

    def __init__(self, text: str, headers: dict):
        self.text = text
        self.content = text.encode("utf-8")
        self.headers = headers

    def raise_for_status(self) -> None:
        return None


class _GateSession:
    """The session finvizfinance sends every request through: paced and one at a time on GATE, over fetch_body on the configured route. Failures raise FinvizError or FinvizNotListed (never requests.Timeout, which the library would retry or call a block); a successful answer is recorded by the caller once it parses."""

    def __init__(self) -> None:
        self.interface: Optional[str] = None
        self.answered = 0

    def get(self, url: str, params: Optional[dict] = None, headers: Optional[dict] = None, timeout: Any = None,
            proxies: Any = None, stream: bool = False) -> _Response:
        if stream:
            raise FinvizError(None, "stream-refused")
        target = _current_url(url, params)
        GATE.raise_if_cooling()
        GATE.pace(request_interval())
        interface, family, source_address = single_route()
        self.interface = interface
        response_headers: dict = {}
        with GATE.concurrency(1, DATA_SOURCE_SLOT_TIMEOUT_SECONDS):
            try:
                body = fetch_body(target, dict(headers or {}), max_bytes=MAX_BODY_BYTES, family=family,
                                  source_address=source_address, response_headers=response_headers)
            except requests.HTTPError as e:
                self._refused(e, response_headers)
            except FetchRedirected as e:
                GATE.record_call(interface, "failed", dataset=SOURCE, counts=False)
                moved_to = urlsplit(e.location or "")
                logger.info("finviz redirected a request to %s%s; one moved or renamed listing does this, a run of them means its URLs changed (data_sources.finviz.PATH_REWRITES)",
                            moved_to.netloc, moved_to.path)
                global _symbol_redirect_streak
                # A few dead symbols redirect on their own; a long run with no quote page answered between means the quote path moved.
                if _is_symbol_page(target):
                    _symbol_redirect_streak += 1
                    if _symbol_redirect_streak < FINVIZ_SYMBOL_REDIRECTS_AS_LAYOUT:
                        raise FinvizSymbolRedirected() from None
                health.redirected(SOURCE, LABEL)
                raise FinvizError(None, "redirected") from None
            except (requests.RequestException, FetchRefused, OSError) as e:
                GATE.record_call(interface, "failed", dataset=SOURCE)
                raise FinvizError(None, type(e).__name__) from None
        self.answered += 1
        _reset_symbol_redirect_streak()
        health.answered(SOURCE)
        return _Response(body, response_headers)

    def _refused(self, error: requests.HTTPError, headers: dict) -> None:
        status = error.response.status_code if error.response is not None else None
        body = (getattr(error, "error_body", b"") or b"").decode("utf-8", "replace")
        if status == 404:
            GATE.record_call(self.interface, "ok", dataset=SOURCE)
            _reset_symbol_redirect_streak()
            health.answered(SOURCE)
            raise FinvizNotListed() from None
        if status in (403, 429) or _is_wall(status or 0, headers, body):
            self._blocked(status, headers)
        GATE.record_call(self.interface, "failed", dataset=SOURCE)
        raise FinvizError(status, "http-error") from None

    def _blocked(self, status: Optional[int], headers: dict) -> None:
        wait = min(_retry_after(headers) or COOLDOWN_SECONDS, MAX_COOLDOWN_SECONDS)
        GATE.trip("blocked" if status != 429 else "rate-limited", cooldown_seconds=wait)
        GATE.record_call(self.interface, "rate_limited", dataset=SOURCE)
        logger.warning("finviz refused requests (HTTP %s); calls stop for %.0f s", status, wait)
        health.report(SOURCE, health.COOLDOWN, f"{LABEL} refused requests (HTTP {status if status is not None else 'block page'}); its calls pause for {wait:.0f} s and then resume.")
        raise FinvizError(status, "blocked") from None


@contextmanager
def _gate_session():
    """Points finvizfinance at a gate session for this thread or task only, and restores whatever it used before."""
    finviz_util.MAX_RETRIES = 0
    session = _GateSession()
    token = finviz_util._session_var.set(session)
    try:
        yield session
    finally:
        finviz_util._session_var.reset(token)


# ---- value parsing -------------------------------------------------------

def parse_number(text: Any) -> Any:
    """A finviz number as a float: `-`/blank → None, `%` → fraction, K/M/B/T expanded, commas dropped; _UNPARSED when it is not a number."""
    if text is None:
        return None
    raw = str(text).strip()
    if raw in ("", "-"):
        return None
    percent = raw.endswith("%")
    core = (raw[:-1] if percent else raw).replace(",", "").strip()
    multiplier = 1.0
    if core and core[-1] in _MULTIPLIERS:
        multiplier = _MULTIPLIERS[core[-1]]
        core = core[:-1]
    try:
        value = float(core)
    except ValueError:
        return _UNPARSED
    if not math.isfinite(value):
        return None
    return value / 100.0 if percent else value * multiplier


def _number_or_none(text: Any) -> Optional[float]:
    value = parse_number(text)
    return None if value is _UNPARSED else value


def _parts(text: str) -> list[str]:
    return text.replace("(", " ").replace(")", " ").split()


def nearest_year(month_day: str, fmt: str, reference: date) -> Optional[datetime]:
    """A date printed without its year (`Nov 02`, `Dec 03 06:35 PM`) in the year that puts it closest to `reference`."""
    best = None
    for year in (reference.year - 1, reference.year, reference.year + 1):
        try:
            candidate = datetime.strptime(f"{year} {month_day}", f"%Y {fmt}")
        except ValueError:
            continue
        if best is None or abs((candidate.date() - reference).days) < abs((best.date() - reference).days):
            best = candidate
    return best


def parse_snapshot(raw: dict, reference: date) -> dict:
    """The quote page's snapshot table in numbers: fractions for percents, compound fields split into their parts, dates as ISO strings; text fields stay as finviz prints them and a value that is not a number stays text."""
    snapshot: dict = {}
    for label, value in raw.items():
        text = "" if value is None else str(value).strip()
        if label in _DROPPED_FIELDS:
            continue
        if label in _TEXT_FIELDS:
            snapshot[label] = text if text not in ("", "-") else None
        elif label in _DATE_FIELDS:
            snapshot[label] = _iso_date(text, "%b %d, %Y")
        elif label in _PRICE_AND_DISTANCE:
            parts = text.split()
            snapshot[label] = _number_or_none(parts[0]) if parts else None
            snapshot[f"{label} Distance"] = _number_or_none(parts[1]) if len(parts) > 1 else None
        elif label in _AMOUNT_AND_YIELD:
            parts = _parts(text)
            snapshot[label] = _number_or_none(parts[0]) if parts else None
            snapshot[f"{label} Yield"] = _number_or_none(parts[1]) if len(parts) > 1 else None
        elif label in _PERCENT_PAIRS:
            parts = text.split()
            for index, name in enumerate(_PERCENT_PAIRS[label]):
                snapshot[name] = _number_or_none(parts[index]) if len(parts) > index else None
        elif label == "Option/Short":
            flags = [part.strip() for part in text.split("/")]
            snapshot["Optionable"] = {"Yes": True, "No": False}.get(flags[0]) if flags else None
            snapshot["Shortable"] = {"Yes": True, "No": False}.get(flags[1]) if len(flags) > 1 else None
        elif label == "Index":
            snapshot[label] = [name.strip() for name in text.replace("...", "").split(",") if name.strip() not in ("", "-")]
        elif label == "Earnings":
            snapshot.update(_earnings_field(text, reference))
        else:
            number = parse_number(text)
            snapshot[label] = text if number is _UNPARSED else number
    return snapshot


def _iso_date(text: str, fmt: str) -> Optional[str]:
    try:
        return datetime.strptime(text, fmt).date().isoformat()
    except ValueError:
        return None


def _earnings_field(text: str, reference: date) -> dict:
    """`Nov 02 AMC`: the latest report's date (mostly past, not the next one) and its BMO/AMC timing."""
    parts = text.split()
    if len(parts) < 2:
        return {"Earnings": None, "Earnings Timing": None}
    when = nearest_year(" ".join(parts[:2]), "%b %d", reference)
    timing = parts[2] if len(parts) > 2 and parts[2] in ("BMO", "AMC") else None
    return {"Earnings": when.date().isoformat() if when else None, "Earnings Timing": timing}


def _session_date(epoch: float) -> str:
    return utc_to_exchange_local(datetime.fromtimestamp(epoch, timezone.utc), EXCHANGE).date().isoformat()


def _eastern_to_epoch(naive: datetime) -> float:
    return localize_naive_to_utc(naive, EXCHANGE).timestamp()


def _embedded_quote_data(html: str) -> Optional[dict]:
    marker = '"quoteData":'
    start = html.find(marker)
    if start < 0:
        return None
    try:
        value, _ = json.JSONDecoder().raw_decode(html, start + len(marker))
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def bars_frame(quote_data: dict) -> pd.DataFrame:
    """quoteData's daily arrays as yahoo_engine's daily frame (session-date index; Open, High, Low, Close, Volume). finviz prints regular-session, unadjusted prices; the newest bar can be today's forming session, so writers pass the frame through daily_history_writer's in-progress check."""
    dates = quote_data.get("date") or []
    columns = {name: quote_data.get(key) or [] for name, key in (("Open", "open"), ("High", "high"), ("Low", "low"), ("Close", "close"), ("Volume", "volume"))}
    if any(len(values) != len(dates) for values in columns.values()):
        raise ValueError("quoteData arrays differ in length")
    frame = pd.DataFrame(
        {name: [float("nan") if v is None else float(v) for v in values] for name, values in columns.items()},
        index=pd.DatetimeIndex([_session_date(epoch) for epoch in dates], name="Date"),
    )
    frame.attrs.update(adjustment="none", session="regular", currency="USD")
    return frame.sort_index()


def _float(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def chart_events(quote_data: dict) -> tuple[list[dict], list[dict]]:
    """quoteData's earnings (EPS and sales actual vs estimate; sales in USD millions) and dividend events; ratings come from the ratings table, which also carries targets."""
    earnings, dividends = [], []
    for event in quote_data.get("chartEvents") or []:
        kind = event.get("eventType")
        stamp = _float(event.get("dateTimestamp"))
        if stamp is None:
            continue
        if kind == "chartEvent/earnings":
            fiscal_end = _float(event.get("fiscalEndDate"))
            earnings.append({
                "reported_at": stamp,
                "date": _session_date(stamp),
                "fiscal_period": event.get("fiscalPeriod"),
                "fiscal_end_date": _session_date(fiscal_end) if fiscal_end is not None else None,
                "eps_actual": _float(event.get("epsActual")),
                "eps_estimate": _float(event.get("epsEstimate")),
                "eps_reported_actual": _float(event.get("epsReportedActual")),
                "eps_reported_estimate": _float(event.get("epsReportedEstimate")),
                "sales_actual": _float(event.get("salesActual")),
                "sales_estimate": _float(event.get("salesEstimate")),
            })
        elif kind == "chartEvent/dividends":
            dividends.append({"ex_date": _session_date(stamp), "ordinary": _float(event.get("ordinary")), "special": _float(event.get("special"))})
    return sorted(earnings, key=lambda e: e["reported_at"]), sorted(dividends, key=lambda d: d["ex_date"])


def _split_arrow(text: Any) -> tuple[Optional[str], Optional[str]]:
    parts = [part.strip() for part in str(text or "").split("→")]
    parts = [part or None for part in parts]
    if len(parts) == 1:
        return None, parts[0]
    return parts[0], parts[-1]


def _price(text: Optional[str]) -> Optional[float]:
    return _number_or_none(text.replace("$", "")) if text else None


def _records(frame: Optional[pd.DataFrame]) -> list[dict]:
    if frame is None or frame.empty:
        return []
    return [{k: (None if (v is pd.NA or (isinstance(v, float) and math.isnan(v))) else v) for k, v in row.items()} for row in frame.to_dict("records")]


def ratings_rows(frame: Optional[pd.DataFrame]) -> list[dict]:
    rows = []
    for row in _records(frame):
        rating_from, rating_to = _split_arrow(row.get("Rating"))
        target_from, target_to = _split_arrow(row.get("Price"))
        stamp = row.get("Date")
        rows.append({
            "date": stamp.date().isoformat() if stamp is not None else None,
            "action": row.get("Status") or None,
            "firm": row.get("Outer") or None,
            "rating_from": rating_from,
            "rating_to": rating_to,
            "target_from": _price(target_from),
            "target_to": _price(target_to),
        })
    return rows


def _article_url(link: Any) -> Optional[str]:
    """finviz links its hosted press releases relative to its own host."""
    return urljoin(f"https://{HOST}/", str(link)) if link else None


def news_rows(frame: Optional[pd.DataFrame]) -> list[dict]:
    """Headlines with their US Eastern publish time as UTC epoch seconds."""
    rows = []
    for row in _records(frame):
        stamp = row.get("Date")
        rows.append({
            "published_at": _eastern_to_epoch(stamp.to_pydatetime()) if stamp is not None else None,
            "title": " ".join(str(row.get("Title") or "").split()) or None,
            "url": _article_url(row.get("Link")),
            "publisher": row.get("Source") or None,
        })
    return rows


def _card_ticker(table: Any) -> str:
    """The ticker whose card holds a headline table: the nearest enclosing element with a quote link must name exactly one, else headlines would be credited to the wrong company."""
    for parent in table.parents:
        named = set()
        for link in parent.select('a[href*="t="]'):
            parts = urlsplit(link["href"])
            if parts.path in _QUOTE_PATHS:
                named.update(t.upper() for t in parse_qs(parts.query).get("t", []))
        if named:
            if len(named) > 1:
                raise ValueError("a headline table belongs to several tickers")
            return named.pop()
    raise ValueError("a headline table names no ticker")


def screener_news_rows(soup: Any, reference: date) -> dict[str, list[dict]]:
    """{ticker: headlines, newest first} of one screener news page; a row without a date continues the day of the row above it. Raises ValueError when a listed headline cannot be read."""
    found: dict[str, list[dict]] = {}
    for table in soup.select("table.news-table"):
        rows = found.setdefault(_card_ticker(table), [])
        day: Optional[date] = None
        for tr in table.find_all("tr"):
            cell, link = tr.find("td"), tr.find("a", href=True)
            if cell is None or link is None:
                continue
            stamp = cell.get_text(" ", strip=True)
            day_text, _, clock = stamp.rpartition(" ")
            if day_text:
                day = reference if day_text.lower() == "today" else datetime.strptime(day_text, "%b-%d-%y").date()
            if day is None:
                raise ValueError("a headline has no date")
            source = tr.select_one(".news-link-right")
            rows.append({
                "published_at": _eastern_to_epoch(datetime.combine(day, datetime.strptime(clock, "%I:%M%p").time())),
                "title": " ".join(link.get_text(" ", strip=True).split()) or None,
                "url": _article_url(link["href"]),
                "publisher": source.get_text(" ", strip=True).strip("()") or None if source else None,
            })
    return found


def market_news_rows(frame: Optional[pd.DataFrame], fetched_at: float) -> list[dict]:
    """Headlines of the market news page: today's rows carry an Eastern clock time, older ones only `Dec-12`, stored as noon with precision `day`."""
    now_eastern = utc_to_exchange_local(datetime.fromtimestamp(fetched_at, timezone.utc), EXCHANGE)
    rows = []
    for row in _records(frame):
        text = str(row.get("Date") or "").strip()
        day = nearest_year(text, "%b-%d", now_eastern.date())
        if day is not None:
            published, precision = _eastern_to_epoch(day.replace(hour=12)), "day"
        else:
            published, precision = _eastern_to_epoch(datetime.combine(now_eastern.date(), datetime.strptime(text, "%I:%M%p").time())), None
        url = _article_url(row.get("Link"))
        rows.append({
            "published_at": min(published, fetched_at),
            "published_precision": precision,
            "title": " ".join(str(row.get("Title") or "").split()) or None,
            "url": url,
            "publisher": publisher_from_url(url) or None,
        })
    return rows


def _insider_row(row: dict, reference: date) -> dict:
    filed = nearest_year(str(row.get("SEC Form 4") or "").strip(), "%b %d %I:%M %p", reference)
    return {
        "insider": row.get("Insider Trading") or None,
        "relationship": row.get("Relationship") or None,
        "date": _iso_date(str(row.get("Date") or "").strip(), "%b %d '%y"),
        "transaction": row.get("Transaction") or None,
        "cost": _float(row.get("Cost")),
        "shares": _float(row.get("#Shares")),
        "value": _float(row.get("Value ($)")),
        "shares_total": _float(row.get("#Shares Total")),
        "filed_at": _eastern_to_epoch(filed) if filed else None,
        "filing_url": row.get("SEC Form 4 Link") or None,
        "insider_id": row.get("Insider_id") or None,
    }


def insider_rows(frame: Optional[pd.DataFrame], reference: date) -> list[dict]:
    """Form 4 transactions: trade date as ISO, filing time (`Dec 03 06:35 PM` Eastern, no year) as UTC epoch seconds."""
    return [_insider_row(row, reference) for row in _records(frame)]


def _feed_ticker(cell: Any) -> str:
    """The ticker of a market-wide insider row from the cell's `data-boxover-ticker` attribute (or its link's `t=`): the cell's text repeats the first letter (`AAPI` for API)."""
    holder = cell if cell.has_attr("data-boxover-ticker") else cell.find(attrs={"data-boxover-ticker": True})
    ticker = holder["data-boxover-ticker"] if holder is not None else ""
    if not ticker:
        link = cell.find("a", href=True)
        ticker = (parse_qs(urlsplit(link["href"]).query).get("t") or [""])[0] if link is not None else ""
    ticker = ticker.strip().upper()
    if not _SYMBOL.fullmatch(ticker):
        raise ValueError("an insider row names no ticker")
    return ticker


def insider_feed_rows(soup: Any, reference: date) -> list[dict]:
    """The rows of one market-wide insider list in the shape of `insider_rows()` plus `ticker`; raises FinvizParseError when the table is missing and ValueError when no row has a readable ticker."""
    table = finviz_util.find_table_by_headers(soup, ["Ticker", "Owner", "Transaction"], INSIDER_URL, "insider trading table")
    rows = table.find_all("tr")
    header = [th.get_text(strip=True) for th in rows[0].find_all("th")]
    columns = {"Owner": "Insider Trading"}
    numbers = {"Cost", "#Shares", "Value ($)", "#Shares Total"}
    found, listed = [], 0
    for tr in rows[1:]:
        cells = tr.find_all("td")
        if len(cells) < len(header):
            continue
        listed += 1
        try:
            ticker = _feed_ticker(cells[header.index("Ticker")])
        except ValueError:
            continue
        raw = {columns.get(name, name): finviz_util.number_convert(cell.get_text()) if name in numbers else cell.get_text(strip=True)
               for name, cell in zip(header, cells)}
        link = cells[-1].find("a")
        raw["SEC Form 4 Link"] = link["href"] if link is not None and link.has_attr("href") else None
        owner = cells[header.index("Owner")].find("a")
        href = owner.get("href", "") if owner is not None else ""
        raw["Insider_id"] = href.split("oc=")[1].split("&")[0] if "oc=" in href else None
        found.append({"ticker": ticker, **_insider_row(raw, reference)})
    if listed and not found:
        raise ValueError("no insider row names a ticker")
    return found


def calendar_rows(frame: Optional[pd.DataFrame], reference: date) -> list[dict]:
    """The earnings screener's `Dec 14/b` cells (no year; b before the open, a after the close) as ISO dates in the year nearest `reference`, an Eastern date."""
    rows = []
    for row in _records(frame):
        day, _, tag = str(row.get("Earnings") or "").strip().partition("/")
        when = nearest_year(day.strip(), "%b %d", reference) if day.strip() else None
        ticker = str(row.get("Ticker") or "").strip().upper()
        if ticker and when is not None:
            rows.append({"ticker": ticker, "date": when.date().isoformat(), "timing": _CALENDAR_TIMING.get(tag.strip().lower())})
    return rows


@dataclass(frozen=True)
class QuotePage:
    """Every dataset one finviz quote page carries, parsed once (Data Sources plan: one page, many datasets). `found` False is finviz's authoritative "not listed" (404 or its not-found page); every dataset is then empty."""

    ticker: str
    found: bool
    fetched_at: float
    snapshot: dict = field(default_factory=dict)
    classification: dict = field(default_factory=dict)
    bars: Optional[pd.DataFrame] = None
    earnings: list = field(default_factory=list)
    dividends: list = field(default_factory=list)
    ratings: list = field(default_factory=list)
    news: list = field(default_factory=list)
    insider: list = field(default_factory=list)
    peers: list = field(default_factory=list)
    etf_holders: list = field(default_factory=list)
    description: Optional[str] = None


def parse_quote_page(quote: finvizfinance, fetched_at: float) -> QuotePage:
    """Raises ValueError when the page lacks what every listed page has (finviz changed its HTML)."""
    reference = utc_to_exchange_local(datetime.fromtimestamp(fetched_at, timezone.utc), EXCHANGE).date()
    with warnings.catch_warnings():
        # The library warns about every optional element an ETF page lacks (sector, ratings, insider table).
        warnings.simplefilter("ignore", UserWarning)
        raw = quote.ticker_fundament()
        ratings = quote.ticker_outer_ratings()
        news = quote.ticker_news()
        insider = quote.ticker_inside_trader()
        peers = quote.ticker_peer()
        holders = quote.ticker_etf_holders()
        description = quote.ticker_description()
    snapshot = parse_snapshot(raw, reference)
    missing = [name for name in REQUIRED_SNAPSHOT_FIELDS if snapshot.get(name) is None]
    if missing:
        raise ValueError("quote page lacks " + ", ".join(missing))
    quote_data = _embedded_quote_data(str(quote.soup))
    if not quote_data or not quote_data.get("date"):
        raise ValueError("quote page lacks quoteData")
    earnings, dividends = chart_events(quote_data)
    return QuotePage(
        ticker=quote.ticker,
        found=True,
        fetched_at=fetched_at,
        snapshot=snapshot,
        classification={
            "company": snapshot.get("Company"),
            "sector": yahoo_sector_name(snapshot.get("Sector")),
            "industry": snapshot.get("Industry"),
            "country": yahoo_country_name(snapshot.get("Country")),
            "exchange": snapshot.get("Exchange"),
        },
        bars=bars_frame(quote_data),
        earnings=earnings,
        dividends=dividends,
        ratings=ratings_rows(ratings),
        news=news_rows(news),
        insider=insider_rows(insider, reference),
        peers=[p for p in peers or [] if p != quote.ticker],
        etf_holders=list(holders or []),
        description=" ".join((description or "").split()) or None,
    )


def check_symbol(ticker: str) -> str:
    symbol = ticker.strip().upper()
    if not _SYMBOL.fullmatch(symbol):
        raise ValueError(f"finviz serves US-listed symbols only, not {ticker!r}")
    return symbol


def _stamp_redirect(ticker: str) -> None:
    try:
        mark_symbol_redirected(ticker, SOURCE, utc_stamp(datetime.now(timezone.utc)))
    except Exception as e:
        logger.warning("Could not store the finviz redirect of %s: %s", ticker, e)


def quote_page(ticker: str) -> Optional[QuotePage]:
    """One quote-page request parsed into every dataset; None when the request failed (a redirect also stamps the ticker in data_source_symbols.redirected_at), the gate is cooling down or the page did not parse. Job threads only: the 4 s pacing does not fit a web request."""
    symbol = check_symbol(ticker)
    fetched_at = time.time()
    with _gate_session() as session:
        try:
            quote = finvizfinance(symbol)
        except FinvizNotListed:
            return QuotePage(ticker=symbol, found=False, fetched_at=fetched_at)
        except FinvizSymbolRedirected as e:
            logger.info("finviz quote page for %s: %s", symbol, e)
            _stamp_redirect(ticker)
            return None
        except (FinvizError, BreakerOpenError, GateBusyError) as e:
            logger.info("finviz quote page for %s: %s", symbol, e)
            return None
    if not quote.flag:
        GATE.record_call(session.interface, "ok", dataset="quote_page")
        return QuotePage(ticker=symbol, found=False, fetched_at=fetched_at)
    try:
        page = parse_quote_page(quote, fetched_at)
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        GATE.record_call(session.interface, "failed", dataset="quote_page", counts=False)
        logger.warning("finviz quote page for %s did not parse (%s); finviz may have changed its pages", symbol, type(e).__name__)
        health.parse_failed(SOURCE, LABEL)
        return None
    GATE.record_call(session.interface, "ok", dataset="quote_page")
    health.parse_ok(SOURCE)
    return page


def statements(ticker: str, kind: str = "I", period: str = "A") -> Optional[pd.DataFrame]:
    """One statement as finviz prints it (I income, B balance sheet, C cash flow; A annual with TTM, Q quarterly): rows are line items, columns periods, values strings in USD millions (ADRs converted to USD), attrs `currency`. Empty when finviz does not list the symbol, None when the request failed. Mapping into yahoo_engine's statement frames is step 14 of the Data Sources plan."""
    if kind not in STATEMENT_KINDS or period not in STATEMENT_PERIODS:
        raise ValueError("kind must be I, B or C and period A or Q")
    symbol = check_symbol(ticker)
    with _gate_session() as session:
        try:
            frame = Statements().get_statements(symbol, statement=kind, timeframe=period)
        except FinvizNotListed:
            return pd.DataFrame()
        except (FinvizError, BreakerOpenError, GateBusyError) as e:
            logger.info("finviz %s%s statement for %s: %s", kind, period, symbol, e)
            return None
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            GATE.record_call(session.interface, "failed", dataset="statements", counts=False)
            logger.warning("finviz %s%s statement for %s did not parse (%s)", kind, period, symbol, type(e).__name__)
            health.parse_failed(SOURCE, LABEL)
            return None
    GATE.record_call(session.interface, "ok", dataset="statements")
    health.parse_ok(SOURCE)
    return frame


@dataclass(frozen=True)
class OptionsPage:
    """One expiry of finviz's options chain: calls and puts in yahoo_engine's columns plus the Greeks (per share; theta per day, vega per volatility point). A stock without options, or not listed on finviz, has empty frames."""

    ticker: str
    fetched_at: float
    expiry: Optional[str] = None
    expirations: list = field(default_factory=list)
    underlying: Optional[float] = None
    calls: pd.DataFrame = field(default_factory=pd.DataFrame)
    puts: pd.DataFrame = field(default_factory=pd.DataFrame)


def parse_options_page(ticker: str, soup: Any, fetched_at: float) -> OptionsPage:
    """`expiry` is the one finviz served: it answers an expiry it does not list with another one. Its expiry list keeps past dates, left out here."""
    payload = json.loads(soup.find("script", id="route-init-data").string)
    expiry, contracts = payload["currentExpiry"], payload["options"]
    today = utc_to_exchange_local(datetime.fromtimestamp(fetched_at, timezone.utc), EXCHANGE).date().isoformat()
    expirations = [e for e in payload["expiries"] if e >= today]
    underlying = _float(payload.get("lastClose"))
    if not contracts:
        return OptionsPage(ticker=ticker, fetched_at=fetched_at, underlying=underlying)
    frame = pd.DataFrame(contracts)
    if set(frame["exDate"].astype(str)) != {expiry.replace("-", "")[2:]}:
        raise ValueError("contracts of another expiry")
    chain = frame[list(OPTION_COLUMNS)].apply(pd.to_numeric).astype(float).rename(columns=OPTION_COLUMNS)
    chain.loc[frame["lastTime"].astype(str).str.startswith(_NEVER_TRADED), "lastPrice"] = float("nan")
    sides = [chain[frame["type"] == side].sort_values("strike").reset_index(drop=True) for side in ("call", "put")]
    if all(side.empty for side in sides):
        raise ValueError("no calls or puts")
    return OptionsPage(ticker=ticker, fetched_at=fetched_at, expiry=expiry, expirations=expirations, underlying=underlying, calls=sides[0], puts=sides[1])


def options_page(ticker: str, expiry: Optional[str] = None) -> Optional[OptionsPage]:
    """One expiry (default: the nearest live one), one request; None when the request failed, the gate is cooling down or the page did not parse. Job threads and background workers only: the 4 s pacing does not fit a web request."""
    symbol = check_symbol(ticker)
    fetched_at = time.time()
    params = {"t": symbol, "ty": "oc", **({"e": expiry} if expiry else {})}
    with _gate_session() as session:
        try:
            page = parse_options_page(symbol, finviz_util.web_scrap(f"https://{HOST}/quote.ashx", params), fetched_at)
        except FinvizNotListed:
            return OptionsPage(ticker=symbol, fetched_at=fetched_at)
        except (FinvizError, BreakerOpenError, GateBusyError) as e:
            logger.info("finviz options for %s: %s", symbol, e)
            return None
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            GATE.record_call(session.interface, "failed", dataset=Dataset.OPTIONS_CHAIN.value, counts=False)
            logger.warning("finviz options for %s did not parse (%s); finviz may have changed its pages", symbol, type(e).__name__)
            health.parse_failed(SOURCE, LABEL)
            return None
    GATE.record_call(session.interface, "ok", dataset=Dataset.OPTIONS_CHAIN.value)
    health.parse_ok(SOURCE)
    return page


def _record_answered(session: _GateSession, parsed: bool, dataset: str = "earnings_calendar") -> None:
    """One screener call spans several pages: every answered page is a call, and the last one failed when the answer did not parse."""
    for index in range(session.answered):
        GATE.record_call(session.interface, "ok" if parsed or index < session.answered - 1 else "failed", dataset=dataset, counts=False)


def earnings_calendar(periods: tuple = CALENDAR_PERIODS) -> Optional[list[dict]]:
    """Upcoming earnings dates of every US listing from finviz's earnings screener (20 rows a request); [] when the windows hold no reports, None when a request failed, the gate is cooling down or a page did not parse. Job threads only: the 4 s pacing does not fit a web request."""
    reference = utc_to_exchange_local(datetime.now(timezone.utc), EXCHANGE).date()
    rows: list[dict] = []
    with _gate_session() as session:
        for period in periods:
            screen = Financial()
            screen.set_filter(filters_dict={"Earnings Date": period})
            try:
                frame = screen.screener_view(order="Earnings Date", verbose=0, sleep_sec=0)
            except (FinvizError, BreakerOpenError, GateBusyError) as e:
                _record_answered(session, True)
                logger.info("finviz earnings calendar (%s): %s", period, e)
                return None
            except (ValueError, KeyError, TypeError, AttributeError, IndexError) as e:
                _record_answered(session, False)
                logger.warning("finviz earnings calendar (%s) did not parse (%s); finviz may have changed its pages", period, type(e).__name__)
                health.parse_failed(SOURCE, LABEL)
                return None
            parsed = calendar_rows(frame, reference)
            if frame is not None and not frame.empty and not parsed:
                _record_answered(session, False)
                logger.warning("finviz earnings calendar (%s) listed %d rows without a readable ticker and date; finviz may have changed its pages", period, len(frame))
                health.parse_failed(SOURCE, LABEL)
                return None
            rows.extend(parsed)
    _record_answered(session, True)
    health.parse_ok(SOURCE)
    return rows


class InsiderFeed(NamedTuple):
    rows: list[dict]
    failed: int


def insider_lists(switches: dict) -> tuple[str, ...]:
    """The lists the FINVIZ_INSIDER_FEED switches call for: buys and sales have their own lists, the other kinds only appear in the unfiltered ones."""
    lists: list[str] = []
    if switches.get("BUY"):
        lists += ["latest buys", "top week buys"]
    if switches.get("SALE"):
        lists += ["latest sales", "top week sales"]
    if switches.get("OPTION_EXERCISE") or switches.get("PROPOSED_SALE"):
        lists += ["latest", "top week"]
    return tuple(lists)


def insider_feed(switches: dict) -> InsiderFeed:
    """Insider trades of the whole US market from finviz's insider lists (one request per list, 200 rows), keeping the transaction kinds `switches` turn on, each trade once. A failed request, a cooling-down gate or a page that did not parse ends the round: `failed` counts the lists not read and the rows are those of the lists read before. Job threads only: the pacing does not fit a web request."""
    wanted = {kind for key, kind in FINVIZ_INSIDER_FEED_TYPES.items() if switches.get(key)}
    lists = insider_lists(switches)
    reference = utc_to_exchange_local(datetime.now(timezone.utc), EXCHANGE).date()
    found: dict[tuple, dict] = {}
    with _gate_session() as session:
        for done, name in enumerate(lists):
            try:
                rows = insider_feed_rows(finviz_util.web_scrap(INSIDER_URL + INSIDER_QUERIES[name]), reference)
            except (FinvizError, FinvizNotListed, BreakerOpenError, GateBusyError) as e:
                _record_answered(session, True, Dataset.INSIDER_TX.value)
                logger.info("finviz insider list (%s): %s", name, str(e) or type(e).__name__)
                return InsiderFeed(list(found.values()), len(lists) - done)
            except (ValueError, KeyError, TypeError, AttributeError, IndexError) as e:
                _record_answered(session, False, Dataset.INSIDER_TX.value)
                logger.warning("finviz insider list (%s) did not parse (%s); finviz may have changed its pages", name, type(e).__name__)
                health.parse_failed(SOURCE, LABEL)
                return InsiderFeed(list(found.values()), len(lists) - done)
            for row in rows:
                if row["transaction"] in wanted and row["date"] and row["insider"] and row["shares"] is not None:
                    found.setdefault((row["ticker"], row["date"], row["insider"], row["transaction"], row["shares"]), row)
        _record_answered(session, True, Dataset.INSIDER_TX.value)
    if lists:
        health.parse_ok(SOURCE)
    return InsiderFeed(list(found.values()), 0)


def _is_positive(value: Any) -> bool:
    return isinstance(value, (int, float)) and math.isfinite(value) and value > 0


def _regular_quote(price: float, previous: float) -> QuoteSnapshot:
    """finviz's quote lists print no session, extended-hours or trade time, so those stay None. A listing's price is its latest trade in any session, so it is the regular price only while the regular session is open."""
    change = price - previous
    return {
        "market_state": None, "regular_price": price, "regular_change": change, "regular_change_pct": change / previous * 100.0,
        "regular_previous_close": previous, "regular_market_time": None,
        "pre_market_price": None, "pre_market_change": None, "pre_market_change_pct": None, "pre_market_time": None,
        "post_market_price": None, "post_market_change": None, "post_market_change_pct": None, "post_market_time": None,
    }


def quote_rows(frame: Optional[pd.DataFrame]) -> dict[str, QuoteSnapshot]:
    """{ticker: quote} of one screener page, see _regular_quote()."""
    found: dict[str, QuoteSnapshot] = {}
    for row in _records(frame):
        ticker = str(row.get("Ticker") or "").strip().upper()
        price, previous = _number_or_none(row.get("Price")), _number_or_none(row.get("Prev Close"))
        if not ticker or not price or not previous or price <= 0 or previous <= 0:
            continue
        found[ticker] = _regular_quote(price, previous)
    return found


def _future_changes() -> dict[str, tuple]:
    """{finviz symbol: (price, day change as a fraction)}; the library passes the page's percent through."""
    return {row["ticker"]: (row["last"], row["perfDayPct"] / 100.0) for row in _records(Future().performance()) if row.get("perfDayPct") is not None}


def _forex_changes() -> dict[str, tuple]:
    """Same shape as _future_changes(); here the library has already turned percent into fractions."""
    return {row["Ticker"]: (row["Price"], row["Perf Day"]) for row in _records(Forex().performance()) if row.get("Perf Day") is not None}


def performance_quotes(tickers: list[str]) -> dict[str, QuoteSnapshot]:
    """Quotes of the mapped futures and currency pairs, one request per page whatever the number of tickers; the previous close follows from the day change. Background workers only, like quotes()."""
    found: dict[str, QuoteSnapshot] = {}
    for symbols, read in ((FUTURES, _future_changes), (FOREX, _forex_changes)):
        wanted = {ticker: symbols[ticker] for ticker in tickers if ticker in symbols}
        if not wanted:
            continue
        with _gate_session() as session:
            try:
                changes = read()
                rows = {
                    ticker: _regular_quote(float(changes[symbol][0]), changes[symbol][0] / (1.0 + changes[symbol][1]))
                    for ticker, symbol in wanted.items()
                    if symbol in changes and _is_positive(changes[symbol][0]) and _is_positive(1.0 + changes[symbol][1])
                }
                if not rows:
                    raise ValueError("no readable quote")
            except (FinvizError, BreakerOpenError, GateBusyError) as e:
                logger.info("finviz futures and currencies: %s", e)
                return found
            except (ValueError, KeyError, TypeError, AttributeError, IndexError) as e:
                _record_answered(session, False, Dataset.QUOTE_SNAPSHOT.value)
                logger.warning("finviz futures and currencies did not parse (%s); finviz may have changed its pages", type(e).__name__)
                health.parse_failed(SOURCE, LABEL)
                continue
            _record_answered(session, True, Dataset.QUOTE_SNAPSHOT.value)
            health.parse_ok(SOURCE)
            found.update(rows)
    return found


def quotes(tickers: list[str]) -> dict[str, QuoteSnapshot]:
    """Latest-trade quotes, a regular-session price only while the US session is open (callers ask only then), 20 tickers a request: the stock screener first, then the ETF screener for the tickers it left out. A failed request or page ends the round with the quotes read so far. Background workers only: the 4 s pacing does not fit a web request."""
    found: dict[str, QuoteSnapshot] = {}
    wanted = [t for t in dict.fromkeys(tickers) if _SYMBOL.fullmatch(t)]
    with _gate_session() as session:
        for url in QUOTE_SCREENS:
            missing = [t for t in wanted if t not in found]
            for start in range(0, len(missing), Custom.size):
                screen = Custom()
                screen.url = url
                screen.set_filter(ticker=",".join(missing[start:start + Custom.size]))
                try:
                    frame = screen.screener_view(columns=list(QUOTE_COLUMNS), verbose=0, sleep_sec=0)
                    rows = quote_rows(frame)
                    if not rows and frame is not None and not frame.empty:
                        raise ValueError("no readable quote")
                except (FinvizError, BreakerOpenError, GateBusyError) as e:
                    _record_answered(session, True, Dataset.QUOTE_SNAPSHOT.value)
                    logger.info("finviz quotes: %s", e)
                    return found
                except (ValueError, KeyError, TypeError, AttributeError, IndexError) as e:
                    _record_answered(session, False, Dataset.QUOTE_SNAPSHOT.value)
                    logger.warning("finviz quotes did not parse (%s); finviz may have changed its pages", type(e).__name__)
                    health.parse_failed(SOURCE, LABEL)
                    return found
                found.update(rows)
        _record_answered(session, True, Dataset.QUOTE_SNAPSHOT.value)
    if found:
        health.parse_ok(SOURCE)
    elif session.answered and len(wanted) >= QUOTE_EMPTY_ROUND_TICKERS:
        logger.warning("finviz listed none of %d verified tickers; finviz may have changed its pages", len(wanted))
        health.parse_failed(SOURCE, LABEL)
    return found


class TickerNews(NamedTuple):
    headlines: dict[str, list[dict]]
    complete: bool


def ticker_news(tickers: list[str]) -> TickerNews:
    """The 10 newest headlines of each ticker, 5 tickers a request: the stock screener first, then the ETF screener for the tickers it left out. A failed request or page ends the round with the headlines read so far (`complete` False). Job threads only: the 4 s pacing does not fit a web request."""
    found: dict[str, list[dict]] = {}
    wanted = [t for t in dict.fromkeys(tickers) if _SYMBOL.fullmatch(t)]
    reference = utc_to_exchange_local(datetime.now(timezone.utc), EXCHANGE).date()
    with _gate_session() as session:
        for url in QUOTE_SCREENS:
            missing = [t for t in wanted if t not in found]
            for start in range(0, len(missing), NEWS_PAGE_TICKERS):
                asked = missing[start:start + NEWS_PAGE_TICKERS]
                try:
                    soup = finviz_util.web_scrap(url, {"v": NEWS_VIEW, "t": ",".join(asked)})
                    page = screener_news_rows(soup, reference)
                except (FinvizError, FinvizNotListed, BreakerOpenError, GateBusyError) as e:
                    _record_answered(session, True, Dataset.NEWS.value)
                    logger.info("finviz headlines: %s", str(e) or type(e).__name__)
                    return TickerNews(found, False)
                except (ValueError, KeyError, TypeError, AttributeError) as e:
                    _record_answered(session, False, Dataset.NEWS.value)
                    logger.warning("finviz headlines did not parse (%s); finviz may have changed its pages", type(e).__name__)
                    health.parse_failed(SOURCE, LABEL)
                    return TickerNews(found, False)
                found.update({t: rows for t, rows in page.items() if t in asked})
        _record_answered(session, True, Dataset.NEWS.value)
    if found:
        health.parse_ok(SOURCE)
    elif len(wanted) >= QUOTE_EMPTY_ROUND_TICKERS:
        logger.warning("finviz listed headlines for none of %d verified tickers; finviz may have changed its pages", len(wanted))
        health.parse_failed(SOURCE, LABEL)
        return TickerNews(found, False)
    return TickerNews(found, True)


def market_news() -> Optional[list[dict]]:
    """The market-wide news list of finviz's news page (its blogs are left out), one request; None when the request failed, the gate is cooling down or the page did not parse. Job threads only."""
    fetched_at = time.time()
    with _gate_session() as session:
        try:
            rows = market_news_rows(News().get_news()["news"], fetched_at)
            if not rows:
                raise ValueError("no headlines")
        except (FinvizError, FinvizNotListed, BreakerOpenError, GateBusyError) as e:
            logger.info("finviz market news: %s", str(e) or type(e).__name__)
            return None
        except (ValueError, KeyError, TypeError, AttributeError, IndexError) as e:
            _record_answered(session, False, Dataset.NEWS.value)
            logger.warning("finviz market news did not parse (%s); finviz may have changed its pages", type(e).__name__)
            health.parse_failed(SOURCE, LABEL)
            return None
    _record_answered(session, True, Dataset.NEWS.value)
    health.parse_ok(SOURCE)
    return rows


def group_rows(frame: pd.DataFrame, group: str) -> list[dict]:
    """The groups table in numbers; raises KeyError or ValueError when columns, rows or the returns are missing."""
    rows = []
    for record in frame.to_dict("records"):
        name = str(record["Name"]).strip()
        row = {field: _number_or_none(record[column]) for column, field in GROUP_COLUMNS.items()}
        if name and row["change_pct"] is not None and row["market_cap"] is not None:
            rows.append({"name": yahoo_sector_name(name) if group == "Sector" else name, **row})
    if len(rows) < GROUP_MINIMUM[group]:
        raise ValueError("too few groups")
    return rows


def group_performance(group: str) -> Optional[list[dict]]:
    """Returns and valuation of every US sector (`Sector`) or industry (`Industry`), over all US-listed companies, one request; None when the request failed, the gate is cooling down or the page did not parse. Job threads only."""
    with _gate_session() as session:
        try:
            rows = group_rows(GroupCustom().screener_view(group=group, columns=list(range(len(GROUP_COLUMNS) + 2))), group)
        except (FinvizError, FinvizNotListed, BreakerOpenError, GateBusyError) as e:
            logger.info("finviz %s groups: %s", group.lower(), str(e) or type(e).__name__)
            return None
        except (ValueError, KeyError, TypeError, AttributeError, IndexError) as e:
            _record_answered(session, False, "sector_performance")
            logger.warning("finviz %s groups did not parse (%s); finviz may have changed its pages", group.lower(), type(e).__name__)
            health.parse_failed(SOURCE, LABEL)
            return None
    _record_answered(session, True, "sector_performance")
    health.parse_ok(SOURCE)
    return rows


class SweepRead(NamedTuple):
    pages: int  # pages handed to the caller
    stopped: Optional[str]  # None when the whole list was read


def _stop_reason(error: Exception) -> str:
    if isinstance(error, BreakerOpenError):
        return "cooling down"
    if isinstance(error, GateBusyError):
        return "finviz busy"
    if isinstance(error, FinvizError):
        return f"request failed ({error.reason})"
    return "page not found" if isinstance(error, FinvizNotListed) else "request failed (refused)"


class _SweepScreen(Custom):
    """Keeps the list's page count of the last answer, which screener_view() does not hand back."""

    pages = 0

    def _get_page(self, soup: Any) -> int:
        self.pages = super()._get_page(soup)
        return self.pages


def _sweep_payload(row: dict, reference: date) -> dict:
    payload: dict = {}
    for header in SWEEP_TEXTS:
        text = str(row.get(header) or "").strip()
        payload[header] = text if text not in ("", "-") else None
    for header, key in SWEEP_NUMBERS.items():
        payload[key] = _number_or_none(row.get(header))
    for header in SWEEP_RANGE:
        price, distance = payload["Price"], _number_or_none(row.get(header))
        payload[header] = price / (1.0 + distance) if price is not None and distance is not None and 1.0 + distance > 0 else None
    day, _, tag = str(row.get("Earnings") or "").strip().partition("/")
    when = nearest_year(day.strip(), "%b %d", reference) if day.strip() else None
    payload["Earnings"] = when.date().isoformat() if when else None
    payload["Earnings Timing"] = _CALENDAR_TIMING.get(tag.strip().lower()) if when else None
    return payload


def _sweep_rows(frame: Optional[pd.DataFrame], reference: date) -> list[tuple[str, dict]]:
    """Raises ValueError when a header is missing or no row has a ticker: column ids are positions finviz may reassign."""
    missing = [header for header in SWEEP_HEADERS if frame is None or header not in frame.columns]
    if missing:
        raise ValueError("missing columns: " + ", ".join(missing))
    rows = [(str(row.get("Ticker") or "").strip().upper(), row) for row in _records(frame)]
    found = [(ticker, _sweep_payload(row, reference)) for ticker, row in rows if ticker]
    if not found:
        raise ValueError("no readable row")
    return found


def fundamentals_rows(on_page: Callable[[list[tuple[str, dict]]], None]) -> SweepRead:
    """The stock screener's whole list (ETFs are not in it), 20 rows a request in ticker order, about 280 requests: each page goes to on_page as [(ticker, payload in the quote page's keys and units)] as soon as it is read, and the first failure ends the read. Job threads only."""
    reference = utc_to_exchange_local(datetime.now(timezone.utc), EXCHANGE).date()
    screen = _SweepScreen()
    seen: set[str] = set()
    number = pages = 1
    read = 0
    while number <= pages:
        with _gate_session() as session:
            try:
                with warnings.catch_warnings():
                    warnings.filterwarnings("ignore", "Limit parameter is ignored", UserWarning)
                    frame = screen.screener_view(order="Ticker", select_page=number, columns=list(SWEEP_COLUMNS), verbose=0, sleep_sec=0)
                pages = screen.pages
                if 1 < number and pages == number - 1:  # the list shrank by a page; a bigger drop is a blank or changed page, whose count reads 0
                    _record_answered(session, True, SWEEP_DATASET)
                    break
                rows = _sweep_rows(frame, reference)
            except (FinvizError, FinvizNotListed, BreakerOpenError, GateBusyError) as e:
                logger.info("finviz fundamentals sweep stopped at page %d: %s", number, type(e).__name__)
                return SweepRead(read, _stop_reason(e))
            except (ValueError, KeyError, TypeError, AttributeError, IndexError) as e:
                _record_answered(session, False, SWEEP_DATASET)
                logger.warning("finviz fundamentals sweep: page %d did not parse (%s: %s); finviz may have changed its pages",
                               number, type(e).__name__, str(e) if type(e) is ValueError else "-")
                health.parse_failed(SOURCE, LABEL)
                return SweepRead(read, "page did not parse")
            except LibraryError as e:  # a wall the library saw itself; its parse errors are caught above
                logger.info("finviz fundamentals sweep stopped at page %d: %s", number, type(e).__name__)
                return SweepRead(read, _stop_reason(e))
            _record_answered(session, True, SWEEP_DATASET)
        fresh = [(ticker, payload) for ticker, payload in rows if ticker not in seen]
        if not fresh:
            if number < pages:
                logger.warning("finviz fundamentals sweep: page %d of %d repeats earlier rows", number, pages)
                return SweepRead(read, "repeated page")
            break
        seen.update(ticker for ticker, _ in fresh)
        on_page(fresh)
        read += 1
        number += 1
    health.parse_ok(SOURCE)
    return SweepRead(read, None)


class QuarterlyStatements(NamedTuple):
    statements: Optional[dict]  # {"income": [...], "balance": [...]}, newest quarter first; None when one of the two could not be read
    stopped: Optional[str]  # set when finviz must not be asked again in this run


def _quarters(frame: pd.DataFrame, rows: dict) -> list[dict]:
    """Each quarter's period_end and the named rows in plain USD; raises ValueError when the answer is not a quarterly statement."""
    if "Period End Date" not in frame.index or not len(frame.columns):
        raise ValueError("no period end dates")

    def usd(row: str, column: Any) -> Optional[float]:
        value = _number_or_none(frame.at[row, column]) if row in frame.index else None
        return value if value is None or row in PER_SHARE_ROWS.values() else value * 1e6

    quarters = []
    for column in frame.columns[:STATEMENT_QUARTERS]:
        text = frame.at["Period End Date", column]
        text = "" if pd.isna(text) else str(text).strip()
        if text in ("", "-"):
            continue
        end = datetime.strptime(text, "%m/%d/%Y").date()
        quarters.append({"period_end": end.isoformat(), **{key: usd(row, column) for key, row in rows.items()}})
    if not quarters:
        raise ValueError("no dated quarter")
    return quarters


def _income_quarters(frame: pd.DataFrame) -> list[dict]:
    """bank_revenue is None for a company whose statement has no interest / non-interest split."""
    quarters = _quarters(frame, {**{row: row for row in BANK_ROWS}, **INCOME_ROWS, **PER_SHARE_ROWS})
    for quarter in quarters:
        interest, fees = (quarter.pop(row) for row in BANK_ROWS)
        quarter["bank_revenue"] = None if interest is None or fees is None else interest + fees
    return quarters


def _quarterly(ticker: str, kind: str, parse: Callable) -> tuple[Optional[list[dict]], Optional[str]]:
    """(quarters, why finviz must not be asked again) of one statement, one request."""
    with _gate_session() as session:
        try:
            symbol = check_symbol(ticker)
            quarters = parse(Statements().get_statements(symbol, statement=kind, timeframe="Q"))
        except FinvizNotListed:
            return None, None
        except (FinvizError, BreakerOpenError, GateBusyError) as e:
            logger.info("finviz quarterly %s statement for %s: %s", kind, ticker, e)
            return None, _stop_reason(e)
        except (ValueError, KeyError, TypeError, AttributeError, IndexError) as e:
            GATE.record_call(session.interface, "failed", dataset="statements", counts=False)
            logger.warning("finviz quarterly %s statement for %s did not parse (%s)", kind, ticker, type(e).__name__)
            health.parse_failed(SOURCE, LABEL)
            return None, None
        except LibraryError as e:  # a wall the library saw itself; its parse errors are caught above
            logger.info("finviz quarterly %s statement for %s: %s", kind, ticker, type(e).__name__)
            return None, _stop_reason(e)
    GATE.record_call(session.interface, "ok", dataset="statements")
    health.parse_ok(SOURCE)
    return quarters, None


def quarterly_statements(ticker: str) -> QuarterlyStatements:
    """Up to STATEMENT_QUARTERS newest quarters of a company's income statement and balance sheet, two requests. Job threads only."""
    statements = {}
    for name, kind, parse in (("income", "I", _income_quarters), ("balance", "B", lambda frame: _quarters(frame, BALANCE_ROWS))):
        quarters, stopped = _quarterly(ticker, kind, parse)
        if quarters is None:
            return QuarterlyStatements(None, stopped)
        statements[name] = quarters
    return QuarterlyStatements(statements, None)


class FinvizAdapter:
    """finviz quote pages, statements, the earnings calendar, sector and industry performance, options chains, news and quotes for US listings, some futures and currency pairs, through finvizfinance on the gate session. Quotes are its one router dataset, as a background fallback (registry.BACKGROUND_FALLBACKS)."""

    name = SOURCE
    label = LABEL
    capabilities = {Dataset.QUOTE_SNAPSHOT: frozenset({Market.US, Market.OTHER})}

    def unavailable(self) -> Optional[str]:
        if not limits()["enabled"]:
            return "disabled"
        if GATE.cooling:
            return "cooling down"
        return None

    @staticmethod
    def serves(ticker: str) -> bool:
        """Of Market.OTHER only the mapped futures and currency pairs."""
        return ticker in FUTURES or ticker in FOREX or _SYMBOL.fullmatch(ticker) is not None

    def fetch(self, dataset: Dataset, ticker: str, **params) -> Optional[Fetched]:
        return self.fetch_many(dataset, [ticker]).get(ticker)

    def fetch_many(self, dataset: Dataset, tickers: list[str], **params) -> dict[str, Fetched]:
        """A US listing only once the Data Source Collector verified its finviz symbol: an unchecked one could be another company's."""
        if dataset is not Dataset.QUOTE_SNAPSHOT:
            raise ValueError(f"finviz does not serve {getattr(dataset, 'value', dataset)} on the router")
        mapped = [t for t in tickers if t in FUTURES or t in FOREX]
        found = performance_quotes(mapped) if mapped else {}
        listings = [t for t in tickers if t not in found and t not in mapped]
        verified = verified_symbols(SOURCE, listings) if listings else set()
        if verified:
            found.update(quotes([t for t in listings if t in verified]))
        now = time.time()
        return {ticker: Fetched(value=value, source=SOURCE, fetched_at=now) for ticker, value in found.items()}

    quote_page = staticmethod(quote_page)
    statements = staticmethod(statements)
    earnings_calendar = staticmethod(earnings_calendar)
    options_page = staticmethod(options_page)
    ticker_news = staticmethod(ticker_news)
    market_news = staticmethod(market_news)
    group_performance = staticmethod(group_performance)


ADAPTER = FinvizAdapter()
