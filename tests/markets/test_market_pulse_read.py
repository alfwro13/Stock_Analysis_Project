"""
MARKET PULSE READ FUNCTIONS

Covers get_cached_pulse_from_db() and get_all_cached_pulse():
  - index/asset split is determined by INDEX_TICKERS membership
  - de-duplication: same ticker in portfolio and watchlist appears once in assets
  - staleness flag: is_stale only when age > max(refresh_rate * 2, 300s floor) AND market is open
  - sentinel row for missing cache entry (price=0, is_stale=True when market open)
  - IGNORED_TICKERS filtering
  - needs_refresh flag: True when age > refresh_rate AND market is open
  - closed-market: is_stale=False, needs_refresh=False even for old data
"""

import contextlib
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from accounts.accounts_engine import current_price_map
from db import database as _db
from db.helpers import parse_utc_epoch
from markets import market_pulse as _mp
from markets import market_pulse_write as _mw
from markets import market_session_helpers as _ms


@contextlib.contextmanager
def _patch_trading_session(value, last_close_ago=2 * 86400):
    last_close = datetime.now(timezone.utc) - timedelta(seconds=last_close_ago)
    with patch("markets.market_pulse.is_trading_session", return_value=value), \
         patch("markets.market_session_helpers.is_trading_session", return_value=value), \
         patch("markets.market_session_helpers.last_settled_session_close_utc", return_value=last_close):
        yield


@contextlib.contextmanager
def _pin_session_clock():
    # The settle gate also counts an exchange's pre/post session, and a row older than its last close, as needing a refresh; both read the real clock.
    last_close = datetime.now(timezone.utc) - timedelta(days=2)
    with patch("markets.market_session_helpers.get_exchange_session_state", return_value="open"), \
         patch("markets.market_session_helpers.last_settled_session_close_utc", return_value=last_close):
        yield


# ── helpers ───────────────────────────────────────────────────────────────────

INDEX_TICKER = "^GSPC"    # always in INDEX_TICKERS
ASSET_TICKER = "_MPR_TEST_ASSET"


def _conn():
    import sqlite3
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def _seed_pulse(ticker: str, price: float = 100.0, change_pts: float = 1.0,
                change_pct: float = 1.0, is_positive: int = 1,
                last_updated: float | None = None, quote_time: float | None = None, market_state: str | None = None,
                market_state_updated_at: float | None = None):
    if last_updated is None:
        last_updated = time.time()
    c = _conn()
    c.execute(
        "INSERT OR REPLACE INTO market_pulse_cache "
        "(ticker, name, price, change_pts, change_pct, is_positive, last_updated, regular_quote_time, market_state, market_state_updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (ticker, f"Name_{ticker}", price, change_pts, change_pct, is_positive, last_updated, quote_time, market_state, market_state_updated_at),
    )
    c.commit()
    c.close()


def _seed_quant_signal(ticker: str, score: float, date: str = "2026-06-07"):
    c = _conn()
    c.execute(
        "INSERT OR REPLACE INTO quant_signals "
        "(ticker, date, sentiment_score, sentiment_scored_at) VALUES (?, ?, ?, datetime('now'))",
        (ticker, date, score),
    )
    c.commit()
    c.close()


def _seed_stock_signal(ticker: str, price: float, last_updated: str, currency: str = "USD"):
    c = _conn()
    c.execute(
        "INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency, last_updated) VALUES (?, ?, ?, ?)",
        (ticker, price, currency, last_updated),
    )
    c.commit()
    c.close()


def _clear(*tickers):
    c = _conn()
    for t in tickers:
        c.execute("DELETE FROM market_pulse_cache WHERE ticker = ?", (t,))
        c.execute("DELETE FROM quant_signals WHERE ticker = ?", (t,))
        c.execute("DELETE FROM stock_signals WHERE ticker = ?", (t,))
    c.commit()
    c.close()


# ── _select_active_pulse_tickers ────────────────────────────────────────────────

class TestSelectActivePulseTickers:
    LEGACY_TEN = {"^FTSE", "^FTMC", "GBPUSD=X", "BZ=F", "UK10YG",
                  "^GSPC", "^NDX", "^TYX", "^TNX", "DX-Y.NYB"}

    def test_static_mode_returns_pulse_tile_set(self):
        result = _mp._select_active_pulse_tickers({"UI_PREFERENCES": {"MARKET_PULSE_DYNAMIC": False}})
        assert set(result.keys()) == self.LEGACY_TEN

    def test_static_mode_respects_desktop_count_cap(self):
        result = _mp._select_active_pulse_tickers({
            "UI_PREFERENCES": {"MARKET_PULSE_DYNAMIC": False, "MARKET_PULSE_DESKTOP_COUNT": 3}
        })
        assert len(result) == 3

    def test_dynamic_mode_delegates_to_markets_engine(self):
        with patch("markets.markets_engine.select_pulse_tickers", return_value={"desktop": ["^GSPC", "GC=F"], "mobile": ["^GSPC"]}) as mock_select:
            result = _mp._select_active_pulse_tickers({
                "UI_PREFERENCES": {"MARKET_PULSE_DYNAMIC": True, "MARKET_PULSE_DESKTOP_COUNT": 2, "MARKET_PULSE_MOBILE_COUNT": 1}
            })
        mock_select.assert_called_once_with(dynamic=True, desktop_count=2, mobile_count=1)
        assert set(result.keys()) == {"^GSPC", "GC=F"}

    def test_dynamic_mode_falls_back_to_static_on_error(self):
        with patch("markets.markets_engine.select_pulse_tickers", side_effect=RuntimeError("boom")):
            result = _mp._select_active_pulse_tickers({"UI_PREFERENCES": {"MARKET_PULSE_DYNAMIC": True}})
        assert set(result.keys()) == self.LEGACY_TEN

    def test_default_config_missing_ui_preferences_uses_static(self):
        result = _mp._select_active_pulse_tickers({})
        assert set(result.keys()) == self.LEGACY_TEN


# ── get_cached_pulse_from_db ──────────────────────────────────────────────────

