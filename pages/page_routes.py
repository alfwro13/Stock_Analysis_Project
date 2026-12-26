import email.utils
import ipaddress
import logging
import os
import re
from pathlib import Path

import markdown as _markdown

logger = logging.getLogger(__name__)
from datetime import datetime, timezone
from html import escape as html_escape
from urllib.parse import urlparse

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from config import DEFAULT_CONFIG, load_config
from helpers.cpu_helpers import host_cores
import time_engine
from db.database import get_connection, get_watchlist_tickers
from db.helpers import CURRENT_EARNINGS_VOL_SQL, earnings_vol_cutoff
from markets.market_pulse import get_all_cached_pulse
from auth import STEP_UP_COOKIE_NAME, STEP_UP_COOKIE_PATH
from utils import normalize_ticker, safe_local_path
from visuals.ai import (
    create_ai_contagion_performance_chart,
    create_ai_contagion_correlation_heatmap,
)
from tools.fx_drag_engine import portfolio_lifetime_fx_breakdown
from tools.monte_carlo_engine import ASSET_CLASS_DRIFTS_PCT, BONDS, CASH, DRIFT_SOURCES
from constants import (
    IMPLIED_MOVE_REASONS,
    CPU_RESERVED_CORES_MAX,
    DATA_SOURCE_API_KEY_ENV,
    MCP_WRITE_CHANGES_ROWS,
    MCP_REPORTS_PER_HOUR_BOUNDS,
    MCP_RESEARCH_LIMIT_BOUNDS,
    MCP_TALK_MESSAGES_PER_HOUR_BOUNDS,
    MCP_WRITE_LIMIT_BOUNDS,
    PREDICTION_HORIZON_DAYS, ML_CONFIDENCE_BASE_RATE, ML_CONFIDENCE_HIGH, ML_CONFIDENCE_LOW, CSS_VERSION, GFETCHER_MAX_DELAY_SECONDS, GFETCHER_MAX_PER_TICKER,
    GFETCHER_MAX_REQUESTS_PER_DAY, GFETCHER_MAX_TICKERS_PER_CALL, GFETCHER_MAX_TICKERS_PER_RUN, GFETCHER_MIN_DELAY_SECONDS, INVESTMENT_POLICY_MAX_CHARS,
    MCP_ACTIVITY_ROWS, MCP_KEY_NAME_MAX_CHARS, MCP_PROBLEM_ROWS, MCP_PUBLIC_HOST_MAX_CHARS,
)
from pages.page_helpers import get_unread_count
from pages.page_data_portfolio import portfolio_account_options
from pages.page_routes_etf import page_router_etf
from pages.page_routes_macro import page_router_macro
from pages.page_routes_portfolio import page_router_portfolio
from pages.page_routes_stock import page_router_stock

page_router = APIRouter()
templates = Jinja2Templates(directory="templates")
templates.env.globals["css_version"] = CSS_VERSION
templates.env.globals["ml_confidence_base_rate"] = ML_CONFIDENCE_BASE_RATE
templates.env.globals["ml_confidence_high"] = ML_CONFIDENCE_HIGH
templates.env.globals["ml_confidence_low"] = ML_CONFIDENCE_LOW


@page_router.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    next_url = safe_local_path(request.query_params.get("next")) or "/"
    return templates.TemplateResponse(request=request, name="login.html", context={"next_url": next_url})


@page_router.get("/logout")
def logout():
    response = RedirectResponse("/login", status_code=302)
    response.delete_cookie("session")
    response.delete_cookie(STEP_UP_COOKIE_NAME, path=STEP_UP_COOKIE_PATH)
    return response


@page_router.get("/change-password", response_class=HTMLResponse)
def change_password_page(request: Request):
    return templates.TemplateResponse(request=request, name="change_password.html")


@page_router.get("/reset-password", response_class=HTMLResponse)
def reset_password_page(request: Request):
    token = request.query_params.get("token", "")
    return templates.TemplateResponse(request=request, name="reset_password.html", context={"token": token})



