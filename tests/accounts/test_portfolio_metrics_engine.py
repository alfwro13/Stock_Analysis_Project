import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from accounts import accounts_engine
from accounts import portfolio_metrics_engine
from db import account_store
from helpers.read_failure_helpers import note_read_failure, track_read_failures
from db.account_store import add_watchlist_item, get_holding_price_limits_for_ticker, get_watchlist_account
from db.database import (
    get_connection,
    create_account,
    add_transaction,
)

pytestmark = pytest.mark.restore_tables("watchlist_target_changes", "accounts", "watchlist_items", "account_benchmark_tickers", "account_performance_cache", "account_price_history", "account_transactions", "account_value_history", "account_value_history_currency", "holding_price_limits", "market_pulse_cache", "stock_signals", "treasury_bills", "data_source_call_log", "data_source_call_stats")


def _seed_stock_signal(ticker: str, price: float, currency: str, last_updated: str = None) -> None:
    conn = None
    try:
        conn = get_connection()
        conn.execute(
            "INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency, last_updated) VALUES (?, ?, ?, ?)",
            (ticker, price, currency, last_updated),
        )
        conn.commit()
    finally:
        if conn:
            conn.close()


def test_holdings_with_metrics_all_accounts_two_accounts_same_ticker_not_merged():
    """Core Phase 3 regression: the same ticker held in two Trading accounts must produce two
    separate rows, never merged into one — the Home Assistant integration surfaces each account
    as its own device, so a merged row would silently lose the per-account distinction."""
    _seed_stock_signal("ZZDUP", 100.0, "GBP")
    aid1 = create_account("DupAcc1", "GBP")
    aid2 = create_account("DupAcc2", "GBP")
    add_transaction(aid1, "Buy", "2026-01-05", ticker="ZZDUP", currency="GBP",
                     quantity=10, unit_price=80, exchange_rate=1.0)
    add_transaction(aid2, "Buy", "2026-01-06", ticker="ZZDUP", currency="GBP",
                     quantity=4, unit_price=90, exchange_rate=1.0)

    result = portfolio_metrics_engine.holdings_with_metrics_all_accounts()
    assert result["base_currency"]
    rows = [r for r in result["holdings"] if r["ticker"] == "ZZDUP"]
    assert len(rows) == 2
    by_account = {r["account_id"]: r for r in rows}
    assert by_account[aid1]["shares"] == 10
    assert by_account[aid2]["shares"] == 4
    assert by_account[aid1]["market_value"] == 1000.0
    assert by_account[aid2]["market_value"] == 400.0


@pytest.mark.db
def test_holdings_with_metrics_all_accounts_zero_trading_accounts_returns_empty_list():
    from db import database as _db
    for acc in _db.get_accounts():
        if acc["account_type"] == "Trading":
            _db.soft_delete_account(acc["id"])

    result = portfolio_metrics_engine.holdings_with_metrics_all_accounts()
    assert result["holdings"] == []


@pytest.mark.db
def test_holdings_with_metrics_all_accounts_includes_technicals_and_limits():
    next_report = (datetime.now(timezone.utc) + timedelta(days=20)).strftime("%Y-%m-%d")
    conn = None
    try:
        conn = get_connection()
        conn.execute(
            """INSERT OR REPLACE INTO stock_signals
               (ticker, current_price, currency, quote_type, rsi_14, trend_50d, trend_200d, next_earnings_date)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            ("ZZTECH", 100.0, "GBP", "EQUITY", 55.5, "up", "down", next_report),
        )
        conn.commit()
    finally:
        if conn:
            conn.close()

    aid = create_account("TechAcc", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZTECH", currency="GBP",
                     quantity=10, unit_price=80, exchange_rate=1.0)
    portfolio_metrics_engine.set_holding_price_limit(aid, "ZZTECH", low_limit=50.0)

    row = next(r for r in portfolio_metrics_engine.holdings_with_metrics_all_accounts()["holdings"] if r["ticker"] == "ZZTECH")
    assert row["asset_class"] == "EQUITY"
    assert row["rsi"] == 55.5
    assert row["trend_50d"] == "up"
    assert row["trend_200d"] == "down"
    assert row["next_earnings_date"] == next_report
    assert row["low_limit"] == 50.0
    assert row["low_limit_set"] is True
    assert row["high_limit_set"] is False
    assert row["gain_value"] == row["market_value"] - row["total_investment"]
    assert row["profit_and_loss"] == row["gain_value"]


@pytest.mark.parametrize("days, served", [(-1, False), (0, True), (20, True), (None, False)])
def test_holdings_with_metrics_serves_an_earnings_date_only_from_today_on(days, served):
    report = None if days is None else (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%d")
    _seed_stock_signal("ZZERNHOLD", 100.0, "GBP")
    conn = get_connection()
    try:
        conn.execute("UPDATE stock_signals SET next_earnings_date = ? WHERE ticker = 'ZZERNHOLD'", (report,))
        conn.commit()
    finally:
        conn.close()
    aid = create_account(f"EarnAcc{days}", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZERNHOLD", currency="GBP",
                    quantity=1, unit_price=80, exchange_rate=1.0)

    row = next(r for r in portfolio_metrics_engine.holdings_with_metrics_all_accounts()["holdings"] if r["account_id"] == aid)
    assert row["next_earnings_date"] == (report if served else None)


def _seed_market_pulse_cache(ticker: str, price: float, change_pts: float, change_pct: float,
                              extended_change_pct: float = None, extended_session: str = None,
                              extended_quote_time: float = None) -> None:
    conn = None
    try:
        conn = get_connection()
        conn.execute(
            """INSERT OR REPLACE INTO market_pulse_cache
               (ticker, name, price, change_pts, change_pct, is_positive, last_updated,
                extended_price, extended_change_pct, extended_session, extended_quote_time)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (ticker, ticker, price, change_pts, change_pct, int(change_pts >= 0), 0,
             price if extended_session else None, extended_change_pct, extended_session, extended_quote_time),
        )
        conn.commit()
    finally:
        if conn:
            conn.close()


@pytest.mark.db
def test_holdings_with_metrics_all_accounts_pre_market_change_pct_populated_only_during_pre_session():
    _seed_stock_signal("ZZPRE", 100.0, "GBP")
    _seed_market_pulse_cache("ZZPRE", 100.0, 0.5, 0.5, extended_change_pct=1.25, extended_session="pre")
    aid = create_account("PreMarketAcc", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZPRE", currency="GBP",
                     quantity=1, unit_price=80, exchange_rate=1.0)

    row = next(r for r in portfolio_metrics_engine.holdings_with_metrics_all_accounts()["holdings"] if r["ticker"] == "ZZPRE")
    assert row["pre_market_change_pct"] == pytest.approx(1.25)
    assert row["post_market_change_pct"] is None


@pytest.mark.db
def test_holdings_with_metrics_all_accounts_carries_the_extended_tick_time_only_with_an_extended_session():
    _seed_stock_signal("ZZTICK", 100.0, "GBP")
    _seed_market_pulse_cache("ZZTICK", 100.0, 0.5, 0.5, extended_change_pct=1.0, extended_session="pre", extended_quote_time=1795174200.0)
    _seed_stock_signal("ZZNOTICK", 100.0, "GBP")
    _seed_market_pulse_cache("ZZNOTICK", 100.0, 0.5, 0.5, extended_quote_time=1795174200.0)
    aid = create_account("TickTimeAcc", "GBP")
    for ticker in ("ZZTICK", "ZZNOTICK"):
        add_transaction(aid, "Buy", "2026-01-05", ticker=ticker, currency="GBP", quantity=1, unit_price=80, exchange_rate=1.0)

    rows = {r["ticker"]: r for r in portfolio_metrics_engine.holdings_with_metrics_all_accounts()["holdings"]}
    assert rows["ZZTICK"]["extended_quote_time"] == 1795174200.0
    assert rows["ZZNOTICK"]["extended_quote_time"] is None


@pytest.mark.db
def test_holdings_with_metrics_all_accounts_post_market_change_pct_populated_only_during_post_session():
    _seed_stock_signal("ZZPOST", 100.0, "GBP")
    _seed_market_pulse_cache("ZZPOST", 100.0, 0.5, 0.5, extended_change_pct=-0.8, extended_session="post")
    aid = create_account("PostMarketAcc", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZPOST", currency="GBP",
                     quantity=1, unit_price=80, exchange_rate=1.0)

    row = next(r for r in portfolio_metrics_engine.holdings_with_metrics_all_accounts()["holdings"] if r["ticker"] == "ZZPOST")
    assert row["pre_market_change_pct"] is None
    assert row["post_market_change_pct"] == pytest.approx(-0.8)


@pytest.mark.db
def test_holdings_with_metrics_all_accounts_no_extended_session_gives_both_none():
    _seed_stock_signal("ZZNONE", 100.0, "GBP")
    _seed_market_pulse_cache("ZZNONE", 100.0, 0.5, 0.5, extended_change_pct=None, extended_session=None)
    aid = create_account("NoExtendedAcc", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZNONE", currency="GBP",
                     quantity=1, unit_price=80, exchange_rate=1.0)

    row = next(r for r in portfolio_metrics_engine.holdings_with_metrics_all_accounts()["holdings"] if r["ticker"] == "ZZNONE")
    assert row["pre_market_change_pct"] is None
    assert row["post_market_change_pct"] is None


