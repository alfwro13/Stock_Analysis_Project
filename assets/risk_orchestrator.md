# Portfolio Heat Index (Risk Orchestrator)

Synthesizes three independent risk signals — VaR, correlation, and drawdown —
into a single 0-100 Portfolio Heat Index (PHI) per account scope, plus a per-ticker Risk
Contribution tier. Mirrors `quant/quant_signals.py`'s composite Quant Score, but risk-
focused and portfolio-scoped rather than per-ticker-technicals-scoped.

Page routes: `GET /portfolio-heat-index` (Reports hub), plus compact widgets on `/portfolio`
(the `"all"` scope) and `/accounts/{id}` (that account's own scope). The report page ends
with a plain-language "How to Read This Page" section explaining, in non-finance terms, the
three reasons a ticker's Risk Contribution tier can turn Yellow/Red (high Risk Share,
high correlation with another holding, proximity to its ATR stop), so the tooltips on
individual columns are not the only explanation available.
Engine: `risk/risk_orchestrator_engine.py`; the VaR and correlation measures are in
`risk/current_risk.py`
Scheduler jobs: `risk_orchestrator_job` (daily Mon-Fri, config `SCHEDULING.RISK_ORCHESTRATOR`),
`risk_orchestrator_digest_job` (daily Mon-Fri, config `SCHEDULING.RISK_ORCHESTRATOR_DIGEST`, §7)
DB tables: `portfolio_heat_index`, `portfolio_heat_index_history`, `ticker_risk_contribution`, `pretrade_check_log` (§6),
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
reads three values from its `risk_metrics`. All are measured in `BASE_CURRENCY` (a price line in
another currency includes its exchange-rate move; `assets/portfolio_xray.md`, section 3).

| Input | What it is | Yellow / Red limit (`THRESHOLDS` keys) |
|---|---|---|
| **VaR (95%, 1-day, recent volatility)** | `var_95_1d` as a percentage of the scope's `portfolio_total_value` | 2% / 4% (`VAR_PCT_YELLOW`, `VAR_PCT_RED`) |
| **Risk-Weighted Correlation** | `weighted_correlation`, 0 to 1 | 0.5 / 0.75 (`WEIGHTED_CORR_YELLOW`, `WEIGHTED_CORR_RED`) |
| **Max drawdown** | `max_drawdown` of today's mix over the last 252 trading days, as an absolute percentage | 10% / 20% (`PORTFOLIO_DRAWDOWN_PCT_YELLOW`, `PORTFOLIO_DRAWDOWN_PCT_RED`) |

A saved `THRESHOLDS` block is merged over the defaults, so a key it does not hold takes its default.

**Sub-score and score.** Each input becomes a 0-100 sub-score by linear interpolation against its
limits (0-50 up to Yellow, 50-100 from Yellow to Red, 100 beyond, 0 for a negative value: `_sub_score()`). The PHI is the
weighted sum of the three (default 40% VaR / 30% correlation / 30% drawdown), clamped to 0-100 and
coloured GREEN / YELLOW / RED against the PHI limits (`PHI_YELLOW` 40, `PHI_RED` 75).

**Colour of one input.** An input's colour (`var_tier`, `correlation_tier`, `drawdown_tier`) is its
sub-score against the PHI limits, not its value against its own limits. With the default limits an
input turns Yellow and Red at these values:

| Input | Yellow from | Red from |
|---|---|---|
| VaR | 1.6% | 3% |
| Risk-Weighted Correlation | 0.40 | 0.625 |
| Max drawdown | 8% | 15% |

**Where the limits come from.** They are this app's own choices, not a published standard. They were
checked with a test over 25 years of prices, so that Red stays rare in ordinary years and common in a crisis
such as 2008.

**VaR.** `1.6449 × recent daily volatility` of today's mix. Recent volatility is an exponentially
weighted average of squared daily returns (each older day counts 0.97 of the next), seeded with the
first 120 of the last 370 returns (`risk.current_risk.ewma_volatility()`). The measure follows the
risk the portfolio carries at present and reacts within weeks when markets turn. It is not a crash
forecast: it can read low shortly before a crash, and it says where bad days begin, not how bad they
get.

