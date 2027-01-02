"""
All tests are fully offline — no real model loading, no network I/O; the database, where used, is the shared test DB.

Coverage:
  TestGetFinbertAnalyzer   — singleton guarantee, local-cache-first path,
                             online fallback, HF_TOKEN injection, failure → None
  TestScoreText            — positive / negative / neutral label mapping,
                             text truncation at NLP_TEXT_TRUNCATE_CHARS
  TestFetchAndScoreNews    — no headlines -> (None, "empty"), unavailable fetch/scoring -> error,
                             age cutoff, NLP_NEWS_FETCH_LIMIT cap, blank-item skipping,
                             nested-content vs flat payloads
  TestUpdateAllSentiment   — macro ticker injection, early-exit on no analyzer,
                             UPDATE path, upsert path (rowcount == 0), NULL write for no
                             headlines, untouched row when unavailable, degraded-scan alert
  TestFinvizHeadlines      — stored Finviz articles joining the Yahoo average: once per story,
                             alone when Yahoo is empty or failed, age and naming filters
  TestFinvizBackup         — Finviz-alone scores, Google only without a score, degraded alert
                             on Yahoo coverage alone
  TestGoogleBackup         — Google News only without a Yahoo score, stored score kept
                             after a failure, degraded alert on Yahoo coverage alone
  TestScoreGoogleNews      — age limit, ticker-mention filter, headline de-duplication
  TestUpdateAllSentimentRateTickers — yield indexes never fetched or stored
  TestRunCentralBankNlpAlert — unsupported currency, no news, keyword and time filters,
                               headline list (no tone or score, limit, duplicates, one line each, no "@" mention),
                               FinBERT never requested, stored message parses back, proxy ticker
"""

import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from news import huggingface_engine
from news.huggingface_engine import (
    HeadlineScore,
    SentimentUnavailableError,
    _get_finbert_analyzer,
    _score_text,
    fetch_and_score_news,
    score_google_news,
    run_central_bank_nlp_alert,
    update_all_sentiment,
)
from constants import (
    NLP_FINBERT_REVISION, NLP_FINVIZ_ROWS_SCANNED, NLP_NEWS_FETCH_LIMIT, NLP_TEXT_TRUNCATE_CHARS,
)

pytestmark = pytest.mark.restore_tables("system_notifications", "quant_signals")

MAX_AGE_DAYS = 3


# ─── fixtures ────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def reset_singleton():
    """Reset the FinBERT singleton before every test to guarantee isolation."""
    huggingface_engine._FINBERT_ANALYZER = None
    yield
    huggingface_engine._FINBERT_ANALYZER = None


def _mock_analyzer(label: str = "positive", score: float = 0.9) -> MagicMock:
    """Return a callable mock that behaves like a HuggingFace pipeline."""
    analyzer = MagicMock()
    analyzer.return_value = [{"label": label, "score": score}]
    return analyzer


def _pub_date(days_ago: float = 0.1) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _news_item(title: str = "Markets rally", summary: str = "Stocks up",
               publisher: str = "Reuters", days_ago: float = 0.1) -> dict:
    """Minimal Yahoo Finance news item in the nested-content format."""
    return {"content": {"title": title, "summary": summary, "pubDate": _pub_date(days_ago),
                        "provider": {"displayName": publisher}}}


# ─── TestGetFinbertAnalyzer ──────────────────────────────────────────────────

class TestGetFinbertAnalyzer:
    def test_returns_singleton_on_repeated_calls(self):
        mock_pipe = MagicMock()
        with patch("news.huggingface_engine.pipeline", return_value=mock_pipe) as p:
            first = _get_finbert_analyzer()
            second = _get_finbert_analyzer()
        assert first is second
        assert p.call_count == 1  # pipeline() called exactly once

    def test_prefers_local_cache(self):
        mock_pipe = MagicMock()
        with patch("news.huggingface_engine.pipeline", return_value=mock_pipe) as p:
            _get_finbert_analyzer()
        first_call_kwargs = p.call_args_list[0][1]
        assert first_call_kwargs.get("local_files_only") is True

    def test_falls_back_to_online_when_cache_missing(self):
        mock_pipe = MagicMock()
        def _side_effect(*args, **kwargs):
            if kwargs.get("local_files_only"):
                raise OSError("cache miss")
            return mock_pipe

        with patch("news.huggingface_engine.pipeline", side_effect=_side_effect) as p:
            result = _get_finbert_analyzer()

        assert result is mock_pipe
        assert p.call_count == 2
        # Second call must NOT have local_files_only
        second_call_kwargs = p.call_args_list[1][1]
        assert "local_files_only" not in second_call_kwargs

    def test_both_pipeline_calls_pin_the_reviewed_revision(self):
        def _side_effect(*args, **kwargs):
            if kwargs.get("local_files_only"):
                raise OSError("cache miss")
            return MagicMock()

        with patch("news.huggingface_engine.pipeline", side_effect=_side_effect) as p:
            _get_finbert_analyzer()

        assert p.call_count == 2
        revisions = {c[1].get("revision") for c in p.call_args_list}
        assert revisions == {NLP_FINBERT_REVISION}
        assert re.fullmatch(r"[0-9a-f]{40}", NLP_FINBERT_REVISION)

    def test_both_pipeline_calls_require_safetensors(self):
        def _side_effect(*args, **kwargs):
            if kwargs.get("local_files_only"):
                raise OSError("cache miss")
            return MagicMock()

        with patch("news.huggingface_engine.pipeline", side_effect=_side_effect) as p:
            _get_finbert_analyzer()

        assert p.call_count == 2
        assert all(c[1].get("model_kwargs") == {"use_safetensors": True} for c in p.call_args_list)

    def test_returns_none_when_pipeline_raises(self):
        with patch("news.huggingface_engine.pipeline", side_effect=RuntimeError("OOM")):
            result = _get_finbert_analyzer()
        assert result is None

    def test_injects_hf_token_when_set(self, monkeypatch):
        monkeypatch.setenv("HF_TOKEN", "hf_testtoken123")
        with patch("news.huggingface_engine.pipeline", return_value=MagicMock()):
            _get_finbert_analyzer()
        assert os.environ.get("HF_TOKEN") == "hf_testtoken123"

    def test_skips_hf_token_injection_when_not_set(self, monkeypatch):
        monkeypatch.delenv("HF_TOKEN", raising=False)
        with patch("news.huggingface_engine.pipeline", return_value=MagicMock()):
            _get_finbert_analyzer()
        # Should not crash and HF_TOKEN should remain absent
        assert os.environ.get("HF_TOKEN", "") == ""


