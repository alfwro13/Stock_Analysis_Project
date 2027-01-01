# GUI name: "Live Price Stream". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.
"""LSE Data websocket client: one socket per host, its symbols and its ticks; which tickers are streamed and what becomes of a tick is decided in markets/live_price_stream.py."""
import asyncio
import json
import logging
import re
import time
from collections import deque
from datetime import datetime, timezone
from typing import Callable, NamedTuple, Optional

from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from data_sources import lsedata
from data_sources.registry import market_of
from data_sources.types import Market
from time_engine import ticker_exchange_or_none
from tools.network_engine import single_route

logger = logging.getLogger(__name__)

LONDON = "london"
US = "us"
URLS = {LONDON: "wss://london-ws.londonstrategicedge.com", US: "wss://data-ws.londonstrategicedge.com"}
# The vendor's EU list names no exchange; its companies are listed on these, and the same code elsewhere (Madrid, Frankfurt) is another share.
EU_EXCHANGES = frozenset({"Euronext", "MIL", "OSE"})
DEFAULT_MAX_SYMBOLS = 16
# The login reply lists every symbol the key may stream, about 0.6 MB.
MAX_MESSAGE_BYTES = 8 * 1024 * 1024
LOGIN_TIMEOUT_SECONDS = 20
REJECTED_RETRY_SECONDS = 60
KEY_REFUSALS = frozenset({"INVALID_KEY", "MISSING_KEY"})
FATAL_CODES = KEY_REFUSALS | {"QUOTA_EXCEEDED", "TOO_MANY_CONNECTIONS"}
_NAME_NOTE = re.compile(r"\s*\([^()]*(?:derived|modeled)[^()]*\)")


class Tick(NamedTuple):
    symbol: str
    price: float
    ts: float
    ask: Optional[float] = None


class StreamRefused(Exception):
    """The vendor refused the socket; the text is only its code."""


def route_for(ticker: str) -> Optional[tuple[str, str]]:
    """(host, vendor symbol) that would stream a Yahoo ticker, or None for one no host covers. The host follows the market: each host also lists some of the other's symbols."""
    market = market_of(ticker)
    if market is Market.UK:
        return LONDON, ticker.upper()
    if market is Market.US:
        return US, ticker.upper().replace("-", ".")
    if "." in ticker and not ticker.startswith(("^", "0P")) and ticker_exchange_or_none(ticker) in EU_EXCHANGES:
        return LONDON, ticker.upper().rsplit(".", 1)[0] + ".EU"
    return None


def _parse_tick(message: dict) -> Optional[Tick]:
    try:
        stamp = datetime.fromisoformat(message["ts"])
        price = float(message["price"])
    except (KeyError, TypeError, ValueError):
        return None
    try:
        ask = float(message["ask"])
    except (KeyError, TypeError, ValueError):
        ask = None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return Tick(str(message.get("symbol", "")).upper(), price, stamp.timestamp(), ask) if 0 < price < float("inf") else None


def _open(host: str):
    _, family, source_address = single_route()
    options = {"family": family, "local_addr": (source_address, 0)} if source_address else {"family": family}
    return connect(URLS[host], max_size=MAX_MESSAGE_BYTES, open_timeout=LOGIN_TIMEOUT_SECONDS, ping_interval=25, ping_timeout=30, close_timeout=5, **options)


