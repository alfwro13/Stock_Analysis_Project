from typing import Optional, Tuple

import pandas as pd

from config import load_config
from db.database import get_connection
from helpers import portfolio_service
from helpers.macro_indicator_helpers import macro_values_on
from utils import normalize_currency_bucket

SHORT_RATE_COLUMNS = {"GBP": ("uk_base_rate", "Bank Rate"), "USD": ("us_fed_funds_rate", "Fed funds rate")}


def short_rates_on(dates: pd.DatetimeIndex, currency: Optional[str] = None, assumed: Optional[float] = None) -> Tuple[pd.Series, Optional[str]]:
    """(yearly short rate as a fraction for each date, note): the stored Bank Rate or Fed funds rate of the currency (BASE_CURRENCY by default); a date without one takes `assumed` (the configured RISK_FREE_RATE by default), and the note says for how many days it is assumed."""
    base = normalize_currency_bucket(currency) or portfolio_service.risk_currency()
    fallback = float(load_config().get("RISK_FREE_RATE", 0.045)) if assumed is None else assumed
    column, name = SHORT_RATE_COLUMNS.get(base, (None, None))
    rates = pd.Series(float("nan"), index=dates, dtype=float)
    if column and len(dates):
        conn = None
        try:
            conn = get_connection()
            rates = macro_values_on(conn, column, dates) / 100.0
        finally:
            if conn:
                conn.close()
    missing = int(rates.isna().sum())
    if not missing:
        return rates, None
    reason = f"no recent {name} is stored for those dates" if column else f"no short-rate history is stored for {base}"
    return rates.fillna(fallback), (
        f"Risk-free rate: {fallback:.2%} a year is assumed for {missing} of {len(dates)} days, because {reason}."
    )
