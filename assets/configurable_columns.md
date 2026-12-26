# Configurable Columns, Views, Advanced Filter & Sticky Header (Portfolio / Watchlist)

Desktop-only (≥769px). Five related features of the Portfolio (`/portfolio`) and
Watchlist (`/watchlist`) DataTables, covering X-ray/Earnings Volatility columns, named
Views and an Advanced Filter builder:

1. A **Columns** picker (toolbar dropdown) letting the user show/hide columns, from a catalog
   of ~73 optional columns, a few of which the default layout shows (see below).
2. A **Views** picker (toolbar dropdown, same visual style) for saving/applying named column
   presets — a bulk "show exactly these columns" shortcut layered on top of the Columns picker's
   per-column state. Ships with 3 built-in views; the user can add, overwrite, and delete views
   freely.
3. An **Advanced Filter** (modal, opened from a button next to the DataTables length control —
   next to `+ Add Ticker` on Watchlist) for building multi-condition row filters over any column,
   independent of the pre-existing quick-filter dropdowns (Signal/Tags/Score/Sector). See
   "Advanced Filter" below.
4. **Column reordering** by dragging desktop table headers with a mouse. Ticker stays first and visible; touch input and narrow screens cannot initiate a drag.
5. A **sticky table header** that stays pinned under the navbar while scrolling, using the
   page's own scrollbar — no inner table scroll container.

## Column registry — `helpers/table_columns_helpers.py`

Single source of truth for every column on both pages:

- `PORTFOLIO_CORE_COLUMNS` / `WATCHLIST_CORE_COLUMNS` — the original, always-present
  columns, as a `{key, label, pinned}` list. **Must stay in the exact order of the
  hand-authored `<thead>` `<th>` elements in `templates/portfolio.html` /
  `templates/watchlist.html`** — this list only mirrors the template, it doesn't
  generate it (the original columns keep their existing hand-tuned markup: badges,
  `<abbr>` tooltips, conditional styling — deliberately not made generic).
- `OPTIONAL_COLUMNS` — the new catalog, `{key, label, category, pages, fmt}` (plus an optional `requires_config`: a config key that must be truthy for the column to be offered; `helpers.table_columns_helpers.columns_for_page` drops it otherwise) per
  entry. `pages` is `("portfolio", "watchlist")` or a single-page tuple for a
  parity-gap column (e.g. `low_target`/`high_target`/`piotroski_f_score` are
  Portfolio-only — Watchlist already had them as core columns before this feature).
- `all_columns_for_page(page)` — core + optional, in exact DataTables column-index
  order. Passed to the template as `window.PORTFOLIO_COLUMNS`/`WATCHLIST_COLUMNS` so
  `column_picker.js` never hand-counts indices.
- `deferred_column_keys(page, column_prefs)` — the optional columns the saved preferences
  hide (see "Deferred columns (Watchlist)").
- `build_optional_column_cells(row_dict, page, columns=None, deferred=frozenset())` — per-row
  cells `{key, sort, display, css, na_reason, note}` for the page's optional columns
  (or `columns`); a key in `deferred` gets only `{key, deferred}`. Values are
  computed server-side by `_format_value()` from a `fmt`
  type (`pct_from_fraction`, `pct_raw`, `ratio2`, `price`, `price_raw`,
  `money_quote`, `money_reported`, `money_base`, `volume`, `date`, `text`, `bool01`, `int`). `price`/
  `price_raw` reuse `pages.page_helpers._fmt_price()` (GBp-aware); `money_quote`/`money_reported`
  reuse `pages.page_helpers._fmt_currency()` and `volume` reuses `_fmt_volume()`.
  `money_quote` (Market Cap) is in the quote currency's major unit (pounds for a `GBp`
  quote). `money_reported` (Free Cash Flow, Operating Cash Flow) is in the company's
  reporting currency, the row's `reporting_currency` from its `reverse_dcf` row. Optional
  columns of the `price`, `money_quote` and `money_reported` types show $, £ or € for USD, sterling or EUR, the code behind the number for
  any other currency, and the bare number when the currency is not known (for the cash
  flows: a ticker without a `reverse_dcf` row, or one whose row holds no currency).
