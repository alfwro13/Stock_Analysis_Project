# Fundamental figures: definitions

What each fundamental column of `stock_signals` means, and how a figure from another source is turned into the same figure. Code: `data_sources/fundamentals.py` (`resolve_fundamentals()`), `data_sources/yahoo_equivalents.py` (`to_yahoo_definitions()`), `data_sources/fundamentals_sweep.py` (Weekly US Fundamentals).

## 1. Rules

* **Yahoo Finance is the reference.** A column means what Yahoo's field means. Another source's figure is stored only where Yahoo gives none.
* **A new source gets, before it is used:** its row in section 3, the calculation that turns its inputs into Yahoo's definition, and a test of that calculation. A difference from Yahoo is explained and recalculated from the source's own inputs, not assumed to be the same figure because it has the same name.
* **Missing is `NULL`,** never 0. Each filled value carries the source's name (`stock_signals` provenance; Stock Detail shows a "Finviz" badge).
* **A stock Yahoo is not asked for gets no valuation or quality figures,** whatever Finviz stores for it; the five single fields of the table below can still come from a current Finviz quote page. The two quality reports and `get_market_report` say how many stocks they cover. A Portfolio or Watchlist ticker with a current Finviz quote page counts as asked.

### When Finviz fills a column (US listings, while Finviz is on)

| Case | What is filled | From | Recalculated |
|---|---|---|---|
| Yahoo's data is current, but a single figure is blank | `beta`, `ex_dividend_date`, `analyst_rating`, `short_interest`, `expense_ratio` | the current Finviz quote page | no |
| Yahoo's profit margin is 0 (Yahoo gives 0 where losses are many times the revenue) | `profit_margin` | the current Finviz quote page | no |
| Yahoo's data is missing altogether or over 21 days old | all the columns above and the valuation and quality figures of section 3 | the current quote page (Portfolio and Watchlist, and in a Yahoo Outage also index members and the most traded shares), else the Weekly US Fundamentals row, at most 15 days old | yes (section 2) |

A single blank among current Yahoo figures other than the five fields stays blank: it is usually Yahoo's own judgement that the ratio means nothing (a very small equity, a bank's leverage).

UK listings take only a blank `ex_dividend_date` from LSE Data's dividend history.

## 2. How Finviz's figures are recalculated

Inputs are the Finviz figures and, for the companies Weekly US Fundamentals reads them for, up to eight quarters of the income statement and balance sheet (USD; statements at most 15 days old).

**Same-quarter pair.** The weekly run stores Yahoo's figures of the same days beside Finviz's. A pair is usable when both sources are on the same accounts: the company reports in USD, and book value per share agrees within 3% and net income within 5% (whichever of the two can be worked out). The newest usable pair of the last 8 paired rows counts.

**Recalculated or plain.** For debt to equity, ROE, profit margin, revenue growth and P/E, the version that lay closer to Yahoo's figure in the usable pair is taken. Where that cannot be measured, debt to equity, ROE and a lender's profit margin are recalculated, and revenue growth and P/E are Finviz's own.

**Leases are added as an amount.** Finviz's statements do not show leases. The amount is Yahoo's total debt minus Finviz's debt at the quarter of Yahoo's last stored figures (USD reporters only). Where it is not zero, debt to equity is always recalculated with it.

**Lenders without a bank split.** A Financial Services company whose bank revenue cannot be worked out (no interest and non-interest lines, fewer than four consecutive quarters, no consolidated net income, or no statement of the last 15 days) gets one revenue factor from the usable pair: Yahoo's revenue divided by Finviz's sales (market cap / P/S). Profit margin and P/S are divided by it when it lies between 0.2 and 2.0. Without a usable pair or a factor in that range, both stay blank.

**A figure Yahoo left blank stays blank.** Where the usable pair shows no Yahoo value for profit margin, ROE, debt to equity, P/B, P/S or current ratio, Finviz's is not stored.

