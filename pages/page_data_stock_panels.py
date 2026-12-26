import logging
from datetime import date, datetime, timedelta, timezone

import pandas as pd

import time_engine
from config import HISTORICAL_DIR, INTRADAY_DIR
from db.database import get_connection
from db.account_store import get_holding_price_limits_for_ticker
from constants import DATA_SOURCE_UPCOMING_EARNINGS_MAX_AGE_DAYS, EPS_QUARTERS_SHOWN
from data_sources import analyst, provenance
from data_sources.earnings import TIMING_TEXT, eps_text
from data_sources.types import Dataset
from db import data_sources as store
from db.data_source_stores import earnings_event, earnings_history, upcoming_earnings
from utils import format_currency, load_fundamentals_dump, measure_request_stage, safe_ticker_filename, upcoming_iso_date
from visuals.ticker_charts import (
    create_analyst_ratings_chart,
    create_eps_estimates_chart,
    create_price_targets_chart,
    create_macro_chart,
    create_intraday_chart,
    intraday_market_tz,
    EXCHANGE_DELAYS,
    create_anomaly_score_chart,
    create_anomaly_feature_radar,
    create_reverse_dcf_chart,
)
from universe.reverse_dcf_engine import ANCHOR_FCF, VERDICT_CLASSES, get_reverse_dcf, main_view, reading
from helpers import fundamentals_helpers as fh
from helpers.portfolio_service import get_rate_from_base, get_fx_cache_status
from tools.fx_drag_engine import compute_fx_breakdown
from quant.quant_signals import get_candlestick_patterns
from pages.page_helpers import intraday_chart_revision, _build_position_sizing_context, calculate_pnl

logger = logging.getLogger(__name__)


def earnings_timing(stock_data, ticker):
    if not stock_data.get('next_earnings_date'):
        return None, None
    try:
        e_date = datetime.strptime(stock_data['next_earnings_date'], '%Y-%m-%d').date()
        today = time_engine.now_local().date()
        return (e_date - today).days, (e_date - timedelta(days=7)).strftime('%Y-%m-%d')
    except Exception:
        logger.warning("Could not parse next_earnings_date for %s: %s", ticker, stock_data.get('next_earnings_date'))
        return None, None


def earnings_panel(ticker, stock_data):
    """Next report's timing and EPS estimate as display strings; {} without an upcoming date."""
    next_date = upcoming_iso_date(stock_data.get("next_earnings_date"))
    if not next_date:
        return {}
    event = earnings_event(ticker, next_date)
    return {
        "timing": TIMING_TEXT.get(event.get("timing")),
        "eps_est": eps_text(event["eps_est"], event.get("currency")) if event.get("eps_est") is not None else None,
    }


def fundamental_source_labels(ticker):
    """{stock_signals column, or the profile's business_summary: source name} of the values that do not come from Yahoo."""
    sources = {**provenance.non_yahoo(Dataset.PROFILE, ticker), **provenance.non_yahoo(Dataset.INFO, ticker)}
    return {field: analyst.source_label(source) for field, source in sources.items()}


# A report follows its quarter's end by at most this many days, and the next quarter's report comes later than that.
_REPORT_LAG_DAYS = 95


def _revenue_lines(est, est_currency, act=None, act_currency=None):
    return [f"Revenue {name}: {_dcf_money(value, currency)}"
            for name, value, currency in (("estimate", est, est_currency), ("actual", act, act_currency)) if value is not None]


def _yahoo_eps_points(quarters, events):
    """Chart points from Yahoo's quarters; a reported quarter's revenue comes from the Finviz or LSE Data report that followed it, as Yahoo gives none."""
    reported = [q for q in quarters if q["eps_act"] is not None][-EPS_QUARTERS_SHOWN:]
    points = []
    for quarter in reported + [q for q in quarters if q["eps_act"] is None]:
        end = date.fromisoformat(quarter["period_end"])
        lines = _revenue_lines(quarter["rev_est"], quarter["rev_currency"])
        if quarter["eps_act"] is not None:
            due = (end + timedelta(days=_REPORT_LAG_DAYS)).isoformat()
            report = next((e for e in events if quarter["period_end"] < e["report_date"] <= due), None)
            if report:
                lines = [f"Reported {report['report_date']}", *_revenue_lines(report["rev_est"], report["currency"], report["rev_act"], report["currency"])]
        points.append({"label": quarter["fiscal_period"] or f"{end:%b %y}", "detail": [f"Quarter ending {end:%d %b %Y}", *lines],
                       "estimate": quarter["eps_est"], "actual": quarter["eps_act"]})
    return points


