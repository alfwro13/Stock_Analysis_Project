import logging
import math
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
from scipy.optimize import minimize

from accounts.accounts_engine import native_currencies
from config import load_config
from db.database import get_connection
from db.account_store import get_watchlist_tickers
from backtesting.fx_conversion_helpers import BaseCurrencyConverter, cached_fx_close
from utils import normalize_currency_bucket
from risk.xray_engine import (
    fetch_close_returns_from_parquet,
    get_scope_returns_matrix,
    resolve_scope_holdings,
)

logger = logging.getLogger(__name__)

TRADING_DAYS = 252
RIDGE = 1e-8
SOLVER_TOL = 1e-6
ZERO_VARIANCE = 1e-12
FRONTIER_POINTS = 25
MODE_UNCONSTRAINED = "unconstrained"
MODE_LONG_ONLY = "long_only"
MIN_OVERLAP_DAYS = 30
MIN_TICKERS_WARNING = "Need at least 2 tickers to optimize a portfolio."
NOT_ENOUGH_DATA_WARNING = (
    "Not enough overlapping cached return history for this candidate set yet — need at least "
    "30 overlapping trading days across the selected tickers."
)


def _ticker_names(tickers: List[str]) -> Dict[str, str]:
    if not tickers:
        return {}
    conn = None
    try:
        conn = get_connection()
        placeholders = ",".join("?" * len(tickers))
        rows = conn.execute(
            f"SELECT ticker, company_name FROM asset_profiles WHERE ticker IN ({placeholders})",
            tickers,
        ).fetchall()
        return {row["ticker"]: row["company_name"] for row in rows if row["company_name"]}
    except Exception as e:
        logger.error("Portfolio Optimizer asset_profiles name lookup failed: %s", e)
        return {}
    finally:
        if conn:
            conn.close()


def _history_days(tickers: List[str]) -> Dict[str, int]:
    """Cache-only so listing candidates never triggers a Yahoo fetch."""
    returns = fetch_close_returns_from_parquet(tickers, cache_only=True)
    counts = returns.notna().sum() if not returns.empty else pd.Series(dtype=int)
    return {t: int(counts.get(t, 0)) for t in tickers}


def list_candidates(account_id: str) -> Dict:
    """Held tickers (pre-checked) + full Watchlist ticker list (opt-in) for the checklist UI."""
    try:
        holdings, _ = resolve_scope_holdings(account_id)
    except RuntimeError as e:
        return {"status": "error", "message": str(e)}

    held = [h for h in holdings if h.get("weight", 0) > 0]
    held_symbols = {h["symbol"] for h in held}
    watchlist_symbols = [t for t in get_watchlist_tickers() if t not in held_symbols]
    names = _ticker_names(watchlist_symbols)

    candidates = [
        {
            "symbol": h["symbol"],
            "name": h.get("name") or h["symbol"],
            "current_weight": round(h["weight"], 4),
            "held": True,
        }
        for h in held
    ] + [
        {"symbol": t, "name": names.get(t, t), "current_weight": 0.0, "held": False}
        for t in watchlist_symbols
    ]
    days = _history_days([c["symbol"] for c in candidates])
    for c in candidates:
        c["history_days"] = days[c["symbol"]]
    return {"status": "success", "account_id": account_id, "candidates": candidates}


def _drop_short_history(returns: pd.DataFrame) -> Tuple[pd.DataFrame, List[Tuple[str, int]]]:
    """Removes the fewest tickers needed for the rest to share MIN_OVERLAP_DAYS, shortest history first."""
    removed: List[Tuple[str, int]] = []
    while returns.shape[1] >= 2 and len(returns.dropna(how="any")) < MIN_OVERLAP_DAYS:
        ticker, days = min(returns.notna().sum().items(), key=lambda kv: (kv[1], kv[0]))
        removed.append((ticker, int(days)))
        returns = returns.drop(columns=ticker)
    return returns, removed


def _cached_fx_close(pair: str) -> Optional[pd.Series]:
    return cached_fx_close(pair, cache_only=True)


