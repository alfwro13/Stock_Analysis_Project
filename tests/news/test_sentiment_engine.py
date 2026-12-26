"""Tests for sentiment_engine pure-logic helpers."""
import numpy as np
import pandas as pd
import pytest
from datetime import date
from unittest.mock import patch

pytestmark = pytest.mark.restore_tables("fear_greed_history")

from news import sentiment_engine
from news.sentiment_engine import (
    generate_ftse_gbp_figure,
    generate_sentiment_figure,
    generate_uk_yield_equity_figure,
    generate_vix_spy_figure,
    generate_yield_equity_figure,
    fetch_parquet_data,
    fetch_stock_data,
    bucket_fear_greed,
    get_latest_fear_greed,
)


# ---------------------------------------------------------------------------
# fetch_parquet_data — tests via a real temp Parquet file
# ---------------------------------------------------------------------------


class TestFetchParquetData:
    def test_missing_file_returns_empty(self, tmp_path):
        from config import HISTORICAL_DIR
        with patch("news.sentiment_engine.HISTORICAL_DIR", tmp_path):
            result = fetch_parquet_data("NONEXISTENT.parquet", "2025-01-01")
        assert result.empty

    def test_correct_column_rename(self, tmp_path):
        df = pd.DataFrame({"Close": [100.0, 200.0]}, index=pd.to_datetime(["2025-03-01", "2025-04-01"]))
        (tmp_path / "FTSE_BASELINE.parquet").write_bytes(df.to_parquet())
        with patch("news.sentiment_engine.HISTORICAL_DIR", tmp_path):
            result = fetch_parquet_data("FTSE_BASELINE.parquet", "2025-01-01")
        assert "FTSE_Close" in result.columns
        assert "Close" not in result.columns

    def test_filters_by_start_date(self, tmp_path):
        df = pd.DataFrame(
            {"Close": [1.0, 2.0, 3.0]},
            index=pd.to_datetime(["2025-01-01", "2025-06-01", "2025-12-01"])
        )
        (tmp_path / "FTSE_BASELINE.parquet").write_bytes(df.to_parquet())
        with patch("news.sentiment_engine.HISTORICAL_DIR", tmp_path):
            result = fetch_parquet_data("FTSE_BASELINE.parquet", "2025-06-01")
        # Only rows on or after start_date survive
        assert len(result) == 2
        assert all(idx >= date(2025, 6, 1) for idx in result.index)

    def test_prefix_extracted_from_filename(self, tmp_path):
        df = pd.DataFrame({"Close": [1.5]}, index=pd.to_datetime(["2025-01-01"]))
        (tmp_path / "GBPUSD_BASELINE.parquet").write_bytes(df.to_parquet())
        with patch("news.sentiment_engine.HISTORICAL_DIR", tmp_path):
            result = fetch_parquet_data("GBPUSD_BASELINE.parquet", "2024-01-01")
        assert "GBPUSD_Close" in result.columns


# ---------------------------------------------------------------------------
# fetch_stock_data — via yahoo_engine mock
# ---------------------------------------------------------------------------

class TestFetchStockData:
    def _make_spy_df(self, dates, closes):
        df = pd.DataFrame({"Close": closes}, index=pd.to_datetime(dates))
        df.index.name = "Date"
        return df

    def test_returns_empty_when_yahoo_returns_empty(self):
        with patch("news.sentiment_engine.yahoo_engine") as mock_ye:
            mock_ye.get_price_history.return_value = {"SPY": pd.DataFrame()}
            result = fetch_stock_data("SPY", "2025-01-01")
        assert result.empty

    def test_returns_empty_when_ticker_absent(self):
        with patch("news.sentiment_engine.yahoo_engine") as mock_ye:
            mock_ye.get_price_history.return_value = {}
            result = fetch_stock_data("SPY", "2025-01-01")
        assert result.empty

    def test_column_renamed_to_ticker_close(self):
        df = self._make_spy_df(["2025-06-01", "2025-06-02"], [500.0, 510.0])
        with patch("news.sentiment_engine.yahoo_engine") as mock_ye:
            mock_ye.get_price_history.return_value = {"SPY": df}
            result = fetch_stock_data("SPY", "2025-01-01")
        assert "SPY_Close" in result.columns
        assert "Close" not in result.columns

    def test_filters_rows_before_start_date(self):
        df = self._make_spy_df(
            ["2025-01-01", "2025-06-01", "2025-12-01"],
            [400.0, 500.0, 600.0],
        )
        with patch("news.sentiment_engine.yahoo_engine") as mock_ye:
            mock_ye.get_price_history.return_value = {"SPY": df}
            result = fetch_stock_data("SPY", "2025-06-01")
        assert len(result) == 2
        assert all(idx >= date(2025, 6, 1) for idx in result.index)