def _stored_eps_points(ticker, source, reports):
    """Chart points from one other source's stored reports (its EPS basis differs from every other's), with its next report's estimate."""
    points = [{"label": f"{date.fromisoformat(r['report_date']):%b %y}",
               "detail": [f"Reported {r['report_date']}", *_revenue_lines(r["rev_est"], r["currency"], r["rev_act"], r["currency"])],
               "estimate": r["eps_est"], "actual": r["eps_act"]} for r in reversed(reports)]
    now = datetime.now(timezone.utc)
    seen_since = store.utc_stamp(now - timedelta(days=DATA_SOURCE_UPCOMING_EARNINGS_MAX_AGE_DAYS))
    next_date = upcoming_earnings(ticker, now.date().isoformat(), seen_since).get(source, (None,))[0]
    # A report published today is both the newest report and an upcoming date.
    event = earnings_event(ticker, next_date, source) if next_date and next_date > reports[0]["report_date"] else {}
    if event.get("eps_est") is not None:
        points.append({"label": f"{date.fromisoformat(next_date):%b %y}",
                       "detail": [f"Report due {next_date}", *_revenue_lines(event.get("rev_est"), event.get("currency"))],
                       "estimate": event["eps_est"], "actual": None})
    return points


def _eps_chart(ticker, estimates):
    quarters = estimates["quarters"] if estimates else []
    if not any(q["eps_act"] is not None for q in quarters):
        source, reports = analyst.other_source_reports(ticker, EPS_QUARTERS_SHOWN)
        if reports:
            points = _stored_eps_points(ticker, source, reports)
            return {"html": create_eps_estimates_chart(points, reports[0]["currency"]), "source": analyst.source_label(source)}
    if not quarters:
        return {"html": None}
    points = _yahoo_eps_points(quarters, earnings_history(ticker, 2 * EPS_QUARTERS_SHOWN))
    return {"html": create_eps_estimates_chart(points, quarters[0]["currency"]), "source": analyst.source_label(analyst.YAHOO)}


def _ratings_chart(estimates):
    counts = estimates["ratings"] if estimates else None
    if not counts:
        return {"html": None}
    return {"html": create_analyst_ratings_chart(counts), "analysts": sum(counts.values())}


def _price_targets_chart(ticker, price, currency):
    try:
        info = load_fundamentals_dump(ticker) or {}
    except (OSError, ValueError):
        logger.warning("Could not read the fundamentals dump of %s", ticker)
        info = {}
    targets = [info.get(key) for key in ("targetHighPrice", "targetMedianPrice", "targetLowPrice")]
    if not price or not all(targets):
        return {"html": None}
    return {"html": create_price_targets_chart(price, *targets, lambda value: format_currency(value, currency) if currency else f"{value:,.2f}"),
            "analysts": info.get("numberOfAnalystOpinions")}


def analyst_charts_panel(ticker, stock_data, price):
    """The EPS estimates, analyst ratings and price targets charts from stored data; Yahoo's estimates are fetched in the background when missing or due."""
    estimates, refreshing = analyst.page_estimates(ticker)
    return {
        "eps": _eps_chart(ticker, estimates),
        "ratings": _ratings_chart(estimates),
        "targets": _price_targets_chart(ticker, price, stock_data.get("currency")),
        "as_of": time_engine.fmt_stored_utc(estimates["fetched_at"]) if estimates else None,
        "refreshing": refreshing,
    }


def position_targets(ticker, stock_data, user_asset, is_in_watchlist):
    from accounts.accounts_engine import current_price_map, position_target_accounts

    portfolio_math = None
    # Without the quote currency a pence price cannot be told from a pound one, so the result could be 100 times out.
    if user_asset and stock_data.get('current_price') and stock_data['currency']:
        priced = current_price_map([ticker]).get(ticker)
        live_current_price = priced[0] if priced and priced[0] else stock_data['current_price']
        with measure_request_stage("fx_rate"):
            exchange_rate = get_rate_from_base(stock_data['currency'], cache_only=True)
        price_in_pence = stock_data['currency'] == 'GBp'

        global_math = calculate_pnl(
            user_asset.get('global_shares', 0),
            user_asset.get('global_buy_price', 0),
            exchange_rate,
            live_current_price,
            price_in_pence,
        )
        account_maths = []
        for acc in user_asset.get('accounts', []):
            acc_m = calculate_pnl(
                acc.get('shares', 0),
                acc.get('buy_price', 0),
                exchange_rate,
                live_current_price,
                price_in_pence,
            )
            if acc_m:
                acc_m["name"] = acc.get("name", "Unknown Account")
                account_maths.append(acc_m)

        if global_math:
            portfolio_math = {"global": global_math, "accounts": account_maths}

    target_accounts = position_target_accounts(user_asset, is_in_watchlist)
    holding_price_limits = get_holding_price_limits_for_ticker(ticker, with_reset=True) if target_accounts else {}

    return portfolio_math, target_accounts, holding_price_limits


