"""Tests for the Freetrade CSV reconcile engine (account_csv_reconcile_engine): classifying export rows against the ledger and applying the operator's decisions."""
import csv
import io
from unittest.mock import patch

import pytest

from accounts import account_csv_reconcile_engine as engine
from accounts import accounts_engine
from db.account_store import add_transaction, delete_transaction, get_import_links, get_transactions
from db.database import create_account, get_connection

pytestmark = pytest.mark.restore_tables("account_import_links", "account_transactions", "treasury_bills")

_COLUMNS = (
    "Title,Type,Timestamp,Account Currency,Total Amount in Account Currency,Buy / Sell,Ticker,ISIN,"
    "Price per Share in Account Currency,Stamp Duty,Quantity,Instrument Currency,"
    "Total Amount in Instrument Currency,Price per Share,FX Rate,Base FX Rate,FX Fee (BPS),FX Fee Amount,"
    "Dividend Ex Date,Dividend Pay Date,Dividend Eligible Quantity,Dividend Amount Per Share,"
    "Dividend Gross Distribution Amount,Dividend Net Distribution Amount,"
    "Dividend Withheld Tax Percentage,Dividend Withheld Tax Amount,Venue,Order ID"
).split(",")


def _csv(*rows: dict) -> str:
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=_COLUMNS)
    writer.writeheader()
    for r in rows:
        writer.writerow({c: r.get(c, "") for c in _COLUMNS})
    return out.getvalue()


def _order(order_id, date="15/03/2026", total="10.00", qty="2", side="BUY", ticker="ZZREC", isin="GB00ZZREC001"):
    return {
        "Title": "Rec Co", "Type": "ORDER", "Timestamp": date, "Account Currency": "GBP",
        "Total Amount in Account Currency": total, "Buy / Sell": side, "Ticker": ticker, "ISIN": isin,
        "Price per Share in Account Currency": "5.00", "Quantity": qty, "Instrument Currency": "GBP",
        "Price per Share": "5.00", "Venue": "London Stock Exchange", "Order ID": order_id,
    }


def _top_up(date="01/03/2026", amount="50.00", kind="TOP_UP"):
    return {"Title": "Top up", "Type": kind, "Timestamp": date, "Account Currency": "GBP",
            "Total Amount in Account Currency": amount}


def _transfer(date="02/03/2026", amount="25.00"):
    return {"Title": "Transfer to ISA", "Type": "INTERNAL_TRANSFER", "Timestamp": date,
            "Account Currency": "GBP", "Total Amount in Account Currency": amount}


def _account(name):
    return create_account(name, "GBP", initial_cash=0.0)


def _ledger_buy(aid, date="2026-03-15", qty=2, price=5.0, ticker="ZZREC.L", isin="GB00ZZREC001"):
    return add_transaction(aid, "Buy", date, ticker=ticker, isin=isin, currency="GBP", quantity=qty,
                           unit_price=price, exchange_rate=1.0)


def _ledger_cash(aid, date="2026-03-01", amount=50.0):
    return add_transaction(aid, "Cash", date, currency="GBP", unit_price=amount, exchange_rate=1.0)


@pytest.fixture(autouse=True)
def _resolvable():
    with patch.object(engine, "_ticker_resolvable", return_value=True), \
         patch("accounts.account_csv_import_engine._ticker_resolvable", return_value=True), \
         patch.object(accounts_engine, "_ticker_known", return_value=True):
        yield


def _by_ref(result):
    return {e["ref"]: e for e in result["entries"]}


@pytest.mark.db
def test_matched_row_has_reconcile_default():
    """Same kind, instrument and date with the same amount and quantity is matched, defaults to reconcile and offers reconcile/skip."""
    aid = _account("RecMatchAcc")
    _ledger_buy(aid)
    entry = _by_ref(engine.analyse_csv(aid, _csv(_order("O1")), "reconcile"))["ft:order:O1"]
    assert entry["status"] == "matched"
    assert entry["default_action"] == "reconcile"
    assert entry["actions"] == ["reconcile", "skip"]


@pytest.mark.db
def test_amount_within_tolerance_still_matches():
    """A GBP amount off by a few pence on a large order stays within max(0.02, 0.2%) and matches."""
    aid = _account("RecTolAcc")
    add_transaction(aid, "Buy", "2026-03-15", ticker="ZZREC.L", isin="GB00ZZREC001", currency="GBP",
                    quantity=2, unit_price=500.0, exchange_rate=1.0)
    entry = _by_ref(engine.analyse_csv(aid, _csv(_order("O1", total="1000.50")), "reconcile"))["ft:order:O1"]
    assert entry["status"] == "matched"


