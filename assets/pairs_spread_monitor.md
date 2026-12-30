# Pairs Spread Monitor

The Pairs Spread Monitor shows how far the price gap between two correlated tickers is from
its own average over the trailing year. It is context, not a trading signal: the app does not test
whether such gaps close, and many never do. Every other alert engine in this app (Trap Monitor, Bubble Radar, AI Contagion,
Crash/Moonshot) evaluates one ticker at a time; this is the only engine that evaluates the
*relationship* between two tickers.

Page route: `GET /pairs-spread` (linked from the Reports hub, `/reports`)
Engine: `tools/pairs_spread_engine.py`
Scheduler job: `pairs_spread_monitor_job` (Portfolio + Watchlist scope only)
DB table: `pairs_spread_results`

---

## 1. Scope: Portfolio + Watchlist vs Universe

The page has a scope toggle, and every scan (scheduled or on-demand) is tagged with one:

- **Portfolio + Watchlist** (`SCOPE_PORTFOLIO_WATCHLIST`) — `accounts.accounts_engine.get_combined_holdings().keys()`
  ∪ `db.database.get_watchlist_tickers()`. Small, fast, runs on the nightly schedule, and is the only scope that can alert (§5).
  Mirrors `alerts/insider_engine.py`'s portfolio+watchlist union — not Trap Monitor's proxy-basket
  pattern, since Pairs Spread Monitor has no concept of a fixed proxy basket.
- **Universe** (`SCOPE_UNIVERSE`) — the full market universe via `db.helpers.get_universe_tickers()`
  (the same `market_universe` table the nightly Quant Scan covers, ~thousands of tickers).
  **On-demand only** — no scheduled job, triggered from the page (`POST /api/pairs-spread/run-universe`
  → `scheduling.scheduler_jobs.run_pairs_spread_universe_scan()` through `run_manual_job`, not an
  APScheduler job; a second click while a scan runs is refused with 409). Represented in the
  Workflow Monitor as the `pairs_spread_universe_source` `non_job` entry, not a schedulable job. **Never fires alerts** — see §5.

`pairs_spread_results.scope` keeps the two scopes' rows from clobbering each other: each scan
does `DELETE FROM pairs_spread_results WHERE scope = ?` before inserting, and `pair_key` is
itself scope-prefixed (`"{scope}:{ticker_a}:{ticker_b}"`) so the same pair can independently
exist in both scopes' result sets without a primary-key collision.

## 2. Pairing

1. **Currency bucketing** — each ticker's currency is read from `stock_signals.currency` via
   the shared `db.helpers.get_ticker_currency_map()` (also used by Trap Monitor), normalized so
   `GBp` (LSE pence) and `GBP` collapse to the same bucket. Only tickers in the same currency
   bucket are ever paired; a ticker with no `stock_signals` row (not yet scanned) is dropped
   from the universe entirely.
2. **Correlation filter** — within each currency bucket, daily-return correlation is computed
   via `risk.xray_engine.fetch_close_returns_from_parquet()` (the same parquet-backed helper
   `xray_risk_cache_job` uses — reused rather than re-derived, per the shared-helper rule) over
   the trailing 252-day window (weekdays only; a holding with no price on a day keeps its last close
   for up to 5 days, `assets/portfolio_xray.md` section 5), then `.corr(min_periods=60)` — vectorized across the whole
   bucket in one call. A pair survives only if `correlation >= CORRELATION_THRESHOLD`
   (config, default 0.7). Strongly negative pairs, such as a share and its inverse ETF, are left out:
   the gap between two prices that move in opposite directions trends and has no level to return to.
