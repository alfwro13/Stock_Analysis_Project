"""
tests/visuals/test_visuals_charts.py — Chart functions in visuals/ticker_charts.py, visuals/macro.py and visuals/ai.py (non-ETF)

Covers:
 - create_anomaly_score_chart (threshold coloring)
 - create_anomaly_feature_radar (AXES normalization and clipping)
 - create_ai_contagion_performance_chart (empty guard, normalisation) [visuals.ai]
 - create_ai_contagion_correlation_heatmap (<2 tickers guard, correlation) [visuals.ai]
 - Smoke tests for macro economic charts (return HTML, empty-data guard)
 - create_yield_vs_gdp_chart (gap shading split, GDP step alignment, rule-18 layout)
 - rule-18 layout of every visuals/macro.py Market Sentiment chart (apply_sentiment_chart_layout)
"""

import base64
import json

import pytest
import pandas as pd
import numpy as np
from datetime import datetime, timezone
from unittest.mock import patch

from db.database import get_connection
from helpers.macro_indicator_helpers import MACRO_MAX_AGE_DAYS, macro_history

from visuals.ticker_charts import (
    create_anomaly_score_chart,
    create_anomaly_feature_radar,
    create_intraday_chart,
    create_macro_chart,
    create_pension_value_chart,
)
from visuals.macro import (
    SENTIMENT_CHART_HEIGHT,
    create_us_inflation_chart,
    create_uk_inflation_chart,
    create_us_liquidity_chart,
    create_us_credit_chart,
    create_uk_liquidity_chart,
    create_uk_credit_chart,
    create_yield_curve_chart,
    create_yield_vs_gdp_chart,
)
from visuals.ai import (
    create_ai_contagion_performance_chart,
    create_ai_contagion_correlation_heatmap,
)

pytestmark = pytest.mark.visuals


# ──────────────────────────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────────────────────────

def _anomaly_df(n: int = 30, high_score: bool = False) -> pd.DataFrame:
    idx = pd.date_range("2026-04-01", periods=n, freq="B")
    scores = np.linspace(0.3, 0.9 if high_score else 0.5, n)
    prices = np.linspace(100.0, 110.0, n)
    return pd.DataFrame({"anomaly_score": scores, "close_price": prices}, index=idx)


def _ohlcv_df(n: int = 30) -> pd.DataFrame:
    idx = pd.date_range("2026-04-01", periods=n, freq="B")
    closes = np.linspace(100.0, 110.0, n)
    return pd.DataFrame({
        "Open": closes * 0.99, "High": closes * 1.01,
        "Low": closes * 0.98, "Close": closes,
        "Volume": np.full(n, 1_000_000.0),
    }, index=idx)


# ──────────────────────────────────────────────────────────────────────────────
# create_anomaly_score_chart
# ──────────────────────────────────────────────────────────────────────────────

class TestCreateAnomalyScoreChart:

    def test_returns_html_string_naming_the_ticker(self):
        result = create_anomaly_score_chart(_anomaly_df(), "NVDA", 0.98)
        assert "<div" in result and "NVDA" in result

    @pytest.mark.parametrize("score, colour, absent", [
        (0.98, '"#ff4d4d","#ff4d4d"', '"#00ffcc","#00ffcc"'),
        (0.9799, '"#00ffcc","#00ffcc"', '"#ff4d4d","#ff4d4d"'),
    ])
    def test_a_day_at_or_above_the_alert_level_is_red(self, score, colour, absent):
        df = _anomaly_df(n=5)
        df["anomaly_score"] = score
        result = create_anomaly_score_chart(df, "X", 0.98)
        assert colour in result and absent not in result

    def test_the_alert_level_is_shown_as_a_percentage(self):
        assert "Alert level (85%)" in create_anomaly_score_chart(_anomaly_df(), "X", 0.85)


# ──────────────────────────────────────────────────────────────────────────────
# create_anomaly_feature_radar
# ──────────────────────────────────────────────────────────────────────────────

