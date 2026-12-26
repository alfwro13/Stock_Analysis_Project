# GUI name: "Market Regime (HMM)". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.
import json
import logging
from datetime import date, datetime, timezone
from typing import Dict, Any, List, Optional

import numpy as np
import pandas as pd
from sklearn.ensemble import IsolationForest

import time_engine
from db.database import get_connection, get_auction_summary
from helpers.cpu_helpers import compute_threads
from helpers.macro_indicator_helpers import latest_macro_values
from ml.model_compatibility_engine import dump_sklearn_artifact
from config import HISTORICAL_DIR
from markets.gilt_engine import GiltDataService
from news.sentiment_engine import get_latest_fear_greed
from utils import write_parquet_atomic
from data_sources import lsedata, provenance, yields
from data_sources.types import Dataset, Fetched
from data_sources.yahoo_engine import yahoo_engine
from constants import (
    REGIME_INPUT_MAX_AGE_TRADING_DAYS,
    PRICE_HMM_N_ITER, PRICE_HMM_N_STATES, REGIME_EXTREME_VOL, REGIME_RAISED_VOL,
    HMM_CACHE_MAX_ABS_LOG_RETURN, HMM_CACHE_MAX_GAP_DAYS, HMM_CACHE_MIN_ROWS, HMM_MIN_STATE_FRACTION,
    IF_STRESS_N_ESTIMATORS, IF_STRESS_CONTAMINATION, IF_STRESS_MIN_ROWS,
    IF_STRESS_VOL_WINDOW, IF_STRESS_ALERT_THRESHOLD, IF_STRESS_ALERT_DAYS,
)

logger = logging.getLogger(__name__)

REGIME_NEUTRAL = "Neutral"
REGIME_CREDIT_STRESS = "Credit Stress"
CREDIT_STRESS_ENTER = 6.0
CREDIT_STRESS_EXIT = 5.0
REGIME_INPUTS = ("us_yield_curve", "us_cpi_inflation", "us_high_yield_spread", "us_real_yield_10y")
REGIME_NO_DATA = "Not enough data"

_HMM_CACHE_PATH = HISTORICAL_DIR / "SPY_hmm.parquet"
_HMM_LABEL_MAP = {0: "Bull", 1: "Chop", 2: "High Volatility"}
_HMM_EWMA_LAMBDA = 0.94

_IF_MODEL_PATH = HISTORICAL_DIR / "market_stress_if.joblib"
_IF_TICKERS = ["^VIX", "HYG", "^TNX", "SPY"]
_IF_FEATURE_COLS = ["vix_level", "vix_ma_ratio", "hyg_return", "tnx_change", "spy_vol_zscore", "spy_return"]


def _hmm_close_problem(df_spy: pd.DataFrame) -> Optional[str]:
    close = df_spy["Close"]
    if len(close) < HMM_CACHE_MIN_ROWS:
        return f"{len(close)} bars, fewer than {HMM_CACHE_MIN_ROWS}"
    if not (np.isfinite(close) & (close > 0)).all():
        return "a non-positive or non-finite Close"
    if not (close.index.is_monotonic_increasing and close.index.is_unique):
        return "dates out of order or repeated"
    gap = int(close.index.to_series().diff().dt.days.max())
    if gap > HMM_CACHE_MAX_GAP_DAYS:
        return f"a {gap}-day gap between bars"
    move = float(np.log(close / close.shift(1)).abs().max())
    if move > HMM_CACHE_MAX_ABS_LOG_RETURN:
        return f"a one-day log return of {move:.2f}"
    return None


def _load_hmm_close() -> Optional[pd.DataFrame]:
    df_cached = None
    if _HMM_CACHE_PATH.exists():
        try:
            df_cached = pd.read_parquet(_HMM_CACHE_PATH)[["Close"]]
        except Exception as e:
            logger.warning("HMM: cached SPY history unreadable (%s) — rebuilding from a full 5y fetch.", e)
    if df_cached is not None:
        tail_dfs = yahoo_engine.get_price_history(["SPY"], period="1mo", interval="1d", repair=True)
        if tail_dfs and "SPY" in tail_dfs and not tail_dfs["SPY"].empty:
            df_spy = pd.concat([df_cached, tail_dfs["SPY"][["Close"]]])
            df_spy = df_spy[~df_spy.index.duplicated(keep="last")].sort_index()
        else:
            df_spy = df_cached
        df_spy = df_spy.dropna(subset=["Close"])
        problem = _hmm_close_problem(df_spy)
        if problem is None:
            logger.info("HMM: merged cache (%d rows) with 1-month tail", len(df_cached))
            return df_spy
        logger.warning("HMM: cached SPY history rejected (%s) — rebuilding from a full 5y fetch.", problem)

    full_dfs = yahoo_engine.get_price_history(["SPY"], period="5y", interval="1d", repair=True)
    if not full_dfs or "SPY" not in full_dfs or full_dfs["SPY"].empty:
        logger.error("HMM: 5y SPY bootstrap fetch failed.")
        return None
    df_spy = full_dfs["SPY"][["Close"]].dropna(subset=["Close"])
    problem = _hmm_close_problem(df_spy)
    if problem is not None:
        logger.error("HMM: 5y SPY fetch rejected (%s) — nothing stored.", problem)
        return None
    logger.info("HMM: bootstrapped 5y SPY cache (%d rows)", len(df_spy))
    return df_spy


