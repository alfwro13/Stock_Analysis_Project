# **🌐 Freetrade Investment Universe Ingestion & Filtering Engine**

The Quantamental Web Terminal features an automated, configuration-driven Ingestion, Normalization, and Filtering Engine designed to synchronize and scrub local market intelligence against the official Freetrade Investment Universe catalog.

Because Freetrade restricts retail accounts to a curated universe of global assets, this integration prevents processing overhead, eliminates invalid tracking tokens, and ensures that automated background screeners, quantitative technical models, and options sandboxes only evaluate assets that are actively tradable on your broker account.

## **🧠 1\. The Multi-Tiered Ingestion Pipeline**

To maximize API efficiency and prevent downstream 404 errors, the engine has been optimized to exclusively process **US Equities, UK Equities (LSE), and UK Mutual Funds**, purposefully discarding unreliable European composite tickers.

The system executes this through a streamlined resolution architecture:

\[Freetrade public sitemap.xml\]   
               │  
               ▼  
   \[Parse country + symbol per instrument\]  
               │  
               ▼  
         \[US Fast-Path Filter\] ───► (country US) ───► Pass raw symbol  
               │  
               ▼  
 \[Mutual Fund ISIN Resolution\] ───► GB symbols shaped like an ISIN, checked against Yahoo and flagged only on an exact match  
               │  
               ▼  
      \[UK Equities Mapping\]    ───► Appends standardized .L suffix to other GB symbols  
               │  
               ▼  
  \[EU and UK Fund Routing\]  ───► EU markets (AT, BE, DE, FI, FR, IT, NL, PT, SE) and UK fund ISINs go to freetrade\_listings for exact-match checks  
               │  
               ▼  
 \[Dynamic Blacklist Validation\] ───► Drops assets stored in data/freetrade\_blacklist.json  
               │  
               ▼  
\[Completeness Guard\] ───► Sitemap lists fewer covered instruments than 80% of the flagged count: run fails, nothing changes  
               │  
               ▼  
\[Atomic Flag Reset & Bulk SQLite Ingest\] ───► Sets is\_freetrade on market\_universe

### **Ingestion Stages Deep-Dive**