def ticker_notes_for_display(ticker):
    from db.helpers import get_ticker_notes

    ticker_notes = get_ticker_notes(ticker)
    for note in ticker_notes:
        note["created_display"] = time_engine.fmt_stored_utc(note["created_at"])
        note["updated_display"] = time_engine.fmt_stored_utc(note.get("updated_at"))
    return ticker_notes


def fx_breakdown_for(ticker, stock_data, portfolio_math):
    if not portfolio_math or stock_data.get("currency") != "USD":
        return None
    now = datetime.now(timezone.utc)
    ytd_days = (now.date() - now.date().replace(month=1, day=1)).days or 1
    return compute_fx_breakdown(ticker, ytd_days)


def _macro_panel(ticker, currency):
    price_action = None
    safe_ticker = safe_ticker_filename(ticker)
    try:
        if not safe_ticker:
            raise FileNotFoundError
        df_macro = pd.read_parquet(HISTORICAL_DIR / f"{safe_ticker}.parquet")

        baseline_file = "FTSE_BASELINE.parquet" if ticker.endswith('.L') or currency in ['GBp', 'GBP'] else "SP500_BASELINE.parquet"
        try:
            df_baseline = pd.read_parquet(HISTORICAL_DIR / baseline_file)
        except Exception:
            df_baseline = None

        with measure_request_stage("chart"):
            macro_html = create_macro_chart(df_macro, df_baseline, ticker)

        if not df_macro.empty:
            last_day = df_macro.iloc[-1]
            prev_day = df_macro.iloc[-2] if len(df_macro) > 1 else last_day
            last_21 = df_macro.tail(21)

            P = (prev_day['High'] + prev_day['Low'] + prev_day['Close']) / 3
            price_action = {
                "day_low": last_day['Low'],
                "day_high": last_day['High'],
                "month_low": last_21['Low'].min(),
                "month_high": last_21['High'].max(),
                "s1": (P * 2) - prev_day['High'],
                "s2": P - (prev_day['High'] - prev_day['Low'])
            }
    except FileNotFoundError:
        df_macro = pd.DataFrame()
        macro_html = "<div class='chart-ph chart-ph--lg'><span class='chart-ph__icon'>📭</span><span class='chart-ph__title'>No historical data yet</span><span class='chart-ph__hint'>Press <strong>Refresh</strong> above to fetch price history for this asset.</span></div>"
    except Exception as e:
        logger.warning("macro chart failed for %s: %s", ticker, e)
        df_macro = pd.DataFrame()
        macro_html = "<div class='chart-ph chart-ph--lg chart-ph--gap-sm'><span class='chart-ph__icon'>⚠️</span><span class='chart-ph__title'>Chart unavailable</span><span class='chart-ph__hint'>See the server log for details.</span></div>"
    return df_macro, macro_html, price_action