def run_price_regime_hmm() -> dict:
    # 3-state GaussianHMM on SPY log-returns + EWMA vol; incremental Parquet cache; returns {state, label, probability, previous_state, previous_label, date}
    from hmmlearn import hmm as hmmlib
    from sklearn.preprocessing import StandardScaler

    try:
        df_spy = _load_hmm_close()
        if df_spy is None:
            return {}
        write_parquet_atomic(df_spy, _HMM_CACHE_PATH)
    except Exception as e:
        logger.error("HMM: Parquet cache update failed: %s", e)
        return {}

    log_returns = np.log(df_spy["Close"] / df_spy["Close"].shift(1))
    ewma_vol = (log_returns ** 2).ewm(
        alpha=(1 - _HMM_EWMA_LAMBDA), adjust=False
    ).mean().apply(lambda v: np.sqrt(v) * np.sqrt(252) * 100.0)

    features = pd.DataFrame({"returns": log_returns, "vol": ewma_vol}).dropna()

    scaler = StandardScaler()
    X = scaler.fit_transform(features.values)

    model = hmmlib.GaussianHMM(
        n_components=PRICE_HMM_N_STATES,
        covariance_type="full",
        n_iter=PRICE_HMM_N_ITER,
        random_state=42,
    )
    model.fit(X)

    # Canonical ordering: sort states ascending by mean EWMA vol (feature col 1)
    state_order = np.argsort(model.means_[:, 1])
    remap = np.empty(len(state_order), dtype=int)
    remap[state_order] = np.arange(len(state_order))

    raw_states = model.predict(X)
    state_share = np.bincount(raw_states, minlength=PRICE_HMM_N_STATES) / len(raw_states)
    if state_share.min() < HMM_MIN_STATE_FRACTION:
        logger.error(
            "HMM: degenerate fit, state shares %s fall below the %.0f%% minimum — nothing stored.",
            np.round(state_share, 3).tolist(), HMM_MIN_STATE_FRACTION * 100,
        )
        return {}
    canonical_states = remap[raw_states]
    posterior_probs = model.predict_proba(X)  # shape (n_obs, n_components)
    # % per day, per raw state: the High Volatility veto needs the fitted state's mean return, since the top-vol state is not always a falling market
    state_mean_returns = scaler.inverse_transform(model.means_)[:, 0] * 100.0

    today_raw = int(raw_states[-1])
    today_canonical = int(remap[today_raw])
    today_prob = float(posterior_probs[-1, today_raw])
    today_label = _HMM_LABEL_MAP[today_canonical]
    today_mean_return = round(float(state_mean_returns[today_raw]), 4)
    today_date = features.index[-1].strftime("%Y-%m-%d")

    conn = None
    prev_state, prev_label = None, None
    try:
        conn = get_connection()
        cursor = conn.cursor()

        cursor.execute(
            "SELECT price_hmm_state, price_hmm_label FROM market_regimes "
            "WHERE date < ? AND price_hmm_state IS NOT NULL ORDER BY date DESC LIMIT 1",
            (today_date,)
        )
        prev_row = cursor.fetchone()
        if prev_row:
            prev_state = prev_row["price_hmm_state"]
            prev_label = prev_row["price_hmm_label"]

        cursor.execute(
            """INSERT INTO market_regimes (date, price_hmm_state, price_hmm_label, price_hmm_prob, price_hmm_mean_return)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(date) DO UPDATE SET
                   price_hmm_state = excluded.price_hmm_state,
                   price_hmm_label = excluded.price_hmm_label,
                   price_hmm_prob  = excluded.price_hmm_prob,
                   price_hmm_mean_return = excluded.price_hmm_mean_return""",
            (today_date, today_canonical, today_label, round(today_prob, 4), today_mean_return)
        )

        # Backfill full Viterbi path (INSERT OR IGNORE to avoid clobbering historical runs)
        history_rows = [
            (
                features.index[i].strftime("%Y-%m-%d"),
                int(canonical_states[i]),
                _HMM_LABEL_MAP[int(canonical_states[i])],
                round(float(posterior_probs[i, int(raw_states[i])]), 4),
                round(float(state_mean_returns[int(raw_states[i])]), 4),
            )
            for i in range(len(features))
        ]
        cursor.executemany(
            "INSERT OR IGNORE INTO price_hmm_states (date, state, label, probability, mean_return) VALUES (?, ?, ?, ?, ?)",
            history_rows,
        )
        # Always update today's row (state can shift as new data arrives)
        cursor.execute(
            """INSERT INTO price_hmm_states (date, state, label, probability, mean_return) VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(date) DO UPDATE SET
                   state = excluded.state,
                   label = excluded.label,
                   probability = excluded.probability,
                   mean_return = excluded.mean_return""",
            (today_date, today_canonical, today_label, round(today_prob, 4), today_mean_return)
        )

        conn.commit()
        logger.info(
            "HMM regime: %s (state %d, conf %.0f%%) | prev: %s | %s",
            today_label, today_canonical, today_prob * 100, prev_label or "—", today_date,
        )
    except Exception as e:
        if conn:
            conn.rollback()
        logger.error("HMM: DB write failed: %s", e)
        return {}
    finally:
        if conn:
            conn.close()

    return {
        "state": today_canonical,
        "label": today_label,
        "probability": today_prob,
        "mean_return": today_mean_return,
        "previous_state": prev_state,
        "previous_label": prev_label,
        "date": today_date,
    }


