# constants.py — single source of truth for every threshold shared across modules.

# ── ML prediction ─────────────────────────────────────────────────────────────
PREDICTION_HORIZON_DAYS     = 10    # trading days ahead of the signal date T: the 10-Day Price Range runs from the T close, the classifier's label from a T+1 entry, both to the T+10 close
ML_LABEL_MAX_LATE_SESSIONS  = 5     # a label whose exit lies more than PREDICTION_HORIZON_DAYS plus this many exchange sessions after its date is dropped: the ticker's stored rows have a hole there, so its return covers a longer period
ML_LABEL                    = "beats_exchange_median_10d_rank_beta"  # positive = 10-day return above that date's median on the ticker's own exchange (a pooled median labels one market beating another), scored through the exchange-rank Beta calibration; stored on the model so a label or calibration change forces a retrain
ML_FEATURES                 = "exchange_zscore_mom_12_1_signal_close"  # features z-scored within each date's exchange cross-section, 12-1 momentum, band return measured from the signal date's close; stored on the Q10/Q50/Q90 models so a change of feature or target basis forces a retrain
ML_EXCHANGE_MIN_TICKERS     = 100   # an exchange with fewer tickers on a date is labelled, z-scored and ranked against that date's whole cross-section (a 1-4 ticker exchange has no median or rank of its own)
ML_CONFIDENCE_BASE_RATE     = 50.0  # share (%) of positive labels by construction
ML_CONFIDENCE_HIGH          = 55.0  # logged score spread, passed by roughly the top 5-10% of out-of-sample scores
ML_CONFIDENCE_LOW           = 45.0  # logged score spread, roughly the bottom 5-10% of out-of-sample scores

# ── Earnings Volatility drift prediction ───────────────────────────────────────
EARNINGS_DRIFT_HORIZONS = (1, 5, 20)  # trading days after earnings for signed drift stats + predictions
IMPLIED_MOVE_REASONS = {  # earnings_volatility.implied_move_reason: why implied_move_pct is NULL
    "no_quote": "no option that expires after the report has a bid and an ask on both sides at the strike nearest the share price",
    "stale_price": "the newest stored share price is more than one session old",
    "unusable_price": "the option prices do not fit the share price",
    "no_extra_move": "the option prices hold no more movement than ordinary days",
    "pending": "not calculated yet; the next Earnings Volatility Engine run fills it",
}

DAILY_BAR_COLUMNS = ("Open", "High", "Low", "Close", "Volume")  # the bars prepare_daily_history() leaves in every ticker's data/historical file (plus DAILY_DIVIDEND_COLUMN when the download carried it)
PLAUSIBLE_DIVIDEND_SHARE = (0.001, 0.1)  # of the close before the ex-date: of two amounts that differ 100-fold, the one nearer to 1% of the price is right
DAILY_DIVIDEND_COLUMN = "Dividends"  # Yahoo's per-share dividend on its ex-date bar (0.0 otherwise), kept next to the bars when the download carried it: its presence means Yahoo has already folded that dividend into the earlier closes
RANGE_SCALE_CHANGE_RATIO = 1.08  # a stored close this many times above or below the close a price range was logged with means a split or unit change since; the dividends of a range's ten days stay below it
PRICE_STEP_RATIO = 1.2  # stored closes this many times off the history file's scale show a split or unit change; ordinary dividend adjustments between two neighbouring rows, and most one-day moves, stay below it
LOGGED_OUTCOME_MAX_WAIT_DAYS = 30  # an outcome across a price jump that the history file cannot explain by then is closed without a result
LOGGED_PRICE_CLOSE_MAX_AGE_DAYS = 7  # a price logged on a day without a session belongs to the newest stored close at most this many days older
DIVIDEND_ADJUST_MAX_FRACTION = 0.15  # a not-yet-booked dividend implying a larger share of the previous close is taken as a unit or currency mix-up in the fundamentals dump and left unapplied
DIVIDEND_BOOKED_WINDOW_DAYS = 3  # calendar days either side of the dump's ex-date in which a stored dividend counts as that dividend (the dump's UTC date can sit a day off the exchange's)
QUANT_SCAN_ALWAYS_TICKERS = ("SPY",)  # the ML benchmark and regime proxy: its file is read by features although it is no universe listing

# ── Market regime classification ───────────────────────────────────────────────
REGIME_EXTREME_VOL  = 35.0  # annualised vol % at or above which Market Volatility = Extreme
REGIME_RAISED_VOL   = 20.0  # annualised vol % at or above which Market Volatility = Raised
HMM_CACHE_MIN_ROWS = 252  # SPY_hmm.parquet with fewer bars is rebuilt from a full fetch
HMM_CACHE_MAX_GAP_DAYS = 10  # calendar days between consecutive bars; the longest real closure is about 5
HMM_CACHE_MAX_ABS_LOG_RETURN = 0.25  # a larger one-day SPY log return is a bad bar (the worst S&P 500 day on record, 19 Oct 1987, was about -0.23)
HMM_MIN_STATE_FRACTION = 0.05  # a Price-Action HMM state covering less of the path is a degenerate fit and is not stored

# ── RSI bands ─────────────────────────────────────────────────────────────────
RSI_HEALTHY_MIN         = 40.0  # scoring model: RSI "room to run" lower bound
RSI_HEALTHY_MAX         = 65.0  # scoring model: RSI "room to run" upper bound

# ── Composite score → Quant Score Band ────────────────────────────────────────
# (lowest score, band), best first. The names describe the number: the score showed no relation to later returns in liquid shares, so it is no buy or sell verdict.
QUANT_SCORE_BANDS = (
    (40, "HIGH TECHNICAL SCORE"), (20, "MODERATE TECHNICAL SCORE"), (0, "LOW TECHNICAL SCORE"), (float("-inf"), "NEGATIVE TECHNICAL SCORE"),
)
FUNDAMENTAL_SCORE_BANDS = (  # stocks scored on fundamentals alone, 0 to 100
    (70, "STRONG FUNDAMENTALS"), (50, "GOOD FUNDAMENTALS"), (30, "MIXED FUNDAMENTALS"), (10, "WEAK FUNDAMENTALS"), (float("-inf"), "POOR FUNDAMENTALS"),
)
FUNDAMENTAL_SCORE_MIN_INPUTS = 4  # of the six inputs; with fewer the band is INSUFFICIENT_DATA, because a missing input would read as a bad one
INSUFFICIENT_DATA = "INSUFFICIENT DATA"
NO_NEW_PRICE_MAX_SESSIONS = 5  # a share whose newest daily bar is more exchange sessions old gets no Quant Score
COMPOSITE_SCORE_MAX = 100  # stock_signals.composite_score is clamped to -COMPOSITE_SCORE_MAX..+COMPOSITE_SCORE_MAX

# ── Data freshness thresholds (UI staleness badge) ────────────────────────────
FRESHNESS_MODEL_WARN_DAYS   = 7   # model file older than this → amber
FRESHNESS_MODEL_STALE_DAYS  = 14  # model file older than this → red
FRESHNESS_PRICES_WARN_DAYS  = 3   # trading days (NYSE or home exchange open) since the latest bar → amber; weekends and holidays don't count
FRESHNESS_PRICES_STALE_DAYS = 5   # trading days since the latest bar → red

# ── Macro calendar and Macro Regime label ─────────────────────────────────────
MACRO_HIGH_IMPACT           = 'High'  # macro_calendar also stores Medium rows and the Low-rated US Unemployment Claims for display; alerts and AI prompts read High only
MACRO_RELEASE_HISTORY_YEARS = 3     # past releases counted, and backfilled once from LSE Data
MACRO_RELEASE_BACKFILL_END_DAYS = 30  # the backfill stops this many days back, clear of the days the calendar shows and alerts read
MACRO_RELEASE_MIN_RESULTS   = 12    # results with both a forecast and an actual before a release type shows how often it came in above forecast
MACRO_RELEASE_MIN_MOVES     = 5     # measured SPY moves before a release type shows their median and range

# ── Price-Action HMM ──────────────────────────────────────────────────────────
PRICE_HMM_N_STATES          = 3     # hidden states ordered by volatility: 0=Bull, 1=Chop, 2=High Volatility
PRICE_HMM_N_ITER            = 100   # EM iterations for GaussianHMM.fit()

# ── Anomaly percentile and VIX percentile ────────────────────────────────────
ANOMALY_MIN_PAST_DAYS = 60            # earlier days a day needs before its Anomaly Score (a percentile) is stored
ANOMALY_ALERT_REARM_GAP = 0.03        # an Anomaly alert re-arms once its percentile is this far below the alert level
ANOMALY_ALERT_MIN_PAST_DAYS = 100     # earlier days an Anomaly alert needs: with fewer, the top 2% is one or two days
VIX_YEAR_SESSIONS = 252               # sessions in the past-year VIX percentile, and the fewest any VIX percentile rests on
VIX_ELEVATED_PERCENTILE = 0.80
VIX_ALERT_PERCENTILE = 0.95
VIX_ALERT_SESSIONS = 2                # sessions in a row at the alert percentile, over which the S&P 500 must also have fallen

# ── Price Alerts Off ─────────────────────────────────────────────────────────
PRICE_ALERT_BLIND_SCANS = 3       # scans in a row without any current price, while a market is open, before one notice says the price alerts are off
PRICE_ALERT_BACKUP_MAX_AGE_SECONDS = 1800  # oldest stored backup price a price alert may use
PRICE_ALERT_MIN_TICKERS = 3       # tickers with an open market such a scan needs: one or two thin tickers can go hours without a trade while the source is fine

