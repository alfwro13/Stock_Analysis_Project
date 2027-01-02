import json
import logging
from datetime import date, datetime, time as dtime, timedelta, timezone

import numpy as np
import pandas as pd
from scipy import stats

import time_engine
from db.database import (
    fill_etf_actual,
    get_etf_predictor_config,
    get_etf_predictor_configs,
    get_etf_forecast_time,
    get_recent_prediction_errors,
    log_etf_prediction,
)
from notifications.notification_engine import notify
from quant.quant_signals import last_bar_without_new_price
from helpers.price_history_helpers import load_daily_close, normalized_close
from utils import normalize_currency_bucket
from data_sources.yahoo_engine import yahoo_engine

logger = logging.getLogger(__name__)

# Minimum resolved predictions before bias-correction/engine-blend weighting is trusted over
# a naive default — below this, 17 days of noisy history would overfit to a handful of points.
_MIN_HISTORY_FOR_CALIBRATION = 10

_CLOSES_DAYS = 65
_SAME_SCALE_TOLERANCE = 0.005

def _exchange_currency(exchange: str) -> str:
    info = time_engine.EXCHANGE_HOURS.get(exchange, {})
    return info.get("currency", "USD")


def detect_etf_info(etf_ticker: str) -> dict:
    """Returns {"exchange": str, "currency": str, "name": str}. Never raises."""
    exchange = time_engine.ticker_exchange_from_suffix(etf_ticker)
    currency = _exchange_currency(exchange)
    name = etf_ticker
    try:
        info = yahoo_engine.get_ticker_info(etf_ticker)
        if info:
            raw_ccy = info.get("currency") or info.get("financialCurrency") or ""
            if raw_ccy:
                currency = normalize_currency_bucket(raw_ccy)
            long_name = info.get("longName") or info.get("shortName") or ""
            if long_name:
                name = long_name
    except Exception as exc:
        logger.warning("detect_etf_info: ticker_info failed for %s: %s", etf_ticker, exc)
    return {"exchange": exchange, "currency": currency, "name": name}


def detect_fx_pair(etf_currency: str, constituent_currencies: list) -> str | None:
    """Returns Yahoo FX pair or None; pair as {etf_ccy}{constituent_ccy}=X so fx_adjustment sign is positive when ETF currency is stronger."""
    normalised_etf = normalize_currency_bucket(etf_currency)
    normalised_constituents = [normalize_currency_bucket(c) for c in constituent_currencies]
    if not normalised_constituents:
        return None
    counts: dict[str, int] = {}
    for c in normalised_constituents:
        counts[c] = counts.get(c, 0) + 1
    most_common = max(counts, key=counts.__getitem__)
    if normalised_etf == most_common:
        return None
    return f"{normalised_etf}{most_common}=X"


def get_next_open_date(etf_exchange: str) -> date:
    """Today while today's session has not closed, else the next session."""
    sessions = time_engine.session_neighbours(etf_exchange)
    if sessions["trading_day"] and sessions["last_session"] != sessions["today"]:
        return sessions["today"]
    return sessions["next_session"]


def _last_trading_date_for_exchange(exchange: str) -> date:
    """The latest session that has opened, today's included."""
    return time_engine.utc_to_exchange_local(time_engine.last_session_open_utc(exchange), exchange).date()


def _exchange_close_utc_dt(exchange: str, ref_date: date | None = None) -> datetime:
    day = ref_date or time_engine.exchange_local_date(exchange)
    return time_engine.session_close_utc(exchange, day).astimezone(timezone.utc).replace(tzinfo=None)


def _exchange_open_utc_dt(exchange: str, ref_date: date | None = None) -> datetime:
    day = ref_date or time_engine.exchange_local_date(exchange)
    return time_engine.session_open_utc(exchange, day).astimezone(timezone.utc).replace(tzinfo=None)


def _by_date(series: pd.Series) -> pd.Series:
    daily = normalized_close(series)
    return pd.Series(dtype=float) if daily is None else daily


def _session_close(etf_ticker: str, exchange: str, session: date, yahoo_daily: pd.Series, intraday: dict[str, pd.DataFrame]) -> tuple[float, str] | None:
    """(close, source) of the ETF's finished session: Yahoo's daily answer can lack the newest bars for hours after the close."""
    day = pd.Timestamp(session)
    daily = _by_date(yahoo_daily)
    if day in daily.index:
        return float(daily[day]), "yahoo_daily"
    stored = load_daily_close(etf_ticker, read_only=True)
    if stored is not None:
        stored = _by_date(stored)
        common = daily.index.intersection(stored.index)
        same_scale = common.empty or abs(stored[common[-1]] / daily[common[-1]] - 1.0) <= _SAME_SCALE_TOLERANCE
        if day in stored.index and same_scale:
            return float(stored[day]), "stored_history"
    bars = intraday.get(etf_ticker)
    if bars is not None and not bars.empty and "Close" in bars.columns:
        closes = bars["Close"].dropna()
        traded = closes[(closes.index >= _exchange_open_utc_dt(exchange, session)) & (closes.index <= _exchange_close_utc_dt(exchange, session))]
        if not traded.empty:
            return float(traded.iloc[-1]), "intraday_bar"
    return None