**Risk-Weighted Correlation.** Portfolio variance divided by the square of the weighted sum of the
standalone volatilities, all from overlapping 5-day returns (up to 504 of them; at least 250 shared).
1 means everything moves as one; near 0 means the holdings are well spread. 5-day returns are used
because exchanges that close hours apart, and shares that react late, make same-day returns look less
related than they are. The measure is 1 / (diversification ratio)²; sources for it and for the VaR are in
`assets/portfolio_xray.md`, section 4.

**Days without a return.** A day a holding's exchange was shut, inside its own history, counts as a
zero return (up to 5 in a row): its next return holds the whole move. A day whose return cannot be converted,
because that day or the one before it has no usable exchange rate, stays missing, so no figure reads
it as a quiet day.

- **Why not the highest single pair:** it ignores the weights (two tiny positions can set it), and it
  says nothing about what is inside a fund.
- **Look-through.** A fund (ETF or mutual fund) counts as the shares inside it: its standalone
  volatility is the larger of its own and the sector-weighted median 5-day volatility of large US
  shares (market value of 10 billion USD or more, at least 10 per sector, in the base currency;
  table `sector_volatility`, refreshed by the Portfolio X-ray Risk Cache job). Without this, one world
  tracker would read as no diversification at all. Example with round numbers: a tracker that moves
  15% a year, holding shares that typically move 30%, reads (15 / 30)² = 0.25, while one single share
  reads 1.
- **Fallback.** When less than 80% of a fund's sector weights are known, it counts as one holding with
  its own volatility and is named ("Fund contents unknown"), so the figure can read too high.

**Holdings left out.** A holding with fewer than 120 recent daily returns is left out of VaR, one with
fewer than 254 out of the correlation (so is one with no return in the last 10 days of the window, no
stored history or no exchange rate). Each is named in the breakdown and the others are scaled up. When
under half of the invested weight is measured, the input is unavailable. A UK Treasury Bill carries no
risk in either figure.

**VaR alone turns the card Red.** A VaR of `VAR_PCT_INDEX_RED` (3% of equity) or more makes the
index RED whatever the score: at a 40% weight, no rise in VaR alone could otherwise reach the PHI Red
limit. The score itself is not altered.

**Step-down delay.** `raw_tier` is this scan's own colour; `tier` is the colour shown. A hotter colour
shows at once. A cooler one shows only after 3 scan days in a row below the colour held, and it is then
the hottest of those three. A second scan on the same day replaces that day's reading; a day with no
score does not count. The report page, widgets, Red notice and Daily Rollup use `tier`; the
PHI Critical alert uses `raw_tier`.

**Method version.** Every row carries `method_version` (`constants.HEAT_INDEX_METHOD_VERSION`). Every
reader of the latest rows and of the history ignores rows of another version, because their scores are
not comparable. For `HEAT_INDEX_METHOD_NOTE_DAYS` (30) days after the first scan of the current
version, when rows of another version exist, `method_change_note()` returns a note that the report
page, the status route and `get_heat_index` show.

**Missing inputs.** `_sub_score(None)` is 0, so an input that could not be computed (too little shared
price history, or under half of the weight measured) must not be scored: `compute_portfolio_heat()`
then stores `phi_score`, `tier` and `raw_tier` as `NULL`, the tier of each missing input as `NULL`,
and starts `breakdown_json` with "Score unavailable: ... could not be computed". The scan still stores
the row, so the page can say which input is missing. A `NULL` tier never raises a PHI Critical or
Correlation Spike alert and never shows the Red notice; the widgets, the report page and the
Daily Rollup show "unavailable". The Risk Orchestrator Scan notification counts such scopes
separately. `_phi_and_tier()` is the one weighted-sum-and-tier function, shared with the pre-trade
check and its reduced-size search (§6), so a suggested size is tiered on the same 2-dp rounded score
as the verdict.

## 3. Ticker Risk Contribution

For every ticker held in the `"all"` scope, `compute_ticker_risk_contributions()` derives the
same three-input, same-formula tier using ticker-level inputs instead of portfolio-level ones. It has its
own limits:

