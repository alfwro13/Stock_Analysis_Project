"""Brings stored quant_signals rows back onto the price scale of the history file after a split or quote-unit change."""
import logging
import math
from bisect import bisect_left
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

from constants import PRICE_STEP_RATIO
from data_engine import load_or_fetch_daily_history
from db.database import get_connection, stamp_scores_from_history
from ml.anomaly_engine import forget_newest_days
from ml.ml_backfill_engine import QUANT_FLAG_COLUMNS, QUANT_HISTORY_UPSERT, download_spy_benchmark, quant_history_records, usable_bars
from quant.indicators import MOMENTUM_LOOKBACK_BARS, QUANT_HISTORY_COLUMNS, compute_quant_indicator_frame
from reports.reports_engine import mark_quant_signals_written

logger = logging.getLogger(__name__)

RECENT_STEP_DAYS = 14
FULL_SWEEP_DAYS = 7
FULL_SWEEP_MAX_FAILED_NIGHTS = 3
FULL_SWEEP_SCAN_TYPE = 'price_scale_sweep'

# The margin keeps an exact 6:5 split, whose logarithms round either way, a step.
_STEP_LOG = math.log(PRICE_STEP_RATIO) * (1 - 1e-9)

_MOMENTUM_LOOKBACKS = {"mom_1m": 21, "mom_3m": 63, "mom_6m": 126}
# Earlier bars each value reaches back to. ta returns 0 or a start-weighted value on the first bars of an exponential average, so those columns wait for 100 bars.
_LOOK_BACKS = {
    **_MOMENTUM_LOOKBACKS, "sma_50": 49, "sma_200": 199, "week52_pct": 251, "mom_12m_skip1m": MOMENTUM_LOOKBACK_BARS,
    "hist_vol_20": 20, "rel_strength_5d": 5, "rel_strength_20d": 20, "volume_surge": 19,
    **dict.fromkeys(("rsi_14", "macd", "macd_signal", "macd_hist", "atr_pct", "bullish_cross"), 100),
}
_PRICE_LEVELS = (
    "sma_50", "sma_200", "macd", "macd_signal", "macd_hist", "price_q10", "price_q50", "price_q90",
    "vp_poc", "vp_val", "vp_vah", "vp_entry_zone", "vp_exit_zone",
)
_COMPUTED_COLUMNS = ("close_price", "volume", *QUANT_HISTORY_COLUMNS, "week52_pct")


def _closes_by_day(bars: pd.DataFrame) -> Dict[str, float]:
    return {day: close for day, close in zip(bars.index.strftime("%Y-%m-%d").tolist(), bars["Close"].tolist()) if close > 0}


def _false_steps(stored: List[Tuple[str, float]], closes: Dict[str, float]) -> Optional[List[str]]:
    """Days on which the stored closes change scale against the file's; None when the file itself moves as much as the stored closes on one of them, so the file may be the wrong side."""
    steps = []
    previous = None
    for day, close in stored:
        file_close = closes.get(day)
        if file_close is None:
            continue
        if previous:
            stored_move, file_move = math.log(close / previous[0]), math.log(file_close / previous[1])
            if abs(stored_move - file_move) >= _STEP_LOG:
                if abs(file_move) >= abs(stored_move):
                    return None
                steps.append(day)
        previous = (close, file_close)
    return steps


def _differs(stored: Any, value: Any) -> bool:
    if stored is None or value is None:
        return stored is not value
    return not math.isclose(stored, value, rel_tol=1e-9)


def _on_scale(row: Any, new_close: float) -> Dict[str, Any]:
    factor = new_close / row["close_price"]
    return {"close_price": new_close, **{column: row[column] * factor for column in _PRICE_LEVELS if row[column] is not None}}


def _contradicts(row: Any, indicators: pd.Series, column: str) -> bool:
    return not 1 / PRICE_STEP_RATIO < (1 + row[column]) / (1 + indicators[column]) < PRICE_STEP_RATIO


def _crossed(column: str, bars_since_step: int) -> bool:
    # mom_12m_skip1m compares two closes, the newer one 21 bars back: a later step leaves both on one scale.
    newest_used = _MOMENTUM_LOOKBACKS["mom_1m"] if column == "mom_12m_skip1m" else 0
    return newest_used <= bars_since_step < _LOOK_BACKS[column]


