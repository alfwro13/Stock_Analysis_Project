"""
Comprehensive unit tests for data_sources.yahoo_engine.YahooEngine.

All network I/O is mocked; no real HTTP calls are made.

Coverage:
  TestCacheMechanics       — get/set, TTL expiry, thread safety
  TestSliceBulk            — MultiIndex vs flat columns, timezone stripping
  TestGetPriceHistory      — batch dedup, cache hit/miss, partial cache hits
  TestGetIntraday          — prepost flag separation, interval-specific TTLs
  TestSingleTickerMethods  — get_ticker_info, options, news, insider, earnings,
                             fund_holdings, ticker_actions, get_fx_rate
  TestGetSessionShape      — exchange timezone + regular-window end from chart metadata
  TestInvalidate           — per-ticker flush, full flush
  TestStats                — hit_rate_pct arithmetic, cached_keys count
  TestSingleton            — module-level instance is shared
"""

import logging
import subprocess
import sys
import time
import threading
from unittest.mock import MagicMock, patch, call
from collections import namedtuple
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

import data_sources.yahoo_engine as yahoo_engine_module
import data_sources.yahoo_transport as yt
from data_sources.yahoo_engine import REPAIRED_DAYS_ATTR, YahooEngine, yahoo_engine, news_item_published_at, news_item_text

pytestmark = pytest.mark.restore_tables("market_pulse_cache")

_REAL_GET_SESSION_SHAPE = YahooEngine.get_session_shape


# ─── helpers ─────────────────────────────────────────────────────────────────

def _price_df(n: int = 10, tz: str = None) -> pd.DataFrame:
    """Synthetic daily OHLCV DataFrame. tz=None → tz-naive index."""
    idx = pd.date_range("2025-01-02", periods=n, freq="B", tz=tz)
    prices = np.linspace(100.0, 110.0, n)
    return pd.DataFrame(
        {"Open": prices, "High": prices * 1.01, "Low": prices * 0.99,
         "Close": prices, "Volume": [1_000_000] * n},
        index=idx,
    )


def _multi_df(tickers: list[str], n: int = 10) -> pd.DataFrame:
    """Multi-ticker MultiIndex DataFrame as yfinance bulk download returns."""
    idx = pd.date_range("2025-01-02", periods=n, freq="B")
    cols = pd.MultiIndex.from_product([tickers, ["Open", "High", "Low", "Close", "Volume"]])
    data = np.tile(np.linspace(100.0, 110.0, n), (len(tickers) * 5, 1)).T
    return pd.DataFrame(data, index=idx, columns=cols)


# yfinance returns (ticker, OHLCV) for the top-level MultiIndex
def _yf_multi_df(tickers: list[str], n: int = 10) -> pd.DataFrame:
    """Matches actual yfinance group_by='ticker' layout: (ticker, field)."""
    idx = pd.date_range("2025-01-02", periods=n, freq="B")
    fields = ["Close", "High", "Low", "Open", "Volume"]
    cols = pd.MultiIndex.from_product([tickers, fields])
    prices = np.linspace(100.0, 110.0, n)
    block = np.column_stack([prices] * len(fields))
    data = np.hstack([block] * len(tickers))
    return pd.DataFrame(data, index=idx, columns=cols)


# ─── TestCacheMechanics ───────────────────────────────────────────────────────

class TestCacheMechanics:

    def setup_method(self):
        self.eng = YahooEngine()

    def test_cache_miss_on_empty(self):
        assert self.eng._get("no:such:key") is None

    def test_cache_set_then_get(self):
        df = _price_df()
        self.eng._set("history:AAPL:2y:1d", df, ttl=3600)
        cached = self.eng._get("history:AAPL:2y:1d")
        assert cached is not None
        assert len(cached) == len(df)

    def test_expired_entry_is_a_miss(self):
        df = _price_df()
        self.eng._set("history:AAPL:2y:1d", df, ttl=0)
        time.sleep(0.01)
        assert self.eng._get("history:AAPL:2y:1d") is None
        assert "history:AAPL:2y:1d" not in self.eng._cache

    def test_hit_counter_increments(self):
        df = _price_df()
        self.eng._set("k", df, ttl=3600)
        self.eng._get("k")
        self.eng._get("k")
        assert self.eng._hits == 2

    def test_miss_counter_increments(self):
        self.eng._get("missing1")
        self.eng._get("missing2")
        assert self.eng._misses == 2

    def test_set_overwrites_existing_entry(self):
        df1 = _price_df(5)
        df2 = _price_df(20)
        self.eng._set("key", df1, ttl=3600)
        self.eng._set("key", df2, ttl=3600)
        assert len(self.eng._get("key")) == 20

    def test_concurrent_set_get_does_not_raise(self):
        errors = []

        def worker():
            try:
                for _ in range(50):
                    self.eng._set("concurrent:key", _price_df(), ttl=3600)
                    self.eng._get("concurrent:key")
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert errors == []


# ─── TestSliceBulk ────────────────────────────────────────────────────────────

class TestSliceBulk:

    def test_multi_index_extracts_correct_ticker(self):
        df_bulk = _yf_multi_df(["AAPL", "MSFT"])
        result = YahooEngine._slice_bulk(df_bulk, "AAPL", is_single=False)
        assert result is not None
        assert "Close" in result.columns
        assert result.index.tz is None

    def test_multi_index_missing_ticker_returns_none(self):
        df_bulk = _yf_multi_df(["AAPL"])
        result = YahooEngine._slice_bulk(df_bulk, "NVDA", is_single=False)
        assert result is None

    def test_flat_single_ticker_returns_df(self):
        df_bulk = _price_df()
        result = YahooEngine._slice_bulk(df_bulk, "AAPL", is_single=True)
        assert result is not None
        assert "Close" in result.columns

    def test_tz_aware_index_stripped(self):
        df_bulk = _price_df(tz="UTC")
        result = YahooEngine._slice_bulk(df_bulk, "X", is_single=True)
        assert result.index.tz is None

    def test_empty_df_returns_none(self):
        result = YahooEngine._slice_bulk(pd.DataFrame(), "X", is_single=True)
        assert result is None


# ─── TestGetPriceHistory ──────────────────────────────────────────────────────

class TestGetPriceHistory:

    def setup_method(self):
        self.eng = YahooEngine()

    def _mock_download(self, tickers, df_or_dict):
        """
        Returns a yf.download mock.
        df_or_dict: pd.DataFrame for single-ticker, dict {ticker: df} for multi.
        """
        if isinstance(df_or_dict, pd.DataFrame):
            return df_or_dict
        return _yf_multi_df(list(df_or_dict.keys()))

    @patch("data_sources.yahoo_engine.yf.download")
    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_returns_dict_keyed_by_ticker(self, mock_ctx, mock_dl):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        mock_dl.return_value = _yf_multi_df(["AAPL", "MSFT"])

        result = self.eng.get_price_history(["AAPL", "MSFT"])
        assert set(result.keys()) == {"AAPL", "MSFT"}
        assert isinstance(result["AAPL"], pd.DataFrame)
        assert "Close" in result["AAPL"].columns

    @patch("data_sources.yahoo_engine.yf.download")
    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_second_call_hits_cache_no_second_download(self, mock_ctx, mock_dl):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        mock_dl.return_value = _yf_multi_df(["AAPL"])

        self.eng.get_price_history(["AAPL"])
        self.eng.get_price_history(["AAPL"])
        assert mock_dl.call_count == 1

    @patch("data_sources.yahoo_engine.yf.download")
    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_force_refresh_bypasses_cache(self, mock_ctx, mock_dl):
        """force_refresh=True must re-fetch even when a cached entry exists -- the authoritative
        nightly writers (bulk_download_historical, fetch_market_baseline) need this so an earlier
        same-day cache entry (e.g. a pre-market-close manual refresh) can never be silently served
        back to them as if it were the verified close. Found 2026-07-08: a manual single-ticker
        refresh before market close cached a stale bar, and the nightly job then wrote that stale
        bar into stock_signals with a fresh timestamp, fooling current_price_map()'s freshness check."""
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        mock_dl.return_value = _yf_multi_df(["AAPL"])

        self.eng.get_price_history(["AAPL"])
        self.eng.get_price_history(["AAPL"], force_refresh=True)
        assert mock_dl.call_count == 2

    @patch("data_sources.yahoo_engine.yf.download")
    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_force_refresh_does_not_retain_frames(self, mock_ctx, mock_dl):
        """The nightly universe step force-refreshes ~4,300 frames whose only consumer is the parquet
        it writes; holding them for the 4 h TTL kept ~100 MB resident with no reader."""
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        mock_dl.return_value = _yf_multi_df(["AAPL", "MSFT"])

        result = self.eng.get_price_history(["AAPL", "MSFT"], force_refresh=True)

        assert set(result) == {"AAPL", "MSFT"}
        assert self.eng.get_stats()["cached_keys"] == 0
        self.eng.get_price_history(["AAPL"])
        assert mock_dl.call_count == 2

    @patch("data_sources.yahoo_engine.yf.download")
    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_force_refresh_evicts_a_stale_cached_frame(self, mock_ctx, mock_dl):
        """Not storing alone would leave an earlier pre-close frame to be served to the next
        non-force reader, which fetch_daily_history() then writes over the fresh parquet."""
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        stale = _price_df()
        self.eng._set("history:AAPL:2y:1d", stale, ttl=3600)
        mock_dl.return_value = _yf_multi_df(["AAPL"])

        self.eng.get_price_history(["AAPL"], force_refresh=True)

        assert self.eng.get_stats()["cached_keys"] == 0
        mock_dl.return_value = _yf_multi_df(["AAPL"])
        refetched = self.eng.get_price_history(["AAPL"])["AAPL"]
        assert mock_dl.call_count == 2
        assert refetched is not stale

    @patch("data_sources.yahoo_engine.yf.download")
    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_only_missing_tickers_fetched(self, mock_ctx, mock_dl):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)

        # Pre-populate AAPL
        self.eng._set("history:AAPL:2y:1d", _price_df(), ttl=3600)

        # Second call: AAPL cached, MSFT not
        mock_dl.return_value = _yf_multi_df(["MSFT"])
        result = self.eng.get_price_history(["AAPL", "MSFT"])

        # yf.download should only have been called with MSFT
        called_tickers = mock_dl.call_args[0][0]
        assert "AAPL" not in called_tickers
        assert "MSFT" in called_tickers
        assert set(result.keys()) == {"AAPL", "MSFT"}

    @patch("data_sources.yahoo_engine.yf.download")
    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_deduplicates_ticker_list(self, mock_ctx, mock_dl):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        mock_dl.return_value = _yf_multi_df(["AAPL"])

        self.eng.get_price_history(["AAPL", "AAPL", "AAPL"])
        # Only one unique ticker should be in the download call
        called_tickers = mock_dl.call_args[0][0]
        assert called_tickers.count("AAPL") == 1

    @patch("data_sources.yahoo_engine.yf.download")
    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_failed_download_returns_empty_dict(self, mock_ctx, mock_dl):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        mock_dl.side_effect = RuntimeError("network error")

        result = self.eng.get_price_history(["AAPL"])
        assert result == {}

    @patch("data_sources.yahoo_engine.yf.download")
    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_empty_download_returns_empty_dict(self, mock_ctx, mock_dl):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        mock_dl.return_value = pd.DataFrame()

        result = self.eng.get_price_history(["AAPL"])
        assert result == {}

    @patch("data_sources.yahoo_engine.yf.download")
    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_period_and_interval_included_in_cache_key(self, mock_ctx, mock_dl):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        mock_dl.return_value = _yf_multi_df(["SPY"])

        self.eng.get_price_history(["SPY"], period="1y", interval="1d")
        self.eng.get_price_history(["SPY"], period="5d", interval="1d")
        # Different period → different key → two downloads
        assert mock_dl.call_count == 2

    @patch("data_sources.yahoo_engine.yf.download")
    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_repair_is_off_unless_the_caller_asks_for_it(self, mock_ctx, mock_dl):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        mock_dl.return_value = _yf_multi_df(["AAPL"])

        self.eng.get_price_history(["AAPL"])
        assert mock_dl.call_args.kwargs["repair"] is False
        self.eng.get_price_history(["MSFT"], repair=True)
        assert mock_dl.call_args.kwargs["repair"] is True

    @patch("data_sources.yahoo_engine.yf.download")
    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_dividend_actions_are_requested_with_repair_or_on_request(self, mock_ctx, mock_dl):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        mock_dl.return_value = _yf_multi_df(["AAPL"])

        self.eng.get_price_history(["AAPL"])
        assert mock_dl.call_args.kwargs["actions"] is False
        self.eng.get_price_history(["MSFT"], repair=True)
        assert mock_dl.call_args.kwargs["actions"] is True
        self.eng.get_price_history(["AAPL"], dividends=True)
        assert mock_dl.call_count == 3, "the plain answer cached above has no dividends"
        assert mock_dl.call_args.kwargs["actions"] is True and mock_dl.call_args.kwargs["repair"] is False

    @patch("data_sources.yahoo_engine.yf.download")
    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_repaired_and_plain_answers_are_cached_apart(self, mock_ctx, mock_dl):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        mock_dl.return_value = _yf_multi_df(["AAPL"])

        self.eng.get_price_history(["AAPL"], repair=True)
        self.eng.get_price_history(["AAPL"])
        assert mock_dl.call_count == 2
        self.eng.get_price_history(["AAPL"], repair=True)
        self.eng.get_price_history(["AAPL"])
        assert mock_dl.call_count == 2

    @patch("data_sources.yahoo_engine.yf.download")
    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_the_repaired_marker_column_never_reaches_a_caller(self, mock_ctx, mock_dl):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        bulk = _yf_multi_df(["AAPL", "MSFT"])
        for ticker in ("AAPL", "MSFT"):
            bulk[(ticker, "Repaired?")] = False
        bulk.loc[bulk.index[1], ("AAPL", "Repaired?")] = True
        mock_dl.return_value = bulk

        result = self.eng.get_price_history(["AAPL", "MSFT"], repair=True)
        assert all("Repaired?" not in df.columns for df in result.values())
        assert set(result["AAPL"].columns) == {"Open", "High", "Low", "Close", "Volume"}
        assert result["AAPL"].attrs[REPAIRED_DAYS_ATTR] == (bulk.index[1].strftime("%Y-%m-%d"),)
        assert result["MSFT"].attrs[REPAIRED_DAYS_ATTR] == ()

    @patch("data_sources.yahoo_engine.notify")
    @patch("data_sources.yahoo_engine.yf.download")
    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_empty_result_tracked_but_no_alert_before_threshold(self, mock_ctx, mock_dl, mock_notify):
        """Regression (2026-07-16): MSFT/META silently fell out of the nightly bulk download for
        weeks with zero notification — get_price_history had no gap tracker at all, unlike
        get_intraday's _track_intraday_gap_misses. This mirrors that same pattern for daily history."""
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        mock_dl.return_value = pd.DataFrame()

        result = self.eng.get_price_history(["MSFT"], force_refresh=True)
        assert result == {}
        assert "MSFT" in self.eng._history_gap_since
        assert "MSFT" not in self.eng._history_gap_alerted
        mock_notify.assert_not_called()

    @staticmethod
    def _bulk_with_failed_ticker(good: str, failed: str, failed_close_nan: bool = True) -> pd.DataFrame:
        df = _yf_multi_df([good, failed])
        df[(failed, "Close")] = np.nan if failed_close_nan else df[(failed, "Close")]
        return df

    @patch("data_sources.yahoo_engine.notify")
    @patch("data_sources.yahoo_engine.yf.download")
    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_all_nan_close_slice_is_omitted_and_tracked_as_a_gap(self, mock_ctx, mock_dl, mock_notify):
        """A ticker that fails inside a multi-ticker download comes back as an all-NaN column; it must
        count as missing so the gap tracker sees it and no caller reads key presence as success."""
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        mock_dl.return_value = self._bulk_with_failed_ticker("AAPL", "MSFT")

        result = self.eng.get_price_history(["AAPL", "MSFT"], force_refresh=True)

        assert set(result) == {"AAPL"}
        assert "MSFT" in self.eng._history_gap_since
        assert "AAPL" not in self.eng._history_gap_since
        mock_notify.assert_not_called()

    @patch("data_sources.yahoo_engine.notify")
    @patch("data_sources.yahoo_engine.yf.download")
    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_all_nan_close_slice_alerts_after_a_missed_nightly_run(self, mock_ctx, mock_dl, mock_notify):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        mock_dl.return_value = self._bulk_with_failed_ticker("AAPL", "MSFT")
        self.eng._history_gap_since["MSFT"] = time.time() - 31 * 3600

        self.eng.get_price_history(["AAPL", "MSFT"], force_refresh=True)

        assert "MSFT" in self.eng._history_gap_alerted
        mock_notify.assert_called_once()
        assert mock_notify.call_args.args[0] == "yahoo_history_gap_alert"
        assert "MSFT" in mock_notify.call_args.args[2]

    @patch("data_sources.yahoo_engine.notify")
    @patch("data_sources.yahoo_engine.yf.download")
    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_slice_with_some_nan_closes_is_kept(self, mock_ctx, mock_dl, mock_notify):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        bulk = self._bulk_with_failed_ticker("AAPL", "MSFT", failed_close_nan=False)
        bulk.loc[bulk.index[:3], ("MSFT", "Close")] = np.nan
        mock_dl.return_value = bulk

        result = self.eng.get_price_history(["AAPL", "MSFT"], force_refresh=True)

        assert set(result) == {"AAPL", "MSFT"}
        assert "MSFT" not in self.eng._history_gap_since

    @patch("data_sources.yahoo_engine.notify")
    @patch("data_sources.yahoo_engine.yf.download")
    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_persistent_gap_fires_one_aggregated_alert(self, mock_ctx, mock_dl, mock_notify):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        mock_dl.return_value = pd.DataFrame()
        # Simulate both tickers having been empty for longer than the alert threshold already.
        self.eng._history_gap_since["MSFT"] = time.time() - 31 * 3600
        self.eng._history_gap_since["META"] = time.time() - 45 * 3600

        self.eng.get_price_history(["MSFT", "META"], force_refresh=True)

        assert "MSFT" in self.eng._history_gap_alerted
        assert "META" in self.eng._history_gap_alerted
        mock_notify.assert_called_once()
        args, kwargs = mock_notify.call_args
        assert args[0] == "yahoo_history_gap_alert"
        assert "MSFT" in args[2] and "META" in args[2]

    @patch("data_sources.yahoo_engine.notify")
    @patch("data_sources.yahoo_engine.yf.download")
    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_recovery_clears_gap_and_fires_recovery_notice(self, mock_ctx, mock_dl, mock_notify):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        mock_dl.return_value = _yf_multi_df(["MSFT"])
        self.eng._history_gap_since["MSFT"] = time.time() - 31 * 3600
        self.eng._history_gap_alerted.add("MSFT")

        self.eng.get_price_history(["MSFT"], force_refresh=True)

        assert "MSFT" not in self.eng._history_gap_alerted
        assert "MSFT" not in self.eng._history_gap_since
        mock_notify.assert_called_once()
        args, kwargs = mock_notify.call_args
        assert args[0] == "yahoo_history_gap_alert"
        assert "MSFT" in args[2]


