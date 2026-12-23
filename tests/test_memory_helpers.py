"""Process Memory Telemetry: the sampler, its scheduled runner, the per-job memory line and the diagnostics payload."""
import logging
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import memory_helpers
from scheduling import scheduler_engine
from constants import GC_FIRST_REFREEZE_HOURS, GC_REFREEZE_INTERVAL_HOURS, MEMORY_JOB_LOG_MIN_DELTA_MIB, MEMORY_JOB_LOG_MIN_SECONDS, MEMORY_SAMPLE_INTERVAL_MINUTES

pytestmark = pytest.mark.restore_tables("scheduler_run_history", "scheduler_run_log")

SAMPLE_KEYS = {
    "taken_at", "rss_mib", "rss_anon_mib", "rss_file_mib", "rss_peak_mib", "anon_huge_mib", "available_mib",
    "total_mib", "glibc_in_use_mib", "glibc_free_held_mib", "arrow_backend", "arrow_mib", "python_blocks",
    "gc_gen2_collections", "threads", "uptime_hours",
}


def _memory_lines(caplog):
    return [r.getMessage() for r in caplog.records if r.name == "memory_helpers"]


def test_sample_reports_the_running_process():
    s = memory_helpers.sample()
    assert SAMPLE_KEYS <= set(s)
    assert s["rss_mib"] > 0
    assert s["available_mib"] > 0 and s["total_mib"] >= s["available_mib"]
    assert s["python_blocks"] > 0
    assert s["uptime_hours"] >= 0


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc breakdown is Linux-only")
def test_rss_and_available_memory_readers_follow_psutil(monkeypatch):
    import os

    import psutil

    assert memory_helpers.rss_mib() == pytest.approx(memory_helpers.rss_mib(os.getpid()), rel=0.2)
    monkeypatch.setattr(psutil, "virtual_memory", lambda: type("Mem", (), {"available": 3 * 1024 * 1024 * 1024})())
    assert memory_helpers.available_mib() == 3 * 1024


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="VmHWM is read from /proc")
def test_peak_rss_is_the_kernel_high_water_mark_and_missing_for_an_unknown_process():
    import os

    blob = bytearray(40 * 1024 * 1024)
    blob[::4096] = b"x" * len(blob[::4096])
    del blob
    peak = memory_helpers.peak_rss_mib()
    assert peak >= memory_helpers.rss_mib()
    assert memory_helpers.peak_rss_mib(os.getpid()) == pytest.approx(peak, rel=0.05)
    assert memory_helpers.peak_rss_mib(2**22 + 7) is None


def test_sample_splits_rss_into_anon_and_file_on_linux():
    s = memory_helpers.sample()
    assert s["rss_anon_mib"] > 0
    assert s["rss_file_mib"] > 0
    assert s["rss_peak_mib"] >= s["rss_anon_mib"]


def test_sample_marks_unavailable_figures_none_not_zero(monkeypatch):
    monkeypatch.setattr(memory_helpers, "_MALLINFO2", None)
    monkeypatch.setattr(memory_helpers, "_proc_kb_fields", lambda path: {})
    monkeypatch.delitem(sys.modules, "pyarrow", raising=False)
    s = memory_helpers.sample()
    for key in ("rss_anon_mib", "rss_file_mib", "rss_peak_mib", "anon_huge_mib", "glibc_in_use_mib",
                "glibc_free_held_mib", "arrow_mib", "arrow_backend", "threads"):
        assert s[key] is None, key
    assert s["rss_mib"] > 0


def test_arrow_pool_is_not_imported_just_for_telemetry(monkeypatch):
    monkeypatch.delitem(sys.modules, "pyarrow", raising=False)
    assert memory_helpers._arrow_pool() == (None, None)


def test_log_sample_writes_one_plain_line_with_unavailable_figures_as_na(monkeypatch, caplog):
    monkeypatch.setattr(memory_helpers, "_MALLINFO2", None)
    with caplog.at_level(logging.INFO, logger="memory_helpers"):
        memory_helpers.log_sample("periodic")
    (line,) = _memory_lines(caplog)
    assert line.startswith("Memory periodic: rss=")
    assert "glibc_in_use=n/a" in line and "glibc_free_held=n/a" in line
    assert "\n" not in line


def _fake_rss(monkeypatch, value):
    monkeypatch.setattr(memory_helpers, "rss_mib", lambda: value)


