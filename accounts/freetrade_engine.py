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
    FREETRADE_FUND_CHECKS_PER_RUN, FREETRADE_PAGE_MISSING_RETRY_DAYS, FREETRADE_SITEMAP_MIN_SHARE,
)
from helpers.outbound_fetch_helpers import fetch_body
from accounts.freetrade_eu import (
    EU_COUNTRIES, FLAGGED_PARAMS, FLAGGED_STATE, FLAG_SQL, FUND_COUNTRY, ISIN_PATTERN, STATUS_MANUAL, STATUS_PENDING, STATUS_RESOLVED,
    STATUS_UNRESOLVED, due_listings, flagged_listings, fund_label, is_fund_entry, listing_counts, page_missing_cutoff,
    pending_funds, register_listings, resolve_fund, resolve_listing, sitemap_venue, utc_now, venue_for_ticker,
)
from data_sources.providers import watch
from utils import is_currency_code
from universe.profile_engine import load_blacklist

logger = logging.getLogger(__name__)

FREETRADE_SITEMAP_URL = "https://web.freetrade.io/sitemap.xml"
FREETRADE_INSTRUMENT_URL = "https://web.freetrade.io/universe/{country}/{symbol}"
ISIN_CACHE_PATH = Path("data/isin_ticker_cache.json")

_FETCH_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; portfolio-dashboard)", "Accept-Encoding": "gzip"}
_FETCH_MAX_BYTES = 4 * 1024 * 1024
_SITEMAP_ENTRY = re.compile(r"<loc>https://web\.freetrade\.io/universe/([A-Z]{2})/([^<]+)</loc>")
_COUNTRY_MICS = {"US": "XNAS", "GB": "XLON"}
_FLIGHT_CHUNK = re.compile(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)')
_INSTRUMENT_MARKER = '"instrument":{"__typename":"UnauthenticatedInstrument"'
_ASSET_CLASS_QUOTE_TYPES = {"EQUITY": "EQUITY", "ETF": "ETF", "MUTUAL_FUND": "MUTUALFUND"}
_BLOCKED_STATUSES = {403, 429}
_FREQUENCY_DAYS_PER_WEEK = {"mon-fri": 5, "sat,sun": 2, "weekends": 2, "*": 7}

FreetradePages = Dict[str, Tuple[str, str]]


def load_isin_cache() -> Dict[str, str]:
    """Fund tickers an earlier version stored per ISIN; read only to seed newly registered UK fund entries."""
    if ISIN_CACHE_PATH.exists():
        try:
            with open(ISIN_CACHE_PATH, 'r') as f:
                return json.load(f)
        except Exception as e:
            logger.error("Failed to load ISIN cache: %s", e)
    return {}

def resolve_ticker(symbol: str, mic: str, ft_config: Dict) -> Tuple[Optional[str], bool]:
    # Trailing periods are stripped (RR. and BP. would become RR..L); internal dots become hyphens
    # because Yahoo uses them for share classes on every exchange (BRK.B -> BRK-B, BT.A -> BT-A.L).
    ft_symbol = str(symbol).strip().rstrip('.').replace('.', '-')
    mic = str(mic).strip().upper()

    us_mics = ft_config.get("US_MICS", [])
    exchanges = ft_config.get("EXCHANGES", {})

    if mic == "MUTUAL_FUND_EXCHANGE":
        return None, False

    if mic in us_mics:
        return ft_symbol.upper(), True

    if mic not in exchanges:
        return None, False

    return ft_symbol + ".L", True


def parse_sitemap(xml: str) -> List[Tuple[str, str]]:
    return [(country, html.unescape(symbol).strip()) for country, symbol in _SITEMAP_ENTRY.findall(xml)]


def sitemap_mic(country: str, symbol: str) -> Optional[str]:
    """The sitemap carries only country and symbol; Freetrade lists UK funds under their ISIN, so an ISIN-shaped GB symbol is a fund."""
    if is_fund_entry(country, symbol):
        return "MUTUAL_FUND_EXCHANGE"
    return _COUNTRY_MICS.get(country)


