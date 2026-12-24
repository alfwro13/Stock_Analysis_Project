"""Data Providers & Connectors: one outcome per call, one warning per problem episode and one notice on recovery, overdue providers and the Diagnostics rows."""
import json
from datetime import datetime, timedelta, timezone

import pytest
import requests

import config as config_module
from data_sources import gate as gate_module
from data_sources import health, providers
from data_sources.gate import ProviderGate
from data_sources.registry import ADAPTERS
from db import data_sources as store
from db.database import get_connection
from helpers.outbound_fetch_helpers import FetchRefused
from news.gfetcher import store as google_store

TABLES = ("alert_state", "data_source_state", "data_source_call_stats", "data_source_call_log", "system_notifications",
          "gfetcher_state", "gfetcher_request_log")
pytestmark = pytest.mark.restore_tables(*TABLES)

SECRET_URL = "https://api.example.com/series?api_key=SECRET"


def _config(**changes) -> dict:
    config = {
        "SCHEDULING": {"MACRO_ENGINE": {"ENABLED": True}, "MACRO_AUCTIONS": {"ENABLED": True}, "GFETCHER": {"ENABLED": True}},
        "NOTIFICATIONS": {"MARKET_SENTIMENT": {"ENABLED": True}},
        "GHOSTFOLIO_ENABLED": False,
    }
    config.update(changes)
    return config


@pytest.fixture(autouse=True)
def _env(monkeypatch, live_provider_health):
    conn = get_connection()
    try:
        for table in TABLES:
            conn.execute(f"DELETE FROM {table}")
        conn.commit()
    finally:
        conn.close()
    config = {**config_module.load_config(), **_config()}
    monkeypatch.setattr("config.load_config", lambda: config)
    monkeypatch.setenv("FRED_API_KEY", "placeholder")
    yield config
    gate_module.flush()


@pytest.fixture
def notes(monkeypatch):
    sent = []
    monkeypatch.setattr("notifications.notification_engine.notify", lambda source, level, text, *a, **kw: sent.append((level, text)))
    return sent


def flush():
    assert gate_module.flush()


def levels(notes):
    flush()
    return [level for level, _ in notes]


def episodes():
    flush()
    return sorted(store.health_alerts(health.NOTIFICATION_SOURCE))


def streak(source):
    flush()
    return (store.get_state(source) or {}).get("consecutive_failures", 0)


def fail(source="fred", times=1, problem="HTTP 500", dataset=None):
    for _ in range(times):
        with providers.watch(source, dataset) as call:
            call.failed(problem)


def ok(source="fred", dataset=None):
    with providers.watch(source, dataset):
        pass


def bad_format(source="fred", dataset="GDP"):
    with providers.watch(source, dataset) as call:
        call.bad_format("no observations list")


def stamp(**ago):
    return store.utc_stamp(datetime.now(timezone.utc) - timedelta(**ago))


