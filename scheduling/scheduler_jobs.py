import logging
import threading as _threading
from datetime import datetime, timedelta, timezone

import memory_helpers
import time_engine
from apscheduler.triggers.combining import OrTrigger
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from accounts.account_reminders_engine import create_due_reminder, reminder_job_display_name
from accounts.accounts_engine import held_tickers_lightweight, refresh_all_trading_performance_caches, resnapshot_account, snapshot_all_accounts, tickers_needing_refresh
from ops.backup_engine import run_backup
from config import load_config
from constants import MACRO_HIGH_IMPACT
from data_engine import DataEngine
from data_sources.providers import check_overdue
from db.database import get_account, get_connection, get_latest_price, get_ml_inference_tickers, get_universe_tickers, write_or_defer
from db.helpers import get_ticker_currency_map
from alerts.earnings_engine import run_earnings_alert
from alerts.insider_engine import run_insider_alert
from alerts.analyst_engine import run_analyst_alert
from risk.earnings_vol_engine import backfill_earnings_drift_outcomes, format_failure_reasons, log_near_earnings_predictions, run_earnings_vol_scan
from markets.market_pulse_write import clear_stale_extended_quotes, fetch_and_save_pulse
from markets.market_session_helpers import is_quote_settled
from accounts.freetrade_engine import enrich_freetrade_instruments, sync_freetrade_universe
from accounts.ghostfolio_sync import GhostfolioSyncEngine
from news.huggingface_engine import update_all_sentiment, run_central_bank_nlp_alert
from alerts.intraday_bottom_engine import MCP_ACTIVATED_BY, IntradayBottomEngine
from alerts.intraday_orchestrator import IntradayOrchestrator
from macro.macro_actuals_engine import fill_released_actuals
from macro.macro_calendar_engine import update_macro_calendar
from macro.macro_data_engine import update_macro_indicators
from ops.maintenance_engine import MaintenanceEngine
from notifications.notification_engine import clear_job_source, current_job_source, notify, set_job_source
from accounts.portfolio_metrics_engine import queue_portfolio_totals_refresh
from ml.ml_backfill_engine import ROUTINE_BACKFILL_SCAN_TYPE, run_historical_backfill
from ml.ml_inference_engine import alert_unscored_holdings, update_daily_ml_predictions, score_quantile_predictions
from job_process import ChildJobFailed, run_child_job, run_ml_training_children
from quant.quant_engine import run_daily_quant_scan
from quant.quant_signals import QuantEngine
from news.sentiment_engine import run_nextcloud_alert
from ops.system_check_engine import run_system_checks
from macro.treasury_auction_engine import check_auction_results
from accounts.treasury_bill_engine import sweep_matured_bills
from universe.universe_deep_sync_engine import run_universe_deep_sync
from universe.universe_engine import update_market_universe
from risk.xray_engine import run_xray_precompute
from scheduling.scheduler_manifest import job_label
from utils import safe_ticker_filename

logger = logging.getLogger(__name__)


def resume_interrupted_scans() -> None:
    """Called once on startup; re-fires any scan that was IN_PROGRESS when the server last shut down."""
    today_str = datetime.now(timezone.utc).strftime('%Y-%m-%d')

    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT scan_type, status FROM quant_scan_states WHERE scan_date = ?",
            (today_str,)
        )
        today_states = {row['scan_type']: row['status'] for row in cursor.fetchall()}

        cursor.execute(
            "SELECT 1 FROM quant_scan_states WHERE scan_type = 'ml_backfill' AND status = 'IN_PROGRESS' "
            "ORDER BY scan_date DESC LIMIT 1"
        )
        standalone_ml_in_progress = cursor.fetchone() is not None

        # A marker from today stays the routine's after it is closed: a declined resume or a failed scan step leaves the scan row IN_PROGRESS.
        cursor.execute(
            "SELECT 1 FROM quant_scan_states WHERE scan_type = ? AND (status = 'IN_PROGRESS' OR scan_date LIKE ?)",
            (UNIVERSE_ROUTINE_MARKER, f"{today_str}%")
        )
        scan_belongs_to_routine = cursor.fetchone() is not None
    finally:
        if conn:
            conn.close()

    _deep_sync_keys = {'deep_sync_s1', 'deep_sync_s4', 'deep_sync_s5', 'universe_deep_sync'}
    deep_sync_active = any(k in today_states for k in _deep_sync_keys)
    deep_sync_complete = today_states.get('deep_sync_s5') == 'COMPLETED'
    deep_sync_resumes = deep_sync_active and not deep_sync_complete

    dispatched = False

    if deep_sync_resumes:
        logger.info("Startup: detected interrupted Universe Deep Sync — resuming immediately.")
        log_sched_notification("Info", f"Resuming interrupted {job_label('universe_deep_sync_job')} after restart.")
        _threading.Thread(target=_run_tracked_job, args=("universe_deep_sync_job", "scheduled", run_universe_deep_sync_job), daemon=True).start()
        dispatched = True

    if today_states.get('daily') == 'IN_PROGRESS':
        logger.info("Startup: detected interrupted Overnight Quant Scan — resuming immediately.")
        log_sched_notification("Info", f"Resuming interrupted {job_label('overnight_quant_scan_job')} after restart.")
        _threading.Thread(target=_run_tracked_job, args=("overnight_quant_scan_job", "scheduled", run_overnight_quant_scan), daemon=True).start()
        dispatched = True

    if resume_interrupted_weekend_universe_routine():
        dispatched = True

    # A scan that was a step of the routine is left to the routine's own check.
    if today_states.get('universe') == 'IN_PROGRESS' and not scan_belongs_to_routine:
        logger.info("Startup: detected interrupted manual Universe Quant Scan — resuming immediately.")
        log_sched_notification("Info", f"Resuming interrupted {job_label(UNIVERSE_ROUTINE_JOB_ID)} (Quant Scan step) after restart.")
        _threading.Thread(target=_run_tracked_job, args=(UNIVERSE_ROUTINE_JOB_ID, "manual", run_universe_quant_scan), daemon=True).start()
        dispatched = True

    if standalone_ml_in_progress and not deep_sync_active:
        logger.info("Startup: detected interrupted ML Backfill — starting it again.")
        log_sched_notification("Info", f"Starting the interrupted {job_label('ml_backfill_job')} again.")
        _threading.Thread(target=_run_tracked_job, args=("ml_backfill_job", "scheduled", run_ml_backfill), daemon=True).start()
        dispatched = True

    # An interrupted daily Quant Scan or Deep Sync runs its Tail Risk scan itself when it resumes; the universe Quant Scan never runs one.
    if today_states.get('daily') != 'IN_PROGRESS' and today_states.get('tail_risk_daily') == 'IN_PROGRESS':
        logger.info("Startup: detected interrupted Tail Risk (daily) — resuming immediately.")
        log_sched_notification("Info", "Resuming interrupted Tail Risk (daily) scan after restart.")
        def _run_daily_tr():
            run_tail_risk_scan(DataEngine().get_all_tickers(), scan_type='tail_risk_daily')
        _threading.Thread(target=_run_daily_tr, daemon=True).start()
        dispatched = True

    if not deep_sync_resumes and today_states.get('tail_risk_universe') == 'IN_PROGRESS':
        logger.info("Startup: detected interrupted Tail Risk (universe) — resuming immediately.")
        log_sched_notification("Info", "Resuming interrupted Tail Risk (universe) scan after restart.")
        def _run_universe_tr():
            run_tail_risk_scan(get_universe_tickers(), scan_type='tail_risk_universe', stored_only=True)
        _threading.Thread(target=_run_universe_tr, daemon=True).start()
        dispatched = True

    if not dispatched:
        logger.info("Startup resume check: no interrupted scans found.")


UNIVERSE_ROUTINE_JOB_ID = "universe_routine_job"
UNIVERSE_ROUTINE_MARKER = "universe_routine"
# Sunday 18:00 user-local leaves the full-restart sentiment step hours to finish before Monday's 01:30 ML Inference.
UNIVERSE_ROUTINE_RESUME_CUTOFF_WEEKDAY = 6
UNIVERSE_ROUTINE_RESUME_CUTOFF_HOUR = 18


def _start_universe_routine_marker() -> None:
    """Records the routine as running in quant_scan_states; an existing IN_PROGRESS marker (a resumed run) is kept so the resume window stays anchored to the original start."""
    started = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    def write():
        conn = None
        try:
            conn = get_connection()
            has_marker = conn.execute(
                "SELECT 1 FROM quant_scan_states WHERE scan_type = ? AND status = 'IN_PROGRESS'", (UNIVERSE_ROUTINE_MARKER,)
            ).fetchone()
            if not has_marker:
                conn.execute(
                    "INSERT OR REPLACE INTO quant_scan_states (scan_date, scan_type, last_processed_ticker, status) VALUES (?, ?, '', 'IN_PROGRESS')",
                    (started, UNIVERSE_ROUTINE_MARKER),
                )
                conn.commit()
        finally:
            if conn:
                conn.close()

    try:
        write_or_defer("Weekend Universe Routine start marker", write)
    except Exception as e:
        logger.error("Could not record the Weekend Universe Routine start marker: %s", e)


def _finish_universe_routine_marker() -> None:
    def write():
        conn = None
        try:
            conn = get_connection()
            conn.execute(
                "UPDATE quant_scan_states SET status = 'COMPLETED' WHERE scan_type = ? AND status = 'IN_PROGRESS'",
                (UNIVERSE_ROUTINE_MARKER,),
            )
            conn.commit()
        finally:
            if conn:
                conn.close()

    try:
        write_or_defer("Weekend Universe Routine finish marker", write)
    except Exception as e:
        logger.error("Could not clear the Weekend Universe Routine start marker: %s", e)


def _universe_routine_resume_cutoff(started_utc: datetime):
    """Sunday 18:00 user-local of the weekend the run started on; None when it started on a weekday."""
    started_local = time_engine.to_local(started_utc)
    if started_local.weekday() < 5:
        return None
    sunday = started_local.date() + timedelta(days=UNIVERSE_ROUTINE_RESUME_CUTOFF_WEEKDAY - started_local.weekday())
    return datetime.combine(sunday, datetime.min.time(), tzinfo=started_local.tzinfo).replace(hour=UNIVERSE_ROUTINE_RESUME_CUTOFF_HOUR)


def resume_interrupted_weekend_universe_routine(now: datetime | None = None) -> bool:
    """Re-queues the Weekend Universe Routine when a restart interrupted it on the current weekend (until Sunday 18:00 user-local); an older interruption is recorded as an error run in the run history. Returns True when a resume was started."""
    now = now or datetime.now(timezone.utc)

    conn = None
    try:
        conn = get_connection()
        marker = conn.execute(
            "SELECT scan_date FROM quant_scan_states WHERE scan_type = ? AND status = 'IN_PROGRESS' ORDER BY scan_date DESC LIMIT 1",
            (UNIVERSE_ROUTINE_MARKER,),
        ).fetchone()
    finally:
        if conn:
            conn.close()
    if marker is None:
        return False
    if is_job_running(UNIVERSE_ROUTINE_JOB_ID):
        return False

    started = time_engine.parse_stored_utc(marker["scan_date"])
    cutoff = _universe_routine_resume_cutoff(started) if started else None
    if cutoff is not None and time_engine.to_local(now) < cutoff:
        logger.info("Startup: detected interrupted Weekend Universe Routine — resuming immediately.")
        log_sched_notification("Info", f"Resuming interrupted {job_label('universe_routine_job')} after restart.")
        _threading.Thread(
            target=_run_tracked_job, args=(UNIVERSE_ROUTINE_JOB_ID, "scheduled", run_weekend_universe_routine), daemon=True
        ).start()
        return True

    detail = "Interrupted by a restart; not resumed because the weekend resume window had passed."
    if started:
        stamp = started.strftime("%Y-%m-%d %H:%M:%S")
        _record_job_duration(UNIVERSE_ROUTINE_JOB_ID, stamp, stamp, 0.0, "error", "scheduled", detail)
    logger.warning("Startup: Weekend Universe Routine started %s was interrupted by a restart and is not resumed.", marker["scan_date"])
    log_sched_notification("Warning", f"{job_label(UNIVERSE_ROUTINE_JOB_ID)} was interrupted by a restart and is not resumed; the next scheduled run starts it again.")
    _finish_universe_routine_marker()
    return False


def trigger_sentiment_report():
    try:
        success, message = run_nextcloud_alert()
        if not success:
            log_sched_notification("Error", f"{job_label('market_sentiment_job')} failed: {message}")
    finally:
        record_job_run('market_sentiment_job')

