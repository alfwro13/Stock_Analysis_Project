"""The measures behind the Portfolio Heat Index and the Pre-Trade Check: Value at Risk from recent volatility and risk-weighted correlation, both from one matrix of base-currency daily returns."""

import datetime
import logging
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from db.database import get_connection
from helpers.portfolio_service import risk_currency
from helpers.price_history_helpers import load_daily_close

logger = logging.getLogger(__name__)

MULTI_DAY_WINDOW = 5           # beta and correlation: exchanges closing hours apart make same-day returns look less related than they are
MULTI_DAY_LOOKBACK = 504
MIN_MULTI_DAY_RETURNS = 250
Z_95 = 1.6449
EWMA_DECAY = 0.97
EWMA_SEED_DAYS = 120           # the first estimate; also the least history a volatility is reported for
EWMA_LOOKBACK = 370
MAX_DAYS_BEHIND = 10           # a holding whose prices ended earlier would pull the shared window into the past
MIN_MEASURED_WEIGHT = 0.5      # below this share of the invested value the figures would describe another portfolio
MIN_KNOWN_SECTOR_WEIGHT = 0.8
MIN_SHARES_PER_SECTOR = 10
SECTOR_SHARE_MIN_MARKET_CAP = 10e9
SECTOR_SHARE_CURRENCY = "USD"


def multi_day_returns(returns: pd.DataFrame) -> pd.DataFrame:
    """Overlapping MULTI_DAY_WINDOW-day log returns, each ticker's last MULTI_DAY_LOOKBACK of them."""
    rolled = np.log1p(returns).rolling(MULTI_DAY_WINDOW).sum()
    return pd.DataFrame({t: rolled[t].dropna().tail(MULTI_DAY_LOOKBACK) for t in rolled.columns})


def multi_day_beta(asset_rets: pd.Series, bench_rets: pd.Series) -> Optional[float]:
    """Beta = Cov(r_asset, r_benchmark) / Var(r_benchmark). Requires MIN_MULTI_DAY_RETURNS shared observations."""
    aligned = pd.concat([asset_rets, bench_rets], axis=1).dropna()
    if len(aligned) < MIN_MULTI_DAY_RETURNS:
        return None
    cov = aligned.cov()
    var_bench = float(cov.iloc[1, 1])
    if var_bench == 0:
        return None
    return float(cov.iloc[0, 1] / var_bench)


def ewma_volatility(returns: np.ndarray) -> Optional[float]:
    """Daily volatility that weighs recent days most (each older day counts EWMA_DECAY of the next); None under EWMA_SEED_DAYS returns."""
    recent = np.asarray(returns, dtype=float)[-EWMA_LOOKBACK:]
    if len(recent) < EWMA_SEED_DAYS:
        return None
    variance = float(np.mean(recent[:EWMA_SEED_DAYS] ** 2))
    for r in recent[EWMA_SEED_DAYS:]:
        variance = EWMA_DECAY * variance + (1 - EWMA_DECAY) * r * r
    return float(np.sqrt(variance))


def fill_closed_days(returns: pd.DataFrame, limit: int, native: Optional[Dict[str, pd.Series]] = None) -> pd.DataFrame:
    """A zero return on the days a ticker's own exchange was shut inside its history (at most `limit` in a row): its next return already holds the whole move. `native` holds the returns before currency conversion: a day that only the conversion lost was not a closed day and stays missing."""
    closed = returns.isna() & returns.ffill(limit=limit).notna() & returns.bfill().notna()
    for ticker, series in (native or {}).items():
        if ticker in closed.columns:
            closed.loc[closed.index.isin(series.index), ticker] = False
    return returns.mask(closed, 0.0)


def shared_window(returns: pd.DataFrame, needed: int, window: int) -> Tuple[pd.DataFrame, List[str]]:
    """(rows every kept ticker has, tickers left out for having fewer than `needed` returns in the last `window` days or none lately)."""
    recent = returns.tail(window)
    kept = [t for t in recent.columns if recent[t].notna().sum() >= needed and recent[t].tail(MAX_DAYS_BEHIND).notna().any()]
    shared = recent[kept].dropna() if kept else recent.iloc[:0]
    return shared, [t for t in returns.columns if t not in kept]