def _daily_return_since(closes: pd.Series, exchange: str, since: datetime) -> float | None:
    """Return of the sessions that closed after `since` (naive UTC), 0.0 when there was none; None when such a session has no bar."""
    closes = _by_date(closes)
    if closes.empty:
        return None
    newest_due = time_engine.session_neighbours(exchange)["last_session"]
    if newest_due is not None and newest_due > closes.index[-1].date() and _exchange_close_utc_dt(exchange, newest_due) > since:
        return None
    before = closes[[_exchange_close_utc_dt(exchange, day.date()) <= since for day in closes.index]]
    if before.empty:
        return None
    return float(closes.iloc[-1]) / float(before.iloc[-1]) - 1.0


def _fx_level_at(fx_pair: str | None, df: pd.DataFrame, intraday: dict[str, pd.DataFrame], at: datetime) -> float | None:
    bars = intraday.get(fx_pair) if fx_pair else None
    if bars is not None and not bars.empty and "Close" in bars.columns:
        earlier = bars["Close"].dropna()
        earlier = earlier[earlier.index <= at]
        if not earlier.empty:
            return float(earlier.iloc[-1])
    if fx_pair in df.columns:
        daily = _by_date(df[fx_pair])
        daily = daily[daily.index <= pd.Timestamp(at.date())]
        if not daily.empty:
            return float(daily.iloc[-1])
    return None


def closed_day_run_adds_nothing(config: dict) -> bool:
    """True on a day without a session of the ETF's exchange when no constituent market has traded since the forecast already stored for the next one."""
    exchange = time_engine.ticker_exchange_from_suffix(config["etf_ticker"])
    if time_engine.exchange_had_session(exchange, time_engine.exchange_local_date(exchange)):
        return False
    stored_at = get_etf_forecast_time(config["id"], get_next_open_date(exchange).isoformat())
    if stored_at is None:
        return False
    for market in _infer_constituent_exchanges([h["ticker"] for h in config["constituents"]]):
        if _exchange_close_utc_dt(market, _last_trading_date_for_exchange(market)) > stored_at:
            return False
    return True


def _filter_post_etf_close(df: pd.DataFrame, etf_exchange: str, ref_date: date | None = None) -> pd.DataFrame:
    if df.empty:
        return df
    return df[df.index >= _exchange_close_utc_dt(etf_exchange, ref_date)]


def _filter_pre_constituent_open(
    df: pd.DataFrame,
    constituent_exchange: str,
    ref_date: date | None = None,
) -> pd.DataFrame:
    """Pre-market bars before constituent_exchange opens; empty df when exchange has no premarket_open (e.g. LSE)."""
    if df.empty:
        return df
    exchange_info = time_engine.EXCHANGE_HOURS.get(constituent_exchange, {})
    if "premarket_open" not in exchange_info:
        return df.iloc[:0]
    constituent_open = _exchange_open_utc_dt(constituent_exchange, ref_date)
    ref = ref_date or datetime.now(timezone.utc).date()
    premarket_open_str = exchange_info["premarket_open"]
    h, m = map(int, premarket_open_str.split(":"))
    premarket_start = datetime.combine(ref, dtime(h, m))
    return df[(df.index >= premarket_start) & (df.index < constituent_open)]


# Canonical implementation lives in time_engine.py (also used by markets/markets_engine.py for ETF
# crash-alert benchmark resolution) — aliased here so existing call sites/imports are unchanged.
_ticker_exchange_explicit = time_engine.ticker_exchange_from_suffix


def _infer_constituent_exchanges(tickers: list) -> list[str]:
    """Distinct exchanges ordered by constituent count; first element drives signal timing and FX."""
    counts: dict[str, int] = {}
    for t in tickers:
        ex = _ticker_exchange_explicit(t)
        counts[ex] = counts.get(ex, 0) + 1
    if not counts:
        return ["NYSE"]
    return sorted(counts, key=counts.__getitem__, reverse=True)


def _constituent_currencies(tickers: list) -> list[str]:
    return [_exchange_currency(_ticker_exchange_explicit(t)) for t in tickers]


def _session_relationship(etf_exchange: str, primary_constituent_exchange: str) -> str:
    """'ahead': constituents close before ETF opens; 'behind': extend past ETF close; 'same': overlapping."""
    etf_open, etf_close = time_engine.market_window_utc(etf_exchange)
    con_open, con_close = time_engine.market_window_utc(primary_constituent_exchange)
    if con_close <= etf_open:
        return "ahead"
    if con_close > etf_close:
        return "behind"
    return "same"


def find_unknown_exchange_tickers(tickers: list) -> list[str]:
    """Tickers with unrecognised .XX suffixes; plain tickers (no dot) never flagged."""
    suffix_map = time_engine._SUFFIX_TO_EXCHANGE
    unknown = []
    for ticker in tickers:
        if "." not in ticker:
            continue
        suffix = "." + ticker.rsplit(".", 1)[1]
        if suffix.upper() not in suffix_map:
            unknown.append(ticker)
    return unknown


def _has_close_data(ticker: str, daily_df: pd.DataFrame) -> bool:
    return ticker in daily_df.columns and not daily_df[ticker].dropna().empty


