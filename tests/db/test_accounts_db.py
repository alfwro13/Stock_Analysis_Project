import pytest

from db.database import (
    create_account,
    get_account,
    get_accounts,
    update_account,
    soft_delete_account,
    add_transaction,
    get_transaction,
    get_transactions,
    update_transaction,
    delete_transaction,
    upsert_value_snapshot,
    get_value_history,
    upsert_performance_cache,
    get_performance_cache,
    get_all_account_tickers,
    get_benchmark_tickers,
    replace_benchmark_tickers,
)

pytestmark = pytest.mark.restore_tables("watchlist_target_changes", "account_benchmark_tickers", "account_performance_cache", "account_transactions", "account_value_history")


@pytest.mark.db
def test_create_and_get_account_roundtrip():
    aid = create_account("Roundtrip ISA", "GBP", initial_cash=1500.0, note="hello")
    acc = get_account(aid)
    assert acc["name"] == "Roundtrip ISA"
    assert acc["currency"] == "GBP"
    assert acc["initial_cash"] == 1500.0
    assert acc["note"] == "hello"
    assert acc["deleted_at"] is None


@pytest.mark.db
def test_create_account_with_opened_date_roundtrip():
    aid = create_account("HistoricalAcc", "GBP", opened_date="2020-03-15")
    assert get_account(aid)["opened_date"] == "2020-03-15"


@pytest.mark.db
def test_create_account_without_opened_date_defaults_to_none():
    aid = create_account("NoOpenedDateAcc", "GBP")
    assert get_account(aid)["opened_date"] is None


@pytest.mark.db
def test_update_account_opened_date():
    aid = create_account("UpdateOpenedDateAcc", "GBP")
    assert update_account(aid, opened_date="2019-01-01") is True
    assert get_account(aid)["opened_date"] == "2019-01-01"


@pytest.mark.db
def test_create_account_defaults_account_type_to_trading():
    aid = create_account("DefaultTypeAcc", "GBP")
    assert get_account(aid)["account_type"] == "Trading"


@pytest.mark.db
def test_create_account_with_explicit_account_type_roundtrip():
    aid = create_account("HouseAcc", "GBP", account_type="House")
    assert get_account(aid)["account_type"] == "House"


@pytest.mark.db
def test_update_account_type():
    aid = create_account("RetypeAcc", "GBP")
    assert update_account(aid, account_type="Pension") is True
    assert get_account(aid)["account_type"] == "Pension"


@pytest.mark.db
def test_update_account_rejects_unknown_columns():
    aid = create_account("Guard", "GBP")
    assert update_account(aid, name="Renamed") is True
    assert get_account(aid)["name"] == "Renamed"
    assert update_account(aid, deleted_at="2020-01-01") is False     # not an allowed column
    assert update_account(aid, bogus=1) is False


@pytest.mark.db
def test_soft_delete_excludes_account_from_list():
    aid = create_account("ToDelete", "GBP")
    assert any(a["id"] == aid for a in get_accounts())
    assert soft_delete_account(aid) is True
    assert all(a["id"] != aid for a in get_accounts())
    assert get_account(aid) is None
    assert any(a["id"] == aid for a in get_accounts(include_deleted=True))


@pytest.mark.db
def test_transaction_add_update_delete_roundtrip():
    aid = create_account("TxnAcc", "GBP")
    tid = add_transaction(aid, "Buy", "2026-01-05", ticker="ZDBT", currency="GBP",
                          quantity=3, unit_price=100, fee=1.0, exchange_rate=1.0)
    txn = get_transaction(tid)
    assert txn["txn_type"] == "Buy"
    assert txn["quantity"] == 3
    assert txn["update_cash"] == 1

    assert update_transaction(tid, unit_price=120, notes="adjusted") is True
    assert get_transaction(tid)["unit_price"] == 120
    assert update_transaction(tid, account_id=999) is False           # not an allowed column

    assert len(get_transactions(aid)) == 1
    assert delete_transaction(tid) is True
    assert get_transaction(tid) is None
    assert get_transactions(aid) == []


@pytest.mark.db
def test_add_transaction_refuses_a_malformed_date_or_currency():
    """Every transaction writer funnels through add_transaction(), so a date or currency that is
    not storable must stop here (Transfer, Auto Top-up, Pension and Treasury Bill paths included)."""
    aid = create_account("RefuseBadTxnAcc", "GBP")
    for bad in (
        {"txn_date": "<img src=x onerror=alert(1)>"},
        {"txn_date": "2026-02-30"},
        {"txn_date": "05/01/2026"},
        {"txn_date": "2026-01-05", "currency": "<b>"},
        {"txn_date": "2026-01-05", "currency": "GBP", "fee_currency": "GBPX"},
    ):
        assert add_transaction(aid, "Cash", unit_price=10, **bad) is None, bad
    assert get_transactions(aid) == []

    assert add_transaction(aid, "Cash", "2026-01-05", currency="GBp", fee_currency="USD", unit_price=10) is not None
    assert add_transaction(aid, "Cash", "2026-01-05", unit_price=10) is not None


