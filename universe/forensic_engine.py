# GUI name: "Forensic Quarterly Data Fetch" / "Forensic Accounting Scores". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.
import json
import logging
from datetime import datetime
from typing import Optional

import pandas as pd

from config import FORENSIC_DIR
from db.database import get_connection
from helpers.fundamentals_helpers import calculate_altman_z_score, calculate_beneish_m_score, calculate_piotroski_f_score
from utils import safe_ticker_filename
from data_sources.yahoo_engine import yahoo_engine

logger = logging.getLogger(__name__)

FORENSIC_STATEMENTS_FRESH_DAYS = 30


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


def fetch_statements(ticker: str, now_utc: datetime) -> bool:
    """Writes the annual statements file; False when Yahoo has no annual balance sheet (the stored file is kept)."""
    safe_ticker = safe_ticker_filename(ticker)
    if not safe_ticker:
        return False
    bs, fin, cf = yahoo_engine.get_annual_financials(ticker)
    if bs is None:
        return False
    payload = {
        "ticker": ticker,
        "fetched_utc": now_utc.strftime("%Y-%m-%d %H:%M:%S"),
        "balance_sheet": {str(k): v for k, v in bs.to_dict().items()},
        "financials":    {str(k): v for k, v in fin.to_dict().items()} if fin is not None else {},
        "cashflow":      {str(k): v for k, v in cf.to_dict().items()}  if cf is not None else {},
    }
    FORENSIC_DIR.mkdir(parents=True, exist_ok=True)
    with open(FORENSIC_DIR / f"{safe_ticker}.json", 'w') as f:
        json.dump(payload, f, default=str)
    return True


def _statement_frame(data: dict, key: str) -> pd.DataFrame:
    frame = pd.DataFrame.from_dict(data.get(key, {}))
    if not frame.empty:
        frame.columns = pd.to_datetime(frame.columns)
        frame = frame.sort_index(axis=1, ascending=False)
    return frame


def score_ticker(ticker: str, now_ts: str) -> Optional[dict]:
    """Scores the stored statements into stock_signals; None when the ticker has no statements file."""
    from universe.universe_fundamentals_engine import _fetch_info

    safe_ticker = safe_ticker_filename(ticker)
    if not safe_ticker:
        return None
    cache_path = FORENSIC_DIR / f"{safe_ticker}.json"
    if not cache_path.exists():
        return None
    with open(cache_path, 'r') as f:
        data = json.load(f)
    bs = _statement_frame(data, 'balance_sheet')
    fin = _statement_frame(data, 'financials')
    cf = _statement_frame(data, 'cashflow')

    info = _fetch_info(ticker)
    piotroski = calculate_piotroski_f_score(bs, fin, cf)
    altman = calculate_altman_z_score(info, bs, fin)
    beneish = calculate_beneish_m_score(bs, fin, cf)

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
        conn.commit()
        row = conn.execute("SELECT company_name FROM stock_signals WHERE ticker=?", (ticker,)).fetchone()
        if row and row[0]:
            company_name = row[0]
    finally:
        if conn:
            conn.close()
    return {"company_name": company_name, "piotroski": piotroski, "altman": altman, "beneish": beneish}

