# Definitions of every figure from an outside source

What each figure the app takes from Yahoo Finance, Finviz or LSE Data means, and how a figure of another source becomes the same figure. The facts the code uses (names, units, source fields, recorded gaps, tolerances) are in `data_sources/definitions.py`; `tests/data_sources/test_definitions.py` holds this file equal to it. The calculations are in `data_sources/yahoo_equivalents.py` (fundamentals), `data_sources/splice.py` (daily bars) and `data_sources/futures.py`.

## 1. Rules

* **One name, one meaning.** A figure has one name, unit and period, whichever source it comes from.
* **Yahoo Finance is the reference.** A figure means what Yahoo's field means, also where another source is asked first. Another source's figure is used as it is, converted (moved onto Yahoo's basis), recalculated (rebuilt from the source's own inputs), or never.
* **A new source or figure gets, before it is used:** its entry in `data_sources/definitions.py`, its row here, the calculation that turns its inputs into the defined figure with a test, and the measured gap to Yahoo. A difference is explained and recalculated, not assumed away because the names match.
* **Missing is `NULL`,** never 0. Each filled value carries the source's name (Stock Detail shows a badge).
* **A stock Yahoo is not asked for gets no valuation or quality figures,** whatever Finviz stores for it; the five single fields of the table below can still come from a current Finviz quote page. The two quality reports and `get_market_report` say how many stocks they cover. A Portfolio or Watchlist ticker with a current Finviz quote page counts as asked.

News, sentiment, macro calendar releases and Finviz's performance of whole sectors and industries are not figures with a second source and have no entry.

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

## 3. The figures

Units: a *fraction* is 0.15 for 15%; *percent* is 15 for 15%; *percent scale* is a ratio x 100. *Quote unit* is the unit the price is quoted in (pence for most London shares), *quote currency* the major unit (pounds), *reporting currency* the currency of the company's accounts. *Currency stored with it* means that each row names its currency. Each source column gives the source's own field and how it is used.

### 3.1 Fundamental columns of `stock_signals`