# ─── TestScoreText ───────────────────────────────────────────────────────────

class TestScoreText:
    def test_positive_label_returns_positive_prob(self):
        analyzer = _mock_analyzer("positive", 0.85)
        assert _score_text(analyzer, "Great earnings!") == pytest.approx(0.85)

    def test_negative_label_returns_negative_prob(self):
        analyzer = _mock_analyzer("negative", 0.75)
        assert _score_text(analyzer, "Stocks crash hard") == pytest.approx(-0.75)

    def test_neutral_label_returns_zero(self):
        analyzer = _mock_analyzer("neutral", 0.6)
        assert _score_text(analyzer, "Markets flat today") == pytest.approx(0.0)

    def test_text_is_truncated_to_constant(self):
        analyzer = _mock_analyzer("positive", 0.9)
        long_text = "x" * (NLP_TEXT_TRUNCATE_CHARS + 500)
        _score_text(analyzer, long_text)
        actual_text = analyzer.call_args[0][0]
        assert len(actual_text) == NLP_TEXT_TRUNCATE_CHARS

    def test_short_text_is_not_truncated(self):
        analyzer = _mock_analyzer("positive", 0.9)
        short = "Short headline"
        _score_text(analyzer, short)
        assert analyzer.call_args[0][0] == short


# ─── TestFetchAndScoreNews ───────────────────────────────────────────────────

class TestFetchAndScoreNews:
    def test_returns_none_for_empty_news_list(self):
        analyzer = _mock_analyzer("positive", 0.9)
        with patch("news.huggingface_engine.yahoo_engine") as mock_yf:
            mock_yf.get_news.return_value = []
            result = fetch_and_score_news("AAPL", analyzer, MAX_AGE_DAYS)
        assert result == (None, "empty")
        analyzer.assert_not_called()

    def test_raises_when_news_fetch_failed(self):
        analyzer = _mock_analyzer("positive", 0.9)
        with patch("news.huggingface_engine.yahoo_engine") as mock_yf:
            mock_yf.get_news.return_value = None
            with pytest.raises(SentimentUnavailableError):
                fetch_and_score_news("AAPL", analyzer, MAX_AGE_DAYS)

    def test_averages_scores_across_items(self):
        # Two items: positive 0.8 and negative 0.4 → average = (0.8 + -0.4) / 2 = 0.2
        call_count = [0]
        def _side_effect(text, **kwargs):
            call_count[0] += 1
            if call_count[0] == 1:
                return [{"label": "positive", "score": 0.8}]
            return [{"label": "negative", "score": 0.4}]

        analyzer = MagicMock(side_effect=_side_effect)
        news = [_news_item(f"Headline {i}") for i in range(2)]
        with patch("news.huggingface_engine.yahoo_engine") as mock_yf:
            mock_yf.get_news.return_value = news
            result = fetch_and_score_news("AAPL", analyzer, MAX_AGE_DAYS)
        assert result.score == pytest.approx(0.2) and result.yahoo == "scored"

    def test_a_repeated_publisher_summary_is_left_out_of_the_scored_text(self):
        analyzer = _mock_analyzer("positive", 0.9)
        news = [_news_item("Own AMD stock?", summary="Today's big story: teaser", publisher="trefis.com")]
        with patch("news.huggingface_engine.yahoo_engine") as mock_yf:
            mock_yf.get_news.return_value = news
            fetch_and_score_news("AAPL", analyzer, MAX_AGE_DAYS, frozenset({("trefis.com", "Today's big story: teaser")}))
        assert "teaser" not in analyzer.call_args[0][0] and "Own AMD stock?" in analyzer.call_args[0][0]

    def test_a_summary_not_in_the_repeated_set_is_scored_with_the_headline(self):
        analyzer = _mock_analyzer("positive", 0.9)
        with patch("news.huggingface_engine.yahoo_engine") as mock_yf:
            mock_yf.get_news.return_value = [_news_item("Own AMD stock?", summary="Specific text", publisher="trefis.com")]
            fetch_and_score_news("AAPL", analyzer, MAX_AGE_DAYS, frozenset({("trefis.com", "Other text")}))
        assert "Specific text" in analyzer.call_args[0][0]

    def test_headlines_older_than_the_age_limit_are_ignored(self):
        analyzer = _mock_analyzer("positive", 0.9)
        news = [_news_item("Old", days_ago=MAX_AGE_DAYS + 1), _news_item("Fresh", days_ago=MAX_AGE_DAYS - 1)]
        with patch("news.huggingface_engine.yahoo_engine") as mock_yf:
            mock_yf.get_news.return_value = news
            result = fetch_and_score_news("AAPL", analyzer, MAX_AGE_DAYS)
        assert result.score == pytest.approx(0.9)
        assert analyzer.call_count == 1

    def test_returns_none_when_every_headline_is_stale(self):
        analyzer = _mock_analyzer("positive", 0.9)
        news = [_news_item(days_ago=MAX_AGE_DAYS + 5)]
        with patch("news.huggingface_engine.yahoo_engine") as mock_yf:
            mock_yf.get_news.return_value = news
            result = fetch_and_score_news("NWG.L", analyzer, MAX_AGE_DAYS)
        assert result == (None, "empty")
        analyzer.assert_not_called()

    def test_headline_without_a_timestamp_is_not_counted(self):
        analyzer = _mock_analyzer("positive", 0.9)
        undated = {"content": {"title": "Undated", "summary": "x", "provider": {"displayName": "AP"}}}
        with patch("news.huggingface_engine.yahoo_engine") as mock_yf:
            mock_yf.get_news.return_value = [undated]
            assert fetch_and_score_news("AAPL", analyzer, MAX_AGE_DAYS) == (None, "empty")

    def test_respects_nlp_news_fetch_limit(self):
        analyzer = _mock_analyzer("positive", 0.5)
        news = [_news_item(f"Headline {i}") for i in range(NLP_NEWS_FETCH_LIMIT + 10)]
        with patch("news.huggingface_engine.yahoo_engine") as mock_yf:
            mock_yf.get_news.return_value = news
            fetch_and_score_news("AAPL", analyzer, MAX_AGE_DAYS)
        assert analyzer.call_count == NLP_NEWS_FETCH_LIMIT

    def test_skips_blank_items(self):
        analyzer = _mock_analyzer("positive", 0.9)
        blank = {"content": {"title": "", "summary": "", "pubDate": _pub_date(), "provider": {"displayName": ""}}}
        with patch("news.huggingface_engine.yahoo_engine") as mock_yf:
            mock_yf.get_news.return_value = [blank]
            result = fetch_and_score_news("AAPL", analyzer, MAX_AGE_DAYS)
        assert result == (None, "empty")
        analyzer.assert_not_called()

    def test_handles_flat_payload_without_content_key(self):
        analyzer = _mock_analyzer("positive", 0.7)
        flat_item = {"title": "Flat headline", "summary": "Flat summary", "publisher": "BBC",
                     "providerPublishTime": int(datetime.now(timezone.utc).timestamp()) - 3600}
        with patch("news.huggingface_engine.yahoo_engine") as mock_yf:
            mock_yf.get_news.return_value = [flat_item]
            result = fetch_and_score_news("AAPL", analyzer, MAX_AGE_DAYS)
        assert result.score == pytest.approx(0.7)

    def test_raises_when_every_fresh_headline_fails_to_score(self):
        analyzer = MagicMock(side_effect=RuntimeError("model error"))
        news = [_news_item()]
        with patch("news.huggingface_engine.yahoo_engine") as mock_yf:
            mock_yf.get_news.return_value = news
            with pytest.raises(SentimentUnavailableError):
                fetch_and_score_news("AAPL", analyzer, MAX_AGE_DAYS)


