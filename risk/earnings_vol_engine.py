import time
import random
import logging
from datetime import datetime, timedelta, timezone
from math import log, sqrt
from typing import Dict, List, NamedTuple, Optional, Sequence, Tuple

import numpy as np
import pandas as pd
from scipy.optimize import brentq
from scipy.special import ndtr

from constants import EARNINGS_DRIFT_HORIZONS
from data_engine import load_or_fetch_daily_history
from db.data_source_stores import earnings_event
from db.database import get_connection, log_notification
from db.helpers import filter_equity_tickers, get_next_earnings_dates, outcome_close_on_logged_scale
from time_engine import exchange_sessions, ticker_exchange_from_suffix
from utils import trading_days_forward
from data_sources import options, provenance
from data_sources.types import Dataset, Fetched
from data_sources.yahoo_engine import yahoo_engine
from scheduling.scheduler_manifest import job_label

logger = logging.getLogger(__name__)

_MAX_SIGMA = 5.0


class StraddleQuote(NamedTuple):
    price: float
    strike: float
    open_interest: Optional[int]
    expiry: str
    source: str


def _past_earnings_dates(earnings_dates: pd.DataFrame) -> pd.DatetimeIndex:
    index = earnings_dates.index
    if index.tz is None:
        index = index.tz_localize(timezone.utc)
    return index[index < pd.Timestamp.now(tz=timezone.utc)]


def format_failure_reasons(reasons: Dict[str, str]) -> str:
    return "; ".join(f"{ticker}: {reason}" for ticker, reason in reasons.items())


def _earnings_history_gap(ticker: str) -> Tuple[str, bool]:
    """(reason, retryable): only an unanswered Yahoo call can change on a retry; a frame that holds no usable past date cannot."""
    earnings_dates = yahoo_engine.get_earnings_dates(ticker, limit=10)
    if earnings_dates is None or earnings_dates.empty:
        return "Yahoo returned no earnings dates", True
    past_dates = _past_earnings_dates(earnings_dates)
    if len(past_dates) == 0:
        return "Yahoo lists no past earnings dates", False
    return f"newest past earnings date {past_dates.max():%Y-%m-%d} has no stored price history around it", False


def _get_past_earnings_events(ticker: str, offsets: Sequence[int], max_events: int = 4) -> List[dict]:
    """Fetches the ticker's last `max_events` past earnings dates once and returns, per event,
    the pre-earnings close plus the close at each requested trading-day offset. offset<=0 counts
    backward from the pre-earnings close itself (offset 0 == the pre-earnings close); offset>=1
    counts forward, deliberately skipping the ambiguous earnings-day bar itself (mirrors the
    original pre/post 2-session-window design, which exists because Yahoo's earnings timestamp
    doesn't reliably say BMO vs AMC). `report_close` is the close of that skipped bar, and `on_report_day` is False when no stored bar carries the report date, so that bar is a neighbour. Drift and
    past moves are both computed from one call, so Yahoo is asked once per ticker."""
    events: List[dict] = []
    try:
        earnings_dates = yahoo_engine.get_earnings_dates(ticker, limit=10)
        if earnings_dates is None or earnings_dates.empty:
            return events

        past_dates = _past_earnings_dates(earnings_dates)
        if len(past_dates) == 0:
            return events

        full_hist = load_or_fetch_daily_history(ticker)
        if full_hist is None or full_hist.empty:
            return events

        for e_date in past_dates[:max_events]:
            try:
                # Wide enough to have both a pre-close and a +20-trading-day close available
                start_date = (e_date - timedelta(days=10)).strftime('%Y-%m-%d')
                end_date = (e_date + timedelta(days=35)).strftime('%Y-%m-%d')
                hist = full_hist.loc[start_date:end_date]
                if len(hist) < 2:
                    continue

                # normalize() avoids [s] vs [us] resolution conflicts; utc=True standardises both to UTC-aware midnight
                hist_dates = pd.to_datetime(hist.index, utc=True).normalize()
                target_date = pd.to_datetime(e_date, utc=True).normalize()

                time_diffs = abs(hist_dates - target_date)
                closest_idx = time_diffs.argmin()

                pre_idx = closest_idx - 1
                if pre_idx < 0:
                    continue
                pre_close = hist['Close'].iloc[pre_idx]
                if pre_close <= 0:
                    continue

                closes: Dict[int, float] = {}
                for offset in offsets:
                    pos = (pre_idx + offset) if offset <= 0 else (closest_idx + offset)
                    if 0 <= pos < len(hist):
                        closes[offset] = float(hist['Close'].iloc[pos])

                events.append({
                    "earnings_date": e_date,
                    "pre_close": float(pre_close),
                    "report_close": float(hist['Close'].iloc[closest_idx]),
                    # the report's local date: an evening report is already the next day in UTC
                    "on_report_day": hist.index[closest_idx].date() == e_date.date(),
                    "closes": closes,
                })

            except Exception as e:
                logger.debug("Could not resolve earnings event window for %s: %s", ticker, e)
                continue

    except Exception as e:
        logger.debug("Error fetching historical earnings dates for %s: %s", ticker, e)

    return events