| Key | Name | Meaning and formula | Unit | Period | Zero, negative, empty | Yahoo | Finviz | LSE Data |
|---|---|---|---|---|---|---|---|---|
| `trailing_pe` | Trailing P/E | share price / earnings per share of the last 12 months (`trailing_eps`) | ratio | last 12 months | empty for funds and for a loss | `trailingPE`; as it is | `P/E`; recalculated | `pe_ratio`; never |
| `forward_pe` | Forward P/E | share price / analysts' expected earnings per share | ratio | next fiscal year | empty without an estimate | `forwardPE`; as it is | `Forward P/E`; as it is | - |
| `peter_lynch_peg` | Peter Lynch PEG | the app's own: P/E (forward, else trailing) / (earnings growth % + dividend yield %); Yahoo's field is one input | ratio | latest | empty without a positive P/E, or growth not between 0 and 100% | `earningsGrowth`; as it is | `PEG`; never | - |
| `price_to_book` | Price/Book | share price / book value per share | ratio | latest quarter | negative with negative equity | `priceToBook`; as it is | `P/B`; as it is | - |
| `price_to_sales` | Price/Sales | market cap / revenue; a lender's revenue is net of interest cost and loan loss provisions | ratio | last 12 months | empty without revenue | `priceToSalesTrailing12Months`; as it is | `P/S`; recalculated | - |
| `market_cap` | Market Cap | share price x shares outstanding | quote currency | latest | empty when unknown | `marketCap`; as it is | `Market Cap`; as it is | `market_cap`; never |
| `free_cash_flow` | Free Cash Flow | operating cash flow - capital spending, from Yahoo's cash flow statement of the last 12 months (section 5) | reporting currency | last 12 months | negative when cash is used; empty for lenders, and when the statement of a property company, a utility or a company without a sector leaves out capital spending | `Free Cash Flow`; as it is | `P/FCF`; never | - |
| `operating_cash_flow` | Operating Cash Flow | cash from operations | reporting currency | last 12 months | negative when cash is used | `operatingCashflow`; as it is | - | - |
| `profit_margin` | Profit Margin | net income to common shareholders / revenue; for a lender, revenue net of interest cost and loan loss provisions | fraction | last 12 months | negative for a loss; Yahoo's 0 means not published | `profitMargins`; as it is | `Profit Margin`; recalculated | - |
| `roe` | ROE | net income including minority interest / average of total equity (minority interest included) at the quarter's end and a year earlier | fraction | last 12 months | negative for a loss; empty without positive equity | `returnOnEquity`; as it is | `ROE`; recalculated | - |
| `revenue_growth` | Revenue Growth | latest quarter's revenue against the same quarter a year earlier | fraction | one quarter against a year earlier | negative when revenue fell | `revenueGrowth`; as it is | `Sales Q/Q`; recalculated | - |
| `debt_to_equity` | Debt/Equity | total debt, leases included / total equity, minority interest included, x 100: 84.3 means debt of 0.843 times equity | percent scale | latest quarter | 0 without debt; empty without positive equity | `debtToEquity`; as it is | `Debt/Eq`; recalculated | - |
| `current_ratio` | Current Ratio | current assets / current liabilities | ratio | latest quarter | empty for banks and insurers (no such split) | `currentRatio`; as it is | `Current Ratio`; as it is | - |
| `expense_ratio` | Expense Ratio | a fund's yearly fee as a share of its assets | fraction | a year | empty for shares | `netExpenseRatio`; as it is | `Expense`; as it is | - |
| `dividend_yield` | Dividend Yield | yearly dividend / price | fraction | forward | 0 when none is declared | `dividendYield`; as it is | `Dividend Est. Yield`; as it is | `dividend_yield`; never |
| `ex_dividend_date` | Ex-Dividend Date | the latest declared ex-dividend date | ISO date | latest | empty without a dividend | `exDividendDate`; as it is | `Dividend Ex-Date`; as it is | `ex_date`; as it is |
| `target_price` | Target Price | analysts' mean price target | quote unit | latest | empty without coverage | `targetMeanPrice`; as it is | `Target Price`; as it is | - |
| `analyst_rating` | Analyst Rating | analysts' recommendation as a word: `STRONG_BUY`, `BUY`, `HOLD`, `UNDERPERFORM`, `SELL` | text | latest | `NONE` without coverage | `recommendationKey`; as it is | `Recom`; as it is | - |
| `recommendation_mean` | Analyst Rating Mean | mean of the analysts' recommendations | 1 (strong buy) to 5 (sell) | latest | empty without coverage | `recommendationMean`; as it is | `Recom`; as it is | - |
| `short_interest` | Short Interest | shares sold short / freely traded shares (float), not all shares | fraction | latest settlement | empty when unknown | `shortPercentOfFloat`; as it is | `Short Float`; as it is | - |
| `institutional_ownership` | Institutional Ownership | share of the company held by institutions | fraction | latest filing | empty when unknown | `heldPercentInstitutions`; as it is | `Inst Own`; as it is | - |
| `beta` | Beta | how strongly the price moves with the market | ratio | about 5 years | negative when it moves against the market | `beta`; as it is | `Beta`; as it is | - |
| `fifty_two_week_low` | 52-Week Low | lowest price of the last year; the daily bars' figure where Yahoo's lies 1.5 times or more outside them | quote unit | 52 weeks | empty when unknown | `fiftyTwoWeekLow`; as it is | `52W Low`; as it is | - |
| `fifty_two_week_high` | 52-Week High | highest price of the last year; same check | quote unit | 52 weeks | empty when unknown | `fiftyTwoWeekHigh`; as it is | `52W High`; as it is | - |
| `ytd_return` | YTD Return | a fund's return since 1 January | percent | since 1 January | empty for shares | `ytdReturn`; as it is | `Perf YTD`; never | - |
| `total_assets` | Total Assets (fund) | assets of the fund, all share classes | quote currency | latest | empty for shares | `totalAssets`; as it is | `AUM`; never | - |
| `nav_price` | NAV Price | net asset value of one fund unit | quote unit | latest | empty for shares | `navPrice`; as it is | - | - |

Finviz's `Recom` is a mean on the 1 to 5 scale; it becomes the rating word with the bounds 1.5, 2.5, 3.5 and 4.5. `expense_ratio` and `dividend_yield` are stored as fractions, where Yahoo gives percent. LSE Data fills only a blank `ex_dividend_date` of a UK listing. `recommendation_mean` is not stored in `stock_signals`: the Data Source Check reads it from Yahoo's file. Where Yahoo's price/book lies more than 20 times off P/E x ROE, its book value belongs to another share class and P/B is rebuilt as P/E x ROE.

