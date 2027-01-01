"""Pure fundamental-metric helpers; no I/O, no DB — imported by both quant/quant_signals.py and universe/universe_fundamentals_engine.py."""
import logging
import math
import threading
from datetime import date, datetime
from typing import Callable, Optional, Tuple

try:
    import pandas as pd
    _PANDAS_AVAILABLE = True
except ImportError:
    _PANDAS_AVAILABLE = False

from constants import PRICE_TO_BOOK_MISMATCH_FACTOR
from utils import upcoming_iso_date

logger = logging.getLogger(__name__)

FINANCIAL_SECTOR = "Financial Services"
_CAPITAL_HEAVY_SECTORS = ("Real Estate", "Utilities")
# The cash flow statement that data_sources.trailing_cash_flow adds to a `.info` dump.
TRAILING_CASH_FLOW_KEY = "trailingCashFlowStatement"


def dividend_yield_fraction(info: dict) -> Optional[float]:
    """Yahoo's `dividendYield` is a percent (2.21 = 2.21%) for every listing; stored as a fraction."""
    raw = info.get('dividendYield')
    return raw / 100.0 if raw is not None else None


def fund_expense_ratio_fraction(info: dict) -> Optional[float]:
    """A fund's yearly fee: Yahoo's `netExpenseRatio` is a percent (0.08 = 0.08%); stored as a fraction."""
    raw = info.get('netExpenseRatio')
    return raw / 100.0 if raw is not None else None


# Upper bounds of Yahoo's recommendationKey on the 1 (strong buy) to 5 (sell) analyst mean.
_RATING_BANDS = ((1.5, "STRONG_BUY"), (2.5, "BUY"), (3.5, "HOLD"), (4.5, "UNDERPERFORM"))


def analyst_rating_from_mean(mean: Optional[float]) -> Optional[str]:
    """The analyst_rating Yahoo would give for a mean recommendation on its 1-5 scale."""
    if mean is None or not 1 <= mean <= 5:
        return None
    return next((rating for bound, rating in _RATING_BANDS if mean <= bound), "SELL")


def earnings_surprise(actual: Optional[float], estimate: Optional[float]) -> Optional[float]:
    """Actual vs estimate as a fraction of the estimate's size (0.05 = beat by 5%); None without both or with a zero estimate."""
    if actual is None or estimate is None or estimate == 0:
        return None
    return (actual - estimate) / abs(estimate)


# Sector, country and industry names other sources print differently from the Yahoo names stored in stock_signals and asset_profiles.
_YAHOO_SECTOR_NAMES = {"Financial": "Financial Services"}
_YAHOO_COUNTRY_NAMES = {
    "USA": "United States",
    "US": "United States", "GB": "United Kingdom", "CA": "Canada", "CN": "China", "IL": "Israel", "SG": "Singapore", "HK": "Hong Kong",
    "JP": "Japan", "IE": "Ireland", "CH": "Switzerland", "DE": "Germany", "BM": "Bermuda", "AU": "Australia", "BR": "Brazil",
    "NL": "Netherlands", "GR": "Greece", "FR": "France", "MX": "Mexico", "GG": "Guernsey", "JE": "Jersey", "ZA": "South Africa",
    "IT": "Italy", "KY": "Cayman Islands", "KR": "South Korea", "AR": "Argentina", "TW": "Taiwan", "LU": "Luxembourg",
    "VG": "British Virgin Islands", "ES": "Spain", "MY": "Malaysia", "IM": "Isle of Man", "IN": "India", "CY": "Cyprus", "DK": "Denmark",
    "AE": "United Arab Emirates", "SE": "Sweden", "CL": "Chile", "FI": "Finland", "BE": "Belgium", "PE": "Peru", "MC": "Monaco",
    "CO": "Colombia", "UY": "Uruguay", "TR": "Turkey", "NO": "Norway", "ID": "Indonesia", "VN": "Vietnam", "PT": "Portugal", "PL": "Poland",
    "PH": "Philippines", "PA": "Panama", "MO": "Macau", "LT": "Lithuania", "KZ": "Kazakhstan", "GI": "Gibraltar", "ZM": "Zambia",
    "LK": "Sri Lanka", "NG": "Nigeria", "NZ": "New Zealand", "MZ": "Mozambique", "LR": "Liberia", "JO": "Jordan", "HU": "Hungary",
    "GE": "Georgia", "BS": "Bahamas", "AZ": "Azerbaijan", "AT": "Austria", "TH": "Thailand", "CZ": "Czech Republic", "MT": "Malta",
    "IS": "Iceland", "EG": "Egypt", "KE": "Kenya", "PR": "Puerto Rico", "CR": "Costa Rica", "MU": "Mauritius", "MH": "Marshall Islands",
    "RO": "Romania", "EE": "Estonia", "LV": "Latvia", "SI": "Slovenia", "SK": "Slovakia", "UA": "Ukraine", "SA": "Saudi Arabia",
    "QA": "Qatar", "KW": "Kuwait", "BH": "Bahrain", "GH": "Ghana", "TZ": "Tanzania", "NA": "Namibia", "BW": "Botswana",
}
_YAHOO_INDUSTRY_NAMES = {
    "Auto - Manufacturers": "Auto Manufacturers", "Construction Materials": "Building Materials", "Diversified Utilities": "Utilities - Diversified",
    "Financial - Conglomerates": "Financial Conglomerates", "Industrial - Machinery": "Specialty Industrial Machinery",
    "Media & Entertainment": "Entertainment", "Other Precious Metals": "Other Precious Metals & Mining",
    "Real Estate - Services": "Real Estate Services", "Telecommunications Services": "Telecom Services",
}


def debt_to_equity_percent_scale(ratio: Optional[float]) -> Optional[float]:
    """A debt/equity ratio (0.843) on the Yahoo percent scale stock_signals.debt_to_equity stores (84.3)."""
    return ratio * 100.0 if ratio is not None else None


def yahoo_sector_name(sector: Optional[str]) -> Optional[str]:
    return _YAHOO_SECTOR_NAMES.get(sector, sector) if sector else None


