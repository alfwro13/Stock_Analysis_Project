# Strategy Backtester

The Strategy Backtester replays simple allocation rules over the daily prices this app already stores, so rules can be compared against each other with realistic trading mechanics: decisions from completed closes only, trades at the next eligible close, explicit cash, trading costs on both sides and weight drift between rebalances. It is a comparison tool, not a forecast and not advice, and the app has no order execution.

Page route: `GET /strategy-backtester` (Tools hub card)
Engines: `backtesting/strategy_backtest_engine.py` (pure simulation), `backtesting/strategy_backtest_strategies.py` (allocation rules), `backtesting/strategy_backtest_data.py` (baskets, currency, price history), `backtesting/strategy_backtest_runs.py` (run lifecycle and storage), `backtesting/strategy_backtest_reads.py` (saved-run list, result payload, allocation history), `backtesting/strategy_backtest_costs.py` (cost presets, stamp duty, FX fee)
Front end: `templates/strategy_backtester.html`, `static/js/strategy_backtester.js` (state, helpers, rules, explanations, Optimizer hand-off prefill, run and polling), `static/js/strategy_backtester_basket.js` (accounts, candidate lists, Stamp Duty per Share, extended-history preparation), `static/js/strategy_backtester_results.js` (results, charts, saved runs)
DB tables: `strategy_backtest_runs`, `stamp_duty_answers`
Files: `data/strategy_backtests/<run_id>/` (run results), `data/backtest_history/` (extended price history)
Endpoints: `/api/strategy-backtester/*` (see `assets/api_reference.md` §32), router `api/routes_backtester.py`
Workflow Monitor: `strategy_backtester_source` (non-job entry; consumes `historical_parquet`, `macro_indicators`, `portfolio`, `stock_signals`, `asset_profiles`, `market_universe`, produces `strategy_backtest_runs`)

---

## 1. What a run is

Every run is a **fixed-current-basket test**: it takes the tickers chosen today and replays them over the past. Companies that failed or were dropped along the way are not in the basket, so absolute results flatter an investor. Use runs to compare rules on the same basket, not to estimate what you would have earned.

A basket is an account scope, picked as in the Portfolio Optimizer. Held tickers are ticked, Watchlist tickers can be ticked in.

**One currency per run, or convert to the base currency.** Pence and pound quotes (GBp/GBX/GBP) share one bucket (`utils.normalize_currency_bucket`); the currency of a ticker is `stock_signals.currency`, else `asset_profiles.currency`. By default a basket spanning several currencies is rejected and the page asks for one; tickers in other currencies are named as excluded, and the benchmark must be quoted in the same bucket (default `SWDA.L` for GBP, `SPY` for USD, editable, or `none`).

Choosing **All currencies — converted to <base currency>** (`convert_currency`) keeps every ticker and the benchmark, whatever their currency, and converts each daily close to `BASE_CURRENCY` before the simulation. Conversion uses `backtesting.fx_conversion_helpers`: the `{currency}{BASE}=X` daily close on or before each date, at most 3 calendar days old (weekends and holidays); a date with no such rate is dropped, and there is never a live-rate or 1.0 fallback. A ticker with an unknown quote currency, or a missing rate history, stops the run with a message naming it. Rate histories are ordinary daily-history symbols: *Prepare Extended History* downloads them too when converting, and the run reads the same standard or extended source as the prices. The run stores the pairs and their coverage under `inputs.fx_pairs` and the summary warnings state which currencies were converted.

Between 2 and 40 tickers are allowed.

## 2. Strategies

