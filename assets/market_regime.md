## Market Regime

The **Market Regime Context** acts as the macro weather vane for the entire terminal. Instead of looking at individual stocks, it isolates systemic market risk.

### 1\. The Turbulence Index

`macro/regime_engine.py` measures how sharply each market has been moving lately, as an annualised percentage. It shows the size of moves, not their direction.

There are two readings, one for the US (`SPY`) and one for the UK (`^FTSE`). Each is realized volatility: the exponentially weighted moving average (EWMA, λ = 0.94) of the squared daily log returns, annualised. Each older day counts 6% less than the next, so a day from a month ago has a bit over a quarter of today's weight. Both markets use the same formula, so equal readings mean equally large moves.

The VIX is stored and displayed beside the index for context. It is not part of it.

### 2\. Classification

The cut-offs are this app's own (`REGIME_VOLATILE_VOL` and `REGIME_CRASH_VOL` in `constants.py`):

- **Normal (below 20):** small to moderate daily moves.
- **Volatile (20 to under 35):** larger daily moves than usual.
- **Crash (35 or more):** extreme daily moves. The label comes from the size of the moves alone and does not prove that prices are falling.

* * *

## What the label is used for

The volatility label is context. It is shown on the Market Sentiment page, included in the AI prompts and reported by the MCP Server. No score or signal changes with it. The Crash Veto of the Regime-Weighted Conviction Score reads the Price HMM and the Market Stress Score instead.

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

### Volatility Regime States (`market_regimes`)

`us_regime_label` and `uk_regime_label` hold the Normal, Volatile or Crash label described in section 2.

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

1.  **Overnight Collection (Every Trading Day at 01:00):**
    
    `run_overnight_quant_scan()` triggers `calculate_market_regime()` and `calculate_systemic_macro_threat()` to download freshest underlying ticks, solve the math matrices, and run an idempotent upsert into SQLite (a failed fetch is stored as `NULL`, a rerun never erases a good value already stored for the same date, and a bar with no Close, such as a weekend-dated bar Yahoo appends, is dropped so the latest reading is always the last real session).
    
2.  **Jinja Visual Pre-Rendering:**
    
    The `market_sentiment` tab page controller queries the database records at initialization to pass structural values into the front-end layout cards, updating background layout accents dynamically.
    
3.  **Manual Override Rebuilding:**
    
    If a hard reset occurs, selecting **"↻ Force Update Analysis Models"** on the dashboard safely triggers `DataEngine.update_all_data()`, updates macro baselines, and forces immediate structural re-indexing across your relational tables.