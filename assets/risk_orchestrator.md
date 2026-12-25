# Portfolio Heat Index (Risk Orchestrator)

Synthesizes three independent risk signals — VaR, correlation, and drawdown —
into a single 0-100 Portfolio Heat Index (PHI) per account scope, plus a per-ticker Risk
Contribution tier. Mirrors `quant/quant_signals.py`'s composite "System Verdict" score, but risk-
focused and portfolio-scoped rather than per-ticker-technicals-scoped.

Page routes: `GET /portfolio-heat-index` (Reports hub), plus compact widgets on `/portfolio`
(the `"all"` scope) and `/accounts/{id}` (that account's own scope). The report page ends
with a plain-language "How to Read This Page" section explaining, in non-finance terms, the
three reasons a ticker's Risk Contribution tier can turn Yellow/Red (large share of portfolio
VaR, high correlation with another holding, proximity to its ATR stop) — added so the tooltips
on individual columns aren't the only explanation available.
Engine: `risk/risk_orchestrator_engine.py`
Scheduler jobs: `risk_orchestrator_job` (daily Mon-Fri, config `SCHEDULING.RISK_ORCHESTRATOR`),
`risk_orchestrator_digest_job` (daily Mon-Fri, config `SCHEDULING.RISK_ORCHESTRATOR_DIGEST`, §7)
DB tables: `portfolio_heat_index`, `ticker_risk_contribution`, `pretrade_check_log` (§6),
`atr_stop_history` (§7)

The orchestrator has four parts: scoring and dashboard (§1-5), the pre-trade gatekeeper (§6),
the daily rollup (§7) and critical escalations (§8).

---

## 1. Scope convention

Reuses `risk.xray_engine.resolve_scope_holdings()`'s existing scope strings rather than inventing
a new one: `"all"` (every configured source combined) or `"acct:{id}"` (one built-in Trading
account). `risk.risk_orchestrator_engine.run_scan()` computes the `"all"` scope plus one scope per
account returned by `accounts.accounts_engine.list_scope_accounts_with_values()` (the same Trading-
account picker shared with the Portfolio Tearsheet and Monte Carlo Wealth Simulator).

## 2. Formula

For each scope, `compute_portfolio_heat()` calls `risk.xray_engine.assemble_xray_report(scope)` and
reads three existing values from its `risk_metrics`:

- **VaR** — `var_95_1d` (parametric 1-day 95% VaR), expressed as a percentage of that scope's
  `portfolio_total_value`.
- **Max pairwise correlation** — `max_pairwise_correlation`, added to `assemble_xray_report()`
  alongside the pre-existing `avg_pairwise_correlation` (same off-diagonal correlation values
  already computed for the average, just also taking the max — not a second calculation pass).
- **Max drawdown** — `max_drawdown` (already computed via `risk.xray_engine.native_max_drawdown()`
  on the scope's blended return series over the trailing year), taken as an absolute percentage.

Each input is normalized to a 0-100 sub-score via linear interpolation against its own
configurable Yellow/Red threshold (0-50 below Yellow, 50-100 between Yellow and Red, clamped
at 100 beyond Red — `risk.risk_orchestrator_engine._sub_score()`). The PHI is the configured-weight
sum of the three sub-scores (default 40% VaR / 30% correlation / 30% drawdown), clamped 0-100,
then bucketed into GREEN/YELLOW/RED against configurable PHI thresholds (default 40/75).

**Missing inputs.** `_sub_score(None)` is 0, so an input that could not be computed (a single-holding
scope has no pairwise correlation; a short price history leaves no drawdown or VaR) must not be
scored: `compute_portfolio_heat()` then stores `phi_score` and `tier` as `NULL`, the tier of each
missing input as `NULL`, and starts `breakdown_json` with "Score unavailable: ... could not be
computed". The scan still stores the row, so the page can say which input is missing. A `NULL` tier
never raises a PHI Critical or Correlation Spike alert and never shows the "Risk Paused" badge; the
widgets, the report page and the Daily Rollup show "unavailable". The Risk Orchestrator Scan
notification counts such scopes separately. `_phi_and_tier()` is the one weighted-sum-and-tier
function, shared with the pre-trade check and its reduced-size search (§6), so a suggested size is tiered on the same 2-dp rounded score as the verdict.

## 3. Ticker Risk Contribution

For every ticker held in the `"all"` scope, `compute_ticker_risk_contributions()` derives the
same three-input, same-formula tier using ticker-level inputs instead of portfolio-level ones:

- **Marginal VaR contribution** — this ticker's `marginal_risk_contribution` (the Euler/
  marginal risk decomposition `assemble_xray_report()` already computes per holding) as a
  percentage of the sum of all holdings' marginal contributions.