def past_earnings_moves(ticker: str, events: List[dict], upcoming_timing: Optional[str]) -> Tuple[List[float], int]:
    """(absolute moves in percent, sessions each covers). One session (the one that reacts to the report) only when the report time of the upcoming and of every past report is known and every past report day has its own bar; otherwise two for all of them, so the moves stay comparable."""
    timings = [earnings_event(ticker, e["earnings_date"].strftime("%Y-%m-%d")).get("timing") for e in events] if upcoming_timing else []
    one_session = bool(upcoming_timing) and all(timings) and all(e["on_report_day"] for e in events)
    moves = []
    for i, event in enumerate(events):
        start, end = event["pre_close"], event["closes"].get(1)
        if one_session and timings[i] == "BMO":
            end = event["report_close"]
        elif one_session:
            start = event["report_close"]
        if end is not None and start > 0:
            moves.append(abs(end / start - 1) * 100.0)
    return moves, 1 if one_session else 2


def get_historical_earnings_drift(ticker: str, horizons: Sequence[int] = EARNINGS_DRIFT_HORIZONS) -> Dict[int, dict]:
    """{horizon_days: {"avg_pct": float|None (signed), "avg_abs_pct": float|None, "up_count": int,
    "sample_size": int}} — a horizon's stats only include past events where that offset actually
    exists in history (a very recent earnings event won't have a +20-trading-day close yet)."""
    return _drift_stats(_get_past_earnings_events(ticker, offsets=list(horizons)), horizons)


def _drift_stats(events: List[dict], horizons: Sequence[int]) -> Dict[int, dict]:
    result: Dict[int, dict] = {}
    for h in horizons:
        pct_changes = [
            (e["closes"][h] - e["pre_close"]) / e["pre_close"] * 100.0
            for e in events if h in e["closes"]
        ]
        if pct_changes:
            result[h] = {
                "avg_pct": float(np.mean(pct_changes)),
                "avg_abs_pct": float(np.mean([abs(p) for p in pct_changes])),
                "up_count": sum(1 for p in pct_changes if p > 0),
                "sample_size": len(pct_changes),
            }
        else:
            result[h] = {"avg_pct": None, "avg_abs_pct": None, "up_count": 0, "sample_size": 0}
    return result


