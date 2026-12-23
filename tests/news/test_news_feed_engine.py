"""
Unit tests for news.news_feed_engine pure functions.

Covers:
  _make_article_id()        — UUID present vs absent, SHA-256 hash determinism
  _build_ticker_source_map()— portfolio/watchlist union, 'both' label, ignored filter
  _fetch_full_text()        — vetted fetch only: https, public address, 2 redirects, 2 MB, no TLS-off retry
  _score_unscoredrows()     — sentiment is computed before the write transaction opens
  outbound_fetch_helpers.fetch_body() — an unusable declared charset falls back to UTF-8
"""
import io
import logging
import time
from unittest.mock import patch, MagicMock

import pytest
import requests

pytestmark = pytest.mark.restore_tables("data_migrations", "news_articles", "gfetcher_publishers")

from db import database
from db import schema as _db_schema
from db import connection as _conn
import news.news_feed_engine
from helpers import outbound_fetch_helpers
from news.news_feed_engine import (
    _make_article_id,
    _build_ticker_source_map,
    _fetch_full_text,
    mentions_ticker,
)


# ── _make_article_id ──────────────────────────────────────────────────────────

class TestMakeArticleId:
    def test_uses_uuid_when_present(self):
        item = {"uuid": "my-uuid-123"}
        assert _make_article_id(item, "AAPL", 1000.0) == "my-uuid-123"

    def test_uses_id_when_no_uuid(self):
        item = {"id": "item-id-456"}
        assert _make_article_id(item, "AAPL", 1000.0) == "item-id-456"

    def test_falls_back_to_sha256_hash(self):
        item = {"content": {"title": "Breaking News"}}
        result = _make_article_id(item, "AAPL", 1717840000.0)
        assert len(result) == 64  # SHA-256 hex digest

    def test_sha256_is_deterministic(self):
        item = {"content": {"title": "Same Headline"}}
        r1 = _make_article_id(item, "TSLA", 1717840000.0)
        r2 = _make_article_id(item, "TSLA", 1717840000.0)
        assert r1 == r2

    def test_different_inputs_produce_different_hashes(self):
        item_a = {"content": {"title": "Headline A"}}
        item_b = {"content": {"title": "Headline B"}}
        assert _make_article_id(item_a, "AAPL", 1000.0) != _make_article_id(item_b, "AAPL", 1000.0)


# ── _build_ticker_source_map ──────────────────────────────────────────────────

class TestBuildTickerSourceMap:
    def _run(self, portfolio_tickers, watchlist_tickers, ignored=None):
        combined = {t: {"ticker": t} for t in portfolio_tickers}
        cfg = {"IGNORED_TICKERS": ignored or []}
        with (
            patch("accounts.accounts_engine.get_combined_holdings", return_value=combined),
            patch("news.news_feed_engine.get_watchlist_tickers", return_value=watchlist_tickers),
            patch("news.news_feed_engine.load_config", return_value=cfg),
        ):
            return _build_ticker_source_map()

    def test_portfolio_only_ticker_labelled_portfolio(self):
        result = self._run(["AAPL"], [])
        assert result.get("AAPL") == "portfolio"

    def test_watchlist_only_ticker_labelled_watchlist(self):
        result = self._run([], ["TSLA"])
        assert result.get("TSLA") == "watchlist"

    def test_ticker_in_both_labelled_both(self):
        result = self._run(["MSFT"], ["MSFT"])
        assert result.get("MSFT") == "both"

    def test_ignored_ticker_excluded(self):
        result = self._run(["AAPL", "IGNORED"], [], ignored=["IGNORED"])
        assert "IGNORED" not in result
        assert "AAPL" in result

    def test_empty_portfolio_and_watchlist_returns_empty(self):
        result = self._run([], [])
        assert result == {}