- **Max pairwise correlation** — this ticker's own highest correlation with any other current
  holding (also added to `assemble_xray_report()`'s per-holding payload alongside the scope-
  wide max above). Only measured pairs count; a holding with no measured pair has a `NULL` max
  pairwise correlation, so its Risk Contribution score is unavailable.
- **Stop distance** — `(current_price - stock_signals.atr_stop_loss) / current_price`, a
  cheap calculation; a smaller (or negative) distance is riskier, so it's inverted before
  normalizing against the drawdown thresholds.

A ticker whose marginal VaR share, correlation or stop distance is missing (no ATR stop, or too
little history for a correlation) gets `risk_score` and `risk_tier` `NULL`, shown as N/A on the
Portfolio "Heat Index" column, the Stock Detail row and the report table, for the same reason as
the scope PHI above.

Both tables (`portfolio_heat_index`, `ticker_risk_contribution`) are latest-snapshot only —
no history — matching the style of `xray_correlation_matrix`/`market_pulse_cache`.
`risk.risk_orchestrator_engine.get_ticker_risk_contributions(limit=None)` is the one reader of the
per-ticker table (highest `risk_score` first, then ticker); `GET /api/risk-orchestrator/status`
and the MCP Server's `get_heat_index` tool both read through it.

## 4. Visual-only "circuit breaker"

When the `"all"`-scope PHI is Red, `pages.page_helpers.get_all_scope_heat_tier()` drives a
presentational-only warning badge ("RISK PAUSED") next to any BUY-flavored `overall_signal`
on the Portfolio, Watchlist, and Stock Detail pages. This is deliberately **not** a blocking
mechanism — the app has no trade execution to block, so "halting new buys" is a visibility
change only, not a gate on Position Sizing.

## 5. Settings

Settings → Position Sizing Defaults / X-Ray Allocation Targets column → "Risk Orchestrator"
card: enable/schedule time, the three weights (must sum to 100%), and the four threshold
pairs (PHI, VaR%, Max Correlation, Drawdown%). All default to the values above.

## 6. Pre-Trade Gatekeeper (Pillar A)

An on-demand, advisory-only what-if check surfaced in the Stock Detail page's Position Sizing
(Risk Parity) panel: as the user adjusts Account Size / Risk per Trade / Stop Multiple, the panel
also asks "if I added this position's value to my portfolio right now, what would happen to my
VaR and correlation risk?" — using the exact same thresholds/weights as the passive PHI dashboard
above, not a parallel scoring system. `GET /api/risk-orchestrator/pretrade-check` (see
`assets/api_reference.md` §30) wraps `risk.risk_orchestrator_engine.evaluate_pretrade_check()`.