1. **Stream Extraction:** The engine downloads Freetrade's public sitemap (`https://web.freetrade.io/sitemap.xml`), which lists a country and a symbol for every instrument. It sets `is_freetrade` only; instrument names, subtitles and KIID links come from Freetrade Data Enrichment (section 7).  
2. **US Fast-Path Bypass:** US instruments do not suffer from internal naming layout variances. The engine maps internal dots (.) to hyphens (-) and passes them directly to the database layer as US Equities.  
3. **Mutual Fund ISIN Resolution:** UK Mutual Funds have no ticker on the sitemap; a GB symbol shaped like an ISIN (International Securities Identification Number) is kept as an entry in `freetrade_listings` (country `GB`, symbol = the ISIN) with the same status machine as the EU instruments. The sync checks up to `constants.FREETRADE_FUND_CHECKS_PER_RUN` (300) pending funds per run, paced. A fund resolves only when Yahoo's ISIN search lists exactly one LSE `.L` symbol and that symbol's quote shows a price, the exchange LSE and sterling as currency (e.g. GB00BP9QDL57 to 0P0001SMTP.L); otherwise it becomes `unresolved` and is never retried automatically. An unresolved fund can be mapped by hand with a `.L` ticker in Settings. A failed Yahoo call leaves the fund `pending`. Tickers from `data/isin_ticker_cache.json` only seed these entries and stay pending until checked.
4. **UK Equities Standardization:** Other GB instruments are London Stock Exchange equities (LSE) and get the Yahoo Finance .L suffix; a share-class dot becomes a hyphen exactly as for US symbols (Freetrade's `BT.A` resolves to `BT-A.L`, the symbol the index scrape and LSE scraper already write).  
5. **EU Instruments:** The sitemap's instruments from FR, DE, IT, FI, NL, BE, AT, PT and SE are kept as entries in `freetrade_listings` (status `pending`) instead of being flagged from their symbol. Freetrade Data Enrichment resolves them (section 7); the sync flags nothing for them itself. An entry from any other country that is neither US, GB nor one of these is skipped, and the run logs a warning naming those countries.  
6. **Completeness Guard:** If the sitemap lists fewer covered instruments than `constants.FREETRADE_SITEMAP_MIN_SHARE` (80%) of the currently flagged count, the run fails with an error and changes nothing, so a truncated or changed sitemap cannot wipe the flags.  
7. **Schedule:** The scheduled Freetrade Broker Integration job follows the Frequency setting (Mon-Fri, Weekends Only or Every Day).

## **⚙️ 2\. Centralized Configuration Mappings (config.py)**

All asset routing rules, tracking formats, and allowed exchanges reside natively in config.py under the FREETRADE\_MAPPINGS schema. By keeping this dictionary intentionally small, we act as a rigid gatekeeper for data quality.

### **Ingestion Map Schema**

"FREETRADE\_MAPPINGS": {  
    "US\_MICS": \["XNAS", "XNYS", "ARCX", "BATS", "PINK"\],  
    "EXCHANGES": {  
        "XLON": {"yf\_suffix": ".L", "ui\_name": "LSE"},  
        "MUTUAL\_FUND\_EXCHANGE": {"yf\_suffix": ".L", "ui\_name": "UK Mutual Fund"}  
    }  
}

The sitemap carries a country, not an exchange code: US maps to the US exchange (US Equities) and GB to XLON (LSE) or MUTUAL\_FUND\_EXCHANGE.

### **Scheduler Keys**

`SCHEDULING.FREETRADE_SYNC` holds the schedule (`ENABLED`, `FREQUENCY`, `TIME`) plus `ENRICH_ENABLED` (bool, default `true`) and `BATCH_SIZE` (int, default 300) for Freetrade Data Enrichment. Settings saves the `sat,sun` frequency for Weekends Only.

### **Strict Country Circuit Breaker Rule**

Sitemap entries from FR, DE, IT, FI, NL, BE, AT, PT and SE become EU entries awaiting an exact match (section 7). An entry from any other country that is neither US nor GB is skipped, and the run logs a warning naming those countries so a newly added Freetrade market is noticed.

## **🛡️ 3\. The Automated Blacklist Architecture**

Even within the covered US, UK and EU markets, some newly listed assets or niche funds might not immediately populate on Yahoo Finance.

To eliminate data dead-weight and prevent loop locking, the platform runs a self-healing, automated **Blacklist Architecture** linking the profile\_engine.py and freetrade\_engine.py modules:

\[profile\_engine.py\] ───► 5th consecutive Empty Identity Payload   
                               │  
                               ▼  
            \[Append Ticker to data/freetrade\_blacklist.json\]  
                               │  
                               ▼  
            \[Execute Broad SQL Cascade Purge on analysis.db\]  
                               │  
                               ▼  
\[freetrade\_engine.py\] ───► Next Sync reads JSON ───► Filters out matching rows

### **The Ingestion Loop Breaker**

When profile\_engine.py executes its rolling audit metadata harvest, it evaluates the upstream payload. The engine utilizes a **softened verification check** designed specifically to accommodate Mutual Funds (which often return extremely sparse metadata). If an asset returns no recognizable tracking identity (shortName, longName, or symbol), the engine records an **empty-call strike** (`profile_empty_strikes`) and logs `Empty call strike N/5 for <ticker>` to `app.log`. The ticker stays queued for the next run, and only the 5th consecutive empty answer fires the system-wide cleaning routine below. A valid profile resets the count; a failed Yahoo call (rate limit, timeout, server error) is neither a strike nor a reset, so a transient outage cannot blacklist a live ticker.

1. **Blacklist Registration:** On the 5th strike the ticker is appended to data/freetrade\_blacklist.json and its strike row is removed. A ticker is taken off again only manually: **Settings → Core System & Currencies → Freetrade Blacklist** lists the entries and removes the ones you enter. Removal edits the file only; the ticker returns on the next universe scrape or nightly pipeline run.  
2. **Database Cascade Purge:** To remove the corrupted rows that slow down processing, the engine runs a broad SQL purge, deleting that specific ticker across all master relational database tables:  
   DELETE FROM market\_universe WHERE ticker \= ?;  
   DELETE FROM asset\_profiles WHERE ticker \= ?;  
   DELETE FROM stock\_signals WHERE ticker \= ?;  
   DELETE FROM quant\_signals WHERE ticker \= ?;

3. **Leftover File Purge and Daily Sweep:** The ticker's `data/historical/{ticker}.parquet` and `data/fundamentals/{ticker}.json` are deleted as well, because the nightly quant scan seeds a `stock_signals` row from a stored history file (`assets/markets_page.md` lists the files it skips) and would otherwise re-create the ticker's row each night. The same purge runs again at the start of every profiler run for blacklisted tickers that other writers re-created. Held, watched, ever-traded (Buy/Sell ledger) and Markets-registry tickers are never swept or file-purged; their valuation history and pages still read them. The daily history of a ticker held in `ml_score_log` or `price_range_log` is moved to `data/delisted_history/` instead of being deleted, because the later tests on those tables need the prices of delisted shares.

4. **Upstream Ingestion Veto:** The next time freetrade\_engine.py runs a background sync, it loads data/freetrade\_blacklist.json directly into a high-speed memory set(). As it iterates through the broker rows, any resolved ticker matching the blacklist is **vetoed and discarded instantly**, ensuring it can never pollute your local system data layers again.

### **The Universe-History Strike**

A ticker can have a valid profile and still never return a price: the nightly Quantamental Analysis Engine's universe-history step (over every scored ticker in the Quant Scan scope, which holds only Freetrade listings while Freetrade Only Mode is on, outside the nightly Portfolio/Watchlist/Accounts/Markets set; run after the pipeline's other work and followed only by the fundamentals refresh and the Quant Scan of its own pool) finds no bar for it on any night. The step counts that as a **history strike** (`profile_empty_strikes.history_strikes`), separate from the profiler's strike, and runs the same blacklist and purge on the 5th counted night (`record_universe_history_night()`, WARNING line `Blacklisted and purged N universe ticker(s) ...`). yfinance logs a rate-limited ticker as `possibly delisted; no price data found`, so the count is guarded: a night counts only when Yahoo's rate-limit breaker did not trip during the step and the step wrote at least 99% of its pool; any other night neither adds nor clears a strike. At most one strike is added per UTC day, and a counted night on which the ticker is not among the unwritten ones (a bar was written, or it left the pool) resets its count, so the strikes stay consecutive. Held, watched, ever-traded and Markets-registry tickers are never struck. A ticker left unwritten because Yahoo's prices are impossible (0 or less), including an impossible repaired answer whose download without repair fails or is empty, is not struck either: a counted night resets its count, and the step reports it (see `system_architecture.md`).

