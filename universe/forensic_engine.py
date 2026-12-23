# GUI name: "Forensic Quarterly Data Fetch" / "Forensic Accounting Scores". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.
import json
import logging
from datetime import datetime, timezone
from typing import Optional, Tuple

import pandas as pd

from config import FORENSIC_DIR
from data_sources import provenance, statements
from data_sources.registry import ADAPTERS, market_of
from data_sources.types import Dataset, Fetched, Market
from db.database import get_connection
from helpers.fundamentals_helpers import calculate_altman_z_score, calculate_beneish_m_score, calculate_piotroski_f_score, with_total_revenue
from data_sources.yahoo_engine import yahoo_engine
from data_sources.yahoo_transport import yahoo_rate_limit_trips, yahoo_rate_limited
from time_engine import parse_stored_utc
from utils import load_fundamentals_dump, normalize_currency_bucket, safe_ticker_filename, write_text_atomic

logger = logging.getLogger(__name__)

FORENSIC_STATEMENTS_FRESH_DAYS = 30
PROVENANCE_FIELD = "forensic_scores"
# LSE Data lists current assets and liabilities for banks and insurers, which would give them a distress-level Altman score where Yahoo gives none.
_NO_FALLBACK_SECTOR = "financial services"


def non_equity_tickers() -> set:
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            "SELECT ticker FROM asset_profiles WHERE quote_type NOT IN ('EQUITY', 'NONE') AND quote_type IS NOT NULL"
        ).fetchall()
        return {r[0] for r in rows}
    finally:
        if conn:
            conn.close()


def statements_are_fresh(ticker: str, now_utc: datetime) -> bool:
    safe_ticker = safe_ticker_filename(ticker)
    if not safe_ticker:
        return False
    try:
        age_days = (now_utc.timestamp() - (FORENSIC_DIR / f"{safe_ticker}.json").stat().st_mtime) / 86400
    except OSError:
        return False
    return age_days < FORENSIC_STATEMENTS_FRESH_DAYS


def has_yahoo_statements(ticker: str) -> bool:
    safe_ticker = safe_ticker_filename(ticker)
    return bool(safe_ticker) and (FORENSIC_DIR / f"{safe_ticker}.json").exists()


def fetch_statements(ticker: str, now_utc: datetime) -> bool:
    """Writes the annual statements file; False when Yahoo has no annual balance sheet, left out a statement the stored file has, or left one out while rate limiting; nothing is written then."""
    safe_ticker = safe_ticker_filename(ticker)
    if not safe_ticker:
        return False
    trips = yahoo_rate_limit_trips()
    bs, fin, cf = yahoo_engine.get_annual_financials(ticker)
    # yfinance turns a rate-limited statement into an empty one; stored, it would count as fresh for FORENSIC_STATEMENTS_FRESH_DAYS.
    if bs is None or ((fin is None or cf is None) and (yahoo_rate_limit_trips() != trips or yahoo_rate_limited())):
        return False
    payload = {
        "ticker": ticker,
        "fetched_utc": now_utc.strftime("%Y-%m-%d %H:%M:%S"),
        "balance_sheet": {str(k): v for k, v in bs.to_dict().items()},
        "financials":    {str(k): v for k, v in fin.to_dict().items()} if fin is not None else {},
        "cashflow":      {str(k): v for k, v in cf.to_dict().items()}  if cf is not None else {},
    }
    path = FORENSIC_DIR / f"{safe_ticker}.json"
    if path.exists() and not (payload["financials"] and payload["cashflow"]):
        stored = json.loads(path.read_text())
        if any(stored.get(part) and not payload[part] for part in ("financials", "cashflow")):
            logger.warning("[%s] Yahoo returned incomplete annual statements; the stored ones are kept.", ticker)
            return False
    write_text_atomic(path, json.dumps(payload, default=str))
    return True


def _statement_frame(data: dict, key: str) -> pd.DataFrame:
    frame = pd.DataFrame.from_dict(data.get(key, {}))
    if not frame.empty:
        frame.columns = pd.to_datetime(frame.columns)
        frame = frame.sort_index(axis=1, ascending=False)
    return frame


