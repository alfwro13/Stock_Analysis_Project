# Sector-Relative Momentum

Sector-Relative Momentum answers "is this stock beating its own sector?". For every equity it compares the stock's cumulative return over the last 63 or 126 trading sessions with the median return of its sector peers, and ranks the stock inside that peer group. It measures strength against **peers**, not against the market — that is what `rel_strength_5d` / `rel_strength_20d` (ticker return minus SPY return) already do. It is not a forecast, and it is not blended into any other score.

Page route: `GET /sector-relative-momentum` (Reports hub card)
Engine: `quant/sector_relative_momentum_engine.py`
Job: `sector_relative_momentum_job` (Settings → Sector-Relative Momentum card; enabled by default; no schedule of its own: it starts when the Quantamental Analysis Engine has stored the universe bars)
DB table: `sector_relative_momentum_results`
Shared helper: `helpers.price_history_helpers.session_window_returns()`
Endpoints: `GET /api/sector-relative-momentum/results`, `POST /api/sector-relative-momentum/run` (see `assets/api_reference.md` §31)

---

## 1. Peer pool and cohorts

- **Peer pool:** every `stock_signals` row whose `quote_type` classifies as an Equity (`helpers.fundamentals_helpers.get_instrument_type`), with a known sector and quote currency, not on the Ignored Tickers list and inside the Quant Scan scope (`QuantEngine._scan_scope()`; with Freetrade Only Mode on, a stock Freetrade does not list is a peer only when it is held, watched, traded or on the Markets page, because its price history is not refreshed). ETFs, funds and indices are never ranked and never counted as peers.
- **Reference pool is independent of the rows displayed.** Peers always come from the whole pool, so adding a ticker to the Watchlist never changes anyone else's score. Portfolio + Watchlist is only a display filter on top.
- **Cohort = sector x currency.** The sector is Yahoo's sector from `stock_signals.sector`; `Unclassified`, `Unknown`, `None` and blank count as missing. The currency is the quote currency with LSE pence and pounds (GBp/GBX/GBP) collapsed into one `GBP` bucket (`utils.normalize_currency_bucket`), so returns are comparable without FX conversion and LSE and US calendars are never mixed.
- **No unadjusted splits.** A ticker whose stored history looks like a reverse split Yahoo never adjusted (`quant.indicators.looks_like_unadjusted_split()`) is neither ranked nor counted as a peer, because its return over the jump is an artefact; it is reported as `unadjusted_split`, stored for every such ticker so the universe view states the reason. The check reads the stored history itself, because some tickers of the pool are never quant-scanned.
- **Minimum 5 other peers.** A cohort of fewer than 6 eligible members scores nobody; each member is reported as `small_cohort` with its peer count.

## 2. Calculation

For each cohort and window (63 or 126 sessions):

1. **Cohort calendar.** A date counts as a session only if at least 50% of the cohort has a close that day. The window is the last `sessions + 1` such dates (`sessions` returns), and the last one is the as-of date. A date only a few members traded never becomes the as-of date.
2. **Eligibility.** A member needs closes on both window endpoints and on at least 90% of the window's dates. Others are reported as `insufficient_history`; nothing is back-filled from later data.
3. **Own return** `R_i = close(as_of) / close(start) - 1`, from the adjusted daily closes already in `data/historical/*.parquet`.
4. **Leave-one-out peer return** `R_peers = median of the other eligible members' R`, excluding the stock itself. The median keeps one extreme performer from skewing every peer return. (Upstream FinRL-X includes the asset in its own group return; excluding it avoids self-influence in small cohorts.)
5. **Relative return** `relative_return_pp = 100 x (R_i - R_peers)` — percentage points.
6. **Rank and percentile.** Rank 1 is the strongest, ties broken by ticker. Percentile is `(average ascending rank - 1) / (n - 1) x 100`, so ties share a percentile and 100 is strongest.

The job fetches no price data and queues no refresh. `_load_close()` reads the stored closes through the shared `helpers.price_history_helpers.load_daily_close(read_only=True)`; a ticker with no parquet is `no_history`. The files come from the nightly Quantamental Analysis Engine: its universe step refreshes the daily history of every `stock_signals` ticker outside the Portfolio/Watchlist/Accounts/Markets set in one run (see section 5), so every cohort is read from the same night's download. Queued single-ticker refreshes are not relied on: they are throttled to a fraction of the pool per day and a partial refresh would leave stale tickers out of their cohorts.

## 3. Storage and freshness

