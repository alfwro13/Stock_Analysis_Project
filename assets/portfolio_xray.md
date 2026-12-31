# 🔮 Portfolio X-ray — Risk & Diagnostics Report

The Portfolio X-ray is a same-page risk diagnostics view focused on the real blind spots of a small retail trader: hidden concentration, hidden correlation between holdings, and market/sector exposure that isn't visible from the holdings table alone.

It is explicitly **not** an institutional X-ray. There are no factor-model loadings and no benchmark attribution. It answers one ruthless question: *"Where am I secretly over-exposed, and what could hurt me that I'm not seeing?"*

---

## 🖥️ 1. How to Access It

The X-ray is embedded in the **Portfolio page**. It is not a separate page.

1. Open the **Portfolio** view.
2. In the **Total Investment bar** (the coloured bar directly below Market Pulse), click the **🔮 X-ray** button on the right side.
3. The portfolio table disappears and the X-ray report renders in its place.
4. To return to the table, click **← Back to Portfolio**.

**Account awareness:** The X-ray reads from the same account dropdown at the top-left of the page as the rest of the dashboard.

- Changing the dropdown **while in X-ray mode** re-renders the X-ray for the newly selected account without navigating away.
- Selecting **Global (All Accounts)** runs the X-ray across all active accounts combined, netting positions held in multiple accounts into a single weight (no double-counting).
- The **Total Investment / Market Value / P&L** figures in the bar above update live as you switch accounts in X-ray mode, and revert to the original values when you click back.

> **Cash is excluded everywhere.** All weights and percentages represent % of *invested capital* only. A tooltip on every percentage field states this explicitly.

---

## 📊 2. What the Report Shows

The report is split into four visual rows.

### Row 1 — Headline Risk Cards

Nine scannable single-number cards, each with a `?` tooltip explaining the metric in plain English:

| Card | What it measures | Colour thresholds |
|---|---|---|
| **Portfolio Beta** | How much the portfolio moves relative to the market. 1.4 = portfolio tends to drop ~14% when the market drops 10%. Measured from 5-day returns in the base currency over up to 2 years. | Amber > 1.1 · Red > 1.5 |
| **Ann. Volatility** | Annualised standard deviation of daily returns over the last 252 trading days — typical magnitude of annual price swings. | — |
| **Max Drawdown** | Worst peak-to-trough decline of today's mix of holdings over the last 252 trading days, in the base currency. Also the drawdown input of the Portfolio Heat Index. | Amber < −15% · Red < −25% |
| **VaR (95%, 1-day, recent volatility)** | The loss to expect on about one trading day in twenty, or worse, judged from recent volatility. It follows today's risk and is not a crash forecast. Also the VaR input of the Portfolio Heat Index. | — |
| **VaR if Everything Falls Together** | The VaR (95%) figure if all holdings moved as one (correlation 1). The gap to the VaR is what diversification saves on a bad day. In a sell-off holdings move closer together, so the real figure can move towards it. A what-if: not a forecast, not a crash loss and not the maximum loss. Not used by the Portfolio Heat Index, alerts or the Pre-Trade Check, so it is not compared with their limits. | — |
| **HHI Score** | Herfindahl-Hirschman Index — portfolio concentration score from 0 to 1. Below 0.15 = well diversified; above 0.25 = concentrated. | Amber > 0.15 · Red > 0.25 |
| **Top-5 Weight** | Percentage of the portfolio held in the five largest positions. | Amber > 35% · Red > 50% |
| **Risk-Weighted Correlation** | How far the holdings move as one, weighted by size and volatility and looking inside funds: 1 = no diversification, near 0 = well spread. Also the correlation input of the Portfolio Heat Index (`assets/risk_orchestrator.md`, section 2). | — |
| **Avg Correlation** | Average measured pairwise correlation of 5-day returns between the holdings. | Amber > 0.5 · Red > 0.7 |

One sentence under the cards puts the VaR and the VaR if Everything Falls Together side by side in money. It is shown when both exist and their rounded amounts differ.

When at least half of the holdings have no closing price from their market's last session, the report's data warnings include an **Old prices** sentence (`assets/risk_orchestrator.md`, section 9).

### Return and Risk Cards