class TestCreateAnomalyFeatureRadar:

    _BASE_FEATURES = {
        "volume_ratio": 1.5,
        "rsi_14": 60.0,
        "daily_return_pct": 2.0,
        "sma50_dist_pct": 5.0,
        "hist_vol_20": 0.3,
    }

    def test_returns_html_string(self):
        result = create_anomaly_feature_radar(self._BASE_FEATURES, "AAPL")
        assert isinstance(result, str)
        assert "<div" in result

    def test_ticker_in_output(self):
        result = create_anomaly_feature_radar(self._BASE_FEATURES, "NVDA")
        assert "NVDA" in result

    def test_values_clamped_to_0_1(self):
        extreme = {k: 9999.0 for k in self._BASE_FEATURES}
        result = create_anomaly_feature_radar(extreme, "X")
        assert "1.0" in result

    @pytest.mark.parametrize("unknown", [{}, {"rsi_14": None}])
    def test_a_measure_without_a_value_is_left_out(self, unknown):
        features = {k: v for k, v in self._BASE_FEATURES.items() if k != "rsi_14"} | unknown
        result = create_anomaly_feature_radar(features, "X")
        assert "Volume Ratio" in result and "RSI (14)" not in result

    @pytest.mark.parametrize("features", [{}, {"volume_ratio": 1.0, "rsi_14": 50.0}])
    def test_fewer_than_three_measures_draw_nothing(self, features):
        assert create_anomaly_feature_radar(features, "X") is None

    def test_beta_is_not_an_axis(self):
        assert "Beta" not in create_anomaly_feature_radar({**self._BASE_FEATURES, "beta": 1.2}, "X")


# ──────────────────────────────────────────────────────────────────────────────
# create_ai_contagion_performance_chart
# ──────────────────────────────────────────────────────────────────────────────

class TestCreateAiContagionPerformanceChart:

    def _ticker_dfs(self, n: int = 30) -> dict:
        idx = pd.date_range("2026-04-01", periods=n, freq="B")
        return {
            "NVDA": pd.DataFrame({"Close": np.linspace(100.0, 120.0, n)}, index=idx),
            "MSFT": pd.DataFrame({"Close": np.linspace(200.0, 190.0, n)}, index=idx),
        }

    def test_returns_html_string(self):
        result = create_ai_contagion_performance_chart(self._ticker_dfs())
        assert isinstance(result, str)
        assert "<div" in result

    def test_empty_dict_returns_no_data_html(self):
        result = create_ai_contagion_performance_chart({})
        assert "No Data" in result

    def test_ticker_with_zero_first_close_skipped(self):
        idx = pd.date_range("2026-04-01", periods=5, freq="B")
        dfs = {"BAD": pd.DataFrame({"Close": [0.0, 1.0, 2.0, 3.0, 4.0]}, index=idx)}
        result = create_ai_contagion_performance_chart(dfs)
        assert isinstance(result, str)

    def test_normalised_base_is_100(self):
        idx = pd.date_range("2026-04-01", periods=5, freq="B")
        dfs = {"NVDA": pd.DataFrame({"Close": [50.0, 55.0, 60.0, 65.0, 70.0]}, index=idx)}
        result = create_ai_contagion_performance_chart(dfs)
        assert "100" in result

    def test_period_label_appears_in_title(self):
        result = create_ai_contagion_performance_chart(self._ticker_dfs(), period_label="Intraday")
        assert "Intraday" in result


# ──────────────────────────────────────────────────────────────────────────────
# create_ai_contagion_correlation_heatmap
# ──────────────────────────────────────────────────────────────────────────────

