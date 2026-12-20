"""
tests/test_job_process.py — heavy jobs run in a child process

Covers:
  • the supervisor relays the child's log lines, reports a clean exit, a handled step failure and a kill
  • the memory watchdog kills a child that leaves too little available RAM, and not one that does not
  • only one child runs at a time; a second request waits and logs whom it waits for
  • the child entry point raises its own OOM score, reads its request from stdin and maps the entry's result to its exit code
  • the hang monitor kills a child with a silence limit that logs nothing for too long, and not one that keeps logging or has no limit
  • the request carries the caller's job source and the child restores it
  • the update_pipeline_universe entry runs the pool download, fundamentals refresh and quant pass in order
  • the child ignores only yfinance's bool-inversion DeprecationWarning, not the same text from other code or other yfinance warnings
  • the two ML training children each run only their own trainer; run_ml_training_children runs both even when the first fails
  • the real child command starts a second interpreter, imports the engine and exits with the mapped code
"""

import io
import json
import logging
import sys
import threading
import time
import warnings
from pathlib import Path
from unittest.mock import MagicMock, Mock, mock_open, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import job_process as proc


JOB = "global_model_training"


def _child(code: str) -> list[str]:
    return [sys.executable, "-c", code]


@pytest.fixture(autouse=True)
def _no_real_nice():
    with patch.object(proc.os, "nice") as nice:
        yield nice


@pytest.fixture
def fast_poll():
    with patch.object(proc, "CHILD_JOB_WATCHDOG_POLL_SECONDS", 0.05):
        yield


def test_clean_exit_relays_child_log_lines_at_their_level(fast_poll, caplog):
    code = "print('WARNING|ml_training_engine|low on memory'); print('a traceback line'); print('INFO|x|done')"
    with patch.object(proc, "_CHILD_COMMAND", _child(code)), caplog.at_level(logging.INFO):
        proc.run_child_job(JOB)

    relayed = {(r.name, r.levelname, r.getMessage()) for r in caplog.records}
    assert ("ml_training_engine", "WARNING", "low on memory") in relayed
    assert ("x", "INFO", "done") in relayed
    assert (proc.logger.name, "INFO", "Global Model Training (Walk-Forward) child: a traceback line") in relayed
    assert any("Global Model Training (Walk-Forward) child finished: exit code 0" in r.getMessage() for r in caplog.records)


def test_a_handled_step_failure_raises_with_the_exit_code_meaning(fast_poll):
    with patch.object(proc, "_CHILD_COMMAND", _child(f"import sys; sys.exit({proc.EXIT_STEP_FAILED})")):
        with pytest.raises(proc.ChildJobFailed, match="a step of Global Model Training \\(Walk-Forward\\) did not finish"):
            proc.run_child_job(JOB)


def test_a_killed_child_raises_and_names_the_signal(fast_poll):
    code = "import os, signal; os.kill(os.getpid(), signal.SIGKILL)"
    with patch.object(proc, "_CHILD_COMMAND", _child(code)):
        with pytest.raises(proc.ChildJobFailed, match="Global Model Training \\(Walk-Forward\\) process was killed \\(signal 9"):
            proc.run_child_job(JOB)


def test_an_unexpected_exit_code_is_reported(fast_poll):
    with patch.object(proc, "_CHILD_COMMAND", _child("import sys; sys.exit(7)")):
        with pytest.raises(proc.ChildJobFailed, match="Walk-Forward\\) process exited with code 7"):
            proc.run_child_job(JOB)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="VmHWM is read from /proc")
def test_the_finish_line_reports_a_memory_spike_that_ended_before_the_poll(fast_poll, caplog):
    code = (
        "import time\n"
        "blob = bytearray(150 * 1024 * 1024)\n"
        "blob[::4096] = b'x' * len(blob[::4096])\n"
        "del blob\n"
        "time.sleep(0.6)\n"
    )
    with patch.object(proc, "_CHILD_COMMAND", _child(code)), caplog.at_level(logging.INFO):
        proc.run_child_job(JOB)

    finish = next(r.getMessage() for r in caplog.records if "child finished" in r.getMessage())
    assert float(finish.split("peak RSS ")[1].split(" MiB")[0]) >= 150