class TestFetchFullText:
    def test_extracts_text_from_the_vetted_body(self):
        with patch("news.news_feed_engine.fetch_body", return_value="<html>x</html>") as fetch, \
             patch("trafilatura.extract", return_value="Article text") as extract, \
             patch("trafilatura.fetch_url", side_effect=AssertionError("trafilatura must not download")):
            assert _fetch_full_text("https://publisher.example/a") == "Article text"
        assert fetch.call_args.kwargs == {"max_redirects": news.news_feed_engine._ARTICLE_MAX_REDIRECTS}
        assert extract.call_args.args == ("<html>x</html>",)

    def test_article_fetch_allows_two_redirects_and_two_megabytes(self):
        assert news.news_feed_engine._ARTICLE_MAX_REDIRECTS == 2
        assert outbound_fetch_helpers.DEFAULT_MAX_BODY_BYTES == 2 * 1024 * 1024

    @pytest.mark.parametrize("url", ["", "N/A", None])
    def test_missing_url_returns_none_without_fetching(self, url):
        with patch("news.news_feed_engine.fetch_body") as fetch:
            assert _fetch_full_text(url) is None
        fetch.assert_not_called()

    def test_http_url_is_refused_before_any_lookup(self):
        with patch.object(outbound_fetch_helpers, "_resolve", side_effect=AssertionError("must not resolve")):
            assert _fetch_full_text("http://publisher.example/a") is None

    @pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.5", "10.0.0.71", "169.254.169.254", "::1"])
    def test_non_public_address_is_never_connected_to(self, address):
        with patch.object(outbound_fetch_helpers, "_resolve", return_value=[address]), \
             patch.object(outbound_fetch_helpers, "_get_pinned") as pinned:
            assert _fetch_full_text("https://publisher.example/a") is None
        pinned.assert_not_called()

    @pytest.mark.parametrize("body", ["", "   \n\t"])
    def test_empty_body_skips_trafilatura_and_logs_no_errors(self, body, caplog):
        with patch("news.news_feed_engine.fetch_body", return_value=body), \
             patch("trafilatura.extract", side_effect=AssertionError("must not parse an empty body")), \
             caplog.at_level(logging.DEBUG):
            assert _fetch_full_text("https://publisher.example/a") is None
        assert not [r for r in caplog.records if r.name.startswith("trafilatura")]

    def test_empty_body_with_real_trafilatura_logs_no_errors(self, caplog):
        with patch("news.news_feed_engine.fetch_body", return_value=""), caplog.at_level(logging.DEBUG):
            assert _fetch_full_text("https://publisher.example/a") is None
        assert not [r for r in caplog.records if r.name.startswith("trafilatura")]

    def test_a_bot_protection_page_returns_none(self):
        block = "Request unsuccessful. Incapsula incident ID: 577000450309695573-123"
        with patch("news.news_feed_engine.fetch_body", return_value="<html>x</html>"), \
             patch("trafilatura.extract", return_value=block):
            assert _fetch_full_text("https://publisher.example/a") is None

    def test_an_article_quoting_the_bot_protection_phrase_is_kept(self):
        text = "Readers saw Request unsuccessful. Incapsula incident ID: 1-2 on the site."
        with patch("news.news_feed_engine.fetch_body", return_value="<html>x</html>"), \
             patch("trafilatura.extract", return_value=text):
            assert _fetch_full_text("https://publisher.example/a") == text

    def test_fetch_failure_returns_none(self):
        with patch("news.news_feed_engine.fetch_body", side_effect=Exception("TLS handshake failed")):
            assert _fetch_full_text("https://publisher.example/a") is None


class TestFetchBodyCharset:
    TEXT = "<p>Café shares rose 3%</p>"

    def _fetch(self, content_type, body):
        response = requests.Response()
        response.status_code = 200
        response.headers["Content-Type"] = content_type
        response.encoding = requests.utils.get_encoding_from_headers(response.headers)
        response.raw = io.BytesIO(body)
        with patch.object(outbound_fetch_helpers, "_resolve", return_value=["93.184.216.34"]), \
             patch("requests.Session.request", return_value=response):
            return outbound_fetch_helpers.fetch_body("https://publisher.example/a", {})

    @pytest.mark.parametrize("charset", ["utf-8mb4", "x-unknown", "base64", "rot13", "idna", "undefined"])
    def test_a_charset_that_is_no_text_codec_is_read_as_utf8(self, charset):
        assert self._fetch(f"text/html; charset={charset}", self.TEXT.encode("utf-8")) == self.TEXT

    def test_undecodable_bytes_are_replaced_in_the_fallback(self):
        assert self._fetch("text/html; charset=utf-8mb4", b"a\xffb") == "a\ufffdb"

    def test_a_declared_text_codec_is_honoured(self):
        assert self._fetch("text/html; charset=windows-1252", self.TEXT.encode("windows-1252")) == self.TEXT

    def test_without_a_declared_charset_the_page_is_utf8(self):
        assert self._fetch("text/html", self.TEXT.encode("utf-8")) == self.TEXT