def test_job_memory_line_is_skipped_for_a_short_job_that_did_not_move_rss(monkeypatch, caplog):
    _fake_rss(monkeypatch, 1000 + MEMORY_JOB_LOG_MIN_DELTA_MIB - 1)
    with caplog.at_level(logging.INFO, logger="memory_helpers"):
        memory_helpers.log_job_memory("quick_job", 1000.0, MEMORY_JOB_LOG_MIN_SECONDS - 0.1)
    assert _memory_lines(caplog) == []


def test_job_memory_line_is_written_for_a_long_job(monkeypatch, caplog):
    _fake_rss(monkeypatch, 1000.0)
    with caplog.at_level(logging.INFO, logger="memory_helpers"):
        memory_helpers.log_job_memory("slow_job", 1000.0, MEMORY_JOB_LOG_MIN_SECONDS)
    (line,) = _memory_lines(caplog)
    assert "slow_job" in line and "rss 1000 -> 1000 MiB (+0)" in line


def test_job_memory_line_is_written_when_rss_moves_by_the_threshold(monkeypatch, caplog):
    _fake_rss(monkeypatch, 1000 + MEMORY_JOB_LOG_MIN_DELTA_MIB)
    with caplog.at_level(logging.INFO, logger="memory_helpers"):
        memory_helpers.log_job_memory("growing_job", 1000.0, 0.2)
    (line,) = _memory_lines(caplog)
    assert "growing_job" in line and f"(+{MEMORY_JOB_LOG_MIN_DELTA_MIB})" in line


def test_job_memory_trims_the_heap_above_the_threshold_and_logs_the_trimmed_rss(monkeypatch, caplog):
    readings = iter([1200.0, 900.0])
    monkeypatch.setattr(memory_helpers, "rss_mib", lambda: next(readings))
    trim = MagicMock(return_value=1)
    monkeypatch.setattr(memory_helpers, "_MALLOC_TRIM", trim)
    with caplog.at_level(logging.INFO, logger="memory_helpers"):
        memory_helpers.log_job_memory("slow_job", 1000.0, MEMORY_JOB_LOG_MIN_SECONDS)
    trim.assert_called_once_with(0)
    (line,) = _memory_lines(caplog)
    assert "rss 1000 -> 1200 MiB (+200), 900 MiB after trim" in line


def test_job_memory_does_not_trim_below_the_threshold(monkeypatch, caplog):
    _fake_rss(monkeypatch, 1000.0)
    trim = MagicMock()
    monkeypatch.setattr(memory_helpers, "_MALLOC_TRIM", trim)
    with caplog.at_level(logging.INFO, logger="memory_helpers"):
        memory_helpers.log_job_memory("quick_job", 1000.0, MEMORY_JOB_LOG_MIN_SECONDS - 0.1)
    trim.assert_not_called()
    assert _memory_lines(caplog) == []


def test_job_memory_line_says_n_a_when_malloc_trim_is_unavailable(monkeypatch, caplog):
    _fake_rss(monkeypatch, 1000.0)
    monkeypatch.setattr(memory_helpers, "_MALLOC_TRIM", None)
    with caplog.at_level(logging.INFO, logger="memory_helpers"):
        memory_helpers.log_job_memory("slow_job", 1000.0, MEMORY_JOB_LOG_MIN_SECONDS)
    (line,) = _memory_lines(caplog)
    assert "n/a MiB after trim" in line


def test_tracked_job_logs_memory_for_a_slow_job_and_stays_clean_after(monkeypatch, caplog):
    monkeypatch.setattr(memory_helpers, "MEMORY_JOB_LOG_MIN_SECONDS", 0)
    with caplog.at_level(logging.INFO, logger="memory_helpers"):
        scheduler_engine.run_manual_job("memory_probe_job", lambda: None)
    assert any("Memory job memory_probe_job" in line for line in _memory_lines(caplog))
    assert not scheduler_engine.is_job_running("memory_probe_job")


@pytest.mark.db
def test_run_memory_telemetry_job_runner_logs_and_records_the_run(monkeypatch, caplog):
    from scheduling import scheduler_jobs
    refreeze = MagicMock()
    monkeypatch.setattr(memory_helpers, "refreeze_if_due", refreeze)
    with caplog.at_level(logging.INFO, logger="memory_helpers"):
        scheduler_jobs.run_memory_telemetry_job()
    assert any(line.startswith("Memory periodic:") for line in _memory_lines(caplog))
    refreeze.assert_called_once_with()
    assert scheduler_engine.get_all_job_last_runs()["memory_telemetry_job"]["last_run"]


