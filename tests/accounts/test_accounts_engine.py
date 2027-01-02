import shutil
import time
import sqlite3
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from accounts import accounts_engine, ledger_price_history, portfolio_metrics_engine
from db.database import (
    get_connection,
    create_account,
    add_transaction,
)

pytestmark = pytest.mark.restore_tables("asset_profiles", "watchlist_target_changes", "account_benchmark_tickers", "account_history_state", "account_performance_cache", "account_price_history", "account_transactions", "account_value_history", "account_value_history_currency", "market_pulse_cache", "scheduler_run_log", "stock_signals", "system_notifications", "treasury_bills")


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


@pytest.mark.db
def test_average_cost_basis_in_base_currency():
    aid = create_account("AvgCost", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZAPL", company_name="Apple",
                    currency="USD", quantity=10, unit_price=200, exchange_rate=0.80)

    holdings = accounts_engine.derive_account_holdings(aid)
    assert "ZZAPL" in holdings
    h = holdings["ZZAPL"]
    assert h["global_shares"] == 10
    assert h["global_buy_price"] == 160.0          # 200 USD * 0.80 → base
    assert h["accounts"][0]["id"] == f"acct:{aid}"
    assert h["accounts"][0]["total_investment"] == 1600.0


@pytest.mark.db
def test_eur_transaction_converts_to_base():
    aid = create_account("EurAcc", "GBP")
    add_transaction(aid, "Buy", "2026-02-01", ticker="ZZSAP", company_name="SAP",
                    currency="EUR", quantity=5, unit_price=100, exchange_rate=0.85)

    holdings = accounts_engine.derive_account_holdings(aid)
    assert holdings["ZZSAP"]["global_buy_price"] == 85.0      # 100 EUR * 0.85
    assert holdings["ZZSAP"]["accounts"][0]["total_investment"] == 425.0


@pytest.mark.db
def test_gbp_pence_holding():
    aid = create_account("PenceAcc", "GBP")
    add_transaction(aid, "Buy", "2026-01-10", ticker="ZZGBX", company_name="Tesco",
                    currency="GBp", quantity=100, unit_price=250, exchange_rate=0.01,
                    price_in_pence=True)

    h = accounts_engine.derive_account_holdings(aid)["ZZGBX"]
    assert h["price_in_pence"] is True
    assert h["global_buy_price"] == 2.5            # 250 pence * 0.01 → £2.50
    assert h["accounts"][0]["total_investment"] == 250.0


@pytest.mark.db
def test_partial_sell_realizes_pnl_and_reduces_basis():
    aid = create_account("PartialSell", "GBP")
    add_transaction(aid, "Buy", "2026-01-01", ticker="ZZPRT", currency="GBP",
                    quantity=10, unit_price=100, exchange_rate=1.0)
    add_transaction(aid, "Sell", "2026-02-01", ticker="ZZPRT", currency="GBP",
                    quantity=4, unit_price=150, exchange_rate=1.0)

    holdings = accounts_engine.derive_account_holdings(aid)
    assert holdings["ZZPRT"]["global_shares"] == 6
    assert holdings["ZZPRT"]["global_buy_price"] == 100.0         # avg cost unchanged
    assert holdings["ZZPRT"]["accounts"][0]["total_investment"] == 600.0

    closed = accounts_engine.closed_positions(aid)
    row = next(c for c in closed if c["ticker"] == "ZZPRT")
    assert row["sold_qty"] == 4
    assert row["remaining_qty"] == 6
    assert row["realized_pnl"] == 200.0            # 4 * (150 - 100)


@pytest.mark.db
def test_fully_sold_ticker_drops_from_holdings_appears_closed():
    aid = create_account("FullSell", "GBP")
    add_transaction(aid, "Buy", "2026-01-01", ticker="ZZFULL", currency="GBP",
                    quantity=10, unit_price=100, exchange_rate=1.0)
    add_transaction(aid, "Sell", "2026-03-01", ticker="ZZFULL", currency="GBP",
                    quantity=10, unit_price=130, exchange_rate=1.0)

    holdings = accounts_engine.derive_account_holdings(aid)
    assert "ZZFULL" not in holdings

    closed = accounts_engine.closed_positions(aid)
    row = next(c for c in closed if c["ticker"] == "ZZFULL")
    assert row["remaining_qty"] == 0
    assert row["sold_qty"] == 10
    assert row["realized_pnl"] == 300.0            # 10 * (130 - 100)

    assert accounts_engine.account_summary(aid)["realized_pnl"] == 300.0


@pytest.mark.db
def test_cash_balance_across_all_transaction_types():
    aid = create_account("CashAcc", "GBP", initial_cash=1000.0)
    add_transaction(aid, "Cash", "2026-01-01", unit_price=500)                                   # +500
    add_transaction(aid, "Buy", "2026-01-02", ticker="ZZCSH", currency="GBP",
                    quantity=10, unit_price=50, fee=2, exchange_rate=1.0)                          # -502
    add_transaction(aid, "Sell", "2026-01-03", ticker="ZZCSH", currency="GBP",
                    quantity=5, unit_price=60, fee=1, exchange_rate=1.0)                           # +299
    add_transaction(aid, "Dividend", "2026-01-04", ticker="ZZCSH", unit_price=20)                 # +20
    add_transaction(aid, "Interest", "2026-01-05", unit_price=5)                                  # +5
    add_transaction(aid, "Fee", "2026-01-06", unit_price=3)                                       # -3

    assert accounts_engine.cash_balance(aid) == 1319.0


@pytest.mark.db
def test_cash_balance_fee_in_own_currency_independent_of_trade_rate():
    """Regression: a fee billed in a different currency than the trade itself (e.g. an FX spread
    fee already quoted in base currency on a USD trade) must convert at its own rate, not the
    trade's exchange_rate — previously `fee * trade_exchange_rate` silently mis-converted it."""
    aid = create_account("FeeCcy", "GBP", initial_cash=1000.0)
    add_transaction(aid, "Buy", "2026-01-02", ticker="ZZFEE", currency="USD",
                     quantity=10, unit_price=100, exchange_rate=0.75,
                     fee=1.54, fee_currency="GBP", fee_exchange_rate=1.0)

    # gross = 10 * 100 * 0.75 = 750 GBP; fee_base = 1.54 * 1.0 = 1.54 GBP (not 1.54 * 0.75)
    assert accounts_engine.cash_balance(aid) == 1000.0 - 750.0 - 1.54


@pytest.mark.db
def test_cash_balance_fee_currency_defaults_to_trade_currency_when_unset():
    """Pre-migration rows have fee_exchange_rate = NULL — must fall back to the trade's own rate,
    identical to behaviour before fee_currency/fee_exchange_rate existed."""
    aid = create_account("FeeCcyDefault", "GBP", initial_cash=1000.0)
    add_transaction(aid, "Buy", "2026-01-02", ticker="ZZFEE2", currency="USD",
                     quantity=10, unit_price=100, exchange_rate=0.75, fee=2.0)

    assert accounts_engine.cash_balance(aid) == 1000.0 - 750.0 - (2.0 * 0.75)


@pytest.mark.db
def test_update_cash_flag_excludes_transaction_from_cash_but_not_holdings():
    aid = create_account("NoCashImpact", "GBP", initial_cash=1000.0)
    add_transaction(aid, "Buy", "2026-01-02", ticker="ZZNCB", currency="GBP",
                    quantity=4, unit_price=25, exchange_rate=1.0, update_cash=False)

    assert accounts_engine.cash_balance(aid) == 1000.0          # cash untouched
    assert accounts_engine.derive_account_holdings(aid)["ZZNCB"]["global_shares"] == 4


@pytest.mark.db
def test_account_summary_equity_dividend_interest():
    _seed_stock_signal("ZZEQT", 180.0, "GBP")
    aid = create_account("SummaryAcc", "GBP")
    add_transaction(aid, "Buy", "2026-01-02", ticker="ZZEQT", currency="GBP",
                    quantity=10, unit_price=160, exchange_rate=1.0)
    add_transaction(aid, "Dividend", "2026-01-03", ticker="ZZEQT", unit_price=25)
    add_transaction(aid, "Interest", "2026-01-04", unit_price=10)

    summary = accounts_engine.account_summary(aid)
    assert summary["equity_value"] == 1800.0       # 10 * 180 GBP
    assert summary["dividend"] == 25.0
    assert summary["interest"] == 10.0
    assert summary["activity_count"] == 3


def test_read_portfolio_json_skips_file_when_ghostfolio_disabled(monkeypatch, tmp_path):
    portfolio_path = tmp_path / "portfolio.json"
    portfolio_path.write_text('{"foo": {"ticker": "ZZSTL"}}')
    monkeypatch.setattr(accounts_engine, "PORTFOLIO_PATH", portfolio_path)
    monkeypatch.setattr(accounts_engine, "load_config", lambda: {"GHOSTFOLIO_ENABLED": False})

    assert accounts_engine._read_portfolio_json() == {}


def test_read_portfolio_json_reads_file_when_ghostfolio_enabled(monkeypatch, tmp_path):
    portfolio_path = tmp_path / "portfolio.json"
    portfolio_path.write_text('{"foo": {"ticker": "ZZSTL"}}')
    monkeypatch.setattr(accounts_engine, "PORTFOLIO_PATH", portfolio_path)
    monkeypatch.setattr(accounts_engine, "load_config", lambda: {"GHOSTFOLIO_ENABLED": True})

    assert accounts_engine._read_portfolio_json() == {"foo": {"ticker": "ZZSTL"}}


@pytest.mark.db
def test_get_combined_holdings_sums_ghostfolio_and_builtin(monkeypatch):
    ghost = {
        "merge_co": {
            "ticker": "ZZMRG", "price_in_pence": False,
            "global_shares": 5.0, "global_buy_price": 160.0,
            "accounts": [{"id": "gf-1", "name": "FreeTrade", "shares": 5.0,
                          "buy_price": 160.0, "total_investment": 800.0}],
        },
        "ghost_only": {
            "ticker": "ZZGHO", "price_in_pence": False,
            "global_shares": 2.0, "global_buy_price": 50.0,
            "accounts": [{"id": "gf-1", "name": "FreeTrade", "shares": 2.0,
                          "buy_price": 50.0, "total_investment": 100.0}],
        },
    }
    monkeypatch.setattr(accounts_engine, "_read_portfolio_json", lambda: ghost)

    aid = create_account("MergeAcc", "GBP")
    add_transaction(aid, "Buy", "2026-01-02", ticker="ZZMRG", currency="GBP",
                    quantity=10, unit_price=160, exchange_rate=1.0)
    add_transaction(aid, "Buy", "2026-01-02", ticker="ZZDBO", currency="GBP",
                    quantity=3, unit_price=20, exchange_rate=1.0)

    combined = accounts_engine.get_combined_holdings()

    assert combined["ZZMRG"]["global_shares"] == 15            # 5 ghost + 10 built-in
    assert combined["ZZMRG"]["global_buy_price"] == 160.0      # (800 + 1600) / 15
    assert len(combined["ZZMRG"]["accounts"]) == 2
    assert {a["id"] for a in combined["ZZMRG"]["accounts"]} == {"gf-1", f"acct:{aid}"}
    assert combined["ZZGHO"]["global_shares"] == 2.0           # ghost-only survives
    assert combined["ZZDBO"]["global_shares"] == 3.0           # built-in-only survives


@pytest.mark.db
def test_derive_account_holdings_all_accounts_excludes_non_trading_types():
    trading_aid = create_account("TradingAcc", "GBP", account_type="Trading")
    house_aid = create_account("HouseAcc", "GBP", account_type="House")
    add_transaction(trading_aid, "Buy", "2026-01-02", ticker="ZZTRD", currency="GBP",
                    quantity=4, unit_price=50, exchange_rate=1.0)
    add_transaction(house_aid, "Buy", "2026-01-02", ticker="ZZHSE", currency="GBP",
                    quantity=1, unit_price=300000, exchange_rate=1.0)

    all_holdings = accounts_engine.derive_account_holdings(None)
    assert "ZZTRD" in all_holdings
    assert "ZZHSE" not in all_holdings

    house_only = accounts_engine.derive_account_holdings(house_aid)
    assert "ZZHSE" in house_only


@pytest.mark.db
def test_fx_rate_on_date_base_and_pence_shortcuts():
    assert accounts_engine.BASE_CURRENCY == "GBP"
    assert accounts_engine.fx_rate_on_date("GBP", "2026-01-01") == 1.0
    assert accounts_engine.fx_rate_on_date("", "2026-01-01") == 1.0
    assert accounts_engine.fx_rate_on_date("GBp", "2026-01-01") == 0.01


@pytest.mark.db
def test_fx_rate_on_date_historical_lookup(monkeypatch):
    idx = pd.to_datetime(["2026-01-02", "2026-01-05", "2026-01-09"])
    close = pd.Series([1.10, 1.12, 1.15], index=idx)
    requested = []
    monkeypatch.setattr(accounts_engine, "cached_fx_close", lambda pair: requested.append(pair) or close)
    monkeypatch.setattr(accounts_engine.yahoo_engine, "get_price_history", lambda *a, **k: pytest.fail("the cached history covers the date"))
    assert accounts_engine.fx_rate_on_date("EUR", "2026-01-06") == 1.12   # last close on/before date
    assert requested == ["EURGBP=X"]


@pytest.mark.db
def test_fx_rate_on_date_falls_back_to_five_year_history_for_dates_before_the_cache(monkeypatch):
    cached = pd.Series([1.20], index=pd.to_datetime(["2025-06-02"]))
    deep = pd.DataFrame({"Close": [1.05, 1.07]}, index=pd.to_datetime(["2023-03-01", "2023-03-02"]))
    calls = []
    monkeypatch.setattr(accounts_engine, "cached_fx_close", lambda pair: cached)
    monkeypatch.setattr(
        accounts_engine.yahoo_engine, "get_price_history",
        lambda tickers, period="5y", interval="1d": calls.append(period) or {"EURGBP=X": deep},
    )
    assert accounts_engine.fx_rate_on_date("EUR", "2023-03-02") == 1.07
    assert calls == ["5y"]


@pytest.mark.db
def test_fx_rate_on_date_past_date_without_history_is_unavailable_not_live_or_1_0(monkeypatch):
    monkeypatch.setattr(accounts_engine, "cached_fx_close", lambda pair: None)
    monkeypatch.setattr(accounts_engine.yahoo_engine, "get_price_history", lambda tickers, period="5y", interval="1d": {})
    monkeypatch.setattr(accounts_engine, "get_rate_to_base", lambda currency: 0.9)
    assert accounts_engine.fx_rate_on_date("EUR", "2026-01-06") is None


@pytest.mark.db
def test_fx_rate_on_date_history_ending_long_before_the_date_is_unavailable(monkeypatch):
    series = pd.Series([1.10], index=pd.to_datetime(["2025-06-02"]))
    monkeypatch.setattr(accounts_engine, "cached_fx_close", lambda pair: series)
    monkeypatch.setattr(
        accounts_engine.yahoo_engine, "get_price_history",
        lambda tickers, period="5y", interval="1d": {"EURGBP=X": series.to_frame("Close")},
    )
    assert accounts_engine.fx_rate_on_date("EUR", "2026-01-06") is None


@pytest.mark.db
def test_fx_rate_on_date_a_failing_cache_read_still_tries_the_deep_history(monkeypatch):
    def broken(pair):
        raise RuntimeError("parquet unreadable")

    deep = pd.DataFrame({"Close": [1.30]}, index=pd.to_datetime(["2026-01-05"]))
    monkeypatch.setattr(accounts_engine, "cached_fx_close", broken)
    monkeypatch.setattr(accounts_engine.yahoo_engine, "get_price_history", lambda tickers, period="5y", interval="1d": {"EURGBP=X": deep})
    assert accounts_engine.fx_rate_on_date("EUR", "2026-01-06") == 1.30


@pytest.mark.db
def test_run_account_value_snapshot_job_runner_is_wired():
    """scheduling.scheduler_jobs.run_account_value_snapshot must actually call accounts_engine.snapshot_all_accounts —
    a regression guard for the job runner's import wiring, not just the engine function in isolation."""
    from scheduling import scheduler_jobs
    aid = create_account("JobRunnerWiringAcc", "GBP", initial_cash=42.0)
    scheduler_jobs.run_account_value_snapshot()

    from db.database import get_value_history
    history = get_value_history(aid)
    assert history, "run_account_value_snapshot did not write a snapshot row"
    assert history[-1]["cash_value"] == 42.0


@pytest.mark.db
@pytest.mark.parametrize("note, level", [(None, "info"), ("Old prices: 3 of 4 holdings.", "warning")])
def test_account_value_snapshot_message_says_when_its_prices_are_old(monkeypatch, note, level):
    from scheduling import scheduler_jobs
    sent = []
    monkeypatch.setattr(scheduler_jobs, "held_price_note", lambda: note)
    monkeypatch.setattr(scheduler_jobs, "snapshot_all_accounts", lambda scheduled: 2)
    monkeypatch.setattr(scheduler_jobs, "notify", lambda source, kind, text, level: sent.append((kind, text, level)))
    scheduler_jobs.run_account_value_snapshot()
    assert sent == [("Success", "Account Value Snapshot completed: 2 account(s) updated." + (f" {note}" if note else ""), level)]


@pytest.mark.db
def test_run_account_value_snapshot_also_refreshes_performance_cache():
    """The nightly snapshot job must also refresh account_performance_cache in the same run —
    otherwise period-return baselines stay frozen at the last cron tick (~21:59 UTC) until the
    07:00 UTC window reopens, which is stale data an always-polling HA integration would surface."""
    from scheduling import scheduler_jobs
    from db.database import get_performance_cache
    aid = create_account("SnapshotAlsoRefreshesCacheAcc", "GBP", initial_cash=99.0)
    scheduler_jobs.run_account_value_snapshot()

    performance = get_performance_cache(aid)
    assert performance is not None, "run_account_value_snapshot did not populate account_performance_cache"


@pytest.mark.db
def test_run_account_value_snapshot_queues_a_portfolio_totals_refresh(monkeypatch):
    """The snapshot bumps the ledger revision many times, so the first Home Assistant poll after it would
    recompute portfolio-totals inline, in the middle of the 01:00-01:35 batch window (LR-10)."""
    from scheduling import scheduler_jobs
    queued = []
    monkeypatch.setattr(scheduler_jobs, "queue_portfolio_totals_refresh", lambda: queued.append(1))
    create_account("SnapshotQueuesTotalsAcc", "GBP", initial_cash=7.0)
    scheduler_jobs.run_account_value_snapshot()
    assert queued == [1]


@pytest.mark.db
def test_run_account_value_snapshot_does_not_queue_a_refresh_when_the_snapshot_fails(monkeypatch):
    from scheduling import scheduler_jobs
    queued = []
    monkeypatch.setattr(scheduler_jobs, "queue_portfolio_totals_refresh", lambda: queued.append(1))
    monkeypatch.setattr(scheduler_jobs, "snapshot_all_accounts", lambda scheduled=True: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(scheduler_jobs, "notify", lambda *a, **k: None)
    with pytest.raises(RuntimeError):
        scheduler_jobs.run_account_value_snapshot()
    assert queued == []


@pytest.mark.db
def test_account_figures_are_identical_with_and_without_shared_inputs():
    _seed_stock_signal("ZZINPUTS", 12.0, "GBP")
    aid = create_account("SharedInputsAcc", "GBP", initial_cash=1000.0)
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZINPUTS", currency="GBP",
                    quantity=20, unit_price=10, exchange_rate=1.0)
    add_transaction(aid, "Sell", "2026-01-20", ticker="ZZINPUTS", currency="GBP",
                    quantity=5, unit_price=11, exchange_rate=1.0)
    add_transaction(aid, "Dividend", "2026-02-01", ticker="ZZINPUTS", currency="GBP",
                    quantity=1, unit_price=3, exchange_rate=1.0)

    inputs = accounts_engine.AccountInputs(aid)
    assert accounts_engine.cash_balance(aid, inputs) == accounts_engine.cash_balance(aid)
    assert accounts_engine.total_value(aid, inputs) == accounts_engine.total_value(aid)
    assert accounts_engine.account_summary(aid, inputs) == accounts_engine.account_summary(aid)
    assert accounts_engine.holdings_with_market_value(aid, inputs) == accounts_engine.holdings_with_market_value(aid)
    assert accounts_engine.derive_account_holdings(aid, inputs) == accounts_engine.derive_account_holdings(aid)