def _intraday_panel(ticker, currency, df_macro, price_action):
    intraday_revision = intraday_chart_revision(ticker, currency)
    live_pattern_name = live_pattern_tooltip = live_pattern_score = None
    safe_ticker = safe_ticker_filename(ticker)
    try:
        if not safe_ticker:
            raise FileNotFoundError
        df_intraday = pd.read_parquet(INTRADAY_DIR / f"{safe_ticker}_intraday.parquet")
        if not df_intraday.empty and not df_macro.empty and len(df_macro) >= 2:
            curr_pseudo = pd.Series({
                'Open': df_intraday['Open'].iloc[0],
                'High': df_intraday['High'].max(),
                'Low': df_intraday['Low'].min(),
                'Close': df_intraday['Close'].iloc[-1]
            })
            live_patterns = get_candlestick_patterns(df_macro.iloc[-2], df_macro.iloc[-1], curr_pseudo)
            if live_patterns:
                live_pattern_name = live_patterns[0]["name"]
                live_pattern_tooltip = live_patterns[0]["tooltip"]
                live_pattern_score = live_patterns[0]["score"]

        s1_val = price_action['s1'] if price_action else None
        s2_val = price_action['s2'] if price_action else None
        mkt_tz = intraday_market_tz(ticker, currency)
        delay_min = EXCHANGE_DELAYS.get(currency, 0)
        with measure_request_stage("chart"):
            intraday_html = create_intraday_chart(
                df_intraday, ticker, s1=s1_val, s2=s2_val,
                live_pattern_name=live_pattern_name,
                live_pattern_tooltip=live_pattern_tooltip,
                live_pattern_score=live_pattern_score,
                market_tz=mkt_tz,
                data_delay_minutes=delay_min,
            )
    except FileNotFoundError:
        intraday_revision = ""
        intraday_html = "<div class='chart-ph chart-ph--sm'><span class='chart-ph__icon'>📭</span><span class='chart-ph__title'>No intraday data yet</span><span class='chart-ph__hint'>Press <strong>Refresh</strong> above to fetch today's intraday data.</span></div>"
    except Exception:
        intraday_revision = ""
        intraday_html = "<div class='chart-ph chart-ph--sm chart-ph--gap-sm'><span class='chart-ph__icon'>⚠️</span><span class='chart-ph__title'>Intraday data unavailable</span></div>"
    return intraday_html, intraday_revision


def price_chart_panels(ticker, currency):
    df_macro, macro_html, price_action = _macro_panel(ticker, currency)
    intraday_html, intraday_revision = _intraday_panel(ticker, currency, df_macro, price_action)
    return {
        "macro_html": macro_html,
        "price_action": price_action,
        "intraday_html": intraday_html,
        "intraday_revision": intraday_revision,
    }


def position_sizing_for(config_data, stock_data, user_asset):
    position_sizing_context = _build_position_sizing_context(config_data, [{"currency": stock_data["currency"]}])
    if user_asset:
        position_sizing_context["fx_status"].extend(get_fx_cache_status([stock_data["currency"]], from_base=True))
    return position_sizing_context


def anomaly_panel(ticker, stock_data, config_data):
    chart_html = (
        "<div class='chart-ph chart-ph--lg'>"
        "<span class='chart-ph__icon'>📊</span>"
        "<span class='chart-ph__title'>No anomaly data yet</span>"
        "<span class='chart-ph__hint'>Scores are written during market hours once models are trained.</span>"
        "</div>"
    )
    percentile = None
    radar_html = None
    conn = None
    try:
        conn = get_connection()
        anomaly_rows = conn.execute(
            "SELECT date, anomaly_score, close_price FROM quant_signals "
            "WHERE ticker = ? AND anomaly_score IS NOT NULL "
            "ORDER BY date DESC LIMIT 90",
            (ticker,),
        ).fetchall()
        if anomaly_rows:
            df_anomaly = pd.DataFrame(
                [(r["date"], r["anomaly_score"], r["close_price"]) for r in anomaly_rows],
                columns=["date", "anomaly_score", "close_price"],
            )
            df_anomaly["date"] = pd.to_datetime(df_anomaly["date"])
            df_anomaly.set_index("date", inplace=True)
            df_anomaly.sort_index(inplace=True)  # DESC fetch → re-sort ASC for chart
            anomaly_threshold = float(
                config_data.get("NOTIFICATIONS", {}).get("ANOMALY_ALERTS", {}).get("THRESHOLD", 0.7)
            )
            with measure_request_stage("chart"):
                chart_html = create_anomaly_score_chart(df_anomaly, ticker, threshold=anomaly_threshold)

            latest_score = df_anomaly["anomaly_score"].iloc[-1]
            history = df_anomaly["anomaly_score"]
            percentile = round(float((history <= latest_score).mean() * 100), 1)

            current_price = stock_data.get("current_price") or 0.0
            sma_50 = stock_data.get("sma_50") or current_price
            sma50_dist_pct = ((current_price - sma_50) / sma_50 * 100) if sma_50 else 0.0
            radar_features = {
                "volume_ratio":     stock_data.get("volume_surge") or 1.0,
                "rsi_14":           stock_data.get("rsi_14") or 50.0,
                "daily_return_pct": stock_data.get("mom_1m") or 0.0,
                "sma50_dist_pct":   sma50_dist_pct,
                "hist_vol_20":      stock_data.get("hist_vol_20") or 0.2,
                "beta":             stock_data.get("beta") or 1.0,
            }
            radar_html = create_anomaly_feature_radar(radar_features, ticker)
    except Exception:
        pass  # fallback placeholder already set
    finally:
        if conn:
            conn.close()
    return chart_html, percentile, radar_html