# ── Position Target alerts (HoldingLimit) ─────────────────────────────────────
HOLDING_LIMIT_REARM_PCT  = 0.01   # a fired target re-arms once price is back inside it by this fraction (oscillation at the target stays quiet)
HOLDING_LIMIT_REFIRE_PCT = 0.05   # while breached, fires again each time price is this fraction beyond the last alert price

PENSION_BENCHMARK_WATCHLIST_TICKERS = ("URTH", "VWRL.L")
PENSION_BENCHMARK_WATCHLIST_NOTE = (
    "Used for the Pension benchmark chart. Keep this ticker on the Watchlist so its price history updates nightly."
)

SCHEDULER_RUN_HISTORY_LIMIT = 20  # runs kept per job in scheduler_run_history; avg_duration_sec is the mean of the successful ones

DEPENDENCY_INSTALL_TIMEOUT_SECONDS = 1800  # a torch upgrade pulls several GB of CUDA wheels; the old 300 s limit killed it mid-download
GC_GEN0_THRESHOLD = 2000  # allocations before a young collection (the interpreter default)
GC_GEN1_THRESHOLD = 10  # gen-0 collections before a gen-1 collection (the interpreter default)
GC_GEN2_THRESHOLD = 50  # gen-1 collections before a full collection; the default 10 ran a 325-600 ms full pass about twice an hour over a multi-million-object heap
GC_FIRST_REFREEZE_HOURS = 1  # uptime at which the caches filled after start-up are frozen too; full collections reach their final length within the first hour
GC_REFREEZE_INTERVAL_HOURS = 24  # then once a day, because data reloaded since is scanned again
GC_SLOW_FULL_COLLECTION_SECONDS = 0.1  # a full collection longer than this is logged at INFO
GRACEFUL_SHUTDOWN_SECONDS = 30  # open requests uvicorn waits for on a restart before cancelling them
DEPENDENCY_INSTALL_RESUME_RETRIES = 10     # pip --resume-retries: re-attempts for an interrupted wheel download
MODEL_BREAKING_PACKAGES = ("scikit-learn", "xgboost")  # a change makes every persisted model of theirs unloadable until retrained
SCHEDULED_UPDATE_INSTALL_ALLOWANCE_SEC = 1800  # pip install plus restart, on top of the Global Model Training run
SCHEDULED_UPDATE_TRAINING_FALLBACK_SEC = 18000  # Global Model Training length assumed before it has a recorded run
SCHEDULED_UPDATE_TRAINING_MARGIN = 1.2
SCHEDULED_UPDATE_HEAVY_JOB_MIN_SEC = 300  # jobs this long or longer must not overlap the update; shorter ones run beside it
SCHEDULED_UPDATE_HORIZON_DAYS = 7
JOB_HANG_MIN_SECONDS = 6 * 3600     # a run in progress counts as hanging for MCP freshness only after this long
JOB_HANG_DURATION_FACTOR = 3       # and after this many times the job's average duration
MARKET_PULSE_FETCH_LIMIT_SECONDS = 180  # a Market Pulse fetch starts no further Yahoo batch or single-ticker retry after this long
RESTART_WAIT_POLL_SEC = 60         # a restart postponed for a running job checks this often whether it can go ahead
RESTART_WAIT_MAX_SEC = 6 * 3600    # and gives up after this long
SCHEDULED_UPDATE_RETRY_SEC = 600  # wait before trying again when a job is still running at the planned time

CACHE_REFRESH_AWAIT_TIMEOUT_SECONDS = 30  # longest a request or job thread waits on an awaited cache refresh; an unbounded wait on a stuck Yahoo call exhausts the web worker pool (rule 10)
HA_REFRESH_WAIT_SECONDS = 15  # Home Assistant's Refresh Data waits this long on a running price fetch; the integration ends the call after 30 s in total
SINGLE_TICKER_REFRESH_WAITS = 2  # Refresh Values waits this many CACHE_REFRESH_AWAIT_TIMEOUT_SECONDS periods on a running price fetch before continuing on stored data
SINGLE_TICKER_REFRESH_BUDGET_SECONDS = 75  # Refresh Values starts no further step after this, so the synchronous request ends inside the reverse proxy's 90 s read timeout

UNIVERSE_HISTORY_MIN_BATCH_SECONDS = 75  # a 250-ticker universe-history batch takes at least this long (about 3.3 tickers/s): Yahoo lets a burst of about 1,500 history requests through, then sustains only about 3.4/s, and each 429 pauses every Yahoo request of the app
DEAD_QUOTE_MIN_BARS = 20           # consecutive zero-volume daily bars at one close that make a history a dead quote
DEAD_QUOTE_LOOKBACK_BARS = 21      # a dead quote that ended within this many bars leaves too few real bars for RSI-14 and the 21-day average
UNIVERSE_HISTORY_MAX_GAP_REPAIRS = 250   # most US tickers one universe-history run downloads again for missing sessions or a lasting price jump (one batch); when more need it, those with a price jump go first, then the most traded
UNIVERSE_REPAIR_MAX_LOST_BARS = 5        # a repaired answer with fewer price jumps is taken even when it is up to this many bars shorter
DAILY_HISTORY_HOLD_MAX_NEW_BARS = 5      # an answer that brings a price jump the stored history lacks is not written until it holds more than this many bars after the stored ones
RECENT_BARS_SESSIONS = 10                # newest daily bars per ticker kept as Yahoo supplied them (data/recent_bars), and the sessions checked for a market-wide gap
SESSION_LOSS_MIN_SHARE = 0.20            # share of a market's tickers without a session that counts as Yahoo leaving out the whole session; ordinary days stay under 7%
SESSION_LOSS_MIN_TICKERS = 50            # a market with fewer answered tickers is not judged
UNIVERSE_HISTORY_SETTLE_SECONDS = 60     # pause after the 429 cooldown before the next universe-history batch; the limit outlasted a bare 60 s cooldown
UNIVERSE_HISTORY_MIN_WRITTEN = 0.99      # a universe-history refresh that writes a smaller share of its pool raises the degraded-refresh alert; a healthy night writes all but a handful of dead symbols
UNIVERSE_HISTORY_REJECTED_SESSIONS = 5   # a universe ticker whose Yahoo prices are impossible is notified each time its stored history falls this many more sessions behind (5, 10, 15 ...); it earns no blacklist strike
UNIVERSE_HISTORY_EMPTY_NIGHTS_TO_BLACKLIST = 5  # consecutive counted nights a universe-history ticker may come back without a usable bar before it is blacklisted and purged; a night with a 429 trip or a degraded write neither counts nor resets
FUNDAMENTALS_REFRESH_DAYS = 6  # a Yahoo .info dump older than this is due; under a week, so a weekly run always refetches it
FUNDAMENTALS_OVERDUE_DAYS = 10  # Fundamentals Freshness calls a dump older than this Overdue: with a Mon-Fri Quantamental Analysis Engine the longest healthy age is about 9 days, so an older dump means a refresh failed
MARKET_CAP_BATCH_SIZE = 200  # symbols per Yahoo quote request; about 40 requests cover the universe
MARKET_CAP_MAX_FAILED_BATCHES = 3  # the nightly market cap step then stops and the stored values stay
FUNDAMENTALS_MAX_AGE_DAYS = 21  # past this no reader serves a dump's figures; allows two weeks of failed retries after it falls due
FUNDAMENTALS_DEGRADED_MIN_DUMPS = 10  # Fundamentals Refresh Degraded warns at this many Overdue, Expired or missing Portfolio/Watchlist or index dumps: one failed night or a few dead symbols stay under it
EX_DIVIDEND_STALE_DAYS = 365  # a past ex-dividend date older than this on a ticker with no dividend yield is Yahoo's leftover from a dividend long stopped (AMD 1995), stored as NULL
FUNDAMENTALS_IDENTITY_KEYS = ("shortName", "longName", "quoteType", "currency", "financialCurrency", "sector", "category", "country", "website")  # what an over-age dump still answers: without them a ticker's name, type, currency, sector and country read as missing
FUNDAMENTALS_REFRESH_SETTLE_SECONDS = 60  # pause after the 429 cooldown before the fundamentals refresh continues
FUNDAMENTALS_REFRESH_MAX_RATE_LIMITS = 2  # the fundamentals refresh stops for the night at this many 429 trips
FUNDAMENTALS_REFRESH_RUNS_RETENTION_DAYS = 90  # fundamentals_refresh_runs rows older than this are pruned by the maintenance job
FUNDAMENTALS_FRESHNESS_LIST_MAX = 200  # the Fundamentals Freshness attention list shows at most this many tickers, oldest first
PRICE_TO_BOOK_MISMATCH_FACTOR = 20  # Yahoo's priceToBook this many times off trailing P/E x ROE means book value and price are for different share classes (BRK-B); real outliers such as tiny-equity MTD stay within a few times
EXTENDED_CHANGE_MAX_BASE_GAP_PCT = 2.0  # Yahoo measures the pre/post-market change from a base up to about 0.4% off the regular price it sends; a wider gap (a split or a stale regular price) keeps Yahoo's change
QUOTE_CHANGE_TOLERANCE_PCT = 0.5  # a Yahoo regularMarketChange within this many percent of regularMarketPreviousClose (of its size) from the negative of it is the glitch that sent -19.92 for a 19.92 previous close; any other disagreement is left to Yahoo's fields, because regularMarketPreviousClose is sometimes a session stale (^AXJO, ^HSI, DX-Y.NYB)

