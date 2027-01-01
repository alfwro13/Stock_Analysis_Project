"""A declared Yahoo outage: start, end, what is told and the repair afterwards."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pandas as pd
import pytest

from constants import YAHOO_OUTAGE_FAILED_CHECKS, YAHOO_OUTAGE_GOOD_CHECKS, YAHOO_OUTAGE_REPAIR_WAIT_DAYS
from data_sources import health, outage, providers
from db import data_sources as store
from db.account_store import get_history_state, upsert_value_snapshot
from db.database import create_account, get_connection

pytestmark = pytest.mark.restore_tables("data_source_outages", "data_source_state", "alert_state", "accounts", "account_value_history", "account_history_state", "system_notifications", "account_benchmark_tickers")


def _bars(age_days=1):
    return pd.DataFrame({"Close": [1.0]}, index=[pd.Timestamp(datetime.now(timezone.utc).date() - timedelta(days=age_days))])


def _stamp(hours_ago):
    return store.utc_stamp(datetime.now(timezone.utc) - timedelta(hours=hours_ago))


def _last_success(stamp):
    conn = get_connection()
    try:
        conn.execute("INSERT OR REPLACE INTO data_source_state (source, last_success_at) VALUES ('yahoo', ?)", (stamp,))
        conn.commit()
    finally:
        conn.close()


GOOD = {"AAPL": _bars(), "^FTSE": _bars()}


@pytest.fixture
def world(monkeypatch):
    conn = get_connection()
    conn.execute("DELETE FROM data_source_outages")
    conn.commit()
    conn.close()
    monkeypatch.setattr(outage, "_failed_checks", 0)
    monkeypatch.setattr(outage, "yahoo_rate_limited", lambda: False)
    notes = []
    monkeypatch.setattr(outage, "_notify", lambda kind, text, level: notes.append(kind))
    with patch("data_sources.yahoo_engine.yahoo_engine.get_price_history", return_value={}) as ask, patch("markets.price_age.bars_behind", return_value=[]) as behind:
        yield type("World", (), {"ask": ask, "notes": notes, "behind": behind})


def _declare(world):
    _last_success(_stamp(30))
    world.ask.return_value = {}
    return [outage.check() for _ in range(YAHOO_OUTAGE_FAILED_CHECKS)]


@pytest.mark.parametrize("stamp", [None, _stamp(23)], ids=["never answered", "answered today"])
def test_no_request_is_made_while_yahoo_answers(world, stamp):
    _last_success(stamp)
    assert outage.check() == "ok" and not world.ask.called and outage.summary() is None


def test_several_failed_checks_declare_it_once(world):
    assert _declare(world) == ["silent"] * (YAHOO_OUTAGE_FAILED_CHECKS - 1) + ["declared"]
    assert world.notes == ["Warning"] and world.ask.call_args.kwargs["force_refresh"] is True
    assert outage.check() == "open" and world.notes == ["Warning"]
    assert outage.summary()["since"] == outage.current()["started_at"].replace(" ", "T") + "Z"


def test_an_app_that_was_off_for_days_declares_nothing(world):
    _last_success(_stamp(60))
    outage.check()
    world.ask.return_value = GOOD
    assert outage.check() == "ok" and outage.current() is None
    world.ask.return_value = {}
    assert outage.check() == "silent"


def test_it_ends_after_good_checks_in_a_row(world):
    _declare(world)
    world.ask.return_value = GOOD
    for _ in range(YAHOO_OUTAGE_GOOD_CHECKS - 1):
        assert outage.check() == "open"
    world.ask.return_value = {}
    outage.check()
    world.ask.return_value = GOOD
    assert [outage.check() for _ in range(YAHOO_OUTAGE_GOOD_CHECKS)][-2:] == ["open", "ended"]
    assert world.notes == ["Warning", "Info"] and outage.current() is None


@pytest.mark.parametrize("frames", [{"SPY": _bars()}, {"SPY": _bars(), "^FTSE": _bars(30)}, {"SPY": _bars(), "^FTSE": pd.DataFrame()}], ids=["one market", "old bars", "no bars"])
def test_a_half_answer_is_no_good_check(world, frames):
    _declare(world)
    world.ask.return_value = frames
    outage.check()
    assert outage.current()["good_checks"] == 0


def test_a_rate_limit_pause_neither_helps_nor_harms(world, monkeypatch):
    _declare(world)
    world.ask.return_value = GOOD
    outage.check()
    monkeypatch.setattr(outage, "yahoo_rate_limited", lambda: True)
    assert outage.check() == "open" and outage.current()["good_checks"] == 1


def test_the_source_health_notices_stay_silent_while_it_is_open(world, monkeypatch):
    sent = []
    monkeypatch.setattr(health, "_send", lambda kind, text: sent.append(kind))
    _declare(world)
    health.report("yahoo", health.OVERDUE, "x")
    store.latch_health_alert(health.NOTIFICATION_SOURCE, "yahoo", health.FAILING, _stamp(20))
    health.recovered("yahoo", (health.FAILING,), stored=True)
    assert sent == [] and ("yahoo", health.FAILING) not in store.health_alerts(health.NOTIFICATION_SOURCE)
    health.report("finviz", health.FAILING, "x")
    assert sent == ["Warning"]


def test_diagnostics_and_settings_show_it(world):
    _declare(world)
    assert next(r for r in providers.provider_status() if r["source"] == "yahoo")["state"] == "outage"


class TestRepair:
    def _ended(self, world, days_ago=0):
        _declare(world)
        row = outage.current()
        store.update_outage(row, ended_at=store.utc_stamp(datetime.now(timezone.utc) - timedelta(days=days_ago)))
        _last_success(_stamp(0))

    def _account(self, day_offset, kind="Trading"):
        aid = create_account(f"Outage {kind} {day_offset}", "GBP", 0.0, account_type=kind)
        upsert_value_snapshot(aid, (datetime.now(timezone.utc).date() - timedelta(days=day_offset)).isoformat(), 1.0, 1.0, 0.0, 1.0)
        return aid

    def test_it_waits_for_the_closes_then_marks_the_accounts_of_those_days(self, world):
        touched, before, house = self._account(0), self._account(20), self._account(0, "House")
        self._ended(world)
        world.behind.return_value = ["AAPL"]
        outage.check()
        assert not get_history_state(touched)["rebuild_due"]
        world.behind.return_value = []
        outage.check()
        assert get_history_state(touched)["rebuild_due"] and get_history_state(touched)["problem"] is None
        assert not get_history_state(before)["rebuild_due"] and not get_history_state(house)["rebuild_due"]
        assert store.unrepaired_outages("yahoo") == []

    def test_it_waits_while_a_held_ticker_rests_on_a_filled_bar(self, world):
        touched = self._account(0)
        self._ended(world)
        with patch("db.helpers.get_portfolio_tickers", return_value=["ZZHELD"]), patch("data_sources.bar_fills.first_open_days", return_value={"ZZHELD": "2026-12-09", "ZZOTHER": "2026-12-09"}) as fills:
            outage.check()
            assert not get_history_state(touched)["rebuild_due"]
            fills.return_value = {"ZZOTHER": "2026-12-09"}
            outage.check()
        assert get_history_state(touched)["rebuild_due"]

    def test_one_lasting_gap_does_not_hold_it_back_for_ever(self, world):
        touched = self._account(0)
        self._ended(world, YAHOO_OUTAGE_REPAIR_WAIT_DAYS + 1)
        world.behind.return_value = ["GONE"]
        outage.check()
        assert get_history_state(touched)["rebuild_due"]


def test_the_job_reports_a_failure_and_records_its_run():
    from scheduling import scheduler_engine, scheduler_jobs
    with patch("data_sources.outage.check", side_effect=RuntimeError("x")), patch("scheduling.scheduler_jobs.log_sched_notification") as note:
        scheduler_jobs.run_yahoo_outage_check_job()
    assert note.call_args.args[0] == "Error" and "Yahoo Outage Check failed" in note.call_args.args[1]
    assert scheduler_engine.get_all_job_last_runs()["yahoo_outage_check_job"]["last_run"]


def test_pages_and_mcp_answers_say_it_only_while_it_is_open(client, world):
    from mcp_server.envelope import envelope
    assert client.get("/api/freshness").json()["outage"] is None
    assert "data_outage" not in envelope({}, as_of=None, missing=[])
    _declare(world)
    assert "has not answered since" in client.get("/api/freshness").json()["outage"]["text"]
    assert envelope({}, as_of=None, missing=[])["data_outage"]["since"]


@pytest.mark.parametrize("kind", ["history", "intraday"])
def test_no_ticker_is_told_on_its_own_during_an_outage(world, kind):
    from data_sources.yahoo_engine import YahooEngine
    engine = YahooEngine()
    miss = getattr(engine, f"_track_{kind}_gap_misses")
    with patch("data_sources.yahoo_engine.notify") as note:
        miss(["ZZGAP"])
        getattr(engine, f"_{kind}_gap_since")["ZZGAP"] -= 60 * 86400
        _declare(world)
        miss(["ZZGAP"])
        assert not note.called
        store.update_outage(outage.current(), ended_at=_stamp(0))
        miss(["ZZGAP"])
        assert note.call_count == 1
