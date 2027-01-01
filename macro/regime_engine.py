# GUI name: "Market Regime (HMM)". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.
import logging
from datetime import date, datetime, timezone
from typing import Dict, Any, List, Optional

import numpy as np
import pandas as pd

import time_engine
from db.database import get_connection, get_auction_summary
from helpers.macro_indicator_helpers import latest_macro_values
from config import HISTORICAL_DIR
from macro.vix_percentile import update_vix_percentile
from markets.gilt_engine import GiltDataService
from news.sentiment_engine import get_latest_fear_greed
from utils import write_parquet_atomic
from data_sources import bar_fills, lsedata, provenance, yields
from data_sources.types import Dataset, Fetched
from data_sources.yahoo_engine import yahoo_engine
from constants import (
    REGIME_INPUT_MAX_AGE_TRADING_DAYS,
    PRICE_HMM_N_ITER, PRICE_HMM_N_STATES, REGIME_EXTREME_VOL, REGIME_RAISED_VOL,
    HMM_CACHE_MAX_ABS_LOG_RETURN, HMM_CACHE_MAX_GAP_DAYS, HMM_CACHE_MIN_ROWS, HMM_MIN_STATE_FRACTION,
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
    # 3-state GaussianHMM on SPY log-returns + EWMA vol; incremental Parquet cache of Yahoo's closes; returns {state, label, probability, previous_state, previous_label, date, price_source}
    try:
        df_spy = _load_hmm_close()
        if df_spy is None:
            return {}
        write_parquet_atomic(df_spy, _HMM_CACHE_PATH)
    except Exception as e:
        logger.error("HMM: Parquet cache update failed: %s", e)
        return {}

    # After the write: a filled close is for the current regime only and never enters the five-year file.
    return _fit_and_store_hmm(bar_fills.with_filled_benchmark(df_spy["Close"]).to_frame())


def _fit_and_store_hmm(df_spy: pd.DataFrame) -> dict:
    """Fits the HMM on the closes and stores the state of their last day; earlier days keep the state stored at the time."""
    from hmmlearn import hmm as hmmlib
    from sklearn.preprocessing import StandardScaler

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
        "price_source": bar_fills.benchmark_source(today_date),
    }


def update_us_regimes_on_fill() -> dict:
    """US Market Volatility and the HMM on a SPY history that ends in filled closes; returns the HMM result. The VIX of the day is unknown then."""
    closes = bar_fills.with_filled_benchmark(pd.Series(dtype=float))
    _store_us_days(closes, [closes.index[-1]] if len(closes) else [], pd.Series(dtype=float))
    return run_price_regime_hmm()


def recompute_us_regimes(since: str, through: str) -> int:
    """After an outage: both US regimes of every session from `since` on, from Yahoo's closes alone, each as its own evening would have seen it; returns the number of days. Raises when Yahoo gives no history that reaches `through`: a failed fetch falls back to a stored file that may end before the outage."""
    frames = yahoo_engine.get_price_history(["SPY", "^VIX"], period="1y", interval="1d") or {}
    if "SPY" not in frames or frames["SPY"].empty:
        raise RuntimeError("no SPY history to recompute the US regimes from")
    df_hmm = _load_hmm_close()
    if df_hmm is None:
        raise RuntimeError("no five-year SPY history to recompute the Market Regime (HMM) from")
    closes = frames["SPY"]["Close"].dropna()
    if min(closes.index[-1], df_hmm.index[-1]).strftime("%Y-%m-%d") < through:
        raise RuntimeError(f"the SPY history ends before {through}, so the US regimes wait")
    vix = frames["^VIX"]["Close"].dropna() if "^VIX" in frames else pd.Series(dtype=float)
    days = [at for at in closes.index if at.strftime("%Y-%m-%d") >= since]
    _store_us_days(closes, days, vix)
    for at in df_hmm.index[df_hmm.index.strftime("%Y-%m-%d") >= since]:
        if not _fit_and_store_hmm(df_hmm.loc[:at]):
            _forget_hmm_day(at.strftime("%Y-%m-%d"))
    _forget_days_without_a_close(since, through, closes)
    return len(days)