- **Risk Share** — this ticker's part of the portfolio's risk, `risk_share` from
  `assemble_xray_report()` (the same figure the X-ray chart draws), stored as a percent in
  `marginal_var_contribution_pct`; all shares add up to 100%. It splits the X-ray's portfolio volatility
  (daily returns of the last 252 days), not the recent-volatility VaR. A holding that offsets others has
  a negative share, which scores 0. The limits follow the number of holdings: Yellow at 1.5 and Red at 3
  times the equal share (100% / measured holdings without UK Treasury Bills, taken as 10% at most),
  because a fixed limit would call every average holding hot in a small portfolio or none in a large
  one. The multiples (`RISK_SHARE_YELLOW_TIMES`, `RISK_SHARE_RED_TIMES`) are a judgement, not a standard.
- **Max pairwise correlation** — this ticker's own highest correlation (5-day returns) with any
  other current holding, scored against `MAX_CORR_YELLOW` / `MAX_CORR_RED` (0.5 / 0.75). Only measured
  pairs count; a holding with no measured pair has a `NULL` max pairwise correlation, so its Risk
  Contribution score is unavailable.
- **Stop distance** — `(current_price - stock_signals.atr_stop_loss) / current_price`, a
  cheap calculation; a smaller (or negative) distance is riskier, so it's inverted before
  normalizing against `DRAWDOWN_PCT_YELLOW` / `DRAWDOWN_PCT_RED` (5 / 10). A price at least
  `DRAWDOWN_PCT_RED` above its stop scores 0.

A ticker whose Risk Share, correlation or stop distance is missing (no ATR stop, or too
little history for a correlation) gets `risk_score` and `risk_tier` `NULL`, shown as N/A on the
Portfolio "Heat Index" column, the Stock Detail row and the report table, for the same reason as
the scope PHI above.

Both tables (`portfolio_heat_index`, `ticker_risk_contribution`) are latest-snapshot only, matching
the style of `xray_correlation_matrix`/`market_pulse_cache`; the scope scores are also kept one row per
day in `portfolio_heat_index_history` (the step-down delay of §2 reads it).
`risk.risk_orchestrator_engine.get_ticker_risk_contributions(limit=None)` is the one reader of the
per-ticker table (highest `risk_score` first, then ticker); `GET /api/risk-orchestrator/status`
and the MCP Server's `get_heat_index` tool both read through it.

## 4. Red notice

When the `"all"`-scope PHI is Red, `pages.page_helpers.get_all_scope_heat_tier()` drives a
presentational-only notice on the Watchlist and Stock Detail pages
(`templates/partials/_heat_index_red_notice.html`): the Heat Index is Red, run the pre-trade check
before adding a position. This is deliberately **not** a blocking mechanism: the app has no trade
execution to block, and nothing is gated on Risk-Based Position Sizing.

## 5. Settings

Settings → Risk-Based Position Sizing / X-Ray Allocation Targets column → "Risk Orchestrator"
card: enable/schedule time, the three weights (must sum to 100%), the Heat Index limits (PHI, VaR %,
VaR % Index Red, Risk-Weighted Correlation, Drawdown %) and, apart from them, the per-ticker Risk Contribution
limits (Max Corr, Stop %; those of the Risk Share are fixed multiples, §3). All default to the values above.

## 6. Pre-Trade Gatekeeper (Pillar A)

An on-demand, advisory-only what-if check surfaced in the Stock Detail page's Risk-Based Position
Sizing panel: as the user changes Account / Risk per Position / Stop Multiple, the panel also asks "if
I added the suggested purchase to the chosen account, what would happen to its VaR and
correlation risk?" — using the exact same thresholds/weights as the passive PHI dashboard
above, not a parallel scoring system. `GET /api/risk-orchestrator/pretrade-check` (see
`assets/api_reference.md` §30) wraps `risk.risk_orchestrator_engine.evaluate_pretrade_check()`.

**What's simulated vs. reused.** `risk.risk_orchestrator_engine._PreTradeScope` builds one return
matrix of the scope's holdings with the candidate joined to it (`risk.xray_engine.scope_risk_inputs()`:
the `xray_returns_cache` rows converted to the base currency; a candidate with no row is read from its
price file). VaR and Risk-Weighted Correlation before the addition, after it and for every size the
search tries are measured on the same days with the same holdings; only the weights differ. A candidate
whose stored type is not a share is treated as a fund and looked through. **Max drawdown is not
re-simulated** (it needs a full historical portfolio-return blend), so the scope's current
`max_drawdown` is used for that sub-score. The colours are those of the figures themselves, without the
step-down delay of §2, and the VaR Index Red limit applies. A candidate with too little history gets no
verdict.