@pytest.mark.db
def test_shared_inputs_read_the_account_ledger_and_prices_once(monkeypatch):
    _seed_stock_signal("ZZONCE", 12.0, "GBP")
    aid = create_account("SharedInputsOnceAcc", "GBP", initial_cash=1000.0)
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZONCE", currency="GBP",
                    quantity=20, unit_price=10, exchange_rate=1.0)
    reads = {"account": 0, "transactions": 0, "prices": 0}
    real_account, real_transactions, real_prices = (
        accounts_engine.get_account, accounts_engine.get_transactions, accounts_engine.current_price_map,
    )

    def counted(name, real):
        def wrapper(*args, **kwargs):
            reads[name] += 1
            return real(*args, **kwargs)
        return wrapper

    monkeypatch.setattr(accounts_engine, "get_account", counted("account", real_account))
    monkeypatch.setattr(accounts_engine, "get_transactions", counted("transactions", real_transactions))
    monkeypatch.setattr(accounts_engine, "current_price_map", counted("prices", real_prices))

    inputs = accounts_engine.AccountInputs(aid)
    accounts_engine.cash_balance(aid, inputs)
    accounts_engine.total_value(aid, inputs)
    accounts_engine.account_summary(aid, inputs)
    accounts_engine.holdings_with_market_value(aid, inputs)
    accounts_engine.derive_account_holdings(aid, inputs)
    assert reads == {"account": 1, "transactions": 1, "prices": 1}


@pytest.mark.db
def test_shared_inputs_for_a_missing_account_match_the_standalone_answers():
    inputs = accounts_engine.AccountInputs(999999)
    assert accounts_engine.cash_balance(999999, inputs) == 0.0
    assert accounts_engine.total_value(999999, inputs) is None
    assert accounts_engine.account_summary(999999, inputs) == {}
    assert accounts_engine.holdings_with_market_value(999999, inputs) == []
    assert accounts_engine.derive_account_holdings(999999, inputs) == {}


@pytest.mark.db
def test_run_account_performance_refresh_job_runner_is_wired():
    """scheduling.scheduler_jobs.run_account_performance_refresh_job must actually call
    accounts_engine.refresh_all_trading_performance_caches — a regression guard for the job
    runner's import wiring, not just the engine function in isolation."""
    from scheduling import scheduler_jobs
    from db.database import get_performance_cache
    aid = create_account("PerfRefreshWiringAcc", "GBP", initial_cash=100.0)
    scheduler_jobs.run_account_performance_refresh_job()

    performance = get_performance_cache(aid)
    assert performance is not None, "run_account_performance_refresh_job did not populate account_performance_cache"
    assert performance["total_value"] == 100.0


@pytest.mark.db
def test_run_account_scraper_job_runner_is_wired():
    """scheduling.scheduler_jobs._run_account_scraper_job must actually call account_scraper_engine.run_scrape_for_account
    (which persists the scraped price) and then accounts_engine.resnapshot_account — a regression guard for
    the runner's import wiring, not just the engine functions in isolation."""
    from unittest.mock import patch
    from scheduling import scheduler_jobs
    from db.database import update_account
    aid = create_account("ScraperJobRunnerWiringAcc", "GBP", account_type="House")
    update_account(aid, scraper_url="https://example.test/x.html", scraper_selector="#gf-price")

    with patch("accounts.account_scraper_engine._fetch_body", return_value='<div id="gf-price">123456.0</div>'):
        scheduler_jobs._run_account_scraper_job(aid)

    from db.database import get_value_history
    history = get_value_history(aid)
    assert history, "_run_account_scraper_job did not trigger a resnapshot"
    assert history[-1]["equity_value"] == 123456.0


@pytest.mark.db
def test_holdings_with_market_value_allocation_sums_to_100():
    _seed_stock_signal("ZZHMV1", 100.0, "GBP")
    _seed_stock_signal("ZZHMV2", 50.0, "GBP")
    aid = create_account("HoldingsValAcc", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZHMV1", currency="GBP",
                     quantity=10, unit_price=80, exchange_rate=1.0)
    add_transaction(aid, "Buy", "2026-01-06", ticker="ZZHMV2", currency="GBP",
                     quantity=4, unit_price=40, exchange_rate=1.0)

    rows = accounts_engine.holdings_with_market_value(aid)
    by_ticker = {r["ticker"]: r for r in rows}
    assert by_ticker["ZZHMV1"]["market_value"] == 1000.0          # 10 * 100
    assert by_ticker["ZZHMV2"]["market_value"] == 200.0            # 4 * 50
    assert by_ticker["ZZHMV1"]["first_activity"] == "2026-01-05"
    assert round(sum(r["allocation_pct"] for r in rows), 1) == 100.0
    assert by_ticker["ZZHMV1"]["performance_pct"] == 25.0          # (1000/800 - 1) * 100
    assert by_ticker["ZZHMV1"]["currency"] == "GBP"


@pytest.mark.db
def test_holdings_with_market_value_empty_account_returns_empty_list():
    aid = create_account("NoHoldingsAcc", "GBP")
    assert accounts_engine.holdings_with_market_value(aid) == []


@pytest.mark.db
def test_holdings_with_market_value_flags_priced_at_cost_when_no_price_data():
    """A holding with no stock_signals row (no Parquet/price fetched yet) must be flagged
    priced_at_cost=True and valued at cost basis — this is the exact ISA/XUKX.L bug scenario."""
    aid = create_account("NoPriceDataAcc", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZNOPRICE", currency="GBP",
                     quantity=10, unit_price=80, exchange_rate=1.0)

    rows = accounts_engine.holdings_with_market_value(aid)
    row = next(r for r in rows if r["ticker"] == "ZZNOPRICE")
    assert row["priced_at_cost"] is True
    assert row["market_value"] == row["total_investment"] == 800.0


@pytest.mark.db
def test_holdings_with_market_value_priced_at_cost_false_when_priced():
    _seed_stock_signal("ZZPRICED", 100.0, "GBP")
    aid = create_account("PricedAcc", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZPRICED", currency="GBP",
                     quantity=10, unit_price=80, exchange_rate=1.0)

    rows = accounts_engine.holdings_with_market_value(aid)
    row = next(r for r in rows if r["ticker"] == "ZZPRICED")
    assert row["priced_at_cost"] is False


@pytest.mark.db
def test_stale_pricing_warning_none_when_all_holdings_priced():
    _seed_stock_signal("ZZALLPRICED", 100.0, "GBP")
    aid = create_account("AllPricedAcc", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZALLPRICED", currency="GBP",
                     quantity=10, unit_price=80, exchange_rate=1.0)

    rows = accounts_engine.holdings_with_market_value(aid)
    assert accounts_engine.stale_pricing_warning(rows) is None


@pytest.mark.db
def test_stale_pricing_warning_names_unpriced_tickers():
    aid = create_account("WarnAcc", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZWARN1", currency="GBP",
                     quantity=10, unit_price=80, exchange_rate=1.0)

    rows = accounts_engine.holdings_with_market_value(aid)
    warning = accounts_engine.stale_pricing_warning(rows)
    assert warning is not None
    assert "ZZWARN1" in warning
    assert "1 holding" in warning
    assert warning.endswith("after the next Quantamental Analysis Engine run.")

    with patch("scheduling.scheduler_engine.next_run_text", return_value="2026-01-06 21:20 GMT"):
        assert accounts_engine.stale_pricing_warning(rows).endswith("run (2026-01-06 21:20 GMT).")


@pytest.mark.db
def test_market_values_for_xray_single_account():
    _seed_stock_signal("ZZXR1", 100.0, "GBP")
    aid = create_account("XrayAcc", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZXR1", currency="GBP",
                     quantity=10, unit_price=80, exchange_rate=1.0)

    rows = accounts_engine.market_values_for_xray(aid)
    row = next(r for r in rows if r["ticker"] == "ZZXR1")
    assert row["market_value"] == 1000.0
    assert row["total_investment"] == 800.0
    assert row["priced_at_cost"] is False


@pytest.mark.db
def test_market_values_for_xray_none_merges_all_trading_accounts():
    _seed_stock_signal("ZZXR2", 50.0, "GBP")
    a1 = create_account("XrayAcc1", "GBP")
    a2 = create_account("XrayAcc2", "GBP")
    add_transaction(a1, "Buy", "2026-01-05", ticker="ZZXR2", currency="GBP",
                     quantity=10, unit_price=40, exchange_rate=1.0)
    add_transaction(a2, "Buy", "2026-01-06", ticker="ZZXR2", currency="GBP",
                     quantity=5, unit_price=40, exchange_rate=1.0)

    rows = accounts_engine.market_values_for_xray(None)
    row = next(r for r in rows if r["ticker"] == "ZZXR2")
    assert row["total_investment"] == 600.0   # 400 + 200 summed across both accounts
    assert row["market_value"] == 750.0       # (10 + 5) shares * 50


@pytest.mark.db
def test_market_values_for_xray_empty_account_returns_empty_list():
    aid = create_account("XrayEmptyAcc", "GBP")
    assert accounts_engine.market_values_for_xray(aid) == []


@pytest.mark.db
def test_snapshot_all_accounts_writes_row_per_account():
    _seed_stock_signal("ZZSNAP", 120.0, "GBP")
    aid = create_account("SnapshotAcc", "GBP", initial_cash=500.0)
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZSNAP", currency="GBP",
                     quantity=5, unit_price=100, exchange_rate=1.0)

    accounts_engine.snapshot_all_accounts()

    from db.database import get_value_history
    history = get_value_history(aid)
    assert history, "expected at least one snapshot row"
    today = history[-1]
    assert today["equity_value"] == 600.0       # 5 * 120
    assert today["cash_value"] == 0.0            # 500 - 500 spent on the buy
    assert today["total_value"] == 600.0


@pytest.mark.db
def test_snapshot_all_accounts_unscheduled_labels_today_not_yesterday():
    """The Settings 'Run Now' trigger (scheduled=False) produces a live intraday snapshot for
    today, not a reconstruction of last night's close -- it must not get the same today-1 label
    as the real nightly job, or a manual run mid-day mislabels a still-forming price as an
    official prior close (the bug behind the 1-day tile reading ~0 right after clicking Run Now)."""
    from datetime import datetime, timezone

    aid = create_account("SnapshotUnscheduledAcc", "GBP", initial_cash=250.0)
    accounts_engine.snapshot_all_accounts(scheduled=False)

    today_str = datetime.now(timezone.utc).date().isoformat()
    history = accounts_engine.get_value_history(aid)
    assert any(row["snapshot_date"] == today_str for row in history)


@pytest.mark.db
def test_snapshot_all_accounts_excludes_pension_cash_balance():
    aid = create_account("SnapshotPensionAcc", "GBP", account_type="Pension", initial_cash=1000.0)
    accounts_engine.record_pension_contribution(aid, "2026-01-01", 1000.0, unit_price=1.00)

    accounts_engine.snapshot_all_accounts()

    from db.database import get_value_history
    today = get_value_history(aid)[-1]
    assert today["cash_value"] == 0.0
    assert today["total_value"] == today["equity_value"]


@pytest.mark.db
def test_run_account_value_snapshot_notifies_on_success_and_failure():
    """The job runner (not just the engine function) must report through the unified
    notification router — the 'Run Now' button previously gave no feedback at all."""
    from scheduling import scheduler_jobs
    from unittest.mock import patch

    with patch("scheduling.scheduler_jobs.snapshot_all_accounts", return_value=3), \
         patch("scheduling.scheduler_jobs.notify") as mock_notify:
        scheduler_jobs.run_account_value_snapshot()
    mock_notify.assert_called_once()
    args, kwargs = mock_notify.call_args
    assert args[0] == "account_value_snapshot_status"
    assert args[1] == "Success"
    assert "3" in args[2]

    with patch("scheduling.scheduler_jobs.snapshot_all_accounts", side_effect=RuntimeError("db locked")), \
         patch("scheduling.scheduler_jobs.notify") as mock_notify:
        with pytest.raises(RuntimeError):
            scheduler_jobs.run_account_value_snapshot()
    mock_notify.assert_called_once()
    args, kwargs = mock_notify.call_args
    assert args[0] == "account_value_snapshot_status"
    assert args[1] == "Error"

    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT last_run FROM scheduler_run_log WHERE job_id = 'account_value_snapshot_job'"
        ).fetchone()
    finally:
        conn.close()
    assert row is not None and row["last_run"] is not None


@pytest.mark.db
def test_backfill_value_history_returns_zero_with_no_transactions():
    aid = create_account("BackfillEmptyAcc", "GBP")
    assert accounts_engine.backfill_value_history(aid) == 0


@pytest.mark.db
def test_backfill_value_history_writes_rows_from_parquet(monkeypatch, tmp_path):
    idx = pd.date_range("2025-01-01", "2025-01-10", freq="D")
    df = pd.DataFrame({"Close": [100.0 + i for i in range(len(idx))]}, index=idx)
    df.to_parquet(tmp_path / "ZZBACKFILL.parquet")
    monkeypatch.setattr(accounts_engine, "HISTORICAL_DIR", tmp_path)
    _seed_stock_signal("ZZBACKFILL", 102.0, "GBP")

    aid = create_account("BackfillAcc", "GBP", initial_cash=1000.0)
    add_transaction(aid, "Buy", "2025-01-03", ticker="ZZBACKFILL", currency="GBP",
                     quantity=2, unit_price=100, exchange_rate=1.0)

    written = accounts_engine.backfill_value_history(aid)
    assert written > 0

    from db.database import get_value_history
    history = {row["snapshot_date"]: row for row in get_value_history(aid)}
    assert "2025-01-03" in history
    assert history["2025-01-03"]["equity_value"] == 204.0          # 2 * 102 (Close on 2025-01-03)
    assert history["2025-01-03"]["cash_value"] == 800.0            # 1000 - 2*100
    assert "2025-01-02" not in history                             # backfill starts at the first transaction


@pytest.mark.db
def test_value_as_of_date_prices_holding_from_parquet(monkeypatch, tmp_path):
    """_value_as_of_date() must reconstruct the same equity/cash figures backfill_value_history()
    would have written for that date, since it's the live-on-demand equivalent used by
    period_returns() when the real snapshot doesn't exist yet."""
    idx = pd.date_range("2025-01-01", "2025-01-10", freq="D")
    df = pd.DataFrame({"Close": [100.0 + i for i in range(len(idx))]}, index=idx)
    df.to_parquet(tmp_path / "ZZASOFDATE.parquet")
    monkeypatch.setattr(accounts_engine, "HISTORICAL_DIR", tmp_path)
    _seed_stock_signal("ZZASOFDATE", 102.0, "GBP")

    aid = create_account("ValueAsOfDateAcc", "GBP", initial_cash=1000.0)
    add_transaction(aid, "Buy", "2025-01-03", ticker="ZZASOFDATE", currency="GBP",
                     quantity=2, unit_price=100, exchange_rate=1.0)

    result = accounts_engine._value_as_of_date(aid, "2025-01-03")
    assert result["equity_value"] == 204.0          # 2 * 102 (Close on 2025-01-03)
    assert result["cash_value"] == 800.0             # 1000 - 2*100
    assert result["total_value"] == 1004.0


@pytest.mark.db
def test_backfill_value_history_gbp_pence_holding_not_double_converted(monkeypatch, tmp_path):
    """Regression test: a GBp (pence) holding's Parquet close price must be converted to
    pounds exactly once. fx_rate_on_date('GBp', ...) already applies the 0.01 conversion, so
    backfill_value_history must not also pre-divide via price_in_pence — doing both silently
    undervalued GBp holdings by 100x in account_value_history."""
    idx = pd.date_range("2025-01-01", "2025-01-10", freq="D")
    df = pd.DataFrame({"Close": [1000.0 + i for i in range(len(idx))]}, index=idx)  # price in pence
    df.to_parquet(tmp_path / "ZZPENCEBACKFILL.parquet")
    monkeypatch.setattr(accounts_engine, "HISTORICAL_DIR", tmp_path)
    _seed_stock_signal("ZZPENCEBACKFILL", 1002.0, "GBp")

    aid = create_account("PenceBackfillAcc", "GBP", initial_cash=1000.0)
    add_transaction(aid, "Buy", "2025-01-03", ticker="ZZPENCEBACKFILL", currency="GBp",
                     quantity=2, unit_price=1000, exchange_rate=0.01, price_in_pence=True)

    accounts_engine.backfill_value_history(aid)

    from db.database import get_value_history
    history = {row["snapshot_date"]: row for row in get_value_history(aid)}
    assert history["2025-01-03"]["equity_value"] == 20.04         # 2 shares * 1002p -> £10.02/share


@pytest.mark.db
def test_backfill_value_history_uses_native_currency_not_transaction_currency(monkeypatch, tmp_path):
    """Regression test (2026-07-17 ISA incident): a Buy entered with currency='GBP' for a ticker
    Yahoo actually quotes in GBp (pence) must still have its Parquet Close series interpreted as
    pence, not pounds — the transaction's currency is just how the user chose to enter the trade
    (resolved to a base-currency cost via its own exchange_rate), not a declaration of the
    instrument's native quote currency. Using the transaction's currency here valued a real
    position 100x too high in account_value_history for three days after purchase."""
    idx = pd.date_range("2025-01-01", "2025-01-10", freq="D")
    df = pd.DataFrame({"Close": [8800.0 + i for i in range(len(idx))]}, index=idx)  # pence-quoted
    df.to_parquet(tmp_path / "ZZNATIVECCY.parquet")
    monkeypatch.setattr(accounts_engine, "HISTORICAL_DIR", tmp_path)
    _seed_stock_signal("ZZNATIVECCY", 8802.0, "GBp")

    aid = create_account("NativeCcyBackfillAcc", "GBP", initial_cash=1000.0)
    add_transaction(aid, "Buy", "2025-01-03", ticker="ZZNATIVECCY", currency="GBP",
                     quantity=2, unit_price=88.02, exchange_rate=1.0)

    accounts_engine.backfill_value_history(aid)

    from db.database import get_value_history
    history = {row["snapshot_date"]: row for row in get_value_history(aid)}
    assert history["2025-01-03"]["equity_value"] == 176.04  # 2 * 8802p -> £88.02/share, not £8802


@pytest.mark.db
def test_value_as_of_date_uses_native_currency_not_transaction_currency(monkeypatch, tmp_path):
    """_value_as_of_date() counterpart of the backfill regression above."""
    idx = pd.date_range("2025-01-01", "2025-01-10", freq="D")
    df = pd.DataFrame({"Close": [8800.0 + i for i in range(len(idx))]}, index=idx)
    df.to_parquet(tmp_path / "ZZNATIVECCY2.parquet")
    monkeypatch.setattr(accounts_engine, "HISTORICAL_DIR", tmp_path)
    _seed_stock_signal("ZZNATIVECCY2", 8802.0, "GBp")

    aid = create_account("NativeCcyAsOfAcc", "GBP", initial_cash=1000.0)
    add_transaction(aid, "Buy", "2025-01-03", ticker="ZZNATIVECCY2", currency="GBP",
                     quantity=2, unit_price=88.02, exchange_rate=1.0)

    result = accounts_engine._value_as_of_date(aid, "2025-01-03")
    assert result["equity_value"] == 176.04


@pytest.mark.db
def test_past_value_of_a_ticker_without_a_quote_currency_is_its_cost_never_the_ledger_currency(monkeypatch, tmp_path):
    from db.database import get_value_history

    idx = pd.date_range("2025-01-01", "2025-01-10", freq="D")
    pd.DataFrame({"Close": [8800.0] * len(idx)}, index=idx).to_parquet(tmp_path / "ZZNOCCY.L.parquet")
    monkeypatch.setattr(accounts_engine, "HISTORICAL_DIR", tmp_path)
    aid = create_account("NoQuoteCcyAcc", "GBP", initial_cash=1000.0)
    add_transaction(aid, "Buy", "2025-01-03", ticker="ZZNOCCY.L", currency="GBP", quantity=2, unit_price=88.02, exchange_rate=1.0)

    assert accounts_engine._value_as_of_date(aid, "2025-01-05")["equity_value"] == 176.04
    accounts_engine.backfill_value_history(aid)
    assert {row["equity_value"] for row in get_value_history(aid)} == {176.04}


@pytest.mark.db
def test_past_value_skips_a_stored_bar_without_a_close(monkeypatch, tmp_path):
    from db.database import get_value_history

    idx = pd.date_range("2025-01-03", "2025-01-05", freq="D")
    pd.DataFrame({"Close": [100.0, float("nan"), 110.0]}, index=idx).to_parquet(tmp_path / "ZZNANBAR.parquet")
    monkeypatch.setattr(accounts_engine, "HISTORICAL_DIR", tmp_path)
    _seed_stock_signal("ZZNANBAR", 110.0, "GBP")
    aid = create_account("NanBarAcc", "GBP", initial_cash=1000.0)
    add_transaction(aid, "Buy", "2025-01-03", ticker="ZZNANBAR", currency="GBP", quantity=2, unit_price=90, exchange_rate=1.0)

    assert accounts_engine._value_as_of_date(aid, "2025-01-04")["equity_value"] == 200.0
    accounts_engine.backfill_value_history(aid)
    history = {row["snapshot_date"]: row["equity_value"] for row in get_value_history(aid)}
    assert (history["2025-01-03"], history["2025-01-04"], history["2025-01-05"]) == (200.0, 200.0, 220.0)