class TestGetCachedPulseFromDb:
    def teardown_method(self):
        _clear(ASSET_TICKER, INDEX_TICKER, "NESN.SW")

    def test_known_index_ticker_lands_in_indexes(self):
        """Forces static mode so this test exercises the plain seeded index-ticker set,
        independent of whether MARKET_PULSE_DYNAMIC happens to be on in the real config —
        dynamic mode picks its own live, exchange-state-dependent tile set (see
        TestSelectActivePulseTickers), which is not what this test is about."""
        _seed_pulse(INDEX_TICKER)
        with patch("markets.market_pulse.load_config", return_value={"UI_PREFERENCES": {}}):
            result = _mp.get_cached_pulse_from_db([], refresh_rate=60)
        index_tickers = [r["ticker"] for r in result["indexes"]]
        assert INDEX_TICKER in index_tickers

    def test_custom_asset_ticker_lands_in_assets(self):
        _seed_pulse(ASSET_TICKER)
        result = _mp.get_cached_pulse_from_db([ASSET_TICKER], refresh_rate=60)
        asset_tickers = [r["ticker"] for r in result["assets"]]
        assert ASSET_TICKER in asset_tickers

    def test_custom_asset_not_in_indexes(self):
        _seed_pulse(ASSET_TICKER)
        result = _mp.get_cached_pulse_from_db([ASSET_TICKER], refresh_rate=60)
        index_tickers = [r["ticker"] for r in result["indexes"]]
        assert ASSET_TICKER not in index_tickers

    def test_the_time_of_the_quote_comes_with_its_price(self):
        _seed_pulse(ASSET_TICKER, quote_time=1795449600.0)
        result = _mp.get_cached_pulse_from_db([ASSET_TICKER, "_MPR_NO_ROW"], refresh_rate=60)
        assert {r["ticker"]: r["quote_time"] for r in result["assets"]} == {ASSET_TICKER: 1795449600.0, "_MPR_NO_ROW": None}

    def test_a_price_from_stock_signals_has_no_quote_time(self):
        _seed_pulse(ASSET_TICKER, price=100.0, last_updated=time.time() - 864000, quote_time=1795449600.0)
        _seed_stock_signal(ASSET_TICKER, 120.0, datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
        asset = _mp.get_cached_pulse_from_db([ASSET_TICKER], refresh_rate=60)["assets"][0]
        assert (asset["price"], asset["quote_time"]) == (120.0, None)

    def test_is_stale_false_when_fresh(self):
        _seed_pulse(ASSET_TICKER, last_updated=time.time())
        result = _mp.get_cached_pulse_from_db([ASSET_TICKER], refresh_rate=60)
        asset = next(r for r in result["assets"] if r["ticker"] == ASSET_TICKER)
        assert asset["is_stale"] is False

    def test_is_stale_true_when_old(self):
        _seed_pulse(ASSET_TICKER, last_updated=time.time() - 301)  # beyond the 5-minute floor
        with _patch_trading_session(True):
            result = _mp.get_cached_pulse_from_db([ASSET_TICKER], refresh_rate=60)
        asset = next(r for r in result["assets"] if r["ticker"] == ASSET_TICKER)
        assert asset["is_stale"] is True

    def test_closed_exchange_row_predating_last_close_needs_refresh(self):
        last_close = datetime.now(timezone.utc) - timedelta(hours=2)
        _seed_pulse("NESN.SW", last_updated=last_close.timestamp() - 600)
        with patch("markets.market_pulse.is_trading_session", return_value=False), \
             patch("markets.market_session_helpers.is_quote_settled", return_value=False), \
             patch("markets.market_session_helpers.get_exchange_session_state", return_value="closed"), \
             patch("markets.market_session_helpers.is_trading_session", return_value=False), \
             patch("markets.market_session_helpers.last_settled_session_close_utc", return_value=last_close):
            result = _mp.get_cached_pulse_from_db(["NESN.SW"], refresh_rate=60)
        asset = next(r for r in result["assets"] if r["ticker"] == "NESN.SW")
        assert asset["needs_refresh"] is True

    def test_closed_exchange_row_postdating_last_close_does_not_need_refresh(self):
        last_close = datetime.now(timezone.utc) - timedelta(hours=2)
        _seed_pulse("NESN.SW", last_updated=last_close.timestamp() + 600)
        with patch("markets.market_pulse.is_trading_session", return_value=False), \
             patch("markets.market_session_helpers.is_quote_settled", return_value=False), \
             patch("markets.market_session_helpers.get_exchange_session_state", return_value="closed"), \
             patch("markets.market_session_helpers.is_trading_session", return_value=False), \
             patch("markets.market_session_helpers.last_settled_session_close_utc", return_value=last_close):
            result = _mp.get_cached_pulse_from_db(["NESN.SW"], refresh_rate=60)
        asset = next(r for r in result["assets"] if r["ticker"] == "NESN.SW")
        assert asset["needs_refresh"] is False

    def test_missing_cache_entry_produces_stale_sentinel(self):
        _clear(ASSET_TICKER)
        with _patch_trading_session(True):
            result = _mp.get_cached_pulse_from_db([ASSET_TICKER], refresh_rate=60)
        asset = next((r for r in result["assets"] if r["ticker"] == ASSET_TICKER), None)
        assert asset is not None
        assert asset["price"] == 0.0
        assert asset["is_stale"] is True

    def test_deduplication_same_ticker_twice(self):
        _seed_pulse(ASSET_TICKER)
        # Pass the same ticker twice — should appear only once in assets
        result = _mp.get_cached_pulse_from_db([ASSET_TICKER, ASSET_TICKER], refresh_rate=60)
        asset_tickers = [r["ticker"] for r in result["assets"]]
        assert asset_tickers.count(ASSET_TICKER) == 1

    def test_sentiment_score_merged_when_present(self):
        _seed_pulse(ASSET_TICKER)
        _seed_quant_signal(ASSET_TICKER, score=0.72)
        result = _mp.get_cached_pulse_from_db([ASSET_TICKER], refresh_rate=60)
        asset = next(r for r in result["assets"] if r["ticker"] == ASSET_TICKER)
        assert asset["sentiment_score"] == pytest.approx(0.72, abs=0.001)

    def test_sentiment_score_none_when_absent(self):
        _seed_pulse(ASSET_TICKER)
        result = _mp.get_cached_pulse_from_db([ASSET_TICKER], refresh_rate=60)
        asset = next(r for r in result["assets"] if r["ticker"] == ASSET_TICKER)
        assert asset["sentiment_score"] is None

    def test_ignored_ticker_excluded_from_assets(self):
        _seed_pulse(ASSET_TICKER)
        config_patch = {"IGNORED_TICKERS": [ASSET_TICKER], "UI_PREFERENCES": {}}
        with patch("markets.market_pulse.load_config", return_value=config_patch):
            result = _mp.get_cached_pulse_from_db([ASSET_TICKER], refresh_rate=60)
        asset_tickers = [r["ticker"] for r in result["assets"]]
        assert ASSET_TICKER not in asset_tickers

    def test_falls_back_to_stock_signals_when_cache_stuck(self):
        now = time.time()
        _seed_pulse(ASSET_TICKER, price=297.11, change_pct=35.0, last_updated=now - 7 * 86400)
        _seed_stock_signal(ASSET_TICKER, price=219.05, last_updated=time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(now)))
        with _patch_trading_session(False):
            result = _mp.get_cached_pulse_from_db([ASSET_TICKER], refresh_rate=60)
        asset = next(r for r in result["assets"] if r["ticker"] == ASSET_TICKER)
        assert asset["price"] == 219.05
        assert asset["change_pct"] is None

    def test_empty_ticker_list_returns_index_only(self):
        result = _mp.get_cached_pulse_from_db([], refresh_rate=60)
        assert "indexes" in result
        assert "assets" in result
        assert result["assets"] == []

    def test_none_ticker_list_handled_gracefully(self):
        result = _mp.get_cached_pulse_from_db(None, refresh_rate=60)
        assert "indexes" in result
        assert "assets" in result


# ── get_all_cached_pulse ──────────────────────────────────────────────────────

class TestGetAllCachedPulse:
    def teardown_method(self):
        _clear(ASSET_TICKER)

    def test_returns_dict_keyed_by_ticker(self):
        _seed_pulse(ASSET_TICKER)
        result = _mp.get_all_cached_pulse()
        assert isinstance(result, dict)
        assert ASSET_TICKER in result

    def test_is_stale_false_when_fresh(self):
        _seed_pulse(ASSET_TICKER, last_updated=time.time())
        config_patch = {"UI_PREFERENCES": {"REFRESH_RATE": 60}}
        with patch("markets.market_pulse.load_config", return_value=config_patch):
            result = _mp.get_all_cached_pulse()
        assert result[ASSET_TICKER]["is_stale"] is False

    def test_is_stale_true_when_old(self):
        _seed_pulse(ASSET_TICKER, last_updated=time.time() - 3600)
        config_patch = {"UI_PREFERENCES": {"REFRESH_RATE": 60}}
        with patch("markets.market_pulse.load_config", return_value=config_patch), \
             _patch_trading_session(True):
            result = _mp.get_all_cached_pulse()
        assert result[ASSET_TICKER]["is_stale"] is True

    def test_each_exchange_session_evaluated_once_for_all_rows(self):
        extra = ("_MPR_TEST_ASSET2", "_MPR_TEST_ASSET3")
        try:
            for t in (ASSET_TICKER, *extra):
                _seed_pulse(t, last_updated=time.time() - 3600)
            config_patch = {"UI_PREFERENCES": {"REFRESH_RATE": 60}}
            with patch("markets.market_pulse.load_config", return_value=config_patch), \
                 patch("markets.market_session_helpers.last_settled_session_close_utc", return_value=datetime.now(timezone.utc)), \
                 patch("markets.market_session_helpers.is_trading_session", return_value=True) as session:
                result = _mp.get_all_cached_pulse()
            assert all(result[t]["is_stale"] is True for t in (ASSET_TICKER, *extra))
            assert session.call_count == 1
        finally:
            _clear(*extra)

    def test_empty_db_returns_empty_dict(self):
        _clear(ASSET_TICKER)
        result = _mp.get_all_cached_pulse()
        assert ASSET_TICKER not in result

    def test_falls_back_to_stock_signals_when_cache_stuck(self):
        """Regression coverage: market_pulse_cache stuck on a week-old price after
        stock_signals refreshed must not surface the stuck price to the Portfolio/Watchlist
        page — see accounts_engine.current_price_map()'s identical gap-check."""
        now = time.time()
        _seed_pulse(ASSET_TICKER, price=297.11, change_pct=35.0, last_updated=now - 7 * 86400)
        _seed_stock_signal(ASSET_TICKER, price=219.05, last_updated=time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(now)))
        result = _mp.get_all_cached_pulse()
        assert result[ASSET_TICKER]["price"] == 219.05
        assert result[ASSET_TICKER]["change_pct"] is None
        assert result[ASSET_TICKER]["change_pts"] is None
        assert result[ASSET_TICKER]["used_fallback"] is True

    def test_price_as_of_is_the_time_of_the_price_returned(self):
        now = time.time()
        _seed_pulse(ASSET_TICKER, price=297.11, last_updated=now - 60)
        assert _mp.get_all_cached_pulse()[ASSET_TICKER]["price_as_of"] == now - 60
        stock_time = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(now))
        _seed_pulse(ASSET_TICKER, price=297.11, last_updated=now - 7 * 86400)
        _seed_stock_signal(ASSET_TICKER, price=219.05, last_updated=stock_time)
        assert _mp.get_all_cached_pulse()[ASSET_TICKER]["price_as_of"] == parse_utc_epoch(stock_time)

    def test_quote_time_and_market_state_come_from_the_cache_row(self):
        now = time.time()
        _seed_pulse(ASSET_TICKER, last_updated=now - 60, quote_time=now - 86400, market_state="POST")
        row = _mp.get_all_cached_pulse()[ASSET_TICKER]
        assert row["quote_time"] == now - 86400 and row["market_state"] == "POST"
        assert row["price_as_of"] == now - 60

    def test_quote_time_is_none_when_the_row_has_none(self):
        _seed_pulse(ASSET_TICKER, last_updated=time.time() - 60)
        row = _mp.get_all_cached_pulse()[ASSET_TICKER]
        assert row["quote_time"] is None and row["market_state"] is None

    def test_quote_time_is_none_when_the_stock_signals_fallback_price_is_used(self):
        now = time.time()
        _seed_pulse(ASSET_TICKER, price=297.11, last_updated=now - 7 * 86400, quote_time=now - 7 * 86400, market_state="CLOSED")
        _seed_stock_signal(ASSET_TICKER, price=219.05, last_updated=time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(now)))
        row = _mp.get_all_cached_pulse()[ASSET_TICKER]
        assert row["used_fallback"] is True and row["quote_time"] is None

    def test_a_scan_of_an_old_bar_keeps_the_newer_quote_on_every_reader(self):
        now = time.time()
        text = lambda epoch: time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(epoch))
        _seed_pulse(ASSET_TICKER, price=297.11, last_updated=now - 10 * 3600, quote_time=now - 10 * 3600)
        _seed_stock_signal(ASSET_TICKER, price=219.05, last_updated=text(now))
        assert _mp.get_all_cached_pulse()[ASSET_TICKER]["price"] == 219.05
        c = _conn()
        c.execute("UPDATE stock_signals SET price_time = ? WHERE ticker = ?", (text(now - 3 * 86400), ASSET_TICKER))
        c.commit()
        c.close()
        assert _mp.get_all_cached_pulse()[ASSET_TICKER]["price"] == 297.11
        assert current_price_map([ASSET_TICKER])[ASSET_TICKER][0] == 297.11

    def test_a_nightly_price_is_dated_by_its_own_time(self):
        now = int(time.time())
        text = lambda epoch: time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(epoch))
        _seed_pulse(ASSET_TICKER, price=297.11, last_updated=now - 9 * 86400, quote_time=now - 9 * 86400)
        _seed_stock_signal(ASSET_TICKER, price=219.05, last_updated=text(now))
        c = _conn()
        c.execute("UPDATE stock_signals SET price_time = ? WHERE ticker = ?", (text(now - 3 * 86400), ASSET_TICKER))
        c.commit()
        c.close()
        row = _mp.get_all_cached_pulse()[ASSET_TICKER]
        assert row["used_fallback"] is True and row["price_as_of"] == row["quote_time"] == now - 3 * 86400
        assert row["is_stale"] is True

    def test_day_change_of_an_earlier_session_is_dropped_and_the_price_stays(self):
        _seed_pulse(ASSET_TICKER, price=297.11, change_pts=2.0, change_pct=0.6, last_updated=time.time() - 9 * 86400)
        row = _mp.get_all_cached_pulse()[ASSET_TICKER]
        assert (row["price"], row["change_pts"], row["change_pct"]) == (297.11, None, None)
        _seed_pulse(ASSET_TICKER, price=297.11, change_pts=2.0, change_pct=0.6)
        assert _mp.get_all_cached_pulse()[ASSET_TICKER]["change_pct"] == 0.6

    def test_keeps_live_price_when_stock_signals_not_meaningfully_fresher(self):
        now = time.time()
        _seed_pulse(ASSET_TICKER, price=297.11, change_pct=0.6, last_updated=now - 60)
        _seed_stock_signal(ASSET_TICKER, price=219.05, last_updated=time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(now)))
        result = _mp.get_all_cached_pulse()
        assert result[ASSET_TICKER]["price"] == 297.11
        assert result[ASSET_TICKER]["change_pct"] == 0.6
        assert result[ASSET_TICKER]["used_fallback"] is False


