import logging
import sqlite3
import weakref
from datetime import datetime, timezone

from config import DB_PATH
from db.connection import (  # noqa: F401
    DatabaseInUse, DatabaseSwapInProgress, _RetryingConnection, _claim_connection_slot, _release_connection_slot,
    database_swap_gate, defer_write, is_lock_error, replaying_deferred_write, write_or_defer,
)

logger = logging.getLogger(__name__)


def get_connection() -> sqlite3.Connection:
    """sqlite3.Row enables column-name access (row['ticker'])."""
    # timeout=20.0 gracefully handles background thread write collisions; _RetryingConnection
    # adds a few extra jittered retries on top for the rarer case where even that 20s is exceeded.
    _claim_connection_slot()
    try:
        conn = sqlite3.connect(DB_PATH, timeout=20.0, factory=_RetryingConnection)
    except BaseException:
        _release_connection_slot()
        raise
    conn._slot = weakref.finalize(conn, _release_connection_slot)
    conn._slot.atexit = False
    # Each cursor is closed at once: a row-returning PRAGMA left unfinished blocks this connection's commit.
    conn.execute('PRAGMA journal_mode=WAL;').close()   # concurrent reads + writes
    conn.execute('PRAGMA synchronous=NORMAL;').close()  # significant write-perf gain in WAL mode
    conn.execute('PRAGMA temp_store=MEMORY;').close()   # keeps temp tables in RAM; avoids disk I/O under heavy scans
    conn.execute('PRAGMA mmap_size=134217728;').close() # 128 MB memory-map; cuts read latency for warm pages
    conn.row_factory = sqlite3.Row
    return conn


# Message types that don't need operator triage — never counted toward the unread badge.
AUTO_READ_MESSAGE_TYPES = {"Info", "Success", "Scheduler"}
MCP_MESSAGE_TYPE_PREFIX = "MCP "


def is_auto_read(message_type: str) -> bool:
    return message_type in AUTO_READ_MESSAGE_TYPES or message_type.startswith(MCP_MESSAGE_TYPE_PREFIX)


def insert_notification(message_type: str, message_text: str, logged_at: str) -> None:
    conn = None
    try:
        conn = get_connection()
        conn.execute(
            "INSERT INTO system_notifications (timestamp, message_type, message_text, is_read) VALUES (?, ?, ?, ?)",
            (logged_at, message_type, message_text, is_auto_read(message_type)),
        )
        conn.commit()
    finally:
        if conn:
            conn.close()


def log_notification(message_type: str, message_text: str) -> None:
    logged_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    try:
        write_or_defer("in-app notification", lambda: insert_notification(message_type, message_text, logged_at))
    except Exception as e:
        logger.error("Failed to log notification: %s", e)


def get_yahoo_api_stats(days: int = 8) -> list:
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute("""
            SELECT date,
                   SUM(calls) AS total_calls,
                   SUM(CASE WHEN interface = 'ipv4' THEN calls ELSE 0 END) AS ipv4_calls,
                   SUM(CASE WHEN interface = 'ipv6' THEN calls ELSE 0 END) AS ipv6_calls,
                   SUM(rate_limited) AS rate_limit_429,
                   SUM(failed) AS other_errors,
                   SUM(lib_logged_errors) AS yfinance_logged_errors
            FROM data_source_call_stats
            WHERE source = 'yahoo'
            GROUP BY date
            ORDER BY date DESC
            LIMIT ?
        """, (days,)).fetchall()
        return [dict(r) for r in rows]
    except Exception as e:
        logger.error("Failed to get Yahoo API stats: %s", e)
        return []
    finally:
        if conn:
            conn.close()


def get_yahoo_api_call_log(date_str: str) -> list:
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute("""
            SELECT substr(call_time, 1, 16) AS minute_ts, job_id,
                   CASE status WHEN 'ok' THEN 'success' WHEN 'rate_limited' THEN '429' ELSE 'error' END AS status,
                   COUNT(*) AS call_count,
                   SUM(lib_logged_errors) AS yf_logged_errors
            FROM data_source_call_log
            WHERE source = 'yahoo' AND date = ?
            GROUP BY minute_ts, job_id, status
            ORDER BY minute_ts ASC
        """, (date_str,)).fetchall()
        return [dict(r) for r in rows]
    except Exception as e:
        logger.error("Failed to get Yahoo API call log for %s: %s", date_str, e)
        return []
    finally:
        if conn:
            conn.close()