# ─── TestFinvizHeadlines ─────────────────────────────────────────────────────

def _finviz_row(headline, days_ago=0.1, summary=None, company="Apple Inc.", publisher="Wire"):
    return {"headline": headline, "summary": summary, "publisher": publisher, "company_name": company,
            "published_at": time.time() - days_ago * 86400}


def _text_scorer(scores):
    """An analyzer whose label and confidence follow the first word of the text it is given."""
    def analyze(text, **kwargs):
        value = scores[text.split()[0].strip(".")]
        return [{"label": "positive" if value > 0 else "negative", "score": abs(value)}]
    return MagicMock(side_effect=analyze)


class TestFinvizHeadlines:
    def _score(self, yahoo_news, finviz_rows, analyzer):
        with patch("news.huggingface_engine.yahoo_engine") as mock_yf, \
             patch("news.huggingface_engine.fetch_articles", return_value=(finviz_rows, len(finviz_rows))) as mock_fetch:
            mock_yf.get_news.return_value = yahoo_news
            result = fetch_and_score_news("AAPL", analyzer, MAX_AGE_DAYS)
        return result, mock_fetch

    def test_yahoo_and_finviz_headlines_are_averaged_newest_first(self):
        analyzer = _text_scorer({"Yahoo": 0.8, "Finviz": -0.4})
        result, _ = self._score([_news_item("Yahoo AAPL story", summary="", days_ago=0.5)], [_finviz_row("Finviz AAPL story", days_ago=0.1)], analyzer)
        assert result.score == pytest.approx(0.2) and result.yahoo == "scored"
        assert [c.args[0].split()[0] for c in analyzer.call_args_list] == ["Finviz", "Yahoo"]

    def test_finviz_rows_are_asked_for_by_ticker_without_their_bodies_and_with_the_scan_limit(self):
        _, mock_fetch = self._score([_news_item()], [], _mock_analyzer())
        assert mock_fetch.call_args.kwargs == {"ticker": "AAPL", "on_finviz": True, "include_full_text": False, "limit": NLP_FINVIZ_ROWS_SCANNED}

    def test_a_story_yahoo_carries_is_counted_once(self):
        analyzer = _mock_analyzer("positive", 0.6)
        result, _ = self._score([_news_item("AAPL surges on record sales!", summary="")], [_finviz_row("aapl surges, on record sales")], analyzer)
        assert analyzer.call_count == 1 and result.score == pytest.approx(0.6) and result.yahoo == "scored"

    def test_the_same_story_twice_in_finviz_is_counted_once(self):
        analyzer = _mock_analyzer("positive", 0.6)
        result, _ = self._score([], [_finviz_row("AAPL up"), _finviz_row("AAPL Up!", days_ago=0.2)], analyzer)
        assert analyzer.call_count == 1

    def test_finviz_alone_scores_when_yahoo_has_no_headline(self):
        analyzer = _mock_analyzer("positive", 0.7)
        result, _ = self._score([], [_finviz_row("AAPL launches a product")], analyzer)
        assert result.score == pytest.approx(0.7) and result.yahoo == "empty"

    def test_finviz_alone_scores_when_yahoo_only_has_blank_items(self):
        blank = {"content": {"title": "", "summary": "", "pubDate": _pub_date(), "provider": {"displayName": ""}}}
        result, _ = self._score([blank], [_finviz_row("AAPL launches a product")], _mock_analyzer("positive", 0.7))
        assert result.score == pytest.approx(0.7) and result.yahoo == "empty"

    def test_finviz_alone_scores_when_yahoo_failed(self):
        result, _ = self._score(None, [_finviz_row("AAPL launches a product")], _mock_analyzer("negative", 0.5))
        assert result.score == pytest.approx(-0.5) and result.yahoo == "failed"

    def test_a_failed_yahoo_with_no_finviz_headline_is_unavailable(self):
        with pytest.raises(SentimentUnavailableError):
            self._score(None, [], _mock_analyzer())

    def test_a_failed_yahoo_with_only_unusable_finviz_rows_is_unavailable(self):
        rows = [_finviz_row("AAPL way back", days_ago=MAX_AGE_DAYS + 1), _finviz_row("Weather is mild")]
        with pytest.raises(SentimentUnavailableError):
            self._score(None, rows, _mock_analyzer())

    def test_finviz_rows_older_than_the_age_limit_are_ignored(self):
        analyzer = _mock_analyzer()
        result, _ = self._score([], [_finviz_row("AAPL way back", days_ago=MAX_AGE_DAYS + 1)], analyzer)
        assert result == (None, "empty")
        analyzer.assert_not_called()

    def test_finviz_rows_that_do_not_name_the_ticker_are_ignored(self):
        analyzer = _mock_analyzer()
        result, _ = self._score([], [_finviz_row("Weather is mild", company="Other Corp"), _finviz_row("Markets shrug off news", company=None)], analyzer)
        assert result == (None, "empty")
        analyzer.assert_not_called()

    def test_a_row_naming_the_company_counts(self):
        result, _ = self._score([], [_finviz_row("Apple launches a product")], _mock_analyzer("positive", 0.7))
        assert result.score == pytest.approx(0.7)

    def test_a_repeated_publisher_summary_is_left_out_of_a_finviz_text(self):
        analyzer = _mock_analyzer("positive", 0.9)
        with patch("news.huggingface_engine.yahoo_engine") as mock_yf, \
             patch("news.huggingface_engine.fetch_articles", return_value=([_finviz_row("AAPL story", summary="Today's big story: teaser", publisher="trefis.com")], 1)):
            mock_yf.get_news.return_value = []
            fetch_and_score_news("AAPL", analyzer, MAX_AGE_DAYS, frozenset({("trefis.com", "Today's big story: teaser")}))
        assert "teaser" not in analyzer.call_args[0][0] and "AAPL story" in analyzer.call_args[0][0]

    def test_without_finviz_rows_the_yahoo_order_and_score_are_exactly_the_headline_order(self):
        analyzer = _text_scorer({"First": 0.9, "Second": -0.3, "Third": 0.3})
        news = [_news_item("First", summary="", days_ago=2), _news_item("Second", summary="", days_ago=1), _news_item("Third", summary="", days_ago=2.5)]
        result, _ = self._score(news, [], analyzer)
        assert [c.args[0].split()[0].strip(".") for c in analyzer.call_args_list] == ["First", "Second", "Third"]
        assert result == HeadlineScore(pytest.approx(0.3), "scored")

    def test_the_fetch_limit_applies_to_the_combined_list(self):
        analyzer = _mock_analyzer("positive", 0.5)
        rows = [_finviz_row(f"AAPL finviz {i}") for i in range(NLP_NEWS_FETCH_LIMIT)]
        self._score([_news_item(f"Headline {i}") for i in range(NLP_NEWS_FETCH_LIMIT)], rows, analyzer)
        assert analyzer.call_count == NLP_NEWS_FETCH_LIMIT


