"""
Unit tests for helpers/price_history_helpers.py — the calendar-cutoff period-return anchor logic
powering the Portfolio page's Change Period buttons. All parquet reads are mocked.
"""

from contextlib import ExitStack
from datetime import date, datetime, timezone
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

import config
import time_engine
from helpers.price_history_helpers import (
    _anchor_closes_for_ticker,
    _calendar_offset,
    dividend_adjusted,
    get_period_anchor_closes,
    last_session_change,
    load_daily_close,
    normalized_close,
    pending_dividend_adjustment,
    pct_from_anchor,
    previous_settled_close,
    session_window_change_pct,
)


def _fake_ohlcv(start: str, end: str) -> pd.DataFrame:
    idx = pd.date_range(start, end, freq="B")
    price = np.linspace(100.0, 100.0 + len(idx) - 1, len(idx))
    return pd.DataFrame({"Open": price, "High": price, "Low": price, "Close": price, "Volume": 1_000_000.0}, index=idx)


def test_calendar_offset_clamps_month_end_non_leap():
    assert _calendar_offset(date(2024, 3, 31), 1) == date(2024, 2, 29)
    assert _calendar_offset(date(2023, 3, 31), 1) == date(2023, 2, 28)


def test_calendar_offset_plain_month_back():
    assert _calendar_offset(date(2024, 7, 6), 1) == date(2024, 6, 6)
    assert _calendar_offset(date(2024, 7, 6), 12) == date(2023, 7, 6)


@pytest.fixture
def saturday_after_the_bars(monkeypatch):
    """The clock on 6 July 2024, the day after the last bar of _fake_ohlcv(..., "2024-07-05")."""
    monkeypatch.setattr("helpers.price_history_helpers.exchange_local_date", lambda exchange: date(2024, 7, 6))
    monkeypatch.setattr("helpers.price_history_helpers.is_trading_session", lambda exchange: False)


def test_5d_anchor_is_five_trading_sessions_back_not_calendar(saturday_after_the_bars):
    df = _fake_ohlcv("2024-05-01", "2024-07-05")
    today = date(2024, 7, 6)
    with patch("helpers.price_history_helpers.load_or_fetch_daily_history", return_value=df):
        anchors = _anchor_closes_for_ticker("TEST", today)
    # The invented bar of 4 July, a New York holiday, is no session, so 27 June is five sessions before 5 July.
    assert anchors["5d"] == df["Close"][pd.Timestamp("2024-06-27")]


def test_ytd_anchor_snaps_to_last_close_before_weekend_boundary():
    # 2023-12-31 (the YTD cutoff for "today" in 2024) is a Sunday — must snap to Friday 2023-12-29.
    df = _fake_ohlcv("2023-11-01", "2024-07-05")
    today = date(2024, 7, 6)
    with patch("helpers.price_history_helpers.load_or_fetch_daily_history", return_value=df):
        anchors = _anchor_closes_for_ticker("TEST", today)
    expected_row = df.loc[df.index.date <= date(2023, 12, 31)].iloc[-1]
    assert expected_row.name.date() == date(2023, 12, 29)
    assert anchors["ytd"] == pytest.approx(expected_row["Close"])


def test_1m_6m_1y_snap_to_nearest_prior_close_on_gap():
    df = _fake_ohlcv("2022-06-01", "2024-07-05")
    today = date(2024, 7, 6)
    with patch("helpers.price_history_helpers.load_or_fetch_daily_history", return_value=df):
        anchors = _anchor_closes_for_ticker("TEST", today)
    for key, months_back in (("1m", 1), ("6m", 6), ("1y", 12)):
        cutoff = _calendar_offset(today, months_back)
        expected = df.loc[df.index.date <= cutoff].iloc[-1]["Close"]
        assert anchors[key] == pytest.approx(expected)


def test_insufficient_history_returns_none_per_period_independently():
    df = _fake_ohlcv("2024-06-25", "2024-07-05")  # a handful of days only
    today = date(2024, 7, 6)
    with patch("helpers.price_history_helpers.load_or_fetch_daily_history", return_value=df):
        anchors = _anchor_closes_for_ticker("TEST", today)
    assert anchors["6m"] is None
    assert anchors["ytd"] is None
    assert anchors["1y"] is None


def test_missing_parquet_returns_all_none_without_raising():
    today = date(2024, 7, 6)
    with patch("helpers.price_history_helpers.load_or_fetch_daily_history", return_value=None):
        anchors = _anchor_closes_for_ticker("MISSING", today)
    assert all(v is None for v in anchors.values())


def test_tbill_synthetic_ticker_skips_fetch_and_returns_all_none():
    """TBILL-{txn_id} has no Yahoo Finance listing (see AGENTS.md's Treasury Bill section) —
    must never reach load_or_fetch_daily_history, which would hit Yahoo and log a 404."""
    today = date(2024, 7, 6)
    with patch("helpers.price_history_helpers.load_or_fetch_daily_history") as mock_loader:
        anchors = _anchor_closes_for_ticker("TBILL-606", today)
    mock_loader.assert_not_called()
    assert all(v is None for v in anchors.values())


def test_get_period_anchor_closes_batches_multiple_tickers():
    df_a = _fake_ohlcv("2022-06-01", "2024-07-05")
    df_b = _fake_ohlcv("2022-06-01", "2024-07-05")
    fixed_now = datetime(2024, 7, 6, tzinfo=timezone.utc)

    def fake_loader(ticker, **kwargs):
        return {"AAA": df_a, "BBB": df_b}.get(ticker)

    with patch("helpers.price_history_helpers.load_or_fetch_daily_history", side_effect=fake_loader), \
         patch("helpers.price_history_helpers.datetime") as mock_datetime:
        mock_datetime.now.return_value = fixed_now
        result = get_period_anchor_closes(["AAA", "BBB"])

    assert set(result.keys()) == {"AAA", "BBB"}
    assert result["AAA"]["1y"] is not None
    assert result["BBB"]["1y"] is not None


_BATCH_TICKERS = ["AAA", "BBB", "CCC.L", "DDD.L"]


@pytest.fixture
def batch_session(anchor_files, monkeypatch):
    """Bars for two NYSE and two LSE tickers ending before `today`, with a pinned session clock; returns (frames, settled-close mock, session-count mock)."""
    from helpers import price_history_helpers as phh

    def arrange(last_bar, now, open_exchanges):
        frames = {}
        for n, ticker in enumerate(_BATCH_TICKERS):
            frames[ticker] = _fake_ohlcv("2022-06-01", last_bar) * (n + 1)
            frames[ticker].to_parquet(anchor_files / f"{ticker}.parquet")

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now

        monkeypatch.setattr(phh, "datetime", Clock)
        monkeypatch.setattr(phh, "exchange_local_date", lambda exchange: now.date())
        monkeypatch.setattr(phh, "is_trading_session", lambda exchange: exchange in open_exchanges)
        settled = MagicMock(return_value=datetime(2024, 1, 1, tzinfo=timezone.utc))
        monkeypatch.setattr(time_engine, "last_settled_session_close_utc", settled)
        counted = MagicMock(wraps=phh.session_before)
        monkeypatch.setattr(phh, "session_before", counted)
        return frames, settled, counted

    return arrange


