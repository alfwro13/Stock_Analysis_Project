"""
tests/conftest.py

Session-level fixtures shared by all test modules.

The application uses a real SQLite file at config.DB_PATH.  Here we redirect
that path to a temporary file and initialise the full schema before any test
runs, so every test that reads the database finds a clean, valid schema
(but no data rows, unless a test seeds them itself).

External startup side-effects that would require live network access are
patched out:
  - run_yfinance_smoke_test  (Yahoo Finance connectivity check)
  - start_scheduler          (APScheduler background threads)
  - reload_scheduler         (reads DB and launches cron jobs)
  - shutdown_scheduler       (teardown hook)

Also patched for the lifetime of the `client` fixture: `api.routes_accounts.fetch_and_save_pulse`
— the accounts-API self-triggered live-price refresh (portfolio-totals/list-with-metrics/
holdings-list) would otherwise fire a real Yahoo Finance background fetch for any held test
ticker with no market_pulse_cache row whenever a test happens to run during real market hours.
Individual tests that want to assert on this call still work as before via their own local
`patch("api.routes_accounts.fetch_and_save_pulse")`, which layers over this one for the
duration of their own `with` block.

Same treatment for `api.routes_system.fetch_and_save_pulse`: GET /api/system/market-status
self-triggers a background refresh of the ^GSPC/^FTSE proxy tickers whenever their cached
market_state is missing/stale (market_pulse.proxy_tickers_needing_refresh()), which — unlike
the accounts case above — is unconditional on wall-clock market hours, so an unpatched test DB
(no cache rows yet) would trigger a real fetch on every single run, not just during real market
hours.

Every test also gets `notifications.nextcloud_talk.send_text_message` mocked out by default (see the autouse
`_block_real_nextcloud_send` fixture below) — a safety net on top of the per-test-file convention
of explicitly patching it, after a test class (`TestQuoteSettlementGating` in
test_intraday_orchestrator.py) that exercised real Crash/Moonshot alert dispatch end-to-end
without that patch fired two live Nextcloud Talk messages (AAPL, VOD.L) on every test run
(found 2026-07-12). `tests/test_nextcloud_dispatch.py::TestSendTextMessageCredentials`, which
unit-tests send_text_message's own real implementation against a mocked `requests.post`,
overrides this fixture with a no-op in that module.
"""

import atexit
import collections
import contextlib
import itertools
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import threading
import traceback
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

# ── Auth for tests ────────────────────────────────────────────────────────────
#    The shared `client` fixture signs in with a freshly minted session cookie and
#    CSRF token on every request. The API key is scoped to the Home Assistant
#    routes (api.deps.API_KEY_ROUTES), so it is only used by tests of that scope.
_TEST_API_KEY = "test-api-key-do-not-use-in-production"
os.environ["API_KEY"] = _TEST_API_KEY

_TEST_USERNAME = "testadmin"
_TEST_PASSWORD = "TestPassword123"
os.environ["DASHBOARD_USERNAME"] = _TEST_USERNAME
os.environ["DASHBOARD_PASSWORD"] = _TEST_PASSWORD
os.environ["DASHBOARD_PASSWORD_HASH"] = ""
os.environ.setdefault("APP_SECRET_KEY", "test-app-secret-key-do-not-use-in-production")
_TEST_APP_SECRET = os.environ["APP_SECRET_KEY"]

# ── 1. Make the project root importable ──────────────────────────────────────
PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

# ── 2. Create a temp DB file and redirect DB_PATH before any app code runs ───
#    Python caches modules, so we must mutate the module-level attribute that
#    `get_connection()` reads at call time.  Setting it here (before TestClient
#    triggers the lifespan) is sufficient because `get_connection` resolves
#    `database.DB_PATH` dynamically on every call.
_test_db_dir = Path(tempfile.mkdtemp(prefix="stock-tests-"))
# atexit runs last-registered first, so data_sources.gate's flush, registered once a test starts its writer, runs before this.
atexit.register(shutil.rmtree, _test_db_dir, ignore_errors=True)
TEST_DB_PATH = _test_db_dir / "test.db"

from db import database as _db_module        # noqa: E402
_db_module.DB_PATH = TEST_DB_PATH    # redirect before init_db()

import config as _config_module      # noqa: E402
_config_module.DB_PATH = TEST_DB_PATH

