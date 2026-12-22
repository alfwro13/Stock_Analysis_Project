"""pipeline: one run end to end against fake Google and publisher answers.

Covers ticker selection (scopes, fair rotation, refetch floor, unfetchable tickers), the cooldown gate,
stopping at the first refusal, merging, market-wide articles, the publisher policy, stored rows and pruning.
"""
import logging
import socket
from datetime import datetime, time as dt_time, timedelta, timezone

import pytest
import requests

from db.database import get_connection
from news.gfetcher import article_text, boilerplate, client, pipeline, publishers, run_notices, store
from news.gfetcher.client import IPV4, IPV6, Route
from news.gfetcher.parse import Card
from news.gfetcher.pipeline import FetchSettings, run_fetch
from news.gfetcher.publishers import ALLOW, AUTO, BLOCK_BOTS, MANUAL

from .helpers import NOT_FOUND_PAGE, TABLES, FakeGoogle, article_html, card, http_error, news_body, quote_page

pytestmark = pytest.mark.restore_tables(*TABLES)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    conn = get_connection()
    try:
        for table in TABLES:
            if table == "news_articles":
                conn.execute("DELETE FROM news_articles WHERE feed_source = 'google'")
            else:
                conn.execute(f"DELETE FROM {table}")
        conn.commit()
    finally:
        conn.close()
    monkeypatch.setattr(pipeline, "get_mutual_fund_tickers", lambda tickers: set())
    monkeypatch.setattr(pipeline, "ignored_tickers_set", lambda: set())
    monkeypatch.setattr("news.news_feed_engine._get_company_name", lambda ticker: None)
    monkeypatch.setattr(store, "yahoo_exchange", lambda ticker: "LSE" if ticker.endswith(".L") else "NMS")


def _lists(monkeypatch, ticker_map, indexes=()):
    monkeypatch.setattr("news.news_feed_engine._build_ticker_source_map", lambda: dict(ticker_map))
    monkeypatch.setattr("markets.market_pulse.get_index_tickers", lambda: {t: t for t in indexes})


def _publishers(monkeypatch, answer=None):
    calls = []

    def fake(url, headers, **kwargs):
        calls.append(url)
        if isinstance(answer, BaseException):
            raise answer
        return answer if answer is not None else article_html()
    monkeypatch.setattr(article_text, "fetch_body", fake)
    return calls


def _rows():
    conn = get_connection()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT ticker, source_list, headline, summary, full_text, body_fetched, url, publisher, published_at, "
            "feed_source, published_precision FROM news_articles WHERE feed_source = 'google' ORDER BY ticker, url"
        )]
    finally:
        conn.close()


def _run(**kwargs):
    return run_fetch(FetchSettings(**kwargs), sleep=lambda s: None)


def test_a_run_stores_one_row_per_ticker_and_article(monkeypatch):
    _lists(monkeypatch, {"AAPL": "portfolio", "MSFT": "watchlist"}, indexes=["^FTSE", "GBPUSD=X"])
    shared = card("https://fool.com/shared", "Big tech rallies")
    fake = FakeGoogle({
        "AAPL:NASDAQ": quote_page(cards=[card("https://fool.com/aapl", "Apple beats", "Zacks"), shared]),
        "MSFT:NASDAQ": quote_page(cards=[shared]),
        "UKX:INDEXFTSE": quote_page(title="FTSE 100 - Google Finance", cards=[card("https://cnbc.com/ftse", "FTSE falls", "CNBC")]),
    })
    monkeypatch.setattr(client, "fetch_body", fake)
    calls = _publishers(monkeypatch)
    result = _run()
    assert result.status == "ok" and result.tickers_fetched == 3 and result.articles_new == 4
    assert len(fake.news_calls) == 1 and sorted(fake.news_calls[0]) == [("AAPL", "NASDAQ"), ("MSFT", "NASDAQ"), ("UKX", "INDEXFTSE")]
    assert sorted(calls) == ["https://cnbc.com/ftse", "https://fool.com/aapl", "https://fool.com/shared"]
    rows = _rows()
    assert [(r["ticker"], r["source_list"], r["url"]) for r in rows] == [
        ("AAPL", "portfolio", "https://fool.com/aapl"), ("AAPL", "portfolio", "https://fool.com/shared"),
        ("MSFT", "watchlist", "https://fool.com/shared"), ("^FTSE", "index", "https://cnbc.com/ftse"),
    ]
    first = rows[0]
    assert first["body_fetched"] == 1 and first["summary"] == first["full_text"][:pipeline.SUMMARY_CHARS]
    assert (first["publisher"], first["published_precision"]) == ("Zacks", None)
    assert store.get_state("ipv4").last_success_at is not None


def test_a_second_run_downloads_nothing_already_stored(monkeypatch):
    _lists(monkeypatch, {"AAPL": "portfolio"})
    monkeypatch.setattr(client, "fetch_body", FakeGoogle({"AAPL:NASDAQ": quote_page(cards=[card("https://fool.com/a", "A")])}))
    calls = _publishers(monkeypatch)
    _run()
    assert _run(min_refetch_minutes=0).articles_new == 0
    assert calls == ["https://fool.com/a"]


