# GUI name: "News Feed". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.
import hashlib
import logging
import re
import time
from datetime import datetime, timezone
from typing import Dict, Optional

from config import load_config
from data_sources.yahoo_engine import yahoo_engine, news_item_published_at, news_item_text
from db.database import get_connection, get_watchlist_tickers
from db.helpers import article_summary, get_repeated_news_summaries
from helpers.outbound_fetch_helpers import fetch_body, is_block_page, preserved_warning_filters

logger = logging.getLogger(__name__)

_ARTICLE_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; QuantamentalNewsFeed/1.0)"}
_ARTICLE_MAX_REDIRECTS = 2

_FEED_COLUMNS = (
    "id", "article_id", "ticker", "company_name", "source_list", "headline", "summary", "full_text", "body_fetched",
    "url", "publisher", "published_at", "fetched_at", "sentiment_score", "sentiment_label", "feed_source", "published_precision",
)


def fetch_articles(
    source: str = "all", ticker: Optional[str] = None, limit: int = 50, offset: int = 0, include_full_text: bool = True,
    feed: str = "all", row_id: Optional[int] = None, on_finviz: bool = False,
) -> tuple[list, int]:
    """Newest-first `news_articles` rows and the total matching count, for the News page/API (`GET /api/news-feed`), the MCP Server's `get_news` and `get_article` and the NLP Market Sentiment Engine's Finviz and Google News headlines; `include_full_text=False` never selects the article body, `feed` is `yahoo`, `google`, `finviz` or `all`, `on_finviz` keeps every article finviz listed, whichever feed stored it, `row_id` picks one row by its `id`."""
    columns = [c for c in _FEED_COLUMNS if include_full_text or c != "full_text"]
    clauses = []
    params: list = []
    if source != "all":
        clauses.append("source_list IN (?, 'both')")
        params.append(source)
    if ticker:
        clauses.append("ticker = ?")
        params.append(ticker)
    if feed != "all":
        clauses.append("feed_source = ?")
        params.append(feed)
    if on_finviz:
        clauses.append("on_finviz = 1")
    if row_id is not None:
        clauses.append("id = ?")
        params.append(row_id)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    conn = None
    try:
        conn = get_connection()
        total = conn.execute(f"SELECT COUNT(*) AS total FROM news_articles{where}", params).fetchone()["total"]
        rows = conn.execute(
            f"SELECT {', '.join(columns)} FROM news_articles{where} ORDER BY published_at DESC LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ).fetchall()
        return [dict(r) for r in rows], total
    finally:
        if conn:
            conn.close()


_COMPANY_SUFFIXES = frozenset({
    "inc", "incorporated", "corp", "corporation", "co", "company", "ltd", "limited", "plc", "sa", "se", "ag", "nv",
    "lp", "llc", "holdings", "group", "the", "ord", "adr", "class",
})
_COMMON_FIRST_WORDS = frozenset({
    "american", "general", "united", "first", "global", "international", "national", "energy", "financial",
    "technologies", "technology", "holdings", "group", "bank", "capital", "advanced", "applied", "western",
    "southern", "northern", "eastern", "central", "pacific", "atlantic", "royal", "standard", "premier",
    "digital", "health", "healthcare", "pharma", "pharmaceuticals", "resources", "industries", "systems",
    "solutions", "partners", "trust", "fund", "services", "communications", "media", "networks", "enterprises",
    "entertainment", "insurance", "properties", "realty", "power", "water", "steel", "motors", "airlines",
    "brands", "foods", "stores", "software", "semiconductor", "therapeutics", "biosciences", "industrial",
    "materials", "mining", "gold", "silver", "oil", "gas", "petroleum", "electric", "interactive",
    "space", "growth", "income", "select", "total", "world", "universal", "alliance", "pioneer", "summit", "frontier",
})
_MIN_MATCH_CHARS = 3
_CASE_INSENSITIVE_SYMBOL_CHARS = 4
_MIN_NAME_WORD_CHARS = 5
_CURRENCY_CODES = frozenset({
    "AED", "AUD", "BRL", "CAD", "CHF", "CLP", "CNY", "COP", "CZK", "DKK", "EGP", "EUR", "GBP", "HKD", "HUF", "IDR",
    "ILS", "INR", "JPY", "KRW", "MXN", "MYR", "NOK", "NZD", "PEN", "PHP", "PLN", "RON", "RUB", "SAR", "SEK", "SGD",
    "THB", "TRY", "TWD", "USD", "ZAR",
})
_YEAR = r"(?:19|20)\d\d(?![\d.,]*\d)"
_NOT_MONEY = r"(?:%|(?:percent|pct|pc|points?|weeks?|days?|months?|years?|shares?|stock|calls?|puts?|options?)\b)"
_MAGNITUDE = r"(?:thousand|million|billion|bill|trillion|mln|bln|mn|bn|tn|k|m|b)\b"


def mentions_ticker(ticker: str, company_name: Optional[str], headline: Optional[str], summary: Optional[str]) -> bool:
    """True when the headline or summary names the ticker's symbol (whole word, at least 3 characters, exchange suffix dropped, exact case for a 3-character symbol and any case from 4, not as a currency amount such as `49B NOK`, or `NOK 58.42` when the symbol is also a currency code) or its company name before any corporate suffix (first two words, those words run together as in `JPMorgan`, or the first word alone when it has 5+ letters and is not a common word); False means none appears, not that the article is unrelated (an article may call the company by another name)."""
    text = f"{headline or ''} {summary or ''}"
    symbol = ticker.split(".")[0]
    if len(symbol) >= _MIN_MATCH_CHARS:
        sym = re.escape(symbol)
        amount = rf"\d[\d.,]*(?:\s*[-–]\s*\d[\d.,]*)?\s*{_MAGNITUDE}"
        as_amount = re.compile(rf"(?<![A-Za-z0-9]){sym}\s+{amount}(?![A-Za-z0-9])|(?<![A-Za-z0-9.,]){amount}\s+{sym}(?![A-Za-z0-9])", re.IGNORECASE)
        whole_word = re.compile(rf"(?<![A-Za-z0-9]){sym}(?![A-Za-z0-9])", re.IGNORECASE if len(symbol) >= _CASE_INSENSITIVE_SYMBOL_CHARS else 0)
        amount_spans = [m.span() for m in as_amount.finditer(text)]
        if symbol.upper() in _CURRENCY_CODES:
            money = rf"(?!{_YEAR})(?:\d{{2,}}|\d[.,]\d)[\d.,]*(?![\d.,]*\d|\s*[-–]?\s*{_NOT_MONEY})"
            bare_amount = re.compile(rf"(?<![A-Za-z0-9]){sym}\s+{money}|(?<![A-Za-z0-9.,]){money}\s+{sym}(?![A-Za-z0-9]|\s+{_NOT_MONEY})", re.IGNORECASE)
            amount_spans += [m.span() for m in bare_amount.finditer(text)]
        for m in whole_word.finditer(text):
            if not any(a <= m.start() and m.end() <= b for a, b in amount_spans):
                return True
    words = [re.sub(r"[^a-z0-9&'-]", "", w) for w in (company_name or "").lower().split()]
    significant = []
    for word in words:
        if word in _COMPANY_SUFFIXES and significant:
            break
        if word and word != "the":
            significant.append(word)
    lowered = text.lower()
    names = {" ".join(significant[:2]), "".join(significant[:2])}
    if significant and len(significant[0]) >= _MIN_NAME_WORD_CHARS and significant[0].isalpha() and significant[0] not in _COMMON_FIRST_WORDS:
        names.add(significant[0])
    return any(len(n) >= _MIN_MATCH_CHARS and re.search(rf"(?<![a-z0-9]){re.escape(n)}(?![a-z0-9])", lowered) for n in names)


def headline_key(headline: Optional[str]) -> str:
    """The headline's words in lower case: equal for one story under two links."""
    return " ".join(re.findall(r"\w+", (headline or "").lower()))


_SAME_STORY_SECONDS = 24 * 3600  # recurring titles ("Form 8.3 ...", "Stock Forecasts") come back days apart as separate articles


def distinct_stories(rows: list) -> list:
    """`fetch_articles` rows (newest first) without repeats: rows of one ticker with the same `headline_key` within a day are one story (two feeds, or two links); the newest copy with a summary stays."""
    groups: Dict[tuple, list] = {}
    for row in rows:
        key = headline_key(row["headline"]) or row["id"]
        copies = groups.setdefault((row["ticker"], key), [])
        if copies and copies[-1][0]["published_at"] - row["published_at"] <= _SAME_STORY_SECONDS:
            copies[-1].append(row)
        else:
            copies.append([row])
    kept = [next((r for r in story if r["summary"]), story[0]) for copies in groups.values() for story in copies]
    return sorted(kept, key=lambda r: r["published_at"], reverse=True)


def _build_ticker_source_map() -> Dict[str, str]:
    from accounts.accounts_engine import get_combined_holdings
    config = load_config()
    ignored = {t.upper() for t in config.get("IGNORED_TICKERS", [])}

    portfolio_tickers = {t.upper() for t in get_combined_holdings().keys() if t}
    watchlist_tickers = {t.upper() for t in get_watchlist_tickers() if t}

    ticker_map: Dict[str, str] = {}
    for t in portfolio_tickers - ignored:
        ticker_map[t] = "both" if t in watchlist_tickers else "portfolio"
    for t in watchlist_tickers - ignored - portfolio_tickers:
        ticker_map[t] = "watchlist"

    return ticker_map


def _make_article_id(item: dict, ticker: str, published_at: float) -> str:
    uid = item.get("uuid") or item.get("id") or ""
    if uid:
        return uid
    headline = news_item_text(item)[0]
    raw = f"{ticker}_{headline}_{int(published_at)}"
    return hashlib.sha256(raw.encode()).hexdigest()


def _fetch_full_text(url: str) -> str | None:
    if not url or url == "N/A":
        return None
    try:
        with preserved_warning_filters("trafilatura"):
            import trafilatura
        html = fetch_body(url, _ARTICLE_HEADERS, max_redirects=_ARTICLE_MAX_REDIRECTS)
        if not html or not html.strip():
            logger.debug("Article body empty for %s", url)
            return None
        text = trafilatura.extract(html, include_comments=False, include_tables=False)
        return None if is_block_page(text) else text
    except Exception as e:
        logger.debug("Article body fetch failed for %s: %s", url, e)
        return None


def _get_company_name(ticker: str) -> str | None:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT company_name FROM stock_signals WHERE ticker = ? LIMIT 1", (ticker,)
        )
        row = cursor.fetchone()
        return row["company_name"] if row else None
    except Exception:
        return None
    finally:
        if conn:
            conn.close()