class TestFailureStreak:
    def test_the_third_failure_in_a_row_warns_once_and_a_success_says_so_once(self, notes):
        fail(times=2)
        assert levels(notes) == [] and streak("fred") == 2
        fail()
        fail()
        assert levels(notes) == ["Warning"] and streak("fred") == 4
        assert "failed 3 calls in a row" in notes[0][1] and "HTTP 500" in notes[0][1]
        ok()
        ok()
        assert levels(notes) == ["Warning", "Info"] and streak("fred") == 0
        assert notes[1][1] == "FRED is answering normally again."
        assert episodes() == []
        fail(times=3)
        assert levels(notes) == ["Warning", "Info", "Warning"]

    def test_a_success_between_failures_restarts_the_count(self, notes):
        fail(times=2)
        ok()
        fail(times=2)
        assert levels(notes) == [] and streak("fred") == 2

    def test_streak_and_open_episode_survive_a_restart(self, notes, monkeypatch):
        fail(times=2)
        flush()
        monkeypatch.setattr(health, "_open", None)
        fail()
        assert levels(notes) == ["Warning"]
        flush()
        monkeypatch.setattr(health, "_open", None)
        fail()
        ok()
        assert levels(notes) == ["Warning", "Info"] and streak("fred") == 0

    def test_an_episode_opened_by_another_process_is_closed_with_one_notice(self, notes, monkeypatch):
        fail(times=3)
        flush()
        monkeypatch.setattr(health, "_open", set())
        ok()
        assert levels(notes) == ["Warning", "Info"] and episodes() == []

    def test_yahoo_rate_limits_do_not_count_but_a_watched_provider_429_does(self, notes):
        yahoo = ProviderGate("yahoo", cooldown_seconds=0.0)
        for _ in range(3):
            yahoo.record_call("ipv4", "rate_limited")
        flush()
        assert streak("yahoo") == 0 and store.totals_since(datetime.now(timezone.utc) - timedelta(hours=1))["yahoo"]["rate_limited"] == 3
        assert levels(notes) == []
        for _ in range(3):
            with pytest.raises(requests.HTTPError):
                with providers.watch("fred"):
                    raise _http_error(429)
        assert streak("fred") == 3 and levels(notes) == ["Warning"]

    def test_yahoo_warns_at_the_tenth_failed_call_in_a_row(self, notes):
        yahoo = ProviderGate("yahoo", cooldown_seconds=0.0)
        for _ in range(9):
            yahoo.record_call("ipv4", "failed")
        assert levels(notes) == []
        yahoo.record_call("ipv4", "failed")
        assert levels(notes) == ["Warning"] and "Yahoo Finance failed 10 calls" in notes[0][1]

    def test_a_finviz_symbol_page_fault_does_not_count(self, notes):
        finviz = ProviderGate("finviz", cooldown_seconds=0.0)
        for _ in range(4):
            finviz.record_call("ipv4", "failed", problem="redirected", counts=False)
        flush()
        assert streak("finviz") == 0 and levels(notes) == []
        assert store.totals_since(datetime.now(timezone.utc) - timedelta(hours=1))["finviz"]["failed"] == 4

    @pytest.mark.parametrize("source", ["nextcloud_talk", "google_news"])
    def test_a_provider_with_its_own_alerts_never_warns_here(self, notes, source):
        gate = ProviderGate(source, cooldown_seconds=0.0)
        for _ in range(4):
            gate.record_call("system", "failed", problem="HTTP 500")
        assert streak(source) == 4 and levels(notes) == [] and episodes() == []

    def test_record_stores_the_given_outcome(self, notes):
        providers.record("nextcloud_talk", "HTTP 500")
        assert streak("nextcloud_talk") == 1
        providers.record("nextcloud_talk", None)
        assert streak("nextcloud_talk") == 0 and levels(notes) == []


class TestFormatChange:
    def test_warns_on_the_first_call_and_only_the_same_dataset_closes_it(self, notes):
        bad_format()
        assert levels(notes) == ["Warning"] and episodes() == [("fred", "format:GDP")]
        assert "FRED (GDP) answered in an unexpected format" in notes[0][1]
        ok(dataset="CPI")
        bad_format()
        assert levels(notes) == ["Warning"] and episodes() == [("fred", "format:GDP")]
        ok(dataset="GDP")
        ok(dataset="GDP")
        assert levels(notes) == ["Warning", "Info"] and episodes() == []
        assert notes[1][1] == "FRED (GDP) is answering normally again."

    def test_three_format_failures_give_only_the_format_warning(self, notes):
        for _ in range(3):
            bad_format()
        assert streak("fred") == 0 and levels(notes) == ["Warning"] and episodes() == [("fred", "format:GDP")]

    def test_a_format_failure_beside_two_other_failures_does_not_also_warn_as_failing(self, notes):
        bad_format()
        bad_format()
        fail()
        assert streak("fred") == 1 and episodes() == [("fred", "format:GDP")]

    def test_a_provider_without_datasets(self, notes):
        with providers.watch("treasury_direct") as call:
            call.bad_format("no list of auctions")
        assert episodes() == [("treasury_direct", "format")]
        ok("treasury_direct")
        assert levels(notes) == ["Warning", "Info"] and episodes() == []


def _http_error(status):
    response = requests.Response()
    response.status_code = status
    return requests.HTTPError(f"{status} for url: {SECRET_URL}", response=response)


def _requests_json_error():
    return requests.exceptions.JSONDecodeError("Expecting value", "", 0)