def _fetch_sitemap() -> List[Tuple[str, str]]:
    with watch("freetrade", "sitemap") as call:
        entries = parse_sitemap(fetch_body(FREETRADE_SITEMAP_URL, _FETCH_HEADERS, max_bytes=_FETCH_MAX_BYTES))
        if not entries:
            call.bad_format("the sitemap lists no instruments")
    if not entries:
        raise RuntimeError("The Freetrade sitemap listed no instruments.")
    return entries


def _resolve_entries(entries: Iterable[Tuple[str, str]], ft_config: Dict) -> Tuple[Dict[str, tuple], set]:
    """Maps each covered, non-blacklisted US/UK sitemap entry to ticker -> (country, symbol, exchange label, quote type); EU entries and UK funds resolve through freetrade_listings instead."""
    blacklist = load_blacklist()
    us_mics = ft_config.get("US_MICS", [])
    resolved: Dict[str, tuple] = {}
    unmapped = set()
    for country, symbol in entries:
        if country in EU_COUNTRIES or is_fund_entry(country, symbol):
            continue
        mic = sitemap_mic(country, symbol)
        if mic is None:
            unmapped.add(country)
            continue
        ticker, is_mapped = resolve_ticker(symbol, mic, ft_config)
        if not is_mapped or ticker in blacklist:
            continue
        label = "US Equities" if mic in us_mics else ft_config.get("EXCHANGES", {}).get(mic, {}).get("ui_name", mic)
        resolved[ticker] = (country, symbol, label, "EQUITY")
    return resolved, unmapped


def _listing_resolved(cursor, blacklist: set, ft_config: Dict) -> Dict[str, tuple]:
    resolved: Dict[str, tuple] = {}
    for country, symbol, ticker in flagged_listings(cursor):
        if is_fund_entry(country, symbol):
            if ticker not in blacklist:
                resolved[ticker] = (country, symbol, fund_label(ft_config), "MUTUALFUND")
            continue
        venue = venue_for_ticker(ticker)
        if venue is not None and ticker not in blacklist:
            resolved[ticker] = (country, symbol, venue.label, "EQUITY")
    return resolved


def _pages(resolved: Dict[str, tuple]) -> "FreetradePages":
    return {ticker: (country, symbol) for ticker, (country, symbol, _, _) in resolved.items()}


def _covered_pages() -> "FreetradePages":
    ft_config = load_config().get("FREETRADE_MAPPINGS", {})
    resolved = _resolve_entries(_fetch_sitemap(), ft_config)[0]
    conn = None
    try:
        conn = get_connection()
        resolved.update(_listing_resolved(conn.cursor(), load_blacklist(), ft_config))
    finally:
        if conn:
            conn.close()
    return _pages(resolved)


def _save_fund_result(isin: str, status: str, ticker: Optional[str], reason: Optional[str], label: str, blacklisted: bool) -> None:
    """Stores a UK fund's resolution; a resolved, non-blacklisted ticker is flagged, and the ticker an unresolved fund carried is unflagged."""
    checked_at = utc_now()
    flag = status == STATUS_RESOLVED and not blacklisted

    def write() -> None:
        conn = None
        try:
            conn = get_connection()
            previous = conn.execute(
                "SELECT ticker FROM freetrade_listings WHERE country = ? AND symbol = ?", (FUND_COUNTRY, isin)
            ).fetchone()
            conn.execute(
                "UPDATE freetrade_listings SET status = ?, ticker = ?, reason = ?, checked_at = ? WHERE country = ? AND symbol = ?",
                (status, ticker, reason, checked_at, FUND_COUNTRY, isin),
            )
            if flag:
                conn.execute(FLAG_SQL, (ticker, label, "MUTUALFUND"))
            if previous and previous[0] and not (flag and previous[0] == ticker):
                still_listed = conn.execute(
                    f"SELECT 1 FROM freetrade_listings WHERE ticker = ? AND {FLAGGED_STATE}", (previous[0], *FLAGGED_PARAMS)
                ).fetchone()
                if not still_listed:
                    conn.execute("UPDATE market_universe SET is_freetrade = 0 WHERE ticker = ?", (previous[0],))
            conn.commit()
        finally:
            if conn:
                conn.close()

    write_or_defer(f"Freetrade fund {isin}", write)