def _label_from_score(score: float) -> str:
    if score > 0.15:
        return "positive"
    if score < -0.15:
        return "negative"
    return "neutral"


def _score_unscoredrows(conn) -> None:
    try:
        from news.huggingface_engine import _get_finbert_analyzer, _score_text
    except ImportError:
        logger.warning("News Feed: huggingface_engine not available, skipping sentiment scoring.")
        return

    analyzer = _get_finbert_analyzer()
    if analyzer is None:
        logger.warning("News Feed: FinBERT unavailable, skipping sentiment scoring.")
        return

    cursor = conn.cursor()
    cursor.execute(
        "SELECT id, headline, summary, publisher FROM news_articles WHERE sentiment_score IS NULL"
    )
    rows = cursor.fetchall()
    if not rows:
        return
    repeated = get_repeated_news_summaries(conn)

    logger.info("News Feed: scoring sentiment for %s articles...", len(rows))
    scored_rows = []
    for row in rows:
        text = " ".join(filter(None, [row["headline"], article_summary(row["publisher"], row["summary"], repeated)])).strip()
        if not text:
            continue
        try:
            score = _score_text(analyzer, text)
        except Exception as e:
            logger.debug("News Feed: sentiment scoring failed for article %s: %s", row['id'], e)
            continue
        scored_rows.append((round(score, 4), _label_from_score(score), row["id"]))

    cursor.executemany(
        "UPDATE news_articles SET sentiment_score = ?, sentiment_label = ? WHERE id = ?",
        scored_rows,
    )
    conn.commit()
    logger.info("News Feed: sentiment scored %s/%s articles.", len(scored_rows), len(rows))


