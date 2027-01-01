"""How old a stored price is: the time of the price itself, not of the job that wrote it."""
import logging
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Any, Callable, Dict, Iterable, List, NamedTuple, Optional

from config import load_config
from constants import PRICE_BEHIND_GRACE_HOURS, QUOTE_CLOSE_GRACE_SECONDS, REPORT_QUANT_MAX_AGE_TRADING_DAYS
from data_sources import outage
from db.database import get_connection
from db.helpers import get_mutual_fund_tickers, get_portfolio_tickers, newest_quant_dates_by_exchange, parse_utc_epoch
from markets.market_session_helpers import cached_registry_exchange_map, reported_session, resolve_ticker_exchange
from time_engine import last_session_open_utc, reported_session_end_utc, session_close_utc, utc_to_exchange_local
from utils import is_synthetic_ticker

logger = logging.getLogger(__name__)

_STORED = "%Y-%m-%d %H:%M:%S"


def bar_price_time(ticker: str, currency: Optional[str], bar_date) -> Optional[str]:
    """UTC time (as stored) of a daily bar's close: the end of that day's session on the ticker's own exchange or reported window, never later than now."""
    try:
        session = reported_session(ticker)
        if session is not None:
            close = reported_session_end_utc(*session, bar_date)
        else:
            close = session_close_utc(resolve_ticker_exchange(ticker, currency or "", cached_registry_exchange_map()), bar_date)
        return min(close, datetime.now(timezone.utc)).strftime(_STORED)
    except Exception as e:
        logger.warning("The time of the %s bar of %s is not known: %s", bar_date, ticker, e)
        return None


def quote_price_time(epoch: Any) -> Optional[str]:
    """A quote's own epoch time as stored; None when the source sent none."""
    try:
        return datetime.fromtimestamp(float(epoch), timezone.utc).strftime(_STORED) if epoch else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _session_open_before(exchange: str, close: datetime) -> datetime:
    return last_session_open_utc(exchange, close - timedelta(minutes=1))


def change_is_old(quote_epoch: Optional[float], exchange: str, last_close_epoch: float, memo: Optional[Dict[str, float]] = None) -> bool:
    """Whether a day change was fetched before the last completed session of `exchange` even opened, so it is an earlier day's move. The change of that session stays valid through the night, a weekend and the next morning."""
    if not quote_epoch:
        return False
    memo = {} if memo is None else memo
    if exchange not in memo:
        memo[exchange] = _session_open_before(exchange, datetime.fromtimestamp(last_close_epoch, timezone.utc)).timestamp()
    return quote_epoch < memo[exchange]


def _due_cutoff() -> datetime:
    return datetime.now(timezone.utc) - timedelta(hours=PRICE_BEHIND_GRACE_HOURS)


def due_close_epoch(exchange: str, cutoff: Optional[datetime] = None) -> float:
    """The newest close of `exchange` that the evening jobs should hold by now: the last one before `cutoff` (default PRICE_BEHIND_GRACE_HOURS ago)."""
    cutoff = cutoff or _due_cutoff()
    opened = last_session_open_utc(exchange, cutoff)
    close = session_close_utc(exchange, utc_to_exchange_local(opened, exchange).date())
    if close > cutoff:
        opened = _session_open_before(exchange, opened)
        close = session_close_utc(exchange, utc_to_exchange_local(opened, exchange).date())
    return close.timestamp()


class PriceAge(NamedTuple):
    judged: int
    behind: List[str]
    oldest: Optional[str]

    @property
    def mostly_behind(self) -> bool:
        """At least half, so one thinly traded or suspended holding never marks a whole portfolio."""
        return self.judged > 0 and len(self.behind) * 2 >= self.judged

    @property
    def text(self) -> Optional[str]:
        """One sentence for a page, a notification or an MCP answer; None while most prices are from the last session."""
        if not self.mostly_behind:
            return None
        return f"Old prices: {len(self.behind)} of {self.judged} holdings have no closing price from their market's last session; the oldest is from {self.oldest}. The figures here are based on them."


def _judge(tickers: Iterable[str], sql: str, parameters: tuple, is_behind: Callable) -> PriceAge:
    """Applies is_behind(row, exchange) to the rows (ticker, currency, dated) of the tickers. Mutual funds (a NAV comes a day late), synthetic tickers, FX, futures and rates, and tickers without a row are not judged."""
    wanted = sorted({t for t in tickers if not is_synthetic_ticker(t)})
    if not wanted:
        return PriceAge(0, [], None)
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(sql.format(tickers=",".join("?" * len(wanted))), (*parameters, *wanted)).fetchall()
    except Exception as e:
        logger.error("Failed to read the times of the stored prices: %s", e)
        return PriceAge(0, [], None)
    finally:
        if conn:
            conn.close()
    funds, exchange_map = get_mutual_fund_tickers(wanted), cached_registry_exchange_map()
    judged, behind = 0, []
    for row in rows:
        if row["ticker"] in funds or reported_session(row["ticker"]) is not None:
            continue
        judged += 1
        if is_behind(row, resolve_ticker_exchange(row["ticker"], row["currency"] or "", exchange_map)):
            behind.append((row["dated"], row["ticker"]))
    return PriceAge(judged, sorted(t for _, t in behind), min(behind)[0][:10] if behind else None)


