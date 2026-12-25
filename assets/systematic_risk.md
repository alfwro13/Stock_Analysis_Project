# **🏛️ Sovereign Interest Rate Systematic Risk Architecture**

This specification document outlines the mathematical, database, and software architecture governing sovereign interest-rate systemic risk within the Quantamental Web Terminal.

## **1\. Macroeconomic Foundations: The Gravity of Interest Rates**

In institutional finance, interest rates function as the "gravitational pull" on all financial assets. When interest rates rise, the present value of future corporate cash flows shrinks. This compression impacts stock prices through two primary channels:

### **A. Discounted Cash Flow (DCF) Multiple Compression**

Equity valuations are calculated by discounting projected future cash flows back to the present day. The discount rate is heavily tied to the "risk-free" rate of return offered by government bonds. When government bond yields surge, the risk-free rate climbs, and — because the discount rate sits in the denominator of the DCF formula — any upward movement in sovereign yields mathematically shrinks the present value of all future cash flows. This effect is exponentially worse for high-growth tech companies (high-multiple stocks) because their most substantial cash flows are expected far in the future, compounding the discounting penalty.

### **B. Leverage & Debt Refinancing Vulnerability**

For highly leveraged companies, a high interest rate environment represents an immediate cash-drain threat. Corporations with high Debt-to-Equity ratios must refinance their maturing short-term debt at significantly higher coupon rates. This increases interest expenses, directly compressing net profit margins and raising default risks.

## **2\. Mathematical Implementations in the App**

The terminal implements **three** distinct, independently-scoped engines around sovereign yields — a daily per-country threat classifier, an intraday shock alert, and a per-asset rolling correlation. They read different tickers and run on different schedules; do not assume they share thresholds or a single "systemic threat level."

### **A. Daily Systemic Threat Classification — `macro/regime_engine.py:calculate_systemic_macro_threat()`**

Runs once per day (as part of the `market_regime_job`, alongside `calculate_market_regime()`). Unlike the old unified model, the **US and UK sides are scored and stored completely independently** — there is no single blended `systemic_threat_level`; there are `us_threat_level` and `uk_threat_level` columns, each with its own thresholds.

**US side** is derived from **`^TNX` (the 10-Year US Treasury Note), not `^TYX` (the 30-Year Bond)**. `^TYX` is still fetched and stored (`tyx_close`) for display/reference, but it does not feed the threat classification. When `^TNX` gives fewer than 4 closes, LSE Data's stored US 10Y closes (at most 5 days old) stand in, with a `data_provenance` row (dataset `macro_regime`).

**UK side** is derived from one series, FT.com's live 10-year gilt yield (`markets.gilt_engine.GiltDataService.fetch_live_ft_yield()`, fetched once per run by `macro.regime_engine._gilt_readings()`). The reference for the velocity is the FT yield an earlier run stored in `macro_regimes.uk_gilt_close`: the newest row dated 4 to 10 days before the run's date (the 10-day bound matches the `^TNX` window, so a long FT outage cannot stretch the velocity over weeks). The Bank of England series in `UK_GILT_BASELINE.parquet` sits a few basis points from FT's, so it is never mixed into the velocity or the level. When FT's yield cannot be read, LSE Data's stored 10Y close (at most 5 days old) stands in, with a `data_provenance` row (dataset `macro_regime`); without one, `uk_gilt_close`, `uk_yield_velocity` and `uk_threat_level` are stored as `NULL` (the UK threat level is never derived from `^TNX` or from a Bank of England print).

**UK side without a prior reading:** when `macro_regimes` holds no FT yield dated 4 to 10 days back, the velocity cannot be measured, so `uk_yield_velocity` and `uk_threat_level` are stored as `NULL` while `uk_gilt_close` is still written (it is the reference for later runs). FT's yield has two decimals, so the velocity moves in steps of about 1 bp.

**US side without a prior reading:** when `^TNX` has no row 4+ days back, the velocity cannot be measured, so `us_yield_velocity` and `us_threat_level` are stored as `NULL` (never a velocity of 0 and a level-only GREEN/YELLOW/RED); `tnx_close`, the other closes and the UK side are still written. The Portfolio risk summary then shows the US box as "N/A", like the UK box, and the AI prompts print "N/A".