def _news_settings() -> tuple:
    cfg = load_config().get("SCHEDULING", {}).get("NEWS_FEED", {})
    max_age_days = int(cfg.get("MAX_AGE_DAYS", 7))
    return int(cfg.get("MAX_PER_TICKER", 5)), max_age_days, time.time() - max_age_days * 86400


def _insert_article(row: tuple) -> bool:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.execute(
            """INSERT OR IGNORE INTO news_articles
               (article_id, ticker, company_name, source_list, headline, summary,
                url, publisher, published_at, is_premium, fetched_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)""",
            row,
        )
        conn.commit()
        return cursor.rowcount == 1
    finally:
        if conn:
            conn.close()


def _save_full_text(article_id: str, full_text: str) -> None:
    conn = None
    try:
        conn = get_connection()
        conn.execute(
            "UPDATE news_articles SET full_text = ?, body_fetched = 1 WHERE article_id = ?",
            (full_text, article_id),
        )
        conn.commit()
    finally:
        if conn:
            conn.close()


def _save_ticker_news(
    ticker: str, source_list: str, max_per_ticker: int, cutoff_ts: float,
    repeated: Optional[frozenset] = None, off_topic: Optional[list] = None,
) -> Optional[int]:
    """Stores up to max_per_ticker new Yahoo articles for one ticker that name its symbol or company (others are appended to `off_topic`, not stored); None when the Yahoo call failed."""
    news_items = yahoo_engine.get_news(ticker)
    if news_items is None:
        return None
    company_name = _get_company_name(ticker)
    repeated = get_repeated_news_summaries() if repeated is None else repeated
    inserted = 0
    for item in news_items:
        if inserted >= max_per_ticker:
            break

        content = item.get("content") or {}

        finance_data = content.get("finance") or {}
        premium_data = finance_data.get("premiumFinance") or {}
        if premium_data.get("isPremiumNews", False):
            continue

        published_at = news_item_published_at(item)
        if published_at == 0.0 or published_at < cutoff_ts:
            continue

        headline, summary, publisher = news_item_text(item)
        headline = headline or "N/A"
        if not mentions_ticker(ticker, company_name, headline, article_summary(publisher, summary, repeated)):
            if off_topic is not None:
                off_topic.append(ticker)
            continue

        url_info = content.get("canonicalUrl") or content.get("clickThroughUrl")
        url = url_info.get("url", item.get("link", "")) if url_info else item.get("link", "")

        article_id = _make_article_id(item, ticker, published_at)
        if not _insert_article((article_id, ticker, company_name, source_list, headline, summary,
                                url, publisher, int(published_at), int(time.time()))):
            continue
        inserted += 1
        full_text = _fetch_full_text(url)
        if full_text:
            _save_full_text(article_id, full_text)
        logger.info("News Feed: new article for %s (body=%s): %s", ticker, 'yes' if full_text else 'no', headline[:60])
    return inserted


