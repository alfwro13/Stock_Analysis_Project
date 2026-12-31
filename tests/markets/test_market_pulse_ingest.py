import threading
import sys
import sqlite3
import time
from pathlib import Path
from unittest.mock import MagicMock, patch
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from db import database as _db
from db import connection as _connection_layer
from markets import market_pulse as _mp
from markets import market_pulse_write as _mw
from data_sources import lsedata as _lsedata
from data_sources import provenance as _provenance
from db import data_source_stores as _stores
from data_sources.types import Dataset, Fetched

pytestmark = [pytest.mark.restore_tables("market_pulse_sparkline", "market_pulse_cache", "data_provenance", "alert_state", "bond_yields"), pytest.mark.usefixtures("every_day_is_a_session")]


MUTUAL_FUND = "0P00018XAR.L"
NORMAL_TICKER = "_PULSE_TEST_STK"


def _conn():
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def _read_cache(ticker: str):
    conn = _conn()
    row = conn.execute(
        "SELECT * FROM market_pulse_cache WHERE ticker = ?", (ticker,)
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def _seed_cache(ticker, price, last_updated):
    conn = _conn()
    conn.execute(
        "INSERT OR REPLACE INTO market_pulse_cache "
        "(ticker, name, price, change_pts, change_pct, is_positive, last_updated) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (ticker, ticker, price, 0.0, 0.0, 1, last_updated),
    )
    conn.commit()
    conn.close()


def _clear_cache(*tickers):
    conn = _conn()
    for t in tickers:
        conn.execute("DELETE FROM market_pulse_cache WHERE ticker = ?", (t,))
    conn.commit()
    conn.close()


def _today_ts() -> pd.Timestamp:
    """Real UTC 'today' — utils.is_daily_bar_still_forming() requires the daily bar's own date
    to equal actual today, so fixtures anchored to the last business day would fail this
    invariant on a Saturday/Sunday test run (Friday < today)."""
    return pd.Timestamp(datetime.now(timezone.utc).date())


def _flat_daily_df(prices: list) -> pd.DataFrame:
    """Non-MultiIndex daily DataFrame (single-ticker download path)."""
    dates = pd.date_range(end=_today_ts(), periods=len(prices), freq="D")
    return pd.DataFrame(
        {"Close": prices, "High": [p * 1.01 for p in prices],
         "Low": [p * 0.99 for p in prices], "Open": prices, "Volume": [0] * len(prices)},
        index=dates,
    )


def _flat_live_df(price: float) -> pd.DataFrame:
    """Non-MultiIndex 2m live DataFrame (single-ticker download path)."""
    # Anchor to the same day as _flat_daily_df so the last_daily_date >= live_date comparison
    # in markets/market_pulse_write.py is always True, matching the intraday path the tests exercise.
    ref = _today_ts() + pd.Timedelta(hours=12)
    return pd.DataFrame(
        {"Close": [price], "High": [price * 1.005], "Low": [price * 0.995],
         "Open": [price], "Volume": [1000]},
        index=[ref],
    )


@pytest.fixture(autouse=True)
def _default_quote_snapshot():
    """get_quote_snapshot defaults to unavailable for every test in this file, so pre-existing
    tests keep exercising the same daily/live diffing fallback path they always have — tests
    of the new Yahoo-quote-snapshot primary path override this with their own inner patch."""
    with patch("markets.market_pulse_write.yahoo_engine.get_quote_snapshot", return_value=None):
        yield


def _pulse_patches(ticker, daily_df, live_df):
    """Return a pair of patch context managers for yahoo_engine inside market_pulse."""
    daily_rv = {ticker: daily_df} if not daily_df.empty else {}
    live_rv  = {ticker: live_df}  if not live_df.empty  else {}
    return (
        patch("markets.market_pulse_write.yahoo_engine.get_price_history", return_value=daily_rv),
        patch("markets.market_pulse_write.yahoo_engine.get_intraday",      return_value=live_rv),
    )


def _snapshot(regular_price, regular_change=None, regular_change_pct=None, market_state=None,
              regular_previous_close=None, pre_price=None, pre_change=None, pre_change_pct=None,
              post_price=None, post_change=None, post_change_pct=None, pre_time=None, post_time=None, regular_time=None):
    """Builds a yahoo_engine.get_quote_snapshot()-shaped dict for tests."""
    return {
        "market_state": market_state,
        "regular_price": regular_price,
        "regular_change": regular_change,
        "regular_change_pct": regular_change_pct,
        "regular_previous_close": regular_previous_close,
        "regular_market_time": regular_time,
        "pre_market_price": pre_price,
        "pre_market_change": pre_change,
        "pre_market_change_pct": pre_change_pct,
        "pre_market_time": pre_time,
        "post_market_price": post_price,
        "post_market_change": post_change,
        "post_market_change_pct": post_change_pct,
        "post_market_time": post_time,
    }


class TestDailyOnlyInstrument:
    """Mutual funds: empty 2m data but valid 1d NAV — fetch_and_save_pulse must write a correct cache entry."""

    def teardown_method(self):
        _clear_cache(MUTUAL_FUND)

    def test_writes_cache_entry_from_daily_data(self):
        """Core regression: daily-only ticker must produce a valid cache row."""
        daily = _flat_daily_df([100.0, 102.5])
        p1, p2 = _pulse_patches(MUTUAL_FUND, daily, pd.DataFrame())
        with p1, p2:
            _mw.fetch_and_save_pulse([MUTUAL_FUND])

        row = _read_cache(MUTUAL_FUND)
        assert row is not None, "No cache row written for daily-only ticker"
        assert row["price"] == pytest.approx(102.5)

    def test_change_calculated_from_previous_daily_close(self):
        """Day-over-day change must use daily[-2] as prev_close, not live data."""
        daily = _flat_daily_df([100.0, 103.0])   # +3.0 pts, +3.0%
        p1, p2 = _pulse_patches(MUTUAL_FUND, daily, pd.DataFrame())
        with p1, p2:
            _mw.fetch_and_save_pulse([MUTUAL_FUND])

        row = _read_cache(MUTUAL_FUND)
        assert row["change_pts"] == pytest.approx(3.0, abs=0.01)
        assert row["change_pct"] == pytest.approx(3.0, abs=0.01)
        assert row["is_positive"] == 1

    def test_negative_change_sets_is_positive_false(self):
        daily = _flat_daily_df([105.0, 102.0])   # -3.0 pts
        p1, p2 = _pulse_patches(MUTUAL_FUND, daily, pd.DataFrame())
        with p1, p2:
            _mw.fetch_and_save_pulse([MUTUAL_FUND])

        row = _read_cache(MUTUAL_FUND)
        assert row["change_pts"] == pytest.approx(-3.0, abs=0.01)
        assert row["is_positive"] == 0

    def test_single_row_daily_has_zero_change(self):
        """Only one day of history: prev_close falls back to current, so change = 0."""
        daily = _flat_daily_df([100.0])
        p1, p2 = _pulse_patches(MUTUAL_FUND, daily, pd.DataFrame())
        with p1, p2:
            _mw.fetch_and_save_pulse([MUTUAL_FUND])

        row = _read_cache(MUTUAL_FUND)
        assert row is not None
        assert row["price"] == pytest.approx(100.0)
        assert row["change_pts"] == pytest.approx(0.0, abs=0.001)

    def test_last_updated_is_recent_not_zero(self):
        """last_updated=0 after a successful fetch keeps is_stale=True forever and triggers a refetch storm."""
        daily = _flat_daily_df([100.0, 102.0])

        before = datetime.now(timezone.utc).timestamp() - 5
        p1, p2 = _pulse_patches(MUTUAL_FUND, daily, pd.DataFrame())
        with p1, p2:
            _mw.fetch_and_save_pulse([MUTUAL_FUND])

        row = _read_cache(MUTUAL_FUND)
        assert row["last_updated"] > before, (
            "last_updated was not stamped with current time — ticker will stay "
            "permanently stale and trigger an infinite refetch storm"
        )

    def test_does_not_log_error_for_empty_live_data(self):
        """A mutual fund with no 2m ticks must not log an error — it is expected."""
        daily = _flat_daily_df([100.0, 102.0])
        p1, p2 = _pulse_patches(MUTUAL_FUND, daily, pd.DataFrame())
        with p1, p2, patch("markets.market_pulse_write.logger.error") as mock_err:
            _mw.fetch_and_save_pulse([MUTUAL_FUND])

        mock_err.assert_not_called()

    def test_skips_yahoo_intraday_call_for_mutual_fund(self):
        """The actual log spam comes from yfinance's own internal logger inside
        get_intraday(), which fires before our code ever sees an exception — the only
        fix is to never make the doomed call for a ticker that never has 5m bars."""
        daily = _flat_daily_df([100.0, 102.0])
        with patch("markets.market_pulse_write.yahoo_engine.get_price_history", return_value={MUTUAL_FUND: daily}), \
             patch("markets.market_pulse_write.get_mutual_fund_tickers", return_value={MUTUAL_FUND}), \
             patch("markets.market_pulse_write.yahoo_engine.get_intraday") as mock_intraday:
            _mw.fetch_and_save_pulse([MUTUAL_FUND])

        mock_intraday.assert_not_called()

    def test_intraday_call_excludes_mutual_fund_from_mixed_batch(self):
        """A portfolio poll mixing a mutual fund with a normal ticker must still fetch
        intraday for the normal ticker, just with the mutual fund filtered out."""
        daily = _flat_daily_df([100.0, 102.0])
        with patch("markets.market_pulse_write.yahoo_engine.get_price_history",
                    return_value={MUTUAL_FUND: daily, NORMAL_TICKER: daily}), \
             patch("markets.market_pulse_write.get_mutual_fund_tickers", return_value={MUTUAL_FUND}), \
             patch("markets.market_pulse_write.yahoo_engine.get_intraday", return_value={}) as mock_intraday:
            _mw.fetch_and_save_pulse([MUTUAL_FUND, NORMAL_TICKER])

        mock_intraday.assert_called_once_with([NORMAL_TICKER], period="2d", interval="2m", prepost=True)
        _clear_cache(NORMAL_TICKER)


class TestFundPricedFromDailyNav:
    """Yahoo's quote snapshot of a fund carries the NAV before the newest one in its daily
    history, so a fund is priced from that history and never asks for the snapshot."""

    def teardown_method(self):
        _clear_cache(MUTUAL_FUND, NORMAL_TICKER)

    def test_fund_written_at_last_daily_close_without_snapshot(self):
        daily = _flat_daily_df([278.433, 282.72])
        stale_snap = _snapshot(278.433, regular_change=0.1, regular_change_pct=0.04, market_state="CLOSED")
        calls = []

        def _snap(ticker):
            calls.append(ticker)
            return stale_snap

        p1, p2 = _pulse_patches(MUTUAL_FUND, daily, pd.DataFrame())
        with p1, p2, patch("markets.market_pulse_write.get_mutual_fund_tickers", return_value={MUTUAL_FUND}), \
             patch("markets.market_pulse_write.yahoo_engine.get_quote_snapshot", side_effect=_snap):
            _mw.fetch_and_save_pulse([MUTUAL_FUND])

        assert MUTUAL_FUND not in calls
        row = _read_cache(MUTUAL_FUND)
        assert row["price"] == pytest.approx(282.72)
        assert row["change_pts"] == pytest.approx(282.72 - 278.433, abs=0.001)
        assert row["change_pct"] == pytest.approx((282.72 - 278.433) / 278.433 * 100.0, abs=0.001)

    def test_fund_priced_from_daily_nav_stores_no_regular_quote_time(self):
        daily = _flat_daily_df([278.433, 282.72])
        p1, p2 = _pulse_patches(MUTUAL_FUND, daily, pd.DataFrame())
        with p1, p2, patch("markets.market_pulse_write.get_mutual_fund_tickers", return_value={MUTUAL_FUND}):
            _mw.fetch_and_save_pulse([MUTUAL_FUND])
        assert _read_cache(MUTUAL_FUND)["regular_quote_time"] is None

    def test_non_fund_still_uses_snapshot(self):
        daily = _flat_daily_df([100.0, 100.5])
        live = _flat_live_df(101.0)
        snap = _snapshot(101.0, regular_change=0.5, regular_change_pct=0.5, market_state="REGULAR")
        p1, p2 = _pulse_patches(NORMAL_TICKER, daily, live)
        with p1, p2, patch("markets.market_pulse_write.get_mutual_fund_tickers", return_value=set()), \
             patch("markets.market_pulse_write.yahoo_engine.get_quote_snapshot", return_value=snap) as mock_snap:
            _mw.fetch_and_save_pulse([NORMAL_TICKER])

        mock_snap.assert_called_once_with(NORMAL_TICKER)
        assert _read_cache(NORMAL_TICKER)["price"] == pytest.approx(101.0)

    def test_download_frames_returns_fund_set_and_skips_fund_intraday(self):
        daily = _flat_daily_df([100.0, 102.0])
        with patch("markets.market_pulse_write.yahoo_engine.get_price_history",
                   return_value={MUTUAL_FUND: daily, NORMAL_TICKER: daily}), \
             patch("markets.market_pulse_write.get_mutual_fund_tickers", return_value={MUTUAL_FUND}), \
             patch("markets.market_pulse_write.yahoo_engine.get_intraday", return_value={}) as mock_intraday:
            daily_dfs, live_dfs, funds = _mw._download_frames([MUTUAL_FUND, NORMAL_TICKER])

        assert funds == {MUTUAL_FUND}
        assert set(daily_dfs) == {MUTUAL_FUND, NORMAL_TICKER}
        mock_intraday.assert_called_once_with([NORMAL_TICKER], period="2d", interval="2m", prepost=True)

    @pytest.mark.parametrize("stored_ends, expected", [(1, 291.04), (0, 285.97), (-1, 285.97)])
    def test_fund_is_priced_from_its_stored_history_only_when_that_ends_later(self, stored_ends, expected):
        """Yahoo's answer is cached for hours, so it can lack a NAV the nightly download has stored."""
        answer = _flat_daily_df([279.28, 285.97])
        stored = pd.Series([285.97, 291.04], index=answer.index + timedelta(days=stored_ends))
        p1, p2 = _pulse_patches(MUTUAL_FUND, answer, pd.DataFrame())
        with p1, p2, patch("markets.market_pulse_write.get_mutual_fund_tickers", return_value={MUTUAL_FUND}), \
             patch("helpers.price_history_helpers.load_daily_close", return_value=stored):
            _mw.fetch_and_save_pulse([MUTUAL_FUND])
        assert _read_cache(MUTUAL_FUND)["price"] == pytest.approx(expected)

    def test_a_fund_without_a_yahoo_answer_is_not_priced_from_its_stored_history(self):
        with patch("markets.market_pulse_write.yahoo_engine.get_price_history", return_value={}), \
             patch("markets.market_pulse_write.get_mutual_fund_tickers", return_value={MUTUAL_FUND}), \
             patch("helpers.price_history_helpers.load_daily_close") as stored:
            assert _mw._download_frames([MUTUAL_FUND])[0] == {}
        stored.assert_not_called()

    def test_download_frames_empty_input(self):
        assert _mw._download_frames([]) == ({}, {}, set())


class TestEmptyDailyPath:
    """When daily data is also unavailable (true failure / genuine delisting)."""

    def teardown_method(self):
        _clear_cache(NORMAL_TICKER)
        conn = _conn()
        conn.execute("DELETE FROM alert_state WHERE engine = 'stale_price' AND ticker = ?", (NORMAL_TICKER,))
        conn.commit()
        conn.close()

    def test_an_unfetched_ticker_keeps_its_regular_quote_time(self):
        _mw.upsert_live_price(NORMAL_TICKER, "Test Co", 110.0, 100.0, quote_time=1795174200.0)
        p1, p2 = _pulse_patches(NORMAL_TICKER, pd.DataFrame(), pd.DataFrame())
        with p1, p2, patch("markets.market_pulse_write.yahoo_engine.get_single_ticker_history", return_value=None):
            _mw.fetch_and_save_pulse([NORMAL_TICKER])
        row = _read_cache(NORMAL_TICKER)
        assert row["price"] == 110.0 and row["regular_quote_time"] == 1795174200.0

    def test_new_ticker_seeds_stale_placeholder(self):
        p1, p2 = _pulse_patches(NORMAL_TICKER, pd.DataFrame(), pd.DataFrame())
        with p1, p2, patch("markets.market_pulse_write.yahoo_engine.get_single_ticker_history", return_value=None):
            _mw.fetch_and_save_pulse([NORMAL_TICKER])

        row = _read_cache(NORMAL_TICKER)
        assert row is not None
        assert row["price"] == 0.0
        assert row["last_updated"] == 0

    def test_a_failed_fetch_keeps_the_price_and_its_age(self):
        """A failed fetch is no update: stamping the row would show an old price as fresh and keep the stale-price alert from ever firing."""
        _seed_cache(NORMAL_TICKER, price=150.0, last_updated=1_795_174_200.0)
        self._failed_fetch()
        row = _read_cache(NORMAL_TICKER)
        assert (row["price"], row["last_updated"]) == (150.0, 1_795_174_200.0)

    def test_a_failed_ticker_is_not_asked_again_until_the_retry_delay_passed(self):
        """Its row stays stale, so without the back-off every poll would ask Yahoo again during an outage."""
        _seed_cache(NORMAL_TICKER, price=150.0, last_updated=1.0)
        assert self._failed_fetch().call_count == 1
        assert self._failed_fetch().call_count == 0
        _mw._failed_at[NORMAL_TICKER] -= 3600
        assert self._failed_fetch().call_count == 1

    def test_existing_zero_price_stays_stale_to_retry(self):
        """Zero-price placeholder with no incoming data must stay stale so the next poll retries."""
        _seed_cache(NORMAL_TICKER, price=0.0, last_updated=0)
        p1, p2 = _pulse_patches(NORMAL_TICKER, pd.DataFrame(), pd.DataFrame())
        with p1, p2, patch("markets.market_pulse_write.yahoo_engine.get_single_ticker_history", return_value=None):
            _mw.fetch_and_save_pulse([NORMAL_TICKER])

        row = _read_cache(NORMAL_TICKER)
        assert row["last_updated"] == 0

    def _failed_fetch(self, *tickers, open_exchanges=("LSE", "NYSE"), session_open_ago=6 * 3600):
        """One pulse fetch Yahoo answers with nothing; returns the history mock, with the notify mock as .notify."""
        opened = datetime.now(timezone.utc) - timedelta(seconds=session_open_ago)
        with patch("markets.market_pulse_write.yahoo_engine.get_price_history", return_value={}), \
             patch("markets.market_pulse_write.yahoo_engine.get_intraday", return_value={}), \
             patch("markets.market_pulse_write.yahoo_engine.get_single_ticker_history", return_value=None) as history, \
             patch("markets.market_pulse_write.is_trading_session", side_effect=lambda exchange: exchange in open_exchanges), \
             patch("markets.market_pulse_write.last_session_open_utc", return_value=opened), \
             patch("markets.market_pulse_write.notification_engine.notify") as notify:
            _mw.fetch_and_save_pulse(list(tickers) or [NORMAL_TICKER])
        history.notify = notify
        return history

    @pytest.mark.parametrize("open_exchange,warned", [("NYSE", True), ("LSE", False)])
    def test_a_us_price_that_stops_updating_is_judged_on_new_york_hours(self, open_exchange, warned):
        _seed_cache("ZZUSTALE", price=150.0, last_updated=datetime.now(timezone.utc).timestamp() - 3600)
        try:
            with patch("time_engine._load_config", return_value={"HOME_EXCHANGE": "LSE"}):
                notify = self._failed_fetch("ZZUSTALE", open_exchanges=(open_exchange,)).notify
            assert notify.called is warned
        finally:
            _clear_cache("ZZUSTALE")
            conn = _conn()
            conn.execute("DELETE FROM alert_state WHERE engine = 'stale_price' AND ticker = 'ZZUSTALE'")
            conn.commit()
            conn.close()

    def _retry_allowed(self):
        _mw._failed_at.clear()

    def test_a_price_without_an_update_for_over_thirty_minutes_notifies_once_per_episode(self):
        """Consecutive failures, a new UTC day included, are one episode; only a price write re-arms the alert (Rule 19)."""
        old = datetime.now(timezone.utc).timestamp() - 3600
        _seed_cache(NORMAL_TICKER, price=150.0, last_updated=old)
        notify = self._failed_fetch().notify
        notify.assert_called_once()
        assert notify.call_args[0][0] == "stale_price_alert" and NORMAL_TICKER in notify.call_args[0][2]

        conn = _conn()
        conn.execute("UPDATE alert_state SET state_date = '2026-01-01' WHERE engine = 'stale_price' AND ticker = ?", (NORMAL_TICKER,))
        conn.commit()
        conn.close()
        self._retry_allowed()
        self._failed_fetch().notify.assert_not_called()
        conn = _conn()
        assert conn.execute("SELECT state_date FROM alert_state WHERE engine = 'stale_price' AND ticker = ?", (NORMAL_TICKER,)).fetchone()[0] > "2026-01-01"
        conn.close()

        _mw.upsert_live_price(NORMAL_TICKER, "Test Co", 151.0, 150.0)
        _seed_cache(NORMAL_TICKER, price=151.0, last_updated=old)
        self._retry_allowed()
        self._failed_fetch().notify.assert_called_once()

    def test_an_outage_is_one_notification_naming_at_most_ten_tickers(self):
        tickers = [f"_PULSE_OUT_{i:02d}" for i in range(12)]
        try:
            for ticker in tickers:
                _seed_cache(ticker, price=150.0, last_updated=datetime.now(timezone.utc).timestamp() - 3600)
            notify = self._failed_fetch(*tickers).notify
        finally:
            _clear_cache(*tickers)
        notify.assert_called_once()
        text = notify.call_args[0][2]
        assert "12 ticker(s)" in text and tickers[9] in text and tickers[10] not in text and "and 2 more" in text

    @pytest.mark.parametrize("age, kwargs", [
        (3600, {"open_exchanges": ()}),
        (60, {}),
        (16 * 3600, {"session_open_ago": 300}),
    ], ids=["market closed", "updated a minute ago", "last night's price just after the open"])
    def test_no_notification(self, age, kwargs):
        _seed_cache(NORMAL_TICKER, price=150.0, last_updated=datetime.now(timezone.utc).timestamp() - age)
        self._failed_fetch(**kwargs).notify.assert_not_called()


class TestQuoteFallback:
    """Tickers Yahoo did not answer are priced by a background source, never on the fetching thread."""
    TICKER = "_PULSE_FB_TEST"

    @pytest.fixture(autouse=True)
    def _wired(self, monkeypatch):
        self.queued, self.asked = [], []
        self.answers = {self.TICKER: 101.0}
        self.open, self.premarket = True, False
        self.opened_ago = 2 * 3600
        monkeypatch.setattr(_mw.router, "background_tickers", lambda dataset, tickers: list(tickers))
        monkeypatch.setattr(_mw.router, "get_background", self._answer)
        monkeypatch.setattr(_mw, "request_cache_refresh", lambda key, run: self.queued.append(run))
        monkeypatch.setattr(_mw, "is_trading_session", lambda exchange, include_premarket=False: self.open or (include_premarket and self.premarket))
        monkeypatch.setattr(_mw, "is_exchange_open", lambda *a, **k: self.open)
        monkeypatch.setattr(_mw, "last_session_open_utc", lambda exchange: datetime.now(timezone.utc) - timedelta(seconds=self.opened_ago))
        yield
        _clear_cache(self.TICKER)

    def _answer(self, dataset, tickers):
        self.asked.append(list(tickers))
        return {t: Fetched(value=_snapshot(self.answers[t], regular_change=1.0, regular_change_pct=self.answers[t] - 100.0, regular_previous_close=100.0),
                           source="finviz", fetched_at=1.0) for t in tickers if t in self.answers}

    def _seed(self, age):
        _seed_cache(self.TICKER, price=99.0, last_updated=datetime.now(timezone.utc).timestamp() - age)

    def _yahoo_down(self, error=None):
        with patch("markets.market_pulse_write.yahoo_engine.get_price_history", return_value={}, side_effect=error), \
             patch("markets.market_pulse_write.yahoo_engine.get_intraday", return_value={}), \
             patch("markets.market_pulse_write.yahoo_engine.get_single_ticker_history", return_value=None), \
             patch("markets.market_pulse_write.notification_engine.notify"):
            _mw.fetch_and_save_pulse([self.TICKER])

    @pytest.mark.parametrize("error", [None, RuntimeError("breaker open")], ids=["no answer", "batch raised"])
    def test_an_outage_queues_a_round_and_the_fetch_itself_asks_nobody(self, error):
        self._seed(600)
        self._yahoo_down(error)
        assert len(self.queued) == 1 and self.asked == []
        self.queued[0]()
        row = _read_cache(self.TICKER)
        assert (row["price"], row["change_pct"], row["regular_quote_time"]) == (101.0, 1.0, None)
        assert row["last_updated"] > datetime.now(timezone.utc).timestamp() - 60
        assert _provenance_rows(self.TICKER)["price"] == "finviz"
        assert _mp.get_all_cached_pulse()[self.TICKER]["quote_source_label"] == "Finviz"

    def test_an_answered_ticker_queues_nothing(self):
        p1, p2 = _pulse_patches(self.TICKER, _flat_daily_df([100.0, 100.5]), _flat_live_df(101.0))
        with p1, p2, patch("markets.market_pulse_write.router.get", return_value=Fetched(value=_snapshot(101.0, 0.5, 0.5, "REGULAR"), source="yahoo", fetched_at=1.0)):
            _mw.fetch_and_save_pulse([self.TICKER])
        assert self.queued == []

    def test_rounds_keep_their_distance_and_the_next_one_takes_the_waiting_tickers(self):
        self._seed(600)
        _mw._request_fallback_quotes([self.TICKER])
        self.queued.pop()()
        self._seed(600)
        _mw._request_fallback_quotes([self.TICKER])
        assert self.queued == []
        _mw._fallback_round_at -= _mw.DATA_SOURCE_QUOTE_FALLBACK_INTERVAL_SECONDS
        _mw._request_fallback_quotes(["_PULSE_FB_OTHER"])
        self.queued.pop()()
        assert self.asked[-1] == ["_PULSE_FB_OTHER", self.TICKER]

    def test_a_failing_fallback_queue_does_not_break_the_fetch(self, monkeypatch):
        self._seed(600)
        monkeypatch.setattr(_mw.router, "background_tickers", MagicMock(side_effect=RuntimeError("db locked")))
        self._yahoo_down()
        assert self.queued == [] and _read_cache(self.TICKER)["price"] == 99.0

    @pytest.mark.parametrize("wait_seconds, asked", [(None, 0), (5, 1)], ids=["poll", "caller that waits"])
    def test_only_a_caller_that_waits_asks_yahoo_again_within_the_back_off(self, wait_seconds, asked):
        self._seed(600)
        self._yahoo_down()
        with patch("markets.market_pulse_write._download_frames", return_value=({}, {}, set())) as download, \
             patch("markets.market_pulse_write.yahoo_engine.get_single_ticker_history", return_value=None), \
             patch("markets.market_pulse_write.notification_engine.notify"):
            _mw.fetch_and_save_pulse([self.TICKER], wait_seconds=wait_seconds)
        assert download.call_args[0][0] == [self.TICKER] * asked

    def test_one_failed_yahoo_call_is_not_an_outage(self, monkeypatch):
        monkeypatch.setattr(_mw, "load_config", lambda: {"UI_PREFERENCES": {"REFRESH_RATE": 60}})
        self._seed(70)
        _mw._request_fallback_quotes([self.TICKER])
        self.queued.pop()()
        assert self.asked == [] and _mw._fallback_round_at is None

    @pytest.mark.parametrize("premarket", [False, True], ids=["after the close", "before the open"])
    def test_outside_the_regular_session_no_listing_is_asked_for_however_old_its_price(self, premarket):
        self.open, self.premarket = False, premarket
        self._seed(3 * 86400)
        _mw._request_fallback_quotes([self.TICKER])
        self.queued.pop()()
        assert self.asked == [] and _read_cache(self.TICKER)["price"] == 99.0

    @pytest.mark.parametrize("opened_ago, asked", [(30, False), (_mw.DATA_SOURCE_QUOTE_OPEN_GRACE_SECONDS - 10, False),
                                                   (_mw.DATA_SOURCE_QUOTE_OPEN_GRACE_SECONDS + 10, True)])
    def test_a_listing_waits_for_the_delayed_source_to_pass_the_open(self, opened_ago, asked):
        self.opened_ago = opened_ago
        self._seed(16 * 3600)
        _mw._request_fallback_quotes([self.TICKER])
        self.queued.pop()()
        assert self.asked == ([[self.TICKER]] if asked else [])
        assert _read_cache(self.TICKER)["price"] == (101.0 if asked else 99.0)

    def test_a_round_the_close_overtakes_writes_nothing(self, monkeypatch):
        self._seed(600)

        def answer_after_the_close(dataset, tickers):
            self.open = False
            return self._answer(dataset, tickers)

        monkeypatch.setattr(_mw.router, "get_background", answer_after_the_close)
        _mw._request_fallback_quotes([self.TICKER])
        self.queued.pop()()
        assert self.asked == [[self.TICKER]]
        assert _read_cache(self.TICKER)["price"] == 99.0 and _provenance_rows(self.TICKER) == {}

    def test_a_yahoo_quote_written_during_the_round_is_kept(self, monkeypatch):
        self._seed(600)

        def answer_late(dataset, tickers):
            _mw.upsert_live_price(self.TICKER, self.TICKER, 105.0, 100.0)
            return self._answer(dataset, tickers)

        monkeypatch.setattr(_mw.router, "get_background", answer_late)
        _mw._request_fallback_quotes([self.TICKER])
        self.queued.pop()()
        assert _read_cache(self.TICKER)["price"] == 105.0 and _provenance_rows(self.TICKER) == {}

    def test_a_future_is_judged_on_its_own_session_and_moved_onto_yahoos_contract(self, monkeypatch):
        self.open = False  # NYSE shut: futures still trade
        self.TICKER = "ES=F"
        self.answers = {"ES=F": 101.0}
        monkeypatch.setattr(_mw, "quote_session_floor", lambda ticker: (True, 0.0))
        _clear_cache(self.TICKER)
        _seed_cache(self.TICKER, price=99.0, last_updated=datetime.now(timezone.utc).timestamp() - 600)
        conn = _conn()
        conn.execute("UPDATE market_pulse_cache SET change_pts = 1.0 WHERE ticker = ?", (self.TICKER,))
        conn.commit()
        conn.close()
        _mw._request_fallback_quotes([self.TICKER])
        self.queued.pop()()
        row = _read_cache(self.TICKER)
        assert row["price"] == pytest.approx(98.98)
        assert row["change_pct"] == pytest.approx(1.0) and _provenance_rows(self.TICKER)["price"] == "finviz"

    def test_a_future_shown_converted_only_keeps_yahoos_price_when_no_ratio_can_be_measured(self, monkeypatch):
        self.TICKER = "NIY=F"
        self.answers = {"NIY=F": 101.0}
        monkeypatch.setattr(_mw, "quote_session_floor", lambda ticker: (True, 0.0))
        _clear_cache(self.TICKER)
        self._seed(2 * 3600)
        _mw._request_fallback_quotes([self.TICKER])
        self.queued.pop()()
        assert self.asked == [["NIY=F"]]
        assert _read_cache(self.TICKER)["price"] == 99.0 and _provenance_rows(self.TICKER) == {}

    @pytest.mark.parametrize("age, expected", [(900, 98.0), (7200, 99.0)])
    def test_the_hourly_yahoo_price_of_a_future_is_the_last_stand_in(self, monkeypatch, age, expected):
        """Stored with its own time and without a change, and never over a newer price."""
        self.TICKER, traded_at = "ES=F", int(time.time()) - age
        self.answers = {}
        monkeypatch.setattr(_mw, "quote_session_floor", lambda ticker: (True, 0.0))
        monkeypatch.setattr(_mw.yahoo_engine, "get_quote_snapshot", lambda ticker: {"regular_price": 98.0, "regular_market_time": traded_at})
        _clear_cache(self.TICKER)
        self._seed(3600)
        _mw._request_fallback_quotes([self.TICKER])
        self.queued.pop()()
        row = _read_cache(self.TICKER)
        assert row["price"] == expected
        if age == 900:
            assert (row["last_updated"], row["regular_quote_time"], row["change_pct"], row["change_pts"]) == (traded_at, traded_at, None, None)

    def test_a_stand_in_tile_price_never_becomes_the_rate_that_values_holdings(self):
        self.TICKER = "AUDUSD=X"
        _clear_cache(self.TICKER)
        _mw.upsert_live_price(self.TICKER, self.TICKER, 0.65, 0.64, source="finviz")
        assert _read_cache(self.TICKER)["price"] == 0.65 and _read_cache(self.TICKER)["fx_rate"] is None
        _mw.upsert_live_price(self.TICKER, self.TICKER, 0.66, 0.64)
        assert _read_cache(self.TICKER)["fx_rate"] == 0.66

    def test_an_implausible_move_is_not_written(self):
        self.answers[self.TICKER] = 200.0
        self._seed(600)
        _mw._request_fallback_quotes([self.TICKER])
        self.queued.pop()()
        assert _read_cache(self.TICKER)["price"] == 99.0

    def test_the_next_yahoo_quote_takes_the_label_away(self):
        self._seed(600)
        _mw._request_fallback_quotes([self.TICKER])
        self.queued.pop()()
        _mw.upsert_live_price(self.TICKER, self.TICKER, 102.0, 100.0)
        assert _mp.get_all_cached_pulse()[self.TICKER]["quote_source_label"] is None


class TestNormalIntradayPath:
    """Standard equities with both daily and live 2m data available."""

    def teardown_method(self):
        _clear_cache(NORMAL_TICKER)

    def test_normal_ticker_uses_live_price(self):
        daily = _flat_daily_df([100.0, 100.5])
        live = _flat_live_df(101.75)
        p1, p2 = _pulse_patches(NORMAL_TICKER, daily, live)
        with p1, p2, patch("markets.market_pulse_write.is_exchange_open", return_value=True):
            _mw.fetch_and_save_pulse([NORMAL_TICKER])

        row = _read_cache(NORMAL_TICKER)
        assert row is not None
        assert row["price"] == pytest.approx(101.75)

    def test_normal_ticker_change_vs_prev_daily_close(self):
        """Change is live_price - daily[-2] when daily[-1] >= today and the exchange is
        confirmed still open — exchange state is mocked so this doesn't depend on the real
        wall-clock/weekend at test-run time (see TestExchangeClosedStillFormingGate)."""
        daily = _flat_daily_df([98.0, 100.0])
        live = _flat_live_df(101.0)   # change = 101 - 98 = +3.0 vs daily[-2]
        p1, p2 = _pulse_patches(NORMAL_TICKER, daily, live)
        with p1, p2, patch("markets.market_pulse_write.is_exchange_open", return_value=True):
            _mw.fetch_and_save_pulse([NORMAL_TICKER])

        row = _read_cache(NORMAL_TICKER)
        # daily[-1] date >= live date → prev_close = daily[-2] = 98.0
        assert row["change_pts"] == pytest.approx(3.0, abs=0.01)

    def test_normal_ticker_last_updated_is_recent(self):
        daily = _flat_daily_df([100.0, 101.0])
        live = _flat_live_df(101.5)

        before = datetime.now(timezone.utc).timestamp() - 5
        p1, p2 = _pulse_patches(NORMAL_TICKER, daily, live)
        with p1, p2, patch("markets.market_pulse_write.is_exchange_open", return_value=True):
            _mw.fetch_and_save_pulse([NORMAL_TICKER])

        row = _read_cache(NORMAL_TICKER)
        assert row["last_updated"] > before


class TestExchangeClosedStillFormingGate:
    """Regression (2026-07-15): fetch_and_save_pulse() is reachable at arbitrary times of day
    (age-based staleness refreshes, on-demand single-ticker fetch, HA refresh-now) rather than
    only while its ticker's exchange is confirmed open, so it must thread a real exchange-open
    signal into is_daily_bar_still_forming() the same way daily_history_writer._drop_in_progress_last_bar()
    already does — otherwise a same-UTC-day post-close refresh looks identical to a genuine
    mid-session one and prev_close is wrongly taken from daily[-2] instead of the already-final
    daily[-1]."""

    def teardown_method(self):
        _clear_cache(NORMAL_TICKER)

    def test_skips_update_entirely_when_exchange_confirmed_closed(self):
        """Regression (2026-07-17): with the exchange confirmed closed and no quote snapshot
        available, the only live-feed tick left (fetched with prepost=True) could be a pre/post
        -market price — it must never be written into price/change_pts, unlike the previous
        behavior of treating it as a valid regular-session close."""
        daily = _flat_daily_df([98.0, 100.0])
        live = _flat_live_df(101.0)
        p1, p2 = _pulse_patches(NORMAL_TICKER, daily, live)
        with p1, p2, patch("markets.market_pulse_write.is_exchange_open", return_value=False):
            _mw.fetch_and_save_pulse([NORMAL_TICKER])

        row = _read_cache(NORMAL_TICKER)
        assert row is None

    def test_uses_prev_daily_close_when_exchange_confirmed_open(self):
        daily = _flat_daily_df([98.0, 100.0])
        live = _flat_live_df(101.0)
        p1, p2 = _pulse_patches(NORMAL_TICKER, daily, live)
        with p1, p2, patch("markets.market_pulse_write.is_exchange_open", return_value=True):
            _mw.fetch_and_save_pulse([NORMAL_TICKER])

        row = _read_cache(NORMAL_TICKER)
        assert row["change_pts"] == pytest.approx(3.0, abs=0.01)


class TestFallbackFreezesOutsideRegularSession:
    """Regression (2026-07-17): when get_quote_snapshot() fails and the exchange isn't in regular
    session, fetch_and_save_pulse() must leave a ticker's price/change_pts/change_pct exactly as
    they were rather than writing a prepost=True intraday tick into those settled columns — the
    root cause of a held ticker's market_price/gain/24h-change swinging during pre/post-market."""

    def teardown_method(self):
        _clear_cache(NORMAL_TICKER)

    def test_existing_settled_price_is_preserved_not_overwritten(self):
        _seed_cache(NORMAL_TICKER, 100.0, datetime.now(timezone.utc).timestamp() - 3600)
        daily = _flat_daily_df([98.0, 100.0])
        live = _flat_live_df(115.0)  # a plausible pre/post-market tick, well away from 100.0
        p1, p2 = _pulse_patches(NORMAL_TICKER, daily, live)
        with p1, p2, patch("markets.market_pulse_write.is_exchange_open", return_value=False):
            _mw.fetch_and_save_pulse([NORMAL_TICKER])

        row = _read_cache(NORMAL_TICKER)
        assert row["price"] == pytest.approx(100.0), "Pre/post-market tick overwrote the settled price"
        assert row["change_pts"] == pytest.approx(0.0)

    def test_a_plain_us_ticker_is_not_judged_by_the_home_exchange(self):
        """In London hours before the US open the only live tick of a US ticker is a pre-market one."""
        _seed_cache(NORMAL_TICKER, 100.0, datetime.now(timezone.utc).timestamp() - 3600)
        p1, p2 = _pulse_patches(NORMAL_TICKER, _flat_daily_df([98.0, 100.0]), _flat_live_df(115.0))
        with p1, p2, patch("markets.market_pulse_write.is_exchange_open", side_effect=lambda exchange: exchange == "LSE"):
            _mw.fetch_and_save_pulse([NORMAL_TICKER])

        assert _read_cache(NORMAL_TICKER)["price"] == pytest.approx(100.0)

    def test_resumes_updating_once_regular_session_is_confirmed_open(self):
        """Same ticker, same failing snapshot — once the exchange is confirmed open again, the
        live feed is trusted again exactly as before this fix."""
        _seed_cache(NORMAL_TICKER, 100.0, datetime.now(timezone.utc).timestamp() - 3600)
        daily = _flat_daily_df([98.0, 100.0])
        live = _flat_live_df(101.0)
        p1, p2 = _pulse_patches(NORMAL_TICKER, daily, live)
        with p1, p2, patch("markets.market_pulse_write.is_exchange_open", return_value=True):
            _mw.fetch_and_save_pulse([NORMAL_TICKER])

        row = _read_cache(NORMAL_TICKER)
        assert row["price"] == pytest.approx(101.0)


class TestReportedWindowGatesLiveFeedFallback:
    """FX, futures and rates have no exchange session: with the quote snapshot unavailable, the Yahoo-reported window decides both whether the live tick is a regular-session price and whether today's daily bar is still forming."""

    FX_TICKER = "_PULSE_TEST_FX=X"

    @pytest.fixture(autouse=True)
    def _session(self):
        from markets import market_session_helpers

        market_session_helpers._instrument_sessions[self.FX_TICKER] = {
            "tz": "Europe/London", "regular_end": "23:59", "updated_at": datetime.now(timezone.utc).timestamp(),
        }
        yield
        market_session_helpers._instrument_sessions.pop(self.FX_TICKER, None)
        _clear_cache(self.FX_TICKER)

    def _run(self, *, window_open, bar_forming, exchange_open):
        daily = _flat_daily_df([98.0, 100.0])
        live = _flat_live_df(101.0)
        p1, p2 = _pulse_patches(self.FX_TICKER, daily, live)
        with p1, p2, \
             patch("markets.market_pulse_write.reported_window_open", return_value=window_open), \
             patch("markets.market_pulse_write.reported_bar_still_forming", return_value=bar_forming), \
             patch("markets.market_pulse_write.is_exchange_open", return_value=exchange_open):
            _mw.fetch_and_save_pulse([self.FX_TICKER])
        return _read_cache(self.FX_TICKER)

    def test_exchange_state_is_ignored_while_the_window_is_open(self):
        row = self._run(window_open=True, bar_forming=False, exchange_open=False)
        assert row["price"] == pytest.approx(101.0)

    def test_update_is_skipped_once_the_window_has_ended(self):
        assert self._run(window_open=False, bar_forming=False, exchange_open=True) is None

    def test_prev_close_skips_a_bar_the_window_says_is_forming(self):
        row = self._run(window_open=True, bar_forming=True, exchange_open=False)
        assert row["change_pts"] == pytest.approx(3.0, abs=0.01)

    def test_prev_close_is_the_last_bar_once_the_window_says_it_is_final(self):
        row = self._run(window_open=True, bar_forming=False, exchange_open=False)
        assert row["change_pts"] == pytest.approx(1.0, abs=0.01)


class TestQuoteSnapshotSessionTagging:
    """fetch_and_save_pulse() must source price/change_pts/change_pct purely from Yahoo's own
    regularMarketPrice/regularMarketChange* fields when its quote snapshot is available — never
    an extended-hours tick — and populate the separate extended_* columns only when Yahoo's own
    marketState says a pre/post session is genuinely active. This is the core regression
    coverage for never mixing closing price with pre/post-market data in the same column."""

    def teardown_method(self):
        _clear_cache(NORMAL_TICKER, "^GSPC")

    def test_regular_session_writes_pure_regular_price_no_extended(self):
        daily = _flat_daily_df([100.0, 100.5])
        live = _flat_live_df(101.0)
        snap = _snapshot(101.0, regular_change=0.5, regular_change_pct=0.5, market_state="REGULAR")
        p1, p2 = _pulse_patches(NORMAL_TICKER, daily, live)
        with p1, p2, patch("markets.market_pulse_write.yahoo_engine.get_quote_snapshot", return_value=snap):
            _mw.fetch_and_save_pulse([NORMAL_TICKER])

        row = _read_cache(NORMAL_TICKER)
        assert row["price"] == pytest.approx(101.0)
        assert row["change_pct"] == pytest.approx(0.5)
        assert row["market_state"] == "REGULAR"
        assert row["extended_price"] is None
        assert row["extended_session"] is None

    def test_pre_market_tick_never_contaminates_regular_price_column(self):
        daily = _flat_daily_df([100.0, 100.5])
        live = _flat_live_df(101.5)  # would have been misread as "the price" before this fix
        snap = _snapshot(
            100.5, regular_change=0.0, regular_change_pct=0.0, market_state="PRE",
            pre_price=101.5, pre_change=1.0, pre_change_pct=1.0,
        )
        p1, p2 = _pulse_patches(NORMAL_TICKER, daily, live)
        with p1, p2, patch("markets.market_pulse_write.yahoo_engine.get_quote_snapshot", return_value=snap):
            _mw.fetch_and_save_pulse([NORMAL_TICKER])

        row = _read_cache(NORMAL_TICKER)
        assert row["price"] == pytest.approx(100.5), "Pre-market tick leaked into the regular price column"
        assert row["change_pct"] == pytest.approx(0.0)
        assert row["extended_price"] == pytest.approx(101.5)
        assert row["extended_change_pct"] == pytest.approx(1.0 / 100.5 * 100)
        assert row["extended_session"] == "pre"

    def test_pre_market_tick_time_is_stored_with_the_tick(self):
        daily = _flat_daily_df([100.0, 100.5])
        live = _flat_live_df(101.5)
        snap = _snapshot(
            100.5, regular_change=0.0, regular_change_pct=0.0, market_state="PRE",
            pre_price=101.5, pre_change=1.0, pre_change_pct=1.0, pre_time=1795174200.0, post_time=1795000000.0,
        )
        p1, p2 = _pulse_patches(NORMAL_TICKER, daily, live)
        with p1, p2, patch("markets.market_pulse_write.yahoo_engine.get_quote_snapshot", return_value=snap):
            _mw.fetch_and_save_pulse([NORMAL_TICKER])

        assert _read_cache(NORMAL_TICKER)["extended_quote_time"] == 1795174200.0

    def test_snapshot_regular_market_time_is_stored_apart_from_the_fetch_time(self):
        daily = _flat_daily_df([100.0, 100.5])
        live = _flat_live_df(101.0)
        snap = _snapshot(101.0, regular_change=0.5, regular_change_pct=0.5, market_state="CLOSED", regular_time=1795174200.0)
        p1, p2 = _pulse_patches(NORMAL_TICKER, daily, live)
        with p1, p2, patch("markets.market_pulse_write.yahoo_engine.get_quote_snapshot", return_value=snap):
            _mw.fetch_and_save_pulse([NORMAL_TICKER])
        row = _read_cache(NORMAL_TICKER)
        assert row["regular_quote_time"] == 1795174200.0
        assert row["last_updated"] != 1795174200.0

    def test_snapshot_without_a_regular_market_time_stores_null(self):
        daily = _flat_daily_df([100.0, 100.5])
        live = _flat_live_df(101.0)
        snap = _snapshot(101.0, regular_change=0.5, regular_change_pct=0.5, market_state="REGULAR")
        p1, p2 = _pulse_patches(NORMAL_TICKER, daily, live)
        with p1, p2, patch("markets.market_pulse_write.yahoo_engine.get_quote_snapshot", return_value=snap):
            _mw.fetch_and_save_pulse([NORMAL_TICKER])
        assert _read_cache(NORMAL_TICKER)["regular_quote_time"] is None

    def test_live_feed_fallback_stores_the_last_intraday_bar_time(self):
        daily = _flat_daily_df([100.0, 100.5])
        live = _flat_live_df(101.75)
        p1, p2 = _pulse_patches(NORMAL_TICKER, daily, live)
        with p1, p2, patch("markets.market_pulse_write.is_exchange_open", return_value=True):
            _mw.fetch_and_save_pulse([NORMAL_TICKER])
        assert _read_cache(NORMAL_TICKER)["regular_quote_time"] == live.index[-1].timestamp()

    def test_extended_tick_without_a_time_stores_null_never_the_fetch_time(self):
        daily = _flat_daily_df([100.0, 102.0])
        live = _flat_live_df(101.0)
        snap = _snapshot(
            102.0, regular_change=2.0, regular_change_pct=2.0, market_state="POST",
            post_price=101.0, post_change=-1.0, post_change_pct=-0.98,
        )
        p1, p2 = _pulse_patches(NORMAL_TICKER, daily, live)
        with p1, p2, patch("markets.market_pulse_write.yahoo_engine.get_quote_snapshot", return_value=snap):
            _mw.fetch_and_save_pulse([NORMAL_TICKER])

        row = _read_cache(NORMAL_TICKER)
        assert row["extended_session"] == "post" and row["extended_quote_time"] is None

    def test_a_regular_refresh_clears_the_tick_time_with_the_rest_of_the_tick(self):
        daily = _flat_daily_df([100.0, 100.5])
        live = _flat_live_df(101.0)
        pre = _snapshot(100.5, regular_change=0.0, regular_change_pct=0.0, market_state="PRE",
                        pre_price=101.5, pre_change=1.0, pre_change_pct=1.0, pre_time=1795174200.0)
        regular = _snapshot(101.0, regular_change=0.5, regular_change_pct=0.5, market_state="REGULAR", pre_time=1795174200.0)
        for snap in (pre, regular):
            p1, p2 = _pulse_patches(NORMAL_TICKER, daily, live)
            with p1, p2, patch("markets.market_pulse_write.yahoo_engine.get_quote_snapshot", return_value=snap):
                _mw.fetch_and_save_pulse([NORMAL_TICKER])

        row = _read_cache(NORMAL_TICKER)
        assert row["extended_price"] is None and row["extended_quote_time"] is None

    def test_post_market_tick_never_contaminates_regular_price_column(self):
        daily = _flat_daily_df([100.0, 102.0])
        live = _flat_live_df(101.0)
        snap = _snapshot(
            102.0, regular_change=2.0, regular_change_pct=2.0, market_state="POST",
            post_price=101.0, post_change=-1.0, post_change_pct=-0.98,
        )
        p1, p2 = _pulse_patches(NORMAL_TICKER, daily, live)
        with p1, p2, patch("markets.market_pulse_write.yahoo_engine.get_quote_snapshot", return_value=snap):
            _mw.fetch_and_save_pulse([NORMAL_TICKER])

        row = _read_cache(NORMAL_TICKER)
        assert row["price"] == pytest.approx(102.0), "After-hours tick leaked into the regular price column"
        assert row["change_pct"] == pytest.approx(2.0)
        assert row["extended_price"] == pytest.approx(101.0)
        assert row["extended_session"] == "post"

    def test_closed_state_clears_extended_even_if_stale_fields_present(self):
        """Yahoo can carry a stale postMarketPrice into a CLOSED payload — must never surface it."""
        daily = _flat_daily_df([100.0, 100.5])
        live = _flat_live_df(101.0)
        snap = _snapshot(
            100.5, regular_change=0.5, regular_change_pct=0.5, market_state="CLOSED",
            post_price=99.0, post_change=-1.5, post_change_pct=-1.5,
        )
        p1, p2 = _pulse_patches(NORMAL_TICKER, daily, live)
        with p1, p2, patch("markets.market_pulse_write.yahoo_engine.get_quote_snapshot", return_value=snap):
            _mw.fetch_and_save_pulse([NORMAL_TICKER])

        row = _read_cache(NORMAL_TICKER)
        assert row["extended_price"] is None
        assert row["extended_session"] is None

    def test_market_state_written_for_any_ticker_not_just_proxies(self):
        daily = _flat_daily_df([100.0, 100.5])
        live = _flat_live_df(101.0)
        snap = _snapshot(101.0, regular_change=1.0, regular_change_pct=1.0, market_state="REGULAR")
        p1, p2 = _pulse_patches(NORMAL_TICKER, daily, live)
        with p1, p2, patch("markets.market_pulse_write.yahoo_engine.get_quote_snapshot", return_value=snap):
            _mw.fetch_and_save_pulse([NORMAL_TICKER])

        row = _read_cache(NORMAL_TICKER)
        assert row["market_state"] == "REGULAR"

    def test_price_refresh_preserves_previously_written_market_state_on_snapshot_failure(self):
        """Regression: a transient quote-snapshot failure on a later refresh must not wipe a
        previously-known market_state back to NULL."""
        daily = _flat_daily_df([100.0, 100.5])
        live = _flat_live_df(101.0)
        snap = _snapshot(101.0, regular_change=1.0, regular_change_pct=1.0, market_state="REGULAR")
        p1, p2 = _pulse_patches("^GSPC", daily, live)
        with p1, p2, patch("markets.market_pulse_write.yahoo_engine.get_quote_snapshot", return_value=snap):
            _mw.fetch_and_save_pulse(["^GSPC"])

        # Second refresh: the quote snapshot itself is unavailable this time. The fallback path
        # re-checks is_exchange_open(), which vetoes on a real exchange holiday/weekend first —
        # patched here so this test exercises the cached-REGULAR-state fallback it's named for,
        # independent of what real calendar day the suite happens to run on.
        daily2 = _flat_daily_df([100.5, 102.0])
        live2 = _flat_live_df(102.5)
        p3, p4 = _pulse_patches("^GSPC", daily2, live2)
        with p3, p4, patch("markets.market_pulse_write.yahoo_engine.get_quote_snapshot", return_value=None), \
             patch("markets.market_session_helpers.is_exchange_holiday", return_value=False):
            _mw.fetch_and_save_pulse(["^GSPC"])

        row = _read_cache("^GSPC")
        assert row["price"] == pytest.approx(102.5)
        assert row["market_state"] == "REGULAR"


class TestImplausibleQuoteGuard:
    def teardown_method(self):
        _clear_cache(NORMAL_TICKER)

    def test_tripped_guard_skips_the_write_and_logs_the_snapshot_and_parquet_fields(self, caplog):
        daily = _flat_daily_df([100.0, 101.0])
        snap = _snapshot(
            171.4, regular_change=70.4, regular_change_pct=69.7, market_state="CLOSED",
            regular_previous_close=101.0,
        )
        p1, p2 = _pulse_patches(NORMAL_TICKER, daily, pd.DataFrame())
        with p1, p2, patch("markets.market_pulse_write.yahoo_engine.get_quote_snapshot", return_value=snap), \
             caplog.at_level("WARNING", logger="markets.market_pulse_write"):
            _mw.fetch_and_save_pulse([NORMAL_TICKER])

        assert _read_cache(NORMAL_TICKER) is None
        message = next(r.getMessage() for r in caplog.records if "implausible daily change" in r.getMessage())
        assert "69.7%" in message
        assert "price=171.4" in message and "change=70.4" in message
        assert "regular_previous_close=101.0" in message and "market_state=CLOSED" in message
        assert "101.0" in message.split("daily_closes=")[1] and "100.0" in message.split("daily_closes=")[1]

    def test_fallback_quote_logs_no_previous_close(self, caplog):
        daily = _flat_daily_df([100.0, 160.0])
        p1, p2 = _pulse_patches(NORMAL_TICKER, daily, pd.DataFrame())
        with p1, p2, caplog.at_level("WARNING", logger="markets.market_pulse_write"):
            _mw.fetch_and_save_pulse([NORMAL_TICKER])

        assert _read_cache(NORMAL_TICKER) is None
        assert "regular_previous_close=None" in caplog.text

    @pytest.mark.parametrize("ticker", ["^VIX", "^GSPC"])
    def test_index_ticker_with_a_real_large_move_is_written(self, ticker, caplog):
        daily = _flat_daily_df([16.61, 28.18])
        snap = _snapshot(
            28.18, regular_change=11.57, regular_change_pct=69.66, market_state="CLOSED",
            regular_previous_close=16.61,
        )
        p1, p2 = _pulse_patches(ticker, daily, pd.DataFrame())
        try:
            with p1, p2, patch("markets.market_pulse_write.yahoo_engine.get_quote_snapshot", return_value=snap), \
                 caplog.at_level("WARNING", logger="markets.market_pulse_write"):
                _mw.fetch_and_save_pulse([ticker])

            row = _read_cache(ticker)
            assert row["price"] == pytest.approx(28.18)
            assert row["change_pct"] == pytest.approx(69.66)
            assert "implausible" not in caplog.text
        finally:
            _clear_cache(ticker)

    def test_plausible_quote_is_written_without_a_warning(self, caplog):
        daily = _flat_daily_df([100.0, 101.0])
        snap = _snapshot(
            102.0, regular_change=1.0, regular_change_pct=0.99, market_state="REGULAR",
            regular_previous_close=101.0,
        )
        p1, p2 = _pulse_patches(NORMAL_TICKER, daily, pd.DataFrame())
        with p1, p2, patch("markets.market_pulse_write.yahoo_engine.get_quote_snapshot", return_value=snap), \
             caplog.at_level("WARNING", logger="markets.market_pulse_write"):
            _mw.fetch_and_save_pulse([NORMAL_TICKER])

        assert _read_cache(NORMAL_TICKER)["price"] == pytest.approx(102.0)
        assert "implausible" not in caplog.text


class TestContradictoryChangeFields:
    """Yahoo's regularMarketChange/ChangePercent are replaced only when the change is the negative of the previous close."""

    def teardown_method(self):
        _clear_cache(NORMAL_TICKER)

    def test_contradicting_fields_are_recomputed_and_the_quote_is_written(self, caplog):
        daily = _flat_daily_df([19.92, 19.46])
        snap = _snapshot(
            19.46, regular_change=-19.92, regular_change_pct=-50.6, market_state="POSTPOST",
            regular_previous_close=19.92,
        )
        p1, p2 = _pulse_patches(NORMAL_TICKER, daily, pd.DataFrame())
        with p1, p2, patch("markets.market_pulse_write.yahoo_engine.get_quote_snapshot", return_value=snap), \
             caplog.at_level("WARNING"):
            _mw.fetch_and_save_pulse([NORMAL_TICKER])

        row = _read_cache(NORMAL_TICKER)
        assert row["price"] == pytest.approx(19.46)
        assert row["change_pts"] == pytest.approx(-0.46)
        assert row["change_pct"] == pytest.approx(-2.309, abs=1e-3)
        assert "is the negative of its previous close" in caplog.text
        assert "implausible" not in caplog.text

    def test_a_stale_previous_close_keeps_yahoos_own_change_fields(self, caplog):
        daily = _flat_daily_df([9029.7, 9129.0])
        snap = _snapshot(
            9153.2, regular_change=24.2, regular_change_pct=0.2651, market_state="CLOSED",
            regular_previous_close=9029.7,
        )
        p1, p2 = _pulse_patches(NORMAL_TICKER, daily, pd.DataFrame())
        with p1, p2, patch("markets.market_pulse_write.yahoo_engine.get_quote_snapshot", return_value=snap), \
             caplog.at_level("WARNING"):
            _mw.fetch_and_save_pulse([NORMAL_TICKER])

        row = _read_cache(NORMAL_TICKER)
        assert row["change_pts"] == pytest.approx(24.2)
        assert row["change_pct"] == pytest.approx(0.2651)
        assert "negative of its previous close" not in caplog.text

    def test_a_consistent_large_move_is_still_skipped_by_the_guard(self):
        daily = _flat_daily_df([100.0, 101.0])
        snap = _snapshot(171.4, regular_change=70.4, regular_change_pct=69.7, market_state="CLOSED", regular_previous_close=101.0)
        p1, p2 = _pulse_patches(NORMAL_TICKER, daily, pd.DataFrame())
        with p1, p2, patch("markets.market_pulse_write.yahoo_engine.get_quote_snapshot", return_value=snap):
            _mw.fetch_and_save_pulse([NORMAL_TICKER])

        assert _read_cache(NORMAL_TICKER) is None


class TestRegularChangeFromSnapshot:
    def _change(self, **fields):
        from markets.market_session_helpers import regular_change_from_snapshot
        return regular_change_from_snapshot({"regular_price": 102.0, "regular_previous_close": 100.0, **fields})

    def test_yahoo_fields_inside_the_tolerance_are_kept(self):
        assert self._change(regular_change=2.01, regular_change_pct=2.01) == (2.01, 2.01)

    def test_fields_outside_the_tolerance_are_derived(self):
        change, pct = self._change(regular_change=-100.0, regular_change_pct=-50.0)
        assert (change, pct) == (pytest.approx(2.0), pytest.approx(2.0))

    def test_a_previous_close_that_disagrees_with_yahoos_change_is_not_trusted(self, caplog):
        with caplog.at_level("WARNING"):
            assert self._change(regular_change=0.27, regular_change_pct=0.27) == (0.27, 0.27)
        assert caplog.text == ""

    def test_a_change_pct_that_disagrees_alone_is_left_to_yahoo(self):
        assert self._change(regular_change=2.0, regular_change_pct=-50.0) == (2.0, -50.0)

    @pytest.mark.parametrize("change, derived", [(-99.8, True), (-99.0, False)])
    def test_the_negated_previous_close_is_matched_within_the_tolerance(self, change, derived):
        result = self._change(regular_change=change, regular_change_pct=-50.0)
        assert (result == (pytest.approx(2.0), pytest.approx(2.0))) is derived

    def test_missing_fields_are_derived_from_the_previous_close(self):
        change, pct = self._change(regular_change=None, regular_change_pct=None)
        assert (change, pct) == (pytest.approx(2.0), pytest.approx(2.0))

    @pytest.mark.parametrize("prev", [None, 0, float("nan")])
    def test_without_a_usable_previous_close_yahoo_fields_are_kept(self, prev):
        assert self._change(regular_previous_close=prev, regular_change=-100.0, regular_change_pct=-50.0) == (-100.0, -50.0)

    def test_without_fields_or_previous_close_it_is_none(self):
        assert self._change(regular_previous_close=None, regular_change=None, regular_change_pct=None) is None


class TestFallbackSingleHistory:
    """Mutual fund real-world path: get_price_history empty, get_single_ticker_history fallback must compute correct change."""

    def teardown_method(self):
        _clear_cache(MUTUAL_FUND)

    def test_fallback_writes_correct_change_when_daily_download_fails(self):
        """get_price_history empty + get_single_ticker_history returns data → change computed."""
        fallback_df = _flat_daily_df([100.0, 103.0])
        with (
            patch("markets.market_pulse_write.yahoo_engine.get_price_history", return_value={}),
            patch("markets.market_pulse_write.yahoo_engine.get_intraday", return_value={}),
            patch("markets.market_pulse_write.yahoo_engine.get_single_ticker_history", return_value=fallback_df),
        ):
            _mw.fetch_and_save_pulse([MUTUAL_FUND])

        row = _read_cache(MUTUAL_FUND)
        assert row is not None
        assert row["price"] == pytest.approx(103.0)
        assert row["change_pts"] == pytest.approx(3.0, abs=0.01)
        assert row["change_pct"] == pytest.approx(3.0, abs=0.01)
        assert row["is_positive"] == 1

    def test_fallback_stamps_last_updated(self):
        """Fallback must stamp last_updated so the ticker is not stuck permanently stale."""
        fallback_df = _flat_daily_df([100.0, 102.0])
        before = datetime.now(timezone.utc).timestamp() - 5
        with (
            patch("markets.market_pulse_write.yahoo_engine.get_price_history", return_value={}),
            patch("markets.market_pulse_write.yahoo_engine.get_intraday", return_value={}),
            patch("markets.market_pulse_write.yahoo_engine.get_single_ticker_history", return_value=fallback_df),
        ):
            _mw.fetch_and_save_pulse([MUTUAL_FUND])

        row = _read_cache(MUTUAL_FUND)
        assert row["last_updated"] > before

    def test_fallback_negative_change(self):
        fallback_df = _flat_daily_df([105.0, 102.0])
        with (
            patch("markets.market_pulse_write.yahoo_engine.get_price_history", return_value={}),
            patch("markets.market_pulse_write.yahoo_engine.get_intraday", return_value={}),
            patch("markets.market_pulse_write.yahoo_engine.get_single_ticker_history", return_value=fallback_df),
        ):
            _mw.fetch_and_save_pulse([MUTUAL_FUND])

        row = _read_cache(MUTUAL_FUND)
        assert row["change_pts"] == pytest.approx(-3.0, abs=0.01)
        assert row["is_positive"] == 0

    def test_fallback_not_invoked_for_index_tickers(self):
        """Index tickers must skip the single-ticker fallback entirely."""
        index_ticker = "^FTSE"
        _clear_cache(index_ticker)
        with (
            patch("markets.market_pulse_write.yahoo_engine.get_price_history", return_value={}),
            patch("markets.market_pulse_write.yahoo_engine.get_intraday", return_value={}),
            patch("markets.market_pulse_write.yahoo_engine.get_single_ticker_history") as mock_single,
        ):
            _mw.fetch_and_save_pulse([index_ticker])

        mock_single.assert_not_called()
        _clear_cache(index_ticker)


class TestStaleDailyHistoryFallback:
    """Yahoo's chart-history endpoint can silently truncate the requested window for some
    symbols (e.g. ^KS200 returning only 2 rows dated days before the live feed) — fetch_and_save_pulse
    must fall back to the quoteSummary endpoint's own previousClose rather than computing change_pct
    against a stale/wrong daily row."""

    TICKER = "_STALE_DAILY_TEST"

    def teardown_method(self):
        _clear_cache(self.TICKER)

    def _stale_daily_and_live(self):
        stale_daily = pd.DataFrame(
            {"Close": [1219.62, 1299.30], "High": [1304.45, 1308.19], "Low": [1213.66, 1176.04],
             "Open": [1269.77, 1235.20], "Volume": [181300000, 156700000]},
            index=pd.to_datetime(["2026-07-02", "2026-07-03"]),
        )
        live = pd.DataFrame(
            {"Close": [1158.37], "High": [1162.11], "Low": [1155.00], "Open": [1160.00], "Volume": [1000]},
            index=pd.to_datetime(["2026-07-08 06:30:00"]),
        )
        return stale_daily, live

    def test_falls_back_to_info_previous_close_when_daily_history_is_stale(self):
        stale_daily, live = self._stale_daily_and_live()
        p1, p2 = _pulse_patches(self.TICKER, stale_daily, live)
        with p1, p2, \
             patch("markets.market_pulse_write.is_exchange_open", return_value=True), \
             patch("markets.market_pulse_write.yahoo_engine.get_ticker_info", return_value={"regularMarketPreviousClose": 1225.57}):
            _mw.fetch_and_save_pulse([self.TICKER])

        row = _read_cache(self.TICKER)
        assert row["price"] == pytest.approx(1158.37)
        assert row["change_pct"] == pytest.approx(-5.483, abs=0.01)

    def test_does_not_fall_back_when_daily_history_is_fresh(self):
        """Normal case (daily and live feeds within a few days of each other) must not call get_ticker_info."""
        daily = _flat_daily_df([100.0, 100.5])
        live = _flat_live_df(101.0)
        p1, p2 = _pulse_patches(self.TICKER, daily, live)
        with p1, p2, \
             patch("markets.market_pulse_write.is_exchange_open", return_value=True), \
             patch("markets.market_pulse_write.yahoo_engine.get_ticker_info") as mock_info:
            _mw.fetch_and_save_pulse([self.TICKER])
        mock_info.assert_not_called()

    def test_missing_info_previous_close_does_not_crash(self):
        """If the .info fallback also can't help, the ticker must still be written (no crash)."""
        stale_daily, live = self._stale_daily_and_live()
        p1, p2 = _pulse_patches(self.TICKER, stale_daily, live)
        with p1, p2, \
             patch("markets.market_pulse_write.is_exchange_open", return_value=True), \
             patch("markets.market_pulse_write.yahoo_engine.get_ticker_info", return_value=None):
            _mw.fetch_and_save_pulse([self.TICKER])

        row = _read_cache(self.TICKER)
        assert row["price"] == pytest.approx(1158.37)

    def test_falls_back_when_daily_feed_has_caught_up_but_still_has_a_gap(self):
        """Regression: even once Yahoo's daily feed re-includes "today" as its last row, the row
        actually used as prev_close (the still-forming branch's t_daily[-2]) can still be several
        sessions further back if rows were dropped out of the middle of the window — checking
        only the feed's own last date isn't enough. Found 2026-07-09 on ^KS200: the first fix
        (comparing only last dates) stopped catching this once Yahoo's feed "caught up"."""
        today_bday = _today_ts()
        old_bday = today_bday - pd.Timedelta(days=8)
        daily = pd.DataFrame(
            {"Close": [1299.30, 1171.43], "High": [1308.19, 1175.0], "Low": [1176.04, 1168.0],
             "Open": [1235.20, 1170.0], "Volume": [156700000, 150000000]},
            index=[old_bday, today_bday],
        )
        live = pd.DataFrame(
            {"Close": [1171.43], "High": [1171.87], "Low": [1170.0], "Open": [1171.0], "Volume": [1000]},
            index=[today_bday + pd.Timedelta(hours=6)],
        )
        p1, p2 = _pulse_patches(self.TICKER, daily, live)
        with p1, p2, \
             patch("markets.market_pulse_write.is_exchange_open", return_value=True), \
             patch("markets.market_pulse_write.yahoo_engine.get_ticker_info", return_value={"regularMarketPreviousClose": 1158.37}):
            _mw.fetch_and_save_pulse([self.TICKER])

        row = _read_cache(self.TICKER)
        assert row["price"] == pytest.approx(1171.43)
        assert row["change_pct"] == pytest.approx(1.127, abs=0.01)


class TestWriteLockNotHeldDuringFetch:
    """A ticker's Yahoo calls must run with no write transaction of the pulse writer open, or every other writer waits for the whole batch."""

    TICKERS = ["_PULSE_LOCK_A", "_PULSE_LOCK_B", "_PULSE_LOCK_C"]

    def teardown_method(self):
        _clear_cache(*self.TICKERS)

    def test_no_pulse_write_transaction_is_open_while_a_quote_is_fetched(self):
        held_during_fetch = []

        def fetch_snapshot(ticker):
            held_during_fetch.append(
                [e["caller"] for e in list(_connection_layer._open_writes.values()) if e["caller"].startswith("markets.market_pulse_write.py")]
            )
            return _snapshot(101.0, regular_change=1.0, regular_change_pct=1.0, market_state="REGULAR")

        daily = {t: _flat_daily_df([100.0, 101.0]) for t in self.TICKERS}
        with patch("markets.market_pulse_write.yahoo_engine.get_price_history", return_value=daily), \
             patch("markets.market_pulse_write.yahoo_engine.get_intraday", return_value={}), \
             patch("markets.market_pulse_write.yahoo_engine.get_quote_snapshot", side_effect=fetch_snapshot):
            _mw.fetch_and_save_pulse(self.TICKERS)

        assert len(held_during_fetch) == len(self.TICKERS)
        assert held_during_fetch == [[]] * len(self.TICKERS)
        for ticker in self.TICKERS:
            assert _read_cache(ticker)["price"] == pytest.approx(101.0)


class TestUpsertLivePrice:
    """upsert_live_price(): shares a price another engine already fetched, without a new Yahoo call."""

    TICKER = "_PULSE_UPSERT_TEST"

    def setup_method(self):
        _clear_cache(self.TICKER)

    def teardown_method(self):
        _clear_cache(self.TICKER)

    def test_writes_correct_row_for_a_gain(self):
        _mw.upsert_live_price(self.TICKER, "Test Co", 110.0, 100.0)
        row = _read_cache(self.TICKER)
        assert row["price"] == 110.0
        assert row["change_pts"] == pytest.approx(10.0)
        assert row["change_pct"] == pytest.approx(10.0)
        assert row["is_positive"] == 1
        assert row["name"] == "Test Co"

    def test_writes_correct_row_for_a_loss(self):
        _mw.upsert_live_price(self.TICKER, "Test Co", 90.0, 100.0)
        row = _read_cache(self.TICKER)
        assert row["change_pts"] == pytest.approx(-10.0)
        assert row["change_pct"] == pytest.approx(-10.0)
        assert row["is_positive"] == 0

    def test_none_price_is_a_noop(self):
        _mw.upsert_live_price(self.TICKER, "Test Co", None, 100.0)
        assert _read_cache(self.TICKER) is None

    def test_zero_prev_close_is_a_noop(self):
        _mw.upsert_live_price(self.TICKER, "Test Co", 100.0, 0.0)
        assert _read_cache(self.TICKER) is None

    def test_none_prev_close_is_a_noop(self):
        _mw.upsert_live_price(self.TICKER, "Test Co", 100.0, None)
        assert _read_cache(self.TICKER) is None

    def test_second_call_updates_price_but_preserves_original_name(self):
        _mw.upsert_live_price(self.TICKER, "Original Name", 100.0, 90.0)
        _mw.upsert_live_price(self.TICKER, self.TICKER, 105.0, 90.0)
        row = _read_cache(self.TICKER)
        assert row["name"] == "Original Name"
        assert row["price"] == 105.0

    def _seed_extended_tick(self):
        conn = _conn()
        conn.execute(
            "INSERT OR REPLACE INTO market_pulse_cache (ticker, name, price, change_pts, change_pct, is_positive, last_updated, "
            "extended_price, extended_change_pts, extended_change_pct, extended_session, extended_quote_time) "
            "VALUES (?, 'Test Co', 100.0, 0, 0, 1, 1.0, 101.5, 1.5, 1.5, 'pre', 1795174200.0)", (self.TICKER,))
        conn.commit()
        conn.close()

    def test_a_write_in_the_regular_session_ends_the_extended_tick(self):
        self._seed_extended_tick()
        with patch("markets.market_pulse_write.is_exchange_open", return_value=True):
            _mw.upsert_live_price(self.TICKER, "Test Co", 110.0, 100.0)
        row = _read_cache(self.TICKER)
        assert row["price"] == 110.0
        assert (row["extended_price"], row["extended_change_pts"], row["extended_change_pct"],
                row["extended_session"], row["extended_quote_time"]) == (None, None, None, None, None)

    def test_a_write_outside_the_regular_session_keeps_the_extended_tick(self):
        self._seed_extended_tick()
        with patch("markets.market_pulse_write.is_exchange_open", return_value=False):
            _mw.upsert_live_price(self.TICKER, "Test Co", 110.0, 100.0)
        row = _read_cache(self.TICKER)
        assert row["price"] == 110.0
        assert (row["extended_price"], row["extended_session"], row["extended_quote_time"]) == (101.5, "pre", 1795174200.0)

    def test_session_is_judged_on_the_tickers_own_exchange(self):
        seen = []
        with patch("markets.market_pulse_write.is_exchange_open", side_effect=lambda exchange, *a, **k: seen.append(exchange) or False):
            _mw.upsert_live_price("ZZLONDON.L", "Test Co", 110.0, 100.0)
            _mw.upsert_live_price(self.TICKER, "Test Co", 110.0, 100.0)
        _clear_cache("ZZLONDON.L")
        assert seen == ["LSE", "NYSE"]

    def test_quote_time_is_stored_when_given_and_null_when_not(self):
        _mw.upsert_live_price(self.TICKER, "Test Co", 110.0, 100.0, quote_time=1795174200.0)
        assert _read_cache(self.TICKER)["regular_quote_time"] == 1795174200.0

        _mw.upsert_live_price("_PULSE_UPSERT_NOTIME", "Test Co", 110.0, 100.0)
        try:
            assert _read_cache("_PULSE_UPSERT_NOTIME")["regular_quote_time"] is None
        finally:
            _clear_cache("_PULSE_UPSERT_NOTIME")

    def test_a_write_without_quote_time_clears_an_older_one(self):
        _mw.upsert_live_price(self.TICKER, "Test Co", 110.0, 100.0, quote_time=1795174200.0)
        _mw.upsert_live_price(self.TICKER, "Test Co", 111.0, 100.0)
        row = _read_cache(self.TICKER)
        assert row["price"] == 111.0 and row["regular_quote_time"] is None

    def test_accepts_an_existing_open_connection_without_closing_it(self):
        conn = _conn()
        _mw.upsert_live_price(self.TICKER, "Test Co", 110.0, 100.0, conn=conn)
        _mw.upsert_live_price(self.TICKER, "Test Co", 120.0, 100.0, conn=conn)
        row = conn.execute(
            "SELECT * FROM market_pulse_cache WHERE ticker = ?", (self.TICKER,)
        ).fetchone()
        assert row["price"] == 120.0
        conn.close()


def _read_sparkline(ticker: str):
    conn = _conn()
    rows = conn.execute(
        "SELECT ts, price FROM market_pulse_sparkline WHERE ticker = ? ORDER BY ts", (ticker,)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def _clear_sparkline(*tickers):
    conn = _conn()
    for t in tickers:
        conn.execute("DELETE FROM market_pulse_sparkline WHERE ticker = ?", (t,))
    conn.commit()
    conn.close()


def _multi_point_live_df(prices: list) -> pd.DataFrame:
    ref = _today_ts() + pd.Timedelta(hours=9)
    dates = [ref + pd.Timedelta(minutes=2 * i) for i in range(len(prices))]
    return pd.DataFrame(
        {"Close": prices, "High": [p * 1.005 for p in prices], "Low": [p * 0.995 for p in prices],
         "Open": prices, "Volume": [1000] * len(prices)},
        index=dates,
    )


class TestSparklineWrite:
    """fetch_and_save_pulse() must persist today's intraday points for the Markets page mini
    chart, and leave prior points untouched (not wipe them) when there's no fresh intraday data."""

    def teardown_method(self):
        _clear_cache(NORMAL_TICKER)
        _clear_sparkline(NORMAL_TICKER)

    def test_writes_sparkline_points_from_live_intraday_data(self):
        daily = _flat_daily_df([100.0, 100.5])
        live = _multi_point_live_df([100.5, 100.7, 100.9])
        p1, p2 = _pulse_patches(NORMAL_TICKER, daily, live)
        with p1, p2:
            _mw.fetch_and_save_pulse([NORMAL_TICKER])

        points = _read_sparkline(NORMAL_TICKER)
        assert len(points) == 3
        assert points[-1]["price"] == pytest.approx(100.9)

    def test_full_replace_on_each_fetch_cycle(self):
        daily = _flat_daily_df([100.0, 100.5])
        live1 = _multi_point_live_df([100.5, 100.7])
        p1, p2 = _pulse_patches(NORMAL_TICKER, daily, live1)
        with p1, p2:
            _mw.fetch_and_save_pulse([NORMAL_TICKER])
        assert len(_read_sparkline(NORMAL_TICKER)) == 2

        live2 = _multi_point_live_df([101.0, 101.2, 101.4])
        p3, p4 = _pulse_patches(NORMAL_TICKER, daily, live2)
        with p3, p4:
            _mw.fetch_and_save_pulse([NORMAL_TICKER])

        points = _read_sparkline(NORMAL_TICKER)
        assert len(points) == 3
        assert points[0]["price"] == pytest.approx(101.0)

    def test_long_series_is_thinned_but_keeps_first_and_newest_bar(self):
        prices = [100.0 + i * 0.01 for i in range(200)]
        p1, p2 = _pulse_patches(NORMAL_TICKER, _flat_daily_df([100.0, 100.5]), _multi_point_live_df(prices))
        with p1, p2:
            _mw.fetch_and_save_pulse([NORMAL_TICKER])

        points = _read_sparkline(NORMAL_TICKER)
        assert len(points) == _mw.SPARKLINE_MAX_POINTS
        assert points[0]["price"] == pytest.approx(prices[0])
        assert points[-1]["price"] == pytest.approx(prices[-1])
        stamps = [p["ts"] for p in points]
        assert stamps == sorted(set(stamps))

    def test_empty_intraday_data_leaves_prior_sparkline_untouched(self):
        """Market closed this cycle (t_live empty) — the last session's line must persist."""
        daily = _flat_daily_df([100.0, 100.5])
        live = _multi_point_live_df([100.5, 100.7])
        p1, p2 = _pulse_patches(NORMAL_TICKER, daily, live)
        with p1, p2:
            _mw.fetch_and_save_pulse([NORMAL_TICKER])
        assert len(_read_sparkline(NORMAL_TICKER)) == 2

        with patch("markets.market_pulse_write.yahoo_engine.get_price_history", return_value={NORMAL_TICKER: daily}), \
             patch("markets.market_pulse_write.yahoo_engine.get_intraday", return_value={}):
            _mw.fetch_and_save_pulse([NORMAL_TICKER])

        points = _read_sparkline(NORMAL_TICKER)
        assert len(points) == 2


class TestGetIntradayPoints:
    def teardown_method(self):
        _clear_sparkline(NORMAL_TICKER)

    def test_returns_points_oldest_first(self):
        conn = _conn()
        conn.execute("INSERT INTO market_pulse_sparkline (ticker, ts, price) VALUES (?, ?, ?)", (NORMAL_TICKER, 200.0, 10.0))
        conn.execute("INSERT INTO market_pulse_sparkline (ticker, ts, price) VALUES (?, ?, ?)", (NORMAL_TICKER, 100.0, 9.0))
        conn.commit()
        conn.close()

        points = _mp.get_intraday_points(NORMAL_TICKER)
        assert points == [[100.0, 9.0], [200.0, 10.0]]

    def test_unknown_ticker_returns_empty_list(self):
        assert _mp.get_intraday_points("_NO_SUCH_TICKER") == []

    def test_respects_max_points_limit(self):
        conn = _conn()
        for i in range(5):
            conn.execute(
                "INSERT INTO market_pulse_sparkline (ticker, ts, price) VALUES (?, ?, ?)",
                (NORMAL_TICKER, float(i), float(i)),
            )
        conn.commit()
        conn.close()

        points = _mp.get_intraday_points(NORMAL_TICKER, max_points=2)
        assert len(points) == 2
        assert points == [[3.0, 3.0], [4.0, 4.0]]


class TestTickerRegistryAccessors:
    """get_index_tickers()/get_pulse_index_tickers() read through market_ticker_registry;
    reload_ticker_registry() must bust both caches after a registry write."""

    def test_get_index_tickers_includes_full_registry(self):
        tickers = _mp.get_index_tickers()
        # A Markets-page-only ticker (not a static Market Pulse tile) must still resolve here.
        assert "GC=F" in tickers
        assert tickers["GC=F"] == "Gold"

    def test_get_pulse_index_tickers_excludes_markets_only_tickers(self):
        tickers = _mp.get_pulse_index_tickers()
        assert "GC=F" not in tickers
        assert "^GSPC" in tickers

    def test_reload_ticker_registry_picks_up_new_row(self):
        from db import helpers as db_helpers
        db_helpers.upsert_ticker_registry_row(
            ticker="_TST_REG_TICK", display_name="Test Reg Tick", region="Europe",
            asset_type="Index", exchange="LSE", currency="GBP",
        )
        try:
            # Cache was already warm from earlier tests in this session — must not see it yet.
            assert "_TST_REG_TICK" not in _mp.get_index_tickers()
            _mp.reload_ticker_registry()
            assert "_TST_REG_TICK" in _mp.get_index_tickers()
        finally:
            conn = _conn()
            conn.execute("DELETE FROM market_ticker_registry WHERE ticker = '_TST_REG_TICK'")
            conn.commit()
            conn.close()
            _mp.reload_ticker_registry()


@pytest.mark.parametrize("price", [0.81, 0.0, float("nan"), float("inf")])
def test_live_fx_writer_preserves_successful_snapshot(price):
    from db.helpers import get_cached_fx_quote, upsert_fx_quote

    ticker = "USDGBP=X"
    _clear_cache(ticker, "GBPUSD=X")
    try:
        upsert_fx_quote(ticker, 0.8, 100.0)
        _mw.upsert_live_price(ticker, ticker, price, 0.8)
        quote = get_cached_fx_quote(ticker)
        if price == 0.81:
            assert quote["rate"] == price
            assert quote["updated_at"] > 100.0
        else:
            assert quote == {"rate": 0.8, "updated_at": 100.0, "stored_pair": ticker}
    finally:
        _clear_cache(ticker)


def test_pulse_fx_success_then_failed_heartbeat_keeps_success_time():
    from db.helpers import get_cached_fx_quote

    ticker = "USDGBP=X"
    _clear_cache(ticker, "GBPUSD=X")
    try:
        p1, p2 = _pulse_patches(ticker, _flat_daily_df([0.8, 0.81]), pd.DataFrame())
        with p1, p2:
            _mw.fetch_and_save_pulse([ticker])
        quote = get_cached_fx_quote(ticker)
        assert quote["rate"] == pytest.approx(0.81)
        conn = None
        try:
            conn = _conn()
            conn.execute("UPDATE market_pulse_cache SET fx_updated_at = 100 WHERE ticker = ?", (ticker,))
            conn.commit()
        finally:
            if conn:
                conn.close()
        p1, p2 = _pulse_patches(ticker, pd.DataFrame(), pd.DataFrame())
        with p1, p2, patch("markets.market_pulse_write.yahoo_engine.get_single_ticker_history", return_value=None):
            _mw.fetch_and_save_pulse([ticker])
        assert _read_cache(ticker)["last_updated"] > 100
        assert get_cached_fx_quote(ticker)["updated_at"] == 100
        assert not _mw.yahoo_engine.get_cached_fx_rate(ticker, refresh=False)["available"]
    finally:
        _clear_cache(ticker)


def test_legacy_pulse_heartbeat_is_not_successful_fx_quote():
    from db.helpers import get_cached_fx_quote

    ticker = "USDGBP=X"
    _clear_cache(ticker, "GBPUSD=X")
    try:
        _seed_cache(ticker, 0.8, datetime.now(timezone.utc).timestamp())
        assert get_cached_fx_quote(ticker) is None
    finally:
        _clear_cache(ticker)


class TestGiltPulse:
    """UK10YG is sourced from FT.com (never Yahoo), which also supplies its change; the Parquet baseline supplies only the fallback yield."""

    def setup_method(self):
        _clear_cache("UK10YG")
        _clear_sparkline("UK10YG")

    def teardown_method(self):
        _clear_cache("UK10YG")
        _clear_sparkline("UK10YG")

    @staticmethod
    def _utc_day_start() -> float:
        return datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()

    @staticmethod
    def _seed_sparkline(points):
        conn = _conn()
        conn.executemany(
            "INSERT INTO market_pulse_sparkline (ticker, ts, price) VALUES ('UK10YG', ?, ?)", points
        )
        conn.commit()
        conn.close()

    @staticmethod
    def _write_baseline(tmp_path, closes):
        pd.DataFrame({"Close": closes}, index=pd.date_range("2026-10-01", periods=len(closes))).to_parquet(
            tmp_path / "UK_GILT_BASELINE.parquet"
        )

    def _run(self, tmp_path, live_yield, change_pts=None):
        with patch("markets.market_pulse_write.HISTORICAL_DIR", tmp_path), \
             patch("markets.market_pulse_write.GiltDataService") as svc:
            svc.return_value.fetch_live_ft_quote.return_value = (
                None if live_yield is None else (live_yield, change_pts)
            )
            _mw.fetch_and_save_pulse(["UK10YG"])

    def test_change_comes_from_the_ft_quote(self, tmp_path):
        self._run(tmp_path, 4.50, change_pts=0.10)

        row = _read_cache("UK10YG")
        assert row["price"] == pytest.approx(4.50)
        assert row["change_pts"] == pytest.approx(0.10)
        assert row["change_pct"] == pytest.approx(0.10 / 4.40 * 100.0)
        assert row["is_positive"] == 1

    def test_negative_ft_change_is_negative(self, tmp_path):
        self._run(tmp_path, 4.30, change_pts=-0.10)

        row = _read_cache("UK10YG")
        assert row["change_pts"] == pytest.approx(-0.10)
        assert row["change_pct"] == pytest.approx(-0.10 / 4.40 * 100.0)
        assert row["is_positive"] == 0

    def test_weekend_padding_in_the_baseline_does_not_flatten_the_change(self, tmp_path):
        """The baseline's padded and live rows equal the live yield; the previous close must not come from it."""
        self._write_baseline(tmp_path, [5.1184, 5.21, 5.21, 5.21])
        self._run(tmp_path, 5.21, change_pts=0.027)

        row = _read_cache("UK10YG")
        assert row["change_pts"] == pytest.approx(0.027)
        assert row["change_pct"] == pytest.approx(0.027 / (5.21 - 0.027) * 100.0)

    def test_missing_ft_change_is_null_never_zero_or_a_baseline_diff(self, tmp_path):
        self._write_baseline(tmp_path, [4.30, 4.40, 4.45])
        self._run(tmp_path, 4.50)

        row = _read_cache("UK10YG")
        assert row["price"] == pytest.approx(4.50)
        assert row["change_pts"] is None
        assert row["change_pct"] is None

    def test_failed_ft_scrape_falls_back_to_baseline_price_without_a_change(self, tmp_path):
        self._write_baseline(tmp_path, [4.30, 4.40])
        self._run(tmp_path, None)

        row = _read_cache("UK10YG")
        assert row["price"] == pytest.approx(4.40)
        assert row["change_pts"] is None
        assert row["change_pct"] is None

    @pytest.fixture(autouse=True)
    def _no_retry_pause(self):
        _mw._failed_at.pop("UK10YG", None)
        yield
        _mw._failed_at.pop("UK10YG", None)

    def test_failed_scrape_without_baseline_leaves_the_priced_row_as_it_is(self, tmp_path):
        _seed_cache("UK10YG", 4.2, 123.0)
        self._run(tmp_path, None)

        row = _read_cache("UK10YG")
        assert (row["price"], row["last_updated"]) == (pytest.approx(4.2), 123.0)

    @staticmethod
    def _at(*parts):
        return datetime(*parts, tzinfo=timezone.utc).timestamp()

    @pytest.mark.parametrize("read_at, price", [
        ((2026, 10, 2, 9, 0), 4.2),    # the same session's close is not a later one
        ((2026, 10, 1, 9, 0), 4.40),
        ((2026, 10, 2, 2, 0), 4.40),   # before the open, so still the session before
    ])
    def test_a_stored_close_replaces_an_ft_reading_only_from_a_later_session(self, tmp_path, read_at, price):
        self._write_baseline(tmp_path, [4.30, 4.40])  # 1 and 2 Oct 2026
        _seed_cache("UK10YG", 4.2, self._at(*read_at))
        self._run(tmp_path, None)

        row = _read_cache("UK10YG")
        assert row["price"] == pytest.approx(price)
        assert row["last_updated"] == (self._at(*read_at) if price == 4.2 else self._at(2026, 10, 2, 15, 30))

    def test_a_close_of_a_session_still_running_is_left_out(self, tmp_path):
        tomorrow = datetime.now(timezone.utc).date() + timedelta(days=1)
        pd.DataFrame({"Close": [4.30, 4.40]}, index=pd.DatetimeIndex(["2026-10-02", tomorrow])).to_parquet(tmp_path / "UK_GILT_BASELINE.parquet")
        _mw._failed_at.pop("UK10YG", None)
        self._run(tmp_path, None)

        row = _read_cache("UK10YG")
        assert (row["price"], row["last_updated"]) == (pytest.approx(4.30), self._at(2026, 10, 2, 15, 30))

    def test_a_fallback_has_no_direction_and_names_the_bank_of_england(self, tmp_path):
        self._write_baseline(tmp_path, [4.30, 4.40])
        self._run(tmp_path, None)

        assert _read_cache("UK10YG")["is_positive"] is None and self._price_source() == "boe"
        cached = _mp.get_all_cached_pulse()["UK10YG"]
        assert cached["is_positive"] is None and cached["is_stale"] is True and cached["quote_source_label"] == "Bank of England"

    def test_after_a_failure_the_ft_is_not_asked_again_at_once(self, tmp_path):
        with patch("markets.market_pulse_write.HISTORICAL_DIR", tmp_path), patch("markets.market_pulse_write.GiltDataService") as svc:
            svc.return_value.fetch_live_ft_quote.return_value = None
            _mw.fetch_and_save_pulse(["UK10YG"])
            _mw.fetch_and_save_pulse(["UK10YG"])
            assert svc.return_value.fetch_live_ft_quote.call_count == 1
            _mw.fetch_and_save_pulse(["UK10YG"], wait_seconds=1)
            assert svc.return_value.fetch_live_ft_quote.call_count == 2

    @pytest.mark.parametrize("read_at, stale", [((2026, 10, 2, 11, 0), False), ((2026, 10, 1, 15, 0), True)])
    def test_on_a_weekend_only_a_reading_from_the_last_session_is_current(self, monkeypatch, read_at, stale):
        _seed_cache("UK10YG", 4.2, self._at(*read_at))
        monkeypatch.setattr(_mp, "last_session_open_utc", lambda exchange: datetime(2026, 10, 2, 7, 0, tzinfo=timezone.utc))
        monkeypatch.setattr(_mp, "quote_session_floor", lambda *args: (False, self._at(2026, 10, 2, 15, 30)))
        assert _mp.get_all_cached_pulse()["UK10YG"]["is_stale"] is stale

    def test_failed_scrape_without_baseline_marks_unpriced_row_stale(self, tmp_path):
        _seed_cache("UK10YG", 0.0, 123.0)
        self._run(tmp_path, None)

        assert _read_cache("UK10YG")["last_updated"] == 0

    def test_failed_scrape_without_baseline_creates_no_row(self, tmp_path):
        self._run(tmp_path, None)

        assert _read_cache("UK10YG") is None

    def test_live_readings_accumulate_into_the_sparkline(self, tmp_path):
        self._run(tmp_path, 4.50)
        self._run(tmp_path, 4.55)

        points = _read_sparkline("UK10YG")
        assert [p["price"] for p in points] == [pytest.approx(4.50), pytest.approx(4.55)]
        assert points[0]["ts"] < points[1]["ts"]

    def test_new_utc_day_replaces_yesterdays_points(self, tmp_path):
        day_start = self._utc_day_start()
        self._seed_sparkline([(day_start - 7200, 4.10), (day_start - 3600, 4.20), (day_start, 4.30)])
        self._run(tmp_path, 4.50)

        assert [p["price"] for p in _read_sparkline("UK10YG")] == [pytest.approx(4.30), pytest.approx(4.50)]

    def test_points_are_capped_and_keep_the_newest_reading(self, tmp_path):
        day_start = self._utc_day_start()
        self._seed_sparkline([(day_start + i, 4.0 + i / 1000) for i in range(_mw.SPARKLINE_MAX_POINTS)])
        self._run(tmp_path, 9.99)

        points = _read_sparkline("UK10YG")
        assert len(points) == _mw.SPARKLINE_MAX_POINTS
        assert points[0]["ts"] == day_start
        assert points[-1]["price"] == pytest.approx(9.99)
        assert len({p["ts"] for p in points}) == _mw.SPARKLINE_MAX_POINTS

    def test_baseline_fallback_is_not_drawn_as_a_live_reading(self, tmp_path):
        self._write_baseline(tmp_path, [4.30, 4.40])
        self._seed_sparkline([(self._utc_day_start(), 4.35)])
        self._run(tmp_path, None)

        assert [p["price"] for p in _read_sparkline("UK10YG")] == [pytest.approx(4.35)]

    @pytest.fixture
    def lsedata_close(self, monkeypatch):
        """LSE Data switched on with yesterday's UK 10Y close of 4.33 stored."""
        monkeypatch.setattr(_lsedata, "load_config", lambda: {"DATA_SOURCES": {"lsedata": {"enabled": True, "calls_per_minute": 0, "rows_per_day": 0, "concurrent_downloads": 0}}})
        monkeypatch.setenv("LSE_DATA_API_KEY", "sentinel-key-4f8a91c2")
        yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).date().isoformat()
        _stores.save_bond_yields("UK10Y", "lsedata", "2030-01-01 00:00:00", [(yesterday, 4.33)])

    @staticmethod
    def _price_source():
        return _provenance.non_yahoo(Dataset.QUOTE_SNAPSHOT, "UK10YG").get("price")

    def test_failed_ft_scrape_falls_back_to_the_lsedata_close_before_the_baseline(self, tmp_path, lsedata_close):
        self._write_baseline(tmp_path, [4.30, 4.40])
        self._seed_sparkline([(self._utc_day_start(), 4.35)])
        self._run(tmp_path, None)

        row = _read_cache("UK10YG")
        assert row["price"] == pytest.approx(4.33)
        assert row["change_pts"] is None and row["change_pct"] is None
        assert self._price_source() == "lsedata"
        assert [p["price"] for p in _read_sparkline("UK10YG")] == [pytest.approx(4.35)]

    def test_without_an_lsedata_close_the_baseline_is_used_and_the_lsedata_source_is_replaced(self, tmp_path):
        conn = _conn()
        _provenance.record(conn, Dataset.QUOTE_SNAPSHOT, "UK10YG", {"price": Fetched(value=4.2, source="lsedata", fetched_at=1.0)})
        conn.commit()
        conn.close()
        assert self._price_source() == "lsedata"
        self._write_baseline(tmp_path, [4.30, 4.40])
        self._run(tmp_path, None)

        assert _read_cache("UK10YG")["price"] == pytest.approx(4.40)
        assert self._price_source() == "boe"

    def test_a_later_ft_success_clears_the_lsedata_source(self, tmp_path, lsedata_close):
        self._run(tmp_path, None)
        assert self._price_source() == "lsedata"
        _mw._failed_at.pop("UK10YG")
        self._run(tmp_path, 4.50, change_pts=0.10)

        assert _read_cache("UK10YG")["price"] == pytest.approx(4.50)
        assert self._price_source() is None


class TestExtendedQuoteFromSnapshot:
    """The one place a Yahoo quote snapshot's pre/post tick is chosen, shared by the pulse writer and the MCP Server."""

    SNAP = {
        "pre_market_price": 103.0, "pre_market_change": 3.0, "pre_market_change_pct": 3.0,
        "pre_market_time": 1795174200.0,
        "post_market_price": 99, "post_market_change": None, "post_market_change_pct": -1.0,
    }

    @pytest.mark.parametrize("state,expected", [
        ("PRE", {"session": "pre", "price": 103.0, "change": 3.0, "change_pct": 3.0, "time": 1795174200.0}),
        ("PREPRE", None),
        ("POST", {"session": "post", "price": 99.0, "change": None, "change_pct": -1.0, "time": None}),
        ("POSTPOST", {"session": "post", "price": 99.0, "change": None, "change_pct": -1.0, "time": None}),
        ("REGULAR", None), ("CLOSED", None), (None, None),
    ])
    def test_session_comes_from_the_market_state_only(self, state, expected):
        from markets.market_session_helpers import extended_quote_from_snapshot
        assert extended_quote_from_snapshot({**self.SNAP, "market_state": state}) == expected

    @pytest.mark.parametrize("regular,yahoo_change,yahoo_pct,expected", [
        (100.0, 3.4, 3.41, (3.0, 3.0)),  # Yahoo's base is 99.6
        (100.0, None, None, (3.0, 3.0)),
        (1000.0, 3.0, 3.0, (3.0, 3.0)),  # a 10-for-1 split Yahoo's regular price does not show yet
        (1000.0, None, 3.0, (None, 3.0)),
        (None, 3.4, 3.41, (3.4, 3.41)), (0.0, 3.4, 3.41, (3.4, 3.41)), (float("nan"), 3.4, 3.41, (3.4, 3.41)),
    ])
    def test_the_change_is_measured_from_the_regular_price_shown_beside_it(self, regular, yahoo_change, yahoo_pct, expected):
        from markets.market_session_helpers import extended_quote_from_snapshot
        tick = extended_quote_from_snapshot({
            "market_state": "PRE", "regular_price": regular, "pre_market_price": 103.0,
            "pre_market_change": yahoo_change, "pre_market_change_pct": yahoo_pct, "pre_market_time": None,
        })
        assert tick["change"] == (None if expected[0] is None else pytest.approx(expected[0]))
        assert tick["change_pct"] == pytest.approx(expected[1])

    def test_a_missing_tick_for_the_active_session_is_none(self):
        from markets.market_session_helpers import extended_quote_from_snapshot
        assert extended_quote_from_snapshot({"market_state": "PRE", "pre_market_price": None, "post_market_price": 99.0}) is None


class TestIsExtendedSession:
    """An exchange is in an extended session only while Yahoo says PRE or POST and the exchange models one."""

    @pytest.mark.parametrize("exchange,state,expected", [
        ("NYSE", "pre", True), ("NYSE", "post", True), ("NYSE", "open", False), ("NYSE", "closed", False),
        ("LSE", "post", False), ("LSE", "pre", False), ("XETRA", "post", False),
    ])
    def test_only_an_exchange_with_extended_hours_in_pre_or_post(self, exchange, state, expected):
        from markets import market_session_helpers
        with patch.object(market_session_helpers, "get_exchange_session_state", return_value=state):
            assert market_session_helpers.is_extended_session(exchange) is expected


class TestClearStaleExtendedQuotes:
    OPEN = datetime(2026, 12, 4, 14, 30, tzinfo=timezone.utc)

    def _seed(self, ticker, quote_time, last_updated=None):
        conn = _conn()
        conn.execute(
            "INSERT OR REPLACE INTO market_pulse_cache (ticker, name, price, change_pts, change_pct, is_positive, last_updated, "
            "extended_price, extended_change_pts, extended_change_pct, extended_session, extended_quote_time) "
            "VALUES (?, ?, 100.0, 1.0, 1.0, 1, ?, ?, ?, ?, ?, ?)",
            (ticker, ticker, last_updated or self.OPEN.timestamp(),
             *((101.0, 1.0, 1.0, "pre", quote_time) if quote_time is not None or last_updated else (None,) * 5)))
        conn.commit()
        conn.close()

    def test_rows_ticked_before_the_open_are_cleared_and_the_rest_kept(self):
        open_ts = self.OPEN.timestamp()
        self._seed("_SWEEP_OLD", open_ts - 3600)
        self._seed("_SWEEP_NEW", open_ts + 60)
        self._seed("_SWEEP_NONE", None)
        self._seed("_SWEEP_NOTIME_OLD", None, last_updated=open_ts - 3600)
        self._seed("_SWEEP_NOTIME_NEW", None, last_updated=open_ts + 60)
        with patch("markets.market_pulse_write.last_session_open_utc", return_value=self.OPEN) as opened:
            assert _mw.clear_stale_extended_quotes() == 2
        assert opened.call_count == 1
        for ticker in ("_SWEEP_OLD", "_SWEEP_NOTIME_OLD"):
            row = _read_cache(ticker)
            assert row["price"] == 100.0
            assert (row["extended_price"], row["extended_change_pts"], row["extended_change_pct"],
                    row["extended_session"], row["extended_quote_time"]) == (None,) * 5
        assert _read_cache("_SWEEP_NEW")["extended_price"] == 101.0
        assert _read_cache("_SWEEP_NOTIME_NEW")["extended_session"] == "pre"
        assert _read_cache("_SWEEP_NONE")["extended_price"] is None

    def test_a_second_sweep_has_nothing_to_clear(self):
        self._seed("_SWEEP_OLD", self.OPEN.timestamp() - 3600)
        with patch("markets.market_pulse_write.last_session_open_utc", return_value=self.OPEN):
            assert _mw.clear_stale_extended_quotes() == 1
            assert _mw.clear_stale_extended_quotes() == 0

    def test_a_tick_written_after_the_scan_read_the_row_is_kept(self):
        self._seed("_SWEEP_OLD", self.OPEN.timestamp() - 3600)

        def open_then_fresh_tick(_exchange):
            self._seed("_SWEEP_OLD", self.OPEN.timestamp() + 60)
            return self.OPEN

        with patch("markets.market_pulse_write.last_session_open_utc", side_effect=open_then_fresh_tick):
            _mw.clear_stale_extended_quotes()
        assert _read_cache("_SWEEP_OLD")["extended_price"] == 101.0

    def test_each_row_is_judged_on_its_own_exchange(self):
        old = self.OPEN.timestamp() - 3600
        self._seed("_SWEEP_OLD", old)
        self._seed("_SWEEP_NEW.L", old)
        opens = {"NYSE": self.OPEN, "LSE": self.OPEN - timedelta(days=1)}
        with patch("markets.market_pulse_write.last_session_open_utc", side_effect=lambda ex: opens[ex]):
            assert _mw.clear_stale_extended_quotes() == 1
        assert _read_cache("_SWEEP_OLD")["extended_price"] is None
        assert _read_cache("_SWEEP_NEW.L")["extended_price"] == 101.0


class TestUpsertLivePriceMarketState:
    """A shared price carries no Yahoo session state, so the label of an earlier fetch is cleared; an exchange's session proxy keeps it."""

    def _set_state(self, ticker, state):
        conn = _conn()
        conn.execute("UPDATE market_pulse_cache SET market_state = ? WHERE ticker = ?", (state, ticker))
        conn.commit()
        conn.close()

    def test_a_normal_ticker_row_loses_its_market_state(self):
        ticker = "_PULSE_STATE_STK"
        _mw.upsert_live_price(ticker, "Test Co", 100.0, 90.0)
        self._set_state(ticker, "REGULAR")
        _mw.upsert_live_price(ticker, "Test Co", 101.0, 90.0)
        row = _read_cache(ticker)
        assert row["price"] == 101.0 and row["market_state"] is None

    def test_a_session_proxy_row_keeps_its_market_state(self):
        _mw.upsert_live_price("^FTSE", "FTSE 100", 8000.0, 7900.0)
        self._set_state("^FTSE", "REGULAR")
        _mw.upsert_live_price("^FTSE", "FTSE 100", 8010.0, 7900.0)
        row = _read_cache("^FTSE")
        assert row["price"] == 8010.0 and row["market_state"] == "REGULAR"


class TestMarketStateUpdatedAt:
    """Only a pulse write that carries a Yahoo marketState dates it; a shared price never does."""

    def _write(self, ticker, state, at):
        conn = _conn()
        cursor = conn.cursor()
        _mw._write_pulse_row(cursor, conn, ticker, "Idx", _mw._Quote(10.0, 1.0, 1.0, state), at)
        conn.commit()
        conn.close()

    def test_stamped_with_the_write_time_when_the_state_is_present(self):
        self._write("^FTSE", "REGULAR", 1000.0)
        assert _read_cache("^FTSE")["market_state_updated_at"] == 1000.0

    def test_a_write_without_a_state_keeps_the_old_state_and_its_stamp(self):
        self._write("^FTSE", "REGULAR", 1000.0)
        self._write("^FTSE", None, 2000.0)
        row = _read_cache("^FTSE")
        assert row["market_state"] == "REGULAR" and row["market_state_updated_at"] == 1000.0

    def test_a_shared_price_leaves_the_stamp_untouched(self):
        self._write("^FTSE", "REGULAR", 1000.0)
        _mw.upsert_live_price("^FTSE", "FTSE 100", 8010.0, 7900.0)
        row = _read_cache("^FTSE")
        assert row["market_state"] == "REGULAR" and row["market_state_updated_at"] == 1000.0


class TestFetchAndSavePulseQueue:
    """A call made while another fetch runs is queued for that fetch instead of dropped."""

    @pytest.fixture(autouse=True)
    def _clean(self):
        _mw._pending_tickers.clear()
        yield
        _mw._pending_tickers.clear()

    def test_a_busy_call_returns_at_once_logs_and_leaves_its_tickers_pending(self, caplog):
        assert _mw._FETCH_LOCK.acquire(blocking=False)
        try:
            with patch.object(_mw, "_fetch_batch") as batch, caplog.at_level("INFO", logger=_mw.logger.name):
                _mw.fetch_and_save_pulse(["QA", "QB"])
            batch.assert_not_called()
            assert _mw._pending_tickers == {"QA", "QB"}
            assert "[MARKET PULSE] A fetch is running; 2 ticker(s) queued for it" in caplog.text
        finally:
            _mw._FETCH_LOCK.release()

    def test_the_holder_fetches_its_own_batch_with_the_queued_tickers_never_twice(self):
        batches = []
        with patch.object(_mw, "_fetch_batch", side_effect=lambda tickers: batches.append(list(tickers))):
            _mw._pending_tickers.update({"QB", "QC"})
            _mw.fetch_and_save_pulse(["QA", "QB"])
        assert batches == [["QA", "QB", "QC"]]
        assert _mw._pending_tickers == set()
        assert not _mw._FETCH_LOCK.locked()

    def test_a_waiting_caller_gets_true_once_the_running_fetch_lets_go(self):
        """The running fetch takes the queued tickers before it releases the lock, so a caller that waits for the lock has its quotes."""
        assert _mw._FETCH_LOCK.acquire(blocking=False)
        threading.Timer(0.2, _mw._FETCH_LOCK.release).start()
        with patch.object(_mw, "_fetch_batch") as batch:
            assert _mw.fetch_and_save_pulse(["QA"], wait_seconds=5) is True
        batch.assert_called_once_with(["QA"])
        assert not _mw._FETCH_LOCK.locked()

    def test_a_waiting_caller_gets_false_when_the_fetch_outlasts_the_wait(self):
        assert _mw._FETCH_LOCK.acquire(blocking=False)
        try:
            with patch.object(_mw, "_fetch_batch") as batch:
                assert _mw.fetch_and_save_pulse(["QA"], wait_seconds=0.05) is False
            batch.assert_not_called()
            assert _mw._pending_tickers == {"QA"}
        finally:
            _mw._FETCH_LOCK.release()

    def test_a_ticker_queued_during_a_batch_is_fetched_after_it_and_not_refetched(self):
        batches = []

        def fetch(tickers):
            batches.append(list(tickers))
            if len(batches) == 1:
                _mw.fetch_and_save_pulse(["QLATE", "QA"])

        with patch.object(_mw, "_fetch_batch", side_effect=fetch):
            _mw.fetch_and_save_pulse(["QA"])
        assert batches == [["QA"], ["QLATE"]]
        assert _mw._pending_tickers == set()

    def _slow_batches(self, monkeypatch, seconds, queue):
        """Batches that each take `seconds` on a fake clock; `queue` holds the tickers other pages ask for during each one."""
        clock, batches, queue = [0.0], [], iter(queue)

        def fetch(tickers):
            batches.append(list(tickers))
            clock[0] += seconds
            _mw._pending_tickers.update(next(queue, ()))

        monkeypatch.setattr(_mw.time, "monotonic", lambda: clock[0])
        monkeypatch.setattr(_mw, "_fetch_batch", fetch)
        return batches

    def test_a_fetch_past_its_time_limit_leaves_the_queue_to_the_next_one(self, monkeypatch):
        batches = self._slow_batches(monkeypatch, _mw.MARKET_PULSE_FETCH_LIMIT_SECONDS / 2, [["QB"], ["QC"], []])
        assert _mw.fetch_and_save_pulse(["QA"]) is True
        assert batches == [["QA"], ["QB"]]
        assert _mw._pending_tickers == {"QC"} and not _mw._FETCH_LOCK.locked()
        assert _mw.fetch_and_save_pulse(["QD"]) is True
        assert batches[2:] == [["QC", "QD"]] and _mw._pending_tickers == set()

    def test_a_caller_whose_tickers_were_fetched_gets_true_when_they_are_asked_again_past_the_limit(self, monkeypatch):
        self._slow_batches(monkeypatch, _mw.MARKET_PULSE_FETCH_LIMIT_SECONDS, [["QA"]])
        assert _mw.fetch_and_save_pulse(["QA"]) is True

    def test_a_ticker_arriving_as_the_lock_is_released_gets_no_new_time_limit(self, monkeypatch):
        batches = self._slow_batches(monkeypatch, _mw.MARKET_PULSE_FETCH_LIMIT_SECONDS - 1, [])
        real = _mw._FETCH_LOCK

        class Lock:
            acquire = staticmethod(real.acquire)
            locked = staticmethod(real.locked)

            def release(self):
                if len(batches) < 4:
                    _mw._pending_tickers.add(f"QLATE{len(batches)}")
                real.release()

        monkeypatch.setattr(_mw, "_FETCH_LOCK", Lock())
        assert _mw.fetch_and_save_pulse(["QA"]) is True
        assert batches == [["QA"], ["QLATE1"]]

    def test_a_caller_is_told_when_shutdown_cuts_the_batch_holding_its_tickers(self, monkeypatch):
        monkeypatch.setattr(_mw, "_shutting_down", threading.Event())
        monkeypatch.setattr(_mw, "_fetch_batch", lambda tickers: _mw.end_fetches())
        assert _mw.fetch_and_save_pulse(["QA"], wait_seconds=1) is False

    def test_shutdown_during_a_batch_asks_for_no_further_ticker(self, monkeypatch):
        monkeypatch.setattr(_mw, "_shutting_down", threading.Event())
        bars = pd.DataFrame({"Close": [1.0, 2.0]}, index=pd.date_range("2024-01-01", periods=2))
        tickers = ["QA", "QB", "QC"]
        monkeypatch.setattr(_mw, "_download_frames", lambda wanted: ({t: bars for t in tickers}, {}, set()))
        with patch.object(_mw, "_derive_quote", side_effect=lambda *a: _mw.end_fetches()) as quote, \
             patch.object(_mw, "_save_gilt_pulse") as gilt, patch.object(_mw, "_alert_stale_tickers") as alert, \
             patch.object(_mw, "_request_fallback_quotes") as fallback:
            _mw._fetch_batch(tickers + ["UK10YG"])
        assert quote.call_count == 1
        gilt.assert_not_called()
        alert.assert_not_called()
        fallback.assert_not_called()

    def test_shutdown_during_the_single_ticker_retry_asks_for_no_quote(self, monkeypatch):
        monkeypatch.setattr(_mw, "_shutting_down", threading.Event())
        monkeypatch.setattr(_mw, "_download_frames", lambda wanted: ({}, {}, set()))
        bars = pd.DataFrame({"Close": [1.0, 2.0]}, index=pd.date_range("2024-01-01", periods=2))

        def single(*args, **kwargs):
            _mw.end_fetches()
            return bars

        with patch.object(_mw.yahoo_engine, "get_single_ticker_history", side_effect=single), \
             patch.object(_mw, "_derive_quote") as quote:
            _mw._fetch_batch(["QA"])
        quote.assert_not_called()

    def test_a_waiting_caller_keeps_true_when_the_lock_is_lost_to_another_fetch_afterwards(self, monkeypatch):
        real = _mw._FETCH_LOCK
        taken = []

        class Lock:
            locked = staticmethod(real.locked)

            def acquire(self, *args, **kwargs):
                return False if taken else real.acquire(*args, **kwargs)

            def release(self):
                _mw._pending_tickers.add("QLATE")
                taken.append(True)
                real.release()

        monkeypatch.setattr(_mw, "_FETCH_LOCK", Lock())
        monkeypatch.setattr(_mw, "_fetch_batch", lambda tickers: None)
        assert _mw.fetch_and_save_pulse(["QA"], wait_seconds=0.01) is True

    def test_no_batch_starts_during_shutdown_and_the_caller_is_told(self, monkeypatch):
        batches = self._slow_batches(monkeypatch, 1, [["QB"]])
        monkeypatch.setattr(_mw, "_shutting_down", threading.Event())
        _mw.end_fetches()
        assert _mw.fetch_and_save_pulse(["QA"], wait_seconds=1) is False
        assert batches == [] and not _mw._FETCH_LOCK.locked()

    @pytest.mark.parametrize("ends_at,asked", [(float("inf"), 1), (0.0, 0)])
    def test_the_single_ticker_retry_is_skipped_past_the_limit(self, monkeypatch, ends_at, asked):
        monkeypatch.setattr(_mw, "_fetch_ends_at", ends_at)
        with patch.object(_mw.yahoo_engine, "get_single_ticker_history", return_value=None) as single:
            _mw._frames_for_ticker("QA", {}, {}, {})
        assert single.call_count == asked

    def test_shutdown_after_the_daily_download_stores_nothing(self, monkeypatch):
        monkeypatch.setattr(_mw, "_shutting_down", threading.Event())

        def daily(tickers, **_):
            _mw.end_fetches()
            return {}

        with patch.object(_mw.yahoo_engine, "get_price_history", side_effect=daily), \
             patch.object(_mw.yahoo_engine, "get_intraday") as intraday, patch.object(_mw, "get_connection") as connection, \
             patch.object(_mw, "_request_fallback_quotes") as fallback:
            _mw._fetch_batch(["QA"])
        intraday.assert_not_called()
        connection.assert_not_called()
        fallback.assert_not_called()

    def test_a_ticker_queued_between_the_last_drain_and_the_release_is_not_lost(self):
        batches = []
        real = _mw._FETCH_LOCK

        class Lock:
            def acquire(self, blocking=False):
                return real.acquire(blocking=blocking)

            def release(self):
                real.release()
                if len(batches) == 1:
                    with _mw._PENDING_LOCK:
                        _mw._pending_tickers.add("QZ")

        with patch.object(_mw, "_FETCH_LOCK", Lock()), \
             patch.object(_mw, "_fetch_batch", side_effect=lambda tickers: batches.append(list(tickers))):
            _mw.fetch_and_save_pulse(["QA"])
        assert batches == [["QA"], ["QZ"]]


def _provenance_rows(ticker):
    conn = _conn()
    try:
        return {r["field"]: r["source"] for r in conn.execute(
            "SELECT field, source FROM data_provenance WHERE dataset = ? AND key = ?", (Dataset.QUOTE_SNAPSHOT.value, ticker))}
    finally:
        conn.close()


class TestQuoteSourceProvenance:
    TICKER = "_PULSE_PROV_TEST"

    def teardown_method(self):
        _clear_cache(self.TICKER)
        conn = None
        try:
            conn = _conn()
            conn.execute("DELETE FROM data_provenance WHERE dataset = ? AND key = ?", (Dataset.QUOTE_SNAPSHOT.value, self.TICKER))
            conn.commit()
        finally:
            if conn:
                conn.close()

    def _seed_extended_price_source(self):
        conn = None
        try:
            conn = _conn()
            conn.execute("INSERT INTO data_provenance (dataset, key, field, source, fetched_at) VALUES (?, ?, 'extended_price', 'testsrc', '2026-12-01 00:00:00')",
                         (Dataset.QUOTE_SNAPSHOT.value, self.TICKER))
            conn.commit()
        finally:
            if conn:
                conn.close()

    def _pulse(self, fetched):
        p1, p2 = _pulse_patches(self.TICKER, _flat_daily_df([100.0, 100.5]), _flat_live_df(101.0))
        with p1, p2, patch("markets.market_pulse_write.router.get", return_value=fetched):
            _mw.fetch_and_save_pulse([self.TICKER])

    def test_a_pulse_write_records_a_non_yahoo_source_and_a_yahoo_write_clears_it(self):
        """A snapshot from another source is recorded for price and extended_price; a later Yahoo snapshot removes both rows."""
        snap = _snapshot(101.0, regular_change=0.5, regular_change_pct=0.5, market_state="REGULAR")
        self._pulse(Fetched(value=snap, source="testsrc", fetched_at=1_800_000_000.0))
        assert _provenance_rows(self.TICKER) == {"price": "testsrc", "extended_price": "testsrc"}
        self._pulse(Fetched(value=snap, source="yahoo", fetched_at=1_800_000_100.0))
        assert _provenance_rows(self.TICKER) == {}

    def test_upsert_live_price_records_its_source_and_a_yahoo_call_clears_it(self):
        """Session pinned closed: an open regular session also records extended_price, so the real clock would decide the result."""
        with patch("markets.market_pulse_write.is_exchange_open", return_value=False):
            _mw.upsert_live_price(self.TICKER, "Test Co", 110.0, 100.0, source="testsrc")
            assert _provenance_rows(self.TICKER) == {"price": "testsrc"}
            _mw.upsert_live_price(self.TICKER, "Test Co", 111.0, 100.0)
        assert _provenance_rows(self.TICKER) == {}

    def test_an_open_regular_session_also_moves_the_extended_price_source(self):
        with patch("markets.market_pulse_write.is_exchange_open", return_value=False):
            _mw.upsert_live_price(self.TICKER, "Test Co", 110.0, 100.0, source="testsrc")
        self._seed_extended_price_source()
        with patch("markets.market_pulse_write.is_exchange_open", return_value=True):
            _mw.upsert_live_price(self.TICKER, "Test Co", 111.0, 100.0)
        assert _provenance_rows(self.TICKER) == {}

    def test_a_closed_regular_session_leaves_the_extended_price_source(self):
        self._seed_extended_price_source()
        with patch("markets.market_pulse_write.is_exchange_open", return_value=False):
            _mw.upsert_live_price(self.TICKER, "Test Co", 111.0, 100.0)
        assert _provenance_rows(self.TICKER) == {"extended_price": "testsrc"}

    def test_an_excluded_ticker_never_reaches_yahoo_and_falls_back_to_the_daily_close(self):
        with patch("data_sources.router.is_excluded_from_yahoo_fetch", return_value=True), \
                patch("markets.market_pulse_write.yahoo_engine.get_quote_snapshot") as snapshot:
            quote = _mw._derive_quote(self.TICKER, _flat_daily_df([100.0, 101.0]), pd.DataFrame(), {})
        snapshot.assert_not_called()
        assert quote.price == pytest.approx(101.0) and quote.source == _provenance.YAHOO