def _fresh_batch(tickers):
    from helpers import price_history_helpers as phh

    with phh._anchor_cache_lock:
        phh._anchor_cache.clear()
    return get_period_anchor_closes(tickers, cache_only=True)


@pytest.mark.parametrize("last_bar,now,open_exchanges,bars_back", [
    ("2024-06-12", datetime(2024, 6, 13, 15, tzinfo=timezone.utc), {"NYSE", "LSE"}, (5, 5)),
    ("2024-06-12", datetime(2024, 6, 13, 23, tzinfo=timezone.utc), set(), (5, 5)),
    ("2024-06-14", datetime(2024, 6, 15, 15, tzinfo=timezone.utc), set(), (6, 6)),
    ("2024-06-12", datetime(2024, 6, 13, 12, tzinfo=timezone.utc), {"NYSE"}, (5, 6)),
], ids=["open", "after_close", "closed_day", "one_exchange_open"])
def test_batch_anchors_equal_per_ticker_calls(batch_session, last_bar, now, open_exchanges, bars_back):
    from daily_history_writer import history_exchange

    assert [history_exchange(t) for t in _BATCH_TICKERS] == ["NYSE", "NYSE", "LSE", "LSE"]
    frames, _, _ = batch_session(last_bar, now, open_exchanges)
    batch = _fresh_batch(_BATCH_TICKERS)
    assert batch == {t: _fresh_batch([t])[t] for t in _BATCH_TICKERS}
    assert get_period_anchor_closes(_BATCH_TICKERS, cache_only=True)["DDD.L"] == batch["DDD.L"]
    for ticker, back in zip(_BATCH_TICKERS, (bars_back[0], bars_back[0], bars_back[1], bars_back[1])):
        assert batch[ticker]["5d"] == frames[ticker]["Close"].iloc[-back]


def test_batch_asks_the_calendar_once_per_exchange_and_again_in_the_next_batch(batch_session):
    _, settled, counted = batch_session("2024-06-12", datetime(2024, 6, 13, 15, tzinfo=timezone.utc), {"NYSE", "LSE"})
    _fresh_batch(_BATCH_TICKERS)
    asked = [(exchange, date(2024, 6, day), 5) for exchange in ("NYSE", "LSE") for day in (12, 13)]
    assert [c.args for c in counted.call_args_list] == asked
    assert [c.args for c in settled.call_args_list] == [("NYSE",), ("LSE",)]
    get_period_anchor_closes(_BATCH_TICKERS, cache_only=True)
    assert [c.args for c in counted.call_args_list] == asked + [question for question in asked if question[1] == date(2024, 6, 13)]  # the settled anchor is cached
    assert [c.args for c in settled.call_args_list] == [("NYSE",), ("LSE",)] * 2


def test_excluded_ticker_with_a_stale_file_queues_no_refresh(saturday_after_the_bars, anchor_files, monkeypatch):
    import os

    import data_engine

    path = anchor_files / "TEST.parquet"
    _fake_ohlcv("2022-06-01", "2024-07-05").to_parquet(path)
    os.utime(path, (0, 0))
    monkeypatch.setattr(data_engine, "is_excluded_from_yahoo_fetch", lambda ticker: True)
    with patch("helpers.cache_refresh_helpers.request_cache_refresh") as queued:
        anchors = _anchor_closes_for_ticker("TEST", date(2024, 7, 6), cache_only=True)
    assert anchors["5d"] is not None
    queued.assert_not_called()


@pytest.mark.parametrize("queue_refresh,queued_calls", [(True, 1), (False, 0)])
def test_a_polling_caller_queues_no_refresh_of_a_stale_file(anchor_files, queue_refresh, queued_calls):
    import os

    path = anchor_files / "TEST.parquet"
    _fake_ohlcv("2022-06-01", "2024-07-05").to_parquet(path)
    os.utime(path, (0, 0))
    with patch("helpers.cache_refresh_helpers.request_cache_refresh") as queued:
        anchors = get_period_anchor_closes(["TEST"], cache_only=True, queue_refresh=queue_refresh)
    assert anchors["TEST"]["1m"] is not None
    assert queued.call_count == queued_calls


def test_pct_from_anchor_ratio_and_none_passthrough():
    assert pct_from_anchor(110.0, 100.0) == pytest.approx(10.0)
    assert pct_from_anchor(90.0, 100.0) == pytest.approx(-10.0)
    assert pct_from_anchor(100.0, None) is None
    assert pct_from_anchor(None, 100.0) is None
    assert pct_from_anchor(100.0, 0.0) is None


@pytest.fixture
def anchor_files(tmp_path, monkeypatch):
    import daily_history_writer
    import data_engine
    from helpers import price_history_helpers

    monkeypatch.setattr(data_engine, "HISTORICAL_DIR", tmp_path)
    monkeypatch.setattr(daily_history_writer, "HISTORICAL_DIR", tmp_path)
    monkeypatch.setattr(data_engine, "is_excluded_from_yahoo_fetch", lambda ticker: False)
    with price_history_helpers._anchor_cache_lock:
        price_history_helpers._anchor_cache.clear()
    yield tmp_path
    with price_history_helpers._anchor_cache_lock:
        price_history_helpers._anchor_cache.clear()


def test_anchor_cache_reuses_reads_and_returns_independent_results(anchor_files):
    df = _fake_ohlcv("2022-06-01", "2024-07-05")
    df.to_parquet(anchor_files / "TEST.parquet")
    today = date(2024, 7, 6)
    with patch("data_engine.pd.read_parquet", wraps=pd.read_parquet) as read:
        first = _anchor_closes_for_ticker("TEST", today, cache_only=True)
        expected = dict(first)
        first["5d"] = -1
        second = _anchor_closes_for_ticker("TEST", today, cache_only=True)
    assert second == expected
    assert read.call_count == 1


def test_anchor_miss_reads_only_the_close_column(anchor_files):
    _fake_ohlcv("2022-06-01", "2024-07-05").to_parquet(anchor_files / "TEST.parquet")
    with patch("data_engine.pd.read_parquet", wraps=pd.read_parquet) as read:
        _anchor_closes_for_ticker("TEST", date(2024, 7, 6), cache_only=True)
    assert read.call_args.kwargs["columns"] == ["Close"]


def test_cache_only_anchor_miss_checks_staleness_once_and_does_not_reload_through_the_fetching_loader(anchor_files):
    _fake_ohlcv("2022-06-01", "2024-07-05").to_parquet(anchor_files / "TEST.parquet")
    with patch("data_engine.time_engine.last_settled_session_close_utc", wraps=time_engine.last_settled_session_close_utc) as settled:
        _anchor_closes_for_ticker("TEST", date(2024, 7, 6), cache_only=True)
    assert settled.call_count == 1


def test_cache_only_anchor_miss_still_queues_a_refresh_for_a_stale_file(saturday_after_the_bars, anchor_files):
    import os
    import time

    path = anchor_files / "TEST.parquet"
    _fake_ohlcv("2022-06-01", "2024-07-05").to_parquet(path)
    os.utime(path, (time.time() - 30 * 86400, time.time() - 30 * 86400))
    with patch("helpers.cache_refresh_helpers.request_cache_refresh") as queued:
        anchors = _anchor_closes_for_ticker("TEST", date(2024, 7, 6), cache_only=True)
    assert anchors["5d"] is not None
    queued.assert_called_once()
    assert queued.call_args.args[0] == "daily:TEST"


