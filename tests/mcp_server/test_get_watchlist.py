"""get_watchlist tool: the Watchlist page's tickers with held flagged, key signals from the page's shared signal rows, cache-first price with no Yahoo call, null versus real values, page enrichments, stale signals, empty Watchlist, filters, paging, compact rows and refused caps, no write to the database."""
import contextlib
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

import config
from data_sources import yahoo_engine
from macro import regime_engine
from db.database import add_transaction, create_account, get_connection
from db.account_store import add_watchlist_item, get_watchlist_account, upsert_holding_price_limit

from constants import MCP_WATCHLIST_DEFAULT_ROWS, MCP_WATCHLIST_MAX_OFFSET, MCP_WATCHLIST_MAX_ROWS, MCP_WATCHLIST_QUOTE_REFRESH_WAIT_SECONDS
from mcp_server.envelope import iso_utc

from .helpers import ACCOUNT_TABLES, call, error_text, rpc, table_counts, tool_data

HELD, WATCHED, NO_SIGNALS, STALE, BARE = "ZZWLH", "ZZWLW", "ZZWLN", "ZZWLS", "ZZWLB"
_TICKERS = (HELD, WATCHED, NO_SIGNALS, STALE, BARE)


def _stamp(days_ago=0, seconds_ago=0):
    return (datetime.now(timezone.utc) - timedelta(days=days_ago, seconds=seconds_ago)).strftime("%Y-%m-%d %H:%M:%S")


def _day(days_from_now=0):
    return (datetime.now(timezone.utc) + timedelta(days=days_from_now)).strftime("%Y-%m-%d")


pytestmark = pytest.mark.restore_tables("watchlist_target_changes", "reverse_dcf")


@pytest.fixture(autouse=True)
def _features_live(monkeypatch):
    monkeypatch.setattr("mcp_server.freshness.pending", lambda key: None)


@pytest.fixture(autouse=True)
def no_yahoo():
    with patch.object(yahoo_engine.yahoo_engine, "get_quote_snapshot", side_effect=AssertionError("get_watchlist must never call Yahoo")):
        yield


@pytest.fixture
def watchlist():
    live_epoch = time.time() - 60
    conn = get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO stock_signals (ticker, last_updated, company_name, sector, currency, quote_type, current_price, ma_50_day, ma_200_day, "
            "trend_50d, trend_200d, rsi_14, overall_signal, composite_score, ml_confidence, next_earnings_date) "
            "VALUES (?, ?, 'Held Corp', 'Technology', 'GBp', 'EQUITY', 120.0, 110.0, 100.0, 'UP', 'UP', 55.0, 'BUY', 70, 66.0, ?)",
            (HELD, _stamp(seconds_ago=3600), _day(20)),
        )
        conn.execute(
            "INSERT OR REPLACE INTO stock_signals (ticker, last_updated, company_name, currency, quote_type, current_price, overall_signal, composite_score) "
            "VALUES (?, ?, 'Watched Inc', 'USD', 'EQUITY', 40.0, 'HOLD', 0)",
            (WATCHED, _stamp(seconds_ago=3600)),
        )
        conn.execute(
            "INSERT OR REPLACE INTO stock_signals (ticker, last_updated, company_name, currency, quote_type, current_price, ma_50_day, trend_50d, overall_signal, composite_score) "
            "VALUES (?, ?, 'Stale Ltd', 'USD', 'EQUITY', 30.0, 25.0, 'UP', 'SELL', 20)",
            (STALE, _stamp(days_ago=10)),
        )
        conn.execute(
            "INSERT OR REPLACE INTO stock_signals (ticker, last_updated, company_name, currency, quote_type, current_price, trend_50d, trend_200d) "
            "VALUES (?, ?, 'Bare Co', 'USD', 'EQUITY', 0.0, 'UP', 'UP')",
            (BARE, _stamp(seconds_ago=3600)),
        )
        conn.execute(
            "INSERT OR REPLACE INTO quant_signals (ticker, date, rsi_14, atr_pct, mom_1m, mom_3m, week52_pct, ml_confidence_score, ml_scored_at) "
            "VALUES (?, ?, 55.0, 0.02, 0.04, 0.08, 0.75, 72.5, datetime('now'))",
            (HELD, _day(-1)),
        )
        conn.execute(
            "INSERT OR REPLACE INTO trap_monitor_results (ticker, phase, bull_trap_level, bear_trap_level, cap_level, wyckoff_level, ema_distance, rsi, scan_ts) "
            "VALUES (?, 'BULL_TRAP_RISK', 'ELEVATED_RISK', 'SAFE', 'SAFE', 'SAFE', 1.0, 60.0, ?)",
            (HELD, _stamp(seconds_ago=600)),
        )
        conn.execute(
            "INSERT OR REPLACE INTO market_pulse_cache (ticker, name, price, change_pts, change_pct, is_positive, last_updated) "
            "VALUES (?, 'Held Corp', 121.0, 1.5, 1.25, 1, ?)",
            (HELD, live_epoch),
        )
        conn.commit()
    finally:
        conn.close()
    account = create_account("WlBookAcc", "GBP", initial_cash=0.0)
    add_transaction(account, "Buy", "2026-01-05", ticker=HELD, currency="GBP", quantity=10, unit_price=100, exchange_rate=1.0)
    book = get_watchlist_account()
    for ticker in _TICKERS:
        add_watchlist_item(book["id"], ticker, currency="USD", quote_type="EQUITY")
    upsert_holding_price_limit(book["id"], HELD, low_limit=90.0, high_limit=140.0)
    try:
        yield {"account": account, "watchlist": book["id"], "live_epoch": live_epoch}
    finally:
        conn = get_connection()
        try:
            for table in ACCOUNT_TABLES:
                conn.execute(f"DELETE FROM {table} WHERE account_id = ?", (account,))
            conn.execute("DELETE FROM accounts WHERE id = ?", (account,))
            conn.execute("DELETE FROM holding_price_limits WHERE account_id = ?", (book["id"],))
            conn.execute("DELETE FROM watchlist_items WHERE account_id = ?", (book["id"],))
            for table in ("stock_signals", "quant_signals", "market_pulse_cache", "trap_monitor_results"):
                conn.executemany(f"DELETE FROM {table} WHERE ticker = ?", [(t,) for t in _TICKERS])
            conn.commit()
        finally:
            conn.close()


@contextlib.contextmanager
def _sessions(open_exchanges=(), last_close_ago=7200):
    last_close = datetime.now(timezone.utc) - timedelta(seconds=last_close_ago)
    with patch("markets.market_session_helpers.is_trading_session", side_effect=lambda exchange, include_premarket=False: exchange in open_exchanges), \
         patch("markets.market_session_helpers.last_settled_session_close_utc", return_value=last_close):
        yield


def _seed_cache(ticker, price, seconds_ago):
    conn = get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO market_pulse_cache (ticker, name, price, change_pts, change_pct, is_positive, last_updated) VALUES (?, 'W', ?, 0.5, 0.3, 1, ?)",
            (ticker, price, time.time() - seconds_ago),
        )
        conn.commit()
    finally:
        conn.close()