3. **Per-bucket price cache** — for the surviving pairs' spread math (§3), each ticker's own
   close series is loaded from parquet **at most once per bucket**, cached in a plain dict and
   reused across every pair it appears in (`PairsSpreadEngine._scan_bucket`'s `price_cache`).
   This matters a lot at Universe scale: a naive per-pair reload would mean O(pairs) parquet
   reads rather than O(tickers) — for a large single-sector currency bucket where correlations
   run high (common during broad rallies/selloffs), the number of surviving pairs can be many
   times the number of tickers, so re-reading per pair rather than per ticker would turn an
   already-expensive on-demand scan into an intractable one.

## 3. Spread Z-Score

For each surviving pair `(a, b)`, using each ticker's (cached) trailing-252-day close series:

1. Align on common trading dates.
2. Compute the **log-spread**: `log(close_a) - log(close_b)`. A log ratio (not a raw price
   difference) is currency-unit-invariant — it doesn't matter whether either leg happens to be
   quoted in pence or pounds, only how the two prices move *relative* to each other, so no GBX
   pence-to-pounds conversion is needed anywhere in this engine.
3. Take that window's own mean and standard deviation (not a shorter rolling sub-window — the
   z-score is against the pair's trailing-year average gap).
4. `z = (last_log_spread - mean) / std`.

`direction_text()` writes `direction` from each share's price change between the first and the last
shared day (closes are adjusted, so dividends are included), not from the z-score:

| Case | Text |
|---|---|
| Both rose | `A has risen more than B over the past year` |
| Both fell | `A has fallen less than B over the past year` |
| One rose, one fell | `A has risen and B has fallen over the past year` |
| Equal change | `A and B have changed by the same amount over the past year` |

With fewer than 240 shared days (`FULL_YEAR_MIN_DAYS`) the text says `over the past N trading days`.
The sign of `z` says which side of its *average* the gap is on, so it can point the other way from
`direction`.

`gap_note()` writes the text shown with a pair on the chart and in the alert. At or above the z-score
threshold it starts with "Today's gap is far from its average over the past year." (or `over the past N trading days`); below it, it states the
z-score and the threshold. Both end with "The app does not test whether such gaps close, and many
never do. It is not a sign that either share is cheap or expensive.", which the page also shows
above the table. No text calls a share rich or cheap: a z-score of a price ratio is no valuation.

## 4. Storage & Company Name Enrichment

`pairs_spread_results` holds **one row per (scope, pair), latest scan only** — full-replaced
per scope on every scan (not upserted), so a pair that drops out of the correlation threshold
disappears from that scope's results rather than lingering with a stale `scan_ts`. The
underlying log-spread/price time series is never persisted (heavy time-series data belongs in
Parquet, not SQLite, per the app's dual-storage rule) — `build_chart_series()` recomputes it on
demand from parquet for the chart endpoint.

Company names are **not** stored on `pairs_spread_results` — `GET /api/pairs-spread/results`
joins them in at read time via `db.helpers.get_company_names()` (batch query against
`stock_signals.company_name`), consistent with how the rest of the app avoids duplicating
slowly-changing reference data into every table that references a ticker.

## 5. Alerting (Portfolio + Watchlist scope only)

`run_pairs_spread_monitor_job()` (`scheduling/scheduler_jobs.py`) runs a `SCOPE_PORTFOLIO_WATCHLIST` scan
and saves the results. Alerts are sent only when `NOTIFICATIONS.PAIRS_SPREAD_MONITOR_ALERTS.ENABLED` is
on (off by default: an unusual gap is no evidence that it will close); the scan keeps feeding the page
either way, and the job's status row says when alerts are off. With alerts on, the job calls, for every pair with `abs(zscore) >= ZSCORE_THRESHOLD` (config, default 2.0),
`IntradayOrchestrator._evaluate_alert_gate("PairsSpreadMonitor", pair_key, abs(zscore), reason, conn)`
before dispatching via `notifications.notification_engine.notify("pairs_spread_alert", ...)`.

- **Composite key:** `alert_state`'s primary key is `(engine, ticker)`, so a pair-scoped
  condition uses the scope-prefixed `pair_key` (`"{scope}:{ticker_a}:{ticker_b}"`) in the
  `ticker` column — the same composite-key pattern Position Targets (HoldingLimit) uses for its
  `{account_id}:{ticker}:{direction}` key.
- **Reason text:** the gate hashes the reason, so it holds only the side of the average
  (`PAIRS SPREAD ABOVE|BELOW AVERAGE`). The `direction` sentence stays out of it, because it can
  change from "risen" to "fallen" while the gap does not move, which would repeat the alert.
- **Message:** the feed and Nextcloud Talk texts both carry `direction` and `gap_note()`, so MCP
  `get_alerts` returns them too.
- **Severity value:** `abs(zscore)` is passed as the gate's `current_price` argument — a genuine
  numeric magnitude, not `None`, so the standard worsened/recovered/cooldown model can
  distinguish real widening from a stale re-run of yesterday's result (see AGENTS.md rule 19).
  This engine uses the **default** gate model, not the presence-ledger gate reserved for
  static thresholds like Position Targets.
- **Notification source:** `pairs_spread_alert` (job `pairs_spread_monitor_job`), routed
  log/in-app by default — Nextcloud Talk is opt-in via Settings → Notification Settings.
- **Universe scope never alerts.** `run_pairs_spread_universe_scan()` calls `engine.run_scan()`
  and saves results; it never touches the alert gate or `notify()`. The dedup/cooldown model
  assumes a recurring scan cadence (that's what "cooldown" and "re-arm" are measured against) —
  a one-off manually-triggered scan the operator may not repeat for weeks doesn't fit that
  model, and firing alerts off a scan nobody asked to be alerted from would be surprising.

## 6. Configuration

Settings → Tools → **Pairs Spread Monitor** (`templates/settings/_tools.html`,
`pairs-spread-monitor-card`) — this card governs the scheduled Portfolio + Watchlist scan only;
the Universe scan has no schedule/config, it's triggered directly from the page:

| Field | Config key | Default |
|---|---|---|
| Enabled | `SCHEDULING.PAIRS_SPREAD_MONITOR.ENABLED` | on |
| Active Days | `SCHEDULING.PAIRS_SPREAD_MONITOR.DAYS` | Mon–Fri |
| Scan Time (local tz) | `SCHEDULING.PAIRS_SPREAD_MONITOR.TIME` | `23:00` |
| Correlation threshold | `SCHEDULING.PAIRS_SPREAD_MONITOR.CORRELATION_THRESHOLD` | `0.7` |
| Z-score threshold | `SCHEDULING.PAIRS_SPREAD_MONITOR.ZSCORE_THRESHOLD` | `2.0` |
| Enable alerts | `NOTIFICATIONS.PAIRS_SPREAD_MONITOR_ALERTS.ENABLED` | off |
| Alert cooldown (min) | `NOTIFICATIONS.PAIRS_SPREAD_MONITOR_ALERTS.COOLDOWN_MINUTES` | `120` |
| Retrigger % move | `NOTIFICATIONS.PAIRS_SPREAD_MONITOR_ALERTS.RETRIGGER_PERCENT` | `15.0` |
| Re-arm % recovery | `NOTIFICATIONS.PAIRS_SPREAD_MONITOR_ALERTS.REARM_PERCENT` | `50.0` |

The correlation/z-score thresholds are shared by both scopes (one engine config, no separate
Universe-specific thresholds) — keeping this simple was a deliberate choice over adding a
second set of tunables for a scope that's used occasionally and on demand.

The scheduled scan has no data dependency on `xray_risk_cache_job`, so the order of the two jobs
does not matter (Pairs Spread Monitor computes its own correlation matrix independently, since its
Portfolio + Watchlist universe includes Watchlist tickers that `xray_correlation_matrix` —
holdings-only — does not cover, and its Universe scope isn't something `xray_engine` covers at
all).

## 7. Chart

Clicking a pair row opens a Bootstrap modal (`#psm-chart-modal`) — not an inline block on the
page — showing both tickers' prices **indexed to 100 at the start of the trailing window**
(`GET /api/pairs-spread/chart/{ticker_a}/{ticker_b}`, `build_chart_series()`), alongside a small
correlation/z-score stat readout, the direction and the gap note (§3). An indexed-price overlay is used instead of the raw log-spread line
because two prices moving apart is immediately legible at a glance, where
an abstract spread value/z-score line requires the reader to already understand the metric.

Two implementation details worth knowing if touching this chart again:
- The chart only renders **after** the modal's Bootstrap `shown.bs.modal` event fires, not on
  click — Plotly cannot size correctly into a `display: none` container, which a Bootstrap
  modal's body is until it's actually shown.
- Before rendering into the modal's chart div for a *different* pair, the JS calls
  `Plotly.purge()` on it first. Reusing the same target element across multiple `Plotly.newPlot()`
  calls without purging first corrupts Plotly's internal per-element bookkeeping (it was left
  out of sync by a raw `innerHTML` reset), which reproduced as: first pair's chart renders fine,
  every subsequent pair click renders nothing into the same element.

## 8. Deliberate Simplifications

- **No cointegration test or half-life.** The z-score is not evidence that a gap closes: two unrelated
  random walks also bring a rolling z-score back to zero most of the time, because the average moves
  towards the price. The app therefore says that it does not test for this instead of implying it. In simulations with one
  year of data, unrelated random walks are beyond 2 standard deviations on about 15% of days. In a
  separate simulation with a 60-day window, the z-score of a random walk was back at zero within 60 days of
  first reaching 3 in about 77% of cases. One year is also too short for a cointegration test, which
  then often misses gaps that do close.
- **What published tests say.** E. Gatev, W. Goetzmann and K. G. Rouwenhorst (2006), Review of Financial
  Studies 19(3), [doi:10.1093/rfs/hhj020](https://doi.org/10.1093/rfs/hhj020), found profits in US pairs. D. A. Bowen and
  M. C. Hutchinson (2016), European Journal of Finance 22(14),
  [doi:10.1080/1351847X.2014.953698](https://doi.org/10.1080/1351847X.2014.953698), found risk-adjusted UK returns
  generally not significantly different from zero once risk may change over time. Both choose pairs in another way than
  this page, so neither says whether its gaps close.
- **Same-currency pairs only.** No cross-currency pairing, and therefore no FX conversion
  anywhere in this engine — a cross-currency pair's ratio would otherwise conflate genuine
  equity-relationship divergence with FX-rate movement.
