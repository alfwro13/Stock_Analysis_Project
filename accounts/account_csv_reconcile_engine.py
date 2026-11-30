# GUI name: "Import New Transactions". Canonical scheduled-job names live in scheduler_manifest.JOB_GRAPH.
import logging
from datetime import date
from typing import Optional

from accounts import accounts_engine
from accounts.account_csv_import_engine import (
    TickerResolver, _CSV_SKIP_REASON_LABELS, _csv_float, _map_csv_row, _NonFiniteNumber, _ticker_resolvable,
    add_mapped_transaction, csv_row_key, csv_source_ref, read_csv_rows,
)
from db.account_store import (
    add_import_link, get_import_links, get_transactions, get_treasury_bill_by_ticker, update_transaction,
)

logger = logging.getLogger(__name__)

IMPORT_MODES = ("new", "reconcile")
NEAR_MATCH_DAYS = 5
_ORDER_KINDS = ("Buy", "Sell")
_CASH_KINDS = ("Cash", "Interest", "Transfer")
_LEDGER_KINDS_FOR = {"Transfer": ("Transfer", "Cash")}
_REPLACE_CLEARS = {"fee_currency": None, "fee_exchange_rate": None}


def _days_apart(a: str, b: str) -> int:
    return abs((date.fromisoformat(a) - date.fromisoformat(b)).days)


def _amount_close(a: float, b: float) -> bool:
    return abs(a - b) <= max(0.02, 0.002 * max(abs(a), abs(b)))


def _quantity_close(a: Optional[float], b: Optional[float]) -> bool:
    return a is not None and b is not None and abs(a - b) <= 1e-6 * max(1.0, abs(a))


def _ledger_kind(txn) -> str:
    if txn["txn_type"] == "Buy" and (txn["ticker"] or "").startswith("TBILL-"):
        return "TBill"
    return txn["txn_type"]


def _file_kind(row_type: str, mapped: dict) -> str:
    if "tbill_maturity_date" in mapped:
        return "TBill"
    if row_type == "INTERNAL_TRANSFER":
        return "Transfer"
    return mapped["txn_type"]


def _map_transfer(row: dict) -> tuple:
    """An INTERNAL_TRANSFER row is shown so it can be matched to the ledger's Transfer leg; imported on its own it can only be a Cash deposit, since the other account's leg is not in this file."""
    return _map_csv_row(dict(row, Type="TOP_UP"))


def _file_entries(account_id: int, rows: list) -> tuple:
    resolver = TickerResolver(rows)
    links = get_import_links(account_id)
    entries, ignored = [], 0
    occurrences: dict[str, int] = {}
    ticker_ok: dict[str, bool] = {}
    for row in rows:
        row_type = (row.get("Type") or "").strip()
        try:
            if row_type == "INTERNAL_TRANSFER":
                mapped, reason, key = _map_transfer(row)
            else:
                mapped, reason, key = _map_csv_row(row, resolver.resolve)
            amount = _csv_float(row.get("Total Amount in Account Currency"))
        except _NonFiniteNumber:
            mapped, reason, key = None, "bad_number", None
        if reason in ("blank_row", "ignored"):
            ignored += reason == "ignored"
            continue
        base = csv_row_key(row)
        occurrences[base] = occurrences.get(base, 0) + 1
        ref = csv_source_ref(row, occurrences[base])
        entry = {
            "ref": ref, "title": row.get("Title") or None, "file_type": row_type,
            "date": mapped["txn_date"] if mapped else None, "isin": (row.get("ISIN") or "").strip().upper() or None,
            "amount": None, "quantity": None, "ticker": key or (row.get("Ticker") or None),
        }
        if mapped is None:
            entries.append(dict(entry, status="error", reason=_CSV_SKIP_REASON_LABELS[reason]))
            continue
        if row_type == "INTERNAL_TRANSFER":
            mapped["notes"] = row.get("Title") or None
        kind = _file_kind(row_type, mapped)
        entry.update(
            kind=kind, ticker=mapped.get("ticker"), amount=-amount if kind in ("Buy", "TBill") else amount,
            quantity=mapped.get("quantity") if kind in _ORDER_KINDS else None,
            maturity_date=mapped.get("tbill_maturity_date"), mapped=mapped,
        )
        ticker = mapped.get("ticker")
        if ticker:
            if ticker not in ticker_ok:
                ticker_ok[ticker] = _ticker_resolvable(ticker)
            if not ticker_ok[ticker]:
                entries.append(dict(entry, status="error", reason=_CSV_SKIP_REASON_LABELS["unresolved_ticker"]))
                continue
        if ref in links:
            entries.append(dict(entry, status="linked", link_status=links[ref]["status"], ledger_id=links[ref]["txn_id"]))
            continue
        entries.append(dict(entry, status="pending"))
    return entries, ignored, links


