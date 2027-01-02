import json
import logging
import threading
from datetime import datetime, timezone
from typing import Callable, Iterable, Optional

from db.change_history import record_change, validate_source
from db.connection import write_or_defer
from db.database import get_connection
from helpers.read_failure_helpers import note_read_failure
from utils import is_currency_code, is_iso_date, is_valid_ticker

logger = logging.getLogger(__name__)

_ledger_revision = 0
_snapshot_revision = 0
_ledger_revision_lock = threading.Lock()
_ledger_listeners: list[Callable[[int], None]] = []


def ledger_revision() -> int:
    return _ledger_revision


def snapshot_revision() -> int:
    return _snapshot_revision


def register_ledger_listener(listener: Callable[[int], None]) -> None:
    if listener not in _ledger_listeners:
        _ledger_listeners.append(listener)


def _bump_ledger_revision(position_account_id: Optional[int] = None) -> None:
    """`position_account_id` names the account whose open positions the write may have changed; the listeners (the engine's Position Target clearing) run after the revision moves and a failing one never fails the write."""
    global _ledger_revision
    with _ledger_revision_lock:
        _ledger_revision += 1
    if position_account_id is None:
        return
    for listener in _ledger_listeners:
        try:
            listener(position_account_id)
        except Exception as e:
            logger.error("Ledger listener %s failed for account %s: %s", getattr(listener, "__name__", listener), position_account_id, e)


def _bump_snapshot_revision() -> None:
    global _snapshot_revision
    with _ledger_revision_lock:
        _snapshot_revision += 1


def _invalid_txn_field(fields: dict) -> Optional[str]:
    if "txn_date" in fields and not is_iso_date(fields["txn_date"]):
        return "txn_date"
    if fields.get("ticker") and not is_valid_ticker(fields["ticker"]):
        return "ticker"
    for name in ("currency", "fee_currency"):
        if fields.get(name) is not None and not is_currency_code(fields[name]):
            return name
    return None


def _public_account(row) -> dict:
    account = dict(row)
    headers = account.pop("scraper_headers", None)
    account["scraper_headers_set"] = headers not in (None, "", "{}")
    return account


def get_scraper_headers(account_id: int) -> dict:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT scraper_headers FROM accounts WHERE id = ? AND deleted_at IS NULL",
            (account_id,)
        )
        row = cursor.fetchone()
        headers = json.loads(row["scraper_headers"] or "{}") if row else {}
        return headers if isinstance(headers, dict) else {}
    except Exception as e:
        logger.error("Failed to read scraper headers for account %s: %s", account_id, e)
        return {}
    finally:
        if conn:
            conn.close()


def get_accounts(include_deleted: bool = False) -> list:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        if include_deleted:
            cursor.execute("SELECT * FROM accounts ORDER BY created_at")
        else:
            cursor.execute("SELECT * FROM accounts WHERE deleted_at IS NULL ORDER BY created_at")
        return [_public_account(row) for row in cursor.fetchall()]
    except Exception as e:
        logger.error("Failed to get accounts: %s", e)
        note_read_failure("accounts")
        return []
    finally:
        if conn:
            conn.close()


def get_account(account_id: int) -> Optional[dict]:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM accounts WHERE id = ? AND deleted_at IS NULL",
            (account_id,)
        )
        row = cursor.fetchone()
        return _public_account(row) if row else None
    except Exception as e:
        logger.error("Failed to get account %s: %s", account_id, e)
        note_read_failure("account")
        return None
    finally:
        if conn:
            conn.close()


def create_account(
    name: str,
    currency: str,
    initial_cash: float = 0.0,
    note: Optional[str] = None,
    opened_date: Optional[str] = None,
    account_type: str = "Trading",
    pension_start_date: Optional[str] = None,
    opening_balance_units: Optional[float] = None,
    pension_ticker_label: Optional[str] = None,
) -> Optional[int]:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO accounts (name, currency, initial_cash, note, opened_date, account_type, pension_start_date, opening_balance_units, pension_ticker_label) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (name, currency, initial_cash, note, opened_date, account_type, pension_start_date, opening_balance_units, pension_ticker_label)
        )
        account_id = cursor.lastrowid
        if account_type == "Pension":
            from db.schema import DEFAULT_PENSION_BENCHMARK_TICKERS
            for sort_order, (ticker, display_name) in enumerate(DEFAULT_PENSION_BENCHMARK_TICKERS):
                cursor.execute(
                    "INSERT INTO account_benchmark_tickers (account_id, ticker, display_name, sort_order) VALUES (?, ?, ?, ?)",
                    (account_id, ticker, display_name, sort_order)
                )
        conn.commit()
        _bump_ledger_revision()
        return account_id
    except Exception as e:
        logger.error("Failed to create account: %s", e)
        return None
    finally:
        if conn:
            conn.close()


_ALLOWED_ACCOUNT_COLUMNS = frozenset({
    "name", "currency", "initial_cash", "note", "opened_date", "account_type",
    "scraper_url", "scraper_selector", "scraper_headers", "scrape_time", "scrape_interval_hours", "scraper_enabled",
    "pension_start_date", "opening_balance_units", "opening_balance_txn_id",
    "pension_ticker_label",
    "autotopup_enabled", "autotopup_amount", "autotopup_frequency",
    "autotopup_day_of_month", "autotopup_day_of_week", "autotopup_notes",
    "benchmark_cpi_target_pct",
})


def update_account(account_id: int, **fields) -> bool:
    if not fields:
        return True
    unknown = set(fields) - _ALLOWED_ACCOUNT_COLUMNS
    if unknown:
        logger.error("update_account: unknown column(s) rejected: %s", unknown)
        return False
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        set_clause = ", ".join(f"{k} = ?" for k in fields)
        values = list(fields.values()) + [account_id]
        cursor.execute(
            f"UPDATE accounts SET {set_clause} WHERE id = ? AND deleted_at IS NULL",
            values
        )
        conn.commit()
        _bump_ledger_revision()
        return cursor.rowcount > 0
    except Exception as e:
        logger.error("Failed to update account %s: %s", account_id, e)
        return False
    finally:
        if conn:
            conn.close()


def soft_delete_account(account_id: int) -> bool:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE accounts SET deleted_at = datetime('now') WHERE id = ? AND deleted_at IS NULL",
            (account_id,)
        )
        conn.commit()
        _bump_ledger_revision(account_id)
        return cursor.rowcount > 0
    except Exception as e:
        logger.error("Failed to soft-delete account %s: %s", account_id, e)
        return False
    finally:
        if conn:
            conn.close()


