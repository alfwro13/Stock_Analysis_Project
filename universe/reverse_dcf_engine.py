# GUI name: "Reverse DCF". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.
"""Market-implied growth per in-scope equity from the stored `.info` dumps and annual statements; measured against two yardsticks: the recent trend (Yahoo's 4 to 5 years) and, for Portfolio and Watchlist companies, the long-term growth (LSE Data's up to 10 years); the sole writer of `reverse_dcf`."""
import logging
import os
import statistics
import time
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Optional

from helpers import fundamentals_helpers as fh
from config import FUNDAMENTALS_DIR, load_config
from constants import FUNDAMENTALS_MAX_AGE_DAYS
from data_sources import statements, trailing_cash_flow, yields
from data_sources.yahoo_transport import yahoo_rate_limit_trips
from db.database import get_connection
from db.helpers import get_portfolio_watchlist_tickers
from utils import (
    contained_ticker_path,
    fundamentals_dump_age,
    ignored_tickers_set,
    is_excluded_from_yahoo_fetch,
    load_fundamentals_dump,
    normalize_currency_bucket,
    normalize_ticker,
)

logger = logging.getLogger(__name__)

STATUS_OK = "ok"
STATUS_NEGATIVE_FCF = "negative_fcf"
STATUS_NOT_APPLICABLE = "not_applicable"
STATUS_INSUFFICIENT = "insufficient_data"
STATUS_FX_UNAVAILABLE = "fx_unavailable"
STATUS_OUT_OF_RANGE = "out_of_range"
STATUS_NOT_NEEDED = "not_needed"

STATUS_REASONS = {
    STATUS_NEGATIVE_FCF: "Free cash flow is zero or negative, so there is no positive cash flow to grow.",
    STATUS_NOT_APPLICABLE: "Not applicable: funds, banks, insurers and REITs are not valued on free cash flow.",
    STATUS_INSUFFICIENT: "Insufficient data: market cap, beta or free cash flow is missing from the stored fundamentals.",
    STATUS_FX_UNAVAILABLE: "No usable exchange rate between the quote and reporting currencies.",
    STATUS_OUT_OF_RANGE: "The price implies growth outside -50% to +150% a year.",
}

ANCHOR_FCF = "fcf_cagr"
ANCHOR_REVENUE = "revenue_cagr"
TARGET_OWN = "own_best_3y"
TARGET_SECTOR = "sector_median"

VERDICT_CLASSES = {
    fh.VERDICT_DECLINE: "dcf-verdict-decline",
    fh.VERDICT_LOW_HURDLE: "dcf-verdict-low",
    fh.VERDICT_REASONABLE: "dcf-verdict-reasonable",
    fh.VERDICT_STRETCHED: "dcf-verdict-stretched",
    fh.VERDICT_PERFECTION: "dcf-verdict-perfection",
}

RATE_SOURCES = {"GBP": "UK_GILT_BASELINE", "USD": "TNX_BASELINE"}
RATE_FALLBACKS = {"GBP": yields.UK10Y, "USD": yields.US10Y}
RATE_MAX_AGE_DAYS = 10
_EXCLUDED_SECTORS = {"financial services", "real estate"}

_COLUMNS = (
    "ticker", "computed_at", "status", "na_reason", "implied_fcf_cagr", "historical_cagr", "anchor_type",
    "expectation_gap", "verdict", "discount_rate", "terminal_growth", "risk_free", "risk_free_source", "beta",
    "fcf_base", "fcf_base_type", "market_cap", "enterprise_value", "currency", "implied_revenue_cagr",
    "revenue_status", "target_margin", "target_margin_source", "current_margin",
    "recent_first_period", "recent_last_period",
    "long_term_cagr", "long_term_anchor_type", "long_term_gap", "long_term_verdict", "long_term_years",
    "long_term_first_period", "long_term_last_period", "long_term_na_reason",
)
# Longest step between two fiscal year ends of an unbroken history (a 53-week year, or a year end moved by a few weeks).
_MAX_FISCAL_YEAR_DAYS = 400
# Two sources can date the same fiscal year end a few days apart (52/53-week years).
_SAME_YEAR_END_DAYS = 20