# ── _score_unscoredrows ───────────────────────────────────────────────────────

class TestScoreUnscoredRows:
    ARTICLES = [f"_LOCKTEST_{i}" for i in range(3)]

    def setup_method(self):
        conn = database.get_connection()
        try:
            for article_id in self.ARTICLES:
                conn.execute(
                    "INSERT INTO news_articles (article_id, ticker, source_list, headline, summary, published_at, fetched_at) "
                    "VALUES (?, 'LOCKTEST', 'portfolio', ?, 'summary', ?, ?)",
                    (article_id, f"Headline {article_id}", int(time.time()), int(time.time())),
                )
            conn.commit()
        finally:
            conn.close()

    def teardown_method(self):
        conn = database.get_connection()
        try:
            conn.execute("DELETE FROM news_articles WHERE ticker = 'LOCKTEST'")
            conn.commit()
        finally:
            conn.close()

    def test_no_write_transaction_is_open_while_an_article_is_scored(self):
        held_while_scoring = []

        def score_text(analyzer, text):
            held_while_scoring.append(
                [e["caller"] for e in list(_conn._open_writes.values()) if e["caller"].startswith("news_feed_engine.py")]
            )
            return 0.5

        conn = database.get_connection()
        try:
            with patch("news.huggingface_engine._get_finbert_analyzer", return_value=object()), \
                 patch("news.huggingface_engine._score_text", side_effect=score_text):
                news.news_feed_engine._score_unscoredrows(conn)
            rows = conn.execute(
                "SELECT sentiment_score, sentiment_label FROM news_articles WHERE ticker = 'LOCKTEST'"
            ).fetchall()
        finally:
            conn.close()

        assert held_while_scoring == [[]] * len(self.ARTICLES)
        assert [(r["sentiment_score"], r["sentiment_label"]) for r in rows] == [(0.5, "positive")] * len(self.ARTICLES)

    def test_an_article_whose_scoring_fails_stays_unscored(self):
        def score_text(analyzer, text):
            if "_LOCKTEST_1" in text:
                raise RuntimeError("model failure")
            return -0.5

        conn = database.get_connection()
        try:
            with patch("news.huggingface_engine._get_finbert_analyzer", return_value=object()), \
                 patch("news.huggingface_engine._score_text", side_effect=score_text):
                news.news_feed_engine._score_unscoredrows(conn)
            rows = conn.execute(
                "SELECT article_id, sentiment_score FROM news_articles WHERE ticker = 'LOCKTEST' ORDER BY article_id"
            ).fetchall()
        finally:
            conn.close()

        assert [(r["article_id"], r["sentiment_score"]) for r in rows] == [
            ("_LOCKTEST_0", -0.5), ("_LOCKTEST_1", None), ("_LOCKTEST_2", -0.5),
        ]


