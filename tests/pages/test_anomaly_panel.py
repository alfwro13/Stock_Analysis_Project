"""The Stock Detail anomaly panel: the stored percentile chart and the radar of the latest stored day."""
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from db.database import get_connection
from pages.page_data_stock_panels import anomaly_panel

pytestmark = pytest.mark.restore_tables("quant_signals")


def _history(n=80):
    index = pd.date_range(end="2026-06-01", periods=n, freq="B")
    return pd.DataFrame({"Close": 100 + np.sin(np.arange(n)) * 3, "Volume": 1000.0 + np.arange(n)}, index=index)


def test_without_stored_scores_there_is_a_placeholder_and_no_radar():
    chart, radar = anomaly_panel("ZZPANEL", 0.98)
    assert "No anomaly data yet" in chart and radar is None


@pytest.mark.parametrize("history, has_radar", [(_history(), True), (_history(10), False), (None, False)],
                         ids=["full history", "too short for most measures", "no history"])
def test_stored_scores_draw_the_chart_and_the_radar_needs_known_measures(history, has_radar):
    conn = get_connection()
    try:
        conn.execute("INSERT INTO quant_signals (ticker, date, anomaly_score, close_price) VALUES ('ZZPANEL', '2026-06-01', 0.99, 101.0)")
        conn.commit()
    finally:
        conn.close()
    with patch("pages.page_data_stock_panels.load_or_fetch_daily_history", return_value=history) as load:
        chart, radar = anomaly_panel("ZZPANEL", 0.98)
    assert "Alert level (98%)" in chart
    assert (radar is not None) is has_radar
    assert load.call_args.kwargs["read_only"] is True


@pytest.mark.restore_tables("quant_signals", "stock_signals")
@pytest.mark.parametrize("quote_type", ["EQUITY", "ETF"])
@pytest.mark.parametrize("score, shown", [(0.985, '<span class="metric-neutral">98%</span>'), (0.42, '<span class="">42%</span>')])
def test_stock_detail_shows_the_score_as_a_percentage(client, quote_type, score, shown):
    conn = get_connection()
    try:
        conn.execute("INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency, quote_type) VALUES ('ZZPANELP', 10.0, 'USD', ?)", (quote_type,))
        conn.execute("INSERT OR REPLACE INTO quant_signals (ticker, date, anomaly_score, close_price) VALUES ('ZZPANELP', '2026-06-01', ?, 10.0)", (score,))
        conn.commit()
    finally:
        conn.close()
    response = client.get("/stock/ZZPANELP")
    assert response.status_code == 200
    assert shown in response.text
