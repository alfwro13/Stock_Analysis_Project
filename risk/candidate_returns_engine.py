# GUI name: "Candidate Returns". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.
import logging
import threading
from dataclasses import dataclass
from typing import Optional

import numpy as np
import pandas as pd

from config import CANDIDATE_RETURNS_PATH
from helpers.portfolio_service import risk_currency
from risk.current_risk import MIN_MULTI_DAY_RETURNS, MULTI_DAY_LOOKBACK, MULTI_DAY_WINDOW, fill_closed_days
from risk.xray_engine import (
    MAX_CARRIED_CLOSE_DAYS, TRADING_DAYS, base_currency_converter, fetch_close_returns_from_parquet, overlap_correlation_matrix, scope_multi_day_returns,
)
from utils import write_parquet_atomic

logger = logging.getLogger(__name__)

_DAYS_KEPT = MULTI_DAY_LOOKBACK + MULTI_DAY_WINDOW - 1
_MONTH, _YEAR = 20, 250
_MIN_MONTH_RETURNS, _MIN_YEAR_RETURNS = 15, 120
_STATS = ("vol_20d", "vol_1y", "base_currency")

_loaded: Optional[tuple] = None
_load_lock = threading.Lock()


@dataclass(frozen=True)
class CandidateReturns:
    multi_day: pd.DataFrame  # dates x tickers
    stats: pd.DataFrame      # per ticker: vol_20d, vol_1y, vol_2y (yearly fractions)
    through: pd.Timestamp


def _recent_volatility(native: pd.DataFrame, days: int, needed: int) -> pd.Series:
    recent = native.tail(days)
    return (recent.std() * np.sqrt(TRADING_DAYS)).where(recent.notna().sum() >= needed)


def build_candidate_returns() -> dict:
    """Stores two years of daily base-currency returns of every liquid universe ticker in one file, because measuring them all needs one price-file read per ticker, too slow for a request. Reads stored prices and rates only."""
    from db.helpers import report_liquid_tickers, report_quant_fresh_since
    from reports.reports_engine import get_screener_rows

    tickers = sorted(report_liquid_tickers(get_screener_rows(False), report_quant_fresh_since()))
    logger.info("Candidate Returns: reading the price history of %d liquid tickers.", len(tickers))
    native = fetch_close_returns_from_parquet(tickers, read_only=True, tail=_DAYS_KEPT + 1)
    if native.empty:
        raise RuntimeError("no liquid ticker has stored price history; the stored file is kept")
    by_ticker = {t: native[t].dropna() for t in native.columns}
    converter = base_currency_converter(list(by_ticker))
    in_base = {t: converted for t, series in by_ticker.items() if (converted := converter.returns(t, series)) is not None}
    if not in_base:
        raise RuntimeError("no ticker could be converted to the base currency; the stored file is kept")
    daily = fill_closed_days(pd.DataFrame(in_base).sort_index(), MAX_CARRIED_CLOSE_DAYS, by_ticker).tail(_DAYS_KEPT)
    # One row per ticker: Parquet reads thousands of columns far slower than thousands of rows
    frame = daily.T.astype("float32")
    frame.columns = [day.strftime("%Y-%m-%d") for day in daily.index]
    frame.insert(0, "vol_20d", _recent_volatility(native, _MONTH, _MIN_MONTH_RETURNS).reindex(frame.index))
    frame.insert(1, "vol_1y", _recent_volatility(native, _YEAR, _MIN_YEAR_RETURNS).reindex(frame.index))
    frame.insert(2, "base_currency", risk_currency())
    write_parquet_atomic(frame, CANDIDATE_RETURNS_PATH)
    return {"tickers": len(frame), "not_converted": len(by_ticker) - len(in_base), "through": frame.columns[-1]}


def load_candidate_returns() -> Optional[CandidateReturns]:
    """The stored file, kept in memory until it is written again; None when there is none or it was built in another base currency."""
    global _loaded
    with _load_lock:
        try:
            info = CANDIDATE_RETURNS_PATH.stat()
        except FileNotFoundError:
            return None
        revision = (str(CANDIDATE_RETURNS_PATH), info.st_mtime_ns, info.st_size, risk_currency())
        if _loaded is None or _loaded[0] != revision:
            _loaded = (revision, _read())
        return _loaded[1]


def _read() -> Optional[CandidateReturns]:
    frame = pd.read_parquet(CANDIDATE_RETURNS_PATH)
    if frame.empty or frame["base_currency"].iloc[0] != risk_currency():
        return None
    daily = frame.drop(columns=list(_STATS)).T.astype("float64")
    daily.index = pd.to_datetime(daily.index)
    multi_day = np.log1p(daily).rolling(MULTI_DAY_WINDOW).sum().tail(MULTI_DAY_LOOKBACK)
    stats = frame[["vol_20d", "vol_1y"]].astype("float64")
    stats["vol_2y"] = (multi_day.std() * np.sqrt(TRADING_DAYS / MULTI_DAY_WINDOW)).where(multi_day.notna().sum() >= MIN_MULTI_DAY_RETURNS)
    return CandidateReturns(multi_day.astype("float32"), stats, daily.index[-1])


def measure_candidates(scope: str, returns: CandidateReturns) -> pd.DataFrame:
    """Per stored ticker, `corr_to_portfolio` and `risk_vs_portfolio` as candidate_correlations() defines them (NaN when not measurable) beside its volatilities. For ranking thousands: the rows shown get their figures from candidate_correlations(). Raises XRayScopeUnavailable."""
    result = returns.stats.assign(corr_to_portfolio=np.nan, risk_vs_portfolio=np.nan)
    portfolio = scope_multi_day_returns(scope, returns.multi_day.index)
    if portfolio is None:
        return result
    own = returns.multi_day.astype("float64")
    aligned = portfolio.reindex(own.index)
    result["corr_to_portfolio"] = overlap_correlation_matrix(own, aligned.to_frame("portfolio"), MIN_MULTI_DAY_RETURNS)["portfolio"]
    shared = own.notna().mul(aligned.notna(), axis=0)
    portfolio_std = pd.DataFrame(np.where(shared, aligned.to_numpy()[:, None], np.nan), columns=own.columns).std()
    result["risk_vs_portfolio"] = result["corr_to_portfolio"] * own.where(shared).std() / portfolio_std
    return result