def test_paywalled_articles_are_dropped_and_bot_blocked_ones_kept_without_a_body(monkeypatch):
    _lists(monkeypatch, {"AAPL": "portfolio"})
    monkeypatch.setattr(client, "fetch_body", FakeGoogle({"AAPL:NASDAQ": quote_page(cards=[
        card("https://www.barrons.com/a", "Paywalled"), card("https://www.benzinga.com/b", "Bot blocked"),
        card("https://new.example/c", "Login wall"),
    ])}))
    calls = _publishers(monkeypatch, http_error(401))
    result = _run()
    assert [r["headline"] for r in _rows()] == ["Bot blocked"]
    assert _rows()[0]["full_text"] is None and _rows()[0]["body_fetched"] == 0 and _rows()[0]["summary"] is None
    assert calls == ["https://new.example/c"]
    assert result.text_statuses == {"dropped_paywall": 1, "skipped": 1, "paywall": 1}


def test_articles_seen_only_in_fallback_lists_go_to_market(monkeypatch):
    etfs = {f"ETF{i}.L": "portfolio" for i in range(3)}
    _lists(monkeypatch, etfs)
    generic = [card(f"https://cnbc.com/g{i}", f"Markets {i}") for i in range(6)]
    monkeypatch.setattr(client, "fetch_body", FakeGoogle({f"ETF{i}:LON": quote_page(cards=generic) for i in range(3)}))
    _publishers(monkeypatch)
    _run()
    rows = _rows()
    assert {r["ticker"] for r in rows} == {pipeline.MARKET_TICKER} and len(rows) == 6
    assert {r["source_list"] for r in rows} == {"market"}


def test_a_refusal_while_resolving_stops_the_run_before_any_news_call(monkeypatch):
    _lists(monkeypatch, {"AAPL": "portfolio"}, indexes=["^FTSE", "^GDAXI"])
    fake = FakeGoogle({"AAPL:NASDAQ": quote_page(cards=[card("https://fool.com/a", "A")]), "INDEX": http_error(429)})
    monkeypatch.setattr(client, "fetch_body", fake)
    _publishers(monkeypatch)
    result = _run()
    assert result.status == "refused" and result.refused_reason == "ipv4: HTTP 429"
    assert len(fake.urls) == 1 and fake.news_calls == [] and _rows() == []
    assert [r["route"] for r in result.refused_routes] == ["ipv4"]


def _batch_of_three(monkeypatch, **fake_kwargs):
    _lists(monkeypatch, {"AAPL": "portfolio", "KO": "portfolio", "MSFT": "portfolio"})
    pages = {f"{t}:NASDAQ": quote_page(cards=[card(f"https://fool.com/{t}", f"{t} news")]) for t in ("AAPL", "KO", "MSFT")}
    fake = FakeGoogle(pages, **fake_kwargs)
    monkeypatch.setattr(client, "fetch_body", fake)
    _publishers(monkeypatch)
    return fake


def test_tickers_are_asked_for_in_batches_after_every_symbol_is_resolved(monkeypatch):
    fake = _batch_of_three(monkeypatch)
    result = _run(tickers_per_call=2)
    assert result.status == "ok" and result.tickers_fetched == 3 and result.articles_new == 3
    assert len(fake.news_calls) == 2 and [len(c) for c in fake.news_calls] == [2, 1]
    assert sorted(c for call in fake.news_calls for c in call) == [("AAPL", "NASDAQ"), ("KO", "NASDAQ"), ("MSFT", "NASDAQ")]
    assert ["batchexecute" in u for u in fake.urls] == [True, True]
    assert result.google_requests == 2


def test_a_stored_symbol_needs_no_page_request(monkeypatch):
    _lists(monkeypatch, {"AAPL": "portfolio"})
    store.save_symbol("AAPL", "AAPL", "NASDAQ", "listing", datetime.now(timezone.utc), "Apple", "found")
    fake = FakeGoogle({"AAPL:NASDAQ": quote_page(cards=[card("https://fool.com/a", "A")])})
    monkeypatch.setattr(client, "fetch_body", fake)
    _publishers(monkeypatch)
    assert _run().articles_new == 1
    assert len(fake.urls) == 1 and "batchexecute" in fake.urls[0]


def test_a_refusal_of_a_later_batch_stops_the_run_and_keeps_the_earlier_one(monkeypatch):
    first = news_body({"1": [card("https://fool.com/one", "One")], "2": [card("https://fool.com/two", "Two")]})
    fake = _batch_of_three(monkeypatch, news_script=[first, http_error(429)])
    result = _run(tickers_per_call=2)
    assert result.status == "refused" and result.refused_reason == "ipv4: HTTP 429"
    assert len(fake.news_calls) == 2 and result.tickers_fetched == 2
    assert [r["headline"] for r in _rows()] == ["One", "Two"]


def test_a_failed_batch_is_skipped_and_the_next_one_still_runs(monkeypatch):
    fake = _batch_of_three(monkeypatch, news_script=[http_error(500)])
    result = _run(tickers_per_call=2)
    assert result.status == "ok" and len(fake.news_calls) == 2 and result.tickers_fetched == 1
    assert [r["headline"] for r in _rows()] == ["MSFT news"]


def _streaks():
    conn = get_connection()
    try:
        return {r["ticker"]: r["empty_streak"] for r in conn.execute("SELECT ticker, empty_streak FROM gfetcher_ticker_state")}
    finally:
        conn.close()


