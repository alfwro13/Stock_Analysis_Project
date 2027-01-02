import os
import time
import random
import logging
from datetime import datetime, timezone
from pathlib import Path
import pandas as pd
from typing import Set, List, Dict, Any, Optional, Sequence, Tuple

from config import HISTORICAL_DIR, INTRADAY_DIR, FUNDAMENTALS_DIR, load_config
from constants import (
    CACHE_REFRESH_AWAIT_TIMEOUT_SECONDS, SINGLE_TICKER_REFRESH_BUDGET_SECONDS, SINGLE_TICKER_REFRESH_WAITS,
    UNIVERSE_HISTORY_MAX_GAP_REPAIRS, UNIVERSE_HISTORY_MIN_BATCH_SECONDS, UNIVERSE_HISTORY_MIN_WRITTEN,
    UNIVERSE_REPAIR_MAX_LOST_BARS,
    UNIVERSE_HISTORY_REJECTED_SESSIONS, UNIVERSE_HISTORY_SETTLE_SECONDS,
)
from db.database import (
    get_connection, get_watchlist_tickers, get_all_account_tickers, get_mutual_fund_tickers, get_registry_spot_future_tickers,
    get_stock_signal_tickers,
)
from db.helpers import average_value_traded
from daily_history_writer import fetch_daily_history, held_back_at, history_days, history_exchange, persist_daily_history, prepare_daily_history, stored_days, write_daily_history
from markets.gilt_engine import GiltDataService
from data_sources.session_loss import SessionTally
from data_sources.trailing_cash_flow import fetch_dump
from data_sources.yahoo_engine import REPAIRED_DAYS_ATTR, unusable_price_rows, yahoo_engine
from markets.market_session_helpers import reported_session
from universe import profile_engine
from notifications.notification_engine import notify
from quant.indicators import lasting_price_jumps
from quant.quant_signals import QuantEngine
from data_sources.yahoo_transport import wait_for_yahoo_rate_limit_reset, yahoo_rate_limit_trips
import time_engine

from utils import normalize_ticker, ignored_tickers_set, is_excluded_from_yahoo_fetch, safe_ticker_filename, write_parquet_atomic  # noqa: F401 — normalize_ticker re-exported for callers

logger = logging.getLogger(__name__)

UNIVERSE_HISTORY_BATCH = 250