- The 4 Risk-Based Position Sizing columns (`position_value` "Suggested Purchase", `shares`
  "Suggested Shares", `stop_price` "Sizing Stop Price", `risk_amount` "Loss at Stop") are
  server-filled like the others, by `risk.position_sizing.SizingAccount.add_to_row()`;
  `money_base` formats an amount in `BASE_CURRENCY`. The Portfolio page sizes in the account chosen
  there, so "All Accounts" leaves them empty even with a single Trading account; the Watchlist sizes in
  the Default Account, or the only Trading account when none is chosen, and otherwise leaves them empty. An empty cell carries the reason as `na_reason`, and a
  filled one names the account and the deciding limit in `note`.

**Adding a new optional column:** add one entry to `OPTIONAL_COLUMNS`. If the
source field isn't already in the row dict, add it to the relevant `SELECT` in
`pages.page_data_signal_rows._SIGNAL_COLUMNS` (and `_SIGNAL_JOINS` if it needs a new JOIN) — the one column list and join
block shared by `fetch_portfolio_signal_rows()` and `fetch_watchlist_signal_rows()`, which both `SELECT s.*` from
`stock_signals` restricted to the page's own tickers (one shared batched `WHERE s.ticker IN (...)` helper) and LEFT JOIN `quant_signals q`/`asset_profiles ap`/
`market_universe mu`/`xray_risk_cache xrisk`/
`earnings_volatility ev` — most new fields are a one-line addition to an existing
JOIN's SELECT list, not a new JOIN. A page-only field (Portfolio's `heat_index_tier`, Watchlist's `is_freetrade`) is added
to that function's own `SELECT`/JOIN instead. No template change needed — the
optional-column `<th>`/`<td>` loop is generic. See AGENTS.md's Documentation
Maintenance section — this is a mandatory step whenever new displayable data is
added anywhere in the app, not an optional nice-to-have.

### X-ray / Earnings Volatility columns

Five columns that need their own JOIN:

- `xray_beta` / `xray_annualized_vol` — from `xray_risk_cache`, joined on
  `(ticker, benchmark)` and on `base_currency`, where `benchmark` is pinned to the fixed
  `risk.xray_engine.BENCHMARK_SYMBOL` constant (`"SWDA.L"`) — passed as a bound SQL
  parameter, never hardcoded inline, so the query stays correct if that constant
  ever changes. Refreshed by the always-on nightly X-ray job (Mon–Fri 23:05 by default).
- `xray_dividend_yield` — from `xray_dividend_cache.dividend_yield_pct`, read via a
  correlated `ORDER BY last_updated DESC LIMIT 1` subquery (not a plain JOIN) since
  the table's real key is `(ticker, data_source)` and `data_source` varies per
  holding — the pattern `risk/xray_engine.py` uses
  for Ghostfolio holdings. The cached value is a fraction on the same scale as
  `stock_signals.dividend_yield` (`0.025` = 2.5%), so the column uses
  `fmt: "pct_from_fraction"`. Only populated for Ghostfolio-tracked holdings
  (built-in holdings use the `dividend_yield` column), so it's routinely NULL
  for most Watchlist-only tickers. Only the Ghostfolio sync refreshes the cache, so the column
  (label "Dividend Yield (Ghostfolio)") is offered and the cache read only when `GHOSTFOLIO_ENABLED`
  is on; otherwise the picker and tables leave it out and `_select_signal_rows` selects
  `NULL AS xray_dividend_yield` (MCP `get_watchlist` rows carry null too).
- `earnings_implied_move` — from `earnings_volatility`,
  a plain `ticker`-keyed JOIN. It is **sparse by design**: the weekly scan
  (`risk/earnings_vol_engine.py`, Saturday 10:00) only writes a row for tickers with
  earnings within ~14 days, so most rows are NULL most of the time.
  A stored row only counts while its `next_earnings_date` equals `stock_signals.next_earnings_date`
  and is today (local date) or later (`db.helpers.CURRENT_EARNINGS_VOL_SQL`); otherwise it
  is NULL.