def test_only_tickers_google_answered_count_and_may_be_empty_suspects(monkeypatch):
    _lists(monkeypatch, {"AAPL": "portfolio", "KO": "portfolio", "MSFT": "portfolio"})
    pages = {f"{t}:NASDAQ": quote_page() for t in ("AAPL", "KO", "MSFT")}
    # Never-fetched tickers come first, so once AAPL has a stored fetch it moves from position 1 to position 3.
    bad = [card("http://a.test/1", "Plain")]
    first, later = news_body({"1": bad, "3": None}), news_body({"3": bad})
    monkeypatch.setattr(client, "fetch_body", FakeGoogle(pages, news_script=[first, later, later, later]))
    results = [_run(min_refetch_minutes=0) for _ in range(4)]
    assert [r.layout_suspects for r in results] == [[], [], ["AAPL"], []]
    assert all(r.tickers_fetched == 1 for r in results)
    assert set(_streaks()) == {"AAPL"} and _streaks()["AAPL"] == 4


def test_a_run_during_a_cooldown_sends_nothing(monkeypatch):
    _lists(monkeypatch, {"AAPL": "portfolio"})
    store.set_cooldown("ipv4", datetime.now(timezone.utc) + timedelta(hours=1), "HTTP 429", 1)
    result = _run()
    assert result.status == "cooling_down" and result.refused_reason == "ipv4: HTTP 429"


def test_scopes_filter_the_lists(monkeypatch):
    _lists(monkeypatch, {"AAPL": "portfolio", "KO": "both", "MSFT": "watchlist"}, indexes=["^FTSE"])
    now = datetime.now(timezone.utc)
    pick = lambda scopes: sorted(t for t, _ in pipeline.select_tickers(FetchSettings(scopes=scopes), now))
    assert pick(("portfolio",)) == ["AAPL", "KO"]
    assert pick(("watchlist",)) == ["KO", "MSFT"]
    assert pick(("indexes",)) == ["^FTSE"]


def test_unfetchable_tickers_are_never_selected(monkeypatch):
    _lists(monkeypatch, {"AAPL": "portfolio", "0P0000X.L": "portfolio", "IGN": "portfolio", "TBILL-1": "portfolio"},
           indexes=["^FTAS", "UK10YG"])
    monkeypatch.setattr(pipeline, "get_mutual_fund_tickers", lambda tickers: {"0P0000X.L"})
    monkeypatch.setattr(pipeline, "ignored_tickers_set", lambda: {"IGN"})
    monkeypatch.setattr(pipeline, "is_synthetic_ticker", lambda t: t.startswith("TBILL-"))
    assert [t for t, _ in pipeline.select_tickers(FetchSettings(), datetime.now(timezone.utc))] == ["AAPL"]


def test_rotation_is_fair_and_respects_the_refetch_floor(monkeypatch):
    _lists(monkeypatch, {"AAPL": "portfolio", "KO": "portfolio", "MSFT": "watchlist"}, indexes=["^FTSE"])
    now = datetime.now(timezone.utc)
    store.save_ticker_fetch("AAPL", "portfolio", now - timedelta(hours=3), 5)
    store.save_ticker_fetch("KO", "portfolio", now - timedelta(minutes=10), 5)
    store.save_ticker_fetch("MSFT", "watchlist", now - timedelta(hours=5), 5)
    picked = [t for t, _ in pipeline.select_tickers(FetchSettings(max_tickers_per_run=3, min_refetch_minutes=60), now)]
    assert picked == ["^FTSE", "MSFT", "AAPL"]


def test_tickers_without_a_google_symbol_take_no_place_in_the_run(monkeypatch):
    _lists(monkeypatch, {"AIR.PA": "portfolio", "VNA.DE": "portfolio", "AAPL": "portfolio", "MSFT": "portfolio"})
    monkeypatch.setattr(store, "yahoo_exchange", lambda t: {"AIR.PA": "PAR", "VNA.DE": "GER", "AAPL": "NMS", "MSFT": "NMS"}[t])
    for ticker in ("AAPL", "MSFT"):
        store.save_ticker_fetch(ticker, "portfolio", datetime.now(timezone.utc) - timedelta(hours=3), 5)
    fake = FakeGoogle({"AAPL:NASDAQ": quote_page(), "MSFT:NASDAQ": quote_page()})
    monkeypatch.setattr(client, "fetch_body", fake)
    _publishers(monkeypatch)
    result = _run(max_tickers_per_run=1)
    assert result.tickers_fetched == 1
    assert [store.get_symbol(t).last_probe_status for t in ("AIR.PA", "VNA.DE")] == ["skipped", "skipped"]


def test_old_articles_are_not_stored_and_expired_google_rows_are_pruned(monkeypatch):
    _lists(monkeypatch, {"AAPL": "portfolio"})
    monkeypatch.setattr(client, "fetch_body", FakeGoogle({"AAPL:NASDAQ": quote_page(cards=[
        card("https://fool.com/new", "New", hours=1), card("https://fool.com/old", "Old", hours=24 * 14),
    ])}))
    _publishers(monkeypatch)
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO news_articles (article_id, ticker, source_list, headline, published_at, fetched_at, feed_source) "
            "VALUES ('zzgf-expired', 'AAPL', 'portfolio', 'Expired', 1, 1, 'google'), "
            "('zzgf-yahoo', 'AAPL', 'portfolio', 'Yahoo row', 1, 1, 'yahoo')"
        )
        conn.commit()
        result = _run()
        assert [r["headline"] for r in _rows()] == ["New"]
        assert result.articles_pruned == 1
        assert conn.execute("SELECT COUNT(*) FROM news_articles WHERE article_id = 'zzgf-yahoo'").fetchone()[0] == 1
    finally:
        conn.execute("DELETE FROM news_articles WHERE article_id = 'zzgf-yahoo'")
        conn.commit()
        conn.close()


