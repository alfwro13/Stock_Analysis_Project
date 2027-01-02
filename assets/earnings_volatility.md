# 📅 Earnings Volatility & Post-Earnings Drift

The Quantamental Dashboard includes an engine (`risk/earnings_vol_engine.py`) that shows what a share's price has done around its earnings reports and how large a move the options market prices in for the next one.

It feeds the **Earnings Volatility** page and the **Earnings Volatility Accuracy** page.

---

### 🧠 1. What Is It?

For each tracked ticker with earnings coming up, the engine shows:

1. **Post-Earnings Drift**: the *signed* (directional) average move at 1, 5 and 20 trading days after each of the ticker's last (up to) 4 earnings reports, and how many of those events were positive.
2. **10-Day Price Range**: the general-purpose range shown on the Stock Detail and 10-Day Price Range pages, as a secondary reference. It is not earnings-conditioned, and is left blank when the range was scored outside the `db.helpers.ml_fresh_since()` window or the ticker has a newer close than the range's date.
3. **Implied Move, Past Moves and Open Interest**: the move the options price in for the next report beside the size of the moves after past reports (section 3).

None of these is a buy or sell signal. A handful of reports cannot show that options are cheap or expensive.

### ⚙️ 2. Post-Earnings Drift & the Prediction Accuracy Tracker

`get_historical_earnings_drift(ticker)` returns three **signed** horizons (1/5/20 trading days after the pre-earnings close), each with its own sample size, average % change, and count of "up" events. These are computed by the weekly `weekend_earnings_vol_scan_job` and written into 9 columns on `earnings_volatility` (`drift_avg_pct_Nd`/`drift_up_count_Nd`/`drift_sample_size_Nd`), so the Earnings Volatility page can render them with no live calls.

**A ticker with no liquid ATM options quote still gets a row** on the page: drift and past moves don't depend on options data, so only `implied_move_pct` (and `options_volume`) is blank for that ticker, with the reason in `implied_move_reason`.

**A ticker Yahoo has no usable past earnings for also gets a row** (typical of LSE listings): the Past Moves and drift columns are left blank (`past_move_count` and sample sizes `0`), and the Stock Detail drift lines show `—`. Such a row writes an `earnings_volatility_history` entry only when it has an options quote.