@pytest.mark.db
def test_holdings_with_metrics_all_accounts_tbill_row_gets_fixed_income_and_accretion_change():
    """Treasury Bill rows have no stock_signals/market_pulse_cache row (synthetic ticker,
    deliberately excluded from the Yahoo-fetch universe), so asset_class/market_change_24h/pct
    must come from the bill's own known accretion rate instead of falling through to None."""
    from accounts import treasury_bill_engine
    from datetime import datetime, timedelta, timezone

    conn = None
    try:
        conn = get_connection()
        conn.execute(
            """INSERT OR REPLACE INTO stock_signals
               (ticker, current_price, currency, quote_type) VALUES (?, ?, ?, ?)""",
            ("ZZNEIGHBOR", 50.0, "GBP", "EQUITY"),
        )
        conn.commit()
    finally:
        if conn:
            conn.close()

    aid = create_account("TBillMetricsAcc", "GBP", initial_cash=2000.0)
    today = datetime.now(timezone.utc).date()
    purchase_date = (today - timedelta(days=1)).isoformat()
    maturity_date = (today + timedelta(days=59)).isoformat()
    bought = treasury_bill_engine.buy_treasury_bill(aid, purchase_date, 1000.0, 996.16, maturity_date)
    add_transaction(aid, "Buy", purchase_date, ticker="ZZNEIGHBOR", currency="GBP",
                     quantity=5, unit_price=40, exchange_rate=1.0)

    holdings = portfolio_metrics_engine.holdings_with_metrics_all_accounts()["holdings"]
    tbill_row = next(r for r in holdings if r["ticker"] == bought["ticker"])
    assert tbill_row["asset_class"] == "Fixed Income"
    assert tbill_row["data_source"] == "TBILL"
    assert tbill_row["market_change_24h"] is not None
    assert tbill_row["market_change_24h"] > 0
    assert tbill_row["market_change_pct_24h"] is not None
    assert tbill_row["pre_market_change_pct"] is None
    assert tbill_row["post_market_change_pct"] is None

    neighbor_row = next(r for r in holdings if r["ticker"] == "ZZNEIGHBOR")
    assert neighbor_row["asset_class"] == "EQUITY"
    assert neighbor_row["data_source"] == "YAHOO"


@pytest.mark.db
def test_set_holding_price_limit_partial_update_preserves_other_field():
    aid = create_account("LimitPartialAcc", "GBP")
    portfolio_metrics_engine.set_holding_price_limit(aid, "ZZLIMIT", low_limit=10.0)
    portfolio_metrics_engine.set_holding_price_limit(aid, "ZZLIMIT", high_limit=20.0)

    from db.account_store import get_all_holding_price_limits
    limits = get_all_holding_price_limits()[(aid, "ZZLIMIT")]
    assert limits["low_limit"] == 10.0
    assert limits["high_limit"] == 20.0


@pytest.mark.db
def test_get_holding_price_limits_for_ticker_scoped_to_one_ticker():
    """Set Targets panel on the Stock Detail page reads only its own ticker's rows, not the
    whole-portfolio batch get_all_holding_price_limits() dict."""
    from db.account_store import get_holding_price_limits_for_ticker

    aid1 = create_account("TargetScopeAcc1", "GBP")
    aid2 = create_account("TargetScopeAcc2", "GBP")
    portfolio_metrics_engine.set_holding_price_limit(aid1, "ZZSCOPE", low_limit=10.0, high_limit=20.0)
    portfolio_metrics_engine.set_holding_price_limit(aid2, "ZZSCOPE", low_limit=15.0)
    portfolio_metrics_engine.set_holding_price_limit(aid1, "ZZOTHER", low_limit=99.0)

    limits = get_holding_price_limits_for_ticker("ZZSCOPE")

    assert set(limits.keys()) == {aid1, aid2}
    assert limits[aid1] == {"low_limit": 10.0, "high_limit": 20.0}
    assert limits[aid2] == {"low_limit": 15.0, "high_limit": None}


@pytest.mark.db
def test_portfolio_totals_sums_multiple_trading_accounts():
    _seed_stock_signal("ZZPT1", 100.0, "GBP")
    _seed_stock_signal("ZZPT2", 50.0, "GBP")
    aid1 = create_account("PortTotalsAcc1", "GBP", initial_cash=100.0)
    aid2 = create_account("PortTotalsAcc2", "GBP", initial_cash=50.0)
    add_transaction(aid1, "Buy", "2026-01-05", ticker="ZZPT1", currency="GBP",
                     quantity=10, unit_price=80, exchange_rate=1.0)
    add_transaction(aid2, "Buy", "2026-01-06", ticker="ZZPT2", currency="GBP",
                     quantity=4, unit_price=40, exchange_rate=1.0)

    totals = portfolio_metrics_engine.portfolio_totals()
    assert totals["account_count"] >= 2
    assert totals["base_currency"] == "GBP"
    aid1_total = accounts_engine.total_value(aid1)
    aid2_total = accounts_engine.total_value(aid2)
    assert totals["current_value"] >= round(aid1_total + aid2_total, 2) - 0.01


@pytest.mark.db
def test_portfolio_totals_zero_trading_accounts_returns_all_zero_shape(monkeypatch):
    """Isolated from the shared session DB via a monkeypatched _trading_accounts() — asserting
    on a real "no Trading accounts left" DB state would require soft-deleting every Trading
    account other test files in the same session depend on."""
    monkeypatch.setattr(portfolio_metrics_engine, "_trading_accounts", lambda: [])

    totals = portfolio_metrics_engine.portfolio_totals()
    assert totals["account_count"] == 0
    assert totals["current_value"] == 0.0
    assert totals["total_investment"] == 0.0
    assert totals["portfolio_gain_pct"] is None
    assert totals["portfolio_gain_fx_pct"] is None
    assert totals["unrealized_pnl_pct"] is None
    assert totals["twr_pct"] is None
    assert totals["twr_fx_pct"] is None


@pytest.mark.db
def test_portfolio_totals_only_counts_trading_accounts():
    _seed_stock_signal("ZZPTMIX", 100.0, "GBP")
    trading_aid = create_account("PortTotalsMixTrading", "GBP")
    pension_aid = create_account("PortTotalsMixPension", "GBP", account_type="Pension")
    house_aid = create_account("PortTotalsMixHouse", "GBP", account_type="House")
    add_transaction(trading_aid, "Buy", "2026-01-05", ticker="ZZPTMIX", currency="GBP",
                     quantity=5, unit_price=80, exchange_rate=1.0)

    totals = portfolio_metrics_engine.portfolio_totals()
    trading_ids = {a["id"] for a in accounts_engine.get_accounts() if a["account_type"] == "Trading"}
    assert pension_aid not in trading_ids
    assert house_aid not in trading_ids
    assert trading_aid in trading_ids
    assert totals["account_count"] == len(trading_ids)


@pytest.mark.db
def test_account_metrics_list_fields_map_to_correct_source(monkeypatch):
    """Regression test: account_metrics_list() reads every field from the single
    account_performance_cache snapshot — each of the 12 fields must come from its own correct
    cache column, not a swapped/aliased one (the same bug class portfolio_totals()'s FX-leg
    regression test guards against), and none may fall back to a live-computed value that could
    diverge from the cache (fixed 2026-07-03 — see account_performance_cache realized_pnl/
    dividend_income/interest_income columns)."""
    from db.database import get_performance_cache

    _seed_stock_signal("ZZACCTMET", 120.0, "GBP")
    aid = create_account("AcctMetricsAcc", "GBP", initial_cash=1000.0)
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZACCTMET", currency="GBP",
                     quantity=10, unit_price=100, exchange_rate=1.0)
    add_transaction(aid, "Dividend", "2026-01-06", ticker="ZZACCTMET", unit_price=15)
    add_transaction(aid, "Interest", "2026-01-07", unit_price=7)

    monkeypatch.setattr(portfolio_metrics_engine, "_trading_accounts", lambda: [accounts_engine.get_account(aid)])

    result = portfolio_metrics_engine.account_metrics_list()
    assert result["base_currency"] == "GBP"
    assert len(result["accounts"]) == 1
    row = result["accounts"][0]
    cached = get_performance_cache(aid)
    summary = accounts_engine.account_summary(aid)

    assert row["account_id"] == aid
    assert row["name"] == "AcctMetricsAcc"
    assert row["cash_balance"] == cached["cash_balance"]
    assert row["equity_value"] == cached["equity_value"]
    assert row["unrealized_pnl"] == cached["unrealized_pnl"]
    assert row["gain_1d"] == cached["return_1d"]
    assert row["gain_1w"] == cached["return_1w"]
    assert row["gain_1m"] == cached["return_1m"]
    assert row["gain_3m"] == cached["return_3m"]
    assert row["gain_1y"] == cached["return_1y"]
    assert row["mwrr_pct"] == cached["mwrr"]
    assert row["realized_pnl"] == cached["realized_pnl"] == summary["realized_pnl"]
    assert row["dividend_income"] == cached["dividend_income"] == summary["dividend"] == 15.0
    assert row["interest_income"] == cached["interest_income"] == summary["interest"] == 7.0
    assert row["priced_at_cost_count"] == cached["priced_at_cost_count"] == 0


@pytest.mark.db
def test_account_metrics_list_without_refresh_returns_null_metrics_and_writes_nothing(monkeypatch):
    from db.database import get_performance_cache

    aid = create_account("AcctMetricsNoCacheAcc", "GBP", initial_cash=500.0)
    monkeypatch.setattr(portfolio_metrics_engine, "_trading_accounts", lambda: [accounts_engine.get_account(aid)])
    assert get_performance_cache(aid) is None

    row = portfolio_metrics_engine.account_metrics_list(refresh_missing=False)["accounts"][0]
    assert row["account_id"] == aid
    assert row["name"] == "AcctMetricsNoCacheAcc"
    assert all(value is None for key, value in row.items() if key not in ("account_id", "name"))
    assert len(row) == 15
    assert get_performance_cache(aid) is None

    refreshed = portfolio_metrics_engine.account_metrics_list()["accounts"][0]
    assert refreshed["cash_balance"] == 500.0
    assert get_performance_cache(aid) is not None


@pytest.mark.db
def test_account_metrics_list_zero_trading_accounts_returns_empty_list(monkeypatch):
    monkeypatch.setattr(portfolio_metrics_engine, "_trading_accounts", lambda: [])

    result = portfolio_metrics_engine.account_metrics_list()
    assert result["accounts"] == []
    assert result["base_currency"] == "GBP"


@pytest.mark.db
def test_account_metrics_list_only_includes_trading_accounts():
    _seed_stock_signal("ZZACCTMIX", 100.0, "GBP")
    trading_aid = create_account("AcctMetricsMixTrading", "GBP")
    pension_aid = create_account("AcctMetricsMixPension", "GBP", account_type="Pension")
    add_transaction(trading_aid, "Buy", "2026-01-05", ticker="ZZACCTMIX", currency="GBP",
                     quantity=5, unit_price=80, exchange_rate=1.0)

    result = portfolio_metrics_engine.account_metrics_list()
    account_ids = {row["account_id"] for row in result["accounts"]}
    assert trading_aid in account_ids
    assert pension_aid not in account_ids