**Verdict.** The three sub-scores (recomputed VaR/correlation + reused drawdown) feed the same
`_sub_score()`/`_tier_for()` normalization as PHI, producing an `approve` / `warn` / `reject`
verdict from the resulting GREEN/YELLOW/RED tier, plus `breached_constraint` naming the first RED
sub-metric in the order VaR, Correlation, Drawdown (the first YELLOW one if nothing is RED) and `red_constraints` listing every RED input. **Already Red.** `phi_score_before`/`tier_before` give the scope's Heat Index before the addition, recomputed the same way as the score after the addition (the same matrix at zero size, so both cover the same holdings and days; it can differ from the stored Heat Index), with the same drawdown and thresholds, `null` when an input is missing. When the tier before is RED and the addition lowers the score (any decrease at 2 decimals) while it stays RED, the verdict is `warn` rather than `reject`, so a trade that reduces risk is not rejected for leaving the account Red; when VaR is at or above the Index Red limit after the addition, VaR must also not rise. A RED result that does not meet this, or that starts below RED, is `reject`. On `warn`/`reject`, a binary
search (`risk.risk_orchestrator_engine._suggest_reduced_value()`, ≤6 iterations) finds the largest
smaller `value` that resolves to a better tier, returned as `suggested_reduced_value` — `null` when
no smaller size helps (e.g. the breach is driven by `Drawdown`, which doesn't move with this
position's size). **No verdict from missing inputs.** `_sub_score(None)` is 0, so a VaR, correlation or drawdown input that could not be computed would read as zero risk and give `approve`. In that case `evaluate_pretrade_check()` returns `verdict`, `tier`, `phi_score`, `breached_constraint` and `suggested_reduced_value` as `null`, the tier of each missing input as `null`, and `unavailable_inputs` naming the missing ones (`data_warnings` still says why). The route passes this on and logs the row with verdict `unavailable`; the Stock Detail panel shows "No verdict" with the missing inputs as its reason; the MCP tool reads the same fields. Like the PHI Red notice, the verdict is **advisory only**: this app has no trade
execution to actually block a purchase.

**Second caller.** The MCP Server's `pretrade_check` tool calls `evaluate_pretrade_check(..., read_only=True)` directly and never logs: the log write lives in the route, not the engine. `read_only` stops the price-history loader from fetching or queueing a refresh for a ticker with no parquet on disk (it is then named as having no stored return history); the route keeps the default `read_only=False`. The result also carries `risk_cache_date`, the date of the X-ray risk cache the baseline report read.

**Correlation of a candidate.** `risk.xray_engine.candidate_correlations(scope, tickers)` serves the MCP Server's `find_candidates`. From overlapping 5-day returns in the base currency it gives each ticker's correlation with the scope's weighted portfolio (`corr_to_portfolio`), with its most correlated holding (`max_holding_corr`) and its sensitivity to the portfolio (`risk_vs_portfolio`: under 1, a small purchase paid with new money lowers the portfolio's volatility). The portfolio's daily return is the weighted sum of the holdings' returns, each with the closed days above filled first, so a day on which only some exchanges traded keeps the moves of the others. A holding without a return series or exchange rate, or with too short a history to share about 254 daily returns (274 where possible) with the others, is left out and the others are scaled up; a UK Treasury Bill keeps its share of the weights and adds no return. When the measured holdings are under half of the weight outside Treasury Bills, there is no portfolio series and the two portfolio figures are `null`. `holdings_outside_portfolio_returns()` lists the holdings left out. All candidates are correlated in one vectorised pass (`overlap_correlation_matrix()`). A pair needs at least 250 shared 5-day returns; fewer, no price history or no exchange rate gives `null`, never a neutral `0.0`. It reads stored price files only and does not simulate VaR or the verdict. To rank thousands of tickers, `risk.candidate_returns_engine.measure_candidates()` computes the same two portfolio figures from the file the Candidate Returns job stores (`data/candidate_returns.parquet`); the rows shown still get theirs from `candidate_correlations()`.

