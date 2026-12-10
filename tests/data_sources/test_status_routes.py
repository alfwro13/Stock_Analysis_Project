"""GET /api/data-sources/status and the per-source stats routes."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from data_sources.registry import ADAPTERS
from db import data_sources as store
from db.database import get_connection
from utils import utc_today_iso

pytestmark = [
    pytest.mark.restore_tables("alert_state", "data_source_state", "data_source_call_stats", "data_source_call_log"),
    pytest.mark.usefixtures("offline_yahoo"),
]

SENTINEL_KEY = "sentinel-key-b2d94e71"
ROW_KEYS = {"source", "label", "settings", "limit_ranges", "needs_key", "key_set", "state", "cooldown_until", "cooldown_reason",
            "last_success", "key_refused_at", "today", "warnings"}


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setenv("LSE_DATA_API_KEY", SENTINEL_KEY)
    conn = get_connection()
    try:
        for table in ("data_source_call_stats", "data_source_state", "alert_state"):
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
        assert set(row["today"]) == {"calls", "ok", "rate_limited", "failed", "rows"}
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


def test_lsedata_and_finviz_are_disabled_by_default(client):
    got = rows(client)
    assert got["lsedata"]["state"] == "disabled"
    assert got["finviz"]["state"] == "disabled"
    assert got["finviz"]["limit_ranges"] == {"calls_per_minute": [1, 15]}
    assert got["yahoo"]["settings"] is None and got["yahoo"]["limit_ranges"] is None


def test_today_totals_reflect_call_stats_rows(client):
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO data_source_call_stats (date, source, interface, calls, ok, rate_limited, failed, rows) "
            "VALUES (?, 'finviz', 'ipv4', 7, 4, 2, 1, 30)", (utc_today_iso(),))
        conn.execute(
            "INSERT INTO data_source_call_stats (date, source, interface, calls, ok, rate_limited, failed, rows) "
            "VALUES ('2020-01-01', 'finviz', 'ipv4', 99, 99, 0, 0, 99)")
        conn.commit()
    finally:
        conn.close()
    got = rows(client)
    assert got["finviz"]["today"] == {"calls": 7, "ok": 4, "rate_limited": 2, "failed": 1, "rows": 30}
    assert got["lsedata"]["today"] == {"calls": 0, "ok": 0, "rate_limited": 0, "failed": 0, "rows": 0}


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
    assert set(row) == {"date", "total_calls", "ipv4_calls", "ipv6_calls", "rate_limited", "failed", "lib_logged_errors", "rows"}


def test_call_stats_and_call_log_helpers_on_an_empty_source():
    assert store.call_stats("finviz", days=5) == []
    assert store.call_log("finviz", "2099-05-02") == []
