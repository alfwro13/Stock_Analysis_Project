# Seasonal Windows

Seasonal Windows measures how often well-known calendar patterns (Santa Claus Rally, Turn-of-the-Month, September Effect and others) have worked on the major benchmark indices, and shows when each one next opens. Every figure is a **historical base rate**: the share of past occurrences in which the window behaved as its name suggests. The feature has no model that predicts the next occurrence.

Surfaces:
- **Seasonal Radar**: a section of the Markets page (`templates/partials/seasonal_radar.html`, `static/js/seasonal_radar.js`; `assets/markets_page.md` §8d).
- **Seasonal Calendar**: a Tools page, `GET /seasonal-calendar` (`templates/seasonal_calendar.html`, `static/js/seasonal_calendar.js`).
- A detail modal shared by both (`templates/partials/seasonal_detail_modal.html`, `static/js/seasonal_detail.js`): year-by-year bars and the cone of past paths.

Code: `markets/seasonality_engine.py` (window definitions, statistics, storage, the weekly run) and `markets/seasonality_reads.py` (read side: live state from the exchange calendar plus stored statistics; it never fetches). Constants are the `SEASONAL_*` block in `constants.py`.

---

## 1. Indices

| Index | Ticker | Windows measured on it |
|---|---|---|
| S&P 500 | `^GSPC` | all windows except the January Effect, the ISA & SIPP Season and Sell in May to St Leger |
| Nasdaq 100 | `^NDX` | all windows except the January Effect, the ISA & SIPP Season and Sell in May to St Leger |
| Russell 2000 | `^RUT` | all windows except the ISA & SIPP Season and Sell in May to St Leger |
| FTSE 100 | `^FTSE` | all windows except the four US-only windows and the January Effect (includes Sell in May to St Leger) |
| FTSE 250 | `^FTMC` | all windows except the four US-only windows (includes Sell in May to St Leger) |
| DAX | `^GDAXI` | all windows except the four US-only windows, the January Effect, the ISA & SIPP Season and Sell in May to St Leger |
| Euro Stoxx 50 | `^STOXX50E` | all windows except the four US-only windows, the January Effect, the ISA & SIPP Season and Sell in May to St Leger |

US-only windows are April Tailwind, Early-July Bounce, Post-Triple-Witching Week and Pre-Election Year. The January Effect is measured only on `^RUT` and `^FTMC`; the ISA & SIPP Season only on `^FTMC` and `^FTSE`; Sell in May to St Leger only on `^FTSE` and `^FTMC` (UK-only). The Seasonal Radar shows each window on the first index of its list: the S&P 500 for every window measured on all indices or only on US indices, the Russell 2000 for the January Effect, the FTSE 250 for the ISA & SIPP Season and the FTSE 100 for Sell in May to St Leger. The Seasonal Calendar shows every index.

Index names and exchanges come from the market ticker registry; sessions come from the exchange calendar (`time_engine.exchange_sessions(exchange, start, end)`, which falls back to Monday to Friday for an unmapped exchange). The read side takes sessions up to January of the third year ahead, so an open or upcoming window is always shown whole; an occurrence that runs past the known sessions is left out.

---

## 2. Window definitions

A window is a span of consecutive trading sessions of the index's own bar dates. Its return is measured from the close before the first window session to the close of the last window session. An occurrence is counted only when every session of the window and the close before it exist in the stored history.

| Window | Direction | Rule | Indices |
|---|---|---|---|
| Santa Claus Rally | bullish | last 5 sessions of December plus the first 2 of January | all |
| Best Six Months | bullish | 1 November to 30 April | all |
| Turn-of-the-Month | bullish | last session of each month plus the first 3 of the next (pooled) | all |
| January Effect | bullish | first 10 sessions of January, small/mid caps minus large caps (`^RUT` minus `^GSPC`, `^FTMC` minus `^FTSE`) | `^RUT`, `^FTMC` |
| ISA & SIPP Season | bullish | 20 February to 15 April | `^FTMC`, `^FTSE` |
| April Tailwind | bullish | 1 to 30 April | US |
| Early-July Bounce | bullish | last 2 sessions of June plus the first 10 of July | US |
| Pre-Holiday Drift | bullish | the 2 sessions before each exchange holiday, a gap of one or two weekdays without a session (pooled) | all |
| September Effect | bearish | 1 to 30 September | all |
| Sell in May | bearish | 1 May to 31 October | all |
| Sell in May to St Leger | bearish | 1 May to St Leger's Day, the UK form of the saying (see below) | `^FTSE`, `^FTMC` |
| October Volatility | volatility | 1 to 28 October; measures volatility, not direction | all |
| Post-Triple-Witching Week | bearish | the 5 sessions after the third Friday of March, June, September and December (pooled) | US |
| February Slump | bearish | 1 February to 28/29 February | all |
| Pre-Election Year | bullish, context only | the calendar year before a US presidential election | US |
| Santa Claus Barometer | barometer | Santa Claus Rally sign against the rest of the new year | all |
| First Five Days | barometer | first 5 sessions of January against the rest of the year | all |
| January Barometer | barometer | January against February to December | all |