QUOTE_CLOSE_GRACE_SECONDS = 900  # a cached quote taken this close before its exchange's close still counts as that session's last one: the intraday scan runs every 10 minutes and stops at the close, so its final quote is up to 10 minutes short of it
NEXT_SESSION_QUOTE_GAP_SECONDS = 4 * 3600  # a quote made this long after a stored price's own time is from a later session: London trades reported late are stamped up to about 70 minutes after the close
PRICE_BEHIND_GRACE_HOURS = 18  # hours after an exchange's close before a stored price without that close counts as old: a Tokyo close waits about 16 hours for the evening Quantamental Analysis Engine

PORTFOLIO_TOTALS_CACHE_MAX_AGE_SECONDS = 600 # GET /api/accounts/portfolio-totals and /holdings-list treat its answer as current this long, even when no input changed
PORTFOLIO_TOTALS_STALE_MAX_AGE_SECONDS = 1800  # a price, FX or snapshot change, or an expired answer, is served while a background recompute runs, but never older than this (LR-10)

# ── Request input limits (SEC 23/27) ──────────────────────────────────────────
CSV_IMPORT_MAX_BYTES        = 2 * 1024 * 1024  # transactions CSV upload
CSV_IMPORT_MAX_ROWS         = 5000             # data rows in one transactions CSV
CSV_IMPORT_MAX_TICKERS      = 200              # unique tickers in one CSV: each unknown one costs up to 2 live Yahoo lookups
MARKET_PULSE_MAX_TICKERS    = 2_000            # `tickers` of POST /api/market-pulse: every Portfolio or Watchlist ticker of one page
PRICE_CSV_MAX_CHARS         = 500_000          # price-history CSV body
PRICE_CSV_MAX_ROWS          = 10_000
ACCOUNT_NAME_MAX_CHARS      = 100              # AccountBody.name
TICKER_SEARCH_MAX_CHARS     = 100              # `q` of GET /api/ticker-search and GET /api/ticker-quick-search
TICKER_QUICK_SEARCH_RESULTS = 8                # local matches the navbar Search lists before Yahoo matches
FREETRADE_SYMBOL_MAX_CHARS  = 32               # Freetrade sitemap symbol and Yahoo ticker of POST /api/universe/freetrade-mapping
DATA_SOURCE_API_KEY_MAX_CHARS = 200           # API key of a Data Sources source (POST /api/data-sources/{source}/api-key)
TIMELINE_OVERRIDES_MAX_CHARS = 4000            # `overrides` JSON of GET /api/workflow-monitor/timeline (proposed start times, job id -> HH:MM)
MCP_KEY_NAME_MAX_CHARS    = 60               # name of an MCP connection: a key (McpKeyBody.name) or a Remote Access app (McpConnectionName.name)
MCP_KEYS_MAX                = 20               # MCP Server keys that can exist at once
MCP_KEY_LAST_USED_WRITE_SECONDS = 60           # an MCP key's last-used time is written at most this often
INVESTMENT_POLICY_MAX_CHARS = 50_000           # data/investment_policy.md served by the MCP Server; a longer file is refused, not cut
POSITION_SIZING_INDEX_FUNDS_MAX = 200           # funds marked as broad index funds in POSITION_SIZING.INDEX_FUNDS
POSITION_SIZING_GROUP_MAX_CHARS = 40            # index group name of one of them
ACCOUNT_SCOPE_MAX_CHARS = 64                   # `account_id` scope in a request body ("all", "acct:N" or a Ghostfolio UUID)
MCP_ACCOUNT_SCOPE_MAX_CHARS = ACCOUNT_SCOPE_MAX_CHARS               # `account` argument of the MCP Server tools ("all", "acct:N" or a Ghostfolio UUID)
MCP_TICKER_MAX_CHARS        = 64               # `ticker` argument of the MCP Server tools (same bound as utils.safe_ticker_filename)
MCP_ALERTS_MAX_DAYS         = 30               # `days` of get_alerts: system_notifications is pruned after 30 days, so a longer window adds nothing
MCP_ALERTS_MAX_ROWS         = 50               # rows returned per source by get_alerts with a ticker or alert_id
FORENSIC_ALERT_ENGINE       = "Forensic"       # alert_state.engine of the Forensic Accounting Alert ledger; its job is monthly, so the 7-day alert_state prune skips it
MCP_ALERTS_SUMMARY_ROWS     = 25               # notification and Trap Monitor rows returned by get_alerts without a ticker or alert_id (the full lists overrun the client's output limit)
MCP_DESCRIPTION_MAX_CHARS   = 4000             # MCP tool description and server instructions: some clients cut text past 4,096 characters, so a tool's units ride in its description only below this
MCP_ALERT_TEXT_MAX_CHARS    = 500              # alert message text returned by get_alerts
MCP_ALERT_DETAIL_TEXT_MAX_CHARS = 4000        # alert message text returned when get_alerts is asked for one alert_id
MCP_ALERTS_TICKER_SCAN_ROWS = 500              # notification rows read per get_alerts ticker filter before the whole-word check and the row cap
MCP_WEEK_CHANGE_SESSIONS     = 5                # trading sessions behind get_holdings' week_change_pct
MCP_HOLDINGS_MAX_TICKERS     = 50               # `tickers` of get_holdings; a longer list is refused (leave tickers out for every position)
MCP_CHANGES_MAX_DAYS        = 30               # `days` of get_changes: the history tables behind it are kept longer, but a month is the longest comparison the tool answers
MCP_CHANGES_BIG_MOVE_SIGMA   = 2.0              # get_changes calls a price move big when it is at least this many normal moves (hist_vol_20 scaled to the sessions covered)
MCP_CHANGES_TOP_MOVERS       = 5                # rows of get_changes' top_movers and score_moves
MCP_CHANGES_NEWS_TICKERS     = 10               # tickers listed in get_changes' news part
MCP_CHANGES_FLIPS_MAX_ROWS   = 25               # rows of get_changes' signal flips (counts per pair cover the rest; most flips are score noise)
MCP_CHANGES_LOG_MAX_ROWS     = 15               # rows of get_changes' Watchlist and Position Target change log
MCP_CHANGES_ALERT_MAX_ROWS   = 15               # alert rows in get_changes (get_alerts has the rest at full length)
MCP_CHANGES_ALERT_TEXT_MAX_CHARS = 200          # alert text in get_changes rows
MCP_CHANGES_ALERT_ROW_TYPES  = ("Crash", "DipRadar", "HoldingLimit")  # alert types whose rows get_changes lists; other types are counted only (get_alerts has their rows)
MCP_NEWS_MAX_ROWS           = 50               # `limit` of get_news
MCP_NEWS_HEADLINE_MAX_CHARS = 200              # headline returned by get_news (external content)
MCP_NEWS_SUMMARY_MAX_CHARS  = 400              # summary returned by get_news (external content)
MCP_ARTICLE_TEXT_MAX_CHARS  = 8000             # article text returned by get_article (external content), about 1,300 words: enough for the lead and main argument
GFETCHER_MIN_DELAY_SECONDS  = 3.0              # Google News Fetcher: shortest gap between Google requests; the gap is drawn from [delay, 2 x delay]
GFETCHER_MAX_DELAY_SECONDS  = 60.0             # largest delay Settings accepts for the Google News Fetcher
GFETCHER_MAX_TICKERS_PER_RUN = 50              # tickers one Google News Fetcher run may fetch
GFETCHER_MAX_TICKERS_PER_CALL = 20             # tickers one Google news call may ask for
GFETCHER_MAX_REQUESTS_PER_DAY = 10000           # rolling 24-hour Google request budget Settings accepts
GFETCHER_MAX_PER_TICKER     = 30               # articles kept per ticker and run (Google lists 10-22)
GFETCHER_DOMAIN_MAX_CHARS   = 253              # publisher domain of a Google News Fetcher rule (the DNS limit)
MCP_PRETRADE_AMOUNT_MAX     = 1_000_000_000_000  # `amount` of pretrade_check, in BASE_CURRENCY; a bound so a typo cannot reach the simulation
MCP_CALENDAR_MAX_DAYS       = 30               # `days` of get_calendar: earnings and ex-dividend dates a month ahead; the macro feed itself only lists the current week
MCP_NEXT_EARNINGS_GRACE_DAYS = 14               # get_ticker_snapshot: a stored earnings date that passed within these days is an expected gap (sources list the next one within days of a report); an older one is a fault
MCP_CALENDAR_MAX_ROWS       = 50               # rows returned per list by get_calendar
MACRO_ACTUALS_LOOKBACK_DAYS = 2                # get_calendar lists macro events at least this many days back so a release and its actual stay visible
MACRO_ACTUALS_BACKFILL_DAYS = 365              # the daily Macro Calendar run fills every released event of this many days back that still has no actual; the FRED (with vintages), ONS and Bank of England series cover the span
MACRO_ACTUALS_FIRST_PRINT_DAYS = 7              # a UK release or US GDP estimate older than this takes LSE Data's first print before ONS or FRED, whose figure may be revised by then
MACRO_ACTUALS_LSEDATA_SETTLE_MINUTES = 30       # LSE Data's actual of a release counts this long after the release: until its final row arrives an earlier row can hold an outdated figure
MACRO_ACTUALS_BOE_PUBLISHED_BY = "14:00"        # London time on the next LSE session by which the Bank of England's daily series holds the rate of a decision day; until then its actual is due, not missing
MACRO_SPY_GAP_LOOKBACK_DAYS = 59               # the daily Macro Calendar run measures the post-release SPY move of every passed event of this many days back that has none; Yahoo serves 5-minute bars for 60 days
MCP_WATCHLIST_DEFAULT_ROWS  = 25               # tickers get_watchlist returns when `limit` is left out (a row is about 1.3k characters, and a client cuts a reply off near 100k)
MCP_WATCHLIST_MAX_ROWS      = 50               # `limit` of get_watchlist; a larger value is refused, not clamped
MCP_WATCHLIST_MAX_OFFSET    = 10_000           # `offset` of get_watchlist; a larger value is refused
MCP_DISCOVERY_DEFAULT_ROWS  = 10               # rows get_market_report and screen_universe return when `limit` is left out
MCP_DISCOVERY_MAX_ROWS      = 25               # `limit` of get_market_report and screen_universe; a larger value is refused, not clamped
MCP_SECTOR_TRENDS_MIN_STOCKS = 10             # sector_trends groups with at least this many stocks are listed first; a group of 2-4 stocks reaches 100% too easily
MCP_SECTOR_TRENDS_FIRST_EXCHANGES = frozenset({"LSE", "US EQUITIES", "NYSE/AMEX", "NASDAQ", "US"})  # reports_engine.exchange_label_sql() names of London and the US, which sector_trends lists before the other exchanges
MCP_SNAPSHOT_EVENT_DAYS     = 90               # get_ticker_snapshot: days of insider trades and analyst actions its summary and `detail` rows cover
MCP_SNAPSHOT_DETAIL_ROWS    = 25               # newest insider trades or analyst actions get_ticker_snapshot returns per `detail` part
MCP_SNAPSHOT_EPS_SURPRISES  = 4                # reported quarters whose EPS surprise the get_ticker_snapshot summary lists
MCP_SNAPSHOT_EPS_QUARTERS   = 8                # reported quarters get_ticker_snapshot returns for `detail` eps
MCP_CANDIDATE_POOL_ROWS     = 150              # best tickers by composite score that find_candidates ranks for add_to_watchlist
MCP_CANDIDATE_EXACT_MARGIN  = 10               # rows beyond `limit` whose exact figures find_candidates computes, so the order shown is the order of the exact figures
MCP_CANDIDATE_MIN_MARKET_CAP_M = 1000          # diversify and lower_heat: smallest company measured, in millions of BASE_CURRENCY; judgement, 300 and 5000 gave similar results in a replay
MCP_CANDIDATE_MIN_VOLATILITY = 0.05            # yearly, over 2 years: below it a fund behaves like cash
MCP_CANDIDATE_MAX_VOLATILITY = 0.60            # yearly, over 2 years: above it the price history is often faulty or the low correlation does not last
MCP_CANDIDATE_MIN_RECENT_VOLATILITY_SHARE = 0.25  # 20-day volatility under this share of the 1-year figure: the price has stopped moving, for example near a takeover offer
MCP_CANDIDATE_INVERSE_FUND_CORRELATION = -0.45 # a fund below this correlation with the whole portfolio bets against the market; short Treasury funds stay above it
MCP_DISCOVERY_CACHE_SECONDS = 3600             # longest find_candidates reuses cached screener rows, liquid tickers and report matches; a data write or a producing job run invalidates them sooner
MCP_CANDIDATE_DEFAULT_MIN_SCORE = 60           # composite-score floor of find_candidates for add_to_watchlist when `min_composite_score` is left out
MCP_DISCOVERY_NAME_MAX_CHARS = 100             # company name returned by get_market_report and screen_universe (third-party text)
MCP_DISCOVERY_TEXT_MAX_CHARS = 60              # `sector` and `exchange` arguments and the sector/exchange text returned by the discovery tools
MCP_REQUEST_MAX_BYTES       = 64 * 1024        # body of one POST /mcp; larger is 413 (the audit log reads the JSON-RPC method and name from it)
MCP_RATE_CALLS_PER_MINUTE   = 120              # calls per MCP key per rolling minute; over it is 429 + Retry-After
MCP_RATE_CONCURRENT_CALLS   = 8                # calls of one MCP key running at once; the next ones wait their turn
MCP_RATE_WAITING_CALLS      = 32               # calls of one MCP key that may wait beyond those running; over it the call is 429
MCP_RATE_WAIT_SECONDS       = 20               # longest a call may take from arrival to its turn, its body included; then it is refused as busy
MCP_RATE_WAIT_POLL_SECONDS  = 0.05
MCP_AUTH_FAILURES_MAX       = 5                # wrong credentials from one address inside MCP_AUTH_FAILURE_WINDOW_SECONDS lock that address out
MCP_AUTH_FAILURE_WINDOW_SECONDS = 60
MCP_AUTH_LOCKOUT_SECONDS    = 300              # every /mcp request from a locked-out address is 429, even with a valid key; the dashboard login is not affected
MCP_THROTTLE_MAX_ENTRIES    = 10_000           # addresses/keys the in-memory /mcp throttles track at once; the oldest is dropped past it
MCP_REFUSAL_LOG_SECONDS     = 60               # a 429 is written to the audit log at most this often per address or key
MCP_NOTIFY_COOLDOWN_SECONDS = 3600             # a lockout or off-range notification repeats for one address at most this often
MCP_AUDIT_RETENTION_DAYS    = 90               # mcp_audit_log rows older than this are pruned by the maintenance job
HEAT_INDEX_METHOD_VERSION = 2                 # raise it when a formula or default limit of the Portfolio Heat Index changes: scores of two versions are never compared
HEAT_INDEX_METHOD_NOTE_DAYS = 30              # how long the "method changed" note is shown
CHANGE_HISTORY_RETENTION_DAYS = 400            # get_changes reads 30 days; a year and more keeps room for charts (portfolio_heat_index_history, watchlist_target_changes)
NEXTCLOUD_TALK_MAX_RETRIES  = 3                # re-sends of a Talk message that failed, after the first attempt
NEXTCLOUD_TALK_RETRYABLE_STATUSES = (408, 429)  # the only 4xx answers worth a re-send; any other 4xx is a rejection no retry can change
NEXTCLOUD_TALK_RETRY_MIN_INTERVAL_SECONDS = 300  # a failed message is retried no sooner than this after its last attempt, so a burst of alerts cannot use up its retries at once
NEXTCLOUD_TALK_RETRY_MAX_AGE_SECONDS = 7200    # a queued Talk message older than this is dropped as stale
NEXTCLOUD_TALK_HEALTH_WARNING_COOLDOWN_SECONDS = 21600  # the "Nextcloud Talk delivery is failing" notification repeats at most this often
NEXTCLOUD_TALK_STATS_RETENTION_DAYS = 90       # nextcloud_talk_stats rows older than this are pruned by the maintenance job
RISK_DIGEST_TALK_TOP_MOVERS   = 10               # stops listed in the Talk copy of the Risk Orchestrator Daily Rollup (largest % rise first); the in-app row lists all of them
MCP_AUDIT_QUEUE_MAX         = 1000             # audit rows waiting for the writer thread; past it a row is dropped, never the request
MCP_AUDIT_UNAUTH_ROWS_PER_MINUTE = 600         # audit rows without a valid key or token (rejections, OAuth browser steps) stored per minute; the rest are counted into one summary row
MCP_PROBLEM_BODY_MAX_BYTES  = 2 * 1024 * 1024  # a tools/call answer larger than this is not read for the MCP problem log
MCP_PROBLEM_TEXT_MAX_CHARS  = 500              # text of one mcp_problem_log row (an error, a behind reason or a missing entry)
MCP_PROBLEM_MERGE_SECONDS   = 3600             # the same connection, tool, kind and text inside this window is one mcp_problem_log row with a count
MCP_PROBLEM_ROWS            = 200              # rows listed by GET /api/mcp-problems; `limit` above it is refused
MCP_PROBLEM_STATUSES        = ("open", "fixed", "clarified", "dismissed")  # triage status of an mcp_problem_log row; new rows are open
MCP_PROBLEM_RESOLUTION_MAX_CHARS = 500         # operator-written resolution note of one mcp_problem_log row
MCP_REPORT_ARG_MAX_CHARS    = 4000             # `observed` and `why` arguments of report_data_issue; longer is refused, shorter is clipped below
MCP_REPORT_PART_MAX_CHARS   = 450              # stored length of `observed` and of `why` in an assistant_report row
MCP_REPORT_FIELD_MAX_CHARS  = 64               # `field` argument of report_data_issue
MCP_REPORTS_PER_HOUR_DEFAULT = 10              # config.json MCP_REPORTS_PER_HOUR: report_data_issue calls per key or grant per rolling hour
MCP_REPORTS_PER_HOUR_BOUNDS = (0, 60)          # (min, max) a saved MCP_REPORTS_PER_HOUR may take; 0 blocks reports
MCP_TALK_MESSAGE_MAX_CHARS  = 32000            # send_talk_message: longest message (Nextcloud Talk's own limit); longer is refused, never cut
MCP_TALK_MESSAGES_PER_HOUR_DEFAULT = 5         # config.json MCP_TALK_MESSAGES_PER_HOUR: send_talk_message calls per key or grant per rolling hour
MCP_DASH_MENU_MAX_ITEMS     = 10               # config.json MCP_DASH_MENU: most questions in the Dash menu; more are refused, never cut
MCP_DASH_MENU_QUESTION_MAX_CHARS = 120        # MCP_DASH_MENU: longest question; longer is refused, never cut
MCP_DASH_MENU_TEXT_MAX_CHARS = 4000           # POST /api/mcp-dash-menu body: the whole textarea
MCP_TALK_MESSAGES_PER_HOUR_BOUNDS = (0, 60)    # (min, max) a saved MCP_TALK_MESSAGES_PER_HOUR may take; 0 blocks Talk messages
MCP_TALK_LOG_SUMMARY_CHARS  = 200              # stored length of a Talk message's one-line summary in mcp_write_log
MCP_RESEARCH_TICKER_PAUSE_SECONDS = 15         # research_tickers: pause between two researched tickers, so on-demand research never hits Yahoo in bursts
MCP_RESEARCH_REUSE_SECONDS = 1800              # research_tickers: a ticker researched this recently is not fetched again; its stored result is current
MCP_RESEARCH_RUN_TTL_SECONDS = 7200            # research_tickers: how long a finished research request (and its MCP task) can still be read
MCP_RESEARCH_POLL_INTERVAL_MS = 15000          # research_tickers task: suggested tasks/get interval; one ticker takes about a minute
MCP_FIND_TICKER_MAX_RESULTS = 10               # find_ticker: matches returned; Yahoo search fills only what local data does not
MCP_ARTICLE_URL_MAX_CHARS   = 500              # a stored article link longer than this is not returned by get_news / get_article
MCP_HELD_QUOTE_FLOOR_SECONDS = 600            # get_holdings / get_accounts: a held quote is behind while its exchange is open once older than this (above the ~5-minute Home Assistant poll that refreshes held quotes)
MCP_QUOTE_REFRESH_WAIT_SECONDS = 10           # longest get_holdings / get_accounts wait for the refresh of behind held quotes they start (few tickers, usually fresh); the proxy in front of /mcp allows 90 s
MCP_WATCHLIST_QUOTE_REFRESH_WAIT_SECONDS = 45 # longest get_watchlist wait for the refresh of the behind quotes on its page: a 20-60 ticker fetch takes about 6 s (p95 about 20 s) but can queue 25-75 s behind a Watchlist page's 200-ticker fetch; half the 90 s proxy timeout in front of /mcp
MCP_DIP_RADAR_RECENT_DAYS   = 2                # get_dip_radar and the envelope's dip_radar block keep an MCP-started monitor visible this many days after it fired or ended
MCP_DIP_RADAR_SCAN_STALE_SECONDS = 900         # get_dip_radar: an active monitor whose market is open with a settled quote is behind once its latest scan is older than this (the scan runs every 2 minutes)
MCP_AUDIT_TEXT_MAX_CHARS    = 100            # request-derived text (JSON-RPC method, tool/prompt/resource name) stored in mcp_audit_log
MCP_AUDIT_ADDRESS_MAX_CHARS = 64               # client address stored in mcp_audit_log
MCP_PUBLIC_HOST_MAX_CHARS   = 253              # MCP_PUBLIC_HOST in the Settings save schema (longest DNS name)
MCP_REMOTE_CIDRS_MAX        = 16               # networks in MCP_REMOTE_ALLOWED_CIDRS
MCP_OAUTH_ACCESS_TOKEN_SECONDS = 15 * 60       # default life of an OAuth access token
MCP_OAUTH_ACCESS_TOKEN_CHOICES = (15 * 60, 60 * 60, 8 * 60 * 60, 24 * 60 * 60)  # lives the Settings box offers; a stored value outside this list is ignored
MCP_OAUTH_TOKEN_BOOST_SECONDS = 8 * 60 * 60    # the Settings extension button: for this long, tokens issued last at least this long
MCP_OAUTH_REFRESH_AHEAD_SECONDS = 120          # a restart warns when a connected app's access token expires within this many seconds
MCP_OAUTH_REFRESH_BEHIND_SECONDS = 300         # a client sees an expired token up to one long-held request (about 4 minutes) late, so a refresh is still expected this long after expiry
MCP_OAUTH_REFRESH_TOKEN_DAYS = 30              # idle life of a refresh token; each rotation starts a new one
MCP_OAUTH_GRANT_DAYS        = 90               # absolute life of a grant; after it the operator approves again
MCP_OAUTH_CODE_SECONDS      = 60               # life of an authorization code, counted from the moment the bound browser claims it
MCP_OAUTH_REQUEST_SECONDS   = 300              # life of a pending connection request
MCP_OAUTH_PAIRING_MINUTES   = 10               # default length of a pairing window
MCP_OAUTH_PENDING_MAX       = 5                # unexpired pending connection requests at once
MCP_OAUTH_REQUESTS_PER_HOUR = 10               # connection requests created per rolling hour
MCP_OAUTH_FORM_MAX_BYTES    = 8 * 1024         # body of POST /oauth/token and /oauth/revoke
MCP_OAUTH_PARAM_MAX_CHARS   = 2048             # any single OAuth request parameter
MCP_OAUTH_STATE_MAX_CHARS   = 512              # the client's `state`
MCP_OAUTH_USER_AGENT_MAX_CHARS = 200           # requester user agent stored with a pending request
MCP_OAUTH_CACHE_MAX_ENTRIES = 1000             # access-token hashes the in-memory verification cache holds
MCP_OAUTH_PRUNE_AFTER_DAYS  = 1                # expired tokens and finished requests older than this are deleted when a new one is written
MCP_OAUTH_REFRESH_RETRY_GRACE_SECONDS = 10    # a rotated refresh token presented again this soon after its rotation is a retry, refused without revoking the grant
MCP_OAUTH_LAST_USED_WRITE_SECONDS = 60         # a grant's last-used time and address are written at most this often
MCP_WRITE_ID_LENGTH         = 10               # characters of a change id (unambiguous 32-character alphabet, 50 bits)
MCP_WRITE_LIMIT_DEFAULTS    = {                # config.json MCP_WRITE_LIMITS: per key or grant, counted from mcp_write_log
    "changes_per_day": 20,                     # executed changes per UTC day (undo included)
    "adds_per_day": 10,                        # Watchlist adds among them: each queues Yahoo-backed fetches
    "dip_radar_monitors": 5,                   # Dip Radar monitors started over MCP running at once (all connections together)
    "dip_radar_days": 10,                      # longest Dip Radar monitor (in days) a connection may start or extend to
}
MCP_WRITE_LIMIT_BOUNDS      = {                # (min, max) a saved limit may take; 0 blocks that action
    "changes_per_day": (0, 100),
    "adds_per_day": (0, 50),
    "dip_radar_monitors": (0, 10),
    "dip_radar_days": (1, 30),
}
MCP_RESEARCH_LIMIT_DEFAULTS = {                # config.json MCP_RESEARCH_LIMITS: research_tickers counted from mcp_write_log (kind research_ticker)
    "tickers_per_call": 5,                     # tickers one research_tickers call may name
    "tickers_per_hour": 20,                    # tickers per key or grant per rolling hour
    "tickers_per_day": 60,                     # tickers per UTC day, all connections together
}
MCP_RESEARCH_LIMIT_BOUNDS   = {                # (min, max) a saved research limit may take; 0 blocks research
    "tickers_per_call": (0, 10),
    "tickers_per_hour": (0, 60),
    "tickers_per_day": (0, 200),
}
DATA_SOURCE_API_KEY_ENV = {                   # Data Sources sources that need a key: source id -> .env name (never written to config.json)
    "lsedata": "LSE_DATA_API_KEY",
}
YAHOO_COOKIE_ENV = {"T": "YAHOO_COOKIE_T", "Y": "YAHOO_COOKIE_Y"}  # the user's own Yahoo sign-in cookies: cookie name -> .env name
YAHOO_COOKIE_MAX_CHARS = 2000                 # a Yahoo sign-in cookie (POST /api/data-sources/yahoo-sign-in)
DATA_SOURCE_LIMIT_DEFAULTS = {                # config.json DATA_SOURCES: per-source switch and limits (LSE Data free plan; finviz low-volume pacing); 0 = no limit unless DATA_SOURCE_LIMIT_RANGES says otherwise
    "lsedata": {"enabled": True, "calls_per_minute": 60, "rows_per_day": 12_500_000, "concurrent_downloads": 1},
    "finviz": {"enabled": True, "calls_per_minute": 13},
    "yahooaccount": {"enabled": False, "requests_per_day": 2000},
}
LIVE_PRICE_STREAM_MODES = ("on_demand", "full_session")  # config.json LIVE_PRICE_STREAM: open while prices are being looked at (default), or for each market's whole session
LIVE_STREAM_IDLE_SECONDS = 120               # Live Price Stream, on demand: seconds after the last use before the stream closes (never under two page refresh intervals)
LIVE_STREAM_WRITE_INTERVAL_SECONDS = 10      # Live Price Stream: how often the newest tick of each ticker is stored
LIVE_STREAM_RANKING_SECONDS = 120            # Live Price Stream: how often the held and Watchlist tickers, their order and their stored prices are read again
LIVE_STREAM_PRICE_TOLERANCE = 0.15           # a tick further than this from the stored price is not stored as it comes: another company's symbol, a pence/pound slip or a bad print
LIVE_STREAM_JUMP_TICKS = 3                   # ticks in a row beyond that tolerance that confirm a large move for a price alert scan without Yahoo prices
LIVE_STREAM_JUMP_SECONDS = 60                # shortest time from the first of those ticks to the newest
LIVE_STREAM_JUMP_STEP = 0.10                 # two of those ticks further apart than this do not agree: the count starts again
LIVE_STREAM_AUCTION_SECONDS = 600            # London and EU: ticks up to this long after the close carry the closing auction's price
LIVE_STREAM_EXTENDED_HOURS = 4               # US after-hours trading runs this many hours after the close
LIVE_STREAM_DEFAULT_QUOTE_DELAY_MINUTES = 15 # Yahoo's delay on a non-US exchange whose own delay is not configured
LIVE_STREAM_BUFFER_TICKS = 3000              # Live Price Stream: newest ticks kept in memory per ticker for the Stock Detail live views
LIVE_STREAM_PAGE_SECONDS = 300               # a Stock Detail live view reconnects this often, which brings Yahoo's newest 5-minute bars
LIVE_STREAM_PAGE_LINGER_SECONDS = 15         # a closed live view keeps its slot this long, so a reconnect finds it
LIVE_STREAM_FIRST_PRICES_WAIT_SECONDS = 4    # longest an MCP answer waits for the stream it opened to bring its first prices
FINVIZ_INSIDER_FEED_DEFAULTS = {              # config.json FINVIZ_INSIDER_FEED: which finviz market-wide insider lists the Data Source Collector stores (buys and sales by default)
    "BUY": True, "SALE": True, "OPTION_EXERCISE": False, "PROPOSED_SALE": False,
}
FINVIZ_INSIDER_FEED_TYPES = {                 # FINVIZ_INSIDER_FEED switch -> the Transaction text finviz prints and insider_transactions.txn_type stores
    "BUY": "Buy", "SALE": "Sale", "OPTION_EXERCISE": "Option Exercise", "PROPOSED_SALE": "Proposed Sale",
}
INSIDER_ACTIVITY_DEFAULT_DAYS = 7             # Insider Activity report: days of trades shown until the user picks another window
INSIDER_ACTIVITY_MAX_DAYS = 365               # longest window the Insider Activity report accepts
INSIDER_LATE_TRADE_MAX_DAYS = 30              # Insider Trading Alerts: oldest trade that may still alert when a source lists it after the DAYS_BACK window
INSIDER_CLUSTER_MIN_INSIDERS = 2              # distinct insiders buying the same ticker within INSIDER_CLUSTER_DAYS that make a cluster buy
INSIDER_CLUSTER_DAYS = 7                      # width in days of the window that counts a cluster buy
INSIDER_BUYING_CARD_ROWS = 10                 # Markets page Insider Buying card: largest buys of the week listed
INSIDER_BUYING_CARD_DAYS = 7                  # Markets page Insider Buying card: days of buys it covers
DATA_SOURCE_LIMIT_MAX = 1_000_000_000         # highest value a saved Data Sources limit may take
DATA_SOURCE_LIMIT_RANGES = {                  # limits with their own (lowest, highest): finviz is scraped anonymously at low volume, at least 4 s apart, so it has no "0 = no limit"
    "finviz": {"calls_per_minute": (1, 15)},
}
FINVIZ_MIN_REQUEST_INTERVAL_SECONDS = 4.0     # shortest gap between two finviz requests, whatever calls_per_minute says
DATA_SOURCE_PACING_HEADROOM = 0.9             # share of a source's calls_per_minute the pacing uses, so calls the vendor counts that the app does not (failures, retries) stay under the cap
DATA_SOURCE_SLOT_TIMEOUT_SECONDS = 120        # longest wait for a concurrency slot before a call gives up
DATA_SOURCE_FAILURES_TO_ALERT = 3              # failed calls in a row before Data Source Health warns that a provider is failing
YAHOO_FAILURES_TO_ALERT = 10                   # the same for Yahoo Finance: it is called many times a minute, so short bursts of failures clear by themselves
DATA_SOURCE_LAYOUT_FAILURES_TO_ALERT = 3       # finviz pages failing to parse, or requests redirected, in a row before Data Source Health warns that its layout or addresses may have changed
DATA_SOURCE_NOT_LISTED_RECHECK_DAYS = 7        # Data Source Collector: days before a ticker finviz does not list is asked for again
SECTOR_CLOSING_RUN_GRACE_MINUTES = 30  # Sector & Industry Performance figures count as behind this long after the run that should have stored a session's closing figures
DATA_SOURCE_BAR_SETTLE_MINUTES = 15          # Data Source Collector: a session's finviz or LSE Data bar counts as final this long after the close (closing auction, late volume)
DATA_SOURCE_BAR_OVERLAP_DAYS = 45              # Data Source Collector: calendar days of LSE Data bars fetched before Yahoo's newest one, enough for the 20 shared bars a fill is checked on
DATA_SOURCE_VERIFY_BARS = 15                   # Data Source Collector: newest finviz daily closes compared with the local closes before a page is stored (unadjusted vs adjusted prices agree over a few weeks)
DATA_SOURCE_SYMBOL_RECHECK_DAYS = 7            # Data Source Collector: days before a UK ticker's LSE Data symbol is verified again (a failed lookup stores nothing and is retried the next run)
DATA_SOURCE_STATEMENTS_REFRESH_DAYS = 30       # Data Source Collector: days before a ticker's LSE Data annual statements are fetched again (one call per ticker, all years)
DATA_SOURCE_PROFILE_RECHECK_DAYS = 90         # Fundamentals Data Profiler: days before a share no other source has a profile of is asked for again (a found profile is kept for good)
DATA_SOURCE_REDIRECT_RETRY_DAYS = 7                # Fundamentals Data Profiler: a share whose finviz quote page redirected is not asked for its profile again for this many days
FINVIZ_SYMBOL_REDIRECTS_AS_LAYOUT = 10           # finviz quote pages redirected in a row with none answered between: counted as an address change (Data Source Health), not as dead symbols
DATA_SOURCE_PROFILE_FILL_BATCH = 60           # Fundamentals Data Profiler: most shares per run whose blank profile is asked of LSE Data and Finviz
DATA_SOURCE_DIVIDENDS_MAX_AGE_DAYS = 7         # a stored LSE Data ex-dividend date counts only while its row was fetched within this many days
DATA_SOURCE_YIELD_HISTORY_DAYS = 30            # LSE Data 10-year yields: days of daily closes read per fetch and given to a reader
DATA_SOURCE_YIELD_MAX_AGE_DAYS = 5             # an LSE Data 10-year yield stands in for a missing one only while its date is this many days old or newer (a long weekend)
DATA_SOURCE_UPCOMING_EARNINGS_MAX_AGE_DAYS = 4   # an upcoming earnings date counts only from a source's newest fetch for the ticker, made within this many days (a moved date's old row is ignored; Friday's collector run still counts on Monday)
DATA_SOURCE_FINVIZ_PAGE_MAX_AGE_DAYS = 4        # Insider Trading Alerts and Analyst Action Alerts use a US ticker's stored finviz rows only while its newest finviz quote page is this many days old or newer (Friday's collector run still counts on Monday); otherwise Yahoo's
ANALYST_ALERT_DIGEST_MAX_LINES = 30              # Analyst Action Alerts: actions listed by name in one digest before "and N more"
ANALYST_ESTIMATES_REFRESH_DAYS = 4               # Stock Detail analyst charts: opening the page queues a background fetch when the stored Yahoo ratings and EPS estimates are older than this (Friday's collector run still counts on Monday)
EPS_QUARTERS_SHOWN = 4                           # Stock Detail EPS estimates chart: newest reported quarters shown before the upcoming ones
DATA_SOURCE_QUOTE_FALLBACK_INTERVAL_SECONDS = 300   # live quotes: shortest time between two rounds of background-source (finviz) quotes for tickers Yahoo did not answer
DATA_SOURCE_QUOTE_OPEN_GRACE_SECONDS = 300      # live quotes: no background-source quote of a US listing this soon after the NYSE open, since a delayed quote can still be a pre-market trade
DATA_SOURCE_OPTIONS_TTL_SECONDS = 900           # finviz options chains are kept in memory this long, as Yahoo's are
DATA_SOURCE_FX_MAX_AGE_SECONDS = 900            # an LSE Data currency price stands in for Yahoo's only while it is at most this much older than the market's last trading instant
DATA_SOURCE_FUTURE_RATIO_MAX_AGE_SECONDS = 3600  # finviz futures: the stored quote that gives the ratio between the two contract months may be this old
DATA_SOURCE_FUTURE_RATIO_TOLERANCE = 0.01       # finviz futures: the ratios of previous closes and of prices must agree this closely, else the stored quote is from another trading day
SECTOR_ROTATION_TRAIL_SESSIONS = 20            # Sector & Industry Performance: finished sessions shown as each sector's trail on the rotation map
SEASONAL_INDICES = ("^GSPC", "^NDX", "^RUT", "^FTSE", "^FTMC", "^GDAXI", "^STOXX50E")  # Seasonal Windows: benchmark indices measured (names and exchanges come from market_ticker_registry)
SEASONAL_HISTORY_PERIOD = "max"                 # Seasonal Windows: Yahoo period of the long-history cache in data/seasonal_history
SEASONAL_MIN_START_YEAR = 1950                  # Seasonal Windows: earliest year measured (earlier S&P 500 daily bars are unreliable)
SEASONAL_DRIFT_SESSIONS = 1260                  # Seasonal Windows: trailing sessions whose mean daily log return is the normal drift a window must beat
SEASONAL_DRIFT_MIN_SESSIONS = 252               # Seasonal Windows: an instance with fewer earlier sessions has no drift and is not measured
SEASONAL_MIN_YEARS = 15                         # Seasonal Windows: fewer measured years show no hit rate (badge "Too few years")
SEASONAL_FDR_Q = 0.10                           # Seasonal Windows: Benjamini-Hochberg q below which a window is "Significant"
SEASONAL_RECENT_HALF_LIFE_YEARS = 3.5           # Seasonal Windows: half-life of the recency-weighted hit rate compared with the 20-year rate
SEASONAL_LONG_RATE_YEARS = 20                   # Seasonal Windows: years in the long hit rate
SEASONAL_FADING_MIN_RATE = 0.60                 # Seasonal Windows: "Fading" needs at least this 20-year hit rate ...
SEASONAL_FADING_DROP = 0.20                     # ... and a recent hit rate this much lower (fraction points)
SEASONAL_RADAR_HORIZON_SESSIONS = 20            # Seasonal Radar: windows opening within this many sessions are shown
DATA_SOURCE_CHECK_UK_DAYS = 14                 # Data Source Check: calendar days of LSE Data UK daily bars fetched per ticker (about 10 sessions; the free key publishes UK days 1-4 days late)
DATA_SOURCE_CHECK_SNAPSHOT_MAX_SESSIONS = 1    # Data Source Check: NYSE sessions a stored finviz snapshot may trail the newest one and still be compared
DATA_SOURCE_CHECK_RETENTION_DAYS = 90          # Data Source Check: days data_source_checks and data_source_check_runs rows are kept (Database & File Maintenance)
FUNDAMENTALS_SWEEP_STATEMENT_COMPANIES = 300   # Weekly US Fundamentals: companies whose quarterly statements one run reads at most (2 requests each)
FUNDAMENTALS_SWEEP_STATEMENT_FRESH_DAYS = 6    # Weekly US Fundamentals: a company's stored statements younger than this are not read again
FUNDAMENTALS_SWEEP_MAX_AGE_DAYS = 15            # Weekly US Fundamentals: older rows and statements no longer stand in for Yahoo's figures; one missed Saturday is bridged
FUNDAMENTALS_SWEEP_PAIRS_READ = 8               # Weekly US Fundamentals: newest rows with Yahoo figures searched for one on the same quarter as finviz
FUNDAMENTALS_SWEEP_RETENTION_DAYS = 400        # Weekly US Fundamentals: days fundamentals_sweep rows are kept; each ticker's newest row with Yahoo figures stays (Database & File Maintenance)
DATA_SOURCE_CHECK_FILTER_MAX_CHARS = 64        # ticker/field filters of GET /api/data-sources/check/log
DATA_SOURCE_CHECK_DIGEST_MAX_LINES = 20        # Data Source Disagreement digest: newly opened disagreements listed by name before "and N more"
MCP_WRITE_ID_ARG_MAX_CHARS  = 32               # `change_id` argument of undo_change
MCP_CHANGE_NOTIFY_QUIET_SECONDS = 60          # executed changes of one connection (or of Settings undo) are sent as one MCP Write Access notification once none follows for this long
MCP_CHANGE_NOTIFY_MAX_HOLD_SECONDS = 300      # ... but the first change of a group is never held longer than this
MCP_WRITE_CHANGES_ROWS      = 50               # rows listed in the Settings MCP Write Access Recent Changes table (after its filters)
MCP_TARGET_PRICE_MAX        = 10_000_000       # `low_limit` / `high_limit` of change_position_target, in the quote unit (pence for GBp); a bound so a typo cannot be stored
MCP_TARGET_BAND             = (0.1, 10.0)      # a proposed Position Target outside this multiple of the last cached price is refused (pence versus pounds)
MCP_OAUTH_CONNECTED_APPS_MAX = 50              # grants listed in the Settings Connected Apps table
MCP_ACTIVITY_ROWS           = 50               # audit rows listed in the Settings Remote Access Recent Activity table
ETF_CONSTITUENTS_MAX        = 50
OPTION_LEGS_MAX             = 20
TABLE_VIEWS_MAX             = 20               # saved column-preset Views per page
TABLE_COLUMN_KEYS_MAX       = 200              # keys in any one column list (registry holds ~100 per page)
TABLE_COLUMN_KEY_MAX_CHARS  = 64
TABLE_VIEW_NAME_MAX_CHARS   = 100
TABLE_FILTER_CONDITIONS_MAX = 50
TABLE_FILTER_VALUE_MAX_CHARS = 200