def _build_if_features(df: pd.DataFrame) -> pd.DataFrame:
    # Input: vix_close, hyg_close, tnx_close, spy_close, spy_volume; output: _IF_FEATURE_COLS (NaN rows dropped by caller)
    out = pd.DataFrame(index=df.index)
    vix_ma = df["vix_close"].rolling(IF_STRESS_VOL_WINDOW).mean()
    out["vix_level"]     = df["vix_close"]
    out["vix_ma_ratio"]  = df["vix_close"] / vix_ma.replace(0, np.nan)
    out["hyg_return"]    = df["hyg_close"].pct_change() * 100.0
    out["tnx_change"]    = df["tnx_close"].diff()
    spy_vol_mean = df["spy_volume"].rolling(IF_STRESS_VOL_WINDOW).mean()
    spy_vol_std  = df["spy_volume"].rolling(IF_STRESS_VOL_WINDOW).std()
    out["spy_vol_zscore"] = (df["spy_volume"] - spy_vol_mean) / spy_vol_std.replace(0, np.nan)
    out["spy_return"]    = df["spy_close"].pct_change() * 100.0
    return out[_IF_FEATURE_COLS]


def run_market_stress_if() -> dict:
    # IsolationForest on the 2y canonical daily history of ^VIX/HYG/^TNX/SPY; returns {score [0–1], features, alert, date} or {} on failure
    from daily_history_writer import fetch_daily_history
    from data_engine import daily_history_is_stale, load_or_fetch_daily_history

    frames = {}
    for ticker in _IF_TICKERS:
        # SPY and HYG are outside the nightly fetch set (the universe step writes SPY only after this run), so a stale file is refetched here.
        if daily_history_is_stale(ticker):
            try:
                fetch_daily_history(ticker, force_refresh=True)
            except Exception as e:
                logger.warning("Market stress IF: %s daily history refresh failed, using the stored bars: %s", ticker, e)
        df = load_or_fetch_daily_history(ticker, read_only=True)
        if df is None or "Close" not in df.columns:
            logger.error("Market stress IF: no daily history for %s.", ticker)
            return {}
        frames[ticker] = df
    if "Volume" not in frames["SPY"].columns:
        logger.error("Market stress IF: SPY daily history has no Volume column.")
        return {}

    # Sessions where every input has a bar: Yahoo sends ^VIX bars on US holidays, and one row with a gap would blank the next session's returns.
    df_raw = pd.DataFrame({
        "vix_close": frames["^VIX"]["Close"],
        "hyg_close": frames["HYG"]["Close"],
        "tnx_close": frames["^TNX"]["Close"],
        "spy_close": frames["SPY"]["Close"],
        "spy_volume": frames["SPY"]["Volume"],
    }).dropna().sort_index()

    feature_df = _build_if_features(df_raw).dropna()
    if len(feature_df) < IF_STRESS_MIN_ROWS:
        logger.warning(
            "Market stress IF: only %d clean rows after NaN-drop (need %d).",
            len(feature_df), IF_STRESS_MIN_ROWS,
        )
        return {}

    X = feature_df.values
    model = IsolationForest(
        n_estimators=IF_STRESS_N_ESTIMATORS,
        contamination=IF_STRESS_CONTAMINATION,
        random_state=42,
        n_jobs=compute_threads(),
    )
    model.fit(X)
    raw_scores = model.decision_function(X)
    score_min, score_max = float(raw_scores.min()), float(raw_scores.max())

    if score_max == score_min:
        logger.warning("Market stress IF: degenerate score range — skipping.")
        return {}

    # Normalise: raw decision_function higher = more normal → invert to [0,1] anomaly scale
    norm_scores = np.clip(1.0 - (raw_scores - score_min) / (score_max - score_min), 0.0, 1.0)
    today_score = float(norm_scores[-1])
    today_date  = feature_df.index[-1].strftime("%Y-%m-%d")
    today_features = {col: round(float(feature_df.iloc[-1][col]), 4) for col in _IF_FEATURE_COLS}

    dump_sklearn_artifact({"model": model, "score_min": score_min, "score_max": score_max,
                 "trained_at": datetime.now(timezone.utc).isoformat()}, _IF_MODEL_PATH)

    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            """INSERT INTO market_regimes (date, market_stress_score, market_stress_features)
               VALUES (?, ?, ?)
               ON CONFLICT(date) DO UPDATE SET
                   market_stress_score    = excluded.market_stress_score,
                   market_stress_features = excluded.market_stress_features""",
            (today_date, round(today_score, 4), json.dumps(today_features)),
        )
        cursor.executemany(
            "INSERT OR IGNORE INTO market_stress_states (date, score) VALUES (?, ?)",
            [(d.strftime("%Y-%m-%d"), round(float(v), 4)) for d, v in zip(feature_df.index, norm_scores)],
        )
        cursor.execute(
            """INSERT INTO market_stress_states (date, score) VALUES (?, ?)
               ON CONFLICT(date) DO UPDATE SET score = excluded.score""",
            (today_date, round(today_score, 4)),
        )

        cursor.execute(
            "SELECT market_stress_score FROM market_regimes "
            "WHERE market_stress_score IS NOT NULL ORDER BY date DESC LIMIT ?",
            (IF_STRESS_ALERT_DAYS,),
        )
        recent_scores = [r["market_stress_score"] for r in cursor.fetchall()]
        alert = (
            len(recent_scores) >= IF_STRESS_ALERT_DAYS
            and all(s >= IF_STRESS_ALERT_THRESHOLD for s in recent_scores)
        )
        conn.commit()
    except Exception as e:
        if conn:
            conn.rollback()
        logger.error("Market stress IF: DB write failed: %s", e)
        return {}
    finally:
        if conn:
            conn.close()

    logger.info(
        "Market stress IF: score=%.3f | alert=%s | %s",
        today_score, alert, today_date,
    )
    return {
        "score": today_score,
        "features": today_features,
        "alert": alert,
        "date": today_date,
    }


