# ML Ensemble Model — Technical Documentation

**Project:** Stock Analysis Quantitative Trading Terminal  
**Model File:** `models/ml_ensemble.joblib`  
**Engines:** `ml/ml_features.py`, `ml/ml_backfill_engine.py`, `ml/price_scale_repair.py`, `ml/ml_training_engine.py`, `ml/ml_calibration.py`, `ml/band_accuracy.py`, `ml/ml_inference_engine.py`  
**Label:** beats the median of the ticker's own exchange on that date over 10 trading days, scored through an exchange-rank Beta calibration (`constants.ML_LABEL`)  

---

## Table of Contents

1. [Model Overview](#1-model-overview)
2. [Prediction Target](#2-prediction-target)
3. [Training Data](#3-training-data)
4. [Feature Registry](#4-feature-registry)
5. [Architecture](#5-architecture)
6. [Training Data Safeguards](#6-training-data-safeguards)
7. [Feature Selection](#7-feature-selection)
8. [Known Limitations & Assumptions](#8-known-limitations--assumptions)
9. [Evaluation Methodology](#9-evaluation-methodology)
10. [Operational Notes](#10-operational-notes)

---

## 1. Model Overview

The ML ensemble is a binary classification model that predicts whether a given stock's return over the next 10 trading days (entry at the following day's close, T+1, exit at the close of T+10) beats the **median return of the tickers on the same exchange, measured over the same dates**. The exchange comes from the ticker suffix: `.L` is LSE, no suffix is NYSE/US.

The confidence score (0–100) is the model's estimate of the chance of that outcome. It is not proven to rank returns in liquid shares, so it is context only (see [Use of the Score](#use-of-the-score)). The label is relative, so half of all training examples are positive by construction and the base rate is `ML_CONFIDENCE_BASE_RATE` = 50 and each exchange's mean score is about 50 every day. A fixed return threshold labels volatility rather than outperformance (volatile stocks clear it more often whatever their expected return), which is why the label is measured against a median. The median is per exchange because a pooled median would make the label, and so the score, partly a bet on one market beating the other. The score is relative, not an expected return; it is a smooth function of the ticker's rank among its exchange's tickers on that date (§5.3).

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

**Label bars and late exits:** T+1 and T+10 are the ticker's own 1st and 10th stored `quant_signals` rows with a close after T. Every such row is a bar, also one with a missing feature; a sentiment-only row has no close and is no bar. A label whose exit lies more than `PREDICTION_HORIZON_DAYS` + `constants.ML_LABEL_MAX_LATE_SESSIONS` (10 + 5) sessions of the ticker's exchange after T is left empty and the row is not trained on. A ticker outside the nightly scan for a time has no rows for it, so its 10th stored row can be weeks or months away and the return would cover a longer period than the one predicted. Sessions are counted on the exchange calendar, so holidays do not count as delay. An exit fewer than 10 sessions ahead is kept, for example for a ticker with bars on days its exchange is shut. The rule applies to the classifier and the quantile models.

**10-Day Price Range:** the Q10, Q50 and Q90 models predict `close[T+10] / close[T] - 1`. Scoring multiplies the predicted return by the signal date's close, so they are trained from that same close, not from the classifier's T+1 entry. The models are trained separately and their predictions can cross, so scoring puts Q10 and Q90 in order (`price_q10` is never above `price_q90`) and keeps Q50 inside them. The range is `price_q10` to `price_q90`; it shows risk, not direction. `price_q50` is stored for a later test against "no change" and the exchange's usual return, and is not shown or sent anywhere. Every training run measures how accurate the range is (§9, "10-Day Price Range Accuracy").

**Label tag:** the model artifact records its training label and calibration (`constants.ML_LABEL`). `ml.model_compatibility_engine.load_sklearn_artifact()` rejects a model trained on another label like a version mismatch and queues Global Model Training (Walk-Forward) to retrain, so a score never mixes two label definitions. The Q10/Q50/Q90 quantile models carry a feature and target basis tag (`constants.ML_FEATURES`) and are rejected and retrained the same way when it differs.

**Small exchanges:** an exchange with fewer than `constants.ML_EXCHANGE_MIN_TICKERS` (100) tickers on a date has no median or rank of its own; its tickers are labelled, z-scored and ranked against that date's whole cross-section.

**Horizon selection rationale:** technical momentum factors need time to play out before mean-reversion noise dominates at very short horizons (Jegadeesh & Titman, 1993, found momentum over holding periods of 3 to 12 months), so the horizon is 10 trading days (`PREDICTION_HORIZON_DAYS`) and not 5. That paper supports momentum over months; 10 days is this app's own choice.

**Class distribution at 10-day horizon:**
```
Positive (1): about 50% of rows (by construction)
Negative (0): about 50% of rows
Rows without a usable 10-day forward return (above) are dropped
```

---

## 3. Training Data

### Source
Yahoo Finance via `yfinance` library, `auto_adjust=True` (split and dividend adjusted prices).

### Universe
Up to 350 tickers per training run, composed of:
- User portfolio, watchlist, and account tickers, plus every Markets page index/commodity/FX/rate ticker from `market_ticker_registry` (all via `DataEngine.get_all_tickers()`; non-equity tickers have no fundamentals, which are not model inputs, see §4.5)
- Random sample of up to 300 tickers from the `market_universe` table

### History
2 years of daily OHLCV data per ticker (`period="2y"`).

### Minimum data requirement
252 trading days (1 full year) per ticker. Tickers with fewer rows are skipped during backfill and named together in one INFO line at the end of the run (the Daily Quant Screener does the same for tickers under `QUANT_SCAN_MIN_BARS` = 100 bars). This ensures a valid SMA-200 and a full set of momentum lookbacks.

### Stored rows
A ticker's first year of bars only warms up the 12-month momentum, so two years of prices give about one year of usable rows. `TRAINING_HISTORY_QUERY` returns every row with a close. After the labels are measured, training drops rows with a missing momentum, volatility or relative-strength value (`ml.ml_features.TRAINING_REQUIRED_COLS`) before the feature build, so they are not part of the z-score cross-sections.

### Filled daily bars
When Yahoo has no daily bar for a settled US or London session, the Data Source Collector can fill it from a Finviz quote page (US) or LSE Data's daily candles (UK) (`daily_bar_fills`). Global Model Training (Walk-Forward) leaves out a ticker's rows from the first filled day on, and the 10-day labels that reach into it, until Yahoo's own bar has replaced the fill and the nightly data update has recomputed the ticker's `quant_signals` indicator rows from that day on. A filled SPY day leaves out every ticker's rows from that day on, because relative strength is measured against SPY; they return once Yahoo has replaced it, or it was accepted as final because Yahoo did not within `YAHOO_OUTAGE_REPAIR_WAIT_DAYS` (7) days of the outage, and all rows were recomputed.

### Splits and quote-unit changes
The 10-day label divides two stored closes, and the momentum inputs are ratios of closes, so rows on two price scales give a return that never happened. The nightly data update brings stored rows back onto the history file's scale (`ml.price_scale_repair.rebuild_rescaled_rows()`, rules under `quant_signals` "Price scale" in `assets/db_schema_and_architecture.md`). A look-back value that crossed such a step and cannot be computed again becomes `NULL`, so training drops a row that lacks a required input instead of learning from a false one.

### Key consistency requirement
All data must use `auto_adjust=True` consistently across backfill, training, and inference. Using `auto_adjust=False` during backfill and `auto_adjust=True` during inference causes systematic feature distribution shift after any stock split.

---

## 4. Feature Registry

The model uses **18 features** in four categories (§4.1 to §4.4). The fundamental columns in §4.5 are prepared but are not model inputs. All continuous features receive cross-sectional z-scoring before being passed to the model (see Section 5.2).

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

Based on Jegadeesh & Titman (1993) *"Returns to Buying Winners and Selling Losers: Implications for Stock Market Efficiency"*, Journal of Finance 48(1), pp. 65–91, [doi:10.1111/j.1540-6261.1993.tb04702.x](https://doi.org/10.1111/j.1540-6261.1993.tb04702.x). The reversal over one month is from Jegadeesh (1990) *"Evidence of Predictable Behavior of Security Returns"*, Journal of Finance 45(3), pp. 881–898, [doi:10.1111/j.1540-6261.1990.tb05110.x](https://doi.org/10.1111/j.1540-6261.1990.tb05110.x). Kenneth French's [daily momentum factor](https://mba.tuck.dartmouth.edu/pages/faculty/ken.french/Data_Library/det_mom_factor_daily.html) leaves out the latest month in the same way.

| Feature | Formula | Rationale |
|---|---|---|
| `mom_1m` | `pct_change(21)` | Short-term trend signal |
| `mom_3m` | `pct_change(63)` | Intermediate momentum |
| `mom_6m` | `pct_change(126)` | Medium-term momentum |
| `mom_12m_skip1m` | `close[T-21] / close[T-252] - 1` | 12-1 momentum: the return from 12 months ago to 1 month ago. The most recent month is left out to remove the short-term mean-reversal effect documented by Jegadeesh (1990). Raw 12-month momentum is contaminated by the last month's return which tends to reverse at short horizons |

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

**Computation strategy:** SPY is downloaded once at the start of `run_historical_backfill()` via `_download_spy_benchmark()`. For each ticker, SPY returns are aligned to the ticker's date index via `reindex()`. Date mismatches (UK bank holidays vs US market holidays, or ticker-specific trading halts) produce NaN which are removed by the unified `dropna()`. The function returns `None` gracefully if SPY is unavailable, in which case relative strength columns are stored as NULL and filtered out of training via the SQL `WHERE` clause. During a Yahoo Outage the values rest on SPY closes from Finviz that LSE Data confirms; sessions SPY lacks are stored as NULL and filled once SPY has them.

### 4.5 Fundamental Columns (not model inputs)

`trailing_pe`, `price_to_book`, `profit_margin`, `roe`, `revenue_growth` and `debt_to_equity` are not in `ml.ml_features.FEATURE_COLS`, so neither the classifier nor the quantile models see them (§7).

The training and inference queries join them from `stock_signals`:
```sql
LEFT JOIN stock_signals ss ON qs.ticker = ss.ticker
```

`build_model_features()` winsorizes them to `FUNDAMENTAL_BOUNDS`, fills a missing value with that date's median and z-scores them. A zero or negative `trailing_pe` counts as missing, because a loss-making company is not a cheap one. Their only use is the feature drift check: training saves their statistics and inference compares against them.

While Yahoo Finance's figures of a ticker are missing or over 21 days old, these columns can hold Finviz's figures recalculated to Yahoo's definitions (`assets/figure_definitions.md`). The join has no date, so such a value applies to the ticker's whole history in those drift statistics. The models' predictions do not use it.

---

## 5. Architecture

### 5.0 Module layout

| Module | Scheduled job | Contents |
|---|---|---|
| `ml/ml_features.py` | — (shared) | Model/feature-stats/quantile file paths, `FEATURE_COLS`, `SECTOR_MAP`, fundamental bounds, `cross_sectional_zscore`, fundamental winsorize/impute, `build_model_features`, and the `TRAINING_HISTORY_QUERY` / `INFERENCE_WINDOW_QUERY` SQL |
| `ml/ml_backfill_engine.py` | Historical Data Backfill & Sync | SPY benchmark, target-ticker selection, `run_historical_backfill`, `rebuild_quant_history` |
| `ml/price_scale_repair.py` | Nightly data update (after the daily history download) | `rebuild_rescaled_rows`: stored rows follow the history file's price scale after a split or quote-unit change |
| `ml/ml_calibration.py` | — (shared) | Exchange-rank Beta calibration: `rank_quantile`, `fit_beta`, `apply_beta`, `fit_exchange_calibrators`, `calibrate` and the `ExchangeRankBetaEnsemble` that the training engine persists |
| `ml/ml_training_engine.py` | Global Model Training (Walk-Forward) | `train_global_ml_model` (classifier), `train_quantile_models` (Q10/Q50/Q90); each returns `False` when training did not finish |
| `ml/band_accuracy.py` | Global Model Training (Walk-Forward) | 10-Day Price Range accuracy on the quantile models' test period (§9): `pinball_loss`, `plain_band_width`, `horizon_standard_error`, `measure_band_accuracy`, `log_band_accuracy`, `save_band_accuracy` and `latest_band_accuracy` (table `price_band_accuracy`), `band_accuracy_text` (the inside share in the training notification) |
| `job_process.py` | Global Model Training (Walk-Forward), Tail Risk (VaR) Scan, Quantamental Analysis Engine (universe tail), Data Source Collector, Weekly US Fundamentals, Candidate Returns | `run_child_job(job, **kwargs)` (the web process's supervisor: starts the child, relays its log, memory watchdog, optional hang monitor, one heavy child at a time; returns the entry's result), `run_ml_training_children()` (the classifier child, then the quantile child), `CHILD_JOBS` (the registry of child entry points), `ChildJobFailed` |
| `ml/ml_inference_engine.py` | Daily ML Inference | `update_daily_ml_predictions`, `score_quantile_predictions` |

Classifier training, quantile training, classifier inference and quantile scoring all call `ml.ml_features.build_model_features()` (derived columns, fundamental winsorize/impute, inf-to-NaN, per-date, per-exchange cross-sectional z-scores) and read their rows through the two shared queries, so train and serve cannot drift apart. Training computes its feature statistics from the raw columns the builder leaves in place.

`train_global_ml_model()` is a thin orchestrator over private stage helpers in `ml/ml_training_engine.py`: `_enough_memory_before_load` (RAM gate), `_save_feature_stats`, `_add_label_bars`, `_add_classifier_target`, `_temporal_split` (returns a `_Split` of Train/Calib/Test), `_walk_forward_splits`, `_search_hyperparameters`, `_holdout_pr_auc` and `_refit_production_ensemble`. `_add_label_bars` adds `next_close`, `future_close` and `exit_date` per ticker and leaves them empty where there is no exit or the exit is late (§2). It runs before rows with a missing feature are dropped, so the bars are counted on the ticker's rows as the training query loads them. Rows with empty label columns are dropped after the feature build. `_add_classifier_target` measures its return with `_forward_return` (entry at close[T+1], exit at close[T+`PREDICTION_HORIZON_DAYS`]) and takes the exchange median over the feature-complete rows; the quantile models use `_band_return` (from close[T] to the same exit). `train_quantile_models()` shares three helpers with the classifier: `_memory_gate` (the pre-load and post-load RAM checks, one message format), `_model_frame` (keeps the feature columns as float32 plus `ticker`, `date`, `close_price`, `exchange_group` and the three label columns; quantile training also carries the raw `hist_vol_20` for the accuracy day groups), and `_purged_row_indices` (consecutive date regions, where every region but the last keeps only rows whose label exits before the next region's first date; 60/20/20 for the classifier, 80/20 for the quantile models). Helpers return only what the next stage needs, and the orchestrator deletes the wide frame, the CV folds and the search estimators as soon as each is done with, which keeps the memory profile described under "Training memory".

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

**Critical implementation note:** At inference time, z-scores must be computed across the full population of all tickers on the same date — not just the requested ticker subset. Z-scores and ranks over a batch of 3–10 tickers only compare those tickers with each other, not with the market, so the scores would be meaningless. `update_daily_ml_predictions()` therefore reads EVERY feature-complete `quant_signals` row of EVERY stored ticker in the last `constants.ML_FEATURE_MAX_AGE_TRADING_DAYS` trading days (`db.helpers.ml_fresh_cutoff_date()`, counted by `time_engine.trading_days_since()`, so a weekend or holiday does not age a row), regardless of the `tickers` parameter, and processes them in three steps:

1. **Usable dates:** an exchange's rows of a date are left out when more than half of them rest on filled bars (`daily_bar_fills`), because those are its most traded shares only. Then tickers are counted per date over the whole window, and a date holding fewer than `max(30, 25% of the training median tickers per date)` tickers is dropped by `ml.ml_features.inference_cross_section()`. A handful of tickers on one date is not the market the model was trained on.
2. **Features per date:** winsorizing, imputing and z-scoring run over the full cross-section of each usable date, per exchange.
3. **Scoring:** the whole window cross-section is scored in one batch, because a score is a rank among that date's tickers, and each ticker's newest row on a usable date is stored. A ticker whose newest row sits on a thin date (for example after a weekend Universe Deep Sync Pipeline run that refreshed only index tickers) is scored from its previous usable date.

Each run logs an `Inference cross-section:` line: how many of the tickers in the window have a row on a usable date, the date range, how many have rows only on dates below the coverage threshold, and the ticker count per date. If no date qualifies, inference refuses to score and raises an Error notification (a Warning that names the cause while a Yahoo Outage is open; the scores lapse and return by themselves). When no date holds usable features, every requested ticker counts as unscored, so the lost-score warning is sent and a `stock_signals.ml_confidence` with no fresh score behind it is cleared (see Score freshness). Scoring none of a non-empty requested ticker list is also an Error notification. Stage 4 of the Universe Deep Sync Pipeline reports `ml_inference=FAILED (no ticker scored)` in that case, the run finishes with failures, and the stage is not marked done so a same-day re-run retries it; on success it logs "N of M tickers scored".

**The cross-section is built before scoring.** Daily ML Inference first runs `run_daily_quant_scan(tickers, scan_type='universe_refresh', read_only=True)` over the scored set (`db.helpers.get_ml_inference_tickers()`: the `market_universe` plus every Portfolio and Watchlist ticker, including a Built-in Account holding that has no `market_universe` row; the nightly fetch set when the universe is empty): it recomputes the latest indicator row of every ticker from the Parquet on disk (no Yahoo call, no throttle), so one recent date holds the full cross-section. The nightly Quantamental Analysis Engine's universe history step is what keeps those files current. The refresh is a resumable scan state of its own (`quant_scan_states`, scan type `universe_refresh`), so it runs once per UTC day; a later same-day inference run reuses the rows it wrote. A ticker with no Parquet file, fewer than `QUANT_SCAN_MIN_BARS` (100) bars or a delisted history keeps an old row, which the freshness limit then excludes. A ticker with fewer than `ML_MIN_BARS` (253) bars gets a Quant Scan row (`sma_200` and `week52_pct` stay `NULL` below `WEEK52_MIN_BARS` = 200 bars) but no `mom_12m_skip1m`; inference requires that feature (`INFERENCE_FEATURES_PRESENT`, the same condition as the training query), so such a row never enters the per-exchange cross-section the z-scores are taken over and the ticker is left unscored.

### 5.3 Probability Calibration

The data is split 60/20/20 by date into Train, Calib and Test (`_temporal_split()`). The two classifiers are not calibrated one by one. Their uncalibrated probabilities are averaged, converted to a rank `u = (rank - 0.5) / n` within each date's exchange cross-section (`ml.ml_calibration.rank_quantile()`), and mapped through a per-exchange Beta calibration (`sigmoid(a ln u - b ln(1-u) + c)` with `a, b >= 0`, `ml.ml_calibration.fit_beta()`) fitted on out-of-sample ranks. Those ranks come from the Calib region scored by the Train-fitted models plus the Test region scored by the production refit (about 40% of the dates). A pooled calibrator serves rows of exchanges too small to have their own. The headline PR-AUC uses estimators fitted on Train alone and scored on Test. The production ensemble is refitted on Train + Calib with the same hyperparameters (`_refit_production_ensemble()`), so its calibration data is out of sample (see §6).

**The output is smooth.** A rank is a continuous input and the Beta map is a smooth monotone curve, so scores spread without a plateau of tickers sharing one value. Because a score is a function of the rank within the exchange, each exchange's mean score is about 50 every day, and the LSE-versus-US gap in mean score does not arise.

**What the value measures.** It estimates the chance that the ticker's `PREDICTION_HORIZON_DAYS`-trading-day return beats that date's median return across the tickers on the same exchange. The base rate is 50 by construction, so a score above 50 means the model expects outperformance more often than not and a score below 50 the reverse. It is relative, not an expected return.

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

**Purge by label exit date:** a row's label uses closes up to the ticker's own `PREDICTION_HORIZON_DAYS`-th bar ahead (its exit date; a late exit gives no label, §2). A row stays in a fold's training set only if its exit date is before the first date of the test block. The same rule applies between Train and Calib, between Calib and Test, and at the quantile models' 80/20 boundary. A fixed number of calendar dates does not give this guarantee, because tickers trade on different days (one-market holidays, bars that only some tickers have).

Standard k-fold cross-validation is explicitly avoided because it allows future data to appear in training folds, producing spuriously optimistic evaluation metrics on financial time series.

**Hyperparameter optimisation metric:** `average_precision` (area under the Precision-Recall curve). It scores how well the model ranks positive examples above negative ones across all thresholds, whereas accuracy depends on a single threshold. The random baseline for `average_precision` equals the share of positive examples, about 0.5 with the median label.

---

## 6. Training Data Safeguards

The following safeguards keep the training, backfill and inference paths consistent.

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
Z-scores and ranks over a 3-10 ticker batch only compare those tickers with each other. The inputs and the score then depend on which tickers were requested, not on the market.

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

## 7. Feature Selection

### Included

| Group | Why it is in the model |
|---|---|
| Technical (§4.1) | Momentum oscillator, trend distance, volume, sector and liquidity. Price-based values are divided by the price level, so shares at different prices compare. |
| Momentum (§4.2) | Stocks with strong prior returns over 3 to 12 months tend to keep outperforming (Jegadeesh & Titman, 1993). The 12-month measure skips the latest month, which tends to reverse. |
| Volatility regime (§4.3) | Volatility affects how reliable a momentum signal is: the same move means less in a noisy stock. |
| Relative strength vs SPY (§4.4) | Removes the market's own move, so a stock's own leadership is separated from rising with the tide (Carhart, 1997). |

### Excluded

- **Fundamentals** (§4.5): `stock_signals` holds only the latest snapshot. Joining it to historical rows would give the model facts that were not known on those dates (lookahead bias). A model with them scored no measurably better on PR-AUC.
- **Earnings dates:** yfinance's dates are unreliable for some tickers.

---

## 8. Known Limitations & Assumptions

### 8.1 Data Source
All data sourced from Yahoo Finance via `yfinance`. Known limitations:
- **Dividend yield units:** Yahoo's `dividendYield` is a percent for every listing (2.21 means 2.21%); `helpers.fundamentals_helpers.dividend_yield_fraction()` stores it as a fraction in both writers (`quant/quant_signals.py`, `universe/universe_fundamentals_engine.py`).
- **Mixed-currency valuation ratios:** when `financialCurrency` differs from the quote currency (a US ADR with TWD, EUR or KRW financials), Yahoo's `priceToBook` and `priceToSalesTrailing12Months` mix the two currencies. `helpers.fundamentals_helpers.currency_safe_price_ratios()` rebuilds them from the currency-free identities P/B = trailing P/E x ROE and P/S = trailing P/E x profit margin, and stores NULL for a ratio whose inputs are missing or not positive. A share-class mismatch (Yahoo's `priceToBook` more than `PRICE_TO_BOOK_MISMATCH_FACTOR` away from trailing P/E x ROE, e.g. BRK-B) is rebuilt from trailing P/E x ROE in the same way.
- **Missing fundamentals:** ETFs, futures, and some international stocks have NULL fundamental data. Fundamentals are not model inputs (§4.5).
- **Earnings dates unreliability:** yfinance earnings dates are unreliable for some tickers. Not currently used in ML features.
- **Rate limiting:** The backfill implements `time.sleep(0.5)` between tickers to avoid API rate limiting. Approximately 4–6 hours for a full 350-ticker backfill.

### 8.2 SPY as Universal Benchmark
SPY is used as the benchmark for relative strength calculations for both US and UK stocks. UK stocks are better benchmarked against ISF.L (iShares FTSE 100) or the FTSE All-Share. The approximation introduces a systematic basis for UK names, particularly during UK-specific stress events (Brexit, Gilt crises) when UK and US markets decouple.

### 8.3 No Point-in-Time Fundamentals
`stock_signals` keeps only the latest fundamental snapshot, so the model cannot learn from valuation or quality (§7). `sector_code` also comes from that snapshot, and a sector rarely changes.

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

1. **Ranking quality:** it rewards placing the stocks that beat their median above those that do not, without picking one threshold. A model that gives every stock the same score gets the share of positive examples, about 0.5.

2. **Practical alignment:** In a screener context, you care about precision (of the stocks the model flags, how many actually beat their exchange's median?) and recall (of all stocks that will beat it, how many does the model identify?). AP summarises the precision-recall tradeoff across all confidence thresholds.

3. **Random baseline equals positive prevalence:** For a random classifier, AP equals the fraction of positive examples. With the relative label that fraction is about 0.5, so a random baseline is about 0.5 and any gain above it is a measured edge.

### Secondary Metric: Score Distribution

The distribution of `ml_confidence_score` across the inference universe is monitored at each training run. Key diagnostics:

- **Std near 0:** the calibration is flat, so a ticker's rank does not move its score (check the Beta `a` and `b` values in the training log)
- **Mean near 50:** each exchange's mean score is about 50
- **Spread:** scores take many distinct values with no plateau; many tickers on one value signal a calibration fault

### Interpretation of Confidence Scores

A score is the estimated chance, in percent, that the ticker's `PREDICTION_HORIZON_DAYS`-trading-day return beats the median of its own exchange. Compare it with the base rate of 50: above it the model expects outperformance more often than not, below it underperformance. It is not an expected return (§5.3), and it is context only (see Use of the Score).

### 10-Day Price Range Accuracy

The 10-Day Price Range runs from the Q10 to the Q90 prediction, so 80% of prices 10 trading days later should finish inside it, 10% below and 10% above. Every Global Model Training (Walk-Forward) run checks this on the test period: the newest 20% of dates, predicted by models trained on the older 80% (purged by label exit date, §5.5). The saved models are then fitted on all rows, so the figures describe the training recipe on unseen dates rather than the saved files themselves.

| Measure | Meaning | Target |
|---|---|---|
| Coverage (`inside`) | Share of prices that finished inside the range, edges included | 80% |
| `below_q10` / `above_q90` | Share that finished below the lower end / above the upper end. Two shares show whether the misses lean to one side | 10% each |
| Pinball loss | The error of a quantile prediction. For quantile `q` and `miss = actual - predicted`, the loss is `max(q * miss, (q - 1) * miss)`, so a miss on the side that should be rare costs nine times as much as a miss of the same size on the other side. The stored value is the mean of the Q10 and Q90 losses, in return units (`0.01` = one percentage point of return) | Lower is better; compare only on the same data |

Coverage alone rewards very wide ranges, which are of little use; the pinball loss also charges for width. It is the loss that quantile regression minimises (Koenker, R. and Bassett, G., 1978, "Regression Quantiles", *Econometrica* 46(1)).

Each measure is taken per exchange, first within each date and then averaged over the dates, so every date counts once however many tickers it has. Tickers of an exchange with too few tickers on a date (`constants.ML_EXCHANGE_MIN_TICKERS`, §2) are left out.

**Calm, middle and stressed days:** an average over all days can hide ranges that are too wide in quiet markets and too narrow in turbulent ones. Each exchange's test dates are therefore also split into three equal groups by the exchange's median `hist_vol_20` (20-day historical volatility) on the forecast date. The groups are relative to that exchange's own test period, not fixed volatility levels, and an exchange with fewer than three test dates has only the all-days figures. The volatility used is the one known when the forecast is made: grouping days by the size of the later price move would pick out the outcomes that missed, and show extra misses even for perfect ranges.

**Comparisons:** the same run stores, per exchange and day group, what the models have to beat:

* **Plain volatility range**, with no model: a return of plus and minus `1.28 × hist_vol_20 × sqrt(10/252)` around the close, where 1.28 is the z-value of the 90th percentile. Stored as `plain_inside`, `plain_below`, `plain_above` and `plain_pinball_loss`.
* **Errors of the middle:** the mean absolute error, in return units, of Q50 (`q50_error`), of "no change" (`no_change_error`) and of the exchange's usual return, its median return in the training rows (`usual_return_error`).
* **Standard errors** of Q50's error minus each of the other two (`q50_vs_no_change_se`, `q50_vs_usual_return_se`), for the all-days rows only. The daily outcomes overlap, so the variance is averaged over the 10 non-overlapping sub-series; the value is `NULL` with fewer than 20 dates.

**Live test data:** each training run measures nearly the same dates again, so it cannot settle these comparisons. Daily ML Inference therefore freezes the nightly range of every liquid ticker in `price_range_log` (`ml.predicted_movers_engine.log_liquid_ranges()`).

All figures are written to the `price_band_accuracy` table and the model range's own to the log, the 10-Day Price Range Accuracy page shows the newest run's all-days coverage per exchange, and the training-finished notification gives the inside share per exchange.

**ML Confidence Score test data:** Daily ML Inference copies the scores of liquid New York and London shares (ordinary shares with a median traded value of at least 1 million a day over 20 sessions, at least 15 of them present) into `ml_score_log`, with the model's raw score, the close, the split flag, the largest one-day price move, 12-1 and 1-month momentum, 20-day volatility, ATR %, 120-day volatility and beta, and traded value (`ml.ml_score_log.log_liquid_scores()`). It copies the score each `quant_signals` row holds when it was made in the last 4 days, has a raw score and is not stored yet, whichever run scored it (also the manual trigger, Refresh Values or the Universe Deep Sync Pipeline), so a night whose copy failed is caught up. A score made before that session's close is not copied, so the final score of that date still can be. A stored row is never changed. `ml_score_log_runs` records when the scores were made, whether that was before the market's next open, the model and the code version. The data is for one test per market of whether the score ranks returns once volatility is taken out, made once 200 dates of that market have known results. A date counts when at least 1,000 New York or 100 London shares were scored on time under the current label and features. A warning (**Daily ML Inference — ML Confidence Score Test Gap**) is sent when the newest closed session of a market with counted dates has too few copied scores: scores made but not copied are copied by the next run within 4 days, and a day without scores is lost for the test. The daily history of a logged share that is purged as delisted is kept in `data/delisted_history/`. Until the test, no result is calculated, shown or logged, because an early look makes a lucky result more likely; **Settings → Machine Learning & AI Engine** shows only how many dates are collected.

---

## 10. Operational Notes

### Scheduled Runs
The full pipeline runs via APScheduler:
- **Daily:** Daily ML Inference (`ml_inference_job`): universe indicator refresh from Parquet, then `update_daily_ml_predictions()` and `score_quantile_predictions()`, after the daily quant scan completes
- **Weekly (weekend):** Full `run_historical_backfill()` + `train_global_ml_model()` + `update_daily_ml_predictions()`

### Score freshness

A score is written with `quant_signals.ml_scored_at` (UTC) and a 10-Day Price Range with `quant_signals.quantile_scored_at`. Every reader accepts one only when its stamp is `>= db.helpers.ml_fresh_since()` (the start of the day `ML_FEATURE_MAX_AGE_TRADING_DAYS` trading days back); an older or unstamped value shows as unavailable. That covers the readers that carry the latest non-NULL value forward past a newer row that has none yet (Portfolio/Watchlist rows, Stock Detail, `db.helpers.get_latest_quantile_bands()`, which also drops a ticker that has a newer close than the range's date) and the readers of the latest row's own value (the Dividend Harvest and GARP reports, the AI prompt, the intraday alert metadata, the Market Screener, and the Portfolio/Watchlist and Stock Detail ranges). Nothing is deleted or set to NULL in `quant_signals`, so a score still shows while a newer row waits for tonight's inference. A reconstruction `as_of` a past date does not apply the limit. `stock_signals.ml_confidence`, which has no history, is set to NULL for a requested ticker that was not scored and has no fresh score left.

A requested ticker left unscored is returned by `update_daily_ml_predictions()`. `ml.ml_inference_engine.alert_unscored_holdings()` sorts the Portfolio and Watchlist tickers among them in two: one that has ever had an `ml_scored_at` and has no fresh score is reported in one `ml_inference_stale_features` warning through the notification router (up to 15 names); one that has never had a score (fewer than `ML_MIN_BARS` (253) daily bars, a fund code) is only named in an INFO log line, because it cannot change until its history does. A ticker that had a score and is left unscored means none of its rows in the window is on a date with a usable cross-section; it is warned about once as lost. The warning is sent once per ticker: the ticker is held in `alert_state` (engine `ml_inference_stale_features`), which survives a restart, is kept alive by each run that still finds it unscored, and is cleared when the ticker is scored again or leaves the Portfolio/Watchlist. Unscored tickers outside the Portfolio and Watchlist are not counted or reported. A run that scores none of its requested tickers sends an Error notification, unless every one of them has fewer than `ML_MIN_BARS` stored bars (Refresh Values of a recent listing), which is only an INFO log line. With the same exception, a Daily ML Inference run that gives no ticker a score, scheduled or started by hand, ends with an Error job status, also in the run history.

### Files Generated

| File | Location | Description |
|---|---|---|
| `ml_ensemble.joblib` | `models/` | Serialised `ExchangeRankBetaEnsemble` (Random Forest, XGBoost and the per-exchange Beta calibrators) |
| `quantile_q10.joblib`, `quantile_q50.joblib`, `quantile_q90.joblib` | `models/` | The quantile regressors behind the 10-Day Price Range (Q10, Q90) and the stored-only median (Q50) |
| `feature_stats.json` | `models/` | Training population means and stds per feature, plus the median training universe size (`_meta.train_universe_size`). Plain JSON, not a pickle: it is read on every Home Assistant poll through `ml.ml_features.load_feature_stats()`, and a non-finite moment is stored as `null` and skipped by the drift check. A leftover `feature_stats.joblib` is not read and can be deleted by hand. Until the first Global Model Training run writes the JSON, the coverage thresholds use their fallbacks (30 for inference, 200 for the system check) and the drift check is skipped |
| `*.joblib.sklearn-version` | Beside each persisted estimator | Exact scikit-learn version used to train that artifact; startup queues Global Model Training (Walk-Forward) when it differs from the installed version |

The shared `ml/model_compatibility_engine.py` loader checks the sidecar before unpickling. An artifact without a sidecar is checked by promoting scikit-learn's `InconsistentVersionWarning` to an error; a compatible one receives its sidecar on first load.

### Database Columns Written

| Table | Column | Description |
|---|---|---|
| `quant_signals` | `ml_confidence_score` | Score 0–100. Updated daily by inference |
| `quant_signals` | `price_q10`, `price_q50`, `price_q90`, `quantile_scored_at` | The 10-Day Price Range and the stored-only median. Updated daily by inference |
| `quant_signals` | `ml_raw_score` | The model's own score before calibration, 0-1, written with `ml_confidence_score` |
| `price_range_log` | all columns | Frozen nightly range of every ticker with a median traded value of at least 1 million a day, for the live test (§9). Append-only |
| `ml_score_log` | all columns | Frozen ML Confidence Score, raw score and test inputs of each liquid New York and London share (§9). Append-only |
| `ml_score_log_runs` | all columns | One row per market, date and scoring time: `on_time`, model, code version, label and feature tags, row count (§9) |
| `price_band_accuracy` | all columns | 10-Day Price Range accuracy per exchange and day group (§9), written by each quantile training run |
| `quant_signals` | `mom_1m` through `mom_12m_skip1m`, `atr_pct` | Momentum/volatility features, written by the daily quant scan (`quant/quant_engine.py`) and re-derived over the full 2-year window by the weekly backfill |
| `quant_signals` | `hist_vol_20`, `rel_strength_5d`, `rel_strength_20d` | Written by the daily quant scan (`quant/quant_engine.py`) as well as the weekly backfill, so `score_quantile_predictions()`'s same-date "all features non-null" query succeeds every day (`ml.ml_backfill_engine.download_spy_benchmark()` aligns the cached SPY history to the ticker's dates with a `method='ffill'` reindex). `rel_strength_5d`/`20d` still require SPY data (`None` on failure — `ml.ml_backfill_engine.download_spy_benchmark()`, shared by both the daily scan and the weekly backfill); `hist_vol_20` has no SPY dependency and always populates |

### Use of the Score

The score is shown as a plain percentage, without colours, on the Portfolio, Watchlist, Stock Detail, Market Screener, Dividend Harvest and GARP pages. It casts no vote, sets no tag, and is not a filter, sort field or tie-break in `screen_universe`, `find_candidates` or the GARP report, which is ordered by PEG and then ticker.

The reason: among shares trading at least 1 million a day, the score has not been shown to rank returns better than chance once calm shares are allowed for, and part of it is a ranking of calm shares. That is "not shown", not "without value". Models with a one-month horizon also earn close to nothing after costs since 2004 in a published test: D. Blitz and others (2023), [doi:10.2139/ssrn.4474637](https://doi.org/10.2139/ssrn.4474637). The same paper finds better results for longer horizons. Stock Detail shows the 10-Day Price Range as a low and a high.

`constants.ML_CONFIDENCE_BASE_RATE` (50) is the base rate quoted by the pages, the glossary and the AI prompt. `ML_CONFIDENCE_HIGH` (55) and `ML_CONFIDENCE_LOW` (45) only describe the score spread in the training log.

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

Both the classifier and quantile training read the full eligible history through
`ml.ml_training_engine._load_training_history()`. SQLite results are fetched in
10,000-row batches and concatenated before feature engineering. A column
that is empty in a whole batch is kept numeric, so it does not turn the full
column into the much larger object type. This bounds the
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
call `job_process.run_ml_training_children()`, which runs two children one after the other: the `global_model_training` entry of `CHILD_JOBS` (`train_global_ml_model()`, the classifier) and then the `quantile_model_training` entry (`train_quantile_models()`, the Q10/Q50/Q90 models). Each child is a fresh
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
  classifiers, the Q10/Q50/Q90 quantile models and the per-ticker anomaly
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
* **Quantamental Analysis Engine universe tail.** The scheduled Quantamental Analysis Engine runs its universe tail, the universe price-history download, the fundamentals refresh and the Quant Scan of the universe-history pool, in a child (`update_pipeline_universe`). The tail is CPU-heavy for over an hour, and in the web process it starves request threads. Portfolio/Watchlist data, macro threat and market regime, the nightly tickers' fundamentals drip-feed, the Quant Scan of the nightly tickers, the ETF holdings sync and the HMM / VIX Percentile alerts stay in the web process. The child is started from a thread right after the market regime step, so the drip-feed, the nightly tickers' Quant Scan (which reads the drip-fed dumps), the ETF holdings sync and the success notice with the HMM / VIX Percentile alerts run beside it and finish early, before the later jobs that read those tickers' signals; the child scans only the universe-history pool, which holds no nightly ticker, so it never reads those dumps. The job then waits for the child, and a child failure is reported as the job's error (also logged when a parent-side step failed first). Both draw on Yahoo at once: the 429 cooldown is stored in the database and each process re-reads it every 30 s, while request pacing is per process. The child logs one INFO line per universe-history batch (tickers, download, write and pacing-wait seconds) and a summary with seconds per asset. The child's Yahoo 429 breaker and data-gap alert state are separate from the web process's, and the tail waits behind a running Tail Risk (VaR) Scan or training child.
* **Data Source Collector.** The scheduled and Run Now Data Source Collector runs `run_collector()` in a child (`data_source_collector`), so its threads never hold the web process's GIL. The parent keeps the Active-Jobs marker, the run record, every notification and the chained Data Source Check. The child waits behind a running training, Tail Risk (VaR) Scan or Quantamental Analysis Engine child. A Finviz or LSE Data cooldown is stored in `data_source_state`: the child reads it when it starts and the web process re-reads it every 30 seconds while its breaker is closed, so either process honours a cooldown the other started. A pacing slot and the LSE Data key-refused flag stay in the memory of the process that set them.
* **Weekly US Fundamentals.** The job runs `data_sources.fundamentals_sweep.run_sweep()` in a child (`weekly_us_fundamentals`), because a run takes up to about 75 minutes. The parent keeps the Active-Jobs marker, the run record and the notification.
* **Candidate Returns.** The job runs `risk.candidate_returns_engine.build_candidate_returns()` in a child (`candidate_returns`), because it reads one price file per liquid ticker. The parent keeps the Active-Jobs marker, the run record and the notification.
* **Gate records.** `child_main` flushes the `data_sources.gate` writer queue (call log, cooldown and success records) before any child exits, because the writer is a daemon thread.
* **Result channel.** An entry returns `True`/`False` (success or failure, no result) or a JSON-serialisable value, which counts as success. The child writes it as one line starting with `job_process.CHILD_RESULT_PREFIX`; the supervisor does not relay that line as a log line and `run_child_job()` returns the parsed value (`None` when the entry returned a bool or the line never arrived). The collector's parent rebuilds its notification from the returned counts.
* **Hang monitor.** A `CHILD_JOBS` entry can carry a hang limit. The web process kills a child that logs no line for `constants.CHILD_JOB_SILENCE_KILL_SECONDS` (3600 s), and the run fails with `stopped by the hang monitor`. It measures progress, not runtime, so a longer run on slower hardware does not trip it. Only the Quantamental Analysis Engine universe child, the Data Source Collector child, the Weekly US Fundamentals child and the Candidate Returns child have a limit; Global Model Training and Tail Risk (VaR) Scan have none.
* **Job source.** A child inherits the parent's notification job source, so its status notifications and `data_source_call_log.job_id` carry the job's id.
* A child started by a service stop or restart is killed with the rest of the
  cgroup (`KillMode=control-group`); the web process also kills it if its own
  supervising thread fails.
