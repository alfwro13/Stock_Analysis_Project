# ML Ensemble Model — Technical Documentation

**Project:** Stock Analysis Quantitative Trading Terminal  
**Model File:** `models/ml_ensemble.joblib`  
**Engines:** `ml/ml_features.py`, `ml/ml_backfill_engine.py`, `ml/ml_training_engine.py`, `ml/ml_calibration.py`, `ml/ml_inference_engine.py`  
**Label:** beats the median of the ticker's own exchange on that date over 10 trading days, scored through an exchange-rank Beta calibration (`constants.ML_LABEL`)  

---

## Table of Contents

1. [Model Overview](#1-model-overview)
2. [Prediction Target](#2-prediction-target)
3. [Training Data](#3-training-data)
4. [Feature Registry](#4-feature-registry)
5. [Architecture](#5-architecture)
6. [Training Data Safeguards](#6-training-data-safeguards)
7. [Feature Selection Evidence](#7-feature-selection-evidence)
8. [Known Limitations & Assumptions](#8-known-limitations--assumptions)
9. [Evaluation Methodology](#9-evaluation-methodology)
10. [Operational Notes](#10-operational-notes)

---

## 1. Model Overview

The ML ensemble is a binary classification model that predicts whether a given stock's return over the next 10 trading days (entry at the following day's close, T+1, exit at the close of T+10) beats the **median return of the tickers on the same exchange, measured over the same dates**. The exchange comes from the ticker suffix: `.L` is LSE, no suffix is NYSE/US.

The confidence score (0–100) is the calibrated probability of that outcome. The label is relative, so half of all training examples are positive by construction and the base rate is `ML_CONFIDENCE_BASE_RATE` = 50 and each exchange's mean score is about 50 every day. A fixed return threshold labels volatility rather than outperformance (volatile stocks clear it more often whatever their expected return), which is why the label is measured against a median. The median is per exchange because a pooled median would make the label, and so the score, partly a bet on one market beating the other. The score is a relative ranking signal, not an expected return; it is a smooth function of the ticker's rank among its exchange's tickers on that date (§5.3).

The model is an ensemble of a Random Forest and an XGBoost classifier, trained using Anchored Walk-Forward Validation with 5 temporal folds. A training row is used only if its label's exit date is before the first test date, to prevent target leakage (§5.5).

---

## 2. Prediction Target

```
ret_10d = (close[T+10] - close[T+1]) / close[T+1]
target  = 1  if  ret_10d  >  median of ret_10d over the ticker's exchange on date T
target  = 0  otherwise
```

**Entry proxy:** `close[T+1]` — the following day's close, used as a realistic execution price approximation. True execution would be at the open of T+1. Using close[T+1] slightly overstates returns by the T+1 intraday move, which is bounded by typical bid-ask spread (0.01–0.1% for liquid names). This is a well-established and widely-used simplification in practitioner ML research.

**Exit:** `close[T+10]` — 10 trading days after signal generation.

**Price bands:** the Q10/Q90 models predict `close[T+10] / close[T] - 1`. Scoring multiplies the predicted return by the signal date's close, so the bands are trained from that same close, not from the classifier's T+1 entry.

**Label tag:** the model artifact records its training label and calibration (`constants.ML_LABEL`). `ml.model_compatibility_engine.load_sklearn_artifact()` rejects a model trained on another label like a version mismatch and queues Global Model Training (Walk-Forward) to retrain, so a score never mixes two label definitions. The Q10/Q90 quantile models carry a feature and target basis tag (`constants.ML_FEATURES`) and are rejected and retrained the same way when it differs.

**Small exchanges:** an exchange with fewer than `constants.ML_EXCHANGE_MIN_TICKERS` (100) tickers on a date has no median or rank of its own; its tickers are labelled, z-scored and ranked against that date's whole cross-section.

**Horizon selection rationale:** technical momentum factors need time to play out before mean-reversion noise dominates at very short horizons (Jegadeesh & Titman, 1993, found optimal momentum horizons of 3–12 months; at 5-day horizons market microstructure noise dominates), so the horizon is 10 trading days (`PREDICTION_HORIZON_DAYS`).

**Class distribution at 10-day horizon:**
```
Positive (1): about 50% of rows (by construction)
Negative (0): about 50% of rows
Rows without a full 10-day forward return are dropped
```

---

## 3. Training Data

### Source
Yahoo Finance via `yfinance` library, `auto_adjust=True` (split and dividend adjusted prices).

### Universe
Up to 350 tickers per training run, composed of:
- User portfolio, watchlist, and account tickers, plus every Markets page index/commodity/FX/rate ticker from `market_ticker_registry` (all via `DataEngine.get_all_tickers()`; non-equity tickers have NULL fundamentals and receive cross-sectional median imputation, see below)
- Random sample of up to 300 tickers from the `market_universe` table

### History
2 years of daily OHLCV data per ticker (`period="2y"`).

### Minimum data requirement
252 trading days (1 full year) per ticker. Tickers with fewer rows are skipped during backfill and named together in one INFO line at the end of the run (the Daily Quant Screener does the same for tickers under `QUANT_SCAN_MIN_BARS` = 100 bars). This ensures a valid SMA-200 and a full set of momentum lookbacks.

### Stored rows
After applying the 252-day momentum warmup constraint and `dropna()`:
- Approximately 82,633 rows across 350 tickers
- Average ~236 rows per ticker

### Filled daily bars
When Yahoo has no daily bar for a settled US or London session, the Data Source Collector can fill it from a Finviz quote page (US) or LSE Data's daily candles (UK) (`daily_bar_fills`). Global Model Training (Walk-Forward) leaves out a ticker's rows from the first filled day on, and the 10-day labels that reach into it, until Yahoo's own bar has replaced the fill and the nightly data update has recomputed the ticker's `quant_signals` indicator rows from that day on.

### Key consistency requirement
All data must use `auto_adjust=True` consistently across backfill, training, and inference. Using `auto_adjust=False` during backfill and `auto_adjust=True` during inference causes systematic feature distribution shift after any stock split.

---

## 4. Feature Registry

The model uses **24 features** across five categories. All continuous features receive cross-sectional z-scoring before being passed to the model (see Section 5.2).

### 4.1 Technical Features (10)

| Feature | Formula | Rationale |
|---|---|---|
| `rsi_14` | 14-period RSI | Momentum oscillator. Identifies overbought/oversold relative to recent history |
| `macd_pct` | MACD / close_price | MACD normalised to price level to prevent scale bias across different-priced stocks |
| `macd_signal_pct` | MACD signal / close_price | Normalised signal line |
| `macd_hist_pct` | MACD histogram / close_price | Normalised momentum divergence |
| `volume_surge` | Binary: volume > 1.5× 20-day avg | Institutional participation signal |
| `bullish_cross` | Binary: MACD crossed above signal | Confirmed momentum shift |
| `dist_sma_50` | (close - SMA50) / SMA50 | Trend proximity to 50-day moving average |
| `dist_sma_200` | (close - SMA200) / SMA200 | Structural trend position |
| `sector_code` | Integer mapping of GICS sector | Captures sector regime effects; read from `stock_signals.sector` |
| `dollar_vol_log` | log(close × volume + 1) | Liquidity proxy; log-transformed to compress the extreme right tail |

### 4.2 Momentum Factors (4)

Based on Jegadeesh & Titman (1993) *"Returns to Buying Winners and Selling Losers: Implications for Stock Market Efficiency"*, Journal of Finance 48(1), pp. 65–91.

| Feature | Formula | Rationale |
|---|---|---|
| `mom_1m` | `pct_change(21)` | Short-term trend signal |
| `mom_3m` | `pct_change(63)` | Intermediate momentum |
| `mom_6m` | `pct_change(126)` | Medium-term momentum |
| `mom_12m_skip1m` | `close[T-21] / close[T-252] - 1` | 12-1 momentum: the return from 12 months ago to 1 month ago. The most recent month is left out to remove the short-term mean-reversal effect documented by Jegadeesh & Titman. Raw 12-month momentum is contaminated by the last month's return which tends to reverse at short horizons |

**Computation strategy:** All momentum features are computed during `run_historical_backfill()` from the full 504-day yfinance download *before* the `dropna()` call. This ensures the 252-day lookback has sufficient history. Values are stored in the `quant_signals` table and read directly at training and inference — no historical lookback is required at inference time. The weekly backfill, the Daily Quant Screener (latest row only) and Repair Data (from a repaired bar forward) all derive these `quant_signals` indicator columns from the single shared builder `quant.indicators.compute_quant_indicator_frame()`, so the formulas cannot drift between writers.

### 4.3 Volatility Regime Features (2)

| Feature | Formula | Rationale |
|---|---|---|
| `atr_pct` | ATR(14) / close_price | 14-day Average True Range normalised to price level. Captures the noise envelope of the stock. High ATR + strong momentum = volatile spike (less reliable). Moderate ATR + strong momentum = clean breakout (more reliable) |
| `hist_vol_20` | `rolling(20).std(log_returns) × √252` | 20-day annualised realised volatility from log returns. Complements ATR with a medium-horizon volatility view. Log returns are used (vs simple returns) as they are additive and better approximate the normal distribution in the tails |

**Computation strategy:** Both features require High and Low prices (for ATR) and Close prices (for HV) which are available in the yfinance OHLCV download but not stored in `quant_signals`. Both are computed during backfill and stored as columns, identically to momentum features.

### 4.4 Relative Strength vs SPY (2)

| Feature | Formula | Rationale |
|---|---|---|
| `rel_strength_5d` | `pct_change(5) - SPY.pct_change(5)` | 5-day return minus market return. Strips out beta, isolates idiosyncratic price leadership over 1 week |
| `rel_strength_20d` | `pct_change(20) - SPY.pct_change(20)` | 20-day return minus market return. A stock with strong positive rel_strength_20d combined with positive cross-sectional momentum is a genuine market leader, not a stock being carried by the tide |

**Benchmark:** SPY (S&P 500 ETF) is used as a universal benchmark for both US and UK stocks. Global equity markets are approximately 85% correlated at daily frequency, making SPY a reasonable universal proxy. A per-asset benchmark (SPY for US names, ISF.L for UK names) would be marginally more accurate. This is a documented approximation for UK-listed names in the universe.

**Computation strategy:** SPY is downloaded once at the start of `run_historical_backfill()` via `_download_spy_benchmark()`. For each ticker, SPY returns are aligned to the ticker's date index via `reindex()`. Date mismatches (UK bank holidays vs US market holidays, or ticker-specific trading halts) produce NaN which are removed by the unified `dropna()`. The function returns `None` gracefully if SPY is unavailable, in which case relative strength columns are stored as NULL and filtered out of training via the SQL `WHERE` clause.

### 4.5 Fundamental Factors (6)

Based on Fama & French (1992) *"The Cross-Section of Expected Stock Returns"*, Journal of Finance 47(2), pp. 427–465, and Novy-Marx (2013) *"The Other Side of Value: The Gross Profitability Premium"*.

| Feature | Source column | Winsorization bounds | Rationale |
|---|---|---|---|
| `trailing_pe` | `stock_signals.trailing_pe` | Negative → NaN; cap 100 | Valuation factor. Fama-French HML value proxy. Negative PE (loss-making company) is set to NaN rather than treated as "very cheap" — it is a qualitatively different state |
| `price_to_book` | `stock_signals.price_to_book` | Floor 0; cap 20 | Value factor. Low P/B = deep value. Cap at 20 covers Amazon/tech at peak multiples |
| `profit_margin` | `stock_signals.profit_margin` | Clip [-1, 1] | Quality factor. Already a ratio. Negative margin = cash-burning company |
| `roe` | `stock_signals.roe` | Clip [-1, 1.5] | Quality factor. Return on Equity. Novy-Marx quality premium. Capped at 1.5 (150%) to prevent financial leverage artefacts (e.g. Seagate's 1788% ROE from extreme buybacks) from dominating the cross-sectional z-score |
| `revenue_growth` | `stock_signals.revenue_growth` | Clip [-1, 3] | Growth factor. YoY revenue change. Capped at 300% to remove post-merger/acquisition spikes |
| `debt_to_equity` | `stock_signals.debt_to_equity` | Floor 0; cap 500 | Leverage/risk factor. Yahoo Finance returns as percentage (100 = 1.0× D/E). Capped at 500 (5.0× D/E) to handle financial stocks and REITs whose leverage is structural, not distress-driven |

**Computation strategy:** Fundamental features are **not** stored in `quant_signals`. They are joined from `stock_signals` at training and inference time via:
```sql
LEFT JOIN stock_signals ss ON qs.ticker = ss.ticker
```

`stock_signals` has `ticker TEXT PRIMARY KEY` — one row per ticker representing the most recent analysis snapshot.

**NULL handling — Cross-sectional median imputation:** ETFs, futures, and stocks without reported fundamentals return NULL from yfinance and therefore have NULL in `stock_signals`. Rather than dropping these tickers, NULLs are filled with the cross-sectional median for that date before z-scoring (see `_winsorize_and_impute_fundamentals()`). These stocks receive a neutral z-score of approximately 0.0 — neither rewarded nor penalised for absent fundamentals.

**Known limitation — Point-in-time bias:** `stock_signals` stores only the most recent fundamental snapshot. When joined to historical `quant_signals` rows during training, today's fundamentals are applied to rows from up to 18 months ago. This is mild lookahead bias. Fundamentals that change slowly (profit margins, ROE) are minimally affected. Valuation metrics (PE, P/B) can change significantly over 18 months. A production system would store time-stamped fundamental snapshots and join on the closest prior date. This is documented and accepted for a hobbyist project.

---

## 5. Architecture

### 5.0 Module layout

| Module | Scheduled job | Contents |
|---|---|---|
| `ml/ml_features.py` | — (shared) | Model/feature-stats/quantile file paths, `FEATURE_COLS`, `SECTOR_MAP`, fundamental bounds, `cross_sectional_zscore`, fundamental winsorize/impute, `build_model_features`, and the `TRAINING_HISTORY_QUERY` / `INFERENCE_WINDOW_QUERY` SQL |
| `ml/ml_backfill_engine.py` | Historical Data Backfill & Sync | SPY benchmark, target-ticker selection, `run_historical_backfill`, `rebuild_quant_history` |
| `ml/ml_calibration.py` | — (shared) | Exchange-rank Beta calibration: `rank_quantile`, `fit_beta`, `apply_beta`, `fit_exchange_calibrators`, `calibrate` and the `ExchangeRankBetaEnsemble` that the training engine persists |
| `ml/ml_training_engine.py` | Global Model Training (Walk-Forward) | `train_global_ml_model` (classifier), `train_quantile_models` (Q10/Q90); each returns `False` when training did not finish |
| `job_process.py` | Global Model Training (Walk-Forward), Tail Risk (VaR) Scan, Quantamental Analysis Engine (universe tail), Data Source Collector | `run_child_job(job, **kwargs)` (the web process's supervisor: starts the child, relays its log, memory watchdog, optional hang monitor, one heavy child at a time; returns the entry's result), `run_ml_training_children()` (the classifier child, then the quantile child), `CHILD_JOBS` (the registry of child entry points), `ChildJobFailed` |
| `ml/ml_inference_engine.py` | Daily ML Inference | `update_daily_ml_predictions`, `score_quantile_predictions` |

Classifier training, quantile training, classifier inference and quantile scoring all call `ml.ml_features.build_model_features()` (derived columns, fundamental winsorize/impute, inf-to-NaN, per-date, per-exchange cross-sectional z-scores) and read their rows through the two shared queries, so train and serve cannot drift apart. Training computes its feature statistics from the raw columns the builder leaves in place.

`train_global_ml_model()` is a thin orchestrator over private stage helpers in `ml/ml_training_engine.py`: `_enough_memory_before_load` (RAM gate), `_save_feature_stats`, `_add_label_bars`, `_add_classifier_target`, `_temporal_split` (returns a `_Split` of Train/Calib/Test), `_walk_forward_splits`, `_search_hyperparameters`, `_holdout_pr_auc` and `_refit_production_ensemble`. `_add_label_bars` adds `next_close`, `future_close` and `exit_date` per ticker and drops rows without a resolved exit. It runs before rows with a missing feature are dropped, so the bars are counted on the ticker's rows as the training query loads them. `_add_classifier_target` measures its return with `_forward_return` (entry at close[T+1], exit at close[T+`PREDICTION_HORIZON_DAYS`]) and takes the exchange median over the feature-complete rows; the quantile models use `_band_return` (from close[T] to the same exit). `train_quantile_models()` shares three helpers with the classifier: `_memory_gate` (the pre-load and post-load RAM checks, one message format), `_model_frame` (keeps the feature columns as float32 plus `ticker`, `date`, `close_price`, `exchange_group`), and `_purged_row_indices` (consecutive date regions, where every region but the last keeps only rows whose label exits before the next region's first date; 60/20/20 for the classifier, 80/20 for the quantile models). Helpers return only what the next stage needs, and the orchestrator deletes the wide frame, the CV folds and the search estimators as soon as each is done with, which keeps the memory profile described under "Training memory".

### 5.1 Base Estimators

**Random Forest Classifier**
```python
RandomForestClassifier(
    class_weight='balanced',   # Corrects for any class imbalance (about 50/50 by construction)
    random_state=42,
    n_jobs=compute_threads()   # host cores minus Cores Left Free, at least 1
)
```
Optimal hyperparameters found via RandomizedSearchCV (n_iter=10, cv=walk-forward splits):
```
n_estimators=100, min_samples_leaf=5, max_depth=4
```

**XGBoost Classifier**
```python
XGBClassifier(
    scale_pos_weight=1.0,      # neg_count / pos_count, about 1 by construction
    eval_metric='logloss',
    random_state=42,
    n_jobs=compute_threads()   # host cores minus Cores Left Free, at least 1
)
```
Optimal hyperparameters:
```
n_estimators=200, max_depth=3, learning_rate=0.01,
subsample=0.7, colsample_bytree=0.7
```

**Class imbalance handling:** Both `class_weight='balanced'` (RF) and `scale_pos_weight` (XGB) are used. The value is computed dynamically from the actual training dataset at each run — it is not hardcoded — so it automatically adjusts as the class distribution shifts with different prediction horizons or universe compositions.

### 5.2 Cross-Sectional Z-Scoring

All continuous features are normalised using cross-sectional z-scoring before being passed to the model:

```
z_score(feature, date, exchange) = (feature_value - mean(feature, date, exchange)) / std(feature, date, exchange)
```

Where mean and std are computed across **all tickers on the same exchange on the same date** — not across time. The z-score is per exchange because the label is per exchange: pooled z-scores would rank LSE's lower volatility against US stocks. An exchange below `constants.ML_EXCHANGE_MIN_TICKERS` tickers on a date is z-scored against that date's whole cross-section. This forces the model to evaluate each stock relative to its peers on that specific trading day, neutralising absolute size and market-level bias. A stock with RSI 65 on a day when the whole market averages RSI 65 receives a z-score near 0. The same RSI 65 on a day when the market averages RSI 40 receives a strongly positive z-score — correctly identified as a genuine outlier.

**Critical implementation note:** At inference time, z-scores must be computed across the full population of all tickers on the same date — not just the requested ticker subset. Computing z-scores on a batch of 3–10 tickers collapses all scores to the base rate because every stock's z-score approaches 0 when the peer group is trivially small. `update_daily_ml_predictions()` therefore reads EVERY feature-complete `quant_signals` row of EVERY stored ticker in the last `constants.ML_FEATURE_MAX_AGE_TRADING_DAYS` trading days (`db.helpers.ml_fresh_cutoff_date()`, counted by `time_engine.trading_days_since()`, so a weekend or holiday does not age a row), regardless of the `tickers` parameter, and processes them in three steps:

1. **Usable dates:** tickers are counted per date over the whole window, and a date holding fewer than `max(30, 25% of the training median tickers per date)` tickers is dropped by `ml.ml_features.inference_cross_section()`. A handful of tickers on one date is not the market the model was trained on.
2. **Features per date:** winsorizing, imputing and z-scoring run over the full cross-section of each usable date, per exchange.
3. **Scoring:** the whole window cross-section is scored in one batch, because a score is a rank among that date's tickers, and each ticker's newest row on a usable date is stored. A ticker whose newest row sits on a thin date (for example after a weekend Universe Deep Sync Pipeline run that refreshed only index tickers) is scored from its previous usable date.

Each run logs an `Inference cross-section:` line: how many of the tickers in the window have a row on a usable date, the date range, how many have rows only on dates below the coverage threshold, and the ticker count per date. If no date qualifies, inference refuses to score and raises an Error notification. Scoring none of a non-empty requested ticker list is also an Error notification. Stage 4 of the Universe Deep Sync Pipeline reports `ml_inference=FAILED (no ticker scored)` in that case, the run finishes with failures, and the stage is not marked done so a same-day re-run retries it; on success it logs "N of M tickers scored".

**The cross-section is built before scoring.** Daily ML Inference first runs `run_daily_quant_scan(tickers, scan_type='universe_refresh', read_only=True)` over the scored set (`db.helpers.get_ml_inference_tickers()`: the `market_universe` plus every Portfolio and Watchlist ticker, including a Built-in Account holding that has no `market_universe` row; the nightly fetch set when the universe is empty): it recomputes the latest indicator row of every ticker from the Parquet on disk (no Yahoo call, no throttle), so one recent date holds the full cross-section. The nightly Quantamental Analysis Engine's universe history step is what keeps those files current. The refresh is a resumable scan state of its own (`quant_scan_states`, scan type `universe_refresh`), so it runs once per UTC day; a later same-day inference run reuses the rows it wrote. A ticker with no Parquet file, fewer than `QUANT_SCAN_MIN_BARS` (100) bars or a delisted history keeps an old row, which the freshness limit then excludes. A ticker with fewer than `ML_MIN_BARS` (253) bars gets a Quant Scan row (`sma_200` and `week52_pct` stay `NULL` below `WEEK52_MIN_BARS` = 200 bars) but no `mom_12m_skip1m`; inference requires that feature (`INFERENCE_FEATURES_PRESENT`, the same condition as the training query), so such a row never enters the per-exchange cross-section the z-scores are taken over and the ticker is left unscored.

### 5.3 Probability Calibration

The data is split 60/20/20 by date into Train, Calib and Test (`_temporal_split()`). The two classifiers are not calibrated one by one. Their uncalibrated probabilities are averaged, converted to a rank `u = (rank - 0.5) / n` within each date's exchange cross-section (`ml.ml_calibration.rank_quantile()`), and mapped through a per-exchange Beta calibration (`sigmoid(a ln u - b ln(1-u) + c)` with `a, b >= 0`, `ml.ml_calibration.fit_beta()`) fitted on out-of-sample ranks. Those ranks come from the Calib region scored by the Train-fitted models plus the Test region scored by the production refit (about 40% of the dates). A pooled calibrator serves rows of exchanges too small to have their own. The headline PR-AUC uses estimators fitted on Train alone and scored on Test. The production ensemble is refitted on Train + Calib with the same hyperparameters (`_refit_production_ensemble()`), so its calibration data is out of sample (see §6).

**The output is smooth.** A rank is a continuous input and the Beta map is a smooth monotone curve, so scores spread without a plateau of tickers sharing one value. Because a score is a function of the rank within the exchange, each exchange's mean score is about 50 every day, and the LSE-versus-US gap in mean score does not arise.

**What the value measures.** It is the probability that the ticker's `PREDICTION_HORIZON_DAYS`-trading-day return beats that date's median return across the tickers on the same exchange. The base rate is 50 by construction, so a score above 50 means the model expects outperformance more often than not and a score below 50 the reverse. The shared cut-offs (45 and 55) keep that meaning. It is a relative ranking, not an expected return.

### 5.4 Production Ensemble

```python
ExchangeRankBetaEnsemble(rf, xgb, calibrators)   # ml/ml_calibration.py
```

The final `ml_confidence_score` stored in `quant_signals` is:

```
confidence_score = round(calibrated_probability(mean(rf_proba, xgb_proba), rank within date and exchange) × 100, 2)
```

### 5.5 Walk-Forward Validation

Training uses Anchored Walk-Forward (expanding window) cross-validation with 5 folds. The folds cover the Train region only (the first 60% of dates, §5.3). `TimeSeriesSplit(n_splits=5)` cuts its dates into six blocks of about equal size:

```
Fold 1: Train [block 1]       Test [block 2]
Fold 2: Train [blocks 1-2]    Test [block 3]
Fold 3: Train [blocks 1-3]    Test [block 4]
Fold 4: Train [blocks 1-4]    Test [block 5]
Fold 5: Train [blocks 1-5]    Test [block 6]
```

**Purge by label exit date:** a row's label uses closes up to the ticker's own `PREDICTION_HORIZON_DAYS`-th bar ahead (its exit date). A row stays in a fold's training set only if its exit date is before the first date of the test block. The same rule applies between Train and Calib, between Calib and Test, and at the quantile models' 80/20 boundary. A fixed number of calendar dates does not give this guarantee, because tickers trade on different days (one-market holidays, bars that only some tickers have).

Standard k-fold cross-validation is explicitly avoided because it allows future data to appear in training folds, producing spuriously optimistic evaluation metrics on financial time series.

**Hyperparameter optimisation metric:** `average_precision` (area under the Precision-Recall curve). This is the correct metric for imbalanced binary classification — unlike accuracy, it is not fooled by a model that predicts the majority class for every observation. The random baseline for `average_precision` equals the positive class prevalence (0.335 at 10-day horizon).

---

## 6. Training Data Safeguards

The following safeguards keep the training, backfill and inference paths consistent. All results in §7 are measured with them in place.

### Database error handling — `macro/macro_data_engine.py`
The except block catches `sqlite3.Error` and the module imports `sqlite3`, so a database failure is reported as itself rather than masked by a secondary `NameError` inside the handler.

### Consistent `auto_adjust` — `ml/ml_backfill_engine.py`
`run_historical_backfill()` and `run_daily_quant_scan()` both use `auto_adjust=True`. With `auto_adjust=False` in the backfill, ML features computed after any stock split would be on a completely different scale from adjusted inference prices. Changing the setting requires truncating `quant_signals` and retraining.

**Example (NVDA 10-for-1 split, June 2024):**
```
Unadjusted: close_price for NVDA in early 2025 ≈ $800–900
Adjusted:   close_price for NVDA in early 2025 ≈ $115–130
```

### Cross-sectional z-score population at inference
Computing `groupby('date').transform(zscore)` on a 3-10 ticker batch gives z-scores over trivially small populations. All features collapse to near-zero z-scores, driving all model outputs to the base rate (~34%).

**Score distribution when z-scoring only 3 tickers:**
```
count=3, mean=36.43, std=1.38, min=34.92, max=37.63
```

**Score distribution when z-scoring the full population (339 tickers):**
```
count=184, mean=34.03, std=11.62, min=3.90, max=70.17
```

`update_daily_ml_predictions()` therefore z-scores and ranks every fresh, well-covered date in full, regardless of which tickers are in the `tickers` parameter. The `tickers` parameter only governs which rows are written back to the database.

### Calibration data separation — `ml/ml_training_engine.py`
The headline PR-AUC is clean: its estimators never see the Test rows. The production ensemble is refitted on Train + Calib; its Beta calibration is fitted on the Calib ranks of the Train-fitted models and the Test ranks of the refit, rows the scoring estimators never saw, so the saved model's probabilities are calibrated out of sample.

### Class imbalance correction
Hyperparameter search does not use `scoring='accuracy'`: accuracy rewards predicting the majority class and is degenerate for any imbalanced target. The label is balanced by construction (about 50% positive), but the weights below are computed from the actual class counts of each run.

**Handling:**
- `class_weight='balanced'` on RandomForestClassifier
- `scale_pos_weight = neg_count / pos_count` (dynamic, computed per training run) on XGBClassifier
- `scoring='average_precision'` on both RandomizedSearchCV instances

---

## 7. Feature Selection Evidence

Each step below adds one change to the previous one. The figures were measured with a fixed 3% return threshold as the label, so they document the effect of each feature on that experiment and are not comparable with PR-AUC values under the current label. All steps are measured on the same 82,633-row dataset (350-ticker universe, 2y history, 10-day target horizon where specified). PR-AUC is the primary evaluation metric.

### Iteration 0 — Baseline

**Features:** 10 technical features only  
**Target horizon:** 5 days  
**PR-AUC:** 0.3232  
**Random baseline:** 0.2625  
**Gap above baseline:** 0.0607 (23% above random)

**Distribution:**
```
count=3 (inference z-scored on a 3-ticker batch)
mean=36.43, std=1.38, min=34.92, max=37.63
```

*With full-population inference:*
```
count=109, mean=30.13, std=8.34, min=7.19, max=53.58
```

---

### Iteration 1 — Price Momentum Factors

**Change:** Added 4 momentum features: `mom_1m`, `mom_3m`, `mom_6m`, `mom_12m_skip1m`  
**Scientific basis:** Jegadeesh & Titman (1993) demonstrated that stocks with strong 3–12 month prior returns continue to outperform over the following 3–12 months. The skip-1-month construction (`close[T-21] / close[T-252] - 1`) removes the short-term reversal effect also documented in the same paper.  
**Implementation note:** Computed from full 504-day yfinance download before `dropna()` to ensure 252-day lookback has sufficient history. Stored in `quant_signals` as columns.

**Result:**
```
PR-AUC:           0.3325  (+0.0093 vs baseline)
Random baseline:  0.2526
Gap above random: 0.0799  (+32%)
Max score:        53.58
Std:              8.85
```

**Training rows:** ~82,895 (slightly different due to universe randomisation)

---

### Iteration 2 — Volatility Regime Features

**Change:** Added 2 volatility features: `atr_pct`, `hist_vol_20`  
**Scientific basis:** Volatility regime affects the reliability of momentum signals. In low-volatility trending markets, a 3% move is a genuine signal. In high-volatility choppy markets, a 3% move is noise. ATR and historical volatility allow the model to learn this distinction, downweighting momentum signals in noisy regimes.  
**Implementation note:** ATR requires High and Low prices from the OHLCV download. Both features are computed during backfill and stored in `quant_signals`. The `ta.volatility.AverageTrueRange` class is used (OOP API — the deprecated functional API `ta.trend.sma_indicator()` is not used anywhere in this codebase).

**Result:**
```
PR-AUC:           0.3457  (+0.0132 vs iteration 1, +0.0225 vs baseline)
Random baseline:  0.2531
Gap above random: 0.0926  (+37%)
Max score:        49.95
Std:              11.56
45-55 band:       2 stocks
```

**Key observation:** SNDK had 2.4× more raw 6-month momentum than CIEN but scored 9 points lower due to a higher volatility envelope (ATR 7.1% vs 5.9%). The model correctly penalised noisy momentum.

---

### Iteration 3 — Relative Strength vs SPY

**Change:** Added 2 relative strength features: `rel_strength_5d`, `rel_strength_20d`  
**Scientific basis:** Cross-sectional momentum — stocks outperforming the market index tend to continue outperforming (Jegadeesh & Titman, 1993; Carhart, 1997 *"On Persistence in Mutual Fund Performance"*, Journal of Finance 52(1), pp. 57–82). Relative strength strips out the market beta component, isolating idiosyncratic price leadership from stocks simply rising with the tide.  
**Implementation note:** SPY downloaded once via `download_spy_benchmark()` (`ml/ml_backfill_engine.py`, shared with `quant/quant_engine.py`'s daily scan) before the main ticker loop. UK stock caveat documented — SPY used as universal benchmark; FTSE-relative strength would be marginally more accurate for `.L` tickers.

**Result:**
```
PR-AUC:           0.3557  (+0.0100 vs iteration 2, +0.0325 vs baseline)
Random baseline:  0.2455
Gap above random: 0.1102  (+45%)
Max score:        49.04
Std:              10.00
45-55 band:       6 stocks
```

**Key observation:** MXL had 2.5× more raw 6-month momentum than LITE (6.39 vs 2.52) but scored lower because its relative strength was weaker — the model correctly identified that LITE's move was more idiosyncratic and less beta-driven.

**Feature statistics:**
```
rel_strength_5d:  mean=0.0037, std=0.1137  (slight positive bias reflects
rel_strength_20d: mean=0.0154, std=0.2292   Tech-heavy universe outperforming SPY)
```

---

### Iteration 4 — Fundamental Factors

**Change:** Added 6 fundamental features joined from `stock_signals`: `trailing_pe`, `price_to_book`, `profit_margin`, `roe`, `revenue_growth`, `debt_to_equity`  
**Scientific basis:**
- **Value factor** (Fama & French, 1992): Low P/B and low PE stocks generate excess returns. The model captures the interaction between valuation and momentum — a cheap stock with momentum is a stronger signal than an expensive stock with the same momentum.
- **Quality factor** (Novy-Marx, 2013): High gross profitability (profit_margin, ROE) predicts future returns independently of value. Quality + momentum is the strongest factor combination.
- **Growth factor**: Revenue growth distinguishes genuine earnings-driven momentum from mean-reverting price spikes.

**Preprocessing:**
- Winsorization applied before z-scoring (e.g. trailing_pe capped at 100, ROE capped at 1.5)
- Negative PE (loss-making companies) set to NaN before clipping — treated as absent data, not cheap valuation
- Cross-sectional median imputation: ETFs and non-equity instruments with NULL fundamentals receive the cross-sectional median for that date → neutral z-score of ~0

**No schema changes or backfill required.** Fundamentals are joined from existing `stock_signals` table at training and inference time.

**Result:**
```
PR-AUC:           0.3592  (+0.0035 vs iteration 3, +0.0360 vs baseline)
Random baseline:  0.2455
Gap above random: 0.1137  (+46%)
Max score:        54.77
Std:              10.45
45-55 band:       7 stocks
```

**Key observation:** CRDO (RSI 64.6, expanding margins 31.8%, ROE 27.5%, trailing PE 107) scored 54.77 — higher than HY9H.F despite HY9H.F having 4× more raw momentum, better relative strength, cheaper PE (18 vs 107), and better margins. The model weighted CRDO's consistent cross-sectional leadership over multiple factors above HY9H.F's concentrated raw momentum.

**Known limitation:** Point-in-time bias — `stock_signals` stores only the most recent fundamental snapshot. Joining it to historical training rows applies today's fundamentals to data from up to 18 months ago.

---

### Iteration 5 — 10-Day Prediction Horizon

**Change:** `shift(-5)` → `shift(-10)` in target construction. One character change.  
**Scientific basis:** Technical momentum signals operate over weeks, not days. At a 5-day horizon, market microstructure noise (bid-ask spreads, daily liquidity fluctuations) dominates over the momentum signal. At 10 days, the signal has time to express before mean-reversion kicks in. This is consistent with Jegadeesh & Titman's finding that momentum strategies perform best over 3–12 month holding periods, and with practitioner evidence that weekly (5-day) signals have much lower Sharpe ratios than monthly (20-day) signals.

**Class distribution shift:**
```
5-day target:  Positive 24.6%  →  10-day target: Positive 33.5%
```
More ticker-date pairs clear the 3% threshold over 10 days than 5 days. `scale_pos_weight` recalculated automatically (2.95 → 1.99).

**Result:**
```
PR-AUC:           0.4217  (+0.0625 vs iteration 4)  ← largest single improvement
Random baseline:  0.3348  (higher due to more positive class instances)
Gap above random: 0.0869  (+26%)
Max score:        70.17   ← first score above 65
Std:              11.62
45-55 band:       29 stocks
55-65 band:       1 stock
65-100 band:      1 stock (CLS at 70.17)
```

**Note on gap above baseline:** The gap dropped from 0.1137 to 0.0869 because the baseline itself rose (higher positive prevalence makes random prediction harder to beat proportionally). This is not a regression — the absolute PR-AUC improvement of +0.0625 is the largest of any single step.

---

### Complete Progress Table

| Iteration | Change | PR-AUC | Baseline | Gap | % Above Random | Max Score | Std |
|---|---|---|---|---|---|---|---|
| 0 | Baseline | 0.3232 | 0.2625 | 0.0607 | 23% | 53.58 | 8.34 |
| 1 | + Momentum factors | 0.3325 | 0.2526 | 0.0799 | 32% | 53.58 | 8.85 |
| 2 | + Volatility regime | 0.3457 | 0.2531 | 0.0926 | 37% | 49.95 | 11.56 |
| 3 | + Relative strength | 0.3557 | 0.2455 | 0.1102 | 45% | 49.04 | 10.00 |
| 4 | + Fundamentals | 0.3592 | 0.2455 | 0.1137 | 46% | 54.77 | 10.45 |
| 5 | + 10-day horizon | **0.4217** | 0.3348 | 0.0869 | 26% | **70.17** | **11.62** |

---

## 8. Known Limitations & Assumptions

### 8.1 Data Source
All data sourced from Yahoo Finance via `yfinance`. Known limitations:
- **Dividend yield units:** Yahoo's `dividendYield` is a percent for every listing (2.21 means 2.21%); `helpers.fundamentals_helpers.dividend_yield_fraction()` stores it as a fraction in both writers (`quant/quant_signals.py`, `universe/universe_fundamentals_engine.py`).
- **Mixed-currency valuation ratios:** when `financialCurrency` differs from the quote currency (a US ADR with TWD, EUR or KRW financials), Yahoo's `priceToBook` and `priceToSalesTrailing12Months` mix the two currencies. `helpers.fundamentals_helpers.currency_safe_price_ratios()` rebuilds them from the currency-free identities P/B = trailing P/E x ROE and P/S = trailing P/E x profit margin, and stores NULL for a ratio whose inputs are missing or not positive. A share-class mismatch (Yahoo's `priceToBook` more than `PRICE_TO_BOOK_MISMATCH_FACTOR` away from trailing P/E x ROE, e.g. BRK-B) is rebuilt from trailing P/E x ROE in the same way.
- **Missing fundamentals:** ETFs, futures, and some international stocks have NULL fundamental data. Handled via cross-sectional median imputation.
- **Earnings dates unreliability:** yfinance earnings dates are unreliable for some tickers. Not currently used in ML features.
- **Rate limiting:** The backfill implements `time.sleep(0.5)` between tickers to avoid API rate limiting. Approximately 4–6 hours for a full 350-ticker backfill.

### 8.2 SPY as Universal Benchmark
SPY is used as the benchmark for relative strength calculations for both US and UK stocks. UK stocks are better benchmarked against ISF.L (iShares FTSE 100) or the FTSE All-Share. The approximation introduces a systematic basis for UK names, particularly during UK-specific stress events (Brexit, Gilt crises) when UK and US markets decouple.

### 8.3 Point-in-Time Fundamental Bias
As documented in Section 4.5, training uses today's fundamental snapshot for all historical rows. This is lookahead bias. Its severity is limited because:
- Fundamentals change slowly for most metrics (ROE, profit margins)
- The training window is only 2 years
- The signal direction (high quality vs low quality) is typically stable over this period

### 8.4 Execution Price Approximation
The model uses `close[T+1]` as the entry price proxy. True execution would be at `open[T+1]`. The difference is typically 0.01–0.1% for liquid US names, larger for illiquid or volatile stocks. This slightly overstates model returns.

### 8.5 Technology Sector Concentration
The training universe is tilted toward Technology stocks, which dominate both user watchlists and the random market universe sample. The cross-sectional z-scoring mitigates sector bias somewhat, but the model may underperform for sectors with fewer training examples (Utilities, Consumer Defensive). The `sector_code` feature explicitly provides sector context.

### 8.6 US Market Hours vs UK Market Hours
The `rel_strength_5d` and `rel_strength_20d` features align SPY and UK stock returns by calendar date, ignoring the fact that UK and US markets close at different times. For a daily signal this is an acceptable approximation.

### 8.7 The Realistic Ceiling
Predicting 10-day relative performance on liquid stocks with free data has a low realistic ceiling: the base rate is 50 and the calibrated scores stay within a few points of it. Further material improvement would require:
- Options flow data (market maker positioning)
- Short interest data (crowded positioning)
- Earnings surprise data (actual vs analyst estimates)
- Analyst revision data
- Alternative data (credit card transactions, satellite imagery)

None of these are available free of charge. The model should be considered at or near its practical ceiling for free-data-only training.

---

## 9. Evaluation Methodology

### Primary Metric: Average Precision (PR-AUC)

Average Precision is the area under the Precision-Recall curve. It is the correct primary metric for this use case because:

1. **Imbalance robustness:** Unlike accuracy, it does not reward a model that predicts the majority class for every observation. A model predicting 0 for every input scores 0.0 AP (not an accuracy near the majority share).

2. **Practical alignment:** In a screener context, you care about precision (of the stocks the model flags, how many actually beat their exchange's median?) and recall (of all stocks that will beat it, how many does the model identify?). AP summarises the precision-recall tradeoff across all confidence thresholds.

3. **Random baseline equals positive prevalence:** For a random classifier, AP equals the fraction of positive examples. With the relative label that fraction is about 0.5, so a random baseline is about 0.5 and any gain above it is a measured edge.

### Secondary Metric: Score Distribution

The distribution of `ml_confidence_score` across the inference universe is monitored at each training run. Key diagnostics:

- **Std near 0:** the model has collapsed to the base rate (check that inference z-scores the full population, see §5.2)
- **Mean near 50:** each exchange's mean score is about 50
- **Spread:** scores take many distinct values with no plateau; many tickers on one value signal a calibration fault

### Interpretation of Confidence Scores

A score is the estimated chance, in percent, that the ticker's `PREDICTION_HORIZON_DAYS`-trading-day return beats the median of its own exchange. Compare it with the base rate of 50: above it the model expects outperformance more often than not, below it underperformance. It is not an expected return (§5.3), and the shared cut-offs below mark the tails.

---

## 10. Operational Notes

### Scheduled Runs
The full pipeline runs via APScheduler:
- **Daily:** Daily ML Inference (`ml_inference_job`): universe indicator refresh from Parquet, then `update_daily_ml_predictions()` and `score_quantile_predictions()`, after the daily quant scan completes
- **Weekly (weekend):** Full `run_historical_backfill()` + `train_global_ml_model()` + `update_daily_ml_predictions()`

### Score freshness

A score is written with `quant_signals.ml_scored_at` (UTC) and a quantile band with `quant_signals.quantile_scored_at`. Every reader accepts one only when its stamp is `>= db.helpers.ml_fresh_since()` (the start of the day `ML_FEATURE_MAX_AGE_TRADING_DAYS` trading days back); an older or unstamped value shows as unavailable. That covers the readers that carry the latest non-NULL value forward past a newer row that has none yet (Portfolio/Watchlist rows, Stock Detail, the live ML pillar of Signal Pillar Confluence, `db.helpers.get_latest_quantile_bands()`, which also drops a ticker that has a newer close than the band's date) and the readers of the latest row's own value (the Dividend Harvest and GARP reports, the AI prompt, the intraday alert metadata, the Market Screener, and the Portfolio/Watchlist and Stock Detail bands). Nothing is deleted or set to NULL in `quant_signals`, so a score still shows while a newer row waits for tonight's inference. A reconstruction `as_of` a past date does not apply the limit. `stock_signals.ml_confidence`, which has no history, is set to NULL for a requested ticker that was not scored and has no fresh score left.

A requested ticker left unscored is returned by `update_daily_ml_predictions()`. `ml.ml_inference_engine.alert_unscored_holdings()` sorts the Portfolio and Watchlist tickers among them in two: one that has ever had an `ml_scored_at` and has no fresh score is reported in one `ml_inference_stale_features` warning through the notification router (up to 15 names); one that has never had a score (fewer than `ML_MIN_BARS` (253) daily bars, a fund code) is only named in an INFO log line, because it cannot change until its history does. A ticker that had a score and is left unscored means none of its rows in the window is on a date with a usable cross-section; it is warned about once as lost. The warning is sent once per ticker: the ticker is held in `alert_state` (engine `ml_inference_stale_features`), which survives a restart, is kept alive by each run that still finds it unscored, and is cleared when the ticker is scored again or leaves the Portfolio/Watchlist. Unscored tickers outside the Portfolio and Watchlist are not counted or reported.

### Files Generated

| File | Location | Description |
|---|---|---|
| `ml_ensemble.joblib` | `models/` | Serialised `ExchangeRankBetaEnsemble` (Random Forest, XGBoost and the per-exchange Beta calibrators) |
| `feature_stats.json` | `models/` | Training population means and stds per feature, plus the median training universe size (`_meta.train_universe_size`). Plain JSON, not a pickle: it is read on every Home Assistant poll through `ml.ml_features.load_feature_stats()`, and a non-finite moment is stored as `null` and skipped by the drift check. A leftover `feature_stats.joblib` is not read and can be deleted by hand. Until the first Global Model Training run writes the JSON, the coverage thresholds use their fallbacks (30 for inference, 200 for the system check) and the drift check is skipped |
| `*.joblib.sklearn-version` | Beside each persisted estimator | Exact scikit-learn version used to train that artifact; startup queues Global Model Training (Walk-Forward) when it differs from the installed version |

The shared `ml/model_compatibility_engine.py` loader checks the sidecar before unpickling. An artifact without a sidecar is checked by promoting scikit-learn's `InconsistentVersionWarning` to an error; a compatible one receives its sidecar on first load.

### Database Columns Written

| Table | Column | Description |
|---|---|---|
| `quant_signals` | `ml_confidence_score` | Score 0–100. Updated daily by inference |
| `quant_signals` | `mom_1m` through `mom_12m_skip1m`, `atr_pct` | Momentum/volatility features, written by the daily quant scan (`quant/quant_engine.py`) and re-derived over the full 2-year window by the weekly backfill |
| `quant_signals` | `hist_vol_20`, `rel_strength_5d`, `rel_strength_20d` | Written by the daily quant scan (`quant/quant_engine.py`) as well as the weekly backfill, so `score_quantile_predictions()`'s same-date "all features non-null" query succeeds every day (`ml.ml_backfill_engine.download_spy_benchmark()` aligns the cached SPY history to the ticker's dates with a `method='ffill'` reindex). `rel_strength_5d`/`20d` still require SPY data (`None` on failure — `ml.ml_backfill_engine.download_spy_benchmark()`, shared by both the daily scan and the weekly backfill); `hist_vol_20` has no SPY dependency and always populates |

### UI Colour Thresholds

The confidence score is displayed in the Watchlist, Portfolio, Market Screener, and Stock Detail pages with colour coding:

```
Green (metric-excellent): score >= ML_CONFIDENCE_HIGH (55)
Neutral:                  between the two cut-offs
Red   (metric-poor):      score <= ML_CONFIDENCE_LOW (45)
```

`constants.ML_CONFIDENCE_BASE_RATE` (50), `ML_CONFIDENCE_HIGH` (55) and `ML_CONFIDENCE_LOW` (45) are shared by Portfolio, Watchlist, Stock Detail, the Market Screener and GARP pages, the glossary, Signal Pillar Confluence (the ML pillar votes up above the base rate and down below it) and the Portfolio/Watchlist signals: "AI Buy" is a composite score below 40 with ML Confidence at or above the high cut-off, and "AI Disconnect" (divergence) is a composite score of 70 or more with ML Confidence at or below the low cut-off. The Regime-Weighted Conviction Score and `find_candidates` (tiebreak) read the score with unchanged weights.

### Re-running from Scratch

If the `quant_signals` table needs to be rebuilt from scratch (e.g. after a schema change or database corruption):

```python
# 1. Truncate quant_signals
import sqlite3
from config import DB_PATH
conn = sqlite3.connect(DB_PATH, isolation_level=None)
conn.execute("DELETE FROM quant_signals;")
conn.execute("VACUUM;")
conn.close()

# 2. Delete stale model files
import os
os.remove("models/ml_ensemble.joblib")
os.remove("models/feature_stats.json")

# 3. Run full pipeline
from ml.ml_backfill_engine import run_historical_backfill, get_target_tickers
from ml.ml_training_engine import train_global_ml_model
from ml.ml_inference_engine import update_daily_ml_predictions
run_historical_backfill()
train_global_ml_model()
update_daily_ml_predictions(get_target_tickers())
```



### Training memory

Both the classifier and Q10/Q90 training read the full eligible history through
`ml.ml_training_engine._load_training_history()`. SQLite results are fetched in
10,000-row batches and concatenated before feature engineering. This bounds the
transient Python row objects from SQL ingestion; it does **not** sample tickers,
truncate history, normalize individual batches, or alter the temporal splits.
Feature engineering and cross-sectional statistics still use the full population.
Wide intermediate tables and evaluation models are released before later fits.

On a copy of the database with 1,317,065 eligible rows, loading that query in a
fresh process peaked at 2,618 MiB RSS unbatched and 693 MiB batched (about 74% less).
These measurements cover SQL loading only, not the full training run. The resulting
table was about 305 MiB. Training on a host with no swap and little free memory can
be killed by the kernel's out-of-memory killer before feature extraction.

The loader logs row count, table size, process RSS, and available system memory.
The pre-load available-memory check is a coarse guard: it cannot see the history's
own footprint (the post-load check covers that), and neither batching nor the guards
guarantee protection from concurrent system-wide load. The randomized search always
draws `ML_TRAINING_SEARCH_ITERATIONS` (10) candidates, whatever RAM is available.

### Training runs in a child process

Training runs outside the web process because a long-lived web process holds several
GB, so a memory-hungry history load inside it can make the kernel OOM-kill the dashboard.

`scheduling.scheduler_jobs.run_ml_training()` and the manual `POST /api/ml/trigger-training`
call `job_process.run_ml_training_children()`, which runs two children one after the other: the `global_model_training` entry of `CHILD_JOBS` (`train_global_ml_model()`, the classifier) and then the `quantile_model_training` entry (`train_quantile_models()`, the Q10/Q90 models). Each child is a fresh
interpreter (`sys.executable -c ...`, request passed as JSON on stdin, not a fork of the large web process).
Freed classifier heap is not returned to the OS, so a second history load in the same process would stack on top of it; a separate child starts with an empty heap. The quantile child still runs when the classifier child fails, and the job fails if either child fails. Consequences:

* The child's memory goes back to the OS when it exits, and the training stack
  (xgboost, scikit-learn) is imported only there.
* The child writes `/proc/self/oom_score_adj` = `constants.CHILD_JOB_OOM_SCORE_ADJ`
  (1000), so if the kernel does run out of memory it picks the child, not the
  web process (raising the score needs no privilege). If the write fails the child
  logs a warning and trains anyway.
* **CPU use.** The child starts with `OMP_NUM_THREADS`, `OPENBLAS_NUM_THREADS` and `MKL_NUM_THREADS`
  set to the host's cores minus **Cores Left Free** (`CPU_RESERVED_CORES`, Settings → Core System &
  Currencies, default 1; at least one thread), and calls `os.nice(constants.CHILD_JOB_NICE)` (10), so the
  web server and database win a busy core. Every model fit (the Random Forest and XGBoost
  classifiers, the Q10/Q90 quantile models, the market stress Isolation Forest and the per-ticker anomaly
  models) sets `n_jobs=helpers.cpu_helpers.compute_threads()`,
  read live at each fit. The hyperparameter searches stay at one worker: worker processes would each copy
  the training data, while threads share one copy.
* Its log lines (`LEVEL|logger|message`, newlines escaped by `SafeFormatter`) are read
  by the web process and re-emitted through its own loggers, so `app.log` shows them
  in one place. A line without that prefix (a traceback, a library warning) is logged
  at INFO as `<label> child: ...`.
* **Memory guards.** The classifier and quantile children abort below
  `constants.ML_TRAINING_ABORT_AVAILABLE_GB` (0.75 GB) before loading. Both children check
  again **after** the history load (`_enough_memory_after_load`) against
  the larger of `ML_TRAINING_POST_LOAD_MIN_AVAILABLE_GB` (1.5 GB) and the loaded table's size times `ML_TRAINING_POST_LOAD_TABLE_MULTIPLE` (2.0), because the child still grows after the load while it builds features and fits, and
  abort with an Error notification. After the feature build both children keep only the model columns, with float32 features, and log a memory sample after the feature build and after the split. While the child runs, the web process samples the host's
  available RAM (`memory_helpers.available_mib()`) every `CHILD_JOB_WATCHDOG_POLL_SECONDS` (2 s)
  and kills the child below `CHILD_JOB_WATCHDOG_MIN_AVAILABLE_MIB` (300 MiB), ahead of
  the kernel. A single allocation larger than the headroom can still reach the kernel first.
  The Success notification of each child ends with `Peak RSS N MiB` (the child's own kernel
  high-water mark, `VmHWM`), and the supervisor logs `<label> child finished: exit code
  .. peak RSS .. lowest available RAM ..` for every outcome, including a kill. The supervisor reads
  the same `VmHWM` of the child on every poll (`memory_helpers.peak_rss_mib(pid)`), so a spike
  between two polls is still counted. Tune the thresholds from those figures.
* **Outcome.** A child exits 0 when its step finished and `EXIT_STEP_FAILED` (3)
  when it returned `False`. Any non-zero exit (a step failure, a watchdog kill, a
  signal, a crash) raises `ChildJobFailed`, so the scheduled job reports
  `Global Model Training (Walk-Forward) failed: <reason>` (run history: error) instead of "completed
  successfully".
* **Unit setting.** systemd's default `OOMPolicy=stop` stops the whole service when
  the kernel kills any process in its cgroup, including this child. Set
  `OOMPolicy=continue` on the service (`assets/deployment.md`, "Running as a Background Service")
  or a child kill that beats the watchdog still restarts the dashboard.
* **One heavy child at a time.** A process-wide lock in `job_process` lets one child run at once (training or Tail Risk (VaR) Scan). A second one waits and logs `<label> child waits for the running <label> child to finish.`
* **Quantamental Analysis Engine universe tail.** The scheduled Quantamental Analysis Engine runs its universe tail, the universe price-history download, the fundamentals refresh and the Quant Scan of the universe-history pool, in a child (`update_pipeline_universe`). The tail is CPU-heavy for over an hour, and in the web process it starves request threads. Portfolio/Watchlist data, macro threat and market regime, the nightly tickers' fundamentals drip-feed, the Quant Scan of the nightly tickers, the ETF holdings sync and the HMM / Market Stress alerts stay in the web process. The child is started from a thread right after the market regime step, so the drip-feed, the nightly tickers' Quant Scan (which reads the drip-fed dumps), the ETF holdings sync and the success notice with the HMM / Market Stress alerts run beside it and finish early, before the later jobs that read those tickers' signals; the child scans only the universe-history pool, which holds no nightly ticker, so it never reads those dumps. The job then waits for the child, and a child failure is reported as the job's error (also logged when a parent-side step failed first). Both draw on Yahoo at once: the 429 cooldown is stored in the database and each process re-reads it every 30 s, while request pacing is per process. The child logs one INFO line per universe-history batch (tickers, download, write and pacing-wait seconds) and a summary with seconds per asset. The child's Yahoo 429 breaker and data-gap alert state are separate from the web process's, and the tail waits behind a running Tail Risk (VaR) Scan or training child.
* **Data Source Collector.** The scheduled and Run Now Data Source Collector runs `run_collector()` in a child (`data_source_collector`), so its threads never hold the web process's GIL. The parent keeps the Active-Jobs marker, the run record, every notification and the chained Data Source Check. The child waits behind a running training, Tail Risk (VaR) Scan or Quantamental Analysis Engine child. A Finviz or LSE Data cooldown is stored in `data_source_state`: the child reads it when it starts and the web process re-reads it every 30 seconds while its breaker is closed, so either process honours a cooldown the other started. A pacing slot and the LSE Data key-refused flag stay in the memory of the process that set them.
* **Gate records.** `child_main` flushes the `data_sources.gate` writer queue (call log, cooldown and success records) before any child exits, because the writer is a daemon thread.
* **Result channel.** An entry returns `True`/`False` (success or failure, no result) or a JSON-serialisable value, which counts as success. The child writes it as one line starting with `job_process.CHILD_RESULT_PREFIX`; the supervisor does not relay that line as a log line and `run_child_job()` returns the parsed value (`None` when the entry returned a bool or the line never arrived). The collector's parent rebuilds its notification from the returned counts.
* **Hang monitor.** A `CHILD_JOBS` entry can carry a hang limit. The web process kills a child that logs no line for `constants.CHILD_JOB_SILENCE_KILL_SECONDS` (3600 s), and the run fails with `stopped by the hang monitor`. It measures progress, not runtime, so a longer run on slower hardware does not trip it. Only the Quantamental Analysis Engine universe child and the Data Source Collector child have a limit; Global Model Training and Tail Risk (VaR) Scan have none.
* **Job source.** A child inherits the parent's notification job source, so its status notifications and `data_source_call_log.job_id` carry the job's id.
* A child started by a service stop or restart is killed with the rest of the
  cgroup (`KillMode=control-group`); the web process also kills it if its own
  supervising thread fails.
