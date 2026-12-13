"""The Finviz News Fetcher: what it stores, how it avoids doubling another feed's articles, its runner, schedule and routes."""
import time
from unittest.mock import patch

import pytest
from starlette.background import BackgroundTasks

from data_sources import finviz
from data_sources.gate import ProviderGate
from db.database import get_connection
from news import finviz_news
from news.finviz_news import FEED_SOURCE, _merge_and_prune, _store, run_fetch, summary, trouble
from news.news_feed_engine import fetch_articles, headline_key
from scheduling import scheduler_engine, scheduler_jobs
from scheduling.scheduler_manifest import JOB_GRAPH, display_name_for_config_key, finviz_news_scheduled

pytestmark = pytest.mark.restore_tables("news_articles", "data_source_symbols", "scheduler_run_log", "system_notifications")

NOW = time.time()
CUTOFF = NOW - 7 * 86400
YAHOO_URL = "https://finance.yahoo.com/news/apple-surges-123.html"
ON = {"SCHEDULING": {"FINVIZ_NEWS": {"ENABLED": True, "FREQUENCY": "mon-fri", "START_TIME": "07:00", "END_TIME": "22:00", "INTERVAL_HOURS": 1}},
      "DATA_SOURCES": {"finviz": {"enabled": True}}}


def item(title="AAPL surges on record sales", url=YAHOO_URL, published_at=None, publisher="Wire", precision=None):
    return {"title": title, "url": url, "published_at": NOW - 3600 if published_at is None else published_at, "publisher": publisher, "published_precision": precision}


def seed(feed, ticker="AAPL", headline="Seeded", url="https://example.com/seed", published_at=None, article_id=None):
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO news_articles (article_id, ticker, source_list, headline, url, published_at, fetched_at, feed_source) VALUES (?, ?, 'portfolio', ?, ?, ?, ?, ?)",
            (article_id or f"{feed}|{ticker}|{url}", ticker, headline, url, int(NOW - 3600 if published_at is None else published_at), int(NOW), feed),
        )
        conn.commit()
    finally:
        conn.close()


def rows(**where):
    conn = get_connection()
    try:
        clause = " AND ".join(f"{k} = ?" for k in where) or "1 = 1"
        return [dict(r) for r in conn.execute(f"SELECT * FROM news_articles WHERE {clause} ORDER BY id", tuple(where.values())).fetchall()]
    finally:
        conn.close()


def verify(*tickers):
    conn = get_connection()
    try:
        conn.executemany("INSERT INTO data_source_symbols (ticker, source, source_symbol, status, checked_at) VALUES (?, 'finviz', ?, 'verified', '2026-12-11 23:30:00')",
                         [(t, t) for t in tickers])
        conn.commit()
    finally:
        conn.close()


@pytest.fixture(autouse=True)
def _finviz_on(monkeypatch):
    gate = ProviderGate("finviz", cooldown_seconds=120, persist_cooldown=False)
    monkeypatch.setattr(finviz, "GATE", gate)
    monkeypatch.setattr(finviz, "load_config", lambda: {"DATA_SOURCES": {"finviz": {"enabled": True, "calls_per_minute": 13}}})
    monkeypatch.setattr(finviz_news, "_news_settings", lambda: (5, 7, CUTOFF))
    monkeypatch.setattr(finviz_news, "_get_company_name", lambda ticker: None)
    monkeypatch.setattr(finviz_news, "_build_ticker_source_map", lambda: {"AAPL": "portfolio", "MSFT": "watchlist"})
    monkeypatch.setattr(finviz_news, "_score_new_articles", lambda: None)
    monkeypatch.setattr(finviz_news, "_fetch_full_text", lambda url: None)


def run(monkeypatch, tickers=("AAPL",), verified=None, found=None, market=(), complete=True):
    """run_fetch with collector tickers, verified symbols, per-ticker headlines and the market list stubbed."""
    verify(*(tickers if verified is None else verified))
    monkeypatch.setattr(finviz_news, "collector_tickers", lambda: list(tickers))
    asked = []

    def ticker_news(wanted):
        asked.append(list(wanted))
        if isinstance(found, Exception):
            raise found
        return finviz.TickerNews(found or {}, complete)

    monkeypatch.setattr(finviz.ADAPTER, "ticker_news", ticker_news)
    monkeypatch.setattr(finviz, "ticker_news", ticker_news)

    def market_news():
        if isinstance(market, Exception):
            raise market
        return market

    monkeypatch.setattr(finviz, "market_news", market_news)
    counts = run_fetch()
    return counts, asked