@pytest.mark.db
def test_other_accounts_list_includes_pension_and_house(monkeypatch):
    from accounts.account_scraper_engine import import_price_csv

    pension_aid = create_account("OtherAcctsPension", "GBP", account_type="Pension")
    import_price_csv(pension_aid, "date;marketPrice\n2026-06-01;1.50\n")
    house_aid = create_account("OtherAcctsHouse", "GBP", account_type="House")
    import_price_csv(house_aid, "date;marketPrice\n2026-06-01;350000\n")
    trading_aid = create_account("OtherAcctsTrading", "GBP")

    monkeypatch.setattr(
        portfolio_metrics_engine, "_other_accounts",
        lambda: [accounts_engine.get_account(pension_aid), accounts_engine.get_account(house_aid)],
    )

    result = portfolio_metrics_engine.other_accounts_list()
    assert result["base_currency"] == "GBP"
    account_ids = {row["account_id"] for row in result["accounts"]}
    assert account_ids == {pension_aid, house_aid}
    assert trading_aid not in account_ids

    by_id = {row["account_id"]: row for row in result["accounts"]}
    assert by_id[pension_aid]["account_type"] == "Pension"
    assert by_id[pension_aid]["current_value"] == accounts_engine.account_summary(pension_aid)["equity_value"]
    assert by_id[pension_aid]["last_updated"] == "2026-06-01"
    assert by_id[house_aid]["account_type"] == "House"
    assert by_id[house_aid]["current_value"] == 350000.0


@pytest.mark.db
def test_other_accounts_list_house_current_value_excludes_initial_cash():
    """Regression test: current_value must use equity_value, not total_value() — total_value()
    adds cash_balance(), which for House starts from initial_cash (the purchase price memo, not
    real cash) and would double-count it against the scraped valuation."""
    from accounts.account_scraper_engine import import_price_csv

    aid = create_account("OtherAcctsHousePhantomCash", "GBP", account_type="House", initial_cash=300000.0)
    import_price_csv(aid, "date;marketPrice\n2026-06-01;350000\n")

    result = portfolio_metrics_engine.other_accounts_list()
    row = next(r for r in result["accounts"] if r["account_id"] == aid)
    assert row["current_value"] == 350000.0


@pytest.mark.db
def test_other_accounts_list_empty_when_no_pension_or_house_accounts(monkeypatch):
    monkeypatch.setattr(portfolio_metrics_engine, "_other_accounts", lambda: [])

    result = portfolio_metrics_engine.other_accounts_list()
    assert result["accounts"] == []
    assert result["base_currency"] == "GBP"


@pytest.mark.db
def test_portfolio_gain_fx_decomposition_base_currency_holding_matches():
    _seed_stock_signal("ZZFXBASE", 120.0, "GBP")
    aid = create_account("FxDecompBaseAcc", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZFXBASE", currency="GBP",
                     quantity=10, unit_price=100, exchange_rate=1.0)

    gain_ex_fx, gain_actual = portfolio_metrics_engine.portfolio_gain_fx_decomposition([aid])
    assert gain_ex_fx == gain_actual == 200.0


@pytest.mark.db
def test_portfolio_gain_fx_decomposition_foreign_currency_rate_moved(monkeypatch):
    _seed_stock_signal("ZZFXMOVE", 100.0, "USD")
    aid = create_account("FxDecompMoveAcc", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZFXMOVE", currency="USD",
                     quantity=10, unit_price=100, exchange_rate=0.80)

    def fake_rate(currency):
        if currency == "USD":
            return 0.90
        return 1.0
    monkeypatch.setattr(portfolio_metrics_engine, "get_rate_to_base", fake_rate)

    gain_ex_fx, gain_actual = portfolio_metrics_engine.portfolio_gain_fx_decomposition([aid])
    # market value at live rate: 10*100*0.90=900, cost basis 10*100*0.80=800 -> gain_actual=100
    assert gain_actual == 100.0
    # market value at avg purchase rate: 10*100*0.80=800, cost basis 800 -> gain_ex_fx=0
    assert gain_ex_fx == 0.0
    assert gain_ex_fx != gain_actual


@pytest.mark.db
def test_portfolio_gain_fx_decomposition_excludes_unpriced_holding():
    aid = create_account("FxDecompUnpricedAcc", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZFXUNPRICED", currency="GBP",
                     quantity=10, unit_price=100, exchange_rate=1.0)

    gain_ex_fx, gain_actual = portfolio_metrics_engine.portfolio_gain_fx_decomposition([aid])
    assert gain_ex_fx == 0.0
    assert gain_actual == 0.0


@pytest.mark.db
def test_portfolio_twr_fx_fewer_than_two_snapshots_returns_none():
    aid = create_account("TwrFxTooFewAcc", "GBP", initial_cash=100.0)
    accounts_engine.resnapshot_account(aid)
    from db.database import get_connection
    conn = None
    try:
        conn = get_connection()
        conn.execute("DELETE FROM account_value_history WHERE account_id = ? AND snapshot_date != (SELECT MIN(snapshot_date) FROM account_value_history WHERE account_id = ?)", (aid, aid))
        conn.commit()
    finally:
        if conn:
            conn.close()
    assert portfolio_metrics_engine.portfolio_twr_fx([aid]) is None


@pytest.mark.db
def test_portfolio_twr_fx_geometric_linking_hand_computed():
    from db.database import upsert_value_snapshot
    aid = create_account("TwrFxHandCompAcc", "GBP")
    upsert_value_snapshot(aid, "2026-01-01", 100.0, 100.0, 0.0, 0.0)
    upsert_value_snapshot(aid, "2026-01-02", 110.0, 110.0, 0.0, 0.0)
    upsert_value_snapshot(aid, "2026-01-03", 121.0, 121.0, 0.0, 0.0)

    twr = portfolio_metrics_engine.portfolio_twr_fx([aid])
    assert twr == 21.0


@pytest.mark.db
def test_portfolio_twr_fx_skips_zero_start_subperiod():
    from db.database import upsert_value_snapshot
    aid = create_account("TwrFxZeroStartAcc", "GBP")
    upsert_value_snapshot(aid, "2026-01-01", 0.0, 0.0, 0.0, 0.0)
    upsert_value_snapshot(aid, "2026-01-02", 100.0, 100.0, 0.0, 100.0)
    upsert_value_snapshot(aid, "2026-01-03", 110.0, 110.0, 0.0, 100.0)

    twr = portfolio_metrics_engine.portfolio_twr_fx([aid])
    assert twr == 10.0


@pytest.mark.db
def test_portfolio_twr_ex_fx_matches_twr_fx_when_only_base_currency():
    from db.database import upsert_value_snapshot, replace_value_snapshot_currencies
    aid = create_account("TwrExFxBaseOnlyAcc", "GBP")
    upsert_value_snapshot(aid, "2026-01-01", 100.0, 0.0, 100.0, 0.0)
    upsert_value_snapshot(aid, "2026-01-02", 110.0, 0.0, 110.0, 0.0)
    upsert_value_snapshot(aid, "2026-01-03", 121.0, 0.0, 121.0, 0.0)
    replace_value_snapshot_currencies(aid, "2026-01-01", {"GBP": (100.0, 100.0, 1.0)})
    replace_value_snapshot_currencies(aid, "2026-01-02", {"GBP": (110.0, 110.0, 1.0)})
    replace_value_snapshot_currencies(aid, "2026-01-03", {"GBP": (121.0, 121.0, 1.0)})

    twr_fx = portfolio_metrics_engine.portfolio_twr_fx([aid])
    twr_ex_fx = portfolio_metrics_engine.portfolio_twr_ex_fx([aid])
    assert twr_fx == twr_ex_fx == 21.0


@pytest.mark.db
def test_portfolio_twr_ex_fx_differs_when_fx_rate_moves():
    from db.database import upsert_value_snapshot, replace_value_snapshot_currencies
    aid = create_account("TwrExFxMovesAcc", "GBP")
    # Native equity value constant at 100 units of foreign currency; base value swings purely
    # because fx_rate itself moves from 1.0 -> 2.0 -> the ex-fx series should stay flat (0%),
    # while the fx-actual series shows the full 100% swing baked in by the live rate.
    upsert_value_snapshot(aid, "2026-01-01", 100.0, 0.0, 100.0, 0.0)
    upsert_value_snapshot(aid, "2026-01-02", 200.0, 0.0, 200.0, 0.0)
    replace_value_snapshot_currencies(aid, "2026-01-01", {"USD": (100.0, 100.0, 1.0)})
    replace_value_snapshot_currencies(aid, "2026-01-02", {"USD": (100.0, 200.0, 2.0)})

    twr_fx = portfolio_metrics_engine.portfolio_twr_fx([aid])
    twr_ex_fx = portfolio_metrics_engine.portfolio_twr_ex_fx([aid])
    assert twr_fx == 100.0
    assert twr_ex_fx == 0.0
    assert twr_ex_fx != twr_fx


@pytest.mark.db
def test_portfolio_totals_gain_fields_map_to_correct_fx_leg(monkeypatch):
    """Regression test: portfolio_totals() must assign the ex-FX leg to 'portfolio_gain' and the
    actual/FX-inclusive leg to 'portfolio_gain_fx' — these were previously swapped, which silently
    passed every existing test because none of them asserted portfolio_totals()'s field mapping,
    only portfolio_gain_fx_decomposition()'s raw tuple order."""
    _seed_stock_signal("ZZPTFXMAP", 100.0, "USD")
    aid = create_account("PortTotalsFxMapAcc", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZPTFXMAP", currency="USD",
                     quantity=10, unit_price=100, exchange_rate=0.80)

    def fake_rate(currency, **_):
        return 0.90 if currency == "USD" else 1.0
    # portfolio_totals() sources unrealized_pnl from accounts_engine.holdings_with_market_value()
    # and portfolio_gain_fx/portfolio_gain from this module's own portfolio_gain_fx_decomposition()
    # — each holds its own get_rate_to_base binding, so both must be patched for a consistent
    # live rate across the whole response.
    monkeypatch.setattr(portfolio_metrics_engine, "get_rate_to_base", fake_rate)
    monkeypatch.setattr(accounts_engine, "get_rate_to_base", fake_rate)
    monkeypatch.setattr(portfolio_metrics_engine, "_trading_accounts", lambda: [accounts_engine.get_account(aid)])

    totals = portfolio_metrics_engine.portfolio_totals()
    # actual (live rate 0.90): 10*100*0.90=900 - 800 = 100; ex-fx (purchase rate 0.80): 800-800=0
    assert totals["portfolio_gain"] == 0.0
    assert totals["portfolio_gain_fx"] == 100.0
    assert totals["unrealized_pnl"] == totals["portfolio_gain_fx"]