@pytest.mark.db
def test_backfill_values_a_pension_at_its_scraped_price_in_the_ledger_currency():
    from accounts.account_scraper_engine import import_price_csv, pension_ticker
    from db.database import get_value_history

    aid = create_account("PensionBackfillAcc", "GBP", account_type="Pension")
    import_price_csv(aid, "date;marketPrice\n2026-01-05;12.5\n")
    add_transaction(aid, "Buy", "2026-01-05", ticker=pension_ticker(aid), currency="GBP", quantity=10, unit_price=10.0, exchange_rate=1.0)

    accounts_engine.backfill_value_history(aid)
    assert {row["equity_value"] for row in get_value_history(aid)} == {125.0}


@pytest.mark.db
def test_past_values_are_left_alone_when_the_quote_currencies_cannot_be_read(monkeypatch, tmp_path):
    from db.database import get_value_history

    idx = pd.date_range("2025-01-01", "2025-01-10", freq="D")
    pd.DataFrame({"Close": [8800.0] * len(idx)}, index=idx).to_parquet(tmp_path / "ZZREADFAIL.parquet")
    monkeypatch.setattr(accounts_engine, "HISTORICAL_DIR", tmp_path)
    _seed_stock_signal("ZZREADFAIL", 8800.0, "GBp")
    aid = create_account("CcyReadFailAcc", "GBP", initial_cash=1000.0)
    add_transaction(aid, "Buy", "2025-01-03", ticker="ZZREADFAIL", currency="GBP", quantity=2, unit_price=50.0, exchange_rate=1.0)
    accounts_engine.backfill_value_history(aid)
    before = get_value_history(aid)
    assert before[0]["equity_value"] == 176.0

    def failed_read(tickers):
        raise RuntimeError("disk I/O error")

    monkeypatch.setattr(accounts_engine, "_read_native_currencies", failed_read)
    assert accounts_engine.backfill_value_history(aid) == 0
    assert accounts_engine._value_as_of_date(aid, "2025-01-05") is None
    assert get_value_history(aid) == before


@pytest.mark.db
def test_the_snapshot_rebuilds_the_history_once_a_holding_at_cost_gets_its_currency(monkeypatch, tmp_path):
    from db.database import get_value_history, get_value_history_currency

    today = datetime.now(timezone.utc).date()
    bought, yesterday = (today - timedelta(days=5)).isoformat(), (today - timedelta(days=1)).isoformat()
    idx = pd.date_range(today - timedelta(days=10), today, freq="D")
    pd.DataFrame({"Close": [8800.0] * len(idx)}, index=idx).to_parquet(tmp_path / "ZZLATECCY.parquet")
    monkeypatch.setattr(accounts_engine, "HISTORICAL_DIR", tmp_path)
    aid = create_account("LateCcyAcc", "GBP", initial_cash=1000.0)
    monkeypatch.setattr(accounts_engine, "get_accounts", lambda: [accounts_engine.get_account(aid)])
    add_transaction(aid, "Buy", bought, ticker="ZZLATECCY", currency="GBP", quantity=2, unit_price=50.0, exchange_rate=1.0)
    accounts_engine.backfill_value_history(aid)
    assert {row["equity_value"] for row in get_value_history(aid)} == {100.0}
    assert get_value_history_currency(aid) == []

    _seed_stock_signal("ZZLATECCY", 8800.0, "GBp")
    with patch.object(accounts_engine, "backfill_value_history", wraps=accounts_engine.backfill_value_history) as rebuilt:
        accounts_engine.snapshot_all_accounts()
        accounts_engine.snapshot_all_accounts()
    assert rebuilt.call_count == 1
    history = get_value_history(aid)
    assert (history[0]["snapshot_date"], history[-1]["snapshot_date"]) == (bought, yesterday)
    assert {row["equity_value"] for row in history} == {176.0}


@pytest.mark.db
def test_the_rebuild_keeps_the_live_snapshot_of_a_holding_without_stored_history(monkeypatch, tmp_path):
    """No stored bars: history can only say cost, so it must not overwrite the live-priced snapshot and
    make every following night rebuild again."""
    from db.database import get_value_history

    today = datetime.now(timezone.utc).date()
    bought, yesterday = (today - timedelta(days=5)).isoformat(), (today - timedelta(days=1)).isoformat()
    monkeypatch.setattr(accounts_engine, "HISTORICAL_DIR", tmp_path)
    _seed_stock_signal("ZZNOBARS", 8800.0, "GBp")
    aid = create_account("NoBarsAcc", "GBP", initial_cash=1000.0)
    monkeypatch.setattr(accounts_engine, "get_accounts", lambda: [accounts_engine.get_account(aid)])
    add_transaction(aid, "Buy", bought, ticker="ZZNOBARS", currency="GBP", quantity=2, unit_price=50.0, exchange_rate=1.0)
    accounts_engine.backfill_value_history(aid)

    with patch.object(accounts_engine, "backfill_value_history", wraps=accounts_engine.backfill_value_history) as rebuilt:
        accounts_engine.snapshot_all_accounts()
        accounts_engine.snapshot_all_accounts(scheduled=False)
    assert rebuilt.call_count == 1
    history = {row["snapshot_date"]: row["equity_value"] for row in get_value_history(aid)}
    assert (history[bought], history[yesterday], history[today.isoformat()]) == (100.0, 176.0, 176.0)


@pytest.mark.db
def test_value_as_of_date_converts_a_pension_price_from_the_ledger_currency(monkeypatch):
    from accounts.account_scraper_engine import import_price_csv, pension_ticker

    monkeypatch.setattr(accounts_engine, "fx_rate_on_date", lambda currency, date_str, **_: 0.5)
    aid = create_account("PensionFxAcc", "USD", account_type="Pension")
    import_price_csv(aid, "date;marketPrice\n2026-01-05;12.5\n")
    add_transaction(aid, "Buy", "2026-01-05", ticker=pension_ticker(aid), currency="USD", quantity=10, unit_price=10.0, exchange_rate=0.5)

    assert accounts_engine._value_as_of_date(aid, "2026-01-06")["equity_value"] == 62.5


@pytest.mark.db
def test_a_day_keeps_no_row_of_a_currency_it_does_not_hold():
    from db.database import get_value_history_currency, replace_value_snapshot_currencies

    aid = create_account("BreakdownReplaceAcc", "GBP")
    replace_value_snapshot_currencies(aid, "2026-01-05", {"GBP": (8800.0, 8800.0, 1.0), "USD": (10.0, 8.0, 0.8)})
    replace_value_snapshot_currencies(aid, "2026-01-05", {"USD": (11.0, 8.8, 0.8)})
    assert [(r["currency"], r["equity_value_base"]) for r in get_value_history_currency(aid)] == [("USD", 8.8)]
    replace_value_snapshot_currencies(aid, "2026-01-05", {})
    assert get_value_history_currency(aid) == []


@pytest.mark.db
def test_backfill_value_history_prices_treasury_bill_by_accretion_not_flat_cost():
    """Regression test: a held TBILL-* ticker has no parquet file, so backfill_value_history must
    price it via treasury_bill_engine.accreted_price() (mirroring the live current_price_map()
    path) rather than silently falling back to flat cost basis for every backfilled snapshot."""
    from accounts import treasury_bill_engine as tbe

    aid = create_account("BackfillTbillAcc", "GBP", initial_cash=1000.0)
    result = tbe.buy_treasury_bill(aid, "2025-01-01", 1000.0, 900.0, "2025-01-31")
    assert "bill_id" in result
    ticker = result["ticker"]

    written = accounts_engine.backfill_value_history(aid)
    assert written > 0

    from db.database import get_value_history
    history = {row["snapshot_date"]: row for row in get_value_history(aid)}
    from db.account_store import get_treasury_bill_by_ticker
    bill_row = get_treasury_bill_by_ticker(ticker)

    snapshot_date = "2025-01-16"  # 15 of 30 days elapsed -> halfway accreted
    expected_price = tbe.accreted_price(bill_row, snapshot_date)
    assert expected_price != bill_row["purchase_price"]  # sanity: accretion actually moved the price
    assert history[snapshot_date]["equity_value"] == round(expected_price, 2)


@pytest.mark.db
def test_cash_history_opening_row_has_no_txn_id():
    aid = create_account("CashHistOpenAcc", "GBP", initial_cash=200.0)
    history = accounts_engine.cash_history(aid)
    assert len(history) == 1
    assert history[0]["txn_id"] is None
    assert history[0]["txn_type"] is None
    assert history[0]["balance"] == 200.0


@pytest.mark.db
def test_cash_history_opening_date_uses_opened_date_when_set():
    aid = create_account("CashHistOpenedDateAcc", "GBP", initial_cash=100.0, opened_date="2018-06-01")
    history = accounts_engine.cash_history(aid)
    assert history[0]["date"] == "2018-06-01"


@pytest.mark.db
def test_cash_history_opening_date_falls_back_to_created_at():
    aid = create_account("CashHistNoOpenedDateAcc", "GBP", initial_cash=100.0)
    acc = accounts_engine.get_account(aid)
    history = accounts_engine.cash_history(aid)
    assert history[0]["date"] == acc["created_at"][:10]


@pytest.mark.db
def test_cash_history_exposes_txn_id_for_editing_and_deleting():
    aid = create_account("CashHistTxnAcc", "GBP", initial_cash=0.0)
    tid = add_transaction(aid, "Cash", "2026-01-05", unit_price=300)
    history = accounts_engine.cash_history(aid)
    assert history[0]["txn_id"] is None              # opening balance row
    assert history[1]["txn_id"] == tid
    assert history[1]["txn_type"] == "Cash"
    assert history[1]["balance"] == 300.0


@pytest.mark.db
def test_cash_history_skips_transactions_with_update_cash_false():
    aid = create_account("CashHistSkipAcc", "GBP", initial_cash=100.0)
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZCHS", currency="GBP",
                     quantity=1, unit_price=50, exchange_rate=1.0, update_cash=False)
    history = accounts_engine.cash_history(aid)
    assert len(history) == 1                          # only the opening row — the Buy never touched cash
    assert history[0]["balance"] == 100.0


@pytest.mark.db
def test_create_transfer_creates_linked_pair_with_correct_cash_effect():
    aid_a = create_account("TransferSrc", "GBP", initial_cash=1000.0)
    aid_b = create_account("TransferDst", "GBP", initial_cash=200.0)

    result = accounts_engine.create_transfer(aid_a, aid_b, 300.0, "2026-01-10", fee=5.0)
    assert "out_txn_id" in result and "in_txn_id" in result

    assert accounts_engine.cash_balance(aid_a) == 1000.0 - 300.0 - 5.0
    assert accounts_engine.cash_balance(aid_b) == 200.0 + 300.0

    from db.database import get_transaction
    out_txn = get_transaction(result["out_txn_id"])
    in_txn = get_transaction(result["in_txn_id"])
    assert out_txn["txn_type"] == "Transfer"
    assert out_txn["unit_price"] == -300.0
    assert out_txn["linked_txn_id"] == result["in_txn_id"]
    assert in_txn["unit_price"] == 300.0
    assert in_txn["linked_txn_id"] == result["out_txn_id"]


@pytest.mark.db
def test_create_transfer_rejects_same_account():
    aid = create_account("TransferSelfAcc", "GBP")
    result = accounts_engine.create_transfer(aid, aid, 100.0, "2026-01-10")
    assert "error" in result


@pytest.mark.db
def test_create_transfer_rejects_unknown_account():
    aid = create_account("TransferUnknownDstAcc", "GBP")
    result = accounts_engine.create_transfer(aid, 999999, 100.0, "2026-01-10")
    assert "error" in result


@pytest.mark.db
def test_delete_transaction_with_pair_removes_both_legs():
    aid_a = create_account("DeletePairSrc", "GBP", initial_cash=500.0)
    aid_b = create_account("DeletePairDst", "GBP", initial_cash=0.0)
    result = accounts_engine.create_transfer(aid_a, aid_b, 100.0, "2026-01-10")

    from db.database import get_transaction, get_transactions
    assert accounts_engine.delete_transaction_with_pair(result["out_txn_id"]) is True
    assert get_transaction(result["out_txn_id"]) is None
    assert get_transaction(result["in_txn_id"]) is None
    assert get_transactions(aid_a) == []
    assert get_transactions(aid_b) == []


@pytest.mark.db
def test_delete_transaction_with_pair_on_non_transfer_deletes_only_itself():
    aid = create_account("DeleteSingleAcc", "GBP")
    tid = add_transaction(aid, "Cash", "2026-01-05", unit_price=100)
    assert accounts_engine.delete_transaction_with_pair(tid) is True

    from db.database import get_transaction
    assert get_transaction(tid) is None


@pytest.mark.db
def test_net_contributions_counts_cash_and_transfer_only():
    aid_a = create_account("ContribSrc", "GBP", initial_cash=1000.0)
    aid_b = create_account("ContribDst", "GBP", initial_cash=0.0)
    add_transaction(aid_a, "Buy", "2026-01-05", ticker="ZZCTRB", currency="GBP",
                     quantity=10, unit_price=50, exchange_rate=1.0)             # cash -500, NOT a contribution
    add_transaction(aid_a, "Cash", "2026-01-06", unit_price=200)                # +200 cash AND contribution
    accounts_engine.create_transfer(aid_a, aid_b, 100.0, "2026-01-07")          # -100 cash AND contribution (src)

    assert accounts_engine.cash_balance(aid_a) == 1000.0 - 500.0 + 200.0 - 100.0
    assert accounts_engine.net_contributions(aid_a) == 1000.0 + 200.0 - 100.0   # Buy excluded
    assert accounts_engine.net_contributions(aid_b) == 0.0 + 100.0


@pytest.mark.db
def test_resnapshot_account_writes_todays_row_with_contributions():
    aid = create_account("ResnapshotAcc", "GBP", initial_cash=500.0)
    add_transaction(aid, "Cash", "2026-01-05", unit_price=300)

    accounts_engine.resnapshot_account(aid)

    from db.database import get_value_history
    history = get_value_history(aid)
    assert history, "expected at least one snapshot row"
    today = history[-1]
    assert today["cash_value"] == 800.0
    assert today["net_contributions"] == 800.0
    assert today["total_value"] == 800.0


@pytest.mark.db
def test_transaction_total_base_handles_pence_and_cash_rows():
    aid = create_account("TotalBaseAcc", "GBP")
    buy_id = add_transaction(aid, "Buy", "2026-01-05", ticker="ZZTB", currency="GBp",
                              quantity=10, unit_price=250, exchange_rate=0.01, price_in_pence=True)
    cash_id = add_transaction(aid, "Cash", "2026-01-06", unit_price=100)

    from db.database import get_transaction
    assert accounts_engine.transaction_total_base(get_transaction(buy_id)) == 25.0       # 10 * 250 * 0.01
    assert accounts_engine.transaction_total_base(get_transaction(cash_id)) == 100.0      # qty defaults to 1


@pytest.mark.db
def test_export_transactions_csv_neutralises_formula_cells():
    import csv
    import io

    aid = create_account("=HYPERLINK(1)", "GBP")
    add_transaction(aid, "Buy", "2026-01-01", ticker="ZZEXPFORM", currency="GBP",
                     company_name="=cmd|' /C calc'!A0", isin="@SUM(1)",
                     quantity=10, unit_price=100, exchange_rate=1.0, notes="-2+3")
    add_transaction(aid, "Cash", "2026-01-02", currency="GBP", unit_price=200, notes="+1")
    add_transaction(aid, "Cash", "2026-01-03", currency="GBP", unit_price=300, notes="\t=1")
    add_transaction(aid, "Sell", "2026-01-04", ticker="ZZEXPFORM", currency="GBP",
                     quantity=10, unit_price=40, exchange_rate=1.0)

    rows = list(csv.DictReader(io.StringIO(accounts_engine.export_transactions_csv(aid))))
    buy = next(r for r in rows if r["Buy / Sell"] == "BUY")
    assert buy["Title"] == "'=cmd|' /C calc'!A0"
    assert buy["ISIN"] == "'@SUM(1)"
    assert buy["Notes"] == "'-2+3"
    assert buy["Account Name"] == "'=HYPERLINK(1)"
    assert buy["Ticker"] == "ZZEXPFORM"
    notes = {r["Notes"] for r in rows if r["Type"] == "TOP_UP"}
    assert notes == {"'+1", "'\t=1"}
    sell = next(r for r in rows if r["Buy / Sell"] == "SELL")
    assert sell["Realized P&L (Account Currency)"] == "-600.0"


@pytest.mark.db
def test_export_transactions_csv_shape_and_position_status():
    import csv
    import io

    aid = create_account("ExportAcc", "GBP")
    add_transaction(aid, "Buy", "2026-01-01", ticker="ZZEXPOPEN", currency="GBP",
                     company_name="OpenCo", isin="GB0000000001",
                     quantity=10, unit_price=100, exchange_rate=1.0)
    add_transaction(aid, "Buy", "2026-01-02", ticker="ZZEXPPARTIAL", currency="GBP",
                     quantity=10, unit_price=50, exchange_rate=1.0)
    add_transaction(aid, "Sell", "2026-01-03", ticker="ZZEXPPARTIAL", currency="GBP",
                     quantity=4, unit_price=70, exchange_rate=1.0)
    add_transaction(aid, "Buy", "2026-01-04", ticker="ZZEXPCLOSED", currency="GBP",
                     quantity=5, unit_price=50, exchange_rate=1.0)
    sell_id = add_transaction(aid, "Sell", "2026-01-05", ticker="ZZEXPCLOSED", currency="GBP",
                               quantity=5, unit_price=60, exchange_rate=1.0)
    add_transaction(aid, "Cash", "2026-01-06", currency="GBP", unit_price=200, notes="Initial deposit")
    add_transaction(aid, "Dividend", "2026-01-07", ticker="ZZEXPOPEN", currency="GBP",
                     quantity=10, unit_price=2, fee=0.5, exchange_rate=1.0)

    csv_text = accounts_engine.export_transactions_csv(aid)
    lines = [l.rstrip("\r") for l in csv_text.strip().split("\n")]
    assert lines[0] == (
        "Title,Type,Timestamp,Account Currency,Total Amount in Account Currency,Buy / Sell,"
        "Ticker,ISIN,Price per Share in Account Currency,Fee,Quantity,Instrument Currency,"
        "Price per Share,Dividend Net Amount,FX Rate,Position,Total Amount in Instrument Currency,"
        "Realized P&L (Account Currency),Notes,Account Name,Transaction ID"
    )

    rows = list(csv.DictReader(io.StringIO(csv_text)))
    by_key = {(r["Ticker"], r["Type"], r["Buy / Sell"]): r for r in rows}

    open_row = by_key[("ZZEXPOPEN", "ORDER", "BUY")]
    assert open_row["Title"] == "OpenCo"
    assert open_row["ISIN"] == "GB0000000001"
    assert open_row["Position"] == ""
    assert open_row["Total Amount in Account Currency"] == "1000.0"

    partial_buy = by_key[("ZZEXPPARTIAL", "ORDER", "BUY")]
    partial_sell = by_key[("ZZEXPPARTIAL", "ORDER", "SELL")]
    assert partial_buy["Position"] == ""      # still holds 6 shares — not fully exited
    assert partial_sell["Position"] == ""

    closed_buy = by_key[("ZZEXPCLOSED", "ORDER", "BUY")]
    closed_sell = by_key[("ZZEXPCLOSED", "ORDER", "SELL")]
    assert closed_buy["Position"] == "closed"
    assert closed_sell["Position"] == "closed"
    assert closed_sell["Realized P&L (Account Currency)"] == "50.0"
    assert closed_sell["Transaction ID"] == str(sell_id)

    cash_row = next(r for r in rows if r["Type"] == "TOP_UP")
    assert cash_row["Title"] == "Initial deposit"    # falls back to notes — no company_name
    assert cash_row["Ticker"] == ""
    assert cash_row["Position"] == ""
    assert cash_row["Total Amount in Account Currency"] == "200.0"

    dividend_row = next(r for r in rows if r["Type"] == "DIVIDEND")
    assert dividend_row["Ticker"] == "ZZEXPOPEN"
    assert dividend_row["Position"] == ""            # ZZEXPOPEN is still held
    assert dividend_row["Dividend Net Amount"] == "19.5"    # 10*2 - 0.5


@pytest.mark.db
def test_house_account_summary_equity_value_from_scraped_price():
    from accounts.account_scraper_engine import import_price_csv
    aid = create_account("HouseEquityAcc", "GBP", account_type="House")
    import_price_csv(aid, "date;marketPrice\n2026-02-01;487000\n")

    summary = accounts_engine.account_summary(aid)
    assert summary["equity_value"] == 487000.0


@pytest.mark.db
def test_house_account_with_no_scraped_price_has_zero_equity():
    aid = create_account("HouseNoPriceAcc", "GBP", account_type="House")
    summary = accounts_engine.account_summary(aid)
    assert summary["equity_value"] == 0.0


@pytest.mark.db
def test_snapshot_all_accounts_writes_house_equity_from_scraped_price():
    from accounts.account_scraper_engine import import_price_csv
    aid = create_account("HouseSnapAcc", "GBP", account_type="House")
    import_price_csv(aid, "date;marketPrice\n2026-02-01;300000\n")

    accounts_engine.snapshot_all_accounts()

    from db.database import get_value_history
    history = get_value_history(aid)
    assert history[-1]["equity_value"] == 300000.0
    assert history[-1]["cash_value"] == 0.0