# db_schema.WATCHLIST_PATH is bound at import time from config; point it at a
# nonexistent path so init_db()'s one-time watchlist.json import is a no-op
# during tests instead of pulling in the real data/watchlist.json.
from db import schema as _db_schema_module  # noqa: E402
_db_schema_module.WATCHLIST_PATH = TEST_DB_PATH.with_suffix(".watchlist.json")
# migrate_db() rewrites stored daily bars once; it must never scan the real data/historical in a test run.
_db_schema_module.HISTORICAL_DIR = TEST_DB_PATH.with_suffix(".historical")
# resolve_fundamentals() checks Yahoo's 52-week range against stored bars; real ones must not change test results.
from data_sources import fundamentals as _fundamentals_module  # noqa: E402
from data_sources import gate as _gate_module  # noqa: E402
from data_sources import health as _health_module  # noqa: E402
from data_sources import providers as _providers_module  # noqa: E402
_fundamentals_module.HISTORICAL_DIR = _db_schema_module.HISTORICAL_DIR
_fundamentals_module.FUNDAMENTALS_DIR = TEST_DB_PATH.with_suffix(".fundamentals")
# migrate_db() deletes persisted models (macro, retired Alert Confidence Referee) once; it must never touch the real models/ in a test run.
_db_schema_module.MODELS_DIR = TEST_DB_PATH.with_suffix(".models")

# ── 3. Initialise the schema in the temp DB ───────────────────────────────────
_db_module.init_db()

# ── 4. TestClient fixture ─────────────────────────────────────────────────────
from fastapi.testclient import TestClient  # noqa: E402
from tests import suite_speed  # noqa: E402


class _SessionTestClient(TestClient):
    """Signs every request in with a fresh session and CSRF cookie unless the caller sends its own Cookie header."""

    def request(self, method, url, **kwargs):
        from itsdangerous import URLSafeSerializer
        from auth import COOKIE_NAME, create_session_token
        headers = dict(kwargs.get("headers") or {})
        sent = {name.lower() for name in headers}
        if "cookie" not in sent:
            csrf = URLSafeSerializer(_TEST_APP_SECRET, "csrftoken").dumps("test-csrf")
            cookies = {COOKIE_NAME: create_session_token(_TEST_USERNAME, False), "csrftoken": csrf}
            cookies.update({c.name: c.value for c in self.cookies.jar if c.name not in cookies})
            cookies.update(kwargs.pop("cookies", None) or {})
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
            if "x-csrftoken" not in sent:
                headers["X-CSRFToken"] = cookies["csrftoken"]
        kwargs["headers"] = headers
        return super().request(method, url, **kwargs)


@pytest.fixture(autouse=True)
def _no_upstream_lock_fetch(monkeypatch):
    """The Settings pull asks git for the upstream requirements.lock first; tests never fetch, so the pull proceeds unless a test supplies a lock."""
    monkeypatch.setattr("ops.dependency_update.incoming_lock", lambda: None)


def pytest_addoption(parser):
    parser.addoption("--shard", help="run one part of the suite, split by test file: PART/PARTS, such as 1/3")


def pytest_configure(config):
    shard = config.getoption("--shard")
    speed = suite_speed.SuiteSpeed(suite_speed.parse_shard(shard) if shard else None)
    speed.count_connections(_db_module)
    config.pluginmanager.register(speed, "suite-speed")


_fixture_db = sqlite3.connect(TEST_DB_PATH, timeout=20.0, check_same_thread=False)
atexit.register(_fixture_db.close)

# Snapshot, holdings and alert code loops over every account, so accounts left behind slow down each later test that reaches it.
_ALWAYS_RESTORED = ("accounts",)


def _rows(table):
    return {r[0]: tuple(r) for r in _fixture_db.execute(f'SELECT rowid, * FROM "{table}"')}


def _commits_by_others():
    return _fixture_db.execute("PRAGMA data_version").fetchone()[0]