def test_the_page_date_is_used_only_when_google_gave_no_time(monkeypatch):
    _lists(monkeypatch, {"AAPL": "portfolio"})
    day = (datetime.now(timezone.utc) - timedelta(days=2)).date()
    cards = [card("https://fool.com/untimed", "Untimed", hours=None), card("https://fool.com/timed", "Timed", hours=3)]
    monkeypatch.setattr(client, "fetch_body", FakeGoogle({"AAPL:NASDAQ": quote_page(cards=cards)}))
    _publishers(monkeypatch, article_html(date=f"{day.isoformat()}T08:00:00Z"))
    _run()
    timed, untimed = _rows()
    assert (untimed["headline"], untimed["published_precision"]) == ("Untimed", "day")
    assert datetime.fromtimestamp(untimed["published_at"], tz=timezone.utc).date() == day
    assert (timed["headline"], timed["published_precision"]) == ("Timed", None)
    assert abs(timed["published_at"] - (datetime.now(timezone.utc) - timedelta(hours=3)).timestamp()) < 120


def test_published_prefers_google_s_exact_time_then_the_page_day_then_nothing():
    now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    exact = datetime(2026, 12, 16, 7, 41, 55, tzinfo=timezone.utc)
    day = exact.date() - timedelta(days=1)
    stamped = datetime.combine(day, dt_time(12, 0), tzinfo=timezone.utc)
    timed, untimed = Card("A", "https://a.test/1", "Zacks", exact), Card("B", "https://a.test/2", "Zacks", None)
    assert pipeline._published(timed, day, now) == (exact, None)
    assert pipeline._published(untimed, day, now) == (stamped, "day")
    assert pipeline._published(untimed, now.date() + timedelta(days=1), now) == (None, None)
    assert pipeline._published(untimed, None, now) == (None, None)


def test_an_answer_with_no_news_items_is_never_a_layout_suspect(monkeypatch):
    _lists(monkeypatch, {"AAPL": "portfolio"})
    monkeypatch.setattr(client, "fetch_body", FakeGoogle({"AAPL:NASDAQ": quote_page()}))
    results = [_run(min_refetch_minutes=0) for _ in range(4)]
    assert [r.layout_suspects for r in results] == [[], [], [], []]
    assert _streaks() == {"AAPL": 0}


def test_news_items_that_cannot_be_read_three_runs_running_are_a_layout_suspect(monkeypatch):
    _lists(monkeypatch, {"AAPL": "portfolio"})
    unreadable = news_body({"1": [card("http://a.test/1", "Plain")]})
    monkeypatch.setattr(client, "fetch_body", FakeGoogle({"AAPL:NASDAQ": quote_page()}, news_script=[unreadable] * 4))
    results = [_run(min_refetch_minutes=0) for _ in range(4)]
    assert [r.layout_suspects for r in results] == [[], [], ["AAPL"], []]
    assert _streaks() == {"AAPL": 4}


def test_a_quiet_answer_or_a_readable_one_resets_the_streak(monkeypatch):
    _lists(monkeypatch, {"AAPL": "portfolio"})
    unreadable = news_body({"1": [card("http://a.test/1", "Plain")]})
    quiet, good = news_body({"1": []}), news_body({"1": [card("https://a.test/2", "Ok")]})
    monkeypatch.setattr(client, "fetch_body", FakeGoogle({"AAPL:NASDAQ": quote_page()}, news_script=[unreadable, unreadable, quiet, unreadable, good]))
    streaks = []
    for _ in range(5):
        _run(min_refetch_minutes=0)
        streaks.append(_streaks()["AAPL"])
    assert streaks == [1, 2, 0, 1, 0]


def test_scoring_runs_only_when_articles_were_added(monkeypatch):
    _lists(monkeypatch, {"AAPL": "portfolio"})
    monkeypatch.setattr(client, "fetch_body", FakeGoogle({"AAPL:NASDAQ": quote_page(cards=[card("https://fool.com/a", "A")])}))
    _publishers(monkeypatch)
    scored = []
    monkeypatch.setattr(store, "score_unscored_articles", lambda: scored.append(1))
    _run()
    _run(min_refetch_minutes=0)
    assert scored == [1]


