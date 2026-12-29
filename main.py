import asyncio
import gc
import logging
import os
import re
import secrets
import sys
import threading
from contextlib import suppress
from time import perf_counter
import uvicorn
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import RedirectResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from contextlib import asynccontextmanager

from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette_csrf import CSRFMiddleware
from uvicorn.main import STARTUP_FAILURE

from constants import GC_GEN0_THRESHOLD, GC_GEN1_THRESHOLD, GC_GEN2_THRESHOLD, GC_SLOW_FULL_COLLECTION_SECONDS, GRACEFUL_SHUTDOWN_SECONDS
from config import ALLOWED_HOSTS, BASE_DIR, BIND_HOST, FRAME_ANCESTORS, MCP_PUBLIC_HOST, PORT, SERVER_URL, load_config
from api.deps import API_KEY_ROUTES, RestoreInProgress, restore_busy_response
from auth import COOKIE_NAME, cookie_secure, verify_session_token, verify_embed_token
from api.routes import limiter
from db.database import init_db
from markets.live_price_stream import STREAM
from markets import market_pulse_write
from ops.backup_engine import clean_interrupted_backup
from scheduling.scheduler_engine import start_scheduler, shutdown_scheduler, reload_scheduler, resume_interrupted_scans, start_model_compatibility_guard
from log_config import configure_console_logging, configure_file_logging, uvicorn_log_config
from utils import _request_counts, _request_stages, harden_runtime_permissions

from api.routes import api_router, end_log_streams
from pages.page_routes import page_router
from data_engine import run_yfinance_smoke_test
import mcp_server
import memory_helpers
from mcp_server import events as mcp_events, research as mcp_research

configure_console_logging()
logger = logging.getLogger(__name__)

configure_file_logging(load_config())

_TRUSTED_HOSTS = sorted({*ALLOWED_HOSTS, "localhost", "127.0.0.1", *([MCP_PUBLIC_HOST] if MCP_PUBLIC_HOST else [])})

_TIMED_ROUTES = {
    "/portfolio", "/watchlist", "/stock/{ticker}",
    "/api/intraday-chart/refresh",
    "/api/accounts/portfolio-totals", "/api/accounts/list-with-metrics",
    "/api/accounts/holdings-list", "/api/accounts/other-accounts-list",
}


_IDLE_FRAME_FILES = frozenset({"threading.py", "selectors.py", "queue.py", "socket.py", "ssl.py"})
_IDLE_FRAME_FUNCTIONS = frozenset({("thread.py", "_worker")})  # a pool worker blocked in the C SimpleQueue.get() has no deeper Python frame
_BUSY_THREADS_LOGGED = 6


def _frame_label(frame, project_root):
    filename = os.path.abspath(frame.f_code.co_filename)
    marker = os.sep + "site-packages" + os.sep
    if marker in filename:
        name = filename.split(marker, 1)[1]
    elif filename.startswith(project_root):
        name = filename[len(project_root):]
    else:
        name = os.path.basename(filename)
    return f"{name}:{frame.f_code.co_name}:{frame.f_lineno}"