class DataEngine:
    def __init__(self) -> None:
        self.watchlist: Dict[str, Any] = {"watchlist": get_watchlist_tickers()}
        self.account_tickers: List[str] = get_all_account_tickers()
        self._ensure_directories()

    @staticmethod
    def _ensure_directories() -> None:
        """Idempotently guarantees all data output directories exist before any write."""
        for directory in (HISTORICAL_DIR, INTRADAY_DIR, FUNDAMENTALS_DIR):
            try:
                Path(directory).mkdir(parents=True, exist_ok=True)
            except Exception as e:
                logger.error('Failed to create data directory %s: %s', directory, e)

    @staticmethod
    def _strip_tz(df: pd.DataFrame) -> pd.DataFrame:
        if df.index.tz is not None:
            df.index = df.index.tz_convert(None)
        return df

    def get_all_tickers(self) -> List[str]:
        from accounts.accounts_engine import get_combined_holdings
        tickers: Set[str] = set(get_combined_holdings().keys())

        if isinstance(self.watchlist.get("watchlist"), list):
            tickers.update(self.watchlist["watchlist"])

        tickers.update(self.account_tickers)
        tickers.update(get_registry_spot_future_tickers())

        ignored_tickers = ignored_tickers_set(load_config())
        valid_tickers = {
            normalize_ticker(t) for t in tickers
            if t and not is_excluded_from_yahoo_fetch(t, ignored_tickers)
        }
        return sorted(valid_tickers)

    def get_universe_history_pool(self) -> List[str]:
        """Scored tickers outside the nightly set and inside the quant scan scope, so no download feeds a stock_signals row the scan has stopped refreshing; only the Quantamental Analysis Engine's universe step keeps their daily history fresh."""
        ignored_tickers = ignored_tickers_set(load_config())
        nightly = set(self.get_all_tickers())
        nightly |= set(self.in_scope_fx_pairs(sorted(nightly)))
        scope = QuantEngine._scan_scope()
        return sorted({
            t for t in map(normalize_ticker, get_stock_signal_tickers())
            if t not in nightly and (scope is None or t in scope) and not is_excluded_from_yahoo_fetch(t, ignored_tickers)
        })

    @staticmethod
    def in_scope_fx_pairs(tickers: List[str]) -> List[str]:
        from accounts.accounts_engine import in_scope_currencies
        from helpers.portfolio_service import fx_pair

        pairs = {fx_pair(currency) for currency in in_scope_currencies(tickers)}
        return sorted(pairs - {None} - set(tickers))

    def fetch_market_baseline(self) -> None:
        logger.info("Fetching Market and Intermarket Baselines (US & UK)...")
        try:
            baselines = {
                "^GSPC": "SP500_BASELINE",
                "^FTSE": "FTSE_BASELINE",
                "^TYX": "TYX_BASELINE",
                "^TNX": "TNX_BASELINE",
                "DX-Y.NYB": "DXY_BASELINE",
                "GBPUSD=X": "GBPUSD_BASELINE",
                "SPY": "SPY_BASELINE",
                "RSP": "RSP_BASELINE",
            }

            ticker_dfs = yahoo_engine.get_price_history(list(baselines.keys()), period="2y", interval="1d", force_refresh=True)

            if not ticker_dfs:
                logger.warning("Baseline bulk download returned empty.")
            else:
                for ticker, name in baselines.items():
                    df = ticker_dfs.get(ticker)
                    if df is None or df.empty:
                        continue
                    df = prepare_daily_history(ticker, df, None)
                    if not df.empty:
                        write_daily_history(df, HISTORICAL_DIR / f"{name}.parquet")
                logger.info("All Market and Intermarket Baselines secured successfully.")

        except Exception as e:
            logger.error('Failed to fetch Market baselines: %s', e)

        try:
            GiltDataService().sync_gilt_data()
        except Exception as e:
            logger.error('Gilt data sync failed (independent of Yahoo baselines): %s', e)

    def bulk_download_historical(self, tickers: List[str], universe: Sequence[str] = ()) -> None:
        """Vectorized bulk download of 2-year daily prices to bypass rate limits; `universe` tickers go in separate batches without live bars so the Yahoo lock is never held for the whole pool."""
        if tickers:
            self._bulk_download_with_live_bars(tickers)
        if universe:
            self._bulk_download_universe(list(universe))

    def _bulk_download_with_live_bars(self, tickers: List[str]) -> None:
        logger.info('Bulk downloading 2Y Macro Historical data for %s assets...', len(tickers))
        try:
            ticker_dfs = yahoo_engine.get_price_history(tickers, period="2y", interval="1d", force_refresh=True, repair=True)
            if not ticker_dfs:
                logger.warning("Historical bulk download returned empty.")
                return
            mutual_funds = get_mutual_fund_tickers(tickers)
            intraday_targets = [t for t in ticker_dfs if t not in mutual_funds]
            live_dfs = yahoo_engine.get_intraday(intraday_targets, period="1d", interval="5m") if intraday_targets else {}
            for ticker, df in ticker_dfs.items():
                if df is None or df.empty:
                    continue
                try:
                    persist_daily_history(ticker, df, live_dfs.get(ticker, pd.DataFrame()))
                except Exception as e:
                    logger.error('Storing the daily history of %s failed: %s', ticker, e)
        except Exception as e:
            logger.error('Fatal error during bulk historical download: %s', e)

    def _bulk_download_universe(self, tickers: List[str]) -> None:
        logger.info(
            'Bulk downloading 2Y Universe history for %s assets in %s batches...',
            len(tickers), len(self._universe_batches(tickers)),
        )
        trips_at_start = trips_seen = yahoo_rate_limit_trips()
        last_started: Optional[float] = None
        written: Set[str] = set()
        unstorable: Set[str] = set()
        impossible: Set[str] = set()
        unreplaced: Set[str] = set()
        gapped: Dict[str, pd.DataFrame] = {}
        displaced: Set[str] = set()
        jumping: Set[str] = set()
        session_tally = SessionTally()
        mutual_funds = get_mutual_fund_tickers(tickers)
        try:
            value_traded = average_value_traded([t for t in tickers if '.' not in t])
        except Exception as e:
            logger.warning('Could not rank universe assets by value traded; the repaired download is not ordered by it: %s', e)
            value_traded = {}
        pending = tickers
        batch_count = 0
        download_total = write_total = wait_total = 0.0
        started = time.monotonic()
        for attempt in ("1", "2", "gaps"):
            if attempt == "gaps":
                batches = [(sorted(gapped), True)] if gapped else []
            else:
                batches = self._universe_batches(pending)
            for batch, repair in batches:
                wait_started = time.monotonic()
                trips_seen = self._pace_universe_batch(last_started, trips_seen)
                last_started = time.monotonic()
                wait_seconds = last_started - wait_started
                download_seconds = write_seconds = 0.0
                try:
                    frames = yahoo_engine.get_price_history(batch, period="2y", interval="1d", force_refresh=True, repair=repair, dividends=True, rejected=unreplaced)
                    download_seconds = time.monotonic() - last_started
                    for ticker, df in frames.items():
                        try:
                            # In a batch answer a session Yahoo left out of one ticker is a row without a Close.
                            df = df.dropna(subset=["Close"]) if df is not None else None
                            if df is None or df.empty:
                                continue
                            if attempt == "gaps":
                                first = gapped[ticker]
                                if unusable_price_rows(ticker, df).any() and not unusable_price_rows(ticker, first).any():
                                    continue
                                jumps, first_jumps = (len(lasting_price_jumps(frame["Close"], window=None)) for frame in (df, first))
                                if (jumps < first_jumps and len(df) >= len(first) - UNIVERSE_REPAIR_MAX_LOST_BARS) or (jumps == first_jumps and len(df) > len(first)):
                                    gapped[ticker] = df
                                continue
                            if ticker not in mutual_funds:
                                try:
                                    session_tally.add(ticker, df)
                                except Exception as e:
                                    logger.error('Counting the missing sessions of %s failed: %s', ticker, e)
                            jumps = not repair and self._jumps_up(ticker, df)
                            if jumps or (not repair and self._lacks_us_sessions(ticker, df)):
                                if jumps:
                                    jumping.add(ticker)
                                gapped[ticker] = df
                                if len(gapped) <= UNIVERSE_HISTORY_MAX_GAP_REPAIRS:
                                    continue
                                ticker = min(gapped, key=lambda t: (t in jumping, value_traded.get(t, 0.0)))
                                df = gapped.pop(ticker)
                                displaced.add(ticker)
                            if persist_daily_history(ticker, df, None):
                                written.add(ticker)
                            elif unusable_price_rows(ticker, df).any():
                                impossible.add(ticker)
                        except Exception as e:
                            unstorable.add(ticker)
                            logger.error('Storing the universe history of %s failed: %s', ticker, e)
                    write_seconds = time.monotonic() - last_started - download_seconds
                except Exception as e:
                    logger.error('Universe history batch failed: %s', e)
                batch_count += 1
                download_total += download_seconds
                write_total += write_seconds
                wait_total += wait_seconds
                logger.info(
                    'Universe history batch %d (attempt %s, repair %s): %d tickers, download %.1fs, write %.1fs, pacing wait %.1fs.',
                    batch_count, attempt, 'on' if repair else 'off', len(batch), download_seconds, write_seconds, wait_seconds,
                )
            if attempt == "1":
                # An answer with impossible prices was already asked for without repair, so the same request again tells nothing new.
                pending = [t for t in pending if t not in written and t not in gapped and t not in impossible]
                if pending:
                    logger.info('Retrying %s universe assets that came back without history...', len(pending))
            elif attempt == "2" and gapped:
                logger.info('Asking again with repair for %s universe assets whose history lacks sessions or jumps in price...', len(gapped))
                not_repaired = displaced - gapped.keys()
                if not_repaired:
                    logger.warning('%s more US assets lack sessions or jump in price; only %s are asked for again, those with a price jump first and then the most traded.', len(not_repaired), len(gapped))
        for ticker, df in gapped.items():
            try:
                if persist_daily_history(ticker, df, None):
                    written.add(ticker)
                elif unusable_price_rows(ticker, df).any():
                    impossible.add(ticker)
            except Exception as e:
                unstorable.add(ticker)
                logger.error('Storing the universe history of %s failed: %s', ticker, e)
        try:
            session_tally.report()
        except Exception as e:
            logger.error('Checking the universe history for a session missing from a whole market failed: %s', e)
        pending = [t for t in tickers if t not in written]
        rejected = sorted((impossible | unreplaced) - written)
        elapsed = time.monotonic() - started
        logger.info(
            'Universe history timing: %d batches, download %.0fs, write %.0fs, pacing wait %.0fs, total %.0fs, %.2fs per asset.',
            batch_count, download_total, write_total, wait_total, elapsed, elapsed / len(tickers) if tickers else 0.0,
        )
        rate_limit_pauses = yahoo_rate_limit_trips() - trips_at_start
        self._report_universe_history(len(written), len(tickers), pending, rate_limit_pauses)
        try:
            self._report_rejected_histories(rejected)
        except Exception as e:
            logger.error('Reporting the universe tickers with impossible prices failed: %s', e)
        if not rate_limit_pauses and len(written) / len(tickers) >= UNIVERSE_HISTORY_MIN_WRITTEN:
            try:
                # A ticker Yahoo answered but this app could not store earns no strike.
                profile_engine.record_universe_history_night([t for t in pending if t not in unstorable and t not in rejected])
            except Exception as e:
                logger.error('Counting unwritten universe history tickers failed: %s', e)

    @staticmethod
    def _lacks_us_sessions(ticker: str, df: pd.DataFrame) -> bool:
        """True when Yahoo's answer leaves out New York sessions between its own first and last bar that the stored history lacks too: without repair it drops real trading days of some US tickers, and the repaired download rebuilds them from hourly bars. A stored bar is better than a rebuilt one and the writer keeps it, so it needs no second download."""
        if ticker.startswith('^') or '=' in ticker:
            return False
        first, last = df.index[0].date(), df.index[-1].date()
        lacking = set(time_engine.exchange_sessions('NYSE', first, last)) - set(df.index.date)
        return bool(lacking) and not lacking <= stored_days(ticker)

    @staticmethod
    def _jumps_up(ticker: str, df: pd.DataFrame) -> bool:
        """True for a lasting price jump, which without repair is often a reverse split whose older bars Yahoo did not adjust."""
        return not (ticker.startswith('^') or '=' in ticker) and bool(lasting_price_jumps(df["Close"], window=None))

    @staticmethod
    def _universe_batches(tickers: List[str]) -> List[Tuple[List[str], bool]]:
        """Batches of tickers with whether yfinance repair applies: on the first download only listings outside the US (a ticker with a suffix) need it (London pence/pound unit flips, wrong bars on European lines) and it makes a batch about 4x slower, so they never share a batch with US ones."""
        suffixed = [t for t in tickers if '.' in t]
        us = [t for t in tickers if '.' not in t]
        return [
            (group[i:i + UNIVERSE_HISTORY_BATCH], repair)
            for group, repair in ((us, False), (suffixed, True))
            for i in range(0, len(group), UNIVERSE_HISTORY_BATCH)
        ]

    @staticmethod
    def _pace_universe_batch(last_started: Optional[float], trips_seen: int) -> int:
        """Runs on the job thread between batches with no lock held: a 429 trip since the last batch waits out the cooldown plus a settle pause, otherwise batches start at least UNIVERSE_HISTORY_MIN_BATCH_SECONDS apart. Returns the trip count to compare next time."""
        if yahoo_rate_limit_trips() != trips_seen:
            logger.warning('Yahoo rate-limited the universe history download; pausing %ss after the cooldown before the next batch.', UNIVERSE_HISTORY_SETTLE_SECONDS)
            wait_for_yahoo_rate_limit_reset()
            time.sleep(UNIVERSE_HISTORY_SETTLE_SECONDS)
        elif last_started is not None:
            remaining = UNIVERSE_HISTORY_MIN_BATCH_SECONDS - (time.monotonic() - last_started)
            if remaining > 0:
                time.sleep(remaining)
        return yahoo_rate_limit_trips()

    @staticmethod
    def _report_universe_history(written: int, total: int, unwritten: List[str], rate_limit_pauses: int) -> None:
        share = written / total if total else 1.0
        if share >= UNIVERSE_HISTORY_MIN_WRITTEN:
            logger.info('Universe history refreshed: %s of %s assets written.', written, total)
            return
        sample = ', '.join(unwritten[:10]) + (', ...' if len(unwritten) > 10 else '')
        notify(
            "universe_history_degraded", "Warning",
            f"Universe history refresh wrote only {written} of {total} assets ({share:.1%}) after retrying the missing ones. "
            f"The other {len(unwritten)} keep their previous daily history, so their quant scores stay on an older close "
            f"until the next successful refresh. Yahoo Finance rate-limited the step {rate_limit_pauses} time(s). "
            f"Not written: {sample}.",
            level="warning",
        )

    @staticmethod
    def _report_rejected_histories(rejected: List[str]) -> None:
        """Such a ticker earns no blacklist strike, so without this its daily history would stop without a word."""
        if not rejected:
            return
        logger.warning('Yahoo gave impossible prices (0 or less) for %s universe assets, which keep their previous daily history: %s', len(rejected), ', '.join(rejected))
        lasting = []
        for ticker in rejected:
            newest = max(history_days(ticker), default=None)
            if newest is None:
                continue
            exchange = history_exchange(ticker)
            behind = time_engine.trading_days_since(newest, time_engine.exchange_local_date(exchange), (exchange,))
            if behind > 0 and behind % UNIVERSE_HISTORY_REJECTED_SESSIONS == 0:
                lasting.append(f"{ticker} (last price {newest.isoformat()})")
        if lasting:
            sample = ', '.join(lasting[:10]) + (', ...' if len(lasting) > 10 else '')
            notify(
                "universe_history_degraded", "Warning",
                f"Yahoo Finance keeps sending impossible prices (0 or less) for {len(lasting)} universe ticker(s). "
                f"Their daily history and quant scores stay on the last good close: {sample}.",
                level="warning",
            )

    def bulk_download_intraday(self, tickers: List[str]) -> None:
        if not tickers:
            return

        mutual_funds = get_mutual_fund_tickers(tickers)
        if mutual_funds:
            tickers = [t for t in tickers if t not in mutual_funds]
        if not tickers:
            return

        logger.info('Bulk downloading 1D Intraday data for %s assets...', len(tickers))
        try:
            ticker_dfs = yahoo_engine.get_intraday(tickers, period="1d", interval="5m")
            if not ticker_dfs:
                return
            intraday_root = os.path.realpath(INTRADAY_DIR)
            for ticker, df in ticker_dfs.items():
                if df is None or df.empty:
                    continue
                safe_ticker = safe_ticker_filename(ticker)
                if not safe_ticker:
                    logger.warning("Skipping intraday write for unsafe ticker %r.", ticker)
                    continue
                path = os.path.realpath(os.path.join(intraday_root, f"{safe_ticker}_intraday.parquet"))
                if not path.startswith(intraday_root + os.sep):
                    logger.warning("Skipping intraday path outside cache root for ticker %r.", ticker)
                    continue
                df = df.dropna(subset=['Close'])
                if not df.empty:
                    write_parquet_atomic(df, path)
        except Exception as e:
            logger.error('Fatal error during bulk intraday download: %s', e)

    def drip_feed_fundamentals(self, tickers: List[str]) -> None:
        """
        Slow, randomized drip-feed loop to fetch the raw .info JSON payloads.
        Mitigates strict JSON-endpoint rate-limiting.
        """
        logger.info('Drip-feeding Fundamental JSONs for %s assets...', len(tickers))
        for i, ticker in enumerate(tickers):
            try:
                if not safe_ticker_filename(ticker):
                    logger.warning("Skipping fundamentals fetch for unsafe ticker %r.", ticker)
                    continue
                if fetch_dump(ticker, retry_rate_limit=True) is None:
                    logger.info('No usable fundamentals answer for %s; the previous dump is kept.', ticker)

                if i > 0 and i % 50 == 0:
                    logger.info('Fundamentals progress: %s/%s...', i, len(tickers))

            except Exception as e:
                logger.warning('Failed to fetch fundamentals for %s: %s', ticker, e)
            finally:
                # Institutional Anti-Bot Randomization — pacing stays here, not in the engine
                time.sleep(random.uniform(0.5, 2.0))

    def fetch_and_save_data(self, ticker: str) -> bool:
        """Single-ticker intraday, daily history and fundamentals dump, each under its on-demand refresh key; True when prices were stored."""
        steps = fetch_single_ticker_data(ticker)
        return steps.get("prices", ("failed",))[0] == "done" or steps.get("intraday", ("failed",))[0] == "done"

    @staticmethod
    def _rebuild_outdated_rows() -> None:
        from ml.ml_backfill_engine import rebuild_corrected_dividends, rebuild_replaced_fills
        from ml.price_scale_repair import rebuild_rescaled_rows

        try:
            rebuild_replaced_fills()
        except Exception as e:
            logger.error("Recomputing indicator rows on replaced daily bars failed: %s", e)
        try:
            rebuild_corrected_dividends()
        except Exception as e:
            logger.error("Recomputing indicator rows on corrected dividends failed: %s", e)
        try:
            rebuild_rescaled_rows()
        except Exception as e:
            logger.error("Recomputing indicator rows on another price scale failed: %s", e)

    def update_all_data(self, drip_feed: bool = True) -> None:
        """`drip_feed=False` leaves the fundamentals JSON fetch to the caller, which runs it beside the universe child."""
        self.fetch_market_baseline()

        tickers = self.get_all_tickers()
        logger.info('Target Acquisition: Found %s unique assets.', len(tickers))

        if not tickers:
            return

        self.bulk_download_historical([*tickers, *self.in_scope_fx_pairs(tickers)])
        self._rebuild_outdated_rows()
        self.bulk_download_intraday(tickers)
        if drip_feed:
            self.drip_feed_fundamentals(tickers)

        logger.info("Massive data pipeline ingestion completed successfully.")


