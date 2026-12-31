import pandas as pd
import pytest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from accounts import accounts_engine, ledger_price_history
from accounts.ledger_price_history import PriceHistoryUnavailable, closes_for_ledger
from data_sources.yahoo_engine import yahoo_engine
from db.database import (
    add_transaction, create_account, get_connection, get_history_state, get_value_history, get_value_history_currency,
    mark_history_rebuild_due,
)

pytestmark = pytest.mark.restore_tables(
    "accounts", "account_transactions", "account_value_history", "account_value_history_currency", "account_history_state",
    "account_performance_cache", "stock_signals", "system_notifications", "data_migrations",
)
_REAL_FETCH = ledger_price_history._fetch
DAYS = pd.bdate_range("2025-01-06", periods=30)


def _closes(values, days=DAYS, splits=None):
    frame = pd.DataFrame({"Close": [float(v) for v in values]}, index=days)
    if splits is not None:
        frame["Stock Splits"] = 0.0
        for day, ratio in splits.items():
            frame.loc[pd.Timestamp(day), "Stock Splits"] = ratio
    return frame


def _trade(day, price, kind="Buy", rate=1.0):
    return {"txn_date": day, "unit_price": price, "exchange_rate": rate, "txn_type": kind}


@pytest.fixture
def yahoo(monkeypatch):
    """What Yahoo answers per ticker: a frame, None for a ticker it does not have, or an exception; `asked` lists the requests."""
    class Yahoo(dict):
        asked: list = []

    answers = Yahoo()
    answers.asked = []

    def fetch(ticker, first_day):
        answers.asked.append(ticker)
        answer = answers.get(ticker)
        if isinstance(answer, Exception):
            raise PriceHistoryUnavailable(ticker) from answer
        return answer
    monkeypatch.setattr(ledger_price_history, "_fetch", fetch)
    return answers


def _run(tmp_path, trades, last_day="2025-02-14", ticker="ZZLPH", rate=1.0):
    return closes_for_ledger(ticker, trades, last_day, tmp_path / f"{ticker}.parquet", lambda day: rate)