class _EventLoopLagSampler:
    """Samples the loop thread, the other threads that are not parked in a wait, and GC pause time: a thread holding the GIL or a long collection stalls the loop without leaving a project frame on its stack."""

    def __init__(self, loop_thread_id):
        self._loop_thread_id = loop_thread_id
        self._condition = threading.Condition()
        self._generation = 0
        self._deadline = 0.0
        self._sample = None
        self._stopped = False
        self._gc_state = (0.0, None)  # (finished pauses in seconds, start of the running collection); one tuple, so the loop thread never reads a half-updated pair
        self._project_root = os.path.dirname(os.path.abspath(__file__)) + os.sep
        self._thread = threading.Thread(target=self._run, name="event-loop-lag-sampler", daemon=True)

    def start(self):
        gc.callbacks.append(self._on_gc)
        self._thread.start()

    def _on_gc(self, phase, info):
        finished, started = self._gc_state
        if phase == "start":
            self._gc_state = (finished, perf_counter())
        elif started is not None:
            elapsed = perf_counter() - started
            self._gc_state = (finished + elapsed, None)
            if info.get("generation") == 2 and elapsed > GC_SLOW_FULL_COLLECTION_SECONDS:
                logger.info("gc_full_collection duration_ms=%.0f collected=%d uncollectable=%d", elapsed * 1000, info.get("collected", 0), info.get("uncollectable", 0))

    @property
    def gc_seconds(self):
        """GC pause time so far, including a collection whose stop callback has not run: the interpreter can switch to the loop thread between the end of a collection and that callback."""
        finished, started = self._gc_state
        return finished if started is None else finished + perf_counter() - started

    def arm(self, deadline):
        with self._condition:
            self._generation += 1
            self._deadline = deadline
            self._sample = None
            self._condition.notify()
            return self._generation

    def sample(self, generation):
        with self._condition:
            return self._sample if generation == self._generation else None

    def stop(self):
        with suppress(ValueError):
            gc.callbacks.remove(self._on_gc)
        with self._condition:
            self._stopped = True
            self._condition.notify()
        self._thread.join(timeout=1)

    def _project_frames(self, frame, limit):
        locations = []
        while frame is not None and len(locations) < limit:
            filename = os.path.abspath(frame.f_code.co_filename)
            if filename.startswith(self._project_root):
                relative = filename[len(self._project_root):]
                if not relative.startswith(("venv" + os.sep, ".venv" + os.sep)):
                    locations.append(f"{relative}:{frame.f_code.co_name}:{frame.f_lineno}")
            frame = frame.f_back
        return locations

    def _busy_threads(self, frames):
        names = {t.ident: t.name for t in threading.enumerate()}
        busy = []
        for ident, frame in frames.items():
            if ident in (self._loop_thread_id, threading.get_ident()):
                continue
            filename = os.path.basename(frame.f_code.co_filename)
            if filename in _IDLE_FRAME_FILES or (filename, frame.f_code.co_name) in _IDLE_FRAME_FUNCTIONS:
                continue
            label = f"{names.get(ident, ident)}@{_frame_label(frame, self._project_root)}"
            project = self._project_frames(frame, 1)
            if project and not label.endswith("@" + project[0]):
                label += "<" + project[0]
            busy.append(label)
            if len(busy) == _BUSY_THREADS_LOGGED:
                break
        return busy

    def _run(self):
        while True:
            with self._condition:
                while not self._stopped:
                    generation = self._generation
                    if not generation:
                        self._condition.wait()
                        continue
                    remaining = self._deadline + 0.1 - perf_counter()
                    if remaining > 0:
                        self._condition.wait(timeout=remaining)
                        continue
                    break
                if self._stopped:
                    return
            frames = sys._current_frames()
            loop_frame = frames.get(self._loop_thread_id)
            try:
                sample = {
                    "stack": self._project_frames(loop_frame, 12),
                    "loop_frame": _frame_label(loop_frame, self._project_root) if loop_frame is not None else "unavailable",
                    "busy": self._busy_threads(frames),
                }
            finally:
                # A held frame keeps its locals alive after the function returns, including a cursor with an unfinished statement, which pins the SQLite write lock.
                frames.clear()
                del loop_frame
            with self._condition:
                if generation == self._generation:
                    self._sample = sample
                    self._condition.wait_for(lambda: generation != self._generation or self._stopped)


