"""The notice that the price alerts are off: once after several scans without any current price, once when prices return."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pandas as pd
import pytest

from alerts import price_alert_status
from alerts.intraday_orchestrator import IntradayOrchestrator
from constants import PRICE_ALERT_BLIND_SCANS, PRICE_ALERT_MIN_TICKERS
from db.database import get_connection

pytestmark = pytest.mark.restore_tables("alert_state")


@pytest.fixture
def scan():
    conn = get_connection()
    conn.execute("DELETE FROM alert_state WHERE engine = ?", (price_alert_status.SOURCE,))
    conn.commit()
    with patch("alerts.price_alert_status.notify") as notify:
        def run(due, priced, alerts=("Crash Alert", "Position Target Reached")):
            notify.reset_mock()
            price_alert_status.record_scan(due, priced, list(alerts), conn)
            return [(c.args[1], c.args[2]) for c in notify.call_args_list]
        yield run
    conn.close()


def _row():
    conn = get_connection()
    try:
        row = conn.execute("SELECT * FROM alert_state WHERE engine = ?", (price_alert_status.SOURCE,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def test_one_notice_per_episode_and_one_when_prices_return(scan):
    for _ in range(PRICE_ALERT_BLIND_SCANS - 1):
        assert scan(8, 0) == []
    [(kind, text)] = scan(8, 0)
    assert kind == "Warning" and "any of the 8 tickers" in text and "Crash Alert, Position Target Reached" in text
    for _ in range(PRICE_ALERT_BLIND_SCANS * 2):
        assert scan(8, 0) == []
    [(kind, text)] = scan(8, 7)
    assert kind == "Info" and "7 of the 8" in text
    assert _row() is None and scan(8, 8) == []


def test_a_single_priced_scan_starts_the_count_again_without_a_notice(scan):
    for _ in range(PRICE_ALERT_BLIND_SCANS - 1):
        scan(8, 0)
    assert scan(8, 1) == [] and scan(8, 0) == []
    assert _row()["fire_count"] == 1


def test_scans_with_every_market_shut_or_every_alert_off_change_nothing(scan):
    scan(8, 0)
    before = _row()
    assert scan(0, 0) == [] and scan(8, 0, alerts=()) == []
    assert _row() == before


def test_one_or_two_thin_tickers_on_the_only_open_market_prove_nothing(scan):
    for _ in range(PRICE_ALERT_BLIND_SCANS * 2):
        assert scan(PRICE_ALERT_MIN_TICKERS - 1, 0) == []
    assert _row() is None
    for _ in range(PRICE_ALERT_BLIND_SCANS):
        last = scan(PRICE_ALERT_MIN_TICKERS, 0)
    assert len(last) == 1
    assert scan(1, 0) == [] and _row()["armed"] == 0
    assert scan(1, 1)[0][0] == "Info"


def test_a_new_day_does_not_repeat_the_notice_but_keeps_the_row_from_the_prune(scan):
    for _ in range(PRICE_ALERT_BLIND_SCANS):
        scan(8, 0)
    conn = get_connection()
    try:
        conn.execute("UPDATE alert_state SET state_date = '2020-01-01' WHERE engine = ?", (price_alert_status.SOURCE,))
        conn.commit()
    finally:
        conn.close()
    assert scan(8, 0) == []
    assert _row()["state_date"] == datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _bars(minutes_ago):
    end = pd.Timestamp(datetime.now(timezone.utc) - timedelta(minutes=minutes_ago))
    return pd.DataFrame({"Close": [1.0, 2.0]}, index=pd.DatetimeIndex([end - pd.Timedelta(minutes=5), end]))


@pytest.mark.parametrize("open_exchanges, frames, expected", [
    ({"LSE"}, {}, (1, 0)),
    ({"LSE", "NYSE"}, {"AAPL": _bars(5)}, (2, 1)),
    ({"LSE", "NYSE"}, {"AAPL": _bars(600), "VOD.L": pd.DataFrame({"Close": [None]}, index=[pd.Timestamp.now(tz="UTC")])}, (2, 0)),
    (set(), {}, (0, 0)),
], ids=["no answer", "one current", "only old bars", "markets shut"])
def test_a_scan_counts_the_tickers_of_open_markets_and_their_current_prices(open_exchanges, frames, expected):
    orchestrator = IntradayOrchestrator()
    metadata = {"AAPL": {"currency": "USD"}, "VOD.L": {"currency": "GBP"}}
    with patch("alerts.intraday_orchestrator.market_session_helpers.is_quote_settled", side_effect=lambda exchange: exchange in open_exchanges), \
         patch("alerts.intraday_orchestrator.price_alert_status.record_scan") as record:
        orchestrator._record_price_coverage(["AAPL", "VOD.L"], frames, metadata, True, None)
    assert record.call_args.args[:2] == expected
    assert "Position Target Reached" in record.call_args.args[2]


def test_an_empty_download_is_recorded_before_the_scan_gives_up():
    orchestrator = IntradayOrchestrator()
    orchestrator.config = {"SCHEDULING": {"INTRADAY_SCAN": {"START_TIME": "00:00", "END_TIME": "23:59"}, "CRASH_ALERTS": {"ENABLED": True}}}
    with patch.object(orchestrator, "get_portfolio_tickers", return_value=["AAPL"]), \
         patch("alerts.intraday_orchestrator.time_engine.get_user_tz", return_value=timezone.utc), \
         patch("alerts.intraday_orchestrator.get_all_holding_price_limits", return_value={}), \
         patch("alerts.intraday_orchestrator.market_session_helpers.is_quote_settled", return_value=True), \
         patch("alerts.intraday_orchestrator.yahoo_engine.get_intraday", return_value={}), \
         patch("alerts.intraday_orchestrator.price_alert_status.record_scan") as record:
        orchestrator.run()
    assert record.call_args.args[:3] == (1, 0, ["Crash Alert"])