**What's simulated vs. reused.** `risk.xray_engine.simulate_scope_with_hypothetical_holding(scope,
ticker, additional_value)` recomputes only the VaR and max-pairwise-correlation halves of
`risk_metrics` — it adds a synthetic holding to the scope's weight vector, sources that ticker's
own return series (preferring the cached `xray_returns_cache` row for an already-held ticker,
falling back to a live parquet read via `fetch_close_returns_from_parquet()` for one that isn't),
computes its correlation against every other currently-held ticker (from the cached correlation
matrix where available, or a fresh pairwise correlation against the cached series otherwise), and
re-derives the same `Sigma_ij = vol_i * vol_j * rho_ij` / parametric-VaR math `assemble_xray_report()`
already uses. **Max drawdown is deliberately not re-simulated** — it needs a full historical
portfolio-return blend, not just a covariance recompute — so `evaluate_pretrade_check()` reuses the
scope's current (unmodified) `max_drawdown` for that sub-score.

**Verdict.** The three sub-scores (recomputed VaR/correlation + reused drawdown) feed the same
`_sub_score()`/`_tier_for()` normalization as PHI, producing an `approve` / `warn` / `reject`
verdict from the resulting GREEN/YELLOW/RED tier, plus `breached_constraint` naming the worst RED
sub-metric (falling back to the worst YELLOW one if nothing is RED) and `red_constraints` listing every RED input. **Already Red.** `phi_score_before`/`tier_before` give the scope's Heat Index before the addition, recomputed the same way as the score after the addition (`simulate_scope_with_hypothetical_holding()` at zero size, so both cover the same holdings; it can differ slightly from the stored Heat Index), with the same drawdown and thresholds, `null` when an input is missing. When the tier before is RED and the addition lowers the score (any decrease at 2 decimals) while it stays RED, the verdict is `warn` rather than `reject`, so a trade that reduces risk is not rejected for leaving the account Red; a RED result that does not lower the score, or that starts below RED, is `reject`. On `warn`/`reject`, a binary
search (`risk.risk_orchestrator_engine._suggest_reduced_value()`, ≤6 iterations) finds the largest
smaller `value` that resolves to a better tier, returned as `suggested_reduced_value` — `null` when
no smaller size helps (e.g. the breach is driven by `Drawdown`, which doesn't move with this
position's size). **No verdict from missing inputs.** `_sub_score(None)` is 0, so a VaR, correlation or drawdown input that could not be computed would read as zero risk and give `approve`. In that case `evaluate_pretrade_check()` returns `verdict`, `tier`, `phi_score`, `breached_constraint` and `suggested_reduced_value` as `null`, the tier of each missing input as `null`, and `unavailable_inputs` naming the missing ones (`data_warnings` still says why). The route passes this on and logs the row with verdict `unavailable`; the Stock Detail panel shows "No verdict" with the missing inputs as its reason; the MCP tool reads the same fields. Like the PHI Red badge, the verdict is **advisory only**: this app has no trade
execution to actually block a purchase.

**Second caller.** The MCP Server's `pretrade_check` tool calls `evaluate_pretrade_check(..., read_only=True)` directly and never logs: the log write lives in the route, not the engine. `read_only` reaches `simulate_scope_with_hypothetical_holding()` and stops the price-history loader from fetching or queueing a refresh for a ticker with no parquet on disk (it then gets the no-usable-history warning); the route keeps the default `read_only=False`. The result also carries `risk_cache_date`, the date of the X-ray risk cache the baseline report read.

**Correlation of a candidate.** `risk.xray_engine.candidate_correlations(scope, tickers)` gives each ticker's correlation with the scope's weighted portfolio return series and with its most correlated holding, from the same cached series, trailing year and local-currency returns as the Heat Index, for the MCP Server's `find_candidates`. All candidates are correlated in one vectorised pass (`overlap_correlation_matrix()`). A pair needs at least 30 shared days; fewer, or no price history, gives `null`, never a neutral `0.0`. It reads stored price files only and does not simulate VaR or the verdict.

**Audit trail.** Every check call from the route is logged to `pretrade_check_log` (ticker, scope, proposed
value, verdict, breached constraint, PHI score, VaR%, max correlation, suggested reduced value,
timestamp; verdict `unavailable` when no verdict could be computed) — append-only, since the same ticker can be checked many times a day as the user
adjusts size on the panel, unlike the snapshot-only `portfolio_heat_index`/`ticker_risk_contribution`
tables above.

## 7. Daily Rollup (Pillar C1)

A once-daily digest notification — the app's first true digest-style notification, as opposed
to every other `NOTIFICATION_SOURCES` entry which fires once per discrete event. Composed by
`risk.risk_orchestrator_engine.build_daily_digest()`, dispatched by the `risk_orchestrator_digest_job`
scheduler job (default Mon-Fri 23:20 local, ten minutes after `risk_orchestrator_job` itself) via
`notifications.notification_engine.notify("risk_orchestrator_digest", ...)` — never a direct
`notifications.nextcloud_talk.send_text_message()` call, per AGENTS.md rule 9.

**Content.** Reads only already-persisted data — it does not recompute anything:
- Current PHI (score + tier) and VaR% of equity per account scope, from `portfolio_heat_index`.
- Any held or watched ticker (`db.helpers.get_portfolio_watchlist_tickers()`) whose `atr_stop_loss` rose since the prior trading day. `atr_stop_history` holds the whole scored universe, and a stop (`price − k·ATR`) rises with the price, so an unscoped comparison lists thousands of tickers on a rising day.

**Two texts.** `build_daily_digest()` returns the full `message` (every rising stop, stored as the in-app row and logged) and a short `talk_message` (the Portfolio Heat Index lines, the number of rising stops and the `RISK_DIGEST_TALK_TOP_MOVERS` largest by percentage rise). The job passes the short one to `notify()` as `nextcloud_text`, so the Nextcloud Talk copy stays under Talk's 32,000-character limit.

**"Since the last rollup" without depending on the rollup having run.** `stock_signals.atr_stop_loss`
is latest-value-only, so a separate table, `atr_stop_history` (`ticker`, `date`, `atr_stop_loss`,
composite PK), is written alongside it in `quant/quant_signals.py`'s `save_to_db()` on every quant scan.
`risk.risk_orchestrator_engine._tickers_with_rising_stop()` compares the two most recent **distinct
dates present in the table** (not "yesterday" by wall-clock date, and not "the last time this job
ran") — so a missed scan or a missed digest run never permanently hides a stop move; the next
successful comparison always uses whatever two most-recent snapshots actually exist.

**No data yet.** If `portfolio_heat_index` is empty (the Risk Orchestrator Scan hasn't run yet),
`build_daily_digest()` returns `{"message": None, ...}` and the job logs an informational
"skipping" status instead of sending an empty digest.

**Settings.** Same "Risk Orchestrator" card as above — a nested "Daily Rollup" panel with its own
enable toggle and run time (`SCHEDULING.RISK_ORCHESTRATOR_DIGEST`), independent of the scan's own
schedule.

## 8. Critical Escalations (Pillar C2)

Instant Nextcloud/in-app alerts for three computed severity conditions, each dispatched through
`notifications.notification_engine.notify()` and deduplicated via the shared `IntradayOrchestrator._evaluate_alert_gate()`
worsened/recovered/cooldown model (AGENTS.md rule 19) — **not** the daily gate AI Contagion uses or
the presence ledger HoldingLimit uses, since PHI/correlation/stop-distance are all computed severity
scores that can worsen or recover, not fixed user-set thresholds:

1. **PHI Critical** (`risk_orchestrator_phi_critical`) — a scope's PHI tier reaches RED.
2. **Correlation Spike** (`risk_orchestrator_correlation_spike`) — a scope's max pairwise
   correlation tier reaches RED.
3. **Stop Breach** (`risk_orchestrator_stop_breach`) — a held ticker's live price falls to or
   through its `stock_signals.atr_stop_loss`.

**Cadence.** PHI Critical and Correlation Spike are evaluated once daily, immediately after
`risk_orchestrator_job`'s scan persists `portfolio_heat_index` — `scheduling.scheduler_jobs._fire_risk_orchestrator_critical_alerts()`
reads back every scope via `risk.risk_orchestrator_engine.get_critical_scopes()` and fires per RED
scope. Stop Breach runs on the existing 5-minute `alerts/intraday_orchestrator.py` scan loop, since a
price can cross a stop far faster than the daily schedule — checked in the same per-ticker pass
as `_check_holding_limits()`, for held tickers only (not Watchlist-only target rows).

**Gate polarity.** `_evaluate_alert_gate()` needs a "worsening vs. recovery" direction per engine:
`AtrStopBreach` mirrors Crash (falling further below the stop is worsening; rising back above it
is recovery — `current_price` here is a real price). `PhiCritical`/`CorrelationSpike` mirror
Moonshot (rising further is worsening; falling back is recovery — `current_price` here carries the
PHI score / max-correlation value, not a price, the same substitution TrapMonitor already uses
for `ema_distance`).

**Settings.** One shared cooldown block, `NOTIFICATIONS.RISK_ORCHESTRATOR_ALERTS` (enable,
cooldown minutes, retrigger %, rearm %), covers all three conditions — split into per-condition
blocks only if real usage shows they need to diverge. Configured in the same "Risk Orchestrator"
settings card as the PHI thresholds/weights above.
