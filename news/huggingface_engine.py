import os
from contextlib import nullcontext
import re
import time
import random
import logging
import threading
from datetime import datetime, timezone
from typing import Any, Iterable, List, NamedTuple, Optional

from transformers import pipeline

from data_sources.yahoo_engine import yahoo_engine, news_item_published_at, news_item_text
from notifications.notification_engine import notify
from news.news_feed_engine import fetch_articles, headline_key, mentions_ticker
from db.database import get_connection
from db.helpers import article_summary, get_portfolio_watchlist_tickers, get_rate_tickers, get_repeated_news_summaries, sentiment_max_age_days
from constants import (
    NLP_FINBERT_MAX_TOKENS, NLP_FINBERT_REVISION, NLP_TEXT_TRUNCATE_CHARS,
    NLP_NEWS_FETCH_LIMIT, NLP_CB_HEADLINE_MAX_CHARS, NLP_CB_HEADLINES_SHOWN, NLP_CB_NEWS_FETCH_LIMIT,
    NLP_SENTIMENT_MAX_FAILED, NLP_SENTIMENT_MIN_COVERAGE, NLP_SENTIMENT_MIN_JUDGED, NLP_FINVIZ_ROWS_SCANNED, NLP_GOOGLE_ROWS_SCANNED,
)
from data_sources.providers import watch
from utils import clean_display_text

logger = logging.getLogger(__name__)

# GUI name: "NLP Market Sentiment Engine / Central Bank NLP Alert". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.

_FINBERT_ANALYZER = None
_MODEL_LOCK = threading.Lock()
_CB_TOPIC_RE = re.compile(r"\b(?:rates?|inflation)\b", re.IGNORECASE)

_scan_degraded_alerted = False


class SentimentUnavailableError(Exception):
    """The headlines could not be fetched or scored; unlike "no headlines", the stored score must be left alone."""


def _get_finbert_analyzer() -> Optional[Any]:
    """Thread-safe singleton; prevents multi-worker memory explosion on first load."""
    global _FINBERT_ANALYZER
    if _FINBERT_ANALYZER is None:
        with _MODEL_LOCK:
            # Double-checked locking to prevent race conditions during initialization
            if _FINBERT_ANALYZER is None:
                logger.info("Loading FinBERT model into memory (Lazy Initialization)...")

                # HuggingFace reads HF_TOKEN from the environment directly; no re-assignment needed.
                hf_token = os.environ.get("HF_TOKEN", "")
                if hf_token:
                    logger.debug("HF_TOKEN detected — authenticated Hub requests enabled.")

                try:
                    # Prefer local cache; falls back to Hub download only on first run.
                    try:
                        _FINBERT_ANALYZER = pipeline(
                            "sentiment-analysis",
                            model="ProsusAI/finbert",
                            revision=NLP_FINBERT_REVISION,
                            model_kwargs={"use_safetensors": True},
                            local_files_only=True,
                        )
                    except OSError:
                        logger.info("FinBERT not in local cache; downloading from HuggingFace Hub...")
                        # With HF_HUB_OFFLINE set the Hub is never asked, so a missing model is no failed call.
                        offline = os.environ.get("HF_HUB_OFFLINE", "") in ("1", "true", "True")
                        with nullcontext() if offline else watch("huggingface", "model"):
                            _FINBERT_ANALYZER = pipeline(
                                "sentiment-analysis",
                                model="ProsusAI/finbert",
                                revision=NLP_FINBERT_REVISION,
                                model_kwargs={"use_safetensors": True},
                            )
                except Exception as e:
                    logger.error("Failed to allocate memory or initialize FinBERT pipeline: %s", e)
                    return None
    return _FINBERT_ANALYZER


def _score_text(analyzer, text: str) -> float:
    """Run FinBERT on a single text and return a signed compound score [-1, 1]."""
    result = analyzer(text[:NLP_TEXT_TRUNCATE_CHARS], truncation=True, max_length=NLP_FINBERT_MAX_TOKENS)[0]
    label = result['label'].lower()
    prob = result['score']
    if label == 'positive':
        return prob
    if label == 'negative':
        return -prob
    return 0.0


