import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Dict, Any, List

import pandas as pd
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from config import load_config, HISTORICAL_DIR, INTRADAY_DIR
import time_engine
from db.helpers import get_latest_composite_scores, get_latest_sentiment_scores, get_latest_var, get_upcoming_macro_events, macro_event_value, macro_release_history_text
from db.database import get_connection, get_auction_summary, get_ticker_registry_row, get_ticker_registry_row_by_future
from macro.macro_data_engine import get_uk_cpi_yoy_series, get_nominal_gdp_yoy_series, yield_gdp_link
from macro.regime_engine import get_latest_regime
from news.sentiment_engine import (
    fetch_parquet_data,
    get_sentiment_html,
    get_vix_spy_html,
    get_yield_equity_html,
    get_uk_yield_equity_html,
    get_ftse_gbp_html,
)
from markets import markets_engine
from utils import NON_YAHOO_REGISTRY_TICKERS, normalize_ticker, safe_ticker_filename
from quant.indicators import compute_close_only_indicators
from markets.market_pulse import get_intraday_points
from visuals.ticker_charts import (
    create_macro_chart,
    create_intraday_chart,
    create_yield_history_chart,
    create_reading_line_chart,
    intraday_market_tz,
    EXCHANGE_DELAYS,
)
from visuals.macro import (
    create_us_liquidity_chart,
    create_us_credit_chart,
    create_uk_liquidity_chart,
    create_uk_credit_chart,
    create_yield_curve_chart,
    create_us_inflation_chart,
    create_uk_inflation_chart,
    create_yield_vs_gdp_chart,
)
from constants import CSS_VERSION, MACRO_HIGH_IMPACT
from pages.page_helpers import get_unread_count, intraday_chart_revision

logger = logging.getLogger(__name__)

page_router_macro = APIRouter()
templates = Jinja2Templates(directory="templates")
templates.env.globals["css_version"] = CSS_VERSION


_INDEX_QUANT_DEFAULTS: Dict[str, Any] = dict.fromkeys([
    "rsi_14", "macd", "macd_signal", "macd_hist", "sma_50", "sma_200",
    "mom_1m", "mom_3m", "mom_6m", "mom_12m_skip1m", "hist_vol_20", "atr_pct",
    "var_95", "cvar_95", "sentiment_score", "volume", "volume_surge",
    "composite_score", "close_price", "date",
])

