"""Counts, over one universe download, the finished sessions Yahoo left out of a whole market's answers and sends one alert per market and session."""
import logging
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Set, Tuple

import pandas as pd

import time_engine
from constants import RECENT_BARS_SESSIONS, SESSION_LOSS_MIN_SHARE, SESSION_LOSS_MIN_TICKERS
from daily_history_writer import history_days, history_exchange, rebuilt_days
from data_sources.yahoo_engine import REPAIRED_DAYS_ATTR
from db.data_source_checks import open_keys, update_ledger
from notifications.notification_engine import notify

logger = logging.getLogger(__name__)

ALERT_ENGINE = "market_session_loss"
_LOOKBACK_DAYS = 3 * RECENT_BARS_SESSIONS


class SessionTally:
    def __init__(self) -> None:
        self._today = datetime.now(timezone.utc).date()
        self._sessions: Dict[str, List[date]] = {}
        self._asked: Dict[Tuple[str, date], Set[str]] = defaultdict(set)
        self._lost: Dict[Tuple[str, date], Set[str]] = defaultdict(set)

    def _recent_sessions(self, exchange: str) -> List[date]:
        if exchange not in self._sessions:
            sessions = time_engine.exchange_sessions(exchange, self._today - timedelta(days=_LOOKBACK_DAYS), self._today)
            self._sessions[exchange] = sessions[-RECENT_BARS_SESSIONS:]
        return self._sessions[exchange]

    def add(self, ticker: str, answer: pd.DataFrame) -> None:
        """Only sessions between the answer's first and last bar count: the newest one reaches many tickers late. A session yfinance rebuilt was left out by Yahoo too."""
        if ticker.startswith("^") or "=" in ticker:
            return
        exchange = history_exchange(ticker)
        days = set(answer.index.date)
        first, last = answer.index[0].date(), answer.index[-1].date()
        rebuilt = {date.fromisoformat(day) for day in rebuilt_days(answer, answer.attrs.get(REPAIRED_DAYS_ATTR, ()))}
        for session in self._recent_sessions(exchange):
            if first < session < last:
                self._asked[exchange, session].add(ticker)
                if session not in days or session in rebuilt:
                    self._lost[exchange, session].add(ticker)

    def report(self) -> None:
        """Call after the answers are stored, so the alert can tell what the app still holds."""
        lost = {
            f"{exchange}:{session.isoformat()}": (exchange, session) for (exchange, session), tickers in sorted(self._lost.items())
            if len(self._asked[exchange, session]) >= SESSION_LOSS_MIN_TICKERS and len(tickers) / len(self._asked[exchange, session]) >= SESSION_LOSS_MIN_SHARE
        }
        held = open_keys(ALERT_ENGINE)
        if not lost and not held:
            return
        oldest = (self._today - timedelta(days=_LOOKBACK_DAYS)).isoformat()
        expired = {key for key in held if key.rsplit(":", 1)[1] < oldest}
        created = update_ledger(
            ALERT_ENGINE, sorted(lost.keys() - held), sorted(held - expired), sorted(expired),
            datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), self._today.isoformat(),
        )
        if not created:
            return
        lines = []
        for key in created:
            exchange, session = lost[key]
            tickers = self._lost[exchange, session]
            missing = sum(session not in history_days(ticker) for ticker in tickers)
            asked = len(self._asked[exchange, session])
            lines.append(
                f"{exchange} {session.isoformat()}: left out for {len(tickers)} of {asked} stocks ({len(tickers) / asked:.0%}); "
                f"{len(tickers) - missing} still have a price for that day in the app, {missing} have none."
            )
        notify(
            ALERT_ENGINE, "Warning",
            "Yahoo Finance left a whole trading day out of its price history for a large part of a market. " + " ".join(lines)
            + " A stock without a price for that day gets it when Yahoo supplies it.",
            level="warning",
        )
