# NLP Market Sentiment Engine Architecture

## 1. Overview

The NLP sentiment subsystem scores financial news headlines and summaries using **FinBERT** (`ProsusAI/finbert`), a transformer model fine-tuned on financial corpora. Unlike generalised models (VADER, TextBlob), FinBERT is trained on domain-specific language such as "rate hike," "margin compression," and "dovish pivot." It scores whether the wording reads as positive or negative, which is not a judgement of policy direction or of what a move in a yield means for shares.

The subsystem is split across two modules with distinct responsibilities:

| Module | Responsibility |
|---|---|
| `news/huggingface_engine.py` | Model lifecycle, text scoring, news fetching (Yahoo and the stored Finviz News Fetcher headlines, with stored Google News as backup), DB writes, the Central Bank NLP Alert |
| `news/sentiment_engine.py` | Macro charts (Fear & Greed, VIX, yield spreads), Plotly HTML cache, Nextcloud alert dispatch |

This separation ensures the model singleton, HuggingFace credentials, and NLP I/O are isolated from the charting and visualisation layer.

Every Plotly chart on `/market-sentiment` (the five built in `news/sentiment_engine.py`, the seven macro charts and the two Yield vs Nominal GDP charts in `visuals/macro.py`) takes its layout from `visuals.macro.apply_sentiment_chart_layout()`: centred title, legend below the plot, `margin.b` 70, y-axis automargin and one desktop height (`SENTIMENT_CHART_HEIGHT`, 420). `static/js/market_sentiment.js` relayouts them to 400 px under 768 px wide (AGENTS.md rule 18).

---

## 2. Module: `news/huggingface_engine.py`

### 2.1 Public API

| Function | Signature | Description |
|---|---|---|
| `_get_finbert_analyzer()` | `() → Optional[pipeline]` | Thread-safe singleton loader |
| `_score_text()` | `(analyzer, text) → float` | Score one string, returns `[-1, 1]` |
| `fetch_and_score_news()` | `(ticker, analyzer, max_age_days, repeated=frozenset()) → HeadlineScore` | Fetch + score the ticker's Yahoo headlines together with the stored Finviz headlines that name it and that Yahoo does not carry, none older than `max_age_days`, the newest `NLP_NEWS_FETCH_LIMIT`; returns `HeadlineScore(score, yahoo)` where `score` is `None` when neither has a headline and `yahoo` is `scored`, `empty` or `failed` (Yahoo's own outcome); `SentimentUnavailableError` when Yahoo's call failed and Finviz has no headline, or every scoring failed |
| `score_google_news()` | `(ticker, analyzer, max_age_days, repeated=frozenset()) → Optional[float]` | Score the ticker's stored Google News Fetcher articles that name it and are no older than `max_age_days`; `None` when there are none, `SentimentUnavailableError` when every scoring failed |
| `update_all_sentiment()` | `(tickers: List[str]) → None` | Batch score the given tickers + macro set, leaving out the registry tickers of asset type `Rate` |
| `run_central_bank_nlp_alert()` | `(event_name, currency, event_at) → bool` | Send the headlines about a central bank event through `notify()`; `False` while there are none |

### 2.2 FinBERT Model Singleton

The model is loaded once per process via double-checked locking:

```python
_FINBERT_ANALYZER = None   # module-level singleton
_MODEL_LOCK = threading.Lock()
```

**Load sequence:**

1. Check `_FINBERT_ANALYZER is None` (fast path, no lock)
2. Acquire `_MODEL_LOCK`
3. Re-check (double-checked locking — guards against race on startup)
4. Inject `HF_TOKEN` from environment (see §4)
5. Attempt `pipeline(..., revision=NLP_FINBERT_REVISION, model_kwargs={"use_safetensors": True}, local_files_only=True)` — loads the pinned snapshot from the local cache
6. On `OSError` (that snapshot is not cached), fall back to an online download of the same pinned revision — only happens on first run

**Revision pin:** both calls pass `revision=constants.NLP_FINBERT_REVISION`, the `ProsusAI/finbert` `main` commit `0bc2ac1`, and `model_kwargs={"use_safetensors": True}`, so the weights load from the owner-published `model.safetensors` and a pickle `pytorch_model.bin` is never read. Resolving the model by name instead would query the Hub on each load and could pick up `refs/pr/29` (an unmerged convert-bot pull request), a revision the model owner never reviewed. To move to a new revision, change the constant, then pre-download it on each host (below).