@pytest.mark.db
@pytest.mark.parametrize("override, ledger_kwargs, differences", [
    ({"date": "17/03/2026"}, {}, ["date"]),
    ({"total": "12.00"}, {}, ["amount"]),
    ({"qty": "3"}, {}, ["quantity"]),
], ids=["date", "amount", "quantity"])
def test_near_row_lists_what_differs(override, ledger_kwargs, differences):
    """A candidate within five days that differs in one field is near, lists that field, defaults to skip and offers keep/replace/skip."""
    aid = _account(f"RecNear{differences[0]}Acc")
    _ledger_buy(aid, **ledger_kwargs)
    entry = _by_ref(engine.analyse_csv(aid, _csv(_order("O1", **override)), "reconcile"))["ft:order:O1"]
    assert entry["status"] == "near"
    assert entry["differences"] == differences
    assert entry["default_action"] == "skip"
    assert entry["actions"] == ["keep", "replace", "skip"]


@pytest.mark.db
def test_candidate_more_than_five_days_away_is_new():
    """A same-instrument ledger row six days off is not a candidate, so the file row is new and the ledger row is ledger-only."""
    aid = _account("RecFarAcc")
    _ledger_buy(aid, date="2026-03-09")
    result = engine.analyse_csv(aid, _csv(_order("O1"), _top_up(date="05/03/2026", amount="1.00")), "reconcile")
    assert _by_ref(result)["ft:order:O1"]["status"] == "new"
    assert [r["date"] for r in result["ledger_only"]] == ["2026-03-09"]


@pytest.mark.db
def test_new_row_defaults_to_import_and_unresolved_ticker_is_an_error():
    """A row with no ledger counterpart defaults to import; a ticker that cannot be resolved is an error with no actions."""
    aid = _account("RecNewAcc")
    csv_text = _csv(_order("O1"), _order("O2", ticker="ZZBAD", isin="GB00ZZBAD001"))
    with patch.object(engine, "_ticker_resolvable", side_effect=lambda t: t != "ZZBAD.L"):
        refs = _by_ref(engine.analyse_csv(aid, csv_text, "reconcile"))
    assert refs["ft:order:O1"]["status"] == "new"
    assert refs["ft:order:O1"]["default_action"] == "import"
    assert refs["ft:order:O1"]["actions"] == ["import", "skip"]
    assert refs["ft:order:O2"]["status"] == "error"
    assert refs["ft:order:O2"]["actions"] == []


@pytest.mark.db
def test_internal_transfer_matches_ledger_transfer_and_new_transfers_default_to_skip():
    """An INTERNAL_TRANSFER row matches a ledger Transfer/Cash row of the same date and amount; with no counterpart it is new but defaults to skip."""
    aid = _account("RecTransferAcc")
    _ledger_cash(aid, date="2026-03-02", amount=25.0)
    matched = engine.analyse_csv(aid, _csv(_transfer()), "reconcile")["entries"][0]
    assert matched["status"] == "matched"
    other = _account("RecTransferNewAcc")
    new = engine.analyse_csv(other, _csv(_transfer()), "reconcile")["entries"][0]
    assert new["status"] == "new"
    assert new["default_action"] == "skip"


@pytest.mark.db
def test_ledger_only_rows_are_limited_to_the_file_range_and_reconcile_mode():
    """Unmatched ledger rows inside the file's date range are ledger-only in reconcile mode; outside the range, adjustments and T-Bill sells are excluded; new mode lists none."""
    aid = _account("RecLedgerOnlyAcc")
    _ledger_cash(aid, date="2026-03-05", amount=10.0)
    _ledger_cash(aid, date="2025-01-01", amount=11.0)
    add_transaction(aid, "Cash", "2026-03-06", currency="GBP", unit_price=12.0, exchange_rate=1.0, is_adjustment=True)
    add_transaction(aid, "Sell", "2026-03-07", ticker="TBILL-99", currency="GBP", quantity=1, unit_price=100.0, exchange_rate=1.0)
    csv_text = _csv(_top_up(date="01/03/2026"), _top_up(date="10/03/2026", amount="20.00"))
    result = engine.analyse_csv(aid, csv_text, "reconcile")
    assert [(r["date"], r["amount"]) for r in result["ledger_only"]] == [("2026-03-05", 10.0)]
    assert engine.analyse_csv(aid, csv_text, "new")["ledger_only"] == []