def test_the_finish_line_says_n_a_when_the_peak_could_not_be_read(fast_poll, caplog):
    with patch.object(proc, "_CHILD_COMMAND", _child("import time; time.sleep(0.3)")), \
            patch.object(proc.memory_helpers, "peak_rss_mib", return_value=None), caplog.at_level(logging.INFO):
        proc.run_child_job(JOB)
    assert any("peak RSS n/a MiB" in r.getMessage() for r in caplog.records)


def test_the_watchdog_kills_a_child_when_available_memory_falls_below_the_floor(fast_poll):
    low = proc.CHILD_JOB_WATCHDOG_MIN_AVAILABLE_MIB - 100
    started = time.monotonic()
    with patch.object(proc, "_CHILD_COMMAND", _child("import time; time.sleep(60)")), \
            patch.object(proc.memory_helpers, "available_mib", return_value=low):
        with pytest.raises(proc.ChildJobFailed, match="memory watchdog"):
            proc.run_child_job(JOB)
    assert time.monotonic() - started < 30


def test_the_watchdog_leaves_a_child_alone_while_memory_is_available(fast_poll):
    plenty = 8 * 1024.0
    with patch.object(proc, "_CHILD_COMMAND", _child("import time; time.sleep(0.4)")), \
            patch.object(proc.memory_helpers, "available_mib", return_value=plenty):
        proc.run_child_job(JOB)


def _stdin(job=JOB, **kwargs):
    return patch.object(proc.sys, "stdin", io.StringIO(json.dumps({"job": job, "kwargs": kwargs})))


def test_child_main_raises_its_oom_score_and_exits_zero_when_the_classifier_finishes():
    opened = mock_open()
    with _stdin(), patch.object(proc, "open", opened, create=True), \
            patch.object(proc.logging, "basicConfig"), \
            patch("ml.ml_training_engine.train_global_ml_model", return_value=True) as classifier, \
            patch("ml.ml_training_engine.train_quantile_models", return_value=True) as quantile:
        assert proc.child_main() == 0

    opened.assert_called_once_with("/proc/self/oom_score_adj", "w")
    opened().write.assert_called_once_with(str(proc.CHILD_JOB_OOM_SCORE_ADJ))
    classifier.assert_called_once()
    quantile.assert_not_called()


def test_child_main_exits_with_the_failure_code_when_the_classifier_fails():
    with _stdin(), patch.object(proc, "open", mock_open(), create=True), \
            patch.object(proc.logging, "basicConfig"), \
            patch("ml.ml_training_engine.train_global_ml_model", return_value=False), \
            patch("ml.ml_training_engine.train_quantile_models", return_value=True) as quantile:
        assert proc.child_main() == proc.EXIT_STEP_FAILED

    quantile.assert_not_called()


@pytest.mark.parametrize("quantile_ok,expected_exit", [(True, 0), (False, proc.EXIT_STEP_FAILED)])
def test_quantile_entry_runs_only_the_quantile_trainer(quantile_ok, expected_exit):
    with _stdin("quantile_model_training"), patch.object(proc, "open", mock_open(), create=True), \
            patch.object(proc.logging, "basicConfig"), \
            patch("ml.ml_training_engine.train_global_ml_model", return_value=True) as classifier, \
            patch("ml.ml_training_engine.train_quantile_models", return_value=quantile_ok) as quantile:
        assert proc.child_main() == expected_exit

    quantile.assert_called_once_with()
    classifier.assert_not_called()


def test_child_main_still_runs_when_the_oom_score_cannot_be_written(caplog):
    with _stdin(), patch.object(proc, "open", side_effect=PermissionError("denied"), create=True), \
            patch.object(proc.logging, "basicConfig"), \
            patch("ml.ml_training_engine.train_global_ml_model", return_value=True), \
            patch("ml.ml_training_engine.train_quantile_models", return_value=True), \
            caplog.at_level(logging.WARNING):
        assert proc.child_main() == 0

    assert any("Could not raise this process's OOM score" in r.getMessage() for r in caplog.records)


def test_each_training_entry_calls_only_its_own_trainer():
    for job, own, other in (
        ("global_model_training", "train_global_ml_model", "train_quantile_models"),
        ("quantile_model_training", "train_quantile_models", "train_global_ml_model"),
    ):
        with patch(f"ml.ml_training_engine.{own}", return_value=True) as mine, \
             patch(f"ml.ml_training_engine.{other}", return_value=True) as theirs:
            assert proc.CHILD_JOBS[job][1]() is True
        mine.assert_called_once_with()
        theirs.assert_not_called()


