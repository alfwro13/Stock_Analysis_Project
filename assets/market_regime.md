## Market Volatility

**Market Volatility** shows how large recent daily moves are in the US and UK markets as a whole, rather than in single stocks.

### 1\. The Measure

`macro/regime_engine.py` measures how sharply each market has been moving lately, as an annualised percentage. It shows the size of moves, not their direction.

There are two readings, one for the US (`SPY`) and one for the UK (`^FTSE`). Each is realized volatility: the exponentially weighted moving average (EWMA, λ = 0.94) of the squared daily log returns, annualised. Each older day counts 6% less than the next, so a day from a month ago has a bit over a quarter of today's weight. Both markets use the same formula, so equal readings mean equally large moves. The factor 0.94 is the value commonly used for daily data; Bank of England [Working Paper 525](https://www.bankofengland.co.uk/working-paper/2015/filtered-historical-simulation-value-at-risk-models-and-their-competitors) gives 0.94 to 0.99 as the usual range. The measure is not the "financial turbulence" of M. Kritzman and Y. Li (2010), Financial Analysts Journal 66(5), [doi:10.2469/faj.v66.n5.3](https://doi.org/10.2469/faj.v66.n5.3), which compares many assets at once.

The VIX is stored and displayed beside it for context. It is not part of it.

Each market needs only its own index. When Yahoo gives no usable history for one, the other is still written, and the stored values of the missing one stay as they are. The VIX is stored only when it has a close of the same day as the US reading.

During a Yahoo Outage the US reading and the Market Regime (HMM) can rest on a SPY close from Finviz that LSE Data confirms within 1%. Once Yahoo has the bars, the nightly run calculates both again for those days from Yahoo's closes. A day Yahoo has not supplied within 7 days of the outage loses its US readings.

### 2\. Classification

The cut-offs are this app's own (`REGIME_RAISED_VOL` and `REGIME_EXTREME_VOL` in `constants.py`):

- **Normal (below 20%):** small to moderate daily moves.
- **Raised (20% to under 35%):** larger daily moves than usual.
- **Extreme (35% or more):** very large daily moves. The label comes from the size of the moves alone and does not prove that prices are falling.

* * *

## What the label is used for

The volatility label is context. It is shown on the Market Sentiment page, included in the AI prompts and reported by the MCP Server, each with the date of the reading. No score or signal changes with it.

### Table: `macro_regimes`

Stores the macroeconomic cost-of-capital vectors and cross-currency baselines.

SQL

```
CREATE TABLE IF NOT EXISTS macro_regimes (
    date TEXT PRIMARY KEY,
    tyx_close REAL,
    tnx_close REAL,
    dxy_close REAL,
    uk_gilt_close REAL,
    gbpusd_close REAL,
    us_yield_velocity REAL,
    us_threat_level TEXT,
    uk_yield_velocity REAL,
    uk_threat_level TEXT
);
```

US and UK sides are scored independently — there is no single blended `systemic_threat_level`/`threat_source`. See `assets/systematic_risk.md` for the full breakdown, including why the US side is 10Y (`^TNX`)-based here but the separate intraday shock alert and per-asset yield correlation each still use 30Y (`^TYX`).

* * *

## 3\. Multi-Tier Classification & Operational States

### Market Volatility Levels (`market_regimes`)

`us_regime_label` and `uk_regime_label` hold the Normal, Raised or Extreme label described in section 2. Each market is stored under the date of its own last session, so on a holiday in one country the row of that day holds only the other market.

### Systemic Macro Threat Levels (`macro_regimes`)

Yield acceleration maps into strict danger vectors, indicating valuation multiple contraction risks. US (`us_threat_level`, `^TNX`-based) and UK (`uk_threat_level`, Gilt-based) are scored independently, each against its own thresholds:

- 🔴 **RED THREAT:** 3-day velocity ≥ 30 bps, OR current yield ≥ 4.75% (US) / 5.0% (UK). Indicates immediate severe liquidation pressure across tech, growth, and high-leverage assets.

- 🟡 **YELLOW THREAT:** 3-day velocity ≥ 15 bps, OR current yield ≥ 4.25% (US) / 4.5% (UK). Indicates interest rates are moving up with high momentum. Multiples are entering a compression phase.

- 🟢 **GREEN THREAT:** Gilt and Treasury parameters are stable or falling. Favorable macro conditions for standard stock selection and asset price expansion.

See `assets/systematic_risk.md` for the full threshold table and the exact formulas, and for the display-only **Yield vs Nominal GDP** context line and chart that sit beside these threat levels (they never change a level).
    

* * *

## 4. Downstream Macro-Trap Warning

If the Systemic Macro Threat escalates and a stock is highly indebted (\$D/E > 1.5\$), carries an elevated valuation multiple (\$P/E > 30\$), and falls whenever bond yields surge (\$\\text{yield\\_correlation} \\le -0.3\$), its Stock Detail page (`stock_detail.html`) displays a **"Yield Sensitive (Macro Trap)"** warning badge. See `assets/systematic_risk.md` for the full implementation.

* * *

## 5. Administrative Automation Sequence

The system maintains this context completely hands-free via the APScheduler background thread network (`scheduling/scheduler_engine.py`).

1.  **Nightly Collection:**
    
    The Quantamental Analysis Engine (`run_update_pipeline()`) calls `calculate_systemic_macro_threat()` and `calculate_market_regime()` to download the latest prices, calculate the readings and upsert them into SQLite (a failed fetch is stored as `NULL`, a rerun never erases a good value already stored for the same date, and a bar with no Close, such as a weekend-dated bar Yahoo appends, is dropped so the latest reading is always the last real session).
    
2.  **Jinja Visual Pre-Rendering:**
    
    The `market_sentiment` tab page controller queries the database records at initialization to pass structural values into the front-end layout cards, updating background layout accents dynamically.
    
3.  **Manual Override Rebuilding:**
    
    If a hard reset occurs, selecting **"↻ Force Update Analysis Models"** on the dashboard safely triggers `DataEngine.update_all_data()`, updates macro baselines, and forces immediate structural re-indexing across your relational tables.

* * *

## 6. VIX Percentile

The [VIX](https://www.cboe.com/tradable-products/vix/) is worked out by Cboe from S&P 500 option prices: it shows how large the swings are that the options market expects over about a month, not their direction. The **VIX Percentile** (`macro/vix_percentile.py`) compares the latest VIX close with every S&P 500 session since 1990 and, as context, with the past year. From 80% it is higher than usual, from 95% very high. A very high reading has come both before further falls and near lows. The ranking uses the whole history because, after a calm year, a past-year percentile calls ordinary days extreme. The 80% and 95% lines are this app's own.

The Quantamental Analysis Engine stores each new session in `vix_percentiles`. The next run takes the newest stored close again, because the VIX is calculated until 16:15 New York time, after the stock market's close; older days never change. It is shown on `/trap-monitor` and in the MCP tools `get_market_regime` and `get_changes`.

**VIX Percentile Alert** (notification source `market_stress_alert`): the last two sessions are both at or above 95% and the S&P 500 (SPY) closed lower than two sessions earlier. It is not a sell signal. One alert per episode: it stays quiet while the condition keeps holding, and can fire again once the condition has not held for more than 7 days (the Intraday Orchestrator clears old alert states, so this needs its scan to run). `NOTIFICATIONS.MARKET_STRESS_ALERTS.COOLDOWN_MINUTES` does not change this: the alert carries no price, so the shared dedup gate never reaches its cooldown check.
