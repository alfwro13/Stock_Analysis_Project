# 📅 Earnings Volatility, Post-Earnings Drift & Options Arbitrage

The Quantamental Dashboard includes a dedicated engine (`risk/earnings_vol_engine.py`) that analyses what tends to happen to a stock's price around its earnings reports — both for a long-term holder ("where has this stock historically gone after earnings, and where might it go this time?") and for an options trader (statistical mispricings in the options market leading into the report).

This feature powers the **Earnings Volatility** page and the **Earnings Volatility Accuracy** page on your dashboard.

---

### 🧠 1. What Is It?

For a long-term investor, the more useful question isn't "is the options market mispricing this event" but "what has historically happened to the price in the days/weeks after this ticker's earnings, and does the model expect that to continue?" The engine answers three related things for each tracked ticker with earnings coming up:

1. **Post-Earnings Drift** — a *signed* (directional) historical average move at 1, 5, and 20 trading days after each of the ticker's last 4 earnings reports, plus how many of those 4 events were positive.
2. **ML Quantile Price Band** — the same general-purpose, non-earnings-conditioned 10-trading-day price band already shown on the Stock Detail and Predicted Movers pages, surfaced here as a secondary reference, and left blank when the band was scored outside the `db.helpers.ml_fresh_since()` window or the ticker has a newer close than the band's date.
3. **Options Mispricing** — the Implied Move vs. Historical Move Edge Score, shown as a secondary section on the page (collapsed by default) because it is only actionable for options traders.

### ⚙️ 2. Post-Earnings Drift & the Prediction Accuracy Tracker

`get_historical_earnings_drift(ticker)` complements the "2-trading-day window, absolute move" calculation with three **signed** horizons (1/5/20 trading days after the pre-earnings close), each with its own sample size, average % change, and count of "up" events. These are computed by the weekly `weekend_earnings_vol_scan_job` and written into 9 columns on `earnings_volatility` (`drift_avg_pct_Nd`/`drift_up_count_Nd`/`drift_sample_size_Nd`), so the Earnings Volatility page can render them with no live calls.

**A ticker with no liquid ATM options quote still gets a row** on the page: drift stats don't depend on options data, so `implied_move_pct`/`edge_score`/`options_volume` are left blank for that ticker rather than hiding it.

**A ticker Yahoo has no usable past earnings for also gets a row** (typical of LSE listings): `historical_avg_move_pct`, `edge_score` and the drift columns are left blank (sample sizes `0`), so the page shows only the Next Earnings date and the ML Quantile Band, and the Stock Detail drift lines show `—`. Such a row writes no `earnings_volatility_history` entry, since it carries neither an edge score nor a 5-day drift and would only dilute the Signal Pillar Confluence window.