def _returns_matrix_for_candidates(
    tickers: List[str],
) -> Tuple[Optional[pd.DataFrame], List[str], List[Tuple[str, int]]]:
    """Parquet fallback because the nightly X-ray precompute never caches a never-held (Watchlist-only) ticker. Every series is converted to the base currency with dated FX first."""
    native = native_currencies(list(tickers))
    converter = BaseCurrencyConverter({t: normalize_currency_bucket(native.get(t)) for t in tickers}, _cached_fx_close)
    cached_df, warnings = get_scope_returns_matrix(tickers, include_benchmark=False, series_transform=converter.returns)
    cached_symbols = set(cached_df.columns) if cached_df is not None else set()
    missing = [t for t in tickers if t not in cached_symbols and t not in converter.issues]
    warnings = list(warnings)

    def _with_conversion_issues():
        return warnings + [converter.issues[t] for t in tickers if t in converter.issues]

    if not missing:
        return cached_df, _with_conversion_issues(), []

    fallback_prices = fetch_close_returns_from_parquet(missing, close_transform=converter.prices)
    if cached_df is None and fallback_prices.empty:
        return None, _with_conversion_issues(), []
    if cached_df is None:
        combined = fallback_prices
    elif fallback_prices.empty:
        combined = cached_df
    else:
        combined = cached_df.join(fallback_prices, how="left")

    combined, removed = _drop_short_history(combined)
    combined = combined.dropna(how="any")
    if len(combined) < MIN_OVERLAP_DAYS or combined.shape[1] < 2:
        return None, _with_conversion_issues(), removed
    return combined, _with_conversion_issues(), removed


def _short_history_warning(removed: List[Tuple[str, int]]) -> str:
    return (
        "Removed " + ", ".join(f"{t} ({days} days)" for t, days in removed)
        + f" — not enough overlapping cached return history with the other selected tickers "
        f"(need at least {MIN_OVERLAP_DAYS} overlapping trading days)."
    )


def _closed_form_weights(mu: np.ndarray, cov: np.ndarray, rf: float) -> Dict:
    """Unconstrained weights can be negative; callers must surface that, never clip it."""
    n = len(mu)
    ones = np.ones(n)
    cov_reg = cov + RIDGE * np.eye(n)
    warnings: List[str] = []
    try:
        inv_cov = np.linalg.inv(cov_reg)
    except np.linalg.LinAlgError:
        logger.warning("Portfolio Optimizer: covariance matrix singular, using pseudo-inverse")
        inv_cov = np.linalg.pinv(cov_reg)
        warnings.append(
            "Covariance matrix was singular or near-singular (e.g. duplicate/highly correlated "
            "tickers, or more candidate tickers than overlapping trading days) — weights were "
            "computed via a pseudo-inverse fallback and may be unstable."
        )

    raw_mv = inv_cov @ ones
    w_mv = raw_mv / (ones @ raw_mv)

    raw_ms = inv_cov @ (mu - rf)
    denom_ms = ones @ raw_ms
    w_ms = None
    if abs(denom_ms) > 1e-8:
        w_ms = raw_ms / denom_ms
        if denom_ms < 0:
            warnings.append(
                "Expected returns for this candidate set are below the risk-free rate on "
                "average — interpret the Max-Sharpe allocation with caution."
            )
    else:
        warnings.append(
            "Max-Sharpe allocation could not be computed (near-zero excess-return spread "
            "across candidates)."
        )

    return {"w_mv": w_mv, "w_ms": w_ms, "warnings": warnings}


def _risk_return_point(w: np.ndarray, mu: np.ndarray, cov: np.ndarray, cash_return: float = 0.0) -> Dict:
    return {
        "return": round(float(w @ mu) + cash_return, 4),
        "volatility": round(max(float(w @ cov @ w), 0.0) ** 0.5, 4),
    }


def _efficient_frontier(w_mv: np.ndarray, w_ms: np.ndarray, mu: np.ndarray, cov: np.ndarray) -> Dict:
    """Two-fund separation: blending any two frontier portfolios traces the curve without re-optimizing."""
    return {
        "points": [
            _risk_return_point(w_mv + t * (w_ms - w_mv), mu, cov)
            for t in np.linspace(-0.5, 1.5, FRONTIER_POINTS)
        ],
        "min_variance": _risk_return_point(w_mv, mu, cov),
        "max_sharpe": _risk_return_point(w_ms, mu, cov),
    }


