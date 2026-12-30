# 10-Day Price Range

The 10-Day Price Range is where the price of a share should finish 10 trading days ahead in about 8 of
10 cases. It runs from `price_q10` (Low) to `price_q90` (High), two XGBoost quantile regression
predictions written nightly into `quant_signals`. A second, linked page, **10-Day Price Range
Accuracy**, shows how often prices finished inside it.

The range shows **risk, not direction**:

- The middle is not a forecast, and neither end is a stop, a support level or a target.
- Both ends describe the closing price on the last day only. The price passes an end on the way more
  often than it finishes beyond it.
- The page is no ranking. Neither the middle nor the width of the range has shown any use as a
  forecast, and plain volatility says as much about the size of a move.

Page routes: `GET /predicted-movers` (price ranges), `GET /predicted-movers/accuracy`
(linked from the range page; the range page is linked from the Reports hub, `/reports`)
Engine: `ml/predicted_movers_engine.py` (ranges, logging, live accuracy), `ml/band_accuracy.py` (training test)
Scheduler job: none of its own. It uses `ml_inference_job` and `ml_training_job`
DB tables: `predicted_movers_history`, `price_band_accuracy`, `price_range_log`

---

## 1. No scheduled job of its own

The range page is an **on-demand live SELECT** over `quant_signals.price_q10`/`price_q90`, written by
`ml.ml_inference_engine.score_quantile_predictions()` (called from `run_ml_inference()` /
`ml_inference_job`), so there is no scan to trigger.

The accuracy writes (logging today's range and resolving past ranges whose 10 trading days have
passed) run inside `run_ml_inference()`, right after `score_quantile_predictions()`:

```python
score_quantile_predictions(tickers)
from ml.predicted_movers_engine import backfill_actual_outcomes, log_liquid_ranges, log_predictions
resolved = backfill_actual_outcomes()
logged = log_predictions()
liquid = log_liquid_ranges(scoring_started)
```

Logging must happen in the same run as scoring: `quant_signals.price_q10`/`price_q90` are overwritten
in place with no history kept, so a range that is not logged into `predicted_movers_history` before the
next run is lost.

`log_liquid_ranges()` copies the ranges of **every liquid ticker**, not only your own, into
`price_range_log`. It exists for one test, made once enough dates are stored: whether a plain volatility
range, or the stored median, does better than the models. Your own tickers alone are too few to tell. No
page, API route or MCP tool reads the table.

In the Workflow Monitor, `ml_inference_job`'s `JOB_GRAPH` entry `produces` `predicted_movers_history` and
`price_range_log`,
`ml_training_job` produces `price_band_accuracy`, and the pages' read side is the
`predicted_movers_leaderboard_source` `non_job` entry, labelled **10-Day Price Range**.

## 2. Scope: Portfolio and Watchlist

- **Portfolio**: held tickers, `db.helpers.get_portfolio_tickers()`
  (`accounts.accounts_engine.get_combined_holdings()`, ignored tickers filtered out).
- **Watchlist**: Watchlist tickers you do **not** hold, `db.helpers.get_watchlist_only_tickers()`.
  A ticker that is both held and watched appears under Portfolio only.

`predicted_movers_history` holds Portfolio and Watchlist tickers only. Each row carries the `scope` its
ticker belonged to **when the row was logged**, so a ticker moved between lists keeps its earlier ranges
in the list they were made for. Rows of tickers in neither list carry no scope and are not shown on the
accuracy page.

## 3. The price ranges

`get_price_ranges(scope)`:

1. Resolve the scope's tickers.
2. Read each ticker's newest `quant_signals` row with a range scored inside the
   `db.helpers.ml_fresh_since()` window (`quantile_scored_at`), through
   `db.helpers.get_latest_quantile_bands()`. A ticker with a newer close than its range is absent until
   it is scored again.
3. Leave out tickers whose price history looks like an unadjusted reverse split
   (`db.helpers.get_split_suspect_tickers()`): the range is predicted from momentum values the jump makes
   meaningless. They are not logged either.
4. Add the current price (`accounts.accounts_engine.current_price_map()`, shown only) and company name.
5. Order alphabetically by ticker.