class TestClassification:
    @pytest.mark.parametrize("error, status, problem, format_changed", [
        (_http_error(500), "failed", "HTTP 500", False),
        (_http_error(429), "rate_limited", "HTTP 429", False),
        (requests.Timeout(SECRET_URL), "failed", "Timeout", False),
        (FetchRefused(SECRET_URL), "failed", "FetchRefused", False),
        (OSError(SECRET_URL), "failed", "OSError", False),
        (RuntimeError(SECRET_URL), "failed", "RuntimeError", False),
        (_requests_json_error(), "failed", "the answer is not JSON", True),
        (json.JSONDecodeError("Expecting value", "", 0), "failed", "the answer is not JSON", True),
        (KeyError("data"), "failed", "the answer could not be read (KeyError)", True),
        (ValueError(SECRET_URL), "failed", "the answer could not be read (ValueError)", True),
    ])
    def test_raised(self, error, status, problem, format_changed):
        call = providers.WatchedCall()
        call.raised(error)
        assert (call.status, call.problem, call.format_changed) == (status, problem, format_changed)

    def test_a_problem_already_named_is_kept(self):
        call = providers.WatchedCall()
        call.failed("a web page instead of CSV")
        call.raised(KeyError("x"))
        assert call.problem == "a web page instead of CSV"

    def test_an_answered_status_counts_as_ok_and_the_error_is_raised_again(self, notes):
        for _ in range(3):
            with pytest.raises(requests.HTTPError):
                with providers.watch("freetrade") as call:
                    error = _http_error(404)
                    call.answered(error, 404)
                    raise error
        flush()
        assert streak("freetrade") == 0 and store.get_state("freetrade")["last_success_at"]
        assert levels(notes) == []

    def test_answered_leaves_other_statuses_as_failures(self):
        call = providers.WatchedCall()
        error = _http_error(500)
        call.answered(error, 404)
        call.raised(error)
        assert (call.status, call.problem) == ("failed", "HTTP 500")

    def test_exception_text_reaches_neither_the_state_the_notification_nor_the_api(self, client):
        for _ in range(3):
            with pytest.raises(requests.HTTPError):
                with providers.watch("fred"):
                    raise _http_error(500)
        flush()
        conn = get_connection()
        try:
            messages = [r["message_text"] for r in conn.execute("SELECT message_text FROM system_notifications")]
        finally:
            conn.close()
        assert any("HTTP 500" in m for m in messages)
        assert store.get_state("fred")["last_failure"] == "HTTP 500"
        response = client.get("/api/data-sources/status")
        assert response.status_code == 200
        for text in (str(messages), str(store.get_state("fred")), response.text):
            assert "SECRET" not in text and "api_key=" not in text


class TestOverdue:
    def test_warns_once_over_two_runs_and_a_newer_success_closes_it(self, notes):
        store.record_success("boe", stamp(days=10))
        assert providers.check_overdue() == ["boe"]
        assert providers.check_overdue() == ["boe"]
        assert levels(notes) == ["Warning"] and episodes() == [("boe", "overdue")]
        assert "Bank of England has not answered a call since" in notes[0][1]
        store.record_success("boe", stamp(minutes=1))
        assert providers.check_overdue() == []
        assert levels(notes) == ["Warning", "Info"] and episodes() == []

    def test_a_successful_call_closes_it(self, notes):
        store.record_success("boe", stamp(days=10))
        providers.check_overdue()
        ok("boe")
        assert levels(notes) == ["Warning", "Info"] and episodes() == []

    def test_within_the_allowed_age(self, notes):
        store.record_success("boe", stamp(days=8))
        assert providers.check_overdue() == [] and levels(notes) == []

    def test_disabled_never_succeeded_and_on_demand_providers_are_left_out(self, _env, notes):
        _env["SCHEDULING"]["MACRO_ENGINE"]["ENABLED"] = False
        for source in ("ons", "treasury_direct", "huggingface", "ghostfolio", "nextcloud_talk"):
            store.record_success(source, stamp(days=400))
        fail("boe")
        assert providers.check_overdue() == [] and levels(notes) == []

    def test_google_news_uses_the_fetcher_tables(self, notes):
        google_store.mark_success("ipv4", datetime.now(timezone.utc) - timedelta(days=10))
        assert providers.check_overdue() == ["google_news"]
        assert levels(notes) == ["Warning"]


