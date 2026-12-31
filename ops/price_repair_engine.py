import hashlib
import json
import logging
import math
import os
import stat
import tempfile
import threading
from datetime import date
from pathlib import Path

import pandas as pd

from helpers.cache_refresh_helpers import request_cache_refresh
from config import DATA_DIR, HISTORICAL_DIR
from constants import DAILY_BAR_COLUMNS
from db.database import get_connection
from markets.price_age import bar_price_time
from quant.indicators import dead_quote_start
from quant.quant_signals import QuantEngine
from reports.reports_engine import mark_quant_signals_written
from time_engine import closed_days
from utils import contained_ticker_path, normalize_ticker, safe_ticker_filename, write_parquet_atomic
from data_sources import bar_fills
from data_sources.yahoo_engine import yahoo_engine


logger = logging.getLogger(__name__)

BAR_FIELDS = DAILY_BAR_COLUMNS
# The only London tickers with quant_signals rows stored one day early, and the days between which those rows lie.
EARLY_ROWS_TICKERS = ("AAF.L", "AUTO.L", "EDV.L", "FRES.L", "RMV.L", "SVT.L", "UU.L")
EARLY_ROWS_SPAN = ("2025-05-26", "2025-10-19")
REPAIRS_PATH = DATA_DIR / "price_repairs.json"
_repair_lock = threading.Lock()


class PriceRepairError(ValueError):
    pass


def _history_path(ticker):
    safe_ticker = safe_ticker_filename(normalize_ticker(ticker))
    if not safe_ticker:
        raise PriceRepairError("Invalid ticker.")
    expected_name = f"{safe_ticker}.parquet"
    with os.scandir(HISTORICAL_DIR) as entries:
        for entry in entries:
            if entry.name == expected_name and entry.is_file(follow_symlinks=False):
                return entry.path
    raise PriceRepairError("No stored daily history exists for this ticker.")


def _bar(row):
    return {field: float(row[field]) for field in BAR_FIELDS}


def _read_history(ticker):
    path = _history_path(ticker)
    if not os.path.isfile(path):
        raise PriceRepairError("No stored daily history exists for this ticker.")
    return path, pd.read_parquet(path)


def _row_for_date(df, bar_date):
    matched = df.loc[df.index.strftime("%Y-%m-%d") == bar_date]
    return _bar(matched.iloc[0]) if len(matched) == 1 else None


def _fingerprint(path):
    with open(path, "rb") as file:
        return hashlib.sha256(file.read()).hexdigest()


def _validate_bar(bar):
    values = {field: float(bar[field]) for field in BAR_FIELDS}
    if any(not math.isfinite(v) for v in values.values()):
        raise PriceRepairError("OHLCV values must be finite numbers.")
    if any(values[field] <= 0 for field in BAR_FIELDS[:4]) or values["Volume"] < 0:
        raise PriceRepairError("Prices must be positive and volume cannot be negative.")
    if values["High"] < max(values["Open"], values["Close"], values["Low"]) or values["Low"] > min(values["Open"], values["Close"]):
        raise PriceRepairError("High and low must contain the open and close prices.")
    if values["Volume"] != int(values["Volume"]):
        raise PriceRepairError("Volume must be a whole number.")
    return values


def _assess_yahoo_bar(bar, previous, following):
    if bar is None:
        return False, "Yahoo has no bar for this date; enter verified OHLCV manually."
    adjacent = [item["Close"] for item in (previous, following) if item]
    if adjacent and bar["Close"] > max(adjacent) * 10 and bar["Volume"] == 0:
        return False, "Yahoo's bar is over 10 times adjacent closes and has zero volume; verify OHLCV manually."
    return True, "Yahoo's bar is available; compare it with adjacent closes before using it."


def _validate_against_neighbors(bar, previous, following):
    adjacent = [item["Close"] for item in (previous, following) if item]
    if adjacent and max(bar[field] for field in BAR_FIELDS[:4]) > max(adjacent) * 10:
        raise PriceRepairError("Replacement prices are over 10 times adjacent closes. Verify the correct historical OHLCV before repairing.")


