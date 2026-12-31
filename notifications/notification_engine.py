# GUI name: "Notification Settings". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.
import logging
import threading
import time
import sqlite3
from datetime import datetime, timezone
from typing import Optional

from config import load_config
from constants import (
    NEXTCLOUD_TALK_HEALTH_WARNING_COOLDOWN_SECONDS,
    NEXTCLOUD_TALK_MAX_RETRIES,
    NEXTCLOUD_TALK_RETRY_MAX_AGE_SECONDS,
    NEXTCLOUD_TALK_RETRYABLE_STATUSES,
    NEXTCLOUD_TALK_RETRY_MIN_INTERVAL_SECONDS,
)
from db.database import log_notification as _db_log_notification, can_replay_write, defer_write, get_nextcloud_talk_today, insert_notification, is_auto_read
from notifications import nextcloud_talk

logger = logging.getLogger(__name__)

CHANNELS = ("log_file", "in_app", "nextcloud_talk")

_ON = {"log_file": True, "in_app": True, "nextcloud_talk": True}
_NO_TALK = {"log_file": True, "in_app": True, "nextcloud_talk": False}
LIFECYCLE_DEFAULT = dict(_NO_TALK)

SCHEDULER_STATUS_SOURCE = "scheduler_status"

_LEVELS = {"debug": logging.DEBUG, "info": logging.INFO, "warning": logging.WARNING, "error": logging.ERROR}