def _headline_text(title: str, summary: Optional[str], publisher: str, repeated: frozenset) -> str:
    return f"{title}. {article_summary(publisher, summary, repeated) or ''}. {publisher}"


def _mean_score(ticker: str, analyzer: Any, texts: Iterable[str]) -> Optional[float]:
    """Mean compound score of the first NLP_NEWS_FETCH_LIMIT texts that score; None when there is no text."""
    scores = []
    usable = 0
    for text in texts:
        if len(scores) >= NLP_NEWS_FETCH_LIMIT:
            break
        if not text.strip(". "):
            continue

        usable += 1
        try:
            scores.append(_score_text(analyzer, text))
        except Exception as e:
            logger.debug("FinBERT failed to score string for %s: %s", ticker, e)

    if usable and not scores:
        raise SentimentUnavailableError(ticker)
    return sum(scores) / len(scores) if scores else None


class HeadlineScore(NamedTuple):
    score: Optional[float]
    yahoo: str  # "scored", "empty" (no headline within the age limit) or "failed" (Yahoo's call failed)


def _finviz_headlines(ticker: str, cutoff: float, repeated: frozenset) -> List[tuple]:
    """(published_at, headline, text) of the stored articles finviz listed for the ticker and that name it."""
    rows, _ = fetch_articles(ticker=ticker, on_finviz=True, include_full_text=False, limit=NLP_FINVIZ_ROWS_SCANNED)
    return [
        (row["published_at"], row["headline"], _headline_text(row["headline"], row["summary"], row["publisher"] or "", repeated))
        for row in rows
        if (row["published_at"] or 0) >= cutoff
        and mentions_ticker(ticker, row["company_name"], row["headline"], article_summary(row["publisher"], row["summary"], repeated))
    ]


def fetch_and_score_news(ticker: str, analyzer: Any, max_age_days: int, repeated: frozenset = frozenset()) -> HeadlineScore:
    """Mean FinBERT compound score [-1, 1] of the ticker's Yahoo headlines and the Finviz ones Yahoo does not carry, the newest first and none older than max_age_days; score None when neither has one. Raises when Yahoo's call failed and Finviz has none."""
    news = yahoo_engine.get_news(ticker)
    cutoff = time.time() - max_age_days * 86400
    headlines = [
        (news_item_published_at(item), news_item_text(item)[0], _headline_text(*news_item_text(item), repeated))
        for item in news or [] if news_item_published_at(item) >= cutoff
    ]
    yahoo = "failed" if news is None else "scored" if any(text.strip(". ") for _, _, text in headlines) else "empty"
    seen = {headline_key(title) for _, title, _ in headlines}
    extra = []
    for headline in _finviz_headlines(ticker, cutoff, repeated):
        key = headline_key(headline[1])
        if key not in seen:
            seen.add(key)
            extra.append(headline)
    if news is None and not extra:
        raise SentimentUnavailableError(ticker)
    if extra:
        headlines = sorted(headlines + extra, key=lambda h: h[0], reverse=True)
    return HeadlineScore(_mean_score(ticker, analyzer, (text for _, _, text in headlines)), yahoo)


def score_google_news(ticker: str, analyzer: Any, max_age_days: int, repeated: frozenset = frozenset()) -> Optional[float]:
    """Backup for a ticker neither Yahoo nor Finviz has a headline for: the same mean over its stored Google News Fetcher articles that name it (their pages also carry general market stories); None when there are none."""
    rows, _ = fetch_articles(ticker=ticker, feed="google", include_full_text=False, limit=NLP_GOOGLE_ROWS_SCANNED)
    cutoff = time.time() - max_age_days * 86400
    seen = set()
    texts = []
    for row in rows:
        title, publisher = row["headline"] or "", row["publisher"] or ""
        key = headline_key(title)
        if (row["published_at"] or 0) < cutoff or key in seen:
            continue
        if not mentions_ticker(ticker, row["company_name"], title, article_summary(publisher, row["summary"], repeated)):
            continue
        seen.add(key)
        texts.append(_headline_text(title, row["summary"], publisher, repeated))
    return _mean_score(ticker, analyzer, texts)