class TestCreateAiContagionCorrelationHeatmap:

    def _ticker_dfs(self, n: int = 30) -> dict:
        idx = pd.date_range("2026-04-01", periods=n, freq="B")
        rng = np.random.default_rng(42)
        dfs = {}
        for ticker in ["NVDA", "MSFT", "GOOGL"]:
            dfs[ticker] = pd.DataFrame({"Close": 100 + rng.normal(0, 1, n).cumsum()}, index=idx)
        return dfs

    def test_returns_html_string(self):
        result = create_ai_contagion_correlation_heatmap(self._ticker_dfs())
        assert isinstance(result, str)
        assert "<div" in result

    def test_insufficient_tickers_returns_no_data_html(self):
        idx = pd.date_range("2026-04-01", periods=10, freq="B")
        single = {"NVDA": pd.DataFrame({"Close": np.linspace(100, 110, 10)}, index=idx)}
        result = create_ai_contagion_correlation_heatmap(single)
        assert "Insufficient Data" in result

    def test_empty_dict_returns_no_data_html(self):
        result = create_ai_contagion_correlation_heatmap({})
        assert "Insufficient Data" in result

    def test_diagonal_values_are_one(self):
        result = create_ai_contagion_correlation_heatmap(self._ticker_dfs())
        assert "1.00" in result

    def test_tickers_appear_in_output(self):
        result = create_ai_contagion_correlation_heatmap(self._ticker_dfs())
        assert "NVDA" in result
        assert "MSFT" in result


# ──────────────────────────────────────────────────────────────────────────────
# Macro chart smoke tests (thin wrappers — verify HTML output + empty guards)
# ──────────────────────────────────────────────────────────────────────────────

class TestMacroChartSmoke:

    def _spy(self, n: int = 30) -> pd.DataFrame:
        idx = pd.date_range("2026-04-01", periods=n, freq="B")
        return pd.DataFrame({"Close": np.linspace(500.0, 520.0, n)}, index=idx)

    def _series(self, n: int = 24, val: float = 3.5) -> pd.DataFrame:
        idx = pd.date_range("2024-01-01", periods=n, freq="MS")
        return pd.DataFrame({"value": np.full(n, val)}, index=idx)

    def test_us_inflation_returns_html(self):
        result = create_us_inflation_chart(self._spy(), self._series())
        assert isinstance(result, str) and "<div" in result

    def test_us_inflation_empty_dataframes(self):
        result = create_us_inflation_chart(pd.DataFrame(), pd.DataFrame())
        assert isinstance(result, str)

    def test_uk_inflation_returns_html(self):
        result = create_uk_inflation_chart(self._spy(), self._series())
        assert isinstance(result, str) and "<div" in result

    def test_us_liquidity_returns_html(self):
        result = create_us_liquidity_chart(self._spy(), self._series(val=21000.0))
        assert isinstance(result, str) and "<div" in result

    def test_us_credit_returns_html(self):
        result = create_us_credit_chart(self._series(val=4.5))
        assert isinstance(result, str) and "<div" in result

    def test_yield_curve_returns_html(self):
        result = create_yield_curve_chart(self._series(val=-0.5))
        assert isinstance(result, str) and "<div" in result

    def test_yield_curve_empty_dataframe(self):
        result = create_yield_curve_chart(pd.DataFrame())
        assert isinstance(result, str)

    def test_yield_curve_inverted_shading_does_not_bridge_a_gap(self):
        df = self._series(val=-0.5)
        df.iloc[10:15, 0] = np.nan
        fig = _captured(lambda: create_yield_curve_chart(df))
        fill = _values(fig, 1)
        assert fill[10:15] == [0.0] * 5
        assert fill[9] == fill[15] == -0.5
        assert np.isnan(_values(fig, 0)[10:15]).all()

    def test_uk_liquidity_returns_html(self):
        result = create_uk_liquidity_chart(self._spy(), self._series(val=3200.0))
        assert isinstance(result, str) and "<div" in result

    def test_uk_credit_returns_html(self):
        result = create_uk_credit_chart(self._series(val=2.5))
        assert isinstance(result, str) and "<div" in result


def _captured(build):
    captured = []
    with patch("plotly.graph_objects.Figure.to_html", autospec=True,
               side_effect=lambda fig, **kw: captured.append(fig) or "<div></div>"):
        build()
    return captured[0]