EVENT_GLOSSARY = {
    r"\bcpi\b": {"desc": "Consumer Price Index. The primary measure of inflation. Higher than expected forces Central Banks to keep rates high (Bearish for equities).", "polarity": "inverse"},
    r"\bppi\b": {"desc": "Producer Price Index. Measures wholesale inflation before it reaches consumers. A leading indicator for future CPI.", "polarity": "inverse"},
    r"\brpi\b|retail price index": {"desc": "Retail Price Index. An older UK inflation measure, still used heavily for wage and contract pricing negotiations.", "polarity": "inverse"},
    r"house price index": {"desc": "Measures housing inflation and consumer wealth effect.", "polarity": "direct"},
    r"\bfomc\b": {"desc": "Federal Open Market Committee. The Fed's policy body. Their rate decisions and minutes dictate global liquidity.", "polarity": "neutral"},
    r"\bboe\b": {"desc": "Bank of England. The UK's central bank. Sets base rates impacting GBP and UK equities.", "polarity": "neutral"},
    r"fed's.*speech|boe's.*speech": {"desc": "Central Bank Speaker. Unscheduled volatility risk. Markets scan these speeches for hawkish or dovish policy hints.", "polarity": "neutral"},
    r"auction": {"desc": "Sovereign Debt Auction (Bonds/Bills). Weak demand can cause Treasury yields to spike, triggering algorithmic equity sell-offs.", "polarity": "neutral"},
    r"\bpmi\b": {"desc": "Purchasing Managers' Index. A leading indicator of economic health. >50.0 indicates expansion; <50.0 indicates contraction/recession.", "polarity": "threshold"},
    r"\bgdp\b": {"desc": "Gross Domestic Product. The total value of goods produced. High GDP is bullish, but too hot can trigger inflation fears.", "polarity": "direct"},
    r"retail sales": {"desc": "Measures consumer spending, which makes up the majority of Western economic growth.", "polarity": "direct"},
    r"fed manufacturing|empire state|fed activity": {"desc": "Regional Fed Surveys (e.g., Philly, Kansas, NY). Early localized indicators of manufacturing health before national PMI data drops.", "polarity": "direct"},
    r"non-farm|nfp": {"desc": "Non-Farm Payrolls. US employment data. Strong jobs data can be bearish if it forces the Fed to keep rates high to cool the economy.", "polarity": "direct"},
    r"claimant count": {"desc": "UK Unemployment. The change in the number of people claiming jobless benefits. A rising number indicates economic weakness.", "polarity": "inverse"},
    r"jobless claims|unemployment claims": {"desc": "US Unemployment filings. Rising claims signal a cooling labor market, which can be perversely bullish if the market expects rate cuts.", "polarity": "neutral"},
    r"unemployment rate": {"desc": "Percentage of the total labor force that is unemployed. Serves as a primary mandate metric for central bank policy.", "polarity": "inverse"},
    r"building permits|housing starts": {"desc": "Leading indicators for the construction sector and broader economic health. Highly sensitive to interest rates.", "polarity": "direct"},
    r"mortgage applications": {"desc": "A direct measure of housing demand. Drops significantly when bond yields/mortgage rates rise.", "polarity": "direct"},
    r"crude oil|natural gas": {"desc": "Energy Inventories (EIA/API). Drops in supply can spike oil prices, driving up inflation and hurting consumer discretionary stocks.", "polarity": "inverse"},
}