def run_intraday_orchestrator():
    try:
        IntradayOrchestrator().run()
    finally:
        record_job_run('intraday_orchestrator_job')

def run_maintenance_engine():
    try:
        MaintenanceEngine().run()
    finally:
        record_job_run('maintenance_job')

def run_backup_job():
    name = job_label("backup_job")
    _mark_job_started(name)
    try:
        run_backup(trigger_type="scheduled")
    finally:
        _mark_job_done(name)
        record_job_run('backup_job')

def run_account_value_snapshot(scheduled: bool = True):
    try:
        written = snapshot_all_accounts(scheduled=scheduled)
        # Otherwise account_performance_cache stays frozen at ~21:59 UTC's numbers until the
        # 07:00 UTC cron window reopens — HA polls that happen overnight (once no longer gated
        # on market hours) would see a stale figure until the next trading day is well underway.
        # DB/cache-only: reads whatever prices are already cached, no live Yahoo call.
        refresh_all_trading_performance_caches()
        # The snapshot rows invalidated the cached portfolio totals; recompute now so the next Home Assistant poll is a hit.
        queue_portfolio_totals_refresh()
        notify("account_value_snapshot_status", "Success",
               f"Account Value Snapshot completed: {written} account(s) updated.", level="info")
    except Exception as e:
        notify("account_value_snapshot_status", "Error",
               f"Account Value Snapshot failed: {e}", level="error")
        raise
    finally:
        record_job_run('account_value_snapshot_job')

def run_account_performance_refresh_job():
    """Runs every minute during market hours (DB-only, no Yahoo calls) so account-detail period
    returns stay close to live rather than only updating on the slower Crash/Moonshot scan tick.
    Silent on success like the Dip Radar scan — errors only, to avoid flooding the notification feed."""
    try:
        refresh_all_trading_performance_caches()
    except Exception as e:
        log_sched_notification("Error", f"Account Performance Refresh failed: {e}")
    finally:
        record_job_run('account_performance_refresh_job')

def run_extended_hours_quote_refresh():
    """Clears every row's previous-session pre/post quote after a regular open, then refreshes the pre/post quote of held tickers in an extended session, which no page load or poll does on a schedule; silent on success like the Dip Radar scan."""
    try:
        clear_stale_extended_quotes()
        refresh_rate = int(load_config().get("UI_PREFERENCES", {}).get("REFRESH_RATE", 60))
        stale = tickers_needing_refresh(held_tickers_lightweight(), refresh_rate, extended_hours_only=True)
        if stale:
            fetch_and_save_pulse(stale)
    except Exception as e:
        log_sched_notification("Error", f"{job_label('extended_hours_quote_refresh_job')} failed: {e}")
    finally:
        record_job_run('extended_hours_quote_refresh_job')

def run_memory_telemetry_job():
    """Writes one process-memory line to app.log every MEMORY_SAMPLE_INTERVAL_MINUTES and refreezes long-lived objects when due; silent on success like the Dip Radar scan."""
    try:
        memory_helpers.log_sample("periodic")
        memory_helpers.refreeze_if_due()
    except Exception as e:
        log_sched_notification("Error", f"Process Memory Telemetry failed: {e}")
    finally:
        record_job_run('memory_telemetry_job')

def run_mcp_pairing_window_check(armed_until: str):
    from mcp_server.oauth import check_pairing_window  # mcp_server imports scheduling.scheduler_engine, which imports this module

    try:
        check_pairing_window(armed_until)
    except Exception as e:
        log_sched_notification("Error", f"MCP Pairing Window Check failed: {e}")
    finally:
        record_job_run('mcp_pairing_window_check_job')

def run_scheduled_dependency_update():
    """Pulls the update held back for the models, then reinstalls and restarts through the Settings pull path; a running job moves it back by SCHEDULED_UPDATE_RETRY_SEC."""
    import asyncio
    import json

    from fastapi import BackgroundTasks

    from api.routes_system import git_pull_update  # api imports scheduling.scheduler_engine, which imports this module
    from constants import SCHEDULED_UPDATE_RETRY_SEC
    from ops import dependency_update
    from scheduling.scheduler_engine import jobs_blocking_restart

    plan = dependency_update.pending()
    if plan is None:
        return
    tasks = BackgroundTasks()
    try:
        active = jobs_blocking_restart()
        if active:
            retry_at = datetime.now(timezone.utc) + timedelta(seconds=SCHEDULED_UPDATE_RETRY_SEC)
            dependency_update.schedule(plan["changes"], retry_at)
            logger.info("Scheduled Dependency Update waits for %s; trying again at %s UTC.", ", ".join(active), retry_at.strftime("%H:%M"))
            return
        response = git_pull_update(tasks, apply_now=True)
        body = json.loads(response.body)
        if response.status_code != 200:
            start = dependency_update.schedule(plan["changes"])
            log_sched_notification("Error", f"Scheduled Dependency Update could not pull ({dependency_update.describe(plan['changes'])}); planned again for {time_engine.fmt_datetime(start)}.")
            return
        if not body.get("restarting"):
            log_sched_notification("Warning", f"Scheduled Dependency Update pulled {dependency_update.describe(plan['changes'])} but did not restart: {body.get('message', '')}")
            return
        log_sched_notification("Scheduler", f"Scheduled Dependency Update pulled {dependency_update.describe(plan['changes'])}; reinstalling dependencies and restarting, then retraining the models.")
    finally:
        record_job_run('scheduled_dependency_update_job')
    asyncio.run(tasks())

def run_treasury_bill_maturity_sweep():
    try:
        result = sweep_matured_bills()
        message = f"UK Treasury Bill Maturity Sweep completed: {result['matured']} bill(s) closed"
        message += f", {result['reminders']} reinvest reminder(s) sent." if result['reminders'] else "."
        notify("treasury_bill_maturity_status", "Success", message, level="info")
    except Exception as e:
        notify("treasury_bill_maturity_status", "Error",
               f"UK Treasury Bill Maturity Sweep failed: {e}", level="error")
        raise
    finally:
        record_job_run('treasury_bill_maturity_sweep_job')

def run_earnings_alert_job():
    try:
        run_earnings_alert()
    finally:
        record_job_run('earnings_alert_job')

def run_insider_alert_job():
    try:
        run_insider_alert()
    finally:
        record_job_run('insider_alert_job')

def run_analyst_alert_job():
    try:
        run_analyst_alert()
    finally:
        record_job_run('analyst_alert_job')

def market_stress_alert_text(stress: dict) -> str:
    # tnx_change is stored in percentage points (a stress-model input); the alert shows basis points
    feats = stress.get("features", {})
    return (
        f"MARKET STRESS ALERT: Multivariate anomaly score {stress['score']:.2f}/1.00 "
        f"— systemic conditions are statistically abnormal. "
        f"VIX: {feats.get('vix_level', 0):.1f} | "
        f"SPY: {feats.get('spy_return', 0):+.2f}% | "
        f"HYG: {feats.get('hyg_return', 0):+.2f}% | "
        f"10Y Δ: {feats.get('tnx_change', 0) * 100:+.1f} bp | {stress['date']}"
    )


class _BackgroundStep(_threading.Thread):
    """Runs fn on its own thread under the caller's job source; `error` holds what fn raised once the thread is joined."""

    def __init__(self, fn, *args):
        super().__init__(daemon=True)
        self._fn, self._args = fn, args
        self._source = current_job_source()
        self.error = None

    def run(self):
        set_job_source(self._source)
        try:
            self._fn(*self._args)
        except BaseException as e:
            self.error = e
        finally:
            clear_job_source()


def run_update_pipeline():
    universe_refreshed = False
    _mark_job_started(job_label("quant_analysis_job"))
    try:
        log_sched_notification("Scheduler", f"Started {job_label('quant_analysis_job')}...")
        logger.info("Background update initiated.")
        data_engine = DataEngine()
        data_engine.update_all_data(drip_feed=False)
        from macro.regime_engine import calculate_systemic_macro_threat, calculate_market_regime
        calculate_systemic_macro_threat()
        regime_result = calculate_market_regime()
        pool = frozenset(data_engine.get_universe_history_pool())
        # The universe tail is CPU-heavy for over an hour; in the web process it starves request threads, so it is a child process.
        # It scans only the pool, which holds no nightly ticker, so it never reads the fundamentals dumps the drip-feed writes.
        child = _BackgroundStep(run_child_job, "update_pipeline_universe")
        child.start()
        try:
            data_engine.drip_feed_fundamentals(data_engine.get_all_tickers())
            QuantEngine().run_all(exclude=pool)
            from universe.universe_fundamentals_engine import sync_etf_holdings_cache
            sync_etf_holdings_cache(data_engine.get_all_tickers())
            logger.info("Background update complete.")
            log_sched_notification("Success", f"{job_label('quant_analysis_job')} completed successfully.")

            # Fire Nextcloud alert when HMM regime transitions to a new state
            hmm = (regime_result or {}).get("hmm", {})
            if (
                hmm
                and hmm.get("state") is not None
                and hmm.get("previous_state") is not None
                and hmm["state"] != hmm["previous_state"]
            ):
                msg = (
                    f"HMM REGIME CHANGE: {hmm['previous_label']} → {hmm['label']} "
                    f"(confidence: {hmm['probability']:.0%}) | {hmm['date']}"
                )
                orch = IntradayOrchestrator()
                conn_alert = None
                try:
                    conn_alert = get_connection()
                    if not orch._evaluate_alert_gate("HMM", "SPY", None, f"REGIME_{hmm['label']}", conn_alert):
                        notify("hmm_regime_alert", "HMM Regime", msg, conn=conn_alert)
                        orch.record_alert_fired("HMM", "SPY", None, f"REGIME_{hmm['label']}", conn_alert)
                except Exception as _e:
                    logger.error("HMM alert gate error: %s", _e)
                finally:
                    if conn_alert:
                        conn_alert.close()

            # Fire notification when market stress IF detects sustained systemic anomaly
            stress = (regime_result or {}).get("market_stress", {})
            if stress and stress.get("alert"):
                msg = market_stress_alert_text(stress)
                orch = IntradayOrchestrator()
                conn_alert = None
                try:
                    conn_alert = get_connection()
                    if not orch._evaluate_alert_gate("MarketStress", "MARKET", None, "STRESS_ELEVATED", conn_alert):
                        notify("market_stress_alert", "Market Stress", msg, conn=conn_alert)
                        orch.record_alert_fired("MarketStress", "MARKET", None, "STRESS_ELEVATED", conn_alert)
                except Exception as _e:
                    logger.error("Market stress alert gate error: %s", _e)
                finally:
                    if conn_alert:
                        conn_alert.close()
        except BaseException:
            child.join()
            if child.error is not None:
                logger.error("The universe child also failed: %s", child.error)
            raise
        child.join()
        if child.error is not None:
            raise child.error
        universe_refreshed = True
        from universe.universe_fundamentals_engine import refresh_universe_market_caps
        try:
            refresh_universe_market_caps()
        except Exception:
            logger.exception("Universe market cap refresh failed; the stored values stay.")

    except Exception as e:
        log_sched_notification("Error", f"{job_label('quant_analysis_job')} failed: {e}")
    finally:
        _mark_job_done(job_label("quant_analysis_job"))
        record_job_run('quant_analysis_job')

    if universe_refreshed:
        chain_after_run(_run_chained_sector_relative_momentum)


def _run_chained_sector_relative_momentum(trigger_source: str):
    if not load_config().get("SCHEDULING", {}).get("SECTOR_RELATIVE_MOMENTUM", {}).get("ENABLED", False):
        return
    if is_job_running("sector_relative_momentum_job"):
        logger.info("Sector-Relative Momentum is already running; the chained run is skipped.")
        return
    _run_tracked_job("sector_relative_momentum_job", trigger_source, run_sector_relative_momentum_job)

def run_ghostfolio_sync():
    _mark_job_started(job_label("ghostfolio_sync_job"))
    try:
        log_sched_notification("Scheduler", "Started Ghostfolio Sync...")
        sync_engine = GhostfolioSyncEngine()
        sync_engine.run_full_sync()
        log_sched_notification("Success", "Ghostfolio Sync completed successfully.")
    except Exception as e:
        log_sched_notification("Error", f"Ghostfolio Sync failed: {e}")
    finally:
        _mark_job_done(job_label("ghostfolio_sync_job"))
        record_job_run('ghostfolio_sync_job')