def _check_repair_neighbors(df, pos):
    previous = _bar(df.iloc[pos - 1]) if pos else None
    following = _bar(df.iloc[pos + 1]) if pos + 1 < len(df) else None
    return previous, following


def yahoo_bar_status(ticker, bar_date, bar):
    _, df = _read_history(ticker)
    positions = [i for i, value in enumerate(df.index.strftime("%Y-%m-%d")) if value == bar_date]
    if len(positions) != 1:
        raise PriceRepairError("That date is not present in stored daily history.")
    pos = positions[0]
    previous, following = _check_repair_neighbors(df, pos)
    return _assess_yahoo_bar(bar, previous, following)


def _saved_repairs():
    if not REPAIRS_PATH.exists():
        return {}
    with open(REPAIRS_PATH) as file:
        return json.load(file)


def apply_saved_repairs(ticker, df):
    corrections = _saved_repairs().get(ticker, {})
    if not corrections or df.empty:
        return df
    df = df.copy()
    for bar_date, bar in corrections.items():
        if bar_date == "_removed_dates":
            continue
        index = pd.Timestamp(bar_date)
        if index in df.index:
            for field in BAR_FIELDS:
                df.loc[index, field] = bar[field]
        else:
            df.loc[index, list(BAR_FIELDS)] = [bar[field] for field in BAR_FIELDS]
    removed_dates = [pd.Timestamp(value) for value in corrections.get("_removed_dates", [])]
    if removed_dates:
        df = df.drop(index=df.index.intersection(removed_dates))
    return df.sort_index()


def repaired_dates(ticker) -> set:
    """YYYY-MM-DD days the operator corrected or removed in Repair Data."""
    corrections = _saved_repairs().get(ticker, {})
    days = [day for day in corrections if day != "_removed_dates"] + corrections.get("_removed_dates", [])
    return {pd.Timestamp(day).date().isoformat() for day in days}


def _write_repairs(repairs):
    fd, temporary = tempfile.mkstemp(prefix=".price-repairs-", suffix=".json", dir=REPAIRS_PATH.parent)
    try:
        with os.fdopen(fd, "w") as file:
            json.dump(repairs, file, indent=2)
        os.replace(temporary, REPAIRS_PATH)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _restore_repairs(previous):
    if previous is None:
        REPAIRS_PATH.unlink(missing_ok=True)
    else:
        _write_repairs(previous)


def _refresh_portfolio_caches():
    from accounts.accounts_engine import refresh_all_trading_performance_caches
    from risk.risk_orchestrator_engine import run_scan
    from risk.xray_engine import run_xray_precompute

    refreshed = run_xray_precompute()
    run_scan()
    refresh_all_trading_performance_caches()
    return refreshed


def refresh_downstream(ticker, from_date, history):
    from ml.ml_backfill_engine import rebuild_quant_history
    from db.helpers import get_portfolio_watchlist_tickers

    try:
        history_rows = rebuild_quant_history(ticker, history, from_date)
    except Exception:
        logger.exception("Indicator history rebuild failed for %s from %s", ticker, from_date)
        history_rows = None
    mark_quant_signals_written()
    if ticker not in get_portfolio_watchlist_tickers():
        caches = "not_in_scope"
    elif request_cache_refresh(f"price-repair:{ticker}", _refresh_portfolio_caches) is None:
        caches = "unavailable"
    else:
        caches = "queued"
    return {"history_rows_rebuilt": history_rows, "portfolio_caches": caches}


def _delete_quant_rows(ticker, condition="1 = 1", params=()):
    conn = None
    try:
        conn = get_connection()
        conn.execute(f"DELETE FROM quant_signals WHERE ticker = ? AND {condition}", (ticker, *params))
        conn.commit()
    finally:
        if conn:
            conn.close()