def _validated_solution(res, cap: float, budget: float) -> Optional[np.ndarray]:
    """Rejects a failed or constraint-violating result instead of repairing it; only sub-tolerance noise is trimmed."""
    if not res.success:
        return None
    w = np.asarray(res.x, dtype=float)
    if (
        not np.all(np.isfinite(w))
        or abs(w.sum() - budget) > SOLVER_TOL
        or w.min() < -SOLVER_TOL
        or w.max() > cap + SOLVER_TOL
    ):
        return None
    return np.clip(w, 0.0, cap)


def _budget_constraint(n: int, budget: float) -> Dict:
    return {"type": "eq", "fun": lambda w: w.sum() - budget, "jac": lambda w: np.ones(n)}


def _long_only_min_variance(
    cov: np.ndarray, cap: float, budget: float,
    mu: Optional[np.ndarray] = None, target_return: Optional[float] = None,
    x0: Optional[np.ndarray] = None,
) -> Optional[np.ndarray]:
    n = cov.shape[0]
    constraints = [_budget_constraint(n, budget)]
    if target_return is not None:
        constraints.append({"type": "eq", "fun": lambda w: w @ mu - target_return, "jac": lambda w: mu})
    res = minimize(
        lambda w: w @ cov @ w,
        np.full(n, budget / n) if x0 is None else x0,
        jac=lambda w: 2 * cov @ w,
        method="SLSQP",
        bounds=[(0.0, cap)] * n,
        constraints=constraints,
        options={"maxiter": 1000, "ftol": 1e-12},
    )
    w = _validated_solution(res, cap, budget)
    if w is not None and target_return is not None and abs(w @ mu - target_return) > SOLVER_TOL:
        return None
    return w


def _max_return_weights(mu: np.ndarray, cap: float, budget: float) -> np.ndarray:
    """Highest-expected-return mix under the bounds: fill the best tickers to the cap in turn."""
    w = np.zeros(len(mu))
    remaining = budget
    for i in np.argsort(-mu, kind="stable"):
        w[i] = min(cap, remaining)
        remaining -= w[i]
        if remaining <= 0:
            break
    return w


def _long_only_max_sharpe(
    mu: np.ndarray, cov: np.ndarray, rf: float, cap: float, budget: float
) -> Tuple[Optional[np.ndarray], Optional[str]]:
    """Starts from the max-excess mix: the ratio is quasi-concave where wᵀ(μ − rf) > 0, so SLSQP's local optimum is global."""
    excess = mu - rf
    x0 = _max_return_weights(mu, cap, budget)
    if float(x0 @ excess) <= ZERO_VARIANCE:
        return None, (
            "No long-only mix of these tickers has a historical return above the risk-free rate, "
            "so the Best Reward-for-Risk Mix is unavailable."
        )

    def neg_sharpe(w):
        return -float(w @ excess) / max(float(w @ cov @ w), ZERO_VARIANCE) ** 0.5

    def neg_sharpe_grad(w):
        var = max(float(w @ cov @ w), ZERO_VARIANCE)
        return -(excess / var ** 0.5 - float(w @ excess) * (cov @ w) / var ** 1.5)

    res = minimize(
        neg_sharpe, x0, jac=neg_sharpe_grad, method="SLSQP", bounds=[(0.0, cap)] * len(mu),
        constraints=[_budget_constraint(len(mu), budget)],
        options={"maxiter": 1000, "ftol": 1e-12},
    )
    w = _validated_solution(res, cap, budget)
    if w is None:
        return None, "The Best Reward-for-Risk Mix solver did not converge for this candidate set."
    if float(w @ cov @ w) <= ZERO_VARIANCE:
        return None, (
            "The Best Reward-for-Risk Mix has zero historical volatility for this candidate set, so "
            "its reward-for-risk ratio is undefined."
        )
    return w, None