def _single_ticker_paths(ticker: str) -> Optional[tuple]:
    safe_ticker = safe_ticker_filename(ticker)
    if not safe_ticker:
        return None
    intraday_root = os.path.realpath(INTRADAY_DIR)
    intraday_path = os.path.realpath(os.path.join(intraday_root, f"{safe_ticker}_intraday.parquet"))
    history_root = os.path.realpath(HISTORICAL_DIR)
    history_path = os.path.realpath(os.path.join(history_root, f"{safe_ticker}.parquet"))
    if not intraday_path.startswith(intraday_root + os.sep) or not history_path.startswith(history_root + os.sep):
        return None
    return intraday_path, history_path


def _keyed_outcome(key: str, refresh, waits: int) -> tuple:
    from helpers.cache_refresh_helpers import await_cache_refresh_outcome

    result, still_running = await_cache_refresh_outcome(key, refresh, waits=waits)
    if still_running:
        return None, ("failed", "still running")
    if result is None or result is False:
        return None, ("failed", "fetch failed")
    return result, ("done", None)


def fetch_single_ticker_data(ticker: str, waits: int = 1) -> dict:
    """{step: (result, reason)} for intraday, prices and fundamentals; each Yahoo call joins a fetch already running under its key instead of fetching twice."""
    paths = _single_ticker_paths(ticker)
    if paths is None:
        logger.error("Refusing to fetch unsafe ticker %r.", ticker)
        return {"intraday": ("failed", "invalid ticker"), "prices": ("failed", "invalid ticker"), "fundamentals": ("failed", "invalid ticker")}
    intraday_path, history_path = paths
    steps = {}

    df_live = pd.DataFrame()
    if ticker in get_mutual_fund_tickers([ticker]):
        steps["intraday"] = ("skipped", "mutual fund")
    else:
        def refresh_intraday():
            df = yahoo_engine.get_intraday([ticker], period="1d", interval="5m").get(ticker)
            if df is None or df.empty:
                return None
            df = DataEngine._strip_tz(df.copy())
            write_parquet_atomic(df, intraday_path)
            return df

        live, steps["intraday"] = _keyed_outcome("intraday:1d:5m:" + ticker, refresh_intraday, waits)
        if isinstance(live, pd.DataFrame):
            df_live = live

    def refresh_daily():
        df = yahoo_engine.get_price_history([ticker], period="2y", interval="1d", repair=True).get(ticker)
        if df is None or df.empty:
            return None
        repaired_days = df.attrs.get(REPAIRED_DAYS_ATTR, ())
        df = prepare_daily_history(ticker, DataEngine._strip_tz(df.copy()), df_live)
        if df.empty:
            return None
        write_daily_history(df, history_path, repaired_days)
        return True

    _, steps["prices"] = _keyed_outcome("daily:" + ticker, refresh_daily, waits)
    _, steps["fundamentals"] = _keyed_outcome(
        "fundamentals:" + ticker, lambda: fetch_dump(ticker), waits)
    if steps["prices"][0] != "done" and steps["intraday"][0] != "done":
        logger.warning("No price data stored for %s.", ticker)
    return steps


