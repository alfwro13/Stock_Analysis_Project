# Tier A = live Ghostfolio (holdings, allocations); Tier C = yfinance/SQLite cache (beta, vol, VaR); benchmark SWDA.L always fetched independently.

import json
import logging
import datetime
import re
import numpy as np
import pandas as pd
import requests
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote

from config import GHOSTFOLIO_URL, GHOSTFOLIO_TOKEN, load_config
from helpers.price_history_helpers import load_daily_close
from db.database import get_connection
from db.helpers import get_dividend_yields
from db.account_store import get_account
from helpers.fundamentals_helpers import get_instrument_type as _get_instrument_type
from accounts.accounts_engine import market_values_for_xray, get_combined_holdings, native_currencies
from accounts.treasury_bill_engine import parse_tbill_buy_txn_id
from backtesting.fx_conversion_helpers import BaseCurrencyConverter, cached_fx_close
from helpers.portfolio_service import risk_currency
from helpers.short_rate_helpers import short_rates_on
from markets.price_age import risk_price_note
from risk.current_risk import (
    MIN_MULTI_DAY_RETURNS, MULTI_DAY_LOOKBACK, MULTI_DAY_WINDOW, Z_95, RiskInputs, fill_closed_days, load_sector_volatilities, measured_weights, shared_window,
    multi_day_beta, multi_day_returns, refresh_sector_volatilities,
)
from utils import cached_fundamentals_extra, ignored_tickers_set, is_excluded_from_yahoo_fetch, normalize_currency_bucket, sanitize_floats

logger = logging.getLogger(__name__)


XRAY_SCOPE_MESSAGES = {
    "ghostfolio_not_configured": "Ghostfolio is not configured (check GHOSTFOLIO_URL / GHOSTFOLIO_TOKEN).",
    "ghostfolio_auth_failed": "Ghostfolio authentication failed.",
    "no_holdings": "No holdings found for this scope (Ghostfolio and/or built-in accounts may be empty).",
    "unknown_scope": "Unknown account scope. Use 'all', an active Ghostfolio account id or 'acct:<id>' of a built-in account.",
}


class XRayScopeUnavailable(RuntimeError):
    """Raised with a key of XRAY_SCOPE_MESSAGES; a route answers with that table's text, never the exception's own."""

    def __init__(self, code: str):
        super().__init__(XRAY_SCOPE_MESSAGES[code])
        self.code = code


BENCHMARK_SYMBOL = "SWDA.L"   # iShares MSCI World — always fetched independently
BENCHMARK_CURRENCY = "GBP"     # quote currency while the benchmark has no stock_signals row
LOOKBACK_DAYS = 252            # 1-year trailing window
TRADING_DAYS = 252
MIN_ANNUALISED_RETURNS = 252   # a shorter record is never scaled up to a yearly figure
MIN_RETURN_DAYS = 30
AMBER_THRESHOLD = 0.10         # position weight colouring
RED_THRESHOLD = 0.20

# ISO 4217 codes Ghostfolio uses as cash symbols — module-level so cash detection is centralised.
_CURRENCY_SYMBOLS: frozenset = frozenset({
    "AED", "AUD", "BRL", "CAD", "CHF", "CNY", "CZK", "DKK", "EUR",
    "GBP", "GBX", "GBp", "HKD", "HUF", "IDR", "ILS", "INR", "JPY",
    "KRW", "MXN", "MYR", "NOK", "NZD", "PHP", "PLN", "RON", "RUB",
    "SAR", "SEK", "SGD", "THB", "TRY", "TWD", "USD", "ZAR",
})

# ISO 3166-1 alpha-2 country code classification (MSCI methodology)
_DEVELOPED_MARKET_CODES: frozenset = frozenset({
    "US", "CA", "GB", "DE", "FR", "CH", "NL", "SE", "DK", "NO", "FI",
    "BE", "AT", "NZ", "AU", "JP", "HK", "SG", "IL", "PT", "IE", "ES",
    "IT", "PL", "CZ", "HU", "GR",
})
_EMERGING_MARKET_CODES: frozenset = frozenset({
    "CN", "IN", "BR", "TW", "KR", "ZA", "MX", "SA", "RU", "TH", "MY",
    "ID", "PH", "EG", "PK", "PE", "CO", "CL", "QA", "AE", "KW",
})
# Pacific ex-Japan (used for "Asia-Pacific" regional cluster)
_APAC_CODES: frozenset = frozenset({
    "AU", "NZ", "HK", "SG", "KR", "TW", "TH", "MY", "ID", "PH",
})

# Built-in accounts have no Ghostfolio-style look-through country/continent breakdown — only a
# single yfinance `country` string (asset_profiles.country). This maps that string to the
# (ISO 3166-1 alpha-2 code, continent) pair the rest of this module expects from Ghostfolio.
_COUNTRY_NAME_TO_CODE_CONTINENT: Dict[str, Tuple[str, str]] = {
    "United States": ("US", "North America"), "Canada": ("CA", "North America"),
    "Mexico": ("MX", "North America"), "Bermuda": ("BM", "North America"),
    "Cayman Islands": ("KY", "North America"), "British Virgin Islands": ("VG", "North America"),
    "Panama": ("PA", "North America"), "Bahamas": ("BS", "North America"),
    "United Kingdom": ("GB", "Europe"), "Germany": ("DE", "Europe"), "France": ("FR", "Europe"),
    "Netherlands": ("NL", "Europe"), "Switzerland": ("CH", "Europe"), "Sweden": ("SE", "Europe"),
    "Denmark": ("DK", "Europe"), "Norway": ("NO", "Europe"), "Finland": ("FI", "Europe"),
    "Ireland": ("IE", "Europe"), "Belgium": ("BE", "Europe"), "Luxembourg": ("LU", "Europe"),
    "Spain": ("ES", "Europe"), "Italy": ("IT", "Europe"), "Poland": ("PL", "Europe"),
    "Greece": ("GR", "Europe"), "Austria": ("AT", "Europe"), "Portugal": ("PT", "Europe"),
    "Czech Republic": ("CZ", "Europe"), "Hungary": ("HU", "Europe"), "Cyprus": ("CY", "Europe"),
    "Isle of Man": ("IM", "Europe"), "Guernsey": ("GG", "Europe"), "Jersey": ("JE", "Europe"),
    "Monaco": ("MC", "Europe"), "Iceland": ("IS", "Europe"), "Malta": ("MT", "Europe"),
    "Lithuania": ("LT", "Europe"), "Latvia": ("LV", "Europe"), "Estonia": ("EE", "Europe"),
    "Romania": ("RO", "Europe"), "Bulgaria": ("BG", "Europe"), "Croatia": ("HR", "Europe"),
    "Slovenia": ("SI", "Europe"), "Slovakia": ("SK", "Europe"), "Russia": ("RU", "Europe"),
    "Georgia": ("GE", "Europe"), "Azerbaijan": ("AZ", "Europe"),
    "China": ("CN", "Asia"), "Japan": ("JP", "Asia"), "South Korea": ("KR", "Asia"),
    "Hong Kong": ("HK", "Asia"), "Taiwan": ("TW", "Asia"), "Singapore": ("SG", "Asia"),
    "India": ("IN", "Asia"), "Indonesia": ("ID", "Asia"), "Malaysia": ("MY", "Asia"),
    "Thailand": ("TH", "Asia"), "Philippines": ("PH", "Asia"), "Vietnam": ("VN", "Asia"),
    "Israel": ("IL", "Asia"), "United Arab Emirates": ("AE", "Asia"), "Saudi Arabia": ("SA", "Asia"),
    "Qatar": ("QA", "Asia"), "Kuwait": ("KW", "Asia"), "Macau": ("MO", "Asia"),
    "Australia": ("AU", "Oceania"), "New Zealand": ("NZ", "Oceania"),
    "Brazil": ("BR", "South America"), "Chile": ("CL", "South America"),
    "Colombia": ("CO", "South America"), "Peru": ("PE", "South America"),
    "Argentina": ("AR", "South America"), "Uruguay": ("UY", "South America"),
    "South Africa": ("ZA", "Africa"), "Egypt": ("EG", "Africa"), "Nigeria": ("NG", "Africa"),
}


# Country of a fund holding that has no asset_profiles row (the profile table covers the scanned US/UK universe), from the Yahoo ticker suffix.
_SUFFIX_TO_COUNTRY: Dict[str, str] = {
    ".L": "United Kingdom", ".DE": "Germany", ".F": "Germany", ".PA": "France", ".AS": "Netherlands",
    ".BR": "Belgium", ".LS": "Portugal", ".SW": "Switzerland", ".MI": "Italy", ".MC": "Spain",
    ".ST": "Sweden", ".HE": "Finland", ".CO": "Denmark", ".OL": "Norway", ".VI": "Austria",
    ".WA": "Poland", ".T": "Japan", ".AX": "Australia", ".KS": "South Korea", ".KQ": "South Korea",
    ".HK": "Hong Kong", ".SI": "Singapore", ".NS": "India", ".BO": "India", ".SS": "China",
    ".SZ": "China", ".TW": "Taiwan", ".TWO": "Taiwan", ".TO": "Canada", ".V": "Canada",
    ".SA": "Brazil", ".MX": "Mexico", ".JO": "South Africa", ".TA": "Israel", ".SR": "Saudi Arabia",
}


def _suffix_country(symbol: Optional[str]) -> Optional[str]:
    _, dot, tail = str(symbol or "").rpartition(".")
    return _SUFFIX_TO_COUNTRY.get("." + tail.upper()) if dot else None


def _country_code_continent(country_name: Optional[str]) -> Tuple[str, str]:
    return _COUNTRY_NAME_TO_CODE_CONTINENT.get(country_name or "", ("", "Other"))


_EURO_COUNTRY_CODES: frozenset = frozenset({
    "AT", "BE", "BG", "CY", "DE", "EE", "ES", "FI", "FR", "GR", "HR", "IE", "IT", "LT", "LU", "LV", "MC", "MT", "NL", "PT", "SI", "SK",
})
_COUNTRY_CODE_TO_CURRENCY: Dict[str, str] = {
    **{code: "EUR" for code in _EURO_COUNTRY_CODES},
    "US": "USD", "PA": "USD", "CA": "CAD", "MX": "MXN", "GB": "GBP", "IM": "GBP", "GG": "GBP", "JE": "GBP",
    "CH": "CHF", "SE": "SEK", "DK": "DKK", "NO": "NOK", "PL": "PLN", "CZ": "CZK", "HU": "HUF", "IS": "ISK", "RO": "RON", "RU": "RUB",
    "CN": "CNY", "JP": "JPY", "KR": "KRW", "HK": "HKD", "TW": "TWD", "SG": "SGD", "IN": "INR", "ID": "IDR", "MY": "MYR",
    "TH": "THB", "PH": "PHP", "VN": "VND", "IL": "ILS", "AE": "AED", "SA": "SAR", "QA": "QAR", "KW": "KWD",
    "AU": "AUD", "NZ": "NZD", "BR": "BRL", "CL": "CLP", "CO": "COP", "PE": "PEN", "AR": "ARS", "ZA": "ZAR", "EG": "EGP", "NG": "NGN",
    "UY": "UYU", "AZ": "AZN", "GE": "GEL", "MO": "MOP", "BM": "BMD", "KY": "KYD", "BS": "BSD", "VG": "USD",
}
_HEDGED_NAME_RE = re.compile(r"(?:\b([A-Z]{3})[ -]+)?\b(?:Hedged|HEDGED|hedged|Hdg|HDG)\b|\b([A-Z]{3})H\b")
_UNKNOWN_CURRENCY = "UNKNOWN"