@pytest.mark.db
def test_resnapshot_account_writes_house_equity_from_scraped_price():
    from accounts.account_scraper_engine import import_price_csv
    aid = create_account("HouseResnapAcc", "GBP", account_type="House")
    import_price_csv(aid, "date;marketPrice\n2026-02-01;250000\n")

    accounts_engine.resnapshot_account(aid)

    from db.database import get_value_history
    history = get_value_history(aid)
    assert history[-1]["equity_value"] == 250000.0


@pytest.mark.db
def test_backfill_value_history_for_house_uses_scraped_price_series():
    from accounts.account_scraper_engine import import_price_csv
    aid = create_account("HouseBackfillAcc", "GBP", account_type="House")
    import_price_csv(aid, "date;marketPrice\n2026-01-01;400000\n2026-01-05;410000\n")

    written = accounts_engine.backfill_value_history(aid)
    assert written > 0

    from db.database import get_value_history
    history = {row["snapshot_date"]: row for row in get_value_history(aid)}
    assert history["2026-01-01"]["equity_value"] == 400000.0
    assert history["2026-01-06"]["equity_value"] == 410000.0   # carries forward last known price


@pytest.mark.db
def test_house_total_value_excludes_initial_cash_purchase_price_memo():
    from accounts.account_scraper_engine import import_price_csv
    aid = create_account("HouseTotalValueAcc", "GBP", account_type="House", initial_cash=300000.0)
    import_price_csv(aid, "date;marketPrice\n2026-02-01;350000\n")

    assert accounts_engine.total_value(aid) == 350000.0


@pytest.mark.db
def test_snapshot_all_accounts_house_cash_ignores_initial_cash_purchase_price_memo():
    from accounts.account_scraper_engine import import_price_csv
    aid = create_account("HouseSnapInitCashAcc", "GBP", account_type="House", initial_cash=300000.0)
    import_price_csv(aid, "date;marketPrice\n2026-02-01;350000\n")

    accounts_engine.snapshot_all_accounts()

    from db.database import get_value_history
    history = get_value_history(aid)
    assert history[-1]["cash_value"] == 0.0
    assert history[-1]["total_value"] == 350000.0


@pytest.mark.db
def test_backfill_house_value_history_cash_ignores_initial_cash_purchase_price_memo():
    from accounts.account_scraper_engine import import_price_csv
    aid = create_account("HouseBackfillInitCashAcc", "GBP", account_type="House", initial_cash=300000.0)
    import_price_csv(aid, "date;marketPrice\n2026-01-01;350000\n")

    accounts_engine.backfill_value_history(aid)

    from db.database import get_value_history
    history = get_value_history(aid)
    assert all(row["cash_value"] == 0.0 for row in history)


@pytest.mark.db
def test_house_abroad_is_valued_at_each_days_exchange_rate():
    from accounts.account_scraper_engine import import_price_csv
    from db.database import get_value_history, write_value_snapshots
    from helpers.read_failure_helpers import note_read_failure
    aid = create_account("HouseAbroadAcc", "EUR", account_type="House")
    import_price_csv(aid, "date;marketPrice\n2026-01-01;100000\n")
    write_value_snapshots(aid, [("2026-01-02", 99000.0, 0.0, 99000.0, 0.0, {"EUR": (100000.0, 99000.0, 0.99)})])

    def unread(currency, day, **_):
        note_read_failure("EUR exchange rate history")
    with patch.object(accounts_engine, "fx_rate_on_date", unread):
        assert accounts_engine.backfill_value_history(aid) == 0
    assert [row["total_value"] for row in get_value_history(aid)] == [99000.0]

    rates = {"2026-01-01": 0.85, "2026-01-02": None}
    with patch.object(accounts_engine, "fx_rate_on_date", lambda currency, day, **_: rates.get(day, 0.87)):
        accounts_engine.backfill_value_history(aid)
    values = {row["snapshot_date"]: row["total_value"] for row in get_value_history(aid)}
    assert values["2026-01-01"] == 85000.0 and values["2026-01-03"] == 87000.0 and "2026-01-02" not in values


@pytest.mark.db
def test_house_history_of_years_is_written_over_a_few_connections():
    from accounts.account_scraper_engine import import_price_csv
    from db import database
    aid = create_account("HouseYearsAcc", "GBP", account_type="House")
    import_price_csv(aid, "date;marketPrice\n2020-03-15;300000\n")

    with patch.object(database, "_open_connection", wraps=database._open_connection) as opened:
        written = accounts_engine.backfill_value_history(aid)

    assert written > 2000
    assert opened.call_count < 20


@pytest.mark.db
def test_a_house_history_that_cannot_be_stored_still_leaves_todays_value(caplog):
    from accounts.account_scraper_engine import import_price_csv
    from db.database import get_value_history
    aid = create_account("HouseFailedWriteAcc", "GBP", account_type="House")
    import_price_csv(aid, "date;marketPrice\n2026-01-01;400000\n")

    with patch.object(accounts_engine, "write_value_snapshots", side_effect=sqlite3.OperationalError("disk I/O error")):
        accounts_engine.resnapshot_account(aid)

    today = datetime.now(timezone.utc).date().isoformat()
    assert [(row["snapshot_date"], row["equity_value"]) for row in get_value_history(aid)] == [(today, 400000.0)]
    assert "could not be stored: disk I/O error" in caplog.text


@pytest.mark.db
def test_pension_holdings_market_value_uses_scraped_price():
    from accounts.account_scraper_engine import import_price_csv, pension_ticker
    aid = create_account("PensionHoldingsAcc", "GBP", account_type="Pension")
    import_price_csv(aid, "date;marketPrice\n2026-01-10;1.60\n")
    add_transaction(aid, "Buy", "2026-01-10", ticker=pension_ticker(aid), currency="GBP",
                     quantity=100, unit_price=1.50, exchange_rate=1.0, update_cash=False)

    rows = accounts_engine.holdings_with_market_value(aid)
    assert len(rows) == 1
    assert rows[0]["market_value"] == 160.0   # 100 units * 1.60 latest scraped price


@pytest.mark.db
def test_pension_buy_with_update_cash_false_does_not_touch_cash_balance():
    from accounts.account_scraper_engine import pension_ticker
    aid = create_account("PensionCashAcc", "GBP", account_type="Pension", initial_cash=0.0)
    add_transaction(aid, "Buy", "2026-01-10", ticker=pension_ticker(aid), currency="GBP",
                     quantity=100, unit_price=1.50, exchange_rate=1.0, update_cash=False)
    assert accounts_engine.cash_balance(aid) == 0.0


@pytest.mark.db
def test_record_pension_contribution_computes_units_from_price():
    from accounts.account_scraper_engine import import_price_csv
    aid = create_account("PensionPayInAcc", "GBP", account_type="Pension")
    import_price_csv(aid, "date;marketPrice\n2026-01-10;2.00\n")

    result = accounts_engine.record_pension_contribution(aid, "2026-01-10", 200.0)
    assert result["units"] == 100.0
    assert result["unit_price"] == 2.0
    assert accounts_engine.cash_balance(aid) == 0.0   # update_cash=False — never touches cash

    rows = accounts_engine.holdings_with_market_value(aid)
    assert rows[0]["shares"] == 100.0


@pytest.mark.db
def test_record_pension_contribution_rejects_non_pension_account():
    aid = create_account("NotAPensionAcc", "GBP", account_type="House")
    result = accounts_engine.record_pension_contribution(aid, "2026-01-10", 100.0, unit_price=1.0)
    assert "error" in result


@pytest.mark.db
def test_record_pension_contribution_requires_a_resolvable_price():
    aid = create_account("PensionNoPriceAcc", "GBP", account_type="Pension")
    result = accounts_engine.record_pension_contribution(aid, "2026-01-10", 100.0)
    assert "error" in result


@pytest.mark.db
def test_record_pension_fee_computes_units_removed_and_cost():
    aid = create_account("PensionFeeAcc", "GBP", account_type="Pension")
    accounts_engine.record_pension_contribution(aid, "2026-01-01", 1000.0, unit_price=1.00)
    # 1000 units held; portal now shows 995 remaining after the admin fee
    result = accounts_engine.record_pension_fee(aid, "2026-02-01", 995.0, unit_price=1.10)
    assert result["units_removed"] == 5.0
    assert result["fee_cost"] == 5.5   # 5 units * 1.10

    rows = accounts_engine.holdings_with_market_value(aid)
    assert rows[0]["shares"] == 995.0


@pytest.mark.db
def test_record_pension_fee_rejects_units_after_not_lower_than_current():
    aid = create_account("PensionFeeBadAcc", "GBP", account_type="Pension")
    accounts_engine.record_pension_contribution(aid, "2026-01-01", 1000.0, unit_price=1.00)
    result = accounts_engine.record_pension_fee(aid, "2026-02-01", 1000.0, unit_price=1.0)
    assert "error" in result


@pytest.mark.db
def test_record_pension_fee_accepts_units_removed_directly():
    aid = create_account("PensionFeeUnitsRemovedAcc", "GBP", account_type="Pension")
    accounts_engine.record_pension_contribution(aid, "2026-01-01", 1000.0, unit_price=1.00)
    # Provider states 5 units were deducted as the fee, rather than showing the new balance.
    result = accounts_engine.record_pension_fee(aid, "2026-02-01", units_removed=5.0, unit_price=1.10)
    assert result["units_removed"] == 5.0
    assert result["fee_cost"] == 5.5

    rows = accounts_engine.holdings_with_market_value(aid)
    assert rows[0]["shares"] == 995.0


@pytest.mark.db
def test_record_pension_fee_rejects_neither_or_both_units_args():
    aid = create_account("PensionFeeBothArgsAcc", "GBP", account_type="Pension")
    accounts_engine.record_pension_contribution(aid, "2026-01-01", 1000.0, unit_price=1.00)

    result = accounts_engine.record_pension_fee(aid, "2026-02-01", unit_price=1.0)
    assert "error" in result

    result = accounts_engine.record_pension_fee(
        aid, "2026-02-01", units_after=995.0, units_removed=5.0, unit_price=1.0
    )
    assert "error" in result


@pytest.mark.db
def test_record_pension_fee_rejects_units_removed_exceeding_units_held():
    aid = create_account("PensionFeeTooManyUnitsAcc", "GBP", account_type="Pension")
    accounts_engine.record_pension_contribution(aid, "2026-01-01", 1000.0, unit_price=1.00)
    result = accounts_engine.record_pension_fee(aid, "2026-02-01", units_removed=1500.0, unit_price=1.0)
    assert "error" in result


@pytest.mark.db
def test_pension_units_as_of_reflects_ledger_at_date():
    aid = create_account("PensionUnitsAsOfAcc", "GBP", account_type="Pension")
    assert accounts_engine.pension_units_as_of(aid, "2026-01-01") == 0.0
    accounts_engine.record_pension_contribution(aid, "2026-01-01", 1000.0, unit_price=1.00)
    assert accounts_engine.pension_units_as_of(aid, "2026-01-01") == 1000.0
    accounts_engine.record_pension_contribution(aid, "2026-02-01", 500.0, unit_price=1.25)
    assert accounts_engine.pension_units_as_of(aid, "2026-01-15") == 1000.0
    assert accounts_engine.pension_units_as_of(aid, "2026-02-01") == 1400.0


@pytest.mark.db
def test_pension_start_date_round_trips_via_create_and_update():
    aid = create_account("PensionStartDateAcc", "GBP", account_type="Pension", pension_start_date="2015-03-01")
    from db.database import get_account, update_account
    assert get_account(aid)["pension_start_date"] == "2015-03-01"
    update_account(aid, pension_start_date="2016-04-01")
    assert get_account(aid)["pension_start_date"] == "2016-04-01"


@pytest.mark.db
def test_opening_balance_units_round_trips_via_create_and_update():
    aid = create_account("OpeningBalanceUnitsAcc", "GBP", account_type="Pension", opening_balance_units=3125.5)
    from db.database import get_account, update_account
    assert get_account(aid)["opening_balance_units"] == 3125.5
    update_account(aid, opening_balance_units=4000.0)
    assert get_account(aid)["opening_balance_units"] == 4000.0


@pytest.mark.db
def test_pension_ticker_label_round_trips_via_create_and_update():
    aid = create_account("PensionLabelAcc", "GBP", account_type="Pension", pension_ticker_label="My Workplace Pension")
    from db.database import get_account, update_account
    assert get_account(aid)["pension_ticker_label"] == "My Workplace Pension"
    update_account(aid, pension_ticker_label="Renamed Pension")
    assert get_account(aid)["pension_ticker_label"] == "Renamed Pension"


@pytest.mark.db
def test_pension_display_label_falls_back_to_internal_ticker():
    from accounts.account_scraper_engine import pension_ticker
    from db.database import get_account
    aid = create_account("PensionNoLabelAcc", "GBP", account_type="Pension")
    assert accounts_engine.pension_display_label(get_account(aid)) == pension_ticker(aid)

    aid2 = create_account("PensionLabelAcc2", "GBP", account_type="Pension", pension_ticker_label="Friendly Name")
    assert accounts_engine.pension_display_label(get_account(aid2)) == "Friendly Name"


@pytest.mark.db
def test_watchlist_summary_buckets_by_quote_type():
    from db.database import add_watchlist_item, get_watchlist_account
    wl = get_watchlist_account()
    add_watchlist_item(wl["id"], "AAPL", quote_type="EQUITY")
    add_watchlist_item(wl["id"], "MSFT", quote_type="EQUITY")
    add_watchlist_item(wl["id"], "VUSA.L", quote_type="ETF")
    add_watchlist_item(wl["id"], "FUNDX", quote_type="MUTUALFUND")
    add_watchlist_item(wl["id"], "WEIRD", quote_type="CRYPTOCURRENCY")

    result = accounts_engine.watchlist_summary(wl["id"])
    assert result["count"] == 5
    assert result["by_type"] == {"equity": 2, "etf": 1, "fund": 1, "other": 1}

    for ticker in ("AAPL", "MSFT", "VUSA.L", "FUNDX", "WEIRD"):
        from db.database import remove_watchlist_ticker
        remove_watchlist_ticker(wl["id"], ticker)


@pytest.mark.db
def test_watchlist_summary_empty():
    from db.database import get_watchlist_account
    wl = get_watchlist_account()
    result = accounts_engine.watchlist_summary(wl["id"])
    assert result == {"count": 0, "by_type": {"equity": 0, "etf": 0, "fund": 0, "other": 0}}


@pytest.mark.db
def test_account_summary_includes_holdings_count():
    aid = create_account("HoldingsCountAcc", "GBP", account_type="Trading")
    add_transaction(aid, "Buy", "2026-01-01", ticker="AAPL", currency="USD", quantity=10, unit_price=100, exchange_rate=1.0)
    add_transaction(aid, "Buy", "2026-01-02", ticker="MSFT", currency="USD", quantity=5, unit_price=200, exchange_rate=1.0)
    summary = accounts_engine.account_summary(aid)
    assert summary["holdings_count"] == 2


@pytest.mark.db
def test_scraped_price_performance_returns_none_without_enough_history():
    from accounts.account_scraper_engine import import_price_csv
    from datetime import datetime, timedelta, timezone
    
    today_str = datetime.now(timezone.utc).date().isoformat()
    yesterday_str = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()

    aid = create_account("PensionPerfShortAcc", "GBP", account_type="Pension")
    import_price_csv(aid, f"date;marketPrice\n{yesterday_str};1.00\n{today_str};1.10\n")
    
    result = accounts_engine.scraped_price_performance(aid)
    # Only 1-2 days of history exist, so there's no price as far back as 1 month/YTD/1 year ago.
    assert result["1m"] is None
    assert result["1y"] is None


@pytest.mark.db
def test_scraped_price_performance_returns_none_with_no_history():
    aid = create_account("PensionPerfEmptyAcc", "GBP", account_type="Pension")
    result = accounts_engine.scraped_price_performance(aid)
    assert result == {"1m": None, "ytd": None, "1y": None}


@pytest.mark.db
def test_scraped_price_performance_computes_pct_change_from_unit_price():
    from accounts.account_scraper_engine import import_price_csv
    aid = create_account("PensionPerfAcc", "GBP", account_type="Pension")
    import_price_csv(aid, "date;marketPrice\n2025-06-28;1.00\n2026-06-28;1.50\n")
    result = accounts_engine.scraped_price_performance(aid)
    assert result["1y"] == 50.0   # (1.50 - 1.00) / 1.00 * 100


def _pension_with_fees(name: str, fee_days_ago: list, fraction: float = 0.01):
    """Pension with an opening Pay In 600 days ago and one Admin Fee per entry, each removing
    `fraction` of the units held just before it, at unit price 1.0."""
    from datetime import datetime, timedelta, timezone
    today = datetime.now(timezone.utc).date()
    aid = create_account(name, "GBP", account_type="Pension")
    accounts_engine.record_pension_contribution(
        aid, (today - timedelta(days=600)).isoformat(), 10000.0, unit_price=1.0)
    held = 10000.0
    for days_ago in sorted(fee_days_ago, reverse=True):
        removed = held * fraction
        accounts_engine.record_pension_fee(
            aid, (today - timedelta(days=days_ago)).isoformat(), units_removed=removed, unit_price=1.0)
        held -= removed
    return aid


@pytest.mark.db
def test_pension_annual_fee_needs_two_fees():
    no_fee = _pension_with_fees("PensionFeeNoneAcc", [])
    one_fee = _pension_with_fees("PensionFeeOneAcc", [10])
    empty = {"amount": None, "estimated": None, "annual_rate_pct": None}
    assert accounts_engine.pension_annual_fee(no_fee, 5000.0) == empty
    assert accounts_engine.pension_annual_fee(one_fee, 5000.0) == empty


@pytest.mark.db
def test_pension_annual_fee_estimates_missing_periods_under_a_year():
    aid = _pension_with_fees("PensionFeeShortAcc", [95, 65, 35, 5])
    value = 5000.0
    result = accounts_engine.pension_annual_fee(aid, value)

    fees_per_year = 365 / 30
    expected_estimate = (round(fees_per_year) - 4) * 0.01 * value
    assert result["estimated"] == pytest.approx(expected_estimate, abs=0.01)
    assert result["estimated"] > 0
    actual = sum(
        t["quantity"] * t["unit_price"] for t in accounts_engine.get_transactions(aid) if t["txn_type"] == "Sell"
    )
    assert result["amount"] == pytest.approx(actual + expected_estimate, abs=0.02)
    assert result["annual_rate_pct"] == pytest.approx(0.01 * fees_per_year * 100, abs=0.001)


@pytest.mark.db
def test_pension_annual_fee_has_no_estimate_when_a_year_of_fees_is_recorded():
    aid = _pension_with_fees("PensionFeeFullAcc", [5 + 25 * i for i in range(15)])
    result = accounts_engine.pension_annual_fee(aid, 5000.0)
    assert result["estimated"] == 0
    actual = sum(
        t["quantity"] * t["unit_price"] for t in accounts_engine.get_transactions(aid) if t["txn_type"] == "Sell"
    )
    assert result["amount"] == pytest.approx(actual, abs=0.02)
    assert result["annual_rate_pct"] == pytest.approx(0.01 * 365 / 25 * 100, abs=0.001)


@pytest.mark.db
def test_pension_annual_fee_excludes_fees_older_than_a_year_from_amount_but_not_rate():
    aid = _pension_with_fees("PensionFeeOldAcc", [455, 425, 395, 365 + 5, 35, 5])
    result = accounts_engine.pension_annual_fee(aid, 5000.0)
    recent = [
        t for t in accounts_engine.get_transactions(aid)
        if t["txn_type"] == "Sell" and t["txn_date"][:10] >= _days_ago_str(36)
    ]
    assert len(recent) == 2
    actual_recent = sum(t["quantity"] * t["unit_price"] for t in recent)
    fees_per_year = 365 / 30
    estimate = (round(fees_per_year) - 2) * 0.01 * 5000.0
    assert result["estimated"] == pytest.approx(estimate, abs=0.01)
    assert result["amount"] == pytest.approx(actual_recent + estimate, abs=0.02)
    assert result["annual_rate_pct"] == pytest.approx(0.01 * fees_per_year * 100, abs=0.001)


def _days_ago_str(days: int) -> str:
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc).date() - timedelta(days=days)).isoformat()


@pytest.mark.db
def test_pension_activities_running_units_tracks_buys_and_sells():
    aid = create_account("PensionActivitiesAcc", "GBP", account_type="Pension")
    accounts_engine.record_pension_contribution(aid, "2026-01-01", 1000.0, unit_price=1.00)
    accounts_engine.record_pension_fee(aid, "2026-02-01", units_removed=5.0, unit_price=1.10)
    accounts_engine.record_pension_contribution(aid, "2026-03-01", 500.0, unit_price=1.25)

    rows = accounts_engine.pension_activities(aid)
    assert [r["running_units"] for r in rows] == [1000.0, 995.0, 1395.0]