**Failed fetches are `NULL`, never a placeholder.** When Yahoo returns nothing for `^TYX`, `DX-Y.NYB` or `GBPUSD=X`, `tyx_close`, `dxy_close` and `gbpusd_close` are stored as `NULL` (not `0.0`, and `tyx_close` is not copied from `^TNX`). The row is an upsert: a rerun on the same date whose fetch failed (or whose US/UK velocity could not be measured) keeps the good value an earlier run stored for that date, and a successful rerun replaces it. Readers treat `NULL` as unavailable: the risk summary shows the UK box as "N/A", the AI prompts print "N/A", and `GET /api/macro-conditions` / the MCP `get_market_regime` tool return `null`.

For each side, the engine computes a 3-trading-day yield velocity in **basis points**, using a date-based lookback (not a fixed `iloc[-4]` offset) so it survives weekends/holidays:

```
us_velocity_bps  = (curr_tnx  - tnx_4_days_ago)  * 100.0
gilt_velocity_bps = (curr_gilt - gilt_4_days_ago) * 100.0   # both from FT.com
```

**Thresholds** (`macro/regime_engine.py`, calibrated to the post-2022 rate environment — see Section 4 for the full table):

```
# US (^TNX-based)
if us_velocity_bps >= 30.0 or curr_tnx >= 4.75:
    us_threat_level = "RED"
elif us_velocity_bps >= 15.0 or curr_tnx >= 4.25:
    us_threat_level = "YELLOW"
else:
    us_threat_level = "GREEN"

# UK (Gilt-based)
if gilt_velocity_bps >= 30.0 or curr_gilt >= 5.0:
    uk_threat_level = "RED"
elif gilt_velocity_bps >= 15.0 or curr_gilt >= 4.5:
    uk_threat_level = "YELLOW"
else:
    uk_threat_level = "GREEN"
```

Both results are written to `macro_regimes` (see Section 3) and immediately feed `classify_macro_regime()`, which layers on the broader business-cycle label (`Stagflation`/`Credit Stress`/`Late Cycle`/`Neutral`/`Not enough data`) used elsewhere in the app.

### **B. Intraday Yield Shock Warning — `alerts/intraday_orchestrator.py`**

A **separate, narrower** engine that runs inside the 5-minute intraday scan loop during active market hours. It watches exactly two tickers, `["^TYX", "SPY"]` — **this is the one place in the app that genuinely reacts to the 30Y Treasury**, and it has no UK Gilt component at all (the message-building branch for a non-`^TYX` ticker is currently dead code, since `^TYX` is the only yield ticker in that list).

It compares the current intraday price to the session's opening price:

```
m_spike = ((m_curr - m_open) / m_open) * 100.0
if m_spike >= _MACRO_YIELD_SURGE_PCT:   # 1.5%
    ...fire "SYSTEMIC MACRO ALERT" via notifications.notification_engine.notify()...
```

`_MACRO_YIELD_SURGE_PCT = 1.5` (a module-level constant in `alerts/intraday_orchestrator.py`). The alert is dispatched through the unified notification router (`notify()`, source `Macro`) rather than a direct Nextcloud call, and is deduplicated/cooldown-gated via `_evaluate_alert_gate()` like the other intraday condition-severity alerts (see AGENTS.md rule 19).

### **C. 60-Day Rolling Asset-Yield Correlation — `quant/quant_signals.py`**

To determine if an individual stock is sensitive to interest rate fluctuations, the nightly Quant Scan (`QuantEngine.analyze_ticker()`) calculates the rolling Pearson correlation coefficient between the daily returns of the asset and the daily returns of a sovereign-yield benchmark over a 60-day window:

```python
yield_baseline = "UK_GILT_BASELINE" if is_uk_asset else "TYX_BASELINE"
...
rolling_corr = asset_returns.rolling(window=60).corr(yield_returns)
```

**This correlation deliberately still benchmarks US assets against the 30Y Treasury (`TYX_BASELINE.parquet`)**, not the 10Y — a genuine, intentional difference from Section A's threat classifier, which switched to 10Y. A `TNX_BASELINE.parquet` file is fetched and cached (`data_engine.py`) but is not currently consumed by this correlation calculation. UK assets are benchmarked against `UK_GILT_BASELINE`, same as Section A.

The result is stored per-ticker in `stock_signals.yield_correlation`. **The threshold:** a correlation ≤ **-0.3** indicates a strong inverse relationship, meaning the stock's price tends to fall whenever bond yields rise — this is the exact value the Stock Detail page checks (Section 5B).

## 3\. Database Schema & Storage Structures