# ── get_cached_change_pct ───────────────────────────────────────────────────────

class TestGetCachedChangePct:
    def teardown_method(self):
        _clear(ASSET_TICKER)

    def test_returns_cached_change_pct(self):
        _seed_pulse(ASSET_TICKER, change_pct=-9.0)
        assert _mp.get_cached_change_pct(ASSET_TICKER) == -9.0

    def test_unknown_ticker_returns_none(self):
        _clear(ASSET_TICKER)
        assert _mp.get_cached_change_pct(ASSET_TICKER) is None

    def test_survives_market_closed_state(self):
        """The core contract this function exists for: a value cached while a foreign exchange
        was open must still be readable after that exchange has since closed for the day."""
        _seed_pulse(ASSET_TICKER, change_pct=-9.0, last_updated=time.time() - 3600 * 12)
        assert _mp.get_cached_change_pct(ASSET_TICKER) == -9.0


# ── closed-market / needs_refresh behaviour ───────────────────────────────────

class TestClosedMarketStaleness:
    """When is_trading_session() is False, cached data should never go grey."""

    def teardown_method(self):
        _clear(ASSET_TICKER)

    def test_old_data_not_stale_when_market_closed(self):
        _seed_pulse(ASSET_TICKER, last_updated=time.time() - 3600)
        with _patch_trading_session(False):
            result = _mp.get_cached_pulse_from_db([ASSET_TICKER], refresh_rate=60)
        asset = next(r for r in result["assets"] if r["ticker"] == ASSET_TICKER)
        assert asset["is_stale"] is False

    def test_needs_refresh_false_when_market_closed(self):
        _seed_pulse(ASSET_TICKER, last_updated=time.time() - 3600)
        with _patch_trading_session(False):
            result = _mp.get_cached_pulse_from_db([ASSET_TICKER], refresh_rate=60)
        asset = next(r for r in result["assets"] if r["ticker"] == ASSET_TICKER)
        assert asset["needs_refresh"] is False

    def test_within_refresh_rate_not_stale_and_no_refresh(self):
        _seed_pulse(ASSET_TICKER, last_updated=time.time() - 30)
        with _patch_trading_session(True):
            result = _mp.get_cached_pulse_from_db([ASSET_TICKER], refresh_rate=60)
        asset = next(r for r in result["assets"] if r["ticker"] == ASSET_TICKER)
        assert asset["is_stale"] is False
        assert asset["needs_refresh"] is False

    def test_between_refresh_rate_and_display_floor_needs_refresh_but_not_stale(self):
        _seed_pulse(ASSET_TICKER, last_updated=time.time() - 130)  # 130s > 60s but < 300s floor
        # needs_refresh is gated by is_quote_settled() (per-ticker exchange), not
        # is_trading_session() — see TestNeedsRefreshPerTickerExchange. Both must be mocked so
        # this test is deterministic regardless of the real exchange's wall-clock open state.
        with _patch_trading_session(True), \
             patch("markets.market_session_helpers.is_quote_settled", return_value=True):
            result = _mp.get_cached_pulse_from_db([ASSET_TICKER], refresh_rate=60)
        asset = next(r for r in result["assets"] if r["ticker"] == ASSET_TICKER)
        assert asset["is_stale"] is False
        assert asset["needs_refresh"] is True

    def test_beyond_display_floor_is_stale(self):
        _seed_pulse(ASSET_TICKER, last_updated=time.time() - 301)  # beyond the 5-minute floor
        with _patch_trading_session(True), \
             patch("markets.market_session_helpers.is_quote_settled", return_value=True):
            result = _mp.get_cached_pulse_from_db([ASSET_TICKER], refresh_rate=60)
        asset = next(r for r in result["assets"] if r["ticker"] == ASSET_TICKER)
        assert asset["is_stale"] is True
        assert asset["needs_refresh"] is True

    def test_missing_ticker_always_needs_refresh_even_when_market_closed(self):
        """A ticker with no cache row must always be fetched; daily NAV data is available
        outside trading hours (e.g. mutual funds), so the missing check must be session-agnostic."""
        _clear(ASSET_TICKER)
        with _patch_trading_session(False):
            result = _mp.get_cached_pulse_from_db([ASSET_TICKER], refresh_rate=60)
        asset = next((r for r in result["assets"] if r["ticker"] == ASSET_TICKER), None)
        assert asset is not None
        assert asset["needs_refresh"] is True
        assert asset["is_stale"] is True

    def test_get_cached_pulse_from_db_evaluates_each_exchange_session_and_state_once(self):
        tickers = ["_MPR_TEST_ASSET", "_MPR_TEST_ASSET2", "_MPR_TEST_ASSET3"]
        try:
            for t in tickers:
                _seed_pulse(t, last_updated=time.time() - 3600)
            with patch("markets.market_pulse.load_config", return_value={"UI_PREFERENCES": {"MARKET_PULSE_DYNAMIC": False}}), \
                 patch("markets.market_session_helpers.is_trading_session", return_value=True) as session, \
                 patch("markets.market_session_helpers.last_settled_session_close_utc", return_value=datetime.now(timezone.utc)), \
                 patch("markets.market_session_helpers.is_quote_settled", return_value=True) as settled:
                result = _mp.get_cached_pulse_from_db(tickers, refresh_rate=60)
            assert [r["needs_refresh"] for r in result["assets"]] == [True, True, True]
            assert session.call_count == 1
            assert settled.call_count == 1
        finally:
            _clear(*tickers[1:])

    def test_get_all_cached_pulse_not_stale_when_market_closed(self):
        _seed_pulse(ASSET_TICKER, last_updated=time.time() - 3600)
        config_patch = {"UI_PREFERENCES": {"REFRESH_RATE": 60}}
        with patch("markets.market_pulse.load_config", return_value=config_patch), \
             _patch_trading_session(False):
            result = _mp.get_all_cached_pulse()
        assert result[ASSET_TICKER]["is_stale"] is False


# ── needs_refresh gated per-ticker exchange, not one global is_trading_session() ──────────────

class TestNeedsRefreshPerTickerExchange:
    """Regression coverage for the fix: get_cached_pulse_from_db() used to gate every row's
    needs_refresh on one global is_trading_session() (HOME_EXCHANGE heuristic), so an LSE row and
    an NYSE row always agreed on whether to refresh even when only one of their two exchanges was
    actually open/settled. It must now be resolved per ticker via its own exchange."""

    @pytest.fixture(autouse=True)
    def _pinned_clock(self):
        with _pin_session_clock():
            yield

    def teardown_method(self):
        _clear("^FTSE", "^GSPC")

    def test_lse_and_nyse_index_rows_gated_independently(self):
        _seed_pulse("^FTSE", last_updated=time.time() - 3600)
        _seed_pulse("^GSPC", last_updated=time.time() - 3600)

        def fake_settled(exchange, include_premarket=False):
            return exchange == "NYSE"

        # Static mode forced (see test_known_index_ticker_lands_in_indexes) so both index rows
        # are guaranteed present regardless of the real config's MARKET_PULSE_DYNAMIC setting.
        with patch("markets.market_session_helpers.is_quote_settled", side_effect=fake_settled), \
             patch("markets.market_pulse.load_config", return_value={"UI_PREFERENCES": {}}):
            result = _mp.get_cached_pulse_from_db([], refresh_rate=60)
        by_ticker = {r["ticker"]: r for r in result["indexes"]}
        assert by_ticker["^FTSE"]["needs_refresh"] is False
        assert by_ticker["^GSPC"]["needs_refresh"] is True

    def test_equity_asset_exchange_resolved_via_currency_when_not_in_registry(self):
        _clear(ASSET_TICKER)
        _seed_pulse(ASSET_TICKER, last_updated=time.time() - 3600)
        conn = _conn()
        conn.execute(
            "INSERT OR REPLACE INTO stock_signals (ticker, currency) VALUES (?, ?)",
            (ASSET_TICKER, "GBp"),
        )
        conn.commit()
        conn.close()

        def fake_settled(exchange, include_premarket=False):
            return exchange == "LSE"

        try:
            with patch("markets.market_session_helpers.is_quote_settled", side_effect=fake_settled):
                result = _mp.get_cached_pulse_from_db([ASSET_TICKER], refresh_rate=60)
            asset = next(r for r in result["assets"] if r["ticker"] == ASSET_TICKER)
            assert asset["needs_refresh"] is True
        finally:
            conn = _conn()
            conn.execute("DELETE FROM stock_signals WHERE ticker = ?", (ASSET_TICKER,))
            conn.commit()
            conn.close()
            _clear(ASSET_TICKER)