def _ledger_view(txn) -> dict:
    kind = _ledger_kind(txn)
    view = {
        "id": txn["id"], "kind": kind, "txn_type": txn["txn_type"], "date": txn["txn_date"],
        "ticker": txn["ticker"], "isin": (txn["isin"] or "").upper() or None,
        "quantity": txn["quantity"], "amount": round(accounts_engine._cash_delta(txn), 2), "notes": txn["notes"],
        "maturity_date": None,
    }
    if kind == "TBill":
        bill = get_treasury_bill_by_ticker(txn["ticker"])
        view["maturity_date"] = bill["maturity_date"] if bill else None
    return view


def _same_instrument(entry: dict, ledger: dict) -> bool:
    if entry["kind"] in _CASH_KINDS or entry["kind"] == "TBill":
        return True
    if entry["isin"] and ledger["isin"] and entry["isin"] == ledger["isin"]:
        return True
    return bool(entry["ticker"]) and (ledger["ticker"] or "").upper() == entry["ticker"].upper()


def _differences(entry: dict, ledger: dict) -> list:
    diffs = []
    if entry["date"] != ledger["date"]:
        diffs.append("date")
    if not _amount_close(entry["amount"], ledger["amount"]):
        diffs.append("amount")
    if entry["kind"] in _ORDER_KINDS and not _quantity_close(entry["quantity"], ledger["quantity"]):
        diffs.append("quantity")
    if entry["kind"] == "TBill" and entry["maturity_date"] != ledger["maturity_date"]:
        diffs.append("maturity_date")
    return diffs


def _is_candidate(entry: dict, ledger: dict) -> bool:
    if ledger["kind"] not in _LEDGER_KINDS_FOR.get(entry["kind"], (entry["kind"],)):
        return False
    if not _same_instrument(entry, ledger) or _days_apart(entry["date"], ledger["date"]) > NEAR_MATCH_DAYS:
        return False
    if entry["kind"] in _CASH_KINDS or entry["kind"] == "TBill":
        return entry["date"] == ledger["date"] or _amount_close(entry["amount"], ledger["amount"])
    return True


def _match(entries: list, ledger: list) -> set:
    pending = [e for e in entries if e["status"] == "pending"]
    used: set = set()
    for entry in pending:
        for row in ledger:
            if row["id"] not in used and _is_candidate(entry, row) and not _differences(entry, row):
                entry.update(status="matched", ledger=row, differences=[])
                used.add(row["id"])
                break
    for entry in (e for e in pending if e["status"] == "pending"):
        candidates = [r for r in ledger if r["id"] not in used and _is_candidate(entry, r)]
        if not candidates:
            entry["status"] = "new"
            continue
        best = min(candidates, key=lambda r: (_days_apart(entry["date"], r["date"]), abs(entry["amount"] - r["amount"])))
        entry.update(status="near", ledger=best, differences=_differences(entry, best))
        used.add(best["id"])
    return used


def _allowed_actions(entry: dict) -> list:
    if entry["status"] == "new":
        return ["import", "skip"]
    if entry["status"] == "matched":
        return ["reconcile", "skip"]
    if entry["status"] == "near":
        return ["keep", "skip"] if entry["kind"] == "TBill" else ["keep", "replace", "skip"]
    return []


def _default_action(entry: dict) -> Optional[str]:
    if entry["status"] == "new":
        return "skip" if entry["kind"] == "Transfer" else "import"
    if entry["status"] == "matched":
        return "reconcile"
    if entry["status"] == "near":
        return "skip"
    return None


