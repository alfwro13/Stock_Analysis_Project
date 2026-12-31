"""
tests/test_profile_engine.py — Profile Engine Tests

Regression guard for the missing `import time` / `import random` bug that
caused the Fundamentals Profiler APScheduler job to crash with NameError
at the `time.sleep(random.uniform(...))` call inside run_profile_audit.

Covers:
  • Module imports cleanly — no NameError for `time` or `random`
  • run_profile_audit: empty DB → exits immediately, no crash, no sleep calls
  • update_single_profile: blacklisted ticker → returns False without DB touch
  • update_single_profile: an empty Yahoo answer is a strike; the 5th consecutive one blacklists
  • update_single_profile: a failed Yahoo call (exception) never blacklists or strikes
  • update_single_profile: a valid payload clears the ticker's strikes
  • update_single_profile: valid Yahoo payload → upserts to asset_profiles, True
  • count_pending_profiles: empty DB → 0
  • get_profiler_queue_breakdown: empty DB → all counts 0
  • queue: blacklisted/synthetic/ignored tickers are neither counted nor picked
  • batch: Portfolio/Watchlist first, then never-profiled, then oldest verification
  • breakdown: runs/days to clear from batch size and schedule
  • scheduling.scheduler_jobs.run_fundamentals_profiler() — runner-level wiring
  • blacklist purge: leftover parquet/fundamentals files and re-created rows are removed,
    protected (held/watched/ledger/registry) tickers are not
  • manual un-blacklist: remove_from_blacklist() and the /api/universe/blacklist routes
  • universe-history strikes: one per UTC day, cleared by a written bar, 5th blacklists and purges,
    protected tickers never struck, independent of the profiler's own strikes
"""

import inspect
import json
import re
import sqlite3
from unittest.mock import patch, MagicMock

import pytest

from db import database

pytestmark = pytest.mark.restore_tables("asset_profiles", "scheduler_run_log", "system_notifications", "profile_empty_strikes")


# ── Regression: module must import without NameError ─────────────────────────

class TestModuleImports:

    def test_time_module_is_imported(self):
        """profile_engine source must contain `import time` — regression for the NameError bug."""
        from universe import profile_engine
        src = inspect.getsource(profile_engine)
        assert "import time" in src, "profile_engine is missing `import time`"

    def test_random_module_is_imported(self):
        """profile_engine source must contain `import random`."""
        from universe import profile_engine
        src = inspect.getsource(profile_engine)
        assert "import random" in src, "profile_engine is missing `import random`"

    def test_time_sleep_is_callable_from_module(self):
        """time.sleep must be reachable from profile_engine's namespace at runtime."""
        from universe import profile_engine
        import time as _time
        assert profile_engine.time is _time
        assert callable(profile_engine.time.sleep)

    def test_random_uniform_is_callable_from_module(self):
        """random.uniform must be reachable from profile_engine's namespace at runtime."""
        from universe import profile_engine
        import random as _random
        assert profile_engine.random is _random
        assert callable(profile_engine.random.uniform)


# ── run_profile_audit ─────────────────────────────────────────────────────────

class TestRunProfileAudit:

    def test_empty_db_returns_cleanly(self):
        """With no tickers in the DB the audit logs 'up-to-date' and returns without error."""
        from universe.profile_engine import run_profile_audit
        run_profile_audit(limit=10)

    def test_empty_queue_does_not_call_sleep(self):
        """When the DB query returns no tickers to update, time.sleep must never be invoked."""
        from unittest.mock import MagicMock
        from universe.profile_engine import run_profile_audit
        mock_conn = MagicMock()
        mock_conn.cursor.return_value.fetchall.return_value = []
        with patch("universe.profile_engine.get_connection", return_value=mock_conn), \
             patch("universe.profile_engine.time") as mock_time:
            run_profile_audit(limit=10)
            mock_time.sleep.assert_not_called()

    def test_empty_db_does_not_fetch_yahoo(self):
        """With no tickers to process, yahoo_engine.get_ticker_info must never be called.

        Mocks get_connection (like test_empty_queue_does_not_call_sleep above) rather than
        relying on the real shared session DB being empty: other test modules insert rows into
        stock_signals/market_universe/quant_signals without cleaning up, so this test was flaky
        depending on run order (found 2026-07-15)."""
        from unittest.mock import MagicMock
        from universe.profile_engine import run_profile_audit
        mock_conn = MagicMock()
        mock_conn.cursor.return_value.fetchall.return_value = []
        with patch("universe.profile_engine.get_connection", return_value=mock_conn), \
             patch("universe.profile_engine.yahoo_engine") as mock_ye:
            run_profile_audit(limit=10)
            mock_ye.get_ticker_info.assert_not_called()


# ── count_pending_profiles / get_profiler_queue_breakdown ────────────────────

class TestProfilingQueueCounts:

    def test_pending_profiles_returns_non_negative_int(self):
        from universe.profile_engine import count_pending_profiles
        result = count_pending_profiles()
        assert isinstance(result, int)
        assert result >= 0

    def test_queue_breakdown_has_correct_keys(self):
        from universe.profile_engine import get_profiler_queue_breakdown
        result = get_profiler_queue_breakdown()
        assert set(result.keys()) == {
            "eligible_count", "pending_count", "profiled_count",
            "stale_count", "total_profiles", "firewall_active",
            "excluded_count", "refreshed_24h_count", "batch_size",
            "runs_to_clear", "days_to_clear",
        }

    def test_queue_breakdown_all_values_non_negative(self):
        from universe.profile_engine import get_profiler_queue_breakdown
        result = get_profiler_queue_breakdown()
        for key, val in result.items():
            if key == "days_to_clear" and val is None:
                continue
            assert isinstance(val, int) and val >= 0, f"{key}={val} is not a non-negative int"

    def test_queue_breakdown_firewall_active_is_bool_like(self):
        from universe.profile_engine import get_profiler_queue_breakdown
        result = get_profiler_queue_breakdown()
        assert result["firewall_active"] in (0, 1)


