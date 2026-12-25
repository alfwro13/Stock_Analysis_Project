# GUI name: "Monte Carlo Wealth Simulator". No scheduled job — on-demand only.
import json
import logging

import numpy as np

from accounts.accounts_engine import native_currencies
from db.database import get_connection
from helpers.portfolio_service import risk_currency
from risk.xray_engine import BENCHMARK_SYMBOL, XRayScopeUnavailable, _psd_fix_corr, resolve_scope_holdings
from utils import normalize_currency_bucket

logger = logging.getLogger(__name__)

GLOBAL_EQUITY = "Global Equity ETF"
UK_EQUITY = "UK Equity"
BONDS = "Bond/Fixed Income"
CASH = "Cash"
# Continuous yearly growth in percent, before the drag from volatility. Cash is a long-run assumption, not today's
# yield: a high current yield held for 30 years would make cash beat bonds without risk.
ASSET_CLASS_DRIFTS_PCT = {GLOBAL_EQUITY: 7.0, UK_EQUITY: 6.5, BONDS: 5.0, CASH: 3.0}
DRIFT_CLASSES = tuple(ASSET_CLASS_DRIFTS_PCT)
_LTCMA_2027 = "J.P. Morgan 2027 Long-Term Capital Market Assumptions, sterling table, data of 30 September 2026"
DRIFT_SOURCES = {
    BONDS: f"Rounded from 5.1% a year for UK gilts ({_LTCMA_2027}).",
    CASH: f"Rounded from 2.9% a year for UK cash ({_LTCMA_2027}).",
}
DEFAULT_VOL = 0.20
N_SIMS = 1000


def _classify_asset_class(asset_class: str, currency: str, asset_sub_class: str = "") -> tuple:
    """(drift class, recognised): recognised is False when the data does not say what the holding contains, e.g. a built-in ETF."""
    ac = (asset_class or "").upper()
    sub = (asset_sub_class or "").upper()
    if ac == "CASH":
        return CASH, True
    if any(marker in value for value in (ac, sub) for marker in ("FIXED_INCOME", "BOND")):
        return BONDS, True
    if "EQUITY" not in ac:
        return GLOBAL_EQUITY, False
    # A fund's trading currency says nothing about where it invests.
    if sub not in ("ETF", "MUTUALFUND") and normalize_currency_bucket(currency) == "GBP":
        return UK_EQUITY, True
    return GLOBAL_EQUITY, True


def _load_corr_and_vols() -> tuple:
    """({tickers, matrix, measured}, {ticker: annualised volatility}); `measured` is False for pairs stored as null, which `matrix` holds as 0."""
    conn = None
    try:
        conn = get_connection()
        row = conn.execute(
            "SELECT tickers_json, daily_matrix_json FROM xray_correlation_matrix WHERE benchmark = ? AND base_currency = ?",
            (BENCHMARK_SYMBOL, risk_currency()),
        ).fetchone()
        vol_rows = conn.execute(
            "SELECT ticker, annualized_vol FROM xray_risk_cache WHERE benchmark = ? AND base_currency = ? AND annualized_vol IS NOT NULL",
            (BENCHMARK_SYMBOL, risk_currency()),
        ).fetchall()
    finally:
        if conn:
            conn.close()
    vol_map = {r["ticker"]: r["annualized_vol"] for r in vol_rows}
    if not row:
        return {}, vol_map
    raw = json.loads(row["daily_matrix_json"])
    return {
        "tickers": json.loads(row["tickers_json"]),
        "matrix": np.array(_psd_fix_corr(raw)),
        "measured": np.isfinite(np.array(raw, dtype=float)),
    }, vol_map


def _listed(items: list) -> str:
    return ", ".join(items[:5]) + (f" and {len(items) - 5} more" if len(items) > 5 else "")


def _scope_correlation(tickers: list, priced: list, corr_data: dict) -> tuple:
    """(correlation matrix in `tickers` order, warnings); a pair of priced holdings without a measured correlation counts as unrelated and is named."""
    corr = np.eye(len(tickers))
    index = {t: i for i, t in enumerate(corr_data.get("tickers", []))}
    unmeasured = []
    for i, a in enumerate(tickers):
        for j in range(i):
            b = tickers[j]
            if not (priced[i] and priced[j]):
                continue
            known = a in index and b in index
            if known:
                # A null pair keeps its projected value: zeroing it afterwards can break positive definiteness.
                corr[i, j] = corr[j, i] = corr_data["matrix"][index[a], index[b]]
            if not (known and corr_data["measured"][index[a], index[b]]):
                unmeasured.append(f"{b}/{a}")
    if not unmeasured:
        return corr, []
    return corr, [
        f"No measured correlation for {_listed(unmeasured)}: treated as unrelated, "
        "so the range of outcomes may be too narrow."
    ]