DB_IO_DIAGNOSTIC_INTERVAL_SECONDS = 300        # at most one diagnostic dump of the database files per this long after SQLITE_IOERR_SHORT_READ
DB_WAL_SIZE_LIMIT_BYTES = 64 * 1024 * 1024     # the -wal file stays on disk after the last close; a larger one is cut back to this after a checkpoint
DB_WRITE_HOLD_WARN_SECONDS  = 5                # a SQLite write transaction held longer than this is logged at WARNING with its caller
DB_DEFERRED_WRITE_RETRY_SECONDS = (30, 60, 120, 240, 480)  # waits before each retry of a write that hit "database is locked" or "disk I/O error"; after the last failed retry the write is abandoned
DB_DEFERRED_WRITE_QUEUE_MAX = 200              # writes waiting for a retry; past it a new one is dropped and logged, never blocked on
DB_SWAP_DRAIN_TIMEOUT_SECONDS = 30            # a backup restore waits this long for open database connections to close before it refuses and changes nothing
DB_SWAP_GATE_WAIT_SECONDS = 60                # a new connection waits this long for a closed swap gate before it raises DatabaseSwapInProgress

YAHOO_OUTAGE_CHECK_MINUTES = 15                # Yahoo Outage Check cadence
YAHOO_OUTAGE_AFTER_HOURS = 24                  # hours without a Yahoo call that brought data before the check asks Yahoo itself
YAHOO_OUTAGE_FAILED_CHECKS = 3                 # failed checks in a row that then declare the outage: one can fail while the server's own network starts
YAHOO_OUTAGE_GOOD_CHECKS = 4                   # good checks in a row that end it, about an hour
BENCHMARK_FILL_TOLERANCE = 0.01                 # finviz's SPY close is used only within this share of LSE Data's, whose US close is the last after-hours trade
OUTAGE_FILL_MAX_PAGES = 1100                   # extra finviz quote pages a night during a declared Yahoo outage, beside the Portfolio and Watchlist ones
OUTAGE_FILL_BATCH = 50                         # extra pages between two scorings of the filled tickers, so an interrupted night keeps what it has
OUTAGE_CATCH_UP_MAX_BEHIND_SHARE = 0.1          # the quant_signals days of an outage count as added once at most this share of the tickers failed or still has a history that stops inside it; a few are always delisted
RELATIVE_STRENGTH_REFILL_DAYS = 60              # quant_signals rows this recent whose relative strength is blank get it once SPY has their session
YAHOO_OUTAGE_REPAIR_WAIT_DAYS = 7              # after an outage, longest wait for every holding's closes before the past account values are calculated again, and for Yahoo's own SPY bars before the filled ones are accepted
MEMORY_SAMPLE_INTERVAL_MINUTES = 15            # Process Memory Telemetry cadence
MEMORY_JOB_LOG_MIN_SECONDS  = 5                # a scheduled job gets a memory line when it ran at least this long
MEMORY_JOB_LOG_MIN_DELTA_MIB = 50              # ... or when it moved the process RSS by at least this much; either also triggers a malloc_trim