def run_freetrade_sync():
    _mark_job_started(job_label("freetrade_sync_job"))
    result = None
    try:
        log_sched_notification("Scheduler", f"Started {job_label('freetrade_sync_job')}...")
        result = sync_freetrade_universe()
        log_sched_notification(
            "Success",
            f"{job_label('freetrade_sync_job')} completed: {result['listed']} instruments listed, {result['new']} newly listed.",
        )
    except Exception as e:
        logger.error("Freetrade Sync Failed: %s", e)
        log_sched_notification("Error", f"{job_label('freetrade_sync_job')} failed: {e}")
    finally:
        _mark_job_done(job_label("freetrade_sync_job"))
        record_job_run('freetrade_sync_job')
    if result and load_config().get("SCHEDULING", {}).get("FREETRADE_SYNC", {}).get("ENRICH_ENABLED"):
        start_freetrade_enrichment(result["pages"])


_freetrade_enrichment_state_lock = _threading.Lock()
_freetrade_enrichment_running = False


def start_freetrade_enrichment(pages=None) -> bool:
    """Starts Freetrade Data Enrichment on its own daemon thread outside Active Jobs, so its hours of paced
    page requests never hold back a restart; False when a run is already going."""
    global _freetrade_enrichment_running
    with _freetrade_enrichment_state_lock:
        if _freetrade_enrichment_running:
            return False
        _freetrade_enrichment_running = True
    _threading.Thread(
        target=run_freetrade_enrichment, args=(pages,), name="freetrade-enrichment", daemon=True,
    ).start()
    return True


def freetrade_enrichment_running() -> bool:
    with _freetrade_enrichment_state_lock:
        return _freetrade_enrichment_running


def run_freetrade_enrichment(pages=None):
    global _freetrade_enrichment_running
    set_job_source("freetrade_enrichment_source")
    try:
        summary = enrich_freetrade_instruments(pages)
        if summary["stopped"]:
            log_sched_notification(
                "Warning",
                f"Freetrade Data Enrichment stopped early ({summary['stopped']}) after enriching "
                f"{summary['enriched']} and resolving {summary['resolved']} EU instruments of {summary['queued']}; "
                "the rest wait for the next run.",
            )
        if summary["unresolved"]:
            log_sched_notification(
                "Info",
                f"Freetrade Data Enrichment found no exact Yahoo match for {summary['unresolved']} EU instruments; they are not "
                "flagged as tradable until you map them in Settings → Freetrade Broker Integration.",
            )
    except Exception as e:
        logger.error("Freetrade Data Enrichment failed: %s", e)
        log_sched_notification("Error", f"Freetrade Data Enrichment failed: {e}")
    finally:
        clear_job_source()
        record_job_run("freetrade_enrichment_source")
        with _freetrade_enrichment_state_lock:
            _freetrade_enrichment_running = False

def run_sentiment_scan():
    _mark_job_started(job_label("sentiment_scan_job"))
    try:
        log_sched_notification("Scheduler", f"Started {job_label('sentiment_scan_job')}...")
        logger.info("Sentiment scan initiated.")
        engine = DataEngine()
        all_tickers = engine.get_all_tickers()
        update_all_sentiment(all_tickers)
        logger.info("Sentiment scan complete.")
        log_sched_notification("Success", f"{job_label('sentiment_scan_job')} completed successfully.")
    except Exception as e:
        logger.error("Sentiment Scan Failed: %s", e)
        log_sched_notification("Error", f"{job_label('sentiment_scan_job')} failed: {e}")
    finally:
        _mark_job_done(job_label("sentiment_scan_job"))
        record_job_run('sentiment_scan_job')

def run_tail_risk_scan(tickers: list, scan_type: str | None = None, *, stored_only: bool = False) -> None:
    """A failed child is reported here so the steps after it in the calling chain still run."""
    try:
        run_child_job("tail_risk_scan", tickers=tickers, scan_type=scan_type, stored_only=stored_only)
    except ChildJobFailed as e:
        logger.error("Tail Risk (VaR) Scan failed: %s", e)
        log_sched_notification("Error", f"Tail Risk (VaR) Scan failed: {e}")


def _notify_scan_job_done(job_id: str, scan_finished: bool) -> None:
    if scan_finished:
        log_sched_notification("Success", f"{job_label(job_id)} completed successfully.")
    else:
        log_sched_notification("Warning", f"{job_label(job_id)} finished, but its Quant Scan step failed.")


def run_overnight_quant_scan():
    """Portfolio + watchlist resumable quant scan followed by tail-risk computation."""
    _mark_job_started(job_label("overnight_quant_scan_job"))
    try:
        log_sched_notification("Scheduler", f"Started {job_label('overnight_quant_scan_job')}...")
        logger.info("Overnight quant scan initiated.")
        engine = DataEngine()
        all_tickers = engine.get_all_tickers()
        scan_finished = run_daily_quant_scan(all_tickers)
        logger.info("Overnight tail risk computation initiated.")
        run_tail_risk_scan(all_tickers, scan_type='tail_risk_daily')
        logged = log_near_earnings_predictions(all_tickers)
        resolved = backfill_earnings_drift_outcomes()
        logger.info("Earnings Drift: logged/refreshed %d, resolved %d outcomes.", logged, resolved)
        logger.info("Overnight quant scan complete.")
        _notify_scan_job_done("overnight_quant_scan_job", scan_finished)
    except Exception as e:
        logger.error("Overnight Quant Scan Failed: %s", e)
        log_sched_notification("Error", f"{job_label('overnight_quant_scan_job')} failed: {e}")
    finally:
        _mark_job_done(job_label("overnight_quant_scan_job"))
        record_job_run('overnight_quant_scan_job')

def run_weekend_earnings_scan():
    _mark_job_started(job_label("weekend_earnings_vol_scan_job"))
    try:
        log_sched_notification("Scheduler", f"Started {job_label('weekend_earnings_vol_scan_job')}...")
        logger.info("Earnings volatility scan initiated.")
        engine = DataEngine()
        all_tickers = engine.get_all_tickers()
        failed_tickers = run_earnings_vol_scan(all_tickers)
        _schedule_earnings_vol_retry(list(failed_tickers))
        logger.info("Earnings volatility scan complete.")
        log_sched_notification("Success", f"{job_label('weekend_earnings_vol_scan_job')} completed successfully.")
    except Exception as e:
        logger.error("Earnings Volatility Scan Failed: %s", e)
        log_sched_notification("Error", f"{job_label('weekend_earnings_vol_scan_job')} failed: {e}")
    finally:
        _mark_job_done(job_label("weekend_earnings_vol_scan_job"))
        record_job_run('weekend_earnings_vol_scan_job')


_EARNINGS_VOL_RETRY_DELAY_MINUTES = 12


def _schedule_earnings_vol_retry(tickers: list) -> None:
    """One-off retry ~12 minutes later for tickers the main scan couldn't reach (Yahoo fetch
    failure, not a legitimate 'no earnings due' skip) — Yahoo's guce.yahoo.com consent gate has
    been observed intermittently refusing connections mid-scan across 100+ sequential tickers.
    Single retry pass only (no re-scheduling on repeat failure), so a ticker with no earnings
    data on Yahoo doesn't loop forever. In-memory job store: a restart before this fires drops
    it silently, same as any other unpersisted APScheduler job in this app — acceptable for a
    resilience nicety, not load-bearing data."""
    if not tickers:
        return
    run_date = datetime.now(timezone.utc) + timedelta(minutes=_EARNINGS_VOL_RETRY_DELAY_MINUTES)
    try:
        scheduler.add_job(
            _run_earnings_vol_retry_job,
            DateTrigger(run_date=run_date, timezone=timezone.utc),
            id='earnings_vol_retry_job',
            kwargs={'tickers': tickers},
            replace_existing=True,
            misfire_grace_time=600,
        )
        logger.info("Earnings volatility retry scheduled for %d ticker(s) at %s.", len(tickers), run_date)
    except Exception as e:
        logger.error("Failed to schedule earnings volatility retry: %s", e)


def _run_earnings_vol_retry_job(tickers: list) -> None:
    job_name = job_label("earnings_vol_retry_job")
    _mark_job_started(job_name)
    try:
        logger.info("Retrying earnings volatility scan for %d previously-failed ticker(s).", len(tickers))
        still_failed = run_earnings_vol_scan(tickers)
        if still_failed:
            reasons = format_failure_reasons(still_failed)
            logger.warning("Earnings volatility retry: %d ticker(s) still failed after retry: %s",
                           len(still_failed), reasons)
            log_sched_notification(
                "Warning",
                f"{job_label('earnings_vol_retry_job')}: {len(still_failed)}/{len(tickers)} ticker(s) still "
                f"failed ({reasons}) — will pick up on the next scheduled scan.",
            )
        else:
            log_sched_notification("Success", f"{job_label('earnings_vol_retry_job')} resolved all {len(tickers)} ticker(s).")
    except Exception as e:
        logger.error("Earnings volatility retry job failed: %s", e)
        log_sched_notification("Error", f"{job_label('earnings_vol_retry_job')} failed: {e}")
    finally:
        _mark_job_done(job_name)
        record_job_run('earnings_vol_retry_job')


def run_universe_quant_scan():
    """The Quant Scan step of the Weekend Universe Routine on its own, started by hand in Settings."""
    tickers = get_universe_tickers()
    if not tickers:
        logger.warning("Universe is empty. Please trigger a Universe Update first.")
        return
    # Not the routine's own label: a scheduled routine may start meanwhile, and each run must clear only its own Active Jobs entry. It shows no average time either, since the stored one is that of the whole routine.
    job_name = f"{job_label(UNIVERSE_ROUTINE_JOB_ID)} (Quant Scan step)"
    _mark_job_started(job_name)
    try:
        run_daily_quant_scan(tickers, scan_type='universe')
    finally:
        _mark_job_done(job_name)


def run_weekend_universe_routine():
    _mark_job_started(job_label("universe_routine_job"))
    _start_universe_routine_marker()
    try:
        log_sched_notification("Scheduler", f"Started {job_label('universe_routine_job')}...")
        logger.info("Weekend universe routine initiated.")
        update_market_universe()
        all_tickers = get_universe_tickers()
        scan_finished = True
        if all_tickers:
            scan_finished = run_daily_quant_scan(all_tickers, scan_type='universe')
            logger.info("Universe Technicals complete. Proceeding to sentiment and historical backfill...")
            update_all_sentiment(all_tickers)
            run_historical_backfill(tickers=sorted(all_tickers), list_scan_type=ROUTINE_BACKFILL_SCAN_TYPE)
        else:
            logger.warning("Universe is empty, skipping quant scan.")
        logger.info("Weekend universe routine complete.")
        _notify_scan_job_done(UNIVERSE_ROUTINE_JOB_ID, scan_finished)
    except Exception as e:
        logger.error("Weekend Universe Routine Failed: %s", e)
        log_sched_notification("Error", f"{job_label('universe_routine_job')} failed: {e}")
    finally:
        _finish_universe_routine_marker()
        _mark_job_done(job_label("universe_routine_job"))
        record_job_run('universe_routine_job')

def run_index_scraper():
    _mark_job_started(job_label("index_scraper_job"))
    try:
        log_sched_notification("Scheduler", f"Started {job_label('index_scraper_job')}...")
        logger.info("Index scraper initiated.")
        # Delayed import avoids circular dependency with index_engine
        from markets.index_engine import sync_all_indices
        sync_all_indices()
        logger.info("Index scraper complete.")
        log_sched_notification("Success", f"{job_label('index_scraper_job')} completed successfully.")
    except Exception as e:
        logger.error("Index Scraper Failed: %s", e)
        log_sched_notification("Error", f"{job_label('index_scraper_job')} failed: {e}")
    finally:
        _mark_job_done(job_label("index_scraper_job"))
        record_job_run('index_scraper_job')

def run_fundamentals_profiler():
    """Batch size read from SCHEDULING.PROFILER_ENGINE.BATCH_SIZE in config."""
    _mark_job_started(job_label("fundamentals_profiler_job"))
    try:
        log_sched_notification("Scheduler", f"Started {job_label('fundamentals_profiler_job')}...")
        logger.info("Fundamentals profiler initiated.")
        from universe.profile_engine import run_profile_audit, profiler_schedule
        run_profile_audit(limit=profiler_schedule()["batch_size"])
        logger.info("Fundamentals profiler complete.")
        log_sched_notification("Success", f"{job_label('fundamentals_profiler_job')} completed successfully.")
    except Exception as e:
        logger.error("Fundamentals Profiler Failed: %s", e)
        log_sched_notification("Error", f"{job_label('fundamentals_profiler_job')} failed: {e}")
    finally:
        _mark_job_done(job_label("fundamentals_profiler_job"))
        record_job_run('fundamentals_profiler_job')