from db.schema import init_db, migrate_db  # noqa: E402
from db.etf import (  # noqa: E402
    get_etf_predictor_configs,
    get_etf_predictor_config,
    create_etf_predictor_config,
    update_etf_predictor_config,
    soft_delete_etf_predictor_config,
    log_etf_prediction,
    fill_etf_actual,
    get_etf_accuracy,
    get_recent_prediction_errors,
)
from db.helpers import (  # noqa: E402
    log_score_event,
    get_universe_tickers,
    get_ml_inference_tickers,
    get_stock_signal_tickers,
    get_mutual_fund_tickers,
    get_portfolio_watchlist_tickers,
    upsert_quant_signal,
    log_trap_phase,
    get_unresolved_trap_phases,
    update_trap_phase_actual,
    batch_update_trap_phase_actuals,
    get_trap_phase_accuracy,
    log_pattern_detection,
    get_unresolved_pattern_detections,
    batch_update_pattern_detection_actuals,
    get_pattern_detection_accuracy,
    get_unresolved_predicted_movers,
    batch_update_predicted_movers_actuals,
    get_predicted_movers_accuracy,
    get_auction_summary,
    get_ticker_registry,
    get_registry_spot_future_tickers,
    get_ticker_registry_row,
    get_ticker_registry_row_by_future,
    get_ticker_registry_row_by_exchange,
    upsert_ticker_registry_row,
    soft_delete_ticker_registry_row,
    get_instrument_sessions,
    upsert_instrument_session,
    record_nextcloud_talk_attempt,
    get_nextcloud_talk_today,
)
from db.account_store import (  # noqa: E402
    get_accounts,
    get_account,
    get_scraper_headers,
    create_account,
    update_account,
    soft_delete_account,
    get_transactions,
    get_transaction,
    add_transaction,
    update_transaction,
    delete_transaction,
    upsert_value_snapshot,
    get_value_history,
    upsert_value_snapshot_currency,
    get_value_history_currency,
    upsert_performance_cache,
    get_performance_cache,
    add_price_history,
    get_price_history,
    get_latest_price,
    get_price_as_of,
    get_watchlist_account,
    get_watchlist_items,
    add_watchlist_item,
    delete_watchlist_items,
    remove_watchlist_ticker,
    get_watchlist_tickers,
    get_all_account_tickers,
    get_account_traded_tickers,
    create_pending_topup,
    get_unresolved_pending_topups,
    get_pending_topup,
    resolve_pending_topup,
    get_treasury_bill,
    update_treasury_bill_auto_reinvest,
    get_benchmark_tickers,
    replace_benchmark_tickers,
)

__all__ = [
    "get_connection",
    "log_notification",
    "get_yahoo_api_stats",
    "get_yahoo_api_call_log",
    "init_db",
    "migrate_db",
    "get_etf_predictor_configs",
    "get_etf_predictor_config",
    "create_etf_predictor_config",
    "update_etf_predictor_config",
    "soft_delete_etf_predictor_config",
    "log_etf_prediction",
    "fill_etf_actual",
    "get_etf_accuracy",
    "get_recent_prediction_errors",
    "log_score_event",
    "get_universe_tickers",
    "get_ml_inference_tickers",
    "get_stock_signal_tickers",
    "get_mutual_fund_tickers",
    "get_portfolio_watchlist_tickers",
    "upsert_quant_signal",
    "log_trap_phase",
    "get_unresolved_trap_phases",
    "update_trap_phase_actual",
    "batch_update_trap_phase_actuals",
    "get_trap_phase_accuracy",
    "log_pattern_detection",
    "get_unresolved_pattern_detections",
    "batch_update_pattern_detection_actuals",
    "get_pattern_detection_accuracy",
    "get_unresolved_predicted_movers",
    "batch_update_predicted_movers_actuals",
    "get_predicted_movers_accuracy",
    "get_auction_summary",
    "get_accounts",
    "get_account",
    "get_scraper_headers",
    "create_account",
    "update_account",
    "soft_delete_account",
    "get_transactions",
    "get_transaction",
    "add_transaction",
    "update_transaction",
    "delete_transaction",
    "upsert_value_snapshot",
    "get_value_history",
    "upsert_value_snapshot_currency",
    "get_value_history_currency",
    "upsert_performance_cache",
    "get_performance_cache",
    "add_price_history",
    "get_price_history",
    "get_latest_price",
    "get_price_as_of",
    "get_watchlist_account",
    "get_watchlist_items",
    "add_watchlist_item",
    "delete_watchlist_items",
    "remove_watchlist_ticker",
    "get_watchlist_tickers",
    "get_all_account_tickers",
    "get_account_traded_tickers",
    "create_pending_topup",
    "get_unresolved_pending_topups",
    "get_pending_topup",
    "resolve_pending_topup",
    "get_treasury_bill",
    "update_treasury_bill_auto_reinvest",
    "get_benchmark_tickers",
    "replace_benchmark_tickers",
]