def calculate_market_regime() -> Optional[dict]:
    """Fetches 1y of SPY/VIX/FTSE, computes RiskMetrics EWMA vol, classifies regimes, and persists to market_regimes."""
    logger.info("Initiating daily Dual-Region Market Regime calculation...")

    try:
        ticker_dfs = yahoo_engine.get_price_history(["SPY", "^VIX", "^FTSE"], period="1y", interval="1d")

        if not ticker_dfs or not all(t in ticker_dfs for t in ["SPY", "^VIX", "^FTSE"]):
            logger.error("Critical market indices missing from Yahoo Finance response.")
            return

        spy_data = ticker_dfs["SPY"].dropna(subset=['Close'])
        vix_data = ticker_dfs["^VIX"].dropna(subset=['Close'])
        ftse_data = ticker_dfs["^FTSE"].dropna(subset=['Close'])

        if spy_data.empty or vix_data.empty or ftse_data.empty:
            logger.error("Incomplete data received for core regime tickers.")
            return

        # RiskMetrics EWMA (λ=0.94): minimizes lag vs simple rolling window
        LAMBDA = 0.94

        spy_log_returns = np.log(spy_data['Close'] / spy_data['Close'].shift(1)).dropna()
        spy_var_ewma = (spy_log_returns ** 2).ewm(alpha=(1 - LAMBDA), adjust=False).mean()
        spy_vol_ewma = np.sqrt(spy_var_ewma) * np.sqrt(252) * 100.0

        ftse_log_returns = np.log(ftse_data['Close'] / ftse_data['Close'].shift(1)).dropna()
        ftse_var_ewma = (ftse_log_returns ** 2).ewm(alpha=(1 - LAMBDA), adjust=False).mean()
        ftse_vol_ewma = np.sqrt(ftse_var_ewma) * np.sqrt(252) * 100.0

        latest_date = spy_data.index[-1].strftime('%Y-%m-%d')
        latest_vix = float(vix_data['Close'].iloc[-1])
        latest_spy_vol = float(spy_vol_ewma.iloc[-1])
        latest_ftse_vol = float(ftse_vol_ewma.iloc[-1])

        if pd.isna(latest_spy_vol) or pd.isna(latest_ftse_vol):
            logger.warning("Not enough data to calculate EWMA volatilities.")
            return

        # US: 100% EWMA Realized (VIX is fetched for display purposes only, not blended in)
        us_turbulence = latest_spy_vol
        # UK: 100% EWMA Realized (no robust UK implied vol feed available on Yahoo Finance)
        uk_turbulence = latest_ftse_vol

        us_regime_label = 'Extreme' if us_turbulence >= REGIME_EXTREME_VOL else \
                          'Raised' if us_turbulence >= REGIME_RAISED_VOL else 'Normal'

        uk_regime_label = 'Extreme' if uk_turbulence >= REGIME_EXTREME_VOL else \
                          'Raised' if uk_turbulence >= REGIME_RAISED_VOL else 'Normal'

        conn = None
        try:
            conn = get_connection()
            cursor = conn.cursor()
            cursor.execute('''
                INSERT INTO market_regimes
                (date, vix_close, spy_volatility, us_turbulence, us_regime_label,
                 ftse_volatility, uk_turbulence, uk_regime_label)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(date) DO UPDATE SET
                    vix_close = excluded.vix_close,
                    spy_volatility = excluded.spy_volatility,
                    us_turbulence = excluded.us_turbulence,
                    us_regime_label = excluded.us_regime_label,
                    ftse_volatility = excluded.ftse_volatility,
                    uk_turbulence = excluded.uk_turbulence,
                    uk_regime_label = excluded.uk_regime_label
            ''', (
                latest_date,
                round(latest_vix, 2),
                round(latest_spy_vol, 2),
                round(us_turbulence, 2),
                us_regime_label,
                round(latest_ftse_vol, 2),
                round(uk_turbulence, 2),
                uk_regime_label
            ))
            conn.commit()
            logger.info("Regimes recorded | Date: %s | US: %s (%.2f) | UK: %s (%.2f)",
                        latest_date, us_regime_label, us_turbulence, uk_regime_label, uk_turbulence)
        except Exception as e:
            if conn:
                conn.rollback()
            logger.error("Database insertion failed during regime calculation: %s", e)
            raise
        finally:
            if conn:
                conn.close()

    except Exception as e:
        logger.error("Fatal error calculating market regime: %s", e)

    hmm_result = run_price_regime_hmm()
    stress_result = run_market_stress_if()
    return {"hmm": hmm_result, "market_stress": stress_result}

