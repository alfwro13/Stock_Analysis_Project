# GUI name: "Live Price Stream". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.
"""Decides which Portfolio and Watchlist tickers LSE Data streams and when, stores their regular-session prices in the Market Pulse cache, and keeps the ticks a Stock Detail live view draws. It runs on one thread of its own; nothing connects until start()."""
import asyncio
import logging
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import NamedTuple, Optional

from accounts.accounts_engine import current_price_map, get_combined_holdings
from config import load_config
from constants import (
    LIVE_STREAM_AUCTION_SECONDS,
    LIVE_STREAM_BUFFER_TICKS,
    LIVE_STREAM_EXTENDED_HOURS,
    LIVE_STREAM_FIRST_PRICES_WAIT_SECONDS,
    LIVE_STREAM_IDLE_SECONDS,
    LIVE_STREAM_JUMP_SECONDS,
    LIVE_STREAM_JUMP_STEP,
    LIVE_STREAM_JUMP_TICKS,
    LIVE_STREAM_PAGE_LINGER_SECONDS,
    LIVE_STREAM_PRICE_TOLERANCE,
    LIVE_STREAM_RANKING_SECONDS,
    LIVE_STREAM_WRITE_INTERVAL_SECONDS,
    PRICE_ALERT_BACKUP_MAX_AGE_SECONDS,
)
from daily_history_writer import UNIT_FLIP_RATIO_RANGE
from data_sources import lsedata, lsedata_stream
from data_sources.symbol_checks import names_agree
from db import data_sources as symbol_store
from db.helpers import get_company_names, get_mutual_fund_tickers, get_watchlist_only_tickers
from helpers.portfolio_service import get_rate_to_base
from markets.market_pulse_write import store_stream_prices
from time_engine import premarket_open_utc, session_window_utc, ticker_exchange_from_suffix
from utils import is_synthetic_ticker

logger = logging.getLogger(__name__)

HOSTS = (lsedata_stream.LONDON, lsedata_stream.US)
MAX_VIEWS = 20
# After-hours moves on results are far larger than a session's, and these ticks are only drawn, never stored.
_EXTENDED_TOLERANCE = 0.5
_RETRY_SECONDS = (5, 300)
_REFUSED_RETRY_SECONDS = {"TOO_MANY_CONNECTIONS": 600, "QUOTA_EXCEEDED": 3600}
_SETTINGS_SECONDS = 5
_WINDOW_SECONDS = 30
_FIRST_WRITE_SECONDS = 1.5


class _Company(NamedTuple):
    host: str
    symbol: str
    exchange: str
    name: str
    price: float


class _Jump(NamedTuple):
    """Ticks in a row on one side of the stored price, all beyond LIVE_STREAM_PRICE_TOLERANCE."""
    symbol: str
    up: bool
    first_ts: float
    count: int
    price: float
    ts: float


class _Day(NamedTuple):
    """Today's session on one exchange in epoch seconds: ticks count as regular from `opened` to `regular_end` (the closing auction included outside the US), and as extended hours between `starts` and `ends` around that."""
    starts: float
    opened: float
    regular_end: float
    ends: float


def _day(exchange: str, now: float) -> Optional[_Day]:
    moment = datetime.fromtimestamp(now, timezone.utc)
    window = session_window_utc(exchange, moment)
    if window is None:
        return None
    opened, closed = window[0].timestamp(), window[1].timestamp()
    premarket = premarket_open_utc(exchange, moment)
    if premarket is None:
        end = closed + LIVE_STREAM_AUCTION_SECONDS
        return _Day(opened, opened, end, end)
    return _Day(premarket.timestamp(), opened, closed, closed + LIVE_STREAM_EXTENDED_HOURS * 3600)


def _session_of(day: _Day, ts: float) -> Optional[str]:
    if not day.starts <= ts < day.ends:
        return None
    return "pre" if ts < day.opened else "regular" if ts < day.regular_end else "post"


class _Host:
    def __init__(self, name: str):
        self.name = name
        self.socket: Optional[lsedata_stream.StreamSocket] = None
        self.blocked_until = 0.0
        self.refused = False                # blocked by the vendor's refusal, not by a lost connection
        self.retry = _RETRY_SECONDS[0]
        self.tickers: dict[str, str] = {}   # symbol -> ticker of the subscriptions in force
        self.write_at: Optional[float] = None
        self.warm = False                   # the first prices of this connection are stored


