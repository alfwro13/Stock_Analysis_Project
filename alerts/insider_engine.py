import logging
from datetime import date, datetime, timedelta, timezone

from config import load_config
from data_sources.insider import BUY, recent_trades
from db import data_source_checks as ledger
from db import data_sources as store
from db.helpers import equity_alert_tickers, get_alert_signal_rows
from notifications.notification_engine import notify
from utils import format_currency

logger = logging.getLogger(__name__)
# GUI name: "Insider Trading Alerts". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.

ENGINE = "insider_alert"


def trade_key(ticker: str, trade: dict) -> str:
    """alert_state key of one trade; the name is case-folded so the same trade read from finviz and from Yahoo mostly keeps one key."""
    insider = " ".join(trade["insider"].casefold().split())
    return f"{ticker}:{trade['trade_date']}:{insider}:{trade['shares']:.0f}"


def _message(ticker: str, trade: dict, signal: dict, days_late: int = 0) -> str:
    score = signal.get("composite_score")
    atr_stop = signal.get("atr_stop_loss")
    curr_price = signal.get("current_price")
    currency = signal.get("currency")
    is_bullish_trend = score is not None and score >= 60
    is_buying_dip = curr_price is not None and atr_stop is not None and (atr_stop < curr_price <= atr_stop * 1.15)

    alignment_banner = ""
    # Today's price says nothing about why an insider bought weeks ago.
    if not days_late and (is_bullish_trend or is_buying_dip):
        alignment_banner = "\n\n🔥 **QUANTAMENTAL ALIGNMENT TRIGGERED** 🔥"
        if is_bullish_trend:
            alignment_banner += f"\n✅ **System Score:** {score}/100 (Strong Bullish Trend)"
        if is_buying_dip:
            alignment_banner += f"\n📉 **Institutional Pullback:** Price ({format_currency(curr_price, currency)}) is pulling back to, but securely holding, the ATR Support Floor ({format_currency(atr_stop, currency)}). Insider is defending the trend!"

    # The same message shows the share price in the listing's currency, so the dollar is named when that is another one.
    dollar = "US$" if currency and currency != "USD" else "$"
    price_line = f"\nPrice: {dollar}{trade['price']:,.2f}" if trade.get("price") is not None else ""
    filing_line = f"\nFiling: {trade['filing_url']}" if trade.get("filing_url") else ""
    late_note = f" ({days_late} days ago; the data source listed it late)" if days_late else ""
    return (
        f"🚨 **INSIDER BUYING DETECTED** 🚨\n"
        f"Stock: {signal.get('company_name') or ticker} ({ticker})\n"
        f"Executive: {trade['insider']} ({trade.get('relationship') or 'Insider'})\n"
        f"Action: Bought {trade['shares']:,.0f} shares\n"
        f"Value: {dollar}{trade['value']:,.2f}"
        f"{price_line}\n"
        f"Date: {trade['trade_date']}{late_note}"
        f"{filing_line}"
        f"{alignment_banner}"
    )


def _alert_ticker(ticker: str, since_date: str, min_value: float, signal: dict) -> int:
    """Rule 19 presence ledger: one alert_state row per alerted trade, refreshed on every run while recent_trades() returns the trade so the 7-day prune removes it only after it has left the window. A trade older than the window was listed late by its source."""
    found = recent_trades(ticker, since_date)
    if found is None:
        held = [k for k in ledger.open_keys(ENGINE) if k.startswith(ticker + ":")]
        if held:
            now = store.utc_stamp(datetime.now(timezone.utc))
            ledger.update_ledger(ENGINE, [], held, [], now, now[:10])
        return 0
    _, trades = found
    buys = [t for t in trades if t["txn_type"] == BUY and t["value"] is not None and t["value"] >= min_value]
    if not buys:
        return 0
    alerted = ledger.open_keys(ENGINE)
    opened, kept = [], []
    run_at = store.utc_stamp(datetime.now(timezone.utc))
    for trade in buys:
        key = trade_key(ticker, trade)
        if key in alerted:
            kept.append(key)
            continue
        days_late = (date.fromisoformat(run_at[:10]) - date.fromisoformat(trade["trade_date"])).days if trade["trade_date"] < since_date else 0
        notify("insider_alert", "Insider", _message(ticker, trade, signal, days_late))
        opened.append(key)
        alerted.add(key)
    now = store.utc_stamp(datetime.now(timezone.utc))
    ledger.update_ledger(ENGINE, opened, kept, [], now, now[:10])
    return len(opened)


def run_insider_alert():
    """Alerts each large insider buy once (finviz trades for US tickers with a current quote page, else Yahoo's) and aligns it with the quant scores."""
    try:
        logger.info("Starting Insider Trading Alert Check...")

        config = load_config()
        insider_cfg = config.get("NOTIFICATIONS", {}).get("INSIDER_TRADING", {})

        enable_portfolio = insider_cfg.get("ENABLED_PORTFOLIO", False)
        enable_watchlist = insider_cfg.get("ENABLED_WATCHLIST", False)
        min_value = int(insider_cfg.get("MIN_VALUE", 50000))
        days_back = int(insider_cfg.get("DAYS_BACK", 7))

        if not enable_portfolio and not enable_watchlist:
            return True, "Insider checks skipped (Both toggles disabled)."

        target_tickers = equity_alert_tickers(enable_portfolio, enable_watchlist)
        if not target_tickers:
            return True, "No valid equity tickers found to check."

        signals = get_alert_signal_rows(target_tickers)
        since_date = (datetime.now(timezone.utc) - timedelta(days=days_back)).date().isoformat()
        alerts_sent = 0
        for ticker in target_tickers:
            try:
                alerts_sent += _alert_ticker(ticker, since_date, min_value, signals.get(ticker, {}))
            except Exception:
                logger.exception("Error evaluating insider trades for %s.", ticker)

        return True, f"Insider check complete. Triggered {alerts_sent} alerts based on ${min_value:,.0f} limit."

    except Exception:
        logger.exception("Fatal crash in run_insider_alert.")
        return False, "System Crash: see application log for details."
