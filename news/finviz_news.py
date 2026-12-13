# GUI name: "Finviz News Fetcher". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.
"""Third news feed: finviz's headlines for the US Portfolio and Watchlist tickers and its market-wide news list, stored in news_articles as feed_source 'finviz'. An article another feed already stored for the ticker keeps that row and is only marked on_finviz."""
import hashlib
import logging
import time
from typing import Iterable, Optional
from urllib.parse import urlsplit

from data_sources import finviz
from data_sources.collector import collector_tickers
from db.data_sources import verified_symbols
from db.database import get_connection
from news.gfetcher.pipeline import MARKET_SOURCE_LIST, MARKET_TICKER
from news.news_feed_engine import (
    _build_ticker_source_map, _fetch_full_text, _get_company_name, _news_settings, _save_full_text, _score_new_articles, headline_key, mentions_ticker,
)

logger = logging.getLogger(__name__)

FEED_SOURCE = finviz.SOURCE
# Finviz also links paywalled publishers, whose pages give a refusal or a teaser instead of the article.
FULL_TEXT_HOSTS = frozenset({"finance.yahoo.com"})

_UNAVAILABLE_TEXT = {"disabled": "Finviz is switched off in Settings → Data Sources", "cooling down": "Finviz refused requests and is cooling down"}


def unavailable() -> Optional[str]:
    """Why finviz cannot be asked at the moment, as a fixed sentence; None when it can."""
    reason = finviz.ADAPTER.unavailable()
    return _UNAVAILABLE_TEXT.get(reason, reason) if reason else None


def article_id(ticker: str, url: str) -> str:
    return hashlib.sha256(f"{FEED_SOURCE}|{ticker}|{url}".encode()).hexdigest()


def _url_key(url: Optional[str]) -> str:
    parts = urlsplit(url or "")
    return (parts.hostname or "").removeprefix("www.") + parts.path.rstrip("/")


def _story_keys(headline: Optional[str], url: Optional[str]) -> set:
    return {key for key in (("url", _url_key(url)), ("headline", headline_key(headline))) if key[1]}


def _stored_stories(conn, ticker: str) -> tuple[dict, dict]:
    """({story key: row id} of the other feeds' articles, the same of finviz's own) for one ticker."""
    others: dict = {}
    own: dict = {}
    for row in conn.execute("SELECT id, headline, url, feed_source FROM news_articles WHERE ticker = ?", (ticker,)):
        target = own if row["feed_source"] == FEED_SOURCE else others
        for key in _story_keys(row["headline"], row["url"]):
            target.setdefault(key, row["id"])
    return others, own


def _first_match(stories: dict, keys: set) -> Optional[int]:
    return next((stories[key] for key in keys if key in stories), None)


def _store(ticker: str, source_list: str, company_name: Optional[str], headlines: Iterable[dict], cutoff: float) -> list[tuple[str, str]]:
    """Stores one ticker's new headlines; returns the (article_id, url) of each."""
    stored = []
    conn = None
    try:
        conn = get_connection()
        others, own = _stored_stories(conn, ticker)
        for item in headlines:
            if not item["title"] or not item["url"] or item["published_at"] is None or item["published_at"] < cutoff:
                continue
            keys = _story_keys(item["title"], item["url"])
            elsewhere = _first_match(others, keys)
            if elsewhere is not None:
                conn.execute("UPDATE news_articles SET on_finviz = 1 WHERE id = ? AND on_finviz = 0", (elsewhere,))
                continue
            if _first_match(own, keys) is not None:
                continue
            new_id = article_id(ticker, item["url"])
            cursor = conn.execute(
                """INSERT OR IGNORE INTO news_articles
                   (article_id, ticker, company_name, source_list, headline, url, publisher, published_at, fetched_at, feed_source, published_precision, on_finviz)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)""",
                (new_id, ticker, company_name, source_list, item["title"], item["url"], item["publisher"],
                 int(item["published_at"]), int(time.time()), FEED_SOURCE, item.get("published_precision")),
            )
            if cursor.rowcount == 1:
                stored.append((new_id, item["url"]))
                own.update(dict.fromkeys(keys, cursor.lastrowid))
        conn.commit()
        return stored
    finally:
        if conn:
            conn.close()