def test_a_dual_stack_run_carries_on_over_ipv6_after_ipv4_is_refused(monkeypatch):
    monkeypatch.setattr(client, "configured_routes", lambda: [Route(IPV4, socket.AF_INET), Route(IPV6, socket.AF_INET6, "2001:db8::10")])
    _lists(monkeypatch, {"AAPL": "portfolio", "KO": "portfolio", "MSFT": "portfolio"})
    page = quote_page(cards=[card("https://fool.com/x", "X")])
    fake = FakeGoogle({"": {socket.AF_INET: http_error(429), socket.AF_INET6: page}})
    monkeypatch.setattr(client, "fetch_body", fake)
    _publishers(monkeypatch)
    result = _run(tickers_per_call=1)
    assert result.status == "ok" and [r["route"] for r in result.refused_routes] == ["ipv4"]
    assert [k["family"] for k in fake.calls] == [socket.AF_INET, socket.AF_INET6, socket.AF_INET6]
    assert result.tickers_fetched == 2
    assert store.get_state(IPV4).cooldown_until is not None
    assert store.get_state(IPV6).last_success_at is not None


def test_the_probe_checks_index_pages_and_derives_unmapped_listings(monkeypatch):
    _lists(monkeypatch, {"AAPL": "portfolio", "KO": "portfolio", "BRK-B": "watchlist"}, indexes=["^FTSE", "^IBEX"])
    now = datetime.now(timezone.utc)
    store.save_symbol("KO", "KO", "NYSE", "listing", now, "Coca-Cola", "found")
    store.save_symbol("^IBEX", None, None, "index", now, None, "not_found")
    fake = FakeGoogle({"UKX:INDEXFTSE": quote_page(title="FTSE 100 - Google Finance"), "INDEXBME": NOT_FOUND_PAGE})
    monkeypatch.setattr(client, "fetch_body", fake)
    summary = pipeline.probe_symbols(FetchSettings(), sleep=lambda s: None)
    assert summary["status"] == "ok" and summary["checked"] == 4
    assert summary["found"] == ["AAPL -> AAPL:NASDAQ", "^FTSE -> UKX:INDEXFTSE"] and summary["not_found"] == ["^IBEX"]
    assert summary["skipped"] == ["BRK-B"] and len(fake.urls) == 2
    assert _rows() == []


def test_the_probe_stops_at_a_refusal(monkeypatch):
    _lists(monkeypatch, {}, indexes=["^FTSE", "^GDAXI"])
    monkeypatch.setattr(client, "fetch_body", FakeGoogle({"": http_error(429)}))
    summary = pipeline.probe_symbols(FetchSettings(), sleep=lambda s: None)
    assert summary["status"] == "refused" and summary["reason"] == "ipv4: HTTP 429" and summary["checked"] == 0


NOTICE = [f"Standing publisher notice number {i}, repeated at the top of every page we serve to our readers." for i in range(3)]
BODY = [f"Shares of company {i} rose after it reported results well ahead of what analysts had expected." for i in range(6)]
ZACKS_BANNER = [
    "We use cookies to understand how you use our site and to improve your experience.",
    "This includes personalizing content and advertising.",
    "If you wish to go to ZacksTrade, click OK. If you do not, click Cancel.",
]
CNBC_WALL = ["Skip Navigation", "Markets and pre-market data from around the world", "Business, investing and technology"]


def _page(lines):
    paragraphs = "".join(f"<p>{line}</p>" for line in lines)
    return f'<html lang="en"><head><title>T</title></head><body><article>{paragraphs}</article></body></html>'


def _stories(monkeypatch, pages):
    """One AAPL quote page listing `pages` (url -> HTML or exception), newest first, headlines named after the path."""
    _lists(monkeypatch, {"AAPL": "portfolio"})
    cards = [card(url, f"Story {url.rsplit('/', 1)[1]}", hours=i + 1) for i, url in enumerate(pages)]
    monkeypatch.setattr(client, "fetch_body", FakeGoogle({"AAPL:NASDAQ": quote_page(cards=cards)}))

    def fetch(url, headers, **kwargs):
        if isinstance(pages[url], BaseException):
            raise pages[url]
        return pages[url]
    monkeypatch.setattr(article_text, "fetch_body", fetch)


def _allow_zacks():
    publishers.set_rule("zacks.com", ALLOW, client._now())


def test_a_banner_is_removed_before_the_text_and_summary_are_stored(monkeypatch):
    _allow_zacks()
    _stories(monkeypatch, {"https://zacks.com/a": _page(ZACKS_BANNER + BODY)})
    result = _run()
    row = _rows()[0]
    assert row["full_text"].startswith(BODY[0]) and "cookies" not in row["full_text"]
    assert row["summary"] == row["full_text"][:pipeline.SUMMARY_CHARS] and row["body_fetched"] == 1
    assert result.text_statuses == {"full": 1}


def test_the_full_or_short_status_is_judged_on_the_cleaned_text(monkeypatch):
    _allow_zacks()
    long_banner = ZACKS_BANNER[:2] + [f"Cookie category {i}: partners may use this data for measurement." for i in range(8)]
    page = _page(long_banner + ZACKS_BANNER[2:] + BODY[:1])
    _stories(monkeypatch, {"https://zacks.com/a": page})
    assert article_text.fetch_article("https://zacks.com/a").status == "full"
    result = _run()
    assert result.text_statuses == {"short": 1} and _rows()[0]["full_text"] == BODY[0]
    publisher = store.load_publishers()["zacks.com"]
    assert (publisher["short_count"], publisher["full_count"]) == (1, 0)