@pytest.mark.db
def test_portfolio_totals_twr_fields_map_to_correct_fx_leg(monkeypatch):
    """Regression test: 'twr_pct' must be the FX-neutral (ex-fx) chain-linked return and
    'twr_fx_pct' the FX-actual one — these were previously swapped in the same way as the gain
    fields, only detectable by asserting portfolio_totals()'s output against the two underlying
    functions directly rather than trusting the dict-literal assignment order."""
    from db.database import upsert_value_snapshot, replace_value_snapshot_currencies
    aid = create_account("PortTotalsTwrMapAcc", "GBP")
    upsert_value_snapshot(aid, "2026-01-01", 100.0, 0.0, 100.0, 0.0)
    upsert_value_snapshot(aid, "2026-01-02", 200.0, 0.0, 200.0, 0.0)
    replace_value_snapshot_currencies(aid, "2026-01-01", {"USD": (100.0, 100.0, 1.0)})
    replace_value_snapshot_currencies(aid, "2026-01-02", {"USD": (100.0, 200.0, 2.0)})
    monkeypatch.setattr(portfolio_metrics_engine, "_trading_accounts", lambda: [accounts_engine.get_account(aid)])

    totals = portfolio_metrics_engine.portfolio_totals()
    assert totals["twr_pct"] == 0.0      # ex-fx: native value unchanged -> 0% local return
    assert totals["twr_fx_pct"] == 100.0  # actual: fx_rate doubled -> 100% base-currency return


@pytest.mark.db
def test_portfolio_twr_ex_fx_falls_back_to_actual_equity_when_currency_row_missing():
    """Regression test for a real bug found via manual smoke-testing: when a date has an
    account_value_history row but NO matching account_value_history_currency row (e.g. a ticker's
    price history doesn't reach that far back, or the one-time historical backfill hasn't been run
    for a pre-existing account), the missing date must fall back to that date's actual equity_value
    rather than silently treating uncovered equity as 0 — the latter fabricates a near-total-loss
    sub-period that permanently collapses the whole chain-linked product to -100%."""
    from db.database import upsert_value_snapshot, replace_value_snapshot_currencies
    aid = create_account("TwrExFxMissingCurrencyRowAcc", "GBP")
    upsert_value_snapshot(aid, "2026-01-01", 100.0, 0.0, 100.0, 0.0)
    upsert_value_snapshot(aid, "2026-01-02", 110.0, 0.0, 110.0, 0.0)  # no currency-breakdown row for this date
    upsert_value_snapshot(aid, "2026-01-03", 121.0, 0.0, 121.0, 0.0)
    replace_value_snapshot_currencies(aid, "2026-01-01", {"GBP": (100.0, 100.0, 1.0)})
    replace_value_snapshot_currencies(aid, "2026-01-03", {"GBP": (121.0, 121.0, 1.0)})

    twr_ex_fx = portfolio_metrics_engine.portfolio_twr_ex_fx([aid])
    assert twr_ex_fx is not None
    assert twr_ex_fx > -50.0  # must not collapse toward -100% just because one date lacks coverage
    assert twr_ex_fx == 21.0  # falls back to the real equity_value series, matching the fully-covered case


@pytest.mark.db
def test_portfolio_gain_fx_decomposition_skips_a_holding_with_no_fx_rate(monkeypatch):
    _seed_stock_signal("ZZFXNONE", 100.0, "USD")
    aid = create_account("FxDecompNoneAcc", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZFXNONE", currency="USD",
                     quantity=10, unit_price=100, exchange_rate=0.80)
    monkeypatch.setattr(portfolio_metrics_engine, "get_rate_to_base", lambda currency: None)
    assert portfolio_metrics_engine.portfolio_gain_fx_decomposition([aid]) == (0.0, 0.0)


@pytest.fixture
def counted_totals(monkeypatch):
    """Replaces the uncached portfolio_totals() with a counting stub so cache hits are observable."""
    calls = []

    def stub():
        calls.append(1)
        return {"account_count": 1, "current_value": float(len(calls))}

    portfolio_metrics_engine.invalidate_portfolio_totals_cache()
    monkeypatch.setattr(portfolio_metrics_engine, "portfolio_totals", stub)
    yield calls
    portfolio_metrics_engine.invalidate_portfolio_totals_cache()


@pytest.fixture
def queued_refreshes(monkeypatch):
    """Captures what the totals cache hands to the cache-refresh coordinator instead of running it on a worker."""
    queued = []
    monkeypatch.setattr(portfolio_metrics_engine, "request_cache_refresh", lambda key, refresh: queued.append((key, refresh)))
    return queued


def _delete_pulse_rows(*tickers):
    conn = None
    try:
        conn = get_connection()
        conn.executemany("DELETE FROM market_pulse_cache WHERE ticker = ?", [(t,) for t in tickers])
        conn.commit()
    finally:
        if conn:
            conn.close()


@pytest.mark.db
def test_cached_portfolio_totals_reuses_the_answer_while_nothing_changed(counted_totals):
    first = portfolio_metrics_engine.cached_portfolio_totals()
    second = portfolio_metrics_engine.cached_portfolio_totals()
    assert len(counted_totals) == 1
    assert second == first


@pytest.mark.db
def test_cached_portfolio_totals_recomputes_inline_after_a_ledger_write(counted_totals, queued_refreshes):
    aid = create_account("TotalsCacheLedgerAcc", "GBP")
    portfolio_metrics_engine.cached_portfolio_totals()
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZTCLEDGER", currency="GBP",
                    quantity=1, unit_price=10, exchange_rate=1.0)
    portfolio_metrics_engine.cached_portfolio_totals()
    assert len(counted_totals) == 2
    assert queued_refreshes == []


@pytest.mark.db
def test_cached_portfolio_totals_recomputes_inline_on_a_new_utc_day(counted_totals, queued_refreshes):
    portfolio_metrics_engine.cached_portfolio_totals()
    key, computed_at, result = portfolio_metrics_engine._totals_cache
    portfolio_metrics_engine._totals_cache = ((key[0], "2000-01-01", key[2]), computed_at, result)
    portfolio_metrics_engine.cached_portfolio_totals()
    assert len(counted_totals) == 2
    assert queued_refreshes == []


@pytest.mark.db
def test_cached_portfolio_totals_serves_the_previous_answer_and_queues_a_refresh_when_a_price_or_fx_quote_lands(
    counted_totals, queued_refreshes,
):
    import time
    from db.helpers import upsert_fx_quote

    _seed_stock_signal("ZZTCPRICE", 10.0, "GBP", "2026-01-05 10:00:00")
    aid = create_account("TotalsCachePriceAcc", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZTCPRICE", currency="GBP",
                    quantity=1, unit_price=10, exchange_rate=1.0)
    try:
        first = portfolio_metrics_engine.cached_portfolio_totals()
        assert portfolio_metrics_engine.cached_portfolio_totals() == first
        assert len(counted_totals) == 1
        assert queued_refreshes == []

        conn = None
        try:
            conn = get_connection()
            conn.execute(
                "INSERT OR REPLACE INTO market_pulse_cache (ticker, price, last_updated) VALUES (?, ?, ?)",
                ("ZZTCPRICE", 11.0, time.time()),
            )
            conn.commit()
        finally:
            if conn:
                conn.close()
        assert portfolio_metrics_engine.cached_portfolio_totals() == first
        assert len(counted_totals) == 1
        assert [key for key, _ in queued_refreshes] == ["portfolio_totals"]

        assert queued_refreshes[0][1]() is True
        assert len(counted_totals) == 2
        second = portfolio_metrics_engine.cached_portfolio_totals()
        assert second != first
        assert len(counted_totals) == 2
        assert len(queued_refreshes) == 1

        upsert_fx_quote("ZZTCFX=X", 0.8, time.time())
        assert portfolio_metrics_engine.cached_portfolio_totals() == second
        assert len(counted_totals) == 2
        assert len(queued_refreshes) == 2
    finally:
        _delete_pulse_rows("ZZTCPRICE", "ZZTCFX=X")


@pytest.mark.db
def test_cached_portfolio_totals_ignores_prices_of_tickers_nobody_holds(counted_totals):
    import time

    portfolio_metrics_engine.cached_portfolio_totals()
    conn = None
    try:
        conn = get_connection()
        conn.execute(
            "INSERT OR REPLACE INTO market_pulse_cache (ticker, price, last_updated) VALUES (?, ?, ?)",
            ("ZZTCUNHELD", 5.0, time.time()),
        )
        conn.commit()
    finally:
        if conn:
            conn.close()
    try:
        portfolio_metrics_engine.cached_portfolio_totals()
        assert len(counted_totals) == 1
    finally:
        _delete_pulse_rows("ZZTCUNHELD")


@pytest.mark.db
def test_cached_portfolio_totals_serves_an_expired_answer_and_queues_a_refresh(counted_totals, queued_refreshes, monkeypatch):
    first = portfolio_metrics_engine.cached_portfolio_totals()
    monkeypatch.setattr(portfolio_metrics_engine, "PORTFOLIO_TOTALS_CACHE_MAX_AGE_SECONDS", 0)
    assert portfolio_metrics_engine.cached_portfolio_totals() == first
    assert len(counted_totals) == 1
    assert len(queued_refreshes) == 1

    assert queued_refreshes[0][1]() is True
    assert len(counted_totals) == 2


@pytest.mark.db
def test_cached_portfolio_totals_recomputes_inline_beyond_the_stale_limit(counted_totals, queued_refreshes, monkeypatch):
    portfolio_metrics_engine.cached_portfolio_totals()
    monkeypatch.setattr(portfolio_metrics_engine, "PORTFOLIO_TOTALS_CACHE_MAX_AGE_SECONDS", 0)
    monkeypatch.setattr(portfolio_metrics_engine, "PORTFOLIO_TOTALS_STALE_MAX_AGE_SECONDS", 0)
    portfolio_metrics_engine.cached_portfolio_totals()
    assert len(counted_totals) == 2
    assert queued_refreshes == []


