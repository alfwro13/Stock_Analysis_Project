import json
import hashlib
import logging
from typing import Dict, Any, Optional

from config import HISTORICAL_DIR, INTRADAY_DIR, load_config
from constants import HEAT_INDEX_METHOD_VERSION
from db.database import get_connection
from db.helpers import report_quant_fresh_since
from helpers.portfolio_service import get_rate_to_base, get_fx_cache_status
from utils import cached_fundamentals_extra, price_in_major_unit, safe_http_url, safe_ticker_filename
from helpers.fundamentals_helpers import (
    compute_quality_grade,
    is_quality_compounder,
    is_quality_on_sale,
    is_garp_tenbagger,
    is_mean_reversion_setup,
    is_dividend_harvest_candidate,
)
from alerts.bull_bear_trap_engine import phase_label as _trap_phase_label
from risk.bubble_radar_engine import flag_label as _bubble_flag_label
from patterns.pattern_detection_engine import DETECTORS

logger = logging.getLogger(__name__)


def get_pattern_tags_by_ticker(tickers: list) -> dict:
    """Active Pattern Detection results per ticker, labelled through each family's registry entry; callers fetch once per page and attach each list to row_dict['pattern_detections']."""
    if not tickers:
        return {}
    conn = None
    try:
        conn = get_connection()
        placeholders = ",".join("?" * len(tickers))
        rows = conn.execute(
            f"SELECT ticker, pattern_family, pattern_type, phase FROM pattern_detection_results WHERE ticker IN ({placeholders})",
            tickers,
        ).fetchall()
    except Exception as e:
        logger.error("get_pattern_tags_by_ticker failed: %s", e)
        return {}
    finally:
        if conn:
            conn.close()

    by_ticker: dict = {}
    for row in rows:
        row = dict(row)
        module = DETECTORS.get(row['pattern_family'])
        if module is None:
            continue
        by_ticker.setdefault(row['ticker'], []).append({
            'label': module.phase_label(row['pattern_type'], row['phase']),
            'phase': row['phase'],
            'direction': module.PATTERN_TYPES.get(row['pattern_type']),
        })
    return by_ticker


def compute_badge_tags(row_dict: dict) -> dict:
    """Badges shared by Portfolio, Watchlist and Stock Detail so they never drift; row_dict needs setup_tags (raw JSON), quant_close_price, quant_date (the date of that close), market_cap, trap_phase, bubble_flag, pattern_detections, report_liquid (bool: the ticker passes db.helpers.report_liquid_tickers) and the stock_signals fundamentals."""
    if row_dict.get('setup_tags'):
        try:
            setup_tags_list = json.loads(row_dict['setup_tags'])
        except Exception:
            setup_tags_list = []
    else:
        setup_tags_list = []

    screen_row = dict(row_dict)
    fresh_since = report_quant_fresh_since()
    screen_row['close_price'] = row_dict.get('quant_close_price') if (row_dict.get('quant_date') or '') >= fresh_since else None
    report_tags = []
    if is_quality_compounder(screen_row, fresh_since):
        report_tags.append({'name': 'Quality Compounder', 'tooltip': 'Meets the Market Reports Quality Compounders screen: ROE>15%, low debt, steady growth, reasonable PE.'})
    if is_quality_on_sale(screen_row):
        report_tags.append({'name': 'Quality on Sale', 'tooltip': 'Meets the Market Reports Quality on Sale screen: near its 52-week low despite solid fundamentals.'})
    if is_garp_tenbagger(screen_row, row_dict.get('market_cap'), fresh_since):
        report_tags.append({'name': 'GARP Tenbagger', 'tooltip': 'Meets the Market Reports GARP Tenbaggers screen: low PEG with strong growth (Peter Lynch style).'})
    if is_mean_reversion_setup(screen_row) and row_dict.get('report_liquid'):
        report_tags.append({'name': 'Mean Reversion Setup', 'tooltip': 'Meets the Market Reports Mean Reversion screen: oversold RSI within a longer-term uptrend, and passes its liquidity floor.'})
    if is_dividend_harvest_candidate(screen_row):
        report_tags.append({'name': 'Dividend Harvest', 'tooltip': 'Meets the Market Reports Dividend Harvest screen: solid yield and a healthy composite score, with an ex-dividend date still to come.'})

    return {
        'setup_tags_list': setup_tags_list,
        'quality_grade': compute_quality_grade(row_dict),
        'report_tags': report_tags,
        'trap_phase_label': _trap_phase_label(row_dict.get('trap_phase')) if row_dict.get('trap_phase') and row_dict['trap_phase'] != 'NEUTRAL' else None,
        'bubble_flag_label': _bubble_flag_label(row_dict.get('bubble_flag')),
        'pattern_tags': row_dict.get('pattern_detections') or [],
    }