```sql
-- Table tracking the daily per-country sovereign yield threat classification
CREATE TABLE IF NOT EXISTS macro_regimes (
    date TEXT PRIMARY KEY,
    tyx_close REAL,              -- US 30Y Treasury close yield (display/reference only — not used in threat classification)
    tnx_close REAL,              -- US 10Y Treasury close yield (drives us_threat_level)
    dxy_close REAL,              -- US Dollar Index close (NULL when the fetch failed)
    uk_gilt_close REAL,          -- UK 10Y Gilt yield read from FT.com, else LSE Data's close (drives uk_threat_level; NULL when neither could be read)
    gbpusd_close REAL,           -- GBP/USD exchange rate (NULL when the fetch failed)
    us_yield_velocity REAL,      -- 3-day US yield rate of change, in basis points
    us_threat_level TEXT,        -- GREEN, YELLOW, or RED
    uk_yield_velocity REAL,      -- 3-day UK gilt rate of change, in basis points (FT vs FT; NULL without an FT reading 4-10 days back)
    uk_threat_level TEXT         -- GREEN, YELLOW, or RED
    -- plus the Macro Regime columns written by classify_macro_regime()
    -- see db/schema.py for the full column set.
);

-- Table storing individual asset profiles with the yield-sensitivity correlation
CREATE TABLE IF NOT EXISTS stock_signals (
    ticker TEXT PRIMARY KEY,
    current_price REAL,
    trailing_pe REAL,
    debt_to_equity REAL,
    yield_correlation REAL,      -- 60-day rolling Pearson correlation vs. TYX_BASELINE (US) or UK_GILT_BASELINE (UK)
    composite_score INTEGER,
    overall_signal TEXT,
    educational_notes TEXT,
    setup_tags TEXT
);
```

Threat levels are stored per region in `us_threat_level` and `uk_threat_level`; there is no combined `systemic_threat_level` or `threat_source` column.

## 4\. Threat Level Thresholds & Classifications

The `macro/regime_engine.py:calculate_systemic_macro_threat()` function maps each country's yield level and 3-day velocity into three independent danger zones. **US and UK have separate thresholds — they are not symmetric.**

| Level | US (`^TNX`) | UK (Gilt) |
|---|---|---|
| 🔴 RED | velocity ≥ 30 bps/3-day, or level ≥ 4.75% | velocity ≥ 30 bps/3-day, or level ≥ 5.0% |
| 🟡 YELLOW | velocity ≥ 15 bps/3-day, or level ≥ 4.25% | velocity ≥ 15 bps/3-day, or level ≥ 4.5% |
| 🟢 GREEN | below both YELLOW conditions | below both YELLOW conditions |

### 🔴 RED THREAT (Catastrophic Liquidation)

- **Meaning:** Bond markets are experiencing extreme liquidation pressure, or yields have breached structural containment levels. Expect immediate valuation compression.

### 🟡 YELLOW THREAT (Multiple Compression Warning)

- **Meaning:** Rates are rising rapidly, indicating capital is exiting high-growth equities to lock in risk-free sovereign debt.

### 🟢 GREEN THREAT (Stable Environment)

- **Meaning:** Sovereign bond markets are calm, creating a supportive background for equities.

These thresholds are calibrated to the post-2022 rate environment and are intentionally hardcoded in `macro/regime_engine.py` rather than user-configurable.

## 5\. Downstream Code Workflows: How Your App Protects You

### A. Intraday Yield Shock Warning (`alerts/intraday_orchestrator.py`)

See Section 2B. This is the only real-time (5-minute) reaction to sovereign yields — a `^TYX` intraday spike of ≥1.5% versus the session open fires a Nextcloud alert (via `notifications.notification_engine.notify()`) warning that "the cost of capital is experiencing a violent intraday shock."

### B. The Stock Detail Warning Badge (`templates/stock_detail.html`)

When you open an individual stock's page, `pages/page_data_stock.py` queries the database for the stock's `yield_correlation`, `trailing_pe`, and `debt_to_equity`. If the stock is both leveraged/expensive and has a strong negative yield correlation, it displays a warning badge:

```jinja
{% if stock.yield_correlation is not none and stock.yield_correlation <= -0.3 %}
    ...
    <span class="yield-sensitive-tag">⚠️ Yield Sensitive (Macro Trap)</span>
    ...
{% endif %}
```