# ── resolve_ticker_exchange / is_ticker_quote_settled (shared per-ticker helper) ──────────────

class TestResolveTickerExchange:
    def test_registry_ticker_uses_registry_exchange_not_currency_fallback(self):
        assert _ms.resolve_ticker_exchange("^FTSE", currency="USD") == "LSE"

    def test_future_ticker_shares_its_spot_rows_exchange(self):
        assert _ms.resolve_ticker_exchange("ES=F") == "NYSE"

    def test_unknown_ticker_falls_back_to_currency_resolution(self):
        assert _ms.resolve_ticker_exchange("_NOT_A_REGISTRY_TICKER", currency="EUR") == "XETRA"

    def test_precomputed_map_is_used_when_given(self):
        prebuilt = {"^FTSE": "XETRA"}
        assert _ms.resolve_ticker_exchange("^FTSE", registry_exchange_map=prebuilt) == "XETRA"

    def test_suffix_only_still_prefers_the_registry_exchange(self):
        assert _ms.resolve_ticker_exchange("^N225", suffix_only=True) == "TSE"

    def test_suffix_only_fallback_never_uses_the_home_exchange(self):
        with patch("time_engine._load_config", return_value={"HOME_EXCHANGE": "LSE"}):
            assert _ms.resolve_ticker_exchange("_PLAIN_TICKER", suffix_only=True) == "NYSE"
            assert _ms.resolve_ticker_exchange("_PLAIN_TICKER") == "NYSE"
            assert _ms.resolve_ticker_exchange("_PLAIN_TICKER", currency="HKD") == "NYSE"
            assert _ms.resolve_ticker_exchange("_PLAIN_TICKER", currency="GBp") == "LSE"
        assert _ms.resolve_ticker_exchange("_X.L", suffix_only=True) == "LSE"


class TestCachedRegistryExchangeMap:
    def setup_method(self):
        _ms.reset_registry_exchange_cache()

    def teardown_method(self):
        _ms.reset_registry_exchange_cache()

    def test_built_once_until_reset(self):
        with patch("markets.market_session_helpers.build_registry_exchange_map", return_value={"^FTSE": "LSE"}) as build:
            assert _ms.cached_registry_exchange_map() == {"^FTSE": "LSE"}
            assert _ms.cached_registry_exchange_map() == {"^FTSE": "LSE"}
            assert build.call_count == 1
            _ms.reset_registry_exchange_cache()
            _ms.cached_registry_exchange_map()
            assert build.call_count == 2

    def test_empty_map_is_not_cached(self):
        with patch("markets.market_session_helpers.build_registry_exchange_map", side_effect=[{}, {"^FTSE": "LSE"}]) as build:
            assert _ms.cached_registry_exchange_map() == {}
            assert _ms.cached_registry_exchange_map() == {"^FTSE": "LSE"}
            assert build.call_count == 2

    def test_reload_ticker_registry_resets_the_cache(self):
        from markets import market_pulse

        with patch("markets.market_session_helpers.build_registry_exchange_map", return_value={"^FTSE": "LSE"}) as build:
            _ms.cached_registry_exchange_map()
            market_pulse.reload_ticker_registry()
            _ms.cached_registry_exchange_map()
        assert build.call_count == 2


class TestIsTickerQuoteSettled:
    def test_delegates_to_is_quote_settled_for_resolved_exchange(self):
        with patch("markets.market_session_helpers.is_quote_settled", return_value=False) as mock_settled, \
             patch("markets.market_session_helpers.get_exchange_session_state", return_value="open"):
            assert _ms.is_ticker_quote_settled("^FTSE") is False
        mock_settled.assert_called_once_with("LSE", include_premarket=False)

    def test_active_premarket_session_counts_as_settled_for_ordinary_ticker(self):
        """Regression (2026-07-17): an ordinary (non-future) ticker whose exchange is genuinely
        in pre-market or after-hours must also count as settled, so the extended-hours display
        actually refreshes rather than staying frozen on the last regular-session cache row."""
        with patch("markets.market_session_helpers.is_quote_settled", return_value=False), \
             patch("markets.market_session_helpers.get_exchange_session_state", return_value="pre"):
            assert _ms.is_ticker_quote_settled("AAPL") is True

    def test_active_afterhours_session_counts_as_settled_for_ordinary_ticker(self):
        with patch("markets.market_session_helpers.is_quote_settled", return_value=False), \
             patch("markets.market_session_helpers.get_exchange_session_state", return_value="post"):
            assert _ms.is_ticker_quote_settled("AAPL") is True

    def test_closed_session_does_not_count_as_settled(self):
        with patch("markets.market_session_helpers.is_quote_settled", return_value=False), \
             patch("markets.market_session_helpers.get_exchange_session_state", return_value="closed"):
            assert _ms.is_ticker_quote_settled("AAPL") is False

    def test_future_ticker_honors_premarket_unlike_its_spot_row(self):
        # ES=F shares ^GSPC's NYSE exchange (see TestResolveTickerExchange above), but must
        # gate on include_premarket=True — futures trade near-continuously and are shown
        # specifically during the spot exchange's pre-market window, so gating the future's
        # refresh on the spot's *regular* session settling would mean it can never refresh
        # while it's actually the tile being displayed (found 2026-07-13).
        with patch("markets.market_session_helpers.is_quote_settled", return_value=True) as mock_settled:
            assert _ms.is_ticker_quote_settled("ES=F") is True
        mock_settled.assert_called_once_with("NYSE", include_premarket=True)

    def test_memo_reads_exchange_state_once_per_exchange_and_premarket_mode(self):
        memo = {}
        exchanges = {"AAPL": "NYSE", "MSFT": "NYSE", "NVDA": "NYSE"}
        with patch("markets.market_session_helpers.is_quote_settled", return_value=False) as mock_settled, \
             patch("markets.market_session_helpers.get_exchange_session_state", return_value="closed") as mock_state:
            results = [
                _ms.is_ticker_quote_settled(t, registry_exchange_map=exchanges, registry_future_tickers=set(), exchange_state_memo=memo)
                for t in exchanges
            ]
        assert results == [False, False, False]
        mock_settled.assert_called_once_with("NYSE", include_premarket=False)
        mock_state.assert_called_once_with("NYSE")
        assert memo == {("NYSE", False): False}

    def test_memo_separates_future_ticker_from_its_spot_exchange(self):
        memo = {}
        with patch("markets.market_session_helpers.is_quote_settled", side_effect=lambda ex, include_premarket=False: include_premarket), \
             patch("markets.market_session_helpers.get_exchange_session_state", return_value="closed"):
            assert _ms.is_ticker_quote_settled("^GSPC", exchange_state_memo=memo) is False
            assert _ms.is_ticker_quote_settled("ES=F", exchange_state_memo=memo) is True
            assert _ms.is_ticker_quote_settled("^GSPC", exchange_state_memo=memo) is False
        assert memo == {("NYSE", False): False, ("NYSE", True): True}

    def test_without_memo_every_call_reads_the_state(self):
        with patch("markets.market_session_helpers.is_quote_settled", return_value=False) as mock_settled, \
             patch("markets.market_session_helpers.get_exchange_session_state", return_value="closed"):
            _ms.is_ticker_quote_settled("AAPL")
            _ms.is_ticker_quote_settled("MSFT")
        assert mock_settled.call_count == 2

    def test_registry_future_tickers_can_be_precomputed(self):
        prebuilt_exchanges = {"ES=F": "NYSE"}
        prebuilt_futures = set()
        with patch("markets.market_session_helpers.is_quote_settled", return_value=True) as mock_settled:
            _ms.is_ticker_quote_settled(
                "ES=F", registry_exchange_map=prebuilt_exchanges, registry_future_tickers=prebuilt_futures,
            )
        mock_settled.assert_called_once_with("NYSE", include_premarket=False)

    def test_close_capture_true_when_cached_row_predates_last_close(self):
        last_close = datetime.now(timezone.utc) - timedelta(hours=2)
        with patch("markets.market_session_helpers.is_quote_settled", return_value=False), \
             patch("markets.market_session_helpers.get_exchange_session_state", return_value="closed"), \
             patch("markets.market_session_helpers.is_trading_session", return_value=False), \
             patch("markets.market_session_helpers.last_settled_session_close_utc", return_value=last_close):
            assert _ms.is_ticker_quote_settled("NESN.SW", cached_epoch=last_close.timestamp() - 600) is True

    def test_close_capture_false_when_cached_row_postdates_last_close(self):
        last_close = datetime.now(timezone.utc) - timedelta(hours=2)
        with patch("markets.market_session_helpers.is_quote_settled", return_value=False), \
             patch("markets.market_session_helpers.get_exchange_session_state", return_value="closed"), \
             patch("markets.market_session_helpers.is_trading_session", return_value=False), \
             patch("markets.market_session_helpers.last_settled_session_close_utc", return_value=last_close):
            assert _ms.is_ticker_quote_settled("NESN.SW", cached_epoch=last_close.timestamp() + 600) is False

    def test_close_capture_off_without_cached_epoch(self):
        last_close = datetime.now(timezone.utc) - timedelta(hours=2)
        with patch("markets.market_session_helpers.is_quote_settled", return_value=False), \
             patch("markets.market_session_helpers.get_exchange_session_state", return_value="closed"), \
             patch("markets.market_session_helpers.last_settled_session_close_utc", return_value=last_close) as mock_close:
            assert _ms.is_ticker_quote_settled("NESN.SW") is False
        mock_close.assert_not_called()

    def test_settled_exchange_is_true_regardless_of_cached_epoch(self):
        last_close = datetime.now(timezone.utc) - timedelta(hours=2)
        with patch("markets.market_session_helpers.is_quote_settled", return_value=True), \
             patch("markets.market_session_helpers.is_trading_session", return_value=True), \
             patch("markets.market_session_helpers.last_settled_session_close_utc", return_value=last_close):
            assert _ms.is_ticker_quote_settled("NESN.SW", cached_epoch=last_close.timestamp() + 600) is True

    def test_session_memo_looks_up_last_close_once_per_exchange(self):
        last_close = datetime.now(timezone.utc) - timedelta(hours=2)
        exchanges = {"NESN.SW": "SIX", "ROG.SW": "SIX"}
        session_memo = {}
        with patch("markets.market_session_helpers.is_quote_settled", return_value=False), \
             patch("markets.market_session_helpers.get_exchange_session_state", return_value="closed"), \
             patch("markets.market_session_helpers.is_trading_session", return_value=False), \
             patch("markets.market_session_helpers.last_settled_session_close_utc", return_value=last_close) as mock_close:
            results = [
                _ms.is_ticker_quote_settled(
                    t, registry_exchange_map=exchanges, registry_future_tickers=set(),
                    cached_epoch=last_close.timestamp() - 600, session_memo=session_memo,
                )
                for t in exchanges
            ]
        assert results == [True, True]
        mock_close.assert_called_once_with("SIX")


