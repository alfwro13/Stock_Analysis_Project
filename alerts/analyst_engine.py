import logging
from datetime import datetime, timedelta, timezone

from config import load_config
from constants import ANALYST_ALERT_DIGEST_MAX_LINES
from data_sources.analyst import DOWNGRADE, UPGRADE, rating_text, recent_actions, target_text
from db import data_source_checks as ledger
from db import data_sources as store
from db.helpers import equity_alert_tickers, get_alert_signal_rows
from notifications.notification_engine import notify

logger = logging.getLogger(__name__)
# GUI name: "Analyst Action Alerts". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.

ENGINE = "analyst_action_alert"
ALERTED_ACTIONS = (UPGRADE, DOWNGRADE)


def action_key(ticker: str, action: dict) -> str:
    """alert_state key of one rating action; the firm is case-folded so the same action read from finviz and from Yahoo mostly keeps one key."""
    firm = " ".join(action["firm"].casefold().split())
    return f"{ticker}:{action['action_date']}:{firm}:{action['action']}"


def _line(ticker: str, action: dict, signal: dict) -> str:
    name = signal.get("company_name")
    label = f"{ticker} ({name})" if name else ticker
    return (f"- {label}: {action['action']} by {action['firm']}, {rating_text(action)}, "
            f"target {target_text(action, signal.get('currency'))} ({action['action_date']})")


def _digest(lines: list) -> str:
    shown = lines[:ANALYST_ALERT_DIGEST_MAX_LINES]
    if len(lines) > len(shown):
        shown.append(f"- and {len(lines) - len(shown)} more")
    return f"\U0001F4CA **ANALYST RATING CHANGES** ({len(lines)})\n" + "\n".join(shown)


def run_analyst_alert():
    """One digest of the upgrades and downgrades not alerted yet (finviz actions for US tickers with a current quote page, else Yahoo's); Rule 19 presence ledger, refreshed while an action is inside DAYS_BACK."""
    try:
        logger.info("Starting Analyst Action Alert Check...")
        config = load_config()
        cfg = config.get("NOTIFICATIONS", {}).get("ANALYST_ACTIONS", {})
        enable_portfolio = cfg.get("ENABLED_PORTFOLIO", False)
        enable_watchlist = cfg.get("ENABLED_WATCHLIST", False)
        days_back = int(cfg.get("DAYS_BACK", 7))
        if not enable_portfolio and not enable_watchlist:
            return True, "Analyst action checks skipped (Both toggles disabled)."

        tickers = equity_alert_tickers(enable_portfolio, enable_watchlist)
        if not tickers:
            return True, "No valid equity tickers found to check."

        signals = get_alert_signal_rows(tickers)
        since_date = (datetime.now(timezone.utc) - timedelta(days=days_back)).date().isoformat()
        alerted = ledger.open_keys(ENGINE)
        opened, kept, lines = [], [], []
        for ticker in sorted(tickers):
            try:
                found = recent_actions(ticker, since_date)
            except Exception:
                logger.exception("Error reading analyst actions for %s.", ticker)
                found = None
            if found is None:
                kept.extend(k for k in alerted if k.startswith(ticker + ":"))
                continue
            for action in found[1]:
                if action["action"] not in ALERTED_ACTIONS:
                    continue
                key = action_key(ticker, action)
                if key in alerted:
                    kept.append(key)
                elif key not in opened:
                    opened.append(key)
                    lines.append(_line(ticker, action, signals.get(ticker, {})))

        if lines:
            notify("analyst_action_alert", "AnalystAction", _digest(lines))
        now = store.utc_stamp(datetime.now(timezone.utc))
        ledger.update_ledger(ENGINE, opened, kept, [], now, now[:10])
        return True, f"Analyst action check complete. {len(lines)} new upgrade(s)/downgrade(s) alerted."
    except Exception:
        logger.exception("Fatal crash in run_analyst_alert.")
        return False, "System Crash: see application log for details."