@pytest.fixture(autouse=True)
def _restore_marked_tables(request):
    """A file marked `pytest.mark.restore_tables("t1", ...)` gets those tables put back after every test, so rows a test adds are removed and rows it overwrites or deletes are restored. One connection serves every test, because opening one parses the whole schema."""
    marker = request.node.get_closest_marker("restore_tables")
    version = _commits_by_others()
    before = {t: _rows(t) for t in {*_ALWAYS_RESTORED, *(marker.args if marker else ())}}
    yield
    if _commits_by_others() == version:
        return
    with _fixture_db:
        for t, old in before.items():
            now = _rows(t)
            if now == old:
                continue
            _fixture_db.executemany(f'DELETE FROM "{t}" WHERE rowid = ?', [(rowid,) for rowid, row in now.items() if old.get(rowid) != row])
            names = ", ".join(f'"{c[1]}"' for c in _fixture_db.execute(f'PRAGMA table_info("{t}")'))
            changed = [(rowid, *row[1:]) for rowid, row in old.items() if now.get(rowid) != row]
            if changed:
                _fixture_db.executemany(f'INSERT INTO "{t}" (rowid, {names}) VALUES ({", ".join("?" * len(changed[0]))})', changed)


@pytest.fixture(autouse=True, scope="module")
def _no_leftover_rows(request):
    def counts():
        return {t: _fixture_db.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in suite_speed.LOOPED_TABLES}

    before = counts()
    yield
    left = suite_speed.leftover_rows(before, counts())
    if left:
        pytest.fail(f"{request.node.nodeid} left rows in the shared test database, which slow down later tests: {left}; add the tables to its restore_tables markers", pytrace=False)


from curl_cffi import requests as _cffi_requests  # noqa: E402

_real_session_request = _cffi_requests.Session.request
_live_yahoo = {"active": False, "calls": []}


class LiveYahooRequestBlocked(Exception):
    pass


def _guarded_session_request(self, method, url, *args, **kwargs):
    if _live_yahoo["active"]:
        frames = [f for f in traceback.extract_stack() if f.filename.startswith(str(PROJECT_ROOT)) and "/tests/" not in f.filename and "/venv/" not in f.filename and Path(f.filename).name not in ("network_engine.py", "yahoo_engine.py", "yahoo_transport.py")]
        origin = "%s:%d" % (Path(frames[-1].filename).name, frames[-1].lineno) if frames else threading.current_thread().name
        _live_yahoo["calls"].append("%s [%s] from %s" % (method, getattr(self, "_retry_action_context", "") or url, origin))
        raise LiveYahooRequestBlocked("a live Yahoo request is blocked while a test runs")
    return _real_session_request(self, method, url, *args, **kwargs)


_cffi_requests.Session.request = _guarded_session_request


@pytest.fixture(autouse=True)
def _block_live_yahoo_requests():
    """Every Yahoo request goes through a curl_cffi Session, so a test that reaches the network is refused there and then failed with the URLs; a live call depends on the network and market hours, and its call-log rows are written by a background thread that no table restore can reach. A test patches the Yahoo call it triggers (a `yahoo_engine` method or `yf`)."""
    _live_yahoo["calls"].clear()
    _live_yahoo["active"] = True
    try:
        yield
        _wait_for_sentiment_refresh_worker()
    finally:
        _live_yahoo["active"] = False
        calls = list(_live_yahoo["calls"])
        _live_yahoo["calls"].clear()
    if calls:
        pytest.fail("test made %d live Yahoo request(s), patch them: %s" % (len(calls), "; ".join(calls[:3])), pytrace=False)


_ledger_price_runs = itertools.count()


@pytest.fixture(autouse=True)
def _offline_ledger_prices(monkeypatch):
    """Every ledger change rebuilds the account's past values, which asks Yahoo for full histories and stores them: here Yahoo has none, and each test gets its own empty store."""
    from accounts import ledger_price_history
    monkeypatch.setattr(ledger_price_history, "LEDGER_PRICES_DIR", TEST_DB_PATH.with_suffix(".ledger_prices") / str(next(_ledger_price_runs)))
    monkeypatch.setattr(ledger_price_history, "_fetch", lambda ticker, first_day: None)


class LiveLseDataRequestBlocked(AssertionError):
    pass


class LiveFinvizRequestBlocked(AssertionError):
    pass


@pytest.fixture(autouse=True)
def _block_live_lsedata_requests(monkeypatch):
    """LSE Data is reached only through data_sources.lsedata.fetch_body, so it is refused there: a live call would spend the operator's key quota and publish nothing a test can rely on. A test patches that name with its own invented responses."""
    from data_sources import lsedata

    def _refuse(url, *args, **kwargs):
        raise LiveLseDataRequestBlocked("a live LSE Data request is blocked while a test runs; patch data_sources.lsedata.fetch_body")

    monkeypatch.setattr(lsedata, "fetch_body", _refuse)


