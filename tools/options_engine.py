import logging
import numpy as np
from typing import Any, Dict, List, Optional

from data_sources import finviz, options
from data_sources.yahoo_engine import yahoo_engine

logger = logging.getLogger(__name__)

_NUMERIC_COLUMNS = ['strike', 'lastPrice', 'bid', 'ask', 'volume', 'openInterest']
_GREEKS = ['delta', 'gamma', 'theta', 'vega']
SANDBOX_EXPIRATIONS = 5


def clear_options_cache(ticker: Optional[str] = None) -> None:
    yahoo_engine.invalidate(ticker.upper() if ticker else None)
    logger.info("Options cache cleared%s.", f" for {ticker.upper()}" if ticker else " (all tickers)")


def _side_to_dicts(side) -> List[dict]:
    frame = side[_NUMERIC_COLUMNS + ['impliedVolatility'] + [g for g in _GREEKS if g in side.columns]].copy()
    frame[_NUMERIC_COLUMNS] = frame[_NUMERIC_COLUMNS].fillna(0)
    frame = frame.astype(object)
    return frame.where(frame.notna(), other=None).to_dict('records')


def _chain_to_dicts(chain_result) -> Dict[str, list]:
    calls_df, puts_df = chain_result
    return {"calls": _side_to_dicts(calls_df), "puts": _side_to_dicts(puts_df)}


def fetch_options_chain(ticker: str) -> Dict[str, Any]:
    """Yahoo's chain; `source` "finviz" with no expirations tells the Options Sandbox to poll fetch_finviz_chain() instead, since no request waits for finviz."""
    normalized: str = ticker.upper()
    logger.info("Fetching options chain for %s...", normalized)

    expirations = yahoo_engine.get_options_expirations(normalized)
    if not expirations:
        return _finviz_handover(normalized) or {"error": f"No options data available for {ticker}."}

    target_exps = list(expirations[:SANDBOX_EXPIRATIONS])

    chain_data: Dict[str, Any] = {}
    for exp in target_exps:
        chain_result = yahoo_engine.get_options_chain(normalized, exp)
        if chain_result is None:
            continue
        chain_data[exp] = _chain_to_dicts(chain_result)

    if not chain_data:
        return _finviz_handover(normalized) or {"error": f"All expiration fetches failed for {ticker}."}

    _hist = yahoo_engine.get_intraday([normalized], period="1d", interval="5m")
    hist = _hist.get(normalized)
    current_price: float = float(hist['Close'].iloc[-1]) if hist is not None and not hist.empty else 0.0

    logger.info("Successfully retrieved chain for %s. Underlying: %s", normalized, current_price)
    return {
        "ticker": normalized,
        "source": "yahoo",
        "current_price": current_price,
        "expirations": target_exps,
        "chains": chain_data,
    }


def _finviz_handover(ticker: str) -> Optional[Dict[str, Any]]:
    state, _ = options.display_page(ticker)
    if state == options.UNAVAILABLE:
        return None
    return {"ticker": ticker, "source": finviz.SOURCE, "current_price": 0.0, "expirations": [], "chains": {}}


def fetch_finviz_chain(ticker: str, expiry: Optional[str] = None) -> Dict[str, Any]:
    """One expiry with Greeks for the Options Sandbox: `state` is ready, loading (ask again) or unavailable."""
    state, page = options.display_page(ticker.upper(), expiry)
    result: Dict[str, Any] = {"status": "success", "state": state}
    if page is not None:
        result.update(expiry=page.expiry, expirations=page.expirations[:SANDBOX_EXPIRATIONS], current_price=page.underlying,
                      chain=_chain_to_dicts((page.calls, page.puts)) if page.expiry else {"calls": [], "puts": []})
    return result


def fetch_front_month_chain(ticker: str) -> Dict[str, Any]:
    # Callers that only need the nearest expiration (e.g. Bubble Radar's IV skew metric)
    # should use this instead of fetch_options_chain — it skips 4 unused expiration fetches
    # and the redundant live-price call.
    normalized: str = ticker.upper()

    chain = options.job_chain(normalized)
    if chain is None:
        return {"error": f"No options data available for {ticker}."}

    return {
        "ticker": normalized,
        "expiration": chain.expiry,
        "source": chain.source,
        **_chain_to_dicts((chain.calls, chain.puts)),
    }


def calculate_payoff_matrix(strategy_legs: List[Dict[str, Any]], current_price: float) -> Dict[str, list]:
    min_price = current_price * 0.70
    max_price = current_price * 1.30
    prices = np.linspace(min_price, max_price, 500)

    total_payoff = np.zeros_like(prices)

    for leg in strategy_legs:
        opt_type = leg.get('type', 'call').lower()
        strike = float(leg.get('strike', 0))
        premium = float(leg.get('premium', 0))
        position = leg.get('position', 'long').lower()
        qty = int(leg.get('quantity', 1))

        multiplier = 1 if position == 'long' else -1

        if opt_type == 'call':
            intrinsic_value = np.maximum(0, prices - strike)
        else:
            intrinsic_value = np.maximum(0, strike - prices)

        leg_payoff = (intrinsic_value - premium) * multiplier * qty * 100
        total_payoff += leg_payoff

    return {
        "prices": prices.tolist(),
        "payoffs": total_payoff.tolist()
    }