def clean_stored_bar_artifacts(directory):
    """Cleanup run once per migration marker by db.schema.migrate_db: applies the writer's bar cleaning (days without a session, unit flips, off-scale bars, listing breaks, dead quotes) to the stored daily bars, then rebuilds the quant_signals rows of each changed ticker that has any (all deleted first when the start of its history was trimmed, else those of the dropped days). A history that is still a dead quote loses its rows after its first dead bar; SPY comes from the same folder so it never reaches Yahoo. Returns the number of files rewritten."""
    from daily_history_writer import clean_bars, drop_closed_day_bars
    from ml.anomaly_engine import forget_newest_days
    from ml.ml_backfill_engine import rebuild_quant_history, spy_benchmark_frame

    directory = Path(directory)
    spy = None
    spy_failed = False
    rewritten = 0
    failed = []
    for path in sorted(directory.glob("*.parquet")):
        ticker = path.stem
        if ticker.endswith("_BASELINE"):
            continue
        try:
            df = pd.read_parquet(path)
        except (OSError, ValueError) as e:
            logger.warning("Skipping unreadable history file %s: %s", path.name, e)
            continue
        if not set(BAR_FIELDS) <= set(df.columns):
            continue
        try:
            fixed = clean_bars(ticker, df)
            # A file holding nothing but closed days keeps its bars: an empty history file has no last bar to read.
            if fixed.empty:
                continue
            dead_from = dead_quote_start(fixed)
            if dead_from is not None:
                _delete_quant_rows(ticker, "date > ?", (fixed.index[dead_from].strftime("%Y-%m-%d"),))
            if fixed is df:
                continue
            forget_newest_days(ticker)
            conn = None
            try:
                conn = get_connection()
                has_rows = conn.execute("SELECT 1 FROM quant_signals WHERE ticker = ? LIMIT 1", (ticker,)).fetchone() is not None
            finally:
                if conn:
                    conn.close()
            # A first bar on a closed day is not a trimmed start: the rows older than the file cannot be rebuilt.
            if has_rows and fixed.index[0] > drop_closed_day_bars(ticker, df).index[0]:
                _delete_quant_rows(ticker)
            elif has_rows:
                for day in df.index.difference(fixed.index).strftime("%Y-%m-%d"):
                    _delete_quant_rows(ticker, "date = ?", (day,))
            rebuild = has_rows and dead_from is None
            if rebuild and spy is None and not spy_failed:
                try:
                    spy = spy_benchmark_frame(pd.read_parquet(directory / "SPY.parquet"))
                except (OSError, ValueError, KeyError) as e:
                    spy_failed = True
                    logger.warning("SPY history unavailable, quant_signals rows of changed tickers are left for the next backfill: %s", e)
            if rebuild and spy is not None:
                rebuild_quant_history(ticker, fixed, "", spy_df=spy)
            write_parquet_atomic(fixed, path)
            rewritten += 1
        except Exception:
            logger.exception("Stored daily bars of %s could not be cleaned", ticker)
            failed.append(ticker)
    if failed:
        raise PriceRepairError(f"{len(failed)} stored history file(s) could not be cleaned: {', '.join(failed[:10])}")
    return rewritten


def _closed_day_rows(conn, table, day_column="date", price_column="close_price"):
    """(ticker, day) of the priced rows of `table` whose `day_column` is a day the ticker's exchange held no session; a ticker whose exchange is not certain is left out."""
    from daily_history_writer import exchange_is_known, history_exchange

    tickers = [row[0] for row in conn.execute(f"SELECT DISTINCT ticker FROM {table}")]
    exchanges = {ticker: history_exchange(ticker) for ticker in tickers if exchange_is_known(ticker)}
    days = pd.DatetimeIndex([row[0] for row in conn.execute(f"SELECT DISTINCT {day_column} FROM {table} WHERE {day_column} IS NOT NULL")])
    shut = {exchange: set(days[closed_days(exchange, days)].strftime("%Y-%m-%d")) for exchange in set(exchanges.values())}
    wanted = sorted(set().union(*shut.values()))
    rows = conn.execute(f"SELECT ticker, {day_column} FROM {table} WHERE {price_column} IS NOT NULL AND {day_column} IN (SELECT value FROM json_each(?))", (json.dumps(wanted),))
    return [(ticker, day) for ticker, day in rows if ticker in exchanges and day in shut[exchanges[ticker]]]