**The prediction + accuracy tracker** (`earnings_drift_predictions` table) is a separate piece: a small daily step, `log_near_earnings_predictions()`, piggybacked onto the existing daily `overnight_quant_scan_job` (not the weekly scan, which can run up to 14 days before the actual earnings date — too early for a good baseline price). Each weekday, for any tracked ticker whose earnings falls within the next 4 calendar days, it independently recomputes the historical drift and logs a prediction — the ticker's own signed historical average projected forward from **today's close** as the pre-earnings baseline. No new ML model is trained; the "prediction" is simply that projected historical average. Running daily until the earnings date re-anchors the baseline to a fresher close each day (via an `ON CONFLICT ... DO UPDATE ... WHERE direction_correct_1d IS NULL` guard, so a row that's already begun resolving is never overwritten), converging on the actual last close before the print.

A second step in the same daily job, `backfill_earnings_drift_outcomes()`, resolves every logged prediction whose 1/5/20-trading-day target date has passed by looking up the first `quant_signals` close on/after that date (converted to the price scale of `pre_earnings_close` when a split or unit change has moved the stored closes, `db.helpers.outcome_close_on_logged_scale()`), and records whether the actual direction matched the predicted direction — independently per horizon, since a prediction can be right at 1 day and wrong at 20, or vice versa. When the stored closes jump between the logged day and the outcome day, the ticker's history file decides whether that was a split or a real move. While it cannot tell, the outcome waits up to `constants.LOGGED_OUTCOME_MAX_WAIT_DAYS` (30) days and is then closed without a result (actual date, no price, shown as "n/a"). The **Earnings Volatility Accuracy** page (`/earnings-volatility/accuracy`) shows per-ticker and overall resolved/pending counts and direction-accuracy % at each horizon. Clicking a ticker's row expands a per-event breakdown (`db.helpers.get_earnings_drift_events()`, one row per ticker + earnings_date) showing that specific event's predicted % move and the actual % move derived from `actual_price_Nd`/`pre_earnings_close`, since the per-ticker aggregate alone doesn't say what the prediction and outcome actually were once a ticker has more than one logged earnings event.

**Stock Detail page (near-earnings panel):** the Stock Detail page shows the same `drift_avg_pct_Nd`/`drift_up_count_Nd`/`drift_sample_size_Nd` figures from `earnings_volatility` for 1/5/20 trading days (identical formatting to the Earnings Volatility page's table), next to a 👍/👎 icon per horizon — `db.helpers.get_latest_resolved_earnings_drift(ticker)` looks up the ticker's most recent `earnings_drift_predictions` row with a resolved `direction_correct_Nd` for that horizon (independently per horizon, since 1d resolves well before 20d) and shows whether that specific past event moved with or against the historical-average direction. This panel is shown whenever `next_earnings_date` is within the existing near-earnings window, including up to 25 days after the report, so the 20-day horizon has time to resolve while the panel is shown. The Implied Move and Past Moves are on the Earnings Volatility page.

### 📈 3. Implied Move and Past Moves

The engine checks each tracked asset's `next_earnings_date` in `stock_signals` (refreshed nightly by the Quant Scan from Finviz's earnings calendar, Yahoo Finance or LSE Data, `data_sources.earnings.next_earnings()`) to see whether earnings fall within the next 14 days. This is a local database read, so a ticker with no near-term report costs nothing. Only for the tickers that pass does the engine make live calls.

**Reaction session.** The first session that can react to the report: the report date when it comes out before the open, the next session when it comes out after the close or at an unknown time. The time comes from `earnings_events.timing`, and the sessions from `time_engine.exchange_sessions()`.

**Implied Move** (`implied_move_pct`): the average move, up or down, that option prices hold for the report.

1. Take the call and the put at the strike nearest the share price (a straddle) for the first expiry on or after the reaction session. Both need a bid and an ask; the mid price is used.
2. Solve the Black-Scholes formula (no interest) for the standard deviation to expiry that gives this straddle price at this strike. Dividing the price by 0.8 would overstate it when the strike is away from the share price.
3. Take out the ordinary days: subtract the daily variance (from the last 30 daily bars) for each session to expiry except one.
4. Turn what is left into an average absolute move over the same number of sessions as the Past Moves.

**Past Moves** (`past_move_min_pct`, `past_move_max_pct`, `past_move_count`): the smallest and largest move, ignoring direction, after the last (up to) 4 reports, with the number used.

**Sessions** (`move_sessions`): 1 when the report time of the upcoming report and of every past one is known and every past report day has its own stored bar, so each move covers only the session that reacted. Otherwise 2 for all of them: the close before the report date to the close after it.

**Why no verdict on whether options are cheap:** at most 4 past reports are far too few to show a wrong price, so the two figures stand side by side as context. The formula in step 2 is that of F. Black and M. Scholes (1973), Journal of Political Economy 81(3), [doi:10.1086/260062](https://doi.org/10.1086/260062). C. Gao, Y. Xing and X. Zhang (2018), Journal of Financial and Quantitative Analysis 53(6), [doi:10.1017/S0022109018000285](https://doi.org/10.1017/S0022109018000285), report that straddles gained on average before earnings; that is an average over many companies and says nothing about one ticker.

**A missing Implied Move has a reason** (`implied_move_reason`, worded by `constants.IMPLIED_MOVE_REASONS`), shown as a tooltip on the dash:

| Key | Meaning |
|---|---|
| `no_quote` | No option expiring after the report has a bid and an ask on both sides at the strike nearest the share price |
| `unusable_price` | The option prices do not fit the share price |
| `stale_price` | The newest stored share price is more than one session old |
| `no_extra_move` | The option prices hold no more movement than ordinary days |
| `pending` | Not calculated yet; the next engine run fills it |

**Open Interest** (`options_volume`): the combined open contracts of the call and the put. When it is very low (for example under 100) the gap between bid and ask is wide and the Implied Move is unreliable.

**Options source:** Yahoo Finance supplies the chain. For a US ticker whose Finviz symbol the Data Source Collector verified (Finviz switched on in Settings → Data Sources), Finviz supplies it when Yahoo Finance has no chain, or lists the strike nearest the price for only the call or only the put. The source is recorded in `data_provenance` (dataset `options_chain`, key = ticker, fields `implied_move_pct`, `options_volume`). UK and other tickers use Yahoo Finance only. The Earnings Volatility Engine and its Retry job consume `finviz_data` in the Workflow Monitor.

**Raw inputs are kept.** Each weekly run stores, per ticker and scan date, the report date, share price, strike, straddle price and expiry in `earnings_volatility_history`, so a changed formula can recalculate past figures. A later run of the same day without a quote keeps the stored quote figures.

**Elsewhere:** Portfolio and Watchlist offer the Implied Move as an optional column, the AI stock prompts show both figures, and the MCP `get_ticker_snapshot` tool returns them under `next_earnings.moves`.

**AI stock prompts:** the prompts give a next earnings date only when it is today (UTC) or later. When the report date behind a ticker's earnings move figures has passed, that block shows `Next Earnings: N/A` and states that the figures were computed ahead of the report on that date.

### 🎯 4. Scope & Limitations (Why Not The Entire Universe?)

This engine **only** scans assets present in your **Portfolio** and **Watchlist** (plus any other ticker already in the app's shared nightly fetch universe, e.g. an Account Transactions ticker or a Markets page index — see `AGENTS.md`'s priority-arbitration rule). It does not scan the massive 4,000+ Market Screener universe.

The Earnings Volatility page lists a stored row only while its `next_earnings_date` equals the ticker's `stock_signals.next_earnings_date` and is today (local date) or later (`db.helpers.CURRENT_EARNINGS_VOL_SQL`, bound with `earnings_vol_cutoff()`). Rows are kept, not deleted, when the report has passed or `stock_signals` moved the date, so they stay available to the Stock Detail historical drift section. The Portfolio/Watchlist `earnings_implied_move` column, and the `next_earnings.moves` of `get_ticker_snapshot`, apply the same condition.

The Earnings Volatility page's **Scope** selector (Portfolio / Watchlist / All, defaulting to Portfolio) filters the rendered table client-side by each row's `data-portfolio`/`data-watchlist` attributes — set server-side in `pages/page_routes.py` from `accounts.accounts_engine.get_combined_holdings()` and `db.database.get_watchlist_tickers()` — so a row already scanned into `earnings_volatility` that isn't in either set (e.g. a Markets page ticker) only shows up under "All". The selector is rendered next to the table and relocated into DataTables' own "Show N entries" control (`.dataTables_length`) once the table initializes, so it reads as part of the table's toolbar rather than a separate control floating elsewhere on the page.

**Why?**
1. **Extreme API Load:** For each stock that has earnings coming up, the engine must make multiple sequential queries: fetching the options chain, fetching the historical earnings calendar, and fetching multiple historical price slices to measure past gaps. Running this 4,000 times would result in a permanent IP ban from our data providers.
2. **Options Liquidity:** The vast majority of small-cap and mid-cap stocks in the broader market universe have highly illiquid options chains with massive bid/ask spreads. Math derived from illiquid options is inherently flawed. By restricting the scan to your curated Portfolio/Watchlist, we ensure the engine focuses on high-quality, liquid assets.

---

### 🔁 5. Resilience — Retrying Yahoo Fetch Failures

Yahoo's `guce.yahoo.com` consent-gate endpoint has been observed intermittently refusing connections mid-scan when hit at too tight a cadence across 100+ sequential tickers (each ticker involves 2-3 Yahoo calls: earnings dates, options expirations, options chain). Two things guard against this:

* **Slow cadence:** the gap between tickers is a random 2.5-5.0s, to stay well under the rate Yahoo's gate reacts to.
* **A single retry pass:** `run_earnings_vol_scan()` tracks which tickers were due to be scanned (earnings within 14 days) but failed in a way a second attempt can change — not a ticker correctly skipped because its earnings aren't due yet — and returns them as `{ticker: reason}`. `run_weekend_earnings_scan()` (`scheduling/scheduler_jobs.py`) schedules a one-off job (`earnings_vol_retry_job`, ~12 minutes later, `DateTrigger`) that re-runs the scan for just those tickers. If a ticker still fails on retry, it's left for the next scheduled weekly scan — there is no further re-scheduling. This retry job is unpersisted (in-memory job store, like all jobs in this app) — a server restart within that 12-minute window silently drops it, which is an acceptable trade-off for a data-freshness nicety rather than load-bearing data.
* **Reasons:** every failure carries a short reason, shown as `ticker: reason` in the scan's warning, in the retry's warning and in the retry's Warning notification: fewer than 20 daily bars of price history, price history with no measurable volatility, an exception class raised while analysing, or `Yahoo returned no earnings dates` (Yahoo gave no answer, which may be transient).
* **Not retried:** a ticker for which Yahoo answered but holds no usable past earnings (no past date at all, or a newest past date with no stored price history around it — typical of LSE listings) can never produce a past move, so a retry cannot help. It is left out of the returned dict, written as a row without drift or Past Moves (section 2) and listed once with its reason in an INFO line of the scan. A retryable gap (`Yahoo returned no earnings dates`) writes nothing, so a transient Yahoo failure never blanks the last good row.

### 🚀 6. How to Run & Populate the Data

The Implied Move, Past Moves and drift figures on the main page are computed weekly by `weekend_earnings_vol_scan_job`. The near-earnings prediction logging and outcome backfill for the Accuracy page run daily as part of `overnight_quant_scan_job` — no separate trigger exists for those two steps, since they're small, cheap piggyback steps on an already-scheduled job.

#### Option A: Run via the Web GUI (Recommended)
If you want to pull live options data:
1. Open the Dashboard and navigate to the **⚙️ Settings** tab.
2. Scroll down to the **🔬 Quantitative Engines (Background Jobs)** section.
3. Open the **📅 Earnings Volatility Engine** card.
4. Click the **"▶️ Run Now"** button.
5. Wait a few moments (monitor the Notifications tab for completion), then navigate to the **Earnings Volatility** page on your top navbar to view the table.

*Note: As long as the scheduler is enabled in your settings, this will run automatically every weekend to prep you for the week ahead.*

#### Option B: Run via Terminal (Headless / SSH)
If you are managing the server via SSH, activate your virtual environment and run the dedicated engine script directly:

```bash
# This triggers the engine to read your portfolio/watchlist JSONs, 
# fetch the live options chains and calculate the moves.
python3 risk/earnings_vol_engine.py
```

### Option C: API Trigger (For Integrations)
You can trigger the update via a simple POST request for external automation:
```bash
curl -X POST http://localhost:8090/api/trigger-earnings-scan
```