def _any(*conditions: Optional[bool]) -> Optional[bool]:
    return True if True in conditions else None if None in conditions else False


def _all(*conditions: Optional[bool]) -> Optional[bool]:
    return False if False in conditions else None if None in conditions else True


def _above(value: Optional[float], limit: float) -> Optional[bool]:
    return None if value is None else value > limit


def credit_stress(spreads: List[float]) -> Optional[bool]:
    """High-yield spreads in percent, newest first: stress starts above CREDIT_STRESS_ENTER and ends below CREDIT_STRESS_EXIT, so a spread near one line does not flip the label daily."""
    if not spreads:
        return None
    for spread in spreads:
        if spread > CREDIT_STRESS_ENTER:
            return True
        if spread < CREDIT_STRESS_EXIT:
            return False
    return False


def classify_regime(
    us_yield_curve: Optional[float],
    us_cpi: Optional[float],
    us_hy_spread: Optional[float],
    us_real_yield: Optional[float],
    in_credit_stress: Optional[bool],
) -> str:
    """Macro Regime label from fixed warning rules, first match wins. None is a missing input: REGIME_NO_DATA only where it could change the result. REGIME_NEUTRAL means that no rule applies, not that conditions are good."""
    real_yield_negative = None if us_real_yield is None else us_real_yield < 0
    curve_flat_or_inverted = None if us_yield_curve is None else us_yield_curve <= 0.20
    rules = (
        ("Stagflation", _all(_above(us_cpi, 4.0), _any(_above(us_hy_spread, 5.0), real_yield_negative))),
        (REGIME_CREDIT_STRESS, in_credit_stress),
        ("Late Cycle", _all(curve_flat_or_inverted, _above(us_cpi, 3.0))),
    )
    for label, applies in rules:
        if applies is None:
            return REGIME_NO_DATA
        if applies:
            return label
    return REGIME_NEUTRAL


def _regime_label(cursor, as_of: str) -> str:
    inputs = latest_macro_values(cursor, REGIME_INPUTS, as_of)
    spread = inputs["us_high_yield_spread"]
    stress = None
    if spread is not None:
        stress = credit_stress([row[0] for row in cursor.execute(
            "SELECT us_high_yield_spread FROM macro_indicators WHERE us_high_yield_spread IS NOT NULL AND date <= ? ORDER BY date DESC", (as_of,)
        )])
    return classify_regime(inputs["us_yield_curve"], inputs["us_cpi_inflation"], spread, inputs["us_real_yield_10y"], stress)


def recompute_macro_regime_labels(cursor) -> int:
    """Relabel every labelled macro_regimes row from the indicators known on its date; the caller commits."""
    dates = [row[0] for row in cursor.execute("SELECT date FROM macro_regimes WHERE regime_label IS NOT NULL").fetchall()]
    for date in dates:
        cursor.execute("UPDATE macro_regimes SET regime_label = ? WHERE date = ?", (_regime_label(cursor, date), date))
    return len(dates)


def classify_macro_regime() -> None:
    """Reads latest macro signals, computes regime label + inversion streak, writes to macro_regimes."""
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()

        date_row = cursor.execute("SELECT date FROM macro_regimes ORDER BY date DESC LIMIT 1").fetchone()
        if not date_row:
            logger.warning("classify_macro_regime: no macro_regimes row to update.")
            return

        # most recent inversion streak; unknown (NULL) while the curve has no recent value
        currently_inverted = days_inverted = None
        if latest_macro_values(cursor, ("us_yield_curve",), date_row['date'])["us_yield_curve"] is not None:
            cursor.execute(
                "SELECT us_yield_curve FROM macro_indicators "
                "WHERE us_yield_curve IS NOT NULL ORDER BY date DESC LIMIT 365"
            )
            days_inverted = 0
            for r in cursor.fetchall():
                if r['us_yield_curve'] >= 0:
                    break
                days_inverted += 1
            currently_inverted = int(days_inverted > 0)
        regime_label = _regime_label(cursor, date_row['date'])

        cursor.execute(
            "UPDATE macro_regimes SET yield_curve_inverted=?, days_inverted=?, regime_label=? WHERE date=?",
            (currently_inverted, days_inverted, regime_label, date_row['date'])
        )
        conn.commit()
        logger.info(
            "Macro regime: %s | Inverted: %s | Days inverted: %s",
            regime_label, currently_inverted, days_inverted,
        )
    except Exception as e:
        if conn:
            conn.rollback()
        logger.error("classify_macro_regime failed: %s", e)
    finally:
        if conn:
            conn.close()