class TestStore:
    def test_a_headline_is_stored_as_a_finviz_row_marked_on_finviz(self):
        stored = _store("AAPL", "portfolio", "Apple Inc", [item(precision="day")], CUTOFF)
        [row] = rows(ticker="AAPL")
        assert stored == [(row["article_id"], YAHOO_URL)]
        assert (row["feed_source"], row["on_finviz"], row["source_list"], row["company_name"], row["published_precision"]) == (FEED_SOURCE, 1, "portfolio", "Apple Inc", "day")
        assert row["headline"] == "AAPL surges on record sales" and row["publisher"] == "Wire" and row["sentiment_score"] is None

    @pytest.mark.parametrize("bad", [{"title": None}, {"title": ""}, {"url": None}, {"published_at": None}, {"published_at": CUTOFF - 1}], ids=["no title", "blank title", "no url", "no time", "expired"])
    def test_unusable_or_expired_headlines_are_not_stored(self, bad):
        assert _store("AAPL", "portfolio", None, [{**item(), **bad}], CUTOFF) == []
        assert rows() == []

    def test_a_headline_is_stored_once_however_often_it_is_listed(self):
        _store("AAPL", "portfolio", None, [item(), item()], CUTOFF)
        assert _store("AAPL", "portfolio", None, [item()], CUTOFF) == []
        assert len(rows(ticker="AAPL")) == 1

    def test_a_story_another_feed_stored_for_the_ticker_is_marked_not_stored_again_by_url(self):
        seed("yahoo", url=YAHOO_URL, headline="Apple surges")
        assert _store("AAPL", "portfolio", None, [item(url="https://www.finance.yahoo.com/news/apple-surges-123.html/?utm=x#top", title="Different words")], CUTOFF) == []
        [row] = rows()
        assert (row["feed_source"], row["on_finviz"]) == ("yahoo", 1)

    def test_a_story_another_feed_stored_is_matched_by_headline_words_under_another_link(self):
        seed("google", url="https://news.google.com/rss/articles/abc", headline="AAPL Surges on Record Sales!")
        assert _store("AAPL", "portfolio", None, [item(title="aapl surges, on record sales")], CUTOFF) == []
        [row] = rows()
        assert (row["feed_source"], row["on_finviz"]) == ("google", 1)

    def test_the_same_story_for_a_different_ticker_is_kept(self):
        seed("yahoo", ticker="MSFT", url=YAHOO_URL, headline="AAPL surges on record sales")
        assert len(_store("AAPL", "portfolio", None, [item()], CUTOFF)) == 1
        assert [(r["ticker"], r["feed_source"], r["on_finviz"]) for r in rows()] == [("MSFT", "yahoo", 0), ("AAPL", "finviz", 1)]

    def test_the_same_story_is_stored_for_each_ticker_that_it_names(self):
        _store("AAPL", "portfolio", None, [item()], CUTOFF)
        _store("MSFT", "watchlist", None, [item()], CUTOFF)
        assert sorted(r["ticker"] for r in rows(feed_source="finviz")) == ["AAPL", "MSFT"]

    def test_an_already_marked_row_stays_marked(self):
        seed("yahoo")
        _store("AAPL", "portfolio", None, [item(url="https://example.com/seed", title="Other")], CUTOFF)
        _store("AAPL", "portfolio", None, [item(url="https://example.com/seed", title="Other")], CUTOFF)
        assert [r["on_finviz"] for r in rows()] == [1]


