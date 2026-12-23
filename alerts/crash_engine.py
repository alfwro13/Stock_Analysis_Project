from __future__ import annotations

import statistics
from datetime import datetime, timedelta, timezone
from typing import Any
import logging
from functools import partial

import pandas as pd
import ta

from utils import clamp_beta
from data_sources.yahoo_engine import yahoo_engine, news_item_published_at, news_item_text
from data_sources.yahoo_transport import yahoo_rate_limited
from db.database import get_ticker_registry_row_by_exchange
from markets import market_pulse
from helpers.price_history_helpers import dividend_adjusted, pct_from_anchor, pending_dividend_adjustment, previous_settled_close
from markets import market_session_helpers
from markets import markets_engine

logger = logging.getLogger(__name__)
# GUI name: "Crash & Moonshot Alerts". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.

_SELLOFF_PCT = -1.5
_FLAT_OPEN_PCT = 0.05
CRASH_TRIGGER_KINDS = ("session_crash", "multi_day_bleed", "below_sma", "atr_floor")


class CrashEngine:
    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config
        self.crash_cfg = self.config.get("NOTIFICATIONS", {}).get("CRASH_ALERTS", {})
        self.drop_percent = float(self.crash_cfg.get("DROP_PERCENT", 5.0))
        self.drop_days = int(self.crash_cfg.get("DROP_DAYS", 3))
        self.sma_length = int(self.crash_cfg.get("SMA_LENGTH", 10))
        self.sma_gap_percent = float(self.crash_cfg.get("SMA_GAP_PERCENT", 2.0))
        self.session_crash_threshold = float(
            self.crash_cfg.get("SESSION_CRASH_THRESHOLD", self.crash_cfg.get("FLASH_CRASH_THRESHOLD", 3.0))
        )
        # Injected by the orchestrator once per run to avoid a per-crash SPY HTTP call
        self.spy_change_pct: float | None = None
        # Injected by the orchestrator: {registry_ticker: intraday_change_pct} for any
        # non-US benchmark resolved from an ETF's cached holdings this scan cycle.
        self.benchmark_changes: dict[str, float] = {}
        # Injected by the orchestrator: {peer_group: {ticker: session_change_pct}} for the tickers scanned this cycle.
        self.peer_changes: dict[str, dict[str, float]] = {}
        # Ceiling applied AFTER beta scaling so high-beta names can't widen the AI Volatility Defense cap back out.
        self.ai_threshold_cap: float | None = None

    def _fetch_live_change_pct(self, ticker: str, exchange: str | None) -> float | None:
        if exchange and not market_session_helpers.is_exchange_open(exchange):
            return None
        if yahoo_rate_limited():
            return None
        try:
            _result = yahoo_engine.get_intraday([ticker], period="1d", interval="5m")
            data = _result.get(ticker)
            if data is not None and len(data) >= 2:
                prev_close = previous_settled_close(ticker, data.index[-1].date())
                return pct_from_anchor(float(data['Close'].iloc[-1]), prev_close)
        except Exception as e:
            logger.warning("Failed to fetch benchmark context (%s): %s", ticker, e)
        return None

    def _fetch_market_context(self) -> float | None:
        return self._fetch_live_change_pct("SPY", "NYSE")

    def _peer_context(self, ticker: str, asset_meta: dict[str, Any]) -> tuple[str | None, bool | None]:
        """(sentence, sector_selloff) from the other scanned holdings of the same industry (sector when the industry is unknown); (None, None) below two peers with a live change."""
        group = asset_meta.get('peer_group')
        peers = {t: pct for t, pct in self.peer_changes.get(group, {}).items() if t != ticker} if group else {}
        if len(peers) < 2:
            return None, None
        median = statistics.median(peers.values())
        down = sum(1 for pct in peers.values() if pct < 0)
        sentence = f"{down} of {len(peers)} other {group} holdings are also down this session (median {median:+.2f}%)."
        return sentence, median <= _SELLOFF_PCT

    def _resolve_benchmark_change(
        self, benchmark_row: dict[str, Any], live_ticker: str | None = None
    ) -> tuple[float | None, bool]:
        """(change_pct, is_live) for a registry benchmark. Prefers a live intraday figure
        (orchestrator-injected, then a direct fetch while the exchange is open); falls back to
        market_pulse_cache's last-known change_pct — the same figure the Markets page tiles
        show — which persists after that exchange closes, so a benchmark whose market has
        already finished its session still has real context instead of "unavailable"."""
        bench_ticker = benchmark_row['ticker']
        lookup_ticker = live_ticker or bench_ticker
        injected = self.benchmark_changes.get(lookup_ticker)
        if injected is not None:
            return injected, True
        # _fetch_live_change_pct already no-ops when the exchange is shut, so no separate gate
        # is needed here — it either returns a live figure or None, cleanly falling through.
        live = self._fetch_live_change_pct(lookup_ticker, benchmark_row.get('exchange'))
        if live is not None:
            return live, True
        return market_pulse.get_cached_change_pct(bench_ticker), False

    def _generate_context_report(
        self,
        ticker: str,
        drop_pct: float,
        df_combined: pd.DataFrame,
        asset_meta: dict[str, Any],
        df_hist: pd.DataFrame | None = None,
        session_volume: float | None = None,
        projected_volume: float | None = None,
    ) -> str:
        report = []
        company_name = asset_meta.get('company_name', ticker)

        is_etf = asset_meta.get('quote_type') == 'ETF'
        benchmark_row = markets_engine.resolve_etf_benchmark(asset_meta)
        # A non-ETF always compares against the S&P 500 via the registry's own NYSE row (^GSPC),
        # so this is one code path rather than a separate SPY-specific branch.
        live_ticker = None
        if benchmark_row is None and not is_etf:
            benchmark_row = get_ticker_registry_row_by_exchange("NYSE")
            live_ticker = "SPY"  # already bulk-fetched every cycle; ^GSPC is not

        peer_note, sector_selloff = self._peer_context(ticker, asset_meta)

        if is_etf and benchmark_row is None:
            # No index named in the ETF's full name and none resolvable from its cached holdings:
            # omit the sentence rather than default to a misleading S&P 500 comparison.
            pass
        elif benchmark_row is not None:
            bench_name = benchmark_row['display_name']
            bench_drop, is_live = self._resolve_benchmark_change(benchmark_row, live_ticker=live_ticker)
            tracks_phrase = "the market it tracks" if is_etf else "the broader market"
            label = bench_name if is_live else f"{bench_name}, last session"

            if bench_drop is None:
                report.append(f"No recent {bench_name} data is available for benchmark context on this alert.")
            elif bench_drop <= _SELLOFF_PCT:
                report.append(f"{tracks_phrase.capitalize()} is currently experiencing a heavy sell-off ({label}: {bench_drop:.2f}%). The weakness in {company_name} is likely being amplified by macro-economic panic rather than purely isolated issues.")
            elif bench_drop >= 0:
                flat = f"While {company_name} is crashing, {tracks_phrase} remains green/flat ({label}: {bench_drop:.2f}%)"
                if sector_selloff:
                    report.append(f"{flat}, but the weakness is shared across its peers rather than isolated to {company_name}.")
                elif sector_selloff is None:
                    report.append(f"{flat}; no peer data is available to tell whether this is isolated to {company_name} or sector-wide.")
                else:
                    report.append(f"This appears to be an isolated (idiosyncratic) event. {flat}.")
            else:
                report.append(f"{tracks_phrase.capitalize()} is slightly weak ({label}: {bench_drop:.2f}%), but {company_name} is significantly underperforming the baseline.")

        if peer_note:
            report.append(peer_note)

        try:
            if projected_volume is not None and session_volume is not None and df_hist is not None and 'Volume' in df_hist.columns:
                completed_vol = df_hist['Volume'].dropna()
                avg_vol = completed_vol[completed_vol.index < df_combined.index[-1].normalize()].tail(20).mean()
                if not pd.isna(avg_vol) and avg_vol > 0:
                    if projected_volume > (avg_vol * 1.5):
                        report.append(f"Selling pressure is severe. Volume so far today is {session_volume:,.0f}, on pace for about {projected_volume:,.0f} over the full session against a 20-day average of {avg_vol:,.0f}. This indicates heavy institutional distribution.")
                    else:
                        report.append("Interestingly, this price drop is occurring on relatively low/average volume so far today, suggesting a lack of liquidity or an absence of buyers rather than aggressive institutional dumping.")
        except Exception as e:
            logger.warning("Volume anomaly check failed for %s: %s", ticker, e)

        # Use settled bars only for SMA; the live tick is a partially-formed bar.
        df_settled = df_combined.iloc[:-1]
        latest_price = df_combined['Close'].iloc[-1]
        prev_settled_close = df_settled['Close'].iloc[-1]
        try:
            sma50 = ta.trend.SMAIndicator(close=df_settled['Close'], window=50).sma_indicator().iloc[-1]
            if latest_price < sma50 and prev_settled_close >= sma50:
                report.append("Technical damage is notable: the stock just sliced violently through its 50-day moving average, a key institutional support level.")
        except Exception as e:
            logger.warning("Technical damage assessment failed for %s: %s", ticker, e)

        # A Yahoo pause would hold back every alert of the scan for about a minute, so the alert goes out without headlines.
        try:
            news = None if yahoo_rate_limited() else yahoo_engine.get_news(ticker)
            if news:
                # Sort newest-first after parsing; news[:3] could otherwise be stale while breaking news sits at position 4+.
                parsed: list[tuple[datetime, str, str]] = []
                for item in news:
                    headline, _, publisher = news_item_text(item)
                    published_ts = news_item_published_at(item)
                    if published_ts:
                        parsed.append((datetime.fromtimestamp(published_ts, tz=timezone.utc), publisher, headline))

                cutoff = datetime.now(timezone.utc) - timedelta(days=2)
                recent = sorted(
                    (entry for entry in parsed if entry[0] >= cutoff),
                    key=lambda x: x[0],
                    reverse=True,
                )[:3]

                if recent:
                    report.append("\n**Potential Catalysts / Recent Headlines:**")
                    for pub_time, publisher, headline in recent:
                        source = f"*{publisher}:* " if publisher else ""
                        report.append(f"- {source}{headline}")
        except Exception as e:
            logger.warning("Catalyst extraction failed for %s: %s", ticker, e)
            report.append("\n**Catalysts:** No major breaking news headlines found on Yahoo Finance within the last 48 hours.")

        return "\n".join(report)

    def evaluate(
        self,
        ticker: str,
        current_price: float,
        df_combined: pd.DataFrame,
        asset_meta: dict[str, Any],
        df_hist: pd.DataFrame | None = None,
        session_open: float | None = None,
        session_volume: float | None = None,
        projected_volume: float | None = None,
    ) -> dict[str, Any] | None:
        """The trigger, or None. `context` builds the crash analysis and may call Yahoo, so the caller runs it through add_context() only for an alert that passed the gate."""
        # df_combined contract: 'Close' column only (df_hist[['Close']] + live tick). Adding OHLCV here requires updating alerts/intraday_orchestrator.py too.
        if df_hist is not None:
            df_combined = dividend_adjusted(df_combined, pending_dividend_adjustment(ticker, df_hist, df_combined.index[-1].date()))
        # Exclude the live tick from indicator calculations — partially-formed bar skews trend signals on volatile open days.
        df_settled = df_combined.iloc[:-1]

        if df_settled.empty or len(df_settled) < self.sma_length:
            return None

        prev_close = df_settled['Close'].iloc[-1]
        if not prev_close:
            logger.debug("Non-positive prev_close for %s; skipping.", ticker)
            return None

        # Beta-scale all thresholds (clamped to [0.5, 2.0]) so high-beta names need a bigger move and low-beta names trip earlier.
        beta = clamp_beta(asset_meta.get('beta'))
        adj_session_threshold = self.session_crash_threshold * beta
        # Cap AFTER beta scaling so high-beta names cannot widen the AI Volatility Defense back out.
        if self.ai_threshold_cap is not None:
            adj_session_threshold = min(adj_session_threshold, self.ai_threshold_cap)
        adj_drop_percent      = self.drop_percent            * beta
        adj_sma_gap_percent   = self.sma_gap_percent         * beta

        intraday_drop_pct = ((current_price - prev_close) / prev_close) * 100.0

        # Gap & Crash: opened down AND still below open. Gap & Recovery: opened down but since recovered. Without session_open, fall back to prev_close comparison.
        since_open_pct: float | None = None
        gap_pct: float | None = None
        if session_open is not None and session_open > 0:
            gap_pct = ((session_open - prev_close) / prev_close) * 100.0
            since_open_pct = ((current_price - session_open) / session_open) * 100.0
            is_session_crash = intraday_drop_pct <= -adj_session_threshold and since_open_pct <= 0
        else:
            is_session_crash = intraday_drop_pct <= -adj_session_threshold

        lookback_idx = -(self.drop_days + 1)
        if abs(lookback_idx) > len(df_settled):
            logger.debug(
                "Insufficient history for %s: need %d settled bars, have %d. Skipping trend-bleed check.",
                ticker, self.drop_days + 1, len(df_settled),
            )
            return None

        past_price = df_settled['Close'].iloc[lookback_idx]
        if not past_price:
            logger.debug("Non-positive past_price for %s; skipping.", ticker)
            return None
        price_drop_pct = ((current_price - past_price) / past_price) * 100.0

        sma_series = ta.trend.SMAIndicator(close=df_settled['Close'], window=self.sma_length).sma_indicator()
        latest_sma = sma_series.iloc[-1]
        below_sma_pct = ((latest_sma - current_price) / latest_sma) * 100.0 if latest_sma else 0.0

        is_dropping_fast = price_drop_pct <= -adj_drop_percent
        is_breaking_sma = below_sma_pct >= adj_sma_gap_percent
        
        atr_stop = asset_meta.get('atr_stop_loss')
        atr_last_updated = asset_meta.get('atr_last_updated')
        atr_is_fresh = False
        if atr_last_updated is not None:
            try:
                updated_dt = pd.to_datetime(atr_last_updated, utc=True)
                now_utc = datetime.now(timezone.utc)
                atr_is_fresh = (now_utc - updated_dt.to_pydatetime()) <= timedelta(days=3)
            except Exception:
                logger.debug("Could not parse ATR last_updated timestamp '%s', treating as stale", atr_last_updated)
        is_below_atr = atr_stop is not None and atr_is_fresh and (0 < current_price < atr_stop)

        if is_session_crash or (is_dropping_fast and is_breaking_sma) or is_below_atr:
            reason = []
            kinds = []

            if is_session_crash:
                kinds.append("session_crash")
                if gap_pct is not None and since_open_pct is not None:
                    if abs(gap_pct) < _FLAT_OPEN_PCT:
                        opening = "Opened flat"
                    else:
                        opening = f"Gapped {'up' if gap_pct > 0 else 'down'} {abs(gap_pct):.2f}% at open"
                    reason.append(
                        f"SESSION CRASH: {opening} and "
                        f"continuing lower ({abs(since_open_pct):.2f}% since open, "
                        f"{abs(intraday_drop_pct):.2f}% vs. prev close)."
                    )
                else:
                    reason.append(f"SESSION CRASH / GAP DOWN: Dropped {abs(intraday_drop_pct):.2f}% today.")

            if is_dropping_fast and not is_session_crash:
                kinds.append("multi_day_bleed")
                reason.append(f"Multi-Day Bleed: Dropped {abs(price_drop_pct):.2f}% in {self.drop_days}d")
            if is_breaking_sma and not is_session_crash:
                kinds.append("below_sma")
                reason.append(f"Fell {below_sma_pct:.2f}% below {self.sma_length}d SMA")
            if is_below_atr:
                kinds.append("atr_floor")
                reason.append(f"Price ({current_price:.2f}) broke Quantamental ATR floor ({atr_stop:.2f})")
            
            return {
                'price': current_price,
                'reason': " | ".join(reason),
                'kinds': kinds,
                # Every trigger type (multi-day bleed, ATR floor break) gets the same benchmark/volume/news context, not just a same-day gap.
                'context': partial(
                    self._generate_context_report,
                    ticker, intraday_drop_pct, df_combined, asset_meta, df_hist, session_volume, projected_volume,
                ),
            }
            
        return None

    @staticmethod
    def add_context(alert: dict[str, Any]) -> None:
        report = alert.pop('context')()
        if report:
            alert['reason'] += f"\n\n**🔍 Crash Analysis:**\n{report}"