def _is_current_input(day: str) -> bool:
    return time_engine.trading_days_since(date.fromisoformat(day), time_engine.now_local().date()) <= REGIME_INPUT_MAX_AGE_TRADING_DAYS


def crash_veto_inputs() -> Dict[str, Any]:
    """The HMM regime with its fitted average daily return, and the market stress score, each from the newest market_regimes row that holds it: every job writes only its own part of a day's row. A part older than REGIME_INPUT_MAX_AGE_TRADING_DAYS is None; so is every part when the read fails."""
    parts = {"price_hmm_state": ("price_hmm_label", "price_hmm_mean_return"), "market_stress_score": ("market_stress_score",)}
    unknown: Dict[str, Any] = {column: None for columns in parts.values() for column in columns}
    inputs = dict(unknown)
    conn = None
    try:
        conn = get_connection()
        for stored, columns in parts.items():
            row = conn.execute(
                f"SELECT date, {', '.join(columns)} FROM market_regimes WHERE {stored} IS NOT NULL ORDER BY date DESC LIMIT 1"
            ).fetchone()
            if row and _is_current_input(row["date"]):
                inputs.update({column: row[column] for column in columns})
        return inputs
    except Exception as e:
        logger.error("Failed to read the Crash Veto inputs: %s", e)
        return unknown
    finally:
        if conn:
            conn.close()


def current_hmm_regime() -> Dict[str, Any]:
    """Latest HMM regime row that has a state (the newest market_regimes row may hold only a stress score) plus the most recent label change from price_hmm_states, since market_regimes holds only the nights each job ran."""
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT date, price_hmm_state, price_hmm_label, price_hmm_prob, "
            "us_regime_label, uk_regime_label "
            "FROM market_regimes WHERE price_hmm_state IS NOT NULL ORDER BY date DESC LIMIT 1"
        )
        row = cursor.fetchone()
        if not row:
            return {"current": None, "last_change": None}

        current = {
            "state": row["price_hmm_state"],
            "label": row["price_hmm_label"],
            "probability": row["price_hmm_prob"],
            "as_of": row["date"],
            # us/uk_regime_label are the Market Volatility levels, Normal/Raised/Extreme
            # labels (calculate_market_regime()) — a different taxonomy than the HMM's
            # Bull/Chop/High Volatility above, though both live on this same row/date.
            "us_regime_label": row["us_regime_label"],
            "uk_regime_label": row["uk_regime_label"],
        }

        cursor.execute(
            "SELECT date, label FROM price_hmm_states WHERE date <= ? AND label != ? ORDER BY date DESC LIMIT 1",
            (current["as_of"], current["label"]),
        )
        prev = cursor.fetchone()
        last_change = None
        if prev:
            cursor.execute(
                "SELECT MIN(date) AS date FROM price_hmm_states WHERE date > ? AND date <= ?",
                (prev["date"], current["as_of"]),
            )
            last_change = {
                "date": cursor.fetchone()["date"],
                "from_label": prev["label"],
                "to_label": current["label"],
            }

        return {"current": current, "last_change": last_change}
    finally:
        if conn:
            conn.close()


def latest_volatility_levels() -> Dict[str, Optional[Dict[str, Any]]]:
    """Newest Market Volatility level (Normal/Raised/Extreme) per market with its yearly rate in percent and its own date: an on-demand Price HMM run can add a newer market_regimes row without labels."""
    conn = None
    try:
        conn = get_connection()
        result: Dict[str, Optional[Dict[str, Any]]] = {}
        for market in ("us", "uk"):
            row = conn.execute(
                f"SELECT date AS as_of, {market}_regime_label AS label, {market}_turbulence AS yearly_rate "
                f"FROM market_regimes WHERE {market}_regime_label IS NOT NULL ORDER BY date DESC LIMIT 1"
            ).fetchone()
            result[market] = dict(row) if row else None
        return result
    finally:
        if conn:
            conn.close()


def market_stress_snapshot() -> Dict[str, Any]:
    """Latest Isolation Forest market stress score with its feature values, and up to 30 daily scores oldest first."""
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT date, market_stress_score, market_stress_features "
            "FROM market_regimes WHERE market_stress_score IS NOT NULL ORDER BY date DESC LIMIT 30"
        )
        rows = cursor.fetchall()
        if not rows:
            return {"current": None, "history": []}

        latest = rows[0]
        try:
            features = json.loads(latest["market_stress_features"] or "{}")
        except ValueError:
            features = {}

        current = {
            "score": round(float(latest["market_stress_score"]), 4),
            "features": features,
            "date": latest["date"],
            "is_current": _is_current_input(latest["date"]),
        }
        history = [
            {"date": r["date"], "score": round(float(r["market_stress_score"]), 4)}
            for r in reversed(rows)
        ]
        return {"current": current, "history": history}
    finally:
        if conn:
            conn.close()


def crash_veto_stress_threshold() -> float:
    """Stress score at or above which the Meta Score vetoes every signal (Settings, default 0.75)."""
    from config import load_config
    return load_config().get("META_SCORING", {}).get("CRASH_VETO", {}).get("MARKET_STRESS_THRESHOLD", 0.75)