def run_universe_deep_sync_job():
    """Scheduler envelope for universe.universe_deep_sync_engine; that engine emits its own per-stage notifications."""
    _mark_job_started(job_label("universe_deep_sync_job"))
    try:
        log_sched_notification("Scheduler", f"Started {job_label('universe_deep_sync_job')}...")
        all_stages_ok = run_universe_deep_sync()
        run_tail_risk_scan(get_universe_tickers(), scan_type='tail_risk_universe', stored_only=True)
        if all_stages_ok:
            log_sched_notification("Success", f"{job_label('universe_deep_sync_job')} completed.")
        else:
            log_sched_notification("Warning", f"{job_label('universe_deep_sync_job')} finished, but not every stage completed.")
    except Exception as e:
        logger.error("Universe Deep Sync Pipeline Failed: %s", e)
        log_sched_notification("Error", f"{job_label('universe_deep_sync_job')} failed: {e}")
    finally:
        _mark_job_done(job_label("universe_deep_sync_job"))
        record_job_run('universe_deep_sync_job')


def run_ml_backfill():
    _mark_job_started(job_label("ml_backfill_job"))
    try:
        log_sched_notification("Scheduler", f"Started {job_label('ml_backfill_job')}...")
        logger.info("ML Historical Backfill initiated.")
        run_historical_backfill()
        logger.info("ML Historical Backfill complete.")
        log_sched_notification("Success", f"{job_label('ml_backfill_job')} completed successfully.")
    except Exception as e:
        logger.error("ML Historical Backfill Failed: %s", e)
        log_sched_notification("Error", f"{job_label('ml_backfill_job')} failed: {e}")
    finally:
        _mark_job_done(job_label("ml_backfill_job"))
        record_job_run('ml_backfill_job')

def run_ml_training():
    _mark_job_started(job_label("ml_training_job"))
    try:
        log_sched_notification("Scheduler", f"Started {job_label('ml_training_job')}...")
        logger.info("ML Global Training initiated.")
        run_ml_training_children()
        logger.info("ML Global Training complete.")
        log_sched_notification("Success", f"{job_label('ml_training_job')} completed successfully.")
    except Exception as e:
        logger.error("ML Global Training Failed: %s", e)
        log_sched_notification("Error", f"{job_label('ml_training_job')} failed: {e}")
    finally:
        _mark_job_done(job_label("ml_training_job"))
        record_job_run('ml_training_job')

def run_ml_inference():
    _mark_job_started(job_label("ml_inference_job"))
    try:
        log_sched_notification("Scheduler", "Started Daily ML Inference...")
        logger.info("Daily ML Inference initiated.")
        tickers = get_ml_inference_tickers()
        if not tickers:
            engine = DataEngine()
            tickers = engine.get_all_tickers()
        scan_finished = True
        if tickers:
            scan_finished = run_daily_quant_scan(tickers, scan_type='universe_refresh', read_only=True)
            alert_unscored_holdings(update_daily_ml_predictions(tickers))
            score_quantile_predictions(tickers)
            from ml.predicted_movers_engine import backfill_actual_outcomes, log_predictions
            resolved = backfill_actual_outcomes()
            logged = log_predictions()
            logger.info("Predicted Movers: logged %d new predictions, resolved %d outcomes.", logged, resolved)
        try:
            from quant.score_analysis import snapshot_buy_recommendations
            logger.info("Buy Recommendation history: recorded %d tickers.", snapshot_buy_recommendations())
        except Exception as e:
            logger.error("Buy Recommendation history snapshot failed: %s", type(e).__name__)
        logger.info("Daily ML Inference complete.")
        _notify_scan_job_done("ml_inference_job", scan_finished)
    except Exception as e:
        logger.error("Daily ML Inference Failed: %s", e)
        log_sched_notification("Error", f"Daily ML Inference failed: {e}")
    finally:
        _mark_job_done(job_label("ml_inference_job"))
        record_job_run('ml_inference_job')

def run_macro_model_training_job():
    """Retrain the macro models weekly and after a scikit-learn or XGBoost version change."""
    _mark_job_started(job_label("macro_model_training_job"))
    engine = None
    try:
        log_sched_notification("Scheduler", "Started Macroeconomic Automation Schedulers (Model Training)...")
        from macro.macro_ai_engine import MacroAIEngine

        engine = MacroAIEngine()
        engine.train_regime_clustering()
        engine.train_consensus_miss_probability()
        engine.train_volatility_magnitude()
        log_sched_notification("Success", "Macroeconomic Automation Schedulers (Model Training) completed.")
    except Exception as e:
        logger.error("Macroeconomic Automation Schedulers (Model Training) failed: %s", e)
        log_sched_notification("Error", f"Macroeconomic Automation Schedulers (Model Training) failed: {e}")
    finally:
        if engine is not None:
            engine.close()
        _mark_job_done(job_label("macro_model_training_job"))
        record_job_run("macro_model_training_job")


def run_macro_calendar_update():
    _mark_job_started(job_label("macro_calendar_job"))
    try:
        log_sched_notification("Scheduler", f"Started {job_label('macro_calendar_job')}...")
        logger.info("Macro calendar update initiated.")
        update_macro_calendar()
        logger.info("Macro calendar update complete.")
        from macro.macro_ai_engine import MacroAIEngine

        ai_engine = MacroAIEngine()
        try:
            ai_engine.run_macro_inference(time_engine.now_local().strftime('%Y-%m-%d'))
        finally:
            ai_engine.close()
        log_sched_notification("Success", f"{job_label('macro_calendar_job')} completed successfully.")
    except Exception as e:
        logger.error("Macro Calendar Update Failed: %s", e)
        log_sched_notification("Error", f"{job_label('macro_calendar_job')} failed: {e}")
    finally:
        _mark_job_done(job_label("macro_calendar_job"))
        record_job_run('macro_calendar_job')

def run_macro_actuals_fill():
    """Fills the first-print actuals of released events between the daily Macro Calendar runs."""
    _mark_job_started(job_label("macro_actuals_job"))
    try:
        filled = fill_released_actuals()
        if filled:
            log_sched_notification("Success", f"Macro Actuals Fill stored {filled} actual(s).")
    except Exception as e:
        logger.error("Macro Actuals Fill Failed: %s", e)
        log_sched_notification("Error", f"Macro Actuals Fill failed: {e}")
    finally:
        _mark_job_done(job_label("macro_actuals_job"))
        record_job_run('macro_actuals_job')

def run_central_bank_nlp_check():
    """Polls for today's passed central bank events and dispatches FinBERT NLP alerts."""
    CB_EVENTS = {
        'Federal Funds Rate', 'FOMC Meeting Minutes',
        'Official Bank Rate', 'BOE Gov Bailey Speaks'
    }
    placeholders = ','.join('?' * len(CB_EVENTS))
    try:
        rows = []
        conn = None
        try:
            conn = get_connection()
            rows = conn.cursor().execute(
                f"""SELECT event_id, event_name, currency, event_date FROM macro_calendar
                    WHERE DATE(event_date) = DATE('now')
                    AND event_date <= datetime('now')
                    AND alert_dispatched = 0
                    AND impact = ?
                    AND event_name IN ({placeholders})""",
                (MACRO_HIGH_IMPACT, *CB_EVENTS)
            ).fetchall()
        finally:
            if conn:
                conn.close()

        for event_id, event_name, currency, event_date in rows:
            success = run_central_bank_nlp_alert(event_name, currency, time_engine.parse_stored_utc(event_date))
            if success:
                conn2 = None
                try:
                    conn2 = get_connection()
                    conn2.execute(
                        "UPDATE macro_calendar SET alert_dispatched = 1 WHERE event_id = ?",
                        (event_id,)
                    )
                    conn2.commit()
                finally:
                    if conn2:
                        conn2.close()
                log_sched_notification("Macro NLP", f"{job_label('cb_nlp_alert_job')} dispatched for: {event_name}")
    except Exception as e:
        logger.error("Central Bank NLP check failed: %s", e)
    finally:
        record_job_run('cb_nlp_alert_job')


def run_macro_data_update():
    _mark_job_started(job_label("macro_data_job"))
    try:
        log_sched_notification("Scheduler", f"Started {job_label('macro_data_job')}...")
        logger.info("Macro data update initiated.")
        update_macro_indicators()
        logger.info("Macro data update complete.")
        log_sched_notification("Success", f"{job_label('macro_data_job')} completed successfully.")
    except Exception as e:
        logger.exception("Macro Data Update Failed: %s", e)
        log_sched_notification("Error", f"{job_label('macro_data_job')} failed: {e}")
    finally:
        _mark_job_done(job_label("macro_data_job"))
        record_job_run('macro_data_job')

def run_xray_risk_cache_job():
    """Pre-computes portfolio beta, vol, correlation, and dividend yields for the X-ray report."""
    _mark_job_started(job_label("xray_risk_cache_job"))
    try:
        log_sched_notification("Scheduler", f"Started {job_label('xray_risk_cache_job')}...")
        success = run_xray_precompute()
        if success:
            log_sched_notification("Success", f"{job_label('xray_risk_cache_job')} updated successfully.")
        else:
            log_sched_notification("Warning", f"{job_label('xray_risk_cache_job')} completed with warnings — check logs.")
    except Exception as e:
        logger.error("X-ray Risk Cache job failed: %s", e)
        log_sched_notification("Error", f"{job_label('xray_risk_cache_job')} failed: {e}")
    finally:
        _mark_job_done(job_label("xray_risk_cache_job"))
        record_job_run('xray_risk_cache_job')


def run_anomaly_training_job():
    """Nightly retraining of per-ticker Isolation Forest anomaly models (Mon–Fri, NOTIFICATIONS.ANOMALY_ALERTS.TIME)."""
    _mark_job_started(job_label("anomaly_training_job"))
    try:
        log_sched_notification("Scheduler", f"Started {job_label('anomaly_training_job')}...")
        from ml.anomaly_engine import AnomalyEngine
        from config import HISTORICAL_DIR
        all_tickers = DataEngine().get_all_tickers()
        engine = AnomalyEngine()
        engine.train_all(all_tickers, HISTORICAL_DIR)
        engine.backfill_all(all_tickers, HISTORICAL_DIR)
        log_sched_notification("Success", f"{job_label('anomaly_training_job')} completed.")
    except Exception as e:
        logger.error("Anomaly Training job failed: %s", e)
        log_sched_notification("Error", f"{job_label('anomaly_training_job')} failed: {e}")
    finally:
        _mark_job_done(job_label("anomaly_training_job"))
        record_job_run('anomaly_training_job')


def run_intraday_dip_scan():
    """Scans actively-monitored tickers for intraday capitulation bottoms (every 2 min, market hours)."""
    engine = IntradayBottomEngine()
    if not engine.get_active_monitors():
        return  # Fast-exit — nothing armed, log nothing
    try:
        engine.run_scan()
        # Bottoming-zone alerts are logged inside engine._fire_alert() only when score ≥ 65.
        # Silent on clean scans to avoid filling the notification feed with noise.
    except Exception as e:
        logger.error("DipRadar scan job failed: %s", e)
        log_sched_notification("Error", f"{job_label('intraday_dip_scan_job')} failed: {e}")
    finally:
        record_job_run('intraday_dip_scan_job')


def run_intraday_dip_reset(exchange: str = "NYSE"):
    """Deactivates intraday monitors for *exchange* at end of its trading day."""
    try:
        engine = IntradayBottomEngine()
        engine.deactivate_exchange_today(exchange)
        engine.rearm_continuing(exchange, MCP_ACTIVATED_BY)
    except Exception as e:
        logger.error("DipRadar reset job failed (%s): %s", exchange, e)
        log_sched_notification("Error", f"{job_label('intraday_dip_reset_lse_job' if exchange == 'LSE' else 'intraday_dip_reset_nyse_job')} failed: {e}")
    finally:
        record_job_run('intraday_dip_reset_job')


def _build_contagion_feed_text(event: dict) -> str:
    leaders = event.get("leader_shocks", [])
    etfs = event.get("etf_hits", [])
    vol_tickers = set(event.get("volume_spikes", []))
    severity = event.get("severity_score", 0.0)

    n = len(leaders)
    leader_parts = [
        f"{s['ticker']} ({s['intraday_pct']:+.2f}%){' ⚡' if s['ticker'] in vol_tickers else ''}"
        for s in leaders
    ]
    etf_parts = [f"{e['ticker']} ({e['intraday_pct']:+.2f}%)" for e in etfs]

    lines = [
        f"AI/Semi flash crash — {n} leader{'s' if n != 1 else ''} down, ETF contagion confirmed",
        f"Leaders: {', '.join(leader_parts)}",
    ]
    if etf_parts:
        lines.append(f"ETFs: {', '.join(etf_parts)}")
    lines.append(f"Severity {severity:.0%} | Review AI/semiconductor exposure")
    return "\n".join(lines)