def get_transactions(account_id: int) -> list:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM account_transactions WHERE account_id = ? ORDER BY txn_date, id",
            (account_id,)
        )
        return [dict(row) for row in cursor.fetchall()]
    except Exception as e:
        logger.error("Failed to get transactions for account %s: %s", account_id, e)
        note_read_failure("account_transactions")
        return []
    finally:
        if conn:
            conn.close()


def get_transactions_by_account(account_ids: Iterable[int]) -> dict:
    """account_id -> get_transactions() of each of these accounts, in one query; every id is a key."""
    ids = list(account_ids)
    found: dict = {account_id: [] for account_id in ids}
    if not ids:
        return found
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(f"SELECT * FROM account_transactions WHERE account_id IN ({','.join('?' * len(ids))}) ORDER BY txn_date, id", ids)
        for row in cursor.fetchall():
            found[row["account_id"]].append(dict(row))
        return found
    except Exception as e:
        logger.error("Failed to get transactions for accounts %s: %s", ids, e)
        note_read_failure("account_transactions")
        return {account_id: [] for account_id in ids}
    finally:
        if conn:
            conn.close()


def get_transactions_since(since_date: str, txn_types: Iterable[str], limit: int) -> list:
    """Newest-first Buy/Sell/Dividend-style rows dated at or after `since_date` of the non-deleted Trading accounts; raises on a database error."""
    types = list(txn_types)
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            f"""SELECT t.id, t.account_id, t.txn_type, t.ticker, t.txn_date, t.quantity, t.unit_price, t.fee, t.currency, t.price_in_pence
                FROM account_transactions t JOIN accounts a ON a.id = t.account_id
                WHERE a.deleted_at IS NULL AND a.account_type = 'Trading' AND t.txn_date >= ? AND t.txn_type IN ({','.join('?' * len(types))})
                ORDER BY t.txn_date DESC, t.id DESC LIMIT ?""",
            (since_date, *types, limit),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        if conn:
            conn.close()


def get_transaction(txn_id: int) -> Optional[dict]:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM account_transactions WHERE id = ?", (txn_id,))
        row = cursor.fetchone()
        return dict(row) if row else None
    except Exception as e:
        logger.error("Failed to get transaction %s: %s", txn_id, e)
        return None
    finally:
        if conn:
            conn.close()


def add_transaction(
    account_id: int,
    txn_type: str,
    txn_date: str,
    ticker: Optional[str] = None,
    isin: Optional[str] = None,
    company_name: Optional[str] = None,
    currency: Optional[str] = None,
    quantity: Optional[float] = None,
    unit_price: Optional[float] = None,
    fee: float = 0.0,
    exchange_rate: Optional[float] = None,
    fee_currency: Optional[str] = None,
    fee_exchange_rate: Optional[float] = None,
    notes: Optional[str] = None,
    update_cash: bool = True,
    price_in_pence: bool = False,
    ghostfolio_ref: Optional[str] = None,
    linked_txn_id: Optional[int] = None,
    is_adjustment: bool = False,
) -> Optional[int]:
    invalid = _invalid_txn_field({"txn_date": txn_date, "ticker": ticker, "currency": currency, "fee_currency": fee_currency})
    if invalid:
        logger.error("Refused transaction for account %s: invalid %s", account_id, invalid)
        return None
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            """INSERT INTO account_transactions
                   (account_id, txn_type, ticker, isin, company_name, currency, txn_date,
                    quantity, unit_price, fee, exchange_rate, fee_currency, fee_exchange_rate,
                    notes, update_cash, price_in_pence, ghostfolio_ref, linked_txn_id, is_adjustment)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (account_id, txn_type, ticker, isin, company_name, currency, txn_date,
             quantity, unit_price, fee, exchange_rate, fee_currency, fee_exchange_rate, notes,
             1 if update_cash else 0, 1 if price_in_pence else 0, ghostfolio_ref, linked_txn_id,
             1 if is_adjustment else 0)
        )
        conn.commit()
        _bump_ledger_revision(account_id if txn_type in ("Buy", "Sell") else None)
        return cursor.lastrowid
    except Exception as e:
        logger.error("Failed to add transaction to account %s: %s", account_id, e)
        return None
    finally:
        if conn:
            conn.close()


_ALLOWED_TXN_COLUMNS = frozenset({
    "txn_type", "ticker", "isin", "company_name", "currency", "txn_date", "quantity",
    "unit_price", "fee", "exchange_rate", "fee_currency", "fee_exchange_rate", "notes",
    "update_cash", "price_in_pence", "linked_txn_id",
})


def update_transaction(txn_id: int, **fields) -> bool:
    if not fields:
        return True
    unknown = set(fields) - _ALLOWED_TXN_COLUMNS
    if unknown:
        logger.error("update_transaction: unknown column(s) rejected: %s", unknown)
        return False
    invalid = _invalid_txn_field(fields)
    if invalid:
        logger.error("Refused update of transaction %s: invalid %s", txn_id, invalid)
        return False
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        if "update_cash" in fields:
            fields["update_cash"] = 1 if fields["update_cash"] else 0
        if "price_in_pence" in fields:
            fields["price_in_pence"] = 1 if fields["price_in_pence"] else 0
        set_clause = ", ".join(f"{k} = ?" for k in fields)
        values = list(fields.values()) + [txn_id]
        owner = cursor.execute("SELECT account_id FROM account_transactions WHERE id = ?", (txn_id,)).fetchone()
        cursor.execute(
            f"UPDATE account_transactions SET {set_clause} WHERE id = ?",
            values
        )
        conn.commit()
        _bump_ledger_revision(owner["account_id"] if owner else None)
        return cursor.rowcount > 0
    except Exception as e:
        logger.error("Failed to update transaction %s: %s", txn_id, e)
        return False
    finally:
        if conn:
            conn.close()


def delete_transaction(txn_id: int) -> bool:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        owner = cursor.execute("SELECT account_id FROM account_transactions WHERE id = ?", (txn_id,)).fetchone()
        cursor.execute("DELETE FROM account_import_links WHERE txn_id = ?", (txn_id,))
        cursor.execute("DELETE FROM account_transactions WHERE id = ?", (txn_id,))
        conn.commit()
        _bump_ledger_revision(owner["account_id"] if owner else None)
        return cursor.rowcount > 0
    except Exception as e:
        logger.error("Failed to delete transaction %s: %s", txn_id, e)
        return False
    finally:
        if conn:
            conn.close()


IMPORT_LINK_STATUSES = ("imported", "reconciled")


def get_import_links(account_id: int) -> dict:
    """source_ref -> {txn_id, status}; raises on a database error so a failed read never makes every file row look new."""
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            "SELECT source_ref, txn_id, status FROM account_import_links WHERE account_id = ?", (account_id,)
        ).fetchall()
        return {r["source_ref"]: {"txn_id": r["txn_id"], "status": r["status"]} for r in rows}
    finally:
        if conn:
            conn.close()


def add_import_link(account_id: int, source_ref: str, txn_id: int, status: str) -> bool:
    if status not in IMPORT_LINK_STATUSES:
        raise ValueError(f"unknown import link status: {status}")
    conn = None
    try:
        conn = get_connection()
        conn.execute(
            """INSERT INTO account_import_links (account_id, source_ref, txn_id, status) VALUES (?, ?, ?, ?)
               ON CONFLICT(account_id, source_ref) DO UPDATE SET txn_id = excluded.txn_id, status = excluded.status,
                   linked_at = datetime('now')""",
            (account_id, source_ref, txn_id, status),
        )
        conn.commit()
        return True
    except Exception as e:
        logger.error("Failed to link import row for account %s to transaction %s: %s", account_id, txn_id, e)
        return False
    finally:
        if conn:
            conn.close()


def upsert_value_snapshot(
    account_id: int,
    snapshot_date: str,
    total_value: float,
    cash_value: float,
    equity_value: float,
    net_contributions: float = 0.0,
) -> None:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            """INSERT INTO account_value_history
                   (account_id, snapshot_date, total_value, cash_value, equity_value, net_contributions)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(account_id, snapshot_date) DO UPDATE SET
                   total_value = excluded.total_value,
                   cash_value = excluded.cash_value,
                   equity_value = excluded.equity_value,
                   net_contributions = excluded.net_contributions""",
            (account_id, snapshot_date, total_value, cash_value, equity_value, net_contributions)
        )
        conn.commit()
        _bump_snapshot_revision()
    except Exception as e:
        logger.error("Failed to upsert value snapshot for account %s: %s", account_id, e)
    finally:
        if conn:
            conn.close()


def get_value_history(account_id: int) -> list:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM account_value_history WHERE account_id = ? ORDER BY snapshot_date",
            (account_id,)
        )
        return [dict(row) for row in cursor.fetchall()]
    except Exception as e:
        logger.error("Failed to get value history for account %s: %s", account_id, e)
        note_read_failure("account_value_history")
        return []
    finally:
        if conn:
            conn.close()


def replace_value_snapshot_currencies(account_id: int, snapshot_date: str, rows: dict) -> None:
    """Writes one day's whole breakdown, `{currency: (native_value, base_value, fx_rate)}`, so a currency the day does not hold leaves no row behind."""
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "DELETE FROM account_value_history_currency WHERE account_id = ? AND snapshot_date = ?",
            (account_id, snapshot_date)
        )
        cursor.executemany(
            """INSERT INTO account_value_history_currency
                   (account_id, snapshot_date, currency, equity_value_native, equity_value_base, fx_rate)
               VALUES (?, ?, ?, ?, ?, ?)""",
            [(account_id, snapshot_date, currency, *values) for currency, values in rows.items()]
        )
        conn.commit()
        _bump_snapshot_revision()
    except Exception as e:
        logger.error("Failed to write the currency value snapshot of account %s: %s", account_id, e)
    finally:
        if conn:
            conn.close()


