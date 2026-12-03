import html
import json
import math
import re
import time
import random
import logging
import argparse
import requests
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, Dict, Iterable, List, Tuple
from urllib.parse import quote
from db.connection import write_or_defer
from db.database import get_connection
from db.helpers import get_portfolio_watchlist_tickers
from config import load_config
from constants import (
    FREETRADE_ENRICH_MAX_FAILURES, FREETRADE_ENRICH_PAUSE_SECONDS, FREETRADE_ENRICH_REFRESH_DAYS,
    FREETRADE_IGNORED_COUNTRIES, FREETRADE_SITEMAP_MIN_SHARE,
)
from outbound_fetch_helpers import fetch_body
from yahoo_engine import yahoo_engine
from universe.profile_engine import load_blacklist

logger = logging.getLogger(__name__)

FREETRADE_SITEMAP_URL = "https://web.freetrade.io/sitemap.xml"
FREETRADE_INSTRUMENT_URL = "https://web.freetrade.io/universe/{country}/{symbol}"
ISIN_CACHE_PATH = Path("data/isin_ticker_cache.json")

_FETCH_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; portfolio-dashboard)", "Accept-Encoding": "gzip"}
_FETCH_MAX_BYTES = 4 * 1024 * 1024
_SITEMAP_ENTRY = re.compile(r"<loc>https://web\.freetrade\.io/universe/([A-Z]{2})/([^<]+)</loc>")
_ISIN = re.compile(r"[A-Z]{2}[A-Z0-9]{9}\d")
_COUNTRY_MICS = {"US": "XNAS", "GB": "XLON"}
_FLIGHT_CHUNK = re.compile(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)')
_INSTRUMENT_MARKER = '"instrument":{"__typename":"UnauthenticatedInstrument"'
_ASSET_CLASS_QUOTE_TYPES = {"EQUITY": "EQUITY", "ETF": "ETF", "MUTUAL_FUND": "MUTUALFUND"}
_BLOCKED_STATUSES = {403, 429}
_FREQUENCY_DAYS_PER_WEEK = {"mon-fri": 5, "sat,sun": 2, "weekends": 2, "*": 7}

FreetradePages = Dict[str, Tuple[str, str]]


def load_isin_cache() -> Dict[str, str]:
    if ISIN_CACHE_PATH.exists():
        try:
            with open(ISIN_CACHE_PATH, 'r') as f:
                return json.load(f)
        except Exception as e:
            logger.error("Failed to load ISIN cache: %s", e)
    return {}

def save_isin_cache(cache_dict: Dict[str, str]) -> None:
    try:
        ISIN_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(ISIN_CACHE_PATH, 'w') as f:
            json.dump(cache_dict, f, indent=4)
    except Exception as e:
        logger.error("Failed to save ISIN cache: %s", e)

def resolve_ticker(symbol: str, isin: Optional[str], mic: str, cache_dict: Dict[str, str], ft_config: Dict) -> Tuple[Optional[str], bool]:
    # Trailing periods are stripped (RR. and BP. would become RR..L); internal dots become hyphens
    # because Yahoo uses them for share classes on every exchange (BRK.B -> BRK-B, BT.A -> BT-A.L).
    ft_symbol = str(symbol).strip().rstrip('.').replace('.', '-')
    mic = str(mic).strip().upper()

    us_mics = ft_config.get("US_MICS", [])
    exchanges = ft_config.get("EXCHANGES", {})

    if mic == "MUTUAL_FUND_EXCHANGE":
        if isinstance(isin, str) and isin.strip():
            isin = isin.strip()
            if isin in cache_dict:
                return cache_dict[isin], True

            try:
                time.sleep(random.uniform(0.3, 0.7))
                resolved_symbol = yahoo_engine.search_by_isin(isin)
                if resolved_symbol:
                    cache_dict[isin] = resolved_symbol
                    return resolved_symbol, True
            except Exception:
                logger.debug("ISIN lookup failed for %s, using fallback symbol", isin, exc_info=True)

        return ft_symbol + ".L", True

    if mic in us_mics:
        return ft_symbol.upper(), True

    if mic not in exchanges:
        return None, False

    return ft_symbol + ".L", True