def _long_only_frontier(
    mu: np.ndarray, cov: np.ndarray, w_mv: np.ndarray, cap: float, budget: float, cash_return: float
) -> List[Dict]:
    """Per-target min-variance solves, because the unconstrained two-fund blend can breach the bounds."""
    low = float(w_mv @ mu)
    high = float(_max_return_weights(mu, cap, budget) @ mu)
    if high - low <= SOLVER_TOL:
        return [_risk_return_point(w_mv, mu, cov, cash_return)]
    points = []
    x0 = w_mv
    for target in np.linspace(low, high, FRONTIER_POINTS):
        w = _long_only_min_variance(cov, cap, budget, mu=mu, target_return=float(target), x0=x0)
        if w is None:
            continue
        points.append(_risk_return_point(w, mu, cov, cash_return))
        x0 = w
    return points


def cap_is_infeasible(n: int, cap: float, budget: float) -> bool:
    return n * cap < budget - SOLVER_TOL


def long_only_allocations(mu: np.ndarray, cov: np.ndarray, rf: float, cap: float, budget: float) -> Dict:
    """Min-Variance and Max-Sharpe long-only weights (None where unavailable) with their warnings; shared by the Portfolio Optimizer and the Strategy Backtester."""
    warnings: List[str] = []
    if np.linalg.cond(cov) > 1e10:
        warnings.append(
            "Covariance matrix is singular or near-singular (e.g. duplicate, highly correlated "
            "or flat-priced tickers) — several different mixes can be almost equally good, so "
            "treat individual weights loosely."
        )
    w_mv = _long_only_min_variance(cov, cap, budget)
    if w_mv is None:
        warnings.append("The Steadiest Mix solver did not converge for this candidate set.")
        return {"w_mv": None, "w_ms": None, "warnings": warnings}
    w_ms, ms_warning = _long_only_max_sharpe(mu, cov, rf, cap, budget)
    if ms_warning:
        warnings.append(ms_warning)
    return {"w_mv": w_mv, "w_ms": w_ms, "warnings": warnings}


def _growth_series(returns_df: pd.DataFrame, mixes: List[Tuple[str, str, np.ndarray]], rf: float) -> Dict:
    daily_cash = rf / TRADING_DAYS
    series = []
    for key, label, weights in mixes:
        daily = returns_df.to_numpy() @ weights + max(0.0, 1.0 - float(weights.sum())) * daily_cash
        values = 100.0 * np.cumprod(1.0 + daily)
        series.append({"key": key, "label": label, "values": [round(float(v), 2) for v in values]})
    return {"dates": [pd.Timestamp(d).strftime("%Y-%m-%d") for d in returns_df.index], "series": series}


def _pct(fraction: float) -> str:
    return f"{fraction * 100:g}%"


def cap_infeasible_warning(n: int, cap: float, cash_reserve: float) -> str:
    budget = 1.0 - cash_reserve
    min_cap = math.ceil(round(budget / n * 1000, 9)) / 1000
    return (
        f"A {_pct(cap)} Weight Cap can't be met with {n} tickers: {n} × {_pct(cap)} = "
        f"{_pct(round(n * cap, 6))}, less than the {_pct(round(budget, 6))} to be invested"
        + (f" after the {_pct(cash_reserve)} Cash Reserve" if cash_reserve > 0 else "")
        + f". Raise the Weight Cap to at least {_pct(min_cap)}"
        + (", tick more tickers, or raise the Cash Reserve." if cash_reserve > 0 else " or tick more tickers.")
    )