def write_value_snapshots(account_id: int, snapshots: list, *, unpriced_days: Iterable[str] = ()) -> None:
    """Replaces the given past days, each (date, total, cash, equity, net contributions, {currency: (native, base, rate)}), and removes `unpriced_days`, all or none; a failure raises."""
    unpriced = [(account_id, day) for day in unpriced_days]
    if not snapshots and not unpriced:
        return
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.executemany("DELETE FROM account_value_history WHERE account_id = ? AND snapshot_date = ?", unpriced)
        cursor.executemany("DELETE FROM account_value_history_currency WHERE account_id = ? AND snapshot_date = ?", unpriced)
        cursor.executemany(
            """INSERT INTO account_value_history
                   (account_id, snapshot_date, total_value, cash_value, equity_value, net_contributions)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(account_id, snapshot_date) DO UPDATE SET
                   total_value = excluded.total_value,
                   cash_value = excluded.cash_value,
                   equity_value = excluded.equity_value,
                   net_contributions = excluded.net_contributions""",
            [(account_id, *row[:5]) for row in snapshots]
        )
        cursor.executemany(
            "DELETE FROM account_value_history_currency WHERE account_id = ? AND snapshot_date = ?",
            [(account_id, row[0]) for row in snapshots]
        )
        cursor.executemany(
            """INSERT INTO account_value_history_currency
                   (account_id, snapshot_date, currency, equity_value_native, equity_value_base, fx_rate)
               VALUES (?, ?, ?, ?, ?, ?)""",
            [(account_id, row[0], currency, *values) for row in snapshots for currency, values in row[5].items()]
        )
        conn.commit()
        _bump_snapshot_revision()
    except Exception:
        if conn:
            conn.rollback()
        raise
    finally:
        if conn:
            conn.close()


def get_history_state(account_id: int) -> dict:
    """{rebuild_due, tickers_at_cost, problem, failed_nights, ledger_days}: whether the account's past values wait for a rebuild, the holdings its last nightly snapshot valued at cost (None before the first one), the read that failed in the last rebuild, how many nights in a row one was left incomplete, and the ledger digests by day of the last complete one. A failed read raises."""
    conn = None
    try:
        conn = get_connection()
        row = conn.execute("SELECT rebuild_due, tickers_at_cost, problem, failed_nights, ledger_days FROM account_history_state WHERE account_id = ?", (account_id,)).fetchone()
    finally:
        if conn:
            conn.close()
    if row is None:
        return {"rebuild_due": False, "tickers_at_cost": None, "problem": None, "failed_nights": 0, "ledger_days": None}
    return {"rebuild_due": bool(row["rebuild_due"]), "tickers_at_cost": None if row["tickers_at_cost"] is None else set(json.loads(row["tickers_at_cost"])),
            "problem": row["problem"], "failed_nights": row["failed_nights"],
            "ledger_days": None if row["ledger_days"] is None else json.loads(row["ledger_days"])}