def find_tickers_without_data(tickers: list) -> list[str] | None:
    """Tickers Yahoo returns no daily closes for, or None when no ticker answered (a Yahoo outage proves nothing).

    Uses the same call and period as _fetch_constituent_closes, so a ticker that passes is already cached for the run.
    """
    unique = list(dict.fromkeys(tickers))
    if not unique:
        return []
    frames = yahoo_engine.get_price_history(unique, period=f"{_CLOSES_DAYS}d", interval="1d")
    answered = {t for t, df in frames.items() if "Close" in df.columns and not df["Close"].dropna().empty}
    if not answered:
        return None
    return [t for t in unique if t not in answered]


def _warn_constituents_without_data(etf_ticker: str, constituents: list, daily_df: pd.DataFrame) -> None:
    """One log line per run for every constituent with no closes; its weight contributes nothing to the prediction."""
    missing = [h for h in constituents if not _has_close_data(h["ticker"], daily_df)]
    if not missing or daily_df.empty:
        return
    logger.warning(
        "%s: no price data for constituent(s) %s (%.1f%% of weight); their contribution is treated as zero. "
        "Correct the ticker in Settings > ETF Price Predictors.",
        etf_ticker, ", ".join(h["ticker"] for h in missing), sum(h["weight"] for h in missing) * 100,
    )


def _fetch_constituent_closes(config: dict, days: int = _CLOSES_DAYS) -> pd.DataFrame:
    constituent_tickers = [h["ticker"] for h in config["constituents"]]
    etf_ticker = config["etf_ticker"]
    fx_pair = config.get("_fx_pair")
    all_tickers = constituent_tickers + [etf_ticker]
    if fx_pair:
        all_tickers.append(fx_pair)
    ticker_dfs = yahoo_engine.get_price_history(all_tickers, period=f"{days}d", interval="1d")
    if not ticker_dfs:
        return pd.DataFrame()
    df = pd.DataFrame({t: df["Close"] for t, df in ticker_dfs.items() if "Close" in df.columns})
    return df.sort_index()


def _fetch_intraday_data(config: dict, period: str = "5d") -> dict[str, pd.DataFrame]:
    constituent_tickers = [h["ticker"] for h in config["constituents"]]
    etf_ticker = config["etf_ticker"]
    fx_pair = config.get("_fx_pair")
    all_tickers = [etf_ticker] + constituent_tickers
    if fx_pair:
        all_tickers.append(fx_pair)
    return yahoo_engine.get_intraday(all_tickers, period=period, interval="5m", prepost=True)


def _compute_intraday_returns(
    intraday: dict[str, pd.DataFrame],
    constituent_tickers: list,
    etf_exchange: str,
    constituent_exchanges: list[str],
    ref_date: date | None = None,
    daily_df: pd.DataFrame | None = None,
) -> tuple[dict[str, float], str]:
    """Returns ({ticker: return_fraction}, signal_source) with priority: post-ETF-close → intraday → daily."""
    now_utc = datetime.now(timezone.utc)
    primary_exchange = constituent_exchanges[0] if constituent_exchanges else "NYSE"
    trading_date = ref_date or _last_trading_date_for_exchange(etf_exchange)
    etf_close = _exchange_close_utc_dt(etf_exchange, trading_date)
    etf_trading = now_utc.replace(tzinfo=None) < etf_close
    returns: dict[str, float] = {}
    found_post = False
    found_intraday = False

    for ticker in constituent_tickers:
        df = intraday.get(ticker)
        if df is None or df.empty or "Close" not in df.columns:
            continue
        closes = df["Close"].dropna()
        ticker_exchange = _ticker_exchange_explicit(ticker)
        same_exchange = etf_exchange == ticker_exchange

        if not same_exchange:
            at_close = closes[closes.index <= etf_close]
            if not at_close.empty:
                ref_price = float(at_close.iloc[-1])
                if ref_price > 0:
                    post_close = closes[closes.index > etf_close]
                    if not post_close.empty:
                        r = float(post_close.iloc[-1]) / ref_price - 1.0
                        if abs(r) > 0.5:
                            continue
                        returns[ticker] = r
                        found_post = True
                        continue

        # A closed ETF's price already holds the day's earlier moves; later ones are the bars after its close, or whole sessions (_daily_return_since).
        if etf_trading and daily_df is not None and ticker in daily_df.columns:
            daily_series = daily_df[ticker].dropna()
            if len(daily_series) >= 2:
                yesterday_close = float(daily_series.iloc[-1])
                if yesterday_close > 0:
                    # Premarket/live bars are stamped with the real calendar date, not the
                    # "last completed session" — matching against that heuristic misses today's
                    # bars whenever the prior session was a holiday (skipped, not just a weekend).
                    today_bars = closes[closes.index.normalize() == pd.Timestamp(now_utc.date())]
                    if not today_bars.empty:
                        r = float(today_bars.iloc[-1]) / yesterday_close - 1.0
                        if abs(r) <= 0.5:
                            returns[ticker] = r
                            found_intraday = True

    if found_post:
        signal_source = "intraday_post_close"
    elif found_intraday:
        primary_open_utc, _ = time_engine.market_window_utc(primary_exchange)
        signal_source = (
            "intraday_live"
            if now_utc >= datetime.combine(now_utc.date(), primary_open_utc, tzinfo=timezone.utc)
            else "intraday_premarket"
        )
    else:
        signal_source = "daily_close"

    return returns, signal_source