A further set of cards appears when at least 30 days of returns are shared by the holdings: Historical VaR (95%, last 252 days), CVaR, Annual Return, Sharpe Ratio, Return / Worst Fall, skewness and excess kurtosis among them. Annual Return, Sharpe Ratio and Return / Worst Fall use all the stored history that the holdings share (about two years), show the day count, and read `N/A` below 252 days, with a warning naming the ticker with the shortest history. The Sharpe Ratio card shows its 95% range beside the figure: a range that includes 0 means the record is too short to tell the result from luck. No X-Ray Allocation Target is set on the Sharpe Ratio, for the same reason.

### Row 2 — Allocation Overview (Donut Charts)

| Chart | What it shows |
|---|---|
| **Instrument Type** | Direct equity vs ETF vs commodity — what you actually hold, at face value. |
| **True Sector Exposure** | ETFs are decomposed into their underlying sector weights (look-through). A global ETF that is 30% Technology contributes 30% of *its portfolio weight* to the Technology slice. Labelled **look-through** to make it unambiguous. |
| **Geographic Exposure** | Regional breakdown by continent, also look-through via Ghostfolio's `countries[]` data. |

Below the Currency Exposure section (next heading), a **Country Exposure** horizontal bar chart lists the 15 largest countries (the rest are summed as *Other countries*) from the same look-through data. A holding with no known country appears as an *Unknown* bar, so the bars add up to 100% of invested capital. The report carries it as `country_allocation` (`[{name, code, continent, weight}]`, descending); `_country_allocation()` is the one aggregation, shared with the *Country Concentration* targets.

### Currency Exposure

Two donuts under the **Currency Exposure** heading, drawn when the scope has holdings:

| Chart | What it shows |
|---|---|
| **FX / Currency Exposure** | Weight by the currency each position is quoted in, pence counted as GBP, whatever currency its trades were entered in; a GBP-listed S&P 500 ETF counts as GBP. Report key `fx_exposure`. |
| **Look-through Currency Exposure** | An estimate of the underlying currency. An ETF or fund is split by the currencies of its top-10 holdings' countries (the same countries as Country Exposure, rescaled to 100%; euro-area countries share EUR). A fund whose stored full name says it is currency-hedged (`GBP Hdg`, `GBPH`, `Hedged`) counts fully in its hedge currency, or in its quote currency when the name names none. Shares keep their quote currency and Treasury Bills the currency they were bought in. Capital whose currency cannot be resolved is `UNKNOWN`. Report key `currency_look_through` (`[{currency, weight}]`), built by `_currency_look_through()`. |

### Row 3 — Position Concentration

Horizontal bar chart of all holdings sorted by weight descending. Each bar is colour-coded:
- **Blue** — below the 10% amber threshold  
- **Amber** — between 10% and 20%  
- **Red** — above 20%

Dotted threshold lines at 10% and 20% are drawn on the chart. This makes over-concentration immediately visible without reading numbers.

### Risk Share per Holding

The **Risk Share** of a holding is its part of the portfolio's ups and downs over the last 252 trading days. It counts the size of the holding, how much it swings and how it moves with the others. All shares add up to 100%. A negative share means the holding offset the others. A UK Treasury Bill has a Risk Share of 0.

The chart has one bar for every holding with a measured share, sorted with the largest at the top, and a marker for the holding's share of the money. A bar longer than its marker means the holding causes more of the ups and downs than its size suggests. It is drawn when at least two holdings have a share.

Pointing at a bar shows both shares and the typical yearly swing of all holdings in money, with this holding and with it sold and kept as cash. The swing is in money because the X-ray leaves cash out: after a real sale its percentage would be of a smaller total and would not match.

A holding without a measured volatility, or missing from the stored correlation matrix, has no Risk Share and is named under the chart. Ann. Volatility counts it as having no risk, so it reads too low.

### Row 4 — Income & Unrealised P&L

Two income cards (weighted dividend yield + projected annual income) sit alongside a bar chart of every holding's unrealised gross P&L in base currency. Winners are teal; losers are red. Percentages are overlaid on each bar.