def yahoo_country_name(country: Optional[str]) -> Optional[str]:
    """Yahoo's name for a country another source names or gives as an ISO code; an unknown code is None."""
    if not country:
        return None
    return _YAHOO_COUNTRY_NAMES.get(country, None if len(country) == 2 else country)


def yahoo_industry_name(industry: Optional[str]) -> Optional[str]:
    if not industry:
        return None
    if industry.startswith("Asset Management - "):
        return "Asset Management"
    return _YAHOO_INDUSTRY_NAMES.get(industry, industry)


_price_to_book_replacements: list = []
_replacements_lock = threading.Lock()


def _positive(value) -> bool:
    return isinstance(value, (int, float)) and math.isfinite(value) and value > 0


def _share_class_safe_price_to_book(info: dict, ticker: Optional[str]):
    """Yahoo's priceToBook, or trailing P/E x ROE when the two differ by more than PRICE_TO_BOOK_MISMATCH_FACTOR (book value per Class A share against a Class B price)."""
    price_to_book = info.get('priceToBook')
    trailing_pe = info.get('trailingPE')
    roe = info.get('returnOnEquity')
    if not (_positive(price_to_book) and _positive(trailing_pe) and _positive(roe)):
        return price_to_book
    rebuilt = trailing_pe * roe
    if max(price_to_book / rebuilt, rebuilt / price_to_book) <= PRICE_TO_BOOK_MISMATCH_FACTOR:
        return price_to_book
    with _replacements_lock:
        _price_to_book_replacements.append(ticker or info.get('symbol') or '?')
    return rebuilt


def log_price_to_book_replacements() -> None:
    """Writes one INFO line for the price_to_book values rebuilt since the last call, then resets the tally."""
    with _replacements_lock:
        tickers = list(_price_to_book_replacements)
        _price_to_book_replacements.clear()
    if tickers:
        logger.info("price_to_book rebuilt as trailing P/E x ROE for %d ticker(s) (share-class mismatch): %s",
                    len(tickers), ", ".join(tickers[:5]))


def currency_safe_price_ratios(info: dict, quote_currency: Optional[str], ticker: Optional[str] = None) -> tuple:
    """(price_to_book, price_to_sales); when financialCurrency differs from the quote currency Yahoo mixes the two, so both are rebuilt from the currency-free identities P/B = P/E x ROE and P/S = P/E x profit margin (None when an input is missing or not positive); otherwise price_to_book is rebuilt only on a share-class mismatch."""
    from utils import normalize_currency_bucket

    price_to_sales = info.get('priceToSalesTrailing12Months')
    financial_currency = info.get('financialCurrency')
    if not financial_currency or not quote_currency or \
            normalize_currency_bucket(financial_currency) == normalize_currency_bucket(quote_currency):
        return _share_class_safe_price_to_book(info, ticker), price_to_sales

    trailing_pe = info.get('trailingPE')
    roe = info.get('returnOnEquity')
    margin = info.get('profitMargins')
    price_to_book = trailing_pe * roe if _positive(trailing_pe) and _positive(roe) else None
    price_to_sales = trailing_pe * margin if _positive(trailing_pe) and _positive(margin) else None
    return price_to_book, price_to_sales


# Yahoo's earningsGrowth is one quarter's YoY change; above this it is a rebound off a depressed base, not the sustained growth Lynch's PEG divides by.
PEG_MAX_EARNINGS_GROWTH = 1.0


def calculate_peter_lynch_peg(
    forward_pe: Optional[float],
    trailing_pe: Optional[float],
    earnings_growth: Optional[float],
    dividend_yield: Optional[float],
) -> Optional[float]:
    """Lynch yield-adjusted PEG; growth/yield accepted as yfinance decimals (0.20 = 20%, scaled ×100 internally); forward PE preferred over trailing."""
    pe_for_lynch: Optional[float] = (
        forward_pe if (forward_pe is not None and forward_pe > 0) else trailing_pe
    )

    if pe_for_lynch is None or pe_for_lynch <= 0:
        return None
    if earnings_growth is None or earnings_growth <= 0 or earnings_growth > PEG_MAX_EARNINGS_GROWTH:
        return None

    eg_scaled: float = earnings_growth * 100.0

    div_yield_val: float = dividend_yield if dividend_yield is not None else 0.0
    div_yield_scaled: float = div_yield_val * 100.0

    total_growth_yield: float = eg_scaled + div_yield_scaled
    if total_growth_yield <= 0:
        return None

    return pe_for_lynch / total_growth_yield


# A 52/53-week fiscal year ends a few days off the calendar date another source lists.
_REVENUE_BACKUP_MATCH_DAYS = 14


def _finite(value) -> Optional[float]:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) or math.isinf(f) else f


def with_total_revenue(financials: dict, backup: Optional[Callable[[], dict]] = None) -> dict:
    """A stored Yahoo income statement ({period: {line: value}}) with Total Revenue filled in each year Yahoo omits it: Gross Profit + Cost Of Revenue, else Operating Revenue (both matched Yahoo's own Total Revenue within 0.1%; Operating Revenue alone differs for some companies, so the sum comes first), else the revenue `backup()` gives ({period end: value}, read only when needed) for a fiscal year ending within _REVENUE_BACKUP_MATCH_DAYS."""
    backup_dates = None
    filled = {}
    for period, items in financials.items():
        items = dict(items or {})
        if _finite(items.get("Total Revenue")) is None:
            gross, cost = _finite(items.get("Gross Profit")), _finite(items.get("Cost Of Revenue"))
            rebuilt = gross + cost if gross is not None and cost is not None else _finite(items.get("Operating Revenue"))
            if rebuilt is None and backup is not None:
                if backup_dates is None:
                    backup_dates = {date.fromisoformat(str(k)[:10]): v for k, v in backup().items() if _finite(v) is not None}
                end = date.fromisoformat(str(period)[:10])
                near = [v for d, v in backup_dates.items() if abs((d - end).days) <= _REVENUE_BACKUP_MATCH_DAYS]
                rebuilt = float(near[0]) if len(near) == 1 else None
            if rebuilt is not None:
                items["Total Revenue"] = rebuilt
        filled[period] = items
    return filled


