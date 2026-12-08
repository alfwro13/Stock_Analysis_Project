"""Tests for GIA/broker-CSV activity import into a built-in account (account_csv_import_engine.import_csv_activities)."""
import csv
import io
from unittest.mock import patch

import pytest

from accounts import account_csv_import_engine
from accounts import accounts_engine
from accounts.accounts_engine import cash_balance
from db.account_store import add_transaction, get_transactions
from db.database import create_account

pytestmark = [
    pytest.mark.restore_tables("account_import_links", "account_transactions", "treasury_bills"),
    pytest.mark.usefixtures("split_market"),
]


_HEADER = (
    "Title,Type,Timestamp,Account Currency,Total Amount in Account Currency,Buy / Sell,Ticker,ISIN,"
    "Price per Share in Account Currency,Stamp Duty,Quantity,Instrument Currency,"
    "Total Amount in Instrument Currency,Price per Share,FX Rate,Base FX Rate,FX Fee (BPS),FX Fee Amount,"
    "Dividend Ex Date,Dividend Pay Date,Dividend Eligible Quantity,Dividend Amount Per Share,"
    "Dividend Gross Distribution Amount,Dividend Net Distribution Amount,"
    "Dividend Withheld Tax Percentage,Dividend Withheld Tax Amount\n"
)


def _csv(*rows: str) -> str:
    return _HEADER + "".join(row + "\n" for row in rows)


def _row(d: dict) -> dict:
    base = {h: "" for h in _HEADER.strip().split(",")}
    base.update(d)
    return base


@pytest.mark.db
def test_map_gbp_buy_exchange_rate_is_one():
    row = _row({
        "Title": "FirstGroup", "Type": "ORDER", "Timestamp": "01/02/2021", "Account Currency": "GBP",
        "Total Amount in Account Currency": "4.41", "Buy / Sell": "BUY", "Ticker": "FGP.L",
        "Price per Share in Account Currency": "0.731667", "Stamp Duty": "0.02", "Quantity": "6",
        "Instrument Currency": "GBP", "Price per Share": "0.731667",
    })
    mapped, reason, _ = account_csv_import_engine._map_csv_row(row)
    assert reason is None
    assert mapped["txn_type"] == "Buy"
    assert mapped["ticker"] == "FGP.L"
    assert mapped["exchange_rate"] == pytest.approx(1.0)
    assert mapped["fee"] == pytest.approx(0.02)


@pytest.mark.db
def test_map_captures_isin_for_order_and_dividend_blank_for_cash():
    order_row = _row({
        "Title": "FirstGroup", "Type": "ORDER", "Timestamp": "01/02/2021", "Account Currency": "GBP",
        "Total Amount in Account Currency": "4.41", "Buy / Sell": "BUY", "Ticker": "FGP.L",
        "ISIN": "GB0003452173", "Price per Share in Account Currency": "0.731667", "Stamp Duty": "0.02",
        "Quantity": "6", "Instrument Currency": "GBP", "Price per Share": "0.731667",
    })
    mapped, _, _ = account_csv_import_engine._map_csv_row(order_row)
    assert mapped["isin"] == "GB0003452173"

    dividend_row = _row({
        "Title": "GSK.L", "Type": "DIVIDEND", "Timestamp": "13/04/2023", "Account Currency": "GBP",
        "Total Amount in Account Currency": "0.13", "Ticker": "GSK.L", "ISIN": "GB00BN7SWP63",
        "Instrument Currency": "GBP", "Dividend Eligible Quantity": "1", "Dividend Amount Per Share": "0.1375",
        "Dividend Net Distribution Amount": "0.1375", "Dividend Withheld Tax Amount": "0.00",
    })
    mapped, _, _ = account_csv_import_engine._map_csv_row(dividend_row)
    assert mapped["isin"] == "GB00BN7SWP63"

    top_up_row = _row({"Title": "Top up", "Type": "TOP_UP", "Timestamp": "01/02/2021",
                        "Account Currency": "GBP", "Total Amount in Account Currency": "50.00"})
    mapped, _, _ = account_csv_import_engine._map_csv_row(top_up_row)
    assert "isin" not in mapped


@pytest.mark.db
def test_map_fx_buy_derives_rate_from_dual_currency_prices_and_converts_fee():
    """SPCE buy from the sample file: Price per Share in Account Currency / Price per Share gives the
    mid-market GBP rate; Stamp Duty + FX Fee Amount (both in GBP) must be divided by that rate to land
    back in native (USD) currency, since add_transaction()/_cash_delta() multiplies fee by exchange_rate."""
    row = _row({
        "Title": "Virgin Galactic", "Type": "ORDER", "Timestamp": "01/02/2021", "Account Currency": "GBP",
        "Total Amount in Account Currency": "38.94", "Buy / Sell": "BUY", "Ticker": "SPCE",
        "Price per Share in Account Currency": "764.27896", "Stamp Duty": "0.00", "Quantity": "0.05072755",
        "Instrument Currency": "USD", "Price per Share": "1044.60", "FX Fee Amount": "0.17",
    })
    mapped, reason, _ = account_csv_import_engine._map_csv_row(row)
    assert reason is None
    assert mapped["currency"] == "USD"
    assert mapped["exchange_rate"] == pytest.approx(764.27896 / 1044.60, rel=1e-6)
    assert mapped["fee"] == pytest.approx(0.17 / (764.27896 / 1044.60), rel=1e-4)