@pytest.mark.db
def test_update_transaction_refuses_a_malformed_date_or_currency():
    aid = create_account("RefuseBadUpdateAcc", "GBP")
    tid = add_transaction(aid, "Cash", "2026-01-05", currency="GBP", unit_price=10)
    for bad in ({"txn_date": "<script>"}, {"currency": "<b>"}, {"fee_currency": "12"}):
        assert update_transaction(tid, **bad) is False, bad
    txn = get_transaction(tid)
    assert txn["txn_date"] == "2026-01-05"
    assert txn["currency"] == "GBP"
    assert update_transaction(tid, txn_date="2026-02-01", currency="GBp") is True
    assert update_transaction(tid, notes="<b>notes are free text</b>") is True


@pytest.mark.db
def test_transaction_isin_roundtrip():
    aid = create_account("IsinAcc", "GBP")
    tid = add_transaction(aid, "Buy", "2026-01-05", ticker="ZISIN", isin="GB0003452173",
                          currency="GBP", quantity=1, unit_price=10)
    assert get_transaction(tid)["isin"] == "GB0003452173"

    assert update_transaction(tid, isin="GB00B15FWH70") is True
    assert get_transaction(tid)["isin"] == "GB00B15FWH70"


@pytest.mark.db
def test_transaction_isin_defaults_to_none():
    aid = create_account("NoIsinAcc", "GBP")
    tid = add_transaction(aid, "Cash", "2026-01-05", unit_price=50)
    assert get_transaction(tid)["isin"] is None


@pytest.mark.db
def test_value_snapshot_upsert_is_idempotent():
    aid = create_account("SnapAcc", "GBP")
    upsert_value_snapshot(aid, "2026-01-05", 3000.0, 1000.0, 2000.0)
    upsert_value_snapshot(aid, "2026-01-05", 3500.0, 1200.0, 2300.0)   # same date → updated, not duplicated
    history = get_value_history(aid)
    assert len(history) == 1
    assert history[0]["total_value"] == 3500.0
    assert history[0]["equity_value"] == 2300.0


@pytest.mark.db
def test_performance_cache_upsert_and_get_roundtrip():
    aid = create_account("PerfCacheAcc", "GBP")
    upsert_performance_cache(
        aid, total_value=1200.0, equity_value=700.0, cash_balance=500.0,
        unrealized_pnl=50.0, return_1d=1.0, return_1w=2.0, return_1m=3.0,
        return_3m=4.0, return_6m=5.0, return_1y=6.0, mwrr=7.0, last_updated=123.456,
    )
    cached = get_performance_cache(aid)
    assert cached["total_value"] == 1200.0
    assert cached["mwrr"] == 7.0
    assert cached["last_updated"] == 123.456


@pytest.mark.db
def test_performance_cache_upsert_is_idempotent():
    aid = create_account("PerfCacheIdemAcc", "GBP")
    upsert_performance_cache(aid, total_value=100.0, last_updated=1.0)
    upsert_performance_cache(aid, total_value=200.0, last_updated=2.0)
    cached = get_performance_cache(aid)
    assert cached["total_value"] == 200.0
    assert cached["last_updated"] == 2.0


@pytest.mark.db
def test_performance_cache_get_returns_none_when_absent():
    assert get_performance_cache(999999) is None


@pytest.mark.db
def test_get_all_account_tickers_returns_distinct_tickers():
    aid = create_account("AllTickersAcc", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZAATX", currency="GBP",
                     quantity=10, unit_price=50, exchange_rate=1.0)
    add_transaction(aid, "Buy", "2026-01-06", ticker="ZZAATX", currency="GBP",
                     quantity=5, unit_price=55, exchange_rate=1.0)
    add_transaction(aid, "Buy", "2026-01-07", ticker="ZZAATY", currency="GBP",
                     quantity=3, unit_price=20, exchange_rate=1.0)

    tickers = get_all_account_tickers()

    assert tickers.count("ZZAATX") == 1
    assert "ZZAATY" in tickers


@pytest.mark.db
def test_get_all_account_tickers_excludes_cash_rows_and_pension_synthetic_ticker():
    aid = create_account("AllTickersCashAcc", "GBP")
    add_transaction(aid, "Cash", "2026-01-05", unit_price=100)
    add_transaction(aid, "Buy", "2026-01-06", ticker="PENSION-99999", currency="GBP",
                     quantity=1, unit_price=1, exchange_rate=1.0, update_cash=False)

    tickers = get_all_account_tickers()

    assert "PENSION-99999" not in tickers
    assert None not in tickers


@pytest.mark.db
def test_get_all_account_tickers_excludes_non_holding_ticker_values():
    """Interest/Dividend/Fee/Cash rows can carry non-ticker values (e.g. a CSV-imported
    transaction GUID) in the ticker column — only Buy/Sell represent an actual holding."""
    aid = create_account("InterestGuidAcc", "GBP")
    add_transaction(aid, "Interest", "2026-01-05", ticker="055c6097-2e06-4f56-9467-26d555b04178",
                     unit_price=1.50)

    tickers = get_all_account_tickers()

    assert "055c6097-2e06-4f56-9467-26d555b04178" not in tickers