def log_near_earnings_predictions(ticker_list: Optional[List[str]] = None, days_ahead: int = 4) -> int:
    """Self-sufficient daily step (piggybacked onto the daily overnight_quant_scan_job, not the
    up-to-14-days-early weekly earnings scan): for any tracked ticker whose earnings falls within
    the next `days_ahead` calendar days, (re-)logs a post-earnings drift prediction anchored to
    today's close. days_ahead=4 bridges a Friday run through to a Tuesday earnings date (the job
    only runs Mon-Fri). Re-running on each subsequent day before the earnings date converges the
    baseline on the actual last close before the print — see
    db_helpers.log_earnings_drift_prediction's ON-CONFLICT-DO-UPDATE guard, which stops refreshing
    once a row has begun resolving. Independent of run_earnings_vol_scan()'s cached
    earnings_volatility columns — computes its own historical drift directly."""
    from db.helpers import log_earnings_drift_prediction

    if ticker_list is None:
        from data_engine import DataEngine
        ticker_list = DataEngine().get_all_tickers()
    ticker_list = filter_equity_tickers(ticker_list)
    if not ticker_list:
        return 0

    today = datetime.now(timezone.utc)
    cutoff_date = today + timedelta(days=days_ahead)
    cached_earnings_dates = get_next_earnings_dates(ticker_list)
    now_ts = today.strftime("%Y-%m-%d %H:%M:%S")

    logged = 0
    for ticker in ticker_list:
        try:
            e_date_str = cached_earnings_dates.get(ticker, {}).get('next_earnings_date')
            if not e_date_str:
                continue
            try:
                earnings_date = datetime.strptime(e_date_str, '%Y-%m-%d').replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            if not (today <= earnings_date <= cutoff_date):
                continue

            hist = load_or_fetch_daily_history(ticker)
            if hist is None or hist.empty:
                continue
            pre_earnings_close = float(hist['Close'].iloc[-1])
            if pre_earnings_close <= 0:
                continue

            drift = get_historical_earnings_drift(ticker)
            sample_size = drift.get(EARNINGS_DRIFT_HORIZONS[0], {}).get("sample_size")
            target_dates = {h: trading_days_forward(e_date_str, h) for h in EARNINGS_DRIFT_HORIZONS}

            log_earnings_drift_prediction(
                ticker, e_date_str, now_ts, pre_earnings_close, sample_size,
                drift.get(1, {}).get("avg_pct"), target_dates.get(1),
                drift.get(5, {}).get("avg_pct"), target_dates.get(5),
                drift.get(20, {}).get("avg_pct"), target_dates.get(20),
            )
            logged += 1

        except Exception as e:
            logger.error("log_near_earnings_predictions failed for %s: %s", ticker, e)

    return logged


def backfill_earnings_drift_outcomes() -> int:
    """Resolves every earnings_drift_predictions row with at least one horizon whose target_date
    has passed, per horizon independently, via the same 'first quant_signals close on/after
    target_date' lookup used by ml.predicted_movers_engine.backfill_actual_outcomes(). Scans the
    whole unresolved set each run (catch-up discipline), not just the newest."""
    from db.helpers import batch_update_earnings_drift_actuals, get_unresolved_earnings_drift

    cutoff = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    pending = get_unresolved_earnings_drift(cutoff)
    if not pending:
        return 0

    conn = None
    payloads: List[Tuple[int, int, Optional[float], str, Optional[int]]] = []
    try:
        conn = get_connection()
        for row in pending:
            pre_close = row["pre_earnings_close"]
            for horizon in EARNINGS_DRIFT_HORIZONS:
                target_date = row.get(f"target_date_{horizon}d")
                direction_correct = row.get(f"direction_correct_{horizon}d")
                predicted_pct = row.get(f"predicted_pct_{horizon}d")
                if not target_date or direction_correct is not None or row.get(f"actual_date_{horizon}d") or predicted_pct is None:
                    continue
                if target_date > cutoff:
                    continue
                future = outcome_close_on_logged_scale(conn, row["ticker"], pre_close, row["predicted_ts"][:10], target_date)
                if not future:
                    continue
                actual_price = future["close_price"]
                actual_date = future["date"]
                if actual_price is None:
                    payloads.append((row["id"], horizon, None, actual_date, None))
                    continue
                dc = 1 if np.sign(predicted_pct) == np.sign(actual_price - pre_close) and actual_price != pre_close else 0
                payloads.append((row["id"], horizon, actual_price, actual_date, dc))
    except Exception as e:
        logger.error("backfill_earnings_drift_outcomes failed while resolving actuals: %s", e)
    finally:
        if conn:
            conn.close()

    batch_update_earnings_drift_actuals(payloads)
    return len(payloads)


def get_earnings_drift_accuracy_summary() -> dict:
    from db.helpers import get_company_names, get_earnings_drift_accuracy, get_earnings_drift_events

    data = get_earnings_drift_accuracy()
    tickers = [r["ticker"] for r in data.get("by_ticker", [])]
    names = get_company_names(tickers) if tickers else {}

    events_by_ticker: Dict[str, List[dict]] = {}
    for event in get_earnings_drift_events():
        events_by_ticker.setdefault(event["ticker"], []).append(event)

    for row in data.get("by_ticker", []):
        row["company_name"] = names.get(row["ticker"])
        row["events"] = events_by_ticker.get(row["ticker"], [])
    return data


def _lists_atm_strike(calls: pd.DataFrame, puts: pd.DataFrame, underlying_price: float) -> bool:
    """Yahoo sometimes lists the strike nearest the price for only one side; the straddle needs both."""
    strikes = pd.concat([calls['strike'], puts['strike']])
    nearest = strikes.iloc[(strikes - underlying_price).abs().argmin()]
    return bool((calls['strike'] == nearest).any() and (puts['strike'] == nearest).any())