# ─── unusable repaired prices ─────────────────────────────────────────────────

def _download_answers(column: str = "Close", value: float = -5.0, bad: str = "AAPL", plain="clean"):
    """A yf.download stand-in: the repair=True answer holds one bad price for *bad*; the answer without repair is clean, empty or raises."""
    calls = []

    def download(asked, **kwargs):
        calls.append((list(asked), kwargs))
        if kwargs["repair"]:
            frame = _yf_multi_df(list(asked))
            for ticker in asked:
                frame[(ticker, "Repaired?")] = False
                frame.loc[frame.index[1], (ticker, "Repaired?")] = True
            if bad in asked:
                frame.loc[frame.index[3], (bad, column)] = value
            return frame
        if plain == "raises":
            raise RuntimeError("network error")
        if plain == "empty":
            return pd.DataFrame()
        return _yf_multi_df(list(asked))

    return calls, download


class TestUnusableRepairedPrices:

    @pytest.fixture(autouse=True)
    def _boundary_and_download(self, monkeypatch):
        boundary = MagicMock()
        boundary.return_value.__enter__.return_value = MagicMock()
        boundary.return_value.__exit__.return_value = False
        monkeypatch.setattr("data_sources.yahoo_engine.yahoo_connection_boundary", boundary)
        self.monkeypatch = monkeypatch

    def _serve(self, **options):
        calls, download = _download_answers(**options)
        self.monkeypatch.setattr("data_sources.yahoo_engine.yf.download", download)
        return calls

    def setup_method(self):
        self.eng = YahooEngine()

    @pytest.mark.parametrize("column", ["Close", "Open", "High", "Low"])
    def test_only_the_broken_ticker_is_downloaded_again_without_repair(self, column):
        calls = self._serve(column=column)

        result = self.eng.get_price_history(["AAPL", "MSFT"], repair=True)

        assert [(asked, kw["repair"], kw["actions"]) for asked, kw in calls] == [
            (["AAPL", "MSFT"], True, True), (["AAPL"], False, True)]
        assert (result["AAPL"][["Open", "High", "Low", "Close"]] > 0).all().all()
        assert REPAIRED_DAYS_ATTR not in result["AAPL"].attrs
        assert result["MSFT"].attrs[REPAIRED_DAYS_ATTR] == (result["MSFT"].index[1].strftime("%Y-%m-%d"),)
        cached = self.eng.get_price_history(["AAPL", "MSFT"], repair=True)
        assert len(calls) == 2
        pd.testing.assert_frame_equal(cached["AAPL"], result["AAPL"])

    @pytest.mark.parametrize("plain", ["raises", "empty"])
    def test_a_broken_ticker_is_left_out_when_the_second_download_gives_nothing(self, plain):
        calls = self._serve(plain=plain)

        result = self.eng.get_price_history(["AAPL", "MSFT"], repair=True)

        assert result.get("AAPL") is None
        assert (result["MSFT"]["Close"] > 0).all()
        assert calls[-1][0] == ["AAPL"] and calls[-1][1]["repair"] is False
        assert self.eng.get_price_history(["AAPL"], repair=True).get("AAPL") is None

    @pytest.mark.parametrize("plain, expected", [("raises", {"AAPL"}), ("empty", {"AAPL"}), ("clean", set())])
    def test_rejected_names_the_ticker_the_second_download_leaves_without_prices(self, plain, expected):
        self._serve(plain=plain)
        rejected = set()

        result = self.eng.get_price_history(["AAPL", "MSFT"], repair=True, force_refresh=True, rejected=rejected)

        assert rejected == expected
        assert set(result) == {"AAPL", "MSFT"} - expected

    @pytest.mark.parametrize("repair", [True, False])
    def test_rejected_leaves_out_a_ticker_yahoo_did_not_answer(self, repair):
        def download(asked, **kwargs):
            frame = _yf_multi_df(list(asked))
            frame["AAPL"] = np.nan
            return frame

        self.monkeypatch.setattr("data_sources.yahoo_engine.yf.download", download)
        rejected = set()

        result = self.eng.get_price_history(["AAPL", "MSFT"], repair=repair, force_refresh=True, rejected=rejected)

        assert set(result) == {"MSFT"} and rejected == set()

    def test_rejected_leaves_out_an_answer_that_is_impossible_without_repair_too(self):
        def download(asked, **kwargs):
            frame = _yf_multi_df(list(asked))
            frame.loc[frame.index[3], ("AAPL", "Close")] = -5.0
            return frame

        self.monkeypatch.setattr("data_sources.yahoo_engine.yf.download", download)
        rejected = set()

        result = self.eng.get_price_history(["AAPL", "MSFT"], repair=True, force_refresh=True, rejected=rejected)

        assert result["AAPL"]["Close"].min() == -5.0 and rejected == set()

    def test_a_plain_request_is_never_downloaded_twice(self):
        calls = []

        def download(asked, **kwargs):
            calls.append(kwargs["repair"])
            frame = _yf_multi_df(list(asked))
            frame.loc[frame.index[3], ("AAPL", "Close")] = -5.0
            return frame

        self.monkeypatch.setattr("data_sources.yahoo_engine.yf.download", download)
        self.eng.get_price_history(["AAPL"])
        assert calls == [False]

    @pytest.mark.parametrize("column", ["Open", "High", "Low"])
    def test_a_zero_open_high_or_low_is_ordinary(self, column):
        calls = self._serve(column=column, value=0.0)
        self.eng.get_price_history(["AAPL", "MSFT"], repair=True)
        assert len(calls) == 1

    @pytest.mark.parametrize("ticker", ["CL=F", "^TNX", "TNX_BASELINE"])
    def test_futures_indices_and_baselines_may_be_negative(self, ticker):
        calls = self._serve(bad=ticker)
        result = self.eng.get_price_history([ticker], repair=True)
        assert len(calls) == 1
        assert result[ticker]["Close"].min() == -5.0


# ─── TestGetIntraday ─────────────────────────────────────────────────────────