def _next_session_rows(conn, ticker, directory):
    """Days of `ticker` within EARLY_ROWS_SPAN whose stored volume is that of the next session and not their own."""
    rows = conn.execute("SELECT date, volume FROM quant_signals WHERE ticker = ? AND date BETWEEN ? AND ? AND volume > 0", (ticker, *EARLY_ROWS_SPAN)).fetchall()
    if not rows:
        return []
    volume = pd.read_parquet(contained_ticker_path(directory, ticker, ".parquet"), columns=["Volume"])["Volume"]
    volume.index = volume.index.strftime("%Y-%m-%d")
    days = []
    for day, stored in rows:
        later = volume[volume.index > day]
        if len(later) and stored == later.iloc[0] and stored != volume.get(day):
            days.append(day)
    return days


def delete_misdated_quant_rows(directory):
    """Cleanup run once by db.schema.migrate_db: deletes the priced quant_signals and score_history rows of days the ticker's exchange was shut (a weekend row without a price holds sentiment and stays) and the quant_signals rows of EARLY_ROWS_TICKERS that hold the next session's bar, and opens again the price range outcomes measured on a shut day. Returns the number of quant_signals rows deleted. Raises PriceRepairError after that work when a history of EARLY_ROWS_TICKERS cannot be read, so the caller runs it again."""
    conn = None
    unread = []
    try:
        conn = get_connection()
        early = []
        for ticker in EARLY_ROWS_TICKERS:
            try:
                early += [(ticker, day) for day in _next_session_rows(conn, ticker, directory)]
            except (OSError, ValueError) as e:
                logger.warning("The rows of %s stored one day early cannot be told, its history cannot be read: %s", ticker, e)
                unread.append(ticker)
        closed = _closed_day_rows(conn, "quant_signals")
        scores = _closed_day_rows(conn, "score_history")
        deleted = conn.executemany("DELETE FROM quant_signals WHERE ticker = ? AND date = ? AND close_price IS NOT NULL", sorted({*early, *closed})).rowcount
        conn.executemany("DELETE FROM score_history WHERE ticker = ? AND date = ?", scores)
        conn.executemany(
            "UPDATE predicted_movers_history SET actual_price = NULL, actual_date = NULL, direction_correct = NULL, within_band_correct = NULL WHERE ticker = ? AND actual_date = ?",
            sorted(set(_closed_day_rows(conn, "predicted_movers_history", "actual_date", "actual_price"))))
        conn.commit()
        if unread:
            raise PriceRepairError(f"The history of {', '.join(unread)} cannot be read, so their rows stored one day early are left in place")
        return max(deleted, 0)
    finally:
        if conn:
            conn.close()