def _scope_holdings(account_id: str) -> tuple:
    try:
        holdings, _ = resolve_scope_holdings(account_id)
        holdings = [h for h in holdings if h["weight"] > 0]
        if not holdings:
            raise XRayScopeUnavailable("no_holdings")
    except XRayScopeUnavailable as e:
        if account_id != "all" or e.code != "no_holdings":
            raise
        return [{"symbol": GLOBAL_EQUITY, "name": "No holdings found", "weight": 1.0, "asset_class": "EQUITY"}], [
            "No holdings found: the simulation uses a single global equity investment."
        ]
    return holdings, []


def run_simulation(
    portfolio_value: float,
    monthly_contribution: float,
    horizon_years: int,
    target_wealth: float,
    drift_overrides: dict,
    inflation_pct: float,
    account_id: str = "all",
    target_in_todays_money: bool = False,
    n_sims: int = N_SIMS,
    seed: int | None = None,
) -> dict:
    """Raises XRayScopeUnavailable like resolve_scope_holdings(), except that an empty "all" scope is simulated as global equity."""
    rng = np.random.default_rng(seed)
    drifts_pct = {**ASSET_CLASS_DRIFTS_PCT, **(drift_overrides or {})}

    holdings, warnings = _scope_holdings(account_id)
    tickers = [h["symbol"] for h in holdings]
    weights = np.array([h["weight"] for h in holdings], dtype=float)
    weights /= weights.sum()

    corr_data, vol_map = _load_corr_and_vols()
    # A built-in holding carries the currency its trade was entered in, not the one it is quoted in.
    quoted_in = native_currencies(tickers)
    classes = [
        _classify_asset_class(h.get("asset_class"), quoted_in.get(t) or h.get("currency"), h.get("asset_sub_class"))
        for h, t in zip(holdings, tickers)
    ]
    is_cash = [cls == CASH for cls, _ in classes]
    sigma = np.array([0.0 if cash else vol_map.get(t, DEFAULT_VOL) for t, cash in zip(tickers, is_cash)])
    mu = np.array([drifts_pct[cls] for cls, _ in classes]) / 100.0

    no_vol = [t for t, cash in zip(tickers, is_cash) if not cash and t not in vol_map]
    if no_vol:
        warnings.append(f"No measured volatility for {_listed(no_vol)}: {DEFAULT_VOL:.0%} a year is assumed.")
    corr, corr_warnings = _scope_correlation(tickers, [not cash for cash in is_cash], corr_data)
    warnings += corr_warnings

    L = np.linalg.cholesky(corr + 1e-8 * np.eye(len(tickers)))
    log_drift = mu - 0.5 * sigma ** 2
    annual_contribution = 12.0 * monthly_contribution
    W = np.zeros((n_sims, horizon_years + 1))
    W[:, 0] = portfolio_value
    for t in range(horizon_years):
        Z = rng.standard_normal((n_sims, len(tickers))) @ L.T
        W[:, t + 1] = W[:, t] * (np.exp(log_drift + sigma * Z) @ weights) + annual_contribution

    pct_keys = {"p5": 5, "p25": 25, "p50": 50, "p75": 75, "p95": 95}
    percentiles = {k: np.percentile(W, v, axis=0).tolist() for k, v in pct_keys.items()}

    inflation_deflator = np.array([(1.0 + inflation_pct / 100.0) ** (-t) for t in range(horizon_years + 1)])
    W_real = W * inflation_deflator[np.newaxis, :]
    percentiles_real = {k: np.percentile(W_real, v, axis=0).tolist() for k, v in pct_keys.items()}

    final_wealth = (W_real if target_in_todays_money else W)[:, -1]
    prob_success = float(np.mean(final_wealth >= target_wealth)) if target_wealth > 0 else None
    weighted_vol = weights * sigma

    return {
        "status": "success",
        "percentiles": percentiles,
        "percentiles_real": percentiles_real,
        "probability_of_success": prob_success,
        "target_in_todays_money": target_in_todays_money,
        "median_final": float(np.percentile(W[:, -1], 50)),
        "p5_final": float(np.percentile(W[:, -1], 5)),
        "horizon_years": horizon_years,
        "n_simulations": n_sims,
        "portfolio_volatility": float(np.sqrt(weighted_vol @ corr @ weighted_vol)),
        "warnings": warnings,
        "assumptions": sorted(
            (
                {
                    "symbol": h["symbol"],
                    "name": h["name"],
                    "weight": float(w),
                    "drift_class": cls,
                    "class_recognised": recognised,
                    "drift_pct": float(m * 100),
                    "volatility": float(v),
                    "volatility_measured": cash or h["symbol"] in vol_map,
                }
                for h, w, (cls, recognised), m, v, cash in zip(holdings, weights, classes, mu, sigma, is_cash)
            ),
            key=lambda a: a["weight"],
            reverse=True,
        ),
    }