class RiskInputs:
    """One scope's returns, cut once to the days all measurable tickers share, so every weighting asked of it is compared on the same days."""

    def __init__(self, returns: pd.DataFrame, fund_sectors: Dict[str, List[Dict]], sector_vols: Dict[str, float]):
        self.daily, self.short_history = shared_window(returns, EWMA_SEED_DAYS, EWMA_LOOKBACK)
        multi_day_rows, self.no_correlation = shared_window(
            returns, MIN_MULTI_DAY_RETURNS + MULTI_DAY_WINDOW - 1, MULTI_DAY_LOOKBACK + MULTI_DAY_WINDOW - 1
        )
        self.multi_day = multi_day_returns(multi_day_rows)
        own = self.multi_day.std()
        inside = {t: _look_through_volatility(fund_sectors[t], sector_vols) for t in own.index if t in fund_sectors}
        self.contents_unknown = sorted(t for t, vol in inside.items() if vol is None)
        self.standalone = pd.Series({t: max(own[t], inside.get(t) or 0.0) for t in own.index}, dtype=float)

    def volatility(self, weights: Dict[str, float]) -> Optional[float]:
        """Recent daily volatility of the risky holdings at `weights` (fractions of the whole; a Treasury Bill's share carries no risk)."""
        w = measured_weights(weights, self.daily.columns)
        return ewma_volatility(self.daily[w.index].to_numpy() @ w.to_numpy()) if w is not None else None

    def undiversified_volatility(self, weights: Dict[str, float]) -> Optional[float]:
        """`volatility` if every holding fell together (correlation 1): the weighted sum of the holdings' own recent volatilities, so the most this mix could reach at today's volatilities."""
        w = measured_weights(weights, self.daily.columns)
        own = [ewma_volatility(self.daily[t].to_numpy()) for t in w.index] if w is not None else [None]
        return float(w.to_numpy() @ np.array(own)) if None not in own else None

    def weighted_correlation(self, weights: Dict[str, float]) -> Optional[float]:
        """Portfolio variance over the squared weighted sum of standalone volatilities: 1 = everything moves as one, near 0 = well spread. A fund's standalone volatility is that of the shares inside it, or one broad tracker would read as no diversification at all."""
        w = measured_weights(weights, self.multi_day.columns)
        if w is None or len(self.multi_day) < MIN_MULTI_DAY_RETURNS:
            return None
        undiversified = float((w * self.standalone[w.index]).sum())
        if undiversified <= 0:
            return None
        return float(w @ self.multi_day[w.index].cov() @ w) / undiversified ** 2

    def warnings(self, weights: Dict[str, float]) -> List[str]:
        held = {t for t, w in weights.items() if w > 0}
        warnings = []
        for left_out, figure, needed in (
            (self.short_history, "recent-volatility VaR", EWMA_SEED_DAYS),
            (self.no_correlation, "the risk-weighted correlation", MIN_MULTI_DAY_RETURNS + MULTI_DAY_WINDOW - 1),
        ):
            names = [t for t in left_out if t in held]
            if names:
                warnings.append(f"Left out of {figure} for having fewer than {needed} recent daily returns: {', '.join(sorted(names))}")
        unknown = [t for t in self.contents_unknown if t in held]
        if unknown:
            warnings.append(f"Fund contents unknown for {', '.join(unknown)}: each counts as one holding, so the risk-weighted correlation can read too high.")
        return warnings


def measured_weights(weights: Dict[str, float], measured) -> Optional[pd.Series]:
    """The weights of the measured tickers scaled up to the whole weight given, None when they cover too little of it."""
    whole = sum(weights.values())
    w = pd.Series({t: v for t, v in weights.items() if v > 0 and t in measured}, dtype=float)
    if w.empty or w.sum() < MIN_MEASURED_WEIGHT * whole:
        return None
    return w * (whole / w.sum())