class TestMergeAndPrune:
    def test_a_finviz_row_another_feed_stores_later_is_deleted_and_that_row_marked(self):
        _store("AAPL", "portfolio", None, [item()], CUTOFF)
        seed("yahoo", url="https://finance.yahoo.com/news/apple-surges-123.html", headline="Other words")
        _merge_and_prune(CUTOFF)
        assert [(r["feed_source"], r["on_finviz"]) for r in rows()] == [("yahoo", 1)]

    def test_a_later_row_is_found_by_headline_words_too(self):
        _store("AAPL", "portfolio", None, [item(url="https://example.com/finviz-link")], CUTOFF)
        seed("google", url="https://news.google.com/x", headline="AAPL surges on record sales")
        _merge_and_prune(CUTOFF)
        assert [(r["feed_source"], r["on_finviz"]) for r in rows()] == [("google", 1)]

    def test_a_row_of_another_ticker_does_not_merge(self):
        _store("AAPL", "portfolio", None, [item()], CUTOFF)
        seed("yahoo", ticker="MSFT", url=YAHOO_URL)
        _merge_and_prune(CUTOFF)
        assert sorted((r["ticker"], r["feed_source"]) for r in rows()) == [("AAPL", "finviz"), ("MSFT", "yahoo")]

    def test_expiry_deletes_only_expired_finviz_rows(self):
        seed("finviz", url="https://example.com/old-finviz", headline="Old finviz", published_at=CUTOFF - 60)
        seed("finviz", url="https://example.com/new-finviz", headline="New finviz")
        seed("yahoo", url="https://example.com/old-yahoo", headline="Old yahoo", published_at=CUTOFF - 60)
        seed("google", url="https://example.com/old-google", headline="Old google", published_at=CUTOFF - 60)
        _merge_and_prune(CUTOFF)
        assert sorted(r["headline"] for r in rows()) == ["New finviz", "Old google", "Old yahoo"]

    def test_nothing_stored_is_a_quiet_no_op(self):
        _merge_and_prune(CUTOFF)
        assert rows() == []