def _score_new_articles() -> None:
    conn = None
    try:
        conn = get_connection()
        _score_unscoredrows(conn)
    finally:
        if conn:
            conn.close()


def fetch_ticker_news(ticker: str) -> Optional[int]:
    """News Feed for one ticker (Refresh Values): stores and scores its new Yahoo articles; None when the Yahoo call failed."""
    from news.gfetcher.pipeline import MARKET_SOURCE_LIST

    max_per_ticker, _, cutoff_ts = _news_settings()
    source_list = _build_ticker_source_map().get(ticker.upper(), MARKET_SOURCE_LIST)
    off_topic: list = []
    inserted = _save_ticker_news(ticker, source_list, max_per_ticker, cutoff_ts, off_topic=off_topic)
    if off_topic:
        logger.info("News Feed: skipped %s Yahoo article(s) for %s that name neither its symbol nor its company.", len(off_topic), ticker)
    if inserted:
        _score_new_articles()
    return inserted


def run_news_feed_job() -> int:
    """Fetch news for all portfolio+watchlist tickers, full-text extract via trafilatura, store in news_articles; returns new row count."""
    max_per_ticker, max_age_days, cutoff_ts = _news_settings()

    ticker_map = _build_ticker_source_map()
    if not ticker_map:
        logger.warning("News Feed: no tickers found in portfolio/watchlist.")
        return 0

    logger.info("News Feed: fetching news for %s tickers (cutoff=%sd, max=%s/ticker)", len(ticker_map), max_age_days, max_per_ticker)

    total_inserted = 0
    off_topic: list = []
    conn = None
    try:
        repeated = get_repeated_news_summaries()
        for ticker, source_list in sorted(ticker_map.items()):
            total_inserted += _save_ticker_news(ticker, source_list, max_per_ticker, cutoff_ts, repeated, off_topic) or 0
        if off_topic:
            logger.info("News Feed: skipped %s Yahoo article(s) that name neither their ticker's symbol nor its company.", len(off_topic))

        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "DELETE FROM news_articles WHERE published_at < ?", (int(cutoff_ts),)
        )
        conn.commit()
        pruned = cursor.rowcount
        if pruned > 0:
            logger.info("News Feed: pruned %s expired articles.", pruned)

        _score_unscoredrows(conn)

    except Exception as e:
        logger.error("News Feed job failed: %s", e)
    finally:
        if conn:
            conn.close()

    log_conn = None
    try:
        log_conn = get_connection()
        log_conn.execute(
            "INSERT OR REPLACE INTO scheduler_run_log (job_id, last_run) VALUES (?, ?)",
            ("news_feed_job", datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")),
        )
        log_conn.commit()
    except Exception:
        pass
    finally:
        if log_conn:
            log_conn.close()

    logger.info("News Feed job complete. %s new articles inserted.", total_inserted)
    return total_inserted