def _write_history_state(sql: str, params: tuple) -> None:
    conn = None
    try:
        conn = get_connection()
        conn.execute(sql, params)
        conn.commit()
    finally:
        if conn:
            conn.close()


def save_history_state(account_id: int, tickers_at_cost: set, rebuild_due: bool) -> None:
    _write_history_state(
        """INSERT INTO account_history_state (account_id, rebuild_due, tickers_at_cost) VALUES (?, ?, ?)
           ON CONFLICT(account_id) DO UPDATE SET rebuild_due = excluded.rebuild_due, tickers_at_cost = excluded.tickers_at_cost""",
        (account_id, int(rebuild_due), json.dumps(sorted(tickers_at_cost))))


def clear_history_rebuild(account_id: int, ledger_days: dict) -> None:
    """After a complete rebuild; `ledger_days` are the digests of the ledger it was made from."""
    _write_history_state(
        """INSERT INTO account_history_state (account_id, rebuild_due, ledger_days) VALUES (?, 0, ?)
           ON CONFLICT(account_id) DO UPDATE SET rebuild_due = 0, problem = NULL, ledger_days = excluded.ledger_days""",
        (account_id, json.dumps(ledger_days)))


def save_history_failed_nights(account_id: int, nights: int) -> None:
    _write_history_state("UPDATE account_history_state SET failed_nights = ? WHERE account_id = ?", (nights, account_id))


def mark_history_rebuild_due(account_id: int, problem: Optional[str]) -> None:
    """`problem` names the read that failed, None when only the values are out of date. Deferred when the database refuses the write, because the failure that stopped the rebuild may be the database itself."""
    write_or_defer(f"Value history rebuild of account {account_id}", lambda: _write_history_state(
        "INSERT INTO account_history_state (account_id, rebuild_due, problem) VALUES (?, 1, ?) ON CONFLICT(account_id) DO UPDATE SET rebuild_due = 1, problem = excluded.problem",
        (account_id, problem)))


def get_value_history_currency(account_id: int) -> list:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM account_value_history_currency WHERE account_id = ? ORDER BY snapshot_date",
            (account_id,)
        )
        return [dict(row) for row in cursor.fetchall()]
    except Exception as e:
        logger.error("Failed to get currency value history for account %s: %s", account_id, e)
        note_read_failure("account_value_history_currency")
        return []
    finally:
        if conn:
            conn.close()


_PERFORMANCE_CACHE_COLUMNS = (
    "total_value", "equity_value", "cash_balance", "unrealized_pnl",
    "return_1d", "return_1w", "return_1m", "return_3m", "return_6m", "return_1y",
    "mwrr", "realized_pnl", "dividend_income", "interest_income", "last_updated",
    "priced_at_cost_count",
)


def upsert_performance_cache(account_id: int, **fields) -> None:
    """Persists the last computed live-performance snapshot for one account, shared by every
    browser/tab that polls it — see accounts_engine.refresh_performance_cache()."""
    columns = [c for c in _PERFORMANCE_CACHE_COLUMNS if c in fields]
    if not columns:
        return
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        col_list = ", ".join(["account_id"] + columns)
        placeholders = ", ".join(["?"] * (len(columns) + 1))
        update_clause = ", ".join(f"{c} = excluded.{c}" for c in columns)
        cursor.execute(
            f"""INSERT INTO account_performance_cache ({col_list})
                   VALUES ({placeholders})
               ON CONFLICT(account_id) DO UPDATE SET {update_clause}""",
            [account_id] + [fields[c] for c in columns]
        )
        conn.commit()
    except Exception as e:
        logger.error("Failed to upsert performance cache for account %s: %s", account_id, e)
    finally:
        if conn:
            conn.close()


def get_performance_cache(account_id: int) -> Optional[dict]:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM account_performance_cache WHERE account_id = ?",
            (account_id,)
        )
        row = cursor.fetchone()
        return dict(row) if row else None
    except Exception as e:
        logger.error("Failed to get performance cache for account %s: %s", account_id, e)
        return None
    finally:
        if conn:
            conn.close()


HOLDING_LIMIT_RESET_COLUMNS = ("low_reset_on_reach", "high_reset_on_reach")
_HOLDING_LIMIT_COLUMNS = ("low_limit", "high_limit", "updated_at") + HOLDING_LIMIT_RESET_COLUMNS
_RESET_SELECT = ", ".join(HOLDING_LIMIT_RESET_COLUMNS)


def _limits_of(row, with_reset: bool) -> dict:
    limits = {"low_limit": row["low_limit"], "high_limit": row["high_limit"]}
    if with_reset:
        limits.update({c: bool(row[c]) for c in HOLDING_LIMIT_RESET_COLUMNS})
    return limits


def get_all_holding_price_limits(with_reset: bool = False) -> dict:
    """Returns {(account_id, ticker): {"low_limit": .., "high_limit": ..}} across every account —
    batched lookup for portfolio_metrics_engine.holdings_with_metrics_all_accounts(); with_reset adds the Reset when reached flags."""
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(f"SELECT account_id, ticker, low_limit, high_limit, {_RESET_SELECT} FROM holding_price_limits")
        return {(r["account_id"], r["ticker"]): _limits_of(r, with_reset) for r in cursor.fetchall()}
    except Exception as e:
        logger.error("Failed to get all holding price limits: %s", e)
        note_read_failure("holding_price_limits")
        return {}
    finally:
        if conn:
            conn.close()


def get_holding_price_limits_for_ticker(ticker: str, with_reset: bool = False) -> dict:
    """Returns {account_id: {"low_limit": .., "high_limit": ..}} for one ticker across every
    account — scoped lookup for the Stock Detail page's Set Targets panel; with_reset adds the Reset when reached flags."""
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(f"SELECT account_id, low_limit, high_limit, {_RESET_SELECT} FROM holding_price_limits WHERE ticker = ?", (ticker,))
        return {r["account_id"]: _limits_of(r, with_reset) for r in cursor.fetchall()}
    except Exception as e:
        logger.error("Failed to get holding price limits for ticker %s: %s", ticker, e)
        return {}
    finally:
        if conn:
            conn.close()