@pytest.mark.db
def test_map_buy_overrides_to_pence_when_cache_disagrees_with_csv_currency():
    """Regression for a reported bug: Rolls-Royce (RR.L) is reported by the broker as a GBP trade
    (price already divided by 100), but Yahoo/asset_profiles quotes RR.L in GBp pence — the only
    convention that matters for later market-value lookups. Without this override, the historical
    value chart (backfill_value_history) treats Yahoo's pence price as pounds and inflates the
    chart ~100x, while the cash/cost-basis math (which only cares about qty*price*fx) must stay
    numerically identical before and after the override."""
    row = _row({
        "Title": "Rolls-Royce", "Type": "ORDER", "Timestamp": "02/04/2024", "Account Currency": "GBP",
        "Total Amount in Account Currency": "21.04", "Buy / Sell": "BUY", "Ticker": "RR.L",
        "Price per Share in Account Currency": "4.188", "Stamp Duty": "0.10", "Quantity": "5",
        "Instrument Currency": "GBP", "Price per Share": "4.188",
    })
    with patch.object(account_csv_import_engine, "_cached_ticker_currency", return_value="GBp"):
        mapped, reason, _ = account_csv_import_engine._map_csv_row(row)
    assert reason is None
    assert mapped["currency"] == "GBp"
    assert mapped["price_in_pence"] is True
    assert mapped["unit_price"] == pytest.approx(418.8)
    assert mapped["fee"] == pytest.approx(10.0)
    assert mapped["exchange_rate"] == pytest.approx(0.01)
    assert mapped["quantity"] == pytest.approx(5.0)

    gross_base = mapped["quantity"] * mapped["unit_price"] * mapped["exchange_rate"]
    fee_base = mapped["fee"] * mapped["exchange_rate"]
    assert gross_base == pytest.approx(5 * 4.188 * 1.0)
    assert fee_base == pytest.approx(0.10)


@pytest.mark.db
def test_map_dividend_overrides_to_pence_when_cache_disagrees_with_csv_currency():
    row = _row({
        "Title": "Greencoat UK", "Type": "DIVIDEND", "Timestamp": "27/05/2022", "Account Currency": "GBP",
        "Total Amount in Account Currency": "0.15", "Ticker": "UKW.L", "Instrument Currency": "GBP",
        "Dividend Eligible Quantity": "8", "Dividend Amount Per Share": "0.0193",
        "Dividend Net Distribution Amount": "0.15", "Dividend Withheld Tax Amount": "0.00",
    })
    with patch.object(account_csv_import_engine, "_cached_ticker_currency", return_value="GBp"):
        mapped, reason, _ = account_csv_import_engine._map_csv_row(row)
    assert reason is None
    assert mapped["currency"] == "GBp"
    assert mapped["price_in_pence"] is True
    assert mapped["unit_price"] == pytest.approx(1.93)
    assert mapped["exchange_rate"] == pytest.approx(0.01)
    gross_base = mapped["quantity"] * mapped["unit_price"] * mapped["exchange_rate"]
    assert gross_base == pytest.approx(8 * 0.0193 * 1.0)


@pytest.mark.db
def test_map_sell_uses_sell_type():
    row = _row({
        "Title": "Petrofac", "Type": "ORDER", "Timestamp": "19/04/2021", "Account Currency": "GBP",
        "Total Amount in Account Currency": "2.58", "Buy / Sell": "SELL", "Ticker": "PFC.L",
        "Price per Share in Account Currency": "1.29", "Quantity": "2", "Instrument Currency": "GBP",
        "Price per Share": "1.29",
    })
    mapped, reason, _ = account_csv_import_engine._map_csv_row(row)
    assert reason is None
    assert mapped["txn_type"] == "Sell"


@pytest.mark.db
def test_map_dividend_derives_rate_from_total_and_net_and_keeps_tax_native():
    """AAPL dividend from the sample file: exchange_rate = Total Amount in Account Currency / Dividend
    Net Distribution Amount, so cash_delta (qty*unit_price*fx - fee*fx) reproduces the broker's own
    reported GBP net amount, and Withheld Tax Amount is passed through unconverted (already USD)."""
    row = _row({
        "Title": "Apple", "Type": "DIVIDEND", "Timestamp": "11/02/2021", "Account Currency": "GBP",
        "Total Amount in Account Currency": "0.04", "Ticker": "AAPL", "Instrument Currency": "USD",
        "Dividend Eligible Quantity": "0.282854", "Dividend Amount Per Share": "0.205",
        "Dividend Net Distribution Amount": "0.05", "Dividend Withheld Tax Amount": "0.01",
    })
    mapped, reason, _ = account_csv_import_engine._map_csv_row(row)
    assert reason is None
    assert mapped["txn_type"] == "Dividend"
    assert mapped["exchange_rate"] == pytest.approx(0.04 / 0.05)
    assert mapped["fee"] == pytest.approx(0.01)
    assert mapped["quantity"] == pytest.approx(0.282854)
    assert mapped["unit_price"] == pytest.approx(0.205)


@pytest.mark.db
def test_map_gbp_dividend_exchange_rate_is_one():
    row = _row({
        "Title": "GSK.L", "Type": "DIVIDEND", "Timestamp": "13/04/2023", "Account Currency": "GBP",
        "Total Amount in Account Currency": "0.13", "Ticker": "GSK.L", "Instrument Currency": "GBP",
        "Dividend Eligible Quantity": "1", "Dividend Amount Per Share": "0.1375",
        "Dividend Net Distribution Amount": "0.1375", "Dividend Withheld Tax Amount": "0.00",
    })
    mapped, reason, _ = account_csv_import_engine._map_csv_row(row)
    assert reason is None
    assert mapped["exchange_rate"] == pytest.approx(1.0)


@pytest.mark.db
def test_map_top_up_and_interest():
    top_up = _row({"Title": "Top up", "Type": "TOP_UP", "Timestamp": "01/02/2021",
                    "Account Currency": "GBP", "Total Amount in Account Currency": "50.00"})
    mapped, reason, _ = account_csv_import_engine._map_csv_row(top_up)
    assert reason is None
    assert mapped["txn_type"] == "Cash"
    assert mapped["unit_price"] == pytest.approx(50.0)
    assert mapped["exchange_rate"] == pytest.approx(1.0)

    interest = _row({"Title": "Interest", "Type": "INTEREST_FROM_CASH", "Timestamp": "15/05/2024",
                      "Account Currency": "GBP", "Total Amount in Account Currency": "0.01"})
    mapped, reason, _ = account_csv_import_engine._map_csv_row(interest)
    assert reason is None
    assert mapped["txn_type"] == "Interest"