@pytest.fixture(autouse=True)
def _block_live_finviz_requests(monkeypatch):
    """finviz is reached only through data_sources.finviz.fetch_body, and finvizfinance gets its session from finvizfinance.util.get_session: both are refused, so a test patches fetch_body (or injects a session through finvizfinance.util._session_var) with saved pages."""
    from finvizfinance import util
    from data_sources import finviz

    def _refuse(url, *args, **kwargs):
        raise LiveFinvizRequestBlocked("a live finviz request is blocked while a test runs; patch data_sources.finviz.fetch_body")

    def _session():
        injected = util._session_var.get()
        if injected is None:
            raise LiveFinvizRequestBlocked("finvizfinance would open its own session while a test runs; inject one through finvizfinance.util._session_var")
        return injected

    monkeypatch.setattr(finviz, "fetch_body", _refuse)
    monkeypatch.setattr(util, "get_session", _session)


def _wait_for_sentiment_refresh_worker():
    """A page request can start a background chart refresh that calls Yahoo; it finishes inside the test that started it, so the live-request check and any Yahoo stub still apply to it."""
    module = sys.modules.get("news.sentiment_engine")
    deadline = time.monotonic() + 10
    while module is not None and module._IS_REFRESHING and time.monotonic() < deadline:
        time.sleep(0.02)


@pytest.fixture
def every_day_is_a_session(monkeypatch):
    """For tests whose invented bars fall on weekends or holidays, which the history writer drops."""
    import numpy as np
    monkeypatch.setattr("time_engine.closed_days", lambda exchange, days: np.zeros(len(days), dtype=bool))


@pytest.fixture
def offline_yahoo():
    """Yahoo answers every request with nothing, as when it is unreachable; for a test that reaches Yahoo through code it does not mock. A test's own patch of a Yahoo method layers over this one."""
    from data_sources.yahoo_engine import YahooEngine

    answers = {
        "get_price_history": {}, "get_intraday": {}, "get_ticker_info": None, "get_quote_snapshot": None,
        "get_options_expirations": None, "get_options_chain": None, "get_news": None,
        "get_insider_transactions": None, "get_upgrades_downgrades": None, "get_analyst_estimates": None, "get_earnings_dates": None, "get_fund_holdings": None,
        "get_fund_sector_weightings": None, "get_ticker_actions": None, "get_unadjusted_history": None,
        "get_annual_financials": (None, None, None), "get_trailing_cash_flow": None, "fetch_fx_rate": None,
        "get_single_ticker_history": None, "search_ticker": None,
    }
    with contextlib.ExitStack() as stack:
        for name, answer in answers.items():
            stack.enter_context(patch.object(YahooEngine, name, MagicMock(return_value=answer)))
        yield
        _wait_for_sentiment_refresh_worker()


@pytest.fixture(autouse=True)
def _block_real_nextcloud_send():
    """Session-wide safety net: no test should ever be able to dispatch a real Nextcloud Talk
    message, regardless of whether it remembered to mock the send path itself. A test asserting
    on send/dispatch behavior uses its own local `with patch(...)`, which shadows this one for
    the duration of its `with` block, so this only guards the tests that forgot to."""
    with patch("notifications.notification_engine.nextcloud_talk.send_text_message", return_value=True):
        yield


class InlineNotices:
    def submit(self, fn, *args):
        fn(*args)


@pytest.fixture(autouse=True)
def _data_source_health_notices_inline(monkeypatch):
    """The notice thread would write to the test database after the test that caused the notice has ended."""
    monkeypatch.setattr("data_sources.health._notices", InlineNotices())


@pytest.fixture(autouse=True)
def _block_background_totals_refresh():
    """The portfolio-totals cache queues its recompute on a cache-refresh worker; a stray worker would read the shared test DB while other tests run and outlive the session. A test asserting on the queueing patches `portfolio_metrics_engine.request_cache_refresh` itself."""
    with patch("accounts.portfolio_metrics_engine.request_cache_refresh"):
        yield


@pytest.fixture(autouse=True)
def _block_analyst_estimates_refresh():
    """Opening Stock Detail queues a Yahoo fetch of analyst estimates on a cache-refresh worker, which would outlive the test's Yahoo guard. A test asserting on the queueing patches `data_sources.analyst.request_cache_refresh` itself."""
    with patch("data_sources.analyst.request_cache_refresh", return_value=None):
        yield