def test_the_quantile_child_has_its_own_label_and_no_silence_limit():
    label, _, limit = proc.CHILD_JOBS["quantile_model_training"]
    assert label == f"{proc.CHILD_JOBS[JOB][0]}: Quantile Regression"
    assert limit is None


def test_run_ml_training_children_runs_both_children_in_order():
    with patch.object(proc, "run_child_job") as run:
        assert proc.run_ml_training_children() is None
    assert [c.args for c in run.call_args_list] == [("global_model_training",), ("quantile_model_training",)]


def test_run_ml_training_children_still_runs_the_quantile_child_when_the_classifier_fails():
    def run(job):
        if job == "global_model_training":
            raise proc.ChildJobFailed("classifier failed")

    with patch.object(proc, "run_child_job", side_effect=run) as mocked:
        with pytest.raises(proc.ChildJobFailed, match="classifier failed"):
            proc.run_ml_training_children()
    assert [c.args for c in mocked.call_args_list] == [("global_model_training",), ("quantile_model_training",)]


def test_run_ml_training_children_reports_the_quantile_failure_after_a_clean_classifier():
    def run(job):
        if job == "quantile_model_training":
            raise proc.ChildJobFailed("quantile failed")

    with patch.object(proc, "run_child_job", side_effect=run):
        with pytest.raises(proc.ChildJobFailed) as err:
            proc.run_ml_training_children()
    assert str(err.value) == "quantile failed"


def test_run_ml_training_children_joins_both_failure_messages():
    def run(job):
        raise proc.ChildJobFailed(f"{job} failed")

    with patch.object(proc, "run_child_job", side_effect=run):
        with pytest.raises(proc.ChildJobFailed) as err:
            proc.run_ml_training_children()
    assert str(err.value) == "global_model_training failed; quantile_model_training failed"


@pytest.mark.parametrize("steps_ok,expected_exit", [(True, 0), (False, proc.EXIT_STEP_FAILED)])
def test_real_child_command_imports_the_engine_and_maps_the_steps_to_its_exit_code(fast_poll, caplog, steps_ok, expected_exit):
    assert proc._CHILD_COMMAND[:2] == [sys.executable, "-c"]
    assert "job_process.child_main()" in proc._CHILD_COMMAND[2]
    stubbed = (
        "import sys, job_process as m\n"
        "from ml import ml_training_engine as e\n"
        "def step():\n"
        "    e.logger.info('child reached the stubbed steps')\n"
        f"    return {steps_ok}\n"
        "e.train_global_ml_model = step\n"
        "sys.exit(m.child_main())\n"
    )

    with patch.object(proc, "_CHILD_COMMAND", _child(stubbed)), caplog.at_level(logging.INFO):
        if expected_exit:
            with pytest.raises(proc.ChildJobFailed):
                proc.run_child_job(JOB)
        else:
            proc.run_child_job(JOB)
    assert any(r.getMessage() == "child reached the stubbed steps" for r in caplog.records)


def test_real_child_command_receives_its_request_through_stdin(fast_poll):
    stubbed = (
        "import sys, risk.risk_engine as r, job_process as m\n"
        "r.update_all_tail_risks = lambda tickers, scan_type=None, stored_only=False: sys.exit(0 if (tickers, scan_type, stored_only) == (['A', 'B'], 'x', True) else 9)\n"
        "sys.exit(m.child_main())\n"
    )
    with patch.object(proc, "_CHILD_COMMAND", _child(stubbed)):
        proc.run_child_job("tail_risk_scan", tickers=["A", "B"], scan_type="x", stored_only=True)


def test_tail_risk_entry_passes_tickers_and_scan_type_and_exits_zero():
    with _stdin("tail_risk_scan", tickers=["AAPL", "VOD.L"], scan_type="tail_risk_daily"), \
            patch.object(proc, "open", mock_open(), create=True), \
            patch.object(proc.logging, "basicConfig"), \
            patch("risk.risk_engine.update_all_tail_risks") as scan:
        assert proc.child_main() == 0

    scan.assert_called_once_with(["AAPL", "VOD.L"], scan_type="tail_risk_daily", stored_only=False)