def upsert_holding_price_limit(account_id: int, ticker: str, *, source: str = "dashboard", **fields) -> None:
    """Partial-update upsert for one (account_id, ticker)'s price limit(s) — only overwrites the
    field(s) present in fields, mirroring upsert_performance_cache()'s dynamic-column idiom so a
    caller setting only low_limit never clobbers an already-stored high_limit. A change of the
    stored low/high is logged to watchlist_target_changes in the same commit; an unchanged one is not."""
    validate_source(source)
    if not any(c in fields for c in _HOLDING_LIMIT_COLUMNS):
        return
    conn = None
    try:
        conn = get_connection()
        _upsert_holding_price_limit(conn.cursor(), account_id, ticker, source, fields)
        conn.commit()
    except Exception as e:
        logger.error("Failed to upsert holding price limit for account %s ticker %s: %s", account_id, ticker, e)
    finally:
        if conn:
            conn.close()


def _upsert_holding_price_limit(cursor, account_id: int, ticker: str, source: str, fields: dict, reason: Optional[str] = None) -> None:
    columns = [c for c in _HOLDING_LIMIT_COLUMNS if c in fields]
    row = cursor.execute(
        "SELECT low_limit, high_limit FROM holding_price_limits WHERE account_id = ? AND ticker = ?", (account_id, ticker)
    ).fetchone()
    old = (row["low_limit"], row["high_limit"]) if row else (None, None)
    new = (fields.get("low_limit", old[0]), fields.get("high_limit", old[1]))
    col_list = ", ".join(["account_id", "ticker"] + columns)
    placeholders = ", ".join(["?"] * (len(columns) + 2))
    update_clause = ", ".join(f"{c} = excluded.{c}" for c in columns)
    cursor.execute(
        f"""INSERT INTO holding_price_limits ({col_list})
               VALUES ({placeholders})
           ON CONFLICT(account_id, ticker) DO UPDATE SET {update_clause}""",
        [account_id, ticker] + [fields[c] for c in columns]
    )
    if new != old:
        cleared = new == (None, None)
        record_change(
            cursor, "target_clear" if cleared else "target_set", ticker, source, account_id=account_id, old=old, new=new,
            reason=reason,
        )


def clear_reached_holding_price_limit(cursor, account_id: int, ticker: str, direction: str, limit: float, reason: str) -> bool:
    """Clears one reached Position Target limit on the caller's cursor (Reset when reached), only while it still holds the alerted value so a concurrent edit survives."""
    column = f"{direction}_limit"
    row = cursor.execute(
        f"SELECT {column} FROM holding_price_limits WHERE account_id = ? AND ticker = ?", (account_id, ticker)
    ).fetchone()
    if row is None or row[column] != limit:
        return False
    _upsert_holding_price_limit(
        cursor, account_id, ticker, "automatic",
        {column: None, "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")}, reason=reason,
    )
    return True


def _delete_holding_price_limits(cursor, account_id: int, tickers: Iterable[str], reason: str, source: Optional[str]) -> None:
    for ticker in tickers:
        row = cursor.execute(
            "SELECT low_limit, high_limit FROM holding_price_limits WHERE account_id = ? AND ticker = ?", (account_id, ticker)
        ).fetchone()
        if row is None:
            continue
        cursor.execute("DELETE FROM holding_price_limits WHERE account_id = ? AND ticker = ?", (account_id, ticker))
        if row["low_limit"] is not None or row["high_limit"] is not None:
            if source is not None:
                record_change(
                    cursor, "target_clear", ticker, source, account_id=account_id,
                    old=(row["low_limit"], row["high_limit"]), reason=reason,
                )
            logger.info(
                "Cleared Position Targets for %s in account %s (low %s, high %s): %s",
                ticker, account_id, row["low_limit"], row["high_limit"], reason,
            )


def delete_stale_holding_price_limits(
    account_id: int, keep_tickers: Iterable[str], reason: str, source: str = "automatic", record_changes: bool = True,
) -> None:
    """Deletes the account's Position Target rows for every ticker outside `keep_tickers`, logging each one that carried a target; `record_changes=False` (the one-time migration) leaves watchlist_target_changes untouched."""
    validate_source(source)
    keep = set(keep_tickers)
    conn = None
    try:
        conn = get_connection()
        tickers = [r["ticker"] for r in conn.execute("SELECT ticker FROM holding_price_limits WHERE account_id = ?", (account_id,)).fetchall()]
        _delete_holding_price_limits(conn, account_id, [t for t in tickers if t not in keep], reason, source if record_changes else None)
        conn.commit()
    finally:
        if conn:
            conn.close()


def add_price_history(account_id: int, price_date: str, price: float, source: str) -> bool:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            """INSERT INTO account_price_history (account_id, price_date, price, source)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(account_id, price_date) DO UPDATE SET
                   price = excluded.price,
                   source = excluded.source""",
            (account_id, price_date, price, source)
        )
        conn.commit()
        return True
    except Exception as e:
        logger.error("Failed to add price history for account %s: %s", account_id, e)
        return False
    finally:
        if conn:
            conn.close()


def get_price_history(account_id: int) -> list:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM account_price_history WHERE account_id = ? ORDER BY price_date",
            (account_id,)
        )
        return [dict(row) for row in cursor.fetchall()]
    except Exception as e:
        logger.error("Failed to get price history for account %s: %s", account_id, e)
        note_read_failure("account_price_history")
        return []
    finally:
        if conn:
            conn.close()


def get_latest_price(account_id: int) -> Optional[dict]:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM account_price_history WHERE account_id = ? ORDER BY price_date DESC LIMIT 1",
            (account_id,)
        )
        row = cursor.fetchone()
        return dict(row) if row else None
    except Exception as e:
        logger.error("Failed to get latest price for account %s: %s", account_id, e)
        note_read_failure("account_price_history")
        return None
    finally:
        if conn:
            conn.close()


def get_price_as_of(account_id: int, date_str: str) -> Optional[dict]:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM account_price_history WHERE account_id = ? AND price_date <= ? ORDER BY price_date DESC LIMIT 1",
            (account_id, date_str)
        )
        row = cursor.fetchone()
        return dict(row) if row else None
    except Exception as e:
        logger.error("Failed to get price as of %s for account %s: %s", date_str, account_id, e)
        return None
    finally:
        if conn:
            conn.close()