def _compute_holdings_prediction(
    df: pd.DataFrame,
    constituents: list,
    fx_rate: float | None,
    last_etf_close: float,
    intraday_returns: dict[str, float] | None,
    fx_pair: str | None,
    since: datetime | None = None,
    fx_prev: float | None = None,
) -> dict | None:
    """Weighted constituent returns → predicted ETF price. With `since` (the ETF's last close, naive UTC) only later moves count, measured against the FX level fx_prev of that moment; without it (the ETF is trading) the newest daily move and the fx_pair column of df."""
    df_clean = df.dropna(how="all")
    contributions = []
    weighted_equity_change = 0.0
    used = 0

    if since is None and fx_pair and fx_pair in df_clean.columns and len(df_clean[fx_pair].dropna()) >= 2:
        fx_series = df_clean[fx_pair].dropna()
        fx_prev = float(fx_series.iloc[-2])

    for h in constituents:
        ticker = h["ticker"]
        weight = h["weight"]

        if intraday_returns and ticker in intraday_returns:
            constituent_return = intraday_returns[ticker]
        else:
            if ticker not in df_clean.columns:
                continue
            series = df_clean[ticker].dropna()
            if len(series) < 2:
                continue
            stopped_since = last_bar_without_new_price(ticker, None, series.to_frame())
            if stopped_since is not None:
                logger.warning("%s: no new daily price since %s (the share may have stopped trading); its move counts as zero in the prediction", ticker, stopped_since)
                constituent_return = 0.0
            elif since is None:
                constituent_return = float(series.iloc[-1]) / float(series.iloc[-2]) - 1.0
            else:
                constituent_return = _daily_return_since(series, _ticker_exchange_explicit(ticker), since)
                if constituent_return is None:
                    logger.warning("%s: no daily bar for its last session; left out of the prediction", ticker)
                    continue

        if abs(constituent_return) > 0.5:
            logger.warning("Skipping %s from prediction: implausible daily return %.1f%% (possible split mismatch)", ticker, constituent_return * 100)
            continue

        contribution = weight * constituent_return
        contributions.append({
            "ticker": ticker,
            "weight": round(weight, 4),
            "return_pct": round(constituent_return * 100, 3),
            "contribution_pct": round(contribution * 100, 3),
        })
        weighted_equity_change += contribution
        used += 1

    if used < 3:
        return None

    fx_change = 0.0
    if fx_pair and fx_rate is not None and fx_prev and fx_prev > 0:
        fx_change = (fx_rate / fx_prev) - 1.0

    fx_adjustment = -fx_change
    total_return = weighted_equity_change + fx_adjustment
    predicted_price = last_etf_close * (1.0 + total_return)

    return {
        "predicted_price": round(predicted_price, 2),
        "predicted_change_pct": round(total_return * 100, 3),
        "contributions": sorted(contributions, key=lambda x: abs(x["contribution_pct"]), reverse=True),
        "fx_adjustment_pct": round(fx_adjustment * 100, 3),
        "n_holdings_used": used,
    }


def _compute_regression_prediction(
    df: pd.DataFrame,
    etf_ticker: str,
    last_etf_close: float,
    constituent_tickers: list,
    session: date | None = None,
) -> dict | None:
    """OLS: etf_next_morning_return = α + β × avg_constituent_return. Returns price with 95% CI. A constituent return older than `session` is already in last_etf_close and counts as 0."""
    us_tickers = [t for t in constituent_tickers if t in df.columns]
    if etf_ticker not in df.columns or len(us_tickers) < 3:
        return None

    df_us = df[us_tickers].dropna(how="all")
    us_daily_ret = df_us.pct_change().mean(axis=1).dropna()

    etf_result = yahoo_engine.get_price_history([etf_ticker], period="70d", interval="1d")
    etf_raw = etf_result.get(etf_ticker)
    if etf_raw is None or etf_raw.empty:
        return None

    etf_opens = _by_date(etf_raw["Open"])
    etf_closes_raw = _by_date(etf_raw["Close"])
    etf_opens = etf_opens.reindex(etf_closes_raw.index)
    etf_next_open_ret = (etf_opens.shift(-1) / etf_closes_raw - 1.0).dropna()
    # A missing bar would pair a close with the open of a later session.
    sessions = time_engine.exchange_sessions(time_engine.ticker_exchange_from_suffix(etf_ticker), etf_closes_raw.index[0].date(), etf_closes_raw.index[-1].date())
    following = dict(zip(sessions, sessions[1:]))
    next_bar = dict(zip(etf_closes_raw.index, etf_closes_raw.index[1:]))
    etf_next_open_ret = etf_next_open_ret[[following.get(day.date()) == next_bar[day].date() for day in etf_next_open_ret.index]]

    common = us_daily_ret.index.normalize().intersection(etf_next_open_ret.index.normalize())
    if len(common) < 20:
        return None

    X = us_daily_ret.reindex(common).values
    y = etf_next_open_ret.reindex(common).values

    mask = ~(np.isnan(X) | np.isnan(y))
    X, y = X[mask], y[mask]
    if len(X) < 20:
        return None

    slope, intercept, r_value, _, _ = stats.linregress(X, y)
    residuals = y - (intercept + slope * X)
    residual_std = float(np.std(residuals))

    current_us_ret = float(us_daily_ret.iloc[-1]) if not us_daily_ret.empty and (session is None or us_daily_ret.index[-1].date() >= session) else 0.0
    predicted_ret = intercept + slope * current_us_ret
    predicted_price = last_etf_close * (1.0 + predicted_ret)
    interval = 1.96 * residual_std

    return {
        "predicted_price": round(predicted_price, 2),
        "predicted_change_pct": round(predicted_ret * 100, 3),
        "lower_bound": round(last_etf_close * (1.0 + predicted_ret - interval), 2),
        "upper_bound": round(last_etf_close * (1.0 + predicted_ret + interval), 2),
        "alpha": round(float(intercept), 6),
        "beta": round(float(slope), 4),
        "r_squared": round(float(r_value**2), 4),
        "n_observations": int(len(X)),
        "residual_std_pct": round(residual_std * 100, 3),
    }