def _watchlist(client, **arguments):
    return tool_data(call(client, "get_watchlist", {"limit": MCP_WATCHLIST_MAX_ROWS, **arguments}))


def _tickers(data):
    return [row["ticker"] for row in data["data"]["tickers"]]


def _row(data, ticker):
    return next(row for row in data["data"]["tickers"] if row["ticker"] == ticker)


def _seed_dcf(*rows):
    conn = get_connection()
    try:
        for ticker, implied, gap, verdict in rows:
            conn.execute(
                "INSERT OR REPLACE INTO reverse_dcf (ticker, computed_at, status, implied_fcf_cagr, expectation_gap, verdict) VALUES (?, ?, 'ok', ?, ?, ?)",
                (ticker, _stamp(), implied, gap, verdict),
            )
        conn.commit()
    finally:
        conn.close()


class TestReverseDcf:
    def test_rows_carry_the_stored_values_and_null_without_a_row(self, mcp_client, watchlist):
        _seed_dcf((HELD, 0.12, 0.04, "Reasonable"), (WATCHED, 0.30, 0.15, "Priced for Perfection"))
        data = _watchlist(mcp_client)
        held, watched, bare = _row(data, HELD), _row(data, WATCHED), _row(data, BARE)
        assert (held["implied_fcf_cagr"], held["expectation_gap"], held["dcf_verdict"]) == (0.12, 0.04, "Reasonable")
        assert (watched["implied_fcf_cagr"], watched["dcf_verdict"]) == (0.30, "Priced for Perfection")
        assert not {"implied_fcf_cagr", "expectation_gap", "dcf_verdict", "pillar_confluence", "buy_recommendation"} & bare.keys()
        assert bare["trend_50d"] is None

    @pytest.mark.parametrize("compact", [False, True])
    def test_the_long_term_verdict_is_listed_only_when_stored(self, mcp_client, watchlist, compact):
        _seed_dcf((HELD, 0.12, 0.04, "Reasonable"), (WATCHED, 0.30, 0.15, "Priced for Perfection"))
        conn = get_connection()
        try:
            conn.execute("UPDATE reverse_dcf SET long_term_verdict = 'Stretched' WHERE ticker = ?", (HELD,))
            conn.commit()
        finally:
            conn.close()
        data = _watchlist(mcp_client, compact=compact)
        assert (_row(data, HELD)["dcf_verdict"], _row(data, HELD)["dcf_long_term_verdict"]) == ("Reasonable", "Stretched")
        assert "dcf_long_term_verdict" not in _row(data, WATCHED) and "dcf_long_term_verdict" not in _row(data, BARE)

    def test_compact_leaves_out_the_null_fields(self, mcp_client, watchlist):
        _seed_dcf((HELD, 0.12, 0.04, "Reasonable"))
        data = _watchlist(mcp_client, compact=True)
        assert _row(data, HELD)["dcf_verdict"] == "Reasonable" and "dcf_verdict" not in _row(data, BARE)

    def test_units_state_fractions_gap_vocabulary_and_equity_basis(self, mcp_client, watchlist):
        units = _watchlist(mcp_client)["units"]["implied_fcf_cagr/expectation_gap/dcf_verdict/dcf_long_term_verdict"]
        for text in ("0.07 = 7%", "fraction points", "Stretched", "equity-based"):
            assert text in units


class TestQuoteRefresh:
    """A stale or unpriced Watchlist row on the returned page is fetched before the answer; a row still stale after that makes the envelope behind."""

    @pytest.fixture(autouse=True)
    def _setup(self, monkeypatch, watchlist):
        from concurrent.futures import Future
        conn = get_connection()
        try:
            conn.execute("UPDATE stock_signals SET last_updated = ? WHERE ticker = ?", (_stamp(seconds_ago=3600), STALE))
            conn.commit()
        finally:
            conn.close()
        for ticker in (STALE, NO_SIGNALS, BARE):
            _seed_cache(ticker, 10.0, 30)
        self.submits = []
        self.waits = []
        self.fetch_saves = True

        def submit(key, refresh, **kwargs):
            self.submits.append(key)
            future = Future()
            future.set_result(refresh())
            return future

        monkeypatch.setattr("mcp_server.prices.submit_cache_refresh", submit)
        monkeypatch.setattr("mcp_server.prices.tickers_needing_refresh", lambda stale, rate: list(stale))
        self.fetched = []

        def fetch(tickers, wait_seconds=None):
            self.fetched.append(list(tickers))
            self.waits.append(wait_seconds)
            if self.fetch_saves:
                for ticker in tickers:
                    _seed_cache(ticker, 41.0, 5)
            return True

        monkeypatch.setattr("mcp_server.prices.fetch_and_save_pulse", fetch)

    def test_a_stale_row_is_fetched_alone_and_the_saved_quote_makes_it_fresh(self, mcp_client):
        with _sessions(open_exchanges=("NYSE",)):
            data = _watchlist(mcp_client)
        assert self.fetched == [[WATCHED]]
        assert self.submits == [f"mcp_watchlist_quotes:{WATCHED}"]
        assert self.waits == [MCP_WATCHLIST_QUOTE_REFRESH_WAIT_SECONDS]
        price = _row(data, WATCHED)["price"]
        assert (price["value"], price.get("stale", False)) == (41.0, False) and "source" not in price
        assert data["stale"] is False and data["freshness"]["status"] != "behind"

    def test_a_fetch_that_does_not_finish_leaves_the_envelope_behind_naming_the_ticker(self, mcp_client, monkeypatch):
        monkeypatch.setattr("mcp_server.prices.submit_cache_refresh", lambda key, refresh, **kwargs: None)
        with _sessions(open_exchanges=("NYSE",)):
            data = _watchlist(mcp_client)
        assert _row(data, WATCHED)["price"]["stale"] is True
        assert data["stale"] is True and data["freshness"]["status"] == "behind"
        assert WATCHED in data["freshness"]["reason"] and "1 returned Watchlist ticker(s)" in data["freshness"]["reason"]
        assert HELD not in data["freshness"]["reason"]

    def test_a_quote_that_stays_stale_after_the_fetch_is_behind(self, mcp_client):
        self.fetch_saves = False
        with _sessions(open_exchanges=("NYSE",)):
            data = _watchlist(mcp_client)
        assert self.fetched == [[WATCHED]]
        assert data["freshness"]["status"] == "behind" and WATCHED in data["freshness"]["reason"]

    def test_a_quote_that_passes_the_limit_while_the_call_waits_is_not_stale(self, mcp_client, monkeypatch):
        _seed_cache(HELD, 36.0, 315)
        started = time.time() - 30
        monkeypatch.setattr("mcp_server.tools.get_watchlist.judging_time", lambda: started)
        with _sessions(open_exchanges=("NYSE",)):
            data = _watchlist(mcp_client)
        assert self.fetched == [[WATCHED]]
        assert "stale" not in _row(data, HELD)["price"] and data["freshness"]["status"] != "behind"

    def test_a_mutual_fund_is_neither_fetched_nor_makes_the_answer_behind(self, mcp_client):
        with _sessions(open_exchanges=("NYSE",)), patch("mcp_server.tools.get_watchlist.get_mutual_fund_tickers", return_value={WATCHED}):
            data = _watchlist(mcp_client)
        assert self.fetched == [] and self.submits == []
        assert data["stale"] is False and data["freshness"]["status"] != "behind"

    def test_fresh_rows_trigger_no_fetch(self, mcp_client):
        _seed_cache(WATCHED, 41.0, 5)
        with _sessions(open_exchanges=("NYSE",)):
            data = _watchlist(mcp_client)
        assert self.fetched == [] and self.submits == []
        assert data["stale"] is False

    def test_only_tickers_on_the_returned_page_are_fetched(self, mcp_client):
        with _sessions(open_exchanges=("NYSE",)):
            data = _watchlist(mcp_client, limit=1, scope="held")
        assert _tickers(data) == [HELD] and self.fetched == []

    def test_units_describe_the_fetch_and_the_freshness_rule(self, mcp_client):
        units = _watchlist(mcp_client)["units"]
        assert str(MCP_WATCHLIST_QUOTE_REFRESH_WAIT_SECONDS) in units["price.stale"] and "behind" in units["freshness"]