def _values(fig, trace):
    """A trace's y values as they stand in the figure's JSON, NaN for a gap."""
    y = json.loads(fig.to_json())["data"][trace]["y"]
    if isinstance(y, dict):
        return np.frombuffer(base64.b64decode(y["bdata"]), dtype=y["dtype"]).tolist()
    return [float("nan") if v is None else v for v in y]


def _yield_vs_gdp(df_yield, df_gdp, region, gdp_known=None):
    if gdp_known is None:
        index = df_yield.index if not df_yield.empty else pd.DatetimeIndex([])
        gdp_known = pd.Series(True, index=index)
    return create_yield_vs_gdp_chart(df_yield, df_gdp, region, gdp_known)


# ──────────────────────────────────────────────────────────────────────────────
# create_yield_vs_gdp_chart
# ──────────────────────────────────────────────────────────────────────────────

class TestCreateYieldVsGdpChart:

    @staticmethod
    def _frame(values, start="2026-06-01"):
        idx = pd.date_range(start, periods=len(values), freq="D")
        return pd.DataFrame({"value": values}, index=idx)

    @staticmethod
    def _figure(df_yield, df_gdp, region="US", gdp_known=None):
        return _captured(lambda: _yield_vs_gdp(df_yield, df_gdp, region, gdp_known))

    def test_returns_html_with_both_series_and_both_shading_bands(self):
        result = _yield_vs_gdp(self._frame([4.0, 4.5, 5.5]), self._frame([5.0]), "US")
        assert "<div" in result
        for label in ("10Y Treasury Yield", "US Nominal GDP YoY", "Yield below growth", "Yield above growth"):
            assert label in result

    def test_uk_labels_the_gilt(self):
        result = _yield_vs_gdp(self._frame([4.0, 4.5]), self._frame([4.2]), "UK")
        assert "10Y Gilt Yield" in result and "UK Nominal GDP YoY" in result

    def test_empty_inputs_return_unavailable_message(self):
        assert _yield_vs_gdp(pd.DataFrame(), self._frame([5.0]), "US") == "<p>Data unavailable.</p>"
        assert _yield_vs_gdp(self._frame([4.0]), pd.DataFrame(), "US") == "<p>Data unavailable.</p>"

    def test_yield_entirely_before_first_gdp_point_is_unavailable(self):
        result = _yield_vs_gdp(self._frame([4.0, 4.1], "2026-01-01"), self._frame([5.0], "2026-06-01"), "US")
        assert result == "<p>Data unavailable.</p>"

    def test_shading_splits_at_the_gdp_level(self):
        """Yield 4 then 6 against GDP 5: green covers [4, 5] on day one, red covers [5, 6] on day two."""
        fig = self._figure(self._frame([4.0, 6.0]), self._frame([5.0]))
        green_base, green_top, red_base, red_top = (list(fig.data[i].y) for i in (2, 3, 4, 5))
        assert (green_base, green_top) == ([4.0, 6.0], [5.0, 6.0])
        assert (red_base, red_top) == ([5.0, 5.0], [5.0, 6.0])
        assert fig.data[3].fill == "tonexty" and fig.data[5].fill == "tonexty"

    def test_gdp_line_joins_release_points_directly_instead_of_stepping(self):
        """DB rows are daily forward-filled; only the days the value changed are releases, and the line runs straight between them."""
        gdp = self._frame([6.0, 6.0, 6.0, 5.0, 5.0, 5.0, 5.0, 4.0, 4.0, 4.0])
        fig = self._figure(self._frame([4.0] * 10), gdp)
        assert len(fig.data) == 6
        assert list(fig.data[1].y) == pytest.approx([6.0, 5.667, 5.333, 5.0, 4.75, 4.5, 4.25, 4.0, 4.0, 4.0], abs=0.001)
        assert list(fig.data[0].customdata) == [f" (gap vs GDP {4.0 - g:+.2f} pp)" for g in fig.data[1].y]

    def test_yield_history_before_first_gdp_point_is_trimmed(self):
        yld = self._frame([4.0, 4.1, 4.2, 4.3], "2026-05-30")
        fig = self._figure(yld, self._frame([5.0], "2026-06-01"))
        assert list(fig.data[0].x)[0] == pd.Timestamp("2026-06-01")

    def test_gdp_line_and_shading_end_where_gdp_is_no_longer_known(self):
        yld = self._frame([4.0, 6.0, 4.0, 6.0])
        fig = self._figure(yld, self._frame([5.0]), gdp_known=pd.Series([True, True, False, False], index=yld.index))
        assert list(fig.data[0].y) == [4.0, 6.0, 4.0, 6.0]
        assert _values(fig, 1)[:2] == [5.0, 5.0] and np.isnan(_values(fig, 1)[2:]).all()
        assert all(list(t.x) == list(yld.index[:2]) for t in fig.data[2:])
        assert list(fig.data[0].customdata) == [" (gap vs GDP -1.00 pp)", " (gap vs GDP +1.00 pp)", "", ""]

    def test_shading_does_not_bridge_dates_without_a_gdp_figure(self):
        yld = self._frame([4.0, 4.0, 4.0, 4.0, 4.0])
        fig = self._figure(yld, self._frame([5.0]), gdp_known=pd.Series([True, True, False, True, True], index=yld.index))
        fills = [t for t in fig.data if t.fill == "tonexty"]
        assert [list(t.x) for t in fills] == [list(yld.index[:2])] * 2 + [list(yld.index[3:])] * 2
        assert [t.showlegend for t in fills] == [True, True, False, False]

    def test_follows_plotly_chart_conventions(self):
        layout = self._figure(self._frame([4.0, 4.5]), self._frame([5.0])).layout
        assert layout.title.x == 0.5 and layout.title.xanchor == "center"
        assert layout.legend.orientation == "h" and layout.legend.y < 0
        assert layout.yaxis.automargin is True
        assert layout.margin.b >= 60
        assert layout.height >= 400