REFRESH_STEP_LABELS = {
    "profile": "Profile", "intraday": "Intraday prices", "prices": "Daily prices", "fundamentals": "Fundamentals",
    "quant_scan": "Quant Scan row", "analysis": "Signals", "fx": "FX rate", "ml": "ML Confidence",
    "tail_risk": "Tail Risk (VaR)", "sentiment": "Sentiment", "quote": "Live quote", "news": "News Feed",
    "analyst_estimates": "Analyst estimates", "forensic": "Forensic Accounting Scores", "reverse_dcf": "Reverse DCF",
}


class _RefreshSteps:
    def __init__(self):
        self.started = time.monotonic()
        self.steps: list = []

    def add(self, step: str, result: str, reason: Optional[str] = None) -> None:
        self.steps.append({"step": step, "label": REFRESH_STEP_LABELS[step], "result": result, "reason": reason})

    def run(self, step: str, action) -> None:
        """action() returns (result, reason); a step not started inside the time budget is skipped."""
        if time.monotonic() - self.started > SINGLE_TICKER_REFRESH_BUDGET_SECONDS:
            self.add(step, "skipped", "time limit reached")
            return
        try:
            self.add(step, *action())
        except Exception:
            logger.exception("Refresh Values step %s failed", step)
            self.add(step, "failed", "error")