**Pin provenance:** `0bc2ac1` is the first revision with the owner-published `model.safetensors` and the current license terms; the earlier `4556d13` has `pytorch_model.bin` only. Compared with `4556d13`: `config.json` and the tokenizer files are byte-identical at both revisions; `model.safetensors` (SHA-256 `e5897858…`, the same file the convert-bot pull request carried) matches `4556d13`'s `pytorch_model.bin` tensor for tensor, 202 of 202 bit-identical with the same shapes and dtypes, so sentiment scores do not change. `4556d13` remains a valid pin if a rollback is needed (its snapshot needs `pytorch_model.bin`, so also drop `use_safetensors`).

**License:** the model card declares the weights CC BY-NC-SA 4.0 (copyright MIH AI B.V.): non-commercial use only, adaptations shared alike, no warranty or support, and the user is solely responsible for judging whether their use is non-commercial. The training data carries its own terms (Financial PhraseBank CC BY-NC-SA 3.0; Reuters TRC2 under NIST access terms). The repository does not redistribute the weights; the app downloads them from the Hub. The README's Credits section carries the matching notice.

**Offline in production:** the systemd unit sets `Environment="HF_HUB_OFFLINE=1"`, so no load contacts the Hub (the `local_files_only` call alone still did, to list the model's discussions and refs). With it set the first-run fallback in step 6 cannot download: on a fresh install, or after changing `NLP_FINBERT_REVISION`, run once with the variable unset, as the service user:

```
HF_HUB_OFFLINE=0 venv/bin/python -c "from huggingface_hub import snapshot_download; snapshot_download('ProsusAI/finbert', revision='<NLP_FINBERT_REVISION>', allow_patterns=['*.json', '*.txt', 'model.safetensors'])"
```

The filter fetches the five files the load needs (about 420 MB) instead of the whole repository (about 1.75 GB with the flax, tf and pickle weights). Snapshots of other revisions in `~/.cache/huggingface/hub/models--ProsusAI--finbert/snapshots/` are not used and can be deleted.

Until the pinned snapshot is cached the sentiment analyzer is unavailable (`_get_finbert_analyzer()` returns `None` and the scan aborts with an error log).

### 2.3 Scoring Logic

`_score_text(analyzer, text)` passes the truncated text (capped at `NLP_TEXT_TRUNCATE_CHARS` characters, `NLP_FINBERT_MAX_TOKENS` BERT tokens) to the pipeline and maps the output:

| FinBERT label | Returned score |
|---|---|
| `positive` | `+prob` (0 to 1) |
| `negative` | `-prob` (-1 to 0) |
| `neutral` | `0.0` |

The resulting continuous float is stored in `quant_signals.sentiment_score`, with the UTC time it was scored in `quant_signals.sentiment_scored_at`. A ticker with no headline inside the age limit, from Yahoo, Finviz or the stored Google News (§3.1), has `sentiment_score = NULL` (never `0.0`): a neutral 0.000 means FinBERT scored real headlines as neutral.

### 2.4 UI Badge Mapping

The raw score is mapped to categorical badges in the frontend Jinja2 templates:

| Badge | Score range |
|---|---|
| **Euphoria** | ≥ 0.60 |
| **Bullish** | 0.15 – 0.60 |
| **Neutral** | −0.15 – 0.15 |
| **Bearish** | −0.60 – −0.15 |
| **Extreme Fear** | ≤ −0.60 |

---

## 3. Data Pipeline

### 3.1 Scheduled Sentiment Scan (`update_all_sentiment`)

Triggered by the scheduler (`SCHEDULING.SENTIMENT_ENGINE`: by default Mon–Fri, every 5 hours from 08:00 to 18:00 in `USER_TIMEZONE`). Runs are planned at `START_TIME` and then every `INTERVAL_HOURS` (1 to 24) up to `END_TIME`, minutes included. Each run starts 12 minutes after its planned time, to keep it apart from jobs planned for the same time. The default gives runs at 08:12, 13:12 and 18:12. A run that would start after midnight is left out. When the start itself is within 12 minutes of midnight, the one run is at 23:59.

```
Ticker list (portfolio + watchlist)
        +
Macro set: ^GSPC, ^NDX, ^FTSE, ^FTMC, GBPUSD=X, DX-Y.NYB
        minus
yield indexes: registry tickers of asset type Rate (db.helpers.get_rate_tickers())
        ↓
yahoo_engine.get_news(ticker)          ← Yahoo RSS headlines (see below)
        +
stored Finviz News Fetcher rows        ← on_finviz = 1, at most NLP_FINVIZ_ROWS_SCANNED (50),
                                         article names the ticker, headline not already in Yahoo's
        ↓
drop headlines older than SENTIMENT_ENGINE.MAX_NEWS_AGE_DAYS (default 3);
the newest NLP_NEWS_FETCH_LIMIT (15) of the combined headlines are scored
        ↓
_score_text() per headline+summary+publisher
  (the summary is left out when the publisher repeats it under several different headlines)
        ↓
Compound average score
        │
        │  no score (neither Yahoo nor Finviz has a headline left, or the fetch or every scoring failed)
        ↓
score_google_news(ticker)              ← stored Google News Fetcher rows (see below)
  same age limit, article names the ticker, one per headline,
  at most NLP_NEWS_FETCH_LIMIT, same text and average
        ↓
UPDATE quant_signals SET sentiment_score = ?, sentiment_scored_at = ?
   (upsert via INSERT ... ON CONFLICT only when there is a score and the ticker has no row)
```

**Yield indexes** (`^TNX`, `^TYX`, `UK10YG`: registry asset type `Rate`) are not scored: their value is a yield, not a price, and FinBERT reads a surging yield as good news. The scan neither fetches nor stores anything for them, so a stored score of theirs expires through `db.helpers.sentiment_fresh_since()`. MCP `get_ticker_snapshot` reports the null sentiment of a yield index as an `expected` entry (a ticker with neither a `stock_signals` nor a `quant_signals` row has no risk parts and says so in `missing`).

**Outcomes per ticker**, in this order:

1. A score from Yahoo's headlines, or from Yahoo's and Finviz's together, is written with its `sentiment_scored_at`; Google News is not read.
2. When Yahoo's call failed but Finviz has headlines, the score comes from the Finviz headlines alone and is written the same way.
3. Otherwise a Google News score is written the same way.
4. Otherwise, if a source failed (`get_news()` returned `None`, or every fresh text of a source failed to score), the stored value is left untouched, so an outage never overwrites a good score.
5. Otherwise no source has a fresh headline and both columns are written `NULL`.

**Finviz headlines.** The Finviz News Fetcher (`assets/system_architecture.md`) stores Finviz's headlines in `news_articles`; the sentiment scan reads a ticker's newest `NLP_FINVIZ_ROWS_SCANNED` (50) rows marked `on_finviz = 1` through `news.news_feed_engine.fetch_articles()`. It keeps those inside the age limit whose headline or summary names the ticker (`mentions_ticker()`), drops a headline Yahoo carries too (compared without case or punctuation), and averages the rest with Yahoo's: all headlines are sorted newest first and the newest `NLP_NEWS_FETCH_LIMIT` are scored on headline, summary and publisher. The marked row of a story another feed stores is that feed's row, so its text is the one scored. With the Finviz News Fetcher off no new rows arrive and the score rests on Yahoo alone once the stored ones are older than the age limit. Finviz articles are kept for the News Feed's `NEWS_FEED.MAX_AGE_DAYS`, which should be at least **Max Headline Age (Days)**.

**Google News backup.** `score_google_news()` reads the ticker's newest `NLP_GOOGLE_ROWS_SCANNED` (100) `news_articles` rows with `feed_source = 'google'` through `news.news_feed_engine.fetch_articles()`. It keeps those published inside the same age limit whose headline or summary names the ticker (`news.news_feed_engine.mentions_ticker()`), because Google's quote pages also carry general market stories, and counts a headline once (compared without case or punctuation). At most `NLP_NEWS_FETCH_LIMIT` of them are scored on headline, summary and publisher. Google articles are read only when neither Yahoo nor Finviz has a headline, and are never mixed with them in one average. With the Google News Fetcher off no new Google rows arrive, and once the stored ones are older than the age limit the score rests on Yahoo alone. The fetcher's **Retain Articles (Days)** should be at least **Max Headline Age (Days)**, or articles are pruned while they are inside the scoring window. See `assets/google_news_fetcher.md`.

**Yahoo news source.** `yahoo_engine.get_news()` reads Yahoo's per-ticker RSS headline feed through the same impersonating session as every other Yahoo call (plain `requests` is answered with HTTP 429 whatever its User-Agent). yfinance's `Ticker.news` is not used: it POSTs to `finance.yahoo.com/xhr/ncp`, which Yahoo has retired (HTTP 404) and which yfinance reports as an empty list, so every scan would silently score every ticker `0.0`. The headlines are returned in the nested `content` shape (`title`, `summary`, `pubDate`, `provider`, `canonicalUrl`) that `news.news_feed_engine`, `crash_engine` and this engine already read. Only when the RSS feed itself answers with a non-200 status or unparseable XML does `get_news()` fall back to `yf.Search(...).news`, keeping only items whose `relatedTickers` include the ticker; an empty Search answer after an RSS failure is treated as unavailable, not as "no headlines". A 200 answer with no items is authoritative: `get_news()` returns `[]` and caches it for 4 hours. The News Feed keeps a returned headline only when its headline or summary names the ticker's symbol or its company (`news.news_feed_engine.mentions_ticker()`), because the per-ticker feed also returns loosely related articles. An instrument Yahoo has no headlines for (several LSE ETFs) takes its score from Finviz or Google News; when no stored article names it either, which is common for those ETFs, its score is `NULL`.

When Yahoo news requests fail after HTTP 5xx retries, hit a rate limit, or encounter a transport error, `yahoo_engine.get_news()` returns `None` for that ticker (no Search fallback) and logs a one-line warning with the error. Unexpected news-fetch errors retain their traceback.

**Degraded-scan alert.** The alert judges Yahoo's coverage alone, so the Finviz headlines and the Google News backup never hide a broken Yahoo feed. Coverage is judged on the scan's Portfolio and Watchlist tickers, because most of the universe has no recent headline: when fewer than `NLP_SENTIMENT_MIN_COVERAGE` (50%) of them get a score from Yahoo headlines, or when more than `NLP_SENTIMENT_MAX_FAILED` (25%) of all scanned tickers could not be fetched or scored, the scan raises one `sentiment_scan_degraded` notification ("NLP Sentiment Scan Degraded", routed through `notifications.notification_engine.notify`, Settings → Notification Settings) giving the Yahoo-scored count, the tickers with no Yahoo headline inside the age limit and those that could not be fetched or scored (over the whole scan when the failed share raised it, otherwise over the Portfolio and Watchlist), and the numbers Finviz alone and Google News covered in the whole scan. A scan of fewer than `NLP_SENTIMENT_MIN_JUDGED` (30) tickers neither warns nor re-arms; nor does a larger one with fewer than that many Portfolio and Watchlist tickers, unless the failed share is over its limit. It is sent once per degraded stretch and re-arms after the first healthy scan; the flag is in memory, so a restart during an outage may repeat it once.

**Readers bound the score's age.** Every reader shows the most recent non-NULL score, carried forward past newer rows that carry none, and accepts only a score whose `sentiment_scored_at` is within `MAX_NEWS_AGE_DAYS` (`db.helpers.sentiment_fresh_since()`), so a ticker whose headlines dry up shows no score instead of its last real one. Market Pulse, the Index detail page, the AI prompt's "FinBERT News Sentiment" line and the Crash/Moonshot alert metadata read it through `db.helpers.get_latest_sentiment_scores()`; the Portfolio/Watchlist rows, Stock Detail and the Screener apply the same rule inside their own queries. A weekend leaves Friday morning's headlines at the 3-day limit on Monday morning; raise **Max Headline Age (Days)** in Settings → NLP Market Sentiment Engine if that is too tight.

### 3.2 News Feed Article Scoring (`_score_unscoredrows` in `news/news_feed_engine.py`)

The News Feed job runs on `SCHEDULING.NEWS_FEED`: by default every day, every hour from 06:00 to 21:30 in `USER_TIMEZONE`. Runs are at `START_TIME` and then every `INTERVAL_HOURS` (1 to 24) up to `END_TIME`, minutes included, so the default's last run is at 21:00.

When the News Feed job (or the Stock Detail refresh, through `fetch_ticker_news`) inserts new articles, a second scoring pass runs against the `news_articles` table for any rows where `sentiment_score IS NULL`:

```
news_articles (unscored rows)
        ↓
news.huggingface_engine._get_finbert_analyzer()   ← shared singleton
        ↓
_score_text(analyzer, headline + " " + summary)   ← headline alone when the summary is a repeated one
        ↓
UPDATE news_articles SET sentiment_score, sentiment_label   ← one executemany, after every article is scored
```

**Repeated publisher summaries.** Some publishers attach one site-wide teaser as the RSS summary of every article (for example a "Today's big story" line), so a strongly negative teaser would colour the sentiment of unrelated headlines under every ticker. A (publisher, summary) pair that appears under `NEWS_REPEATED_SUMMARY_MIN_HEADLINES` (3) or more different headlines in `news_articles` is a repeated summary (`db.helpers.get_repeated_news_summaries()`): both scoring paths score the headline alone (`db.helpers.article_summary()`), and `mentions_ticker` ignores that summary. Stored scores of such articles are cleared once by a start-up migration and re-scored by the next News Feed run.

The model runs over all unscored articles before the first `UPDATE`, so the write transaction covers only the batched update. Scoring a few hundred articles takes tens of seconds, and a write transaction open that long blocks every other writer.

Labels are coarser (`positive` / `negative` / `neutral`) using ±0.15 as the threshold.

### 3.3 Central Bank NLP Alert (`run_central_bank_nlp_alert`)

Triggered by `run_central_bank_nlp_check()` in the scheduler, which polls `macro_calendar` for same-day High-impact events under the names the calendar feed gives them: `Federal Funds Rate`, `Official Bank Rate`, `FOMC Meeting Minutes` and `BOE Gov Bailey Speaks`. The FOMC Statement and the MPC vote split come out at the same moment as the rate, so they send no alert of their own. It reads Yahoo headlines only.

**Schedule:** `SCHEDULING.CB_NLP_ALERT` (`FREQUENCY`, `START_TIME`, `END_TIME`, `INTERVAL_MINUTES`, in `USER_TIMEZONE`). Polls are planned at `START_TIME` and every `INTERVAL_MINUTES` after it up to `END_TIME`, each starting 8 minutes later. The defaults (weekdays, 12:00 to 21:00, every 30 minutes) poll from 12:08 to 21:08.

**Time filter:** Only headlines published at or after the event are used, fetched past the 4-hour news cache. While there are none the event stays undispatched and the next poll tries again, until the polling window or the UTC day ends.

**Ticker proxy per currency:**

| Currency | Proxy ticker | Rationale |
|---|---|---|
| `USD` | `^TNX` (10Y Treasury) | Fed statements move Treasuries first |
| `GBP` | `^FTSE` | BoE decisions propagate through UK equities |

**Keyword filter:** Of the first `NLP_CB_NEWS_FETCH_LIMIT` headlines in that window, one is kept when its title or summary contains `rate`, `rates` or `inflation` as a whole word, or the central bank name. Entertainment / off-topic news is discarded.

**Message:** the event, its currency and up to `NLP_CB_HEADLINES_SHOWN` headlines in feed order, each on one line (`utils.clean_display_text()`, at most `NLP_CB_HEADLINE_MAX_CHARS` characters) and listed once, with a space after any `@` so that a title cannot mention anyone in Nextcloud Talk. It gives no tone and no equity impact: FinBERT scores the wording, not the policy, so a headline announcing a rate cut can score negative. FinBERT is not loaded for this alert.

The message goes through `notifications.notification_engine.notify()` (source `cb_nlp_alert`), by default to Nextcloud Talk, the log file and In-app. It is stored in `system_notifications` only while the source's In-app channel is on (Settings, on by default); the Market Sentiment page shows the latest stored message that has a headline list, and MCP `get_alerts` reads the same rows.

---

## 4. HuggingFace Token Configuration

### Why it matters

Without a token, every `pipeline()` call that contacts the Hub emits:

```
Warning: You are sending unauthenticated requests to the HF Hub.
```

And the Hub applies stricter rate limits. Providing a token suppresses this and enables faster downloads during first-time model setup.

### How to configure

**Settings UI:** Open Settings → Machine Learning & AI Engine → **🤗 HuggingFace API Token**. Enter your token and press the page Save button. You can verify it first with **🧪 Verify Token**, which calls the HuggingFace `/api/whoami` endpoint server-side and displays the authenticated username.

**Storage:** The token is written to `.env` (never to `config.json`) via `python-dotenv.set_key()` and immediately applied to `os.environ["HF_TOKEN"]`. Since `config.py` calls `load_dotenv()` at import time, the token is available on subsequent restarts without any manual action.

**API endpoints:**

| Endpoint | Method | Purpose |
|---|---|---|
| `/api/save-hf-token` | POST | Persist token to `.env`; an empty token keeps the stored one, `CLEAR_HF_TOKEN` clears it |
| `/api/test-hf-token` | POST | Verify the posted token, or the stored one when none is posted, with a direct `GET https://huggingface.co/api/whoami-v2` (`huggingface_hub.whoami()` refuses under `HF_HUB_OFFLINE=1`); a failure returns one of two fixed texts, never the exception text |

Both require a password step-up (`POST /api/step-up`).

---

## 5. Yield Headlines (Known Limit)

The yield indexes get no ticker sentiment score (§3.1). Headlines about sovereign bond yields are **not filtered out** of anything else: they are scored among a share's headlines, and the News Feed scores every stored article, including those stored for a yield index. The Central Bank NLP Alert reads `^TNX` news for Federal Reserve events and lists the headlines without scoring them.

**Why it matters:** FinBERT can classify action verbs like "surging" or "soaring" as positive. Surging yields are usually bearish for equities — they compress multiples and raise the cost of capital. A headline like *"Bond yields surge to 5% on inflation fears"* can be scored too favourably.

Yield levels and rates of change are computed from the numbers themselves and do not pass through the NLP pipeline.

---

## 6. Test Coverage

`tests/data_sources/test_yahoo_engine.py::TestGetNews` covers the no-traceback log for expected Yahoo/network failures and traceback logging for unexpected exceptions.

`tests/news/test_huggingface_engine.py` — 88 tests, fully offline (no model loaded, no network; the DB, where used, is the shared test DB).

| Class | Tests |
|---|---|
| `TestGetFinbertAnalyzer` | Singleton guarantee, `local_files_only` first, OSError fallback, both calls pin `NLP_FINBERT_REVISION` and pass `use_safetensors`, HF_TOKEN injection, failure → `None` |
| `TestScoreText` | Positive / negative / neutral mapping, truncation at `NLP_TEXT_TRUNCATE_CHARS` |
| `TestFetchAndScoreNews` | Empty / null news, `NLP_NEWS_FETCH_LIMIT` cap, blank-item skipping, nested vs flat Yahoo payloads, per-item error resilience |
| `TestUpdateAllSentiment` | Macro ticker injection, early-exit on no analyzer, UPDATE vs upsert path, connection always closed |
| `TestFinvizHeadlines` | Stored Finviz headlines in the Yahoo average: once per story, alone when Yahoo is empty or failed, age and naming filters |
| `TestFinvizBackup` | Finviz-alone scores, Google News only without a score, degraded alert on Yahoo coverage alone |
| `TestGoogleBackup` | Google News used only when neither Yahoo nor Finviz has a headline, stored score kept after a failure, degraded alert judging Yahoo coverage alone |
| `TestScoreGoogleNews` | Age limit, ticker-mention filter, headline de-duplication, `None` when no article names the ticker |
| `TestUpdateAllSentimentRateTickers` | Yield indexes neither fetched nor stored, shares and price indexes still scored |
| `TestRunCentralBankNlpAlert` | Unsupported currency, no news, keyword and time filters, headline list without tone or score (limit, duplicates, one line each, no `@` mention), FinBERT never requested, stored message parses back, ticker proxy per currency |