@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    """The limiter is process-wide, so the suite's request count would otherwise build up across tests and trip a per-minute cap on a fast runner."""
    from api.deps import limiter
    limiter.reset()
    yield
    limiter.reset()


@pytest.fixture(scope="session")
def client():
    """
    A session-scoped FastAPI TestClient with network/scheduler side-effects
    mocked out.  The client shares the temp DB initialised above.
    """
    with (
        patch("main.run_yfinance_smoke_test"),
        patch("main.start_scheduler"),
        patch("main.reload_scheduler"),
        patch("main.STREAM.start"),
        patch("main.shutdown_scheduler"),
        patch("main.harden_runtime_permissions"),
        patch("main.resume_interrupted_scans"),
        patch("main.clean_interrupted_backup"),
        patch("api.routes_accounts.fetch_and_save_pulse"),
        patch("api.routes_system.fetch_and_save_pulse"),
    ):
        import main as _main_module
        with _SessionTestClient(
            _main_module.app,
            base_url="http://localhost",
            raise_server_exceptions=False,
        ) as c:
            yield c


@pytest.fixture
def auth_cookies():
    """A valid session cookie plus a matching CSRF cookie, minted fresh so they never expire mid-suite."""
    from itsdangerous import URLSafeSerializer
    from auth import COOKIE_NAME, create_session_token
    csrf = URLSafeSerializer(_TEST_APP_SECRET, "csrftoken").dumps("test-csrf")
    return {COOKIE_NAME: create_session_token(_TEST_USERNAME, False), "csrftoken": csrf}


@pytest.fixture
def step_up_headers(auth_cookies):
    """Request headers that carry a session and a fresh step-up cookie, for confirm-gated routes."""
    from auth import COOKIE_NAME, STEP_UP_COOKIE_NAME, create_step_up_token
    cookies = {**auth_cookies, STEP_UP_COOKIE_NAME: create_step_up_token(auth_cookies[COOKIE_NAME])}
    return {
        "Cookie": "; ".join(f"{k}={v}" for k, v in cookies.items()),
        "X-CSRFToken": auth_cookies["csrftoken"],
    }


@pytest.fixture(scope="session")
def raw_client():
    """
    Session-scoped unauthenticated client — no X-API-Key, redirects NOT followed.
    Use for auth middleware tests and other tests where you need to see 302s.
    Do NOT use for tests that trigger a server-set session cookie; those should
    create their own client via _fresh_client() to avoid cookie-jar contamination.
    """
    with (
        patch("main.run_yfinance_smoke_test"),
        patch("main.start_scheduler"),
        patch("main.reload_scheduler"),
        patch("main.shutdown_scheduler"),
        patch("main.harden_runtime_permissions"),
        patch("main.resume_interrupted_scans"),
        patch("main.clean_interrupted_backup"),
    ):
        import main as _main_module
        with TestClient(_main_module.app, base_url="http://localhost", raise_server_exceptions=False, follow_redirects=False) as c:
            yield c


@pytest.fixture(scope="session")
def test_username():
    return _TEST_USERNAME


@pytest.fixture(scope="session")
def test_password():
    return _TEST_PASSWORD


@pytest.fixture(autouse=True)
def _block_yahoo_session_lookup():
    with patch("data_sources.yahoo_engine.YahooEngine.get_session_shape", return_value=None):
        yield


@pytest.fixture(autouse=True)
def _reset_holdings_list_cache():
    from accounts import portfolio_metrics_engine

    portfolio_metrics_engine.invalidate_holdings_list_cache()
    yield
    portfolio_metrics_engine.invalidate_holdings_list_cache()


@pytest.fixture(autouse=True)
def _empty_talk_retry_queue():
    """A failed Talk message stays queued in memory, and the next notify() of any later test would send it too once its retry is due."""
    from notifications import notification_engine

    notification_engine._pending_talk.clear()
    yield
    notification_engine._pending_talk.clear()


@pytest.fixture(autouse=True)
def _block_navigation_cache_refresh():
    from helpers import cache_refresh_helpers

    with cache_refresh_helpers._lock:
        cache_refresh_helpers._retry_after.clear()
    try:
        with patch("helpers.cache_refresh_helpers.request_cache_refresh"):
            yield
    finally:
        with cache_refresh_helpers._lock:
            cache_refresh_helpers._retry_after.clear()