@page_router.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request):
    from scheduling.scheduler_engine import CONFIG_KEY_TO_JOB, JOB_GRAPH, job_label
    from scheduling.scheduler_manifest import chained_parent
    from data_sources.registry import ADAPTERS
    from notifications.notification_engine import build_routing_panel
    config_data = load_config()
    auction_sched = config_data.get("SCHEDULING", {}).get("MACRO_AUCTIONS", {})
    auction_am_input = auction_sched.get("AM_TIME", time_engine.fmt_et_time_value("13:15"))
    auction_pm_input = auction_sched.get("PM_TIME", time_engine.fmt_et_time_value("15:30"))
    return templates.TemplateResponse(
        request=request,
        name="settings.html",
        context={
            "config": config_data,
            "scheduler_job_ids": CONFIG_KEY_TO_JOB,
            "position_sizing_accounts": [option for option in portfolio_account_options(config_data) if option["id"].startswith("acct:")],
            "schedule_defaults": DEFAULT_CONFIG["SCHEDULING"],
            "scheduler_job_label": job_label,
            "scheduler_chained_from": {job_id: job_label(parent) for job_id in JOB_GRAPH if (parent := chained_parent(job_id, config_data))},
            "notification_routing": build_routing_panel(config_data),
            "auction_am_input": auction_am_input,
            "auction_pm_input": auction_pm_input,
            "exchange_list": sorted(time_engine.EXCHANGE_HOURS.keys()),
            "host_cores": host_cores(),
            "cpu_reserved_cores_max": CPU_RESERVED_CORES_MAX,
            "unread_count": get_unread_count(),
            "mcp_key_name_max": MCP_KEY_NAME_MAX_CHARS,
            "mcp_write_limit_bounds": MCP_WRITE_LIMIT_BOUNDS,
            "mcp_reports_per_hour_bounds": MCP_REPORTS_PER_HOUR_BOUNDS,
            "mcp_research_limit_bounds": MCP_RESEARCH_LIMIT_BOUNDS,
            "mcp_talk_messages_per_hour_bounds": MCP_TALK_MESSAGES_PER_HOUR_BOUNDS,
            "mcp_write_changes_rows": MCP_WRITE_CHANGES_ROWS,
            "mcp_public_host_max": MCP_PUBLIC_HOST_MAX_CHARS,
            "mcp_activity_rows": MCP_ACTIVITY_ROWS,
            "investment_policy_max": INVESTMENT_POLICY_MAX_CHARS,
            "gfetcher_limits": {
                "max_tickers": GFETCHER_MAX_TICKERS_PER_RUN, "max_requests": GFETCHER_MAX_REQUESTS_PER_DAY,
                "min_delay": GFETCHER_MIN_DELAY_SECONDS, "max_delay": GFETCHER_MAX_DELAY_SECONDS,
                "max_per_ticker": GFETCHER_MAX_PER_TICKER, "max_per_call": GFETCHER_MAX_TICKERS_PER_CALL,
            },
            "dashboard_username": os.environ.get("DASHBOARD_USERNAME", "admin"),
            "secrets_set": {
                name: bool(os.environ.get(name))
                for name in (
                    "API_KEY", "EMBED_TOKEN", "NEXTCLOUD_APP_PASSWORD", "NEXTCLOUD_CONVERSATION_TOKEN",
                    "NEXTCLOUD_MCP_APP_PASSWORD", "NEXTCLOUD_MCP_CONVERSATION_TOKEN",
                    "GHOSTFOLIO_TOKEN", "FRED_API_KEY", "HF_TOKEN", "SMTP_PASS", *DATA_SOURCE_API_KEY_ENV.values(),
                )
            },
            "data_source_keys": [
                {"source": source, "label": ADAPTERS[source].label, "env": env_name} for source, env_name in DATA_SOURCE_API_KEY_ENV.items()
            ],
            "nextcloud_url": os.environ.get("NEXTCLOUD_URL", ""),
            "nextcloud_bot_username": os.environ.get("NEXTCLOUD_BOT_USERNAME", ""),
            "nextcloud_mcp_bot_username": os.environ.get("NEXTCLOUD_MCP_BOT_USERNAME", ""),
            "ghostfolio_url": os.environ.get("GHOSTFOLIO_URL", ""),
            "account_email": os.environ.get("ACCOUNT_EMAIL", ""),
            "smtp_host": os.environ.get("SMTP_HOST", ""),
            "smtp_port": os.environ.get("SMTP_PORT", "587"),
            "smtp_user": os.environ.get("SMTP_USER", ""),
            "smtp_from": os.environ.get("SMTP_FROM", ""),
        },
        headers={"Cache-Control": "no-store"},
    )