def check_pending_funds(ft_config: Dict) -> Dict[str, int]:
    """Checks up to FREETRADE_FUND_CHECKS_PER_RUN pending UK funds against Yahoo, paced; a failed Yahoo call leaves the fund
    pending and repeated failures end the run. Unresolved funds are never checked again automatically."""
    conn = None
    try:
        conn = get_connection()
        isins = pending_funds(conn.cursor(), FREETRADE_FUND_CHECKS_PER_RUN)
    finally:
        if conn:
            conn.close()
    summary = {"checked": 0, "resolved": 0, "unresolved": 0, "failed": 0}
    label, blacklist, failures = fund_label(ft_config), load_blacklist(), 0
    for isin in isins:
        time.sleep(random.uniform(0.3, 0.7))
        try:
            status, ticker, reason = resolve_fund(isin)
        except Exception as e:
            logger.warning("Yahoo check of Freetrade fund %s failed: %s; it stays pending.", isin, type(e).__name__)
            summary["failed"] += 1
            failures += 1
            if failures >= FREETRADE_ENRICH_MAX_FAILURES:
                logger.warning("%s Yahoo fund checks in a row failed; the rest wait for the next sync.", failures)
                break
            continue
        failures = 0
        _save_fund_result(isin, status, ticker, reason, label, ticker in blacklist)
        summary["checked"] += 1
        summary["resolved" if status == STATUS_RESOLVED else "unresolved"] += 1
        if status != STATUS_RESOLVED:
            logger.info("Freetrade fund %s left unresolved: %s", isin, reason)
    return summary


def sync_freetrade_universe(country: Optional[str] = None, limit: Optional[int] = None) -> Dict:
    """Flags every instrument the Freetrade sitemap lists as is_freetrade, then checks pending UK funds against Yahoo; returns the counts and the page map for enrichment."""
    logger.info("Starting Freetrade Universe Sync from the sitemap...")
    entries = _fetch_sitemap()
    if country:
        entries = [e for e in entries if e[0] == country.strip().upper()]
    if limit:
        entries = entries[:limit]
    partial = bool(country or limit)

    ft_config = load_config().get("FREETRADE_MAPPINGS", {})
    base, unmapped = _resolve_entries(entries, ft_config)
    if unmapped:
        logger.warning("Freetrade sitemap markets not covered and skipped: %s", sorted(unmapped))

    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        register_listings(
            cursor, [e for e in entries if e[0] in EU_COUNTRIES or is_fund_entry(*e)], prune=not partial,
            legacy_fund_tickers=load_isin_cache(),
        )
        resolved = {**base, **_listing_resolved(cursor, load_blacklist(), ft_config)}
        if not resolved:
            raise RuntimeError("The Freetrade sitemap listed no instruments on covered markets.")
        known = {r[0] for r in cursor.execute("SELECT ticker FROM market_universe WHERE is_freetrade = 1")}
        if not partial and len(resolved) < len(known) * FREETRADE_SITEMAP_MIN_SHARE:
            raise RuntimeError(
                f"The Freetrade sitemap listed {len(resolved)} covered instruments against {len(known)} flagged now; "
                "it looks incomplete, so no Freetrade flags were changed."
            )
        if not partial:
            # Soft reset instead of DELETE keeps the is_index flags the Wikipedia import set.
            cursor.execute("UPDATE market_universe SET is_freetrade = 0 WHERE is_freetrade = 1")
        cursor.executemany(FLAG_SQL, [(ticker, label, quote_type) for ticker, (_, _, label, quote_type) in resolved.items()])
        conn.commit()
    except Exception:
        if conn:
            conn.rollback()
        raise
    finally:
        if conn:
            conn.close()

    if any(is_fund_entry(*e) for e in entries):
        funds = check_pending_funds(ft_config)
        logger.info("Freetrade UK funds checked against Yahoo: %s resolved, %s unresolved, %s failed and still pending.",
                    funds["resolved"], funds["unresolved"], funds["failed"])
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        resolved = {**base, **_listing_resolved(cursor, load_blacklist(), ft_config)}
        listing_counts_by_status = listing_counts(cursor)
    finally:
        if conn:
            conn.close()

    new_count = len(set(resolved) - known)
    logger.info(
        "Synced %s Freetrade instruments (%s newly listed). EU and UK fund entries: %s resolved, %s mapped by hand, %s pending, %s unresolved.",
        len(resolved), new_count, listing_counts_by_status[STATUS_RESOLVED], listing_counts_by_status[STATUS_MANUAL], listing_counts_by_status[STATUS_PENDING], listing_counts_by_status[STATUS_UNRESOLVED],
    )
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
    isin, currency = record.get("id"), record.get("currency")
    venue_mic = (record.get("exchange") or {}).get("id")
    return {
        "isin": isin if isinstance(isin, str) and ISIN_PATTERN.fullmatch(isin) else None,
        "company_name": long_name.strip() if isinstance(long_name, str) and long_name.strip() else None,
        "subtitle": subtitle.strip() if isinstance(subtitle, str) and subtitle.strip() else None,
        "kiid_url": kiid.strip() if isinstance(kiid, str) and kiid.strip().lower().startswith("https://") else None,
        "quote_type": _ASSET_CLASS_QUOTE_TYPES.get(record.get("assetClass")),
        "venue_mic": venue_mic if isinstance(venue_mic, str) and venue_mic.isalnum() else None,
        "currency": currency if is_currency_code(currency) else None,
    }