def get_watchlist_account() -> Optional[dict]:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM accounts WHERE account_type = 'Watchlist' AND deleted_at IS NULL LIMIT 1")
        row = cursor.fetchone()
        return _public_account(row) if row else None
    except Exception as e:
        logger.error("Failed to get watchlist account: %s", e)
        return None
    finally:
        if conn:
            conn.close()


def get_watchlist_items(account_id: int) -> list:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM watchlist_items WHERE account_id = ? ORDER BY ticker", (account_id,))
        return [dict(row) for row in cursor.fetchall()]
    except Exception as e:
        logger.error("Failed to get watchlist items for account %s: %s", account_id, e)
        return []
    finally:
        if conn:
            conn.close()


def add_watchlist_item(
    account_id: int,
    ticker: str,
    company_name: Optional[str] = None,
    currency: Optional[str] = None,
    quote_type: Optional[str] = None,
    exchange: Optional[str] = None,
    *,
    source: str = "dashboard",
    limits: Optional[dict] = None,
) -> Optional[int]:
    """limits (a Position Target's low_limit/high_limit/updated_at and Reset when reached flags) are stored in the same commit, so the item and its target land together or not at all."""
    validate_source(source)
    if not is_valid_ticker(ticker):
        logger.error("Refused watchlist item for account %s: invalid ticker %r", account_id, ticker)
        return None
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            """INSERT OR IGNORE INTO watchlist_items
                   (account_id, ticker, company_name, currency, quote_type, exchange)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (account_id, ticker, company_name, currency, quote_type, exchange)
        )
        inserted = cursor.rowcount > 0
        new_id = cursor.lastrowid
        if inserted:
            record_change(cursor, "watchlist_add", ticker, source)
        if limits:
            _upsert_holding_price_limit(cursor, account_id, ticker, source, limits)
        conn.commit()
        if new_id and inserted:
            return new_id
        cursor.execute(
            "SELECT id FROM watchlist_items WHERE account_id = ? AND ticker = ?", (account_id, ticker)
        )
        row = cursor.fetchone()
        return row["id"] if row else None
    except Exception as e:
        logger.error("Failed to add watchlist item %s for account %s: %s", ticker, account_id, e)
        return None
    finally:
        if conn:
            conn.close()


def delete_watchlist_items(account_id: int, item_ids: list, *, source: str = "dashboard") -> int:
    validate_source(source)
    if not item_ids:
        return 0
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        placeholders = ", ".join("?" for _ in item_ids)
        tickers = [r["ticker"] for r in cursor.execute(
            f"SELECT ticker FROM watchlist_items WHERE account_id = ? AND id IN ({placeholders})",
            [account_id] + list(item_ids)
        ).fetchall()]
        cursor.execute(
            f"DELETE FROM watchlist_items WHERE account_id = ? AND id IN ({placeholders})",
            [account_id] + list(item_ids)
        )
        removed = cursor.rowcount
        for ticker in tickers:
            record_change(cursor, "watchlist_remove", ticker, source)
        _delete_holding_price_limits(cursor, account_id, tickers, "the ticker left the Watchlist", source)
        conn.commit()
        return removed
    except Exception as e:
        logger.error("Failed to delete watchlist items %s for account %s: %s", item_ids, account_id, e)
        return 0
    finally:
        if conn:
            conn.close()


def remove_watchlist_ticker(account_id: int, ticker: str, *, source: str = "dashboard") -> bool:
    validate_source(source)
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "DELETE FROM watchlist_items WHERE account_id = ? AND ticker = ?", (account_id, ticker)
        )
        removed = cursor.rowcount > 0
        if removed:
            record_change(cursor, "watchlist_remove", ticker, source)
        _delete_holding_price_limits(cursor, account_id, [ticker], "the ticker left the Watchlist", source)
        conn.commit()
        return removed
    except Exception as e:
        logger.error("Failed to remove watchlist ticker %s for account %s: %s", ticker, account_id, e)
        return False
    finally:
        if conn:
            conn.close()


def get_watchlist_tickers() -> list:
    account = get_watchlist_account()
    if not account:
        return []
    return [item["ticker"] for item in get_watchlist_items(account["id"])]


def get_all_account_tickers() -> list:
    """Distinct tickers backing an actual open/closed holding (Buy/Sell only — Interest/Dividend/
    Fee/Cash rows can carry non-ticker values, e.g. a CSV-imported transaction GUID) across
    non-deleted accounts. Excludes the Pension synthetic 'PENSION-{id}' ticker
    (accounts/account_scraper_engine.py) and the Treasury Bill synthetic 'TBILL-{id}' ticker
    (accounts/treasury_bill_engine.py), neither of which has a Yahoo Finance listing."""
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT DISTINCT t.ticker FROM account_transactions t "
            "JOIN accounts a ON a.id = t.account_id "
            "WHERE a.deleted_at IS NULL AND t.txn_type IN ('Buy', 'Sell') "
            "AND t.ticker IS NOT NULL AND t.ticker != '' "
            "AND t.ticker NOT LIKE 'PENSION-%' AND t.ticker NOT LIKE 'TBILL-%'"
        )
        return [row["ticker"] for row in cursor.fetchall()]
    except Exception as e:
        logger.error("Failed to get all account tickers: %s", e)
        return []
    finally:
        if conn:
            conn.close()


def get_isin_tickers() -> dict:
    """ISIN -> ticker from every ledger row that carries both (newest row wins, synthetic T-Bill tickers excluded); raises on a database error."""
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            """SELECT isin, ticker FROM account_transactions
               WHERE isin IS NOT NULL AND isin != '' AND ticker IS NOT NULL AND ticker NOT LIKE 'TBILL-%'
               ORDER BY txn_date, id"""
        ).fetchall()
        return {r["isin"].upper(): r["ticker"] for r in rows}
    finally:
        if conn:
            conn.close()


def get_account_traded_tickers(account_id: int) -> list:
    """Tickers with at least one Buy/Sell row in this account (open or closed), newest row's company name and currency, sorted by ticker; raises on a database error so a caller never reads a failure as 'never held'."""
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT ticker, company_name, currency FROM account_transactions "
            "WHERE account_id = ? AND txn_type IN ('Buy', 'Sell') "
            "AND ticker IS NOT NULL AND ticker != '' "
            "AND ticker NOT LIKE 'PENSION-%' AND ticker NOT LIKE 'TBILL-%' "
            "ORDER BY txn_date, id",
            (account_id,),
        )
        latest = {row["ticker"]: {"ticker": row["ticker"], "company_name": row["company_name"], "currency": row["currency"]}
                  for row in cursor.fetchall()}
        return [latest[t] for t in sorted(latest)]
    finally:
        if conn:
            conn.close()