Each holding's dividend yield is the stored `stock_signals.dividend_yield` (a fraction), the same value the Portfolio Dividend Yield column shows. The weighted yield is the sum of weight × yield over the holdings with a known yield, a non-payer (yield 0) counting as 0; projected annual income is the sum of value × yield over the same holdings, in the base currency. A holding with no stored yield is unknown, not 0: it adds nothing to either figure and is left out of the covered share of value (`income.dividend_covered_weight`), which the cards show whenever it is below 100%. With no known yield both figures are `null` (shown as N/A). The Dividend Yield target finding names the covered share in its message and `covered_weight`; with no known yield it is not evaluated. The Ghostfolio dividend cache (`xray_dividend_cache`) is read only when `GHOSTFOLIO_ENABLED` is on and only for holdings that come from Ghostfolio; a Ghostfolio holding without a cache row falls back to `stock_signals`.

---

## 🗄️ 3. Data Architecture — Two Tiers

The X-ray uses two data tiers to keep page load fast.

### Tier A — Live Ghostfolio (fetched on demand)

Every time the X-ray loads or the account dropdown changes, a fresh API call is made to your Ghostfolio instance:

| Data | Ghostfolio endpoint |
|---|---|
| Holdings, weights, P&L | `GET /api/v1/portfolio/details?accounts=<scope>&range=max&withMarkets=true&withSummary=true` |
| Sector & geographic look-through | `holdings[].assetProfile.sectors[]` and `.countries[]` |
| Per-holding dividend yield | `GET /api/v1/portfolio/holding/{dataSource}/{symbol}` (cached by scheduler, not fetched live) |

**Cash exclusion:** holdings are filtered by `assetProfile.assetClass == "CASH"` and by an explicit set of ISO 4217 currency codes. The portfolio total is derived from the sum of `valueInBaseCurrency` across included holdings — `summary.totalValueInBaseCurrency` is deliberately ignored (it is contaminated by excluded accounts in some Ghostfolio configurations).

**Account scoping:** `Global` passes the explicit list of in-scope account IDs to Ghostfolio's `?accounts=` parameter. Individual accounts pass the single selected ID. The in-scope list is read from `config["GHOSTFOLIO_ACCOUNTS"]["active"]` — never from Ghostfolio's own `isExcluded` flag.

### Tier C — yfinance + SQLite Cache (pre-computed nightly)

The expensive calculations — beta, annualised volatility and the correlation matrices — are pre-computed by an APScheduler background job and stored in SQLite. **Page load never triggers a yfinance call.**

| SQLite Table | Contents |
|---|---|
| `xray_risk_cache` | Per-ticker beta vs SWDA.L and annualised volatility, in the base currency |
| `xray_correlation_matrix` | Two N×N pairwise correlation matrices as JSON blobs, in the base currency: `matrix_json` from overlapping 5-day returns (up to 504; `null` under 250 shared) and `daily_matrix_json` from the daily returns of the last 252 days (`null` under 30 shared) |
| `xray_returns_cache` | Per-ticker daily returns over all stored history (about two years), in each ticker's own currency |
| `sector_volatility` | Median 5-day volatility and beta of large US shares per sector, in the base currency: the volatility is behind the look-through of the Risk-Weighted Correlation, the beta is the Stress Tester's sector beta |
| `xray_dividend_cache` | Per-holding dividend yield and projected income of Ghostfolio holdings (written only when Ghostfolio is configured; built-in Accounts holdings use `stock_signals.dividend_yield`; the optional Portfolio/Watchlist Dividend Yield (Ghostfolio) column reads it only when `GHOSTFOLIO_ENABLED` is on) |

**Benchmark:** `SWDA.L` (iShares MSCI World ETF, London Stock Exchange). It is always fetched independently from Yahoo Finance regardless of whether it is a holding. A global equity benchmark suits a globally diversified portfolio better than a US-only index.  
**Lookback windows:** beta and the displayed pairwise correlations use overlapping 5-day returns (up to 504, at least 250); portfolio volatility, Risk Share, historical VaR, CVaR, tracking error, skewness, excess kurtosis and Max Drawdown use the last 252 trading days; VaR uses recent volatility over the last 370 daily returns. The figures built from the portfolio return series take each holding's last 252 returns and keep the days all of them share. Compound annual return, Sharpe Ratio and Return / Worst Fall use all the stored history that the holdings share.