def _write_enrichment(conn, ticker: str, details: Dict, enriched_at: str) -> None:
    conn.execute(
        """
        UPDATE market_universe SET
            isin = ?, freetrade_subtitle = ?, freetrade_url = ?,
            quote_type = COALESCE(?, quote_type),
            company_name = COALESCE(company_name, ?),
            freetrade_enriched_at = ?,
            freetrade_page_missing_at = NULL
        WHERE ticker = ?
        """,
        (details["isin"], details["subtitle"], details["kiid_url"], details["quote_type"],
         details["company_name"], enriched_at, ticker),
    )


def _save_enrichment(ticker: str, details: Dict) -> None:
    enriched_at = utc_now()

    def write() -> None:
        conn = None
        try:
            conn = get_connection()
            _write_enrichment(conn, ticker, details, enriched_at)
            conn.commit()
        finally:
            if conn:
                conn.close()

    write_or_defer(f"Freetrade details for {ticker}", write)


def _save_listing_result(country: str, symbol: str, details: Dict, status: str, ticker: Optional[str], reason: Optional[str]) -> None:
    """Stores an EU entry's resolution; a resolved, non-blacklisted ticker is flagged and enriched from the same page."""
    checked_at = utc_now()
    flag = status == STATUS_RESOLVED and ticker not in load_blacklist()

    def write() -> None:
        conn = None
        try:
            conn = get_connection()
            conn.execute(
                """
                UPDATE freetrade_listings SET
                    status = ?, ticker = ?, isin = ?, venue_mic = ?, currency = ?, company_name = ?,
                    reason = ?, checked_at = ?, page_missing_at = NULL
                WHERE country = ? AND symbol = ?
                """,
                (status, ticker, details["isin"], details["venue_mic"] or sitemap_venue(symbol), details["currency"],
                 details["company_name"], reason, checked_at, country, symbol),
            )
            if flag:
                conn.execute(FLAG_SQL, (ticker, venue_for_ticker(ticker).label, details["quote_type"] or "EQUITY"))
                _write_enrichment(conn, ticker, details, checked_at)
            conn.commit()
        finally:
            if conn:
                conn.close()

    write_or_defer(f"Freetrade EU entry {country}/{symbol}", write)


def _stamp_page_missing(ticker: Optional[str], country: str, symbol: str) -> None:
    missing_at = utc_now()

    def write() -> None:
        conn = None
        try:
            conn = get_connection()
            if ticker:
                conn.execute("UPDATE market_universe SET freetrade_page_missing_at = ? WHERE ticker = ?", (missing_at, ticker))
            else:
                conn.execute(
                    "UPDATE freetrade_listings SET page_missing_at = ? WHERE country = ? AND symbol = ?",
                    (missing_at, country, symbol),
                )
            conn.commit()
        finally:
            if conn:
                conn.close()

    write_or_defer(f"Freetrade missing page for {ticker or f'{country}/{symbol}'}", write)


def _enrichment_rows() -> List[Tuple[str, Optional[str], Optional[str]]]:
    conn = None
    try:
        conn = get_connection()
        return [(r[0], r[1], r[2]) for r in conn.execute(
            "SELECT ticker, freetrade_enriched_at, freetrade_page_missing_at FROM market_universe WHERE is_freetrade = 1"
        )]
    finally:
        if conn:
            conn.close()