| Strategy | Schedule | Notes |
|---|---|---|
| Buy-and-Hold Equal Weight | first purchase only | Quantities are held, so weights drift |
| Rebalanced Equal Weight | every Rebalance Cadence date | |
| Current Portfolio Weights (Rebalanced) | every cadence date | Today's weights of the selected held tickers, renormalised; skipped if none of the selected tickers is held |
| Inverse-Volatility Weighting | every cadence date | `w_i = (1/σ_i) / Σ(1/σ_j)` over the Training Lookback; zero or undefined volatility makes the decision unavailable |
| Tolerance-Band Rebalancing | **every session** | Start equal weight; trade back to equal weight when `max|w - 1/N|` exceeds the band (default 5 pp). The cadence setting does not apply |
| Rolling Steadiest Mix (Min-Variance) | every cadence date | Long-only SLSQP on the shrunk covariance of the trailing lookback window only (Weight Cap default 20%, Cash Reserve default 0%) |
| Rolling Best Reward-for-Risk Mix (Max-Sharpe) | every cadence date | Same window and bounds, on the plain covariance, maximising Sharpe with the configured `RISK_FREE_RATE` (one rate, not the day-by-day rates of the displayed ratios); unavailable when no allowed mix beats it. Offered only here, not in the Portfolio Optimizer: the mix mostly follows the past year's winners, so it is judged on days the solver had not seen. V. DeMiguel, L. Garlappi and R. Uppal (2009), Review of Financial Studies 22(5), [doi:10.1093/rfs/hhm075](https://doi.org/10.1093/rfs/hhm075), found none of 14 such models consistently better than equal weight |

The Rolling Steadiest Mix calls `backtesting.portfolio_optimizer_engine.long_only_steadiest_mix()`, the solver the Portfolio Optimizer page uses in Long-Only mode, so the maths for that mix is identical. The Rolling Best Reward-for-Risk Mix calls `long_only_max_sharpe()`, which only the Backtester uses.

**Shrunk covariance.** `backtesting.portfolio_optimizer_engine.steadier_covariance()` sets the weights of the long-only Steadiest Mix here and in the Portfolio Optimizer, and of the Optimizer's Long-Only frontier. It standardises the daily returns, applies `sklearn.covariance.ledoit_wolf`, multiplies by `n / (n - 1)` and scales back: each ticker's own variance stays exactly as measured and every covariance is multiplied by one factor between 0 and 1. If a ticker has zero volatility, the plain covariance is used.