class TestMentionsTicker:
    def test_symbol_as_a_whole_word(self):
        assert mentions_ticker("NVDA", "NVIDIA Corporation", "Why NVDA fell today", "")
        assert mentions_ticker("BE", "Bloom Energy Corporation", "Bloom Energy (NYSE:BE) pitches fuel cells", "")

    def test_symbol_inside_another_word_does_not_count(self):
        assert not mentions_ticker("AMD", "Advanced Micro Devices, Inc.", "Cinema DAMDEN opens", "")

    def test_short_symbol_is_not_matched_on_its_own(self):
        assert not mentions_ticker("ET", "Energy Transfer LP", "Results due 8 a.m. ET", "")
        assert mentions_ticker("ET", "Energy Transfer LP", "Energy Transfer raises payout", "")

    def test_company_name_without_its_corporate_suffix_is_case_insensitive(self):
        assert mentions_ticker("GOOGL", "Alphabet Inc.", "Microsoft Is Worth More Than ALPHABET", "")
        assert mentions_ticker("TXN", "Texas Instruments Incorporated", "", "texas instruments guided lower")
        assert mentions_ticker("SCHW", "Charles Schwab Corporation (The", "Charles Schwab results", "")
        assert mentions_ticker("NSRGY", "Nestle S.A.", "Nestle cuts outlook", "")

    def test_symbol_of_four_or_more_letters_matches_in_any_case(self):
        assert mentions_ticker("SOFI", None, "Could Investing $10,000 in SoFi Make You a Millionaire?", "")
        assert mentions_ticker("NVDA", None, "why nvda fell", "")
        assert not mentions_ticker("NVDA", None, "nvdas results", "")

    def test_three_character_symbol_needs_exact_case(self):
        assert not mentions_ticker("NOW", None, "what to do now", "")
        assert not mentions_ticker("CAT", None, "a cat video", "")
        assert mentions_ticker("CAT", None, "CAT rallies", "")

    def test_symbol_amount_exclusion_still_applies_in_lower_case(self):
        assert not mentions_ticker("NOKS", None, "hydro targets 49b noks", "")

    def test_company_name_run_together_matches(self):
        assert mentions_ticker("JPM", "JP Morgan Chase & Co.", "Goldman Sachs vs. JPMorgan Chase: Which Financial Stock Is a Buy", "")

    def test_first_name_word_alone_matches_when_distinctive(self):
        assert mentions_ticker("NVDA", "NVIDIA Corporation", "Nvidia unveils a new chip", "")
        assert mentions_ticker("MU", "Micron Technology, Inc.", "Micron guides higher", "")

    def test_first_name_word_alone_needs_five_letters_and_no_common_word(self):
        assert not mentions_ticker("FB", "Face Platforms, Inc.", "A face lift for oil", "")
        assert not mentions_ticker("ET", "Energy Transfer LP", "Energy stocks slide", "")
        assert not mentions_ticker("AAL", "American Airlines Group", "American consumers pull back", "")
        assert not mentions_ticker("JPM", "JP Morgan Chase & Co.", "Morgan Stanley lifts targets", "")

    def test_exchange_suffix_is_dropped_from_the_symbol(self):
        assert mentions_ticker("PRY.MI", "PRYSMIAN", "Cable maker PRY rallies", "")

    def test_an_article_naming_neither_is_false(self):
        assert not mentions_ticker("META", "Meta Platforms, Inc.", "Wall Street Thinks Oklo Is a Buy", "Nearly every analyst is bullish on Oklo stock.")
        assert not mentions_ticker("PFE", "Pfizer Inc.", "Trump gas price plan", None)

    def test_missing_company_name_still_matches_the_symbol(self):
        assert mentions_ticker("AAPL", None, "AAPL gains", "")
        assert not mentions_ticker("AAPL", None, "Apple gains", "")


class TestMentionsTickerCurrencyAmounts:
    NOK = "Nokia Oyj"

    @pytest.mark.parametrize("headline", [
        "Norsk Hydro reaffirms 2030 EBITDA target of up to 49B NOK",
        "Hydro cuts 2026 capex outlook by NOK 1 bln, targets NOK 3 bln in savin",
        "NHY: Integrated strengths underpin selective growth and NOK 43–46 bill",
    ])
    def test_a_currency_amount_is_not_a_mention(self, headline):
        assert not mentions_ticker("NOK", self.NOK, headline, "")

    @pytest.mark.parametrize("headline", [
        "Why NOK jumped today",
        "NOK 5% higher on 5G deal",
    ])
    def test_a_real_symbol_mention_still_counts(self, headline):
        assert mentions_ticker("NOK", self.NOK, headline, "")

    @pytest.mark.parametrize("headline", [
        "CFO buys approximately NOK 300,000 worth of shares in Appear through related party",
        "IDEX Contemplates Raising NOK 80M at NOK 11 per Share",
        "Acceptances For 15,921,658 Shares At NOK 58.42 Per Share",
        "Technologies To Buy Shares At NOK 25.00 Per Share In Offering",
        "Priced at 58.42 NOK per share",
    ])
    def test_a_bare_money_amount_is_not_a_mention(self, headline):
        assert not mentions_ticker("NOK", self.NOK, headline, "")

    @pytest.mark.parametrize("headline", [
        "NOK 5% higher on 5G deal",
        "NOK 5.5% higher",
        "NOK 2026 outlook raised",
        "NOK 52-week high",
        "NOK 5.83 a share, says Nokia",
    ])
    def test_a_figure_that_is_not_money_keeps_the_mention(self, headline):
        assert mentions_ticker("NOK", self.NOK, headline, "")

    def test_a_symbol_that_is_not_a_currency_code_is_unaffected(self):
        assert mentions_ticker("MSFT", "Microsoft Corporation", "MSFT 300 price target", "")

    def test_an_amount_and_a_real_mention_in_the_same_text_counts(self):
        assert mentions_ticker("NOK", self.NOK, "Hydro targets 49B NOK; NOK shares rally", "")


