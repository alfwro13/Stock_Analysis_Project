import logging
import os
import pandas as pd
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

import time_engine
from fastapi import APIRouter, BackgroundTasks, Depends, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from api.deps import job_busy_response, limiter, _error_500, require_step_up

from config import BASE_DIR, DATA_DIR, update_config_atomic
from db.database import get_connection, get_ml_inference_tickers, get_universe_tickers, log_notification
from scheduling.scheduler_engine import (
    run_update_pipeline, run_ghostfolio_sync, run_freetrade_sync,
    start_freetrade_enrichment, freetrade_enrichment_running,
    reload_scheduler, run_sentiment_scan, run_index_scraper,
    run_fundamentals_profiler, run_universe_deep_sync_job,
    run_xray_risk_cache_job, run_anomaly_training_job, record_job_run,
    run_maintenance_engine, run_manual_job, get_all_job_last_runs,
    scheduler_quiesced, run_universe_csv_import_scan, log_sched_notification, run_tail_risk_scan,
)
from ops.maintenance_engine import MaintenanceEngine
from ops.backup_engine import RESTORE_BUSY_MESSAGE, RestoreBusy, get_backup_status, restore_backup, run_backup
from accounts.ghostfolio_sync import GhostfolioSyncEngine
from data_engine import DataEngine
from quant.quant_engine import run_daily_quant_scan
from risk.earnings_vol_engine import run_earnings_vol_scan
from universe.universe_engine import update_market_universe
from utils import INVALID_TICKER_MESSAGE, is_valid_ticker
from ml.ml_backfill_engine import run_historical_backfill
from ml.ml_inference_engine import alert_unscored_holdings, update_daily_ml_predictions, score_quantile_predictions
from job_process import ChildJobFailed, run_child_job
from accounts.freetrade_engine import enrichment_breakdown
from accounts.freetrade_eu import MAPPING_MESSAGES, MappingError, YahooCheckFailed, eu_listings_for_review, is_fund_entry, set_manual_mapping
from constants import FREETRADE_SYMBOL_MAX_CHARS
from universe.profile_engine import get_profiler_queue_breakdown, load_blacklist, remove_from_blacklist
from macro.macro_calendar_engine import update_macro_calendar
from macro.macro_data_engine import update_macro_indicators
from macro.macro_ai_engine import MacroAIEngine

logger = logging.getLogger(__name__)

triggers_router = APIRouter()

IMPORT_DIR = BASE_DIR / "tools" / "data" / "imports"


class ImportRequest(BaseModel):
    filename: str


class RestoreBackupRequest(BaseModel):
    filename: str
    trust_unhashed: bool = False


class BlacklistRemoveRequest(BaseModel):
    tickers: List[str] = Field(min_length=1, max_length=200)


class FreetradeEuMappingRequest(BaseModel):
    country: str = Field(pattern=r"^[A-Z]{2}$")
    symbol: str = Field(min_length=1, max_length=FREETRADE_SYMBOL_MAX_CHARS)
    ticker: Optional[str] = Field(default=None, max_length=FREETRADE_SYMBOL_MAX_CHARS)


def bg_execute_quant_scan():
    engine = DataEngine()
    tickers = engine.get_all_tickers()

    if tickers:
        run_daily_quant_scan(tickers)
        update_daily_ml_predictions(tickers)
        run_tail_risk_scan(tickers)

def bg_execute_earnings_scan():
    engine = DataEngine()
    tickers = engine.get_all_tickers()
    try:
        run_earnings_vol_scan(tickers)
    finally:
        record_job_run('weekend_earnings_vol_scan_job')

def bg_execute_universe_quant_scan():
    tickers = get_universe_tickers()
    if not tickers:
        logger.warning("Universe is empty. Please trigger a Universe Update first.")
        return
    run_daily_quant_scan(tickers, scan_type='universe')

def bg_execute_ml_training():
    try:
        run_child_job("global_model_training")
    except ChildJobFailed as e:
        logger.error("ML Global Training Failed: %s", e)
        log_sched_notification("Error", f"ML Global Training failed: {e}")