def _build_contagion_message(event: dict, config: dict) -> str:
    leaders = event.get("leader_shocks", [])
    etfs = event.get("etf_hits", [])
    vol_tickers = event.get("volume_spikes", [])

    lines = [
        "🚨 **AI SECTOR CONTAGION DETECTED** 🚨",
        "",
        "A flash sell-off in leading AI stocks is spreading to sector ETFs.",
        "",
        "**📉 Leader Shocks:**",
    ]
    for s in leaders:
        vol_note = " _(volume spike)_" if s["ticker"] in vol_tickers else ""
        lines.append(f"- **{s['ticker']}**: {s['intraday_pct']:+.2f}%{vol_note}")

    lines += ["", "**📉 ETF Contagion Confirmed:**"]
    for e in etfs:
        lines.append(f"- **{e['ticker']}**: {e['intraday_pct']:+.2f}%")

    lines += ["", "_Consider reviewing open positions and hedging long AI/semiconductor exposure._"]
    return "\n".join(lines)


def run_ai_contagion_job():
    """Intraday AI Sector Contagion scan — runs every INTERVAL_MINUTES (default 20) during extended market hours."""
    from alerts.ai_contagion_engine import AIContagionEngine, record_scan_snapshot
    config = load_config()
    conn = None
    try:
        conn = get_connection()
        engine = AIContagionEngine(config)
        candidates = engine.scan()

        record_scan_snapshot(conn, candidates)

        if not candidates:
            return

        orch = IntradayOrchestrator()
        max_per_day = int(
            config.get("NOTIFICATIONS", {}).get("AI_CONTAGION", {}).get("MAX_ALERTS_PER_DAY", 1)
        )

        for event in candidates:
            suppress = orch._evaluate_daily_alert_gate(
                "AIContagion", event["ticker"], conn, max_per_day=max_per_day
            )
            if suppress:
                logger.info("AIContagion: alert suppressed by daily gate (max_per_day=%s).", max_per_day)
                continue

            notify(
                "ai_contagion_alert",
                "AIContagion",
                _build_contagion_feed_text(event),
                nextcloud_text=_build_contagion_message(event, config),
                conn=conn,
            )
            orch.record_alert_fired(
                "AIContagion", event["ticker"], event["price"], event["reason"], conn
            )
            leaders_summary = ", ".join(
                f"{s['ticker']} ({s['intraday_pct']:+.2f}%)"
                for s in event.get("leader_shocks", [])
            )
            logger.warning("AIContagion: alert fired. Leaders: %s", leaders_summary)
    except Exception as e:
        logger.error("AI Contagion job failed: %s", e)
        log_sched_notification("Error", f"{job_label('ai_contagion_job')} failed: {e}")
    finally:
        if conn:
            conn.close()
        record_job_run('ai_contagion_job')


def run_trap_monitor_job():
    from alerts.bull_bear_trap_engine import ALERT_PHASES, TrapEngine
    config = load_config()
    conn = None
    try:
        conn = get_connection()
        engine = TrapEngine(config)
        results = engine.run_scan()

        if not results:
            return

        # Only alert on high-severity phases
        orch = IntradayOrchestrator()

        currency_map = get_ticker_currency_map([row["ticker"] for row in results], conn)

        for row in results:
            phase = row.get("phase", "NEUTRAL")
            ticker = row["ticker"]
            currency = currency_map.get(ticker, "")
            if not currency and "." not in ticker:
                # Proxy tickers (e.g. QQQ, SMH) have no stock_signals row to source currency
                # from; a bare suffix-less symbol is always a US listing on Yahoo Finance.
                currency = "USD"
            exchange = time_engine.ticker_exchange(ticker, currency)
            if not is_quote_settled(exchange, include_premarket=(exchange == "NYSE")):
                logger.debug("TrapMonitor: %s — %s market closed or quote not yet settled, skipping its alert check.", ticker, exchange)
                continue

            if phase not in ALERT_PHASES:
                if orch.rearm_recovered_trap(ticker, row.get("ema_distance"), conn):
                    logger.info("TrapMonitor: %s recovered, its alert is re-armed.", ticker)
                continue

            reason = f"TRAP MONITOR {phase.replace('_', ' ')}"
            ema_distance = row.get("ema_distance")
            suppress = orch._evaluate_alert_gate("TrapMonitor", ticker, ema_distance, reason, conn)
            if suppress:
                continue

            notes = (
                row.get("bull_trap_notes") or row.get("bear_trap_notes") or
                row.get("cap_notes") or row.get("wyckoff_notes") or ""
            )
            feed_text = (
                f"**{ticker}** — Phase: {phase.replace('_', ' ')} | "
                f"RSI {row.get('rsi', '—')} | EMA dist {row.get('ema_distance', '—')}% | {notes}"
            )
            msg_lines = [
                f"🎭 **TRAP MONITOR: {ticker}** — {phase.replace('_', ' ')}",
                "",
                notes,
                "",
                f"RSI: {row.get('rsi', '—')} | EMA Distance: {row.get('ema_distance', '—')}%",
                f"Bull Trap: {row.get('bull_trap_level', '—')} | Bear Trap: {row.get('bear_trap_level', '—')}",
                f"Capitulation: {row.get('cap_level', '—')} | Wyckoff: {row.get('wyckoff_level', '—')}",
            ]
            notify("trap_monitor_alert", "TrapMonitor", feed_text, nextcloud_text="\n".join(msg_lines), conn=conn)
            orch.record_alert_fired("TrapMonitor", ticker, ema_distance, reason, conn)
            logger.info("TrapMonitor: alert fired for %s (%s).", ticker, phase)

    except Exception as e:
        logger.error("Trap Monitor job failed: %s", e)
        log_sched_notification("Error", f"{job_label('trap_monitor_job')} failed: {e}")
    finally:
        if conn:
            conn.close()
        record_job_run('trap_monitor_job')


def run_trap_accuracy_fill_job():
    from alerts.bull_bear_trap_engine import fill_trap_phase_actuals
    _mark_job_started(job_label("trap_accuracy_fill_job"))
    try:
        count = fill_trap_phase_actuals()
        log_sched_notification("Scheduler", f"{job_label('trap_accuracy_fill_job')}: resolved {count} predictions.")
    except Exception as e:
        logger.error("Trap accuracy fill job failed: %s", e)
        log_sched_notification("Error", f"{job_label('trap_accuracy_fill_job')} failed: {e}")
    finally:
        _mark_job_done(job_label("trap_accuracy_fill_job"))
        record_job_run("trap_accuracy_fill_job")


def _fire_risk_orchestrator_critical_alerts(scopes: list) -> None:
    """Pillar C2: instant escalation when a scope's PHI or max correlation reaches RED — a
    computed severity condition, so per AGENTS.md rule 19 this uses the shared worsened/
    recovered/cooldown alert gate (not the static-threshold daily gate), keyed per scope so an
    "all" breach and an individual account breach never collide."""
    if not load_config().get("NOTIFICATIONS", {}).get("RISK_ORCHESTRATOR_ALERTS", {}).get("ENABLED", False):
        return
    if not scopes:
        return
    orch = IntradayOrchestrator()
    conn_alert = None
    try:
        conn_alert = get_connection()
        for row in scopes:
            if row["tier"] == "RED" and row["phi_score"] is not None:
                reason = f"PHI_RED_{row['scope']}"
                if not orch._evaluate_alert_gate("PhiCritical", row["scope"], row["phi_score"], reason, conn_alert):
                    msg = (
                        f"🌡️ **Portfolio Heat Index Critical: {row['scope_label']}** 🌡️\n\n"
                        f"PHI score {row['phi_score']} has reached RED.\n\n"
                        f"🔗 [View Portfolio Heat Index](/portfolio-heat-index)"
                    )
                    notify("risk_orchestrator_phi_critical", "PhiCritical", msg, conn=conn_alert)
                    orch.record_alert_fired("PhiCritical", row["scope"], row["phi_score"], reason, conn_alert)
            if row["correlation_tier"] == "RED" and row["max_correlation"] is not None:
                reason = f"CORRELATION_SPIKE_{row['scope']}"
                if not orch._evaluate_alert_gate("CorrelationSpike", row["scope"], row["max_correlation"], reason, conn_alert):
                    msg = (
                        f"🔗 **Correlation Spike: {row['scope_label']}** 🔗\n\n"
                        f"Max pairwise correlation {row['max_correlation']} has reached RED.\n\n"
                        f"🔗 [View Portfolio Heat Index](/portfolio-heat-index)"
                    )
                    notify("risk_orchestrator_correlation_spike", "CorrelationSpike", msg, conn=conn_alert)
                    orch.record_alert_fired("CorrelationSpike", row["scope"], row["max_correlation"], reason, conn_alert)
    except Exception as e:
        logger.error("Risk Orchestrator critical alert evaluation failed: %s", e)
    finally:
        if conn_alert:
            conn_alert.close()


def run_risk_orchestrator_job():
    from risk.risk_orchestrator_engine import run_scan, get_critical_scopes
    _mark_job_started(job_label("risk_orchestrator_job"))
    try:
        log_sched_notification("Scheduler", "Started Risk Orchestrator Scan...")
        result = run_scan()
        unavailable_note = (
            f" {result['scopes_unavailable']} scope(s) have no score because an input is unavailable."
            if result["scopes_unavailable"] else ""
        )
        log_sched_notification(
            "Success",
            f"Risk Orchestrator Scan complete — {result['scopes_computed'] - result['scopes_unavailable']} scope(s) scored, "
            f"{result['tickers_scored']} ticker(s) rated.{unavailable_note}",
        )
        _fire_risk_orchestrator_critical_alerts(get_critical_scopes())
    except Exception as e:
        logger.error("Risk Orchestrator Scan failed: %s", e)
        log_sched_notification("Error", f"Risk Orchestrator Scan failed: {e}")
    finally:
        _mark_job_done(job_label("risk_orchestrator_job"))
        record_job_run("risk_orchestrator_job")


def run_risk_orchestrator_digest_job():
    from risk.risk_orchestrator_engine import build_daily_digest
    _mark_job_started(job_label("risk_orchestrator_digest_job"))
    try:
        digest = build_daily_digest()
        if digest["message"] is None:
            log_sched_notification("Info", f"{job_label('risk_orchestrator_digest_job')}: no Portfolio Heat Index data yet — skipping.")
        else:
            notify("risk_orchestrator_digest", "Info", digest["message"], nextcloud_text=digest["talk_message"])
            log_sched_notification(
                "Success",
                f"{job_label('risk_orchestrator_digest_job')} sent — {digest['scope_count']} scope(s), "
                f"{digest['rising_stop_count']} stop(s) moved up.",
            )
    except Exception as e:
        logger.error("Risk Orchestrator Digest failed: %s", e)
        log_sched_notification("Error", f"{job_label('risk_orchestrator_digest_job')} failed: {e}")
    finally:
        _mark_job_done(job_label("risk_orchestrator_digest_job"))
        record_job_run("risk_orchestrator_digest_job")


def run_bubble_radar_job():
    from risk.bubble_radar_engine import run_bubble_scan
    _mark_job_started(job_label("bubble_radar_job"))
    try:
        log_sched_notification("Scheduler", "Started Bubble Radar Scan...")
        engine = DataEngine()
        tickers = engine.get_all_tickers()
        if not tickers:
            log_sched_notification("Info", "Bubble Radar: no tickers to scan.")
            return
        results = run_bubble_scan(tickers)
        flagged = sum(1 for v in results.values() if v.get("flag"))
        log_sched_notification("Success", f"Bubble Radar Scan complete — {len(results)} tickers, {flagged} flagged.")
    except Exception as e:
        logger.error("Bubble Radar Scan failed: %s", e)
        log_sched_notification("Error", f"Bubble Radar Scan failed: {e}")
    finally:
        _mark_job_done(job_label("bubble_radar_job"))
        record_job_run("bubble_radar_job")