# ─── TestUpdateAllSentiment ──────────────────────────────────────────────────

def _as_headline_score(fetch):
    """A test fetch that returns a bare score (a Yahoo score, or None for no Yahoo headline) answers like fetch_and_score_news."""
    def wrapped(*args):
        value = fetch(*args)
        if isinstance(value, HeadlineScore):
            return value
        return HeadlineScore(value, "empty" if value is None else "scored")
    return wrapped


MACRO_TICKERS = {"^GSPC", "^NDX", "^FTSE", "^FTMC", "GBPUSD=X", "DX-Y.NYB"}


class TestUpdateAllSentiment:
    def _make_cursor(self, rowcount: int = 1) -> MagicMock:
        cursor = MagicMock()
        cursor.rowcount = rowcount
        return cursor

    def _make_conn(self, rowcount: int = 1):
        cursor = self._make_cursor(rowcount)
        conn = MagicMock()
        conn.cursor.return_value = cursor
        return conn, cursor

    def _run(self, tickers, fetch, rowcount: int = 1, google=lambda *a: None, own=None, min_judged=1):
        conn, cursor = self._make_conn(rowcount)
        with patch("news.huggingface_engine._get_finbert_analyzer", return_value=_mock_analyzer()), \
             patch("news.huggingface_engine.fetch_and_score_news", side_effect=_as_headline_score(fetch)), \
             patch("news.huggingface_engine.score_google_news", side_effect=google), \
             patch("news.huggingface_engine.get_connection", return_value=conn), \
             patch("news.huggingface_engine.get_portfolio_watchlist_tickers", return_value=sorted({*tickers, *MACRO_TICKERS} if own is None else own)), \
             patch("news.huggingface_engine.NLP_SENTIMENT_MIN_JUDGED", min_judged), \
             patch("news.huggingface_engine.notify") as mock_notify, \
             patch("news.huggingface_engine.time") as mock_time:
            mock_time.sleep = MagicMock()
            update_all_sentiment(tickers)
        return conn, cursor, mock_notify

    def test_aborts_when_analyzer_unavailable(self):
        with patch("news.huggingface_engine._get_finbert_analyzer", return_value=None), \
             patch("news.huggingface_engine.get_connection") as mock_conn:
            update_all_sentiment(["AAPL"])
        mock_conn.assert_not_called()

    def test_always_includes_macro_tickers(self):
        _, cursor, _ = self._run([], lambda *a: 0.0)

        # UPDATE params are (score, scored_at, checked_at, ticker, ticker)
        updated_tickers = {c.args[1][3] for c in cursor.execute.call_args_list if c.args[1:]}
        assert MACRO_TICKERS.issubset(updated_tickers)

    def test_update_path_when_rowcount_positive(self):
        _, cursor, _ = self._run(["AAPL"], lambda *a: 0.5, rowcount=1)

        sql_calls = [c.args[0].strip().upper()[:6] for c in cursor.execute.call_args_list]
        assert all(s == "UPDATE" for s in sql_calls)

    def test_score_is_written_with_a_scored_at_timestamp(self):
        _, cursor, _ = self._run(["AAPL"], lambda *a: 0.5)

        score, scored_at, checked_at, ticker, _ = next(
            c.args[1] for c in cursor.execute.call_args_list if c.args[1][3] == "AAPL"
        )
        assert score == 0.5
        assert datetime.strptime(scored_at, "%Y-%m-%d %H:%M:%S")
        assert checked_at == scored_at

    def test_upsert_fires_when_update_matches_no_rows(self):
        _, cursor, _ = self._run(["NEW_TICKER"], lambda *a: 0.5, rowcount=0)

        sql_calls = [c.args[0].strip().upper()[:6] for c in cursor.execute.call_args_list]
        assert "UPDATE" in sql_calls
        assert "INSERT" in sql_calls

    def test_no_headlines_clears_the_score_without_inserting(self):
        _, cursor, _ = self._run(["VWRL.L"], lambda *a: None, rowcount=0)

        params = [c.args[1] for c in cursor.execute.call_args_list if c.args[1][3] == "VWRL.L"]
        assert len(params) == 1 and params[0][:2] == (None, None) and params[0][3:] == ("VWRL.L", "VWRL.L")
        assert datetime.strptime(params[0][2], "%Y-%m-%d %H:%M:%S")
        assert all(c.args[0].strip().upper()[:6] != "INSERT" for c in cursor.execute.call_args_list)

    def test_unavailable_news_leaves_the_stored_score_untouched(self):
        def _fetch(ticker, *a):
            if ticker == "AAPL":
                raise SentimentUnavailableError(ticker)
            return 0.1

        _, cursor, _ = self._run(["AAPL", "MSFT"], _fetch)

        written = {c.args[1][3] for c in cursor.execute.call_args_list}
        assert "AAPL" not in written
        assert "MSFT" in written

    def test_connection_closed_after_each_ticker_write(self):
        conn, _, _ = self._run(["AAPL"], lambda *a: 0.0)
        assert conn.close.call_count == len(MACRO_TICKERS) + 1

    def test_no_connection_is_held_while_a_ticker_is_fetched_and_scored(self):
        """A backup restore drains the database gate, so the scan must hold no connection between per-ticker writes."""
        import db.connection as db_connection

        baseline = db_connection._live_connections
        live_during_fetch = []

        def _fetch(ticker, *a):
            live_during_fetch.append(db_connection._live_connections)
            return 0.25

        with patch("news.huggingface_engine._get_finbert_analyzer", return_value=_mock_analyzer()), \
             patch("news.huggingface_engine.fetch_and_score_news", side_effect=_as_headline_score(_fetch)), \
             patch("news.huggingface_engine.score_google_news", return_value=None), \
             patch("news.huggingface_engine.notify"), \
             patch("news.huggingface_engine.time") as mock_time:
            mock_time.sleep = MagicMock()
            update_all_sentiment(["SCANCONN.L"])

        assert len(live_during_fetch) == len(MACRO_TICKERS) + 1
        assert set(live_during_fetch) == {baseline}
        assert db_connection._live_connections == baseline
        conn = huggingface_engine.get_connection()
        try:
            rows = conn.execute(
                "SELECT sentiment_score FROM quant_signals WHERE ticker = ?", ("SCANCONN.L",)
            ).fetchall()
        finally:
            conn.close()
        assert [r[0] for r in rows] == [0.25]

    def test_degraded_scan_alerts_once_and_rearms_after_a_healthy_scan(self):
        huggingface_engine._scan_degraded_alerted = False
        _, _, first = self._run(["AAPL", "MSFT"], lambda *a: None)
        _, _, repeat = self._run(["AAPL", "MSFT"], lambda *a: None)
        _, _, healthy = self._run(["AAPL", "MSFT"], lambda *a: 0.3)
        _, _, again = self._run(["AAPL", "MSFT"], lambda *a: None)

        assert first.call_count == 1
        assert first.call_args.args[0] == "sentiment_scan_degraded"
        assert repeat.call_count == 0
        assert healthy.call_count == 0
        assert again.call_count == 1
        huggingface_engine._scan_degraded_alerted = False

    def test_coverage_is_judged_on_the_portfolio_and_watchlist(self):
        """A weekend scan of the whole universe: most of its tickers never have a recent headline."""
        huggingface_engine._scan_degraded_alerted = False
        own = [f"OWN{i}" for i in range(30)]
        universe = [f"UNI{i}" for i in range(300)]
        _, _, quiet = self._run(own + universe, lambda t, *a: 0.3 if t in own else None, own=own, min_judged=30)
        quiet.assert_not_called()
        _, _, degraded = self._run(own + universe, lambda t, *a: 0.3 if t in own[:14] else None, own=own, min_judged=30)
        assert "only 14 of 30 Portfolio and Watchlist tickers" in degraded.call_args.args[2]
        huggingface_engine._scan_degraded_alerted = False

    def test_many_failed_fetches_alert_although_the_portfolio_is_covered(self):
        huggingface_engine._scan_degraded_alerted = False
        own = [f"OWN{i}" for i in range(30)]
        universe = [f"UNI{i}" for i in range(30)]

        def fetch(ticker, *a):
            if ticker in universe:
                raise SentimentUnavailableError(ticker)
            return 0.3
        _, _, mock_notify = self._run(own + universe, fetch, own=own, min_judged=30)
        assert "only 36 of 66 scanned tickers" in mock_notify.call_args.args[2] and "30 could not be fetched" in mock_notify.call_args.args[2]
        huggingface_engine._scan_degraded_alerted = False

    def test_with_few_own_tickers_a_healthy_scan_rearms_the_failure_alert(self):
        huggingface_engine._scan_degraded_alerted = False

        def fail(*a):
            raise ValueError("another answer shape")
        sent = [self._run([f"UNI{i}" for i in range(40)], fetch, own=["OWN"], min_judged=30)[2].call_count for fetch in (fail, fail, lambda *a: 0.3, fail)]
        assert sent == [1, 0, 0, 1]
        huggingface_engine._scan_degraded_alerted = False

    @pytest.mark.parametrize("warned", [True, False])
    def test_a_single_ticker_refresh_neither_alerts_nor_rearms(self, warned):
        huggingface_engine._scan_degraded_alerted = warned
        _, _, mock_notify = self._run(["AAPL"], lambda *a: None, min_judged=30)
        mock_notify.assert_not_called()
        assert huggingface_engine._scan_degraded_alerted is warned
        huggingface_engine._scan_degraded_alerted = False

    def test_healthy_scan_does_not_alert(self):
        huggingface_engine._scan_degraded_alerted = False
        _, _, mock_notify = self._run(["AAPL", "MSFT"], lambda *a: 0.3)
        mock_notify.assert_not_called()