def _compute_bias_corrected_prediction(
    config_id: int,
    prediction_type: str,
    predicted_change_pct: float,
    last_etf_close: float,
) -> dict | None:
    """Shifts the standard prediction by the trailing mean signed error over past resolved predictions."""
    history = get_recent_prediction_errors(config_id, prediction_type, limit=_MIN_HISTORY_FOR_CALIBRATION)
    if len(history) < _MIN_HISTORY_FOR_CALIBRATION:
        return None
    signed_errors = [
        h["actual_change_pct"] - h["predicted_change_pct"] for h in history
        if h.get("actual_change_pct") is not None and h.get("predicted_change_pct") is not None
    ]
    if not signed_errors:
        return None
    mean_signed_error = sum(signed_errors) / len(signed_errors)
    corrected_change_pct = predicted_change_pct + mean_signed_error
    return {
        "price": round(last_etf_close * (1.0 + corrected_change_pct / 100), 2),
        "change_pct": round(corrected_change_pct, 3),
    }


def _compute_blended_prediction(
    config_id: int,
    prediction_type: str,
    holdings_result: dict | None,
    regression_result: dict | None,
    last_etf_close: float,
) -> dict | None:
    """Blends the Holdings and Regression engines, weighted inversely by each engine's trailing MAE."""
    if holdings_result is None and regression_result is None:
        return None
    if holdings_result is None or regression_result is None:
        single = holdings_result or regression_result
        return {"price": single["predicted_price"], "change_pct": single["predicted_change_pct"]}

    history = get_recent_prediction_errors(config_id, prediction_type, limit=_MIN_HISTORY_FOR_CALIBRATION)
    usable = [
        h for h in history
        if h.get("holdings_predicted_price") is not None and h.get("regression_predicted_price") is not None
    ]
    if len(usable) < _MIN_HISTORY_FOR_CALIBRATION:
        weight_holdings = 0.5
    else:
        mae_holdings = sum(abs(h["holdings_predicted_price"] - h["actual_open"]) for h in usable) / len(usable)
        mae_regression = sum(abs(h["regression_predicted_price"] - h["actual_open"]) for h in usable) / len(usable)
        inv_holdings = 1.0 / mae_holdings if mae_holdings > 0 else 1e6
        inv_regression = 1.0 / mae_regression if mae_regression > 0 else 1e6
        weight_holdings = inv_holdings / (inv_holdings + inv_regression)

    blended_change_pct = (
        weight_holdings * holdings_result["predicted_change_pct"]
        + (1.0 - weight_holdings) * regression_result["predicted_change_pct"]
    )
    return {
        "price": round(last_etf_close * (1.0 + blended_change_pct / 100), 2),
        "change_pct": round(blended_change_pct, 3),
    }


def fetch_shared_prediction_data(config: dict) -> tuple[pd.DataFrame, dict[str, pd.DataFrame]]:
    """Single fetch of daily closes + intraday bars, reused by run_prediction/correlation/overlay
    instead of each independently re-fetching the same tickers."""
    etf_ticker = config["etf_ticker"]
    constituent_tickers = [h["ticker"] for h in config["constituents"]]
    etf_info = detect_etf_info(etf_ticker)
    constituent_ccys = _constituent_currencies(constituent_tickers)
    fx_pair = detect_fx_pair(etf_info["currency"], constituent_ccys)
    config["_fx_pair"] = fx_pair

    daily_df = _fetch_constituent_closes(config)
    try:
        intraday = _fetch_intraday_data(config)
    except Exception as exc:
        logger.warning("fetch_shared_prediction_data intraday fetch failed for %s: %s", etf_ticker, exc)
        intraday = {}
    return daily_df, intraday