### Reverse DCF columns

Five columns in the `Fundamentals` category, on both pages: `implied_fcf_cagr` ("Implied FCF Growth",
`fmt: "pct_from_fraction"`), `expectation_gap` ("Expectation Gap", signed percentage points, `fmt: "pp_from_fraction"`,
sorted in points), `dcf_verdict` ("DCF Verdict", `fmt: "text"`), `dcf_reading` ("DCF Reading", `fmt: "text"`: the long-term and recent
verdicts combined, set only when both have an Expectation Gap) and `implied_revenue_cagr` ("Implied Revenue Growth",
`fmt: "pct_from_fraction"`, set only when free cash flow is negative). Values come from
`universe.reverse_dcf_engine.get_column_values()`, one batched read of the `reverse_dcf` rows for the page's tickers, merged into each
row dict by `pages.page_data_portfolio.enrich_signal_row()` before `build_optional_column_cells()`. The gap and verdict
are the long-term ones where the ticker has them; otherwise they are the recent-trend ones, and the cell carries a
tooltip saying why there is no long-term view. The gap and verdict cells carry the verdict's colour class. A ticker that is not computed shows `N/A` with the reason as a tooltip.
See the Reverse DCF term in the Glossary.

### Sector-Relative Momentum columns

Four columns in the `Sector-Relative Momentum` category, on both pages, one pair per window:
`sector_rel_mom_63` / `sector_rel_mom_126` (relative return in percentage points, `fmt: "ratio2"`)
and `sector_rel_rank_63` / `sector_rel_rank_126` (1 = strongest in the cohort, `fmt: "int"`).
Values come from `quant.sector_relative_momentum_engine.get_column_values()`, one batched read of the
ticker's `sector_relative_momentum_results` row from the newest run, merged into each row dict by
`pages.page_data_portfolio.enrich_signal_row()` (used by both pages) before `build_optional_column_cells()`.
Only scored rows contribute a value; a ticker that is unavailable (not an equity, no sector, fewer
than 5 comparable peers, ...) shows `N/A`, and the report at `/sector-relative-momentum` states the
reason. See `assets/sector_relative_momentum.md`.

### Stable Shortlist columns

Four columns in the `Stable Shortlist` category, on both pages: `ml_shortlist_member` /
`quant_shortlist_member` (`fmt: "bool01"`, Yes/No) and `ml_shortlist_rank` / `quant_shortlist_rank`
(`fmt: "int"`, 1 = best). Values come from `backtesting.stable_shortlist_engine.get_column_values()`, one
batched read of each list's latest snapshot, merged into each row dict by `pages.page_data_portfolio.enrich_signal_row()`
(used by both pages) before `build_optional_column_cells()`. Rank is the candidate's rank at the
latest snapshot even when it was not selected; a ticker the snapshot did not track (or no snapshot
yet) shows `N/A`. See `assets/stable_shortlist.md`.

## Deferred columns (Watchlist)

`/watchlist` sends the optional columns that the saved preferences hide as empty cells, which
leaves the browser far less HTML to parse. `static/js/deferred_columns.js` fetches their values
from `GET /api/watchlist/columns` the first time the Columns picker, a View or an Advanced Filter
condition needs them; they stay in the table until the page is reloaded.

- Hidden core columns are always sent with their values.
- The Risk-Based Position Sizing columns are deferred like any other hidden column.
- Embedded pages (`?embed=true`) carry every column, because the embed token cannot reach `/api`.
- Portfolio sends all its columns.
- The search box matches only columns whose values are loaded.

