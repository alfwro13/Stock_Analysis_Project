"""Price alerts on stored backup prices, while Yahoo gives none for a market."""
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from alerts.intraday_orchestrator import IntradayOrchestrator, _ActionToday, holding_limit_fingerprint
from db.database import get_connection
from data_sources import lsedata
from markets import market_pulse_write as pulse
from markets.market_pulse_write import BackupPrice

pytestmark = [pytest.mark.restore_tables("alert_state", "market_pulse_cache", "data_provenance", "system_notifications"), pytest.mark.usefixtures("offline_yahoo")]
CONFIG = {"SCHEDULING": {"CRASH_ALERTS": {"ENABLED": True}, "MOONSHOT_ALERTS": {"ENABLED": True}},
          "NOTIFICATIONS": {"RISK_ORCHESTRATOR_ALERTS": {"ENABLED": True}, "ANOMALY_ALERTS": {"ENABLED": True}}}
LIMITS = {"ZZB": {7: {"low_limit": 95.0, "high_limit": None, "low_reset_on_reach": 1, "high_reset_on_reach": 1}}}


def _hist(last=100.0, n=60):
    return pd.DataFrame({"Close": [last] * n, "Volume": [1000] * n}, index=pd.bdate_range(end=pd.Timestamp("2026-12-30"), periods=n))


@pytest.fixture
def run():
    conn = get_connection()
    conn.execute("DELETE FROM alert_state WHERE ticker LIKE '%ZZB%'")
    conn.commit()

    def go(price=90.0, previous=100.0, bars=None, current=True, action=False, held=True, limits=LIMITS, meta=None, confirmed_at=None, store=None):
        orchestrator = IntradayOrchestrator()
        orchestrator.config = CONFIG
        sent = []
        unused = MagicMock()
        with patch("alerts.intraday_orchestrator.notify", side_effect=lambda source, kind, text, **k: sent.append((kind, text, k["nextcloud_text"]))), \
             patch("alerts.intraday_orchestrator.time.sleep"), \
             patch("alerts.intraday_orchestrator.upsert_live_price") as upsert, \
             patch("alerts.intraday_orchestrator.store_stream_prices", store or unused), \
             patch("alerts.intraday_orchestrator.write_parquet_atomic") as parquet, \
             patch("alerts.intraday_orchestrator.clear_reached_holding_price_limit") as clear, \
             patch("alerts.crash_engine.yahoo_engine.get_news") as news, \
             patch.object(orchestrator, "_daily_bars", return_value=_hist() if bars is None else bars), \
             patch.object(orchestrator, "_reaches_last_session", return_value=current), \
             patch.object(orchestrator, "_corporate_action_explains", return_value=action):
            orchestrator._evaluate_on_backup({"ZZB": BackupPrice(price, previous, "finviz", confirmed_at)}, {"ZZB"} if held else set(),
                                             {"ZZB": meta or {"currency": "USD"}}, limits, {7: "ISA"}, conn)
        for never in (upsert, parquet, clear, news, unused):
            never.assert_not_called()
        return sent
    yield go
    conn.close()


def test_a_reached_target_alerts_once_and_stays_set(run):
    sent = run()
    [target] = [text for kind, text, _ in sent if kind == "HoldingLimit"]
    assert "reached" in target and "backup price from Finviz" in target and "cleared" not in target
    assert [kind for kind, *_ in run() if kind == "HoldingLimit"] == []


def test_the_next_yahoo_price_clears_a_target_that_is_still_reached(run):
    run()
    conn = get_connection()
    found = []
    try:
        IntradayOrchestrator()._check_holding_limits("ZZB", 90.0, "USD", LIMITS, {7: "ISA"}, conn, found)
        row = conn.execute("SELECT fingerprint FROM alert_state WHERE ticker = '7:ZZB:low'").fetchone()
    finally:
        conn.close()
    assert row["fingerprint"] == holding_limit_fingerprint(95.0)
    assert found[0][9] == "reached_earlier" and found[0][10] is None


def test_a_fall_sends_the_crash_alert_without_yahoo_context(run):
    crash = [(text, talk) for kind, text, talk in run(limits={}) if kind == "Crash"]
    assert len(crash) == 1 and all("backup price from Finviz" in t for t in crash[0]) and "Crash Analysis" not in crash[0][0]