def _repeat_rows(conn, ticker, headlines, summary, publisher="trefis.com", score=-0.9):
    for index, headline in enumerate(headlines):
        conn.execute(
            "INSERT INTO news_articles (article_id, ticker, source_list, headline, summary, publisher, published_at, fetched_at, sentiment_score, sentiment_label) "
            "VALUES (?, ?, 'portfolio', ?, ?, ?, ?, ?, ?, 'negative')",
            (f"{ticker}-{index}", ticker, headline, summary, publisher, int(time.time()), int(time.time()), score),
        )


class TestRepeatedSummaries:
    TEASER = "Today's big story: a site-wide teaser"

    def teardown_method(self):
        conn = database.get_connection()
        try:
            conn.execute("DELETE FROM news_articles WHERE ticker LIKE 'ZZREP%'")
            conn.commit()
        finally:
            conn.close()

    def test_a_summary_under_several_different_headlines_is_repeated_but_one_article_on_many_tickers_is_not(self):
        from db.helpers import get_repeated_news_summaries
        conn = database.get_connection()
        try:
            _repeat_rows(conn, "ZZREP1", ["One", "Two", "Three"], self.TEASER)
            for ticker in ("ZZREP2", "ZZREP3", "ZZREP4"):
                _repeat_rows(conn, ticker, ["Same article"], "A real summary")
            conn.commit()
            repeated = get_repeated_news_summaries(conn)
        finally:
            conn.close()
        assert ("trefis.com", self.TEASER) in repeated and ("trefis.com", "A real summary") not in repeated

    def test_article_summary_drops_only_a_repeated_one(self):
        from db.helpers import article_summary
        repeated = frozenset({("trefis.com", self.TEASER)})
        assert article_summary("Trefis.com", self.TEASER, repeated) is None
        assert article_summary("trefis.com", "Specific", repeated) == "Specific"
        assert article_summary(None, self.TEASER, repeated) == self.TEASER

    def test_scoring_uses_the_headline_alone_for_a_repeated_summary(self):
        conn = database.get_connection()
        try:
            _repeat_rows(conn, "ZZREP1", ["One", "Two", "Three"], self.TEASER, score=None)
            conn.execute("UPDATE news_articles SET sentiment_score = NULL, sentiment_label = NULL WHERE ticker = 'ZZREP1'")
            conn.commit()
            seen = []
            with patch("news.huggingface_engine._get_finbert_analyzer", return_value=object()), \
                 patch("news.huggingface_engine._score_text", side_effect=lambda analyzer, text: seen.append(text) or 0.0):
                news.news_feed_engine._score_unscoredrows(conn)
        finally:
            conn.close()
        assert sorted(seen) == ["One", "Three", "Two"]

    def test_migration_queues_stored_scores_of_a_repeated_summary_once(self):
        name = "news_articles_repeated_summary_unscored"
        conn = database.get_connection()
        try:
            conn.execute("DELETE FROM data_migrations WHERE name = ?", (name,))
            _repeat_rows(conn, "ZZREP1", ["One", "Two", "Three"], self.TEASER)
            _repeat_rows(conn, "ZZREP2", ["Solo"], "A real summary", score=0.4)
            conn.commit()
            _db_schema.migrate_db(conn, conn.cursor())
            rows = {r["ticker"]: r["sentiment_score"] for r in conn.execute("SELECT ticker, sentiment_score FROM news_articles WHERE ticker LIKE 'ZZREP%'")}
            assert rows == {"ZZREP1": None, "ZZREP2": 0.4}
            assert conn.execute("SELECT COUNT(*) FROM data_migrations WHERE name = ?", (name,)).fetchone()[0] == 1

            conn.execute("UPDATE news_articles SET sentiment_score = 0.7 WHERE ticker = 'ZZREP1'")
            conn.commit()
            _db_schema.migrate_db(conn, conn.cursor())
            assert conn.execute("SELECT MIN(sentiment_score) FROM news_articles WHERE ticker = 'ZZREP1'").fetchone()[0] == 0.7
        finally:
            conn.close()