@page_router.get("/options-sandbox", response_class=HTMLResponse)
def options_sandbox_page(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="options_sandbox.html",
        context={
            "unread_count": get_unread_count(),
            "config": load_config(),
            "cached_pulse": get_all_cached_pulse()
        }
    )


@page_router.get("/notifications", response_class=HTMLResponse)
def notifications_page(request: Request):
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM system_notifications ORDER BY timestamp DESC LIMIT 100")
        rows = cursor.fetchall()
    finally:
        if conn:
            conn.close()
    notifications = []
    for row in rows:
        note = dict(row)
        note["timestamp"] = time_engine.fmt_stored_utc(note["timestamp"], fallback="")
        notifications.append(note)
    return templates.TemplateResponse(
        request=request,
        name="notifications.html",
        context={"notifications": notifications, "unread_count": get_unread_count()}
    )


_ASSETS_DIR = Path(__file__).parent.parent / "assets"
_MD = _markdown.Markdown(extensions=["tables", "fenced_code"])


def _render_asset_docs() -> list[dict]:
    docs = []
    for md_path in sorted(_ASSETS_DIR.glob("*.md")):
        raw = md_path.read_text(encoding="utf-8")
        title = md_path.stem.replace("_", " ").title()
        for line in raw.splitlines():
            if line.startswith("# "):
                title = line[2:].strip().strip("*").strip()
                break
        _MD.reset()
        html = _MD.convert(raw)
        slug = "doc-" + md_path.stem.lower().replace("_", "-")
        docs.append({"title": title, "slug": slug, "html": html})
    return docs


@page_router.get("/workflow-monitor/timeline", response_class=HTMLResponse)
def job_scheduling_timeline(request: Request):
    return templates.TemplateResponse(request=request, name="job_scheduling_timeline.html", context={"embed": True})


@page_router.get("/workflow-monitor/graph", response_class=HTMLResponse)
def workflow_monitor_graph(request: Request):
    return templates.TemplateResponse(request=request, name="workflow_monitor_graph.html", context={"embed": True})


@page_router.get("/glossary", response_class=HTMLResponse)
def glossary(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="glossary.html",
        context={
            "unread_count": get_unread_count(),
            "prediction_horizon": PREDICTION_HORIZON_DAYS,
            "ml_confidence_base_rate": int(ML_CONFIDENCE_BASE_RATE),
            "ml_confidence_high": int(ML_CONFIDENCE_HIGH),
            "ml_confidence_low": int(ML_CONFIDENCE_LOW),
            "asset_docs": _render_asset_docs(),
        }
    )


@page_router.get("/glossary/learn", response_class=HTMLResponse)
def glossary_learn(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="learn.html",
        context={"unread_count": get_unread_count(), "config": load_config()}
    )


@page_router.get("/", response_class=RedirectResponse)
def home():
    return RedirectResponse(url="/portfolio")




@page_router.get("/news", response_class=HTMLResponse)
def news_page(request: Request):
    config_data = load_config()
    return templates.TemplateResponse(
        request=request,
        name="news.html",
        context={
            "unread_count": get_unread_count(),
            "config": config_data,
        },
    )