@pytest.mark.parametrize("kwargs", [{"current": False}, {"held": False}], ids=["old daily bars", "watched only"])
def test_only_targets_are_judged_without_the_last_close_or_a_holding(run, kwargs):
    assert {kind for kind, *_ in run(meta={"currency": "USD", "atr_stop_loss": 99.0}, **kwargs)} == {"HoldingLimit"}


def test_an_atr_stop_breach_is_sent(run):
    assert "AtrStopBreach" in {kind for kind, *_ in run(limits={}, meta={"currency": "USD", "atr_stop_loss": 99.0})}


@pytest.mark.parametrize("kwargs", [{"price": 25.0, "previous": 25.5}, {"price": 25.0, "action": True}], ids=["the source restated its close", "a source reports it"])
def test_a_split_sends_nothing(run, kwargs):
    assert run(**kwargs) == []


@pytest.mark.parametrize("kwargs", [{"action": None}, {"current": False, "action": False}], ids=["nobody answered", "an earlier day of the outage"])
def test_a_large_move_nobody_can_explain_says_so(run, kwargs):
    assert all("share split could explain" in text for _, text, _ in run(price=80.0, **kwargs))


@pytest.mark.parametrize("kwargs, kept", [({}, True), ({"action": None}, False), ({"current": False}, False), ({"action": True}, False)],
                         ids=["no split today", "nobody answered", "an earlier day of the outage", "a split"])
def test_a_confirmed_large_move_is_stored_only_when_a_split_is_ruled_out(run, kwargs, kept):
    store = MagicMock()
    sent = run(price=40.0, confirmed_at=1000.0, store=store, **kwargs)
    assert bool(sent) == (kwargs.get("action") is not True), "the alert goes out either way, unless a split explains the move"
    assert store.call_args_list == ([(({"ZZB": (40.0, 1000.0)},), {"confirmed": True})] if kept else [])


@pytest.mark.parametrize("today, previous, kept", [(_ActionToday(False, 0.0), 100.0, True), (_ActionToday(True, 0.0), 100.0, False), (None, 100.0, False),
                                                   (_ActionToday(False, 0.0), 200.0, False)],
                         ids=["no split today", "a split today", "nobody answered", "bars restated, stored price not"])
def test_a_confirmed_price_near_the_last_close_still_needs_the_split_check(run, today, previous, kept):
    store = MagicMock()
    with patch.object(IntradayOrchestrator, "_corporate_action_today", return_value=today):
        run(price=95.0, previous=previous, confirmed_at=1000.0, store=store)
    assert store.called is kept


def test_a_failed_store_does_not_cost_the_alert(run):
    assert run(price=40.0, confirmed_at=1000.0, store=MagicMock(side_effect=OSError))


@pytest.mark.parametrize("source, judged", [(lsedata.SOURCE, True), ("finviz", False)])
def test_a_confirmed_fall_replaces_only_the_streams_own_stored_price(monkeypatch, source, judged):
    """The stored price is from before the fall: the scan must judge the confirmed one."""
    from alerts import intraday_orchestrator as module
    orchestrator = IntradayOrchestrator()
    orchestrator.config = CONFIG
    stream = MagicMock()
    stream.confirmed_moves.return_value = {"ZZB.L": (40.0, 1000.0)}
    monkeypatch.setattr(module, "STREAM", stream)
    monkeypatch.setattr(module, "hold_back", lambda tickers: None)
    monkeypatch.setattr(module, "backup_prices", lambda tickers: {"ZZB.L": BackupPrice(100.0, 99.0, source)})
    monkeypatch.setattr(module.market_session_helpers, "is_quote_settled", lambda exchange: True)
    monkeypatch.setattr(module.price_alert_status, "record_scan", lambda coverage, alerts, conn, find_backup: [find_backup(exchange) for exchange in coverage])
    found = orchestrator._record_price_coverage(["ZZB.L"], set(), {}, {"ZZB.L": {"currency": "GBp"}}, True, None)
    assert found == {"ZZB.L": BackupPrice(40.0, 99.0, lsedata.SOURCE, 1000.0) if judged else BackupPrice(100.0, 99.0, source)}