class TestProviderStatus:
    def rows(self):
        flush()
        return {r["source"]: r for r in providers.provider_status()}

    def test_every_provider_has_one_row_in_one_of_two_groups(self):
        rows = self.rows()
        assert set(rows) == set(providers.PROVIDERS) and set(ADAPTERS) <= set(providers.PROVIDERS)
        assert {r["group"] for r in rows.values()} == {providers.DATA, providers.CONNECTOR}
        assert {s for s, r in rows.items() if r["group"] == providers.CONNECTOR} == {"nextcloud_talk", "ghostfolio", "huggingface"}

    def test_adapter_labels_match_the_registry(self):
        assert {s: providers.PROVIDERS[s].label for s in ADAPTERS} == {s: a.label for s, a in ADAPTERS.items()}

    def test_disabled_no_api_key_and_no_calls_yet(self, _env, monkeypatch):
        _env["SCHEDULING"]["MACRO_ENGINE"]["ENABLED"] = False
        rows = self.rows()
        assert rows["ons"]["state"] == "disabled" and rows["ghostfolio"]["state"] == "disabled"
        assert rows["boe"]["state"] == "no calls yet"
        assert rows["boe"]["last_success"] is None and rows["boe"]["last_problem"] is None
        assert rows["boe"]["last_24h"]["calls"] == 0
        _env["SCHEDULING"]["MACRO_ENGINE"]["ENABLED"] = True
        monkeypatch.delenv("FRED_API_KEY")
        assert self.rows()["fred"]["state"] == "no API key"

    def test_ok_failing_and_format_changed(self):
        ok("boe")
        fail("ons", times=2)
        fail("fred", times=3)
        bad_format("wikipedia", "SP500")
        rows = self.rows()
        assert rows["boe"]["state"] == "ok" and rows["boe"]["last_success"] and rows["boe"]["last_24h"]["ok"] == 1
        assert rows["ons"]["state"] == "ok"
        assert rows["fred"]["state"] == "failing"
        assert rows["fred"]["last_problem"] == "HTTP 500" and rows["fred"]["last_problem_at"]
        assert rows["fred"]["last_24h"]["failed"] == 3
        assert rows["wikipedia"]["state"] == "format changed"

    def test_a_connector_with_its_own_alerts_shows_failing_after_one_failure(self, monkeypatch):
        monkeypatch.setattr("notifications.nextcloud_talk.is_configured", lambda config: True)
        providers.record("nextcloud_talk", "HTTP 500")
        assert self.rows()["nextcloud_talk"]["state"] == "failing"

    def test_overdue(self, notes):
        store.record_success("boe", stamp(days=10))
        providers.check_overdue()
        assert self.rows()["boe"]["state"] == "overdue"

    def test_cooling_down_wins_over_an_open_warning_only_while_in_the_future(self):
        fail("boe", times=3)
        flush()
        store.record_refusal("boe", store.utc_stamp(datetime.now(timezone.utc) + timedelta(hours=1)), "test")
        row = self.rows()["boe"]
        assert row["state"] == "cooling down" and row["cooldown_until"]
        store.record_refusal("boe", stamp(hours=1), "test")
        row = self.rows()["boe"]
        assert row["state"] == "failing" and row["cooldown_until"] is None

    def test_google_news_row_counts_the_fetcher_requests(self):
        now = datetime.now(timezone.utc)
        google_store.mark_success("ipv4", now)
        for outcome in ("ok", "error", "unreachable", "rate_limited", "captcha"):
            google_store.record_request(now, None, "ipv4", "news", 200, outcome, 5)
        row = self.rows()["google_news"]
        assert row["state"] == "ok" and row["last_success"]
        assert row["last_24h"] == {"calls": 5, "ok": 1, "failed": 2, "rate_limited": 2, "rows": 0}

    def test_google_news_cools_down_only_while_every_route_does(self):
        later = datetime.now(timezone.utc) + timedelta(hours=1)
        google_store.mark_success("ipv4", datetime.now(timezone.utc))
        google_store.mark_success("ipv6", datetime.now(timezone.utc))
        google_store.set_cooldown("ipv4", later, "test", 1)
        assert self.rows()["google_news"]["state"] == "ok"
        google_store.set_cooldown("ipv6", later, "test", 1)
        assert self.rows()["google_news"]["state"] == "cooling down"