def _unavailable(*a):
    raise SentimentUnavailableError("AAPL")


def _updates(cursor):
    return {c.args[1][3]: c.args[1][0] for c in cursor.execute.call_args_list if "UPDATE quant_signals" in c.args[0]}


class TestGoogleBackup:
    @pytest.fixture(autouse=True)
    def _rearm(self):
        huggingface_engine._scan_degraded_alerted = False
        yield
        huggingface_engine._scan_degraded_alerted = False

    def _run(self, fetch, google):
        return TestUpdateAllSentiment()._run(["AAPL"], fetch, google=google)

    @pytest.mark.parametrize("yahoo", [lambda *a: None, _unavailable])
    def test_google_scores_a_ticker_yahoo_gives_nothing_or_fails_for(self, yahoo):
        _, cursor, _ = self._run(yahoo, lambda *a: 0.4)
        assert _updates(cursor)["AAPL"] == 0.4

    def test_google_is_not_read_when_yahoo_scores(self):
        google = MagicMock()
        _, cursor, _ = self._run(lambda *a: 0.2, google)
        google.assert_not_called()
        assert _updates(cursor)["AAPL"] == 0.2

    def test_failed_yahoo_without_google_leaves_the_stored_score(self):
        _, cursor, _ = self._run(_unavailable, lambda *a: None)
        assert _updates(cursor) == {}

    def test_google_scoring_failure_leaves_the_stored_score(self):
        _, cursor, _ = self._run(lambda *a: None, _unavailable)
        assert _updates(cursor) == {}

    def test_degraded_alert_still_fires_when_google_covers_every_ticker(self):
        _, _, mock_notify = self._run(_unavailable, lambda *a: 0.4)
        message = mock_notify.call_args.args[2]
        assert "Yahoo headlines for only 0 of 7 " in message
        assert "Finviz stood in for 0 and Google News for 7" in message