def _fs(df, key: str, col: int = 0) -> Optional[float]:
    """Extract a single float from a yfinance annual statement DataFrame (rows=metrics, cols=dates)."""
    if df is None or not _PANDAS_AVAILABLE:
        return None
    try:
        if df.empty or key not in df.index or col >= len(df.columns):
            return None
        v = df.iloc[df.index.get_loc(key), col]
        f = float(v)
        return None if (math.isnan(f) or math.isinf(f)) else f
    except (TypeError, ValueError, KeyError):
        return None


def align_fiscal_years(bs, fin, cf) -> tuple:
    """The three statements cut to the fiscal years all of them report: Yahoo can publish a new income statement weeks before the balance sheet, and the scores pair columns by position. A prior column not about a year older is dropped, so a gap is never scored as year on year."""
    filled = [df for df in (bs, fin, cf) if not df.empty]
    if not filled:
        return bs, fin, cf
    common = sorted(set.intersection(*(set(df.columns) for df in filled)), reverse=True)
    if len(common) > 1 and not _FISCAL_YEAR_MIN_DAYS <= (common[0] - common[1]).days <= _FISCAL_YEAR_MAX_DAYS:
        common = common[:1]
    return tuple(df if df.empty else df[common] for df in (bs, fin, cf))


def _same_line_both_years(df, *lines: str) -> tuple:
    """(newest, prior) of the first line reported in both years: switching line between years compares two different things."""
    for line in lines:
        newest, prior = _fs(df, line), _fs(df, line, 1)
        if newest is not None and prior is not None:
            return newest, prior
    return None, None


def calculate_piotroski_f_score(bs, fin, cf) -> Optional[Tuple[int, int]]:
    """Piotroski F-Score as (criteria passed, criteria computed of 9) from annual financial statements (rows=metrics, cols=dates newest-first).
    Returns None when fewer than 5 of the 9 criteria can be evaluated."""
    if not _PANDAS_AVAILABLE or bs is None or fin is None or cf is None:
        return None
    if bs.empty or fin.empty or cf.empty:
        return None

    has_prior = len(bs.columns) >= 2 and len(fin.columns) >= 2 and len(cf.columns) >= 2

    ta_t    = _fs(bs, 'Total Assets')
    ta_p    = _fs(bs, 'Total Assets', 1)   if has_prior else None
    ni_t    = _fs(fin, 'Net Income')
    ni_p    = _fs(fin, 'Net Income', 1)    if has_prior else None
    ocf_t   = _fs(cf,  'Operating Cash Flow')
    rev_t   = _fs(fin, 'Total Revenue')
    rev_p   = _fs(fin, 'Total Revenue', 1) if has_prior else None
    gp_t    = _fs(fin, 'Gross Profit')
    gp_p    = _fs(fin, 'Gross Profit', 1)  if has_prior else None
    ltd_t   = _fs(bs, 'Long Term Debt')
    ltd_p   = _fs(bs, 'Long Term Debt', 1) if has_prior else None
    ca_t    = _fs(bs, 'Current Assets')
    ca_p    = _fs(bs, 'Current Assets', 1)  if has_prior else None
    cl_t    = _fs(bs, 'Current Liabilities')
    cl_p    = _fs(bs, 'Current Liabilities', 1) if has_prior else None
    sh_t, sh_p = _same_line_both_years(bs, 'Ordinary Shares Number', 'Share Issued')

    score = 0
    available = 0

    if ta_t and ta_t > 0 and ni_t is not None:
        available += 1
        if (ni_t / ta_t) > 0:
            score += 1

    if ocf_t is not None:
        available += 1
        if ocf_t > 0:
            score += 1

    if ta_t and ta_t > 0 and ni_t is not None and ta_p and ta_p > 0 and ni_p is not None:
        available += 1
        if (ni_t / ta_t) > (ni_p / ta_p):
            score += 1

    if ta_t and ta_t > 0 and ocf_t is not None and ni_t is not None:
        available += 1
        if (ocf_t / ta_t) > (ni_t / ta_t):
            score += 1

    if ta_t and ta_t > 0 and ltd_t is not None and ta_p and ta_p > 0 and ltd_p is not None:
        available += 1
        if (ltd_t / ta_t) < (ltd_p / ta_p):
            score += 1

    if ca_t and cl_t and cl_t > 0 and ca_p is not None and cl_p and cl_p > 0:
        available += 1
        if (ca_t / cl_t) > (ca_p / cl_p):
            score += 1

    if sh_t is not None and sh_p is not None:
        available += 1
        if sh_t <= sh_p * 1.01:
            score += 1

    if rev_t and rev_t > 0 and gp_t is not None and rev_p and rev_p > 0 and gp_p is not None:
        available += 1
        if (gp_t / rev_t) > (gp_p / rev_p):
            score += 1

    if ta_t and ta_t > 0 and rev_t is not None and ta_p and ta_p > 0 and rev_p is not None:
        available += 1
        if (rev_t / ta_t) > (rev_p / ta_p):
            score += 1

    return (score, available) if available >= 5 else None


ALTMAN_Z_SAFE = 2.6
ALTMAN_Z_DISTRESS = 1.1
BENEISH_M_FLAG = -1.78  # the cut-off published for the 8-variable coefficients
PIOTROSKI, ALTMAN, BENEISH = "piotroski", "altman", "beneish"
FORENSIC_MODELS = (PIOTROSKI, ALTMAN, BENEISH)
_FISCAL_YEAR_MIN_DAYS, _FISCAL_YEAR_MAX_DAYS = 300, 430

