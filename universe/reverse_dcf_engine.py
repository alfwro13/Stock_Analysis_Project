# GUI name: "Reverse DCF". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.
"""Market-implied growth per in-scope equity from the stored `.info` dumps and annual statements; the sole writer of `reverse_dcf` and of `reverse_dcf_shadow`, the same calculation on LSE Data's longer history, which never feeds the live figures."""
import json
import logging
import os
import statistics
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Optional

from helpers import fundamentals_helpers as fh
from config import FORENSIC_DIR, FUNDAMENTALS_DIR, load_config
from constants import FUNDAMENTALS_MAX_AGE_DAYS
from data_sources import statements, yields
from db.database import get_connection
from db.helpers import get_portfolio_watchlist_tickers
from utils import (
    contained_ticker_path,
    fundamentals_dump_age,
    load_fundamentals_dump,
    normalize_currency_bucket,
    normalize_ticker,
    safe_ticker_filename,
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
)
_SHADOW_RESULT_COLUMNS = (
    "status", "na_reason", "implied_fcf_cagr", "historical_cagr", "anchor_type", "expectation_gap", "verdict",
    "fcf_base", "fcf_base_type", "currency",
)
_SHADOW_COLUMNS = (
    "ticker", "computed_at", "source", *_SHADOW_RESULT_COLUMNS,
    "anchor_years", "anchor_first_period", "anchor_last_period", "live_anchor_years",
)
# Longest step between two fiscal year ends of an unbroken history (a 53-week year, or a year end moved by a few weeks).
_MAX_FISCAL_YEAR_DAYS = 400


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


def _currency_factor(quote_bucket: str, financial_bucket: str) -> Optional[float]:
    from helpers.portfolio_service import get_rate_to_base

    if quote_bucket == financial_bucket:
        return 1.0
    quote_rate = get_rate_to_base(quote_bucket)
    financial_rate = get_rate_to_base(financial_bucket)
    if quote_rate is None or not financial_rate:
        return None
    return quote_rate / financial_rate


def _annual_series(data: dict) -> tuple:
    """({period end: free cash flow}, {period end: revenue}) of a statements file, missing years left out."""
    def _series(statement: dict, line: str) -> dict:
        values = {}
        for period, items in statement.items():
            value = (items or {}).get(line)
            if isinstance(value, (int, float)) and value == value:
                values[period[:10]] = float(value)
        return values

    return _series(data.get("cashflow") or {}, "Free Cash Flow"), _series(data.get("financials") or {}, "Total Revenue")


def _history(fcf: dict, revenue: dict) -> dict:
    return {
        "fcf": [fcf[p] for p in sorted(fcf)],
        "revenue": [revenue[p] for p in sorted(revenue)],
        "margins": [fcf[p] / revenue[p] for p in sorted(set(fcf) & set(revenue)) if revenue[p] > 0],
    }


def load_statement_history(ticker: str) -> dict:
    """{'fcf': [...], 'revenue': [...], 'margins': [...]} oldest year first from Yahoo's annual statements file; empty lists when absent."""
    safe = safe_ticker_filename(ticker)
    path = FORENSIC_DIR / f"{safe}.json" if safe else None
    if path is None or not path.exists():
        return _history({}, {})
    with open(path) as f:
        return _history(*_annual_series(json.load(f)))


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
        fcf, revenue, sector = info.get("freeCashflow"), info.get("totalRevenue"), info.get("sector")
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
    if _not_applicable(info):
        row["status"] = STATUS_NOT_APPLICABLE
        row["revenue_status"] = STATUS_NOT_APPLICABLE
        row["na_reason"] = STATUS_REASONS[STATUS_NOT_APPLICABLE]
        return row

    financial_currency = info.get("financialCurrency") or info.get("currency")
    row["currency"] = normalize_currency_bucket(financial_currency)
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

    ttm_fcf, ttm_revenue = info.get("freeCashflow"), info.get("totalRevenue")
    if ttm_fcf is not None and ttm_revenue:
        row["current_margin"] = ttm_fcf / ttm_revenue
    statement_revenue = history["revenue"][-1] if history["revenue"] and history["revenue"][-1] > 0 else ttm_revenue
    fcf_base, base_type = fh.choose_fcf_base(ttm_fcf, statement_revenue, history["margins"])
    if fcf_base is None:
        row["status"] = STATUS_NEGATIVE_FCF if ttm_fcf is not None else STATUS_INSUFFICIENT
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


def _shadow_row(ticker: str, info: dict, live: dict, live_history: dict, rate_lookup: Callable[[str], tuple],
                fx_lookup: Callable[[str, str], Optional[float]], sector_margin: Optional[float]) -> Optional[dict]:
    """The live calculation with only the yearly history swapped for LSE Data's; None when it does not apply or the statements are in another currency than the company's figures."""
    if live["status"] == STATUS_NOT_APPLICABLE:
        return None
    data = statements.load(ticker)
    if data is None or normalize_currency_bucket(data["currency"]) != live["currency"]:
        return None
    fcf, revenue = (_unbroken(series) for series in _annual_series(data))
    result = evaluate(info, _history(fcf, revenue), rate_lookup, fx_lookup, sector_margin)
    anchor = {ANCHOR_FCF: fcf, ANCHOR_REVENUE: revenue}.get(result["anchor_type"], {})
    live_anchor = {ANCHOR_FCF: live_history["fcf"], ANCHOR_REVENUE: live_history["revenue"]}.get(live["anchor_type"], [])
    return {
        **{column: result[column] for column in _SHADOW_RESULT_COLUMNS}, "ticker": ticker, "source": statements.SOURCE,
        "anchor_years": len(anchor) or None, "anchor_first_period": min(anchor, default=None),
        "anchor_last_period": max(anchor, default=None), "live_anchor_years": len(live_anchor) or None,
    }


