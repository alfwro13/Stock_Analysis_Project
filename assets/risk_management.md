# 🛡️ Institutional Tail-Risk Management (VaR & CVaR)

The Quantamental Dashboard integrates Hedge-Fund level risk management directly into your daily workflow. Instead of just looking at standard moving averages, the system estimates how large a bad day has been for your specific assets.

This feature populates the **VaR (95%)** column of the Portfolio, Watchlist and Market Screener tables, with CVaR in its hover text. The Market Screener shows the latest VaR up to 14 days old, because tickers that are only in the market universe get one only once a week, from the Universe Deep Sync Pipeline. Portfolio and Watchlist also offer **CVaR (95%)** as an optional column, and Stock Detail shows both figures.

---

### 🧠 1. What Is It?

* **Value at Risk (VaR - 95%):** The one-day loss that was exceeded on only the worst 5% of days. It is a **historical simulation**: the empirical 5th percentile of the daily logarithmic returns, turned into a price loss, with no assumption of a normal distribution.
* **Conditional Value at Risk (CVaR - Expected Shortfall):** While VaR tells you the threshold, CVaR answers the terrifying question: *"If the worst-case 5% scenario actually happens, how bad will the bleeding be?"* It averages the returns at or beyond the VaR threshold.

### ⚙️ 2. What It Does & What It Says

`risk/risk_engine.py` reads the ticker's stored daily price history (up to about 2 years) and uses all of it. The calculation itself downloads history only when none is stored, and never in the universe pass. A ticker with fewer than 50 daily returns is skipped. The result is written to the ticker's newest row in `quant_signals`, so a ticker without a signal row has no figures.

**How to Interpret the UI Columns:**
* **VaR (95%) = `4.50%`**: This says, *"On 95% of the days in the stored history, this stock did not drop more than 4.50% in a single day."*
* **CVaR = `6.20%`**: This says, *"On the worst 5% of days, at or beyond the 4.50% VaR threshold, the average drop was 6.20%."*

Both describe past returns and are not a limit on future losses.

*Color Coding:* The UI highlights VaR in **Red (Poor)** above `5.00%`. Stock Detail also highlights CVaR in red above `7.00%`.

### 🎯 3. Which Job Fills Which Tickers

* **Daily Quant Screener (Portfolio & Watchlist):** Portfolio, Watchlist, account and market-registry tickers.
* **Universe Deep Sync Pipeline:** the market universe (only Freetrade listings while the Freetrade Filter is on; conventional gilts are left out). It runs weekly when enabled, or by hand.

The pipeline's Tail Risk step reads the stored daily history and never fetches: a download per ticker across the universe would be slow and risk Yahoo Finance rate limits. A universe ticker with no stored history stays blank.

The Market Screener, the index pages, the AI prompts, the Crash & Moonshot Alerts and Stock Detail of a ticker with no `stock_signals` row take the latest VaR and CVaR of a signal row at most 14 days old (`constants.VAR_MAX_AGE_DAYS`, `db.helpers.get_latest_var()`), and `N/A` when there is none. Portfolio, Watchlist and Stock Detail of every other ticker show the latest stored figures whatever their age.

---

### 🚀 4. How to Run & Populate the Data

Multi-ticker Tail Risk (VaR) Scans (the Daily Quant Screener (Portfolio & Watchlist), the Universe Deep Sync Pipeline, scans resumed on startup and the manual quant-scan trigger) run `risk.risk_engine.update_all_tail_risks` in a child process (`job_process.run_child_job`), because a universe-wide scan can grow the web process by several GiB; in a child that memory returns to the OS and a memory kill cannot take the web server down. A failed or killed child is reported as a `Tail Risk (VaR) Scan failed: <reason>` Error notification (`scheduling.scheduler_jobs.run_tail_risk_scan`) and the rest of the job continues. Single-ticker refreshes run the calculation in the web process.

#### Option A: Run the Daily Quant Screener from Settings
1. Open the Dashboard and go to **⚙️ Settings**.
2. Open the **🤖 Background Automation Schedulers** card.
3. In the **📊 Daily Quant Screener (Portfolio & Watchlist)** panel, click **"▶️ Run Daily Scan Now"**.
4. The risk scan is the last step, so the `Daily Quant Screener (Portfolio & Watchlist) (Quant Scan step)` completion notification arrives before the figures do. When the scan of the current UTC day is already complete, the button's quant scan step covers only the tickers without a recent signal row (such as those added since); the risk scan still runs for all of them.

The job also runs on the days and at the **Execution Time** set in that panel (by default Monday to Friday at 01:00).

#### Option B: Refresh One Ticker
To fill the figures for a newly added ticker, open its Stock Detail page and choose **Refresh** → **Refresh Values**.