_ANCHOR_LABELS = {ANCHOR_FCF: "FCF CAGR", "revenue_cagr": "Revenue CAGR"}
_RATE_SOURCE_LABELS = {"UK_GILT_BASELINE": "UK 10Y gilt", "TNX_BASELINE": "US 10Y Treasury", "lsedata_UK10Y": "UK 10Y gilt (LSE Data)", "lsedata_US10Y": "US 10Y Treasury (LSE Data)", "config": "Configured rate"}
_FCF_BASE_LABELS = {"ttm": "TTM", "normalised_3y": "Normalised (3Y median margin)"}
_TARGET_MARGIN_LABELS = {"own_best_3y": "Company's best margin in last 3 years", "sector_median": "Sector median margin"}


def _dcf_pct(value, signed=False):
    if value is None:
        return "N/A"
    return f"{value * 100:+.1f}%" if signed else f"{value * 100:.1f}%"


def _dcf_money(value, currency):
    if value is None:
        return "N/A"
    for limit, suffix in ((1e12, "T"), (1e9, "B"), (1e6, "M")):
        if abs(value) >= limit:
            return f"{value / limit:,.2f}{suffix} {currency or ''}".strip()
    return f"{value:,.0f} {currency or ''}".strip()


def _dcf_gap(gap):
    return "N/A" if gap is None else f"{gap * 100:+.1f} pp"


def _dcf_horizon(cagr, anchor_type, gap, verdict, first_period, last_period):
    return {
        "growth": _dcf_pct(cagr, signed=True), "anchor_label": _ANCHOR_LABELS.get(anchor_type), "gap": _dcf_gap(gap),
        "verdict": verdict, "verdict_class": VERDICT_CLASSES.get(verdict, ""),
        "years": f"{first_period[:4]}\u2013{last_period[:4]}" if first_period and last_period else None,
    }


def _dcf_reading_text(row, label):
    """The sentence after the reading label, worded from the figures: a horizon can fail on its gap while the company still grew."""
    growth, long_gap = row["implied_fcf_cagr"], row["long_term_gap"]
    if label == fh.READING_DECLINE:
        return "the price assumes cash flow will fall, whatever the company has delivered."
    if label == fh.READING_NEITHER:
        if growth > fh.VERDICT_STRETCHED_GROWTH:
            return f"the price needs {_dcf_pct(growth)} growth a year for ten years, which few companies sustain."
        if long_gap > growth and row["expectation_gap"] > growth:
            long_measure, measure = ("cash flow" if row[key] == ANCHOR_FCF else "revenue" for key in ("long_term_anchor_type", "anchor_type"))
            shrinking = f"{measure} has been shrinking over the long term and lately" if long_measure == measure \
                else f"{long_measure} has been shrinking over the long term and its {measure} lately"
            return f"the price needs cash flow to hold up or grow, but the company's {shrinking}."
        return "the price asks for clearly more growth than the company has delivered, over the long term or lately."
    if label == fh.READING_BOTH:
        return "the price asks for growth close to or below what the company has delivered, over the long term and lately."
    if label == fh.READING_SURGE:
        return "the price asks for clearly more than the company's long-term pace, and only its recent record supports that."
    pace = "less than" if long_gap < 0 else "about"
    measure = "cash flow" if row["anchor_type"] == ANCHOR_FCF else "revenue"
    lately = f"{measure} has been shrinking lately" if row["historical_cagr"] < 0 else f"{measure} has fallen short of that pace lately"
    return f"the price asks for {pace} the company's long-term pace, but {lately}."


