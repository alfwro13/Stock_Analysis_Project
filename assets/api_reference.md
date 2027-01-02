# Quantamental Dashboard — API Reference

**Base path:** `/api`  
**Server:** `http://localhost:8090` (configurable via `PORT` in settings)  
**Format:** All endpoints accept and return `application/json`

---

## Table of Contents

1. [Response Conventions](#1-response-conventions)
2. [Notifications](#2-notifications)
3. [Portfolio & Watchlist](#3-portfolio--watchlist)
4. [Data Refresh](#4-data-refresh)
5. [Quant & Market Scans](#5-quant--market-scans)
6. [Market Pulse](#6-market-pulse)
7. [Reports](#7-reports)
8. [Machine Learning (ML)](#8-machine-learning-ml)
9. [Macro Economy](#9-macro-economy)
10. [Market Universe](#10-market-universe)
11. [Options](#11-options)
12. [AI Prompt Engine](#12-ai-prompt-engine)
13. [Settings & Configuration](#13-settings--configuration)
14. [System & Infrastructure](#14-system--infrastructure)
15. [Alert Testing](#15-alert-testing)
16. [AI Sector Contagion Monitor](#16-ai-sector-contagion-monitor)
17. [Market Trap & Recovery Monitor](#17-market-trap--recovery-monitor)
18. [Market Regime (HMM) and VIX Percentile](#19-market-regime-hmm-and-vix-percentile)
19. [Accounts](#19-accounts)
24. [Markets](#24-markets)
25. [Glossary Learning](#25-glossary-learning)
26. [Pairs Spread Monitor](#26-pairs-spread-monitor)
27. [Pattern Detection](#27-pattern-detection)
31. [Sector-Relative Momentum](#31-sector-relative-momentum)
33. [MCP Server](#33-mcp-server)

---

## 1. Response Conventions

### Success response

```json
{
  "status": "success",
  "message": "Human-readable description of what happened."
}
```

### Error response

```json
{
  "status": "error",
  "message": "Description of what went wrong."
}
```

### Background task response

Trigger endpoints queue heavy work (ML training, data scans, etc.) as background tasks and return immediately. The actual work runs asynchronously — check **System Notifications** for progress updates.

```json
{
  "status": "success",
  "message": "Task initiated in the background. Check System Notifications for progress."
}
```

### Job already running

Every endpoint that queues a job's run on demand (`run_manual_job`: the Settings **Run Now** buttons and the tool pages' scan, backfill, regime and ETF predictor buttons) refuses the request with `409` while that job id is already running, whether the running instance was started by the scheduler or by an earlier click. Nothing is queued:

```json
{
  "status": "busy",
  "message": "Daily Quant Screener (Portfolio & Watchlist) is already running. Wait for it to finish, then try again."
}
```

While a backup restore is running (`POST /api/backup/restore`) the same refusal is answered for every such endpoint with `message: "A backup restore is in progress. Wait for it to finish, then try again."`, whichever job it would start. The name in `message` is the job's canonical `scheduling.scheduler_manifest.JOB_GRAPH` label. Endpoints that share one job id block each other: `POST /api/trigger-universe-update` and `POST /api/trigger-universe-quant-scan` (`universe_routine_job`), `POST /api/macro/init-pipeline` and `POST /api/macro/run-pipeline` (`macro_calendar_job`). A scheduled firing is not blocked by a manual run (APScheduler's `max_instances=1` still covers scheduled vs. scheduled). The guard is `api.deps.job_busy_response()`, backed by `scheduling.scheduler_engine.is_job_running()`; `_run_tracked_job` also drops a manual run that loses a race between the check and the task start. The guard is released in a `finally`, so a failed job never stays "running"; a job that hangs keeps blocking manual triggers until the service restarts. Four triggers have no scheduled job of their own and use a `non_job` manifest id: `POST /api/pairs-spread/run-universe` (`pairs_spread_universe_source`), `POST /api/pattern-detection/backfill` (`pattern_detection_backfill_source`), `POST /api/market-regime/run` (`market_regime_hmm_source`) and `POST /api/universe/import/server` (`universe_csv_import_source`). The ETF predictor routes use the predictor's own scheduled ids: `POST /api/etf-predictors/{id}/run` is guarded by `etf_predictor_{id}_pre_job` and `POST /api/etf-predictors/{id}/fill-actuals` by `etf_predictor_{id}_post_job`, so a click is refused while that predictor's scheduled run is in progress; the 404 for an unknown config is answered before the busy check. A run of any of these is written to `scheduler_run_history` (`trigger_source: manual`) and shows in the Active Jobs panel.

### Request input limits

Request models in `api/routes_accounts.py`, `api/routes_pension.py`, `api/routes.py`, `api/routes_backtester.py` and the `POST /api/settings` schema in `api/routes_system.py` that carry a float inherit `api.deps.FiniteModel` (`allow_inf_nan=False`): `Infinity`, `-Infinity`, `NaN` and a number that overflows to infinity (`1e999`) are rejected with `422`, so a non-finite price, quantity or limit can never be stored. The size limits below live in `constants.py`; an over-limit request is refused whole, never truncated:

| Limit | Value | Where |
|---|---|---|
| Transactions CSV upload | 2 MB (`413`), 5,000 data rows, 200 unique tickers (`422`) | `POST /api/accounts/{id}/import-csv`, `/import-csv/preview`, `/import-csv/apply` (the same cap applies to the file; `decisions` holds at most 5,000 entries) |
| Price-history CSV body | 500,000 characters, 10,000 rows (`422`) | `POST /api/accounts/{id}/price-history/import-csv` |
| Option legs | 20 | `POST /api/options/payoff` |
| ETF constituents | 50 | `POST /api/etf-predictors`, `PUT /api/etf-predictors/{id}`, `POST /api/etf-predictors/validate` |
| MCP Talk message | `message` at most 32,000 characters (`MCP_TALK_MESSAGE_MAX_CHARS`; an error answer from the tool, not an HTTP status) | `send_talk_message` over `/mcp` |
| Freetrade listing mapping | `symbol` and `ticker` at most 32 characters (`FREETRADE_SYMBOL_MAX_CHARS`); `country` two capital letters (`422`) | `POST /api/universe/freetrade-mapping` |
| Strategy Backtester stamp duty lookup | `ticker` at most 20 characters and a valid ticker symbol (`422`) | `GET /api/strategy-backtester/stamp-duty` |
| Strategy Backtester stamp duty answer | `ticker` 1 to 20 characters (set on the request model) and a valid ticker symbol (`422`) | `POST /api/strategy-backtester/stamp-duty` |
| Market pulse tickers | `tickers` at most 2,000 entries (`MARKET_PULSE_MAX_TICKERS`) of at most 100 characters each (`TICKER_SEARCH_MAX_CHARS`) (`422`) | `POST /api/market-pulse` |
| Ticker search text | `q` at most 100 characters (`TICKER_SEARCH_MAX_CHARS`, `422`) | `GET /api/ticker-search`, `GET /api/ticker-quick-search` |
| Data source API key | `api_key` at most 200 printable characters without spaces (`DATA_SOURCE_API_KEY_MAX_CHARS`, `422`) | `POST /api/data-sources/{source}/api-key` |
| Yahoo sign-in cookies | `cookie_t` and `cookie_y` at most 2,000 printable characters each, without spaces or semicolons (`YAHOO_COOKIE_MAX_CHARS`, `422`); one without the other is `400` | `POST /api/data-sources/yahoo-sign-in` |
| Data Source Check log filter | `ticker` and `field` 1 to 64 characters (`DATA_SOURCE_CHECK_FILTER_MAX_CHARS`); `source` one of `yahoo`, `lsedata`, `finviz`; `verdict` one of `agree`, `disagree`, `not_compared`; `run_id` at least 1 (`422`) | `GET /api/data-sources/check/log` |
| Account scope | `account_id` at most 64 characters (`ACCOUNT_SCOPE_MAX_CHARS`, `422`) | `POST /api/monte-carlo/run` |
| Account name | 100 characters (`422`) | `POST /api/accounts`, `PUT /api/accounts/{id}` |
| Saved Views | 20 per page; name 100 characters; 50 filter conditions; filter `key`/`operator` 64 and `value`/`value2` 200 characters | `POST /api/ui-preferences/views` |
| Investment policy text | 50,000 characters (`INVESTMENT_POLICY_MAX_CHARS`, `422`); the MCP Server refuses a longer file on disk too | `PUT /api/investment-policy` |
| MCP Position Target price | `low_limit` / `high_limit` of the MCP tool `change_position_target`: above 0 and at most 10,000,000 (`MCP_TARGET_PRICE_MAX`), in the ticker's quote currency; refused otherwise | `/mcp` |
| MCP Dash Menu text | `MCP_DASH_MENU_TEXT_MAX_CHARS` (4,000) characters (`422`); at most `MCP_DASH_MENU_MAX_ITEMS` (10) questions of at most `MCP_DASH_MENU_QUESTION_MAX_CHARS` (120) characters each, an over-limit line is refused whole (`400`), never cut | `POST /api/mcp-dash-menu` |
| MCP research tickers | `tickers` of the MCP tool `research_tickers`: 1 to 10 tickers per call (the saved `tickers_per_call` limit, 0 to 10, applies; an error answer from the tool, not an HTTP status); `MCP_RESEARCH_LIMITS` `tickers_per_hour` 0 to 60, `tickers_per_day` 0 to 200 | `research_tickers` over `/mcp`, `POST /api/mcp-research/limits` |
| MCP find_ticker query | `query` at most `TICKER_SEARCH_MAX_CHARS` characters; at most 10 matches (`MCP_FIND_TICKER_MAX_RESULTS`) | `find_ticker` over `/mcp` |
| MCP Recent Changes rows | 50 rows per response (`MCP_WRITE_CHANGES_ROWS`) | `GET /api/mcp-writes/changes` |
| MCP connection name | 60 characters (`MCP_KEY_NAME_MAX_CHARS`) | `POST /api/mcp-keys`, `POST /api/mcp-keys/{key_id}/name`, `POST /api/mcp-remote/grants/{grant_id}/name`, `POST /api/mcp-remote/requests/{request_id}/approve` |
| MCP problem rows | 200 rows per response (`MCP_PROBLEM_ROWS`); `limit` 1 to 200 (`422`) | `GET /api/mcp-problems` |
| MCP problem resolution | `resolution` at most 500 characters (`MCP_PROBLEM_RESOLUTION_MAX_CHARS`) (`422`) | `POST /api/mcp-problems/{id}/status`, `POST /api/mcp-problems/dismiss` |
| MCP problem bulk dismissal | `ids` 1 to 200 integers (`MCP_PROBLEM_ROWS`), each 1 to 2147483647 (`422`) | `POST /api/mcp-problems/dismiss` |
| MCP report arguments | `observed` and `why` of the MCP tool `report_data_issue`: at most 4000 characters each (`MCP_REPORT_ARG_MAX_CHARS`); `field` at most 64 (`MCP_REPORT_FIELD_MAX_CHARS`); stored clipped to one line | MCP tool `report_data_issue` |
| Timeline schedule overrides | `overrides` at most 4,000 characters (`TIMELINE_OVERRIDES_MAX_CHARS`), a JSON object of job id to `HH:MM` (`422`) | `GET /api/workflow-monitor/timeline` |
| Insider Activity report | `days` 1 to 365 (`INSIDER_ACTIVITY_MAX_DAYS`), `min_value` 0 to 1e12, `txn_type` at most 40 characters of letters and spaces (`422`) | `GET /api/reports/insider-activity` |
| Anomaly alert level | `NOTIFICATIONS.ANOMALY_ALERTS.MIN_PERCENTILE` from 0.5 up to, not including, 1 (`422`) | `POST /api/settings` |
| MCP public host | 253 characters (`MCP_PUBLIC_HOST_MAX_CHARS`); allowed networks 16 (`MCP_REMOTE_CIDRS_MAX`) (`422`) | `POST /api/settings` |
| Column lists | 200 keys per list (the registry holds about 100 per page), key 64 characters | `POST /api/ui-preferences/columns`, a View's `columns`/`column_order` |
| Watchlist column keys | `keys` at most 12,800 characters (`TABLE_COLUMN_KEYS_MAX` x `TABLE_COLUMN_KEY_MAX_CHARS`, `422`) | `GET /api/watchlist/columns` |
| Google News Fetcher settings (`SCHEDULING.GFETCHER`) | `START_TIME` and `END_TIME` `HH:MM` or empty, the end not before the start (see **Schedule times** and **Schedule windows** under `POST /api/settings`); interval 15/20/30/60 min; scopes `portfolio`/`watchlist`/`indexes`; tickers per run 1-50 (`GFETCHER_MAX_TICKERS_PER_RUN`); tickers per Google call 1-20 (`GFETCHER_MAX_TICKERS_PER_CALL`); daily request budget 1-10,000 (`GFETCHER_MAX_REQUESTS_PER_DAY`); minimum gap 3-60 s (`GFETCHER_MIN_DELAY_SECONDS`, `GFETCHER_MAX_DELAY_SECONDS`); articles per ticker 1-30 (`GFETCHER_MAX_PER_TICKER`); retention 1-30 days (`422`) | `POST /api/settings` |
| Finviz News Fetcher settings (`SCHEDULING.FINVIZ_NEWS`) | `ENABLED` boolean; `FREQUENCY` `mon-fri` or `*`; `START_TIME` and `END_TIME` `HH:MM` or empty, the end not before the start (see **Schedule times** and **Schedule windows** under `POST /api/settings`); `INTERVAL_HOURS` one of 1, 2, 3, 4, 6 (`422`) | `POST /api/settings` |
| Sector & Industry Performance settings (`SCHEDULING.SECTOR_PERFORMANCE`) | `ENABLED` boolean; `INTERVAL_MINUTES` one of 15, 30, 60 (`422`) | `POST /api/settings` |
| Intraday scan windows (`SCHEDULING.INTRADAY_SCAN`, `AI_CONTAGION`, `TRAP_MONITORS`) | `START_TIME` and `END_TIME` `HH:MM` or empty, in `USER_TIMEZONE`, the end at least one hour after the start (see **Schedule times** and **Schedule windows** under `POST /api/settings`); `INTERVAL_MINUTES` 1 to 120 (`422`) | `POST /api/settings` |
| Hourly schedule windows (`SCHEDULING.SENTIMENT_ENGINE`, `NEWS_FEED`) | `START_TIME` and `END_TIME` `HH:MM` or empty, in `USER_TIMEZONE`, the end not before the start (see **Schedule times** and **Schedule windows** under `POST /api/settings`); `INTERVAL_HOURS` 1 to 24 (`422`) | `POST /api/settings` |
| Central Bank NLP Alert window (`SCHEDULING.CB_NLP_ALERT`) | `START_TIME` and `END_TIME` `HH:MM` or empty, in `USER_TIMEZONE`, the end not before the start (see **Schedule times** and **Schedule windows** under `POST /api/settings`); `INTERVAL_MINUTES` 1 to 1440 (`422`) | `POST /api/settings` |
| Google News Fetcher publisher domain | 253 characters (`GFETCHER_DOMAIN_MAX_CHARS`), a host name; `policy` one of three values (`422`) | `POST /api/gfetcher/publishers`, `DELETE /api/gfetcher/publishers/{domain}` |

### Ticker format

A stored ticker becomes a file name in the per-ticker engines (`data/historical/{ticker}.parquet`, `data/intraday/`, `data/fundamentals/`, `data/anomaly_models/`), so every route that stores one refuses a ticker that fails `utils.is_valid_ticker()` — 1 to 64 characters from `A-Z`, `a-z`, `0-9` and `^ . = _ -`, the same pattern `utils.safe_ticker_filename()` applies to every path. The route's own upper-casing happens first; a stored lowercase Ghostfolio asset UUID ticker is valid and is never re-cased. A refused ticker returns `422` with a message beginning `ticker must be 1-64 characters…` (`future_ticker …` for the registry field of that name), before any Yahoo lookup:

| Route | Field(s) |
|---|---|
| `POST /api/accounts/{id}/transactions`, `PUT /api/accounts/{id}/transactions/{txn_id}` | `ticker` |
| `POST /api/accounts/{id}/import-csv` | `Ticker` column — the row is skipped with reason "ticker is not a valid ticker symbol", not a request error |
| `POST /api/watchlist/add`, `POST /api/accounts/{id}/watchlist-items` | `ticker` |
| `PUT /api/accounts/{id}/benchmark-config` | each `tickers[].ticker` |
| `POST /api/intraday-monitor/add` | `ticker` |
| `POST /api/markets/registry`, `PUT /api/markets/registry/{ticker}` | `ticker`, `future_ticker` |
| `POST /api/etf-predictors`, `PUT /api/etf-predictors/{id}` | `etf_ticker`, each `constituents[].ticker` |

The database writers (`add_transaction`, `update_transaction`, `add_watchlist_item`, `replace_benchmark_tickers`, `upsert_ticker_registry_row`, `create_etf_predictor_config`, `update_etf_predictor_config`) refuse the same values, so the CSV importer and the internal writers are covered too.

### HTTP status codes used

| Code | Meaning |
|------|---------|
| `200` | Success |
| `400` | Bad request — invalid input |
| `404` | Resource not found |
| `409` | Conflict — `status: "busy"`: the job a trigger endpoint would start is already running, a restore/install is in progress, or (for a restore) a restart is queued, an MCP Server write is in progress or database connections stay open |
| `413` | Upload larger than the route allows (`POST /api/accounts/{id}/import-csv`, `/import-csv/preview`, `/import-csv/apply`) |
| `422` | Validation error — request body failed schema check. The `detail` list carries `loc`, `msg` and `type` only; the rejected value is never echoed back (`main._validation_error_handler`) |
| `500` | Internal server error |
| `502` | Bad gateway — upstream service (e.g. Yahoo Finance) failed |
| `504` | Gateway timeout — upstream service timed out |

---

### Timing response header

`GET /api/accounts/portfolio-totals`, `/list-with-metrics`, `/holdings-list`, `/other-accounts-list`, and `POST /api/intraday-chart/refresh` include `Server-Timing` on completed responses. `app` is handler time in milliseconds; available named stages describe metrics calculation, Yahoo fetch/lock wait, and chart rendering; the Portfolio and Watchlist pages add the SQL, FX, enrichment, row-assembly and template stages listed in `system_architecture.md` (Request latency diagnostics). The header does not affect JSON bodies, authentication, or refresh completion behaviour. The Portfolio, Watchlist, and Stock Detail HTML pages use the same header. The intraday refresh, account summary/holding-limit, Market Pulse/Markets/registry, and system/market-check handlers run blocking database, file, chart, and upstream calls in request workers so an unrelated request can be dispatched while one of them waits.

## 2. Notifications

### `GET /api/notifications/latest`

Returns all system notifications newer than a given ID. Used by the UI to poll for new activity from background jobs.

**Query parameters**

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `last_id` | integer | `0` | Only return notifications with `id` greater than this value. Pass the highest ID you have already seen to receive only new ones. |

**Response**

```json
{
  "status": "success",
  "notifications": [
    {
      "id": 42,
      "type": "Success",
      "text": "Quant scan completed for 87 tickers.",
      "timestamp": "2026-05-29 14:30:00"
    }
  ]
}
```

`type` is a free-text category written by the engine that generated the notification. Common values: `Success`, `Error`, `Warning`, `Info`, `Scheduler`, `HoldingLimit`.

Notifications of type `Info`, `Success`, `Scheduler`, or any type starting with `MCP ` (`database.AUTO_READ_MESSAGE_TYPES` plus `database.MCP_MESSAGE_TYPE_PREFIX`, evaluated by `database.is_auto_read()`) are written already marked as read since they don't need operator triage — they never appear in this endpoint's response (which filters on `is_read = 0`) and never increment the navbar unread badge, but they still appear on the `/notifications` page itself.

---

### `POST /api/notifications/mark-read`

Marks all unread notifications as read.

**Request body:** none

**Response**

```json
{
  "status": "success",
  "message": "All notifications marked as read."
}
```

---

### `POST /api/notifications/purge`

Permanently deletes **all** notifications from the database. Cannot be undone.

**Request body:** none

**Response**

```json
{
  "status": "success",
  "message": "All notifications purged successfully."
}
```

---

## 3. Portfolio & Watchlist

### `POST /api/update`

Runs the Quantamental Analysis Engine asynchronously.

Pipeline steps: market baselines, then daily and intraday prices and fundamentals dumps for the nightly set (Portfolio, Watchlist, Accounts, Markets) → macro threat and market regime → Quant Scan of the nightly set → ETF holdings cache → universe price-history download → fundamentals refresh of the due dumps → Quant Scan of the universe-history pool → market caps of all universe stocks. The three steps before the market caps (universe price-history download, fundamentals refresh, universe Quant Scan) run in a child process (see "Training runs in a child process" in `ML_MODEL_DOCUMENTATION.md`); the other steps run in the web process.

**Request body:** none  
**Response:** standard background task response

---

### `POST /api/sync-ghostfolio`

Pulls the latest holdings from Ghostfolio and refreshes the local portfolio state. Requires Ghostfolio credentials in settings.

TLS certificates are always verified when `GHOSTFOLIO_URL` is `https://`; this covers the sync, the account discovery and the X-ray client. A plain `http://` LAN URL is unaffected. An instance served with a self-signed or private-CA certificate needs `REQUESTS_CA_BUNDLE` (a path to that CA's PEM file) in the app's environment, for example in `.env`.

**Request body:** none  
**Response:** standard background task response

---

### `POST /api/ghostfolio/discover`

Authenticates with Ghostfolio and discovers all available portfolio accounts. Saves discovered accounts to config and reloads the scheduler.

**Request body:** none

**Response (success)**

```json
{
  "status": "success",
  "message": "Successfully discovered 3 active accounts."
}
```

**Response (failure)**

```json
{
  "status": "error",
  "message": "Failed to authenticate with Ghostfolio."
}
```

---

### `POST /api/watchlist/add`

Adds a ticker to the native Watchlist account (the star toggle on `/stock/{ticker}` calls this, as does the "+ Add Ticker" button on `/watchlist` itself). Resolves company name/currency/quote type via Yahoo and exchange via `time_engine.ticker_exchange()` before inserting into `watchlist_items`. Re-adding an already-watched ticker is a no-op. If the ticker has no existing `asset_profiles` row, also queues a background profile update (`universe.profile_engine.update_single_profile`) and price-history fetch (`data_engine.fetch_and_save_single_ticker`) so it doesn't sit unpriced until the next nightly scan.

On the Watchlist page, a user can choose a company-name search result or submit a known ticker symbol directly from the Add Ticker modal. Direct symbol entry remains available when Yahoo search returns no matches.

**Request body**

```json
{
  "ticker": "AAPL"
}
```

**Response (success)**

```json
{ "status": "success" }
```

**Response (failure)**

```json
{
  "status": "error",
  "message": "Failed to add to watchlist."
}
```

---

### `POST /api/watchlist/remove`

Removes a ticker from the native Watchlist account (the star toggle on `/stock/{ticker}` calls this).

**Request body**

```json
{
  "ticker": "AAPL"
}
```

**Response (success)**

```json
{ "status": "success" }
```

---

### `GET /api/ticker-quick-search?q=`

Instant ticker search over the dashboard's own data, used by the navbar Search box (shown on every non-embed page). Matches the ticker (anywhere in it) or a word start in the company name against Portfolio, Watchlist and the market universe (`stock_signals` rows included) using the local database only; no Yahoo call is made. An exact ticker match is always on top; ticker and company-name prefix matches come next and other matches come last, each group listing Portfolio, then Watchlist, then universe tickers. Returns at most `TICKER_QUICK_SEARCH_RESULTS` (8) results. Session auth; limited to 120 requests per minute. `q` is required and at most `TICKER_SEARCH_MAX_CHARS` (100) characters; a blank or longer value is `422`.

**Response**

```json
{
  "status": "success",
  "results": [
    { "ticker": "AAPL", "company_name": "Apple Inc.", "quote_type": "EQUITY", "scope": "Portfolio" }
  ]
}
```

`scope` is `"Portfolio"`, `"Watchlist"` or `"Universe"`.

---

### `GET /api/ticker-search?q=`

Company-name or ticker autocomplete (wraps `yfinance.Search`), used by the "+ Add Ticker" modal on the Watchlist account's detail page and, after the local matches of `GET /api/ticker-quick-search`, by the navbar Search box. Cached 1 hour per query. `q` is at most `TICKER_SEARCH_MAX_CHARS` (100) characters; a longer value is `422`.

**Response**

```json
{
  "status": "success",
  "results": [
    { "ticker": "AAPL", "company_name": "Apple Inc.", "quote_type": "EQUITY", "scope": "Portfolio" }
  ]
}
```

`scope` is `"Portfolio"`, `"Watchlist"` or `"Universe"` when the dashboard tracks the ticker, and `null` when it does not (the navbar shows **Not tracked**).

---

### `GET /api/accounts/{account_id}/watchlist-items`

Lists every ticker on the given Watchlist account. 400 if `account_id` is not a Watchlist-type account.

**Response**

```json
{
  "status": "success",
  "items": [
    { "id": 1, "account_id": 3, "ticker": "AAPL", "company_name": "Apple Inc.", "currency": "USD", "quote_type": "EQUITY", "exchange": "NYSE", "added_at": "2026-06-27 12:00:00" }
  ]
}
```

---

### `POST /api/accounts/{account_id}/watchlist-items`

Adds a ticker to the given Watchlist account via the "+ Add Ticker" modal. Resolves metadata server-side the same way `/api/watchlist/add` does, including the same background Yahoo profile/price-history fetch for a previously-unknown ticker.

**Request body**

```json
{ "ticker": "AAPL" }
```

**Response**

```json
{ "status": "success", "id": 1 }
```

---

### `POST /api/accounts/{account_id}/watchlist-items/bulk-delete`

Deletes the given watchlist item rows (by id) from the Watchlist account — powers the checkbox multi-select delete on the compact management table.

**Request body**

```json
{ "ids": [1, 2, 3] }
```

**Response**

```json
{ "status": "success", "deleted": 3 }
```

---

### `POST /api/trigger-freetrade-sync`

Synchronises the local market universe with Freetrade's public sitemap (country and symbol per instrument; UK Mutual Funds are checked against Yahoo by ISIN, up to `FREETRADE_FUND_CHECKS_PER_RUN` per run). Flags `is_freetrade` for US and UK equities, and for UK funds with an exact Yahoo match, and records the sitemap's EU instruments and UK funds as entries in `freetrade_listings`; it leaves name, subtitle and KIID link untouched. When the sitemap lists fewer covered instruments than `FREETRADE_SITEMAP_MIN_SHARE` (80%) of the currently flagged count, the run fails and changes nothing. Runs asynchronously.

**Request body:** none  
**Response:** standard background task response

---

### `POST /api/trigger-freetrade-enrichment`

Starts Freetrade Data Enrichment now (Settings → Market Universe Pipeline → Freetrade Broker Integration → **Run Enrichment Now**): it fetches up to `SCHEDULING.FREETRADE_SYNC.BATCH_SIZE` due instruments' public Freetrade pages on a background thread. Limited to 10 requests per minute.

**Request body:** none  
**Response:** `{ "status": "success", "message": "..." }`; HTTP 409 (`busy`) while an enrichment run or the Freetrade sync job is running.

---

### `POST /api/ui-preferences/columns`

Persists the Portfolio/Watchlist "Columns" picker's selection — which of that page's core columns are hidden, and which of the optional columns (from `helpers.table_columns_helpers.OPTIONAL_COLUMNS`) are shown, and the full column order. No confirm token required, same as `/api/learn/preference`.

**Request body**

```json
{
  "scope": "portfolio",
  "hidden_core_columns": ["sentiment"],
  "shown_optional_columns": ["trailing_pe", "beta", "market_cap"],
  "column_order": ["ticker", "price", "score", "company_name"]
}
```

`scope` is `"portfolio"` or `"watchlist"` — `400` for any other value. Writes `UI_PREFERENCES.{SCOPE}_HIDDEN_CORE_COLUMNS` / `UI_PREFERENCES.{SCOPE}_SHOWN_OPTIONAL_COLUMNS` in `config.json`, read back by `pages.page_routes_portfolio.portfolio_page()`/`watchlist_page()` on next load to compute each column's initial visibility.

`column_order` is an optional list of stable column keys, stored in `UI_PREFERENCES.{SCOPE}_COLUMN_ORDER`. Ticker is forced first, duplicates and unknown keys are removed, and omitted/new columns are appended in registry order. Omitting this field leaves the saved order unchanged; an empty list resets to registry order. Invalid field types return `422`. Order is independent for each page and includes hidden columns.

```json
{"status": "success"}
```

---

### `POST /api/ui-preferences/views`

Persists the Portfolio/Watchlist "Views" picker's full list of named column presets, each optionally carrying a column order and an Advanced Filter. Full-list replacement (the client sends the entire updated list on every add/rename/delete), same no-confirm-token pattern as `/api/ui-preferences/columns`.

**Request body**

```json
{
  "scope": "portfolio",
  "views": [
    {"name": "Fundamentals & Quality", "columns": ["ticker", "company_name", "price", "score", "trailing_pe", "..."]},
    {"name": "My Custom View", "columns": ["ticker", "price", "rsi"]},
    {"name": "Oversold", "columns": ["ticker", "price", "rsi"], "filter": {"logic": "AND", "conditions": [{"key": "rsi", "operator": "lt", "value": "30"}]}},
    {"name": "Has Target Set", "columns": ["ticker", "low_target", "high_target"], "filter": {"logic": "OR", "conditions": [
      {"key": "low_target", "operator": "not_empty"}, {"key": "high_target", "operator": "not_empty"}
    ]}}
  ]
}
```

`scope` is `"portfolio"` or `"watchlist"` — `400` for any other value. Writes `UI_PREFERENCES.{SCOPE}_VIEWS` in `config.json`. `helpers.table_columns_helpers.resolve_views()` falls back to the 3 built-in default views (`DEFAULT_PORTFOLIO_VIEWS`/`DEFAULT_WATCHLIST_VIEWS`) whenever this key is empty — saving an empty `views` list therefore reverts the picker to the built-in defaults rather than leaving it empty. Applying a view is purely a client-side bulk operation (`column_picker.js`'s `ColumnPicker.applyView()`) that recomputes and saves the same `hidden_core_columns`/`shown_optional_columns` state `/api/ui-preferences/columns` already persists — this endpoint only stores the named presets themselves.

`column_order` is an optional list of column keys on each View, normalized like the columns endpoint. Save Current captures the complete order, including hidden columns. Applying a View restores its order, visibility and filter, and saves the current layout through the columns endpoint. Views without `column_order` use the registry order. The Active badge compares order as well as visibility and filter.

`filter` is optional (`TableFilterSpec | None`, omitted from storage via `model_dump(exclude_none=True)` when absent, so a view saved without a filter round-trips with no `filter` key at all). `TableFilterSpec` is `{"logic": "AND"|"OR" (default "AND"), "conditions": [TableFilterCondition, ...]}` — `422` for any other `logic` value. Each condition is `{"key": <column key>, "operator": <see static/js/advanced_filter.js's OPERATORS table>, "value": <string, optional>, "value2": <string, optional — "between" only>}`. Conditions are not validated against known column keys/operators server-side (same leniency as `columns`) — `static/js/advanced_filter.js` is the source of truth for what's actually offered in the UI. An Advanced Filter built ad hoc (not attached to a saved view) never reaches this endpoint at all — it lives only in that browser's `localStorage`. A saved view or `localStorage` state may hold `filter` as a bare condition list with no wrapper object — `static/js/advanced_filter.js`'s `normalizeFilterSpec()` reads that as an implicit `logic: "AND"`; a save always writes the `{logic, conditions}` shape.

```json
{"status": "success"}
```

---

### `GET /api/watchlist/columns`

Returns the values of optional Watchlist columns, for the cells the Watchlist page sends empty (see `assets/configurable_columns.md`). Requires a session. Limited to 60 requests per minute.

**Query parameters:** `keys` (required), comma-separated optional column keys, for example `?keys=trailing_pe,beta`.

**Response:** one entry per Watchlist ticker, with one cell per requested column.

```json
{
  "status": "success",
  "rows": {
    "AAPL": [
      {"key": "beta", "sort": 1.21, "display": "1.21", "css": "", "na_reason": null, "note": null}
    ]
  }
}
```

`400` if any key is not an optional column the Watchlist offers (this includes core columns, an empty `keys` and a column whose required setting is off). `422` if `keys` is missing or longer than 12,800 characters.

---

## 4. Data Refresh

### `GET /api/price-repair/check`

Checks one stored daily bar against a fresh Yahoo daily fetch without changing data. Query parameters are `ticker` and optional `date` (`YYYY-MM-DD`; omitted means the latest stored bar). The response includes stored and Yahoo OHLCV, adjacent bars, direct SQLite price records, any saved correction, and a file fingerprint required by Repair or Remove. A Yahoo bar whose close is over ten times adjacent closes and has zero volume is marked unusable; use verified historical OHLCV or remove the invalid bar.

### `POST /api/price-repair/repair`

Repairs the checked daily bar. Body: `ticker`, `date`, `fingerprint`, `source` (`yahoo` or `manual`), plus `checked_yahoo_bar` for Yahoo source or `manual_bar` with `Open`, `High`, `Low`, `Close`, `Volume` for manual source. The endpoint rejects a stale fingerprint, invalid OHLCV, a Yahoo bar that changed since Check, and any replacement OHLC prices over ten times the adjacent closes. It updates the daily Parquet bar and the matching `quant_signals` and `score_history` close/volume fields, then reruns the current Stock Detail verdict. The correction is saved in `data/price_repairs.json` and reapplied during future daily downloads. The response's `repair.downstream` reports the follow-up refresh (see Downstream refresh below).

### `POST /api/price-repair/remove`

Removes a checked historical bar when no verified correction is available, provided at least one other bar remains. Body: `ticker`, `date`, `fingerprint`. It removes the date from daily Parquet, `quant_signals`, and `score_history`, and records the date in the saved price overlay so later Yahoo downloads do not restore it. This leaves a visible gap in history. The response's `repair.downstream` reports the follow-up refresh.

**Downstream refresh (repair and remove).** After the bar is written, the technical columns of `quant_signals` (`rsi_14`, `macd*`, `sma_50/200`, `mom_*`, `atr_pct`, `hist_vol_20`, `rel_strength_*`, `volume_surge`, `bullish_cross`) are recomputed for every stored date from the repaired date forward, using the same code as Historical Data Backfill & Sync (`ml.ml_backfill_engine.rebuild_quant_history`). `repair.downstream.history_rows_rebuilt` is the row count, or `null` if the rebuild failed (the repair itself is not rolled back). If the ticker is held or on the Watchlist, the Portfolio X-ray risk cache, Risk Orchestrator scan and account performance cache are then refreshed in the background (`repair.downstream.portfolio_caches` is `queued`, `not_in_scope`, or `unavailable` when a recent refresh failed or the queue is full). `score_history`, `quant_signals.composite_score`/`overall_signal`, `account_value_history*`, ML models and alerts already sent are never rewritten.

### `POST /api/data/refresh-single`

Refreshes one ticker end to end (Stock Detail **Refresh Values**). The route runs `data_engine.refresh_single_ticker(ticker)`, the one shared function for this refresh, in a request worker; unrelated event-loop requests stay free to run. Steps run in this order: Profile, Intraday prices, Daily prices, Fundamentals (the `.info` dump with its 12-month cash flow statement), Quant Scan row (so ML Confidence and Tail Risk work for a brand-new ticker), Signals, FX rate, ML Confidence, Tail Risk (VaR), Sentiment, Live quote (`market_pulse_cache`), News Feed (Yahoo articles for the ticker into `news_articles`; a ticker that is neither held nor watched is stored with `source_list` `market` and shown as General), Analyst estimates (Yahoo's rating counts and quarterly EPS into `analyst_ratings` and `eps_quarters`; skipped for non-equities), Forensic Accounting Scores (fetches annual statements older than 30 days, or 7 days when they end in different fiscal years, then scores) and Reverse DCF (this ticker's row, with sector medians over the whole scope, the same as the nightly run).

Each Yahoo call runs under its on-demand refresh key (`profile:`, `intraday:1d:5m:`, `daily:`, `fundamentals:`, `news:`, `analyst_estimates:`, `forensic:`) through `helpers.cache_refresh_helpers`, so a refresh joins a fetch that is already running instead of fetching twice. `DataEngine.fetch_and_save_data`, which `POST /api/index/refresh` and the background fetch for a new account ticker also use, runs through the same keyed fetch.

The price fetch waits up to `constants.SINGLE_TICKER_REFRESH_WAITS` (2) times `CACHE_REFRESH_AWAIT_TIMEOUT_SECONDS` (30 s). If the fetch is still running, the step reports "still running" and the remaining steps use stored data. No step starts after `SINGLE_TICKER_REFRESH_BUDGET_SECONDS` (75 s), so the request ends inside a 90 s reverse-proxy read timeout; later steps report "time limit reached". A failed step does not stop the others. A blacklisted ticker returns only a skipped Profile step.

The ticker is normalized and checked with `utils.is_valid_ticker` (`422` when invalid) and instruments not sourced from Yahoo are refused with `422`. Limited to 6 requests per minute (`429`). Errors use fixed text.

**Request body**

```json
{
  "ticker": "LLOY.L"
}
```

**Response (success)**

`message` is `Refresh complete.` or `Refresh finished; N step(s) failed.`; `result` is `done`, `skipped` or `failed`, and `reason` explains a skipped or failed step.

```json
{
  "status": "success",
  "message": "Refresh complete.",
  "steps": [
    { "step": "profile", "label": "Profile", "result": "done", "reason": null },
    { "step": "news", "label": "News Feed", "result": "skipped", "reason": "time limit reached" }
  ]
}
```

**Response (failure)**

```json
{
  "status": "error",
  "message": "Data fetch failed."
}
```

The Stock Detail button lists each failed step as `label: reason` in an alert and then reloads the page.

---

### `POST /api/ticker/{ticker}/name-override`

Sets or clears a user-defined display name for the given ticker. The override is shown instead of the system name in the portfolio table, watchlist table, and stock detail page heading. Sending an empty `display_name` deletes the override and restores the system name.

**URL parameters**

| Name | Type | Description |
|------|------|-------------|
| `ticker` | string | Ticker symbol (normalised, e.g. `LLOY.L`) |

**Request body**

```json
{ "display_name": "Lloyds Bank" }
```

Pass `"display_name": ""` to clear an existing override.

**Response (success)**

```json
{ "status": "success" }
```

---

### `POST /api/intraday-chart/refresh`

Checks the shared 5-minute intraday data for one ticker and **awaits** a refresh when it is missing or older than Yahoo's 300-second cache window. Fresh scan-written Parquet or Yahoo cache data is reused without forced eviction. Successful fetches replace the chart Parquet atomically; failed fetches retain the last-good file and browser chart. Concurrent requests for the same ticker share fetch work, and overlapping renders of the same source revision share rendering work.

Stock Detail and Index Detail perform one check on load and on hidden-tab resume, then poll at the configured interval while visible. Hidden tabs pause only their browser chart timer; scheduled scans, Crash & Moonshot Alerts, Market Pulse and Home Assistant refresh contracts are not affected. Stale prices keep the gray styling. The Refresh button uses the awaited data-refresh endpoint.

Clients may supply `revision`, the opaque source revision returned by this endpoint or embedded in the initial page. When the source files, quote currency and display timezone have not changed, the response contains `html: ""`, `revision` and `unchanged: true`; the browser keeps the already-rendered chart and its fullscreen state. Omitting `revision` returns chart HTML after a successful freshness check. There is no force-refresh option.

When no usable refresh can be obtained, the response contains `html: ""` and `refresh_failed: true`. The browser keeps its last chart and shows a gray “Intraday update unavailable” message until a successful check. This does not label old data as fresh. The shared coordinator suppresses repeated failed attempts according to `PERFORMANCE.CACHE_REFRESH_RETRY_SECONDS`.

**Request body**

```json
{ "ticker": "SMGB.L" }
```

**Response**

```json
{ "html": "<plotly chart HTML string>", "revision": "<opaque revision>" }
```

`GET /api/intraday-chart/{ticker}` is a local-only chart read. It performs no upstream refresh and runs its database/file/rendering work in a request worker. Missing/unreadable intraday files return placeholder HTML with `available: false`; the refresh endpoint uses this flag to preserve the browser’s last-good chart.

---

### `GET /api/freshness`

Returns how up-to-date the ML model file and the quant-signal daily bars are, along with CSS state classes for the UI freshness badge. The navbar labels the latter **Quant**; its date is the date of a scanned daily bar, not a live quote timestamp. `prices_date` is the newest day that at least half of the scored New York shares, or half of those of `HOME_EXCHANGE`, have reached (`db.helpers.get_latest_quant_date()`). Only shares with a close price count; other exchanges, `^` indexes, `=X` currencies and `=F` futures do not, so neither a market open while London and New York are shut nor a ticker refreshed alone moves the date past a failed nightly scan.

**Response**

```json
{
  "model_date": "2026-05-25",
  "model_days_ago": 4,
  "model_state": "freshness-warn",
  "prices_date": "2026-05-28",
  "prices_days_ago": 1,
  "prices_state": "freshness-fresh",
  "outage": null
}
```

`outage` is `null` unless a Yahoo Outage is open (`data_sources.outage.summary()`). Then it is `{"since": "<ISO UTC time of Yahoo's last success>", "text": "<sentence for the page strip>"}`; `text` also states how many of the scored US shares have prices from the last session, unless all have. The navbar script shows `text` in a red strip when the page loads.

**State values**

| Value | Meaning |
|-------|---------|
| `freshness-fresh` | Up to date — green badge |
| `freshness-warn` | Getting old — amber badge |
| `freshness-stale` | Out of date — red badge |

Thresholds are defined in `constants.py`:

| Item | Warn after | Stale after |
|------|-----------|-------------|
| ML model | 7 days | 14 days |
| Price data | 3 trading days | 5 trading days |

The ML model age is in calendar days. The price-data state counts only trading days between `prices_date` and today (local date), through `time_engine.trading_days_since()`: a day counts when NYSE or the `HOME_EXCHANGE` held a session (weekends and exchange holidays do not), so the **Quant** badge stays green over a weekend and on the Monday after a Friday bar. `prices_days_ago` is a plain calendar-day count and does not decide the state.

---

## 5. Quant & Market Scans

### `POST /api/trigger-quant-scan`

Runs the full daily quant scan for all portfolio and watchlist tickers:
1. Candlestick patterns and composite score (−100 to +100)
2. RSI, MACD, moving average signals
3. ML ensemble inference (XGBoost + Random Forest)
4. Historical simulation VaR/CVaR tail risk

Runs asynchronously. Results populate `quant_signals` and `stock_signals` tables. When the scan of the current UTC day is already complete, the quant scan step covers only the tickers without a `quant_signals` price row of the last `constants.REPORT_QUANT_MAX_AGE_TRADING_DAYS` (5) trading days, such as those added since; the ML inference and the tail risk scan still run for all of them.

**Request body:** none  
**Response:** standard background task response

---

### `POST /api/trigger-universe-quant-scan`

Runs the Quant Scan step of the Weekend Universe Routine on its own across the entire market universe (4,000+ tickers; the universe list leaves out single gilts, which Freetrade labels "Conventional gilt" and Yahoo does not price), filling `quant_signals`; it runs no ML inference and no tail risk calculation. This is a very long-running job (60+ minutes), tracked as `universe_routine_job`. While it runs it is listed under Active Jobs as "Weekend Universe Routine (Quant Scan step)", so a normal restart is refused until it ends; Force Restart is not held back. Active Jobs shows no average duration for it. A scan that fails is recorded as an error in the run history. A scan that a restart interrupts resumes at startup on the same UTC day from its last ticker.

**Request body:** none  
**Response:** standard background task response

---

### `POST /api/trigger-earnings-scan`

Scans for upcoming earnings events and calculates the implied move and the range of past earnings moves.

**Request body:** none  
**Response:** standard background task response

---

### `POST /api/trigger-sentiment-scan`

Runs the FinBERT NLP sentiment pipeline across all tickers — fetches recent news headlines and scores each one on a scale from -1.0 (panic) to +1.0 (euphoria). Headlines come from Yahoo Finance together with the stored Finviz News Fetcher headlines that name the ticker and that Yahoo does not carry (the Finviz headlines alone when Yahoo's call fails); when neither has a headline, the ticker's stored Google News Fetcher articles that name it are scored instead. Headlines older than `SCHEDULING.SENTIMENT_ENGINE.MAX_NEWS_AGE_DAYS` are ignored. A ticker no source can score keeps its previous score if fetching or scoring failed, and otherwise gets no score (`NULL`).

**Request body:** none  
**Response:** standard background task response

---

### `GET /api/screener-data`

Returns the latest quantitative signal snapshot for all tickers that have both `quant_signals` data and a `market_universe` entry.

Respects `FREETRADE_ONLY_MODE` setting — if enabled, only Freetrade-eligible tickers are returned.

`sentiment_score` is the most recent FinBERT score scored within `SCHEDULING.SENTIMENT_ENGINE.MAX_NEWS_AGE_DAYS` (default 3 days); `null` when the ticker has no score from that window.

`var_95` and `cvar_95` come from the ticker's latest row with a VaR, at most `constants.VAR_MAX_AGE_DAYS` (14) days old; `null` when it has none. Universe-only tickers get a VaR once a week, from the Universe Deep Sync Pipeline, so their figure can be older than the row's `date`.

`ml_confidence_score` is the latest row's score, `null` when it was scored more than `ML_FEATURE_MAX_AGE_TRADING_DAYS` trading days ago (`db.helpers.ml_fresh_since()`).

`next_earnings_date` is the `stock_signals` date when it is today (UTC) or later, otherwise `null` (a stored past date is the last report), and `earnings_days` (days until that date) is `null` with it.

`implied_fcf_cagr` and `expectation_gap` are the Reverse DCF's implied free cash flow growth and its difference from the company's growth over the last 4 to 5 years of statements, as fractions (0.15 = 15%); each is `null` when the ticker has no computed Reverse DCF.

`market_cap` is the company value in `market_cap_currency` (major unit: `GBP` for a `GBp` quote; it can differ from `currency`), refreshed nightly for all stocks; both are `null` when not stored.

**Response**

```json
{
  "data": [
    {
      "ticker": "AAPL",
      "company_name": "Apple Inc.",
      "sector": "Technology",
      "exchange": "NASDAQ",
      "currency": "USD",
      "date": "2026-05-28",
      "close_price": 189.45,
      "volume": 54320000,
      "rsi_14": 58.3,
      "macd_hist": 0.72,
      "sma_50": 182.10,
      "sma_200": 175.60,
      "volume_surge": false,
      "bullish_cross": true,
      "ml_confidence_score": 67.5,
      "var_95": 0.024,
      "cvar_95": 0.031,
      "atr_pct": 0.018,
      "sentiment_score": 0.42,
      "composite_score": 55,
      "market_cap": 2900000000000,
      "market_cap_currency": "USD",
      "implied_fcf_cagr": 0.082,
      "expectation_gap": -0.014,
      "is_freetrade": 1,
      "quote_type": "EQUITY"
    }
  ]
}
```

---

## 6. Market Pulse

### `GET /api/market-pulse`

Returns the cached real-time pulse for market indices (S&P 500, FTSE 100, VIX, etc.). Fetches fresh data if the cache is stale.

**Response**

```json
{
  "status": "success",
  "data": [
    {
      "ticker": "^GSPC",
      "name": "S&P 500",
      "price": 5287.42,
      "change_pts": 12.55,
      "change_pct": 0.24,
      "is_positive": true,
      "last_updated": 1748520600.0
    }
  ]
}
```

---

### `POST /api/market-pulse`

Fetches live pulse data for a custom list of tickers and caches the results. Returns cached data immediately and refreshes stale items in the background. A request that names tickers counts as use of the Live Price Stream, which on demand opens it or keeps it open.

**Request body**

```json
{
  "tickers": ["AAPL", "MSFT", "^GSPC"],
  "period_anchors": false
}
```

`tickers` holds at most 2,000 entries of at most 100 characters each, else `422` (see "Request input limits").

`period_anchors` (optional, default `false`; the Portfolio and Watchlist pages send `true`) adds the reference closes of the Change Period buttons to every item of `assets` whose quote is not stale: `"period_anchors": {"5d": 198.4, "1m": 190.1, "6m": null, "ytd": 171.2, "1y": 165.0}`, in the ticker's quote currency, `null` where that close is not stored. `5d` is counted back from the session the returned price is from (told by the time of the quote where there is one, so an unchanged price still counts as the new session's), so the page's change stays five sessions long when a new session starts, and is `null` when a fund price fits no stored close; the calendar periods are counted back from the current UTC date. A stale quote carries no `period_anchors`, and asking for them never queues a history download.

**Response**

```json
{
  "status": "success",
  "data": {
    "indexes": [ ... ],
    "assets": [ ... ]
  }
}
```

Each item contains: `ticker`, `name`, `price`, `change_pts`, `change_pct`, `is_positive`, `last_updated`, `is_stale`, `invert_color`, `asset_type`, `is_pulse_mobile`, `currency` (the last four sourced from `market_ticker_registry` — see §24 Markets), plus `extended_price`/`extended_change_pts`/`extended_change_pct`/`extended_session` (`"pre"`/`"post"`/`null`). `quote_time` is the UTC epoch time the exchange made `price`, `null` when it is not known; for a nightly price it is `stock_signals.price_time`. `quote_source_label` is `null` for a Yahoo price and for a Live Price Stream price, and the source's display name when the price comes from another source (`"Finviz"`, or for a UK 10Y Gilt stored close `"LSE Data"` or `"Bank of England"`); Portfolio, Stock Detail, Market Pulse and the Markets page show it as a badge beside the price. A failed Yahoo fetch leaves the stored price and its `last_updated` untouched, so `is_stale` shows it. `change_pts` and `change_pct` are `null` when the change is unknown (for example a streamed price stored without a known last close), or was fetched before the ticker's last completed session opened (not judged for registry tiles, mutual funds, FX, futures and rates); `is_positive` is `null` when the direction is unknown, as for the UK 10Y Gilt or a streamed price without a change. `price`/`change_pts`/`change_pct` are always the regular-session (closing) price/change, never an extended-hours tick: Yahoo's own `regularMarketPrice`/`regularMarketChange*` fields, or a newer Live Price Stream price with the change taken against the previous close. The `extended_*` fields are populated only when Yahoo's own `marketState` says a pre-market or after-hours session is genuinely active for that ticker (`markets.market_pulse_write.fetch_and_save_pulse()`/`yahoo_engine.get_quote_snapshot()`); they are for display only (the Portfolio page's "Show After Market Data" toggle, and the Stock Detail page's always-shown Pre-Market/After Hours line) and are never used in any P&L, totals, or Home Assistant calculation.

Which tickers appear is controlled by `UI_PREFERENCES.MARKET_PULSE_DYNAMIC` (Settings → Markets & Market Pulse): `false` returns the `is_pulse_tile=1` registry rows in `pulse_sort_order`; `true` (default) mirrors the Markets page's own dynamic region ordering (`markets.markets_engine.select_pulse_tickers()`). Both modes are capped by `MARKET_PULSE_DESKTOP_COUNT`/`MARKET_PULSE_MOBILE_COUNT`.

---

### `GET /api/live-prices/{ticker}/stream`

The Server-Sent Events feed of a Stock Detail live view, fed by the Live Price Stream. It needs a session login and is limited to 30 requests per minute. An open view gives its ticker a streaming slot ahead of every other ticker.

**Media type:** `text/event-stream`

| Event | Data |
|---|---|
| `start` | `{ "bars": [[epoch, open, high, low, close], ...], "ticks": [[epoch, price, session], ...], "utc_offset": 3600, "bar_seconds": 300 }`: today's 5-minute bars, the ticks held in memory, and the display timezone's offset from UTC in seconds |
| `ticks` | `{ "ticks": [[epoch, price, session], ...] }`: at most one tick per second; a second already sent comes again when its price changes. `session` is `"pre"`, `"regular"` or `"post"` |
| `unavailable` | `{ "reason": "..." }`: a fixed sentence, after which the stream ends. Causes: LSE Data is off, the ticker is not streamed, the market is closed, the vendor is refusing the connection, every slot is in use, too many views are open, or the ticker's stream did not open within 25 seconds (a refused connection or subscription) |

A ticker no connection covers gets the `unavailable` event, not an error status. At most 20 views are open at once. A `: keep-alive` comment is sent after 15 seconds without ticks. The stream ends after 5 minutes and the browser reconnects, which brings the newest 5-minute bars. US pre-market and after-hours ticks are sent here and are never stored.

---

## 7. Reports

All report endpoints return a `data` array. An empty array means the screen found no matches. A failed database query answers `500` with the fixed `{"status": "error", "message": ...}` body and no `data` key, so a page shows its error row and never an empty screen. Each endpoint backs its own standalone page (see `assets/reports_page.md`) rather than a single combined `/market-reports` page.

### `GET /api/reports/quality-compounders`

Stocks with strong ROE, low debt, consistent revenue growth, and momentum — intended for long-term buy-and-hold selection.

### `GET /api/reports/quality-on-sale`

Quality stocks (high ROE, low debt) trading at a discount — value investing screener.

### `GET /api/reports/garp-tenbaggers`

Growth-at-reasonable-price candidates with high growth rates but still-affordable valuations (PEG < threshold).

### `GET /api/reports/sectors`

Sector trend analysis: average composite score and momentum broken down by GICS sector.

### `GET /api/reports/mean-reversion`

Oversold setups: stocks with RSI below the configured maximum (default: `MR_MAX_RSI` in settings) that are oversold. A bounce may follow, but not always.

### `GET /api/reports/leaders`

Relative Strength Leaders: stocks above their 50-day average, ranked by RSI then MACD histogram. Funds, thin or penny stocks and unadjusted reverse splits are left out (see `assets/reports_page.md`).

### `GET /api/reports/dividends`

Dividend harvest setups: stocks with yield above `DIV_MIN_YIELD` and composite score above `DIV_MIN_SCORE` (both configurable in settings) whose stored ex-dividend date is today (UTC) or later, soonest first.

### `GET /api/reports/insider-activity`

Session cookie required; limited to 30 requests per minute. Stored Finviz insider trades across the whole US market (`insider_transactions`, source `finviz`) for the Insider Activity page (`/insider-activity`); it never calls Finviz. Query parameters: `days` (whole number 1 to 365, default 7), `min_value` (0 to 1e12 US dollars, default 0; a trade without a value is kept only at 0) and `txn_type` (at most 40 characters, letters and spaces only, for example `Buy`; omitted for every type); an out-of-range or malformed value is `422`.

**Response:** `{ "status": "success", "finviz_enabled": true, "types": ["Buy", "Sale"], "data": [...] }`. `types` lists every trade type stored in the window, whatever the filters. Each `data` row, newest first: `ticker`, `insider`, `role`, `type`, `trade_date`, `price`, `shares`, `value`, `filing_url` (SEC Form 4 link or `null`), `list_name` (`"Portfolio"`, `"Watchlist"` or `null`) and `cluster_insiders` (for a `Buy` that belongs to a cluster buy, the most distinct insiders buying the ticker inside one 7-day window; otherwise `null`; counted over every stored buy, whatever the filters hide). Which types are stored is set by `FINVIZ_INSIDER_FEED`; `finviz_enabled` is `false` while Finviz is switched off.

**Common response shape (all 7 reports)**

```json
{
  "data": [
    {
      "ticker": "MSFT",
      "company_name": "Microsoft Corporation",
      "sector": "Technology",
      "composite_score": 72,
      "overall_signal": "HIGH TECHNICAL SCORE",
      "rsi_14": 61.2,
      "current_price": 415.80,
      "dividend_yield": 0.0072,
      "roe": 0.38,
      "revenue_growth": 0.17
    }
  ]
}
```

Field availability varies by report type.

---

## 8. Machine Learning (ML)

The ML pipeline uses an XGBoost + Random Forest ensemble, calibrated per exchange from each ticker's rank among its exchange's tickers on the date, trained on 2 years of historical daily features. It predicts whether a stock's return over the next 10 trading days beats the median return of the stocks on the same exchange (the `.L` suffix is LSE, no suffix is NYSE/US), so the label is not a bet on one market beating the other. The model artifact records its training label, and a model trained on another label is rejected like a version mismatch and queued for retraining. The model must be trained before inference can run.

### `POST /api/ml/trigger-backfill`

Rebuilds 2 years of historical feature rows used to train the ML model. Only needs to be run once (or when the feature set changes). Runs asynchronously — may take 30–60 minutes.

**Request body:** none  
**Response:** standard background task response

---

### `POST /api/ml/trigger-training`

Trains the global XGBoost/RF ensemble and its per-exchange Beta calibration using the historical feature backfill (`train_global_ml_model()`, saved to `models/ml_ensemble.joblib`), then trains the Q10/Q50/Q90 quantile regressors (`train_quantile_models()`, saved to `models/quantile_q10.joblib`/`quantile_q50.joblib`/`quantile_q90.joblib`; their test-period accuracy is stored in `price_band_accuracy`) — matching the scheduled `ml_training_job`'s two-step behavior via `bg_execute_ml_training()`. The two steps run in two child processes one after the other (`job_process.run_ml_training_children()`), so an out-of-memory kill takes down a child and not the web server, and the quantile step runs even when the classifier step fails; a failed or killed child is reported as a `Global Model Training (Walk-Forward) failed: ...` Error notification. Runs asynchronously — may take 10–30 minutes.

**Request body:** none  
**Response:** standard background task response

---

### `POST /api/ml/trigger-inference`

Runs daily ML inference on the scored set (`db.helpers.get_ml_inference_tickers()`: every `market_universe` ticker plus every Portfolio and Watchlist ticker, or the nightly fetch set when the universe is empty): first refreshes every ticker's latest indicator row from the local Parquet history (`run_daily_quant_scan(..., scan_type='universe_refresh', read_only=True)`), then writes `ml_confidence_score`, `ml_raw_score` and `ml_scored_at` (`update_daily_ml_predictions()`, which raises the stale-features warning for unscored Portfolio/Watchlist tickers) and the 10-Day Price Range (`price_q10`/`price_q90`, plus the stored-only `price_q50`) with `quantile_scored_at` (`score_quantile_predictions()`) — matching the scheduled `ml_inference_job` via `bg_execute_ml_inference()`. A run that gives no ticker a score ends with an Error job status, unless every ticker has too few daily bars. Only the scheduled job copies scores into `ml_score_log`; its next run copies those made by this route. Runs asynchronously.

**Request body:** none  
**Response:** standard background task response

---

## 9. Macro Economy

The macro engine combines FRED API data (US M2, jobless claims, yield spreads) with UK economic indicators, and keeps the economic calendar with its release history.

### `POST /api/macro/init-pipeline`

Full one-time initialisation sequence:
1. Sync the calendar from the external feed, fill the actuals of released events and, once, add the past releases for the release history (while LSE Data is on)
2. Fetch all macro indicators from FRED and UK data sources
3. Compute the US and UK yield threat levels and the Macro Regime label
4. Run the Price HMM and the VIX Percentile

`POST /api/macro/run-pipeline` (the Settings "Run Now" button) runs the same steps.

Only needs to be run once. Runs asynchronously and may take several minutes.

**Request body:** none  
**Response:** standard background task response

---

### `GET /api/macro-conditions`

Single-call snapshot of sovereign-yield threat levels, US Treasury auction demand, and the CNN
Fear & Greed Index — serves the Home Assistant integration's "Market Health" device, but usable
by any caller. Threat levels are returned as the raw `GREEN`/`YELLOW`/`RED` values already used
throughout the app (same convention as `GET /api/macro-regime-allocation`); a Low/Elevated/High
presentation mapping is left to the caller. `treasury_auction.healthy` reuses the same "any of the
last 6 auctions in the past 30 days flagged weak?" window as the `/market-sentiment` page's own
banner (`db.database.get_auction_summary()`) — `null` when there are no auctions in that window (not
`true`, which would misleadingly claim "healthy" when there's simply no data to judge). `fear_greed`
is the newest day stored in `fear_greed_history` (`news.sentiment_engine.get_latest_fear_greed()`), so it
survives a restart; `as_of` is that CNN date. It is `null` only until the first CNN fetch has been stored.
Every CNN fetch (the `/market-sentiment` chart refresh and the Market Sentiment (Fear & Greed) job)
upserts the daily series up to the last NYSE session that has opened. A request starts the chart refresh when its cache is older than
`constants.SENTIMENT_VISUAL_CACHE_TTL_SECONDS` (one hour), which makes one live Fear & Greed request
per run; a failed fetch leaves the stored rows untouched, so the next request retries.

`tyx_close`, `dxy_close` and `gbpusd_close` are `null` when the nightly macro fetch returned nothing
for them, `uk_gilt_close`, `uk_yield_velocity` and `uk_threat_level` are `null` when FT's live gilt
yield could not be read, and `uk_yield_velocity` and `uk_threat_level` are also `null` while no FT yield is
stored 4 to 10 days back (the writer stores `NULL`, never `0.0` or a Treasury-based substitute). Treat
`null` as unavailable.

**Response:**
```json
{
  "status": "success",
  "as_of": "2026-07-01",
  "us_threat_level": "YELLOW",
  "uk_threat_level": "GREEN",
  "us_yield_velocity": 18.5,
  "uk_yield_velocity": 4.2,
  "tyx_close": 4.55,
  "tnx_close": 4.30,
  "uk_gilt_close": 4.10,
  "dxy_close": 104.2,
  "gbpusd_close": 1.27,
  "treasury_auction": {
    "healthy": false,
    "recent": [
      {"maturity_label": "10Y", "auction_date": "2026-07-01", "bid_to_cover": 2.45, "tail_bp": 1.2, "alert_fired": 1}
    ]
  },
  "fear_greed": {"value": 62.0, "label": "Greed", "as_of": "2026-06-30"}
}
```

---

### `POST /api/macro/run-pipeline`

Standard macro update (after initialisation is complete):
1. Sync macro calendar events, fill the actuals of released events and, once, add the past releases for the release history (while LSE Data is on)
2. Refresh FRED and UK macro indicators
3. Compute the US and UK yield threat levels and the Macro Regime label
4. Run the Price HMM and the VIX Percentile

**Request body:** none  
**Response:** standard background task response

---

## 10. Market Universe

The market universe is a catalogue of 4,000+ tickers (S&P 500, FTSE 100, Freetrade securities) used as the target list for universe-wide scans.

### `GET /api/universe/freetrade-enrichment-status`

Returns the Freetrade Data Enrichment queue breakdown, whether a run is going and the last run. An instrument is due when it was never enriched or was enriched more than `refresh_days` ago.

```json
{
  "status": "success",
  "breakdown": {
    "eligible_count": 3900,
    "enriched_count": 3600,
    "stale_count": 120,
    "pending_count": 420,
    "refreshed_24h_count": 300,
    "batch_size": 300,
    "runs_to_clear": 2,
    "days_to_clear": 2,
    "refresh_days": 90
  },
  "running": false,
  "last_run": { "display": "..." }
}
```

The breakdown also carries `page_missing_count` (pages not fetched again until `page_missing_retry_days` have passed), `page_missing_retry_days` and the Freetrade listing counts (EU instruments and UK funds) `listing_pending_count`, `listing_resolved_count`, `listing_unresolved_count` and `listing_manual_count`.

---

### `GET /api/universe/freetrade-listings`

Returns the EU Freetrade instruments and UK funds (country `GB`, symbol = ISIN) that have no automatic Yahoo match (`unresolved`) or were mapped by hand (`manual`), with the counts per status, for Settings → Freetrade Broker Integration → **EU instruments and UK funds to map**.

```json
{
  "status": "success",
  "listings": [
    { "country": "FI", "symbol": "KESKOBh", "status": "unresolved", "ticker": null, "isin": "FI0009000202", "venue": "Nasdaq Helsinki", "currency": "EUR", "company_name": "Kesko", "reason": "...", "checked_at": "..." }
  ],
  "counts": { "pending": 0, "resolved": 700, "unresolved": 70, "manual": 9, "page_missing": 0 }
}
```

---

### `POST /api/universe/freetrade-mapping`

Maps one EU Freetrade instrument or UK fund to a Yahoo ticker by hand, or clears the mapping. Limited to 20 requests per minute. Body `{ "country": "FI", "symbol": "KESKBh", "ticker": "KESKOB.HE" }`: `country` is two capital letters, `symbol` is the sitemap symbol, `ticker` is optional. The ticker must be on a covered EU venue (a `.L` ticker for a UK fund, with a sterling quote), have a Yahoo quote and match the page currency; it is then flagged as tradable and the entry's status becomes `manual`. A `null` or empty `ticker` clears a manual mapping and returns the entry to automatic matching (UK funds at the next Freetrade sync).

**Response:** `{ "status": "success", "message": "...", "country": "FI", "symbol": "KESKBh", "mapping_status": "manual", "ticker": "KESKOB.HE" }`; HTTP 404 when Freetrade lists no such EU instrument, `422` when the ticker must be corrected (the message says why) or an input limit is exceeded (see "Request input limits"), `503` when Yahoo could not be reached.

---

### `GET /api/universe/profiler-status`

Returns the Fundamentals Data Profiler queue breakdown plus the last scheduler run.
The queue counts only tickers the profiler can actually fetch: blacklisted (`data/freetrade_blacklist.json`), synthetic (`TBILL-*`, `PENSION-*`), non-Yahoo registry series and Settings-page Ignored Tickers are excluded and reported as `excluded_count`. `pending_count` is therefore exactly what the next batch draws from. A batch takes Portfolio/Watchlist tickers first, then never-profiled tickers (a NULL `last_verified_date`, which includes profiles stored without a company name), then the oldest `last_verified_date`.
The database reads run in request workers, so a slow status query does not hold up unrelated requests. The endpoint waits for the counts before responding.

**Response**

```json
{
  "status": "success",
  "pending_count": 5285,
  "breakdown": {
    "eligible_count": 9098,
    "profiled_count": 8849,
    "stale_count": 5036,
    "pending_count": 5285,
    "total_profiles": 8898,
    "excluded_count": 43,
    "refreshed_24h_count": 221,
    "batch_size": 250,
    "runs_to_clear": 22,
    "days_to_clear": 22,
    "firewall_active": 0
  },
  "last_run": {
    "display": "2026-10-10 05:04 BST",
    "status": "success",
    "duration_sec": 282.7
  }
}
```

`stale_count` is profiles older than 90 days; `refreshed_24h_count` counts `asset_profiles` rows verified in the last 24 hours; `runs_to_clear` is `ceil(pending_count / batch_size)`; `days_to_clear` is that many runs spread over the scheduled weekdays and is `null` when the profiler schedule is disabled. `last_run.display` is `null` before the first run.

---

### `POST /api/trigger-universe-update`

Refreshes the market universe ticker list — syncs new additions and removals from supported indices. The US Common Stock list comes from Nasdaq's Symbol Directory (`nasdaqlisted.txt`, `otherlisted.txt`): downloaded over HTTPS through `helpers.outbound_fetch_helpers.fetch_body()`, with FTP (30 s timeout) only as a fallback when HTTPS fails. A listing is stored only when its symbol (after the `.` → `-` step) passes `utils.is_valid_ticker()` and its name is 1–200 characters with no control characters, `<` or `>`; any other row is skipped, logged and counted in the success notification. Rows the directory flags as `Test Issue`, and warrants, units and rights, are never stored.

**Request body:** none  
**Response:** standard background task response

---

### `POST /api/universe/sync-indices`

Scrapes the current S&P 500 and FTSE 100 constituent lists and updates the `market_universe` table.

**Request body:** none  
**Response:** standard background task response

---

### `POST /api/universe/sync-profiler`

Runs the Fundamentals Data Profiler for stale/unprocessed tickers: fetches `.info` payloads from Yahoo Finance and stores them in `asset_profiles`. Processes up to `SCHEDULING.PROFILER_ENGINE.BATCH_SIZE` tickers per run, Portfolio/Watchlist first, then never-profiled, then oldest verification; blacklisted, synthetic and ignored tickers are never picked. A ticker is blacklisted only after 5 consecutive empty Yahoo answers (`Empty call strike N/5` in `app.log`); a failed call neither strikes nor blacklists. Each run first re-applies the blacklist purge (DB rows and the ticker's history/fundamentals files) to blacklisted tickers that other writers re-created, except held, watched, ledger and Markets-registry tickers. The history file of a ticker held in `ml_score_log` or `price_range_log` is moved to `data/delisted_history/` instead of being deleted.

**Request body:** none  
**Response:** standard background task response

---

### `GET /api/universe/blacklist`

Returns the current contents of `data/freetrade_blacklist.json`, sorted. The Settings → Core System & Currencies → Freetrade Blacklist panel renders it.

**Response:**
```json
{ "status": "success", "message": "Blacklist loaded.", "count": 2, "tickers": ["AA.L", "BK"] }
```

---

### `POST /api/universe/blacklist/remove`

Removes tickers from the blacklist file (the Settings → Core System & Currencies → Freetrade Blacklist "Remove" action). Matching ignores case and surrounding whitespace; entries are removed as stored. Nothing is re-fetched: a removed ticker returns on the next universe scrape or nightly pipeline run. Rate limited to 10/minute.

**Request body:** `{ "tickers": ["BK", "FERG.L"] }` (1–200 entries)

**Response (200):** `{ "status": "success", "message": "...", "removed": ["BK", "FERG.L"], "not_found": ["NOPE"] }`
**Response (404):** none of the tickers were on the blacklist (`removed` empty, `not_found` lists them)
**Response (422):** empty or oversized `tickers` list
**Response (500):** the blacklist file could not be written

---

### `POST /api/universe/deep-sync`

Full universe synchronisation pipeline sequencing:
1. Fundamentals profiling
2. Technicals (quant scan)
3. Momentum/volatility/relative-strength backfill
4. ML inference

For the full index universe (FTSE 100 + S&P 500). Estimated runtime: **30–45 minutes**. Respects `FREETRADE_ONLY_MODE` setting.

**Request body:** none  
**Response:** standard background task response

---

### `GET /api/universe/imports/list`

Lists CSV files available to import from the server's `tools/data/imports/` directory.

**Response**

```json
{
  "status": "success",
  "files": ["custom_universe.csv", "lse_smallcap.csv"]
}
```

---

### `POST /api/universe/import/server`

Imports tickers from a CSV file already present on the server into the `market_universe` table. Triggers a quant scan for the imported tickers in the background as job id `universe_csv_import_source` (label "Manual Local File Import"): the run is written to `scheduler_run_history` (`trigger_source: manual`) and shows in the Active Jobs panel. The id is its own, so a running Universe Update, Full Universe Quant Scan or weekend routine does not block it. Rate limited to 10/minute.

**Required CSV columns:** `ticker`, `company_name`, `sector`, `industry`, `currency`, `country`, `exchange`

Surrounding whitespace in a `ticker` cell is stripped (case is kept). A row whose ticker fails `utils.is_valid_ticker()` (1-64 characters from `A-Z a-z 0-9 ^ . = _ -`) is not stored and not scanned; the success `message` then ends with `Skipped N row(s) with an invalid ticker (...)`, and the first 20 skipped values are written to the log. A file with only invalid rows answers `200` with `sideloaded 0 assets`.

**Request body**

```json
{
  "filename": "custom_universe.csv"
}
```

**Response (success)**

```json
{
  "status": "success",
  "message": "Successfully sideloaded 142 assets from 'custom_universe.csv' into the local Market Universe."
}
```

**Error responses**

| Status | Cause |
|--------|-------|
| `400` | File is not a `.csv`, the filename is not a bare name, or a required column is missing |
| `404` | File not found on the server |
| `409` | `{"status": "busy"}` — an earlier import's scan is still running; answered after the filename check and before the file is read, so nothing is written to `market_universe` |
| `429` | Rate limit exceeded (10/minute) |
| `500` | Parser error |

---

## 11. Options

### `GET /api/options/chain/{ticker}`

Fetches the live options chain for a ticker from Yahoo Finance. Returns expiry dates, strike prices and calls and puts with implied volatility. Greeks are not part of this response; they come from `GET /api/options/finviz-chain/{ticker}`.

**Path parameter**

| Parameter | Pattern | Example |
|-----------|---------|---------|
| `ticker` | `^[A-Z0-9.\-\^=]{1,20}$` | `AAPL` |

**Response (success):** `source` is `yahoo` with the chain data (structure follows yfinance format). When Yahoo Finance has no chain for a US ticker and Finviz is switched on in Settings → Data Sources, `source` is `finviz` with empty `expirations` and `chains`: the page then polls `GET /api/options/finviz-chain/{ticker}`. UK and other markets stay Yahoo Finance only.

**Response (failure)**

```json
{
  "error": "No options data available for FAKEXYZ."
}
```

---

### `GET /api/options/finviz-chain/{ticker}?expiry=YYYY-MM-DD`

Rate limit 120/minute. Returns the Finviz options chain and Greeks of a US listing without waiting for Finviz (which is read in the background, 4 seconds between requests, and kept in memory for 15 minutes); the caller polls until `state` is `ready`. `expiry` is optional: omitted, the nearest expiry is loaded first and up to four more follow in the background.

**Path parameter:** `ticker`, same pattern as above.

**Response**

```json
{
  "status": "success",
  "state": "ready",
  "expiry": "2026-12-18",
  "expirations": ["2026-12-18", "2027-01-15"],
  "current_price": 62.4,
  "chain": {
    "calls": [{"strike": 62.5, "lastPrice": 1.1, "bid": 1.05, "ask": 1.15, "volume": 410, "openInterest": 2300, "impliedVolatility": 0.19, "delta": 0.48, "gamma": 0.09, "theta": -0.03, "vega": 0.07}],
    "puts": []
  }
}
```

`state` is `ready`, `loading` (poll again) or `unavailable` (Finviz switched off, not a US listing, or no chain). Row fields are `null` when unknown. `theta` is per day and `vega` per volatility point, both per share.

---

### `POST /api/options/payoff`

Calculates a payoff matrix for a multi-leg options strategy at 500 evenly-spaced price points around the current price.

**Request body**

```json
{
  "current_price": 150.0,
  "legs": [
    {
      "type": "call",
      "strike": 155.0,
      "premium": 3.50,
      "position": "long",
      "quantity": 1
    },
    {
      "type": "put",
      "strike": 145.0,
      "premium": 2.80,
      "position": "long",
      "quantity": 1
    }
  ]
}
```

**Leg fields**

| Field | Type | Values |
|-------|------|--------|
| `type` | string | `call` \| `put` |
| `strike` | float | Strike price |
| `premium` | float | Premium paid/received per share |
| `position` | string | `long` \| `short` |
| `quantity` | integer | Number of contracts (default: `1`) |

**Response**

```json
{
  "prices": [140.0, 140.3, "..."],
  "payoff": [-6.30, -6.30, "..."],
  "breakeven_lower": 138.70,
  "breakeven_upper": 161.30,
  "max_profit": null,
  "max_loss": -6.30
}
```

**Error responses**

| Status | Cause |
|--------|-------|
| `422` | Invalid input (e.g. zero quantity, missing fields, a non-finite number, more than 20 legs) |
| `429` | Rate limit exceeded (60/minute) |

---

## 12. AI Prompt Engine

### `GET /api/ai-prompt/{ticker}`

Compiles a structured, AI-consumable prompt containing the full quantamental context for a ticker: regime classification, technicals, fundamentals, ML confidence, VaR/CVaR, sentiment, and educational notes.

Designed to be pasted directly into an LLM (e.g. Claude or ChatGPT) for AI-assisted investment analysis.

**Path parameter**

| Parameter | Pattern | Example |
|-----------|---------|---------|
| `ticker` | `^[A-Z0-9.\-\^=]{1,20}$` | `TSLA` |

**Query parameters**

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `mode` | string | `Quantamental Deep-Dive` | Analysis mode passed to the prompt engine. |

**Response (success)**

```json
{
  "status": "success",
  "prompt": "## Quantamental Deep-Dive: TSLA\n\n**Market Regime:** Normal..."
}
```

**Response (not found)**

```json
{
  "status": "error",
  "message": "Stock data not found in local database."
}
```

---

### `GET /api/ai-prompt/market-regime`

Compiles an AI-consumable prompt using live Market Regime HMM data: current HMM state, confidence, days in state, VIX and SPY volatility with their date, empirical 3×3 transition matrix and days since the last transition (both from the `price_hmm_states` daily history), and macro threat context.

**Query parameters**

| Parameter | Type | Default | Allowed values |
|-----------|------|---------|----------------|
| `mode` | string | `Plain English Briefing` | `Plain English Briefing`, `What Happens Next?`, `How Should I Position?`, `Red Flags Check` |

**Response (success)**

```json
{ "status": "success", "prompt": "You are a Patient financial educator..." }
```

**Response (bad mode)**

```json
{ "status": "error", "message": "Unrecognised mode: ..." }
```

---

### `GET /api/ai-prompt/market-sentiment/us`

Compiles an AI-consumable prompt using live US market sentiment data: Market Volatility level and yearly rate with their date, VIX, CPI, yield curve, high-yield spread, M2, macro threat, 10/30-year yields, DXY, upcoming USD macro events (soonest first, with release history), and AI sector contagion status.

**Query parameters**

| Parameter | Type | Default | Allowed values |
|-----------|------|---------|----------------|
| `mode` | string | `US Market Health Check` | `US Market Health Check`, `This Week's US Risk Events`, `Recession Radar`, `Inflation & Rate Impact` |

**Response (success)**

```json
{ "status": "success", "prompt": "You are a Senior market strategist..." }
```

---

### `GET /api/ai-prompt/market-sentiment/uk`

Compiles an AI-consumable prompt using live UK market sentiment data: Market Volatility level and yearly rate with their date, FTSE volatility, UK CPI, corporate spread, M4, 10-year gilt yield, GBP/USD, macro threat, and upcoming GBP macro events (soonest first, with release history). The `UK vs US Comparison` mode also includes all US data for side-by-side context.

**Query parameters**

| Parameter | Type | Default | Allowed values |
|-----------|------|---------|----------------|
| `mode` | string | `UK Market Health Check` | `UK Market Health Check`, `This Week's UK Risk Events`, `Pound & Gilt Impact`, `UK vs US Comparison`, `UK Investor in US Exposure` |

**Response (success)**

```json
{ "status": "success", "prompt": "You are a Senior UK market strategist..." }
```

---

## 13. Settings & Configuration

### `POST /api/settings`

Saves application settings. Only fields present in the request body are updated — absent fields are left unchanged (deep merge, not a full replacement).

After saving, the scheduler is reloaded to apply any changed schedule configurations.

Requires a password step-up (see `POST /api/step-up`).

`SettingsConfig` (`api/routes_system.py`) declares `extra: "forbid"` — any field not in its schema is rejected with a 422. Credentials are **not** part of this schema; they are `.env` secrets saved through their own dedicated endpoints and read back at runtime via `os.environ.get(...)`, never through `POST /api/settings`.

A non-finite number (`Infinity`, `-Infinity`, `NaN`, `1e999`) anywhere in the body is rejected with a 422, so it can never be written to `config.json`. Every nested settings model inherits `api.deps.FiniteModel`, and the untyped blocks (`XRAY_TARGETS`, `NOTIFICATION_ROUTING`, `FREETRADE_MAPPINGS.EXCHANGES`, `GHOSTFOLIO_ACCOUNTS.discovered`, `UI_PREFERENCES.*_VIEWS`) are walked by `api.deps.reject_non_finite`.

**Heat Index limits.** `SCHEDULING.RISK_ORCHESTRATOR.THRESHOLDS` takes optional numbers: `PHI_YELLOW` (default 40), `PHI_RED` (75), `VAR_PCT_YELLOW` (2.0), `VAR_PCT_RED` (4.0), `VAR_PCT_INDEX_RED` (3.0), `WEIGHTED_CORR_YELLOW` (0.5), `WEIGHTED_CORR_RED` (0.75), `PORTFOLIO_DRAWDOWN_PCT_YELLOW` (10.0) and `PORTFOLIO_DRAWDOWN_PCT_RED` (20.0) for the Portfolio Heat Index, and `MAX_CORR_YELLOW` (0.5), `MAX_CORR_RED` (0.75), `DRAWDOWN_PCT_YELLOW` (5.0) and `DRAWDOWN_PCT_RED` (10.0) for the per-ticker Risk Contribution tier, whose limits for the Risk Share follow the number of holdings and are not settings (`assets/risk_orchestrator.md`, sections 2 and 3).

**Schedule times.** Every time field (`TIME` and `*_TIME`) of a `SCHEDULING` or `NOTIFICATIONS` block in the settings schema takes `HH:MM` (00:00 to 23:59) or an empty string; anything else is a `422` with the validation `detail`. An empty time is stored as the default of that schedule, and a stored empty or `null` time reads as that default. A `null` in the request body counts as an absent field.

**Schedule windows.** The daily window of `SENTIMENT_ENGINE`, `INTRADAY_SCAN`, `CB_NLP_ALERT`, `AI_CONTAGION`, `TRAP_MONITORS`, `NEWS_FEED`, `GFETCHER` and `FINVIZ_NEWS` is checked as it will be stored (posted values over the stored ones), for the blocks in the request body and only for a job that is switched on; the Crash & Moonshot Alerts job (`INTRADAY_SCAN`) has no switch and is always checked. The end must not be before the start, `INTRADAY_SCAN`, `AI_CONTAGION` and `TRAP_MONITORS` need at least one hour between them, and the scheduler must be able to build a run from the days, times and interval. A refusal writes and deletes nothing and answers `422` `{ "status": "error", "message": "..." }`, the message starting with the job's name (for example `News Feed: the end time (08:00) must not be before the start time (18:00).`).

**Shapes and paths.** The free-form blocks and the log folder are checked at the boundary, so a bad value is a `422` and never reaches `config.json`:

| Field | Rule |
|---|---|
| `FILE_LOGGING.LOG_DIR` | A relative folder that resolves inside the project root (`log_config.resolve_log_dir()`). Absolute paths, `..` escapes, symlinks that leave the project and empty values are refused. `configure_file_logging()` and the `/api/logs/*` reader apply the same check to a value already in `config.json` and fall back to `logs/` with a warning |
| `NOTIFICATION_ROUTING` | Keys must be a registered source (`notifications.notification_engine.NOTIFICATION_SOURCES`, a non-dynamic `JOB_GRAPH` job id, or `scheduler_status`); each value an object whose keys are only `log_file`, `in_app`, `nextcloud_talk` and whose values are booleans (`notifications.notification_engine.validate_routing_map()`). `effective_routing()` also ignores an already-stored entry that is not an object, so one bad entry cannot stop that source's alerts |
| `XRAY_TARGETS` | Sections and threshold keys must exist in `config.DEFAULT_CONFIG["XRAY_TARGETS"]`. The band sections (`market_development`, `regional_clusters`, `country_concentration`, `sector_targets`, `asset_class_targets`) take up to 100 entries of 1–64 characters, each `{min, max}` with a number from 0 to 100 or `null`. Threshold keys take a number or `null`: `*_pct` keys 0–100, `hhi_max` 0–1, others any finite number (`config.validate_xray_targets()`) |
| `DATA_SOURCES` | The whole section: exactly the sources `lsedata`, `finviz` and `yahooaccount` (`enabled`, default `false`; `requests_per_day`, default 2,000), each with exactly its keys (`enabled` a boolean; limits whole numbers from 0, meaning no limit, to 1,000,000,000 (`DATA_SOURCE_LIMIT_MAX`), except Finviz `calls_per_minute`, 1 to 15). Saved by the page Save button, which sends the Data Sources card's switches and limits as this section; signed-out Yahoo Finance has no entry |
| `FINVIZ_INSIDER_FEED` | Exactly the keys `BUY`, `SALE`, `OPTION_EXERCISE` and `PROPOSED_SALE`, each a boolean (defaults true, true, false, false); any other shape is `422`. Saved with the Insider Activity panel of Settings → Data Sources after a password step-up. A hand-edited `config.json` with another shape falls back to the defaults at load |
| `LIVE_PRICE_STREAM` | `"on_demand"` (default) or `"full_session"`, the connection mode of the Live Price Stream; any other value is `422`. Saved with the Live Price Stream panel of Settings → System → Data Sources. A hand-edited `config.json` with another value falls back to `"on_demand"` at load |

The credential endpoints are:

| Credential | Save endpoint | `.env` key(s) |
|---|---|---|
| FRED API key | `POST /api/save-fred-api-key` | `FRED_API_KEY` |
| LSE Data API key | `POST /api/data-sources/lsedata/api-key` | `LSE_DATA_API_KEY` |
| Yahoo sign-in cookies T and Y | `POST /api/data-sources/yahoo-sign-in` | `YAHOO_COOKIE_T`, `YAHOO_COOKIE_Y` |
| Ghostfolio URL + token | `POST /api/save-ghostfolio-settings` | `GHOSTFOLIO_URL`, `GHOSTFOLIO_TOKEN` |
| Nextcloud Talk credentials | `POST /api/save-nextcloud-settings` | `NEXTCLOUD_URL`, `NEXTCLOUD_BOT_USERNAME`, `NEXTCLOUD_APP_PASSWORD`, `NEXTCLOUD_CONVERSATION_TOKEN`, `NEXTCLOUD_MCP_BOT_USERNAME`, `NEXTCLOUD_MCP_APP_PASSWORD`, `NEXTCLOUD_MCP_CONVERSATION_TOKEN` |
| HuggingFace token | `POST /api/save-hf-token` | `HF_TOKEN` |
| SMTP password (with host, port, user, from) | `POST /api/save-smtp-settings` | `SMTP_PASS` (with `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_FROM`) |

**Stored secrets are write-only.** `GET /settings` never renders a stored secret: it shows only whether each of the API key, embed token, SMTP password, Nextcloud app password, Nextcloud conversation token, Ghostfolio token, FRED key, Data Sources keys, Yahoo sign-in cookies and HF token is set, and sends `Cache-Control: no-store`. Every secret field in the save endpoints above is optional: an absent, empty or whitespace-only value leaves the stored value unchanged, a non-empty value replaces it, and a `CLEAR_<FIELD>` flag (`clear` for the Yahoo sign-in, `CLEAR_FRED_API_KEY`, `CLEAR_HF_TOKEN`, `CLEAR_GHOSTFOLIO_TOKEN`, `CLEAR_APP_PASSWORD`, `CLEAR_CONVERSATION_TOKEN`, and `clear_smtp_pass` on the SMTP endpoint) set to `true` empties it. The URL, host and user-name fields of those endpoints are not secrets and are still always written.

Request-path hardening keys. `BIND_HOST`, `ALLOWED_HOSTS`, `COOKIE_SECURE`, `FRAME_ANCESTORS` and `MCP_PUBLIC_HOST` are applied at the next restart; `SCRAPER_ALLOWED_HOSTS` takes effect on the next scrape and the two other `MCP_REMOTE_*` keys on the next request:

| Key | Values | Effect |
|---|---|---|
| `BIND_HOST` | IP address or host name, default `0.0.0.0` | Interface uvicorn listens on. |
| `ALLOWED_HOSTS` | Non-empty list of host names (`*.example.com` allowed) | A request whose `Host` header is not listed gets 400. `localhost` and `127.0.0.1` are always accepted. |
| `COOKIE_SECURE` | `auto` (default), `true`, `false` | `Secure` flag on the session and CSRF cookies; `auto` follows the `SERVER_URL` scheme. |
| `FRAME_ANCESTORS` | List of `scheme://host[:port]` origins | Extra origins in the CSP `frame-ancestors` directive (`'self'` is always included). |
| `MCP_REMOTE_ENABLED` | `true` or `false` (default `false`) | Switch for the public MCP hostname, independent of `MCP_LAN_ENABLED`. Off, every request for `MCP_PUBLIC_HOST` is `404`. Turned on and off from Settings → MCP Server → Remote Access (`POST /api/mcp-remote/enabled`, step-up when enabling); see `assets/mcp_integration.md`, **Public hostname guard**. |
| `MCP_PUBLIC_HOST` | A plain host name or `""` (default) | The public MCP hostname, stored lower case. Only the eight routes in `assets/mcp_integration.md` are served on it; every other request is `404` before any cookie or key is read. Added to the trusted-host list. A scheme, port, path, wildcard or over 253 characters is `422`, and so is a name the dashboard is served on (an explicit `ALLOWED_HOSTS` entry, `localhost` or `127.0.0.1`; compared case-insensitively, wildcard entries do not count). The check runs on the values the save would leave in place, so adding the stored `MCP_PUBLIC_HOST` to `ALLOWED_HOSTS` is refused too; a save that leaves both fields as stored is never refused for a pre-existing overlap. |
| `MCP_REMOTE_ALLOWED_CIDRS` | List of 1 to 16 networks, IPv4 or IPv6, no host bits (default `["160.79.104.0/21"]`) | Peer addresses allowed to call `/mcp`, `/oauth/token`, `/oauth/revoke` and the two `/.well-known/` routes on the public host; any other address gets `403`. An empty list or a bad entry is `422`. |
| `SCRAPER_ALLOWED_HOSTS` | List of exact host names or IP addresses (no ranges, no wildcards; empty by default) | Hosts the Account Price Scraper may fetch even though they resolve to a private, loopback or link-local address. Any port on a listed host is allowed; the URL must still be `https://`. Settings → Core System & Currencies → Account Price Scraper Allowed Hosts. |

`CPU_RESERVED_CORES` (Settings → Core System & Currencies → Cores Left Free) is an integer from 0 to 64, default 1: the number of CPU cores kept free for the web server and database while models train. Every model fit uses the host's remaining cores, at least one. It applies from the next fit, with no restart.

Invalid values are rejected with 422.

**Request body** — all fields optional, send only what you want to change

```json
{
  "SERVER_URL": "http://192.0.2.100",
  "PORT": 8090,
  "BIND_HOST": "0.0.0.0",
  "CPU_RESERVED_CORES": 1,
  "ALLOWED_HOSTS": ["stock.example.com", "192.0.2.70"],
  "COOKIE_SECURE": "auto",
  "FRAME_ANCESTORS": ["https://ha.example.com"],
  "MCP_REMOTE_ENABLED": false,
  "MCP_PUBLIC_HOST": "mcp.example.com",
  "MCP_REMOTE_ALLOWED_CIDRS": ["160.79.104.0/21"],
  "SCRAPER_ALLOWED_HOSTS": ["192.0.2.71"],
  "BASE_CURRENCY": "GBP",
  "YAHOO_IPV6_ADDRESS": "2a00:1450:400f:804::200e",
  "IGNORED_TICKERS": ["GMESTOP"],
  "ACCOUNT_CURRENCIES": ["GBP", "GBp", "USD", "EUR"],
  "GHOSTFOLIO_ENABLED": false,
  "UI_PREFERENCES": {
    "LIVE_PORTFOLIO": true,
    "LIVE_WATCHLIST": true,
    "LIVE_DETAILS": false,
    "REFRESH_RATE": 30,
    "FREETRADE_ONLY_MODE": false,
    "SETTINGS_AUTO_COLLAPSE": true,
    "FONT_SIZE_NAV": 16,
    "FONT_SIZE_TABLE": 14,
    "FONT_SIZE_FORM": 14,
    "FONT_SIZE_BTN": 14,
    "FONT_SIZE_SECTION": 20,
    "FONT_SIZE_DT_TABLE": 12,
    "FONT_SIZE_BODY": 12,
    "FONT_SIZE_H1": 17,
    "FONT_SIZE_H2": 14,
    "FONT_SIZE_H3": 12,
    "FONT_SIZE_BADGE": 11,
    "FONT_SIZE_SECONDARY": 13,
    "FONT_SIZE_METRIC": 22,
    "FONT_SIZE_HERO": 40
  },
  "POSITION_SIZING": {
    "DEFAULT_ACCOUNT": "acct:1",
    "RISK_PER_POSITION_PCT": 0.2,
    "STOP_MULTIPLE": 2.0,
    "GAP_PCT": 30.0,
    "PURCHASE_CAP_PCT": 5.0,
    "SHARE_CAP_PCT": 10.0,
    "FUND_CAP_PCT": 20.0,
    "INDEX_FUNDS": [{ "TICKER": "FUND1.L", "GROUP": "S&P 500" }]
  },
  "REPORTS_DEFAULTS": {
    "MR_MAX_RSI": 35,
    "DIV_MIN_YIELD": 0.03,
    "DIV_MIN_SCORE": 20
  },
  "NOTIFICATION_ROUTING": {
    "crash_alert":         { "log_file": true, "in_app": true, "nextcloud_talk": true },
    "quant_analysis_job":  { "log_file": false, "in_app": true, "nextcloud_talk": false }
  }
}
```

`NOTIFICATION_ROUTING` is keyed by notification source: a scheduled job id (its start/success/error status) or an alert source key (e.g. `crash_alert`, `moonshot_alert`, `earnings_alert`, `trap_monitor_alert`, `dip_radar_alert`, `dip_radar_mcp_alert`, `cb_nlp_alert`, `network_fault`). Each value selects the delivery channels — `log_file`, `in_app`, `nextcloud_talk`. A source omitted from the saved object takes its routing from `DEFAULT_CONFIG["NOTIFICATION_ROUTING"]`, and a source that is not listed there takes its built-in default routing. This drives the **Notification Settings** panel in Settings and is consumed by `notifications.notification_engine.notify()`.

`POSITION_SIZING` holds the Risk-Based Position Sizing settings. `DEFAULT_ACCOUNT` (`"acct:{id}"` or empty, at most 64 characters) is the account the Watchlist columns and the Stock Detail panel start from. `RISK_PER_POSITION_PCT`, `GAP_PCT`, `PURCHASE_CAP_PCT`, `SHARE_CAP_PCT` and `FUND_CAP_PCT` are percentages above 0 and at most 100; `STOP_MULTIPLE` is above 0 and at most 20. `INDEX_FUNDS` lists the broad index funds, at most 200, each `{TICKER, GROUP}` with a valid ticker and a group name of 1 to 40 characters; a ticker can appear only once. A value outside these limits is a `422`.

`GHOSTFOLIO_ENABLED` (default `false`) is the master switch for the **Ghostfolio Integration** card. Setting it to `false` has side effects beyond the usual deep-merge: `save_settings()` synchronously deletes `data/portfolio.json` and `data/watchlist.json`, clears `GHOSTFOLIO_ACCOUNTS.discovered`/`active`, and forces `SCHEDULING.GHOSTFOLIO_SYNC.ENABLED` to `false` regardless of what was submitted for it. `accounts.accounts_engine.get_combined_holdings()` (the Portfolio page's Global Values) and `GhostfolioSyncEngine.run_full_sync()` both also check this flag directly, so a stray manual sync or a restored `portfolio.json` cannot resurrect Ghostfolio data while disabled. The nightly **Database & File Maintenance** job (`ops.maintenance_engine.enforce_ghostfolio_disabled`) re-deletes both files as a backstop, and **System Configuration Check** (`ops/system_check_engine.py`) raises a `ghostfolio_files_not_purged` warning if they still exist between maintenance runs.

**Response**

```json
{
  "status": "success",
  "message": "Settings saved successfully."
}
```

---

### `POST /api/settings/test-yahoo-ipv6`

Tests whether a given IPv6 address can successfully reach Yahoo Finance edge nodes. Used to validate a custom IPv6 routing configuration before saving it.

**Request body**

```json
{
  "ipv6_address": "2a00:1450:400f:804::200e"
}
```

**Response (success)**

```json
{
  "status": "success",
  "message": "Successfully verified stable IPv6 socket connection to Yahoo Finance edge nodes via 2a00:1450:400f:804::200e."
}
```

**Error responses**

| Status | Message |
|--------|---------|
| `400` | IPv6 address is empty |
| `502` | Socket binding failed, network unreachable, or connection failed. Each is a fixed message; the underlying curl/socket error is only written to the server log |
| `504` | Connection timed out |

---

### `GET /api/ui-theme.css`

Returns a CSS stylesheet fragment that sets the fourteen user-configurable font-size custom properties at `:root` level, driven by the values stored in `UI_PREFERENCES` in `config.json`. Loaded automatically via `<link>` in `base.html` on every page; no auth required.

**Response** — `Content-Type: text/css`

```css
:root {--font-size-nav: 12px; --font-size-table: 12px; --font-size-dt-table: 12px; --font-size-form: 12px; --font-size-btn: 12px; --font-size-section: 13px; --font-size-body: 12px; --font-size-h1: 17px; --font-size-h2: 14px; --font-size-h3: 12px; --font-size-badge: 11px; --font-size-secondary: 13px; --font-size-metric: 22px; --font-size-hero: 40px;}
```

---

### `GET /api/settings/network-status`

Returns the currently active Yahoo Finance routing mode and its health status. Includes a `routing_mode` field reflecting the configured mode (`"IPv4 Only"`, `"IPv6 Only"`, or `"Dual (Round-robin)"`).

**Response (IPv4 Only)**

```json
{
  "status": "success",
  "route": "IPv4 Only",
  "routing_mode": "IPv4 Only",
  "indicator": "green",
  "message": "Using standard IPv4 routing. No IPv6 address is configured or IPv6 is disabled."
}
```

**Response (IPv6 Only)**

```json
{
  "status": "success",
  "route": "IPv6 Only",
  "routing_mode": "IPv6 Only",
  "indicator": "green",
  "message": "Routing all Yahoo Finance traffic exclusively through IPv6 (2a00:...)."
}
```

**Response (Dual round-robin)**

```json
{
  "status": "success",
  "route": "Dual (Round-robin)",
  "routing_mode": "Dual (Round-robin)",
  "indicator": "green",
  "message": "Round-robin load balancing between IPv4 and IPv6 (2a00:...)."
}
```

**Response (IPv6 failover active)**

```json
{
  "status": "warning",
  "route": "IPv4 (Failover Rescue Active)",
  "routing_mode": "IPv6 Only",
  "indicator": "yellow",
  "message": "IPv6 routing failed at 2026-05-29 12:00:00. Traffic is actively being rescued via IPv4 fallback. Last Error: ..."
}
```

---

### `GET /api/data-sources/status`

Session-authenticated and read-only. `sources` has one row per data source (Yahoo Finance, Yahoo Finance (signed in), Finviz, LSE Data) for the Data Sources card in Settings; `providers` has one row per outside service for the Data Providers & Connectors table in System Diagnostics. A key is never returned, only whether one is set.

**Response**

```json
{
  "status": "success",
  "sources": [
    {
      "source": "lsedata",
      "label": "LSE Data (London Strategic Edge)",
      "settings": { "enabled": false, "calls_per_minute": 60, "rows_per_day": 12500000, "concurrent_downloads": 1 },
      "limit_ranges": { "calls_per_minute": [0, 1000000000], "rows_per_day": [0, 1000000000], "concurrent_downloads": [0, 1000000000] },
      "needs_key": true,
      "key_set": false,
      "state": "disabled",
      "cooldown_until": null,
      "cooldown_reason": null,
      "last_success": null,
      "key_refused_at": null,
      "last_24h": { "calls": 0, "ok": 0, "rate_limited": 0, "failed": 0, "rows": 0 },
      "requests_today": null,
      "rows_today": 0,
      "warnings": []
    }
  ],
  "providers": [
    {
      "source": "fred",
      "label": "FRED",
      "group": "data",
      "supplies": "US economic data, Treasury yields and ICE BofA credit spreads",
      "called": "weekly, and on release days",
      "state": "no calls yet",
      "last_success": null,
      "last_24h": { "calls": 0, "ok": 0, "rate_limited": 0, "failed": 0, "rows": 0 },
      "last_problem": null,
      "last_problem_at": null,
      "cooldown_until": null
    }
  ]
}
```

| Field | Description |
|---|---|
| `settings` | The source's `DATA_SOURCES` section (`enabled` and its limits); `null` for signed-out Yahoo Finance, which has no switch or limits |
| `limit_ranges` | Allowed range of each limit, `[min, max]` (0 means no limit, except Finviz `calls_per_minute`, 1 to 15); `null` for signed-out Yahoo Finance |
| `needs_key` / `key_set` | Whether the source needs an API key, and whether one is stored in the server environment (`key_set` is `null` when no key is needed) |
| `state` | `ok`, `disabled`, `no API key`, `API key refused` or `cooling down`; the signed-in Yahoo source (`yahooaccount`) uses `ok`, `disabled`, `no cookies`, `sign-in expired`, `cooling down` or `daily limit reached`. Yahoo Finance shows `outage` while a Yahoo Outage is open and no other state applies. The `providers` rows use `outage` too |
| `cooldown_until` / `cooldown_reason` | End and cause of the active cooldown, otherwise `null` |
| `last_success` | Time of the last successful call, or `null` |
| `key_refused_at` | When the vendor last refused the key (for `yahooaccount`, when the sign-in was found expired), or `null` |
| `last_24h` | Calls, ok, rate-limited and failed calls, and vendor-charged rows over the last 24 hours; calls beyond the sum of the three were answered without data |
| `rows_today` | Vendor-charged rows of the current UTC day, the figure the `rows_per_day` limit is judged on; for `yahooaccount`, the stored count of requests |
| `requests_today` | `yahooaccount` only: requests sent with the sign-in in the current UTC day, the figure the `requests_per_day` limit is judged on; `null` for every other source |
| `warnings` | Kinds of open Data Source Health Warning episodes for the source (`cooldown`, `key_refused`, `layout`, `failing`, `overdue`, and for `yahooaccount` `moved:<dataset>:<group>`, a kind of data Yahoo gives only with a sign-in) |

Fields of each `providers` row:

| Field | Description |
|---|---|
| `source` / `label` | Identifier and display name of the provider |
| `group` | `data` (supplies data) or `connector` (Nextcloud Talk, Ghostfolio, HuggingFace) |
| `supplies` / `called` | What the provider supplies and how often it is normally called |
| `state` | `ok`, `no calls yet`, `outage` (Yahoo Finance while a Yahoo Outage is open, unless it is off or cooling down), `failing`, `format changed`, `overdue`, `cooling down`, `disabled`, `no API key` or `not configured`; Yahoo Finance, Yahoo Finance (signed in), Finviz and LSE Data can also give their `sources` state |
| `last_success` | Time of the last successful call, or `null` |
| `last_24h` | Calls, ok, rate-limited and failed calls, and vendor-charged rows over the last 24 hours |
| `last_problem` / `last_problem_at` | HTTP status, error class or short fixed phrase of the latest counted failure and its time, or `null` (always `null` for Google News) |
| `cooldown_until` | End of the active cooldown, otherwise `null` |

---

### `GET /api/data-sources/{source}/stats`

Returns daily call counts of one data source (`yahoo`, `yahooaccount`, `finviz` or `lsedata`) for the past 8 days, from `data_source_call_stats`. An unknown source returns `404`.

**Response**

```json
{
  "status": "success",
  "source": "yahoo",
  "rows": [
    {
      "date": "2026-06-22",
      "total_calls": 142,
      "ipv4_calls": 71,
      "ipv6_calls": 71,
      "ok": 138,
      "rate_limited": 0,
      "failed": 2,
      "lib_logged_errors": 5,
      "rows": 0
    }
  ]
}
```

| Field | Description |
|---|---|
| `date` | UTC date (`YYYY-MM-DD`) |
| `total_calls` | Calls counted by the source's gate |
| `ipv4_calls` / `ipv6_calls` | Calls routed via IPv4 or IPv6 |
| `ok` | Calls that succeeded; for Yahoo Finance, calls that brought data. A Yahoo call answered normally without data (`empty` in `data_source_call_log`) counts in `total_calls` only |
| `rate_limited` | Calls that received a rate-limit answer. For Yahoo Finance this includes calls that returned normally because `yf.download` swallowed a per-ticker 429 (the 429 circuit breaker tripped while the call ran, so every call overlapping a trip is counted) |
| `failed` | Calls that raised a non-rate-limit error, and Yahoo calls without data in which a request was refused or met a network error; an LSE Data answer that it has no data for the symbol (`data-unavailable`) is an answered call, counted as ok |
| `lib_logged_errors` | Yahoo Finance only: ERROR-level lines the `yfinance` library itself logged during a call without raising (for example no data for the requested range); a logged line does not by itself make a call `failed`, but it explains "yfinance" ERROR lines in the Log Viewer |
| `rows` | LSE Data: rows the vendor charged that day. `yahooaccount`: requests sent with the sign-in |

---

### `GET /api/data-sources/{source}/stats/{date_str}`

Returns one day's calls of one data source bucketed into 15-minute local-time intervals, stacked by the scheduled job that was running when each call was made (from `data_source_call_log`, retained 8 days). Feeds the Data Sources API Usage page (`/data-sources/usage?source=<id>&date=YYYY-MM-DD`), opened by clicking a row of the usage table in the Data Sources card. `date_str` must be `YYYY-MM-DD`; a malformed date returns `400` and an unknown source `404`.

**Response**

```json
{
  "status": "success",
  "date": "2026-06-22",
  "buckets": ["00:00", "00:15", "...", "23:45"],
  "job_labels": ["Quant Scan", "Universe Sync", "Manual / On-Demand"],
  "series": {
    "Quant Scan": [0, 0, 12, "..."],
    "Universe Sync": [0, 0, 0, "..."],
    "Manual / On-Demand": [1, 0, 0, "..."]
  },
  "errors_by_bucket": [0, 0, 1, "..."],
  "lib_logged_errors_by_bucket": [0, 2, 0, "..."]
}
```

| Field | Description |
|---|---|
| `buckets` | All 96 fixed 15-minute local-time labels for the day, in order |
| `job_labels` | Distinct job labels with at least one call that day (a call made outside any scheduled job is labelled `Manual / On-Demand`); more than 7 distinct jobs collapse the smallest into `Other` |
| `series` | Per-job array of call counts, one entry per bucket, aligned with `buckets` |
| `errors_by_bucket` | Count of rate-limited and failed calls per bucket, aligned with `buckets` |
| `lib_logged_errors_by_bucket` | Count of library-logged errors per bucket without raising (Yahoo Finance's yfinance-logged errors; all zero for other sources), aligned with `buckets` |

---

### `POST /api/login`

Signs in with the dashboard username and password and sets the `session` cookie. No authentication required; exempt from CSRF. Rate-limited to 10 requests per minute per client address.

**Request body**

```json
{ "username": "admin", "password": "current-dashboard-password", "remember_me": false }
```

**Response (success)**

```json
{ "status": "ok" }
```

The cookie holds a signed token carrying the username, issue time, remember-me flag and the **session epoch** (`SESSION_EPOCH` in `.env`). It is valid for 24 hours, or 30 days with `remember_me`, and only while its epoch equals the current one: a password change or reset and `POST /api/logout-everywhere` raise the epoch, which signs out every browser at once. A token issued before the epoch existed counts as epoch `0`.

**Account-wide lockout.** Every wrong password counts against one persisted counter (`login_throttle`), shared by this route, `POST /api/step-up` and `POST /api/change-password`, whatever the client address. The first 4 consecutive failures are free; from the 5th the account refuses all three routes, even for the correct password, for 30 s, then 60 s, 120 s and so on, capped at 15 minutes. A correct password, a password change or reset, or `python -m ops.reset_admin_password` clears the counter; the lockout survives a restart. `X-API-Key` access is not affected. Each failure is logged at `WARNING` (route, count, client address, whether the username matched; never the attempted password), and the 5th consecutive failure sends one **Failed Login Alert** through the notification router.

**Error responses**

| Status | Condition |
|--------|-----------|
| `401` | Wrong username or password |
| `429` | Account locked out (detail gives the seconds left; `Retry-After` header set), or more than 10 attempts in a minute |

---

### `POST /api/logout-everywhere`

Signs out every browser and device, including the caller's: raises the session epoch, so each issued session token stops verifying, and clears the caller's `session` and `stepup` cookies. Requires a password step-up (see `POST /api/step-up`). `X-API-Key` and embed-token access are not affected (the key reaches only the routes in **API key scope**).

**Response**

```json
{ "status": "ok" }
```

---

### API key scope

`X-API-Key` is accepted on exactly the routes in `API_KEY_ROUTES` (`api/deps.py`) and nowhere else: the Home Assistant integration is its only caller. A valid key on any other route, HTML page or method gets `403 {"detail": "The API key cannot be used on this route"}`; a wrong or unset key gets `401`. The check runs in `auth_middleware` (`main.py`), before the session check, and matches the HTTP method and the exact path. Step-up-gated routes, `/settings` and every other page need a signed-in session. `/rss/*` is public and is not affected. `/mcp` (the MCP Server) is not covered by this scope and never appears in the table: it has its own `Authorization: Bearer <key>` credential (a named MCP key) (see section 33), and an `X-API-Key` sent to it gets `403`.

| Method | Path | Used by Home Assistant for |
|--------|------|----------------------------|
| `GET` | `/api/accounts/portfolio-totals` | Portfolio total sensors |
| `GET` | `/api/accounts/list-with-metrics` | Per-Trading-account sensors |
| `GET` | `/api/accounts/holdings-list` | Per-holding sensors and Low/High Limit numbers |
| `GET` | `/api/accounts/other-accounts-list` | Pension/House account sensors |
| `POST` | `/api/accounts/refresh-now` | Refresh Data button |
| `POST` | `/api/accounts/holding-price-limit` | Setting a holding's Low/High Limit |
| `GET` | `/api/system/market-status` | Market and system health sensors |
| `GET` | `/api/market-regime/current` | Market Health sensors (regime) |
| `GET` | `/api/macro-conditions` | Market Health sensors (yields, auctions, Fear & Greed) |
| `GET` | `/api/markets` | Markets sensors |

**Adding an endpoint to the Home Assistant integration.** A new call from the integration fails with `403` until every step below is done, in the same change:

1. **Check the route is safe for a bearer key.** It must not return secrets, tokens or credentials and must not be step-up gated. A route that writes must validate its body and should be rate-limited, because a leaked key can call it.
2. **Add `(METHOD, "/api/...")` to `API_KEY_ROUTES`** in `api/deps.py`. Only exact paths match, so a route with a path parameter needs a change to the matching in `main.py` as well; keep the new route's path parameter-free where possible.
3. **Add a row to the table above** (the test below fails if a listed route is missing from it). Update the endpoint's own entry in this file if its authentication note says otherwise.
4. **Update the integration** (`Stock_Analysis_Project_ha_integration/custom_components/stock_analysis_project/api.py`, then `sensor.py`/`number.py`/`binary_sensor.py`, `const.py`, `strings.json` and `translations/en.json`), its tests, its README, and the endpoint list in its `AGENTS.md`. Both repositories change together; a release of the integration that calls a route the deployed app does not list stops that section updating.
5. **Update the endpoint lists** that name the integration's calls: `agents/SUBSYSTEM_HOME_ASSISTANT.md` and the Cross-Reference section of the integration's `AGENTS.md` (both are operator-approved edits), and `README.md` if user-visible sensors change.
6. **Run `tests/api/test_06_auth.py`.** `TestAuthMiddleware` checks that every listed route is a registered route and that this table matches `API_KEY_ROUTES` exactly.

Removing a route from the integration follows the same steps in reverse: drop it from `API_KEY_ROUTES` and the table so the key does not keep access it no longer needs.

---

### `POST /api/step-up`

Re-enters the dashboard password to unlock the **step-up-gated** routes for 5 minutes. Requires a signed-in browser session; an `X-API-Key` request has no session and is refused with `403` by the API key scope (see **API key scope**). Rate-limited to 5 requests per minute. A wrong password counts toward the account-wide lockout described under `POST /api/login`.

**Request body**

```json
{ "password": "current-dashboard-password" }
```

**Response (success)**

```json
{ "status": "ok", "expires_in": 300 }
```

On success the server sets a `stepup` cookie: signed, `HttpOnly`, `SameSite=Strict`, `Path=/api`, `Max-Age=300`, and bound to the session cookie it was issued for. A new login, `GET /logout`, a password change, `POST /api/logout-everywhere` or rotating the app secret invalidates it. The window is fixed: it does not slide on use.

**Error responses**

| Status | Condition |
|--------|-----------|
| `401` | No valid session cookie, or incorrect password |
| `429` | More than 5 attempts in a minute, or the account is locked out |

**Step-up-gated routes.** These return `403` with the header `X-Step-Up-Required: 1` and detail `Password confirmation required.` until a valid `stepup` cookie is present; the Settings page reacts by opening the password prompt and retrying the action:

`POST /api/settings`, `/api/system/git-pull`, `/api/system/restart`, `/api/system/force-restart`, `/api/system/terminate-jobs`, `/api/backup/restore`, `/api/generate-api-key`, `/api/generate-embed-token`, `/api/mcp-keys` (create and delete), `/api/mcp-keys/{id}/name`, `/api/mcp-remote/grants/{id}/name`, `/api/mcp-lan/enabled` (only when enabling), `/api/mcp-writes/enabled` (only when enabling), `/api/mcp-dip-radar/enabled` (only when enabling), `/api/mcp-talk/enabled` (only when enabling), `/api/mcp-talk/limit` (only when raising), `/api/mcp-writes/limits` (only when raising), `/api/mcp-problems/report-limit` (only when raising), `/api/mcp-keys/{id}/writes` (only when enabling), `/api/mcp-remote/grants/{id}/writes` (only when enabling), `/api/mcp-keys/{id}/talk` (only when enabling), `/api/mcp-remote/grants/{id}/talk` (only when enabling), `/api/mcp-research/enabled` (only when enabling), `/api/mcp-research/limits` (only when raising), `/api/mcp-keys/{id}/research` (only when enabling), `/api/mcp-remote/grants/{id}/research` (only when enabling), `/api/mcp-remote/enabled` (only when enabling), `/api/mcp-remote/token-life` (only for a life above 900 seconds), `/api/mcp-remote/token-boost`, `/api/mcp-remote/client`, `/api/mcp-remote/pairing`, `/api/mcp-remote/requests/{id}/approve`, `/api/save-account-email`, `/api/save-nextcloud-settings`, `/api/test-nextcloud-message`, `/api/save-ghostfolio-settings`, `/api/save-fred-api-key`, `/api/data-sources/{source}/api-key`, `/api/data-sources/{source}/test-key`, `/api/data-sources/yahoo-sign-in`, `/api/data-sources/yahoo-sign-in/test`, `/api/save-hf-token`, `/api/test-hf-token`, `/api/change-username`, `/api/rotate-app-secret`, `/api/logout-everywhere`, `/api/save-smtp-settings`, `/api/send-test-email`.

---

### `POST /api/change-password`

Changes the dashboard login password. The current password in the body is the re-authentication, so no step-up is needed; the route is rate-limited to 5 requests per minute, and a wrong current password counts toward the account-wide lockout described under `POST /api/login`. The new password is stored as a PBKDF2-SHA256 hash in `.env`; the plaintext `DASHBOARD_PASSWORD` key is cleared.

The change raises the session epoch, so every other signed-in browser is signed out. A caller that sent a valid session cookie gets a fresh `session` cookie in the response (same username and remember-me setting) and stays signed in. An `X-API-Key` caller is refused with `403` (see **API key scope**).

**Request body**

```json
{
  "current_password": "current",
  "new_password": "newpassword99",
  "confirm_password": "newpassword99"
}
```

**Validation:** the new password must be at least 12 characters and must not be on the common-password list (`tools/common_passwords.txt`, matched case-insensitively). The same rule applies to `POST /api/reset-password` and `python -m ops.reset_admin_password`; it is checked only when a password is set, so an existing shorter password keeps working until it is changed.

**Error responses**

| Status | Condition |
|--------|-----------|
| `400` | Wrong current password, mismatched new passwords, fewer than 12 characters, or a common password |
| `429` | More than 5 attempts in a minute, or the account is locked out |

---

### `POST /api/generate-api-key`

Generates a new API key (32-byte hex) and persists it to `.env` as `API_KEY`, invalidating the previous one. Requires a password step-up (see `POST /api/step-up`). The key is returned only in this response; Settings shows it once and afterwards reports only that a key is set.

**Response**

```json
{ "api_key": "<64-char-hex>" }
```

---

### `GET /api/mcp-keys`

Lists the MCP Server keys (session required; the API key and the MCP key are refused). Never returns a key or its hash.

```json
{ "status": "success", "writes_enabled": false, "keys": [ { "id": 1, "name": "dev box 1", "created_at": "2026-10-17 10:05 BST", "last_used_at": null, "write_allowed": false, "talk_allowed": false, "research_allowed": false } ] }
```

Times are in the display timezone; `last_used_at` is `null` until the key is first used. `write_allowed` is the key's **Changes** flag, `talk_allowed` its **Talk** flag, `research_allowed` its **Research** flag and `writes_enabled` the global `MCP_WRITES_ENABLED` switch (see `POST /api/mcp-writes/enabled`).

---

### `POST /api/mcp-keys`

Creates a named MCP Server key (32-byte hex). Requires a password step-up (see `POST /api/step-up`). Body `{ "name": "dev box 1" }` (1-60 characters; whitespace is collapsed and control characters removed). Only the SHA-256 hash is stored, so the key is returned in this response and never again. Limited to 10 requests per minute. `409` when the name already exists (ignoring case), 20 keys exist or Local/LAN Access is off; `400`/`422` for an empty or over-long name.

```json
{ "status": "success", "id": 1, "name": "dev box 1", "key": "<64-char-hex>" }
```

---

### `POST /api/mcp-keys/{key_id}/name`

Renames one MCP Server key. Requires a password step-up. Body `{ "name": "laptop" }` (1-60 characters; whitespace is collapsed and control characters removed). `400` for an empty name, `404` for an unknown id, `409` when another key already has the name (ignoring case). Works while Local/LAN Access is off. Writes one `mcp_audit_log` row (`credential_kind` `session`, `mcp_name` `rename: key #<id>`). Limited to 20 requests per minute.

```json
{ "status": "success", "name": "laptop" }
```

---

### `DELETE /api/mcp-keys/{key_id}`

Deletes one MCP Server key; the client using it is refused from the next request and other keys are unaffected. Requires a password step-up. `404` for an unknown id; `409` while Local/LAN Access is off. Limited to 20 requests per minute.

```json
{ "status": "success" }
```

---

### `POST /api/mcp-keys/{key_id}/writes`

Sets the **Changes** flag of one MCP Server key (`mcp_api_keys.write_allowed`, default off): whether the key may change the Watchlist and Position Targets when the user's own chat message asks for it. Body `{ "enabled": true|false }`; anything else is `422`. **Turning it on requires a password step-up** (`403` with `X-Step-Up-Required: 1` otherwise); turning it off does not. `404` for an unknown key. Takes effect on the next `/mcp` request Writes one `mcp_audit_log` row (`credential_kind` `session`, `mcp_name` `writes-on: key #<id>` or `writes-off: key #<id>`). Limited to 20 requests per minute. The key also needs `MCP_WRITES_ENABLED`.

```json
{ "status": "success", "enabled": true }
```

---

### `POST /api/mcp-writes/enabled`

Turns MCP Write Access on or off by writing `MCP_WRITES_ENABLED` to `config.json` (default `false`). Body: `{ "enabled": true|false }`; anything else is `422`. **Enabling requires a password step-up** (`403` with `X-Step-Up-Required: 1` otherwise); disabling does not. The key is not part of the `POST /api/settings` schema. Takes effect on the next `/mcp` request, with no restart. Limited to 10 requests per minute. A key or a connected app can change data only when this switch and its own flag are both on (`assets/mcp_integration.md`, **Write access**).

```json
{ "status": "success", "enabled": true }
```

---

### `POST /api/mcp-keys/{key_id}/talk`

Sets the **Talk** flag of one MCP Server key (`mcp_api_keys.talk_allowed`, default off): whether the key may post Talk messages through `send_talk_message`. Body `{ "enabled": true|false }`; anything else is `422`. **Turning it on requires a password step-up** (`403` with `X-Step-Up-Required: 1` otherwise); turning it off does not. `404` for an unknown key. Takes effect on the next `/mcp` request. Writes one `mcp_audit_log` row (`credential_kind` `session`, `mcp_name` `talk-on: key #<id>` or `talk-off: key #<id>`). Limited to 20 requests per minute. The key also needs `MCP_TALK_ENABLED`; `MCP_WRITES_ENABLED` is not needed.

```json
{ "status": "success", "enabled": true }
```

### `POST /api/mcp-keys/{key_id}/research`

Sets the **Research** flag of one MCP Server key (`mcp_api_keys.research_allowed`, default off): whether the key may research tickers through `research_tickers`. Body `{ "enabled": true|false }`; anything else is `422`. **Turning it on requires a password step-up** (`403` with `X-Step-Up-Required: 1` otherwise); turning it off does not. `404` for an unknown key. Takes effect on the next `/mcp` request. Writes one `mcp_audit_log` row (`credential_kind` `session`, `mcp_name` `research-on: key #<id>` or `research-off: key #<id>`). Limited to 20 requests per minute. The key also needs `MCP_RESEARCH_ENABLED`; `MCP_WRITES_ENABLED` is not needed.

```json
{ "status": "success", "enabled": true }
```

### `POST /api/mcp-research/enabled`

Turns on or off the connected assistant's right to research tickers over MCP (the **Let the assistant research tickers** switch) by writing `MCP_RESEARCH_ENABLED` to `config.json` (default `false`). Body: `{ "enabled": true|false }`; anything else is `422`. **Enabling requires a password step-up** (`403` with `X-Step-Up-Required: 1` otherwise); disabling does not. Session and CSRF required; the key is not part of the `POST /api/settings` schema. Takes effect on the next `/mcp` request, with no restart. Limited to 10 requests per minute. A key or a connected app can research only when this switch and its own **Research** flag are both on (`assets/mcp_integration.md`, **Write access**).

```json
{ "status": "success", "enabled": true }
```

### `POST /api/mcp-research/limits`

Saves `MCP_RESEARCH_LIMITS` to `config.json`: the caps on `research_tickers`. Body: `{ "tickers_per_call": int, "tickers_per_hour": int, "tickers_per_day": int }`, all three required; a missing or non-integer field is `422`. Bounds: `tickers_per_call` 0-10, `tickers_per_hour` 0-60 (per connection, rolling hour), `tickers_per_day` 0-200 (all connections, UTC day); 0 turns research off, and `tickers_per_call` cannot exceed `tickers_per_hour`, which cannot exceed `tickers_per_day`. Values outside the bounds or in the wrong order are `400`. **A password step-up is required only when at least one value is raised above the saved one** (`403` with `X-Step-Up-Required: 1` otherwise); lowering needs none. Takes effect on the next call, with no restart. Writes one `mcp_audit_log` row (`mcp_name` `research-limits changed`). Limited to 10 requests per minute.

```json
{ "status": "success", "limits": { "tickers_per_call": 5, "tickers_per_hour": 20, "tickers_per_day": 60 } }
```

### `GET /api/mcp-research/usage`

Tickers researched over MCP, for the usage line of the MCP Research panel: `today` since the start of the UTC day (all connections) and `last_hour` (all connections), counted from the `research_ticker` rows of `mcp_write_log` that were not refused. Session required. Limited to 60 requests per minute.

```json
{ "status": "success", "today": 7, "last_hour": 2 }
```

### `POST /api/mcp-talk/enabled`

Turns on or off the connected assistant's right to post Talk messages over MCP (the **Let the assistant send Talk messages** switch) by writing `MCP_TALK_ENABLED` to `config.json` (default `false`). Body: `{ "enabled": true|false }`; anything else is `422`. **Enabling requires a password step-up** (`403` with `X-Step-Up-Required: 1` otherwise); disabling does not. Session and CSRF required; the key is not part of the `POST /api/settings` schema. Takes effect on the next `/mcp` request, with no restart. Limited to 10 requests per minute. A key or a connected app can post only when this switch and its own **Talk** flag are both on (`assets/mcp_integration.md`, **Write access**).

```json
{ "status": "success", "enabled": true }
```

### `POST /api/mcp-talk/limit`

Saves `MCP_TALK_MESSAGES_PER_HOUR` to `config.json`: how many Talk messages one MCP key or grant may attempt in a rolling hour (failed or rejected sends count). Body: `{ "messages_per_hour": int }`, a whole number from 0 to 60 (`400` otherwise; a non-integer is `422`); 0 turns sending off. **A password step-up is required only when the value is raised above the saved one** (`403` with `X-Step-Up-Required: 1` otherwise); lowering needs none. Session and CSRF required; takes effect on the next message, with no restart. Writes one `mcp_audit_log` row (`mcp_name` `talk limit changed`). Limited to 10 requests per minute.

```json
{ "status": "success", "messages_per_hour": 5 }
```

### `POST /api/mcp-dip-radar/enabled`

Turns on or off the connected assistant's right to start, extend and stop Dip Radar monitors over MCP (the **Let the assistant start Dip Radar** switch) by writing `MCP_DIP_RADAR_ENABLED` to `config.json` (default `false`). Body: `{ "enabled": true|false }`; anything else is `422`. **Enabling requires a password step-up** (`403` with `X-Step-Up-Required: 1` otherwise); disabling does not. Session and CSRF required; the key is not part of the `POST /api/settings` schema. Takes effect on the next `/mcp` request, with no restart. Limited to 10 requests per minute. A key or a connected app can change a monitor only when this switch and its own **Changes** flag are both on; `MCP_WRITES_ENABLED` is not needed (`assets/mcp_integration.md`, **Write access**).

```json
{ "status": "success", "enabled": true }
```

---

### `POST /api/mcp-writes/limits`

Saves `MCP_WRITE_LIMITS` to `config.json`: the per-key and per-app caps on MCP changes. Body: `{ "changes_per_day": int, "adds_per_day": int, "dip_radar_monitors": int, "dip_radar_days": int }`, all four required; a missing or non-integer field is `422`. Bounds: `changes_per_day` 0-100, `adds_per_day` 0-50, `dip_radar_monitors` 0-10 (Dip Radar monitors started over MCP that run at once, all connections together), `dip_radar_days` 1-30 (the longest monitor a connection may start or extend to); 0 blocks that action, and `adds_per_day` cannot exceed `changes_per_day`. Values outside the bounds, or an `adds_per_day` above `changes_per_day`, are `400`. **A password step-up is required only when at least one value is raised above the saved one** (`403` with `X-Step-Up-Required: 1` otherwise); lowering needs none. The key is not part of the `POST /api/settings` schema. Takes effect on the next write call, with no restart. Writes one `mcp_audit_log` row (`mcp_name` `write-limits changed`). Limited to 10 requests per minute (`assets/mcp_integration.md`, **Write access**).

```json
{ "status": "success", "limits": { "changes_per_day": 20, "adds_per_day": 10, "dip_radar_monitors": 5, "dip_radar_days": 10 } }
```

---

### `GET /api/mcp-writes/changes`

Lists the `mcp_write_log` rows behind the **Recent Changes** table: changes of every status, newest first, at most `MCP_WRITE_CHANGES_ROWS` (50) after the filters. Query parameters, all optional: `status` (repeatable: `executing`, `executed`, `undone`, `refused`, `failed`; with none, every row is listed, including an older row stored as `pending` or `expired`), `kind` (`watchlist`, `target`, `dip_radar`, `talk`, `research` or `undo`) and `connection` (`key:<id>`, `oauth:<id>` or `dashboard:0`). An unknown `status` or `kind` is `400`. `created_at` is an ISO 8601 UTC timestamp (`...Z`) that the browser shows in local time; `connection` is a label such as `key #3 (name)`, `remote grant #2` or `Settings (you)`; `reason` is a fixed text or `null`; `undoable` is true for an executed change that can be undone. `connections` lists the values and labels for the connection filter.

```json
{
  "status": "success",
  "changes": [
    { "id": "ab12cd34", "created_at": "2026-01-15T10:42:07Z", "connection": "key #3 (laptop)", "summary": "Add ZZWRITE to the Watchlist", "status": "executed", "reason": null, "undoable": true }
  ],
  "connections": [ { "value": "key:3", "label": "key #3 (laptop)" } ],
  "limit": 50
}
```

---

### `POST /api/mcp-writes/changes/{change_id}/undo`

Undoes one executed MCP change from Settings. The click is the confirmation: the undo runs at once, with no password step-up. It works while `MCP_WRITES_ENABLED` or the connection's **Changes** flag is off and is not counted against any connection's limits. It is recorded as a `Settings (you)` row in `mcp_write_log`, marks the original change `undone`, sends an **MCP Write Access** notification (grouped with other changes by the same actor within 60 seconds) and writes one `mcp_audit_log` action row. Session and CSRF required; limited to 20 requests per minute; refused while a backup restore is running. `409` with `{ "status": "error", "message": "..." }` when the change cannot be undone: the data changed since the change, it was already undone, or it is not an undoable executed change (`assets/mcp_integration.md`, **Write access**).

```json
{ "status": "success", "change_id": "ab12cd34", "summary": "Remove ZZWRITE from the Watchlist" }
```


---

### `GET /api/mcp-problems`

Lists the `mcp_problem_log` rows behind the **MCP Log Viewer** page: tool errors, answers behind schedule and missing data that may be a fault (values empty by design are not stored) that the MCP Server returned to the assistant, and data the assistant reported through `report_data_issue`, newest `last_seen` first. Session required, 60 requests a minute. Query parameters, all optional: `kind` (repeatable: `tool_error`, `behind`, `missing`, `assistant_report`; none means all), `status` (repeatable: `open`, `fixed`, `clarified`, `dismissed`; none means all), `tool` (a registered MCP tool name), `connection` (`key:<id>` or `oauth:<id>`) and `limit` (1 to `MCP_PROBLEM_ROWS`, 200, default 200). An unknown `kind`, `status` or `tool` is `400`; a malformed `connection` or an out-of-range `limit` is `422`. `first_seen` and `last_seen` are ISO 8601 UTC timestamps (`...Z`) that the browser shows in local time; `count` is the number of occurrences merged into the row (same connection, tool and kind within one hour, and the same text except for an `assistant_report`, which merges on ticker and field and keeps the newest text); `connection` is a label such as `key #3 (laptop)`, `remote grant #5 (phone)` or, for an unnamed connected app, `remote grant #5`. `tools` lists every tool that has a row and `connections` every connection that has one, for the filter lists. Texts are our own fixed wording, a freshness reason or a `missing` entry, never an argument value, except an `assistant_report` row, whose text is the model's own clipped, unverified words. Each row also carries `ticker` and `field` (set on reports, otherwise `null`), `status`, `resolution` and `resolved_at` (ISO 8601 UTC, `null` while open). `reports_per_hour` is the saved `MCP_REPORTS_PER_HOUR`.

```json
{
  "status": "success",
  "problems": [
    { "id": 12, "first_seen": "2026-01-15T09:58:41Z", "last_seen": "2026-01-15T10:42:07Z", "count": 3, "connection": "key #3 (laptop)", "tool": "get_ticker_snapshot", "kind": "missing", "text": "reverse_dcf: not available for this ticker", "ticker": null, "field": null, "status": "open", "resolution": null, "resolved_at": null }
  ],
  "tools": ["get_ticker_snapshot"],
  "connections": [ { "value": "key:3", "label": "key #3 (laptop)" } ],
  "limit": 200,
  "reports_per_hour": 10
}
```

---

### `POST /api/mcp-problems/{id}/status`

Sets the triage status of one `mcp_problem_log` row. Body: `{ "status": "open"|"fixed"|"clarified"|"dismissed", "resolution": "optional note, at most 500 characters" }`. `resolution` replaces the stored note (omitted or empty clears it); `resolved_at` is set to the current time for every status except `open`, which clears it. An unknown `status` is `400`, an unknown `id` is `404`, an over-long `resolution` is `422`. Session and CSRF required; limited to 30 requests per minute. A row that is not `open` takes no new occurrences (a repeat of the problem starts a new open row).

```json
{ "status": "success" }
```

---

### `POST /api/mcp-problems/dismiss`

Dismisses several `mcp_problem_log` rows at once (the bulk buttons of the **MCP Log Viewer** page). Body: `{ "ids": [12, 15], "resolution": "optional note, at most 500 characters" }`; `ids` holds 1 to `MCP_PROBLEM_ROWS` (200) integers from 1 to 2147483647 and `resolution` is cleaned to one line. Only listed rows that are still `open` change: they get status `dismissed`, the note and `resolved_at` set to the current time. A row already `fixed`, `clarified` or `dismissed` keeps its status and note, and an unknown id is ignored. A missing, empty or over-long `ids` list, an id out of range or an over-long `resolution` is `422`. Session and CSRF required, no step-up; limited to 30 requests per minute. `dismissed` is the number of rows changed.

```json
{ "status": "success", "dismissed": 2 }
```

---

### `POST /api/mcp-problems/report-limit`

Saves `MCP_REPORTS_PER_HOUR` to `config.json`: how many `report_data_issue` calls one MCP key or grant may make in a rolling hour. Body: `{ "reports_per_hour": int }`, a whole number from 0 to 60 (`400` otherwise; a non-integer is `422`); 0 turns reports off. **A password step-up is required only when the value is raised above the saved one** (`403` with `X-Step-Up-Required: 1` otherwise); lowering needs none. Session and CSRF required; takes effect on the next report, with no restart. Writes one `mcp_audit_log` row (`mcp_name` `report limit changed`). Limited to 10 requests per minute (`assets/mcp_integration.md`, **Problem log and MCP Log Viewer**).

```json
{ "status": "success", "reports_per_hour": 10 }
```

---

### `POST /api/mcp-lan/enabled`

Turns MCP Local/LAN Access on or off by writing `MCP_LAN_ENABLED` to `config.json` (default `false`); the public host has its own switch (`POST /api/mcp-remote/enabled`) and is not affected. Body: `{ "enabled": true|false }`; anything else is `422`. **Enabling requires a password step-up** (`403` with `X-Step-Up-Required: 1` otherwise); disabling does not, because closing the endpoint is the safe direction. The key is not part of the `POST /api/settings` schema. Takes effect on the next `/mcp` request, with no restart. Limited to 10 requests per minute. This route replaced `POST /api/mcp-server/enabled` and `MCP_SERVER_ENABLED`; a stored `MCP_SERVER_ENABLED` is carried over when `config.json` is read (`assets/mcp_integration.md`, **Settings card**).

**Response**

```json
{ "status": "success", "enabled": true }
```

---

### `GET /api/mcp-remote`

State of the MCP Remote Access panel (Settings → MCP Server → Remote Access), polled every 3 seconds while the card is open. Session required; the API key and the MCP key are refused. Limited to 120 requests per minute. Never returns a secret or a hash. Times are in the display timezone.

```json
{
  "status": "success",
  "enabled": true,
  "writes_enabled": false,
  "public_host": "mcp.example.com",
  "host_active": true,
  "endpoint_url": "https://mcp.example.com/mcp",
  "client": { "client_id": "mcp-1a2b3c4d5e6f7a8b", "created_display": "2026-10-21 14:02 BST" },
  "pairing": { "open": true, "until_display": "2026-10-21 14:32 BST", "seconds_left": 480 },
  "token_life": { "seconds": 900, "default_seconds": 900, "choices": [900, 3600, 28800, 86400], "boost_seconds": 28800, "boost_until_display": "2026-10-21 22:30 BST" },
  "proxy_trust": { "state": "list", "value": "192.0.2.72" },
  "last_public_request": { "address": "160.79.104.5", "at_display": "2026-10-21 14:25 BST", "proxy_like": false },
  "requests": [ { "id": "<22 characters>", "code": "K7P2QX", "requested_display": "2026-10-21 14:25 BST", "address": "203.0.113.5", "user_agent": "Mozilla/5.0 ...", "seconds_left": 240 } ],
  "apps": [ { "id": 3, "client_id": "mcp-1a2b3c4d5e6f7a8b", "connected_display": "2026-10-21 14:26 BST", "expires_display": "2027-01-19 14:26 GMT", "last_used_display": null, "last_address": null, "write_allowed": false, "talk_allowed": false, "research_allowed": false, "name": "phone" } ]
}
```

`public_host` is the saved value and `host_active` is false until a restart applies it. `token_life` is the saved life (`seconds`, 900 unless saved otherwise) and the 8-hour extension: `boost_seconds` is its life and `boost_until_display` the time it ends (`null` when no extension runs). `proxy_trust` is the service's `FORWARDED_ALLOW_IPS` setting: `state` is `unset`, `loopback`, `wildcard` or `list`, `value` the cleaned, capped text. `last_public_request` is the peer address of the newest request that reached the public host's route check while Remote Access was on (in memory, so `null` after a restart), with `proxy_like` true for a loopback, private or link-local address, which on that host means the reverse proxy is not trusted. `client` is `null` before the first client is created. `requests` holds pending, unexpired requests only; `address` and `user_agent` are cleaned, length-capped text and must be rendered with `textContent`. `apps` lists live (unrevoked, unexpired) grants, at most 50; `id` is the grant id used by the revoke route and shown as `App #<id>` in the activity list, `name` is the connection name (`null` when unnamed), and `last_used_display` / `last_address` are updated at most once a minute per grant.

---

### `POST /api/mcp-remote/enabled`

Turns Remote Access on or off by writing `MCP_REMOTE_ENABLED` to `config.json` (default `false`). Body: `{ "enabled": true|false }`; anything else is `422`. **Enabling requires a password step-up** (`403` with `X-Step-Up-Required: 1` otherwise) a saved `MCP_PUBLIC_HOST` (`409 Save a public host first.`) and a `FORWARDED_ALLOW_IPS` that is not `*` (`409`: any host that can reach the app could then forge the caller's address); disabling does neither, because closing the door is the safe direction. Takes effect on the next request. Limited to 10 requests per minute.

```json
{ "status": "success", "enabled": true }
```

---

### `POST /api/mcp-remote/token-life`

Sets the saved life of the OAuth access tokens issued after the save by writing `MCP_ACCESS_TOKEN_SECONDS` to `config.json`. Body: `{ "seconds": 28800 }`, one of 900, 3600, 28800, 86400; any other value or a missing `seconds` is `422`. The life stays until it is changed. **A `seconds` above 900 requires a password step-up** (`403` with `X-Step-Up-Required: 1` otherwise); 900 does not, because the short life is the safe direction. Tokens already issued keep their expiry. The save is recorded in `mcp_audit_log` as a dashboard action. Limited to 10 requests per minute. Session required; the API key and the MCP key are refused.

```json
{ "status": "success", "token_life": { "seconds": 28800, "default_seconds": 900, "choices": [900, 3600, 28800, 86400], "boost_seconds": 28800, "boost_until_display": null } }
```

---

### `POST /api/mcp-remote/token-boost`

Starts the 8-hour extension by writing `MCP_ACCESS_TOKEN_BOOST_UNTIL` (8 hours from the request) to `config.json`. No body. Until that time a token is issued with at least 28800 seconds, never shorter than the saved life; afterwards the saved life applies again. Calling it again restarts the 8 hours. **Requires a password step-up.** The start is recorded in `mcp_audit_log` as a dashboard action. Limited to 10 requests per minute. Session required; the API key and the MCP key are refused. The response carries the same `token_life` object as `POST /api/mcp-remote/token-life`.

```json
{ "status": "success", "token_life": { "seconds": 900, "default_seconds": 900, "choices": [900, 3600, 28800, 86400], "boost_seconds": 28800, "boost_until_display": "2026-10-21 22:30 BST" } }
```

---

### `GET /api/mcp-remote/restart-risk`

Whether restarting the service at the time of the request could land on a connected app's token refresh. Read by the Restart Service and Force Restart buttons before they post. `refresh_due` is true when Remote Access is on and a live app's newest access token expires within the next 120 seconds or expired up to 300 seconds ago; `seconds` is the time until that expiry (negative once it has passed) for the soonest such app, otherwise `null`. Session required; the API key and the MCP key are refused. Limited to 60 requests per minute.

```json
{ "status": "success", "refresh_due": true, "seconds": 45 }
```

---

### `POST /api/mcp-remote/client`

Creates the OAuth client for the Claude connector dialog, or rotates its secret. Requires a password step-up. No body. The 256-bit secret is returned in this response only; the database keeps its SHA-256 hash. Replacing an existing client revokes every grant and drops pending requests. Limited to 5 requests per minute.

```json
{ "status": "success", "client_id": "mcp-1a2b3c4d5e6f7a8b", "client_secret": "<64-char-hex>" }
```

---

### `POST /api/mcp-remote/pairing`

Opens the 10-minute pairing window in which `/oauth/authorize` accepts a new connection request, and arms the MCP Pairing Window Check job for its end. Requires a password step-up. `409` when Remote Access is off (`Turn on Remote Access first.`) or no client exists (`Create the OAuth client first.`). Opening a window again replaces the previous one. Limited to 10 requests per minute.

```json
{ "status": "success", "pairing": { "open": true, "until_display": "2026-10-21 14:32 BST", "seconds_left": 600 } }
```

---

### `POST /api/mcp-remote/requests/{request_id}/approve`

Approves one pending connection request. Requires a password step-up. Optional JSON body `{ "name": "phone" }`: the name (at most `MCP_KEY_NAME_MAX_CHARS`, 60, characters) is stored on the grant the approval creates; without a body the app is unnamed. `request_id` is the 22-character id from `GET /api/mcp-remote` (anything else is `422`). `409` when the pairing window has closed; `404` when the request is not pending (already decided, expired or unknown). The waiting page of the browser that started it then receives the redirect back to claude.ai. Limited to 20 requests per minute.

```json
{ "status": "success" }
```

---

### `POST /api/mcp-remote/requests/{request_id}/deny`

Denies one pending connection request; its waiting page then says the request was denied. Session and CSRF only, **no step-up** (refusing is the safe direction). `404` when the request is not pending. Limited to 20 requests per minute.

```json
{ "status": "success" }
```

---

### `POST /api/mcp-remote/grants/{grant_id}/revoke`

Revokes one connected app: its access and refresh tokens stop working on the next request, and the app must be approved again to reconnect. Session and CSRF only, **no step-up** (closing access is the safe direction). `grant_id` is the integer `id` from `GET /api/mcp-remote` (anything else, including `0` and negative numbers, is `422`). `404` when the grant is already revoked, expired or unknown. Writes one `mcp_audit_log` row (`credential_kind` `session`, `mcp_method` `dashboard`, `mcp_name` `revoke-grant`, the grant id in `key_id`). Works while Remote Access is off. Limited to 20 requests per minute.

```json
{ "status": "success" }
```

---

### `POST /api/mcp-remote/grants/{grant_id}/name`

Sets or clears the name of one connected app (`mcp_oauth_grants.name`). Requires a password step-up. Body `{ "name": "phone" }`; an empty string or `null` removes the name (the app is then shown as `remote grant #<id>`); the name is at most 60 characters. `grant_id` has the same shape as for revoke; `404` when the app is not connected. Writes one `mcp_audit_log` row (`credential_kind` `session`, `mcp_name` `rename`). Limited to 20 requests per minute.

```json
{ "status": "success", "name": "phone" }
```

---

### `POST /api/mcp-remote/grants/{grant_id}/writes`

Sets the **Changes** flag of one connected app (`mcp_oauth_grants.write_allowed`, default off): whether the app may change the Watchlist and Position Targets when the user's own chat message asks for it. The OAuth scope stays `mcp:read`, so no new approval is needed. Body `{ "enabled": true|false }`; anything else is `422`. **Turning it on requires a password step-up**; turning it off does not. `grant_id` has the same shape as for revoke; `404` for a revoked, expired or unknown app. Takes effect on the next `/mcp` request. Writes one `mcp_audit_log` row (`credential_kind` `session`, `key_id` the grant id, `mcp_name` `writes-on` or `writes-off`). Limited to 20 requests per minute. The app also needs `MCP_WRITES_ENABLED`.

```json
{ "status": "success", "enabled": true }
```

### `POST /api/mcp-remote/grants/{grant_id}/talk`

Sets the **Talk** flag of one connected app (`mcp_oauth_grants.talk_allowed`, default off): whether the app may post Talk messages through `send_talk_message`. The OAuth scope stays `mcp:read`, so no new approval is needed. Body `{ "enabled": true|false }`; anything else is `422`. **Turning it on requires a password step-up**; turning it off does not. `grant_id` has the same shape as for revoke; `404` for a revoked, expired or unknown app. Takes effect on the next `/mcp` request. Writes one `mcp_audit_log` row (`credential_kind` `session`, `key_id` the grant id, `mcp_name` `talk-on` or `talk-off`). Limited to 20 requests per minute. The app also needs `MCP_TALK_ENABLED`.

```json
{ "status": "success", "enabled": true }
```

---

### `POST /api/mcp-remote/grants/{grant_id}/research`

Sets the **Research** flag of one connected app (`mcp_oauth_grants.research_allowed`, default off): whether the app may research tickers through `research_tickers`. The OAuth scope stays `mcp:read`, so no new approval is needed. Body `{ "enabled": true|false }`; anything else is `422`. **Turning it on requires a password step-up** (`403` with `X-Step-Up-Required: 1` otherwise); turning it off does not. `404` with "That app is no longer connected." for a grant that is gone. Takes effect on the next `/mcp` request. Writes one `mcp_audit_log` row (`mcp_name` `research-on` or `research-off`, with the grant id). Limited to 20 requests per minute. The app also needs `MCP_RESEARCH_ENABLED`.

```json
{ "status": "success", "enabled": true }
```

---

### `POST /api/mcp-remote/revoke-all`

Revoke All Remote Access: revokes every grant, closes the pairing window and deletes every connection request (pending or approved), so nothing waiting can still turn into a grant. The OAuth client and its secret are kept. Session and CSRF only, **no step-up**. Writes one `mcp_audit_log` row (`mcp_name` `revoke-all: <n> grants`). Works while Remote Access is off. Limited to 5 requests per minute.

```json
{ "status": "success", "revoked": 2 }
```

---

### `GET /api/mcp-remote/activity`

The last 50 `mcp_audit_log` rows, newest first, for the Recent Activity table of the Remote Access panel (requests to `/mcp`, the OAuth endpoints, refused requests, and the dashboard's own revokes). Session required; the API key and the MCP key are refused. Limited to 120 requests per minute. `credential` is `Key #<id>`, `App #<grant id>`, `Dashboard` or `None`; a dashboard row's `name` carries the grant as `revoke-grant (App #3)`. `address`, `method` and `name` are cleaned, length-capped text (the log never holds a key, token, argument or body) and must be rendered with `textContent`.

```json
{
  "status": "success",
  "events": [
    { "time_display": "2026-10-21 14:30 BST", "credential": "App #3", "address": "160.79.104.5", "method": "tools/call", "name": "get_holdings", "status_code": 200, "duration_ms": 41 }
  ]
}
```

---

### `GET /api/mcp-dash-menu`

The saved Dash menu and the playbooks it may use, for the Settings → MCP Server → Dash Menu panel. Session required; the API key and the MCP key are refused. `text` is the menu in the textarea format (one `Question | playbook` line per question); `playbooks` lists every skill on the MCP Server and every MCP prompt that needs no argument with its `kind` (`skill` or `prompt`) and display `title`. Limited to 60 requests per minute.

```json
{ "status": "success", "text": "Review my portfolio | review_portfolio\nWhat should I buy next? | what-to-buy", "playbooks": [ { "name": "review_portfolio", "kind": "prompt", "title": "Review my portfolio" }, { "name": "what-to-buy", "kind": "skill", "title": "what-to-buy" } ] }
```

---

### `POST /api/mcp-dash-menu`

Replaces the Dash menu (`MCP_DASH_MENU` in `config.json`). Body `{ "text": "..." }`; `text` is required, a string of at most `MCP_DASH_MENU_TEXT_MAX_CHARS` (4,000) characters, a longer or non-string value is `422`. Each non-empty line is `Question | playbook`, the playbook optional. A line with an empty question, a question over `MCP_DASH_MENU_QUESTION_MAX_CHARS` (120) characters or with characters that cannot be shown, an unknown playbook, or more than `MCP_DASH_MENU_MAX_ITEMS` (10) questions is refused whole with `400` and a fixed message naming the line; nothing is cut or saved. Session cookie and CSRF token required; **no password step-up** (operator decision); `X-API-Key` and the MCP key are refused. The assistant sees the new menu on its next `get_dash_menu` call, with no restart. Writes one `mcp_audit_log` row (`mcp_name` `dash-menu changed`). Limited to 10 requests per minute.

```json
{ "status": "success", "text": "Review my portfolio | review_portfolio" }
```

---

### `GET /api/mcp-dash-menu/ai-prompt`

Builds the prompt that the Dash Menu panel's AI button copies for an external AI chat: the current menu, the playbook catalogue with descriptions, the line format and limits, and the operator's accounts and holdings (ticker and company name per account, and the Watchlist count), asking for a better menu to paste back. Session required. Limited to 20 requests per minute.

```json
{ "status": "success", "prompt": "You are helping me tune the Dash menu of my self-hosted portfolio dashboard. ..." }
```

---

### `GET /api/investment-policy`

Returns the investment policy the MCP Server shows to the connected assistant (`data/investment_policy.md`), for the Settings → MCP Investment Policy editor. Session required; the API key and the MCP key are refused. When the file is missing or blank, `text` is the suggested template (`assets/investment_policy_template.md`) and `configured` is `false`; when it exists but cannot be served (longer than `max_chars`, not valid UTF-8, unreadable), `text` is also the template and `load_error` says why (the next save replaces the file).

```json
{ "status": "success", "configured": true, "text": "# My policy\n...", "load_error": null, "max_chars": 50000 }
```

---

### `PUT /api/investment-policy`

Replaces the whole policy file, atomically (temporary file in `data/`, then replace), at the fixed path the MCP Server reads; the assistant sees the new text on its next request. Body `{ "text": "..." }`; `text` is required, a string of at most `INVESTMENT_POLICY_MAX_CHARS` (50,000) characters, and a longer or non-string value is refused whole with `422` (see "Request input limits"). Text that cannot be encoded as UTF-8 is `422` and the file is untouched. Blank text empties the file (`configured: false`). Session cookie and CSRF token required; **no password step-up** (operator decision); `X-API-Key` and the MCP key are refused. Limited to 10 requests per minute. A write failure answers the fixed `500` message and keeps the previous file.

```json
{ "status": "success", "configured": true, "length": 1234 }
```

---

### `POST /api/generate-embed-token`

Generates a new Embed Token (32-byte hex) and persists it to `.env` as `EMBED_TOKEN`, invalidating the previous one. Requires a password step-up (see `POST /api/step-up`).

The embed token bypasses login only for `GET` requests carrying `?embed=true` on the embeddable pages (`/portfolio`, `/watchlist`, `/stock/{ticker}`) — see the auth middleware in `main.py`. It grants no other access (no other page, no `/api/*` endpoint, no non-GET method), unlike the `API_KEY`/`X-API-Key` mechanism, which is limited to the routes in **API key scope**.

The token is returned only in this response; Settings shows it once and afterwards reports only that a token is set.

**Response**

```json
{ "embed_token": "<64-char-hex>" }
```

---

### `POST /api/save-account-email`

Saves the account email address used for password-reset notifications. Requires a password step-up. Stored as `ACCOUNT_EMAIL` in `.env`.

**Request body**

```json
{ "email": "admin@example.com" }
```

---

### `POST /api/save-smtp-settings`

Saves SMTP mail server configuration to `.env`. Takes effect immediately without a restart. Requires a password step-up.

**Headers:** `Content-Type: application/json`

**Request body**

```json
{
  "smtp_host": "smtp.gmail.com",
  "smtp_port": "587",
  "smtp_user": "you@example.com",
  "smtp_pass": "app-password",
  "smtp_from": "noreply@example.com"
}
```

`smtp_pass` is optional and write-only: leave it empty or omit it to keep the stored password, or send `"clear_smtp_pass": true` to empty it.

---

### `POST /api/send-test-email`

Sends a test email to the configured `ACCOUNT_EMAIL` using the current SMTP settings. Returns `400` if `SMTP_HOST` or `ACCOUNT_EMAIL` is not configured. Returns `500` with the fixed detail `Send failed. See the server log for details.` on any SMTP failure; the exception text is only logged, so the route cannot be used to probe which host and port answer. Requires a password step-up.

---

### `POST /api/request-password-reset`

Initiates a self-service password reset. No authentication required — accessible from the login page.

The reply is always the same `200 OK` message, sent immediately: whether the email matched, and whether delivery worked, is never visible to the caller. The work happens after the response is sent. If `email` matches `ACCOUNT_EMAIL` in `.env`, every earlier unused reset link is invalidated and a new one-time token (valid 1 hour) is delivered via:
1. SMTP email — if `SMTP_HOST` and `ACCOUNT_EMAIL` are set in `.env`
2. Nextcloud Talk — if SMTP is not configured or failed and `NEXTCLOUD_URL` is configured (sent directly, not through the notification router, so the link is never written to the log file or in-app notifications)

If neither channel works, a warning without the link is logged and no link is issued anywhere; recover with `python -m ops.reset_admin_password` instead.

**Rate limit:** 3 requests per hour per client address (in memory; resets on restart). Behind nginx every request shares the proxy address, so this is effectively account-wide. Exceeding it returns `429`.

**Request body**

```json
{ "email": "admin@example.com" }
```

**Response**

```json
{ "status": "ok", "message": "If the email matches, a reset link has been sent." }
```

---

### `POST /api/reset-password`

Completes a self-service password reset using a valid reset token. No authentication required.

**Rate limit:** 10 requests per hour per client address (in memory; resets on restart). Exceeding it returns `429`.

**Request body**

```json
{
  "token": "<token from reset link>",
  "new_password": "newpassword99",
  "confirm_password": "newpassword99"
}
```

**Error responses**

| Status | Condition |
|--------|-----------|
| `400` | Invalid, expired, or already-used token; mismatched passwords; fewer than 12 characters; common password |

On success the session epoch is raised (every browser is signed out) and the failed-login lockout is cleared.

---

## 14. System & Infrastructure

### `GET /api/workflow-monitor/status`

Returns the scheduled-job dependency graph and detected scheduling conflicts for the Settings → Workflow Monitor panel and the Dependency Graph page (`GET /workflow-monitor/graph`, a navbar-less tool window that fetches this endpoint itself). Read-only.

**Request body:** none

**Response**

```json
{
  "status": "success",
  "nodes": [
    {
      "id": "ml_inference_job",
      "label": "Daily ML Inference",
      "category": "ml",
      "engine": "ml/ml_inference_engine.py",
      "produces": ["ml_predictions"],
      "consumes": ["quant_signals", "ml_model"],
      "enabled": true,
      "status": "green",
      "status_reason": "ok",
      "last_run": "2026-06-13 01:30",
      "last_run_display": "13 Jun 2026, 02:30",
      "next_run_display": "14 Jun 2026, 02:30",
      "avg_duration_sec": 92.4,
      "last_status": "success",
      "schedule": { "weekdays": [0, 1, 2, 3, 4], "minute_of_day": 90 }
    }
  ],
  "edges": [
    { "from": "overnight_quant_scan_job", "to": "ml_inference_job", "via": "quant_signals" }
  ],
  "conflicts": [
    {
      "type": "overlap_risk",
      "severity": "warning",
      "job_id": "ml_inference_job",
      "related": "overnight_quant_scan_job",
      "message": "Daily ML Inference starts 30 min after Daily Quant Screener (Portfolio & Watchlist), but it typically runs ~45 min — it may still be running."
    }
  ]
}
```

A chained job (a node with `chained_from`, e.g. Sector-Relative Momentum after the Quantamental Analysis Engine) has no `schedule` and also carries `chained_from_label` and `chained_from_last_success` (the parent's last successful run time, or `null`). It is `red` with `status_reason` `overdue` when the parent succeeded after the chained job's last run and more than max(1 hour, 2 x its average runtime) has passed; a never-run chained job is `amber` with `never_run`.

Most nodes are scheduled jobs (`status` of `green`/`amber`/`red`/`disabled`). Two `status` values represent non-job processes that are always `enabled: true` with no `schedule`: `external` (a data source outside the scheduler, e.g. Yahoo Finance) and `manual` (a hand-entered data source, e.g. Built-in Accounts' Manual Account Entry / Trading / Pension / House nodes).

`status` per node is one of `green` / `amber` / `red` / `disabled`. `conflicts[].type` is one of `overlap_risk`, `backwards_ordering`, `disabled_upstream`, `stale_never_run`, `last_run_error`; `severity` is `critical` / `warning` / `info`.

---

### `GET /api/workflow-monitor/timeline`

Returns the data behind the Job Scheduling Timeline page (`GET /workflow-monitor/timeline`, a navbar-less tool window opened from the Workflow Monitor Dependency Graph page or the Open Job Scheduling Timeline button on the Settings Workflow Monitor card). Session auth, read-only.

**Query parameters**

| Param | Default | Description |
|---|---|---|
| `start` | Monday of the current local week | Window start, `YYYY-MM-DD`, in `USER_TIMEZONE` |
| `days` | `7` | Window length, `1`-`14`. When the window contains the current time, the response `days` is stretched so planned runs reach at least 7 days past now, up to 14 |
| `overrides` | none | JSON object of job id to `HH:MM`, at most `TIMELINE_OVERRIDES_MAX_CHARS` (4,000) characters. The planned schedule is drawn with those start times in place of the configured ones (the Resolve Conflicts preview); nothing is stored |

An invalid `start`, an out-of-range `days` or malformed `overrides` returns `422`.

**Response**

```json
{
  "status": "success",
  "timezone": "Europe/London",
  "window": { "start": "2026-06-08 00:00:00", "end": "2026-06-15 00:00:00", "now": "2026-06-10 09:12:00" },
  "ordering": [
    { "before": "overnight_quant_scan_job", "after": "ml_inference_job", "via": ["quant_signals"], "against_flow": false }
  ],
  "jobs": [
    {
      "id": "ml_inference_job", "label": "Daily ML Inference", "category": "ml",
      "row": "scheduled", "group": "main", "max_fires_per_day": 1, "sequence": 1,
      "avg_duration_sec": 92.4, "planned_duration_sec": 95.0, "recent_max_sec": 130.0,
      "status": "green", "status_reason": "ok", "running": false,
      "settings_anchor": "ml-ai-card",
      "upstream": ["Daily Quant Screener (Portfolio & Watchlist)"], "downstream": [],
      "upstream_ids": ["overnight_quant_scan_job"], "downstream_ids": [],
      "history_from": "2026-05-12 02:30:00",
      "frequency": "Daily at 02:30",
      "next_run": "2026-06-11 02:30:00", "next_run_end": "2026-06-11 02:31:32",
      "reschedule": { "config_key": "ML_INFERENCE", "field": "TIME", "input_id": "ML_INFERENCE_TIME", "editable": true }
    }
  ],
  "blocks": [
    { "job_id": "ml_inference_job", "start": "2026-06-10 02:30:00", "end": "2026-06-10 02:31:32",
      "whisker_end": "2026-06-10 02:32:10", "overlap_with": [] }
  ],
  "bands": [
    { "job_id": "intraday_dip_scan_job", "start": "2026-06-10 07:00:00", "end": "2026-06-10 21:59:00", "fires": 450 }
  ],
  "runs": [
    { "job_id": "ml_inference_job", "start": "2026-06-09 02:30:00", "end": "2026-06-09 02:31:32",
      "duration_sec": 92.0, "status": "success", "trigger": "scheduled" }
  ],
  "dependencies": [
    { "from": "overnight_quant_scan_job", "to": "ml_inference_job", "via": ["quant_signals"],
      "producer_start": "2026-06-10 01:00:00", "producer_end": "2026-06-10 02:00:00",
      "consumer_start": "2026-06-10 02:30:00", "gap_min": 90.0,
      "producer_next_start": "2026-06-10 01:00:00", "producer_next_end": "2026-06-10 02:00:00",
      "overlap": "ok", "backwards": false, "recent_overrun": false, "margin_min": 2 }
  ]
}
```

* All times are `USER_TIMEZONE` wall-clock strings (`YYYY-MM-DD HH:MM:SS`).
* `jobs[].row` is `scheduled` for jobs that run at most once a day (one chart row each) and `frequent` for jobs that run more than once a day (drawn as `bands` below a separator). `blocks[].end` is the start plus the job's latest successful run time, `planned_duration_sec` (the mean when no run is stored; at least 60 s); `whisker_end` is the start plus the longest of the last 5 successful runs (`recent_max_sec`) when that is longer, otherwise `null`. `upstream`/`downstream` list job labels; `upstream_ids`/`downstream_ids` list the same jobs as job ids.
* `jobs[].group` is `frequent` (runs more than once a day), `main` (the job that feeds the most other jobs, the Quantamental Analysis Engine, every job downstream of it, and the rest of that linked group including the jobs that feed it), `linked` (any other group of jobs linked by `JOB_GRAPH` produces/consumes data flow) or `lone` (no links to other jobs). `jobs` is listed `frequent` jobs first, then by `sequence`.
* `jobs[].sequence` is the job's row position among once-a-day and weekly jobs (integer, 0 first): the `main` group first (the main engine first, every job downstream of it depth-first, where a job sits under the last of the jobs it takes data from and the jobs that use its data follow it in order of how soon they start after it, then the rest of the group, including the jobs that feed the main engine, below it), then `linked` groups by time of day, then `lone` jobs. A dependency cycle is broken only at a job on the cycle, the one that runs earliest in the day. `sequence` is `null` for `frequent` jobs. The page draws rows in this order with a thick line between groups.
* `ordering` lists the producer-before-consumer pairs between once-a-day and weekly jobs: `before` must run before `after`, `via` names the artifacts handed over, and `against_flow` is true where the producer's row sits below its consumer's row, which is expected for the main engine's feeders and where a dependency cycle is broken. A reschedule must keep every pair in time order so a job is never moved before a job it takes data from.
* `runs` come from `scheduler_run_history` (last 20 runs per job). `jobs[].history_from` is the start of the oldest kept run when a job has the full 20 runs (earlier time has no history), otherwise `null`. Planned blocks in the past use the current schedule.
* `dependencies[].overlap` is one of `ok` / `tight` / `violation` / `unknown`, decided by `scheduling.scheduler_monitor.classify_dependency_gap`, the same classifier the Workflow Monitor conflict check uses. `margin_min` is the safety margin (2 min). `backwards` follows the Workflow Monitor rule: the producer runs within 240 min after the consumer and last ran more than 240 min before it, or runs within 24 hours after it and last ran 5 to 7 days before it (a weekly pair in the wrong order), except weekly-to-daily edges, data loops between equally frequent jobs and artifacts another enabled job wrote shortly before. `recent_overrun` is true when the producer's longest recent run would still be running when the consumer starts. `gap_min` and `producer_start` are `null` when no producer run falls in the 8 days before the consumer. `producer_next_start` is the producer's first run at or after `consumer_start` (`null` when none is planned in the window) and `producer_next_end` is its expected end (`null` when the run time is unknown); the page draws a `backwards` arrow from that run, down from the end of its block and then left into the job that runs too early.
* `jobs[].frequency` is the schedule in plain words, from the job's trigger: `Every 15 min`, `Every 6 hours`, `Every 1 day`, `Every 4 hours from 02:30` (six or more runs a day, evenly spaced around the clock), `Daily at 22:00`, `Daily at 08:00, 13:00, 18:00`, `Weekdays (Mon–Fri) at 23:05`, `Weekly on Sunday at 03:00`, `Mon, Wed, Fri at 06:30`, `Monthly on day 1 at 04:00`, `Every 2 min, 07:00–21:59, weekdays (Mon–Fri)`, for a job inside a daily window `Every 5 hours, 08:12–18:12, weekdays (Mon–Fri)` (or `Every hour, …`, `Every 90 min, …`) and `At 09:12, weekdays (Mon–Fri)` when the window holds one run, or `Several times a day (<hour> h, minute <minute>), <days>`; `null` when the trigger cannot be read. `jobs[].next_run` is the scheduler's next run time and `jobs[].next_run_end` is that time plus `planned_duration_sec`; `next_run` is `null` when the job is not scheduled and `next_run_end` is `null` when `next_run` is `null` or the run time is unknown.
* `jobs[].reschedule` is `null` for jobs without a Settings schedule key; otherwise it names the `config.json` `SCHEDULING` key and the `TIME` field, `input_id` is the Settings time field, and `editable` is true only for single-time daily or weekly jobs that have such a field, excluding the Quantamental Analysis Engine. The page never saves a schedule.

---

### `GET /api/workflow-monitor/resolve`

Proposes start times that clear the scheduling conflicts of the Workflow Monitor (the Resolve Conflicts button on the Settings Workflow Monitor card and in the Job Scheduling Timeline toolbar). Session auth, read-only: it changes no schedule and needs no step-up.

**Response**

```json
{
  "status": "success",
  "moves": [
    { "job_id": "risk_orchestrator_job", "label": "Risk Orchestrator Scan", "config_key": "RISK_ORCHESTRATOR",
      "input_id": "RISK_ORCHESTRATOR_TIME", "from": "23:10", "to": "23:55" }
  ],
  "resolved": [ { "type": "backwards_ordering", "severity": "warning", "job_id": "risk_orchestrator_job", "related": "xray_risk_cache_job", "message": "..." } ],
  "remaining": [ { "type": "overlap_risk", "severity": "critical", "job_id": "...", "related": "...", "message": "...", "reason": "..." } ],
  "introduced": []
}
```

* `moves` lists the changed start times (`HH:MM`, `USER_TIMEZONE`); `input_id` is the Settings time field to fill. `resolved` are conflicts the moves clear, `remaining` conflicts they cannot clear (each with a `reason`), `introduced` conflicts the moves would create.
* The resolver (`scheduling.schedule_resolver`) takes a move only when it lowers the weighted conflict count (critical 3, warning 2, info 1). It changes only the start time of a job with a single daily time and a Settings time field, within the same day, and never the Quantamental Analysis Engine.

---

### `POST /api/maintenance/run`

Triggers the weekly `MaintenanceEngine` as a background task. Returns immediately; progress is visible in the Notifications panel. The run removes scheduler execution-history rows older than the newest 20 entries for each job.
The same run restores URTH and VWRL.L to the built-in Watchlist if either is missing, so the nightly Quantamental Analysis Engine continues refreshing the Pension benchmark series. For each ticker with no existing notes, it adds a Pension benchmark reminder visible on Stock Detail; existing notes are left untouched.

**Request body:** none

**Response**

```json
{ "status": "success", "message": "Maintenance job started." }
```

---

### `POST /api/maintenance/dry-run`

Scans the data directories exactly as `MaintenanceEngine.garbage_collect_files()` would, but deletes nothing. Returns a preview of what would be removed.

**Request body:** none

**Response**

```json
{
  "status": "success",
  "days_to_keep_files": 60,
  "active_tickers_count": 4150,
  "would_delete": [
    { "file": "historical/AAPL.parquet", "ticker": "AAPL", "age_days": 90 }
  ],
  "would_keep_fresh": [
    { "file": "historical/TSLA.parquet", "ticker": "TSLA", "age_days": 5, "reason": "only 5d old (threshold: 60d)" }
  ],
  "summary": {
    "delete_count": 1,
    "keep_active_count": 4149,
    "keep_fresh_count": 1
  }
}
```

---

### `POST /api/backup/run`

Triggers an Automated Backup as a background task using the currently saved `SCHEDULING.BACKUP` config (location, components, retention). Returns immediately; the result (success/error, archive size) is dispatched via the Notification Router (`backup_status` source) and recorded in `backup_history`.

A scheduled or manual run is listed under Active Jobs as "Automated Backup", so a normal restart is refused until it ends. Runs are serialised. The archive is written as `backup_YYYYMMDD_HHMMSS.tar.gz.partial` and renamed once complete and hashed; the next run deletes any leftover `.partial` file. When the service stops during a backup, the next start removes the leftover work folder and `.partial` file, records an `error` row in `backup_history` and sends a `backup_status` Error.

**Request body:** none

**Response**

```json
{ "status": "success", "message": "Backup started in the background. Check System Notifications for the summary." }
```

---

### `GET /api/backup/status`

Returns the most recent backup run plus the list of archives currently stored at the configured destination — feeds both the Backup Status diagnostics sub-panel and the Recovery file-selector dropdown.

**Response**

```json
{
  "status": "success",
  "last_backup": {
    "started_at": "2026-06-28 03:30:00", "finished_at": "2026-06-28 03:30:05",
    "trigger_type": "scheduled", "location_type": "local", "destination": "/app/backups",
    "components": "data,models,database", "filename": "backup_20260628_033000.tar.gz",
    "size_bytes": 1048576, "status": "success", "error_message": null
  },
  "stored_count": 7,
  "stored_size_bytes": 7340032,
  "backups": [
    { "filename": "backup_20260628_033000.tar.gz", "size_bytes": 1048576, "mtime": "2026-06-28 03:30:05", "hash_recorded": true }
  ]
}
```

Only names matching `backup_YYYYMMDD_HHMMSS.tar.gz` that are regular files (not symlinks) are listed, counted for retention or restorable, so an unfinished `.partial` archive is none of these. `hash_recorded` is `false` for an archive with no SHA-256 in `backup_history` or in `backup_hashes.json` (an archive with no checksum, or one on a rebuilt host); restoring it needs `trust_unhashed`. When the live database cannot be read, the list still loads and `hash_recorded` comes from `backup_hashes.json` alone. `last_backup` ignores `adopted` rows (see restore below).

---

### `POST /api/backup/restore`

Extracts the named archive back into place, overwriting the live database, data files, and models with whatever components that archive contains. **Destructive — requires a password step-up (see `POST /api/step-up`).** Restart the service afterward so in-memory caches reload the restored data.

**Request body**

```json
{ "filename": "backup_20260628_033000.tar.gz", "trust_unhashed": false }
```

`trust_unhashed` (optional, default `false`) is the disaster-recovery override: it lets an archive with **no** recorded SHA-256 restore. It never overrides a recorded hash that does not match.

The archive is checked against both records of its SHA-256, `backup_history` and `backup_hashes.json` in the app folder; when the live database cannot be read, the file alone is used. A damaged `backup_hashes.json` is renamed to `backup_hashes.json.damaged` and a new one is started. A lock error on the live database is never read as "no hash": the restore fails. The in-app restore covers partial damage while the app still runs; when the database cannot be read at all, the service does not start and sign-in and the password step refuse, so restore by hand (`system_recovery_and_architecture.md`).

**Response**

```json
{ "status": "success", "message": "Restore completed from backup_20260628_033000.tar.gz. Restart the service so all in-memory caches reload the restored data." }
```

Verification happens before any live file changes, and every refusal returns `400` with a fixed `message`:
- the name is not exactly `backup_YYYYMMDD_HHMMSS.tar.gz`;
- the archive's SHA-256 does not match the one in `backup_history` or in `backup_hashes.json`;
- neither record has a SHA-256 and `trust_unhashed` is not set (the message shows the file's SHA-256, and says so when the live database cannot be read);
- the archive holds the database and the live database gives a lasting disk I/O error before the swap (retried after 0.5, 1 and 2 s);
- a member is outside `data/` and `models/`, or is anything but a regular file or directory (links, devices);
- `data/analysis.db` fails `PRAGMA integrity_check`.

Members are extracted with `filter="data"`. `data/analysis.db-wal` and `-shm` are never extracted. The database is staged next to the live file, the live `-wal` is checkpointed into the live database, the staged copy is swapped in atomically, and the live `-wal`/`-shm` are removed. `backup_history` rows the restored database lacks are carried forward when the live history is readable; `backup_hashes.json` keeps the hashes in either case. When the archive holds the database, the staged copy also has every OAuth grant revoked, the pairing window closed and every connection request deleted before anything live changes (an older backup would otherwise bring revoked Remote Access tokens back to life); the in-memory token cache is dropped after the swap and one `mcp_audit_log` row `restore: <n> grants revoked` is written. An archive from before the OAuth tables skips this. A `trust_unhashed` restore records the archive's computed hash as a `trigger_type: "adopted"` row, so later restores verify normally. A missing archive or an extraction failure returns `500` with `status: "error"`.

Scheduled job firing is paused for the whole restore and resumed afterward, whatever the outcome. If a job is already running (the Active Jobs list, or a run that has started but not yet reached it), or another restore is running, nothing is touched and the response is `409` with `status: "busy"` and a `message` naming the running job(s), the same shape as `POST /api/system/restart`: a running job holds connections to the database file being replaced and would lose its later writes. The running-jobs check and the start of the restore happen under one lock, so no job can start between them. For the whole restore every manual job trigger (`409`, see *Job already running*), `POST /api/system/restart` and `POST /api/system/force-restart` (`409`) are refused, and a scheduled firing that was already submitted is dropped with a warning in the log. Three more guards cover the work that does not go through `run_manual_job`:

- **A queued restart.** `POST /api/system/restart` and `POST /api/system/force-restart` register the restart (`scheduling.scheduler_engine.claim_restart()`) under the same lock as the restore claim, and the registration lasts until the restart signals shutdown, its dependency install fails or it is postponed for a running job. While one is registered the restore answers `409` naming "Service restart", so a restart queued before the restore (including a dependency install of up to 30 minutes) cannot kill the process mid-restore. A restart requested during a restore is answered `409` (above).
- **MCP writes.** While an MCP change, a Talk message send, a research row insert or a research ticker refresh is in progress (`scheduling.scheduler_engine.mcp_write_claim()`, checked under the same lock), the restore answers `409` naming "MCP Server write". Those MCP calls in turn refuse with "A restore is in progress; try again later." while a restore runs.
- **State-changing requests.** For the whole restore every non-`GET` request under the Built-in Accounts routes (`/api/accounts/*`, including the Home Assistant `POST /api/accounts/refresh-now` and `POST /api/accounts/holding-price-limit`), `POST /api/watchlist/add`, `POST /api/strategy-backtester/run` and `POST /api/strategy-backtester/stamp-duty` is answered `409` with `status: "busy"` and the restore-in-progress message, before anything is written or queued (`api.deps.refuse_writes_during_restore`). A change accepted then would be written to the database about to be replaced. `GET` requests are served.
- **Database connections.** The restore holds new connections at a gate and waits up to 30 s for the open ones (web requests, cache-refresh workers, tasks queued earlier) to close, before it extracts any file. If they stay open the response is `409` with `status: "busy"`, a fixed `message` ("the dashboard still has database connections open") and no live file changed; retry shortly. A request that opens a connection while the gate is closed waits, up to 60 s, and then fails with a fixed error. When another process's activity keeps the checkpoint of the live database from completing within 20 s, the `409` message is "Cannot restore: another program is using the database file. Close it, then try again." See *Database File Swap Gate* in `db_schema_and_architecture.md`.

Restart the service after the restore as above, so in-memory caches reload.

---

### `GET /api/system/metrics`

Returns a comprehensive diagnostic snapshot of the system: universe coverage, ML model state, storage, and macro data counts. It never unpickles a model: the ML feature statistics come from `models/feature_stats.json` and each anomaly model's age from its `.trained-at.json` sidecar.

**Response**

```json
{
  "status": "success",
  "universe": {
    "total": 4250,
    "index": 600,
    "freetrade": 1100,
    "sp500": 503,
    "ftse": 100,
    "coverage": {
      "stock_signals": 495,
      "quant_signals": 482,
      "asset_profiles": 598
    },
    "json_trackers": {
      "portfolio": 12,
      "watchlist": 28,
      "blacklist": 3
    },
    "fundamentals_files": 610
  },
  "ml": {
    "ensemble": {
      "exists": true,
      "mtime": "2026-05-25 09:15:00",
      "size_mb": 18.4
    },
    "feature_count": 21
  },
  "infra": {
    "cpu": [0.45, 0.38, 0.30],
    "disk_used_gb": 42.1,
    "disk_total_gb": 500.0,
    "disk_pct": 8.4,
    "db_size_mb": 54.2,
    "hist_size_mb": 380.5,
    "hist_cnt": 4250,
    "intra_size_mb": 95.2,
    "intra_cnt": 4250
  },
  "state": {
    "macro_ind": 850,
    "macro_cal": 320,
    "notes_pending": 3,
    "notes_sent": 1240
  },
  "nextcloud_talk": {
    "sent": 18,
    "failed": 2,
    "state": "ok",
    "last_error": null
  },
  "mcp": {
    "connected_apps": 1,
    "pending_requests": 0,
    "pairing_open": false,
    "requests_24h": 412,
    "refused_24h": 3
  },
  "memory": {
    "taken_at": "2026-11-04 12:00:00",
    "rss_mib": 1709.4,
    "rss_anon_mib": 852.1,
    "rss_file_mib": 817.3,
    "rss_peak_mib": 1763.5,
    "anon_huge_mib": 456.0,
    "available_mib": 6320.0,
    "total_mib": 7947.0,
    "glibc_in_use_mib": 310.2,
    "glibc_free_held_mib": 41.8,
    "arrow_backend": "jemalloc",
    "arrow_mib": 12.5,
    "python_blocks": 1480232,
    "gc_gen2_collections": 38,
    "threads": 35,
    "uptime_hours": 0.2
  }
}
```

`memory` is a fresh sample of the dashboard process (`memory_helpers.sample()`), the same figures the Process Memory Telemetry job writes to `app.log` every 15 minutes. All sizes are MiB. A figure the platform cannot report (the `/proc` split and `mallinfo2` exist on Linux/glibc only; the Arrow pool is read only if `pyarrow` is already loaded) is `null`, never `0`. `glibc_free_held_mib` is free space inside the C allocator's arenas (fragmentation). It still counts pages `malloc_trim()` has already returned to the OS, so it does not show how much memory the process holds: judge that by `anon_mib`.

`nextcloud_talk` feeds the Nextcloud Talk row of the System Diagnostics panel: the messages sent and failed today (UTC day, from `nextcloud_talk_stats`; the counters restart at UTC midnight) and `state`: `failing` when the last send of the day failed (`last_error` is then `HTTP <status>` or the exception class, never a URL), `ok` when it succeeded, `idle` when nothing was sent yet today. A missing Talk configuration is not an attempt and does not count.

`mcp` feeds the two MCP rows of the System Diagnostics panel: live (unrevoked, unexpired) Remote Access grants, unexpired pending connection requests, whether the pairing window is open, and the `mcp_audit_log` rows of the last 24 hours (`requests_24h` leaves out the dashboard's own revoke rows and the cap's summary rows; `refused_24h` counts `401`, `403` and `429`). Counts only, no addresses.

---

### `GET /api/system/fundamentals-freshness`

Session-authenticated and read-only. Feeds the Fundamentals Freshness table in Settings → System Diagnostics: the age of the Yahoo fundamentals dumps (`data/fundamentals/*.json`, by file modification time) for the tickers the fundamentals refresh would fetch. Blacklisted, ignored and Yahoo-excluded tickers are left out.

```json
{
  "status": "success",
  "rows": [
    {"key": "portfolio_watchlist", "label": "Portfolio & Watchlist", "tickers": 120, "current": 110, "due": 8, "overdue": 1, "expired": 0, "no_dump": 1, "status": "red"}
  ],
  "attention": [{"ticker": "ABC", "group": "Index universe (others)", "state": "overdue", "age_days": 14}],
  "attention_total": 1,
  "scope_available": true,
  "thresholds": {"refresh_days": 6, "overdue_days": 10, "max_age_days": 21},
  "last_run": {"started_at": "2026-01-01 02:10:00", "finished_at": "2026-01-01 02:40:00", "due": 300, "refreshed": 298, "stopped_early": false, "rate_limits": 0, "finished_display": "2026-01-01 02:40"}
}
```

| Field | Description |
|---|---|
| `rows` | One object per row: Portfolio & Watchlist, Index universe (others), Other scan scope, Total. Index universe counts only the index stocks inside the Quant Scan scope (Freetrade listings while Freetrade Only Mode is on). `current` is a dump up to `refresh_days` old, `due` up to `overdue_days` (or an index ticker without a dump that joined after the last refresh run started, for at most `overdue_days`), `overdue` up to `max_age_days`, `expired` older (figures hidden from every reader), `no_dump` has no file. `status` is `red` (any `expired`, or `no_dump` in the first two rows), `amber` (any `overdue`) or `green`; `no_dump` in Other scan scope is by design: it never changes the status and is left out of the Total row's `no_dump`, so the Total's buckets add up to less than its `tickers` |
| `attention` | Tickers needing attention: missing dumps in the first two rows first, then overdue/expired, oldest first; at most `FUNDAMENTALS_FRESHNESS_LIST_MAX` (200) entries. `age_days` is null for a missing dump |
| `attention_total` | Number of tickers needing attention before the list cap |
| `scope_available` | `false` when the scan scope could not be listed |
| `thresholds` | `FUNDAMENTALS_REFRESH_DAYS`, `FUNDAMENTALS_OVERDUE_DAYS`, `FUNDAMENTALS_MAX_AGE_DAYS` |
| `last_run` | Latest row of `fundamentals_refresh_runs`, or `null` before the first run. `refreshed` is `null` with `due` when the run could not list due dumps |

File age shows when a dump was written, not whether Yahoo's figures changed.

---

### `GET /api/system/checks`

Returns the current list of active system-health warnings and errors detected by the System Check Engine. Called on every Settings page load to populate the top-of-page banner.

**Authentication:** none required (read-only)

**Response**

```json
{
  "status": "success",
  "issues": [
    {
      "key": "ml_training_without_backfill",
      "level": "warning",
      "message": "Global Model Training (Walk-Forward) is scheduled but Historical Data Backfill & Sync is disabled. ..."
    }
  ]
}
```

`issues` is an empty array when no problems are detected. Each issue has:

| Field | Type | Description |
|---|---|---|
| `key` | string | Machine-readable identifier (`ml_training_without_backfill`, `ml_training_before_backfill`, `low_inference_coverage`) |
| `level` | `"warning"` \| `"error"` | Severity |
| `message` | string | Human-readable description with remediation hint |

---

### `GET /api/system/market-status`

At-a-glance market/system status for the Home Assistant integration's sensors. `us_market_open`/`uk_market_open` use `markets.market_session_helpers.is_exchange_open("NYSE"/"LSE")`, which first vetoes via `time_engine.is_exchange_holiday()` (backed by `exchange_calendars` — the one canonical holiday source for every exchange, not just these two), then prefers the live Yahoo `marketState` cached from that exchange's proxy index ticker (`^GSPC` for NYSE, `^FTSE` for LSE, refreshed into `market_pulse_cache.market_state` by `fetch_and_save_pulse()`) — `market_state == "REGULAR"` means open — falling back to `time_engine.is_trading_session(exchange)` (itself holiday-vetoed, and using the actual daily open/close `exchange_calendars` reports for NYSE/LSE, including early closes like the day after Thanksgiving, rather than a fixed static hour) only when no live state has been cached yet (e.g. immediately after a fresh install, before the first market-pulse fetch). This endpoint self-triggers a background `fetch_and_save_pulse()` for whichever of the two proxy tickers has a missing/stale (>5 min) `market_state` (`markets.market_pulse.proxy_tickers_needing_refresh()`) — the same self-refresh pattern `GET /api/market-pulse` and the accounts endpoints already use — so a caller that only ever polls this endpoint (e.g. Home Assistant, with no browser dashboard open to drive `/api/market-pulse`'s own JS polling) still keeps the cache warm rather than depending on something else fetching those two tickers. It also warms the full Markets registry (`markets.market_pulse.registry_tickers_needing_refresh(markets_engine.registry_lookup_tickers())`) — unlike the proxy self-heal above, an already-cached registry ticker is additionally gated on `markets.market_session_helpers.is_ticker_quote_settled()` for its own exchange, not refreshed on age alone, so this poll can't itself pull a not-yet-representative delayed quote the instant a tile's exchange opens; see `assets/markets_page.md` §10. `yahoo_ok` reflects real Yahoo Finance call history from `db.data_sources.call_stats("yahoo", ...)` (at least one `ok` call, one that brought data, recorded on the most recent tracked day; a day with only calls answered without data, as just after midnight UTC, leaves it to the day before), not the in-process cache hit-rate, which reads 0% right after every server restart regardless of Yahoo's actual health. `system_ok` is `len(issues) == 0` from the same System Check Engine used by `GET /api/system/checks`.

**Authentication:** none required beyond the global `X-API-Key`/session middleware (read-only)

**Response**

```json
{
  "status": "success",
  "us_market_open": true,
  "uk_market_open": false,
  "yahoo_ok": true,
  "system_ok": true
}
```

---

### `POST /api/system/git-pull`

Pulls the latest code from the Git remote. The raw git output is written to the server log, never returned: a failed pull answers `500` with the fixed message `Git pull failed. See the server log for details.`. The success `message` is built from the pulled commits (`git log --first-parent`) and the diff of the pre-pull and post-pull commits (`git diff --name-only`): it reads `Update successful. <C> commit(s) pulled, <F> file(s) changed.` followed by a `Pull requests:` section (`• #N <PR title>`, taken from squash-merge subjects ending in `(#N)` and `Merge pull request #N` commits) and a `Direct commits to main:` section (`• <sha> <subject>` with that commit's changed files beneath it), or is `Already up to date.` when the checked-out commit did not move. Also diffs the pre-pull and post-pull commits to detect whether `requirements.lock` changed (the hashed lock generated from `requirements.txt`; a change to `requirements.txt` alone installs nothing); if so, `requirements_changed` is `true` and a pending flag is set so the next restart (see below) reinstalls dependencies automatically before shutting down. When the pull changes the pin of a model library (scikit-learn or XGBoost, `MODEL_BREAKING_PACKAGES`), `model_library_changes` lists one `{package, from_version, to_version}` entry per changed library (an empty list otherwise) and the message names each as `package from → to` and warns that affected model retraining begins automatically within seconds of the restarted app starting.

**Automatic restart.** Templates and static files are read from disk per request, so a pulled template that needs a new config key fails with a 500 against the old process until it restarts. A pull that changed any file other than `*.md` or files under `assets/`, `tests/` or `.github/` therefore restarts the service right away through the same path as `POST /api/system/restart` (dependency reinstall first when needed), and the response carries `restarting: true` (and `installing: true` while a reinstall runs first). A pull that changed only documentation or tests answers `No restart needed: only documentation or tests changed.` with `restarting: false`. No restart is started while a scheduled or manual job is running (the message names the job and says pages may fail until the service restarts, and the Settings Restart pending banner stays), during a backup restore, or while a dependency install is running (the message carries that refusal). A pull made while a job or a backup restore runs and a postponed restart is already waiting gives that wait the full 6 hours again, and the message says that the waiting restart puts the pulled code live. Before pulling, the Settings button shows the same confirmation as the restart buttons, then waits and reloads the page once the service is back.

**Requires:** a password step-up (see `POST /api/step-up`).

**Query parameter:** `apply_now` (bool, default `false`). `true` discards any planned Scheduled Dependency Update and pulls at once.

**Request body:** none

**Scheduled Dependency Update.** Unless `apply_now` is `true`, the route first reads the `requirements.lock` the upstream branch carries (`git fetch` then `git show`; nothing is merged). When that lock changes the pinned version of `scikit-learn` or `xgboost` (`constants.MODEL_BREAKING_PACKAGES`), nothing is pulled: the update (pull, dependency reinstall, restart and the retraining the startup compatibility scan queues) is planned as the one-off `scheduled_dependency_update_job` for the first quiet stretch. The stretch starts at least 10 minutes ahead and within 7 days (`SCHEDULED_UPDATE_HORIZON_DAYS`), is long enough for the install allowance (`SCHEDULED_UPDATE_INSTALL_ALLOWANCE_SEC`, 30 minutes) plus the longer of the mean and the last five run times of Global Model Training times 1.2, and has no planned run of a job whose typical run is 300 seconds or longer; when none fits, the plan is the end of the horizon. The answer then carries `scheduled_update` (`scheduled_for` in display time, `changes` as `{package: {from_version, to_version}}`) with `requirements_changed`, `restarting` and `installing` all `false`. A second pull replaces the plan. If the upstream lock cannot be read, the pull proceeds. At the planned time a running job moves the update back 10 minutes (`SCHEDULED_UPDATE_RETRY_SEC`); a failed pull is planned again with an Error notification. The plan is stored in `scheduled_dependency_update` and re-armed after a restart.

**Response (success)**

```json
{
  "status": "success",
  "message": "Update successful. 2 commit(s) pulled, 2 file(s) changed.\n\nPull requests:\n• #123 Example pull request title\n\nDirect commits to main:\n• abc1234 Example direct commit\n   · static/js/app.js\n\nRestarting the service so the pulled code takes effect.",
  "restarting": true,
  "installing": false,
  "requirements_changed": false,
  "model_library_changes": []
}
```

When the update is held back, the body is `{"status": "success", "message": "Not pulled yet: ...", "scheduled_update": {"scheduled_for": "2000-01-02 03:00:00", "changes": {"scikit-learn": {"from_version": "1.0.0", "to_version": "1.1.0"}}}, "requirements_changed": false, "restarting": false, "installing": false}`.

---

### `GET /api/system/scheduler-jobs/{job_id}/runs`

Returns up to the latest 20 executions for a job shown in Settings → System Diagnostics → Master APScheduler Matrix. Scheduled executions and mapped **Run Now** actions use the same history. Start and finish values are stored as UTC and returned with local-time display fields.

**Response**

```json
{
  "status": "success",
  "job_id": "ml_training_job",
  "job_label": "Global Model Training (Walk-Forward)",
  "runs": [
    {
      "id": 42,
      "job_id": "ml_training_job",
      "started_at": "2026-09-30 01:30:00",
      "finished_at": "2026-09-30 01:31:32",
      "started_at_display": "2026-09-30 02:30 BST",
      "finished_at_display": "2026-09-30 02:31 BST",
      "duration_sec": 92.4,
      "trigger_source": "scheduled",
      "status": "success",
      "error_detail": null
    }
  ]
}
```

Returns HTTP **404** when `job_id` is not present in the scheduler manifest.

---

### `GET /api/system/active-jobs`

Returns a snapshot of the jobs registered in Active Jobs. The registry is updated in-memory by each job function; it is cleared on restart. A tracked job run that is not registered there still blocks a restart (see `POST /api/system/restart`), so a restart can be refused while `active_jobs` is empty; `restart_blocked_by` lists every job that blocks one.

**Response**

```json
{
  "status": "success",
  "busy": true,
  "active_jobs": {
    "Global Model Training (Walk-Forward)": "2026-06-10T14:32:01",
    "Daily Quant Screener (Portfolio & Watchlist)": "2026-06-10T14:28:45"
  },
  "active_job_avg_sec": {
    "Global Model Training (Walk-Forward)": 1840.2,
    "Daily Quant Screener (Portfolio & Watchlist)": null
  },
  "restart_blocked_by": ["Global Model Training (Walk-Forward)", "Daily Quant Screener (Portfolio & Watchlist)"],
  "restore_in_progress": false,
  "boot_id": "9f86d081884c7d65",
  "restart_pending": false,
  "requirements_changed_pending": false,
  "dependency_install": { "state": "idle", "command": null },
  "model_library_changes": [],
  "scheduled_dependency_update": null
}
```

`active_jobs` is an empty object `{}` when the server is idle. Timestamps are UTC ISO-8601 strings representing when each job started. `active_job_avg_sec` has the same keys and gives each running job's average duration in seconds — the mean of its last 20 successful runs, the same `avg_duration_sec` the Workflow Monitor shows — or `null` when the job has no successful run on record and for a manual universe Quant Scan (`Weekend Universe Routine (Quant Scan step)`); the Settings **Active processes** list shows it beside the running time. `restart_blocked_by` names every running job a restart would cut off, the unregistered runs included; the Settings page says "safe to restart" only when it is empty, and tells which of them Terminate Jobs cannot clear. `restore_in_progress` is `true` while a backup restore runs, which refuses every restart; the page does not say "safe to restart" then. `boot_id` is a random value of the running process: it changes with every start, so the Settings page reloads after a restart only when another process answers. `restart_pending` is `true` when the git commit currently checked out on disk differs from the commit the running process started on (recorded at startup) — an update was pulled, by the Settings button or manually, but the service has not been restarted. It is computed on every call, so it survives a second "Pull Latest" click that reports "Already up to date", and it is `false` whenever either commit cannot be read. The Settings page uses it to show the "Restart pending" banner in System Updates & Power. `requirements_changed_pending` is `true` when the last `POST /api/system/git-pull` changed `requirements.lock` (an in-memory flag) **or** an installed package differs from a `requirements.lock` pin (transitive packages included) — the Settings page polls this endpoint every 30 seconds to display a live status indicator and the "dependencies will be reinstalled on restart" warning banner. `dependency_install.state` is `idle`, `running` (pip is installing), `failed` (the restart was cancelled; `command` is the interpreter-based command to run by hand), `restarting` (pip succeeded), `postponed` (a job started before the shutdown signal; the restart waits until no job runs) or `abandoned` (that wait reached its limit or failed, and the service was not restarted); the next accepted restart sets it back to `idle`; `command` is `null` until an installation has been attempted in this process. `model_library_changes` is a list of pending `{package, from_version, to_version}` entries, one per model library (scikit-learn, XGBoost) whose pin a pull changed since the last restart, keeping the earliest `from_version` per package; it is empty when none is pending, and the banner lists each library and adds the automatic retraining timing. `scheduled_dependency_update` is `null` or `{scheduled_for, changes}` (display time and a text such as `scikit-learn 1.0.0 → 1.1.0`) while a Scheduled Dependency Update is planned; Settings shows it as a banner with an Apply now button (`POST /api/system/git-pull?apply_now=true`).

---

### `POST /api/system/restart`

Sends a `SIGTERM` to the running process after a 2-second delay, triggering a graceful shutdown. The process manager (e.g. systemd or Docker) is expected to restart it automatically. Open MCP listen streams, Stock Detail live views and live log views are ended first and a running Market Pulse fetch is told to end after its current Yahoo call; uvicorn's graceful-shutdown window for the remaining requests is `constants.GRACEFUL_SHUTDOWN_SECONDS` (30 s). Each request still open when the window runs out is logged at WARNING as `Request cancelled after <s> s: <METHOD> <path>` (path only, no query string), in addition to uvicorn's own count line.

**Dependency reinstall before the restart.** When the last git pull changed `requirements.lock`, or an installed package differs from a `requirements.lock` pin (`utils.check_requirements_drift()`, so a lost in-memory pull flag does not skip it), the background task first runs `python -m pip install --require-hashes -r requirements.lock` in the current interpreter's environment, with `--resume-retries` and a temp dir inside the venv (`<sys.prefix>/.pip_tmp`, removed afterwards; `/tmp` is RAM-backed on the host and `data/` is backed up). The limit is `constants.DEPENDENCY_INSTALL_TIMEOUT_SECONDS` (30 minutes). The response then has `installing: true` and the service restarts only after pip succeeds, with a `system_update_status` Success notification.

Only one installation runs at a time: while one is running a second restart request returns HTTP **409** (`status: "busy"`). If pip fails or times out the service is **not** restarted, the pending state is kept (the Settings banner stays), and a `system_update_status` Error notification carries the exact interpreter-based command to run by hand in a shell on the server; run it, then restart the service. Progress and the failure command are exposed as `dependency_install` on `GET /api/system/active-jobs`; pip's own output is never part of that response — it goes to the application log and the Error notification only.

Returns HTTP **409** while any tracked job runs, whether or not it is listed under Active Jobs, with a message naming the running job(s). In that case the restart is not initiated. A job on an untracked thread (Freetrade Data Enrichment) does not block. The check is repeated right before the shutdown signal, because a job can start while dependencies install: if one is running, `dependency_install.state` becomes `postponed`, one `system_update_status` Warning is sent, and a background thread looks every `constants.RESTART_WAIT_POLL_SEC` (60 s) and restarts the service through the same path once no job blocks it and no backup restore runs. The Settings page names the job it waits for. After `constants.RESTART_WAIT_MAX_SEC` (6 hours) the wait ends with `abandoned` and a second Warning; a failed dependency install also ends it, and an error while retrying ends it with `abandoned`. The same applies to the restart of `POST /api/system/git-pull` and of the Scheduled Dependency Update. A new restart request, or a pull that needs a restart, made while a job or a backup restore runs gives a running wait the full 6 hours again, and its answer (`409` for a restart) says that a restart is already waiting; the wait's own retries do not. The wait is kept in memory only. It also returns **409** while a backup restore is running (`A backup restore is in progress. ...`), because a kill mid-restore can leave `data/` half restored. The reverse also holds: once the restart is accepted, a `POST /api/backup/restore` answers `409` until the restart has signalled shutdown, its dependency install has failed or it is postponed.

**Requires:** a password step-up (see `POST /api/step-up`).

**Request body:** none

**Response (idle)**

```json
{
  "status": "success",
  "installing": false,
  "message": "Restart signal sent. The dashboard will be back online in ~5-10 seconds."
}
```

**Response (dependencies will be installed first)**

```json
{
  "status": "success",
  "installing": true,
  "message": "Installing updated dependencies before restart. This can take several minutes; the service restarts automatically when it finishes."
}
```

**Response (installation already running — HTTP 409)**

```json
{
  "status": "busy",
  "message": "Dependencies are already being installed. The service restarts automatically when the installation finishes."
}
```

**Response (busy — HTTP 409)**

```json
{
  "status": "busy",
  "message": "Cannot restart: Global Model Training (Walk-Forward) is currently running. Wait for it to finish, or use Force Restart to cut it off."
}
```

---

### `POST /api/system/force-restart`

Identical to `POST /api/system/restart` except it skips both running-job checks — it shares the same `execute_restart()` background task, so the same dependency-reinstall-before-shutdown behavior, single-installation lock, `installing` flag and abort-on-failure rule apply here too. Used by the Settings UI to restart even while a scheduler job is running. It is still refused with HTTP **409** while a backup restore is running.

**Requires:** a password step-up (see `POST /api/step-up`).

**Request body:** none

**Response**

```json
{
  "status": "success",
  "installing": false,
  "message": "Force restart signal sent. The dashboard will be back online in ~5-10 seconds."
}
```

---

## 15. Log Viewer

These endpoints expose the active rotating log file (`app.log`) for the in-browser live viewer. Both endpoints require a valid session (same auth as all other routes).

**Log line safety.** `log_config.SafeFormatter` formats the `app.log` handler and the console handler (`log_config.configure_console_logging()`, which replaces the Rich root handler the MCP SDK installs when `mcp_server` is imported, so the journal gets one plain `LOG_FORMAT` line per record): a CR or LF inside a logged value is written as the two characters `\r` / `\n`, so one record is always one line (tracebacks stay multi-line), and the value of any `api_key=`, `token=` or `embed_token=` query parameter is replaced with `***`, which also covers the URLs `requests` and `urllib3` log themselves. The same masking applies to the request line in uvicorn's access log (`log_config.uvicorn_log_config()`), so the embed token and password-reset token never reach the journal. The reverse proxy's own access log is outside the app; strip the query string there if it must not hold these tokens.

### `GET /api/logs/tail`

Returns the last N lines of the active log file as a JSON array. Intended for the initial page load of the log viewer.

**Query parameters**

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `lines` | integer | `500` | Number of tail lines to return. Min 1, max 5 000. Ignored when `full=true`. |
| `full` | boolean | `false` | When `true`, returns the entire active log file instead of the last `lines` lines. |

**Response (logging enabled, file exists)**

```json
{
  "status": "success",
  "lines": [
    "2026-06-13 10:23:45,123 - quant_engine - INFO - Scan complete for AAPL",
    "2026-06-13 10:23:46,001 - api.routes - WARNING - Slow response: 3.2s"
  ]
}
```

**Response (logging disabled or log file missing)**

```json
{ "status": "error", "message": "File logging is disabled or log file not found." }
```

---

### `GET /api/logs/stream`

Server-Sent Events (SSE) endpoint that tails the active log file in real time, equivalent to `tail -f`. The client receives one `data:` event per new log line. A `: keep-alive` comment is sent every second when there are no new lines.

**Media type:** `text/event-stream`

**Event format**

Each event carries a JSON-encoded log line string:

```
data: "2026-06-13 10:24:00,000 - scheduling.scheduler_engine - INFO - Job started"
```

When file logging is disabled, a single error event is emitted and the stream closes:

```
data: {"error": "File logging is disabled or log file not found."}
```

---

## 16. Alert Testing

These endpoints fire real alerts to verify that external integrations (Nextcloud Talk, email) are working. They make live network calls.

### `POST /api/test-nextcloud-message`

Sends a plain test message to Nextcloud Talk. Verifies the URL, credentials and conversation token of the chosen sender.

**Request body (optional):** `{"sender": "notification" | "mcp"}`; default `notification`. `mcp` sends as the MCP Bot account and conversation, with the fallbacks described for `POST /api/save-nextcloud-settings`.  
**Response:** same shape as `/test-sentiment-alert`

---

### `POST /api/test-sentiment-alert`

Sends a test sentiment alert via Nextcloud Talk. Verifies the webhook URL, bot credentials, and message formatting.

**Request body:** none

**Response (success)**

```json
{
  "status": "success",
  "message": "Sentiment alert delivered successfully."
}
```

---

### `POST /api/test-earnings-alert`

Sends a test earnings alert via Nextcloud Talk.

**Request body:** none  
**Response:** same shape as `/test-sentiment-alert`

---

### `POST /api/test-insider-alert`

Sends a test insider trading alert via Nextcloud Talk.

**Request body:** none  
**Response:** same shape as `/test-sentiment-alert`

---

### `POST /api/test-analyst-alert`

Runs the Analyst Action Alerts job now (`analyst_alert_job`) and waits for it. The run alerts on new analyst rating upgrades and downgrades for the Portfolio and Watchlist tickers whose switch is on, once per action.

**Request body:** none  
**Response:** same shape as `/test-sentiment-alert`. Limited to 4 requests per minute (`429`); `409` while the job is already running.

---

## Appendix A — Quick Reference

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/api/notifications/latest` | Poll for new system notifications |
| `POST` | `/api/notifications/mark-read` | Mark all notifications as read |
| `POST` | `/api/notifications/purge` | Delete all notifications |
| `POST` | `/api/update` | Full portfolio pipeline update |
| `POST` | `/api/sync-ghostfolio` | Sync Ghostfolio holdings |
| `POST` | `/api/ghostfolio/discover` | Discover Ghostfolio accounts |
| `POST` | `/api/watchlist/add` | Add ticker to watchlist (native, via Watchlist account) |
| `POST` | `/api/watchlist/remove` | Remove ticker from watchlist (native, via Watchlist account) |
| `GET` | `/api/watchlist/columns` | Values of optional Watchlist columns the page sends empty |
| `GET` | `/api/ticker-search` | Yahoo company-name/ticker autocomplete for the add-ticker UI and the navbar Search |
| `GET` | `/api/ticker-quick-search` | Local (Portfolio, Watchlist, universe) ticker search for the navbar Search |
| `GET` | `/api/accounts/{id}/watchlist-items` | List a Watchlist account's tickers |
| `POST` | `/api/accounts/{id}/watchlist-items` | Add a ticker to a Watchlist account |
| `POST` | `/api/accounts/{id}/watchlist-items/bulk-delete` | Bulk-delete tickers from a Watchlist account |
| `POST` | `/api/ticker/{ticker}/name-override` | Set or clear a user display name override |
| `POST` | `/api/trigger-freetrade-sync` | Sync Freetrade securities |
| `POST` | `/api/trigger-freetrade-enrichment` | Run Freetrade Data Enrichment now |
| `POST` | `/api/data/refresh-single` | Refresh one ticker end to end (per-step results) |
| `GET` | `/api/freshness` | Model and price data freshness |
| `POST` | `/api/trigger-quant-scan` | Quant scan (portfolio/watchlist) |
| `POST` | `/api/trigger-universe-quant-scan` | Quant scan (full universe) |
| `POST` | `/api/trigger-earnings-scan` | Earnings volatility scan |
| `POST` | `/api/trigger-sentiment-scan` | FinBERT sentiment scan |
| `POST` | `/api/save-hf-token` | Persist HuggingFace API token to `.env` (empty keeps the stored value; `CLEAR_HF_TOKEN` clears it) |
| `POST` | `/api/save-fred-api-key` | Persist FRED API key to `.env` (empty keeps the stored value; `CLEAR_FRED_API_KEY` clears it) |
| `POST` | `/api/data-sources/{source}/api-key` | Persist a Data Sources source's API key to `.env` (step-up; body `{ "api_key": "...", "clear": false }`, `api_key` up to 200 printable characters without spaces; empty keeps the stored value, `clear: true` removes it; `404` for an unknown source, only `lsedata` exists; 10/minute) |
| `POST` | `/api/data-sources/collector/run` | Start the Data Source Collector now (409 while it runs, or while neither Finviz nor LSE Data is available; 4/minute) |
| `POST` | `/api/data-sources/weekly-fundamentals/run` | Start Weekly US Fundamentals now (409 while it runs, or while Finviz is off or cooling down; 4/minute) |
| `POST` | `/api/data-sources/check/run` | Start the Data Source Check now (409 while it runs, or while Finviz and LSE Data are both switched off; 4/minute) |
| `GET` | `/api/data-sources/check/log` | Data Source Check rows with the run list, filterable by `run_id`, `ticker`, `field`, `source`, `verdict` |
| `GET` | `/api/data-sources/check/disagreements` | Open Data Source Disagreements |
| `POST` | `/api/data-sources/{source}/test-key` | Check a source's stored key with one call to the vendor's usage endpoint (step-up; `400` with one fixed message when the key cannot be confirmed, details in the server log; `404` for an unknown source; 5/minute) |
| `POST` | `/api/data-sources/yahoo-sign-in` | Save the Yahoo sign-in cookies to `.env` (step-up; body `{ "cookie_t": "...", "cookie_y": "...", "clear": false }`; both or neither, both empty keeps the stored ones, `clear: true` removes them; a save or clear resets an expired sign-in; 10/minute) |
| `POST` | `/api/data-sources/yahoo-sign-in/test` | Ask Yahoo for a futures chart with the stored cookies (step-up; works with the source switched off or the sign-in expired, and a pass with the source switched on restores an expired one; `400` with a fixed message when there are no cookies, the source is cooling down, the daily limit is reached, Yahoo cannot be asked or Yahoo answers as if signed out; 5/minute) |
| `POST` | `/api/save-ghostfolio-settings` | Persist Ghostfolio URL + token to `.env` (empty token keeps the stored one; `CLEAR_GHOSTFOLIO_TOKEN` clears it) |
| `POST` | `/api/save-nextcloud-settings` | Persist Nextcloud Talk credentials to `.env` (empty app password or conversation token keeps the stored one; `CLEAR_APP_PASSWORD` / `CLEAR_CONVERSATION_TOKEN` clear them). Optional second Talk account, the MCP Bot: body fields `MCP_BOT_USERNAME`, `MCP_APP_PASSWORD`, `MCP_CONVERSATION_TOKEN` (empty secret keeps the stored one; `CLEAR_MCP_APP_PASSWORD` / `CLEAR_MCP_CONVERSATION_TOKEN` clear them). Messages sent as the MCP sender use the notification bot when the MCP username or password is empty (the pair falls back together) and the notification conversation when the MCP token is empty |
| `POST` | `/api/test-hf-token` | Verify the posted HuggingFace token, or the stored one when none is posted, with a direct request to the Hub's `whoami-v2` endpoint (works under `HF_HUB_OFFLINE=1`). A failure returns `400` with one of two fixed texts (`HuggingFace rejected the token.` for HTTP 401/403, otherwise `HuggingFace could not be reached.`); the exception text is only logged |
| `GET` | `/api/screener-data` | Latest quant signal snapshot (Market Screener) |
| `GET` | `/api/market-pulse` | Live market index pulse (cached) |
| `POST` | `/api/market-pulse` | Live pulse for custom tickers |
| `GET` | `/api/live-prices/{ticker}/stream` | Server-Sent Events feed of a Stock Detail live view (30/minute) |
| `POST` | `/api/index/refresh` | Manual Yahoo refresh of one index/registry ticker (non-Yahoo tickers rejected with 422) |
| `GET` | `/api/reports/quality-compounders` | Quality compounder stock list |
| `GET` | `/api/reports/quality-on-sale` | Quality stocks at a discount |
| `GET` | `/api/reports/garp-tenbaggers` | GARP 10-bagger candidates |
| `GET` | `/api/reports/sectors` | Sector trend breakdown |
| `GET` | `/api/reports/mean-reversion` | Oversold mean-reversion setups |
| `GET` | `/api/reports/leaders` | Market leaders and laggards |
| `GET` | `/api/reports/dividends` | Dividend harvest setups |
| `GET` | `/api/reports/insider-activity` | Stored Finviz insider trades across the US market |
| `GET` | `/api/markets/insider-buying` | Largest insider buys of the week (Markets card) |
| `POST` | `/api/ml/trigger-backfill` | Build ML feature history |
| `POST` | `/api/ml/trigger-training` | Train ML ensemble model |
| `POST` | `/api/ml/trigger-inference` | Run daily ML predictions |
| `POST` | `/api/macro/init-pipeline` | First-time macro data setup |
| `POST` | `/api/macro/run-pipeline` | Daily macro data update |
| `POST` | `/api/trigger-treasury-auction-check` | Run the Sovereign Debt Auction Monitor now |
| `GET` | `/api/universe/profiler-status` | Fundamentals profiler queue |
| `GET` | `/api/universe/freetrade-enrichment-status` | Freetrade Data Enrichment queue |
| `GET` | `/api/universe/freetrade-listings` | Unresolved and manually mapped EU Freetrade instruments and UK funds |
| `POST` | `/api/universe/freetrade-mapping` | Map or clear an EU Freetrade instrument or UK fund |
| `POST` | `/api/trigger-universe-update` | Refresh universe ticker list |
| `POST` | `/api/universe/sync-indices` | Scrape S&P 500 + FTSE 100 |
| `POST` | `/api/universe/sync-profiler` | Run fundamentals profiler |
| `GET` | `/api/universe/blacklist` | List blacklisted tickers |
| `POST` | `/api/universe/blacklist/remove` | Remove tickers from the blacklist |
| `POST` | `/api/universe/deep-sync` | Full universe deep sync pipeline |
| `GET` | `/api/universe/imports/list` | List importable CSV files |
| `POST` | `/api/universe/import/server` | Import universe from CSV |
| `GET` | `/api/options/chain/{ticker}` | Live options chain |
| `GET` | `/api/options/finviz-chain/{ticker}` | Finviz options chain and Greeks |
| `POST` | `/api/options/payoff` | Options payoff matrix |
| `GET` | `/api/ai-prompt/market-regime` | AI prompt for Market Regime HMM page |
| `GET` | `/api/ai-prompt/market-sentiment/us` | AI prompt for US Market Sentiment |
| `GET` | `/api/ai-prompt/market-sentiment/uk` | AI prompt for UK Market Sentiment |
| `GET` | `/api/ai-prompt/{ticker}` | AI-consumable analysis prompt (stock) |
| `POST` | `/api/settings` | Save configuration |
| `POST` | `/api/settings/test-yahoo-ipv6` | Test IPv6 connection |
| `POST` | `/api/backup/run` | Run an Automated Backup now |
| `GET` | `/api/backup/status` | Last backup result + stored archive list |
| `POST` | `/api/backup/restore` | Restore from a backup archive (destructive; 409 if jobs running, a restore is already running, a restart is queued, an MCP Server write is in progress, database connections stay open or another program is using the database) |
| `GET` | `/api/settings/network-status` | Current routing health and mode |
| `GET` | `/api/data-sources/status` | Health, limits, key state, calls of the last 24 hours and today's rows of every data source, and the status of every outside provider and connector |
| `GET` | `/api/data-sources/{source}/stats` | Daily call counts of one data source for the past 8 days |
| `GET` | `/api/data-sources/{source}/stats/{date_str}` | One day of a data source's calls bucketed by 15-min interval and consuming job |
| `GET` | `/api/ui-theme.css` | Dynamic font-size CSS variables |
| `GET` | `/api/system/metrics` | System diagnostic data |
| `GET` | `/api/system/checks` | Active scheduling health warnings/errors |
| `GET` | `/api/system/fundamentals-freshness` | Age of the stored Yahoo fundamentals dumps by scope group, tickers needing attention, last refresh result |
| `GET` | `/api/system/active-jobs` | Currently executing scheduler jobs (busy indicator) |
| `GET` | `/api/system/scheduler-jobs/{job_id}/runs` | Latest 20 scheduled/manual executions for a scheduler job |
| `POST` | `/api/system/git-pull` | Pull latest code from git; restarts the service after a pull that changed code. A pull that changes scikit-learn or XGBoost is planned as a Scheduled Dependency Update instead (`?apply_now=true` pulls at once) |
| `POST` | `/api/system/restart` | Graceful application restart (409 if jobs running or a backup restore is running) |
| `POST` | `/api/system/force-restart` | Graceful application restart, skips the running-job checks (409 during a backup restore) |
| `POST` | `/api/test-sentiment-alert` | Test Nextcloud sentiment alert |
| `POST` | `/api/test-earnings-alert` | Test Nextcloud earnings alert |
| `POST` | `/api/test-insider-alert` | Test Nextcloud insider alert |
| `POST` | `/api/test-analyst-alert` | Run the Analyst Action Alerts job now |
| `GET` | `/api/fx-drag` | FX-decomposed return breakdown for all USD portfolio positions |
| `GET` | `/api/news-feed` | Paginated news articles from local store |
| `POST` | `/api/news-feed/run-now` | Trigger immediate news feed refresh |
| `GET` | `/api/gfetcher/status` | Google News Fetcher health: routes and their cooldowns, last 24 h of requests, stored articles, publisher rules |
| `POST` | `/api/finviz-news/run-now` | Run the Finviz News Fetcher now (409 while it runs, while Finviz is switched off or while it cools down; 6/minute) |
| `POST` | `/api/gfetcher/run-now` | Run the Google News Fetcher now (409 while it runs or while it is disabled) |
| `GET` | `/api/gfetcher/symbols` | Google News Fetcher symbol mappings (app ticker → Google symbol:exchange, status, page title) |
| `POST` | `/api/gfetcher/probe` | Re-check the Google symbols (409 while the fetcher or a probe runs, or while it is disabled) |
| `GET` | `/api/gfetcher/publishers` | Google News Fetcher publisher rules |
| `POST` | `/api/gfetcher/publishers` | Set the operator's rule for a publisher domain |
| `DELETE` | `/api/gfetcher/publishers/{domain}` | Turn a domain's rule back into a learned one |
| `GET` | `/api/logs/tail` | Last N lines of the active log file as JSON |
| `GET` | `/api/logs/stream` | Server-Sent Events live tail of the active log file |

---

## Appendix B — Key Data Types

### Ticker format

Tickers follow Yahoo Finance conventions:
- US equities: `AAPL`, `MSFT`, `TSLA`
- LSE equities: `LLOY.L`, `BARC.L`
- Indices: `^GSPC` (S&P 500), `^FTSE` (FTSE 100), `^VIX`
- FX rates: `GBPUSD=X`
- ETFs: `SPY`, `ISF.L`

Path-parameter endpoints enforce the pattern `^[A-Z0-9.\-\^=]{1,20}$`.

### Composite score

The composite score is an integer in the range `-100` to `+100` computed by the quant engine, or `null` when that engine gives no score. `overall_signal` holds its Quant Score Band (`constants.QUANT_SCORE_BANDS`), which names the size of the score and is not a buy or sell signal:

| Score range | Label |
|-------------|-------|
| ≥ 40 | HIGH TECHNICAL SCORE |
| 20 – 39 | MODERATE TECHNICAL SCORE |
| 0 – 19 | LOW TECHNICAL SCORE |
| < 0 | NEGATIVE TECHNICAL SCORE |

The quant engine gives `INSUFFICIENT DATA` and a `null` score to a ticker with too little price history, a recent dead quote, or no new daily bar for more than 5 sessions of its exchange (not during a declared Yahoo outage). A stock scored on fundamentals alone carries a score from 0 to 100 and `STRONG FUNDAMENTALS` (70 or more), `GOOD FUNDAMENTALS` (50 or more), `MIXED FUNDAMENTALS` (30 or more), `WEAK FUNDAMENTALS` (10 or more) or `POOR FUNDAMENTALS`, or `INSUFFICIENT DATA` when fewer than 4 of the 6 inputs are known (`constants.FUNDAMENTAL_SCORE_BANDS`).

### ML confidence score

The ML model outputs its estimate (0–100) of the chance that the ticker's return over the next 10 trading days beats the median return of the stocks on the same exchange. The base rate is 50 by construction and each exchange's mean score is about 50. The score is not proven to rank returns in liquid shares, so it is context only: the pages show it without colours and the screener does not veto on it (see [Use of the Score](ML_MODEL_DOCUMENTATION.md#use-of-the-score)).

### VaR / CVaR

- **VaR 95** (`var_95`): the minimum loss expected on the worst 5% of trading days, expressed as a decimal fraction of the position value (e.g. `0.024` = 2.4% daily loss).
- **CVaR 95** (`cvar_95`): the average loss on those worst 5% of days (always ≥ VaR). Also called Expected Shortfall.

---

## 16. AI Sector Contagion Monitor

### `GET /ai-contagion`

HTML page. Renders the AI Sector Contagion Monitor with 30-day normalised performance, intraday performance (when market is open), and a 20-day pairwise correlation heatmap for: NVDA, AMD, AVGO, GOOGL, MSFT, META, AAPL, ORCL, AMZN, TSLA.

For methodology details see [`assets/ai_contagion_monitor.md`](ai_contagion_monitor.md).

---

## 17. Market Trap & Recovery Monitor

Detects four post-crash lifecycle phases from daily OHLCV data: Bull Trap (Dead Cat Bounce), Bear Trap (False Breakdown), Capitulation (Volume Climax), and Wyckoff Accumulation (BB Squeeze). Covers portfolio tickers plus a configurable proxy basket.

For full methodology, configuration reference, and alerting details see [`assets/bull_bear_trap_monitor.md`](bull_bear_trap_monitor.md).

### `GET /trap-monitor`

HTML page. Renders the unified Market Trap & Recovery Monitor with lifecycle arc diagram, active alert strip, and a full ticker status table showing all four signal columns. A Scope filter (All Tickers / Portfolio / Watchlist, default Portfolio) — client-side only, filtering the already-fetched rows by the `portfolio_tickers`/`watchlist_tickers` sets in the response below — restricts both the table and the active alert strip; the situation card's narrative/severity and the lifecycle arc highlighting stay market-wide regardless of scope, since they're whole-market reads rather than a per-ticker list.

### `GET /api/trap-monitor/results`

Returns all rows from `trap_monitor_results`, sorted by phase severity (most severe first), plus the current Portfolio/Watchlist ticker sets (mirroring `GET /api/pattern-detection/results`) so the page's Scope filter can work without a second round-trip.

**Response**

```json
{
  "status": "success",
  "results": [
    {
      "ticker": "NVDA",
      "phase": "BULL_TRAP_RISK",
      "bull_trap_level": "SEVERE_TRAP_RISK",
      "bull_trap_vol_ratio": 0.68,
      "bull_trap_notes": "Vol ratio 0.68 — recovery volume severely below sell-off volume. RSI 44 still below 50.",
      "bear_trap_level": "SAFE",
      "cap_level": "NONE",
      "wyckoff_level": "NONE",
      "ema_distance": -4.2,
      "rsi": 44.0,
      "scan_ts": "2026-06-10 14:30:00"
    }
  ],
  "portfolio_tickers": ["NVDA", "AAPL"],
  "watchlist_tickers": ["MSFT"]
}
```

### `POST /api/trap-monitor/run`

Triggers a background scan immediately. Returns `{"status": "success"}` immediately; results appear in `/api/trap-monitor/results` within a few seconds.

### `GET /api/trap-monitor/accuracy`

Returns per-phase prediction accuracy at 14-day and 30-day forward-return horizons, aggregated from `trap_phase_history`. Phase entries with zero resolved predictions show `null` for `accuracy_*` fields.

**Response:**
```json
{
  "status": "success",
  "phases": [
    {
      "phase": "BULL_TRAP_RISK",
      "total": 42,
      "resolved_14d": 35,
      "accuracy_14d": 71.4,
      "resolved_30d": 20,
      "accuracy_30d": 75.0
    }
  ],
  "overall": {
    "total": 102,
    "resolved_14d": 83,
    "accuracy_14d": 72.3,
    "resolved_30d": 45,
    "accuracy_30d": 74.1
  }
}
```

---

## 18. Bubble Radar

Valuation-euphoria detector that scans the portfolio and watchlist for tickers exhibiting extreme overextension across seven metrics. Scores are stored daily in `bubble_radar_metrics`; flag history and prediction accuracy live in `bubble_radar_history`.

### `GET /api/bubble-radar/data`

Returns all tickers with an active bubble flag (`flag IN ('watch', 'bubble')`) from the most recent scan, ordered by `bubble_score DESC`.

**Response:**
```json
{
  "status": "success",
  "results": [
    {
      "ticker": "NVDA",
      "company_name": "NVIDIA Corporation",
      "scan_date": "2026-06-16",
      "bubble_score": 87.5,
      "flag": "bubble",
      "sma_ext_pct": 38.2,
      "rsi_avg_20d": 76.1,
      "ps_ratio": 24.3,
      "peter_lynch_peg": 3.1,
      "fcf_yield": 1.2,
      "riskfree_rate": 2.1,
      "iv_call_skew": 1.31,
      "spy_rsp_spread": 4.8
    }
  ]
}
```

### `GET /api/bubble-radar/ticker/{ticker}`

Returns the latest Bubble Risk Score row plus a per-metric breakdown for a single ticker.

**Response:**
```json
{
  "status": "success",
  "result": {
    "ticker": "NVDA",
    "scan_date": "2026-06-16",
    "bubble_score": 87.5,
    "flag": "bubble",
    "sma_ext_pct": 38.2,
    "rsi_avg_20d": 76.1,
    "metric_scores": {
      "sma_ext": { "label": "SMA-200 Extension", "value": 38.2, "score": 17 },
      "rsi":     { "label": "RSI (20d avg)",      "value": 76.1, "score": 15 },
      "ps":      { "label": "Price/Sales",         "value": 24.3, "score": 12 },
      "peg":     { "label": "Peter Lynch PEG",     "value": 3.1,  "score": 15 },
      "fcf_yield":{ "label": "FCF Yield Gap",      "value": -0.9, "score": 10 },
      "iv_skew": { "label": "IV Call Skew",        "value": 1.31, "score": 8  },
      "spy_rsp": { "label": "SPY–RSP Spread",      "value": 4.8,  "score": 0  }
    }
  }
}
```

Returns `{"status": "success", "result": null}` if the ticker has not been scanned yet.

### `GET /api/bubble-radar/history`

Returns the last 200 flag events from `bubble_radar_history`, ordered by `flagged_date DESC`. Includes back-filled outcome fields once enough time has elapsed; `price_4w`, `price_8w` and `price_12w` are on the price scale of `price_at_flag`, also after a split. `outcome_4w`/`8w`/`12w` is `"correct"`, `"incorrect"`, `"unresolvable"` (closed without a result, price `null`: a price jump in the period could not be told from a split; see `bubble_radar_history` in `assets/db_schema_and_architecture.md`) or `null` (not resolved yet).

**Response:**
```json
{
  "status": "success",
  "results": [
    {
      "ticker": "NVDA",
      "company_name": "NVIDIA Corporation",
      "flagged_date": "2026-05-01",
      "flag_level": "bubble",
      "price_at_flag": 950.00,
      "price_4w": 880.00,
      "outcome_4w": "correct",
      "price_8w": null,
      "outcome_8w": null,
      "price_12w": null,
      "outcome_12w": null
    }
  ]
}
```

### `POST /api/bubble-radar/run`

Triggers an immediate background Bubble Radar scan across all portfolio and watchlist tickers. Returns immediately; results are visible in `/api/bubble-radar/data` within a few seconds.

**Response:** `{"status": "success", "message": "Bubble Radar scan started."}`

---

## 19. Market Regime (HMM) and VIX Percentile

Price-action Hidden Markov Model (3 states: Bull / Chop / High Volatility, ranked by each state's mean EWMA volatility within the fitted window) fitted on 5-year SPY returns and EWMA volatility, and the VIX Percentile. The HMM is refitted on every run from the SPY history cache `data/historical/SPY_hmm.parquet`, which is the previous cache plus a repaired one-month Yahoo tail. The history is checked before every fit and the cache is replaced by a full repaired 5-year fetch when it has fewer than `constants.HMM_CACHE_MIN_ROWS` bars, a gap above `HMM_CACHE_MAX_GAP_DAYS` calendar days, a non-positive Close, or a one-day log return above `HMM_CACHE_MAX_ABS_LOG_RETURN`; a full fetch that fails the same check is not stored. A fit in which any state covers under `HMM_MIN_STATE_FRACTION` of the days is refused. In both cases the run stores nothing, reports no result and is recorded as an error, so readers keep the last stored regime and its `as_of` date. Both are updated daily as part of the quant pipeline.

### `GET /api/market-regime/current`

Returns the latest HMM regime state and the most recent regime transition, found in the full daily `price_hmm_states` history (`last_change` is null only when the label never changed in it). Lightweight; used by the Trap Monitor panel. `current.us_regime_label`/`uk_regime_label` are a *different* taxonomy from
`current.label` — the per-country Market Volatility level, `Normal`/`Raised`/`Extreme`
(`macro.regime_engine.calculate_market_regime()`), not the HMM's own `Bull`/`Chop`/`High Volatility` state. Each is
its market's newest stored level (null when none is stored); `current.as_of` is the date of the HMM state only, because a
holiday in one country puts the two markets on different days.

**Response:**
```json
{
  "status": "success",
  "current": {
    "state": 0, "label": "Bull", "probability": 0.87, "as_of": "2026-06-11",
    "us_regime_label": "Normal", "uk_regime_label": "Raised"
  },
  "last_change": { "date": "2026-05-14", "from_label": "Chop", "to_label": "Bull" }
}
```

### `GET /api/market-regime`

Returns full Viterbi history, empirical transition matrix, and per-regime return/vol statistics.

**Response fields:** `current` (with `price_source`: `finviz` when the SPY close of that day was filled during a Yahoo outage, else null), `last_change`, `history` (array of `{date, state, label, probability}`), `transition_matrix` (3×3 array), `regime_stats` (`{Bull, Chop, High Volatility}` each with `days`, `mean_daily_return`, `mean_vol`).

### `POST /api/market-regime/run`

Triggers `run_price_regime_hmm()` as a background task (job id `market_regime_hmm_source`, label "Market Regime (HMM)"). Returns `{"status": "success"}` immediately, or `409` with `"status": "busy"` while a run is in progress. A run that produces no result is recorded as an error.

### `GET /api/vix-percentile`

Returns the newest stored VIX close with its percentiles. Session only; limited to 30 requests a minute. Used by the VIX Percentile panel on `/trap-monitor`.

The percentile is the share (0-1) of earlier S&P 500 sessions since 1990 with a lower VIX close; `percentile_1y` is the same against the 252 sessions before. `history_from` is the first day of the stored history. The Quantamental Analysis Engine stores each new session and takes the newest stored close again on its next run; older days never change.

`current.is_current` is `false` when the day is older than 5 trading days (`constants.REGIME_INPUT_MAX_AGE_TRADING_DAYS`); `current` is still returned. `regime_is_current` says the same of the Market Regime (HMM) reading, and is `false` when there is none. `elevated_level` (0.8, higher than usual) and `alert_level` (0.95, very high) are the levels the page colours the reading by.

**Response:**
```json
{
  "status": "success",
  "current": {
    "date": "2026-06-11",
    "close": 18.4,
    "percentile": 0.56,
    "percentile_1y": 0.71,
    "history_from": "1990-01-02",
    "is_current": true
  },
  "regime_is_current": true,
  "elevated_level": 0.8,
  "alert_level": 0.95
}
```
`current` is `null` before the first run has stored a percentile.

---

## 20. FX Drag Analyzer

Decomposes each USD portfolio position's GBP return into equity (USD price move) and FX (GBP/USD rate move) components. Uses existing 2-year daily Parquet data — no additional data source required.

### `GET /api/fx-drag`

Returns an FX-decomposed return breakdown for all USD positions in `portfolio.json`.

**Query parameters**

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `period` | string | `"ytd"` | Lookback period: `"ytd"` (year-to-date), `"1y"` (365 days), `"2y"` (730 days), `"lifetime"` (purchase-date FX via Ghostfolio) |

**Reference-period response** (`ytd` / `1y` / `2y`):

```json
{
  "status": "success",
  "period": "ytd",
  "data": [
    {
      "ticker": "AAPL",
      "period_days": 170,
      "equity_pct": 12.34,
      "fx_pct": -2.10,
      "total_gbp_pct": 9.98,
      "ref_date": "2026-01-02",
      "gbpusd_ref": 1.2520,
      "gbpusd_now": 1.2786,
      "gbp_exposure": 4231.00
    }
  ]
}
```

**Lifetime response** (`lifetime`):

```json
{
  "status": "success",
  "period": "lifetime",
  "data": [
    {
      "ticker": "AAPL",
      "period_days": null,
      "equity_pct": 45.20,
      "fx_pct": -8.10,
      "total_gbp_pct": 33.46,
      "gbpusd_buy": 1.3680,
      "gbpusd_now": 1.2786,
      "earliest_buy": "2021-01-02",
      "buy_count": 3,
      "gbp_exposure": 4231.00,
      "ref_date": "2021-01-02"
    }
  ]
}
```

`equity_pct`: stock price change in USD since the reference date / purchase VWAP.  
`fx_pct`: GBP/USD rate change — positive means USD strengthened (tailwind), negative means GBP strengthened (headwind).  
`total_gbp_pct`: `(1 + equity_pct/100) × (1 + fx_pct/100) − 1`, expressed as a percentage.  
`gbp_exposure`: current GBP market value of the position (null if price data unavailable).  
`gbpusd_buy` (lifetime only): quantity-weighted average GBP/USD rate across all BUY trades, derived from `unitPrice` / `unitPriceInAssetProfileCurrency` in Ghostfolio activities.  
`earliest_buy` / `buy_count` (lifetime only): date of earliest BUY trade and total BUY trade count.  
Tickers with no Parquet data or no Ghostfolio BUY activities are omitted from the list.

---

## 21. News Feed

Stores and retrieves news articles for portfolio and watchlist tickers. Articles are fetched via yfinance, full-text extracted via trafilatura, and sentiment-scored via FinBERT. Results are stored in the `news_articles` table.

**Article body fetch rules.** The article URL comes from Yahoo's payload, so the body is fetched by `helpers.outbound_fetch_helpers.fetch_body()` (the same vetted fetch as the Account Price Scraper), not by trafilatura, which only parses the HTML it is handed:
- The URL must be `https://`; an `http://` article keeps its headline and summary but gets no full text.
- The host name is resolved first, and any loopback, private, link-local, CGNAT or multicast answer refuses the fetch. There is no allow-list for news.
- The connection is pinned to the vetted IP with the certificate and SNI checked against the host name. A TLS error fails the fetch; it is never retried without verification.
- Up to 2 redirects are followed, and every hop is re-vetted (https, public address, pinned) like the first request.
- The body is cut off at 2 MB. Any refusal or failure leaves `full_text` empty and is logged at debug level.
- An empty or whitespace-only body is never handed to trafilatura, which logged three ERROR lines per article for it; `full_text` stays empty and the skip is logged at debug level.
- A page declaring a charset Python cannot decode as text (such as `utf-8mb4`) is decoded as UTF-8; this holds for every `fetch_body()` caller.
- Importing trafilatura silences urllib3's `InsecureRequestWarning`, so its first import (here and in the Google News Fetcher) runs inside `helpers.outbound_fetch_helpers.preserved_warning_filters()`, which restores the warning filters.

### `GET /api/news-feed`

Returns news articles from the local `news_articles` table, newest first, from the News Feed (`feed_source: "yahoo"`), the Google News Fetcher (`"google"`) and the Finviz News Fetcher (`"finviz"`). `published_precision` is `null` for an exact time and otherwise the unit an estimate is good to (`day` for a Google article whose time is the article page's date or for a Finviz market row that carries only a date; Google's own times are exact; see `assets/google_news_fetcher.md` and the Finviz News Fetcher in `assets/system_architecture.md`). An invalid `source` or `feed` is `422`.

**Query parameters**

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `source` | string | `"all"` | Filter by list: `"portfolio"`, `"watchlist"` (both also match `"both"` rows), `"both"`, `"index"` (Markets indexes, Google News Fetcher), `"market"` (the market-wide lists of Google and Finviz, ticker `MARKET`) or `"all"` |
| `feed` | string | `"all"` | `"yahoo"` (News Feed), `"google"` (Google News Fetcher), `"finviz"` (Finviz News Fetcher) or `"all"` |
| `limit` | int | `50` | Rows to return, 1-500 |
| `offset` | int | `0` | Rows to skip |

**Response**

```json
{
  "total": 87,
  "articles": [
    {
      "id": 1,
      "article_id": "abc123...",
      "ticker": "AAPL",
      "company_name": "Apple Inc.",
      "source_list": "portfolio",
      "headline": "Apple Reports Record Earnings",
      "summary": "...",
      "url": "https://...",
      "publisher": "Reuters",
      "published_at": 1717840000,
      "sentiment_score": 0.72,
      "sentiment_label": "positive",
      "body_fetched": 1,
      "full_text": "...",
      "fetched_at": 1717840300,
      "feed_source": "yahoo",
      "published_precision": null
    }
  ]
}
```

---

### `POST /api/news-feed/run-now`

Triggers an immediate news feed refresh in the background. Fetches news for all portfolio and watchlist tickers, extracts full article text, and runs FinBERT sentiment scoring on unscored rows.

**Request body:** none  
**Response:** `{"status": "success", "message": "News feed refresh triggered."}`

### `GET /api/gfetcher/status`

Health of the Google News Fetcher for the Settings panel (`news.gfetcher.health_status()`, plus the job's last run from `scheduler_run_log`). Session cookie required.

```json
{
  "status": "success",
  "enabled": true,
  "last_run": "2026-11-26 09:41:12",
  "last_status": "success",
  "routes": [
    {"route": "ipv4", "cooling": true, "cooldown_until": "2026-11-26T10:41:02+00:00", "cooldown_reason": "HTTP 429",
     "consecutive_refusals": 1, "last_success_at": "2026-11-26T09:11:40+00:00"},
    {"route": "ipv6", "cooling": false, "cooldown_until": null, "cooldown_reason": null,
     "consecutive_refusals": 0, "last_success_at": "2026-11-26T09:41:10+00:00"}
  ],
  "requests_24h": 64,
  "refusals_24h": 1,
  "requests_by_route_24h": [{"interface": "ipv4", "outcome": "ok", "n": 30}, {"interface": "ipv4", "outcome": "rate_limited", "n": 1}],
  "articles": {"stored": 412, "added": 57, "with_text": 289},
  "publishers": {"allow:manual": 8, "block_paywall:manual": 4, "block_bots:manual": 12, "allow:auto": 31}
}
```

`routes` follows Settings → Advanced Network (one entry per IPv4/IPv6 route in use). `last_run` is stored UTC; the other times are ISO UTC. An error answers the fixed `500` message.

### `POST /api/data-sources/collector/run`

Starts the Data Source Collector (`data_source_collector_job`) in the background; a full pass takes minutes because finviz pages are paced; each source's part is skipped while that source is off or cooling down. Session cookie and CSRF token required; limited to 4 requests per minute. Answers `409` `{"status": "busy", ...}` while the job runs and `409` `{"status": "error", ...}` with a fixed message while Finviz and LSE Data are both switched off or cooling down.

**Request body:** none  
**Response:** `{"status": "success", "message": "Data Source Collector started."}`

### `POST /api/data-sources/weekly-fundamentals/run`

Starts Weekly US Fundamentals (`weekly_us_fundamentals_job`) in the background; a run takes up to about 75 minutes of paced Finviz requests. Session cookie and CSRF token required; limited to 4 requests per minute. Answers `409` `{"status": "busy", ...}` while the job runs and `409` `{"status": "error", ...}` with a fixed message while Finviz is switched off or cooling down.

**Request body:** none  
**Response:** `{"status": "success", "message": "Weekly US Fundamentals started."}`

The job's settings are the `SCHEDULING.WEEKLY_US_FUNDAMENTALS` key of `POST /api/settings`: `ENABLED`, `DAYS` (default `["sat"]`) and `TIME` (default `17:00`).

### `POST /api/data-sources/check/run`

Starts the Data Source Check (`data_source_check_job`) in the background. Session cookie and CSRF token required; limited to 4 requests per minute. Answers `409` `{"status": "busy", ...}` while the job runs and `409` `{"status": "error", ...}` with a fixed message while Finviz and LSE Data are both switched off.

**Request body:** none  
**Response:** `{"status": "success", "message": "Data Source Check started."}`

### `GET /api/data-sources/check/log`

Returns the stored comparisons of the Data Source Check, newest run first (at most 5,000 rows), for the Data Source Check Log page. All query parameters are optional exact-match filters: `run_id`, `ticker`, `field`, `source` (`yahoo`, `lsedata`, `finviz`) and `verdict` (`agree`, `disagree`, `not_compared`).

**Response:** `{"status": "success", "rows": [...], "runs": [...], "fields": {...}}`

| Field | Description |
|---|---|
| `rows[]` | `run_id`, `checked_on`, `ticker`, `source`, `field`, `field_label`, `as_of` (date compared), `value` (the other source), `yahoo_value`, `diff` (relative difference, `null` when not compared), `tolerance` (relative), `verdict` (`agree`, `disagree` or `not_compared`), `notifies` (1 when a disagreement on the field can open an alert) |
| `runs[]` | The 30 newest runs from `data_source_check_runs`: `run_id`, `started_at`, `checked_on`, `finished_at`, `tickers`, `compared`, `agreed`, `disagreed`, `not_compared`, `opened`, `stopped` |
| `fields` | Field key to display label |

### `GET /api/data-sources/check/disagreements`

Returns the open Data Source Disagreements (System Diagnostics → Open Data Source Disagreements), newest first: each row is the newest disagreeing comparison of one source, ticker and field with `opened_at` (when the alert opened) and the `rows[]` fields of the log above.

**Response:** `{"status": "success", "rows": [...]}`

### `POST /api/finviz-news/run-now`

Queues one Finviz News Fetcher run (`finviz_news_job`). Session cookie and CSRF token required; limited to 6 requests per minute. Answers `409` `{"status": "busy", ...}` while the job runs and `409` `{"status": "disabled", ...}` while Finviz is switched off in Settings → Data Sources or is cooling down after a refusal. The job itself is scheduled only while `SCHEDULING.FINVIZ_NEWS.ENABLED` and the Finviz switch are both on; a manual run needs only the Finviz switch.

**Request body:** none  
**Response:** `{"status": "success", "message": "Finviz News Fetcher run queued."}`

### `POST /api/gfetcher/run-now`

Queues one Google News Fetcher run (`gfetcher_job`). Session cookie and CSRF token required; limited to 6 requests per minute. Answers `409` `{"status": "busy", ...}` while the job runs and `409` `{"status": "disabled", ...}` while `SCHEDULING.GFETCHER.ENABLED` is off. A run during a cooldown sends nothing to Google (see `assets/google_news_fetcher.md`).

**Request body:** none  
**Response:** `{"status": "success", "message": "Google News Fetcher run queued."}`

### `GET /api/gfetcher/symbols`

`{"status": "success", "symbols": [{"ticker": "^FTSE", "google_symbol": "UKX", "google_exchange": "INDEXFTSE", "kind": "index", "verified_at": "2026-11-26 09:41:10", "verified_title": "FTSE 100 Index Price, Real-time Quote & News - Google Finance", "last_probe_status": "found"}]}`. `last_probe_status` is `found` (confirmed by Google's page), `derived` (from the ticker's Yahoo exchange), `skipped` (exchange or symbol not covered), `not_found` or `redirected` (Google redirected the quote page); the last three have both Google fields `null`; `verified_at` is stored UTC. Session cookie required.

### `POST /api/gfetcher/probe`

Queues the symbol probe (`gfetcher_probe_source`): one request per index in scope, under the run's pacing, budget and cooldown, and a fresh look at the stored exchange of every unmapped ticker, without a request; stores mappings, no news; the summary arrives as a notification. Session cookie and CSRF token; 3 requests per minute. `409` `busy` while the probe or `gfetcher_job` runs, `409` `disabled` while the fetcher is off.

### `GET /api/gfetcher/publishers`

`{"status": "success", "publishers": [{"domain": "barrons.com", "policy": "block_paywall", "source": "manual", "reason": "HTTP 401 paywall/login", "full_count": 0, "short_count": 0, "blocked_count": 0, "paywall_count": 2, "unreachable_count": 0, "no_text_count": 0, "error_count": 0, "recent": "pp", "updated_at": "2026-11-26 09:41:10"}]}` (`recent`: the last 20 judged downloads, oldest first, `1` gave text, `p` paywall, `0` refused otherwise), sorted by domain, the seeded rules included. Session cookie required.

### `POST /api/gfetcher/publishers`

Body `{"domain": "example.com", "policy": "allow" | "block_paywall" | "block_bots"}`. Saves it as the operator's (`manual`) rule, which learning never changes; the counts are kept. `domain` is trimmed, lower-cased and stripped of `www.`, at most `GFETCHER_DOMAIN_MAX_CHARS` (253) characters and must be a host name (`422` otherwise, also for another `policy`). Session cookie and CSRF token, **no password step-up** (operator decision: publisher rules are not credentials); 30 requests per minute.

### `DELETE /api/gfetcher/publishers/{domain}`

Turns the domain's rule back into a learned (`auto`) one, with the policy its own download counts and `recent` record give. `404` when the domain has no row, `422` for a malformed domain. Session cookie and CSRF token; 30 requests per minute.

---

---

## 20. Historical Stress Tester

Simulates portfolio impact during historical market crashes. Each holding falls as its sectors really fell in that crash, moved by how far its beta is from its sectors' beta. On-demand only; results are not persisted. All crash figures are in US dollars and leave out the currency move.

**Model** (`risk/stress_engine.py`). With `w_s` the holding's weight in sector `s`, `R_s` the sector's price change in the crash, `beta_s` the sector beta and `M` the market drop:

* `growth = (Σ w_s × (1 + R_s)) × (1 + M)^(beta − Σ w_s × beta_s)`, kept between the sector-only result `Σ w_s × (1 + R_s)` and the beta-only result `(1 + M)^beta`. The estimated drop is `growth − 1`, so a loss never exceeds 100%. The limits exist because today's sector beta can be far from the sector's beta in the crash.
* A fund uses all its sector weights; the part it does not report counts as the market.
* `R_s` is the price change of a US sector fund without dividends between the S&P 500's highest and lowest close. Each scenario's `sector_returns` names the fund.
* `beta_s` is the median 5-day beta of large US shares (market value of 10 billion USD or more) in the sector (`sector_volatility.multi_day_beta`, written by the Portfolio X-ray Risk Cache job).
* A sector with no figure for the crash or no measured sector beta, a holding with no sector data, and a custom drop use the beta alone: the drop is `(1 + M)^beta − 1`.
* A holding with no measured beta takes its sectors' own fall, or the market's where there is no sector figure.
* A UK Treasury Bill has beta 0 and no drop.

**Why this way:** beta already contains how strongly a sector reacts, so multiplying by a sector factor too would count sector risk twice. The formula and its limits are this app's own; in tests on US shares in the crashes of 2008, 2020 and 2022 the limits made the estimate more accurate.

### `GET /stress-test`

HTML page. Renders the stress-test scenario selector, account scope picker, and results panel (populated by JS on demand).

### `GET /api/stress-test/scenarios`

Returns the full set of built-in scenarios.

**Response**

```json
{
  "status": "success",
  "scenarios": {
    "gfc_2008": {
      "name": "Global Financial Crisis (2007–09)",
      "market_drop": -0.5678,
      "start_date": "2007-10-09",
      "end_date": "2009-03-09",
      "recovery_months": 49,
      "sector_returns": { "Technology": { "return": -0.5219, "fund": "XLK" } },
      "description": "..."
    },
    "covid_2020":     { "market_drop": -0.3392, "recovery_months": 5, ... },
    "inflation_2022": { "market_drop": -0.2543, "recovery_months": 15, ... },
    "dotcom_2000":    { "market_drop": -0.4915, "recovery_months": 56, ... },
    "custom": { "name": "Custom Scenario", "sector_returns": {}, "description": "..." }
  }
}
```

`recovery_months` counts from the lowest close to the first close back at the old high. Keys with no value are left out (the custom scenario has no `market_drop`, dates or recovery).

### `POST /api/stress-test/run`

Runs the stress simulation for the requested scenario and portfolio scope.

**Request body**

```json
{
  "account_id": "all",
  "scenario_id": "gfc_2008",
  "custom_drop": null
}
```

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `account_id` | string | `"all"` | `"all"` (every configured source — Ghostfolio if configured + every built-in Trading account, combined), a Ghostfolio account UUID, or `acct:{id}` for one built-in Trading account only |
| `scenario_id` | string | required | One of `gfc_2008`, `dotcom_2000`, `covid_2020`, `inflation_2022`, `custom` |
| `custom_drop` | float \| null | `null` | Required when `scenario_id == "custom"`. Decimal e.g. `-0.30` for a 30% crash; must be above `-1` |

Holdings for the requested scope are resolved via `risk.xray_engine.resolve_scope_holdings()` — the same helper used by `assemble_xray_report()` and the Monte Carlo accounts endpoint — so this works whether Ghostfolio is enabled, disabled, or absent.

**Response**

```json
{
  "status": "success",
  "result": {
    "scenario": { "name": "...", "market_drop": -0.5678, "start_date": "2007-10-09", "end_date": "2009-03-09", "recovery_months": 49, "sector_returns": { ... }, "description": "..." },
    "scenario_id": "gfc_2008",
    "account_id": "all",
    "portfolio_value": 52300.00,
    "portfolio_currency": "GBP",
    "estimated_loss": -22450.00,
    "estimated_loss_pct": -42.93,
    "holdings": [
      {
        "symbol": "NVDA", "name": "NVIDIA Corporation",
        "weight": 0.08, "value": 4184.0, "beta": 1.72,
        "sector": "Technology", "sector_weight": 1.0, "sector_drop_pct": -52.19,
        "estimated_drop_pct": -69.09, "estimated_loss": -2890.8
      }
    ],
    "sector_impact": [
      { "sector": "Technology", "weight": 0.42, "estimated_loss": -12300.0 }
    ],
    "sector_return_source": "Price change of a US sector fund without dividends (Yahoo Finance), between the S&P 500's highest and lowest close of the crash, in US dollars",
    "data_warnings": [],
    "generated_at": "2026-06-10T14:30:00+00:00"
  }
}
```

| Field | Meaning |
|-------|---------|
| `holdings[].beta` | `null` when the holding has no measured beta |
| `holdings[].sector` / `sector_weight` | The holding's largest sector and its weight in it (fraction); `Unknown` is the part with no sector data |
| `holdings[].sector_drop_pct` | Percent: the weighted price change of the holding's sectors (a part with no sector figure counts as the market). `null` when no sector of the holding has a usable figure; `0` for a Treasury Bill |
| `sector_impact` | Weight and loss by sector; a fund is split over its sectors |
| `sector_return_source` | Where the sector figures come from; `null` for a custom drop |

`data_warnings` names holdings with no measured beta, sectors with no measured sector beta yet, and sectors with a measured beta but no fund in the chosen crash. A holding with a measured beta and no sector data, and a custom drop, raise no warning of their own.

Returns HTTP 400 if `scenario_id` is unknown, or if `custom_drop` is missing or `-1` or lower for a custom scenario.

---

## 20a. Portfolio X-ray

Risk/diagnostics view for the Portfolio page, combining holdings from Ghostfolio and/or built-in Trading accounts with SQLite-cached risk stats (beta, volatility, correlation, VaR). Implemented in `risk/xray_engine.py`; risk cache populated by the nightly `xray_risk_cache_job` scheduler job (by default 23:05).

`price_note` is the **Old prices** sentence for the scope's holdings, or `null` when their prices are current (`assets/risk_orchestrator.md`, section 9). The same sentence is also in `data_warnings`.

### `GET /api/xray`

Returns the full X-ray report JSON for the given account scope.

**Query params:**

| Param | Meaning |
|-------|---------|
| `account_id=all` (default) | Every configured source — Ghostfolio (if configured) + every built-in Trading account, combined (same ticker from both sources is summed) |
| `account_id=<ghostfolio-uuid>` | One active Ghostfolio account only |
| `account_id=acct:{id}` | One built-in Trading account only (no Ghostfolio) |

`risk_metrics` carries several windows, all in `BASE_CURRENCY`. `portfolio_beta` and the pairwise correlations (`avg_pairwise_correlation`, `max_pairwise_correlation`) come from 5-day returns over up to two years; `var_95_1d` is an amount, 1.6449 times the recent volatility of the current mix times the portfolio value; `var_95_1d_undiversified` (VaR if Everything Falls Together) is the same amount if all holdings moved as one (correlation 1): the weighted sum of the holdings' own recent volatilities times 1.6449 times the portfolio value. It is a what-if, not a forecast or a maximum loss, is at least `var_95_1d`, is `null` whenever `var_95_1d` is, and no limit is tested against it; `annualized_vol`, `max_drawdown`, `historical_var_95_1d`, `cvar_95_1d`, `tracking_error`, `skewness` and `excess_kurtosis` cover the trailing year. `weighted_correlation` (0 to 1, Risk-Weighted Correlation, `null` when unmeasured), `fund_contents_unknown` (tickers of funds counted as one holding) and `risk_input_warnings` (holdings left out of VaR or the correlation, unknown fund contents, missing history or FX rate; also in `data_warnings`) describe these two measures (`assets/risk_orchestrator.md`, section 2). `annualized_return` (compound), `sharpe_ratio`, `sharpe_range` (`[low, high]`, the 95% range), `calmar_ratio` (shown as Return / Worst Fall) and `history_max_drawdown` cover all the stored history the in-scope tickers share, and `return_days` is that day count.

Each entry of `holdings` carries `risk_share`, its Risk Share: a fraction of the portfolio's risk over the daily returns of the last 252 days. The shares add up to 1 and a negative one means the holding offset the others. `yearly_swing_if_sold` is the typical yearly swing of all holdings, an amount in `BASE_CURRENCY`, with that holding sold and kept as cash. The top-level `yearly_swing` is the same amount with all holdings kept. A UK Treasury Bill has a `risk_share` of 0 and a `yearly_swing_if_sold` equal to `yearly_swing`. A holding without a measured volatility, or missing from the stored correlation matrix, has `null` in both and counts as no risk in `annualized_vol` and `yearly_swing`. Without a portfolio volatility, `yearly_swing` and both holding fields are `null` for every holding.

The figures derived from returns are computed at request time from per-ticker cached daily returns (`xray_returns_cache`), weighted by the current scope's holdings, so they work for any scope (Ghostfolio, built-in, or combined). A UK Treasury Bill earns the short rate at its own weight and has beta 0. The one-year figures take each holding's last 252 returns and need 30 days shared among those, else the historical VaR, CVaR, drawdown, tracking error and skewness fields are `null` with a `data_warnings` entry (so they can be `null` while `return_days` is 30 or more); below 252 shared days of all history the annual return, Sharpe, its range, `calmar_ratio` and `history_max_drawdown` are `null` with a warning naming the ticker with the shortest history.

Sector and country/continent breakdowns for built-in holdings come from `asset_profiles` as a single 100%-weight bucket per holding; an ETF or fund is decomposed from its cached sector weightings and top-10 holdings' countries. The response carries `geographic_allocation` (by continent) and `country_allocation` (`[{name, code, continent, weight}]` by country, descending; weights are fractions of invested capital and a holding with no known country is the `Unknown` entry). `fx_exposure` (`[{currency, weight}]`) is the weight by the currency each position is recorded in; `currency_look_through` (`[{currency, weight}]`, descending, adding up to 1) is the Look-through Currency Exposure: an ETF or fund is split by the currencies of its top-10 holdings' countries, a fund whose stored full name says it is hedged counts fully in its hedge currency, shares and Treasury Bills keep their recorded currency, and `UNKNOWN` is capital whose currency could not be resolved. The `tooltips` object carries a `currency_look_through` text.

Any other `account_id` (a typo, a different case such as `ALL`, a malformed or non-existent or soft-deleted `acct:` id, a Ghostfolio id that is not active) returns `404` with `{"error": "Unknown account scope. ..."}`; it is never treated as `all`. The text is fixed and does not echo the id. The same check runs in `risk.xray_engine.resolve_scope_holdings()`, so every consumer of the scope convention (Portfolio Tearsheet, Portfolio Optimizer, Stress Test, Strategy Backtester, Heat Index) refuses an unknown id with that message too.

Returns `503` with `{"error": "..."}` for the three other scope conditions `risk.xray_engine.XRayScopeUnavailable` carries (Ghostfolio not configured, Ghostfolio authentication failed, no holdings in the scope); the text is fixed. Any other failure returns `500` with `Internal error — check server logs.` and the detail goes to the log.

Rate limit: 10/minute.

### `POST /api/xray/trigger`

Manually triggers the X-ray risk cache pre-compute job in the background (recomputes beta/vol/correlation for every ticker across portfolio.json and built-in Trading accounts). Returns `{"status": "queued", "message": "..."}` immediately; progress visible in Notifications.

---

## 21. Macro Regime & Yield Curve Allocator

Applies fixed warning rules to macro signals (yield curve, CPI, US high-yield credit spread in percent, real yield) and returns the Macro Regime label and, where the label has one, its target asset class allocation. Requires the Macro Data Engine to have run at least once (`POST /api/macro/run-pipeline`). Portfolio alignment requires Ghostfolio to be configured.

### `GET /api/macro-regime-allocation`

Returns the full regime allocation payload. Consumed by the Portfolio X-ray panel (there is no standalone `/macro-allocator` page — regime content is embedded in the X-ray view on `/portfolio`).

**Response:**
```json
{
  "status": "ok",
  "regime_label": "Late Cycle",
  "regime_date": "2026-06-10",
  "yield_curve_inverted": false,
  "days_inverted": 0,
  "us_threat_level": "YELLOW",
  "uk_threat_level": "GREEN",
  "key_signals": {
    "us_yield_curve": 0.14,
    "us_cpi_inflation": 3.8,
    "us_high_yield_spread": 3.8,
    "us_fed_funds_rate": 5.33,
    "us_real_yield_10y": 1.85,
    "uk_base_rate": 5.25
  },
  "ideal_allocation": { "equities": 57.5, "bonds": 27.5, "commodities": 10.0, "cash": 10.0 },
  "regime_ranges": {
    "equities": [50.0, 65.0], "bonds": [20.0, 35.0], "commodities": [5.0, 15.0], "cash": [5.0, 15.0]
  },
  "current_allocation": { "equities": 71.2, "bonds": 8.3, "commodities": 2.1, "cash": 18.4 },
  "alignment_score": 62,
  "rebalance_deltas": { "equities": -13.7, "bonds": 19.2, "commodities": 7.9, "cash": -8.4 },
  "portfolio_note": null,
  "regime_history": [
    { "date": "2026-06-10", "regime_label": "Late Cycle" }
  ]
}
```

`regime_label` is `Stagflation`, `Credit Stress`, `Late Cycle`, `Neutral` or `Not enough data` (rules under `macro_regimes` in `assets/db_schema_and_architecture.md`). Only `Stagflation` and `Late Cycle` have a target mix: for the other labels `ideal_allocation`, `alignment_score` and `rebalance_deltas` are `null` and `regime_ranges` is `{}`. A `key_signals` value is `null` when its series has published nothing recently (age limits under `macro_publication_dates` in `assets/db_schema_and_architecture.md`); this includes `us_fed_funds_rate` and `uk_base_rate`. `yield_curve_inverted` and `days_inverted` are `null` when there is no recent yield curve, which does not mean the curve is normal. `current_allocation`, `alignment_score`, and `rebalance_deltas` are also `null` when portfolio data is unavailable; `portfolio_note` then contains a human-readable explanation. Returns `{"status": "no_data"}` if the macro data engine has never run.

Rate limit: 30/minute.

---

## 22. ETF Price Predictor

Generic ETF next-session open price predictor. Multiple predictor configurations can be added from Settings → Tools → ETF Price Predictors. Each config specifies an ETF ticker and up to 20 constituent tickers with weights. Results accessible at `/etf-predictor`.

### `GET /api/etf-predictors`

Returns all non-deleted predictor configurations.

**Response:**
```json
{
  "status": "success",
  "configs": [
    {
      "id": 1,
      "name": "VUSA S&P500 Predictor",
      "etf_ticker": "VUSA.L",
      "constituents": [{"ticker": "AAPL", "weight": 0.07}, "..."],
      "enabled": 1,
      "auto_schedule": 1,
      "pre_run_time": "13:30",
      "post_run_time": "22:00",
      "deleted_at": null,
      "created_at": "2026-06-10 10:00:00"
    }
  ]
}
```

Rate limit: 20/minute.

---

### `POST /api/etf-predictors`

Create a new predictor configuration. Weights are normalised to sum=1.0 automatically.

**Request body:**
```json
{
  "name": "VUSA S&P500 Predictor",
  "etf_ticker": "VUSA.L",
  "constituents": [
    {"ticker": "AAPL", "weight": 7.0},
    {"ticker": "MSFT", "weight": 6.8}
  ],
  "enabled": true,
  "auto_schedule": true,
  "pre_run_time": "13:30",
  "post_run_time": "22:00"
}
```

Returns `{"status": "success", "message": "...", "id": <new_config_id>, "warnings": [...]}`. Returns 422 if `constituents` is empty or all weights are zero.

After the config is saved, the ETF ticker and every constituent are probed once with a 65-day daily-close request (the same call and cache key a prediction run uses). `warnings` holds one fixed sentence naming every ticker Yahoo returned no closes for, and is `[]` when all have data or when Yahoo answered for none of them (an outage proves nothing). A warning never blocks the save: a constituent without data adds nothing to the prediction, and each run logs one `no price data for constituent(s)` line naming it and its weight share.

Rate limit: 10/minute.

---

### `PUT /api/etf-predictors/{id}`

Update an existing predictor configuration. Same body as POST, and the same `warnings` field in the success response (the stored constituents are probed when the body sends none). Returns 404 if not found or soft-deleted.

Rate limit: 10/minute.

---

### `DELETE /api/etf-predictors/{id}`

Soft-deletes the predictor configuration (sets `deleted_at`). Prediction history is preserved. Unregisters any scheduled APScheduler jobs for this config.

Returns 404 if not found.

Rate limit: 10/minute.

---

### `POST /api/etf-predictors/validate`

Validates an ETF ticker and its constituent list against Yahoo Finance. Returns per-ticker validity, resolved name, total weight, and a `weight_ok` flag (true if total is within 1% of 100 or 0.01 of 1.0). A ticker is `valid` only when Yahoo returns daily closes for it: `.info` answers a one-key stub for a symbol it does not list (`SES.PA`), so an answer there is not proof of a listing. When Yahoo answers for no ticker at all, validity falls back to the `.info` answer.

**Request body:**
```json
{
  "etf_ticker": "VUSA.L",
  "constituents": [{"ticker": "AAPL", "weight": 7.5}, ...]
}
```

**Response:**
```json
{
  "status": "success",
  "etf": {"ticker": "VUSA.L", "valid": true, "name": "Vanguard S&P 500 UCITS ETF"},
  "constituents": [{"ticker": "AAPL", "valid": true, "name": "Apple Inc.", "weight": 7.5}, ...],
  "total_weight": 100.0,
  "weight_ok": true
}
```

Returns `422` if more than 50 constituents are sent (no Yahoo lookup is made) or a weight is not finite. Rate limit: 10/minute.

---

### `POST /api/etf-predictors/{id}/run`

Triggers a prediction run as a background task. Returns immediately; progress visible in Notifications.

**Response:** `{"status": "success", "message": "ETF predictor {id} run initiated."}`

Returns 404 if not found, and 409 `busy` while the predictor's pre-open job (`etf_predictor_{id}_pre_job`) is running.

How a run works (this endpoint, the scheduled jobs and the detail page share the engine):

* **Dates:** sessions come from the ETF's exchange calendar. The target is today until today's session closes, else the next session.
* **Base price (`last_etf_close`):** while the ETF trades, its live price; otherwise the close of its latest completed session, from Yahoo's daily bar, else the stored price history (if on the same price scale), else the session's last 5-minute bar. With none of these the run ends in an error and stores nothing. The engine result names the source in `base_source`; it is not stored or returned by the API.
* **Moves:** while the ETF is closed, constituent returns and the FX change are counted from that same close.
* **Storing:** a later next-open forecast replaces the unresolved one for the same target date, so the last one before the open counts; one made while the ETF trades is not stored. An intraday impact forecast keeps the first one of the day. Opening the detail page computes and stores a forecast the same way.
* **Closed days:** on a day without a session of the ETF's exchange, a run of this endpoint or the scheduled jobs is skipped, with a Success notification, if a next-open forecast is stored and no constituent market has traded since it was made.

Rate limit: 5/minute.

---

### `POST /api/etf-predictors/{id}/fill-actuals`

Triggers an actuals-fill pass for this config as a background task. Fetches the current ETF price and fills `actual_open` for unresolved prediction rows.

Returns 404 if not found, and 409 `busy` while the predictor's post-close job (`etf_predictor_{id}_post_job`) is running.

Rate limit: 5/minute.

---

### `GET /api/etf-predictors/{id}/predictions`

Returns prediction history and accuracy summary for a specific config.

**Response:**
```json
{
  "status": "success",
  "next_open": {
    "rows": [
      {
        "id": 42,
        "target_date": "2026-06-11",
        "predicted_price": 8543.21,
        "bias_corrected_price": 8560.00,
        "blended_price": 8551.10,
        "actual_open": 8512.00,
        "pct_error": 0.37,
        "direction_correct": 1,
        "signal_source": "intraday_post_close",
        "wrong_base": 0
      }
    ],
    "summary": {
      "total_predictions": 45,
      "wrong_base_count": 0,
      "resolved_count": 40,
      "direction_accuracy_pct": 62.5,
      "mae": 31.4,
      "mape_pct": 0.38,
      "last_10_direction_pct": 70.0,
      "last_30_direction_pct": 60.0,
      "bias_corrected": { "resolved_count": 40, "direction_accuracy_pct": 65.0, "mae": 29.1, "mape_pct": 0.35 },
      "blended": { "resolved_count": 40, "direction_accuracy_pct": 67.5, "mae": 27.8, "mape_pct": 0.33 }
    }
  },
  "us_open_impact": { "rows": [], "summary": {} }
}
```

A row with `wrong_base: 1` started from an older close of the ETF than the latest completed session. It is listed in `rows`, counted in `wrong_base_count`, and left out of `total_predictions`, `resolved_count`, every accuracy figure, the bias correction and the blend weights.

`bias_corrected_price`/`bias_corrected_change_pct` and `blended_price`/`blended_change_pct` are tracked alongside the standard `predicted_price` for later comparison — they don't drive any other calculation. Both are `null` until a config has at least 10 resolved predictions of that `prediction_type` to calibrate from. `POST /run` below doesn't echo these (it only returns an "initiated" ack) — they show up here and on the `/etf-predictor/{id}` detail page, which calls the prediction engine directly.

Returns 404 if config not found.

Rate limit: 20/minute.

---

### `GET /etf-predictor`

HTML page. Renders tile grid — one tile per configured predictor with last prediction, last actual, and direction accuracy summary.

### `GET /etf-predictor/{id}`

HTML page. Renders the detail view for a single predictor: accuracy metrics, prediction history table, Plotly accuracy-over-time chart, and ETF composition.

---

## 23. Forensic Screener

Monthly accounting forensics across portfolio and watchlist tickers. Computes Piotroski F-Score (checks passed of those computed, at most 9), Altman Z-Score (bankruptcy risk), and Beneish M-Score (earnings manipulation) from annual financial statements (a year in which Yahoo omits `Total Revenue` gets it from Gross Profit plus Cost Of Revenue, else Operating Revenue, else LSE Data's revenue while LSE Data is on, never for a Financial Services company). Only fiscal years present in all three statements are scored, and a prior year not about 12 months older is not used. A ticker newly added to the Watchlist or first traded is scored at once without waiting for the monthly run (the forensic alert still comes only from the monthly run). Scores are stored in the `stock_signals` table and displayed at `/forensic-screener`.

### `GET /api/forensic-scores`

Returns the latest forensic scores for all portfolio and watchlist tickers.

**Response:**
```json
{
  "status": "success",
  "results": [
    {
      "ticker": "AAPL",
      "company_name": "Apple Inc.",
      "sector": "Technology",
      "piotroski_f_score": 7,
      "altman_z_score": 4.21,
      "beneish_m_score": -2.45,
      "forensic_last_updated": "2026-06-01 07:12:00",
      "flag_piotroski": false,
      "flag_altman": false,
      "flag_beneish": false,
      "piotroski_checks": 9,
      "forensic_period_end": "2025-09-27",
      "unsuited_models": [],
      "industry_unknown": false,
      "statements_source": null
    }
  ]
}
```

`statements_source` is `null` when the scores come from Yahoo Finance's statements, else the name of the other source (`"LSE Data (London Strategic Edge)"`): a company Yahoo has no annual statements for is scored from LSE Data's while LSE Data is on (never a Financial Services or unknown-sector company; no Beneish M-Score for UK companies). The Forensic Screener shows it as a badge beside the F-Score.

`piotroski_f_score` is the number of checks passed of `piotroski_checks` computed (at most 9; at least 5 are needed for a score). `forensic_period_end` is the end date (`YYYY-MM-DD`) of the fiscal year scored. `unsuited_models` lists the models (`piotroski`, `altman`, `beneish`) that are not suited to the company: all three for banks, insurers, asset managers, brokers (Capital Markets), lenders (Credit Services except payment networks such as Visa and Mastercard), mortgage finance companies, financial conglomerates, shell companies and investment companies and trusts; `altman` and `beneish` for companies that hold clearing margin, settlement or client money (LSE Group, ICE, CME, Nasdaq, Cboe, Deutsche Börse, Euronext, Coinbase, PayPal, Western Union, Wise, ADP and Paychex); `beneish` for Real Estate. `industry_unknown` is `true` when the company could be a lender because its industry is missing (sector Financial Services, or no sector): all three models are then listed as unsuited and it is not judged. A score of a model that is not suited is still returned and never flagged.

Flag thresholds: `flag_piotroski` = true when fewer than 4 in 9 of the computed checks pass (9 × score < 4 × checks); `flag_altman` = true when Z' < 1.1 (the distress zone; airlines, supermarkets and others with negative working capital often score low without being in distress); `flag_beneish` = true when M > −1.78 (fast sales growth or an acquisition alone can cause it). The three flags are `null` until a scoring run has judged the ticker.

Beneish M = −4.84 + 0.920 DSRI + 0.528 GMI + 0.404 AQI + 0.892 SGI + 0.115 DEPI − 0.172 SGAI + 4.679 TATA − 0.327 LVGI. DSRI takes total Receivables, else Accounts Receivable, using the same line in both years.

---

### `POST /api/forensic-scores/run-fetch`

Triggers an immediate background run of the **Forensic Quarterly Data Fetch** job, which downloads annual financial statements from Yahoo Finance and caches them to `data/fundamentals/quarterly/` (LSE Data's statements for companies Yahoo has none for are fetched by the Data Source Collector instead). Incremental — skips tickers with a cache file younger than 30 days (7 days when its statements end in different fiscal years).

**Auth:** Required (session cookie + CSRF token).

**Response:** `{"status": "success", "message": "Forensic Quarterly Data Fetch started."}`

---

### `POST /api/forensic-scores/run-score`

Triggers an immediate background run of the **Forensic Accounting Scores** job, which loads cached annual statements (Yahoo's, or LSE Data's for a company Yahoo has none for), computes all three forensic scores, and writes them to `stock_signals`. It sends at most one **Forensic Accounting Alert** per run, listing only companies newly flagged by a model, or still flagged on a later fiscal year. The first run records the standing flags without an alert. A fiscal year counts as later when it ends more than 31 days after the one told. A later year without the flag re-arms it; a score that could not be computed and an unknown industry change nothing.

**Auth:** Required (session cookie + CSRF token).

**Response:** `{"status": "success", "message": "Forensic Accounting Scores started."}`

---

### `POST /api/trigger-treasury-auction-check`

Triggers an immediate background run of the **Sovereign Debt Auction Monitor** (`macro.treasury_auction_engine.check_auction_results()`), upserting every US Treasury auction result published since the newest stored one (a missed run self-heals), firing a weakness alert if today's auction is weak, and sending a "Sovereign Debt Auction Feed Stale" warning when the newest stored auction is more than 7 days old (the text says the feed has stopped publishing results or the fetch keeps failing). A failed TreasuryDirect fetch (DNS error, timeout, HTTP error, bad JSON) or a database error ends the run with an Error notification instead of a Success one, after the stored auctions' weak flags and the stale-feed warning are re-checked; a working fetch with no new auctions is a success. Used by the "Run Now" button on the `/treasury-auctions` tools page; shares the same job id (`macro_auction_job_am`) as the scheduled AM check, so it updates the same Master APScheduler Matrix row.

**Auth:** Required (session cookie + CSRF token).

**Response:** `{"status": "success", "message": "Sovereign Debt Auction Monitor check initiated in the background. Check System Notifications for progress updates."}`

---

### `GET /api/monte-carlo/accounts`

Returns per-account portfolio values for every active Ghostfolio account (if Ghostfolio is configured) plus every built-in Trading account, using `risk.xray_engine.resolve_scope_holdings()` for the built-in tiles — so this populates correctly with Ghostfolio disabled. Used to populate the account-selector bar on the Monte Carlo page.

**Auth:** Required (session cookie).

**Rate limit:** 10 requests/minute.

**Response (success):**

```json
{
  "status": "success",
  "accounts": [
    {"id": "<uuid>", "name": "ISA", "value": 45321.50},
    {"id": "acct:3", "name": "Trading (Built-in)", "value": 12890.00}
  ],
  "total": 58211.50
}
```

**Response (no Ghostfolio accounts and no built-in Trading accounts with holdings):**

```json
{"status": "error", "message": "No accounts with holdings configured."}
```

---

### `POST /api/monte-carlo/run`

Runs a forward-looking Monte Carlo Wealth Simulation and returns percentile fan data for the holdings of the requested account scope (`risk.xray_engine.resolve_scope_holdings()`). Computes 1,000 correlated GBM paths. Volatility comes from `xray_risk_cache` and pairwise correlations from the daily-return matrix (`daily_matrix_json`) of `xray_correlation_matrix`, both measured in `BASE_CURRENCY` (projected to the nearest valid correlation matrix, then Cholesky decomposition), both read under the X-ray benchmark key. A missing volatility is assumed to be 20% a year and a pair without a measured correlation is treated as unrelated; each is named in `warnings`. Drift is set per holding by its class. Results are not persisted: they are computed fresh on every call. Amounts are in `BASE_CURRENCY`.

Drift classes:

- **Cash** (Treasury Bills): zero volatility. Default 3.0%, a long-run assumption rather than today's yield.
- **Bond/Fixed Income** (default 5.0%).
- **UK Equity** (default 6.5%): pence- or pound-quoted shares (`GBP`, `GBp`, `GBX`), by the currency the ticker is quoted in (`accounts.accounts_engine.native_currencies()`), not the one a trade was entered in. Funds are never classed as UK Equity, because their trading currency does not say where they invest.
- **Global Equity ETF** (default 7.0%): other equities, and any holding whose contents are unknown (every built-in ETF or mutual fund), which is marked `class_recognised: false`.

The defaults are `tools.monte_carlo_engine.ASSET_CLASS_DRIFTS_PCT`. The bond and cash defaults are rounded from published assumptions for a sterling investor, whatever `BASE_CURRENCY` is; `DRIFT_SOURCES` holds the source and data date of each, which the page shows below its input. That source is J.P. Morgan's [Long-Term Capital Market Assumptions](https://am.jpmorgan.com/us/en/asset-management/adv/insights/portfolio-insights/ltcma/), 2027 edition, sterling table: UK gilts 5.1% and UK cash 2.9% a year, compound. The two equity defaults are this app's own choice, below the same table's figures when those are put on the same basis (before the drag from volatility).

Each holding's yearly log return is drawn from a normal distribution: over 10 to 30 years fat tails average out and hardly change the percentiles.

The model resets the mix to the starting weights every year and adds 12 x `monthly_contribution` at the end of each year, not raised with inflation. Withdrawals, tax and fees are not modelled.

**Auth:** Required (session cookie).

**Rate limit:** 10 requests/minute.

**Request body:**

```json
{
  "portfolio_value": 50000.0,
  "monthly_contribution": 500.0,
  "horizon_years": 20,
  "target_wealth": 250000.0,
  "drift_overrides": {
    "Global Equity ETF": 7.0,
    "UK Equity": 6.5,
    "Bond/Fixed Income": 5.0,
    "Cash": 3.0
  },
  "inflation_pct": 2.5,
  "account_id": "all",
  "target_in_todays_money": false
}
```

| Field | Type | Default | Description |
|---|---|---|---|
| `portfolio_value` | float | required | Current portfolio value, above 0 |
| `monthly_contribution` | float | 0.0 | Monthly investment, 0 or more; added as a yearly total at the end of each year |
| `horizon_years` | int | required | Projection horizon in years (1 to 50) |
| `target_wealth` | float | 0.0 | Target wealth for the probability of success (0 = disabled) |
| `drift_overrides` | dict | {} | Continuous yearly growth assumption (%) per class, before inflation and the drag from volatility. Keys: `Global Equity ETF`, `UK Equity`, `Bond/Fixed Income`, `Cash`. An omitted class keeps its default |
| `inflation_pct` | float | 2.5 | Annual inflation rate, 0 or more, for the real-wealth series |
| `account_id` | string | "all" | `all`, `acct:<id>` of a built-in account, or the id of an active Ghostfolio account; at most 64 characters. The mix of that scope is simulated |
| `target_in_todays_money` | bool | false | `true` compares `target_wealth` with wealth after inflation; `false` with the plain future amount |

**Response:**

```json
{
  "status": "success",
  "percentiles": {
    "p5":  [50000.0, ...],
    "p25": [...],
    "p50": [...],
    "p75": [...],
    "p95": [...]
  },
  "percentiles_real": { "p5": [...], "p25": [...], "p50": [...], "p75": [...], "p95": [...] },
  "probability_of_success": 0.73,
  "target_in_todays_money": false,
  "median_final": 187000.0,
  "p5_final": 62000.0,
  "horizon_years": 20,
  "n_simulations": 1000,
  "portfolio_volatility": 0.142,
  "warnings": [],
  "assumptions": [
    {
      "symbol": "VWRL.L",
      "name": "Vanguard FTSE All-World UCITS ETF",
      "weight": 0.6,
      "drift_class": "Global Equity ETF",
      "class_recognised": false,
      "drift_pct": 7.0,
      "volatility": 0.13,
      "volatility_measured": true
    }
  ]
}
```

Each percentile array has length `horizon_years + 1` (index 0 = current year, index N = end of horizon). `percentiles_real` contains the same structure with each value divided by `(1 + inflation_pct/100)^t`. `median_final` and `p5_final` are always plain future amounts. `probability_of_success` is `null` when `target_wealth` is 0.

`portfolio_volatility` is a fraction. `warnings` is a list of strings. `assumptions` has one entry per holding, largest weight first: `weight` and `volatility` are fractions, `drift_pct` is a percent, and `volatility_measured` is `false` when the 20% assumption is used (cash is `true`, with volatility 0).

An `all` scope with no holdings answers 200: it is simulated as a single global equity investment, with a warning.

**Errors** (`{"status": "error", "message": "..."}` for 404 and 503):

| Status | When |
|---|---|
| `404` | Unknown account scope |
| `503` | The scope is unavailable: a single account with no holdings, or Ghostfolio in scope but not configured or failing authentication |
| `422` | Invalid request: an unknown drift class, a number that is not finite or is out of range, or an `account_id` over 64 characters |

---

### `GET /api/performance-analytics/accounts`

Returns the same account-tile list and total as `GET /api/monte-carlo/accounts` — both endpoints call the shared `accounts.accounts_engine.list_scope_accounts_with_values()` so their tiles never drift apart. Used to populate the account-selector bar on the Portfolio Tearsheet page.

**Auth:** Required (session cookie).

**Rate limit:** 10 requests/minute.

**Response:** identical shape to `GET /api/monte-carlo/accounts` above.

---

### `GET /api/performance-analytics/report`

Returns the **Portfolio Tearsheet** report for an account scope — native (non-quantstats) risk-adjusted return ratios, drawdown duration analytics, distribution/tail stats, win/loss stats, and the 4 chart payloads. Pure computation from `risk.xray_engine.get_scope_return_series()` — no DB writes, no scheduled job.

**Auth:** Required (session cookie).

**Rate limit:** 10 requests/minute.

**Query params:**

| Param | Type | Default | Description |
|---|---|---|---|
| `account_id` | string | `"all"` | `"all"` = every configured source combined; a Ghostfolio account UUID; or `"acct:{id}"` for one built-in Trading account |

The report covers all the stored history the in-scope holdings share; `return_days` is that day count. `annualized_return`, `sortino_ratio` and `calmar_ratio` (shown as Return / Worst Fall) are `null` below 252 days.

**Response (sufficient cached history — ≥30 overlapping trading days):**

```json
{
  "status": "success",
  "account_id": "all",
  "annualized_return": 0.084,
  "return_days": 498,
  "metrics": {
    "risk_adjusted_ratios": {
      "sortino_ratio": 1.12, "calmar_ratio": 0.61, "omega_ratio": 1.08, "profit_factor": 1.15
    },
    "drawdown_analytics": {
      "max_drawdown": -0.1382, "longest_drawdown_days": 47, "time_underwater_days": 12, "ulcer_index": 0.0421
    },
    "distribution_tail_stats": {
      "best_day": 0.0312, "worst_day": -0.0287, "best_month": 0.0511, "worst_month": -0.0433, "tail_ratio": 1.09
    },
    "win_loss_stats": {
      "win_rate": 0.5238, "avg_win": 0.0091, "avg_loss": -0.0084, "payoff_ratio": 1.08,
      "max_consecutive_wins": 6, "max_consecutive_losses": 5
    }
  },
  "charts": {
    "underwater": [{"date": "2025-01-02", "value": 0.0}, "..."],
    "cumulative_growth": {"dates": ["2025-01-02", "..."], "portfolio": [100.0, "..."], "benchmark": [100.0, "..."]},
    "monthly_heatmap": {"years": [2025], "months": [1, 2, "...", 12], "matrix": [[0.021, -0.014, null, "..."]]},
    "histogram": {"returns": [0.004, -0.002, "..."], "mean": 0.0003, "var_95": -0.0142}
  },
  "data_warnings": []
}
```

**Response (fewer than 30 overlapping cached days; `return_days` is `null` when no shared series exists, otherwise the number of days):**

```json
{
  "status": "success",
  "account_id": "acct:5",
  "annualized_return": null,
  "return_days": null,
  "metrics": null,
  "charts": null,
  "data_warnings": ["Not enough cached return history for this scope yet — need at least 30 overlapping cached trading days across the in-scope holdings."]
}
```

**Response (scope has no holdings):** `{"status": "error", "message": "No holdings found for this scope..."}`.

`monthly_heatmap.matrix` rows are ordered by `years`, columns by `months` (1–12); a `null` cell means that scope had no cached return data for that calendar month. Every fractional field (`sortino_ratio`, `max_drawdown`, etc.) follows the same sign convention as the equivalent X-ray field (drawdowns and losses are negative).

---

### `GET /api/portfolio-optimizer/accounts`

Returns the same account-tile list and total as `GET /api/monte-carlo/accounts` — all three account-picker endpoints call the shared `accounts.accounts_engine.list_scope_accounts_with_values()`. Used to populate the account-selector bar on the Portfolio Optimizer page.

**Auth:** Required (session cookie).

**Rate limit:** 10 requests/minute.

**Response:** identical shape to `GET /api/monte-carlo/accounts` above.

---

### `GET /api/portfolio-optimizer/candidates`

Returns the candidate-ticker checklist for an account scope: every held ticker (`held: true`, its actual current weight) plus every Watchlist ticker not already held (`held: false`, `current_weight: 0.0`) — powers the Portfolio Optimizer page's checkbox list.

**Auth:** Required (session cookie).

**Rate limit:** 10 requests/minute.

**Query params:**

| Param | Type | Default | Description |
|---|---|---|---|
| `account_id` | string | `"all"` | `"all"` = every configured source combined; a Ghostfolio account UUID; or `"acct:{id}"` for one built-in Trading account |

**Response:**

```json
{
  "status": "success",
  "account_id": "acct:5",
  "candidates": [
    {"symbol": "VWRL.L", "name": "Vanguard FTSE All-World UCITS ETF", "current_weight": 0.62, "held": true, "history_days": 251},
    {"symbol": "IGLT.L", "name": "iShares UK Gilts 0-5yr UCITS ETF", "current_weight": 0.38, "held": true, "history_days": 251},
    {"symbol": "AAPL", "name": "Apple Inc.", "current_weight": 0.0, "held": false, "history_days": 251}
  ]
}
```

`history_days` is the number of daily returns in the ticker's last year of cached price history (up to ~251), read with `risk.xray_engine.fetch_close_returns_from_parquet(..., cache_only=True)` so this endpoint never triggers a Yahoo fetch; `0` when no history is cached. The page shows it in the checklist and unticks tickers below the **Min Days of History** box.

**Response (scope has no holdings):** `{"status": "error", "message": "No holdings found for this scope..."}`.

---

### `POST /api/portfolio-optimizer/run`

Runs the **Portfolio Optimizer** for a chosen candidate ticker set and returns suggested Min-Variance and Equal Weight weights plus an efficient-frontier curve. Two allocation modes: `unconstrained` (the API default; closed-form, weights may be negative) and `long_only` (`scipy.optimize.minimize(method="SLSQP")` with `0 ≤ w ≤ max_weight` and `Σw = 1 − cash_reserve`; the page selects this mode by default). Pure computation via `backtesting.portfolio_optimizer_engine.optimize_portfolio()` — no `cvxpy` dependency, no DB writes, no scheduled job. Each ticker's daily returns are converted to `BASE_CURRENCY` by compounding them with the dated FX move (`{currency}{BASE}=X` daily close on or before each date, at most 3 days old; never a live or 1.0 fallback). A ticker whose quote currency is unknown or whose FX history is not cached yet is left out with a named `data_warnings` entry (the missing rate history is fetched in the background; try again shortly). Tickers refreshed by the latest X-ray precompute use `xray_returns_cache`; any other candidate (e.g. a Watchlist-only or since-sold ticker) is read from its stored price history (`risk.xray_engine.fetch_close_returns_from_parquet`).

**Auth:** Required (session cookie).

**Rate limit:** 10 requests/minute.

**Request body:**

```json
{"account_id": "acct:5", "include_tickers": ["VWRL.L", "IGLT.L", "AAPL"],
 "mode": "long_only", "max_weight": 0.2, "cash_reserve": 0.05}
```

| Field | Type | Default | Description |
|---|---|---|---|
| `account_id` | string | `"all"` | Same scope semantics as the other endpoints above |
| `include_tickers` | array of strings | `[]` | The checked candidate tickers from `GET .../candidates`; must be ≥2 after resolution |
| `mode` | `"unconstrained"` \| `"long_only"` | `"unconstrained"` | Allocation mode; any other value returns 422 |
| `max_weight` | float in (0, 1] | `1.0` | **Weight Cap** per ticker (decimal). Used only in `long_only`; out-of-range returns 422 |
| `min_history_days` | int in [0, 252] | `0` | **Min Days of History**: candidates with fewer days of cached history (same count as `history_days` from `GET .../candidates`) are removed before solving and named in `data_warnings` (`"Removed X (12 days) — below the 30-day Min Days of History."`). `0` disables the filter; the page sends 30 by default |
| `cash_reserve` | float in [0, 1) | `0.0` | **Cash Reserve** held back as cash (decimal). Used only in `long_only`; out-of-range returns 422 |
| `strategy` | string \| null | `null` | A Strategy Backtester strategy id (`GET /api/strategy-backtester/meta`). Adds that strategy's long-only target mix and buy/sell amounts through `backtesting.strategy_backtest_strategies.snapshot_target()`, the same decision rule the backtest replays; an unknown id returns 422, and so does `max_sharpe` (a strategy whose `in_optimizer` is `false`, available only in the Strategy Backtester). Weight Cap and Cash Reserve affect only the Rolling Steadiest Mix (`min_variance`), and only in `long_only` |

**Response (sufficient data):**

```json
{
  "status": "success",
  "account_id": "acct:5",
  "mode": "unconstrained",
  "max_weight": null,
  "cash_reserve": null,
  "weights": [
    {"symbol": "VWRL.L", "name": "Vanguard FTSE All-World UCITS ETF", "current_weight": 0.62,
     "suggested_weight_mv": 0.41, "suggested_weight_ew": 0.3333,
     "suggested_weight_strategy": null, "trade_value": null,
     "is_new_addition": false, "is_short": false},
    {"symbol": "IGLT.L", "name": "iShares Core UK Gilts UCITS ETF", "current_weight": 0.38,
     "suggested_weight_mv": 0.62, "suggested_weight_ew": 0.3333,
     "suggested_weight_strategy": null, "trade_value": null,
     "is_new_addition": false, "is_short": false},
    {"symbol": "AAPL", "name": "Apple Inc.", "current_weight": 0.0,
     "suggested_weight_mv": -0.03, "suggested_weight_ew": 0.3333,
     "suggested_weight_strategy": null, "trade_value": null,
     "is_new_addition": true, "is_short": true}
  ],
  "risk_free_rate": 0.045,
  "efficient_frontier": {
    "points": [{"return": 0.052, "volatility": 0.081}, "..."],
    "min_variance": {"return": 0.052, "volatility": 0.081},
    "equal_weight": {"return": 0.058, "volatility": 0.092},
    "current": {"return": 0.048, "volatility": 0.104}
  },
  "estimation_window": {"start": "2025-10-06", "end": "2026-10-06", "trading_days": 251},
  "growth": {"dates": ["2025-10-06", "..."], "series": [{"key": "mv", "label": "Steadiest Mix", "values": [100.4, "..."]}]},
  "strategy": null,
  "base_currency": "GBP",
  "data_warnings": []
}
```

`growth` holds one series per mix (`current`, `mv`, `ew` and, with a strategy, `strategy`) as the value of 100 invested at the start, compounding each day's return of the mix's constant weights over `estimation_window`; weight not invested earns each day's short rate, `current` uses the rescaled current weights and is absent when none of the compared tickers is held. It is in-sample for the Steadiest Mix. `null` when no weights are returned.

`current_weight` is each compared ticker's share of the scope rescaled once so that the compared tickers add up to 100% (all `0.0` when none is held). That one vector is used for `weights[].current_weight`, `efficient_frontier.current`, the `current` growth line and `trade_value`. When the compared tickers are not about 100% of the portfolio (more than 1 percentage point away) and at least one of them is held, a `data_warnings` entry gives their share.

`strategy` is `null` unless a `strategy` was requested; otherwise `{id, label, available, reason}`. When `available`, every row carries `suggested_weight_strategy` (the strategy's target, always long-only) and `trade_value` = `(target − current_weight) × value of the compared holdings` in `base_currency` (the whole scope value when none of them is held). When the strategy has no valid mix for the selection, `available` is `false`, `reason` says why, a `data_warnings` entry is added and the per-row fields are `null`. Trade amounts exclude trading costs, stamp duty and whole-share rounding.

`efficient_frontier` is present on every response that returns weights. `efficient_frontier.current` is the current allocation (the rescaled `current_weight` values) on the same return/volatility axes; it is `null` if none of the compared tickers is held (e.g. every included ticker is a not-yet-held Watchlist addition).

**Response (fewer than 2 tickers, fewer than 30 overlapping cached days, or an infeasible Weight Cap):**

```json
{"status": "success", "account_id": "acct:5", "mode": "long_only", "max_weight": 0.2,
 "cash_reserve": 0.0, "weights": null, "risk_free_rate": null, "efficient_frontier": null,
 "estimation_window": null, "data_warnings": ["Need at least 2 tickers to optimize a portfolio."]}
```

If the selected tickers share fewer than 30 overlapping trading days, the tickers with the shortest history are removed one at a time (ties broken by symbol) until the rest do, and a `data_warnings` entry names each one with its day count: `"Removed NEWCO (15 days) — not enough overlapping cached return history with the other selected tickers (need at least 30 overlapping trading days)."` The run then continues with the remaining tickers. Tickers with no history at all are listed separately (`"... excluded — no aligned return history: ..."`).

`estimation_window` is filled in once return history has resolved (so it is present on an infeasible-cap response). A Weight Cap is infeasible when `N × max_weight < 1 − cash_reserve` for the N tickers left after exclusions; the warning names the smallest workable cap.

**Response (scope has no holdings):** `{"status": "error", "message": "No holdings found for this scope..."}`.

In `unconstrained` mode `suggested_weight_mv` is the closed-form result `w ∝ Σ⁻¹·1`, normalized to sum to 1, with no shorting/position-cap constraints, so a weight can be negative (`is_short: true`); it is never clipped. `max_weight`/`cash_reserve` are echoed as `null` and ignored. The frontier `points` use two-fund separation: the Min-Variance weights plus a multiple of the zero-sum shift `Σ⁻¹·(μ − r_mv·1)`, where `r_mv` is the Min-Variance return. There are 25 target returns from `r_mv` up to the best single ticker's return (if short positions already lift `r_mv` to or above that, up to `r_mv` plus the spread of ticker returns), or a single point when all returns are equal. The curve does not depend on the risk-free rate.

In `long_only` mode Min-Variance minimises `wᵀSw` with SLSQP under `0 ≤ w ≤ max_weight`, `Σw = 1 − c` (c = `cash_reserve`; cash is assumed to earn `risk_free_rate`, the mean short rate of the window). `S` is the shrunk covariance of `backtesting.portfolio_optimizer_engine.steadier_covariance()` (Ledoit-Wolf on standardised daily returns; see `assets/strategy_backtester.md` §2). It only chooses weights, those of the frontier included: every returned `volatility` uses the plain covariance, so `efficient_frontier.current` or `equal_weight` can show a volatility slightly below `min_variance`. The solution is checked for solver success, finite values and constraint residuals; a failed check is reported as unavailable, never clipped or renormalised. The frontier `points` are minimum-variance solves at up to 25 target returns between the Min-Variance mix and the highest return the bounds allow, and their `return` values include the cash contribution `c·rf`. A near-singular covariance matrix adds a warning. `is_short` is always `false`.

`suggested_weight_ew` is the Equal Weight Mix, `(1 − c)/N` per ticker (`1/N` in `unconstrained`), plotted as `efficient_frontier.equal_weight`. `estimation_window` gives the first/last date and count of the overlapping daily returns used. `risk_free_rate` is the mean over `estimation_window` of the daily short rate (`helpers.short_rate_helpers.short_rates_on()`: the stored Bank Rate or Fed funds rate of `BASE_CURRENCY`, else `config.json`'s `RISK_FREE_RATE`), the same daily series X-ray and the Tearsheet use. With a Cash Reserve, `data_warnings` says for how many days the configured rate is assumed.

---

## 19. Accounts

Native, database-backed brokerage accounts + transaction ledger (`/accounts`). Coexists with Ghostfolio — built-in account holdings are merged into the Portfolio page alongside any Ghostfolio-synced accounts (see `accounts.accounts_engine.get_combined_holdings`). Backed by the `accounts`, `account_transactions`, `account_value_history`, and `account_price_history` SQLite tables. `House`/`Pension` accounts are tracked standalone via the **Account Price Scraper** (a generic URL + CSS-selector price feed, configured from the account's own tile/detail page rather than the Settings page) — see the dedicated endpoints below.

### `GET /accounts`

HTML page. Renders the account list, create-account form, and the shared Buy/Sell/Dividend/Interest/Fee/Cash transaction modal. For foreign-currency Buy transactions, the modal can calculate the trade exchange rate from the broker's total cost in base currency (including fees), quantity, per-share price, and fee. Foreign-currency dividends use the net amount received and withholding. A fee in the trade currency shares the inferred rate; a fee in another currency uses its own entered fee rate. The calculated trade rate is submitted as the transaction's explicit `exchange_rate`. With the type set to Dividend, the Ticker field suggests only tickers that are or were held in the chosen account, matched by prefix as you type (`GET /api/accounts/{id}/held-tickers`), and the server refuses any other ticker. Each tile tags itself `[PENDING ACTION]` (`×N` for several) with the title of every item in its `pending_actions`, and the navbar shows the account-wide total (`GET /api/accounts/pending-actions`).

### `GET /accounts/{id}`

HTML page. Renders the account detail view: value-over-time chart with 1M/1Y/YTD/MAX range buttons (client-side Plotly, fed by `GET /api/accounts/{id}/value-history`, sourced from `account_value_history`; days with a holding counted at cost are drawn as a red "Partly valued at cost (no price)" line, and a note under the chart says when past values wait for a rebuild), summary tiles (cash balance, equity value, realized P&amp;L, dividend/interest income, activity count), live return tiles (1D/1W/1M/3M/6M/1Y return, Unrealized P&amp;L, Money-Weighted Rate of Return — fed by `GET /api/accounts/{id}/live-performance`, auto-refreshing while the page stays open when `UI_PREFERENCES.LIVE_DETAILS` is enabled), Holdings (with current market value, allocation %, and unrealized performance %, live-priced from `market_pulse_cache` when fresh), Closed Positions, the full Activities ledger (inline edit/delete via the shared transaction modal), and Cash Balance History. Used by Trading accounts only — redirects to `/accounts` for an unknown or soft-deleted account id, to `/accounts/{id}/pension` for a Pension account, and to `/accounts/{id}/house` for a House account (both have their own dedicated pages below). The selected chart range is read server-side from the `acct_chart_period` cookie (default `max`) to pick the initial dataset, then persisted client-side in `static/js/account_detail.js` whenever a range button is clicked, so it carries over to every other Trading account.

### `GET /accounts/{id}/pension`

HTML page. Dedicated Pension account detail view (used instead of the generic ledger page above for this account type): unit price chart (`visuals.ticker_charts.create_pension_unit_price_chart`, sourced from `account_price_history` — the scraped/imported fund unit value) and value-over-time chart (`visuals.ticker_charts.create_pension_value_chart`, sourced from `account_value_history` — plots `total_value` only, with the y-axis auto-ranging to the data, and has no range buttons — unlike the Trading account detail page's client-side chart, which also plots Cash/Net Contributions and supports 1M/1Y/YTD/MAX). A Pension's snapshot always stores `cash_value = 0` (`accounts.accounts_engine.snapshot_all_accounts`/`resnapshot_account`/`backfill_value_history`) — Pension has no real cash sub-ledger, so `cash_balance()`'s `initial_cash` baseline must not leak in, or `total_value` stops matching the "Pension Value" tile's `equity_value`. Summary tiles show Pension Value plus Performance % over 1 month / YTD / 1 year, computed from the unit price history via `accounts.accounts_engine.pension_performance` (`null`/`—` for any window not yet covered by price history), a 1y Fee tile from `accounts.accounts_engine.pension_annual_fee` (Admin Fees of the last 365 days in base currency; periods missing from the fee history are priced at the median fee fraction of units held over the last 12 recorded Admin Fees times the current Pension Value, at the median gap between recorded fees, and the tile is then marked "est."; shows the implied annual rate, and `—` with "Needs two recorded Admin Fees" below two recorded fees), Pay In / Admin Fee actions (the Pay In modal previews the units bought and the whole pension value after it, at the latest stored unit price and naming its date, and its Find Date button works out the date from the provider's total units through `GET /api/accounts/{id}/pension/contribution-date`), the Account Price Scraper config, and an Activities table (Date, Type, Ticker — using the account's `pension_ticker_label` if set, else the internal `PENSION-{id}` ticker — Qty, Unit Price, Total, Running Total Units, Notes, Delete only — no Edit, since every row is system-generated and the generic Buy/Sell edit modal always submits `update_cash: true`, which would corrupt the cash-free ledger), sorted newest-first. The Admin Fee modal's live preview shows the removed units, fee cost, and the whole Pension account value after the fee (`remaining units × selected transaction-date unit price`) in the account currency. Redirects to `/accounts` for an unknown account id or a non-Pension account.

### `GET /accounts/{id}/house`

HTML page. Dedicated House account detail view (used instead of the generic ledger page above for this account type) — deliberately minimal, since a House account has no transactions/holdings concept at all: just the value-over-time chart (`visuals.ticker_charts.create_house_value_chart`, sourced directly from `account_price_history`'s raw scraped/imported/purchase price points — the only "all available data points" House has, since there's no per-unit price to derive a separate total from — y-axis auto-ranges the same way the Pension value chart does) and the Account Price Scraper config. Redirects to `/accounts` for an unknown account id or a non-House account.

### `GET /api/accounts`

Returns all non-deleted accounts. The stored scraper request headers may carry a provider cookie or `Authorization` value, so `scraper_headers` is never returned: each account carries `scraper_headers_set` (boolean) instead (`db.account_store._public_account()`, which `get_account()`/`get_accounts()`/`get_watchlist_account()` all apply; the scraper reads the real value through `db.account_store.get_scraper_headers()`). Each account is annotated with `scraper_last_status` (`"success"` | `"error"` | `null`) — the most recent run outcome of that account's `account_scraper_{id}_job` from `scheduler_run_log`, or `null` if the scraper is disabled or has never run. Powers the green/red status dot next to the Scraper button on House/Pension tiles. Pension and House accounts are additionally annotated with `current_balance` (`accounts.accounts_engine.account_summary()`'s `equity_value` — the live valuation from the latest scraped/imported price, falling back to cost basis if no price exists yet). The Pension tile shows `current_balance` instead of the static `initial_cash`/"Opening Balance". The House tile shows "Initial Purchase" (`initial_cash`), "Current Estimate" (`current_balance`), and "Value gain" (the percentage change of `current_balance` over `initial_cash`, computed client-side in `static/js/accounts.js`) together on one line. Every account is annotated with `pending_actions`: the items from `accounts.pending_actions.pending_account_actions()` that wait for the operator on that account (Auto Top-up confirmations, Pension Reminders, Treasury Bill YTM confirmations; `[]` when none), each with `kind`, `kind_label`, `account_id`, `account_name`, `title` and `detail` — powers the `[PENDING ACTION]` tile tag, which lists each item's `title`. Trading accounts are annotated with `holdings_count`, `equity_value`, `cash_balance` (all from `account_summary()`). Watchlist accounts are annotated with `watchlist_count` and `watchlist_breakdown` (`accounts.accounts_engine.watchlist_summary()` — `{"equity": n, "etf": n, "fund": n, "other": n}`, bucketed from each `watchlist_items.quote_type`), shown on the tile instead of `initial_cash`/currency (irrelevant for a Watchlist).

**Response:**
```json
{
  "status": "success",
  "accounts": [
    {"id": 1, "name": "My ISA", "currency": "GBP", "account_type": "Trading", "initial_cash": 1000.0, "note": null, "pension_ticker_label": null, "scraper_headers_set": false, "scraper_last_status": null, "deleted_at": null, "created_at": "2026-06-25 10:00:00"}
  ]
}
```

---

### `GET /api/accounts/pending-actions`

Every action that is waiting for the operator on a non-deleted account, across all kinds in `accounts.pending_actions.PENDING_ACTION_KINDS`. A deleted account's items are never returned. It is a few indexed reads, so the navbar polls it (`static/js/navbar.js`, on every page load and every 15 seconds) to show the number beside **Accounts**; the badge is hidden at 0. Session authentication only; the `X-API-Key` does not apply.

**Response:**
```json
{
  "status": "success",
  "count": 2,
  "items": [
    {"kind": "autotopup", "kind_label": "Auto Top-up", "account_id": 1, "account_name": "My ISA", "title": "Auto Top-up", "detail": "Due 2026-06-26, expected 200.00 GBP."},
    {"kind": "pension_reminder", "kind_label": "Pension Reminders", "account_id": 2, "account_name": "My Pension", "title": "November 2026 Pay In", "detail": "November 2026 Pay In reminder is waiting."}
  ]
}
```

---

### `POST /api/accounts`

Creates a new account. Returns 422 if `name` is longer than 100 characters (`constants.ACCOUNT_NAME_MAX_CHARS`), `currency` is not a three-letter code or `opened_date` (when given) is not a real `YYYY-MM-DD` date — the last two feed the ledger's transaction currency and date. Rate limit: 30/minute.

**Request body:**
```json
{ "name": "My ISA", "currency": "GBP", "account_type": "Trading", "initial_cash": 1000.0, "opened_date": "2020-03-15", "pension_start_date": null, "opening_balance_units": null, "pension_ticker_label": null, "note": "optional" }
```

`account_type` is optional and defaults to `"Trading"` — must be one of `Trading`, `House`, `Pension`, `Watchlist` (400 if not), but `"Watchlist"` is additionally rejected (400) since that account is created automatically by the system and can't be created, deleted, or converted to/from manually. Only `Trading` accounts are aggregated into the Portfolio page / X-ray; `House`/`Pension` are tracked standalone via the Account Price Scraper (see below). `opened_date` is optional — when set, it's the real-world account-opening date and is used as the Cash Balance History table's opening row date instead of `created_at` (useful when backfilling a historical account); for House/Pension the create/edit form relabels this field (and `initial_cash`) to fit — "Purchase Date"/"Purchase Value" for House, "Opening Balance Date"/"Opening Balance" for Pension — but they're the same two underlying fields. `pension_start_date` is optional and Pension-only in the UI (accepted for any type, but only shown/used for Pension) — a separate, earlier date recording when the pension itself started accumulating, distinct from `opened_date`/"Opening Balance Date"; stored only, with no display built from it. `opening_balance_units` is optional and Pension-only in the UI — how many fund units the Opening Balance (`initial_cash`) amount represents. Setting it on a Pension account (create or update) calls `accounts.accounts_engine.sync_pension_opening_balance()`, which materialises both fields as a real `Buy` transaction against the account's synthetic ticker, dated `opened_date` (falling back to `created_at`) at an implied price of `initial_cash / opening_balance_units` — so the units show up immediately in Holdings/units-held rather than only after a manual Pay In. Editing either field later updates that same transaction in place (tracked via `opening_balance_txn_id`, never duplicated); clearing `opening_balance_units` removes it. `pension_ticker_label` is optional and Pension-only in the UI — a purely cosmetic display name shown instead of the internal `PENSION-{id}` ticker on the Pension detail page; the underlying ticker stored on every transaction never changes, so `accounts.account_scraper_engine.parse_pension_account_id()` and the average-cost ledger are unaffected. Setting `initial_cash`/`opened_date` on a House account (create or update) calls `accounts.accounts_engine.sync_house_purchase_price()`, which seeds/updates the earliest row in `account_price_history` with the purchase value at the purchase date (`source: "purchase"`) — keyed by date, so it upserts in place rather than duplicating on every save — giving the House value chart a real starting point instead of starting at the first scrape. Returns `{"status": "success", "message": "...", "id": <new_account_id>}`.

---

### `PUT /api/accounts/{id}`

Updates an existing account. Same body and 422 validation (`name` length, `currency`, `opened_date`) as POST. Returns 404 if not found or soft-deleted. **`account_type` is immutable once an account is created — a PUT whose `account_type` differs from the existing value is rejected with 400** (e.g. House -> Pension would expose a `PENSION-{id}` synthetic ticker the ledger never created, or vice versa silently orphan a real one). Rate limit: 30/minute.

---

### `DELETE /api/accounts/{id}`

Soft-deletes the account (sets `deleted_at`). Transaction history is preserved. Returns 404 if not found. Rate limit: 30/minute. The Delete button lives in a "Danger Zone" section at the bottom of each account's detail page (Trading/House/Pension — `templates/partials/_delete_account_modal.html` + `static/js/account_danger_zone.js`), not on the account tile, and is gated behind a checkbox-confirmation modal rather than a one-click browser `confirm()`.

---

### `GET /api/accounts/{id}/held-tickers`

Returns every ticker that has at least one `Buy` or `Sell` row in this account, open or closed, sorted by ticker (`db.account_store.get_account_traded_tickers()`). Each entry carries `ticker`, `company_name` and `currency` from the ticker's newest Buy/Sell row. The synthetic `PENSION-{id}` and `TBILL-{id}` tickers are left out. The Add/Edit Transaction modal loads it when the type is `Dividend` and suggests only the tickers that start with what has been typed. Returns 404 if the account does not exist.

**Response:**
```json
{ "status": "success", "tickers": [ { "ticker": "AAPL", "company_name": "Apple Inc.", "currency": "USD" } ] }
```

---

### `GET /api/accounts/{id}/transactions`

Returns all transactions for an account, ordered by `txn_date`. Returns 404 if the account does not exist.

**Response:**
```json
{
  "status": "success",
  "transactions": [
    {
      "id": 1, "account_id": 1, "txn_type": "Buy", "ticker": "AAPL", "company_name": "Apple Inc.",
      "currency": "USD", "txn_date": "2026-01-15", "quantity": 10.0, "unit_price": 150.0,
      "fee": 1.5, "exchange_rate": 0.8, "notes": null, "update_cash": 1, "price_in_pence": 0,
      "ghostfolio_ref": null, "linked_txn_id": null, "created_at": "2026-06-25 10:00:00"
    }
  ]
}
```

---

### `GET /api/accounts/{id}/value-history?period=`

Returns the account's `account_value_history` rows filtered to a chart range — `1m` (30 days), `ytd` (since 1 Jan), `1y` (365 days), or `max` (full history, the default). Powers the 1M/1Y/YTD/MAX range buttons on the Trading account detail page (`accounts.accounts_engine.value_history_for_chart`). Returns 404 if the account does not exist.

`part_at_cost` is `true` on a row where a holding had no price or exchange rate and counts at what was paid for it (always `false` for a House account). `note` is `null` unless past values wait for a rebuild; it is then a sentence that says so and, after a failed read, names what could not be read.

**Response:**
```json
{
  "status": "success",
  "period": "1y",
  "data": [
    {"account_id": 1, "snapshot_date": "2026-01-02", "total_value": 1050.0, "cash_value": 50.0, "equity_value": 1000.0, "net_contributions": 1000.0, "part_at_cost": false}
  ],
  "note": null
}
```

---

### `GET /api/accounts/{id}/live-performance`

Returns the account's live performance figures — equity value, cash balance, total value, unrealized P&amp;L, 1D/1W/1M/3M/6M/1Y period gain/loss (in `BASE_CURRENCY`, not a percentage — see below), and since-inception Money-Weighted Rate of Return (%, Modified Dietz method) — powering the live tile rows on the Trading account detail page. A request counts as use of the Live Price Stream, as `POST /api/market-pulse` does. Serves the persisted `account_performance_cache` row rather than recomputing on every call; the 5-minute intraday scan (`intraday_orchestrator_job`) refreshes this cache for every Trading account as a side effect of its existing price refresh (`accounts.accounts_engine.refresh_performance_cache`), so every browser/tab that polls this endpoint shares one server-side computation instead of each re-deriving it. If no cache row exists yet (e.g. a brand-new account before the next scan cycle), computes and persists one on the fly. Only valid for `Trading`-type accounts — returns 400 for House/Pension/Watchlist. Returns 404 if the account does not exist.

The `return_*` fields are deliberately currency amounts (`end value − start value − net contributions during the period`), not percentages: dividing by the period's starting value produces a wildly misleading number whenever that baseline is small — most commonly when the lookback window is older than the account itself, so it falls back to the earliest available snapshot (near account opening, before real deposits landed, which can be tiny). When the earliest snapshot is later than the account's first transaction (the earliest days are missing), a window that starts before it is `null` instead. `mwrr` is the one genuinely rate-based figure in this response and stays a percentage.

**Response:**
```json
{
  "status": "success",
  "account_id": 4,
  "total_value": 11797.83,
  "equity_value": 11788.68,
  "cash_balance": 9.15,
  "unrealized_pnl": 185.19,
  "return_1d": -0.71,
  "return_1w": -1.37,
  "return_1m": -2.57,
  "return_3m": 35.56,
  "return_6m": 149.3,
  "return_1y": 1273.97,
  "mwrr": 40.01,
  "last_updated": 1782928049.32
}
```

---

### `POST /api/accounts/{id}/reconcile-cash`

Books a `Cash` adjustment transaction for the difference between `accounts.accounts_engine.cash_balance()` and the `actual_balance` (in `BASE_CURRENCY`) the caller reports, e.g. to true up FX rounding drift against a real broker statement (`accounts.accounts_engine.reconcile_cash`). If the difference is less than half a penny, no transaction is created and `delta` is `0.0`. The booked transaction is dated today, denominated directly in `BASE_CURRENCY` with `exchange_rate=1.0` (no FX lookup needed), and flagged `is_adjustment=True` so it can be tagged/filtered in the UI. Returns 404 if the account does not exist; 500 if the transaction fails to write. Rate limit: 30/minute.

**Request:**
```json
{"actual_balance": 1005.32}
```

**Response (adjustment booked):**
```json
{"status": "success", "txn_id": 42, "delta": 5.32, "computed_balance": 1000.0}
```

**Response (already balanced):**
```json
{"status": "success", "delta": 0.0, "computed_balance": 1000.0, "message": "Already balanced — no adjustment needed."}
```

---

### `POST /api/accounts/{id}/transactions`

Adds a transaction to the ledger. `txn_type` must be one of `Buy`, `Sell`, `Fee`, `Dividend`, `Interest`, `Cash` (use `POST /api/accounts/{id}/transfer` for `Transfer` — it is rejected here with 422 since a transfer needs two linked rows across two accounts). If `currency` is omitted, the account's own currency is used. If `exchange_rate` is omitted, it is auto-filled via `accounts.accounts_engine.fx_rate_on_date(currency, txn_date)` (dated daily close at most 3 days old; today or an unspecified date uses the bounded cached quote). When no rate is available the request is rejected with 422 and a message asking for a manual exchange rate — never a live-rate or `1.0` stand-in. `fee` is billed in `fee_currency` — independent of the trade's own `currency` (e.g. a broker's FX spread fee already quoted in base currency on a foreign-currency trade). If `fee_currency` is omitted, it defaults to the trade `currency` (matches the ledger's pre-existing behaviour). If `fee_exchange_rate` is omitted, it is auto-filled the same way as `exchange_rate` when `fee_currency` differs from the trade currency, or reuses the trade's own `exchange_rate` when they match. If `ticker` is provided and not yet present in `asset_profiles`, a background task calls `universe.profile_engine.update_single_profile(ticker)` so it enters the scan pipeline. `isin` is optional, free-text, and purely informational — the instrument's ISIN, which stays stable across a ticker symbol change/delisting, unlike `ticker`; not validated or looked up against any external source. Rate limit: 30/minute.

**Request body:**
```json
{
  "txn_type": "Buy", "txn_date": "2026-01-15", "ticker": "AAPL", "isin": "US0378331005",
  "company_name": "Apple Inc.", "currency": "USD", "quantity": 10, "unit_price": 150.0, "fee": 1.5,
  "exchange_rate": 0.8, "fee_currency": "GBP", "fee_exchange_rate": 1.0,
  "notes": "optional", "update_cash": true, "price_in_pence": false
}
```

Returns `{"status": "success", "message": "...", "id": <new_txn_id>}`. Returns 404 if the account does not exist, 422 if `txn_type` is invalid or is `Transfer`, or if `txn_date` is not a real `YYYY-MM-DD` date, the resolved `currency` / `fee_currency` is not a three-letter code (case kept, so `GBp` is valid) or `ticker` is not a valid ticker (see **Ticker format**) — the message names the field. A `Dividend` must name a ticker that has at least one `Buy` or `Sell` row in this same account (compared case-insensitively); otherwise, including when `ticker` is missing, the request is rejected with 422 and nothing is stored.

---

### `PUT /api/accounts/{id}/transactions/{txn_id}`

Updates a transaction. Same body, validation (422 for a malformed `txn_date`, `currency`, `fee_currency` or `ticker`) and FX auto-fill behaviour as POST. Returns 404 if the account or transaction does not exist, or if the transaction belongs to a different account. Returns 422 if the existing transaction (or the requested new type) is `Transfer` — transfers can't be edited in place; delete and re-create instead. The `Dividend` ticker rule of POST applies too, except that an existing `Dividend` saved with its ticker unchanged is not re-checked, so older rows stay editable. Rate limit: 30/minute.

---

### `POST /api/accounts/{id}/transfer`

Records a cash transfer from this account to another of your built-in accounts. Creates two linked rows via `accounts.accounts_engine.create_transfer()` — a negative (`Transfer`) leg on this account and a positive leg on `to_account_id` — so both accounts' cash balances reflect it correctly. `fee` (if any) is charged on the source leg only. Rate limit: 30/minute.

**Request body:**
```json
{ "to_account_id": 7, "amount": 250.0, "txn_date": "2026-01-15", "fee": 0, "notes": "optional" }
```

Returns `{"status": "success", "message": "Transfer recorded.", "out_txn_id": ..., "in_txn_id": ...}`. Returns 404 if either account does not exist; 422 if `amount` is not positive, `txn_date` is not a real `YYYY-MM-DD` date, or the source and destination accounts are the same.

---

### `DELETE /api/accounts/{id}/transactions/{txn_id}`

Deletes a transaction. If it is one leg of a `Transfer`, the linked sibling leg on the other account is deleted too (`accounts.accounts_engine.delete_transaction_with_pair()`) so a transfer is never left half-deleted. Returns 404 if the transaction does not exist or belongs to a different account. Rate limit: 30/minute.

---

### `GET /api/fx-rate?currency=&date=`

Returns the historical exchange rate from `currency` to `BASE_CURRENCY` on `date` (`accounts.accounts_engine.fx_rate_on_date`) — the latest cached daily close on or before `date`, at most 3 days old (older dates than the 2-year cache fall back to a 5-year fetch); `null`/error when none exists, never a live or 1.0 stand-in — used by the Add/Edit Transaction modal to auto-fill the Exchange Rate field whenever the transaction's currency or date changes (e.g. correcting `GBp` to `GBP` updates the suggested rate from `0.01` to `1.0` automatically). Rate limit: 30/minute.

**Response:**
```json
{ "status": "success", "rate": 0.79 }
```

When no rate is available for that date the response is `{ "status": "error", "message": ... }` and the modal leaves the Exchange Rate field for manual entry.

---

### `GET /api/ticker-lookup?q=`

Looks up a ticker on Yahoo Finance for the transaction-entry "ticker/name lookup" UI. Rate limit: 20/minute.

**Response (found):**
```json
{
  "status": "success", "found": true, "ticker": "AAPL",
  "company_name": "Apple Inc.", "currency": "USD", "quote_type": "EQUITY"
}
```

**Response (not found):**
```json
{ "status": "success", "found": false, "ticker": "ZZZNOTREAL" }
```

---

### `POST /api/accounts/value-snapshot/trigger`

Manually queues the Account Value Snapshot job (`accounts.accounts_engine.snapshot_all_accounts`) as a background task — writes today's cash/equity/total value row for every built-in account without waiting for the nightly schedule. Used by the "Run Now" button on the Background Automation Schedulers settings panel. It also runs a value history rebuild that is due; only the scheduled nightly run counts failed nights and sends the notification about them. When the held prices are old (`assets/risk_orchestrator.md`, section 9), the job's success notification carries that sentence and has level `warning`.

Returns `{"status": "queued", "message": "..."}` immediately.

---

### `POST /api/accounts/{id}/import-csv`

Imports a GIA/broker-style activity export CSV (multipart file upload, field name `file`) into the given built-in account (`accounts.account_csv_import_engine.import_csv_activities`). The required column layout, the four recognised `Type` values (`TOP_UP`, `INTEREST_FROM_CASH`, `ORDER`, `DIVIDEND` — `INTERNAL_TRANSFER` is ignored), and how the GBP exchange rate and fees are derived per row are documented in `assets/csv_import_format.md`. Columns are matched by exact header name, independent of order; a missing required column fails the whole import up front with a 422 naming it. Unlike Ghostfolio import, a row whose ticker can't be resolved (checked against the app's own `asset_profiles` cache, then a live Yahoo Finance lookup) is skipped outright rather than imported and flagged. Every skipped row — unresolved ticker, no ticker in the file, unparseable date, a currency that is not a three-letter code, unrecognized `Type`, already-imported duplicate, or a DB write failure — is reported back individually under `skipped_rows` with its date, ticker, and a human-readable reason, so the operator can find the exact row in their file rather than just a per-ticker count. If any rows were skipped, the full list is also dispatched via `notifications.notification_engine.notify("accounts_csv_import", ...)` (source registered in `NOTIFICATION_SOURCES`, grouped under "Other" in the Settings Notification Settings panel since it has no parent scheduled job) so it's visible in the in-app Notifications panel after the modal is closed. Re-importing the same file is idempotent — each row is fingerprinted (date, type, ticker, amount, quantity, plus an occurrence counter for exact-duplicate rows) and stored in the transaction's `ghostfolio_ref` column prefixed `csv:`, the same dedup slot Ghostfolio import uses, so the two can never collide. On success, schedules the same background tasks as Ghostfolio import: a profile fetch for any newly-resolved ticker not yet in `asset_profiles`, and `accounts.accounts_engine.resnapshot_account`. Rate limit: 10/minute.

**Request:** `multipart/form-data` with a `file` field (the CSV).

Returns 404 if the account does not exist; 409 once the account has transactions (this is the Initial Setup path; later files go through `/import-csv/preview` and `/import-csv/apply`); 413 if the file is larger than 2 MB; 422 if the CSV is missing a required column, is not valid UTF-8, has more than 5,000 data rows or has more than 200 different tickers. A row with a non-finite number (`inf`, `nan`) is skipped and reported with the reason "a number in the row is not finite"; nothing is stored for it.

**Response:**
```json
{
  "status": "success",
  "message": "Imported 240 rows (3 skipped, 7 ignored). See the Notifications panel for the per-row detail (date, ticker, reason).",
  "imported": 240,
  "skipped": 3,
  "ignored": 7,
  "skipped_rows": [
    { "date": "2021-04-19", "ticker": "ZZZNOPE", "reason": "ticker not found (possibly delisted or mistyped)" }
  ],
  "adjusted_rows": [
    { "date": "2020-03-02", "ticker": "NVDA", "reason": "restated in post-split units (10-for-1)" }
  ],
  "warnings": [
    { "date": "2019-05-07", "ticker": "XYZ", "reason": "split history unavailable from Yahoo; units not checked for splits" }
  ]
}
```

`adjusted_rows` lists Buy/Sell rows restated to post-split units and Sells set to the held quantity (rounding dust); `warnings` lists rows kept as in the file whose units could not be checked and Sells exceeding the held quantity. The `message` adds "N row(s) adjusted (split units or rounding dust)." and "N warning(s) to review." when non-empty. Rules are in `assets/csv_import_format.md`.

---

### `POST /api/accounts/{id}/import-csv/preview`

Reads a Freetrade activity export and compares it with the account's ledger without writing any transaction (`accounts.account_csv_reconcile_engine`). Rules are in `assets/csv_import_format.md`. Rate limit: 10/minute.

**Request:** `multipart/form-data` with `file` (the CSV, 2 MB cap, 413 above) and `mode` (`new` offers only rows with no ledger counterpart; `reconcile` also lists matches and near matches). Returns 404 for an unknown account, 422 for an unknown `mode` or a CSV that fails the same header, size and row checks as the Initial Setup import.

**Response:** `{ status, mode, entries[], ledger_only[], counts{new, matched, near, linked, error}, ignored, looks_unrelated, adjusted_rows[], warnings[] }`. Each entry carries a row reference, the parsed values, its category (new, exact match, needs a decision, already linked, cannot be imported) its `line` number in the file and, for a match or near match, the ledger transaction it relates to; a row that cannot be imported also carries `file_cells` (the non-empty timestamp, total, quantity, ISIN and Order ID cells). `ledger_only` lists ledger rows inside the file's date range that no file row matched, Cash Reconciliation adjustments included (`adjustment: true`); each carries a `ref` of the form `ledger:<transaction id>`. `looks_unrelated` is true when the account already has transactions and at least 90% of the file's rows (at least 5) have no exact counterpart.

---

### `POST /api/accounts/{id}/import-csv/apply`

Applies the rows chosen in the preview. Rate limit: 10/minute.

**Request:** `multipart/form-data` with `file`, `mode`, `decisions` and optional `confirm_unrelated` (default false). `decisions` is a JSON object mapping a row reference to an action (import, mark reconciled, replace with the file's values, skip), or a `ledger:<id>` reference to `delete`, which removes that ledger row in `reconcile` mode while it is still unmatched (a T-Bill with its maturity payout, a Transfer with its other leg). A file the preview flags as `looks_unrelated` returns 422 unless `confirm_unrelated` is true. `decisions` holds at most `CSV_IMPORT_MAX_ROWS` entries; an unknown `mode` or invalid `decisions` returns 422. Replacing a T-Bill row books the file's bill and then deletes the stored one (its buy and any maturity payout).

**Response:**
```json
{
  "status": "success",
  "message": "Imported 4, reconciled 12, replaced 1, deleted 0 transaction(s).",
  "imported": 4,
  "reconciled": 12,
  "replaced": 1,
  "deleted": 0,
  "failed": [],
  "new_tickers": ["SDLF.L"],
  "tbills_imported": 1,
  "adjusted_rows": [],
  "warnings": []
}
```

---

### `GET /api/accounts/{id}/export`

Exports the account's entire transaction ledger as a downloadable CSV (`accounts.accounts_engine.export_transactions_csv`) whose column layout deliberately mirrors the GIA-style file `POST /api/accounts/{id}/import-csv` accepts (see `assets/csv_import_format.md`), so the export doubles as a practical backup of the ledger — easy to eyeball against a brokerage statement and close to ready for re-import. Returns 404 if the account does not exist. Rate limit: 20/minute.

**Columns:** `Title` (company name, falling back to `Notes` for Cash/Interest rows), `Type` (`Buy`/`Sell` → `ORDER`, `Cash` → `TOP_UP`, `Interest` → `INTEREST_FROM_CASH`, `Dividend` → `DIVIDEND`; `Fee`/`Transfer` have no GIA equivalent and are written as `FEE`/`TRANSFER`, which the importer skips on re-import exactly like `INTERNAL_TRANSFER`), `Timestamp` (`DD/MM/YYYY`, the exact format the importer parses), `Account Currency`, `Total Amount in Account Currency` (`qty × price × fx_rate`), `Buy / Sell` (`BUY`/`SELL`, blank otherwise), `Ticker`, `ISIN`, `Price per Share in Account Currency` (`price × fx_rate`), `Fee` (native currency — also stands in for the import format's separate `Stamp Duty` and `Dividend Withheld Tax Amount` columns, since the ledger doesn't track those separately), `Quantity`, `Instrument Currency`, `Price per Share` (native currency), `Dividend Net Amount` (`Dividend` rows only: `quantity × price − fee`), `FX Rate`, `Position` (`closed` once a ticker has been fully exited — no shares left — blank otherwise, including while still partially held), `Total Amount in Instrument Currency` (`quantity × price`, no FX), `Realized P&L (Account Currency)` (`Sell` rows only, average-cost gain/loss for that sale), `Notes`, `Account Name`, `Transaction ID`.

Re-importing an export as-is will fail the importer's required-column check, since `Stamp Duty`, `FX Fee Amount`, and the four `Dividend *` columns aren't present — the header needs editing first (e.g. renaming `Fee` back to whichever column a row needs). `Fee`/`Transfer`-type rows aren't recognised by the importer at all and would need re-entering via the UI.

Text cells (`Title`, `Account Currency`, `Ticker`, `ISIN`, `Instrument Currency`, `Notes`, `Account Name`) that start with `=`, `+`, `-`, `@`, a tab or a carriage return are written with a leading `'` (`utils.csv_safe_cell`), so Excel and LibreOffice show them as text instead of running them as a formula. Numeric cells are not touched. The importer does not strip that apostrophe.

**Response:** `text/csv` with a `Content-Disposition: attachment` header (browser downloads it directly). The file name is `<account name>_transactions.csv`, built by `utils.attachment_content_disposition()`: whitespace, `\ / : * ? " < > | ;` and control or format characters (CR/LF, bidi overrides) in the account name become `_` or are dropped, leading dots are removed, and the name part is cut to 64 characters, so a name cannot add or alter header parameters. A name that is not plain ASCII is sent twice: an ASCII `filename="…"` fallback and an RFC 5987 `filename*=UTF-8''…` with the original characters percent-encoded. A name with nothing usable left is exported as `download_transactions.csv`.

---

### Account Price Scraper (House / Pension)

A generic URL + CSS-selector price feed, replicating what Ghostfolio's "manual asset" scraper does — fetches a configured URL, extracts a number via a CSS selector (e.g. `#gf-price`), and records it in `account_price_history`. Typically pointed at a small static HTML file the operator's own external cron job writes (e.g. `<div id="gf-price">123.45</div>`); not limited to that — any URL/selector works. Configured per-account from the Accounts page (tile gear icon / detail page), not the Settings page. Every endpoint below returns 400 if the account is not `House`/`Pension` (the `/pension/` endpoints further require `Pension` specifically).

**Outbound fetch rules.** The scraper is an authenticated outbound fetch, so every request (`scraper/test`, `scraper/run-now` and the scheduled job) is bound by these rules in `accounts.account_scraper_engine`:
- The URL must be `https://`. A saved `http://` URL is refused when it next runs.
- The host name is resolved first. A target that resolves to a loopback, private, link-local, CGNAT or multicast address is refused unless its host name or IP is in the `SCRAPER_ALLOWED_HOSTS` Settings key (match is on the requested host, not the resolved address). A name with even one non-public answer is refused.
- The connection is pinned to the vetted IP (certificate and SNI are still checked against the host name), so a DNS change between the check and the connect cannot redirect it. If an address is unreachable, the next vetted one is tried.
- Redirects are not followed (a 3xx is an error), and the body is cut off at 2 MB. The fetch itself lives in `helpers/outbound_fetch_helpers.py`, shared with the News Feed article fetch.
- Custom headers are limited to `Cookie`, `Authorization`, `User-Agent` and `Accept*`; any other name, `Host` included, is refused (400 on save, 422 on test, a warning notification on a scheduled run).
- Error messages never carry page text or exception detail; that goes to the server log only.

### `PUT /api/accounts/{id}/scraper-config`

Saves the scraper configuration and (re)registers the account's dynamic scheduled job (`scheduling.scheduler_jobs.register_account_scraper_job`/`unregister_account_scraper_job`, job id `account_scraper_{id}_job`) accordingly — unregistered first unconditionally, then re-registered only if `scraper_enabled` is true. Rate limit: 30/minute.

**Request body:**
```json
{ "scraper_url": "https://homeassistant.local:8123/house_valuation.html", "scraper_selector": "#gf-price", "scraper_headers": {}, "scrape_time": "02:00", "scrape_interval_hours": null, "scraper_enabled": true }
```

`scrape_time` (`HH:MM`, default `"02:00"`) is in `USER_TIMEZONE`. `scrape_interval_hours` is `1`, `2`, `3`, `4`, `6`, `8` or `12` to repeat the run every that many hours, spaced around the clock from `scrape_time`; omitting it or sending `null` sets once a day, and any other value is a 422. One price is kept per day, so a later run replaces that day's earlier price; a scheduled run that leaves the latest price point unchanged sends no notification and rebuilds nothing.

`scraper_headers` is optional and write-only: omit it (or send `null`) to keep the stored headers, send an object to replace them, and send `{}` to clear them. The stored value is never returned (`GET /api/accounts` carries `scraper_headers_set` only).

Returns `{"status": "success", "message": "Scraper configuration saved."}`. Returns 404 if the account does not exist; 400 if it is not `House`/`Pension`, if `scraper_url` is not an `https://` URL, or if `scraper_headers` has a name outside the allowed set. Whether the host is permitted is checked when the scraper runs, not on save.

---

### `POST /api/accounts/{id}/scraper/test`

Fetches and extracts using the supplied (not-yet-saved) `url`/`selector`/`headers` — does **not** persist anything. When `headers` is omitted or `null`, the account's saved headers are used, because the stored value is never sent to the browser. Used by the config modal's "Test" button to validate a selector before saving. Rate limit: 20/minute.

**Request body:**
```json
{ "url": "https://homeassistant.local:8123/house_valuation.html", "selector": "#gf-price", "headers": {} }
```

Returns `{"status": "success", "price": 487000.0}`, or 422 with `{"status": "error", "message": "..."}` if the target is refused (not https, address not allowed, disallowed header, redirect, over 2 MB), the fetch fails, or the selector matches nothing/non-numeric text.

---

### `POST /api/accounts/{id}/scraper/run-now`

Runs the account's **saved** scraper config immediately (`accounts.account_scraper_engine.run_scrape_for_account`) — fetches, extracts, and writes a real `account_price_history` row dated today (`source="scrape"`), then schedules a background `accounts.accounts_engine.resnapshot_account` so the value chart reflects it without waiting for the next nightly run. Used by the "Scrape Now" button — doubles as a config test and an ad-hoc backfill trigger. Rate limit: 20/minute.

Returns `{"status": "success", "price": 487000.0}`, or 422 if the saved config is missing, the fetch fails or the price cannot be saved.

---

### `POST /api/accounts/{id}/price-history/import-csv`

Bulk-imports historical prices from pasted CSV text (semicolon-delimited, header `date;marketPrice` — the same format Ghostfolio's manual-asset historical import uses), via `accounts.account_scraper_engine.import_price_csv`. Each row is upserted into `account_price_history` with `source="csv_import"`. Malformed rows (bad date, non-numeric price, too few columns) are silently skipped and counted. Schedules a background `accounts.accounts_engine.resnapshot_account` on completion. Rate limit: 10/minute.

**Request body:**
```json
{ "csv_text": "date;marketPrice\n2026-06-27;123.45\n2026-06-28;124.10\n" }
```

**Response:**
```json
{ "status": "success", "message": "Imported 2 price row(s) (0 skipped).", "imported": 2, "skipped": 0 }
```

Returns `422` if `csv_text` is longer than 500,000 characters or has more than 10,000 data rows. A row whose price is `inf`/`nan` is skipped and counted.

---

### `GET /api/accounts/{id}/price-history/at-date?date=`

Looks up the resolved unit price for `date` from `account_price_history` (`db.database.get_price_as_of` — most recent row on or before `date`), with no side effects. Used by the Pay In modal for its latest-price value preview, and by the Pay In and Admin Fee modals to auto-fill the Unit Price field whenever the date changes, so the operator sees a real number to accept or override rather than a blank "optional override" field. House/Pension-only; 400 otherwise. Rate limit: 60/minute.

**Response:** `{ "status": "success", "price": 1.6, "price_date": "2026-06-26" }`. `price_date` is the date of the row used; both fields are `null` if no price history exists on/before `date`.

---

### `GET /api/accounts/{id}/pension/units-as-of?date=`

Returns the Pension account's synthetic-ticker units held as of `date` (`accounts.accounts_engine.pension_units_as_of` — the same ledger lookup `POST .../pension/fee` itself uses internally for `units_before`), with no side effects. Used by the Admin Fee modal to show "Units currently held" and compute the live units-removed/cost preview before saving, and by the Pay In modal (with today's date) for its new-total preview. Pension-only; 400 otherwise. Rate limit: 60/minute.

**Response:** `{ "status": "success", "units": 1000.0 }`.

---

### `GET /api/accounts/{id}/pension/contribution-date?amount=&total_units=`

Finds the date whose stored unit price turns `amount` into the units behind the provider's total (`accounts.accounts_engine.find_pension_contribution_date`), with no side effects. Used by the Pay In modal's "Find Date" button. Pension-only; 400 otherwise, 404 for an unknown account. Rate limit: 60/minute.

* Both parameters must be finite and above zero. `total_units` is the provider's current figure, so it is compared with all units held today plus `amount / price`.
* The prices tried are those dated after the latest recorded `Buy` (the opening balance included) up to today. Consecutive price rows with the same price form one candidate.
* A candidate matches within 0.01 units. Matches are ordered by closeness to `expected_date` when there is one, otherwise by date. With no match, the 3 candidates nearest in units are returned.

**Response:**
```json
{ "status": "success", "matched": true, "candidates": [{ "date": "2026-06-26", "last_date": "2026-06-28", "unit_price": 1.6, "units": 312.5, "total_units": 1312.5, "difference": 0.0 }], "implied_price": 1.6, "expected_date": "2026-06-27", "fee_due_date": null }
```
`date`/`last_date` are the first and last day of the candidate, `total_units` the units held today plus `units`, and `difference` that total minus `total_units` as supplied. `implied_price` is `amount` divided by the units the supplied total adds. `expected_date` is the last recorded Pay In (opening balance excluded) plus the median gap between the last 12 recorded dates, `null` with fewer than two. `fee_due_date` is the same estimate for Admin Fees, returned only once today is within the usual spread of those gaps before it or later, otherwise `null`.

Returns 422 for a parameter that is not finite and above zero, a `total_units` not above the units already recorded, or no stored prices after the latest `Buy`.

---

### `POST /api/accounts/{id}/pension/contribution`

**"Pay In"** — records a Pension contribution. Resolves the unit price for `txn_date` from `account_price_history` (or uses `unit_price` if supplied as an override), computes `units = amount / price`, and creates a `Buy` transaction against the account's synthetic ticker (`PENSION-{id}`, internal-only — never shown in the UI) with `update_cash=False` (the contribution never passes through the account's cash balance — it's invested the same day). Pension-only; 400 otherwise. Rate limit: 30/minute.

**Request body:**
```json
{ "txn_date": "2026-06-27", "amount": 500.0, "unit_price": null, "reminder_pending_id": null }
```
`reminder_pending_id` (optional) names a pending `pay_in` Pension Reminder of this account; it is checked before anything is recorded (422 if unknown, of the other type or already resolved) and marked `done` with the new transaction once the Pay In is saved.

**Response:** `{ "status": "success", "txn_id": 42, "units": 312.5, "unit_price": 1.6 }`. Returns 422 if `txn_date` is not a real `YYYY-MM-DD` date, or if no price can be resolved for that date and no override was supplied.

---

### `POST /api/accounts/{id}/pension/fee`

**"Admin Fee"** — automates the arithmetic of a unit-based fee deduction. Accepts **exactly one** of two alternative inputs, since pension providers disclose this differently: `units_after` (the units balance read off the portal *after* the fee — units held *before* come from the existing ledger as of `txn_date`, and `units_removed = units_before - units_after`), or `units_removed` directly (if the provider states the deducted unit count itself). Either way, the monetary cost (`units_removed × that date's price`) is computed automatically and recorded as a `Sell` against the synthetic ticker (`update_cash=False`). The trigger is manual — this only automates the calculation. Pension-only; 400 otherwise. Rate limit: 30/minute.

**Request body (units remaining after fee):**
```json
{ "txn_date": "2026-07-01", "units_after": 995.0, "unit_price": null }
```

Both bodies accept an optional `reminder_pending_id` with the same meaning as on `pension/contribution`, here for a pending `admin_fee` reminder.

**Request body (units deducted, stated directly):**
```json
{ "txn_date": "2026-07-01", "units_removed": 5.0, "unit_price": null }
```

**Response:** `{ "status": "success", "txn_id": 43, "units_removed": 5.0, "unit_price": 1.1, "fee_cost": 5.5 }`. Returns 422 if `txn_date` is not a real `YYYY-MM-DD` date, if neither or both of `units_after`/`units_removed` are supplied, if the resulting `units_removed` is not positive or exceeds the units currently held, or if no price can be resolved and no override was supplied.

---

### Pension Reminders

Monthly Pay In / Admin Fee prompts on a `Pension` account; see the Pension Reminders glossary entry. All five endpoints answer 404 for an unknown account and 400 for one that is not `Pension`. Nothing here is in `API_KEY_ROUTES`.

### `GET /api/accounts/{id}/reminders`

Returns `{"status": "success", "reminders": [{"id": 3, "account_id": 7, "reminder_type": "pay_in", "cadence": "monthly", "day_of_month": 1, "enabled": 0, "created_at": "2026-06-27 09:00:00"}]}`. Rate limit: 60/minute.

### `POST /api/accounts/{id}/reminders`

Creates a reminder and, when `enabled`, registers its dynamic job `account_reminder_{reminder_id}_job` (08:00 in `USER_TIMEZONE`). `enabled` defaults to `false`.

```json
{ "reminder_type": "pay_in", "cadence": "monthly", "day_of_month": 1, "enabled": false }
```

Returns `{"status": "success", "message": "Reminder saved.", "id": 3}`. 422 if `reminder_type` is not `pay_in`/`admin_fee`, `cadence` is not `monthly` or `day_of_month` is outside 1-31. Rate limit: 30/minute.

### `PUT /api/accounts/{id}/reminders/{reminder_id}`

Replaces the reminder's fields (same body as `POST`) and re-registers or removes its job according to `enabled`. 404 if the reminder does not belong to the account. Rate limit: 30/minute.

### `DELETE /api/accounts/{id}/reminders/{reminder_id}`

Removes the reminder and its job. Tasks it already staged stay pending. Rate limit: 30/minute.

### `POST /api/accounts/{id}/reminders/pending/{pending_id}/dismiss`

Marks a pending task `dismissed` with no transaction. Returns `{"status": "success", "message": "Reminder dismissed."}`; 400 if the task is not this account's or has already been resolved. Rate limit: 30/minute.

---

### `GET /api/accounts/{id}/benchmark-config`

Returns the Pension account's benchmark overlay configuration for the "Pension Benchmarks" edit modal. Pension-only; 400 otherwise. Rate limit: 60/minute.

**Response:**
```json
{ "status": "success", "cpi_target_pct": 4.0, "tickers": [
    { "id": 1, "account_id": 12, "ticker": "URTH", "display_name": "MSCI World Index", "sort_order": 0, "created_at": "..." },
    { "id": 2, "account_id": 12, "ticker": "VWRL.L", "display_name": "FTSE All-World Index", "sort_order": 1, "created_at": "..." }
] }
```

---

### `PUT /api/accounts/{id}/benchmark-config`

Saves the CPI target and wholesale-replaces the account's ticker benchmark list (`db.account_store.replace_benchmark_tickers` — delete + reinsert, so the request body is always the full list, not a diff). Tickers are normalized (`utils.normalize_ticker` — uppercased/stripped); rows missing a non-empty `ticker` or `display_name` are dropped silently. Both values feed `accounts.accounts_engine.pension_benchmark_overlay()`, which the Pension detail page (`/accounts/{id}/pension`) calls to overlay rebased comparison lines on the Pension Value Over Time chart. Pension-only; 400 otherwise. Rate limit: 30/minute.

**Request body:**
```json
{ "cpi_target_pct": 4.0, "tickers": [
    { "ticker": "URTH", "display_name": "MSCI World Index" },
    { "ticker": "VWRL.L", "display_name": "FTSE All-World Index" }
] }
```

Returns `{"status": "success", "message": "Benchmark configuration saved."}`.

---

### UK Treasury Bills (Trading)

Tracks zero-coupon UK Treasury bills (`accounts/treasury_bill_engine.py`) as holdings inside a Trading account, via a dedicated action rather than the generic transaction form. All four endpoints below 400 if the account is not `Trading`.

### `POST /api/accounts/{id}/treasury-bills`

**"Buy T-Bill"** — records a purchase. `face_value` is a client-computed estimate, not looked up server-side: since Freetrade never states face value directly (only the amount debited and an indicative, pre-tender yield), the modal derives it as `purchase_price + purchase_price × indicative_ytm × days/365` and lets the operator hand-correct it before saving. Whatever `face_value` is submitted is treated as exact — it's what the maturity sweep later credits to cash unchanged, never re-derived from `indicative_ytm` at maturity time. Validates the account is `Trading`, `0 < purchase_price < face_value`, and `maturity_date > purchase_date`, then posts a `Buy` transaction (`update_cash=True` — real cash is spent) against a unique internal ticker (`TBILL-{txn_id}`), so concurrently-held bills never blend cost basis in the average-cost ledger. Rate limit: 30/minute.

**Request body:**
```json
{ "purchase_date": "2026-07-09", "face_value": 501.43, "purchase_price": 500.0, "maturity_date": "2026-08-06", "auto_reinvest": true, "notes": null, "indicative_ytm": 3.72 }
```

`indicative_ytm` is optional (stored purely for later reference/display — the yield shown in the app at purchase time, which the operator's own message confirms is only an estimate: "we will know the yield only after tender").

If the price paid equals, to the penny, the face value of an open bill in the same account that matures within 7 days after `purchase_date`, that bill is closed as rolled over on `purchase_date` (`accounts.treasury_bill_engine.close_rolled_over_bills`).

**Response:** `{ "status": "success", "bill_id": 5, "txn_id": 210, "ticker": "TBILL-210" }`. Returns 422 on a validation failure (`purchase_date`/`maturity_date` not real `YYYY-MM-DD` dates, bad price/date ordering) or 400 if the account is not `Trading`.

---

### `GET /api/accounts/{id}/treasury-bills`

Lists every Treasury Bill (open and matured) for the account (`accounts.treasury_bill_engine.list_treasury_bills`), each row annotated with a computed `current_value` — an open bill's straight-line accreted value as of today, between the purchase price and face value, or the face value of a matured bill. Rate limit: 60/minute.

**Response:** `{ "status": "success", "treasury_bills": [{ "id": 5, "ticker": "TBILL-210", "face_value": 501.43, "purchase_price": 500.0, "indicative_ytm": 3.72, "ytm_confirmed": 0, "purchase_date": "2026-07-09", "maturity_date": "2026-08-06", "auto_reinvest": 1, "status": "Open", "maturity_txn_id": null, "rolled_into_bill_id": null, "current_value": 500.34 }] }`. `rolled_into_bill_id` is the `id` of the bill this one's payout paid for, or `null`.

---

### `PUT /api/accounts/{id}/treasury-bills/{bill_id}`

Toggles the `auto_reinvest` flag. Rate limit: 30/minute.

**Request body:** `{ "auto_reinvest": true }`

**Response:** `{ "status": "success", "message": "Treasury Bill updated." }`. Returns 404 if the bill doesn't belong to this account.

---

### `POST /api/accounts/{id}/treasury-bills/{bill_id}/confirm-ytm`

Doubles as the "Confirm the final YTM" banner action and the general **Edit** action on a Treasury Bill's valuation (`accounts.treasury_bill_engine.confirm_ytm`) — usable at any time, whether the bill is still `Open` or has already `Matured`. Given `confirmed_ytm`, recomputes `face_value` with the same formula the Buy T-Bill modal used initially (`purchase_price + purchase_price × confirmed_ytm × days/365`); given `face_value` directly (e.g. the operator knows the exact redemption figure without needing a rate), that value wins outright over recomputing from `confirmed_ytm`; given neither, leaves both untouched ("Keep Estimate", banner-only). Setting `ytm_confirmed=true` also clears the banner, so the Edit modal doubles as its resolution path. **If the bill has already matured** and the edit does not end a rollover, the posted maturity Sell transaction's amount is corrected to match the new `face_value` too, so the account's cash balance stays consistent with the corrected figure — not just the `treasury_bills` row. On an open bill, a saved face value that equals, to the penny, the price of a newer bill ordered within 7 days before this one matures closes it as rolled over (see the buy endpoint), and one that differs from the price of the bill it was rolled into reopens it: it is matched again, otherwise paid out on its own maturity date. Rate limit: 30/minute.

**Request body (enter the real rate, recompute face value):** `{ "confirmed_ytm": 3.72 }`

**Request body (enter the exact redemption figure directly):** `{ "face_value": 501.83 }`

**Request body (keep the original estimate, clear the banner only):** `{ "confirmed_ytm": null }`

**Response:** `{ "status": "success", "face_value": 501.83, "indicative_ytm": 3.72 }`. Returns 404 if the bill doesn't belong to this account, 422 if the resulting face value would not exceed the amount paid.

---

### `DELETE /api/accounts/{id}/treasury-bills/{bill_id}`

Corrects a mis-entered bill: deletes the Buy transaction (and the maturity Sell transaction too, if the bill has already matured), then the `treasury_bills` row itself. A bill that was rolled into the deleted one reopens; if its maturity date has passed, it is paid out on that date. This is the only way to remove a bill — the generic transaction `PUT`/`DELETE` endpoints reject any row whose ticker starts with `TBILL-`, pointing the operator back here. Rate limit: 20/minute.

**Response:** `{ "status": "success", "message": "Treasury Bill deleted." }`. Returns 404 if the bill doesn't belong to this account.

---

### `POST /api/accounts/treasury-bills/maturity-sweep/trigger`

Manually queues the UK Treasury Bill Maturity Sweep job (`accounts.treasury_bill_engine.sweep_matured_bills`) as a background task — closes any rolled-over bill and any bill whose maturity date has arrived without waiting for the daily 07:00 schedule. Mirrors `POST /api/accounts/value-snapshot/trigger`.

Returns `{"status": "queued", "message": "..."}` immediately.

---

### Auto Top-up (Trading)

Records a recurring direct-debit schedule on a Trading account and, on the scheduled date, creates a *pending* confirmation rather than posting cash automatically — see the Auto Top-up glossary entry for the full rationale. All three endpoints below 400 if the account is not `Trading`.

### `PUT /api/accounts/{id}/autotopup-config`

Saves the Auto Top-up configuration and (re)registers the account's dynamic scheduled job (`scheduling.scheduler_jobs.register_account_topup_job`/`unregister_account_topup_job`, job id `account_autotopup_{id}_job`, fires at 08:00 in `USER_TIMEZONE`) accordingly — unregistered first unconditionally, then re-registered only if `enabled` is true. When `enabled` is true, `amount` must be greater than 0, `frequency` must be `"monthly"`/`"weekly"`, and the matching day field must be in range (`day_of_month` 1-31, `day_of_week` 1-5 = Mon-Fri). Rate limit: 30/minute.

**Request body:**
```json
{ "enabled": true, "amount": 250.0, "frequency": "monthly", "day_of_month": 26, "day_of_week": null, "notes": "Monthly ISA direct debit" }
```

Returns `{"status": "success", "message": "Auto Top-up configuration saved."}`. Returns 404 if the account does not exist; 400 if it is not `Trading` or the body fails validation.

---

### `POST /api/accounts/{id}/autotopup/confirm`

Posts the deferred top-up as a real `Cash` transaction (`update_cash=True`) for the given (possibly edited) `amount`/`txn_date`, and marks the pending row `confirmed` with the new transaction's id. Used by the "Confirm Payment" button on the account detail page's pending-action banner. Rate limit: 30/minute.

**Request body:**
```json
{ "pending_id": 7, "amount": 252.0, "txn_date": "2026-06-27" }
```

**Response:** `{ "status": "success", "message": "Top-up confirmed.", "txn_id": 101 }`. Returns 400 if the pending row doesn't exist or has already been resolved, and 422 if `txn_date` is not a real `YYYY-MM-DD` date.

---

### `POST /api/accounts/{id}/autotopup/dismiss`

Marks a pending top-up `dismissed` with no transaction created — used when a direct debit failed or was skipped that period.

**Request body:**
```json
{ "pending_id": 7 }
```

**Response:** `{ "status": "success", "message": "Top-up dismissed." }`. Returns 400 if the pending row doesn't exist or has already been resolved.

---

### `GET /api/accounts/portfolio-totals`

Aggregates live figures across every non-deleted Trading account — the Home Assistant integration's portfolio-summary sensor data source. Thin wrapper around `accounts.portfolio_metrics_engine.portfolio_totals()`. With zero Trading accounts, returns the same shape with all monetary fields at `0.0` and all percentage/return fields `null` rather than erroring.

Before reading, this endpoint also checks whether any held ticker's `market_pulse_cache` price is older than `UI_PREFERENCES.REFRESH_RATE` (while a relevant market is open) and, if so, kicks off a background `markets.market_pulse_write.fetch_and_save_pulse()` for whichever tickers are due — the same `needs_refresh` pattern `GET /api/market-pulse` already uses for the live-ticking widget, covering every held ticker rather than only ones rendered on screen. This means polling this endpoint (e.g. from Home Assistant) at a given interval makes that interval the real data-refresh cadence, not just a read cadence — see `accounts.accounts_engine.tickers_needing_refresh()`. A ticker with no cached row at all is refreshed even while both markets are closed (a fresh install, a newly-bought ticker, or a maintenance-prune gap can self-heal without waiting for a market to reopen); only a ticker that already has *some* cached data skips the refresh while markets are shut, since its price can't have moved either way. The exception is a mutual fund whose stored daily history file was written after its cached quote: it is due at any hour, because a NAV published in the evening reaches the stored history after the last quote refresh of the day. Any other already-cached ticker is also gated on `markets.market_session_helpers.is_quote_settled(exchange)` — Yahoo's free LSE feed runs ~15-20 minutes behind the real market, so a ticker whose exchange has *just* opened is deliberately left on its last cached price rather than refreshed immediately, avoiding a not-yet-representative delayed quote from producing a visibly wrong, self-correcting blip in the account gain figures HA reads right at market open.

FX conversion on this endpoint, `holdings-list` and `other-accounts-list` uses the persisted FX quote while it is within `PERFORMANCE.HA_FX_MAX_AGE_SECONDS` (default 3600 s) and refreshes it in the background, so a poll never waits on Yahoo for a rate that already exists; only when no quote is within that bound does the request await a live fetch. `POST /api/accounts/refresh-now` awaits a forced refresh of every held currency.

**Response cache (stale-while-revalidate).** The answer is computed by `accounts.portfolio_metrics_engine.cached_portfolio_totals()`. Computing it takes about 1.1 s on prod when idle and 10-15 s while a batch job holds the GIL (the 01:30 Account Value Snapshot), so a poll must not wait on it. The cache key has two parts. Changes to the first part recompute **inline**, because the operator expects them to show at once: the in-process ledger revision (`db.account_store.ledger_revision()`, raised by every write to accounts, transactions and Treasury Bills) and the UTC date (Treasury Bill accretion). Changes to the second part serve the **previous answer immediately** and queue one background recompute (`helpers.cache_refresh_helpers.request_cache_refresh`, key `portfolio_totals`): the snapshot revision (`db.account_store.snapshot_revision()`, raised by every write to `account_value_history` and `account_value_history_currency`), the newest `last_updated` and row count of the held Trading tickers in `market_pulse_cache` and `stock_signals`, and the newest `fx_updated_at` in `market_pulse_cache`. An answer older than `constants.PORTFOLIO_TOTALS_CACHE_MAX_AGE_SECONDS` (600 s) is also served while it is refreshed, but never once it is older than `constants.PORTFOLIO_TOTALS_STALE_MAX_AGE_SECONDS` (1800 s); then the request recomputes inline. An empty cache (the first poll after a restart) recomputes inline, a result with zero Trading accounts is not cached, a result built while a price or technicals read failed is served but not cached (a good cached answer stays and the background recompute retries after the refresh back-off), and the cache is dropped after a successful `POST /api/accounts/refresh-now`. The background recompute reads the persisted FX quote, as the endpoint does. It is also queued right after the price fetch this endpoint triggers and when the Account Value Snapshot job finishes, so the next poll normally finds a current answer. The price-refresh trigger described above still runs on every request. After a price, FX or snapshot change, Home Assistant can therefore see the previous figures for one poll. `as_of` is the time the returned figures were computed, so it can be older than the request; the Home Assistant integration does not read it from this endpoint.

The Home Assistant integration itself polls this endpoint (and `list-with-metrics`/`holdings-list` below) on every cycle regardless of market hours by default (`CONF_SKIP_REFRESH_WHEN_MARKETS_CLOSED`, off by default in the HA integration's own config) — the market-open/quote-settled gating above makes it safe and cheap to do so, so the integration does not need to protect against it on its own side.

**Response**

```json
{
  "status": "success",
  "account_count": 2,
  "base_currency": "GBP",
  "as_of": 1751364000.0,
  "current_value": 18420.55,
  "total_investment": 15000.0,
  "portfolio_gain": 3100.10,
  "portfolio_gain_pct": 20.67,
  "portfolio_gain_fx": 3420.55,
  "portfolio_gain_fx_pct": 22.8,
  "unrealized_pnl": 3420.55,
  "unrealized_pnl_pct": 22.8,
  "twr_pct": 19.9,
  "twr_fx_pct": 21.4,
  "portfolio_dividends": 214.30
}
```

`portfolio_gain`/`portfolio_gain_pct` re-express the open-holdings unrealized gain at each holding's own purchase-time exchange rate, isolating the equity-only return from FX movement (FX-neutral). `portfolio_gain_fx`/`portfolio_gain_fx_pct` are the actual (FX-inclusive) unrealized gain at today's live exchange rate — matching `unrealized_pnl`. `twr_pct`/`twr_fx_pct` are the equivalent pairing for the chain-linked Time-Weighted Return derived from `account_value_history` (FX-neutral / actual-with-FX).

---

### `POST /api/accounts/refresh-now`

On-demand data refresh for the Home Assistant integration's "Refresh Data" button. Blocks (via a worker thread, so the event loop stays free for other requests) until the refresh actually completes: refreshes live prices for every currently-held ticker (`markets.market_pulse_write.fetch_and_save_pulse`, waiting up to `constants.HA_REFRESH_WAIT_SECONDS`, 15 s, for a price fetch that is already running, because the integration ends the call after 30 s), awaits required native-currency FX refreshes through `helpers.portfolio_service.refresh_fx_rates()` (persisting last-successful quotes), and recomputes the live-performance cache for every Trading account (`accounts.accounts_engine.refresh_performance_cache`). An FX refresh failure still lets the performance-cache refresh complete (using the last persisted usable quote) before the endpoint returns its `500` error shape naming the failed pairs. Runs synchronously rather than as a fire-and-forget background task specifically so the HA button's own immediate coordinator re-poll (`button.py`'s `async_press()`) sees the refreshed data instead of racing ahead of it — a fire-and-forget version would make the button appear to do nothing. Does **not** call the Crash & Moonshot Alerts scan (`IntradayOrchestrator().run()`) directly — that scan silently no-ops outside configured market hours, which would make the button appear broken most of the day. Also fires a **background** (fire-and-forget, not awaited) refresh of the entire Markets page ticker registry (`markets.markets_engine.registry_lookup_tickers()`) so any open `/markets` tab sees fresh data on its next poll — this piece is not awaited since HA doesn't need those tickers back before the response. Completion (or failure) is dispatched via `notifications.notification_engine.notify("ha_refresh_now_status", ...)` (source registered in `NOTIFICATION_SOURCES`, no parent scheduled job — grouped under "Other" in the Settings Notification Settings panel).

**Request body:** none

**Response:** `{ "status": "success", "message": "Refresh complete." }` once the refresh has finished. When the running price fetch does not end within the wait, or the dashboard is shutting down, the answer is still `200` with `status` `success` (the integration treats any other status as a failed call), but `message` says that live prices were not refreshed and the notification is a warning; FX rates and account performance are then refreshed in the background after the answer. On failure a `500` with `{ "status": "error", "message": ... }`; check the Notifications panel either way for a persistent record.

---

### `GET /api/accounts/list-with-metrics`

Per-Trading-account metrics for the Home Assistant integration's Phase 2 per-account sensors. Thin wrapper around `accounts.portfolio_metrics_engine.account_metrics_list()`, which reads every field — including `realized_pnl`/`dividend_income`/`interest_income` — from the single `account_performance_cache` row (lazily refreshed the same way `GET /accounts/{account_id}/live-performance` is, if empty), so the whole response is consistent as of one cache refresh rather than mixing a cached figure with a separately-timed live one. All monetary fields are in `BASE_CURRENCY` (the single top-level `base_currency` key), not the account's own native transaction currency. With zero Trading accounts, returns `"accounts": []`.

Like `portfolio-totals` above, this endpoint also self-triggers a background live-price refresh for any held ticker whose `market_pulse_cache` row is due (see that endpoint's note).

**Response**

```json
{
  "status": "success",
  "base_currency": "GBP",
  "accounts": [
    {
      "account_id": 3,
      "name": "ISA",
      "cash_balance": 512.68,
      "equity_value": 9840.20,
      "unrealized_pnl": 1120.40,
      "realized_pnl": 340.00,
      "dividend_income": 84.30,
      "interest_income": 12.50,
      "gain_1d": 45.10,
      "gain_1w": 120.60,
      "gain_1m": 310.20,
      "gain_3m": 890.15,
      "gain_1y": 2140.00,
      "mwrr_pct": 18.4,
      "priced_at_cost_count": 0
    }
  ]
}
```

`priced_at_cost_count` is the number of the account's holdings that had no usable price, quote currency or FX rate in the cached snapshot and were valued at cost basis (`null` for a snapshot written without the column). The values themselves are not altered by it; the MCP Server's `get_accounts` uses it to null the figures that include the stand-in.

`gain_1d`/`gain_1w`/`gain_1m`/`gain_3m`/`gain_1y` are `period_returns()`'s currency gain/loss over each window, excluding the effect of deposits/withdrawals during the period; a window is `null` when the window starts before the first stored day of an account whose earliest days are missing, or when the nearest earlier stored day is more than 2 days older than the window's start. `mwrr_pct` is `money_weighted_return()` — a since-inception Modified Dietz approximation of IRR, `null` if the account has no contribution history yet.

---

### `GET /api/accounts/holdings-list`

Per-holding metrics across every non-deleted Trading account, for the Home Assistant integration's Phase 3 per-holding sensor (one HA device per (account, ticker) pair — the same ticker held in two accounts produces two separate rows, never merged). Thin wrapper around `accounts.portfolio_metrics_engine.cached_holdings_list()` (the answer cache below) over `holdings_with_metrics_all_accounts()`, which reuses `holdings_with_market_value()` per account and enriches each row with native price (`accounts.accounts_engine.current_price_map()`), technicals from `stock_signals` (RSI, 50d/200d trend, next earnings date), 24h change from `market_pulse_cache`, accumulated dividends (summed from `Dividend`-type transactions for that ticker in that account), and any stored price limit from `holding_price_limits`. With zero Trading accounts, returns `"holdings": []`.

`TBILL-%` rows (synthetic UK Treasury Bill tickers, see the `treasury_bills` table) are the one exception to the `stock_signals`/`market_pulse_cache` sourcing above — neither table ever has a row for a synthetic ticker, so `asset_class`/`market_change_24h`/`market_change_pct_24h` would otherwise always be `null`. Instead `asset_class` is fixed to `"Fixed Income"` and `market_change_24h`/`market_change_pct_24h` are computed analytically via `accounts.treasury_bill_engine.daily_accretion_change()` (today's `accreted_price()` minus yesterday's) — never `null` for a TBILL row.

Like `portfolio-totals` above, this endpoint also self-triggers a background live-price refresh for any held ticker whose `market_pulse_cache` row is due (see that endpoint's note). `market_price`'s own freshness comes from `current_price_map()` preferring `market_pulse_cache` unless it's missing or has fallen more than 6h behind `stock_signals.last_updated` (a quote the exchange made more than 4 hours after `stock_signals.price_time` always wins) — not gated by an absolute-age cutoff on the cache side, since the background jobs that keep `market_pulse_cache` warm run far coarser than any UI poll rate, and a price a few minutes old is still far better than the once-nightly `stock_signals` fallback it would otherwise revert to. See `assets/db_schema_and_architecture.md`'s `market_pulse_cache` entry for why a minimum gap is required rather than a bare "whichever timestamp is newer" comparison.

**Response cache (stale-while-revalidate).** The computation makes about a thousand SQLite calls, each of which waits for the GIL, so a poll during a busy background job takes seconds. `cached_holdings_list()` keeps the last answer in process and follows the `portfolio-totals` rules. A ledger write (`db.account_store.ledger_revision()`), a new UTC date or a Position Target change recomputes inline. A change to a held ticker's `market_pulse_cache` price, change or extended-session columns, its `stock_signals` write time, or the newest FX quote serves the previous answer at once and queues one background recompute (`helpers.cache_refresh_helpers.request_cache_refresh`, key `holdings_list`), also queued after each background price refresh the route starts. An answer older than `PORTFOLIO_TOTALS_CACHE_MAX_AGE_SECONDS` (600 s) counts as changed, and one older than `PORTFOLIO_TOTALS_STALE_MAX_AGE_SECONDS` (1800 s) is never served. The change fingerprint is four aggregate queries; an unreadable fingerprint bypasses the cache. A result built while a price, technicals or change read failed is served but not cached. `POST /api/accounts/refresh-now` drops the cached answer. The Home Assistant answer shape is the same as the uncached computation's; the MCP tools read the uncached function.

**Response**

```json
{
  "status": "success",
  "base_currency": "GBP",
  "holdings": [
    {
      "account_id": 3,
      "account_name": "ISA",
      "ticker": "GOOGL",
      "company_name": "Alphabet Inc.",
      "shares": 2.544544,
      "currency_asset": "USD",
      "currency_base": "GBP",
      "market_price": 354.44,
      "market_price_currency": "USD",
      "market_price_in_base_currency": 265.34,
      "average_buy_price": 282.39,
      "average_buy_price_currency": "GBP",
      "market_value": 675.16,
      "total_investment": 718.56,
      "gain_value": -43.40,
      "gain_value_currency": "GBP",
      "gain_pct": -6.04,
      "profit_and_loss": -43.40,
      "accumulated_dividends": 0.14,
      "accumulated_dividends_currency": "GBP",
      "trend_vs_buy": "down",
      "asset_class": "EQUITY",
      "data_source": "YAHOO",
      "market_change_24h": -6.77,
      "market_change_pct_24h": -1.87,
      "pre_market_change_pct": null,
      "post_market_change_pct": null,
      "extended_quote_time": null,
      "rsi": 46.36,
      "trend_50d": "UP",
      "trend_200d": "UP",
      "next_earnings_date": "2026-09-07",
      "priced_at_cost": false,
      "allocation_pct": 8.51,
      "low_limit": null,
      "low_limit_set": false,
      "low_limit_reached": false,
      "high_limit": null,
      "high_limit_set": false,
      "high_limit_reached": false
    }
  ]
}
```

`gain_value`/`profit_and_loss` are the same figure (`market_value - total_investment`, in `BASE_CURRENCY`) exposed under two keys for parity with the Ghostfolio-based integration's attribute naming. `market_price`/`market_price_currency` are the instrument's native (uncoverted) price; `market_price_in_base_currency` and `average_buy_price` are both in `BASE_CURRENCY`. `market_price`/`gain_value`/`gain_pct`/`market_change_24h`/`market_change_pct_24h` are always derived from Yahoo's regular-session data only (`market_pulse_cache.price`/`change_pts`/`change_pct`) — they never reflect a pre/post-market tick; see `markets/market_pulse_write.py`'s "never mix session data" fallback freeze. `market_change_24h`/`market_change_pct_24h` are `null` when the change was fetched before the ticker's last completed session opened (mutual funds, FX, futures and rates are not judged). `pre_market_change_pct`/`post_market_change_pct` surface `market_pulse_cache.extended_change_pct` — at most one of the two is non-`null` at a time, selected by `extended_session` ('pre'/'post'), and both are `null` outside an active pre/post session or for a ticker with no `market_pulse_cache` row (e.g. TBILL). `extended_quote_time` is the epoch time (seconds) of that extended-hours tick itself (`market_pulse_cache.extended_quote_time`), `null` when neither percentage is set or Yahoo sent no tick time. `rsi`/`trend_50d`/`trend_200d`/`next_earnings_date`/`asset_class` (from `stock_signals.quote_type`) may be `null` for a ticker the nightly quant scan hasn't priced yet — except for TBILL rows, where `asset_class` is always `"Fixed Income"` and `market_change_24h`/`market_change_pct_24h` are always populated (see above). `next_earnings_date` is also `null` unless the stored date is today (UTC) or later (`utils.upcoming_iso_date()`): a stored past date is the last report. `low_limit`/`high_limit` come from `holding_price_limits` (see `POST /api/accounts/holding-price-limit` below); `*_reached` compares the native `market_price` against the stored limit.

---

### `GET /api/accounts/other-accounts-list`

Current value + basic performance for every non-deleted Pension/House account, for the Home Assistant integration's Phase 4 "Other Accounts" sensors (one sensor per account). Thin wrapper around `accounts.portfolio_metrics_engine.other_accounts_list()`. With zero Pension/House accounts, returns `"accounts": []`.

**Response**

```json
{
  "status": "success",
  "base_currency": "GBP",
  "accounts": [
    {
      "account_id": 9,
      "name": "Aviva Pension",
      "account_type": "Pension",
      "currency": "GBP",
      "current_value": 84210.55,
      "performance": {"1m": 1.8, "ytd": 6.4, "1y": 11.2},
      "last_updated": "2026-07-02"
    },
    {
      "account_id": 11,
      "name": "House - Alicia Avenue",
      "account_type": "House",
      "currency": "GBP",
      "current_value": 350000.0,
      "performance": {"1m": null, "ytd": 0.0, "1y": 2.9},
      "last_updated": "2026-06-01"
    }
  ]
}
```

`current_value` is `accounts.accounts_engine.account_summary()`'s `equity_value` — deliberately **not** `total_value()`. `total_value()` also adds `cash_balance()`, which for a House account starts from `initial_cash` (a purchase-price memo, not real cash — House has no cash sub-ledger), which would double-count it against the scraped valuation; `GET /accounts` already sources its own House/Pension tile figure the same way. `performance` is `accounts.accounts_engine.scraped_price_performance()` (1 month / YTD / 1 year %, derived from `account_price_history`, `null` for a window with no price that far back yet). `last_updated` is the most recent `account_price_history.price_date` for that account, `null` if it has never been scraped/imported.

---

### `POST /api/accounts/holding-price-limit`

Sets one holding's low and/or high price alert limit ("Position Targets" — a standalone box on the Stock Detail page, independent of the Your Position box — and the Home Assistant integration's per-holding Low Limit / High Limit number entities — both read/write the same `holding_price_limits` row, so a target set on either surface is reflected on the other). Thin wrapper around `accounts.portfolio_metrics_engine.set_position_target()`, the one Position Target write (the MCP Server's `propose_target_change` executes through it too). `account_id` may be any built-in account, including the singleton Watchlist account (`db.account_store.get_watchlist_account()`) — a watchlisted-but-not-held ticker can carry its own target. Every 5 minutes during market hours, `alerts/intraday_orchestrator.py`'s scan compares each targeted ticker's live price against any stored limit (low fires on `current_price <= low_limit`, high on `current_price >= high_limit`) and fires a `holding_limit_alert` notification (source label "Position Target Reached") when the price crosses the target, using a dedicated presence ledger in `alert_state` (composite key `{account_id}:{ticker}:low`/`:high` since low and high targets on the same ticker are independent conditions) — deliberately simpler than Crash/Moonshot's worsened/recovered/cooldown model, since a static price threshold can legitimately be crossed back and forth several times in one session. It stays quiet while the price stays beyond the target, re-arms once the price is back inside the target by 1%, fires a "Still Breached" alert each time the price moves a further 5% beyond the last alert price, and re-arms when the target is edited — plus its own independent notification-channel routing. A target reached at a backup price (see Price Alerts Off) alerts but is never cleared; for a side with Reset when reached on, Yahoo's next price clears it if it is still beyond the target. A side whose Reset when reached flag is on (the default) is cleared right after its alert ("Target cleared (Reset when reached)"), so it does not re-arm or re-fire; the 1% re-arm and "Still Breached" behaviour applies to a side with the flag off. A ticker with a target but no actual holding is scanned only for this check (`IntradayOrchestrator._compute_target_only_tickers()`), never entering Crash/Moonshot/Anomaly evaluation. `low_limit`/`high_limit` are in the ticker's **native Yahoo units** — raw pence for a `GBp` (LSE) ticker, matching `current_price` — never GBP pounds; the Stock Detail page's Position Targets input box converts pounds↔pence at the UI boundary before/after calling this endpoint (see `holding_price_limits` in `assets/db_schema_and_architecture.md`), and any other caller (including the Home Assistant integration) must do the same conversion itself if it wants to accept/display pounds.

**Request body**

```json
{
  "account_id": 3,
  "ticker": "GOOGL",
  "low_limit": 150.0,
  "high_limit": 220.0,
  "low_reset_on_reach": true,
  "high_reset_on_reach": false
}
```

`low_limit`/`high_limit` are each optional and independently settable — a request that includes only `low_limit` leaves any previously-stored `high_limit` untouched (partial-update semantics via `db.account_store.upsert_holding_price_limit()`'s dynamic-column upsert; a field omitted from the request body is never written, so it can't silently clear a sibling value already set by an earlier request).

`low_reset_on_reach`/`high_reset_on_reach` are optional booleans, the **Reset when reached** flag of each side (stored in `holding_price_limits`, default `true`). A flag omitted from the body leaves the stored one unchanged, and a body with only flags is valid. The Stock Detail page sends both flags with every save; the Home Assistant Low/High Limit entities send none, so a target set there gets the default (`true`) and is cleared by the intraday scan when reached.

A non-finite `low_limit`/`high_limit` (`Infinity`, `NaN`) is rejected with `422`; `null` is the only way to clear a limit; `0` is refused (see the table below). The Home Assistant integration never sends a non-finite value: its Low/High Limit number entities are bounded 0–1,000,000 and send `null` for 0. Rate limit: 60/minute.

**Target validation:** the `(account_id, ticker)` pair must already exist, so no orphan row can be created. The two value checks run after the account and ticker checks. `ticker` is trimmed and upper-cased (`utils.normalize_ticker()`) before the lookup and before it is stored.

| Status | Condition |
|---|---|
| `404` `Account not found.` | `account_id` is unknown or soft-deleted. |
| `400` | The account is not a `Trading` or `Watchlist` account (Pension/House have no tickers). |
| `404` `Ticker is not held in or watched by this account.` | A Trading account has no open position in the ticker (never bought, or fully sold), or the Watchlist account does not contain it. |
| `400` `A price limit must be greater than zero; send null to clear it.` | A `low_limit` or `high_limit` in the body is `0` or negative. Nothing is stored. |
| `400` `The low limit must be below the high limit.` | After the body is merged over the stored row (a partial update counts), both limits are set and `low_limit >= high_limit`. Nothing is stored. |

The Stock Detail page's Position Targets panel and the Home Assistant Low/High Limit entities only ever send pairs taken from the account's open holdings or the Watchlist and convert a blank or `0` entry to `null` before posting, so neither is affected; a request for a position that has been fully sold returns `404`.

**Response:** `{ "status": "success" }`.

---

## 24. Markets

See `assets/markets_page.md` for the dynamic-ordering algorithm, region tie-break rule, and spot/future swap logic these endpoints are built on.

### `GET /api/markets`

**Query params:** `view` — `dynamic` (default) or `static`.

Returns every enabled `market_ticker_registry` row grouped by region, in the resolved region order, with live price/sentiment/sparkline data merged in. Registry-tracked tickers with a stale cache row are refreshed in the background (same `needs_refresh` pattern as `/api/market-pulse`), including both the spot and the future ticker of every dual-instrument row, whichever one the tile currently resolves to.

**Response**

```json
{
  "status": "success",
  "data": {
    "view": "dynamic",
    "regions": [
      {
        "region": "US",
        "state": "open",
        "tiles": [
          {
            "ticker": "^GSPC",
            "display_name": "US S&P 500",
            "region": "US",
            "is_future": false,
            "price": 5287.42,
            "currency": "USD",
            "change_pts": 12.55,
            "change_pct": 0.24,
            "is_positive": true,
            "invert_color": false,
            "asset_type": "Index",
            "sentiment_score": 0.31,
            "market_state": "open",
            "is_stale": false,
            "stale_data": false,
            "quote_source_label": null,
            "sparkline": [[1751234400.0, 5270.1], [1751234520.0, 5271.4]],
            "dual_instrument": {
              "spot": {"ticker": "^GSPC", "display_name": "US S&P 500", "price": 5287.42, "change_pts": 12.55, "change_pct": 0.24, "is_positive": true, "is_active": true, "is_stale": false, "quote_source_label": null, "sparkline": [[1751234400.0, 5270.1]]},
              "future": {"ticker": "ES=F", "display_name": "S&P 500 Futures", "price": 5291.0, "change_pts": 8.0, "change_pct": 0.15, "is_positive": true, "is_active": false, "is_stale": false, "quote_source_label": null, "sparkline": [[1751234400.0, 5288.0]]}
            }
          }
        ]
      }
    ]
  }
}
```

`change_pts` and `change_pct` can be `null` (change unknown), in a tile and in its `dual_instrument` sides; `is_positive` is `null` for a UK 10Y Gilt without a change.

`region` is one of `Europe`, `US`, `Asia`, `Commodities_FX`. `state` (region-level) is `open` (every constituent exchange open), `partial` ("Some Open" — at least one but not all open), `pre`, or `closed` (always `open` for `Commodities_FX`, which has no exchange gating). `is_future` is `true` when the tile's top-level fields (`price`/`change_pct`/etc.) have resolved to its paired front-month future rather than its spot ticker (only possible for the 5 dual-instrument indexes — S&P 500, Nasdaq 100, Dow, Russell 2000, Nikkei 225); this resolved value still backs the compact Market Pulse widget's single auto-swapping tile. `market_state` (tile-level) is that tile's own exchange's `open`/`pre`/`closed` state, independent of the region aggregate. `stale_data` is `true` only when `market_state == "open"` but the cache hasn't refreshed within the freshness window — a genuine data problem, distinct from `is_stale` alone (which is also `true`, expectedly, whenever a closed market's cache simply hasn't changed). `quote_source_label` (on the tile and on each side of `dual_instrument`) is `null` for a Yahoo price and the source's name (`"Finviz"`, or `"LSE Data"` or `"Bank of England"` for the UK 10Y Gilt) for a stand-in price, shown as a badge. `sparkline` is today's session intraday points (oldest first); it holds the last session's points, not an empty array, when the market is closed. `dual_instrument` is `null` for a plain ticker; for one of the 5 dual-instrument indexes it carries **both** instruments' own price/change/staleness/sparkline simultaneously — the Markets page renders these as two adjacent tiles (labeled "Index" and "Futures") rather than relying on the top-level auto-swapped fields, so a live future is never miscolored by its spot exchange's closed session.

---

### `GET /api/system/market-status/all`

Net-new, generalized market-status endpoint covering every exchange referenced by an enabled registry row — does **not** change the existing `GET /api/system/market-status` response (that stays exactly `{status, us_market_open, uk_market_open, yahoo_ok, system_ok}` for Home Assistant integration compatibility; see AGENTS.md's HA cross-reference rule).

**Response**

```json
{
  "status": "success",
  "exchanges": { "NYSE": true, "LSE": true, "XETRA": false, "TSE": false, "HKEX": false, "SSE": false, "ASX": false, "Euronext": true },
  "regions": { "US": "open", "Europe": "open", "Asia": "closed" }
}
```

`regions` values are `open` (every constituent exchange open), `partial` ("Some Open"), `pre`, or `closed` — see `markets.markets_engine.get_region_state()`. Every exchange is holiday-aware via `time_engine.is_exchange_holiday()` (backed by `exchange_calendars`), consulted by `markets.market_session_helpers.is_exchange_open()` as a veto ahead of its Yahoo `marketState` proxy lookup for NYSE/LSE/XETRA/TSE/HKEX/SSE/ASX/Euronext, and inside `time_engine`'s own weekday+hours heuristic for every other exchange — which itself sources the day's actual open/close from `exchange_calendars` (`time_engine.market_window_utc()`), correctly shortening the window on a real early-close/half-day rather than assuming the static full-day hours in `exchange_hours.json`.

---

### `GET /api/markets/sector-performance`

Session cookie required. Returns the newest stored session of the Sector & Industry Performance panel on the Markets page (`assets/markets_page.md` §8c). Reads only `sector_performance`; it never calls Finviz.

**Response:** `{"status": "success", "data": {...}}` with

| Key | Meaning |
|---|---|
| `session_date` | `YYYY-MM-DD` New York session the figures describe; `null` while nothing is stored |
| `is_final` | `true` once the session's closing figures are stored |
| `is_behind` | `true` when `session_date` is older than the last US session, or when it is that session but its closing figures are not stored 30 minutes (`constants.SECTOR_CLOSING_RUN_GRACE_MINUTES`) after the first run due once they settled, or, with no run scheduled, 30 minutes after they settled |
| `fetched_at`, `fetched_at_text` | UTC time of the fetch and its display text |
| `unavailable` | Fixed sentence saying why Finviz cannot be asked now (switched off, cooling down), else `null` |
| `market` | The whole market's return per period (`change_pct`, `perf_week`, `perf_month`, `perf_quarter`, `perf_half`, `perf_year`, `perf_ytd`), fractions; the sectors' returns weighted by market value at the start of the period; `null` when unknown |
| `groups` | One row per sector (11) and industry (144): `group_type` (`sector` or `industry`), `name`, `sector` (an industry's sector; `null` when no stored company profile gives one), `market_cap` (USD), `stocks`, the seven returns above, the valuation and size figures `pe`, `forward_pe`, `peg`, `ps`, `pb`, `pc`, `pfcf`, `dividend_yield`, `eps_past_5y`, `eps_next_5y`, `sales_past_5y`, `short_float`, `analyst_rating` (1 strong buy to 5 strong sell), `avg_volume`, `rel_volume`, `volume`. Percentages are fractions; a figure Finviz does not give is `null` |
| `rotation` | One entry per sector: `name` and `points`, oldest first, each `{session_date, x, y}` where `x` is the sector's quarter return minus the market's and `y` its month return minus the market's (fractions). The points cover the newest session and up to 20 earlier finished sessions that are stored |

### `GET /api/markets/insider-buying`

Session cookie required. The 10 largest `Buy` trades with a value of the last 7 days from the stored Finviz insider trades, for the Insider Buying card on the Markets page; it never calls Finviz.

**Response:** `{ "status": "success", "finviz_enabled": true, "data": [{ "ticker", "role", "insider", "value", "trade_date", "list_name" }] }`, largest value first; `list_name` is `"Portfolio"`, `"Watchlist"` or `null`.

### `POST /api/markets/sector-performance/run`

Queues one Sector & Industry Performance run (`sector_performance_job`) that fetches whether or not the session's final figures are stored. Session cookie and CSRF token required; limited to 4 requests per minute. Answers `409` `{"status": "busy", ...}` while the job runs and `409` `{"status": "disabled", ...}` while Finviz is switched off in Settings → Data Sources or is cooling down.

**Request body:** none  
**Response:** `{"status": "success", "message": "Sector & Industry Performance run queued."}`

---

### `GET /api/seasonality/radar`

Session cookie required (not an `X-API-Key` route). Windows that are open today or open within 20 exchange sessions, each on its first index (`assets/seasonality.md` §7). Reads stored statistics and the exchange calendar; it never fetches prices.

**Response:** `{"status": "success", "data": {"cards": [...], "computed_at", "computed_at_text", "horizon_sessions"}}`. `computed_at` is the newest UTC `computed_at` of the stored statistics (`null` before the first run) and `computed_at_text` its display text. Open windows come first, then by sessions until opening. Barometers are not listed.

A card:

| Key | Meaning |
|---|---|
| `window_id`, `name`, `kind` | Window id, GUI name and `bullish`, `bearish`, `volatility` or `barometer` |
| `pooled`, `info_only` | `true` for a window counted per occurrence several times a year; `true` for a context-only window (no test, no badge) |
| `index`, `index_name`, `benchmark`, `benchmark_name` | Index the window is measured on; the large cap index a relative window is measured against, else `null` |
| `usual`, `drivers` | Usual dates and the commonly given reasons, as text |
| `state` | `status` (`active`, `upcoming` or `unknown`), `exchange`, `today`, `text`; while open `start`, `end`, `day`, `sessions`; `next` (`start`, `end`, `sessions`, `sessions_until`, `start_label`, `text`); `previous` (`start`, `end`); `this_year` (the occurrences of the current year) |
| `stats` | The stored `seasonal_window_stats` figures (`instances`, `years`, `first_year`, `last_year`, `hit_rate`, `raw_positive_rate`, `median_return`, `winsorized_mean`, `p25_return`, `p75_return`, `long_hit_rate`, `recent_hit_rate`, `p_value`, `q_value`, `badge`, `computed_at`), fractions; `null` when the window is not measured on the index yet |
| `current` | Only while open: `start`, `end`, `through`, `return` and `points` (`session_offset`, `value`), the occurrence's cumulative return from the 2-year daily cache; `null` when the cache does not cover it |

### `GET /api/seasonality/calendar`

**Query params:** `index` (default `^GSPC`, at most 20 characters).

Session cookie required. Every window and barometer measured on one index. `404` `{"status": "error", ...}` when no window is measured on it.

**Response:** `{"status": "success", "data": {"index", "index_name", "today", "windows": [...], "barometers": [...], "indices": [{"index", "name"}], "computed_at", "computed_at_text"}}`. `windows` and `barometers` hold cards in the radar's shape. Each barometer card adds `reading`: `after_up` and `after_down` (`count` of years and `rest_up_rate`, the share of those years whose rest of the year was up, `null` without years) and `this_year` (`signal_return`, `complete`, `through`; `null` before the signal has started).

### `GET /api/seasonality/window/{window_id}`

**Query params:** `index` (required, at most 20 characters).

Session cookie required. The detail of one window on one index. `404` for an unknown window or an index it is not measured on.

**Response:** `{"status": "success", "data": {...}}` with the card shape above plus `years` (one row per occurrence: `start_date`, `end_date`, `year`, `raw_return`, `abnormal_return`, `hit`), `cone` (per session offset `p25`, `median`, `p75`, `failed_median`), `current` (the open or the latest occurrence's path, with `active`; `null` when unavailable) and `other_indices` (the indices the window is measured on). For a barometer `raw_return` is the signal return and `abnormal_return` the rest-of-year return; for October Volatility `abnormal_return` is the volatility ratio minus 1.

### `POST /api/seasonality/run`

Queues one Seasonal Windows run (`seasonality_job`). Session cookie and CSRF token required; limited to 4 requests per minute. Answers `409` `{"status": "busy", ...}` while the job runs.

**Request body:** none  
**Response:** `{"status": "success", "message": "Seasonal Windows run queued."}`

---

### `POST /api/index/refresh`

**Body:** `{"ticker": "^GSPC"}`

Manual Refresh button on `/index/{ticker}`: refreshes the ticker's Market Pulse row, daily history, quant signals, tail risk and sentiment (none for a yield index, asset type `Rate`) from Yahoo Finance, then returns `{"status": "success"}`. A ticker for which `utils.is_excluded_from_yahoo_fetch()` is true (registry series sourced elsewhere such as `UK10YG`, synthetic `TBILL-*`/`PENSION-*` tickers, and the Settings Ignored Tickers list) is rejected before any fetch with `422` and `{"status": "error", "message": "This instrument is not sourced from Yahoo Finance and cannot be refreshed here."}`; the button is not rendered for `UK10YG`. `500` when the data fetch fails.

---

### Ticker Registry CRUD

Session-auth + CSRF protected (Settings-only). Each write calls `markets.market_pulse.reload_ticker_registry()` so the change is live immediately, with no restart.

#### `GET /api/markets/registry`

Returns every registry row (including disabled ones, for the Settings UI's list).

#### `POST /api/markets/registry`

**Request body**

```json
{
  "ticker": "^AXJO",
  "display_name": "S&P/ASX 200",
  "region": "Asia",
  "asset_type": "Index",
  "exchange": "ASX",
  "currency": "AUD",
  "future_ticker": null,
  "future_display_name": null,
  "invert_color": false,
  "is_pulse_tile": false,
  "pulse_sort_order": 0,
  "is_pulse_mobile": true,
  "sort_order": 3,
  "context_blurb": null
}
```

`422` if `ticker` is missing; `409` if it already exists in the registry.

#### `PUT /api/markets/registry/{ticker}`

Same body shape as `POST` (minus `ticker`, taken from the path). `404` if the ticker isn't in the registry.

#### `DELETE /api/markets/registry/{ticker}`

Soft-deletes (`enabled=0`) — preserves history in `market_pulse_cache`, `market_pulse_sparkline`, and any downloaded parquet. `404` if the ticker isn't in the registry.

---

## 25. Glossary Learning

Spaced-repetition study system for the Glossary, reachable only via the 🎓 Learn button on `/glossary` — see `assets/glossary_learning.md` for the full design.

### `GET /api/learn/overview`

Returns per-level progress and global counters.

```json
{
  "status": "success",
  "levels": [
    {"section_id": "market-fundamentals", "title": "Market Fundamentals", "total": 14, "studied": 5, "learned": 1, "unlocked": true}
  ],
  "due_count": 3,
  "weak_terms": ["Market Capitalisation (Market Cap)"],
  "total_learned": 12
}
```

### `POST /api/learn/session`

Query params: `size` (default 10, 1-30), optional `section_id`, and `study_all` (default `false`). With no `section_id`, builds a study batch across the whole course: due reviews first, then new terms from the lowest unlocked incomplete level — or, with `study_all=true`, from the lowest incomplete level regardless of lock status (still in course order; powers the "Study All Levels" dashboard toggle). With `section_id` set (clicking a level tile on the dashboard), the session is scoped to just that section's cards — due reviews in that section first, then the rest — and bypasses the level-unlock check regardless of `study_all`, since the operator explicitly chose that section.

```json
{
  "status": "success",
  "cards": [
    {"term_key": "market-capitalisation", "term_title": "Market Capitalisation (Market Cap)",
     "mode": "mcq", "question": "...", "options": ["...", "...", "...", "..."], "answer": "..."}
  ]
}
```

### `POST /api/learn/answer`

Body: `{"term_key": "market-capitalisation", "grade": "good"}` — `grade` is one of `good`/`hard`/`fail`. Applies the Leitner-box update and returns the new state.

```json
{"status": "success", "term_key": "market-capitalisation", "box": 2, "due_at": "2026-07-16 12:00:00", "term_status": "learning"}
```

`400` if `grade` is invalid or `term_key` doesn't match a seeded card.

### `POST /api/learn/preference`

Body: any of `{"unlock_all": true}`, `{"study_all": true}`, or both — only the fields present are written. Persists the dashboard's "Unlock All" / "Study All Levels" checkboxes to `UI_PREFERENCES.GLOSSARY_LEARN_UNLOCK_ALL` / `UI_PREFERENCES.GLOSSARY_LEARN_STUDY_ALL` in `config.json`. `unlock_all` is a pure front-end display override — every level tile becomes clickable regardless of its computed `unlocked` status, but it does not change `unlocked` in `GET /api/learn/overview`. `study_all` instead changes what `POST /api/learn/session` returns — see its `study_all` query param above.

```json
{"status": "success"}
```

---

## 26. Pairs Spread Monitor

Price gaps between correlated pairs of tickers, compared with each pair's own trailing-year average, in either of two scopes (Portfolio + Watchlist, or the full market Universe). See `assets/pairs_spread_monitor.md` for the full algorithm, scope, and configuration reference.

### `GET /reports`

HTML page. Reports-menu hub (guide-card grid, same pattern as `/tools`) — currently lists Pairs Spread Monitor.

### `GET /pairs-spread`

HTML page. Lists all currently-monitored pairs for the selected scope (correlation, z-score, direction, company names), with a Portfolio+Watchlist/Universe scope toggle and a click-to-open chart modal per pair.

### `GET /api/pairs-spread/results`

Query params: `scope` (`portfolio_watchlist` default, or `universe`). Returns all rows from `pairs_spread_results` for that scope (the latest scan only), sorted by absolute z-score (most divergent first), enriched with `company_name_a`/`company_name_b` (joined at read time from `stock_signals.company_name`, `null` if unknown). `direction` says which share did better from the first to the last day of the window; it is `null` for a row whose text was cleared until the next scan of that scope.

**Response**

```json
{
  "status": "success",
  "results": [
    {
      "pair_key": "portfolio_watchlist:AAPL:MSFT", "scope": "portfolio_watchlist",
      "ticker_a": "AAPL", "ticker_b": "MSFT", "currency": "USD",
      "correlation": 0.82, "zscore": 2.41, "spread_mean": 0.0012, "spread_std": 0.031,
      "last_spread": 0.0863, "direction": "AAPL has risen more than MSFT over the past year", "scan_ts": "2026-07-15 19:10:00",
      "company_name_a": "Apple Inc.", "company_name_b": "Microsoft Corporation"
    }
  ]
}
```

### `POST /api/pairs-spread/run`

Triggers a background Portfolio + Watchlist scan immediately (the same scan the scheduled job runs). Returns `{"status": "success"}` immediately; results appear in `GET /api/pairs-spread/results?scope=portfolio_watchlist` within a few seconds.

### `POST /api/pairs-spread/run-universe`

Triggers an on-demand-only full market-universe scan in the background — no scheduled equivalent, since this scans the entire `market_universe` ticker set (thousands of tickers) and can take up to a couple of minutes. Never fires alerts (see `assets/pairs_spread_monitor.md` §5). Returns `{"status": "success"}` immediately, or `409` `busy` while a universe scan is running (job id `pairs_spread_universe_source`); results appear in `GET /api/pairs-spread/results?scope=universe` once the scan finishes.

### `GET /api/pairs-spread/chart/{ticker_a}/{ticker_b}`

Recomputes aligned price history for both tickers from parquet on demand — not persisted, since it's fully derivable from the same daily-history parquet every other chart in the app already reads. Both series are also returned indexed to 100 at the start of the window, which is what the chart modal actually plots (an intuitive "which one moved" overlay, not the raw log-spread). `direction` is the same sentence as in the results; `gap_note` says whether the gap counts as far from its average under the configured z-score threshold and that the app does not test whether gaps close. `404` if there isn't enough overlapping price history for the pair.

**Response**

```json
{
  "status": "success",
  "chart": {
    "ticker_a": "AAPL", "ticker_b": "MSFT",
    "dates": ["2025-07-15", "2025-07-16", "..."],
    "close_a": [210.5, 211.2, "..."], "close_b": [415.0, 413.8, "..."],
    "normalized_a": [100.0, 100.33, "..."], "normalized_b": [100.0, 99.71, "..."],
    "correlation": 0.82, "zscore": 2.41,
    "direction": "AAPL has risen more than MSFT over the past year",
    "gap_note": "Today's gap is far from its average over the past year. The app does not test whether such gaps close, and many never do. It is not a sign that either share is cheap or expensive."
  }
}
```

## 27. 10-Day Price Range

The 10-Day Price Range of each Portfolio and Watchlist ticker and a linked accuracy page. Portfolio and Watchlist are separate lists: a ticker that is both held and watched belongs to Portfolio only. The range shows risk, not direction: its middle is not a forecast, and its ends are no stop, support or target. See `assets/predicted_movers.md` for the range and accuracy reference.

### `GET /predicted-movers`

HTML page: the Low (Q10), High (Q90) and 20-day volatility of the selected scope (Portfolio/Watchlist toggle), in alphabetical order, read live on every load.

### `GET /predicted-movers/accuracy`

HTML page, **10-Day Price Range Accuracy**: the Training Test and the Live Record per market, and counts per ticker for the selected Portfolio/Watchlist scope.

### `GET /api/predicted-movers/ranges`

Query param: `scope` (`portfolio` default, or `watchlist`; anything else returns 422). Returns the latest range of every ticker in `scope`, in alphabetical order. A ticker with a newer `quant_signals` close than its range is absent until scored again, and so is one whose history looks like an unadjusted reverse split (`quant_signals.split_suspect`). Rate limit 20/minute.

**Response**

```json
{
  "status": "success",
  "results": [
    {
      "ticker": "AAPL", "company_name": "Apple Inc.",
      "current_price": 210.50, "currency": "USD",
      "quant_signals_date": "2026-07-15",
      "close_price": 208.90, "price_q10": 196.00, "price_q90": 222.00,
      "hist_vol_20": 0.24
    }
  ]
}
```

`hist_vol_20` is the 20-day volatility scaled to a year, as a fraction.

### `GET /api/predicted-movers/accuracy`

Query param: `scope` (`portfolio` default, or `watchlist`; anything else returns 422). `scope` applies to `live` and `by_ticker`; `training` covers the whole market. All shares are fractions (`0.8` = 80%).

- `goals`: the target shares `inside`, `below_q10` and `above_q90`.
- `live`: one row per market and `models` (`current`, or `earlier` for models with another forecast target): `resolved`, `pending`, `dates`, `independent_periods` (`dates // 10`), `first_date`, `last_date`, `inside`, `below_q10`, `above_q90` (each date counts once; `null` before the first resolved range).
- `training`: the newest training run's all-days rows of `price_band_accuracy`, one per market, with `independent_periods`; empty until a run has stored one.
- `by_ticker`: counts only.

**Response**

```json
{
  "status": "success",
  "goals": {"inside": 0.8, "below_q10": 0.1, "above_q90": 0.1},
  "live": [
    {"models": "current", "exchange": "NYSE", "resolved": 240, "pending": 60, "dates": 12, "independent_periods": 1,
     "first_date": "2026-10-01", "last_date": "2026-10-16", "inside": 0.78, "below_q10": 0.13, "above_q90": 0.09}
  ],
  "training": [
    {"trained_at": "2026-10-04 04:12:09", "trained_local": "2026-10-04 05:12 BST", "exchange": "NYSE", "first_date": "2025-08-01", "last_date": "2026-09-18",
     "dates": 285, "rows": 410000, "inside": 0.79, "below_q10": 0.11, "above_q90": 0.10, "independent_periods": 28}
  ],
  "by_ticker": [
    {"ticker": "AAPL", "company_name": "Apple Inc.", "resolved": 9, "pending": 3, "inside": 7, "below": 1, "above": 1}
  ]
}
```

---

## 28. Earnings Volatility Accuracy

Track record for the post-earnings drift predictions logged by `risk.earnings_vol_engine.log_near_earnings_predictions()` (piggybacked onto the daily `overnight_quant_scan_job`) and resolved by `backfill_earnings_drift_outcomes()`. See `assets/earnings_volatility.md` for the full algorithm and scheduling detail.

### `GET /earnings-volatility/accuracy`

HTML page. Summary tiles (total / per-horizon resolved+accuracy) and a per-ticker accuracy table; clicking a ticker row expands a per-event breakdown of that ticker's individual predicted vs. actual % move at each horizon.

### `GET /api/earnings-volatility/accuracy`

Returns per-ticker + overall direction-match hit rates at 1/5/20 trading days for logged post-earnings drift predictions. `resolved_Nd` counts the horizons that have a result (`direction_correct_Nd`); accuracy percentages are computed over those only. A horizon closed without a result, because a price jump could not be told from a split, has `actual_date_Nd` set and `direction_correct_Nd`/`actual_pct_Nd` `null`, is not counted, and shows as "n/a" in the event breakdown. Each `by_ticker` row also carries an `events` array — one entry per logged earnings event (ticker + earnings_date) — with that event's `predicted_pct_Nd` and the actual `actual_pct_Nd` derived from `actual_price_Nd`/`pre_earnings_close`, so the UI can show the exact prediction and result behind each aggregate count rather than only the rolled-up accuracy %.

**Response**

```json
{
  "status": "success",
  "by_ticker": [
    {
      "ticker": "AAPL", "company_name": "Apple Inc.",
      "total": 4,
      "resolved_1d": 4, "accuracy_1d": 75.0,
      "resolved_5d": 3, "accuracy_5d": 66.7,
      "resolved_20d": 1, "accuracy_20d": 100.0,
      "events": [
        {
          "ticker": "AAPL", "earnings_date": "2026-07-24", "pre_earnings_close": 210.5,
          "predicted_pct_1d": 1.8, "target_date_1d": "2026-07-27", "actual_date_1d": "2026-07-27", "direction_correct_1d": 1, "actual_pct_1d": 1.4,
          "predicted_pct_5d": 3.2, "target_date_5d": "2026-07-31", "actual_date_5d": null, "direction_correct_5d": null, "actual_pct_5d": null,
          "predicted_pct_20d": 4.9, "target_date_20d": "2026-08-21", "actual_date_20d": null, "direction_correct_20d": null, "actual_pct_20d": null
        }
      ]
    }
  ],
  "overall": {
    "total": 4,
    "resolved_1d": 4, "accuracy_1d": 75.0,
    "resolved_5d": 3, "accuracy_5d": 66.7,
    "resolved_20d": 1, "accuracy_20d": 100.0
  }
}
```

---

## 29. Ticker Notes

Free-text research notes attachable to any ticker in the app — not limited to portfolio/watchlist holdings. Each note is its own permanently timestamped entry (edit/delete supported); no scope restriction and no scheduler job.

### `POST /api/ticker/{ticker}/notes`

Adds a new note for `ticker`.

**Request body**

```json
{ "note_text": "Watching for a breakout above the 200-day SMA." }
```

`note_text` is required, 1-1000 characters (422 on violation).

**Response**

```json
{ "status": "success", "id": 42 }
```

### `PUT /api/ticker/{ticker}/notes/{note_id}`

Edits an existing note's text (same `note_text` validation as create). Returns 404 if `note_id` doesn't exist.

**Response**

```json
{ "status": "success" }
```

### `DELETE /api/ticker/{ticker}/notes/{note_id}`

Deletes a note. Returns 404 if `note_id` doesn't exist.

**Response**

```json
{ "status": "success" }
```

### `GET /api/ticker-notes`

Every ticker with at least one note, each with its full note history (newest first) — powers the Ticker Notes report (`/ticker-notes`).

**Response**

```json
{
  "status": "success",
  "tickers": [
    {
      "ticker": "AAPL", "company_name": "Apple Inc.",
      "notes": [
        {
          "id": 42, "ticker": "AAPL",
          "note_text": "Watching for a breakout above the 200-day SMA.",
          "created_at": "2026-07-17 09:30:00", "updated_at": null
        }
      ]
    }
  ]
}
```

---

## 27. Pattern Detection

Scans Portfolio + Watchlist tickers once daily (Mon-Fri by default) for chart patterns using
rolling-window swing-point detection, dispatched through a per-family detector registry
(`patterns.pattern_detection_engine.DETECTORS`). Currently covers Head & Shoulders / Inverse Head &
Shoulders (`patterns/head_shoulders_engine.py`), Double Top / Double Bottom (`patterns/double_top_bottom_engine.py`),
Bull Flag / Bear Flag (`patterns/flag_engine.py`), Ascending / Descending / Symmetrical Triangle
(`patterns/triangle_engine.py`), Volatility Squeeze (`patterns/volatility_squeeze_engine.py`), NR4/NR7 Narrow Range
(`patterns/narrow_range_engine.py`), Parabolic Stretch (`patterns/parabolic_stretch_engine.py`),
Bullish/Bearish Divergence (`patterns/momentum_divergence_engine.py`), and Micro-Structure Candlestick
Triggers — Bullish/Bearish Engulfing, Hammer/Shooting Star (`patterns/candlestick_trigger_engine.py`);
adding a future pattern family requires no changes to these endpoints. See
`patterns/pattern_detection_engine.py` and `assets/pattern_detection.md`.

### `GET /pattern-detection`

HTML page. Renders the combined detected-patterns table, grouped one row per ticker (each
currently-active pattern shown as a badge), plus three independent filters — Scope
(Portfolio / Watchlist / All Tickers, defaults to Portfolio), Direction (All Directions /
Bullish / Bearish), Family (All Families / one per registered `pattern_family`) — and a
prediction accuracy panel. `GET /head-shoulders` redirects here.

### `GET /pattern-detection/{ticker}`

HTML page. Shows every currently-active pattern for one ticker overlaid on a single chart,
with a Bullish/Bearish/Forming checkbox tree (one master checkbox per group, one child
checkbox per active pattern) to show/hide individual patterns or an entire group, and a
plain-language explanation of each pattern type currently present. The Forming group catches
any pattern whose direction is not yet resolved (Volatility Squeeze while still squeezed,
NR4/NR7 the day the narrow bar prints, Symmetrical Triangle while the two lines are still
converging).

### `GET /api/pattern-detection/results`

Returns all rows from `pattern_detection_results` (confirmed patterns first), each carrying a
server-resolved `direction` (`"up"`/`"down"`/`null`, from `DETECTORS[pattern_family].PATTERN_TYPES`
— `null` for a pattern whose direction is not yet resolved), plus the current Portfolio/Watchlist
ticker sets so the page can filter by scope without a second round-trip. Optional `family` query
param filters to one `pattern_family` (`head_shoulders` / `double_top_bottom` / `flag` /
`pennant` / `triangle` / `wedge` / `volatility_squeeze` / `narrow_range` / `parabolic_stretch` /
`momentum_divergence` / `candlestick_trigger`).

**Response**

```json
{
  "status": "success",
  "results": [
    {
      "ticker": "NVDA", "pattern_family": "head_shoulders", "pattern_type": "regular", "phase": "CONFIRMED",
      "direction": "down",
      "points": [
        {"label": "L Shoulder", "date": "2026-05-01", "price": 135.2},
        {"label": "L Armpit", "date": "2026-05-08", "price": 128.4},
        {"label": "Head", "date": "2026-05-15", "price": 142.1},
        {"label": "R Armpit", "date": "2026-05-22", "price": 129.0},
        {"label": "R Shoulder", "date": "2026-05-29", "price": 134.6}
      ],
      "lines": [
        {"label": "Neckline", "date_from": "2026-05-08", "price_from": 128.4, "date_to": "2026-05-22", "price_to": 129.0, "dash": true}
      ],
      "breakout_date": "2026-06-05", "breakout_price": 127.8,
      "measured_target": 114.9, "volume_confirms": 1, "rsi_divergence": 1,
      "pattern_r2": 0.91, "prior_trend_pct": 14.2, "scan_ts": "2026-06-05 22:20:00"
    }
  ],
  "portfolio_tickers": ["NVDA", "AAPL"],
  "watchlist_tickers": ["MSFT"]
}
```

### `POST /api/pattern-detection/run`

Triggers a background scan immediately (every registered family). Returns `{"status": "success"}`
immediately; results appear in `GET /api/pattern-detection/results` within a few seconds.

### `POST /api/pattern-detection/backfill`

Triggers a one-time historical backtest over each monitored ticker's full parquet history in the
background — can take several minutes. Populates `pattern_detection_history` with resolved 14d/30d
outcomes immediately (since for historical dates the future is already in the parquet), so the
accuracy panel is populated before relying on live alerts. Runs under job id
`pattern_detection_backfill_source` (label "Pattern Detection (historical backfill)"); answers `409` `busy`
while a backfill is running.

### `GET /api/pattern-detection/accuracy`

Returns per-family, per-pattern-type prediction accuracy at 14-day and 30-day forward horizons,
aggregated from `pattern_detection_history`. Optional `family` query param filters to one family.

**Response**

```json
{
  "status": "success",
  "patterns": [
    {"pattern_family": "head_shoulders", "pattern_type": "regular", "total": 12, "resolved_14d": 8, "accuracy_14d": 62.5,
     "resolved_30d": 8, "accuracy_30d": 75.0}
  ],
  "overall": {"total": 20, "resolved_14d": 15, "accuracy_14d": 66.7, "resolved_30d": 15, "accuracy_30d": 73.3}
}
```

### `GET /api/pattern-detection/chart/{ticker}`

Returns the ticker's recent daily close series plus **every** currently-active pattern for
that ticker (one entry per `pattern_family` with a row in `pattern_detection_results`,
unpacked from `points_json`/`lines_json`), for client-side overlay of every pattern's
structural points, key line(s), and breakout marker on one chart. Each pattern carries a
`direction` (`"up"`/`"down"`) resolved server-side from
`DETECTORS[pattern_family].PATTERN_TYPES[pattern_type]`, which the `/pattern-detection/{ticker}`
page uses to group patterns into Bullish/Bearish checkboxes without any family-specific
frontend logic.

**Response**

```json
{
  "status": "success",
  "series": {"dates": ["2026-04-01", "..."], "close": [128.0, 129.4]},
  "patterns": [
    {"pattern_family": "head_shoulders", "pattern_type": "regular", "phase": "CONFIRMED", "direction": "down", "points": ["..."], "lines": ["..."]},
    {"pattern_family": "double_top_bottom", "pattern_type": "double_bottom", "phase": "FORMING", "direction": "up", "points": ["..."], "lines": ["..."]}
  ]
}
```

---

## 30. Portfolio Heat Index (Risk Orchestrator)

Synthesizes VaR (95%, 1-day, recent volatility), Risk-Weighted Correlation and max drawdown into a single 0-100
Portfolio Heat Index (PHI) per account scope (`"all"` or `"acct:{id}"`), plus a per-ticker
Risk Contribution tier for the combined `"all"` scope. Computed daily by the
`risk_orchestrator_job` scheduler job (`risk/risk_orchestrator_engine.py`); scoring math is
otherwise read-only — see `assets/risk_orchestrator.md`.

### `POST /api/risk-orchestrator/run`

Triggers an immediate background Risk Orchestrator scan across every eligible scope.

**Response:** `{"status": "success", "message": "Risk Orchestrator scan triggered."}`

### `GET /api/risk-orchestrator/status`

Returns every scope's latest Portfolio Heat Index row plus all per-ticker Risk Contribution rows.
Only rows of the current method version are returned. `tier` is the colour shown and `raw_tier` the
scan's own (`assets/risk_orchestrator.md`, section 2); `weighted_correlation` (0 to 1) is the
correlation input and `max_correlation` the highest single pair; `fund_contents_unknown` is a
comma-separated list of funds counted as one holding, or `null`; `method_note` says that earlier
scores are not comparable for 30 days after the method's first scan, else `null`. `price_note` is the
**Old prices** sentence for the held tickers (`assets/risk_orchestrator.md`, section 9), else `null`.
`phi_score` and `tier` are `null` when the scope's VaR, correlation or drawdown input could not be
computed (the matching `*_tier` and value are `null` too, and `breakdown` starts with a "Score
unavailable" line); `risk_score` and `risk_tier` are `null` when a ticker's Risk Share, correlation or
stop distance is missing. Rows with a `null` score sort last. `marginal_var_contribution_pct` is the ticker's
Risk Share, its part of the portfolio's risk in percent; it is negative when the holding offsets others.

**Response**

```json
{
  "status": "success",
  "scopes": [
    {"scope": "all", "scope_label": "All Accounts", "phi_score": 48.0, "tier": "YELLOW", "raw_tier": "YELLOW",
     "var_pct_of_equity": 2.1, "var_tier": "YELLOW", "weighted_correlation": 0.55, "correlation_tier": "YELLOW",
     "max_correlation": 0.7, "drawdown_pct": 6.0, "drawdown_tier": "GREEN", "fund_contents_unknown": null,
     "method_version": 2,
     "breakdown": ["VaR (95%, 1-day, recent volatility): 2.1% of equity (YELLOW)",
                   "Risk-Weighted Correlation: 0.55 (YELLOW); highest single pair 0.7",
                   "Max drawdown (current mix, last 252 days): 6.0% (GREEN)"],
     "last_updated": "2026-07-22 19:15:00"}
  ],
  "method_note": null,
  "price_note": null,
  "tickers": [
    {"ticker": "AAPL", "risk_score": 56.5, "risk_tier": "YELLOW",
     "marginal_var_contribution_pct": 12.0, "max_pairwise_correlation": 0.4, "stop_distance_pct": 8.5,
     "last_updated": "2026-07-22 19:15:00"}
  ]
}
```

### `GET /api/risk-orchestrator/pretrade-check`

Pillar A pre-trade gatekeeper: an advisory-only what-if check for adding a hypothetical
position to a scope, run on demand from the Stock Detail page's Risk-Based Position Sizing panel — never
scheduled. Works out VaR (95%, 1-day, recent volatility) and Risk-Weighted Correlation as if `value`
(in `BASE_CURRENCY`) of `ticker` were added to `scope`, with the same limits, weights and VaR Index Red
rule as the Portfolio Heat Index but without its step-down delay; before and after are measured on the
same days. Max drawdown is the scope's current one. Every
call is logged to `pretrade_check_log` (see `assets/db_schema_and_architecture.md`). Since this
app has no trade execution, the verdict can never actually block a purchase — it is display-only.

**Query params:** `ticker` (required), `value` (required, > 0, `BASE_CURRENCY`),
`scope` (optional, default `"all"`; `"all"` or `"acct:{id}"`). A scope that cannot be checked is a `400` with a `code`:
`no_holdings`, `unknown_scope`, `ghostfolio_not_configured` or `ghostfolio_auth_failed`.

**Response**

```json
{
  "status": "success",
  "check": {
    "scope": "all", "ticker": "AAPL", "proposed_value": 2000.0,
    "verdict": "warn", "breached_constraint": "VaR",
    "red_constraints": [],
    "phi_score": 55.2, "tier": "YELLOW",
    "phi_score_before": 48.0, "tier_before": "YELLOW",
    "var_pct_of_equity": 2.4, "var_tier": "YELLOW",
    "weighted_correlation": 0.62, "correlation_tier": "YELLOW",
    "drawdown_pct": 6.0, "drawdown_tier": "GREEN",
    "hypothetical_weight": 0.08, "new_portfolio_total_value": 25000.0,
    "suggested_reduced_value": null,
    "risk_cache_date": "2026-10-15",
    "unavailable_inputs": [],
    "data_warnings": [],
    "price_note": null
  }
}
```

`price_note` is the **Old prices** sentence for the scope's holdings, or `null` when their prices are current (`assets/risk_orchestrator.md`, section 9). The note does not change the verdict.

`verdict` is one of `approve` / `warn` / `reject`, mirroring the PHI tier after the addition (`GREEN`/`YELLOW`/`RED`), with one exception: when the scope's Heat Index is already `RED` before the addition and the addition lowers the score (any decrease, compared at 2 decimals) while it stays `RED`, the verdict is `warn` (it reduces risk but leaves the scope Red); when VaR is at or above the Index Red limit after the addition, VaR must also not rise. Any other `RED` result, or one that starts below `RED`, is `reject`.
`phi_score_before` and `tier_before` are the scope's Heat Index and tier before the addition, recomputed the same way as the score after the addition (a zero-size what-if, so both cover the same holdings and days; it can differ from the stored Heat Index) (`null` when an input is missing). `red_constraints` lists every input (`VaR`, `Correlation`, `Drawdown`) that is `RED` after the addition (empty when none); `breached_constraint` still names only the first.
When the VaR, correlation or drawdown input could not be computed (a missing input would score as zero
risk), `verdict`, `tier`, `phi_score`, `breached_constraint` and `suggested_reduced_value` are `null`,
the tier of each missing input is `null`, `red_constraints` is empty, `unavailable_inputs` lists the missing inputs
(`"VaR"`, `"correlation"`, `"drawdown"`) and `data_warnings` says why (`"VaR"` and `"correlation"` are listed when the candidate has too little return history: under 120 and 254 daily returns); the call is logged with verdict `unavailable`.
`breached_constraint` names the first RED sub-metric in the order `VaR`, `Correlation`, `Drawdown`, falling
back to the first YELLOW one when nothing is RED, or `null` on approve. `suggested_reduced_value`
is a binary-searched smaller `value` that resolves to a better tier, or `null` when the verdict is
already `approve`, or when reducing size doesn't change the tier (e.g. the constraint is driven by
`Drawdown`, which doesn't scale with this position's size). `risk_cache_date` is the date of the nightly X-ray risk cache the check read (`null` when none exists); the MCP Server's `pretrade_check` tool uses it as its `as_of`. Returns `400` (not `500`) if the scope
has no holdings or Ghostfolio is configured but unreachable.

### `GET /api/position-sizing`

Risk-Based Position Sizing of one ticker in one account: how much more of it fits the limits in `POSITION_SIZING`, worked out from that account's live value including cash. Read-only; it calls `risk.position_sizing.size_ticker_in_account()`. Rate limit 60/minute.

**Why three limits:** sizing by risk alone gives a very calm share a huge position, because its stop is close, so a cap per purchase and a cap per holding stand beside it. All defaults are this app's own choices, not a published standard. A low risk per position (0.2%) is the default because at 1% the cap per purchase would decide almost every size.

**Query params:** `ticker` (required); `account` (optional, `"acct:{id}"`, at most 64 characters; empty means the Default Account, or the only Trading account when none is chosen, else `"all"`, which gives no size); `risk_pct` (optional, above 0 and at most 100) and `stop_multiple` (optional, above 0 and at most 20), which replace the saved Risk per Position and Stop Multiple for this answer only. An invalid ticker or a value outside these limits is a `422`.

**Response**

```json
{
  "status": "success",
  "ticker": "AAPL",
  "account": "acct:1",
  "sizing": {
    "problem": null, "rule": "risk", "rule_label": "risk per position", "is_index_fund": false,
    "amount": 400.0, "shares": 2, "shares_fractional": 2.5, "one_share_value": 160.0,
    "held_value": 0.0, "position_value": 400.0, "position_weight_pct": 4.0,
    "stop_price": 190.0, "stop_loss": 20.0, "gap_loss": 120.0, "gap_pct": 30.0, "gap_risk_multiple": 6.0,
    "buy_now_amount": 400.0,
    "price": 200.0, "currency": "USD", "atr_pct": 0.025,
    "account_value": 10000.0, "cash": 2500.0,
    "notes": []
  }
}
```

`price` and `stop_price` are in the quote currency (pence for `GBp`); every other amount is in `BASE_CURRENCY`; `atr_pct` is a fraction and the `_pct` fields are percentages. `amount` is the suggested purchase, `shares` the whole shares it buys and `shares_fractional` the same with fractions. `buy_now_amount` is the smaller of `amount` and the account's recorded cash. `position_value`, `position_weight_pct`, `stop_loss` and `gap_loss` are for the whole position after the purchase, shares already held included.

For a share, or a fund in no index group, `amount` is the smallest of the risk size (risk per position divided by the stop distance, `STOP_MULTIPLE` times ATR, less what is held), the cap per purchase and what is left under the limit for one share; it is `0` when the price is more than one stop distance below the average cost (compared in `BASE_CURRENCY`, so exchange-rate moves count). A fund listed in `INDEX_FUNDS` has only the room left under the fund limit for its group and needs no ATR; `stop_price` and `stop_loss` are `null` without a usable one, and `gap_risk_multiple` is always `null`. `gap_pct` is the larger of `GAP_PCT` and the stop distance. `rule` names what decided the amount: `risk`, `purchase_cap`, `share_cap`, `fund_cap` or `below_cost`.

`notes` are remarks that change no number: the close of the last scan used as the price because the ticker has no live one, funds held that are in no index group (on an index fund), a fund sized under the share limits because it is in no group, an account value that is approximate because part of the account counts at cost, and all built-in Trading accounts together (two or more) passing the limit for one share or for an index group.

When there is no size, the answer is still `200` with `"status": "success"`; `sizing` then holds only `problem`, `problem_text`, `price`, `currency`, `atr_pct`, `account_value`, `cash` and an empty `notes`:

| `problem` | Meaning |
|-----------|---------|
| `choose_account` | `"all"`: a size belongs to one account |
| `unknown_account` | Not a built-in Trading account |
| `cash_unknown` | An account synced from Ghostfolio, whose cash is not known |
| `no_value` | The account has no value |
| `no_price` | No current price |
| `no_fx` | No exchange rate for the quote currency |
| `no_atr` | No ATR, so no stop distance |
| `stop_too_wide` | The stop distance is as large as the price or larger |
| `held_at_cost` | The holding, or a fund of its index group, has no current value and counts at cost |

### Watchlist FX status and refresh

`GET /api/fx/status?currencies=USD,EUR` reads persisted FX cache status without requesting a refresh. `currencies` is a comma-separated list of three-letter uppercase currencies (or `GBp`), at most 127 characters. Returns `{status: "success", message, quotes}`. Each quote includes `pair`, `rate` (null when unavailable), `updated_at` (UTC epoch seconds), `updated_display` (configured local timezone), `stale`, `available`, and `source_label` (`null` for a Yahoo rate, else the name of the source that gave it, `"LSE Data (London Strategic Edge)"`). Base-currency conversions need no FX pair and are omitted.

`POST /api/fx/refresh` accepts `{ "currency": "USD" }`. It awaits one forced native-to-base FX refresh in a request worker, coalescing with existing refresh work. Returns `{status, message, quotes}` after the attempt: `status` is `error` if Yahoo returned no usable new rate, with last-good persisted data retained. Invalid currency input returns HTTP 422. Normal authentication and session CSRF protection apply. The Watchlist modal calls pairs sequentially so completed attempts and failures remain visible as progress.

---

## 31. Sector-Relative Momentum

Ranks each equity's trailing-window return against its sector x currency peers. See `assets/sector_relative_momentum.md` for the algorithm, cohort rules and storage.

### `GET /sector-relative-momentum`

HTML page (Reports menu). Table for the selected scope and window, with a Portfolio+Watchlist/Universe scope toggle and a 63/126 Sessions window toggle. Tickers that cannot be scored show the reason instead of numbers.

### `GET /api/sector-relative-momentum/results`

Query params: `scope` (`portfolio_watchlist` default, or `universe`), `window` (`63` default, or `126` trading sessions). Rate limit 20/minute. Returns the newest run's row per ticker for that window: scored rows first (largest `relative_return_pp` first), then unavailable ones. `portfolio_watchlist` lists every Portfolio and Watchlist ticker, including ones the newest run has no row for (`status: "not_computed"`); `universe` lists every row of the newest run. Invalid `scope` or `window` returns 422.

**Response**

```json
{
  "status": "success",
  "window": 63,
  "windows": [63, 126],
  "results": [
    {
      "ticker": "MSFT", "company_name": "Microsoft Corporation", "window_sessions": 63,
      "as_of_date": "2026-10-07", "window_start_date": "2026-07-09", "status": "ok", "status_label": "Scored",
      "sector": "Technology", "exchange": "NASDAQ", "currency": "USD", "cohort_currency": "USD", "cohort_size": 128, "peer_count": 127,
      "own_return": 0.142, "peer_return": 0.081, "relative_return_pp": 6.1,
      "rank": 14, "percentile": 89.8, "input_revision": "3f9a1c0b7d2e", "computed_at": "2026-10-07 19:20:03"
    },
    {
      "ticker": "SPY", "company_name": "SPDR S&P 500 ETF Trust", "window_sessions": 63,
      "as_of_date": "2026-10-07", "status": "not_equity", "status_label": "Not an equity (funds and ETFs are not ranked)",
      "sector": "Fund", "exchange": "NYSE/AMEX", "currency": "USD", "cohort_currency": "USD", "rank": null, "relative_return_pp": null
    }
  ]
}
```

`status` is `ok` or one of `no_metadata`, `not_equity`, `no_sector`, `no_currency`, `no_history`, `insufficient_history`, `unadjusted_split`, `small_cohort` (fewer than 5 comparable peers; `peer_count` shows how many there were) or `not_computed`. Unavailable rows carry no return, rank or percentile. `currency` is the instrument's own quote currency from `stock_signals` (`GBp` stays pence); `cohort_currency` is the stored cohort key, where `GBp`, `GBX` and `GBP` share the `GBP` group; `exchange` is the label every report shows (`NASDAQ`, `NYSE/AMEX`, `LSE`, ...). Company name, currency and exchange come from `reports.reports_engine.get_listing_labels()`.

### `POST /api/sector-relative-momentum/run`

Triggers a ranking run in the background (the same work the scheduled `sector_relative_momentum_job` does). Rate limit 4/minute. Returns `{"status": "success", "message": "Sector-Relative Momentum run triggered."}` immediately; results appear in `GET /api/sector-relative-momentum/results` once the run finishes.

---

## 32. Strategy Backtester

Replays allocation rules over cached daily prices with next-close execution, explicit cash, trading costs and weight drift. See `assets/strategy_backtester.md` for the rules and storage. All endpoints require a session; POST and DELETE are CSRF-protected like every other mutating route. Router: `api/routes_backtester.py`.

### `GET /strategy-backtester`

HTML page (Tools menu).

### `GET /api/strategy-backtester/meta`

Rate limit 30/minute. Returns the page's static options: `strategies` (`id`, `label`, `description`, `steps` — the ordered explanation templates with `{n}`, `{each_pct}`, `{period}`, `{lookback}`, `{band_pp}`, `{max_weight_pct}` and `{cash_reserve_pct}` placeholders the pages fill from their live settings, `schedule`, `needs_current_weights`, `in_optimizer` — `false` only for `max_sharpe`, which the Portfolio Optimizer does not offer), `cadences`, `defaults` (cadence, lookback, initial capital, cost preset, cash rate, band, Weight Cap, Cash Reserve, history, `stamp_duty`, `fx_fee_plan`), `cost_presets` (`none` / `low` / `typical`, each with `commission_bps`, `spread_bps`, `slippage_bps`), `stamp_duty_bps` (50), `fx_fee_plans` (`standard` 59 bps, `basic` 99 bps, `none` 0, each with `label` and `bps`), `default_benchmarks` (`GBP` -> `SWDA.L`, `USD` -> `SPY`), `base_currency` (config `BASE_CURRENCY`, the target of a converted run) and `limits` (`max_tickers` 40, `min_tickers` 2, `max_saved_runs` 20, `min_test_sessions` 30, `extended_period` `5y`).

### `GET /api/strategy-backtester/accounts`

Rate limit 10/minute. Same account-tile list and total as `GET /api/portfolio-optimizer/accounts` (shared `accounts.accounts_engine.list_scope_accounts_with_values()`).

### `GET /api/strategy-backtester/candidates`

Query param `account_id` (default `all`). Rate limit 10/minute. The Portfolio Optimizer's candidate list (held tickers with `current_weight`, then Watchlist-only tickers) plus, per candidate, `currency` (bucket: pence and pounds are `GBP`; `null` when unknown) and `history` (`standard` and `extended` coverage as `{start, end, sessions}`, `extended_usable`, and `state` of an extended download: `preparing` / `ready` / `failed` / null) and `stamp_duty` (`{charged, assumed, reason, answer}`: whether buying it is charged, whether that is an assumption, why, and the user's stored answer or null, from stored data only; rules in `assets/strategy_backtester.md` §3). `currencies` lists each bucket with its `held` and `watchlist` counts, most-held first. Reads caches only; never blocks on a download.

### `GET /api/strategy-backtester/history-status`

Query param `tickers` (comma-separated, at most 40 are read). Rate limit 30/minute. `tickers`: `{standard, extended, extended_usable, state}` per ticker, cache-only.

### `POST /api/strategy-backtester/prepare-history`

Rate limit 6/minute. Body `{"tickers": ["VWRL.L", "SWDA.L"], "convert_currency": false}` (1 to 41 symbols; `convert_currency` defaults to false and, when true, also downloads the `{currency}{BASE}=X` rate history for every non-base currency among the tickers). Starts a background download of about 5 years of daily data into the separate extended cache (`data/backtest_history/`) through the shared cache-refresh coordinator. Returns `{"status": "success", "message": ..., "tickers": [...]}` immediately, or `{"status": "error", "message": ...}` when no fetchable ticker was given, too many were given, a recent attempt failed (retry back-off) or the background queue is full. Progress is visible through `history-status`.

### `GET /api/strategy-backtester/stamp-duty`

Query param `ticker` (required, at most 20 characters). Rate limit 30/minute. Returns `{"status": "success", "stamp_duty": {charged, assumed, reason, answer}}` for one ticker; the page uses it for a typed benchmark. Where the stored data cannot settle the duty, it may ask Yahoo for the quote type and country. An invalid ticker returns `422`. A ticker not listed in London is reported as not charged.

### `POST /api/strategy-backtester/stamp-duty`

Rate limit 60/minute. Body `{"ticker": "ABC.L", "charged": true}`: stores the user's answer to whether buying the share is charged stamp duty; `charged` is required, and `null` forgets the answer. Returns `{"status": "success", "stamp_duty": {charged, assumed, reason, answer}}` with the resulting status. An invalid ticker returns `422`; during a restore the request is refused with `409`. A ticker not listed in London is reported as not charged whatever the answer.

### `POST /api/strategy-backtester/run`

Rate limit 10/minute. Validates and queues a run; the computation continues in the background.

| Field | Type | Default | Description |
|---|---|---|---|
| `account_id` | string | `"all"` | Scope for held weights |
| `include_tickers` | array of strings | `[]` | Checked candidates; at most 40 |
| `currency` | string | null | Currency bucket to keep when the tickers span several |
| `convert_currency` | bool | false | Convert every ticker (and the benchmark) to `BASE_CURRENCY` with each day's FX close instead of requiring one currency; `currency` is ignored |
| `strategies` | array of ids | required (1-7) | `buy_hold_ew`, `rebalanced_ew`, `current_weights`, `inverse_vol`, `tolerance_band`, `min_variance`, `max_sharpe` |
| `cadence` | `"monthly"` \| `"quarterly"` \| `"annual"` | `"quarterly"` | |
| `lookback` | int 20-756 | 252 | Training Lookback in sessions |
| `initial_capital` | float > 0 | 10000 | |
| `cost_preset` | `"none"` \| `"low"` \| `"typical"` \| `"custom"` | `"typical"` | `custom` uses the three bps fields below |
| `commission_bps`, `spread_bps`, `slippage_bps` | float 0-500 | 0 | Per side; used only with `custom` |
| `stamp_duty` | bool | true | Charge 0.5% UK stamp duty on purchases; ignored with cost preset `none` |
| `fx_fee_plan` | `"standard"` \| `"basic"` \| `"none"` \| `"custom"` | `"standard"` | FX fee on buys and sells of tickers not quoted in `BASE_CURRENCY`; ignored with cost preset `none` |
| `fx_fee_bps` | float 0-500 | 0 | Used only with `fx_fee_plan` `custom` |
| `cash_rate` | float -0.05 to 0.25 | 0 | Yearly return on cash (decimal) |
| `band_pp` | float (0, 50] | 5 | Tolerance Band in percentage points |
| `max_weight` | float (0, 1] | 0.20 | Weight Cap for the two rolling optimizer strategies |
| `cash_reserve` | float [0, 1) | 0 | Cash Reserve for the two rolling optimizer strategies |
| `benchmark` | string | `"auto"` | Symbol, `auto` (default by currency) or `none`; must be in the basket's currency unless `convert_currency` is true |
| `history` | `"standard"` \| `"extended"` | `"standard"` | `extended` uses the prepared long history where it is current |

Out-of-range values return 422. A request that fails the basket rules (fewer than 2 tickers, mixed or unknown currency, benchmark in another currency, every strategy skipped) returns `{"status": "error", "message": ...}` with HTTP 200 and creates no run. Success returns `{"status": "success", "run_id": "<12 hex chars>"}`.

### `GET /api/strategy-backtester/runs`

Rate limit 30/minute. Newest first: `id`, `state`, `created_at` (local time), `error`, `basket` (label), `currency`, `tickers`, `strategies`, `period` (`start`, `end`, `sessions`) and `incomplete`.

### `GET /api/strategy-backtester/runs/{run_id}`

Rate limit 60/minute; `run_id` must be 12 lowercase hex characters (otherwise 422). Returns `run` (`id`, `state`, `created_at`, `finished_at`, `error`, immutable `config`, `basket`, and `inputs` with the per-ticker sources and the SHA-256 `digest`) and, when the state is `completed`, `result`:

```json
{
  "dates": ["2026-01-02", "..."],
  "period": {"start": "2026-01-02", "end": "2026-10-07", "sessions": 190},
  "shared_window": {"start": "2024-10-08", "end": "2026-10-07", "sessions": 500},
  "warnings": ["The tested period is only 190 sessions, less than a year. CAGR, Sharpe, Sortino and Return / Worst Fall scale that short record up to a full year, so they can be far too high or too low."], "issues": [], "issues_total": 0, "incomplete": false,
  "strategies": [
    {"id": "rebalanced_ew", "label": "Rebalanced Equal Weight", "available": true,
     "summary": {"final_value": 10412.3, "total_return": 0.0412, "gross_total_return": 0.0436,
                 "annualized_return": 0.0531, "volatility": 0.121, "sharpe_ratio": 0.12,
                 "costs_total": 24.1, "cost_commission": 9.64, "cost_spread": 9.64, "cost_slippage": 4.82, "cost_stamp_duty": 0.0, "cost_fx_fee": 0.0, "trade_count": 14, "turnover_per_year": 0.31, "average_exposure": 1.0,
                 "metrics": {"risk_adjusted_ratios": {}, "drawdown_analytics": {"max_drawdown": -0.081}}},
     "equity": [], "drawdown": [], "cash_fraction": [],
     "decisions": [{"decision_date": "2026-03-31", "decided_at_utc": "2026-03-31 15:30:00", "executed_date": "2026-04-01",
                    "executed_at_utc": "2026-04-01 15:30:00", "status": "executed", "reason": "Scheduled rebalance to equal weight",
                    "target": {"VWRL.L": 0.5, "IGLT.L": 0.5}, "cash_weight": 0.0}],
     "transactions": [], "transactions_total": 14},
    {"id": "min_variance", "label": "Rolling Steadiest Mix (Min-Variance)", "available": false, "reason": "..."}
  ],
  "benchmark": {"label": "SWDA.L", "summary": {}, "equity": [], "drawdown": []}
}
```

Each summary's ratios are derived from the stored equity series when the run is read. `warnings` includes a short-period warning when the tested period is under a year, a warning naming the tickers for which stamp duty is assumed (the benchmark marked as such), and, for a run with config version 1, a warning that it charges no UK stamp duty or FX fee. Series are aligned to `dates`. `transactions` are capped at 500 per strategy (`transactions_total` is the full count); each carries `commission`, `spread`, `slippage`, `stamp_duty` and `fx_fee` amounts. Decision `status` is `executed`, `held` (a later decision that kept the holdings, with the reason), `superseded`, `not_executed` or `pending`. Unknown or unfinished runs return `{"status": "error", "message": "Run not found."}`; a `queued` or `running` run returns `run` with `result: null`.

### `GET /api/strategy-backtester/runs/{run_id}/allocations`

Query param `strategy` (strategy id). Rate limit 60/minute. `dates`, `weights` (ticker -> share of the portfolio per date) and `cash` (share held as cash), read from the saved Parquet file. Unknown run or strategy returns an error body.

### `DELETE /api/strategy-backtester/runs/{run_id}`

Rate limit 20/minute. Deletes a finished run and its files. A queued or running run cannot be deleted.

---

## 33. MCP Server

A read-only Model Context Protocol endpoint for AI assistants such as Claude Code and Claude Desktop. It is not under `/api`, does not use the `{ "status": ... }` response convention (it speaks JSON-RPC 2.0) and is **not** part of the **API key scope** table: it has its own credential. Set-up, tools, the investment policy (the `get_investment_policy` tool, or the `policy://investment-policy` resource read with `resources/read`), the skills (`skills/list`, `skills/get`) and the response envelope are in `assets/mcp_integration.md`. Code: the `mcp_server/` package.

### `POST /mcp`

Streamable HTTP transport, stateless JSON mode. Send one JSON-RPC request per call (`initialize`, `tools/list`, `tools/call`, ...) with `Content-Type: application/json` and `Accept: application/json, text/event-stream`; the reply is one JSON body.

**Authentication.** `Authorization: Bearer <key>`, where the key is one of the named MCP keys created in Settings → MCP Server → Local/LAN Access (stored as hashes in `mcp_api_keys`). `auth_middleware` (`main.py`) checks it for `/mcp` and `/mcp/*` only, in constant time, before any other check.

| Request | Status |
|---|---|
| Valid Bearer key | handled by the SDK (`200`, or the SDK's own `400`/`421`/`403` for a bad Content-Type, Host or Origin) |
| `Host` other than `MCP_PUBLIC_HOST` with Local/LAN Access disabled in Settings (`MCP_LAN_ENABLED` false, the default) | `503 {"detail": "MCP Local/LAN Access is disabled"}`, checked before the key, so the reply does not depend on what was sent; not audited. The public host is not affected |
| No MCP key exists yet (fail closed), no `Authorization`, another scheme, or a wrong key | `401 {"detail": "Invalid or missing MCP key"}` with `WWW-Authenticate: Bearer` |
| Any `X-API-Key` header (the Home Assistant key), with or without a Bearer key | `403 {"detail": "The API key cannot be used on this route"}` |
| A session cookie alone | `401` (a cookie does not authenticate `/mcp`) |
| 5 wrong credentials (`401`/`403` above; on `MCP_PUBLIC_HOST` a request with no `Authorization` and no `X-API-Key` header is the OAuth discovery probe and is not counted) from one client address within 60 s | that address is locked out for 5 minutes: every request from it, a valid key included, is `429 {"detail": "Too many wrong MCP credentials from this address"}` with `Retry-After`. Separate from the dashboard login lockout |
| A valid key over 120 calls in a rolling minute, or with 8 calls running and 32 waiting | `429 {"detail": "Too many MCP requests for this key"}` with `Retry-After` (seconds); other keys are unaffected |
| A call that waited 20 seconds for one of the 8 running slots of its key | `tools/call`: `200` with an error tool result that says it was not run and must be called again; any other method: the `429` above (`subscriptions/listen` does not wait: it gets the `429` at once) |
| A body over 64 KiB | `413 {"detail": "The request body is too large"}` |
| `Host` equal to `MCP_PUBLIC_HOST` (empty by default, so no host is affected) | `PublicHostGuard`, ahead of every row above: with `MCP_REMOTE_ENABLED` off, or for any method and path outside the eight public routes, `404` with an empty body; for `/mcp` from an address outside `MCP_REMOTE_ALLOWED_CIDRS`, `403` with an empty body; otherwise the request continues to the rows above (`assets/mcp_integration.md`, **Public hostname guard**) |
| `Host` equal to `MCP_PUBLIC_HOST`, passing the guard | The credential is an OAuth access token (`Authorization: Bearer mcpat_...`), not a named key; a key, `X-API-Key`, a refresh token or an expired or revoked token gets one `401 {"detail": "Invalid or missing access token"}` with `WWW-Authenticate: Bearer resource_metadata="https://<host>/.well-known/oauth-protected-resource/mcp", scope="mcp:read"`. An OAuth token on any other host is the ordinary `401` above |
| A Bearer MCP key on any route other than `/mcp` | ignored: the route's normal authentication applies (`302` to `/login` for a pages and `/api/*` call without a session) |

`GET`, `DELETE` and every other method on `/mcp` answer `401` without the key and `405` with `Allow: POST` with it. `/mcp/` answers `307` to `/mcp` once authenticated; any other `/mcp/*` path is `404`. The request body is limited to 64 KiB (`MCP_REQUEST_MAX_BYTES`). Each request is recorded in `mcp_audit_log` (`assets/mcp_integration.md`, **Audit log**).

### OAuth routes (public host only)

Served only for `Host: <MCP_PUBLIC_HOST>` (`404` with an empty body on any other host and on the public host while `MCP_REMOTE_ENABLED` is off, session and CSRF checks not applied: they authenticate themselves). Not under `/api`, not in the API key scope table. Design and behaviour: `assets/mcp_integration.md`, **OAuth authorization server**. No route sets CORS headers.

| Route | Request | Success | Failure |
|---|---|---|---|
| `GET /.well-known/oauth-protected-resource/mcp` | none | `200` JSON `resource`, `authorization_servers`, `scopes_supported`, `bearer_methods_supported` | |
| `GET /.well-known/oauth-authorization-server` | none | `200` RFC 8414 JSON (no `registration_endpoint`; `code_challenge_methods_supported ["S256"]`) | |
| `GET /oauth/authorize` | query: `client_id`, `redirect_uri`, `response_type=code`, `code_challenge`, `code_challenge_method=S256`, `state`, `scope`, `resource` | `302` to `/oauth/approve` and an `mcp_oauth_binding` cookie | `403` plain text while no pairing window is open (nothing written); `400` JSON for an unknown client, a redirect URI that is not exactly `https://claude.ai/api/mcp/auth_callback` or a repeated/over-long parameter; `302` to the redirect URI with `error`, `error_description`, `state`, `iss` for a missing `state` (no `state` echoed), a bad `response_type`, PKCE, `scope` or `resource`; `429` with `Retry-After` past 5 pending or 10 per hour |
| `GET /oauth/approve` | none | `200` HTML waiting page (`Cache-Control: no-store`), self-contained: its CSS and JS are inlined, it loads nothing from `/static`, and it contains no code or secret | |
| `GET /oauth/approve-status` | the `mcp_oauth_binding` cookie | `200` JSON `{"state": "pending", "code": "K7P2QX"}`, `{"state": "approved", "redirect": "https://claude.ai/api/mcp/auth_callback?code=...&state=...&iss=..."}` (once; the authorization code is minted by this call), `{"state": "denied"}`, `{"state": "expired"}`, `{"state": "done"}` (already handed over) or `{"state": "unknown"}` (no or unrecognised cookie); `Cache-Control: no-store`. Not written to `mcp_audit_log` | |
| `POST /oauth/token` | `application/x-www-form-urlencoded`, at most 8 KiB; client authentication by `Authorization: Basic` or `client_id` + `client_secret` in the body; `grant_type=authorization_code` with `code`, `redirect_uri`, `code_verifier`, optional `resource`, or `grant_type=refresh_token` with `refresh_token`, optional `scope`, `resource` | `200` JSON `access_token`, `token_type`, `expires_in` (the life saved under Settings → MCP Server → Access Token Life, 900 seconds by default, or 28800 while the Long Tokens for 8 Hours extension runs; shortened to the grant's end), `refresh_token`, `scope`; `Cache-Control: no-store` | `401 invalid_client` (one message for every client failure); `400` `invalid_request`, `unsupported_grant_type`, `invalid_grant` (code or refresh failures), `invalid_scope`, `invalid_target`; `413` for an oversized body; `429` with `Retry-After` for an address in the lockout |
| `POST /oauth/revoke` | form: client authentication as above and `token` | `200` with an empty body, also for an unknown token | `401 invalid_client`, `400 invalid_request`, `429` |

Errors are JSON `{"error": "...", "error_description": "..."}` and never echo the request. Each call writes one `mcp_audit_log` row (rows without a credential are capped per minute; see `assets/mcp_integration.md`).

Tools are read-only (`readOnlyHint`). An unexpected tool failure answers `isError: true` with the fixed text `Error executing tool <name>`; the exception text is logged, never returned. An anticipated failure (an unknown `account`, an empty X-ray scope) keeps a curated message after the same prefix.

Current tools: `get_accounts`, `get_holdings`, `get_xray`, `get_heat_index`, `get_market_regime`, `get_ticker_snapshot`, `get_alerts`, `get_news`, `get_article`, `get_calendar`, `get_market_report`, `screen_universe`, `find_candidates`, `get_watchlist`, `pretrade_check` (see `assets/mcp_integration.md`). Every tool result carries the envelope `as_of`, `age_seconds`, `market_state`, `base_currency`, `units`, `stale`, `missing`, `data`. Current prompts (`prompts/list`, `prompts/get`): `review_portfolio`, `pre_trade_review`, `whats_coming_up`, `deploy_cash`, `diversify_account`, `suggest_watchlist_additions` and `lower_heat_index`, which return one text message that names the resource and tools to use, and eight AI-prompt modes (`devils_advocate`, `risk_reward_audit`, `quantamental_deep_dive`, `earnings_strategy`, `regime_plain_english_briefing`, `regime_what_happens_next`, `regime_how_should_i_position`, `regime_red_flags_check`) that return the text of the Stock Detail and Market Regime copy buttons. Prompts use the same credential as the tools (see `assets/mcp_integration.md`).

---

*Quantamental Dashboard*