def get_straddle_quote(ticker: str, underlying_price: float, on_or_after: str) -> Optional[StraddleQuote]:
    """The straddle at the strike nearest the price, of the first expiry on or after an ISO date."""
    try:
        chain = options.job_chain(ticker, on_or_after, lambda calls, puts: _lists_atm_strike(calls, puts, underlying_price))
        if chain is None:
            return None
        calls, puts = chain.calls, chain.puts

        atm_strike = calls.iloc[(calls['strike'] - underlying_price).abs().argsort()[:1]]['strike'].values[0]

        atm_call = calls[calls['strike'] == atm_strike].iloc[0]
        atm_put = puts[puts['strike'] == atm_strike].iloc[0]

        # STRICT LIQUIDITY REQUIREMENT: Reject lastPrice fallbacks for untradable illiquid chains
        def get_price(opt_row) -> Optional[float]:
            if opt_row['bid'] > 0 and opt_row['ask'] > 0:
                return (opt_row['bid'] + opt_row['ask']) / 2.0
            return None

        call_price = get_price(atm_call)
        put_price = get_price(atm_put)

        if call_price is None or put_price is None:
            return None

        # OI not volume as proxy (OI persists outside hours)
        open_interest = atm_call['openInterest'] + atm_put['openInterest']
        return StraddleQuote(
            float(call_price + put_price), float(atm_strike), None if pd.isna(open_interest) else int(open_interest), chain.expiry, chain.source,
        )

    except Exception as e:
        logger.debug("Error reading the straddle of %s: %s", ticker, e)
        return None


def _straddle_value(sigma: float, strike: float) -> float:
    """Black-Scholes call plus put for a share price of 1 without interest; `sigma` is the standard deviation to expiry. At strike 1 it is the average absolute move."""
    d1 = sigma / 2 - log(strike) / sigma
    return float((2 * ndtr(d1) - 1) - strike * (2 * ndtr(d1 - sigma) - 1))


def straddle_sigma(price: float, strike: float) -> Optional[float]:
    """The standard deviation to expiry that a straddle price implies, price and strike as fractions of the share price; None when no value fits. Solved, because dividing by 0.8 overstates it when the strike is off the price."""
    low = 1e-4
    if not _straddle_value(low, strike) < price < _straddle_value(_MAX_SIGMA, strike):
        return None
    return float(brentq(lambda sigma: _straddle_value(sigma, strike) - price, low, _MAX_SIGMA))


def isolated_move_pct(sigma: float, daily_vol: float, sessions_to_expiry: int, move_sessions: int) -> Optional[float]:
    """The average absolute move in percent the options price in over `move_sessions` sessions around the report, ordinary days up to expiry taken out; None when nothing beyond ordinary days is left."""
    event_variance = sigma ** 2 - daily_vol ** 2 * (sessions_to_expiry - 1)
    if event_variance <= daily_vol ** 2:
        return None
    return _straddle_value(sqrt(event_variance + daily_vol ** 2 * (move_sessions - 1)), 1.0) * 100.0


def _reaction_session(exchange: str, report_date: str, timing: Optional[str]) -> str:
    """The last session that can hold the first reaction to a report: its own day before the open, the next session after the close or at an unknown time."""
    day = datetime.strptime(report_date, "%Y-%m-%d").date()
    sessions = exchange_sessions(exchange, day, day + timedelta(days=14))
    if timing == "BMO":
        return sessions[0].isoformat()
    return next(s for s in sessions if s > day).isoformat()


def implied_earnings_move(ticker: str, underlying_price: float, price_date, daily_vol: float, report_date: str, timing: Optional[str], move_sessions: int) -> Tuple[Optional[float], Optional[str], Optional[StraddleQuote]]:
    """(isolated implied move in percent, reason key when it is None, the quote used)."""
    exchange = ticker_exchange_from_suffix(ticker)
    # today's bar may still be missing; an older price would set a live option quote against a past share price
    if len(exchange_sessions(exchange, price_date + timedelta(days=1), datetime.now(timezone.utc).date())) > 1:
        return None, "stale_price", None
    quote = get_straddle_quote(ticker, underlying_price, _reaction_session(exchange, report_date, timing))
    if quote is None:
        return None, "no_quote", None
    sigma = straddle_sigma(quote.price / underlying_price, quote.strike / underlying_price)
    if sigma is None:
        return None, "unusable_price", quote
    sessions = len(exchange_sessions(exchange, price_date + timedelta(days=1), datetime.strptime(quote.expiry, "%Y-%m-%d").date()))
    move = isolated_move_pct(sigma, daily_vol, sessions, move_sessions)
    return move, None if move is not None else "no_extra_move", quote


