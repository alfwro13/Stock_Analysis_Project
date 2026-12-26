# CSV Activity Import — Required Format

**Import from CSV** on an account tile (Accounts page) or next to **+ Add Transaction** on a Trading
account's detail page opens a dialog with two options, both reading
the same GIA/broker-style (Freetrade) "activity export" CSV:

- **Initial Setup** (`POST /api/accounts/{id}/import-csv`) loads the whole file into an account
  that has no transactions yet. The route answers `409` once the account has any transaction, and
  the dialog offers the option only while the ledger is empty.
- **Import New Transactions** (`POST /api/accounts/{id}/import-csv/preview` and `/apply`) adds a
  later export to an account that already has a ledger (see "Import New Transactions" below).

Both paths share one parser and load the file into one built-in account's transaction
ledger; see `import_csv_activities` / `_map_csv_row` in `accounts/account_csv_import_engine.py`
for the implementation. Neither path depends on the Ghostfolio integration.

## Column matching

A Freetrade activity export, downloaded from the account's Activity page and left unchanged, has
every column below; use it as exported. Columns are matched **by exact header name, not position** — the file's columns can be in
any order. Every column below must be present in the header row (even if blank on a given
row) or the import is rejected up front with a message naming the missing column(s).
Columns not listed here (e.g. `FX Rate`, `Base FX Rate`, `Dividend Ex Date`) are ignored — the
importer never relies on the broker's own FX-rate column (see "Exchange rate derivation"
below).

| Column | Required for |
|---|---|
| `Title` | every row (used as `company_name`, or as a note for Cash/Interest rows) |
| `Type` | every row — one of `TOP_UP`, `DIRECT_DEBIT_ALLOCATED`, `INTEREST_FROM_CASH`, `ORDER`, `DIVIDEND`, `INTERNAL_TRANSFER`, `MONTHLY_STATEMENT`, `TAX_CERTIFICATE` |
| `Timestamp` | every row — `DD/MM/YYYY` or an ISO UTC timestamp (see "Timestamps") |
| `Account Currency` | every row |
| `Total Amount in Account Currency` | `TOP_UP`, `DIRECT_DEBIT_ALLOCATED`, `INTEREST_FROM_CASH`, `DIVIDEND`, `INTERNAL_TRANSFER`, and `ORDER` rows for UK T-Bills (the price paid) |
| `Buy / Sell` | `ORDER` — `BUY` or `SELL` |
| `Ticker` | `ORDER`, `DIVIDEND` |
| `Price per Share in Account Currency` | `ORDER` |
| `Stamp Duty` | `ORDER` |
| `Quantity` | `ORDER` |
| `Instrument Currency` | `ORDER`, `DIVIDEND` |
| `Price per Share` | `ORDER` |
| `FX Fee Amount` | `ORDER` (FX trades only — blank for same-currency trades) |
| `Dividend Eligible Quantity` | `DIVIDEND` |
| `Dividend Amount Per Share` | `DIVIDEND` |
| `Dividend Withheld Tax Amount` | `DIVIDEND` |
| `Dividend Net Distribution Amount` | `DIVIDEND` |
| `Venue` | optional — the listing venue, used to resolve a bare ticker (see "Ticker resolution") |
| `Order ID` | optional — when present it is the stable identity of an `ORDER` row for reconciling |
| `ISIN` | optional for `ORDER`/`DIVIDEND` — captured into the transaction's `isin` field when present, but its absence never blocks an import (no header-presence check, unlike the columns above) |

A row whose `Type` is missing/blank is silently skipped (e.g. trailing blank lines). A row
whose `Type` is `ORDER`/`DIVIDEND` but has no `Ticker` is skipped and reported under
`unresolved_tickers` as `"(no ticker)"`. A row whose `Ticker` (after upper-casing) is not 1-64 characters from
`A-Z`, `0-9` and `^ . = _ -` is skipped with the reason "ticker is not a valid ticker symbol" before any
ticker lookup, because the ticker becomes a file name elsewhere in the app. A row whose `Instrument Currency` (or `Account Currency`) is
not a three-letter code (`GBP`, `USD`, `GBp`, …) is skipped with the reason "currency is not a
3-letter code" before any ticker lookup — the value is stored as the transaction's currency and
shown in the ledger, so free text is never accepted there.