class TestBackupPrices:
    def _rows(self, rows):
        conn = get_connection()
        try:
            for ticker, price, change, fetched, quoted, source in rows:
                conn.execute("INSERT OR REPLACE INTO market_pulse_cache (ticker, name, price, change_pts, last_updated, regular_quote_time) VALUES (?, ?, ?, ?, ?, ?)", (ticker, ticker, price, change, fetched, quoted))
                if source != "yahoo":
                    pulse._record_quote_source(conn, ticker, source, price, ("price",), fetched)
            conn.commit()
        finally:
            conn.close()

    def test_only_recent_prices_of_another_source_count(self):
        now = datetime.now(timezone.utc).timestamp()
        self._rows([("ZZA", 10.0, 1.0, now, None, "finviz"), ("ZZB", 10.0, None, now, now - 60, "lsedata"), ("ZZC", 10.0, 1.0, now, now, "yahoo"),
                    ("ZZD", 10.0, 1.0, now - 7200, None, "finviz"), ("ZZE", 10.0, 1.0, now, now - 7200, "lsedata")])
        with patch.object(pulse.router, "background_tickers", return_value=[]):
            found = pulse.backup_prices(["ZZA", "ZZB", "ZZC", "ZZD", "ZZE"])
        assert found == {"ZZA": BackupPrice(10.0, 9.0, "finviz"), "ZZB": BackupPrice(10.0, None, "lsedata")}

    def test_it_asks_the_background_source_at_most_once_per_interval(self, monkeypatch):
        monkeypatch.setattr(pulse, "_fallback_round_at", None)
        monkeypatch.setattr(pulse, "_fallback_waiting", set())
        with patch.object(pulse.router, "background_tickers", return_value=["ZZA"]), patch.object(pulse, "await_cache_refresh") as ask:
            pulse.backup_prices(["ZZA"])
            assert ask.call_count == 1 and pulse._fallback_waiting == {"ZZA"}
            monkeypatch.setattr(pulse, "_fallback_round_at", pulse.time.monotonic())
            pulse._fallback_waiting.clear()
            pulse.backup_prices(["ZZA"])
            assert ask.call_count == 1 and pulse._fallback_waiting == {"ZZA"}, "the next round has to ask for it"


def test_the_daily_bars_must_hold_the_last_session(tmp_path, monkeypatch):
    monkeypatch.setattr("alerts.intraday_orchestrator.HISTORICAL_DIR", tmp_path)
    last = datetime(2026, 12, 30, 21, 0, tzinfo=timezone.utc)
    monkeypatch.setattr("alerts.intraday_orchestrator.time_engine.last_settled_session_close_utc", lambda exchange: last)
    monkeypatch.setattr("alerts.intraday_orchestrator.time_engine.exchange_local_date", lambda exchange: datetime(2026, 12, 31).date())
    orchestrator = IntradayOrchestrator()
    assert orchestrator._daily_bars("ZZB", "NYSE") is None and not orchestrator._reaches_last_session(None, "NYSE")
    _hist().to_parquet(tmp_path / "ZZB.parquet")
    assert orchestrator._reaches_last_session(orchestrator._daily_bars("ZZB", "NYSE"), "NYSE")
    _hist().iloc[:-1].to_parquet(tmp_path / "ZZB.parquet")
    assert not orchestrator._reaches_last_session(orchestrator._daily_bars("ZZB", "NYSE"), "NYSE")
    forming = pd.concat([_hist(), pd.DataFrame({"Close": [88.0], "Volume": [10]}, index=[pd.Timestamp("2026-12-31")])])
    forming.to_parquet(tmp_path / "ZZB.parquet")
    assert orchestrator._daily_bars("ZZB", "NYSE")["Close"].iloc[-1] == 100.0, "today's forming bar is no close"


@pytest.mark.parametrize("armed, days_ago, kept", [(0, 0, True), (1, 0, False), (0, 8, False)])
def test_alert_rows_of_a_market_without_prices_are_not_pruned(armed, days_ago, kept):
    conn = get_connection()
    try:
        conn.execute("DELETE FROM alert_state WHERE engine = 'price_alerts_off' OR ticker = 'ZZOLD'")
        conn.execute("INSERT INTO alert_state (engine, ticker, state_date) VALUES ('Crash', 'ZZOLD', date('now', '-20 days'))")
        conn.execute("INSERT INTO alert_state (engine, ticker, armed, state_date) VALUES ('price_alerts_off', 'NYSE', ?, date('now', ?))", (armed, f"-{days_ago} days"))
        IntradayOrchestrator()._prune_alert_state(conn)
        assert (conn.execute("SELECT 1 FROM alert_state WHERE ticker = 'ZZOLD'").fetchone() is not None) == kept
    finally:
        conn.close()