def _bars_since_mixed_steps(rows: List[Any], days: List[str], frame: pd.DataFrame, steps: List[str]) -> Dict[str, List[int]]:
    """Per stored day, how many bars ago the steps lie that its look-backs crossed on two scales: the momentum of the nearest row that spans a step tells, because rows stored after the file was adjusted are right."""
    position = {day: at for at, day in enumerate(days)}
    covered = [row for row in rows if row["date"] in position]
    since: Dict[str, List[int]] = {}
    for day in steps:
        step = position[day]
        evidence = []
        for row in covered:
            at = position[row["date"]]
            spanning = [column for column, bars in _MOMENTUM_LOOKBACKS.items()
                        if at - bars < step <= at and row[column] is not None and pd.notna(frame[column].iat[at])]
            if spanning:
                evidence.append((at, any(_contradicts(row, frame.iloc[at], column) for column in spanning)))
        if not evidence:
            continue
        before, after = [next(row["close_price"] for row in side if test(row["date"])) for side, test in
                         ((reversed(covered), lambda other: other < day), (covered, lambda other: other == day))]
        for row in rows:
            at = position.get(row["date"])
            if at is None:
                at = bisect_left(days, row["date"])
                # No bar between this day and the step: its own close tells on which side of it the day lies.
                if at == step and abs(math.log(row["close_price"] / after)) >= abs(math.log(row["close_price"] / before)):
                    continue
            if step <= at < step + MOMENTUM_LOOKBACK_BARS and min(evidence, key=lambda seen: abs(seen[0] - at))[1]:
                since.setdefault(row["date"], []).append(at - step)
    return since


def _emptied(bars_since: List[int]) -> Dict[str, None]:
    return {column: None for column in _LOOK_BACKS if any(_crossed(column, bars) for bars in bars_since)}


def _partly_computed(row: Any, earlier_bars: int, bar: pd.Series, indicators: pd.Series, bars_since: List[int]) -> Dict[str, Any]:
    """Values of a row whose look-back reaches past the file's first bar: each indicator with a full window comes from the file, the others follow the close, or are emptied when they span two scales."""
    computed = {
        column: int(indicators[column]) if column in QUANT_FLAG_COLUMNS else float(indicators[column])
        for column, bars in _LOOK_BACKS.items() if earlier_bars >= bars and pd.notna(indicators[column])
    }
    # A momentum can also be false without a step in the closes, when only those were corrected; it then lies at least this many bars back.
    unexplained = [bars for column, bars in (("mom_1m", 0), ("mom_3m", 21), ("mom_6m", 63))
                   if column in computed and row[column] is not None and _contradicts(row, indicators, column)][:1]
    return {**_on_scale(row, float(bar["Close"])), "volume": int(bar["Volume"]), **_emptied(bars_since + unexplained), **computed}


def _factors_without_bar(rows: List[Any], covered: List[Any], rewritten: Dict[str, Tuple[float, float]], last_day: str) -> Dict[str, Tuple[float, float]]:
    """(price, volume) factor of each stored day the file has no bar for, mostly those before its first bar: outward from a rewritten row, one day at a time, while the stored close lies nearer to its neighbour's old close than to its new one."""
    covered_days = [row["date"] for row in covered]
    on_file = set(covered_days)
    gaps: Dict[int, List[Any]] = {}
    for row in rows:
        if row["date"] not in on_file and row["date"] <= last_day:
            gaps.setdefault(bisect_left(covered_days, row["date"]), []).append(row)
    factors: Dict[str, Tuple[float, float]] = {}
    for at, gap in gaps.items():
        for edge, outward in ((covered[at - 1:at], gap), (covered[at:at + 1], gap[::-1])):
            if not edge or edge[0]["date"] not in rewritten:
                continue
            factor, inner_close = rewritten[edge[0]["date"]], edge[0]["close_price"]
            for row in outward:
                move = math.log(row["close_price"] / inner_close)
                if row["date"] in factors or abs(move) >= abs(move - math.log(factor[0])):
                    break
                factors[row["date"]], inner_close = factor, row["close_price"]
    return factors


def _volume_factor(old_close: float, new_close: float, old_volume: Optional[int], new_volume: int) -> float:
    """A split changes the volume against the close; a unit change leaves it. 1 when the two cannot be told apart."""
    if not old_volume or not new_volume:
        return 1.0
    price_move, volume_move = math.log(new_close / old_close), math.log(new_volume / old_volume)
    is_split = abs(price_move) >= _STEP_LOG and abs(volume_move + price_move) < abs(price_move) / 4
    return new_volume / old_volume if is_split else 1.0