def crash_veto_mean_return_floor() -> float:
    """Fitted High Volatility mean daily return (%) below which the Meta Score vetoes every signal (Settings, default 0.0)."""
    from config import load_config
    return load_config().get("META_SCORING", {}).get("CRASH_VETO", {}).get("HMM_MEAN_RETURN_FLOOR", 0.0)


def macro_conditions_snapshot() -> Dict[str, Any]:
    """Latest sovereign-yield threat levels (raw GREEN/YELLOW/RED), Treasury auction health and Fear & Greed."""
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT date, us_threat_level, uk_threat_level, us_yield_velocity, uk_yield_velocity, "
            "tyx_close, tnx_close, uk_gilt_close, dxy_close, gbpusd_close "
            "FROM macro_regimes ORDER BY date DESC LIMIT 1"
        )
        row = cursor.fetchone()
    finally:
        if conn:
            conn.close()

    auction_rows = get_auction_summary()
    if not auction_rows:
        # Distinct from "auctions happened and were all fine" — no data to judge at all.
        auction_healthy = None
    else:
        auction_healthy = not any(r["alert_fired"] for r in auction_rows)

    return {
        "as_of": row["date"] if row else None,
        "us_threat_level": row["us_threat_level"] if row else None,
        "uk_threat_level": row["uk_threat_level"] if row else None,
        "us_yield_velocity": row["us_yield_velocity"] if row else None,
        "uk_yield_velocity": row["uk_yield_velocity"] if row else None,
        "tyx_close": row["tyx_close"] if row else None,
        "tnx_close": row["tnx_close"] if row else None,
        "uk_gilt_close": row["uk_gilt_close"] if row else None,
        "dxy_close": row["dxy_close"] if row else None,
        "gbpusd_close": row["gbpusd_close"] if row else None,
        "treasury_auction": {"healthy": auction_healthy, "recent": auction_rows},
        "fear_greed": get_latest_fear_greed(),
    }


def _closed_bars(df: Optional[pd.DataFrame]) -> pd.DataFrame:
    """Bars with a Close: Yahoo can append a weekend-dated bar whose Close is NaN, which would otherwise become the 'latest' reading."""
    if df is None or df.empty:
        return pd.DataFrame()
    return df.dropna(subset=["Close"])


def _last_close(df: pd.DataFrame) -> Optional[float]:
    return float(df['Close'].iloc[-1]) if not df.empty else None


def _round_or_none(value: Optional[float], digits: int) -> Optional[float]:
    return None if value is None else round(value, digits)


def _lsedata_us10y() -> pd.DataFrame:
    """LSE Data's last 10 days of US 10Y closes as a ^TNX frame, asked for only when Yahoo has none."""
    yields.collect(yields.US10Y)
    closes = yields.recent_closes(yields.US10Y)
    if closes.empty:
        return pd.DataFrame()
    return closes[closes.index > closes.index[-1] - pd.Timedelta(days=10)].to_frame("Close")


def _gilt_readings(latest_date: str) -> tuple[Optional[float], Optional[float], str]:
    """(10Y gilt yield, the one stored in macro_regimes 4-10 days earlier, the first one's source for data_provenance): the live FT yield, else LSE Data's newest close, which tracks the FT within a few basis points (the Bank of England series does not, so it is never used); None for a reading that is unavailable."""
    source = provenance.YAHOO
    curr_gilt = GiltDataService().fetch_live_ft_yield()
    if curr_gilt is None:
        yields.collect(yields.UK10Y)
        stored = yields.latest(yields.UK10Y)
        if stored is None:
            logger.warning("Live FT gilt yield unavailable. UK yield threat not computed.")
            return None, None, source
        logger.warning("Live FT gilt yield unavailable. Using the LSE Data close.")
        curr_gilt, source = stored.value, stored.source
    conn = None
    try:
        conn = get_connection()
        # the 10-day bound matches the ^TNX window, so a long FT outage cannot stretch the velocity over weeks
        row = conn.execute(
            "SELECT uk_gilt_close FROM macro_regimes WHERE uk_gilt_close IS NOT NULL "
            "AND date <= date(?, '-4 days') AND date >= date(?, '-10 days') ORDER BY date DESC LIMIT 1",
            (latest_date, latest_date),
        ).fetchone()
    finally:
        if conn:
            conn.close()
    return curr_gilt, None if row is None else float(row["uk_gilt_close"]), source