class TestGetIntraday:

    def setup_method(self):
        self.eng = YahooEngine()

    @patch("data_sources.yahoo_engine.yf.download")
    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_prepost_true_false_are_separate_cache_keys(self, mock_ctx, mock_dl):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        mock_dl.return_value = _yf_multi_df(["NVDA"])

        self.eng.get_intraday(["NVDA"], period="1d", interval="5m", prepost=False)
        self.eng.get_intraday(["NVDA"], period="1d", interval="5m", prepost=True)
        assert mock_dl.call_count == 2

    @patch("data_sources.yahoo_engine.yf.download")
    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_cached_intraday_not_refetched(self, mock_ctx, mock_dl):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        mock_dl.return_value = _yf_multi_df(["SPY"])

        self.eng.get_intraday(["SPY"], period="1d", interval="5m")
        self.eng.get_intraday(["SPY"], period="1d", interval="5m")
        assert mock_dl.call_count == 1

    @patch("data_sources.yahoo_engine.yf.download")
    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_returns_per_ticker_flat_dataframe(self, mock_ctx, mock_dl):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        mock_dl.return_value = _yf_multi_df(["QQQ", "SPY"])

        result = self.eng.get_intraday(["QQQ", "SPY"])
        assert "QQQ" in result
        assert "SPY" in result
        assert isinstance(result["QQQ"], pd.DataFrame)

    @patch("data_sources.yahoo_engine.notify")
    @patch("data_sources.yahoo_engine.yf.download")
    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_bulk_union_grid_nan_rows_are_dropped_per_ticker(self, mock_ctx, mock_dl, mock_notify):
        """A multi-ticker download is on the union of every ticker's bar times, so each ticker
        carries all-NaN rows for slots it did not trade — they must not reach the cache or a parquet."""
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        grid = pd.date_range("2026-10-12 12:20", periods=6, freq="5min", tz="UTC")
        cols = ["Open", "High", "Low", "Close", "Volume"]
        frames = {}
        for ticker, live in (("^GSPC", [0, 1, 2]), ("^N225", [3, 4]), ("^HOLIDAY", [])):
            values = np.full((len(grid), len(cols)), np.nan)
            values[live, :] = 100.0
            frames[ticker] = pd.DataFrame(values, index=grid, columns=cols)
        mock_dl.return_value = pd.concat(frames, axis=1)

        result = self.eng.get_intraday(["^GSPC", "^N225", "^HOLIDAY"])

        assert list(result["^GSPC"].index) == [t.tz_convert(None) for t in grid[[0, 1, 2]]]
        assert list(result["^N225"].index) == [t.tz_convert(None) for t in grid[[3, 4]]]
        assert result["^GSPC"]["Close"].notna().all()
        assert result["^HOLIDAY"].empty
        assert "^HOLIDAY" not in self.eng._intraday_gap_since
        mock_notify.assert_not_called()

    @patch("data_sources.yahoo_engine.suppress_yf_delisted_noise")
    @patch("data_sources.yahoo_engine.yf.download")
    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_suppresses_delisted_noise_around_fetch_and_always_clears_it(self, mock_ctx, mock_dl, mock_suppress):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        mock_dl.return_value = _yf_multi_df(["SPY"])

        self.eng.get_intraday(["SPY"])
        mock_suppress.assert_any_call(True)
        assert mock_suppress.call_args_list[-1] == call(False)

    @patch("data_sources.yahoo_engine.notify")
    @patch("data_sources.yahoo_engine.yf.download")
    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_empty_result_tracked_but_no_alert_before_threshold(self, mock_ctx, mock_dl, mock_notify):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        mock_dl.return_value = pd.DataFrame()

        result = self.eng.get_intraday(["LCJP.L"])
        assert result == {}
        assert "LCJP.L" in self.eng._intraday_gap_since
        assert not self.eng.is_intraday_gap_alerted("LCJP.L")
        mock_notify.assert_not_called()

    @patch("data_sources.yahoo_engine.notify")
    @patch("data_sources.yahoo_engine.yf.download")
    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_persistent_gap_fires_one_aggregated_alert(self, mock_ctx, mock_dl, mock_notify):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        mock_dl.return_value = pd.DataFrame()
        # Simulate both tickers having been empty for longer than the alert threshold already.
        self.eng._intraday_gap_since["LCJP.L"] = time.time() - 31 * 60
        self.eng._intraday_gap_since["SMGB.L"] = time.time() - 45 * 60

        self.eng.get_intraday(["LCJP.L", "SMGB.L"])

        assert self.eng.is_intraday_gap_alerted("LCJP.L")
        assert self.eng.is_intraday_gap_alerted("SMGB.L")
        mock_notify.assert_called_once()
        args, kwargs = mock_notify.call_args
        assert args[0] == "yahoo_intraday_gap_alert"
        assert "LCJP.L" in args[2] and "SMGB.L" in args[2]

    @patch("data_sources.yahoo_engine.notify")
    @patch("data_sources.yahoo_engine.yf.download")
    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_recovery_clears_gap_and_fires_recovery_notice(self, mock_ctx, mock_dl, mock_notify):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        mock_dl.return_value = _yf_multi_df(["LCJP.L"])
        self.eng._intraday_gap_since["LCJP.L"] = time.time() - 31 * 60
        self.eng._intraday_gap_alerted.add("LCJP.L")

        self.eng.get_intraday(["LCJP.L"])

        assert not self.eng.is_intraday_gap_alerted("LCJP.L")
        assert "LCJP.L" not in self.eng._intraday_gap_since
        mock_notify.assert_called_once()
        args, kwargs = mock_notify.call_args
        assert args[0] == "yahoo_intraday_gap_alert"
        assert "LCJP.L" in args[2]


# ─── TestSingleTickerMethods ──────────────────────────────────────────────────

class TestGetTickerInfo:

    def setup_method(self):
        self.eng = YahooEngine()

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_returns_info_dict(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        fake_info = {"symbol": "AAPL", "quoteType": "EQUITY", "marketCap": 3e12}

        with patch("data_sources.yahoo_engine.yf.Ticker") as mock_tk_cls:
            mock_tk_cls.return_value.info = fake_info
            result = self.eng.get_ticker_info("AAPL")

        assert result == fake_info

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_caches_result(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        fake_info = {"symbol": "AAPL", "quoteType": "EQUITY"}

        with patch("data_sources.yahoo_engine.yf.Ticker") as mock_tk_cls:
            mock_tk_cls.return_value.info = fake_info
            self.eng.get_ticker_info("AAPL")
            self.eng.get_ticker_info("AAPL")
            assert mock_tk_cls.call_count == 1

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_returns_none_on_exception(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)

        with patch("data_sources.yahoo_engine.yf.Ticker", side_effect=RuntimeError("no data")):
            result = self.eng.get_ticker_info("BAD")

        assert result is None

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_raise_errors_reraises_instead_of_returning_none(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)

        with patch("data_sources.yahoo_engine.yf.Ticker", side_effect=RuntimeError("HTTP 429")):
            with pytest.raises(RuntimeError):
                self.eng.get_ticker_info("BAD", raise_errors=True)

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_raise_errors_still_returns_none_for_an_empty_answer(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)

        with patch("data_sources.yahoo_engine.yf.Ticker") as mock_tk_cls:
            mock_tk_cls.return_value.info = {}
            assert self.eng.get_ticker_info("GONE", raise_errors=True) is None

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_asks_the_connection_boundary_to_raise_on_transient_errors(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)

        with patch("data_sources.yahoo_engine.yf.Ticker") as mock_tk_cls:
            mock_tk_cls.return_value.info = {"symbol": "AAPL"}
            self.eng.get_ticker_info("AAPL")

        mock_ctx.assert_called_once_with("Ticker Info: AAPL", raise_on_transient=True, dataset="info")


class TestYahooCallRetry:

    def test_backoff_sleeps_with_the_singleton_lock_released(self):
        import data_sources.yahoo_engine as ye
        from tools.network_engine import _TransientNetworkError

        attempts = []
        lock_state = []

        def boundary(ctx, raise_on_transient=False, dataset=None):
            attempts.append(raise_on_transient)
            if len(attempts) == 1:
                raise _TransientNetworkError("curl: (28) timed out")
            return MagicMock(__enter__=lambda s: "session", __exit__=lambda *a: False)

        with patch("data_sources.yahoo_engine.yahoo_connection_boundary", side_effect=boundary), \
             patch("data_sources.yahoo_engine.time.sleep", side_effect=lambda s: lock_state.append(ye._yf_singleton_lock._lock.locked())):
            assert ye._yahoo_call("ctx", lambda session: session) == "session"

        assert attempts == [True, True]
        assert lock_state == [False]
        assert not ye._yf_singleton_lock._lock.locked()

    def test_last_attempt_does_not_ask_for_a_transient_raise(self):
        import data_sources.yahoo_engine as ye
        from tools.network_engine import TRANSIENT_MAX_RETRIES, _TransientNetworkError

        flags = []

        def boundary(ctx, raise_on_transient=False, dataset=None):
            flags.append(raise_on_transient)
            if raise_on_transient:
                raise _TransientNetworkError("timed out")
            return MagicMock(__enter__=lambda s: "session", __exit__=lambda *a: False)

        with patch("data_sources.yahoo_engine.yahoo_connection_boundary", side_effect=boundary), \
             patch("data_sources.yahoo_engine.time.sleep"):
            assert ye._yahoo_call("ctx", lambda session: "result") == "result"

        assert flags == [True] * TRANSIENT_MAX_RETRIES + [False]

    def test_unlocked_call_never_takes_the_singleton_lock(self):
        import data_sources.yahoo_engine as ye

        seen = []

        def boundary(ctx, raise_on_transient=False, dataset=None):
            seen.append(ye._yf_singleton_lock._lock.locked())
            return MagicMock(__enter__=lambda s: "session", __exit__=lambda *a: False)

        with patch("data_sources.yahoo_engine.yahoo_connection_boundary", side_effect=boundary):
            ye._yahoo_call("ctx", lambda session: None, locked=False)

        assert seen == [False]

    @pytest.mark.parametrize("retry,failures,trips_since_ok,expected_calls,succeeds", [
        (True, 1, 1, 2, True),
        (True, 2, 2, 3, True),
        (True, 3, 2, 3, False),
        (True, 1, 3, 1, False),
        (False, 1, 1, 1, False),
    ])
    def test_only_an_opted_in_call_waits_out_a_rate_limit_and_tries_again(self, retry, failures, trips_since_ok, expected_calls, succeeds):
        import data_sources.yahoo_engine as ye

        calls, waits = [], []

        def fetch(session):
            calls.append(1)
            if len(calls) <= failures:
                raise ye._RateLimitedError("HTTP 429")
            return "info"

        boundary = MagicMock(__enter__=lambda s: "session", __exit__=lambda *a: False)
        with patch("data_sources.yahoo_engine.yahoo_connection_boundary", return_value=boundary), \
             patch("data_sources.yahoo_engine.yahoo_rate_limit_trips_since_ok", return_value=trips_since_ok), \
             patch("data_sources.yahoo_engine.wait_for_yahoo_rate_limit_reset", side_effect=lambda: waits.append(ye._yf_singleton_lock._lock.locked())):
            if succeeds:
                assert ye._yahoo_call("ctx", fetch, retry_rate_limit=retry) == "info"
            else:
                with pytest.raises(ye._RateLimitedError):
                    ye._yahoo_call("ctx", fetch, retry_rate_limit=retry)

        assert len(calls) == expected_calls
        assert len(waits) == 2 * expected_calls - 1, "one wait per lock entry and one before each retry"
        assert not any(waits), "the wait must not hold the singleton lock"


class TestGetQuoteSnapshot:

    def setup_method(self):
        self.eng = YahooEngine()

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_returns_regular_and_market_state(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)

        with patch("data_sources.yahoo_engine.yf.Ticker") as mock_tk_cls:
            mock_tk_cls.return_value.info = {
                "marketState": "REGULAR", "regularMarketPrice": 101.5,
                "regularMarketChange": 1.5, "regularMarketChangePercent": 1.5,
            }
            result = self.eng.get_quote_snapshot("AAPL")

        assert result["market_state"] == "REGULAR"
        assert result["regular_price"] == 101.5
        assert result["regular_change"] == 1.5
        assert result["pre_market_price"] is None
        assert result["post_market_price"] is None

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_returns_pre_market_fields(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)

        with patch("data_sources.yahoo_engine.yf.Ticker") as mock_tk_cls:
            mock_tk_cls.return_value.info = {
                "marketState": "PRE", "regularMarketPrice": 100.0,
                "preMarketPrice": 100.8, "preMarketChange": 0.8, "preMarketChangePercent": 0.8,
                "preMarketTime": 1795174200,
            }
            result = self.eng.get_quote_snapshot("AAPL")

        assert result["market_state"] == "PRE"
        assert result["pre_market_price"] == 100.8
        assert result["pre_market_time"] == 1795174200.0
        assert result["post_market_price"] is None
        assert result["post_market_time"] is None

    @pytest.mark.parametrize("sent,expected", [(1795174200, 1795174200.0), ("4:00PM EST", None), (None, None), (0, None), (True, None)])
    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_regular_market_time_is_parsed_as_an_epoch_or_none(self, mock_ctx, sent, expected):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)

        with patch("data_sources.yahoo_engine.yf.Ticker") as mock_tk_cls:
            mock_tk_cls.return_value.info = {"marketState": "CLOSED", "regularMarketPrice": 100.0, "regularMarketTime": sent}
            result = self.eng.get_quote_snapshot("AAPL")

        assert result["regular_market_time"] == expected

    @pytest.mark.parametrize("sent", ["4:00PM EST", None, 0, -5, True, float("nan")])
    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_a_tick_time_that_is_not_an_epoch_is_none(self, mock_ctx, sent):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)

        with patch("data_sources.yahoo_engine.yf.Ticker") as mock_tk_cls:
            mock_tk_cls.return_value.info = {
                "marketState": "POST", "regularMarketPrice": 100.0,
                "postMarketPrice": 99.0, "postMarketTime": sent,
            }
            result = self.eng.get_quote_snapshot("AAPL")

        assert result["post_market_price"] == 99.0
        assert result["post_market_time"] is None

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_caches_result(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)

        with patch("data_sources.yahoo_engine.yf.Ticker") as mock_tk_cls:
            mock_tk_cls.return_value.info = {"marketState": "CLOSED", "regularMarketPrice": 100.0}
            self.eng.get_quote_snapshot("^GSPC")
            self.eng.get_quote_snapshot("^GSPC")
            assert mock_tk_cls.call_count == 1

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_cache_key_independent_from_get_ticker_info(self, mock_ctx):
        """A prior get_ticker_info() call for the same ticker must not satisfy get_quote_snapshot()
        from its (much longer-lived) cache entry."""
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)

        with patch("data_sources.yahoo_engine.yf.Ticker") as mock_tk_cls:
            mock_tk_cls.return_value.info = {"marketState": "REGULAR", "regularMarketPrice": 100.0, "symbol": "^GSPC"}
            self.eng.get_ticker_info("^GSPC")
            result = self.eng.get_quote_snapshot("^GSPC")

        assert result["market_state"] == "REGULAR"
        assert mock_tk_cls.call_count == 2

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_returns_none_when_regular_market_price_missing(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)

        with patch("data_sources.yahoo_engine.yf.Ticker") as mock_tk_cls:
            mock_tk_cls.return_value.info = {"symbol": "^GSPC"}
            result = self.eng.get_quote_snapshot("^GSPC")

        assert result is None

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_returns_none_on_exception(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)

        with patch("data_sources.yahoo_engine.yf.Ticker", side_effect=RuntimeError("no data")):
            result = self.eng.get_quote_snapshot("BAD")

        assert result is None