- **Why:** one window of prices gives noisy links between tickers, and a minimum-variance solver leans on the noise. Source: O. Ledoit and M. Wolf (2004), "A well-conditioned estimator for large-dimensional covariance matrices", Journal of Multivariate Analysis 88(2), [doi:10.1016/S0047-259X(03)00096-4](https://doi.org/10.1016/S0047-259X%2803%2900096-4).
- **Effect:** on 300 random baskets of New York and London shares and funds over 2013 to 2024, with quarterly rebalancing and a 20% Weight Cap, the median basket traded 4 to 7% less at practically the same volatility. This says nothing about higher returns.
- **Standardised daily returns only:** on raw returns one common target variance distorts baskets that mix shares with calm bond funds.
- **Plain covariance everywhere else:** Max-Sharpe, the Unconstrained mode, and every displayed volatility, which equals what really happened.

A Weight Cap below `(1 - Cash Reserve) / N` is infeasible: the two rolling strategies are skipped with the Optimizer's message while the others still run; if nothing can run the request is rejected.

If a rolling strategy cannot produce a valid mix on its **first** decision it is reported unavailable with the reason. Later failed decisions keep the existing holdings and are written to the decision log as `held`.

**Explanations.** Every strategy carries an ordered list of `steps` next to its one-sentence `description` (`backtesting.strategy_backtest_strategies.Strategy`), served by `GET /api/strategy-backtester/meta`. The *Show explanations* checkbox in box 2 of the page renders them under each strategy, filling the placeholders (`{n}`, `{each_pct}`, `{period}`, `{lookback}`, `{band_pp}`, `{max_weight_pct}`, `{cash_reserve_pct}`) from the live basket and Rules settings through `utils.js` `strategyStepsHtml()`; the choice is remembered per browser.

**Portfolio Optimizer link.** `backtesting.strategy_backtest_strategies.snapshot_target()` runs a strategy's own decision rule on a returns matrix as a first decision, so the Optimizer's *Strategy* column, its target mix and trade amounts are the rule the backtest replays, not a second implementation. Both pages open each other pre-filled through query parameters (`account`, `tickers`, `strategy`, `max_weight`, `cash_reserve`); nothing runs until the Run button is clicked. A saved run links to the Optimizer only for an account basket. A strategy with `in_optimizer` false (Rolling Best Reward-for-Risk Mix) is not in the Optimizer's *Strategy* list, and its Optimizer link is hidden.

**What the model leaves out.** Both pages show a notice (`templates/partials/_backtest_caveats.html`): hindsight and the short window, trading costs, whole-share rounding, currency, concentration and tax. Its cost wording differs by page. On the Backtester it names what is left out of the charged costs (§8). On the Portfolio Optimizer it states that no trading costs or broker FX fee are included.

## 3. Simulation rules (`backtesting/strategy_backtest_engine.py`)

- **Common start.** All selected strategies begin on the same day: the latest start any of them needs (a rolling strategy needs `lookback` sessions of history first). The run fails with an explanation if fewer than 30 sessions remain to test.
- **Decisions.** Made after the completed close of a session using only data up to and including that session. Cadence dates are the last session of each month, quarter or year; the last session of the data is never a decision.
- **Next-close execution.** A decision executes at the first later session on which **every** ticker in the basket has a real closing price (a holiday or an unexpected gap is skipped). Until then the old holdings keep earning. A newer decision replaces a still-pending one (logged as `superseded`). Each decision stores its decision and execution time as the UTC session close (`time_engine.session_close_utc`, which honours early closes; for baskets across exchanges the latest close).
- **Drift.** Quantities and cash are held between rebalances; weights are never reset by the simulation.
- **Costs.** Commission, spread and slippage in bps are charged on traded notional for buys and sells; stamp duty is added to purchases and the FX fee to buys and sells of the tickers that pay them (see *Stamp duty and FX fee* below). Each ticker therefore has a buy rate (the three flat rates + FX fee + stamp duty) and a sell rate (the three flat rates + FX fee). The post-trade equity `V` solves `V + Σ buy_i × max(w_i V − h_i, 0) + Σ sell_i × max(h_i − w_i V, 0) = E` (bisection), that is `V` plus the buy cost on purchases plus the sell cost on sales equals the equity `E` before trading, so the cost comes out of the budget, cash is never negative and money is conserved exactly. Cash weights are preserved, never normalised away.
- **Cash.** Earns the configured annual rate (default 0%), compounded per session (`(1 + r)^(1/252)`).
- **Gross vs net.** Each strategy is simulated twice with the same rules, once with costs and once with no cost of any kind.
- **Benchmark.** A single buy-and-hold purchase through the same execution and cost path, charged by the same rules at its own ticker's rates; it enters on the first session it has a real close on or after the strategies' first execution.
- **Metrics.** Total, gross and annualised return, volatility, Sharpe, and the Portfolio Tearsheet metrics (`risk.performance_analytics_engine.compute_return_metrics()`: Sortino, Return / Worst Fall, Omega, drawdown analytics, distribution and win/loss statistics) are computed from the daily equity series with at least 30 observations. The risk-free rate of the displayed Sharpe, Sortino and Omega is the stored short rate of the basket's currency day by day (`helpers.short_rate_helpers.short_rates_on()`); days without one take the `RISK_FREE_RATE` configured when the result is read, with a warning on the result. Sharpe is the arithmetic mean of (daily return − risk-free rate / 252) × 252 over the annualised standard deviation of that series (`risk.xray_engine.sharpe_with_range()`); CAGR is a separate figure. Turnover per year is one-way (`Σ traded/2/portfolio value` per rebalance after the first purchase, divided by years).
- **Short periods.** A tested period under a year shows its figures with a warning: CAGR, Sharpe, Sortino and Return / Worst Fall scale the short record up to a full year.

### Stamp duty and FX fee

Both are worked out per ticker by `backtesting.strategy_backtest_costs.cost_settings()` when a run is created, and stored with the run. The cost preset `none` switches both off along with the flat rates. Today's rates apply to the whole tested period.

**UK stamp duty** is 0.50% (50 bps) on purchases only. It is on by default, with a switch in the Rules card. It applies to London-listed shares of UK companies ([HMRC: buying shares](https://www.gov.uk/tax-buy-shares/buy-shares-electronically)). A ticker not listed in London is never charged. For a London ticker, `stamp_duty_status()` takes the first of these that applies:

| Order | Evidence | Charged | Why |
|---|---|---|---|
| 1 | The user's stored answer (`stamp_duty_answers`) | as answered | Only the user can settle what the stored data cannot |
| 2 | Stored quote type other than `EQUITY`, or the default benchmark `SWDA.L` (a fund) | no | Buying a fund carries no stamp duty here |
| 3 | A past purchase in the ledger whose fee is 0.45% to 0.55% of its value | yes | The broker charged it. The ledger's one fee field also holds FX fees, which can be close to 0.5%, so it counts only where the share is quoted in pounds and the trade and fee are in pounds. Fees are stored to the penny, hence the range |
| 4 | ISIN (the ledger's, else the market universe's) not starting `GB` | no | Not a UK company |
| 5 | No ISIN, and a company country other than the United Kingdom | no | Not a UK company |
| 6 | No ISIN and no company country | assumed | Nothing shows where the company is registered |
| 7 | FTSE 100 member | yes | Taken as settled: a main-market company, not an AIM share or a new listing |
| 8 | Any other UK company | assumed | AIM shares and new listings are exempt, and nothing stored says which shares they are |

Where these end in assumed and the stored data lacks the quote type, or has neither an ISIN nor a company country (the usual case for a typed benchmark), a run asks Yahoo for what is missing and applies the rules again, so a fund or a non-UK company is not charged; without an answer from Yahoo the ticker stays assumed. The benchmark lookup (`GET /api/strategy-backtester/stamp-duty`) and saving or clearing an answer do the same. The candidate list reads stored data only.

AIM shares are normally exempt ([HMRC STSM041270](https://www.gov.uk/hmrc-internal-manuals/stamp-taxes-shares-manual/stsm041270)), and so are shares newly listed since 27 November 2025, for three years ([HMRC STSM042600](https://www.gov.uk/hmrc-internal-manuals/stamp-taxes-shares-manual/stsm042600)). An **assumed** ticker is charged and the run carries a warning naming it, with the benchmark marked "(the benchmark)". The user answers once per share under **Stamp Duty per Share**, which lists the ticked tickers and a typed benchmark that are charged or already answered; the answer is kept for later runs, and clearing it returns the ticker to the rules above.

**FX fee** is charged on buys and sells of every ticker whose quote currency is known and is not `BASE_CURRENCY` (pence and pounds are one currency), whether or not the run converts prices. One rate applies to the whole run: Freetrade Standard 0.59% (default), Freetrade Basic 0.99%, None, or Custom. The browser remembers the choice.

## 4. Prices, calendars and missing data

- **Source.** Adjusted daily closes from the same cache as every other page (read and normalized by the shared `helpers.price_history_helpers.normalized_close`), or the separate Extended History cache. A ticker's series is never spliced from the two (adjusted prices from different downloads do not join cleanly).
- **Calendar.** The union of all session dates, restricted to the window all tickers (and the benchmark) share. A date missing for a ticker is either a **known closure** (`time_engine.exchange_had_session` says the ticker's exchange was shut): the previous price is carried silently for valuation; or an **unexpected gap** (the exchange was open): the price is carried for valuation only, no trade is ever executed on a carried price, the gap is listed with its ticker and date, and the run is flagged **Incomplete**. Nothing is ever back-filled from later data and no price is invented.
- **Extended History.** The "Prepare Extended History" button fetches `5y` of daily data for the chosen tickers and the benchmark into `data/backtest_history/<ticker>.parquet` through `daily_history_writer.write_extended_history()`, which applies `daily_history_writer.prepare_daily_history()` (the same cleaning and saved Repair Data corrections as the nightly writer). Backtests follow each ticker's stored history cut (`daily_history_cuts`): bars dated before it are dropped when the file is written and again whenever it is read, so no pre-cut bar is scored; a ticker without a cut keeps its full extended history. It runs on the shared `helpers.cache_refresh_helpers` coordinator, so duplicate requests share one job and a failed attempt backs off. A run with "Extended" uses a ticker's prepared file only while it ends within 5 calendar days of the standard cache; otherwise it falls back to the standard cache and says so. The nightly refresh, other pages and `data/historical/` are untouched, and routine refreshes never truncate the extended file. It is part of the `data/` folder and therefore included by Backup & Recovery.

## 5. Storage, reproducibility and retention

SQLite `strategy_backtest_runs`: `id`, `state` (`queued` / `running` / `completed` / `failed`), `created_at` / `finished_at` (UTC), `config_json` (immutable settings incl. the config version (2), costs (`stamp_duty_bps` and `fx_fee_bps` as ticker-to-bps maps, `stamp_duty_assumed` for basket tickers, `stamp_duty_assumed_benchmark` for a benchmark outside the basket (ticker or null), `fx_fee_rate_bps`), cadence, lookback, risk-free rate, benchmark and current weights used), `basket_json` (tickers, currency, account scope, skipped strategies, warnings; a saved run whose `basket_json` holds a `shortlist` key is labelled with that list's name), `inputs_json` (per-ticker source, actual start/end and sessions, exchanges, a SHA-256 digest of the aligned price matrix), `summary_json` (per-strategy metrics, period, shared window, issues, incomplete flag), `decisions_json` (decision log), `error`.

Parquet under `data/strategy_backtests/<run_id>/`: `equity.parquet` (net equity per strategy, `<id>|gross` equity, `<id>|cash` fraction, benchmark), `allocations.parquet` (`<id>|<ticker>` weights), `transactions.parquet` (each trade with its `commission`, `spread`, `slippage`, `stamp_duty` and `fx_fee` amounts). Returns, drawdowns and each strategy's and the benchmark's ratios are derived from the stored equity series when read, so every saved run follows the same formulas. A completed run is never rewritten: corrected source data means a new run. A run saved with config version 1 charges neither stamp duty nor FX fee and is shown with a warning saying so. The digest identifies the inputs but does not make overwritten prices replayable.

Retention: the newest **20** completed or failed runs are kept; older rows and their folders are deleted after each run, and any run can be deleted by hand. A queued or running run older than 30 minutes (for example after a restart) is marked failed as interrupted.

## 6. Lifecycle and threading

`POST /api/strategy-backtester/run` validates the request, saves a `queued` row and returns the run id immediately; the computation runs as a FastAPI background task (`backtesting.strategy_backtest_runs.execute_run`), so no web thread is held. The page polls `GET /api/strategy-backtester/runs/{id}` (served by `backtesting.strategy_backtest_reads.get_run`). Expected failures (single-currency violations, too little history) are stored as the run's `error`; any other exception is logged and shown generically. The run fires no notifications.

## 7. Defaults (all editable on the page)

Rebalance Cadence quarterly; Training Lookback 252 sessions; Starting Capital 10,000; Trading Costs preset Typical (commission 10 + spread 10 + slippage 5 = 25 bps per side; None = 0, Low = 5 + 3 + 2 = 10); UK Stamp Duty on; FX Fee Freetrade Standard (0.59%); Cash Return 0%; Tolerance Band 5 pp; Weight Cap 20%; Cash Reserve 0%; Benchmark auto; Price History standard.

## 8. Known limits

- A fixed-current-basket test has survivorship bias.
- Standard history is about two years; with a 252-session lookback the rolling strategies are tested on about one year. Extended History (about five years) lengthens that.
- A converted run values prices at the daily FX close, so it includes the currency move; the FX fee is charged, but not a separate bid/ask spread on the exchange rate.
- Not modelled: the Takeover Panel levy (1.50 GBP on UK trades above 10,000 GBP), share taxes of other countries and broker minimum fees.
- Today's stamp duty and FX fee rates and exemptions are applied to the whole past.
- Overlapping or very short test windows make differences between strategies statistically weak.