class TestStore:
    def test_the_full_history_wins_over_the_two_year_file(self, tmp_path, yahoo):
        yahoo["ZZLPH"] = _closes(range(100, 130))
        _closes([90.0] * 10, DAYS[-10:]).to_parquet(tmp_path / "ZZLPH.parquet")
        closes, answered = _run(tmp_path, [_trade("2025-01-06", 100)])
        assert answered and closes.iloc[0] == 100.0 and closes.iloc[-1] == 129.0

    def test_a_session_missing_from_the_full_history_comes_from_the_regular_file(self, tmp_path, yahoo):
        yahoo["ZZLPH"] = _closes([100.0] * 30).drop(DAYS[20])
        _closes([90.0] * 10 + [99.0] + [90.0] * 9, DAYS[10:]).to_parquet(tmp_path / "ZZLPH.parquet")
        closes, _ = _run(tmp_path, [_trade("2025-01-06", 100)])
        assert len(closes) == 30 and closes[DAYS[20]] == pytest.approx(110.0) and closes[DAYS[21]] == 100.0

    def test_a_closed_position_is_downloaded_once(self, tmp_path, yahoo):
        yahoo["ZZLPH"] = _closes([50.0] * 30)
        for _ in range(2):
            closes, _ = _run(tmp_path, [_trade("2025-01-06", 50), _trade("2025-01-20", 50, "Sell")], last_day="2025-01-20")
            assert len(closes) == 30
        assert yahoo.asked == ["ZZLPH"]

    def test_newer_days_come_from_the_regular_file_without_a_download(self, tmp_path, yahoo):
        yahoo["ZZLPH"] = _closes([50.0] * 20, DAYS[:20])
        _run(tmp_path, [_trade("2025-01-06", 50)], last_day="2025-01-31")
        _closes([50.0] * 20 + [51.0] * 5, DAYS[:25]).to_parquet(tmp_path / "ZZLPH.parquet")
        closes, answered = _run(tmp_path, [_trade("2025-01-06", 50)])
        assert answered and yahoo.asked == ["ZZLPH"]
        assert len(closes) == 25 and closes.iloc[-1] == 51.0

    def test_a_split_since_the_download_asks_again_and_restates_the_kept_days(self, tmp_path, yahoo):
        yahoo["ZZLPH"] = _closes([80.0] * 20, DAYS[:20], splits={})
        _run(tmp_path, [_trade("2025-01-06", 80)], last_day="2025-01-31")
        yahoo["ZZLPH"] = _closes([20.0] * 20, DAYS[10:], splits={"2025-02-10": 4.0})
        _closes([20.0] * 20, DAYS[10:]).to_parquet(tmp_path / "ZZLPH.parquet")
        closes, _ = _run(tmp_path, [_trade("2025-01-06", 80)])
        assert yahoo.asked == ["ZZLPH", "ZZLPH"]
        assert len(closes) == 30
        assert closes["2025-01-06"] == 80.0 and closes["2025-02-07"] == 80.0 and closes["2025-02-10"] == 20.0

    def test_stored_days_outlive_a_ticker_the_source_dropped(self, tmp_path, yahoo):
        yahoo["ZZLPH"] = _closes([50.0] * 20, DAYS[:20])
        _run(tmp_path, [_trade("2025-01-06", 50)], last_day="2025-01-31")
        yahoo["ZZLPH"] = None
        closes, answered = _run(tmp_path, [_trade("2025-01-06", 50)])
        assert answered and len(closes) == 20
        yahoo["ZZLPH"] = RuntimeError("rate limited")
        closes, answered = _run(tmp_path, [_trade("2025-01-06", 50)])
        assert not answered and len(closes) == 20

    def test_an_empty_price_file_of_a_delisted_ticker_is_no_failure(self, tmp_path, yahoo):
        _closes([], DAYS[:0]).to_parquet(tmp_path / "ZZLPH.parquet")
        assert _run(tmp_path, [_trade("2025-01-06", 50)]) == (None, True)

    def test_a_failed_request_is_told_from_a_ticker_without_history(self, tmp_path, yahoo):
        assert _run(tmp_path, [_trade("2025-01-06", 50)]) == (None, True)
        yahoo["ZZLPH"] = RuntimeError("timeout")
        assert _run(tmp_path, [_trade("2025-01-06", 50)]) == (None, False)
        _closes([50.0] * 30).to_parquet(tmp_path / "ZZLPH.parquet")
        assert _run(tmp_path, [_trade("2025-01-06", 50)]) == (None, False), "the regular closes are dividend-adjusted"
        assert not ledger_price_history.LEDGER_PRICES_DIR.exists()

    def test_a_pence_and_pound_difference_follows_the_regular_file(self, tmp_path, yahoo):
        yahoo["ZZLPH"] = _closes([1.5] * 30)
        _closes([150.0] * 10, DAYS[-10:]).to_parquet(tmp_path / "ZZLPH.parquet")
        assert set(_run(tmp_path, [_trade("2025-01-06", 1.5)], rate=0.01)[0]) == {150.0}

    def test_the_download_keeps_splits_and_raises_on_a_failure(self, every_day_is_a_session):
        bars = pd.DataFrame({c: [10.0] * 30 for c in ("Open", "High", "Low", "Close")} | {"Volume": [100] * 30, "Stock Splits": [0.0] * 30}, index=DAYS)
        bars.loc["2025-01-20", "Stock Splits"] = 2.0
        with patch.object(yahoo_engine, "get_unadjusted_history", return_value=bars):
            frame = _REAL_FETCH("ZZLPH", "2025-01-06")
        assert frame["Stock Splits"].sum() == 2.0 and frame.loc["2025-01-20", "Stock Splits"] == 2.0 and len(frame) == 30
        with patch.object(yahoo_engine, "get_unadjusted_history", side_effect=RuntimeError("x")), pytest.raises(PriceHistoryUnavailable):
            _REAL_FETCH("ZZLPH", "2025-01-06")
        with patch.object(yahoo_engine, "get_unadjusted_history", return_value=None):
            assert _REAL_FETCH("ZZLPH", "2025-01-06") is None