CHILD_JOB_WATCHDOG_MIN_AVAILABLE_MIB = 300     # the web process kills a child job (job_process.CHILD_JOBS) below this much available RAM, ahead of the kernel OOM killer; initial value, tune from the logged peak
CHILD_JOB_WATCHDOG_POLL_SECONDS = 2            # how often the web process samples a child job's memory
CHILD_JOB_SILENCE_KILL_SECONDS = 3600         # a child job with a hang limit (job_process.CHILD_JOBS) is killed after this long without a log line; measures progress, not runtime, so a longer run on slower hardware does not trip it
CHILD_JOB_OOM_SCORE_ADJ = 1000                 # a child job asks the kernel to pick it, not the web process, if memory runs out
CHILD_JOB_NICE = 10                            # a child job's CPU priority drop, so the web server and database win a busy core
CPU_RESERVED_CORES_MAX = 64                    # upper bound of Settings → Cores Left Free

ML_TRAINING_ABORT_AVAILABLE_GB = 0.75          # Global Model Training aborts before loading the history with less available RAM than this
ML_TRAINING_POST_LOAD_MIN_AVAILABLE_GB = 1.5   # ... and after the load with less than this, or than the multiple below, whichever is larger
ML_TRAINING_POST_LOAD_TABLE_MULTIPLE = 2.0     # available RAM after the load, as a multiple of the loaded history table, that the feature build and fits still grow into; initial value, tune from the logged memory samples
ML_TRAINING_SEARCH_ITERATIONS = 10             # RandomizedSearchCV draws for each classifier

