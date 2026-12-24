from io import StringIO
import logging
import requests
import pandas as pd
from datetime import datetime, timezone
from typing import List, Dict, Optional, Callable

from config import load_config
from data_sources.providers import watch
from db.database import get_connection, log_notification
from scheduling.scheduler_manifest import job_label

logger = logging.getLogger(__name__)

# Missed complete scrapes in a row before a ticker leaves an index.
INDEX_PRUNE_AFTER_MISSES = 3

# To add a new index: add an entry here; no other code changes needed.
# size_band: (min, max) distinct tickers of a complete scrape; an index without one is never pruned.
INDEX_REGISTRY: Dict[str, Dict] = {
    "SP500": {
        "url": "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies",
        "match_text": "Symbol",  # Keyword to reliably find the right HTML table
        "col_ticker": "Symbol",
        "col_company": "Security",
        "col_sector": "GICS Sector",
        "size_band": (480, 520),
        # S&P tickers sometimes use '.' instead of '-' (e.g., BRK.B -> BRK-B) for Yahoo Finance
        "ticker_formatter": lambda t: str(t).strip().replace('.', '-')
    },
    "FTSE100": {
        "url": "https://en.wikipedia.org/wiki/FTSE_100_Index",
        "match_text": "Ticker",
        "col_ticker": "Ticker",
        "col_company": "Company",
        "col_sector": "FTSE industry classification benchmark sector", # Updated Wikipedia Header
        "size_band": (95, 105),
        # LSE tickers require the '.L' suffix for Yahoo Finance
        "ticker_formatter": lambda t: str(t).strip().replace('.', '-') + ".L"
    }
}


def fetch_index_constituents(index_key: str) -> List[Dict[str, str]]:
    """Scrape Wikipedia constituents; fuzzy column matching survives Wikipedia header renames."""
    if index_key not in INDEX_REGISTRY:
        logger.error("Index '%s' is not defined in the Registry.", index_key)
        return []

    config = INDEX_REGISTRY[index_key]
    logger.info("Fetching constituents for %s from %s...", index_key, config['url'])

    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36"
        }
        with watch("wikipedia", index_key) as call:
            response = requests.get(config["url"], headers=headers, timeout=15)
            response.raise_for_status()

            tables = pd.read_html(StringIO(response.text), match=config["match_text"])
            if not tables:
                call.bad_format("the members table is missing")
                logger.error("No valid HTML tables found for %s matching '%s'.", index_key, config['match_text'])
                return []

            df = tables[0]

            # Case-insensitive subset match: tolerates Wikipedia's frequent column renames.
            col_map = {}
            target_cols = [config["col_ticker"], config["col_company"], config["col_sector"]]

            for target in target_cols:
                target_lower = target.lower()
                matched_col = next((c for c in df.columns if target_lower in str(c).lower()), None)

                if not matched_col:
                    call.bad_format("a column of the members table is missing")
                    logger.error("Required column '%s' missing from scraped table for %s. Available columns: %s", target, index_key, list(df.columns))
                    return []
                col_map[target] = matched_col

        formatter: Callable = config["ticker_formatter"]

        records = []
        for _, row in df.iterrows():
            raw_ticker = row[col_map[config["col_ticker"]]]
            if pd.isna(raw_ticker) or not str(raw_ticker).strip():
                continue
            ticker = formatter(raw_ticker)
                
            records.append({
                "ticker": ticker,
                "company_name": str(row[col_map[config["col_company"]]]),
                "sector": str(row[col_map[config["col_sector"]]]),
                "index_membership": index_key
            })

        logger.info("Successfully scraped %d constituents for %s.", len(records), index_key)
        return records

    except requests.exceptions.RequestException:
        logger.exception("Network error while scraping %s.", index_key)
        return []
    except Exception:
        logger.exception("Data extraction failed for %s.", index_key)
        return []


