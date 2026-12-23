from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from typing import Optional

import numpy as np
import pandas as pd

from config import load_config
from db.database import get_connection
from data_engine import load_or_fetch_daily_history
from db.helpers import get_portfolio_watchlist_tickers
from helpers.fundamentals_helpers import get_instrument_type
from helpers.price_history_helpers import load_daily_close, session_window_returns
from quant.indicators import lasting_price_jumps, looks_like_unadjusted_split
from reports.reports_engine import get_listing_labels
from time_engine import parse_stored_utc
from utils import ignored_tickers_set, is_excluded_from_yahoo_fetch, is_missing_sector, normalize_currency_bucket, normalize_ticker

# GUI name: "Sector-Relative Momentum". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.

WINDOWS = (63, 126)
DEFAULT_WINDOW = 63
MIN_PEERS = 5
RETENTION_DAYS = 30
HISTORY_TAIL_ROWS = 260
READ_BATCH = 900

SCOPE_PORTFOLIO_WATCHLIST = "portfolio_watchlist"
SCOPE_UNIVERSE = "universe"

STATUS_OK = "ok"
STATUS_LABELS = {
    STATUS_OK: "Scored",
    "no_metadata": "No sector data on file",
    "not_equity": "Not an equity (funds and ETFs are not ranked)",
    "no_sector": "Sector unknown",
    "no_currency": "Quote currency unknown",
    "no_history": "No cached price history",
    "insufficient_history": "Not enough aligned price history",
    "unadjusted_split": "Price history has a jump that looks like an unadjusted split",
    "small_cohort": f"Fewer than {MIN_PEERS} comparable peers",
    "not_computed": "Not computed yet",
}


def _now_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _classify(row: Optional[dict]) -> str:
    """Why a stock_signals row cannot join a peer cohort ('ok' when it can)."""
    if row is None:
        return "no_metadata"
    if get_instrument_type(row.get("quote_type"), "") != "Equity":
        return "not_equity"
    if is_missing_sector(row.get("sector")):
        return "no_sector"
    if not row.get("currency"):
        return "no_currency"
    return STATUS_OK


def _load_signal_rows(conn, tickers: Optional[list[str]] = None) -> dict[str, dict]:
    sql = "SELECT ticker, company_name, sector, currency, quote_type FROM stock_signals"
    if tickers is None:
        return {r["ticker"]: dict(r) for r in conn.execute(sql).fetchall()}
    rows: dict[str, dict] = {}
    for start in range(0, len(tickers), READ_BATCH):
        batch = tickers[start:start + READ_BATCH]
        placeholders = ",".join("?" * len(batch))
        for r in conn.execute(f"{sql} WHERE ticker IN ({placeholders})", batch).fetchall():
            rows[r["ticker"]] = dict(r)
    return rows


def _load_close(ticker: str) -> Optional[pd.Series]:
    return load_daily_close(ticker, read_only=True, tail=HISTORY_TAIL_ROWS)


def _unadjusted_split(ticker: str, close: pd.Series) -> bool:
    """Reads the volumes only of the few tickers with a lasting jump. Judged on the stored history, not on quant_signals.split_suspect: some tickers of the pool are never quant-scanned."""
    if not lasting_price_jumps(close):
        return False
    history = load_or_fetch_daily_history(ticker, cache_only=True, read_only=True)
    return history is not None and looks_like_unadjusted_split(history.dropna(subset=["Close", "Volume"]))


def _leave_one_out_median(returns: pd.Series) -> pd.Series:
    """Median of every other member's return, so one extreme performer cannot skew the peer return."""
    values = returns.to_numpy()
    return pd.Series([np.median(np.delete(values, k)) for k in range(len(values))], index=returns.index)