### Base currency

Every risk figure is measured in `BASE_CURRENCY`. A return in another currency is compounded with the dated FX move of the **currency of its price line**, never of what a fund holds: a GBP line of a US fund already contains the USD/GBP move. A ticker whose currency is unknown (it is read from `stock_signals.currency`, else `asset_profiles.currency`) or has no stored FX history is left out and named in `data_warnings`. Cached rows of `xray_risk_cache` and `xray_correlation_matrix` carry `base_currency`; a row in another currency, or without one, counts as missing until the job writes it again.

---

## ⚙️ 4. Risk Metric Formulae

| Metric | Formula |
|---|---|
| **Beta (per asset)** | `Cov(r_asset, r_benchmark) / Var(r_benchmark)` on overlapping 5-day returns (at least 250 shared) |
| **Portfolio Beta** | `Σ wᵢ · βᵢ / Σ wᵢ` over the de-cashed holdings with a known beta; a UK Treasury Bill has beta 0 |
| **Ann. Volatility (per asset)** | `std(daily returns) × √252` |
| **Portfolio Volatility** | `√(wᵀ · Σ · w)` where `Σᵢⱼ = σᵢ · σⱼ · ρᵢⱼ` (daily), then annualised × √252 |
| **Risk Share** | `wᵢ · (Σ w)ᵢ / (wᵀ · Σ · w)`, with the `Σ` of Portfolio Volatility |
| **Typical yearly swing** | `Portfolio Volatility × invested value`, in the base currency |
| **Yearly swing if sold** | `√(wᵀ · Σ · w − 2 · wᵢ · (Σ w)ᵢ + wᵢ² · σᵢ²) × √252 × invested value`: the holding turned into cash, the other holdings as they are |
| **VaR (95%, 1-day, recent volatility)** | `σ_recent × 1.6449 × portfolio_value`, where `σ_recent²` is an exponentially weighted average (factor 0.97) of the squared daily returns of today's mix over the last 370 days, seeded with the first 120. Holdings with under 120 returns are left out, named, and the rest scaled up; under half of the weight measured gives no figure |
| **VaR if Everything Falls Together** | `Σ wᵢ · σ_recent,ᵢ × 1.6449 × portfolio_value`, where `σ_recent,ᵢ` is each holding's own recent volatility, worked out as `σ_recent` is for the mix, with the same holdings left out and the same scaling up. A fund counts as one holding. A UK Treasury Bill adds nothing. No figure when the VaR has none |
| **Risk-Weighted Correlation** | `wᵀ · C₅ · w / (Σ wᵢ · sᵢ)²`, with `C₅` the covariance of 5-day returns and `sᵢ` each holding's standalone volatility (a fund: that of the shares inside it) |
| **Historical VaR (95%, last 252 days)** | the 5th percentile of the portfolio return series over the last 252 days, every day counted equally |
| **Portfolio return series** | `Σ wᵢ · rᵢ` with today's weights, in the base currency. A UK Treasury Bill earns the short rate at its own weight; a holding with no cached returns or no FX rate is left out and the others are scaled up |
| **Max Drawdown** | `min over t of (valueₜ / running_max(value) − 1)` over the trailing year of the portfolio return series, with the value before the first return counting as a peak |
| **Compound Annual Return** | `Π(1 + r)^(252 / days) − 1` over all shared days |
| **Sharpe Ratio** | `mean(x) / std(x) × √252`, where `x = r − rf_day / 252` (arithmetic mean) and `rf_day` is that day's short rate (see below) |
| **Sharpe 95% range** | `S ± 1.96 × √(252 / days × (1 + S² / 504))` (Lo, 2002; see the sources below) |
| **Return / Worst Fall** | `Compound Annual Return / abs(Max Drawdown)`, both over all shared days. The Calmar ratio is the same sum over 36 months |
| **HHI** | `Σ wᵢ²` |

**Short rate.** `helpers.short_rate_helpers.short_rates_on()` gives each date the stored Bank Rate (GBP) or Fed funds rate (USD) from `macro_indicators`, the last one, as long as the rate was last published no more than 45 days before that date. A date without one, and every date in another base currency, takes the configured `RISK_FREE_RATE`, and a data warning says for how many days it is assumed.