### 3.2 Other figures of Yahoo's company file

| Key | Name | Meaning and formula | Unit | Period | Zero, negative, empty | Yahoo | Finviz | LSE Data |
|---|---|---|---|---|---|---|---|---|
| `trailing_eps` | EPS (TTM) | last fiscal year + this year to date - the same part of last year, each part net income / average diluted shares | quote currency | last 12 months | negative for a loss | `trailingEps`; as it is | `EPS (ttm)`; recalculated | - |
| `forward_eps` | EPS (Fwd) | analysts' expected earnings per share | quote currency | next fiscal year | empty without an estimate | `forwardEps`; as it is | - | - |
| `earnings_growth` | Earnings Growth | latest quarter's earnings against the same quarter a year earlier | fraction | one quarter against a year earlier | empty when either quarter is a loss | `earningsGrowth`; as it is | `EPS Q/Q`; never | - |
| `stock_compensation` | Stock-Based Compensation | pay given in shares, which operating cash flow does not count as a cost: free cash flow is higher by this amount | reporting currency | last 12 months | empty when the statement has no such line | `Stock Based Compensation`; as it is | - | - |
| `total_debt` | Total Debt | short-term and long-term debt, leases included | reporting currency | latest quarter | 0 without debt | `totalDebt`; as it is | - | - |
| `total_cash` | Total Cash | cash and short-term investments | reporting currency | latest quarter | empty when unknown | `totalCash`; as it is | - | - |
| `roa` | ROA | operating income after tax at a flat rate of about 37.5% / average total assets; not net income / assets (section 5) | fraction | last 12 months | negative for an operating loss | `returnOnAssets`; as it is | `ROA`; never | - |
| `quick_ratio` | Quick Ratio | cash, short-term investments and receivables / current liabilities | ratio | latest quarter | empty for banks and insurers | `quickRatio`; as it is | `Quick Ratio`; never | - |
| `insider_ownership` | Insider Ownership | share of the company held by insiders | fraction | latest filing | empty when unknown | `heldPercentInsiders`; as it is | `Insider Own`; never | - |
| `payout_ratio` | Payout Ratio | dividends / earnings | fraction | last 12 months | 0 when none is paid | `payoutRatio`; as it is | `Payout`; never | - |
| `average_volume` | Avg. Volume | mean number of shares traded a day | shares | 3 months | empty when unknown | `averageVolume`; as it is | - | - |
| `full_time_employees` | Employees | full-time staff | count | latest | empty when unknown | `fullTimeEmployees`; as it is | - | - |

Shown on Stock Detail and over MCP, and read from Yahoo's file only. Finviz's EPS is used inside the P/E recalculation and is not shown.

### 3.3 Company profile

| Key | Name | Meaning and formula | Unit | Period | Zero, negative, empty | Yahoo | Finviz | LSE Data |
|---|---|---|---|---|---|---|---|---|
| `sector` | Sector | one of Yahoo's 11 sectors; a fund's category for a fund, `Commodities` for an exchange-traded commodity LSE Data fills | text | latest | empty when no source knows it | `sector`; as it is | `Sector`; as it is | `sector`; as it is |
| `industry` | Industry | the company's line of business | text | latest | empty when no source knows it | `industry`; as it is | `Industry`; as it is | `industry`; as it is |
| `country` | Country | country of the head office | text | latest | empty when no source knows it | `country`; as it is | `Country`; as it is | `country`; as it is |

Another source is asked only for a share whose profile Yahoo leaves blank: LSE Data first, then Finviz for a US share. Sector and country names are turned into Yahoo's, and so are the industry names of LSE Data that are known to differ; any other industry name stays the source's own.

### 3.4 Prices, currencies, futures and yields