def test_anchor_miss_takes_the_last_close_on_or_before_each_calendar_cutoff(anchor_files):
    df = _fake_ohlcv("2022-06-01", "2024-07-05")
    df.to_parquet(anchor_files / "TEST.parquet")
    anchors = _anchor_closes_for_ticker("TEST", date(2024, 7, 6), cache_only=True)
    expected = float(df.loc[df.index.date <= date(2024, 6, 6), "Close"].iloc[-1])
    assert anchors["1m"] == expected


def test_a_bar_without_a_close_never_becomes_an_anchor(anchor_files):
    df = _fake_ohlcv("2022-06-01", "2024-07-05")
    df.loc["2024-06-06", "Close"] = np.nan
    df.to_parquet(anchor_files / "TEST.parquet")
    anchors = _anchor_closes_for_ticker("TEST", date(2024, 7, 6), cache_only=True)
    assert anchors["1m"] == df.loc["2024-06-05", "Close"]


def test_anchor_cache_counts_hits_and_misses_for_the_request(anchor_files):
    from utils import _request_counts

    _fake_ohlcv("2022-06-01", "2024-07-05").to_parquet(anchor_files / "TEST.parquet")
    today = date(2024, 7, 6)
    counts = {}
    token = _request_counts.set(counts)
    try:
        for _ in range(3):
            _anchor_closes_for_ticker("TEST", today, cache_only=True)
        _anchor_closes_for_ticker("TBILL-606", today, cache_only=True)
    finally:
        _request_counts.reset(token)
    assert counts == {"anchor_miss": 1, "anchor_hit": 2}


def test_anchor_cache_invalidates_on_replace_edit_delete_and_recreate(saturday_after_the_bars, anchor_files):
    df = _fake_ohlcv("2022-06-01", "2024-07-05")
    path = anchor_files / "TEST.parquet"
    df.to_parquet(path)
    today = date(2024, 7, 6)
    initial = _anchor_closes_for_ticker("TEST", today, cache_only=True)
    replacement = anchor_files / "replacement.parquet"
    (df * 2).to_parquet(replacement)
    replacement.replace(path)
    assert _anchor_closes_for_ticker("TEST", today, cache_only=True)["5d"] == initial["5d"] * 2
    (df * 3).to_parquet(path)
    assert _anchor_closes_for_ticker("TEST", today, cache_only=True)["5d"] == initial["5d"] * 3
    path.unlink()
    with patch("helpers.cache_refresh_helpers.request_cache_refresh"):
        assert all(value is None for value in _anchor_closes_for_ticker("TEST", today, cache_only=True).values())
    df.to_parquet(path)
    assert _anchor_closes_for_ticker("TEST", today, cache_only=True) == initial


def test_anchor_cache_date_rollover_prunes_old_entries(anchor_files):
    from helpers import price_history_helpers

    df = _fake_ohlcv("2022-06-01", "2024-07-05")
    for ticker in ("AAA", "BBB"):
        df.to_parquet(anchor_files / f"{ticker}.parquet")
        _anchor_closes_for_ticker(ticker, date(2024, 7, 6), cache_only=True)
    expected = float(df.loc[df.index.date <= date(2024, 6, 7), "Close"].iloc[-1])
    assert _anchor_closes_for_ticker("AAA", date(2024, 7, 7), cache_only=True)["1m"] == expected
    assert list(price_history_helpers._anchor_cache) == ["AAA"]


def test_stale_anchor_cache_hit_still_requests_coordinated_refresh(anchor_files):
    import os
    import data_engine

    df = _fake_ohlcv("2022-06-01", "2024-07-05")
    path = anchor_files / "TEST.parquet"
    df.to_parquet(path)
    os.utime(path, (1, 1))
    today = date(2024, 7, 6)
    with patch("helpers.cache_refresh_helpers.request_cache_refresh") as refresh, \
         patch("data_engine.pd.read_parquet", wraps=pd.read_parquet) as read:
        initial = _anchor_closes_for_ticker("TEST", today, cache_only=True)
        refresh.reset_mock()
        assert _anchor_closes_for_ticker("TEST", today, cache_only=True) == initial
        assert read.call_count == 1
        assert refresh.call_count == 1
        assert refresh.call_args.args[0] == "daily:TEST"
        with patch.object(data_engine, "fetch_daily_history") as fetch:
            refresh.call_args.args[1]()
        fetch.assert_called_once_with("TEST", force_refresh=True)


def test_anchor_cache_is_bounded(anchor_files, monkeypatch):
    from helpers import price_history_helpers

    monkeypatch.setattr(price_history_helpers, "_ANCHOR_CACHE_LIMIT", 2)
    df = _fake_ohlcv("2022-06-01", "2024-07-05")
    for ticker in ("AAA", "BBB", "CCC"):
        df.to_parquet(anchor_files / f"{ticker}.parquet")
        _anchor_closes_for_ticker(ticker, date(2024, 7, 6), cache_only=True)
    assert list(price_history_helpers._anchor_cache) == ["BBB", "CCC"]


def test_anchor_revision_rejects_unsafe_and_symlink_escape(anchor_files):
    from data_engine import daily_history_cache_revision

    outside = anchor_files.parent / (anchor_files.name + "-sibling")
    outside.mkdir()
    _fake_ohlcv("2024-01-01", "2024-07-05").to_parquet(outside / "TEST.parquet")
    (anchor_files / "TEST.parquet").symlink_to(outside / "TEST.parquet")
    with patch("helpers.cache_refresh_helpers.request_cache_refresh") as refresh, \
         patch("data_engine.os.stat", wraps=__import__("os").stat) as stat:
        assert daily_history_cache_revision("../TEST", refresh_stale=True) is None
        assert daily_history_cache_revision("TEST", refresh_stale=True) is None
    refresh.assert_not_called()
    stat.assert_not_called()


def test_anchor_cache_does_not_publish_during_source_change(saturday_after_the_bars, anchor_files):
    from helpers import price_history_helpers

    df = _fake_ohlcv("2022-06-01", "2024-07-05")
    path = anchor_files / "TEST.parquet"
    df.to_parquet(path)

    def changed_source(*args, **kwargs):
        (df * 2).to_parquet(path)
        return df

    with patch("helpers.price_history_helpers.load_or_fetch_daily_history", side_effect=changed_source):
        initial = _anchor_closes_for_ticker("TEST", date(2024, 7, 6), cache_only=True)
    assert "TEST" not in price_history_helpers._anchor_cache
    assert _anchor_closes_for_ticker("TEST", date(2024, 7, 6), cache_only=True)["5d"] == initial["5d"] * 2


def test_anchor_cache_changes_with_cache_root(saturday_after_the_bars, anchor_files, monkeypatch):
    import daily_history_writer
    import data_engine

    df = _fake_ohlcv("2022-06-01", "2024-07-05")
    df.to_parquet(anchor_files / "TEST.parquet")
    first = _anchor_closes_for_ticker("TEST", date(2024, 7, 6), cache_only=True)
    other_root = anchor_files / "new-root"
    other_root.mkdir()
    (df * 2).to_parquet(other_root / "TEST.parquet")
    monkeypatch.setattr(data_engine, "HISTORICAL_DIR", other_root)
    monkeypatch.setattr(daily_history_writer, "HISTORICAL_DIR", other_root)
    assert _anchor_closes_for_ticker("TEST", date(2024, 7, 6), cache_only=True)["5d"] == first["5d"] * 2