@pytest.mark.db
def test_pension_value_snapshot_excludes_cash_balance():
    """Regression: cash_balance() returns initial_cash as a baseline for every account type, but
    Pension has no real cash sub-ledger — that baseline must not leak into the value snapshot's
    cash_value/total_value, or the chart (total_value) stops matching the Pension Value tile
    (equity_value alone)."""
    aid = create_account("PensionSnapshotCashAcc", "GBP", account_type="Pension", initial_cash=1000.0)
    accounts_engine.record_pension_contribution(aid, "2026-01-01", 1000.0, unit_price=1.00)

    accounts_engine.resnapshot_account(aid)

    from db.database import get_value_history
    today = get_value_history(aid)[-1]
    assert today["cash_value"] == 0.0
    assert today["total_value"] == today["equity_value"]


@pytest.mark.db
def test_sync_pension_opening_balance_creates_holding():
    """Regression: opening_balance_units/initial_cash were stored but never materialized into the
    ledger, so units_as_of stayed 0 and Admin Fee could never deduct from a pre-existing balance."""
    from db.database import get_account, get_transactions, update_account
    aid = create_account("SyncOpeningBalanceAcc", "GBP", account_type="Pension")
    update_account(aid, initial_cash=70000.0, opening_balance_units=70000.0, opened_date="2024-01-01")

    accounts_engine.sync_pension_opening_balance(aid)

    assert accounts_engine.pension_units_as_of(aid, "2024-01-01") == 70000.0
    rows = accounts_engine.holdings_with_market_value(aid)
    assert rows[0]["shares"] == 70000.0
    assert rows[0]["buy_price"] == 1.0   # 70000 / 70000

    acc = get_account(aid)
    txn_id = acc["opening_balance_txn_id"]
    assert txn_id is not None
    txns = get_transactions(aid)
    assert any(t["id"] == txn_id and t["txn_date"] == "2024-01-01" for t in txns)


@pytest.mark.db
def test_sync_pension_opening_balance_updates_in_place_not_duplicated():
    from db.database import get_account, get_transactions, update_account
    aid = create_account("SyncOpeningBalanceUpdateAcc", "GBP", account_type="Pension")
    update_account(aid, initial_cash=1000.0, opening_balance_units=1000.0, opened_date="2024-01-01")
    accounts_engine.sync_pension_opening_balance(aid)
    first_txn_id = get_account(aid)["opening_balance_txn_id"]

    update_account(aid, initial_cash=2000.0, opening_balance_units=1000.0)
    accounts_engine.sync_pension_opening_balance(aid)

    acc = get_account(aid)
    assert acc["opening_balance_txn_id"] == first_txn_id   # same transaction, updated in place
    assert accounts_engine.pension_units_as_of(aid, "2024-01-01") == 1000.0
    rows = accounts_engine.holdings_with_market_value(aid)
    assert rows[0]["buy_price"] == 2.0   # 2000 / 1000
    assert len([t for t in get_transactions(aid) if t["txn_type"] == "Buy"]) == 1


@pytest.mark.db
def test_sync_pension_opening_balance_removed_when_fields_cleared():
    from db.database import get_account, update_account
    aid = create_account("SyncOpeningBalanceClearAcc", "GBP", account_type="Pension")
    update_account(aid, initial_cash=1000.0, opening_balance_units=1000.0, opened_date="2024-01-01")
    accounts_engine.sync_pension_opening_balance(aid)
    assert get_account(aid)["opening_balance_txn_id"] is not None

    update_account(aid, opening_balance_units=None)
    accounts_engine.sync_pension_opening_balance(aid)

    assert get_account(aid)["opening_balance_txn_id"] is None
    assert accounts_engine.pension_units_as_of(aid, "2024-01-01") == 0.0


@pytest.mark.db
def test_sync_pension_opening_balance_noop_for_house_account():
    from db.database import get_account
    aid = create_account("SyncOpeningBalanceHouseAcc", "GBP", account_type="House")
    accounts_engine.sync_pension_opening_balance(aid)
    assert get_account(aid)["opening_balance_txn_id"] is None


@pytest.mark.db
def test_sync_house_purchase_price_seeds_first_price_history_row():
    from db.database import get_price_history, update_account
    aid = create_account("SyncHousePurchaseAcc", "GBP", account_type="House")
    update_account(aid, initial_cash=300000.0, opened_date="2020-03-15")

    accounts_engine.sync_house_purchase_price(aid)

    history = get_price_history(aid)
    assert history == [{
        "id": history[0]["id"], "account_id": aid, "price_date": "2020-03-15",
        "price": 300000.0, "source": "purchase", "created_at": history[0]["created_at"],
    }]


@pytest.mark.db
def test_sync_house_purchase_price_updates_in_place_not_duplicated():
    from db.database import get_price_history, update_account
    aid = create_account("SyncHousePurchaseUpdateAcc", "GBP", account_type="House")
    update_account(aid, initial_cash=300000.0, opened_date="2020-03-15")
    accounts_engine.sync_house_purchase_price(aid)

    update_account(aid, initial_cash=325000.0)
    accounts_engine.sync_house_purchase_price(aid)

    history = get_price_history(aid)
    assert len(history) == 1
    assert history[0]["price"] == 325000.0
    assert history[0]["price_date"] == "2020-03-15"


@pytest.mark.db
def test_sync_house_purchase_price_noop_for_pension_account_or_unset_cash():
    from db.database import get_price_history
    aid = create_account("SyncHousePurchaseNoopAcc", "GBP", account_type="Pension")
    accounts_engine.sync_house_purchase_price(aid)
    assert get_price_history(aid) == []

    aid2 = create_account("SyncHousePurchaseNoCashAcc", "GBP", account_type="House")
    accounts_engine.sync_house_purchase_price(aid2)
    assert get_price_history(aid2) == []


def test_filter_value_history_by_period():
    from datetime import datetime, timedelta, timezone
    today = datetime.now(timezone.utc).date()
    history = [
        {"snapshot_date": (today - timedelta(days=400)).isoformat(), "total_value": 100},
        {"snapshot_date": (today - timedelta(days=200)).isoformat(), "total_value": 110},
        {"snapshot_date": (today - timedelta(days=40)).isoformat(), "total_value": 120},
        {"snapshot_date": (today - timedelta(days=5)).isoformat(), "total_value": 130},
    ]

    assert accounts_engine.filter_value_history_by_period(history, "max") == history
    assert [r["total_value"] for r in accounts_engine.filter_value_history_by_period(history, "1y")] == [110, 120, 130]
    assert [r["total_value"] for r in accounts_engine.filter_value_history_by_period(history, "1m")] == [130]
    assert accounts_engine.filter_value_history_by_period([], "1m") == []


@pytest.mark.db
def test_reconcile_cash_books_signed_adjustment():
    from db.database import get_transactions
    aid = create_account("ReconcileAcc", "GBP", initial_cash=1000.0)

    result = accounts_engine.reconcile_cash(aid, 990.0)
    assert result["delta"] == -10.0
    assert result["computed_balance"] == 1000.0
    assert result["txn_id"] is not None

    txns = get_transactions(aid)
    adj = next(t for t in txns if t["id"] == result["txn_id"])
    assert adj["txn_type"] == "Cash"
    assert adj["unit_price"] == -10.0
    assert bool(adj["is_adjustment"]) is True
    assert accounts_engine.cash_balance(aid) == 990.0


@pytest.mark.db
def test_reconcile_cash_is_noop_when_already_balanced():
    aid = create_account("ReconcileNoopAcc", "GBP", initial_cash=500.0)

    result = accounts_engine.reconcile_cash(aid, 500.0)
    assert result["txn_id"] is None
    assert result["delta"] == 0.0
    assert result["computed_balance"] == 500.0


def _seed_market_pulse(ticker: str, price: float, last_updated: float) -> None:
    conn = None
    try:
        conn = get_connection()
        conn.execute(
            "INSERT OR REPLACE INTO market_pulse_cache "
            "(ticker, name, price, change_pts, change_pct, is_positive, last_updated) "
            "VALUES (?, ?, ?, 0, 0, 1, ?)",
            (ticker, ticker, price, last_updated),
        )
        conn.commit()
    finally:
        if conn:
            conn.close()


def _yesterday_utc_str() -> str:
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")


@pytest.mark.db
def test_current_price_map_prefers_market_pulse_cache_when_newer_than_stock_signals():
    import time

    aid = create_account("LivePriceAcc", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZLIVE", currency="GBP",
                    quantity=10, unit_price=100, exchange_rate=1.0)
    _seed_stock_signal("ZZLIVE", 100.0, "GBP", last_updated=_yesterday_utc_str())
    _seed_market_pulse("ZZLIVE", 150.0, time.time())

    prices = accounts_engine.current_price_map(["ZZLIVE"])
    assert prices["ZZLIVE"] == (150.0, "GBP")


@pytest.mark.db
def test_current_price_map_prefers_cache_even_when_many_minutes_old():
    """Regression test: a market_pulse_cache price 15+ minutes old (well past the old 2x
    REFRESH_RATE=120s cliff) must still be preferred over the once-nightly stock_signals value
    — the background scan that keeps the cache warm runs every ~10 minutes, far coarser than
    the UI's own poll rate, so an absolute-age cutoff discarded good data most of the time."""
    import time

    aid = create_account("SlightlyOldCacheAcc", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZOLDCACHE", currency="GBP",
                    quantity=10, unit_price=100, exchange_rate=1.0)
    _seed_stock_signal("ZZOLDCACHE", 100.0, "GBP", last_updated=_yesterday_utc_str())
    _seed_market_pulse("ZZOLDCACHE", 150.0, time.time() - 900)  # 15 minutes old

    prices = accounts_engine.current_price_map(["ZZOLDCACHE"])
    assert prices["ZZOLDCACHE"] == (150.0, "GBP")


@pytest.mark.db
def test_current_price_map_falls_back_to_stock_signals_when_cache_older_than_signals():
    """When market_pulse_cache holds a snapshot from before the last nightly scan (the narrow
    overnight window right after the nightly close-price update but before the next session's
    first live tick), stock_signals' own newer value should win."""
    import time

    from datetime import datetime, timezone

    aid = create_account("StalePriceAcc", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZSTALE", currency="GBP",
                    quantity=10, unit_price=100, exchange_rate=1.0)
    _seed_market_pulse("ZZSTALE", 150.0, time.time() - 99999)
    _seed_stock_signal(
        "ZZSTALE", 100.0, "GBP",
        last_updated=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
    )

    prices = accounts_engine.current_price_map(["ZZSTALE"])
    assert prices["ZZSTALE"] == (100.0, "GBP")


@pytest.mark.db
def test_current_price_map_keeps_cache_price_when_signals_only_marginally_newer():
    """Regression test (found 2026-07-13): Crash & Moonshot freezes market_pulse_cache at its
    own configured END_TIME (e.g. 21:00 local), but the nightly Quantamental Analysis Engine writes a fresh
    stock_signals timestamp ~1-2h later. A bare "whichever timestamp is newer" comparison flipped
    to the nightly price for that gap every single night — even when market_pulse_cache was still
    correctly holding the day's real close — because stock_signals' write is trivially newer.
    Within _STOCK_SIGNALS_OVERRIDE_MIN_GAP_SECONDS, the cache price must still win."""
    import time
    from datetime import datetime, timezone

    aid = create_account("NightlyRaceAcc", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZRACE", currency="GBP",
                    quantity=10, unit_price=100, exchange_rate=1.0)
    _seed_market_pulse("ZZRACE", 150.0, time.time() - 7200)  # frozen 2h ago (Crash & Moonshot's cutoff)
    _seed_stock_signal(
        "ZZRACE", 100.0, "GBP",
        last_updated=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),  # just written
    )

    prices = accounts_engine.current_price_map(["ZZRACE"])
    assert prices["ZZRACE"] == (150.0, "GBP")


@pytest.mark.db
def test_a_holiday_scan_of_the_same_close_keeps_the_time_the_quote_was_made(monkeypatch):
    now = time.time()
    _seed_stock_signal("ZZHOLIDAY", 100.0, "USD", datetime.fromtimestamp(now - 3600, timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
    conn = get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO market_pulse_cache (ticker, name, price, last_updated, regular_quote_time) VALUES ('ZZHOLIDAY', 'Z', 100.0, ?, ?)",
            (now - 20 * 3600, now - 21 * 3600))
        conn.commit()
        for market_open, quote_time in ((False, now - 21 * 3600), (True, pytest.approx(now - 3600, abs=2))):
            monkeypatch.setattr(accounts_engine.market_session_helpers, "quote_session_floor", lambda *a, **k: (market_open, now - 22 * 3600))
            assert accounts_engine.quote_times(["ZZHOLIDAY"]) == {"ZZHOLIDAY": quote_time}
    finally:
        conn.execute("DELETE FROM market_pulse_cache WHERE ticker = 'ZZHOLIDAY'")
        conn.commit()
        conn.close()


@pytest.mark.db
def test_current_price_map_falls_back_when_no_cache_row():
    aid = create_account("NoCachePriceAcc", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZNOCACHE", currency="GBP",
                    quantity=10, unit_price=100, exchange_rate=1.0)
    _seed_stock_signal("ZZNOCACHE", 100.0, "GBP")

    prices = accounts_engine.current_price_map(["ZZNOCACHE"])
    assert prices["ZZNOCACHE"] == (100.0, "GBP")


@pytest.mark.db
def test_current_price_map_never_returns_extended_hours_price():
    """Regression: current_price_map() (and everything downstream — P&L, totals, Home Assistant)
    must only ever see market_pulse_cache.price, never extended_price, even when an after-hours
    tick is cached alongside it."""
    import time

    aid = create_account("ExtHoursAcc", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZEXTHRS", currency="GBP",
                    quantity=10, unit_price=100, exchange_rate=1.0)
    _seed_stock_signal("ZZEXTHRS", 100.0, "GBP", last_updated=_yesterday_utc_str())

    conn = None
    try:
        conn = get_connection()
        conn.execute(
            "INSERT OR REPLACE INTO market_pulse_cache "
            "(ticker, name, price, change_pts, change_pct, is_positive, last_updated, "
            "extended_price, extended_change_pts, extended_change_pct, extended_session) "
            "VALUES (?, ?, ?, 0, 0, 1, ?, ?, 0, 0, ?)",
            ("ZZEXTHRS", "ZZEXTHRS", 150.0, time.time(), 999.0, "post"),
        )
        conn.commit()
    finally:
        if conn:
            conn.close()

    prices = accounts_engine.current_price_map(["ZZEXTHRS"])
    assert prices["ZZEXTHRS"] == (150.0, "GBP")


@pytest.mark.db
def test_oldest_quote_epoch_is_the_cache_time_when_the_cache_price_is_used():
    import time

    live_epoch = time.time() - 600
    _seed_stock_signal("ZZQLIVE", 100.0, "GBP", last_updated=_yesterday_utc_str())
    _seed_market_pulse("ZZQLIVE", 150.0, live_epoch)

    assert accounts_engine.oldest_quote_epoch(["ZZQLIVE"]) == pytest.approx(live_epoch)


@pytest.mark.db
def test_oldest_quote_epoch_is_the_stock_signals_time_when_the_fallback_price_is_used():
    from db.helpers import parse_utc_epoch

    stored = "2026-10-01 09:00:00"
    _seed_stock_signal("ZZQFALL", 100.0, "GBP", last_updated=stored)
    _seed_market_pulse("ZZQFALL", 150.0, parse_utc_epoch(stored) - 7 * 3600)
    _seed_stock_signal("ZZQNOCACHE", 100.0, "GBP", last_updated="2026-10-02 09:00:00")

    assert accounts_engine.current_price_map(["ZZQFALL"])["ZZQFALL"][0] == 100.0
    assert accounts_engine.oldest_quote_epoch(["ZZQFALL"]) == parse_utc_epoch(stored)
    assert accounts_engine.oldest_quote_epoch(["ZZQNOCACHE"]) == parse_utc_epoch("2026-10-02 09:00:00")


@pytest.mark.db
def test_oldest_quote_epoch_takes_the_oldest_and_ignores_unpriced_and_empty_input():
    from db.helpers import parse_utc_epoch

    _seed_stock_signal("ZZQOLD", 10.0, "GBP", last_updated="2026-10-01 09:00:00")
    _seed_stock_signal("ZZQNEW", 10.0, "GBP", last_updated="2026-10-05 09:00:00")

    assert accounts_engine.oldest_quote_epoch(["ZZQNEW", "ZZQOLD"]) == parse_utc_epoch("2026-10-01 09:00:00")
    assert accounts_engine.oldest_quote_epoch(["ZZQNEW", "ZZQNOSUCH"]) == parse_utc_epoch("2026-10-05 09:00:00")
    assert accounts_engine.oldest_quote_epoch(["ZZQNOSUCH"]) is None
    assert accounts_engine.oldest_quote_epoch([]) is None


@pytest.mark.db
def test_oldest_quote_epoch_can_skip_daily_priced_funds():
    from db.helpers import parse_utc_epoch

    _seed_stock_signal("0PZZQFUND.L", 285.0, "GBP", last_updated="2026-10-01 09:00:00")
    _seed_stock_signal("ZZQSTOCK", 10.0, "GBP", last_updated="2026-10-05 09:00:00")
    both = ["0PZZQFUND.L", "ZZQSTOCK"]

    assert accounts_engine.oldest_quote_epoch(both) == parse_utc_epoch("2026-10-01 09:00:00")
    assert accounts_engine.oldest_quote_epoch(both, skip_daily_priced=True) == parse_utc_epoch("2026-10-05 09:00:00")
    assert accounts_engine.oldest_quote_epoch(["0PZZQFUND.L"], skip_daily_priced=True) is None
    assert accounts_engine.oldest_quote_epoch(["0PZZQFUND.L"]) == parse_utc_epoch("2026-10-01 09:00:00")


def test_analytic_prices_carry_no_quote_time_and_keep_the_two_item_price_shape():
    from unittest.mock import patch

    with patch("accounts.treasury_bill_engine.current_price_for_ticker", return_value=(99.5, "GBP")), \
            patch("accounts.treasury_bill_engine.parse_tbill_buy_txn_id", return_value=7):
        assert accounts_engine.oldest_quote_epoch(["TBILL-7"]) is None
        assert accounts_engine.current_price_map(["TBILL-7"]) == {"TBILL-7": (99.5, "GBP")}


@pytest.mark.db
def test_total_value_is_cash_plus_equity():
    aid = create_account("TotalValueAcc", "GBP", initial_cash=500.0)
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZTOTVAL", currency="GBP",
                    quantity=10, unit_price=100, exchange_rate=1.0)
    _seed_stock_signal("ZZTOTVAL", 120.0, "GBP")

    assert accounts_engine.total_value(aid) == 500.0 - 1000.0 + 1200.0


@pytest.mark.db
def test_total_value_none_for_missing_account():
    assert accounts_engine.total_value(999999) is None


@pytest.mark.db
def test_unrealized_pnl_matches_holdings_delta():
    aid = create_account("UnrealizedAcc", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZUNREAL", currency="GBP",
                    quantity=10, unit_price=100, exchange_rate=1.0)
    _seed_stock_signal("ZZUNREAL", 130.0, "GBP")

    assert accounts_engine.unrealized_pnl(aid) == 300.0            # 10 * (130 - 100)


@pytest.mark.db
def test_period_returns_none_with_no_snapshot_history():
    aid = create_account("NoHistoryAcc", "GBP", initial_cash=100.0)
    returns = accounts_engine.period_returns(aid)
    assert set(returns) == set(accounts_engine._RETURN_WINDOWS)
    assert all(v is None for v in returns.values())


@pytest.mark.db
def test_period_returns_excludes_deposit_effect():
    from db.database import upsert_value_snapshot
    from datetime import datetime, timedelta, timezone

    aid = create_account("PeriodReturnAcc", "GBP", initial_cash=1000.0)
    yesterday = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
    upsert_value_snapshot(aid, yesterday, 1000.0, 1000.0, 0.0, 1000.0)

    # A same-day £500 top-up should not look like a £500 gain in the 1-day return.
    add_transaction(aid, "Cash", datetime.now(timezone.utc).date().isoformat(), unit_price=500)

    returns = accounts_engine.period_returns(aid)
    assert returns["1d"] == 0.0


@pytest.mark.db
def test_period_returns_are_currency_not_percent():
    """A real gain against a tiny starting baseline must stay a sane £ figure, not blow up into
    a huge percentage — this is the whole reason period_returns returns currency, not %. If this
    were still dividing by start_value, a real gain of £500 on a £10 baseline would read as
    +5000.0 instead of +500.0."""
    from db.database import upsert_value_snapshot
    from datetime import datetime, timedelta, timezone

    aid = create_account("CurrencyReturnAcc", "GBP", initial_cash=10.0)
    yesterday = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
    upsert_value_snapshot(aid, yesterday, 10.0, 10.0, 0.0, 10.0)

    # No contributions today — the whole £500 move is a real gain, not a deposit.
    add_transaction(aid, "Buy", datetime.now(timezone.utc).date().isoformat(),
                     ticker="ZZCURRENCY", currency="GBP", quantity=1, unit_price=1, exchange_rate=1.0)
    _seed_stock_signal("ZZCURRENCY", 501.0, "GBP")

    returns = accounts_engine.period_returns(aid)
    assert returns["1d"] == 500.0