| Key | Name | Meaning and formula | Unit | Period | Zero, negative, empty | Yahoo | Finviz | LSE Data |
|---|---|---|---|---|---|---|---|---|
| `live_price` | Live price | last price of the regular session | quote unit | regular session | empty without a quote | `regularMarketPrice`; as it is | `Price`; as it is | `websocket price`; as it is |
| `day_change_pct` | Day change | price against the previous close | percent | against the previous close | 0 when unchanged | `regularMarketChangePercent`; as it is | `Change`; as it is | - |
| `extended_price` | Pre-Market / After Hours price | last price before the open or after the close, kept apart from the regular price | quote unit | extended hours | empty outside those hours | `preMarketPrice, postMarketPrice`; as it is | - | - |
| `price` | Daily close | closing price, adjusted for splits and dividends in the stored history | quote unit | session | no bar on a day without trading | `Close`; as it is | `Price`; converted | `close`; converted |
| `volume` | Volume | shares traded in the session | shares | session | 0 when nothing traded | `Volume`; as it is | `volume`; converted | `volume`; converted |
| `fx_rate` | Exchange rate | units of the base currency for one unit of the currency | base currency per unit | latest | empty when no source answers | `{CCY}{BASE}=X`; as it is | `Price`; never | `preview price, direct or crossed`; as it is |
| `future_price` | Futures price | price of Yahoo's contract month | contract unit | latest | empty without a quote | `regularMarketPrice of =F`; as it is | `last`; converted | - |
| `yield_10y` | 10-year government bond yield | yearly return of a 10-year government bond | percent | latest | can be negative | `^TNX`; as it is | - | `bond_yields close`; as it is |

* **Live price.** The LSE Data stream comes first for the tickers it covers while it is connected; otherwise Yahoo, then Finviz for US listings Yahoo did not answer.
* **Daily close and volume.** Another source only fills the sessions after Yahoo's newest bar. Its close is not adjusted for dividends, so it is converted onto the basis of Yahoo's stored bars, and a dividend inside the gap scales the earlier bars. A source that does not line up with Yahoo's recent bars is not used. LSE Data's US bars include extended hours and are never used.
* **Exchange rate.** LSE Data gives the pair directly or through a third currency. Finviz rounds its currency prices too coarsely for conversions and is never used for them; it can stand in for a currency pair's quote on Market Pulse.
* **Futures price.** Finviz follows another contract month for some futures. Its price is multiplied by the ratio of the two previous closes, which puts it on Yahoo's contract; the change in percent is the same either way. Where no ratio can be measured, Finviz's own price is used, except for the Nikkei future, whose two contracts are settled in different currencies.
* **10-year yield.** For the UK the Financial Times and the Bank of England come first; LSE Data's closes are used after them.

### 3.5 Dividends and splits

| Key | Name | Meaning and formula | Unit | Period | Zero, negative, empty | Yahoo | Finviz | LSE Data |
|---|---|---|---|---|---|---|---|---|
| `dividend` | Dividend per share | cash dividend per share before tax, on the ex-dividend date | quote unit | ex-date | 0 on other days | `Dividends`; as it is | `chartEvents dividends`; as it is | `factors amount`; as it is |
| `stock_split` | Stock split | new shares for each old one: 2 for a 2-for-1 split | new shares per old | ex-date | 0 on other days | `Stock Splits`; as it is | - | `factors splits volume_factor`; as it is |

Amounts are in the unit the share is quoted in: pence for a London share quoted in pence. A source that gives pounds for such a share is a factor of 100 off (section 5).

### 3.6 Earnings reports

| Key | Name | Meaning and formula | Unit | Period | Zero, negative, empty | Yahoo | Finviz | LSE Data |
|---|---|---|---|---|---|---|---|---|
| `next_earnings_date` | Next Earnings | the first upcoming report date | ISO date | next report | Yahoo's last report date when none is upcoming; empty without either | `earningsTimestamp`; as it is | `earnings calendar`; as it is | `earnings_calendar date`; as it is |
| `eps_act` | EPS actual | reported earnings per share, on the basis analysts use (one-off items often left out) | currency stored with it | reported quarter | negative for a loss | `epsActual`; as it is | `epsActual`; as it is | `eps_actual`; as it is |
| `eps_est` | EPS estimate | analysts' mean estimate before the report | currency stored with it | reported quarter | empty without coverage | `epsEstimate`; as it is | `epsEstimate`; as it is | `eps_estimated`; as it is |
| `eps_surprise` | EPS surprise | (actual - estimate) / size of the estimate | fraction | reported quarter | empty without an estimate | `epsActual, epsEstimate`; recalculated | `epsActual, epsEstimate`; recalculated | `eps_actual, eps_estimated`; recalculated |
| `rev_act` | Revenue actual | reported revenue of the quarter | currency stored with it | reported quarter | empty when unknown | - | `salesActual`; as it is | `revenue_actual`; as it is |
| `rev_est` | Revenue estimate | analysts' mean revenue estimate before the report | currency stored with it | reported quarter | empty without coverage | `revenueEstimate`; as it is | `salesEstimate`; as it is | `revenue_estimated`; as it is |