def bg_execute_ml_inference():
    tickers = get_ml_inference_tickers()
    if not tickers:
        engine = DataEngine()
        tickers = engine.get_all_tickers()

    if tickers:
        run_daily_quant_scan(tickers, scan_type='universe_refresh', read_only=True)
        alert_unscored_holdings(update_daily_ml_predictions(tickers))
        score_quantile_predictions(tickers)

def bg_init_macro_pipeline():
    try:
        logger.info("Starting Macro AI Initialization Sequence...")

        update_macro_calendar()
        update_macro_indicators()

        from macro.regime_engine import calculate_systemic_macro_threat, calculate_market_regime
        calculate_systemic_macro_threat()
        calculate_market_regime()

        ai_engine = MacroAIEngine()
        try:
            ai_engine.train_regime_clustering()
            ai_engine.train_consensus_miss_probability()
            ai_engine.train_volatility_magnitude()
            scan_date = time_engine.now_local().strftime('%Y-%m-%d')
            ai_engine.run_macro_inference(scan_date)
        finally:
            ai_engine.close()

        update_config_atomic({"SCHEDULING": {"MACRO_ENGINE": {"INITIALIZED": True}}})

        log_notification("Success", "Macro AI Pipeline successfully initialized and trained.")
    except Exception as e:
        logger.error("Macro AI Pipeline initialization failed: %s", e)
        log_notification("Error", f"Macro AI Pipeline Initialization failed: {e}")

def bg_run_macro_pipeline():
    try:
        logger.info("Starting Macro AI Run Sequence...")

        update_macro_calendar()
        update_macro_indicators()

        from macro.regime_engine import calculate_systemic_macro_threat, calculate_market_regime
        calculate_systemic_macro_threat()
        calculate_market_regime()

        ai_engine = MacroAIEngine()
        try:
            ai_engine.train_regime_clustering()
            ai_engine.train_consensus_miss_probability()
            ai_engine.train_volatility_magnitude()
            scan_date = time_engine.now_local().strftime('%Y-%m-%d')
            ai_engine.run_macro_inference(scan_date)
        finally:
            ai_engine.close()

        log_notification("Success", "Macro AI Pipeline executed successfully.")
    except Exception as e:
        logger.error("Macro AI Pipeline execution failed: %s", e)
        log_notification("Error", f"Macro AI Pipeline execution failed: {e}")


@triggers_router.post("/macro/init-pipeline")
@limiter.limit("2/minute")
def trigger_macro_init_endpoint(request: Request, background_tasks: BackgroundTasks):
    busy = job_busy_response("macro_calendar_job")
    if busy:
        return busy
    background_tasks.add_task(run_manual_job, "macro_calendar_job", bg_init_macro_pipeline)
    return JSONResponse(content={
        "status": "success",
        "message": "Macro AI Initialization started in the background. Check notifications."
    })

@triggers_router.post("/macro/run-pipeline")
@limiter.limit("2/minute")
def trigger_macro_run_endpoint(request: Request, background_tasks: BackgroundTasks):
    busy = job_busy_response("macro_calendar_job")
    if busy:
        return busy
    background_tasks.add_task(run_manual_job, "macro_calendar_job", bg_run_macro_pipeline)
    return JSONResponse(content={
        "status": "success",
        "message": "Macro AI Run initiated in the background. Check notifications."
    })


@triggers_router.post("/trigger-treasury-auction-check")
@limiter.limit("10/minute")
def trigger_treasury_auction_check_endpoint(request: Request, background_tasks: BackgroundTasks):
    from scheduling.scheduler_engine import run_treasury_auction_check
    busy = job_busy_response("macro_auction_job_am")
    if busy:
        return busy
    background_tasks.add_task(run_manual_job, "macro_auction_job_am", run_treasury_auction_check, "am")
    return JSONResponse(content={
        "status": "success",
        "message": "Sovereign Debt Auction Monitor check initiated in the background. Check System Notifications for progress updates."
    })

@triggers_router.get("/macro-regime-allocation")
@limiter.limit("30/minute")
def get_macro_regime_allocation(request: Request):
    """Returns regime label, ideal allocation, portfolio alignment score (0–100), and 90-day history."""
    from macro.macro_allocator_engine import get_macro_allocation_data
    try:
        data = get_macro_allocation_data()
        return JSONResponse(content=data)
    except Exception as e:
        logger.error("macro-regime-allocation error: %s", e)
        return JSONResponse(status_code=500, content={"status": "error", "message": "Internal error — check server logs."})