class TestIsTickerQuoteSettledForReportedSessions:
    """FX, futures and rates are judged by the window Yahoo reports for them (instrument_sessions), not by an exchange resolved from HOME_EXCHANGE or the registry currency."""

    @pytest.fixture(autouse=True)
    def _sessions(self):
        _ms._instrument_sessions.clear()
        yield
        _ms._instrument_sessions.clear()

    @staticmethod
    def _at(hour, minute=0, day=9):
        from datetime import datetime, timezone

        class _Fake(datetime):
            @classmethod
            def now(cls, tz=None):
                moment = datetime(2026, 10, day, hour, minute, tzinfo=timezone.utc)
                return moment.astimezone(tz) if tz else moment

        return patch("time_engine.datetime", _Fake)

    @staticmethod
    def _store(ticker, tz, end):
        _ms._instrument_sessions[ticker] = {"tz": tz, "regular_end": end, "updated_at": time.time()}

    def test_fx_is_settled_while_every_exchange_is_closed(self):
        self._store("GBPUSD=X", "Europe/London", "23:59")
        with self._at(21, 33), \
             patch("markets.market_session_helpers.is_quote_settled", return_value=False) as exchange_gate, \
             patch("markets.market_session_helpers.get_exchange_session_state", return_value="closed"):
            assert _ms.is_ticker_quote_settled("GBPUSD=X") is True
        exchange_gate.assert_not_called()

    def test_rate_is_settled_only_inside_the_reported_window(self):
        self._store("^TNX", "America/Chicago", "14:00")
        with patch("markets.market_session_helpers.is_quote_settled", return_value=True):
            with self._at(18, 30):
                assert _ms.is_ticker_quote_settled("^TNX") is True
            with self._at(19, 30):
                assert _ms.is_ticker_quote_settled("^TNX") is False

    @pytest.mark.parametrize("ticker,tz,end", [
        ("^TNX", "America/Chicago", "14:00"),
        ("^TYX", "America/Chicago", "14:00"),
        ("GBPUSD=X", "Europe/London", "23:59"),
        ("GC=F", "America/New_York", "23:59"),
        ("ES=F", "America/New_York", "23:59"),
    ])
    def test_reported_session_ticker_is_settled_on_a_saturday_by_decision(self, ticker, tz, end):
        """Accepted 2026-10-16: the stored window carries no weekday or holiday, so Saturday 10:00 UTC still counts as settled."""
        self._store(ticker, tz, end)
        with self._at(10, day=10), \
             patch("markets.market_session_helpers.is_quote_settled", return_value=False) as exchange_gate, \
             patch("markets.market_session_helpers.get_exchange_session_state", return_value="closed"):
            assert _ms.is_ticker_quote_settled(ticker) is True
        exchange_gate.assert_not_called()

    def test_index_future_ignores_the_spot_exchange_once_its_session_is_known(self):
        self._store("ES=F", "America/New_York", "23:59")
        with self._at(1, 0), \
             patch("markets.market_session_helpers.is_quote_settled", return_value=False) as exchange_gate, \
             patch("markets.market_session_helpers.get_exchange_session_state", return_value="closed"):
            assert _ms.is_ticker_quote_settled("ES=F") is True
        exchange_gate.assert_not_called()

    def test_unknown_session_keeps_the_exchange_judgement(self):
        with patch("markets.market_session_helpers.is_quote_settled", return_value=False) as exchange_gate, \
             patch("markets.market_session_helpers.get_exchange_session_state", return_value="closed"):
            assert _ms.is_ticker_quote_settled("GC=F") is False
        exchange_gate.assert_called_once()

    def test_gilt_follows_its_registry_exchange_not_home_exchange(self):
        """UK10YG is registered on LSE, so a HOME_EXCHANGE of NYSE must not move its refresh hours; Yahoo's POST/POSTPOST on ^FTSE keeps it refreshing in the evening (accepted 2026-10-16), CLOSED/PRE freeze it."""
        _ms.reset_registry_exchange_cache()
        with patch("time_engine._load_config", return_value={"HOME_EXCHANGE": "NYSE"}), \
             patch("markets.market_session_helpers.is_quote_settled", return_value=False) as exchange_gate:
            with patch("markets.market_session_helpers.get_exchange_session_state", return_value="post"):
                assert _ms.is_ticker_quote_settled("UK10YG") is True
            with patch("markets.market_session_helpers.get_exchange_session_state", return_value="closed"):
                assert _ms.is_ticker_quote_settled("UK10YG") is False
        assert [call.args for call in exchange_gate.call_args_list] == [("LSE",), ("LSE",)]

    def test_registry_exchange_wins_over_a_stored_session(self):
        self._store("^FTSE", "Asia/Tokyo", "23:59")
        with patch("markets.market_session_helpers.is_quote_settled", return_value=False) as exchange_gate, \
             patch("markets.market_session_helpers.get_exchange_session_state", return_value="closed"):
            assert _ms.is_ticker_quote_settled("^FTSE") is False
        exchange_gate.assert_called_once_with("LSE", include_premarket=False)


class TestBuildRegistryFutureTickers:
    def test_returns_every_future_ticker_in_registry(self):
        future_tickers = _ms.build_registry_future_tickers()
        assert "ES=F" in future_tickers

    def test_spot_ticker_itself_is_not_included(self):
        assert "^GSPC" not in _ms.build_registry_future_tickers()


# ── registry_tickers_needing_refresh ──────────────────────────────────────────

class TestRegistryTickersNeedingRefresh:
    """Sibling of tickers_needing_refresh() used to warm market_ticker_registry rows (Markets
    page / GET /api/system/market-status) — unlike the bare age-only check, an already-cached
    ticker must also be gated on is_ticker_quote_settled() for its own exchange."""

    @pytest.fixture(autouse=True)
    def _pinned_clock(self):
        with _pin_session_clock():
            yield

    def teardown_method(self):
        _clear("^FTSE", "^GSPC", "^KS200")

    def test_empty_input_returns_empty(self):
        assert _mp.registry_tickers_needing_refresh([]) == []

    def test_missing_row_always_included_regardless_of_settlement(self):
        with patch("markets.market_session_helpers.is_quote_settled", return_value=False):
            assert _mp.registry_tickers_needing_refresh(["^KS200"]) == ["^KS200"]

    def test_fresh_row_not_flagged_even_when_settled(self):
        _seed_pulse("^FTSE", last_updated=time.time())
        with patch("markets.market_session_helpers.is_quote_settled", return_value=True):
            assert _mp.registry_tickers_needing_refresh(["^FTSE"]) == []

    def test_stale_row_excluded_when_its_exchange_not_settled(self):
        _seed_pulse("^FTSE", last_updated=time.time() - 3600)
        with patch("markets.market_session_helpers.is_quote_settled", return_value=False):
            assert _mp.registry_tickers_needing_refresh(["^FTSE"]) == []

    def test_stale_row_included_when_its_exchange_settled(self):
        _seed_pulse("^FTSE", last_updated=time.time() - 3600)
        with patch("markets.market_session_helpers.is_quote_settled", return_value=True):
            assert _mp.registry_tickers_needing_refresh(["^FTSE"]) == ["^FTSE"]

    def test_two_rows_gated_independently_by_own_exchange(self):
        _seed_pulse("^FTSE", last_updated=time.time() - 3600)
        _seed_pulse("^GSPC", last_updated=time.time() - 3600)

        def fake_settled(exchange, include_premarket=False):
            return exchange == "NYSE"

        with patch("markets.market_session_helpers.is_quote_settled", side_effect=fake_settled):
            assert _mp.registry_tickers_needing_refresh(["^FTSE", "^GSPC"]) == ["^GSPC"]

    def test_settlement_evaluated_once_per_exchange_for_many_stale_rows(self):
        shared = ("_MPR_REG_A", "_MPR_REG_B", "_MPR_REG_C")
        try:
            for t in shared:
                _seed_pulse(t, last_updated=time.time() - 3600)
            with patch("markets.market_pulse.build_registry_exchange_map", return_value={t: "LSE" for t in shared}), \
                 patch("markets.market_session_helpers.is_quote_settled", return_value=True) as mock_settled:
                stale = _mp.registry_tickers_needing_refresh(list(shared))
            assert stale == list(shared)
            mock_settled.assert_called_once_with("LSE", include_premarket=False)
        finally:
            _clear(*shared)

    def test_closed_exchange_row_predating_last_close_is_included_once(self):
        last_close = datetime.now(timezone.utc) - timedelta(hours=2)
        _seed_pulse("^FTSE", last_updated=last_close.timestamp() - 3600)
        _seed_pulse("^GSPC", last_updated=last_close.timestamp() + 3600)
        with patch("markets.market_session_helpers.is_quote_settled", return_value=False), \
             patch("markets.market_session_helpers.get_exchange_session_state", return_value="closed"), \
             patch("markets.market_session_helpers.is_trading_session", return_value=False), \
             patch("markets.market_session_helpers.last_settled_session_close_utc", return_value=last_close):
            assert _mp.registry_tickers_needing_refresh(["^FTSE", "^GSPC"], max_age_seconds=60) == ["^FTSE"]