def test_cached_anchors_are_independent_across_concurrent_readers(anchor_files):
    from concurrent.futures import ThreadPoolExecutor

    df = _fake_ohlcv("2022-06-01", "2024-07-05")
    df.to_parquet(anchor_files / "TEST.parquet")
    today = date(2024, 7, 6)
    expected = _anchor_closes_for_ticker("TEST", today, cache_only=True)
    with patch("helpers.price_history_helpers.load_or_fetch_daily_history", side_effect=AssertionError("cached read should not reload")):
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: _anchor_closes_for_ticker("TEST", today, cache_only=True), range(20)))
    assert all(result == expected for result in results)
    results[0]["5d"] = -1
    assert all(result == expected for result in results[1:])


class TestSessionWindowReturns:
    @staticmethod
    def _closes(**columns) -> pd.DataFrame:
        n = max(len(v) for v in columns.values())
        idx = pd.date_range("2026-01-05", periods=n, freq="B")
        return pd.DataFrame({k: pd.Series(v, index=idx[:len(v)]) if len(v) < n else pd.Series(v, index=idx) for k, v in columns.items()})

    def test_cumulative_return_over_window_endpoints(self):
        from helpers.price_history_helpers import session_window_returns
        closes = self._closes(A=[100, 105, 110, 121], B=[50, 50, 55, 50])
        start, as_of, returns = session_window_returns(closes, 3)
        assert start == closes.index[0] and as_of == closes.index[-1]
        assert returns["A"] == pytest.approx(0.21)
        assert returns["B"] == pytest.approx(0.0)

    def test_window_uses_last_n_sessions_only(self):
        from helpers.price_history_helpers import session_window_returns
        closes = self._closes(A=[1, 100, 110, 121])
        start, _, returns = session_window_returns(closes, 2)
        assert start == closes.index[1]
        assert returns["A"] == pytest.approx(0.21)

    def test_too_short_history_returns_none(self):
        from helpers.price_history_helpers import session_window_returns
        assert session_window_returns(self._closes(A=[100, 101, 102]), 3) is None

    def test_date_traded_by_minority_is_not_on_the_calendar(self):
        from helpers.price_history_helpers import session_window_returns
        closes = self._closes(A=[100, 110, 121, 133.1], B=[100, 110, 121, np.nan], C=[100, 110, 121, np.nan], D=[100, 110, 121, np.nan])
        _, as_of, returns = session_window_returns(closes, 2)
        assert as_of == closes.index[2]
        assert returns["A"] == pytest.approx(0.21)

    def test_column_missing_an_endpoint_is_dropped(self):
        from helpers.price_history_helpers import session_window_returns
        closes = self._closes(A=[100, 110, 121], B=[100, 110, np.nan], C=[100, 105, 110])
        _, _, returns = session_window_returns(closes, 2)
        assert set(returns.index) == {"A", "C"}

    def test_sparse_column_below_coverage_is_dropped(self):
        from helpers.price_history_helpers import session_window_returns
        values = [100.0] + [np.nan] * 8 + [110.0]
        closes = self._closes(A=list(np.linspace(100, 110, 10)), B=values)
        _, _, returns = session_window_returns(closes, 9)
        assert list(returns.index) == ["A"]

    def test_non_positive_close_is_treated_as_missing(self):
        from helpers.price_history_helpers import session_window_returns
        closes = self._closes(A=[100, 110, 121], B=[100, 0, 121])
        _, _, returns = session_window_returns(closes, 2, min_coverage=1.0)
        assert list(returns.index) == ["A"]


class TestNormalizedClose:
    def test_drops_nans_dedupes_sorts_and_strips_timezone(self):
        index = pd.DatetimeIndex(
            ["2025-01-03 14:30", "2025-01-02 00:00", "2025-01-03 21:00", "2025-01-06 00:00"], tz="UTC",
        )
        close = normalized_close(pd.Series([3.0, 2.0, 4.0, np.nan], index=index))
        assert list(close.index) == [pd.Timestamp("2025-01-02"), pd.Timestamp("2025-01-03")]
        assert close.index.tz is None
        assert list(close) == [2.0, 4.0]

    def test_tail_counts_rows_after_nans_are_dropped(self):
        index = pd.date_range("2025-01-01", periods=6, freq="D")
        close = normalized_close(pd.Series([1.0, np.nan, 3.0, np.nan, 5.0, 6.0], index=index), tail=3)
        assert list(close) == [3.0, 5.0, 6.0]

    def test_empty_after_dropna_returns_none(self):
        index = pd.date_range("2025-01-01", periods=2, freq="D")
        assert normalized_close(pd.Series([np.nan, np.nan], index=index)) is None


class TestLoadDailyClose:
    def _frame(self):
        index = pd.date_range("2025-01-01", periods=5, freq="D")
        return pd.DataFrame({"Close": [1.0, 2.0, 3.0, 4.0, 5.0]}, index=index)

    def test_passes_cache_only_and_trims_tail(self):
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history", return_value=self._frame()) as load:
            close = load_daily_close("AAA", cache_only=True, tail=2)
        load.assert_called_once_with("AAA", cache_only=True, read_only=False)
        assert list(close) == [4.0, 5.0]

    def test_passes_read_only(self):
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history", return_value=self._frame()) as load:
            load_daily_close("AAA", read_only=True)
        load.assert_called_once_with("AAA", cache_only=False, read_only=True)

    def test_missing_history_or_close_column_returns_none(self):
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history", return_value=None):
            assert load_daily_close("AAA") is None
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history", return_value=self._frame().rename(columns={"Close": "Open"})):
            assert load_daily_close("AAA") is None


class TestPreviousSettledClose:
    def _frame(self, dates, closes):
        return pd.DataFrame({"Close": closes}, index=pd.DatetimeIndex(dates))

    def test_excludes_the_live_dates_own_bar(self):
        frame = self._frame(["2026-11-23", "2026-11-24", "2026-11-25"], [100.0, 101.0, 90.0])
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history", return_value=frame) as load:
            assert previous_settled_close("AAA", date(2026, 11, 25)) == 101.0
        load.assert_called_once_with("AAA", cache_only=False, read_only=True)

    def test_last_bar_before_the_live_date_when_the_live_bar_is_not_stored(self):
        frame = self._frame(["2026-11-20", "2026-11-23"], [100.0, 102.0])
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history", return_value=frame):
            assert previous_settled_close("AAA", date(2026, 11, 25)) == 102.0

    def test_none_when_every_bar_is_on_or_after_the_live_date(self):
        frame = self._frame(["2026-11-25"], [90.0])
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history", return_value=frame):
            assert previous_settled_close("AAA", date(2026, 11, 25)) is None

    def test_none_without_a_loader_result(self):
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history", return_value=None):
            assert previous_settled_close("AAA", date(2026, 11, 25)) is None