class TestFeedTextMigration:
    _NAME = "news_articles_feed_text_repaired"

    def _insert(self, conn, article_id, summary, publisher, url):
        conn.execute(
            "INSERT INTO news_articles (article_id, ticker, company_name, source_list, headline, summary, url, publisher, published_at, is_premium, fetched_at) "
            "VALUES (?, 'ZZMIG', 'Mig Co', 'portfolio', 'h', ?, ?, ?, 1, 0, 1)",
            (article_id, summary, url, publisher),
        )

    def test_repairs_summary_and_empty_publisher_once_and_keeps_a_real_publisher(self):
        conn = database.get_connection()
        try:
            conn.execute("DELETE FROM data_migrations WHERE name = ?", (self._NAME,))
            self._insert(conn, "zzmig-1", "Key TakeawaysAkamai bought about $2. 6 million.", "", "https://www.tikr.com/blog/a")
            self._insert(conn, "zzmig-2", None, "24/7 Wall St.", "https://247wallst.com/b")
            self._insert(conn, "zzmig-3", "Clean text.", "", "")
            conn.commit()
            _db_schema.migrate_db(conn, conn.cursor())

            def stored(article_id):
                row = conn.execute("SELECT summary, publisher FROM news_articles WHERE article_id = ?", (article_id,)).fetchone()
                return row["summary"], row["publisher"]

            assert stored("zzmig-1") == ("Key Takeaways Akamai bought about $2.6 million.", "tikr.com")
            assert stored("zzmig-2") == (None, "24/7 Wall St.")
            assert stored("zzmig-3") == ("Clean text.", "")
            assert conn.execute("SELECT COUNT(*) FROM data_migrations WHERE name = ?", (self._NAME,)).fetchone()[0] == 1

            conn.execute("UPDATE news_articles SET summary = 'Edited $1. 5 after' WHERE article_id = 'zzmig-3'")
            conn.commit()
            _db_schema.migrate_db(conn, conn.cursor())
            assert stored("zzmig-3")[0] == "Edited $1. 5 after"
        finally:
            conn.close()


# ── fetch_ticker_news ─────────────────────────────────────────────────────────

class TestFetchTickerNews:
    def _item(self, uuid, age_seconds=3600, title=None):
        ticker = "ZZNEWS" + uuid.split("-")[1][0].upper()
        return {"uuid": uuid, "providerPublishTime": int(time.time()) - age_seconds,
                "content": {"title": title or f"{ticker} Headline {uuid}", "summary": "Body", "provider": {"displayName": "Wire"}}}

    def _fetch(self, ticker, items, source_map):
        with (
            patch("news.news_feed_engine.yahoo_engine.get_news", return_value=items),
            patch("news.news_feed_engine._build_ticker_source_map", return_value=source_map),
            patch("news.news_feed_engine._fetch_full_text", return_value=""),
            patch("news.news_feed_engine._score_new_articles") as scored,
        ):
            return news.news_feed_engine.fetch_ticker_news(ticker), scored

    def _rows(self, ticker):
        conn = database.get_connection()
        try:
            return conn.execute("SELECT article_id, source_list FROM news_articles WHERE ticker = ? ORDER BY article_id", (ticker,)).fetchall()
        finally:
            conn.close()

    def test_new_articles_are_stored_with_the_ticker_source_list_and_scored(self):
        inserted, scored = self._fetch("ZZNEWSA", [self._item("zznews-a1"), self._item("zznews-a2")], {"ZZNEWSA": "both"})
        assert inserted == 2
        assert [(r["article_id"], r["source_list"]) for r in self._rows("ZZNEWSA")] == [("zznews-a1", "both"), ("zznews-a2", "both")]
        scored.assert_called_once_with()

    def test_ticker_neither_held_nor_watched_is_labelled_market(self):
        inserted, _ = self._fetch("ZZNEWSB", [self._item("zznews-b1")], {})
        assert inserted == 1
        assert self._rows("ZZNEWSB")[0]["source_list"] == "market"

    def test_stale_and_already_stored_articles_are_not_counted(self):
        self._fetch("ZZNEWSC", [self._item("zznews-c1")], {})
        inserted, scored = self._fetch("ZZNEWSC", [self._item("zznews-c1"), self._item("zznews-c2", age_seconds=30 * 86400)], {})
        assert inserted == 0
        scored.assert_not_called()

    def test_failed_yahoo_call_returns_none_and_stores_nothing(self):
        inserted, scored = self._fetch("ZZNEWSD", None, {})
        assert inserted is None
        assert self._rows("ZZNEWSD") == []
        scored.assert_not_called()

    def test_article_naming_neither_symbol_nor_company_is_not_stored(self):
        inserted, scored = self._fetch("ZZNEWSE", [self._item("zznews-e1", title="Markets rally on rate hopes"), self._item("zznews-e2")], {})
        assert inserted == 1
        assert [r["article_id"] for r in self._rows("ZZNEWSE")] == ["zznews-e2"]
        scored.assert_called_once_with()

    def test_skipped_articles_are_counted_once_in_one_log_line(self, caplog):
        items = [self._item("zznews-f1", title="Markets rally"), self._item("zznews-f2", title="Oil slips"), self._item("zznews-f3")]
        with caplog.at_level(logging.INFO, logger="news.news_feed_engine"):
            inserted, _ = self._fetch("ZZNEWSF", items, {})
        assert inserted == 1
        assert [r.getMessage() for r in caplog.records if "skipped" in r.getMessage()] == [
            "News Feed: skipped 2 Yahoo article(s) for ZZNEWSF that name neither its symbol nor its company."
        ]