def _alert_if_scan_degraded(yahoo_answers: dict, from_finviz: int, from_google: int) -> None:
    """Judges Yahoo's answers ({ticker: "scored", "empty" or "failed"}) alone, so the Finviz headlines and the Google backup never hide a broken Yahoo feed. Coverage is judged on the Portfolio and Watchlist, since most of the universe has no recent headline; a scan too small to judge changes nothing."""
    global _scan_degraded_alerted
    if len(yahoo_answers) < NLP_SENTIMENT_MIN_JUDGED:
        return
    own_tickers = get_portfolio_watchlist_tickers()
    own = [yahoo_answers[ticker] for ticker in own_tickers if ticker in yahoo_answers]
    all_answers = list(yahoo_answers.values())
    coverage_judged = len(own) >= NLP_SENTIMENT_MIN_JUDGED
    too_many_failed = all_answers.count("failed") / len(all_answers) > NLP_SENTIMENT_MAX_FAILED
    if not coverage_judged and not too_many_failed:
        if len(own_tickers) < NLP_SENTIMENT_MIN_JUDGED:  # only failed fetches are ever judged, and they are fine again
            _scan_degraded_alerted = False
        return
    judged, scope = (all_answers, "scanned") if too_many_failed else (own, "Portfolio and Watchlist")
    if too_many_failed or own.count("scored") / len(own) < NLP_SENTIMENT_MIN_COVERAGE:
        if not _scan_degraded_alerted:
            _scan_degraded_alerted = True
            notify(
                "sentiment_scan_degraded", "Warning",
                f"NLP Sentiment Scan got Yahoo headlines for only {judged.count('scored')} of {len(judged)} {scope} tickers "
                f"({judged.count('empty')} had none within the age limit, {judged.count('failed')} could not be fetched or scored). "
                f"In the whole scan Finviz stood in for {from_finviz} and Google News for {from_google}. Yahoo's news feed may have changed.",
                level="warning",
            )
    else:
        _scan_degraded_alerted = False


def _store_sentiment(ticker: str, score: Optional[float]) -> None:
    """Opens its own connection per write, so a scan that runs for hours holds none across its Yahoo calls, scoring and sleeps and a backup restore can drain."""
    checked_at = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    scored_at = checked_at if score is not None else None
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("""
            UPDATE quant_signals
            SET sentiment_score = ?, sentiment_scored_at = ?, sentiment_checked_at = ?
            WHERE ticker = ? AND date = (SELECT MAX(date) FROM quant_signals WHERE ticker = ?)
        """, (score, scored_at, checked_at, ticker, ticker))

        # Upsert macro tickers / new assets if the UPDATE matched no existing rows
        if cursor.rowcount == 0 and score is not None:
            today_str = datetime.now(timezone.utc).strftime('%Y-%m-%d')
            cursor.execute("""
                INSERT INTO quant_signals (ticker, date, sentiment_score, sentiment_scored_at, sentiment_checked_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(ticker, date) DO UPDATE SET
                    sentiment_score = excluded.sentiment_score,
                    sentiment_scored_at = excluded.sentiment_scored_at,
                    sentiment_checked_at = excluded.sentiment_checked_at
            """, (ticker, today_str, score, scored_at, checked_at))
        conn.commit()
    finally:
        if conn:
            conn.close()