Finviz comes first for the next report date of US shares, because its calendar is read every day for the whole market; Yahoo comes first elsewhere. Actual and estimate are always taken from the same source, since each source has its own view of one-off items. EPS surprise is worked out by the app. Yahoo names the currency of each figure, LSE Data's are in the reporting currency, and Finviz's are stored as US dollars. Yahoo gives a revenue estimate for the coming quarters only, and no actual revenue.

### 3.7 Analysts and insiders

| Key | Name | Meaning and formula | Unit | Period | Zero, negative, empty | Yahoo | Finviz | LSE Data |
|---|---|---|---|---|---|---|---|---|
| `analyst_action` | Analyst action | one firm's upgrade, downgrade, new or repeated rating | text | action date | - | `upgrades_downgrades`; as it is | `ratings table`; as it is | - |
| `action_price_target` | Price target of an action | the price target that came with the action | quote unit | action date | empty outside US listings: for a London share Yahoo gives the US receipt's target in dollars | `currentPriceTarget`; as it is | `ratings table Price`; as it is | - |
| `analyst_rating_counts` | Analyst ratings | number of analysts for each recommendation | count | latest | empty without coverage | `recommendationTrend`; as it is | - | - |
| `eps_estimates` | EPS estimates | reported and expected earnings per share of each quarter | currency stored with it | each quarter | empty without coverage | `earningsTrend, earningsHistory`; as it is | - | - |
| `insider_shares` | Insider trade shares | shares traded by a director, officer or large holder; a company's purchases of its own shares are left out | shares | trade date | - | `Shares`; as it is | `#Shares`; as it is | - |
| `insider_price` | Insider trade price | price per share of the trade | US dollars | trade date | empty when not published | `Text`; as it is | `Cost`; as it is | - |
| `insider_value` | Insider trade value | shares x price | US dollars | trade date | empty when not published | `Value`; as it is | `Value ($)`; as it is | - |

Finviz comes first for a US ticker while its stored quote page is current, otherwise Yahoo. One source answers for a ticker; trades and actions of two sources are never mixed. Yahoo gives London insider trades in US dollars; about 1% are in pounds with nothing that marks them.

### 3.8 Options

| Key | Name | Meaning and formula | Unit | Period | Zero, negative, empty | Yahoo | Finviz | LSE Data |
|---|---|---|---|---|---|---|---|---|
| `option_price` | Option price | bid, ask and last price of a contract, for one share | quote unit | per share of the contract | 0 without a bid or a trade | `bid, ask, lastPrice`; as it is | `bidPrice, askPrice, lastClose`; as it is | - |
| `option_volume` | Options Volume | contracts traded | contracts | session | 0 when nothing traded | `volume`; as it is | `lastVolume`; as it is | - |
| `implied_volatility` | Implied volatility | yearly volatility that the option's price implies | fraction | latest | empty when it cannot be worked out | `impliedVolatility`; as it is | `iv`; as it is | - |

Finviz is asked for US listings when Yahoo has no chain or an incomplete one. It is the only source of Greeks, which the Options Sandbox reads from it also where the prices are Yahoo's.

### 3.9 Annual statements