class TestLedgerUnits:
    SPLITS = {"2025-02-03": 4.0}

    def test_a_trade_before_the_split_is_valued_at_the_price_of_its_own_shares(self, tmp_path, yahoo):
        yahoo["ZZLPH"] = _closes([25.0] * 30, splits=self.SPLITS)
        closes, _ = _run(tmp_path, [_trade("2025-01-06", 100)])
        assert closes["2025-01-31"] == 100.0 and closes["2025-02-03"] == 25.0

    def test_a_trade_restated_by_an_import_keeps_the_adjusted_close(self, tmp_path, yahoo):
        yahoo["ZZLPH"] = _closes([25.0] * 30, splits=self.SPLITS)
        assert set(_run(tmp_path, [_trade("2025-01-06", 25)])[0]) == {25.0}

    def test_the_trade_price_is_compared_in_the_base_currency(self, tmp_path, yahoo):
        yahoo["ZZLPH"] = _closes([25.0] * 30, splits=self.SPLITS)
        closes, _ = _run(tmp_path, [_trade("2025-01-06", 80, rate=1.0)], rate=0.8)
        assert closes["2025-01-06"] == 100.0

    def test_a_price_that_fits_neither_side_changes_nothing(self, tmp_path, yahoo, caplog):
        yahoo["ZZLPH"] = _closes([25.0] * 30, splits=self.SPLITS)
        assert set(_run(tmp_path, [_trade("2025-01-06", 7)])[0]) == {25.0}
        assert "fits no side" in caplog.text


    def test_free_shares_keep_the_units_of_the_trade_before_them(self, tmp_path, yahoo):
        yahoo["ZZLPH"] = _closes([50.0] * 30, splits={"2025-02-03": 2.0})
        closes, _ = _run(tmp_path, [_trade("2025-01-06", 100), _trade("2025-01-20", 0)])
        assert closes["2025-01-10"] == closes["2025-01-27"] == 100.0 and closes["2025-02-03"] == 50.0

    def test_a_split_seen_only_in_the_regular_file_waits_for_the_full_history(self, tmp_path, yahoo):
        yahoo["ZZLPH"] = _closes([100.0] * 20, DAYS[:20])
        _run(tmp_path, [_trade("2025-01-06", 100)], last_day="2025-01-31")
        _closes([50.0] * 30).to_parquet(tmp_path / "ZZLPH.parquet")
        for answer in (None, RuntimeError("timeout")):
            yahoo["ZZLPH"] = answer
            closes, complete = _run(tmp_path, [_trade("2025-01-06", 100)])
            assert not complete and set(closes) == {100.0} and len(closes) == 20

    def test_a_closed_position_imported_again_after_a_split_is_downloaded_again(self, tmp_path, yahoo):
        yahoo["ZZLPH"] = _closes([100.0] * 30)
        _run(tmp_path, [_trade("2025-01-06", 100)], last_day="2025-01-20")
        yahoo["ZZLPH"] = _closes([50.0] * 30)
        closes, complete = _run(tmp_path, [_trade("2025-01-06", 50)], last_day="2025-01-20")
        assert complete and set(closes) == {50.0}

    def test_a_store_that_cannot_be_written_is_a_failure(self, tmp_path, yahoo, monkeypatch):
        yahoo["ZZLPH"] = _closes([50.0] * 30)
        monkeypatch.setattr(ledger_price_history, "write_parquet_atomic", MagicMock(side_effect=OSError("disk full")))
        assert _run(tmp_path, [_trade("2025-01-06", 50)]) == (None, False)


class TestFetch:
    """_fetch() on yfinance's own answers."""
    @pytest.fixture
    def history(self, monkeypatch):
        answer = MagicMock()
        session = SimpleNamespace(_transient_failures=0)
        monkeypatch.setattr("data_sources.yahoo_engine.yf.Ticker", lambda ticker, session: SimpleNamespace(history=answer))
        monkeypatch.setattr("data_sources.yahoo_engine._yahoo_call", lambda context, fetch, **kwargs: fetch(session))
        monkeypatch.setattr(ledger_price_history, "_fetch", _REAL_FETCH)
        yahoo_engine._cache.clear()
        answer.session = session
        yield answer
        yahoo_engine._cache.clear()

    def test_an_empty_answer_after_a_swallowed_network_error_is_a_failure(self, history):
        history.return_value = pd.DataFrame()
        assert ledger_price_history._fetch("ZZLPH", "2025-01-06") is None

        def fail(**kwargs):
            history.session._transient_failures += 1
            return pd.DataFrame()
        history.side_effect = fail
        with pytest.raises(PriceHistoryUnavailable):
            ledger_price_history._fetch("ZZLPH", "2025-01-06")

    def test_the_bar_of_the_day_of_the_request_is_left_out_even_from_the_cache(self, history, monkeypatch):
        today = pd.Timestamp.now(tz="UTC").tz_localize(None).normalize()
        days = pd.DatetimeIndex([today - pd.Timedelta(days=n) for n in (3, 2, 1, 0)])
        history.return_value = pd.DataFrame({c: [10.0, 10.0, 10.0, 11.0] for c in ("Open", "High", "Low", "Close", "Volume")}, index=days)
        for _ in range(2):
            assert today not in ledger_price_history._fetch("ZZLPH", str(days[0].date())).index
        assert history.call_count == 1

    def test_an_ignored_ticker_is_not_asked_for(self, history, monkeypatch):
        monkeypatch.setattr(ledger_price_history, "is_excluded_from_yahoo_fetch", lambda ticker: True)
        assert ledger_price_history._fetch("ZZLPH", "2025-01-06") is None and not history.called