def run_prediction(
    config_id: int,
    daily_df: pd.DataFrame | None = None,
    intraday_data: dict[str, pd.DataFrame] | None = None,
) -> dict:
    config = get_etf_predictor_config(config_id)
    if config is None:
        return {"status": "error", "error": f"Config {config_id} not found", "predicted_price": None}

    etf_ticker = config["etf_ticker"]
    constituents = config["constituents"]
    constituent_tickers = [h["ticker"] for h in constituents]

    etf_info = detect_etf_info(etf_ticker)
    etf_exchange = etf_info["exchange"]
    etf_currency = etf_info["currency"]

    constituent_exchanges = _infer_constituent_exchanges(constituent_tickers)
    constituent_ccys = _constituent_currencies(constituent_tickers)
    fx_pair = detect_fx_pair(etf_currency, constituent_ccys)

    config["_fx_pair"] = fx_pair

    # Copy — this function's own ETF-missing fallback below mutates df in place, and the
    # caller may be reusing this same daily_df object for the correlation/overlay calls too.
    df = daily_df.copy() if daily_df is not None else _fetch_constituent_closes(config)

    _warn_constituents_without_data(etf_ticker, constituents, df)

    if etf_ticker not in df.columns or df[etf_ticker].dropna().empty:
        fallback = yahoo_engine.get_price_history([etf_ticker], period=f"{_CLOSES_DAYS}d", interval="1d")
        fallback_df = fallback.get(etf_ticker)
        if fallback_df is not None and not fallback_df.empty:
            close = fallback_df["Close"].copy()
            if close.index.tz is not None:
                close.index = close.index.tz_localize(None)
            close.index = close.index.normalize()
            df.index = df.index.normalize()
            df[etf_ticker] = close.reindex(df.index)

    intraday: dict[str, pd.DataFrame] = {}
    try:
        intraday = intraday_data if intraday_data is not None else _fetch_intraday_data(config)
    except Exception as exc:
        logger.warning("Intraday signal fetch failed for config %s, using daily closes: %s", config_id, exc)

    etf_closes = _by_date(df[etf_ticker]) if etf_ticker in df.columns else pd.Series(dtype=float)
    opened_session = _last_trading_date_for_exchange(etf_exchange)
    etf_trading = datetime.now(timezone.utc).replace(tzinfo=None) < _exchange_close_utc_dt(etf_exchange, opened_session)
    last_session = time_engine.session_neighbours(etf_exchange)["last_session"]
    if etf_trading and not etf_closes.empty and etf_closes.index[-1].date() == opened_session:
        last_etf_close, base_source = float(etf_closes.iloc[-1]), "live_price"
    else:
        found = _session_close(etf_ticker, etf_exchange, last_session, etf_closes, intraday)
        if found is None:
            return {"status": "error", "error": f"{etf_ticker} has no close for its last session ({last_session})", "predicted_price": None}
        last_etf_close, base_source = found
        if base_source != "yahoo_daily":
            logger.warning("%s: Yahoo's daily prices lack the close of %s; taken from %s", etf_ticker, last_session, base_source)
    since = None if etf_trading else _exchange_close_utc_dt(etf_exchange, last_session)

    fx_rate = None
    if fx_pair:
        fx_rate = yahoo_engine.get_fx_rate(fx_pair)
        if fx_rate is None:
            logger.warning("FX rate unavailable for %s; predicting without an FX adjustment", fx_pair)

    signal_source = "daily_close"
    intraday_returns: dict[str, float] | None = None

    try:
        intraday_returns, signal_source = _compute_intraday_returns(
            intraday, constituent_tickers,
            etf_exchange, constituent_exchanges,
            ref_date=opened_session,
            daily_df=df,
        )
        if not intraday_returns:
            intraday_returns = None
    except Exception as exc:
        logger.warning("Intraday signal failed for config %s, using daily closes: %s", config_id, exc)

    holdings_result = _compute_holdings_prediction(
        df, constituents, fx_rate, last_etf_close, intraday_returns, fx_pair,
        since=since, fx_prev=None if since is None else _fx_level_at(fx_pair, df, intraday, since),
    )
    data_source = "holdings" if holdings_result is not None else "regression_only"
    regression_result = _compute_regression_prediction(df, etf_ticker, last_etf_close, constituent_tickers, session=last_session)

    if holdings_result is not None:
        primary_price = holdings_result["predicted_price"]
        primary_change = holdings_result["predicted_change_pct"]
    elif regression_result is not None:
        primary_price = regression_result["predicted_price"]
        primary_change = regression_result["predicted_change_pct"]
    else:
        return {
            "status": "error",
            "error": "Insufficient constituent data (< 3 with prices)",
            "predicted_price": None,
        }

    primary_constituent = constituent_exchanges[0] if constituent_exchanges else etf_exchange
    session_rel = _session_relationship(etf_exchange, primary_constituent)

    # "us_open_impact" when constituents trade after ETF close ("behind"); otherwise "next_open".
    if session_rel == "behind" and signal_source in ("intraday_premarket", "intraday_live"):
        prediction_type = "us_open_impact"
    else:
        prediction_type = "next_open"

    unknown = find_unknown_exchange_tickers(constituent_tickers)
    if unknown:
        notify(
            "etf_predictor",
            "Warning",
            f"{etf_ticker}: constituent tickers {unknown} use suffixes not found in "
            f"exchange_hours.json. Exchange markers will default to NYSE. "
            f"Add the exchange definition to data/exchange_hours.json to fix.",
        )

    bias_result = None
    blended_result = None
    try:
        bias_result = _compute_bias_corrected_prediction(
            config_id, prediction_type, primary_change, last_etf_close
        )
        blended_result = _compute_blended_prediction(
            config_id, prediction_type, holdings_result, regression_result, last_etf_close
        )
    except Exception as exc:
        logger.warning("Bias/blend prediction variants failed for config %s: %s", config_id, exc)

    as_of_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    result = {
        "status": "success",
        "config_id": config_id,
        "predicted_price": primary_price,
        "last_etf_close": round(last_etf_close, 2),
        "base_source": base_source,
        "predicted_change_pct": primary_change,
        "data_source": data_source,
        "signal_source": signal_source,
        "prediction_type": prediction_type,
        "session_relationship": session_rel,
        "constituent_exchanges": constituent_exchanges,
        "fx_rate": round(fx_rate, 4) if fx_rate is not None else None,
        "fx_pair": fx_pair,
        "as_of_utc": as_of_utc,
        "as_of_local": time_engine.fmt_datetime(datetime.now(timezone.utc)),
        "next_open_date": get_next_open_date(etf_exchange).isoformat(),
        "n_holdings_used": holdings_result["n_holdings_used"] if holdings_result else 0,
        "holdings_engine": holdings_result,
        "regression_engine": regression_result,
        "bias_corrected_price": bias_result["price"] if bias_result else None,
        "bias_corrected_change_pct": bias_result["change_pct"] if bias_result else None,
        "blended_price": blended_result["price"] if blended_result else None,
        "blended_change_pct": blended_result["change_pct"] if blended_result else None,
        "constituent_snapshot": json.dumps(constituents),
        "etf_info": etf_info,
        "error": None,
    }
    # While the ETF trades, the open of its target day has passed: such a forecast is shown but never stored over the one made before the open.
    result["stored"] = prediction_type != "next_open" or not etf_trading
    if result["stored"]:
        log_etf_prediction(config_id, result)
    return result