@triggers_router.post("/ml/trigger-backfill")
@limiter.limit("2/minute")
def trigger_ml_backfill_endpoint(request: Request, background_tasks: BackgroundTasks):
    busy = job_busy_response("ml_backfill_job")
    if busy:
        return busy
    background_tasks.add_task(run_manual_job, "ml_backfill_job", run_historical_backfill)
    return JSONResponse(content={
        "status": "success",
        "message": "ML Historical Backfill initiated in the background. Check System Notifications."
    })

@triggers_router.post("/ml/trigger-training")
@limiter.limit("2/minute")
def trigger_ml_training_endpoint(request: Request, background_tasks: BackgroundTasks):
    busy = job_busy_response("ml_training_job")
    if busy:
        return busy
    background_tasks.add_task(run_manual_job, "ml_training_job", bg_execute_ml_training)
    return JSONResponse(content={
        "status": "success",
        "message": "Global ML Walk-Forward Training initiated in the background. Check System Notifications."
    })

@triggers_router.post("/ml/trigger-inference")
@limiter.limit("2/minute")
def trigger_ml_inference_endpoint(request: Request, background_tasks: BackgroundTasks):
    busy = job_busy_response("ml_inference_job")
    if busy:
        return busy
    background_tasks.add_task(run_manual_job, "ml_inference_job", bg_execute_ml_inference)
    return JSONResponse(content={
        "status": "success",
        "message": "Daily ML Inference initiated in the background. Check System Notifications."
    })

@triggers_router.post("/ml/trigger-anomaly-training")
@limiter.limit("2/minute")
def trigger_anomaly_training_endpoint(request: Request, background_tasks: BackgroundTasks):
    busy = job_busy_response("anomaly_training_job")
    if busy:
        return busy
    background_tasks.add_task(run_manual_job, "anomaly_training_job", run_anomaly_training_job)
    return JSONResponse(content={
        "status": "success",
        "message": "Isolation Forest anomaly training initiated in the background. Check System Notifications."
    })

@triggers_router.post("/trigger-quant-scan")
@limiter.limit("10/minute")
def trigger_quant_scan_endpoint(request: Request, background_tasks: BackgroundTasks):
    busy = job_busy_response("overnight_quant_scan_job")
    if busy:
        return busy
    background_tasks.add_task(run_manual_job, "overnight_quant_scan_job", bg_execute_quant_scan)
    return JSONResponse(content={
        "status": "success",
        "message": "Portfolio Quant Scan initiated in the background. Check System Notifications for progress updates."
    })

@triggers_router.post("/trigger-earnings-scan")
@limiter.limit("10/minute")
def trigger_earnings_scan_endpoint(request: Request, background_tasks: BackgroundTasks):
    busy = job_busy_response("weekend_earnings_vol_scan_job")
    if busy:
        return busy
    background_tasks.add_task(run_manual_job, "weekend_earnings_vol_scan_job", bg_execute_earnings_scan)
    return JSONResponse(content={
        "status": "success",
        "message": "Earnings Volatility Scan initiated in the background. Check System Notifications for progress updates."
    })

@triggers_router.post("/trigger-universe-update")
@limiter.limit("10/minute")
def trigger_universe_update_endpoint(request: Request, background_tasks: BackgroundTasks):
    busy = job_busy_response("universe_routine_job")
    if busy:
        return busy
    background_tasks.add_task(run_manual_job, "universe_routine_job", update_market_universe)
    return JSONResponse(content={
        "status": "success",
        "message": "Market Universe update initiated in the background. Check System Notifications for progress."
    })

@triggers_router.get("/universe/profiler-status")
async def get_profiler_status():
    """Profiler queue breakdown plus the last scheduler run; top-level pending_count kept for external callers."""
    try:
        breakdown = await run_in_threadpool(get_profiler_queue_breakdown)
        last = (await run_in_threadpool(get_all_job_last_runs)).get("fundamentals_profiler_job") or {}
        last_run = last.get("last_run")
        return JSONResponse(content={
            "status": "success",
            "pending_count": breakdown.get("pending_count", 0),
            "breakdown": breakdown,
            "last_run": {
                "display": time_engine.fmt_stored_utc(last_run),
                "status": last.get("last_status"),
                "duration_sec": last.get("last_duration_sec"),
            },
        })
    except Exception as e:
        logger.error("Failed to compute profiler status: %s", e)
        return _error_500(e)