While values load, a status line shows above the table. A failed load shows a message with a
**Retry** button, and the column or filter change that needed the values is not applied.
`DeferredColumns.init(opts)` returns `whenReady(keys, action, onFail, isCurrent)`: it runs `action`
at once when every key is loaded, otherwise after the values arrive, and `onFail` when they cannot be
loaded. `isCurrent` returns false once a later choice replaces the change, so its failure message and
Retry are dropped. A View waiting for its columns is replaced by any filter change, column tick or
column drag made meanwhile, and by picking another View.

The route builds its cells with `pages.page_data_portfolio.watchlist_column_cells()`, which shares
the row enrichment and cell builder of `build_watchlist_rows()`, so a fetched cell has the same
content and formatting rules as a cell rendered with the page, with values as of the fetch.

## Views — `DEFAULT_PORTFOLIO_VIEWS` / `DEFAULT_WATCHLIST_VIEWS` + `resolve_views()`

A view is `{"name": str, "columns": [key, ...], "column_order": [key, ...]}`. `columns` lists the keys
that should be visible when applied; everything else (except the pinned Ticker
column) is hidden. Views are defined **per page**, not shared across both, because
several concepts have different core-column keys on each page (e.g. Portfolio's
`change`/`target_price`/`piotroski_f_score` vs. Watchlist's `daily_change`/
`target`/`piotroski`) — a single cross-page view definition would need to special-case
these divergences for no real benefit, so each page gets its own parallel view list
using its own native keys instead.

`resolve_views(config_data, page)` returns the saved `UI_PREFERENCES.{SCOPE}_VIEWS`
list if non-empty (`DEFAULT_CONFIG` supplies the default Views for an install that has
none saved), otherwise falls back to the 3 built-in defaults
(`helpers/table_columns_helpers.py`, ≤24 columns each — kept well under DataTables'
practical usability ceiling for a focused view):

- **Fundamentals & Quality** — valuation ratios, quality/forensic scores, sector,
  market cap.
- **Technical Signals** — RSI/MACD/trend/volatility/momentum/ML confidence.
- **Position Targets** — Target Price, Low/High Target, Stop-Loss, Entry/Exit Zone,
  Suggested Shares/Position Value. This view stands in for a
  "Has Target Set" row filter (see below) — it surfaces that information as a column
  preset instead of a row filter.

Saving/renaming/deleting a view is a **full-list replacement** via
`POST /api/ui-preferences/views` (`{scope, views: [...]}`) — the client always sends
the complete updated list, matching `POST /api/ui-preferences/columns`'s existing
pattern rather than adding separate add/rename/delete endpoints.

**Size limits.** Both endpoints write into `config.json`, which every page reads, so
they refuse oversize input with `422`: at most 20 Views per page, a view name of at most 100
characters (the View name input carries `maxlength="100"`), 50 filter conditions per view, filter
`value`/`value2` of at most 200 characters, and at most 200 keys of at most 64 characters in any
column list. The picker itself sends at most one entry per registry column (about 100 per page),
so the 200-key limit has roughly 2x headroom; a test fails if the registry outgrows it. The
constants are `constants.TABLE_*`.

**Applying a view does not introduce a second visibility engine.** `column_picker.js`'s
`ColumnPicker.applyView(columnKeys, columnOrder)` recomputes the same `hidden_core_columns`/
`shown_optional_columns` state the individual checkboxes already maintain, applies it
column-by-column via the same `table.column(key + ':name').visible()` calls, and saves it
through the same `/api/ui-preferences/columns` endpoint — a view is purely a bulk
shortcut for setting that one piece of state, not a separate persisted "current view"
concept. This is why leaving the Columns picker open after applying a view shows the
now-current (view-derived) checkbox state, and why manually tweaking a checkbox
after applying a view doesn't need any special "detach from view" handling.

On Watchlist, a View is applied only once its columns and the columns its filter uses are loaded;
when several are clicked while values load, the last one clicked is applied.

### No Watchlist target filter