@pytest.mark.db
def test_map_internal_transfer_is_ignored_blank_row_and_unknown_type():
    transfer = _row({"Title": "Internal Transfer to ISA", "Type": "INTERNAL_TRANSFER", "Timestamp": "16/02/2026",
                      "Account Currency": "GBP"})
    mapped, reason, _ = account_csv_import_engine._map_csv_row(transfer)
    assert mapped is None and reason == "ignored"

    blank = _row({"Type": ""})
    mapped, reason, _ = account_csv_import_engine._map_csv_row(blank)
    assert mapped is None and reason == "blank_row"

    unknown = _row({"Title": "X", "Type": "WEIRD_TYPE", "Timestamp": "01/01/2025", "Account Currency": "GBP"})
    mapped, reason, _ = account_csv_import_engine._map_csv_row(unknown)
    assert mapped is None and reason == "unknown_type"


@pytest.mark.db
def test_map_dividend_with_blank_ticker_is_skipped():
    row = _row({"Title": "Apple", "Type": "DIVIDEND", "Timestamp": "13/05/2021", "Account Currency": "GBP",
                "Total Amount in Account Currency": "0.05", "Ticker": ""})
    mapped, reason, key = account_csv_import_engine._map_csv_row(row)
    assert mapped is None
    assert reason == "no_ticker"
    assert key == "(no ticker)"


@pytest.mark.db
def test_import_rejects_csv_missing_required_column():
    aid = create_account("MissingColAcc", "GBP")
    bad_csv = "Title,Type,Timestamp\nTop up,TOP_UP,01/02/2021\n"
    result = account_csv_import_engine.import_csv_activities(aid, bad_csv)
    assert "error" in result
    assert "missing required column" in result["error"].lower()


@pytest.mark.db
def test_import_end_to_end_with_duplicate_top_ups_and_a_trade():
    aid = create_account("CsvImportAcc", "GBP")
    csv_text = _csv(
        "Top up,TOP_UP,01/02/2021,GBP,50.00,,,,,,,,,,,,,,,,,,,,,",
        "Top up,TOP_UP,01/02/2021,GBP,50.00,,,,,,,,,,,,,,,,,,,,,",
        "Top up,TOP_UP,01/02/2021,GBP,50.00,,,,,,,,,,,,,,,,,,,,,",
        "FirstGroup,ORDER,01/02/2021,GBP,4.41,BUY,FGP.L,GB0003452173,0.731667,0.02,6,GBP,4.39,0.731667,,,,,,,,,,,,",
    )
    with patch.object(accounts_engine, "_ticker_known", return_value=True):
        result = account_csv_import_engine.import_csv_activities(aid, csv_text)

    assert result["imported"] == 4
    assert result["skipped"] == 0
    assert result["ignored"] == 0
    assert result["skipped_rows"] == []
    assert cash_balance(aid) == pytest.approx(150.0 - 4.41)


@pytest.mark.db
def test_import_reimport_same_file_is_idempotent():
    aid = create_account("ReimportAcc", "GBP")
    csv_text = _csv(
        "Top up,TOP_UP,01/02/2021,GBP,50.00,,,,,,,,,,,,,,,,,,,,,",
        "Top up,TOP_UP,01/02/2021,GBP,50.00,,,,,,,,,,,,,,,,,,,,,",
    )
    with patch.object(accounts_engine, "_ticker_known", return_value=True):
        first = account_csv_import_engine.import_csv_activities(aid, csv_text)
        second = account_csv_import_engine.import_csv_activities(aid, csv_text)

    assert first["imported"] == 2
    assert second["imported"] == 0
    assert second["skipped"] == 2
    assert cash_balance(aid) == pytest.approx(100.0)


@pytest.mark.db
def test_ticker_resolvable_retries_once_after_transient_lookup_failure():
    """Regression for a reported false-negative: a real, resolvable mutual fund ticker
    (0P0001RI3X.L) was skipped during import. `get_ticker_info` swallows every exception
    including a transient HTTP 429, so a one-off network blip looks identical to a genuinely
    bad ticker without a retry."""
    with patch.object(accounts_engine, "_ticker_known", return_value=False), \
         patch.object(account_csv_import_engine.yahoo_engine, "get_ticker_info", side_effect=[None, {"longName": "HL Fund"}]) as mock_info:
        assert account_csv_import_engine._ticker_resolvable("0P0001RI3X.L") is True
    assert mock_info.call_count == 2


@pytest.mark.db
def test_ticker_resolvable_returns_false_after_two_consecutive_failures():
    with patch.object(accounts_engine, "_ticker_known", return_value=False), \
         patch.object(account_csv_import_engine.yahoo_engine, "get_ticker_info", return_value=None) as mock_info:
        assert account_csv_import_engine._ticker_resolvable("ZZZNOPE") is False
    assert mock_info.call_count == 2


@pytest.mark.db
def test_import_recovers_ticker_after_one_transient_lookup_failure():
    aid = create_account("TransientFailAcc", "GBP")
    csv_text = _csv(
        "HL Fund,ORDER,01/02/2021,GBP,10.00,BUY,0P0001RI3X.L,GB00B4NXY349,5.00,0.00,2,GBP,10.00,5.00,,,,,,,,,,,,",
    )
    with patch.object(accounts_engine, "_ticker_known", return_value=False), \
         patch.object(account_csv_import_engine.yahoo_engine, "get_ticker_info", side_effect=[None, {"longName": "HL Fund"}]):
        result = account_csv_import_engine.import_csv_activities(aid, csv_text)

    assert result["imported"] == 1
    assert result["skipped"] == 0
    assert result["skipped_rows"] == []