def _hedged_currency(fund_name: Optional[str], recorded_currency: str) -> Optional[str]:
    """The currency a fund's full name says it is hedged to (`GBP Hdg`, `GBPH`), its quote currency when the name only says hedged, None for an unhedged fund."""
    for match in _HEDGED_NAME_RE.finditer(fund_name or ""):
        code = match.group(1) or match.group(2)
        if code in _CURRENCY_SYMBOLS:
            return code
        if match.group(2) is None:
            return recorded_currency
    return None


def _currency_look_through(holdings: List[Dict]) -> List[Dict]:
    """Weight per currency with each ETF or fund split by the currencies of its holdings' countries (a hedged one counts fully in its hedge currency); a share keeps its quote currency, a Treasury Bill its recorded one."""
    totals: Dict[str, float] = {}
    for h in holdings:
        recorded = (h.get("currency") or "").upper() or _UNKNOWN_CURRENCY
        parts = [(recorded, 1.0)]
        if _get_instrument_type(h["asset_class"], h["asset_sub_class"]) in ("ETF", "Mutual Fund"):
            hedged = _hedged_currency((cached_fundamentals_extra(h["symbol"]) or {}).get("long_name"), recorded)
            if hedged:
                parts = [(hedged, 1.0)]
            else:
                parts = [
                    (_COUNTRY_CODE_TO_CURRENCY.get((c.get("code") or "").upper(), _UNKNOWN_CURRENCY), float(c.get("weight") or 0))
                    for c in h.get("countries") or []
                ]
                parts.append((_UNKNOWN_CURRENCY, max(0.0, 1.0 - sum(weight for _, weight in parts))))
        for currency, weight in parts:
            totals[currency] = totals.get(currency, 0.0) + weight * h["weight"]
    return sorted(
        [{"currency": k, "weight": round(v, 4)} for k, v in totals.items() if round(v, 4) > 0],
        key=lambda x: x["weight"], reverse=True,
    )


def _country_allocation(holdings: List[Dict]) -> List[Dict]:
    """Look-through weight per country name (fraction of invested capital); a missing name is "Unknown" so the weights still sum to 100%."""
    totals: Dict[str, Dict] = {}
    for h in holdings:
        for country in h.get("countries") or []:
            name = country.get("name") or "Unknown"
            entry = totals.setdefault(
                name, {"name": name, "code": "", "continent": country.get("continent") or "Unknown", "weight": 0.0}
            )
            entry["code"] = entry["code"] or (country.get("code") or "").upper()
            entry["weight"] += float(country.get("weight") or 0) * h["weight"]
    return sorted(
        [{**e, "weight": round(e["weight"], 4)} for e in totals.values()],
        key=lambda x: x["weight"], reverse=True,
    )

# Serialised into the API response so the frontend never hard-codes tooltip definitions.
XRAY_TOOLTIPS: Dict[str, str] = {
    "beta": (
        "Portfolio Beta: measures how sensitive your portfolio is to market moves, from 5-day returns in the base currency over up to 2 years. "
        "A beta of 1.4 means if the market drops 10% you'd expect to lose ~14%. "
        "Below 1 = less volatile than market; above 1 = more volatile."
    ),
    "vol": (
        "Annualised Volatility: the typical magnitude of your portfolio's annual price swings, "
        "derived from each holding's daily returns in the base currency over its last 252 trading days. "
        "Higher = larger day-to-day price changes."
    ),
    "max_drawdown": (
        "Max Drawdown: the worst peak-to-trough fall of the current mix over the last 252 trading days, in the base currency. "
        "It shows what today's holdings would have lost, not what your account did."
    ),
    "var": (
        "Value at Risk (95%, 1-day, recent volatility): the loss to expect on about one trading day in twenty, or worse. "
        "It is 1.645 × the volatility of the current mix, with the last few weeks counting most, so it follows today's risk and does not predict a crash."
    ),
    "var_undiversified": (
        "VaR if Everything Falls Together: the same one-day figure as the VaR (95%), but as if all your holdings moved as one. "
        "The gap to the VaR is what spreading your money saves you on a bad day. It is a what-if, not a forecast and not the most you can lose."
    ),
    "weighted_correlation": (
        "Risk-Weighted Correlation: how far your holdings move as one, weighted by size and volatility and looking inside funds. "
        "1 = no diversification (one share), near 0 = well spread. It is the correlation input of the Portfolio Heat Index."
    ),
    "hhi": (
        "HHI (Herfindahl-Hirschman Index): concentration score from 0 to 1. "
        "Below 0.15 = well diversified; 0.15–0.25 = moderately concentrated; "
        "above 0.25 = highly concentrated. Computed from position weights squared and summed."
    ),
    "top5": (
        "Top-5 Concentration: the percentage of your portfolio held in the five largest positions. "
        "High concentration amplifies both upside and downside from single positions."
    ),
    "avg_correlation": (
        "Average Pairwise Correlation (Diversification Score): the mean correlation between all "
        "pairs of holdings, from 5-day returns in the base currency over up to 2 years. "
        "Closer to 1 = holdings move in lockstep (limited diversification benefit). "
        "Closer to 0 = holdings move more independently (stronger diversification)."
    ),
    "dividend_yield": (
        "Weighted Dividend Yield: each holding's dividend yield times its share of invested capital, summed "
        "over the holdings with a known yield; non-payers count as 0. Holdings with no stored yield add "
        "nothing and are not counted as 0, so the covered share of value is shown beside the figure."
    ),
    "projected_income": (
        "Projected Annual Income: estimated dividends over the next 12 months, each holding's value times "
        "its yield, summed over the holdings with a known yield. Holdings with no stored yield are left out."
    ),
    "sector_lookthrough": (
        "True Sector Exposure (look-through): ETFs are decomposed into their underlying "
        "sector weights so that, for example, a 30% tech-heavy global ETF contributes "
        "30% × its tech weight to your true technology exposure."
    ),
    "instrument_type": (
        "Instrument Type: top-level split by what you directly hold — equities, ETFs, "
        "commodities, etc. See 'True Sector Exposure' for the look-through of what ETFs contain."
    ),
    "country_exposure": (
        "Country Exposure: invested capital by country. A built-in holding counts fully toward the "
        "country Yahoo lists for the company; an ETF or fund is split by the countries of its top-10 "
        "holdings, rescaled to 100%. Holdings without a known country appear as 'Unknown'."
    ),
    "weights_note": "All percentages = % of invested capital (cash excluded).",
    "benchmark": (
        f"Beta and tracking error are computed against {BENCHMARK_SYMBOL} (iShares MSCI World ETF), "
        f"a globally-diversified equity benchmark. "
        f"It is always fetched independently from Yahoo Finance — never assumed to be in your portfolio."
    ),
    "historical_var": (
        "Historical VaR (95%, last 252 days): the 5th-percentile daily loss of the current mix over the last 252 trading days, "
        "read directly from its returns with every day counted equally. It reacts slowly when markets turn, which is why the headline VaR uses recent volatility."
    ),
    "cvar": (
        "CVaR / Expected Shortfall (95%, 1-day): the average loss on days that exceed the "
        "historical VaR threshold — i.e. the expected damage in a truly bad scenario. "
        "Always worse than VaR; a more complete tail-risk measure."
    ),
    "tracking_error": (
        f"Tracking Error (annualised): the standard deviation of the difference between your "
        f"portfolio's daily returns and those of {BENCHMARK_SYMBOL}. "
        "Low = portfolio moves similarly to the benchmark; High = significant active bets."
    ),
    "sharpe_ratio": (
        "Sharpe Ratio: the average daily return above each day's central bank rate ÷ the standard deviation of those same "
        "daily returns, scaled to a year, over all stored history. The range beside it is where the true value "
        "plausibly lies (95%). If the range includes 0, there is too little history to tell the result from luck."
    ),
    "calmar_ratio": (
        "Return / Worst Fall: compound annual return ÷ the worst peak-to-trough fall, both over all stored history, "
        "which is longer than the one year behind the Max Drawdown card. The Calmar ratio is the same sum over 36 months."
    ),
    "annualized_return": (
        "Compound Annual Return: the yearly growth rate that today's mix of holdings would have earned over all "
        "stored history. It describes the past and is not a forecast. Shown only with at least one year of shared history."
    ),
    "skewness": (
        "Return Skewness: asymmetry of the daily return distribution. "
        "Negative skew = more frequent small gains but rare large losses (crash-prone). "
        "Positive skew = right tail — occasional large gains."
    ),
    "fx_exposure": (
        "FX / Currency Exposure: percentage of invested capital denominated in each currency. "
        "USD-denominated holdings move with GBP/USD; FX swings add a hidden return driver. "
        "Only the direct holding currency is shown: a GBP-listed S&P 500 ETF counts as GBP."
    ),
    "currency_look_through": (
        "Look-through Currency Exposure: an ETF or fund is split by the currencies of its top-10 holdings' "
        "countries, rescaled to 100%; a currency-hedged fund counts in the currency it is hedged to. "
        "Shares and Treasury Bills keep their own currency. Unresolved funds appear as 'UNKNOWN'."
    ),
    "risk_share": (
        "Risk Share: the part of the portfolio's ups and downs over the past year that comes from this holding, "
        "counting its size, its own swings and how it moves with the others. All shares add up to 100%."
    ),
}


class GhostfolioXRayClient:
    """Minimal Ghostfolio REST client scoped to X-ray data fetches."""

    def __init__(self) -> None:
        self.url: str = GHOSTFOLIO_URL.rstrip("/")
        self.token: str = GHOSTFOLIO_TOKEN
        self.is_configured: bool = bool(self.url and self.token)
        self._session: requests.Session = requests.Session()

    def authenticate(self) -> bool:
        try:
            resp = self._session.post(
                f"{self.url}/api/v1/auth/anonymous",
                json={"accessToken": self.token},
                timeout=10,
            )
            resp.raise_for_status()
            bearer = resp.json().get("authToken")
            if not bearer:
                logger.error("Ghostfolio X-ray auth: no authToken in response.")
                return False
            self._session.headers.update({"Authorization": f"Bearer {bearer}"})
            return True
        except Exception as e:
            logger.error("Ghostfolio X-ray auth failed: %s", e)
            return False

    def get_holdings(self, account_ids: List[str]) -> Tuple[List[Dict], float]:
        # Never call without explicit account_ids — omitting leaks excluded accounts.
        accounts_param = ",".join(account_ids)
        url = (
            f"{self.url}/api/v1/portfolio/details"
            f"?accounts={accounts_param}&range=max&withMarkets=true&withSummary=true"
        )
        try:
            resp = self._session.get(url, timeout=30)
            resp.raise_for_status()
            raw_holdings: Dict = resp.json().get("holdings", {})
        except Exception as e:
            logger.error("Ghostfolio portfolio/details failed: %s", e)
            return [], 0.0

        holdings: List[Dict] = []
        for symbol, h in raw_holdings.items():
            # Ghostfolio moved static metadata (assetClass, assetSubClass, sectors,
            # countries, currency, dataSource, name) from the top-level holding to
            # holding["assetProfile"] in a breaking change that removed the deprecated
            # top-level duplicates.  Read from assetProfile first; fall back to the
            # top-level keys so the code works on both old and new Ghostfolio versions.
            profile: Dict = h.get("assetProfile") or {}

            asset_class = (
                profile.get("assetClass") or h.get("assetClass") or ""
            ).upper()

            # Primary: assetClass == "CASH" (reliable when assetProfile is present).
            # Secondary: explicit ISO 4217 set — safety net for when assetProfile
            # is absent and the symbol is literally a currency code (e.g. "GBP").
            # Never use a length heuristic — it silently drops 4-letter tickers (AAPL etc.)
            if asset_class == "CASH":
                continue
            if symbol in _CURRENCY_SYMBOLS:
                continue
            value = float(h.get("valueInBaseCurrency") or 0)
            if value <= 0:
                continue

            holdings.append({
                "symbol": symbol,
                "name": profile.get("name") or h.get("name") or symbol,
                "asset_class": asset_class,
                "asset_sub_class": (
                    profile.get("assetSubClass") or h.get("assetSubClass") or ""
                ).upper(),
                "currency": profile.get("currency") or h.get("currency") or "",
                "data_source": profile.get("dataSource") or h.get("dataSource") or "YAHOO",
                "value": value,
                "investment": float(h.get("investment") or 0),
                "quantity": float(h.get("quantity") or 0),
                "market_price": float(h.get("marketPrice") or 0),
                "gross_perf": float(h.get("grossPerformance") or 0),
                "gross_perf_pct": float(h.get("grossPerformancePercent") or 0),
                "sectors": profile.get("sectors") or h.get("sectors") or [],
                "countries": profile.get("countries") or h.get("countries") or [],
                "weight": 0.0,
            })

        # De-cash portfolio total — computed from sum of in-scope holdings only.
        # Do NOT trust summary.totalValueInBaseCurrency (contaminated by excluded accounts).
        total_value = sum(h["value"] for h in holdings)
        if total_value > 0:
            for h in holdings:
                h["weight"] = h["value"] / total_value

        return holdings, total_value

    def get_dividend_yield(self, data_source: str, symbol: str) -> Dict:
        """Returns {dividend_yield_pct, dividend_in_base_currency} for one holding."""
        encoded_sym = quote(symbol, safe="")
        url = f"{self.url}/api/v1/portfolio/holding/{data_source}/{encoded_sym}"
        try:
            resp = self._session.get(url, timeout=10)
            resp.raise_for_status()
            data = resp.json()
            return {
                "dividend_yield_pct": float(data.get("dividendYieldPercent") or 0),
                "dividend_in_base_currency": float(data.get("dividendInBaseCurrency") or 0),
            }
        except Exception:
            return {"dividend_yield_pct": 0.0, "dividend_in_base_currency": 0.0}