def test_walls_are_stored_headline_only_and_teach_the_publisher(monkeypatch):
    wall = ["Verifying your device, please wait"] + BODY[:2]
    _stories(monkeypatch, {"https://thetimes.com/a": _page(wall), "https://thetimes.com/b": _page(wall)})
    result = _run()
    rows = _rows()
    assert [r["headline"] for r in rows] == ["Story a", "Story b"]
    assert all((r["full_text"], r["summary"], r["body_fetched"]) == (None, None, 0) for r in rows)
    assert result.text_statuses == {"blocked": 2}
    publisher = store.load_publishers()["thetimes.com"]
    assert (publisher["blocked_count"], publisher["policy"], publisher["source"]) == (2, BLOCK_BOTS, AUTO)


def test_a_bot_protection_page_is_stored_headline_only_as_blocked(monkeypatch):
    block = "Request unsuccessful. Incapsula incident ID: 577000450309695573-123"
    _stories(monkeypatch, {"https://fool.com/a": _page([block])})
    result = _run()
    row = _rows()[0]
    assert (row["headline"], row["full_text"], row["summary"], row["body_fetched"]) == ("Story a", None, None, 0)
    assert result.text_statuses == {"blocked": 1}


def test_one_wall_does_not_block_a_new_publisher(monkeypatch):
    _stories(monkeypatch, {"https://thetimes.com/a": _page(["Verifying your device, please wait"] + BODY[:2])})
    _run()
    assert store.load_publishers()["thetimes.com"]["policy"] == ALLOW


def test_walls_never_change_a_manual_publisher_rule(monkeypatch):
    _stories(monkeypatch, {"https://cnbc.com/a": _page(CNBC_WALL), "https://cnbc.com/b": _page(CNBC_WALL)})
    assert _run().text_statuses == {"blocked": 2}
    publisher = store.load_publishers()["cnbc.com"]
    assert (publisher["blocked_count"], publisher["policy"], publisher["source"]) == (2, ALLOW, MANUAL)


def test_a_block_shared_across_headlines_is_removed_from_the_third_article(monkeypatch):
    pages = {f"https://new.example/{n}": _page(NOTICE + [f"Report {n}. " + line for line in BODY]) for n in "abc"}
    _stories(monkeypatch, pages)
    _run()
    first, second, third = (r["full_text"] for r in _rows())
    assert first.startswith(NOTICE[0]) and second.startswith(NOTICE[0])
    assert third.startswith("Report c. " + BODY[0]) and "Standing publisher notice" not in third
    assert _rows()[2]["summary"] == third[:pipeline.SUMMARY_CHARS]


@pytest.mark.parametrize("error", [RuntimeError("boom"), LookupError("unknown encoding")])
def test_one_failing_article_does_not_cost_the_others(monkeypatch, caplog, error):
    _stories(monkeypatch, {
        "https://one.example/a": _page(BODY),
        "https://www.two.example/secret-path/b": error,
        "https://three.example/c": _page(BODY),
    })
    with caplog.at_level(logging.ERROR, logger=pipeline.logger.name):
        result = _run()
    assert result.status == "ok" and result.articles_new == 3
    assert result.text_statuses == {"full": 2, "error": 1}
    stored = {r["headline"]: r for r in _rows()}
    assert stored["Story a"]["body_fetched"] == 1 and stored["Story c"]["body_fetched"] == 1
    assert (stored["Story b"]["full_text"], stored["Story b"]["summary"], stored["Story b"]["body_fetched"]) == (None, None, 0)
    assert store.load_publishers()["two.example"]["error_count"] == 1
    [record] = [r for r in caplog.records if r.name == pipeline.logger.name]
    assert record.exc_info[1] is error
    assert "two.example" in record.getMessage() and "secret-path" not in record.getMessage()


def test_a_failure_while_cleaning_is_isolated_too(monkeypatch):
    _stories(monkeypatch, {"https://one.example/a": _page(BODY), "https://two.example/b": _page(BODY)})
    real = boilerplate.clean

    def clean(url, *args):
        if "two.example" in url:
            raise ValueError("bad")
        return real(url, *args)
    monkeypatch.setattr(boilerplate, "clean", clean)
    assert _run().text_statuses == {"full": 1, "error": 1}
    assert [r["body_fetched"] for r in _rows()] == [1, 0]


def test_a_run_prunes_old_and_surplus_leads_even_while_cooling_down(monkeypatch):
    _lists(monkeypatch, {"AAPL": "portfolio"})
    now = datetime.now(timezone.utc)
    store.set_cooldown("ipv4", now + timedelta(hours=1), "HTTP 429", 1)
    store.save_lead("https://old.example/a", "old.example", "A", "lead", now - pipeline.LEAD_RETENTION - timedelta(hours=1))
    for i in range(pipeline.LEADS_PER_PUBLISHER + 2):
        store.save_lead(f"https://busy.example/{i:02d}", "busy.example", f"H{i}", "lead", now - timedelta(minutes=i))
    assert _run().status == "cooling_down"
    assert store.peer_leads("old.example", "") == []
    kept = {headline for headline, _ in store.peer_leads("busy.example", "")}
    assert kept == {f"H{i}" for i in range(pipeline.LEADS_PER_PUBLISHER)}


def _site(name):
    return f"https://{name}.example/{name}"


def _crashing(names="abc"):
    return {_site(n): RuntimeError("boom") for n in names}


def _crashes():
    conn = get_connection()
    try:
        return {r["url"]: r["crashes"] for r in conn.execute("SELECT url, crashes FROM gfetcher_crashes")}
    finally:
        conn.close()