class LivePriceStream:
    def __init__(self):
        self._lock = threading.RLock()
        self._warmed = threading.Condition(self._lock)
        self._hosts = {name: _Host(name) for name in HOSTS}
        self._ranked: list[str] = []
        self._ranking_read = False
        self._companies: dict[str, _Company] = {}
        self._views: dict[str, int] = {}
        self._view_until: dict[str, float] = {}
        self._pending: dict[str, tuple] = {}
        self._buffers: dict[str, deque] = {}
        self._jumps: dict[str, _Jump] = {}     # kept across connections: on demand, one can close before a move is confirmed
        self._matched: set[str] = set()        # symbols that have sent a price near the stored one, so they name the right share
        self._sequence = 0
        self._last_use = float("-inf")
        self._memo: dict = {}
        self._thread: Optional[threading.Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._stop: Optional[asyncio.Event] = None
        self.stopping = False

    # ── lifecycle ────────────────────────────────────────────────────────────
    def start(self) -> None:
        with self._lock:
            if self._thread is not None:
                return
            self.stopping = False
            self._thread = threading.Thread(target=lambda: asyncio.run(self._main()), name="live-price-stream", daemon=True)
            self._thread.start()

    def end_views(self) -> None:
        """Ends the open Stock Detail live views, which the web server would otherwise wait for."""
        self.stopping = True

    def stop(self) -> None:
        self.stopping = True
        with self._lock:
            thread, loop, stop = self._thread, self._loop, self._stop
            self._thread = None
        if loop is not None and stop is not None:
            try:
                loop.call_soon_threadsafe(stop.set)
            except RuntimeError:
                return
        if thread is not None:
            thread.join(timeout=8)

    async def _main(self) -> None:
        self._stop = asyncio.Event()
        with self._lock:
            self._loop = asyncio.get_running_loop()
        # The first use of an exchange's calendar takes up to 0.3 s; later it would hold the lock the web server's live views wait for.
        for exchange in ("LSE", "NYSE", *sorted(lsedata_stream.EU_EXCHANGES)):
            _day(exchange, time.time())
        tasks = [asyncio.create_task(self._forever(step)) for step in
                 (self._ranking_step, self._write_step, lambda: self._host_step(self._hosts[HOSTS[0]]), lambda: self._host_step(self._hosts[HOSTS[1]]))]
        if not self.stopping:
            await self._stop.wait()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _forever(self, step) -> None:
        while True:
            try:
                await step()
            except Exception as e:
                logger.error("Live Price Stream step failed: %s", type(e).__name__, exc_info=True)
                await asyncio.sleep(30)

    # ── who uses it ──────────────────────────────────────────────────────────
    def touch(self) -> None:
        """Dashboard prices are being looked at: opens the stream, on demand, or keeps it open."""
        self._last_use = time.monotonic()

    def await_first_prices(self) -> None:
        """Counts as use, and when that opens the stream waits a few seconds, so the caller reads streamed prices instead of the ones from before."""
        self.touch()
        deadline = time.monotonic() + LIVE_STREAM_FIRST_PRICES_WAIT_SECONDS
        with self._warmed:
            while self._warming() and (left := deadline - time.monotonic()) > 0:
                self._warmed.wait(left)

    def _warming(self) -> bool:
        if self._thread is None or self.stopping:
            return False
        if not self._ranking_read:
            return self._settings()["allowed"]
        now = time.time()
        return any(not host.warm and now >= host.blocked_until and self._due(host, now) for host in self._hosts.values())

    def open_view(self, ticker: str, company: Optional[_Company]) -> bool:
        """Gives `ticker` (with its company_of()) a slot ahead of every other; False when too many live views are open. Each call that answers True needs one close_view()."""
        with self._lock:
            if sum(self._views.values()) >= MAX_VIEWS:
                return False
            if company is not None:
                self._companies[ticker] = company
            self._viewed()   # drops expired lingers, which the stream's own thread does not reach while it is off
            self._views[ticker] = self._views.get(ticker, 0) + 1
            self._view_until.pop(ticker, None)
        return True

    def close_view(self, ticker: str) -> None:
        with self._lock:
            left = self._views.get(ticker, 0) - 1
            if left > 0:
                self._views[ticker] = left
                return
            self._views.pop(ticker, None)
            self._view_until[ticker] = time.monotonic() + LIVE_STREAM_PAGE_LINGER_SECONDS

    def _viewed(self) -> list[str]:
        now = time.monotonic()
        for ticker in [t for t, until in self._view_until.items() if until <= now]:
            del self._view_until[ticker]
        return list(self._views) + [t for t in self._view_until if t not in self._views]

    def view_state(self, ticker: str) -> str:
        """live, connecting, or why the stream does not carry the ticker: off, closed, refused, unlisted, busy."""
        with self._lock:
            company, now = self._companies.get(ticker), time.time()
            if self._thread is None or self.stopping or not self._settings()["allowed"]:
                return "off"
            if company is None:
                return "unlisted"
            day = self._today(company.exchange, now)
            if day is None or not day.starts <= now < day.ends:
                return "closed"
            host = self._hosts[company.host]
            if now < host.blocked_until and host.refused:
                return "refused"
            if host.socket is None or not host.socket.ready:
                return "connecting"
            if not self._listed(host.socket, company):
                return "unlisted"
            if ticker in host.tickers.values():
                return "connecting" if host.socket.rejected(company.symbol) else "live"
            return "busy" if len(host.tickers) >= host.socket.max_symbols and all(t in self._viewed() for t in host.tickers.values()) else "connecting"

    def ticks_after(self, ticker: str, sequence: int) -> tuple[list, int]:
        """([[epoch, price, session], ...] recorded after `sequence`, the newest sequence), at most one per second; a second already sent comes again when its price moved."""
        with self._lock:
            fresh = []
            for entry in reversed(self._buffers.get(ticker, ())):
                if entry[0] <= sequence:
                    break
                fresh.append(list(entry[1:]))
            return fresh[::-1], self._sequence

    # ── what is streamed ─────────────────────────────────────────────────────
    def _settings(self) -> dict:
        def read() -> dict:
            config = load_config()
            refresh = int(config.get("UI_PREFERENCES", {}).get("REFRESH_RATE", 60))
            return {"allowed": lsedata.stream_allowed(), "full_session": config["LIVE_PRICE_STREAM"] == "full_session",
                    "idle": max(LIVE_STREAM_IDLE_SECONDS, 2 * refresh + 15)}
        return self._remember("settings", _SETTINGS_SECONDS, read)

    def _today(self, exchange: str, now: float) -> Optional[_Day]:
        return self._remember(("day", exchange), _WINDOW_SECONDS, lambda: _day(exchange, now))

    def _remember(self, key, seconds: float, read):
        with self._lock:
            kept = self._memo.get(key)
            if kept is None or time.monotonic() >= kept[0]:
                kept = self._memo[key] = (time.monotonic() + seconds, read())
            return kept[1]

    def _in_order(self, host: _Host, now: float) -> list[tuple[str, _Company]]:
        """The host's tickers whose market trades now, most wanted first: open live views (US ones through extended hours too), then, while prices are being looked at or in Full session mode, holdings by value and the Watchlist."""
        settings = self._settings()
        if self.stopping or not settings["allowed"]:
            return []
        viewed = self._viewed()
        in_use = settings["full_session"] or time.monotonic() - self._last_use < settings["idle"]
        ordered = []
        for ticker in viewed + ([t for t in self._ranked if t not in viewed] if in_use else []):
            company = self._companies.get(ticker)
            if company is None or company.host != host.name:
                continue
            day = self._today(company.exchange, now)
            if day is None:
                continue
            first, last = (day.starts, day.ends) if ticker in viewed else (day.opened, day.regular_end)
            if first <= now < last:
                ordered.append((ticker, company))
        return ordered

    def _due(self, host: _Host, now: float) -> bool:
        with self._lock:
            return bool(self._in_order(host, now))

    @staticmethod
    def _listed(socket: lsedata_stream.StreamSocket, company: _Company) -> bool:
        vendor_name = socket.listed.get(company.symbol)
        if vendor_name is None:
            return False
        # An EU symbol names no exchange, so there both names must be known and agree.
        if company.symbol.endswith(".EU") and not (vendor_name and company.name):
            return False
        return names_agree(vendor_name, company.name)

    def _symbols(self, host: _Host, socket: lsedata_stream.StreamSocket) -> Optional[list]:
        with self._lock:
            ordered = self._in_order(host, time.time())
            if not ordered:
                return None
            chosen: dict[str, str] = {}
            for ticker, company in ordered:
                if len(chosen) == socket.max_symbols:
                    break
                if company.symbol not in chosen and self._listed(socket, company):
                    chosen[company.symbol] = ticker
            host.tickers = chosen
            if not host.warm and host.write_at is None:
                host.write_at = time.monotonic() + _FIRST_WRITE_SECONDS
            streamed = {t for h in self._hosts.values() for t in h.tickers.values()}
            for ticker in [t for t in self._buffers if t not in streamed]:
                del self._buffers[ticker]
            if not chosen:
                self._mark_warm(host)
            return list(chosen)

    # ── ticks ────────────────────────────────────────────────────────────────
    def _on_tick(self, host: _Host, tick: lsedata_stream.Tick) -> None:
        with self._lock:
            ticker = host.tickers.get(tick.symbol)
            company = self._companies.get(ticker) if ticker else None
            now = time.time()
            day = self._today(company.exchange, now) if company else None
            session = _session_of(day, tick.ts) if day else None
            if session is None or tick.ts > now + 60:
                return
            tolerance = LIVE_STREAM_PRICE_TOLERANCE if session == "regular" else _EXTENDED_TOLERANCE
            if abs(tick.price / company.price - 1.0) > tolerance:
                if session == "regular":
                    self._follow_jump(ticker, company, tick)
                return
            if session == "regular":
                self._matched.add(tick.symbol)
                if ticker in self._jumps and tick.ts > self._jumps[ticker].ts:
                    del self._jumps[ticker]
            buffer = self._buffers.setdefault(ticker, deque(maxlen=LIVE_STREAM_BUFFER_TICKS))
            if buffer and tick.ts < buffer[-1][1]:
                return
            if buffer and int(buffer[-1][1]) == int(tick.ts):
                buffer.pop()
            self._sequence += 1
            buffer.append((self._sequence, tick.ts, tick.price, session))
            if session == "regular":
                self._pending[ticker] = (tick.price, tick.ts)

    def _follow_jump(self, ticker: str, company: _Company, tick: lsedata_stream.Tick) -> None:
        jump = self._jumps.get(ticker)
        # A new subscription sends the last tick again; it must not count twice.
        if jump and tick.ts <= jump.ts:
            return
        low, high = UNIT_FLIP_RATIO_RANGE
        ratio = tick.price / company.price
        up = ratio > 1.0
        # The price is the bid, which also collapses when the buyers leave an order book: a fall needs the sellers down there too.
        sellers_follow = tick.ask is not None and tick.price <= tick.ask < company.price * (1.0 - LIVE_STREAM_PRICE_TOLERANCE)
        if low <= ratio <= high or low <= 1.0 / ratio <= high or not (up or sellers_follow):
            self._jumps.pop(ticker, None)
            return
        goes_on = (jump and jump.symbol == tick.symbol and jump.up == up and tick.ts - jump.ts <= PRICE_ALERT_BACKUP_MAX_AGE_SECONDS
                   and abs(tick.price / jump.price - 1.0) <= LIVE_STREAM_JUMP_STEP)
        self._jumps[ticker] = _Jump(tick.symbol, up, jump.first_ts if goes_on else tick.ts, jump.count + 1 if goes_on else 1, tick.price, tick.ts)

    def confirmed_moves(self, tickers: list) -> dict[str, tuple[float, float]]:
        """{ticker: (price, its time)} of moves beyond LIVE_STREAM_PRICE_TOLERANCE that several ticks in a row agree on, for an alert scan without Yahoo prices. A wrong symbol agrees with itself too, so the symbol must be verified or have sent a price near the stored one. A share split is not told apart here."""
        oldest = time.time() - PRICE_ALERT_BACKUP_MAX_AGE_SECONDS
        with self._lock:
            jumps = {t: j for t in tickers if (j := self._jumps.get(t)) and j.count >= LIVE_STREAM_JUMP_TICKS and j.ts - j.first_ts >= LIVE_STREAM_JUMP_SECONDS and j.ts >= oldest}
            matched = {t for t, j in jumps.items() if j.symbol in self._matched}
        found = {}
        for ticker, jump in jumps.items():
            if ticker not in matched and (symbol_store.get_symbol(ticker, lsedata.SOURCE) or {}).get("status") != "verified":
                logger.warning("Large move of %s to %s not used: its LSE Data symbol is not verified", ticker, jump.price)
                continue
            found[ticker] = (jump.price, jump.ts)
        return found

    def _mark_warm(self, host: _Host) -> None:
        with self._warmed:
            host.warm, host.write_at = True, None
            self._warmed.notify_all()

    async def _write_step(self) -> None:
        end = time.monotonic() + LIVE_STREAM_WRITE_INTERVAL_SECONDS
        while time.monotonic() < end and not any(h.write_at is not None and time.monotonic() >= h.write_at for h in self._hosts.values()):
            await asyncio.sleep(0.25)
        with self._lock:
            pending, self._pending = self._pending, {}
            warming = [h for h in self._hosts.values() if h.write_at is not None]
        try:
            if pending:
                await asyncio.to_thread(store_stream_prices, pending)
        finally:
            for host in warming:
                self._mark_warm(host)

    # ── connections ──────────────────────────────────────────────────────────
    async def _host_step(self, host: _Host) -> None:
        now = time.time()
        if now < host.blocked_until or not self._due(host, now):
            await asyncio.sleep(1)
            return
        host.warm, host.write_at, host.refused = False, None, False
        socket = host.socket = lsedata_stream.StreamSocket(host.name, lambda s: self._symbols(host, s), lambda t: self._on_tick(host, t))
        started = time.monotonic()
        try:
            await socket.run()
            host.retry = _RETRY_SECONDS[0]
        except lsedata_stream.StreamRefused as e:
            host.refused = True
            refusal = str(e)
            if refusal in lsedata_stream.KEY_REFUSALS:
                await asyncio.to_thread(lsedata.refuse_key, refusal)
                self._memo.pop("settings", None)
            self._block(host, _REFUSED_RETRY_SECONDS.get(refusal, _RETRY_SECONDS[1]))
            logger.warning("LSE Data refused the live price stream (%s, %s); prices come from Yahoo Finance meanwhile", host.name, refusal)
        except lsedata_stream.CONNECTION_ERRORS as e:
            if time.monotonic() - started > 60:
                host.retry = _RETRY_SECONDS[0]
            self._block(host, host.retry)
            logger.info("Live price stream (%s) lost its connection while %s (%s); next try in %ds", host.name, socket.stage, type(e).__name__, host.retry)
            host.retry = min(host.retry * 2, _RETRY_SECONDS[1])
        finally:
            with self._warmed:
                # An open page keeps the ticks it has drawn; one opened later must not start with a gap.
                for ticker in host.tickers.values():
                    self._buffers.pop(ticker, None)
                host.tickers, host.warm, host.write_at = {}, False, None
                self._warmed.notify_all()

    def _block(self, host: _Host, seconds: float) -> None:
        host.blocked_until = time.time() + seconds

    # ── tickers and their order ──────────────────────────────────────────────
    async def _ranking_step(self) -> None:
        wanted = self._settings()
        if not wanted["allowed"] or not (wanted["full_session"] or time.monotonic() - self._last_use < wanted["idle"] or self._views):
            await asyncio.sleep(0.5)
            return
        try:
            await asyncio.to_thread(self.load_ranking)
        finally:
            with self._warmed:
                self._ranking_read = True
                self._warmed.notify_all()
        end = time.monotonic() + LIVE_STREAM_RANKING_SECONDS
        while time.monotonic() < end and not self.stopping:
            await asyncio.sleep(1)

    def load_ranking(self) -> None:
        held = {t: h.get("global_shares") or 0.0 for t, h in get_combined_holdings().items() if lsedata_stream.route_for(t)}
        watched = [t for t in get_watchlist_only_tickers() if lsedata_stream.route_for(t)]
        prices = current_price_map(list(held))

        def value(ticker: str) -> float:
            price, currency = prices.get(ticker) or (None, None)
            return held[ticker] * (price or 0.0) * (get_rate_to_base(currency, cache_only=True) or 0.0)

        with self._lock:
            viewed = self._viewed()
        ranked = sorted(held, key=value, reverse=True) + watched
        companies = self._load_companies(list(dict.fromkeys(ranked + viewed)))
        with self._lock:
            self._ranked = [t for t in ranked if t in companies]
            self._companies = {**{t: c for t, c in self._companies.items() if t in self._viewed()}, **companies}

    def company_of(self, ticker: str) -> Optional[_Company]:
        return self._load_companies([ticker]).get(ticker)

    @staticmethod
    def _load_companies(tickers: list) -> dict[str, _Company]:
        routed = {t: lsedata_stream.route_for(t) for t in tickers if not is_synthetic_ticker(t)}
        routed = {t: route for t, route in routed.items() if route}
        funds = get_mutual_fund_tickers(list(routed))
        names, prices = get_company_names(list(routed)), current_price_map(list(routed))
        return {t: _Company(*route, ticker_exchange_from_suffix(t), names.get(t) or "", prices[t][0])
                for t, route in routed.items() if t not in funds and (prices.get(t) or (None,))[0]}


STREAM = LivePriceStream()