`sector_relative_momentum_results`, primary key `(ticker, window_sessions, as_of_date)`. Scored rows are stored for the whole pool, and the universe view lists only the rows of the newest run; unavailable-reason rows (`no_metadata`, `not_equity`, `no_sector`, `no_currency`, `no_history`, `insufficient_history`, `unadjusted_split`, `small_cohort`) only for Portfolio/Watchlist tickers, except `unadjusted_split`, which is stored for every ticker. A scored row carries its own cohort's as-of date; every unavailable-reason row of a run carries the newest as-of date among the run's scored rows (the whole run's date when nothing was scored), so a small cohort on a later calendar never stamps a ticker newer than the scores. The `currency` column holds the cohort bucket, unavailable-reason rows included when a currency is known (NULL for `no_metadata`, `no_currency` and `not_computed`). The report rows (`quant.sector_relative_momentum_engine.get_report_rows()`) return it as `cohort_currency` and fill `currency` with the instrument's own quote currency (`GBp` stays pence) and `exchange` with the shared report exchange label (`reports.reports_engine.exchange_label_sql()`), with company name, currency and exchange read through `reports.reports_engine.get_listing_labels()`. A rerun with the same as-of date replaces the row and refreshes its `computed_at`. After each run rows whose `computed_at` is more than 30 days old are deleted, so a cohort's current row survives however old its as-of date is, while superseded as-of dates and tickers that left the pool age out. Pruning by as-of date relative to the newest as-of in the run would be wrong: a cohort with stale parquet trails by weeks, and that rule would delete every scored row it had just written. Each run stamps a short `input_revision` digest of the window's scored inputs.

Every reader (the report, the Portfolio and Watchlist columns, the AI prompt) takes only the rows of the newest run (the newest `computed_at`), and cohort members come from that same run, so a ticker the run left out keeps no earlier rank. It has no rank, and the report's Portfolio + Watchlist view shows it as `not_computed`, never a neutral zero.

## 4. Where it is shown

- **Reports → Sector-Relative Momentum** — scope toggle (Portfolio + Watchlist / Universe) and window toggle (63 / 126 Sessions).
- **Portfolio and Watchlist optional columns** (category "Sector-Relative Momentum"): `sector_rel_mom_63`, `sector_rel_rank_63`, `sector_rel_mom_126`, `sector_rel_rank_126` — see `assets/configurable_columns.md`.
- **AI prompt** — `ai_prompts.ai_engine._get_sector_peer_context()` reads the persisted 63-session standing (rank, percentile, LEADER / MID-PACK / LAGGARD, strongest and weakest cohort members) rather than ranking `rel_strength_20d` itself. One calculation, three surfaces, identical numbers.

The Reports card "Relative Strength Leaders" is unrelated: it is an RSI / MACD screen of stocks above their 50-day SMA.

## 5. Scheduling and the Workflow Monitor

`JOB_GRAPH["sector_relative_momentum_job"]` consumes `historical_parquet` and `stock_signals` (written by the Quantamental Analysis Engine, default 21:20) and produces `sector_relative_momentum_results`. The Quantamental Analysis Engine's universe step (about 10,000 tickers in 250-ticker batches, no live bars) runs after the engine's own work and takes about an hour and a half when Yahoo does not rate-limit it (about 27 minutes for the US batches, which start at least 75 s apart, and about an hour for the listings outside the US, whose price repair makes a batch take longer than that gap) and about two minutes more for each rate-limit pause and for the retry of tickers Yahoo did not answer, and then come the fundamentals refresh (about 8-10 minutes, an estimate, on the run a week when most dumps fall due) and the Quant Scan of that pool (it writes the pool's `stock_signals` rows from the new bars); the market caps of all universe stocks are stored last, and the job starts after the Quantamental Analysis Engine's run, once that universe step has finished without error, so it always scores the bars the pipeline has just stored and never the previous session's. If the universe step fails, the job does not run and the stored scores keep their earlier as-of date. The job is enabled by the Settings switch only (`SCHEDULING.SECTOR_RELATIVE_MOMENTUM.ENABLED`); it has no `DAYS` or `TIME`, no cron trigger, and so no row on the Job Scheduling Timeline. The Workflow Monitor shows it as a chained node (`JOB_GRAPH` key `chained_from`) after the Quantamental Analysis Engine, enabled or disabled by that switch, and the Master APScheduler Matrix lists it as "After Quantamental Analysis Engine". The Settings card (`#sector-relative-momentum-card`) has the enable switch and a Run Now button. The chained run starts after the Quantamental Analysis Engine's own run is recorded (`scheduling.scheduler_engine.chain_after_run()`), so the engine's recorded duration, finish time, average runtime, Job Scheduling Timeline length and overlap checks exclude it and the engine is not busy while the chained run works. The chained run takes the engine's trigger source: a manual pipeline run gives a manual run in the run history. The Workflow Monitor node is red "overdue" when the engine succeeded after this job's last run and more than max(1 hour, 2 x its average runtime) has passed (`chained_from_last_success` in the node); a never-run node reads "is enabled and runs after Quantamental Analysis Engine". A failed run reports through its own status notification and never marks the Quantamental Analysis Engine failed. Notifications use the standard scheduled-job status row; the job fires no alerts.

## 6. Limits

- The daily cache is about 2 years deep, which comfortably covers 126 sessions plus warm-up; a ticker with a shorter history is `insufficient_history`.
- Sector and currency are today's classification, so a window covering a reclassification uses the new sector throughout.
- Sectors are Yahoo's coarse GICS-style groups; a large sector can hold very different businesses.
- Cohorts are formed from tickers the app already tracks (`stock_signals`), not the whole listed market.
- The peer return is a **median** (the plan proposed an equal-weighted mean; the operator chose the median because a single extreme performer, for example a penny stock up several hundred percent, would otherwise lift every member's peer return). Because the median of the others shifts slightly as each stock is left out, rank follows relative return, which can differ marginally from the order of own returns.
- A member whose last cached bar is older than the cohort's as-of date (halted, delisted, or a stale cache) is dropped as `insufficient_history` rather than being carried forward.