def _look_through_volatility(sectors: List[Dict], sector_vols: Dict[str, float]) -> Optional[float]:
    """The typical volatility of the shares inside a fund, from its sector weights; None when too little of the fund is known."""
    known = [(float(s.get("weight") or 0), sector_vols[s["name"]]) for s in sectors if s.get("name") in sector_vols]
    covered = sum(w for w, _ in known)
    return sum(w * v for w, v in known) / covered if covered >= MIN_KNOWN_SECTOR_WEIGHT else None


def refresh_sector_volatilities(converter_for, benchmark: str, carry_limit: int) -> int:
    """Stores the median MULTI_DAY_WINDOW-day volatility and beta of large US shares per sector in the base currency; a sector with under MIN_SHARES_PER_SECTOR measured shares keeps its stored row. Returns the sectors written."""
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            "SELECT ticker, sector FROM stock_signals WHERE UPPER(quote_type) = 'EQUITY' AND currency = ? AND sector IS NOT NULL AND sector != '' AND market_cap >= ?",
            (SECTOR_SHARE_CURRENCY, SECTOR_SHARE_MIN_MARKET_CAP),
        ).fetchall()
    finally:
        if conn:
            conn.close()
    converter = converter_for([r["ticker"] for r in rows] + [benchmark])
    tail = MULTI_DAY_LOOKBACK + MULTI_DAY_WINDOW
    bench_close = load_daily_close(benchmark, read_only=True, tail=tail)
    bench_close = converter.prices(benchmark, bench_close) if bench_close is not None else None
    bench_returns = bench_close.pct_change(fill_method=None) if bench_close is not None else None
    by_sector: Dict[str, List[float]] = {}
    betas: Dict[str, List[float]] = {}
    for row in rows:
        close = load_daily_close(row["ticker"], read_only=True, tail=tail)
        close = converter.prices(row["ticker"], close) if close is not None else None
        if close is None or len(close) < MIN_MULTI_DAY_RETURNS + MULTI_DAY_WINDOW:
            continue
        by_sector.setdefault(row["sector"], []).append(float(np.log(close).diff(MULTI_DAY_WINDOW).std()))
        if bench_returns is not None:
            daily = pd.DataFrame({"share": close.pct_change(fill_method=None), "benchmark": bench_returns})
            pair = multi_day_returns(fill_closed_days(daily, carry_limit))
            beta = multi_day_beta(pair["share"], pair["benchmark"])
            if beta is not None:
                betas.setdefault(row["sector"], []).append(beta)
    today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    written = [
        (sector, risk_currency(), float(np.median(vols)), len(vols), today,
         float(np.median(betas[sector])) if len(betas.get(sector, [])) >= MIN_SHARES_PER_SECTOR else None)
        for sector, vols in by_sector.items() if len(vols) >= MIN_SHARES_PER_SECTOR
    ]
    conn = None
    try:
        conn = get_connection()
        conn.executemany(
            """INSERT INTO sector_volatility (sector, base_currency, multi_day_vol, shares, last_updated, multi_day_beta) VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(sector, base_currency) DO UPDATE SET multi_day_vol = excluded.multi_day_vol, shares = excluded.shares,
                   last_updated = excluded.last_updated, multi_day_beta = COALESCE(excluded.multi_day_beta, multi_day_beta)""", written
        )
        conn.commit()
    finally:
        if conn:
            conn.close()
    return len(written)


def load_sector_volatilities() -> Dict[str, float]:
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute("SELECT sector, multi_day_vol FROM sector_volatility WHERE base_currency = ?", (risk_currency(),)).fetchall()
    finally:
        if conn:
            conn.close()
    return {r["sector"]: r["multi_day_vol"] for r in rows}


def load_sector_betas() -> Dict[str, float]:
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            "SELECT sector, multi_day_beta FROM sector_volatility WHERE base_currency = ? AND multi_day_beta IS NOT NULL", (risk_currency(),)
        ).fetchall()
    finally:
        if conn:
            conn.close()
    return {r["sector"]: r["multi_day_beta"] for r in rows}