def get_unread_count() -> int:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) as cnt FROM system_notifications WHERE is_read = 0")
        return cursor.fetchone()['cnt']
    except Exception:
        return 0
    finally:
        if conn:
            conn.close()


_CURRENCY_SYMBOLS = {"USD": "$", "GBP": "£", "GBp": "£", "GBX": "£", "EUR": "€"}


def _with_currency(sign: str, digits: str, currency: Optional[str]) -> str:
    """A symbol for the common currencies, the code behind the number for any other, and the bare number when the currency is not known."""
    symbol = _CURRENCY_SYMBOLS.get(currency, "")
    return f"{sign}{symbol}{digits}" + (f" {currency}" if currency and not symbol else "")


def _fmt_currency(value, currency: Optional[str]) -> Optional[str]:
    """A large amount in the currency's major unit (company figures come in pounds, also for a pence quote)."""
    if value is None:
        return None
    abs_val = abs(value)
    sign = "-" if value < 0 else ""
    if abs_val >= 1e12:
        digits = f"{abs_val/1e12:.2f}T"
    elif abs_val >= 1e9:
        digits = f"{abs_val/1e9:.2f}B"
    elif abs_val >= 1e6:
        digits = f"{abs_val/1e6:.1f}M"
    else:
        digits = f"{abs_val:,.0f}"
    return _with_currency(sign, digits, currency)


def _fmt_volume(value) -> Optional[str]:
    if value is None:
        return None
    if value >= 1e9:
        return f"{value/1e9:.1f}B"
    if value >= 1e6:
        return f"{value/1e6:.1f}M"
    if value >= 1e3:
        return f"{value/1e3:.0f}K"
    return str(int(value))


def _fmt_price(value, currency: Optional[str], decimals: int = 2, with_symbol: bool = True) -> Optional[str]:
    """GBp-aware price formatting: converts pence to pounds and shows a currency symbol, as the inline template logic does."""
    if value is None:
        return None
    val = price_in_major_unit(value, currency)
    if not with_symbol:
        return f"{val:,.{decimals}f}"
    return _with_currency("", f"{val:,.{decimals}f}", currency)


def _format_fundamentals_extra(raw: dict, quote_currency: Optional[str] = None) -> dict:
    """Market cap is in the quote currency, the statement figures in the company's reporting currency."""
    reporting = raw.get("financial_currency")
    employees = raw.get("full_time_employees")
    return {
        "market_cap_fmt": _fmt_currency(raw.get("market_cap"), quote_currency),
        "trailing_eps": raw.get("trailing_eps"),
        "forward_eps": raw.get("forward_eps"),
        "earnings_growth": raw.get("earnings_growth"),
        "free_cash_flow_fmt": _fmt_currency(raw.get("free_cash_flow"), reporting),
        "operating_cash_flow_fmt": _fmt_currency(raw.get("operating_cash_flow"), reporting),
        "stock_compensation_fmt": _fmt_currency(raw.get("stock_compensation"), reporting),
        "cash_flow_as_of": raw.get("cash_flow_as_of"),
        "total_debt_fmt": _fmt_currency(raw.get("total_debt"), reporting),
        "total_cash_fmt": _fmt_currency(raw.get("total_cash"), reporting),
        "net_cash_fmt": _fmt_currency(raw.get("net_cash"), reporting),
        "roa": raw.get("roa"),
        "quick_ratio": raw.get("quick_ratio"),
        "insider_ownership": raw.get("insider_ownership"),
        "payout_ratio": raw.get("payout_ratio"),
        "ex_dividend_date_fmt": raw.get("ex_dividend_date"),
        "average_volume_fmt": _fmt_volume(raw.get("average_volume")),
        "full_time_employees_fmt": f"{employees:,}" if employees else None,
        "website": safe_http_url(raw.get("website")),
    }


def _load_fundamentals_extra(ticker: str, stock_data: Optional[dict] = None) -> dict:
    """Display values of the Yahoo dump's extras; market cap, ex-dividend date and operating cash flow fall back to the stored stock_signals ones, which another source may have filled."""
    raw = cached_fundamentals_extra(ticker) or {}
    if raw and not raw.get("financial_currency"):
        raw["financial_currency"] = (stock_data or {}).get("currency")  # as the Reverse DCF does for the same dump
    for field in ("market_cap", "ex_dividend_date", "operating_cash_flow"):
        if raw.get(field) is None:
            raw[field] = (stock_data or {}).get(field)
    try:
        return _format_fundamentals_extra(raw, (stock_data or {}).get("currency"))
    except Exception:
        return _format_fundamentals_extra({})