**The prediction + accuracy tracker** (`earnings_drift_predictions` table) is a separate piece: a small daily step, `log_near_earnings_predictions()`, piggybacked onto the existing daily `overnight_quant_scan_job` (not the weekly scan, which can run up to 14 days before the actual earnings date — too early for a good baseline price). Each weekday, for any tracked ticker whose earnings falls within the next 4 calendar days, it independently recomputes the historical drift and logs a prediction — the ticker's own signed historical average projected forward from **today's close** as the pre-earnings baseline. No new ML model is trained; the "prediction" is simply that projected historical average. Running daily until the earnings date re-anchors the baseline to a fresher close each day (via an `ON CONFLICT ... DO UPDATE ... WHERE direction_correct_1d IS NULL` guard, so a row that's already begun resolving is never overwritten), converging on the actual last close before the print.

A second step in the same daily job, `backfill_earnings_drift_outcomes()`, resolves every logged prediction whose 1/5/20-trading-day target date has passed by looking up the first `quant_signals` close on/after that date, and records whether the actual direction matched the predicted direction — independently per horizon, since a prediction can be right at 1 day and wrong at 20, or vice versa. The **Earnings Volatility Accuracy** page (`/earnings-volatility/accuracy`) shows per-ticker and overall resolved/pending counts and direction-accuracy % at each horizon. Clicking a ticker's row expands a per-event breakdown (`db.helpers.get_earnings_drift_events()`, one row per ticker + earnings_date) showing that specific event's predicted % move and the actual % move derived from `actual_price_Nd`/`pre_earnings_close`, since the per-ticker aggregate alone doesn't say what the prediction and outcome actually were once a ticker has more than one logged earnings event.

**Stock Detail page (near-earnings panel):** the Stock Detail page shows the same `drift_avg_pct_Nd`/`drift_up_count_Nd`/`drift_sample_size_Nd` figures from `earnings_volatility` for 1/5/20 trading days (identical formatting to the Earnings Volatility page's table), next to a 👍/👎 icon per horizon — `db.helpers.get_latest_resolved_earnings_drift(ticker)` looks up the ticker's most recent `earnings_drift_predictions` row with a resolved `direction_correct_Nd` for that horizon (independently per horizon, since 1d resolves well before 20d) and shows whether that specific past event moved with or against the historical-average direction. This panel is shown whenever `next_earnings_date` is within the existing near-earnings window, including up to 25 days after the report (extended from 7, so the 20-day horizon has time to resolve before the panel disappears). This replaced the panel's previous Implied Move / Historical Avg Move / Options Edge display, which remains available in the Options Mispricing section of the main Earnings Volatility page.

### 📈 3. Implied Move, Historical Avg Move & Edge Score (Options Section)

The engine also still checks each tracked asset's `next_earnings_date` in `stock_signals` — already refreshed nightly by the Quant Scan from Finviz's earnings calendar, Yahoo Finance or LSE Data (`data_sources.earnings.next_earnings()`) — to see whether earnings fall within the next 14 days. This is a local database read, not a Yahoo Finance call, so tickers with no near-term earnings cost nothing here. Only for assets that pass this filter does the engine make any live Yahoo Finance calls, to price the actual options edge:

* **Implied Move (The Market's Expectation):** The engine finds the closest At-The-Money (ATM) Call and Put options expiring immediately after the earnings date. It adds their prices together (an ATM Straddle) and divides by the current stock price. *Example: "The options market is pricing in a 6.50% move."*
* **Historical Avg Move (The Reality):** The engine fetches the exact dates of the last 4 quarterly earnings reports, looks at the historical daily chart, and calculates the average absolute percentage move over a 2-trading-day window (the close before the report to the close after). This captures the full reaction regardless of AMC/BMO timing. *Example: "Historically, this stock moves an average of 9.20% across its 2-day earnings window."*
* **Edge Score:** The mathematical difference between the Historical Move and the Implied Move.

**How to Interpret the Edge Score:**
* **Positive Edge (Green):** Options are *underpriced*. The stock historically moves more violently than the options currently predict. Buying options (like a Straddle or Strangle) here has a statistical edge.
* **Negative Edge (Red):** Options are *overpriced*. The options market is expecting a massive move, but historically the stock barely moves. This is a prime setup for an "IV Crush." Selling options (like an Iron Condor or Credit Spread) here has a statistical edge.
* **Options source:** Yahoo Finance supplies the chain. For a US ticker whose Finviz symbol the Data Source Collector verified (Finviz switched on in Settings → Data Sources), Finviz supplies it when Yahoo Finance has no chain, or lists the strike nearest the price for only the call or only the put. The source is recorded in `data_provenance` (dataset `options_chain`, key = ticker, fields `implied_move_pct`, `options_volume`). UK and other tickers use Yahoo Finance only. The Earnings Volatility Engine and its Retry job consume `finviz_data` in the Workflow Monitor.
* **Options Volume:** The combined open interest/volume of the ATM Call and Put. If this number is very low (e.g., < 100), the Edge Score may be a false positive due to wide, illiquid bid/ask spreads.

**AI stock prompts:** the prompts give a next earnings date only when it is today (UTC) or later. When the report date behind a ticker's options-volatility figures has passed, that block shows `Next Earnings: N/A` and states that the figures were computed ahead of the report on that date.

### 🎯 4. Scope & Limitations (Why Not The Entire Universe?)

This engine **only** scans assets present in your **Portfolio** and **Watchlist** (plus any other ticker already in the app's shared nightly fetch universe, e.g. an Account Transactions ticker or a Markets page index — see `AGENTS.md`'s priority-arbitration rule). It does not scan the massive 4,000+ Market Screener universe.

The Earnings Volatility page lists a stored row only while its `next_earnings_date` equals the ticker's `stock_signals.next_earnings_date` and is today (local date) or later (`db.helpers.CURRENT_EARNINGS_VOL_SQL`, bound with `earnings_vol_cutoff()`). Rows are kept, not deleted, when the report has passed or `stock_signals` moved the date, so they stay available to the Stock Detail historical drift section. The Portfolio/Watchlist `earnings_edge_score` / `earnings_implied_move` columns apply the same condition.

The Earnings Volatility page's **Scope** selector (Portfolio / Watchlist / All, defaulting to Portfolio) filters the rendered table client-side by each row's `data-portfolio`/`data-watchlist` attributes — set server-side in `pages/page_routes.py` from `accounts.accounts_engine.get_combined_holdings()` and `db.database.get_watchlist_tickers()` — so a row already scanned into `earnings_volatility` that isn't in either set (e.g. a Markets page ticker) only shows up under "All". The selector is rendered next to the table and relocated into DataTables' own "Show N entries" control (`.dataTables_length`) once the table initializes, so it reads as part of the table's toolbar rather than a separate control floating elsewhere on the page.

**Why?**
1. **Extreme API Load:** For each stock that has earnings coming up, the engine must make multiple sequential queries: fetching the options chain, fetching the historical earnings calendar, and fetching multiple historical price slices to measure past gaps. Running this 4,000 times would result in a permanent IP ban from our data providers.
2. **Options Liquidity:** The vast majority of small-cap and mid-cap stocks in the broader market universe have highly illiquid options chains with massive bid/ask spreads. Math derived from illiquid options is inherently flawed. By restricting the scan to your curated Portfolio/Watchlist, we ensure the engine focuses on high-quality, liquid assets.

---

### 🔁 5. Resilience — Retrying Yahoo Fetch Failures

Yahoo's `guce.yahoo.com` consent-gate endpoint has been observed intermittently refusing connections mid-scan when hit at too tight a cadence across 100+ sequential tickers (each ticker involves 2-3 Yahoo calls: earnings dates, options expirations, options chain). Two things guard against this:

* **Slower cadence:** the gap between tickers was widened from a random 0.5-1.5s to a random 2.5-5.0s, to stay well under whatever rate Yahoo's gate is reacting to.
* **A single retry pass:** `run_earnings_vol_scan()` tracks which tickers were due to be scanned (earnings within 14 days) but failed in a way a second attempt can change — not a ticker correctly skipped because its earnings aren't due yet — and returns them as `{ticker: reason}`. `run_weekend_earnings_scan()` (`scheduling/scheduler_jobs.py`) schedules a one-off job (`earnings_vol_retry_job`, ~12 minutes later, `DateTrigger`) that re-runs the scan for just those tickers. If a ticker still fails on retry, it's left for the next scheduled weekly scan — there is no further re-scheduling. This retry job is unpersisted (in-memory job store, like all jobs in this app) — a server restart within that 12-minute window silently drops it, which is an acceptable trade-off for a data-freshness nicety rather than load-bearing data.
* **Reasons:** every failure carries a short reason, shown as `ticker: reason` in the scan's warning, in the retry's warning and in the retry's Warning notification: fewer than 20 daily bars of price history, price history with no measurable volatility, an exception class raised while analysing, or `Yahoo returned no earnings dates` (Yahoo gave no answer, which may be transient).
* **Not retried:** a ticker for which Yahoo answered but holds no usable past earnings (no past date at all, or a newest past date with no stored price history around it — typical of LSE listings) can never produce a historical Avg Move, so a retry cannot help. It is left out of the returned dict, written as a row without drift or Historical Avg Move (section 2) and listed once with its reason in an INFO line of the scan. A retryable gap (`Yahoo returned no earnings dates`) writes nothing, so a transient Yahoo failure never blanks the last good row.

### 🚀 6. How to Run & Populate the Data

The Historical Avg Move, Drift, and Options Mispricing data on the main page are computed weekly by `weekend_earnings_vol_scan_job`. The near-earnings prediction logging and outcome backfill for the Accuracy page run daily as part of `overnight_quant_scan_job` — no separate trigger exists for those two steps, since they're small, cheap piggyback steps on an already-scheduled job.

#### Option A: Run via the Web GUI (Recommended)
If you want to pull live options data right now:
1. Open the Dashboard and navigate to the **⚙️ Settings** tab.
2. Scroll down to the **🔬 Quantitative Engines (Background Jobs)** section.
3. Open the **📅 Earnings Volatility Engine** card.
4. Click the **"▶️ Run Now"** button.
5. Wait a few moments (monitor the Notifications tab for completion), then navigate to the **Earnings Volatility** page on your top navbar to view the drift stats and arbitrage table.

*Note: As long as the scheduler is enabled in your settings, this will run automatically every weekend to prep you for the week ahead.*

#### Option B: Run via Terminal (Headless / SSH)
If you are managing the server via SSH, activate your virtual environment and run the dedicated engine script directly:

```bash
# This triggers the engine to read your portfolio/watchlist JSONs, 
# fetch the live options chains, and execute the arbitrage math.
python3 risk/earnings_vol_engine.py
```

### Option C: API Trigger (For Integrations)
You can trigger the update via a simple POST request for external automation:
```bash
curl -X POST http://localhost:8090/api/trigger-earnings-scan
```