def optimize_portfolio(
    account_id: str,
    include_tickers: Optional[List[str]] = None,
    mode: str = MODE_UNCONSTRAINED,
    max_weight: float = 1.0,
    cash_reserve: float = 0.0,
    min_history_days: int = 0,
    strategy: Optional[str] = None,
) -> Dict:
    """Pure computation, no DB writes; Long-Only cap/cash arguments are ignored in unconstrained mode. A strategy adds its own long-only target mix and trade amounts."""
    long_only = mode == MODE_LONG_ONLY
    budget = 1.0 - cash_reserve if long_only else 1.0
    settings = {
        "mode": mode,
        "max_weight": max_weight if long_only else None,
        "cash_reserve": cash_reserve if long_only else None,
    }

    def _no_result(warnings: List[str], window: Optional[Dict] = None) -> Dict:
        return {
            "status": "success", "account_id": account_id, **settings, "weights": None, "strategy": None,
            "risk_free_rate": None, "efficient_frontier": None, "growth": None, "estimation_window": window,
            "data_warnings": warnings,
        }

    try:
        holdings, total_value = resolve_scope_holdings(account_id)
    except RuntimeError as e:
        logger.warning("Portfolio Optimizer failed for account_id=%s: %s", account_id, e)
        return {"status": "error", "message": str(e)}

    held = {h["symbol"]: h for h in holdings if h.get("weight", 0) > 0}
    candidate_tickers = list(include_tickers) if include_tickers else list(held.keys())
    candidate_tickers = list(dict.fromkeys(t for t in candidate_tickers if t))

    below_minimum: List[Tuple[str, int]] = []
    if min_history_days > 0 and len(candidate_tickers) >= 2:
        days = _history_days(candidate_tickers)
        below_minimum = [(t, days[t]) for t in candidate_tickers if days[t] < min_history_days]
        candidate_tickers = [t for t in candidate_tickers if days[t] >= min_history_days]
    min_history_warnings = [
        "Removed " + ", ".join(f"{t} ({d} days)" for t, d in below_minimum)
        + f" — below the {min_history_days}-day Min Days of History."
    ] if below_minimum else []

    if len(candidate_tickers) < 2:
        return _no_result(min_history_warnings + [MIN_TICKERS_WARNING])

    returns_df, data_warnings, short_history = _returns_matrix_for_candidates(candidate_tickers)
    data_warnings = min_history_warnings + list(data_warnings)
    if short_history:
        data_warnings.append(_short_history_warning(short_history))
    if returns_df is None or returns_df.shape[1] < 2:
        data_warnings.append(NOT_ENOUGH_DATA_WARNING)
        return _no_result(data_warnings)

    resolved_tickers = list(returns_df.columns)
    dropped = sorted(set(candidate_tickers) - set(resolved_tickers) - {t for t, _ in short_history})
    if dropped:
        data_warnings.append(
            f"{len(dropped)} candidate ticker(s) excluded — no aligned return history: "
            + ", ".join(dropped[:5])
            + (f" and {len(dropped) - 5} more" if len(dropped) > 5 else "")
        )

    overlapping_days = len(returns_df)
    estimation_window = {
        "start": pd.Timestamp(returns_df.index.min()).strftime("%Y-%m-%d"),
        "end": pd.Timestamp(returns_df.index.max()).strftime("%Y-%m-%d"),
        "trading_days": overlapping_days,
    }
    n = len(resolved_tickers)
    if n > overlapping_days / 3:
        data_warnings.append(
            f"{n} candidate tickers vs. only {overlapping_days} overlapping trading days — the "
            "covariance estimate is thin relative to the number of tickers and weights may be "
            "unstable. Consider selecting fewer candidates."
        )

    if long_only and cap_is_infeasible(n, max_weight, budget):
        data_warnings.append(cap_infeasible_warning(n, max_weight, cash_reserve))
        return _no_result(data_warnings, estimation_window)

    mu = returns_df.mean(axis=0).to_numpy() * TRADING_DAYS
    cov = returns_df.cov().to_numpy() * TRADING_DAYS
    app_config = load_config()
    rf = float(app_config.get("RISK_FREE_RATE", 0.045))
    config_base_currency = app_config.get("BASE_CURRENCY", "GBP")

    if long_only:
        solved = long_only_allocations(mu, cov, rf, max_weight, budget)
        data_warnings.extend(solved["warnings"])
        w_mv, w_ms = solved["w_mv"], solved["w_ms"]
        if w_mv is None:
            return _no_result(data_warnings, estimation_window)
    else:
        result = _closed_form_weights(mu, cov, rf)
        data_warnings.extend(result["warnings"])
        w_mv, w_ms = result["w_mv"], result["w_ms"]
    w_ew = np.full(n, budget / n)

    held_weights = {t: held[t]["weight"] for t in resolved_tickers if t in held}
    strategy_info = None
    w_strategy = None
    if strategy:
        from backtesting.strategy_backtest_strategies import STRATEGIES, snapshot_target  # that module imports this one at load time

        w_strategy, reason = snapshot_target(strategy, returns_df, {
            "current_weights": held_weights, "risk_free_rate": rf,
            "max_weight": max_weight if long_only else 1.0, "cash_reserve": cash_reserve if long_only else 0.0,
        })
        strategy_info = {"id": strategy, "label": STRATEGIES[strategy].label, "available": w_strategy is not None, "reason": reason}
        if w_strategy is None:
            data_warnings.append(f"{STRATEGIES[strategy].label} has no target mix for this candidate set: {reason}")

    names = _ticker_names([t for t in resolved_tickers if t not in held])
    for ticker in resolved_tickers:
        if ticker in held:
            names[ticker] = held[ticker].get("name") or ticker

    held_sum = sum(held_weights.values())
    strategy_base = total_value * (held_sum if held_sum > 1e-9 else 1.0)

    any_short = False
    weights_out = []
    for i, ticker in enumerate(resolved_tickers):
        current_weight = held.get(ticker, {}).get("weight", 0.0)
        mv = float(w_mv[i])
        ms = float(w_ms[i]) if w_ms is not None else None
        is_short = mv < 0 or (ms is not None and ms < 0)
        any_short = any_short or is_short
        weights_out.append({
            "symbol": ticker,
            "name": names.get(ticker, ticker),
            "current_weight": round(current_weight, 4),
            "suggested_weight_mv": round(mv, 4),
            "suggested_weight_ms": round(ms, 4) if ms is not None else None,
            "suggested_weight_ew": round(float(w_ew[i]), 4),
            "suggested_weight_strategy": round(float(w_strategy[i]), 4) if w_strategy is not None else None,
            "trade_value": round(float(w_strategy[i] * strategy_base - current_weight * total_value), 2) if w_strategy is not None else None,
            "is_new_addition": current_weight == 0.0,
            "is_short": is_short,
        })

    if any_short:
        data_warnings.append(
            "One or more holdings have a negative suggested weight in the closed-form solution "
            "— this reflects the unconstrained math, not a shorting recommendation. This app has "
            "no order execution and cannot act on it."
        )

    current_w = np.array([held.get(t, {}).get("weight", 0.0) for t in resolved_tickers])
    current_point = None
    current_sum = float(current_w.sum())
    if current_sum > 1e-9:
        if abs(current_sum - 1.0) > 0.01:
            data_warnings.append(
                "Your selected candidates don't cover your whole current portfolio (some held "
                "positions were left unchecked), so the 'Your Portfolio Today' point on the "
                "chart only reflects the tickers included here, not your full account."
            )
        current_point = _risk_return_point(current_w, mu, cov)

    mixes = []
    if current_sum > 1e-9:
        mixes.append(("current", "Your Portfolio Today", current_w / current_sum))
    mixes.append(("mv", "Steadiest Mix", w_mv))
    if w_ms is not None:
        mixes.append(("ms", "Best Reward-for-Risk Mix", w_ms))
    mixes.append(("ew", "Equal Weight Mix", w_ew))
    if w_strategy is not None:
        mixes.append(("strategy", strategy_info["label"], w_strategy))

    cash_return = (1.0 - budget) * rf
    if long_only:
        frontier = {
            "points": _long_only_frontier(mu, cov, w_mv, max_weight, budget, cash_return),
            "min_variance": _risk_return_point(w_mv, mu, cov, cash_return),
            "max_sharpe": _risk_return_point(w_ms, mu, cov, cash_return) if w_ms is not None else None,
        }
    else:
        frontier = _efficient_frontier(w_mv, w_ms, mu, cov) if w_ms is not None else None
    if frontier is not None:
        frontier["equal_weight"] = _risk_return_point(w_ew, mu, cov, cash_return)
        frontier["current"] = current_point

    return {
        "status": "success",
        "account_id": account_id,
        **settings,
        "weights": weights_out,
        "strategy": strategy_info,
        "base_currency": config_base_currency,
        "risk_free_rate": rf,
        "efficient_frontier": frontier,
        "growth": _growth_series(returns_df, mixes, rf),
        "estimation_window": estimation_window,
        "data_warnings": data_warnings,
    }