MAX_CARRIED_CLOSE_DAYS = 5
MIN_PRICED_SHARE_TO_CARRY = 0.5


def fetch_close_returns_from_parquet(symbols: List[str], cache_only: bool = False, close_transform=None, read_only: bool = False, tail: Optional[int] = LOOKBACK_DAYS) -> pd.DataFrame:
    """Daily close returns over the last `tail` closes (1 year by default, None for all stored history), read from each symbol's own historical parquet (only hits Yahoo for a symbol with no parquet cached yet, unless cache_only; read_only never fetches or queues a refresh). On a day some symbols trade and one does not (a holiday, a late fund price) that one keeps its last close for up to MAX_CARRIED_CLOSE_DAYS days, so the day is not lost to every reader that needs all symbols and, when it is priced again within that limit, its whole move counts on that day (after a longer gap the move is not counted); a symbol priced on fewer than MIN_PRICED_SHARE_TO_CARRY of the days in its own span is not carried; weekend bars (a 7-day market) are left out, so they add no flat days to the others. `close_transform(symbol, close)` may rescale a close series first (None drops the symbol)."""
    if not symbols:
        return pd.DataFrame()
    closes: Dict[str, pd.Series] = {}
    for t in symbols:
        close = load_daily_close(t, cache_only=cache_only, read_only=read_only, tail=tail)
        if close is not None:
            if close_transform is not None:
                close = close_transform(t, close)
            if close is not None:
                closes[t] = close
    if not closes:
        return pd.DataFrame()
    prices = pd.DataFrame(closes)
    prices = prices[prices.index.day_of_week < 5].dropna(axis=1, how="all").sort_index()
    # Share of days priced within the symbol's own first-to-last span: a rarely priced one would otherwise be
    # nothing but carried closes, i.e. zero returns that read as measured zero risk.
    span = prices.ffill().notna() & prices.bfill().notna()
    regular = prices.columns[prices.notna().sum() >= MIN_PRICED_SHARE_TO_CARRY * span.sum()]
    prices[regular] = prices[regular].ffill(limit=MAX_CARRIED_CLOSE_DAYS)
    return prices.pct_change(fill_method=None).dropna(how="all")


def base_currency_converter(tickers: List[str], load_fx_close=None) -> BaseCurrencyConverter:
    """Converts a return or price series by the currency of its price line, never by what a fund holds: a GBP line of a US fund already contains the USD/GBP move. Reads stored rates only unless `load_fx_close` is given."""
    native = native_currencies(list(tickers))
    if BENCHMARK_SYMBOL in tickers:
        native.setdefault(BENCHMARK_SYMBOL, BENCHMARK_CURRENCY)
    return BaseCurrencyConverter(
        {t: normalize_currency_bucket(native.get(t)) for t in tickers},
        load_fx_close or (lambda pair: load_daily_close(pair, read_only=True)),
    )


class XRayRiskComputer:
    # Benchmark SWDA.L is always fetched independently — never assumed to be a portfolio holding.

    def _fetch_returns(self, symbols: List[str]) -> pd.DataFrame:
        return fetch_close_returns_from_parquet(symbols, tail=None)

    def _compute_vol(self, returns: pd.Series) -> Optional[float]:
        """Annualised daily vol = std(daily_returns) × √252."""
        clean = returns.dropna()
        if len(clean) < 10:
            return None
        return float(clean.std() * np.sqrt(252))

    def compute_and_cache(self, holdings: List[Dict]) -> bool:
        portfolio_symbols = list({h["symbol"] for h in holdings if h.get("symbol")})
        if not portfolio_symbols:
            logger.warning("X-ray risk compute: no portfolio symbols found.")
            return False

        # Benchmark is always fetched independently — not assumed to be a holding
        all_symbols = list(set(portfolio_symbols + [BENCHMARK_SYMBOL]))
        logger.info("X-ray risk compute: fetching %s symbols (incl. benchmark %s)", len(all_symbols), BENCHMARK_SYMBOL)

        returns_df = self._fetch_returns(all_symbols)
        if returns_df.empty:
            logger.error("X-ray risk compute: yfinance returned empty data.")
            return False

        converter = base_currency_converter(all_symbols, cached_fx_close)
        in_base = {s: converter.returns(s, returns_df[s].dropna()) for s in returns_df.columns}
        converted = pd.DataFrame({s: series for s, series in in_base.items() if series is not None})
        for issue in converter.issues.values():
            logger.warning("X-ray risk compute: %s", issue)

        # Each ticker's own last year: a history that ended long ago keeps its figures instead of dropping out of a shared calendar window.
        trailing_year = pd.DataFrame({s: converted[s].dropna().tail(LOOKBACK_DAYS) for s in converted.columns})
        multi_day = multi_day_returns(converted)
        bench_rets: Optional[pd.Series] = multi_day.get(BENCHMARK_SYMBOL)
        if bench_rets is None:
            logger.warning("Benchmark %s has no return series, so beta will be None for all tickers.", BENCHMARK_SYMBOL)

        currency = risk_currency()
        today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
        conn = None
        try:
            conn = get_connection()

            for sym in portfolio_symbols:
                if sym not in converted.columns:
                    logger.warning("No returns data in %s for %s — skipping.", currency, sym)
                    continue
                beta = multi_day_beta(multi_day[sym], bench_rets) if bench_rets is not None else None
                vol = self._compute_vol(trailing_year[sym])
                conn.execute(
                    """INSERT OR REPLACE INTO xray_risk_cache
                       (ticker, benchmark, last_updated, beta, annualized_vol, base_currency)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (sym, BENCHMARK_SYMBOL, today, beta, vol, currency),
                )

            # Per-ticker series (incl. benchmark), in each ticker's own currency because every reader converts them, so assemble_xray_report can derive a weighted
            # portfolio return series for any account scope, not just a precomputed global one.
            for sym in all_symbols:
                if sym not in returns_df.columns:
                    continue
                sym_rets = returns_df[sym].dropna()
                if sym_rets.empty:
                    continue
                conn.execute(
                    """INSERT OR REPLACE INTO xray_returns_cache
                       (ticker, benchmark, last_updated, dates_json, returns_json)
                       VALUES (?, ?, ?, ?, ?)""",
                    (
                        sym, BENCHMARK_SYMBOL, today,
                        json.dumps(sym_rets.index.strftime("%Y-%m-%d").tolist()),
                        json.dumps(sym_rets.tolist()),
                    ),
                )

            # The benchmark is never a sold ticker, and without its row no scope has a return series.
            kept = [s for s in all_symbols if s in returns_df.columns and returns_df[s].notna().any()] + [BENCHMARK_SYMBOL]
            conn.execute(
                f"DELETE FROM xray_returns_cache WHERE benchmark = ? AND ticker NOT IN ({','.join('?' * len(kept))})",
                [BENCHMARK_SYMBOL] + kept,
            )

            available = [s for s in portfolio_symbols if s in converted.columns]
            if len(available) >= 2:
                # Stored unprojected with null for pairs lacking overlap, so readers can tell an
                # unmeasured pair from a measured 0; risk maths projects to PSD on read (_psd_fix_corr).
                shown = _stored_correlations(multi_day[available], MIN_MULTI_DAY_RETURNS)
                daily = _stored_correlations(trailing_year[available], MIN_CORRELATION_OVERLAP_DAYS)
                conn.execute(
                    """INSERT OR REPLACE INTO xray_correlation_matrix
                       (benchmark, last_updated, tickers_json, matrix_json, daily_matrix_json, base_currency)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (BENCHMARK_SYMBOL, today, json.dumps(available), json.dumps(shown), json.dumps(daily), currency),
                )

            conn.commit()
            logger.info("X-ray risk cache updated: %s tickers, benchmark %s.", len(available), BENCHMARK_SYMBOL)
            return True

        except Exception as e:
            logger.error("X-ray risk cache write failed: %s", e)
            if conn:
                conn.rollback()
            return False
        finally:
            if conn:
                conn.close()


def _stored_correlations(returns: pd.DataFrame, min_shared: int) -> List[List[Optional[float]]]:
    matrix = returns.corr(min_periods=min_shared).to_numpy(copy=True)
    np.fill_diagonal(matrix, 1.0)
    return [[None if np.isnan(v) else float(v) for v in row] for row in matrix]


def cache_xray_dividends(holdings: List[Dict], client: GhostfolioXRayClient) -> None:
    # One HTTP call per holding — must only be called from the scheduler job, never on page load.
    today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    conn = None
    try:
        conn = get_connection()
        for h in holdings:
            sym = h["symbol"]
            ds = h.get("data_source") or "YAHOO"
            div = client.get_dividend_yield(ds, sym)
            conn.execute(
                """INSERT OR REPLACE INTO xray_dividend_cache
                   (ticker, data_source, last_updated, dividend_yield_pct, dividend_in_base_currency)
                   VALUES (?, ?, ?, ?, ?)""",
                (sym, ds, today, div["dividend_yield_pct"], div["dividend_in_base_currency"]),
            )
        conn.commit()
        logger.info("X-ray dividend cache updated for %s holdings.", len(holdings))
    except Exception as e:
        logger.error("X-ray dividend cache write failed: %s", e)
        if conn:
            conn.rollback()
    finally:
        if conn:
            conn.close()



def run_xray_precompute() -> bool:
    logger.info("X-ray pre-compute job started.")
    ignored_tickers = ignored_tickers_set(load_config())
    symbols = {
        sym for sym in get_combined_holdings().keys()
        if not is_excluded_from_yahoo_fetch(sym, ignored_tickers)
    }
    holdings = [{"symbol": sym, "data_source": "YAHOO", "currency": ""} for sym in symbols]
    if not holdings:
        logger.warning("X-ray pre-compute: no tickers found in portfolio or built-in Trading accounts.")
        return False

    risk_ok = XRayRiskComputer().compute_and_cache(holdings)
    try:
        sectors = refresh_sector_volatilities(lambda tickers: base_currency_converter(tickers, cached_fx_close), BENCHMARK_SYMBOL, MAX_CARRIED_CLOSE_DAYS)
        logger.info("X-ray pre-compute: volatility and beta of large US shares stored for %s sectors.", sectors)
    except Exception as e:
        logger.warning("X-ray sector volatility step failed (non-fatal): %s", e)

    # Dividend cache requires live Ghostfolio (no equivalent for built-in holdings); non-fatal
    try:
        client = GhostfolioXRayClient()
        if client.is_configured and client.authenticate():
            config = load_config()
            active_ids: List[str] = config.get("GHOSTFOLIO_ACCOUNTS", {}).get("active", [])
            if active_ids:
                live_holdings, _ = client.get_holdings(active_ids)
                if live_holdings:
                    cache_xray_dividends(live_holdings, client)
    except Exception as e:
        logger.warning("X-ray dividend cache step failed (non-fatal): %s", e)

    logger.info("X-ray pre-compute finished. Risk cache: %s.", "OK" if risk_ok else "FAILED")
    return risk_ok