# ---------------------------------------------------------------------------
# bucket_fear_greed — CNN's published boundaries
# ---------------------------------------------------------------------------

class TestBucketFearGreed:
    def test_extreme_fear_below_25(self):
        assert bucket_fear_greed(0) == "Extreme Fear"
        assert bucket_fear_greed(24.9) == "Extreme Fear"

    def test_fear_25_to_44(self):
        assert bucket_fear_greed(25) == "Fear"
        assert bucket_fear_greed(44.9) == "Fear"

    def test_neutral_45_to_55(self):
        assert bucket_fear_greed(45) == "Neutral"
        assert bucket_fear_greed(55.9) == "Neutral"

    def test_greed_56_to_75(self):
        assert bucket_fear_greed(56) == "Greed"
        assert bucket_fear_greed(75.9) == "Greed"

    def test_extreme_greed_76_and_above(self):
        assert bucket_fear_greed(76) == "Extreme Greed"
        assert bucket_fear_greed(100) == "Extreme Greed"


# ---------------------------------------------------------------------------
# Fear & Greed persistence — fear_greed_history in the shared test DB
# ---------------------------------------------------------------------------

def _fg_rows():
    from db.database import get_connection
    conn = get_connection()
    try:
        return [tuple(r) for r in conn.execute("SELECT date, value, fetched_at FROM fear_greed_history ORDER BY date").fetchall()]
    finally:
        conn.close()


def _fg_clear():
    from db.database import get_connection
    conn = get_connection()
    try:
        conn.execute("DELETE FROM fear_greed_history")
        conn.commit()
    finally:
        conn.close()


def _fg_insert(date_str, value):
    from db.database import get_connection
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO fear_greed_history (date, value, fetched_at) VALUES (?, ?, ?)",
            (date_str, value, "2026-06-30 00:00:00"),
        )
        conn.commit()
    finally:
        conn.close()


class TestGetLatestFearGreed:
    @pytest.fixture(autouse=True)
    def _empty_table(self):
        _fg_clear()
        with patch("news.sentiment_engine._check_and_trigger_async_refresh"):
            yield

    def test_empty_table_returns_all_none(self):
        assert get_latest_fear_greed() == {"value": None, "label": None, "as_of": None}

    def test_newest_row_wins_with_label(self):
        _fg_insert("2026-06-28", 20.0)
        _fg_insert("2026-06-30", 62.0)
        _fg_insert("2026-06-29", 40.0)
        assert get_latest_fear_greed() == {"value": 62.0, "label": "Greed", "as_of": "2026-06-30"}

    def test_label_follows_bucket_of_newest_value(self):
        _fg_insert("2026-06-29", 80.0)
        _fg_insert("2026-06-30", 10.0)
        result = get_latest_fear_greed()
        assert result["label"] == "Extreme Fear"
        assert result["as_of"] == "2026-06-30"

    def test_does_not_touch_the_heavy_chart_html_cache_keys(self):
        _fg_insert("2026-06-30", 40.0)
        cache = {"sentiment_html": "<div>existing chart</div>"}
        with patch.object(sentiment_engine, "_MACRO_HTML_CACHE", cache):
            get_latest_fear_greed()
        assert cache == {"sentiment_html": "<div>existing chart</div>"}


def _cnn_payload(points):
    """points: list of (iso date, value); x is epoch milliseconds."""
    return {"fear_and_greed_historical": {"data": [
        {"x": int(pd.Timestamp(d).timestamp() * 1000), "y": v} for d, v in points
    ]}}