@page_router.get("/earnings-volatility", response_class=HTMLResponse)
def earnings_volatility_page(request: Request):
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        query = f"""
            SELECT ev.* FROM earnings_volatility ev
            JOIN stock_signals s ON s.ticker = ev.ticker
            WHERE {CURRENT_EARNINGS_VOL_SQL}
            ORDER BY ev.next_earnings_date ASC, ev.ticker ASC
        """
        cursor.execute(query, (earnings_vol_cutoff(),))
        rows = cursor.fetchall()
        earnings_data = [dict(row) for row in rows]
    finally:
        if conn:
            conn.close()

    from db.helpers import get_latest_quantile_bands
    quant_bands = {r["ticker"]: r for r in get_latest_quantile_bands([r["ticker"] for r in earnings_data])}
    for row in earnings_data:
        row["quant_band"] = quant_bands.get(row["ticker"])

    from accounts.accounts_engine import get_combined_holdings
    portfolio_tickers = {str(t).upper() for t in get_combined_holdings().keys()}
    watchlist_tickers = {str(t).upper() for t in get_watchlist_tickers()}

    return templates.TemplateResponse(
        request=request,
        name="earnings_volatility.html",
        context={
            "earnings_data": earnings_data,
            "implied_move_reasons": IMPLIED_MOVE_REASONS,
            "portfolio_tickers": portfolio_tickers,
            "watchlist_tickers": watchlist_tickers,
            "unread_count": get_unread_count(),
            "config": load_config()
        }
    )


@page_router.get("/earnings-volatility/accuracy", response_class=HTMLResponse)
def earnings_volatility_accuracy_page(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="earnings_volatility_accuracy.html",
        context={
            "unread_count": get_unread_count(),
            "config": load_config()
        }
    )


@page_router.get("/market-screener", response_class=HTMLResponse)
def market_screener_page(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="market_screener.html",
        context={
            "unread_count": get_unread_count(),
            "config": load_config(),
            "prediction_horizon": PREDICTION_HORIZON_DAYS,
        }
    )


@page_router.get("/quality-compounders", response_class=HTMLResponse)
def quality_compounders_page(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="quality_compounders.html",
        context={"unread_count": get_unread_count(), "config": load_config()}
    )


@page_router.get("/garp-tenbaggers", response_class=HTMLResponse)
def garp_tenbaggers_page(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="garp_tenbaggers.html",
        context={"unread_count": get_unread_count(), "config": load_config()}
    )


@page_router.get("/quality-on-sale", response_class=HTMLResponse)
def quality_on_sale_page(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="quality_on_sale.html",
        context={"unread_count": get_unread_count(), "config": load_config()}
    )


@page_router.get("/sector-trends", response_class=HTMLResponse)
def sector_trends_page(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="sector_trends.html",
        context={"unread_count": get_unread_count(), "config": load_config()}
    )


@page_router.get("/relative-strength-leaders", response_class=HTMLResponse)
def relative_strength_leaders_page(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="relative_strength_leaders.html",
        context={"unread_count": get_unread_count(), "config": load_config()}
    )


@page_router.get("/mean-reversion", response_class=HTMLResponse)
def mean_reversion_page(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="mean_reversion.html",
        context={"unread_count": get_unread_count(), "config": load_config()}
    )


@page_router.get("/dividend-harvest", response_class=HTMLResponse)
def dividend_harvest_page(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="dividend_harvest.html",
        context={"unread_count": get_unread_count(), "config": load_config()}
    )


@page_router.get("/markets", response_class=HTMLResponse)
def markets_page(request: Request):
    default_view = request.cookies.get("markets_view", "dynamic")
    if default_view not in ("dynamic", "static"):
        default_view = "dynamic"
    hide_us_futures = request.cookies.get("markets_hide_us_futures") == "1"
    return templates.TemplateResponse(
        request=request,
        name="markets.html",
        context={
            "unread_count": get_unread_count(), "default_view": default_view,
            "hide_us_futures": hide_us_futures, "config": load_config(),
        },
    )