# ──────────────────────────────────────────────────────────────────────────────
# Market Sentiment charts — shared rule-18 layout
# ──────────────────────────────────────────────────────────────────────────────

def _sentiment_chart_builders():
    idx = pd.date_range("2026-04-01", periods=30, freq="B")
    spy = pd.DataFrame({"Close": np.linspace(500.0, 520.0, 30)}, index=idx)
    series = pd.DataFrame({"value": np.linspace(2.0, 4.0, 30)}, index=idx)
    gdp = pd.DataFrame({"value": np.full(30, 5.0)}, index=idx)
    return {
        "us_inflation": lambda: create_us_inflation_chart(spy, series),
        "uk_inflation": lambda: create_uk_inflation_chart(spy, series),
        "us_liquidity": lambda: create_us_liquidity_chart(spy, series),
        "uk_liquidity": lambda: create_uk_liquidity_chart(spy, series),
        "us_credit": lambda: create_us_credit_chart(series),
        "uk_credit": lambda: create_uk_credit_chart(series),
        "yield_curve": lambda: create_yield_curve_chart(series),
        "us_yield_gdp": lambda: _yield_vs_gdp(series, gdp, "US"),
        "uk_yield_gdp": lambda: _yield_vs_gdp(series, gdp, "UK"),
    }