@triggers_router.get("/universe/blacklist")
def get_universe_blacklist():
    tickers = sorted(load_blacklist())
    return JSONResponse(content={"status": "success", "message": "Blacklist loaded.", "count": len(tickers), "tickers": tickers})

@triggers_router.post("/universe/blacklist/remove")
@limiter.limit("10/minute")
def remove_universe_blacklist(request: Request, body: BlacklistRemoveRequest):
    try:
        removed, not_found = remove_from_blacklist(body.tickers)
    except Exception as e:
        return _error_500(e)
    if not removed:
        return JSONResponse(status_code=404, content={
            "status": "error",
            "message": "None of those tickers are on the blacklist: " + ", ".join(not_found) + ".",
            "removed": [], "not_found": not_found,
        })
    message = "Removed from the blacklist: " + ", ".join(removed) + ". They return on the next universe scrape or nightly pipeline run."
    if not_found:
        message += " Not on the blacklist: " + ", ".join(not_found) + "."
    return JSONResponse(content={"status": "success", "message": message, "removed": removed, "not_found": not_found})

@triggers_router.post("/universe/sync-indices")
@limiter.limit("10/minute")
def trigger_sync_indices_endpoint(request: Request, background_tasks: BackgroundTasks):
    busy = job_busy_response("index_scraper_job")
    if busy:
        return busy
    background_tasks.add_task(run_manual_job, "index_scraper_job", run_index_scraper)
    return JSONResponse(content={
        "status": "success",
        "message": "Index Constituent scraping initiated in the background. Check System Notifications for progress."
    })

@triggers_router.post("/universe/sync-profiler")
@limiter.limit("2/minute")
def trigger_sync_profiler_endpoint(request: Request, background_tasks: BackgroundTasks):
    busy = job_busy_response("fundamentals_profiler_job")
    if busy:
        return busy
    background_tasks.add_task(run_manual_job, "fundamentals_profiler_job", run_fundamentals_profiler)
    return JSONResponse(content={
        "status": "success",
        "message": "Fundamentals Profiler initiated in the background. Check System Notifications for progress."
    })

@triggers_router.post("/universe/deep-sync")
@limiter.limit("2/minute")
def trigger_universe_deep_sync_endpoint(request: Request, background_tasks: BackgroundTasks):
    """
    Manually trigger the unified Universe Deep Sync pipeline.

    Sequences: fundamentals → metadata → technicals → ML inference for the
    full index universe (FTSE100 + S&P500), respecting UI_PREFERENCES.
    FREETRADE_ONLY_MODE for the Freetrade firewall. Returns immediately
    while the pipeline runs in the background (≈30–45 minutes).
    """
    busy = job_busy_response("universe_deep_sync_job")
    if busy:
        return busy
    background_tasks.add_task(run_manual_job, "universe_deep_sync_job", run_universe_deep_sync_job)
    return JSONResponse(content={
        "status": "success",
        "message": (
            "Universe Deep Sync Pipeline initiated in the background. "
            "Sequencing fundamentals → metadata → technicals → ML inference "
            "for the full index universe. Estimated runtime: 30–45 minutes. "
            "Check System Notifications for progress."
        )
    })

@triggers_router.post("/trigger-universe-quant-scan")
@limiter.limit("2/minute")
def trigger_universe_quant_scan_endpoint(request: Request, background_tasks: BackgroundTasks):
    busy = job_busy_response("universe_routine_job")
    if busy:
        return busy
    background_tasks.add_task(run_manual_job, "universe_routine_job", bg_execute_universe_quant_scan)
    return JSONResponse(content={
        "status": "success",
        "message": "Full Universe Quant Scan initiated in the background. This will take over an hour. Check System Notifications for progress."
    })