def refresh_forensic_scores(ticker: str) -> tuple:
    """(status, reason) of fetching the ticker's statements when stale and scoring it; never sends the forensic alert (that stays in the monthly job)."""
    from universe import forensic_engine

    if ticker in forensic_engine.non_equity_tickers():
        return "skipped", "not an equity"
    now_utc = datetime.now(timezone.utc)
    if not forensic_engine.statements_are_fresh(ticker, now_utc):
        _keyed_outcome("forensic:" + ticker, lambda: forensic_engine.fetch_statements(ticker, now_utc), 1)
    if forensic_engine.score_ticker(ticker, now_utc.strftime("%Y-%m-%d %H:%M:%S")) is None:
        return "skipped", "no annual statements"
    return "done", None


def score_forensics_in_background(ticker: str) -> None:
    """Background-task entry point for a newly added ticker: a scoring failure is logged and never stops the other queued work."""
    try:
        refresh_forensic_scores(ticker)
    except Exception as e:
        logger.error("Forensic scoring of new ticker %s failed: %s", ticker, e)


def refresh_single_ticker(ticker: str) -> list:
    """Refresh Values for one ticker (Stock Detail button, MCP): every step's {step, label, result, reason}, result done, skipped or failed."""
    from accounts.accounts_engine import native_currencies
    from news.huggingface_engine import update_all_sentiment
    from markets.market_pulse_write import fetch_and_save_pulse
    from ml.ml_backfill_engine import download_spy_benchmark
    from ml.ml_inference_engine import update_daily_ml_predictions
    from news.news_feed_engine import fetch_ticker_news
    from helpers.portfolio_service import refresh_fx_rates
    from quant.quant_engine import scan_ticker
    from risk.risk_engine import update_all_tail_risks
    from universe.reverse_dcf_engine import run_reverse_dcf

    log = _RefreshSteps()
    if ticker in profile_engine.load_blacklist():
        log.add("profile", "skipped", "blacklisted")
        return log.steps

    log.run("profile", lambda: _keyed_outcome("profile:" + ticker, lambda: profile_engine.update_single_profile(ticker), 1)[1])
    for step, outcome in fetch_single_ticker_data(ticker, waits=SINGLE_TICKER_REFRESH_WAITS).items():
        log.add(step, *outcome)

    paths = _single_ticker_paths(ticker)
    has_history = paths is not None and os.path.exists(paths[1])

    def quant_row():
        if not has_history:
            return "skipped", "no price history"
        spy_df = download_spy_benchmark()
        conn = None
        try:
            conn = get_connection()
            outcome = scan_ticker(conn.cursor(), ticker, spy_df, read_only=True)
            conn.commit()
        finally:
            if conn:
                conn.close()
        if outcome == "written":
            return "done", None
        return "skipped", "price history is a dead quote" if outcome == "dead_quote" else "too little price history"

    def analysis():
        if not has_history:
            return "skipped", "no price history"
        QuantEngine().analyze_ticker(ticker)
        return "done", None

    def fx():
        try:
            refresh_fx_rates(native_currencies([ticker]).values())
        except RuntimeError:
            return "failed", "FX rate unavailable"
        return "done", None

    def ml():
        unscored = update_daily_ml_predictions([ticker])
        if unscored is None:
            return "failed", "ML inference did not run"
        return ("skipped", "no recent feature row") if ticker in unscored else ("done", None)

    def tail_risk():
        if not has_history:
            return "skipped", "no price history"
        update_all_tail_risks([ticker])
        return "done", None

    def sentiment():
        update_all_sentiment([ticker])
        return "done", None

    def quote():
        fetched = fetch_and_save_pulse([ticker], wait_seconds=CACHE_REFRESH_AWAIT_TIMEOUT_SECONDS)
        return ("done", None) if fetched else ("skipped", "queued behind a running quote fetch")

    def news():
        return _keyed_outcome("news:" + ticker, lambda: fetch_ticker_news(ticker), 1)[1]

    def analyst_estimates():
        from data_sources import analyst
        from db.helpers import filter_equity_tickers

        if not filter_equity_tickers([ticker]):
            return "skipped", "not an equity"
        return _keyed_outcome("analyst_estimates:" + ticker, lambda: analyst.refresh_estimates(ticker), 1)[1]

    def forensic():
        return refresh_forensic_scores(ticker)

    def reverse_dcf():
        summary = run_reverse_dcf([ticker])
        return ("done", None) if summary["written"] else ("skipped", "no current fundamentals")

    for step, action in (
        ("quant_scan", quant_row), ("analysis", analysis), ("fx", fx), ("ml", ml), ("tail_risk", tail_risk),
        ("sentiment", sentiment), ("quote", quote), ("news", news), ("analyst_estimates", analyst_estimates), ("forensic", forensic),
        ("reverse_dcf", reverse_dcf),
    ):
        log.run(step, action)
    return log.steps


