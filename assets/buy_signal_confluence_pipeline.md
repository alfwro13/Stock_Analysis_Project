# Buy-Signal Confluence Pipeline

A three-stage pipeline that turns existing per-ticker signals this app already computes into one
synthesized **🎯 Buy Recommendation**, with no new fetch, no new tables and no scheduler jobs — each
stage reads what an earlier stage (or an already-existing engine) produced:

```
Part A                Part B                    Part C
Signal Pillar   →   Regime-Weighted   →   Recommendation
Confluence          Conviction Score       Risk/Reward Gate
(pillar vote)       (regime weighting)     (risk/reward gate)
                                                  ↓
                                         🎯 Buy Recommendation
```

Each part is independently useful — Part A's badge, Part B's score, and Part C's gate all
render on their own regardless of the others — but Part C's Buy Recommendation is the pipeline's
combined output: it requires a bullish Part A confluence call that also clears the Part C gate.
Part B's score sits alongside this combination as a complementary lens rather than a hard
requirement — see each part's own section for exactly how it participates.

| Part | Feature | Reads |
|---|---|---|
| A | Signal Pillar Confluence | Pattern Detection, Trap Monitor, Earnings Volatility, ML confidence |
| B | Regime-Weighted Conviction Score | Quant Score, ML confidence, Part A's two Technical-pillar sources, Market Regime |
| C | Recommendation Risk/Reward Gate | Part A's bullish call, ATR stop-loss math, confirmed pattern targets / ML Quantile Regression |

**Engines:** `quant/score_analysis.py` owns Parts A and B and the combined Buy Recommendation
logic (Part C's own risk/reward math lives in `risk/position_sizing.py`, since that module
already owns the ATR stop-loss math it needs). All parts are read-only over already-persisted
engine outputs.

---

## A. Signal Pillar Confluence

Flags a ticker when at least two of three independent signal "pillars" agree on direction
within a 5-trading-day rolling window, with none of the three disagreeing. Adds no new signal
of its own — it only checks whether signals this app already computes corroborate each other.

`quant.score_analysis.evaluate_pillar_confluence(ticker)` / `evaluate_pillar_confluence_batch(tickers)`
return `{"bullish_pillars": [...], "bearish_pillars": [...], "confluence": bool, "direction":
"bullish"|"bearish"|None}`.

**The three pillars:**
- **Technical** — every `pattern_detection_history` row with `phase='CONFIRMED'` for the
  ticker in the window, direction resolved by iterating `patterns.pattern_detection_engine.DETECTORS`
  (the same registry Pattern Detection itself is built on — see `assets/pattern_detection.md`)
  and looking up each row's `pattern_type` in that family module's own `PATTERN_TYPES` dict.
  Plus `trap_phase_history.phase`, resolved via `bull_bear_trap_engine._PHASE_EXPECTED_DIRECTION`.
  **Never hardcodes a family list** — a new pattern family registered in `DETECTORS` is picked
  up automatically with zero changes to this pillar's code.