@pytest.mark.db
def test_get_all_account_tickers_excludes_soft_deleted_accounts():
    aid = create_account("SoftDeletedTickerAcc", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZDELETEDACC", currency="GBP",
                     quantity=1, unit_price=10, exchange_rate=1.0)
    soft_delete_account(aid)

    tickers = get_all_account_tickers()

    assert "ZZDELETEDACC" not in tickers


@pytest.mark.db
def test_create_pension_account_seeds_default_benchmark_tickers():
    aid = create_account("PensionBenchmarkDefaultsAcc", "GBP", account_type="Pension")
    acc = get_account(aid)
    assert acc["benchmark_cpi_target_pct"] == 4.0

    rows = get_benchmark_tickers(aid)
    assert {(r["ticker"], r["display_name"]) for r in rows} == {
        ("URTH", "MSCI World Index"),
        ("VWRL.L", "FTSE All-World Index"),
    }


@pytest.mark.db
def test_create_trading_account_has_no_benchmark_tickers():
    aid = create_account("TradingBenchmarkAcc", "GBP", account_type="Trading")
    assert get_benchmark_tickers(aid) == []


@pytest.mark.db
def test_replace_benchmark_tickers_overwrites_existing_list():
    aid = create_account("PensionBenchmarkReplaceAcc", "GBP", account_type="Pension")
    assert replace_benchmark_tickers(aid, [{"ticker": "SPY", "display_name": "S&P 500"}]) is True

    rows = get_benchmark_tickers(aid)
    assert len(rows) == 1
    assert rows[0]["ticker"] == "SPY"
    assert rows[0]["display_name"] == "S&P 500"


@pytest.mark.db
def test_update_account_benchmark_cpi_target_pct():
    aid = create_account("PensionCpiTargetAcc", "GBP", account_type="Pension")
    assert update_account(aid, benchmark_cpi_target_pct=6.0) is True
    assert get_account(aid)["benchmark_cpi_target_pct"] == 6.0


_UUID_TICKER = "9a1c1fdc-7d0e-4d3b-8a75-1e2d3c4b5a69"


@pytest.mark.db
def test_add_transaction_refuses_an_unsafe_ticker_and_keeps_a_lowercase_uuid():
    """The ticker becomes a file name in a dozen engines, so the ledger refuses one that is not a
    plain symbol; a lowercase Ghostfolio asset UUID is stored as it is."""
    aid = create_account("RefuseBadTickerAcc", "GBP")
    for bad in ("../X", "/X/Y", "../../Z", "<img src=x>", "A B", "A" * 65):
        assert add_transaction(aid, "Buy", "2026-01-05", ticker=bad, currency="GBP",
                               quantity=1, unit_price=10) is None, bad
    assert get_transactions(aid) == []

    assert add_transaction(aid, "Interest", "2026-01-05", ticker=_UUID_TICKER, currency="GBP",
                           quantity=1, unit_price=10) is not None
    assert add_transaction(aid, "Cash", "2026-01-05", ticker=None, unit_price=10) is not None
    assert add_transaction(aid, "Cash", "2026-01-05", ticker="", unit_price=10) is not None
    assert [t["ticker"] for t in get_transactions(aid) if t["txn_type"] == "Interest"] == [_UUID_TICKER]


@pytest.mark.db
def test_update_transaction_refuses_an_unsafe_ticker():
    aid = create_account("RefuseBadTickerUpdateAcc", "GBP")
    tid = add_transaction(aid, "Buy", "2026-01-05", ticker="ZUPD", currency="GBP", quantity=1, unit_price=10)
    for bad in ("../X", "/X/Y", "A B"):
        assert update_transaction(tid, ticker=bad) is False, bad
    assert get_transaction(tid)["ticker"] == "ZUPD"
    assert update_transaction(tid, ticker=None) is True
    assert update_transaction(tid, ticker="ZUPD2") is True


@pytest.mark.db
def test_add_watchlist_item_refuses_an_unsafe_ticker():
    from db.database import add_watchlist_item, get_watchlist_account, remove_watchlist_ticker

    wl_id = get_watchlist_account()["id"]
    for bad in ("../X", "/X/Y", "", "A B"):
        assert add_watchlist_item(wl_id, bad) is None, bad
    item_id = add_watchlist_item(wl_id, "ZWLGUARD")
    try:
        assert item_id is not None
    finally:
        remove_watchlist_ticker(wl_id, "ZWLGUARD")


@pytest.mark.db
def test_replace_benchmark_tickers_refuses_an_unsafe_ticker_and_keeps_the_old_list():
    aid = create_account("BenchGuardAcc", "GBP", account_type="Pension")
    assert replace_benchmark_tickers(aid, [{"ticker": "SPY", "display_name": "S&P"}]) is True
    assert replace_benchmark_tickers(aid, [{"ticker": "../X", "display_name": "Bad"}]) is False
    assert [t["ticker"] for t in get_benchmark_tickers(aid)] == ["SPY"]
