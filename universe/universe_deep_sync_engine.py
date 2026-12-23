# ML inference (Stage 4) requires fundamentals (Stage 1) + momentum backfill (Stage 3) + technicals (Stage 2) — order is mandatory.
import logging
from datetime import datetime, timezone
from typing import List

from config import load_config
from db.database import get_connection, log_notification
from scheduling.scheduler_manifest import job_label

logger = logging.getLogger(__name__)


def _stage_done(scan_date: str, scan_type: str) -> bool:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT 1 FROM quant_scan_states WHERE scan_date = ? AND scan_type = ? AND status = 'COMPLETED'",
            (scan_date, scan_type)
        )
        return cursor.fetchone() is not None
    finally:
        if conn:
            conn.close()


def _mark_stage_done(scan_date: str, scan_type: str) -> None:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO quant_scan_states (scan_date, scan_type, last_processed_ticker, status) "
            "VALUES (?, ?, '', 'COMPLETED') ON CONFLICT(scan_date, scan_type) DO UPDATE SET status = 'COMPLETED'",
            (scan_date, scan_type)
        )
        conn.commit()
    finally:
        if conn:
            conn.close()


def _get_universe_target_tickers(freetrade_firewall: bool) -> List[str]:
    # Different from universe.universe_fundamentals_engine._get_pending_tickers: includes HARDCODED rows so portfolio/watchlist technicals stay fresh.
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        firewall_clause = "AND is_freetrade = 1" if freetrade_firewall else ""
        query = f"""
            SELECT ticker
            FROM market_universe
            WHERE is_index = 1
              {firewall_clause}
            ORDER BY ticker
        """
        cursor.execute(query)
        return [r['ticker'] for r in cursor.fetchall()]
    finally:
        if conn:
            conn.close()