def _fake_response(payload):
    resp = type("R", (), {})()
    resp.raise_for_status = lambda: None
    resp.json = lambda: payload
    return resp


class TestFetchFearGreedPersistence:
    @pytest.fixture(autouse=True)
    def _empty_table(self):
        _fg_clear()

    def test_rows_written_and_frame_returned(self):
        payload = _cnn_payload([("2026-06-29", 41.5), ("2026-06-30", 63.0)])
        with patch("news.sentiment_engine.requests.get", return_value=_fake_response(payload)):
            df = sentiment_engine.fetch_fear_greed_data("2026-06-01")
        assert list(df['Fear_Greed_Index']) == [41.5, 63.0]
        assert [(d, v) for d, v, _ in _fg_rows()] == [("2026-06-29", 41.5), ("2026-06-30", 63.0)]

    @pytest.mark.parametrize("opened, stored", [("2026-12-22", ["2026-12-21", "2026-12-22"]), ("2026-12-23", ["2026-12-21", "2026-12-22", "2026-12-23"])])
    def test_a_point_dated_after_the_last_opened_us_session_is_left_out(self, opened, stored):
        payload = _cnn_payload([("2026-12-21", 43.3), ("2026-12-22", 44.0), ("2026-12-23 12:41", 44.0)])
        opened_at = pd.Timestamp(f"{opened} 14:30", tz="UTC").to_pydatetime()
        with patch("news.sentiment_engine.requests.get", return_value=_fake_response(payload)), \
             patch("news.sentiment_engine.last_session_open_utc", return_value=opened_at):
            df = sentiment_engine.fetch_fear_greed_data("2026-12-01")
        assert [d for d, _, _ in _fg_rows()] == [str(d) for d in df.index] == stored

    def test_same_date_twice_keeps_last(self):
        payload = _cnn_payload([("2026-06-30", 50.0), ("2026-06-30", 55.0)])
        with patch("news.sentiment_engine.requests.get", return_value=_fake_response(payload)):
            sentiment_engine.fetch_fear_greed_data("2026-06-01")
        assert [(d, v) for d, v, _ in _fg_rows()] == [("2026-06-30", 55.0)]

    def test_refetch_updates_value_and_fetched_at(self):
        _fg_insert("2026-06-30", 40.0)
        payload = _cnn_payload([("2026-06-30", 70.0)])
        with patch("news.sentiment_engine.requests.get", return_value=_fake_response(payload)):
            sentiment_engine.fetch_fear_greed_data("2026-06-01")
        rows = _fg_rows()
        assert len(rows) == 1
        assert rows[0][1] == 70.0
        assert rows[0][2] != "2026-06-30 00:00:00"

    def test_an_unchanged_value_keeps_the_time_it_was_first_fetched(self):
        _fg_insert("2026-06-29", 40.0)
        _fg_insert("2026-06-30", 50.0)
        payload = _cnn_payload([("2026-06-29", 40.0), ("2026-06-30", 50.04)])
        with patch("news.sentiment_engine.requests.get", return_value=_fake_response(payload)):
            sentiment_engine.fetch_fear_greed_data("2026-06-01")
        unchanged, changed = _fg_rows()
        assert unchanged == ("2026-06-29", 40.0, "2026-06-30 00:00:00")
        assert changed[1] == 50.04 and changed[2] != "2026-06-30 00:00:00"

    def test_request_exception_leaves_rows_untouched(self):
        _fg_insert("2026-06-30", 40.0)
        with patch("news.sentiment_engine.requests.get", side_effect=RuntimeError("boom")):
            df = sentiment_engine.fetch_fear_greed_data("2026-06-01")
        assert df.empty
        assert _fg_rows() == [("2026-06-30", 40.0, "2026-06-30 00:00:00")]

    def test_bad_json_leaves_rows_untouched(self):
        _fg_insert("2026-06-30", 40.0)
        with patch("news.sentiment_engine.requests.get", return_value=_fake_response({"unexpected": 1})):
            df = sentiment_engine.fetch_fear_greed_data("2026-06-01")
        assert df.empty
        assert _fg_rows() == [("2026-06-30", 40.0, "2026-06-30 00:00:00")]