Watchlist has no "Has Target Set" row-filter dropdown. Piotroski/Altman/Beneish/Low
Target/High Target are plain, independently toggleable columns like any other (Watchlist
*core* columns; the default layout hides Low Target and High Target). Showing only tickers with a target
set is deliberately not a built-in filter (explicit product decision): sort/scan
manually, use the Position Targets view, or build an Advanced Filter condition.
`column_picker.js` has no page-specific filter/column override mechanism; do not add
one without a concrete second caller, because a page-specific filter/column interaction
is the exception, not something every page needs.

## Advanced Filter — `static/js/advanced_filter.js`

A per-page modal (`#advFilterModal`) for building multi-condition row filters over any
column — core or optional, regardless of current visibility — on top of the
quick-filter dropdowns (Signal/Tags/Score/Sector), which work independently. Conditions combine with a single global **AND/OR toggle** (`logic`,
shown once ≥2 conditions exist) — not per-pair grouping, which was considered and rejected
as unneeded complexity for this app's use cases. A worked example needing OR: "Low Target
is not empty OR High Target is not empty" lists every ticker with any
Position Target set — impossible to express under AND alone, since a single ticker rarely
has both a low and a high target set simultaneously.

On Watchlist a filter is applied only once the columns its conditions use are loaded. Until then the
filter already in force stays active; for a filter restored on page load that means the table is
unfiltered. A later filter request replaces one that is still loading.

**Column metadata drives the operator set.** Every column (`PORTFOLIO_CORE_COLUMNS` /
`WATCHLIST_CORE_COLUMNS` / `OPTIONAL_COLUMNS`, all from `helpers/table_columns_helpers.py`)
carries a `fmt`, including core columns, although
`build_optional_column_cells()`/`_format_value()` only run over `OPTIONAL_COLUMNS`.
`advanced_filter.js`'s `FMT_FAMILY` map collapses the existing `fmt` vocabulary down to
four operator families:

- **numeric** (`pct_from_fraction`, `pct_raw`, `ratio2`, `int`, `price`, `price_raw`,
  `money_quote`, `money_reported`, `volume`, `client`) — `>`, `≥`, `<`, `≤`, `=`, `≠`, between, is
  empty/not empty.
- **text** (`text`) — contains, does not contain, equals, does not equal, is empty/not
  empty. `trend_50d`/`trend_200d` are deliberately classified `text` rather than
  `bool01` — their cell literally renders `UP`/`DOWN`, so "contains UP" reads far more
  naturally than a generic "is true"/"is false" would for a directional column.
- **date** (`date`) — before, after, on, between, is empty/not empty.
- **bool** (`bool01`, e.g. `kc_entry_signal`/`kc_exit_signal`) — is true / is false only.

**Comparisons read `data-sort`, never the rendered/formatted text.** A cell's display
text is sometimes abbreviated (`_fmt_currency`/`_fmt_volume`) or intentionally rescaled
for readability, which would make "type a number, compare against the number you see" a
different operation per column. Reading `data-sort` sidesteps that — it's already the
same raw value DataTables sorts on — with one normalization: `NUMERIC_SCALE` multiplies
`pct_from_fraction` columns (raw fraction, e.g. `0.03`) by 100 before comparing, so the
user types `3` to mean 3%, matching what `_format_value()` shows on screen. `pct_raw`
columns (already percent-scale at the source, e.g. `ml_conf`) use scale 1. This mirrors
the exact fraction-vs-percent distinction AGENTS.md's "Fundamentals unit conventions"
rule already documents for `roe`/`debt_to_equity` — get it backwards here and a filter
like "VaR (95%) > 3" would silently compare against `0.03` instead of `3`.

**Missing values never satisfy a comparison operator other than is-empty/is-not-empty.**
A cell is "missing" if its trimmed text is one of `N/A`/`-`/`—`/empty (`MISSING_TEXT`) —
covering every placeholder string used across both templates' hand-written `<td>` cells
and `_format_value()`'s own `"N/A"` output. Without this check, a sentinel sort value used
to pin missing rows to the bottom/top of a sort (e.g. `-999`, `9999-12-31`) would silently
satisfy an unrelated numeric/date range filter — a missing RSI (`data-sort="-999"`)
matching `rsi < 70` would be wrong, not just unhelpful.