# ── is_price_fresh (shared helper) ────────────────────────────────────────────

class TestIsPriceFresh:
    def test_no_data_is_never_fresh(self):
        with patch("markets.market_pulse.is_trading_session", return_value=False):
            assert _mp.is_price_fresh(0, 0.0, 60) is False

    def test_fresh_when_market_closed_regardless_of_age(self):
        with patch("markets.market_pulse.is_trading_session", return_value=False):
            assert _mp.is_price_fresh(time.time() - 3600, 100.0, 60) is True

    def test_market_open_argument_replaces_the_session_lookup(self):
        with patch("markets.market_pulse.is_trading_session", side_effect=AssertionError("must not be called")):
            assert _mp.is_price_fresh(time.time() - 3600, 100.0, 60, market_open=False) is True
            assert _mp.is_price_fresh(time.time() - 3600, 100.0, 60, market_open=True) is False
            assert _mp.is_price_fresh(time.time() - 30, 100.0, 60, market_open=True) is True

    def test_open_floor_seconds_widens_the_open_session_window_and_the_default_is_300(self):
        aged = time.time() - 450
        assert _mp.is_price_fresh(aged, 100.0, 60, market_open=True) is False
        assert _mp.is_price_fresh(aged, 100.0, 60, market_open=True, open_floor_seconds=600) is True
        assert _mp.is_price_fresh(time.time() - 650, 100.0, 60, market_open=True, open_floor_seconds=600) is False
        assert _mp.is_price_fresh(time.time() - 250, 100.0, 60, market_open=True) is True

    def test_open_floor_seconds_never_changes_a_closed_session_judgement(self):
        assert _mp.is_price_fresh(time.time() - 3600, 100.0, 60, market_open=False, open_floor_seconds=1) is True

    def test_fresh_when_market_open_and_within_window(self):
        with patch("markets.market_pulse.is_trading_session", return_value=True):
            assert _mp.is_price_fresh(time.time() - 30, 100.0, 60) is True

    def test_fresh_within_the_5_minute_floor_even_beyond_2x_refresh_rate(self):
        """Regression test: a 130s-old price at refresh_rate=60 (2x = 120s) must still count
        as fresh — the display floor is 5 minutes, comfortably wider than the ~10-minute
        background scan cadence, to avoid flashing stale/fresh every poll cycle."""
        with patch("markets.market_pulse.is_trading_session", return_value=True):
            assert _mp.is_price_fresh(time.time() - 130, 100.0, 60) is True

    def test_stale_when_market_open_and_beyond_5_minute_floor(self):
        with patch("markets.market_pulse.is_trading_session", return_value=True):
            assert _mp.is_price_fresh(time.time() - 301, 100.0, 60) is False

    def test_stale_when_market_open_and_beyond_2x_refresh_rate_larger_than_floor(self):
        """When 2x refresh_rate exceeds the 5-minute floor (a large configured refresh_rate),
        the larger of the two still governs."""
        with patch("markets.market_pulse.is_trading_session", return_value=True):
            assert _mp.is_price_fresh(time.time() - 700, 100.0, 400) is True
            assert _mp.is_price_fresh(time.time() - 900, 100.0, 400) is False


# ── is_exchange_open ──────────────────────────────────────────────────────────

def _set_market_state(ticker: str, state: str | None, stored_at: float | None = ...):
    """stored_at defaults to now (a fresh state); None leaves the state without a timestamp."""
    stamp = time.time() if stored_at is ... else stored_at
    c = _conn()
    c.execute(
        "INSERT INTO market_pulse_cache (ticker, name, price, change_pts, change_pct, "
        "is_positive, last_updated, market_state, market_state_updated_at) VALUES (?, ?, 0, 0, 0, 1, 0, ?, ?) "
        "ON CONFLICT(ticker) DO UPDATE SET market_state = excluded.market_state, "
        "market_state_updated_at = excluded.market_state_updated_at",
        (ticker, f"Name_{ticker}", state, stamp),
    )
    c.commit()
    c.close()


class TestStaleMarketState:
    """A cached marketState stored before the exchange's latest open or close is ignored for the calendar."""

    @pytest.fixture(autouse=True)
    def _no_holiday_boundaries(self):
        now = datetime.now(timezone.utc)
        with patch("markets.market_session_helpers.is_exchange_holiday", return_value=False), \
             patch("markets.market_session_helpers.last_session_open_utc", return_value=now - timedelta(hours=2)), \
             patch("markets.market_session_helpers.session_neighbours", return_value={"last_session": None}):
            yield
        _clear("^GSPC")

    def test_state_stored_after_the_boundary_is_kept(self):
        _set_market_state("^GSPC", "PRE", stored_at=time.time() - 3600)
        with patch("markets.market_session_helpers.is_trading_session", return_value=True):
            assert _ms.get_exchange_session_state("NYSE") == "pre"
            assert _ms.is_exchange_open("NYSE", include_premarket=True) is True
            assert _ms.is_exchange_open("NYSE") is False

    def test_state_stored_before_the_open_uses_the_calendar(self):
        _set_market_state("^GSPC", "PRE", stored_at=time.time() - 3 * 3600)
        with patch("markets.market_session_helpers.is_trading_session", return_value=True):
            assert _ms.get_exchange_session_state("NYSE") == "open"
            assert _ms.is_exchange_open("NYSE") is True

    def test_state_stored_before_the_last_close_uses_the_calendar(self):
        _set_market_state("^GSPC", "REGULAR", stored_at=time.time() - 3 * 3600)
        closed_at = datetime.now(timezone.utc) - timedelta(hours=1)
        with patch("markets.market_session_helpers.session_neighbours", return_value={"last_session": "d"}), \
             patch("markets.market_session_helpers.session_close_utc", return_value=closed_at), \
             patch("markets.market_session_helpers.is_trading_session", return_value=False):
            assert _ms.is_exchange_open("NYSE") is False
            assert _ms.get_exchange_session_state("NYSE") == "closed"

    def test_state_without_a_timestamp_uses_the_calendar(self):
        _set_market_state("^GSPC", "PRE", stored_at=None)
        with patch("markets.market_session_helpers.is_trading_session", return_value=True):
            assert _ms.get_exchange_session_state("NYSE") == "open"
            assert _ms.is_exchange_open("NYSE") is True


class TestIsExchangeOpen:
    @pytest.fixture(autouse=True)
    def _not_a_real_holiday(self):
        # These tests exercise the cached-market-state/heuristic logic, not the holiday veto
        # itself (that's covered by the dedicated exchange-calendar tests below, which patch
        # this explicitly) — without this default, every test here would only pass when the
        # suite happens to run on a genuine NYSE/LSE trading day.
        with patch("markets.market_session_helpers.is_exchange_holiday", return_value=False):
            yield

    def teardown_method(self):
        _clear("^GSPC", "^FTSE")

    def test_regular_state_is_open(self):
        _set_market_state("^GSPC", "REGULAR")
        assert _ms.is_exchange_open("NYSE") is True

    def test_closed_state_is_not_open(self):
        _set_market_state("^GSPC", "CLOSED")
        assert _ms.is_exchange_open("NYSE") is False

    def test_holiday_regression_ignores_naive_weekday_hours_heuristic(self):
        """The exact bug this feature fixes: a normal Friday during NYSE hours (the naive
        heuristic would say open) but Yahoo's live marketState says the exchange is actually
        closed for a holiday — is_exchange_open must trust the live state, not the calendar."""
        _set_market_state("^GSPC", "CLOSED")
        with patch("markets.market_session_helpers.is_trading_session", return_value=True):
            assert _ms.is_exchange_open("NYSE") is False

    def test_exchange_calendar_veto_overrides_live_regular_state(self):
        """New canonical-holiday-source behaviour: even if Yahoo's cached marketState is stale
        or wrong and still says REGULAR, a real exchange_calendars holiday must still veto it."""
        _set_market_state("^GSPC", "REGULAR")
        with patch("markets.market_session_helpers.is_exchange_holiday", return_value=True):
            assert _ms.is_exchange_open("NYSE") is False

    def test_no_veto_on_ordinary_day_still_reads_live_state(self):
        _set_market_state("^GSPC", "REGULAR")
        with patch("markets.market_session_helpers.is_exchange_holiday", return_value=False):
            assert _ms.is_exchange_open("NYSE") is True

    def test_postpost_state_is_not_open(self):
        _set_market_state("^FTSE", "POSTPOST")
        assert _ms.is_exchange_open("LSE") is False

    def test_falls_back_to_heuristic_when_no_cached_row(self):
        with patch("markets.market_session_helpers.is_trading_session", return_value=True) as mock_ts:
            assert _ms.is_exchange_open("NYSE") is True
            mock_ts.assert_called_once_with("NYSE", include_premarket=False)

    def test_falls_back_to_heuristic_when_cached_market_state_is_null(self):
        _set_market_state("^GSPC", None)
        with patch("markets.market_session_helpers.is_trading_session", return_value=False) as mock_ts:
            assert _ms.is_exchange_open("NYSE") is False
            mock_ts.assert_called_once_with("NYSE", include_premarket=False)

    def test_untracked_exchange_uses_heuristic_directly(self):
        with patch("markets.market_session_helpers.is_trading_session", return_value=True) as mock_ts:
            assert _ms.is_exchange_open("XETRA") is True
            mock_ts.assert_called_once_with("XETRA", include_premarket=False)

    def test_pre_state_not_open_by_default(self):
        _set_market_state("^GSPC", "PRE")
        assert _ms.is_exchange_open("NYSE") is False

    def test_pre_state_is_open_with_include_premarket(self):
        _set_market_state("^GSPC", "PRE")
        assert _ms.is_exchange_open("NYSE", include_premarket=True) is True

    def test_prepre_overnight_state_is_not_open_with_include_premarket(self):
        _set_market_state("^GSPC", "PREPRE")
        assert _ms.is_exchange_open("NYSE", include_premarket=True) is False

    def test_regular_state_still_open_with_include_premarket(self):
        _set_market_state("^GSPC", "REGULAR")
        assert _ms.is_exchange_open("NYSE", include_premarket=True) is True

    def test_closed_state_still_closed_with_include_premarket(self):
        _set_market_state("^GSPC", "CLOSED")
        assert _ms.is_exchange_open("NYSE", include_premarket=True) is False

    def test_include_premarket_does_not_propagate_for_exchange_without_premarket_window(self):
        # XETRA has no "premarket_open" in exchange_hours.json (only NYSE does), so even the
        # no-cached-row heuristic fallback must not be asked to honor premarket.
        with patch("markets.market_session_helpers.is_trading_session", return_value=True) as mock_ts:
            assert _ms.is_exchange_open("XETRA", include_premarket=True) is True
            mock_ts.assert_called_once_with("XETRA", include_premarket=False)

    def test_include_premarket_propagates_to_heuristic_fallback_for_nyse(self):
        with patch("markets.market_session_helpers.is_trading_session", return_value=True) as mock_ts:
            assert _ms.is_exchange_open("NYSE", include_premarket=True) is True
            mock_ts.assert_called_once_with("NYSE", include_premarket=True)

    def test_pre_state_not_honored_for_exchange_without_premarket_window(self):
        # The Markets page bug this fixes: Yahoo returns "PRE" for HKEX/TSE/etc. for the whole
        # gap since the previous close (no genuine extended-hours session modeled for them), so
        # a stale/lingering "PRE" state must not read as open even with include_premarket=True.
        _set_market_state("^HSI", "PRE")
        assert _ms.is_exchange_open("HKEX", include_premarket=True) is False
        _clear("^HSI")


