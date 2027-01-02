# Settings Guide

What the options in **⚙️ Settings** do and how the main pages behave. Installation is in the [README](../README.md); systemd, Nginx and embedding are in the [Deployment Guide](deployment.md).

* [Saving changes](#saving-changes)
* [Core System & Currencies](#core-system--currencies)
* [Data Sources](#data-sources)
* [Credentials, passwords and sessions](#credentials-passwords-and-sessions)
* [File logging and the Log Viewer](#file-logging-and-the-log-viewer)
* [System Updates & Power](#system-updates--power)
* [System Diagnostics](#system-diagnostics)
* [Machine Learning & AI Engine](#machine-learning--ai-engine)
* [Jobs and schedules](#jobs-and-schedules)
* [Using the pages](#using-the-pages)

## Saving changes

Settings has one Save button at the bottom of the page. It saves every change on the page, including credentials and keys, behind one password confirmation. Once something is unsaved the button turns amber and counts the unsaved sections, those sections show an Unsaved badge, and leaving the page asks whether to save first.

Settings are stored in `config.json`, which the app generates on first start and which can also be edited by hand. Secrets are stored in `.env`.

## Core System & Currencies

* **Base currency** (`BASE_CURRENCY`, e.g. GBP, USD, EUR): foreign assets are converted to it with live FX rates for all P&L figures.
* **Ghostfolio** (optional): enter `GHOSTFOLIO_URL` and `API_TOKEN`. An `https://` Ghostfolio is checked against its certificate; for a self-signed or private-CA certificate, set `REQUESTS_CA_BUNDLE` in `.env` to that CA's PEM file. Plain `http://` LAN addresses work too.
* **Font Sizes:** fourteen elements each have their own pixel-size dropdown: navigation menu items, screener tables, Portfolio/Watchlist tables, form controls, action buttons, section headers, body text, H1–H3 headings, badges and tags, secondary text, metric values and hero numbers. Changes apply on the next page load.
* **Cores Left Free** (default 1): CPU cores kept free for the web server and database while models train. Every model fit uses the remaining cores, at least one, and background jobs run at a lower CPU priority. It applies from the next fit.
* **Settings auto-collapse** (under Other, on by default): opening a section closes the one already open. It does not apply while the search box has text, because search opens every matching section; clearing a search closes every section. Either way, a section opened by hand scrolls to the top of the page.
* **Bind Host, Secure Cookies, Allowed Hosts and Embed Frame Ancestors** (restart required): the app answers only to the listed host names (`localhost` is always allowed), sends its own security headers, including a Content-Security-Policy whose `frame-ancestors` lists the embed origins, and marks its cookies `Secure` automatically when the Server URL is https. See [Nginx Reverse Proxy](deployment.md#nginx-reverse-proxy).
* **Account Price Scraper Allowed Hosts:** the House/Pension price scraper fetches `https://` pages only and refuses any address on your own network (private, loopback or link-local). To scrape a page hosted on the LAN, add its host name or IP here (exact entries, comma-separated; any port on a listed host is allowed). It takes effect on the next scrape.

### Yahoo Finance routing

The Advanced Network & Socket Binding panel has three routing modes for Yahoo Finance traffic:

| Mode | `YAHOO_USE_IPV4` | `YAHOO_USE_IPV6` | Behaviour |
|---|---|---|---|
| IPv4 only (default) | `true` | `false` | Standard OS routing. |
| IPv6 only | `false` | `true` | All requests are bound to `YAHOO_IPV6_ADDRESS`. On a hard IPv6 fault the app falls back to IPv4 until it restarts and sends a Nextcloud alert. |
| Dual round-robin | `true` | `true` | Alternates between IPv4 and IPv6 to spread the load across per-IP rate limits. |

The Google News Fetcher follows the same setting; in dual mode a refusal pauses only the address it came on.

## Data Sources

The Data Sources card lists Yahoo Finance (always on), Yahoo Finance (signed in) (off by default), Finviz and LSE Data (London Strategic Edge). Finviz and LSE Data are on by default, and LSE Data does nothing until an API key is saved. How the sources work together internally is in [Data Sources Layer](system_architecture.md#8-data-sources-layer-data_sources).

**Health and limits.** Each source shows its health (ok, disabled, no API key, API key refused, or cooling down with the reason; for the Yahoo sign-in also no cookies, sign-in expired and daily limit reached), the last success and the calls, ok, empty, failed and rate-limited calls of the last 24 hours (for LSE Data also the vendor rows of the last 24 hours and of the current UTC day, and for the Yahoo sign-in the requests of the current UTC day). It has an Enabled switch, limits (calls per minute, rows per day, concurrent downloads, requests per day) and, where needed, an API key field with a test button. A **Data Source Health Warning** is sent once per problem (three failed calls in a row, ten for Yahoo Finance signed out or signed in, an answer in an unexpected format, no answer for longer than the provider's schedule allows, and for Finviz or LSE Data a refusal that starts a cooldown, a refused API key or a changed Finviz page layout) and again only after the provider has recovered, which one notice reports. An **empty** call is one the source answered without data, as Yahoo does for a thinly traded ticker: it counts neither as ok nor as failed, and does not close a warning. All outside services are listed under [System Diagnostics](#system-diagnostics). While a Yahoo Outage is open, Yahoo Finance shows the state outage (unless another state applies) and sends no health warning.

**Yahoo Sign-In** (optional). Yahoo gives some data, such as futures charts, only to a signed-in visitor. In the Yahoo Sign-In panel, save the **T** and **Y** cookies of a browser that is signed in to Yahoo, check them with **Test sign-in**, and switch on Yahoo Finance (signed in). The cookies are kept in `.env` and never shown again. A free account is enough; one used only for this app is safest, because Yahoo may limit an account that sends many requests. Signing out in that browser can end the sign-in here.

* Yahoo is asked signed out first. When prices, quotes, company data, news and similar per-ticker answers are missing or incomplete, the same request is made with the sign-in. The other sources take over after that, as usual.
* The app remembers which kind of data, for which group of tickers, needs the sign-in, asks with it straight away, and tries signed out again every 6 hours. A notification says when a group other than futures moves behind the sign-in.
* A rate limit (429) is never worked around with the account. The account has its own cooldown.
* **Requests per day** (2,000 by default, UTC day, 0 for no limit) caps the requests. Futures, holdings and the Watchlist come first; other tickers may use at most half.
* When two checks at least 30 minutes apart, made while futures trade, get no futures chart, the sign-in counts as expired: one warning is sent and the account is not used until cookies are saved again or a test passes.

**Usage.** A table for the past 8 days shows daily requests, interface breakdown, and rate-limited and failed calls per source. For Yahoo Finance it also counts errors the `yfinance` library logs without raising an exception. Click a row to open the **Data Sources API Usage** page, which breaks the day into 15-minute intervals by the scheduled job running at the time, or "Manual / On-Demand" for calls triggered by browsing.

**Data Source Collector** (Mon-Fri 23:25 local time by default, only while Finviz or LSE Data is on, with a Run Now button) stores:

* once per US trading day, a Finviz snapshot, analyst rating actions, insider trades and quarterly earnings surprises for every US Portfolio and Watchlist ticker, plus Finviz's market-wide insider trades for the Insider Activity page (kinds chosen in the Insider Activity panel of the same card);
* earnings dates, timing, and EPS and revenue estimates against actuals, from Finviz's earnings calendar and LSE Data;
* the annual statements of UK and US Portfolio and Watchlist companies, while LSE Data is on;
* Yahoo Finance's analyst ratings and quarterly EPS estimates for every Portfolio and Watchlist share.

**Weekly US Fundamentals** (Saturday 17:00 local time by default, only while Finviz is on, with a Run Now button; a run takes up to about 75 minutes) stores Finviz's figures for every US stock in the universe, and reads quarterly statements for the companies that need them to recalculate a figure to Yahoo Finance's definition. The stored figures are used only where Yahoo Finance's own are missing or over 21 days old, and never for a stock Yahoo Finance is not asked for. Each run ends by measuring how far the stored figures of Finviz and LSE Data lie from Yahoo Finance's; its notification is a warning when a figure lies further away than recorded in [Definitions of every figure](figure_definitions.md) and did not at the measurement before.

**Data Source Check** (after each Collector run by default, or at its own time, 23:55 local time Mon-Fri by default (a time before noon runs Tue-Sat instead), when "Run after Data Source Collector" is unchecked or the Collector is not scheduled; only while Finviz or LSE Data is on, with a Run Now button) compares the Finviz values and LSE Data UK closes with Yahoo's for every Portfolio and Watchlist ticker. Each comparison is kept for 90 days on the **Data Source Check Log** page, and one **Data Source Disagreement** notification per run lists differences seen on two runs in a row. It never switches a source off by itself.

**What the extra sources fill in** when Yahoo Finance has no value:

| Data | Filled from |
|---|---|
| US fundamentals | Finviz: beta, ex-dividend date, analyst rating, short interest and a fund's expense ratio field by field; valuation and quality ratios only when Yahoo has no usable data for the ticker (missing or over 21 days old), recalculated to Yahoo's definitions (see [Definitions of every figure](figure_definitions.md)), from the Finviz quote page or the Weekly US Fundamentals figures. Stock Detail marks each with a "Finviz" badge. |
| UK ex-dividend date | LSE Data |
| Sector, industry, country and summary of a share | LSE Data, then Finviz for US shares |
| Live price of a US Portfolio or Watchlist ticker during the regular session | Finviz, at most every 5 minutes, only for tickers the Collector verified; badged until Yahoo answers again |
| US options chain | Finviz, for the Options Sandbox (which also shows Delta, Gamma, Theta and Vega from Finviz for US listings), Earnings Volatility and the Bubble Radar IV Call Skew. UK options are Yahoo Finance only. |
| Futures and currency tiles | Finviz, following their own trading hours; a futures price is converted onto the contract month Yahoo quotes. When neither Yahoo's live quote nor Finviz prices a future, Yahoo's hourly price is shown with its own time and no day change. |
| Past US and UK economic releases, up to 3 years, for the release history (added once) | LSE Data |
| Exchange rates | LSE Data, else the last saved rate for up to 7 days; the Watchlist's exchange rate panel names the source |
| Daily bars of settled US sessions for Portfolio and Watchlist tickers | The Finviz page the Collector already read, converted to Yahoo's adjusted prices |
| Daily bars of SPY, the base of relative strength and the US market regimes | Finviz, only in a Yahoo Outage and only for days whose close LSE Data confirms within 1% (LSE Data must be on) |
| UK daily bars | LSE Data, sometimes a day or more later. Yahoo's own bar replaces it as soon as it exists, and model training leaves filled bars out. |

The next earnings date does not wait for Yahoo Finance to be blank: it is the first upcoming date from Finviz (US), Yahoo Finance and LSE Data.

A failed Yahoo Finance fetch keeps the last price and shows it as stale. One **Stale Price Alert** notification per batch names the tickers whose price has not updated for over 30 minutes of their exchange's open session.

**Price Alerts Off and backup prices.** Each market (such as US or London) is judged on its own, by the Crash & Moonshot Alerts scans made in its regular session. A price is current when its 5-minute bar is at most 90 minutes old. After 3 scans in a row without a current Yahoo Finance price for a market, the scan uses backup prices: stored prices from another source (Finviz, or the Live Price Stream) at most 30 minutes old. Finviz covers US tickers only. London tickers depend on the Live Price Stream, which needs LSE Data switched on with a key and carries a limited number of tickers. A streamed price more than 15% from the last stored one is used once at least 3 ticks in a row over at least a minute agree on it, which usually means the next scan; it is stored, and so shown, only when a share split is ruled out. A thinly traded ticker may never reach 3 ticks. A ticker without a backup price sends no alert. Position Target alerts work on any backup price. Crash, Moonshot and Risk Orchestrator Stop Breach alerts work only for held tickers whose daily bars reach the last session. Anomaly Alerts never use one. One **Price Alerts Off** warning per market says that the alerts are off, or that they run on backup prices, and names what works and what is paused. It repeats only when that changes and holds for 3 scans, and one notice says when Yahoo's prices are back. A target reached at a backup price alerts but stays set until Yahoo returns. A market with fewer than 3 open tickers counts only when no open market has a price and at least 3 tickers are open in total. Its channels are set in Notification Settings.

**Yahoo Outage.** The **Yahoo Outage Check** runs every 15 minutes. After 24 hours without a successful Yahoo Finance call it asks Yahoo for two US and two London symbols (each pair needs one with a daily bar at most 7 days old). 3 failed checks in a row declare an outage, and 4 good checks in a row end it; a rate-limit pause counts neither way. While it is open, pages show a red strip, MCP answers carry `data_outage`, Yahoo Finance's health warnings and the warnings for tickers without price history or intraday bars stay silent (the Stale Price Alert and the signed-in Yahoo source's warnings do not), shares with no new daily price keep their Quant Score, and one notice each (**Yahoo Outage**) marks the start and the end. Afterwards, once your holdings have their daily closes (7 days at most), the next Account Value Snapshot calculates the account values of those days again. Its channels are set in Notification Settings.

## Credentials, passwords and sessions

* **First start:** the app writes default credentials (`admin` / `changeme`) to `.env` and forces a password change on first login. Passwords are stored as PBKDF2-SHA256 hashes (`DASHBOARD_PASSWORD_HASH`); the plaintext key is cleared after the first change.
* **Password rules:** at least 12 characters and not a commonly used one. Changing or resetting the password signs out every other browser, and **Settings → User Account → Log Out Everywhere** signs out all of them on demand.
* **Lockout:** five wrong passwords in a row lock sign-in for 30 seconds, doubling up to 15 minutes; failures are logged and the lockout raises a **Failed Login Alert**. API-key access is not affected.
* **Sensitive actions:** saving settings or credentials, pulling updates, restarting, restoring a backup and rotating secrets ask for the dashboard password once, which unlocks them for 5 minutes.
* **Stored credentials are write-only.** The SMTP password, Nextcloud app password and conversation token, Ghostfolio token, FRED key, Data Sources keys and HuggingFace token are never sent back to the browser: a field shows only whether a value is stored, an empty field keeps it, and **Clear the stored value on save** removes it. The Account Price Scraper's custom request headers follow the same rule. The API key and embed token are displayed once, when generated.
* **Separate keys:** the API key works only on the endpoints the Home Assistant integration calls. The MCP Server has its own named keys, created in **Settings → MCP Server**, that work only on `/mcp`.
* **File permissions:** on every start the app restricts its project folder to its own user (`0700`), keeps `.env` and `config.json` at `0600`, and removes group/other write access under `data/` and `models/`. The `UMask=0077` line of the [service file](deployment.md#3-add-the-configuration) keeps files created later private (leave out `Group=`).

### Password reset by email

1. Save your address in **Settings → User Account → Account Email**.
2. Add SMTP credentials to `.env`: `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASS` (optional `SMTP_FROM`). Without SMTP, reset links are delivered via Nextcloud Talk; if neither works no link is issued.
3. Use the **Forgot password?** link on the login page. Links expire after 1 hour, a new request invalidates older links, the reply never reveals whether the email matched, and requests are limited to 3 per hour.

If you are locked out entirely, see [Password Reset Procedures](system_recovery_and_architecture.md#password-reset-procedures).

## File logging and the Log Viewer

`FILE_LOGGING` (Settings → Core System & Currencies, on by default) writes the full application log to disk. Changes take effect without a restart.

| Key | Meaning |
|---|---|
| `ENABLED` | Turns file logging on or off (default on). |
| `LEVEL` | Minimum severity written to the file (`DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`); the console stays at INFO. |
| `DAYS_TO_KEEP` | Daily rotated files to keep (default 10). |
| `ARCHIVE` | Gzip-compresses rotated files (default on). |
| `LOG_DIR` | Log folder relative to the project root and inside it (default `logs/`); an absolute path or `..` is refused. |

The active log is `app.log` in that folder; rotated files are named `app.log.YYYY-MM-DD` (`.gz` when archived). A line break inside a logged value is written as `\n`, so one record is always one line, and API keys or tokens in a logged URL are masked as `***`.

**📄 Open Log Viewer** (or `/log-viewer`) shows the last 500 lines and streams new ones; **Load Full File** loads the whole active log. Filter by severity, which is remembered across reloads, or search the visible lines.

## System Updates & Power

* **Pull Latest from GitHub** restarts the service by itself after a pull that changed anything beyond documentation and tests, then reloads the page. It holds off, and says so, while a job, a backup restore or a dependency install is running. A job that starts after the restart was accepted, for example during the dependency install, delays the restart until no job is running, for up to 6 hours. Asking again while it waits (Restart Service, or a pull that needs a restart) starts the 6 hours over, and the answer says that a restart is already waiting. A manual `git pull` needs a manual restart.
* **Restart pending** appears whenever the code on disk is newer than the code the running service started with; until the restart, pages that depend on the update may fail.
* **Restart Service** installs out-of-date packages first and restarts only when that succeeds. A large upgrade such as PyTorch can take several minutes; the page shows the progress and a second click does not start a second install. If the installation fails or times out the service is not restarted, the warning stays, and the notification gives the exact command to run on the server.
* **Dependency drift:** on every startup the app checks that the installed packages match the pins in `requirements.lock` and notifies you if they do not.
* **Scheduled Dependency Update:** an update that changes scikit-learn or XGBoost is not applied at once, because the models must be retrained for hours. The pull, install, restart and retraining are planned for the first quiet stretch within 7 days, with the time and an **Apply now** button shown here; until then the running models keep working. After a scikit-learn upgrade, startup rejects incompatible models and retrains only the affected families one after another, shortest first; their predictions are unavailable until then.

How the lock file and automated dependency pull requests work is in the [Dependency Reference](dependencies.md).

## System Diagnostics

* **System Configuration Check** checks the scheduling and ML training setup daily and on every Settings page load, and once a day looks for overdue data providers; problems show in a banner at the top of Settings.
* **Data Providers & Connectors** lists every outside service the app calls, with its state, last success, calls of the last 24 hours and last problem.
* **Fundamentals Freshness** shows how old the stored Yahoo fundamentals are for Portfolio, Watchlist and the index universe, which tickers need attention, and how the last refresh went. A warning fires when ten or more are overdue, expired or missing.
* **Process Memory Telemetry** logs the dashboard's memory use every 15 minutes and around any slow or memory-hungry job. See [Process memory telemetry](system_architecture.md#process-memory-telemetry).
* **Request timing:** the main pages expose stage durations in the `Server-Timing` header, and slow requests are logged without tickers or financial values. See [Request latency diagnostics](system_architecture.md#request-latency-diagnostics).

## Machine Learning & AI Engine

* **ML Confidence Score Test** says that the ML Confidence Score is not proven and is for context only, and shows how many trading days are collected for New York and for London. Daily ML Inference keeps a copy of the scores of liquid shares, never changed afterwards, for one new test per market, made once 200 trading days are collected and their results are known. A date counts when at least 1,000 New York or 100 London shares were scored between that session's close and the next open; a score made before the close is not copied. A warning is sent when the newest session has too few: scores made but not copied are copied by the next run within 4 days, and a day without scores is lost for the test. The results stay closed until then. See [ML Model Documentation](ML_MODEL_DOCUMENTATION.md).

## Jobs and schedules

* **Run history:** click a job name in the Settings matrix for its latest 20 scheduled and manual runs.
* **Workflow Monitor** is a flow-chart of every scheduled job with traffic-light status and conflict detection. Its full-screen Dependency Graph page adds a searchable overview, each job's direct data links, and pan and zoom.
* **Resolve Conflicts** (Workflow Monitor card and Job Scheduling Timeline) proposes new start times so that each daily job runs after the job it takes data from. **Yes** only fills the time fields in Settings; nothing changes until you press Save.
* **Job Scheduling Timeline** is a Gantt chart of every enabled job, grouped by data flow, with planned blocks (start plus the latest run time) and actual recent runs. Arrows show data hand-offs: red when a job starts before its data is ready, amber when the gap is tight, grey when in good order. Selecting a job colours its inputs cyan and its outputs violet; clicking its name centres the chart on its latest run, and **Previous run** / **Next run** step through the others.

## Using the pages

* **Ticker Search** (**🔍 Search**, right end of the navbar) finds a ticker by symbol or by a word in the company name. Your own data comes first (Portfolio, Watchlist, market universe), then Yahoo Finance matches, tagged **Not tracked** when the dashboard does not follow them. An untracked ticker opens a sparse Stock Detail page where you can press Refresh and add it to your Watchlist.
* **Notifications** filters by one or more event types at once and by Unread Only; the selection is remembered. The MCP button shows the MCP Remote Access, Write Access and Talk Message notifications.
* **Refresh Values** (Stock Detail → Refresh) updates prices, fundamentals, signals, ML Confidence, Tail Risk, sentiment, live quote, news, analyst estimates, forensic scores and Reverse DCF in one go, and lists any step that failed or ran out of time.
* **Repair Data** (same button) checks an incorrect daily price bar against fresh Yahoo data and accepts manually verified OHLCV when Yahoo remains wrong. Corrections survive later refreshes, and dependent indicators (and, for held or watched tickers, the portfolio risk figures) are refreshed automatically.
* **Forensic Screener** scores holdings monthly (Piotroski F-Score, Altman Z-Score, Beneish M-Score); a newly added Watchlist ticker or a first purchase is scored right away. Each monthly run sends at most one summary alert, listing only companies newly flagged by a model or still flagged on a later fiscal year. A model not built for a kind of company, such as banks and insurers, never flags it. A company Yahoo Finance has no annual statements for is scored from LSE Data's while LSE Data is on, and the screener marks the source.
* **Exchange rates:** pages use cached FX and historical data, show how fresh it is, and show a value as unavailable when the required rate is missing or too old. On Watchlist, click the FX timestamp beside Prices for pair details and Force Refresh progress. Cache age limits are under `PERFORMANCE` in `config.json`; see [Cached Navigation](system_architecture.md#cached-navigation).
* **Columns, Views and Advanced Filter** on Portfolio and Watchlist are described in [Configurable Columns](configurable_columns.md).
* **Phones:** the lowest-priority columns collapse into an expandable panel per row. At 768 px or narrower, Portfolio shows Ticker, Price, Change, Global Value and Global P&L, two rows of four macro-index cards (without the UK 10Y Gilt and US 30Y Yield), and a three-column summary strip; tapping a row opens the rest, one row at a time. The Columns and Views pickers and the sticky header are desktop only.