class TestRebuild:
    @pytest.fixture
    def account(self, monkeypatch, tmp_path, yahoo):
        monkeypatch.setattr(accounts_engine, "HISTORICAL_DIR", tmp_path)
        conn = get_connection()
        try:
            for ticker in ("ZZONE", "ZZTWO"):
                conn.execute("INSERT INTO stock_signals (ticker, current_price, currency) VALUES (?, 10, 'GBP')", (ticker,))
            conn.commit()
        finally:
            conn.close()
        aid = create_account("FullPrices", "GBP")
        add_transaction(aid, "Buy", "2025-01-06", ticker="ZZONE", currency="GBP", quantity=1, unit_price=8, exchange_rate=1.0)
        add_transaction(aid, "Buy", "2025-01-20", ticker="ZZTWO", currency="GBP", quantity=1, unit_price=3, exchange_rate=1.0)
        yahoo["ZZONE"], yahoo["ZZTWO"] = _closes([10.0] * 30), _closes([5.0] * 30)
        return aid

    @staticmethod
    def _equity(aid):
        return {row["snapshot_date"]: row["equity_value"] for row in get_value_history(aid)}

    def test_a_failed_ticker_holds_back_only_the_days_it_was_held(self, account, yahoo):
        yahoo["ZZTWO"] = RuntimeError("timeout")
        assert accounts_engine.backfill_value_history(account) > 0
        equity = self._equity(account)
        assert equity["2025-01-17"] == 10.0 and "2025-01-20" not in equity
        state = get_history_state(account)
        assert state["rebuild_due"] and state["problem"] == "price history of ZZTWO"
        yahoo["ZZTWO"] = _closes([5.0] * 30)
        accounts_engine.backfill_value_history(account)
        assert self._equity(account)["2025-01-20"] == 15.0
        assert get_history_state(account)["rebuild_due"] is False and get_history_state(account)["problem"] is None

    def test_days_after_the_stored_closes_wait_for_a_failed_download(self, account, yahoo):
        yahoo["ZZTWO"] = _closes([5.0] * 15, DAYS[:15])
        accounts_engine.backfill_value_history(account, before="2025-01-25")
        yahoo["ZZTWO"] = RuntimeError("timeout")
        accounts_engine.backfill_value_history(account)
        equity = self._equity(account)
        assert equity["2025-01-24"] == 15.0 and "2025-02-03" not in equity and get_history_state(account)["rebuild_due"] is True

    def test_a_ticker_without_history_counts_at_cost_and_is_marked(self, account, yahoo):
        yahoo["ZZTWO"] = None
        accounts_engine.backfill_value_history(account)
        assert self._equity(account)["2025-01-20"] == 13.0
        history, note = accounts_engine.value_history_for_chart(account, "max")
        marks = {row["snapshot_date"]: row["part_at_cost"] for row in history}
        assert (marks["2025-01-17"], marks["2025-01-20"], note) == (False, True, None)
        assert accounts_engine.last_day_at_cost(account, "2025-01-18") == max(marks)
        assert accounts_engine.last_day_at_cost(account, "9999-01-01") is None

    def test_a_priced_day_is_not_replaced_by_one_at_cost_unless_the_ledger_changed(self, account, yahoo, monkeypatch, tmp_path):
        accounts_engine.backfill_value_history(account)
        assert self._equity(account)["2025-01-20"] == 15.0
        yahoo["ZZTWO"] = None
        monkeypatch.setattr(ledger_price_history, "LEDGER_PRICES_DIR", tmp_path / "lost")
        accounts_engine.backfill_value_history(account)
        assert self._equity(account)["2025-01-20"] == 15.0
        assert sum(row["equity_value_base"] for row in get_value_history_currency(account) if row["snapshot_date"] == "2025-01-20") == 15.0
        add_transaction(account, "Buy", "2025-01-21", ticker="ZZTWO", currency="GBP", quantity=1, unit_price=3, exchange_rate=1.0)
        accounts_engine.backfill_value_history(account)
        assert (self._equity(account)["2025-01-20"], self._equity(account)["2025-01-21"]) == (15.0, 16.0)

    def test_a_buy_moved_to_a_ticker_without_a_price_replaces_the_priced_days(self, account, yahoo):
        accounts_engine.backfill_value_history(account)
        assert self._equity(account)["2025-01-20"] == 15.0
        conn = get_connection()
        try:
            conn.execute("UPDATE account_transactions SET ticker = 'ZZNONE' WHERE account_id = ? AND ticker = 'ZZTWO'", (account,))
            conn.commit()
        finally:
            conn.close()
        accounts_engine.backfill_value_history(account)
        assert (self._equity(account)["2025-01-17"], self._equity(account)["2025-01-20"]) == (10.0, 13.0)

    def test_a_failed_rate_history_is_asked_for_once_per_rebuild(self, account, yahoo, monkeypatch):
        conn = get_connection()
        try:
            conn.execute("UPDATE stock_signals SET currency = 'SEK' WHERE ticker IN ('ZZONE', 'ZZTWO')")
            conn.commit()
        finally:
            conn.close()
        deep = MagicMock(side_effect=RuntimeError("timeout"))
        monkeypatch.setattr(accounts_engine, "cached_fx_close", lambda pair: None)
        monkeypatch.setattr(accounts_engine, "_deep_fx_close", deep)
        assert accounts_engine.backfill_value_history(account) == 0
        assert deep.call_count == 1 and get_history_state(account)["rebuild_due"] is True

    def test_two_failed_nights_send_one_message_and_a_complete_rebuild_one_more(self, account, yahoo):
        yahoo["ZZTWO"] = RuntimeError("timeout")
        with patch.object(accounts_engine, "notify") as notify:
            mark_history_rebuild_due(account, "x")
            accounts_engine.snapshot_all_accounts(scheduled=False)
            assert get_history_state(account)["failed_nights"] == 0
            for sent in (0, 1, 1):
                accounts_engine.snapshot_all_accounts()
                assert notify.call_count == sent
            text = notify.call_args.args[2]
            assert "FullPrices" in text and "price history of ZZTWO" in text
            assert "ZZTWO could not be read" in accounts_engine.value_history_for_chart(account, "max")[1]
            yahoo["ZZTWO"] = _closes([5.0] * 30)
            accounts_engine.snapshot_all_accounts()
            assert notify.call_count == 2 and "complete again" in notify.call_args.args[2]
            accounts_engine.snapshot_all_accounts()
            assert notify.call_count == 2

    def test_a_return_that_starts_on_a_missing_day_is_unavailable(self, account, yahoo):
        yahoo["ZZONE"] = RuntimeError("timeout")
        accounts_engine.resnapshot_account(account)
        assert set(accounts_engine.period_returns(account).values()) == {None}

    def test_the_migration_schedules_one_rebuild_of_every_account(self, account):
        from db.schema import migrate_db

        def migrate():
            conn = get_connection()
            try:
                migrate_db(conn, conn.cursor())
                conn.commit()
            finally:
                conn.close()
        conn = get_connection()
        try:
            conn.execute("DELETE FROM data_migrations WHERE name = 'account_history_full_prices'")
            conn.execute("DELETE FROM account_history_state")
            conn.commit()
        finally:
            conn.close()
        migrate()
        assert get_history_state(account)["rebuild_due"] is True
        assert accounts_engine.value_history_for_chart(account, "max")[1].startswith("Past values are calculated again")
        accounts_engine.backfill_value_history(account)
        migrate()
        assert get_history_state(account)["rebuild_due"] is False