def _forget_days_without_a_close(since: str, through: str, closes: pd.Series) -> None:
    """A filled day Yahoo never supplied has nothing to be recomputed from; its US readings would stay the filled close's with no source named. The UK reading of the day stays."""
    own = set(closes.index.strftime("%Y-%m-%d"))
    conn = None
    try:
        conn = get_connection()
        stored = {row["date"] for row in conn.execute(
            "SELECT date FROM market_regimes WHERE date BETWEEN ? AND ? UNION SELECT date FROM price_hmm_states WHERE date BETWEEN ? AND ?", (since, through, since, through))}
        lacking = [(day,) for day in sorted(stored - own)]
        conn.executemany("UPDATE market_regimes SET vix_close = NULL, spy_volatility = NULL, us_turbulence = NULL, us_regime_label = NULL WHERE date = ?", lacking)
        conn.commit()
    finally:
        if conn:
            conn.close()
    for (day,) in lacking:
        _forget_hmm_day(day)


def _store_us_days(closes: pd.Series, days: list, vix: pd.Series) -> None:
    conn = None
    try:
        conn = get_connection()
        for at in days:
            volatility = _ewma_volatility(closes.loc[:at])
            if volatility is not None:
                _store_us_regime(conn.cursor(), at.strftime("%Y-%m-%d"), volatility, vix)
        conn.commit()
    finally:
        if conn:
            conn.close()


def _forget_hmm_day(day: str) -> None:
    """A day whose model does not fit has no state, rather than the one a filled close gave it."""
    conn = None
    try:
        conn = get_connection()
        conn.execute("DELETE FROM price_hmm_states WHERE date = ?", (day,))
        conn.execute("UPDATE market_regimes SET price_hmm_state = NULL, price_hmm_label = NULL, price_hmm_prob = NULL, price_hmm_mean_return = NULL WHERE date = ?", (day,))
        conn.commit()
    finally:
        if conn:
            conn.close()


def _ewma_volatility(closes: pd.Series) -> Optional[float]:
    """Newest RiskMetrics EWMA volatility (λ=0.94: minimizes lag vs a simple rolling window), annualized, in percent; None below two closes."""
    log_returns = np.log(closes / closes.shift(1)).dropna()
    volatility = np.sqrt((log_returns ** 2).ewm(alpha=1 - 0.94, adjust=False).mean()) * np.sqrt(252) * 100.0
    return None if volatility.empty or pd.isna(volatility.iloc[-1]) else float(volatility.iloc[-1])


def _volatility_regime(volatility: float) -> str:
    return 'Extreme' if volatility >= REGIME_EXTREME_VOL else 'Raised' if volatility >= REGIME_RAISED_VOL else 'Normal'


def _store_us_regime(cursor, day: str, volatility: float, vix: pd.Series) -> None:
    # The VIX is stored for display only, not blended in, and only when it is that day's.
    vix_close = next((round(float(close), 2) for at, close in vix.items() if at.strftime('%Y-%m-%d') == day), None)
    cursor.execute('''
        INSERT INTO market_regimes
        (date, vix_close, spy_volatility, us_turbulence, us_regime_label)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(date) DO UPDATE SET
            vix_close = COALESCE(excluded.vix_close, vix_close),
            spy_volatility = excluded.spy_volatility,
            us_turbulence = excluded.us_turbulence,
            us_regime_label = excluded.us_regime_label
    ''', (day, vix_close, round(volatility, 2), round(volatility, 2), _volatility_regime(volatility)))


def _store_uk_regime(cursor, day: str, volatility: float) -> None:
    # No robust UK implied volatility feed exists on Yahoo Finance.
    cursor.execute('''
        INSERT INTO market_regimes (date, ftse_volatility, uk_turbulence, uk_regime_label)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(date) DO UPDATE SET
            ftse_volatility = excluded.ftse_volatility,
            uk_turbulence = excluded.uk_turbulence,
            uk_regime_label = excluded.uk_regime_label
    ''', (day, round(volatility, 2), round(volatility, 2), _volatility_regime(volatility)))


