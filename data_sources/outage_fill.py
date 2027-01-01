"""The extra finviz quote pages of a declared Yahoo outage: daily bars, fundamentals snapshots and earnings of the US index members and the most traded other US shares, scored as they arrive."""
import logging
from datetime import datetime, timezone

from constants import OUTAGE_FILL_BATCH, OUTAGE_FILL_MAX_PAGES
from data_sources import bar_fills, finviz, outage
from data_sources.registry import DAILY_BARS_ORDER, market_of
from data_sources.types import Market
from db import data_sources as store

logger = logging.getLogger(__name__)


def extra_tickers(done: set) -> list[str]:
    """US shares and funds the app scores that are not in `done`: index members first, then the rest, each by value traded."""
    from db.helpers import average_value_traded, get_index_member_tickers, get_stock_signal_tickers
    from utils import ignored_tickers_set, is_excluded_from_yahoo_fetch

    if finviz.SOURCE not in DAILY_BARS_ORDER[Market.US]:
        return []
    ignored = ignored_tickers_set()
    wanted = []
    for ticker in set(get_stock_signal_tickers()) - done - bar_fills.NEVER_FILLED:
        if market_of(ticker) is not Market.US or is_excluded_from_yahoo_fetch(ticker, ignored):
            continue
        try:
            finviz.check_symbol(ticker)
        except ValueError:
            continue
        wanted.append(ticker)
    traded = average_value_traded(wanted)
    members = get_index_member_tickers()
    return sorted((t for t in wanted if t in traded), key=lambda t: (t not in members, -traded[t], t))[:OUTAGE_FILL_MAX_PAGES]


def score(tickers: list[str]) -> None:
    """Scores filled tickers from their stored files: the evening's run came before the fills, and the next one is a day away."""
    from db.database import get_connection
    from ml.ml_backfill_engine import download_spy_benchmark
    from quant.quant_engine import scan_ticker
    from quant.quant_signals import QuantEngine

    if not tickers:
        return
    spy = download_spy_benchmark()
    engine = QuantEngine()
    for ticker in tickers:
        conn = None
        try:
            conn = get_connection()
            scan_ticker(conn.cursor(), ticker, spy, read_only=True)
            conn.commit()
        except Exception:
            logger.exception("The filled daily bars of %s could not be scanned", ticker)
            continue
        finally:
            if conn:
                conn.close()
        engine.analyze_ticker(ticker)


def collect(done: set, counts: dict) -> None:
    """One night's extra pages; nothing unless an outage is open, and it ends with the outage or with finviz's first refusal."""
    from data_sources import collector

    if outage.current() is None:
        return
    tickers = extra_tickers(done)
    counts["outage_tickers"] = len(tickers)
    # Counted apart: these pages must not change what the summary says about the Portfolio and Watchlist.
    extra = collector.empty_counts()
    redirected = store.redirected_symbols(finviz.SOURCE, tickers)
    filled: list[str] = []
    for position, ticker in enumerate(tickers, start=1):
        now = datetime.now(timezone.utc)
        reason = collector.finviz_unavailable()
        if reason or outage.current() is None:
            counts["outage_stopped"] = reason or "Yahoo Finance is back"
            break
        if collector.skip_reason(ticker, redirected, now) is None:
            page = collector.collect_ticker(ticker, extra, now, events=False)
            if page is not None and collector.fill_from_page(page, extra):
                filled.append(ticker)
        if position % OUTAGE_FILL_BATCH == 0:
            score(filled)
            filled = []
            logger.info("Yahoo outage: %d of %d extra finviz pages done, %d ticker(s) filled.", position, len(tickers), extra["bar_tickers_filled"])
    score(filled)
    counts["outage_pages"], counts["outage_filled"] = extra["stored"], extra["bar_tickers_filled"]