## **💻 4\. Command Line Diagnostics & Isolated Testing**

The Freetrade Sync Engine includes an advanced Command Line Interface (CLI) configuration. This allows system administrators to test symbol resolution mappings and audit specific exchanges line-by-line without purging operational database tables.

### **CLI Parameter Options**

* \--country: Explicitly limits ingestion parsing to a single sitemap country (e.g., GB, US).  
* \--limit: Caps the total entry count to an exact number for rapid execution and manual trace analysis.  
* \--enrich N: After the sync, enriches up to N due instruments (section 7).

### **Useful Diagnostic Commands**

* **Audit UK Ingestion:**  
  python freetrade\_engine.py \--country GB \--limit 10

* **Check US Equities Parsing Pipeline:**  
  python freetrade\_engine.py \--country US \--limit 20

*Note: Using \--country or \--limit flags automatically shifts the engine into Safe Ingestion Mode. The bulk flag reset (clearing is\_freetrade on all rows before the flags are set again) is bypassed, and rows are cleanly updated/inserted individually.*

## **📊 5\. Web UI Integration & Preferences**

Once integrated and compiled, the Freetrade relational tracking records are utilized across the entire web interface application layer to optimize layout visibility:

### **The Global Filter Toggles**

Under the **⚙️ Settings** tab, enabling the FREETRADE\_ONLY\_MODE setting injects a master constraint across your local screeners and tools. Any asset existing in your offline database that does not have an active matching is\_freetrade \= 1 flag inside the market\_universe index table is stripped out of sight. This keeps your interface clean and focused entirely on assets you can realistically buy.