@pytest.mark.db
def test_import_skips_and_reports_unresolved_ticker_with_date():
    aid = create_account("UnresolvedTickerAcc", "GBP")
    csv_text = _csv(
        "Delisted Co,ORDER,01/02/2021,GBP,10.00,BUY,ZZZNOPE,XX0000000000,5.00,0.00,2,GBP,10.00,5.00,,,,,,,,,,,,",
    )
    with patch.object(accounts_engine, "_ticker_known", return_value=False), \
         patch.object(account_csv_import_engine.yahoo_engine, "get_ticker_info", return_value=None):
        result = account_csv_import_engine.import_csv_activities(aid, csv_text)

    assert result["imported"] == 0
    assert result["skipped"] == 1
    assert result["skipped_rows"] == [{
        "date": "2021-02-01", "ticker": "ZZZNOPE",
        "reason": "ticker not found (possibly delisted or mistyped)",
    }]


@pytest.mark.db
def test_map_unparseable_timestamp_is_skipped_not_crashed():
    """A truncated/malformed row (e.g. a hand-edited export) must be skipped, not raise and abort
    the whole import — `Timestamp` is a required column but a single row's value can still be
    missing/garbled without the rest of the file being lost."""
    row = _row({"Title": "X", "Type": "ORDER", "Timestamp": "not-a-date", "Account Currency": "GBP"})
    mapped, reason, _ = account_csv_import_engine._map_csv_row(row)
    assert mapped is None
    assert reason == "bad_date"


@pytest.mark.db
def test_map_order_with_a_markup_instrument_currency_is_skipped():
    """`Instrument Currency` is stored verbatim as the transaction currency and rendered by the
    Show Transactions table, so a non-code value must be refused at the boundary."""
    row = _row({
        "Title": "Apple", "Type": "ORDER", "Timestamp": "01/02/2021", "Account Currency": "GBP",
        "Buy / Sell": "BUY", "Ticker": "aapl", "Quantity": "1", "Price per Share": "10",
        "Price per Share in Account Currency": "10", "Instrument Currency": "<img src=x onerror=alert(1)>",
    })
    mapped, reason, shown_ticker = account_csv_import_engine._map_csv_row(row)
    assert mapped is None
    assert reason == "bad_currency"
    assert shown_ticker == "AAPL"


@pytest.mark.db
def test_map_cash_row_with_a_markup_account_currency_is_skipped(monkeypatch):
    monkeypatch.setattr(account_csv_import_engine, "fx_rate_on_date", lambda currency, date: 1.0)
    row = _row({"Title": "Top up", "Type": "TOP_UP", "Timestamp": "01/02/2021",
                "Account Currency": "<b>", "Total Amount in Account Currency": "50.00"})
    mapped, reason, _ = account_csv_import_engine._map_csv_row(row)
    assert mapped is None
    assert reason == "bad_currency"


@pytest.mark.db
def test_import_skips_a_bad_currency_row_and_stores_nothing_for_it():
    aid = create_account("BadCurrencyImportAcc", "GBP")
    csv_text = _csv(
        "Apple,ORDER,01/02/2021,GBP,10.00,BUY,AAPL,US0378331005,5.00,0.00,2,<script>alert(1)</script>,10.00,5.00,,,,,,,,,,,,",
    )
    with patch.object(account_csv_import_engine, "_ticker_resolvable") as resolvable:
        result = account_csv_import_engine.import_csv_activities(aid, csv_text)

    resolvable.assert_not_called()
    assert result["imported"] == 0
    assert result["skipped_rows"] == [{
        "date": "01/02/2021", "ticker": "AAPL", "reason": "currency is not a 3-letter code",
    }]
    from db.database import get_transactions
    assert get_transactions(aid) == []


@pytest.mark.db
def test_import_counts_internal_transfer_as_ignored():
    aid = create_account("IgnoredTransferAcc", "GBP")
    csv_text = _csv(
        "Internal Transfer to ISA,INTERNAL_TRANSFER,16/02/2026,GBP,94.39,,,,,,,,,,,,,,,,,,,,,",
    )
    result = account_csv_import_engine.import_csv_activities(aid, csv_text)
    assert result == {"imported": 0, "skipped": 0, "ignored": 1, "skipped_rows": [], "adjusted_rows": [], "warnings": []}


@pytest.mark.db
def test_map_cash_row_without_an_exchange_rate_is_skipped(monkeypatch):
    monkeypatch.setattr(account_csv_import_engine, "fx_rate_on_date", lambda currency, date: None)
    top_up = _row({"Title": "Top up", "Type": "TOP_UP", "Timestamp": "01/02/2021",
                    "Account Currency": "USD", "Total Amount in Account Currency": "50.00"})
    mapped, reason, _ = account_csv_import_engine._map_csv_row(top_up)
    assert mapped is None and reason == "no_fx_rate"


_ORDER_FIELDS = {
    "Title": "Apple", "Type": "ORDER", "Timestamp": "01/02/2021", "Account Currency": "GBP",
    "Total Amount in Account Currency": "10.00", "Buy / Sell": "BUY", "Ticker": "AAPL",
    "Price per Share in Account Currency": "5.00", "Stamp Duty": "0", "Quantity": "2",
    "Instrument Currency": "GBP", "Price per Share": "5.00",
}


@pytest.mark.db
@pytest.mark.parametrize("field", ["Quantity", "Price per Share"])
@pytest.mark.parametrize("value", ["inf", "-Infinity", "nan"])
def test_csv_float_non_finite_cell_raises(field, value):
    with pytest.raises(account_csv_import_engine._NonFiniteNumber):
        account_csv_import_engine._map_csv_row(_row({**_ORDER_FIELDS, field: value}))


@pytest.mark.db
def test_map_overflowing_derived_exchange_rate_is_skipped():
    row = _row({**_ORDER_FIELDS, "Price per Share in Account Currency": "1e308", "Price per Share": "1e-308"})
    mapped, reason, ticker = account_csv_import_engine._map_csv_row(row)
    assert mapped is None
    assert reason == "bad_number"
    assert ticker == "AAPL"


