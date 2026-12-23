"""
tests/test_sentiment_freshness.py — AGE-BOUNDED SENTIMENT SCORES

Yahoo retired the news endpoint behind Ticker.news on 2026-10-02 and the scan stored its empty answer as a
0.0 score. A score now carries quant_signals.sentiment_scored_at, and:
  - the migration clears the 0.0 rows written during that outage and nothing else
  - sentiment_max_age_days()/sentiment_fresh_since() derive the cutoff from SENTIMENT_ENGINE.MAX_NEWS_AGE_DAYS
  - the four readers that carry the latest non-NULL score forward (Portfolio/Watchlist rows, Stock Detail,
    Market Pulse, Screener) stop showing a score once it is older than the cutoff
  - the AI prompt, Crash/Moonshot alert metadata and Index detail do too, and all of them keep showing a fresh
    score when a newer row without one has been written after it
"""

import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from db import database as _db
from ai_prompts import ai_engine
from db import helpers as db_helpers
from db import schema as db_schema
from markets import market_pulse as _mp
from pages import page_data_signal_rows
from pages import page_data_stock
from alerts.intraday_orchestrator import IntradayOrchestrator

pytestmark = [pytest.mark.restore_tables("market_pulse_cache", "data_source_call_log", "data_source_call_stats"), pytest.mark.usefixtures("offline_yahoo")]

TICKERS = ("SENTMIG_A", "SENTMIG_B", "SENTMIG_C", "SENTMIG_D", "SENTFRESH_1", "SENTFRESH_2", "SENTCHK_1", "SENTCHK_2", "^GSPC")