# Alert/briefing sources: each carries its canonical label and parent job_id (for grouping
# in the Settings panel) plus per-channel default routing. `alert_type` is the message_type
# the source's rows carry; only those types are served to MCP clients, so a source without
# one (job-status text carries raw exception text, rule 23) never reaches them.
NOTIFICATION_SOURCES: dict[str, dict] = {
    "crash_alert":           {"label": "Crash Alert",                  "job_id": "intraday_orchestrator_job", "alert_type": "Crash", "default": dict(_ON)},
    "moonshot_alert":        {"label": "Moonshot Alert",               "job_id": "intraday_orchestrator_job", "alert_type": "Moonshot", "default": dict(_ON)},
    "anomaly_alert":         {"label": "Anomaly Alert",                "job_id": "intraday_orchestrator_job", "alert_type": "Anomaly", "default": dict(_ON)},
    "macro_yield_alert":     {"label": "Macro Yield Surge Alert",      "job_id": "intraday_orchestrator_job", "alert_type": "Macro", "default": dict(_ON)},
    "holding_limit_alert":   {"label": "Position Target Reached",      "job_id": "intraday_orchestrator_job", "alert_type": "HoldingLimit", "default": dict(_ON)},
    "price_alerts_off":      {"label": "Price Alerts Off",             "job_id": "intraday_orchestrator_job", "default": dict(_ON)},
    "risk_orchestrator_stop_breach": {"label": "Risk Orchestrator — Stop Breach",   "job_id": "intraday_orchestrator_job", "alert_type": "AtrStopBreach", "default": dict(_ON)},
    "risk_orchestrator_phi_critical": {"label": "Risk Orchestrator — PHI Critical", "job_id": "risk_orchestrator_job",     "alert_type": "PhiCritical", "default": dict(_ON)},
    "risk_orchestrator_correlation_spike": {"label": "Risk Orchestrator — Correlation Spike", "job_id": "risk_orchestrator_job", "alert_type": "CorrelationSpike", "default": dict(_ON)},
    "hmm_regime_alert":      {"label": "Market Regime Change (HMM)",   "job_id": "quant_analysis_job",        "alert_type": "HMM Regime", "default": dict(_NO_TALK)},
    "market_stress_alert":   {"label": "VIX Percentile Alert",         "job_id": "quant_analysis_job",        "alert_type": "VIX Percentile", "default": dict(_NO_TALK)},
    "ai_contagion_alert":    {"label": "AI Sector Contagion Alert",    "job_id": "ai_contagion_job",          "alert_type": "AIContagion", "default": dict(_NO_TALK)},
    "trap_monitor_alert":    {"label": "Market Trap & Recovery Alert", "job_id": "trap_monitor_job",          "alert_type": "TrapMonitor", "default": dict(_NO_TALK)},
    "bubble_radar_alert":    {"label": "Bubble Radar Alert",           "job_id": "bubble_radar_job",          "default": dict(_NO_TALK)},
    "pairs_spread_alert":    {"label": "Pairs Spread Monitor Alert",   "job_id": "pairs_spread_monitor_job",  "alert_type": "PairsSpreadMonitor", "default": dict(_NO_TALK)},
    "pattern_detection_alert": {"label": "Pattern Detection Alert",     "job_id": "pattern_detection_job",   "alert_type": "PatternDetector", "default": dict(_NO_TALK)},
    "dip_radar_alert":       {"label": "Dip Radar — Bottom Detected",  "job_id": "intraday_dip_scan_job",     "alert_type": "DipRadar", "default": dict(_NO_TALK)},
    "dip_radar_mcp_alert":   {"label": "Dip Radar — Bottom Detected (MCP Monitors)", "job_id": "intraday_dip_scan_job", "alert_type": "DipRadar", "default": dict(_ON)},
    "earnings_alert":        {"label": "Portfolio Earnings Alert",     "job_id": "earnings_alert_job",        "alert_type": "Earnings", "default": dict(_ON)},
    "insider_alert":         {"label": "Insider Trading Alert",        "job_id": "insider_alert_job",         "alert_type": "Insider", "default": dict(_ON)},
    "analyst_action_alert":  {"label": "Analyst Action Alert",         "job_id": "analyst_alert_job",         "alert_type": "AnalystAction", "default": dict(_ON)},
    "cb_nlp_alert":          {"label": "Central Bank NLP Alert",       "job_id": "cb_nlp_alert_job",          "alert_type": "Macro NLP", "default": dict(_ON)},
    "network_fault":         {"label": "Network Fault Alert",          "job_id": None,                        "default": dict(_NO_TALK)},
    "forensic_fetch_status": {"label": "Forensic Quarterly Data Fetch", "job_id": "forensic_quarterly_fetch_job", "default": dict(_NO_TALK)},
    "forensic_alert":          {"label": "Forensic Accounting Alert",       "job_id": "forensic_scores_job",    "alert_type": "Forensic Alert", "default": dict(_ON)},
    "etf_predictor":           {"label": "ETF Predictor",                   "job_id": None,                     "default": dict(_NO_TALK)},
    "treasury_auction_alert":  {"label": "Sovereign Debt Auction Alert",    "job_id": "macro_auction_job_am",   "alert_type": "Auction Weakness", "default": dict(_ON)},
    "treasury_auction_feed_stale": {"label": "Sovereign Debt Auction Feed Stale", "job_id": "macro_auction_job_am", "default": dict(_ON)},
    "accounts_csv_import":     {"label": "Accounts CSV Import",             "job_id": None,                     "default": dict(_NO_TALK)},
    "backup_status":           {"label": "Automated Backup",                "job_id": "backup_job",             "default": dict(_NO_TALK)},
    "account_value_snapshot_status": {"label": "Account Value Snapshot",    "job_id": "account_value_snapshot_job", "default": dict(_NO_TALK)},
    "treasury_bill_maturity_status": {"label": "Treasury Bill Maturity Sweep", "job_id": "treasury_bill_maturity_sweep_job", "default": dict(_NO_TALK)},
    "treasury_bill_reminder":        {"label": "Treasury Bill Reinvest Reminder", "job_id": "treasury_bill_maturity_sweep_job", "alert_type": "Reminder", "default": dict(_ON)},
    "account_autotopup_status": {"label": "Account Auto Top-up",            "job_id": None,                     "default": dict(_ON)},
    "account_reminder_status": {"label": "Pension Reminders",              "job_id": None,                     "default": dict(_ON)},
    "system_update_status":    {"label": "System Updates & Power",          "job_id": None,                     "default": dict(_NO_TALK)},
    "ha_refresh_now_status":   {"label": "Home Assistant Refresh Now",      "job_id": None,                     "default": dict(_NO_TALK)},
    "stale_price_alert":       {"label": "Stale Price Alert",               "job_id": None,                     "default": dict(_ON)},
    "yahoo_intraday_gap_alert": {"label": "Yahoo Intraday Data Gap",        "job_id": None,                     "default": dict(_ON)},
    "yahoo_history_gap_alert": {"label": "Yahoo Daily History Data Gap",    "job_id": None,                     "default": dict(_ON)},
    "risk_orchestrator_digest": {"label": "Risk Orchestrator Daily Rollup", "job_id": "risk_orchestrator_digest_job", "default": dict(_ON)},
    "sentiment_scan_degraded": {"label": "NLP Sentiment Scan Degraded",    "job_id": "sentiment_scan_job",     "default": dict(_ON)},
    "ml_inference_stale_features": {"label": "Daily ML Inference — Stale Features", "job_id": "ml_inference_job", "default": dict(_ON)},
    "ml_score_log_gap": {"label": "Daily ML Inference — ML Confidence Score Test Gap", "job_id": "ml_inference_job", "default": dict(_ON)},
    "universe_history_degraded": {"label": "Universe History Refresh Degraded", "job_id": "quant_analysis_job", "default": dict(_ON)},
    "market_session_loss":     {"label": "Market Session Missing from Yahoo", "job_id": "quant_analysis_job", "default": dict(_ON)},
    "fundamentals_refresh_degraded": {"label": "Fundamentals Refresh Degraded", "job_id": "quant_analysis_job", "default": dict(_ON)},
    "failed_login_alert":      {"label": "Failed Login Alert",              "job_id": None,                     "default": dict(_ON)},
    "mcp_remote_access_alert": {"label": "MCP Remote Access",               "job_id": "mcp_server_source", "default": dict(_ON)},
    "mcp_write_alert":         {"label": "MCP Write Access",                "job_id": "mcp_server_source", "alert_type": "MCP Write Access", "default": dict(_ON)},
    "mcp_talk_message":        {"label": "MCP Talk Messages",               "job_id": "mcp_server_source", "default": dict(_ON), "fixed": {"nextcloud_talk": True}},
    "nextcloud_talk_health":   {"label": "Nextcloud Talk Delivery Warning", "job_id": None,                     "default": dict(_NO_TALK)},
    "yahoo_outage":            {"label": "Yahoo Outage",                    "job_id": "yahoo_outage_check_job", "default": dict(_ON)},
    "data_source_health":      {"label": "Data Source Health Warning",      "job_id": None,                     "default": dict(_NO_TALK)},
    "data_source_disagreement": {"label": "Data Source Disagreement",       "job_id": "data_source_check_job",  "default": dict(_NO_TALK)},
}