def run_pairs_spread_monitor_job():
    from tools.pairs_spread_engine import PairsSpreadEngine, SCOPE_PORTFOLIO_WATCHLIST, gap_note
    config = load_config()
    _mark_job_started(job_label("pairs_spread_monitor_job"))
    conn = None
    try:
        conn = get_connection()
        engine = PairsSpreadEngine(config)
        results = engine.run_scan(scope=SCOPE_PORTFOLIO_WATCHLIST)

        if not results:
            log_sched_notification("Info", "Pairs Spread Monitor: no correlated pairs found.")
            return

        if not config.get("NOTIFICATIONS", {}).get("PAIRS_SPREAD_MONITOR_ALERTS", {}).get("ENABLED", False):
            log_sched_notification("Success", f"Pairs Spread Monitor complete — {len(results)} pair(s) monitored, alerts are off.")
            return

        orch = IntradayOrchestrator()
        fired = 0
        for row in results:
            if abs(row["zscore"]) < engine.zscore_threshold:
                continue

            pair_key = row["pair_key"]
            # The gate hashes this text, so it holds only the side of the average: the direction sentence can change while the gap does not.
            reason = f"PAIRS SPREAD {'ABOVE' if row['zscore'] > 0 else 'BELOW'} AVERAGE"
            suppress = orch._evaluate_alert_gate("PairsSpreadMonitor", pair_key, abs(row["zscore"]), reason, conn)
            if suppress:
                continue

            note = gap_note(row["zscore"], engine.zscore_threshold, row["window_days"])
            feed_text = (
                f"**{row['ticker_a']}/{row['ticker_b']}** — z-score {row['zscore']:+.2f} | "
                f"correlation {row['correlation']:.2f} | {row['direction']}. {note}"
            )
            msg_lines = [
                f"📐 **PAIRS SPREAD MONITOR: {row['ticker_a']} / {row['ticker_b']}**",
                "",
                f"Spread z-score: {row['zscore']:+.2f} (threshold {engine.zscore_threshold:.2f})",
                f"Correlation: {row['correlation']:.2f}",
                f"{row['direction']}.",
                "",
                note,
            ]
            notify("pairs_spread_alert", "PairsSpreadMonitor", feed_text, nextcloud_text="\n".join(msg_lines), conn=conn)
            orch.record_alert_fired("PairsSpreadMonitor", pair_key, abs(row["zscore"]), reason, conn)
            fired += 1

        log_sched_notification("Success", f"Pairs Spread Monitor complete — {len(results)} pair(s) monitored, {fired} alert(s) fired.")
    except Exception as e:
        logger.error("Pairs Spread Monitor job failed: %s", e)
        log_sched_notification("Error", f"Pairs Spread Monitor job failed: {e}")
    finally:
        if conn:
            conn.close()
        _mark_job_done(job_label("pairs_spread_monitor_job"))
        record_job_run("pairs_spread_monitor_job")


def run_sector_relative_momentum_job():
    from quant.sector_relative_momentum_engine import run_sector_relative_momentum
    _mark_job_started(job_label("sector_relative_momentum_job"))
    try:
        summary = run_sector_relative_momentum()
        log_sched_notification(
            "Success",
            f"Sector-Relative Momentum complete — {summary['scored']} ticker(s) scored across {summary['cohorts']} cohort(s).",
        )
    except Exception as e:
        logger.error("Sector-Relative Momentum failed: %s", e)
        log_sched_notification("Error", f"Sector-Relative Momentum failed: {e}")
    finally:
        _mark_job_done(job_label("sector_relative_momentum_job"))
        record_job_run("sector_relative_momentum_job")


def run_stable_shortlist_job():
    from backtesting.stable_shortlist_engine import run_stable_shortlist
    _mark_job_started(job_label("stable_shortlist_job"))
    try:
        summary = run_stable_shortlist()
        created = sum(1 for s in summary["snapshots"] if s["status"] == "created")
        errors = [s for s in summary["snapshots"] if s["status"] == "error"]
        skipped = [s for s in summary["snapshots"] if s["status"] not in ("created", "error")]
        message = f"Stable Shortlist complete — {created} snapshot(s) taken, {summary['resolved']} outcome(s) resolved."
        if skipped:
            message += " Skipped: " + ", ".join(f"{s['signal_type']}/{s['scope']} ({s['status']})" for s in skipped) + "."
        if errors:
            log_sched_notification("Error", f"Stable Shortlist failed for {len(errors)} list(s): {errors[0].get('message')}")
        else:
            log_sched_notification("Success", message)
    except Exception as e:
        logger.error("Stable Shortlist failed: %s", e)
        log_sched_notification("Error", f"Stable Shortlist failed: {e}")
    finally:
        _mark_job_done(job_label("stable_shortlist_job"))
        record_job_run("stable_shortlist_job")


def run_gfetcher_job():
    """Google News Fetcher: one run over Google Finance; only refusals, outages, a spent budget, a possible layout change, unexpected download failures, recoveries and a failed run are notified."""
    from news.gfetcher import run_fetch, run_notices, settings_from_config
    _mark_job_started(job_label("gfetcher_job"))
    try:
        block = load_config().get("SCHEDULING", {}).get("GFETCHER", {})
        result = run_fetch(settings_from_config(block))
        for message_type, text in run_notices(result):
            log_sched_notification(message_type, text)
    except Exception as e:
        logger.exception("Google News Fetcher failed: %s", e)
        log_sched_notification("Error", f"Google News Fetcher failed: {e}")
    finally:
        _mark_job_done(job_label("gfetcher_job"))
        record_job_run("gfetcher_job")


def run_data_source_collector_job():
    """Data Source Collector: finviz quote pages for the US Portfolio/Watchlist, finviz's earnings calendar, finviz's market-wide insider lists and LSE Data earnings events into the point-in-time stores, and fills missing daily bars (US from the page, UK from LSE Data); the pass runs in a child process so its threads never contend for the web server's GIL, and this runner keeps the notification and the chained check."""
    from data_sources.collector import summary, trouble
    _mark_job_started(job_label("data_source_collector_job"))
    ran = False
    try:
        counts = run_child_job("data_source_collector")
        if counts is None:
            raise RuntimeError("the collector process finished without sending its result")
        ran = counts["ran"]
        log_sched_notification("Warning" if trouble(counts) else "Success", summary(counts))
    except Exception as e:
        logger.exception("Data Source Collector failed: %s", e)
        log_sched_notification("Error", f"Data Source Collector failed: {e}")
    finally:
        _mark_job_done(job_label("data_source_collector_job"))
        record_job_run("data_source_collector_job")
    if ran:
        chain_after_run(_run_chained_data_source_check)


def _run_chained_data_source_check(trigger_source: str):
    """Runs only while the check is in chained mode, so a collector Run Now never adds a second run to a check that keeps its own time."""
    from scheduling.scheduler_manifest import chained_parent
    config = load_config()
    if not config.get("SCHEDULING", {}).get("DATA_SOURCE_CHECK", {}).get("ENABLED", False):
        return
    if chained_parent("data_source_check_job", config) != "data_source_collector_job":
        return
    if is_job_running("data_source_check_job"):
        logger.info("Data Source Check is already running; the chained run is skipped.")
        return
    _run_tracked_job("data_source_check_job", trigger_source, run_data_source_check_job)


def run_data_source_check_job():
    """Data Source Check: compares the stored finviz snapshots and LSE Data UK bars with Yahoo values; a disagreement seen twice in a row notifies once."""
    from data_sources.check import run_data_source_check, summary
    _mark_job_started(job_label("data_source_check_job"))
    try:
        counts = run_data_source_check()
        log_sched_notification("Warning" if counts["stopped"] or counts["uk_failed"] else "Success", summary(counts))
    except Exception as e:
        logger.exception("Data Source Check failed: %s", e)
        log_sched_notification("Error", f"Data Source Check failed: {e}")
    finally:
        _mark_job_done(job_label("data_source_check_job"))
        record_job_run("data_source_check_job")


def run_finviz_news_job():
    """Finviz News Fetcher: one run; only a partly failed or crashed run is notified."""
    from news.finviz_news import run_fetch, summary, trouble
    _mark_job_started(job_label("finviz_news_job"))
    try:
        counts = run_fetch()
        if trouble(counts):
            log_sched_notification("Warning", summary(counts))
    except Exception as e:
        logger.exception("Finviz News Fetcher failed: %s", e)
        log_sched_notification("Error", f"Finviz News Fetcher failed: {e}")
    finally:
        _mark_job_done(job_label("finviz_news_job"))
        record_job_run("finviz_news_job")


def run_sector_performance_job(force: bool = False):
    """Sector & Industry Performance: one run; `force` (Run Now) fetches even when the session's final figures are stored. Only a failed run is notified."""
    from markets.sector_performance_engine import run_fetch, summary
    _mark_job_started(job_label("sector_performance_job"))
    try:
        result = run_fetch(force)
        if result["outcome"] == "failed":
            log_sched_notification("Warning", summary(result))
    except Exception as e:
        logger.exception("Sector & Industry Performance failed: %s", e)
        log_sched_notification("Error", f"Sector & Industry Performance failed: {e}")
    finally:
        _mark_job_done(job_label("sector_performance_job"))
        record_job_run("sector_performance_job")


def run_seasonality_job():
    """Seasonal Windows: refresh the long index history and recompute every window's statistics; a run with indices left unmeasured is a warning."""
    from markets.seasonality_engine import run_seasonality, summary_text
    _mark_job_started(job_label("seasonality_job"))
    try:
        result = run_seasonality()
        log_sched_notification("Warning" if result["missing"] or result["fetch_failed"] else "Success", summary_text(result))
    except Exception as e:
        logger.exception("Seasonal Windows failed: %s", e)
        log_sched_notification("Error", f"Seasonal Windows failed: {e}")
    finally:
        _mark_job_done(job_label("seasonality_job"))
        record_job_run("seasonality_job")


def run_gfetcher_probe():
    """On demand only (Settings): checks the Google page of every index in scope and derives the listing of every unmapped ticker."""
    from news.gfetcher import probe_symbols, settings_from_config
    _mark_job_started(job_label("gfetcher_probe_source"))
    try:
        block = load_config().get("SCHEDULING", {}).get("GFETCHER", {})
        summary = probe_symbols(settings_from_config(block))
        text = (f"Google News Fetcher (Symbol Probe): {summary['status']}; {summary['checked']} checked, "
                f"{len(summary['found'])} found, {len(summary['not_found'])} without a Google page")
        if summary["not_found"]:
            text += f" ({', '.join(summary['not_found'])})"
        if summary["redirected"]:
            text += f"; Google redirected {', '.join(summary['redirected'])}"
        if summary["skipped"]:
            text += f"; no Google news for {', '.join(summary['skipped'])}"
        if summary["reason"]:
            text += f"; {summary['reason']}"
        log_sched_notification("Warning" if summary["status"] != "ok" else "Success", text + ".")
    except Exception as e:
        logger.error("Google News Fetcher symbol probe failed: %s", e)
        log_sched_notification("Error", f"Google News Fetcher (Symbol Probe) failed: {e}")
    finally:
        _mark_job_done(job_label("gfetcher_probe_source"))