**Audit trail.** Every check call from the route is logged to `pretrade_check_log` (ticker, scope, proposed
value, verdict, breached constraint, PHI score, VaR%, Risk-Weighted Correlation, suggested reduced value,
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
- Any held or watched ticker (`db.helpers.get_portfolio_watchlist_tickers()`) whose `atr_stop_loss` rose against its own previous stored stop. `atr_stop_history` holds the whole scored universe, and a stop (`price − k·ATR`) rises with the price, so an unscoped comparison lists thousands of tickers on a rising day.

**Two texts.** `build_daily_digest()` returns the full `message` (every rising stop, stored as the in-app row and logged) and a short `talk_message` (the Portfolio Heat Index lines, the number of rising stops and the `RISK_DIGEST_TALK_TOP_MOVERS` largest by percentage rise). The job passes the short one to `notify()` as `nextcloud_text`, so the Nextcloud Talk copy stays under Talk's 32,000-character limit.

**"Since the last rollup" without depending on the rollup having run.** `stock_signals.atr_stop_loss`
is latest-value-only, so a separate table, `atr_stop_history` (`ticker`, `date`, `atr_stop_loss`,
composite PK), is written alongside it in `quant/quant_signals.py`'s `save_to_db()` on every quant scan.
`risk.risk_orchestrator_engine._tickers_with_rising_stop()` compares **each ticker's own two newest
rows** (not "yesterday" by wall-clock date, and not "the last time this job ran"), so a missed scan or
digest run does not hide a stop move. A ticker counts only when its newest row is dated yesterday or
later (UTC). A row is written only from a current daily bar. When the held and watched tickers have rows
but none is that new, the digest says the stops that moved up are **not known**, instead of repeating an
earlier digest or claiming that none moved.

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

1. **PHI Critical** (`risk_orchestrator_phi_critical`) — a scope's `raw_tier` is RED (by score, or by
   VaR at the Index Red limit), without waiting for the step-down delay.
2. **Correlation Spike** (`risk_orchestrator_correlation_spike`) — a scope's Risk-Weighted Correlation
   tier reaches RED. It stays silent while a held fund's contents are unknown, because that alone can
   push the figure up.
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
PHI score / Risk-Weighted Correlation, not a price, the same substitution TrapMonitor uses for
`ema_distance`). The gate key includes the method version, so a value fired under another method is not
compared with.

**Settings.** One shared cooldown block, `NOTIFICATIONS.RISK_ORCHESTRATOR_ALERTS` (enable,
cooldown minutes, retrigger %, rearm %), covers all three conditions — split into per-condition
blocks only if real usage shows they need to diverge. Configured in the same "Risk Orchestrator"
settings card as the PHI thresholds/weights above.

## 9. Old prices note

The risk figures are built on stored closing prices. `markets.price_age` judges `stock_signals.price_time` of each ticker on its own exchange. A ticker is behind when its price lacks the close of its market's last session, from `PRICE_BEHIND_GRACE_HOURS` (18) after that close. Mutual funds, synthetic tickers, FX, futures, rates and unknown price times are not judged. The volatility, VaR, correlation, beta and drawdown figures come from stored daily returns (`xray_returns_cache`), so these are judged too: returns written on a day must hold the last session that closed before that day. After an outage the prices recover first, and the note stays until the next X-ray Risk Cache run. The Account Value Snapshot judges the prices only. The note appears when at least half of the judged tickers are behind, so one thinly traded holding does not mark a whole portfolio. It is one sentence that starts "Old prices:", with the count and the oldest date.

| Where | Holdings judged |
|---|---|
| Banner on the Portfolio Heat Index page (`price_note` of `GET /api/risk-orchestrator/status`) | All held tickers |
| X-ray `data_warnings` and `price_note` | The scope's holdings |
| Pre-Trade Check `price_note` and its line on Stock Detail | The scope's holdings |
| Account Value Snapshot notification (level `warning`, still "Success") | All held tickers |

The MCP tools carry the same sentence as the reason of a `behind` freshness (`assets/mcp_integration.md`).