### **Watchlist Compatibility Badging**

If you disable FREETRADE\_ONLY\_MODE but retain Freetrade indicators, the dashboard actively double-checks your tracking boundaries. If you manually track an exotic stock or complex option derivative via your Ghostfolio account that Freetrade's order routing system cannot trade, the **👀 Watchlist** page flags the row with a clear, warning-red **"Not on Freetrade"** badge directly below the company asset name.

### **Funds vs. Equities Segmenting**

Freetrade includes hundreds of diversified instruments. The **🌐 Market Screener** page utilizes the database quote\_type fields to provide an explicit interface layout separation. Clicking **"View Funds & ETFs"** dynamically re-renders your screeners to display asset expense ratios and attaches a live link routing directly to Freetrade's official Key Investor Information Documents (KIIDs) for immediate fundamental research.

## **🔄 6\. The Recovery and Execution Sequence**

To completely purge legacy data corruption, re-index your broker catalog, and run the automated blacklist profiler end-to-end, execute this sequence inside your virtual environment:

1. **Sanitize the Database Layout:** Run the broad database cleaner to strip historical orphans:  
   python clean\_db.py

2. **Execute Ingestion Inbound Processing:** Run the master Freetrade sync using the configuration schema:  
   python freetrade\_engine.py

3. **Execute the Rolling Profile Audit:** Re-run the profile audit script. The system will harvest valid metadata entries seamlessly, and automatically blacklist any asset that returns a missing payload on 5 consecutive runs:  
   python profile\_engine.py  

## **🔎 7\. Freetrade Data Enrichment**

Freetrade Data Enrichment is an optional step of the Freetrade Broker Integration, switched on with **Settings → Market Universe Pipeline → Freetrade Broker Integration → Enable Freetrade Data Enrichment** (`SCHEDULING.FREETRADE_SYNC.ENRICH_ENABLED`, default on). After each sync it fetches the public Freetrade page of each due instrument (`https://web.freetrade.io/universe/<CC>/<symbol>`) and reads name, subtitle, KIID link, ISIN and asset class (Equity, ETF or Fund, stored as `quote_type`) from the instrument record embedded in the page.