async def _watch_event_loop_lag():
    loop = asyncio.get_running_loop()
    sampler = _EventLoopLagSampler(threading.get_ident())
    sampler.start()
    try:
        while True:
            target = loop.time() + 0.25
            gc_before = sampler.gc_seconds
            generation = sampler.arm(perf_counter() + 0.25)
            await asyncio.sleep(0.25)
            lag_ms = max(0.0, (loop.time() - target) * 1000)
            if lag_ms >= 100:
                sample = sampler.sample(generation)
                locations = sample["stack"] if sample else []
                logger.warning(
                    "event_loop_lag lag_ms=%.1f suspected_blocker=%s callers=%s loop_frame=%s gc_ms=%.1f busy_threads=%s",
                    lag_ms,
                    locations[0] if locations else "unavailable",
                    ">".join(locations[1:]) if len(locations) > 1 else "unavailable",
                    sample["loop_frame"] if sample else "unavailable",
                    (sampler.gc_seconds - gc_before) * 1000,
                    (";".join(sample["busy"]) or "none") if sample else "unavailable",
                )
    finally:
        sampler.stop()


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Initializing application lifecycle...")
    harden_runtime_permissions(BASE_DIR)
    init_db()
    from mcp_server.freshness import record_live_since
    record_live_since()
    from utils import notify_requirements_drift
    notify_requirements_drift()
    run_yfinance_smoke_test()
    start_scheduler()
    reload_scheduler()
    start_model_compatibility_guard()
    gc.collect()
    gc.freeze()
    gc.set_threshold(GC_GEN0_THRESHOLD, GC_GEN1_THRESHOLD, GC_GEN2_THRESHOLD)
    logger.info("gc_tuned frozen_objects=%d thresholds=%d,%d,%d", gc.get_freeze_count(), GC_GEN0_THRESHOLD, GC_GEN1_THRESHOLD, GC_GEN2_THRESHOLD)
    threading.Thread(target=resume_interrupted_scans, daemon=True).start()
    threading.Thread(target=clean_interrupted_backup, daemon=True).start()
    STREAM.start()
    lag_task = asyncio.create_task(_watch_event_loop_lag())
    try:
        async with mcp_server.run(_TRUSTED_HOSTS):
            yield
            CancelledRequestLogger.log_in_flight()
    finally:
        lag_task.cancel()
        with suppress(asyncio.CancelledError):
            await lag_task
        mcp_events.flush_changes()
        mcp_research.stop_all()
        STREAM.stop()
        shutdown_scheduler()
    logger.info("Application lifecycle terminated safely.")


app = FastAPI(title="Quantamental Dashboard", lifespan=lifespan)


@app.middleware("http")
async def request_timing_middleware(request: Request, call_next):
    path = request.scope["path"]
    route_path = "/stock/{ticker}" if path.startswith("/stock/") and path.count("/") == 2 else path
    if route_path not in _TIMED_ROUTES:
        return await call_next(request)
    started = perf_counter()
    stages = []
    counts = {}
    response = None
    token = _request_stages.set(stages)
    counts_token = _request_counts.set(counts)
    try:
        response = await call_next(request)
        return response
    finally:
        _request_stages.reset(token)
        _request_counts.reset(counts_token)
        duration_ms = (perf_counter() - started) * 1000
        totals = {}
        for name, elapsed_ms in stages:
            totals[name] = totals.get(name, 0.0) + elapsed_ms
        if response is not None:
            response.headers["Server-Timing"] = ", ".join(
                [f"app;dur={duration_ms:.1f}"]
                + [f"{name};dur={value:.1f}" for name, value in sorted(totals.items())]
            )
        logger.log(
            logging.INFO if duration_ms >= 1000 or counts else logging.DEBUG,
            "request_timing route=%s method=%s status=%s duration_ms=%.1f stages_ms=%s counts=%s",
            route_path, request.method, response.status_code if response else 500, duration_ms,
            ",".join(f"{name}:{value:.1f}" for name, value in sorted(totals.items())),
            ",".join(f"{name}:{value}" for name, value in sorted(counts.items())),
        )


app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)


async def _validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    # FastAPI's default handler echoes each rejected `input`; an inf/nan there makes JSONResponse raise, turning the 422 into a 500.
    detail = [{key: value for key, value in error.items() if key not in ("input", "ctx")} for error in exc.errors()]
    return JSONResponse(status_code=422, content={"detail": detail})