def update_all_sentiment(tickers: List[str]) -> None:
    """Score FinBERT sentiment for all tickers and upsert into quant_signals, from Yahoo and Finviz headlines or else stored Google News; NULL when none has a fresh headline. Yield indexes are left out: FinBERT reads a surging yield as good news."""
    macro_tickers = ["^GSPC", "^NDX", "^FTSE", "^FTMC", "GBPUSD=X", "DX-Y.NYB"]
    combined_tickers = list(set((tickers if tickers else []) + macro_tickers) - get_rate_tickers())

    if not combined_tickers:
        logger.warning("Ticker list is empty. Aborting FinBERT sentiment scan.")
        return

    logger.info("Initiating FinBERT NLP Sentiment Scan for %d assets.", len(combined_tickers))

    analyzer = _get_finbert_analyzer()
    if not analyzer:
        logger.error("FinBERT pipeline unavailable. Aborting scan.")
        return

    max_age_days = sentiment_max_age_days()
    repeated = get_repeated_news_summaries()
    from_finviz = from_google = cleared = unavailable = 0
    yahoo_answers: dict = {}

    for ticker in combined_tickers:
        try:
            source = "Yahoo"
            try:
                score, yahoo = fetch_and_score_news(ticker, analyzer, max_age_days, repeated)
            except SentimentUnavailableError:
                score, yahoo = None, "failed"
            failed = yahoo == "failed"
            yahoo_answers[ticker] = yahoo

            if score is not None and yahoo != "scored":
                source = "Finviz"
                from_finviz += 1
            elif score is None:
                source = "Google News"
                try:
                    score = score_google_news(ticker, analyzer, max_age_days, repeated)
                except SentimentUnavailableError:
                    score, failed = None, True
                if score is not None:
                    from_google += 1
                elif failed:
                    unavailable += 1
                    logger.warning("[%s] Sentiment unavailable; stored score left unchanged.", ticker)
                    continue

            _store_sentiment(ticker, score)
            if score is None:
                cleared += 1
                logger.info("[%s] No headlines within %d days; sentiment cleared.", ticker, max_age_days)
            else:
                logger.info("[%s] Processed Sentiment (%s): %+.3f", ticker, source, score)

        except Exception as e:
            yahoo_answers.setdefault(ticker, "failed")
            logger.error("Failed to process sentiment for %s: %s", ticker, e)
        finally:
            time.sleep(random.uniform(0.5, 1.5))

    logger.info(
        "FinBERT NLP Analysis completed: %d scored from Yahoo, %d from Finviz alone, %d from Google News, %d without headlines, %d unavailable.",
        list(yahoo_answers.values()).count("scored"), from_finviz, from_google, cleared, unavailable,
    )
    _alert_if_scan_degraded(yahoo_answers, from_finviz, from_google)


# Triggered by run_central_bank_nlp_check() in scheduling/scheduler_jobs.py, which polls macro_calendar for same-day central bank events.
def run_central_bank_nlp_alert(event_name: str, currency: str, event_at: datetime) -> bool:
    """Send the headlines about an FOMC/BoE event published since event_at; False while there are none yet. No tone is given: FinBERT scores the wording, so a rate cut can read as negative."""
    logger.info("Collecting headlines for central bank event: %s", event_name)

    if currency == "USD":
        target_entity = "Federal Reserve"
        ticker_proxy = "^TNX" # 10Y Treasury news usually captures Fed statements fastest
    elif currency == "GBP":
        target_entity = "Bank of England"
        ticker_proxy = "^FTSE"
    else:
        logger.warning("Unsupported currency %s for Central Bank NLP.", currency)
        return False

    try:
        # The 4 h cache would hide, for the rest of the polling window, every headline written about the event.
        fetched = yahoo_engine.get_news(ticker_proxy, force_refresh=True)
        news = [item for item in fetched or [] if news_item_published_at(item) >= event_at.timestamp()]
        if not news:
            return False

        headlines = {}
        for item in news[:NLP_CB_NEWS_FETCH_LIMIT]:
            title, summary, _ = news_item_text(item)
            text = f"{title}. {summary}"
            if not _CB_TOPIC_RE.search(text) and target_entity.lower() not in text.lower():
                continue
            headline = clean_display_text(title, NLP_CB_HEADLINE_MAX_CHARS)
            if headline:
                headlines.setdefault(headline_key(headline), headline.replace("@", "@ "))  # "@all" in a title would notify the whole Talk conversation

        if not headlines:
            logger.info("No relevant Central Bank headlines found in the immediate fetch window.")
            return False

        lines = "\n".join(f"- {headline}" for headline in list(headlines.values())[:NLP_CB_HEADLINES_SHOWN])
        notify("cb_nlp_alert", "Macro NLP", f"🏛️ **CENTRAL BANK NEWS** 🏛️\n\n**Event:** {event_name} ({currency})\n**Headlines:**\n{lines}")

        logger.info("Central Bank NLP Alert sent with %d headline(s).", min(len(headlines), NLP_CB_HEADLINES_SHOWN))
        return True

    except Exception as e:
        logger.error("Central Bank NLP analysis failed: %s", e)
        return False
