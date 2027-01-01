"""
Covers:
  run_analyst_alert()          — toggles, one digest, alerted action kinds, DAYS_BACK, digest cap
  presence ledger (Rule 19)    — one alert per action, no re-fire on later runs or day rollover
  run_analyst_alert_job()      — the scheduler runner and its JOB_GRAPH entry
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pandas as pd
import pytest

from alerts.analyst_engine import ENGINE, action_key, run_analyst_alert
from constants import ANALYST_ALERT_DIGEST_MAX_LINES
from db import data_source_stores as stores
from db import data_sources as store
from db.database import get_connection
from scheduling.scheduler_manifest import CONFIG_KEY_TO_JOB, JOB_GRAPH

pytestmark = [
    pytest.mark.restore_tables("analyst_actions", "alert_state", "fundamentals_snapshots", "stock_signals", "system_notifications",
                               "scheduler_run_history", "data_source_call_log", "data_source_call_stats"),
    pytest.mark.usefixtures("offline_yahoo"),
]

YAHOO_FETCH = "data_sources.yahoo_engine.yahoo_engine.get_upgrades_downgrades"
NOW = datetime.now(timezone.utc)


def _day(days_ago):
    return (NOW - timedelta(days=days_ago)).date().isoformat()


def _frame(*records):
    """A yfinance upgrades_downgrades frame; each record overrides the defaults (`date` sets the GradeDate index)."""
    base = {"Firm": "Big Bank", "ToGrade": "Buy", "FromGrade": "Hold", "Action": "up", "priceTargetAction": "Raises",
            "currentPriceTarget": 170.0, "priorPriceTarget": 150.0}
    merged = [{**base, **r} for r in records]
    return pd.DataFrame(merged, index=pd.DatetimeIndex([pd.Timestamp(m.pop("date", _day(1))) for m in merged], name="GradeDate"))


def _cfg(days_back=7, portfolio=True, watchlist=False):
    return {"NOTIFICATIONS": {"ANALYST_ACTIONS": {"ENABLED_PORTFOLIO": portfolio, "ENABLED_WATCHLIST": watchlist, "DAYS_BACK": days_back}}}


def _holdings(*tickers):
    return patch("accounts.accounts_engine.get_combined_holdings", return_value={t: {"ticker": t} for t in tickers})


def _run(cfg=None, tickers=("AAPL",), frame=None):
    """One run_analyst_alert() with Yahoo answering `frame`; returns (ok, message, captured notify calls)."""
    sent = []
    with patch("alerts.analyst_engine.load_config", return_value=cfg or _cfg()), _holdings(*tickers), \
         patch("data_sources.finviz.limits", return_value={"enabled": False}), \
         patch("alerts.analyst_engine.notify", side_effect=lambda kind, typ, msg, *a, **k: sent.append((kind, typ, msg))), \
         patch(YAHOO_FETCH, return_value=frame):
        ok, msg = run_analyst_alert()
    return ok, msg, sent


def _seed_signal(ticker, name, currency="USD"):
    conn = get_connection()
    try:
        conn.execute("INSERT OR REPLACE INTO stock_signals (ticker, company_name, currency, current_price) VALUES (?, ?, ?, 10.0)", (ticker, name, currency))
        conn.commit()
    finally:
        conn.close()


def _ledger():
    conn = get_connection()
    try:
        return {r["ticker"]: dict(r) for r in conn.execute("SELECT * FROM alert_state WHERE engine = ?", (ENGINE,)).fetchall()}
    finally:
        conn.close()


class TestGuards:

    def test_both_toggles_disabled_returns_skipped(self):
        with patch("alerts.analyst_engine.recent_actions") as recent:
            ok, msg, sent = _run(_cfg(portfolio=False, watchlist=False))
        assert ok is True and "skipped" in msg.lower() and sent == []
        recent.assert_not_called()

    def test_no_valid_tickers_returns_early(self):
        ok, msg, sent = _run(tickers=("GBP=X", "^GSPC"))
        assert ok is True and "no valid" in msg.lower() and sent == []

    def test_watchlist_tickers_are_read_when_enabled(self):
        with patch("alerts.analyst_engine.load_config", return_value=_cfg(portfolio=False, watchlist=True)), \
             patch("db.database.get_watchlist_tickers", return_value=["AAPL"]) as wl, \
             patch("alerts.analyst_engine.recent_actions", return_value=None):
            run_analyst_alert()
        wl.assert_called_once()

    def test_fatal_config_error_returns_false(self):
        with patch("alerts.analyst_engine.load_config", side_effect=RuntimeError("config missing")):
            ok, msg = run_analyst_alert()
        assert ok is False and "crash" in msg.lower()


class TestDigest:

    def test_several_new_actions_send_one_digest(self):
        _seed_signal("AAPL", "Apple Inc.")
        _seed_signal("MSFT", "Microsoft")
        ok, msg, sent = _run(tickers=("AAPL", "MSFT"), frame=_frame({"Firm": "A"}, {"Firm": "B", "Action": "down", "ToGrade": "Sell"}))
        assert ok is True and "4 new" in msg
        assert len(sent) == 1
        kind, alert_type, text = sent[0]
        assert (kind, alert_type) == ("analyst_action_alert", "AnalystAction")
        assert "(4)" in text and "AAPL (Apple Inc.)" in text and "MSFT (Microsoft)" in text
        assert "Upgrade by A, Hold → Buy, target $150.00 → $170.00" in text
        assert "Downgrade by B, Hold → Sell" in text
        assert len(_ledger()) == 4

    @pytest.mark.parametrize("action", ["init", "reit", "main", "resumed"])
    def test_initiated_reiterated_and_resumed_never_alert(self, action):
        ok, msg, sent = _run(frame=_frame({"Action": action}))
        assert ok is True and sent == [] and "0 new" in msg
        assert _ledger() == {}

    def test_a_resumed_action_stored_by_another_source_never_alerts(self):
        stores.save_analyst_actions("AAPL", "yahoo", store.utc_stamp(NOW), [(_day(1), "Big Bank", "Resumed", None, "Buy", None, None)])
        stores.save_analyst_actions("AAPL", "yahoo", store.utc_stamp(NOW), [(_day(1), "Other", "Initiated", None, "Buy", None, None)])
        ok, msg, sent = _run(frame=pd.DataFrame())
        assert sent == [] and _ledger() == {}

    def test_days_back_filters_old_actions(self):
        ok, msg, sent = _run(_cfg(days_back=7), frame=_frame({"Firm": "Recent", "date": _day(2)}, {"Firm": "Old", "date": _day(20)}))
        assert len(sent) == 1
        assert "Recent" in sent[0][2] and "Old" not in sent[0][2]
        assert list(_ledger()) == [action_key("AAPL", {"action_date": _day(2), "firm": "Recent", "action": "Upgrade"})]

    def test_uk_ticker_digest_shows_no_us_dollar_target(self):
        _seed_signal("BP.L", "BP plc", "GBp")
        ok, msg, sent = _run(tickers=("BP.L",), frame=_frame({}))
        assert len(sent) == 1 and "BP.L (BP plc)" in sent[0][2] and "target —" in sent[0][2]

    def test_digest_is_capped_with_and_n_more(self):
        extra = 5
        records = [{"Firm": f"Firm {i:03d}"} for i in range(ANALYST_ALERT_DIGEST_MAX_LINES + extra)]
        ok, msg, sent = _run(frame=_frame(*records))
        text = sent[0][2]
        assert f"({ANALYST_ALERT_DIGEST_MAX_LINES + extra})" in text
        assert text.count("\n- ") == ANALYST_ALERT_DIGEST_MAX_LINES + 1
        assert text.rstrip().endswith(f"- and {extra} more")
        assert len(_ledger()) == ANALYST_ALERT_DIGEST_MAX_LINES + extra

    def test_yahoo_failure_for_one_ticker_does_not_stop_the_others(self):
        sent = []
        frames = {"AAPL": None, "MSFT": _frame({})}
        with patch("alerts.analyst_engine.load_config", return_value=_cfg()), _holdings("AAPL", "MSFT"), \
             patch("data_sources.finviz.limits", return_value={"enabled": False}), \
             patch("alerts.analyst_engine.notify", side_effect=lambda *a, **k: sent.append(a)), \
             patch(YAHOO_FETCH, side_effect=lambda t, **k: frames[t]):
            ok, msg = run_analyst_alert()
        assert ok is True and len(sent) == 1 and "MSFT" in sent[0][2]

    def test_us_ticker_with_a_current_finviz_page_reads_finviz_rows_without_yahoo(self):
        conn = get_connection()
        try:
            stamp = store.utc_stamp(NOW)
            conn.execute("INSERT OR REPLACE INTO fundamentals_snapshots (ticker, source, as_of_date, payload_json, payload_hash, fetched_at, last_seen_at, events_seen_at) "
                         "VALUES ('AAPL', 'finviz', ?, '{}', 'h', ?, ?, ?)", (_day(0), stamp, stamp, stamp))
            conn.commit()
        finally:
            conn.close()
        stores.save_analyst_actions("AAPL", "finviz", store.utc_stamp(NOW), [(_day(1), "Finviz Bank", "Downgrade", "Buy", "Hold", 200.0, 180.0)])
        sent = []
        with patch("alerts.analyst_engine.load_config", return_value=_cfg()), _holdings("AAPL"), \
             patch("data_sources.finviz.limits", return_value={"enabled": True}), \
             patch("alerts.analyst_engine.notify", side_effect=lambda *a, **k: sent.append(a)), \
             patch(YAHOO_FETCH) as yahoo:
            run_analyst_alert()
        yahoo.assert_not_called()
        assert len(sent) == 1 and "Downgrade by Finviz Bank, Buy → Hold, target 200.00 → 180.00" in sent[0][2]


class TestPresenceLedger:

    def test_second_run_sends_nothing_and_refreshes_state_date(self):
        frame = _frame({})
        _, _, first = _run(frame=frame)
        assert len(first) == 1
        [key] = _ledger()
        conn = get_connection()
        try:
            conn.execute("UPDATE alert_state SET state_date = ? WHERE engine = ?", (_day(1), ENGINE))
            conn.commit()
        finally:
            conn.close()
        ok, msg, second = _run(frame=frame)
        assert ok is True and second == [] and "0 new" in msg
        assert _ledger()[key]["state_date"] == NOW.date().isoformat()

    def test_day_rollover_alone_does_not_refire(self):
        frame = _frame({})
        _run(frame=frame)
        with patch("alerts.analyst_engine.store.utc_stamp", return_value=(NOW + timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")):
            ok, msg, sent = _run(frame=frame)
        assert sent == []
        assert len(_ledger()) == 1

    def test_failed_fetch_refreshes_state_date_of_the_tickers_ledger_rows(self):
        _run(frame=_frame({}))
        [key] = _ledger()
        conn = get_connection()
        try:
            conn.execute("UPDATE alert_state SET state_date = '2000-01-01' WHERE engine = ?", (ENGINE,))
            conn.commit()
        finally:
            conn.close()
        ok, msg, sent = _run(frame=None)
        assert sent == []
        assert _ledger()[key]["state_date"] == NOW.date().isoformat()

    def test_new_action_alerts_beside_a_ledgered_one(self):
        _run(frame=_frame({"Firm": "Old Firm"}))
        ok, msg, sent = _run(frame=_frame({"Firm": "Old Firm"}, {"Firm": "New Firm", "Action": "down", "ToGrade": "Sell"}))
        assert len(sent) == 1
        assert "New Firm" in sent[0][2] and "Old Firm" not in sent[0][2] and "(1)" in sent[0][2]
        assert len(_ledger()) == 2

    def test_firm_case_does_not_make_a_second_key(self):
        _run(frame=_frame({"Firm": "Big Bank"}))
        ok, msg, sent = _run(frame=_frame({"Firm": "BIG  BANK"}))
        assert sent == [] and len(_ledger()) == 1

    def test_action_key_is_ticker_date_casefolded_firm_action(self):
        assert action_key("AAPL", {"action_date": "2026-12-01", "firm": " Big  Bank ", "action": "Upgrade"}) == "AAPL:2026-12-01:big bank:Upgrade"


class TestRunner:

    def test_runner_calls_the_engine_and_records_the_run(self):
        from scheduling import scheduler_jobs

        with patch("scheduling.scheduler_jobs.run_analyst_alert", return_value=(True, "ok")) as engine, \
             patch("scheduling.scheduler_jobs.record_job_run") as record:
            scheduler_jobs.run_analyst_alert_job()
        engine.assert_called_once_with()
        record.assert_called_once_with("analyst_alert_job")

    def test_runner_end_to_end_with_toggles_off(self):
        from scheduling import scheduler_jobs

        with patch("alerts.analyst_engine.load_config", return_value=_cfg(portfolio=False)), \
             patch("scheduling.scheduler_jobs.record_job_run") as record:
            scheduler_jobs.run_analyst_alert_job()
        record.assert_called_once_with("analyst_alert_job")

    def test_job_graph_entry(self):
        entry = JOB_GRAPH["analyst_alert_job"]
        assert entry["label"] == "Analyst Action Alerts" and entry["category"] == "alert"
        assert entry["engine"] == "alerts/analyst_engine.py"
        assert entry["produces"] == ["analyst_actions"] and "data_source_stores" in entry["consumes"]
        assert CONFIG_KEY_TO_JOB["ANALYST_ACTIONS"] == "analyst_alert_job"
        assert "data_source_stores" in JOB_GRAPH["refresh_values_source"]["produces"]