@pytest.mark.db
def test_period_returns_falls_back_to_earliest_snapshot_for_young_account():
    from db.database import upsert_value_snapshot
    from datetime import datetime, timedelta, timezone

    aid = create_account("YoungAcc", "GBP", initial_cash=1000.0)
    ten_days_ago = (datetime.now(timezone.utc).date() - timedelta(days=10)).isoformat()
    upsert_value_snapshot(aid, ten_days_ago, 1000.0, 1000.0, 0.0, 1000.0)

    returns = accounts_engine.period_returns(aid)
    # 1y window has no snapshot that old, so it must fall back to the earliest (only) snapshot
    # rather than returning None or erroring.
    assert returns["1y"] == 0.0


@pytest.mark.db
def test_period_returns_computes_live_when_target_is_newer_than_latest_snapshot():
    """When target_date falls after every snapshot we have (the nightly job hasn't caught up yet
    -- e.g. the gap each night between local midnight and ACCOUNT_VALUE_SNAPSHOT.TIME, or several
    consecutive missed runs), period_returns() must compute that day live from parquet/ledger via
    _value_as_of_date() rather than either silently using an older stale baseline or giving up and
    returning None -- a live-computed baseline is strictly better than both."""
    from db.database import upsert_value_snapshot
    from datetime import datetime, timedelta, timezone

    aid = create_account("RecentGapAcc", "GBP", initial_cash=1000.0)
    five_days_ago = (datetime.now(timezone.utc).date() - timedelta(days=5)).isoformat()
    upsert_value_snapshot(aid, five_days_ago, 1000.0, 1000.0, 0.0, 1000.0)

    returns = accounts_engine.period_returns(aid)
    # No stored snapshot for "yesterday" (the 1d target) — computed live instead: a cash-only
    # account with no price-moving holdings has had no real gain, so this is genuinely 0.0, not None.
    assert returns["1d"] == 0.0
    assert returns["1y"] == 0.0


@pytest.mark.db
def test_period_returns_none_when_gap_is_in_older_history():
    """A gap *within* existing history (distinct from the target-is-newer-than-latest-snapshot
    case above) — e.g. a genuinely missed nightly run weeks ago, with normal snapshots both before
    and after it — must still surface as None for the window it falls in, since no live-fallback
    applies once a more recent snapshot already exists."""
    from db.database import upsert_value_snapshot
    from datetime import datetime, timedelta, timezone

    aid = create_account("OlderGapAcc", "GBP", initial_cash=1000.0)
    ten_days_ago = (datetime.now(timezone.utc).date() - timedelta(days=10)).isoformat()
    yesterday = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
    upsert_value_snapshot(aid, ten_days_ago, 1000.0, 1000.0, 0.0, 1000.0)
    upsert_value_snapshot(aid, yesterday, 1000.0, 1000.0, 0.0, 1000.0)

    returns = accounts_engine.period_returns(aid)
    # 1w target (today-7) falls between the two snapshots, nearer to the 10-day-old one — a
    # 3-day gap, over _MAX_BASELINE_GAP_DAYS, and not newer than the latest snapshot (yesterday's
    # exists), so no live fallback applies.
    assert returns["1w"] is None
    # 1d target (yesterday) has an exact snapshot — unaffected by the gap further back.
    assert returns["1d"] == 0.0


@pytest.mark.db
def test_snapshot_all_accounts_isolates_per_account_failure():
    """One account's pricing failure must not skip the snapshot for every account after it —
    prior behavior let a single exception abort the whole nightly loop, leaving later accounts
    with a stale baseline until a manual re-run."""
    from datetime import datetime, timedelta, timezone
    from unittest.mock import patch

    aid_ok = create_account("GoodAcc", "GBP", initial_cash=100.0)
    aid_bad = create_account("BadAcc", "GBP", initial_cash=100.0)
    aid_ok2 = create_account("GoodAcc2", "GBP", initial_cash=100.0)

    original = accounts_engine._equity_value_for_account_with_breakdown

    def _boom(acc, open_holdings, at_cost=None):
        if acc["id"] == aid_bad:
            raise RuntimeError("price fetch failed")
        return original(acc, open_holdings, at_cost)

    with patch("accounts.accounts_engine._equity_value_for_account_with_breakdown", side_effect=_boom):
        with pytest.raises(RuntimeError, match="BadAcc"):
            accounts_engine.snapshot_all_accounts()

    # snapshot_all_accounts() runs shortly after midnight and labels the row for the trading
    # day that just closed (today - 1), not the calendar day the job happens to execute in.
    snapshot_date = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
    history_ok = accounts_engine.get_value_history(aid_ok)
    history_bad = accounts_engine.get_value_history(aid_bad)
    history_ok2 = accounts_engine.get_value_history(aid_ok2)
    assert any(row["snapshot_date"] == snapshot_date for row in history_ok)
    assert not any(row["snapshot_date"] == snapshot_date for row in history_bad)
    assert any(row["snapshot_date"] == snapshot_date for row in history_ok2)


@pytest.mark.db
def test_money_weighted_return_none_with_no_contributions():
    aid = create_account("NoContribAcc", "GBP", initial_cash=0.0, opened_date="2026-01-01")
    assert accounts_engine.money_weighted_return(aid) is None


@pytest.mark.db
def test_money_weighted_return_flat_when_value_matches_contributions():
    aid = create_account("FlatMwrrAcc", "GBP", initial_cash=1000.0, opened_date="2026-01-01")
    result = accounts_engine.money_weighted_return(aid)
    assert result == 0.0


@pytest.mark.db
def test_refresh_performance_cache_writes_a_row_get_performance_cache_returns():
    from db.database import get_performance_cache

    aid = create_account("RefreshCacheAcc", "GBP", initial_cash=1000.0)
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZREFRESH", currency="GBP",
                    quantity=10, unit_price=100, exchange_rate=1.0)
    _seed_stock_signal("ZZREFRESH", 120.0, "GBP")

    accounts_engine.refresh_performance_cache(aid)

    cached = get_performance_cache(aid)
    assert cached is not None
    assert cached["total_value"] == accounts_engine.total_value(aid)
    assert cached["unrealized_pnl"] == 200.0
    summary = accounts_engine.account_summary(aid)
    assert cached["realized_pnl"] == summary["realized_pnl"]
    assert cached["dividend_income"] == summary["dividend"]
    assert cached["interest_income"] == summary["interest"]
    assert cached["priced_at_cost_count"] == 0


@pytest.mark.db
def test_refresh_performance_cache_counts_holdings_valued_at_cost():
    from db.database import get_performance_cache

    aid = create_account("CacheAtCostAcc", "GBP", initial_cash=1000.0)
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZCACHEPRICED", currency="GBP",
                    quantity=10, unit_price=100, exchange_rate=1.0)
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZCACHENOPRICE", currency="GBP",
                    quantity=5, unit_price=100, exchange_rate=1.0)
    _seed_stock_signal("ZZCACHEPRICED", 120.0, "GBP")

    accounts_engine.refresh_performance_cache(aid)

    assert get_performance_cache(aid)["priced_at_cost_count"] == 1


@pytest.mark.db
def test_refresh_performance_cache_reads_the_account_once(monkeypatch):
    from db.database import get_performance_cache, upsert_value_snapshot
    from datetime import datetime, timedelta, timezone

    _seed_stock_signal("ZZPERFONCE", 12.0, "GBP")
    aid = create_account("PerfCacheOnceAcc", "GBP", initial_cash=1000.0, opened_date="2026-01-01")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZPERFONCE", currency="GBP",
                    quantity=20, unit_price=10, exchange_rate=1.0)
    add_transaction(aid, "Cash", "2026-01-06", unit_price=250)
    yesterday = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
    upsert_value_snapshot(aid, yesterday, 1100.0, 900.0, 200.0, 1000.0)

    accounts_engine.refresh_performance_cache(aid)
    expected = get_performance_cache(aid)

    reads = {"account": 0, "transactions": 0, "prices": 0, "ledger": 0}
    for name, attr in (("account", "get_account"), ("transactions", "get_transactions"),
                       ("prices", "current_price_map"), ("ledger", "_ledger_for_account")):
        real = getattr(accounts_engine, attr)

        def wrapper(*args, _name=name, _real=real, **kwargs):
            reads[_name] += 1
            return _real(*args, **kwargs)

        monkeypatch.setattr(accounts_engine, attr, wrapper)

    accounts_engine.refresh_performance_cache(aid)

    assert reads == {"account": 1, "transactions": 1, "prices": 1, "ledger": 1}
    refreshed = get_performance_cache(aid)
    for column in ("total_value", "equity_value", "cash_balance", "unrealized_pnl", "return_1d",
                   "return_1w", "return_1y", "mwrr", "realized_pnl", "dividend_income",
                   "interest_income", "priced_at_cost_count"):
        assert refreshed[column] == expected[column], column


@pytest.mark.db
def test_shared_inputs_give_the_same_returns_and_contributions(monkeypatch):
    from db.database import upsert_value_snapshot
    from datetime import datetime, timedelta, timezone

    _seed_stock_signal("ZZRETINPUTS", 15.0, "GBP")
    aid = create_account("ReturnsInputsAcc", "GBP", initial_cash=500.0, opened_date="2026-01-01")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZRETINPUTS", currency="GBP",
                    quantity=10, unit_price=10, exchange_rate=1.0)
    add_transaction(aid, "Cash", "2026-01-07", unit_price=300)
    yesterday = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
    upsert_value_snapshot(aid, yesterday, 800.0, 700.0, 100.0, 500.0)

    inputs = accounts_engine.AccountInputs(aid)
    assert accounts_engine.net_contributions(aid, inputs) == accounts_engine.net_contributions(aid)
    assert accounts_engine.period_returns(aid, inputs) == accounts_engine.period_returns(aid)
    assert accounts_engine.money_weighted_return(aid, inputs) == accounts_engine.money_weighted_return(aid)

    missing = accounts_engine.AccountInputs(999999)
    assert accounts_engine.net_contributions(999999, missing) == 0.0
    assert accounts_engine.money_weighted_return(999999, missing) is None
    assert accounts_engine.period_returns(999999, missing) == accounts_engine.period_returns(999999)


@pytest.mark.db
def test_backfill_currency_breakdown_matches_total_equity_across_two_currencies(monkeypatch, tmp_path):
    idx = pd.date_range("2025-01-01", "2025-01-05", freq="D")
    gbp_df = pd.DataFrame({"Close": [10.0] * len(idx)}, index=idx)
    usd_df = pd.DataFrame({"Close": [20.0] * len(idx)}, index=idx)
    gbp_df.to_parquet(tmp_path / "ZZCURRGBP.parquet")
    usd_df.to_parquet(tmp_path / "ZZCURRUSD.parquet")
    monkeypatch.setattr(accounts_engine, "HISTORICAL_DIR", tmp_path)
    _seed_stock_signal("ZZCURRGBP", 10.0, "GBP")
    _seed_stock_signal("ZZCURRUSD", 20.0, "USD")
    monkeypatch.setattr(accounts_engine, "fx_rate_on_date", lambda currency, date_str, **_: 0.5 if currency == "USD" else 1.0)

    aid = create_account("CurrencyBreakdownAcc", "GBP")
    add_transaction(aid, "Buy", "2025-01-01", ticker="ZZCURRGBP", currency="GBP",
                     quantity=3, unit_price=10, exchange_rate=1.0)
    add_transaction(aid, "Buy", "2025-01-01", ticker="ZZCURRUSD", currency="USD",
                     quantity=2, unit_price=20, exchange_rate=0.5)

    accounts_engine.backfill_value_history(aid)

    from db.database import get_value_history, get_value_history_currency
    total_history = {row["snapshot_date"]: row for row in get_value_history(aid)}
    currency_history = get_value_history_currency(aid)
    assert currency_history
    by_date: dict = {}
    for row in currency_history:
        by_date.setdefault(row["snapshot_date"], []).append(row)
    currencies_seen = {row["currency"] for row in currency_history}
    assert {"GBP", "USD"} <= currencies_seen
    for date_str, rows in by_date.items():
        summed_base = sum(r["equity_value_base"] for r in rows)
        assert round(summed_base, 2) == round(total_history[date_str]["equity_value"], 2)


@pytest.mark.db
def test_migrate_db_creates_account_value_history_currency_table():
    import sqlite3
    from db import schema as db_schema
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
    assert "account_value_history_currency" not in [r["name"] for r in cursor.fetchall()]

    db_schema.migrate_db(conn, cursor)

    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='account_value_history_currency'")
    assert cursor.fetchone() is not None
    cursor.execute("PRAGMA table_info(account_value_history_currency)")
    columns = {row["name"] for row in cursor.fetchall()}
    assert columns == {"account_id", "snapshot_date", "currency", "equity_value_native", "equity_value_base", "fx_rate"}
    conn.close()


@pytest.mark.db
def test_held_tickers_lightweight_includes_trading_account_tickers():
    aid = create_account("LightweightTickersAcc", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZLIGHT", currency="GBP",
                    quantity=10, unit_price=100, exchange_rate=1.0)

    tickers = accounts_engine.held_tickers_lightweight()
    assert "ZZLIGHT" in tickers


@pytest.mark.db
def test_held_tickers_lightweight_drops_a_fully_sold_ticker_but_not_a_partly_sold_one():
    first, second = create_account("LightweightSoldA", "GBP"), create_account("LightweightSoldB", "GBP")
    for ticker, bought, sold, account in (("ZZSOLD", 0.3, 0.1, first), ("ZZSOLD", 0.0, 0.2, first), ("ZZPART", 10, 4, first), ("ZZELSE", 5, 5, first), ("ZZELSE", 3, 0, second)):
        for kind, quantity, day in (("Buy", bought, "2026-01-05"), ("Sell", sold, "2026-02-05")):
            if quantity:
                add_transaction(account, kind, day, ticker=ticker, currency="GBP", quantity=quantity, unit_price=100, exchange_rate=1.0)

    tickers = accounts_engine.held_tickers_lightweight()
    assert "ZZSOLD" not in tickers and {"ZZPART", "ZZELSE"} <= set(tickers)


@pytest.mark.db
def test_held_tickers_lightweight_excludes_non_trading_accounts():
    pension_aid = create_account("LightweightPensionAcc", "GBP", account_type="Pension")
    from accounts.account_scraper_engine import pension_ticker
    accounts_engine.record_pension_contribution(pension_aid, "2026-01-01", 100.0, unit_price=1.0)

    tickers = accounts_engine.held_tickers_lightweight()
    assert pension_ticker(pension_aid) not in tickers


@pytest.mark.db
def test_held_tickers_lightweight_excludes_ignored_tickers(monkeypatch):
    aid = create_account("LightweightIgnoredAcc", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZIGNORED", currency="GBP",
                    quantity=10, unit_price=100, exchange_rate=1.0)
    monkeypatch.setattr(accounts_engine, "load_config", lambda: {"IGNORED_TICKERS": ["ZZIGNORED"]})

    tickers = accounts_engine.held_tickers_lightweight()
    assert "ZZIGNORED" not in tickers


@pytest.mark.db
def test_tickers_needing_refresh_skips_cached_ticker_when_market_closed(monkeypatch):
    import time

    # Both markets fully closed (no open/pre/post session at all), but a cached (even
    # stale) row exists — no need to re-fetch, since the price can't have moved.
    monkeypatch.setattr(accounts_engine.market_session_helpers, "get_exchange_session_state", lambda exchange: "closed")
    _seed_market_pulse("ZZCLOSEDCACHED", 100.0, time.time() - 200000)
    assert accounts_engine.tickers_needing_refresh(["ZZCLOSEDCACHED"], 60) == []


@pytest.mark.db
def test_tickers_needing_refresh_bootstraps_missing_ticker_even_when_market_closed(monkeypatch):
    # Weekend/restart bootstrap case: a ticker with no cached row at all must still be
    # refreshed even while the market is closed, or it can never self-heal until reopen.
    monkeypatch.setattr(accounts_engine.market_session_helpers, "get_exchange_session_state", lambda exchange: "closed")
    assert accounts_engine.tickers_needing_refresh(["ZZNOCACHECLOSED"], 60) == ["ZZNOCACHECLOSED"]


@pytest.mark.db
@pytest.mark.parametrize("state", ["closed", "open"])
def test_tickers_needing_refresh_takes_a_fund_whose_history_is_newer_than_its_quote(monkeypatch, tmp_path, state):
    import os
    import time

    # A fund's NAV lands in the stored history in the evening, after the last quote refresh of its exchange's session.
    monkeypatch.setattr(accounts_engine.market_session_helpers, "get_exchange_session_state", lambda exchange: state)
    monkeypatch.setattr(accounts_engine.market_session_helpers, "is_ticker_quote_settled", lambda *args: False)
    monkeypatch.setattr(accounts_engine, "HISTORICAL_DIR", tmp_path)
    quoted_at = time.time() - 40000
    tickers = ["0P0ZZNEWER.L", "0P0ZZOLDER.L", "0P0ZZNOFILE.L", "ZZSHARE.L"]
    for ticker in tickers:
        _seed_market_pulse(ticker, 100.0, quoted_at)
    for ticker, offset in (("0P0ZZNEWER.L", 60), ("0P0ZZOLDER.L", -60), ("ZZSHARE.L", 60)):
        path = tmp_path / f"{accounts_engine.safe_ticker_filename(ticker)}.parquet"
        path.touch()
        os.utime(path, (quoted_at + offset, quoted_at + offset))

    assert accounts_engine.tickers_needing_refresh(tickers, 60) == ["0P0ZZNEWER.L"]
    assert accounts_engine.tickers_needing_refresh(tickers, 60, extended_hours_only=True) == []


@pytest.mark.db
def test_tickers_needing_refresh_evaluates_settlement_once_per_exchange(monkeypatch):
    import time

    calls = []
    monkeypatch.setattr(accounts_engine.market_session_helpers, "get_exchange_session_state", lambda exchange: "open")

    def settled(exchange, include_premarket=False):
        calls.append((exchange, include_premarket))
        return True

    monkeypatch.setattr(accounts_engine.market_session_helpers, "is_quote_settled", settled)
    tickers = ["ZZMEMOA", "ZZMEMOB", "ZZMEMOC"]
    for ticker in tickers:
        _seed_market_pulse(ticker, 100.0, time.time() - 3600)

    assert accounts_engine.tickers_needing_refresh(tickers, 60) == tickers
    assert len(calls) == 1


@pytest.mark.db
def test_tickers_needing_refresh_includes_stale_and_missing_when_market_open(monkeypatch):
    import time

    monkeypatch.setattr(
        accounts_engine.market_session_helpers, "get_exchange_session_state",
        lambda exchange: "open" if exchange == "LSE" else "closed",
    )
    # Quote-settled gate stubbed True here — this test is about the age/missing logic,
    # not the settle gate (covered separately below).
    monkeypatch.setattr(accounts_engine.market_session_helpers, "is_quote_settled", lambda exchange, include_premarket=False: True)
    _seed_market_pulse("ZZFRESHREF", 100.0, time.time())
    _seed_market_pulse("ZZSTALEREF", 100.0, time.time() - 3600)
    # "ZZNOCACHEREF" has no market_pulse_cache row at all.

    stale = accounts_engine.tickers_needing_refresh(
        ["ZZFRESHREF", "ZZSTALEREF", "ZZNOCACHEREF"], 60,
    )
    assert "ZZFRESHREF" not in stale
    assert "ZZSTALEREF" in stale
    assert "ZZNOCACHEREF" in stale


@pytest.mark.db
def test_tickers_needing_refresh_includes_stale_ticker_during_premarket(monkeypatch):
    """Regression (2026-07-17): a genuinely active pre-market/after-hours session must also
    count as worth refreshing for an ordinary held ticker, not just a regular open session —
    otherwise the Pre-Market/After Hours display stays frozen on the last regular-session
    cache row until the next full open."""
    import time

    monkeypatch.setattr(accounts_engine.market_session_helpers, "get_exchange_session_state", lambda exchange: "pre")
    monkeypatch.setattr(accounts_engine.market_session_helpers, "is_quote_settled", lambda exchange, include_premarket=False: False)
    _seed_market_pulse("ZZPREMARKETREF", 100.0, time.time() - 3600)

    stale = accounts_engine.tickers_needing_refresh(["ZZPREMARKETREF"], 60)
    assert "ZZPREMARKETREF" in stale