The St Leger window ends on the last session on or before St Leger's Day, the Saturday from 10 to 16 September on which Doncaster runs the St Leger; its start matches like a date-range window. On the two UK indices it runs beside Sell in May (1 May to 31 October), and the two windows overlap. Each window added to the tested set shifts every q-value slightly on the next weekly run.

A date-range window matches the first session on or after its start date and the last session on or before its end date; an occurrence is skipped when either end lies more than 7 calendar days from the target (for example a gap in the history).

**Pooled windows** repeat several times a year (Turn-of-the-Month, Pre-Holiday Drift, Post-Triple-Witching Week). Every occurrence counts once in the hit rate, the median and the test, so `instances` is much larger than `years`. Their hit rates are comparable with each other but carry more statistical weight per year than annual windows.

Each window carries a short description of its usual dates and the commonly given reasons for the pattern; they are shown in the detail modal and the Seasonal Calendar's Why column. The reasons are explanations offered in the literature and by practitioners, not tested here.

---

## 3. Statistics

All statistics are computed per (window, index) from the index's daily closes, from 1950 on (`SEASONAL_MIN_START_YEAR`).

**Abnormal return.** For a bullish or bearish window,

```
abnormal log return = window log return − window length in sessions × mean daily log return
                      over up to 1260 sessions before the window
```

The drift lookback is `SEASONAL_DRIFT_SESSIONS` (1260); an occurrence with fewer than `SEASONAL_DRIFT_MIN_SESSIONS` (252) earlier sessions has no drift and is not measured. A bullish window is a **hit** when the abnormal return is above zero, a bearish window when it is below zero. The stored `abnormal_return` is the simple return equivalent (`exp(x) − 1`).

**Special windows.**
- *October Volatility* compares the standard deviation of daily log returns inside the window with that of the 252 sessions before it. `abnormal_return` holds ratio − 1 and a hit is a ratio above 1.
- *January Effect* is the log return of the small/mid cap index minus the log return of its large cap benchmark over the window; `abnormal_return` is that relative return and a hit is above zero. No drift is subtracted.
- *Barometers* store the signal return in `raw_return` and the return from the end of the signal to the end of that year's December in `abnormal_return`. A hit is the same sign for both. The Seasonal Calendar adds, per barometer, how often the rest of the year was up after an up signal and after a down signal, and this year's signal once it has run.

**Summary columns.** `hit_rate` is the mean of hits over all occurrences; `raw_positive_rate` the share of occurrences with a positive raw return; `median_return`, `p25_return`, `p75_return` and `winsorized_mean` (10% winsorised at each end) describe the abnormal return (the signal return for barometers). `long_hit_rate` is the hit rate over the latest 20 years of that row's own occurrences (`SEASONAL_LONG_RATE_YEARS`); `recent_hit_rate` is a recency-weighted hit rate in which a year's weight halves every 3.5 years (`SEASONAL_RECENT_HALF_LIFE_YEARS`).

**Significance.** Each tested window gets a one-sided Wilcoxon signed-rank p-value on the log of `1 + abnormal_return` (greater than zero for bullish and volatility windows, less than zero for bearish windows; at least 6 non-zero values are needed). The p-values of all (window, index) pairs with at least 15 years are converted into Benjamini-Hochberg q-values (`scipy.stats.false_discovery_control`), which controls the false discovery rate across all tested windows and indices.

**Badges.** One badge per row:

| Badge | Rule |
|---|---|
| Too few years | fewer than 15 measured years (`SEASONAL_MIN_YEARS`); the UI shows no hit rate for it |
| Fading | `long_hit_rate` at least 60% and `recent_hit_rate` at least 20 points lower; takes precedence over Significant |
| Significant | q-value below 0.10 (`SEASONAL_FDR_Q`) and the median in the window's direction |
| Not significant | everything else with at least 15 years |
| none | barometers and Pre-Election Year (`info_only`) with at least 15 years: no test and no badge; with fewer they carry Too few years. The Pre-Election Year shows "Context only" in the UI |

**Cone.** For the detail modal, each (window, index) stores the 25th percentile, median and 75th percentile of the cumulative raw return at every session offset of the window (offset 1 is the first window session), kept while at least half of the occurrences reach that offset, plus the median path of the occurrences that did not hit (`failed_median`). The modal overlays the current or latest occurrence, read from the 2-year daily cache, on the cone.

---

## 4. Storage

| Table | Content |
|---|---|
| `seasonal_window_stats` | one row per (window, index): the summary columns, p- and q-value, badge, `computed_at` |
| `seasonal_window_years` | one row per occurrence: dates, year, raw and abnormal return, hit |
| `seasonal_window_paths` | one row per (window, index, session offset): the cone percentiles |

A run replaces each measured index's rows in all three tables in one transaction; an index with no stored history in that run keeps its earlier rows. Column details are in `assets/db_schema_and_architecture.md`.