# ── get_exchange_session_state ──────────────────────────────────────────────────

class TestGetExchangeSessionState:
    @pytest.fixture(autouse=True)
    def _not_a_real_holiday(self):
        # Same reasoning as TestIsExchangeOpen — isolate these tests from whatever real
        # calendar day the suite happens to run on; the holiday veto itself is covered by
        # test_exchange_calendar_veto_overrides_live_regular_state below.
        with patch("markets.market_session_helpers.is_exchange_holiday", return_value=False):
            yield

    def teardown_method(self):
        _clear("^GSPC", "^FTSE", "^HSI")

    def test_regular_state_is_open(self):
        _set_market_state("^GSPC", "REGULAR")
        assert _ms.get_exchange_session_state("NYSE") == "open"

    def test_pre_state_is_pre_for_nyse(self):
        _set_market_state("^GSPC", "PRE")
        assert _ms.get_exchange_session_state("NYSE") == "pre"

    def test_prepre_overnight_state_is_closed_for_nyse(self):
        _set_market_state("^GSPC", "PREPRE")
        assert _ms.get_exchange_session_state("NYSE") == "closed"

    def test_pre_state_is_closed_for_exchange_without_premarket_window(self):
        # Same reasoning as is_exchange_open(): Yahoo's "PRE" spans the whole gap since
        # previous close for exchanges with no genuine extended-hours session (only NYSE
        # has one modeled), so it must not read as "pre" there.
        _set_market_state("^HSI", "PRE")
        assert _ms.get_exchange_session_state("HKEX") == "closed"

    def test_post_state_is_post(self):
        _set_market_state("^GSPC", "POST")
        assert _ms.get_exchange_session_state("NYSE") == "post"

    def test_postpost_state_is_post(self):
        _set_market_state("^FTSE", "POSTPOST")
        assert _ms.get_exchange_session_state("LSE") == "post"

    def test_postpost_overnight_state_is_closed_for_nyse(self):
        _set_market_state("^GSPC", "POSTPOST")
        assert _ms.get_exchange_session_state("NYSE") == "closed"

    def test_closed_state_is_closed(self):
        _set_market_state("^GSPC", "CLOSED")
        assert _ms.get_exchange_session_state("NYSE") == "closed"

    def test_falls_back_to_heuristic_when_no_cached_row(self):
        with patch("markets.market_session_helpers.is_trading_session", return_value=True):
            assert _ms.get_exchange_session_state("NYSE") == "open"

    def test_falls_back_to_pre_heuristic_when_cached_market_state_is_null(self):
        _set_market_state("^GSPC", None)
        with patch("markets.market_session_helpers.is_trading_session", side_effect=lambda ex, include_premarket=False: include_premarket):
            assert _ms.get_exchange_session_state("NYSE") == "pre"

    def test_untracked_exchange_uses_heuristic_directly(self):
        with patch("markets.market_session_helpers.is_trading_session", return_value=True):
            assert _ms.get_exchange_session_state("XETRA") == "open"

    def test_exchange_calendar_veto_overrides_live_regular_state(self):
        _set_market_state("^GSPC", "REGULAR")
        with patch("markets.market_session_helpers.is_exchange_holiday", return_value=True):
            assert _ms.get_exchange_session_state("NYSE") == "closed"


# ── is_quote_settled ───────────────────────────────────────────────────────────

class TestIsQuoteSettled:
    """Regression coverage for the bug this fixes: the instant LSE opens, Yahoo's free
    quote feed is still ~15-20 minutes behind, so any engine treating is_exchange_open()
    alone as 'safe to act on this quote' pulls a not-yet-representative price."""

    def test_closed_exchange_is_not_settled(self):
        with patch("markets.market_session_helpers.is_exchange_open", return_value=False):
            assert _ms.is_quote_settled("LSE") is False

    def test_exchange_with_no_configured_delay_is_settled_as_soon_as_open(self):
        with patch("markets.market_session_helpers.is_exchange_open", return_value=True):
            assert _ms.is_quote_settled("NYSE") is True

    def test_lse_not_settled_within_delay_window_of_open(self):
        from datetime import time as dtime
        with patch("markets.market_session_helpers.is_exchange_open", return_value=True), \
             patch("markets.market_session_helpers.market_window_utc", return_value=(dtime(8, 0), dtime(16, 30))), \
             patch("markets.market_session_helpers.datetime") as mock_dt:
            mock_dt.now.return_value.time.return_value = dtime(8, 5)
            assert _ms.is_quote_settled("LSE") is False

    def test_lse_settled_once_delay_window_has_passed(self):
        from datetime import time as dtime
        with patch("markets.market_session_helpers.is_exchange_open", return_value=True), \
             patch("markets.market_session_helpers.market_window_utc", return_value=(dtime(8, 0), dtime(16, 30))), \
             patch("markets.market_session_helpers.datetime") as mock_dt:
            mock_dt.now.return_value.time.return_value = dtime(8, 16)
            assert _ms.is_quote_settled("LSE") is True


# ── proxy_tickers_needing_refresh ─────────────────────────────────────────────

class TestProxyTickersNeedingRefresh:
    """Regression coverage: without this self-refresh, a caller that only ever polls
    GET /api/system/market-status (e.g. Home Assistant, with no browser dashboard open to
    drive /api/market-pulse's own JS polling) would never populate market_state at all, and
    is_exchange_open() would fall back to the naive heuristic forever."""

    ALL_PROXIES = {"^GSPC", "^FTSE", "^GDAXI", "^N225", "^HSI", "000001.SS", "^AXJO", "^FCHI"}

    def teardown_method(self):
        _clear(*self.ALL_PROXIES)

    def test_all_proxies_stale_when_no_cache_rows_exist(self):
        assert set(_mp.proxy_tickers_needing_refresh()) == self.ALL_PROXIES

    def test_fresh_row_is_not_flagged(self):
        for ticker in self.ALL_PROXIES:
            _seed_pulse(ticker, last_updated=time.time(), market_state_updated_at=time.time())
        assert _mp.proxy_tickers_needing_refresh() == []

    def test_stale_row_is_flagged(self):
        for ticker in self.ALL_PROXIES:
            _seed_pulse(ticker, last_updated=time.time(), market_state_updated_at=time.time())
        _seed_pulse("^GSPC", last_updated=time.time(), market_state_updated_at=time.time() - 3600)
        assert _mp.proxy_tickers_needing_refresh() == ["^GSPC"]

    def test_fresh_last_updated_with_old_state_stamp_is_flagged(self):
        for ticker in self.ALL_PROXIES:
            _seed_pulse(ticker, last_updated=time.time(), market_state_updated_at=time.time())
        _seed_pulse("^FTSE", last_updated=time.time(), market_state="REGULAR", market_state_updated_at=time.time() - 3600)
        assert _mp.proxy_tickers_needing_refresh() == ["^FTSE"]

    def test_fresh_last_updated_with_null_state_stamp_is_flagged(self):
        for ticker in self.ALL_PROXIES:
            _seed_pulse(ticker, last_updated=time.time(), market_state_updated_at=time.time())
        _seed_pulse("^GDAXI", last_updated=time.time(), market_state="REGULAR")
        assert _mp.proxy_tickers_needing_refresh() == ["^GDAXI"]

    def test_custom_max_age_respected(self):
        for ticker in self.ALL_PROXIES:
            _seed_pulse(ticker, last_updated=time.time(), market_state_updated_at=time.time() - 120)
        assert set(_mp.proxy_tickers_needing_refresh(max_age_seconds=60)) == self.ALL_PROXIES
        assert _mp.proxy_tickers_needing_refresh(max_age_seconds=300) == []