- **Statistical** — `earnings_volatility_history.drift_avg_pct_5d` sign, gated on
  `edge_score > 0` (only counted when there's a real measured mispricing edge, not noise).
- **ML** — `quant_signals.ml_confidence_score` above/below the base rate of 50 (`constants.ML_CONFIDENCE_BASE_RATE`): the pillar votes up above it and down below it. A live window votes only while its newest score is fresh (`ml_scored_at >= db.helpers.ml_fresh_since()`); a window reconstructed `as_of` a past date does not apply that limit.

**Per-pillar voting.** A pillar only casts a vote when every signal it saw in the window points
the same way (`quant.score_analysis._pillar_vote()`) — if a pillar's own signals conflict with each
other (e.g. one confirmed pattern says up, another says down), that pillar abstains rather than
forcing a side. Bullish confluence: ≥2 pillars vote "up" and none votes "down". Bearish
confluence is the mirror case. A ticker with one bullish and one bearish pillar never reaches
confluence regardless of the third pillar's vote — genuine disagreement blocks the flag.

**5-trading-day window.** Derived from `quant_signals`' own dates (written every trading day
the nightly quant scan runs), not from `pattern_detection_history`'s own `scan_date` column —
`patterns.pattern_detection_engine.PatternDetectionEngine.run_scan()` deliberately skips logging a
history row when a pattern instance is unchanged from the previous scan, so that table's own
distinct dates are sparse and can silently span far more than 5 trading days for a quiet
ticker. `quant.score_analysis._trading_windows_batch()` computes the shared window once per batch;
`_pattern_signals_batch()`/`_trap_signals_batch()` filter against it. Earnings Volatility only
scans a ticker within ~14 days of its next earnings date, so its own "last 5 scans" (from
`earnings_volatility_history`, which keeps every scan alongside the latest-only `earnings_volatility`
table to support this rolling window) can span several calendar weeks for a
ticker that isn't near-term — expected, not a gap.

**Pairs Spread Monitor has no vote.** The Statistical pillar is earnings drift only. An unusual gap
between two correlated shares is not evidence that either is cheap or expensive, and the app does
not test whether such gaps close (`assets/pairs_spread_monitor.md`).

**Surfaced as:** a `📈`/`📉` "Pillar Confluence" badge on Portfolio/Watchlist (in the same
"Setups & Tags" cell as Trap Monitor/Bubble Radar/Pattern Detection tags), a "Pillar
Confluence" row on Stock Detail, and an optional "Pillar Confluence" column via the Columns
picker. Glossary: `templates/glossary/_pillar_confluence.html`.

---

## B. Regime-Weighted Conviction Score

A 0-100 blend of four existing per-ticker signals, weighted by the current market regime
rather than a single fixed weight vector — patterns and mean-reversion setups matter more in
a range-bound (Chop) market, trend-following scores matter more in a trending (Bull) market.

`quant.score_analysis.compute_regime_weighted_score(ticker)` /
`compute_regime_weighted_score_batch(tickers)` return `{"score": float, "regime": str,
"components": {...}}` or `None` ("no signal").

**Inputs**, each normalized to 0-100 before weighting:
- `stock_signals.composite_score` (clamped to -100..+100, so rescaled with `(composite + 100) / 2`
  by `quant.score_analysis._composite_to_100()`: -100 -> 0, 0 -> 50, +100 -> 100). The `components`
  entry carries the rescaled value, so a flat composite of 0 contributes 50 points x its weight.
- `stock_signals.ml_confidence` — `ml.ml_inference_engine.update_daily_ml_predictions()` mirrors
  `quant_signals.ml_confidence_score` onto it in the same `UPDATE` pass, every time the daily
  ML Inference job (`ml_inference_job`) runs — needed as a one-row-per-ticker join target this
  score can read without a second `quant_signals` subselect.
- **Pattern Detection** direction, windowed the same way as Part A's Technical pillar but kept
  **separate** rather than merged into one vote — `_pillar_vote()` over
  `_pattern_signals_batch()`'s result only, mapped to 100 (up) / 50 (neutral/no signal) / 0
  (down).
- **Trap Monitor** direction, same treatment via `_trap_signals_batch()`.

Pattern Detection and Trap Monitor are weighted independently here specifically because the
weight table below needs to move them by different amounts — Part A's single merged Technical-
pillar vote can't be reused directly for this.