@pytest.mark.db
def test_import_skips_a_non_finite_row_and_stores_nothing_for_it():
    aid = create_account("NonFiniteImportAcc", "GBP")
    csv_text = _csv(
        "Apple,ORDER,01/02/2021,GBP,10.00,BUY,AAPL,US0378331005,5.00,0.00,Infinity,GBP,10.00,5.00,,,,,,,,,,,,",
    )
    with patch.object(account_csv_import_engine, "_ticker_resolvable") as resolvable:
        result = account_csv_import_engine.import_csv_activities(aid, csv_text)

    resolvable.assert_not_called()
    assert result["imported"] == 0
    assert result["skipped_rows"] == [{
        "date": "01/02/2021", "ticker": "AAPL", "reason": "a number in the row is not finite",
    }]
    from db.database import get_transactions
    assert get_transactions(aid) == []


@pytest.mark.db
def test_import_rejects_a_csv_over_the_row_cap(monkeypatch):
    monkeypatch.setattr(account_csv_import_engine, "CSV_IMPORT_MAX_ROWS", 2)
    aid = create_account("RowCapImportAcc", "GBP")
    csv_text = _csv(*["Top up,TOP_UP,01/02/2021,GBP,10.00,,,,,,,,,,,,,,,,,,,,,"] * 3)
    result = account_csv_import_engine.import_csv_activities(aid, csv_text)
    assert result == {"error": "CSV has more than 2 rows."}
    from db.database import get_transactions
    assert get_transactions(aid) == []


@pytest.mark.db
def test_import_rejects_a_csv_over_the_unique_ticker_cap(monkeypatch):
    monkeypatch.setattr(account_csv_import_engine, "CSV_IMPORT_MAX_TICKERS", 2)
    aid = create_account("TickerCapImportAcc", "GBP")
    rows = [
        f"{t},ORDER,01/02/2021,GBP,10.00,BUY,{t},,5.00,0.00,2,GBP,10.00,5.00,,,,,,,,,,,,"
        for t in ("AAA", "BBB", "CCC")
    ]
    with patch.object(account_csv_import_engine, "_ticker_resolvable") as resolvable:
        result = account_csv_import_engine.import_csv_activities(aid, _csv(*rows))
    resolvable.assert_not_called()
    assert result == {"error": "CSV has more than 2 different tickers."}


@pytest.mark.db
def test_map_cash_row_with_a_non_finite_amount_raises():
    row = _row({
        "Title": "Top up", "Type": "TOP_UP", "Timestamp": "01/02/2021", "Account Currency": "GBP",
        "Total Amount in Account Currency": "Infinity",
    })
    with pytest.raises(account_csv_import_engine._NonFiniteNumber):
        account_csv_import_engine._map_csv_row(row)


@pytest.mark.db
def test_map_row_with_an_unsafe_ticker_is_skipped_before_any_lookup():
    row = _row({"Title": "Evil", "Type": "ORDER", "Timestamp": "01/02/2021", "Account Currency": "GBP",
                "Total Amount in Account Currency": "4.41", "Buy / Sell": "BUY", "Ticker": "../../etc/Z",
                "Price per Share in Account Currency": "1", "Quantity": "1",
                "Instrument Currency": "GBP", "Price per Share": "1"})
    mapped, reason, key = account_csv_import_engine._map_csv_row(row)
    assert mapped is None
    assert reason == "bad_ticker"
    assert key == "../../ETC/Z"


@pytest.mark.db
def test_import_skips_an_unsafe_ticker_row_and_stores_nothing_for_it():
    aid = create_account("BadTickerImportAcc", "GBP")
    csv_text = _csv(
        "Evil,ORDER,01/02/2021,GBP,10.00,BUY,../X,GB0000000000,5.00,0.00,2,GBP,10.00,5.00,,,,,,,,,,,,",
    )
    with patch.object(account_csv_import_engine, "_ticker_resolvable") as resolvable:
        result = account_csv_import_engine.import_csv_activities(aid, csv_text)

    resolvable.assert_not_called()
    assert result["imported"] == 0
    assert result["skipped_rows"] == [{
        "date": "01/02/2021", "ticker": "../X", "reason": "ticker is not a valid ticker symbol",
    }]
    from db.database import get_transactions
    assert get_transactions(aid) == []


def _order(ticker, isin, venue, ts="15/03/2026", title="Acme", side="BUY", total="10.00", qty="2", order_id=""):
    return _row({
        "Title": title, "Type": "ORDER", "Timestamp": ts, "Account Currency": "GBP",
        "Total Amount in Account Currency": total, "Buy / Sell": side, "Ticker": ticker, "ISIN": isin,
        "Price per Share in Account Currency": "5.00", "Quantity": qty, "Instrument Currency": "GBP",
        "Price per Share": "5.00", "Venue": venue,
    } | ({"Order ID": order_id} if order_id else {}))


@pytest.mark.db
def test_csv_date_accepts_iso_utc_timestamp_as_the_local_uk_day():
    """A 23:59:59Z Freetrade stamp in British Summer Time belongs to the next UK calendar day; the old DD/MM/YYYY form still parses."""
    assert account_csv_import_engine._csv_date("2026-07-27T23:59:59.999Z") == "2026-07-28"
    assert account_csv_import_engine._csv_date("2026-01-27T23:59:59.999Z") == "2026-01-27"
    assert account_csv_import_engine._csv_date("05/03/2026") == "2026-03-05"