def fetch_and_save_single_ticker(ticker: str) -> bool:
    """Background-task entry point for a brand-new account ticker — avoids DataEngine.__init__'s
    portfolio/watchlist/account-ticker DB reads, which are irrelevant for a single fetch."""
    return DataEngine.__new__(DataEngine).fetch_and_save_data(ticker)


def _written_before_settled_close(ticker: str, written_at: Optional[float], settled_closes: Optional[dict] = None) -> bool:
    session = reported_session(ticker)
    if session is not None:
        settled_close = time_engine.last_reported_session_end_utc(*session)
    else:
        exchange = history_exchange(ticker)
        settled_close = (settled_closes or {}).get(exchange) or time_engine.last_settled_session_close_utc(exchange)
        if settled_closes is not None:
            settled_closes[exchange] = settled_close
    return written_at is None or written_at < settled_close.timestamp()


def daily_history_written_at(ticker: str) -> Optional[float]:
    """Modification time of the ticker's daily parquet; None when there is none."""
    safe_ticker = safe_ticker_filename(ticker)
    if not safe_ticker:
        return None
    try:
        return os.stat(os.path.join(HISTORICAL_DIR, f"{safe_ticker}.parquet")).st_mtime
    except FileNotFoundError:
        return None


def daily_history_is_stale(ticker: str) -> bool:
    """A missing parquet or one written before the ticker's last settled (or Yahoo-reported) session close."""
    if not safe_ticker_filename(ticker):
        return False
    return _written_before_settled_close(ticker, daily_history_written_at(ticker))