class TestSentimentChartLayoutConvention:

    @pytest.mark.parametrize("name", sorted(_sentiment_chart_builders()))
    def test_follows_rule_18_layout(self, name):
        captured = []
        with patch("plotly.graph_objects.Figure.to_html", autospec=True,
                   side_effect=lambda fig, **kw: captured.append(fig) or "<div></div>"):
            _sentiment_chart_builders()[name]()
        layout = captured[0].layout
        assert layout.title.x == 0.5 and layout.title.xanchor == "center"
        assert layout.legend.orientation == "h"
        assert layout.legend.yanchor == "top" and layout.legend.y == -0.15
        assert layout.legend.xanchor == "center" and layout.legend.x == 0.5
        assert layout.yaxis.automargin is True
        assert layout.margin.b >= 60
        assert layout.height == SENTIMENT_CHART_HEIGHT >= 400

    def test_secondary_axis_also_gets_automargin(self):
        captured = []
        with patch("plotly.graph_objects.Figure.to_html", autospec=True,
                   side_effect=lambda fig, **kw: captured.append(fig) or "<div></div>"):
            _sentiment_chart_builders()["us_inflation"]()
        assert captured[0].layout.yaxis2.automargin is True


# ──────────────────────────────────────────────────────────────────────────────
# create_intraday_chart smoke tests
# ──────────────────────────────────────────────────────────────────────────────

class TestCreateIntradayChart:

    def _df(self, n: int = 50) -> pd.DataFrame:
        idx = pd.date_range("2026-06-01 09:00", periods=n, freq="5min")
        closes = np.linspace(100.0, 102.0, n)
        return pd.DataFrame({
            "Open": closes * 0.999, "High": closes * 1.01,
            "Low": closes * 0.998, "Close": closes,
            "Volume": np.full(n, 10_000.0),
        }, index=idx)

    def test_returns_html_string(self):
        result = create_intraday_chart(self._df(), "AAPL")
        assert isinstance(result, str) and "<div" in result

    def test_ticker_in_output(self):
        assert "TSLA" in create_intraday_chart(self._df(), "TSLA")

    def test_support_lines_rendered(self):
        result = create_intraday_chart(self._df(), "AAPL", s1=99.0, s2=97.0)
        assert "S1 Support" in result and "S2 Support" in result

    def test_market_tz_conversion_does_not_crash(self):
        result = create_intraday_chart(self._df(), "AAPL", market_tz="Europe/London")
        assert isinstance(result, str) and "<div" in result

    def test_live_pattern_annotation_rendered(self):
        result = create_intraday_chart(
            self._df(), "AAPL",
            live_pattern_name="Doji", live_pattern_tooltip="Indecision candle.", live_pattern_score=1,
        )
        assert "Doji" in result


# ──────────────────────────────────────────────────────────────────────────────
# create_macro_chart smoke tests
# ──────────────────────────────────────────────────────────────────────────────

class TestCreateMacroChart:

    def _df(self, n: int = 30) -> pd.DataFrame:
        idx = pd.date_range("2026-01-01", periods=n, freq="B")
        closes = np.linspace(500.0, 520.0, n)
        return pd.DataFrame({
            "Open": closes * 0.99, "High": closes * 1.01,
            "Low": closes * 0.98, "Close": closes,
            "Volume": np.full(n, 1_000_000.0),
        }, index=idx)

    def test_returns_html_string(self):
        result = create_macro_chart(self._df(), None, "SPY")
        assert isinstance(result, str) and "<div" in result

    def test_ticker_in_title(self):
        assert "AAPL" in create_macro_chart(self._df(), None, "AAPL")

    def test_with_baseline_does_not_crash(self):
        df = self._df()
        result = create_macro_chart(df.copy(), df.copy(), "SPY")
        assert isinstance(result, str) and "<div" in result


# ──────────────────────────────────────────────────────────────────────────────
# create_pension_value_chart benchmark overlay
# ──────────────────────────────────────────────────────────────────────────────

class TestCreatePensionValueChart:

    def _value_df(self, n: int = 5) -> pd.DataFrame:
        idx = pd.date_range("2026-01-01", periods=n, freq="D")
        return pd.DataFrame({"total_value": np.linspace(1000.0, 1050.0, n)}, index=idx)

    def test_without_benchmarks_legend_hidden(self):
        result = create_pension_value_chart(self._value_df())
        assert isinstance(result, str) and "<div" in result
        assert '"showlegend": false' in result or '"showlegend":false' in result

    def test_with_benchmarks_legend_shown_and_lines_present(self):
        value_df = self._value_df()
        benchmarks = {"MSCI World Index": pd.Series(np.linspace(1000.0, 1080.0, len(value_df)), index=value_df.index)}
        result = create_pension_value_chart(value_df, benchmarks)
        assert isinstance(result, str)
        assert "MSCI World Index" in result


