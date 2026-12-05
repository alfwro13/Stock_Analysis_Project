"""cached_report_data: one load until the data stamp, a producing job's last run or the cache lifetime changes; concurrent misses load once."""
import threading
import time
from types import SimpleNamespace

import pytest

from constants import MCP_DISCOVERY_CACHE_SECONDS
from mcp_server import discovery


@pytest.fixture
def clock(monkeypatch):
    state = {"stamp": ("a",), "runs": {}, "now": 1000.0}
    monkeypatch.setattr(discovery, "report_data_stamp", lambda: state["stamp"])
    monkeypatch.setattr(discovery, "get_all_job_last_runs", lambda: state["runs"])
    # Replace only the module's clock: patching time.monotonic itself freezes every thread's clock in the test process
    monkeypatch.setattr(discovery, "time", SimpleNamespace(monotonic=lambda: state["now"]))
    return state


def _counting_loader():
    calls = []

    def loader(*args):
        calls.append(args)
        return ("value", len(calls))
    return loader, calls


def test_second_call_reuses_the_loaded_value(clock):
    loader, calls = _counting_loader()
    first = discovery.cached_report_data("x", loader, False)
    assert discovery.cached_report_data("x", loader, False) is first
    assert len(calls) == 1


def test_names_and_arguments_are_separate_entries(clock):
    loader, calls = _counting_loader()
    discovery.cached_report_data("x", loader, False)
    discovery.cached_report_data("x", loader, True)
    discovery.cached_report_data("y", loader, False)
    assert len(calls) == 3


def test_a_changed_data_stamp_reloads(clock):
    loader, calls = _counting_loader()
    discovery.cached_report_data("x", loader)
    clock["stamp"] = ("b",)
    discovery.cached_report_data("x", loader)
    assert len(calls) == 2


def test_marking_quant_signals_written_reloads(clock, monkeypatch):
    from reports import reports_engine
    monkeypatch.setattr(discovery, "report_data_stamp", reports_engine.report_data_stamp)
    monkeypatch.setattr(reports_engine, "_quant_signals_marked_at", None)
    loader, calls = _counting_loader()
    discovery.cached_report_data("x", loader)
    discovery.cached_report_data("x", loader)
    assert len(calls) == 1
    reports_engine.mark_quant_signals_written()
    discovery.cached_report_data("x", loader)
    assert len(calls) == 2


def test_a_new_producer_last_run_reloads(clock):
    producer = discovery._REPORT_PRODUCERS[0]
    loader, calls = _counting_loader()
    clock["runs"] = {producer: {"last_run": "2026-12-01 01:00:00"}}
    discovery.cached_report_data("x", loader)
    discovery.cached_report_data("x", loader)
    assert len(calls) == 1
    clock["runs"] = {producer: {"last_run": "2026-12-01 02:00:00"}}
    discovery.cached_report_data("x", loader)
    assert len(calls) == 2


def test_an_unrelated_job_run_does_not_reload(clock):
    loader, calls = _counting_loader()
    discovery.cached_report_data("x", loader)
    clock["runs"] = {"not_a_report_producer": {"last_run": "2026-12-01 02:00:00"}}
    discovery.cached_report_data("x", loader)
    assert len(calls) == 1


def test_producers_include_the_quant_signal_writers():
    assert discovery._REPORT_PRODUCERS


def test_entries_expire_after_the_cache_lifetime_and_are_evicted(clock):
    loader, calls = _counting_loader()
    discovery.cached_report_data("x", loader)
    discovery.cached_report_data("old", loader)
    clock["now"] += MCP_DISCOVERY_CACHE_SECONDS - 1
    discovery.cached_report_data("x", loader)
    assert len(calls) == 2
    clock["now"] += 2
    discovery.cached_report_data("x", loader)
    assert len(calls) == 3
    assert ("old", ()) not in discovery._cache


def test_concurrent_misses_load_once(clock):
    calls = []

    def slow_loader():
        calls.append(1)
        time.sleep(0.2)
        return object()

    results = []
    threads = [threading.Thread(target=lambda: results.append(discovery.cached_report_data("x", slow_loader))) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(calls) == 1
    assert len({id(r) for r in results}) == 1 and len(results) == 6
