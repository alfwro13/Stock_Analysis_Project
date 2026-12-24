"""VaR beside the newest signal row: every reader takes the latest one up to VAR_MAX_AGE_DAYS old, because a universe-only ticker gets one weekly and its newest row has none."""
from datetime import datetime, timedelta, timezone

import pytest

from ai_prompts import ai_engine
from alerts.intraday_orchestrator import IntradayOrchestrator
from constants import VAR_MAX_AGE_DAYS
from db.database import get_connection
from db.helpers import get_latest_var
from pages import page_data_stock

pytestmark = [pytest.mark.restore_tables("quant_signals", "stock_signals", "market_pulse_cache"), pytest.mark.usefixtures("offline_yahoo")]

TICKER = "TSTLATESTVAR"


def _day(age):
    return (datetime.now(timezone.utc).date() - timedelta(days=age)).isoformat()


def _seed(var_by_age, ticker=TICKER, with_signal=False):
    conn = get_connection()
    try:
        conn.execute("DELETE FROM quant_signals WHERE ticker = ?", (ticker,))
        for age, var in var_by_age.items():
            conn.execute("INSERT INTO quant_signals (ticker, date, close_price, rsi_14, var_95, cvar_95) VALUES (?, ?, ?, 50, ?, ?)",
                         (ticker, _day(age), 100.0 + age, var, var and var * 2))
        if with_signal:
            conn.execute("INSERT OR REPLACE INTO stock_signals (ticker, company_name, sector, quote_type, currency) VALUES (?, 'Var Co', 'Technology', 'EQUITY', 'USD')", (ticker,))
        conn.commit()
    finally:
        conn.close()


@pytest.mark.parametrize("stored, age", [
    ({0: None, 6: 0.0321, 10: 0.05}, 6),
    ({0: 0.0321, 6: 0.05}, 0),
    ({0: None, VAR_MAX_AGE_DAYS: 0.0321}, VAR_MAX_AGE_DAYS),
    ({0: None, VAR_MAX_AGE_DAYS + 1: 0.0321}, None),
    ({0: None}, None),
])
def test_the_latest_var_in_the_window_is_returned_with_its_own_date(stored, age):
    _seed(stored)
    expected = {} if age is None else {TICKER: {"var_95": 0.0321, "cvar_95": 0.0642, "date": _day(age)}}
    assert get_latest_var([TICKER, "TSTNOSUCHVAR"]) == expected
    assert get_latest_var([]) == {}


def test_stock_detail_without_a_signal_row_dates_the_var_by_its_own_row():
    _seed({0: None, 6: 0.0321})
    stock, _ = page_data_stock.load_stock_row(TICKER)
    assert stock["quant_date"] == _day(0)
    assert (stock["var_95"], stock["cvar_95"], stock["tail_risk_date"]) == (0.0321, 0.0642, _day(6))


def test_stock_detail_without_a_recent_var_has_none():
    _seed({0: None, VAR_MAX_AGE_DAYS + 1: 0.0321})
    stock, _ = page_data_stock.load_stock_row(TICKER)
    assert (stock["var_95"], stock["cvar_95"], stock["tail_risk_date"]) == (None, None, None)


def test_the_ai_prompt_and_the_alert_metadata_carry_it():
    _seed({0: None, 6: 0.0321}, with_signal=True)
    assert "3.21%" in ai_engine.AIPromptEngine().generate_prompt(TICKER, "Quantamental Deep-Dive")
    meta = IntradayOrchestrator().get_asset_metadata([TICKER])[TICKER]
    assert (meta["var_95"], meta["cvar_95"], meta["rsi_14"]) == (0.0321, 0.0642, 50)


def test_the_index_page_shows_it(client):
    _seed({0: None, 6: 0.0321}, ticker="^GSPC")
    text = client.get("/index/^GSPC").text
    assert "3.21%" in text and "6.42%" in text