def enrich_macro_events(events_list: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    for evt in events_list:
        evt_name = evt.get('event_name', '')
        evt['context'] = None
        evt['insight'] = ""
        evt['history_text'] = macro_release_history_text(evt.get('history') or {})
        evt['display_date'] = time_engine.fmt_stored_utc(evt.get('event_date'), fallback='')

        polarity = "neutral"
        for pattern, data in EVENT_GLOSSARY.items():
            if re.search(pattern, evt_name, re.IGNORECASE):
                evt['context'] = data["desc"]
                polarity = data["polarity"]
                break
        evt['forecast_display'] = macro_event_value(evt, 'forecast')
        evt['previous_display'] = macro_event_value(evt, 'previous')
        evt['actual_display'] = macro_event_value(evt, 'actual')
        f_val = evt.get('forecast_val')
        p_val = evt.get('previous_val')

        if f_val is not None and p_val is not None:
            try:
                f_num = float(f_val)
                p_num = float(p_val)
                delta = f_num - p_num
                if polarity == "inverse":
                    if delta < 0:
                        evt['insight'] = f"📉 Expected to drop by {delta:+.2f} (Cooling / Dovish)"
                    elif delta > 0:
                        evt['insight'] = f"📈 Expected to rise by {delta:+.2f} (Hot / Hawkish)"
                    else:
                        evt['insight'] = "⚖️ Expected to remain unchanged"
                elif polarity == "direct":
                    if delta > 0:
                        evt['insight'] = f"📈 Expected to grow by {delta:+.2f} (Expanding / Bullish)"
                    elif delta < 0:
                        evt['insight'] = f"📉 Expected to shrink by {delta:+.2f} (Slowing / Bearish)"
                    else:
                        evt['insight'] = "⚖️ Expected to remain unchanged"
                elif polarity == "threshold":
                    status = "Expansion" if f_num > 50.0 else "Contraction"
                    if delta > 0:
                        evt['insight'] = f"📈 Expected to rise by {delta:+.2f} (Est: {f_num} - {status})"
                    elif delta < 0:
                        evt['insight'] = f"📉 Expected to drop by {delta:+.2f} (Est: {f_num} - {status})"
                    else:
                        evt['insight'] = f"⚖️ Expected unchanged (Est: {f_num} - {status})"
                else:
                    if delta != 0:
                        evt['insight'] = f"Expected change: {delta:+.2f}"
                    else:
                        evt['insight'] = "Expected unchanged"
            except ValueError:
                pass

    return events_list


def _parse_cb_nlp_message(msg_text: str, timestamp: str) -> dict | None:
    try:
        result: dict = {"timestamp": time_engine.fmt_stored_utc(timestamp, fallback="")}
        for line in msg_text.split('\n'):
            if '**Event:**' in line:
                part = line.split('**Event:** ', 1)[1]
                result['event_name'] = part.split(' (')[0].strip()
                result['currency'] = part.split('(')[1].rstrip(')').strip()
            elif '**Calculated Tone:**' in line:
                result['tone'] = line.split('**Calculated Tone:** ', 1)[1].strip()
            elif '**Expected Equity Impact:**' in line:
                result['equity_impact'] = line.split('**Expected Equity Impact:** ', 1)[1].strip()
            elif '**Analyzed FinBERT Score:**' in line:
                result['score'] = line.split('**Analyzed FinBERT Score:** ', 1)[1].strip()
        if 'tone' not in result:
            return None
        tone_upper = result['tone'].upper()
        if 'HAWKISH' in tone_upper:
            result['css_class'] = 'risk-summary-red'
            result['header_class'] = 'red'
        elif 'DOVISH' in tone_upper:
            result['css_class'] = 'risk-summary-green'
            result['header_class'] = 'green'
        else:
            result['css_class'] = 'risk-summary-yellow'
            result['header_class'] = 'yellow'
        return result
    except Exception:
        return None


_YIELD_PARQUETS = {"US": ("TNX_BASELINE.parquet", "TNX_Close"), "UK": ("UK_GILT_BASELINE.parquet", "UK_Close")}


def _yield_vs_gdp_html(region: str) -> str:
    df_gdp = get_nominal_gdp_yoy_series(region).rename('value').to_frame()
    if df_gdp.empty:
        return "<p>Data unavailable.</p>"
    parquet_name, close_col = _YIELD_PARQUETS[region]
    df_yield = fetch_parquet_data(parquet_name, df_gdp.index.min().strftime('%Y-%m-%d')).rename(columns={close_col: 'value'})
    df_yield.index = pd.to_datetime(df_yield.index)
    return create_yield_vs_gdp_chart(df_yield, df_gdp, region)


@page_router_macro.get("/market-sentiment", response_class=HTMLResponse)
def market_sentiment_page(request: Request):
    regime_data = get_latest_regime()
    if not regime_data:
        regime_data = {
            "us_regime_label": "Unknown",
            "us_turbulence": None,
            "uk_regime_label": "Unknown",
            "uk_turbulence": None,
        }

    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM macro_regimes ORDER BY date DESC LIMIT 1")
        macro_row = cursor.fetchone()
        macro_regime = dict(macro_row) if macro_row else None
        now = datetime.now(timezone.utc)
        start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)

        horizon_48h = (now + timedelta(hours=48)).strftime('%Y-%m-%d %H:%M:%S')
        horizon_7d = (now + timedelta(days=7)).strftime('%Y-%m-%d %H:%M:%S')
        now_str = start_of_day.strftime('%Y-%m-%d %H:%M:%S')

        week_events = enrich_macro_events(get_upcoming_macro_events(now_str, horizon_7d)["events"])
        urgent_events = [e for e in week_events if e['event_date'] <= horizon_48h and e['impact'] == MACRO_HIGH_IMPACT]
        us_events = [e for e in week_events if e['currency'] == 'USD']
        uk_events = [e for e in week_events if e['currency'] == 'GBP']

        cb_nlp_latest = None
        cb_row = cursor.execute(
            "SELECT message_text, timestamp FROM system_notifications "
            "WHERE message_type = 'Macro NLP' AND message_text LIKE '%**Calculated Tone:**%' ORDER BY timestamp DESC LIMIT 1"
        ).fetchone()
        if cb_row:
            cb_nlp_latest = _parse_cb_nlp_message(cb_row["message_text"], cb_row["timestamp"])

        ai_contagion_status = []
        try:
            rows = cursor.execute(
                "SELECT scan_ts, leader_count, etf_count, alert_fired, payload_json "
                "FROM ai_contagion_snapshots ORDER BY scan_ts DESC LIMIT 5"
            ).fetchall()
            for r in rows:
                raw = json.loads(r["payload_json"] or '{"tickers":[],"severity_score":0.0}')
                if isinstance(raw, list):
                    tickers, severity_score = raw, 0.0
                else:
                    tickers, severity_score = raw.get("tickers", []), raw.get("severity_score", 0.0)
                ai_contagion_status.append({
                    "scan_ts": time_engine.fmt_stored_utc(r["scan_ts"], fallback=""),
                    "leader_count": r["leader_count"],
                    "etf_count": r["etf_count"],
                    "alert_fired": bool(r["alert_fired"]),
                    "tickers": tickers,
                    "severity_score": severity_score,
                })
        except Exception:
            pass  # table absent on first boot — silently ignore

        auction_rows = get_auction_summary()

        try:
            df_indicators = pd.read_sql_query("SELECT * FROM macro_indicators", conn)

            if not df_indicators.empty and 'date' in df_indicators.columns:
                df_indicators['date'] = pd.to_datetime(df_indicators['date'])
                df_indicators.set_index('date', inplace=True)

                # Extract wide columns and rename to 'value' to satisfy the Plotly wrappers
                df_m2 = df_indicators[['us_m2']].rename(columns={'us_m2': 'value'}).dropna().sort_index() if 'us_m2' in df_indicators.columns else pd.DataFrame()
                df_us_hy = df_indicators[['us_high_yield_spread']].rename(columns={'us_high_yield_spread': 'value'}).dropna().sort_index() if 'us_high_yield_spread' in df_indicators.columns else pd.DataFrame()
                df_m4 = df_indicators[['uk_m4']].rename(columns={'uk_m4': 'value'}).dropna().sort_index() if 'uk_m4' in df_indicators.columns else pd.DataFrame()
                df_uk_ig = df_indicators[['uk_corporate_spread']].rename(columns={'uk_corporate_spread': 'value'}).dropna().sort_index() if 'uk_corporate_spread' in df_indicators.columns else pd.DataFrame()
                df_yield_curve = df_indicators[['us_yield_curve']].rename(columns={'us_yield_curve': 'value'}).dropna().sort_index() if 'us_yield_curve' in df_indicators.columns else pd.DataFrame()
                df_us_cpi = df_indicators[['us_cpi_inflation']].rename(columns={'us_cpi_inflation': 'value'}).dropna().sort_index() if 'us_cpi_inflation' in df_indicators.columns else pd.DataFrame()
                df_uk_cpi = get_uk_cpi_yoy_series().rename('value').to_frame()
            else:
                df_m2 = df_us_hy = df_m4 = df_uk_ig = df_yield_curve = pd.DataFrame()
                df_us_cpi = df_uk_cpi = pd.DataFrame()
        except Exception as e:
            logger.error("Error processing macro indicators matrix: %s", e)
            df_m2 = df_us_hy = df_m4 = df_uk_ig = df_yield_curve = pd.DataFrame()
            df_us_cpi = df_uk_cpi = pd.DataFrame()

        try:
            df_spy = pd.read_parquet(HISTORICAL_DIR / "SP500_BASELINE.parquet")
        except Exception:
            df_spy = pd.DataFrame()

        try:
            df_ftse = pd.read_parquet(HISTORICAL_DIR / "FTSE_BASELINE.parquet")
        except Exception:
            df_ftse = pd.DataFrame()

        us_liquidity_html = create_us_liquidity_chart(df_spy, df_m2)
        us_credit_html = create_us_credit_chart(df_us_hy)
        uk_liquidity_html = create_uk_liquidity_chart(df_ftse, df_m4)
        uk_credit_html = create_uk_credit_chart(df_uk_ig)
        yield_curve_html = create_yield_curve_chart(df_yield_curve)
        us_inflation_html = create_us_inflation_chart(df_spy, df_us_cpi)
        uk_inflation_html = create_uk_inflation_chart(df_ftse, df_uk_cpi)

    except Exception as e:
        logger.error("Fatal error in market_sentiment route: %s", e)
        macro_regime = None
        urgent_events = []
        us_events = []
        uk_events = []
        us_liquidity_html = "<p>Data unavailable.</p>"
        us_credit_html = "<p>Data unavailable.</p>"
        uk_liquidity_html = "<p>Data unavailable.</p>"
        uk_credit_html = "<p>Data unavailable.</p>"
        yield_curve_html = "<p>Data unavailable.</p>"
        us_inflation_html = "<p>Data unavailable.</p>"
        uk_inflation_html = "<p>Data unavailable.</p>"
        cb_nlp_latest = None
        ai_contagion_status = []
        auction_rows = []
    finally:
        if conn:
            conn.close()

    yield_equity_html = get_yield_equity_html()
    uk_yield_equity_html = get_uk_yield_equity_html()
    ftse_gbp_html = get_ftse_gbp_html()
    us_yield_gdp_html = _yield_vs_gdp_html("US")
    uk_yield_gdp_html = _yield_vs_gdp_html("UK")

    return templates.TemplateResponse(
        request=request,
        name="market_sentiment.html",
        context={
            "sentiment_html":      get_sentiment_html(),
            "vix_spy_html":        get_vix_spy_html(),
            "yield_equity_html":   yield_equity_html,
            "uk_yield_equity_html": uk_yield_equity_html,
            "ftse_gbp_html":       ftse_gbp_html,
            "us_yield_gdp_html":   us_yield_gdp_html,
            "uk_yield_gdp_html":   uk_yield_gdp_html,
            "gdp_link":            yield_gdp_link(macro_regime),
            "us_liquidity_html":   us_liquidity_html,
            "us_credit_html":      us_credit_html,
            "uk_liquidity_html":   uk_liquidity_html,
            "uk_credit_html":      uk_credit_html,
            "yield_curve_html":    yield_curve_html,
            "us_inflation_html":   us_inflation_html,
            "uk_inflation_html":   uk_inflation_html,
            "regime_data":         regime_data,
            "macro_regime":        macro_regime,
            "urgent_events":       urgent_events,
            "us_events":           us_events,
            "macro_high_impact":   MACRO_HIGH_IMPACT,
            "uk_events":           uk_events,
            "cb_nlp_latest":       cb_nlp_latest,
            "ai_contagion_status": ai_contagion_status,
            "auction_rows":        auction_rows,
            "user_tz_label":       time_engine.now_local().strftime("%Z"),
            "unread_count":        get_unread_count(),
            "config":              load_config(),
        }
    )