# ── update_single_profile ─────────────────────────────────────────────────────

def _get_strikes(ticker):
    from db import database
    conn = database.get_connection()
    try:
        row = conn.execute("SELECT strikes FROM profile_empty_strikes WHERE ticker = ?", (ticker,)).fetchone()
        return row["strikes"] if row else None
    finally:
        conn.close()


def _set_strikes(ticker, strikes):
    from db import database
    conn = database.get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO profile_empty_strikes (ticker, strikes, last_empty_at) VALUES (?, ?, '2026-01-01 00:00:00')",
            (ticker, strikes),
        )
        conn.commit()
    finally:
        conn.close()


def _clear_strikes(ticker):
    from db import database
    conn = database.get_connection()
    try:
        conn.execute("DELETE FROM profile_empty_strikes WHERE ticker = ?", (ticker,))
        conn.commit()
    finally:
        conn.close()


class TestUpdateSingleProfile:

    def test_blacklisted_ticker_returns_false(self, tmp_path):
        """A ticker already in the blacklist is skipped without touching Yahoo or the DB."""
        bl = tmp_path / "freetrade_blacklist.json"
        bl.write_text(json.dumps(["SKIP_ME"]))
        with patch("universe.profile_engine.BLACKLIST_PATH", bl), \
             patch("universe.profile_engine.yahoo_engine") as mock_ye:
            from universe.profile_engine import update_single_profile
            result = update_single_profile("SKIP_ME")
        assert result is False
        mock_ye.get_ticker_info.assert_not_called()

    def test_empty_answers_below_threshold_strike_without_blacklisting(self, tmp_path):
        """Each empty answer is a logged strike; the ticker stays out of the blacklist and keeps its rows."""
        from universe import profile_engine
        bl = tmp_path / "freetrade_blacklist.json"
        bl.write_text("[]")
        ticker = "STRIKE_BELOW_XYZ"
        try:
            with patch("universe.profile_engine.BLACKLIST_PATH", bl), \
                 patch("universe.profile_engine.yahoo_engine") as mock_ye:
                mock_ye.get_ticker_info.return_value = {}
                for expected in range(1, profile_engine.EMPTY_ANSWERS_TO_BLACKLIST):
                    assert profile_engine.update_single_profile(ticker) is False
                    assert _get_strikes(ticker) == expected
            assert ticker not in json.loads(bl.read_text())
        finally:
            _clear_strikes(ticker)

    def test_strike_message_names_the_count(self, tmp_path, caplog):
        from universe import profile_engine
        bl = tmp_path / "freetrade_blacklist.json"
        bl.write_text("[]")
        ticker = "STRIKE_LOG_XYZ"
        try:
            with patch("universe.profile_engine.BLACKLIST_PATH", bl), \
                 patch("universe.profile_engine.yahoo_engine") as mock_ye, \
                 caplog.at_level("WARNING", logger="universe.profile_engine"):
                mock_ye.get_ticker_info.return_value = None
                profile_engine.update_single_profile(ticker)
            assert f"Empty call strike 1/{profile_engine.EMPTY_ANSWERS_TO_BLACKLIST} for {ticker}" in caplog.text
        finally:
            _clear_strikes(ticker)

    def test_fifth_consecutive_empty_answer_blacklists_and_clears_strikes(self, tmp_path):
        from universe import profile_engine
        bl = tmp_path / "freetrade_blacklist.json"
        bl.write_text("[]")
        ticker = "STRIKE_FIFTH_XYZ"
        try:
            with patch("universe.profile_engine.BLACKLIST_PATH", bl), \
                 patch("universe.profile_engine.yahoo_engine") as mock_ye:
                mock_ye.get_ticker_info.return_value = {}
                for _ in range(profile_engine.EMPTY_ANSWERS_TO_BLACKLIST):
                    assert profile_engine.update_single_profile(ticker) is False
            assert ticker in json.loads(bl.read_text())
            assert _get_strikes(ticker) is None
        finally:
            _clear_strikes(ticker)

    def test_none_and_identityless_payloads_count_as_empty_answers(self, tmp_path):
        """None (Yahoo's 404) and a payload with no identity field (`{'quoteType': None}`) strike the same way."""
        from universe import profile_engine
        bl = tmp_path / "freetrade_blacklist.json"
        bl.write_text("[]")
        ticker = "STRIKE_KINDS_XYZ"
        try:
            with patch("universe.profile_engine.BLACKLIST_PATH", bl), \
                 patch("universe.profile_engine.yahoo_engine") as mock_ye:
                mock_ye.get_ticker_info.return_value = None
                profile_engine.update_single_profile(ticker)
                mock_ye.get_ticker_info.return_value = {"quoteType": None}
                profile_engine.update_single_profile(ticker)
            assert _get_strikes(ticker) == 2
        finally:
            _clear_strikes(ticker)

    def test_failed_yahoo_call_never_blacklists_or_strikes(self, tmp_path):
        """A swallowed 429/timeout used to look like a delisting; now it is retried next run with strikes untouched."""
        from universe import profile_engine
        bl = tmp_path / "freetrade_blacklist.json"
        bl.write_text("[]")
        ticker = "STRIKE_EXC_XYZ"
        _set_strikes(ticker, profile_engine.EMPTY_ANSWERS_TO_BLACKLIST - 1)
        try:
            with patch("universe.profile_engine.BLACKLIST_PATH", bl), \
                 patch("universe.profile_engine.yahoo_engine") as mock_ye:
                mock_ye.get_ticker_info.side_effect = RuntimeError("HTTP 429")
                assert profile_engine.update_single_profile(ticker) is False
                mock_ye.get_ticker_info.assert_called_once_with(ticker, raise_errors=True)
            assert ticker not in json.loads(bl.read_text())
            assert _get_strikes(ticker) == profile_engine.EMPTY_ANSWERS_TO_BLACKLIST - 1
        finally:
            _clear_strikes(ticker)

    def test_valid_payload_resets_strikes(self, tmp_path):
        """Strikes are consecutive: one good answer between two empty ones starts the count over."""
        from universe import profile_engine
        bl = tmp_path / "freetrade_blacklist.json"
        bl.write_text("[]")
        ticker = "STRIKE_RESET_XYZ"
        _set_strikes(ticker, profile_engine.EMPTY_ANSWERS_TO_BLACKLIST - 1)
        try:
            with patch("universe.profile_engine.BLACKLIST_PATH", bl), \
                 patch("universe.profile_engine.yahoo_engine") as mock_ye:
                mock_ye.get_ticker_info.return_value = {"shortName": "Reset Corp"}
                assert profile_engine.update_single_profile(ticker) is True
                assert _get_strikes(ticker) is None
                mock_ye.get_ticker_info.return_value = {}
                profile_engine.update_single_profile(ticker)
            assert _get_strikes(ticker) == 1
            assert ticker not in json.loads(bl.read_text())
        finally:
            _clear_strikes(ticker)
            _clear_queue([ticker])

    def test_valid_yahoo_payload_upserts_and_returns_true(self, tmp_path):
        """A full Yahoo payload upserts a row into asset_profiles and returns True."""
        bl = tmp_path / "freetrade_blacklist.json"
        bl.write_text("[]")
        mock_info = {
            "shortName": "Test Corp",
            "sector": "Technology",
            "industry": "Software",
            "country": "USA",
            "exchange": "NMS",
            "currency": "USD",
            "quoteType": "EQUITY",
            "longBusinessSummary": "A synthetic test company.",
        }
        with patch("universe.profile_engine.BLACKLIST_PATH", bl), \
             patch("universe.profile_engine.yahoo_engine") as mock_ye:
            mock_ye.get_ticker_info.return_value = mock_info
            from universe.profile_engine import update_single_profile
            result = update_single_profile("TEST_CORP_XYZ")
        assert result is True

    def test_valid_payload_row_persisted_in_db(self, tmp_path):
        """The upserted row must be readable back from asset_profiles."""
        from db import database
        bl = tmp_path / "freetrade_blacklist.json"
        bl.write_text("[]")
        mock_info = {
            "shortName": "Persist Corp",
            "sector": "Finance",
            "industry": "Banking",
            "country": "UK",
            "exchange": "LSE",
            "currency": "GBP",
            "quoteType": "EQUITY",
            "longBusinessSummary": "A persistent test company.",
        }
        with patch("universe.profile_engine.BLACKLIST_PATH", bl), \
             patch("universe.profile_engine.yahoo_engine") as mock_ye:
            mock_ye.get_ticker_info.return_value = mock_info
            from universe.profile_engine import update_single_profile
            update_single_profile("PERSIST_XYZ")

        conn = database.get_connection()
        row = conn.execute(
            "SELECT company_name, sector FROM asset_profiles WHERE ticker = ?",
            ("PERSIST_XYZ",),
        ).fetchone()
        conn.close()

        assert row is not None
        assert row["company_name"] == "Persist Corp"
        assert row["sector"] == "Finance"