# Yahoo industries whose balance sheets the three models were not built for; exchanges and data providers stay scored.
_FINANCIAL_INDUSTRY_PREFIXES = ("banks", "insurance", "asset management", "capital markets", "credit services", "mortgage finance", "financial conglomerates", "shell companies")
# Yahoo files payment networks under Credit Services with the lenders.
_PAYMENT_NETWORKS = {"MA", "V", "PYPL", "WU"}
# Clearing margin, settlement or client money sits on both sides of these balance sheets, which swamps the asset ratios of Altman and Beneish.
_CLIENT_MONEY_COMPANIES = {
    "LSEG.L", "ICE", "CME", "NDAQ", "CBOE", "DB1.DE", "DBOEY", "ENX.PA", "COIN", "PYPL", "WU", "WISE.L", "ADP", "PAYX",
}
# Stored beside all three models when the company's kind is not known well enough to judge it.
INDUSTRY_UNKNOWN = "industry_unknown"
# London-listed investment companies Yahoo can file under the sector they invest in.
_INVESTMENT_COMPANIES = {
    "3IN.L", "BSIF.L", "DORE.L", "FSFL.L", "GRID.L", "GSF.L", "HICL.L", "INPP.L", "NESF.L", "ORIT.L", "SEIT.L", "SEQI.L", "TRIG.L", "UKW.L",
}


def unsuited_forensic_models(ticker: str, sector: Optional[str], industry: Optional[str]) -> tuple:
    """The forensic models whose score says nothing about this company: all three for lenders, insurers, brokers, asset managers and investment companies, Altman and Beneish for companies holding client money, Beneish for property companies. A company that could be a lender, because its industry is missing, gets all three plus INDUSTRY_UNKNOWN."""
    if ticker in _INVESTMENT_COMPANIES:
        return FORENSIC_MODELS
    if ticker not in _PAYMENT_NETWORKS and (industry or "").lower().startswith(_FINANCIAL_INDUSTRY_PREFIXES):
        return FORENSIC_MODELS
    if ticker in _CLIENT_MONEY_COMPANIES:
        return (ALTMAN, BENEISH)
    if ticker not in _PAYMENT_NETWORKS and not industry and (not sector or sector.lower().startswith("financial")):
        return (*FORENSIC_MODELS, INDUSTRY_UNKNOWN)
    if (sector or "").lower() == "real estate":
        return (BENEISH,)
    return ()


def forensic_flags(piotroski: Optional[int], piotroski_checks: Optional[int], altman: Optional[float], beneish: Optional[float], unsuited: tuple = ()) -> tuple:
    """The models that flag the company. Piotroski is judged on the share of computed criteria passed (under 4 in 9), so missing data is not a failed check."""
    flagged = {
        PIOTROSKI: piotroski is not None and bool(piotroski_checks) and 9 * piotroski < 4 * piotroski_checks,
        ALTMAN: altman is not None and altman < ALTMAN_Z_DISTRESS,
        BENEISH: beneish is not None and beneish > BENEISH_M_FLAG,
    }
    return tuple(model for model in FORENSIC_MODELS if flagged[model] and model not in unsuited)


def calculate_altman_z_score(info: dict, bs, fin) -> Optional[float]:
    """Altman Z' (non-manufacturer, 4-variable): 6.56*X1 + 3.26*X2 + 6.72*X3 + 1.05*X4.
    Zones: >2.6 safe, 1.1–2.6 grey, <1.1 distress. Returns None if key inputs are absent."""
    if not _PANDAS_AVAILABLE or bs is None or fin is None:
        return None
    if bs.empty or fin.empty:
        return None

    ta = _fs(bs, 'Total Assets')
    if not ta or ta <= 0:
        return None

    wc = _fs(bs, 'Working Capital')
    if wc is None:
        ca = _fs(bs, 'Current Assets')
        cl = _fs(bs, 'Current Liabilities')
        wc = (ca - cl) if (ca is not None and cl is not None) else None

    retained  = _fs(bs, 'Retained Earnings')
    ebit      = _fs(fin, 'EBIT') or _fs(fin, 'Operating Income')
    equity_bv = _fs(bs, 'Common Stock Equity') or _fs(bs, 'Stockholders Equity')
    total_liab = _fs(bs, 'Total Liabilities Net Minority Interest')
    revenue   = _fs(fin, 'Total Revenue')
    market_cap = info.get('marketCap') if isinstance(info, dict) else None

    if wc is None or ebit is None or revenue is None:
        return None

    x1 = wc / ta
    x2 = (retained / ta) if retained is not None else 0.0
    x3 = ebit / ta

    if equity_bv is not None and total_liab and total_liab > 0:
        x4 = equity_bv / total_liab
    elif market_cap and total_liab and total_liab > 0:
        x4 = market_cap / total_liab
    else:
        return None

    return round(6.56 * x1 + 3.26 * x2 + 6.72 * x3 + 1.05 * x4, 2)