# ---------------------------------------------------------------------------
# Chart layout — every sentiment_engine chart follows AGENTS.md rule 18
# ---------------------------------------------------------------------------

def _frame(**columns):
    idx = pd.date_range("2026-04-01", periods=30, freq="B")
    return pd.DataFrame({name: np.linspace(*bounds, 30) for name, bounds in columns.items()}, index=idx)


def _assert_rule_18_layout(layout):
    assert layout.title.x == 0.5 and layout.title.xanchor == "center"
    assert layout.legend.orientation == "h"
    assert layout.legend.yanchor == "top" and layout.legend.y == -0.15
    assert layout.legend.xanchor == "center" and layout.legend.x == 0.5
    assert layout.yaxis.automargin is True and layout.yaxis2.automargin is True
    assert layout.margin.b >= 60
    assert layout.height >= 400


class TestChartLayoutConvention:
    def test_fear_greed_figure(self):
        df = _frame(SPY_Close=(500, 520), Fear_Greed_Index=(20, 80))
        _assert_rule_18_layout(generate_sentiment_figure(df).layout)

    def test_vix_spy_figure(self):
        df = _frame(SPY_Close=(500, 520), VIX_Close=(15, 25))
        with patch("news.sentiment_engine.get_vix_spy_data", return_value=df):
            fig = generate_vix_spy_figure()
        _assert_rule_18_layout(fig.layout)

    @pytest.mark.parametrize("builder, columns", [
        (generate_yield_equity_figure, dict(SPY_Close=(500, 520), **{"^TYX_Close": (4.5, 5.0)})),
        (generate_uk_yield_equity_figure, dict(FTSE_Close=(8000, 8200), UK_Close=(4.2, 4.6))),
        (generate_ftse_gbp_figure, dict(FTSE_Close=(8000, 8200), GBPUSD_Close=(1.25, 1.30))),
    ])
    def test_merged_frame_figures(self, builder, columns):
        _assert_rule_18_layout(builder(_frame(**columns)).layout)


class TestAsyncChartCruncherWorker:
    def test_worker_caches_all_three_shared_builder_charts_with_rule_18_layout(self, monkeypatch):
        frames = {
            "SPY": _frame(SPY_Close=(500, 520)),
            "^TYX": _frame(**{"^TYX_Close": (4.5, 5.0)}),
            "FTSE_BASELINE.parquet": _frame(FTSE_Close=(8000, 8200)),
            "UK_GILT_BASELINE.parquet": _frame(UK_Close=(4.2, 4.6)),
            "GBPUSD_BASELINE.parquet": _frame(GBPUSD_Close=(1.25, 1.30)),
        }
        cache = {}
        monkeypatch.setattr(sentiment_engine, "_MACRO_HTML_CACHE", cache)
        monkeypatch.setattr(sentiment_engine, "_IS_REFRESHING", True)
        monkeypatch.setattr(sentiment_engine, "_LAST_CACHE_TIME", 0.0)
        monkeypatch.setattr(sentiment_engine, "get_sentiment_data", lambda: None)
        monkeypatch.setattr(sentiment_engine, "generate_vix_spy_figure", lambda: None)
        monkeypatch.setattr(sentiment_engine, "fetch_stock_data", lambda ticker, start: frames[ticker])
        monkeypatch.setattr(sentiment_engine, "fetch_parquet_data", lambda name, start: frames[name])

        sentiment_engine._async_chart_cruncher_worker()

        for key in ("yield_equity_html", "uk_yield_equity_html", "ftse_gbp_html"):
            assert '"y":-0.15' in cache[key].replace(" ", "")
            assert '"height":420' in cache[key].replace(" ", "")

    def _run_worker(self, monkeypatch, sentiment_df):
        monkeypatch.setattr(sentiment_engine, "_MACRO_HTML_CACHE", {})
        monkeypatch.setattr(sentiment_engine, "_IS_REFRESHING", True)
        monkeypatch.setattr(sentiment_engine, "_LAST_CACHE_TIME", 0.0)
        monkeypatch.setattr(sentiment_engine, "get_sentiment_data", lambda: sentiment_df)
        monkeypatch.setattr(sentiment_engine, "generate_vix_spy_figure", lambda: None)
        monkeypatch.setattr(sentiment_engine, "fetch_stock_data", lambda ticker, start: pd.DataFrame())
        monkeypatch.setattr(sentiment_engine, "fetch_parquet_data", lambda name, start: pd.DataFrame())
        sentiment_engine._async_chart_cruncher_worker()

    def test_worker_stamps_cache_time_only_when_fear_greed_was_obtained(self, monkeypatch):
        self._run_worker(monkeypatch, None)
        assert sentiment_engine._LAST_CACHE_TIME == 0.0

        self._run_worker(monkeypatch, _frame(SPY_Close=(500, 520), Fear_Greed_Index=(40, 60)))
        assert sentiment_engine._LAST_CACHE_TIME > 0.0
        assert "fear_greed_value" not in sentiment_engine._MACRO_HTML_CACHE