def run_pattern_detection_job():
    from patterns.pattern_detection_engine import PatternDetectionEngine, DETECTORS
    config = load_config()
    _mark_job_started(job_label("pattern_detection_job"))
    # Uses notify(..., source="pattern_detection_job", ...) directly rather than
    # log_sched_notification()'s current_job_source() lookup — a manually-triggered run
    # (POST /api/pattern-detection/run) executes via background_tasks.add_task(), which never
    # goes through scheduler.add_job()'s _with_job_source wrapper, so current_job_source()
    # would return None and misroute this job's status under the generic scheduler_status
    # bucket instead of the "Pattern Detection" routing the operator actually configures.
    notify("pattern_detection_job", "Info", "Pattern Detection scan started.")
    conn = None
    try:
        conn = get_connection()
        engine = PatternDetectionEngine(config)
        results = engine.run_scan()

        if not results:
            notify("pattern_detection_job", "Info", "Pattern Detection complete — no candidates found.")
            return

        orch = IntradayOrchestrator()
        candidate_tickers = [row["ticker"] for row in results]
        currency_map = get_ticker_currency_map(candidate_tickers, conn)

        fired = 0
        for row in results:
            ticker = row["ticker"]
            family = row["pattern_family"]
            currency = currency_map.get(ticker, "")
            exchange = time_engine.ticker_exchange(ticker, currency)
            if not is_quote_settled(exchange, include_premarket=(exchange == "NYSE")):
                logger.debug("PatternDetector: %s — %s market closed or quote not yet settled, suppressing alert.", ticker, exchange)
                continue

            # Composite dedup key so different pattern families on the same ticker don't share
            # cooldown state (per AGENTS.md rule 19's composite-key pattern).
            gate_key = f"{family}:{ticker}"
            module = DETECTORS[family]
            label = module.phase_label(row["pattern_type"], row["phase"])
            key_level = row.get("key_level")
            reason = f"{family.upper()} {row['pattern_type'].upper()} {row['phase']}"
            severity = abs(row["close_price"] - key_level) / key_level * 100 if key_level else 0.0
            suppress = orch._evaluate_alert_gate("PatternDetector", gate_key, severity, reason, conn)
            if suppress:
                continue

            points_txt = " | ".join(f"{p['label']} {p['price']} ({p['date']})" for p in row.get("points", []))
            feed_text = (
                f"**{ticker}** — {label} | Key level {key_level if key_level is not None else '—'} | "
                f"Target {row.get('measured_target', '—')} | Vol confirms: {row.get('volume_confirms')} | "
                f"RSI divergence: {row.get('rsi_divergence')}"
            )
            msg_lines = [
                f"📐 **PATTERN DETECTED: {ticker}** — {label}",
                "",
                points_txt,
                f"Key level: {key_level if key_level is not None else '—'} | Measured target: {row.get('measured_target', '—')}",
                f"Volume confirms: {row.get('volume_confirms')} | RSI divergence: {row.get('rsi_divergence')} | "
                f"Pattern fit (R²): {row.get('pattern_r2') if row.get('pattern_r2') is not None else '—'}",
            ]
            notify("pattern_detection_alert", "PatternDetector", feed_text, nextcloud_text="\n".join(msg_lines), conn=conn)
            orch.record_alert_fired("PatternDetector", gate_key, severity, reason, conn)
            fired += 1

        notify("pattern_detection_job", "Success", f"Pattern Detection complete — {len(results)} candidate(s), {fired} alert(s) fired.")
    except Exception as e:
        logger.error("Pattern Detection job failed: %s", e)
        notify("pattern_detection_job", "Error", f"Pattern Detection job failed: {e}", level="error")
    finally:
        if conn:
            conn.close()
        _mark_job_done(job_label("pattern_detection_job"))
        record_job_run("pattern_detection_job")


def run_pattern_detection_accuracy_fill_job():
    from patterns.pattern_detection_engine import fill_pattern_outcomes
    _mark_job_started(job_label("pattern_detection_accuracy_fill_job"))
    try:
        count = fill_pattern_outcomes()
        log_sched_notification("Scheduler", f"{job_label('pattern_detection_accuracy_fill_job')}: resolved {count} predictions.")
    except Exception as e:
        logger.error("Pattern Detection accuracy fill job failed: %s", e)
        log_sched_notification("Error", f"{job_label('pattern_detection_accuracy_fill_job')} failed: {e}")
    finally:
        _mark_job_done(job_label("pattern_detection_accuracy_fill_job"))
        record_job_run("pattern_detection_accuracy_fill_job")


def run_pattern_detection_backfill_job():
    from patterns.pattern_detection_engine import backfill_historical_patterns
    _mark_job_started(job_label("pattern_detection_backfill_source"))
    try:
        backfill_historical_patterns()
    except Exception as e:
        logger.error("Pattern Detection historical backfill failed: %s", e)
        log_sched_notification("Error", f"{job_label('pattern_detection_backfill_source')} failed: {e}")
    finally:
        _mark_job_done(job_label("pattern_detection_backfill_source"))


def run_market_regime_hmm_job():
    from macro.regime_engine import run_price_regime_hmm
    _mark_job_started(job_label("market_regime_hmm_source"))
    try:
        result = run_price_regime_hmm()
        if result:
            log_sched_notification("Success", f"Market Regime (HMM): {result['label']} as of {result['date']}.")
        else:
            log_sched_notification("Error", "Market Regime (HMM) produced no result — see the application log.")
    except Exception as e:
        logger.error("Market Regime (HMM) run failed: %s", e)
        log_sched_notification("Error", f"Market Regime (HMM) run failed: {e}")
    finally:
        _mark_job_done(job_label("market_regime_hmm_source"))


def run_pairs_spread_universe_scan():
    """On-demand only (no scheduler job, no alerting) — a full market-universe correlation
    scan is too expensive to run automatically every night, and firing alerts off a scan the
    operator didn't ask for and may not repeat would defeat the dedup/cooldown model, which
    assumes a recurring scan cadence."""
    from tools.pairs_spread_engine import PairsSpreadEngine, SCOPE_UNIVERSE
    config = load_config()
    _mark_job_started(job_label("pairs_spread_universe_source"))
    try:
        engine = PairsSpreadEngine(config)
        results = engine.run_scan(scope=SCOPE_UNIVERSE)
        log_sched_notification("Success", f"Pairs Spread Monitor (Universe): {len(results)} pair(s) found.")
    except Exception as e:
        logger.error("Pairs Spread Monitor universe scan failed: %s", e)
        log_sched_notification("Error", f"Pairs Spread Monitor (Universe) scan failed: {e}")
    finally:
        _mark_job_done(job_label("pairs_spread_universe_source"))


def run_universe_csv_import_scan(tickers: list[str]) -> None:
    _mark_job_started(job_label("universe_csv_import_source"))
    try:
        run_daily_quant_scan(tickers, scan_type='sideload')
    except Exception as e:
        logger.error("Manual Local File Import quant scan failed: %s", e)
        log_sched_notification("Error", f"Manual Local File Import quant scan failed: {e}")
    finally:
        _mark_job_done(job_label("universe_csv_import_source"))


def run_etf_predictor_job(config_id: int, fill_actuals: bool = False) -> None:
    job_type = "post" if fill_actuals else "pre"
    job_id = f"etf_predictor_{config_id}_{job_type}_job"
    job_name = job_label(job_id)
    _mark_job_started(job_name, job_id)
    log_sched_notification("Scheduler", f"Started {job_name} ({job_type})...")
    try:
        from ml.etf_predictor_engine import fill_actuals_for_config, run_prediction
        if fill_actuals:
            fill_actuals_for_config(config_id)
            result = run_prediction(config_id)
        else:
            result = run_prediction(config_id)
        if result.get("status") != "success":
            log_sched_notification("Warning", f"{job_name}: {result.get('error', 'unknown error')}")
            return
        predicted = result.get("predicted_price")
        change = result.get("predicted_change_pct", 0)
        signal = result.get("signal_source", "")
        target = result.get("next_open_date", "")
        cfg_db = result.get("etf_info", {})
        ticker_label = cfg_db.get("name", str(config_id))
        sign = "+" if change >= 0 else ""
        log_sched_notification(
            "Success",
            f"{ticker_label} Predictor — {target}: {predicted:.4f} ({sign}{change:.2f}%) | signal: {signal}",
        )
    except Exception as e:
        logger.error("ETF predictor job %s failed: %s", job_id, e)
        log_sched_notification("Error", f"{job_name} failed: {e}")
    finally:
        _mark_job_done(job_name)
        record_job_run(job_id)


def run_etf_predictor_fill_actuals_job(config_id: int) -> None:
    job_id = f"etf_predictor_{config_id}_post_job"
    job_name = job_label(job_id)
    _mark_job_started(job_name, job_id)
    try:
        from ml.etf_predictor_engine import fill_actuals_for_config
        fill_actuals_for_config(config_id)
        log_sched_notification("Success", f"{job_name}: actuals filled.")
    except Exception as e:
        logger.error("ETF predictor %s fill-actuals failed: %s", config_id, e)
        log_sched_notification("Error", f"{job_name} fill-actuals failed: {e}")
    finally:
        _mark_job_done(job_name)


def register_etf_predictor_jobs(config: dict) -> None:
    config_id = config["id"]
    if not config.get("enabled") or config.get("deleted_at"):
        return
    pre_time = config.get("pre_run_time", "13:30")
    post_time = config.get("post_run_time", "22:00")
    try:
        pre_h, pre_m = map(int, pre_time.split(":"))
        scheduler.add_job(
            run_etf_predictor_job,
            CronTrigger(day_of_week="mon-fri", hour=pre_h, minute=pre_m, timezone=timezone.utc),
            id=f"etf_predictor_{config_id}_pre_job",
            kwargs={"config_id": config_id, "fill_actuals": False},
            replace_existing=True,
            misfire_grace_time=300,
        )
        logger.info("ETF predictor %s pre-job scheduled at %s UTC.", config_id, pre_time)
    except Exception as e:
        logger.error("Failed to register ETF predictor %s pre-job: %s", config_id, e)
    try:
        post_h, post_m = map(int, post_time.split(":"))
        scheduler.add_job(
            run_etf_predictor_job,
            CronTrigger(day_of_week="mon-fri", hour=post_h, minute=post_m, timezone=timezone.utc),
            id=f"etf_predictor_{config_id}_post_job",
            kwargs={"config_id": config_id, "fill_actuals": True},
            replace_existing=True,
            misfire_grace_time=300,
        )
        logger.info("ETF predictor %s post-job scheduled at %s UTC.", config_id, post_time)
    except Exception as e:
        logger.error("Failed to register ETF predictor %s post-job: %s", config_id, e)


def unregister_etf_predictor_jobs(config_id: int) -> None:
    """Remove pre/post jobs for a given ETF predictor config. Silently ignores missing jobs."""
    from apscheduler.jobstores.base import JobLookupError
    for suffix in ("pre", "post"):
        try:
            scheduler.remove_job(f"etf_predictor_{config_id}_{suffix}_job")
        except (JobLookupError, Exception):
            pass


def _latest_price_point(account_id: int) -> tuple | None:
    row = get_latest_price(account_id)
    return (row["price_date"], row["price"]) if row else None


def _run_account_scraper_job(account_id: int) -> None:
    job_id = f"account_scraper_{account_id}_job"
    acc = get_account(account_id)
    job_name = f"Account Price Scraper — {acc['name'] if acc else account_id}"
    _mark_job_started(job_name, job_id)
    try:
        from accounts.account_scraper_engine import run_scrape_for_account
        before = _latest_price_point(account_id)
        result = run_scrape_for_account(account_id)
        if result.get("status") != "success":
            log_sched_notification("Warning", f"{job_name}: {result.get('message', 'unknown error')}")
            return
        if _latest_price_point(account_id) == before:
            return
        resnapshot_account(account_id)
        log_sched_notification("Success", f"{job_name}: price={result['price']}")
    except Exception as e:
        logger.error("Account scraper job %s failed: %s", job_id, e)
        log_sched_notification("Error", f"{job_name} failed: {e}")
    finally:
        _mark_job_done(job_name)
        record_job_run(job_id)


def register_account_scraper_job(account: dict) -> None:
    if not account.get("scraper_enabled") or not account.get("scraper_url") or not account.get("scraper_selector"):
        return
    account_id = account["id"]
    try:
        import time_engine
        hour, minute = map(int, (account.get("scrape_time") or "02:00").split(":"))
        interval = account.get("scrape_interval_hours") or 24
        hours = ",".join(str(h) for h in range(hour % interval, 24, interval))
        scheduler.add_job(
            _run_account_scraper_job,
            CronTrigger(hour=hours, minute=minute, timezone=time_engine.get_user_tz()),
            id=f"account_scraper_{account_id}_job",
            kwargs={"account_id": account_id},
            replace_existing=True,
            misfire_grace_time=300,
        )
        logger.info("Account scraper job registered for account %s at minute %02d of hour(s) %s.", account_id, minute, hours)
    except Exception as e:
        logger.error("Failed to register account scraper job for account %s: %s", account_id, e)


def unregister_account_scraper_job(account_id: int) -> None:
    """Remove the scraper job for a given account. Silently ignores a missing job."""
    from apscheduler.jobstores.base import JobLookupError
    try:
        scheduler.remove_job(f"account_scraper_{account_id}_job")
    except (JobLookupError, Exception):
        pass


def _run_account_topup_job(account_id: int) -> None:
    job_id = f"account_autotopup_{account_id}_job"
    acc = get_account(account_id)
    job_name = f"Account Auto Top-up — {acc['name'] if acc else account_id}"
    _mark_job_started(job_name, job_id)
    try:
        if not acc or not acc.get("autotopup_enabled"):
            return
        from db.database import create_pending_topup
        today = datetime.now(timezone.utc).date().isoformat()
        pending_id = create_pending_topup(account_id, today, acc["autotopup_amount"])
        if pending_id is None:
            notify("account_autotopup_status", "Error", f"{job_name}: failed to record pending top-up.", level="error")
            return
        notify("account_autotopup_status", "Success",
               f"{job_name}: {acc['autotopup_amount']} {acc['currency']} due — confirm on the Accounts page.",
               level="info")
    except Exception as e:
        logger.error("Account Auto Top-up job %s failed: %s", job_id, e)
        notify("account_autotopup_status", "Error", f"{job_name} failed: {e}", level="error")
    finally:
        _mark_job_done(job_name)
        record_job_run(job_id)