The table shows Ticker, Company, Current Price, Close Used, Low (Q10), High (Q90), 20-Day Volatility
(`hist_vol_20`, scaled to a year) and Date. Nothing is stored; each request reads the columns again.

## 4. The stored median (Q50)

A third model, Q50 (the median), is trained with the other two (`models/quantile_q50.joblib`). Its
prediction is kept inside the Q10 to Q90 range and stored in `quant_signals.price_q50` and
`predicted_movers_history.price_q50`, and for liquid tickers in `price_range_log`. It is **not shown or sent anywhere**: it is recorded so that it can
first be tested against "no change" and the exchange's usual return (section 6).

## 5. Live record

`predicted_movers_history` has one row per (ticker, predicted_date):

| Column | Meaning |
|---|---|
| `predicted_date` | The `quant_signals.date` the range was scored on |
| `predicted_ts` | When the row was logged (UTC) |
| `close_price` | `quant_signals.close_price`, the close the range was calculated from |
| `price_q10` / `price_q50` / `price_q90` | The range and the median, copied at logging time |
| `hist_vol_20` | 20-day volatility at logging time |
| `target_date` | 10 trading days after `predicted_date` |
| `actual_price` / `actual_date` | First `quant_signals` close on or after `target_date`, once resolved, on the price scale of `close_price` |
| `scope` | `portfolio` or `watchlist` |
| `within_band_correct` | `NULL` until resolved; `1`/`0`: did the price finish inside `[price_q10, price_q90]`? |
| `direction_correct` | Unused |

**`target_date`** comes from `utils.trading_days_forward()`, a Monday-to-Friday calendar with no
exchange holidays. The lookup of the first close on or after it corrects for the few days of slack.

**Logging** (`log_predictions()`): `INSERT OR IGNORE` on `UNIQUE(ticker, predicted_date)`, so a second
run on the same day changes nothing.

**Resolving** (`backfill_actual_outcomes()`): every run scans the whole unresolved set
(`actual_price IS NULL AND target_date <= today`), so a missed run strands nothing.

**Price scale.** A split or a quote unit change moves a ticker's stored daily closes to another scale.
When the stored close of `predicted_date` is 1.08 times (`RANGE_SCALE_CHANGE_RATIO`) or more above or
below `close_price`, `actual_price` is `close_price` times the move of the stored closes from
`predicted_date` to `actual_date` (`helpers.price_history_helpers.outcome_on_logged_scale()`). A row stays
pending while its ticker looks like an unadjusted reverse split, or when the stored closes needed for this
are missing.

**Summary** (`get_accuracy_summary(scope)`):

- `goals`: 80% inside, 10% below, 10% above.
- `live`: per market, the shares of resolved ranges that finished inside, below and above. The share is
  taken within each date and then averaged over the dates, so each date counts once. It also gives
  checked and pending counts, the first and last date, `dates` and `independent_periods`. Ranges logged
  from the current models and from models with another forecast target (logged before the
  `momentum_12_1_and_band_horizon` data migration) are listed apart as `current` and `earlier`.
- `training`: per market, the newest training run's test period (section 6).
- `by_ticker`: counts only (checked, inside, below, above, pending). One ticker has too few independent
  outcomes for a percentage.

**Independent periods** are `dates // 10`. Ranges made on neighbouring days cover almost the same 10
trading days, so they are not separate tests. Below about 20 periods, chance alone can move the shares by
several points.

A range is checked about 10 trading days after it is logged, so a ticker shows only pending ranges until
then.

## 6. Training test

Each Global Model Training (Walk-Forward) run tests the models on the newest 20% of dates and stores the
result in `price_band_accuracy`, for the whole market per exchange. The accuracy page shows the newest
run's all-days rows. Beside the range itself, the table stores a plain volatility range with no model and
the errors of Q50, "no change" and the exchange's usual return. See
`assets/ML_MODEL_DOCUMENTATION.md` §9.

## 7. Company names

Company names are not stored on either table. `GET /api/predicted-movers/ranges` and
`GET /api/predicted-movers/accuracy` join them in at read time via `db.helpers.get_company_names()`.

## 8. Limits

- The live record is not fed back into training.
- No alerting: the pages are for looking things up, not a condition-severity alert engine, so they do not
  use the `alert_state` dedup and cooldown model.