def upsert_index_assets(records: List[Dict[str, str]]) -> bool:
    """Upsert records into market_universe; omits is_freetrade from UPDATE to preserve broker flags."""
    if not records:
        return False

    current_time = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    upsert_data = [
        (
            r["ticker"], r["company_name"], r["sector"],
            r["index_membership"], current_time, current_time
        )
        for r in records
    ]

    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()

        query = '''
            INSERT INTO market_universe (
                ticker, company_name, sector, is_index, index_membership, last_updated, index_added_at
            ) VALUES (?, ?, ?, 1, ?, ?, ?)
            ON CONFLICT(ticker) DO UPDATE SET
                company_name = excluded.company_name,
                sector = excluded.sector,
                index_added_at = CASE WHEN market_universe.is_index = 1 THEN market_universe.index_added_at ELSE excluded.index_added_at END,
                is_index = 1,
                last_updated = excluded.last_updated,
                index_membership = CASE 
                    WHEN index_membership IS NULL OR index_membership = '' THEN excluded.index_membership
                    WHEN instr(index_membership, excluded.index_membership) > 0 THEN index_membership 
                    ELSE index_membership || ',' || excluded.index_membership 
                END
        '''

        cursor.executemany(query, upsert_data)
        conn.commit()
        return True

    except Exception:
        logger.exception("Failed to upsert index records to database.")
        return False
    finally:
        if conn is not None:
            conn.close()


def prune_index_members(index_key: str, records: List[Dict[str, str]]) -> int:
    """Drop an index from tickers missing from INDEX_PRUNE_AFTER_MISSES complete scrapes in a row; returns the number removed."""
    band = INDEX_REGISTRY.get(index_key, {}).get("size_band")
    scraped = {r["ticker"] for r in records}
    if not band or not band[0] <= len(scraped) <= band[1]:
        logger.warning(
            "Index %s scrape returned %d tickers (expected %s); no ex-members pruned.",
            index_key, len(scraped), band,
        )
        return 0

    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.executemany(
            "DELETE FROM index_membership_misses WHERE index_key = ? AND ticker = ?",
            [(index_key, t) for t in scraped],
        )
        cursor.execute(
            "SELECT ticker, index_membership FROM market_universe WHERE is_index = 1 AND index_membership IS NOT NULL"
        )
        removed = 0
        for ticker, membership in cursor.fetchall():
            keys = [k for k in membership.split(",") if k]
            if index_key not in keys or ticker in scraped:
                continue
            cursor.execute(
                """INSERT INTO index_membership_misses (ticker, index_key, missed_scrapes) VALUES (?, ?, 1)
                   ON CONFLICT(ticker, index_key) DO UPDATE SET missed_scrapes = missed_scrapes + 1""",
                (ticker, index_key),
            )
            cursor.execute(
                "SELECT missed_scrapes FROM index_membership_misses WHERE ticker = ? AND index_key = ?",
                (ticker, index_key),
            )
            if cursor.fetchone()[0] < INDEX_PRUNE_AFTER_MISSES:
                continue
            remaining = [k for k in keys if k != index_key]
            if remaining:
                cursor.execute(
                    "UPDATE market_universe SET index_membership = ? WHERE ticker = ?",
                    (",".join(remaining), ticker),
                )
            else:
                cursor.execute(
                    "UPDATE market_universe SET is_index = 0, index_membership = NULL, index_added_at = NULL WHERE ticker = ?",
                    (ticker,),
                )
            cursor.execute(
                "DELETE FROM index_membership_misses WHERE ticker = ? AND index_key = ?", (ticker, index_key)
            )
            removed += 1
            logger.info("Removed %s from %s after %d missed scrapes.", ticker, index_key, INDEX_PRUNE_AFTER_MISSES)
        conn.commit()
        return removed
    except Exception:
        logger.exception("Failed to prune ex-members of %s.", index_key)
        return 0
    finally:
        if conn is not None:
            conn.close()


def sync_all_indices() -> None:
    """Scheduler entry point: reads active indices from config and runs the scrape pipeline."""
    config_data = load_config()
    index_cfg = config_data.get("SCHEDULING", {}).get("SYNC_INDICES", {})
    
    active_indices = index_cfg.get("INDICES", [])
    if not active_indices:
        logger.warning("Index Scraper triggered, but no indices are selected in settings.")
        return

    total_scraped = 0
    total_removed = 0

    for index_key in active_indices:
        records = fetch_index_constituents(index_key)
        if records:
            if upsert_index_assets(records):
                total_scraped += len(records)
                logger.info("Database upsert complete for %s.", index_key)
                total_removed += prune_index_members(index_key, records)

    if total_scraped > 0:
        log_notification("Success", f"{job_label('index_scraper_job')} successfully injected/updated {total_scraped} high-quality constituents into the Market Universe and removed {total_removed} ex-members.")
    else:
        log_notification("Warning", f"{job_label('index_scraper_job')} executed, but no constituents were found or updated.")


if __name__ == "__main__":
    sync_all_indices()