def _close_only_ranges(close: pd.Series) -> dict:
    month, year = close.tail(21), close.tail(252)
    return {"month_low": month.min(), "month_high": month.max(), "year_low": year.min(), "year_high": year.max()}


def _reading_placeholder_html() -> str:
    return ("<div class='chart-ph chart-ph--sm'><span class='chart-ph__icon'>📭</span>"
            "<span class='chart-ph__title'>Not enough readings yet</span>"
            "<span class='chart-ph__hint'>FT.com gives one yield snapshot per refresh, so today's line builds up as the page refreshes.</span></div>")


@page_router_macro.get("/index/{ticker}", response_class=HTMLResponse)
def index_detail(request: Request, ticker: str):
    ticker = normalize_ticker(ticker)
    close_only = ticker in NON_YAHOO_REGISTRY_TICKERS
    registry_row = get_ticker_registry_row(ticker)
    is_future_page = False
    spot_of_future = None
    if registry_row is None:
        # Not a canonical (spot) registry ticker — check whether it's a paired future instead.
        # The Markets page now links straight to the future's own ticker (spot and future render
        # as two separate tiles, not one auto-swapping tile), so this renders the future's own
        # detail page directly rather than redirecting to its spot counterpart.
        future_row = get_ticker_registry_row_by_future(ticker)
        if future_row is not None:
            is_future_page = True
            spot_of_future = future_row
            registry_row = future_row

    showing_future = False
    future_display_name = None
    if registry_row and registry_row.get("future_ticker") and not is_future_page:
        _, _, showing_future = markets_engine.resolve_tile(registry_row)
        if showing_future:
            future_display_name = registry_row.get("future_display_name") or registry_row["display_name"]

    display_name = ticker
    if registry_row:
        display_name = (registry_row.get("future_display_name") or registry_row["display_name"]) if is_future_page else registry_row["display_name"]

    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()

        cursor.execute(
            "SELECT ticker, name, price, change_pts, change_pct, is_positive FROM market_pulse_cache WHERE ticker = ?",
            (ticker,)
        )
        pulse_row = cursor.fetchone()
        pulse = dict(pulse_row) if pulse_row else {
            "price": None, "change_pts": None, "change_pct": None,
            "is_positive": None, "name": display_name,
        }

        cursor.execute("""
            SELECT rsi_14, macd, macd_signal, macd_hist,
                   sma_50, sma_200, mom_1m, mom_3m, mom_6m, mom_12m_skip1m,
                   hist_vol_20, atr_pct,
                   volume, volume_surge, close_price, date
            FROM quant_signals
            WHERE ticker = ?
            ORDER BY date DESC LIMIT 1
        """, (ticker,))
        q_row = cursor.fetchone()
        quant = {**_INDEX_QUANT_DEFAULTS, **(dict(q_row) if q_row else {})}
        scored = get_latest_composite_scores([ticker])
        quant["composite_score"] = scored[0]["composite_score"] if scored else None
        quant["sentiment_score"] = get_latest_sentiment_scores([ticker]).get(ticker)
        tail_risk = get_latest_var([ticker]).get(ticker, {})
        quant.update(var_95=tail_risk.get("var_95"), cvar_95=tail_risk.get("cvar_95"))

        cursor.execute("SELECT currency FROM asset_profiles WHERE ticker = ?", (ticker,))
        ap = cursor.fetchone()
        currency = ap["currency"] if ap else ((registry_row or {}).get("currency") or "USD")
    finally:
        if conn:
            conn.close()

    intraday_revision = intraday_chart_revision(ticker, currency)
    price_action = None
    # Prefer fresh per-ticker parquet (written by /api/index/refresh); fall back to shared baseline
    # — but a future's own page must never fall back to its spot row's baseline (a different
    # instrument's price scale), so it correctly shows the "no data yet" placeholder instead.
    _safe_ticker = safe_ticker_filename(ticker)
    _ticker_parquet = HISTORICAL_DIR / f"{_safe_ticker}.parquet" if _safe_ticker else None
    _baseline_name = registry_row.get("baseline_parquet") if (registry_row and not is_future_page) else None
    parquet_path = _ticker_parquet if (_ticker_parquet and _ticker_parquet.exists()) else (HISTORICAL_DIR / _baseline_name if _baseline_name else None)
    try:
        df_macro = pd.read_parquet(parquet_path) if parquet_path else pd.DataFrame()
        if df_macro.empty:
            raise FileNotFoundError
        if close_only:
            close = df_macro['Close'].dropna()
            macro_html = create_yield_history_chart(close, ticker)
            price_action = _close_only_ranges(close)
            latest = compute_close_only_indicators(close).iloc[-1]
            quant.update({name: (None if pd.isna(value) else float(value)) for name, value in latest.items()})
        else:
            macro_html = create_macro_chart(df_macro, None, ticker)
            last_day = df_macro.iloc[-1]
            prev_day = df_macro.iloc[-2] if len(df_macro) > 1 else last_day
            last_21 = df_macro.tail(21)
            P = (prev_day['High'] + prev_day['Low'] + prev_day['Close']) / 3
            price_action = {
                "day_low": last_day['Low'], "day_high": last_day['High'],
                "month_low": last_21['Low'].min(), "month_high": last_21['High'].max(),
                "s1": (P * 2) - prev_day['High'],
                "s2": P - (prev_day['High'] - prev_day['Low']),
            }
    except FileNotFoundError:
        macro_html = "<div class='chart-ph chart-ph--lg'><span class='chart-ph__icon'>📭</span><span class='chart-ph__title'>No historical data yet</span></div>"
    except Exception as e:
        logger.warning("macro chart failed for %s: %s", ticker, e)
        macro_html = "<div class='chart-ph chart-ph--lg chart-ph--gap-sm'><span class='chart-ph__icon'>⚠️</span><span class='chart-ph__title'>Chart unavailable</span><span class='chart-ph__hint'>See the server log for details.</span></div>"

    if close_only:
        intraday_revision = ""
        readings = get_intraday_points(ticker)
        intraday_html = (
            create_reading_line_chart(readings, f"{ticker} - Today's FT Yield Readings", intraday_market_tz(ticker, currency))
            if len(readings) >= 2 else _reading_placeholder_html()
        )
    else:
        try:
            if not _safe_ticker:
                raise FileNotFoundError
            df_intraday = pd.read_parquet(INTRADAY_DIR / f"{_safe_ticker}_intraday.parquet")
            s1 = price_action['s1'] if price_action else None
            s2 = price_action['s2'] if price_action else None
            mkt_tz = intraday_market_tz(ticker, currency)
            delay_min = EXCHANGE_DELAYS.get(currency, 0)
            intraday_html = create_intraday_chart(df_intraday, ticker, s1=s1, s2=s2,
                                                  market_tz=mkt_tz, data_delay_minutes=delay_min)
        except FileNotFoundError:
            intraday_revision = ""
            intraday_html = "<div class='chart-ph chart-ph--sm'><span class='chart-ph__icon'>📭</span><span class='chart-ph__title'>No intraday data yet</span></div>"
        except Exception:
            intraday_revision = ""
            intraday_html = "<div class='chart-ph chart-ph--sm chart-ph--gap-sm'><span class='chart-ph__icon'>⚠️</span><span class='chart-ph__title'>Intraday data unavailable</span></div>"

    return templates.TemplateResponse(
        request=request, name="index_detail.html",
        context={
            "ticker":        ticker,
            "display_name":  display_name,
            "close_only":    close_only,
            "asset_type":    registry_row["asset_type"] if registry_row else None,
            "is_future_page": is_future_page,
            "spot_ticker":   spot_of_future["ticker"] if is_future_page else None,
            "spot_display_name": spot_of_future["display_name"] if is_future_page else None,
            "showing_future": showing_future,
            "future_ticker": registry_row.get("future_ticker") if registry_row else None,
            "future_display_name": future_display_name,
            "pulse":         pulse,
            "quant":         quant,
            "currency":      currency,
            "context_blurb": (registry_row.get("context_blurb") if registry_row else None) or "",
            "macro_html":    macro_html,
            "intraday_html": intraday_html,
            "intraday_revision": intraday_revision,
            "price_action":  price_action,
            "unread_count":  get_unread_count(),
            "config":        load_config(),
            "css_version":   CSS_VERSION,
        }
    )