@pytest.mark.db
@pytest.mark.parametrize("row_offset, expected", [(-600, True), (600, False)])
def test_tickers_needing_refresh_close_capture_for_closed_exchange_while_lse_open(monkeypatch, row_offset, expected):
    from datetime import datetime, timedelta, timezone

    last_close = datetime.now(timezone.utc) - timedelta(hours=2)
    msh = accounts_engine.market_session_helpers
    monkeypatch.setattr(msh, "get_exchange_session_state", lambda exchange: "open" if exchange == "LSE" else "closed")
    monkeypatch.setattr(msh, "is_quote_settled", lambda exchange, include_premarket=False: exchange == "LSE")
    monkeypatch.setattr(msh, "is_trading_session", lambda exchange: exchange == "LSE")
    monkeypatch.setattr(msh, "last_settled_session_close_utc", lambda exchange: last_close)
    _seed_market_pulse("ZZCLOSECAP.SW", 100.0, last_close.timestamp() + row_offset)

    assert (accounts_engine.tickers_needing_refresh(["ZZCLOSECAP.SW"], 60) == ["ZZCLOSECAP.SW"]) is expected


def _force_session_state(monkeypatch, states):
    monkeypatch.setattr(accounts_engine.market_session_helpers, "get_exchange_session_state", lambda exchange: states[exchange])
    monkeypatch.setattr(accounts_engine.market_session_helpers, "is_quote_settled", lambda exchange, include_premarket=False: states[exchange] == "open")


@pytest.mark.db
def test_tickers_needing_refresh_extended_hours_only_keeps_a_us_ticker_in_premarket_and_drops_an_lse_ticker(monkeypatch):
    import time

    _force_session_state(monkeypatch, {"NYSE": "pre", "LSE": "open"})
    _seed_market_pulse("ZZEXTUS", 100.0, time.time() - 3600)
    _seed_market_pulse("ZZEXTUK.L", 100.0, time.time() - 3600)
    _seed_stock_signal("ZZEXTUS", 100.0, "USD")
    _seed_stock_signal("ZZEXTUK.L", 100.0, "GBp")

    assert accounts_engine.tickers_needing_refresh(["ZZEXTUS", "ZZEXTUK.L"], 60, extended_hours_only=True) == ["ZZEXTUS"]
    assert accounts_engine.tickers_needing_refresh(["ZZEXTUS", "ZZEXTUK.L"], 60) == ["ZZEXTUS", "ZZEXTUK.L"]


@pytest.mark.db
def test_tickers_needing_refresh_extended_hours_only_skips_the_regular_session_and_fresh_rows(monkeypatch):
    import time

    _seed_market_pulse("ZZEXTREG", 100.0, time.time() - 3600)
    _seed_market_pulse("ZZEXTFRESH", 100.0, time.time() - 5)
    _seed_stock_signal("ZZEXTREG", 100.0, "USD")
    _seed_stock_signal("ZZEXTFRESH", 100.0, "USD")
    _force_session_state(monkeypatch, {"NYSE": "open", "LSE": "closed"})
    assert accounts_engine.tickers_needing_refresh(["ZZEXTREG"], 60, extended_hours_only=True) == []

    _force_session_state(monkeypatch, {"NYSE": "post", "LSE": "closed"})
    assert accounts_engine.tickers_needing_refresh(["ZZEXTREG", "ZZEXTFRESH"], 60, extended_hours_only=True) == ["ZZEXTREG"]


@pytest.mark.db
def test_tickers_needing_refresh_extended_hours_only_does_not_bootstrap_a_missing_row_while_closed(monkeypatch):
    _force_session_state(monkeypatch, {"NYSE": "closed", "LSE": "closed"})
    assert accounts_engine.tickers_needing_refresh(["ZZEXTMISSING"], 60) == ["ZZEXTMISSING"]
    assert accounts_engine.tickers_needing_refresh(["ZZEXTMISSING"], 60, extended_hours_only=True) == []


@pytest.mark.db
def test_tickers_needing_refresh_skips_stale_ticker_when_quote_not_yet_settled(monkeypatch):
    import time
    from datetime import datetime, timedelta, timezone

    # Exchange is open (LSE just opened) but its quote isn't trustworthy yet (Yahoo's
    # delayed LSE feed) — a stale cached ticker must NOT be re-fetched until settled,
    # or the fetch would pull a not-yet-representative quote into market_pulse_cache.
    monkeypatch.setattr(accounts_engine.market_session_helpers, "get_exchange_session_state", lambda exchange: "open")
    monkeypatch.setattr(accounts_engine.market_session_helpers, "is_quote_settled", lambda exchange, include_premarket=False: False)
    # A row older than the last close counts as needing a refresh, so keep the close before the seeded row whatever the real time.
    last_close = datetime.now(timezone.utc) - timedelta(days=2)
    monkeypatch.setattr(accounts_engine.market_session_helpers, "last_settled_session_close_utc", lambda exchange: last_close)
    _seed_market_pulse("ZZUNSETTLEDREF", 100.0, time.time() - 3600)

    stale = accounts_engine.tickers_needing_refresh(["ZZUNSETTLEDREF"], 60)
    assert "ZZUNSETTLEDREF" not in stale


@pytest.mark.db
def test_tickers_needing_refresh_bootstraps_missing_ticker_even_when_quote_not_settled(monkeypatch):
    # The missing-row bootstrap exception must bypass the settle gate too — a genuinely
    # missing row can't get worse by fetching it immediately.
    monkeypatch.setattr(accounts_engine.market_session_helpers, "get_exchange_session_state", lambda exchange: "open")
    monkeypatch.setattr(accounts_engine.market_session_helpers, "is_quote_settled", lambda exchange, include_premarket=False: False)

    stale = accounts_engine.tickers_needing_refresh(["ZZNOCACHEUNSETTLED"], 60)
    assert "ZZNOCACHEUNSETTLED" in stale


@pytest.mark.db
def test_tickers_needing_refresh_empty_list_returns_empty():
    assert accounts_engine.tickers_needing_refresh([], 60) == []


@pytest.mark.db
def test_list_scope_accounts_with_values_includes_builtin_trading_account():
    # Shared account-tile builder behind the Monte Carlo and Portfolio Tearsheet pickers —
    # must resolve a builtin Trading account's holdings without requiring Ghostfolio.
    from unittest.mock import patch

    _seed_stock_signal("LSAV_T1", 100.0, "GBP")
    aid = create_account("ListScopeAcc", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="LSAV_T1", currency="GBP",
                     quantity=10, unit_price=80, exchange_rate=1.0)

    with patch("accounts.accounts_engine.load_config", return_value={"GHOSTFOLIO_ACCOUNTS": {"active": []}}):
        accounts, total = accounts_engine.list_scope_accounts_with_values()

    assert any(a["id"] == f"acct:{aid}" for a in accounts)
    assert total >= 1000.0


@pytest.mark.db
def test_list_scope_accounts_with_values_excludes_non_trading_account():
    from unittest.mock import patch

    aid = create_account("ListScopeHouseAcc", "GBP", account_type="House")

    with patch("accounts.accounts_engine.load_config", return_value={"GHOSTFOLIO_ACCOUNTS": {"active": []}}):
        accounts, _ = accounts_engine.list_scope_accounts_with_values()

    assert not any(a["id"] == f"acct:{aid}" for a in accounts)


@pytest.mark.db
def test_pension_benchmark_overlay_cpi_line_anchored_to_start_value():
    from unittest.mock import patch

    aid = create_account("PensionOverlayCpiAcc", "GBP", account_type="Pension")
    value_df = pd.DataFrame(
        {"total_value": [1000.0, 1010.0, 1020.0]},
        index=pd.to_datetime(["2026-01-01", "2026-01-02", "2026-01-03"]),
    )
    cpi_series = pd.Series([3.0], index=pd.to_datetime(["2026-01-01"]))

    with patch("macro.macro_data_engine.get_uk_cpi_yoy_series", return_value=cpi_series), \
         patch("data_engine.load_or_fetch_daily_history", return_value=pd.DataFrame()):
        result = accounts_engine.pension_benchmark_overlay(aid, value_df)

    label = "UK CPI + 4% Target"
    assert label in result
    assert result[label].iloc[0] == pytest.approx(1000.0)
    assert result[label].iloc[-1] > 1000.0  # 4% + 3% CPI compounds upward over 2 days


@pytest.mark.db
def test_pension_benchmark_overlay_ticker_line_rebased_to_start_value():
    from unittest.mock import patch

    aid = create_account("PensionOverlayTickerAcc", "GBP", account_type="Pension")
    from db.account_store import replace_benchmark_tickers
    replace_benchmark_tickers(aid, [{"ticker": "URTH", "display_name": "MSCI World Index"}])

    value_df = pd.DataFrame(
        {"total_value": [1000.0, 1000.0]},
        index=pd.to_datetime(["2026-01-01", "2026-01-02"]),
    )
    price_hist = pd.DataFrame(
        {"Close": [100.0, 110.0]},
        index=pd.to_datetime(["2026-01-01", "2026-01-02"]),
    )

    with patch("macro.macro_data_engine.get_uk_cpi_yoy_series", return_value=pd.Series(dtype=float)), \
         patch("data_engine.load_or_fetch_daily_history", return_value=price_hist):
        result = accounts_engine.pension_benchmark_overlay(aid, value_df)

    assert "MSCI World Index" in result
    assert result["MSCI World Index"].iloc[0] == pytest.approx(1000.0)
    assert result["MSCI World Index"].iloc[1] == pytest.approx(1100.0)  # +10% price move


@pytest.mark.db
def test_pension_benchmark_overlay_empty_value_history_returns_empty_dict():
    aid = create_account("PensionOverlayEmptyAcc", "GBP", account_type="Pension")
    assert accounts_engine.pension_benchmark_overlay(aid, pd.DataFrame()) == {}


@pytest.mark.db
def test_has_stock_signals_row_true_when_row_exists():
    conn = get_connection()
    try:
        conn.execute("INSERT OR REPLACE INTO stock_signals (ticker) VALUES ('ZZSIGROW')")
        conn.commit()
    finally:
        conn.close()

    assert accounts_engine._has_stock_signals_row('ZZSIGROW') is True

    conn = get_connection()
    try:
        conn.execute("DELETE FROM stock_signals WHERE ticker = 'ZZSIGROW'")
        conn.commit()
    finally:
        conn.close()


@pytest.mark.db
def test_has_stock_signals_row_false_when_missing():
    assert accounts_engine._has_stock_signals_row('ZZNOSIGROW') is False


@pytest.mark.parametrize("info, expected", [
    ({"shortName": "Short Co", "longName": "Long Company Inc."}, "Short Co"),
    ({"longName": "Long Company Inc."}, "Long Company Inc."),
    ({"shortName": "ZZNAME.L", "longName": "Real Name plc"}, "Real Name plc"),
    ({"shortName": "ZZNAME.L"}, None),
    ({}, None),
])
def test_resolve_watchlist_metadata_company_name_prefers_short_name_and_never_the_ticker(monkeypatch, info, expected):
    monkeypatch.setattr(accounts_engine.yahoo_engine, "get_ticker_info", lambda ticker: info)
    assert accounts_engine.resolve_watchlist_metadata("ZZNAME.L")["company_name"] == expected


@pytest.mark.db
def test_add_watchlist_ticker_stores_the_resolved_metadata_and_refuses_an_unsafe_ticker(monkeypatch):
    from db.database import get_watchlist_account, get_watchlist_items, remove_watchlist_ticker
    monkeypatch.setattr(accounts_engine, "resolve_watchlist_metadata", lambda ticker: {
        "company_name": "Zz Engine Inc.", "currency": "USD", "quote_type": "EQUITY", "exchange": "NYSE",
    })
    watchlist = get_watchlist_account()["id"]
    try:
        item_id = accounts_engine.add_watchlist_ticker(watchlist, "ZZENGADD")
        row = next(i for i in get_watchlist_items(watchlist) if i["ticker"] == "ZZENGADD")
        assert row["id"] == item_id and (row["company_name"], row["currency"], row["exchange"]) == ("Zz Engine Inc.", "USD", "NYSE")
        assert accounts_engine.add_watchlist_ticker(watchlist, "ZZENGADD") == item_id
        assert accounts_engine.add_watchlist_ticker(watchlist, "../bad") is None
    finally:
        remove_watchlist_ticker(watchlist, "ZZENGADD")


@pytest.mark.db
def test_queue_ticker_data_queues_only_what_is_missing_and_nothing_for_an_excluded_ticker(monkeypatch):
    from unittest.mock import patch
    queued = []
    with patch("universe.profile_engine.update_single_profile") as profile, patch("data_engine.fetch_and_save_single_ticker") as fetch, patch("quant.quant_signals.QuantEngine") as engine:
        monkeypatch.setattr(accounts_engine, "_ticker_known", lambda ticker: False)
        monkeypatch.setattr(accounts_engine, "_has_stock_signals_row", lambda ticker: True)
        monkeypatch.setattr(accounts_engine, "has_cached_fundamentals", lambda ticker: False)
        monkeypatch.setattr(accounts_engine, "_has_forensic_scores", lambda ticker: True)
        accounts_engine.queue_ticker_data("ZZQUEUE", lambda fn, *args: queued.append((fn, args)))
        assert queued == [(profile, ("ZZQUEUE",)), (fetch, ("ZZQUEUE",))]
        engine.return_value.analyze_ticker.assert_not_called()
        queued.clear()
        monkeypatch.setattr(accounts_engine, "is_excluded_from_yahoo_fetch", lambda ticker: True)
        accounts_engine.queue_ticker_data("ZZQUEUE", lambda fn, *args: queued.append((fn, args)))
        assert queued == []


def _queue_forensic(monkeypatch, ticker, queued):
    monkeypatch.setattr(accounts_engine, "_ticker_known", lambda t: True)
    monkeypatch.setattr(accounts_engine, "has_cached_fundamentals", lambda t: True)
    monkeypatch.setattr(accounts_engine, "_has_stock_signals_row", lambda t: True)
    accounts_engine.queue_ticker_data(ticker, lambda fn, *args: queued.append((fn, args)))


@pytest.mark.db
def test_queue_ticker_data_scores_forensics_only_while_the_ticker_has_no_scores(monkeypatch):
    import data_engine
    from db.database import get_connection
    conn = get_connection()
    try:
        conn.execute("INSERT INTO stock_signals (ticker) VALUES ('ZZFORQ')")
        conn.commit()
        queued = []
        _queue_forensic(monkeypatch, "ZZFORQ", queued)
        assert queued == [(data_engine.score_forensics_in_background, ("ZZFORQ",))]
        conn.execute("UPDATE stock_signals SET forensic_last_updated = '2026-01-01 00:00:00' WHERE ticker = 'ZZFORQ'")
        conn.commit()
        queued.clear()
        _queue_forensic(monkeypatch, "ZZFORQ", queued)
        assert queued == []
    finally:
        conn.close()


@pytest.mark.db
def test_background_forensic_scoring_fetches_stale_statements_and_scores_without_alerting(monkeypatch):
    import data_engine
    from unittest.mock import patch
    with patch("universe.forensic_engine.non_equity_tickers", return_value=set()), \
            patch("universe.forensic_engine.statements_are_fresh", return_value=False), \
            patch("universe.forensic_engine.fetch_statements") as fetch, \
            patch("universe.forensic_engine.score_ticker", return_value={"piotroski": 5}) as score, \
            patch("notifications.notification_engine.notify") as notify:
        data_engine.score_forensics_in_background("ZZFORQ")
    fetch.assert_called_once()
    assert score.call_args.args[0] == "ZZFORQ"
    notify.assert_not_called()
    with patch("universe.forensic_engine.non_equity_tickers", return_value=set()), \
            patch("universe.forensic_engine.statements_are_fresh", return_value=True), \
            patch("universe.forensic_engine.fetch_statements") as fetch, \
            patch("universe.forensic_engine.score_ticker", return_value=None):
        data_engine.score_forensics_in_background("ZZFORQ")
    fetch.assert_not_called()


@pytest.mark.db
def test_background_forensic_scoring_skips_a_non_equity_and_survives_a_scoring_failure(monkeypatch):
    import data_engine
    from unittest.mock import patch
    with patch("universe.forensic_engine.non_equity_tickers", return_value={"ZZFORQ"}), \
            patch("universe.forensic_engine.score_ticker") as score:
        data_engine.score_forensics_in_background("ZZFORQ")
    score.assert_not_called()
    with patch("universe.forensic_engine.non_equity_tickers", return_value=set()), \
            patch("universe.forensic_engine.statements_are_fresh", return_value=True), \
            patch("universe.forensic_engine.score_ticker", side_effect=RuntimeError("boom")):
        data_engine.score_forensics_in_background("ZZFORQ")


@pytest.mark.db
def test_fx_rate_on_date_without_a_date_uses_the_bounded_quote_and_may_be_unavailable(monkeypatch):
    monkeypatch.setattr(accounts_engine, "get_rate_to_base", lambda currency: 0.9)
    assert accounts_engine.fx_rate_on_date("EUR", None) == 0.9
    monkeypatch.setattr(accounts_engine, "get_rate_to_base", lambda currency: None)
    assert accounts_engine.fx_rate_on_date("EUR", None) is None
    assert accounts_engine.fx_rate_on_date("GBp", None) == 0.01


@pytest.mark.db
def test_holdings_without_an_fx_rate_are_valued_at_cost_like_unpriced_holdings(monkeypatch):
    _seed_stock_signal("ZZNOFX", 150.0, "USD")
    aid = create_account("NoFxHoldingsAcc", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZNOFX", currency="USD", quantity=10,
                    unit_price=100, exchange_rate=0.8)
    monkeypatch.setattr(accounts_engine, "get_rate_to_base", lambda currency, **kwargs: None)
    row = next(r for r in accounts_engine.holdings_with_market_value(aid) if r["ticker"] == "ZZNOFX")
    assert row["market_value"] == pytest.approx(800.0)
    total, breakdown = accounts_engine._equity_value_with_breakdown(accounts_engine._ledger_for_account(aid)[0])
    assert total == pytest.approx(800.0) and breakdown == {}


def _insert_raw_transaction(account_id: int, ticker: str) -> None:
    """add_transaction() refuses an unsafe ticker, so a row stored before that guard is inserted directly."""
    from db.database import get_connection
    conn = get_connection()
    try:
        conn.execute(
            """INSERT INTO account_transactions
                   (account_id, txn_type, ticker, currency, txn_date, quantity, unit_price, fee,
                    exchange_rate, update_cash, price_in_pence)
               VALUES (?, 'Buy', ?, 'GBP', '2025-01-03', 2, 100, 0, 1.0, 1, 0)""",
            (account_id, ticker),
        )
        conn.commit()
    finally:
        conn.close()


@pytest.mark.db
def test_value_history_never_reads_a_parquet_outside_the_history_folder_for_an_unsafe_ticker(monkeypatch, tmp_path):
    history = tmp_path / "hist"
    history.mkdir()
    idx = pd.date_range("2025-01-01", "2025-01-10", freq="D")
    pd.DataFrame({"Close": [100.0 + i for i in range(len(idx))]}, index=idx).to_parquet(tmp_path / "outside.parquet")
    monkeypatch.setattr(accounts_engine, "HISTORICAL_DIR", history)

    aid = create_account("UnsafeTickerValueAcc", "GBP", initial_cash=1000.0)
    _insert_raw_transaction(aid, "../outside")

    result = accounts_engine._value_as_of_date(aid, "2025-01-03")
    assert result["equity_value"] != 204.0
    accounts_engine.backfill_value_history(aid)
    from db.database import get_value_history
    assert all(row["equity_value"] != 204.0 for row in get_value_history(aid))


@pytest.mark.db
def test_position_target_accounts_lists_trading_accounts_then_the_watchlist():
    from db.account_store import get_watchlist_account
    asset = {"accounts": [
        {"id": "acct:7", "name": "Main", "shares": 4.0},
        {"id": "gf-uuid", "name": "Ghostfolio only", "shares": 1.0},
    ]}
    watchlist = get_watchlist_account()

    rows = accounts_engine.position_target_accounts(asset, True)

    assert rows == [
        {"account_id": 7, "account_type": "Trading", "scope_id": "acct:7", "name": "Main", "shares": 4.0},
        {"account_id": watchlist["id"], "account_type": "Watchlist", "scope_id": None, "name": watchlist["name"], "shares": None},
    ]
    assert accounts_engine.position_target_accounts(asset, False) == rows[:1]
    assert accounts_engine.position_target_accounts(None, False) == []
    assert [r["account_type"] for r in accounts_engine.position_target_accounts(None, True)] == ["Watchlist"]


@pytest.mark.db
def test_a_close_fetched_this_morning_shows_when_it_was_made_and_is_judged_by_its_fetch():
    import time

    fetched, made = time.time() - 600, time.time() - 13 * 3600
    for ticker in ("ZZQMADE", "ZZQNOTIME", "ZZQNIGHT"):
        _seed_stock_signal(ticker, 100.0, "USD", last_updated=_yesterday_utc_str())
    _seed_market_pulse("ZZQMADE", 150.0, fetched)
    _seed_market_pulse("ZZQNOTIME", 150.0, fetched - 60)
    conn = get_connection()
    try:
        conn.execute("UPDATE market_pulse_cache SET regular_quote_time = ? WHERE ticker = 'ZZQMADE'", (made,))
        conn.commit()
    finally:
        conn.close()

    tickers = ["ZZQMADE", "ZZQNOTIME", "ZZQNIGHT"]
    times, epochs = accounts_engine.quote_times(tickers), accounts_engine.quote_epochs(tickers)
    assert times["ZZQMADE"] == pytest.approx(made) and epochs["ZZQMADE"] == pytest.approx(fetched)
    assert times["ZZQNOTIME"] == epochs["ZZQNOTIME"] and times["ZZQNIGHT"] == epochs["ZZQNIGHT"]
    assert accounts_engine.exchange_quote_times(tickers) == {"ZZQMADE": pytest.approx(made)}
    assert accounts_engine.newest_quote_time(["ZZQMADE"]) == pytest.approx(made)