A numeric cell that parses to `inf`, `-inf` or `nan` (or a derived exchange rate or fee that overflows to
infinity) skips the row with the reason "a number in the row is not finite"; an unparseable cell still reads
as `0`. A non-finite value in the ledger would make the account's transaction list and totals fail to
serialise.

## Size limits

The upload is refused with `413` above 2 MB. The file is refused whole (`422`, nothing imported) above 5,000
data rows or 200 different `Ticker` values: each unknown ticker costs up to two live Yahoo lookups, so the
ticker cap bounds the time one import can spend on them. The limits are
`constants.CSV_IMPORT_MAX_BYTES`, `CSV_IMPORT_MAX_ROWS` and `CSV_IMPORT_MAX_TICKERS`.

## Recognised row types

- **`TOP_UP`** → recorded as a `Cash` transaction (a deposit into the account).
- **`INTEREST_FROM_CASH`** → recorded as an `Interest` transaction.
- **`ORDER`** → recorded as `Buy` or `Sell` depending on `Buy / Sell`.
- **`DIVIDEND`** → recorded as `Dividend`.
- **`DIRECT_DEBIT_ALLOCATED`** → recorded as a `Cash` transaction (a deposit).
- **`MONTHLY_STATEMENT`** and **`TAX_CERTIFICATE`** → ignored by both paths (counted in the
  `ignored` total); these rows carry no amount or quantity.
- **`INTERNAL_TRANSFER`** → ignored by Initial Setup (counted in the `ignored` total, never
  imported) — record transfers between your own accounts manually via the **Transfer** action
  instead. Import New Transactions treats internal transfers as described below.
- **`ORDER` rows titled `UK T-Bill DD/MM/YY`** → booked as a UK Treasury Bill through the T-Bill
  engine: face value is `Quantity`, the price paid is `Total Amount in Account Currency`, and the
  maturity date comes from the title. A T-Bill `SELL` row is skipped, because the UK Treasury Bill
  Maturity Sweep posts maturity payouts. An order that costs exactly the payout of an open bill
  maturing within the next 7 days is a rollover: the older bill closes on the new order's date and its
  payout is credited then, so the cash balance does not dip until maturity.

## Timestamps

`Timestamp` accepts `DD/MM/YYYY` or a Freetrade ISO UTC timestamp. An ISO timestamp is converted
to the user's local date (`USER_TIMEZONE`), so a `23:59:59Z` Direct Debit in summer lands on the
next UK day.

## Exchange rate derivation

The broker's own FX-rate column is **not** used — it was found to be quoted in opposite
directions for `ORDER` rows vs `DIVIDEND` rows in a real export, which would silently double
the GBP cost basis of every FX trade if used literally. Instead the exchange rate is derived
per row from columns the CSV already gives in both currencies:

- **`ORDER`**: `exchange_rate = Price per Share in Account Currency ÷ Price per Share`. For a
  same-currency trade these two columns are identical, so this naturally yields `1.0` with no
  special-casing. `Stamp Duty` and `FX Fee Amount` are both reported in Account Currency, so
  they are summed and divided by this same `exchange_rate` before being stored as the
  transaction's `fee` — `add_transaction()`/`_cash_delta()` always expects `fee` in the
  transaction's *native* currency, since it multiplies `fee × exchange_rate` itself.
- **`DIVIDEND`**: `exchange_rate = Total Amount in Account Currency ÷ Dividend Net
  Distribution Amount`. `Dividend Withheld Tax Amount` is already in the instrument's native
  currency (same as `Dividend Amount Per Share`), so it is stored as `fee` unconverted.

### Worked examples

**GBP trade** (FirstGroup, `FGP.L`): Price per Share = Price per Share in Account Currency =
`0.731667` → `exchange_rate = 1.0`. `fee = Stamp Duty`.