def daily_history_cache_revision(ticker: str, *, refresh_stale: bool = False, settled_closes: Optional[dict] = None):
    """`settled_closes` (exchange -> last settled close) carries one batch's calendar answers from ticker to ticker."""
    from helpers.cache_refresh_helpers import request_cache_refresh

    safe_ticker = safe_ticker_filename(ticker)
    if not safe_ticker:
        return None
    history_root = os.path.realpath(HISTORICAL_DIR)
    path = os.path.realpath(os.path.join(history_root, f"{safe_ticker}.parquet"))
    if not path.startswith(history_root + os.sep):
        return None
    try:
        state = os.stat(path)
    except FileNotFoundError:
        state = None
    # An answer held back since the last settled close would be held back again, so a read does not ask for it once more; a scheduled download does.
    asked_at = None if state is None else max(state.st_mtime, held_back_at(safe_ticker))
    if refresh_stale and _written_before_settled_close(ticker, asked_at, settled_closes) and not is_excluded_from_yahoo_fetch(ticker):
        request_cache_refresh("daily:" + ticker, lambda: fetch_daily_history(ticker, force_refresh=True))
    if state is None:
        return None
    return (path, state.st_dev, state.st_ino, state.st_size, state.st_mtime_ns, state.st_ctime_ns)