**Regime-switched weights** (`META_SCORING.REGIME_WEIGHTS`, `config.py`, editable in Settings
→ Position Sizing Defaults / X-Ray Allocation Targets column → "Regime-Weighted Conviction
Score" card, `id="meta-scoring-card"`):

| Regime | composite_score | ml_confidence | pattern | trap |
|---|---|---|---|---|
| Bull | 40% | 30% | 20% | 10% |
| Chop | 25% | 25% | 35% | 15% |
| High Volatility | 20% | 20% | 30% | 30% |

Regime is read from `macro.regime_engine.crash_veto_inputs()`'s `price_hmm_label`
(Bull/Chop/High Volatility — the same 3-state Gaussian HMM classification the Market Regime page shows).

**Source and age of the regime inputs.** Each job writes only its own columns of a day's `market_regimes`
row, so `crash_veto_inputs()` reads each input from the newest row that holds it: `price_hmm_label` and
`price_hmm_mean_return` from the newest row with a `price_hmm_state`, and `market_stress_score` from the
newest row with a score. An input older than `constants.REGIME_INPUT_MAX_AGE_TRADING_DAYS` (5 sessions on
NYSE or the home exchange) does not count. Without a current regime there is no score. Without a current
stress score there is no stress veto. A failed read gives neither input.

**Crash veto.** Suppressed entirely — `None`, never a reweighted number — whenever:
- `price_hmm_label == "High Volatility"` and that state's fitted `price_hmm_mean_return` is below `META_SCORING.CRASH_VETO.HMM_MEAN_RETURN_FLOOR` (default 0.0 percent per day, negative allowed) or is `NULL`, or
- the current `market_stress_score` (the Isolation Forest market-wide stress score) is at
  or above `META_SCORING.CRASH_VETO.MARKET_STRESS_THRESHOLD` (default 0.75), or
- there is no current regime.

A High Volatility state whose fitted mean return is at or above the floor is scored with its own weight row.

`quant.score_analysis.crash_veto_reason()` states in words which of the first two conditions holds (the fitted return and the floor, or the stress score and the threshold) and is `None` when the veto is off; the same private check decides the veto, so the sentence and the blanked scores cannot disagree. MCP `get_watchlist` shows it as an `expected` line and `get_market_regime` as `market_regime.crash_veto`.

None of the four inputs were validated to mean anything during a genuine crash regime, and the
market-stress score itself is non-directional (high = unusual, not bullish/bearish), so it
can't be folded into the weighted blend as a fifth input — a hard veto is more honest than
fabricating a number from inputs whose real-world meaning has broken down. A ticker missing
`composite_score`/`ml_confidence` entirely (never scanned, or never run through ML inference)
also resolves to `None` — a missing required input, not a veto condition, but the same outcome.

**Malformed-config safety.** `META_SCORING.REGIME_WEIGHTS` is user-editable config, not
internal state — the final weighted sum uses `weights.get(key, 0.0)` rather than `weights[key]`
so a manually-edited config.json missing one weight key degrades that component to a zero
contribution instead of throwing an uncaught `KeyError` that would crash the whole
Portfolio/Watchlist page for every ticker.

**Surfaced as:** a labeled "Regime-Weighted Conviction Score" row on Stock Detail
(`{score}/100 ({regime} regime)` or "No signal") and an optional column on Portfolio/Watchlist
— deliberately **never** rendered as a second, competing Buy/Sell verdict next to
`stock_signals.overall_signal`; it's a complementary regime-aware lens on the same underlying
data, not a replacement. Glossary: `templates/glossary/_regime_weighted_score.html`.

---

## C. Recommendation Risk/Reward Gate

Requires a minimum reward:risk ratio, computed entirely from this app's existing ATR-based
stop-loss math, before a ticker is labeled a **Buy Recommendation** — the pipeline's final,
synthesized output. Deliberately **not** a Kelly Criterion calculation — this app uses
fixed-fractional ATR sizing rather than Kelly sizing (see the Position Sizing glossary
entry) because Kelly's "optimal" sizing is too aggressive when the edge estimate isn't reliable;
the same rationale applies here.

`risk.position_sizing.passes_risk_reward_gate(ticker)` / `passes_risk_reward_gate_batch(tickers)`
return `None` (no signal) when a required input is missing, otherwise `{"entry_price",
"stop_price", "take_profit", "take_profit_source", "risk_reward", "min_risk_reward", "passes"}`.

**Math (all existing functions/tables, no new fetch):**
- **Entry** — `stock_signals.current_price`.
- **Stop** — `calculate_position_size()`'s ATR-based `stop_price` output (the exact same
  function and formula the Position Sizing tool already uses), fed the latest `quant_signals.atr_pct`
  for the ticker and the configured `ACCOUNT_VALUE`/`RISK_PCT`/`STOP_MULTIPLE` (which don't
  actually affect `stop_price`'s formula, but `calculate_position_size()` is called as specified
  rather than reimplementing its stop-price formula a second time).