def calculate_beneish_m_score(bs, fin, cf) -> Optional[float]:
    """8-variable Beneish M-Score for earnings manipulation detection. Requires 2 annual periods.
    M > BENEISH_M_FLAG signals possible manipulation. Returns None when fewer than 4 variables can be computed."""
    if not _PANDAS_AVAILABLE or bs is None or fin is None or cf is None:
        return None
    if bs.empty or fin.empty or cf.empty:
        return None
    if len(bs.columns) < 2 or len(fin.columns) < 2:
        return None

    rev_t   = _fs(fin, 'Total Revenue')
    rev_p   = _fs(fin, 'Total Revenue', 1)
    ta_t    = _fs(bs, 'Total Assets')
    ta_p    = _fs(bs, 'Total Assets', 1)

    if not all([rev_t, rev_p, ta_t, ta_p]) or rev_p <= 0 or ta_p <= 0:
        return None

    ar_t, ar_p = _same_line_both_years(bs, 'Receivables', 'Accounts Receivable')
    gp_t    = _fs(fin, 'Gross Profit')
    gp_p    = _fs(fin, 'Gross Profit', 1)
    ca_t    = _fs(bs, 'Current Assets')
    ca_p    = _fs(bs, 'Current Assets', 1)
    ppe_t   = _fs(bs, 'Net PPE')
    ppe_p   = _fs(bs, 'Net PPE', 1)
    dep_t, dep_p = _same_line_both_years(cf, 'Depreciation And Amortization', 'Depreciation Amortization Depletion')
    sga_t   = _fs(fin, 'Selling General And Administration')
    sga_p   = _fs(fin, 'Selling General And Administration', 1)
    tl_t    = _fs(bs, 'Total Liabilities Net Minority Interest')
    tl_p    = _fs(bs, 'Total Liabilities Net Minority Interest', 1)
    ni_t    = _fs(fin, 'Net Income')
    ocf_t   = _fs(cf, 'Operating Cash Flow')

    computed = 0
    total = 0.0

    if ar_t is not None and ar_p is not None and rev_p > 0:
        dsri = (ar_t / rev_t) / (ar_p / rev_p) if (ar_p / rev_p) > 0 else 1.0
        total += 0.920 * dsri
        computed += 1
    else:
        total += 0.920

    if gp_t is not None and gp_p is not None and rev_t > 0 and rev_p > 0:
        gmi = (gp_p / rev_p) / (gp_t / rev_t) if (gp_t / rev_t) > 0 else 1.0
        total += 0.528 * gmi
        computed += 1
    else:
        total += 0.528

    if ca_t is not None and ppe_t is not None and ca_p is not None and ppe_p is not None and ta_t > 0 and ta_p > 0:
        aqi_t   = 1.0 - (ca_t + ppe_t) / ta_t
        aqi_p   = 1.0 - (ca_p + ppe_p) / ta_p
        total += 0.404 * (aqi_t / aqi_p if aqi_p != 0 else 1.0)
        computed += 1
    else:
        total += 0.404

    sgi = rev_t / rev_p
    total += 0.892 * sgi
    computed += 1

    if dep_t is not None and dep_p is not None and ppe_t is not None and ppe_p is not None:
        dep_rate_t = abs(dep_t) / (abs(dep_t) + ppe_t) if (abs(dep_t) + ppe_t) > 0 else 0.0
        dep_rate_p = abs(dep_p) / (abs(dep_p) + ppe_p) if (abs(dep_p) + ppe_p) > 0 else 0.0
        total += 0.115 * (dep_rate_p / dep_rate_t if dep_rate_t > 0 else 1.0)
        computed += 1
    else:
        total += 0.115

    if sga_t is not None and sga_p is not None and rev_t > 0 and rev_p > 0:
        sgai_p = sga_p / rev_p
        total -= 0.172 * ((sga_t / rev_t) / sgai_p if sgai_p > 0 else 1.0)
        computed += 1
    else:
        total -= 0.172

    if tl_t is not None and tl_p is not None and ta_t > 0 and ta_p > 0:
        lvgi_p = tl_p / ta_p
        total -= 0.327 * ((tl_t / ta_t) / lvgi_p if lvgi_p > 0 else 1.0)
        computed += 1
    else:
        total -= 0.327

    if ni_t is not None and ocf_t is not None and ta_t > 0:
        total += 4.679 * ((ni_t - ocf_t) / ta_t)
        computed += 1

    if computed < 4:
        return None

    return round(-4.840 + total, 3)


def compute_quality_grade(row: dict) -> Optional[str]:
    """A/B/C/D grade from ROE, debt/equity, P/E or Peter Lynch PEG: D=loss-making or over-leveraged, A=high-quality compounder.

    None for ETFs and mutual funds (they have no ROE or leverage) and when all four inputs are missing.

    roe is a Yahoo-style fraction (0.15 = 15%); debt_to_equity is Yahoo's own percentage-like
    scale (debtToEquity≈30 means 30% D/E, per universe/universe_fundamentals_engine.py) — these must match
    the units actually stored in stock_signals, not an arbitrary ratio/percentage of the caller's choosing.
    """
    roe  = row.get('roe')
    debt = row.get('debt_to_equity')
    pe   = row.get('trailing_pe')
    peg  = row.get('peter_lynch_peg')

    if row.get('quote_type') in ('ETF', 'MUTUALFUND') or (roe is None and debt is None and pe is None and peg is None):
        return None

    if (roe is not None and roe < 0) or (debt is not None and debt > 200):
        return 'D'

    a_roe  = roe is not None and roe > 0.15
    a_debt = debt is None or debt < 50
    a_val  = (pe is not None and pe < 25) or (peg is not None and 0 < peg <= GARP_MAX_PEG)
    if a_roe and a_debt and a_val:
        return 'A'

    b_roe  = roe is not None and roe > 0.10
    b_debt = debt is None or debt < 100
    b_val  = pe is None or pe < 35
    if b_roe and b_debt and b_val:
        return 'B'

    return 'C'


def get_earnings_days(row: dict, target_date: str) -> Optional[int]:
    """Returns days until next earnings, or None if unknown or already passed."""
    raw = row.get('next_earnings_date')
    if not raw:
        return None
    try:
        earnings_dt = datetime.strptime(raw[:10], '%Y-%m-%d').date()
        today_dt = datetime.strptime(target_date, '%Y-%m-%d').date()
        delta = (earnings_dt - today_dt).days
        return delta if delta >= 0 else None
    except (ValueError, TypeError):
        return None


def get_instrument_type(asset_class: str, asset_sub_class: str) -> str:
    sub = (asset_sub_class or "").upper()
    cls = (asset_class or "").upper()
    if sub == "ETF" or cls == "ETF":
        return "ETF"
    if cls == "EQUITY" or sub == "STOCK":
        return "Equity"
    if cls == "COMMODITY" or sub == "COMMODITY":
        return "Commodity"
    if cls == "FIXED_INCOME":
        return "Fixed Income"
    if cls == "CASH":
        return "Cash & Equivalents"
    if cls == "MUTUALFUND":
        return "Mutual Fund"
    if cls:
        return cls.title()
    return "Other"


# Single source of truth for the report-screen thresholds below — reports/reports_engine.py's five
# SQL WHERE clauses bind to these same constants instead of duplicating the literal values.
QUALITY_COMPOUNDER_MIN_ROE = 0.15
QUALITY_COMPOUNDER_MAX_DEBT_TO_EQUITY = 100
QUALITY_COMPOUNDER_MIN_MARGIN = 0.10
QUALITY_COMPOUNDER_MIN_GROWTH = 0.05
QUALITY_COMPOUNDER_MIN_CURRENT_RATIO = 1.5
QUALITY_COMPOUNDER_MIN_SCORE = 60
QUALITY_COMPOUNDER_MIN_PE = 10
QUALITY_COMPOUNDER_MAX_PE = 35