class TestRunFetch:
    def test_only_headlines_naming_the_ticker_are_stored(self, monkeypatch):
        found = {"AAPL": [item("AAPL surges on record sales", "https://example.com/a"), item("Weather today is mild", "https://example.com/b"),
                          item("Why MSFT fell", "https://example.com/c")]}
        counts, _ = run(monkeypatch, found=found)
        assert [r["headline"] for r in rows(ticker="AAPL")] == ["AAPL surges on record sales"]
        assert counts["ticker_articles"] == 1 and counts["tickers"] == 1

    def test_a_headline_naming_the_company_counts(self, monkeypatch):
        monkeypatch.setattr(finviz_news, "_get_company_name", lambda ticker: "Microsoft Corporation")
        counts, _ = run(monkeypatch, tickers=("MSFT",), found={"MSFT": [item("Microsoft opens a new campus", "https://example.com/m")]})
        assert counts["ticker_articles"] == 1 and rows(ticker="MSFT")[0]["source_list"] == "watchlist"

    def test_a_ticker_with_no_listed_source_gets_the_market_list(self, monkeypatch):
        monkeypatch.setattr(finviz_news, "_build_ticker_source_map", lambda: {})
        run(monkeypatch, found={"AAPL": [item()]})
        assert rows(ticker="AAPL")[0]["source_list"] == "market"

    def test_only_verified_symbols_are_asked(self, monkeypatch):
        _, asked = run(monkeypatch, tickers=("AAPL", "MSFT", "KO"), verified=("AAPL", "KO"), found={"AAPL": [item()]})
        assert asked == [["AAPL", "KO"]]

    def test_no_verified_symbol_asks_nothing_for_tickers(self, monkeypatch):
        counts, asked = run(monkeypatch, tickers=("AAPL",), verified=(), market=[item("Markets open", "https://example.com/mk")])
        assert asked == [] and counts["tickers"] == 0 and counts["tickers_complete"] is True and counts["market_articles"] == 1
        assert not trouble(counts)

    def test_the_market_list_is_stored_under_the_market_ticker(self, monkeypatch):
        counts, _ = run(monkeypatch, market=[item("Markets open", "https://example.com/mk", precision="day")])
        [row] = rows(ticker="MARKET")
        assert (row["source_list"], row["feed_source"], row["on_finviz"], row["published_precision"], row["company_name"]) == ("market", "finviz", 1, "day", None)
        assert counts["market_articles"] == 1

    def test_a_failing_ticker_half_leaves_the_market_half_stored(self, monkeypatch):
        counts, _ = run(monkeypatch, found=RuntimeError("boom"), market=[item("Markets open", "https://example.com/mk")])
        assert counts["market_articles"] == 1 and counts["tickers_complete"] is False and trouble(counts)
        assert len(rows(ticker="MARKET")) == 1

    @pytest.mark.parametrize("market", [RuntimeError("boom"), None], ids=["raises", "none"])
    def test_a_failing_market_half_leaves_the_ticker_half_stored(self, monkeypatch, market):
        counts, _ = run(monkeypatch, found={"AAPL": [item()]}, market=market)
        assert counts["market_articles"] is None and counts["ticker_articles"] == 1 and trouble(counts)
        assert len(rows(ticker="AAPL")) == 1 and rows(ticker="MARKET") == []

    def test_a_partial_ticker_round_is_trouble_but_keeps_what_was_read(self, monkeypatch):
        counts, _ = run(monkeypatch, found={"AAPL": [item()]}, complete=False, market=[])
        assert counts["tickers_complete"] is False and counts["ticker_articles"] == 1 and trouble(counts)
        assert "ticker headlines stopped early" in summary(counts)

    def test_a_failed_half_keeps_every_stored_article(self, monkeypatch):
        seed("finviz", url="https://example.com/kept", headline="Kept AAPL")
        run(monkeypatch, found=RuntimeError("boom"), market=None)
        assert [r["headline"] for r in rows()] == ["Kept AAPL"]

    def test_a_quiet_clean_run_is_not_trouble(self, monkeypatch):
        counts, _ = run(monkeypatch, found={"AAPL": [item()]}, market=[])
        assert not trouble(counts) and summary(counts) == "Finviz News Fetcher: 1 new articles for 1 tickers, 0 new market articles."

    def test_a_story_already_stored_by_another_feed_is_marked_and_not_scored_again(self, monkeypatch):
        scored = []
        monkeypatch.setattr(finviz_news, "_score_new_articles", lambda: scored.append(1))
        seed("yahoo", url=YAHOO_URL)
        counts, _ = run(monkeypatch, found={"AAPL": [item()]})
        assert counts["ticker_articles"] == 0 and scored == []
        assert [(r["feed_source"], r["on_finviz"]) for r in rows()] == [("yahoo", 1)]

    def test_new_articles_are_scored(self, monkeypatch):
        scored = []
        monkeypatch.setattr(finviz_news, "_score_new_articles", lambda: scored.append(1))
        run(monkeypatch, found={"AAPL": [item()]})
        assert scored == [1]

    def test_a_row_another_feed_stored_since_is_merged_during_the_run(self, monkeypatch):
        _store("AAPL", "portfolio", None, [item()], CUTOFF)
        seed("yahoo", url="https://finance.yahoo.com/news/apple-surges-123.html", headline="Different")
        run(monkeypatch, found={}, market=[])
        assert [(r["feed_source"], r["on_finviz"]) for r in rows()] == [("yahoo", 1)]

    def test_the_run_expires_old_finviz_rows(self, monkeypatch):
        seed("finviz", url="https://example.com/old", headline="Old", published_at=CUTOFF - 60)
        run(monkeypatch, found={}, market=[])
        assert rows() == []

    def test_a_ticker_run_uses_each_tickers_own_company_name(self, monkeypatch):
        monkeypatch.setattr(finviz_news, "_get_company_name", lambda ticker: {"AAPL": "Apple Inc"}.get(ticker))
        run(monkeypatch, found={"AAPL": [item()]})
        assert rows(ticker="AAPL")[0]["company_name"] == "Apple Inc"


class TestUnavailable:
    def test_a_disabled_finviz_does_nothing(self, monkeypatch):
        monkeypatch.setattr(finviz, "load_config", lambda: {"DATA_SOURCES": {"finviz": {"enabled": False}}})
        counts, asked = run(monkeypatch, found={"AAPL": [item()]}, market=[item()])
        assert asked == [] and rows() == []
        assert counts["stopped"] == "Finviz is switched off in Settings → Data Sources"
        assert not trouble(counts) and summary(counts) == "Finviz News Fetcher did not run: Finviz is switched off in Settings → Data Sources."

    def test_a_cooling_gate_does_nothing(self, monkeypatch):
        finviz.GATE.trip("blocked", cooldown_seconds=5)
        counts, asked = run(monkeypatch, found={"AAPL": [item()]})
        assert asked == [] and rows() == [] and counts["stopped"] == "Finviz refused requests and is cooling down"
        assert finviz_news.unavailable() == counts["stopped"]

    def test_an_available_finviz_has_no_reason(self):
        assert finviz_news.unavailable() is None


