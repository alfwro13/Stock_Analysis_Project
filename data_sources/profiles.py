"""Company profiles (sector, industry, country, summary) for shares Yahoo leaves blank: asked of LSE Data, then finviz (US), once per ticker by the Fundamentals Data Profiler and kept in source_profiles, so every later profile write refills its blanks without a call."""
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Dict, Optional

from constants import DATA_SOURCE_PROFILE_RECHECK_DAYS, DATA_SOURCE_REDIRECT_RETRY_DAYS
from data_sources import finviz, lsedata
from data_sources.registry import ADAPTERS, PROFILE_ORDER, market_of
from data_sources.symbol_checks import names_agree
from data_sources.types import Fetched
from db import data_source_stores as stores
from db import data_sources as store
from helpers.fundamentals_helpers import yahoo_country_name, yahoo_industry_name, yahoo_sector_name
from time_engine import parse_stored_utc

logger = logging.getLogger(__name__)

FIELDS = ("sector", "industry", "country", "business_summary")
COMMODITIES = "Commodities"
_FUND_TYPES = ("ETF", "MUTUALFUND")
_FINVIZ_ETF = "Exchange Traded Fund"
# A fund of mining shares or with "physical replication" is no commodity, so the summary counts only when it says so outright.
_COMMODITY_NAME = re.compile(r"^(?!.*\b(miners?|mining|producers?|equity|equities)\b).*(commodit|\bETC\b|\b(precious metals|gold|silver|platinum|palladium|copper|crude|natural gas)\b)", re.IGNORECASE)
_COMMODITY_SUMMARY = re.compile(r"exchange[- ]traded commodit|\bETC\b|commodity futures", re.IGNORECASE)


def _lsedata_profile(ticker: str) -> Optional[dict]:
    row = lsedata.ADAPTER.company_profile(ticker)
    if not row:
        return row
    name, summary = row.get("company_name"), row.get("description")
    profile = {
        "name": name, "sector": yahoo_sector_name(row.get("sector")), "industry": yahoo_industry_name(row.get("industry")),
        "country": yahoo_country_name(row.get("country")), "business_summary": summary,
    }
    if row.get("is_etf") == "1":
        # The vendor files every exchange-traded product under Financial Services / Asset Management; Yahoo types London's commodity products as shares.
        profile["sector"] = COMMODITIES if _COMMODITY_NAME.search(name or "") or _COMMODITY_SUMMARY.search(summary or "") else None
        profile["industry"] = None
    return profile


def _finviz_profile(ticker: str) -> Optional[dict]:
    try:
        page = finviz.quote_page(ticker)
    except ValueError:
        return {}
    if page is None:
        return None
    if not page.found:
        return {}
    found = page.classification
    is_etf = found["industry"] == _FINVIZ_ETF
    return {
        "name": found["company"], "sector": None if is_etf else found["sector"], "industry": None if is_etf else found["industry"],
        "country": found["country"], "business_summary": page.description,
    }


_FETCHERS = {lsedata.SOURCE: _lsedata_profile, finviz.SOURCE: _finviz_profile}


def collect(ticker: str, company_name: Optional[str], now: Optional[datetime] = None) -> Optional[bool]:
    """Asks the sources in order until one knows the ticker's sector (job threads only: the calls are paced) and stores its answer; True when a profile was stored, False when every source answered without one (asked again after DATA_SOURCE_PROFILE_RECHECK_DAYS), None when a source was off or failed, so the ticker stays due (a profile without a sector is kept only when every source was asked)."""
    seen_at = store.utc_stamp(now or datetime.now(timezone.utc))
    best, complete = None, True
    for source in PROFILE_ORDER[market_of(ticker)]:
        if source not in _FETCHERS:
            continue
        profile = None if ADAPTERS[source].unavailable() else _FETCHERS[source](ticker)
        if profile is None:
            complete = False
            continue
        if not any(profile.get(field) for field in FIELDS):
            continue
        if not names_agree(profile["name"], company_name):
            logger.info("%s profile of %s not used: it names %s, not %s", source, ticker, profile["name"], company_name)
            continue
        best = best or (source, profile)
        if profile["sector"]:
            best = (source, profile)
            break
    if not complete and not (best and best[1]["sector"]):
        return None
    if best is None:
        stores.save_profile(ticker, None, seen_at, {})
        return False
    stores.save_profile(ticker, best[0], seen_at, {field: best[1].get(field) or None for field in FIELDS})
    return True


def due(ticker: str, stored: Optional[dict], now: datetime, redirected_at: Optional[str] = None) -> bool:
    """`redirected_at`: when finviz's quote page for the ticker last redirected; the ticker is not asked again for DATA_SOURCE_REDIRECT_RETRY_DAYS."""
    if len(PROFILE_ORDER[market_of(ticker)]) < 2:
        return False
    if redirected_at and now - parse_stored_utc(redirected_at) < timedelta(days=DATA_SOURCE_REDIRECT_RETRY_DAYS):
        return False
    if stored is None:
        return True
    return stored["source"] is None and now - parse_stored_utc(stored["fetched_at"]) >= timedelta(days=DATA_SOURCE_PROFILE_RECHECK_DAYS)


def any_source_available(ticker: str) -> bool:
    return any(not ADAPTERS[source].unavailable() for source in PROFILE_ORDER[market_of(ticker)] if source in _FETCHERS)


def fill_blank(ticker: str, quote_type: Optional[str], values: Dict[str, Optional[str]]) -> Dict[str, Fetched]:
    """Each given profile field with its source: Yahoo's value, else the stored profile's (never a fetch). Funds keep Yahoo's answer: their sector is the fund category."""
    now = datetime.now(timezone.utc).timestamp()
    resolved = {field: Fetched(value=value or None, source="yahoo", fetched_at=now) for field, value in values.items()}
    blank = [field for field, value in values.items() if not value]
    if not blank or quote_type in _FUND_TYPES:
        return resolved
    stored = stores.profile(ticker)
    if stored is None or stored["source"] is None:
        return resolved
    fetched_at = parse_stored_utc(stored["fetched_at"]).timestamp()
    resolved.update({field: Fetched(value=stored[field], source=stored["source"], fetched_at=fetched_at) for field in blank if stored[field]})
    return resolved