| Key | Name | Meaning and formula | Unit | Period | Zero, negative, empty | Yahoo | Finviz | LSE Data |
|---|---|---|---|---|---|---|---|---|
| `Total Assets` | Total Assets | everything the company owns | reporting currency | fiscal year | - | `Total Assets`; as it is | - | `totalAssets`; as it is |
| `Current Assets` | Current Assets | assets due within a year | reporting currency | fiscal year | empty for banks and insurers | `Current Assets`; as it is | - | `totalCurrentAssets`; as it is |
| `Current Liabilities` | Current Liabilities | debts due within a year | reporting currency | fiscal year | empty for banks and insurers | `Current Liabilities`; as it is | - | `totalCurrentLiabilities`; as it is |
| `Total Liabilities Net Minority Interest` | Total Liabilities Net Minority Interest | all liabilities, minority interest left out | reporting currency | fiscal year | - | `Total Liabilities Net Minority Interest`; as it is | - | `totalLiabilities`; as it is |
| `Common Stock Equity` | Common Stock Equity | equity of the common shareholders | reporting currency | fiscal year | - | `Common Stock Equity`; as it is | - | `totalStockholdersEquity`; as it is |
| `Retained Earnings` | Retained Earnings | profits kept since the company was founded | reporting currency | fiscal year | negative after large losses | `Retained Earnings`; as it is | - | `retainedEarnings`; as it is |
| `Long Term Debt` | Long Term Debt | borrowings due after a year, leases left out | reporting currency | fiscal year | - | `Long Term Debt`; as it is | - | `longTermDebt`; as it is |
| `Receivables` | Receivables | money customers and others owe | reporting currency | fiscal year | - | `Receivables`; as it is | - | `netReceivables`; as it is |
| `Net PPE` | Net PPE | property, plant and equipment after depreciation, leased assets included | reporting currency | fiscal year | - | `Net PPE`; as it is | - | `propertyPlantEquipmentNet`; as it is |
| `Ordinary Shares Number` | Ordinary Shares Number | shares outstanding at the year's end | shares | fiscal year | - | `Ordinary Shares Number`; as it is | - | `weightedAverageShsOut`; as it is |
| `Total Revenue` | Total Revenue | revenue of the year | reporting currency | fiscal year | - | `Total Revenue`; as it is | - | `revenue`; as it is |
| `Gross Profit` | Gross Profit | revenue - cost of revenue | reporting currency | fiscal year | empty for banks and insurers | `Gross Profit`; as it is | - | `grossProfit`; as it is |
| `Net Income` | Net Income | profit after tax of the shareholders | reporting currency | fiscal year | negative for a loss | `Net Income`; as it is | - | `netIncome`; as it is |
| `EBIT` | EBIT | profit before interest and tax | reporting currency | fiscal year | negative for a loss | `EBIT`; as it is | - | `ebit`; as it is |
| `Operating Income` | Operating Income | revenue - operating costs, one-off items left out | reporting currency | fiscal year | negative for a loss | `Operating Income`; as it is | - | `operatingIncome`; as it is |
| `Selling General And Administration` | Selling General And Administration | selling, general and administrative costs | reporting currency | fiscal year | - | `Selling General And Administration`; as it is | - | `sellingGeneralAndAdministrativeExpenses`; as it is |
| `Operating Cash Flow` | Operating Cash Flow | cash from operations | reporting currency | fiscal year | negative when cash is used | `Operating Cash Flow`; as it is | - | `operatingCashFlow`; as it is |
| `Free Cash Flow` | Free Cash Flow | operating cash flow - capital spending | reporting currency | fiscal year | negative when cash is used | `Free Cash Flow`; as it is | - | `freeCashFlow`; as it is |
| `Capital Expenditure` | Capital Expenditure | cash spent on property and equipment | reporting currency | fiscal year | negative number | `Capital Expenditure`; as it is | - | `capitalExpenditure`; as it is |
| `Depreciation And Amortization` | Depreciation And Amortization | the year's write-down of assets | reporting currency | fiscal year | - | `Depreciation And Amortization`; as it is | - | `depreciationAndAmortization`; as it is |

The key is Yahoo's line label. The Forensic scores take a company's statements from one source as a whole: LSE Data's only where Yahoo has no annual statements, and never for financial companies. The long-term view of the Reverse DCF reads LSE Data's free cash flow and revenue for Portfolio and Watchlist companies also where Yahoo has statements. LSE Data writes 0 for a line it does not have; the app reads that as missing. Revenue that Yahoo leaves out is rebuilt from Yahoo's own lines (gross profit + cost of revenue, else operating revenue), else taken from LSE Data for the same fiscal year, outside finance and only in the same reporting currency.

## 4. Recorded gaps

### 4.1 Finviz and LSE Data against Yahoo

Relative difference of the source's own figure, before any recalculation. Price, valuation and quality figures rest on about 120 US companies outside finance and a dozen lenders, the London closes on about 600 ticker-days. Only companies whose two sources are on the same accounts count.

