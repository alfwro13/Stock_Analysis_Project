# **📈 Quantamental Portfolio Dashboard**

Self-hosted web application that merges **Quantitative Analysis** (momentum, trend-following, candlestick patterns) with **Fundamental Analysis** (valuation, balance sheet health, market sentiment), enhanced by **Machine Learning** and **Institutional Tail-Risk Management**.

It runs on Linux, keeps your portfolio in its own Built-in Accounts (a native transaction ledger, with optional live sync from [Ghostfolio](https://ghostfol.io/)), takes market data mainly from Yahoo Finance, and serves an interactive dashboard built with FastAPI and Plotly.

Please note that this is a hobby project, not an investment platform.

Watchlist Dashboard:
<img width="1891" height="893" alt="watchlist_dash" src="https://github.com/user-attachments/assets/0ecfe656-45b0-46a9-bc7a-9b9ee3886536" />

Market Sentiment Page:
<img width="1891" height="941" alt="market_sentiment" src="https://github.com/user-attachments/assets/6a11d1ee-5e92-47be-ad5e-92592fc79224" />

Holding detailed view:
<img width="1891" height="847" alt="detailed_view" src="https://github.com/user-attachments/assets/bff422da-435a-4cbe-b152-7ad08b198bbd" />

## **✨ Core Features**

An overview only: the links lead to the full documentation, and the in-app Glossary explains every term in plain English.

**Prediction & Signals**
* **[Ensemble ML Prediction Engine](assets/ML_MODEL_DOCUMENTATION.md)** — XGBoost + Random Forest probability that a stock beats the median of its exchange over the next 10 trading days; not proven, shown as context.
* **Proprietary Scoring (−100 to +100)** — composite technical grade from moving averages, RSI, volatility contraction, MACD and OBV.
* **[Hierarchical Candlestick Recognition](assets/candlestick_pattern_engine.md)** and **[Pattern Detection](assets/pattern_detection.md)** — scored candlesticks plus a daily scan for swing patterns such as Head & Shoulders, flags, triangles and wedges.
* **Entry & Exit Zone Analysis** — Volume Profile and Keltner Channel, with **Position Targets** for your own buy/sell alerts.
* **[10-Day Price Range](assets/predicted_movers.md)** — where each price should finish 10 trading days ahead in about 8 of 10 cases (risk, not direction), with a record of how often it did.
* **[Score History & Forward Returns](assets/score_history.md)** — how past signals performed over 3, 6 and 12 months.
* **[Earnings Volatility](assets/earnings_volatility.md)** and **Analyst ratings & estimates** — post-earnings drift, the move options price in beside past earnings moves, EPS estimates and price targets.

**Risk & Portfolio Diagnostics**
* **[Institutional Tail-Risk Management](assets/risk_management.md)** — 1-day VaR and CVaR at 95% confidence.
* **[Portfolio X-ray](assets/portfolio_xray.md)** — beta, volatility, drawdown, concentration, and sector, country and currency exposure.
* **[Portfolio Heat Index (Risk Orchestrator)](assets/risk_orchestrator.md)** — one 0–100 risk score per account, with a Pre-Trade Check.
* **Risk-Based Position Sizing** — how much more of a ticker fits your own limits in one account, on the stock page and as Portfolio and Watchlist columns.
* **[Market Regime](assets/market_regime.md)** and **[Market Trap & Recovery Monitor](assets/bull_bear_trap_monitor.md)** — Bull/Chop/High Volatility classification, the VIX Percentile, and post-crash phases.
* **Macro Regime & Yield Curve Allocator** and **[interest-rate risk](assets/systematic_risk.md)** — warning-based economic regime labels, target mixes scored against your portfolio, yield threat levels, and **Yield vs Nominal GDP**.
* **Historical Stress Tester** — your portfolio through 2000, 2008, COVID-19 and 2022.
* **Forensic Screener**, **Reverse DCF** and **Bubble Radar** — accounting quality, the growth the price implies, and valuation euphoria.
* **[Sector-Relative Momentum](assets/sector_relative_momentum.md)**, **[Pairs Spread Monitor](assets/pairs_spread_monitor.md)** and **[FX Drag Analyzer](assets/fx_drag.md)** — strength against peers, price gaps between shares that move together, and the currency share of your returns.
* **Sovereign Debt Auction Monitor** — flags weak demand at US Treasury auctions.

**Portfolio & Accounts**
* **Built-in Accounts (Native Ledger)** — Trading, House, Pension and Watchlist accounts with FX-aware transactions, dividends, [CSV import/export](assets/csv_import_format.md), Auto Top-up, Pension Reminders, UK Treasury Bills and an Account Price Scraper.
* **Auto-Syncing Portfolio (Ghostfolio, opt-in)** — live holdings sync with selective account discovery.
* **[Portfolio Tearsheet](assets/performance_analytics.md)** and **Monte Carlo Wealth Simulator** — Sortino, Return / Worst Fall and drawdown analytics, and 10/20/30-year wealth projections.
* **Portfolio Optimizer** and **[Strategy Backtester](assets/strategy_backtester.md)** — suggested allocations with buy/sell amounts, and rule-based strategies replayed over stored price history.
* **[Seasonal Calendar](assets/seasonality.md)** — how often seasonal market windows have worked, and whether the result is convincing or folklore.
* **Watchlist Analytics & Selection Tools** — Quality Grade, report tags, heatmap and scatter chart.
* **[Columns, Views and Advanced Filter](assets/configurable_columns.md)** — choose, order, filter and save table layouts for Portfolio and Watchlist.
* **Change Period (1D/5D/1M/6M/YTD/1Y)**, **Pre-Market / After-Hours Prices**, **Custom Display Name Override** and **Ticker Notes**.

**Market Data & Alerts**
* **[Markets Page](assets/markets_page.md)** — indexes, commodities and FX, with **Sector & Industry Performance** and a **Seasonal Radar**.
* **Live Price Stream** — optional live prices for UK, US and EU tickers through LSE Data.
* **Yahoo Outage** — a long Yahoo Finance outage is shown on every page, and price alerts can run on backup prices.
* **[Zero-LLM Market Sentiment Pulse](assets/nlp_sentiment_architecture.md)** — local FinBERT scoring of news headlines, with an optional **Finviz News Fetcher** and **[Google News Fetcher](assets/google_news_fetcher.md)**.
* **Market Sentiment & Insider Tracking** — Fear & Greed, insider-buying alerts and **Analyst Action Alerts**.
* **[Market Reports](assets/reports_page.md)** — seven cross-universe screeners, plus US-wide **Insider Activity** with cluster buys.
* **Crash & Moonshot Alerts**, **[Dip Radar — Intraday Bottom Finder](assets/intraday_dip_radar.md)**, **[Isolation Forest Anomaly Detection](assets/anomaly_detection.md)** and the **[AI Sector Contagion Monitor](assets/ai_contagion_monitor.md)** — intraday monitoring during market hours.
* **[Market Volatility](assets/market_regime.md)** and **ETF Price Predictor** — Normal/Raised/Extreme level for the US and UK, and next-session ETF open estimates.
* **Nextcloud Talk Integration** & **Unified Notification Settings** — route each job and alert to the log, the app or Nextcloud Talk.

**Platform & Infrastructure**
* **[Multi-Dimensional Data Engine](assets/system_architecture.md)** — daily, intraday and fundamentals data from Yahoo Finance, with optional [Yahoo sign-in, Finviz and LSE Data sources](assets/settings_guide.md#data-sources) filling gaps. Weekly US Fundamentals stores Finviz's figures of US stocks, which stand in, [recalculated to Yahoo's definitions](assets/figure_definitions.md), while Yahoo's are missing, and measures every week how far the sources lie apart.
* **[Built-in Task Scheduler](assets/settings_guide.md#jobs-and-schedules)** — no external cron, with a **Workflow Monitor**, **Job Scheduling Timeline** and **Resolve Conflicts**.
* **[MCP Server](#-mcp-server)** — lets an AI assistant query your dashboard.
* **[Freetrade Broker Integration](assets/freetrade.md)** — flags which tickers Freetrade offers, with optional **Freetrade Data Enrichment**.
* **Backup & Recovery** — scheduled archives to a local folder or [NFS share](assets/nfs_backup_setup.md), with checksum-verified restore.
* **Crash-Proof Local Storage & Maintenance** — SQLite and Parquet storage with weekly pruning.
* **[System Configuration Check, Data Providers & Connectors, Fundamentals Freshness and Process Memory Telemetry](assets/settings_guide.md#system-diagnostics)** — daily configuration checks, the health of every outside service with a warning when one fails or goes quiet, data age and memory use.
* **Mobile-Responsive UI** — every page works on a desktop and a phone; all front-end libraries are served locally, without a CDN.

## **🚀 Installation & Setup**

### 1. Install

You need **Python 3.13 or higher**.

```bash
git clone https://github.com/alfwro13/Stock_Analysis_Project.git
cd Stock_Analysis_Project
python3 -m venv venv
source venv/bin/activate
pip install --require-hashes -r requirements.lock
python main.py
```

The first start creates `config.json` and the SQLite database.

### 2. Sign in and configure

1. Open **http://localhost:8090** (or your server's IP address) and sign in as `admin` / `changeme`. You are asked to set a new password straight away.
2. In **⚙️ Settings**, set your `BASE_CURRENCY` (e.g. GBP, USD, EUR), so that foreign assets are converted correctly.
3. Add your holdings under **Accounts**, by hand or by CSV import, or connect an existing Ghostfolio in Settings.

The [Settings Guide](assets/settings_guide.md) covers the other options, including data sources, logging, network hardening, credentials and password reset.

### 3. Train the models (cold start)

First load the market universe: in **Settings → 🌍 Market Universe Pipeline → Index Constituents Scraper**, click **"⬇️ Run Scrape Now"** and wait for it to finish. Then, in **Settings → 🧠 Machine Learning & AI Engine**, click **"▶️ Run Backfill Now"**: it downloads 2 years of daily data for your tickers plus a random sample of up to 500 market-universe stocks. When the Notifications tab reports it finished, click **"▶️ Run Training Now"** in the same card. ML predictions appear after the next **Daily ML Inference** run (or its **"▶️ Run Inference Now"** button).

After that the scheduled jobs keep everything up to date. Click **"↻ Force Update Analysis Models"** (**Settings → Background Automation Schedulers**) to run the data engine by hand, or any ticker for its detailed analysis.

## **⚙️ Running as a Background Service (Linux)**

For permanent use, run the dashboard as a systemd service, ideally with a socket unit that keeps the port open during restarts, and put it behind an HTTPS reverse proxy. The [Deployment Guide](assets/deployment.md) has the unit files, the service commands and the Nginx configuration.

## **🔄 Updating**

**Settings → System Updates & Power → Pull Latest from GitHub** pulls the code and restarts the service when more than documentation and tests changed (a scikit-learn or XGBoost update is scheduled for a quiet time instead). If packages have changed, **Restart Service** installs them first. See [System Updates & Power](assets/settings_guide.md#system-updates--power) for the details and the [Dependency Reference](assets/dependencies.md) for the lock file and automated dependency pull requests.

## **🏠 Home Assistant & iFrame Integration**

* **Native sensors:** the companion [Home Assistant integration](https://github.com/alfwro13/Stock_Analysis_Project_ha_integration) (HACS custom component) brings portfolio totals, accounts, holdings, price targets and market signals into Home Assistant. It needs an API key from **Settings → User Account**.
* **Embed Mode:** add `?embed=true` to the Portfolio or Watchlist URL to show only the table and its filters in an iframe. See [Embed Mode](assets/deployment.md#embed-mode) for the token that avoids the login screen and for the origins allowed to embed the app.

## 🤖 MCP Server

An `/mcp` endpoint lets an AI assistant such as Claude Code answer questions about your accounts, risk, Watchlist, news and markets, using your own [investment policy](assets/investment_policy_template.md) and ready-made prompts and skills.

* **Off by default**, with two separate switches in **Settings → MCP Server**: **Local/LAN Access** with a named key per computer, and **Remote Access** for claude.ai and the Claude apps.
* **Read-only unless you allow more.** Watchlist and Position Target changes, Dip Radar monitors, Talk messages and ticker research each need their own permission, are limited, and are logged. The assistant can also log a suspected data problem for you to review.

Before enabling Remote Access, follow the [go-live runbook](assets/mcp_integration.md#go-live-runbook). Setup, tools and security are in the [MCP Server documentation](assets/mcp_integration.md).

## **📚 Documentation**

| Topic | Where |
|---|---|
| Every metric, signal and term in plain English | In-app **Glossary**, with **[🎓 Glossary Learning](assets/glossary_learning.md)**, a spaced-repetition study mode |
| Settings and everyday use | [Settings Guide](assets/settings_guide.md) |
| systemd, Nginx, certificates, embedding | [Deployment Guide](assets/deployment.md) |
| Locked out, or rebuilding the database | [Recovery Guide](assets/system_recovery_and_architecture.md) |
| How the system fits together | [System Architecture](assets/system_architecture.md), [Database Schema](assets/db_schema_and_architecture.md) |
| REST endpoints | [API Reference](assets/api_reference.md) |
| Chart setups | [Golden Cross](assets/golden_cross_framework.md), [Volatility Contraction Pattern](assets/Volatility_Contraction_pattern.md) |
| Everything else | [`assets/`](assets/) |


## Support & Disclaimer

**⚠️ Disclaimer: Use at Your Own Risk**

This is a personal project and is provided strictly "as is" and without warranty of any kind. By choosing to install and use this software, you acknowledge and agree to the following:

* **Personal Project Disclosure:** I am not a professional developer, nor do I specialize in finance or stock markets. The sole purpose of this repository is to assist me with managing my personal portfolio and to visualize data in ways that exceed Ghostfolio's native capabilities.
* **Coding Bias & Market Focus:** I mainly trade on the UK and US stock markets. As a result, the code contains specific logic to address issues unique to London-traded stocks (such as the "Pence vs. Pounds" glitch). While the software is designed to work with other markets, it has not been tested for them. There may be unhandled errors related to local currency conversions or data formatting in other regions.
* **No Support Provided:** The author does not provide technical support, setup assistance, or troubleshooting guidance.
* **No Liability:** The author takes absolutely no responsibility for any damage, data loss, misuse, system instability, or any other issues caused by the installation or operation of this software. This software is for informational and educational purposes only. It is not financial advice. The proprietary scoring system, candlestick recognition, and ATR Stop-Loss calculations are mathematical models, not guarantees of market performance. Always do your own due diligence before trading.
* **Community Driven:** You are free to fork, modify, and use this software however you see fit. If you encounter bugs, you are welcome to submit a Pull Request, but do not expect immediate fixes or dedicated maintenance.

## **🙌 Credits & Acknowledgments**

[AI4Finance-Foundation:](https://github.com/AI4Finance-Foundation) A massive thank you for the architectural inspiration behind FinRL's market regime switching, and FinGPT's approach to robust NLP sentiment analysis.

[leorigasaki/stock-market-prediction-engine:](https://github.com/leorigasaki/stock-market-prediction-engine) Credit for the core mathematical inspiration governing the Time-Series Walk-Forward validation, feature extraction logic, and the structural foundation of the XGBoost/Random Forest soft-voting ensemble used in this project.

[namuan/trading-utils:](https://github.com/namuan/trading-utils/) Parts of this project's structural inspiration and specific script logic were adapted from this excellent repository. A huge thank you to the author for their open-source contributions to the quantitative trading community!

[ProsusAI/finbert:](https://huggingface.co/ProsusAI/finbert) The FinBERT model that scores news sentiment. It is not part of this repository; the app downloads it from Hugging Face. Its weights are licensed by their owner under [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/) (non-commercial, share-alike), which is separate from this project's license, and the model is provided without warranty. Anyone running this software is responsible for confirming their use complies with those terms.