@pytest.fixture(autouse=True)
def _isolate_regime_caches(tmp_path):
    """A test that reaches `run_price_regime_hmm()` without patching the cache path would write its synthetic series over the real `data/historical` regime cache."""
    with patch("macro.regime_engine._HMM_CACHE_PATH", tmp_path / "SPY_hmm.parquet"):
        yield


@pytest.fixture(autouse=True)
def _isolate_recent_bars(tmp_path):
    """Every daily-history write also stores the ticker's newest bars; tests reuse tickers with other prices, so each gets its own folder."""
    folder = tmp_path.with_name(f"{tmp_path.name}-recent-bars")
    with patch("data_sources.recent_bars.RECENT_BARS_DIR", folder), patch("ops.maintenance_engine.RECENT_BARS_DIR", folder), \
         patch("universe.profile_engine.RECENT_BARS_DIR", folder):
        yield


@pytest.fixture(autouse=True)
def _block_explicit_fx_refresh():
    from helpers.portfolio_service import refresh_fx_rates
    with patch("helpers.portfolio_service.refresh_fx_rates"):
        yield refresh_fx_rates


@pytest.fixture
def fake_inference_df():
    """Factory for a quant_signals + fundamentals + sector frame in the shape the ML engines read from SQL."""
    import numpy as np
    import pandas as pd

    def build(tickers, date_str="2026-01-01"):
        rng = np.random.default_rng(7)
        n = len(tickers)
        return pd.DataFrame({
            "ticker": tickers, "date": [date_str] * n,
            "close_price": 100.0 + rng.normal(0, 5, n), "volume": 1_000_000 + rng.normal(0, 1000, n),
            "rsi_14": 50.0 + rng.normal(0, 5, n), "macd": rng.normal(0, 1, n),
            "macd_signal": rng.normal(0, 1, n), "macd_hist": rng.normal(0, 1, n),
            "sma_50": 95.0 + rng.normal(0, 5, n), "sma_200": 90.0 + rng.normal(0, 5, n),
            "volume_surge": [0] * n, "bullish_cross": [0] * n,
            "mom_1m": rng.normal(0, 0.05, n), "mom_3m": rng.normal(0, 0.1, n),
            "mom_6m": rng.normal(0, 0.15, n), "mom_12m_skip1m": rng.normal(0, 0.2, n),
            "atr_pct": 0.02 + abs(rng.normal(0, 0.005, n)), "hist_vol_20": 0.2 + abs(rng.normal(0, 0.05, n)),
            "rel_strength_5d": rng.normal(0, 0.02, n), "rel_strength_20d": rng.normal(0, 0.03, n),
            "trailing_pe": 15.0 + rng.normal(0, 3, n), "price_to_book": 2.0 + rng.normal(0, 0.5, n),
            "profit_margin": 0.1 + rng.normal(0, 0.02, n), "roe": 0.15 + rng.normal(0, 0.03, n),
            "revenue_growth": 0.08 + rng.normal(0, 0.02, n), "debt_to_equity": 30.0 + rng.normal(0, 10, n),
            "sector": ["Technology"] * n,
        })

    return build


class FakeSource:
    """A router source answering from a script and recording every call; `fetch_many` exists only when bulk=True."""

    def __init__(self, name: str, bulk: bool = False):
        self.name = name
        self.label = name
        self.capabilities = {}
        self.unavailable_reason = None
        self.answers: dict = {}
        self.calls: list = []
        if bulk:
            self.fetch_many = self._fetch_many

    def unavailable(self):
        return self.unavailable_reason

    def answer(self, dataset, value, ticker=None):
        """Script an authoritative answer (an empty value included); ticker=None answers every ticker."""
        from data_sources.types import Fetched

        self.answers[(dataset, ticker)] = Fetched(value=value, source=self.name, fetched_at=1.0)

    def fail(self, dataset, ticker=None):
        self.answers[(dataset, ticker)] = None

    def _scripted(self, dataset, ticker):
        key = (dataset, ticker) if (dataset, ticker) in self.answers else (dataset, None)
        return self.answers.get(key)

    def fetch(self, dataset, ticker, **params):
        self.calls.append(("fetch", dataset, ticker, params))
        return self._scripted(dataset, ticker)

    def _fetch_many(self, dataset, tickers, **params):
        self.calls.append(("fetch_many", dataset, list(tickers), params))
        found = {t: self._scripted(dataset, t) for t in tickers}
        return {t: f for t, f in found.items() if f is not None}