| Figure | Source | Median | 90th percentile | Lenders: median | Lenders: 90th percentile | Cause |
|---|---|---|---|---|---|---|
| Trailing P/E | Finviz | 0.1% | 1.9% | 0.1% | 0.5% | Finviz adds up four rounded quarterly EPS; larger where the share count or the sign of earnings changed |
| Forward P/E | Finviz | 0.4% | 3.3% | 0.5% | 2.1% | another analyst panel |
| Price/Book | Finviz | 0.0% | 0.3% | 0.1% | 4.7% | rounding, and a newer quarter at one source |
| Price/Sales | Finviz | 0.1% | 0.9% | 37.0% | 53.0% | lenders: Finviz keeps interest cost and provisions in revenue |
| Market Cap | Finviz | 0.0% | 0.3% | 0.0% | 0.0% | share count of another date (probable) |
| Profit Margin | Finviz | 0.0% | 1.1% | 38.0% | 53.0% | lenders: as price/sales |
| ROE | Finviz | 0.0% | 4.8% | 0.1% | 14.0% | Finviz divides by the shareholders' equity at the quarter's end |
| Revenue Growth | Finviz | 0.1% | 5.0% | 30.0% | 226.0% | Finviz turns foreign figures into USD first; lenders: as price/sales |
| Debt/Equity | Finviz | 1.0% | 11.0% | 7.7% | 62.0% | Finviz leaves leases out of debt and minority interest out of equity |
| Current Ratio | Finviz | 0.1% | 2.6% | 27.0% | 130.0% | software companies 6 to 8% higher at Yahoo, cause not found; a lender has no such split |
| Dividend Yield | Finviz | 3.2% | 19.0% | 5.1% | 9.2% | Finviz uses analysts' estimate of the dividend |
| Target Price | Finviz | 1.0% | 4.0% | 0.7% | 1.6% | another analyst panel |
| Analyst Rating Mean | Finviz | 3.6% | 9.8% | 3.2% | 6.7% | another analyst panel |
| Short Interest | Finviz | 3.2% | 24.0% | - | - | another settlement date (probable) |
| Institutional Ownership | Finviz | 1.2% | 16.0% | 1.7% | 31.0% | another filing date (probable) |
| Beta | Finviz | 1.9% | 8.8% | 1.8% | 4.0% | another window of prices (probable) |
| 52-Week Low | Finviz | 0.0% | 0.6% | 0.0% | 0.0% | which days and hours count (probable) |
| 52-Week High | Finviz | 0.0% | 0.0% | 0.0% | 0.0% | which days and hours count (probable) |
| Daily close | Finviz | 0.0% | 0.0% | 0.0% | 0.0% | none |
| Daily close | LSE Data | 0.0% | 0.3% | - | - | London closes: last trade or closing auction |

Sector is equal for 99% of companies, and the ex-dividend date for 99%. Reported EPS of Finviz and LSE Data agree within 2% for 93% of US reports, EPS estimates for 90%, revenue for 95%.

### 4.2 LSE Data's annual statements against Yahoo's

Share of company-years within 1%, on about 500 US and 64 UK company-years outside finance.

| Line | US | UK | Cause where below about 95% |
|---|---|---|---|
| Total Assets | 99% | 95% | - |
| Current Assets | 98% | 91% | currency of the newest year (UK, section 5) |
| Current Liabilities | 99% | 92% | currency of the newest year (UK, section 5) |
| Total Liabilities Net Minority Interest | 97% | 89% | currency of the newest year (UK, section 5) |
| Common Stock Equity | 97% | 94% | preferred shares counted in by LSE Data (probable) |
| Retained Earnings | 99% | 88% | currency of the newest year (UK, section 5) |
| Long Term Debt | 89% | 91% | leases counted differently (probable) |
| Receivables | 90% | - | LSE Data adds other receivables for some companies |
| Net PPE | 89% | 94% | leased assets counted differently (probable) |
| Ordinary Shares Number | 56% | 66% | another figure: LSE Data gives the year's weighted average, Yahoo the count at the year's end |
| Total Revenue | 99% | 88% | currency of the newest year (UK, section 5) |
| Gross Profit | 86% | 50% | cost of revenue is split differently; UK cause open |
| Net Income | 99% | 91% | currency of the newest year (UK, section 5) |
| EBIT | 78% | 56% | LSE Data's is pre-tax income + interest (86% of US company-years within 1%); Yahoo's leaves some one-off items out |
| Operating Income | 60% | 25% | LSE Data's is the figure as reported (87% of US company-years within 1% of Yahoo's `Total Operating Income As Reported`); Yahoo's leaves one-off items out |
| Selling General And Administration | 82% | 53% | which costs count; UK cause open |
| Operating Cash Flow | 99% | 70% | UK cause open |
| Free Cash Flow | 92% | 56% | follows operating cash flow and capital expenditure |
| Capital Expenditure | 91% | 66% | purchases of intangible assets counted differently (probable) |
| Depreciation And Amortization | 96% | 77% | write-downs counted differently (probable) |