def score_cohort(
    closes: pd.DataFrame, sessions: int, *, sector: str, currency: str, computed_at: str,
) -> tuple[list[dict], dict[str, str]]:
    """Scores one sector x currency cohort. Returns (rows for every eligible member, {ticker: status} for the members that could not be scored)."""
    window = session_window_returns(closes, sessions)
    if window is None:
        return [], {t: "insufficient_history" for t in closes.columns}
    start, as_of, returns = window
    failed = {t: "insufficient_history" for t in closes.columns if t not in returns.index}

    n = len(returns)
    base = {
        "window_sessions": sessions,
        "as_of_date": as_of.strftime("%Y-%m-%d"),
        "window_start_date": start.strftime("%Y-%m-%d"),
        "sector": sector,
        "currency": currency,
        "cohort_size": n,
        "peer_count": n - 1,
        "computed_at": computed_at,
    }
    if n - 1 < MIN_PEERS:
        return [{**base, "ticker": t, "status": "small_cohort"} for t in returns.index], failed

    peer_return = _leave_one_out_median(returns)
    relative_pp = ((returns - peer_return) * 100).round(8)
    percentile = (relative_pp.rank(method="average") - 1) / (n - 1) * 100
    order = sorted(returns.index, key=lambda t: (-relative_pp[t], t))
    rows = [
        {
            **base,
            "ticker": t,
            "status": STATUS_OK,
            "own_return": float(returns[t]),
            "peer_return": float(peer_return[t]),
            "relative_return_pp": float(relative_pp[t]),
            "rank": rank,
            "percentile": float(percentile[t]),
        }
        for rank, t in enumerate(order, start=1)
    ]
    return rows, failed


def _revision(rows: list[dict], sessions: int) -> str:
    parts = [f"{r['ticker']}:{r['own_return']:.8f}" for r in sorted(rows, key=lambda r: r["ticker"])]
    return hashlib.sha1(f"{sessions}|{'|'.join(parts)}".encode()).hexdigest()[:12]


