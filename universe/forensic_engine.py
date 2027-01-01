# GUI name: "Forensic Quarterly Data Fetch" / "Forensic Accounting Scores". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.
import json
import logging
from datetime import date, datetime, timezone
from typing import List, Optional, Tuple

import pandas as pd

from config import FORENSIC_DIR
from constants import FORENSIC_ALERT_ENGINE
from data_sources import provenance, statements
from data_sources.registry import ADAPTERS, market_of
from data_sources.types import Dataset, Fetched, Market
from db.database import get_connection
from helpers.fundamentals_helpers import (
    ALTMAN, ALTMAN_Z_DISTRESS, BENEISH, BENEISH_M_FLAG, FORENSIC_MODELS, PIOTROSKI,
    INDUSTRY_UNKNOWN, align_fiscal_years, calculate_altman_z_score, calculate_beneish_m_score, calculate_piotroski_f_score, forensic_flags, unsuited_forensic_models, with_total_revenue,
)
from data_sources.yahoo_engine import yahoo_engine
from data_sources.yahoo_transport import yahoo_rate_limit_trips, yahoo_rate_limited
from time_engine import parse_stored_utc
from utils import load_fundamentals_dump, normalize_currency_bucket, safe_ticker_filename, write_text_atomic

logger = logging.getLogger(__name__)

FORENSIC_STATEMENTS_FRESH_DAYS = 30
MISMATCHED_STATEMENTS_FRESH_DAYS = 7  # Yahoo fills the missing statement in days or weeks, and until then the previous fiscal year is scored
_LEDGER_BASELINE = "baseline"
_SAME_FISCAL_YEAR_DAYS = 31
_STATEMENT_PARTS = ("balance_sheet", "financials", "cashflow")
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
    if age_days >= MISMATCHED_STATEMENTS_FRESH_DAYS and statements_mismatched(ticker):
        return False
    return age_days < FORENSIC_STATEMENTS_FRESH_DAYS


def statements_mismatched(ticker: str) -> bool:
    """True when the stored Yahoo statements end in different fiscal years."""
    if not has_yahoo_statements(ticker):
        return False
    try:
        data = json.loads((FORENSIC_DIR / f"{safe_ticker_filename(ticker)}.json").read_text())
    except ValueError as e:
        logger.warning("[%s] Stored annual statements are unreadable: %s", ticker, e)
        return True
    return len({max(data[part]) for part in _STATEMENT_PARTS if data.get(part)}) > 1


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


def _sector_and_industry(ticker: str) -> tuple:
    conn = None
    try:
        conn = get_connection()
        row = conn.execute("SELECT sector, industry FROM asset_profiles WHERE ticker = ?", (ticker,)).fetchone()
        return (row["sector"], row["industry"]) if row else (None, None)
    finally:
        if conn:
            conn.close()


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
    bs, fin, cf = align_fiscal_years(*(_statement_frame(data, part) for part in _STATEMENT_PARTS))
    period_end = None if bs.empty else bs.columns[0].strftime("%Y-%m-%d")

    info = _fetch_info(ticker)
    piotroski, checks = calculate_piotroski_f_score(bs, fin, cf) or (None, None)
    altman = calculate_altman_z_score(info, bs, fin)
    # LSE Data splits a UK company's costs differently from Yahoo, enough to push a clean company over the Beneish threshold.
    beneish = None if source != provenance.YAHOO and market_of(ticker) is Market.UK else calculate_beneish_m_score(bs, fin, cf)
    sector, industry = _sector_and_industry(ticker)
    unsuited = unsuited_forensic_models(ticker, sector or info.get("sector"), industry or info.get("industry"))
    flags = forensic_flags(piotroski, checks, altman, beneish, unsuited)
    values = (piotroski, altman, beneish, now_ts, checks, ",".join(flags), ",".join(unsuited), period_end)

    company_name = ticker
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE stock_signals SET piotroski_f_score=?, altman_z_score=?, beneish_m_score=?, forensic_last_updated=?, "
            "piotroski_checks=?, forensic_flags=?, forensic_unsuited=?, forensic_period_end=? WHERE ticker=?",
            (*values, ticker),
        )
        if cursor.rowcount == 0:
            cursor.execute(
                "INSERT OR IGNORE INTO stock_signals (ticker, piotroski_f_score, altman_z_score, beneish_m_score, forensic_last_updated, "
                "piotroski_checks, forensic_flags, forensic_unsuited, forensic_period_end, score_method) VALUES (?,?,?,?,?,?,?,?,?,'FORENSIC')",
                (ticker, *values),
            )
        _record_source(conn, ticker, data, source)
        conn.commit()
        row = conn.execute("SELECT company_name FROM stock_signals WHERE ticker=?", (ticker,)).fetchone()
        if row and row[0]:
            company_name = row[0]
    finally:
        if conn:
            conn.close()
    return {
        "ticker": ticker, "company_name": company_name, "piotroski": piotroski, "piotroski_checks": checks, "altman": altman, "beneish": beneish,
        "flags": flags, "unsuited": unsuited, "period_end": period_end, "source_label": ADAPTERS[source].label,
    }