@pytest.fixture
def fake_gc(monkeypatch):
    calls = []
    fake = MagicMock()
    fake.unfreeze.side_effect = lambda: calls.append("unfreeze")
    fake.collect.side_effect = lambda: calls.append("collect") or 3
    fake.freeze.side_effect = lambda: calls.append("freeze")
    fake.get_freeze_count.return_value = 5
    monkeypatch.setattr(memory_helpers, "gc", fake)
    monkeypatch.setattr(memory_helpers, "_last_refreeze", None)
    return calls


def _uptime(monkeypatch, hours):
    monkeypatch.setattr(memory_helpers.psutil, "Process", lambda: MagicMock(create_time=lambda: time.time() - hours * 3600))


def test_refreeze_waits_for_the_warm_up_hour(monkeypatch, fake_gc):
    _uptime(monkeypatch, GC_FIRST_REFREEZE_HOURS - 0.1)
    assert memory_helpers.refreeze_if_due() is False
    assert fake_gc == []


def test_refreeze_collects_unfrozen_objects_then_repeats_only_after_the_interval(monkeypatch, fake_gc, caplog):
    _uptime(monkeypatch, GC_FIRST_REFREEZE_HOURS + 0.1)
    clock = [1000.0]
    monkeypatch.setattr(memory_helpers.time, "monotonic", lambda: clock[0])
    with caplog.at_level(logging.INFO, logger="memory_helpers"):
        assert memory_helpers.refreeze_if_due() is True
    assert fake_gc == ["unfreeze", "collect", "freeze"]
    assert any(r.getMessage().startswith("gc_refrozen frozen_objects=5 collected=3") for r in caplog.records)
    clock[0] += GC_REFREEZE_INTERVAL_HOURS * 3600 - 1
    assert memory_helpers.refreeze_if_due() is False
    clock[0] += 1
    assert memory_helpers.refreeze_if_due() is True


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="prctl is Linux only")
def test_huge_pages_can_be_switched_off_and_on_and_a_child_inherits_the_setting():
    script = (
        "import ctypes, subprocess, sys, memory_helpers as m\n"
        "get = 'import ctypes; print(ctypes.CDLL(None).prctl(42, 0, 0, 0, 0))'\n"
        "child = lambda: subprocess.run([sys.executable, '-c', get], capture_output=True, text=True).stdout.strip()\n"
        "print(m.set_huge_pages(False), child(), m.set_huge_pages(True), child())"
    )
    done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60, cwd=Path(__file__).resolve().parents[1])
    assert done.stdout.split() == ["True", "1", "True", "0"], done.stderr


def test_huge_pages_report_a_kernel_that_refuses(monkeypatch):
    monkeypatch.setattr(memory_helpers.ctypes, "CDLL", lambda _name: MagicMock(prctl=MagicMock(return_value=-1)))
    assert memory_helpers.set_huge_pages(False) is False


def test_huge_pages_report_a_platform_without_prctl(monkeypatch):
    monkeypatch.setattr(memory_helpers.ctypes, "CDLL", lambda _name: object())
    assert memory_helpers.set_huge_pages(False) is False


@pytest.mark.db
def test_run_memory_telemetry_job_reports_a_failure_and_still_records_the_run(monkeypatch):
    from scheduling import scheduler_jobs
    seen = []

    def boom(reason):
        raise RuntimeError("no /proc")

    monkeypatch.setattr(memory_helpers, "log_sample", boom)
    monkeypatch.setattr(scheduler_jobs, "log_sched_notification", lambda kind, text: seen.append((kind, text)))
    scheduler_jobs.run_memory_telemetry_job()
    assert seen == [("Error", "Process Memory Telemetry failed: no /proc")]


def test_memory_telemetry_job_is_scheduled_every_interval_with_its_canonical_label():
    scheduler_engine.reload_scheduler()
    job = scheduler_engine.scheduler.get_job("memory_telemetry_job")
    assert job is not None
    assert job.trigger.interval.total_seconds() == MEMORY_SAMPLE_INTERVAL_MINUTES * 60
    assert scheduler_engine.job_label("memory_telemetry_job") == "Process Memory Telemetry"
    node = next(n for n in scheduler_engine.build_workflow_graph()["nodes"] if n["id"] == "memory_telemetry_job")
    assert node["label"] == "Process Memory Telemetry"


@pytest.mark.api
def test_system_metrics_carries_the_memory_sample(client):
    body = client.get("/api/system/metrics").json()
    assert SAMPLE_KEYS <= set(body["memory"])
    assert body["memory"]["rss_mib"] > 0
