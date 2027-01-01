# Isolation Forest Anomaly Detection — Technical Documentation

**Project:** Stock Analysis Quantitative Trading Terminal  
**Engine:** `ml/anomaly_engine.py`  
**Model Files:** `data/anomaly_models/{ticker}.joblib`  

---

## Table of Contents

1. [Overview](#1-overview)
2. [Why Isolation Forest](#2-why-isolation-forest)
3. [Feature Vector](#3-feature-vector)
4. [Model Architecture](#4-model-architecture)
5. [Score: a Percentile](#5-score-a-percentile)
6. [Training Pipeline](#6-training-pipeline)
7. [Storing Closed Days](#7-storing-closed-days)
8. [Intraday Scoring](#8-intraday-scoring)
9. [Alert Integration](#9-alert-integration)
10. [Visualisation](#10-visualisation)
11. [Settings & Configuration](#11-settings--configuration)
12. [Scheduler](#12-scheduler)
13. [Database Schema](#13-database-schema)
14. [Known Limitations](#14-known-limitations)

---

## 1. Overview

The anomaly detection engine is an **unsupervised early-warning layer** that sits alongside the crash detection engine (`alerts/crash_engine.py`) and the ML ensemble (`ml/ml_training_engine.py` / `ml/ml_inference_engine.py`). Its role is distinct from both:

| Engine | Question it answers |
|--------|---------------------|
| `alerts/crash_engine.py` | *Has a threshold already been breached?* (reactive, rule-based) |
| `ml/ml_training_engine.py` / `ml/ml_inference_engine.py` | *Will this stock beat its exchange's median return over the next 10 days?* (predictive, supervised) |
| `ml/anomaly_engine.py` | *How unusual is this day compared with the ticker's own past days?* (early warning, unsupervised) |

Crash Alerts (the Crash side of Crash & Moonshot Alerts) correct for an ex-dividend drop that Yahoo has not yet folded into the stored daily history, using `helpers.price_history_helpers.dividend_adjusted()` (rules in `assets/bull_bear_trap_monitor.md`, section 2), so a dividend drop is not read as a gap down, a multi-day bleed or a fall below the SMA/EMA. A genuine fall still alerts.

Before a price gap over 10% becomes an alert of any kind, the engine checks for a dividend or split today: Yahoo first, LSE Data (US and UK tickers) when Yahoo's call fails. A split, or a dividend worth at least half of the fall, explains the gap and no alert is sent; a smaller dividend does not, so a crash on an ordinary ex-dividend day still alerts. LSE Data's dividend is converted between pence and pounds; one in another currency explains no fall. An answer is kept for the day; when no source answers, the next scan asks again.

**Backup prices.** While Yahoo Finance gives a market no current price for `PRICE_ALERT_BLIND_SCANS` (3) scans, Crash and Moonshot Alerts run on stored prices of another source at most 30 minutes old, for held tickers whose daily bars reach the last session. The message names the source and carries no Yahoo context. A move of over 10% that a split, or a dividend worth at least half of the fall, explains is not evaluated; when no source can rule one out, or the daily bars are old, the alert carries a split warning. Anomaly Alerts never run on a backup price. See `settings_guide.md`, Price Alerts Off.

The Anomaly Score of a day is the share (0 to 1) of the ticker's own earlier days that were less unusual. Unusual does not mean bad, and the score gives no direction.

The key design principle is multi-dimensional detection. Traditional risk engines fire on a single threshold — for example, "volume > 1.5× rolling mean". The anomaly engine detects compound states that are individually unremarkable but statistically unusual in combination: a volume spike alongside an RSI divergence alongside an SMA break, for instance.

---

## 2. Why Isolation Forest

The Isolation Forest (F. T. Liu, K. M. Ting and Z.-H. Zhou, 2008, IEEE International Conference on Data Mining, [doi:10.1109/ICDM.2008.17](https://doi.org/10.1109/ICDM.2008.17)) was chosen over alternatives for the following reasons:

**vs. rolling standard deviation (current crash_engine approach):**  
Rolling std is univariate. It cannot detect multi-dimensional anomalies. Isolation Forest operates natively in N-dimensional space.

**vs. One-Class SVM:**  
One-Class SVM is computationally expensive at training time and requires careful kernel and parameter tuning. Isolation Forest trains in `O(n log n)` time and is robust to hyperparameter choice.

**vs. DBSCAN / clustering:**  
Clustering methods require a density assumption and do not produce a continuous anomaly score. Isolation Forest produces a real-valued score for each observation, so days can be ranked against each other.

**vs. Autoencoder (neural network):**  
Autoencoders require substantially more data (thousands of rows) for stable training. With at most about two years of daily bars per ticker (roughly 500 rows), a tree-based method is more robust.

**Key properties exploited:**  
- No assumption about the distribution of returns (financial returns are leptokurtic/fat-tailed — a normal assumption is inappropriate)
- Scale-invariant (tree-based, no StandardScaler required)
- Per-ticker models: each model learns what *normal* looks like for that specific stock, not the market in general
- Only the ranking of the forest's values is used, so no expected share of anomalies has to be assumed

---

## 3. Feature Vector

Each day is a vector of five measures. `ml.anomaly_engine.build_features()` computes them from a `Close` and `Volume` history, for training, live scoring and the stock page radar alike.

| # | Feature | Formula |
|---|---------|---------|
| 1 | `volume_ratio` | `Volume / rolling_20_mean(Volume)` |
| 2 | `rsi_14` | Wilder RSI, 14-period (`ta.momentum.RSIIndicator`) |
| 3 | `daily_return_pct` | `(Close_t - Close_{t-1}) / Close_{t-1} × 100` |
| 4 | `sma50_dist_pct` | `(Close - SMA50) / SMA50 × 100` |
| 5 | `hist_vol_20` | `std(log_returns, 20) × √252` |

Beta is not an input. A day with any measure missing gets no score: there are no stand-in values.

**Feature design rationale:**

- During market hours `volume_ratio` uses the projected full-day volume, as the Isolation Forest is trained on full-day ratios. Projection: the 5m volume so far, divided by the typical share of the day's volume traded by the end of the last 5m bar (`constants.INTRADAY_VOLUME_CURVES`: NYSE front-loaded, LSE stocks back-loaded, LSE ETFs separate; the ticker's own exchange session from `time_engine.market_window_utc`, early closes included), divided by the ticker's coverage (`intraday_volume_coverage`: median per-session ratio of 5m volume to the daily bar's `Volume`, latest 20 completed sessions, at least 10; no coverage when the ratios vary by more than `INTRADAY_VOLUME_COVERAGE_MAX_CV`, as for thin LSE ETFs). No projection exists until `INTRADAY_VOLUME_MIN_SHARE` (5%) of a typical day has traded (about 5 minutes on NYSE, about 30 on LSE), for an exchange without a curve, or for a ticker without coverage; anomaly scoring and Anomaly alerts are skipped for that ticker until it does. The same projection feeds the Crash alert's volume sentence (it quotes the volume so far in daily-bar units, the 5m volume divided by coverage, like the projection and the 20-day average; "Selling pressure is severe" / "relatively low/average volume") and Moonshot's low-volume breakout caution, which are omitted while no projection exists.
- `volume_ratio` captures institutional flow — heavy volume during price flat or declining is a distribution signal.
- `rsi_14` captures momentum divergence from price. RSI at 80 during a price spike is different from RSI at 80 during a price decline.
- `daily_return_pct` is the raw price shock magnitude.
- `sma50_dist_pct` captures distance from the institutional reference level. A -5% distance (well below SMA50) combined with high volume is structurally different from the same volume at SMA50.
- `hist_vol_20` provides the volatility regime context. A 5% daily return in a low-vol regime is more anomalous than the same move in a high-vol regime.
- The measures describe one ticker against itself; `beta` plays no part. Crash and Moonshot thresholds are multiplied by `utils.clamp_beta()` of the stock's beta, which drops the sign, because an inverse fund (beta -3.8) swings as widely as its positive twin. `beta` in `stock_signals` is Yahoo's, or Finviz's for a US ticker Yahoo gives none for (`data_sources.fundamentals.resolve_fundamentals()`).

---

## 4. Model Architecture

```
IsolationForest(
    n_estimators    = 100,
    random_state    = 42,
    n_jobs          = compute_threads(),
)
```

- **`n_estimators = 100`**: 100 isolation trees. Sufficient for stable rankings on datasets of a few hundred rows. Higher values show diminishing returns beyond 100 trees.
- **`random_state = 42`**: Ensures reproducible training output. Models trained on the same data give the same values.
- **`n_jobs = compute_threads()`**: Parallelises tree construction across the host's CPU cores minus **Cores Left Free** (`CPU_RESERVED_CORES`, default 1), at least one.

Each ticker has its own independent model. There is no cross-ticker or cross-sector model. This is intentional: a 3% daily move is anomalous for a utility stock but unremarkable for a speculative small-cap. Per-ticker models capture the correct baseline.

**Persistence format:**  
Each model is saved as a dict via `ml.model_compatibility_engine.dump_sklearn_artifact()`:
```python
{
    'model':      IsolationForest,  # fitted model object
    'days':       list[str],        # training days, YYYY-MM-DD, oldest first
    'normality':  numpy array,      # model.score_samples() of each training day (lower = more unusual)
    'trained_at': str,              # UTC time of the training run
}
```

---

## 5. Score: a Percentile

`IsolationForest.score_samples()` gives each day a value where lower means more unusual. Its scale has no fixed meaning, so only the ranking is used:

- **A closed day:** the share of the ticker's *earlier* training days that were less unusual (`helpers.percentile_helpers.expanding_percentiles()`). A day needs `constants.ANOMALY_MIN_PAST_DAYS` (60) earlier days; before that it has no score.
- **Today's running bar:** the share of all training days that were less unusual than the running bar (`AnomalyEngine.score_live()`).

A score of 0.90 means the day was more unusual than 90% of the days it is compared with. It is not a probability, and unusual does not mean bad: a day can be unusual because the price rose.

**Why a percentile:** the forest's own scale differs from ticker to ticker, while a percentile means the same for all of them. Each day is ranked only against days before it. The score of a closed day is stored once and not ranked again, unless its price history is corrected (section 7). The minimum numbers of days are this app's own choices.

---

## 6. Training Pipeline

**Entry point:** `AnomalyEngine.train_all(tickers, parquet_dir)`  
**Triggered by:** `run_anomaly_training_job()` in `scheduling/scheduler_jobs.py` (Mon–Fri at `NOTIFICATIONS.ANOMALY_ALERTS.TIME`, registered in `scheduling.scheduler_engine.reload_scheduler()`) or the "Train Models Now" button in Settings → Machine Learning & AI Engine. It is also queued within seconds of startup when `ml/model_compatibility_engine.py` detects that the saved Isolation Forest family was trained by a different scikit-learn version.

**Filled bars:** Isolation Forest Anomaly Detection trains on the bars before a ticker's first open fill (a daily bar the Data Source Collector filled from Finviz (US) or LSE Data (UK) because Yahoo had none), so a filled bar never enters training.

**Stale-model cleanup:** `train_all` deletes the saved model and its `.sklearn-version` sidecar for any ticker outside the training list, and `train_all`/`train_one` delete it for a ticker that cannot be trained (missing Parquet, missing columns, too few clean rows, every day looking the same to the model). This stops an outdated artifact from being rejected on every scoring pass after a scikit-learn upgrade. The `.trained-at.json` sidecar stays with only `stored_through`, so a later training of the ticker still replaces the value written during market hours on the day its model was deleted; a sidecar without that mark is deleted. An empty ticker list prunes nothing.

```
For each ticker:
  1. Load data/historical/{ticker}.parquet
  2. Validate: must have Close and Volume columns
  3. Compute the five measures (rolling windows need leading rows, which are dropped)
  4. Validate: more than 60 clean rows
  5. Fit IsolationForest, then score_samples() on every training day
  6. Save {model, days, normality, trained_at} → data/anomaly_models/{ticker}.joblib
  7. Save the installed scikit-learn version → data/anomaly_models/{ticker}.joblib.sklearn-version
  8. Save {trained_at, stored_through} as JSON → data/anomaly_models/{ticker}.joblib.trained-at.json
     (storing closed days, section 7, adds newest_days)
```

**Minimum data requirement:** more than 60 clean rows (`ANOMALY_MIN_PAST_DAYS`). The SMA50 needs 49 earlier bars, so a ticker needs at least 110 daily bars. An Anomaly alert needs a model with at least 100 training days (`ANOMALY_ALERT_MIN_PAST_DAYS`): with fewer, the top 2% is one or two days.

The stored daily history covers up to about two years, so a model trains on at most roughly 450 clean rows.

**Tickers skipped at training:**  
- No Parquet file in `data/historical/`
- Missing `Close` or `Volume` column
- 60 clean rows or fewer

---

## 7. Storing Closed Days

**Entry point:** `AnomalyEngine.backfill_all(tickers)`  
**Triggered by:** Automatically after `train_all` in `run_anomaly_training_job()`

It writes the percentile of closed days into `quant_signals.anomaly_score`, only into rows that exist.

```
For each ticker with a trained model:
  1. Rank every training day against the days before it
  2. UPDATE quant_signals SET anomaly_score = ? WHERE ticker = ? AND date = ?
     AND (anomaly_score IS NULL OR the day is later than stored_through)
  3. Commit after each ticker, then set stored_through to the newest training day and newest_days
     to the percentiles of the newest 5 training days ({day: percentile})
```

A stored value of a closed day stays: ranking it again on each night's new forest would rewrite the past. The sidecar's `stored_through` marks the last day whose closing value is stored, so the run fills empty days and replaces the value written during market hours for the days after that mark. The mark moves only after the values are committed, so an interrupted run is made good by the next one. When the stored history is rebuilt from corrected bars (`ml.ml_backfill_engine.rebuild_quant_history()`), the scores from the corrected date on are cleared and the ticker's `newest_days` is removed (`forget_newest_days()`), because it ranks the bars as they were; the next nightly run ranks those days again. The price scale repair after a split or quote-unit change (`ml.price_scale_repair.rebuild_rescaled_rows()`) does the same for the rows it recomputes in full; a row it only converts to the new scale keeps its score.

**Rows created after the training:** the nightly training runs before the Quant Scan creates the day's rows. After every completed Quant Scan, `quant.quant_engine.run_daily_quant_scan()` calls `AnomalyEngine.fill_newest_days(tickers)`, which stores the `newest_days` percentiles in those rows. It reads only the `.trained-at.json` sidecars, never a model, and fills only empty scores.

---

## 8. Intraday Scoring

**Called from:** `IntradayOrchestrator._run()` per-ticker loop (every 5–10 minutes during market hours)  
**Controlled by:** `NOTIFICATIONS.ANOMALY_ALERTS.ENABLED` in `config.json`

```
For each portfolio ticker (if anomaly_enabled and a volume projection exists):
  1. AnomalyEngine.score_live(ticker, daily history, live price, projected volume, bar date)
     → builds the five measures with today's running bar as the last day, using the training formulas
     → returns {percentile, days, daily_return_pct}, or None without a model or with any measure missing
  2. UPDATE quant_signals SET anomaly_score = percentile WHERE ticker = ? AND date = the bar's date
  3. If percentile >= MIN_PERCENTILE and days >= 100:
     a. If a crash alert also fired this scan:
        → Append "🤖 Anomaly Score: ..." to the crash alert reason
     b. Otherwise:
        → Fire a standalone ⚠️ ANOMALY ALERT (subject to the dedup gate)
```

**Deduplication:** Every scored ticker with at least 100 past days goes through `_evaluate_anomaly_gate()`, also below `MIN_PERCENTILE`, because a fall of the score is what re-arms a fired alert (see "Alert Deduplication Settings" in section 9). The `alert_state` table stores the state under the `"Anomaly"` engine key.

**Quote-settlement gating:** before deriving `current_price`/`session_open` for a ticker, `_run()` resolves that ticker's own exchange (`time_engine.ticker_exchange(ticker, currency)`) and skips the ticker entirely for this cycle — no `upsert_live_price`, no Crash/Moonshot/Anomaly/HoldingLimit evaluation — unless `markets.market_session_helpers.is_quote_settled(exchange, include_premarket=(exchange == "NYSE"))` is true. The scan's single global START_TIME/END_TIME window is not enough on its own: a held LSE ticker scanned within Yahoo's ~15-minute post-open feed lag (`quote_delay_minutes` in `exchange_hours.json`) could feed a stale/delayed 5-minute bar into the Isolation Forest feature vector (and into Crash/Moonshot's `intraday_drop_pct`/`price_spike_pct`) as if it were live, producing a false anomaly/crash/moonshot alert that self-corrects a few 5-minute cycles later once Yahoo's feed catches up — the same race `accounts.accounts_engine.tickers_needing_refresh()` and `intraday_bottom_engine.run_scan()` guard against. The target-only-ticker loop (Position Targets on a ticker not actually held) has the identical gate. NYSE-only portfolios are unaffected, since NYSE's `quote_delay_minutes` is 0 and `is_quote_settled("NYSE")` is equivalent to `is_exchange_open("NYSE")`.

---

## 9. Alert Integration

### Standalone Pre-Alert (at or above the level, no crash fired)

```
⚠️ ANOMALY ALERT: {ticker} ⚠️

Price: {formatted_price}
Anomaly Score: An unusual day for this ticker: more unusual than 99% of its 450 past days (price -4.2% today). Unusual does not mean bad.

📊 Context:
• ML Confidence (not proven): {ml_confidence}
• Downside Log-Return VaR: {var_95}
• NLP Sentiment: {sentiment}

🔗 [View Breakdown]({url})
```

A day more unusual than every past day reads "more unusual than all of its N past days".

### Crash Alert Corroboration (at or above the level AND crash fired)

The crash alert reason string is extended with:
```
🤖 Anomaly Score: An unusual day for this ticker: ...
```
This appears in the existing `**Trigger:**` block of the crash alert message.

### Alert Deduplication Settings

Configured under `NOTIFICATIONS.ANOMALY_ALERTS` in `config.json`:

| Key | Default | Description |
|-----|---------|-------------|
| `ENABLED` | `true` | Master switch for anomaly scoring and alerts |
| `TIME` | `23:50` | Start time of the training job (local time, Mon–Fri) |
| `MIN_PERCENTILE` | `0.98` | An alert needs an Anomaly Score at or above this (0.5 up to, not including, 1) and at least 100 past days |
| `COOLDOWN_MINUTES` | `120` | Minimum time between two alerts of the same ticker |

A ticker alerts once per unusual spell (`IntradayOrchestrator._evaluate_anomaly_gate()`); a crash alert that carries the Anomaly Score sentence counts as that alert. It can alert again only after its Anomaly Score has fallen 0.03 (`ANOMALY_ALERT_REARM_GAP`) below `MIN_PERCENTILE`, 0.95 by default, reached the alert level again, and the cooldown has passed. Every scan checks this, also while the score is below the alert level. The price plays no part: a further fall of a share that is still at the alert level sends nothing.

---

## 10. Visualisation

**Location:** Stock detail page, below the Macro Trend chart  
**Functions:** `create_anomaly_score_chart(df, ticker, min_percentile)` and `create_anomaly_feature_radar(features, ticker)` in `visuals/ticker_charts.py`

The chart is a two-panel Plotly dark-theme interactive:

**Top panel — Anomaly Score:**
- Single continuous grey line connecting up to 90 stored days
- Per-point markers: **cyan** (below the alert level), **red** (at or above it)
- Subtle red shaded band from the alert level up
- Gold dotted horizontal line at the alert level, with annotation
- Y-axis: the percentage of earlier days that were less unusual (0 to 100)

**Bottom panel — Close Price:**
- White line of the daily closing price
- Shared x-axis with the top panel for temporal alignment

**Feature radar:** the five measures of the latest day in the stored daily history, each drawn on a typical market range. A measure without a value is left out, and no radar is drawn with fewer than three.

**Data source:**
```sql
SELECT date, anomaly_score, close_price
FROM quant_signals
WHERE ticker = ? AND anomaly_score IS NOT NULL
ORDER BY date DESC LIMIT 90
```
Results are sorted ascending after fetch for correct chronological display.

---

## 11. Settings & Configuration

**Settings page location:** Settings → 🧠 Machine Learning & AI Engine → 🔬 Isolation Forest Anomaly Detection

Controls:
- Enable/disable toggle (`ANOMALY_ALERTS.ENABLED`)
- Training time (`ANOMALY_ALERTS.TIME`), which Resolve Conflicts may propose to move
- **Alert From (percentile)** input (50 to 99.9, default 98; stored as `MIN_PERCENTILE`, a fraction)
- **▶️ Train Models Now** button — triggers `POST /api/ml/trigger-anomaly-training`, which runs `train_all` + `backfill_all` as a FastAPI background task

**Diagnostics panel:** Settings → System Diagnostics → ML Artifacts & System Ledgers  
Shows: `Isolation Forest Models — N Models` (count of `.joblib` files in `data/anomaly_models/`). Displayed in amber if zero.

**Scheduler diagnostics table:** Shows the `Isolation Forest Anomaly Detection` row with its configured time, `MON-FRI`, and last-run timestamp.

---

## 12. Scheduler

| Job | Function | Schedule | Config key |
|-----|----------|----------|-----------|
| Isolation Forest Anomaly Detection | `run_anomaly_training_job()` | Mon–Fri at `TIME` (default 23:50, `USER_TIMEZONE`) | `NOTIFICATIONS.ANOMALY_ALERTS.ENABLED`, `.TIME` |

**Timing rationale:**  
The job reads the daily history files the Quantamental Analysis Engine writes, so `TIME` belongs after that job has finished; an earlier start trains the models on the previous session's bars. The Workflow Monitor flags that order, and Resolve Conflicts proposes a later time. Keep it before midnight: the job runs Monday to Friday, so a start after midnight would miss Friday evening's bars until Monday.

---

## 13. Database Schema

**Column added to `quant_signals`:**

```sql
anomaly_score REAL  -- share [0, 1] of the ticker's earlier days that were less unusual; NULL without a model or with fewer than 60 earlier days
```

Primary key is `(ticker, date)`. The column is added by `migrate_db()` in `db/schema.py` on app startup if absent.

**Model files (not database):**

```
data/anomaly_models/
  AAPL.joblib
  NVDA.joblib
  MU.joblib
  ...
```

Each `.joblib` contains `{'model': IsolationForest, 'days': list, 'normality': array, 'trained_at': str}`. `{ticker}.joblib.trained-at.json` holds `trained_at`, `stored_through` and `newest_days` (section 7) as plain JSON; `GET /api/system/metrics` reads it through `ml.anomaly_engine.read_trained_at()` to count stale models (older than 7 days) without unpickling any model. A model with no readable sidecar, such as one trained before the sidecar existed, counts as stale until the next training run.

**Alert state (shared with Crash and Moonshot):**

```sql
SELECT * FROM alert_state WHERE engine = 'Anomaly';
```

No schema changes required — the existing `alert_state` table handles the `"Anomaly"` engine key natively.

---

## 14. Known Limitations

**1. No directional prediction**

The score says how unusual a day is, not whether the price will go up or down next. A very good day can score as high as a very bad one.

**2. Per-ticker training requires sufficient history**

A ticker gets a score after more than 60 clean rows (about 110 daily bars) and can raise an alert from 100 training days.

**3. A rank, not a size**

A score of 0.99 says the day is rare for this ticker, not how large the move was. A calm ticker reaches it with a smaller move than a volatile one.

**4. No cross-asset correlation signal**

The five measures are all single-ticker. Correlated anomalies across a sector (e.g. all semiconductor stocks becoming anomalous simultaneously) are not aggregated into a systemic signal. The `macro/regime_engine.py` and `macro/macro_data_engine.py` handle sector/macro-level signals separately.