def _is_later_fiscal_year(period_end: Optional[str], told: str) -> bool:
    """Sources date the same fiscal year end a few days apart (the last Saturday against the month end)."""
    return bool(period_end) and (date.fromisoformat(period_end) - date.fromisoformat(told)).days > _SAME_FISCAL_YEAR_DAYS


def new_flags(results: List[dict]) -> Optional[List[dict]]:
    """The results with at least one flag not told yet, each with `new_flags`: a model that did not flag the company before, or still does on a later fiscal year. None before the first run has recorded its flags, so the standing ones are not all sent as new."""
    conn = None
    try:
        conn = get_connection()
        told = {r["ticker"]: r["fingerprint"] for r in conn.execute("SELECT ticker, fingerprint FROM alert_state WHERE engine = ?", (FORENSIC_ALERT_ENGINE,))}
    finally:
        if conn:
            conn.close()
    if _LEDGER_BASELINE not in told:
        return None
    due = []
    for result in results:
        keys = {m: f"{result['ticker']}:{m}" for m in result["flags"]}
        fresh = tuple(m for m, key in keys.items() if key not in told or (told[key] and _is_later_fiscal_year(result["period_end"], told[key])))
        if fresh:
            due.append({**result, "new_flags": fresh})
    return due


def record_flags(results: List[dict], tracked: List[str], now_utc: datetime) -> None:
    """Brings the alert ledger in line with a scoring run, after its alert was sent. A flag is forgotten only when a later fiscal year does not flag the company, or its model does not suit it: a missing score, an unknown industry and another reading of the same year are no recovery."""
    stamp, today = now_utc.strftime("%Y-%m-%d %H:%M:%S"), now_utc.strftime("%Y-%m-%d")
    flagged, cleared = [(_LEDGER_BASELINE, None)], []
    conn = None
    try:
        conn = get_connection()
        stored = {r["ticker"]: r["fingerprint"] for r in conn.execute("SELECT ticker, fingerprint FROM alert_state WHERE engine = ? AND ticker != ?", (FORENSIC_ALERT_ENGINE, _LEDGER_BASELINE))}
        for result in results:
            for model in FORENSIC_MODELS:
                key = f"{result['ticker']}:{model}"
                if model in result["flags"]:
                    flagged.append((key, result["period_end"] or ""))
                elif key not in stored or INDUSTRY_UNKNOWN in result["unsuited"]:
                    continue
                elif model in result["unsuited"]:
                    cleared.append(key)
                elif result[model] is None:
                    continue
                elif not stored[key]:
                    flagged.append((key, result["period_end"] or ""))
                elif _is_later_fiscal_year(result["period_end"], stored[key]):
                    cleared.append(key)
        cleared += [key for key in stored if key.rsplit(":", 1)[0] not in set(tracked)]
        conn.executemany("DELETE FROM alert_state WHERE engine = ? AND ticker = ?", [(FORENSIC_ALERT_ENGINE, key) for key in cleared])
        conn.executemany(
            "INSERT INTO alert_state (engine, ticker, fingerprint, last_fired_utc, armed, fire_count, state_date) VALUES (?, ?, ?, ?, 0, 1, ?) "
            "ON CONFLICT(engine, ticker) DO UPDATE SET fingerprint = MAX(COALESCE(fingerprint, ''), COALESCE(excluded.fingerprint, '')), state_date = excluded.state_date",
            [(FORENSIC_ALERT_ENGINE, key, period_end, stamp, today) for key, period_end in flagged],
        )
        conn.commit()
    finally:
        if conn:
            conn.close()


def _flag_text(result: dict, model: str) -> str:
    if model == PIOTROSKI:
        return f"Piotroski F-Score {result['piotroski']} of {result['piotroski_checks']} (weak: under 4 in 9 checks passed)"
    if model == ALTMAN:
        return f"Altman Z-Score {result['altman']:.2f} (distress zone, below {ALTMAN_Z_DISTRESS})"
    return f"Beneish M-Score {result['beneish']:.2f} (above the {BENEISH_M_FLAG} manipulation threshold)"


def alert_text(due: List[dict]) -> str:
    """One message for the whole run."""
    lines = [f"⚠️ Forensic Accounting Alert — {len(due)} {'company' if len(due) == 1 else 'companies'} newly flagged, or still flagged on a new year's accounts"]
    for result in due:
        source = "" if result["source_label"] == ADAPTERS[provenance.YAHOO].label else f", {result['source_label']}"
        lines.append(f"• {result['ticker']} ({result['company_name']}), year to {result['period_end']}{source}: " + "; ".join(_flag_text(result, m) for m in result["new_flags"]))
    models = {m for result in due for m in result["new_flags"]}
    lines += ["", "These are statistical signals from annual accounts, not findings: read the latest annual report before acting."]
    if BENEISH in models:
        lines.append("Beneish: fast sales growth or an acquisition alone can raise this score.")
    if ALTMAN in models:
        lines.append("Altman: airlines, supermarkets and others paid before they pay suppliers often score low without being in distress.")
    lines.append("Companies already flagged are listed in the Forensic Screener.")
    return "\n".join(lines)

