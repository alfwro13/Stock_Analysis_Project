"""GET /api/data-sources/status and the per-source stats routes."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from constants import DATA_SOURCE_LIMIT_DEFAULTS
from data_sources import finviz, lsedata
from data_sources.registry import ADAPTERS
from db import data_sources as store
from db.database import get_connection

pytestmark = [
    pytest.mark.restore_tables("alert_state", "data_source_state", "data_source_call_stats", "data_source_call_log"),
    pytest.mark.usefixtures("offline_yahoo"),
]

SENTINEL_KEY = "sentinel-key-b2d94e71"
ROW_KEYS = {"source", "label", "settings", "limit_ranges", "needs_key", "key_set", "state", "cooldown_until", "cooldown_reason",
            "last_success", "key_refused_at", "last_24h", "rows_today", "requests_today", "warnings"}


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setenv("LSE_DATA_API_KEY", SENTINEL_KEY)
    conn = get_connection()
    try:
        for table in ("data_source_call_stats", "data_source_call_log", "data_source_state", "alert_state"):
            conn.execute("DELETE FROM %s" % table)
        conn.commit()
    finally:
        conn.close()


def rows(client):
    resp = client.get("/api/data-sources/status")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "success"
    return {r["source"]: r for r in body["sources"]}


def stamp(moment):
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def test_one_row_per_registry_adapter_with_the_documented_keys(client):
    got = rows(client)
    assert set(got) == set(ADAPTERS)
    for row in got.values():
        assert set(row) == ROW_KEYS
        assert set(row["last_24h"]) == {"calls", "ok", "rate_limited", "failed", "rows"}
        assert isinstance(row["warnings"], list)


def test_key_is_a_boolean_and_its_value_is_nowhere_in_the_response(client):
    resp = client.get("/api/data-sources/status")
    assert SENTINEL_KEY not in resp.text
    got = {r["source"]: r for r in resp.json()["sources"]}
    assert got["lsedata"]["needs_key"] is True and got["lsedata"]["key_set"] is True
    assert got["finviz"]["needs_key"] is False and got["finviz"]["key_set"] is None


def test_key_set_is_false_without_a_key(client, monkeypatch):
    monkeypatch.setenv("LSE_DATA_API_KEY", " ")
    assert rows(client)["lsedata"]["key_set"] is False


def test_switched_off_lsedata_and_finviz_report_disabled(client, monkeypatch):
    off = {"DATA_SOURCES": {source: {**limits, "enabled": False} for source, limits in DATA_SOURCE_LIMIT_DEFAULTS.items()}}
    monkeypatch.setattr(finviz, "load_config", lambda: off)
    monkeypatch.setattr(lsedata, "load_config", lambda: off)
    got = rows(client)
    assert got["lsedata"]["state"] == "disabled"
    assert got["finviz"]["state"] == "disabled"
    assert got["finviz"]["limit_ranges"] == {"calls_per_minute": [1, 15]}
    assert got["yahoo"]["settings"] is None and got["yahoo"]["limit_ranges"] is None


NOON = datetime(2031, 3, 5, 12, 0, 0, tzinfo=timezone.utc)
ZERO = {"calls": 0, "ok": 0, "rate_limited": 0, "failed": 0, "rows": 0}


@pytest.fixture
def at_noon(monkeypatch):
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOON if tz else NOON.replace(tzinfo=None)

    monkeypatch.setattr("data_sources.health.datetime", Frozen)
    monkeypatch.setattr("utils.utc_today_iso", lambda: NOON.date().isoformat())


def log_call(source, hours_ago, status, row_count=0):
    moment = stamp(NOON - timedelta(hours=hours_ago))
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO data_source_call_log (call_time, date, source, interface, status, rows) VALUES (?, ?, ?, 'ipv4', ?, ?)",
            (moment, moment[:10], source, status, row_count))
        conn.commit()
    finally:
        conn.close()


def test_last_24h_counts_a_call_from_the_previous_utc_date_but_not_one_25_hours_old(client, at_noon):
    log_call("lsedata", 23, "ok", 30)
    log_call("lsedata", 25, "ok", 1000)
    assert rows(client)["lsedata"]["last_24h"] == {"calls": 1, "ok": 1, "rate_limited": 0, "failed": 0, "rows": 30}


def test_last_24h_sums_statuses_and_rows_from_the_call_log_per_source(client, at_noon):
    log_call("finviz", 1, "ok", 20)
    log_call("finviz", 2, "ok", 10)
    log_call("finviz", 3, "rate_limited")
    log_call("finviz", 13, "failed")
    got = rows(client)
    assert got["finviz"]["last_24h"] == {"calls": 4, "ok": 2, "rate_limited": 1, "failed": 1, "rows": 30}
    assert got["lsedata"]["last_24h"] == ZERO


def test_rows_today_is_the_utc_day_of_the_call_stats(client, at_noon):
    log_call("lsedata", 23, "ok", 30)
    conn = get_connection()
    try:
        for date, interface, row_count in (("2031-03-05", "ipv4", 12), ("2031-03-05", "ipv6", 5), ("2031-03-04", "ipv4", 99)):
            conn.execute(
                "INSERT INTO data_source_call_stats (date, source, interface, calls, ok, rows) VALUES (?, 'lsedata', ?, 1, 1, ?)",
                (date, interface, row_count))
        conn.commit()
    finally:
        conn.close()
    got = rows(client)
    assert got["lsedata"]["rows_today"] == 17
    assert got["lsedata"]["last_24h"]["rows"] == 30
    assert got["finviz"]["rows_today"] == 0


def test_cooldown_is_shown_only_while_in_the_future(client):
    future = datetime.now(timezone.utc) + timedelta(minutes=10)
    store.record_refusal("lsedata", stamp(future), "rate-limit-exceeded")
    store.record_refusal("finviz", stamp(datetime.now(timezone.utc) - timedelta(minutes=10)), "blocked")
    got = rows(client)
    assert got["lsedata"]["cooldown_until"] is not None
    assert got["lsedata"]["cooldown_reason"] == "rate-limit-exceeded"
    assert got["finviz"]["cooldown_until"] is None and got["finviz"]["cooldown_reason"] is None


def test_open_warnings_are_listed(client):
    store.latch_health_alert("data_source_health", "lsedata", "key_refused", stamp(datetime.now(timezone.utc)))
    assert rows(client)["lsedata"]["warnings"] == ["key_refused"]


def test_stats_route_includes_rows_for_lsedata(client):
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO data_source_call_stats (date, source, interface, calls, ok, rate_limited, failed, rows) "
            "VALUES ('2099-05-01', 'lsedata', 'ipv4', 3, 3, 0, 0, 1200)")
        conn.commit()
    finally:
        conn.close()
    body = client.get("/api/data-sources/lsedata/stats").json()
    row = next(r for r in body["rows"] if r["date"] == "2099-05-01")
    assert row["rows"] == 1200 and row["total_calls"] == 3
    assert set(row) == {"date", "total_calls", "ipv4_calls", "ipv6_calls", "ok", "rate_limited", "failed", "lib_logged_errors", "rows"}


def test_call_stats_and_call_log_helpers_on_an_empty_source():
    assert store.call_stats("finviz", days=5) == []
    assert store.call_log("finviz", "2099-05-02") == []


def test_providers_are_listed_in_both_groups(client):
    body = client.get("/api/data-sources/status").json()
    providers = {r["source"]: r for r in body["providers"]}
    assert {r["group"] for r in providers.values()} == {"data", "connector"}
    assert {r["source"] for r in body["sources"]} <= set(providers)
    assert set(providers["fred"]) == {"source", "label", "group", "supplies", "called", "state", "last_success", "last_24h",
                                      "last_problem", "last_problem_at", "cooldown_until"}
    assert SENTINEL_KEY not in str(body["providers"])