class TestRefreshGate:
    @pytest.fixture
    def thread_spy(self, monkeypatch):
        monkeypatch.setattr(sentiment_engine, "_IS_REFRESHING", False)
        with patch.object(sentiment_engine, "threading") as fake_threading:
            yield fake_threading.Thread
        monkeypatch.setattr(sentiment_engine, "_IS_REFRESHING", False)

    def test_cache_younger_than_ttl_spawns_no_rebuild(self, monkeypatch, thread_spy):
        monkeypatch.setattr(sentiment_engine, "_LAST_CACHE_TIME", sentiment_engine.time.time() - 300)
        sentiment_engine._check_and_trigger_async_refresh()
        thread_spy.assert_not_called()

    def test_cache_older_than_ttl_spawns_one_rebuild(self, monkeypatch, thread_spy):
        ttl = sentiment_engine.SENTIMENT_VISUAL_CACHE_TTL_SECONDS
        monkeypatch.setattr(sentiment_engine, "_LAST_CACHE_TIME", sentiment_engine.time.time() - ttl - 1)
        sentiment_engine._check_and_trigger_async_refresh()
        sentiment_engine._check_and_trigger_async_refresh()
        thread_spy.assert_called_once()


class TestRunNextcloudAlertErrorText:
    def test_unexpected_exception_returns_fixed_text(self):
        secret = "secret detail https://x.example/token"
        with patch.object(sentiment_engine, "get_sentiment_data", side_effect=RuntimeError(secret)):
            ok, message = sentiment_engine.run_nextcloud_alert()
        assert ok is False
        assert message == "Unexpected error while building the alert."
        assert "secret" not in message and "x.example" not in message

    def test_chart_render_exception_returns_fixed_text(self):
        df = pd.DataFrame({"SPY_Close": [1.0, 2.0], "Fear_Greed_Index": [10, 20]},
                          index=pd.date_range("2024-01-01", periods=2))
        secret = "secret detail https://x.example/token"
        with patch.object(sentiment_engine, "get_sentiment_data", return_value=df), \
                patch.object(sentiment_engine.plt, "subplots", side_effect=RuntimeError(secret)):
            ok, message = sentiment_engine.run_nextcloud_alert()
        assert ok is False
        assert message == "Chart rendering failed."
        assert "secret" not in message and "x.example" not in message


@pytest.mark.parametrize("payload, status, format_changed", [
    (_cnn_payload([("2026-06-29", 41.5)]), "ok", False),
    ({"unexpected": 1}, "failed", True),
])
def test_the_fear_greed_request_records_its_outcome(provider_calls, payload, status, format_changed):
    with patch("news.sentiment_engine.requests.get", return_value=_fake_response(payload)):
        sentiment_engine.fetch_fear_greed_data("2026-06-01")
    assert [(c.source, c.status, c.dataset, c.format_changed) for c in provider_calls] == [("cnn_fear_greed", status, None, format_changed)]