class TestFullText:
    URLS = {"yahoo": "https://finance.yahoo.com/news/a-1.html", "paywall": "https://www.wsj.com/articles/a", "hosted": "https://finviz.com/news/1/a",
            "lookalike": "https://finance.yahoo.com.evil.example/news/a"}

    def stories(self):
        return [item(f"AAPL story {name}", url) for name, url in self.URLS.items()]

    def test_the_body_is_downloaded_only_for_finance_yahoo_com(self, monkeypatch):
        fetched = []
        monkeypatch.setattr(finviz_news, "_fetch_full_text", lambda url: fetched.append(url) or "BODY TEXT")
        run(monkeypatch, found={"AAPL": self.stories()})
        assert fetched == [self.URLS["yahoo"]]
        assert {r["headline"]: (r["full_text"], r["body_fetched"]) for r in rows()}["AAPL story yahoo"] == ("BODY TEXT", 1)
        assert [r["full_text"] for r in rows() if r["headline"] != "AAPL story yahoo"] == [None] * 3

    def test_an_empty_download_leaves_the_row_without_a_body(self, monkeypatch):
        run(monkeypatch, found={"AAPL": [item("AAPL story", self.URLS["yahoo"])]})
        assert rows()[0]["full_text"] is None

    def test_market_stories_get_the_same_rule(self, monkeypatch):
        fetched = []
        monkeypatch.setattr(finviz_news, "_fetch_full_text", lambda url: fetched.append(url) or "BODY")
        run(monkeypatch, market=[item("Markets", self.URLS["yahoo"]), item("Other", self.URLS["paywall"])])
        assert fetched == [self.URLS["yahoo"]]


class TestHelpers:
    def test_headline_key_is_the_lowercase_words(self):
        assert headline_key("  AAPL Surges, on Record Sales! ") == "aapl surges on record sales"
        assert headline_key(None) == "" and headline_key("") == ""

    def test_article_ids_differ_per_ticker_and_link(self):
        assert finviz_news.article_id("AAPL", "u") != finviz_news.article_id("MSFT", "u")
        assert finviz_news.article_id("AAPL", "u") == finviz_news.article_id("AAPL", "u")

    def test_fetch_articles_filters_by_feed_and_by_finviz_listing(self):
        seed("yahoo", url="https://example.com/1", headline="Plain yahoo")
        conn = get_connection()
        try:
            conn.execute("UPDATE news_articles SET on_finviz = 1 WHERE headline = 'Plain yahoo'")
            conn.commit()
        finally:
            conn.close()
        seed("yahoo", url="https://example.com/2", headline="Unlisted yahoo")
        seed("finviz", url="https://example.com/3", headline="Finviz own")
        assert {r["headline"] for r in fetch_articles(source="all", feed="finviz")[0]} == {"Finviz own"}
        assert {r["headline"] for r in fetch_articles(source="all", on_finviz=True)[0]} == {"Plain yahoo"}
        assert {r["headline"] for r in fetch_articles(source="all")[0]} == {"Plain yahoo", "Unlisted yahoo", "Finviz own"}

    def test_the_news_feed_route_accepts_the_finviz_feed_only_by_name(self, client):
        seed("finviz", url="https://example.com/3", headline="Finviz own")
        ok = client.get("/api/news-feed?feed=finviz")
        assert ok.status_code == 200 and [a["headline"] for a in ok.json()["articles"]] == ["Finviz own"]
        assert client.get("/api/news-feed?feed=finvizz").status_code == 422