# ──────────────────────────────────────────────────────────────────────────────
# Macro series lines end once the series has stopped publishing
# ──────────────────────────────────────────────────────────────────────────────

_INDEX = pd.DataFrame({"Close": [500.0, 501.0]}, index=pd.DatetimeIndex(["2030-01-01", "2030-12-31"]))
_HISTORY_CHARTS = [
    ("us_cpi_inflation", lambda df: create_us_inflation_chart(_INDEX, df), "US CPI YoY %"),
    ("uk_cpi_inflation", lambda df: create_uk_inflation_chart(_INDEX, df), "UK CPI YoY %"),
    ("us_m2", lambda df: create_us_liquidity_chart(_INDEX, df), "US M2 Supply"),
    ("uk_m4", lambda df: create_uk_liquidity_chart(_INDEX, df), "UK M4 Supply"),
    ("us_high_yield_spread", create_us_credit_chart, "High Yield Spread"),
    ("uk_corporate_spread", create_uk_credit_chart, "UK IG Spread"),
    ("us_yield_curve", create_yield_curve_chart, "10Y-2Y Spread"),
]


def _history_line(column, build, name, published):
    """The chart's line for one stored row per month of 2030, published only in the months listed."""
    conn = get_connection()
    try:
        conn.execute("DELETE FROM macro_indicators")
        conn.execute("DELETE FROM macro_publication_dates")
        for month in range(1, 13):
            conn.execute(f"INSERT INTO macro_indicators (date, {column}) VALUES (?, ?)", (f"2030-{month:02d}-01", float(month)))
        conn.executemany("INSERT INTO macro_publication_dates (indicator, published_on) VALUES (?, ?)",
                         [(column, f"2030-{month:02d}-01") for month in published])
        conn.commit()
        series = macro_history(conn, column)
    finally:
        conn.close()
    fig = _captured(lambda: build(series.to_frame("value")))
    trace = next(i for i, t in enumerate(fig.data) if t.name == name)
    assert fig.data[trace].connectgaps is False
    return _values(fig, trace)


@pytest.mark.restore_tables("macro_indicators", "macro_publication_dates")
@pytest.mark.parametrize("column, build, name", _HISTORY_CHARTS, ids=[c[0] for c in _HISTORY_CHARTS])
class TestMacroLinesEndAtTheAgeLimit:
    @staticmethod
    def _known(column, published):
        """Months of 2030 whose first day is within the age limit of the latest publication."""
        limit = MACRO_MAX_AGE_DAYS[column]
        days = [pd.Timestamp(2030, m, 1) for m in range(1, 13)]
        return [(d - max(pd.Timestamp(2030, p, 1) for p in published if p <= d.month)).days <= limit for d in days]

    def _check(self, column, build, name, published):
        line = _history_line(column, build, name, published)
        expected = [float(m) if known else float("nan") for m, known in zip(range(1, 13), self._known(column, published))]
        assert line == pytest.approx(expected, nan_ok=True)
        return line

    def test_a_healthy_series_is_the_stored_values(self, column, build, name):
        assert self._check(column, build, name, range(1, 13)) == [float(m) for m in range(1, 13)]

    def test_a_stopped_series_ends_at_its_limit(self, column, build, name):
        assert np.isnan(self._check(column, build, name, [1, 2, 3])[-1])

    def test_an_outage_in_the_middle_is_a_gap(self, column, build, name):
        line = self._check(column, build, name, [1, 2, 9, 10, 11, 12])
        assert np.isnan(line[7]) and line[8:] == [9.0, 10.0, 11.0, 12.0]