- **Take-profit** — the highest `pattern_detection_results.measured_target` among **CONFIRMED**
  rows whose own family/pattern_type resolves to an "up" direction (via the same
  `patterns.pattern_detection_engine.DETECTORS` registry Part A's Technical pillar reads — never a
  hardcoded family list, so a new pattern family is automatically eligible with no changes here).
  If no qualifying confirmed pattern exists, falls back to the ML Quantile Regression Q90 band
  (`db.helpers.get_latest_quantile_bands()` — the same band already shown on the Position
  Targets panel, and only while it was scored inside the `db.helpers.ml_fresh_since()` window).
  `None` if neither is available.
- **Gate:** `risk_reward = (take_profit - entry_price) / (entry_price - stop_price)`; `passes`
  is true when `risk_reward >= MIN_RISK_REWARD` (a new key in the existing `POSITION_SIZING`
  config block, default 1.5, editable in Settings → Position Sizing Defaults — no new panel).

**Buy Recommendation itself** (`quant.score_analysis.evaluate_buy_recommendation(ticker)` /
`evaluate_buy_recommendation_batch(tickers)`) combines Part A and Part C:
`recommended = (Part A's Pillar Confluence direction == "bullish") AND (Part C's gate passes)`.
Part B's Regime-Weighted Conviction Score is attached to the result as context only — it's
documented elsewhere as deliberately never a competing Buy/Sell verdict, so it isn't part of
this boolean either; Pillar Confluence's own bullish/bearish call is the only directional
trigger between Parts A and B. Returns `None` (not a candidate) whenever confluence isn't
bullish or the Risk/Reward Gate itself returned `None` — a non-`None`, non-recommended result
(bullish confluence that failed the gate) is still returned so the UI can show *why* a ticker
didn't qualify rather than omitting it silently. A ticker whose history looks like an unadjusted
reverse split (`db.helpers.get_split_suspect_tickers()`) also returns `None`, because its technical
votes and forecast target are artefacts; so does every ticker when the mark cannot be read.

Portfolio, Watchlist and Stock Detail pass their existing request-local pillar and regime results
into `evaluate_buy_recommendation_batch(..., confluence_by_ticker=..., regime_score_by_ticker=...)`.
Omitted maps are computed by the canonical functions; supplied empty maps retain their no-signal
meaning. Recommendations keep the same gates and formulas, with no cross-request score cache.

History reads are bounded in SQL. Technical windows retain the latest five quant scan dates
within the existing 30-calendar-day search bound; Pattern Detection and Trap Monitor read only
candidate window dates and then apply each ticker's exact window. Earnings uses its latest five
observations, even across sparse calendar history, before the positive-edge/drift gate. ML uses
its latest five non-NULL observations.

**Surfaced as:** a `🎯 Buy Recommendation (R:R X:1)` badge on Portfolio/Watchlist (in the same
"Setups & Tags" cell as Pillar Confluence/Trap Monitor/Bubble Radar/Pattern Detection tags), a
"Buy Recommendation" row on Stock Detail (showing the computed ratio and, when it fails, the
reason), and an optional "Buy Recommendation" column via the Columns picker. Glossary:
`templates/glossary/_buy_recommendation.html`.