class TestTickersNeedingRefresh:
    """The generalized helper proxy_tickers_needing_refresh() itself now delegates to — used by
    GET /api/system/market-status to warm the full Markets registry, not just the 8 exchange-state
    proxies (added 2026-07-10)."""

    def teardown_method(self):
        _clear("^KS200", "GC=F", "^GSPC")

    def test_empty_input_returns_empty(self):
        assert _mp.tickers_needing_refresh([]) == []

    def test_missing_rows_are_stale(self):
        assert set(_mp.tickers_needing_refresh(["^KS200", "GC=F"])) == {"^KS200", "GC=F"}

    def test_fresh_row_is_not_flagged(self):
        _seed_pulse("^KS200", last_updated=time.time())
        assert _mp.tickers_needing_refresh(["^KS200"]) == []

    def test_stale_row_is_flagged(self):
        _seed_pulse("^KS200", last_updated=time.time() - 3600)
        assert _mp.tickers_needing_refresh(["^KS200"]) == ["^KS200"]

    def test_custom_max_age_respected(self):
        _seed_pulse("^KS200", last_updated=time.time() - 120)
        assert _mp.tickers_needing_refresh(["^KS200"], max_age_seconds=60) == ["^KS200"]
        assert _mp.tickers_needing_refresh(["^KS200"], max_age_seconds=300) == []


# ── per-ticker session judgement of a cached quote ────────────────────────────

WATCH_ONLY = "_MPR_WATCH_ONLY"
FUND = "0P_MPR_FUND.L"


def _gmt(epoch):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(epoch))


@contextlib.contextmanager
def _exchange_sessions(open_exchanges=(), last_close_ago=3600):
    """NYSE/LSE open only where listed; every exchange's last settled close is `last_close_ago` seconds back."""
    last_close = datetime.now(timezone.utc) - timedelta(seconds=last_close_ago)
    with patch("markets.market_session_helpers.is_trading_session", side_effect=lambda exchange, include_premarket=False: exchange in open_exchanges), \
         patch("markets.market_session_helpers.last_settled_session_close_utc", return_value=last_close):
        yield


class TestQuoteSessionFloor:
    def test_floor_is_the_real_close_less_the_feed_delay(self):
        now = datetime.now(timezone.utc)
        with _exchange_sessions(last_close_ago=0):
            nyse_open, nyse_floor = _ms.quote_session_floor("ZZ_US", "USD")
            lse_open, lse_floor = _ms.quote_session_floor("ZZ_UK.L", "GBp")
        assert nyse_open is False and lse_open is False
        assert nyse_floor == pytest.approx(now.timestamp(), abs=5)
        assert lse_floor == pytest.approx(now.timestamp() - 15 * 60, abs=5)

    def test_open_state_is_the_tickers_own_exchange_not_the_home_exchange(self):
        with _exchange_sessions(open_exchanges=("NYSE",)):
            assert _ms.quote_session_floor("ZZ_US", "USD")[0] is True
            assert _ms.quote_session_floor("ZZ_UK.L", "GBp")[0] is False

    def test_a_us_ticker_without_a_stored_currency_is_judged_on_new_york_hours(self):
        with _exchange_sessions(open_exchanges=("NYSE",)), patch("time_engine._load_config", return_value={"HOME_EXCHANGE": "LSE"}):
            assert _ms.quote_session_floor("ZZ_US")[0] is True

    def test_each_exchange_is_judged_once_with_a_memo(self):
        memo = {}
        with _exchange_sessions() as _, patch("markets.market_session_helpers.is_trading_session", return_value=False) as session:
            for ticker in ("ZZ_A", "ZZ_B", "ZZ_C"):
                _ms.quote_session_floor(ticker, "USD", {}, memo)
        assert session.call_count == 1


class TestIsPriceFreshSessionFloor:
    def test_closed_market_needs_a_quote_within_the_close_grace_of_the_floor(self):
        floor = time.time() - 3600
        assert _mp.is_price_fresh(floor + 1, 100.0, 60, market_open=False, session_floor=floor) is True
        assert _mp.is_price_fresh(floor - 900, 100.0, 60, market_open=False, session_floor=floor) is True
        assert _mp.is_price_fresh(floor - 901, 100.0, 60, market_open=False, session_floor=floor) is False

    def test_open_market_ignores_the_floor(self):
        assert _mp.is_price_fresh(time.time() - 30, 100.0, 60, market_open=True, session_floor=time.time() + 3600) is True

    def test_no_floor_keeps_a_closed_market_fresh(self):
        assert _mp.is_price_fresh(time.time() - 86400 * 3, 100.0, 60, market_open=False) is True


class TestWatchlistOnlyQuotes:
    """A Watchlist-only quote is refreshed only while a Watchlist page is open, so its row can predate the last close by days."""

    def teardown_method(self):
        _clear(WATCH_ONLY, FUND, "ZZ_MPR_UK")

    def _seed(self, cache_age, nightly_age=None, ticker=WATCH_ONLY, currency="USD"):
        now = time.time()
        _seed_pulse(ticker, price=186.99, change_pct=0.3, last_updated=now - cache_age)
        if nightly_age is not None:
            _seed_stock_signal(ticker, 193.94, _gmt(now - nightly_age), currency)
        return now

    def test_cache_from_before_the_last_close_yields_to_the_newer_nightly_price_inside_the_6_hour_gap(self):
        now = self._seed(cache_age=5 * 3600, nightly_age=1800)
        with _exchange_sessions(last_close_ago=3600):
            row = _mp.get_all_cached_pulse()[WATCH_ONLY]
        assert row["price"] == 193.94
        assert row["change_pct"] is None and row["change_pts"] is None
        assert row["price_as_of"] == pytest.approx(now - 1800, abs=2)
        assert row["is_stale"] is False

    def test_cache_from_after_the_last_close_is_kept(self):
        self._seed(cache_age=600, nightly_age=300)
        with _exchange_sessions(last_close_ago=3600):
            row = _mp.get_all_cached_pulse()[WATCH_ONLY]
        assert row["price"] == 186.99 and row["is_stale"] is False

    def test_cache_from_before_the_last_close_without_a_newer_nightly_price_is_stale(self):
        self._seed(cache_age=5 * 3600, nightly_age=6 * 3600)
        with _exchange_sessions(last_close_ago=3600):
            row = _mp.get_all_cached_pulse()[WATCH_ONLY]
        assert row["price"] == 186.99 and row["is_stale"] is True

    def test_nightly_price_is_stale_while_its_own_exchange_is_open(self):
        self._seed(cache_age=3 * 86400, nightly_age=3 * 3600)
        with _exchange_sessions(open_exchanges=("NYSE",), last_close_ago=20 * 3600):
            row = _mp.get_all_cached_pulse()[WATCH_ONLY]
        assert row["price"] == 193.94 and row["is_stale"] is True

    def test_another_exchange_being_open_does_not_make_a_closed_exchanges_quote_stale(self):
        self._seed(cache_age=1800, nightly_age=2 * 86400, ticker="ZZ_MPR_UK", currency="GBp")
        with _exchange_sessions(open_exchanges=("NYSE",), last_close_ago=3600):
            row = _mp.get_all_cached_pulse()["ZZ_MPR_UK"]
        assert row["is_stale"] is False

    def test_a_us_quote_is_stale_while_nyse_is_open_even_with_the_home_exchange_closed(self):
        self._seed(cache_age=3600, nightly_age=2 * 86400)
        with _exchange_sessions(open_exchanges=("NYSE",)):
            assert _mp.get_all_cached_pulse()[WATCH_ONLY]["is_stale"] is True

    def test_a_mutual_fund_quote_is_never_judged_against_the_close(self):
        now = time.time()
        _seed_pulse(FUND, price=1.5, last_updated=now - 3 * 86400)
        with _exchange_sessions(last_close_ago=3600):
            assert _mp.get_all_cached_pulse()[FUND]["is_stale"] is False

    def test_a_registry_tile_is_never_judged_against_the_close(self):
        _seed_pulse(INDEX_TICKER, last_updated=time.time() - 3 * 86400)
        with _exchange_sessions(last_close_ago=3600):
            assert _mp.get_all_cached_pulse()[INDEX_TICKER]["is_stale"] is False

    @pytest.mark.parametrize("ticker, open_exchanges, kept", [(WATCH_ONLY, (), True), (INDEX_TICKER, (), True), (WATCH_ONLY, ("NYSE",), False)],
                             ids=["share", "registry tile", "session open"])
    def test_a_holiday_scan_of_the_same_close_leaves_the_day_change_and_quote_time(self, ticker, open_exchanges, kept):
        now = time.time()
        _seed_pulse(ticker, price=193.94, change_pct=0.3, last_updated=now - 20 * 3600, quote_time=now - 21 * 3600)
        _seed_stock_signal(ticker, 193.94, _gmt(now - 3600))
        with _exchange_sessions(open_exchanges=open_exchanges, last_close_ago=22 * 3600):
            row = _mp.get_all_cached_pulse()[ticker]
            pulse = _mp.get_cached_pulse_from_db([ticker], refresh_rate=60)
        _clear(ticker)
        shown = next(r for r in pulse["assets"] + pulse["indexes"] if r["ticker"] == ticker)
        assert row["price"] == 193.94 and row["used_fallback"] is not kept
        assert (row["change_pct"], row["quote_time"]) == ((0.3, now - 21 * 3600) if kept else (None, None))
        assert shown["change_pct"] == (0.3 if kept else None)

    def test_the_asset_rows_of_the_live_pulse_use_the_same_judgement(self):
        now = self._seed(cache_age=5 * 3600, nightly_age=1800)
        with _exchange_sessions(last_close_ago=3600):
            result = _mp.get_cached_pulse_from_db([WATCH_ONLY], refresh_rate=60)
        asset = next(r for r in result["assets"] if r["ticker"] == WATCH_ONLY)
        assert asset["price"] == 193.94 and asset["is_stale"] is False