def parse_sitemap(xml: str) -> List[Tuple[str, str]]:
    return [(country, html.unescape(symbol).strip()) for country, symbol in _SITEMAP_ENTRY.findall(xml)]


def sitemap_mic(country: str, symbol: str) -> Optional[str]:
    """The sitemap carries only country and symbol; Freetrade lists UK funds under their ISIN, so an ISIN-shaped GB symbol is a fund."""
    if country == "GB" and _ISIN.fullmatch(symbol):
        return "MUTUAL_FUND_EXCHANGE"
    return _COUNTRY_MICS.get(country)


def _fetch_sitemap() -> List[Tuple[str, str]]:
    entries = parse_sitemap(fetch_body(FREETRADE_SITEMAP_URL, _FETCH_HEADERS, max_bytes=_FETCH_MAX_BYTES))
    if not entries:
        raise RuntimeError("The Freetrade sitemap listed no instruments.")
    return entries


def _resolve_entries(entries: Iterable[Tuple[str, str]], ft_config: Dict) -> Tuple[Dict[str, tuple], set]:
    """Maps each covered, non-blacklisted sitemap entry to ticker -> (country, symbol, exchange label, quote type)."""
    cache_dict = load_isin_cache()
    blacklist = load_blacklist()
    us_mics = ft_config.get("US_MICS", [])
    resolved: Dict[str, tuple] = {}
    unmapped = set()
    for i, (country, symbol) in enumerate(entries, start=1):
        mic = sitemap_mic(country, symbol)
        if mic is None:
            if country not in FREETRADE_IGNORED_COUNTRIES:
                unmapped.add(country)
            continue
        isin = symbol if mic == "MUTUAL_FUND_EXCHANGE" else None
        ticker, is_mapped = resolve_ticker(symbol, isin, mic, cache_dict, ft_config)
        if not is_mapped or ticker in blacklist:
            continue
        label = "US Equities" if mic in us_mics else ft_config.get("EXCHANGES", {}).get(mic, {}).get("ui_name", mic)
        quote_type = "MUTUALFUND" if mic == "MUTUAL_FUND_EXCHANGE" else "EQUITY"
        resolved[ticker] = (country, symbol, label, quote_type)
        if i % 500 == 0:
            save_isin_cache(cache_dict)
    save_isin_cache(cache_dict)
    return resolved, unmapped


def _pages(resolved: Dict[str, tuple]) -> "FreetradePages":
    return {ticker: (country, symbol) for ticker, (country, symbol, _, _) in resolved.items()}


def sync_freetrade_universe(country: Optional[str] = None, limit: Optional[int] = None) -> Dict:
    """Flags every instrument the Freetrade sitemap lists as is_freetrade; returns the counts and the page map for enrichment."""
    logger.info("Starting Freetrade Universe Sync from the sitemap...")
    entries = _fetch_sitemap()
    if country:
        entries = [e for e in entries if e[0] == country.strip().upper()]
    if limit:
        entries = entries[:limit]
    partial = bool(country or limit)

    resolved, unmapped = _resolve_entries(entries, load_config().get("FREETRADE_MAPPINGS", {}))
    if unmapped:
        logger.warning("Freetrade sitemap markets not covered and skipped: %s", sorted(unmapped))
    if not resolved:
        raise RuntimeError("The Freetrade sitemap listed no instruments on covered markets.")

    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        known = {r[0] for r in cursor.execute("SELECT ticker FROM market_universe WHERE is_freetrade = 1")}
        if not partial and len(resolved) < len(known) * FREETRADE_SITEMAP_MIN_SHARE:
            raise RuntimeError(
                f"The Freetrade sitemap listed {len(resolved)} covered instruments against {len(known)} flagged now; "
                "it looks incomplete, so no Freetrade flags were changed."
            )
        if not partial:
            # Soft reset instead of DELETE keeps the is_index flags the Wikipedia import set.
            cursor.execute("UPDATE market_universe SET is_freetrade = 0 WHERE is_freetrade = 1")
        cursor.executemany(
            """
            INSERT INTO market_universe (ticker, is_freetrade, exchange, quote_type)
            VALUES (?, 1, ?, ?)
            ON CONFLICT(ticker) DO UPDATE SET
                is_freetrade = 1,
                exchange = excluded.exchange,
                quote_type = COALESCE(market_universe.quote_type, excluded.quote_type)
            """,
            [(ticker, label, quote_type) for ticker, (_, _, label, quote_type) in resolved.items()],
        )
        conn.commit()
    except Exception:
        if conn:
            conn.rollback()
        raise
    finally:
        if conn:
            conn.close()

    new_count = len(set(resolved) - known)
    logger.info("Synced %s Freetrade instruments (%s newly listed).", len(resolved), new_count)
    return {"listed": len(resolved), "new": new_count, "pages": _pages(resolved)}