def remove_daily_bar(ticker, bar_date, fingerprint):
    date.fromisoformat(bar_date)
    path, df = _read_history(ticker)
    if _fingerprint(path) != fingerprint:
        raise PriceRepairError("Stored history changed since Check. Run Check again.")
    dates = df.index.strftime("%Y-%m-%d")
    positions = [i for i, value in enumerate(dates) if value == bar_date]
    if len(positions) != 1:
        raise PriceRepairError("That date is not present in stored daily history.")
    pos = positions[0]
    if len(df) < 2:
        raise PriceRepairError("The only remaining historical bar cannot be removed.")
    with open(path, "rb") as file:
        original_bytes = file.read()
    original_mode = stat.S_IMODE(os.stat(path).st_mode)
    updated_df = df.drop(df.index[pos])
    latest_bar = _bar(updated_df.iloc[-1])
    with _repair_lock:
        prior_repairs = _saved_repairs() if REPAIRS_PATH.exists() else None
        updated_repairs = {} if prior_repairs is None else json.loads(json.dumps(prior_repairs))
        ticker_repairs = updated_repairs.setdefault(ticker, {})
        ticker_repairs.pop(bar_date, None)
        removed_dates = set(ticker_repairs.get("_removed_dates", []))
        removed_dates.add(bar_date)
        ticker_repairs["_removed_dates"] = sorted(removed_dates)
        try:
            fd, temporary = tempfile.mkstemp(prefix=".price-repair-remove-", suffix=".parquet", dir=HISTORICAL_DIR)
            os.close(fd)
            try:
                updated_df.to_parquet(temporary, engine="pyarrow")
                os.chmod(temporary, original_mode)
                if _fingerprint(path) != fingerprint:
                    raise PriceRepairError("Stored history changed during removal. Run Check again.")
                os.replace(temporary, path)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
            if updated_repairs != prior_repairs:
                if updated_repairs:
                    _write_repairs(updated_repairs)
                else:
                    REPAIRS_PATH.unlink(missing_ok=True)
            conn = None
            try:
                conn = get_connection()
                conn.execute("DELETE FROM quant_signals WHERE ticker=? AND date=?", (ticker, bar_date))
                conn.execute("DELETE FROM score_history WHERE ticker=? AND date=?", (ticker, bar_date))
                bar_fills.forget(conn, ticker, bar_date)
                conn.commit()
            finally:
                if conn:
                    conn.close()
        except Exception:
            fd, rollback_path = tempfile.mkstemp(prefix=".price-repair-remove-rollback-", dir=HISTORICAL_DIR)
            try:
                with os.fdopen(fd, "wb") as file:
                    file.write(original_bytes)
                os.chmod(rollback_path, original_mode)
                os.replace(rollback_path, path)
            finally:
                if os.path.exists(rollback_path):
                    os.unlink(rollback_path)
                _restore_repairs(prior_repairs)
            raise
    QuantEngine().analyze_ticker(ticker)
    conn = None
    try:
        conn = get_connection()
        row = conn.execute("SELECT currency FROM stock_signals WHERE ticker=?", (ticker,)).fetchone()
        conn.execute("UPDATE stock_signals SET current_price=?, price_time=? WHERE ticker=?",
                     (latest_bar["Close"], bar_price_time(ticker, row["currency"] if row else None, updated_df.index[-1].date()), ticker))
        conn.commit()
    finally:
        if conn:
            conn.close()
    return {"ticker": ticker, "date": bar_date, "removed": True,
            "downstream": refresh_downstream(ticker, bar_date, updated_df)}


def check_daily_bar(ticker, bar_date):
    path, df = _read_history(ticker)
    if not bar_date:
        bar_date = df.index[-1].strftime("%Y-%m-%d")
    date.fromisoformat(bar_date)
    dates = df.index.strftime("%Y-%m-%d")
    positions = [i for i, value in enumerate(dates) if value == bar_date]
    if len(positions) != 1:
        raise PriceRepairError("That date is not present in stored daily history.")
    pos = positions[0]
    fresh = yahoo_engine.get_price_history([ticker], period="2y", interval="1d", force_refresh=True).get(ticker)
    yahoo_bar = _row_for_date(fresh, bar_date) if fresh is not None and not fresh.empty else None
    previous, following = _check_repair_neighbors(df, pos)
    yahoo_usable, yahoo_note = _assess_yahoo_bar(yahoo_bar, previous, following)
    conn = None
    try:
        conn = get_connection()
        quant = conn.execute("SELECT close_price, volume FROM quant_signals WHERE ticker=? AND date=?", (ticker, bar_date)).fetchone()
        score = conn.execute("SELECT close_price FROM score_history WHERE ticker=? AND date=?", (ticker, bar_date)).fetchone()
        stock = conn.execute("SELECT current_price FROM stock_signals WHERE ticker=?", (ticker,)).fetchone()
    finally:
        if conn:
            conn.close()
    return {
        "ticker": ticker, "date": bar_date, "fingerprint": _fingerprint(path),
        "stored": _bar(df.iloc[pos]), "yahoo": yahoo_bar,
        "previous": previous,
        "next": following,
        "yahoo_usable": yahoo_usable,
        "yahoo_note": yahoo_note,
        "quant_close": quant[0] if quant else None,
        "score_close": score[0] if score else None,
        "current_price": stock[0] if stock else None,
        "is_latest": pos == len(df) - 1,
        "saved_repair": _saved_repairs().get(ticker, {}).get(bar_date),
    }