def _revenue_backup(ticker: str) -> dict:
    """LSE Data's revenue by fiscal year end, for a non-financial company whose LSE Data statements are in Yahoo's reporting currency (banks' revenue differs by definition, about 2x)."""
    from db.helpers import get_sectors

    sector = get_sectors([ticker]).get(ticker)
    if not sector or sector.lower() == _NO_FALLBACK_SECTOR:
        return {}
    data = statements.load(ticker)
    info = load_fundamentals_dump(ticker) or {}
    if data is None or normalize_currency_bucket(data["currency"]) != normalize_currency_bucket(info.get("financialCurrency") or info.get("currency")):
        return {}
    return {period: (items or {}).get("Total Revenue") for period, items in (data.get("financials") or {}).items()}


def load_yahoo_statements(ticker: str) -> Optional[dict]:
    """Yahoo's stored annual statements, with Total Revenue filled where Yahoo omits it (helpers.fundamentals_helpers.with_total_revenue); None when there is no file."""
    if not has_yahoo_statements(ticker):
        return None
    with open(FORENSIC_DIR / f"{safe_ticker_filename(ticker)}.json", 'r') as f:
        data = json.load(f)
    data["financials"] = with_total_revenue(data.get("financials") or {}, lambda: _revenue_backup(ticker))
    return data


def _load_statements(ticker: str) -> Tuple[Optional[dict], str]:
    """(statements, source): Yahoo's file, else LSE Data's where the ticker's sector is known and is not financial; never a mix of the two."""
    from db.helpers import get_sectors

    if has_yahoo_statements(ticker):
        return load_yahoo_statements(ticker), provenance.YAHOO
    sector = get_sectors([ticker]).get(ticker)
    if not sector or sector.lower() == _NO_FALLBACK_SECTOR:
        return None, statements.SOURCE
    return statements.load(ticker), statements.SOURCE


def _record_source(conn, ticker: str, data: dict, source: str) -> None:
    fetched = parse_stored_utc(data.get("fetched_utc"))
    newest = max(data.get("balance_sheet") or {}, default=None)
    as_of = parse_stored_utc(f"{newest[:10]} 00:00:00") if newest else None
    provenance.record(conn, Dataset.STATEMENTS, ticker, {PROVENANCE_FIELD: Fetched(
        value=None, source=source, fetched_at=(fetched or datetime.now(timezone.utc)).timestamp(), as_of=as_of.timestamp() if as_of else None,
    )})


def score_ticker(ticker: str, now_ts: str) -> Optional[dict]:
    """Scores the stored statements into stock_signals; None when no source has statements for the ticker."""
    from universe.universe_fundamentals_engine import _fetch_info

    data, source = _load_statements(ticker)
    if data is None:
        return None
    bs = _statement_frame(data, 'balance_sheet')
    fin = _statement_frame(data, 'financials')
    cf = _statement_frame(data, 'cashflow')

    info = _fetch_info(ticker)
    piotroski = calculate_piotroski_f_score(bs, fin, cf)
    altman = calculate_altman_z_score(info, bs, fin)
    # LSE Data splits a UK company's costs differently from Yahoo, enough to push a clean company over the Beneish threshold.
    beneish = None if source != provenance.YAHOO and market_of(ticker) is Market.UK else calculate_beneish_m_score(bs, fin, cf)

    company_name = ticker
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE stock_signals SET piotroski_f_score=?, altman_z_score=?, beneish_m_score=?, forensic_last_updated=? WHERE ticker=?",
            (piotroski, altman, beneish, now_ts, ticker),
        )
        if cursor.rowcount == 0:
            cursor.execute(
                "INSERT OR IGNORE INTO stock_signals (ticker, piotroski_f_score, altman_z_score, beneish_m_score, forensic_last_updated, score_method) VALUES (?,?,?,?,?,'FORENSIC')",
                (ticker, piotroski, altman, beneish, now_ts),
            )
        _record_source(conn, ticker, data, source)
        conn.commit()
        row = conn.execute("SELECT company_name FROM stock_signals WHERE ticker=?", (ticker,)).fetchone()
        if row and row[0]:
            company_name = row[0]
    finally:
        if conn:
            conn.close()
    return {"company_name": company_name, "piotroski": piotroski, "altman": altman, "beneish": beneish, "source_label": ADAPTERS[source].label}