def _conn():
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def _utc(days_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime("%Y-%m-%d %H:%M:%S")


def _seed_quant(conn, ticker, date, score, scored_at):
    conn.execute(
        "INSERT OR REPLACE INTO quant_signals (ticker, date, close_price, sentiment_score, sentiment_scored_at) VALUES (?, ?, 100.0, ?, ?)",
        (ticker, date, score, scored_at),
    )


@pytest.fixture(autouse=True)
def _clean_rows():
    yield
    conn = _conn()
    for table in ("quant_signals", "stock_signals", "market_universe"):
        conn.executemany(f"DELETE FROM {table} WHERE ticker = ?", [(t,) for t in TICKERS])
    conn.commit()
    conn.close()


class TestOutageRowMigration:
    def test_clears_only_zero_scores_written_during_the_outage(self):
        conn = _conn()
        _seed_quant(conn, "SENTMIG_A", "2026-10-05", 0.0, None)
        _seed_quant(conn, "SENTMIG_B", "2026-10-05", 0.4, None)
        _seed_quant(conn, "SENTMIG_C", "2026-10-05", 0.0, "2026-10-12 08:12:00")
        _seed_quant(conn, "SENTMIG_D", "2026-09-30", 0.0, None)
        conn.commit()

        db_schema.migrate_db(conn, conn.cursor())
        conn.commit()

        scores = {r["ticker"]: r["sentiment_score"] for r in conn.execute(
            "SELECT ticker, sentiment_score FROM quant_signals WHERE ticker LIKE 'SENTMIG_%'"
        )}
        conn.close()
        assert scores == {"SENTMIG_A": None, "SENTMIG_B": 0.4, "SENTMIG_C": 0.0, "SENTMIG_D": 0.0}


class TestFreshnessHelpers:
    def test_default_age_limit_is_three_days(self):
        with patch("db.helpers.load_config", return_value={}):
            assert db_helpers.sentiment_max_age_days() == 3

    def test_configured_age_limit_drives_the_cutoff(self):
        cfg = {"SCHEDULING": {"SENTIMENT_ENGINE": {"MAX_NEWS_AGE_DAYS": 5}}}
        with patch("db.helpers.load_config", return_value=cfg):
            assert db_helpers.sentiment_max_age_days() == 5
            cutoff = datetime.strptime(db_helpers.sentiment_fresh_since(), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        expected = datetime.now(timezone.utc) - timedelta(days=5)
        assert abs((cutoff - expected).total_seconds()) < 5


def _seed_stock_with_history(conn, ticker, *, older_scored_at, latest_score=None, latest_scored_at=None):
    conn.execute(
        "INSERT OR REPLACE INTO stock_signals (ticker, company_name, current_price, currency, last_updated) "
        "VALUES (?, ?, 10.0, 'USD', datetime('now'))", (ticker, ticker),
    )
    conn.execute(
        "INSERT OR REPLACE INTO market_universe (ticker, company_name, is_freetrade) VALUES (?, ?, 1)", (ticker, ticker),
    )
    _seed_quant(conn, ticker, _utc(1)[:10], 0.61, older_scored_at)
    _seed_quant(conn, ticker, _utc(0)[:10], latest_score, latest_scored_at)
    conn.commit()


class TestReadersBoundScoreAge:
    def test_portfolio_watchlist_rows_show_a_recent_score_and_hide_an_old_one(self):
        conn = _conn()
        _seed_stock_with_history(conn, "SENTFRESH_1", older_scored_at=_utc(1))
        _seed_stock_with_history(conn, "SENTFRESH_2", older_scored_at=_utc(10))
        conn.close()

        rows, _ = page_data_signal_rows.fetch_watchlist_signal_rows("SPY", ["SENTFRESH_1", "SENTFRESH_2"])

        scores = {r["ticker"]: r["sentiment_score"] for r in rows}
        assert scores == {"SENTFRESH_1": pytest.approx(0.61), "SENTFRESH_2": None}

    def test_stock_detail_shows_a_recent_score_and_hides_an_old_one(self):
        conn = _conn()
        _seed_stock_with_history(conn, "SENTFRESH_1", older_scored_at=_utc(1))
        _seed_stock_with_history(conn, "SENTFRESH_2", older_scored_at=_utc(10))
        conn.close()

        fresh, _ = page_data_stock.load_stock_row("SENTFRESH_1")
        old, _ = page_data_stock.load_stock_row("SENTFRESH_2")

        assert fresh["sentiment_score"] == pytest.approx(0.61)
        assert old["sentiment_score"] is None

    def test_market_pulse_shows_a_recent_score_and_hides_an_old_one(self):
        conn = _conn()
        _seed_stock_with_history(conn, "SENTFRESH_1", older_scored_at=_utc(1))
        _seed_stock_with_history(conn, "SENTFRESH_2", older_scored_at=_utc(10))
        conn.close()

        result = _mp.get_cached_pulse_from_db(["SENTFRESH_1", "SENTFRESH_2"], refresh_rate=60)

        scores = {r["ticker"]: r["sentiment_score"] for r in result["assets"]}
        assert scores == {"SENTFRESH_1": pytest.approx(0.61), "SENTFRESH_2": None}

    def test_screener_shows_a_recent_score_and_hides_an_old_one(self, client):
        conn = _conn()
        _seed_stock_with_history(conn, "SENTFRESH_1", older_scored_at=_utc(1))
        _seed_stock_with_history(conn, "SENTFRESH_2", older_scored_at=_utc(10))
        conn.close()

        rows = client.get("/api/screener-data").json()["data"]

        scores = {r["ticker"]: r["sentiment_score"] for r in rows if r["ticker"].startswith("SENTFRESH_")}
        assert scores == {"SENTFRESH_1": pytest.approx(0.61), "SENTFRESH_2": None}

    def test_a_newer_row_without_a_score_does_not_resurrect_an_old_one(self):
        conn = _conn()
        _seed_stock_with_history(conn, "SENTFRESH_2", older_scored_at=_utc(4), latest_score=None)
        conn.close()

        rows, _ = page_data_signal_rows.fetch_watchlist_signal_rows("SPY", ["SENTFRESH_2"])

        assert rows[0]["sentiment_score"] is None


class TestRowLevelReadersBoundScoreAge:
    @staticmethod
    def _seed(ticker, scored_at, score=0.4321):
        conn = _conn()
        conn.execute(
            "INSERT OR REPLACE INTO stock_signals (ticker, company_name, current_price, currency, last_updated) "
            "VALUES (?, ?, 10.0, 'USD', datetime('now'))", (ticker, ticker),
        )
        _seed_quant(conn, ticker, "2099-01-01", score, scored_at)
        conn.commit()
        conn.close()

    def test_alert_metadata_shows_a_recent_score_and_hides_an_old_one(self):
        self._seed("SENTFRESH_1", _utc(1))
        self._seed("SENTFRESH_2", _utc(10))

        meta = IntradayOrchestrator().get_asset_metadata(["SENTFRESH_1", "SENTFRESH_2"])

        assert meta["SENTFRESH_1"]["sentiment_score"] == pytest.approx(0.4321)
        assert meta["SENTFRESH_2"]["sentiment_score"] is None

    def test_ai_prompt_shows_a_recent_score_and_hides_an_old_one(self):
        self._seed("SENTFRESH_1", _utc(1))
        self._seed("SENTFRESH_2", _utc(10))
        engine = ai_engine.AIPromptEngine()

        fresh = engine.generate_prompt("SENTFRESH_1", "Quantamental Deep-Dive")
        old = engine.generate_prompt("SENTFRESH_2", "Quantamental Deep-Dive")

        assert "FinBERT News Sentiment: 0.432" in fresh
        assert "FinBERT News Sentiment: N/A" in old

    def test_index_detail_shows_a_recent_score_and_hides_an_old_one(self, client):
        conn = _conn()
        _seed_quant(conn, "^GSPC", "2099-01-01", 0.4321, _utc(1))
        conn.commit()
        conn.close()
        assert "(0.432)" in client.get("/index/^GSPC").text

        conn = _conn()
        _seed_quant(conn, "^GSPC", "2099-01-01", 0.4321, _utc(10))
        conn.commit()
        conn.close()
        assert "(0.432)" not in client.get("/index/^GSPC").text

    def test_the_newest_of_several_fresh_scores_wins(self):
        conn = _conn()
        _seed_quant(conn, "SENTFRESH_1", "2099-01-02", 0.2, _utc(1))
        _seed_quant(conn, "SENTFRESH_1", "2099-01-01", 0.9, _utc(1))
        conn.commit()
        conn.close()

        assert db_helpers.get_latest_sentiment_scores(["SENTFRESH_1", "SENTFRESH_2"]) == {"SENTFRESH_1": pytest.approx(0.2)}
        assert db_helpers.get_latest_sentiment_scores([]) == {}

    def test_a_newer_row_without_a_score_does_not_hide_a_fresh_one(self, client):
        self._seed("SENTFRESH_1", _utc(1))
        conn = _conn()
        _seed_quant(conn, "SENTFRESH_1", "2099-01-02", None, None)
        _seed_quant(conn, "^GSPC", "2099-01-01", 0.4321, _utc(1))
        _seed_quant(conn, "^GSPC", "2099-01-02", None, None)
        conn.commit()
        conn.close()

        meta = IntradayOrchestrator().get_asset_metadata(["SENTFRESH_1"])
        prompt = ai_engine.AIPromptEngine().generate_prompt("SENTFRESH_1", "Quantamental Deep-Dive")
        pulse = _mp.get_cached_pulse_from_db(["SENTFRESH_1"], refresh_rate=60)

        assert meta["SENTFRESH_1"]["sentiment_score"] == pytest.approx(0.4321)
        assert "FinBERT News Sentiment: 0.432" in prompt
        assert pulse["assets"][0]["sentiment_score"] == pytest.approx(0.4321)
        assert "(0.432)" in client.get("/index/^GSPC").text

    def test_stock_detail_without_a_stock_signals_row_applies_the_same_rule(self):
        conn = _conn()
        _seed_quant(conn, "SENTFRESH_1", "2099-01-01", 0.4321, _utc(1))
        _seed_quant(conn, "SENTFRESH_1", "2099-01-02", None, None)
        _seed_quant(conn, "SENTFRESH_2", "2099-01-01", 0.4321, _utc(10))
        conn.commit()
        conn.close()

        fresh, _ = page_data_stock.load_stock_row("SENTFRESH_1")
        old, _ = page_data_stock.load_stock_row("SENTFRESH_2")

        assert fresh["sentiment_score"] == pytest.approx(0.4321)
        assert fresh["sentiment_scored_at"] is not None
        assert old["sentiment_score"] is None


class TestSentimentCheckedAt:
    def _checked_at(self, ticker):
        conn = _conn()
        try:
            return [r[0] for r in conn.execute("SELECT sentiment_checked_at FROM quant_signals WHERE ticker = ?", (ticker,))]
        finally:
            conn.close()

    def _seed(self, ticker, date="2099-01-01", score=0.5, scored_at=None, checked_at=None):
        conn = _conn()
        conn.execute(
            "INSERT OR REPLACE INTO quant_signals (ticker, date, sentiment_score, sentiment_scored_at, sentiment_checked_at) VALUES (?, ?, ?, ?, ?)",
            (ticker, date, score, scored_at, checked_at),
        )
        conn.commit()
        conn.close()

    def test_a_score_sets_both_stamps(self):
        from news.huggingface_engine import _store_sentiment
        self._seed("SENTCHK_1", score=None)
        _store_sentiment("SENTCHK_1", 0.4)
        conn = _conn()
        row = conn.execute("SELECT sentiment_score, sentiment_scored_at, sentiment_checked_at FROM quant_signals WHERE ticker = 'SENTCHK_1'").fetchone()
        conn.close()
        assert row["sentiment_score"] == pytest.approx(0.4)
        assert row["sentiment_scored_at"] is not None and row["sentiment_checked_at"] == row["sentiment_scored_at"]

    def test_a_cleared_score_still_stamps_the_check(self):
        from news.huggingface_engine import _store_sentiment
        self._seed("SENTCHK_1", scored_at=_utc(20))
        _store_sentiment("SENTCHK_1", None)
        conn = _conn()
        row = conn.execute("SELECT sentiment_score, sentiment_scored_at, sentiment_checked_at FROM quant_signals WHERE ticker = 'SENTCHK_1'").fetchone()
        conn.close()
        assert row["sentiment_score"] is None and row["sentiment_scored_at"] is None
        assert row["sentiment_checked_at"] is not None

    def test_a_new_ticker_row_is_inserted_with_the_check_stamp(self):
        from news.huggingface_engine import _store_sentiment
        _store_sentiment("SENTCHK_2", 0.3)
        assert self._checked_at("SENTCHK_2")[0] is not None

    def test_a_failed_fetch_leaves_the_stamp_untouched(self):
        from news.huggingface_engine import SentimentUnavailableError, update_all_sentiment
        self._seed("SENTCHK_1", checked_at="2026-01-01 00:00:00")

        def unavailable(ticker, *a):
            raise SentimentUnavailableError(ticker)

        with patch("news.huggingface_engine._get_finbert_analyzer", return_value=object()), \
             patch("news.huggingface_engine.fetch_and_score_news", side_effect=unavailable), \
             patch("news.huggingface_engine.score_google_news", side_effect=unavailable), \
             patch("news.huggingface_engine.time"), \
             patch("news.huggingface_engine.notify"):
            update_all_sentiment(["SENTCHK_1"])
        assert self._checked_at("SENTCHK_1") == ["2026-01-01 00:00:00"]

    def _scan(self, ticker, score, google=None):
        from news.huggingface_engine import SentimentUnavailableError, update_all_sentiment

        def fetch(symbol, *a):
            if symbol != ticker:
                raise SentimentUnavailableError(symbol)
            return score

        with patch("news.huggingface_engine._get_finbert_analyzer", return_value=object()), \
             patch("news.huggingface_engine.fetch_and_score_news", side_effect=fetch), \
             patch("news.huggingface_engine.score_google_news", side_effect=lambda symbol, *a: google if symbol == ticker else None) as google_scan, \
             patch("news.huggingface_engine.time"), \
             patch("news.huggingface_engine.notify"):
            update_all_sentiment([ticker])
        return google_scan

    def test_a_finviz_score_stamps_both_times_and_skips_google(self):
        from news.huggingface_engine import HeadlineScore
        self._seed("SENTCHK_1", score=None, checked_at="2026-01-01 00:00:00")
        google = self._scan("SENTCHK_1", HeadlineScore(0.3, "empty"))
        conn = _conn()
        row = conn.execute("SELECT sentiment_score, sentiment_scored_at, sentiment_checked_at FROM quant_signals WHERE ticker = 'SENTCHK_1'").fetchone()
        conn.close()
        assert row["sentiment_score"] == pytest.approx(0.3)
        assert row["sentiment_scored_at"] is not None and row["sentiment_checked_at"] == row["sentiment_scored_at"]
        assert "SENTCHK_1" not in [c.args[0] for c in google.call_args_list]

    def test_no_headline_anywhere_clears_the_score_and_stamps_the_check(self):
        from news.huggingface_engine import HeadlineScore
        self._seed("SENTCHK_1", scored_at=_utc(20))
        self._scan("SENTCHK_1", HeadlineScore(None, "empty"))
        conn = _conn()
        row = conn.execute("SELECT sentiment_score, sentiment_scored_at, sentiment_checked_at FROM quant_signals WHERE ticker = 'SENTCHK_1'").fetchone()
        conn.close()
        assert row["sentiment_score"] is None and row["sentiment_scored_at"] is None and row["sentiment_checked_at"] is not None

    def test_get_sentiment_checked_at_is_the_max_across_rows(self):
        self._seed("SENTCHK_1", date="2099-01-01", checked_at="2026-02-01 00:00:00")
        self._seed("SENTCHK_1", date="2099-01-02", checked_at="2026-03-01 00:00:00")
        self._seed("SENTCHK_1", date="2099-01-03", checked_at=None)
        assert db_helpers.get_sentiment_checked_at("SENTCHK_1") == "2026-03-01 00:00:00"

    def test_get_sentiment_checked_at_is_none_when_never_checked(self):
        self._seed("SENTCHK_2")
        assert db_helpers.get_sentiment_checked_at("SENTCHK_2") is None
        assert db_helpers.get_sentiment_checked_at("SENTCHK_NONE") is None