def _merge_and_prune(cutoff: float) -> None:
    """Drops finviz's expired rows and those another feed has stored since: that feed's row carries the summary."""
    conn = None
    try:
        conn = get_connection()
        conn.execute("DELETE FROM news_articles WHERE feed_source = ? AND published_at < ?", (FEED_SOURCE, int(cutoff)))
        rows = conn.execute("SELECT id, ticker, headline, url FROM news_articles WHERE feed_source = ?", (FEED_SOURCE,)).fetchall()
        others = {ticker: _stored_stories(conn, ticker)[0] for ticker in {row["ticker"] for row in rows}}
        for row in rows:
            elsewhere = _first_match(others[row["ticker"]], _story_keys(row["headline"], row["url"]))
            if elsewhere is not None:
                conn.execute("UPDATE news_articles SET on_finviz = 1 WHERE id = ?", (elsewhere,))
                conn.execute("DELETE FROM news_articles WHERE id = ?", (row["id"],))
        conn.commit()
    finally:
        if conn:
            conn.close()


def _download_texts(stored: list[tuple[str, str]]) -> None:
    for new_id, url in stored:
        if urlsplit(url).hostname in FULL_TEXT_HOSTS:
            text = _fetch_full_text(url)
            if text:
                _save_full_text(new_id, text)


def _fetch_tickers(cutoff: float) -> tuple[int, int, bool]:
    """(tickers asked, new articles, whether every page was read); only headlines that name the ticker are kept, as finviz also lists loosely related stories."""
    tickers = collector_tickers()
    verified = verified_symbols(FEED_SOURCE, tickers)
    asked = [t for t in tickers if t in verified]
    if not asked:
        return 0, 0, True
    source_lists = _build_ticker_source_map()
    found = finviz.ticker_news(asked)
    stored = []
    for ticker, headlines in found.headlines.items():
        company_name = _get_company_name(ticker)
        named = [h for h in headlines if mentions_ticker(ticker, company_name, h["title"], None)]
        stored += _store(ticker, source_lists.get(ticker.upper(), MARKET_SOURCE_LIST), company_name, named, cutoff)
    _download_texts(stored)
    return len(asked), len(stored), found.complete


def _fetch_market(cutoff: float) -> Optional[int]:
    headlines = finviz.market_news()
    if headlines is None:
        return None
    stored = _store(MARKET_TICKER, MARKET_SOURCE_LIST, None, headlines, cutoff)
    _download_texts(stored)
    return len(stored)


def run_fetch() -> dict:
    """One run on a job thread; a failure of one half leaves the other half and every stored article as they are."""
    counts = {"stopped": unavailable(), "tickers": 0, "ticker_articles": 0, "tickers_complete": True, "market_articles": None}
    if counts["stopped"]:
        logger.info("Finviz News Fetcher did not run: %s.", counts["stopped"])
        return counts
    cutoff = _news_settings()[2]
    try:
        counts["market_articles"] = _fetch_market(cutoff)
    except Exception:
        logger.exception("Finviz News Fetcher: market news failed")
    try:
        counts["tickers"], counts["ticker_articles"], counts["tickers_complete"] = _fetch_tickers(cutoff)
    except Exception:
        logger.exception("Finviz News Fetcher: ticker headlines failed")
        counts["tickers_complete"] = False
    _merge_and_prune(cutoff)
    if counts["ticker_articles"] or counts["market_articles"]:
        _score_new_articles()
    logger.info("%s", summary(counts))
    return counts


def trouble(counts: dict) -> bool:
    return not counts["stopped"] and (counts["market_articles"] is None or not counts["tickers_complete"])


def summary(counts: dict) -> str:
    if counts["stopped"]:
        return f"Finviz News Fetcher did not run: {counts['stopped']}."
    market = "market news failed" if counts["market_articles"] is None else f"{counts['market_articles']} new market articles"
    text = f"Finviz News Fetcher: {counts['ticker_articles']} new articles for {counts['tickers']} tickers, {market}"
    return text + ("." if counts["tickers_complete"] else ", ticker headlines stopped early.")