QUALITY_ON_SALE_MAX_PRICE_VS_52W_LOW = 1.15
QUALITY_ON_SALE_MIN_ROE = 0.10
QUALITY_ON_SALE_MAX_DEBT_TO_EQUITY = 150
QUALITY_ON_SALE_MIN_MARGIN = 0.05
QUALITY_ON_SALE_MAX_PE = 25
QUALITY_ON_SALE_MIN_SCORE = 50

GARP_MAX_PEG = 1.0
GARP_MIN_GROWTH = 0.15
GARP_MIN_ROE = 0.10
GARP_MIN_FORWARD_PE = 10
GARP_MAX_FORWARD_PE = 40
GARP_MIN_MARKET_CAP = 500_000_000

MEAN_REVERSION_DEFAULT_MAX_RSI = 30.0

DIVIDEND_HARVEST_DEFAULT_MIN_YIELD = 0.02
DIVIDEND_HARVEST_DEFAULT_MIN_SCORE = 50


def _scored_since(row: dict, fresh_since: str) -> bool:
    return (row.get('last_updated') or '') >= fresh_since


def is_quality_compounder(row: dict, fresh_since: str) -> bool:
    """Mirrors reports.reports_engine.get_quality_compounders()'s WHERE clause via the shared constants above; fresh_since is db.helpers.report_quant_fresh_since()."""
    roe, debt, margin, growth, current_ratio, pe, score = (
        row.get('roe'), row.get('debt_to_equity'), row.get('profit_margin'),
        row.get('revenue_growth'), row.get('current_ratio'), row.get('trailing_pe'), row.get('composite_score'),
    )
    if None in (roe, debt, margin, growth, current_ratio, pe, score) or not _scored_since(row, fresh_since):
        return False
    return (
        roe > QUALITY_COMPOUNDER_MIN_ROE and debt < QUALITY_COMPOUNDER_MAX_DEBT_TO_EQUITY
        and margin > QUALITY_COMPOUNDER_MIN_MARGIN and growth > QUALITY_COMPOUNDER_MIN_GROWTH
        and current_ratio > QUALITY_COMPOUNDER_MIN_CURRENT_RATIO and score >= QUALITY_COMPOUNDER_MIN_SCORE
        and QUALITY_COMPOUNDER_MIN_PE <= pe <= QUALITY_COMPOUNDER_MAX_PE
    )


def is_quality_on_sale(row: dict) -> bool:
    """Mirrors reports.reports_engine.get_quality_on_sale()'s WHERE clause via the shared constants above."""
    close, low_52w, roe, debt, margin, pe, score = (
        row.get('close_price'), row.get('fifty_two_week_low'), row.get('roe'),
        row.get('debt_to_equity'), row.get('profit_margin'), row.get('trailing_pe'), row.get('composite_score'),
    )
    if None in (close, low_52w, roe, margin, pe, score) or low_52w <= 0:
        return False
    if debt is not None and debt >= QUALITY_ON_SALE_MAX_DEBT_TO_EQUITY:
        return False
    return (
        close <= low_52w * QUALITY_ON_SALE_MAX_PRICE_VS_52W_LOW and roe > QUALITY_ON_SALE_MIN_ROE
        and margin > QUALITY_ON_SALE_MIN_MARGIN and 0 < pe < QUALITY_ON_SALE_MAX_PE and score >= QUALITY_ON_SALE_MIN_SCORE
    )


def is_garp_tenbagger(row: dict, market_cap: Optional[float], fresh_since: str) -> bool:
    """Mirrors reports.reports_engine.get_garp_tenbaggers()'s WHERE clause via the shared constants above, minus its
    market_universe.is_index=1 restriction (a user's Watchlist pick needn't be an index member for this to be a useful tag); fresh_since is db.helpers.report_quant_fresh_since()."""
    peg, growth, roe, fwd_pe = row.get('peter_lynch_peg'), row.get('revenue_growth'), row.get('roe'), row.get('forward_pe')
    if None in (peg, growth, roe, fwd_pe) or not market_cap or not _scored_since(row, fresh_since):
        return False
    return (
        0 < peg <= GARP_MAX_PEG and growth > GARP_MIN_GROWTH and roe > GARP_MIN_ROE
        and GARP_MIN_FORWARD_PE <= fwd_pe <= GARP_MAX_FORWARD_PE and market_cap > GARP_MIN_MARKET_CAP
    )


def is_mean_reversion_setup(row: dict, max_rsi: float = MEAN_REVERSION_DEFAULT_MAX_RSI) -> bool:
    """Mirrors reports.reports_engine.get_mean_reversion_setups()'s WHERE clause via the shared constant above; the report's liquidity floor is applied by the caller via db.helpers.report_liquid_tickers."""
    close, sma_200, rsi = row.get('close_price'), row.get('sma_200'), row.get('rsi_14')
    if None in (close, sma_200, rsi):
        return False
    return close > sma_200 and rsi <= max_rsi


def is_dividend_harvest_candidate(
    row: dict,
    min_yield: float = DIVIDEND_HARVEST_DEFAULT_MIN_YIELD,
    min_score: int = DIVIDEND_HARVEST_DEFAULT_MIN_SCORE,
) -> bool:
    """Mirrors reports.reports_engine.get_dividend_harvest_setups()'s filter (upcoming ex-dividend date included) via the shared constants above."""
    yield_, score = row.get('dividend_yield'), row.get('composite_score')
    if None in (yield_, score, row.get('close_price')) or upcoming_iso_date(row.get('ex_dividend_date')) is None:
        return False
    return yield_ >= min_yield and score >= min_score


