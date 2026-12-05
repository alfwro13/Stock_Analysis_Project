# FX Drag Analyzer

## Purpose

Decomposes each US stock position's GBP return into two independent components:

- **Equity return (USD):** how much the stock's price moved in dollars
- **FX effect:** how much GBP/USD exchange rate movement added to or subtracted from that return in sterling terms

This separates real stock-level alpha from "currency illusion" — the distortion that arises because GBPUSD rate changes silently inflate or deflate the GBP value of dollar-denominated holdings.

## Engine

**`tools/fx_drag_engine.py`** — on-demand only, no scheduled job.

Key functions:

| Function | Purpose |
|----------|---------|
| `_load_usdgbp_series()` | Loads the cached `USDGBP=X` daily closes (`backtesting.fx_conversion_helpers.cached_fx_close(..., cache_only=True)`); never fetches inline — a missing file requests a coordinated background refresh and the breakdown is unavailable until it lands |
| `compute_fx_breakdown(ticker, period_days)` | Returns equity%, fx%, total_gbp%, ref_date, gbpusd_ref, gbpusd_now for a single ticker; the two FX rates are read with `backtesting.fx_conversion_helpers.fx_level_on()` on the first and last price-bar dates |
| `portfolio_fx_breakdown(period_days)` | Loops over all USD positions in `portfolio.json`, calls `compute_fx_breakdown` for each, appends GBP exposure |
| `_lifetime_buy_stats(ticker)` | Scans every Buy transaction for `ticker` across all built-in accounts and returns `(vwap_buy_usd, weighted_avg_gbpusd_buy, buy_count, earliest_buy)` |
| `portfolio_lifetime_fx_breakdown()` | Lifetime mode: aggregates Buy transactions from `account_transactions` (all accounts), derives per-ticker purchase GBPUSD, computes full decomposition |

`db.account_store.get_accounts()` / `db.account_store.get_transactions(account_id)` are called by the lifetime function to read the built-in ledger — the same source `accounts.accounts_engine.get_combined_holdings()` and `_ledger_for_account()` use, per AGENTS.md rule 14 (Built-in Accounts is the primary portfolio source; Ghostfolio is opt-in only).

## Math

Given a reference date `R` and today `T`:

```
equity_return  = price_T / price_R - 1          (USD price move)
fx_return      = gbpusd_R / gbpusd_T - 1        (positive = USD strengthened = GBP tailwind)
total_gbp_return = (1 + equity_return) × (1 + fx_return) - 1
```

The difference between `total_gbp_return` and `equity_return + fx_return` is the cross-term `equity_return × fx_return`, which is small but non-zero when both components are large.

## Reference-period approach

For YTD / 1Y / 2Y periods, a shared reference date is used rather than the individual purchase date:

| Period | Reference date |
|--------|---------------|
| YTD | First trading day of the current calendar year |
| 1Y | 365 calendar days before today |
| 2Y | 730 calendar days before today |

The reference price is the first `Close` row in the ticker's Parquet file on or after the reference date. The reference and current FX rates are the latest `USDGBP=X` close on or before the first and last of those price-bar dates, at most 3 days old (`backtesting.fx_conversion_helpers.fx_level_on`, the same strict rule the Portfolio Optimizer and Strategy Backtester use); `gbpusd_ref`/`gbpusd_now` are shown as `1 / USDGBP`. When no rate falls inside that window the ticker is omitted rather than shown with a stale or substituted rate.

If no data exists within the period range, `compute_fx_breakdown` returns `None` and the ticker is omitted from the output.

## Lifetime mode

Lifetime mode replaces the shared reference date with the **actual weighted-average GBPUSD rate at which each position was purchased**, derived directly from the built-in account transaction ledger (`account_transactions`, across every account — Trading, Pension, House). No exchange-rate API is required.

### How it works

`db.account_store.get_transactions(account_id)` is called for every account from `db.account_store.get_accounts()`. For each USD position, all `Buy` rows are collected and aggregated:

```
total_usd = Σ (quantity_i × unit_price_i)
total_gbp = Σ (quantity_i × unit_price_i × exchange_rate_i)
total_qty = Σ quantity_i

vwap_buy_usd            = total_usd / total_qty
weighted_avg_gbpusd_buy = total_usd / total_gbp
```