### 4.3 Yahoo's figures against Yahoo's own statements

Share of companies whose figure follows the formula of section 3 within 1%, on 20 to 30 large US companies.

| Figure | Share within 1% |
|---|---|
| Operating Cash Flow | 83% |
| Profit Margin | 92% |
| ROE | 90% |
| Debt/Equity | 57% |
| Current Ratio | 80% |

### 4.4 The gaps measured again every week

Weekly US Fundamentals ends with the same measurements on stored data, without a request, and keeps them in the table `figure_gaps` (`data_sources/figure_gaps.py`).

* **As it is:** each company's newest pair of Finviz and Yahoo figures, lenders apart. Figures the pairs do not hold come from the newest Data Source Check, where lenders are not told apart. A profit margin of 0 at Yahoo is not compared.
* **Converted:** what the recalculation of section 2 would give if Yahoo had stopped answering a quarter earlier. It learns only from pairs of earlier quarters, because the amount of leases and the choice of version come from Yahoo's own figures. There is no result until a company has pairs of two quarters.
* **Annual statements:** sections 4.2 and 4.3 on every stored company outside finance.

The job's message turns into a warning when a figure lies further from Yahoo than recorded and did not at the measurement before: more than a third of the companies beyond the recorded 90th percentile, or beyond the tolerance of the Data Source Check where that is wider (at least 30 companies, 20 lenders), a statement line or formula more than 15 points below its recorded share (at least 30), or a recalculation that moves most of the companies it changes away from Yahoo (at least 10 changed). Stored data that cannot be read costs only the company it belongs to. It also warns when more than half of the companies could not be compared because the two sources are on different accounts. A lasting change is then explained here and its recorded gap updated, or the source's use is changed.

## 5. Open gaps

| Figure | What is known |
|---|---|
| Free Cash Flow | Yahoo's company file also holds `freeCashflow`, an estimate with an unknown formula that the app never uses: on 600 companies the statement's figure is 1.2 times it at the median and 0.5 to 1.8 times it for the middle 80%, and 1% of them agree. Under IFRS the principal part of lease payments is not in operating cash flow, which flatters most UK and EU companies against US ones. Companies that publish accounts twice a year can have a statement one or two quarters older than their other figures |
| ROA (Yahoo's company file) | The formula of section 3 gives 14 of 21 companies within 5%; net income / average assets gives almost none |
| Debt/Equity, recalculated | none where minority interest was the only cause (3 companies); without the lease amount 11% and 25% low (2 companies). One company shows no debt at Finviz and a large amount at Yahoo |
| ROE, recalculated | none for 3 companies, 0.5 points for a fourth |
| Lenders, recalculated (5 banks) | revenue and price/sales up to 2.4%, profit margin up to 0.7 points, quarterly revenue growth up to 5.5 points |
| Trailing P/E, recalculated | 0 to 3% on 3 companies; not explained for 3 others |
| Revenue Growth and Profit Margin outside lenders | a few companies differ widely; cause not found |
| Foreign reporters at Finviz | hardly measured (4 companies) |
| UK statements at LSE Data | The newest year of some companies that report in dollars is off by one constant factor on every line, as if converted at an exchange rate. Operating cash flow, gross profit and administrative costs differ for other reasons that are not known |
| London dividends at Yahoo | For some shares quoted in pence Yahoo gives the dividend in pounds, 100 times too small, so its adjusted history leaves that dividend out. LSE Data's amount is in pence. After a share consolidation the two sources can differ by the consolidation ratio |
| Short interest of lenders | no recorded gap: Yahoo's values are too close to zero for a relative difference |
| Insider trades | Finviz and Yahoo overlap too little to measure |