class TestGetQuoteSnapshotChartFallback:
    """An index whose .info raises (yfinance's trailing-PEG request 404s) gets a price-only snapshot from chart metadata."""

    def setup_method(self):
        self.eng = YahooEngine()

    @staticmethod
    def _ticker(meta=None, meta_error=None):
        tk = MagicMock()
        type(tk).info = property(lambda self: (_ for _ in ()).throw(RuntimeError("Failed to generate key for symbol=^HSI")))
        if meta_error:
            tk.get_history_metadata.side_effect = meta_error
        else:
            tk.get_history_metadata.return_value = meta
        return tk

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_info_failure_builds_snapshot_from_chart_metadata(self, mock_ctx, caplog):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        meta = {"regularMarketPrice": 25500.0, "previousClose": 25000.0, "chartPreviousClose": 24000.0,
                "regularMarketTime": pd.Timestamp("2026-12-14 08:00", tz="UTC")}

        with patch("data_sources.yahoo_engine.yf.Ticker", return_value=self._ticker(meta)), caplog.at_level("DEBUG"):
            result = self.eng.get_quote_snapshot("^HSI")

        assert result["regular_price"] == 25500.0
        assert result["regular_previous_close"] == 25000.0
        assert result["regular_change"] == 500.0
        assert result["regular_change_pct"] == pytest.approx(2.0)
        assert result["regular_market_time"] == pd.Timestamp("2026-12-14 08:00", tz="UTC").timestamp()
        assert result["market_state"] is None
        assert all(v is None for k, v in result.items() if k.startswith(("pre_market", "post_market")))
        assert [r.levelname for r in caplog.records if "^HSI" in r.getMessage()] == ["WARNING"]
        assert not any(r.exc_info for r in caplog.records)

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_no_snapshot_without_previous_close(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)

        with patch("data_sources.yahoo_engine.yf.Ticker", return_value=self._ticker({"regularMarketPrice": 100.0, "chartPreviousClose": 90.0})):
            result = self.eng.get_quote_snapshot("^AXJO")

        assert result is None

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_fallback_snapshot_is_cached(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)

        with patch("data_sources.yahoo_engine.yf.Ticker", return_value=self._ticker({"regularMarketPrice": 100.0, "previousClose": 98.0})) as tk_cls:
            self.eng.get_quote_snapshot("^HSI")
            self.eng.get_quote_snapshot("^HSI")

        assert tk_cls.call_count == 2

    @pytest.mark.parametrize("meta,meta_error", [({}, None), ({"regularMarketPrice": None}, None), (None, RuntimeError("boom")), ({"regularMarketPrice": 100.0}, None)])
    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_both_failing_returns_none_with_one_warning(self, mock_ctx, caplog, meta, meta_error):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)

        with patch("data_sources.yahoo_engine.yf.Ticker", return_value=self._ticker(meta, meta_error)), caplog.at_level("DEBUG"):
            result = self.eng.get_quote_snapshot("GSPX.L")

        assert result is None
        assert [r.levelname for r in caplog.records if "GSPX.L" in r.getMessage()] == ["WARNING"]
        assert not any(r.exc_info for r in caplog.records)

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_working_info_never_touches_chart_metadata(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)

        with patch("data_sources.yahoo_engine.yf.Ticker") as tk_cls:
            tk_cls.return_value.info = {"marketState": "REGULAR", "regularMarketPrice": 101.5}
            result = self.eng.get_quote_snapshot("AAPL")

        assert result["market_state"] == "REGULAR"
        tk_cls.return_value.get_history_metadata.assert_not_called()

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_rate_limited_info_does_not_fall_back(self, mock_ctx, caplog):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        tk = MagicMock()
        type(tk).info = property(lambda self: (_ for _ in ()).throw(yahoo_engine_module._RateLimitedError("429")))

        with patch("data_sources.yahoo_engine.yf.Ticker", return_value=tk):
            assert self.eng.get_quote_snapshot("^HSI") is None

        tk.get_history_metadata.assert_not_called()


