# Market Reports — Standalone Pages

Engine: `reports/reports_engine.py`
API endpoints: `GET /api/reports/*` (see `assets/api_reference.md` §7)
Scheduler job: none — every report is a live on-demand query

---

## 1. Overview

The 7 screener reports are standalone pages, each with its own guide-card tile on the Reports hub (`/reports`, `templates/reports.html`). `reports/reports_engine.py`, the `/api/reports/*` endpoints and the DB schema are shared by all of them; each report function is independent, with no shared state or cross-report dependency. A report function returns `[]` only when the screen has no matches; a failed query raises, so a caller can tell the two apart (the `/api/reports/*` routes answer `500` and the report page shows its error row; the MCP `get_market_report` tool returns an error result).

**Stale quant rows.** The Market Screener, every screener report and the MCP `screen_universe`, `find_candidates` and `get_market_report` tools (the last one except its `insider_buying` and `sector_performance` reports) leave out a ticker whose newest `quant_signals` row is more than `constants.REPORT_QUANT_MAX_AGE_TRADING_DAYS` (5) trading days old, counted with `time_engine.trading_days_since` (NYSE or the home exchange sessions). Quality Compounders and GARP Tenbaggers start from `stock_signals` fundamentals, so such a ticker stays in them with a null price, as a ticker Quant Scan never scored does; one whose `stock_signals` row itself was last written longer ago than that (the nightly run has stopped covering it, for example a stock Freetrade does not list while Freetrade Only Mode is on) is left out. The Quality Compounder and GARP Tenbagger tags on Portfolio, Watchlist and Stock Detail apply the same limit to the `stock_signals` row. The Quality on Sale, Mean Reversion Setup and Dividend Harvest tags apply it to the ticker's newest `quant_signals` row, and all three need that row to have a close price. Quant Scan stops scoring a ticker with fewer than `QUANT_SCAN_MIN_BARS` (100) daily bars or no new bars, so its last row is not current. The stored rows are kept for signal history and the ML backfill.

**Coverage of the quality reports.** Quality Compounders and Quality on Sale judge only stocks with fundamentals: most US stocks of the universe have none, because Yahoo Finance is not asked for them. Both pages, and the `criteria` text of the MCP `get_market_report`, say how many stocks are covered (`reports.reports_engine.fundamentals_coverage_sentence()`): of the current `stock_signals` equities, those with at least one of ROE, profit margin, debt to equity or trailing P/E. The count is over the whole report, before any scope.

**Rows without a price.** The Market Screener (and so the MCP `screen_universe` and `find_candidates` tools), Sector Trends and Dividend Harvest leave out a ticker whose newest `quant_signals` row has no close price. The NLP Market Sentiment Engine creates such a row for a ticker without a Quant Scan, such as a listing with fewer than 100 daily bars; Portfolio, Watchlist and Stock Detail show its sentiment.

**Unadjusted splits.** The floor below also leaves out a ticker whose newest scanned `quant_signals` row has `split_suspect` = 1: its history looks like a reverse split Yahoo never adjusted, so its RSI, MACD and 200-day average are artefacts.

**Liquidity floor.** Relative Strength Leaders and Mean Reversion (and so the MCP `get_market_report` reports `relative_strength_leaders` and `mean_reversion`) pass their rows through `db.helpers.apply_report_liquidity_floor()`: a ticker stays only if it is not a fund, its newest close is at least `REPORT_MIN_PRICE` (0.10), and its newest `REPORT_LIQUIDITY_WINDOW_ROWS` (20) `quant_signals` rows hold at least `REPORT_MIN_DISTINCT_CLOSES` (10) distinct closes and an average close times volume of at least `REPORT_MIN_AVG_VALUE_TRADED` (100,000). Price and value are compared in the ticker's major unit (LSE pence converted to pounds). A ticker with fewer than 20 rows or no volume is left out; a thin stock's RSI or a near-constant price is an artefact, not a tradable setup. The cut applies before the 500-row limit. The Mean Reversion Setup badge on Portfolio, Watchlist and Stock Detail applies the same floor (`db.helpers.report_liquid_tickers()`, computed once per page for all its tickers), so a stock the report hides is not tagged.

