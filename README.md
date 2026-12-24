# **📈 Quantamental Portfolio Dashboard**

Self-hosted web application that merges **Quantitative Analysis** (algorithmic momentum, trend-following, candlestick patterns) with **Fundamental Analysis** (valuation, balance sheet health, and market sentiment), enhanced by **Machine Learning** and **Institutional Tail-Risk Management**.

Designed for Linux environments, this system manages your portfolio through its own Built-in Accounts (native transaction ledger, no external tracker required), with optional live-sync support for a [Ghostfolio](https://ghostfol.io/) instance if you already run one. It scrapes multi-dimensional market data via Yahoo Finance and generates an interactive dashboard using FastAPI and Plotly.

Please note that this is a hobby project not an investment platform.

## **✨ Core Features**

Full detail on every feature lives in the in-app Glossary and `assets/` docs — this list is a scannable index, not a manual.

**Prediction & Signals**
* **Ensemble ML Prediction Engine** — XGBoost + Random Forest classifier scoring each stock's probability of beating the median return of stocks on the same exchange over the next 10 trading days, calibrated per exchange so scores spread smoothly and each exchange averages about 50.
* **Entry & Exit Zone Analysis** — Volume Profile, Keltner Channel Z-Score, and ML Quantile Price Bands, with a **Position Targets** box to set your own buy/sell alerts (each target can clear itself once it is reached).
* **Proprietary Scoring (−100 to +100)** — composite technical grade from MA alignment, RSI, volatility contraction, MACD, and OBV.
* **Hierarchical Candlestick Recognition** — 11 scored candlestick patterns across three tiers, tagged inline and on the macro chart.
* **Pattern Detection** — daily swing-pattern scan (Head & Shoulders, Double Top/Bottom, Flags, Pennants, Triangles, Wedges, Volatility Squeeze, NR4/NR7, Parabolic Stretch, Divergence, candlestick triggers) via an extensible per-family registry.
* **Signal Pillar Confluence** — flags a ticker when Technical, Statistical, and ML signals independently agree.
* **Regime-Weighted Conviction Score** — a composite 0–100 score reweighted by the current market regime.
* **Buy Recommendation** — bullish Pillar Confluence gated by a minimum reward:risk ratio from ATR-based stop math.
* **Predicted Movers** — leaderboard ranked by ML-predicted forward move for your Portfolio, Watchlist or the wider universe, with a tracked prediction-accuracy page.
* **Stable Shortlist** — two slow-moving weekly shortlists (ML Upside and Quant Score) for your Portfolio and Watchlist, with limited swaps, a minimum hold, a sector cap, optional Settings presets, optional Portfolio/Watchlist columns and a forward-only track record.
* **Score History & Forward Returns** — tracks 3/6/12-month forward returns per historical signal bucket.
* **Analyst ratings & estimates** — Stock Detail charts for shares: quarterly EPS against estimates, the split of analyst ratings, and the highest, median and lowest price targets against the current price.
* **Earnings Volatility** — signed post-earnings drift stats plus implied-vs-historical move edge scoring.

**Risk & Portfolio Diagnostics**
* **Institutional Tail-Risk Management** — 1-day Historical-Simulation VaR and CVaR at 95% confidence.
* **Portfolio X-ray** — in-page risk report: beta, volatility, drawdown, VaR, concentration, sector, continent, country and currency exposure (recorded and look-through).
* **Portfolio Heat Index (Risk Orchestrator)** — single 0–100 traffic-light risk score per account (withheld, and shown as unavailable, when an input cannot be calculated rather than counted as zero risk), plus a per-ticker Risk Contribution tier and a Pre-Trade Check.
* **Historical Stress Tester** — simulates the portfolio through GFC 2008, Dot-com 2000, COVID-19, and the 2022 inflation shock.
* **Market Regime (HMM + Market Stress IF)** — Gaussian HMM Bull/Chop/High Volatility classifier plus an Isolation Forest market-stress score.
* **Market Trap & Recovery Monitor** — post-crash lifecycle detector (Bull Trap, Bear Trap, Capitulation, Wyckoff Accumulation) with tracked accuracy.
* **Bubble Radar** — composite valuation-euphoria score across seven metrics with tracked prediction accuracy.
* **Forensic Screener** — monthly Piotroski F-Score, Altman Z-Score, and Beneish M-Score across holdings; a newly added Watchlist ticker or first purchase is scored right away. A company Yahoo Finance has no annual statements for is scored from LSE Data's while LSE Data is on, and the screener marks the source.
* **Reverse DCF** — works the valuation backwards: the free cash flow growth the current price implies over 10 years, set against the company's own history as an Expectation Gap with a plain verdict (Priced for Decline to Priced for Perfection), measured over its recent trend and, for held and watched US and UK companies while LSE Data is on, over the long term, with one reading that combines the two. Shown on Stock Detail with adjustable discount-rate and terminal-growth sliders, as optional Portfolio/Watchlist columns, in the Market Screener and in the MCP tools; loss-making companies get an implied revenue growth instead, and banks, insurers, REITs and funds are not computed.
* **Pairs Spread Monitor** — statistical-arbitrage z-score signal on correlated same-currency pairs.
* **Sector-Relative Momentum** — ranks each stock's 63- and 126-session return against its sector peers, with a Reports page, optional Portfolio/Watchlist columns and a matching AI-prompt comparison. The nightly update refreshes price history for the whole scored universe so every peer group is measured over the same sessions, and the ranking runs right after that refresh finishes.
* **Macro Regime & Yield Curve Allocator** — classifies the economy into 5 regimes and scores portfolio alignment.
* **FX Drag Analyzer** — decomposes USD-position GBP return into equity return and FX effect.
* **Sovereign Debt Auction Monitor** — flags weak US Treasury auction demand vs. a rolling baseline.

**Portfolio & Accounts**
* **Auto-Syncing Portfolio (Ghostfolio, opt-in)** — live holdings sync with selective account discovery and multi-currency P&L.
* **Built-in Accounts (Native Ledger)** — self-hosted Trading/House/Pension/Watchlist accounts with a full transaction ledger, purchase and dividend FX calculation from the broker total, dividends accepted only for tickers the account holds or held, CSV import/export (a first-time Freetrade import, plus later Import New Transactions with a preview that reconciles the file against the ledger and lets you pick what to add, keep or replace), Auto Top-up, Pension Reminders (monthly Pay In and Admin Fee prompts that flag the Pension tile until you record or dismiss them), UK Treasury Bill tracking, a live count of pending account actions (Auto Top-up confirmations, Pension reminders, Treasury Bill yield confirmations) beside Accounts in the menu with each tile listing what is waiting, and an Account Price Scraper for House/Pension valuations.
* **Change Period (1D/5D/1M/6M/YTD/1Y)** — togglable lookback window on the Portfolio/Watchlist Change column.
* **Pre-Market / After-Hours Prices** — optional display of the latest extended-hours tick alongside the settled close; a scheduled refresh keeps held US tickers' ticks current every 10 minutes while the US market is in its pre- or post-market session.
* **Monte Carlo Wealth Simulator** — 1,000 correlated GBM paths projecting portfolio wealth 10/20/30 years out.
* **Seasonal Calendar** — pick an index and see every seasonal market window (Santa Claus Rally, Best Six Months, Turn-of-the-Month, ISA & SIPP Season, the UK Sell in May to St Leger and more) on a year timeline, how often it has worked over the longest history available against the index's normal drift, and whether the result is statistically convincing, fading or just folklore. Refreshed weekly (**Settings → Markets & Market Pulse**).
* **Portfolio Tearsheet** — native quantstats-equivalent performance report (Sortino, Calmar, drawdown analytics, and more).
* **Portfolio Optimizer** — Min-Variance / Max-Sharpe suggested allocations next to an Equal Weight baseline, with the change from your current weights and an efficient-frontier chart. Long-Only mode (the default) keeps every suggestion holdable with a per-ticker Weight Cap and an optional Cash Reserve; Unconstrained mode shows the pure textbook maths. Returns are converted to your base currency with each day's exchange rate, so US and UK holdings are compared fairly. A Strategy picker adds any Strategy Backtester rule as another target mix, with the buy/sell amounts needed to reach it. A growth chart draws one line per mix so they can be compared on the same history.
* **Strategy Backtester** — Replays rules such as Buy-and-Hold, Rebalanced Equal Weight, your current portfolio weights, Inverse-Volatility Weighting, Tolerance-Band Rebalancing and rolling versions of the Optimizer's Steadiest and Best Reward-for-Risk mixes over the price history the app already holds. Decisions use only past data, trades happen at the next close, and trading costs, cash and weight drift are included, with a benchmark alongside. It tests today's tickers over the past, so it compares rules rather than forecasting; an optional separate ~5-year history can be prepared for the tickers you choose, and a basket mixing currencies can be converted to your base currency using each day's exchange rate. Past runs are saved and can be reopened. A *Show explanations* option explains each strategy step by step using your current settings, and the Portfolio Optimizer and Strategy Backtester open each other so a strategy you like in one can be tested or turned into buy/sell amounts in the other.
* **Watchlist Analytics & Selection Tools** — Quality Grade, Market Reports tags, Trap/Bubble flags, heatmap, sector/score scatter.
* **Custom Display Name Override** — set a personal display label for any ticker.
* **Ticker Notes** — timestamped free-text research notes on any ticker.

**Market Data & Alerts**
* **Zero-LLM Market Sentiment Pulse** — FinBERT NLP scoring of live news headlines (-1.0 to +1.0), from Yahoo Finance together with the Finviz News Fetcher's headlines that Yahoo does not carry, with stored Google News Fetcher articles as a backup for tickers neither has a headline for.
* **Finviz News Fetcher** — optional news source for US Portfolio and Watchlist tickers plus Finviz's market-wide list (off by default; **Settings → News & RSS**, with a Run Now button; it runs only while Finviz is switched on in Settings → Data Sources). It reads Finviz's newest headlines on its own schedule, keeps those that name the ticker, skips a story another feed already stored, and adds them to the News page (Finviz badge), the sentiment score and the MCP Server. Finviz has no summaries; article text is downloaded only for Yahoo Finance links.
* **Google News Fetcher** — optional second news source (off by default; **Settings → News & RSS**): asks Google Finance's own page API, in batches of tickers, for the news of your Portfolio, Watchlist and the Markets indexes on its own schedule, downloads the article text and stores it with the News Feed's articles for the News page, sentiment and the MCP Server. It covers the indexes and the shares and funds on NYSE, NASDAQ and the London Stock Exchange (a symbol with a dot or dash is skipped), plus any ticker whose symbol Google's page has already confirmed. Google Finance has no public API and its terms do not allow automated access, so it sends few requests, 3-6 s apart at random within a daily budget, pauses an address Google refuses (1 h, then 6 h, then 24 h) and carries on over the other address of the Advanced Network IPv4/IPv6 setting; paywalled sites are skipped and bot-blocking sites keep their headline only. Cookie banners, menus and walls in front of an article are cut from the downloaded text; a page that is only a wall keeps its headline only. The panel shows each address's state and the last 24 hours of requests, lists how each ticker is found on Google with a **Probe Symbols** button to re-check them, and lets you set or reset a rule per publisher site (allow, paywall, bot block); refusals, outages, a possible page-layout change and unexpected article download failures are notified. On the News page its articles carry a Google badge, a `~` on estimated times (only when Google gives none) and their own **Indexes** and **General** (Google's general market news) filters. See `assets/google_news_fetcher.md`.
* **Turbulence-Aware Macro Regimes** — S&P/VIX-based Normal/Volatile/Crash classification feeding downstream risk tools.
* **Crash & Moonshot Alerts** — 5-minute intraday scan for crash/parabolic-spike conditions during market hours.
* **Markets Page** — global indexes/commodities/FX overview with session-aware dynamic ordering and spot/futures swaps. A **Sector & Industry Performance** panel below the tiles shows the returns and valuation of the 11 US sectors and 144 industries as a heatmap, a sector rotation map and a table (from Finviz, over all US-listed companies; **Settings → Markets & Market Pulse**, with a Run Now button; it runs only while Finviz is switched on in Settings → Data Sources). A **Seasonal Radar** section lists the calendar windows (Santa Claus Rally, Turn-of-the-Month, September Effect and others) open today or opening within 20 sessions, with a countdown in sessions and how often each window has worked in the past (a historical hit rate, not a forecast).
* **Live Price Stream** — while LSE Data is on, live prices for UK, US and EU (Euronext, Milan, Oslo) holdings and Watchlist tickers, with live charts on Stock Detail; choose when it connects under **Settings → System → Data Sources**.
* **Market Sentiment & Insider Tracking** — CNN Fear & Greed vs. S&P 500, plus insider-buying alerts, read from the Finviz insider trades the Data Source Collector stores (US tickers) or from Yahoo Finance insider transactions, one alert per trade. **Analyst Action Alerts** (Portfolio and Watchlist switches in Settings, off by default; Mon-Fri 09:00 by default, Run Test Analyst Check button) send one digest per run of new analyst rating upgrades and downgrades from the same Finviz rows or from Yahoo Finance; initiated, reiterated and resumed ratings never alert, and each action alerts once.
* **Yield vs Nominal GDP** — the 10-year US Treasury and UK Gilt yield charted against nominal GDP growth on the Market Sentiment page, with a one-line summary in the Treasury and Gilt warning boxes; context for whether rising yields are growth-driven, not a signal.
* **Market Reports** — seven cross-universe screeners (Quality Compounders, GARP Tenbaggers, Quality on Sale, Sector Trends, Relative Strength Leaders, Mean Reversion, Dividend Harvest).
* **Insider Activity** — a Reports page and a Markets page **Insider Buying** card showing company insider trades across the whole US market from Finviz, not only your own tickers: filter by period, type and minimum value, see which are in your Portfolio or Watchlist, and spot **cluster buys** (several insiders buying the same stock within a week). Buys and sales are stored by default; option exercises and Form 144 proposed sales can be switched on in Settings → Data Sources. It needs Finviz switched on and sends no alerts.
* **ETF Price Predictor** — configurable holdings-weighted + OLS next-session open predictor with tracked accuracy.
* **Nextcloud Talk Integration** & **Unified Notification Settings** — rich push alerts routed per job/alert across log/in-app/Nextcloud channels. A Talk send that fails because the server is unreachable is retried a few times (a rejection such as a wrong room token or an over-long message is not) without repeating the alert elsewhere, raises one in-app warning that names the likely cause, and System Diagnostics shows the day's sent count and whether Talk is working. An optional second Talk account (the MCP Bot) can be configured beside the Notification Bot, with its own conversation.

**Platform & Infrastructure**
* **Multi-Dimensional Data Engine** — 2-year daily, 1-day intraday, and deep fundamentals data via Yahoo Finance.
* **Built-in Task Scheduler** — fully autonomous APScheduler background jobs, no external cron, with the latest 20 scheduled and manual runs available from each job name in the Settings matrix.
* **Crash-Proof Local Storage & Maintenance** — Parquet + SQLite storage with weekly automated pruning/defrag. Maintenance also restores URTH and VWRL.L to the Watchlist for Pension benchmark history and adds a Stock Detail reminder when either ticker has no note.
* **System Health Check Engine** — daily validation of scheduling/ML-coverage config with UI banner alerts.
* **Workflow Monitor** — dependency flow-chart of every scheduled job with traffic-light status and conflict detection, also available as a full-screen Dependency Graph page opened in a new tab from Settings, with a searchable overview of the jobs, each job's direct data links, and the whole flow-chart with pan and zoom.
* **Resolve Conflicts** — a button on the Workflow Monitor card in Settings and in the Job Scheduling Timeline that proposes new start times for daily jobs so each runs after the job it takes data from has finished; you review the list, and Yes fills the time fields in Settings, where you press Save to keep them. It never changes a schedule by itself.
* **Job Scheduling Timeline** — a scheduling Gantt chart of every enabled scheduled job (opened from the Workflow Monitor Dependency Graph page or the Workflow Monitor card in Settings): one row per daily or weekly job, grouped by data flow (high-frequency jobs first, then the main group led by the Quantamental Analysis Engine, other linked groups, and unlinked jobs last, separated by thick lines), with planned blocks (start plus the latest run time), actual recent runs, and right-angle arrows for data hand-offs that are red when a job starts before its data is ready, amber when the gap is tight, and grey when in good order; selecting a job colours its arrows (inputs cyan, outputs violet, the rest dimmed); clicking a job name centres the chart on its latest run, with Previous run and Next run buttons stepping through actual and planned runs.
* **Fundamentals Freshness** — a Settings → System Diagnostics table showing how old the stored Yahoo fundamentals are for Portfolio, Watchlist and the index universe, which tickers need attention, and how the last refresh went. A warning notification fires when ten or more Portfolio, Watchlist or index dumps are overdue, expired or missing.
* **Freetrade Broker Integration** — flags which universe tickers Freetrade offers (US, UK and nine EU markets), read from Freetrade's public sitemap on the Settings frequency; EU instruments and UK funds are flagged only on an exact ISIN, venue and currency match with Yahoo, and the rest can be mapped by hand in Settings; an optional **Freetrade Data Enrichment** step slowly fills name, subtitle, KIID link, ISIN and asset class from each instrument's public page, with tiles and a Run Enrichment Now button in Settings.
* **Process Memory Telemetry** — logs the dashboard's memory use every 15 minutes (and around any slow or memory-hungry job) and shows it in Settings → System Diagnostics, so a slow memory climb can be traced before the host runs out of RAM. The same job re-freezes long-lived data once a day, so routine garbage collection does not pause the app over it.
* **MCP Server** — an `/mcp` endpoint (it only reads, apart from the optional Watchlist and Position Target changes, Dip Radar monitors, Talk messages and ticker research described below and the problem reports the assistant can log) so an AI assistant (for example Claude Code or Claude Desktop) can query your accounts, positions, Portfolio X-ray, Portfolio Heat Index, the market regime (HMM regime, market stress, yield threat levels, Fear & Greed, open seasonal windows, Market Pulse), a one-ticker snapshot (price, trend, technicals, valuation, forensic scores, ML confidence, tail risk, news sentiment, Position Targets, next earnings; `find_ticker` turns a company name into a ticker), your Watchlist with its key signals, an advisory pre-trade check that shows how adding a position would change your Portfolio Heat Index (nothing is stored), your recent alerts (including the Trap Monitor phases), the earnings dates, ex-dividend dates and High- and Medium-impact US and UK macro releases (plus the weekly US jobless claims) coming up, the market reports (Quality Compounders, GARP Tenbaggers, Quality on Sale, Sector Trends, Relative Strength Leaders, Mean Reversion, Dividend Harvest, Sector-Relative Momentum, Predicted Movers) and a filterable screener over the whole market with each ticker marked held, watched or new, what changed over the last 1 to 30 days (signal and recommendation flips, unusually large price moves, Heat Index, regime, change log, transactions, account values and news counts), and a candidate finder that suggests stocks you do not hold to add to the Watchlist, to diversify, or to lower the Portfolio Heat Index through low correlation with your holdings, and recent news headlines with sentiment, from the News Feed and the Google News Fetcher, with the text of one article on request (shown to the assistant as external content, never as instructions; the text is cut to 8,000 characters, and each article carries its publisher's link only when it is a plain https link to a named site) in natural language instead of you copying prompts across. It has two independent ways in, each with its own switch in **Settings → MCP Server** and both off until you turn them on: **Remote Access** (below), which works only with claude.ai and the Claude apps, and **Local/LAN Access**, for clients on your own network. In **Local/LAN Access** you tick **Enable Local/LAN Access** and create a named key for each computer you connect (shown once, deletable on its own, renamable with ✏️ Rename, separate from the Home Assistant API key); your network's `/mcp` refuses every request while it is disabled or while no key exists, and keys can be created or deleted only while it is on. Turning one switch off does not affect the other. Each key is limited to 60 calls a minute (8 at once), a computer that sends five wrong keys within a minute is blocked from the endpoint for five minutes (the dashboard login is not affected), and every request is recorded in an audit log kept for 90 days, without any key, argument or response content. The problems it returned to the assistant (tool errors, data behind schedule, missing data) are kept for 90 days too, merged when the same one repeats within an hour, and read on the **MCP Log Viewer** page (the button next to **Open Log Viewer** on the Notifications page, or in **Settings → MCP Server**). When a value still looks wrong to the assistant after a retry or a cross-check, it can report it with `report_data_issue`: the report lands in the same list as an **Assistant report** (its own unverified words, never acted on), works while MCP Write Access is off, is limited per connection per hour (**Assistant reports per hour** under MCP Write Access → Limits, default 10, 0 turns it off; raising it asks for your password), and you mark each row open, fixed, clarified or dismissed with a short note. You can also give the assistant your own investment rules: write them in **Settings → MCP Investment Policy** (it opens with a template of suggested sections, also in `assets/investment_policy_template.md`) and they are saved to `data/investment_policy.md`; the assistant reads that file with the `get_investment_policy` tool before analysing anything (the rules constrain recommendations, not discussion: a conflicting question is still answered as analysis, with the rule named and an offer to review the policy), and it is included in the backup. The server also offers skills for apps that support MCP skills such as Claude Code: `dashboard-guide` (which tool answers which question), `investing-principles` (the standing principles a buy, sell or sizing recommendation is checked against after your policy), `what-to-buy` (a step-by-step playbook), `policy-review` (testing your policy against the principles and your portfolio), `watch-for-a-bottom` (choosing what to watch with Dip Radar during a dip and giving a buy, wait or drop verdict for each monitor), `sell-or-trim` (whether to sell or trim anything, with sized actions, the tax wrapper and where the proceeds go), `news-buy-ideas` (turning the news into buy ideas, each sorted into supported by the data, priced in, hype or watch first) and `dash-menu` (showing the Dash menu and answering the question you pick). Three ready-made requests are included: **Review my portfolio** (health summary, risks, sell or trim candidates and what to watch this week) and **Pre-trade check** (a go, wait or avoid verdict for a ticker with the evidence, the position size after the trade against your limits and upcoming earnings) and **What's coming up?** (the dated events ahead, what each means for your positions and policy, and what to prepare); in Claude Code they appear as `/mcp__stock-dashboard__review_portfolio`, `/mcp__stock-dashboard__pre_trade_review` and `/mcp__stock-dashboard__whats_coming_up`, plus six that use the discovery tools: `deploy_cash` (where an amount of cash could go), `diversify_account`, `suggest_watchlist_additions` ("What should I add to my watchlist?"), `lower_heat_index`, `sell_or_trim` ("Should I sell or trim?") and `news_buy_ideas` ("Buy ideas from the news"). The AI prompts behind the Stock Detail and Market Regime pages' copy buttons (Devil's Advocate, Risk/Reward Audit, Quantamental Deep-Dive, Earnings Strategy and the four Market Regime modes) are available the same way, with the same text. Two ready-made prompts, **Clean up targets** and **Protect profits**, review your Position Targets and winning positions and, when MCP Write Access is on, suggest target changes and make the ones you ask for in chat. **Explain this alert** explains why an alert fired and whether it matters for your position. **Review my policy** tests your investment policy against the principles and your portfolio and suggests edits that you apply yourself in Settings. **Watch for a bottom** picks what is worth watching with Dip Radar during a dip, and **Follow up on Dip Radar** gives a buy, wait or drop verdict for every monitor (it takes no arguments, so a scheduled task in the assistant app can run it). Say "Dash menu" and the assistant shows your own menu of ready-made questions (edited in **Settings → MCP Server → Dash Menu**, each question optionally tied to a skill or prompt; an AI button copies a prompt that helps you improve the menu) and answers the one you pick. The Glossary has an **MCP Server** section with the tool list, example questions, a copy-paste "Dash" instruction that sends any message starting with Dash to the dashboard, and step-by-step setup for Claude Code. Claude Desktop connects like claude.ai, through a connector added in your Claude account (Remote Access). Remote Access works only with claude.ai and the Claude apps; other assistants connect through Local/LAN Access with a named key. Remote Access is off by default. Its `config.json` keys are `MCP_REMOTE_ENABLED`, `MCP_PUBLIC_HOST` (the public host name, which needs a restart) and `MCP_REMOTE_ALLOWED_CIDRS` (default Anthropic's outbound range). Requests for the public host are limited to eight routes and everything else answers `404`. The sign-in server behind it is built in: the public host accepts only short-lived OAuth tokens (never the named keys, which in turn work only on your own network), and tokens, codes and the client secret are stored only as hashes. **Settings → MCP Server → Remote Access** is where you save the public host, switch remote access on, create the OAuth client for the Claude connector dialog (shown once), open a 10-minute pairing window, approve or deny each connection request by comparing its code with the one on the waiting page (optionally naming the connection), see the connected apps (name, last use and address), rename or revoke one app or all remote access at once, choose how long an access token lasts (15 minutes, or up to 24 hours) and press Long Tokens for 8 Hours before a session in which you restart the service often, and read the last 50 requests, refused ones included. The Restart buttons ask for confirmation when a connected app is about to refresh its token. Restoring a backup also revokes every connected app. The **MCP Remote Access** notification source (Settings → Notification Settings) tells you about waiting and approved requests, a reused refresh token, a locked-out address, a request from outside the allowed address range and a pairing window that closed unused. **MCP Write Access** (off by default, last panel of the MCP Server card) lets the assistant add a ticker to your Watchlist or remove one, set or clear a Position Target, and undo its own change (an MCP key or app can undo only its own changes; **Recent Changes** in the same panel lists every change and its **Undo** button reverses any executed one), but only when your own message in the chat asks for that change: a key or a connected app can change data only when the global switch and its own **Changes** box are both ticked (the dashboard password is asked to turn either on), every change is logged and sent to you as an **MCP Write Access** notification that names the connection (`key #3 (<name>)` or `remote grant #5 (<name>)`), and per-key limits stop a runaway loop. A separate switch, **Let the assistant start Dip Radar** (off by default), lets the assistant start, extend or stop a Dip Radar monitor on a Portfolio or Watchlist ticker without asking each time, when you ask or on its own when a ticker worth owning is still falling: it is capped by **Dip Radar monitors** and **Dip Radar days** in the Limits, can extend or stop a monitor you started (it says so when it stops one), lets its own monitors fire again each session until they expire, and every start or stop is listed in **Recent Changes** with an **Undo** button. Another switch, **Let the assistant send Talk messages** (off by default), with a **Talk** box per key or connected app, lets the assistant post a message to your Nextcloud Talk as the MCP Bot with `send_talk_message` when your own message or a scheduled task you set up asks for it (for example a daily briefing); it is limited per connection per hour, logged in **Recent Changes** and never undoable. A further switch, **Let the assistant research tickers** (off by default, in the **MCP Research** panel), with a **Research** box per key or connected app, lets the assistant fetch the data of a ticker outside your Portfolio, Watchlist and universe, or one whose data is behind, with `research_tickers`: it runs the dashboard's engines on the ticker (the Refresh Values steps), writes only shared data caches, never your Watchlist, targets, settings or transactions, researches one ticker at a time with a pause between them so Yahoo Finance is not hit in bursts, and is limited per call, per connection per hour and per day (0 turns it off; raising a limit or turning it on asks for your password). Apps that support MCP Tasks follow the progress of the research; each researched ticker is listed in **Recent Changes** and cannot be undone. The assistant can follow its monitors with `get_dip_radar`, and an alert from a monitor it started goes to Nextcloud Talk by default (its own row in Notification Settings). Every answer carries a freshness verdict (current, market closed, or behind) so a weekend or holiday is not reported as old data, and a new feature that has not had its first run yet is shown as coming, not broken. Do not enable remote access until the public hostname and its tunnel and proxy rules are set up: `assets/mcp_integration.md` has the go-live runbook with the order of the steps, the checks that prove each layer holds and the rollback, and tells you to open the pairing window before you press Connect in Claude.
* **Backup & Recovery** — scheduled or on-demand archive of the DB (a consistent snapshot, not a copy of the live file), data and models to a local folder or NFS share, with a checksum-verified restore.

Watchlist Dashboard:
<img width="1891" height="893" alt="watchlist_dash" src="https://github.com/user-attachments/assets/0ecfe656-45b0-46a9-bc7a-9b9ee3886536" />


Market Sentiment Page:
<img width="1891" height="941" alt="market_sentiment" src="https://github.com/user-attachments/assets/6a11d1ee-5e92-47be-ad5e-92592fc79224" />


Holding detailed view:
<img width="1891" height="847" alt="detailed_view" src="https://github.com/user-attachments/assets/bff422da-435a-4cbe-b152-7ad08b198bbd" />


## **🚀 Installation & Setup**

### **1. Prerequisites**

You must have **Python 3.13 or higher** installed on your system.

### **2. Clone and Install**

Clone the repository and install the required dependencies using a virtual environment:
```bash
git clone https://github.com/alfwro13/Stock_Analysis_Project.git
cd Stock_Analysis_Project  
python3 -m venv venv  
source venv/bin/activate  
pip install --require-hashes -r requirements.lock
```

### **3. Initial Configuration**

The Quantamental system features an automated configuration engine. You do not need to manually build the settings file from scratch.

1. **Bootstrap the System:** Simply start the server for the first time by running `python main.py`. The engine will automatically detect a fresh install and generate a fully structured `config.json` file in your root directory.
2. **Configure via Web UI:** Open your browser and navigate to **http://localhost:8090**. Go to the **⚙️ Settings** tab. Settings has one Save button at the bottom of the page: it saves every change on the page, including credentials and keys, behind one password confirmation. Once something is unsaved the button turns amber and counts the unsaved sections, those sections show an Unsaved badge, and leaving the page asks whether to save first.
3. **Connect Your Portfolio:** Enter your `GHOSTFOLIO_URL` and `API_TOKEN`, then press the Save button at the bottom of the page. An `https://` Ghostfolio is checked against its certificate; if it uses a self-signed or private-CA certificate, set `REQUESTS_CA_BUNDLE` in `.env` to that CA's PEM file. Plain `http://` LAN addresses work as before.

*Alternatively, you can manually edit the generated `config.json` file in your code editor.*

**Note:** Ensure your `BASE_CURRENCY` (e.g., GBP, USD, EUR) is set correctly in the Settings. This ensures that foreign assets are mathematically converted to your local currency using live FX rates for accurate P&L calculations.

**Font Sizes:** Adjust every UI font size in Settings → Core System & Currencies → Font Sizes. Fourteen elements are individually configurable — navigation menu items, screener tables, Portfolio/Watchlist tables, form controls, action buttons, section headers, body text, H1–H3 headings, badges and tags, secondary text, metric values, and hero numbers — each via a pixel-size dropdown. Changes persist across restarts via `config.json` and take effect on the next page load (no server restart required).

**Cores Left Free:** Settings → Core System & Currencies holds "Cores Left Free" (default 1), the number of CPU cores kept free for the web server and database while models train. Every model fit uses the remaining cores, at least one, and background jobs run at a lower CPU priority. It applies from the next fit, with no restart.

**Settings Auto-Collapse:** Settings → Core System & Currencies → Other holds the "Settings auto-collapse" checkbox (on by default). When on, opening a Settings section closes the one already open, so only one stays open; it does not apply while the search box has text (search opens every matching section), and clearing a non-empty search closes every section. When off, any number of sections can stay open. Either way, a section opened by hand scrolls to the top of the page, under the search bar.

**Yahoo Finance Dual-Stack Routing:** The Advanced Network & Socket Binding panel in Settings exposes three routing modes for Yahoo Finance traffic:
- **IPv4 only** (`YAHOO_USE_IPV4: true`, `YAHOO_USE_IPV6: false`): standard OS routing — the default.
- **IPv6 only** (`YAHOO_USE_IPV4: false`, `YAHOO_USE_IPV6: true`): all requests are bound to the address in `YAHOO_IPV6_ADDRESS`. On a hard IPv6 fault, the session falls back to IPv4 for the remainder of the process lifetime and fires a Nextcloud alert.
- **Dual round-robin** (both `true`): alternates between IPv4 and IPv6 on successive calls to spread load and bypass per-IP rate limits.
The Google News Fetcher follows the same setting for its requests to Google Finance: in dual mode it alternates the two addresses, and a refusal pauses only the address it came on.
The **Data Sources** card in Settings lists Yahoo Finance (always on), Finviz and LSE Data (London Strategic Edge), which are off by default. Each source shows its health (ok, disabled, no API key, API key refused, or cooling down with the reason), the last success and today's calls, and has an Enabled switch, limits (calls per minute, rows per day, concurrent downloads) and, where needed, an API key field with a test button; the limits and API keys are saved with the page Save button after a password step-up. A usage table for the past 8 days (daily request counts, interface breakdown, rate-limited and failed calls, and for Yahoo Finance a separate yfinance-logged count) has a source selector. The yfinance-logged count tracks ERROR-level lines the `yfinance` library itself logs (e.g. no data for a ticker/period, a 404 on a module Yahoo doesn't support for that instrument) without raising an exception, so they show up in the Log Viewer but wouldn't otherwise count as a request failure. Click a row to open the **Data Sources API Usage** page in a new tab, breaking that day's calls into 15-minute intervals stacked by which scheduled job was running at the time (or "Manual / On-Demand" for calls triggered by browsing a page). System Diagnostics shows the same health in a Data Sources table. A **Data Source Health Warning** notification (log and in-app by default, routable in Notification Settings) is sent once per problem of Finviz or LSE Data: a refusal that starts a cooldown, a refused API key, or a changed Finviz page layout; it fires again only after the source has recovered. The **Data Source Collector** (Settings → Data Sources; Mon-Fri 23:45 local time by default, only while Finviz or LSE Data is on, Run Now button) stores, once per US trading day, a Finviz snapshot, analyst rating actions (read by Analyst Action Alerts), insider trades and quarterly earnings surprises for every US Portfolio and Watchlist ticker as point-in-time rows for later research (plus Finviz's market-wide insider trades for the Insider Activity page, kinds chosen in the Insider Activity panel of the same card), and collects earnings dates, timing and EPS and revenue estimates against actuals from Finviz's earnings calendar and LSE Data. While LSE Data is on, it also stores the annual statements of UK and US Portfolio and Watchlist companies. The next earnings date on Portfolio, Watchlist, Stock Detail, the Earnings alerts and the reports takes the first upcoming date from Finviz (US), Yahoo Finance and LSE Data. The Data Source Collector also stores Yahoo Finance's analyst ratings and quarterly EPS estimates for every Portfolio and Watchlist share. The **Data Source Check** (Settings → Data Sources; starts after each Data Source Collector run by default, or Tue-Sat 00:15 local time when "Run after Data Source Collector" is unchecked or the Collector is not scheduled; only while Finviz or LSE Data is on, Run Now button) compares those Finviz values and LSE Data UK closes with the Yahoo values for every Portfolio and Watchlist ticker, keeps each comparison for 90 days on the **Data Source Check Log** page and sends one **Data Source Disagreement** notification (log and in-app by default, routable in Notification Settings) per run for differences seen on two runs in a row; it never switches a source off by itself. While Finviz is on, fundamentals Yahoo Finance leaves blank for a US ticker are filled from the stored Finviz page (beta, ex-dividend date, analyst rating, short interest and a fund's expense ratio field by field; valuation and quality ratios only when Yahoo has no usable data for the ticker) and Stock Detail marks each with a "Finviz" badge. LSE Data fills a UK ticker's blank ex-dividend date, and the Fundamentals Data Profiler asks LSE Data (and Finviz for US shares) for a share's sector, industry, country and summary that Yahoo leaves blank; Stock Detail marks each filled value with its source. A US Portfolio or Watchlist ticker Yahoo Finance gives no live price for during the regular US session is also priced from Finviz in the background (at most every 5 minutes, only for tickers the Data Source Collector verified), and Portfolio and Stock Detail mark such a price with a "Finviz" badge until Yahoo Finance answers again. A US options chain Yahoo Finance does not give is read from Finviz in the same way, for the Options Sandbox (which also shows Delta, Gamma, Theta and Vega from Finviz for US listings), Earnings Volatility (implied move and Options Volume) and the Bubble Radar IV Call Skew; UK options stay Yahoo Finance only. The futures and currency tiles of the Markets page and Market Pulse also fall back to Finviz, following their own trading hours; a futures price is converted onto the contract month Yahoo quotes. An exchange rate Yahoo Finance does not give comes from LSE Data while it is on, else the last saved rate is used for up to 7 days; the Watchlist's exchange rate panel names the source. While Finviz is on, a daily bar Yahoo Finance has no data for on a settled US session of a Portfolio or Watchlist ticker is filled from the Finviz page the Data Source Collector already read (converted to Yahoo's adjusted prices, never for SPY). While LSE Data is on, missing UK daily bars are filled from it, sometimes a day or more later; Yahoo's own bar replaces it as soon as it exists, and model training leaves filled bars out. A failed Yahoo Finance fetch keeps the last price and shows it as stale; one **Stale Price Alert** notification per batch names the tickers whose price has not updated for over 30 minutes of their exchange's open session.

**Request Timing:** Portfolio, Watchlist, Stock Detail, intraday refresh, and Home Assistant account responses expose stage durations in the browser's `Server-Timing` header. Slow requests and event loop pauses are logged for navigation troubleshooting; lag warnings include the sampled project function and its callers when available. The timing logs omit tickers and financial values. Blocking work in the portfolio, market, account, refresh, settings, diagnostics, notification, report, and analysis routes runs in request workers so a slow query or upstream call does not freeze unrelated navigation.

Portfolio, Watchlist and Stock Detail use cached FX and historical data during navigation, with visible FX freshness and unavailable values when required conversion data is missing or too old. Cache age limits are configurable under `PERFORMANCE` in `config.json`; see [Cached Navigation](assets/system_architecture.md#cached-navigation). Explicit Refresh waits for its FX refresh attempt to complete. On Watchlist, click the FX timestamp beside Prices to view pair details and Force Refresh progress.

Stock Detail's **Refresh** button offers **Refresh Values** and **Repair Data**. Refresh Values updates the ticker's prices, fundamentals, signals, ML Confidence, Tail Risk, sentiment, live quote, news, analyst estimates, forensic scores and Reverse DCF in one go, and lists any step that failed or ran out of time. The repair dialog checks an incorrect daily price bar against fresh Yahoo data and also accepts manually verified OHLCV when Yahoo remains wrong. Corrections remain in effect after later data refreshes. Dependent indicator history and, for held or watched tickers, the portfolio risk figures are refreshed automatically.

**Network & Request Hardening:** Settings → Core System & Currencies also holds Bind Host, Secure Cookies, Allowed Hosts and Embed Frame Ancestors (restart required). The app answers only to the listed host names (`localhost` is always allowed), sends its own security headers (including a Content-Security-Policy whose `frame-ancestors` lists the embed origins), and marks its cookies `Secure` automatically when the Server URL is https.  See the Nginx section below.

**Account Price Scraper Allowed Hosts:** the House/Pension price scraper fetches `https://` pages only and refuses any address on your own network (private, loopback or link-local) by default. To scrape a page you host on the LAN, add its host name or IP under Settings → Core System & Currencies → Account Price Scraper Allowed Hosts (exact entries, comma-separated; any port on a listed host is allowed). It takes effect on the next scrape, with no restart.

**File Logging:** To capture the full application log to disk, enable `FILE_LOGGING` in Settings → Core System & Currencies. Key options:
- `ENABLED` — toggle file logging on/off without restarting the server
- `LEVEL` — minimum severity written to the file (`DEBUG` | `INFO` | `WARNING` | `ERROR` | `CRITICAL`); the console stays at INFO regardless
- `DAYS_TO_KEEP` — number of daily rotated files to retain (default 30)
- `ARCHIVE` — gzip-compress rotated files to save disk space
- `LOG_DIR` — directory for log files, relative to the project root and kept inside it (default `logs/`); an absolute path or `..` is refused

The active log is always `logs/app.log`. Rotated files are named `app.log.YYYY-MM-DD` (or `.gz` if archive is enabled). Changes take effect immediately without a restart. A line break inside a logged value is written as `\n`, so one record is always one line, and API keys or tokens that appear in a logged URL are masked as `***`.

Once file logging is enabled, click **📄 Open Log Viewer** in the same Settings panel (or navigate to `/log-viewer` directly) to open a live log viewer in a new browser tab. The viewer displays the last 500 lines on load and then streams new lines in real time (equivalent to `tail -f`); a **Load Full File** button loads the entire active log file on demand. You can filter by severity level (DEBUG / INFO / WARNING / ERROR / CRITICAL) and search across all visible lines — your severity selection is remembered across page reloads.


### **Security — Dashboard Credentials**

On first start, `config.py` writes default credentials (`admin` / `changeme`) to `.env` and immediately forces a password change on first login. Passwords are stored as PBKDF2-SHA256 hashes (`DASHBOARD_PASSWORD_HASH` in `.env`); the plaintext key is cleared after the first change and the default is never written back.

To configure email-based self-service password reset:
1. Go to **Settings → User Account → Account Email** and save your email address.
2. Add SMTP credentials to `.env`: `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASS` (optional `SMTP_FROM`). If SMTP is not configured, reset links are delivered via Nextcloud Talk; if neither works no link is issued.

**Stored credentials are write-only in Settings.** The SMTP password, Nextcloud app password and conversation token, Ghostfolio token, FRED key, Data Sources keys and HuggingFace token are never sent back to the browser: each field shows only whether a value is stored, an empty field keeps it, and a **Clear the stored value on save** checkbox removes it. The API key and embed token are displayed once, when generated. The Account Price Scraper's custom request headers follow the same rule.

**Passwords and sessions.** A new password must be at least 12 characters and not a commonly used one. Changing or resetting the password signs out every other browser, and **Settings → User Account → Log Out Everywhere** signs out all of them on demand. Five wrong passwords in a row lock sign-in for 30 seconds, doubling up to 15 minutes; failures are logged and the lockout raises a **Failed Login Alert** notification. API-key access is not affected.

**Sensitive Settings actions ask for your password.** Saving settings or credentials, pulling updates, restarting, restoring a backup and rotating secrets prompt for the dashboard password once; that unlocks them for 5 minutes. The API key works only on the endpoints the Home Assistant integration calls; every other route and page refuses it, so it cannot reach these actions or the Settings page. The MCP Server uses its own named keys, created in **Settings → MCP Server**, that work only on `/mcp`; neither the Home Assistant key nor an MCP key works on the other's routes.
3. The **Forgot password?** link on the login page initiates the flow. Reset links expire after 1 hour, a new request invalidates older links, and the reply never reveals whether the email matched. Link requests are limited to 3 per hour.

If you are locked out entirely, see `assets/system_recovery_and_architecture.md` — *Password Reset Procedures* for the recovery methods, including a console script (`python -m ops.reset_admin_password`). There is no unauthenticated browser reset page.

**File permissions:** on every start the app restricts its project folder to its own user (`0700`), keeps `.env` and `config.json` at `0600`, and removes group/other write access under `data/` and `models/`. Set `UMask=0077` in the service file below (and leave out `Group=`) so files created later stay private; after changing the unit, run `sudo systemctl daemon-reload` and restart.

### **4. Initial AI Training (Cold Start)**
Before the system can provide Machine Learning predictions, it must build its historical training set.

1. Start the server (python main.py) and navigate to http://localhost:8090.
2. Go to the ⚙️ Settings tab.
3. Scroll down to the 🧠 Machine Learning & AI Engine section.
4. Click "⚙️ Initialize AI Engine (Backfill & Train)".

This will run securely in the background. It downloads 2 years of daily data for a curated list of ~250 Blue Chip stocks plus your portfolio, engineers the vectorized features, and trains the global ml_ensemble.joblib model. You can track its progress in the Notifications tab.


### **5. Keeping Dependencies Updated**

`requirements.txt` lists the packages the app uses directly. `requirements.lock` is generated from it and pins every package, including each transitive one, with its SHA-256 hashes. The lock is what you install (`pip install --require-hashes -r requirements.lock`), what **Restart Service** installs and what CI tests, so every machine runs exactly the files that were tested and pip refuses any file that does not match. [Dependabot](https://docs.github.com/code-security/dependabot) opens a weekly pull request for any outdated package in `requirements.txt` (`.github/dependabot.yml`). Every pull request — Dependabot's or your own — is automatically checked against the full regression suite by GitHub Actions CI (`.github/workflows/tests.yml`) before it's safe to merge. `assets/dependencies.md` documents what each dependency is actually used for and what to test after a major-version upgrade.

When `requirements.txt` changes on `main`, the **Refresh dependency lock** workflow (`.github/workflows/refresh-lock.yml`) regenerates the lock and pushes it to a `refresh-lock` branch; the run's summary links to the page where you open the pull request, which then runs the tests as usual. On a Dependabot pull request the same workflow commits the regenerated lock to the PR branch itself, so CI runs against the packages that would actually be installed (it needs a `LOCK_REFRESH_TOKEN` Dependabot secret; see `assets/dependencies.md`). It keeps every version that still satisfies `requirements.txt`, so only what changed moves. To regenerate it yourself, on a machine with [uv](https://docs.astral.sh/uv/):

```bash
uv pip compile requirements.txt --universal --python-version 3.13 --generate-hashes -o requirements.lock
```

Add `--upgrade` to take the newest allowed version of every package. To drop Python 3.13 or move to a newer Python once its wheels exist, change `--python-version` and run the command again. A weekly **Dependency audit** workflow (`.github/workflows/pip-audit.yml`) checks the lock against published security advisories.

The app itself also checks, on every startup, whether the packages actually installed in your virtual environment still match the pins in `requirements.lock`, and logs/notifies (Settings → Notifications) if they've drifted — for example if the lock was updated but `pip install --require-hashes -r requirements.lock` was never re-run. This catches drift regardless of how the server was last restarted.

When packages are out of date, **Restart Service** (Settings → System Updates & Power) installs them first and restarts only when that succeeds. A large upgrade such as PyTorch can take several minutes; the page shows the progress, and a second click does not start a second install. If the installation fails or times out the service is **not** restarted: the Settings warning stays and the notification gives the exact command to run in a shell on the server (`<venv>/bin/python3 -m pip install --require-hashes -r requirements.lock`), after which you restart the service.

Persisted scikit-learn models carry a version sidecar. After a scikit-learn upgrade, startup rejects incompatible artifacts and queues only their owning training jobs through APScheduler. Affected model families run sequentially, beginning within seconds of startup, while their inference paths remain unavailable until compatible artifacts are written. Pull Latest from GitHub does not apply an update that changes scikit-learn or XGBoost at once: it plans a **Scheduled Dependency Update** (pull, dependency reinstall, restart and the hours-long model retraining) for the first quiet stretch within 7 days, when no other long job is planned, and shows the time in Settings → System Updates & Power with an **Apply now** button. Until then the running models keep working. When several model families need retraining, the shortest runs first.

Settings → System Updates & Power also shows a **Restart pending** banner whenever the code on disk is newer than the code the running service started with — after Pull Latest from GitHub or a manual `git pull` — and clears it once the service restarts; until then, pages that depend on the update may fail. Pull Latest from GitHub restarts the service by itself after a pull that changed anything beyond documentation and tests (it holds off while a job, a backup restore or a dependency install is running and says so), then reloads the page when the service is back. A job that starts after the restart was accepted, for example during the dependency install, delays the restart until no job is running, for up to 6 hours. A manual `git pull` on the host needs a manual restart.

## **💻 Usage & The Web UI**

To start the server, simply run the main application file. The system will automatically build the SQLite database on its first boot.

`python main.py`

* Open your web browser and navigate to **http://localhost:8090** (or your server's IP address).  
* **Settings Tab:** Navigate to ⚙️ Settings to discover your Ghostfolio accounts, set up Nextcloud Talk webhooks, and tweak your algorithmic thresholds.  
* **Notifications Tab:** View a persistent ledger of all system-generated events (Earnings alerts, Insider trades, System maintenance). Filter by one or more event types at once (e.g. Crash and Moonshot together; the MCP button shows MCP Remote Access, Write Access and Talk Message notifications) and/or toggle Unread Only — your filter selection is remembered across visits.  
* **Ticker Search:** The **🔍 Search** box at the right end of the top navbar finds any ticker by symbol or by a word in the company name. It first lists matches from your own data (Portfolio, Watchlist and the market universe, tagged accordingly; an exact ticker first, then names and tickers that start with what you typed, Portfolio first within each group), then Yahoo Finance matches not already listed (tagged **Not tracked** when the dashboard does not follow them). Use the arrow keys and Enter, or click, to open the ticker's Stock Detail page; an untracked ticker opens a sparse page where you can press Refresh and add it to your Watchlist.  
* **Update Data:** Click **"↻ Update Analysis"** to trigger the background data engine manually, or rely on your configured APScheduler rules.  
* **Deep Dive:** Click on any ticker to view the detailed Quantamental analysis, interactive Plotly charts, and live algorithmic candlestick pattern overlays.

## **📱 Mobile-Responsive UI (Bootstrap 5 + DataTables Responsive)**

The interface uses **Bootstrap 5.3** with the **DataTables Responsive** extension so every page is usable on both a large desktop and a phone. All front-end libraries (Bootstrap, jQuery, DataTables + Responsive, Plotly, Mermaid) are **vendored locally** under `static/vendor/` — the self-hosted app does not depend on any CDN at runtime. On wide screens the full data set is shown; on narrow screens DataTables Responsive collapses the lowest-priority columns into an expandable per-row detail panel, so nothing is lost — only progressively hidden. The dark theme is reproduced through Bootstrap's CSS variables (no Sass build).

The portfolio page additionally adapts to narrow screens (≤ 768 px): the macro-index cards collapse to two compact rows of four (hiding UK 10Y Gilt and US 30Y Yield); the summary strip shows Total Investment, Market Value, and P&L in a three-column grid; the yield-threat bar stacks US above UK; and the holdings table shows only the five most essential columns (Ticker, Price, Change, Global Value, Global P&L). Tapping any row slides open a detail panel with Company Name, 50-day and 200-day trends, Sentiment, Score, Setups/Tags, and Signal — one row at a time.

On desktop, both the Portfolio and Watchlist tables offer a **🔖 Columns** picker (in the page toolbar) for choosing exactly which columns are visible, grouped by category — Fundamentals, Technicals, Classification, Scores, Targets, Risk (X-ray), Earnings Volatility, and Position Sizing — on top of the standard column set. Next to it, a **👁 Views** picker lets you save the current column selection and order (and any Advanced Filter, see below) as a named preset, apply it later with one click, and rename/overwrite/delete presets freely — deleting asks for confirmation first, and whichever saved view currently matches your live column selection, order and filter is marked "✓ Active" in the list. Both pages ship with 3 built-in views out of the box — Fundamentals & Quality, Technical Signals, and Position Targets — and you can add as many of your own as you like. All selections are saved per-page and follow you across browsers/devices. The table header also stays pinned to the top of the viewport while scrolling, using the browser's own scrollbar (no separate inner scroll area). Drag column headers with a mouse on desktop to rearrange them; Ticker stays visible and first. The order saves automatically per page, including hidden columns’ positions, and is restored when a saved View is applied. Dragging is disabled on narrow screens and for touch input. The Columns/Views controls and sticky header are desktop-only; on a phone the table keeps its normal Responsive collapse behavior described above.

Both pages also offer a **🔍 Advanced Filter** — next to the length control on the Portfolio page, next to **+ Add Ticker** on Watchlist — for building multi-condition row filters on top of the existing quick-filter dropdowns (Signal, Setup Tags, Score, Sector). Each condition picks any column (core or optional), an operator appropriate to that column's data type (numeric: `>`, `<`, `=`, between, is empty…; text: contains, equals…; date: before/after/on; boolean: is true/false), and a value. Once you have two or more conditions, a Match toggle lets you choose whether all of them must match (AND) or any one of them (OR) — e.g. "Low Target is not empty OR High Target is not empty" to list every ticker with any Position Target set. A filter built ad hoc (not saved to a view) stays applied only in that browser via local storage; saving it as a named View (via the Save Current action in the Views picker) persists it to your account so it's reapplied automatically whenever that view is selected.

## **🏠 Home Assistant & iFrame Integration (Embed Mode)**

If you want to display your Portfolio or Watchlist on an external dashboard (such as Home Assistant, MagicMirror, or Grafana), you can use the built-in **Embed Mode**.

By appending a simple URL parameter, the system will automatically hide the top navigation bar, title, timestamp, and action buttons, leaving only the ultra-compact data table and the search/filter controls. This makes it perfect for clean, edge-to-edge iframe integration.

**Embed URLs:**

* **Portfolio:** http://localhost:8090/portfolio?embed=true  
* **Watchlist:** http://localhost:8090/watchlist?embed=true

*(Note: Replace localhost with your actual server IP if hosting on a network device like a Raspberry Pi or NAS).*

**Avoiding the login screen (Embed Token):** a browser normally has no session cookie when loading an embedded iframe from a different origin (e.g. Home Assistant's own domain), so a plain `?embed=true` URL redirects to the login page inside the iframe instead of showing the dashboard. To skip login for embedded pages, generate an **Embed Token** from **Settings → User Account** and append it as an `embed_token` parameter:

* **Portfolio:** http://localhost:8090/portfolio?embed=true&embed_token=\<your-embed-token\>
* **Watchlist:** http://localhost:8090/watchlist?embed=true&embed_token=\<your-embed-token\>

The embed token only bypasses login for `GET` requests to the embeddable pages (`/portfolio`, `/watchlist`, `/stock/{ticker}`) when `embed=true` is also present — it grants no access to any other page or `/api/*` endpoint, unlike the API Key used by the Native Home Assistant Integration below, which is limited to that integration's own endpoints. Generating a new embed token immediately invalidates the old one. The token is shown only once, when it is generated — copy it then; Settings afterwards shows only that a token is set.

**Example Home Assistant Webpage Card Configuration:**
```
type: iframe
url: http://192.0.2.71:8090/portfolio?embed=true&embed_token=<your-embed-token>
aspect_ratio: 100%
```

*(Omit `&embed_token=...` if you're relying on an already-logged-in session in the same browser instead — see above.)*

### **Native Home Assistant Integration (Sensors)**

Beyond the iframe embed above, a dedicated companion project — [Stock Analysis Project](Stock_Analysis_Project_ha_integration/) — installs as a proper HACS custom component and pulls your portfolio totals (value, gain, FX-adjusted gain, Time-Weighted Return, dividends), per-account metrics, per-holding data (market value, gain, dividends, RSI, moving-average trend, earnings date, plus optional low/high price targets — settable from either Home Assistant or the app's own Position Targets box on the Stock Detail page), Pension/House account valuations, and market-wide macro/sentiment signals (Fear & Greed Index, Market Regime, US/UK market classification, US 10Y Treasury and UK 10Y Gilt yield threat level, US Treasury Auction Demand) straight into Home Assistant as native sensors, rather than an embedded webpage. It requires generating an API key from **Settings → User Account** in this app and pointing the integration at this instance's URL. It polls every cycle by default, including while the markets are closed; an opt-in setting in the integration's own config skips polling live-market-dependent data (portfolio/account/holdings) while both the UK and US markets are closed. See that project's own README for installation and entity details.

## **⚙️ Running as a Background Service (Linux)**

For a true production environment, you should configure the dashboard to run as a systemd background service. This ensures the app boots automatically, runs its internal APScheduler tasks flawlessly, and automatically recovers if it crashes.

### **1. Create the Socket File (recommended)**

A socket unit lets systemd own the dashboard's listening port, so the port stays open while the service restarts (Settings → Restart, a git-pull restart, a crash, or `systemctl restart`). Connections made during a restart wait in the kernel queue and the new process answers them, instead of the reverse proxy getting "connection refused" and returning a 502. This keeps a claude.ai connector connected when its token refresh lands in a restart (a failed refresh leaves the connector disconnected until it is re-paired in Settings → MCP Server), and Home Assistant and browsers see a short pause instead of errors.

`sudo nano /etc/systemd/system/stock_analysis_project.socket`

```
[Unit]
Description=Quantamental Stock Analysis Dashboard listening socket (kept open across restarts)

[Socket]
ListenStream=0.0.0.0:8090
NoDelay=true

[Install]
WantedBy=sockets.target
```

`ListenStream` must match `BIND_HOST` and `PORT` in `config.json`. The socket unit is optional: without it the app binds `BIND_HOST:PORT` itself, as before, and a restart leaves the port closed for the ~30-40 seconds the app takes to start.

### **2. Create the Service File**

Open your terminal and create a new systemd service file:

`sudo nano /etc/systemd/system/stock_analysis_project.service`

### **3. Add the Configuration**

Paste the following block into the file. 

**Important:** Replace yourusername with your actual Linux username, and verify the paths match where you cloned the repository.
```
[Unit]  
Description=Quantamental Stock Analysis Dashboard  
After=network.target
# Socket activation (omit these two lines if you skip the socket file)
Requires=stock_analysis_project.socket
After=stock_analysis_project.socket

[Service]  
User=yourusername  
UMask=0077  
WorkingDirectory=/home/yourusername/Stock_Analysis_Project

# Point explicitly to the Python executable inside your virtual environment  
ExecStart=/home/yourusername/Stock_Analysis_Project/venv/bin/python main.py

Restart=always  
RestartSec=2  
OOMPolicy=continue  
Environment="PYTHONUNBUFFERED=1"
Environment="HF_HUB_OFFLINE=1"

# Optional - uncomment only if a reverse proxy on a different machine forwards requests to the app (see below)
# Environment="FORWARDED_ALLOW_IPS=<proxy-ip>"

[Install]  
WantedBy=multi-user.target
```


**`HF_HUB_OFFLINE=1`:** the FinBERT sentiment model is loaded from the local Hugging Face cache at a pinned revision, and this setting stops the app from contacting the Hub on every load. On a fresh install, download the model once with the variable unset (`HF_HUB_OFFLINE=0 venv/bin/python -c "from huggingface_hub import snapshot_download; snapshot_download('ProsusAI/finbert', revision='<NLP_FINBERT_REVISION in constants.py>', allow_patterns=['*.json', '*.txt', 'model.safetensors'])"`), run as the service user, before starting the service. The filter fetches only the safetensors weights and tokenizer files (about 420 MB); the app refuses to load a pickle `.bin`. The model weights carry the CC BY-NC-SA 4.0 license (see Credits & Acknowledgments).

**`Requires=` / `After=` the socket:** the dashboard takes over the socket systemd holds (it logs "Starting Quantamental Web Server on the socket held by systemd") and the short `RestartSec=2` is enough because the socket, not the app process, holds the port. If you do not use the socket file, remove those two lines and use a longer `RestartSec` (for example 5).

**`OOMPolicy=continue`:** memory-hungry jobs (the weekly Global Model Training, the multi-ticker Tail Risk (VaR) Scans and the universe part of the nightly Quantamental Analysis Engine) run in a child process of the dashboard, so that running out of memory ends that job and not the web server. systemd's default (`stop`) stops the whole service when the kernel kills any process in it, which would undo that; `continue` only logs it. A killed web process is still restarted by `Restart=always`.

**Optional - `FORWARDED_ALLOW_IPS`:** the app only trusts the client address that a reverse proxy forwards (`X-Forwarded-For`) when the proxy connects from the same machine. Leave the line commented out if Nginx runs on the same machine as the dashboard. If the proxy runs on a different machine, uncomment it and set it to that machine's address (a comma-separated list is accepted); otherwise every visitor appears to come from the proxy, they share one login rate-limit bucket, and real client addresses never reach the logs. Never set it to `*`: any host that can reach the app could then forge its address. Changing it needs `sudo systemctl daemon-reload` and a restart of the service. If you use MCP Remote Access, Settings → MCP Server → Remote Access shows the current value and the address of the last request on the public host, the app logs a warning at startup when the value is `*` or not set, and Remote Access cannot be turned on while it is `*`.

### **4. Enable and Start the Service**

Run these commands to tell Linux to reload its service list, enable the socket and the app to start on boot, and spin the app up immediately (skip the socket line if you did not create the socket file):
```
sudo systemctl daemon-reload  
sudo systemctl enable --now stock_analysis_project.socket  
sudo systemctl enable stock_analysis_project  
sudo systemctl start stock_analysis_project
```

To confirm socket activation is in use, check that `sudo systemctl status stock_analysis_project.socket` shows `active (running)` (listening) and that the service log contains "Starting Quantamental Web Server on the socket held by systemd".

**Moving an existing install to the socket:** the running service already holds the port, so stop it first (`sudo systemctl stop stock_analysis_project`), update the service file as above, run `sudo systemctl daemon-reload`, enable the socket (`sudo systemctl enable --now stock_analysis_project.socket`), then start the service.

**Keeping the app stopped:** with the socket enabled, `systemctl stop stock_analysis_project` leaves the socket listening, and the next request starts the app again. To keep it down, run `sudo systemctl stop stock_analysis_project.socket stock_analysis_project`. If you change `PORT` or `BIND_HOST` in `config.json`, change `ListenStream` in the socket file to match, run `sudo systemctl daemon-reload` and restart the socket and the service.

### **🛠️ Useful Service Commands**

Once deployed as a service, you can manage the dashboard via the Web UI Settings tab, or using standard Linux commands:

* **Check if it's running:** `sudo systemctl status stock_analysis_project  `
* **Check the listening socket:** `sudo systemctl status stock_analysis_project.socket  `
* **Restart after manual code updates:** `sudo systemctl restart stock_analysis_project  ` (connections wait while the app restarts when the socket unit is enabled)
* **Stop the app and keep it stopped:** `sudo systemctl stop stock_analysis_project.socket stock_analysis_project  `
* **View live server logs:** `sudo journalctl -u stock_analysis_project -f`

## **🔒 Nginx Reverse Proxy & Security Headers**

For production deployments it is strongly recommended to place the dashboard behind an Nginx reverse proxy. This adds HTTPS termination and keeps the app's port off the network.

The app sends its own security headers (a Content-Security-Policy including `frame-ancestors`, `X-Content-Type-Options`, `Referrer-Policy`, `X-XSS-Protection`, `X-Robots-Tag`), so Nginx only needs to add HSTS. It also rejects any request whose `Host` header is not on its allow-list — before it will answer through your domain, add that domain under **Settings → Core System & Currencies → Allowed Hosts** (restart required; `localhost` is always allowed).

### **1. Basic Nginx Site Configuration**

Create a new site config (e.g. `/etc/nginx/sites-available/quantamental`):

```nginx
server {
    listen 443 ssl;
    server_name your.domain.com;

    ssl_certificate     /etc/ssl/certs/your_cert.pem;
    ssl_certificate_key /etc/ssl/private/your_key.pem;

    # Force HTTPS for 2 years (only add once SSL is confirmed working).
    # Every other security header is sent by the app itself.
    add_header Strict-Transport-Security "max-age=63072000; includeSubDomains; preload" always;

    # --- Proxy to the FastAPI app ---
    location / {
        proxy_pass         http://127.0.0.1:8090;
        proxy_set_header   Host              $host;
        proxy_set_header   X-Real-IP         $remote_addr;
        proxy_set_header   X-Forwarded-For   $proxy_add_x_forwarded_for;
        proxy_set_header   X-Forwarded-Proto $scheme;
    }
}

# Redirect plain HTTP to HTTPS
server {
    listen 80;
    server_name your.domain.com;
    return 301 https://$host$request_uri;
}
```

`proxy_set_header Host $host` matters: the app checks that header against **Allowed Hosts**.

**MCP Server behind a proxy:** if the `/mcp` endpoint goes through Nginx (or any reverse proxy, including the dedicated public MCP host in `assets/mcp_integration.md`), set its read and send timeouts to 90 seconds (`proxy_read_timeout 90s; proxy_send_timeout 90s;`). Some MCP tools, such as `find_candidates`, can take longer than 30 seconds when several calls arrive together; a proxy with a shorter timeout answers 504 (shown by the assistant as "Bad Gateway") while the app is still working. Keep it under any timeout of a tunnel or CDN in front of the proxy (about 100 seconds for Cloudflare). If the proxy runs on another machine, also set **Bind Host** to the server's LAN address and block the app's port from every client except the proxy.

Enable the site and reload Nginx:
```bash
sudo ln -s /etc/nginx/sites-available/quantamental /etc/nginx/sites-enabled/
sudo nginx -t
sudo systemctl reload nginx
```

### **2. Home Assistant iframe Embedding**

The `frame-ancestors` part of the app's Content-Security-Policy controls which external sites may embed the dashboard in an `<iframe>`. Without it, any website could embed your dashboard (clickjacking risk).

List every origin that needs to embed the app under **Settings → Core System & Currencies → Embed Frame Ancestors** (comma-separated, restart required) — both origins for Home Assistant if it is accessible via local IP **and** an external HTTPS domain, plus a local hostname if you use one:

```
http://192.0.2.x:8123, https://ha.domain.com, http://homeassistant.local:8123
```

The dashboard's own origin (`'self'`) is always included. Do not also add a `Content-Security-Policy` or `X-Frame-Options` header in Nginx: the browser would enforce both, and `X-Frame-Options` cannot list multiple origins.

### **3. Self-Signed Certificate (LAN only)**

If the dashboard is only accessible on your local network and you do not have a public domain, you can generate a self-signed certificate:

```bash
sudo openssl req -x509 -nodes -days 3650 -newkey rsa:2048 \
  -keyout /etc/ssl/private/quantamental.key \
  -out /etc/ssl/certs/quantamental.crt \
  -subj "/CN=quantamental.local"
```

Use these paths in the `ssl_certificate` / `ssl_certificate_key` directives above. Your browser will show a warning on first visit — add a permanent exception to dismiss it.

---

## **📚 Built-in Glossary**

Not a quantitative expert? The dashboard includes a built-in educational glossary page and interactive HTML tooltips that explain exactly what metrics like MACD Reversals, Relative Strength vs S&P 500, Bullish Engulfing patterns, and Peter Lynch PEG mean in plain English.

**🎓 Glossary Learning:** a spaced-repetition study mode, reachable via the Learn button next to the Glossary page header. Every glossary term becomes a study card, scheduled with a Leitner-box reinforcement system so weaker terms come up for review more often than ones you already know — starting with market fundamentals and building up to the app's more advanced engines and metrics. Progress (new/learning/strong/learned/weak) is tracked persistently; there are no points or scores to chase. An "Unlock All" checkbox lets you jump straight into any level out of order, and a "Study All Levels" checkbox lets Start Session itself pull new cards from locked levels once the current level runs out — both leave the underlying course order and unlock progress untouched.


## Support & Disclaimer

**⚠️ Disclaimer: Use at Your Own Risk**

This custom integration is a personal project and is provided strictly "as is" and without warranty of any kind. By choosing to install and use this integration, you acknowledge and agree to the following:

* **Personal Project Disclosure:** I am not a professional developer, nor do I specialize in finance or stock markets. The sole purpose of this repository is to assist me with managing my personal portfolio and to visualize data in ways that exceed Ghostfolio's native capabilities.
* **Coding Bias & Market Focus:** I mainly trade on the UK and US stock markets. As a result, the code contains specific logic to address issues unique to London-traded stocks (such as the "Pence vs. Pounds" glitch). While the integration is designed to work with other markets, it has not been tested for them. There may be unhandled errors related to local currency conversions or data formatting in other regions.
* **No Support Provided:** The author does not provide technical support, setup assistance, or troubleshooting guidance. 
* **No Liability:** The author takes absolutely no responsibility for any damage, data loss, misuse, system instability, or any other issues caused by the installation or operation of this software. This software is for informational and educational purposes only. It is not financial advice. The proprietary scoring system, candlestick recognition, and ATR Stop-Loss calculations are mathematical models, not guarantees of market performance. Always do your own due diligence before trading.
* **Community Driven:** You are free to fork, modify, and use this integration however you see fit. If you encounter bugs, you are welcome to submit a Pull Request, but do not expect immediate fixes or dedicated maintenance.

## **🙌 Credits & Acknowledgments**

[AI4Finance-Foundation:](https://github.com/AI4Finance-Foundation) A massive thank you for the architectural inspiration behind FinRL's market regime switching, and FinGPT's approach to robust NLP sentiment analysis.

[leorigasaki/stock-market-prediction-engine:](https://www.google.com/search?q=https://github.com/leorigasaki/stock-market-prediction-engine&authuser=1) Credit for the core mathematical inspiration governing the Time-Series Walk-Forward validation, feature extraction logic, and the structural foundation of the XGBoost/Random Forest soft-voting ensemble used in this project.

[namuan/trading-utils:](https://github.com/namuan/trading-utils/) Parts of this project's structural inspiration and specific script logic were adapted from this excellent repository. A huge thank you to the author for their open-source contributions to the quantitative trading community!

[ProsusAI/finbert:](https://huggingface.co/ProsusAI/finbert) The FinBERT model that scores news sentiment. It is not part of this repository; the app downloads it from Hugging Face. Its weights are licensed by their owner under [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/) (non-commercial, share-alike), which is separate from this project's license, and the model is provided without warranty. Anyone running this software is responsible for confirming their use complies with those terms.