def test_tail_risk_entry_passes_stored_only_through():
    with _stdin("tail_risk_scan", tickers=["AAPL"], scan_type="tail_risk_universe", stored_only=True), \
            patch.object(proc, "open", mock_open(), create=True), \
            patch.object(proc.logging, "basicConfig"), \
            patch("risk.risk_engine.update_all_tail_risks") as scan:
        assert proc.child_main() == 0

    scan.assert_called_once_with(["AAPL"], scan_type="tail_risk_universe", stored_only=True)


def test_a_second_child_waits_for_the_running_one_and_never_overlaps(fast_poll, caplog):
    events = []
    first_started = threading.Event()
    real_supervise = proc._supervise

    def tracked(job, label, kwargs, silence_limit=None):
        events.append(("start", job))
        first_started.set()
        try:
            real_supervise(job, label, kwargs, silence_limit)
        finally:
            events.append(("end", job))

    def run(job):
        proc.run_child_job(job)

    with patch.object(proc, "_CHILD_COMMAND", _child("import time; time.sleep(0.6)")), \
            patch.object(proc, "_supervise", tracked), caplog.at_level(logging.INFO):
        one = threading.Thread(target=run, args=("global_model_training",))
        one.start()
        assert first_started.wait(5)
        two = threading.Thread(target=run, args=("tail_risk_scan",))
        two.start()
        one.join(30)
        two.join(30)

    assert events == [
        ("start", "global_model_training"), ("end", "global_model_training"),
        ("start", "tail_risk_scan"), ("end", "tail_risk_scan"),
    ]
    assert any(
        r.getMessage() == "Tail Risk (VaR) Scan child waits for the running Global Model Training (Walk-Forward) child to finish."
        for r in caplog.records
    )
    assert proc._running_label is None


UNIVERSE_JOB = "update_pipeline_universe"


def test_a_silent_child_with_a_silence_limit_is_killed_by_the_hang_monitor(fast_poll):
    started = time.monotonic()
    with patch.object(proc, "_CHILD_COMMAND", _child("import time; time.sleep(60)")):
        with pytest.raises(proc.ChildJobFailed, match="hang monitor: no log output for"):
            proc._supervise(JOB, "Test", {}, silence_limit=0.3)
    assert time.monotonic() - started < 30


def test_a_child_that_keeps_logging_within_the_silence_limit_is_not_killed(fast_poll):
    code = "import time\nfor _ in range(8):\n    print('INFO|x|working', flush=True)\n    time.sleep(0.1)\n"
    with patch.object(proc, "_CHILD_COMMAND", _child(code)):
        proc._supervise(JOB, "Test", {}, silence_limit=0.5)


def test_no_silence_limit_never_kills_a_quiet_child(fast_poll):
    with patch.object(proc, "_CHILD_COMMAND", _child("import time; time.sleep(0.8)")):
        proc._supervise(JOB, "Test", {}, silence_limit=None)


def test_only_the_universe_and_collector_children_have_a_silence_limit():
    limits = {name: spec[2] for name, spec in proc.CHILD_JOBS.items()}
    assert limits == {
        "global_model_training": None,
        "quantile_model_training": None,
        "tail_risk_scan": None,
        UNIVERSE_JOB: proc.CHILD_JOB_SILENCE_KILL_SECONDS,
        "data_source_collector": proc.CHILD_JOB_SILENCE_KILL_SECONDS,
    }


def test_relay_stamps_the_last_output_time_per_line():
    last_output = [0.0]
    proc._relay_child_output(io.StringIO("INFO|x|one\nplain\n"), "Test", last_output)
    assert last_output[0] > 0


def test_child_main_restores_the_job_source_from_the_request():
    request = {"job": "tail_risk_scan", "kwargs": {"tickers": [], "scan_type": None}, "job_source": "scheduled"}
    seen = []
    with patch.object(proc.sys, "stdin", io.StringIO(json.dumps(request))), \
            patch.object(proc, "open", mock_open(), create=True), \
            patch.object(proc.logging, "basicConfig"), \
            patch.object(proc, "set_job_source", side_effect=seen.append), \
            patch("risk.risk_engine.update_all_tail_risks"):
        assert proc.child_main() == 0
    assert seen == ["scheduled"]