def get_etf_correlation_data(config: dict, days: int = 60, daily_df: pd.DataFrame | None = None) -> dict:
    constituent_tickers = [h["ticker"] for h in config["constituents"]]
    etf_ticker = config["etf_ticker"]

    if daily_df is not None:
        df = daily_df
    else:
        etf_info = detect_etf_info(etf_ticker)
        constituent_ccys = _constituent_currencies(constituent_tickers)
        fx_pair = detect_fx_pair(etf_info["currency"], constituent_ccys)

        all_tickers = constituent_tickers + [etf_ticker]
        if fx_pair:
            all_tickers.append(fx_pair)

        ticker_dfs = yahoo_engine.get_price_history(all_tickers, period=f"{days + 5}d", interval="1d")
        if not ticker_dfs:
            return {"normalized_df": pd.DataFrame(), "rolling_corr": pd.Series(dtype=float), "error": "No data"}
        df = pd.DataFrame({t: d["Close"] for t, d in ticker_dfs.items() if "Close" in d.columns})

    df = df.sort_index().dropna(how="all").tail(days)

    if df.empty:
        return {"normalized_df": pd.DataFrame(), "rolling_corr": pd.Series(dtype=float), "error": "No data"}

    valid_starts = [v for v in df.apply(lambda col: col.first_valid_index()) if v is not None]
    if valid_starts:
        df = df.loc[max(valid_starts):]

    normalized = df.div(df.iloc[0]) * 100
    valid_cols = [
        c for c in normalized.columns
        if c == etf_ticker or (50.0 <= float(normalized[c].dropna().iloc[-1]) <= 150.0)
    ] if not normalized.empty else []
    normalized = normalized[valid_cols]

    us_cols = [t for t in constituent_tickers if t in normalized.columns]
    rolling_corr = pd.Series(dtype=float)
    if us_cols and etf_ticker in normalized.columns:
        us_basket = normalized[us_cols].mean(axis=1)
        rolling_corr = (
            normalized[etf_ticker].pct_change()
            .rolling(window=30, min_periods=15)
            .corr(us_basket.pct_change())
        )

    return {"normalized_df": normalized, "raw_df": df, "rolling_corr": rolling_corr, "error": None}


def get_etf_recent_closes(etf_ticker: str, daily_df: pd.DataFrame | None = None, n: int = 25) -> pd.Series | None:
    if daily_df is not None and etf_ticker in daily_df.columns:
        closes = daily_df[etf_ticker].dropna().tail(n)
        if not closes.empty:
            return closes
    return load_daily_close(etf_ticker, cache_only=True, tail=n)