# ── queue definition, batch order, ETA, runner ───────────────────────────────

_QUEUE_PREFIX = "PQTEST_"


def _seed_queue(profiles):
    """profiles: {ticker: last_verified_date or None}; every ticker gets a stock_signals row."""
    from db import database
    conn = database.get_connection()
    try:
        for ticker, verified in profiles.items():
            conn.execute("INSERT OR REPLACE INTO stock_signals (ticker) VALUES (?)", (ticker,))
            if verified is not None:
                conn.execute(
                    "INSERT OR REPLACE INTO asset_profiles (ticker, company_name, last_verified_date) VALUES (?, ?, ?)",
                    (ticker, ticker, verified),
                )
        conn.commit()
    finally:
        conn.close()


def _clear_queue(tickers):
    from db import database
    conn = database.get_connection()
    try:
        for ticker in tickers:
            conn.execute("DELETE FROM stock_signals WHERE ticker = ?", (ticker,))
            conn.execute("DELETE FROM asset_profiles WHERE ticker = ?", (ticker,))
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def empty_blacklist(tmp_path):
    bl = tmp_path / "freetrade_blacklist.json"
    bl.write_text("[]")
    with patch("universe.profile_engine.BLACKLIST_PATH", bl):
        yield bl


class TestProfilerQueueDefinition:

    def test_blacklisted_synthetic_and_ignored_tickers_are_not_pending(self, empty_blacklist):
        """The worker never fetches these, so counting them as pending leaves the tile stuck above zero forever."""
        from universe import profile_engine
        tickers = {
            f"{_QUEUE_PREFIX}OK": None,
            f"{_QUEUE_PREFIX}BLACKLISTED": None,
            f"{_QUEUE_PREFIX}IGNORED": None,
            "TBILL-987654": None,
        }
        empty_blacklist.write_text(json.dumps([f"{_QUEUE_PREFIX}BLACKLISTED"]))
        real_config = profile_engine.load_config()
        config = {**real_config, "IGNORED_TICKERS": [f"{_QUEUE_PREFIX}IGNORED"]}
        _seed_queue(tickers)
        try:
            with patch("universe.profile_engine.load_config", return_value=config):
                rows, excluded, _ = profile_engine._profile_queue()
                breakdown = profile_engine.get_profiler_queue_breakdown()
        finally:
            _clear_queue(tickers)

        queued = {r[0] for r in rows}
        assert f"{_QUEUE_PREFIX}OK" in queued
        assert not queued & {f"{_QUEUE_PREFIX}BLACKLISTED", f"{_QUEUE_PREFIX}IGNORED", "TBILL-987654"}
        assert excluded >= 3
        assert breakdown["excluded_count"] >= 3

    def test_pending_is_missing_plus_stale(self, empty_blacklist):
        from universe import profile_engine
        before = profile_engine.get_profiler_queue_breakdown()
        tickers = {
            f"{_QUEUE_PREFIX}NEVER": None,
            f"{_QUEUE_PREFIX}STALE": "2000-01-01 00:00:00",
            f"{_QUEUE_PREFIX}FRESH": "2999-01-01 00:00:00",
        }
        _seed_queue(tickers)
        try:
            after = profile_engine.get_profiler_queue_breakdown()
        finally:
            _clear_queue(tickers)

        assert after["eligible_count"] - before["eligible_count"] == 3
        assert after["profiled_count"] - before["profiled_count"] == 2
        assert after["stale_count"] - before["stale_count"] == 1
        assert after["pending_count"] - before["pending_count"] == 2