def _cached_returns(returns_tickers: List[str]) -> Dict[str, pd.Series]:
    """Each ticker's stored daily returns in its own currency; a row the latest precompute did not refresh (a sold ticker) counts as not cached."""
    conn = None
    try:
        conn = get_connection()
        rt_placeholders = ",".join("?" * len(returns_tickers))
        returns_rows = conn.execute(
            f"SELECT ticker, dates_json, returns_json FROM xray_returns_cache "
            f"WHERE benchmark = ? AND ticker IN ({rt_placeholders}) "
            "AND (ticker = benchmark OR last_updated = (SELECT MAX(last_updated) FROM xray_returns_cache WHERE benchmark = ?))",
            [BENCHMARK_SYMBOL] + returns_tickers + [BENCHMARK_SYMBOL],
        ).fetchall()
        return {
            row["ticker"]: pd.Series(json.loads(row["returns_json"]), index=pd.to_datetime(json.loads(row["dates_json"])))
            for row in returns_rows
        }
    except Exception as e:
        logger.error("X-ray return series DB read failed: %s", e)
        raise
    finally:
        if conn:
            conn.close()


def get_scope_returns_matrix(
    tickers: List[str], include_benchmark: bool = True, series_transform=None, lookback: Optional[int] = LOOKBACK_DAYS
) -> Tuple[Optional[pd.DataFrame], List[str]]:
    """Per-ticker daily-return DataFrame (dates x tickers) read from xray_returns_cache and
    date-aligned on the days every ticker has a return, before any weighting/blending — the shared read path behind
    get_scope_return_series() (portfolio-level blend) and backtesting/portfolio_optimizer_engine.py (needs
    the raw per-ticker matrix). None if no ticker resolves or fewer than MIN_RETURN_DAYS
    overlapping cached days. A row the latest precompute did not refresh (a sold ticker) counts as not cached. `lookback` keeps each ticker's last N returns; None reads all stored history, and then a
    short shared window is returned as it is, with a warning naming the ticker with the shortest history. `series_transform(ticker, returns)` may rewrite each ticker's own series, the benchmark's included, before
    alignment (None drops the ticker)."""
    data_warnings: List[str] = []
    tickers = list({t for t in tickers if t})
    if not tickers:
        return None, data_warnings
    returns_tickers = list(set(tickers + ([BENCHMARK_SYMBOL] if include_benchmark else [])))
    returns_cache = _cached_returns(returns_tickers)
    if include_benchmark and BENCHMARK_SYMBOL not in returns_cache:
        return None, data_warnings

    series_map: Dict[str, pd.Series] = {}
    for sym in returns_tickers:
        if sym in returns_cache:
            series = returns_cache[sym]
            if series_transform is not None:
                series = series_transform(sym, series)
            if series is not None:
                series_map[sym] = series if lookback is None else series.tail(lookback)

    if not any(t in series_map for t in tickers) or (include_benchmark and BENCHMARK_SYMBOL not in series_map):
        return None, data_warnings

    combined_df = pd.DataFrame(series_map).dropna(how="any")
    if lookback is None:
        if len(combined_df) < MIN_ANNUALISED_RETURNS:
            data_warnings.append(_short_window_warning(len(combined_df), series_map))
    elif len(combined_df) < MIN_RETURN_DAYS:
        return None, data_warnings

    return combined_df, data_warnings


def _short_window_warning(shared_days: int, series_map: Dict[str, pd.Series]) -> str:
    ticker, series = min(series_map.items(), key=lambda kv: (len(kv[1]), kv[0] == BENCHMARK_SYMBOL, kv[0]))
    return (
        f"All holdings share only {shared_days} days of returns; {ticker} has the shortest history ({len(series)} days, from "
        f"{series.index[0]:%Y-%m-%d}). Annualised return, Sharpe, Sortino and return / worst fall need {MIN_ANNUALISED_RETURNS} days and are not shown."
    )


def _blend_weights(holdings: List[Dict], priced) -> Tuple[pd.Series, float]:
    """(each priced holding's share of a blended return, the Treasury Bill weight): the priced holdings are scaled up over the ones left out, the bills keep their share."""
    weights = pd.Series({h["symbol"]: h["weight"] for h in holdings if h.get("weight", 0) > 0 and h["symbol"] in priced}, dtype=float)
    tbill_weight = sum(h["weight"] for h in holdings if parse_tbill_buy_txn_id(h["symbol"]) is not None)
    return (weights / (weights.sum() + tbill_weight) if not weights.empty else weights), tbill_weight


def get_scope_return_series(
    holdings: List[Dict], total_value: float, lookback: Optional[int] = LOOKBACK_DAYS
) -> Tuple[Optional[pd.Series], Optional[pd.Series], List[str]]:
    """Weighted daily-return series (portfolio, benchmark) for an already-resolved scope,
    derived from xray_returns_cache. Single source of truth for assemble_xray_report() and
    risk/performance_analytics_engine.py — None/None if fewer than MIN_RETURN_DAYS overlapping cached days, except
    with lookback=None (all stored history), where the caller judges the length. Both series are in the base
    currency. A Treasury Bill earns the short rate at its own weight; a holding without cached returns, or without an
    FX rate to convert them (named in the warnings), is left out and the others are scaled up."""
    portfolio_symbols = [h["symbol"] for h in holdings if h.get("weight", 0) > 0]
    if not portfolio_symbols:
        return None, None, []

    converter = base_currency_converter([s for s in portfolio_symbols if parse_tbill_buy_txn_id(s) is None] + [BENCHMARK_SYMBOL])
    combined_df, data_warnings = get_scope_returns_matrix(
        [s for s in portfolio_symbols if parse_tbill_buy_txn_id(s) is None],
        include_benchmark=True, series_transform=converter.returns, lookback=lookback,
    )
    data_warnings = data_warnings + list(converter.issues.values())
    if combined_df is None:
        return None, None, data_warnings

    weights, tbill_weight = _blend_weights(holdings, combined_df.columns)
    if weights.empty:
        return None, None, data_warnings

    port_rets_series = (combined_df[weights.index] * weights).sum(axis=1)
    if tbill_weight > 0:
        port_rets_series += (1 - weights.sum()) * short_rates_on(combined_df.index)[0] / TRADING_DAYS
    bench_rets_series = combined_df[BENCHMARK_SYMBOL]
    return port_rets_series, bench_rets_series, data_warnings


def scope_risk_inputs(holdings: List[Dict], candidate: Optional[str] = None, read_only: bool = True) -> Tuple[RiskInputs, List[str]]:
    """(the base-currency returns behind the recent-volatility VaR and the risk-weighted correlation of a scope, warnings). `candidate` is a ticker that may not be held: it joins the same matrix, so figures with and without it cover the same days; one that is not cached is read from its price file (fetched unless read_only)."""
    held = [h["symbol"] for h in holdings if h.get("weight", 0) > 0 and parse_tbill_buy_txn_id(h["symbol"]) is None]
    tickers = held + ([candidate] if candidate and candidate not in held else [])
    native = _cached_returns(tickers) if tickers else {}
    if candidate and candidate not in native:
        fetched = fetch_close_returns_from_parquet([candidate], read_only=read_only, tail=None)
        if candidate in fetched.columns:
            native[candidate] = fetched[candidate].dropna()
    converter = base_currency_converter(tickers)
    in_base = {t: converter.returns(t, series) for t, series in native.items() if not series.empty}
    matrix = pd.DataFrame({t: series for t, series in in_base.items() if series is not None}).sort_index()
    # A fund without a profile reads as a share by its asset class; its stored quote type still says what it is
    composed = _fund_composition_map(held) if held else {}
    funds = {
        h["symbol"]: h.get("sectors") or [] for h in holdings
        if h["symbol"] in composed or _get_instrument_type(h["asset_class"], h["asset_sub_class"]) in ("ETF", "Mutual Fund")
    }
    if candidate and candidate not in held:
        # A candidate whose type is not stored may be a fund, so it is named as unknown rather than taken for a share
        profile = _asset_profile_map([candidate]).get(candidate) or {}
        if (profile.get("quote_type") or "").upper() != "EQUITY":
            composition = _fund_composition_map([candidate]).get(candidate) or {}
            funds[candidate] = _fund_sector_breakdown(composition.get("sector_weightings")) or []
    warnings = list(converter.issues.values())
    uncached = sorted(t for t in tickers if t not in in_base)
    if uncached:
        warnings.append(f"No stored return history for {', '.join(uncached)}: left out of the risk figures.")
    if not matrix.empty:
        matrix = fill_closed_days(matrix, MAX_CARRIED_CLOSE_DAYS, native)
    return RiskInputs(matrix, funds, load_sector_volatilities()), warnings


def risky_weights(holdings: List[Dict]) -> Dict[str, float]:
    return {h["symbol"]: h["weight"] for h in holdings if parse_tbill_buy_txn_id(h["symbol"]) is None}


MIN_CORRELATION_OVERLAP_DAYS = 30
_PORTFOLIO_COLUMN = "(portfolio)"