class TestRows:
    def test_envelope_and_every_watchlist_ticker_with_held_flagged(self, mcp_client, watchlist):
        data = _watchlist(mcp_client)
        assert set(data) == {"as_of", "age_seconds", "market_state", "session", "freshness", "pending_features", "base_currency", "units", "stale", "incomplete", "missing", "expected", "dip_radar", "data"}
        assert data["data"]["count"] == len(data["data"]["tickers"])
        assert {t["ticker"] for t in data["data"]["tickers"]} >= set(_TICKERS)
        assert _row(data, HELD)["held"] is True
        assert all(_row(data, t)["held"] is False for t in (WATCHED, NO_SIGNALS, STALE, BARE))

    def test_rows_match_the_watchlist_page_ticker_list(self, mcp_client, watchlist):
        from db.database import get_watchlist_tickers
        data = _watchlist(mcp_client)
        assert [t["ticker"] for t in data["data"]["tickers"]] == list(dict.fromkeys(get_watchlist_tickers()))

    def test_trend_unit_defines_the_label_as_the_average_direction_not_price_against_it(self, mcp_client, watchlist):
        unit = _watchlist(mcp_client)["units"]["trend_50d/trend_200d"]
        assert "21 trading days earlier" in unit and "sma_50/sma_200 from get_ticker_snapshot" in unit and "price is above" not in unit

    def test_a_neutral_trap_phase_is_null(self, mcp_client, watchlist):
        conn = get_connection()
        try:
            conn.execute("UPDATE trap_monitor_results SET phase = 'NEUTRAL' WHERE ticker = ?", (HELD,))
            conn.commit()
        finally:
            conn.close()
        assert _row(_watchlist(mcp_client), HELD)["trap_phase"] is None

    def test_signals_come_from_the_page_rows_in_documented_units(self, mcp_client, watchlist):
        row = _row(_watchlist(mcp_client), HELD)
        assert (row["name"], row["sector"], row["currency"]) == ("Held Corp", "Technology", "GBp")
        assert (row["overall_signal"], row["composite_score"]) == ("BUY", 70)
        assert (row["trend_50d"], row["trend_200d"], row["rsi_14"]) == ("UP", "UP", 55.0)
        assert (row["atr_pct"], row["mom_1m"], row["mom_3m"], row["week52_pct"]) == (0.02, 0.04, 0.08, 0.75)
        assert (row["ml_confidence"], row["trap_phase"]) == (72.5, "BULL_TRAP_RISK")
        assert row["position_targets"] == {"low_limit": 90.0, "high_limit": 140.0}
        assert row["next_earnings_date"] == _day(20)

    @pytest.mark.parametrize("offset, flag, marked", [(20, 1, True), (20, 0, False), (-3, 1, False)])
    def test_an_upcoming_date_yahoo_estimates_is_marked(self, mcp_client, watchlist, offset, flag, marked):
        conn = get_connection()
        try:
            conn.execute("UPDATE stock_signals SET next_earnings_date = ?, next_earnings_is_estimate = ? WHERE ticker = ?", (_day(offset), flag, HELD))
            conn.commit()
        finally:
            conn.close()
        assert _row(_watchlist(mcp_client), HELD).get("earnings_estimated") == (True if marked else None)

    def test_a_past_earnings_date_is_null_because_it_is_the_last_report(self, mcp_client, watchlist):
        conn = get_connection()
        try:
            conn.execute("UPDATE stock_signals SET next_earnings_date = ? WHERE ticker = ?", (_day(-3), HELD))
            conn.commit()
        finally:
            conn.close()
        assert _row(_watchlist(mcp_client), HELD)["next_earnings_date"] is None

    def test_price_is_regular_session_from_the_shared_cache(self, mcp_client, watchlist):
        row = _row(_watchlist(mcp_client), HELD)
        price = row["price"]
        assert row["currency"] == "GBp" and price["value"] == 121.0
        assert "source" not in price and "currency" not in price
        assert (price["day_change"], price["day_change_pct"], price.get("stale", False)) == (1.5, 1.25, False)
        assert "extended_hours" not in row

    def test_price_falls_back_to_the_nightly_stock_signals_price(self, mcp_client, watchlist):
        price = _row(_watchlist(mcp_client), WATCHED)["price"]
        assert (price["value"], price["source"]) == (40.0, "nightly_price") and "currency" not in price
        assert (price["day_change"], price["day_change_pct"]) == (None, None)

    def test_nightly_price_carries_the_move_between_the_last_two_stored_closes(self, mcp_client, watchlist):
        with patch("mcp_server.prices.last_session_change", return_value=(2.0, 5.26)) as change:
            data = _watchlist(mcp_client)
        price = _row(data, WATCHED)["price"]
        change.assert_any_call(WATCHED, 40.0)
        assert (price["source"], price["day_change"], price["day_change_pct"]) == ("nightly_price", 2.0, 5.26)
        assert not any("no day change" in line for line in data["missing"])

    def test_a_cached_quote_that_gave_way_to_the_nightly_price_gets_the_stored_close_change(self, mcp_client, watchlist):
        _seed_cache(WATCHED, 36.0, 5 * 3600)
        with _sessions(last_close_ago=7200), patch("mcp_server.prices.last_session_change", return_value=(2.0, 5.26)) as change:
            data = _watchlist(mcp_client)
        price = _row(data, WATCHED)["price"]
        change.assert_any_call(WATCHED, 40.0)
        assert (price["value"], price["source"], price["day_change"], price["day_change_pct"]) == (40.0, "nightly_price", 2.0, 5.26)
        assert not any("no day change" in line for line in data["missing"])

    def test_a_nightly_price_without_a_day_change_is_named_in_missing(self, mcp_client, watchlist):
        data = _watchlist(mcp_client)
        line = next(line for line in data["missing"] if "no day change" in line)
        assert WATCHED in line
        assert HELD not in line

    def test_a_cached_quote_from_before_the_tickers_last_close_gives_way_to_the_nightly_price_with_its_own_as_of(self, mcp_client, watchlist):
        _seed_cache(WATCHED, 36.0, 5 * 3600)
        with _sessions(last_close_ago=7200):
            price = _row(_watchlist(mcp_client), WATCHED)["price"]
        assert (price["value"], price.get("stale", False)) == (40.0, False)
        assert (price["day_change"], price["day_change_pct"]) == (None, None)
        nightly = datetime.now(timezone.utc) - timedelta(seconds=3600)
        assert abs(datetime.strptime(price["as_of"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc) - nightly) < timedelta(seconds=10)

    def test_a_cached_quote_from_before_the_last_close_with_no_newer_nightly_price_is_stale(self, mcp_client, watchlist):
        _seed_cache(WATCHED, 36.0, 5 * 3600)
        with _sessions(last_close_ago=1800):
            price = _row(_watchlist(mcp_client), WATCHED)["price"]
        assert (price["value"], price.get("stale", False)) == (36.0, True)

    def test_price_staleness_follows_the_tickers_own_exchange(self, mcp_client, watchlist):
        _seed_cache(WATCHED, 36.0, 600)
        with _sessions(open_exchanges=("NYSE",)):
            assert _row(_watchlist(mcp_client), WATCHED)["price"]["stale"] is True
        with _sessions(open_exchanges=("LSE",)):
            assert _row(_watchlist(mcp_client), WATCHED)["price"].get("stale") is None

    def test_the_nightly_price_is_stale_while_its_exchange_is_open_and_fresh_after_the_close(self, mcp_client, watchlist):
        with _sessions(open_exchanges=("NYSE",)):
            assert _row(_watchlist(mcp_client), WATCHED)["price"]["stale"] is True
        with _sessions(last_close_ago=7200):
            assert _row(_watchlist(mcp_client), WATCHED)["price"].get("stale") is None

    def test_units_state_that_staleness_is_judged_on_the_tickers_own_exchange(self, mcp_client, watchlist):
        assert "own exchange" in _watchlist(mcp_client)["units"]["price.stale"]

    def test_zero_score_is_kept_and_a_missing_value_is_null(self, mcp_client, watchlist):
        data = _watchlist(mcp_client)
        watched = _row(data, WATCHED)
        assert watched["composite_score"] == 0
        assert watched["rsi_14"] is None and watched["ml_confidence"] is None and watched["trap_phase"] is None
        assert "position_targets" not in watched
        assert watched["next_earnings_date"] is None

    def test_trend_needs_the_average_and_a_price(self, mcp_client, watchlist):
        data = _watchlist(mcp_client)
        stale = _row(data, STALE)
        assert (stale["trend_50d"], stale["trend_200d"]) == ("UP", None)
        bare = _row(data, BARE)
        assert (bare["trend_50d"], bare["trend_200d"], bare["price"]) == (None, None, None)


class TestMissingAndStale:
    def test_ticker_without_signals_is_all_null_and_listed(self, mcp_client, watchlist):
        data = _watchlist(mcp_client)
        row = _row(data, NO_SIGNALS)
        assert row["name"] is None and row["price"] is None and row["overall_signal"] is None
        assert row["composite_score"] is None and not {"signals_as_of", "signals_stale"} & set(row)
        assert any(NO_SIGNALS in line and "no stock_signals row" in line for line in data["missing"])
        assert any(BARE in line and "no cached price" in line for line in data["missing"])
        assert data["incomplete"] is True

    def test_signals_older_than_five_days_are_flagged_per_row(self, mcp_client, watchlist):
        data = _watchlist(mcp_client)
        assert _row(data, STALE)["signals_stale"] is True
        assert not {"signals_as_of", "signals_stale"} & set(_row(data, HELD))
        assert _row(data, STALE)["signals_as_of"] < data["data"]["signals_as_of"]

    @pytest.mark.parametrize("last_updated, shown", [(_stamp(days_ago=2), True), (None, None)])
    def test_a_row_from_another_run_or_without_a_time_keeps_its_own_time(self, mcp_client, watchlist, last_updated, shown):
        conn = get_connection()
        try:
            conn.execute("UPDATE stock_signals SET last_updated = ? WHERE ticker = ?", (last_updated, WATCHED))
            conn.commit()
        finally:
            conn.close()
        row = _row(_watchlist(mcp_client), WATCHED)
        assert "signals_as_of" in row and bool(row["signals_as_of"]) is bool(shown)
        assert "signals_stale" not in row

    def test_envelope_as_of_is_the_newest_data_while_an_old_signals_row_keeps_the_answer_behind(self, mcp_client, watchlist):
        with patch("mcp_server.envelope.get_exchange_session_state", return_value="open"), patch("mcp_server.tools.get_watchlist._behind", return_value=[]):
            data = _watchlist(mcp_client)
        rows = [_row(data, t) for t in _TICKERS]
        moments = [data["data"]["signals_as_of"]] + [m for row in rows for m in (row.get("signals_as_of"), (row["price"] or {}).get("as_of")) if m]
        moments = [datetime.strptime(m, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc) for m in moments]
        assert datetime.strptime(data["as_of"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc) == max(moments)
        assert data["age_seconds"] < 600 and _row(data, STALE)["signals_as_of"] < data["as_of"]
        assert data["stale"] is True and data["freshness"]["status"] == "behind"

    def test_envelope_as_of_is_not_later_than_the_times_shown_when_an_old_close_was_just_fetched(self, mcp_client, watchlist):
        conn = get_connection()
        try:
            conn.execute("UPDATE market_pulse_cache SET regular_quote_time = ?, last_updated = ?", (time.time() - 13 * 3600, time.time()))
            conn.commit()
        finally:
            conn.close()
        data = _watchlist(mcp_client)
        shown = [data["data"]["signals_as_of"]] + [m for t in _TICKERS for m in (_row(data, t).get("signals_as_of"), (_row(data, t)["price"] or {}).get("as_of")) if m]
        assert data["as_of"] == max(shown) < iso_utc(time.time() - 600)

    def test_empty_watchlist(self, mcp_client):
        with patch("mcp_server.tools.get_watchlist.get_watchlist_tickers", return_value=[]):
            data = _watchlist(mcp_client)
        assert data["data"] == {
            "count": 0, "total_matches": 0, "truncated": False, "next_offset": None,
            "bullish_confluence_count": 0, "buy_recommended_count": 0, "tickers": [],
        }
        assert data["as_of"] is None and data["missing"] == []


class TestMissingMlConfidence:
    @staticmethod
    def _ml_line(data):
        return next((line for line in data["missing"] if "no ML Confidence score" in line), None)

    def test_tickers_with_a_signals_row_and_no_ml_score_are_named_in_one_line(self, mcp_client, watchlist):
        data = _watchlist(mcp_client)
        line = self._ml_line(data)
        named = line.split(": ", 1)[1].split(", ")
        assert HELD not in named and NO_SIGNALS not in named
        assert {WATCHED, STALE, BARE} <= set(named)
        assert line.startswith(f"{len(named)} Watchlist ticker(s) have no ML Confidence score from the last ")
        assert "ml_confidence is null and regime_weighted_score" in line
        assert "only once it has 253 daily bars" in line
        assert sum("no ML Confidence score" in item for item in data["missing"]) == 1
        assert data["incomplete"] is True

    def test_short_history_tickers_are_an_expected_line_and_the_others_stay_missing(self, mcp_client, watchlist):
        with patch("mcp_server.tools.get_watchlist.short_history_tickers", return_value={WATCHED}):
            data = _watchlist(mcp_client)
        fault = self._ml_line(data)
        expected = next(line for line in data["expected"] if "no ML Confidence score" in line)
        assert expected.split(": ", 1)[0].endswith("; these have fewer stored bars") and expected.split(": ", 1)[1].split(", ") == [WATCHED]
        named = fault.split(": ", 1)[1].split(", ")
        assert WATCHED not in named and {STALE, BARE} <= set(named) and "fewer stored bars" not in fault
        assert data["incomplete"] is True

    def test_only_short_history_tickers_leave_the_answer_complete_of_that_gap(self, mcp_client, watchlist):
        with patch("mcp_server.tools.get_watchlist.short_history_tickers", side_effect=lambda tickers, *_: set(tickers)):
            data = _watchlist(mcp_client)
        assert self._ml_line(data) is None
        assert sum("no ML Confidence score" in item for item in data["expected"]) == 1

    def test_while_ml_confidence_is_pending_the_line_is_suppressed_and_the_feature_listed(self, mcp_client, watchlist, monkeypatch):
        entry = {"feature": "ML Confidence", "reason": "new. Not a fault.", "next_update": None}
        monkeypatch.setattr("mcp_server.freshness.pending", lambda key: entry if key == "ml_confidence" else None)
        data = _watchlist(mcp_client)
        assert self._ml_line(data) is None
        assert data["pending_features"] == [entry]

    def test_a_stale_ml_score_counts_as_missing(self, mcp_client, watchlist):
        conn = get_connection()
        try:
            conn.execute("UPDATE quant_signals SET ml_scored_at = datetime('now', '-60 days') WHERE ticker = ?", (HELD,))
            conn.commit()
        finally:
            conn.close()
        line = self._ml_line(_watchlist(mcp_client))
        assert HELD in line.split(": ", 1)[1].split(", ")

    def test_no_line_when_every_ticker_on_the_page_has_an_ml_score(self, mcp_client, watchlist):
        data = _watchlist(mcp_client, scope="held")
        assert _tickers(data) == [HELD]
        assert self._ml_line(data) is None

    def test_a_ticker_without_a_signals_row_is_not_named_as_lacking_ml(self, mcp_client, watchlist):
        line = self._ml_line(_watchlist(mcp_client))
        assert NO_SIGNALS not in line.split(": ", 1)[1].split(", ")


class TestMissingWeek52:
    @staticmethod
    def _line(data, key="missing"):
        return next((line for line in data[key] if "no week52_pct" in line), None)

    @staticmethod
    def _null_week52():
        conn = get_connection()
        try:
            conn.execute("UPDATE quant_signals SET week52_pct = NULL WHERE ticker = ?", (HELD,))
            conn.commit()
        finally:
            conn.close()

    def test_a_ticker_with_a_null_week52_pct_is_named_in_a_missing_line(self, mcp_client, watchlist):
        self._null_week52()
        data = _watchlist(mcp_client)
        line = self._line(data)
        assert isinstance(line, str) and "Watchlist ticker(s) have no week52_pct" in line
        assert HELD in line.split(": ", 1)[1].split(", ")
        assert "fewer stored bars" not in line

    def test_a_short_history_ticker_is_an_expected_line(self, mcp_client, watchlist):
        self._null_week52()
        with patch("mcp_server.tools.get_watchlist.short_history_tickers", side_effect=lambda tickers, *_: set(tickers)):
            data = _watchlist(mcp_client)
        assert self._line(data) is None
        expected = self._line(data, "expected")
        assert expected.split(": ", 1)[0].endswith("; these have fewer stored bars")
        assert HELD in expected.split(": ", 1)[1].split(", ")

    def test_a_ticker_with_week52_pct_is_not_named(self, mcp_client, watchlist):
        data = _watchlist(mcp_client, scope="held")
        assert self._line(data) is None and self._line(data, "expected") is None


class TestEnrichments:
    def test_confluence_recommendation_and_regime_score_are_shaped_from_the_page_functions(self, mcp_client, watchlist):
        confluence = {
            HELD: {"bullish_pillars": ["technical", "ml"], "bearish_pillars": [], "confluence": True, "direction": "bullish"},
            WATCHED: {"bullish_pillars": ["ml"], "bearish_pillars": [], "confluence": False, "direction": None},
        }
        regime = {HELD: {"score": 71.5, "regime": "Bull", "components": {}}}
        recommendation = {HELD: {"recommended": True, "pillar_confluence": confluence[HELD], "risk_reward": {"passes": True, "risk_reward": 2.4}, "regime_weighted_score": regime[HELD]}}
        with patch("mcp_server.tools.get_watchlist.evaluate_pillar_confluence_batch", return_value=confluence), \
             patch("mcp_server.tools.get_watchlist.compute_regime_weighted_score_batch", return_value=regime), \
             patch("mcp_server.tools.get_watchlist.evaluate_buy_recommendation_batch", return_value=recommendation) as batch:
            data = _watchlist(mcp_client)
        held = _row(data, HELD)
        assert held["pillar_confluence"] == {"direction": "bullish", "pillars": ["technical", "ml"]}
        assert held["buy_recommendation"] == {"recommended": True, "risk_reward": 2.4}
        assert held["regime_weighted_score"] == 71.5 and data["data"]["regime"] == "Bull"
        watched = _row(data, WATCHED)
        assert not {"pillar_confluence", "buy_recommendation"} & watched.keys() and watched["regime_weighted_score"] is None
        assert batch.call_args.kwargs == {"confluence_by_ticker": confluence, "regime_score_by_ticker": regime}

    def test_units_explain_that_null_confluence_is_not_missing_data(self, mcp_client, watchlist):
        units = _watchlist(mcp_client)["units"]
        assert "not missing data" in units["pillar_confluence"]
        assert "Crash" in units["regime_weighted_score"]


class TestCrashVetoLine:
    _REASON = "the market stress score, 0.90, is at or above the 0.75 threshold"

    @staticmethod
    def _line(data, key="expected"):
        return next((line for line in data[key] if "Crash Veto is on" in line), None)

    def test_a_veto_adds_one_expected_line_with_the_cause_and_no_missing_line(self, mcp_client, watchlist):
        with patch("mcp_server.tools.get_watchlist.crash_veto_reason", return_value=self._REASON):
            data = _watchlist(mcp_client)
        assert self._line(data) == f"regime_weighted_score is null on every row: the Crash Veto is on because {self._REASON} (Settings)"
        assert sum("Crash Veto is on" in line for line in data["expected"]) == 1
        assert self._line(data, "missing") is None

    def test_no_veto_adds_no_line(self, mcp_client, watchlist):
        with patch("mcp_server.tools.get_watchlist.crash_veto_reason", return_value=None):
            data = _watchlist(mcp_client)
        assert self._line(data) is None

    def test_the_targets_view_does_not_read_the_veto(self, mcp_client, watchlist):
        with patch("mcp_server.tools.get_watchlist.crash_veto_reason", return_value=self._REASON) as reason:
            data = _watchlist(mcp_client, view="targets")
        assert not reason.called and self._line(data) is None

    def test_an_empty_page_does_not_read_the_veto(self, mcp_client, watchlist):
        with patch("mcp_server.tools.get_watchlist.crash_veto_reason", return_value=self._REASON) as reason:
            data = _watchlist(mcp_client, offset=MCP_WATCHLIST_MAX_OFFSET)
        assert not reason.called and self._line(data) is None

    def test_the_units_name_the_expected_line_as_the_cause(self, mcp_client, watchlist):
        assert "expected names the cause" in _watchlist(mcp_client)["units"]["regime_weighted_score"]


@pytest.mark.restore_tables("watchlist_target_changes", "reverse_dcf", "market_regimes")
class TestRegimeScoreFromStoredRows:
    @pytest.fixture(autouse=True)
    def default_weights(self, monkeypatch):
        """Settings tests save other weights to the config file the whole test run shares."""
        settings = {**config.load_config(), "META_SCORING": config.DEFAULT_CONFIG["META_SCORING"]}
        monkeypatch.setattr(config, "load_config", lambda: settings)

    @staticmethod
    def _seed(*rows):
        conn = get_connection()
        try:
            conn.execute("DELETE FROM market_regimes")
            for days_ago, label, stress in rows:
                conn.execute(
                    "INSERT INTO market_regimes (date, price_hmm_state, price_hmm_label, market_stress_score) VALUES (?, ?, ?, ?)",
                    (_day(-days_ago), None if label is None else 0, label, stress),
                )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _answer(client):
        data = _watchlist(client)
        return _row(data, HELD)["regime_weighted_score"], data["data"].get("regime"), TestCrashVetoLine._line(data)

    def test_a_complete_row_scores_the_ticker(self, mcp_client, watchlist):
        self._seed((0, "Bull", 0.1))
        assert self._answer(mcp_client) == (68.8, "Bull", None)

    def test_a_newest_row_with_only_stress_keeps_the_score_of_the_earlier_regime(self, mcp_client, watchlist):
        self._seed((1, "Bull", None), (0, None, 0.1))
        assert self._answer(mcp_client) == (68.8, "Bull", None)

    def test_a_newest_row_with_only_the_regime_keeps_the_veto_of_the_earlier_stress_score(self, mcp_client, watchlist):
        self._seed((1, None, 0.9), (0, "Bull", None))
        score, regime, line = self._answer(mcp_client)
        assert score is None and regime is None and "market stress score, 0.90," in line

    @staticmethod
    def _regime_lines(data):
        return [[line for line in data[key] if "Crash Veto is on" in line or "no Market Regime (HMM)" in line] for key in ("missing", "expected")]

    def test_a_complete_row_adds_no_line(self, mcp_client, watchlist):
        self._seed((0, "Bull", 0.1))
        assert self._regime_lines(_watchlist(mcp_client)) == [[], []]

    @pytest.mark.parametrize("rows", [(), ((30, "Bull", None), (0, None, 0.1))], ids=["no_regime_stored", "stale_regime"])
    def test_no_current_regime_blanks_the_score_with_a_missing_line(self, mcp_client, watchlist, rows):
        self._seed(*rows)
        data = _watchlist(mcp_client)
        missing, expected = self._regime_lines(data)
        assert missing == ["regime_weighted_score is null on every row: no Market Regime (HMM) from the last 5 trading days is available"]
        assert expected == [] and data["incomplete"] is True
        assert _row(data, HELD)["regime_weighted_score"] is None and "regime" not in data["data"]

    def test_a_veto_without_a_current_regime_gives_only_the_expected_line(self, mcp_client, watchlist):
        self._seed((30, "Bull", None), (0, None, 0.9))
        missing, expected = self._regime_lines(_watchlist(mcp_client))
        assert missing == [] and len(expected) == 1 and "Crash Veto is on" in expected[0]

    @pytest.mark.parametrize("arguments", [{"view": "targets"}, {"offset": MCP_WATCHLIST_MAX_OFFSET}], ids=["targets_view", "empty_page"])
    def test_an_answer_without_scores_carries_no_regime_line(self, mcp_client, watchlist, arguments):
        self._seed()
        assert self._regime_lines(_watchlist(mcp_client, **arguments)) == [[], []]

    def test_one_answer_reads_the_inputs_once(self, mcp_client, watchlist):
        self._seed((0, "Bull", 0.1))
        read = MagicMock(side_effect=regime_engine.crash_veto_inputs)
        with patch("mcp_server.tools.get_watchlist.crash_veto_inputs", read), patch("macro.regime_engine.crash_veto_inputs", read):
            _watchlist(mcp_client)
        assert read.call_count == 1

    def test_the_units_say_a_missing_current_regime_blanks_the_score(self, mcp_client, watchlist):
        assert "no current regime exists" in _watchlist(mcp_client)["units"]["regime_weighted_score"]


class TestReadOnly:
    def test_tool_leaves_the_database_unchanged(self, mcp_client, watchlist):
        before = table_counts()
        _watchlist(mcp_client)
        assert table_counts() == before


class TestPayloadControls:
    def test_schema_has_only_optional_arguments_and_the_caps(self, mcp_client):
        tool = {t["name"]: t for t in rpc(mcp_client, "tools/list").json()["result"]["tools"]}["get_watchlist"]
        properties = tool["inputSchema"]["properties"]
        assert tool["inputSchema"].get("required", []) == []
        assert (properties["limit"]["maximum"], properties["limit"]["default"]) == (MCP_WATCHLIST_MAX_ROWS, MCP_WATCHLIST_DEFAULT_ROWS)
        assert properties["offset"]["maximum"] == MCP_WATCHLIST_MAX_OFFSET
        assert set(properties) == {"scope", "min_composite_score", "only_buy_recommended", "limit", "offset", "compact", "view", "order"}

    @pytest.mark.parametrize("arguments, name", [
        ({"limit": MCP_WATCHLIST_MAX_ROWS + 1}, "limit"), ({"limit": 0}, "limit"), ({"offset": -1}, "offset"),
        ({"offset": MCP_WATCHLIST_MAX_OFFSET + 1}, "offset"), ({"min_composite_score": 101}, "min_composite_score"), ({"min_composite_score": -101}, "min_composite_score"),
        ({"scope": "everything"}, "scope"), ({"order": "newest"}, "order"),
    ])
    def test_a_value_past_a_cap_is_refused_not_clamped(self, mcp_client, watchlist, arguments, name):
        assert name in error_text(call(mcp_client, "get_watchlist", arguments))

    def test_no_arguments_returns_the_first_default_page(self, mcp_client, watchlist):
        data = tool_data(call(mcp_client, "get_watchlist"))
        assert data["data"]["count"] == len(data["data"]["tickers"]) <= MCP_WATCHLIST_DEFAULT_ROWS
        assert data["data"]["total_matches"] >= len(_TICKERS)

    def test_pages_follow_the_watchlist_order_and_cover_every_ticker_once(self, mcp_client, watchlist):
        full = _tickers(_watchlist(mcp_client))
        seen, offset = [], 0
        while offset is not None:
            page = _watchlist(mcp_client, limit=2, offset=offset)
            assert page["data"]["total_matches"] == len(full)
            assert page["data"]["count"] == len(page["data"]["tickers"]) <= 2
            assert page["data"]["truncated"] is (page["data"]["next_offset"] is not None)
            seen += _tickers(page)
            offset = page["data"]["next_offset"]
        assert seen == full

    @pytest.mark.parametrize("view", ["full", "targets"])
    def test_lowest_score_puts_the_weakest_first_and_unscored_tickers_last(self, mcp_client, watchlist, view):
        order = _tickers(_watchlist(mcp_client, order="lowest_score", limit=MCP_WATCHLIST_MAX_ROWS, view=view))
        assert [t for t in order if t in (WATCHED, STALE, HELD)] == [WATCHED, STALE, HELD]
        assert min(order.index(NO_SIGNALS), order.index(BARE)) > order.index(HELD)
        assert sorted(order) == sorted(_tickers(_watchlist(mcp_client, limit=MCP_WATCHLIST_MAX_ROWS)))

    def test_lowest_score_is_applied_before_paging_and_after_the_filters(self, mcp_client, watchlist):
        full = _tickers(_watchlist(mcp_client, order="lowest_score", limit=MCP_WATCHLIST_MAX_ROWS))
        assert _tickers(_watchlist(mcp_client, order="lowest_score", limit=2, offset=1)) == full[1:3]
        floor = _tickers(_watchlist(mcp_client, order="lowest_score", min_composite_score=20))
        assert floor == [t for t in full if t in floor] and STALE in floor and WATCHED not in floor

    def test_an_offset_past_the_end_is_an_empty_last_page(self, mcp_client, watchlist):
        data = _watchlist(mcp_client, offset=MCP_WATCHLIST_MAX_OFFSET)["data"]
        assert data["tickers"] == [] and data["count"] == 0
        assert data["total_matches"] > 0 and data["truncated"] is False and data["next_offset"] is None

    def test_scope_keeps_held_or_not_held_tickers(self, mcp_client, watchlist):
        held = _watchlist(mcp_client, scope="held")
        assert HELD in _tickers(held)
        assert all(row["held"] is True for row in held["data"]["tickers"])
        not_held = _watchlist(mcp_client, scope="watchlist_only")
        assert HELD not in _tickers(not_held)
        assert {WATCHED, NO_SIGNALS, STALE, BARE} <= set(_tickers(not_held))
        assert all(row["held"] is False for row in not_held["data"]["tickers"])
        assert held["data"]["total_matches"] + not_held["data"]["total_matches"] == _watchlist(mcp_client)["data"]["total_matches"]

    def test_min_composite_score_leaves_out_lower_and_missing_scores(self, mcp_client, watchlist):
        assert set(_tickers(_watchlist(mcp_client, min_composite_score=60))) & set(_TICKERS) == {HELD}
        kept = set(_tickers(_watchlist(mcp_client, min_composite_score=0))) & set(_TICKERS)
        assert kept == {HELD, WATCHED, STALE}

    def test_min_composite_score_accepts_a_negative_floor(self, mcp_client, watchlist):
        conn = get_connection()
        try:
            conn.execute("UPDATE stock_signals SET composite_score = -20 WHERE ticker = ?", (STALE,))
            conn.commit()
        finally:
            conn.close()
        assert STALE in set(_tickers(_watchlist(mcp_client, min_composite_score=-20)))
        assert STALE not in set(_tickers(_watchlist(mcp_client, min_composite_score=-19)))
        assert STALE not in set(_tickers(_watchlist(mcp_client, min_composite_score=0)))

    def test_only_buy_recommended_filters_before_paging(self, mcp_client, watchlist):
        recommendation = {"recommended": True, "pillar_confluence": None, "risk_reward": {"passes": True, "risk_reward": 2.0}, "regime_weighted_score": None}
        results = {HELD: recommendation, WATCHED: {**recommendation, "recommended": False}}
        with patch("mcp_server.tools.get_watchlist.evaluate_buy_recommendation_batch", return_value=results) as batch:
            data = _watchlist(mcp_client, only_buy_recommended=True, limit=1)
        assert _tickers(data) == [HELD]
        assert (data["data"]["total_matches"], data["data"]["truncated"]) == (1, False)
        assert set(_TICKERS) <= set(batch.call_args.args[0])

    def test_counts_cover_every_matching_ticker_not_only_the_returned_page(self, mcp_client, watchlist):
        bullish = {"bullish_pillars": ["technical", "ml"], "bearish_pillars": [], "confluence": True, "direction": "bullish"}
        bearish = {"bullish_pillars": [], "bearish_pillars": ["technical", "ml"], "confluence": True, "direction": "bearish"}
        confluence = {HELD: bullish, WATCHED: bullish, STALE: bearish}
        recommendation = {"recommended": True, "pillar_confluence": bullish, "risk_reward": {"passes": True, "risk_reward": 2.0}, "regime_weighted_score": None}
        results = {HELD: recommendation, WATCHED: {**recommendation, "recommended": False}}
        with patch("mcp_server.tools.get_watchlist.evaluate_pillar_confluence_batch", return_value=confluence) as batch, \
             patch("mcp_server.tools.get_watchlist.evaluate_buy_recommendation_batch", return_value=results):
            data = _watchlist(mcp_client, limit=1)
            narrowed = _watchlist(mcp_client, limit=1, only_buy_recommended=True)
        assert data["data"]["count"] == 1
        assert (data["data"]["bullish_confluence_count"], data["data"]["buy_recommended_count"]) == (2, 1)
        assert (narrowed["data"]["bullish_confluence_count"], narrowed["data"]["buy_recommended_count"]) == (2, 1)
        assert set(_TICKERS) <= set(batch.call_args.args[0])

    def test_counts_are_zero_when_nothing_is_bullish(self, mcp_client, watchlist):
        with patch("mcp_server.tools.get_watchlist.evaluate_pillar_confluence_batch", return_value={}):
            data = _watchlist(mcp_client)
        assert (data["data"]["bullish_confluence_count"], data["data"]["buy_recommended_count"]) == (0, 0)
        assert "bullish_confluence_count" in data["units"]["bullish_confluence_count/buy_recommended_count"]

    def test_long_floats_are_rounded_where_the_row_is_built(self, mcp_client, watchlist):
        conn = get_connection()
        try:
            conn.execute("UPDATE stock_signals SET rsi_14 = 55.123456789 WHERE ticker = ?", (HELD,))
            conn.execute("UPDATE quant_signals SET atr_pct = 0.0234567891, week52_pct = 0.7512345678 WHERE ticker = ?", (HELD,))
            conn.execute("UPDATE market_pulse_cache SET price = 16.739999771118164, change_pts = 1.5000001234, change_pct = 1.2512345678 WHERE ticker = ?", (HELD,))
            conn.commit()
        finally:
            conn.close()
        upsert_holding_price_limit(watchlist["watchlist"], HELD, low_limit=90.123456789, high_limit=140.0)
        row = _row(_watchlist(mcp_client), HELD)
        assert (row["rsi_14"], row["atr_pct"], row["week52_pct"]) == (55.1, 0.0235, 0.7512)
        assert (row["price"]["value"], row["price"]["day_change"], row["price"]["day_change_pct"]) == (16.74, 1.5, 1.25)
        assert row["position_targets"] == {"low_limit": 90.1235, "high_limit": 140.0}

    def test_position_targets_hold_only_the_set_limits(self, mcp_client, watchlist):
        upsert_holding_price_limit(watchlist["watchlist"], HELD, low_limit=None, high_limit=140.0)
        assert _row(_watchlist(mcp_client), HELD)["position_targets"] == {"high_limit": 140.0}

    def test_compact_leaves_out_null_fields_and_keeps_real_values(self, mcp_client, watchlist):
        full = _row(_watchlist(mcp_client), WATCHED)
        compact = _row(_watchlist(mcp_client, compact=True), WATCHED)
        assert compact["composite_score"] == 0
        assert not {"name", "sector", "held", "signals_stale", "signals_as_of"} & set(compact)
        assert "rsi_14" not in compact and "position_targets" not in compact and "pillar_confluence" not in compact
        assert full["price"]["day_change"] is None and "day_change" not in compact["price"]
        assert "stale" not in _row(_watchlist(mcp_client, compact=True), HELD)["price"]
        assert compact["price"]["value"] == full["price"]["value"]
        held = _row(_watchlist(mcp_client, compact=True), HELD)
        assert held["position_targets"] == {"low_limit": 90.0, "high_limit": 140.0}
        assert all(value is not None for value in held.values())

    def test_compact_row_of_a_ticker_without_signals_keeps_only_what_exists(self, mcp_client, watchlist):
        assert _row(_watchlist(mcp_client, compact=True), NO_SIGNALS) == {"ticker": NO_SIGNALS}

    def test_price_source_and_currency_are_left_out_by_default_but_the_nightly_source_is_kept(self, mcp_client, watchlist):
        row = _row(_watchlist(mcp_client), WATCHED)
        assert row["price"]["source"] == "nightly_price" and "currency" not in row["price"]
        assert "source" not in _row(_watchlist(mcp_client), HELD)["price"]

    def test_compact_keeps_the_signal_time_and_stale_flag_of_a_stale_row(self, mcp_client, watchlist):
        data = _watchlist(mcp_client, compact=True)
        stale = _row(data, STALE)
        assert stale["signals_stale"] is True and stale["signals_as_of"]
        fresh = _row(data, HELD)
        assert not {"signals_stale", "signals_as_of", "name", "sector"} & set(fresh) and fresh["held"] is True
        assert "held" not in _row(data, WATCHED)

    def test_targets_view_rows_hold_only_the_target_review_keys(self, mcp_client, watchlist):
        data = _watchlist(mcp_client, view="targets")
        allowed = {"ticker", "currency", "price", "atr_pct", "position_targets"}
        assert set(_tickers(data)) == set(_TICKERS)
        for row in data["data"]["tickers"]:
            assert set(row) <= allowed
            assert all(value is not None for value in row.values())
            assert set(row.get("price", {})) <= {"value", "currency", "as_of", "stale"}
        assert "bullish_confluence_count" not in data["data"] and "buy_recommended_count" not in data["data"]
        held = _row(data, HELD)
        assert held["position_targets"] == {"low_limit": 90.0, "high_limit": 140.0} and held["atr_pct"] == 0.02
        assert "position_targets" not in _row(data, WATCHED)
        assert "stale" not in held["price"] and "as_of" in held["price"]
        assert "signals_as_of" not in data["data"] and "regime" not in data["data"]

    def test_targets_view_explains_only_the_keys_it_returns(self, mcp_client, watchlist):
        units, full = _watchlist(mcp_client, view="targets")["units"], _watchlist(mcp_client)["units"]
        assert set(units) == {
            "filters", "limit/offset", "view", "freshness", "price.value", "price.currency", "price.stale", "atr_pct, mom_1m, mom_3m, week52_pct", "position_targets",
        }
        assert all(units[key] == full[key] for key in units)

    def test_targets_view_skips_the_batches_and_missing_lines_the_view_does_not_show(self, mcp_client, watchlist):
        with patch("mcp_server.tools.get_watchlist.evaluate_pillar_confluence_batch") as confluence, \
             patch("mcp_server.tools.get_watchlist.compute_regime_weighted_score_batch") as regime, \
             patch("mcp_server.tools.get_watchlist.evaluate_buy_recommendation_batch") as recommendations:
            data = _watchlist(mcp_client, view="targets")
        assert not (confluence.called or regime.called or recommendations.called)
        assert not any("no day change" in line or "ml_confidence" in line or "week52" in line for line in data["missing"])

    def test_targets_view_with_only_buy_recommended_still_filters(self, mcp_client, watchlist):
        recommendation = {"recommended": True, "pillar_confluence": None, "risk_reward": {"passes": True, "risk_reward": 2.0}, "regime_weighted_score": None}
        results = {HELD: recommendation, WATCHED: {**recommendation, "recommended": False}}
        with patch("mcp_server.tools.get_watchlist.evaluate_buy_recommendation_batch", return_value=results) as batch:
            data = _watchlist(mcp_client, view="targets", only_buy_recommended=True)
        assert batch.called and _tickers(data) == [HELD]
        assert set(_row(data, HELD)) <= {"ticker", "currency", "price", "atr_pct", "position_targets"}

    def test_missing_names_only_the_tickers_on_the_returned_page(self, mcp_client, watchlist):
        data = _watchlist(mcp_client, scope="held")
        assert NO_SIGNALS not in " ".join(data["missing"])

    def test_units_explain_the_filters_paging_and_compact(self, mcp_client, watchlist):
        units = _watchlist(mcp_client)["units"]
        assert "next_offset" in units["limit/offset"] and "refused" in units["limit/offset"]
        assert "never zero" in units["compact"]
        assert "never matches" in units["filters"]