@pytest.mark.db
def test_map_direct_debit_is_cash_and_statement_is_ignored():
    """DIRECT_DEBIT_ALLOCATED books a Cash deposit; MONTHLY_STATEMENT rows are expected noise and ignored."""
    dd = _row({"Title": "Direct Debit", "Type": "DIRECT_DEBIT_ALLOCATED", "Timestamp": "2026-07-27T23:59:59.999Z",
               "Account Currency": "GBP", "Total Amount in Account Currency": "100.00"})
    mapped, reason, _ = account_csv_import_engine._map_csv_row(dd)
    assert reason is None
    assert mapped["txn_type"] == "Cash"
    assert mapped["txn_date"] == "2026-07-28"
    statement = _row({"Title": "Statement", "Type": "MONTHLY_STATEMENT", "Timestamp": "01/08/2026", "Account Currency": "GBP"})
    mapped, reason, _ = account_csv_import_engine._map_csv_row(statement)
    assert mapped is None and reason == "ignored"


@pytest.mark.db
def test_map_tbill_order_carries_face_value_maturity_and_price():
    """A 'UK T-Bill DD/MM/YY' order maps to face value (Quantity), maturity (title) and price (total paid); a sale is skipped."""
    buy = _row({"Title": "UK T-Bill 15/09/26", "Type": "ORDER", "Timestamp": "2026-03-16T10:00:00.000Z",
                "Account Currency": "GBP", "Total Amount in Account Currency": "980.50", "Buy / Sell": "BUY",
                "Quantity": "1000"})
    mapped, reason, _ = account_csv_import_engine._map_csv_row(buy)
    assert reason is None
    assert mapped["tbill_face_value"] == pytest.approx(1000.0)
    assert mapped["tbill_maturity_date"] == "2026-09-15"
    assert mapped["unit_price"] == pytest.approx(980.5)
    assert mapped["txn_date"] == "2026-03-16"
    mapped, reason, _ = account_csv_import_engine._map_csv_row(dict(buy, **{"Buy / Sell": "SELL"}))
    assert mapped is None and reason == "tbill_sell"


@pytest.mark.db
def test_import_books_a_tbill_buy_and_reimport_skips_it():
    """Initial Setup books a T-Bill through buy_treasury_bill (TBILL-<id> ticker plus a treasury_bills row) and a second import skips it via the import link."""
    from db.account_store import get_import_links, get_transactions
    aid = create_account("CsvTbillAcc", "GBP", initial_cash=0.0)
    csv_text = _csv(
        "Top up,TOP_UP,2026-03-01T09:00:00.000Z,GBP,2000.00,,,,,,,,,,,,,,,,,,,,,",
        "UK T-Bill 15/09/26,ORDER,2026-03-16T10:00:00.000Z,GBP,980.50,BUY,,,,,1000,,,,,,,,,,,,,,,",
    )
    first = account_csv_import_engine.import_csv_activities(aid, csv_text)
    assert first["imported"] == 2
    bills = [t for t in get_transactions(aid) if (t["ticker"] or "").startswith("TBILL-")]
    assert len(bills) == 1 and bills[0]["txn_type"] == "Buy"
    from db.account_store import get_treasury_bill_by_ticker
    bill = get_treasury_bill_by_ticker(bills[0]["ticker"])
    assert bill["maturity_date"] == "2026-09-15"
    assert len(get_import_links(aid)) == 2

    second = account_csv_import_engine.import_csv_activities(aid, csv_text)
    assert second["imported"] == 0
    assert second["skipped"] == 2
    assert len([t for t in get_transactions(aid) if (t["ticker"] or "").startswith("TBILL-")]) == 1


@pytest.mark.db
def test_ticker_resolver_lse_venue_gets_l_suffix_and_other_venue_stays_bare():
    """An order on the London Stock Exchange or AQST resolves to TICKER.L; another venue keeps the bare symbol; a dotted symbol is kept."""
    rows = [_order("LLOY", "GB0008706128", "London Stock Exchange"), _order("AAPL", "US0378331005", "NASDAQ")]
    resolver = account_csv_import_engine.TickerResolver(rows)
    assert resolver.resolve("LLOY", "GB0008706128", "London Stock Exchange") == "LLOY.L"
    assert resolver.resolve("XYZ", "GB0000000001", "AQST") == "XYZ.L"
    assert resolver.resolve("AAPL", "US0378331005", "NASDAQ") == "AAPL"
    assert resolver.resolve("BRK.B", "US0846707026", "NYSE") == "BRK.B"


@pytest.mark.db
def test_ticker_resolver_uses_the_venue_of_a_same_isin_order_row_for_dividends():
    """A dividend row has no venue, so the venue of an ORDER row with the same ISIN in the file decides the .L suffix."""
    rows = [_order("LLOY", "GB0008706128", "London Stock Exchange")]
    resolver = account_csv_import_engine.TickerResolver(rows)
    assert resolver.resolve("LLOY", "GB0008706128", "") == "LLOY.L"


@pytest.mark.db
def test_ticker_resolver_known_l_listing_for_non_us_isin_without_venue():
    """With no venue anywhere, a non-US ISIN resolves to .L only when that listing is known; a US ISIN stays bare."""
    resolver = account_csv_import_engine.TickerResolver([])
    with patch.object(accounts_engine, "_ticker_known", return_value=True):
        assert resolver.resolve("GSK", "GB00BN7SWP63", "") == "GSK.L"
        assert resolver.resolve("MSFT", "US5949181045", "") == "MSFT"
    with patch.object(accounts_engine, "_ticker_known", return_value=False):
        assert resolver.resolve("GSK", "GB00BN7SWP63", "") == "GSK"


@pytest.mark.db
def test_ticker_resolver_ledger_isin_wins_over_the_exported_symbol():
    """A renamed listing (PHNX -> SDLF) keeps the ticker the ledger already holds for that ISIN."""
    from db.account_store import add_transaction
    aid = create_account("CsvIsinRenameAcc", "GBP", initial_cash=0.0)
    add_transaction(aid, "Buy", "2025-01-10", ticker="SDLF.L", isin="GB00BGXQNP29", currency="GBp",
                    quantity=1, unit_price=500.0, exchange_rate=0.01)
    resolver = account_csv_import_engine.TickerResolver([_order("PHNX", "GB00BGXQNP29", "London Stock Exchange")])
    assert resolver.resolve("PHNX", "GB00BGXQNP29", "London Stock Exchange") == "SDLF.L"