def _repair_ticker(conn: Any, ticker: str, history: pd.DataFrame, spy: pd.DataFrame) -> Optional[bool]:
    """Updates stored rows only; True when a value changed, None when the ticker is left alone."""
    bars = usable_bars(history)
    closes = _closes_by_day(bars)
    rows = conn.execute("SELECT * FROM quant_signals WHERE ticker = ? AND close_price > 0 ORDER BY date", (ticker,)).fetchall()
    steps = _false_steps([(row["date"], row["close_price"]) for row in rows], closes)
    if not steps:
        return None if steps is None else False

    days = bars.index.strftime("%Y-%m-%d").tolist()
    position = {day: i for i, day in enumerate(days)}
    covered = [row for row in rows if row["date"] in closes]
    # Half a step: at each step one side is at least that far off, and no step remains where the rewritten rows begin.
    off_scale = [position[row["date"]] for row in covered if abs(math.log(row["close_price"] / closes[row["date"]])) >= _STEP_LOG / 2]
    if rows[-1]["date"] > days[-1] and off_scale[-1] == position[covered[-1]["date"]]:
        # The newest stored closes come from after the file's last usable bar and are on another scale than the file: following it would only move the step there.
        return None
    first = off_scale[0]

    records = {record[1]: record for record in quant_history_records(ticker, history, spy)}
    frame = compute_quant_indicator_frame(bars, spy)
    bars_since = _bars_since_mixed_steps(rows, days, frame, steps)
    full, updates = [], []
    rewritten: Dict[str, Tuple[float, float]] = {}
    for row in covered:
        day, at = row["date"], position[row["date"]]
        if at >= first or (day not in records and at < MOMENTUM_LOOKBACK_BARS):
            if day not in records:
                updates.append((row, _partly_computed(row, at, bars.iloc[at], frame.iloc[at], bars_since.get(day, []))))
            elif any(_differs(row[column], value) for column, value in zip(_COMPUTED_COLUMNS, records[day][2:])):
                full.append(records[day])
            rewritten[day] = (closes[day] / row["close_price"], _volume_factor(row["close_price"], closes[day], row["volume"], int(bars["Volume"].iat[at])))

    without_bar = _factors_without_bar(rows, covered, rewritten, days[-1])
    if covered[0]["date"] in rewritten:
        unmoved = [row["date"] for row in rows if row["date"] < days[0] and row["date"] not in without_bar]
        if unmoved:
            logger.warning("Price scale of %s: %s row(s) from %s to %s are older than its history file and keep their stored scale, because a price move stopped the conversion.",
                           ticker, len(unmoved), unmoved[0], unmoved[-1])
    for row in rows:
        day = row["date"]
        if day in closes or (day not in without_bar and day not in bars_since):
            continue
        price_factor, volume_factor = without_bar.get(day, (1.0, 1.0))
        values = {**_on_scale(row, row["close_price"] * price_factor), **_emptied(bars_since.get(day, []))}
        if row["volume"] is not None:
            values["volume"] = round(row["volume"] * volume_factor)
        updates.append((row, values))

    changes = [(row["date"], {column: value for column, value in values.items() if _differs(row[column], value)}) for row, values in updates]
    changes = [(day, values) for day, values in changes if values]
    if not full and not changes:
        return False
    for day, values in changes:
        conn.execute(f"UPDATE quant_signals SET {', '.join(f'{column} = ?' for column in values)} WHERE ticker = ? AND date = ?", (*values.values(), ticker, day))
    if full:
        forget_newest_days(ticker)
        conn.executemany(QUANT_HISTORY_UPSERT, full)
        conn.executemany("UPDATE quant_signals SET anomaly_score = NULL WHERE ticker = ? AND date = ?", [(ticker, record[1]) for record in full])
        stamp_scores_from_history(conn, ticker, full[0][1])
    conn.commit()
    touched = sorted([record[1] for record in full] + [day for day, _ in changes])
    logger.info("Price scale of %s repaired: %s row(s) rewritten, %s in part, %s to %s, largest price factor %.6g.",
                ticker, len(full), len(changes), touched[0], touched[-1], max((factor for factor, _ in rewritten.values()), key=lambda factor: abs(math.log(factor))))
    return True


def _full_sweep_due(conn: Any) -> bool:
    newest_recent = (datetime.now(timezone.utc) - timedelta(days=FULL_SWEEP_DAYS)).strftime("%Y-%m-%d")
    return conn.execute("SELECT 1 FROM quant_scan_states WHERE scan_type = ? AND status = 'COMPLETED' AND scan_date > ?",
                        (FULL_SWEEP_SCAN_TYPE, newest_recent)).fetchone() is None