**FX trade** (Virgin Galactic, `SPCE`, USD): Price per Share in Account Currency =
`764.27896`, Price per Share = `1044.60` → `exchange_rate ≈ 0.7317`. `Stamp Duty (0.00) + FX
Fee Amount (0.17) = 0.17` GBP → `fee = 0.17 ÷ 0.7317 ≈ 0.232` USD.

**Dividend** (Apple, `AAPL`, USD): Total Amount in Account Currency = `0.04`, Dividend Net
Distribution Amount = `0.05` → `exchange_rate = 0.8`. `fee = Dividend Withheld Tax Amount =
0.01` USD (unconverted).

## LSE pence (GBp) override

Some brokers report LSE trade/dividend prices already converted to GBP (e.g. `4.188` for a
Rolls-Royce buy), but this app's own market-data feed (Yahoo Finance, cached in
`asset_profiles`/`stock_signals`/historical Parquet) always quotes those same tickers in **GBp
pence** (e.g. `418.80`). Only the pence convention matters for later market-value lookups — if
a transaction were stored as GBP when the ticker actually trades in pence, the historical
value chart would multiply Yahoo's pence-quoted price by the wrong factor and inflate the
chart by ~100x (a real incident this importer was built to avoid).

To prevent this, whenever the app's own cached `asset_profiles.currency` for a ticker is
`GBp` but the CSV's `Instrument Currency` says otherwise, the importer overrides the
transaction to `GBp` — scaling `unit_price`/`fee` ×100 and `exchange_rate` ×0.01 so the GBP
cash impact (`quantity × unit_price × exchange_rate`) is numerically unchanged; only the
currency label and scale change, never the amount actually paid or received. This only fires
when the ticker is already known to the app (cache miss = trust the file as written).

## Ticker resolution

Each unique `Ticker` value across `ORDER`/`DIVIDEND` rows is resolved once (cached for the
rest of the import) against the app's own `asset_profiles` cache, falling back to a live
Yahoo Finance lookup. A bare Freetrade ticker is first mapped to its Yahoo symbol in this order:

1. an ISIN already on a ledger row wins, which also follows renamed listings (for example `PHNX`
   to `SDLF`);
2. venue London Stock Exchange or `AQST` → `TICKER.L`;
3. any other venue → the bare ticker;
4. no venue, a non-US ISIN and a known `TICKER.L` → the `.L` ticker.
 If neither resolves it — typically a delisted or mistyped ticker —
**every row for that ticker is skipped**, not imported with a placeholder.

## Split units and rounding dust

Both import paths (Initial Setup and Import New Transactions) check each `Buy`/`Sell` row against
Yahoo's split history (`yahoo_engine.get_unadjusted_history`: daily closes adjusted for splits
only, not for dividends; cached 24 hours).

- **Pre-split file values are restated.** When a split is dated after the trade and the file's price
  divided by Yahoo's split-adjusted close for the trade date is about the split factor (within
  30%), the file holds pre-split units. Quantity is multiplied and price divided by the factor,
  the cost is kept, and the file's quantity and price are written to the transaction's `notes`.
  A file already in post-split units is left as it is. Dividend rows are not restated.
- **Unverifiable rows are kept as in the file and listed as warnings:** no Yahoo split history for
  the ticker, no close near the trade date, or a price that matches neither scale.
- **Rounding dust on a Sell.** After booking, a Sell from the import that misses the held quantity
  by at most 0.000001 shares (multiplied by the split factor when the ticker was restated) is set to
  the held quantity. Proceeds are kept and the original values go to `notes`. A Sell that exceeds
  the held quantity by more is listed as a warning; the ledger counts only the held quantity.

The responses carry `adjusted_rows` (restated rows and dust-adjusted Sells) and `warnings`, each a
list of `{date, ticker, reason}`. The import modal shows both lists, and the success message
reports their counts.

## Skipped-row reporting