LONG_TERM_OFF = "LSE Data is off"
LONG_TERM_NOT_COVERED = "it covers Portfolio and Watchlist companies only"
LONG_TERM_NO_STATEMENTS = "LSE Data has no statements for this company"
LONG_TERM_OTHER_CURRENCY = "LSE Data reports this company in another currency"
LONG_TERM_SOURCES_DIFFER = "LSE Data and Yahoo report different figures for the same years"
LONG_TERM_NO_GROWTH = "free cash flow and revenue give no growth rate over the period"
LONG_TERM_FAILED = "the calculation failed on the last run"
LONG_TERM_PENDING = "it has not been calculated yet"


def risk_free_rate(currency: Optional[str]) -> tuple:
    """(annual rate as a fraction, source): the stored 10-year gilt for GBP or US Treasury for USD while recent, else LSE Data's stored close (source `lsedata_<series>`), else the configured RISK_FREE_RATE."""
    from helpers.price_history_helpers import load_daily_close

    bucket = normalize_currency_bucket(currency) or ""
    series_name = RATE_SOURCES.get(bucket)
    if series_name:
        close = load_daily_close(series_name, read_only=True, tail=1)
        if close is not None and not close.empty:
            last = close.index[-1].to_pydatetime().replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) - last <= timedelta(days=RATE_MAX_AGE_DAYS):
                return float(close.iloc[-1]) / 100.0, series_name
        stored = yields.latest(RATE_FALLBACKS[bucket])
        if stored is not None:
            return stored.value / 100.0, f"lsedata_{RATE_FALLBACKS[bucket]}"
    return float(load_config().get("RISK_FREE_RATE", 0.045)), "config"


def _annual_series(data: dict, sector: Optional[str]) -> tuple:
    """({period end: free cash flow}, {period end: revenue}) of a statements file, missing years left out."""
    def _number(items: Optional[dict], line: str) -> Optional[float]:
        value = (items or {}).get(line)
        return float(value) if isinstance(value, (int, float)) and value == value else None

    fcf, revenue = {}, {}
    for period, items in (data.get("cashflow") or {}).items():
        free = _number(items, "Free Cash Flow")
        if free is not None and not fh.capital_spending_unreported(sector, free, _number(items, "Operating Cash Flow"), _number(items, "Capital Expenditure")):
            fcf[period[:10]] = free
    for period, items in (data.get("financials") or {}).items():
        value = _number(items, "Total Revenue")
        if value is not None:
            revenue[period[:10]] = value
    return fcf, revenue


def _history(fcf: dict, revenue: dict) -> dict:
    return {
        "fcf": [fcf[p] for p in sorted(fcf)],
        "revenue": [revenue[p] for p in sorted(revenue)],
        "margins": [fcf[p] / revenue[p] for p in sorted(set(fcf) & set(revenue)) if revenue[p] > 0],
    }


def _yahoo_series(ticker: str, sector: Optional[str]) -> tuple:
    from universe.forensic_engine import load_yahoo_statements

    data = load_yahoo_statements(ticker)
    return _annual_series(data, sector) if data else ({}, {})


def _unbroken(series: dict) -> dict:
    """The newest run of consecutive fiscal years: a CAGR counts its periods as years, so a missing year must end the history."""
    kept: dict = {}
    for period in sorted(series, reverse=True):
        if kept and (date.fromisoformat(min(kept)) - date.fromisoformat(period)).days > _MAX_FISCAL_YEAR_DAYS:
            break
        kept[period] = series[period]
    return kept


def _not_applicable(info: dict) -> bool:
    if info.get("quoteType") != "EQUITY":
        return True
    sector = (info.get("sector") or "").strip().lower()
    return sector in _EXCLUDED_SECTORS or "reit" in (info.get("industry") or "").lower()


def sector_target_margins(infos: dict) -> dict:
    """{sector: median positive TTM FCF margin} over equities with at least REVERSE_DCF_MIN_SECTOR_PEERS positive-margin peers."""
    margins: dict = {}
    for info in infos.values():
        if _not_applicable(info):
            continue
        fcf, revenue, sector = fh.trailing_free_cash_flow(info), info.get("totalRevenue"), info.get("sector")
        if sector and fcf and revenue and fcf > 0 and revenue > 0:
            margins.setdefault(sector, []).append(fcf / revenue)
    return {s: statistics.median(m) for s, m in margins.items() if len(m) >= fh.REVERSE_DCF_MIN_SECTOR_PEERS}