def repair_daily_bar(ticker, bar_date, fingerprint, replacement):
    date.fromisoformat(bar_date)
    replacement = _validate_bar(replacement)
    path, df = _read_history(ticker)
    if _fingerprint(path) != fingerprint:
        raise PriceRepairError("Stored history changed since Check. Run Check again.")
    with open(path, "rb") as file:
        original_bytes = file.read()
    original_mode = stat.S_IMODE(os.stat(path).st_mode)
    dates = df.index.strftime("%Y-%m-%d")
    positions = [i for i, value in enumerate(dates) if value == bar_date]
    if len(positions) != 1:
        raise PriceRepairError("That date is not present in stored daily history.")
    pos = positions[0]
    previous, following = _check_repair_neighbors(df, pos)
    _validate_against_neighbors(replacement, previous, following)
    for field, value in replacement.items():
        df.iloc[pos, df.columns.get_loc(field)] = value
    directory = os.path.dirname(path)
    with _repair_lock:
        prior_repairs = _saved_repairs() if REPAIRS_PATH.exists() else None
        updated_repairs = {} if prior_repairs is None else json.loads(json.dumps(prior_repairs))
        ticker_repairs = updated_repairs.setdefault(ticker, {})
        ticker_repairs[bar_date] = replacement
        removed_dates = set(ticker_repairs.get("_removed_dates", []))
        removed_dates.discard(bar_date)
        if removed_dates:
            ticker_repairs["_removed_dates"] = sorted(removed_dates)
        else:
            ticker_repairs.pop("_removed_dates", None)
        _write_repairs(updated_repairs)
        replaced = False
        try:
            fd, temporary = tempfile.mkstemp(prefix=".price-repair-", suffix=".parquet", dir=directory)
            os.close(fd)
            try:
                df.to_parquet(temporary, engine="pyarrow")
                os.chmod(temporary, original_mode)
                if _fingerprint(path) != fingerprint:
                    raise PriceRepairError("Stored history changed during Repair. Run Check again.")
                os.replace(temporary, path)
                replaced = True
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)

            conn = None
            try:
                conn = get_connection()
                conn.execute("UPDATE quant_signals SET close_price=?, volume=? WHERE ticker=? AND date=?",
                             (replacement["Close"], int(replacement["Volume"]), ticker, bar_date))
                conn.execute("UPDATE score_history SET close_price=? WHERE ticker=? AND date=?",
                             (replacement["Close"], ticker, bar_date))
                conn.commit()
            finally:
                if conn:
                    conn.close()
        except Exception:
            try:
                if replaced:
                    fd, rollback_path = tempfile.mkstemp(prefix=".price-repair-rollback-", dir=directory)
                    try:
                        with os.fdopen(fd, "wb") as file:
                            file.write(original_bytes)
                        os.chmod(rollback_path, original_mode)
                        os.replace(rollback_path, path)
                    finally:
                        if os.path.exists(rollback_path):
                            os.unlink(rollback_path)
            finally:
                _restore_repairs(prior_repairs)
            raise
    QuantEngine().analyze_ticker(ticker)
    return {"ticker": ticker, "date": bar_date, "replacement": replacement, "is_latest": pos == len(df) - 1,
            "downstream": refresh_downstream(ticker, bar_date, df)}
