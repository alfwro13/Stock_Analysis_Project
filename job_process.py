import json
import logging
import os
import re
import subprocess
import sys
import threading
import time

import memory_helpers
from config import BASE_DIR
from constants import (
    CHILD_JOB_NICE,
    CHILD_JOB_OOM_SCORE_ADJ,
    CHILD_JOB_SILENCE_KILL_SECONDS,
    CHILD_JOB_WATCHDOG_MIN_AVAILABLE_MIB,
    CHILD_JOB_WATCHDOG_POLL_SECONDS,
)
from helpers.cpu_helpers import thread_library_env
from log_config import SafeFormatter
from notifications.notification_engine import current_job_source, set_job_source
from scheduling.scheduler_manifest import job_label

logger = logging.getLogger(__name__)

EXIT_STEP_FAILED = 3
_CHILD_COMMAND = [sys.executable, "-c", "import sys, job_process; sys.exit(job_process.child_main())"]
_CHILD_LINE_FORMAT = "%(levelname)s|%(name)s|%(message)s"
_CHILD_LINE = re.compile(r"^(DEBUG|INFO|WARNING|ERROR|CRITICAL)\|([^|]*)\|(.*)$")
CHILD_RESULT_PREFIX = "@@child-result@@ "

# Two heavy children side by side can exhaust the host's RAM, so a second one waits for the first.
_child_slot = threading.Lock()
_running_label = None


class ChildJobFailed(RuntimeError):
    """The text is written for the Notifications tab; steps that fail on their own have already notified."""


def _train_classifier() -> bool:
    from ml.ml_training_engine import train_global_ml_model

    return train_global_ml_model()


def _train_quantile_models() -> bool:
    from ml.ml_training_engine import train_quantile_models

    return train_quantile_models()


def _scan_tail_risk(tickers: list, scan_type: str | None, stored_only: bool = False) -> bool:
    from risk.risk_engine import update_all_tail_risks

    update_all_tail_risks(tickers, scan_type=scan_type, stored_only=stored_only)
    return True


def _bring_rows_up_to_date() -> None:
    """The universe's rows left behind by an outage; the steps before this process saw only Portfolio and Watchlist bars."""
    from ml.ml_backfill_engine import add_missed_days, rebuild_replaced_fills, refill_relative_strength

    for step in (rebuild_replaced_fills, add_missed_days, refill_relative_strength):
        try:
            step()
        except Exception:
            logger.exception("Bringing the stored indicator rows up to date failed (%s)", step.__name__)


def _update_universe() -> bool:
    from data_engine import DataEngine
    from quant.quant_signals import QuantEngine
    from universe.reverse_dcf_engine import run_reverse_dcf
    from universe.universe_fundamentals_engine import refresh_due_fundamentals

    data_engine = DataEngine()
    universe_pool = data_engine.get_universe_history_pool()
    data_engine.bulk_download_historical([], universe=universe_pool)
    _bring_rows_up_to_date()
    refresh_due_fundamentals()
    QuantEngine().run_all(only=set(universe_pool))
    run_reverse_dcf()
    return True


def _collect_data_sources() -> dict:
    from data_sources.collector import run_collector

    return run_collector()


def _sweep_fundamentals() -> dict:
    from data_sources.fundamentals_sweep import run_sweep

    return run_sweep()


def _build_candidate_returns() -> dict:
    from risk.candidate_returns_engine import build_candidate_returns

    return build_candidate_returns()


# Entry points import their engines inside the child, so the web process never loads those stacks for them.
# Third field: seconds without a log line after which the child counts as hung and is killed (None: no limit).
# An entry returns True/False (success/failure, no result) or a JSON-serialisable result, which counts as success and reaches the caller of run_child_job.
CHILD_JOBS = {
    "global_model_training": (job_label("ml_training_job"), _train_classifier, None),
    "quantile_model_training": (f"{job_label('ml_training_job')}: Quantile Regression", _train_quantile_models, None),
    "tail_risk_scan": ("Tail Risk (VaR) Scan", _scan_tail_risk, None),
    "update_pipeline_universe": (job_label("quant_analysis_job"), _update_universe, CHILD_JOB_SILENCE_KILL_SECONDS),
    "data_source_collector": (job_label("data_source_collector_job"), _collect_data_sources, CHILD_JOB_SILENCE_KILL_SECONDS),
    "weekly_us_fundamentals": (job_label("weekly_us_fundamentals_job"), _sweep_fundamentals, CHILD_JOB_SILENCE_KILL_SECONDS),
    "candidate_returns": (job_label("candidate_returns_job"), _build_candidate_returns, CHILD_JOB_SILENCE_KILL_SECONDS),
}


def _relay_child_output(stream, label: str, last_output: list, result: list | None = None) -> None:
    for raw in stream:
        last_output[0] = time.monotonic()
        line = raw.rstrip("\r\n")
        if line.startswith(CHILD_RESULT_PREFIX):
            if result is not None:
                try:
                    result[:] = [json.loads(line[len(CHILD_RESULT_PREFIX):])]
                except ValueError:
                    logger.error("%s child sent a result that is not valid JSON.", label)
            continue
        match = _CHILD_LINE.match(line)
        if match:
            level, name, message = match.groups()
            logging.getLogger(name).log(logging.getLevelName(level), "%s", message)
        elif line:
            logger.info("%s child: %s", label, line)


def _mib_text(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.0f}"