class TestBlockPageMigration:
    _NAME = "news_articles_block_pages_cleared"
    _BLOCK = "Request unsuccessful. Incapsula incident ID: 577000450309695573-123"

    def _insert(self, conn, article_id, summary, full_text, score):
        conn.execute(
            "INSERT INTO news_articles (article_id, ticker, company_name, source_list, headline, summary, full_text, body_fetched, "
            "sentiment_score, sentiment_label, url, publisher, published_at, is_premium, fetched_at) "
            "VALUES (?, 'ZZBLK', 'Blk Co', 'portfolio', 'h', ?, ?, 1, ?, 'Neutral', '', 'zacks.com', 1, 0, 1)",
            (article_id, summary, full_text, score),
        )

    def _set_rule(self, conn, policy, source, reason):
        conn.execute("DELETE FROM gfetcher_publishers WHERE domain = 'zacks.com'")
        conn.execute(
            "INSERT INTO gfetcher_publishers (domain, policy, source, reason, updated_at) VALUES ('zacks.com', ?, ?, ?, 'x')",
            (policy, source, reason),
        )

    def _rule(self, conn):
        row = conn.execute("SELECT policy, source, reason FROM gfetcher_publishers WHERE domain = 'zacks.com'").fetchone()
        return tuple(row)

    def test_clears_block_pages_and_the_untouched_seed_rule_once(self):
        conn = database.get_connection()
        try:
            conn.execute("DELETE FROM data_migrations WHERE name = ?", (self._NAME,))
            self._insert(conn, "zzblk-1", self._BLOCK, self._BLOCK, 0.1)
            self._insert(conn, "zzblk-2", "A real summary.", "A real article text.", 0.4)
            self._insert(conn, "zzblk-3", "Quotes Request unsuccessful. Incapsula incident ID: 1-2 inside.", "Longer real text.", 0.2)
            self._insert(conn, "zzblk-5", "Yahoo summary kept.", self._BLOCK, 0.5)
            self._set_rule(conn, "allow", "manual", "full text")
            conn.commit()
            _db_schema.migrate_db(conn, conn.cursor())

            def stored(article_id):
                row = conn.execute("SELECT summary, full_text, body_fetched, sentiment_score, sentiment_label FROM news_articles WHERE article_id = ?", (article_id,)).fetchone()
                return tuple(row)

            assert stored("zzblk-1") == (None, None, 0, None, None)
            assert stored("zzblk-2") == ("A real summary.", "A real article text.", 1, 0.4, "Neutral")
            assert stored("zzblk-3")[3] == 0.2
            assert stored("zzblk-5") == ("Yahoo summary kept.", None, 0, None, None)
            assert self._rule(conn) == ("block_bots", "manual", "bot-protection page instead of the article")
            assert conn.execute("SELECT COUNT(*) FROM data_migrations WHERE name = ?", (self._NAME,)).fetchone()[0] == 1

            self._insert(conn, "zzblk-4", self._BLOCK, self._BLOCK, 0.3)
            self._set_rule(conn, "allow", "manual", "full text")
            conn.commit()
            _db_schema.migrate_db(conn, conn.cursor())
            assert stored("zzblk-4")[0] == self._BLOCK
            assert self._rule(conn)[0] == "allow"
        finally:
            conn.close()

    def test_keeps_a_rule_the_operator_set(self):
        conn = database.get_connection()
        try:
            conn.execute("DELETE FROM data_migrations WHERE name = ?", (self._NAME,))
            self._set_rule(conn, "allow", "manual", "set in Settings")
            conn.commit()
            _db_schema.migrate_db(conn, conn.cursor())
            assert self._rule(conn) == ("allow", "manual", "set in Settings")
        finally:
            conn.close()


