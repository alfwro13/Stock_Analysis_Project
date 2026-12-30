# Portfolio Tearsheet

## Purpose

A native performance-analytics report covering the metric set of the [quantstats](https://github.com/ranaroussi/quantstats) Python library — risk-adjusted return ratios, drawdown duration analysis, distribution/tail stats, and win/loss statistics — computed entirely from the app's own cached daily return history, with **no external dependency and no HTML report generator**.

quantstats itself was evaluated and rejected as a dependency: its `__init__.py` unconditionally imports `plots`/`reports`, dragging in `seaborn`/`tabulate` purely to satisfy an import chain for functionality never used, and its report generator renders static matplotlib images incompatible with this app's Bootstrap5 + Plotly.js front end. Instead, the ~18 metrics that are genuine gaps versus what `risk/xray_engine.py` already computes were reimplemented natively in `risk/performance_analytics_engine.py`, in this codebase's own style.

## Engine

**`risk/performance_analytics_engine.py`** — pure computation, on-demand only, no scheduled job, no DB writes. Mirrors `tools.monte_carlo_engine.run_simulation()`'s shape (one call in, one JSON-serialisable dict out).

Key functions:

| Function | Purpose |
|----------|---------|
| `assemble_performance_report(account_id)` | Public entrypoint — resolves the scope's holdings, fetches the return series, computes all metrics and chart data |
| `compute_return_metrics(returns, rf, min_annualised=252)` | Public entrypoint for any supplied daily return series — returns the compound annual return, the four metric groups and the dated drawdown series; the annual return, Sortino and Return / Worst Fall are `None` below `min_annualised` returns. `assemble_performance_report()` calls it, and the Strategy Backtester (`backtesting/strategy_backtest_engine.py`) uses it for each equity curve with a 30-return minimum, so both use the same formulas |
| `_sortino_ratio`, `_calmar_ratio`, `_omega_ratio`, `_profit_factor` | Risk-adjusted return ratios |
| `_drawdown_stats` | Longest drawdown duration, time underwater, Ulcer Index — from the full dated drawdown series |
| `_distribution_stats` | Best/worst day, best/worst month, tail ratio |
| `_win_loss_stats`, `_max_consecutive` | Win rate, average win/loss, payoff ratio, longest win/loss streaks |
| `_monthly_returns`, `_monthly_heatmap_matrix` | Calendar-month compounded returns, reshaped into a year × month grid for the heatmap chart |
| `_underwater_chart_data`, `_cumulative_growth_chart_data`, `_histogram_chart_data` | Chart-payload shaping |

It depends on these functions in `risk/xray_engine.py`, shared with `assemble_xray_report()`:

| Function | Purpose |
|----------|---------|
| `get_scope_return_series(holdings, total_value, lookback=252)` | Weighted daily portfolio + benchmark return series (`pd.Series`, `DatetimeIndex`) for an already-resolved scope, derived from `xray_returns_cache` — single source of truth shared by X-ray and the Tearsheet. `lookback=None` reads all stored history. Both series are in the base currency; a UK Treasury Bill earns the short rate at its own weight |
| `annualized_return(returns)` | CAGR-style annualisation of a daily return series |
| `native_max_drawdown(returns)` | Peak-to-trough max drawdown *and* the full dated drawdown series, derived from the return series itself and measured from the value before its first return |
| `excess_returns(returns, rf)` | Daily returns above `rf / 252` (one rate, or one per date), the series behind Sharpe, Sortino and Omega |

## Metrics

The report uses all the stored history that the scope's holdings share (about two years). It needs **at least 30 shared trading days**; below that, `metrics`/`charts` are `null` and `data_warnings` explains why. The compound annual return, Sortino and Return / Worst Fall need **at least 252**, and are `null` below that with a warning naming the ticker with the shortest history. A holiday in one market or a late fund price does not remove the day: the holding keeps its last close for up to 5 days (`assets/portfolio_xray.md`, section 5).

### Risk-Adjusted Return Ratios

```
x        = daily return − short rate of that day / 252

Sortino  = mean(x) × 252 / Downside Deviation
           Downside Deviation = √(mean(min(x, 0)²) × 252), over ALL days
           (null when no day is below the risk-free rate)

Return / Worst Fall = Compound Annual Return / |Max Drawdown|
           (JSON key `calmar_ratio`; the Calmar ratio is the same sum over 36 months)

Omega    = Σ(daily excess return above rf/252, where positive)
           / |Σ(daily excess return above rf/252, where negative)|
           (rf = the short rate of that day)

Profit Factor = Σ(positive daily returns) / |Σ(negative daily returns)|
```

**Risk-free rate.** Each day takes the stored Bank Rate (GBP) or Fed funds rate (USD) of the base currency (`helpers.short_rate_helpers.short_rates_on()`, `assets/portfolio_xray.md`, section 4), as X-ray's Sharpe ratio does. A day without a recent stored rate takes `RISK_FREE_RATE` (default 4.5%), and `data_warnings` says for how many days it is assumed.

**Why this Sortino formula.** The shortfall is averaged over all days, days without one counting as zero. Using only the losing days, or their spread, is a common mistake: steady equal losses would look riskless. Source: T. N. Rollinger and S. T. Hoffman, "Sortino: A 'Sharper' Ratio", Red Rock Capital. A record without a day below the target has no Sortino ratio, not zero. Sources for the Sharpe Ratio are in `assets/portfolio_xray.md`, section 4.

### Drawdown Analytics

```
Max Drawdown   = min(cumprod(1 + returns) / running_max(cumprod(1 + returns)) − 1)
Longest Drawdown (days) = longest run below a high, in calendar days from that high until it is reached again (or until the last day, if it has not been)
Time Underwater (days)  = calendar days since the drawdown series last touched 0
Ulcer Index    = √(mean(drawdown_pct²))
```

### Distribution / Tail Stats

```
Best/Worst Day    = max/min(daily returns)
Best/Worst Month  = max/min(calendar-month compounded returns)
Tail Ratio         = |95th percentile daily return| / |5th percentile daily return|
```

### Win/Loss Stats

```
Win Rate            = count(returns > 0) / count(returns)
Average Win/Loss    = mean(positive returns) / mean(negative returns)
Payoff Ratio        = Average Win / |Average Loss|
Max Consecutive Wins/Losses = longest run of same-signed daily returns
```

## Charts

| Chart | Data |
|-------|------|
| Underwater / Drawdown | Full dated drawdown series, filled area |
| Cumulative Growth vs. Benchmark | Portfolio and benchmark return series, each indexed to 100 |
| Monthly Returns Heatmap | Year × month grid of compounded monthly returns |
| Daily Return Distribution | Histogram of daily returns with mean and Historical VaR 95% reference lines |

All four are rendered client-side with Plotly (`static/js/performance_analytics.js`), following the same conventions as every other chart in the app (AGENTS.md rule 18): centered titles, legend below the plot, `yaxis.automargin`, a shared responsive-height helper, and the CSS class-toggle fullscreen pattern.

## Relationship to X-ray and Monte Carlo

- **X-ray** (`/portfolio` → X-ray panel) computes Sharpe Ratio, historical VaR/CVaR, skewness/kurtosis, beta, volatility, Return / Worst Fall and Max Drawdown from the same `xray_returns_cache` returns. Return / Worst Fall is on both pages and covers all shared history on both; X-ray's Max Drawdown covers the trailing year, the Tearsheet's all shared history.
- **Monte Carlo Wealth Simulator** (`/monte-carlo`) is forward-looking — it projects future wealth via correlated GBM simulation. The Tearsheet is backward-looking — it summarises historical performance. They share no calculations, but share the account-tile picker data (`accounts.accounts_engine.list_scope_accounts_with_values()`), so both pages' account pickers stay in sync.

## Data sources

| Data | Source |
|------|--------|
| Per-ticker daily returns | `xray_returns_cache` (populated by the nightly X-ray risk cache job) |
| Holdings/weights | `risk.xray_engine.resolve_scope_holdings(account_id)` — Ghostfolio (optional) + built-in Trading accounts |
| Risk-free rate | `macro_indicators` (Bank Rate, Fed funds rate); `config.json` → `RISK_FREE_RATE` for dates without one |

This feature has no database table and no scheduled job of its own — it reads an existing cache and computes everything at request time.

## API

`GET /api/performance-analytics/report?account_id=all|<ghostfolio-uuid>|acct:{id}` — returns `{"status": "success", "account_id": ..., "annualized_return": ..., "return_days": ..., "metrics": {...}, "charts": {...}, "data_warnings": [...]}` (`metrics`/`charts` are `null` if fewer than 30 overlapping cached days exist).

`GET /api/performance-analytics/accounts` — account-tile list + total value for the scope picker, shared with `GET /api/monte-carlo/accounts` via `accounts.accounts_engine.list_scope_accounts_with_values()`.

Full schema: see `assets/api_reference.md`.

## UI surface

`/performance-analytics` (Tools page card: "📊 Portfolio Tearsheet") — on-demand, no scheduler job. It appears in the Workflow Monitor as the `performance_analytics_source` `non_job` entry in `scheduling.scheduler_manifest.JOB_GRAPH` (consumes `xray_caches`, `macro_indicators` and `portfolio`, produces nothing), matching the Monte Carlo Wealth Simulator's `monte_carlo_source` entry.

## Limitations

- **Native math, not a quantstats wrapper.** Formulas were reimplemented from quantstats' documented methodology, not copied from its source — while they follow standard, widely-published definitions (Sortino, Calmar, Omega, Ulcer Index), a byte-for-byte numeric match against `quantstats.stats.*` output was not verified.
- **Minimum history applies per scope.** A newly-added holding, or a scope with sparse cached history, shows metrics as unavailable (all of them below 30 shared days, the annualised ones below 252) until enough overlapping days accumulate.
- **Benchmark-dependent chart.** The Cumulative Growth chart needs both the portfolio and benchmark (`SWDA.L`) return series aligned; if the benchmark isn't cached for the scope's tickers, that chart alone shows "no data" while metric cards still populate.