@page_router.get("/tools", response_class=HTMLResponse)
def tools_page(request: Request):
    lse_open_utc, _ = time_engine.market_window_utc("LSE")
    lse_open_dt = datetime.combine(datetime.now(timezone.utc).date(), lse_open_utc, tzinfo=timezone.utc)
    lse_open_str = time_engine.fmt_time(lse_open_dt)
    return templates.TemplateResponse(
        request=request,
        name="tools.html",
        context={"unread_count": get_unread_count(), "lse_open_time": lse_open_str},
    )


@page_router.get("/reports", response_class=HTMLResponse)
def reports_page(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="reports.html",
        context={"unread_count": get_unread_count()},
    )


@page_router.get("/data-sources/usage", response_class=HTMLResponse)
def data_sources_usage_page(request: Request, source: str = Query(default="yahoo"), date: str = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")):
    from data_sources.registry import ADAPTERS
    adapter = ADAPTERS.get(source)
    if adapter is None:
        return Response(status_code=404)
    if not date:
        date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return templates.TemplateResponse(
        request=request,
        name="data_sources_usage.html",
        context={"unread_count": get_unread_count(), "usage_date": date, "usage_source": source, "usage_source_label": adapter.label},
    )


@page_router.get("/data-sources/check-log", response_class=HTMLResponse)
def data_source_check_log_page(request: Request):
    from data_sources.check import FIELD_LABELS
    from data_sources.registry import ADAPTERS
    sources = [{"id": key, "label": adapter.label} for key, adapter in ADAPTERS.items() if key != "yahoo"]
    return templates.TemplateResponse(
        request=request,
        name="data_source_check_log.html",
        context={"unread_count": get_unread_count(), "check_sources": sources, "check_fields": FIELD_LABELS},
    )


@page_router.get("/dip-radar", response_class=HTMLResponse)
def dip_radar_page(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="dip_radar_summary.html",
        context={"unread_count": get_unread_count()},
    )


@page_router.get("/bubble-radar", response_class=HTMLResponse)
def bubble_radar_page(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="bubble_radar.html",
        context={
            "unread_count": get_unread_count(),
            "config": load_config(),
        },
    )


@page_router.get("/trap-monitor", response_class=HTMLResponse)
def trap_monitor_page(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="trap_monitor.html",
        context={
            "unread_count": get_unread_count(),
            "config": load_config(),
        },
    )


@page_router.get("/portfolio-heat-index", response_class=HTMLResponse)
def portfolio_heat_index_page(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="portfolio_heat_index.html",
        context={
            "unread_count": get_unread_count(),
            "config": load_config(),
        },
    )


@page_router.get("/pairs-spread", response_class=HTMLResponse)
def pairs_spread_monitor_page(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="pairs_spread_monitor.html",
        context={
            "unread_count": get_unread_count(),
            "config": load_config(),
        },
    )


@page_router.get("/head-shoulders", response_class=RedirectResponse)
def head_shoulders_page_redirect():
    return RedirectResponse(url="/pattern-detection", status_code=302)


@page_router.get("/pattern-detection", response_class=HTMLResponse)
def pattern_detection_page(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="pattern_detection.html",
        context={
            "unread_count": get_unread_count(),
            "config": load_config(),
        },
    )


@page_router.get("/pattern-detection/{ticker}", response_class=HTMLResponse)
def pattern_detection_detail_page(request: Request, ticker: str):
    ticker = normalize_ticker(ticker)
    return templates.TemplateResponse(
        request=request,
        name="pattern_detection_detail.html",
        context={
            "ticker": ticker,
            "unread_count": get_unread_count(),
            "config": load_config(),
        },
    )


@page_router.get("/predicted-movers", response_class=HTMLResponse)
def predicted_movers_page(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="predicted_movers.html",
        context={
            "unread_count": get_unread_count(),
            "config": load_config(),
        },
    )


@page_router.get("/sector-relative-momentum", response_class=HTMLResponse)
def sector_relative_momentum_page(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="sector_relative_momentum.html",
        context={
            "unread_count": get_unread_count(),
            "config": load_config(),
        },
    )


@page_router.get("/insider-activity", response_class=HTMLResponse)
def insider_activity_page(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="insider_activity.html",
        context={
            "unread_count": get_unread_count(),
            "config": load_config(),
        },
    )


@page_router.get("/ticker-notes", response_class=HTMLResponse)
def ticker_notes_page(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="ticker_notes.html",
        context={
            "unread_count": get_unread_count(),
            "config": load_config(),
        },
    )


@page_router.get("/predicted-movers/accuracy", response_class=HTMLResponse)
def predicted_movers_accuracy_page(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="predicted_movers_accuracy.html",
        context={
            "unread_count": get_unread_count(),
            "config": load_config(),
        },
    )


@page_router.get("/forensic-screener", response_class=HTMLResponse)
def forensic_screener_page(request: Request):
    from scheduling.scheduler_engine import get_all_job_last_runs
    job_last_runs = get_all_job_last_runs()
    return templates.TemplateResponse(
        request=request,
        name="forensic_screener.html",
        context={
            "unread_count": get_unread_count(),
            "config": load_config(),
            "fetch_last_run": time_engine.fmt_stored_utc((job_last_runs.get("forensic_quarterly_fetch_job") or {}).get("last_run"), fallback=""),
            "score_last_run": time_engine.fmt_stored_utc((job_last_runs.get("forensic_scores_job") or {}).get("last_run"), fallback=""),
        },
    )


@page_router.get("/fx-drag", response_class=HTMLResponse)
def fx_drag_page(request: Request):
    initial_data = portfolio_lifetime_fx_breakdown()
    return templates.TemplateResponse(
        request=request,
        name="fx_drag.html",
        context={
            "unread_count": get_unread_count(),
            "config": load_config(),
            "initial_data": initial_data,
            "initial_period": "lifetime",
            "css_version": CSS_VERSION,
        },
    )


@page_router.get("/seasonal-calendar", response_class=HTMLResponse)
def seasonal_calendar_page(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="seasonal_calendar.html",
        context={"unread_count": get_unread_count(), "css_version": CSS_VERSION},
    )


@page_router.get("/monte-carlo", response_class=HTMLResponse)
def monte_carlo_page(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="monte_carlo.html",
        context={
            "unread_count": get_unread_count(),
            "base_currency": load_config().get("BASE_CURRENCY", "GBP"),
            "default_drifts": ASSET_CLASS_DRIFTS_PCT,
            "bond_drift_source": DRIFT_SOURCES[BONDS],
            "cash_drift_source": DRIFT_SOURCES[CASH],
        },
    )


@page_router.get("/performance-analytics", response_class=HTMLResponse)
def performance_analytics_page(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="performance_analytics.html",
        context={"unread_count": get_unread_count(), "base_currency": load_config().get("BASE_CURRENCY", "GBP")},
    )


@page_router.get("/portfolio-optimizer", response_class=HTMLResponse)
def portfolio_optimizer_page(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="portfolio_optimizer.html",
        context={"unread_count": get_unread_count()},
    )


@page_router.get("/strategy-backtester", response_class=HTMLResponse)
def strategy_backtester_page(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="strategy_backtester.html",
        context={"unread_count": get_unread_count()},
    )


@page_router.get("/treasury-auctions", response_class=HTMLResponse)
def treasury_auctions_page(request: Request):
    conn = None
    rows = []
    summary = None
    try:
        conn = get_connection()
        raw = conn.execute("""
            SELECT
                cusip, maturity_label, auction_date, high_yield, bid_to_cover, tail_bp,
                direct_pct, indirect_pct, dealer_pct, offering_amt, alert_fired,
                AVG(bid_to_cover) OVER (
                    PARTITION BY maturity_label ORDER BY auction_date
                    ROWS BETWEEN 6 PRECEDING AND 1 PRECEDING
                ) AS baseline_btc,
                AVG(tail_bp) OVER (
                    PARTITION BY maturity_label ORDER BY auction_date
                    ROWS BETWEEN 6 PRECEDING AND 1 PRECEDING
                ) AS baseline_tail
            FROM treasury_auction_results
            ORDER BY auction_date DESC, maturity_label ASC
            LIMIT 100
        """).fetchall()
        rows = [dict(r) for r in raw]

        stats = conn.execute("""
            SELECT COUNT(*) AS total,
                   MIN(auction_date) AS first_date,
                   MAX(auction_date) AS last_check,
                   SUM(alert_fired) AS weak_count
            FROM treasury_auction_results
        """).fetchone()
        if stats and stats["total"]:
            summary = dict(stats)
    except Exception:
        pass
    finally:
        if conn:
            conn.close()

    from macro.treasury_auction_engine import is_weak, format_weakness_message
    for r in rows:
        _, r["weak_btc"], r["weak_tail"] = is_weak(
            r["bid_to_cover"], r["baseline_btc"], r["tail_bp"], r["baseline_tail"], r["maturity_label"],
        )

    latest_weak_message = None
    latest_weak_row = next((r for r in rows if r.get("alert_fired")), None)
    if latest_weak_row:
        latest_weak_message = format_weakness_message(
            latest_weak_row["maturity_label"], latest_weak_row["auction_date"],
            latest_weak_row["bid_to_cover"], latest_weak_row["baseline_btc"],
            latest_weak_row["tail_bp"], latest_weak_row["baseline_tail"],
            latest_weak_row["weak_btc"], latest_weak_row["weak_tail"],
        )

    cfg = load_config()
    auction_sched = cfg.get("SCHEDULING", {}).get("MACRO_AUCTIONS", {})
    auction_am_input = auction_sched.get("AM_TIME", time_engine.fmt_et_time_value("13:15"))
    auction_pm_input = auction_sched.get("PM_TIME", time_engine.fmt_et_time_value("15:30"))
    return templates.TemplateResponse(
        request=request,
        name="treasury_auctions.html",
        context={
            "unread_count": get_unread_count(),
            "config": cfg,
            "rows": rows,
            "summary": summary,
            "css_version": CSS_VERSION,
            "auction_am_input": auction_am_input,
            "auction_pm_input": auction_pm_input,
            "latest_weak_message": latest_weak_message,
        },
    )


@page_router.get("/market-regime", response_class=HTMLResponse)
def market_regime_page(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="market_regime.html",
        context={
            "unread_count": get_unread_count(),
            "config": load_config(),
        },
    )


@page_router.get("/stress-test", response_class=HTMLResponse)
def stress_test_page(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="stress_test.html",
        context={
            "unread_count": get_unread_count(),
            "config": load_config(),
        },
    )


@page_router.get("/ai-contagion", response_class=HTMLResponse)
async def ai_contagion_page(request: Request):
    from alerts.ai_contagion_engine import get_ai_contagion_data
    error_html = "<p class='error-text'>Data unavailable — please try again later.</p>"
    try:
        data = await run_in_threadpool(get_ai_contagion_data, 30)
        daily_dfs = data["daily_dfs"]
        intraday_dfs = data["intraday_dfs"]

        perf_daily_html = create_ai_contagion_performance_chart(daily_dfs, period_label="30-Day")
        perf_intraday_html = create_ai_contagion_performance_chart(intraday_dfs, period_label="Intraday") if intraday_dfs else ""
        corr_html = create_ai_contagion_correlation_heatmap(daily_dfs, window=20)
    except Exception as exc:
        logger.error("ai_contagion_page failed: %s", exc)
        perf_daily_html = error_html
        perf_intraday_html = ""
        corr_html = error_html

    return templates.TemplateResponse(
        request=request,
        name="ai_contagion.html",
        context={
            "perf_daily_html": perf_daily_html,
            "perf_intraday_html": perf_intraday_html,
            "corr_html": corr_html,
            "unread_count": get_unread_count(),
        },
    )


@page_router.get("/score-history", response_class=HTMLResponse)
def score_history_page(request: Request, filter: str = "all", ref: str = ""):
    from quant.score_analysis import get_score_analysis
    valid_filters = {"all", "portfolio", "watchlist"}
    active_filter = filter if filter in valid_filters else "all"
    data = get_score_analysis(active_filter)
    return templates.TemplateResponse(
        request=request,
        name="score_history.html",
        context={
            "data": data,
            "active_filter": active_filter,
            "back_url": safe_local_path(ref),
            "unread_count": get_unread_count(),
            "config": load_config(),
        }
    )


def _build_rss_base_url(server_url: str, port: int) -> str:
    base = str(server_url).rstrip('/')
    parsed = urlparse(base if "://" in base else f"http://{base}")
    hostname = parsed.hostname or ""
    is_local = hostname == "localhost"
    if not is_local:
        try:
            ipaddress.ip_address(hostname)
            is_local = True
        except ValueError:
            pass
    if is_local and parsed.port is None:
        return f"{base}:{port}"
    return base


@page_router.get("/rss/alerts.xml")
def rss_alerts_feed():
    cfg = load_config()
    if not cfg.get("NOTIFICATIONS", {}).get("RSS_FEED", {}).get("ENABLED", False):
        return Response(status_code=404)

    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT id, message_type, message_text, timestamp FROM system_notifications "
            "WHERE message_type IN ('Crash', 'Moonshot') ORDER BY id DESC LIMIT 50"
        )
        rows = cursor.fetchall()
    finally:
        if conn:
            conn.close()

    base_url = _build_rss_base_url(
        cfg.get("SERVER_URL", "http://localhost"),
        cfg.get("PORT", 8090)
    )
    now_str = email.utils.formatdate(usegmt=True)

    items = []
    for row in rows:
        dt = time_engine.parse_stored_utc((row["timestamp"] or "")[:19])
        pub_date = dt.strftime("%a, %d %b %Y %H:%M:%S +0000") if dt else now_str

        msg_type = row["message_type"]
        msg_text = row["message_text"] or ""

        m = re.search(r"triggered for ([A-Z0-9.\-\^=]+)\.", msg_text)
        ticker = m.group(1) if m else "Unknown"

        title = html_escape(f"{msg_type} Alert — {ticker}")
        desc = html_escape(msg_text.replace("**", ""))
        link = html_escape(f"{base_url}/stock/{ticker}")

        items.append(
            f"    <item>\n"
            f"      <title>{title}</title>\n"
            f"      <description>{desc}</description>\n"
            f"      <link>{link}</link>\n"
            f"      <pubDate>{pub_date}</pubDate>\n"
            f"      <guid isPermaLink=\"false\">alert-{row['id']}</guid>\n"
            f"    </item>"
        )

    feed_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0">\n'
        '  <channel>\n'
        '    <title>Quantamental Dashboard &#8212; Crash &amp; Moonshot Alerts</title>\n'
        f'    <link>{html_escape(base_url)}</link>\n'
        '    <description>Real-time intraday crash and moonshot alerts from your portfolio scanner</description>\n'
        f'    <lastBuildDate>{now_str}</lastBuildDate>\n'
        + ("\n".join(items) + "\n" if items else "")
        + '  </channel>\n'
        '</rss>'
    )

    return Response(content=feed_xml, media_type="application/rss+xml")


@page_router.get("/log-viewer", response_class=HTMLResponse)
def log_viewer_page(request: Request):
    cfg = load_config()
    fl = cfg.get("FILE_LOGGING", {})
    logging_enabled = fl.get("ENABLED", False)
    return templates.TemplateResponse(
        request=request,
        name="log_viewer.html",
        context={"logging_enabled": logging_enabled},
    )


@page_router.get("/mcp-log-viewer", response_class=HTMLResponse)
def mcp_log_viewer_page(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="mcp_log_viewer.html",
        context={"mcp_problem_rows": MCP_PROBLEM_ROWS},
    )


page_router.include_router(page_router_etf)
page_router.include_router(page_router_macro)
page_router.include_router(page_router_portfolio)
page_router.include_router(page_router_stock)