class TestRunner:
    def test_a_clean_run_is_quiet_and_recorded(self):
        counts = {"stopped": None, "tickers": 2, "ticker_articles": 3, "tickers_complete": True, "market_articles": 1}
        with patch("news.finviz_news.run_fetch", return_value=counts), patch("scheduling.scheduler_jobs.log_sched_notification") as notify, \
             patch("scheduling.scheduler_jobs.record_job_run") as recorded:
            scheduler_jobs.run_finviz_news_job()
        notify.assert_not_called()
        recorded.assert_called_once_with("finviz_news_job")

    def test_a_run_that_did_not_start_is_quiet(self):
        counts = {"stopped": "Finviz is switched off in Settings → Data Sources", "tickers": 0, "ticker_articles": 0, "tickers_complete": True, "market_articles": None}
        with patch("news.finviz_news.run_fetch", return_value=counts), patch("scheduling.scheduler_jobs.log_sched_notification") as notify, \
             patch("scheduling.scheduler_jobs.record_job_run"):
            scheduler_jobs.run_finviz_news_job()
        notify.assert_not_called()

    @pytest.mark.parametrize("counts, text", [
        ({"stopped": None, "tickers": 2, "ticker_articles": 1, "tickers_complete": False, "market_articles": 0}, "ticker headlines stopped early"),
        ({"stopped": None, "tickers": 2, "ticker_articles": 1, "tickers_complete": True, "market_articles": None}, "market news failed"),
    ], ids=["tickers stopped early", "market failed"])
    def test_a_partly_failed_run_is_a_warning(self, counts, text):
        with patch("news.finviz_news.run_fetch", return_value=counts), patch("scheduling.scheduler_jobs.log_sched_notification") as notify, \
             patch("scheduling.scheduler_jobs.record_job_run") as recorded:
            scheduler_jobs.run_finviz_news_job()
        kind, message = notify.call_args.args
        assert kind == "Warning" and text in message and message.startswith("Finviz News Fetcher")
        recorded.assert_called_once_with("finviz_news_job")

    def test_a_crash_is_an_error_naming_the_fetcher(self, caplog):
        with patch("news.finviz_news.run_fetch", side_effect=RuntimeError("boom")), patch("scheduling.scheduler_jobs.log_sched_notification") as notify, \
             patch("scheduling.scheduler_jobs.record_job_run") as recorded:
            scheduler_jobs.run_finviz_news_job()
        notify.assert_called_once_with("Error", "Finviz News Fetcher failed: boom")
        recorded.assert_called_once_with("finviz_news_job")
        [record] = [r for r in caplog.records if "Finviz News Fetcher failed" in r.getMessage()]
        assert record.levelname == "ERROR" and record.exc_info[0] is RuntimeError

    def test_the_runner_marks_the_job_active_under_its_canonical_name_and_done(self):
        counts = {"stopped": None, "tickers": 0, "ticker_articles": 0, "tickers_complete": True, "market_articles": 0}
        with patch("news.finviz_news.run_fetch", return_value=counts), patch("scheduling.scheduler_jobs.record_job_run"), \
             patch("scheduling.scheduler_jobs._mark_job_started") as started, patch("scheduling.scheduler_jobs._mark_job_done") as done:
            scheduler_jobs.run_finviz_news_job()
        started.assert_called_once_with("Finviz News Fetcher")
        done.assert_called_once_with("Finviz News Fetcher")


class TestSchedule:
    @staticmethod
    def registered(config):
        try:
            with patch("scheduling.scheduler_engine.load_config", return_value=config):
                scheduler_engine.reload_scheduler()
                return scheduler_engine.scheduler.get_job("finviz_news_job")
        finally:
            scheduler_engine.reload_scheduler()

    def test_the_job_is_registered_at_minute_41_over_the_configured_hours(self):
        try:
            with patch("scheduling.scheduler_engine.load_config", return_value=ON):
                scheduler_engine.reload_scheduler()
                job = scheduler_engine.scheduler.get_job("finviz_news_job")
            fields = {f.name: str(f) for f in job.trigger.fields}
            assert (fields["day_of_week"], fields["hour"], fields["minute"]) == ("mon-fri", "7-22/1", "41")
        finally:
            scheduler_engine.reload_scheduler()

    @pytest.mark.parametrize("hours, expected", [(1, "7-22/1"), (2, "7-22/2"), (3, "7-22/3"), (4, "7-22/4"), (6, "7-22/6")])
    def test_every_interval_settings_offers_builds_a_valid_trigger(self, hours, expected):
        config = {**ON, "SCHEDULING": {"FINVIZ_NEWS": {**ON["SCHEDULING"]["FINVIZ_NEWS"], "INTERVAL_HOURS": hours}}}
        job = self.registered(config)
        assert {f.name: str(f) for f in job.trigger.fields}["hour"] == expected

    def test_it_is_not_registered_while_its_own_switch_is_off(self):
        config = {**ON, "SCHEDULING": {"FINVIZ_NEWS": {**ON["SCHEDULING"]["FINVIZ_NEWS"], "ENABLED": False}}}
        assert self.registered(config) is None

    def test_it_is_not_registered_while_finviz_is_off(self):
        assert self.registered({**ON, "DATA_SOURCES": {"finviz": {"enabled": False}}}) is None
        assert self.registered({"SCHEDULING": ON["SCHEDULING"]}) is None

    @pytest.mark.parametrize("config, expected", [
        (ON, True), ({"SCHEDULING": ON["SCHEDULING"]}, False), ({"DATA_SOURCES": ON["DATA_SOURCES"]}, False),
        ({**ON, "DATA_SOURCES": {"finviz": {"enabled": False}}}, False), ({}, False),
    ])
    def test_finviz_news_scheduled_needs_both_switches(self, config, expected):
        assert finviz_news_scheduled(config) is expected

    def test_the_manifest_names_the_job_once(self):
        assert JOB_GRAPH["finviz_news_job"]["label"] == "Finviz News Fetcher"
        assert display_name_for_config_key("FINVIZ_NEWS") == "Finviz News Fetcher"
        assert "news_articles" in JOB_GRAPH["finviz_news_job"]["produces"]