def parse_instrument_page(page: str) -> Optional[Dict]:
    """Reads the instrument record Freetrade embeds in its page's React Server Components payload; None when absent."""
    try:
        flight = "".join(json.loads(chunk) for chunk in _FLIGHT_CHUNK.findall(page))
    except ValueError:
        return None
    start = flight.find(_INSTRUMENT_MARKER)
    if start < 0:
        return None
    try:
        record, _ = json.JSONDecoder().raw_decode(flight, start + len('"instrument":'))
    except ValueError:
        return None
    name = record.get("name") or {}
    long_name, subtitle, kiid = name.get("long"), record.get("subtitle"), record.get("kiid")
    isin = record.get("id")
    return {
        "isin": isin if isinstance(isin, str) and _ISIN.fullmatch(isin) else None,
        "company_name": long_name.strip() if isinstance(long_name, str) and long_name.strip() else None,
        "subtitle": subtitle.strip() if isinstance(subtitle, str) and subtitle.strip() else None,
        "kiid_url": kiid.strip() if isinstance(kiid, str) and kiid.strip().lower().startswith("https://") else None,
        "quote_type": _ASSET_CLASS_QUOTE_TYPES.get(record.get("assetClass")),
    }


def _save_enrichment(ticker: str, details: Dict) -> None:
    enriched_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    def write() -> None:
        conn = None
        try:
            conn = get_connection()
            conn.execute(
                """
                UPDATE market_universe SET
                    isin = ?, freetrade_subtitle = ?, freetrade_url = ?,
                    quote_type = COALESCE(?, quote_type),
                    company_name = COALESCE(company_name, ?),
                    freetrade_enriched_at = ?
                WHERE ticker = ?
                """,
                (details["isin"], details["subtitle"], details["kiid_url"], details["quote_type"],
                 details["company_name"], enriched_at, ticker),
            )
            conn.commit()
        finally:
            if conn:
                conn.close()

    write_or_defer(f"Freetrade details for {ticker}", write)


def _enrichment_rows() -> List[Tuple[str, Optional[str]]]:
    conn = None
    try:
        conn = get_connection()
        return [(r[0], r[1]) for r in conn.execute(
            "SELECT ticker, freetrade_enriched_at FROM market_universe WHERE is_freetrade = 1"
        )]
    finally:
        if conn:
            conn.close()


def _utc_stamp(delta: timedelta) -> str:
    return (datetime.now(timezone.utc) - delta).strftime("%Y-%m-%d %H:%M:%S")


def _is_due(enriched_at: Optional[str], cutoff: str) -> bool:
    return enriched_at is None or enriched_at < cutoff


def enrichment_queue() -> List[str]:
    """Due Freetrade instruments in fetch order: Portfolio/Watchlist first, then never enriched, then oldest."""
    cutoff = _utc_stamp(timedelta(days=FREETRADE_ENRICH_REFRESH_DAYS))
    priority = set(get_portfolio_watchlist_tickers())
    due = [(t, at) for t, at in _enrichment_rows() if _is_due(at, cutoff)]
    due.sort(key=lambda r: (r[0] not in priority, r[1] is not None, r[1] or "", r[0]))
    return [t for t, _ in due]


def enrichment_schedule() -> Dict:
    cfg = load_config().get("SCHEDULING", {}).get("FREETRADE_SYNC", {})
    return {
        "enabled": bool(cfg.get("ENABLED") and cfg.get("ENRICH_ENABLED")),
        "batch_size": int(cfg.get("BATCH_SIZE") or 0),
        "days_per_week": _FREQUENCY_DAYS_PER_WEEK.get(cfg.get("FREQUENCY", "mon-fri"), 5),
    }