* **Pace:** one instrument at a time, 20-40 seconds apart (`FREETRADE_ENRICH_PAUSE_SECONDS`), up to Batch Size (`SCHEDULING.FREETRADE_SYNC.BATCH_SIZE`, default 300) per run.  
* **Background thread:** the run uses its own untracked thread, neither listed in Active Jobs nor counted as a running job, so it never holds back Restart or the git-pull auto-restart. A restart stops it and the next run carries on.  
* **Queue:** Portfolio and Watchlist tickers first, then never-enriched instruments, then the oldest. An instrument is due when it was never enriched or was enriched more than 90 days ago (`FREETRADE_ENRICH_REFRESH_DAYS`). When `db.schema.migrate_db()` adds the `freetrade_enriched_at` column it stamps every row already flagged `is_freetrade`, so their stored name, subtitle and KIID link count as enriched and fall due 90 days later.  
* **Early stop:** HTTP 403 or 429, or 5 consecutive failed pages (`FREETRADE_ENRICH_MAX_FAILURES`), end the run and send a Warning notification. A page without an instrument record counts as a failed page, so a changed page layout stops the run.  
* **Missing pages:** a page answering 404, or carrying no instrument record, is stamped (`market_universe.freetrade_page_missing_at`, `freetrade_listings.page_missing_at`) and not fetched again for `FREETRADE_PAGE_MISSING_RETRY_DAYS` (7) days. The stamp clears on the next good read.  
* **Writes:** `company_name` only when empty; `freetrade_url` (KIID link), `isin`, subtitle and `quote_type` from Freetrade; `freetrade_enriched_at` records the UTC time (`NULL` = never enriched).  
* **Settings panel:** tiles (Eligible, Enriched, Stale (>90d), Pending Now, Page Missing, EU/Fund Pending, EU/Fund Mapped, EU/Fund Unresolved) plus status lines, like the Fundamentals Data Profiler, and a **Run Enrichment Now** button (`POST /api/trigger-freetrade-enrichment`; `GET /api/universe/freetrade-enrichment-status`). A manual run is refused while a run or the Freetrade sync is going.  
* **Workflow Monitor:** shown as a non-job node, Freetrade Data Enrichment.

### **EU instruments**

The EU instruments of the sitemap (FR, DE, IT, FI, NL, BE, AT, PT, SE) are entries in `freetrade_listings` (`country`, `symbol` primary key; `status` `pending`, `resolved`, `unresolved` or `manual`). Enrichment fetches each pending entry's Freetrade page after the Portfolio and Watchlist instruments and before the rest of the queue, and flags it only on an exact match. Nothing is guessed from symbol strings or names.

* **Page facts:** the page's ISIN, venue and currency. The venue is the page's exchange id, else the trailing venue letter of the sitemap symbol (`p`, `d`, `m`, `h`, `a`, `b`, `v`, `u`).  
* **Yahoo match:** Yahoo's ISIN search must list exactly one symbol on that venue's Yahoo exchange, and that symbol's Yahoo quote must confirm the exchange, the currency and a price.  
* **Venues:** Euronext Paris (`.PA`), Euronext Amsterdam (`.AS`), Euronext Brussels (`.BR`), Euronext Lisbon (`.LS`), Xetra (`.DE`), Borsa Italiana (`.MI`), Nasdaq Helsinki (`.HE`), Nasdaq Stockholm (`.ST`) and Wiener Börse (`.VI`). A flagged EU ticker carries one `market_universe.exchange` label per venue.  
* **No exact match:** the entry becomes `unresolved` with a reason and is never retried automatically. When Yahoo has no symbol on the venue Freetrade trades on (for example an instrument traded on Xetra that Yahoo lists only on Euronext Brussels), it stays unresolved. A failed Yahoo call leaves the entry `pending`.  
* **Manual mapping:** **Settings → Market Universe Pipeline → Freetrade Broker Integration → EU instruments and UK funds to map** lists unresolved and manual entries, UK funds included. The operator enters a Yahoo ticker that is on a covered EU venue (a `.L` ticker for a UK fund), has a Yahoo quote and matches the page currency (`POST /api/universe/freetrade-mapping`), which flags it and sets the status `manual`. Clearing a manual mapping returns the entry to automatic matching (for a UK fund, at the next Freetrade sync).  
* **Notification:** a run that leaves unresolved listings (EU instruments and UK funds) reports their number.  
* **Downstream:** the exchange hours and holiday calendars cover all nine suffixes (Paris, Amsterdam, Brussels and Lisbon share the Euronext bucket). The ML per-exchange label groups them by those buckets; an exchange with fewer than `ML_EXCHANGE_MIN_TICKERS` tickers is ranked against the whole date. The universe history step also fetches the flagged EU tickers.