def evaluate(
    info: dict,
    history: dict,
    rate_lookup: Callable[[str], tuple],
    fx_lookup: Callable[[str, str], Optional[float]],
    sector_margin: Optional[float],
) -> dict:
    """One ticker's reverse_dcf row (without ticker/computed_at); growth, gap and verdict stay None unless the solve succeeds."""
    row = {column: None for column in _COLUMNS[2:]}
    row["terminal_growth"] = fh.REVERSE_DCF_TERMINAL_GROWTH
    row["revenue_status"] = STATUS_NOT_NEEDED
    row["currency"] = normalize_currency_bucket(info.get("financialCurrency") or info.get("currency"))
    if _not_applicable(info):
        row["status"] = STATUS_NOT_APPLICABLE
        row["revenue_status"] = STATUS_NOT_APPLICABLE
        row["na_reason"] = STATUS_REASONS[STATUS_NOT_APPLICABLE]
        return row

    quote_market_cap, beta = info.get("marketCap"), info.get("beta")
    if not quote_market_cap or beta is None or row["currency"] is None:
        row["status"] = row["revenue_status"] = STATUS_INSUFFICIENT
        row["na_reason"] = STATUS_REASONS[STATUS_INSUFFICIENT]
        return row

    factor = fx_lookup(normalize_currency_bucket(info.get("currency")) or row["currency"], row["currency"])
    if factor is None:
        row["status"] = row["revenue_status"] = STATUS_FX_UNAVAILABLE
        row["na_reason"] = STATUS_REASONS[STATUS_FX_UNAVAILABLE]
        return row
    market_cap = quote_market_cap * factor
    row["market_cap"] = market_cap
    debt, cash = info.get("totalDebt"), info.get("totalCash")
    if debt is not None and cash is not None:
        row["enterprise_value"] = market_cap + debt - cash

    row["risk_free"], row["risk_free_source"] = rate_lookup(row["currency"])
    row["beta"] = beta
    discount_rate = fh.reverse_dcf_discount_rate(row["risk_free"], beta)
    row["discount_rate"] = discount_rate

    fcf_cagr = fh.statement_cagr(history["fcf"])
    revenue_cagr = fh.statement_cagr(history["revenue"])
    if fcf_cagr is not None:
        row["historical_cagr"], row["anchor_type"] = fcf_cagr, ANCHOR_FCF
    elif revenue_cagr is not None:
        row["historical_cagr"], row["anchor_type"] = revenue_cagr, ANCHOR_REVENUE

    ttm_fcf, ttm_revenue = fh.trailing_free_cash_flow(info), info.get("totalRevenue")
    if ttm_fcf is not None and ttm_revenue:
        row["current_margin"] = ttm_fcf / ttm_revenue
    elif ttm_fcf is None and history["margins"]:
        row["current_margin"] = history["margins"][-1]
    statement_revenue = history["revenue"][-1] if history["revenue"] and history["revenue"][-1] > 0 else ttm_revenue
    fcf_base, base_type = fh.choose_fcf_base(ttm_fcf, statement_revenue, history["margins"])
    if fcf_base is None:
        negative = row["current_margin"] <= 0 if ttm_fcf is None and history["margins"] else ttm_fcf is not None
        row["status"] = STATUS_NEGATIVE_FCF if negative else STATUS_INSUFFICIENT
        row["na_reason"] = STATUS_REASONS[row["status"]]
        _revenue_fallback(row, history, market_cap, ttm_revenue, sector_margin)
        return row

    row["fcf_base"], row["fcf_base_type"] = fcf_base, base_type
    growth = fh.solve_implied_growth(market_cap, fcf_base, discount_rate, fh.REVERSE_DCF_TERMINAL_GROWTH)
    if growth is None:
        row["status"] = STATUS_OUT_OF_RANGE
        row["na_reason"] = STATUS_REASONS[STATUS_OUT_OF_RANGE]
        return row
    row["status"] = STATUS_OK
    row["implied_fcf_cagr"] = growth
    if row["historical_cagr"] is not None:
        row["expectation_gap"] = growth - row["historical_cagr"]
    row["verdict"] = fh.expectation_verdict(growth, row["expectation_gap"])
    return row


