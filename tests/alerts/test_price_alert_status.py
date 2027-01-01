"""The notices about price alerts without Yahoo prices: once per market and state after several scans, once when prices return."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pandas as pd
import pytest

from alerts import price_alert_status
from alerts.intraday_orchestrator import IntradayOrchestrator
from alerts.price_alert_status import BackupUse, Coverage
from constants import PRICE_ALERT_BLIND_SCANS, PRICE_ALERT_MIN_TICKERS
from db.database import get_connection
from markets.market_pulse_write import BackupPrice

pytestmark = pytest.mark.restore_tables("alert_state")
USE = BackupUse(6, ["Finviz"], ["Position Target Reached"], ["Anomaly Alert"])


@pytest.fixture
def scan():
    conn = get_connection()
    conn.execute("DELETE FROM alert_state WHERE engine = ?", (price_alert_status.SOURCE,))
    conn.commit()
    with patch("alerts.price_alert_status.notify") as notify:
        def run(alerts=("Crash Alert", "Position Target Reached"), backup=None, **coverage):
            notify.reset_mock()
            run.asked = []
            price_alert_status.record_scan({k: Coverage(*v) for k, v in coverage.items()}, list(alerts), conn, lambda ex: run.asked.append(ex) or backup)
            return [(c.args[1], c.args[2]) for c in notify.call_args_list]
        yield run
    conn.close()


def _row(exchange="NYSE"):
    conn = get_connection()
    try:
        row = conn.execute("SELECT * FROM alert_state WHERE engine = ? AND ticker = ?", (price_alert_status.SOURCE, exchange)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _blind(scan, times=PRICE_ALERT_BLIND_SCANS, **kwargs):
    for _ in range(times):
        last = scan(**kwargs)
    return last


def test_one_notice_per_episode_and_one_when_prices_return(scan):
    for _ in range(PRICE_ALERT_BLIND_SCANS - 1):
        assert scan(NYSE=(8, 0)) == [] and scan.asked == []
    [(kind, text)] = scan(NYSE=(8, 0))
    assert kind == "Warning" and "off for US tickers" in text and "any of the 8 tickers" in text and "Crash Alert, Position Target Reached" in text
    for _ in range(PRICE_ALERT_BLIND_SCANS * 2):
        assert scan(NYSE=(8, 0)) == [] and scan.asked == ["NYSE"]
    [(kind, text)] = scan(NYSE=(8, 7))
    assert kind == "Info" and "7 of the 8" in text
    assert _row() is None and scan(NYSE=(8, 8)) == []


def test_new_york_opening_does_not_call_london_back_on(scan):
    [(_, text)] = _blind(scan, LSE=(5, 0))
    assert "London" in text
    assert scan(LSE=(5, 0), NYSE=(8, 8)) == [] and _row("LSE")["armed"] == 0
    assert scan(LSE=(0, 0), NYSE=(8, 8)) == [] and _row("LSE")["armed"] == 0


def test_backup_prices_are_told_with_what_works_and_what_does_not(scan):
    [(kind, text)] = _blind(scan, NYSE=(8, 0), backup=USE)
    assert kind == "Warning" and "backup prices from Finviz" in text and "6 of the 8" in text
    assert "Working: Position Target Reached." in text and "Off until then: Anomaly Alert." in text


def test_a_change_between_backup_and_off_is_told_only_when_it_lasts(scan):
    _blind(scan, NYSE=(8, 0), backup=USE)
    assert scan(NYSE=(8, 0)) == [] and scan(NYSE=(8, 0), backup=USE) == []
    [(_, text)] = _blind(scan, NYSE=(8, 0))
    assert "are off" in text
    assert scan(NYSE=(8, 0)) == []


def test_a_single_priced_scan_starts_the_count_again_without_a_notice(scan):
    _blind(scan, PRICE_ALERT_BLIND_SCANS - 1, NYSE=(8, 0))
    assert scan(NYSE=(8, 1)) == [] and scan(NYSE=(8, 0)) == []
    assert _row()["fire_count"] == 1


def test_scans_with_every_market_shut_or_every_alert_off_change_nothing(scan):
    scan(NYSE=(8, 0))
    before = _row()
    assert scan() == [] and scan(NYSE=(0, 0)) == [] and scan(NYSE=(8, 0), alerts=()) == []
    assert _row() == before


def test_a_few_thin_tickers_count_only_when_no_open_market_has_a_price(scan):
    few = PRICE_ALERT_MIN_TICKERS - 1
    _blind(scan, LSE=(few, 0))
    assert _row("LSE") is None
    _blind(scan, LSE=(few, 0), NYSE=(8, 8))
    assert _row("LSE") is None
    assert len(_blind(scan, LSE=(few, 0), NYSE=(8, 0))) == 2


def test_a_new_day_does_not_repeat_the_notice_but_keeps_the_row_from_the_prune(scan):
    _blind(scan, NYSE=(8, 0))
    conn = get_connection()
    try:
        conn.execute("UPDATE alert_state SET state_date = '2020-01-01' WHERE engine = ?", (price_alert_status.SOURCE,))
        conn.commit()
    finally:
        conn.close()
    assert scan(NYSE=(8, 0)) == []
    assert _row()["state_date"] == datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _bars(minutes_ago):
    end = pd.Timestamp(datetime.now(timezone.utc) - timedelta(minutes=minutes_ago))
    return pd.DataFrame({"Close": [1.0, 2.0]}, index=pd.DatetimeIndex([end - pd.Timedelta(minutes=5), end]))


@pytest.mark.parametrize("open_exchanges, frames, expected", [
    ({"LSE"}, {}, {"LSE": (1, 0)}),
    ({"LSE", "NYSE"}, {"AAPL": _bars(5)}, {"NYSE": (1, 1), "LSE": (1, 0)}),
    ({"LSE", "NYSE"}, {"AAPL": _bars(600), "VOD.L": pd.DataFrame({"Close": [None]}, index=[pd.Timestamp.now(tz="UTC")])}, {"NYSE": (1, 0), "LSE": (1, 0)}),
    (set(), {}, {}),
], ids=["no answer", "one current", "only old bars", "markets shut"])
def test_a_scan_counts_the_tickers_of_open_markets_and_their_current_prices(open_exchanges, frames, expected):
    orchestrator = IntradayOrchestrator()
    metadata = {"AAPL": {"currency": "USD"}, "VOD.L": {"currency": "GBP"}}
    with patch("alerts.intraday_orchestrator.market_session_helpers.is_quote_settled", side_effect=lambda exchange: exchange in open_exchanges), \
         patch("alerts.intraday_orchestrator.price_alert_status.record_scan") as record:
        orchestrator._record_price_coverage(["AAPL", "VOD.L"], {"AAPL"}, frames, metadata, True, None)
    assert record.call_args.args[0] == expected
    assert "Position Target Reached" in record.call_args.args[1]


def test_an_empty_download_still_reaches_the_backup_prices():
    orchestrator = IntradayOrchestrator()
    orchestrator.config = {"SCHEDULING": {"INTRADAY_SCAN": {"START_TIME": "00:00", "END_TIME": "23:59"}, "CRASH_ALERTS": {"ENABLED": True}}}
    backup = {"AAPL": BackupPrice(90.0, 100.0, "finviz")}
    with patch.object(orchestrator, "get_portfolio_tickers", return_value=["AAPL"]), \
         patch.object(orchestrator, "_evaluate_on_backup") as evaluate, \
         patch("alerts.intraday_orchestrator.hold_back"), \
         patch("alerts.intraday_orchestrator.STREAM.await_first_prices"), \
         patch("alerts.intraday_orchestrator.backup_prices", return_value=backup), \
         patch.object(orchestrator, "_reaches_last_session", return_value=True), \
         patch("alerts.intraday_orchestrator.time_engine.get_user_tz", return_value=timezone.utc), \
         patch("alerts.intraday_orchestrator.get_all_holding_price_limits", return_value={}), \
         patch("alerts.intraday_orchestrator.market_session_helpers.is_quote_settled", return_value=True), \
         patch("alerts.intraday_orchestrator.yahoo_engine.get_intraday", return_value={}), \
         patch("alerts.intraday_orchestrator.price_alert_status.record_scan", side_effect=lambda c, a, conn, find: find("NYSE")) as record:
        orchestrator.run()
    assert record.call_args.args[:2] == ({"NYSE": (1, 0)}, ["Crash Alert"])
    assert evaluate.call_args.args[0] == backup