app.add_exception_handler(RequestValidationError, _validation_error_handler)


async def _restore_in_progress_handler(request: Request, exc: RestoreInProgress) -> JSONResponse:
    return restore_busy_response(force=True)


app.add_exception_handler(RestoreInProgress, _restore_in_progress_handler)
app.add_middleware(SlowAPIMiddleware)
app.add_middleware(
    CSRFMiddleware,
    secret=os.environ.get("APP_SECRET_KEY") or secrets.token_hex(32),
    sensitive_cookies={"session"},   # only enforce when a session cookie is present
    exempt_urls=[re.compile(r"^/api/(login|request-password-reset|reset-password)$")],
    cookie_httponly=False,           # JS must be able to read it
    cookie_samesite="lax",
    cookie_secure=cookie_secure(),
)

# Paths that never require a session
_EXEMPT = {"/login", "/api/login", "/reset-password", "/api/request-password-reset", "/api/reset-password"}
_EXEMPT_PREFIXES = ("/static/", "/assets/", "/rss/")

# Paths accessible with a valid session even when password is still default
_CHANGE_PW_PATHS = {"/change-password", "/api/change-password"}

# Pages embeddable via ?embed=true (e.g. Home Assistant iframe) — the embed token only bypasses login here
_EMBED_PATHS = {"/portfolio", "/watchlist"}
_EMBED_PATH_PREFIXES = ("/stock/",)


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    path = request.scope["path"]

    # Static files, login, and password-reset routes are always public
    if path in _EXEMPT or any(path.startswith(p) for p in _EXEMPT_PREFIXES):
        return await call_next(request)

    if path == mcp_server.MCP_PATH or path.startswith(mcp_server.MCP_PATH + "/"):
        rejection = await run_in_threadpool(mcp_server.auth_failure, request)
        return rejection if rejection is not None else await call_next(request)

    # The OAuth routes authenticate themselves and answer 404 on any host but MCP_PUBLIC_HOST
    if path in mcp_server.OAUTH_PATHS:
        return await call_next(request)

    # API key: only the routes in API_KEY_ROUTES, so a leaked key cannot read pages or settings
    api_key = request.headers.get("X-API-Key", "")
    if api_key:
        expected = os.environ.get("API_KEY", "")
        if not (expected and secrets.compare_digest(api_key.encode(), expected.encode())):
            return JSONResponse({"detail": "Invalid API key"}, status_code=401)
        if (request.method, path) not in API_KEY_ROUTES:
            return JSONResponse({"detail": "The API key cannot be used on this route"}, status_code=403)
        return await call_next(request)

    # Embed token authentication — GET only, scoped to the embeddable pages, requires embed=true
    is_embed_path = path in _EMBED_PATHS or any(path.startswith(p) for p in _EMBED_PATH_PREFIXES)
    if (
        request.method == "GET"
        and is_embed_path
        and request.query_params.get("embed", "").lower() == "true"
        and verify_embed_token(request.query_params.get("embed_token", ""))
    ):
        return await call_next(request)

    # Session cookie authentication
    token = request.cookies.get(COOKIE_NAME, "")
    if not token or not verify_session_token(token):
        return RedirectResponse(f"/login?next={path}", status_code=302)

    # Force password change when only the default "changeme" plaintext password is set
    if (
        path not in _CHANGE_PW_PATHS
        and not os.environ.get("DASHBOARD_PASSWORD_HASH")
        and os.environ.get("DASHBOARD_PASSWORD") == "changeme"
    ):
        return RedirectResponse("/change-password", status_code=302)

    return await call_next(request)


app.add_middleware(
    TrustedHostMiddleware,
    allowed_hosts=_TRUSTED_HOSTS,
)