@triggers_router.post("/trigger-sentiment-scan")
@limiter.limit("10/minute")
def trigger_sentiment_scan_endpoint(request: Request, background_tasks: BackgroundTasks):
    busy = job_busy_response("sentiment_scan_job")
    if busy:
        return busy
    background_tasks.add_task(run_manual_job, "sentiment_scan_job", run_sentiment_scan)
    return JSONResponse(content={
        "status": "success",
        "message": "Sentiment Scan initiated in the background. Check System Notifications for progress."
    })

@triggers_router.get("/universe/imports/list")
def list_importable_csvs():
    try:
        IMPORT_DIR.mkdir(parents=True, exist_ok=True)
        files = [f.name for f in IMPORT_DIR.glob("*.csv")]
        logger.info("Scan found %d CSV files in %s", len(files), IMPORT_DIR)
        return JSONResponse(content={"status": "success", "files": files})
    except Exception as e:
        logger.error("Failed to list import directory %s: %s", IMPORT_DIR, e, exc_info=True)
        return JSONResponse(status_code=500, content={"status": "error", "message": "Failed to list import directory. Check server logs for details."})

@triggers_router.post("/universe/import/server")
@limiter.limit("10/minute")
def import_server_csv(request: Request, body: ImportRequest, background_tasks: BackgroundTasks):
    if not body.filename.endswith('.csv'):
        return JSONResponse(status_code=400, content={"status": "error", "message": "Invalid file type. Only .csv files are supported."})
    if "/" in body.filename or "\\" in body.filename or body.filename in (".", ".."):
        return JSONResponse(status_code=400, content={"status": "error", "message": "Invalid filename."})
    import_root = os.path.realpath(IMPORT_DIR)
    file_path = os.path.realpath(os.path.join(import_root, body.filename))
    if not file_path.startswith(import_root + os.sep):
        return JSONResponse(status_code=400, content={"status": "error", "message": "Invalid filename."})
    busy = job_busy_response("universe_csv_import_source")
    if busy:
        return busy
    conn = None
    try:
        if not os.path.exists(file_path):
            return JSONResponse(status_code=404, content={"status": "error", "message": f"File '{body.filename}' not found on server at {file_path}."})

        df = pd.read_csv(file_path)
        required_cols = ['ticker', 'company_name', 'sector', 'industry', 'currency', 'country', 'exchange']
        for col in required_cols:
            if col not in df.columns:
                return JSONResponse(status_code=400, content={"status": "error", "message": f"Malformed CSV. Missing required column: {col}"})

        df = df.dropna(subset=['ticker'])
        records = []
        skipped = []
        current_time = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        for _, row in df.iterrows():
            ticker = str(row['ticker']).strip()
            if not is_valid_ticker(ticker):
                skipped.append(ticker)
                continue
            records.append((
                ticker,
                str(row['company_name']) if pd.notna(row['company_name']) else 'Unknown',
                str(row['sector']) if pd.notna(row['sector']) else 'Unclassified',
                str(row['industry']) if pd.notna(row['industry']) else 'Unclassified',
                str(row['country']) if pd.notna(row['country']) else 'Unknown',
                str(row['exchange']) if pd.notna(row['exchange']) else 'Unknown',
                current_time
            ))

        conn = get_connection()
        cursor = conn.cursor()
        cursor.executemany('''
            INSERT INTO market_universe
            (ticker, company_name, sector, industry, country, exchange, last_updated)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(ticker) DO UPDATE SET
                company_name = excluded.company_name,
                sector       = excluded.sector,
                industry     = excluded.industry,
                country      = excluded.country,
                exchange     = excluded.exchange,
                last_updated = excluded.last_updated
        ''', records)
        conn.commit()
        background_tasks.add_task(run_manual_job, "universe_csv_import_source", run_universe_csv_import_scan, [r[0] for r in records])
        message = f"Successfully sideloaded {len(records)} assets from '{body.filename}' into the local Market Universe."
        if skipped:
            logger.warning("Universe CSV import %s skipped %d row(s) with an invalid ticker: %r", body.filename, len(skipped), skipped[:20])
            message += f" Skipped {len(skipped)} row(s) with an invalid ticker ({INVALID_TICKER_MESSAGE})."
        return JSONResponse(content={"status": "success", "message": message})
    except Exception as e:
        logger.error("Fatal error executing CSV parser for %s: %s", body.filename, e, exc_info=True)
        return JSONResponse(status_code=500, content={"status": "error", "message": "Fatal error executing CSV parser. Check server logs for details."})
    finally:
        if conn:
            conn.close()