def create_pending_topup(account_id: int, scheduled_date: str, expected_amount: float) -> Optional[int]:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO account_autotopup_pending (account_id, scheduled_date, expected_amount) VALUES (?, ?, ?)",
            (account_id, scheduled_date, expected_amount)
        )
        conn.commit()
        return cursor.lastrowid
    except Exception as e:
        logger.error("Failed to create pending top-up for account %s: %s", account_id, e)
        return None
    finally:
        if conn:
            conn.close()


def get_unresolved_pending_topups(account_id: Optional[int] = None) -> list:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        if account_id is None:
            cursor.execute(
                "SELECT * FROM account_autotopup_pending WHERE status = 'pending' ORDER BY scheduled_date"
            )
        else:
            cursor.execute(
                "SELECT * FROM account_autotopup_pending WHERE status = 'pending' AND account_id = ? ORDER BY scheduled_date",
                (account_id,)
            )
        return [dict(row) for row in cursor.fetchall()]
    except Exception as e:
        logger.error("Failed to get unresolved pending top-ups: %s", e)
        return []
    finally:
        if conn:
            conn.close()


def get_pending_topup(pending_id: int) -> Optional[dict]:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM account_autotopup_pending WHERE id = ?", (pending_id,))
        row = cursor.fetchone()
        return dict(row) if row else None
    except Exception as e:
        logger.error("Failed to get pending top-up %s: %s", pending_id, e)
        return None
    finally:
        if conn:
            conn.close()


def resolve_pending_topup(
    pending_id: int,
    status: str,
    confirmed_amount: Optional[float] = None,
    confirmed_date: Optional[str] = None,
    txn_id: Optional[int] = None,
) -> bool:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE account_autotopup_pending SET status = ?, confirmed_amount = ?, confirmed_date = ?, txn_id = ? "
            "WHERE id = ? AND status = 'pending'",
            (status, confirmed_amount, confirmed_date, txn_id, pending_id)
        )
        conn.commit()
        return cursor.rowcount > 0
    except Exception as e:
        logger.error("Failed to resolve pending top-up %s: %s", pending_id, e)
        return False
    finally:
        if conn:
            conn.close()