@pytest.mark.db
def test_refresh_portfolio_totals_does_nothing_while_the_answer_is_current(counted_totals):
    portfolio_metrics_engine.cached_portfolio_totals()
    assert portfolio_metrics_engine.refresh_portfolio_totals() is True
    assert len(counted_totals) == 1


@pytest.mark.db
def test_refresh_portfolio_totals_reads_the_persisted_fx_quote(monkeypatch):
    from helpers.portfolio_service import _persisted_fx_reads

    seen = []

    def stub():
        seen.append(_persisted_fx_reads.get())
        return {"account_count": 1}

    portfolio_metrics_engine.invalidate_portfolio_totals_cache()
    monkeypatch.setattr(portfolio_metrics_engine, "portfolio_totals", stub)
    try:
        assert portfolio_metrics_engine.refresh_portfolio_totals() is True
        assert seen == [True]
    finally:
        portfolio_metrics_engine.invalidate_portfolio_totals_cache()


@pytest.mark.db
def test_refresh_portfolio_totals_reports_failure_so_the_coordinator_backs_off(monkeypatch):
    portfolio_metrics_engine.invalidate_portfolio_totals_cache()
    monkeypatch.setattr(portfolio_metrics_engine, "portfolio_totals", lambda: {"account_count": 0})
    assert portfolio_metrics_engine.refresh_portfolio_totals() is False
    assert portfolio_metrics_engine._totals_cache is None

    monkeypatch.setattr(portfolio_metrics_engine, "_totals_price_fingerprint", lambda: None)
    assert portfolio_metrics_engine.refresh_portfolio_totals() is False


@pytest.mark.db
def test_queue_portfolio_totals_refresh_hands_the_refresh_to_the_coordinator(queued_refreshes):
    portfolio_metrics_engine.queue_portfolio_totals_refresh()
    assert queued_refreshes == [("portfolio_totals", portfolio_metrics_engine.refresh_portfolio_totals)]


def _connections_during(fn) -> int:
    import sqlite3
    import threading

    real_connect = sqlite3.connect
    caller = threading.get_ident()
    opened = []

    def counting(*args, **kwargs):
        if threading.get_ident() == caller:
            opened.append(1)
        return real_connect(*args, **kwargs)

    fn()
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(sqlite3, "connect", counting)
        fn()
    return len(opened)


@pytest.mark.db
def test_totals_and_holdings_list_read_each_accounts_ledger_and_prices_once(monkeypatch):
    from db import database as _db

    _seed_stock_signal("ZZLEDONCE", 12.0, "GBP")
    aid = create_account("LedgerOnceAcc", "GBP", initial_cash=500.0)
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZLEDONCE", currency="GBP",
                    quantity=3, unit_price=10, exchange_rate=1.0)
    transaction_reads = []
    price_reads = []
    real_transactions, real_prices = accounts_engine.get_transactions_by_account, accounts_engine.current_price_map
    monkeypatch.setattr(accounts_engine, "get_transactions", lambda account_id: pytest.fail("one query reads every account's transactions"))
    monkeypatch.setattr(accounts_engine, "get_transactions_by_account", lambda ids: (transaction_reads.extend(ids := list(ids)), real_transactions(ids))[1])
    monkeypatch.setattr(accounts_engine, "current_price_map", lambda tickers: (price_reads.append(list(tickers)), real_prices(tickers))[1])
    try:
        for read in (portfolio_metrics_engine.portfolio_totals, portfolio_metrics_engine.holdings_with_metrics_all_accounts):
            transaction_reads.clear()
            price_reads.clear()
            read()
            assert transaction_reads.count(aid) == 1
            assert sum("ZZLEDONCE" in tickers for tickers in price_reads) == 1
    finally:
        _db.soft_delete_account(aid)


@pytest.mark.db
def test_home_assistant_figures_do_not_open_more_connections_for_more_holdings():
    """Every SQLite call releases the GIL, so a response that opens a connection per holding waits a thread-switch interval for each one behind a busy batch job: portfolio-totals took 1-15 s at 01:30 (LR-10)."""
    import time
    from config import BASE_CURRENCY
    from db.helpers import upsert_fx_quote
    from helpers.portfolio_service import persisted_fx_reads

    currency = "CHF" if BASE_CURRENCY != "CHF" else "EUR"
    pair = f"{currency}{BASE_CURRENCY}=X"
    upsert_fx_quote(pair, 0.9, time.time())
    aid_a = create_account("ConnBudgetAccA", "GBP")
    aid_b = create_account("ConnBudgetAccB", "GBP")
    tickers = [f"ZZCB{n}" for n in range(8)]
    conn = None

    def measure():
        def read():
            with persisted_fx_reads():
                portfolio_metrics_engine.portfolio_totals()
                portfolio_metrics_engine.holdings_with_metrics_all_accounts()
        return _connections_during(read)

    try:
        for ticker in tickers:
            _seed_stock_signal(ticker, 10.0, currency)
        for aid, ticker in ((aid_a, tickers[0]), (aid_a, tickers[1]), (aid_b, tickers[2])):
            add_transaction(aid, "Buy", "2026-01-05", ticker=ticker, currency=currency,
                            quantity=1, unit_price=10, exchange_rate=0.9)
        few = measure()
        for aid, ticker in ((aid_a, tickers[3]), (aid_a, tickers[4]), (aid_a, tickers[5]),
                            (aid_b, tickers[6]), (aid_b, tickers[7])):
            add_transaction(aid, "Buy", "2026-01-05", ticker=ticker, currency=currency,
                            quantity=1, unit_price=10, exchange_rate=0.9)
        many = measure()
        assert many == few
    finally:
        from db import database as _db
        _db.soft_delete_account(aid_a)
        _db.soft_delete_account(aid_b)
        _delete_pulse_rows(pair)
        try:
            conn = get_connection()
            conn.executemany("DELETE FROM stock_signals WHERE ticker = ?", [(t,) for t in tickers])
            conn.commit()
        finally:
            if conn:
                conn.close()


@pytest.mark.db
def test_invalidate_portfolio_totals_cache_forces_a_recompute(counted_totals):
    portfolio_metrics_engine.cached_portfolio_totals()
    portfolio_metrics_engine.invalidate_portfolio_totals_cache()
    portfolio_metrics_engine.cached_portfolio_totals()
    assert len(counted_totals) == 2


@pytest.mark.db
def test_cached_portfolio_totals_does_not_cache_a_zero_account_answer(monkeypatch):
    calls = []

    def stub():
        calls.append(1)
        return {"account_count": 0}

    portfolio_metrics_engine.invalidate_portfolio_totals_cache()
    monkeypatch.setattr(portfolio_metrics_engine, "portfolio_totals", stub)
    portfolio_metrics_engine.cached_portfolio_totals()
    portfolio_metrics_engine.cached_portfolio_totals()
    assert len(calls) == 2


@pytest.mark.db
def test_cached_portfolio_totals_bypasses_the_cache_when_the_fingerprint_is_unreadable(counted_totals, monkeypatch):
    monkeypatch.setattr(portfolio_metrics_engine, "_totals_price_fingerprint", lambda: None)
    portfolio_metrics_engine.cached_portfolio_totals()
    portfolio_metrics_engine.cached_portfolio_totals()
    assert len(counted_totals) == 2


@pytest.mark.db
def test_every_ledger_writer_bumps_the_ledger_revision():
    from db import account_store

    def bumped(action):
        before = account_store.ledger_revision()
        action()
        return account_store.ledger_revision() > before

    aid = None

    def make_account():
        nonlocal aid
        aid = account_store.create_account("LedgerRevisionAcc", "GBP")

    assert bumped(make_account)
    txn_id = None

    def add():
        nonlocal txn_id
        txn_id = account_store.add_transaction(aid, "Buy", "2026-01-05", ticker="ZZLEDREV", currency="GBP",
                                             quantity=1, unit_price=10, exchange_rate=1.0)

    assert bumped(add)
    assert bumped(lambda: account_store.update_transaction(txn_id, quantity=2))
    assert bumped(lambda: account_store.update_account(aid, initial_cash=5.0))
    bill_id = None

    def make_bill():
        nonlocal bill_id
        bill_id = account_store.create_treasury_bill(aid, txn_id, "TBILL-LEDREV", 100.0, 99.0, "2026-01-05", "2026-04-05")

    assert bumped(make_bill)
    assert bumped(lambda: account_store.save_treasury_bill_valuation(bill_id, 101.0, 4.0))
    assert bumped(lambda: account_store.close_treasury_bill(bill_id, "2026-04-05", "payout", rolled_into_bill_id=bill_id))
    assert bumped(lambda: account_store.save_treasury_bill_valuation(bill_id, 101.0, 4.0, reopen=True))
    assert bumped(lambda: account_store.delete_treasury_bill(bill_id))
    assert bumped(lambda: account_store.delete_transaction(txn_id))
    assert bumped(lambda: account_store.soft_delete_account(aid))


@pytest.mark.db
def test_snapshot_writers_bump_only_the_snapshot_revision():
    """The nightly snapshot writes many rows while the 01:00-01:35 batch jobs run; counting them as ledger edits made a poll in that window recompute portfolio-totals inline (LR-10)."""
    from db import account_store

    aid = account_store.create_account("SnapshotRevisionAcc", "GBP")
    try:
        for write in (
            lambda: account_store.upsert_value_snapshot(aid, "2026-01-05", 1.0, 1.0, 0.0, 0.0),
            lambda: account_store.replace_value_snapshot_currencies(aid, "2026-01-05", {"GBP": (1.0, 1.0, 1.0)}),
        ):
            ledger_before, snapshot_before = account_store.ledger_revision(), account_store.snapshot_revision()
            write()
            assert account_store.snapshot_revision() > snapshot_before
            assert account_store.ledger_revision() == ledger_before
    finally:
        account_store.soft_delete_account(aid)


@pytest.mark.db
def test_cached_portfolio_totals_serves_the_previous_answer_and_queues_a_refresh_when_a_snapshot_lands(counted_totals, queued_refreshes):
    from db import account_store

    aid = create_account("TotalsCacheSnapshotAcc", "GBP")
    try:
        first = portfolio_metrics_engine.cached_portfolio_totals()
        account_store.upsert_value_snapshot(aid, "2026-01-05", 1.0, 1.0, 0.0, 0.0)
        assert portfolio_metrics_engine.cached_portfolio_totals() == first
        assert len(counted_totals) == 1
        assert len(queued_refreshes) == 1

        assert queued_refreshes[0][1]() is True
        assert len(counted_totals) == 2
        portfolio_metrics_engine.cached_portfolio_totals()
        assert len(counted_totals) == 2
    finally:
        account_store.soft_delete_account(aid)