| Report | Route | Template | JS |
|---|---|---|---|
| Quality Compounders | `/quality-compounders` | `templates/quality_compounders.html` | `static/js/quality_compounders.js` |
| GARP Tenbaggers | `/garp-tenbaggers` | `templates/garp_tenbaggers.html` | `static/js/garp_tenbaggers.js` |
| Quality on Sale | `/quality-on-sale` | `templates/quality_on_sale.html` | `static/js/quality_on_sale.js` |
| Sector Trends | `/sector-trends` | `templates/sector_trends.html` | `static/js/sector_trends.js` |
| Relative Strength Leaders | `/relative-strength-leaders` | `templates/relative_strength_leaders.html` | `static/js/relative_strength_leaders.js` |
| Mean Reversion Screener | `/mean-reversion` | `templates/mean_reversion.html` | `static/js/mean_reversion.js` |
| Dividend Harvest | `/dividend-harvest` | `templates/dividend_harvest.html` | `static/js/dividend_harvest.js` |

The Sector Trends page links to the Sector & Industry Performance panel on the Markets page (`/markets#sector-performance`), which shows Finviz's sector and industry returns over all US-listed companies; the panel links back to Sector Trends.

## 1b. Insider Activity

A Reports menu page outside the seven screeners (`/insider-activity`, `templates/insider_activity.html`, `static/js/insider_activity.js`; engine `reports/insider_activity.py`, `JOB_GRAPH` entry `insider_activity_source`, a non-scheduled node that consumes `data_source_stores`, `portfolio` and `watchlist_items`). It lists the Finviz insider trades stored in `insider_transactions` (source `finviz`) from the Data Source Collector's market-wide lists (`assets/system_architecture.md`, Data Source Collector): ticker, insider, role, type, trade date, price, shares, value and a SEC Form 4 link. Filters: period (1 to 365 days, default 7), type (the types stored in the window) and minimum value. Portfolio and Watchlist tickers are marked. A **cluster buy** is `INSIDER_CLUSTER_MIN_INSIDERS` (2) or more distinct insiders buying the same ticker within `INSIDER_CLUSTER_DAYS` (7) days; it is counted over every stored buy, so a type or value filter does not hide part of a cluster. The page reads `GET /api/reports/insider-activity` and sends no alerts; Insider Trading Alerts (`alerts/insider_engine.py`) are unchanged.

Each page route in `pages/page_routes.py` renders its template with the `unread_count`/`config` context (Mean Reversion and Dividend Harvest still read their default filter values from `config.get('REPORTS_DEFAULTS', {})`).

## 2. Shared JS helpers

`formatCurrency()` and `showTableError()` (GBp-aware price formatting, DataTables AJAX error fallback) live in `static/js/utils.js`, because all 7 per-report JS files need them. `base.html` loads `utils.js` on every page, before the page's own script, so a report template must not add its own tag; any text from Yahoo, the Freetrade sheet or Wikipedia that a report script writes into a DataTables cell, an `<option>` or an `href` goes through `escapeHtml()` (DataTables: only for the `display` render type) or `new Option()`. `formatCurrency()` is the single front-end currency formatter, also used by the Stock Detail page's Risk-Based Position Sizing panel: fixed `en-US` `Intl.NumberFormat` (`$1,234.50`, `£1,234.50`, `CHF 1,234.50`), `GBp` pence divided by 100 and shown as GBP, `—` for a missing/non-numeric value, and a plain `1,234.50` when no currency code is given or `Intl` rejects the code (a malformed code is dropped, never echoed, so the result is safe in `innerHTML` and `textContent` alike). A third-party link that becomes an `href` (Yahoo's `website`, a news article `url`) must also be a web link: the News reader and the Market Screener's Freetrade KIID link call `safeHttpUrl()` (`utils.js`, returns `''` unless the value is an absolute `http(s)` URL; the KIID cell shows `N/A` when it is empty), and the Stock Detail Company Info card gets its value from `pages.page_helpers._load_fundamentals_extra()`, which passes `website` through `utils.safe_http_url()` so a `javascript:` value never reaches the template. Operator-entered names (account names, Markets registry display names and tickers) go through `escapeHtml()` in every `innerHTML` sink, and a value an inline `on*=` handler needs travels in an escaped `data-*` attribute behind a delegated listener. `setButtonLoading()` — used only by Mean Reversion and Dividend Harvest's "Run Query" buttons — is defined separately in `mean_reversion.js` and `dividend_harvest.js`, since it is specific to those two pages' filter-and-refetch pattern.

**Quote currency.** A row's `currency` is the stored one (`asset_profiles`, then `stock_signals`). When neither holds one, a ticker without a dot counts as USD and any other has none (`reports.reports_engine.quote_currency_sql()`), so a London or other non-US listing is never read as US dollars: its prices print as plain numbers and the MCP `min_price_*` floors do not test it. A market value whose own currency is unknown is not converted or tested against a floor.

## 3. Navigation

The `/markets` page's "Market Reports" header link and the Watchlist glossary cross-link (`templates/glossary/_fundamentals.html`) point to the `/reports` hub.