class TestLastSessionChange:
    def _frame(self, closes):
        index = pd.date_range("2026-11-16", periods=len(closes), freq="B")
        return pd.DataFrame({"Close": closes}, index=index)

    def test_change_between_the_last_two_stored_closes_when_the_last_close_is_the_price(self):
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history", return_value=self._frame([100.0, 80.0, 90.0])) as load:
            change = last_session_change("AAA", 90.0)
        load.assert_called_once_with("AAA", cache_only=False, read_only=True)
        assert change == (10.0, 12.5)

    def test_a_fall_is_negative(self):
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history", return_value=self._frame([200.0, 150.0])):
            assert last_session_change("AAA", 150.0) == (-50.0, -25.0)

    def test_sessions_counts_back_from_the_last_stored_close(self):
        closes = [100.0, 110.0, 120.0, 130.0, 140.0, 150.0, 160.0]
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history", return_value=self._frame(closes)):
            assert last_session_change("AAA", 160.0, sessions=5) == (50.0, 45.454545)
            assert last_session_change("AAA", 160.0, sessions=6) == (60.0, 60.0)

    def test_none_when_the_history_is_shorter_than_the_sessions_asked_for(self):
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history", return_value=self._frame([100.0, 110.0, 120.0])):
            assert last_session_change("AAA", 120.0, sessions=5) is None

    def test_none_when_the_last_stored_close_is_not_the_price(self):
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history", return_value=self._frame([100.0, 90.0])):
            assert last_session_change("AAA", 95.0) is None

    def test_none_with_one_bar_no_history_or_a_zero_previous_close(self):
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history", return_value=self._frame([90.0])):
            assert last_session_change("AAA", 90.0) is None
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history", return_value=None):
            assert last_session_change("AAA", 90.0) is None
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history", return_value=self._frame([0.0, 90.0])):
            assert last_session_change("AAA", 90.0) is None