class StreamSocket:
    """One connection to one host. `listed` ({symbol: company name}) comes from the login reply and is the only proof of coverage: the vendor answers "subscribed" for symbols it never sends."""

    def __init__(self, host: str, wanted: Callable[["StreamSocket"], Optional[list]], on_tick: Callable[[Tick], None]):
        self.host = host
        self.listed: dict[str, str] = {}
        self.max_symbols = DEFAULT_MAX_SYMBOLS
        self.subscribed: list[str] = []
        self.ready = False
        # Subscribe requests without an answer yet, oldest first: an error names no symbol, but the answers come in the order of the requests.
        self._unanswered: deque[str] = deque()
        self._retry_at: dict[str, float] = {}
        self._wanted = wanted
        self._on_tick = on_tick
        self.stage = "connecting"  # what the socket was doing when it failed

    def rejected(self, symbol: str) -> bool:
        """True while a symbol the vendor refused waits to be asked for again."""
        return time.monotonic() < self._retry_at.get(symbol, 0.0)

    async def run(self) -> None:
        """Streams until `wanted` answers None. Raises StreamRefused on a refusal, OSError or WebSocketException when the connection fails."""
        self.stage = "connecting"
        try:
            async with _open(self.host) as ws:
                self.stage = "logging in"
                async with asyncio.timeout(LOGIN_TIMEOUT_SECONDS):
                    await self._log_in(ws)
                self.ready = True
                self.stage = "streaming"
                while (symbols := self._wanted(self)) is not None:
                    await self._subscribe_to(ws, symbols[:self.max_symbols])
                    await self._read(ws, 1.0)
        finally:
            self.ready = False
            self.subscribed = []

    async def _log_in(self, ws) -> None:
        while True:
            message = json.loads(await ws.recv())
            kind = message.get("type")
            if kind == "welcome":
                await ws.send(json.dumps({"action": "auth", "api_key": lsedata.api_key()}))
            elif kind == "authenticated":
                rows = message.get("symbols") or []
                self.listed = {str(r["symbol"]).upper(): _NAME_NOTE.sub("", r.get("name") or "") for r in rows if isinstance(r, dict) and r.get("symbol")}
                limit = message.get("max_subscriptions")
                self.max_symbols = limit if isinstance(limit, int) and limit > 0 else DEFAULT_MAX_SYMBOLS
                return
            else:
                self._handle(message)

    async def _subscribe_to(self, ws, symbols: list) -> None:
        for symbol in [s for s in self.subscribed if s not in symbols]:
            await ws.send(json.dumps({"action": "unsubscribe", "symbol": symbol}))
            self.subscribed.remove(symbol)
        for symbol in [s for s in symbols if s not in self.subscribed and not self.rejected(s)]:
            await ws.send(json.dumps({"action": "subscribe", "symbol": symbol}))
            self.subscribed.append(symbol)
            self._unanswered.append(symbol)
            self._retry_at.pop(symbol, None)

    async def _read(self, ws, seconds: float) -> None:
        loop = asyncio.get_running_loop()
        end = loop.time() + seconds
        while (left := end - loop.time()) > 0:
            try:
                raw = await asyncio.wait_for(ws.recv(), left)
            except asyncio.TimeoutError:
                return
            self._handle(json.loads(raw))

    def _handle(self, message: dict) -> None:
        kind = message.get("type")
        if kind == "tick":
            tick = _parse_tick(message)
            if tick is not None and tick.symbol in self.subscribed:
                self._on_tick(tick)
        elif kind == "subscribed":
            symbol = str(message.get("symbol", "")).upper()
            if symbol in self._unanswered:
                self._unanswered.remove(symbol)
            # A confirmation for a symbol counted as refused means the error belonged to something else; the vendor streams it.
            if self._retry_at.pop(symbol, None) is not None and symbol not in self.subscribed:
                self.subscribed.append(symbol)
        elif kind == "error":
            code = str(message.get("code") or "UNKNOWN")
            code = code if re.fullmatch(r"[A-Z0-9_]{1,40}", code) else "UNREADABLE"
            if code in FATAL_CODES:
                raise StreamRefused(code)
            symbol = self._unanswered.popleft() if self._unanswered else None
            if symbol is None:
                logger.info("LSE Data stream (%s) answered %s", self.host, code)
                return
            self._retry_at[symbol] = time.monotonic() + REJECTED_RETRY_SECONDS
            if symbol in self.subscribed:
                self.subscribed.remove(symbol)
            logger.info("LSE Data stream (%s) answered %s for %s; asking again in %ds", self.host, code, symbol, REJECTED_RETRY_SECONDS)


CONNECTION_ERRORS = (OSError, WebSocketException, asyncio.TimeoutError, ValueError)