def _listing_state() -> Tuple[List[Tuple[str, str]], Dict[str, int]]:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        return due_listings(cursor), listing_counts(cursor)
    finally:
        if conn:
            conn.close()


def _utc_stamp(delta: timedelta) -> str:
    return (datetime.now(timezone.utc) - delta).strftime("%Y-%m-%d %H:%M:%S")


def _is_due(enriched_at: Optional[str], cutoff: str) -> bool:
    return enriched_at is None or enriched_at < cutoff


def _backed_off(page_missing_at: Optional[str], missing_cutoff: str) -> bool:
    return page_missing_at is not None and page_missing_at >= missing_cutoff


def enrichment_queue() -> List[str]:
    """Due Freetrade instruments in fetch order: Portfolio/Watchlist first, then never enriched, then oldest, then pages
    that were missing; a page missing within FREETRADE_PAGE_MISSING_RETRY_DAYS is left out."""
    cutoff = _utc_stamp(timedelta(days=FREETRADE_ENRICH_REFRESH_DAYS))
    missing_cutoff = page_missing_cutoff()
    priority = set(get_portfolio_watchlist_tickers())
    due = [(t, at, miss) for t, at, miss in _enrichment_rows() if _is_due(at, cutoff) and not _backed_off(miss, missing_cutoff)]
    due.sort(key=lambda r: (r[0] not in priority, r[2] is not None, r[1] is not None, r[1] or "", r[0]))
    return [t for t, _, _ in due]


def enrichment_schedule() -> Dict:
    cfg = load_config().get("SCHEDULING", {}).get("FREETRADE_SYNC", {})
    return {
        "enabled": bool(cfg.get("ENABLED") and cfg.get("ENRICH_ENABLED")),
        "batch_size": int(cfg.get("BATCH_SIZE") or 0),
        "days_per_week": _FREQUENCY_DAYS_PER_WEEK.get(cfg.get("FREQUENCY", "mon-fri"), 5),
    }


def enrichment_breakdown() -> Dict[str, Optional[int]]:
    """Settings tiles for Freetrade Data Enrichment plus runs/days to clear (days None when unscheduled); pending counts the EU entries waiting for their page."""
    schedule = enrichment_schedule()
    cutoff = _utc_stamp(timedelta(days=FREETRADE_ENRICH_REFRESH_DAYS))
    missing_cutoff = page_missing_cutoff()
    day_ago = _utc_stamp(timedelta(days=1))
    rows = _enrichment_rows()
    listing_due, listing_counts_by_status = _listing_state()
    pending = sum(1 for _, at, miss in rows if _is_due(at, cutoff) and not _backed_off(miss, missing_cutoff)) + len(listing_due)
    breakdown: Dict[str, Optional[int]] = {
        "eligible_count": len(rows),
        "enriched_count": sum(1 for _, at, _ in rows if at is not None),
        "stale_count": sum(1 for _, at, _ in rows if at is not None and at < cutoff),
        "pending_count": pending,
        "page_missing_count": sum(1 for _, _, miss in rows if _backed_off(miss, missing_cutoff)) + listing_counts_by_status["page_missing"],
        "refreshed_24h_count": sum(1 for _, at, _ in rows if at is not None and at >= day_ago),
        "listing_pending_count": listing_counts_by_status[STATUS_PENDING],
        "listing_resolved_count": listing_counts_by_status[STATUS_RESOLVED],
        "listing_manual_count": listing_counts_by_status[STATUS_MANUAL],
        "listing_unresolved_count": listing_counts_by_status[STATUS_UNRESOLVED],
        "batch_size": schedule["batch_size"],
        "runs_to_clear": 0,
        "days_to_clear": None,
        "refresh_days": FREETRADE_ENRICH_REFRESH_DAYS,
        "page_missing_retry_days": FREETRADE_PAGE_MISSING_RETRY_DAYS,
    }
    if schedule["batch_size"] > 0:
        runs = math.ceil(pending / schedule["batch_size"])
        breakdown["runs_to_clear"] = runs
        if schedule["enabled"]:
            breakdown["days_to_clear"] = math.ceil(runs * 7 / schedule["days_per_week"])
    return breakdown