def run_earnings_vol_scan(ticker_list: List[str]) -> Dict[str, str]:
    """{ticker: reason} for tickers due within 14 days that failed in a way a retry can fix; a ticker Yahoo answered with no usable earnings history still gets a row without drift or past moves and is only logged."""
    ticker_list = filter_equity_tickers(ticker_list)
    total_tickers = len(ticker_list)
    if not ticker_list:
        logger.warning("Ticker list is empty. Aborting scan.")
        return {}

    failed_tickers: Dict[str, str] = {}
    unusable_tickers: Dict[str, str] = {}

    logger.info("Starting earnings volatility scan for %d assets...", total_tickers)
    log_notification("Info", f"{job_label('weekend_earnings_vol_scan_job')} initiated for {total_tickers} assets.")

    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()

        today = datetime.now(timezone.utc)
        cutoff_date = today + timedelta(days=14)

        cached_earnings_dates = get_next_earnings_dates(ticker_list)

        for i, ticker in enumerate(ticker_list):
            try:
                e_date_str = cached_earnings_dates.get(ticker, {}).get('next_earnings_date')
                if not e_date_str:
                    continue

                try:
                    earnings_date = datetime.strptime(e_date_str, '%Y-%m-%d').replace(tzinfo=timezone.utc)
                except ValueError:
                    continue

                if not (today <= earnings_date <= cutoff_date):
                    continue

                logger.info("Analyzing %s (Earnings Date: %s)...", ticker, e_date_str)

                hist = load_or_fetch_daily_history(ticker)
                hist = hist.tail(30) if hist is not None else pd.DataFrame()

                if hist.empty or len(hist) < 20:
                    logger.warning("Insufficient underlying price data available for %s. Skipping.", ticker)
                    failed_tickers[ticker] = f"fewer than 20 daily bars of price history ({len(hist)})"
                    continue

                underlying_price = hist['Close'].iloc[-1]

                hist = hist.copy()
                hist['Returns'] = np.log(hist['Close'] / hist['Close'].shift(1))
                daily_vol = float(hist['Returns'].std())

                if pd.isna(daily_vol) or daily_vol == 0:
                    failed_tickers[ticker] = "price history has no measurable volatility"
                    continue

                events = _get_past_earnings_events(ticker, offsets=list(EARNINGS_DRIFT_HORIZONS))
                drift = _drift_stats(events, EARNINGS_DRIFT_HORIZONS)
                timing = earnings_event(ticker, e_date_str).get("timing")
                past_moves, move_sessions = past_earnings_moves(ticker, events, timing)

                if not past_moves:
                    reason, retryable = _earnings_history_gap(ticker)
                    if retryable:
                        failed_tickers[ticker] = reason
                        continue
                    unusable_tickers[ticker] = reason

                implied_move, implied_reason, quote = implied_earnings_move(
                    ticker, float(underlying_price), hist.index[-1].date(), daily_vol, e_date_str, timing, move_sessions,
                )

                last_updated = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

                cursor.execute('''
                    INSERT OR REPLACE INTO earnings_volatility
                    (ticker, next_earnings_date, implied_move_pct, implied_move_reason, past_move_min_pct, past_move_max_pct, past_move_count, move_sessions,
                     options_volume, last_updated,
                     drift_avg_pct_1d, drift_up_count_1d, drift_sample_size_1d,
                     drift_avg_pct_5d, drift_up_count_5d, drift_sample_size_5d,
                     drift_avg_pct_20d, drift_up_count_20d, drift_sample_size_20d)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', (
                    ticker,
                    e_date_str,
                    round(implied_move, 2) if implied_move is not None else None,
                    implied_reason,
                    round(min(past_moves), 2) if past_moves else None,
                    round(max(past_moves), 2) if past_moves else None,
                    len(past_moves),
                    move_sessions,
                    quote.open_interest if quote else None,
                    last_updated,
                    round(drift[1]["avg_pct"], 2) if drift[1]["avg_pct"] is not None else None,
                    drift[1]["up_count"], drift[1]["sample_size"],
                    round(drift[5]["avg_pct"], 2) if drift[5]["avg_pct"] is not None else None,
                    drift[5]["up_count"], drift[5]["sample_size"],
                    round(drift[20]["avg_pct"], 2) if drift[20]["avg_pct"] is not None else None,
                    drift[20]["up_count"], drift[20]["sample_size"],
                ))

                source, fetched_at = quote.source if quote else provenance.YAHOO, time.time()
                provenance.record(conn, Dataset.OPTIONS_CHAIN, ticker, {
                    "implied_move_pct": Fetched(value=implied_move, source=source, fetched_at=fetched_at),
                    "options_volume": Fetched(value=quote.open_interest if quote else None, source=source, fetched_at=fetched_at),
                })

                if quote or drift[5]["avg_pct"] is not None:
                    # a later run of the same day without a quote must not erase the stored straddle inputs
                    keep = "excluded.straddle_price IS NULL AND straddle_price IS NOT NULL"
                    inputs = ("earnings_date", "underlying_price", "strike", "straddle_price", "options_expiry")
                    updates = ", ".join(f"{column} = CASE WHEN {keep} THEN {column} ELSE excluded.{column} END" for column in inputs)
                    cursor.execute(f'''
                        INSERT INTO earnings_volatility_history
                        (ticker, scan_date, drift_avg_pct_5d, earnings_date, underlying_price, strike, straddle_price, options_expiry)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(ticker, scan_date) DO UPDATE SET drift_avg_pct_5d = excluded.drift_avg_pct_5d, {updates}
                    ''', (
                        ticker,
                        today.strftime("%Y-%m-%d"),
                        round(drift[5]["avg_pct"], 2) if drift[5]["avg_pct"] is not None else None,
                        e_date_str,
                        float(underlying_price),
                        quote.strike if quote else None,
                        quote.price if quote else None,
                        quote.expiry if quote else None,
                    ))
                conn.commit()

                logger.info("[%s] Implied move: %s | Past moves: %s over %d session(s)",
                            ticker,
                            f"{implied_move:.2f}%" if implied_move is not None else f"none ({implied_reason})",
                            f"{min(past_moves):.2f}% to {max(past_moves):.2f}% ({len(past_moves)} reports)" if past_moves else "none",
                            move_sessions)

            except Exception as e:
                logger.error("Error analyzing %s: %s", ticker, e)
                failed_tickers[ticker] = f"{type(e).__name__} while analysing"
                conn.rollback()
            finally:
                # Wider, randomised gap between tickers — Yahoo's guce.yahoo.com consent gate has
                # been observed intermittently refusing connections mid-scan when this ran too
                # tight a cadence across 100+ sequential tickers (each doing 2-3 Yahoo calls).
                time.sleep(random.uniform(2.5, 5.0))

            processed = i + 1
            if total_tickers >= 4 and processed % max(1, total_tickers // 4) == 0 and processed < total_tickers:
                pct = int((processed / total_tickers) * 100)
                log_notification("Info", f"{job_label('weekend_earnings_vol_scan_job')} Progress: {pct}% ({processed}/{total_tickers} tickers evaluated).")

        if unusable_tickers:
            logger.info("Earnings volatility scan: %d ticker(s) have no usable earnings history and are not retried: %s",
                        len(unusable_tickers), format_failure_reasons(unusable_tickers))
        if failed_tickers:
            logger.warning("Earnings volatility scan: %d ticker(s) failed and may need a retry: %s",
                           len(failed_tickers), format_failure_reasons(failed_tickers))
        logger.info("Earnings volatility options scan complete.")
        log_notification("Success", f"{job_label('weekend_earnings_vol_scan_job')} completed successfully across {total_tickers} tracked assets.")

    except Exception as e:
        logger.error("Fatal error during Earnings Scan: %s", e)
        log_notification("Error", f"{job_label('weekend_earnings_vol_scan_job')} failed with a fatal error: {str(e)}")
    finally:
        if conn:
            conn.close()

    return failed_tickers

if __name__ == "__main__":
    # Standalone execution logic for testing
    test_tickers = ["AAPL", "NVDA", "MSFT", "TSLA"]
    run_earnings_vol_scan(test_tickers)