def analyse_csv(account_id: int, csv_text: str, mode: str) -> dict:
    """Sorts every export row into new / matched / near / linked / error against the account's ledger; ledger rows in the file's date range that nothing matched come back as `ledger_only`. Nothing is written."""
    rows, error = read_csv_rows(csv_text)
    if error:
        return {"error": error}
    entries, ignored, links = _file_entries(account_id, rows)
    linked_txn_ids = {link["txn_id"] for link in links.values()}
    ledger = [
        _ledger_view(t) for t in get_transactions(account_id)
        if t["id"] not in linked_txn_ids and not t["is_adjustment"]
        and not (t["txn_type"] == "Sell" and (t["ticker"] or "").startswith("TBILL-"))
    ]
    used = _match(entries, ledger)
    dates = [e["date"] for e in entries if e["date"]]
    ledger_only = []
    if mode == "reconcile" and dates:
        first, last = min(dates), max(dates)
        ledger_only = [r for r in ledger if r["id"] not in used and first <= r["date"] <= last]
    for entry in entries:
        entry["actions"] = _allowed_actions(entry)
        entry["default_action"] = _default_action(entry)
    counts = {status: sum(1 for e in entries if e["status"] == status) for status in ("new", "matched", "near", "linked", "error")}
    return {"entries": entries, "ledger_only": ledger_only, "counts": counts, "ignored": ignored}


def _public_entry(entry: dict) -> dict:
    return {k: v for k, v in entry.items() if k != "mapped"}


def preview_csv(account_id: int, csv_text: str, mode: str) -> dict:
    """In `new` mode only rows with no ledger counterpart (and unimportable rows) are listed; matched, near and linked rows are counted as already in the ledger."""
    result = analyse_csv(account_id, csv_text, mode)
    if result.get("error"):
        return result
    shown = result["entries"] if mode == "reconcile" else [e for e in result["entries"] if e["status"] in ("new", "error")]
    return {
        "mode": mode,
        "entries": [_public_entry(e) for e in shown],
        "ledger_only": result["ledger_only"],
        "counts": result["counts"],
        "ignored": result["ignored"],
    }


def _replace_fields(mapped: dict) -> dict:
    fields = {k: v for k, v in mapped.items() if k != "notes"}
    fields.update(_REPLACE_CLEARS)
    return fields


def apply_csv(account_id: int, csv_text: str, mode: str, decisions: dict) -> dict:
    """Re-analyses the same file and carries out each `ref -> action` decision only when that action is still allowed for the row, so a stale preview can never link or overwrite the wrong ledger row."""
    result = analyse_csv(account_id, csv_text, mode)
    if result.get("error"):
        return result
    done = {"imported": 0, "reconciled": 0, "replaced": 0}
    failed, new_tickers, tbills = [], set(), 0
    for entry in result["entries"]:
        action = decisions.get(entry["ref"])
        if action in (None, "skip") or action not in entry["actions"]:
            continue
        if mode == "new" and action != "import":
            continue
        if action == "import":
            txn_id = add_mapped_transaction(account_id, entry["mapped"])
            if txn_id is None or not add_import_link(account_id, entry["ref"], txn_id, "imported"):
                failed.append({"date": entry["date"], "ticker": entry["ticker"], "title": entry["title"]})
                continue
            done["imported"] += 1
            tbills += entry["kind"] == "TBill"
            if entry["ticker"]:
                new_tickers.add(entry["ticker"])
            continue
        txn_id = entry["ledger"]["id"]
        if action == "replace" and not update_transaction(txn_id, **_replace_fields(entry["mapped"])):
            failed.append({"date": entry["date"], "ticker": entry["ticker"], "title": entry["title"]})
            continue
        if not add_import_link(account_id, entry["ref"], txn_id, "reconciled"):
            failed.append({"date": entry["date"], "ticker": entry["ticker"], "title": entry["title"]})
            continue
        done["replaced" if action == "replace" else "reconciled"] += 1
    return dict(done, failed=failed, new_tickers=sorted(new_tickers), tbills_imported=tbills)