def create_treasury_bill(
    account_id: int,
    buy_txn_id: int,
    ticker: str,
    face_value: float,
    purchase_price: float,
    purchase_date: str,
    maturity_date: str,
    auto_reinvest: bool = False,
    notes: Optional[str] = None,
    indicative_ytm: Optional[float] = None,
    ytm_confirmed: bool = True,
) -> Optional[int]:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            """INSERT INTO treasury_bills
                   (account_id, buy_txn_id, ticker, face_value, purchase_price,
                    indicative_ytm, purchase_date, maturity_date, auto_reinvest, notes, ytm_confirmed)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (account_id, buy_txn_id, ticker, face_value, purchase_price,
             indicative_ytm, purchase_date, maturity_date, 1 if auto_reinvest else 0, notes,
             1 if ytm_confirmed else 0)
        )
        conn.commit()
        _bump_ledger_revision()
        return cursor.lastrowid
    except Exception as e:
        logger.error("Failed to create treasury bill for account %s: %s", account_id, e)
        return None
    finally:
        if conn:
            conn.close()


def get_treasury_bill(bill_id: int) -> Optional[dict]:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM treasury_bills WHERE id = ?", (bill_id,))
        row = cursor.fetchone()
        return dict(row) if row else None
    except Exception as e:
        logger.error("Failed to get treasury bill %s: %s", bill_id, e)
        return None
    finally:
        if conn:
            conn.close()


def get_treasury_bill_by_ticker(ticker: str) -> Optional[dict]:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM treasury_bills WHERE ticker = ?", (ticker,))
        row = cursor.fetchone()
        return dict(row) if row else None
    except Exception as e:
        logger.error("Failed to get treasury bill by ticker %s: %s", ticker, e)
        note_read_failure("treasury_bills")
        return None
    finally:
        if conn:
            conn.close()


def get_treasury_bills_for_account(account_id: int) -> list:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM treasury_bills WHERE account_id = ? ORDER BY purchase_date",
            (account_id,)
        )
        return [dict(row) for row in cursor.fetchall()]
    except Exception as e:
        logger.error("Failed to get treasury bills for account %s: %s", account_id, e)
        return []
    finally:
        if conn:
            conn.close()


def get_open_treasury_bills_due(as_of_date: str) -> list:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM treasury_bills WHERE status = 'Open' AND maturity_date <= ?",
            (as_of_date,)
        )
        return [dict(row) for row in cursor.fetchall()]
    except Exception as e:
        logger.error("Failed to get open treasury bills due by %s: %s", as_of_date, e)
        return []
    finally:
        if conn:
            conn.close()


def close_treasury_bill(bill_id: int, close_date: str, notes: str, rolled_into_bill_id: Optional[int] = None) -> bool:
    """Posts the par-value Sell and closes the bill in one commit: a payout saved without the closed status would be paid again. False for a bill that is not Open or whose account is deleted."""
    if _invalid_txn_field({"txn_date": close_date}):
        logger.error("Refused to close treasury bill %s: invalid date", bill_id)
        return False
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")  # the bill is read before the first write: a payout and a face-value save must not interleave
        bill = cursor.execute(
            "SELECT b.account_id, b.ticker, b.face_value, a.currency FROM treasury_bills b JOIN accounts a ON a.id = b.account_id "
            "WHERE b.id = ? AND b.status = 'Open' AND a.deleted_at IS NULL",
            (bill_id,)
        ).fetchone()
        if not bill:
            return False
        cursor.execute(
            """INSERT INTO account_transactions
                   (account_id, txn_type, ticker, company_name, currency, txn_date, quantity, unit_price, fee,
                    notes, update_cash, price_in_pence, is_adjustment)
               VALUES (?, 'Sell', ?, 'UK Treasury Bill', ?, ?, 1, ?, 0, ?, 1, 0, 0)""",
            (bill["account_id"], bill["ticker"], bill["currency"], close_date, bill["face_value"], notes)
        )
        cursor.execute(
            "UPDATE treasury_bills SET status = 'Matured', maturity_txn_id = ?, rolled_into_bill_id = ? WHERE id = ? AND status = 'Open'",
            (cursor.lastrowid, rolled_into_bill_id, bill_id)
        )
        if cursor.rowcount != 1:
            conn.rollback()
            return False
        conn.commit()
        _bump_ledger_revision(bill["account_id"])
        return True
    except Exception as e:
        logger.error("Failed to close treasury bill %s: %s", bill_id, e)
        return False
    finally:
        if conn:
            conn.close()


def _reopen_bill_rows(cursor, bill_id: int, payout_txn_id: int) -> None:
    cursor.execute("DELETE FROM account_transactions WHERE id = ?", (payout_txn_id,))
    cursor.execute(
        "UPDATE treasury_bills SET status = 'Open', maturity_txn_id = NULL, rolled_into_bill_id = NULL WHERE id = ?",
        (bill_id,)
    )


def update_treasury_bill_auto_reinvest(bill_id: int, auto_reinvest: bool) -> bool:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE treasury_bills SET auto_reinvest = ? WHERE id = ?",
            (1 if auto_reinvest else 0, bill_id)
        )
        conn.commit()
        return cursor.rowcount > 0
    except Exception as e:
        logger.error("Failed to update auto_reinvest for treasury bill %s: %s", bill_id, e)
        return False
    finally:
        if conn:
            conn.close()


def delete_treasury_bill(bill_id: int) -> bool:
    """Deletes the bill, its Buy and its payout, and reopens a bill rolled into it, in one commit: a bill row left without its Buy would still pay out."""
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        bill = cursor.execute(
            "SELECT account_id, buy_txn_id, maturity_txn_id FROM treasury_bills WHERE id = ?", (bill_id,)
        ).fetchone()
        if not bill:
            return False
        rolled = cursor.execute("SELECT id, maturity_txn_id FROM treasury_bills WHERE rolled_into_bill_id = ?", (bill_id,)).fetchall()
        for row in rolled:
            _reopen_bill_rows(cursor, row["id"], row["maturity_txn_id"])
        for txn_id in (bill["buy_txn_id"], bill["maturity_txn_id"]):
            cursor.execute("DELETE FROM account_import_links WHERE txn_id = ?", (txn_id,))
            cursor.execute("DELETE FROM account_transactions WHERE id = ?", (txn_id,))
        cursor.execute("DELETE FROM treasury_bills WHERE id = ?", (bill_id,))
        conn.commit()
        _bump_ledger_revision(bill["account_id"])
        return True
    except Exception as e:
        logger.error("Failed to delete treasury bill %s: %s", bill_id, e)
        return False
    finally:
        if conn:
            conn.close()


def get_treasury_bills_pending_ytm_confirmation(as_of_date: str, account_id: Optional[int] = None) -> list:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        if account_id is None:
            cursor.execute(
                "SELECT * FROM treasury_bills WHERE status = 'Open' AND ytm_confirmed = 0 "
                "AND purchase_date <= ? ORDER BY purchase_date",
                (as_of_date,)
            )
        else:
            cursor.execute(
                "SELECT * FROM treasury_bills WHERE status = 'Open' AND ytm_confirmed = 0 "
                "AND purchase_date <= ? AND account_id = ? ORDER BY purchase_date",
                (as_of_date, account_id)
            )
        return [dict(row) for row in cursor.fetchall()]
    except Exception as e:
        logger.error("Failed to get treasury bills pending YTM confirmation: %s", e)
        return []
    finally:
        if conn:
            conn.close()


def save_treasury_bill_valuation(bill_id: int, face_value: float, indicative_ytm: Optional[float], reopen: bool = False) -> bool:
    """Saves the bill's valuation with its effect on the posted payout in one commit: `reopen` undoes a rollover the new amount no longer matches, otherwise a Matured bill's Sell takes the new face value."""
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")  # the bill is read before the first write: a payout and a face-value save must not interleave
        bill = cursor.execute("SELECT account_id, status, maturity_txn_id FROM treasury_bills WHERE id = ?", (bill_id,)).fetchone()
        if not bill:
            return False
        cursor.execute(
            "UPDATE treasury_bills SET face_value = ?, indicative_ytm = ?, ytm_confirmed = 1 WHERE id = ?",
            (face_value, indicative_ytm, bill_id)
        )
        if reopen:
            _reopen_bill_rows(cursor, bill_id, bill["maturity_txn_id"])
        elif bill["status"] == "Matured" and bill["maturity_txn_id"]:
            cursor.execute("UPDATE account_transactions SET unit_price = ? WHERE id = ?", (face_value, bill["maturity_txn_id"]))
        conn.commit()
        _bump_ledger_revision(bill["account_id"])
        return True
    except Exception as e:
        logger.error("Failed to save the valuation of treasury bill %s: %s", bill_id, e)
        return False
    finally:
        if conn:
            conn.close()


def get_benchmark_tickers(account_id: int) -> list:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM account_benchmark_tickers WHERE account_id = ? ORDER BY sort_order, id",
            (account_id,)
        )
        return [dict(row) for row in cursor.fetchall()]
    except Exception as e:
        logger.error("Failed to get benchmark tickers for account %s: %s", account_id, e)
        return []
    finally:
        if conn:
            conn.close()


def replace_benchmark_tickers(account_id: int, tickers: list) -> bool:
    """Wholesale replace — the edit modal always submits the full list, so delete+reinsert is
    simpler and safer than diffing against the existing rows."""
    if not all(is_valid_ticker(item["ticker"]) for item in tickers):
        logger.error("Refused benchmark tickers for account %s: invalid ticker", account_id)
        return False
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("DELETE FROM account_benchmark_tickers WHERE account_id = ?", (account_id,))
        for sort_order, item in enumerate(tickers):
            cursor.execute(
                "INSERT INTO account_benchmark_tickers (account_id, ticker, display_name, sort_order) VALUES (?, ?, ?, ?)",
                (account_id, item["ticker"], item["display_name"], sort_order)
            )
        conn.commit()
        return True
    except Exception as e:
        logger.error("Failed to replace benchmark tickers for account %s: %s", account_id, e)
        return False
    finally:
        if conn:
            conn.close()