def load_or_fetch_daily_history(ticker: str, *, cache_only: bool = False, read_only: bool = False, columns: Optional[list] = None) -> Optional[pd.DataFrame]:
    """read_only returns what is on disk and never fetches or queues a refresh: for batch readers over a universe-wide ticker set, whose inputs a scheduled step refreshes. columns limits the parquet read; a fetch on a missing file still returns every column."""
    from helpers.cache_refresh_helpers import await_cache_refresh

    safe_ticker = safe_ticker_filename(ticker)
    if not safe_ticker:
        logger.error("Refusing to load history for unsafe ticker %r.", ticker)
        return None
    history_root = os.path.realpath(HISTORICAL_DIR)
    path = os.path.realpath(os.path.join(history_root, f"{safe_ticker}.parquet"))
    if not path.startswith(history_root + os.sep):
        logger.error("Refusing historical path outside cache root for ticker %r.", ticker)
        return None
    df = None
    if os.path.exists(path):
        try:
            df = pd.read_parquet(path, columns=columns)
        except Exception as e:
            logger.error("Failed to read historical parquet for %s: %s", ticker, e)
    if read_only:
        return df
    if cache_only:
        if df is None:
            from helpers.cache_refresh_helpers import request_cache_refresh
            if not is_excluded_from_yahoo_fetch(ticker):
                request_cache_refresh("daily:" + ticker, lambda: fetch_daily_history(ticker, force_refresh=True))
        else:
            daily_history_cache_revision(ticker, refresh_stale=True)
        return df
    if df is not None:
        return df
    try:
        return await_cache_refresh("daily:" + ticker, lambda: fetch_daily_history(ticker))
    except Exception as e:
        logger.error("Failed to fetch fallback history for %s: %s", ticker, e)
        return None


def load_or_fetch_intraday_history(ticker: str):
    from helpers.cache_refresh_helpers import await_cache_refresh

    safe_ticker = safe_ticker_filename(ticker)
    if not safe_ticker or is_excluded_from_yahoo_fetch(ticker):
        return None
    root = os.path.realpath(INTRADAY_DIR)
    path = os.path.realpath(os.path.join(root, f"{safe_ticker}_intraday.parquet"))
    if not path.startswith(root + os.sep):
        return None
    if ticker in get_mutual_fund_tickers([ticker]):
        return None

    def read_fresh():
        if not path.startswith(root + os.sep):
            return None
        try:
            df = pd.read_parquet(path)
            fetched_at = df.attrs.get("yahoo_fetched_at", os.path.getmtime(path))
            if not df.empty and time.time() - fetched_at < yahoo_engine._ttl("intraday", "5m"):
                return df
        except (OSError, ValueError):
            pass
        return None

    cached = read_fresh()
    if cached is not None:
        return cached

    def refresh():
        cached = read_fresh()
        if cached is not None:
            return cached
        df = yahoo_engine.get_intraday([ticker], period="1d", interval="5m").get(ticker)
        if df is None or df.empty:
            return None
        df = df.copy()
        if df.index.tz is not None:
            df.index = df.index.tz_convert(None)
        write_parquet_atomic(df, path)
        return df

    return await_cache_refresh("intraday:1d:5m:" + ticker, refresh)


_EXPECTED_YFINANCE_COLUMNS = {"Open", "High", "Low", "Close", "Volume"}

def run_yfinance_smoke_test() -> bool:
    """Writes to the notifications table on failure so it's visible in the UI, not just server logs."""
    from db.database import log_notification
    try:
        _result = yahoo_engine.get_price_history(["SPY"], period="5d", interval="1d")
        df = _result.get("SPY", pd.DataFrame())

        missing = _EXPECTED_YFINANCE_COLUMNS - set(df.columns)

        if df.empty or missing:
            problem = "empty response" if df.empty else f"missing columns: {missing}"
            msg = (
                f"yfinance schema check FAILED ({problem}). "
                "Price data may be silently corrupt — check yfinance/pandas versions."
            )
            logger.error(msg)
            log_notification("Error", msg)
            return False

        logger.info(
            'yfinance schema OK — SPY %s rows, columns: %s', len(df), sorted(df.columns.tolist())
        )
        return True

    except Exception as exc:
        msg = (
            f"yfinance smoke test raised an exception: {exc}. "
            "Data pipeline may be broken — check network and yfinance version."
        )
        logger.error(msg)
        log_notification("Error", msg)
        return False


if __name__ == "__main__":
    engine = DataEngine()
    engine.update_all_data()