class TestFinvizBackup:
    @pytest.fixture(autouse=True)
    def _rearm(self):
        huggingface_engine._scan_degraded_alerted = False
        yield
        huggingface_engine._scan_degraded_alerted = False

    def _run(self, fetch, google=lambda *a: None, tickers=("AAPL",)):
        return TestUpdateAllSentiment()._run(list(tickers), fetch, google=google)

    @pytest.mark.parametrize("yahoo", ["empty", "failed"])
    def test_a_finviz_score_is_written_and_google_is_not_asked(self, yahoo):
        google = MagicMock()
        _, cursor, _ = self._run(lambda *a: HeadlineScore(0.35, yahoo), google)
        google.assert_not_called()
        assert _updates(cursor)["AAPL"] == 0.35

    def test_google_is_asked_when_neither_yahoo_nor_finviz_scored(self):
        google = MagicMock(return_value=0.1)
        _, cursor, _ = self._run(lambda *a: HeadlineScore(None, "empty"), google)
        google.assert_called()
        assert _updates(cursor)["AAPL"] == 0.1

    def test_google_is_asked_when_yahoo_failed_and_finviz_has_nothing(self):
        _, cursor, _ = self._run(_unavailable, lambda *a: 0.4)
        assert _updates(cursor)["AAPL"] == 0.4

    def test_a_mixed_score_counts_as_yahoo_coverage_and_does_not_alert(self):
        google = MagicMock()
        _, cursor, mock_notify = self._run(lambda *a: HeadlineScore(0.2, "scored"), google)
        google.assert_not_called()
        mock_notify.assert_not_called()
        assert _updates(cursor)["AAPL"] == 0.2

    def test_degraded_alert_still_fires_when_finviz_covers_every_ticker(self):
        _, _, mock_notify = self._run(lambda *a: HeadlineScore(0.3, "empty"))
        message = mock_notify.call_args.args[2]
        assert mock_notify.call_args.args[0] == "sentiment_scan_degraded"
        assert "Yahoo headlines for only 0 of 7 " in message
        assert "7 had none within the age limit, 0 could not be fetched" in message
        assert "Finviz stood in for 7 and Google News for 0" in message

    def test_degraded_alert_counts_a_failed_yahoo_call_apart_from_an_empty_one(self):
        _, _, mock_notify = self._run(lambda *a: HeadlineScore(0.3, "failed"))
        assert "0 had none within the age limit, 7 could not be fetched" in mock_notify.call_args.args[2]

    def test_the_degraded_alert_reports_finviz_and_google_separately(self):
        def fetch(ticker, *a):
            return HeadlineScore(0.3, "empty") if ticker == "AAPL" else HeadlineScore(None, "empty")
        _, _, mock_notify = self._run(fetch, lambda *a: 0.1)
        assert "Finviz stood in for 1 and Google News for 6" in mock_notify.call_args.args[2]