def test_supervise_sends_the_current_job_source_in_the_request(fast_poll):
    code = "import sys, json; sys.exit(0 if json.load(sys.stdin)['job_source'] == 'manual' else 9)"
    with patch.object(proc, "_CHILD_COMMAND", _child(code)), patch.object(proc, "current_job_source", return_value="manual"):
        proc._supervise(JOB, "Test", {})


def test_update_universe_entry_runs_the_five_steps_in_order_with_the_pool():
    order = []
    engine = MagicMock()
    engine.get_universe_history_pool.side_effect = lambda: order.append("pool") or ["NVDA", "VOD.L"]
    engine.bulk_download_historical.side_effect = lambda *a, **k: order.append(("download", a, k))
    quant = MagicMock()
    quant.run_all.side_effect = lambda **k: order.append(("quant", k))
    with _stdin(UNIVERSE_JOB), patch.object(proc, "open", mock_open(), create=True), \
            patch.object(proc.logging, "basicConfig"), \
            patch("data_engine.DataEngine", return_value=engine), \
            patch("quant.quant_signals.QuantEngine", return_value=quant), \
            patch("universe.universe_fundamentals_engine.refresh_due_fundamentals",
                  side_effect=lambda: order.append("fundamentals")), \
            patch("universe.reverse_dcf_engine.run_reverse_dcf",
                  side_effect=lambda *a, **k: order.append(("reverse_dcf", a, k))):
        assert proc.child_main() == 0

    assert order == [
        "pool", ("download", ([],), {"universe": ["NVDA", "VOD.L"]}), "fundamentals", ("quant", {"only": {"NVDA", "VOD.L"}}),
        ("reverse_dcf", (), {}),
    ]


def test_a_result_line_reaches_the_caller_and_is_not_relayed_as_a_log_line(fast_poll, caplog):
    code = f"import json; print('INFO|x|working'); print({proc.CHILD_RESULT_PREFIX!r} + json.dumps({{'ran': True, 'n': [1, 2]}}))"
    with patch.object(proc, "_CHILD_COMMAND", _child(code)), caplog.at_level(logging.INFO):
        result = proc._supervise(JOB, "Test", {})
    assert result == {"ran": True, "n": [1, 2]}
    assert "working" in caplog.text and "child-result" not in caplog.text


def test_a_child_without_a_result_line_gives_none(fast_poll):
    with patch.object(proc, "_CHILD_COMMAND", _child("print('INFO|x|done')")):
        assert proc._supervise(JOB, "Test", {}) is None


def test_a_result_line_that_is_not_json_gives_none_and_is_logged(fast_poll, caplog):
    code = f"print({proc.CHILD_RESULT_PREFIX!r} + 'not json')"
    with patch.object(proc, "_CHILD_COMMAND", _child(code)), caplog.at_level(logging.ERROR):
        assert proc._supervise(JOB, "Test", {}) is None
    assert "not valid JSON" in caplog.text


def test_run_child_job_returns_the_supervised_result():
    with patch.object(proc, "_supervise", return_value={"ran": True}):
        assert proc.run_child_job("data_source_collector") == {"ran": True}


def _run_child_main(job, outcome, capsys):
    request = {"job": job, "kwargs": {}, "job_source": None}
    with patch.object(proc.sys, "stdin", io.StringIO(json.dumps(request))), \
            patch.object(proc, "open", mock_open(), create=True), \
            patch.object(proc.logging, "basicConfig"), \
            patch.dict(proc.CHILD_JOBS, {job: ("Test", lambda: outcome, None)}):
        code = proc.child_main()
    return code, capsys.readouterr().out


def test_child_main_writes_a_returned_value_as_one_result_line_and_exits_zero(capsys):
    code, out = _run_child_main("custom_job", {"ran": True, "stopped": None}, capsys)
    lines = [line for line in out.splitlines() if line.startswith(proc.CHILD_RESULT_PREFIX)]
    assert code == 0 and len(lines) == 1
    assert json.loads(lines[0][len(proc.CHILD_RESULT_PREFIX):]) == {"ran": True, "stopped": None}


