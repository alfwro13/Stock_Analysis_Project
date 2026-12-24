"""The app's own copy of each ticker's newest daily bars as Yahoo supplied them (data/recent_bars): bars rebuilt by yfinance's repair and fallback fills never enter it, so daily_history_writer can bring back a session Yahoo leaves out even when data/historical lost or replaced it."""
import logging
from typing import Optional

import pandas as pd

from config import RECENT_BARS_DIR
from constants import RECENT_BARS_SESSIONS
from utils import contained_ticker_path, write_parquet_atomic

logger = logging.getLogger(__name__)


def load(ticker: str) -> Optional[pd.DataFrame]:
    path = contained_ticker_path(RECENT_BARS_DIR, ticker, ".parquet")
    if path is None:
        return None
    try:
        return pd.read_parquet(path)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        logger.warning("The recent daily bars of %s could not be read: %s", ticker, e)
        return None


def save(ticker: str, df: pd.DataFrame) -> None:
    """A failed write is logged only: the history file it protects is stored either way."""
    path = contained_ticker_path(RECENT_BARS_DIR, ticker, ".parquet")
    if path is None or df.empty:
        return
    try:
        write_parquet_atomic(df.tail(RECENT_BARS_SESSIONS), path)
    except (OSError, ValueError) as e:
        logger.warning("The recent daily bars of %s could not be stored: %s", ticker, e)