def _work_queue(pages: FreetradePages, batch_size: int) -> List[Tuple[Optional[str], str, str]]:
    """(ticker or None for an EU entry, country, symbol): Portfolio/Watchlist instruments, then EU entries to resolve, then the rest."""
    priority = set(get_portfolio_watchlist_tickers())
    tickers = [t for t in enrichment_queue() if t in pages]
    queue = [(t, *pages[t]) for t in tickers if t in priority]
    queue += [(None, country, symbol) for country, symbol in _listing_state()[0]]
    queue += [(t, *pages[t]) for t in tickers if t not in priority]
    return queue[:max(batch_size, 0)]


def enrich_freetrade_instruments(pages: Optional[FreetradePages] = None, batch_size: Optional[int] = None) -> Dict:
    """Fetches due instruments' Freetrade pages one at a time with long pauses, resolving EU entries from the same page;
    a block or repeated failures end the run early."""
    if batch_size is None:
        batch_size = enrichment_schedule()["batch_size"]
    if pages is None:
        pages = _covered_pages()
    queue = _work_queue(pages, batch_size)
    summary = {"queued": len(queue), "enriched": 0, "resolved": 0, "unresolved": 0, "missing": 0, "failed": 0, "stopped": None}
    failures = 0
    for i, (ticker, country, symbol) in enumerate(queue):
        if i:
            time.sleep(random.uniform(*FREETRADE_ENRICH_PAUSE_SECONDS))
        name = ticker or f"{country}/{symbol}"
        url = FREETRADE_INSTRUMENT_URL.format(country=country, symbol=quote(symbol, safe=""))
        page = None
        try:
            with watch("freetrade", "instrument_page") as call:
                try:
                    page = fetch_body(url, _FETCH_HEADERS, max_bytes=_FETCH_MAX_BYTES)
                except requests.HTTPError as e:
                    call.answered(e, 404)
                    raise
        except requests.HTTPError as e:
            status = e.response.status_code if e.response is not None else None
            if status in _BLOCKED_STATUSES:
                summary["stopped"] = f"Freetrade answered HTTP {status}"
                break
            if status == 404:
                logger.info("Freetrade page for %s is gone (HTTP 404); it is not fetched again for %s days.",
                            name, FREETRADE_PAGE_MISSING_RETRY_DAYS)
                _stamp_page_missing(ticker, country, symbol)
                summary["missing"] += 1
                continue
            logger.warning("Freetrade page for %s failed: HTTP %s", name, status)
        except Exception as e:
            logger.warning("Freetrade page for %s failed: %s", name, type(e).__name__)
        details = parse_instrument_page(page) if page is not None else None
        if details is None:
            if page is not None:
                # Backed off like a 404, yet still counted below: a run of record-less pages means the layout changed.
                logger.info("Freetrade page for %s has no instrument record; it is not fetched again for %s days.",
                            name, FREETRADE_PAGE_MISSING_RETRY_DAYS)
                _stamp_page_missing(ticker, country, symbol)
            summary["failed"] += 1
            failures += 1
            if failures >= FREETRADE_ENRICH_MAX_FAILURES:
                summary["stopped"] = f"{failures} Freetrade pages in a row failed or had no instrument record"
                break
            continue
        failures = 0
        if ticker:
            _save_enrichment(ticker, details)
            summary["enriched"] += 1
            continue
        try:
            status, resolved, reason = resolve_listing(symbol, details)
        except Exception as e:
            logger.warning("Yahoo lookup for Freetrade %s failed: %s; it stays pending.", name, type(e).__name__)
            summary["failed"] += 1
            continue
        _save_listing_result(country, symbol, details, status, resolved, reason)
        if status == STATUS_RESOLVED:
            summary["resolved"] += 1
            logger.info("Freetrade %s resolved to %s.", name, resolved)
        else:
            summary["unresolved"] += 1
            logger.info("Freetrade %s left unresolved: %s", name, reason)
    logger.info(
        "Freetrade Data Enrichment: %s enriched, %s EU resolved, %s EU unresolved, %s pages missing, %s failed of %s queued%s.",
        summary["enriched"], summary["resolved"], summary["unresolved"], summary["missing"], summary["failed"],
        summary["queued"], f"; stopped: {summary['stopped']}" if summary["stopped"] else "",
    )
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