# ── Static asset versioning ───────────────────────────────────────────────────
CSS_VERSION = "5.352" # bump this whenever styles.css (or any versioned static/js/*.js file) changes to bust browser caches

# ── FinBERT / NLP sentiment ────────────────────────────────────────────────────
NLP_FINBERT_MAX_TOKENS     = 512   # HuggingFace token limit for ProsusAI/finbert
NLP_FINBERT_REVISION       = "0bc2ac10dda6929bcb1f77ccc43c7ec5c424f031"  # ProsusAI/finbert main; pinned so a Hub-side change never swaps the weights (SEC 22/27)
NLP_TEXT_TRUNCATE_CHARS    = 5000  # perf guard only — tokeniser truncation=True handles semantic cut
NLP_NEWS_FETCH_LIMIT       = 15    # headlines scored per ticker in the routine scan
NLP_FINVIZ_ROWS_SCANNED    = 50    # newest stored articles finviz listed for a ticker that may join its Yahoo headlines in the sentiment average
NLP_GOOGLE_ROWS_SCANNED    = 100   # newest stored Google rows per ticker searched when neither Yahoo nor Finviz has a headline
NLP_CB_NEWS_FETCH_LIMIT    = 20    # headlines searched for a central bank event
NLP_CB_HEADLINES_SHOWN     = 5     # headlines a Central Bank NLP Alert lists
NLP_CB_HEADLINE_MAX_CHARS  = 200
NEWS_REPEATED_SUMMARY_MIN_HEADLINES = 3  # a publisher summary shared by this many different headlines is a site-wide teaser, not a description of the article
NLP_NEWS_MAX_AGE_DAYS      = 3     # default age limit for a headline to count; SENTIMENT_ENGINE.MAX_NEWS_AGE_DAYS overrides
NLP_SENTIMENT_MIN_COVERAGE = 0.5   # a scan scoring a smaller share of its Portfolio and Watchlist tickers from Yahoo raises the degraded-scan alert; most of the universe has no recent headline
NLP_SENTIMENT_MAX_FAILED   = 0.25  # a larger share of all its tickers whose Yahoo headlines failed to load raises it too
NLP_SENTIMENT_MIN_JUDGED   = 30    # fewer tickers say nothing about Yahoo's feed (a single-ticker refresh scans 7)