_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-XSS-Protection": "0",
    "X-Robots-Tag": "none",
    "Content-Security-Policy": "; ".join([
        "default-src 'self'",
        "script-src 'self' 'unsafe-inline'",
        "style-src 'self' 'unsafe-inline'",
        "img-src 'self' data: blob:",
        "font-src 'self' data:",
        "object-src 'none'",
        "base-uri 'self'",
        "form-action 'self'",
        "frame-ancestors " + " ".join(["'self'", *FRAME_ANCESTORS]),
    ]),
}


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    response = await call_next(request)
    for name, value in _SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)
    return response


class CancelledRequestLogger:
    """Names each request uvicorn cancels when the graceful-shutdown timeout runs out (uvicorn itself logs only the count), and at lifespan shutdown names the requests still running: one blocked in a worker thread or a stream never sees the cancel."""

    _in_flight: dict = {}

    def __init__(self, app):
        self.app = app

    @classmethod
    def log_in_flight(cls) -> None:
        now = perf_counter()
        for method, path, started in list(cls._in_flight.values()):
            logger.warning("Request still running at shutdown after %.1f s: %s %s", now - started, method, path)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = perf_counter()
        key = object()
        self._in_flight[key] = (scope["method"], scope["path"], started)
        try:
            await self.app(scope, receive, send)
        except asyncio.CancelledError:
            logger.warning("Request cancelled after %.1f s: %s %s", perf_counter() - started, scope["method"], scope["path"])
            raise
        finally:
            self._in_flight.pop(key, None)


app.add_middleware(CancelledRequestLogger)
# Registered after every other middleware so it is the outermost layer: no cookie, header or key is read before it.
app.add_middleware(mcp_server.PublicHostGuard, public_host=MCP_PUBLIC_HOST)
mcp_server.warn_if_proxy_untrusted(MCP_PUBLIC_HOST)


app.mount("/assets", StaticFiles(directory="assets"), name="assets")
app.mount("/static", StaticFiles(directory="static"), name="static")

app.add_route(mcp_server.MCP_PATH, mcp_server.endpoint, include_in_schema=False)
for _oauth_path, _oauth_handler, _oauth_methods in mcp_server.OAUTH_ROUTES:
    app.add_route(_oauth_path, _oauth_handler, methods=_oauth_methods, include_in_schema=False)
app.include_router(api_router)
app.include_router(page_router)


_SD_LISTEN_FDS_START = 3


def systemd_listen_fd() -> int | None:
    """The listening socket a systemd .socket unit hands over: it stays open across restarts, so connections queue instead of being refused."""
    if os.environ.get("LISTEN_PID") != str(os.getpid()) or os.environ.get("LISTEN_FDS") != "1":
        return None
    return _SD_LISTEN_FDS_START


class WebServer(uvicorn.Server):
    """uvicorn waits for open requests before it runs the lifespan shutdown, so the long-lived MCP streams, Stock Detail live views and live log views, and a slow Market Pulse fetch, are ended here, ahead of that wait."""

    async def shutdown(self, sockets=None) -> None:
        mcp_server.end_listen_streams()
        STREAM.end_views()
        end_log_streams()
        market_pulse_write.end_fetches()
        await super().shutdown(sockets)


if __name__ == "__main__":
    if not memory_helpers.set_huge_pages(False):
        logger.warning("Could not switch transparent huge pages off for this process: memory may grow over days.")
    listen_fd = systemd_listen_fd()
    if listen_fd is None:
        logger.info("Starting Quantamental Web Server at %s:%s...", SERVER_URL, PORT)
        bind = {"host": BIND_HOST, "port": PORT}
    else:
        logger.info("Starting Quantamental Web Server on the socket held by systemd (%s)...", SERVER_URL)
        bind = {"fd": listen_fd}
    web_server = WebServer(uvicorn.Config(app, **bind, timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_SECONDS, log_config=uvicorn_log_config()))
    with suppress(KeyboardInterrupt):
        web_server.run()
    if not web_server.started:
        sys.exit(STARTUP_FAILURE)