def _crash_counts(result):
    return result.crashed_downloads, result.articles_held, result.articles_new


def test_downloads_that_all_crash_are_retried_three_times_then_stored_headline_only(monkeypatch):
    pages = _crashing()
    _stories(monkeypatch, pages)
    for attempt in range(1, pipeline.CRASH_RETRIES + 1):
        result = _run(min_refetch_minutes=0)
        assert result.status == "ok" and result.text_statuses == {"error": 3}
        assert _crash_counts(result) == (3, 3, 0)
        assert _rows() == [] and _crashes() == dict.fromkeys(pages, attempt)
        assert [kind for kind, _ in run_notices(result)] == ["Error"]

    last = _run(min_refetch_minutes=0)
    assert _crash_counts(last) == (3, 0, 3) and _crashes() == {}
    assert [(r["headline"], r["full_text"], r["summary"], r["body_fetched"]) for r in _rows()] == [
        (f"Story {n}", None, None, 0) for n in "abc"
    ]
    [(kind, text)] = run_notices(last)
    assert kind == "Error" and "0 are left for a later run" in text

    after = _run(min_refetch_minutes=0)
    assert after.text_statuses == {} and _crash_counts(after) == (0, 0, 0) and run_notices(after) == []


def test_a_held_article_is_stored_with_its_text_once_the_fault_is_gone(monkeypatch):
    _stories(monkeypatch, _crashing())
    assert _crash_counts(_run()) == (3, 3, 0)
    _stories(monkeypatch, {_site(n): _page([f"Report {n}. " + line for line in BODY]) for n in "abc"})
    result = _run(min_refetch_minutes=0)
    assert _crash_counts(result) == (0, 0, 3) and run_notices(result) == []
    assert [r["body_fetched"] for r in _rows()] == [1, 1, 1] and _rows()[0]["full_text"].startswith("Report a.")
    assert _crashes() == {}


def test_fewer_crashes_than_the_alarm_are_stored_headline_only_without_a_notice(monkeypatch):
    _stories(monkeypatch, _crashing("ab"))
    result = _run()
    assert _crash_counts(result) == (0, 0, 2) and _crashes() == {} and run_notices(result) == []
    assert [r["body_fetched"] for r in _rows()] == [0, 0]


def test_a_held_article_is_held_again_below_the_alarm_and_stored_on_its_fourth_crash(monkeypatch):
    _stories(monkeypatch, _crashing())
    _run()
    _stories(monkeypatch, _crashing("a"))
    for attempt in range(2, pipeline.CRASH_RETRIES + 1):
        result = _run(min_refetch_minutes=0)
        assert result.text_statuses == {"error": 1}
        assert _crash_counts(result) == (0, 0, 0) and run_notices(result) == [] and _rows() == []
        assert _crashes() == {_site("a"): attempt, _site("b"): 1, _site("c"): 1}
    last = _run(min_refetch_minutes=0)
    assert _crash_counts(last) == (0, 0, 1) and run_notices(last) == []
    assert [(r["headline"], r["body_fetched"]) for r in _rows()] == [("Story a", 0)]
    assert _crashes() == {_site("b"): 1, _site("c"): 1}


def test_a_first_crash_below_the_alarm_is_stored_while_a_held_article_waits(monkeypatch):
    _stories(monkeypatch, _crashing())
    _run()
    _stories(monkeypatch, {**_crashing("ad"), _site("c"): http_error(404)})
    result = _run(min_refetch_minutes=0)
    assert _crash_counts(result) == (0, 0, 2) and run_notices(result) == []
    assert [r["headline"] for r in _rows()] == ["Story c", "Story d"]
    assert _crashes() == {_site("a"): 2, _site("b"): 1}


def test_a_run_with_text_stores_a_held_article_and_clears_its_counter(monkeypatch):
    _stories(monkeypatch, _crashing())
    _run()
    _stories(monkeypatch, {**_crashing("a"), _site("d"): _page(BODY)})
    result = _run(min_refetch_minutes=0)
    assert _crash_counts(result) == (0, 0, 2) and run_notices(result) == []
    assert [(r["headline"], r["body_fetched"]) for r in _rows()] == [("Story a", 0), ("Story d", 1)]
    assert _crashes() == {_site("b"): 1, _site("c"): 1}


def test_a_held_url_that_would_store_no_row_is_not_counted_as_left_for_later(monkeypatch):
    _lists(monkeypatch, {"AAPL": "portfolio"})
    cards = [card(_site("a"), "A"), card(_site("b"), "B"), card(_site("c"), "C", hours=None)]
    monkeypatch.setattr(client, "fetch_body", FakeGoogle({"AAPL:NASDAQ": quote_page(cards=cards)}))
    _publishers(monkeypatch, RuntimeError("boom"))
    result = _run()
    assert _crash_counts(result) == (3, 2, 0) and set(_crashes()) == set(_crashing())


@pytest.mark.parametrize("body,status", [(BODY, "full"), (BODY[:1], "short")])
def test_one_download_with_text_stops_crashed_articles_being_held(monkeypatch, body, status):
    _stories(monkeypatch, {**_crashing(), _site("d"): _page(body)})
    result = _run()
    assert result.text_statuses == {"error": 3, status: 1}
    assert _crash_counts(result) == (0, 0, 4) and _crashes() == {} and run_notices(result) == []
    assert [r["body_fetched"] for r in _rows()] == [0, 0, 0, 1]