Long daily history lives in `data/seasonal_history/<ticker>.parquet`, separate from `data/historical/`: the nightly refresh and maintenance pruning never touch it. It is written through `daily_history_writer.write_extended_history()`, the same helper that writes the Strategy Backtester's `data/backtest_history/`, so the cleaning and saved Repair Data corrections are shared. A ticker Yahoo does not answer keeps its stored file.

---

## 5. Scheduled job

Job `seasonality_job`, GUI name **Seasonal Windows** (`SCHEDULING.SEASONALITY`: `ENABLED` default on, `DAYS` default `["sun"]`, `TIME` default `07:30` in the user's local time zone). Settings → Markets & Market Pulse → Seasonal Windows has the switch, day, time and a Run Now button.

Each run downloads `period="max"` daily history for `^GSPC`, `^NDX`, `^RUT`, `^FTSE`, `^FTMC`, `^GDAXI` and `^STOXX50E` in one Yahoo request, then recomputes every window and replaces the stored statistics. The run posts a Success notification, or a Warning when a download failed (stored history is used) or an index has no history at all. In the Workflow Monitor it produces `seasonal_history_parquet` and `seasonal_window_stats` and consumes `yahoo_price_data`; the Markets page (`markets_page_source`) and the Seasonal Calendar (`seasonal_calendar_source`, non-job) consume `seasonal_window_stats`.

---

## 6. Endpoints

All four are session-cookie routes and are not in `api.deps.API_KEY_ROUTES`. Shapes are in `assets/api_reference.md` §24.

| Endpoint | Purpose |
|---|---|
| `GET /api/seasonality/radar` | Windows open today or opening within 20 sessions |
| `GET /api/seasonality/calendar?index=` | Every window and barometer measured on one index |
| `GET /api/seasonality/window/{window_id}?index=` | Detail of one window: year rows, cone, current path |
| `POST /api/seasonality/run` | Queue a Seasonal Windows run |

---

## 7. Seasonal Radar and Calendar behaviour

- The radar lists non-barometer windows that are open today or open within 20 exchange sessions (`SEASONAL_RADAR_HORIZON_SESSIONS`), each on its first index. An open window reads "Day k of n"; an upcoming one reads "Opens in k sessions" with the date. Open windows come first, then by sessions until opening. The countdown counts sessions of the index's exchange, so holidays do not count.
- The hit rate on a card is the stored `hit_rate`, shown unless the row has fewer than 15 years, and is labelled as historical.
- An open window's card also shows the current occurrence's cumulative return through the latest cached close.
- The calendar's index picker lists every index that has a measured window. Its timeline draws every window's dates for the current year; the table shows hit rate, median, years and the verdict badge.

---

## 8. Limits

- **Price indices, no dividends.** The indices are price indices, so dividends are in no return; a window's return is the price change only.
- **Different history lengths.** History starts where Yahoo's history for each index starts, and never before 1950. Yahoo's daily history starts in 1928 for the S&P 500 (measured from 1950), 1984 for the FTSE 100, 1985 for the Nasdaq 100 and FTSE 250, 1987 for the Russell 2000 and DAX, and 2007 for the Euro Stoxx 50, so the later indices have fewer years and noisier hit rates. The years column shows the count, and fewer than 15 years show no hit rate.
- **Pooled windows count per occurrence**, not per year (see §2).
- **Small samples.** An annual window has one occurrence per year, so even the S&P 500 has well under 100 observations per window; a hit rate of 60% over 30 years is weak evidence. The q-value exists to make that visible.
- **Past patterns can fade.** A pattern that was found in old data can be traded away once known; the Fading badge flags a recent drop.
- **Overlapping windows are not independent.** Windows that share days (Best Six Months and the Santa Claus Rally, or Sell in May and Sell in May to St Leger, for example) are tested separately, and the q-value correction does not model that overlap.
- **Historical base rates, not predictions.** The figures say how often a window worked, not whether it will work this time.

---

## 9. MCP Server

Two MCP tools read the stored statistics (`mcp_server/seasonal.py`, shared by both; `assets/mcp_integration.md`). Neither fetches, and both use `markets.seasonality_reads.radar()` and `stored_stats()`.

- `get_calendar` returns the part `seasonal_windows`: windows open today or opening within `days` calendar days, each on its main index as on the Radar, plus a `uk` block with the FTSE 100 or FTSE 250 figures where a US-primary window is also measured there. Each row has `name`, `kind`, `index`, `status`, `start`, `end`, `day`, `sessions`, `sessions_until`, `so_far`, `pooled`, `context_only`, `hit_rate`, `recent_hit_rate`, `median_return`, `years` and `badge`; a Too few years row has no hit rates. Rows are capped, with `truncated`.
- `get_market_regime` returns the same part with only the windows open today.
- The part's `as_of` is when the weekly statistics were computed and its freshness is judged against the Seasonal Windows job; it does not age the rest of the answer. Until the job first succeeds after a deploy, the answer lists "Seasonal Windows" in `pending_features`, unless a run that was due has been missed (the gap is then in `missing`); with the job switched off, the entry says so.
- The skill `investing-principles` holds the one rule for weighing seasonal windows: only Significant counts, never the sole reason for a trade, quote the years, use the holding's own market index (the `uk` block for London tickers).