def run_universe_deep_sync() -> bool:
    """4-stage weekly pipeline: fundamentals → technicals → momentum backfill → ML inference. True when every stage is OK; else it has sent its own Warning."""
    config = load_config()
    freetrade_firewall: bool = bool(
        config.get("UI_PREFERENCES", {}).get("FREETRADE_ONLY_MODE", False)
    )

    target_tickers: List[str] = _get_universe_target_tickers(freetrade_firewall)
    if not target_tickers:
        msg = (
            f"{job_label('universe_deep_sync_job')} aborted: no eligible target tickers found. "
            "Check market_universe table and is_index flag."
        )
        logger.warning(msg)
        log_notification("Warning", msg)
        return False

    today_str = datetime.now(timezone.utc).strftime('%Y-%m-%d')

    firewall_note = (
        " (Freetrade firewall: ON)" if freetrade_firewall else " (Freetrade firewall: OFF)"
    )
    log_notification(
        "Scheduler",
        f"{job_label('universe_deep_sync_job')} started — {len(target_tickers)} target tickers{firewall_note}."
    )
    logger.info("Universe Deep Sync started — %s tickers%s", len(target_tickers), firewall_note)

    stage_status: dict = {
        "fundamentals":       "PENDING",
        "technicals":         "PENDING",
        "momentum_backfill":  "PENDING",
        "ml_inference":       "PENDING",
    }

    logger.info("[Stage 1/4] Universe fundamentals sync starting...")
    if _stage_done(today_str, 'deep_sync_s1'):
        stage_status["fundamentals"] = "OK"
        logger.info("[Stage 1/4] Fundamentals sync skipped (already completed today).")
    else:
        try:
            from universe.universe_fundamentals_engine import run_universe_fundamentals_sync
            # batch_size=2000 effectively means "process all pending" — queue bounded by universe size (~600 tickers).
            run_universe_fundamentals_sync(
                batch_size=2000,
                freetrade_firewall=freetrade_firewall,
            )
            _mark_stage_done(today_str, 'deep_sync_s1')
            stage_status["fundamentals"] = "OK"
            logger.info("[Stage 1/4] Fundamentals sync completed.")
        except Exception as e:
            stage_status["fundamentals"] = f"FAILED ({type(e).__name__})"
            logger.error("[Stage 1/4] Fundamentals stage FAILED: %s", e, exc_info=True)
            log_notification(
                "Error",
                f"{job_label('universe_deep_sync_job')} — Stage 1 (Fundamentals) failed: {e}"
            )

    logger.info("[Stage 2/4] Technicals quant scan starting...")
    if _stage_done(today_str, 'universe_deep_sync'):
        stage_status["technicals"] = "OK"
        logger.info("[Stage 2/4] Technicals scan skipped (already completed today).")
    else:
        try:
            from quant.quant_engine import run_daily_quant_scan
            # Distinct scan_type isolates this pipeline's resumability state from the daily scan (which uses 'daily').
            if run_daily_quant_scan(target_tickers, scan_type='universe_deep_sync'):
                stage_status["technicals"] = "OK"
                logger.info("[Stage 2/4] Technicals scan completed.")
            else:
                stage_status["technicals"] = "FAILED (Quant Scan)"
        except Exception as e:
            stage_status["technicals"] = f"FAILED ({type(e).__name__})"
            logger.error("[Stage 2/4] Technicals stage FAILED: %s", e, exc_info=True)
            log_notification(
                "Error",
                f"{job_label('universe_deep_sync_job')} — Stage 2 (Technicals) failed: {e}"
            )

    logger.info("[Stage 3/4] Momentum/Vol/RS backfill starting...")
    if _stage_done(today_str, 'deep_sync_s4'):
        stage_status["momentum_backfill"] = "OK"
        logger.info("[Stage 3/4] Momentum backfill skipped (already completed today).")
    else:
        try:
            from ml.ml_backfill_engine import run_historical_backfill
            # Without this stage, Stage 4 silently skips every universe ticker because the 18-feature ML input set is incomplete.
            run_historical_backfill(tickers=target_tickers)
            _mark_stage_done(today_str, 'deep_sync_s4')
            stage_status["momentum_backfill"] = "OK"
            logger.info("[Stage 3/4] Momentum backfill completed.")
        except Exception as e:
            stage_status["momentum_backfill"] = f"FAILED ({type(e).__name__})"
            logger.error("[Stage 3/4] Momentum backfill stage FAILED: %s", e, exc_info=True)
            log_notification(
                "Error",
                f"{job_label('universe_deep_sync_job')} — Stage 3 (Momentum Backfill) failed: {e}"
            )

    logger.info("[Stage 4/4] ML inference starting...")
    if _stage_done(today_str, 'deep_sync_s5'):
        stage_status["ml_inference"] = "OK"
        logger.info("[Stage 4/4] ML inference skipped (already completed today).")
    else:
        try:
            from ml.ml_inference_engine import update_daily_ml_predictions
            unscored = update_daily_ml_predictions(target_tickers)
            if unscored is None or len(unscored) == len(set(target_tickers)):
                stage_status["ml_inference"] = "FAILED (no ticker scored)"
                logger.error("[Stage 4/4] ML inference scored none of the %s tickers.", len(set(target_tickers)))
            else:
                _mark_stage_done(today_str, 'deep_sync_s5')
                stage_status["ml_inference"] = "OK"
                logger.info("[Stage 4/4] ML inference completed: %s of %s tickers scored.",
                            len(set(target_tickers)) - len(unscored), len(set(target_tickers)))
        except Exception as e:
            stage_status["ml_inference"] = f"FAILED ({type(e).__name__})"
            logger.error("[Stage 4/4] ML inference stage FAILED: %s", e, exc_info=True)
            log_notification(
                "Error",
                f"{job_label('universe_deep_sync_job')} — Stage 4 (ML Inference) failed: {e}"
            )

    summary_line = " | ".join(f"{k}={v}" for k, v in stage_status.items())
    all_ok: bool = all(v == "OK" for v in stage_status.values())

    if all_ok:
        msg = f"{job_label('universe_deep_sync_job')} COMPLETED. {summary_line}"
        log_notification("Success", msg)
        logger.info(msg)
    else:
        msg = f"{job_label('universe_deep_sync_job')} FINISHED WITH FAILURES. {summary_line}"
        log_notification("Warning", msg)
        logger.warning(msg)
    return all_ok


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
    )
    run_universe_deep_sync()