def _day_pnl_rates(monkeypatch, usd=0.8):
    def rate(currency, **kwargs):
        return {"USD": usd, "GBp": 0.01}.get(currency, 1.0)

    monkeypatch.setattr(accounts_engine, "get_rate_to_base", rate)
    monkeypatch.setattr(portfolio_metrics_engine, "get_rate_to_base", rate)


@pytest.mark.db
def test_account_day_pnl_sums_day_change_times_shares_at_each_quote_currency_rate(monkeypatch):
    _day_pnl_rates(monkeypatch)
    for ticker, price, currency, change in (("ZZDPGBP", 100.0, "GBP", 1.5), ("ZZDPPENCE", 5000.0, "GBp", -50.0), ("ZZDPUSD", 10.0, "USD", 2.0)):
        _seed_stock_signal(ticker, price, currency)
        _seed_market_pulse_cache(ticker, price, change, 1.0)
    aid = create_account("DayPnlMixAcc", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZDPGBP", currency="GBP", quantity=10, unit_price=90, exchange_rate=1.0)
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZDPPENCE", currency="GBP", quantity=2, unit_price=40, exchange_rate=1.0)
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZDPUSD", currency="USD", quantity=3, unit_price=8, exchange_rate=0.8)

    assert portfolio_metrics_engine.account_day_pnl()[aid] == {"day_pnl": 18.8, "unavailable": []}


@pytest.mark.db
def test_day_change_of_an_earlier_session_is_left_out_of_holdings_and_day_pnl(monkeypatch):
    import time
    _day_pnl_rates(monkeypatch)
    _seed_stock_signal("ZZDPOLD", 100.0, "USD")
    _seed_market_pulse_cache("ZZDPOLD", 100.0, -4.0, -3.8)
    _write("UPDATE market_pulse_cache SET last_updated = ? WHERE ticker = 'ZZDPOLD'", (time.time() - 9 * 86400,))
    aid = create_account("DayPnlOldAcc", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZDPOLD", currency="USD", quantity=5, unit_price=90, exchange_rate=0.8)

    row = next(r for r in portfolio_metrics_engine.holdings_with_metrics_all_accounts()["holdings"] if r["account_id"] == aid)
    assert (row["market_change_24h"], row["market_change_pct_24h"]) == (None, None) and row["market_price"] == 100.0
    assert portfolio_metrics_engine.account_day_pnl()[aid] == {"day_pnl": None, "unavailable": ["ZZDPOLD"]}


@pytest.mark.db
def test_account_day_pnl_matches_the_day_change_the_holdings_rows_carry(monkeypatch):
    _day_pnl_rates(monkeypatch)
    _seed_stock_signal("ZZDPSAME", 100.0, "USD")
    _seed_market_pulse_cache("ZZDPSAME", 100.0, -4.0, -3.8)
    aid = create_account("DayPnlSameAcc", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZDPSAME", currency="USD", quantity=5, unit_price=90, exchange_rate=0.8)

    row = next(r for r in portfolio_metrics_engine.holdings_with_metrics_all_accounts()["holdings"] if r["account_id"] == aid)
    expected = round(row["market_change_24h"] * row["shares"] * 0.8, 2)
    assert portfolio_metrics_engine.account_day_pnl()[aid]["day_pnl"] == expected == -16.0


@pytest.mark.db
def test_account_day_pnl_is_null_when_a_position_has_no_day_change_never_a_partial_sum(monkeypatch):
    _day_pnl_rates(monkeypatch)
    _seed_stock_signal("ZZDPOK", 100.0, "GBP")
    _seed_market_pulse_cache("ZZDPOK", 100.0, 1.0, 1.0)
    _seed_stock_signal("ZZDPNOCHANGE", 50.0, "GBP")
    aid = create_account("DayPnlNoChangeAcc", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZDPOK", currency="GBP", quantity=10, unit_price=90, exchange_rate=1.0)
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZDPNOCHANGE", currency="GBP", quantity=4, unit_price=40, exchange_rate=1.0)

    assert portfolio_metrics_engine.account_day_pnl()[aid] == {"day_pnl": None, "unavailable": ["ZZDPNOCHANGE"]}


@pytest.mark.db
def test_account_day_pnl_is_null_when_the_fx_rate_is_unavailable(monkeypatch):
    _day_pnl_rates(monkeypatch, usd=None)
    _seed_stock_signal("ZZDPNOFX", 10.0, "USD")
    _seed_market_pulse_cache("ZZDPNOFX", 10.0, 1.0, 1.0)
    aid = create_account("DayPnlNoFxAcc", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZDPNOFX", currency="USD", quantity=3, unit_price=8, exchange_rate=0.8)

    assert portfolio_metrics_engine.account_day_pnl()[aid] == {"day_pnl": None, "unavailable": ["ZZDPNOFX"]}


@pytest.mark.db
def test_account_day_pnl_of_an_account_without_positions_is_a_real_zero():
    aid = create_account("DayPnlEmptyAcc", "GBP", initial_cash=100.0)

    assert portfolio_metrics_engine.account_day_pnl()[aid] == {"day_pnl": 0.0, "unavailable": []}


def _buy(account_id, ticker):
    add_transaction(account_id, "Buy", "2026-01-05", ticker=ticker, currency="USD", quantity=5, unit_price=10, exchange_rate=1.0)


def _stored(account_id, ticker):
    return get_holding_price_limits_for_ticker(ticker).get(account_id)


@pytest.mark.db
def test_position_target_unknown_account_is_404():
    with pytest.raises(portfolio_metrics_engine.PositionTargetError) as err:
        portfolio_metrics_engine.set_position_target(999999, "ZZPT1", low_limit=1.0)
    assert (err.value.status, err.value.message) == (404, "Account not found.")


@pytest.mark.db
def test_position_target_pension_account_is_400():
    aid = create_account("PtPension", "GBP", account_type="Pension", pension_start_date="2026-01-01", opening_balance_units=1.0)
    with pytest.raises(portfolio_metrics_engine.PositionTargetError) as err:
        portfolio_metrics_engine.position_target_ticker(aid, "ZZPT1")
    assert (err.value.status, err.value.message) == (400, "Position Targets are only available on Trading and Watchlist accounts.")


@pytest.mark.db
def test_position_target_ticker_not_held_is_404_and_nothing_is_stored():
    aid = create_account("PtNotHeld", "USD")
    with pytest.raises(portfolio_metrics_engine.PositionTargetError) as err:
        portfolio_metrics_engine.set_position_target(aid, "ZZPT1", low_limit=1.0)
    assert (err.value.status, err.value.message) == (404, "Ticker is not held in or watched by this account.")
    assert _stored(aid, "ZZPT1") is None


@pytest.mark.db
def test_position_target_ticker_not_watched_is_404():
    with pytest.raises(portfolio_metrics_engine.PositionTargetError) as err:
        portfolio_metrics_engine.position_target_ticker(get_watchlist_account()["id"], "ZZPT1")
    assert err.value.status == 404


@pytest.mark.db
@pytest.mark.parametrize("fields", [{"low_limit": 0}, {"high_limit": -1.0}, {"low_limit": 0.0, "high_limit": 5.0}])
def test_position_target_non_positive_limit_is_400(fields):
    aid = create_account("PtNonPositive", "USD")
    _buy(aid, "ZZPT1")
    with pytest.raises(portfolio_metrics_engine.PositionTargetError) as err:
        portfolio_metrics_engine.set_position_target(aid, "ZZPT1", **fields)
    assert (err.value.status, err.value.message) == (400, "A price limit must be greater than zero; send null to clear it.")
    assert _stored(aid, "ZZPT1") is None


@pytest.mark.db
def test_position_target_low_not_below_high_is_400_also_against_the_stored_limit():
    aid = create_account("PtInverted", "USD")
    _buy(aid, "ZZPT1")
    with pytest.raises(portfolio_metrics_engine.PositionTargetError) as err:
        portfolio_metrics_engine.set_position_target(aid, "ZZPT1", low_limit=9.0, high_limit=9.0)
    assert (err.value.status, err.value.message) == (400, "The low limit must be below the high limit.")
    portfolio_metrics_engine.set_position_target(aid, "ZZPT1", high_limit=10.0)
    with pytest.raises(portfolio_metrics_engine.PositionTargetError) as err:
        portfolio_metrics_engine.set_position_target(aid, "ZZPT1", low_limit=12.0)
    assert err.value.status == 400
    assert _stored(aid, "ZZPT1") == {"low_limit": None, "high_limit": 10.0}


@pytest.mark.db
def test_position_target_success_returns_the_normalised_ticker_and_stores_the_limits():
    aid = create_account("PtOk", "USD")
    _buy(aid, "ZZPT1")
    assert portfolio_metrics_engine.set_position_target(aid, " zzpt1 ", low_limit=8.0, high_limit=12.0) == "ZZPT1"
    assert _stored(aid, "ZZPT1") == {"low_limit": 8.0, "high_limit": 12.0}


@pytest.mark.db
def test_position_target_none_clears_one_limit_and_keeps_the_other():
    aid = create_account("PtClear", "USD")
    _buy(aid, "ZZPT1")
    portfolio_metrics_engine.set_position_target(aid, "ZZPT1", low_limit=8.0, high_limit=12.0)
    portfolio_metrics_engine.set_position_target(aid, "ZZPT1", low_limit=None)
    assert _stored(aid, "ZZPT1") == {"low_limit": None, "high_limit": 12.0}


@pytest.mark.db
def test_position_target_on_a_watched_ticker():
    wl = get_watchlist_account()["id"]
    add_watchlist_item(wl, "ZZPT2")
    assert portfolio_metrics_engine.set_position_target(wl, "zzpt2", low_limit=3.0) == "ZZPT2"
    assert _stored(wl, "ZZPT2") == {"low_limit": 3.0, "high_limit": None}


@pytest.fixture
def counted_holdings(monkeypatch):
    """Wraps the uncached holdings_with_metrics_all_accounts() so cache hits are observable."""
    calls = []
    real = portfolio_metrics_engine.holdings_with_metrics_all_accounts

    def counting():
        calls.append(1)
        return real()

    monkeypatch.setattr(portfolio_metrics_engine, "holdings_with_metrics_all_accounts", counting)
    return calls


def _seed_held_ticker(ticker, name):
    _seed_stock_signal(ticker, 10.0, "GBP", "2026-01-05 10:00:00")
    aid = create_account(name, "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker=ticker, currency="GBP",
                    quantity=1, unit_price=10, exchange_rate=1.0)
    return aid


def _holding_row(ticker):
    return next(r for r in portfolio_metrics_engine.cached_holdings_list()["holdings"] if r["ticker"] == ticker)


def _write(sql, params=()):
    conn = None
    try:
        conn = get_connection()
        conn.execute(sql, params)
        conn.commit()
    finally:
        if conn:
            conn.close()


def _assert_served_stale_then_refreshed(ticker, counted, queued, change, field, expected):
    before = _holding_row(ticker)
    assert len(counted) == 1 and queued == []
    change()
    assert _holding_row(ticker) == before
    assert len(counted) == 1
    assert [key for key, _ in queued] == ["holdings_list"]
    assert queued[0][1]() is True
    assert _holding_row(ticker)[field] == expected
    assert len(counted) == 2 and len(queued) == 1


@pytest.mark.db
def test_cached_holdings_list_cold_start_computes_once_then_reuses(counted_holdings, queued_refreshes):
    _seed_held_ticker("ZZHCOLD", "HoldCacheCold")
    first = portfolio_metrics_engine.cached_holdings_list()
    assert portfolio_metrics_engine.cached_holdings_list() == first
    assert len(counted_holdings) == 1
    assert queued_refreshes == []
    assert any(r["ticker"] == "ZZHCOLD" for r in first["holdings"])


@pytest.mark.db
def test_cached_holdings_list_recomputes_inline_after_a_ledger_write(counted_holdings, queued_refreshes):
    aid = _seed_held_ticker("ZZHLEDGER", "HoldCacheLedger")
    assert _holding_row("ZZHLEDGER")["shares"] == 1
    add_transaction(aid, "Buy", "2026-01-06", ticker="ZZHLEDGER", currency="GBP", quantity=2, unit_price=10, exchange_rate=1.0)
    assert _holding_row("ZZHLEDGER")["shares"] == 3
    assert len(counted_holdings) == 2
    assert queued_refreshes == []


@pytest.mark.db
def test_cached_holdings_list_recomputes_inline_on_a_new_utc_day(counted_holdings, queued_refreshes):
    _seed_held_ticker("ZZHDAY", "HoldCacheDay")
    portfolio_metrics_engine.cached_holdings_list()
    key, computed_at, result = portfolio_metrics_engine._holdings_cache
    portfolio_metrics_engine._holdings_cache = ((key[0], "2000-01-01") + key[2:], computed_at, result)
    portfolio_metrics_engine.cached_holdings_list()
    assert len(counted_holdings) == 2
    assert queued_refreshes == []


@pytest.mark.db
def test_cached_holdings_list_reflects_a_position_target_change_at_once(counted_holdings, queued_refreshes):
    aid = _seed_held_ticker("ZZHLIMIT", "HoldCacheLimit")
    assert _holding_row("ZZHLIMIT")["low_limit"] is None
    portfolio_metrics_engine.set_position_target(aid, "ZZHLIMIT", low_limit=5.0)
    assert _holding_row("ZZHLIMIT")["low_limit"] == 5.0
    assert len(counted_holdings) == 2
    assert queued_refreshes == []


@pytest.mark.db
def test_cached_holdings_list_serves_stale_and_refreshes_when_the_price_changes(counted_holdings, queued_refreshes):
    import time
    _seed_held_ticker("ZZHPRICE", "HoldCachePrice")
    _write("INSERT OR REPLACE INTO market_pulse_cache (ticker, price, last_updated) VALUES ('ZZHPRICE', 10.0, ?)", (time.time(),))
    try:
        _assert_served_stale_then_refreshed(
            "ZZHPRICE", counted_holdings, queued_refreshes,
            lambda: _write("UPDATE market_pulse_cache SET price = 12.0 WHERE ticker = 'ZZHPRICE'"), "market_price", 12.0)
    finally:
        _delete_pulse_rows("ZZHPRICE")


@pytest.mark.db
def test_cached_holdings_list_serves_stale_and_refreshes_when_the_day_change_moves(counted_holdings, queued_refreshes):
    import time
    _seed_held_ticker("ZZHCHG", "HoldCacheChange")
    _write("INSERT OR REPLACE INTO market_pulse_cache (ticker, price, change_pts, change_pct, last_updated) VALUES ('ZZHCHG', 10.0, 1.0, 10.0, ?)", (time.time(),))
    try:
        _assert_served_stale_then_refreshed(
            "ZZHCHG", counted_holdings, queued_refreshes,
            lambda: _write("UPDATE market_pulse_cache SET change_pts = 2.0, change_pct = 20.0 WHERE ticker = 'ZZHCHG'"), "market_change_pct_24h", 20.0)
    finally:
        _delete_pulse_rows("ZZHCHG")


@pytest.mark.db
def test_cached_holdings_list_serves_stale_and_refreshes_when_an_extended_quote_lands(counted_holdings, queued_refreshes):
    import time
    _seed_held_ticker("ZZHEXT", "HoldCacheExt")
    _write("INSERT OR REPLACE INTO market_pulse_cache (ticker, price, last_updated) VALUES ('ZZHEXT', 10.0, ?)", (time.time(),))
    try:
        _assert_served_stale_then_refreshed(
            "ZZHEXT", counted_holdings, queued_refreshes,
            lambda: _write("UPDATE market_pulse_cache SET extended_session = 'pre', extended_change_pct = 1.5, extended_quote_time = ? WHERE ticker = 'ZZHEXT'", (time.time(),)),
            "pre_market_change_pct", 1.5)
    finally:
        _delete_pulse_rows("ZZHEXT")


@pytest.mark.db
def test_cached_holdings_list_serves_stale_and_refreshes_when_stock_signals_change(counted_holdings, queued_refreshes):
    _seed_held_ticker("ZZHSIG", "HoldCacheSignals")
    _assert_served_stale_then_refreshed(
        "ZZHSIG", counted_holdings, queued_refreshes,
        lambda: _write("UPDATE stock_signals SET rsi_14 = 61.0, last_updated = '2026-01-06 10:00:00' WHERE ticker = 'ZZHSIG'"), "rsi", 61.0)


@pytest.mark.db
def test_cached_holdings_list_serves_stale_and_refreshes_when_an_fx_quote_lands(counted_holdings, queued_refreshes):
    import time
    from db.helpers import upsert_fx_quote
    _seed_held_ticker("ZZHFX", "HoldCacheFx")
    portfolio_metrics_engine.cached_holdings_list()
    try:
        upsert_fx_quote("ZZHCFX=X", 0.8, time.time())
        portfolio_metrics_engine.cached_holdings_list()
        assert len(counted_holdings) == 1
        assert [key for key, _ in queued_refreshes] == ["holdings_list"]
        assert queued_refreshes[0][1]() is True
        assert len(counted_holdings) == 2
    finally:
        _delete_pulse_rows("ZZHCFX=X")


@pytest.mark.db
def test_cached_holdings_list_serves_an_expired_answer_then_recomputes_beyond_the_stale_limit(counted_holdings, queued_refreshes, monkeypatch):
    _seed_held_ticker("ZZHAGE", "HoldCacheAge")
    first = portfolio_metrics_engine.cached_holdings_list()
    key, computed_at, result = portfolio_metrics_engine._holdings_cache
    expired = computed_at - portfolio_metrics_engine.PORTFOLIO_TOTALS_CACHE_MAX_AGE_SECONDS - 1
    portfolio_metrics_engine._holdings_cache = (key, expired, result)
    assert portfolio_metrics_engine.cached_holdings_list() == first
    assert len(counted_holdings) == 1
    assert [k for k, _ in queued_refreshes] == ["holdings_list"]
    too_old = computed_at - portfolio_metrics_engine.PORTFOLIO_TOTALS_STALE_MAX_AGE_SECONDS - 1
    portfolio_metrics_engine._holdings_cache = (key, too_old, result)
    portfolio_metrics_engine.cached_holdings_list()
    assert len(counted_holdings) == 2
    assert len(queued_refreshes) == 1


@pytest.mark.db
def test_cached_holdings_list_bypasses_the_cache_when_the_fingerprint_is_unreadable(counted_holdings, monkeypatch):
    _seed_held_ticker("ZZHBYP", "HoldCacheBypass")
    monkeypatch.setattr(portfolio_metrics_engine, "_holdings_fingerprint", lambda: None)
    portfolio_metrics_engine.cached_holdings_list()
    portfolio_metrics_engine.cached_holdings_list()
    assert len(counted_holdings) == 2
    assert portfolio_metrics_engine._holdings_cache is None


def _fail_reads(monkeypatch, *modules):
    def locked():
        raise sqlite3.OperationalError("database is locked")

    for module in modules:
        monkeypatch.setattr(module, "get_connection", locked)


def test_read_failure_is_tracked_only_inside_the_block(monkeypatch):
    _fail_reads(monkeypatch, portfolio_metrics_engine, accounts_engine)
    assert portfolio_metrics_engine._stock_signals_map(["ZZA"]) == {}
    with track_read_failures() as failures:
        assert portfolio_metrics_engine._stock_signals_map(["ZZA"]) == {}
        assert portfolio_metrics_engine._market_pulse_change_map(["ZZA"]) == {}
        assert accounts_engine._price_map_with_quote_epochs(["ZZA"]) == {}
    assert failures == ["stock_signals technicals", "market_pulse_cache changes",
                        "market_pulse_cache prices", "stock_signals prices"]


@pytest.fixture
def held_zz_ticker():
    _seed_stock_signal("ZZDEGRADE", 100.0, "GBP")
    aid = create_account("DegradeAcc", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZDEGRADE", currency="GBP", quantity=10, unit_price=90, exchange_rate=1.0)
    portfolio_metrics_engine.invalidate_portfolio_totals_cache()
    yield "ZZDEGRADE"
    portfolio_metrics_engine.invalidate_portfolio_totals_cache()


@pytest.mark.db
def test_cached_holdings_list_does_not_store_an_answer_built_from_a_failed_read(held_zz_ticker, monkeypatch):
    with monkeypatch.context() as degraded:
        _fail_reads(degraded, accounts_engine)
        answer = portfolio_metrics_engine.cached_holdings_list()
        assert portfolio_metrics_engine._holdings_cache is None
    assert any(h["ticker"] == held_zz_ticker for h in answer["holdings"])
    good = portfolio_metrics_engine.cached_holdings_list()
    assert portfolio_metrics_engine._holdings_cache[2] is good
    assert portfolio_metrics_engine.cached_holdings_list() is good


class _LimitsFailingConnection:
    def __init__(self, conn):
        self._conn = conn

    def cursor(self):
        real = self._conn.cursor()

        class Cursor:
            def execute(self, sql, *args):
                if "FROM holding_price_limits" in sql and "account_id, ticker" in sql:
                    raise sqlite3.OperationalError("database is locked")
                return real.execute(sql, *args)

            def __getattr__(self, name):
                return getattr(real, name)

        return Cursor()

    def __getattr__(self, name):
        return getattr(self._conn, name)


@pytest.mark.db
def test_failed_price_limits_read_makes_the_holdings_build_degraded(held_zz_ticker, monkeypatch, caplog):
    real = account_store.get_connection
    monkeypatch.setattr(account_store, "get_connection", lambda: _LimitsFailingConnection(real()))
    with track_read_failures() as failures:
        assert account_store.get_all_holding_price_limits() == {}
    assert failures == ["holding_price_limits"]
    answer = portfolio_metrics_engine.cached_holdings_list()
    assert any(h["ticker"] == held_zz_ticker for h in answer["holdings"])
    assert portfolio_metrics_engine._holdings_cache is None
    assert "degraded read of holding_price_limits" in caplog.text


class _SqlFailingConnection:
    def __init__(self, conn, fragment):
        self._conn = conn
        self._fragment = fragment

    def cursor(self):
        real = self._conn.cursor()
        fragment = self._fragment

        class Cursor:
            def execute(self, sql, *args):
                if fragment in sql:
                    raise sqlite3.OperationalError("database is locked")
                return real.execute(sql, *args)

            def __getattr__(self, name):
                return getattr(real, name)

        return Cursor()

    def __getattr__(self, name):
        return getattr(self._conn, name)


_ACCOUNT_STORE_READERS = [
    ("accounts", "FROM accounts WHERE deleted_at", lambda aid: account_store.get_accounts(), []),
    ("account", "FROM accounts WHERE id = ?", lambda aid: account_store.get_account(aid), None),
    ("account_transactions", "FROM account_transactions WHERE account_id", lambda aid: account_store.get_transactions(aid), []),
    ("account_transactions", "FROM account_transactions WHERE account_id IN", lambda aid: account_store.get_transactions_by_account([aid])[aid], []),
    ("account_price_history", "FROM account_price_history WHERE account_id", lambda aid: account_store.get_price_history(aid), []),
    ("account_price_history", "FROM account_price_history WHERE account_id", lambda aid: account_store.get_latest_price(aid), None),
    ("account_value_history", "FROM account_value_history WHERE account_id", lambda aid: account_store.get_value_history(aid), []),
    ("account_value_history_currency", "FROM account_value_history_currency WHERE", lambda aid: account_store.get_value_history_currency(aid), []),
    ("treasury_bills", "FROM treasury_bills WHERE", lambda aid: account_store.get_treasury_bill_by_ticker("TBILL-1"), None),
]
_HOLDINGS_READERS = [r for r in _ACCOUNT_STORE_READERS if r[0] in ("accounts", "account_transactions")]


@pytest.mark.db
@pytest.mark.parametrize("source, fragment, read, empty", _ACCOUNT_STORE_READERS, ids=[r[0] for r in _ACCOUNT_STORE_READERS])
def test_failed_account_store_read_is_reported_only_inside_a_tracked_build(held_zz_ticker, monkeypatch, source, fragment, read, empty):
    aid = account_store.get_accounts()[0]["id"]
    real = account_store.get_connection
    monkeypatch.setattr(account_store, "get_connection", lambda: _SqlFailingConnection(real(), fragment))
    assert read(aid) == empty
    with track_read_failures() as failures:
        assert read(aid) == empty
    assert failures == [source]


@pytest.mark.db
@pytest.mark.parametrize("source, fragment", [(r[0], r[1]) for r in _HOLDINGS_READERS], ids=[r[0] for r in _HOLDINGS_READERS])
def test_failed_account_store_read_makes_the_holdings_build_degraded(held_zz_ticker, monkeypatch, caplog, source, fragment):
    real = account_store.get_connection
    monkeypatch.setattr(account_store, "get_connection", lambda: _SqlFailingConnection(real(), fragment))
    portfolio_metrics_engine.cached_holdings_list()
    assert portfolio_metrics_engine._holdings_cache is None
    assert f"degraded read of {source}" in caplog.text


@pytest.mark.db
@pytest.mark.parametrize("source, fragment", [(r[0], r[1]) for r in _ACCOUNT_STORE_READERS if r[0].startswith("account_value_history")],
                         ids=["value history", "currency value history"])
def test_failed_value_history_read_makes_the_totals_build_degraded(held_zz_ticker, monkeypatch, caplog, source, fragment):
    portfolio_metrics_engine.invalidate_portfolio_totals_cache()
    real = account_store.get_connection
    monkeypatch.setattr(account_store, "get_connection", lambda: _SqlFailingConnection(real(), fragment))
    portfolio_metrics_engine.cached_portfolio_totals()
    assert portfolio_metrics_engine._totals_cache is None
    assert f"degraded read of {source}" in caplog.text


@pytest.mark.db
def test_degraded_holdings_build_does_not_replace_a_good_cached_entry(held_zz_ticker, monkeypatch):
    good = portfolio_metrics_engine.cached_holdings_list()
    key = portfolio_metrics_engine._holdings_key()
    _fail_reads(monkeypatch, portfolio_metrics_engine)
    portfolio_metrics_engine._compute_and_store_holdings(key)
    assert portfolio_metrics_engine._holdings_cache[2] is good


@pytest.mark.db
def test_cached_portfolio_totals_does_not_store_an_answer_built_from_a_failed_read(monkeypatch):
    calls = []

    def stub():
        calls.append(1)
        if len(calls) == 1:
            note_read_failure("stock_signals prices")
        return {"account_count": 1, "current_value": float(len(calls))}

    portfolio_metrics_engine.invalidate_portfolio_totals_cache()
    monkeypatch.setattr(portfolio_metrics_engine, "portfolio_totals", stub)
    try:
        assert portfolio_metrics_engine.cached_portfolio_totals()["current_value"] == 1.0
        good = portfolio_metrics_engine.cached_portfolio_totals()
        assert good["current_value"] == 2.0
        assert portfolio_metrics_engine.cached_portfolio_totals() is good
        assert len(calls) == 2
        calls.clear()
        portfolio_metrics_engine._compute_and_store_totals(portfolio_metrics_engine._totals_key())
        assert portfolio_metrics_engine._totals_cache[2] is good
    finally:
        portfolio_metrics_engine.invalidate_portfolio_totals_cache()


@pytest.mark.db
def test_refresh_portfolio_totals_reports_a_degraded_build_as_failed(monkeypatch):
    def stub():
        note_read_failure("stock_signals prices")
        return {"account_count": 1, "current_value": 1.0}

    portfolio_metrics_engine.invalidate_portfolio_totals_cache()
    monkeypatch.setattr(portfolio_metrics_engine, "portfolio_totals", stub)
    try:
        assert portfolio_metrics_engine.refresh_portfolio_totals() is False
        assert portfolio_metrics_engine._totals_cache is None
        monkeypatch.setattr(portfolio_metrics_engine, "portfolio_totals", lambda: {"account_count": 1, "current_value": 2.0})
        assert portfolio_metrics_engine.refresh_portfolio_totals() is True
    finally:
        portfolio_metrics_engine.invalidate_portfolio_totals_cache()


@pytest.mark.db
def test_account_inputs_read_together_equal_those_read_one_by_one():
    from db import database as _db

    _seed_stock_signal("ZZTOGA", 12.0, "GBP")
    _seed_stock_signal("ZZTOGB", 7.0, "GBP")
    ids = [create_account(name, "GBP", initial_cash=500.0) for name in ("TogetherA", "TogetherB", "TogetherEmpty")]
    try:
        for aid, day, ticker in ((ids[0], "2026-01-06", "ZZTOGA"), (ids[0], "2026-01-05", "ZZTOGB"), (ids[1], "2026-01-05", "ZZTOGB")):
            add_transaction(aid, "Buy", day, ticker=ticker, currency="GBP", quantity=3, unit_price=10, exchange_rate=1.0)
        together = accounts_engine.read_account_inputs([a for a in accounts_engine.get_accounts() if a["id"] in ids])
        for aid in ids:
            alone = accounts_engine.AccountInputs(aid)
            assert (together[aid].account, together[aid].transactions, together[aid].ledger, together[aid].prices) == (alone.account, alone.transactions, alone.ledger, alone.prices)
        assert set(together[ids[1]].prices) == {"ZZTOGB"} and together[ids[2]].prices == {}
    finally:
        for aid in ids:
            _db.soft_delete_account(aid)


@pytest.mark.db
def test_a_failed_live_price_read_still_returns_the_nightly_price(monkeypatch):
    _seed_stock_signal("ZZFIRSTFAIL", 12.0, "GBP")
    opened = []
    real_connection = accounts_engine.get_connection

    class _FirstQueryFails:
        def __init__(self):
            self.conn, self.queries, self.closed = real_connection(), 0, False

        def cursor(self):
            self.queries += 1
            if self.queries == 1:
                raise RuntimeError("market_pulse_cache unreadable")
            return self.conn.cursor()

        def close(self):
            self.closed = True
            self.conn.close()

    monkeypatch.setattr(accounts_engine, "get_connection", lambda: (opened.append(_FirstQueryFails()), opened[-1])[1])
    with track_read_failures() as failures:
        assert accounts_engine.current_price_map(["ZZFIRSTFAIL"]) == {"ZZFIRSTFAIL": (12.0, "GBP")}
    assert "market_pulse_cache prices" in failures
    assert [(conn.queries, conn.closed) for conn in opened] == [(2, True)]