class TestSettings:
    BLOCK = {"ENABLED": True, "FREQUENCY": "*", "START_TIME": "06:30", "END_TIME": "23:00", "INTERVAL_HOURS": 3}

    def test_settings_save_round_trips_the_block(self, client, step_up_headers):
        import config as _config
        before = _config.load_config()["SCHEDULING"]["FINVIZ_NEWS"]
        try:
            resp = client.post("/api/settings", json={"SCHEDULING": {"FINVIZ_NEWS": self.BLOCK}}, headers=step_up_headers)
            assert resp.status_code == 200, resp.text
            assert _config.load_config()["SCHEDULING"]["FINVIZ_NEWS"] == self.BLOCK
        finally:
            client.post("/api/settings", json={"SCHEDULING": {"FINVIZ_NEWS": before}}, headers=step_up_headers)

    def test_the_default_block_is_off_and_hourly(self):
        import config as _config
        assert _config.DEFAULT_CONFIG["SCHEDULING"]["FINVIZ_NEWS"] == {"ENABLED": False, "FREQUENCY": "mon-fri", "START_TIME": "07:00", "END_TIME": "22:00", "INTERVAL_HOURS": 1}

    @pytest.mark.parametrize("field, value", [("INTERVAL_HOURS", 5), ("INTERVAL_HOURS", 0), ("INTERVAL_HOURS", 1.5), ("FREQUENCY", "sat"), ("START_TIME", "7am"), ("END_TIME", "25:61"), ("ENABLED", "maybe")])
    def test_settings_save_refuses_a_bad_value(self, client, step_up_headers, field, value):
        resp = client.post("/api/settings", json={"SCHEDULING": {"FINVIZ_NEWS": {**self.BLOCK, field: value}}}, headers=step_up_headers)
        assert resp.status_code == 422


class TestRunNowRoute:
    def test_it_queues_the_job_when_finviz_is_available(self, client):
        with patch.object(BackgroundTasks, "add_task") as add_task:
            resp = client.post("/api/finviz-news/run-now")
        assert resp.status_code == 200 and resp.json()["status"] == "success"
        assert add_task.call_args.args[1:] == ("finviz_news_job", scheduler_jobs.run_finviz_news_job)

    def test_it_refuses_while_finviz_is_off(self, client, monkeypatch):
        monkeypatch.setattr(finviz, "load_config", lambda: {"DATA_SOURCES": {"finviz": {"enabled": False}}})
        with patch.object(BackgroundTasks, "add_task") as add_task:
            resp = client.post("/api/finviz-news/run-now")
        assert resp.status_code == 409 and resp.json() == {"status": "disabled", "message": "Finviz is switched off in Settings → Data Sources."}
        add_task.assert_not_called()

    def test_it_refuses_while_finviz_is_cooling_down(self, client):
        finviz.GATE.trip("blocked", cooldown_seconds=5)
        with patch.object(BackgroundTasks, "add_task") as add_task:
            resp = client.post("/api/finviz-news/run-now")
        assert resp.status_code == 409 and resp.json()["status"] == "disabled" and "cooling down" in resp.json()["message"]
        add_task.assert_not_called()

    def test_it_refuses_while_the_job_runs(self, client):
        with patch("scheduling.scheduler_engine.is_job_running", side_effect=lambda job_id: job_id == "finviz_news_job"), \
             patch.object(BackgroundTasks, "add_task") as add_task:
            resp = client.post("/api/finviz-news/run-now")
        assert resp.status_code == 409 and resp.json()["status"] == "busy" and "Finviz News Fetcher is already running" in resp.json()["message"]
        add_task.assert_not_called()