# Reverse DCF: equity-based, because operating cash flow is counted after interest, so free cash flow is
# priced against market cap at the cost of equity rather than against EV at a WACC.
REVERSE_DCF_YEARS = 10
REVERSE_DCF_TERMINAL_GROWTH = 0.025
REVERSE_DCF_EQUITY_RISK_PREMIUM = 0.05
REVERSE_DCF_BETA_MIN, REVERSE_DCF_BETA_MAX = 0.6, 2.0
REVERSE_DCF_DISCOUNT_MIN, REVERSE_DCF_DISCOUNT_MAX = 0.065, 0.15
REVERSE_DCF_MIN_SPREAD = 0.01
REVERSE_DCF_GROWTH_LOW, REVERSE_DCF_GROWTH_HIGH = -0.50, 1.50
REVERSE_DCF_MIN_STATEMENT_PERIODS = 3
REVERSE_DCF_NORMALISED_PERIODS = 3
REVERSE_DCF_LUMPY_BAND = 0.5
REVERSE_DCF_MIN_SECTOR_PEERS = 5
REVERSE_DCF_SENSITIVITY_DISCOUNT_STEP = 0.01
REVERSE_DCF_SENSITIVITY_TERMINAL_STEP = 0.005

VERDICT_DECLINE = "Priced for Decline"
VERDICT_LOW_HURDLE = "Low Hurdle"
VERDICT_REASONABLE = "Reasonable"
VERDICT_STRETCHED = "Stretched"
VERDICT_PERFECTION = "Priced for Perfection"
REVERSE_DCF_VERDICTS = (VERDICT_DECLINE, VERDICT_LOW_HURDLE, VERDICT_REASONABLE, VERDICT_STRETCHED, VERDICT_PERFECTION)
VERDICT_PERFECTION_GROWTH, VERDICT_PERFECTION_GAP = 0.25, 0.10
VERDICT_STRETCHED_GROWTH, VERDICT_STRETCHED_GAP = 0.18, 0.05
VERDICT_LOW_HURDLE_GAP = -0.03

LONG_TERM_MIN_YEARS = 7
LONG_TERM_AVERAGED_YEARS = 3
LONG_TERM_SOURCE_TOLERANCE = 0.10

READING_DECLINE = "Shrinking cash flow already priced in"
READING_BOTH = "Achievable on both"
READING_RECOVERY = "Needs a recovery"
READING_SURGE = "Needs the recent surge to last"
READING_NEITHER = "Demanding on both"
REVERSE_DCF_READINGS = (READING_DECLINE, READING_BOTH, READING_RECOVERY, READING_SURGE, READING_NEITHER)


def reverse_dcf_discount_rate(risk_free: Optional[float], beta: Optional[float]) -> Optional[float]:
    """CAPM cost of equity with beta and the result clamped, so one odd Yahoo beta cannot imply an absurd hurdle."""
    if risk_free is None or beta is None:
        return None
    clamped_beta = min(max(beta, REVERSE_DCF_BETA_MIN), REVERSE_DCF_BETA_MAX)
    return min(max(risk_free + clamped_beta * REVERSE_DCF_EQUITY_RISK_PREMIUM, REVERSE_DCF_DISCOUNT_MIN), REVERSE_DCF_DISCOUNT_MAX)


def reverse_dcf_spread_ok(discount_rate: float, terminal_growth: float) -> bool:
    return terminal_growth < discount_rate - REVERSE_DCF_MIN_SPREAD


def _present_value(flows: list, discount_rate: float, terminal_growth: float) -> float:
    pv = sum(flow / (1 + discount_rate) ** (t - 0.5) for t, flow in enumerate(flows, start=1))
    terminal = flows[-1] * (1 + terminal_growth) / (discount_rate - terminal_growth)
    return pv + terminal / (1 + discount_rate) ** len(flows)


def reverse_dcf_value(fcf_base: float, growth: float, discount_rate: float, terminal_growth: float,
                      years: int = REVERSE_DCF_YEARS) -> float:
    """Two-stage equity value: mid-year discounted FCF for `years`, then a Gordon terminal value at year end."""
    return _present_value([fcf_base * (1 + growth) ** t for t in range(1, years + 1)], discount_rate, terminal_growth)


def revenue_dcf_value(revenue: float, current_margin: float, target_margin: float, growth: float,
                      discount_rate: float, terminal_growth: float, years: int = REVERSE_DCF_YEARS) -> float:
    """Same valuation with FCF = revenue x a margin ramping linearly from today's to the target by the final year."""
    flows = [
        revenue * (1 + growth) ** t * (current_margin + (target_margin - current_margin) * t / years)
        for t in range(1, years + 1)
    ]
    return _present_value(flows, discount_rate, terminal_growth)


def _solve_growth(value_at, market_cap: float) -> Optional[float]:
    from scipy.optimize import brentq

    low = value_at(REVERSE_DCF_GROWTH_LOW) - market_cap
    high = value_at(REVERSE_DCF_GROWTH_HIGH) - market_cap
    if low * high > 0:
        return None
    return float(brentq(lambda g: value_at(g) - market_cap, REVERSE_DCF_GROWTH_LOW, REVERSE_DCF_GROWTH_HIGH, xtol=1e-10))


def solve_implied_growth(market_cap: float, fcf_base: float, discount_rate: float,
                         terminal_growth: float) -> Optional[float]:
    """Annual FCF growth over the explicit years that makes the DCF equal today's market cap; None outside the growth bounds."""
    if market_cap <= 0 or fcf_base <= 0 or not reverse_dcf_spread_ok(discount_rate, terminal_growth):
        return None
    return _solve_growth(lambda g: reverse_dcf_value(fcf_base, g, discount_rate, terminal_growth), market_cap)


def solve_implied_revenue_growth(market_cap: float, revenue: float, current_margin: float, target_margin: float,
                                 discount_rate: float, terminal_growth: float) -> Optional[float]:
    """Annual revenue growth that justifies the market cap while the FCF margin ramps to `target_margin`; None outside the growth bounds."""
    if market_cap <= 0 or revenue <= 0 or target_margin <= 0 or not reverse_dcf_spread_ok(discount_rate, terminal_growth):
        return None
    return _solve_growth(
        lambda g: revenue_dcf_value(revenue, current_margin, target_margin, g, discount_rate, terminal_growth),
        market_cap,
    )


def statement_cagr(values: list) -> Optional[float]:
    """Annual CAGR across yearly statement values ordered oldest first; None with too few years or a non-positive endpoint."""
    if len(values) < REVERSE_DCF_MIN_STATEMENT_PERIODS or values[0] is None or values[-1] is None:
        return None
    if values[0] <= 0 or values[-1] <= 0:
        return None
    return (values[-1] / values[0]) ** (1 / (len(values) - 1)) - 1