def test_an_empty_result_still_counts_as_success_and_is_sent(capsys):
    code, out = _run_child_main("custom_job", {}, capsys)
    assert code == 0 and proc.CHILD_RESULT_PREFIX + "{}" in out


@pytest.mark.parametrize("outcome, exit_code", [(True, 0), (False, proc.EXIT_STEP_FAILED), (None, proc.EXIT_STEP_FAILED)])
def test_child_main_keeps_the_boolean_contract_without_a_result_line(outcome, exit_code, capsys):
    code, out = _run_child_main("custom_job", outcome, capsys)
    assert code == exit_code and proc.CHILD_RESULT_PREFIX not in out


def test_the_collector_child_returns_the_counts():
    with patch("data_sources.collector.run_collector", return_value={"ran": True}):
        assert proc._collect_data_sources() == {"ran": True}


def test_child_main_flushes_the_gate_writer_even_when_the_entry_raises():
    request = {"job": "custom_job", "kwargs": {}, "job_source": None}
    with patch.object(proc.sys, "stdin", io.StringIO(json.dumps(request))), \
            patch.object(proc, "open", mock_open(), create=True), \
            patch.object(proc.logging, "basicConfig"), \
            patch.dict(proc.CHILD_JOBS, {"custom_job": ("Test", Mock(side_effect=RuntimeError("boom")), None)}), \
            patch("data_sources.gate.flush") as flushed:
        with pytest.raises(RuntimeError):
            proc.child_main()
    flushed.assert_called_once()


def test_a_childs_queued_gate_records_reach_the_store_before_it_exits():
    from data_sources import gate
    from db import data_sources as store
    stored = []
    request = {"job": "custom_job", "kwargs": {}, "job_source": None}
    entry = lambda: gate.ProviderGate("fixture", cooldown_seconds=1.0).record_call("page", "ok", dataset="x") or True  # noqa: E731
    with patch.object(proc.sys, "stdin", io.StringIO(json.dumps(request))), \
            patch.object(proc, "open", mock_open(), create=True), \
            patch.object(proc.logging, "basicConfig"), \
            patch.dict(proc.CHILD_JOBS, {"custom_job": ("Test", entry, None)}), \
            patch.object(store, "record_call", side_effect=lambda *a: stored.append(a)):
        assert proc.child_main() == 0
        assert len(stored) == 1 and stored[0][1] == "fixture"


def test_the_child_ignores_only_yfinances_bool_inversion_warning():
    text = "Bitwise inversion '~' on bool is deprecated and will be removed in Python 3.16"
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        proc._ignore_known_library_warnings()
        warnings.warn_explicit(text, DeprecationWarning, "history.py", 1534, module="yfinance.scrapers.history")
        warnings.warn_explicit(text, DeprecationWarning, "engine.py", 1, module="quant.engine")
        warnings.warn_explicit("Ticker.news is deprecated", DeprecationWarning, "base.py", 1, module="yfinance.base")
    assert [(str(w.message)[:9], w.filename) for w in caught] == [("Bitwise i", "engine.py"), ("Ticker.ne", "base.py")]


def test_child_main_lowers_its_priority_by_the_child_nice_value(_no_real_nice):
    with _stdin(), patch.object(proc, "open", mock_open(), create=True), \
            patch.object(proc.logging, "basicConfig"), \
            patch("ml.ml_training_engine.train_global_ml_model", return_value=True), \
            patch("ml.ml_training_engine.train_quantile_models", return_value=True):
        assert proc.child_main() == 0
    _no_real_nice.assert_called_once_with(proc.CHILD_JOB_NICE)


def test_supervise_launches_the_child_with_the_thread_library_caps(fast_poll):
    seen = {}
    real_popen = proc.subprocess.Popen

    def spy(*args, **kwargs):
        seen.update(kwargs["env"])
        return real_popen(*args, **kwargs)

    with patch.object(proc, "_CHILD_COMMAND", _child("pass")), \
            patch.object(proc, "thread_library_env", return_value={"OMP_NUM_THREADS": "3", "OPENBLAS_NUM_THREADS": "3", "MKL_NUM_THREADS": "3"}), \
            patch.object(proc.subprocess, "Popen", side_effect=spy):
        proc._supervise(JOB, "Test", {})
    assert seen["OMP_NUM_THREADS"] == "3"
    assert seen["PYTHONUNBUFFERED"] == "1"