def _failure_reason(label: str, returncode: int, killed_by_watchdog: str | None) -> str:
    if killed_by_watchdog:
        return killed_by_watchdog
    if returncode == EXIT_STEP_FAILED:
        return f"a step of {label} did not finish (see the Error notifications above and app.log)"
    if returncode == -9:
        return f"the {label} process was killed (signal 9, usually the kernel's out-of-memory killer)"
    if returncode < 0:
        return f"the {label} process was killed by signal {-returncode}"
    return f"the {label} process exited with code {returncode}"


def run_child_job(job: str, **kwargs):
    """Runs a CHILD_JOBS entry in a fresh interpreter so its memory goes back to the OS and a kill cannot take the web server down; returns the entry's result, None when it returned none."""
    global _running_label
    label, _entry, silence_limit = CHILD_JOBS[job]
    if not _child_slot.acquire(blocking=False):
        logger.info("%s child waits for the running %s child to finish.", label, _running_label)
        _child_slot.acquire()
    _running_label = label
    try:
        return _supervise(job, label, kwargs, silence_limit)
    finally:
        _running_label = None
        _child_slot.release()


def run_ml_training_children() -> None:
    """The quantile models train in a second child: freed classifier heap is not returned to the OS, so reloading the history on top of it ran the host out of RAM. Both run even if one fails."""
    failures = []
    for job in ("global_model_training", "quantile_model_training"):
        try:
            run_child_job(job)
        except ChildJobFailed as e:
            failures.append(str(e))
    if failures:
        raise ChildJobFailed("; ".join(failures))


def _supervise(job: str, label: str, kwargs: dict, silence_limit: int | None = None):
    started = time.monotonic()
    last_output = [started]
    result: list = []
    process = subprocess.Popen(
        _CHILD_COMMAND,
        cwd=BASE_DIR,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, **thread_library_env(), "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"},
    )
    relay = threading.Thread(target=_relay_child_output, args=(process.stdout, label, last_output, result), name="child-job-log-relay", daemon=True)
    relay.start()
    logger.info("%s child started (pid %d).", label, process.pid)
    try:
        process.stdin.write(json.dumps({"job": job, "kwargs": kwargs, "job_source": current_job_source()}))
        process.stdin.close()
    except BrokenPipeError:
        pass  # the child died before reading its request; its exit code below says why

    peak_rss_mib = None
    lowest_available_mib = float("inf")
    killed_by_watchdog = None
    try:
        while True:
            try:
                returncode = process.wait(timeout=CHILD_JOB_WATCHDOG_POLL_SECONDS)
                break
            except subprocess.TimeoutExpired:
                pass
            available_mib = memory_helpers.available_mib()
            lowest_available_mib = min(lowest_available_mib, available_mib)
            peak_rss_mib = memory_helpers.peak_rss_mib(process.pid) or peak_rss_mib
            if available_mib < CHILD_JOB_WATCHDOG_MIN_AVAILABLE_MIB and killed_by_watchdog is None:
                killed_by_watchdog = (
                    f"stopped by the memory watchdog: only {available_mib:.0f} MiB RAM available "
                    f"(minimum {CHILD_JOB_WATCHDOG_MIN_AVAILABLE_MIB} MiB)"
                )
                logger.error("%s child killed: %s; its peak RSS was %s MiB.", label, killed_by_watchdog, _mib_text(peak_rss_mib))
                process.kill()
            silent_for = time.monotonic() - last_output[0]
            if silence_limit is not None and silent_for > silence_limit and killed_by_watchdog is None:
                killed_by_watchdog = f"stopped by the hang monitor: no log output for {silent_for / 60:.0f} minutes (limit {silence_limit / 60:.0f} minutes)"
                logger.error("%s child killed: %s.", label, killed_by_watchdog)
                process.kill()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    relay.join(timeout=5)

    logger.info(
        "%s child finished: exit code %d after %.0f s, peak RSS %s MiB, lowest available RAM %s MiB.",
        label, returncode, time.monotonic() - started, _mib_text(peak_rss_mib),
        _mib_text(None if lowest_available_mib == float("inf") else lowest_available_mib),
    )
    if returncode != 0:
        raise ChildJobFailed(_failure_reason(label, returncode, killed_by_watchdog))
    return result[0] if result else None


def child_main() -> int:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(SafeFormatter(_CHILD_LINE_FORMAT))
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    try:
        with open("/proc/self/oom_score_adj", "w") as score:
            score.write(str(CHILD_JOB_OOM_SCORE_ADJ))
    except OSError as e:
        logger.warning("Could not raise this process's OOM score: %s", e)
    os.nice(CHILD_JOB_NICE)
    memory_helpers.set_huge_pages(True)  # the server turns them off and children inherit that; a one-job child returns everything at exit and only gets slower without them

    request = json.load(sys.stdin)
    set_job_source(request.get("job_source"))
    entry = CHILD_JOBS[request["job"]][1]
    try:
        outcome = entry(**request["kwargs"])
    finally:
        from data_sources import gate

        gate.flush()  # call log, cooldown and success records are queued to a daemon writer thread that dies with this process
    if isinstance(outcome, bool) or outcome is None:
        return 0 if outcome else EXIT_STEP_FAILED
    # A leading newline keeps the tagged line apart from a log line another thread left unterminated.
    sys.stdout.write("\n" + CHILD_RESULT_PREFIX + json.dumps(outcome) + "\n")
    sys.stdout.flush()
    return 0