def _revenue_fallback(row: dict, history: dict, market_cap: float, ttm_revenue: Optional[float],
                      sector_margin: Optional[float]) -> None:
    own = [m for m in history["margins"][-fh.REVERSE_DCF_NORMALISED_PERIODS:] if m > 0]
    if own:
        row["target_margin"], row["target_margin_source"] = max(own), TARGET_OWN
    elif sector_margin is not None:
        row["target_margin"], row["target_margin_source"] = sector_margin, TARGET_SECTOR
    if not ttm_revenue or ttm_revenue <= 0 or row["current_margin"] is None or row["target_margin"] is None:
        row["revenue_status"] = STATUS_INSUFFICIENT
        return
    growth = fh.solve_implied_revenue_growth(
        market_cap, ttm_revenue, row["current_margin"], row["target_margin"],
        row["discount_rate"], fh.REVERSE_DCF_TERMINAL_GROWTH,
    )
    row["revenue_status"] = STATUS_OK if growth is not None else STATUS_OUT_OF_RANGE
    row["implied_revenue_cagr"] = growth


def _sources_differ(long_series: dict, yahoo_series: dict) -> bool:
    """True when any fiscal year both sources report differs by more than LONG_TERM_SOURCE_TOLERANCE of Yahoo's value."""
    for period, value in long_series.items():
        for yahoo_period, yahoo_value in yahoo_series.items():
            if abs((date.fromisoformat(period) - date.fromisoformat(yahoo_period)).days) <= _SAME_YEAR_END_DAYS:
                if abs(value - yahoo_value) > fh.LONG_TERM_SOURCE_TOLERANCE * abs(yahoo_value):
                    return True
    return False


def long_term_view(growth: float, currency: str, data: Optional[dict], yahoo_series: tuple, sector: Optional[str]) -> dict:
    """The long_term_* columns: `growth` (the one implied growth) against LSE Data's averaged growth, or only the reason there is none. Figures the two sources disagree on end the search: revenue must not stand in for a doubtful cash flow."""
    if data is None:
        return {"long_term_na_reason": LONG_TERM_NO_STATEMENTS}
    if normalize_currency_bucket(data["currency"]) != currency:
        return {"long_term_na_reason": LONG_TERM_OTHER_CURRENCY}
    longest = 0
    for anchor_type, raw, yahoo in zip((ANCHOR_FCF, ANCHOR_REVENUE), _annual_series(data, sector), yahoo_series):
        series = _unbroken(raw)
        longest = max(longest, len(series))
        if _sources_differ(series, yahoo):
            return {"long_term_na_reason": LONG_TERM_SOURCES_DIFFER}
        cagr = fh.long_term_cagr([series[p] for p in sorted(series)])
        if cagr is None:
            continue
        gap = growth - cagr
        return {
            "long_term_cagr": cagr, "long_term_anchor_type": anchor_type, "long_term_gap": gap,
            "long_term_verdict": fh.expectation_verdict(growth, gap), "long_term_years": len(series),
            "long_term_first_period": min(series), "long_term_last_period": max(series),
        }
    if longest < fh.LONG_TERM_MIN_YEARS:
        return {"long_term_na_reason": f"LSE Data has {longest} unbroken year{'' if longest == 1 else 's'}, {fh.LONG_TERM_MIN_YEARS} needed"}
    return {"long_term_na_reason": LONG_TERM_NO_GROWTH}


def _horizon_columns(ticker: str, row: dict, yahoo_series: tuple, covered: Optional[set], sector: Optional[str]) -> dict:
    """The period columns of the recent trend and the long-term columns of a solved row; `covered` is None while LSE Data is off."""
    columns: dict = {}
    recent = dict(zip((ANCHOR_FCF, ANCHOR_REVENUE), yahoo_series)).get(row["anchor_type"])
    if recent:
        columns.update(recent_first_period=min(recent), recent_last_period=max(recent))
    if row["status"] != STATUS_OK:
        return columns
    if covered is None:
        return {**columns, "long_term_na_reason": LONG_TERM_OFF}
    if ticker not in covered:
        return {**columns, "long_term_na_reason": LONG_TERM_NOT_COVERED}
    try:
        return {**columns, **long_term_view(row["implied_fcf_cagr"], row["currency"], statements.load(ticker), yahoo_series, sector)}
    except Exception as e:
        logger.warning("Long-term Reverse DCF failed for %s: %s", ticker, e)
        return {**columns, "long_term_na_reason": LONG_TERM_FAILED}