class TestLiveSessionWeekChange:
    """From today's open until its bar is stored the history ends yesterday, so the 5-session move is measured from close[-5], not close[-6]."""

    SESSION_DAY = date(2026, 11, 23)

    def _frame(self, end="2026-11-20", periods=10):
        index = pd.bdate_range(end=end, periods=periods)
        return pd.DataFrame({"Close": [100.0 + 10 * i for i in range(periods)]}, index=index)

    def _clock(self, in_session=True, today=None, after_close=False, had_session=True):
        now = datetime(2026, 11, 23, 17, 0, tzinfo=timezone.utc) if after_close else datetime(2026, 11, 23, 9, 0, tzinfo=timezone.utc)
        return (
            patch("helpers.price_history_helpers.exchange_local_date", return_value=today or self.SESSION_DAY),
            patch("helpers.price_history_helpers.is_trading_session", return_value=in_session),
            patch("helpers.price_history_helpers.exchange_had_session", return_value=had_session),
            patch("helpers.price_history_helpers.session_close_utc", return_value=datetime(2026, 11, 23, 16, 30, tzinfo=timezone.utc)),
            patch("helpers.price_history_helpers.datetime", wraps=datetime, **{"now.return_value": now}),
        )

    def _change(self, frame, price, in_session=True, today=None, **clock):
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history", return_value=frame), ExitStack() as stack:
            for ctx in self._clock(in_session, today, **clock):
                stack.enter_context(ctx)
            return session_window_change_pct("AAA", price)

    def test_in_session_with_history_ending_yesterday_measures_from_the_close_five_bars_back(self):
        frame = self._frame()
        assert frame["Close"].iloc[-5] == 150.0
        assert self._change(frame, 165.0) == (10.0, True)

    def test_settled_history_ending_at_the_price_keeps_the_stored_five_session_move_and_is_not_live(self):
        frame = self._frame()
        assert self._change(frame, 190.0) == (round((190.0 - 140.0) / 140.0 * 100, 6), False)
        assert self._change(frame, 190.0, in_session=False) == (round((190.0 - 140.0) / 140.0 * 100, 6), False)

    def test_none_before_todays_open(self):
        assert self._change(self._frame(), 165.0, in_session=False) is None

    def test_after_todays_close_with_history_ending_yesterday_measures_from_the_close_five_bars_back(self):
        assert self._change(self._frame(), 165.0, in_session=False, after_close=True) == (10.0, True)

    def test_none_on_a_day_without_a_session(self):
        assert self._change(self._frame(), 165.0, in_session=False, after_close=True, had_session=False) is None

    def test_after_close_with_todays_bar_stored_at_the_price_is_settled(self):
        frame = self._frame(end="2026-11-23")
        assert self._change(frame, 190.0, in_session=False, after_close=True) == (round((190.0 - 140.0) / 140.0 * 100, 6), False)

    def test_none_when_the_history_is_shorter_than_the_window(self):
        assert self._change(self._frame(periods=4), 165.0) is None

    def test_a_missing_bar_inside_the_window_does_not_move_its_start(self):
        frame = self._frame().drop(pd.Timestamp("2026-11-18"))
        assert self._change(frame, 165.0) == (10.0, True)
        assert self._change(frame, 190.0) == (round((190.0 - 140.0) / 140.0 * 100, 6), False)

    def test_none_when_the_close_the_window_starts_from_is_missing(self):
        assert self._change(self._frame().drop(pd.Timestamp("2026-11-16")), 165.0) is None
        assert self._change(self._frame().drop(pd.Timestamp("2026-11-13")), 190.0, in_session=False) is None

    def test_none_when_the_price_is_on_a_stored_bar_whose_window_start_is_missing(self):
        """A later rule would otherwise answer with a window of another length."""
        flat = self._frame().drop(pd.Timestamp("2026-11-13"))
        flat.loc[pd.Timestamp("2026-11-19"), "Close"] = 190.0
        assert self._fund_change(flat, 190.0, previous_close=190.0) is None
        lagging = self._frame().drop(pd.Timestamp("2026-11-12"))
        lagging.loc[pd.Timestamp("2026-11-18"), "Close"] = 180.0
        assert self._change(lagging, 180.0, in_session=False) is None

    def test_none_when_the_history_is_more_than_a_session_behind_todays_price(self):
        assert self._change(self._frame().drop(pd.Timestamp("2026-11-20")), 165.0) is None

    def test_todays_stored_bar_away_from_the_price_measures_the_live_move_from_the_close_five_sessions_before_today(self):
        frame = self._frame(end="2026-11-23")
        assert frame["Close"].iloc[-6] == 140.0
        assert self._change(frame, 168.0) == (20.0, True)
        assert self._change(frame, 168.0, in_session=False, after_close=True) == (20.0, True)

    def test_none_when_todays_stored_bar_is_away_from_the_price_and_the_starting_close_is_missing(self):
        frame = self._frame(end="2026-11-23").drop(pd.Timestamp("2026-11-16"))
        assert self._change(frame, 168.0) is None

    def test_none_for_a_ticker_with_a_yahoo_reported_session(self):
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history", return_value=self._frame()), ExitStack() as stack, \
             patch("helpers.price_history_helpers.reported_session", return_value=("America/New_York", "17:00")):
            for ctx in self._clock():
                stack.enter_context(ctx)
            assert session_window_change_pct("AAA", 165.0) is None

    def test_none_without_history(self):
        assert self._change(None, 165.0) is None

    def test_a_price_lagging_the_stored_history_measures_the_settled_move_ending_at_its_own_bar(self):
        frame = self._frame(end="2026-11-23")
        assert self._change(frame, 180.0, in_session=False) == (round((180.0 - 130.0) / 130.0 * 100, 6), False)

    def test_none_when_the_price_matches_no_bar_within_the_lag_limit(self):
        frame = self._frame(end="2026-11-23")
        assert self._change(frame, 150.0, in_session=False) is None

    def _fund_change(self, frame, price, previous_close, **kwargs):
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history", return_value=frame), ExitStack() as stack:
            for ctx in self._clock(in_session=False, today=date(2026, 11, 24), after_close=True):
                stack.enter_context(ctx)
            return session_window_change_pct("AAA", price, previous_close=previous_close, **kwargs)

    def test_a_price_one_session_ahead_of_stored_history_measures_from_the_close_five_sessions_before_its_session(self):
        frame = self._frame()
        assert frame["Close"].iloc[-1] == 190.0 and frame["Close"].iloc[-5] == 150.0
        assert self._fund_change(frame, 195.0, previous_close=190.0) == (30.0, True)
        assert self._fund_change(frame, 195.0, previous_close=190.0 * (1 + 5e-5)) == (30.0, True)

    def test_a_provisional_last_bar_off_the_quote_measures_from_the_close_five_sessions_before_it(self):
        """The nightly write stored a provisional bar for the quote's own session (190) while the quote holds the official close (192) and its previous close is the bar before (180)."""
        frame = self._frame()
        assert frame["Close"].iloc[-2] == 180.0 and frame["Close"].iloc[-6] == 140.0
        assert self._fund_change(frame, 192.0, previous_close=180.0) == (round((192.0 - 140.0) / 140.0 * 100, 6), True)

    def test_none_when_the_previous_close_is_not_the_last_stored_close(self):
        assert self._fund_change(self._frame(), 195.0, previous_close=185.0) is None

    def test_a_quote_ahead_of_a_history_with_a_missing_bar_still_starts_at_the_right_session(self):
        frame = self._frame().drop(pd.Timestamp("2026-11-18"))
        assert self._fund_change(frame, 195.0, previous_close=190.0) == (30.0, True)
        assert self._fund_change(frame, 192.0, previous_close=180.0) == (round((192.0 - 140.0) / 140.0 * 100, 6), True)
        assert self._fund_change(self._frame().drop(pd.Timestamp("2026-11-16")), 195.0, previous_close=190.0) is None

    def test_none_without_a_previous_close(self):
        assert self._fund_change(self._frame(), 195.0, previous_close=None) is None

    def _preopen_change(self, frame, price, previous_close):
        """Monday 07:43 UTC, before the LSE opens: the quote is a session ahead of history that ends the Friday before."""
        now = datetime(2026, 11, 23, 7, 43, tzinfo=timezone.utc)
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history", return_value=frame), \
             patch("helpers.price_history_helpers.exchange_local_date", return_value=date(2026, 11, 23)), \
             patch("helpers.price_history_helpers.is_trading_session", return_value=False), \
             patch("helpers.price_history_helpers.exchange_had_session", return_value=True), \
             patch("helpers.price_history_helpers.session_close_utc", return_value=datetime(2026, 11, 23, 16, 30, tzinfo=timezone.utc)), \
             patch("helpers.price_history_helpers.datetime", wraps=datetime, **{"now.return_value": now}):
            return session_window_change_pct("AAA", price, previous_close=previous_close)

    def test_before_the_open_a_quote_one_bar_ahead_whose_previous_close_is_the_last_stored_close_has_a_week_change(self):
        frame = self._frame()
        assert frame["Close"].iloc[-1] == 190.0 and frame["Close"].iloc[-5] == 150.0
        assert self._preopen_change(frame, 195.0, previous_close=190.0) == (30.0, True)

    def test_before_the_open_a_quote_whose_previous_close_matches_no_stored_close_has_no_week_change(self):
        assert self._preopen_change(self._frame(), 195.0, previous_close=185.0) is None

    def test_none_when_the_history_is_shorter_than_the_window_for_an_ahead_price(self):
        assert self._fund_change(self._frame(periods=4), 195.0, previous_close=190.0 - 60.0) is None

    def test_portfolio_five_day_anchor_is_the_same_close_in_session_and_after_the_close_and_the_sixth_bar_back_otherwise(self, anchor_files):
        frame = self._frame()
        today = self.SESSION_DAY
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history", return_value=frame):
            for clock, expected in (({}, 150.0), ({"in_session": False, "after_close": True}, 150.0), ({"in_session": False}, 140.0)):
                with ExitStack() as stack:
                    for ctx in self._clock(**clock):
                        stack.enter_context(ctx)
                    assert _anchor_closes_for_ticker("AAA", today)["5d"] == expected
                    if expected == 150.0:
                        assert _anchor_closes_for_ticker("AAA", today, cache_only=True)["5d"] == 150.0


    def test_portfolio_five_day_anchor_does_not_move_when_the_newest_bar_is_missing(self, anchor_files):
        frame = self._frame().drop(pd.Timestamp("2026-11-20"))
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history", return_value=frame):
            for clock, expected in (({}, 150.0), ({"in_session": False}, 140.0)):
                with ExitStack() as stack:
                    for ctx in self._clock(**clock):
                        stack.enter_context(ctx)
                    assert _anchor_closes_for_ticker("AAA", self.SESSION_DAY)["5d"] == expected

    @pytest.mark.parametrize("quote,expected", [
        ({"price": 190.0, "change_pts": 10.0}, 140.0),
        ({"price": 180.0, "change_pts": 10.0}, 130.0),
        ({"price": 195.0, "change_pts": 5.0}, 150.0),
        ({"price": 170.5, "change_pts": 33.0}, None),
        ({"price": None, "change_pts": None}, 140.0),
    ], ids=["price on the newest bar", "price one bar behind", "price one session ahead", "price of no known session", "no price"])
    def test_the_five_day_anchor_of_a_fund_follows_the_session_its_price_is_from(self, anchor_files, quote, expected):
        from helpers import price_history_helpers as phh

        with patch("helpers.price_history_helpers.load_or_fetch_daily_history", return_value=self._frame()), \
             patch("helpers.price_history_helpers.get_mutual_fund_tickers", return_value={"AAA"}), ExitStack() as stack:
            for ctx in self._clock():
                stack.enter_context(ctx)
            assert phh.get_period_anchor_closes(["AAA"], quotes={"AAA": quote})["AAA"]["5d"] == expected

    @pytest.mark.parametrize("price,previous_close,expected", [
        (180.0, 190.0, (180.0, 150.0, True)),
        (190.0, 190.0, (190.0, 150.0, True)),
        (180.0, 170.0, (180.0, 130.0, False)),
        (190.0, 180.0, (190.0, 140.0, False)),
        (180.0, 175.0, (180.0, 130.0, False)),
        (180.0, None, (180.0, 130.0, False)),
    ], ids=["new price equal to an older close", "new price equal to the last close", "one bar behind", "on the last bar", "previous close stored nowhere", "no previous close"])
    def test_a_repeated_fund_price_belongs_to_the_session_after_its_previous_close(self, price, previous_close, expected):
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history", return_value=self._frame()), ExitStack() as stack:
            for ctx in self._clock():
                stack.enter_context(ctx)
            end, anchor, is_live = expected
            assert session_window_change_pct("AAA", price, previous_close=previous_close, fund=True) == (round((end - anchor) / anchor * 100, 6), is_live)

    def test_a_fund_price_one_bar_behind_is_not_taken_for_todays(self):
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history", return_value=self._frame()), ExitStack() as stack:
            for ctx in self._clock():
                stack.enter_context(ctx)
            assert session_window_change_pct("AAA", 180.0, fund=True) == (round((180.0 - 130.0) / 130.0 * 100, 6), False)
            assert session_window_change_pct("AAA", 180.0) == (20.0, True)

    def test_a_fund_keeps_the_settled_anchor_while_its_history_is_behind(self, anchor_files):
        from helpers import price_history_helpers as phh

        frame = self._frame().drop(pd.Timestamp("2026-11-20"))
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history", return_value=frame), ExitStack() as stack:
            for ctx in self._clock(in_session=False):
                stack.enter_context(ctx)
            assert _anchor_closes_for_ticker("AAA", self.SESSION_DAY, batch=phh._BatchCalendar(frozenset({"AAA"})))["5d"] == 130.0

    def test_portfolio_five_day_anchor_is_empty_when_its_own_close_is_missing(self, anchor_files):
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history", return_value=self._frame().drop(pd.Timestamp("2026-11-16"))), ExitStack() as stack:
            for ctx in self._clock():
                stack.enter_context(ctx)
            assert _anchor_closes_for_ticker("AAA", self.SESSION_DAY)["5d"] is None