@pytest.mark.db
def test_new_mode_preview_lists_only_new_and_error_rows():
    """The 'new' preview hides matched rows (counted only) while reconcile mode shows them."""
    aid = _account("RecPreviewNewAcc")
    _ledger_cash(aid)
    csv_text = _csv(_top_up(), _top_up(date="03/03/2026", amount="70.00"))
    new_view = engine.preview_csv(aid, csv_text, "new")
    assert [e["status"] for e in new_view["entries"]] == ["new"]
    assert new_view["counts"]["matched"] == 1
    assert all("mapped" not in e for e in new_view["entries"])
    assert len(engine.preview_csv(aid, csv_text, "reconcile")["entries"]) == 2


@pytest.mark.db
def test_apply_import_books_a_transaction_and_links_it_then_preview_shows_linked():
    """Importing a new row adds the ledger row plus an 'imported' link, and a second preview classifies the row as linked with no actions."""
    aid = _account("RecApplyImportAcc")
    csv_text = _csv(_order("O1"))
    result = engine.apply_csv(aid, csv_text, "new", {"ft:order:O1": "import"})
    assert result["imported"] == 1
    assert result["new_tickers"] == ["ZZREC.L"]
    txns = get_transactions(aid)
    assert len(txns) == 1 and txns[0]["ticker"] == "ZZREC.L"
    assert get_import_links(aid)["ft:order:O1"]["status"] == "imported"
    again = engine.analyse_csv(aid, csv_text, "reconcile")
    assert again["entries"][0]["status"] == "linked"
    assert again["entries"][0]["actions"] == []
    assert engine.apply_csv(aid, csv_text, "new", {"ft:order:O1": "import"})["imported"] == 0
    assert len(get_transactions(aid)) == 1


@pytest.mark.db
def test_apply_reconcile_links_without_changing_the_ledger():
    """Reconciling a matched row links it to the existing ledger row and leaves that row untouched."""
    aid = _account("RecApplyReconcileAcc")
    txn_id = _ledger_buy(aid)
    result = engine.apply_csv(aid, _csv(_order("O1")), "reconcile", {"ft:order:O1": "reconcile"})
    assert result["reconciled"] == 1
    link = get_import_links(aid)["ft:order:O1"]
    assert link == {"txn_id": txn_id, "status": "reconciled"}
    assert len(get_transactions(aid)) == 1


@pytest.mark.db
def test_apply_replace_overwrites_the_ledger_row_with_file_values():
    """Replace on a near row updates date, quantity and price from the file and links it as reconciled."""
    aid = _account("RecApplyReplaceAcc")
    txn_id = _ledger_buy(aid, qty=2)
    result = engine.apply_csv(aid, _csv(_order("O1", date="16/03/2026", total="15.00", qty="3")), "reconcile", {"ft:order:O1": "replace"})
    assert result["replaced"] == 1
    txn = next(t for t in get_transactions(aid) if t["id"] == txn_id)
    assert txn["txn_date"] == "2026-03-16"
    assert txn["quantity"] == pytest.approx(3.0)
    assert get_import_links(aid)["ft:order:O1"]["status"] == "reconciled"


@pytest.mark.db
def test_apply_keep_links_a_near_row_without_overwriting():
    """Keep on a near row links it to the ledger row and leaves the ledger values alone."""
    aid = _account("RecApplyKeepAcc")
    txn_id = _ledger_buy(aid, qty=2)
    result = engine.apply_csv(aid, _csv(_order("O1", qty="3", total="15.00")), "reconcile", {"ft:order:O1": "keep"})
    assert result["reconciled"] == 1
    assert next(t for t in get_transactions(aid) if t["id"] == txn_id)["quantity"] == pytest.approx(2.0)
    assert get_import_links(aid)["ft:order:O1"]["txn_id"] == txn_id


@pytest.mark.db
def test_disallowed_decisions_are_ignored():
    """Replace on a matched row, import on a matched row and any non-import action in 'new' mode do nothing."""
    aid = _account("RecDisallowedAcc")
    _ledger_buy(aid)
    csv_text = _csv(_order("O1"), _top_up())
    decisions = {"ft:order:O1": "replace", _top_up_ref(csv_text): "reconcile"}
    result = engine.apply_csv(aid, csv_text, "reconcile", decisions)
    assert (result["imported"], result["reconciled"], result["replaced"]) == (0, 0, 0)
    assert get_import_links(aid) == {}

    near_aid = _account("RecDisallowedNewModeAcc")
    _ledger_buy(near_aid)
    result = engine.apply_csv(near_aid, csv_text, "new", {"ft:order:O1": "reconcile"})
    assert result["reconciled"] == 0
    assert get_import_links(near_aid) == {}