_AUTOTOPUP_WEEKDAY_NAMES = {1: "mon", 2: "tue", 3: "wed", 4: "thu", 5: "fri"}


def register_account_topup_job(account: dict) -> None:
    if not account.get("autotopup_enabled") or not account.get("autotopup_amount"):
        return
    account_id = account["id"]
    try:
        import time_engine
        frequency = account.get("autotopup_frequency")
        if frequency == "monthly":
            day = int(account["autotopup_day_of_month"])
            trigger = CronTrigger(day=day, hour=8, minute=0, timezone=time_engine.get_user_tz())
        elif frequency == "weekly":
            day_name = _AUTOTOPUP_WEEKDAY_NAMES[int(account["autotopup_day_of_week"])]
            trigger = CronTrigger(day_of_week=day_name, hour=8, minute=0, timezone=time_engine.get_user_tz())
        else:
            logger.error("Account Auto Top-up: unknown frequency %r for account %s", frequency, account_id)
            return
        scheduler.add_job(
            _run_account_topup_job,
            trigger,
            id=f"account_autotopup_{account_id}_job",
            kwargs={"account_id": account_id},
            replace_existing=True,
            misfire_grace_time=300,
        )
        logger.info("Account Auto Top-up job registered for account %s (%s).", account_id, frequency)
    except Exception as e:
        logger.error("Failed to register Account Auto Top-up job for account %s: %s", account_id, e)


def unregister_account_topup_job(account_id: int) -> None:
    """Remove the Auto Top-up job for a given account. Silently ignores a missing job."""
    from apscheduler.jobstores.base import JobLookupError
    try:
        scheduler.remove_job(f"account_autotopup_{account_id}_job")
    except (JobLookupError, Exception):
        pass


_REMINDER_SHORT_MONTHS = {29: (2,), 30: (2,), 31: (2, 4, 6, 9, 11)}


def _reminder_trigger(day_of_month: int):
    tz = time_engine.get_user_tz()
    short_months = _REMINDER_SHORT_MONTHS.get(day_of_month)
    if not short_months:
        return CronTrigger(day=day_of_month, hour=8, minute=0, timezone=tz)
    full_months = ",".join(str(m) for m in range(1, 13) if m not in short_months)
    return OrTrigger([
        CronTrigger(day=day_of_month, month=full_months, hour=8, minute=0, timezone=tz),
        CronTrigger(day="last", month=",".join(str(m) for m in short_months), hour=8, minute=0, timezone=tz),
    ])


def _run_account_reminder_job(reminder_id: int) -> None:
    job_id = f"account_reminder_{reminder_id}_job"
    job_name = reminder_job_display_name(reminder_id, job_label("account_reminder_dynamic"))
    _mark_job_started(job_name, job_id)
    try:
        created = create_due_reminder(reminder_id)
        if created:
            notify("account_reminder_status", "Success",
                   f"{created['account_name']}: {created['title']} is pending — record or dismiss it on the account page.",
                   level="info")
    except Exception as e:
        logger.error("Pension Reminders job %s failed: %s", job_id, e)
        notify("account_reminder_status", "Error", f"{job_name} failed: {e}", level="error")
    finally:
        _mark_job_done(job_name)
        record_job_run(job_id)


def register_account_reminder_job(reminder: dict) -> None:
    if not reminder.get("enabled"):
        return
    reminder_id = reminder["id"]
    try:
        scheduler.add_job(
            _run_account_reminder_job,
            _reminder_trigger(int(reminder["day_of_month"])),
            id=f"account_reminder_{reminder_id}_job",
            kwargs={"reminder_id": reminder_id},
            replace_existing=True,
            misfire_grace_time=300,
        )
        logger.info("Pension Reminders job registered for reminder %s.", reminder_id)
    except Exception as e:
        logger.error("Failed to register Pension Reminders job for reminder %s: %s", reminder_id, e)


def unregister_account_reminder_job(reminder_id: int) -> None:
    from apscheduler.jobstores.base import JobLookupError
    try:
        scheduler.remove_job(f"account_reminder_{reminder_id}_job")
    except (JobLookupError, Exception):
        pass


def run_forensic_quarterly_fetch_job():
    # GUI name: "Forensic Quarterly Data Fetch". Canonical scheduled-job name lives in scheduling.scheduler_manifest.JOB_GRAPH.
    import time as _time
    from universe import forensic_engine
    _mark_job_started(job_label("forensic_quarterly_fetch_job"))
    try:
        log_sched_notification("Scheduler", "Forensic Quarterly Data Fetch started...")
        engine = DataEngine()
        tickers = engine.get_all_tickers()
        if not tickers:
            log_sched_notification("Info", "Forensic Quarterly Data Fetch: no tickers found.")
            return
        now_utc = datetime.now(timezone.utc)

        non_equity_tickers: set = set()
        try:
            non_equity_tickers = forensic_engine.non_equity_tickers()
        except Exception:
            pass

        fetched = skipped = errors = 0
        for ticker in tickers:
            if ticker in non_equity_tickers or not safe_ticker_filename(ticker):
                skipped += 1
                continue
            if forensic_engine.statements_are_fresh(ticker, now_utc):
                skipped += 1
                continue
            try:
                if not forensic_engine.fetch_statements(ticker, now_utc):
                    log_sched_notification("Warning", f"{job_label('forensic_quarterly_fetch_job')}: {ticker} — Yahoo Finance returned no complete annual statements (sparse coverage, newly listed or a rate limit). Skipping.")
                    errors += 1
                    continue
                fetched += 1
                _time.sleep(0.5)
            except Exception as e:
                log_sched_notification("Warning", f"{job_label('forensic_quarterly_fetch_job')} failed for {ticker}: {e}")
                errors += 1
        log_sched_notification("Success", f"Forensic Quarterly Data Fetch complete — {fetched} fetched, {skipped} skipped (fresh), {errors} errors.")
    except Exception as e:
        logger.error("Forensic Quarterly Data Fetch failed: %s", e)
        log_sched_notification("Error", f"Forensic Quarterly Data Fetch failed: {e}")
    finally:
        _mark_job_done(job_label("forensic_quarterly_fetch_job"))
        record_job_run("forensic_quarterly_fetch_job")


def run_forensic_scores_job():
    # GUI name: "Forensic Accounting Scores". Canonical scheduled-job name lives in scheduling.scheduler_manifest.JOB_GRAPH.
    from helpers.fundamentals_helpers import ALTMAN_Z_DISTRESS
    from universe import forensic_engine
    _mark_job_started(job_label("forensic_scores_job"))
    try:
        log_sched_notification("Scheduler", "Forensic Accounting Scores started...")
        engine = DataEngine()
        tickers = engine.get_all_tickers()
        if not tickers:
            log_sched_notification("Info", "Forensic Accounting Scores: no tickers found.")
            return

        scored = alerts = errors = 0
        now_ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

        for ticker in tickers:
            try:
                result = forensic_engine.score_ticker(ticker, now_ts)
                if result is None:
                    continue
                company_name = result["company_name"]
                piotroski, altman, beneish = result["piotroski"], result["altman"], result["beneish"]

                scored += 1

                flag_lines = []
                if piotroski is not None and piotroski < 4:
                    flag_lines.append(
                        f"  • Piotroski F-Score: {int(piotroski)}/9 — scored below 4, indicating deterioration "
                        f"across profitability, leverage, or efficiency metrics. "
                        f"A score under 4 historically precedes fundamental decline."
                    )
                if altman is not None and altman < ALTMAN_Z_DISTRESS:
                    flag_lines.append(
                        f"  • Altman Z-Score: {altman:.2f} — in the distress zone (< {ALTMAN_Z_DISTRESS}). "
                        f"This bankruptcy-prediction model flags a financial profile statistically similar "
                        f"to companies that later failed."
                    )
                if beneish is not None and beneish > -1.78:
                    flag_lines.append(
                        f"  • Beneish M-Score: {beneish:.3f} — above the −1.78 manipulation threshold. "
                        f"The Beneish model detects statistical patterns in annual filings consistent with "
                        f"earnings manipulation (e.g. inflated receivables, margin compression, aggressive accruals). "
                        f"This is a statistical signal, not a confirmed finding — review the annual report."
                    )

                if flag_lines:
                    alert_lines = [
                        f"⚠️ Forensic Accounting Alert — {company_name} ({ticker})",
                        f"The monthly Forensic Accounting Scores engine has flagged this holding:",
                        "",
                    ] + flag_lines + [
                        "",
                        f"Scores are derived from annual financial statements via {result['source_label']}. "
                        f"Review the latest annual report before acting. "
                        f"Source: Forensic Accounting Scores engine.",
                    ]
                    alert_msg = "\n".join(alert_lines)
                    alert_conn = None
                    try:
                        alert_conn = get_connection()
                        notify("forensic_alert", "Forensic Alert", alert_msg, conn=alert_conn)
                    finally:
                        if alert_conn:
                            alert_conn.close()
                    alerts += 1

            except Exception as e:
                log_sched_notification("Warning", f"{job_label('forensic_scores_job')} failed for {ticker}: {e}")
                errors += 1

        log_sched_notification("Success", f"Forensic Accounting Scores complete — {scored} scored, {alerts} alerts fired, {errors} errors.")
    except Exception as e:
        logger.error("Forensic Accounting Scores failed: %s", e)
        log_sched_notification("Error", f"Forensic Accounting Scores failed: {e}")
    finally:
        _mark_job_done(job_label("forensic_scores_job"))
        record_job_run("forensic_scores_job")


def run_etf_actual_fill_job() -> None:
    """Always-on: fills actuals for all active ETF predictor configs."""
    log_sched_notification("Scheduler", f"Started {job_label('etf_predictor_actual_fill_job')}...")
    try:
        from ml.etf_predictor_engine import fill_all_actuals
        fill_all_actuals()
        log_sched_notification("Success", f"{job_label('etf_predictor_actual_fill_job')} complete.")
    except Exception as e:
        log_sched_notification("Error", f"{job_label('etf_predictor_actual_fill_job')} failed: {e}")
    finally:
        record_job_run("etf_predictor_actual_fill_job")


def run_system_check_job():
    log_sched_notification("Scheduler", "Started System Configuration Check...")
    try:
        check_overdue()
    except Exception as e:
        logger.error("Overdue provider check failed: %s", e)
    try:
        issues = run_system_checks()
        for issue in issues:
            level = "Error" if issue["level"] == "error" else "Warning"
            key_marker = f"[system-check:{issue['key']}]"
            conn = None
            try:
                conn = get_connection()
                already = conn.execute(
                    "SELECT 1 FROM system_notifications WHERE message_text LIKE ?"
                    " AND timestamp > datetime('now', '-23 hours')",
                    (f"%{key_marker}%",)
                ).fetchone()
            finally:
                if conn:
                    conn.close()
            if not already:
                log_sched_notification(level, f"{key_marker} {issue['message']}")
        label = f"{len(issues)} issue(s) found." if issues else "No issues found."
        sched_level = "Warning" if issues else "Success"
        log_sched_notification(sched_level, f"System Configuration Check: {label}")
    except Exception as e:
        logger.error("System Check Job Failed: %s", e)
        log_sched_notification("Error", f"{job_label('system_check_job')} failed: {e}")
    finally:
        record_job_run('system_check_job')


def run_treasury_auction_check(slot: str) -> None:
    job_id = f"macro_auction_job_{slot}"
    _mark_job_started(job_label(job_id))
    try:
        log_sched_notification("Scheduler", f"Started Sovereign Debt Auction Monitor ({slot.upper()})...")
        new_count = check_auction_results()
        log_sched_notification("Success", f"Sovereign Debt Auction Monitor ({slot.upper()}) complete: {new_count} new result(s).")
    except Exception as e:
        logger.error("Sovereign Debt Auction Monitor (%s) failed: %s", slot, e)
        log_sched_notification("Error", f"Sovereign Debt Auction Monitor ({slot.upper()}) failed: {e}")
    finally:
        _mark_job_done(job_label(job_id))
        record_job_run(job_id)


# Imported last (not at module top) — scheduling/scheduler_engine.py itself imports every run_* function
# from this module, so importing it before they're all defined deadlocks the circular import.
from scheduling.scheduler_engine import (
    scheduler, record_job_run, log_sched_notification,
    _mark_job_started, _mark_job_done, _run_tracked_job, _record_job_duration, is_job_running, chain_after_run,
)