def get_etf_intraday_overlay_data(
    config: dict,
    prediction: dict | None = None,
    intraday_data: dict[str, pd.DataFrame] | None = None,
    daily_df: pd.DataFrame | None = None,
) -> dict:
    now_utc = datetime.now(timezone.utc)
    etf_ticker = config["etf_ticker"]
    constituent_tickers = [h["ticker"] for h in config["constituents"]]
    etf_info = detect_etf_info(etf_ticker)
    etf_exchange = etf_info["exchange"]
    trading_date = _last_trading_date_for_exchange(etf_exchange)

    window_start = now_utc - timedelta(hours=25)

    all_tickers = [etf_ticker] + constituent_tickers
    intraday = (
        intraday_data if intraday_data is not None
        else yahoo_engine.get_intraday(all_tickers, period="5d", interval="5m", prepost=True)
    )

    def _strip_tz(df: pd.DataFrame) -> pd.DataFrame:
        df = df.copy()
        if df.index.tz is None:
            df.index = df.index.tz_localize(timezone.utc)
        else:
            df.index = df.index.tz_convert(timezone.utc)
        return df

    etf_series = pd.Series(dtype=float)
    etf_df = intraday.get(etf_ticker)
    if etf_df is not None and not etf_df.empty and "Close" in etf_df.columns:
        etf_df = _strip_tz(etf_df)
        etf_series = etf_df.loc[etf_df.index >= window_start, "Close"].dropna()

    constituent_series: dict[str, pd.Series] = {}
    for ticker in constituent_tickers:
        df = intraday.get(ticker)
        if df is None or df.empty or "Close" not in df.columns:
            continue
        df = _strip_tz(df)
        bars = df[df.index >= window_start]["Close"].dropna()
        if not bars.empty:
            constituent_series[ticker] = bars

    if daily_df is None:
        daily_dfs = yahoo_engine.get_price_history([etf_ticker] + constituent_tickers, period="10d", interval="1d")
        daily_df = pd.DataFrame(
            {t: d["Close"] for t, d in (daily_dfs or {}).items() if "Close" in d.columns}
        )

    etf_last_close = (prediction or {}).get("last_etf_close") or 0.0
    if not etf_last_close and etf_ticker in daily_df.columns:
        s = daily_df[etf_ticker].dropna()
        if not s.empty:
            etf_last_close = float(s.iloc[-1])

    prev_closes = {}
    for t in constituent_tickers:
        if t in daily_df.columns:
            s = daily_df[t].dropna()
            if not s.empty:
                prev_closes[t] = float(s.iloc[-1])

    constituent_exchanges = _infer_constituent_exchanges(constituent_tickers) if constituent_tickers else [etf_exchange]
    primary_constituent = constituent_exchanges[0]
    session_rel = _session_relationship(etf_exchange, primary_constituent)

    return {
        "etf_series": etf_series,
        "constituent_series": constituent_series,
        "now_utc": now_utc,
        "trading_date": trading_date,
        "etf_last_close": etf_last_close,
        "constituent_prev_closes": prev_closes,
        "prediction": prediction or {},
        "next_open_date": get_next_open_date(etf_exchange),
        "constituent_exchanges": constituent_exchanges,
        "session_relationship": session_rel,
    }


def fill_actuals_for_config(config_id: int) -> None:
    config = get_etf_predictor_config(config_id)
    if config is None:
        return
    etf_ticker = config["etf_ticker"]
    try:
        etf_exchange = detect_etf_info(etf_ticker)["exchange"]
        hist = yahoo_engine.get_price_history([etf_ticker], period="5d", interval="1d")
        etf_df = hist.get(etf_ticker)
        if etf_df is None or etf_df.empty or "Open" not in etf_df.columns:
            return

        etf_df = etf_df.copy()
        etf_df.index = etf_df.index.normalize()
        if etf_df.index.tz is not None:
            etf_df.index = etf_df.index.tz_localize(None)

        today = datetime.now(timezone.utc).date()
        exchange_open_now = time_engine.is_market_open(etf_exchange)

        # Backfill every day in the window, not just the latest — a single missed run
        # (Yahoo error, restart, misfire) must not permanently strand that day's actual
        # close, since fill_etf_actual's own actual_open IS NULL guard makes re-filling
        # an already-filled day a no-op.
        for idx_ts in etf_df.index:
            row_date = idx_ts.date()
            if row_date > today:
                continue
            open_val = etf_df.loc[idx_ts, "Open"]
            if open_val and float(open_val) > 0:
                fill_etf_actual(config_id, row_date.isoformat(), float(open_val), "next_open")

            if row_date == today and exchange_open_now:
                continue  # today's bar is still forming — its Close isn't final yet
            if "Close" in etf_df.columns:
                close_val = float(etf_df.loc[idx_ts, "Close"] or 0)
                if close_val > 0:
                    fill_etf_actual(config_id, row_date.isoformat(), close_val, "us_open_impact")
    except Exception as exc:
        logger.warning("fill_actuals_for_config %s failed: %s", config_id, exc)


def run_all_active_predictions() -> None:
    for cfg in get_etf_predictor_configs():
        if cfg.get("enabled"):
            try:
                run_prediction(cfg["id"])
            except Exception as exc:
                logger.error("run_all_active_predictions: config %s failed: %s", cfg["id"], exc)


def fill_all_actuals() -> None:
    for cfg in get_etf_predictor_configs():
        if cfg.get("enabled"):
            try:
                fill_actuals_for_config(cfg["id"])
            except Exception as exc:
                logger.error("fill_all_actuals: config %s failed: %s", cfg["id"], exc)