def calculate_systemic_macro_threat() -> None:
    try:
        # pull 10 days to survive weekends and holidays
        _macro_dfs = yahoo_engine.get_price_history(
            ["^TYX", "^TNX", "DX-Y.NYB", "GBPUSD=X"], period="10d", interval="1d"
        )
        tyx, tnx, dxy, gbpusd = (_closed_bars(_macro_dfs.get(t)) for t in ("^TYX", "^TNX", "DX-Y.NYB", "GBPUSD=X"))

        tnx_source = provenance.YAHOO
        if len(tnx) < 4:
            tnx, tnx_source = _lsedata_us10y(), lsedata.SOURCE
        if len(tnx) < 4:
            logger.warning("Insufficient ^TNX data for macro threat evaluation.")
            return

        curr_tnx = float(tnx['Close'].iloc[-1])
        # iloc[-4] is fragile across holidays; use date lookback instead
        target_past = tnx.index[-1] - pd.Timedelta(days=4)
        tnx_past_rows = tnx[tnx.index <= target_past]
        past_tnx = float(tnx_past_rows['Close'].iloc[-1]) if not tnx_past_rows.empty else None

        curr_tyx = _last_close(tyx)
        curr_dxy = _last_close(dxy)
        curr_gbpusd = _last_close(gbpusd)
        latest_date = tnx.index[-1].strftime('%Y-%m-%d')
        curr_gilt, past_gilt, gilt_source = _gilt_readings(latest_date)

        unavailable = [name for name, value in (("^TYX", curr_tyx), ("DX-Y.NYB", curr_dxy), ("GBPUSD=X", curr_gbpusd)) if value is None]
        if unavailable:
            logger.warning("Macro threat: no data for %s; storing NULL.", ", ".join(unavailable))

        # calibrated to post-2022 rate environment: 30bps/3-day or 4.75% = RED, 15bps or 4.25% = YELLOW
        if past_tnx is None:
            logger.warning("Macro threat: ^TNX has no value 4+ days back. US yield threat not computed.")
            us_velocity_bps = us_threat_level = None
        else:
            us_velocity_bps = (curr_tnx - past_tnx) * 100.0
            if us_velocity_bps >= 30.0 or curr_tnx >= 4.75:
                us_threat_level = "RED"
            elif us_velocity_bps >= 15.0 or curr_tnx >= 4.25:
                us_threat_level = "YELLOW"
            else:
                us_threat_level = "GREEN"

        # calibrated to higher UK gilt premiums: 30bps/3-day or 5.0% = RED, 15bps or 4.5% = YELLOW
        if curr_gilt is None:
            gilt_velocity_bps = uk_threat_level = None
        elif past_gilt is None:
            logger.warning("Macro threat: no FT gilt reading 4+ days back. UK yield threat not computed.")
            gilt_velocity_bps = uk_threat_level = None
        else:
            gilt_velocity_bps = (curr_gilt - past_gilt) * 100.0
            if gilt_velocity_bps >= 30.0 or curr_gilt >= 5.0:
                uk_threat_level = "RED"
            elif gilt_velocity_bps >= 15.0 or curr_gilt >= 4.5:
                uk_threat_level = "YELLOW"
            else:
                uk_threat_level = "GREEN"

        conn = None
        try:
            conn = get_connection()
            cursor = conn.cursor()
            # COALESCE: a rerun whose fetch failed must not erase the good value an earlier run stored for the same date
            cursor.execute('''
                INSERT INTO macro_regimes
                (date, tyx_close, tnx_close, dxy_close, uk_gilt_close, gbpusd_close,
                 us_yield_velocity, us_threat_level, uk_yield_velocity, uk_threat_level)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(date) DO UPDATE SET
                    tyx_close = COALESCE(excluded.tyx_close, tyx_close),
                    tnx_close = excluded.tnx_close,
                    dxy_close = COALESCE(excluded.dxy_close, dxy_close),
                    uk_gilt_close = COALESCE(excluded.uk_gilt_close, uk_gilt_close),
                    gbpusd_close = COALESCE(excluded.gbpusd_close, gbpusd_close),
                    us_yield_velocity = COALESCE(excluded.us_yield_velocity, us_yield_velocity),
                    us_threat_level = COALESCE(excluded.us_threat_level, us_threat_level),
                    uk_yield_velocity = COALESCE(excluded.uk_yield_velocity, uk_yield_velocity),
                    uk_threat_level = COALESCE(excluded.uk_threat_level, uk_threat_level)
            ''', (
                latest_date,
                _round_or_none(curr_tyx, 3),
                round(curr_tnx, 3),
                _round_or_none(curr_dxy, 3),
                _round_or_none(curr_gilt, 3),
                _round_or_none(curr_gbpusd, 4),
                _round_or_none(us_velocity_bps, 2),
                us_threat_level,
                _round_or_none(gilt_velocity_bps, 2),
                uk_threat_level
            ))
            now = datetime.now(timezone.utc).timestamp()
            sources = {"tnx_close": Fetched(value=curr_tnx, source=tnx_source, fetched_at=now)}
            if curr_gilt is not None:
                sources["uk_gilt_close"] = Fetched(value=curr_gilt, source=gilt_source, fetched_at=now)
            provenance.record(conn, Dataset.MACRO_REGIME, latest_date, sources)
            conn.commit()
            us_summary = "n/a" if us_velocity_bps is None else "%s (Vel: %+.2f bps, Lvl: %.2f%%)" % (us_threat_level, us_velocity_bps, curr_tnx)
            uk_summary = "n/a" if gilt_velocity_bps is None else "%s (Vel: %+.2f bps, Lvl: %.2f%%)" % (uk_threat_level, gilt_velocity_bps, curr_gilt)
            logger.info("Macro Risk Evaluated | US: %s | UK: %s", us_summary, uk_summary)
        except Exception as e:
            if conn:
                conn.rollback()
            logger.error("Database insertion failed during macro threat calculation: %s", e)
            raise
        finally:
            if conn:
                conn.close()

        classify_macro_regime()

    except Exception as e:
        logger.error("Fatal crash inside systemic threat calculator: %s", e)