**Foreign reporting currency.** When a company reports in another currency than it is quoted in, P/B is rebuilt as P/E x ROE and P/S as P/E x profit margin, for Yahoo's and Finviz's figures alike.

## 3. The columns

Units: a *fraction* is 0.15 for 15%. "Quote currency" is the listing's major unit for market cap (pounds for a London share) and its quoted unit for prices (pence where quoted in pence). "Gap" is Finviz's plain figure against Yahoo's, median difference, measured on about 140 US companies unless stated.

| Column | Meaning and formula | Period | Unit | Zero, negative, empty | Yahoo field | Finviz input, recalculation, gap |
|---|---|---|---|---|---|---|
| `trailing_pe` | share price / trailing earnings per share. Yahoo's trailing EPS = last fiscal year + this year to date - the same part of last year, each part net income / average diluted shares | last 12 months | ratio | empty for funds and for a loss | `trailingPE` (`trailingEps`) | `P/E`, which rests on four quarterly EPS added up. Recalculated: price / EPS by Yahoo's formula, from net income and diluted EPS of the statements (not when a quarter's EPS is under 5 cents, where rounding distorts the share count); only where it lay closer in the usable pair and the four newest quarterly EPS still add up to Finviz's own EPS. Gap 0.1%; larger where the share count or the sign of earnings changed (18 of 122 companies over 3%) |
| `forward_pe` | share price / analysts' expected EPS | next fiscal year | ratio | empty without an estimate | `forwardPE` | `Forward P/E`, as it is; another analyst panel. Gap 0.4% |
| `peter_lynch_peg` | the app's own: P/E (forward, else trailing) / (earnings growth % + dividend yield %) | latest | ratio | empty without a positive P/E, or growth not between 0 and 100% | computed with `earningsGrowth` | never Finviz's `PEG` (another definition, gap 91%); empty without Yahoo's growth |
| `price_to_book` | share price / book value per share | latest quarter | ratio | negative with negative equity | `priceToBook` | `P/B`, as it is. Gap 0.05% |
| `price_to_sales` | market cap / revenue; a lender's revenue is net of interest cost and loan loss provisions | last 12 months | ratio | empty without revenue | `priceToSalesTrailing12Months` | `P/S`. Lenders: market cap / recalculated bank revenue, or the revenue factor. Gap 0.08% outside finance |
| `market_cap` | share price x shares outstanding | latest | quote currency | empty when unknown | `marketCap` | `Market Cap`, as it is. Gap 0.0% |
| `free_cash_flow` | operating cash flow - capital spending | last 12 months | reporting currency | negative when cash is used; empty when above a smaller operating cash flow (contradictory) | `freeCashflow` | not filled (Finviz's is about 1.2 times Yahoo's, gap 28%) |
| `operating_cash_flow` | cash from operations | last 12 months | reporting currency | negative when cash is used | `operatingCashflow` | not filled |
| `profit_margin` | net income / revenue; for a lender, consolidated net income / revenue net of interest cost and loan loss provisions | last 12 months | fraction | negative for a loss; Yahoo's 0 means not published | `profitMargins` | `Profit Margin`, as it is outside lenders (gap 0.05%). Lenders: consolidated net income / (net interest income after loan loss provision + non-interest income), four quarters |
| `roe` | consolidated net income / average of total equity (with minority interest) at the quarter's end and a year earlier | last 12 months | fraction | negative for a loss; empty without positive equity | `returnOnEquity` | `ROE`. Recalculated from the statements by the same formula. Gap 0.05% at the median, large for single companies (20.1% against 14.1%) |
| `revenue_growth` | latest quarter's revenue against the same quarter a year earlier | one quarter | fraction | negative when revenue fell | `revenueGrowth` | `Sales Q/Q`, as it is (gap 0.1%; Finviz turns foreign figures into USD first). Lenders: growth of the recalculated bank revenue where it lay closer |
| `debt_to_equity` | total debt, leases included / total equity, minority interest included, x 100 | latest quarter | percent scale (84.3 = 0.843 times) | 0 without debt; empty without positive equity | `debtToEquity` | `Debt/Eq` x 100. Recalculated: (short-term + long-term debt + leases as above) / total equity x 100. Gap 1.1% at the median, 13.5% at the 90th percentile; lenders 7.7% and 48% |
| `current_ratio` | current assets / current liabilities | latest quarter | ratio | empty for banks and insurers (no such split) | `currentRatio` | `Current Ratio`, as it is. Gap 0.16%; software companies 6 to 8% higher at Yahoo |
| `expense_ratio` | a fund's yearly fee | current | fraction (stored from Yahoo's percent) | empty for shares | `netExpenseRatio` | `Expense`, as it is. Matches for most funds |
| `dividend_yield` | yearly dividend / price | forward | fraction (stored from Yahoo's percent) | 0 when none is declared | `dividendYield` | `Dividend Est.` yield (analysts' estimate), as it is. Gap 4.5% |
| `ex_dividend_date` | the latest declared ex-dividend date | date | ISO date | empty without a dividend | `exDividendDate` | `Dividend Ex-Date`, ignored when over a year old. 91% exact |
| `target_price` | analysts' mean price target | current | quote currency | empty without coverage | `targetMeanPrice` | `Target Price`, as it is; another panel. Gap 1.0% |
| `analyst_rating` | analysts' recommendation as a word | current | `STRONG_BUY`, `BUY`, `HOLD`, `UNDERPERFORM`, `SELL`, `NONE` | `NONE` without coverage | `recommendationKey` | `Recom`, mean on the 1 to 5 scale, turned into the word with bounds 1.5, 2.5, 3.5, 4.5. Gap of the mean 3.8% |
| `short_interest` | shares sold short / float | latest settlement | fraction | empty when unknown | `shortPercentOfFloat` | `Short Float`, as it is (another settlement date). Gap 3.1% |
| `institutional_ownership` | share held by institutions | latest filing | fraction | empty when unknown | `heldPercentInstitutions` | `Inst Own`, as it is. Gap 1.4% |
| `beta` | price sensitivity to the market | about 5 years | ratio | negative when it moves against the market | `beta` | `Beta`, as it is. Gap 1.9% |
| `fifty_two_week_low`, `fifty_two_week_high` | lowest and highest price of the last year; Yahoo's is replaced by the daily bars' figure when it lies 1.5 times or more outside them | 52 weeks | quote unit | empty when unknown | `fiftyTwoWeekLow`, `fiftyTwoWeekHigh` | `52W Low`, `52W High` (the weekly screener gives the price's distance from each). Gap 0.0% |

Fund-only columns `ytd_return`, `total_assets` and `nav_price` come from Yahoo only.

## 4. Open gaps

Recalculated figures against Yahoo's, on the companies tested:

| Figure | Gap left |
|---|---|
| debt to equity | none where minority interest was the only cause (3 companies). Without the lease amount 11% and 25% low (2 companies). One company shows no debt at all at Finviz and 1.1 billion USD at Yahoo |
| ROE | none for 3 companies, 0.5 points for a fourth |
| lenders' revenue and P/S | 0 to 2.4% (5 banks) |
| lenders' profit margin | up to 0.7 points (5 banks) |
| lenders' quarterly revenue growth | up to 5.5 points (5 banks) |
| trailing P/E | 0 to 3% on 3 companies recalculated. Not explained for 3 companies (from 3% to a different sign) |
| revenue growth outside lenders | a few companies differ widely (14 points in one case); cause not confirmed |
| profit margin outside lenders | 2 companies differ, cause unknown |

Finviz as it is against Yahoo's figures for lenders without the recalculation or factor (15 companies): profit margin 38% at the median and 53% at the 90th percentile, sales 51% and 100%. Foreign reporters are hardly measured (4 companies).

## 5. Not defined here yet

Prices and daily bars, dividends (amounts and history), financial statements, analyst figures beyond the target price and rating, and earnings dates and estimates have no written definition in this file.