**Why these formulas, and their sources**

- **Sharpe Ratio.** Mean and standard deviation come from the same series of returns above the short rate, which is Sharpe's own definition: W. F. Sharpe (1994), "The Sharpe Ratio", Journal of Portfolio Management 21(1), [doi:10.3905/jpm.1994.409501](https://doi.org/10.3905/jpm.1994.409501), [author's copy](https://web.stanford.edu/~wfsharpe/art/sr/sr.htm).
- **Sharpe 95% range.** A. W. Lo (2002), "The Statistics of Sharpe Ratios", Financial Analysts Journal 58(4), [doi:10.2469/faj.v58.n4.2453](https://doi.org/10.2469/faj.v58.n4.2453). The formula assumes that returns are independent and alike over time. Real returns are not quite, so the true range can be wider.
- **VaR from recent volatility.** It follows the risk carried at present. P. Gurrola-Perez and D. Murphy (2015), Bank of England [Working Paper 525](https://www.bankofengland.co.uk/working-paper/2015/filtered-historical-simulation-value-at-risk-models-and-their-competitors), give 0.94 to 0.99 as the usual range of the factor. 0.97 is this app's choice, because a lower factor makes the figure jump more from day to day. In a backtest on long index series this method had a lower loss than a bell-curve, a historical and a volatility-adjusted historical VaR. In the 2007 to 2009 crisis the volatility-adjusted historical VaR was exceeded on fewer days.
- **VaR if Everything Falls Together uses correlation 1.** An assumed stressed correlation, such as 0.8, would need a number that nothing here measures. Correlation 1 needs none, and it is the upper limit of what lost diversification can do to the VaR at today's volatilities. It does not limit the loss: volatilities can rise, and a day can be far worse than one in twenty.
- **Beta from 5-day returns.** Exchanges close at different times and some shares react late, so 1-day returns make beta read too low. The problem is described by M. Scholes and J. Williams (1977), Journal of Financial Economics 5(3), [doi:10.1016/0304-405X(77)90041-1](https://doi.org/10.1016/0304-405X%2877%2990041-1), and E. Dimson (1979), Journal of Financial Economics 7(2), [doi:10.1016/0304-405X(79)90013-8](https://doi.org/10.1016/0304-405X%2879%2990013-8). They correct it with other estimators; longer returns are this app's simpler way.
- **Risk-Weighted Correlation.** It is 1 divided by the square of the diversification ratio of Y. Choueifaty and Y. Coignard (2008), "Toward Maximum Diversification", Journal of Portfolio Management 35(1), [doi:10.3905/JPM.2008.35.1.40](https://doi.org/10.3905/JPM.2008.35.1.40). Counting a fund as the shares inside it is this app's addition.
- **This app's own choices:** the 252-day minimum for yearly figures (a shorter record would be scaled up), the 250-day minimum for beta and the 45-day age limit of the short rate.

---

## 🔄 5. The Scheduler Job

**Job ID:** `xray_risk_cache_job`  
**Schedule:** Mon–Fri at `SCHEDULING.XRAY_RISK_CACHE.TIME` (default 23:05, `USER_TIMEZONE` wall-clock; Settings → Background Automation Schedulers → Portfolio X-ray Risk Cache). The job reads the daily bars the Quantamental Analysis Engine writes and the Heat Index reads its cache, so the time belongs after the former and before the Risk Orchestrator Scan; a time before the close leaves the cache, the Heat Index and `get_xray`/`get_heat_index` one session behind.  
**Entry point:** `risk.xray_engine.run_xray_precompute()`

The job:
1. Reads all held tickers (`accounts.accounts_engine.get_combined_holdings()`), leaving out those excluded from Yahoo fetches.
2. Reads all stored daily adjusted returns for every ticker **plus** the SWDA.L benchmark, from the stored daily history. On a day only some of them have a price (a holiday in one market, a fund whose price arrives late), the others keep their last close for up to 5 days (`risk.xray_engine.MAX_CARRIED_CLOSE_DAYS`): the day stays in the portfolio series that needs every holding (historical VaR, CVaR, drawdown, Sharpe, the Tearsheet, the optimiser), the holding counts as flat on it, and, when it is priced again within that limit, its whole move counts on that day (after a longer gap the move is not counted). A ticker priced on fewer than half the days of its own history is not carried, so its risk figures stay empty instead of reading as zero. Weekend bars of a 7-day market are left out, so its weekend move counts on Monday.
3. Writes each ticker's returns, in its own currency, to `xray_returns_cache`, and computes beta and annualised volatility from the converted returns into `xray_risk_cache`. In the same transaction it deletes the `xray_returns_cache` rows of tickers it did not write in this run (e.g. sold tickers); readers also count a row whose `last_updated` is not the newest in the table as not cached. The benchmark is exempt from both.
4. Computes the two raw pairwise correlation matrices and writes them to `xray_correlation_matrix`. The 5-day matrix gives the average and highest pairwise correlation, scope-wide and per holding, from measured pairs only; a holding with no measured pair has a `null` max pairwise correlation, and a data warning names the unmeasured pairs. The daily matrix gives portfolio volatility, Risk Share and the Monte Carlo correlations, where an unmeasured pair counts as 0.
5. Stores the sector volatilities and betas (against SWDA.L) of large US shares in `sector_volatility` (`risk.current_risk.refresh_sector_volatilities()`). A failure here is logged and does not fail the job.
6. When Ghostfolio is configured, authenticates with it and fetches per-holding dividend yield, writing to `xray_dividend_cache`.

**First-run / immediate population:** Go to **Settings → 🤖 Background Automation Schedulers → 🔮 Portfolio X-ray Risk Cache** and click **▶️ Run Now**. This queues the job immediately. The job may take 30–60 seconds depending on portfolio size and Yahoo Finance response times. Check System Notifications for the completion message.

If the cache has not yet run, the X-ray still loads — the allocation charts and concentration bar are driven entirely by live Ghostfolio data. The headline risk cards will show `N/A` for beta, volatility, VaR, the Risk-Weighted Correlation and the diversification score, and a yellow warning banner will explain why.

---

## 📁 6. Key Files

| File | Role |
|---|---|
| `risk/xray_engine.py` | All backend logic: `GhostfolioXRayClient`, `XRayRiskComputer`, `assemble_xray_report()`, centralised `XRAY_TOOLTIPS` glossary |
| `db/schema.py` | Schema for the X-ray cache tables (`xray_risk_cache`, `xray_correlation_matrix`, `xray_returns_cache`, `xray_dividend_cache`) and `sector_volatility` (re-exported from `db/database.py`) |
| `risk/current_risk.py` | Recent-volatility VaR, Risk-Weighted Correlation and the sector volatilities and betas |
| `scheduling/scheduler_jobs.py` | `run_xray_risk_cache_job()` wrapper |
| `scheduling/scheduler_engine.py` | Always-on CronTrigger registration in `reload_scheduler()` |
| `api/routes.py` | `GET /api/xray?account_id=` (report) · `POST /api/xray/trigger` (manual trigger) |
| `templates/portfolio.html` | Plotly CDN, X-ray link in summary bar, panel `<div>`, all chart/render JavaScript |
| `static/css/styles.css` | All X-ray CSS (appended at end of file under `Portfolio X-ray Panel` comment) |

---

## ⚠️ 7. Known Limitations

- **Risk metrics require the cache to have run at least once.** On a brand-new installation, click **▶️ Run Now** in Settings before using the X-ray.
- **New holdings added after the last cache run** will show `N/A` for beta/vol until the next scheduled run. A warning banner lists the affected tickers.
- **Dividend data** is per-holding and fetched via Ghostfolio one call at a time, so it is cached by the scheduler rather than on page load. Accumulating funds (e.g. most Vanguard ETFs) correctly return 0.
- **ETF look-through sub-holdings** (`assetProfile.holdings[]`) are top-10 only in Ghostfolio and are not used for concentration math. Sector and geographic look-through via `assetProfile.sectors[]` and `assetProfile.countries[]` are complete and accurate.
- **Short history.** Every past-return figure describes today's mix of holdings, not what the account actually held, and is limited by the holding with the shortest history.
