"""The extra finviz quote pages of a declared Yahoo outage: daily bars, fundamentals snapshots and earnings of the US index members and the most traded other US shares, scored as they arrive."""
import logging
from datetime import datetime, timezone

import pandas as pd

from constants import BENCHMARK_FILL_TOLERANCE, OUTAGE_FILL_BATCH, OUTAGE_FILL_MAX_PAGES
from data_sources import bar_fills, finviz, lsedata, outage
from data_sources.registry import DAILY_BARS_ORDER, market_of
from data_sources.splice import iso_days, yahoo_bars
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
    for ticker in set(get_stock_signal_tickers()) - done - {bar_fills.BENCHMARK}:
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


def _agreed(bars: pd.DataFrame) -> pd.DataFrame:
    """The SPY bars up to the first one whose close LSE Data lacks or contradicts."""
    days = iso_days(bars)
    second = lsedata.ADAPTER.us_daily_bars(bar_fills.BENCHMARK, days[0], days[-1])
    if second is None:
        return bars.iloc[:0]
    closes = dict(zip(iso_days(second), second["Close"]))
    for position, (day, close) in enumerate(zip(days, bars["Close"])):
        other = closes.get(day)
        if other is None or not abs(other / close - 1.0) <= BENCHMARK_FILL_TOLERANCE:
            logger.warning("finviz's SPY close of %s is not used: LSE Data has %s, finviz %.2f.", day, "no close" if other is None else f"{other:.2f}", close)
            return bars.iloc[:position]
    return bars


def fill_benchmark(counts: dict) -> None:
    """SPY's missing sessions in a declared outage, before any ticker is scored against them, and the US regimes that rest on them. Without the second source's agreement SPY stays as it is: one wrong close would bend every ticker's relative strength."""
    from daily_history_writer import persist_fallback_bars
    from data_sources import collector
    from macro.regime_engine import update_us_regimes_on_fill

    ticker = bar_fills.BENCHMARK
    if outage.current() is None or finviz.SOURCE not in DAILY_BARS_ORDER[Market.US]:
        return
    stored = collector._stored_history(ticker)
    if stored is None:
        return
    counts["benchmark_held"] = collector.finviz_unavailable() or collector.lsedata_unavailable()
    if counts["benchmark_held"]:
        return
    page = finviz.quote_page(ticker)
    if page is None or not page.found or page.bars is None:
        counts["benchmark_held"] = "Finviz gave no SPY page"
        return
    bars = collector.settled_bars(page.bars, finviz.EXCHANGE, page.fetched_at).dropna(subset=["Close"])
    own = yahoo_bars(stored, bar_fills.open_fills(ticker))
    gap = bars[iso_days(bars) > iso_days(own)[-1]] if not own.empty else bars.iloc[:0]
    if gap.empty or iso_days(gap)[-1] <= iso_days(stored)[-1]:
        return
    agreed = _agreed(gap)
    if len(agreed) < len(gap):
        counts["benchmark_held"] = "LSE Data did not confirm Finviz's price"
    if agreed.empty:
        return
    bars = bars[bars.index <= agreed.index[-1]]
    counts["benchmark_filled"] = persist_fallback_bars(ticker, finviz.SOURCE, bars, page.dividends, page.fetched_at, second_source_agreed=True)
    if counts["benchmark_filled"]:
        counts["hmm"] = update_us_regimes_on_fill()
    elif not counts["benchmark_held"]:
        counts["benchmark_held"] = "Finviz's prices do not line up with the stored ones"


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