class TestProfilerBatchOrder:

    def test_priority_then_never_profiled_then_oldest(self, empty_blacklist):
        from universe import profile_engine
        held_old = f"{_QUEUE_PREFIX}ZHELD_OLD"
        held_never = f"{_QUEUE_PREFIX}ZHELD_NEVER"
        other_never = f"{_QUEUE_PREFIX}AOTHER_NEVER"
        other_oldest = f"{_QUEUE_PREFIX}BOTHER_OLDEST"
        other_older = f"{_QUEUE_PREFIX}COTHER_OLDER"
        tickers = {
            held_old: "2001-01-01 00:00:00",
            held_never: None,
            other_never: None,
            other_oldest: "2000-01-01 00:00:00",
            other_older: "2002-01-01 00:00:00",
        }
        _seed_queue(tickers)
        fetched = []
        try:
            with patch("universe.profile_engine.get_portfolio_watchlist_tickers", return_value=[held_old, held_never]), \
                 patch("universe.profile_engine.update_single_profile", side_effect=lambda t: fetched.append(t) or True), \
                 patch("universe.profile_engine.time.sleep"):
                profile_engine.run_profile_audit(limit=1_000_000)
        finally:
            _clear_queue(tickers)

        ours = [t for t in fetched if t.startswith(_QUEUE_PREFIX)]
        assert ours == [held_never, held_old, other_never, other_oldest, other_older]

    def test_limit_caps_the_batch(self, empty_blacklist):
        from universe import profile_engine
        fetched = []
        with patch("universe.profile_engine.get_portfolio_watchlist_tickers", return_value=[]), \
             patch("universe.profile_engine.update_single_profile", side_effect=lambda t: fetched.append(t) or True), \
             patch("universe.profile_engine.time.sleep"):
            profile_engine.run_profile_audit(limit=2)
        assert len(fetched) <= 2

    def test_blacklisted_ticker_does_not_use_a_batch_slot(self, empty_blacklist):
        from universe import profile_engine
        tickers = {f"{_QUEUE_PREFIX}BL": None}
        empty_blacklist.write_text(json.dumps([f"{_QUEUE_PREFIX}BL"]))
        _seed_queue(tickers)
        fetched = []
        try:
            with patch("universe.profile_engine.get_portfolio_watchlist_tickers", return_value=[]), \
                 patch("universe.profile_engine.update_single_profile", side_effect=lambda t: fetched.append(t) or True), \
                 patch("universe.profile_engine.time.sleep"):
                profile_engine.run_profile_audit(limit=1_000_000)
        finally:
            _clear_queue(tickers)
        assert f"{_QUEUE_PREFIX}BL" not in fetched