**Cell lookup uses stable DataTables column names.** Both pages initialize each column's `name` from its registry key. The picker, quick filters and Advanced Filter use `table.column(key + ':name')`, so reordered positions cannot redirect filtering or visibility changes to another column. Score filtering resolves its current index by name before reading DataTables' search data. Live price updates use cell-key/element-ID lookups.

**Persistence has two independent layers, exactly mirroring how Views already treat
column visibility:**

- **Ad hoc** (not tied to a saved view): kept only in `localStorage`
  (`{scope}_adv_filter`, e.g. `portfolio_adv_filter`) — sticky per browser/machine, never
  sent to the server. Restored on page load via `AdvancedFilter.init()`'s own call to
  `applyFilter(loadFromStorage(), false)` (the trailing `false` skips re-writing what was
  just read).
- **Saved with a View**: `TableView.filter` (`api/routes.py`, `Optional[TableFilterSpec]`
  — `{logic: "AND"|"OR", conditions: [TableFilterCondition, ...]}`) travels through the
  exact same `POST /api/ui-preferences/views` full-list replacement `columns` already
  uses — no new endpoint. `model_dump(exclude_none=True)` keeps a filter-less view's
  stored shape free of a stray `"filter": null` key, so views saved without a filter
  round-trip unchanged.

  Applying a view fully replaces the active filter (its `filter` spec, or none) — there is
  no separate "current view" concept to merge against, matching the "Applying a view does
  not introduce a second visibility engine" principle above. Applying a view's filter also
  overwrites the ad hoc `localStorage` value, since (again matching columns) a view is
  just a bulk shortcut for setting the one piece of "current filter" state, not a second
  persisted concept living alongside it.

  **Filter wire format:** the filter is `{logic, conditions}`. `advanced_filter.js`'s
  `normalizeFilterSpec(raw)` also accepts a bare array of conditions (from `localStorage`
  or an already-saved view) and treats it as `{logic: 'AND', conditions: raw}`, since
  `resolve_views()`/`localStorage` reads are never validated against the
  `TableFilterSpec` Pydantic model (that only gates what the client POSTs).

`static/js/column_picker.js`'s `initViewsMenu(picker, opts)` has two optional hooks to
wire this in without column_picker.js knowing anything about filters itself:
`opts.getExtraViewData()` (called on Save Current; its return value is merged into the
saved view object — Advanced Filter passes `{filter: advFilter.getCurrentFilter()}`) and
`opts.onApplyView(view)` (called after a saved view is applied; Advanced Filter calls
`advFilter.applyFilter(view.filter || [])`).

**Active-view indicator and delete confirmation:** the Views dropdown marks
whichever saved view (if any) exactly matches the *current* live state — visible-column
set, full column order and active filter — with a "✓ Active" badge, via `initViewsMenu`'s private
`isViewActive(view)` (column-set equality via `_columnSetsEqual`, filter equality via
`_filtersEqual`, both comparing structurally rather than with `JSON.stringify` so object
key order can't produce a false mismatch). This derives "active" from state comparison on
every render rather than tracking a separate "last-applied view" variable — deliberately
consistent with the no-separate-current-view-concept principle above, and it means the
badge disappears the instant a checkbox/filter edit diverges from every saved view, with
no "detach from view" bookkeeping needed. Recomputed on every `renderMenu()` call
(after apply/save/delete) and additionally on the dropdown's own `show.bs.dropdown` event
(`menuEl.closest('.dropdown')`), since checkbox toggles in the separate Columns dropdown
don't call back into `initViewsMenu` — reopening the Views dropdown is the point the badge
needs to be fresh, not every intervening column-visibility click. Deleting a view asks
`confirm('Delete the view "..."? This cannot be undone.')` first, matching every other
destructive action's `confirm()` pattern elsewhere in the app (e.g.
`static/js/accounts.js`, `static/js/notifications.js`), because a deleted view (columns and any
filter) cannot be restored.