def _scope() -> list:
    from data_engine import DataEngine
    from quant.quant_signals import QuantEngine

    scope = QuantEngine._scan_scope()
    return sorted(scope if scope is not None else {normalize_ticker(t) for t in DataEngine().get_all_tickers()})


def _load_infos(scope) -> tuple:
    infos, stale = {}, []
    for ticker in scope:
        path = contained_ticker_path(FUNDAMENTALS_DIR, ticker, ".json")
        if path is None or not os.path.exists(path):
            continue
        if fundamentals_dump_age(path) > timedelta(days=FUNDAMENTALS_MAX_AGE_DAYS):
            stale.append(ticker)
            continue
        info = load_fundamentals_dump(ticker)
        # Without its statement the verdict would rest on other figures until the next fetch.
        if trailing_cash_flow.missing(info):
            stale.append(ticker)
        else:
            infos[ticker] = info
    return infos, stale


def _refresh_statements(infos: dict) -> None:
    """Fetches the annual statements the normalised base needs where the cash flow statement of the last 12 months gives no free cash flow, and keeps those files fresh. Tickers of the nightly set belong to the Forensic Quarterly Data Fetch once they have a file, except while its statements end in different fiscal years; a fetched one is scored again (the alert stays in the monthly job). Stops at the first Yahoo rate limit; the rest stay due for the next run."""
    from data_engine import DataEngine
    from universe import forensic_engine
    from universe.profile_engine import load_blacklist

    nightly = set(DataEngine().get_all_tickers())
    blacklist, ignored = load_blacklist(), ignored_tickers_set()
    now_utc = datetime.now(timezone.utc)
    due = []
    for ticker, info in infos.items():
        stored = forensic_engine.has_yahoo_statements(ticker)
        without_cash_flow = fh.TRAILING_CASH_FLOW_KEY in info and fh.trailing_free_cash_flow(info) is None
        if _not_applicable(info) or not (without_cash_flow or stored) or (stored and ticker in nightly and not forensic_engine.statements_mismatched(ticker)):
            continue
        if ticker in blacklist or is_excluded_from_yahoo_fetch(ticker, ignored) or forensic_engine.statements_are_fresh(ticker, now_utc):
            continue
        due.append(ticker)
    trips = yahoo_rate_limit_trips()
    fetched = 0
    for ticker in sorted(due, key=lambda t: (t not in nightly, t)):
        try:
            if forensic_engine.fetch_statements(ticker, now_utc):
                fetched += 1
                if ticker in nightly:
                    forensic_engine.score_ticker(ticker, now_utc.strftime("%Y-%m-%d %H:%M:%S"))
        except Exception as e:
            logger.warning("[%s] Annual statements fetch for the Reverse DCF failed: %s", ticker, e)
        if yahoo_rate_limit_trips() != trips:
            logger.warning("Annual statements fetch for the Reverse DCF stopped at a Yahoo rate limit; the rest are fetched next run.")
            break
        time.sleep(0.5)
    if due:
        logger.info("Reverse DCF: annual statements fetched for %d of %d due ticker(s).", fetched, len(due))