class TestGetOptionsExpirations:

    def setup_method(self):
        self.eng = YahooEngine()

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_returns_list_of_expiry_strings(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        exps = ("2025-07-18", "2025-08-15", "2025-09-19")

        with patch("data_sources.yahoo_engine.yf.Ticker") as mock_tk_cls:
            mock_tk_cls.return_value.options = exps
            result = self.eng.get_options_expirations("AAPL")

        assert result == list(exps)

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_caches_expirations(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)

        with patch("data_sources.yahoo_engine.yf.Ticker") as mock_tk_cls:
            mock_tk_cls.return_value.options = ("2025-07-18",)
            self.eng.get_options_expirations("AAPL")
            self.eng.get_options_expirations("AAPL")
            assert mock_tk_cls.call_count == 1

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_returns_none_on_exception(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)

        with patch("data_sources.yahoo_engine.yf.Ticker", side_effect=RuntimeError("boom")):
            assert self.eng.get_options_expirations("BAD") is None


class TestGetOptionsChain:

    def setup_method(self):
        self.eng = YahooEngine()

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_returns_calls_puts_tuple(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        calls_df = pd.DataFrame({"strike": [150.0], "lastPrice": [5.0]})
        puts_df  = pd.DataFrame({"strike": [150.0], "lastPrice": [4.5]})
        fake_chain = MagicMock(calls=calls_df, puts=puts_df)

        with patch("data_sources.yahoo_engine.yf.Ticker") as mock_tk_cls:
            mock_tk_cls.return_value.option_chain.return_value = fake_chain
            result = self.eng.get_options_chain("AAPL", "2025-07-18")

        assert result is not None
        calls, puts = result
        assert len(calls) == 1
        assert len(puts) == 1

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_caches_chain(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        fake_chain = MagicMock(calls=pd.DataFrame(), puts=pd.DataFrame())

        with patch("data_sources.yahoo_engine.yf.Ticker") as mock_tk_cls:
            mock_tk_cls.return_value.option_chain.return_value = fake_chain
            self.eng.get_options_chain("AAPL", "2025-07-18")
            self.eng.get_options_chain("AAPL", "2025-07-18")
            assert mock_tk_cls.call_count == 1


_RSS_TWO_ITEMS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
<item><title>Apple &amp; suppliers rally</title><link>https://example.test/a</link><guid>g-1</guid>
<pubDate>Mon, 12 Oct 2026 06:16:00 +0000</pubDate>
<description>&lt;p&gt;Shares &lt;b&gt;jumped&lt;/b&gt; on Monday.&lt;/p&gt;</description></item>
<item><title>Second headline</title><link>https://example.test/b</link><guid>g-2</guid>
<pubDate>Sun, 11 Oct 2026 20:00:00 +0100</pubDate><description></description></item>
<item><title>No date</title><link>https://example.test/c</link><guid>g-3</guid><description>x</description></item>
</channel></rss>"""

_RSS_EMPTY = '<?xml version="1.0"?><rss version="2.0"><channel></channel></rss>'


def _rss_session(status_code=200, text=_RSS_TWO_ITEMS):
    session = MagicMock()
    session.get.return_value = MagicMock(status_code=status_code, text=text)
    return session


def _boundary(mock_ctx, session):
    mock_ctx.return_value.__enter__ = lambda s: session
    mock_ctx.return_value.__exit__ = MagicMock(return_value=False)


class TestGetNews:

    def setup_method(self):
        self.eng = YahooEngine()

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_rss_items_use_nested_content_shape(self, mock_ctx):
        _boundary(mock_ctx, _rss_session())

        result = self.eng.get_news("AAPL")

        assert [i["content"]["title"] for i in result] == ["Apple & suppliers rally", "Second headline"]
        first = result[0]
        assert first["id"] == "g-1"
        assert first["content"]["summary"] == "Shares jumped on Monday."
        assert first["content"]["provider"] == {"displayName": "example.test"}
        assert first["content"]["pubDate"] == "2026-10-12T06:16:00Z"
        assert first["content"]["canonicalUrl"] == {"url": "https://example.test/a"}
        assert result[1]["content"]["pubDate"] == "2026-10-11T19:00:00Z"

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_rss_summary_has_the_feed_splits_repaired(self, mock_ctx):
        feed = (
            '<?xml version="1.0"?><rss version="2.0"><channel><item><title>T</title><link>https://www.tikr.com/blog/x</link>'
            "<guid>g-9</guid><pubDate>Mon, 12 Oct 2026 06:16:00 +0000</pubDate>"
            "<description>Key TakeawaysAlphabet is worth $3. 34 trillion.</description></item></channel></rss>"
        )
        _boundary(mock_ctx, _rss_session(text=feed))

        content = self.eng.get_news("GOOGL")[0]["content"]

        assert content["summary"] == "Key Takeaways Alphabet is worth $3.34 trillion."
        assert content["provider"]["displayName"] == "tikr.com"

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_feed_url_encodes_ticker(self, mock_ctx):
        session = _rss_session(text=_RSS_EMPTY)
        _boundary(mock_ctx, session)

        self.eng.get_news("^GSPC")

        assert "s=%5EGSPC&" in session.get.call_args.args[0]

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_empty_feed_is_an_authoritative_empty_list_and_cached(self, mock_ctx):
        session = _rss_session(text=_RSS_EMPTY)
        _boundary(mock_ctx, session)

        assert self.eng.get_news("VWRL.L") == []
        assert self.eng.get_news("VWRL.L") == []
        assert session.get.call_count == 1

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_force_refresh_skips_the_cached_headlines_and_replaces_them(self, mock_ctx):
        session = _rss_session(text=_RSS_EMPTY)
        _boundary(mock_ctx, session)
        assert self.eng.get_news("^TNX") == []

        fresh = _rss_session()
        _boundary(mock_ctx, fresh)
        assert len(self.eng.get_news("^TNX", force_refresh=True)) == 2
        assert len(self.eng.get_news("^TNX")) == 2
        assert fresh.get.call_count == 1

    @patch("data_sources.yahoo_engine.yf.Search")
    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_rss_error_status_falls_back_to_search_filtered_by_related_tickers(self, mock_ctx, mock_search):
        _boundary(mock_ctx, _rss_session(status_code=404, text="Not Found"))
        mock_search.return_value.news = [
            {"uuid": "u1", "title": "About AAPL", "publisher": "Reuters", "link": "https://example.test/s1",
             "providerPublishTime": 1791786960, "relatedTickers": ["AAPL", "SPY"]},
            {"uuid": "u2", "title": "About something else", "publisher": "AP", "link": "https://example.test/s2",
             "providerPublishTime": 1791786960, "relatedTickers": ["MSFT"]},
        ]

        result = self.eng.get_news("AAPL")

        assert [i["content"]["title"] for i in result] == ["About AAPL"]
        assert result[0]["content"]["provider"] == {"displayName": "Reuters"}
        assert result[0]["content"]["pubDate"].endswith("Z")

    @patch("data_sources.yahoo_engine.yf.Search")
    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_invalid_xml_falls_back_to_search(self, mock_ctx, mock_search):
        _boundary(mock_ctx, _rss_session(text="<html>blocked"))
        mock_search.return_value.news = []

        assert self.eng.get_news("AAPL") is None
        mock_search.assert_called_once()

    @patch("data_sources.yahoo_engine.yf.Search")
    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_empty_search_after_rss_failure_is_unavailable_and_not_cached(self, mock_ctx, mock_search):
        session = _rss_session(status_code=404, text="Not Found")
        _boundary(mock_ctx, session)
        mock_search.return_value.news = []

        assert self.eng.get_news("GSK.L") is None
        assert self.eng.get_news("GSK.L") is None
        assert session.get.call_count == 2

    @patch("data_sources.yahoo_engine.yf.Search")
    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_rss_success_never_calls_search(self, mock_ctx, mock_search):
        _boundary(mock_ctx, _rss_session())

        self.eng.get_news("AAPL")

        mock_search.assert_not_called()

    @pytest.mark.parametrize("error", [
        pytest.param("HTTP 500 from Yahoo Finance", id="server_error"),
        pytest.param("HTTP 429 from Yahoo Finance", id="rate_limit"),
        pytest.param("Yahoo connection timed out", id="transport_error"),
    ])
    @patch("data_sources.yahoo_engine.yf.Search")
    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_transient_news_failure_logs_one_line_without_traceback(self, mock_ctx, mock_search, error):
        from curl_cffi import requests as cffi_requests
        from data_sources.yahoo_transport import _RateLimitedError
        from tools.network_engine import _TransientHTTPError

        error_type = {
            "HTTP 500 from Yahoo Finance": _TransientHTTPError,
            "HTTP 429 from Yahoo Finance": _RateLimitedError,
            "Yahoo connection timed out": cffi_requests.exceptions.Timeout,
        }[error]
        error = error_type(error)
        session = MagicMock()
        session.get.side_effect = error
        _boundary(mock_ctx, session)

        with patch("data_sources.yahoo_engine.logger.warning") as mock_warning, \
             patch("data_sources.yahoo_engine.logger.error") as mock_error:
            assert self.eng.get_news("SWDA.L") is None

        mock_warning.assert_called_once_with("get_news failed for %s: %s", "SWDA.L", error)
        mock_error.assert_not_called()
        mock_search.assert_not_called()

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_returns_none_on_exception(self, mock_ctx):
        session = MagicMock()
        session.get.side_effect = RuntimeError("net")
        _boundary(mock_ctx, session)

        with patch("data_sources.yahoo_engine.logger.error") as mock_error:
            assert self.eng.get_news("BAD") is None

        mock_error.assert_called_once_with("get_news failed for %s", "BAD", exc_info=True)


class TestNewsItemText:
    def test_nested_content_shape(self):
        item = {"content": {"title": "T", "summary": "S", "provider": {"displayName": "Reuters"}}}
        assert news_item_text(item) == ("T", "S", "Reuters")

    def test_flat_legacy_shape(self):
        assert news_item_text({"title": "T", "publisher": "AP"}) == ("T", "", "AP")

    def test_publisher_key_wins_over_provider(self):
        item = {"content": {"title": "T", "publisher": "AP", "provider": {"displayName": "Reuters"}}}
        assert news_item_text(item)[2] == "AP"

    def test_missing_fields_are_empty_strings(self):
        assert news_item_text({"content": {"title": None, "provider": None}}) == ("", "", "")


class TestNewsItemPublishedAt:
    def test_second_timestamp_returned_as_float(self):
        assert news_item_published_at({"providerPublishTime": 1717840000}) == 1717840000.0

    def test_millisecond_timestamp_converted_to_seconds(self):
        assert news_item_published_at({"providerPublishTime": 1717840000000}) == 1717840000.0

    def test_iso_string_in_content_parsed_as_utc(self):
        item = {"content": {"pubDate": "2024-06-08T12:00:00Z"}}
        assert news_item_published_at(item) == 1717848000.0

    def test_naive_iso_string_treated_as_utc(self):
        item = {"pubDate": "2024-06-08T12:00:00"}
        assert news_item_published_at(item) == 1717848000.0

    def test_missing_timestamp_returns_zero(self):
        assert news_item_published_at({}) == 0.0

    def test_unparseable_string_returns_zero(self):
        assert news_item_published_at({"content": {"pubDate": "not-a-date"}}) == 0.0


class TestGetInsiderTransactions:

    def setup_method(self):
        self.eng = YahooEngine()

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_returns_dataframe(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        df = pd.DataFrame({"Insider": ["CEO"], "Value": ["$1M"]})

        with patch("data_sources.yahoo_engine.yf.Ticker") as mock_tk_cls:
            mock_tk_cls.return_value.insider_transactions = df
            mock_tk_cls.return_value.get_insider_transactions.return_value = df
            result = self.eng.get_insider_transactions("AAPL")

        assert result is not None
        assert len(result) == 1

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_caches_transactions(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        df = pd.DataFrame({"Insider": ["CFO"]})

        with patch("data_sources.yahoo_engine.yf.Ticker") as mock_tk_cls:
            mock_tk_cls.return_value.insider_transactions = df
            self.eng.get_insider_transactions("AAPL")
            self.eng.get_insider_transactions("AAPL")
            assert mock_tk_cls.call_count == 1


class TestGetUpgradesDowngrades:

    def setup_method(self):
        self.eng = YahooEngine()

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_returns_and_caches_the_frame(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        df = pd.DataFrame({"Firm": ["Acme"], "Action": ["up"]})

        with patch("data_sources.yahoo_engine.yf.Ticker") as mock_tk_cls:
            mock_tk_cls.return_value.upgrades_downgrades = df
            assert len(self.eng.get_upgrades_downgrades("AAPL")) == 1
            self.eng.get_upgrades_downgrades("AAPL")
            assert mock_tk_cls.call_count == 1

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_no_coverage_is_an_empty_frame_not_a_failure(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)

        with patch("data_sources.yahoo_engine.yf.Ticker") as mock_tk_cls:
            mock_tk_cls.return_value.upgrades_downgrades = None
            result = self.eng.get_upgrades_downgrades("AAPL")

        assert result is not None and result.empty

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_failed_call_is_none_and_not_cached(self, mock_ctx):
        mock_ctx.return_value.__enter__ = MagicMock(side_effect=RuntimeError("boom"))
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)

        with patch("data_sources.yahoo_engine.yf.Ticker"):
            assert self.eng.get_upgrades_downgrades("AAPL") is None
        assert "upgrades_downgrades:AAPL" not in self.eng._cache


class TestAlertFeedCacheLifetime:
    """The daily alert jobs must not be answered from the previous day's cache entry."""

    @pytest.mark.parametrize("method, attribute", [
        ("get_insider_transactions", "insider_transactions"),
        ("get_upgrades_downgrades", "upgrades_downgrades"),
    ])
    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_next_days_call_fetches_again(self, mock_ctx, method, attribute):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        fetch = getattr(YahooEngine(), method)
        start = time.time()

        with patch("data_sources.yahoo_engine.yf.Ticker") as mock_tk_cls:
            setattr(mock_tk_cls.return_value, attribute, pd.DataFrame({"Firm": ["Acme"]}))
            calls = []
            for offset in (0, 300, 23 * 3600 + 50 * 60, 23 * 3600 + 55 * 60):
                with patch("data_sources.yahoo_engine.time.time", return_value=start + offset):
                    fetch("TSTTTL")
                calls.append(mock_tk_cls.call_count)

        assert calls == [1, 1, 2, 2]


class TestUpgradesDowngradesNoCoverageNoise:

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_no_fundamentals_record_is_demoted_during_the_call(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        record = logging.LogRecord("yfinance", logging.ERROR, __file__, 1,
                                   "HTTP Error 404: No fundamentals data found for symbol: TSTNOCOV", None, None)

        def fake_ticker(*args, **kwargs):
            yt._YfErrorNoiseFilter().filter(record)
            return MagicMock(upgrades_downgrades=None)

        with patch("data_sources.yahoo_engine.yf.Ticker", side_effect=fake_ticker):
            assert YahooEngine().get_upgrades_downgrades("TSTNOCOV").empty

        assert record.levelno == logging.DEBUG


class TestGetEarningsDates:

    def setup_method(self):
        self.eng = YahooEngine()

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_returns_dataframe(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        df = pd.DataFrame({"EPS": [2.5]}, index=pd.to_datetime(["2025-01-28"]))

        with patch("data_sources.yahoo_engine.yf.Ticker") as mock_tk_cls:
            mock_tk_cls.return_value.get_earnings_dates.return_value = df
            result = self.eng.get_earnings_dates("AAPL", limit=5)

        assert result is not None
        assert len(result) == 1

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_limit_included_in_cache_key(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        df = pd.DataFrame({"EPS": [1.0]}, index=pd.to_datetime(["2025-01-28"]))

        with patch("data_sources.yahoo_engine.yf.Ticker") as mock_tk_cls:
            mock_tk_cls.return_value.get_earnings_dates.return_value = df
            self.eng.get_earnings_dates("AAPL", limit=5)
            self.eng.get_earnings_dates("AAPL", limit=10)
            assert mock_tk_cls.call_count == 2


class TestGetFxRate:

    def setup_method(self):
        self.eng = YahooEngine()

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_returns_float(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        df = pd.DataFrame({"Close": [1.2650]}, index=pd.to_datetime(["2025-06-01"]))

        with patch("data_sources.yahoo_engine.yf.Ticker") as mock_tk_cls:
            mock_tk_cls.return_value.history.return_value = df
            result = self.eng.get_fx_rate("GBPUSD=X")

        assert result == pytest.approx(1.2650)

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_caches_rate(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        df = pd.DataFrame({"Close": [1.27]}, index=pd.to_datetime(["2025-06-01"]))

        with patch("data_sources.yahoo_engine.yf.Ticker") as mock_tk_cls:
            mock_tk_cls.return_value.history.return_value = df
            self.eng.get_fx_rate("GBPUSD=X")
            self.eng.get_fx_rate("GBPUSD=X")
            assert mock_tk_cls.call_count == 1

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_returns_none_on_empty_history(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)

        with patch("data_sources.yahoo_engine.yf.Ticker") as mock_tk_cls:
            mock_tk_cls.return_value.history.return_value = pd.DataFrame()
            result = self.eng.get_fx_rate("GBPUSD=X")

        assert result is None

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_returns_none_on_exception(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)

        with patch("data_sources.yahoo_engine.yf.Ticker", side_effect=RuntimeError("net")):
            assert self.eng.get_fx_rate("GBPUSD=X") is None

    def test_returns_none_when_the_fetch_does_not_finish_in_time(self, monkeypatch):
        import threading
        from helpers import cache_refresh_helpers as refresh_helpers

        release = threading.Event()
        monkeypatch.setattr(refresh_helpers, "CACHE_REFRESH_AWAIT_TIMEOUT_SECONDS", 0.2)
        try:
            with patch.object(self.eng, "_refresh_fx_rate", side_effect=lambda pair: release.wait(10) or 1.1):
                assert self.eng.get_fx_rate("ZZSTUCK=X") is None
        finally:
            release.set()
            refresh_helpers._pending["fx:ZZSTUCK=X"].result(timeout=10)


class _FundsDataAccessedAfterClose:
    """Simulates yfinance's lazy top_holdings/sector_weightings properties, which trigger their
    own network fetch on first access — raises exactly like curl_cffi's real SessionClosed error
    if accessed after the yahoo_connection_boundary session context has already exited."""

    def __init__(self, session_state, top_holdings=None, sector_weightings=None):
        self._session_state = session_state
        self._top_holdings = top_holdings
        self._sector_weightings = sector_weightings

    @property
    def top_holdings(self):
        if self._session_state["closed"]:
            raise RuntimeError("Session is closed, cannot send request.")
        return self._top_holdings

    @property
    def sector_weightings(self):
        if self._session_state["closed"]:
            raise RuntimeError("Session is closed, cannot send request.")
        return self._sector_weightings


class TestGetFundHoldings:

    def setup_method(self):
        self.eng = YahooEngine()

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_returns_dataframe(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        holdings_df = pd.DataFrame({"Symbol": ["NVDA", "MSFT"], "holdingPercent": [15.0, 12.0]})
        fake_funds = MagicMock(top_holdings=holdings_df)

        with patch("data_sources.yahoo_engine.yf.Ticker") as mock_tk_cls:
            mock_tk_cls.return_value.get_funds_data.return_value = fake_funds
            result = self.eng.get_fund_holdings("SMGB.L")

        assert result is not None
        assert len(result) == 2

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_top_holdings_read_before_session_closes(self, mock_ctx):
        """Regression test: top_holdings must be read inside the connection boundary, not after
        it exits — reading it after would raise SessionClosed on every real call (found 2026-07-13,
        the reason stock_signals.top_holdings stayed empty for every held ETF)."""
        session_state = {"closed": False}
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()

        def _exit(*_args):
            session_state["closed"] = True
            return False

        mock_ctx.return_value.__exit__ = _exit
        holdings_df = pd.DataFrame({"Symbol": ["NVDA", "MSFT"], "holdingPercent": [15.0, 12.0]})
        fake_funds = _FundsDataAccessedAfterClose(session_state, top_holdings=holdings_df)

        with patch("data_sources.yahoo_engine.yf.Ticker") as mock_tk_cls:
            mock_tk_cls.return_value.get_funds_data.return_value = fake_funds
            result = self.eng.get_fund_holdings("SMGB.L")

        assert result is not None
        assert len(result) == 2


class TestGetFundSectorWeightings:

    def setup_method(self):
        self.eng = YahooEngine()

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_returns_dict(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        weights = {"technology": 0.38, "financial_services": 0.12}
        fake_funds = MagicMock(sector_weightings=weights)

        with patch("data_sources.yahoo_engine.yf.Ticker") as mock_tk_cls:
            mock_tk_cls.return_value.get_funds_data.return_value = fake_funds
            result = self.eng.get_fund_sector_weightings("GSPX.L")

        assert result == weights

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_sector_weightings_read_before_session_closes(self, mock_ctx):
        session_state = {"closed": False}
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()

        def _exit(*_args):
            session_state["closed"] = True
            return False

        mock_ctx.return_value.__exit__ = _exit
        weights = {"technology": 0.38, "financial_services": 0.12}
        fake_funds = _FundsDataAccessedAfterClose(session_state, sector_weightings=weights)

        with patch("data_sources.yahoo_engine.yf.Ticker") as mock_tk_cls:
            mock_tk_cls.return_value.get_funds_data.return_value = fake_funds
            result = self.eng.get_fund_sector_weightings("GSPX.L")

        assert result == weights

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_returns_none_on_exception(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)

        with patch("data_sources.yahoo_engine.yf.Ticker", side_effect=RuntimeError("net")):
            assert self.eng.get_fund_sector_weightings("GSPX.L") is None


class TestGetTickerActions:

    def setup_method(self):
        self.eng = YahooEngine()

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_returns_dataframe(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        actions_df = pd.DataFrame({"Dividends": [0.25], "Stock Splits": [0.0]},
                                   index=pd.to_datetime(["2025-05-15"]))

        with patch("data_sources.yahoo_engine.yf.Ticker") as mock_tk_cls:
            mock_tk_cls.return_value.actions = actions_df
            result = self.eng.get_ticker_actions("AAPL")

        assert result is not None
        assert "Dividends" in result.columns


class TestGetUnadjustedHistory:

    def setup_method(self):
        self.eng = YahooEngine()

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_index_becomes_naive_exchange_local_dates_and_is_cached(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        index = pd.DatetimeIndex(["2024-03-04 00:00", "2024-03-05 00:00"], tz="Asia/Tokyo")
        frame = pd.DataFrame({"Close": [10.0, 11.0]}, index=index)

        with patch("data_sources.yahoo_engine.yf.Ticker") as mock_tk_cls:
            mock_tk_cls.return_value.history.return_value = frame
            first = self.eng.get_unadjusted_history("7203.T")
            second = self.eng.get_unadjusted_history("7203.T")

        assert first.index.tz is None
        assert [d.date().isoformat() for d in first.index] == ["2024-03-04", "2024-03-05"]
        assert second is first
        mock_tk_cls.return_value.history.assert_called_once_with(period="max", auto_adjust=False)

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_returns_none_on_exception(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)

        with patch("data_sources.yahoo_engine.yf.Ticker", side_effect=RuntimeError("net")):
            assert self.eng.get_unadjusted_history("AMZN") is None


# ─── TestGetSessionShape ─────────────────────────────────────────────────────

class TestGetSessionShape:

    def setup_method(self):
        self.eng = YahooEngine()

    def _meta(self, meta):
        ticker = MagicMock()
        ticker.get_history_metadata.return_value = meta
        return patch("data_sources.yahoo_engine.yf.Ticker", return_value=ticker), patch("data_sources.yahoo_engine.yahoo_connection_boundary"), ticker

    def test_returns_timezone_and_regular_window_end_and_caches(self):
        meta = {"exchangeTimezoneName": "America/Chicago",
                "currentTradingPeriod": {"regular": {
                    "start": pd.Timestamp(1791548400, unit="s", tz="America/Chicago"),
                    "end": pd.Timestamp(1791572400, unit="s", tz="America/Chicago")}}}
        yf_patch, boundary, ticker = self._meta(meta)
        with yf_patch, boundary:
            first = _REAL_GET_SESSION_SHAPE(self.eng, "^TNX")
            second = _REAL_GET_SESSION_SHAPE(self.eng, "^TNX")
        assert first == second == {"tz": "America/Chicago", "regular_end": 1791572400}
        assert ticker.get_history_metadata.call_count == 1

    def test_missing_window_returns_none_and_is_not_cached(self):
        yf_patch, boundary, ticker = self._meta({"exchangeTimezoneName": "America/Chicago"})
        with yf_patch, boundary:
            assert _REAL_GET_SESSION_SHAPE(self.eng, "^TNX") is None
            assert _REAL_GET_SESSION_SHAPE(self.eng, "^TNX") is None
        assert ticker.get_history_metadata.call_count == 2

    def test_yahoo_error_returns_none(self):
        ticker = MagicMock()
        ticker.get_history_metadata.side_effect = RuntimeError("boom")
        with patch("data_sources.yahoo_engine.yf.Ticker", return_value=ticker), patch("data_sources.yahoo_engine.yahoo_connection_boundary"):
            assert _REAL_GET_SESSION_SHAPE(self.eng, "GC=F") is None


# ─── TestInvalidate ───────────────────────────────────────────────────────────

class TestInvalidate:

    def setup_method(self):
        self.eng = YahooEngine()

    def test_invalidate_specific_ticker_removes_its_keys(self):
        self.eng._set("history:AAPL:2y:1d", _price_df(), ttl=3600)
        self.eng._set("info:AAPL", {"symbol": "AAPL"}, ttl=3600)
        self.eng._set("history:MSFT:2y:1d", _price_df(), ttl=3600)

        self.eng.invalidate("AAPL")

        assert self.eng._get("history:AAPL:2y:1d") is None
        assert self.eng._get("info:AAPL") is None
        assert self.eng._get("history:MSFT:2y:1d") is not None

    def test_invalidate_none_clears_all(self):
        self.eng._set("history:AAPL:2y:1d", _price_df(), ttl=3600)
        self.eng._set("history:MSFT:2y:1d", _price_df(), ttl=3600)
        self.eng._set("info:NVDA", {}, ttl=3600)

        self.eng.invalidate()

        with self.eng._lock:
            assert len(self.eng._cache) == 0

    def test_invalidate_nonexistent_ticker_does_not_raise(self):
        self.eng.invalidate("GHOST")

    def test_invalidate_only_removes_matching_ticker(self):
        self.eng._set("history:AAPL:2y:1d", _price_df(), ttl=3600)
        self.eng._set("history:AAPLX:2y:1d", _price_df(), ttl=3600)

        self.eng.invalidate("AAPL")

        # AAPLX should still be present (no false substring match)
        assert self.eng._get("history:AAPLX:2y:1d") is not None


# ─── TestStats ────────────────────────────────────────────────────────────────

class TestStats:

    def setup_method(self):
        self.eng = YahooEngine()

    def test_zero_requests_returns_zero_hit_rate(self):
        stats = self.eng.get_stats()
        assert stats["hit_rate_pct"] == 0.0
        assert stats["hits"] == 0
        assert stats["misses"] == 0

    def test_all_hits_returns_100_pct(self):
        self.eng._set("k", "v", ttl=3600)
        self.eng._get("k")
        self.eng._get("k")
        stats = self.eng.get_stats()
        assert stats["hit_rate_pct"] == 100.0

    def test_half_hits_returns_50_pct(self):
        self.eng._set("k", "v", ttl=3600)
        self.eng._get("k")       # hit
        self.eng._get("missing") # miss
        stats = self.eng.get_stats()
        assert stats["hit_rate_pct"] == 50.0

    def test_cached_keys_count(self):
        self.eng._set("a", "1", ttl=3600)
        self.eng._set("b", "2", ttl=3600)
        assert self.eng.get_stats()["cached_keys"] == 2

    def test_invalidate_reduces_cached_keys(self):
        self.eng._set("history:AAPL:2y:1d", _price_df(), ttl=3600)
        self.eng._set("history:MSFT:2y:1d", _price_df(), ttl=3600)
        self.eng.invalidate("AAPL")
        assert self.eng.get_stats()["cached_keys"] == 1


class TestFetchMarketCaps:
    @staticmethod
    def _fetch(tickers, **get_raw_json):
        with patch("data_sources.yahoo_engine.yahoo_connection_boundary"), patch("data_sources.yahoo_engine.YfData") as data:
            data.return_value.get_raw_json.configure_mock(**get_raw_json)
            return YahooEngine().fetch_market_caps(tickers), data.return_value.get_raw_json

    def test_one_request_for_the_batch_and_only_stocks_with_a_cap_and_its_currency(self):
        quotes = [
            {"symbol": "AAPL", "quoteType": "EQUITY", "currency": "USD", "marketCap": 3_000_000_000_000},
            {"symbol": "CPG.L", "quoteType": "EQUITY", "currency": "USD", "marketCap": 62_128_226_304},
            {"symbol": "COPR.L", "quoteType": "EQUITY", "currency": "USD"},
            {"symbol": "SPY", "quoteType": "ETF", "currency": "USD", "marketCap": 600_000_000_000},
        ]
        caps, request = self._fetch(["AAPL", "CPG.L", "COPR.L", "SPY"], return_value={"quoteResponse": {"result": quotes, "error": None}})
        assert caps == {"AAPL": (3_000_000_000_000, "USD"), "CPG.L": (62_128_226_304, "USD")}
        request.assert_called_once()
        assert request.call_args.kwargs["params"] == {"symbols": "AAPL,CPG.L,COPR.L,SPY", "formatted": "false", "fields": "marketCap,currency,quoteType"}

    @pytest.mark.parametrize("answer", [{"side_effect": RuntimeError("HTTP 400")}, {"return_value": {"finance": {"error": "Unauthorized"}}}])
    def test_a_failed_call_or_another_answer_shape_raises(self, answer):
        with pytest.raises((RuntimeError, KeyError)):
            self._fetch(["AAPL"], **answer)


# ─── TestIsinListings ────────────────────────────────────────────────────────

class TestIsinListings:

    def setup_method(self):
        self.eng = YahooEngine()

    def _mock_session(self, json_body, raise_for_status=None):
        fake_resp = MagicMock()
        fake_resp.json.return_value = json_body
        if raise_for_status is not None:
            fake_resp.raise_for_status.side_effect = raise_for_status
        fake_session = MagicMock()
        fake_session.get.return_value = fake_resp
        mock_ctx = MagicMock()
        mock_ctx.__enter__ = lambda s: fake_session
        mock_ctx.__exit__ = MagicMock(return_value=False)
        return mock_ctx, fake_session

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_returns_every_quote_with_its_exchange_code(self, mock_ctx):
        mock_ctx.return_value, session = self._mock_session({"quotes": [
            {"symbol": "ELEC.PA", "exchange": "PAR", "quoteType": "EQUITY"},
            {"symbol": "ELEC.F", "exchange": "FRA", "quoteType": "EQUITY"},
            {"symbol": "ELEC.XX", "quoteType": "EQUITY"},
            {"exchange": "PAR"},
        ]})
        assert self.eng.isin_listings("FR0000031023") == [
            {"symbol": "ELEC.PA", "exchange": "PAR", "quote_type": "EQUITY"},
            {"symbol": "ELEC.F", "exchange": "FRA", "quote_type": "EQUITY"},
            {"symbol": "ELEC.XX", "exchange": None, "quote_type": "EQUITY"},
        ]
        assert "q=FR0000031023" in session.get.call_args.args[0]

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_no_quotes_is_an_empty_list(self, mock_ctx):
        mock_ctx.return_value, _ = self._mock_session({"quotes": []})
        assert self.eng.isin_listings("FI0009000202") == []

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_http_error_raises_and_is_not_cached(self, mock_ctx):
        mock_ctx.return_value, _ = self._mock_session({}, raise_for_status=RuntimeError("HTTP 429"))
        with pytest.raises(RuntimeError, match="429"):
            self.eng.isin_listings("XX0000000010")
        mock_ctx.return_value, _ = self._mock_session({"quotes": [{"symbol": "A.PA", "exchange": "PAR"}]})
        assert self.eng.isin_listings("XX0000000010")[0]["symbol"] == "A.PA"

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_connection_error_raises(self, mock_ctx):
        mock_ctx.side_effect = RuntimeError("connection refused")
        with pytest.raises(RuntimeError):
            self.eng.isin_listings("XX0000000011")

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_caches_result_including_an_empty_one(self, mock_ctx):
        mock_ctx.return_value, _ = self._mock_session({"quotes": []})
        assert self.eng.isin_listings("XX0000000012") == []
        mock_ctx.reset_mock()
        assert self.eng.isin_listings("XX0000000012") == []
        mock_ctx.assert_not_called()


# ─── TestGetAnnualFinancials ──────────────────────────────────────────────────

class TestGetAnnualFinancials:

    def setup_method(self):
        self.eng = YahooEngine()

    def _fake_tk(self, bs=None, fin=None, cf=None):
        mock_tk = MagicMock()
        mock_tk.balance_sheet = bs if bs is not None else pd.DataFrame()
        mock_tk.income_stmt  = fin if fin is not None else pd.DataFrame()
        mock_tk.cash_flow    = cf if cf is not None else pd.DataFrame()
        return mock_tk

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_returns_three_tuple(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        bs  = pd.DataFrame({"TotalAssets": [1e9]})
        fin = pd.DataFrame({"TotalRevenue": [5e8]})
        cf  = pd.DataFrame({"FreeCashFlow": [1e8]})

        with patch("data_sources.yahoo_engine.yf.Ticker") as mock_tk_cls:
            mock_tk_cls.return_value = self._fake_tk(bs, fin, cf)
            result = self.eng.get_annual_financials("AAPL")

        assert len(result) == 3
        r_bs, r_fin, r_cf = result
        assert r_bs is not None and len(r_bs) == 1
        assert r_fin is not None and len(r_fin) == 1
        assert r_cf is not None and len(r_cf) == 1

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_empty_dataframes_return_none_elements(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)

        with patch("data_sources.yahoo_engine.yf.Ticker") as mock_tk_cls:
            mock_tk_cls.return_value = self._fake_tk()
            bs, fin, cf = self.eng.get_annual_financials("EMPTY")

        assert bs is None and fin is None and cf is None

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_caches_result(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        bs = pd.DataFrame({"TotalAssets": [1e9]})

        with patch("data_sources.yahoo_engine.yf.Ticker") as mock_tk_cls:
            mock_tk_cls.return_value = self._fake_tk(bs=bs)
            self.eng.get_annual_financials("AAPL")
            self.eng.get_annual_financials("AAPL")
            assert mock_tk_cls.call_count == 1

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_an_answer_cut_short_by_a_rate_limit_is_fetched_again(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        frame = pd.DataFrame({"TotalAssets": [1e9]})

        with patch("data_sources.yahoo_engine.yf.Ticker") as mock_tk_cls:
            mock_tk_cls.return_value = self._fake_tk(bs=frame)
            with patch("data_sources.yahoo_engine.yahoo_rate_limit_trips", side_effect=[0, 1]):
                assert self.eng.get_annual_financials("CUT")[2] is None
            mock_tk_cls.return_value = self._fake_tk(frame, frame, frame)
            assert self.eng.get_annual_financials("CUT")[2] is not None

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_returns_three_nones_on_exception(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)

        with patch("data_sources.yahoo_engine.yf.Ticker", side_effect=RuntimeError("network")):
            result = self.eng.get_annual_financials("BAD")

        assert result == (None, None, None)


# ─── TestGetTrailingCashFlow ──────────────────────────────────────────────────

class TestGetTrailingCashFlow:

    def _get(self, frame=None, *, error=None, failed=False):
        ticker = MagicMock()
        ticker.ttm_cash_flow = frame
        with patch("data_sources.yahoo_engine.yahoo_connection_boundary") as boundary, \
             patch("data_sources.yahoo_engine.yf.Ticker", return_value=ticker, side_effect=error), \
             patch("data_sources.yahoo_engine.last_call_failed", return_value=failed):
            boundary.return_value.__enter__ = lambda s: MagicMock()
            boundary.return_value.__exit__ = MagicMock(return_value=False)
            return YahooEngine().get_trailing_cash_flow("ZZCASH")

    def test_the_lines_of_the_one_column_and_its_end_date(self):
        frame = pd.DataFrame({pd.Timestamp("2026-06-30"): [80, 100.0, np.nan]},
                             index=["Free Cash Flow", "Operating Cash Flow", "Capital Expenditure"])
        assert self._get(frame) == {"as_of": "2026-06-30", "Free Cash Flow": 80.0, "Operating Cash Flow": 100.0}

    def test_an_empty_frame_means_yahoo_has_none(self):
        assert self._get(pd.DataFrame()) == {}

    def test_an_empty_frame_of_a_failed_request_is_a_failed_call(self):
        assert self._get(pd.DataFrame(), failed=True) is None

    def test_an_exception_is_a_failed_call(self):
        assert self._get(error=RuntimeError("network")) is None


# ─── TestSearchTicker ─────────────────────────────────────────────────────────

class TestSearchTicker:

    def setup_method(self):
        self.eng = YahooEngine()

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_maps_quotes_to_result_dicts(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)
        fake_quotes = [
            {"symbol": "AAPL", "longname": "Apple Inc.", "quoteType": "EQUITY", "exchange": "NMS", "exchDisp": "NASDAQ"},
            {"symbol": "AAPL.TO", "shortname": "Apple Inc CDR", "quoteType": "EQUITY", "exchange": "NEO"},
            {"symbol": "AAPL.X", "shortname": "No exchange", "quoteType": "EQUITY"},
        ]

        with patch("data_sources.yahoo_engine.yf.Search") as mock_search_cls:
            mock_search_cls.return_value.quotes = fake_quotes
            result = self.eng.search_ticker("Apple")

        assert result == [
            {"ticker": "AAPL", "company_name": "Apple Inc.", "quote_type": "EQUITY", "exchange": "NASDAQ"},
            {"ticker": "AAPL.TO", "company_name": "Apple Inc CDR", "quote_type": "EQUITY", "exchange": "NEO"},
            {"ticker": "AAPL.X", "company_name": "No exchange", "quote_type": "EQUITY", "exchange": None},
        ]

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_drops_quotes_without_symbol(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)

        with patch("data_sources.yahoo_engine.yf.Search") as mock_search_cls:
            mock_search_cls.return_value.quotes = [{"longname": "No Symbol Here"}]
            result = self.eng.search_ticker("nonsense")

        assert result == []

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_caches_result(self, mock_ctx):
        mock_ctx.return_value.__enter__ = lambda s: MagicMock()
        mock_ctx.return_value.__exit__ = MagicMock(return_value=False)

        with patch("data_sources.yahoo_engine.yf.Search") as mock_search_cls:
            mock_search_cls.return_value.quotes = [{"symbol": "MSFT", "longname": "Microsoft"}]
            self.eng.search_ticker("Microsoft")
            self.eng.search_ticker("Microsoft")
            assert mock_search_cls.call_count == 1

    @patch("data_sources.yahoo_engine.yahoo_connection_boundary")
    def test_returns_none_on_exception_and_does_not_cache_it(self, mock_ctx):
        mock_ctx.side_effect = RuntimeError("network down")
        assert self.eng.search_ticker("anything") is None
        assert self.eng._get("ticker_search:anything:8") is None


# ─── TestSingleton ────────────────────────────────────────────────────────────

class TestInMemoryTzCache:
    def test_yfinance_uses_in_memory_cache(self):
        assert isinstance(yahoo_engine_module.yf_cache.get_tz_cache(), yahoo_engine_module._InMemoryTzCache)

    def test_lookup_store_and_delete(self):
        cache = yahoo_engine_module._InMemoryTzCache()
        assert cache.lookup("AAA") is None
        cache.store("AAA", "America/New_York")
        assert cache.lookup("AAA") == "America/New_York"
        cache.store("AAA", "Europe/London")
        assert cache.lookup("AAA") == "Europe/London"
        cache.store("AAA", None)
        assert cache.lookup("AAA") is None
        cache.store("AAA", None)

    def test_threads_do_not_open_tz_db_file_descriptors(self):
        import os

        def open_tz_db_fds():
            count = 0
            for fd in os.listdir("/proc/self/fd"):
                try:
                    if os.readlink(f"/proc/self/fd/{fd}").endswith("tkr-tz.db"):
                        count += 1
                except OSError:
                    continue
            return count

        def touch(i):
            cache = yahoo_engine_module.yf_cache.get_tz_cache()
            cache.store(f"FD{i}", "America/New_York")
            assert cache.lookup(f"FD{i}") == "America/New_York"
            cache.store(f"FD{i}", None)

        before = open_tz_db_fds()
        threads = [threading.Thread(target=touch, args=(i,)) for i in range(30)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        assert open_tz_db_fds() <= before


class TestSingleton:

    def test_module_level_instance_is_yahoo_engine_type(self):
        assert isinstance(yahoo_engine, YahooEngine)

    def test_module_level_instance_is_same_object_on_reimport(self):
        import data_sources.yahoo_engine as mod
        assert mod.yahoo_engine is yahoo_engine


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))


@pytest.mark.parametrize("operation", ["get", "set", "prune"])
def test_expired_cache_releases_unvisited_payloads(operation):
    import weakref

    engine = YahooEngine()
    frame = _price_df()
    retained = weakref.ref(frame)
    with patch("data_sources.yahoo_engine.time.time", return_value=1000):
        engine._set("abandoned", frame, ttl=10)
        engine._set("fresh", "keep", ttl=3600)
    del frame
    assert retained() is not None

    with patch("data_sources.yahoo_engine.time.time", return_value=1061):
        if operation == "get":
            assert engine._get("fresh") == "keep"
        elif operation == "set":
            engine._set("new", "value", ttl=300)
        else:
            engine.prune_expired()
        assert engine._get("fresh") == "keep"
    assert retained() is None
    assert "abandoned" not in engine._cache


def test_cache_sweep_is_throttled_between_accesses():
    engine = YahooEngine()
    with patch("data_sources.yahoo_engine.time.time", return_value=1000):
        engine._set("short", "expired soon", ttl=10)
    with patch("data_sources.yahoo_engine.time.time", return_value=1011):
        engine._get("unrelated")
        assert "short" in engine._cache
        assert engine._get("short") is None
        assert "short" not in engine._cache


def test_yahoo_lock_wait_is_measured_for_active_request():
    from utils import _request_stages
    from data_sources.yahoo_engine import _RateLimitAwareLock

    stages = []
    token = _request_stages.set(stages)
    try:
        with patch("data_sources.yahoo_engine.wait_for_yahoo_rate_limit_reset", side_effect=lambda: time.sleep(0.03)):
            with _RateLimitAwareLock():
                pass
    finally:
        _request_stages.reset(token)
    assert stages[0][0] == "yahoo_lock_wait"
    assert stages[0][1] >= 20


@pytest.mark.parametrize("age,available,stale", [(20, True, False), (3600, True, True), (604801, False, True)])
def test_persisted_fx_age_policy(age, available, stale, monkeypatch):
    import time
    from db.helpers import upsert_fx_quote

    from db.database import get_connection
    conn = None
    try:
        conn = get_connection()
        conn.execute("DELETE FROM market_pulse_cache WHERE ticker IN ('AUDCHF=X', 'CHFAUD=X')")
        conn.commit()
    finally:
        if conn:
            conn.close()
    now = time.time()
    upsert_fx_quote("AUDCHF=X", 0.6, now - age)
    monkeypatch.setattr("data_sources.yahoo_engine.time.time", lambda: now)
    engine = YahooEngine()
    with patch.object(engine, "_refresh_fx_rate", side_effect=AssertionError("interactive network")):
        quote = engine.get_cached_fx_rate("AUDCHF=X", refresh=False)
    assert quote["available"] is available
    assert quote["stale"] is stale
    assert quote["rate"] == (0.6 if available else None)
    assert quote["updated_at"] == now - age


def test_cached_fx_max_age_tightens_usable_window_but_never_widens_it():
    import time
    from db.helpers import upsert_fx_quote

    upsert_fx_quote("SEKNOK=X", 1.1, time.time() - 7200)
    engine = YahooEngine()
    with patch.object(engine, "_refresh_fx_rate", side_effect=AssertionError("interactive network")):
        assert engine.get_cached_fx_rate("SEKNOK=X", refresh=False)["rate"] == pytest.approx(1.1)
        tight = engine.get_cached_fx_rate("SEKNOK=X", refresh=False, max_age=3600)
        assert tight["rate"] is None
        assert tight["stale"] is True
        assert engine.get_cached_fx_rate("SEKNOK=X", refresh=False, max_age=10 ** 9)["rate"] == pytest.approx(1.1)


def test_fx_cache_survives_engine_restart_and_reuses_inverse():
    import time
    from db.helpers import upsert_fx_quote

    upsert_fx_quote("CADNZD=X", 1.2, time.time())
    first = YahooEngine().get_cached_fx_rate("CADNZD=X", refresh=False)
    second = YahooEngine().get_cached_fx_rate("NZDCAD=X", refresh=False)
    assert first["rate"] == pytest.approx(1.2)
    assert second["rate"] == pytest.approx(1 / 1.2)
    assert first["updated_at"] == second["updated_at"]


def test_fx_failed_refresh_retains_quote_and_backs_off(monkeypatch):
    import time
    from db.helpers import upsert_fx_quote
    from helpers import cache_refresh_helpers as refresh_helpers

    engine = YahooEngine()
    upsert_fx_quote("NOKSEK=X", 0.95, time.time() - 3600)
    monkeypatch.setattr(refresh_helpers, "request_cache_refresh", refresh_helpers.submit_cache_refresh)
    with patch.object(engine, "_refresh_fx_rate", return_value=None) as fetch:
        future = refresh_helpers.submit_cache_refresh("fx:NOKSEK=X", lambda: engine._refresh_fx_rate("NOKSEK=X"), force=True)
        assert future.result(timeout=5) is None
        for _ in range(5):
            quote = engine.get_cached_fx_rate("NOKSEK=X")
            assert quote["rate"] == pytest.approx(0.95)
        assert fetch.call_count == 1


def test_simultaneous_cached_fx_readers_share_blocked_refresh(monkeypatch):
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor
    from db.helpers import upsert_fx_quote
    from helpers import cache_refresh_helpers as refresh_helpers

    engine = YahooEngine()
    started, release = threading.Event(), threading.Event()
    upsert_fx_quote("DKKJPY=X", 20.0, time.time() - 3600)
    def stalled():
        started.set()
        release.wait(10)
        return None
    monkeypatch.setattr(refresh_helpers, "request_cache_refresh", refresh_helpers.submit_cache_refresh)
    with patch.object(engine, "_refresh_fx_rate", side_effect=lambda pair: stalled()) as fetch:
        try:
            with ThreadPoolExecutor(max_workers=8) as readers:
                quotes = list(readers.map(lambda _: engine.get_cached_fx_rate("DKKJPY=X"), range(20)))
            assert started.wait(2)
            assert not release.is_set()
            assert all(quote["rate"] == 20.0 for quote in quotes)
            assert fetch.call_count == 1
        finally:
            release.set()
            refresh_helpers._executor.submit(lambda: None).result(timeout=5)


def test_missing_cached_fx_is_unavailable_without_network():
    engine = YahooEngine()
    with patch.object(engine, "_refresh_fx_rate", side_effect=AssertionError("interactive network")):
        quote = engine.get_cached_fx_rate("MXNPLN=X", refresh=False)
    assert quote["rate"] is None
    assert quote["updated_at"] is None
    assert not quote["available"]


def test_force_fx_refresh_awaits_and_persists_success():
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from db.helpers import upsert_fx_quote
    import time

    engine = YahooEngine()
    started, release = threading.Event(), threading.Event()
    def refresh(pair):
        started.set()
        release.wait(10)
        upsert_fx_quote(pair, 1.5, time.time())
        return 1.5
    with patch.object(engine, "_refresh_fx_rate", side_effect=refresh), ThreadPoolExecutor(max_workers=1) as callers:
        try:
            pending = callers.submit(engine.get_fx_rate, "CADAUD=X", force=True)
            assert started.wait(2)
            assert not pending.done()
        finally:
            release.set()
        assert pending.result(timeout=5) == 1.5
    assert YahooEngine().get_cached_fx_rate("CADAUD=X", refresh=False)["rate"] == 1.5


def test_invalid_upstream_fx_does_not_replace_last_good_quote():
    import time
    from db.helpers import upsert_fx_quote

    engine = YahooEngine()
    upsert_fx_quote("AUDNZD=X", 1.1, time.time() - 3600)
    with patch("data_sources.yahoo_engine.yahoo_connection_boundary") as boundary, patch("data_sources.yahoo_engine.yf.Ticker") as ticker:
        boundary.return_value.__enter__.return_value = MagicMock()
        ticker.return_value.history.return_value = pd.DataFrame({"Close": [float("nan")]})
        assert engine.get_fx_rate("AUDNZD=X", force=True) is None
    assert engine.get_cached_fx_rate("AUDNZD=X", refresh=False)["rate"] == 1.1


def test_intraday_concurrent_scanner_and_chart_share_yahoo_download():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    import time

    engine = YahooEngine()
    entered, release, checked = Event(), Event(), Event()
    original_get = engine._get
    lookups = []

    def lookup(key):
        lookups.append(key)
        if len(lookups) >= 3:
            checked.set()
        return original_get(key)

    def download(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return _yf_multi_df(["STEP4YAHOO"])

    with patch.object(engine, "_get", side_effect=lookup), \
         patch("data_sources.yahoo_engine.yahoo_connection_boundary") as boundary, \
         patch("data_sources.yahoo_engine.yf.download", side_effect=download) as network:
        boundary.return_value.__enter__.return_value = MagicMock()
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(engine.get_intraday, ["STEP4YAHOO"])
            try:
                assert entered.wait(5)
                second = pool.submit(engine.get_intraday, ["STEP4YAHOO"])
                assert checked.wait(5)
            finally:
                release.set()
            assert "STEP4YAHOO" in first.result(timeout=5)
            result = second.result(timeout=5)
    assert network.call_count == 1
    assert time.time() - result["STEP4YAHOO"].attrs["yahoo_fetched_at"] < 5


class TestFxFallback:
    """Yahoo's failure hands the pair to the next source inside the same refresh; the rate is cached, stored with its source, and Yahoo's next answer clears that source."""
    pytestmark = pytest.mark.restore_tables("market_pulse_cache", "data_provenance")
    PAIR = "SEKCHF=X"

    @pytest.fixture(autouse=True)
    def _sources(self, monkeypatch):
        from data_sources import lsedata
        from data_sources.types import Dataset, Fetched
        from data_sources.yahoo_engine import yahoo_engine
        from helpers import cache_refresh_helpers as refresh_helpers

        self.engine, self.calls, self.yahoo_rate = YahooEngine(), [], None
        monkeypatch.setattr(yahoo_engine, "fetch_fx_rate", lambda pair: self.yahoo_rate)
        monkeypatch.setattr(lsedata.ADAPTER, "unavailable", lambda: None)

        def stand_in(dataset, pair, **params):
            assert dataset is Dataset.FX_RATE
            self.calls.append(pair)
            return Fetched(value=0.09, source="lsedata", fetched_at=__import__("time").time(), as_of=1.0)

        monkeypatch.setattr(lsedata.ADAPTER, "fetch", stand_in)
        refresh_helpers._retry_after.pop("fx:" + self.PAIR, None)

    def _label(self):
        return YahooEngine.fx_source_label(self.engine.get_cached_fx_rate(self.PAIR, refresh=False)["stored_pair"])

    def test_the_stand_in_is_stored_labelled_and_asked_once(self):
        assert [self.engine.get_fx_rate(self.PAIR) for _ in range(5)] == [0.09] * 5
        assert self.calls == [self.PAIR]
        quote = self.engine.get_cached_fx_rate(self.PAIR, refresh=False)
        assert quote["rate"] == 0.09 and not quote["stale"]
        assert self._label() == "LSE Data (London Strategic Edge)"

    def test_yahoos_next_answer_replaces_the_rate_and_its_label(self):
        self.engine.get_fx_rate(self.PAIR)
        self.yahoo_rate = 0.1
        assert self.engine.get_fx_rate(self.PAIR, force=True) == 0.1
        assert self._label() is None and self.calls == [self.PAIR]

    def test_the_source_of_an_inverse_rate_is_found(self):
        self.engine.get_fx_rate(self.PAIR)
        inverse = self.engine.get_cached_fx_rate("CHFSEK=X", refresh=False)
        assert YahooEngine.fx_source_label(inverse["stored_pair"]) == "LSE Data (London Strategic Edge)"


def test_only_yfinances_bool_inversion_warning_is_ignored_once_the_engine_is_loaded():
    """yfinance adds its own "default" DeprecationWarning filter when it is imported, so the filters are checked in a fresh process that imports the engine as the child jobs do."""
    script = (
        "import warnings\n"
        "from data_sources import yahoo_engine\n"
        "text = \"Bitwise inversion '~' on bool is deprecated and will be removed in Python 3.16\"\n"
        "shown = []\n"
        "warnings.showwarning = lambda message, category, filename, *rest: shown.append(filename)\n"
        "warnings.warn_explicit(text, DeprecationWarning, 'history.py', 1534, module='yfinance.scrapers.history')\n"
        "warnings.warn_explicit('Ticker.news is deprecated', DeprecationWarning, 'base.py', 1, module='yfinance.base')\n"
        "print('shown:', shown)\n"
    )
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=120, cwd=Path(__file__).resolve().parents[2])
    assert result.returncode == 0, result.stderr[-2000:]
    assert "shown: ['base.py']" in result.stdout


class TestUnitSwitchRepair:
    """Runs yfinance's own _fix_unit_switch, so a yfinance release that changes or renames it fails here."""

    @staticmethod
    def _repair(close, volume=None, currency="GBP", market=None):
        index = pd.bdate_range(end="2026-12-24", periods=len(close), tz="Europe/London")
        frame = pd.DataFrame({column: close for column in ("Open", "High", "Low", "Close", "Adj Close")}, index=index)
        frame["Volume"] = 1000 if volume is None else volume
        frame["Dividends"] = 0.0
        frame["Stock Splits"] = 0.0
        history = yahoo_engine_module.PriceHistory(None, "ZZA.L", "Europe/London")
        history._history_metadata = {"currency": currency, "regularMarketPrice": market}
        if currency == "GBp":
            frame, history._history_metadata["currency"], _ = history._standardise_currency(frame, currency)
        return frame, history._fix_unit_switch(frame.copy(), "1d", "Europe/London"), history

    @staticmethod
    def _prices(days=300):
        return 25.0 * np.exp(np.cumsum(np.random.default_rng(7).normal(0, 0.01, days)))

    def test_a_lasting_switch_is_corrected_to_the_newest_unit(self):
        prices = self._prices()
        raw = np.where(np.arange(len(prices)) < 200, prices * 100, prices)
        _, result, _ = self._repair(raw)
        assert np.allclose(result["Close"], prices, rtol=1e-6)
        assert result["Repaired?"].iloc[:200].all()

    @pytest.mark.parametrize("day", [120, 257])
    def test_one_stray_day_never_moves_the_other_prices(self, day):
        """Yahoo sent one untraded bar in yen for London-listed Japan funds."""
        raw = self._prices()
        raw[day] *= 204
        volume = np.full(len(raw), 1000)
        volume[day] = 0
        frame, result, history = self._repair(raw, volume)
        assert np.allclose(result["Close"], frame["Close"], rtol=1e-6)
        assert not result["Repaired?"].any()
        assert history._history_metadata["currency"] == "GBP"

    @pytest.mark.parametrize("volume", [0, 1000])
    @pytest.mark.parametrize("factor", [204, 150, 1 / 204])
    def test_a_stray_newest_day_never_moves_the_other_prices(self, factor, volume):
        raw = self._prices()
        raw[-1] *= factor
        volumes = np.full(len(raw), 1000)
        volumes[-1] = volume
        frame, result, _ = self._repair(raw, volumes, market=raw[-1])
        assert np.allclose(result["Close"].iloc[:-1], frame["Close"].iloc[:-1], rtol=1e-6)

    @pytest.mark.parametrize("factor", [100, 0.01])
    def test_untraded_newest_days_in_the_other_unit_move_to_the_traded_price(self, factor):
        prices = self._prices()
        prices[-5:] = prices[-6]
        raw = prices.copy()
        raw[-5:] *= factor
        volume = np.full(len(raw), 1000)
        volume[-5:] = 0
        _, result, _ = self._repair(raw, volume, market=raw[-1])
        assert np.allclose(result["Close"], prices, rtol=1e-6)

    @pytest.mark.parametrize("wrong_days", [slice(-5, None), slice(-30, None), slice(0, 200)], ids=["newest 5", "newest 30", "oldest 200"])
    def test_days_in_pounds_inside_a_pence_history_are_joined(self, wrong_days):
        pence = self._prices() * 100
        raw = pence.copy()
        raw[wrong_days] /= 100
        _, result, history = self._repair(raw, currency="GBp", market=pence[-1])
        converted = history._prices_converted  # yfinance turns converted prices back into pence afterwards
        assert np.allclose(result["Close"], pence / 100 if converted else pence, rtol=1e-6)

    @pytest.mark.parametrize("wrong", ["everything", "older part"])
    def test_a_repair_that_removes_no_jump_is_refused(self, wrong):
        def rescale(self, df, interval, tz_exchange):
            rows = slice(None) if wrong == "everything" else slice(0, 200)
            df = df.copy()
            df.iloc[rows, df.columns.get_loc("Close")] *= 100
            df["Repaired?"] = True
            self._history_metadata["currency"] = "changed"
            return df

        with patch.object(yahoo_engine_module, "_yf_fix_unit_switch", rescale):
            frame, result, history = self._repair(self._prices())
        assert np.array_equal(result["Close"], frame["Close"])
        assert not result["Repaired?"].any()
        assert history._history_metadata["currency"] == "GBP"

    @pytest.mark.parametrize("market, accepted", [(None, False), (25.0, False), (2500.0, True)])
    def test_the_newest_price_moves_only_to_the_market_price(self, market, accepted):
        prices = self._prices()
        raw = np.where(np.arange(len(prices)) < 200, prices * 100, prices)

        def older_unit(self, df, interval, tz_exchange):
            df = df.copy()
            df.iloc[200:, df.columns.get_loc("Close")] *= 100
            return df

        with patch.object(yahoo_engine_module, "_yf_fix_unit_switch", older_unit):
            frame, result, _ = self._repair(raw, market=market)
        assert np.allclose(result["Close"], prices * 100 if accepted else frame["Close"], rtol=1e-6)


class TestRepairedMark:
    """Runs yfinance's own _fix_zeroes, so a yfinance release that changes or renames it fails here."""

    @staticmethod
    def _repair(frame, interval="1d", hourly=None):
        def rebuild(self, df, interval, prepost, tag=-1):
            df = df.copy()
            tagged = (df[["Open", "High", "Low", "Close", "Volume"]] == tag)
            for column in tagged:
                df.loc[tagged[column], column] = hourly[column]
            df["Repaired?"] = frame.get("Repaired?", False) | tagged.any(axis=1)
            return df

        history = yahoo_engine_module.PriceHistory(None, "ZZA.L", "Europe/London")
        with patch.object(yahoo_engine_module.PriceHistory, "_reconstruct_intervals_batch", rebuild):
            return history._fix_zeroes(frame.copy(), interval, "Europe/London", False)

    @staticmethod
    def _frame(**third_bar):
        index = pd.date_range("2026-12-07", periods=5, freq="B", tz="Europe/London")
        frame = pd.DataFrame({"Open": 100.0, "High": 102.0, "Low": 99.0, "Close": 101.0, "Volume": 500.0}, index=index)
        for column, value in third_bar.items():
            frame.loc[index[2], column] = value
        return frame

    HOURLY = {"Open": 100.0, "High": 103.0, "Low": 98.0, "Close": 103.0, "Volume": 400.0}

    def test_a_bar_with_only_its_high_widened_is_not_marked(self):
        result = self._repair(self._frame(Close=103.0), hourly=self.HOURLY)
        assert result["High"].iloc[2] == 103.0
        assert not result["Repaired?"].any()

    @pytest.mark.parametrize("bar", [
        {"Open": np.nan, "High": np.nan, "Low": np.nan, "Close": np.nan, "Volume": 0.0},
        {"Open": 0.0, "High": 0.0, "Low": 0.0, "Close": 0.0, "Volume": 0.0},
        {"Close": 140.0},
    ])
    def test_a_missing_or_changed_close_is_marked(self, bar):
        result = self._repair(self._frame(**bar), hourly=self.HOURLY)
        assert result["Close"].iloc[2] == 103.0
        assert result["Repaired?"].tolist() == [False, False, True, False, False]

    def test_an_earlier_mark_stays(self):
        frame = self._frame(Close=103.0)
        frame["Repaired?"] = [True, False, True, False, False]
        assert self._repair(frame, hourly=self.HOURLY)["Repaired?"].tolist() == [True, False, True, False, False]

    def test_other_intervals_keep_the_mark_of_yfinance(self):
        assert self._repair(self._frame(Close=103.0), interval="1wk", hourly=self.HOURLY)["Repaired?"].iloc[2]