@pytest.mark.db
def test_the_night_price_never_takes_the_time_of_the_cache_row_it_replaced():
    from db.helpers import parse_utc_epoch

    stored = "2026-10-01 09:00:00"
    _seed_stock_signal("ZZQREPL", 100.0, "GBP", last_updated=stored)
    _seed_market_pulse("ZZQREPL", 150.0, parse_utc_epoch(stored) - 7 * 3600)
    conn = get_connection()
    try:
        conn.execute("UPDATE market_pulse_cache SET regular_quote_time = 1.0 WHERE ticker = 'ZZQREPL'")
        conn.commit()
    finally:
        conn.close()
    assert accounts_engine.quote_times(["ZZQREPL"]) == {"ZZQREPL": parse_utc_epoch(stored)}


@pytest.mark.db
def test_newest_quote_time_takes_the_newest_and_ignores_unpriced_and_empty_input():
    from db.helpers import parse_utc_epoch

    _seed_stock_signal("ZZQOLD2", 10.0, "GBP", last_updated="2026-10-01 09:00:00")
    _seed_stock_signal("ZZQNEW2", 10.0, "GBP", last_updated="2026-10-05 09:00:00")

    assert accounts_engine.newest_quote_time(["ZZQNEW2", "ZZQOLD2"]) == parse_utc_epoch("2026-10-05 09:00:00")
    assert accounts_engine.newest_quote_time(["ZZQOLD2", "ZZQNOSUCH2"]) == parse_utc_epoch("2026-10-01 09:00:00")
    assert accounts_engine.newest_quote_time(["ZZQNOSUCH2"]) is None
    assert accounts_engine.newest_quote_time([]) is None


@pytest.mark.db
def test_fund_named_as_its_ticker_takes_the_asset_profiles_name():
    conn = None
    try:
        conn = get_connection()
        conn.execute("INSERT OR REPLACE INTO asset_profiles (ticker, company_name) VALUES (?, ?)", ("0PZZFUND.L", "Example Global Equity Fund"))
        conn.execute("INSERT OR REPLACE INTO asset_profiles (ticker, company_name) VALUES (?, ?)", ("ZZNAMED", "Profile Name"))
        conn.commit()
    finally:
        if conn:
            conn.close()
    aid = create_account("FundName", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="0PZZFUND.L", company_name=None, currency="GBP", quantity=10, unit_price=2)
    add_transaction(aid, "Buy", "2026-01-06", ticker="ZZNAMED", company_name="Ledger Name", currency="GBP", quantity=1, unit_price=2)
    add_transaction(aid, "Buy", "2026-01-07", ticker="ZZNONAME", company_name="zznoname", currency="GBP", quantity=1, unit_price=2)
    add_transaction(aid, "Buy", "2026-01-08", ticker="ZZSOLD", company_name=None, currency="GBP", quantity=1, unit_price=2)
    add_transaction(aid, "Sell", "2026-01-09", ticker="ZZSOLD", company_name=None, currency="GBP", quantity=1, unit_price=3)

    holdings = accounts_engine.derive_account_holdings(aid)
    assert holdings["0PZZFUND.L"]["company_name"] == "Example Global Equity Fund"
    assert holdings["ZZNAMED"]["company_name"] == "Ledger Name"
    assert holdings["ZZNONAME"]["company_name"] == "zznoname"
    assert accounts_engine.closed_positions(aid)[0]["company_name"] == "ZZSOLD"


@pytest.mark.db
def test_ledger_skips_the_profile_name_lookup_when_asked_for_valuation_only():
    aid = create_account("FundNameSkip", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZNONAME2", company_name=None, currency="GBP", quantity=1, unit_price=2)
    with patch("accounts.accounts_engine.get_profile_names", return_value={"ZZNONAME2": "X"}) as lookup:
        accounts_engine._ledger_for_account(aid, as_of_date="2026-01-06", with_names=False)
        lookup.assert_not_called()
        assert accounts_engine._ledger_for_account(aid)[0]["ZZNONAME2"]["company_name"] == "X"


def _pension_with_history(name: str, prices: dict, pay_ins=(), fees=(), opening=("2026-01-01", 10000.0)):
    from db.database import add_price_history
    aid = create_account(name, "GBP", account_type="Pension")
    accounts_engine.record_pension_contribution(aid, opening[0], opening[1], unit_price=1.0)
    for day in pay_ins:
        accounts_engine.record_pension_contribution(aid, day, 1000.0, unit_price=1.0)
    for day in fees:
        accounts_engine.record_pension_fee(aid, day, units_removed=10.0, unit_price=1.0)
    for day, price in prices.items():
        add_price_history(aid, day, price, source="scrape")
    return aid


@pytest.fixture
def pension_today():
    from datetime import datetime as real_datetime

    class _Clock(real_datetime):
        current = "2026-06-28"

        @classmethod
        def now(cls, tz=None):
            return real_datetime.fromisoformat(cls.current).replace(tzinfo=tz)

    with patch.object(accounts_engine, "datetime", _Clock):
        yield _Clock


@pytest.mark.db
def test_find_pension_contribution_date_matches_the_provider_total(pension_today):
    aid = _pension_with_history("PayInExact", {
        "2026-06-22": 1.25, "2026-06-23": 1.3, "2026-06-24": 1.35,
    })
    result = accounts_engine.find_pension_contribution_date(aid, 1000.0, round(10000 + 1000 / 1.3, 4))
    assert result["matched"] is True
    assert [c["date"] for c in result["candidates"]] == ["2026-06-23"]
    assert result["candidates"][0]["unit_price"] == 1.3


@pytest.mark.db
def test_find_pension_contribution_date_counts_a_fee_taken_after_the_pay_in(pension_today):
    """The provider's total already reflects a fee dated after the pay-in, so the base is today's units."""
    aid = _pension_with_history("PayInLaterFee", {"2026-06-20": 1.5, "2026-06-24": 1.6}, fees=["2026-06-25"])
    result = accounts_engine.find_pension_contribution_date(aid, 1000.0, round(9990 + 1000 / 1.5, 4))
    assert result["matched"] is True
    assert result["candidates"][0]["date"] == "2026-06-20"


@pytest.mark.db
def test_find_pension_contribution_date_joins_a_run_of_equal_prices(pension_today):
    aid = _pension_with_history("PayInRun", {
        "2026-06-19": 1.5, "2026-06-20": 1.5, "2026-06-21": 1.5, "2026-06-22": 1.6,
    })
    result = accounts_engine.find_pension_contribution_date(aid, 1000.0, round(10000 + 1000 / 1.5, 4))
    assert [(c["date"], c["last_date"]) for c in result["candidates"]] == [("2026-06-19", "2026-06-21")]


@pytest.mark.db
def test_find_pension_contribution_date_ranks_repeats_by_the_recorded_pay_in_rhythm(pension_today):
    """Pay-ins every 20 days, so the next is due 2026-06-20: no calendar day is assumed."""
    aid = _pension_with_history(
        "PayInRhythm",
        {"2026-06-02": 1.5, "2026-06-10": 1.7, "2026-06-19": 1.5, "2026-06-22": 1.6},
        pay_ins=["2026-04-21", "2026-05-11", "2026-05-31"],
    )
    result = accounts_engine.find_pension_contribution_date(aid, 1000.0, round(13000 + 1000 / 1.5, 4))
    assert result["expected_date"] == "2026-06-20"
    assert [c["date"] for c in result["candidates"]] == ["2026-06-19", "2026-06-02"]


def test_next_expected_date_counts_same_day_records_once():
    days = ["2026-01-05", "2026-01-05", "2026-02-05", "2026-02-05", "2026-03-05", "2026-03-05"]
    assert accounts_engine._next_expected_date(days)[0].isoformat() == "2026-04-04"


@pytest.mark.db
def test_find_pension_contribution_date_offers_the_nearest_when_nothing_matches(pension_today):
    aid = _pension_with_history("PayInNone", {
        "2026-06-19": 1.5, "2026-06-20": 1.6, "2026-06-21": 1.7, "2026-06-22": 1.8,
    })
    result = accounts_engine.find_pension_contribution_date(aid, 1000.0, round(10000 + 1000 / 1.61, 4))
    assert result["matched"] is False
    assert [c["date"] for c in result["candidates"]] == ["2026-06-20", "2026-06-21", "2026-06-19"]
    assert result["implied_price"] == pytest.approx(1.61, abs=1e-4)


@pytest.mark.db
def test_find_pension_contribution_date_flags_a_fee_due_by_the_recorded_rhythm(pension_today):
    fees = ["2026-02-25", "2026-03-11", "2026-04-11", "2026-05-11", "2026-06-11"]
    aid = _pension_with_history("PayInFeeDue", {"2026-06-20": 1.5}, fees=fees)
    total = round(9950 + 1000 / 1.5, 4)
    assert accounts_engine.find_pension_contribution_date(aid, 1000.0, total)["fee_due_date"] is None
    pension_today.current = "2026-07-12"
    assert accounts_engine.find_pension_contribution_date(aid, 1000.0, total)["fee_due_date"] == "2026-07-11"


@pytest.mark.db
def test_find_pension_contribution_date_rejects_a_total_already_held(pension_today):
    aid = _pension_with_history("PayInAlreadyHeld", {"2026-06-20": 1.5})
    assert "already recorded" in accounts_engine.find_pension_contribution_date(aid, 1000.0, 10000.0)["error"]


@pytest.mark.db
def test_account_scraper_job_repeat_with_same_price_is_silent():
    from scheduling import scheduler_jobs
    from db.database import update_account
    aid = create_account("ScraperRepeatAcc", "GBP", account_type="Pension")
    update_account(aid, scraper_url="https://example.test/x.html", scraper_selector="#p")
    with patch.object(scheduler_jobs, "log_sched_notification") as notify, \
            patch.object(scheduler_jobs, "resnapshot_account") as resnapshot:
        for price in ("1.5", "1.5", "1.6"):
            with patch("accounts.account_scraper_engine._fetch_body", return_value=f'<div id="p">{price}</div>'):
                scheduler_jobs._run_account_scraper_job(aid)
    assert notify.call_count == 2
    assert resnapshot.call_count == 2


def test_native_currencies_falls_back_to_the_asset_profile_and_leaves_out_unknown_tickers():
    _seed_stock_signal("NCSIG.L", 500.0, "GBp")
    _seed_stock_signal("NCNULL.L", 500.0, None)
    conn = get_connection()
    try:
        conn.executemany(
            "INSERT OR REPLACE INTO asset_profiles (ticker, currency) VALUES (?, ?)",
            [("NCSIG.L", "GBP"), ("NCNULL.L", "GBp"), ("NCPROF.DE", "EUR"), ("NCNONE.L", None)],
        )
        conn.commit()
    finally:
        conn.close()

    currencies = accounts_engine.native_currencies(["NCSIG.L", "NCNULL.L", "NCPROF.DE", "NCNONE.L", "NCMISSING.L"])

    assert currencies == {"NCSIG.L": "GBp", "NCNULL.L": "GBp", "NCPROF.DE": "EUR"}


def test_current_price_map_takes_the_profile_currency_when_the_signal_has_none():
    _seed_stock_signal("NCLIVE.L", 637.0, None)
    conn = get_connection()
    try:
        conn.execute("INSERT OR REPLACE INTO asset_profiles (ticker, currency) VALUES ('NCLIVE.L', 'GBp')")
        conn.commit()
    finally:
        conn.close()

    assert accounts_engine.current_price_map(["NCLIVE.L"])["NCLIVE.L"][1] == "GBp"


def test_a_quote_of_unknown_currency_is_valued_at_cost_never_in_the_ledger_currency():
    _seed_stock_signal("NCUNKNOWN.L", 637.0, None)
    aid = create_account("UnknownQuoteCurrency", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="NCUNKNOWN.L", currency="GBP", quantity=10, unit_price=6.0, exchange_rate=1.0)

    [row] = accounts_engine.holdings_with_market_value(aid)
    assert row["priced_at_cost"] is True and row["market_value"] == 60.0
    assert accounts_engine.market_values_for_xray(aid)[0]["market_value"] == 60.0
    assert accounts_engine.account_summary(aid)["equity_value"] == 60.0
    assert portfolio_metrics_engine.portfolio_gain_fx_decomposition([aid]) == (0.0, 0.0)
    held = next(h for h in portfolio_metrics_engine.holdings_with_metrics_all_accounts()["holdings"] if h["ticker"] == "NCUNKNOWN.L")
    assert held["market_price_currency"] is None and held["market_price_in_base_currency"] is None


class TestStoppedHistoryRebuild:
    """A failed read must not turn a holding's past into its cost: nothing is written, and the next nightly snapshot rebuilds."""
    DAYS = pd.date_range("2025-01-01", periods=5, freq="D")

    @pytest.fixture
    def account(self, monkeypatch, tmp_path):
        monkeypatch.setattr(accounts_engine, "HISTORICAL_DIR", tmp_path)
        self.path = tmp_path / "ZZREBUILD.parquet"
        self._write_prices(10.0)
        _seed_stock_signal("ZZREBUILD", 10.0, "GBP")
        aid = create_account("RebuildAcc", "GBP")
        add_transaction(aid, "Buy", "2025-01-01", ticker="ZZREBUILD", currency="GBP", quantity=3, unit_price=7, exchange_rate=1.0)
        return aid

    def _write_prices(self, price):
        pd.DataFrame({"Close": [price] * 5}, index=self.DAYS).to_parquet(self.path)

    @staticmethod
    def _equity(aid):
        from db.database import get_value_history
        return {row["snapshot_date"]: row["equity_value"] for row in get_value_history(aid)}

    @staticmethod
    def _due(aid):
        from db.database import get_history_state
        return get_history_state(aid)["rebuild_due"]

    @staticmethod
    def _swallowed_failure(result):
        from helpers.read_failure_helpers import note_read_failure

        def read(*args):
            note_read_failure("a table")
            return result
        return read

    def test_an_unreadable_price_file_stops_the_rebuild_and_the_next_snapshot_does_it(self, account):
        accounts_engine.backfill_value_history(account)
        before = self._equity(account)
        assert set(before.values()) == {30.0} and self._due(account) is False
        shutil.rmtree(ledger_price_history.LEDGER_PRICES_DIR)
        self.path.write_bytes(b"not parquet")
        assert accounts_engine.backfill_value_history(account) == 0
        assert self._equity(account) == before and self._due(account) is True
        self._write_prices(12.0)
        accounts_engine.snapshot_all_accounts()
        assert self._equity(account)["2025-01-03"] == 36.0 and self._due(account) is False

    @pytest.mark.parametrize("reader, result", [("get_transactions", []), ("_read_native_currencies", None)])
    def test_a_failed_database_read_stops_the_rebuild(self, account, monkeypatch, reader, result):
        accounts_engine.backfill_value_history(account)
        before = self._equity(account)
        failing = self._swallowed_failure(result) if result is not None else MagicMock(side_effect=RuntimeError("disk"))
        monkeypatch.setattr(accounts_engine, reader, failing)
        assert accounts_engine.backfill_value_history(account) == 0
        assert self._equity(account) == before and self._due(account) is True

    def test_a_failed_pension_price_read_stops_the_rebuild(self, monkeypatch):
        from accounts import account_scraper_engine
        aid = create_account("RebuildPension", "GBP", account_type="Pension")
        accounts_engine.record_pension_contribution(aid, "2025-01-01", 100.0, unit_price=2.0)
        monkeypatch.setattr(account_scraper_engine, "price_series", self._swallowed_failure(pd.Series(dtype=float)))
        assert accounts_engine.backfill_value_history(aid) == 0
        assert self._equity(aid) == {} and self._due(aid) is True

    def test_a_currency_without_any_rate_stops_it_but_days_before_its_first_rate_do_not(self, account, monkeypatch):
        _seed_stock_signal("ZZREBUILD", 10.0, "USD")
        monkeypatch.setattr(accounts_engine, "fx_rate_on_date", lambda currency, day, **_: None)
        assert accounts_engine.backfill_value_history(account) == 0 and self._equity(account) == {}
        monkeypatch.setattr(accounts_engine, "fx_rate_on_date", lambda currency, day, **_: 0.5 if day >= "2025-01-03" else None)
        assert accounts_engine.backfill_value_history(account) > 0
        equity = self._equity(account)
        assert (equity["2025-01-02"], equity["2025-01-03"], self._due(account)) == (21.0, 15.0, False)

    def test_a_holding_sold_before_the_rate_history_starts_does_not_stop_it(self, account, monkeypatch):
        _seed_stock_signal("ZZREBUILD", 10.0, "USD")
        add_transaction(account, "Sell", "2025-01-03", ticker="ZZREBUILD", currency="GBP", quantity=3, unit_price=8, exchange_rate=1.0)
        monkeypatch.setattr(accounts_engine, "fx_rate_on_date", lambda currency, day, **_: 0.5 if day >= "2025-01-05" else None)
        assert accounts_engine.backfill_value_history(account) > 0
        assert self._equity(account)["2025-01-02"] == 21.0 and self._due(account) is False

    def test_a_failed_write_leaves_every_day_as_it_was(self, account, monkeypatch):
        accounts_engine.backfill_value_history(account)
        before = self._equity(account)
        self._write_prices(12.0)
        real = accounts_engine._currency_rows
        monkeypatch.setattr(accounts_engine, "_currency_rows", lambda breakdown: {currency: values[:2] for currency, values in real(breakdown).items()})
        assert accounts_engine.backfill_value_history(account) == 0
        assert self._equity(account) == before and self._due(account) is True

    def test_a_holding_priced_again_starts_a_rebuild_while_another_stays_at_cost(self, account):
        """ZZATCOST never has a price; the history of ZZREBUILD must not wait for it."""
        from db.database import get_history_state, save_history_state
        add_transaction(account, "Buy", "2025-01-01", ticker="ZZATCOST", currency="GBP", quantity=1, unit_price=5, exchange_rate=1.0)
        save_history_state(account, {"ZZREBUILD", "ZZATCOST"}, False)
        accounts_engine.snapshot_all_accounts()
        assert self._equity(account)["2025-01-03"] == 35.0
        state = get_history_state(account)
        assert (state["rebuild_due"], state["tickers_at_cost"], state["problem"], state["failed_nights"]) == (False, {"ZZATCOST"}, None, 0)
        with patch("accounts.accounts_engine.backfill_value_history") as again:
            accounts_engine.snapshot_all_accounts()
        assert account not in [call.args[0] for call in again.call_args_list]

    def test_a_sold_holding_starts_no_rebuild(self, account):
        from db.database import save_history_state
        save_history_state(account, {"ZZSOLDATCOST"}, False)
        with patch("accounts.accounts_engine.backfill_value_history") as rebuild:
            accounts_engine.snapshot_all_accounts()
        assert account not in [call.args[0] for call in rebuild.call_args_list]

    def test_the_value_of_one_day_is_unavailable_after_a_failed_read(self, account):
        assert accounts_engine._value_as_of_date(account, "2025-01-03")["equity_value"] == 30.0
        self.path.write_bytes(b"not parquet")
        from helpers.read_failure_helpers import track_read_failures
        with track_read_failures() as outer:
            assert accounts_engine._value_as_of_date(account, "2025-01-03") is None
        assert outer

    def test_a_deep_rate_history_that_does_not_load_holds_back_the_days_that_need_it(self, account, monkeypatch):
        """The cached history starts after the account does, so the older days need the deep one."""
        _seed_stock_signal("ZZREBUILD", 10.0, "USD")
        monkeypatch.setattr(accounts_engine, "cached_fx_close", lambda pair: pd.Series([0.5], index=self.DAYS[3:4]))
        monkeypatch.setattr(accounts_engine, "_deep_fx_close", lambda pair: None)
        accounts_engine.backfill_value_history(account)
        assert "2025-01-02" not in self._equity(account) and self._equity(account)["2025-01-04"] == 15.0 and self._due(account) is True
        monkeypatch.setattr(accounts_engine, "_deep_fx_close", lambda pair: pd.Series([0.4], index=self.DAYS[1:2]))
        assert accounts_engine.backfill_value_history(account) > 0
        assert self._equity(account)["2025-01-01"] == 21.0 and self._due(account) is False

    def test_unreadable_quote_currencies_are_noted_for_the_value_of_one_day(self, account, monkeypatch):
        from helpers.read_failure_helpers import track_read_failures
        monkeypatch.setattr(accounts_engine, "_read_native_currencies", MagicMock(side_effect=RuntimeError("disk")))
        with track_read_failures() as outer:
            assert accounts_engine._value_as_of_date(account, "2025-01-03") is None
        assert outer