@triggers_router.post("/update")
@limiter.limit("10/minute")
def trigger_update(request: Request, background_tasks: BackgroundTasks):
    busy = job_busy_response("quant_analysis_job")
    if busy:
        return busy
    background_tasks.add_task(run_manual_job, "quant_analysis_job", run_update_pipeline)
    return JSONResponse(content={"status": "success"})

@triggers_router.post("/sync-ghostfolio")
@limiter.limit("10/minute")
def trigger_ghostfolio_sync(request: Request, background_tasks: BackgroundTasks):
    busy = job_busy_response("ghostfolio_sync_job")
    if busy:
        return busy
    background_tasks.add_task(run_manual_job, "ghostfolio_sync_job", run_ghostfolio_sync)
    return JSONResponse(content={"status": "success"})

@triggers_router.post("/trigger-freetrade-sync")
@limiter.limit("10/minute")
def trigger_freetrade_sync_endpoint(request: Request, background_tasks: BackgroundTasks):
    busy = job_busy_response("freetrade_sync_job")
    if busy:
        return busy
    background_tasks.add_task(run_manual_job, "freetrade_sync_job", run_freetrade_sync)
    return JSONResponse(content={
        "status": "success",
        "message": "Freetrade synchronization initiated in the background. Check System Notifications for progress updates."
    })

@triggers_router.post("/trigger-freetrade-enrichment")
@limiter.limit("10/minute")
def trigger_freetrade_enrichment_endpoint(request: Request):
    busy = job_busy_response("freetrade_sync_job")
    if busy:
        return busy
    if not start_freetrade_enrichment():
        return JSONResponse(status_code=409, content={
            "status": "busy", "message": "Freetrade Data Enrichment is already running. Please wait for it to finish.",
        })
    return JSONResponse(content={
        "status": "success",
        "message": "Freetrade Data Enrichment started. It fetches one Freetrade page every 20-40 seconds, so a batch takes hours.",
    })

@triggers_router.get("/universe/freetrade-enrichment-status")
async def get_freetrade_enrichment_status():
    """Freetrade Data Enrichment queue breakdown, whether a run is going, and the last run."""
    try:
        breakdown = await run_in_threadpool(enrichment_breakdown)
        last = (await run_in_threadpool(get_all_job_last_runs)).get("freetrade_enrichment_source") or {}
        return JSONResponse(content={
            "status": "success",
            "breakdown": breakdown,
            "running": freetrade_enrichment_running(),
            "last_run": {"display": time_engine.fmt_stored_utc(last.get("last_run"))},
        })
    except Exception as e:
        logger.error("Failed to compute Freetrade enrichment status: %s", e)
        return _error_500(e)

@triggers_router.get("/universe/freetrade-eu-listings")
async def get_freetrade_eu_listings():
    """EU Freetrade instruments and UK funds left unresolved or mapped by hand, with the counts per status."""
    try:
        return JSONResponse(content={"status": "success", **await run_in_threadpool(eu_listings_for_review)})
    except Exception as e:
        logger.error("Failed to read the Freetrade EU listings: %s", e)
        return _error_500(e)

@triggers_router.post("/universe/freetrade-eu-mapping")
@limiter.limit("20/minute")
def set_freetrade_eu_mapping(request: Request, body: FreetradeEuMappingRequest):
    try:
        result = set_manual_mapping(body.country, body.symbol, body.ticker)
    except LookupError:
        return JSONResponse(status_code=404, content={"status": "error", "message": "Freetrade lists no such EU or UK fund instrument."})
    except MappingError as e:
        return JSONResponse(status_code=422, content={"status": "error", "message": MAPPING_MESSAGES[e.key]})
    except YahooCheckFailed as e:
        logger.warning("Yahoo check of a Freetrade EU mapping for %s/%s failed: %s", body.country, body.symbol, type(e.__cause__).__name__)
        return JSONResponse(status_code=503, content={"status": "error", "message": "Yahoo could not be reached to check the ticker. Try again later."})
    except Exception as e:
        logger.error("Freetrade EU mapping for %s/%s failed: %s", body.country, body.symbol, type(e).__name__)
        return _error_500(e)
    message = (f"{body.country}/{body.symbol} is mapped to {result['ticker']} and flagged as tradable."
               if result["ticker"] else f"The mapping of {body.country}/{body.symbol} is cleared; it is resolved again "
               + ("at the next Freetrade sync." if is_fund_entry(body.country, body.symbol) else "from its Freetrade page."))
    return JSONResponse(content={"status": "success", "message": message, **result})