def stored_price_age(tickers: Iterable[str]) -> PriceAge:
    """Judges stock_signals.price_time of each ticker against its exchange's newest due close."""
    due = lru_cache(maxsize=None)(due_close_epoch)
    return _judge(
        tickers, "SELECT ticker, currency, price_time AS dated FROM stock_signals WHERE price_time IS NOT NULL AND ticker IN ({tickers})", (),
        lambda row, exchange: parse_utc_epoch(row["dated"]) < due(exchange) - QUOTE_CLOSE_GRACE_SECONDS,
    )


def stored_return_age(tickers: Iterable[str]) -> PriceAge:
    """Judges the last date of each ticker's returns in xray_returns_cache, the source of every volatility, VaR, correlation and drawdown figure: returns written on a day must hold the last session that closed before that day began. Prices recover first after an outage; these figures stay old until the next X-ray Risk Cache run."""
    from risk.xray_engine import BENCHMARK_SYMBOL  # xray_engine imports this module

    @lru_cache(maxsize=None)
    def due_date(exchange: str, written: str) -> str:
        close = due_close_epoch(exchange, datetime.fromisoformat(written).replace(tzinfo=timezone.utc))
        return utc_to_exchange_local(datetime.fromtimestamp(close, timezone.utc), exchange).date().isoformat()

    return _judge(
        tickers, """SELECT r.ticker, s.currency, json_extract(r.dates_json, '$[#-1]') AS dated, r.last_updated AS written
                    FROM xray_returns_cache r LEFT JOIN stock_signals s ON s.ticker = r.ticker
                    WHERE r.benchmark = ? AND r.last_updated = (SELECT MAX(last_updated) FROM xray_returns_cache WHERE benchmark = r.benchmark) AND r.ticker IN ({tickers})""",
        (BENCHMARK_SYMBOL,), lambda row, exchange: row["dated"] < due_date(exchange, row["written"][:10]),
    )


def risk_price_note(tickers: Iterable[str]) -> Optional[str]:
    """The "Old prices" sentence for risk figures: old stored prices, else old stored returns; None when both are current."""
    tickers = list(tickers)
    return stored_price_age(tickers).text or stored_return_age(tickers).text


def _held_note(note: Callable) -> Optional[str]:
    try:
        return note(get_portfolio_tickers())
    except Exception as e:
        logger.error("Failed to judge the age of the held prices: %s", e)
        return None


def held_price_note() -> Optional[str]:
    """stored_price_age() of the held tickers as one sentence; None when they are current or cannot be judged."""
    return _held_note(lambda tickers: stored_price_age(tickers).text)


def bars_behind() -> List[str]:
    """The held tickers whose stored daily price lacks their market's newest due close."""
    return stored_price_age(get_portfolio_tickers()).behind


def bar_is_current(exchange: str, bar_date: str) -> bool:
    """Whether a daily bar is from the newest session of `exchange` that should be stored by now, or a later one."""
    close = datetime.fromtimestamp(due_close_epoch(exchange), timezone.utc)
    return bar_date >= utc_to_exchange_local(close, exchange).date().isoformat()


def held_risk_note() -> Optional[str]:
    """risk_price_note() of the held tickers; None when they are current or cannot be judged."""
    return _held_note(risk_price_note)


def limited_us_list() -> Optional[str]:
    """One sentence while a Yahoo outage leaves only part of the scored US shares with a price from the last session; None otherwise. M counts every scored share, also those the screener has dropped for their age."""
    if outage.current() is None:
        return None
    newest = newest_quant_dates_by_exchange().get("NYSE", [])
    due = utc_to_exchange_local(datetime.fromtimestamp(due_close_epoch("NYSE"), timezone.utc), "NYSE").date().isoformat()
    current = sum(day >= due for day in newest)
    if current == len(newest):
        return None
    return (f"Limited US list: {current} of {len(newest)} US shares have prices from the last session, because Yahoo Finance is not answering and the backup source covers the most traded ones only. "
            f"The screener and reports leave out a share after {REPORT_QUANT_MAX_AGE_TRADING_DAYS} trading days without new prices.")


def scan_date_behind(newest: Optional[str]) -> Optional[str]:
    """For get_latest_quant_date(): one sentence when a session of NYSE or HOME_EXCHANGE that the nightly scan should hold has closed since; None when current or unknown. The scan rows are written on weekday nights, so Friday's closes are due only after Monday's run."""
    if not newest:
        return None
    cutoff = _due_cutoff()
    friday_noon = (cutoff - timedelta(days=(cutoff.weekday() - 4) % 7)).replace(hour=12, minute=0, second=0, microsecond=0)
    if cutoff.weekday() >= 4 and cutoff > friday_noon:
        cutoff = friday_noon
    due = max(datetime.fromtimestamp(due_close_epoch(exchange, cutoff), timezone.utc).date() for exchange in ("NYSE", load_config().get("HOME_EXCHANGE", "LSE")))
    return f"Old prices: the newest daily prices are from {newest}, older than the last session's close ({due})." if newest < due.isoformat() else None