def _record_sweep(conn: Any, failed: int) -> None:
    """A sweep with failed tickers is repeated the next night, at most until FULL_SWEEP_MAX_FAILED_NIGHTS sweeps in a row had one."""
    status = 'COMPLETED'
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if failed:
        earlier = conn.execute(
            "SELECT COUNT(*) FROM quant_scan_states WHERE scan_type = :type AND status = 'FAILED' AND scan_date < :today "
            "AND scan_date > COALESCE((SELECT MAX(scan_date) FROM quant_scan_states WHERE scan_type = :type AND status = 'COMPLETED'), '')",
            {"type": FULL_SWEEP_SCAN_TYPE, "today": today}).fetchone()[0]
        if earlier + 1 < FULL_SWEEP_MAX_FAILED_NIGHTS:
            status = 'FAILED'
        else:
            logger.error("Price scale check: %s ticker(s) still fail after %s nights; the next check of every ticker is in %s days.", failed, earlier + 1, FULL_SWEEP_DAYS)
    conn.execute("INSERT INTO quant_scan_states (scan_date, scan_type, last_processed_ticker, status) VALUES (?, ?, '', ?) "
                 "ON CONFLICT(scan_date, scan_type) DO UPDATE SET status = excluded.status", (today, FULL_SWEEP_SCAN_TYPE, status))
    conn.commit()


def _recently_jumping_tickers(conn: Any) -> List[str]:
    since = (datetime.now(timezone.utc) - timedelta(days=RECENT_STEP_DAYS)).strftime("%Y-%m-%d")
    # One primary-key seek per ticker: the table has no date index.
    return [row["ticker"] for row in conn.execute(
        """SELECT DISTINCT ticker FROM (
               SELECT q.ticker, q.close_price AS close, LAG(q.close_price) OVER (PARTITION BY q.ticker ORDER BY q.date) AS previous
               FROM (SELECT DISTINCT ticker FROM quant_signals) t CROSS JOIN quant_signals q ON q.ticker = t.ticker AND q.date >= :since
               WHERE q.close_price > 0
           ) WHERE close >= previous * :step OR close <= previous / :step""", {"since": since, "step": math.exp(_STEP_LOG)}).fetchall()]


def rebuild_rescaled_rows() -> int:
    """Repairs tickers whose stored closes hold a step of PRICE_STEP_RATIO or more that the history file does not: those jumping in the last RECENT_STEP_DAYS days, and every FULL_SWEEP_DAYS days all tickers. A ticker waits while SPY's history ends before its own, and the full sweep runs again the next night while one waits or failed. Returns the number of tickers changed."""
    conn = None
    spy = None
    done = left_alone = waiting = failed = 0
    try:
        conn = get_connection()
        sweep = _full_sweep_due(conn)
        tickers = [row["ticker"] for row in conn.execute("SELECT DISTINCT ticker FROM quant_signals").fetchall()] if sweep else _recently_jumping_tickers(conn)
        for ticker in tickers:
            try:
                history = load_or_fetch_daily_history(ticker, read_only=True, columns=["Close"])
                if history is None or history.empty:
                    continue
                stored = conn.execute("SELECT date, close_price FROM quant_signals WHERE ticker = ? AND close_price > 0 ORDER BY date", (ticker,)).fetchall()
                steps = _false_steps([tuple(row) for row in stored], _closes_by_day(history))
                if steps is None:
                    left_alone += 1
                if not steps:
                    continue
                if spy is None:
                    spy = download_spy_benchmark()
                if spy is None:
                    waiting += 1
                    break
                if spy.index[-1].strftime("%Y-%m-%d") < history.index[-1].strftime("%Y-%m-%d"):
                    waiting += 1
                    continue
                changed = _repair_ticker(conn, ticker, load_or_fetch_daily_history(ticker, read_only=True), spy)
                done += changed is True
                left_alone += changed is None
            except Exception:
                failed += 1
                conn.rollback()
                logger.exception("Indicator rows of %s on another price scale could not be recomputed", ticker)
        if sweep and not waiting:
            _record_sweep(conn, failed)
    finally:
        if conn:
            conn.close()
        if done:
            mark_quant_signals_written()
    if sweep or done or left_alone or waiting or failed:
        logger.info("Price scale check of %s ticker(s): %s repaired, %s left alone because their history file may be the side that is wrong, %s waiting for SPY's history, %s failed.",
                    len(tickers), done, left_alone, waiting, failed)
    return done