## Front-end — `static/js/column_picker.js`

Shared module (same pattern as `chart_fullscreen.js` for charts), two entry points:

- `ColumnPicker.init(opts)` — wires the Columns dropdown menu (grouped by
  `category`), returns `{isVisible, whenReady, beginView, cancelPendingView, applyView, getCurrentVisibleKeys, getColumnOrder, getDefaultOrder}`.
  The optional `opts.whenReady` (also accepted by `AdvancedFilter.init()`) delays showing a column
  until its values are loaded; without it the change applies at once. The returned `whenReady` is
  what `initViewsMenu` uses, with `beginView()` returning the `isCurrent` check of the View just
  picked. The page passes `cancelPendingView` to `AdvancedFilter.init()` as `opts.onChange`, which runs
  on every filter change.
  `ColumnPicker.resolveVisible(key, allColumns, prefs)` is also exported standalone
  (a pure function, no DOM/table needed) so pages can compute the initial
  `columnDefs` `visible` array *before* `.DataTable()` is even constructed,
  avoiding a flash of all-columns-visible.
- `ColumnPicker.initViewsMenu(picker, opts)` — wires the Views dropdown, given the
  `picker` object `init()` returned. Renders each saved view as a clickable
  name (applies it) + delete button, plus a name input + "Save Current" button
  that upserts (by name) the picker's `getCurrentVisibleKeys()` as a new/updated
  view. `opts.getExtraViewData()`/`opts.onApplyView(view)` (both optional) let a
  caller attach extra state to a saved view and react when one is applied — see
  "Advanced Filter" above for the only current user of these hooks.

## Sticky header

Plain CSS `position: sticky` on `#dataTable thead th/td` (`static/css/styles.css`,
gated `@media (min-width: 769px)`), not the DataTables FixedHeader extension —
neither page has an inner scroll container at desktop widths (the mobile-only
`#dataTable_wrapper { overflow-x: auto }` rule is itself inside a
`max-width: 768px` block), so native `position: sticky` works with the browser's
own scrollbar with no extra JS. `top` is a CSS custom property
(`--sticky-thead-top`), set at runtime by `applyStickyTheadOffset()`
(`static/js/utils.js`) from the navbar's actual rendered height (not hardcoded —
the navbar's height varies slightly, e.g. when the freshness badge wraps),
recomputed on `window.resize`.

## Column order

DataTables ColReorder 1.7.0 is vendored locally alongside DataTables 1.13.7 and loaded only by Portfolio and Watchlist. Its drag feedback styles live in `static/css/styles.css`. The shared picker initializes it with Ticker fixed on the left and moves columns on drop. Dragging requires a viewport of at least 769px, hover and a fine pointer; touch-start handlers are removed, and resizing reevaluates whether dragging is enabled. Saved layouts still restore on mobile, where Responsive controls which cells fit.

The complete order is stored as stable keys, including hidden columns, through the existing column-preferences endpoint in `UI_PREFERENCES.PORTFOLIO_COLUMN_ORDER` / `WATCHLIST_COLUMN_ORDER`. `normalize_column_order()` pins Ticker first, removes unknown/duplicate keys, and appends missing/new columns in registry order. The server supplies the normalized order on page load. Preference writes are serialized so rapid drops cannot overwrite a newer layout with an older request.

Save Current records `column_order` alongside the visible `columns` and Advanced Filter. Applying a View restores all three; older/built-in Views without an order use registry order. The Active indicator compares the full order too. Hiding/showing a column preserves its position. Reordering the live table does not overwrite a named View until Save Current is used with that name.

Operator browser checklist: on both pages drag Price/Score, reload, hide/show a moved column, save a View, change order, apply the View and verify the Active badge. Check sorting, Signal/Tags/Score and Advanced Filter, live Change/Price and the Risk-Based Position Sizing columns. Confirm Ticker cannot move or hide, and neither phone nor touch input starts a drag.