`unit_price` is the USD price paid per share; `exchange_rate` is the trade's own USD→GBP rate (auto-filled from `accounts.accounts_engine.fx_rate_on_date()` when the transaction was entered without one). The ratio `total_usd / total_gbp` recovers the implied GBP/USD rate at the time of the trade — no separate exchange-rate lookup needed.

Then:

```
equity_pct    = (current_price_usd / vwap_buy_usd - 1) × 100
fx_pct        = (weighted_avg_gbpusd_buy / gbpusd_now - 1) × 100
total_gbp_pct = ((1 + equity_pct/100) × (1 + fx_pct/100) - 1) × 100
```

`gbpusd_now` is `1 / USDGBP` on the ticker's last price-bar date (same 3-day limit). The buy-side rate comes from the transactions' stored `exchange_rate`, which `accounts.accounts_engine.fx_rate_on_date()` fills from the same `USDGBP=X` history, so both sides of the comparison share a source.

### Transaction filters

Only `account_transactions` rows matching all of the following are included:
- `txn_type == "Buy"`
- `ticker` matches the position
- `currency == "USD"`

### Approximation

Uses all historical Buy rows. For positions with partial sells, the ledger-derived VWAP may differ slightly from the account's official average-cost (which deducts sold lots via `accounts.accounts_engine._ledger_for_account`). For a buy-and-hold portfolio the difference is zero.

## Data sources

| Data | Source |
|------|--------|
| Stock price history | `data/historical/{ticker}.parquet` (2-year daily OHLCV) |
| USD→GBP history | Cached `USDGBP=X` daily history (`data/historical/USDGBP=X.parquet`, via `data_engine.load_or_fetch_daily_history`) |
| USD position list | `accounts.accounts_engine.get_combined_holdings()` + `stock_signals.currency` column in SQLite |
| Lifetime buy history | `account_transactions` table (all accounts), via `db.account_store.get_accounts()` / `get_transactions()` |

No new data pipeline or scheduled job is required.

## API

`GET /api/fx-drag?period=ytd|1y|2y|lifetime` — returns `{"status": "success", "period": "ytd", "data": [...]}`.

Full schema: see `assets/api_reference.md` → section 20.

## UI surfaces

### `/fx-drag` (Tools page)
Full portfolio-level view: period selector, summary hero cards (total USD exposure, avg equity return, FX effect, avg GBP return), table per position, and a Plotly stacked bar chart (equity vs FX contribution per ticker). **Lifetime** is the default period on page load (`pages.page_routes.fx_drag_page` calls `portfolio_lifetime_fx_breakdown()` server-side); YTD/1Y/2Y are one click away.

### Stock detail page (`/stock/{ticker}`)
A compact inline "FX Breakdown (YTD)" row appended to the "Your Position" box for USD-quoted stocks that have a position. Shows three numbers: Equity (USD) / FX Effect / Total GBP (YTD). Links to `/fx-drag` for the full breakdown.

## Limitations

- **Reference periods are approximations.** YTD / 1Y / 2Y show how the stock and the currency have moved since the reference date, not since the position was opened. Use Lifetime mode for the real purchase-date decomposition.
- **2-year Parquet cap.** The cached `USDGBP=X` history covers ~2 years of daily data. The 2Y period may have sparse or missing data near its boundary, in which case `compute_fx_breakdown` returns `None`.
- **No stale-rate fallback.** A price bar with no `USDGBP=X` close within 3 days before it is omitted (period mode) or skipped (Lifetime mode).
- **USD positions only.** Positions where `stock_signals.currency != 'USD'` are excluded. EUR, GBX, GBP positions have different FX dynamics not covered by this tool.
- **BASE_CURRENCY guard.** If `BASE_CURRENCY` in `config.json` is not `"GBP"`, `portfolio_fx_breakdown` returns an empty list — the analysis is only meaningful for GBP-base investors.

### Cached history only

The analyzer and Stock Detail both read the cached `USDGBP=X` daily history and never wait for Yahoo: a missing or stale file requests a coordinated background refresh and the next load picks it up. Missing usable history returns `None`, leaving the page usable without an FX decomposition. FX conversion cache policy and explicit Refresh behaviour are documented in `system_architecture.md` under Cached Navigation.