def _save(rows: list[dict]) -> None:
    conn = None
    try:
        conn = get_connection()
        conn.executemany(
            """
            INSERT OR REPLACE INTO sector_relative_momentum_results
                (ticker, window_sessions, as_of_date, status, sector, currency, window_start_date,
                 cohort_size, peer_count, own_return, peer_return, relative_return_pp, rank,
                 percentile, input_revision, computed_at)
            VALUES (:ticker, :window_sessions, :as_of_date, :status, :sector, :currency, :window_start_date,
                    :cohort_size, :peer_count, :own_return, :peer_return, :relative_return_pp, :rank,
                    :percentile, :input_revision, :computed_at)
            """,
            [{k: r.get(k) for k in (
                "ticker", "window_sessions", "as_of_date", "status", "sector", "currency", "window_start_date",
                "cohort_size", "peer_count", "own_return", "peer_return", "relative_return_pp", "rank",
                "percentile", "input_revision", "computed_at",
            )} for r in rows],
        )
        if rows:
            # Keyed to computed_at, not as_of_date: a cohort with stale parquet can trail the newest as-of by months, and an as_of cutoff deleted the scored rows just written.
            ran_at = parse_stored_utc(max(r["computed_at"] for r in rows))
            cutoff = (ran_at - timedelta(days=RETENTION_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
            conn.execute("DELETE FROM sector_relative_momentum_results WHERE computed_at < ?", (cutoff,))
        conn.commit()
    finally:
        if conn:
            conn.close()


def run_sector_relative_momentum() -> dict:
    """Ranks every eligible equity in the stock_signals peer pool against its sector x currency cohort over each window; persists scored rows for the whole pool and unavailable-reason rows only for Portfolio/Watchlist tickers and unadjusted splits (so the newest run states why such a ticker has no rank)."""
    from quant.quant_signals import QuantEngine

    computed_at = _now_str()
    # A ticker outside it keeps its last stored bars; enough of them would hold a cohort's calendar on an old date.
    scope = QuantEngine._scan_scope()
    ignored = ignored_tickers_set(load_config())
    display = set(get_portfolio_watchlist_tickers())

    conn = None
    try:
        conn = get_connection()
        signal_rows = _load_signal_rows(conn)
    finally:
        if conn:
            conn.close()

    cohorts: dict[tuple, list[str]] = {}
    unavailable: dict[str, tuple[str, Optional[str], Optional[str]]] = {}
    for ticker in display - set(signal_rows):
        unavailable[ticker] = ("no_metadata", None, None)
    for ticker, row in signal_rows.items():
        if is_excluded_from_yahoo_fetch(ticker, ignored) or (scope is not None and normalize_ticker(ticker) not in scope and ticker not in display):
            continue
        status = _classify(row)
        if status != STATUS_OK:
            if ticker in display:
                unavailable[ticker] = (status, row.get("sector"), normalize_currency_bucket(row.get("currency")))
            continue
        cohorts.setdefault((row["sector"].strip(), normalize_currency_bucket(row["currency"])), []).append(ticker)

    splits: set[str] = set()
    closes_by_cohort: dict[tuple, pd.DataFrame] = {}
    for (sector, currency), tickers in cohorts.items():
        series = {}
        for t in tickers:
            close = _load_close(t)
            if close is not None and _unadjusted_split(t, close):
                splits.add(t)
                unavailable[t] = ("unadjusted_split", sector, currency)
            elif close is not None:
                series[t] = close
            elif t in display:
                unavailable[t] = ("no_history", sector, currency)
        if series:
            closes_by_cohort[(sector, currency)] = pd.DataFrame(series).sort_index()

    out_rows: list[dict] = []
    scored_by_window: dict[int, int] = {}
    for sessions in WINDOWS:
        window_rows: list[dict] = []
        window_failed: dict[str, tuple] = {}
        for (sector, currency), closes in closes_by_cohort.items():
            rows, failed = score_cohort(
                closes, sessions, sector=sector, currency=currency, computed_at=computed_at,
            )
            window_rows.extend(rows)
            window_failed.update({t: (s, sector, currency) for t, s in failed.items()})
        scored_rows = [r for r in window_rows if r["status"] == STATUS_OK]
        scored_by_window[sessions] = len(scored_rows)
        revision = _revision(scored_rows, sessions)
        run_as_of = max(
            (r["as_of_date"] for r in (scored_rows or window_rows)),
            default=datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        )
        for r in window_rows:
            r["input_revision"] = revision
            if r["status"] != STATUS_OK:
                r["as_of_date"] = run_as_of
            if r["status"] == STATUS_OK or r["ticker"] in display:
                out_rows.append(r)

        present = {r["ticker"] for r in window_rows}
        for ticker in (display | splits) - present:
            status, sector, currency = unavailable.get(ticker) or window_failed.get(ticker) or ("not_computed", None, None)
            out_rows.append({
                "ticker": ticker, "window_sessions": sessions, "as_of_date": run_as_of, "status": status,
                "sector": sector, "currency": currency, "computed_at": computed_at,
            })

    _save(out_rows)
    return {"scored": scored_by_window[DEFAULT_WINDOW], "cohorts": len(closes_by_cohort), "stored": len(out_rows)}


def _latest_rows(conn, window: int, tickers: Optional[list[str]] = None) -> dict[str, dict]:
    """The newest run's rows, of `tickers` or of every ticker, so a ticker that run left out does not keep an old rank beside current ones; every run stores a row (scored, or with its reason) for each Portfolio and Watchlist ticker."""
    if tickers is None:
        newest_run = """
            SELECT * FROM sector_relative_momentum_results
            WHERE window_sessions = ? AND computed_at = (SELECT MAX(computed_at) FROM sector_relative_momentum_results)
        """
        return {r["ticker"]: dict(r) for r in conn.execute(newest_run, (window,)).fetchall()}
    rows: dict[str, dict] = {}
    for start in range(0, len(tickers), READ_BATCH):
        batch = tickers[start:start + READ_BATCH]
        placeholders = ",".join("?" * len(batch))
        # The unary + keeps SQLite on the ticker key; by computed_at it would read the whole run for a few tickers.
        for r in conn.execute(
            "SELECT * FROM sector_relative_momentum_results WHERE window_sessions = ? "
            "AND +computed_at = (SELECT MAX(computed_at) FROM sector_relative_momentum_results) "
            f"AND ticker IN ({placeholders})", (window, *batch)
        ).fetchall():
            rows[r["ticker"]] = dict(r)
    return rows


def get_latest_results(tickers: list[str], window: int = DEFAULT_WINDOW) -> dict[str, dict]:
    """Each ticker's row of the newest run for `window` — the one read path shared by the report, the Portfolio/Watchlist columns and the AI prompt."""
    if not tickers:
        return {}
    conn = None
    try:
        conn = get_connection()
        return _latest_rows(conn, window, tickers)
    finally:
        if conn:
            conn.close()


def get_column_values(tickers: list[str]) -> dict[str, dict]:
    """{ticker: {sector_rel_mom_63: pp, sector_rel_rank_63: rank, ...}} for the Portfolio/Watchlist optional columns; only scored rows contribute values."""
    values: dict[str, dict] = {}
    for window in WINDOWS:
        for ticker, row in get_latest_results(tickers, window).items():
            if row["status"] == STATUS_OK:
                values.setdefault(ticker, {}).update({
                    f"sector_rel_mom_{window}": row["relative_return_pp"],
                    f"sector_rel_rank_{window}": row["rank"],
                })
    return values


def get_report_rows(scope: str, window: int) -> list[dict]:
    """Rows for the report: scored rows first (strongest relative return first), then unavailable ones with their reason. Portfolio+Watchlist scope lists every member, including ones the newest run has no row for. `currency` is the quote currency; the stored cohort key (GBp and GBP in one "GBP" bucket) is `cohort_currency`."""
    if scope == SCOPE_PORTFOLIO_WATCHLIST:
        tickers = get_portfolio_watchlist_tickers()
        latest = get_latest_results(tickers, window)
        rows = [latest.get(t) or {"ticker": t, "window_sessions": window, "status": "not_computed"} for t in tickers]
    else:
        conn = None
        try:
            conn = get_connection()
            rows = list(_latest_rows(conn, window).values())
        finally:
            if conn:
                conn.close()
    listings = get_listing_labels([r["ticker"] for r in rows])
    for r in rows:
        listing = listings.get(r["ticker"], {})
        r["cohort_currency"] = r.pop("currency", None)
        r["company_name"] = listing.get("company_name")
        r["currency"] = listing.get("currency")
        r["exchange"] = listing.get("exchange")
        r["status_label"] = STATUS_LABELS.get(r["status"], r["status"])
    rows.sort(key=lambda r: (
        r["status"] != STATUS_OK,
        -(r.get("relative_return_pp") if r.get("relative_return_pp") is not None else 0.0),
        r["ticker"],
    ))
    return rows


def get_cohort_standing(ticker: str, window: int = DEFAULT_WINDOW, edge: int = 3) -> Optional[dict]:
    """The ticker's scored row plus the strongest/weakest members of its own cohort (same run, sector, currency and as-of date); `row` is None when the newest run has none for the ticker, and both lists are empty unless it is scored. Top and bottom lists never overlap."""
    conn = None
    try:
        conn = get_connection()
        row = _latest_rows(conn, window, [ticker]).get(ticker)
        if row is None or row["status"] != STATUS_OK:
            return {"row": row, "top": [], "bottom": []}
        members = [dict(r) for r in conn.execute(
            """
            SELECT ticker, relative_return_pp, rank FROM sector_relative_momentum_results
            WHERE window_sessions = ? AND computed_at = ? AND as_of_date = ? AND sector = ? AND currency = ? AND status = ?
            ORDER BY rank
            """,
            (window, row["computed_at"], row["as_of_date"], row["sector"], row["currency"], STATUS_OK),
        ).fetchall()]
    finally:
        if conn:
            conn.close()
    n = min(edge, len(members) // 2)
    return {"row": row, "top": members[:n], "bottom": members[len(members) - n:] if n else []}