def run_reverse_dcf(tickers: Optional[list] = None) -> dict:
    """Recompute every ticker with a dump; a dump past FUNDAMENTALS_MAX_AGE_DAYS or whose cash flow statement was never fetched leaves its stored row untouched, and rows for tickers out of scope are deleted. Given tickers, only their rows are written, against sector medians over the whole scope."""
    infos, stale = _load_infos(tickers if tickers is not None else _scope())
    if tickers is None:
        try:
            _refresh_statements(infos)
        except Exception:
            logger.error("Reverse DCF: could not refresh the annual statements.", exc_info=True)
    sector_infos = infos if tickers is None else {**_load_infos(_scope())[0], **infos}

    from helpers.portfolio_service import currency_factor

    sector_margins = sector_target_margins(sector_infos)
    rates: dict = {}
    factors: dict = {}

    def rate_lookup(currency: str) -> tuple:
        if currency not in rates:
            rates[currency] = risk_free_rate(currency)
        return rates[currency]

    def fx_lookup(quote_bucket: str, financial_bucket: str) -> Optional[float]:
        key = (quote_bucket, financial_bucket)
        if key not in factors:
            factors[key] = currency_factor(quote_bucket, financial_bucket)
        return factors[key]

    computed_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    rows = []
    covered = set(get_portfolio_watchlist_tickers()) if statements.in_use() else None
    for ticker, info in infos.items():
        sector_margin = sector_margins.get(info.get("sector"))
        try:
            yahoo_series = _yahoo_series(ticker, info.get("sector"))
            row = evaluate(info, _history(*yahoo_series), rate_lookup, fx_lookup, sector_margin)
        except Exception as e:
            logger.warning("Reverse DCF failed for %s: %s", ticker, e)
            continue
        row.update(_horizon_columns(ticker, row, yahoo_series, covered, info.get("sector")), ticker=ticker, computed_at=computed_at)
        rows.append(tuple(row[c] for c in _COLUMNS))

    conn = None
    try:
        conn = get_connection()
        conn.executemany(
            f"INSERT OR REPLACE INTO reverse_dcf ({', '.join(_COLUMNS)}) VALUES ({', '.join('?' * len(_COLUMNS))})",
            rows,
        )
        if tickers is None:
            keep = set(infos) | set(stale)
            stored = [r["ticker"] for r in conn.execute("SELECT ticker FROM reverse_dcf").fetchall()]
            conn.executemany("DELETE FROM reverse_dcf WHERE ticker = ?", [(t,) for t in stored if t not in keep])
        conn.commit()
    finally:
        if conn:
            conn.close()
    summary = {"written": len(rows), "stale": len(stale), "ok": sum(1 for r in rows if r[2] == STATUS_OK)}
    logger.info("Reverse DCF: %d rows written (%d ok), %d stale dumps left untouched.", summary["written"], summary["ok"], summary["stale"])
    return summary


def get_reverse_dcf_values(tickers: list) -> dict:
    """{ticker: stored reverse_dcf row} for the given tickers; tickers with no row are absent."""
    if not tickers:
        return {}
    conn = None
    try:
        conn = get_connection()
        placeholders = ",".join("?" * len(tickers))
        rows = conn.execute(f"SELECT * FROM reverse_dcf WHERE ticker IN ({placeholders})", list(tickers)).fetchall()
        return {r["ticker"]: dict(r) for r in rows}
    finally:
        if conn:
            conn.close()


def main_view(row: dict) -> dict:
    """The gap and verdict a page shows for a stored row: the long-term ones, else the recent ones with `fallback_reason` saying why."""
    if row["long_term_verdict"] is not None:
        return {"gap": row["long_term_gap"], "verdict": row["long_term_verdict"], "fallback_reason": None}
    return {
        "gap": row["expectation_gap"], "verdict": row["verdict"],
        "fallback_reason": (row["long_term_na_reason"] or LONG_TERM_PENDING) if row["status"] == STATUS_OK else None,
    }


def reading(row: dict) -> Optional[str]:
    return fh.horizon_reading(row["implied_fcf_cagr"], row["long_term_gap"], row["expectation_gap"])


def get_column_values(tickers: list) -> dict:
    """{ticker: {implied_fcf_cagr, expectation_gap, dcf_verdict, dcf_reading, implied_revenue_cagr, dcf_na_reason, dcf_fallback_reason, reporting_currency}} for the Portfolio/Watchlist optional columns; gap and verdict are the main_view() ones."""
    values = {}
    for ticker, row in get_reverse_dcf_values(tickers).items():
        view = main_view(row)
        values[ticker] = {
            "implied_fcf_cagr": row["implied_fcf_cagr"],
            "expectation_gap": view["gap"],
            "dcf_verdict": view["verdict"],
            "dcf_reading": reading(row),
            "implied_revenue_cagr": row["implied_revenue_cagr"],
            "dcf_na_reason": row["na_reason"],
            "dcf_fallback_reason": view["fallback_reason"],
            "reporting_currency": row["currency"],
        }
    return values


def get_reverse_dcf(ticker: str) -> Optional[dict]:
    """The stored row plus its 3x3 sensitivity grid for Stock Detail; None when never computed."""
    row = get_reverse_dcf_values([ticker]).get(ticker)
    if row is None:
        return None
    row["sensitivity"] = None
    if row["status"] == STATUS_OK:
        row["sensitivity"] = fh.reverse_dcf_sensitivity(
            row["market_cap"], row["fcf_base"], row["discount_rate"], row["terminal_growth"]
        )
    return row