QUANT_SCAN_MIN_BARS = 100  # daily bars a ticker needs before the Quant Scan scores it (RSI, MACD, SMA-50, 3-month momentum); signal history and hist_vol_20 follow from that row
WEEK52_MIN_BARS = 200  # bars before sma_200 and week52_pct have a value; below it they are NULL on a scored row
ML_MIN_BARS = 253  # bars before Daily ML Inference can score a ticker: its features include 12-month momentum and the SMA-200 distance
ML_FEATURE_MAX_AGE_TRADING_DAYS = 3  # newest quant_signals row inference accepts, and the age past which a stored ML score is not shown
VAR_MAX_AGE_DAYS = 14  # universe-only tickers get VaR once a week (Universe Deep Sync Pipeline); two weeks keeps the last figure over the trading days after one missed run
REPORT_QUANT_MAX_AGE_TRADING_DAYS = 5  # a ticker whose newest quant_signals row is older is left out of the screener and reports, so a row Quant Scan stopped refreshing is never served as current
REGIME_INPUT_MAX_AGE_TRADING_DAYS = 5  # an older HMM regime or VIX percentile does not count as current
REPORT_LIQUIDITY_WINDOW_ROWS = 20  # newest quant_signals rows per ticker the Mean Reversion and Momentum Leaders liquidity floor reads
REPORT_MIN_AVG_VALUE_TRADED = 100_000  # average close*volume over that window in the ticker's major unit; below it a thin stock's RSI says nothing about a tradable setup
REPORT_MIN_DISTINCT_CLOSES = 10  # distinct closes in that window; a near-constant series is an untraded or stale quote whose RSI and SMAs are artefacts
REPORT_MIN_PRICE = 0.10  # latest close in the major unit; sub-10-cent prices make RSI and percentage moves tick-size noise
RANGE_LOG_MIN_MEDIAN_VALUE_TRADED = 1_000_000  # median close*volume over RANGE_LOG_LIQUIDITY_SESSIONS in the major unit; below it a ticker's range is not logged for the plain volatility range test
RANGE_LOG_LIQUIDITY_SESSIONS = 20
ML_SCORE_LOG_LONG_WINDOW = 120  # daily returns behind the long-run volatility and beta stored with each logged ML Confidence Score
ML_SCORE_LOG_MOVE_WINDOW = 370  # daily returns searched for the largest one-day price move stored with each logged score; covers the whole look-back of the 12-1 momentum input
ML_SCORE_LOG_LOOKBACK_DAYS = 4  # scores this recent and not copied yet are copied by the next run, so a failed night is caught up, also over a weekend
ML_SCORE_LOG_MIN_SHARES = {"NYSE": 1000, "LSE": 100}  # logged shares a market needs on a date before the date counts for the ML Confidence Score test; about a third of its liquid shares
ML_SCORE_TEST_DATES = 200  # dates per market, 20 independent 10-session periods, before that test is made