def _build_position_sizing_context(config_data: dict, db_rows) -> dict:
    base_currency = config_data.get("BASE_CURRENCY", "GBP")

    currencies = set()
    for row in db_rows:
        try:
            cur = row["currency"] if "currency" in row.keys() else None
        except Exception:
            cur = None
        if cur:
            currencies.add(cur)
    currencies.add(base_currency)
    fx_rates = {}
    for cur in currencies:
        try:
            rate = get_rate_to_base(cur, cache_only=True)
            if rate is not None and rate > 0:
                fx_rates[cur] = float(rate)
        except Exception:
            logger.warning("FX rate lookup failed for currency %s", cur, exc_info=True)
    fx_rates[base_currency] = 1.0

    return {
        "fx_rates":     fx_rates,
        "fx_status":    get_fx_cache_status(currencies),
        "base_currency": base_currency,
    }


def calculate_pnl(
    shares: float,
    buy_price_base: float,
    exchange_rate: float,
    current_price: float,
    price_in_pence: bool = False,
) -> Optional[dict]:
    if shares <= 0 or exchange_rate is None:
        return None
    bp_adj = buy_price_base * exchange_rate
    if price_in_pence:
        bp_adj *= 100
    current_value = shares * current_price
    cost_basis = shares * bp_adj
    pnl = current_value - cost_basis
    pnl_pct = (pnl / cost_basis) * 100 if cost_basis > 0 else 0
    return {
        "shares":        round(shares, 4),
        "buy_price":     round(bp_adj, 4),
        "current_value": round(current_value, 2),
        "pnl":           round(pnl, 2),
        "pnl_pct":       round(pnl_pct, 2),
    }


def get_portfolio_heat_row(scope: str = "all") -> Optional[dict]:
    """Latest Portfolio Heat Index row for `scope`, with its breakdown parsed from JSON; None while the only row comes from an earlier method."""
    conn = None
    try:
        conn = get_connection()
        row = conn.execute(
            "SELECT * FROM portfolio_heat_index WHERE scope = ? AND method_version = ?", (scope, HEAT_INDEX_METHOD_VERSION)
        ).fetchone()
        if not row:
            return None
        result = dict(row)
        result["breakdown"] = json.loads(result["breakdown_json"]) if result.get("breakdown_json") else []
        return result
    finally:
        if conn:
            conn.close()


def get_all_scope_heat_tier() -> Optional[str]:
    """The "all"-scope Portfolio Heat Index tier — drives the visual-only BUY-signal warning badge."""
    row = get_portfolio_heat_row("all")
    return row["tier"] if row else None


def quote_currency(ticker: str) -> Optional[str]:
    """The currency a page shows prices in, also from the Markets registry. Unknown is USD only for a ticker without a dot that is not an index, so a pence quote is never read as dollars."""
    from accounts.accounts_engine import native_currencies
    from db.database import get_ticker_registry_row, get_ticker_registry_row_by_future
    conn = None
    try:
        conn = get_connection()
        # The profile first: stock_signals can hold USD for a foreign index.
        row = conn.execute("SELECT currency FROM asset_profiles WHERE ticker = ?", (ticker,)).fetchone()
    finally:
        if conn:
            conn.close()
    known = (row and row["currency"]) or native_currencies([ticker]).get(ticker)
    if not known:
        known = (get_ticker_registry_row(ticker) or get_ticker_registry_row_by_future(ticker) or {}).get("currency")
    return known or (None if "." in ticker or ticker.startswith("^") else "USD")


def intraday_chart_revision(ticker: str, currency: str = "USD") -> str:
    safe_ticker = safe_ticker_filename(ticker)
    if not safe_ticker:
        return ""
    parts = [currency or "", load_config().get("USER_TIMEZONE", "")]
    for root, filename in ((HISTORICAL_DIR, f"{safe_ticker}.parquet"),
                           (INTRADAY_DIR, f"{safe_ticker}_intraday.parquet")):
        path = (root / filename).resolve()
        if not path.is_relative_to(root.resolve()):
            return ""
        try:
            stat = path.stat()
            parts.append(f"{stat.st_mtime_ns}:{stat.st_size}")
        except FileNotFoundError:
            parts.append("missing")
    return hashlib.sha256("|".join(parts).encode()).hexdigest()
