"""One alert when Yahoo leaves a finished session out of a whole market's answers."""
from datetime import timedelta
from unittest.mock import patch

import pandas as pd
import pytest

import time_engine
from data_sources import session_loss
from data_sources.yahoo_engine import REPAIRED_DAYS_ATTR
from db.database import get_connection

pytestmark = pytest.mark.restore_tables("alert_state")


@pytest.fixture(autouse=True)
def small_market(tmp_path):
    with patch.object(session_loss, "SESSION_LOSS_MIN_TICKERS", 5), patch("daily_history_writer.HISTORICAL_DIR", tmp_path), \
         patch.object(session_loss, "notify") as notify:
        yield notify


def _sessions(exchange="NYSE"):
    today = session_loss.SessionTally()._today
    return time_engine.exchange_sessions(exchange, today - timedelta(days=30), today)[-8:]


def _answer(days, repaired=()):
    frame = pd.DataFrame({"Close": 10.0}, index=pd.DatetimeIndex(pd.to_datetime(days)))
    if repaired:
        frame.attrs[REPAIRED_DAYS_ATTR] = tuple(day.isoformat() for day in repaired)
    return frame


def _run(lacking, total=10, suffix="", repaired=False, position=4):
    days = _sessions("LSE" if suffix else "NYSE")
    gone = days[position]
    tally = session_loss.SessionTally()
    for i in range(total):
        short = _answer(days, (gone,)) if repaired else _answer([d for d in days if d != gone])
        tally.add(f"ZZ{i}{suffix}", short if i < lacking else _answer(days))
    tally.report()
    return gone


def test_a_session_lost_for_a_large_share_alerts_once_and_says_what_the_app_still_has(small_market, tmp_path):
    days = _sessions()
    _answer(days).to_parquet(tmp_path / "ZZ0.parquet")
    gone = _run(3)
    small_market.assert_called_once()
    text = small_market.call_args.args[2]
    assert f"NYSE {gone.isoformat()}: left out for 3 of 10 stocks (30%); 1 still have a price for that day in the app, 2 have none." in text
    _run(3)
    small_market.assert_called_once()


def test_an_open_loss_outlives_the_weekly_alert_state_prune_and_an_expired_one_is_deleted(small_market):
    gone = _run(3)
    conn = get_connection()
    try:
        conn.execute("UPDATE alert_state SET state_date = '2020-01-01' WHERE engine = ?", (session_loss.ALERT_ENGINE,))
        conn.execute("INSERT INTO alert_state (engine, ticker, state_date) VALUES (?, 'LSE:2020-01-02', '2020-01-02')", (session_loss.ALERT_ENGINE,))
        conn.commit()
        _run(0)
        rows = {r["ticker"]: r["state_date"] for r in conn.execute("SELECT ticker, state_date FROM alert_state WHERE engine = ?", (session_loss.ALERT_ENGINE,))}
    finally:
        conn.close()
    assert list(rows) == [f"NYSE:{gone.isoformat()}"] and rows[f"NYSE:{gone.isoformat()}"] > "2020-01-01"
    small_market.assert_called_once()


@pytest.mark.parametrize("lacking, total", [(1, 10), (4, 4)])
def test_a_small_share_or_a_small_market_stays_quiet(small_market, lacking, total):
    _run(lacking, total)
    small_market.assert_not_called()


def test_the_newest_session_is_not_judged_yet(small_market):
    _run(10, position=-1)
    small_market.assert_not_called()


def test_a_session_yfinance_rebuilt_counts_as_left_out(small_market):
    _run(3, suffix=".L", repaired=True)
    assert "LSE " in small_market.call_args.args[2]


def test_a_ticker_asked_twice_counts_once():
    days = _sessions()
    tally = session_loss.SessionTally()
    tally.add("ZZ0", _answer(days))
    tally.add("ZZ0", _answer(days))
    assert {len(tickers) for tickers in tally._asked.values()} == {1}