class TestOffTopicYahooMigration:
    _NAME = "news_articles_yahoo_off_topic_removed"

    def _insert(self, conn, article_id, ticker, headline, feed):
        conn.execute(
            "INSERT INTO news_articles (article_id, ticker, company_name, source_list, headline, summary, url, publisher, published_at, is_premium, fetched_at, feed_source) "
            "VALUES (?, ?, 'Zzoff Corporation', 'portfolio', ?, NULL, '', 'Wire', 1, 0, 1, ?)",
            (article_id, ticker, headline, feed),
        )

    def test_removes_non_mentioning_yahoo_rows_once_and_keeps_google_rows(self):
        conn = database.get_connection()
        try:
            conn.execute("DELETE FROM data_migrations WHERE name = ?", (self._NAME,))
            self._insert(conn, "zzoff-1", "ZZOFF", "Markets rally on rate hopes", "yahoo")
            self._insert(conn, "zzoff-2", "ZZOFF", "zzoff shares climb", "yahoo")
            self._insert(conn, "zzoff-3", "ZZOFF", "Markets rally on rate hopes", "google")
            conn.commit()
            _db_schema.migrate_db(conn, conn.cursor())
            kept = {r[0] for r in conn.execute("SELECT article_id FROM news_articles WHERE ticker = 'ZZOFF'")}
            assert kept == {"zzoff-2", "zzoff-3"}
            assert conn.execute("SELECT COUNT(*) FROM data_migrations WHERE name = ?", (self._NAME,)).fetchone()[0] == 1

            self._insert(conn, "zzoff-4", "ZZOFF", "Unrelated again", "yahoo")
            conn.commit()
            _db_schema.migrate_db(conn, conn.cursor())
            assert conn.execute("SELECT COUNT(*) FROM news_articles WHERE article_id = 'zzoff-4'").fetchone()[0] == 1
        finally:
            conn.close()


class TestDistinctStories:
    @staticmethod
    def _row(row_id, hours_ago, headline="Coke raises its dividend", summary=None, ticker="KO"):
        return {"id": row_id, "ticker": ticker, "headline": headline, "summary": summary, "published_at": 1_000_000 - int(hours_ago * 3600)}

    def _ids(self, *rows):
        from news.news_feed_engine import distinct_stories
        return [r["id"] for r in distinct_stories(list(rows))]

    def test_the_same_headline_within_a_day_is_one_story(self):
        assert self._ids(self._row(1, 0), self._row(2, 1, "Coke raises its dividend!"), self._row(3, 2, "Other news")) == [1, 3]

    def test_the_newest_copy_with_a_summary_stays_and_the_order_is_by_its_own_time(self):
        rows = self._row(1, 0), self._row(2, 1, "Between"), self._row(3, 2, summary="Details"), self._row(4, 3, summary="Older details")
        assert self._ids(*rows) == [2, 3]

    def test_a_recurring_title_days_apart_stays(self):
        assert self._ids(self._row(1, 0, "Form 8.3"), self._row(2, 48, "Form 8.3")) == [1, 2]

    def test_two_tickers_and_rows_without_words_are_never_merged(self):
        assert self._ids(self._row(1, 0), self._row(2, 0, ticker="PEP"), self._row(3, 1, "???"), self._row(4, 1, "???")) == [1, 2, 3, 4]