This warning keeps you informed of underlying macro vulnerabilities whenever you review an asset. Note this badge is driven by Section 2C's 30Y-benchmarked correlation, not by Section A's 10Y-benchmarked daily threat level — a stock can show "Yield Sensitive" independent of what today's `us_threat_level`/`uk_threat_level` reads.

### C. US/UK Threat Summary Cards (Portfolio page)

`templates/partials/risk_summary.html` renders two independent floating widget cards — "🇺🇸 US 10Y Treasury" and "🇬🇧 UK 10Y Gilt" — each colored per its own `us_threat_level`/`uk_threat_level` and showing its own 3-day velocity in bps, sourced directly from `macro_regimes`. See AGENTS.md rule 18 for the shared floating-widgets card convention this partial follows.

Each card also carries a **Yield vs Nominal GDP** line under the velocity line — the 10Y yield from `macro_regimes` (`tnx_close` / `uk_gilt_close`) against the latest nominal GDP YoY% (`macro_indicators.us_nominal_gdp_yoy` / `uk_nominal_gdp_yoy`), e.g. `10Y 4.30% vs nominal GDP growth 5.10% → yield is 0.8 pp below growth which is accommodative: a tailwind for growth and equity valuations.` (above growth reads `which is restrictive: a headwind for growth and equity valuations.`). Both the Portfolio and Market Sentiment routes call the one `macro.macro_data_engine.yield_gdp_link(macro_regime)`, which returns `{yield_pct, gdp_yoy, gap_pp, status}` per region (`BELOW`/`ABOVE`), or `None` — so the line is simply omitted — when either number is missing. A GDP figure counts as missing once no new release has arrived for more than 200 days (`MACRO_MAX_AGE_DAYS`). It is display-only context for a rule of thumb (rising yields matter less while the 10Y yield stays below nominal GDP growth): it never feeds `us_threat_level`/`uk_threat_level` or any alert.

### D. Yield vs Nominal GDP chart (Market Sentiment page)

The US and UK sections of `/market-sentiment` each carry a "Yield vs Nominal GDP" chart (`visuals.macro.create_yield_vs_gdp_chart(df_yield, df_gdp, region, gdp_known)`, where `gdp_known` is `False` on the yield dates whose GDP figure is past its age limit): the 10Y yield (`TNX_BASELINE.parquet` for the US, `UK_GILT_BASELINE.parquet` for the UK, read through `news.sentiment_engine.fetch_parquet_data()`) and nominal GDP YoY% (`macro.macro_data_engine.get_nominal_gdp_yoy_series(region)`) on one % axis, with the gap shaded green while the yield is below growth and red once it is above; hovering the yield line shows the gap in percentage points. The GDP line joins the quarterly release points with straight lines (the days the stored value changes), so it declines or rises gradually between releases rather than stepping; after the latest release it is held flat for up to 200 days. Past that age the GDP line and the shading end, the yield line goes on, and its hover text leaves the gap out. A stretch without releases in the middle of the history is a break in both. The history is the `macro_indicators` window (about 2 years, so roughly 8 quarterly GDP points). No correlation statistic is shown — the rule of thumb compares levels, and ~8 quarterly points cannot support a meaningful correlation.

**GDP data.** Fetched by the existing Macroeconomic Data job (`macro.macro_data_engine.update_macro_indicators()`):

| Region | Source | Release-lag assumption |
|---|---|---|
| US | FRED `GDP` (quarterly level, SAAR); change on the same quarter a year earlier | quarter end + 30 days (advance estimate) |
| UK | ONS `YBHA` (GDP at market prices, current prices, seasonally adjusted £m) from the `pn2` first-estimate dataset, `quarters` key; change on the same quarter a year earlier | quarter end + 45 days |

Each YoY value is dated by its release, not by the quarter it describes, so a chart never shows a quarter before it was public. Quarters are compared by calendar quarter (`macro.macro_data_engine.nominal_gdp_yoy_by_release()`): a missing quarter gives no value for it, nor for the quarter a year later. The release dates are stored in `macro_publication_dates`, and the age of a GDP figure counts from them. The release before the window start is seeded at the window start so the GDP line has no leading gap. A release dated exactly on the window start keeps its own value and is not seeded. The seeded row is not a release, so no publication date is stored for it. Before the weekly merge, a source frame with a repeated publication date keeps its last row and the run logs a warning naming the column. The `UPDATE` patch overwrites history when a quarter is revised — acceptable because nothing in the ML stack reads these two columns. A missing `FRED_API_KEY` skips only the US series.