def risk_shares(weights: np.ndarray, covariance: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """(each holding's share of the portfolio variance, the variance with that holding turned into cash). Needs a positive variance."""
    with_portfolio = covariance @ weights
    variance = float(weights @ with_portfolio)
    contributions = weights * with_portfolio
    if_sold = variance - 2 * contributions + weights ** 2 * np.diag(covariance)
    return contributions / variance, np.maximum(if_sold, 0.0)


def _measured_corr(value) -> Optional[float]:
    return None if value is None or not np.isfinite(value) else float(value)


def _unmeasured_pairs_warning(pairs: List[Tuple[str, str]]) -> str:
    listed = ", ".join(f"{a}/{b}" for a, b in pairs[:5])
    if len(pairs) > 5:
        listed += f" and {len(pairs) - 5} more"
    return (
        f"Correlation not measured for {listed} (fewer than {MIN_MULTI_DAY_RETURNS} shared "
        f"{MULTI_DAY_WINDOW}-day returns): left out of the correlation figures."
    )


def overlap_correlation_matrix(left: pd.DataFrame, right: pd.DataFrame, min_shared: int) -> pd.DataFrame:
    """Correlation of every left column with every right column over the dates both have, in one numpy pass (3 dp; NaN under `min_shared` shared dates); per-pair pandas alignment costs ~3 ms a pair."""
    index = left.index.union(right.index)
    a = left.reindex(index).to_numpy(dtype=float)
    b = right.reindex(index).to_numpy(dtype=float)
    mask_a, mask_b = ~np.isnan(a), ~np.isnan(b)
    # Centring each column on its own mean keeps the one-pass sums as accurate as pandas' two-pass correlation
    a = np.where(mask_a, a - np.nansum(a, axis=0) / np.maximum(mask_a.sum(axis=0), 1), 0.0)
    b = np.where(mask_b, b - np.nansum(b, axis=0) / np.maximum(mask_b.sum(axis=0), 1), 0.0)
    fa, fb = mask_a.astype(float), mask_b.astype(float)
    n = fa.T @ fb
    with np.errstate(divide="ignore", invalid="ignore"):
        sum_a, sum_b = a.T @ fb, fa.T @ b
        cov = a.T @ b - sum_a * sum_b / n
        var_a = (a * a).T @ fb - sum_a * sum_a / n
        var_b = fa.T @ (b * b) - sum_b * sum_b / n
        rho = cov / np.sqrt(var_a * var_b)
    rho[(n < min_shared) | ~(var_a > 1e-20) | ~(var_b > 1e-20) | ~np.isfinite(rho)] = np.nan
    return pd.DataFrame(np.clip(rho, -1.0, 1.0), index=left.columns, columns=right.columns)


# Daily returns a blended portfolio series should have above the minimum, so that a gap in a candidate's own history does not end the measurement
BLEND_SPARE_DAYS = 20


def _blended_holdings(in_base: Dict[str, Optional[pd.Series]], native: Dict[str, pd.Series], weights: Dict[str, float]) -> List[str]:
    """The holdings whose blended return covers enough shared days to measure against, decided on the held series alone so every caller gets the same set: those with a short history are left out, then the one that costs the most shared days, until the rest is long enough. Empty when they are too little of the portfolio."""
    held = pd.DataFrame({t: series for t, series in in_base.items() if series is not None and weights.get(t, 0) > 0}).sort_index()
    held = fill_closed_days(held, MAX_CARRIED_CLOSE_DAYS, native)
    minimum, window = MIN_MULTI_DAY_RETURNS + MULTI_DAY_WINDOW - 1, MULTI_DAY_LOOKBACK + MULTI_DAY_WINDOW - 1
    for needed in (minimum + BLEND_SPARE_DAYS, minimum):
        kept = list(held.columns)
        while measured_weights(weights, kept) is not None:
            shared, short = shared_window(held[kept], needed, window)
            if short:
                kept = [t for t in kept if t not in short]
            elif len(shared) >= needed:
                return kept
            else:
                recent = held[kept].tail(window)
                kept.remove(max(kept, key=lambda t: (len(recent.drop(columns=t).dropna()), -weights[t])))
    return []


def _base_returns_with_portfolio(native: Dict[str, pd.Series], holdings: List[Dict], calendar: Optional[pd.Index] = None) -> pd.DataFrame:
    """The native return series in the base currency, closed days filled (over `calendar` too when given), plus the weighted return of _blended_holdings() as _PORTFOLIO_COLUMN when enough of the portfolio can be measured."""
    converter = base_currency_converter(list(native))
    in_base = {t: converter.returns(t, series) for t, series in native.items()}
    daily = pd.DataFrame({t: series for t, series in in_base.items() if series is not None}).sort_index()
    if daily.empty:
        return daily
    if calendar is not None:
        daily = daily.reindex(daily.index.union(calendar))
    daily = fill_closed_days(daily, MAX_CARRIED_CLOSE_DAYS, native)
    weights, _ = _blend_weights(holdings, _blended_holdings(in_base, native, risky_weights(holdings)))
    if not weights.empty:
        # Blended after the fill, so a day on which only some exchanges traded keeps the moves of the others.
        daily[_PORTFOLIO_COLUMN] = daily[weights.index].mul(weights).sum(axis=1, skipna=False)
    return daily


def holdings_outside_portfolio_returns(scope: str) -> Dict[str, float]:
    """{holding: weight} of the priced-risk holdings that the scope's portfolio return series leaves out (history too short, none stored, or no exchange rate). Raises XRayScopeUnavailable like resolve_scope_holdings()."""
    holdings, _ = resolve_scope_holdings(scope)
    risky = {t: w for t, w in risky_weights(holdings).items() if w > 0}
    native = _cached_returns(list(risky)) if risky else {}
    converter = base_currency_converter(list(native))
    blended = _blended_holdings({t: converter.returns(t, series) for t, series in native.items()}, native, risky)
    return {t: w for t, w in risky.items() if t not in blended}


def scope_multi_day_returns(scope: str, calendar: pd.Index) -> Optional[pd.Series]:
    """The scope's weighted MULTI_DAY_WINDOW-day returns in the base currency, on the trading days of `calendar`; None when too little of the portfolio has enough stored returns. Raises XRayScopeUnavailable like resolve_scope_holdings()."""
    holdings, _ = resolve_scope_holdings(scope)
    held = list(risky_weights(holdings))
    daily = _base_returns_with_portfolio(_cached_returns(held), holdings, calendar) if held else pd.DataFrame()
    return multi_day_returns(daily[[_PORTFOLIO_COLUMN]])[_PORTFOLIO_COLUMN] if _PORTFOLIO_COLUMN in daily.columns else None


def candidate_correlations(scope: str, candidates: List[str]) -> Dict[str, Dict]:
    """Per candidate, from overlapping MULTI_DAY_WINDOW-day returns in the base currency: its correlation with the scope's weighted portfolio and with its most correlated holding, and `risk_vs_portfolio`, its sensitivity to the portfolio (under 1, a small purchase paid with new money lowers the portfolio's volatility). None (never 0.0) under MIN_MULTI_DAY_RETURNS shared returns, with no history or with no exchange rate. Reads stored price files only, never fetches. Raises XRayScopeUnavailable like resolve_scope_holdings()."""
    holdings, _ = resolve_scope_holdings(scope)
    daily_needed = MULTI_DAY_LOOKBACK + MULTI_DAY_WINDOW - 1
    held_native = _cached_returns(list(risky_weights(holdings)))
    returns = fetch_close_returns_from_parquet(candidates, read_only=True, tail=daily_needed + 1)
    present = [t for t in candidates if t in returns.columns]
    daily = _base_returns_with_portfolio({**held_native, **{t: returns[t].dropna() for t in present}}, holdings)
    multi_day = multi_day_returns(daily) if not daily.empty else daily
    left = multi_day[[t for t in present if t in multi_day.columns]]
    right = multi_day[[t for t in multi_day.columns if t == _PORTFOLIO_COLUMN or t in held_native]]
    rho = overlap_correlation_matrix(left, right, MIN_MULTI_DAY_RETURNS) if not left.empty and not right.empty else None
    result: Dict[str, Dict] = {}
    for ticker in candidates:
        row: Dict = {"corr_to_portfolio": None, "max_holding_corr": None, "max_holding_corr_with": None, "risk_vs_portfolio": None,
                     "history_days": int(returns[ticker].notna().sum()) if ticker in returns.columns else 0}
        if rho is not None and ticker in rho.index:
            measured = rho.loc[ticker].dropna()
            if _PORTFOLIO_COLUMN in measured.index:
                to_portfolio = float(measured.pop(_PORTFOLIO_COLUMN))
                shared = multi_day[[ticker, _PORTFOLIO_COLUMN]].dropna()
                row["corr_to_portfolio"] = round(to_portfolio, 3)
                row["risk_vs_portfolio"] = round(to_portfolio * float(shared[ticker].std() / shared[_PORTFOLIO_COLUMN].std()), 2)
            pairs = [(round(float(value), 3), symbol) for symbol, value in measured.items() if symbol != ticker]
            if pairs:
                row["max_holding_corr"], row["max_holding_corr_with"] = max(pairs)
        result[ticker] = row
    return result


def annualized_return(returns: pd.Series) -> float:
    """CAGR-style annualisation of a daily return series (252 trading days/year)."""
    return float((1 + returns).prod() ** (252 / len(returns)) - 1)


def excess_returns(returns: pd.Series, rf: float | pd.Series) -> pd.Series:
    """Daily returns above the daily share of the yearly risk-free rate (one rate, or one per date): the one series behind Sharpe, Sortino and Omega."""
    daily = rf / TRADING_DAYS
    return returns - (daily.reindex(returns.index) if isinstance(daily, pd.Series) else daily)


def sharpe_with_range(returns: pd.Series, rf: float | pd.Series) -> Tuple[Optional[float], Optional[List[float]]]:
    """Annualised Sharpe ratio (arithmetic mean over standard deviation of the excess returns) and its 95% range from Lo's (2002) standard error."""
    excess = excess_returns(returns, rf)
    deviation = float(excess.std())
    if not deviation > 1e-12:
        return None, None
    sharpe = float(excess.mean()) / deviation * np.sqrt(TRADING_DAYS)
    margin = 1.96 * np.sqrt(TRADING_DAYS / len(excess) * (1 + sharpe ** 2 / (2 * TRADING_DAYS)))
    return round(sharpe, 3), [round(sharpe - margin, 2), round(sharpe + margin, 2)]


def native_max_drawdown(returns: pd.Series) -> Tuple[float, pd.Series]:
    """Peak-to-trough max drawdown and the full dated drawdown series, derived from a daily
    return series and measured from the value before its first return — the only max-drawdown source available for built-in-account-only scopes
    (Ghostfolio's performance-chart endpoint has no equivalent for those)."""
    cumulative = (1 + returns).cumprod()
    running_max = cumulative.cummax().clip(lower=1.0)
    drawdown_series = cumulative / running_max - 1
    return float(drawdown_series.min()), drawdown_series



def _rec_item(
    category: str,
    current: float,
    min_val: Optional[float],
    max_val: Optional[float],
    unit: str = "%",
    covered_weight: Optional[float] = None,
) -> Optional[Dict]:
    """Build a single recommendation dict, or None if no bound is defined; covered_weight (share of value the figure rests on) is reported and named in the message only when below 1."""
    if min_val is None and max_val is None:
        return None

    pct_str = f"{round(current, 2)}{unit}"
    if max_val is not None and current > max_val:
        status = "exceeds"
        msg = f"The {category} contribution of your current investment ({pct_str}) exceeds {max_val}{unit}"
    elif min_val is not None and current < min_val:
        status = "below"
        msg = f"The {category} contribution of your current investment ({pct_str}) is below {min_val}{unit}"
    elif min_val is not None and max_val is not None:
        status = "within"
        msg = (
            f"The {category} contribution of your current investment ({pct_str}) "
            f"is within the range of {min_val}{unit} and {max_val}{unit}"
        )
    else:
        status = "ok"
        msg = f"The {category} contribution of your current investment ({pct_str}) meets the target"

    item = {
        "category": category,
        "current_value": round(current, 4),
        "status": status,
        "min": min_val,
        "max": max_val,
        "unit": unit,
        "message": msg,
    }
    if covered_weight is not None:
        item["covered_weight"] = round(covered_weight, 4)
        if covered_weight < 0.9999:
            item["message"] += f" (known for {covered_weight:.0%} of the value; holdings without a yield are not counted)"
    return item


def _generate_xray_recommendations(
    holdings: List[Dict],
    sector_allocation: List[Dict],
    asset_class_allocation: List[Dict],
    risk_metrics: Dict,
    concentration: Dict,
    income: Dict,
    targets: Dict,
) -> Dict[str, List[Dict]]:
    """Compare current allocations against configured targets and return recommendation messages."""

    result: Dict[str, List[Dict]] = {
        "market_development": [],
        "regional_clusters": [],
        "country_concentration": [],
        "sector": [],
        "asset_class": [],
        "concentration": [],
        "risk_metrics": [],
        "income": [],
    }

    dev_weight = 0.0
    em_weight = 0.0
    regional: Dict[str, float] = {}

    for h in holdings:
        h_weight = h.get("weight", 0.0)
        for country in h.get("countries") or []:
            code = (country.get("code") or "").upper()
            continent = country.get("continent") or ""
            c_weight = float(country.get("weight") or 0.0) * h_weight

            # Market development
            if code in _DEVELOPED_MARKET_CODES:
                dev_weight += c_weight
            elif code in _EMERGING_MARKET_CODES:
                em_weight += c_weight

            # Regional clusters
            if code == "JP":
                regional["Japan"] = regional.get("Japan", 0.0) + c_weight
            elif code in _APAC_CODES:
                regional["Asia-Pacific"] = regional.get("Asia-Pacific", 0.0) + c_weight
            elif continent == "North America":
                regional["North America"] = regional.get("North America", 0.0) + c_weight
            elif continent == "Europe":
                regional["Europe"] = regional.get("Europe", 0.0) + c_weight
            if code in _EMERGING_MARKET_CODES:
                regional["Emerging Markets"] = regional.get("Emerging Markets", 0.0) + c_weight

    md_targets = targets.get("market_development", {})
    for label, weight in [("Developed Markets", dev_weight * 100), ("Emerging Markets", em_weight * 100)]:
        t = md_targets.get(label, {})
        item = _rec_item(label, weight, t.get("min"), t.get("max"))
        if item:
            result["market_development"].append(item)

    rc_targets = targets.get("regional_clusters", {})
    for label, weight in regional.items():
        t = rc_targets.get(label, {})
        item = _rec_item(label, weight * 100, t.get("min"), t.get("max"))
        if item:
            result["regional_clusters"].append(item)
    result["regional_clusters"].sort(key=lambda x: x["current_value"], reverse=True)

    cc_targets = targets.get("country_concentration", {})
    country_totals = {c["name"]: c["weight"] for c in _country_allocation(holdings)}
    for country_name, t in cc_targets.items():
        weight = country_totals.get(country_name, 0.0) * 100
        item = _rec_item(country_name, weight, t.get("min"), t.get("max"))
        if item:
            result["country_concentration"].append(item)

    sector_targets = targets.get("sector_targets", {})
    sector_map = {s["name"].lower(): s["weight"] for s in sector_allocation}
    for sector_name, t in sector_targets.items():
        weight = sector_map.get(sector_name.lower(), 0.0) * 100
        if weight == 0.0 and t.get("min") is None:
            continue
        item = _rec_item(sector_name, weight, t.get("min"), t.get("max"))
        if item:
            result["sector"].append(item)

    ac_targets = targets.get("asset_class_targets", {})
    ac_map = {a["name"].lower(): a["weight"] for a in asset_class_allocation}
    for ac_name, t in ac_targets.items():
        weight = ac_map.get(ac_name.lower(), 0.0) * 100
        if weight == 0.0 and t.get("min") is None:
            continue
        item = _rec_item(ac_name, weight, t.get("min"), t.get("max"))
        if item:
            result["asset_class"].append(item)

    conc_t = targets.get("concentration_targets", {})
    hhi = concentration.get("hhi", 0.0) or 0.0
    top5 = concentration.get("top5_weight", 0.0) or 0.0
    top10 = concentration.get("top10_weight", 0.0) or 0.0
    max_pos = concentration.get("max_single_position", 0.0) or 0.0

    for label, val, min_v, max_v, unit in [
        ("Max Single Position", max_pos * 100, None, conc_t.get("max_single_position_pct"), "%"),
        ("Top-5 Concentration", top5 * 100, None, conc_t.get("top5_weight_max_pct"), "%"),
        ("Top-10 Concentration", top10 * 100, None, conc_t.get("top10_weight_max_pct"), "%"),
        ("Portfolio HHI", hhi, None, conc_t.get("hhi_max"), ""),
    ]:
        item = _rec_item(label, val, min_v, max_v, unit)
        if item:
            result["concentration"].append(item)

    rm_t = targets.get("risk_metric_targets", {})
    beta = risk_metrics.get("portfolio_beta")
    vol = risk_metrics.get("annualized_vol")
    drawdown = risk_metrics.get("max_drawdown")
    avg_corr = risk_metrics.get("avg_pairwise_correlation")

    if beta is not None:
        item = _rec_item("Portfolio Beta", beta, rm_t.get("portfolio_beta_min"), rm_t.get("portfolio_beta_max"), "")
        if item:
            result["risk_metrics"].append(item)
    if vol is not None:
        item = _rec_item("Annualised Volatility", vol * 100, None, rm_t.get("annualized_vol_max_pct"))
        if item:
            result["risk_metrics"].append(item)
    if drawdown is not None:
        item = _rec_item("Max Drawdown", abs(drawdown) * 100, None, rm_t.get("max_drawdown_max_pct"))
        if item:
            result["risk_metrics"].append(item)
    if avg_corr is not None:
        item = _rec_item("Average Correlation", avg_corr, None, rm_t.get("avg_correlation_max"), "")
        if item:
            result["risk_metrics"].append(item)

    inc_t = targets.get("income_targets", {})
    div_yield = income.get("weighted_dividend_yield")
    if div_yield is not None:
        item = _rec_item(
            "Dividend Yield", div_yield * 100, inc_t.get("dividend_yield_min_pct"), None,
            covered_weight=income.get("dividend_covered_weight", 1.0),
        )
        if item:
            result["income"].append(item)

    return result


def _psd_fix_corr(raw: List) -> List[List[float]]:
    """Sanitise a stored correlation matrix: null→0.0, diagonal→1.0, clip negative eigenvalues to 1e-8 (Higham nearest-PSD), re-normalise."""
    n = len(raw)
    arr = np.zeros((n, n), dtype=float)
    for i, row in enumerate(raw):
        for j, v in enumerate(row):
            if v is None or (isinstance(v, float) and not np.isfinite(v)):
                arr[i, j] = 0.0
            else:
                arr[i, j] = float(v)
    np.fill_diagonal(arr, 1.0)

    try:
        eigvals, eigvecs = np.linalg.eigh(arr)
    except np.linalg.LinAlgError:
        logger.warning("eigh failed on stored correlation matrix; using identity fallback.")
        return np.eye(n).tolist()

    if float(eigvals.min()) < 0:
        logger.debug(
            "Stored correlation matrix is non-PSD (min eigenvalue %.4f). "
            "Projecting to nearest valid matrix.",
            float(eigvals.min()),
        )
        eigvals = np.maximum(eigvals, 1e-8)
        arr = eigvecs @ np.diag(eigvals) @ eigvecs.T
        diag_sqrt = np.sqrt(np.diag(arr))
        diag_sqrt[diag_sqrt == 0] = 1.0
        arr = arr / np.outer(diag_sqrt, diag_sqrt)
        np.fill_diagonal(arr, 1.0)

    return arr.tolist()


def _asset_profile_map(tickers: List[str]) -> Dict[str, Dict]:
    if not tickers:
        return {}
    conn = None
    try:
        conn = get_connection()
        placeholders = ",".join("?" * len(tickers))
        rows = conn.execute(
            f"SELECT ticker, sector, country, quote_type FROM asset_profiles WHERE ticker IN ({placeholders})",
            tickers,
        ).fetchall()
        return {row["ticker"]: dict(row) for row in rows}
    except Exception as e:
        logger.error("X-ray asset_profiles lookup failed: %s", e)
        return {}
    finally:
        if conn:
            conn.close()


def _fund_composition_map(tickers: List[str]) -> Dict[str, Dict]:
    """stock_signals.top_holdings/sector_weightings for ETF/MUTUALFUND tickers — the fund look-through data blended into built-in holdings' sector/geographic exposure below."""
    if not tickers:
        return {}
    conn = None
    try:
        conn = get_connection()
        placeholders = ",".join("?" * len(tickers))
        rows = conn.execute(
            f"SELECT ticker, top_holdings, sector_weightings FROM stock_signals "
            f"WHERE ticker IN ({placeholders}) AND quote_type IN ('ETF', 'MUTUALFUND')",
            tickers,
        ).fetchall()
        return {row["ticker"]: dict(row) for row in rows}
    except Exception as e:
        logger.error("X-ray fund composition lookup failed: %s", e)
        return {}
    finally:
        if conn:
            conn.close()


def _fund_sector_breakdown(sector_weightings_json: Optional[str]) -> Optional[List[Dict]]:
    if not sector_weightings_json:
        return None
    try:
        raw = json.loads(sector_weightings_json)
    except (TypeError, ValueError):
        return None
    entries = [{"name": s["name"], "weight": float(s["weight"])} for s in raw if s.get("weight")]
    return entries or None


def _fund_geo_breakdown(top_holdings_json: Optional[str], underlying_profiles: Dict[str, Dict]) -> Optional[List[Dict]]:
    """Approximates a fund's country split from its top-10 holdings' own countries, rescaled to 100% of the resolvable subset — Yahoo has no direct country-breakdown field for funds."""
    if not top_holdings_json:
        return None
    try:
        raw = json.loads(top_holdings_json)
    except (TypeError, ValueError):
        return None

    country_weights: Dict[str, float] = {}
    for h in raw:
        profile = underlying_profiles.get(h.get("symbol"), {})
        country_name = profile.get("country")
        if not country_name or country_name == "Unknown":
            country_name = _suffix_country(h.get("symbol"))
        if not country_name:
            continue
        weight = float(h.get("weight") or 0)
        country_weights[country_name] = country_weights.get(country_name, 0.0) + weight

    total = sum(country_weights.values())
    if total <= 0:
        return None

    entries = []
    for country_name, weight in country_weights.items():
        code, continent = _country_code_continent(country_name)
        entries.append({"name": country_name, "code": code, "continent": continent, "weight": weight / total})
    return entries


def _builtin_account_holdings(account_id: Optional[int]) -> List[Dict]:
    # No Ghostfolio look-through data exists for built-in holdings — sector/country come from
    # asset_profiles as a single 100%-weight bucket per holding, unless a fund composition
    # breakdown is available below (ETF/MUTUALFUND tickers only).
    rows = market_values_for_xray(account_id)
    if not rows:
        return []
    tickers = [r["ticker"] for r in rows]
    profiles = _asset_profile_map(tickers)
    quoted_in = native_currencies(tickers)
    fund_composition = _fund_composition_map(tickers)

    underlying_symbols = set()
    for comp in fund_composition.values():
        if not comp.get("top_holdings"):
            continue
        try:
            underlying_symbols.update(
                h["symbol"] for h in json.loads(comp["top_holdings"]) if h.get("symbol")
            )
        except (TypeError, ValueError):
            continue
    underlying_profiles = _asset_profile_map(list(underlying_symbols)) if underlying_symbols else {}

    holdings: List[Dict] = []
    for r in rows:
        ticker = r["ticker"]
        # Treasury Bills have no real Yahoo listing — asset_profiles never has a row for them,
        # so they'd otherwise silently fall through to the "EQUITY" default below.
        if parse_tbill_buy_txn_id(ticker) is not None:
            asset_class = "CASH"
            sectors = [{"name": "Cash & Equivalents", "weight": 1.0}]
            countries = [{"name": "Cash & Equivalents", "code": "", "continent": "Cash & Equivalents", "weight": 1.0}]
        else:
            profile = profiles.get(ticker, {})
            asset_class = (profile.get("quote_type") or "EQUITY").upper()
            comp = fund_composition.get(ticker, {})

            sectors = _fund_sector_breakdown(comp.get("sector_weightings"))
            if sectors is None:
                sectors = [{"name": profile.get("sector") or "Unknown", "weight": 1.0}]

            countries = _fund_geo_breakdown(comp.get("top_holdings"), underlying_profiles)
            if countries is None:
                country_name = profile.get("country")
                code, continent = _country_code_continent(country_name)
                countries = [{"name": country_name or "Unknown", "code": code, "continent": continent, "weight": 1.0}]
        value = r["market_value"]
        quantity = r["shares"]
        holdings.append({
            "symbol": ticker,
            "name": r["company_name"] or ticker,
            "asset_class": asset_class,
            "asset_sub_class": "",
            "currency": normalize_currency_bucket(quoted_in.get(ticker) or r["currency"]) or "",
            "data_source": "YAHOO",
            "value": value,
            "investment": r["total_investment"],
            "quantity": quantity,
            "market_price": r["market_price"] or 0.0,
            "gross_perf": round(value - r["total_investment"], 2),
            "gross_perf_pct": round((value / r["total_investment"] - 1), 4) if r["total_investment"] else 0.0,
            "sectors": sectors,
            "countries": countries,
            "weight": 0.0,
        })
    return holdings


def _merge_holdings(primary: List[Dict], secondary: List[Dict]) -> List[Dict]:
    # Used to combine Ghostfolio + built-in account holdings for the "all" scope — same ticker
    # from both sources is summed (mirrors accounts_engine._merge_into's coexistence model).
    merged: Dict[str, Dict] = {h["symbol"]: dict(h) for h in primary}
    for h in secondary:
        sym = h["symbol"]
        if sym not in merged:
            merged[sym] = dict(h)
            continue
        existing = merged[sym]
        existing["value"] += h["value"]
        existing["investment"] += h["investment"]
        existing["quantity"] += h["quantity"]
        existing["gross_perf"] = existing["value"] - existing["investment"]
        existing["gross_perf_pct"] = (
            round(existing["gross_perf"] / existing["investment"], 4) if existing["investment"] else 0.0
        )
    return list(merged.values())


def _classify_scope(account_id: str, active_ids: List[str]) -> Tuple[List[str], Optional[int], bool]:
    # Returns (ghost_scope_ids, builtin_account_id, include_builtin) for the given account_id.
    # GHOSTFOLIO_ACCOUNTS.active is only ever populated when Ghostfolio is configured and
    # enabled (set via Settings → Ghostfolio discovery), so no separate enabled check is needed.
    if account_id == "all":
        return active_ids, None, True
    if account_id in active_ids:
        return [account_id], None, False
    suffix = account_id[len("acct:"):] if account_id.startswith("acct:") else ""
    if suffix.isascii() and suffix.isdecimal() and get_account(int(suffix)):
        return [], int(suffix), True
    raise XRayScopeUnavailable("unknown_scope")


def resolve_scope_holdings(account_id: str) -> Tuple[List[Dict], float]:
    """Canonical holdings resolver for any account scope — Ghostfolio (optional) + Built-in Accounts.

    account_id: "all" = every configured source; a Ghostfolio UUID = that account only;
    "acct:{id}" = that one built-in Trading account only (account_store namespacing convention).
    Returns (holdings with "weight" populated, total_value). Raises XRayScopeUnavailable if the
    id is not a known scope, the resolved scope has no holdings, or Ghostfolio is in scope but unreachable.
    """
    config = load_config()
    active_ids: List[str] = config.get("GHOSTFOLIO_ACCOUNTS", {}).get("active", [])
    ghost_scope_ids, builtin_account_id, include_builtin = _classify_scope(account_id, active_ids)

    ghost_holdings: List[Dict] = []
    if ghost_scope_ids:
        client = GhostfolioXRayClient()
        if not client.is_configured:
            raise XRayScopeUnavailable("ghostfolio_not_configured")
        if not client.authenticate():
            raise XRayScopeUnavailable("ghostfolio_auth_failed")
        ghost_holdings, _ = client.get_holdings(ghost_scope_ids)
        for h in ghost_holdings:
            h["from_ghostfolio"] = True

    builtin_holdings = _builtin_account_holdings(builtin_account_id) if include_builtin else []

    holdings = _merge_holdings(ghost_holdings, builtin_holdings)
    if not holdings:
        raise XRayScopeUnavailable("no_holdings")
    total_value = sum(h["value"] for h in holdings)
    for h in holdings:
        h["weight"] = h["value"] / total_value if total_value else 0.0

    return holdings, total_value


def assemble_xray_report(account_id: str) -> Dict:
    # Combines live Ghostfolio (Tier A) + built-in Trading accounts with SQLite risk cache (Tier C).
    config = load_config()
    base_currency: str = config.get("BASE_CURRENCY", "GBP")

    holdings, total_value = resolve_scope_holdings(account_id)

    holdings_sorted = sorted(holdings, key=lambda h: h["weight"], reverse=True)

    top5_weight = sum(h["weight"] for h in holdings_sorted[:5])
    top10_weight = sum(h["weight"] for h in holdings_sorted[:10])
    hhi = sum(h["weight"] ** 2 for h in holdings)

    sector_map: Dict[str, float] = {}
    for h in holdings:
        for sec in h.get("sectors") or []:
            name = sec.get("name") or "Unknown"
            sector_map[name] = (
                sector_map.get(name, 0.0) + float(sec.get("weight") or 0) * h["weight"]
            )
    sector_allocation = sorted(
        [{"name": k, "weight": round(v, 4)} for k, v in sector_map.items()],
        key=lambda x: x["weight"], reverse=True,
    )

    # --- Instrument type allocation (cache itype on h for reuse in payload) ------
    instrument_map: Dict[str, float] = {}
    for h in holdings:
        itype = _get_instrument_type(h["asset_class"], h["asset_sub_class"])
        h["_instrument_type"] = itype  # cached so holdings_payload doesn't recompute
        instrument_map[itype] = instrument_map.get(itype, 0.0) + h["weight"]
    asset_class_allocation = sorted(
        [{"name": k, "weight": round(v, 4)} for k, v in instrument_map.items()],
        key=lambda x: x["weight"], reverse=True,
    )

    geo_map: Dict[str, float] = {}
    for h in holdings:
        for country in h.get("countries") or []:
            continent = country.get("continent") or "Unknown"
            geo_map[continent] = (
                geo_map.get(continent, 0.0) + float(country.get("weight") or 0) * h["weight"]
            )
    geographic_allocation = sorted(
        [{"name": k, "weight": round(v, 4)} for k, v in geo_map.items()],
        key=lambda x: x["weight"], reverse=True,
    )

    country_allocation = _country_allocation(holdings)

    risk_cache: Dict[str, Dict] = {}
    corr_tickers: List[str] = []
    corr_matrix: List[List[float]] = []
    _raw_matrix: Optional[List] = None
    daily_corr: List[List[float]] = []
    cache_date: Optional[str] = None
    div_cache: Dict[str, Dict] = {}
    use_ghostfolio_cache = bool(load_config().get("GHOSTFOLIO_ENABLED")) and any(
        h.get("from_ghostfolio") for h in holdings_sorted
    )

    conn = None
    try:
        conn = get_connection()

        portfolio_symbols = [h["symbol"] for h in holdings_sorted]
        placeholders = ",".join("?" * len(portfolio_symbols))
        rows = conn.execute(
            f"SELECT ticker, beta, annualized_vol, last_updated "
            f"FROM xray_risk_cache WHERE benchmark = ? AND base_currency = ? AND ticker IN ({placeholders})",
            [BENCHMARK_SYMBOL, risk_currency()] + portfolio_symbols,
        ).fetchall()
        dates = []
        for row in rows:
            risk_cache[row["ticker"]] = {
                "beta": row["beta"],
                "vol": row["annualized_vol"],
            }
            if row["last_updated"]:
                dates.append(row["last_updated"])
        if dates:
            cache_date = max(dates)

        corr_row = conn.execute(
            "SELECT tickers_json, matrix_json, daily_matrix_json "
            "FROM xray_correlation_matrix WHERE benchmark = ? AND base_currency = ?",
            (BENCHMARK_SYMBOL, risk_currency()),
        ).fetchone()
        if corr_row:
            corr_tickers = json.loads(corr_row["tickers_json"])
            _raw_matrix = json.loads(corr_row["matrix_json"])
            daily_corr = json.loads(corr_row["daily_matrix_json"])

        if use_ghostfolio_cache:
            div_rows = conn.execute(
                "SELECT ticker, dividend_yield_pct, dividend_in_base_currency "
                "FROM xray_dividend_cache WHERE dividend_yield_pct IS NOT NULL"
            ).fetchall()
            div_cache = {
                row["ticker"]: {
                    "yield_pct": float(row["dividend_yield_pct"]),
                    "income": float(row["dividend_in_base_currency"] or 0),
                }
                for row in div_rows
            }
    except Exception as e:
        logger.error("X-ray DB read failed: %s", e)
        raise
    finally:
        if conn:
            conn.close()

    # --- PSD fix for stored correlation matrix -----------------------------------
    # Runs outside the DB try/except so numpy LinAlgError is never swallowed by
    # the "X-ray DB read failed" handler.
    if _raw_matrix is not None:
        corr_matrix = _psd_fix_corr(_raw_matrix)
        daily_corr = _psd_fix_corr(daily_corr)

    stock_yields = get_dividend_yields([h["symbol"] for h in holdings_sorted])
    for h in holdings_sorted:
        sym = h["symbol"]
        rc = risk_cache.get(sym, {})
        h["beta"] = 0.0 if parse_tbill_buy_txn_id(sym) is not None else rc.get("beta")
        h["vol"] = rc.get("vol")
        dc = div_cache.get(sym) if h.get("from_ghostfolio") else None
        if dc:
            h["dividend_yield_pct"] = dc["yield_pct"]
            h["dividend_income"] = dc["income"]
        else:
            y = stock_yields.get(sym)
            h["dividend_yield_pct"] = y
            h["dividend_income"] = h["value"] * y if y is not None else None

    # Weighted portfolio/benchmark return series, derived for THIS scope from per-ticker
    # cached series (xray_returns_cache) — works for any account scope.
    port_rets_series, _, series_warnings = get_scope_return_series(
        holdings_sorted, total_value, lookback=None
    )
    # Each holding's own last year, not the tail of the all-history window: a history that ended long ago would pull older days into it.
    year_rets, year_bench, _ = get_scope_return_series(holdings_sorted, total_value)
    return_days: Optional[int] = len(port_rets_series) if port_rets_series is not None else None

    # --- Data warnings (initialised early so risk blocks can append to it) ------
    data_warnings: List[str] = list(series_warnings)

    portfolio_beta: Optional[float] = None
    portfolio_vol: Optional[float] = None
    yearly_swing: Optional[float] = None
    var_95_1d: Optional[float] = None
    var_95_1d_undiversified: Optional[float] = None
    avg_pairwise_corr: Optional[float] = None
    max_pairwise_corr: Optional[float] = None

    risk_inputs, input_warnings = scope_risk_inputs(holdings_sorted)
    risky = risky_weights(holdings_sorted)
    recent_vol = risk_inputs.volatility(risky)
    weighted_corr = risk_inputs.weighted_correlation(risky)
    if recent_vol is not None:
        var_95_1d = round(recent_vol * Z_95 * total_value, 2)
        var_95_1d_undiversified = round(risk_inputs.undiversified_volatility(risky) * Z_95 * total_value, 2)
    input_warnings += risk_inputs.warnings(risky)
    data_warnings += [w for w in input_warnings if w not in data_warnings]

    beta_pairs = [(h["weight"], h["beta"]) for h in holdings_sorted if h.get("beta") is not None]
    beta_measured = any(h["symbol"] in risk_cache and h["beta"] is not None for h in holdings_sorted)
    if beta_measured or len(beta_pairs) == len(holdings_sorted):
        covered_weight = sum(w for w, _ in beta_pairs)
        portfolio_beta = round(sum(w * b for w, b in beta_pairs) / covered_weight, 3)

    # Portfolio vol = sqrt(w^T * Sigma * w), Sigma_ij = vol_i * vol_j * rho_ij (daily)
    holdings_by_symbol: Dict[str, Dict] = {h["symbol"]: h for h in holdings_sorted}
    if len(corr_tickers) >= 2 and corr_matrix:
        w_list: List[float] = []
        dv_list: List[float] = []
        for sym in corr_tickers:
            h_match = holdings_by_symbol.get(sym)
            w = h_match["weight"] if h_match else 0.0
            ann_vol = (risk_cache.get(sym) or {}).get("vol") or 0.0
            w_list.append(w)
            dv_list.append(ann_vol / np.sqrt(252) if ann_vol else 0.0)

        w_arr = np.array(w_list)
        dv_arr = np.array(dv_list)
        corr_arr = np.array(daily_corr)

        if np.any(dv_arr > 0) and np.sum(w_arr) > 0:
            sigma_daily = np.outer(dv_arr, dv_arr) * corr_arr
            port_var_daily = float(w_arr @ sigma_daily @ w_arr)
            if port_var_daily > 0:
                port_daily_vol = np.sqrt(port_var_daily)
                portfolio_vol = round(float(port_daily_vol * np.sqrt(252)), 4)
                shares, variance_if_sold = risk_shares(w_arr, sigma_daily)
                to_yearly_money = np.sqrt(252) * total_value
                yearly_swing = round(float(port_daily_vol * to_yearly_money), 2)
                for sym, share, var_if_sold in zip(corr_tickers, shares, variance_if_sold):
                    if sym in holdings_by_symbol and (risk_cache.get(sym) or {}).get("vol"):
                        holdings_by_symbol[sym]["risk_share"] = round(float(share), 6)
                        holdings_by_symbol[sym]["yearly_swing_if_sold"] = round(float(np.sqrt(var_if_sold) * to_yearly_money), 2)
                for h in holdings_sorted:
                    if parse_tbill_buy_txn_id(h["symbol"]) is not None:
                        h["risk_share"], h["yearly_swing_if_sold"] = 0.0, yearly_swing
            else:
                logger.warning(
                    "Portfolio variance <= 0 (non-PSD correlation matrix). "
                    "vol will be None. "
                    "Cause: pairwise returns had unequal overlapping periods."
                )
                data_warnings.append(
                    "Could not compute portfolio volatility: the cached correlation "
                    "matrix is non-positive-semidefinite (returns data has unequal overlapping "
                    "periods across holdings). Re-run the risk cache job to refresh."
                )

        current_syms = {h["symbol"] for h in holdings_sorted}
        active_indices = [
            i for i, t in enumerate(corr_tickers) if t in current_syms
        ]
        if len(active_indices) >= 2:
            measured = {
                (i, j): _measured_corr(_raw_matrix[i][j])
                for i in active_indices for j in active_indices if i != j
            }
            off_diag = [rho for rho in measured.values() if rho is not None]
            if off_diag:
                avg_pairwise_corr = round(float(np.mean(off_diag)), 3)
                max_pairwise_corr = round(float(np.max(off_diag)), 3)
            unmeasured = [
                (corr_tickers[i], corr_tickers[j]) for (i, j), rho in measured.items() if rho is None and i < j
            ]
            if unmeasured:
                data_warnings.append(_unmeasured_pairs_warning(unmeasured))

            for i in active_indices:
                sym = corr_tickers[i]
                h_match = holdings_by_symbol.get(sym)
                if h_match is None:
                    continue
                own_pairs = [
                    measured[(i, j)] for j in active_indices
                    if j != i and measured[(i, j)] is not None
                ]
                h_match["max_pairwise_correlation"] = round(float(np.max(own_pairs)), 3) if own_pairs else None
        for h in holdings_sorted:
            h.setdefault("max_pairwise_correlation", None)

    yield_known = [h for h in holdings_sorted if h.get("dividend_yield_pct") is not None]
    dividend_covered_weight = round(sum(h["weight"] for h in yield_known), 4)
    weighted_div_yield = round(sum(h["weight"] * h["dividend_yield_pct"] for h in yield_known), 4) if yield_known else None
    projected_annual_income = round(sum(h["dividend_income"] for h in yield_known), 2) if yield_known else None

    fx_map: Dict[str, float] = {}
    for h in holdings_sorted:
        ccy = (h.get("currency") or "").upper() or "UNKNOWN"
        fx_map[ccy] = fx_map.get(ccy, 0.0) + h["weight"]
    fx_exposure = sorted(
        [{"currency": k, "weight": round(v, 4)} for k, v in fx_map.items()],
        key=lambda x: x["weight"], reverse=True,
    )

    currency_look_through = _currency_look_through(holdings_sorted)

    historical_var_95_1d: Optional[float] = None
    cvar_95_1d: Optional[float] = None
    tracking_error: Optional[float] = None
    annual_return: Optional[float] = None
    sharpe_ratio: Optional[float] = None
    sharpe_range: Optional[List[float]] = None
    calmar_ratio: Optional[float] = None
    history_max_drawdown: Optional[float] = None
    skewness: Optional[float] = None
    excess_kurtosis: Optional[float] = None
    max_drawdown: Optional[float] = None

    try:
        import scipy.stats as _stats
        if year_rets is not None:
            pr = np.array(year_rets)

            var_threshold = float(np.percentile(pr, 5))
            historical_var_95_1d = round(abs(var_threshold) * total_value, 2)
            tail = pr[pr <= var_threshold]
            if len(tail) > 0:
                cvar_95_1d = round(abs(float(tail.mean())) * total_value, 2)

            skewness = round(float(_stats.skew(pr)), 3)
            excess_kurtosis = round(float(_stats.kurtosis(pr)), 3)  # Fisher = excess

            max_drawdown = round(native_max_drawdown(year_rets)[0], 4)

            active_rets = pr - np.array(year_bench)
            tracking_error = round(float(active_rets.std() * np.sqrt(252)), 4)
        elif risk_cache:
            data_warnings.append(
                "Historical VaR, CVaR, max drawdown, tracking error and skewness need at least "
                f"{MIN_RETURN_DAYS} overlapping cached trading days across this scope's holdings — not yet available. "
                "Wait for the next nightly risk cache run, or trigger it from Settings → Scheduler."
            )

        if port_rets_series is not None and len(port_rets_series) >= MIN_ANNUALISED_RETURNS:
            annual_return = round(annualized_return(port_rets_series), 4)
            history_max_drawdown = round(native_max_drawdown(port_rets_series)[0], 4)
            short_rates, rate_note = short_rates_on(port_rets_series.index)
            sharpe_ratio, sharpe_range = sharpe_with_range(port_rets_series, short_rates)
            if rate_note:
                data_warnings.append(rate_note)
            if history_max_drawdown < 0:
                calmar_ratio = round(annual_return / abs(history_max_drawdown), 3)

    except Exception as e:
        logger.warning("Portfolio return stats computation failed: %s", e)

    if not risk_cache:
        from scheduling.scheduler_engine import next_run_text

        next_run = next_run_text("xray_risk_cache_job")
        data_warnings.append(
            "Risk metrics (beta, volatility, correlation) are not yet available. "
            "Trigger the X-ray risk cache job from Settings → Scheduler"
            + (f", or wait for the next scheduled run ({next_run})." if next_run else ".")
        )
    elif cache_date:
        try:
            days_old = (
                datetime.datetime.now(datetime.timezone.utc).date() - datetime.date.fromisoformat(cache_date)
            ).days
            if days_old > 3:
                data_warnings.append(
                    f"Risk metrics are {days_old} days old — "
                    "the scheduler may not have run recently."
                )
        except Exception:
            logger.debug("Could not compute risk cache age, skipping staleness check", exc_info=True)
    price_note = risk_price_note(h["symbol"] for h in holdings_sorted)
    if price_note:
        data_warnings.append(price_note)
    ignored_tickers = ignored_tickers_set(load_config())
    uncovered = [
        h["symbol"] for h in holdings_sorted
        if h.get("beta") is None and risk_cache and not is_excluded_from_yahoo_fetch(h["symbol"], ignored_tickers)
    ]
    if uncovered:
        data_warnings.append(
            f"{len(uncovered)} holding(s) without a beta "
            f"(added since the last run, or fewer than {MIN_MULTI_DAY_RETURNS} {MULTI_DAY_WINDOW}-day returns): "
            + ", ".join(uncovered[:5])
            + (" …" if len(uncovered) > 5 else "")
        )

    holdings_payload = [
        {
            "symbol": h["symbol"],
            "name": h["name"],
            "weight": round(h["weight"], 4),
            "value": round(h["value"], 2),
            "asset_class": h["asset_class"],
            "asset_sub_class": h["asset_sub_class"],
            "instrument_type": h.get("_instrument_type") or _get_instrument_type(h["asset_class"], h["asset_sub_class"]),
            "currency": h["currency"],
            "gross_perf": round(h["gross_perf"], 2),
            "gross_perf_pct": round(h["gross_perf_pct"] * 100, 2),
            "sectors": h["sectors"],
            "countries": h["countries"],
            "beta": round(h["beta"], 3) if h.get("beta") is not None else None,
            "vol": round(h["vol"], 4) if h.get("vol") is not None else None,
            "dividend_yield_pct": h.get("dividend_yield_pct"),
            "dividend_income": h.get("dividend_income"),
            "risk_share": h.get("risk_share"),
            "yearly_swing_if_sold": h.get("yearly_swing_if_sold"),
            "max_pairwise_correlation": h.get("max_pairwise_correlation"),
        }
        for h in holdings_sorted
    ]

    xray_targets = load_config().get("XRAY_TARGETS", {})
    recommendations = _generate_xray_recommendations(
        holdings=holdings,
        sector_allocation=sector_allocation,
        asset_class_allocation=asset_class_allocation,
        risk_metrics={
            "portfolio_beta": portfolio_beta,
            "annualized_vol": portfolio_vol,
            "max_drawdown": max_drawdown,
            "avg_pairwise_correlation": avg_pairwise_corr,
            "max_pairwise_correlation": max_pairwise_corr,
        },
        concentration={
            "hhi": hhi,
            "top5_weight": top5_weight,
            "top10_weight": top10_weight,
            "max_single_position": max(h["weight"] for h in holdings) if holdings else 0.0,
        },
        income={"weighted_dividend_yield": weighted_div_yield, "dividend_covered_weight": dividend_covered_weight},
        targets=xray_targets,
    )

    report = {
        "account_id": account_id,
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "portfolio_total_value": round(total_value, 2),
        "portfolio_total_investment": round(sum(h["investment"] for h in holdings_sorted), 2),
        "base_currency": base_currency,
        "holdings": holdings_payload,
        "concentration": {
            "hhi": round(hhi, 4),
            "top5_weight": round(top5_weight, 4),
            "top10_weight": round(top10_weight, 4),
            "amber_threshold": AMBER_THRESHOLD,
            "red_threshold": RED_THRESHOLD,
        },
        "sector_allocation": sector_allocation,
        "asset_class_allocation": asset_class_allocation,
        "geographic_allocation": geographic_allocation,
        "country_allocation": country_allocation,
        "risk_metrics": {
            "portfolio_beta": portfolio_beta,
            "annualized_vol": portfolio_vol,
            "max_drawdown": max_drawdown,
            "var_95_1d": var_95_1d,
            "var_95_1d_undiversified": var_95_1d_undiversified,
            "historical_var_95_1d": historical_var_95_1d,
            "cvar_95_1d": cvar_95_1d,
            "weighted_correlation": round(weighted_corr, 3) if weighted_corr is not None else None,
            "fund_contents_unknown": risk_inputs.contents_unknown,
            "risk_input_warnings": input_warnings,
            "avg_pairwise_correlation": avg_pairwise_corr,
            "max_pairwise_correlation": max_pairwise_corr,
            "tracking_error": tracking_error,
            "annualized_return": annual_return,
            "sharpe_ratio": sharpe_ratio,
            "sharpe_range": sharpe_range,
            "calmar_ratio": calmar_ratio,
            "history_max_drawdown": history_max_drawdown,
            "return_days": return_days,
            "skewness": skewness,
            "excess_kurtosis": excess_kurtosis,
            "benchmark": BENCHMARK_SYMBOL,
            "lookback_days": LOOKBACK_DAYS,
            "cache_date": cache_date,
        },
        "income": {
            "weighted_dividend_yield": weighted_div_yield,
            "projected_annual_income": projected_annual_income,
            "dividend_covered_weight": dividend_covered_weight,
        },
        "yearly_swing": yearly_swing,
        "fx_exposure": fx_exposure,
        "currency_look_through": currency_look_through,
        "correlation_matrix": {
            "tickers": corr_tickers,
            "matrix": corr_matrix,
        },
        "tooltips": XRAY_TOOLTIPS,
        "data_warnings": data_warnings,
        "price_note": price_note,
        "recommendations": recommendations,
    }
    return sanitize_floats(report)