ALERT_MESSAGE_TYPES = tuple(dict.fromkeys(meta["alert_type"] for meta in NOTIFICATION_SOURCES.values() if "alert_type" in meta))

CATEGORY_LABELS = {
    "data": "Data Ingestion",
    "universe": "Universe",
    "quant": "Quant",
    "ml": "Machine Learning",
    "risk": "Risk",
    "sentiment": "Sentiment & News",
    "alert": "Alerts",
    "macro": "Macro",
    "intraday": "Intraday",
    "predictor": "Predictors",
    "maintenance": "Maintenance",
    "other": "Other",
}


_job_ctx = threading.local()


def set_job_source(job_id: Optional[str]) -> None:
    _job_ctx.source = job_id


def clear_job_source() -> None:
    _job_ctx.source = None


def current_job_source() -> Optional[str]:
    return getattr(_job_ctx, "source", None)


def _default_routing(source: str) -> dict:
    meta = NOTIFICATION_SOURCES.get(source)
    if meta:
        return dict(meta["default"])
    return dict(LIFECYCLE_DEFAULT)


def effective_routing(source: str, config: Optional[dict] = None) -> dict:
    cfg = config if config is not None else load_config()
    default = _default_routing(source)
    routing = cfg.get("NOTIFICATION_ROUTING")
    override = routing.get(source) if isinstance(routing, dict) else None
    if not override or not isinstance(override, dict):
        effective = default
    else:
        effective = {ch: bool(override.get(ch, default[ch])) for ch in CHANNELS}
    effective.update(NOTIFICATION_SOURCES.get(source, {}).get("fixed", {}))
    return effective