def _top_up_ref(csv_text):
    return next(e["ref"] for e in engine.analyse_csv(_account("RecRefProbeAcc"), csv_text, "reconcile")["entries"] if e["file_type"] == "TOP_UP")


@pytest.mark.db
def test_skip_and_missing_decisions_change_nothing():
    """Rows decided 'skip' or absent from the decisions are neither imported nor linked."""
    aid = _account("RecSkipAcc")
    csv_text = _csv(_order("O1"), _order("O2", date="20/03/2026", total="20.00", qty="4"))
    result = engine.apply_csv(aid, csv_text, "new", {"ft:order:O1": "skip"})
    assert result["imported"] == 0
    assert get_transactions(aid) == []


@pytest.mark.db
def test_tbill_import_and_near_actions():
    """A new T-Bill order is imported through buy_treasury_bill; a T-Bill near-match with a different maturity offers only keep/skip."""
    aid = _account("RecTbillAcc")
    _ledger_cash(aid, date="2026-03-01", amount=3000.0)
    tbill = {"Title": "UK T-Bill 15/09/26", "Type": "ORDER", "Timestamp": "16/03/2026", "Account Currency": "GBP",
             "Total Amount in Account Currency": "980.50", "Buy / Sell": "BUY", "Quantity": "1000", "Order ID": "TB1"}
    result = engine.apply_csv(aid, _csv(tbill), "new", {"ft:order:TB1": "import"})
    assert result["tbills_imported"] == 1
    assert any((t["ticker"] or "").startswith("TBILL-") for t in get_transactions(aid))

    other = _account("RecTbillNearAcc")
    _ledger_cash(other, date="2026-03-01", amount=3000.0)
    engine.apply_csv(other, _csv(tbill), "new", {"ft:order:TB1": "import"})
    conn = get_connection()
    try:
        conn.execute("DELETE FROM account_import_links WHERE account_id = ?", (other,))
        conn.commit()
    finally:
        conn.close()
    shifted = dict(tbill, Title="UK T-Bill 15/10/26", **{"Order ID": "TB2"})
    entry = engine.analyse_csv(other, _csv(shifted), "reconcile")["entries"][0]
    assert entry["status"] == "near"
    assert "maturity_date" in entry["differences"]
    assert entry["actions"] == ["keep", "skip"]


@pytest.mark.db
def test_delete_transaction_removes_its_import_link():
    """Deleting a ledger row removes the link that pointed at it, so the file row becomes new again."""
    aid = _account("RecDeleteLinkAcc")
    csv_text = _csv(_order("O1"))
    engine.apply_csv(aid, csv_text, "new", {"ft:order:O1": "import"})
    txn_id = get_import_links(aid)["ft:order:O1"]["txn_id"]
    assert delete_transaction(txn_id)
    assert get_import_links(aid) == {}
    assert engine.analyse_csv(aid, csv_text, "new")["entries"][0]["status"] == "new"


@pytest.mark.db
def test_ledger_row_already_linked_is_not_offered_as_a_match():
    """A ledger row linked to one file row is excluded from matching for other rows."""
    aid = _account("RecLinkedExcludedAcc")
    _ledger_buy(aid)
    engine.apply_csv(aid, _csv(_order("O1")), "reconcile", {"ft:order:O1": "reconcile"})
    entry = _by_ref(engine.analyse_csv(aid, _csv(_order("O2")), "reconcile"))["ft:order:O2"]
    assert entry["status"] == "new"


@pytest.mark.db
def test_ignored_rows_are_counted_and_bad_header_is_an_error():
    """MONTHLY_STATEMENT rows are counted as ignored, and a file missing required columns returns an error."""
    aid = _account("RecIgnoredAcc")
    statement = {"Title": "Statement", "Type": "MONTHLY_STATEMENT", "Timestamp": "01/04/2026", "Account Currency": "GBP"}
    result = engine.analyse_csv(aid, _csv(statement, _top_up()), "reconcile")
    assert result["ignored"] == 1 and len(result["entries"]) == 1
    assert "error" in engine.analyse_csv(aid, "Title,Type\nx,y\n", "reconcile")