class TestSessionOfAnUnchangedPrice:
    """The history ends on Friday 20 November 2026 at 190; a quote of 190 can be Friday's close or an unchanged price of Monday's."""

    FRIDAY = datetime(2026, 11, 20, 20, 0, tzinfo=timezone.utc).timestamp()
    MONDAY = datetime(2026, 11, 23, 15, 0, tzinfo=timezone.utc).timestamp()
    SETTLED = (round((190.0 - 140.0) / 140.0 * 100, 6), False)
    LIVE = (round((190.0 - 150.0) / 150.0 * 100, 6), True)
    SESSION_DAY = TestLiveSessionWeekChange.SESSION_DAY
    _frame = TestLiveSessionWeekChange._frame
    _clock = TestLiveSessionWeekChange._clock

    def _week(self, frame, price=190.0, **quote):
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history", return_value=frame), ExitStack() as stack:
            for ctx in self._clock():
                stack.enter_context(ctx)
            return session_window_change_pct("AAA", price, **quote)

    def test_the_quote_time_decides_the_session(self):
        assert self._week(self._frame(), quote_time=self.MONDAY) == self.LIVE
        assert self._week(self._frame(), quote_time=self.FRIDAY) == self.SETTLED

    def test_a_quote_before_the_open_belongs_to_the_session_before(self):
        assert self._week(self._frame(), quote_time=datetime(2026, 11, 23, 14, 0, tzinfo=timezone.utc).timestamp()) == self.SETTLED

    def test_the_history_may_be_more_than_one_session_behind_the_quote(self):
        assert self._week(self._frame().iloc[:-1], quote_time=self.MONDAY) == self.LIVE

    def test_no_value_when_the_close_the_window_starts_from_is_missing(self):
        assert self._week(self._frame().drop(pd.Timestamp("2026-11-16")), quote_time=self.MONDAY) is None

    def test_an_official_close_off_the_stored_bar_is_measured_in_its_own_session(self):
        assert self._week(self._frame(), price=189.0, quote_time=self.FRIDAY) == (round((189.0 - 140.0) / 140.0 * 100, 6), True)

    def test_an_older_quote_never_moves_the_end_of_the_window_back(self):
        assert self._week(self._frame(), quote_time=datetime(2026, 11, 18, 20, 0, tzinfo=timezone.utc).timestamp()) == self.SETTLED

    def test_without_a_quote_time_the_previous_close_decides_unless_the_bar_before_is_the_same(self):
        assert self._week(self._frame(), previous_close=190.0) == self.LIVE
        assert self._week(self._frame(), previous_close=180.0) == self.SETTLED
        flat = self._frame()
        flat.loc[pd.Timestamp("2026-11-19"), "Close"] = 190.0
        assert self._week(flat, previous_close=190.0) == self.SETTLED

    @pytest.mark.parametrize("quote,expected", [
        ({"price": 190.0, "change_pts": 0.0, "quote_time": MONDAY}, 150.0),
        ({"price": 190.0, "change_pts": 10.0, "quote_time": FRIDAY}, 140.0),
        ({"price": 189.0, "change_pts": 4.0, "quote_time": FRIDAY}, 140.0),
        ({"price": 165.0, "change_pts": None, "quote_time": None}, 150.0),
        ({"price": None, "change_pts": None}, 150.0),
    ], ids=["today's unchanged price", "stale quote during the session", "official close off the stored bar", "no quote time goes by the clock", "no price goes by the clock"])
    def test_the_portfolio_five_day_anchor_of_a_share_follows_its_quote(self, anchor_files, quote, expected):
        assert self._five_day_anchor(self._frame(), quote) == expected

    def _five_day_anchor(self, frame, quote):
        from helpers import price_history_helpers as phh

        with patch("helpers.price_history_helpers.load_or_fetch_daily_history", return_value=frame), \
             patch("helpers.price_history_helpers.get_mutual_fund_tickers", return_value=set()), ExitStack() as stack:
            for ctx in self._clock():
                stack.enter_context(ctx)
            return phh.get_period_anchor_closes(["AAA"], quotes={"AAA": quote})["AAA"]["5d"]

    def test_the_anchor_is_empty_when_the_window_of_the_last_stored_close_has_no_start(self, anchor_files):
        frame = self._frame().drop(pd.Timestamp("2026-11-13"))
        older = datetime(2026, 11, 19, 20, 0, tzinfo=timezone.utc).timestamp()
        assert self._five_day_anchor(frame, {"price": 190.0, "change_pts": 10.0, "quote_time": older}) is None


class TestWindowsAcrossAMissingBar:
    """Yahoo left 18 December 2026 out of many London histories; Christmas Day and 28 December had no session."""

    CLOSES = {
        "2026-12-14": 195.0, "2026-12-15": 190.0, "2026-12-16": 192.0, "2026-12-17": 200.0,
        "2026-12-21": 206.0, "2026-12-22": 203.0, "2026-12-23": 207.0, "2026-12-24": 210.0,
    }

    def _settled(self, closes, ticker="ZZWEEK.L", sessions=5):
        closes = dict(sorted(closes.items()))
        frame = pd.DataFrame({"Close": list(closes.values())}, index=pd.DatetimeIndex(list(closes)))
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history", return_value=frame):
            return last_session_change(ticker, list(closes.values())[-1], sessions=sessions)

    def test_the_week_starts_five_sessions_back_not_five_bars_back(self):
        assert self._settled(self.CLOSES)[1] == pytest.approx(5.0)

    def test_the_week_has_no_value_when_it_would_start_on_the_missing_day(self):
        assert self._settled({**self.CLOSES, "2026-12-29": 294.0}) is None

    def test_a_bar_on_a_day_without_a_session_does_not_shorten_the_week(self):
        assert self._settled({**self.CLOSES, "2026-12-18": 288.0, "2026-12-28": 300.0, "2026-12-29": 294.0})[0] == pytest.approx(6.0)

    def test_two_bars_without_a_session_do_not_hide_the_previous_close(self):
        assert self._settled({"2026-12-24": 210.0, "2026-12-25": 1.0, "2026-12-28": 1.0, "2026-12-29": 212.0}, sessions=1)[0] == pytest.approx(2.0)

    def test_the_day_change_has_no_value_across_a_missing_session(self):
        until_21 = {day: close for day, close in self.CLOSES.items() if day <= "2026-12-21"}
        assert self._settled(until_21, sessions=1) is None
        assert self._settled(self.CLOSES, sessions=1)[0] == pytest.approx(3.0)

    @pytest.mark.parametrize("ticker", ["GBPUSD=X", "BTC-USD", "ZZWEEK.NZ"])
    def test_a_ticker_without_a_known_exchange_counts_its_own_bars(self, ticker):
        closes = {"2026-12-23": 1.0, "2026-12-24": 1.1, "2026-12-25": 1.2, "2026-12-28": 1.3, "2026-12-29": 1.4, "2026-12-30": 1.5}
        assert self._settled(closes, ticker=ticker)[0] == pytest.approx(0.5)