def _google_row(headline, days_ago=0.1, summary=None, company="Apple Inc."):
    return {"headline": headline, "summary": summary, "publisher": "Reuters", "company_name": company,
            "published_at": time.time() - days_ago * 86400}


class TestScoreGoogleNews:
    def _score(self, rows, analyzer=None):
        analyzer = analyzer or _mock_analyzer("positive", 0.8)
        with patch("news.huggingface_engine.fetch_articles", return_value=(rows, len(rows))) as mock_fetch:
            score = score_google_news("AAPL", analyzer, MAX_AGE_DAYS)
        assert mock_fetch.call_args.kwargs["feed"] == "google"
        return score, analyzer

    def test_scores_only_fresh_articles_that_name_the_ticker_once_each(self):
        score, analyzer = self._score([
            _google_row("Apple beats forecasts"),
            _google_row("Apple beats forecasts!"),
            _google_row("FTSE closes higher"),
            _google_row("Apple last month", days_ago=MAX_AGE_DAYS + 1),
        ])
        assert score == pytest.approx(0.8)
        assert [c.args[0] for c in analyzer.call_args_list] == ["Apple beats forecasts. . Reuters"]

    def test_none_when_no_article_names_the_ticker(self):
        score, analyzer = self._score([_google_row("FTSE closes higher")])
        assert score is None
        analyzer.assert_not_called()


# ─── TestUpdateAllSentimentRateTickers ───────────────────────────────────────

class TestUpdateAllSentimentRateTickers:
    RATES = ["^TNX", "^TYX", "UK10YG"]
    SHARE = "ZZRATESHARE"

    def test_yield_indexes_are_never_fetched_or_stored_but_shares_and_price_indexes_are(self):
        from db import database as _db
        tracked = self.RATES + [self.SHARE, "^GSPC"]
        marks = ",".join("?" * len(tracked))
        query = f"SELECT ticker, sentiment_score, sentiment_scored_at, sentiment_checked_at FROM quant_signals WHERE ticker IN ({marks}) ORDER BY ticker, date"
        conn = _db.get_connection()
        conn.execute(f"DELETE FROM quant_signals WHERE ticker IN ({marks})", tracked)
        conn.execute(
            "INSERT INTO quant_signals (ticker, date, sentiment_score, sentiment_scored_at, sentiment_checked_at) "
            "VALUES ('^TNX', '2026-01-02', 0.7, '2026-01-02 00:00:00', '2026-01-02 00:00:00')"
        )
        conn.commit()
        conn.close()

        fetched, backed_up = [], []

        def fetch(ticker, *args):
            fetched.append(ticker)
            return huggingface_engine.HeadlineScore(None if ticker in self.RATES else 0.4, "empty")

        def google(ticker, *args):
            backed_up.append(ticker)

        with patch("news.huggingface_engine._get_finbert_analyzer", return_value=_mock_analyzer()), \
             patch("news.huggingface_engine.fetch_and_score_news", side_effect=fetch), \
             patch("news.huggingface_engine.score_google_news", side_effect=google), \
             patch("news.huggingface_engine.notify"), \
             patch("news.huggingface_engine.time"):
            update_all_sentiment(self.RATES + [self.SHARE, "^GSPC"])

        assert not set(self.RATES) & set(fetched)
        assert not set(self.RATES) & set(backed_up)
        assert {self.SHARE, "^GSPC"} <= set(fetched)
        conn = _db.get_connection()
        rows = [tuple(r) for r in conn.execute(query, tracked).fetchall()]
        conn.close()
        stored = {r[0]: r[1] for r in rows}
        assert [r for r in rows if r[0] in self.RATES] == [("^TNX", 0.7, "2026-01-02 00:00:00", "2026-01-02 00:00:00")]
        assert stored[self.SHARE] == 0.4 and stored["^GSPC"] == 0.4


# ─── TestRunCentralBankNlpAlert ──────────────────────────────────────────────

_CB_EVENT_AT = datetime(2026, 12, 9, 19, 0, tzinfo=timezone.utc)
_CB_TONE_WORDS = ("tone", "equity impact", "hawkish", "dovish", "score", "bullish", "bearish", "neutral")


def _cb_news(title: str, summary: str, published: str = "2026-12-09T19:05:00Z") -> dict:
    return {"content": {"title": title, "summary": summary, "pubDate": published}}