class TestProfilerEta:

    def test_runs_and_days_to_clear_follow_batch_and_schedule(self, empty_blacklist):
        from universe import profile_engine
        schedule = {"enabled": True, "days": ["mon", "wed"], "batch_size": 1}
        with patch("universe.profile_engine.profiler_schedule", return_value=schedule):
            result = profile_engine.get_profiler_queue_breakdown()
        pending = result["pending_count"]
        assert result["batch_size"] == 1
        assert result["runs_to_clear"] == pending
        assert result["days_to_clear"] == -(-pending * 7 // 2)

    def test_days_to_clear_is_none_when_schedule_disabled(self, empty_blacklist):
        from universe import profile_engine
        schedule = {"enabled": False, "days": ["mon"], "batch_size": 250}
        with patch("universe.profile_engine.profiler_schedule", return_value=schedule):
            result = profile_engine.get_profiler_queue_breakdown()
        assert result["days_to_clear"] is None


class TestFundamentalsProfilerRunner:

    def test_runner_passes_configured_batch_size_to_audit(self):
        from scheduling import scheduler_jobs
        schedule = {"enabled": True, "days": ["mon"], "batch_size": 37}
        with patch("universe.profile_engine.profiler_schedule", return_value=schedule), \
             patch("universe.profile_engine.run_profile_audit") as audit:
            scheduler_jobs.run_fundamentals_profiler()
        audit.assert_called_once_with(limit=37)

    def test_status_endpoint_reports_last_run_and_eta_fields(self, client):
        response = client.get("/api/universe/profiler-status")
        assert response.status_code == 200
        body = response.json()
        assert set(body["last_run"]) == {"display", "status", "duration_sec"}
        for key in ("excluded_count", "refreshed_24h_count", "batch_size", "runs_to_clear", "days_to_clear"):
            assert key in body["breakdown"]


# ── blacklist purge: files and re-created rows ───────────────────────────────

@pytest.fixture
def ticker_dirs(tmp_path):
    history = tmp_path / "historical"
    fundamentals = tmp_path / "fundamentals"
    history.mkdir()
    fundamentals.mkdir()
    delisted = tmp_path / "delisted_history"
    delisted.mkdir()
    with patch("universe.profile_engine.HISTORICAL_DIR", history), patch("universe.profile_engine.FUNDAMENTALS_DIR", fundamentals), \
         patch("universe.profile_engine.DELISTED_HISTORY_DIR", delisted):
        yield history, fundamentals


def _touch_ticker_files(ticker, history, fundamentals):
    (history / f"{ticker}.parquet").write_bytes(b"x")
    (fundamentals / f"{ticker}.json").write_text("{}")


def _log_in(table, ticker):
    conn = database.get_connection()
    try:
        if table == "ml_score_log":
            conn.execute("""INSERT INTO ml_score_log (date, ticker, run_id, currency, close_price, raw_score, ml_confidence_score, median_value_traded)
                            VALUES ('2024-02-09', ?, 1, 'USD', 1, 0.5, 50, 1000000)""", (ticker,))
        else:
            conn.execute("""INSERT INTO price_range_log (date, ticker, scored_at, currency, close_price, price_q10, price_q90, median_value_traded)
                            VALUES ('2024-02-09', ?, '2024-02-10 01:40:00', 'USD', 1, 0.9, 1.1, 1000000)""", (ticker,))
        conn.commit()
    finally:
        conn.close()


@pytest.mark.restore_tables("asset_profiles", "scheduler_run_log", "system_notifications", "profile_empty_strikes", "price_range_log")
class TestDeletedHistoryOfLoggedShares:
    @pytest.fixture(autouse=True)
    def _clear_score_log(self):
        yield
        # ml_score_log is WITHOUT ROWID, which the restore_tables marker cannot handle.
        conn = database.get_connection()
        try:
            conn.execute("DELETE FROM ml_score_log WHERE ticker LIKE 'PQ%' OR ticker = '../escape'")
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _files(ticker, ticker_dirs, recent):
        history, fundamentals = ticker_dirs
        recent.mkdir(exist_ok=True)
        _touch_ticker_files(ticker, history, fundamentals)
        (history / f"{ticker}.parquet").write_bytes(b"full history")
        (recent / f"{ticker}.parquet").write_bytes(b"recent")
        return [history / f"{ticker}.parquet", fundamentals / f"{ticker}.json", recent / f"{ticker}.parquet"]

    @pytest.fixture
    def recent(self, tmp_path):
        folder = tmp_path / "recent"
        with patch("universe.profile_engine.RECENT_BARS_DIR", folder):
            yield folder

    @pytest.mark.parametrize("table", ["ml_score_log", "price_range_log"])
    def test_the_history_of_a_logged_share_is_moved_and_its_other_files_deleted(self, table, ticker_dirs, recent, tmp_path):
        from universe import profile_engine
        files = self._files("PQLOG", ticker_dirs, recent)
        _log_in(table, "PQLOG")
        assert profile_engine._delete_ticker_files("PQLOG", set()) == 3
        assert not any(path.exists() for path in files)
        [archived] = (tmp_path / "delisted_history").iterdir()
        assert re.fullmatch(r"PQLOG_\d{14}\.parquet", archived.name)
        assert archived.read_bytes() == b"full history"

    def test_a_second_purge_on_the_same_day_keeps_both_histories(self, ticker_dirs, recent, tmp_path, monkeypatch):
        from datetime import datetime, timezone
        from universe import profile_engine
        now = [datetime(2024, 2, 9, 10, 0, 0, tzinfo=timezone.utc)]

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now[0]

        monkeypatch.setattr(profile_engine, "datetime", Clock)
        _log_in("ml_score_log", "PQLOG")
        history = ticker_dirs[0] / "PQLOG.parquet"
        for hour, content in ((10, b"first"), (11, b"second")):
            now[0] = now[0].replace(hour=hour)
            history.write_bytes(content)
            assert profile_engine._delete_ticker_files("PQLOG", set()) == 1
        assert {p.name: p.read_bytes() for p in (tmp_path / "delisted_history").iterdir()} == {
            "PQLOG_20240209100000.parquet": b"first", "PQLOG_20240209110000.parquet": b"second"}

    def test_the_history_stays_when_the_logs_cannot_be_read(self, ticker_dirs, recent, tmp_path, caplog):
        from universe import profile_engine
        history, fundamentals, recent_bars = self._files("PQLOG", ticker_dirs, recent)
        with patch("universe.profile_engine._in_a_test_log", side_effect=sqlite3.OperationalError("locked")):
            assert profile_engine._delete_ticker_files("PQLOG", set()) == 2
        assert history.read_bytes() == b"full history"
        assert not fundamentals.exists() and not recent_bars.exists()
        assert list((tmp_path / "delisted_history").iterdir()) == []
        assert "Failed to delete" in caplog.text

    def test_an_unlogged_share_is_simply_deleted(self, ticker_dirs, recent, tmp_path):
        from universe import profile_engine
        files = self._files("PQPLAIN", ticker_dirs, recent)
        assert profile_engine._delete_ticker_files("PQPLAIN", set()) == 3
        assert not any(path.exists() for path in files)
        assert list((tmp_path / "delisted_history").iterdir()) == []

    def test_a_protected_share_in_a_log_is_left_where_it_is(self, ticker_dirs, recent, tmp_path):
        from universe import profile_engine
        files = self._files("PQKEEP", ticker_dirs, recent)
        _log_in("ml_score_log", "PQKEEP")
        assert profile_engine._delete_ticker_files("PQKEEP", {"PQKEEP"}) == 0
        assert all(path.exists() for path in files)
        assert list((tmp_path / "delisted_history").iterdir()) == []

    def test_an_unsafe_logged_name_archives_nothing(self, ticker_dirs, tmp_path):
        from universe import profile_engine
        outside = tmp_path / "escape.parquet"
        outside.write_bytes(b"x")
        _log_in("ml_score_log", "../escape")
        assert profile_engine._delete_ticker_files("../escape", set()) == 0
        assert outside.exists()
        assert list((tmp_path / "delisted_history").iterdir()) == []


class TestBlacklistPurgeFiles:

    def test_blacklisting_removes_history_and_fundamentals_files(self, tmp_path, ticker_dirs):
        from universe import profile_engine
        history, fundamentals = ticker_dirs
        bl = tmp_path / "freetrade_blacklist.json"
        bl.write_text("[]")
        _touch_ticker_files("PQPURGE", history, fundamentals)
        _set_strikes("PQPURGE", profile_engine.EMPTY_ANSWERS_TO_BLACKLIST - 1)
        with patch("universe.profile_engine.BLACKLIST_PATH", bl), \
             patch("universe.profile_engine.yahoo_engine") as mock_ye, \
             patch("universe.profile_engine.protected_tickers", return_value=set()):
            mock_ye.get_ticker_info.return_value = {}
            assert profile_engine.update_single_profile("PQPURGE") is False
        assert not (history / "PQPURGE.parquet").exists()
        assert not (fundamentals / "PQPURGE.json").exists()

    def test_protected_ticker_keeps_its_files_when_blacklisted(self, tmp_path, ticker_dirs):
        from universe import profile_engine
        history, fundamentals = ticker_dirs
        bl = tmp_path / "freetrade_blacklist.json"
        bl.write_text("[]")
        _touch_ticker_files("PQHELD", history, fundamentals)
        _set_strikes("PQHELD", profile_engine.EMPTY_ANSWERS_TO_BLACKLIST - 1)
        with patch("universe.profile_engine.BLACKLIST_PATH", bl), \
             patch("universe.profile_engine.yahoo_engine") as mock_ye, \
             patch("universe.profile_engine.protected_tickers", return_value={"PQHELD"}):
            mock_ye.get_ticker_info.return_value = {}
            profile_engine.update_single_profile("PQHELD")
        assert (history / "PQHELD.parquet").exists()
        assert (fundamentals / "PQHELD.json").exists()

    def test_unsafe_ticker_name_never_touches_files_outside_the_directories(self, ticker_dirs, tmp_path):
        from universe import profile_engine
        history, _ = ticker_dirs
        outside = tmp_path / "escape.parquet"
        outside.write_bytes(b"x")
        assert profile_engine._delete_ticker_files("../escape", set()) == 0
        assert outside.exists()

    def test_sweep_removes_recreated_rows_and_files_but_not_protected_or_unlisted(self, tmp_path, ticker_dirs):
        from db import database
        from universe import profile_engine
        history, fundamentals = ticker_dirs
        bl = tmp_path / "freetrade_blacklist.json"
        bl.write_text(json.dumps(["PQSWEEP", "PQHELD2"]))
        tickers = ["PQSWEEP", "PQHELD2", "PQOTHER"]
        for t in tickers:
            _touch_ticker_files(t, history, fundamentals)
        _seed_queue({"PQSWEEP": "2026-01-01 00:00:00", "PQHELD2": None, "PQOTHER": None})
        try:
            with patch("universe.profile_engine.BLACKLIST_PATH", bl), \
                 patch("universe.profile_engine.protected_tickers", return_value={"PQHELD2"}):
                removed = profile_engine.purge_blacklisted_tickers()
            conn = database.get_connection()
            try:
                left = {r["ticker"] for r in conn.execute(
                    "SELECT ticker FROM stock_signals WHERE ticker IN ('PQSWEEP','PQHELD2','PQOTHER')").fetchall()}
                profile_left = conn.execute("SELECT 1 FROM asset_profiles WHERE ticker = 'PQSWEEP'").fetchone()
            finally:
                conn.close()
        finally:
            _clear_queue(tickers)

        assert removed == 4
        assert left == {"PQHELD2", "PQOTHER"}
        assert profile_left is None
        assert not (history / "PQSWEEP.parquet").exists()
        assert not (fundamentals / "PQSWEEP.json").exists()
        assert (history / "PQHELD2.parquet").exists()
        assert (history / "PQOTHER.parquet").exists()

    def test_sweep_with_empty_blacklist_is_a_no_op(self, tmp_path, ticker_dirs):
        from universe import profile_engine
        bl = tmp_path / "freetrade_blacklist.json"
        bl.write_text("[]")
        with patch("universe.profile_engine.BLACKLIST_PATH", bl):
            assert profile_engine.purge_blacklisted_tickers() == 0

    def test_audit_runs_the_sweep_before_picking_a_batch(self, empty_blacklist):
        from universe import profile_engine
        calls = []
        with patch("universe.profile_engine.purge_blacklisted_tickers", side_effect=lambda: calls.append("sweep") or 0), \
             patch("universe.profile_engine.get_portfolio_watchlist_tickers", return_value=[]), \
             patch("universe.profile_engine.update_single_profile", side_effect=lambda t: calls.append("fetch") or True), \
             patch("universe.profile_engine.time.sleep"):
            profile_engine.run_profile_audit(limit=1)
        assert calls and calls[0] == "sweep"


# ── manual un-blacklist ──────────────────────────────────────────────────────

class TestRemoveFromBlacklist:

    def test_matches_case_insensitively_and_reports_unknown_tickers(self, empty_blacklist):
        from universe import profile_engine
        empty_blacklist.write_text(json.dumps(["BK", "bf1c65a3-ffc4", "KEEP.L"]))
        removed, not_found = profile_engine.remove_from_blacklist([" bk ", "BF1C65A3-FFC4", "NOPE"])
        assert removed == ["BK", "bf1c65a3-ffc4"]
        assert not_found == ["NOPE"]
        assert json.loads(empty_blacklist.read_text()) == ["KEEP.L"]

    def test_nothing_matched_leaves_the_file_untouched(self, empty_blacklist):
        from universe import profile_engine
        empty_blacklist.write_text(json.dumps(["BK"]))
        before = empty_blacklist.read_text()
        removed, not_found = profile_engine.remove_from_blacklist(["ZZ"])
        assert removed == [] and not_found == ["ZZ"]
        assert empty_blacklist.read_text() == before

    def test_unwritable_file_raises_instead_of_reporting_success(self, empty_blacklist):
        from universe import profile_engine
        empty_blacklist.write_text(json.dumps(["BK"]))
        with patch("universe.profile_engine.save_blacklist", return_value=False):
            with pytest.raises(OSError):
                profile_engine.remove_from_blacklist(["BK"])

    def test_removal_made_during_a_yahoo_call_is_not_overwritten_by_a_new_blacklisting(self, empty_blacklist):
        """update_single_profile loads the list before its Yahoo call; the blacklisting must re-read it."""
        from universe import profile_engine
        empty_blacklist.write_text(json.dumps(["BK"]))
        ticker = "STRIKE_RACE_XYZ"
        _set_strikes(ticker, profile_engine.EMPTY_ANSWERS_TO_BLACKLIST - 1)

        def slow_yahoo_call(*args, **kwargs):
            profile_engine.remove_from_blacklist(["BK"])
            return {}

        try:
            with patch("universe.profile_engine.yahoo_engine") as mock_ye:
                mock_ye.get_ticker_info.side_effect = slow_yahoo_call
                profile_engine.update_single_profile(ticker)
            assert json.loads(empty_blacklist.read_text()) == [ticker]
        finally:
            _clear_strikes(ticker)


class TestBlacklistEndpoints:

    def test_get_lists_sorted_entries_and_count(self, client, empty_blacklist):
        empty_blacklist.write_text(json.dumps(["ZZ", "AA.L"]))
        body = client.get("/api/universe/blacklist").json()
        assert body["status"] == "success"
        assert body["count"] == 2
        assert body["tickers"] == ["AA.L", "ZZ"]

    def test_post_removes_listed_tickers(self, client, empty_blacklist):
        empty_blacklist.write_text(json.dumps(["BK", "FERG.L", "STAY"]))
        response = client.post("/api/universe/blacklist/remove", json={"tickers": ["bk", "FERG.L", "NOPE"]})
        body = response.json()
        assert response.status_code == 200
        assert body["removed"] == ["BK", "FERG.L"]
        assert body["not_found"] == ["NOPE"]
        assert json.loads(empty_blacklist.read_text()) == ["STAY"]

    def test_post_unknown_ticker_is_a_404_and_changes_nothing(self, client, empty_blacklist):
        empty_blacklist.write_text(json.dumps(["STAY"]))
        response = client.post("/api/universe/blacklist/remove", json={"tickers": ["NOPE"]})
        assert response.status_code == 404
        assert response.json()["status"] == "error"
        assert json.loads(empty_blacklist.read_text()) == ["STAY"]

    def test_post_rejects_an_empty_ticker_list(self, client, empty_blacklist):
        response = client.post("/api/universe/blacklist/remove", json={"tickers": []})
        assert response.status_code == 422

    def test_post_write_failure_is_a_500(self, client, empty_blacklist):
        empty_blacklist.write_text(json.dumps(["BK"]))
        with patch("universe.profile_engine.save_blacklist", return_value=False):
            response = client.post("/api/universe/blacklist/remove", json={"tickers": ["BK"]})
        assert response.status_code == 500
        assert response.json()["status"] == "error"


# ── universe-history strikes ─────────────────────────────────────────────────

def _history_row(ticker):
    from db import database
    conn = database.get_connection()
    try:
        row = conn.execute(
            "SELECT strikes, history_strikes, last_history_empty_at FROM profile_empty_strikes WHERE ticker = ?", (ticker,)
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _set_history_strikes(ticker, history_strikes, profile_strikes=0, last="2026-01-01 00:00:00"):
    from db import database
    conn = database.get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO profile_empty_strikes (ticker, strikes, last_empty_at, history_strikes, last_history_empty_at) "
            "VALUES (?, ?, '2026-01-01 00:00:00', ?, ?)",
            (ticker, profile_strikes, history_strikes, last),
        )
        conn.commit()
    finally:
        conn.close()


class TestUniverseHistoryStrikes:

    def test_unwritten_ticker_gets_one_strike_per_utc_day(self, empty_blacklist):
        from universe import profile_engine
        with patch("universe.profile_engine.protected_tickers", return_value=set()):
            profile_engine.record_universe_history_night(["UHS_ONE"])
            profile_engine.record_universe_history_night(["UHS_ONE"])
        row = _history_row("UHS_ONE")
        assert row["history_strikes"] == 1 and row["strikes"] == 0

    def test_a_strike_from_an_earlier_day_is_added_to(self, empty_blacklist):
        from universe import profile_engine
        _set_history_strikes("UHS_TWO", 2)
        with patch("universe.profile_engine.protected_tickers", return_value=set()):
            assert profile_engine.record_universe_history_night(["UHS_TWO"]) == []
        assert _history_row("UHS_TWO")["history_strikes"] == 3

    def test_ticker_missing_from_a_counted_night_loses_its_strikes(self, empty_blacklist):
        from universe import profile_engine
        _set_history_strikes("UHS_GONE", 4)
        with patch("universe.profile_engine.protected_tickers", return_value=set()):
            profile_engine.record_universe_history_night(["UHS_OTHER"])
        assert _history_row("UHS_GONE") is None
        assert _history_row("UHS_OTHER")["history_strikes"] == 1

    def test_written_ticker_loses_its_strikes_and_its_row(self, empty_blacklist):
        from universe import profile_engine
        _set_history_strikes("UHS_BACK", 4)
        with patch("universe.profile_engine.protected_tickers", return_value=set()):
            profile_engine.record_universe_history_night([])
        assert _history_row("UHS_BACK") is None

    def test_written_ticker_keeps_the_profilers_own_strikes(self, empty_blacklist):
        from universe import profile_engine
        _set_history_strikes("UHS_KEEP", 4, profile_strikes=2)
        with patch("universe.profile_engine.protected_tickers", return_value=set()):
            profile_engine.record_universe_history_night([])
        row = _history_row("UHS_KEEP")
        assert row["strikes"] == 2 and row["history_strikes"] == 0 and row["last_history_empty_at"] is None

    def test_fifth_counted_night_blacklists_and_purges_rows_and_files(self, empty_blacklist, ticker_dirs, caplog):
        from universe import profile_engine
        history, fundamentals = ticker_dirs
        _touch_ticker_files("UHS_DEAD", history, fundamentals)
        _seed_queue({"UHS_DEAD": "2026-01-01 00:00:00"})
        _set_history_strikes("UHS_DEAD", profile_engine.UNIVERSE_HISTORY_EMPTY_NIGHTS_TO_BLACKLIST - 1)
        try:
            with patch("universe.profile_engine.protected_tickers", return_value=set()), caplog.at_level("WARNING", logger="universe.profile_engine"):
                assert profile_engine.record_universe_history_night(["UHS_DEAD"]) == ["UHS_DEAD"]
            assert "UHS_DEAD" in json.loads(empty_blacklist.read_text())
            assert _history_row("UHS_DEAD") is None
            assert not (history / "UHS_DEAD.parquet").exists() and not (fundamentals / "UHS_DEAD.json").exists()
            assert "Blacklisted and purged 1 universe ticker(s)" in caplog.text and "UHS_DEAD" in caplog.text
            from db import database
            conn = database.get_connection()
            try:
                assert conn.execute("SELECT 1 FROM stock_signals WHERE ticker = 'UHS_DEAD'").fetchone() is None
            finally:
                conn.close()
        finally:
            _clear_queue(["UHS_DEAD"])

    def test_fourth_counted_night_does_not_blacklist(self, empty_blacklist, ticker_dirs):
        from universe import profile_engine
        history, fundamentals = ticker_dirs
        _touch_ticker_files("UHS_FOURTH", history, fundamentals)
        _set_history_strikes("UHS_FOURTH", profile_engine.UNIVERSE_HISTORY_EMPTY_NIGHTS_TO_BLACKLIST - 2)
        with patch("universe.profile_engine.protected_tickers", return_value=set()):
            assert profile_engine.record_universe_history_night(["UHS_FOURTH"]) == []
        assert json.loads(empty_blacklist.read_text()) == []
        assert (history / "UHS_FOURTH.parquet").exists()

    def test_protected_ticker_is_never_struck(self, empty_blacklist):
        from universe import profile_engine
        with patch("universe.profile_engine.protected_tickers", return_value={"UHS_HELD"}):
            assert profile_engine.record_universe_history_night(["UHS_HELD"]) == []
        assert _history_row("UHS_HELD") is None

    def test_a_valid_profile_clears_only_the_profiler_strikes(self, empty_blacklist):
        from universe import profile_engine
        _set_history_strikes("UHS_PROF", 3, profile_strikes=2)
        with patch("universe.profile_engine.yahoo_engine") as mock_ye:
            mock_ye.get_ticker_info.return_value = {"shortName": "Profile Corp"}
            assert profile_engine.update_single_profile("UHS_PROF") is True
        try:
            row = _history_row("UHS_PROF")
            assert row["strikes"] == 0 and row["history_strikes"] == 3
        finally:
            _clear_queue(["UHS_PROF"])

    def test_a_valid_profile_removes_a_row_with_no_history_strikes(self, empty_blacklist):
        from universe import profile_engine
        _set_strikes("UHS_ROW", 2)
        with patch("universe.profile_engine.yahoo_engine") as mock_ye:
            mock_ye.get_ticker_info.return_value = {"shortName": "Row Corp"}
            profile_engine.update_single_profile("UHS_ROW")
        try:
            assert _history_row("UHS_ROW") is None
        finally:
            _clear_queue(["UHS_ROW"])

    def test_profiler_empty_answers_do_not_add_to_history_strikes(self, empty_blacklist):
        from universe import profile_engine
        _set_history_strikes("UHS_SEP", 3)
        with patch("universe.profile_engine.yahoo_engine") as mock_ye:
            mock_ye.get_ticker_info.return_value = {}
            profile_engine.update_single_profile("UHS_SEP")
        row = _history_row("UHS_SEP")
        assert row["strikes"] == 1 and row["history_strikes"] == 3


class TestProfileNamesAndPlaceholders:
    def _write(self, tmp_path, ticker, info):
        from db import database
        bl = tmp_path / "freetrade_blacklist.json"
        bl.write_text("[]")
        with patch("universe.profile_engine.BLACKLIST_PATH", bl), \
             patch("universe.profile_engine.yahoo_engine") as mock_ye:
            mock_ye.get_ticker_info.return_value = info
            from universe.profile_engine import update_single_profile
            assert update_single_profile(ticker) is True
        conn = database.get_connection()
        try:
            return conn.execute("SELECT * FROM asset_profiles WHERE ticker = ?", (ticker,)).fetchone()
        finally:
            conn.close()

    def test_ticker_short_name_falls_to_long_name(self, tmp_path):
        row = self._write(tmp_path, "0PZZPROF.L", {"shortName": "0pzzprof.l", "longName": "Real Fund Name", "quoteType": "MUTUALFUND"})
        assert row["company_name"] == "Real Fund Name"

    def test_no_real_name_and_missing_fields_are_null(self, tmp_path):
        row = self._write(tmp_path, "0PZZPROF2.L", {"shortName": "0PZZPROF2.L", "quoteType": "MUTUALFUND", "sector": "", "exchange": None})
        assert row["company_name"] is None
        assert row["sector"] is None and row["industry"] is None and row["country"] is None and row["exchange"] is None

    def test_missing_currency_quote_type_and_summary_are_null(self, tmp_path):
        row = self._write(tmp_path, "ZZPROFNULL", {"shortName": "Null Co"})
        assert row["currency"] is None and row["quote_type"] is None and row["business_summary"] is None

    def test_empty_currency_quote_type_and_summary_are_null(self, tmp_path):
        row = self._write(tmp_path, "ZZPROFNULL2", {"shortName": "Null Co", "currency": "", "quoteType": "", "longBusinessSummary": ""})
        assert row["currency"] is None and row["quote_type"] is None and row["business_summary"] is None

    def test_real_currency_quote_type_and_summary_are_kept(self, tmp_path):
        row = self._write(tmp_path, "ZZPROFREAL", {"shortName": "Real Co", "currency": "GBP", "quoteType": "ETF", "longBusinessSummary": "Does things."})
        assert (row["currency"], row["quote_type"], row["business_summary"]) == ("GBP", "ETF", "Does things.")