# ── pending_dividend_adjustment / dividend_adjusted ──────────────────────────

EX_EPOCH = int(datetime(2026, 12, 1, tzinfo=timezone.utc).timestamp())


@pytest.fixture
def dump(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "FUNDAMENTALS_DIR", tmp_path)

    def write(ticker="KO", **info):
        import json
        body = {"exDividendDate": EX_EPOCH, "lastDividendValue": 0.53, "currency": "USD"}
        body.update(info)
        (tmp_path / f"{ticker}.json").write_text(json.dumps(body))

    return write


def _bars_through(last: str, close=95.94, n=8, dividends=None) -> pd.DataFrame:
    idx = pd.bdate_range(end=last, periods=n)
    frame = pd.DataFrame({"Open": close, "High": close, "Low": close, "Close": close, "Volume": 1_000.0}, index=idx)
    if dividends is not None:
        frame["Dividends"] = dividends
    return frame


class TestPendingDividendAdjustment:
    def test_unbooked_dividend_scales_by_amount_over_last_close(self, dump):
        dump()
        ex_ts, factor = pending_dividend_adjustment("KO", _bars_through("2026-11-30"), date(2026, 12, 1))
        assert ex_ts == pd.Timestamp("2026-12-01")
        assert factor == pytest.approx(1 - 0.53 / 95.94)

    def test_no_dump_gives_none(self, dump):
        assert pending_dividend_adjustment("KO", _bars_through("2026-11-30"), date(2026, 12, 1)) is None

    def test_missing_amount_gives_none(self, dump):
        dump(lastDividendValue=None)
        assert pending_dividend_adjustment("KO", _bars_through("2026-11-30"), date(2026, 12, 1)) is None

    def test_ex_date_bar_with_stored_dividend_means_booked(self, dump):
        dump()
        hist = _bars_through("2026-12-01", dividends=0.0)
        hist.loc[hist.index[-1], "Dividends"] = 0.53
        assert pending_dividend_adjustment("KO", hist, date(2026, 12, 1)) is None

    def test_ex_date_bar_with_zero_dividend_still_pending(self, dump):
        dump()
        hist = _bars_through("2026-12-01", dividends=0.0)
        assert pending_dividend_adjustment("KO", hist, date(2026, 12, 1)) is not None

    def test_ex_date_bar_with_nan_dividend_gives_none(self, dump):
        dump()
        hist = _bars_through("2026-12-01", dividends=0.0)
        hist.loc[hist.index[-1], "Dividends"] = np.nan
        assert pending_dividend_adjustment("KO", hist, date(2026, 12, 1)) is None

    def test_ex_date_bar_without_dividends_column_gives_none(self, dump):
        dump()
        assert pending_dividend_adjustment("KO", _bars_through("2026-12-01"), date(2026, 12, 1)) is None

    def test_dividend_booked_a_day_off_the_ex_date_counts(self, dump):
        dump()
        hist = _bars_through("2026-12-02", dividends=0.0)
        hist.loc["2026-11-30", "Dividends"] = 0.53
        assert pending_dividend_adjustment("KO", hist, date(2026, 12, 2)) is None

    def test_future_ex_date_gives_none(self, dump):
        dump()
        assert pending_dividend_adjustment("KO", _bars_through("2026-11-27"), date(2026, 11, 30)) is None

    def test_no_bar_before_ex_date_gives_none(self, dump):
        dump()
        assert pending_dividend_adjustment("KO", _bars_through("2026-12-02", n=2, dividends=0.0).iloc[1:], date(2026, 12, 2)) is None

    def test_pence_quote_multiplies_the_amount_by_100(self, dump):
        dump(ticker="ULVR.L", currency="GBp", lastDividendValue=0.5)
        _, factor = pending_dividend_adjustment("ULVR.L", _bars_through("2026-11-30", close=4000.0), date(2026, 12, 1))
        assert factor == pytest.approx(1 - 50.0 / 4000.0)

    def test_implausible_fraction_gives_none(self, dump):
        dump(lastDividendValue=20.0)
        assert pending_dividend_adjustment("KO", _bars_through("2026-11-30"), date(2026, 12, 1)) is None

    def test_last_dividend_date_is_the_fallback_ex_date(self, dump):
        dump(exDividendDate=None, lastDividendDate=EX_EPOCH)
        assert pending_dividend_adjustment("KO", _bars_through("2026-11-30"), date(2026, 12, 1)) is not None


class TestDividendAdjusted:
    def test_scales_only_bars_before_the_ex_date_and_not_volume(self):
        frame = _bars_through("2026-12-01", n=4)
        out = dividend_adjusted(frame, (pd.Timestamp("2026-12-01"), 0.9))
        assert out["Close"].iloc[:-1].tolist() == pytest.approx([95.94 * 0.9] * 3)
        assert out["Open"].iloc[0] == pytest.approx(95.94 * 0.9)
        assert out["Close"].iloc[-1] == 95.94
        assert out["Volume"].tolist() == frame["Volume"].tolist()
        assert frame["Close"].iloc[0] == 95.94

    def test_none_returns_the_frame_unchanged(self):
        frame = _bars_through("2026-11-30")
        assert dividend_adjusted(frame, None) is frame


class TestShortHistoryTickers:
    def _bars(self, count):
        return pd.DataFrame({"Close": np.linspace(10.0, 11.0, count)})

    def test_fewer_bars_than_the_quant_scan_needs_is_short_and_enough_is_not(self):
        from constants import QUANT_SCAN_MIN_BARS
        from helpers.price_history_helpers import short_history_tickers
        frames = {"NEW": self._bars(QUANT_SCAN_MIN_BARS - 1), "OLD": self._bars(QUANT_SCAN_MIN_BARS)}
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history", side_effect=lambda ticker, **kwargs: frames[ticker]) as load:
            assert short_history_tickers(["NEW", "OLD"]) == {"NEW"}
        assert all(call.kwargs["cache_only"] is True and call.kwargs["read_only"] is True for call in load.call_args_list)

    def test_a_ticker_without_stored_history_is_not_short(self):
        from helpers.price_history_helpers import short_history_tickers
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history", return_value=None):
            assert short_history_tickers(["NONE"]) == set()

    def test_no_tickers_is_empty(self):
        from helpers.price_history_helpers import short_history_tickers
        assert short_history_tickers([]) == set()