def test_a_download_without_text_does_not_stop_the_holding(monkeypatch):
    _stories(monkeypatch, {**_crashing(), _site("d"): http_error(404)})
    result = _run()
    assert _crash_counts(result) == (3, 3, 1)
    assert [r["headline"] for r in _rows()] == ["Story d"] and set(_crashes()) == set(_crashing())


@pytest.mark.parametrize("error", [
    http_error(404), http_error(500), http_error(403), requests.ConnectionError(), requests.Timeout(),
])
def test_ordinary_download_errors_never_count_as_crashes(monkeypatch, error):
    _stories(monkeypatch, {_site(n): error for n in "abc"})
    result = _run()
    assert _crash_counts(result) == (0, 0, 3) and _crashes() == {} and run_notices(result) == []


def test_crashes_while_cleaning_count_too(monkeypatch):
    _stories(monkeypatch, {_site(n): _page(BODY) for n in "abc"})

    def clean(*args):
        raise ValueError("bad")
    monkeypatch.setattr(boilerplate, "clean", clean)
    assert _crash_counts(_run()) == (3, 3, 0)


def test_each_article_is_held_by_its_own_count(monkeypatch):
    _stories(monkeypatch, _crashing("abc"))
    _run()
    _run(min_refetch_minutes=0)
    _stories(monkeypatch, _crashing("abcd"))
    _run(min_refetch_minutes=0)
    result = _run(min_refetch_minutes=0)
    assert _crash_counts(result) == (4, 1, 3)
    assert [r["headline"] for r in _rows()] == ["Story a", "Story b", "Story c"]
    assert _crashes() == {_site("d"): 2}
    alone = _run(min_refetch_minutes=0)
    assert _crash_counts(alone) == (0, 0, 0) and _crashes() == {_site("d"): 3}
    assert _crash_counts(_run(min_refetch_minutes=0)) == (0, 0, 1) and _crashes() == {}


def test_a_crash_counter_older_than_the_retention_starts_again(monkeypatch):
    now = datetime.now(timezone.utc)
    old, recent = now - pipeline.CRASH_RETENTION - timedelta(hours=1), now - pipeline.CRASH_RETENTION + timedelta(hours=1)
    for _ in range(pipeline.CRASH_RETRIES):
        store.count_crashes([_site("a")], old)
        store.count_crashes([_site("b")], recent)
    _stories(monkeypatch, _crashing())
    assert _crash_counts(_run()) == (3, 2, 1)
    assert [r["headline"] for r in _rows()] == ["Story b"]
    assert _crashes() == {_site("a"): 1, _site("c"): 1}


def test_a_run_prunes_old_crash_counters_even_while_cooling_down(monkeypatch):
    _lists(monkeypatch, {"AAPL": "portfolio"})
    now = datetime.now(timezone.utc)
    store.set_cooldown("ipv4", now + timedelta(hours=1), "HTTP 429", 1)
    store.count_crashes([_site("old")], now - pipeline.CRASH_RETENTION - timedelta(hours=1))
    store.count_crashes([_site("new")], now - pipeline.CRASH_RETENTION + timedelta(hours=1))
    assert _run().status == "cooling_down"
    assert _crashes() == {_site("new"): 1}


def test_a_wall_is_dated_by_the_card_not_by_its_page(monkeypatch):
    now = datetime.now(timezone.utc)
    page_day = (now - timedelta(days=30)).date()
    wall = _page(["Verifying your device, please wait"] + BODY[:2]).replace(
        "<head>", f'<head><meta property="article:published_time" content="{page_day.isoformat()}T08:00:00Z">')
    url = "https://thetimes.com/a"
    _lists(monkeypatch, {"AAPL": "portfolio"})
    monkeypatch.setattr(client, "fetch_body", FakeGoogle({"AAPL:NASDAQ": quote_page(cards=[card(url, "A", hours=72)])}))
    _publishers(monkeypatch, wall)
    assert article_text.fetch_article(url).page_date == page_day
    result = _run()
    assert result.text_statuses == {"blocked": 1} and result.articles_new == 1
    row = _rows()[0]
    assert row["published_precision"] is None and row["full_text"] is None
    assert datetime.fromtimestamp(row["published_at"], tz=timezone.utc).date() == (now - timedelta(days=3)).date()


def test_indexes_with_a_redirected_quote_page_are_skipped_with_one_log_line(monkeypatch, caplog):
    _lists(monkeypatch, {}, indexes=["^FTSE", "^GDAXI", "^IBEX"])
    now = datetime.now(timezone.utc)
    for ticker in ("^FTSE", "^GDAXI", "^IBEX"):
        store.save_symbol(ticker, None, None, "index", now - timedelta(days=1), None, "redirected")
    fake = FakeGoogle({})
    monkeypatch.setattr(client, "fetch_body", fake)
    _publishers(monkeypatch)
    with caplog.at_level(logging.INFO, logger="news.gfetcher.pipeline"):
        result = _run()
    assert result.redirect_skipped == 3 and fake.urls == []
    assert len([r for r in caplog.records if "quote page redirected" in r.getMessage()]) == 1