@pytest.mark.db
def test_csv_source_ref_uses_order_id_else_a_stable_hash_per_occurrence():
    """The identity of a row is Freetrade's Order ID when present; otherwise a hash that differs per occurrence and is stable across calls."""
    with_id = _row({"Order ID": "ABC123", "Type": "ORDER"})
    assert account_csv_import_engine.csv_source_ref(with_id, 1) == "ft:order:ABC123"
    plain = _row({"Type": "TOP_UP", "Timestamp": "01/02/2021", "Total Amount in Account Currency": "50"})
    first = account_csv_import_engine.csv_source_ref(plain, 1)
    assert first.startswith("ft:") and first == account_csv_import_engine.csv_source_ref(plain, 1)
    assert first != account_csv_import_engine.csv_source_ref(plain, 2)


def _mapped(ticker, date, price, qty, txn_type="Buy"):
    return {"txn_type": txn_type, "ticker": ticker, "txn_date": date, "unit_price": price, "quantity": qty}


def _us_order(date, side, qty, price, total, ticker="AMZN", isin="US0231351067"):
    return {
        "Title": "Amazon", "Type": "ORDER", "Timestamp": date, "Account Currency": "GBP",
        "Total Amount in Account Currency": total, "Buy / Sell": side, "Ticker": ticker, "ISIN": isin,
        "Price per Share in Account Currency": str(float(price) * 0.75), "Quantity": qty,
        "Instrument Currency": "USD", "Price per Share": price,
    }


def _csv_of(*rows: dict) -> str:
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=_HEADER.strip().split(","))
    writer.writeheader()
    for r in rows:
        writer.writerow(r)
    return out.getvalue()


def _split_ready():
    return (
        patch.object(account_csv_import_engine, "_ticker_resolvable", return_value=True),
        patch.object(accounts_engine, "_ticker_known", return_value=True),
    )


@pytest.mark.db
def test_import_restates_a_pre_split_buy_and_snaps_the_later_sell_dust(split_market):
    """A Buy exported in units from before a 20:1 split is booked in today's units with cost kept, and a later Sell of the whole position that misses the held quantity by factor-scaled dust is snapped without a warning."""
    split_market.splits["AMZN"] = {"2022-06-06": 20.0}
    split_market.closes["AMZN"] = {"2021-02-03": 165.6, "2022-06-17": 110.0}
    aid = create_account("SplitRestateAmznAcc", "GBP")
    csv_text = _csv_of(
        _us_order("03/02/2021", "BUY", "0.019944", "3399", "50.84"),
        _us_order("20/06/2022", "SELL", "0.398882", "120", "35.89"),
    )
    ready = _split_ready()
    with ready[0], ready[1]:
        result = account_csv_import_engine.import_csv_activities(aid, csv_text)

    assert result["imported"] == 2
    assert result["warnings"] == []
    reasons = [r["reason"] for r in result["adjusted_rows"]]
    assert reasons[0] == "restated in post-split units (AMZN 20:1 split, 2022-06-06)"
    assert reasons[1] == "Sell quantity set to the held quantity (rounding dust)"
    buy, sell = [t for t in get_transactions(aid) if t["ticker"] == "AMZN"]
    assert buy["quantity"] == pytest.approx(0.39888)
    assert buy["unit_price"] == pytest.approx(169.95)
    assert buy["quantity"] * buy["unit_price"] == pytest.approx(0.019944 * 3399)
    assert buy["notes"] == "Restated in post-split units (AMZN 20:1 split, 2022-06-06): CSV had 0.019944 @ 3399"
    assert sell["quantity"] == pytest.approx(0.39888)
    assert sell["quantity"] * sell["unit_price"] == pytest.approx(0.398882 * 120)
    assert "was 0.398882 @ 120" in sell["notes"]


def test_restate_leaves_a_buy_already_in_post_split_units(split_market):
    split_market.splits["SPCE"] = {"2024-06-17": 0.05}
    split_market.closes["SPCE"] = {"2024-01-10": 10.0}
    restater = account_csv_import_engine.SplitRestater()
    mapped = _mapped("SPCE", "2024-01-10", 10.2, 5.0)
    restater.restate(mapped)
    assert (mapped["quantity"], mapped["unit_price"]) == (5.0, 10.2)
    assert "notes" not in mapped
    assert restater.adjusted_rows == [] and restater.warnings == [] and restater.factors == {}


def test_restate_a_reverse_split_names_the_ratio_as_one_to_n(split_market):
    split_market.splits["SPCE"] = {"2024-06-17": 0.05}
    split_market.closes["SPCE"] = {"2024-01-10": 10.0}
    restater = account_csv_import_engine.SplitRestater()
    mapped = _mapped("SPCE", "2024-01-10", 0.51, 100.0)
    restater.restate(mapped)
    assert mapped["quantity"] == pytest.approx(5.0)
    assert mapped["unit_price"] == pytest.approx(10.2)
    assert mapped["notes"] == "Restated in post-split units (SPCE 1:20 split, 2024-06-17): CSV had 100 @ 0.51"
    assert restater.factors == {"SPCE": 1.0}


def test_restate_ignores_a_trade_on_the_split_date(split_market):
    split_market.splits["AMZN"] = {"2022-06-06": 20.0}
    split_market.closes["AMZN"] = {"2022-06-06": 110.0}
    restater = account_csv_import_engine.SplitRestater()
    mapped = _mapped("AMZN", "2022-06-06", 2200.0, 1.0)
    restater.restate(mapped)
    assert (mapped["quantity"], mapped["unit_price"]) == (1.0, 2200.0)
    assert restater.adjusted_rows == [] and restater.warnings == []