def validate_routing_map(value) -> dict:
    """Shape check for the Settings NOTIFICATION_ROUTING block: registered sources only, each a dict of channel booleans."""
    from scheduling.scheduler_engine import JOB_GRAPH

    if not isinstance(value, dict):
        raise ValueError("NOTIFICATION_ROUTING must be an object")
    known = set(NOTIFICATION_SOURCES) | {SCHEDULER_STATUS_SOURCE}
    known.update(job_id for job_id, meta in JOB_GRAPH.items() if not meta.get("dynamic"))
    for source, channels in value.items():
        if source not in known:
            raise ValueError(f"Unknown notification source: {str(source)[:64]!r}")
        if not isinstance(channels, dict) or set(channels) - set(CHANNELS):
            raise ValueError(f"NOTIFICATION_ROUTING.{source} must be an object with only {', '.join(CHANNELS)}")
        if not all(isinstance(flag, bool) for flag in channels.values()):
            raise ValueError(f"NOTIFICATION_ROUTING.{source} channels must be true or false")
    return value


_pending_talk: list = []
_pending_lock = threading.Lock()
_health_warning = {"last": None}


def _is_rejection(status: Optional[int]) -> bool:
    return status is not None and 400 <= status < 500 and status not in NEXTCLOUD_TALK_RETRYABLE_STATUSES


def _deliver_talk(source: str, text: str, config: dict, sender: str = nextcloud_talk.NOTIFICATION_SENDER) -> str:
    """"sent", "not_configured" or "rejected" (Talk refused it for good) need no retry; "queued" is a retryable failure."""
    failure: dict = {}
    try:
        sent = bool(nextcloud_talk.send_text_message(text, config, failure, sender=sender))
    except Exception as e:
        logger.error("notify: Nextcloud dispatch failed for %s: %s", source, type(e).__name__)
        sent = False
    if sent:
        return "sent"
    if not nextcloud_talk.is_configured(config, sender=sender):
        return "not_configured"
    status = failure.get("status")
    _warn_talk_failing(config, status)
    if _is_rejection(status):
        logger.warning("notify: Nextcloud Talk rejected the message for %s (HTTP %s); it is not retried", source, status)
        return "rejected"
    return "queued"


def _talk_failure_hint(status: Optional[int]) -> str:
    if status == 413:
        return "Talk refuses messages longer than its length limit; that message is recorded here but not delivered to Talk, and it is not retried."
    if status in (401, 403, 404):
        return ("Check the bot credentials, the conversation token and that the bot user is a participant of the room. "
                "Talk rejected the message, so it is not retried.")
    if _is_rejection(status):
        return "Talk rejected the message, so it is not retried."
    return (f"Check that the Nextcloud server is reachable; "
            f"failed Talk messages are retried up to {NEXTCLOUD_TALK_MAX_RETRIES} times.")


def _warn_talk_failing(config: dict, status: Optional[int] = None) -> None:
    now = time.monotonic()
    with _pending_lock:
        last = _health_warning["last"]
        if last is not None and now - last < NEXTCLOUD_TALK_HEALTH_WARNING_COOLDOWN_SECONDS:
            return
        _health_warning["last"] = now
    reason = f"HTTP {status}" if status else None
    if reason is None:
        try:
            reason = get_nextcloud_talk_today().get("last_error")
        except Exception:
            reason = None
    _route(
        "nextcloud_talk_health", "Warning",
        f"Nextcloud Talk delivery is failing{f' ({reason})' if reason else ''}. Alerts are still recorded here. "
        f"{_talk_failure_hint(status)}",
        None, "warning", None, config,
    )


def _retry_pending_talk(config: dict) -> None:
    """Re-sends due failed messages; stops at the first failure so a down server costs one blocking call, not one per message."""
    now = time.monotonic()
    due, keep = [], []
    with _pending_lock:
        for message in _pending_talk:
            if now - message["queued"] > NEXTCLOUD_TALK_RETRY_MAX_AGE_SECONDS:
                logger.warning("notify: dropped a stale queued Nextcloud message for %s", message["source"])
            elif now - message["last_attempt"] >= NEXTCLOUD_TALK_RETRY_MIN_INTERVAL_SECONDS:
                due.append(message)
            else:
                keep.append(message)
        _pending_talk[:] = keep
    for index, message in enumerate(due):
        if _deliver_talk(message["source"], message["text"], config, message["sender"]) != "queued":
            continue
        message["retries"] += 1
        message["last_attempt"] = time.monotonic()
        requeue = due[index + 1:]
        if message["retries"] >= NEXTCLOUD_TALK_MAX_RETRIES:
            logger.warning("notify: dropped a Nextcloud message for %s after %d retries", message["source"], message["retries"])
        else:
            requeue.insert(0, message)
        with _pending_lock:
            _pending_talk.extend(requeue)
        return