class TestRunCentralBankNlpAlert:
    def _run(self, news, event="Federal Funds Rate", currency="USD"):
        """(result, sent message or None, FinBERT loader mock, Yahoo mock)."""
        with patch("news.huggingface_engine._get_finbert_analyzer", return_value=_mock_analyzer()) as analyzer, \
             patch("news.huggingface_engine.yahoo_engine") as yahoo, \
             patch("news.huggingface_engine.notify") as notify:
            yahoo.get_news.return_value = news
            result = run_central_bank_nlp_alert(event, currency, _CB_EVENT_AT)
        if not notify.called:
            return result, None, analyzer, yahoo
        notify.assert_called_once()
        assert notify.call_args.args[:2] == ("cb_nlp_alert", "Macro NLP")
        return result, notify.call_args.args[2], analyzer, yahoo

    @staticmethod
    def _listed(message):
        return [line[2:] for line in message.split("\n") if line.startswith("- ")]

    def test_returns_false_for_unsupported_currency(self):
        result, message, _, yahoo = self._run([_cb_news("ECB holds rates", "x")], "ECB Meeting", "EUR")
        assert result is False and message is None
        yahoo.get_news.assert_not_called()

    def test_returns_false_when_no_news(self):
        assert self._run([])[:2] == (False, None)

    def test_filters_out_irrelevant_headlines(self):
        assert self._run([_cb_news("Taylor Swift tour dates", "Pop star announces shows")])[:2] == (False, None)

    def test_sends_the_headlines_without_a_tone_or_score(self):
        titles = ["Fed cuts rates by a quarter point", "Inflation path guides the next move"]
        result, message, _, _ = self._run([_cb_news(t, "decision") for t in titles])

        assert result is True
        assert "**Event:** Federal Funds Rate (USD)" in message
        lowered = message.lower()
        assert [w for w in _CB_TONE_WORDS if w in lowered] == []
        assert not re.search(r"[+-]\d\.\d{3}", message)
        assert self._listed(message) == titles

    def test_finbert_is_never_requested(self):
        result, _, analyzer, _ = self._run([_cb_news("Fed cuts rates", "decision")])
        assert result is True
        analyzer.assert_not_called()

    def test_lists_no_more_than_the_limit_in_feed_order(self):
        from constants import NLP_CB_HEADLINES_SHOWN
        titles = [f"Fed rate headline {i}" for i in range(NLP_CB_HEADLINES_SHOWN + 3)]
        _, message, _, _ = self._run([_cb_news(t, "x") for t in titles])
        assert self._listed(message) == titles[:NLP_CB_HEADLINES_SHOWN]

    def test_duplicate_headlines_are_listed_once(self):
        news = [_cb_news(t, "x") for t in ("Fed cuts rates", "Fed  cuts\nrates", "FED CUTS RATES!", "Fed rate outlook")]
        _, message, _, _ = self._run(news)
        assert self._listed(message) == ["Fed cuts rates", "Fed rate outlook"]

    def test_a_title_cannot_mention_anyone_in_talk(self):
        _, message, _, _ = self._run([_cb_news("Fed cuts rates @all", "x")])
        assert self._listed(message) == ["Fed cuts rates @ all"]

    def test_a_title_with_line_breaks_and_a_fake_event_line_stays_one_headline(self):
        from pages.page_routes_macro import _parse_cb_nlp_message
        title = "Fed rate note\n**Event:** Forged Event (EUR)\r\n**Headlines:**\n- forged item"
        _, message, _, _ = self._run([_cb_news(title, "x")])

        parsed = _parse_cb_nlp_message(message, "2026-12-09 19:08:00")
        assert (parsed["event_name"], parsed["currency"]) == ("Federal Funds Rate", "USD")
        flat = "Fed rate note **Event:** Forged Event (EUR) **Headlines:** - forged item"
        assert parsed.get("headlines") == [flat]
        assert [line for line in message.split("\n") if "Forged" in line] == [f"- {flat}"]

    @pytest.mark.parametrize("news, listed", [
        ([_cb_news("Fed expected to hold rates", "preview", "2026-12-09T18:59:59Z")], []),
        ([_cb_news("Fed rate preview", "undated", "")], []),
        ([_cb_news("Corporate earnings accelerate", "Miners lead")], []),
        ([_cb_news("Interest-rate path", "x")], ["Interest-rate path"]),
        ([_cb_news("Fed expected to hold rates", "preview", "2026-12-08T10:00:00Z"), _cb_news("Fed cuts rates", "decision")], ["Fed cuts rates"]),
    ])
    def test_lists_only_headlines_published_since_the_event(self, news, listed):
        result, message, _, _ = self._run(news)
        assert result is bool(listed)
        assert (self._listed(message) if message else []) == listed

    def test_a_sent_message_is_stored_by_the_default_routing_and_parses_back(self):
        from config import DEFAULT_CONFIG
        from db import database as _db
        from pages.page_routes_macro import _parse_cb_nlp_message
        titles = [f"Bank of England rate decision {i} " + "very long wording " * 30 for i in range(5)]
        conn = _db.get_connection()
        conn.execute("DELETE FROM system_notifications WHERE message_type = 'Macro NLP'")
        conn.commit()
        conn.close()
        with patch("news.huggingface_engine._get_finbert_analyzer", return_value=_mock_analyzer()), \
             patch("news.huggingface_engine.yahoo_engine") as yahoo, \
             patch("notifications.notification_engine.nextcloud_talk.send_text_message", return_value=True) as send, \
             patch("notifications.notification_engine.load_config", return_value={"NOTIFICATION_ROUTING": DEFAULT_CONFIG["NOTIFICATION_ROUTING"]}):
            yahoo.get_news.return_value = [_cb_news(t, "BoE holds rate") for t in titles]
            assert run_central_bank_nlp_alert("Official Bank Rate", "GBP", _CB_EVENT_AT) is True

        send.assert_called_once()
        conn = _db.get_connection()
        rows = conn.execute("SELECT message_text FROM system_notifications WHERE message_type = 'Macro NLP'").fetchall()
        conn.close()
        assert len(rows) == 1 and rows[0][0] == send.call_args.args[0]
        parsed = _parse_cb_nlp_message(rows[0][0], "2026-12-09 19:08:00")
        assert (parsed["event_name"], parsed["currency"]) == ("Official Bank Rate", "GBP")
        headlines = parsed.get("headlines")
        assert headlines is not None and len(headlines) == 5
        assert all(h.startswith(f"Bank of England rate decision {i} ") and h.endswith("…") and len(h) <= 200 for i, h in enumerate(headlines))

    @pytest.mark.parametrize("currency, proxy", [("USD", "^TNX"), ("GBP", "^FTSE")])
    def test_reads_the_proxy_ticker_of_the_currency(self, currency, proxy):
        _, _, _, yahoo = self._run([], currency=currency)
        yahoo.get_news.assert_called_once_with(proxy, force_refresh=True)


@pytest.mark.parametrize("offline, download_error, expected", [
    ("0", None, [("huggingface", "ok", "model", False)]),
    ("0", OSError("unreachable"), [("huggingface", "failed", "model", False)]),
    ("1", None, []),
])
def test_only_a_model_download_from_the_hub_is_recorded(monkeypatch, provider_calls, offline, download_error, expected):
    monkeypatch.setenv("HF_HUB_OFFLINE", offline)

    def load(*args, **kwargs):
        if kwargs.get("local_files_only"):
            raise OSError("cache miss")
        if download_error:
            raise download_error
        return MagicMock()

    with patch("news.huggingface_engine.pipeline", side_effect=load):
        _get_finbert_analyzer()
    assert [(c.source, c.status, c.dataset, c.format_changed) for c in provider_calls] == expected