# ── Sentiment chart rendering ─────────────────────────────────────────────────
SENTIMENT_CHART_FIGSIZE    = (12, 6)  # matplotlib figure size for Nextcloud alert chart
SENTIMENT_CHART_DPI        = 300      # export resolution for Nextcloud alert chart
SENTIMENT_VISUAL_CACHE_TTL_SECONDS = 3600  # Macro Sentiment charts and Fear & Greed value; every rebuild makes a live CNN request

FREETRADE_SITEMAP_MIN_SHARE = 0.8      # a sitemap listing fewer covered instruments than this share of the current Freetrade flags is treated as broken and nothing is changed
FREETRADE_ENRICH_REFRESH_DAYS = 90     # an enriched instrument is fetched again after this many days
FREETRADE_ENRICH_PAUSE_SECONDS = (20.0, 40.0)  # random wait between two instrument-page requests; the step is meant to run slowly in the background
FREETRADE_ENRICH_MAX_FAILURES = 5      # consecutive failed page fetches that end an enrichment run (layout change, block or outage)
FREETRADE_PAGE_MISSING_RETRY_DAYS = 7  # a Freetrade page that answered 404 or carried no instrument record is not fetched again for this many days
FREETRADE_FUND_CHECKS_PER_RUN = 300  # UK fund ISINs checked against Yahoo per sync; each check is paced, so the ~1,200 funds clear over a few syncs without one run holding the job for many minutes

# Cumulative share of a regular session's Yahoo 5m-bar volume by minutes from the open (median of 60 sessions of liquid US
# tickers, LSE stocks and LSE ETFs). Volume is front-loaded in the US and back-loaded on the LSE, so a linear pace misreads both.
INTRADAY_VOLUME_CURVES = {
    "NYSE": ((5, 0.087), (15, 0.125), (30, 0.180), (60, 0.286), (90, 0.363), (120, 0.433), (150, 0.489), (180, 0.547),
             (210, 0.600), (240, 0.652), (270, 0.702), (300, 0.741), (330, 0.793), (360, 0.858), (385, 0.934), (390, 1.0)),
    "LSE": ((5, 0.0), (15, 0.025), (30, 0.053), (60, 0.090), (90, 0.124), (120, 0.162), (150, 0.201), (180, 0.247),
            (210, 0.279), (240, 0.319), (270, 0.367), (300, 0.401), (330, 0.446), (360, 0.506), (390, 0.573),
            (420, 0.707), (450, 0.806), (480, 0.892), (505, 0.976), (510, 1.0)),
    "LSE_ETF": ((5, 0.0), (15, 0.022), (30, 0.041), (60, 0.090), (90, 0.133), (120, 0.201), (150, 0.271), (180, 0.333),
                (210, 0.371), (240, 0.428), (270, 0.469), (300, 0.520), (330, 0.574), (360, 0.633), (390, 0.700),
                (420, 0.762), (450, 0.858), (480, 0.928), (505, 0.990), (510, 1.0)),
}
INTRADAY_VOLUME_MIN_SHARE = 0.05  # below this share of the day's volume the projection is mostly noise (LSE opening bars are often empty), so no volume verdict is given yet
INTRADAY_VOLUME_COVERAGE_SESSIONS = 20  # completed sessions compared to learn each ticker's 5m-bars-to-daily-bar volume ratio
INTRADAY_VOLUME_COVERAGE_MIN_SESSIONS = 10  # fewer matched sessions leave the ratio NULL and the volume verdict unset
INTRADAY_VOLUME_COVERAGE_MAX_CV = 0.4  # per-session ratio spread above this leaves the ratio NULL: the ticker's 5m bars do not track its daily volume

GILT_TICKER = "UK10YG"
GILT_EXCHANGE = "LSE"            # its sessions date the UK 10-year gilt yield
GILT_ARCHIVE_SOURCE = "boe"      # data_sources.providers id of the Bank of England series in UK_GILT_BASELINE.parquet