def _save_shadow(rows: list, keep: Optional[set]) -> None:
    """Given keep (the full run), stored rows of every other ticker not in rows are deleted: a ticker whose comparison does not apply must not show an old one."""
    conn = None
    try:
        conn = get_connection()
        conn.executemany(
            f"INSERT OR REPLACE INTO reverse_dcf_shadow ({', '.join(_SHADOW_COLUMNS)}) VALUES ({', '.join('?' * len(_SHADOW_COLUMNS))})",
            [tuple(row[c] for c in _SHADOW_COLUMNS) for row in rows],
        )
        if keep is not None:
            keep = keep | {row["ticker"] for row in rows}
            stored = [r["ticker"] for r in conn.execute("SELECT ticker FROM reverse_dcf_shadow").fetchall()]
            conn.executemany("DELETE FROM reverse_dcf_shadow WHERE ticker = ?", [(t,) for t in stored if t not in keep])
        conn.commit()
    finally:
        if conn:
            conn.close()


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
        infos[ticker] = load_fundamentals_dump(ticker)
    return infos, stale


def run_reverse_dcf(tickers: Optional[list] = None) -> dict:
    """Recompute every ticker with a dump; a dump past FUNDAMENTALS_MAX_AGE_DAYS leaves its stored row untouched, and rows for tickers out of scope are deleted. Given tickers, only their rows are written, against sector medians over the whole scope."""
    infos, stale = _load_infos(tickers if tickers is not None else _scope())
    sector_infos = infos if tickers is None else {**_load_infos(_scope())[0], **infos}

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
            factors[key] = _currency_factor(quote_bucket, financial_bucket)
        return factors[key]

    computed_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    rows, shadow_rows, failed = [], [], set()
    shadow_scope = set(get_portfolio_watchlist_tickers()) if statements.in_use() else set()
    for ticker, info in infos.items():
        sector_margin = sector_margins.get(info.get("sector"))
        try:
            history = load_statement_history(ticker)
            row = evaluate(info, history, rate_lookup, fx_lookup, sector_margin)
        except Exception as e:
            logger.warning("Reverse DCF failed for %s: %s", ticker, e)
            failed.add(ticker)
            continue
        row.update(ticker=ticker, computed_at=computed_at)
        rows.append(tuple(row[c] for c in _COLUMNS))
        if ticker not in shadow_scope:
            continue
        try:
            shadow = _shadow_row(ticker, info, row, history, rate_lookup, fx_lookup, sector_margin)
        except Exception as e:
            logger.warning("Reverse DCF 10-year shadow failed for %s: %s", ticker, e)
            failed.add(ticker)
            continue
        if shadow is not None:
            shadow_rows.append({**shadow, "computed_at": computed_at})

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
    if statements.in_use():
        try:
            _save_shadow(shadow_rows, shadow_scope & (failed | set(stale)) if tickers is None else None)
        except Exception as e:
            logger.warning("Reverse DCF 10-year shadow not saved: %s", e)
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


def get_shadow(ticker: str) -> Optional[dict]:
    """The stored 10-year shadow row of one ticker, for the line under its live Reverse DCF."""
    return next(iter(_shadow_rows("WHERE s.ticker = ?", (ticker,))), None)


def get_comparison() -> list:
    """Every 10-year shadow row beside the live one, by ticker, for the Reverse DCF Comparison page."""
    return _shadow_rows("ORDER BY s.ticker", ())


def _shadow_rows(clause: str, params: tuple) -> list:
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            "SELECT s.*, l.status AS live_status, l.implied_fcf_cagr AS live_implied_fcf_cagr, l.historical_cagr AS live_historical_cagr, "
            "l.anchor_type AS live_anchor_type, l.expectation_gap AS live_expectation_gap, l.verdict AS live_verdict, ss.company_name "
            "FROM reverse_dcf_shadow s LEFT JOIN reverse_dcf l ON l.ticker = s.ticker "
            f"LEFT JOIN stock_signals ss ON ss.ticker = s.ticker {clause}", params,
        ).fetchall()
        return [{**dict(r), "verdict_changed": r["verdict"] != r["live_verdict"]} for r in rows]
    finally:
        if conn:
            conn.close()


def get_column_values(tickers: list) -> dict:
    """{ticker: {implied_fcf_cagr, expectation_gap, dcf_verdict, implied_revenue_cagr, dcf_na_reason}} for the Portfolio/Watchlist optional columns."""
    return {
        ticker: {
            "implied_fcf_cagr": row["implied_fcf_cagr"],
            "expectation_gap": row["expectation_gap"],
            "dcf_verdict": row["verdict"],
            "implied_revenue_cagr": row["implied_revenue_cagr"],
            "dcf_na_reason": row["na_reason"],
        }
        for ticker, row in get_reverse_dcf_values(tickers).items()
    }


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