def long_term_cagr(values: list) -> Optional[float]:
    """Annual growth from the average of the first LONG_TERM_AVERAGED_YEARS yearly values to the average of the last ones, so one unusual end year cannot set it; None below LONG_TERM_MIN_YEARS or with a non-positive average."""
    if len(values) < LONG_TERM_MIN_YEARS:
        return None
    first = sum(values[:LONG_TERM_AVERAGED_YEARS]) / LONG_TERM_AVERAGED_YEARS
    last = sum(values[-LONG_TERM_AVERAGED_YEARS:]) / LONG_TERM_AVERAGED_YEARS
    if first <= 0 or last <= 0:
        return None
    return (last / first) ** (1 / (len(values) - LONG_TERM_AVERAGED_YEARS)) - 1


def capital_spending_unreported(sector: Optional[str], free: Optional[float], operating: Optional[float], spending: Optional[float]) -> bool:
    """True when a statement's free cash flow is only its operating cash flow because the capital spending line is missing, for a company that spends heavily or whose kind is not known; elsewhere such a company spends little and the figure stands."""
    return spending is None and free == operating and (not sector or sector in _CAPITAL_HEAVY_SECTORS)


def trailing_free_cash_flow(info: dict) -> Optional[float]:
    """Operating cash flow minus capital spending of the last 12 months, from the cash flow statement in the dump, never the dump's own `freeCashflow` estimate. None without a statement, for a lender, and where capital_spending_unreported()."""
    statement, sector = info.get(TRAILING_CASH_FLOW_KEY), info.get("sector")
    if not statement or sector == FINANCIAL_SECTOR:
        return None
    if capital_spending_unreported(sector, statement["free_cash_flow"], statement["operating_cash_flow"], statement["capital_expenditure"]):
        return None
    return statement["free_cash_flow"]


def choose_fcf_base(ttm_fcf: Optional[float], revenue: Optional[float], margins: list) -> tuple:
    """(base, 'ttm' | 'normalised_3y') or (None, None): the median of the last three yearly FCF margins x `revenue` replaces a non-positive or lumpy TTM FCF; `revenue` must come from the statements the margins were measured on."""
    recent = margins[-REVERSE_DCF_NORMALISED_PERIODS:]
    normalised = None
    if revenue is not None and revenue > 0 and len(recent) == REVERSE_DCF_NORMALISED_PERIODS:
        median_margin = sorted(recent)[1]
        if median_margin > 0:
            normalised = median_margin * revenue
    if normalised is not None and (
        ttm_fcf is None or ttm_fcf <= 0 or abs(ttm_fcf - normalised) > REVERSE_DCF_LUMPY_BAND * normalised
    ):
        return normalised, "normalised_3y"
    if ttm_fcf is not None and ttm_fcf > 0:
        return ttm_fcf, "ttm"
    return None, None


def record_shrinking(growth: Optional[float], gap: Optional[float]) -> bool:
    """Whether the company's own growth (implied growth minus the gap) is below zero."""
    return growth is not None and gap is not None and gap > growth


def expectation_verdict(growth: Optional[float], gap: Optional[float],
                        terminal_growth: float = REVERSE_DCF_TERMINAL_GROWTH) -> Optional[str]:
    """A shrinking record counts as zero growth, so the verdict rises in steps from an implied growth of 0 instead of jumping to the harshest one; it is never a low hurdle, since the company has to stop shrinking first."""
    if growth is None:
        return None
    if growth < 0:
        return VERDICT_DECLINE
    shrinking = record_shrinking(growth, gap)
    if shrinking:
        gap = growth
    if growth > VERDICT_PERFECTION_GROWTH or (gap is not None and gap > VERDICT_PERFECTION_GAP):
        return VERDICT_PERFECTION
    if growth > VERDICT_STRETCHED_GROWTH or (gap is not None and gap > VERDICT_STRETCHED_GAP):
        return VERDICT_STRETCHED
    if not shrinking and (growth <= terminal_growth or (gap is not None and gap <= VERDICT_LOW_HURDLE_GAP)):
        return VERDICT_LOW_HURDLE
    return VERDICT_REASONABLE


def horizon_reading(growth: Optional[float], long_term_gap: Optional[float], recent_gap: Optional[float]) -> Optional[str]:
    """One of REVERSE_DCF_READINGS from the verdicts of the two horizons; None unless both have a gap. A shrinking record never supports the price."""
    if growth is None or long_term_gap is None or recent_gap is None:
        return None
    if growth < 0:
        return READING_DECLINE

    def supports(gap: float) -> bool:
        return not record_shrinking(growth, gap) and expectation_verdict(growth, gap) in (VERDICT_LOW_HURDLE, VERDICT_REASONABLE)

    if supports(long_term_gap):
        return READING_BOTH if supports(recent_gap) else READING_RECOVERY
    if supports(recent_gap):
        return READING_SURGE
    both_shrinking = record_shrinking(growth, long_term_gap) and record_shrinking(growth, recent_gap)
    return READING_RECOVERY if both_shrinking and growth <= VERDICT_STRETCHED_GAP else READING_NEITHER


def reverse_dcf_sensitivity(market_cap: float, fcf_base: float, discount_rate: float, terminal_growth: float) -> list:
    """3x3 implied growth grid: rows discount rate -1/0/+1 pp, columns terminal growth -0.5/0/+0.5 pp."""
    return [
        {
            "discount_rate": discount_rate + d,
            "cells": [
                {"terminal_growth": terminal_growth + t,
                 "growth": solve_implied_growth(market_cap, fcf_base, discount_rate + d, terminal_growth + t)}
                for t in (-REVERSE_DCF_SENSITIVITY_TERMINAL_STEP, 0.0, REVERSE_DCF_SENSITIVITY_TERMINAL_STEP)
            ],
        }
        for d in (-REVERSE_DCF_SENSITIVITY_DISCOUNT_STEP, 0.0, REVERSE_DCF_SENSITIVITY_DISCOUNT_STEP)
    ]