Every skipped row (other than `INTERNAL_TRANSFER`/blank rows, which are expected and not
worth reporting) is returned individually in the response's `skipped_rows` list, each entry
giving the row's `date`, `ticker`, and a human-readable `reason` (unresolved ticker, no
ticker in file, a ticker that is not a valid ticker symbol, unparseable date, a currency that is not a 3-letter code, a non-finite number, no exchange rate available for a foreign-currency cash row's date, unrecognized row type, already imported, or a database
error) — enough detail to find the exact row in the source file. If any rows were skipped,
the same detail is also dispatched through `notifications.notification_engine.notify()` so it remains
visible in the in-app Notifications panel after the import modal is closed, rather than only
in the one-off response. The notification quotes each raw date and ticker value and cuts it at
40 characters, so a stray newline or markup in a file cell cannot add lines to the message or
fill it; the Notifications page renders notification text as plain text.

## Re-importing the same file

Every imported row is recorded in `account_import_links` under a stable reference: Freetrade's
own `Order ID` when the row has one, otherwise a hash of its type, timestamp, ticker, ISIN,
amount and quantity plus an occurrence counter, so genuinely repeated rows (several identical
same-day top-ups) stay separate. A row whose reference is already linked to the account is
skipped as "already imported". The import never reads or writes the transaction's
`ghostfolio_ref` column.

## Import New Transactions

Upload a Freetrade export to an account that already has a ledger. The preview groups rows into
**Needs your decision**, **New transactions**, **Match exactly — will be marked reconciled**,
**Cannot be imported** and **In your ledger but not in the file**. A row under **Cannot be imported**
shows the reason, its line number in the file and the identifying cells the file holds for it
(timestamp, total, quantity, ISIN, Order ID), so it can be found in the export. Each row has a checkbox or a
select; **Import Selected** applies the choices. Two sub-options set the scope:

- **New transactions only** offers only rows with no ledger counterpart.
- **Import and reconcile** also shows matches and near matches.

### Reconcile rules

- A file row **matches** a ledger row when kind, instrument (ticker or ISIN), date and GBP cash
  amount (within £0.02 or 0.2%) agree. `Buy`/`Sell` also compare quantity; T-Bills compare the
  maturity date. A match is marked reconciled and nothing is changed.
- A ledger row within 5 days of a file row that differs in any value is shown under **Needs your
  decision** with the choices **Keep mine, mark reconciled**, **Replace with Freetrade values**
  and **Skip**. For a T-Bill, Replace books the file's bill first (new `TBILL-` ticker) and then deletes the stored one with its maturity payout; any payout already due is posted again on the corrected maturity date, or on the newer order's date when the bill was rolled over.
- `INTERNAL_TRANSFER` rows match the ledger's `Transfer` legs. The file reports every transfer as a
  positive amount, so the direction comes from the title: "Internal Transfer to …" is money leaving
  the account (compared as a negative amount), "Internal Transfer from …" money arriving. A transfer
  with no counterpart imports only as a `Cash` deposit or withdrawal and is unticked by default.
- Ledger rows inside the file's date range that nothing matched are listed under **In your ledger
  but not in the file**, including Cash Reconciliation adjustments (tagged **Adjustment**; they are
  never matched, since a Freetrade export has no such rows). Each has a **Delete** checkbox, unticked
  by default; **Import Selected** asks for confirmation before deleting. A T-Bill is deleted with its
  maturity payout, and a `Transfer` together with its leg in the other account. Only rows that are
  still unmatched when the import runs are deleted.
- When the account already has transactions and at least 90% of the file's rows (new plus near
  matches, at least 5 rows) have no exact counterpart, the preview warns that the file may belong to
  another account, and **Import Selected** stays disabled until the warning is acknowledged; the
  apply endpoint refuses such a file unless `confirm_unrelated` is set.
- In **New transactions only** mode, only rows with no ledger counterpart are offered.

### Remembered links

Each import or reconcile is recorded in `account_import_links` (`status` `imported` or
`reconciled`), keyed by `source_ref`: `ft:order:<Order ID>` when the file has an Order ID,
otherwise `ft:` plus a SHA-1 of the row's identifying cells. A later reconcile shows linked rows
as already reconciled. A link is removed with its transaction when the transaction is deleted.

The apply response reports `imported`, `reconciled`, `replaced`, `failed[]`, `new_tickers[]` and
`tbills_imported`. Preview and apply share the 2 MB upload cap and are rate limited to
10/minute; `decisions` holds at most `CSV_IMPORT_MAX_ROWS` entries.