def enrichment_breakdown() -> Dict[str, Optional[int]]:
    """Settings tiles for Freetrade Data Enrichment plus runs/days to clear (days None when unscheduled)."""
    schedule = enrichment_schedule()
    cutoff = _utc_stamp(timedelta(days=FREETRADE_ENRICH_REFRESH_DAYS))
    day_ago = _utc_stamp(timedelta(days=1))
    rows = _enrichment_rows()
    pending = sum(1 for _, at in rows if _is_due(at, cutoff))
    breakdown: Dict[str, Optional[int]] = {
        "eligible_count": len(rows),
        "enriched_count": sum(1 for _, at in rows if at is not None),
        "stale_count": sum(1 for _, at in rows if at is not None and at < cutoff),
        "pending_count": pending,
        "refreshed_24h_count": sum(1 for _, at in rows if at is not None and at >= day_ago),
        "batch_size": schedule["batch_size"],
        "runs_to_clear": 0,
        "days_to_clear": None,
        "refresh_days": FREETRADE_ENRICH_REFRESH_DAYS,
    }
    if schedule["batch_size"] > 0:
        runs = math.ceil(pending / schedule["batch_size"])
        breakdown["runs_to_clear"] = runs
        if schedule["enabled"]:
            breakdown["days_to_clear"] = math.ceil(runs * 7 / schedule["days_per_week"])
    return breakdown


def enrich_freetrade_instruments(pages: Optional[FreetradePages] = None, batch_size: Optional[int] = None) -> Dict:
    """Fetches due instruments' Freetrade pages one at a time with long pauses; a block or repeated failures end the run early."""
    if batch_size is None:
        batch_size = enrichment_schedule()["batch_size"]
    if pages is None:
        pages = _pages(_resolve_entries(_fetch_sitemap(), load_config().get("FREETRADE_MAPPINGS", {}))[0])
    queue = [t for t in enrichment_queue() if t in pages][:max(batch_size, 0)]
    summary = {"queued": len(queue), "enriched": 0, "failed": 0, "stopped": None}
    failures = 0
    for i, ticker in enumerate(queue):
        if i:
            time.sleep(random.uniform(*FREETRADE_ENRICH_PAUSE_SECONDS))
        country, symbol = pages[ticker]
        url = FREETRADE_INSTRUMENT_URL.format(country=country, symbol=quote(symbol, safe=""))
        details = None
        try:
            details = parse_instrument_page(fetch_body(url, _FETCH_HEADERS, max_bytes=_FETCH_MAX_BYTES))
        except requests.HTTPError as e:
            status = e.response.status_code if e.response is not None else None
            if status in _BLOCKED_STATUSES:
                summary["stopped"] = f"Freetrade answered HTTP {status}"
                break
            if status == 404:
                logger.info("Freetrade page for %s is gone (HTTP 404); skipped.", ticker)
                continue
            logger.warning("Freetrade page for %s failed: HTTP %s", ticker, status)
        except Exception as e:
            logger.warning("Freetrade page for %s failed: %s", ticker, type(e).__name__)
        if details is None:
            summary["failed"] += 1
            failures += 1
            if failures >= FREETRADE_ENRICH_MAX_FAILURES:
                summary["stopped"] = f"{failures} Freetrade pages in a row failed or had no instrument record"
                break
            continue
        failures = 0
        _save_enrichment(ticker, details)
        summary["enriched"] += 1
    logger.info("Freetrade Data Enrichment: %s enriched, %s failed of %s queued%s.", summary["enriched"],
                summary["failed"], summary["queued"], f"; stopped: {summary['stopped']}" if summary["stopped"] else "")
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Freetrade Universe Sync (sitemap) and Data Enrichment")
    parser.add_argument("--country", type=str, help="Only this sitemap country (e.g. GB, US); flags are not reset", default=None)
    parser.add_argument("--limit", type=int, help="Only the first N sitemap entries; flags are not reset", default=None)
    parser.add_argument("--enrich", type=int, help="Then enrich up to N due instruments", default=0)
    args = parser.parse_args()
    result = sync_freetrade_universe(country=args.country, limit=args.limit)
    if args.enrich:
        enrich_freetrade_instruments(result["pages"], args.enrich)