def _route(source, message_type, message_text, nextcloud_text, level, conn, config, sender=nextcloud_talk.NOTIFICATION_SENDER) -> Optional[str]:
    routing = effective_routing(source, config)

    if routing["log_file"]:
        logger.log(_LEVELS.get(level, logging.INFO), "[%s] %s", message_type, message_text)

    if routing["in_app"]:
        if conn is not None:
            logged_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            try:
                conn.execute(
                    "INSERT INTO system_notifications (message_type, message_text, is_read) VALUES (?, ?, ?)",
                    (message_type, message_text, is_auto_read(message_type)),
                )
            except Exception as e:
                if can_replay_write(e):
                    defer_write(f"in-app notification ({source})", lambda: insert_notification(message_type, message_text, logged_at), str(e))
                else:
                    logger.error("notify: in-app write failed for %s: %s", source, e)
            else:
                try:
                    conn.commit()
                except Exception as e:
                    logger.error("notify: in-app write failed for %s: %s", source, e)
        else:
            _db_log_notification(message_type, message_text)

    if not routing["nextcloud_talk"]:
        return None
    text = nextcloud_text or message_text
    delivered = _deliver_talk(source, text, config, sender)
    if delivered == "queued":
        now = time.monotonic()
        with _pending_lock:
            _pending_talk.append({"source": source, "text": text, "sender": sender, "retries": 0, "queued": now, "last_attempt": now})
    return delivered


def notify(
    source: str,
    message_type: str,
    message_text: str,
    *,
    nextcloud_text: Optional[str] = None,
    level: str = "info",
    conn: Optional[sqlite3.Connection] = None,
    sender: str = nextcloud_talk.NOTIFICATION_SENDER,
) -> Optional[str]:
    """Route one event to log/in-app/Nextcloud per NOTIFICATION_ROUTING; a failed Talk send is queued for bounded Talk-only retry, so dedup callers stamp their ledger unconditionally. Returns the Talk outcome: "sent", "queued" (retry pending), "rejected" (refused for good), "not_configured", or None when not routed to Talk."""
    config = load_config()
    delivered = _route(source, message_type, message_text, nextcloud_text, level, conn, config, sender)
    if _pending_talk:
        _retry_pending_talk(config)
    return delivered


def send_test_message(sender: str = nextcloud_talk.NOTIFICATION_SENDER) -> bool:
    """Send a Nextcloud Talk connectivity test message as the given sender. Returns True on success."""
    if sender == nextcloud_talk.MCP_SENDER:
        text = "✅ Quantamental test message — the MCP bot can post to Nextcloud Talk."
    else:
        text = "✅ Quantamental test message — Nextcloud Talk integration is working correctly."
    return nextcloud_talk.send_text_message(text, {}, sender=sender)


def build_routing_panel(config: Optional[dict] = None) -> list:
    """Grouped source list for the Settings 'Notification Settings' panel, keyed by JOB_GRAPH category."""
    from scheduling.scheduler_engine import JOB_GRAPH, job_label

    cfg = config if config is not None else load_config()

    children: dict[str, list] = {}
    for key, meta in NOTIFICATION_SOURCES.items():
        children.setdefault(meta["job_id"], []).append(
            {"source": key, "label": meta["label"], "channels": effective_routing(key, cfg), "fixed": sorted(meta.get("fixed", {}))}
        )

    groups: dict[str, list] = {}
    seen_categories: list[str] = []
    for job_id, meta in JOB_GRAPH.items():
        if meta.get("dynamic"):
            continue
        category = meta["category"]
        if category not in groups:
            groups[category] = []
            seen_categories.append(category)
        rows = [{
            "type": "status",
            "source": job_id,
            "label": job_label(job_id),
            "channels": effective_routing(job_id, cfg),
        }]
        for alert in children.get(job_id, []):
            rows.append({"type": "alert", **alert})
        groups[category].append(rows)

    panel = []
    for category in seen_categories:
        panel.append({
            "category": CATEGORY_LABELS.get(category, category.title()),
            "jobs": groups[category],
        })

    orphan_alerts = children.get(None, [])
    if orphan_alerts:
        panel.append({
            "category": CATEGORY_LABELS["other"],
            "jobs": [[{"type": "alert", **a} for a in orphan_alerts]],
        })
    return panel