def reverse_dcf_panel(ticker):
    row = get_reverse_dcf(ticker)
    if row is None:
        return {"row": None}
    currency = row["currency"]
    view, reading_label = main_view(row), reading(row)
    recent = _dcf_horizon(row["historical_cagr"], row["anchor_type"], row["expectation_gap"], row["verdict"], row["recent_first_period"], row["recent_last_period"])
    long_term = None
    if row["long_term_verdict"] is not None:
        long_term = _dcf_horizon(row["long_term_cagr"], row["long_term_anchor_type"], row["long_term_gap"], row["long_term_verdict"], row["long_term_first_period"], row["long_term_last_period"])
    panel = {
        "row": row,
        "long_term": long_term,
        "recent": recent,
        "long_term_na_reason": view["fallback_reason"],
        "reading": reading_label,
        "reading_text": _dcf_reading_text(row, reading_label) if reading_label else None,
        "chart_html": None,
        "implied": _dcf_pct(row["implied_fcf_cagr"]),
        "fcf_base": _dcf_money(row["fcf_base"], currency),
        "fcf_base_label": _FCF_BASE_LABELS.get(row["fcf_base_type"]),
        "market_cap": _dcf_money(row["market_cap"], currency),
        "enterprise_value": _dcf_money(row["enterprise_value"], currency),
        "discount_rate": _dcf_pct(row["discount_rate"]),
        "risk_free": _dcf_pct(row["risk_free"]),
        "risk_free_source": _RATE_SOURCE_LABELS.get(row["risk_free_source"]),
        "beta": "N/A" if row["beta"] is None else f"{row['beta']:.2f}",
        "terminal_growth": _dcf_pct(row["terminal_growth"]),
        "implied_revenue": _dcf_pct(row["implied_revenue_cagr"]),
        "target_margin": _dcf_pct(row["target_margin"]),
        "current_margin": _dcf_pct(row["current_margin"]),
        "target_margin_label": _TARGET_MARGIN_LABELS.get(row["target_margin_source"]),
        "computed_at": time_engine.fmt_stored_utc(row["computed_at"]),
        "sensitivity": None,
    }
    if row["status"] != "ok":
        return panel
    if row["implied_fcf_cagr"] is not None and row["terminal_growth"] is not None:
        with measure_request_stage("chart"):
            panel["chart_html"] = create_reverse_dcf_chart(
                row["implied_fcf_cagr"], row["terminal_growth"],
                (f"Long-term {long_term['anchor_label']}", row["long_term_cagr"]) if long_term else None,
                (f"Recent {recent['anchor_label']}", row["historical_cagr"]) if row["historical_cagr"] is not None else None,
            )
    if row["sensitivity"]:
        panel["sensitivity"] = {
            "terminal_growths": [_dcf_pct(cell["terminal_growth"]) for cell in row["sensitivity"][0]["cells"]],
            "rows": [
                {
                    "discount_rate": _dcf_pct(sens_row["discount_rate"]),
                    "cells": [
                        {"text": _dcf_pct(cell["growth"]), "base": sens_row is row["sensitivity"][1] and index == 1}
                        for index, cell in enumerate(sens_row["cells"])
                    ],
                }
                for sens_row in row["sensitivity"]
            ],
        }
    return panel


def is_dip_monitored(ticker):
    conn = None
    try:
        conn = get_connection()
        today = datetime.now(timezone.utc).date().isoformat()
        dip_row = conn.execute(
            "SELECT 1 FROM intraday_monitors WHERE ticker = ? AND is_active = 1 AND expire_date >= ?",
            (ticker, today),
        ).fetchone()
        return bool(dip_row)
    except Exception:
        return False
    finally:
        if conn:
            conn.close()


def bubble_detail(ticker):
    try:
        from risk.bubble_radar_engine import get_bubble_ticker_detail
        return get_bubble_ticker_detail(ticker)
    except Exception:
        return None


def ticker_risk_row(ticker):
    conn = None
    try:
        conn = get_connection()
        row = conn.execute(
            "SELECT * FROM ticker_risk_contribution WHERE ticker = ?", (ticker,)
        ).fetchone()
        return dict(row) if row else None
    finally:
        if conn:
            conn.close()


def score_panels(ticker):
    from quant.score_analysis import compute_regime_weighted_score, evaluate_buy_recommendation_batch, evaluate_pillar_confluence

    pillar_confluence = evaluate_pillar_confluence(ticker)
    regime_weighted = compute_regime_weighted_score(ticker)
    buy_recommendation = evaluate_buy_recommendation_batch(
        [ticker], confluence_by_ticker={ticker: pillar_confluence},
        regime_score_by_ticker={ticker: regime_weighted},
    ).get(ticker)
    return pillar_confluence, regime_weighted, buy_recommendation