def test_restate_picks_the_run_of_later_splits_the_price_matches(split_market):
    split_market.splits["ZZMULTI"] = {"2020-01-01": 2.0, "2022-01-01": 3.0}
    split_market.closes["ZZMULTI"] = {"2019-06-03": 10.0}
    restater = account_csv_import_engine.SplitRestater()
    both = _mapped("ZZMULTI", "2019-06-03", 61.0, 1.0)
    restater.restate(both)
    assert both["quantity"] == pytest.approx(6.0)
    assert "ZZMULTI 2:1 split, 2020-01-01; ZZMULTI 3:1 split, 2022-01-01" in both["notes"]
    later_only = _mapped("ZZMULTI", "2019-06-03", 29.0, 1.0)
    restater.restate(later_only)
    assert later_only["quantity"] == pytest.approx(3.0)
    assert "2020-01-01" not in later_only["notes"] and "3:1 split, 2022-01-01" in later_only["notes"]
    assert restater.factors == {"ZZMULTI": pytest.approx(6.0)}


def test_restate_warns_and_leaves_a_price_matching_neither_scale(split_market):
    split_market.splits["AMZN"] = {"2022-06-06": 20.0}
    split_market.closes["AMZN"] = {"2021-02-03": 100.0}
    restater = account_csv_import_engine.SplitRestater()
    mapped = _mapped("AMZN", "2021-02-03", 1000.0, 1.0)
    restater.restate(mapped)
    assert (mapped["quantity"], mapped["unit_price"]) == (1.0, 1000.0)
    assert "notes" not in mapped
    assert len(restater.warnings) == 1
    assert restater.warnings[0]["ticker"] == "AMZN" and "matches neither" in restater.warnings[0]["reason"]


def test_restate_warns_once_per_ticker_when_yahoo_has_no_split_history(split_market):
    split_market.unavailable.add("AMZN")
    restater = account_csv_import_engine.SplitRestater()
    for _ in range(2):
        restater.restate(_mapped("AMZN", "2021-02-03", 3399.0, 1.0))
    assert len(restater.warnings) == 1
    assert restater.warnings[0]["reason"].startswith("split history unavailable")
    assert split_market.actions_calls == ["AMZN"]


def test_restate_warns_when_no_close_lies_near_the_trade_date(split_market):
    split_market.splits["AMZN"] = {"2022-06-06": 20.0}
    split_market.closes["AMZN"] = {"2021-01-01": 165.6}
    restater = account_csv_import_engine.SplitRestater()
    mapped = _mapped("AMZN", "2021-02-03", 3399.0, 1.0)
    restater.restate(mapped)
    assert mapped["quantity"] == 1.0
    assert [w["reason"] for w in restater.warnings] == ["split after this trade; no Yahoo close for the trade date to check its units"]


def test_restate_skips_dividends_and_trades_without_a_later_split(split_market):
    split_market.splits["AMZN"] = {"2022-06-06": 20.0}
    restater = account_csv_import_engine.SplitRestater()
    after = _mapped("AMZN", "2023-01-03", 100.0, 1.0)
    restater.restate(after)
    restater.restate({"txn_type": "Dividend", "ticker": "AMZN", "txn_date": "2021-01-03", "unit_price": 1.0, "quantity": 1.0})
    assert after["quantity"] == 1.0 and restater.warnings == []


def _held_account(name, held=10.0, ticker="ZZSETTLE.L"):
    aid = create_account(name, "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker=ticker, currency="GBP", quantity=held, unit_price=5.0, exchange_rate=1.0)
    return aid


def _sell(aid, qty, ticker="ZZSETTLE.L"):
    return add_transaction(aid, "Sell", "2026-02-05", ticker=ticker, currency="GBP", quantity=qty, unit_price=5.0, exchange_rate=1.0)


def _row_of(aid, txn_id):
    return next(t for t in get_transactions(aid) if t["id"] == txn_id)


@pytest.mark.parametrize("qty", [10.000001, 10 - 9.5e-7], ids=["excess", "remainder"])
def test_settle_snaps_a_booked_sell_that_misses_the_held_quantity_by_dust(qty):
    aid = _held_account(f"SettleDust{qty}Acc")
    sell_id = _sell(aid, qty)
    adjusted, warnings = account_csv_import_engine.settle_booked_sells(aid, {sell_id}, {})
    assert warnings == [] and len(adjusted) == 1
    row = _row_of(aid, sell_id)
    assert row["quantity"] == pytest.approx(10.0)
    assert row["quantity"] * row["unit_price"] == pytest.approx(qty * 5.0)
    assert f"was {qty:.10g} @ 5" in row["notes"]


def test_settle_warns_about_a_booked_sell_exceeding_the_held_quantity_and_keeps_the_row():
    aid = _held_account("SettleOversellAcc")
    sell_id = _sell(aid, 10.01)
    adjusted, warnings = account_csv_import_engine.settle_booked_sells(aid, {sell_id}, {})
    assert adjusted == []
    assert len(warnings) == 1 and warnings[0]["ticker"] == "ZZSETTLE.L" and "exceeds the 10 held" in warnings[0]["reason"]
    assert _row_of(aid, sell_id)["quantity"] == pytest.approx(10.01)


def test_settle_ignores_a_sell_not_booked_by_this_import():
    aid = _held_account("SettleForeignAcc")
    sell_id = _sell(aid, 10.000001)
    assert account_csv_import_engine.settle_booked_sells(aid, set(), {}) == ([], [])
    assert _row_of(aid, sell_id)["quantity"] == pytest.approx(10.000001)


def test_settle_scales_the_dust_tolerance_by_the_split_factor():
    aid = _held_account("SettleFactorAcc")
    sell_id = _sell(aid, 10.000015)
    assert account_csv_import_engine.settle_booked_sells(aid, {sell_id}, {})[1] != []
    adjusted, warnings = account_csv_import_engine.settle_booked_sells(aid, {sell_id}, {"ZZSETTLE.L": 20.0})
    assert warnings == [] and len(adjusted) == 1