@triggers_router.post("/maintenance/run")
@limiter.limit("5/minute")
def trigger_maintenance_run(request: Request, background_tasks: BackgroundTasks):
    busy = job_busy_response("maintenance_job")
    if busy:
        return busy
    background_tasks.add_task(run_manual_job, "maintenance_job", run_maintenance_engine)
    return JSONResponse(content={"status": "success", "message": "Maintenance job started in the background. Check System Notifications for the summary."})

@triggers_router.post("/maintenance/dry-run")
@limiter.limit("5/minute")
def trigger_maintenance_dry_run(request: Request):
    try:
        engine = MaintenanceEngine()
        results = engine.dry_run()
        return JSONResponse(content={"status": "success", "results": results})
    except Exception as e:
        logger.exception("Maintenance dry-run failed")
        return _error_500(e)

def bg_execute_backup_run():
    try:
        run_backup(trigger_type="manual")
    finally:
        record_job_run('backup_job')


@triggers_router.post("/backup/run")
@limiter.limit("5/minute")
def trigger_backup_run(request: Request, background_tasks: BackgroundTasks):
    busy = job_busy_response("backup_job")
    if busy:
        return busy
    background_tasks.add_task(run_manual_job, "backup_job", bg_execute_backup_run)
    return JSONResponse(content={"status": "success", "message": "Backup started in the background. Check System Notifications for the summary."})


@triggers_router.get("/backup/status")
def get_backup_status_endpoint():
    try:
        result = get_backup_status()
        if result.get("last_backup"):
            result["last_backup"]["started_at"] = time_engine.fmt_stored_utc(result["last_backup"].get("started_at"))
            result["last_backup"]["finished_at"] = time_engine.fmt_stored_utc(result["last_backup"].get("finished_at"))
        for b in result.get("backups", []):
            b["mtime"] = time_engine.fmt_stored_utc(b.get("mtime"))
        return JSONResponse(content={"status": "success", **result})
    except Exception as e:
        logger.exception("Failed to fetch backup status")
        return _error_500(e)


@triggers_router.post("/backup/restore", dependencies=[Depends(require_step_up)])
@limiter.limit("5/minute")
def trigger_backup_restore(request: Request, body: RestoreBackupRequest):
    try:
        with scheduler_quiesced() as running:
            if running:
                return JSONResponse(
                    status_code=409,
                    content={"status": "busy", "message": f"Cannot restore: {', '.join(running)} is currently running. Please wait for it to complete and try again."},
                )
            result = restore_backup(body.filename, trust_unhashed=body.trust_unhashed)
        if result["status"] == "success":
            return JSONResponse(content=result)
        return JSONResponse(status_code=500, content=result)
    except RestoreBusy:
        return JSONResponse(status_code=409, content={"status": "busy", "message": RESTORE_BUSY_MESSAGE})
    except ValueError as e:
        return JSONResponse(status_code=400, content={"status": "error", "message": str(e)})
    except Exception as e:
        logger.exception("Backup restore failed")
        return _error_500(e)


@triggers_router.post("/ghostfolio/discover")
def trigger_discovery():
    try:
        engine = GhostfolioSyncEngine()
        if not engine.authenticate():
            return JSONResponse(status_code=500, content={"status": "error", "message": "Failed to authenticate with Ghostfolio."})
        accounts = engine.discover_accounts()
        if accounts:
            reload_scheduler()
            return JSONResponse(content={"status": "success", "message": f"Successfully discovered {len(accounts)} active accounts."})
        return JSONResponse(status_code=500, content={"status": "error", "message": "No accounts discovered or network error occurred."})
    except Exception as e:
        logger.exception("Ghostfolio account discovery failed")
        return _error_500(e)