class FakeSources:
    def __init__(self):
        self.sources: dict[str, FakeSource] = {}

    def add(self, name: str, *, bulk: bool = False, routed: bool = True) -> FakeSource:
        """Register a source declaring every dataset x market; routed=True puts it on every route, in registration order."""
        from data_sources import registry
        from data_sources.types import Dataset, Market

        source = FakeSource(name, bulk)
        source.capabilities = {d: frozenset(Market) for d in Dataset}
        self.sources[name] = source
        registry.ADAPTERS[name] = source
        if routed:
            for dataset in Dataset:
                for market in Market:
                    self.route(dataset, market, *registry.chain(dataset, market), name)
        return source

    def route(self, dataset, market, *names: str) -> None:
        from data_sources import registry

        registry.ROUTES[(dataset, market)] = tuple(dict.fromkeys(names))

    def calls(self) -> list:
        return [(n, c) for n, s in self.sources.items() for c in s.calls]


@pytest.fixture
def fake_sources(monkeypatch):
    """Replaces the registry's ROUTES and ADAPTERS with empty ones for the test; add() registers fake sources."""
    from data_sources import registry

    monkeypatch.setattr(registry, "ROUTES", {})
    monkeypatch.setattr(registry, "ADAPTERS", {})
    return FakeSources()


@pytest.fixture(autouse=True)
def _no_quote_fetch_memory():
    """The live-quote back-off and fallback round clock are process-wide: one test's failed fetch would silence the next test's fetch of the same ticker."""
    def clear():
        pulse_write = sys.modules.get("markets.market_pulse_write")
        if pulse_write is not None:
            pulse_write._failed_at.clear()
            pulse_write._fallback_waiting.clear()
            pulse_write._fallback_round_at = None
            pulse_write.futures._ratios.clear()

    clear()
    yield
    clear()


class LiveLseDataStreamBlocked(OSError):
    pass


@pytest.fixture(autouse=True)
def _block_live_lsedata_stream(monkeypatch):
    """The live price stream opens its socket only through data_sources.lsedata_stream._open; a test patches that name with a fake socket."""
    from data_sources import lsedata_stream

    def _refuse(host):
        raise LiveLseDataStreamBlocked("a live LSE Data stream is blocked while a test runs; patch data_sources.lsedata_stream._open")

    monkeypatch.setattr(lsedata_stream, "_open", _refuse)


ProviderCall = collections.namedtuple("ProviderCall", "source status dataset problem format_changed")
_real_call_stored = _health_module.call_stored


class _RecordingGate:
    def __init__(self, source, calls):
        self.source, self.calls = source, calls

    def record_call(self, interface, status, *, dataset=None, problem=None, format_changed=False, **kwargs):
        self.calls.append(ProviderCall(self.source, status, dataset, problem, format_changed))


@pytest.fixture(autouse=True)
def provider_calls(monkeypatch):
    """Outcomes `watch()` and `record()` report, kept in a list instead of stored; no stored call raises a health warning either, so engine and adapter tests leave no alert or notification behind. `live_provider_health` turns both back on."""
    calls = []
    monkeypatch.setattr(_providers_module, "_GATES", {source: _RecordingGate(source, calls) for source in _providers_module._GATES})
    monkeypatch.setattr(_health_module, "call_stored", lambda *args: None)
    return calls


@pytest.fixture
def live_provider_health(monkeypatch, provider_calls):
    """Real gates, writer thread and warnings, with fresh process state. A test using it restores the tables they write."""
    _gate_module.flush()
    # Adapter tests store failed Yahoo, finviz and LSE Data calls, so a streak may be left over.
    conn = _db_module.get_connection()
    try:
        conn.execute("UPDATE data_source_state SET consecutive_failures = 0, last_failure_at = NULL, last_failure = NULL")
        conn.commit()
    finally:
        conn.close()
    monkeypatch.setattr(_providers_module, "_GATES", {
        source: _gate_module.ProviderGate(source, cooldown_seconds=0.0, persist_cooldown=True) for source in _providers_module.WATCHED_PROVIDERS})
    monkeypatch.setattr(_health_module, "call_stored", _real_call_stored)
    monkeypatch.setattr(_health_module, "_open", None)
    monkeypatch.setattr(_health_module, "_parse_failures", {})
    monkeypatch.setattr(_health_module, "_redirects", {})
    yield
    _gate_module.flush()