def calculate_market_regime() -> Optional[dict]:
    """Fetches 1y of SPY/VIX/FTSE, computes the EWMA volatility and regime of each market and persists them to market_regimes. Each market needs only its own index."""
    logger.info("Initiating daily Dual-Region Market Regime calculation...")

    try:
        ticker_dfs = yahoo_engine.get_price_history(["SPY", "^VIX", "^FTSE"], period="1y", interval="1d") or {}
        spy, vix, ftse = (ticker_dfs[t]["Close"].dropna() if t in ticker_dfs and "Close" in ticker_dfs[t].columns else pd.Series(dtype=float) for t in ("SPY", "^VIX", "^FTSE"))
        spy = bar_fills.with_filled_benchmark(spy)
        conn = None
        try:
            conn = get_connection()
            cursor = conn.cursor()
            for market, index, closes in (("US", "SPY", spy), ("UK", "^FTSE", ftse)):
                volatility = _ewma_volatility(closes)
                if volatility is None:
                    logger.error("%s volatility regime not updated: Yahoo Finance gave no usable %s history.", market, index)
                    continue
                # A holiday in one country leaves the two markets on different last days, and each reading belongs to its own.
                day = closes.index[-1].strftime('%Y-%m-%d')
                if market == "US":
                    _store_us_regime(cursor, day, volatility, vix)
                else:
                    _store_uk_regime(cursor, day, volatility)
                logger.info("Regime recorded | %s %s: %s (%.2f)", market, day, _volatility_regime(volatility), volatility)
            conn.commit()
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
    vix_result = {}
    try:
        vix_result = update_vix_percentile()
    except Exception as e:
        logger.error("VIX Percentile failed: %s", e)
    return {"hmm": hmm_result, "vix": vix_result}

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


def is_current_input(day: str) -> bool:
    return time_engine.trading_days_since(date.fromisoformat(day), time_engine.now_local().date()) <= REGIME_INPUT_MAX_AGE_TRADING_DAYS


def regime_is_current() -> bool:
    """Whether the newest HMM regime has a label and is at most REGIME_INPUT_MAX_AGE_TRADING_DAYS old; False when the read fails."""
    conn = None
    try:
        conn = get_connection()
        row = conn.execute(
            "SELECT date, price_hmm_label FROM market_regimes WHERE price_hmm_state IS NOT NULL ORDER BY date DESC LIMIT 1"
        ).fetchone()
        return bool(row) and row["price_hmm_label"] is not None and is_current_input(row["date"])
    except Exception as e:
        logger.error("Failed to read the regime date: %s", e)
        return False
    finally:
        if conn:
            conn.close()


def current_hmm_regime() -> Dict[str, Any]:
    """Latest HMM regime row that has a state (the newest market_regimes row may hold only volatility levels) plus the most recent label change from price_hmm_states, since market_regimes holds only the nights each job ran."""
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT date, price_hmm_state, price_hmm_label, price_hmm_prob "
            "FROM market_regimes WHERE price_hmm_state IS NOT NULL ORDER BY date DESC LIMIT 1"
        )
        row = cursor.fetchone()
        if not row:
            return {"current": None, "last_change": None}

        volatility = latest_volatility_levels()
        current = {
            "state": row["price_hmm_state"],
            "label": row["price_hmm_label"],
            "probability": row["price_hmm_prob"],
            "as_of": row["date"],
            # us/uk_regime_label are the Market Volatility levels, Normal/Raised/Extreme
            # labels (calculate_market_regime()) — a different taxonomy than the HMM's
            # Bull/Chop/High Volatility above, and each is of its own market's last day.
            "us_regime_label": volatility["us"] and volatility["us"]["label"],
            "uk_regime_label": volatility["uk"] and volatility["uk"]["label"],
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
