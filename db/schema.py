import json
import os
import logging
from datetime import date, datetime, timezone

from db.database import get_connection
from config import BASE_CURRENCY, BASE_DIR, DATA_DIR, FUNDAMENTALS_DIR, HISTORICAL_DIR, WATCHLIST_PATH
import time_engine
from constants import ANOMALY_MIN_PAST_DAYS, RANGE_SCALE_CHANGE_RATIO
from learn import glossary_card_text, learn_cards_seed
from utils import contained_ticker_path, is_valid_ticker, publisher_from_url, repair_feed_summary

logger = logging.getLogger(__name__)

MODELS_DIR = BASE_DIR / "models"

_EXCHANGE_HOURS_PATH = os.path.join(DATA_DIR, "exchange_hours.json")

_DEFAULT_EXCHANGE_HOURS = {
    "NYSE":    {"open":"09:30","close":"16:00","tz":"America/New_York",     "currency":"USD","suffixes":[],"premarket_open":"04:00"},
    "LSE":     {"open":"08:00","close":"16:30","tz":"Europe/London",        "currency":"GBP","suffixes":[".L"],"quote_delay_minutes":15},
    "XETRA":   {"open":"09:00","close":"17:30","tz":"Europe/Berlin",        "currency":"EUR","suffixes":[".DE",".F"]},
    "TSE":     {"open":"09:00","close":"15:30","tz":"Asia/Tokyo",           "currency":"JPY","suffixes":[".T"]},
    "ASX":     {"open":"10:00","close":"16:00","tz":"Australia/Sydney",     "currency":"AUD","suffixes":[".AX"]},
    "KRX":     {"open":"09:00","close":"15:30","tz":"Asia/Seoul",           "currency":"KRW","suffixes":[".KS",".KQ"]},
    "HKEX":    {"open":"09:30","close":"16:00","tz":"Asia/Hong_Kong",       "currency":"HKD","suffixes":[".HK"]},
    "SGX":     {"open":"09:00","close":"17:00","tz":"Asia/Singapore",       "currency":"SGD","suffixes":[".SI"]},
    "NSE":     {"open":"09:15","close":"15:30","tz":"Asia/Kolkata",         "currency":"INR","suffixes":[".NS"]},
    "BSE":     {"open":"09:15","close":"15:30","tz":"Asia/Kolkata",         "currency":"INR","suffixes":[".BO"]},
    "SSE":     {"open":"09:30","close":"15:00","tz":"Asia/Shanghai",        "currency":"CNY","suffixes":[".SS"]},
    "SZSE":    {"open":"09:30","close":"15:00","tz":"Asia/Shanghai",        "currency":"CNY","suffixes":[".SZ"]},
    "TWSE":    {"open":"09:00","close":"13:30","tz":"Asia/Taipei",          "currency":"TWD","suffixes":[".TW",".TWO"]},
    "TSX":     {"open":"09:30","close":"16:00","tz":"America/Toronto",      "currency":"CAD","suffixes":[".TO",".V"]},
    "BOVESPA": {"open":"10:00","close":"18:00","tz":"America/Sao_Paulo",    "currency":"BRL","suffixes":[".SA"]},
    "BMV":     {"open":"08:30","close":"15:00","tz":"America/Mexico_City",  "currency":"MXN","suffixes":[".MX"]},
    "Euronext":{"open":"09:00","close":"17:30","tz":"Europe/Paris",         "currency":"EUR","suffixes":[".PA",".AS",".BR",".LS"]},
    "SIX":     {"open":"09:00","close":"17:30","tz":"Europe/Zurich",        "currency":"CHF","suffixes":[".SW"]},
    "MIL":     {"open":"09:00","close":"17:30","tz":"Europe/Rome",          "currency":"EUR","suffixes":[".MI"]},
    "BME":     {"open":"09:00","close":"17:30","tz":"Europe/Madrid",        "currency":"EUR","suffixes":[".MC"]},
    "OMXS":    {"open":"09:00","close":"17:30","tz":"Europe/Stockholm",     "currency":"SEK","suffixes":[".ST"]},
    "OMXH":    {"open":"10:00","close":"18:30","tz":"Europe/Helsinki",      "currency":"EUR","suffixes":[".HE"]},
    "OMXC":    {"open":"09:00","close":"17:00","tz":"Europe/Copenhagen",    "currency":"DKK","suffixes":[".CO"]},
    "OSE":     {"open":"09:00","close":"16:20","tz":"Europe/Oslo",          "currency":"NOK","suffixes":[".OL"]},
    "WBAG":    {"open":"09:00","close":"17:30","tz":"Europe/Vienna",        "currency":"EUR","suffixes":[".VI"]},
    "WSE":     {"open":"09:00","close":"17:00","tz":"Europe/Warsaw",        "currency":"PLN","suffixes":[".WA"]},
    "JSE":     {"open":"09:00","close":"17:00","tz":"Africa/Johannesburg",  "currency":"ZAR","suffixes":[".JO"]},
    "TASE":    {"open":"09:59","close":"17:15","tz":"Asia/Jerusalem",       "currency":"ILS","suffixes":[".TA"]},
    "Tadawul": {"open":"10:00","close":"15:00","tz":"Asia/Riyadh",          "currency":"SAR","suffixes":[".SR"]},
}


def _seed_exchange_hours_json() -> None:
    if not os.path.exists(_EXCHANGE_HOURS_PATH):
        try:
            os.makedirs(os.path.dirname(_EXCHANGE_HOURS_PATH), exist_ok=True)
            with open(_EXCHANGE_HOURS_PATH, "w", encoding="utf-8") as f:
                json.dump(_DEFAULT_EXCHANGE_HOURS, f, indent=2)
            logger.info("Created default exchange_hours.json at %s", _EXCHANGE_HOURS_PATH)
        except Exception as exc:
            logger.warning("Could not write exchange_hours.json: %s", exc)
        # time_engine caches its exchange registry at import time, which on a fresh install
        # happens before this function ever runs (main.py/conftest.py import chains reach
        # time_engine before calling init_db()) — without this, time_engine stays pinned to
        # its incomplete built-in fallback (NYSE/LSE/XETRA/TSE only) for the rest of the process.
        time_engine.reload_exchange_registry()
        return

    # Backfill exchanges/fields added to _DEFAULT_EXCHANGE_HOURS after this file was first
    # seeded on this install (e.g. LSE's quote_delay_minutes) — never overwrites a value
    # already present, so any operator edit to an existing field survives.
    try:
        with open(_EXCHANGE_HOURS_PATH, "r", encoding="utf-8") as f:
            current = json.load(f)
        changed = False
        for exchange, defaults in _DEFAULT_EXCHANGE_HOURS.items():
            existing = current.setdefault(exchange, {})
            for key, value in defaults.items():
                if key not in existing:
                    existing[key] = value
                    changed = True
        if changed:
            with open(_EXCHANGE_HOURS_PATH, "w", encoding="utf-8") as f:
                json.dump(current, f, indent=2)
            logger.info("Backfilled new default fields into exchange_hours.json")
    except Exception as exc:
        logger.warning("Could not backfill exchange_hours.json: %s", exc)
    time_engine.reload_exchange_registry()


# Seed rows for market_ticker_registry — the single source of truth for every index/commodity/FX
# ticker tracked by the Markets page and Market Pulse widget (replaces the old hardcoded
# market_pulse.INDEX_TICKERS dict). Columns:
# (ticker, display_name, region, asset_type, exchange, currency, future_ticker,
#  future_display_name, invert_color, is_pulse_tile, pulse_sort_order, is_pulse_mobile,
#  sort_order, context_blurb, baseline_parquet)
_MARKET_TICKER_REGISTRY_SEED = [
    # The first 10 rows (today's INDEX_TICKERS) carry is_pulse_tile=1 so a fresh init_db()
    # reproduces today's exact Market Pulse tile set with no behavior change until the user edits it.
    ("^FTSE", "UK FTSE 100", "Europe", "Index", "LSE", "GBP", None, None, 0, 1, 0, 1, 1,
     "The FTSE 100 tracks the 100 largest companies on the London Stock Exchange. Heavily weighted to mining, energy, and banks; often moves inversely to GBP strength.",
     "FTSE_BASELINE.parquet"),
    ("^FTMC", "UK FTSE 250", "Europe", "Index", "LSE", "GBP", None, None, 0, 1, 1, 1, 2,
     "The FTSE 250 tracks mid-cap UK companies (ranks 101–350 on LSE). More domestically driven than the FTSE 100 — a purer barometer of UK economic health.",
     None),
    ("GBPUSD=X", "GBP/USD", "Commodities_FX", "FX", None, "USD", None, None, 0, 1, 2, 1, 0,
     "GBP/USD exchange rate. Weakness boosts FTSE 100 exporters' translated earnings; strength signals UK economic confidence and tighter BoE policy expectations.",
     "GBPUSD_BASELINE.parquet"),
    ("BZ=F", "Brent Crude", "Commodities_FX", "Commodity", None, "USD", None, None, 1, 1, 3, 1, 4,
     "Brent Crude Oil futures — the global benchmark for oil pricing. Elevated prices raise input costs across the economy and pressure rate-sensitive equities.",
     None),
    ("UK10YG", "UK 10Y Gilt", "Europe", "Rate", "LSE", "GBP", None, None, 1, 1, 4, 0, 3,
     "The UK 10-Year Gilt Yield reflects sovereign borrowing costs and BoE monetary policy expectations. Rising yields compress equity multiples and increase corporate financing costs.",
     "UK_GILT_BASELINE.parquet"),
    ("^GSPC", "US S&P 500", "US", "Index", "NYSE", "USD", "ES=F", "S&P 500 Futures", 0, 1, 5, 1, 0,
     "The S&P 500 tracks 500 large-cap US equities — the primary benchmark for US equity market health and the foundation of most global asset allocation frameworks.",
     "SP500_BASELINE.parquet"),
    ("^NDX", "US Nasdaq 100", "US", "Index", "NYSE", "USD", "NQ=F", "Nasdaq 100 Futures", 0, 1, 6, 1, 1,
     "The Nasdaq 100 tracks the 100 largest non-financial companies on Nasdaq. Tech-heavy and highly sensitive to real interest rate expectations and liquidity conditions.",
     None),
    ("^TYX", "US 30Y Yield", "US", "Rate", None, "USD", None, None, 1, 1, 7, 0, 5,
     "The US 30-Year Treasury Yield gauges long-term US borrowing costs and inflation expectations. Directly impacts mortgage rates and long-duration equity discount rates.",
     "TYX_BASELINE.parquet"),
    ("^TNX", "US 10Y Yield", "US", "Rate", None, "USD", None, None, 1, 1, 8, 1, 6,
     "The US 10-Year Treasury Yield is the global risk-free rate benchmark. Rising yields tighten financial conditions, compress equity multiples, and strengthen the US Dollar.",
     "TNX_BASELINE.parquet"),
    ("DX-Y.NYB", "US Dollar Index", "Commodities_FX", "FX", None, "USD", None, None, 1, 1, 9, 1, 5,
     "The US Dollar Index (DXY) measures USD strength vs a basket of major currencies. A rising DXY tightens global dollar liquidity and pressures commodities and EM assets.",
     "DXY_BASELINE.parquet"),

    ("GC=F", "Gold", "Commodities_FX", "Commodity", None, "USD", None, None, 0, 0, 0, 1, 0,
     "Safe-haven flow and real-yield proxy.", None),
    ("SI=F", "Silver", "Commodities_FX", "Commodity", None, "USD", None, None, 0, 0, 0, 1, 1,
     "High-beta precious metal with meaningful industrial demand.", None),
    ("HG=F", "Copper", "Commodities_FX", "Commodity", None, "USD", None, None, 0, 0, 0, 1, 2,
     "\"Dr. Copper\" — a leading indicator for global economic expansion.", None),
    ("CL=F", "WTI Crude", "Commodities_FX", "Commodity", None, "USD", None, None, 1, 0, 0, 1, 3,
     "US energy benchmark; feeds domestic demand and supply-chain cost signals.", None),

    ("^N225", "Nikkei 225", "Asia", "Index", "TSE", "JPY", "NIY=F", "Nikkei 225 Futures", 0, 0, 0, 1, 0,
     "Japan's headline equity index.", None),
    ("^HSI", "Hang Seng Index", "Asia", "Index", "HKEX", "HKD", None, None, 0, 0, 0, 1, 1,
     "Hong Kong's benchmark index, a proxy for Greater China risk appetite.", None),
    ("000001.SS", "Shanghai Composite", "Asia", "Index", "SSE", "CNY", None, None, 0, 0, 0, 1, 2,
     "Mainland China's headline equity index.", None),
    ("^AXJO", "S&P/ASX 200", "Asia", "Index", "ASX", "AUD", None, None, 0, 0, 0, 1, 3,
     "Australia's benchmark equity index.", None),
    ("^KS200", "KOSPI 200 Index", "Asia", "Index", "KRX", "KRW", None, None, 0, 0, 0, 1, 4,
     "The 200 largest companies on the Korea Exchange, led by memory-chip makers.", None),

    ("^STOXX50E", "Euro Stoxx 50", "Europe", "Index", "Euronext", "EUR", None, None, 0, 0, 0, 1, 0,
     "Eurozone blue-chip benchmark spanning the bloc's largest companies.", None),
    ("^GDAXI", "DAX", "Europe", "Index", "XETRA", "EUR", None, None, 0, 0, 0, 1, 2,
     "Germany's headline equity index.", None),
    ("^FCHI", "CAC 40", "Europe", "Index", "Euronext", "EUR", None, None, 0, 0, 0, 1, 3,
     "France's headline equity index.", None),
    ("^IBEX", "IBEX 35", "Europe", "Index", "BME", "EUR", None, None, 0, 0, 0, 1, 4,
     "Spain's headline equity index.", None),
    ("EURUSD=X", "EUR/USD", "Commodities_FX", "FX", None, "USD", None, None, 0, 0, 0, 1, 2,
     "Euro/Dollar exchange rate — a risk proxy for eurozone assets.", None),

    ("^DJI", "Dow Jones Industrial", "US", "Index", "NYSE", "USD", "YM=F", "Dow Jones Futures", 0, 0, 0, 1, 2,
     "Price-weighted index of 30 large US industrial/blue-chip companies.", None),
    ("^RUT", "Russell 2000", "US", "Index", "NYSE", "USD", "RTY=F", "Russell 2000 Futures", 0, 0, 0, 1, 3,
     "Small-cap US equity benchmark.", None),
    ("^VIX", "CBOE Volatility Index", "US", "Volatility", "NYSE", "USD", None, None, 1, 0, 0, 1, 4,
     "The market's expected 30-day volatility, derived from S&P 500 options pricing.", None),
]


def _seed_market_ticker_registry(cursor) -> None:
    for row in _MARKET_TICKER_REGISTRY_SEED:
        cursor.execute('''
            INSERT OR IGNORE INTO market_ticker_registry (
                ticker, display_name, region, asset_type, exchange, currency,
                future_ticker, future_display_name, invert_color, is_pulse_tile,
                pulse_sort_order, is_pulse_mobile, sort_order, context_blurb, baseline_parquet
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', row)


def _seed_learn_cards(cursor) -> None:
    level_order = {section_id: i + 1 for i, (section_id, _) in enumerate(learn_cards_seed.LEVELS)}
    texts = glossary_card_text.derive_card_texts()
    seeded_keys = []
    keys_without_text = []
    for card in learn_cards_seed.CARDS:
        seeded_keys.append(card["term_key"])
        title = glossary_card_text.normalize_title(card["term_title"])
        explanation, candle_html = texts.get(title, ("", None))
        if not explanation:
            keys_without_text.append(card["term_key"])
        cursor.execute('''
            INSERT INTO learn_cards (
                term_key, section_id, level_order, term_title, question, answer, distractors,
                explanation, candle_html
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(term_key) DO UPDATE SET
                section_id=excluded.section_id, level_order=excluded.level_order,
                term_title=excluded.term_title, question=excluded.question,
                answer=excluded.answer, distractors=excluded.distractors,
                explanation=CASE WHEN excluded.explanation = '' THEN learn_cards.explanation ELSE excluded.explanation END,
                candle_html=CASE WHEN excluded.explanation = '' THEN learn_cards.candle_html ELSE excluded.candle_html END,
                updated_at=datetime('now')
        ''', (
            card["term_key"], card["section_id"], level_order[card["section_id"]],
            card["term_title"], card["question"], card["answer"], json.dumps(card["distractors"]),
            explanation, candle_html
        ))
    if keys_without_text:
        logger.error(
            "Learn cards without glossary text, stored text kept (%d): %s",
            len(keys_without_text), ", ".join(keys_without_text[:10]),
        )
    if seeded_keys:
        placeholders = ",".join("?" for _ in seeded_keys)
        cursor.execute(f"DELETE FROM learn_cards WHERE term_key NOT IN ({placeholders})", seeded_keys)
        cursor.execute(f"DELETE FROM learn_term_state WHERE term_key NOT IN ({placeholders})", seeded_keys)


DEFAULT_PENSION_BENCHMARK_TICKERS = [
    ("URTH", "MSCI World Index"),
    ("VWRL.L", "FTSE All-World Index"),
]


def _seed_pension_benchmark_defaults(cursor) -> None:
    cursor.execute(
        "SELECT id FROM accounts WHERE account_type = 'Pension' AND deleted_at IS NULL "
        "AND id NOT IN (SELECT DISTINCT account_id FROM account_benchmark_tickers)"
    )
    for row in cursor.fetchall():
        for sort_order, (ticker, display_name) in enumerate(DEFAULT_PENSION_BENCHMARK_TICKERS):
            cursor.execute(
                "INSERT OR IGNORE INTO account_benchmark_tickers (account_id, ticker, display_name, sort_order) "
                "VALUES (?, ?, ?, ?)",
                (row["id"], ticker, display_name, sort_order)
            )


def _ensure_watchlist_account() -> None:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM accounts WHERE account_type = 'Watchlist' AND deleted_at IS NULL LIMIT 1")
        if cursor.fetchone() is None:
            cursor.execute(
                "INSERT INTO accounts (name, currency, initial_cash, account_type) VALUES (?, ?, 0, 'Watchlist')",
                ("Watchlist", BASE_CURRENCY)
            )
            conn.commit()
            logger.info("Created default Watchlist account.")
    except Exception as e:
        logger.error("Failed to ensure Watchlist account exists: %s", e)
    finally:
        if conn:
            conn.close()


def _import_legacy_watchlist_json() -> None:
    """One-time import: watchlist_items replaces watchlist.json as the watchlist's source of truth."""
    if not os.path.exists(WATCHLIST_PATH):
        return
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM watchlist_items")
        if cursor.fetchone()[0] != 0:
            return
        with open(WATCHLIST_PATH) as f:
            tickers = json.load(f).get("watchlist", [])
        cursor.execute("SELECT id FROM accounts WHERE account_type = 'Watchlist' AND deleted_at IS NULL LIMIT 1")
        wl_row = cursor.fetchone()
        if not wl_row or not tickers:
            return
        logger.info("[MIGRATION] Importing %s tickers from watchlist.json into watchlist_items...", len(tickers))
        for ticker in tickers:
            if not is_valid_ticker(ticker):
                logger.warning("[MIGRATION] Skipping invalid watchlist.json ticker %r", ticker)
                continue
            cursor.execute(
                "SELECT company_name, currency, quote_type FROM stock_signals WHERE ticker = ?", (ticker,)
            )
            cached = cursor.fetchone()
            company_name = cached["company_name"] if cached else None
            currency = cached["currency"] if cached else None
            quote_type = cached["quote_type"] if cached else None
            exchange = time_engine.ticker_exchange(ticker, currency) if currency else None
            cursor.execute(
                """INSERT OR IGNORE INTO watchlist_items
                       (account_id, ticker, company_name, currency, quote_type, exchange)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (wl_row["id"], ticker, company_name, currency, quote_type, exchange)
            )
        conn.commit()
    except Exception as e:
        logger.error("[MIGRATION ERROR] watchlist.json import failed: %s", e)
    finally:
        if conn:
            conn.close()


_MCP_WRITE_LOG_DDL = """
CREATE TABLE IF NOT EXISTS {table} (
    id              TEXT PRIMARY KEY,
    kind            TEXT NOT NULL,
    credential_kind TEXT NOT NULL,
    credential_id   INTEGER NOT NULL,
    ticker          TEXT,
    account_id      INTEGER,
    expected        TEXT NOT NULL,
    proposed        TEXT NOT NULL,
    summary         TEXT NOT NULL,
    status          TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    expires_at      TEXT NOT NULL,
    executed_at     TEXT,
    undone_at       TEXT,
    previous_state  TEXT,
    new_state       TEXT,
    undo_of         TEXT,
    failure_reason  TEXT
)
"""
_MCP_WRITE_LOG_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_mcp_write_log_credential ON mcp_write_log (credential_kind, credential_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_mcp_write_log_created_at ON mcp_write_log (created_at)",
)


_PORTFOLIO_HEAT_INDEX_DDL = """
    CREATE TABLE IF NOT EXISTS {table} (
        scope TEXT PRIMARY KEY,
        scope_label TEXT NOT NULL,
        phi_score REAL,
        tier TEXT,
        var_pct_of_equity REAL,
        var_tier TEXT,
        max_correlation REAL,
        correlation_tier TEXT,
        drawdown_pct REAL,
        drawdown_tier TEXT,
        breakdown_json TEXT,
        weighted_correlation REAL,
        raw_tier TEXT,
        fund_contents_unknown TEXT,
        method_version INTEGER,
        last_updated TEXT NOT NULL
    )
"""

_TICKER_RISK_CONTRIBUTION_DDL = """
    CREATE TABLE IF NOT EXISTS {table} (
        ticker TEXT PRIMARY KEY,
        risk_score REAL,
        risk_tier TEXT,
        marginal_var_contribution_pct REAL,
        max_pairwise_correlation REAL,
        stop_distance_pct REAL,
        last_updated TEXT NOT NULL
    )
"""


def _rename_freetrade_listings(cursor) -> None:
    names = {r[0] for r in cursor.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name IN ('freetrade_eu_listings', 'freetrade_listings')")}
    if "freetrade_eu_listings" not in names:
        return
    if "freetrade_listings" in names:
        if cursor.execute("SELECT COUNT(*) FROM freetrade_listings").fetchone()[0]:
            return
        cursor.execute("DROP TABLE freetrade_listings")
    cursor.execute("ALTER TABLE freetrade_eu_listings RENAME TO freetrade_listings")


def init_db() -> None:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS stock_signals (
                ticker TEXT PRIMARY KEY,
                last_updated TIMESTAMP,
                price_time TEXT,
                company_name TEXT,
                sector TEXT,
                currency TEXT,
                country TEXT,
                quote_type TEXT,

                -- Core Technicals
                current_price REAL,
                ma_5_day REAL,
                ma_10_day REAL,
                ma_21_day REAL,
                ma_50_day REAL,
                ma_200_day REAL,
                trend_50d TEXT,
                trend_200d TEXT,
                rsi_14 REAL,
                atr_stop_loss REAL,

                -- Price Action
                fifty_two_week_low REAL,
                fifty_two_week_high REAL,

                -- Fundamental Valuation (Equities)
                trailing_pe REAL,
                forward_pe REAL,
                peter_lynch_peg REAL,
                price_to_book REAL,
                price_to_sales REAL,
                free_cash_flow REAL,
                market_cap REAL,

                -- Profitability & Health (Equities)
                profit_margin REAL,
                roe REAL,
                revenue_growth REAL,
                debt_to_equity REAL,
                current_ratio REAL,
                operating_cash_flow REAL,

                -- Fundamental Valuation (Funds & ETFs)
                ytd_return REAL,
                total_assets REAL,
                nav_price REAL,
                expense_ratio REAL,
                top_holdings TEXT,
                sector_weightings TEXT,
                holdings_updated_at TEXT,

                -- Sentiment & Dividends
                dividend_yield REAL,
                ex_dividend_date TEXT,
                target_price REAL,
                analyst_rating TEXT,
                next_earnings_date TEXT,
                next_earnings_is_estimate INTEGER,
                short_interest REAL,
                institutional_ownership REAL,
                beta REAL,
                yield_correlation REAL,

                -- System Outputs
                composite_score INTEGER,
                overall_signal TEXT,
                educational_notes TEXT,
                setup_tags TEXT,
                ml_confidence REAL,
                score_method TEXT DEFAULT 'HARDCODED',

                piotroski_f_score REAL,
                altman_z_score REAL,
                beneish_m_score REAL,
                forensic_last_updated TEXT,
                piotroski_checks INTEGER,
                forensic_flags TEXT,
                forensic_unsuited TEXT,
                forensic_period_end TEXT
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS system_notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                message_type TEXT,
                message_text TEXT,
                is_read BOOLEAN DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'sent'
            )
        ''')
        # Migration: add status column to existing databases that predate this schema change
        try:
            cursor.execute("ALTER TABLE system_notifications ADD COLUMN status TEXT NOT NULL DEFAULT 'sent'")
        except Exception:
            pass  # Column already exists

        # Alert deduplication ledger — single source of truth for intraday suppression.
        # Keyed by (engine, ticker); one row per active condition, updated in-place on fire.
        # Decoupled from system_notifications so display logic and dedup logic never interfere.
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS alert_state (
                engine TEXT NOT NULL,
                ticker TEXT NOT NULL,
                fingerprint TEXT,
                last_price REAL,
                last_fired_utc TEXT,
                armed INTEGER NOT NULL DEFAULT 1,
                fire_count INTEGER NOT NULL DEFAULT 0,
                state_date TEXT,
                PRIMARY KEY (engine, ticker)
            )
        ''')

        # Per held ticker: Yahoo's 5m-bar volume over its daily-bar volume, learned once per settled session (NULL coverage = too few sessions).
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS intraday_volume_coverage (
                ticker TEXT PRIMARY KEY,
                coverage REAL,
                sessions INTEGER NOT NULL,
                dispersion REAL,
                computed_at TEXT NOT NULL
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS data_migrations (
                name TEXT PRIMARY KEY,
                applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS market_pulse_cache (
                ticker TEXT PRIMARY KEY,
                name TEXT,
                price REAL,
                change_pts REAL,
                change_pct REAL,
                is_positive BOOLEAN,
                last_updated REAL,
                market_state TEXT,
                extended_price REAL,
                extended_change_pts REAL,
                extended_change_pct REAL,
                extended_session TEXT,
                extended_quote_time REAL,
                regular_quote_time REAL,
                fx_rate REAL,
                fx_updated_at REAL,
                market_state_updated_at REAL
            )
        ''')

        # Single source of truth for every index/commodity/FX ticker tracked anywhere in the
        # app (Markets page + Market Pulse) — see AGENTS.md central-engine rule for ticker data.
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS market_ticker_registry (
                ticker               TEXT PRIMARY KEY,
                display_name         TEXT NOT NULL,
                region               TEXT NOT NULL,
                asset_type           TEXT NOT NULL,
                exchange             TEXT,
                currency             TEXT NOT NULL DEFAULT 'USD',
                future_ticker        TEXT,
                future_display_name  TEXT,
                invert_color         INTEGER NOT NULL DEFAULT 0,
                is_pulse_tile        INTEGER NOT NULL DEFAULT 0,
                pulse_sort_order     INTEGER NOT NULL DEFAULT 0,
                is_pulse_mobile      INTEGER NOT NULL DEFAULT 1,
                sort_order           INTEGER NOT NULL DEFAULT 0,
                enabled              INTEGER NOT NULL DEFAULT 1,
                context_blurb        TEXT,
                baseline_parquet     TEXT,
                created_at           TEXT DEFAULT (datetime('now')),
                updated_at           TEXT DEFAULT (datetime('now'))
            )
        ''')

        # Yahoo's own exchange timezone and regular-window end for instruments no exchange_calendars
        # calendar models (FX, futures, rates); data_engine judges their daily bars against it.
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS instrument_sessions (
                ticker        TEXT PRIMARY KEY,
                exchange_tz   TEXT NOT NULL,
                regular_end   TEXT NOT NULL,
                updated_at    TEXT NOT NULL
            )
        ''')

        # Today's-session intraday points per ticker, feeding the Markets page mini sparkline.
        # Full replace on each fetch cycle (see market_pulse_write.fetch_and_save_pulse) — rows are
        # left untouched when the market is closed so the last session's line persists.
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS market_pulse_sparkline (
                ticker TEXT NOT NULL,
                ts     REAL NOT NULL,
                price  REAL NOT NULL,
                PRIMARY KEY (ticker, ts)
            )
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_market_pulse_sparkline_ticker ON market_pulse_sparkline(ticker)')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS quant_signals (
                ticker TEXT,
                date TEXT,
                close_price REAL,
                volume INTEGER,
                rsi_14 REAL,
                macd REAL,
                macd_signal REAL,
                macd_hist REAL,
                sma_50 REAL,
                sma_200 REAL,
                volume_surge BOOLEAN,
                bullish_cross BOOLEAN,
                ml_confidence_score REAL,
                sentiment_score REAL,
                var_95 REAL,
                cvar_95 REAL,
                mom_1m REAL,
                mom_3m REAL,
                mom_6m REAL,
                mom_12m_skip1m REAL,
                atr_pct REAL,
                hist_vol_20 REAL,
                rel_strength_5d REAL,
                rel_strength_20d REAL,
                composite_score INTEGER,
                overall_signal TEXT,
                PRIMARY KEY (ticker, date)
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS quant_scan_states (
                scan_date TEXT,
                scan_type TEXT,
                last_processed_ticker TEXT,
                status TEXT,
                PRIMARY KEY (scan_date, scan_type)
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS earnings_volatility (
                ticker TEXT PRIMARY KEY,
                next_earnings_date TEXT,
                implied_move_pct REAL,
                historical_avg_move_pct REAL,
                edge_score REAL,
                implied_move_reason TEXT,
                past_move_min_pct REAL,
                past_move_max_pct REAL,
                past_move_count INTEGER,
                move_sessions INTEGER,
                options_volume INTEGER,
                last_updated TEXT,
                drift_avg_pct_1d REAL,
                drift_up_count_1d INTEGER,
                drift_sample_size_1d INTEGER,
                drift_avg_pct_5d REAL,
                drift_up_count_5d INTEGER,
                drift_sample_size_5d INTEGER,
                drift_avg_pct_20d REAL,
                drift_up_count_20d INTEGER,
                drift_sample_size_20d INTEGER
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS earnings_volatility_history (
                ticker        TEXT NOT NULL,
                scan_date     TEXT NOT NULL,
                edge_score    REAL,
                drift_avg_pct_5d REAL,
                earnings_date TEXT,
                underlying_price REAL,
                strike REAL,
                straddle_price REAL,
                options_expiry TEXT,
                UNIQUE(ticker, scan_date)
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS earnings_drift_predictions (
                id                     INTEGER PRIMARY KEY AUTOINCREMENT,
                ticker                 TEXT NOT NULL,
                earnings_date          TEXT NOT NULL,
                predicted_ts           TEXT NOT NULL,
                pre_earnings_close     REAL NOT NULL,
                sample_size            INTEGER,
                predicted_pct_1d       REAL,
                target_date_1d         TEXT,
                actual_price_1d        REAL,
                actual_date_1d         TEXT,
                direction_correct_1d   INTEGER,
                predicted_pct_5d       REAL,
                target_date_5d         TEXT,
                actual_price_5d        REAL,
                actual_date_5d         TEXT,
                direction_correct_5d   INTEGER,
                predicted_pct_20d      REAL,
                target_date_20d        TEXT,
                actual_price_20d       REAL,
                actual_date_20d        TEXT,
                direction_correct_20d  INTEGER,
                UNIQUE(ticker, earnings_date)
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS market_universe (
                ticker TEXT PRIMARY KEY,
                company_name TEXT,
                sector TEXT,
                industry TEXT,
                country TEXT,
                exchange TEXT,
                is_freetrade BOOLEAN DEFAULT 0,
                is_index BOOLEAN DEFAULT 0,
                index_membership TEXT,
                freetrade_subtitle TEXT,
                freetrade_url TEXT,
                last_updated TEXT,
                quote_type TEXT,
                isin TEXT,
                freetrade_enriched_at TEXT,
                freetrade_page_missing_at TEXT,
                index_added_at TEXT,
                market_cap REAL,
                market_cap_currency TEXT,
                market_cap_at TEXT
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS index_membership_misses (
                ticker TEXT NOT NULL,
                index_key TEXT NOT NULL,
                missed_scrapes INTEGER NOT NULL,
                PRIMARY KEY (ticker, index_key)
            )
        ''')

        _rename_freetrade_listings(cursor)
        # One row per EU sitemap entry and per UK fund (country GB, symbol = ISIN); status pending -> resolved | unresolved | manual. An unresolved entry is
        # never retried automatically: only an exact ISIN match on the Freetrade venue (the London Stock Exchange for a fund), or the operator's own mapping, flags it.
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS freetrade_listings (
                country TEXT NOT NULL,
                symbol TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                ticker TEXT,
                isin TEXT,
                venue_mic TEXT,
                currency TEXT,
                company_name TEXT,
                reason TEXT,
                checked_at TEXT,
                page_missing_at TEXT,
                PRIMARY KEY (country, symbol)
            )
        ''')

        # --- CENTRALIZED STATIC ASSET PROFILES (3NF NORMALIZATION) ---
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS asset_profiles (
                ticker TEXT PRIMARY KEY,
                company_name TEXT,
                sector TEXT,
                industry TEXT,
                country TEXT,
                exchange TEXT,
                currency TEXT,
                quote_type TEXT,
                business_summary TEXT,
                last_verified_date TIMESTAMP
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS profile_empty_strikes (
                ticker TEXT PRIMARY KEY,
                strikes INTEGER NOT NULL,
                last_empty_at TIMESTAMP NOT NULL,
                history_strikes INTEGER NOT NULL DEFAULT 0,
                last_history_empty_at TIMESTAMP
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS company_name_overrides (
                ticker       TEXT PRIMARY KEY,
                display_name TEXT NOT NULL,
                updated_at   TIMESTAMP
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS market_regimes (
                date TEXT PRIMARY KEY,
                vix_close REAL,
                spy_volatility REAL,
                us_turbulence REAL,
                us_regime_label TEXT,
                ftse_volatility REAL,
                uk_turbulence REAL,
                uk_regime_label TEXT
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS macro_regimes (
                date TEXT PRIMARY KEY,
                tyx_close REAL,
                tnx_close REAL,
                dxy_close REAL,
                uk_gilt_close REAL,
                gbpusd_close REAL,
                us_yield_velocity REAL,
                us_threat_level TEXT,
                uk_yield_velocity REAL,
                uk_threat_level TEXT
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS macro_calendar (
                event_id TEXT PRIMARY KEY,
                event_date TIMESTAMP,
                currency TEXT,
                impact TEXT,
                event_name TEXT,
                forecast_val REAL,
                previous_val REAL,
                actual_val REAL,
                post_event_spy_gap REAL,
                is_event_passed BOOLEAN DEFAULT 0,
                alert_dispatched BOOLEAN DEFAULT 0,
                forecast_text TEXT,
                previous_text TEXT,
                actual_text TEXT
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS macro_indicators (
                date TEXT PRIMARY KEY,
                us_m2 REAL,
                us_jobless_claims REAL,
                us_high_yield_spread REAL,
                us_yield_curve REAL,
                uk_m4 REAL,
                uk_corporate_spread REAL,
                uk_cpi_inflation REAL,
                uk_claimant_count REAL
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS macro_publication_dates (
                indicator    TEXT NOT NULL,
                published_on TEXT NOT NULL,
                PRIMARY KEY (indicator, published_on)
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS treasury_auction_results (
                cusip          TEXT NOT NULL,
                maturity_label TEXT NOT NULL,
                auction_date   TEXT NOT NULL,
                high_yield     REAL,
                bid_to_cover   REAL,
                tail_bp        REAL,
                direct_pct     REAL,
                indirect_pct   REAL,
                dealer_pct     REAL,
                offering_amt   REAL,
                alert_fired    INTEGER DEFAULT 0,
                PRIMARY KEY (cusip, auction_date)
            )
        ''')

        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_treasury_auction_date "
            "ON treasury_auction_results(auction_date)"
        )

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS scheduled_dependency_update (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                scheduled_for TEXT NOT NULL,
                changes TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS scheduler_run_log (
                job_id TEXT PRIMARY KEY,
                last_run TEXT NOT NULL,
                last_started TEXT,
                last_duration_sec REAL,
                avg_duration_sec REAL,
                last_status TEXT
            )
        ''')

        cursor.execute("PRAGMA table_info(scheduler_run_log)")
        sched_log_cols = {row[1] for row in cursor.fetchall()}
        for col_name, data_type in (("last_started", "TEXT"), ("last_duration_sec", "REAL"), ("avg_duration_sec", "REAL"), ("last_status", "TEXT")):
            if col_name not in sched_log_cols:
                cursor.execute(f"ALTER TABLE scheduler_run_log ADD COLUMN {col_name} {data_type}")

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS scheduler_run_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT NOT NULL,
                duration_sec REAL NOT NULL,
                trigger_source TEXT NOT NULL CHECK(trigger_source IN ('scheduled', 'manual')),
                status TEXT NOT NULL CHECK(status IN ('success', 'error')),
                error_detail TEXT
            )
        ''')
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_scheduler_run_history_job_started "
            "ON scheduler_run_history(job_id, started_at DESC, id DESC)"
        )

        # --- X-RAY RISK CACHE (Tier C — yfinance pre-compute) ---
        # Per-ticker beta and annualised volatility vs the configured benchmark.
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS xray_risk_cache (
                ticker TEXT NOT NULL,
                benchmark TEXT NOT NULL,
                last_updated TEXT NOT NULL,
                beta REAL,
                annualized_vol REAL,
                base_currency TEXT,
                PRIMARY KEY (ticker, benchmark)
            )
        ''')

        # Full pairwise correlation matrix stored as JSON blobs.
        # One row per benchmark — cheapest way to reconstruct the N×N matrix.
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS xray_correlation_matrix (
                benchmark TEXT PRIMARY KEY,
                last_updated TEXT NOT NULL,
                tickers_json TEXT NOT NULL,
                matrix_json TEXT NOT NULL,
                daily_matrix_json TEXT,
                base_currency TEXT
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS sector_volatility (
                sector TEXT NOT NULL,
                base_currency TEXT NOT NULL,
                multi_day_vol REAL NOT NULL,
                shares INTEGER NOT NULL,
                last_updated TEXT NOT NULL,
                multi_day_beta REAL,
                PRIMARY KEY (sector, base_currency)
            )
        ''')

        # Portfolio Heat Index (PHI) — one row per account scope ("all" or "acct:{id}"),
        # matching xray_engine.resolve_scope_holdings()'s scope convention.
        cursor.execute(_PORTFOLIO_HEAT_INDEX_DDL.format(table="portfolio_heat_index"))

        # Per-ticker Risk Contribution tier for the "all" scope combined portfolio —
        # backs the Portfolio page's "Heat Index" column.
        cursor.execute(_TICKER_RISK_CONTRIBUTION_DDL.format(table="ticker_risk_contribution"))

        # Pre-Trade Gatekeeper (Pillar A) — append-only audit trail of every what-if check run
        # from the Stock Detail Risk-Based Position Sizing panel. Not a snapshot table like the two above:
        # a verdict can be produced many times a day for the same ticker as the user adjusts
        # size, so it is keyed on an autoincrement id, not (ticker, scope).
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS pretrade_check_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ticker TEXT NOT NULL,
                scope TEXT NOT NULL,
                proposed_value REAL NOT NULL,
                verdict TEXT NOT NULL,
                breached_constraint TEXT,
                phi_score REAL,
                var_pct_of_equity REAL,
                max_correlation REAL,
                suggested_reduced_value REAL,
                created_at TEXT NOT NULL,
                weighted_correlation REAL
            )
        ''')

        # One row per ticker per day the Quant Scan runs — lets the Risk Orchestrator Digest
        # (C1) answer "did this stop move up since the last rollup" without depending on a
        # previous digest run having actually succeeded.
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS atr_stop_history (
                ticker TEXT NOT NULL,
                date TEXT NOT NULL,
                atr_stop_loss REAL,
                PRIMARY KEY (ticker, date)
            )
        ''')

        # Per-holding dividend yield cache (one live Ghostfolio call per holding,
        # done on the scheduler job so page load never blocks on it).
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS xray_dividend_cache (
                ticker TEXT NOT NULL,
                data_source TEXT NOT NULL,
                last_updated TEXT NOT NULL,
                dividend_yield_pct REAL,
                dividend_in_base_currency REAL,
                PRIMARY KEY (ticker, data_source)
            )
        ''')

        # Orphaned (2026-06-29) — superseded by xray_returns_cache below, which stores per-ticker
        # series so a weighted return series can be derived for any account scope, not just a
        # Ghostfolio-only global one. Table kept (not dropped) per this codebase's convention for
        # superseded cache tables (see smgb_predictions); no code reads or writes it anymore.
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS xray_portfolio_returns_cache (
                benchmark TEXT PRIMARY KEY,
                last_updated TEXT NOT NULL,
                dates_json TEXT NOT NULL,
                returns_json TEXT NOT NULL,
                benchmark_returns_json TEXT NOT NULL
            )
        ''')

        # Per-ticker daily return series (same data already fetched for beta/vol/correlation in
        # XRayRiskComputer.compute_and_cache) so assemble_xray_report can derive a weighted
        # portfolio return series for ANY account scope at request time, with no live yfinance
        # call and no Ghostfolio dependency.
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS xray_returns_cache (
                ticker TEXT NOT NULL,
                benchmark TEXT NOT NULL,
                last_updated TEXT NOT NULL,
                dates_json TEXT NOT NULL,
                returns_json TEXT NOT NULL,
                PRIMARY KEY (ticker, benchmark)
            )
        ''')

        # Score history — one row per (ticker, trading_date); upserted on every scan run.
        # Accumulates over time so a forward-returns analysis can be run after 6+ months.
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS score_history (
                ticker TEXT NOT NULL,
                date TEXT NOT NULL,
                score INTEGER NOT NULL,
                signal TEXT NOT NULL,
                close_price REAL,
                PRIMARY KEY (ticker, date)
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS ai_contagion_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scan_ts TEXT NOT NULL,
                leader_count INTEGER NOT NULL DEFAULT 0,
                etf_count INTEGER NOT NULL DEFAULT 0,
                alert_fired INTEGER NOT NULL DEFAULT 0,
                payload_json TEXT
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS news_articles (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                article_id   TEXT    UNIQUE NOT NULL,
                ticker       TEXT    NOT NULL,
                company_name TEXT,
                source_list  TEXT    NOT NULL,
                headline     TEXT    NOT NULL,
                summary      TEXT,
                full_text    TEXT,
                body_fetched INTEGER DEFAULT 0,
                url          TEXT,
                publisher    TEXT,
                published_at    INTEGER NOT NULL,
                is_premium      INTEGER DEFAULT 0,
                fetched_at      INTEGER NOT NULL,
                sentiment_score REAL,
                sentiment_label TEXT,
                feed_source     TEXT NOT NULL DEFAULT 'yahoo',
                published_precision TEXT,
                on_finviz       INTEGER NOT NULL DEFAULT 0
            )
        ''')
        cursor.execute('''
            CREATE INDEX IF NOT EXISTS idx_news_published
            ON news_articles(published_at DESC)
        ''')
        cursor.execute('''
            CREATE INDEX IF NOT EXISTS idx_news_ticker
            ON news_articles(ticker)
        ''')
        cursor.execute('''
            CREATE INDEX IF NOT EXISTS idx_news_source
            ON news_articles(source_list)
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS gfetcher_request_log (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                requested_at  TEXT    NOT NULL,
                ticker        TEXT,
                interface     TEXT    NOT NULL,
                kind          TEXT    NOT NULL,
                http_status   INTEGER,
                outcome       TEXT    NOT NULL,
                duration_ms   INTEGER,
                retry_after_s INTEGER
            )
        ''')
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_gfetcher_request_log_at ON gfetcher_request_log(requested_at)")
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS gfetcher_state (
                interface            TEXT PRIMARY KEY,
                cooldown_until       TEXT,
                cooldown_reason      TEXT,
                consecutive_refusals INTEGER NOT NULL DEFAULT 0,
                last_success_at      TEXT
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS gfetcher_symbol_map (
                ticker            TEXT PRIMARY KEY,
                google_symbol     TEXT,
                google_exchange   TEXT,
                kind              TEXT NOT NULL,
                verified_at       TEXT,
                verified_title    TEXT,
                last_probe_status TEXT NOT NULL
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS gfetcher_publishers (
                domain            TEXT PRIMARY KEY,
                policy            TEXT NOT NULL,
                source            TEXT NOT NULL,
                reason            TEXT,
                full_count        INTEGER NOT NULL DEFAULT 0,
                short_count       INTEGER NOT NULL DEFAULT 0,
                blocked_count     INTEGER NOT NULL DEFAULT 0,
                paywall_count     INTEGER NOT NULL DEFAULT 0,
                unreachable_count INTEGER NOT NULL DEFAULT 0,
                no_text_count     INTEGER NOT NULL DEFAULT 0,
                error_count       INTEGER NOT NULL DEFAULT 0,
                recent            TEXT NOT NULL DEFAULT '',
                updated_at        TEXT NOT NULL
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS gfetcher_ticker_state (
                ticker             TEXT PRIMARY KEY,
                scope              TEXT NOT NULL,
                last_fetched_at    TEXT,
                last_article_count INTEGER,
                empty_streak       INTEGER NOT NULL DEFAULT 0
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS gfetcher_leads (
                url        TEXT PRIMARY KEY,
                domain     TEXT NOT NULL,
                headline   TEXT NOT NULL,
                lead       TEXT NOT NULL,
                fetched_at TEXT NOT NULL
            )
        ''')
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_gfetcher_leads_domain ON gfetcher_leads(domain)")
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS gfetcher_crashes (
                url           TEXT PRIMARY KEY,
                crashes       INTEGER NOT NULL,
                last_crash_at TEXT NOT NULL
            )
        ''')

        # --- INTRADAY DIP RADAR ---
        # Tracks which tickers are armed for today's session (one row per ticker).
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS intraday_monitors (
                ticker       TEXT PRIMARY KEY,
                date_added   DATE NOT NULL,
                expire_date  DATE NOT NULL DEFAULT (date('now')),
                is_active    INTEGER NOT NULL DEFAULT 1,
                activated_by TEXT
            )
        ''')

        # Persists the latest scan result per ticker so the UI can poll without waiting.
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS intraday_monitor_results (
                ticker          TEXT PRIMARY KEY,
                scan_ts         DATETIME NOT NULL,
                current_price   REAL,
                reversal_score  INTEGER,
                is_bottoming    INTEGER,
                reasons_json    TEXT,
                rsi             REAL,
                bb_lower        REAL,
                vwap            REAL,
                vwap_lower      REAL,
                vwap_deviation  REAL,
                vol_climax      INTEGER
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS model_training_log (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                model_name      TEXT    NOT NULL,
                trained_at      TEXT    NOT NULL,
                n_samples       INTEGER,
                cv_score_mean   REAL,
                cv_score_std    REAL,
                score_metric    TEXT
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS smgb_predictions (
                id                       INTEGER PRIMARY KEY AUTOINCREMENT,
                prediction_date          TEXT NOT NULL,
                target_date              TEXT NOT NULL,
                prediction_type          TEXT NOT NULL DEFAULT 'next_open',
                predicted_price          REAL,
                actual_open              REAL,
                predicted_change_pct     REAL,
                actual_change_pct        REAL,
                last_smgb_close          REAL,
                holdings_predicted_price REAL,
                regression_predicted_price REAL,
                signal_source            TEXT,
                data_source              TEXT,
                fx_rate                  REAL,
                r_squared                REAL,
                absolute_error           REAL,
                pct_error                REAL,
                direction_correct        INTEGER,
                created_at               TEXT DEFAULT (datetime('now')),
                UNIQUE(target_date, prediction_type)
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS etf_predictor_configs (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                name            TEXT NOT NULL,
                etf_ticker      TEXT NOT NULL,
                constituents    TEXT NOT NULL,
                enabled         INTEGER NOT NULL DEFAULT 1,
                auto_schedule   INTEGER NOT NULL DEFAULT 0,
                pre_run_time    TEXT DEFAULT '13:30',
                post_run_time   TEXT DEFAULT '22:00',
                deleted_at      TEXT DEFAULT NULL,
                created_at      TEXT DEFAULT (datetime('now'))
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS etf_predictor_predictions (
                id                         INTEGER PRIMARY KEY AUTOINCREMENT,
                config_id                  INTEGER NOT NULL,
                run_at                     TEXT NOT NULL,
                prediction_date            TEXT NOT NULL,
                target_date                TEXT NOT NULL,
                prediction_type            TEXT NOT NULL DEFAULT 'next_open',
                predicted_price            REAL,
                actual_open                REAL,
                predicted_change_pct       REAL,
                actual_change_pct          REAL,
                last_etf_close             REAL,
                holdings_predicted_price   REAL,
                regression_predicted_price REAL,
                bias_corrected_price       REAL,
                bias_corrected_change_pct  REAL,
                blended_price              REAL,
                blended_change_pct         REAL,
                signal_source              TEXT,
                data_source                TEXT,
                fx_rate                    REAL,
                r_squared                  REAL,
                absolute_error             REAL,
                pct_error                  REAL,
                direction_correct          INTEGER,
                constituent_snapshot       TEXT,
                wrong_base                 INTEGER NOT NULL DEFAULT 0,
                created_at                 TEXT DEFAULT (datetime('now')),
                UNIQUE(config_id, target_date, prediction_type)
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS trap_monitor_results (
                ticker               TEXT PRIMARY KEY,
                phase                TEXT,
                bull_trap_level      TEXT,
                bull_trap_vol_ratio  REAL,
                bull_trap_notes      TEXT,
                bear_trap_level      TEXT,
                bear_trap_notes      TEXT,
                cap_level            TEXT,
                cap_vol_zscore       REAL,
                cap_notes            TEXT,
                wyckoff_level        TEXT,
                wyckoff_bb_width     REAL,
                wyckoff_notes        TEXT,
                ema_distance         REAL,
                rsi                  REAL,
                scan_ts              TEXT
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS pairs_spread_results (
                pair_key      TEXT PRIMARY KEY,
                scope         TEXT NOT NULL DEFAULT 'portfolio_watchlist',
                ticker_a      TEXT NOT NULL,
                ticker_b      TEXT NOT NULL,
                currency      TEXT,
                correlation   REAL,
                zscore        REAL,
                spread_mean   REAL,
                spread_std    REAL,
                last_spread   REAL,
                direction     TEXT,
                scan_ts       TEXT NOT NULL
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS sector_relative_momentum_results (
                ticker             TEXT NOT NULL,
                window_sessions    INTEGER NOT NULL,
                as_of_date         TEXT NOT NULL,
                status             TEXT NOT NULL,
                sector             TEXT,
                currency           TEXT,
                window_start_date  TEXT,
                cohort_size        INTEGER,
                peer_count         INTEGER,
                own_return         REAL,
                peer_return        REAL,
                relative_return_pp REAL,
                rank               INTEGER,
                percentile         REAL,
                input_revision     TEXT,
                computed_at        TEXT NOT NULL,
                PRIMARY KEY (ticker, window_sessions, as_of_date)
            )
        ''')
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_sector_rel_mom_computed_at ON sector_relative_momentum_results(computed_at)")

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS reverse_dcf (
                ticker               TEXT PRIMARY KEY,
                computed_at          TEXT NOT NULL,
                status               TEXT NOT NULL,
                na_reason            TEXT,
                implied_fcf_cagr     REAL,
                historical_cagr      REAL,
                anchor_type          TEXT,
                expectation_gap      REAL,
                verdict              TEXT,
                discount_rate        REAL,
                terminal_growth      REAL,
                risk_free            REAL,
                risk_free_source     TEXT,
                beta                 REAL,
                fcf_base             REAL,
                fcf_base_type        TEXT,
                market_cap           REAL,
                enterprise_value     REAL,
                currency             TEXT,
                implied_revenue_cagr REAL,
                revenue_status       TEXT,
                target_margin        REAL,
                target_margin_source TEXT,
                current_margin       REAL,
                recent_first_period    TEXT,
                recent_last_period     TEXT,
                long_term_cagr         REAL,
                long_term_anchor_type  TEXT,
                long_term_gap          REAL,
                long_term_verdict      TEXT,
                long_term_years        INTEGER,
                long_term_first_period TEXT,
                long_term_last_period  TEXT,
                long_term_na_reason    TEXT
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS trap_phase_history (
                id                    INTEGER PRIMARY KEY AUTOINCREMENT,
                ticker                TEXT NOT NULL,
                phase                 TEXT NOT NULL,
                scan_date             TEXT NOT NULL,
                scan_ts               TEXT NOT NULL,
                close_price           REAL,
                rsi                   REAL,
                ema_distance          REAL,
                bull_trap_vol_ratio   REAL,
                cap_vol_zscore        REAL,
                wyckoff_bb_width      REAL,
                actual_price_14d      REAL,
                actual_date_14d       TEXT,
                direction_correct_14d INTEGER,
                actual_price_30d      REAL,
                actual_date_30d       TEXT,
                direction_correct_30d INTEGER,
                UNIQUE(ticker, scan_date)
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS head_shoulders_results (
                ticker            TEXT PRIMARY KEY,
                pattern_type      TEXT,
                phase             TEXT,
                l_shoulder_date   TEXT,
                l_shoulder_price  REAL,
                l_armpit_date     TEXT,
                l_armpit_price    REAL,
                head_date         TEXT,
                head_price        REAL,
                r_armpit_date     TEXT,
                r_armpit_price    REAL,
                r_shoulder_date   TEXT,
                r_shoulder_price  REAL,
                neck_slope        REAL,
                breakout_date     TEXT,
                breakout_price    REAL,
                measured_target   REAL,
                volume_confirms   INTEGER,
                rsi_divergence    INTEGER,
                pattern_r2        REAL,
                prior_trend_pct   REAL,
                scan_ts           TEXT
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS head_shoulders_history (
                id                    INTEGER PRIMARY KEY AUTOINCREMENT,
                ticker                TEXT NOT NULL,
                pattern_type          TEXT NOT NULL,
                phase                 TEXT NOT NULL,
                scan_date             TEXT NOT NULL,
                scan_ts               TEXT NOT NULL,
                close_price           REAL,
                measured_target       REAL,
                volume_confirms       INTEGER,
                rsi_divergence        INTEGER,
                pattern_r2            REAL,
                prior_trend_pct       REAL,
                actual_price_14d      REAL,
                actual_date_14d       TEXT,
                direction_correct_14d INTEGER,
                actual_price_30d      REAL,
                actual_date_30d       TEXT,
                direction_correct_30d INTEGER,
                UNIQUE(ticker, scan_date, pattern_type)
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS pattern_detection_results (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                ticker           TEXT NOT NULL,
                pattern_family   TEXT NOT NULL,
                pattern_type     TEXT,
                phase            TEXT,
                points_json      TEXT,
                lines_json       TEXT,
                breakout_date    TEXT,
                breakout_price   REAL,
                measured_target  REAL,
                volume_confirms  INTEGER,
                rsi_divergence   INTEGER,
                pattern_r2       REAL,
                prior_trend_pct  REAL,
                scan_ts          TEXT,
                UNIQUE(ticker, pattern_family)
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS pattern_detection_history (
                id                    INTEGER PRIMARY KEY AUTOINCREMENT,
                ticker                TEXT NOT NULL,
                pattern_family        TEXT NOT NULL,
                pattern_type          TEXT NOT NULL,
                phase                 TEXT NOT NULL,
                scan_date             TEXT NOT NULL,
                scan_ts               TEXT NOT NULL,
                close_price           REAL,
                measured_target       REAL,
                volume_confirms       INTEGER,
                rsi_divergence        INTEGER,
                pattern_r2            REAL,
                prior_trend_pct       REAL,
                actual_price_14d      REAL,
                actual_date_14d       TEXT,
                direction_correct_14d INTEGER,
                actual_price_30d      REAL,
                actual_date_30d       TEXT,
                direction_correct_30d INTEGER,
                UNIQUE(ticker, scan_date, pattern_family, pattern_type)
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS predicted_movers_history (
                id                   INTEGER PRIMARY KEY AUTOINCREMENT,
                ticker               TEXT NOT NULL,
                predicted_date       TEXT NOT NULL,
                predicted_ts         TEXT NOT NULL,
                close_price          REAL,
                price_q10            REAL NOT NULL,
                price_q90            REAL NOT NULL,
                target_date          TEXT NOT NULL,
                actual_price         REAL,
                actual_date          TEXT,
                direction_correct    INTEGER,
                within_band_correct  INTEGER,
                scope                TEXT,
                price_q50            REAL,
                hist_vol_20          REAL,
                UNIQUE(ticker, predicted_date)
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS price_range_log (
                date                 TEXT NOT NULL,
                ticker               TEXT NOT NULL,
                scored_at            TEXT NOT NULL,
                currency             TEXT NOT NULL,
                close_price          REAL NOT NULL,
                price_q10            REAL NOT NULL,
                price_q50            REAL,
                price_q90            REAL NOT NULL,
                hist_vol_20          REAL,
                median_value_traded  REAL NOT NULL,
                PRIMARY KEY (date, ticker)
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS ml_score_log_runs (
                id                INTEGER PRIMARY KEY,
                date              TEXT NOT NULL,
                exchange          TEXT NOT NULL,
                scored_at         TEXT NOT NULL,
                on_time           INTEGER NOT NULL,
                model_trained_at  TEXT,
                code_version      TEXT,
                label             TEXT NOT NULL,
                features          TEXT NOT NULL,
                rows              INTEGER NOT NULL
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS ml_score_log (
                date                 TEXT NOT NULL,
                ticker               TEXT NOT NULL,
                run_id               INTEGER NOT NULL,
                currency             TEXT NOT NULL,
                close_price          REAL NOT NULL,
                raw_score            REAL NOT NULL,
                ml_confidence_score  REAL NOT NULL,
                split_suspect        INTEGER,
                max_move_370         REAL,
                mom_12m_skip1m       REAL,
                mom_1m               REAL,
                hist_vol_20          REAL,
                atr_pct              REAL,
                volatility_120       REAL,
                beta_120             REAL,
                median_value_traded  REAL NOT NULL,
                PRIMARY KEY (date, ticker)
            ) WITHOUT ROWID
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS price_band_accuracy (
                trained_at    TEXT NOT NULL,
                exchange      TEXT NOT NULL,
                market_days   TEXT NOT NULL,
                first_date    TEXT NOT NULL,
                last_date     TEXT NOT NULL,
                dates         INTEGER NOT NULL,
                rows          INTEGER NOT NULL,
                inside        REAL NOT NULL,
                below_q10     REAL NOT NULL,
                above_q90     REAL NOT NULL,
                pinball_loss  REAL NOT NULL,
                plain_inside        REAL,
                plain_below         REAL,
                plain_above         REAL,
                plain_pinball_loss  REAL,
                q50_error           REAL,
                no_change_error     REAL,
                usual_return_error  REAL,
                q50_vs_no_change_se     REAL,
                q50_vs_usual_return_se  REAL,
                PRIMARY KEY (trained_at, exchange, market_days)
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS stable_shortlist_snapshots (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                signal_type      TEXT NOT NULL,
                scope            TEXT NOT NULL,
                cycle_key        TEXT NOT NULL,
                decision_ts      TEXT NOT NULL,
                config_json      TEXT NOT NULL,
                signal_version   TEXT,
                signal_as_of     TEXT,
                candidate_count  INTEGER NOT NULL,
                member_count     INTEGER NOT NULL,
                UNIQUE(signal_type, scope, cycle_key)
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS stable_shortlist_members (
                snapshot_id        INTEGER NOT NULL,
                ticker             TEXT NOT NULL,
                sector             TEXT,
                signal_date        TEXT,
                signal_value       REAL,
                reference_close    REAL,
                price_q10          REAL,
                price_q90          REAL,
                rank               INTEGER,
                prev_rank          INTEGER,
                eligible           INTEGER NOT NULL,
                ineligible_reason  TEXT,
                selected           INTEGER NOT NULL,
                reason             TEXT NOT NULL,
                cycles_held        INTEGER NOT NULL DEFAULT 0,
                target_date        TEXT,
                actual_price       REAL,
                actual_date        TEXT,
                forward_return_pct REAL,
                direction_correct  INTEGER,
                within_band_correct INTEGER,
                PRIMARY KEY (snapshot_id, ticker)
            )
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_stable_shortlist_members_ticker ON stable_shortlist_members(ticker)')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS strategy_backtest_runs (
                id             TEXT PRIMARY KEY,
                state          TEXT NOT NULL,
                created_at     TEXT NOT NULL,
                finished_at    TEXT,
                config_json    TEXT NOT NULL,
                basket_json    TEXT NOT NULL,
                inputs_json    TEXT,
                summary_json   TEXT,
                decisions_json TEXT,
                error          TEXT
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS stamp_duty_answers (
                ticker      TEXT PRIMARY KEY,
                charged     INTEGER NOT NULL,
                answered_at TEXT NOT NULL
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS price_hmm_states (
                date      TEXT PRIMARY KEY,
                state     INTEGER NOT NULL,
                label     TEXT NOT NULL,
                probability REAL NOT NULL,
                mean_return REAL
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS market_stress_states (
                date  TEXT PRIMARY KEY,
                score REAL NOT NULL
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS vix_percentiles (
                date          TEXT PRIMARY KEY,
                close         REAL NOT NULL,
                percentile    REAL,
                percentile_1y REAL
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS fear_greed_history (
                date       TEXT PRIMARY KEY,
                value      REAL NOT NULL,
                fetched_at TEXT NOT NULL
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS bubble_radar_metrics (
                ticker          TEXT NOT NULL,
                scan_date       TEXT NOT NULL,
                bubble_score    REAL,
                flag            TEXT,
                sma_ext_pct     REAL,
                rsi_avg_20d     REAL,
                ps_ratio        REAL,
                peter_lynch_peg REAL,
                fcf_yield       REAL,
                riskfree_rate   REAL,
                iv_call_skew    REAL,
                spy_rsp_spread  REAL,
                PRIMARY KEY (ticker, scan_date)
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS bubble_radar_history (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                ticker          TEXT NOT NULL,
                flagged_date    TEXT NOT NULL,
                flag_level      TEXT NOT NULL,
                price_at_flag   REAL,
                price_4w        REAL,
                price_8w        REAL,
                price_12w       REAL,
                outcome_4w      TEXT,
                outcome_8w      TEXT,
                outcome_12w     TEXT,
                UNIQUE(ticker, flagged_date)
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS password_reset_tokens (
                token_hash  TEXT PRIMARY KEY,
                expires_at  TEXT NOT NULL,
                used        INTEGER NOT NULL DEFAULT 0
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS login_throttle (
                id              INTEGER PRIMARY KEY CHECK (id = 1),
                failed_count    INTEGER NOT NULL DEFAULT 0,
                locked_until    TEXT,
                last_failure_at TEXT
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS mcp_api_keys (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                name         TEXT NOT NULL UNIQUE COLLATE NOCASE,
                key_hash     TEXT NOT NULL UNIQUE,
                created_at   TEXT NOT NULL,
                last_used_at TEXT,
                write_allowed INTEGER NOT NULL DEFAULT 0,
                talk_allowed INTEGER NOT NULL DEFAULT 0,
                research_allowed INTEGER NOT NULL DEFAULT 0
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS mcp_audit_log (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                logged_at       TEXT NOT NULL,
                credential_kind TEXT NOT NULL,
                key_id          INTEGER,
                client_address  TEXT,
                mcp_method      TEXT,
                mcp_name        TEXT,
                status          INTEGER NOT NULL,
                duration_ms     INTEGER,
                response_bytes  INTEGER,
                protocol_version TEXT,
                form_elicitation INTEGER
            )
        ''')
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_mcp_audit_log_logged_at ON mcp_audit_log (logged_at)")

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS mcp_problem_log (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                first_seen      TEXT NOT NULL,
                last_seen       TEXT NOT NULL,
                count           INTEGER NOT NULL DEFAULT 1,
                credential_kind TEXT NOT NULL,
                credential_id   INTEGER NOT NULL,
                tool            TEXT NOT NULL,
                kind            TEXT NOT NULL,
                text            TEXT NOT NULL,
                ticker          TEXT,
                field           TEXT,
                status          TEXT NOT NULL DEFAULT 'open',
                resolution      TEXT,
                resolved_at     TEXT
            )
        ''')
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_mcp_problem_log_last_seen ON mcp_problem_log (last_seen)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_mcp_problem_log_merge ON mcp_problem_log (credential_kind, credential_id, tool, kind, last_seen)")

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS mcp_report_log (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                credential_kind TEXT NOT NULL,
                credential_id   INTEGER NOT NULL,
                reported_at     TEXT NOT NULL
            )
        ''')
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_mcp_report_log_credential ON mcp_report_log (credential_kind, credential_id, reported_at)")

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS fundamentals_refresh_runs (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                started_at    TEXT NOT NULL,
                finished_at   TEXT NOT NULL,
                due           INTEGER,
                refreshed     INTEGER,
                stopped_early INTEGER NOT NULL DEFAULT 0,
                rate_limits   INTEGER
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS nextcloud_talk_stats (
                stat_date        TEXT PRIMARY KEY,
                sent             INTEGER NOT NULL DEFAULT 0,
                failed           INTEGER NOT NULL DEFAULT 0,
                last_success_utc TEXT,
                last_failure_utc TEXT,
                last_error       TEXT
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS mcp_oauth_client (
                id                 INTEGER PRIMARY KEY CHECK (id = 1),
                client_id          TEXT NOT NULL,
                secret_hash        TEXT NOT NULL,
                created_at         TEXT NOT NULL,
                pairing_open_until TEXT
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS mcp_oauth_requests (
                id                TEXT PRIMARY KEY,
                display_code      TEXT NOT NULL,
                status            TEXT NOT NULL DEFAULT 'pending',
                client_state      TEXT NOT NULL,
                code_challenge    TEXT NOT NULL,
                redirect_uri      TEXT NOT NULL,
                resource          TEXT NOT NULL,
                scope             TEXT NOT NULL,
                created_at        TEXT NOT NULL,
                expires_at        TEXT NOT NULL,
                requester_address TEXT,
                user_agent        TEXT,
                binding_hash      TEXT NOT NULL,
                decided_at        TEXT,
                code_hash         TEXT,
                code_expires_at   TEXT,
                code_used_at      TEXT,
                grant_id          INTEGER,
                name              TEXT
            )
        ''')
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_mcp_oauth_requests_binding ON mcp_oauth_requests (binding_hash)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_mcp_oauth_requests_code ON mcp_oauth_requests (code_hash)")

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS mcp_oauth_grants (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                client_id    TEXT NOT NULL,
                scope        TEXT NOT NULL,
                resource     TEXT NOT NULL,
                created_at   TEXT NOT NULL,
                expires_at   TEXT NOT NULL,
                last_used_at TEXT,
                last_address TEXT,
                revoked_at   TEXT,
                write_allowed INTEGER NOT NULL DEFAULT 0,
                talk_allowed INTEGER NOT NULL DEFAULT 0,
                research_allowed INTEGER NOT NULL DEFAULT 0,
                name         TEXT
            )
        ''')

        cursor.execute(_MCP_WRITE_LOG_DDL.format(table="mcp_write_log"))
        for index_sql in _MCP_WRITE_LOG_INDEXES:
            cursor.execute(index_sql)

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS portfolio_heat_index_history (
                scope             TEXT NOT NULL,
                snapshot_date     TEXT NOT NULL,
                phi_score         REAL,
                tier              TEXT,
                var_pct_of_equity REAL,
                var_tier          TEXT,
                max_correlation   REAL,
                correlation_tier  TEXT,
                drawdown_pct      REAL,
                drawdown_tier     TEXT,
                recorded_at       TEXT NOT NULL,
                weighted_correlation REAL,
                raw_tier          TEXT,
                method_version    INTEGER,
                PRIMARY KEY (scope, snapshot_date)
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS buy_recommendation_history (
                ticker                TEXT NOT NULL,
                snapshot_date         TEXT NOT NULL,
                recommended           INTEGER NOT NULL,
                confluence_direction  TEXT,
                rr_ratio              REAL,
                regime_weighted_score REAL,
                recorded_at           TEXT NOT NULL,
                PRIMARY KEY (ticker, snapshot_date)
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS watchlist_target_changes (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                changed_at TEXT NOT NULL,
                kind       TEXT NOT NULL,
                account_id INTEGER,
                ticker     TEXT NOT NULL,
                old_low    REAL,
                old_high   REAL,
                new_low    REAL,
                new_high   REAL,
                source     TEXT NOT NULL,
                reason     TEXT
            )
        ''')
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_watchlist_target_changes_changed_at ON watchlist_target_changes (changed_at)")

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS mcp_oauth_tokens (
                token_hash TEXT PRIMARY KEY,
                kind       TEXT NOT NULL CHECK (kind IN ('access', 'refresh')),
                grant_id   INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                rotated_at TEXT
            )
        ''')
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_mcp_oauth_tokens_grant ON mcp_oauth_tokens (grant_id)")

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS data_source_state (
                source               TEXT PRIMARY KEY,
                cooldown_until       TEXT,
                reason               TEXT,
                consecutive_refusals INTEGER NOT NULL DEFAULT 0,
                auth_failed_at       TEXT,
                last_success_at      TEXT,
                consecutive_failures INTEGER NOT NULL DEFAULT 0,
                last_failure_at      TEXT,
                last_failure         TEXT
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS data_source_outages (
                source      TEXT NOT NULL,
                started_at  TEXT NOT NULL,
                declared_at TEXT NOT NULL,
                good_checks INTEGER NOT NULL DEFAULT 0,
                ended_at    TEXT,
                repaired_at TEXT,
                signals_rebuilt_at TEXT,
                PRIMARY KEY (source, started_at)
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS data_source_call_stats (
                date              TEXT NOT NULL,
                source            TEXT NOT NULL,
                interface         TEXT NOT NULL,
                calls             INTEGER NOT NULL DEFAULT 0,
                ok                INTEGER NOT NULL DEFAULT 0,
                rate_limited      INTEGER NOT NULL DEFAULT 0,
                failed            INTEGER NOT NULL DEFAULT 0,
                lib_logged_errors INTEGER NOT NULL DEFAULT 0,
                rows              INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (date, source, interface)
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS data_source_call_log (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                call_time         TEXT NOT NULL,
                date              TEXT NOT NULL,
                source            TEXT NOT NULL,
                interface         TEXT NOT NULL,
                status            TEXT NOT NULL,
                job_id            TEXT,
                action_context    TEXT,
                dataset           TEXT,
                lib_logged_errors INTEGER NOT NULL DEFAULT 0,
                rows              INTEGER NOT NULL DEFAULT 0
            )
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_data_source_call_log_date ON data_source_call_log(date)')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS data_provenance (
                dataset    TEXT NOT NULL,
                key        TEXT NOT NULL,
                field      TEXT NOT NULL,
                source     TEXT NOT NULL,
                fetched_at TEXT NOT NULL,
                as_of      TEXT,
                PRIMARY KEY (dataset, key, field)
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS data_source_symbols (
                ticker        TEXT NOT NULL,
                source        TEXT NOT NULL,
                source_symbol TEXT,
                currency      TEXT,
                status        TEXT NOT NULL,
                checked_at    TEXT NOT NULL,
                verified_at   TEXT,
                redirected_at TEXT,
                PRIMARY KEY (ticker, source)
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS fundamentals_snapshots (
                ticker       TEXT NOT NULL,
                source       TEXT NOT NULL,
                as_of_date   TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                payload_hash TEXT NOT NULL,
                fetched_at   TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                events_seen_at TEXT,
                PRIMARY KEY (ticker, source, as_of_date)
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS fundamentals_sweep (
                ticker       TEXT NOT NULL,
                swept_on     TEXT NOT NULL,
                fetched_at   TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                yahoo_json   TEXT,
                yahoo_at     TEXT,
                statement_json TEXT,
                PRIMARY KEY (ticker, swept_on)
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS figure_gaps (
                measured_on TEXT NOT NULL,
                figure      TEXT NOT NULL,
                source      TEXT NOT NULL,
                version     TEXT NOT NULL,
                companies   TEXT NOT NULL,
                n           INTEGER NOT NULL,
                typical     REAL,
                p90         REAL,
                over        INTEGER NOT NULL,
                PRIMARY KEY (measured_on, figure, source, version, companies)
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS data_source_check_runs (
                run_id       INTEGER PRIMARY KEY AUTOINCREMENT,
                started_at   TEXT NOT NULL,
                checked_on   TEXT NOT NULL,
                finished_at  TEXT,
                tickers      INTEGER,
                compared     INTEGER,
                agreed       INTEGER,
                disagreed    INTEGER,
                not_compared INTEGER,
                opened       INTEGER,
                stopped      TEXT
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS data_source_checks (
                run_id      INTEGER NOT NULL,
                checked_on  TEXT NOT NULL,
                ticker      TEXT NOT NULL,
                source      TEXT NOT NULL,
                field       TEXT NOT NULL,
                as_of       TEXT NOT NULL,
                value       NUMERIC,
                yahoo_value NUMERIC,
                diff        REAL,
                tolerance   REAL,
                verdict     TEXT NOT NULL,
                notifies    INTEGER NOT NULL,
                PRIMARY KEY (run_id, ticker, source, field, as_of)
            )
        ''')
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_data_source_checks_key ON data_source_checks (source, ticker, field, run_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_data_source_checks_checked_on ON data_source_checks (checked_on)")
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS analyst_actions (
                ticker        TEXT NOT NULL,
                source        TEXT NOT NULL,
                action_date   TEXT NOT NULL,
                firm          TEXT NOT NULL,
                action        TEXT NOT NULL,
                rating_from   TEXT,
                rating_to     TEXT,
                pt_from       REAL,
                pt_to         REAL,
                first_seen_at TEXT NOT NULL,
                PRIMARY KEY (ticker, action_date, firm, action, source)
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS analyst_ratings (
                ticker      TEXT PRIMARY KEY,
                strong_buy  INTEGER,
                buy         INTEGER,
                hold        INTEGER,
                sell        INTEGER,
                strong_sell INTEGER,
                fetched_at  TEXT NOT NULL
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS eps_quarters (
                ticker        TEXT NOT NULL,
                period_end    TEXT NOT NULL,
                fiscal_period TEXT,
                eps_est       REAL,
                eps_act       REAL,
                currency      TEXT,
                rev_est       REAL,
                rev_currency  TEXT,
                PRIMARY KEY (ticker, period_end)
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS insider_transactions (
                ticker        TEXT NOT NULL,
                source        TEXT NOT NULL,
                trade_date    TEXT NOT NULL,
                insider       TEXT NOT NULL,
                txn_type      TEXT NOT NULL,
                shares        REAL NOT NULL,
                relationship  TEXT,
                price         REAL,
                value         REAL,
                shares_after  REAL,
                filed_at      TEXT,
                filing_url    TEXT,
                first_seen_at TEXT NOT NULL,
                PRIMARY KEY (ticker, trade_date, insider, txn_type, shares, source)
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS daily_bar_fills (
                ticker          TEXT NOT NULL,
                bar_date        TEXT NOT NULL,
                source          TEXT NOT NULL,
                close           REAL NOT NULL,
                close_ratio     REAL NOT NULL,
                volume_ratio    REAL NOT NULL,
                dividend_factor REAL,
                filled_at       TEXT NOT NULL,
                replaced_at     TEXT,
                yahoo_close     REAL,
                rebuilt_at      TEXT,
                PRIMARY KEY (ticker, bar_date)
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS daily_history_cuts (
                ticker      TEXT PRIMARY KEY,
                cut_before  TEXT NOT NULL,
                reason      TEXT NOT NULL,
                recorded_at TEXT NOT NULL
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS dividend_corrections (
                ticker          TEXT NOT NULL,
                ex_date         TEXT NOT NULL,
                amount          REAL NOT NULL,
                repaired_amount REAL NOT NULL,
                repaired_share  REAL,
                recorded_at     TEXT NOT NULL,
                rebuilt_at      TEXT,
                PRIMARY KEY (ticker, ex_date)
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS earnings_events (
                ticker          TEXT NOT NULL,
                source          TEXT NOT NULL,
                report_date     TEXT NOT NULL,
                timing          TEXT,
                fiscal_period   TEXT,
                fiscal_end_date TEXT,
                eps_est         REAL,
                eps_act         REAL,
                eps_surprise    REAL,
                rev_est         REAL,
                rev_act         REAL,
                currency        TEXT,
                fetched_at      TEXT NOT NULL,
                PRIMARY KEY (ticker, report_date, source)
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS dividend_events (
                ticker       TEXT NOT NULL,
                source       TEXT NOT NULL,
                ex_date      TEXT NOT NULL,
                amount       REAL,
                currency     TEXT,
                frequency    TEXT,
                record_date  TEXT,
                pay_date     TEXT,
                fetched_at   TEXT NOT NULL,
                PRIMARY KEY (ticker, source, ex_date)
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS bond_yields (
                series      TEXT NOT NULL,
                source      TEXT NOT NULL,
                date        TEXT NOT NULL,
                close       REAL NOT NULL,
                fetched_at  TEXT NOT NULL,
                PRIMARY KEY (series, source, date)
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS sector_performance (
                group_type      TEXT NOT NULL,
                name            TEXT NOT NULL,
                session_date    TEXT NOT NULL,
                source          TEXT NOT NULL,
                sector          TEXT,
                market_cap      REAL,
                stocks          INTEGER,
                change_pct      REAL,
                perf_week       REAL,
                perf_month      REAL,
                perf_quarter    REAL,
                perf_half       REAL,
                perf_year       REAL,
                perf_ytd        REAL,
                pe              REAL,
                forward_pe      REAL,
                peg             REAL,
                ps              REAL,
                pb              REAL,
                pc              REAL,
                pfcf            REAL,
                dividend_yield  REAL,
                eps_past_5y     REAL,
                eps_next_5y     REAL,
                sales_past_5y   REAL,
                short_float     REAL,
                analyst_rating  REAL,
                avg_volume      REAL,
                rel_volume      REAL,
                volume          REAL,
                is_final        INTEGER NOT NULL,
                fetched_at      TEXT NOT NULL,
                PRIMARY KEY (group_type, name, session_date, source)
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS seasonal_window_stats (
                window_id           TEXT NOT NULL,
                index_ticker        TEXT NOT NULL,
                instances           INTEGER NOT NULL,
                years               INTEGER NOT NULL,
                first_year          INTEGER,
                last_year           INTEGER,
                hit_rate            REAL,
                raw_positive_rate   REAL,
                median_return       REAL,
                winsorized_mean     REAL,
                p25_return          REAL,
                p75_return          REAL,
                long_hit_rate       REAL,
                recent_hit_rate     REAL,
                p_value             REAL,
                q_value             REAL,
                badge               TEXT,
                computed_at         TEXT NOT NULL,
                PRIMARY KEY (window_id, index_ticker)
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS seasonal_window_years (
                window_id           TEXT NOT NULL,
                index_ticker        TEXT NOT NULL,
                start_date          TEXT NOT NULL,
                end_date            TEXT NOT NULL,
                year                INTEGER NOT NULL,
                raw_return          REAL NOT NULL,
                abnormal_return     REAL,
                hit                 INTEGER,
                PRIMARY KEY (window_id, index_ticker, start_date)
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS seasonal_window_paths (
                window_id           TEXT NOT NULL,
                index_ticker        TEXT NOT NULL,
                session_offset      INTEGER NOT NULL,
                p25                 REAL,
                median              REAL,
                p75                 REAL,
                failed_median       REAL,
                PRIMARY KEY (window_id, index_ticker, session_offset)
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS source_profiles (
                ticker            TEXT PRIMARY KEY,
                source            TEXT,
                sector            TEXT,
                industry          TEXT,
                country           TEXT,
                business_summary  TEXT,
                fetched_at        TEXT NOT NULL
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS accounts (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                name            TEXT NOT NULL,
                currency        TEXT NOT NULL,
                initial_cash    REAL NOT NULL DEFAULT 0,
                note            TEXT,
                opened_date     TEXT,
                account_type    TEXT NOT NULL DEFAULT 'Trading',
                scraper_url      TEXT,
                scraper_selector TEXT,
                scraper_headers  TEXT NOT NULL DEFAULT '{}',
                scrape_time      TEXT NOT NULL DEFAULT '02:00',
                scrape_interval_hours INTEGER,
                scraper_enabled  INTEGER NOT NULL DEFAULT 0,
                pension_start_date TEXT,
                opening_balance_units REAL,
                opening_balance_txn_id INTEGER,
                pension_ticker_label TEXT,
                autotopup_enabled INTEGER NOT NULL DEFAULT 0,
                autotopup_amount REAL,
                autotopup_frequency TEXT,
                autotopup_day_of_month INTEGER,
                autotopup_day_of_week INTEGER,
                autotopup_notes TEXT,
                benchmark_cpi_target_pct REAL NOT NULL DEFAULT 4.0,
                deleted_at      TEXT DEFAULT NULL,
                created_at      TEXT DEFAULT (datetime('now'))
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS account_transactions (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id      INTEGER NOT NULL,
                txn_type        TEXT NOT NULL,
                ticker          TEXT,
                isin            TEXT,
                company_name    TEXT,
                currency        TEXT,
                txn_date        TEXT NOT NULL,
                quantity        REAL,
                unit_price      REAL,
                fee             REAL NOT NULL DEFAULT 0,
                exchange_rate   REAL,
                fee_currency    TEXT,
                fee_exchange_rate REAL,
                notes           TEXT,
                update_cash     INTEGER NOT NULL DEFAULT 1,
                price_in_pence  INTEGER NOT NULL DEFAULT 0,
                ghostfolio_ref  TEXT,
                linked_txn_id   INTEGER,
                is_adjustment   INTEGER NOT NULL DEFAULT 0,
                created_at      TEXT DEFAULT (datetime('now'))
            )
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_account_transactions_account_date ON account_transactions(account_id, txn_date)')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS account_import_links (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id  INTEGER NOT NULL,
                source_ref  TEXT NOT NULL,
                txn_id      INTEGER NOT NULL,
                status      TEXT NOT NULL,
                linked_at   TEXT NOT NULL DEFAULT (datetime('now')),
                UNIQUE(account_id, source_ref)
            )
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_account_import_links_txn ON account_import_links(txn_id)')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS account_value_history (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id        INTEGER NOT NULL,
                snapshot_date     TEXT NOT NULL,
                total_value       REAL,
                cash_value        REAL,
                equity_value      REAL,
                net_contributions REAL,
                UNIQUE(account_id, snapshot_date)
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS account_price_history (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id  INTEGER NOT NULL,
                price_date  TEXT NOT NULL,
                price       REAL NOT NULL,
                source      TEXT NOT NULL,
                created_at  TEXT DEFAULT (datetime('now')),
                UNIQUE(account_id, price_date)
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS account_benchmark_tickers (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id    INTEGER NOT NULL,
                ticker        TEXT NOT NULL,
                display_name  TEXT NOT NULL,
                sort_order    INTEGER NOT NULL DEFAULT 0,
                created_at    TEXT DEFAULT (datetime('now')),
                UNIQUE(account_id, ticker)
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS account_value_history_currency (
                account_id            INTEGER NOT NULL,
                snapshot_date         TEXT NOT NULL,
                currency              TEXT NOT NULL,
                equity_value_native   REAL NOT NULL,
                equity_value_base     REAL NOT NULL,
                fx_rate               REAL NOT NULL,
                PRIMARY KEY (account_id, snapshot_date, currency)
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS account_history_state (
                account_id       INTEGER PRIMARY KEY,
                rebuild_due      INTEGER NOT NULL DEFAULT 0,
                tickers_at_cost  TEXT,
                problem          TEXT,
                failed_nights    INTEGER NOT NULL DEFAULT 0,
                ledger_days      TEXT
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS account_performance_cache (
                account_id      INTEGER PRIMARY KEY,
                total_value     REAL,
                equity_value    REAL,
                cash_balance    REAL,
                unrealized_pnl  REAL,
                return_1d       REAL,
                return_1w       REAL,
                return_1m       REAL,
                return_3m       REAL,
                return_6m       REAL,
                return_1y       REAL,
                mwrr            REAL,
                realized_pnl    REAL,
                dividend_income REAL,
                interest_income REAL,
                last_updated    REAL,
                priced_at_cost_count INTEGER
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS account_autotopup_pending (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id      INTEGER NOT NULL,
                scheduled_date  TEXT NOT NULL,
                expected_amount REAL NOT NULL,
                status          TEXT NOT NULL DEFAULT 'pending',
                confirmed_amount REAL,
                confirmed_date  TEXT,
                txn_id          INTEGER,
                created_at      TEXT DEFAULT (datetime('now'))
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS account_reminders (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id      INTEGER NOT NULL,
                reminder_type   TEXT NOT NULL,
                cadence         TEXT NOT NULL DEFAULT 'monthly',
                day_of_month    INTEGER NOT NULL,
                enabled         INTEGER NOT NULL DEFAULT 0,
                created_at      TEXT DEFAULT (datetime('now'))
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS account_reminder_pending (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                reminder_id     INTEGER NOT NULL,
                account_id      INTEGER NOT NULL,
                reminder_type   TEXT NOT NULL,
                due_date        TEXT NOT NULL,
                status          TEXT NOT NULL DEFAULT 'pending',
                txn_id          INTEGER,
                resolved_at     TEXT,
                created_at      TEXT DEFAULT (datetime('now')),
                UNIQUE (reminder_id, due_date)
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS backup_history (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                started_at      TEXT NOT NULL,
                finished_at     TEXT,
                trigger_type    TEXT NOT NULL,
                location_type   TEXT NOT NULL,
                destination     TEXT,
                components      TEXT,
                filename        TEXT,
                size_bytes      INTEGER,
                status          TEXT NOT NULL,
                error_message   TEXT,
                sha256          TEXT
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS watchlist_items (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id    INTEGER NOT NULL,
                ticker        TEXT NOT NULL,
                company_name  TEXT,
                currency      TEXT,
                quote_type    TEXT,
                exchange      TEXT,
                added_at      TEXT DEFAULT (datetime('now')),
                UNIQUE(account_id, ticker)
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS holding_price_limits (
                account_id  INTEGER NOT NULL,
                ticker      TEXT NOT NULL,
                low_limit   REAL,
                high_limit  REAL,
                updated_at  TEXT,
                low_reset_on_reach  INTEGER NOT NULL DEFAULT 1,
                high_reset_on_reach INTEGER NOT NULL DEFAULT 1,
                PRIMARY KEY (account_id, ticker)
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS ticker_notes (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                ticker      TEXT NOT NULL,
                note_text   TEXT NOT NULL,
                created_at  TEXT NOT NULL,
                updated_at  TEXT
            )
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_ticker_notes_ticker ON ticker_notes(ticker)')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS treasury_bills (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id      INTEGER NOT NULL,
                buy_txn_id      INTEGER NOT NULL,
                ticker          TEXT NOT NULL UNIQUE,
                face_value      REAL NOT NULL,
                purchase_price  REAL NOT NULL,
                indicative_ytm  REAL,
                ytm_confirmed   INTEGER NOT NULL DEFAULT 0,
                purchase_date   TEXT NOT NULL,
                maturity_date   TEXT NOT NULL,
                auto_reinvest   INTEGER NOT NULL DEFAULT 0,
                status          TEXT NOT NULL DEFAULT 'Open',
                maturity_txn_id INTEGER,
                rolled_into_bill_id INTEGER,
                notes           TEXT,
                created_at      TEXT DEFAULT (datetime('now'))
            )
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_treasury_bills_account ON treasury_bills(account_id)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_treasury_bills_status_maturity ON treasury_bills(status, maturity_date)')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS learn_cards (
                term_key     TEXT PRIMARY KEY,
                section_id   TEXT NOT NULL,
                level_order  INTEGER NOT NULL,
                term_title   TEXT NOT NULL,
                question     TEXT NOT NULL,
                answer       TEXT NOT NULL,
                distractors  TEXT NOT NULL,
                explanation  TEXT NOT NULL DEFAULT '',
                candle_html  TEXT,
                updated_at   TEXT DEFAULT (datetime('now'))
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS learn_term_state (
                term_key         TEXT PRIMARY KEY,
                box              INTEGER NOT NULL DEFAULT 0,
                due_at           TEXT,
                correct_streak   INTEGER NOT NULL DEFAULT 0,
                lapses           INTEGER NOT NULL DEFAULT 0,
                total_reviews    INTEGER NOT NULL DEFAULT 0,
                last_result      TEXT,
                last_reviewed_at TEXT
            )
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_learn_state_due ON learn_term_state(due_at)')

        conn.commit()

        migrate_db(conn, cursor)
        _seed_exchange_hours_json()
        _seed_market_ticker_registry(cursor)
        _seed_learn_cards(cursor)
        conn.commit()
        _ensure_watchlist_account()
        _import_legacy_watchlist_json()

        logger.info("Database connection verified and schema is fully up-to-date.")

    except StartupMigrationError:
        logger.exception("Database migration failed; the app does not start on uncorrected data")
        raise
    except Exception as e:
        logger.error("Failed to initialize database schema: %s", e)
        if not _momentum_history_corrected(conn):
            raise StartupMigrationError("The schema update failed before the 12-month momentum history was corrected") from e
    finally:
        if conn:
            conn.close()


def _tag_predicted_movers_history_scope() -> None:
    """One-time tagging of pre-existing history rows by current membership; rows of tickers no longer in either list stay untagged."""
    from db.helpers import get_portfolio_tickers, get_watchlist_only_tickers
    conn = None
    try:
        conn = get_connection()
        for scope, tickers in (("portfolio", get_portfolio_tickers()), ("watchlist", get_watchlist_only_tickers())):
            for start in range(0, len(tickers), 500):
                batch = tickers[start:start + 500]
                conn.execute(
                    f"UPDATE predicted_movers_history SET scope=? WHERE scope IS NULL AND ticker IN ({','.join('?' * len(batch))})",
                    [scope, *batch],
                )
        conn.commit()
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to tag predicted_movers_history scope: %s", e)
    finally:
        if conn:
            conn.close()


def _migrate_yahoo_call_stats(conn, cursor) -> None:
    """Moves the retired Yahoo call tables into the Data Sources tables (source 'yahoo') and drops them, all or nothing."""
    existing = {row[0] for row in cursor.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN ('yahoo_api_stats', 'yahoo_api_call_log')"
    ).fetchall()}
    if not existing:
        return
    try:
        conn.commit()
        cursor.execute("BEGIN IMMEDIATE")
        if "yahoo_api_stats" in existing:
            old_columns = {row[1] for row in cursor.execute("PRAGMA table_info(yahoo_api_stats)").fetchall()}
            lib_errors = "yfinance_logged_errors" if "yfinance_logged_errors" in old_columns else "0"
            for date, total, ipv4, ipv6, rate_limited, failed, lib in cursor.execute(
                f"SELECT date, total_calls, ipv4_calls, ipv6_calls, rate_limit_429, other_errors, {lib_errors} FROM yahoo_api_stats"
            ).fetchall():
                ipv4 += max(total - ipv4 - ipv6, 0)
                carrier = "ipv6" if ipv6 > ipv4 else "ipv4"
                for interface, calls in (("ipv4", ipv4), ("ipv6", ipv6)):
                    if calls <= 0 and not (interface == carrier and (rate_limited or failed or lib)):
                        continue
                    limited, bad, logged = (rate_limited, failed, lib) if interface == carrier else (0, 0, 0)
                    cursor.execute(
                        "INSERT INTO data_source_call_stats "
                        "(date, source, interface, calls, ok, rate_limited, failed, lib_logged_errors) "
                        "VALUES (?, 'yahoo', ?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT(date, source, interface) DO UPDATE SET "
                        "calls = calls + excluded.calls, ok = ok + excluded.ok, "
                        "rate_limited = rate_limited + excluded.rate_limited, failed = failed + excluded.failed, "
                        "lib_logged_errors = lib_logged_errors + excluded.lib_logged_errors",
                        (date, interface, calls, calls - limited - bad, limited, bad, logged),
                    )
            cursor.execute("DROP TABLE yahoo_api_stats")
        if "yahoo_api_call_log" in existing:
            old_columns = {row[1] for row in cursor.execute("PRAGMA table_info(yahoo_api_call_log)").fetchall()}
            lib_errors = "yf_logged_errors" if "yf_logged_errors" in old_columns else "0"
            cursor.execute(
                "INSERT INTO data_source_call_log "
                "(call_time, date, source, interface, status, job_id, action_context, dataset, lib_logged_errors) "
                "SELECT call_time, date, 'yahoo', interface, "
                "CASE status WHEN 'success' THEN 'ok' WHEN '429' THEN 'rate_limited' ELSE 'failed' END, "
                f"job_id, action_context, NULL, {lib_errors} FROM yahoo_api_call_log ORDER BY id"
            )
            cursor.execute("DROP TABLE yahoo_api_call_log")
        conn.commit()
        logger.info("[MIGRATION] Moved the Yahoo API call tables into the Data Sources tables.")
    except Exception as e:
        conn.rollback()
        logger.error("[MIGRATION ERROR] Yahoo API call tables: %s", e)


class StartupMigrationError(RuntimeError):
    """A failed migration that must stop the start: running on would store data the next attempt corrupts."""


def _momentum_history_corrected(conn) -> bool:
    try:
        return conn.execute("SELECT 1 FROM data_migrations WHERE name = 'momentum_12_1_and_band_horizon'").fetchone() is not None
    except Exception:
        return False


def _correct_momentum_history(conn, cursor) -> None:
    """Dividing a second time corrupts the values, and rows the app writes hold the 12-1 formula already, so the marker shares the UPDATE's transaction and a failure stops the start."""
    try:
        cursor.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'quant_signals'")
        if cursor.fetchone() is None:
            return
        cursor.execute("SELECT 1 FROM data_migrations WHERE name = 'momentum_12_1_and_band_horizon'")
        if cursor.fetchone() is not None:
            return
        conn.commit()
        cursor.execute(
            "UPDATE quant_signals SET "
            "mom_12m_skip1m = CASE WHEN 1.0 + mom_1m > 0 AND mom_12m_skip1m / (1.0 + mom_1m) > -1.0 THEN mom_12m_skip1m / (1.0 + mom_1m) END, "
            "price_q10 = NULL, price_q90 = NULL, quantile_scored_at = NULL "
            "WHERE mom_12m_skip1m IS NOT NULL OR price_q10 IS NOT NULL OR price_q90 IS NOT NULL OR quantile_scored_at IS NOT NULL"
        )
        corrected = cursor.rowcount
        cursor.execute("INSERT INTO data_migrations (name) VALUES ('momentum_12_1_and_band_horizon')")
        conn.commit()
        logger.info("[MIGRATION] Corrected the 12-month momentum of %d quant_signals row(s) and cleared their 10-Day Price Range; Global Model Training (Walk-Forward) retrains and Daily ML Inference rewrites the ranges.", corrected)
    except Exception as e:
        conn.rollback()
        raise StartupMigrationError("The 12-month momentum history could not be corrected") from e


def _rescale_range_outcomes(cursor) -> tuple[int, bool]:
    """Measures again each resolved 10-Day Price Range whose outcome was read after a split or unit change and compared with a range on the old price scale; returns (rows corrected, every price history could be read). Safe to repeat."""
    import pandas as pd
    from helpers.price_history_helpers import normalized_close, outcome_on_logged_scale
    by_ticker: dict = {}
    for row in cursor.execute(
            "SELECT id, ticker, predicted_date, close_price, price_q10, price_q90, actual_price, actual_date FROM predicted_movers_history "
            "WHERE actual_price > 0 AND close_price > 0 AND actual_date IS NOT NULL").fetchall():
        by_ticker.setdefault(row["ticker"], []).append(row)
    corrected, complete = [], True
    for ticker, rows in by_ticker.items():
        path = contained_ticker_path(HISTORICAL_DIR, ticker, ".parquet")
        if path is None or not os.path.exists(path):
            continue
        try:
            close = normalized_close(pd.read_parquet(path, columns=["Close"])["Close"])
        except Exception as e:
            logger.error("[MIGRATION] Price range outcomes of %s not checked, its history cannot be read: %s", ticker, e)
            complete = False
            continue
        for row in rows:
            actual = outcome_on_logged_scale(close, row["close_price"], row["predicted_date"], row["actual_date"], row["actual_price"])
            if actual is not None and not 1 / RANGE_SCALE_CHANGE_RATIO < actual / row["actual_price"] < RANGE_SCALE_CHANGE_RATIO:
                corrected.append((actual, int(row["price_q10"] <= actual <= row["price_q90"]), row["id"]))
    cursor.executemany("UPDATE predicted_movers_history SET actual_price = ?, within_band_correct = ? WHERE id = ?", corrected)
    return len(corrected), complete


def _closes_before_dividends(bars) -> dict:
    """{day: close as it was traded}: each dividend the history folded into the closes before its ex-day is added back."""
    closes, dividends, factor = bars["Close"].to_numpy(float), bars["Dividends"].fillna(0).to_numpy(float) if "Dividends" in bars else [0.0] * len(bars), 1.0
    traded = {}
    for at in range(len(closes) - 1, -1, -1):
        close = closes[at] / factor
        if at + 1 < len(closes) and dividends[at + 1] > 0:
            close += dividends[at + 1]
            factor *= (close - dividends[at + 1]) / close
        traded[bars.index[at].date()] = close
    return traded


def _check_etf_forecasts(cursor) -> tuple[int, int, bool]:
    """Deletes the unresolved ETF forecasts for days the ETF's exchange was shut, and marks those made while it was closed that start from an older close than its last session's; returns (deleted, marked, every price history could be read). A starting price that is no earlier close of the stored history proves nothing and is left alone."""
    import pandas as pd
    by_ticker: dict = {}
    for row in cursor.execute(
            "SELECT p.id, p.run_at, p.target_date, p.last_etf_close, p.actual_open, c.etf_ticker FROM etf_predictor_predictions p "
            "JOIN etf_predictor_configs c ON c.id = p.config_id").fetchall():
        by_ticker.setdefault(row["etf_ticker"], []).append(row)
    deleted, marked, complete = [], [], True
    for ticker, rows in by_ticker.items():
        exchange = time_engine.ticker_exchange_from_suffix(ticker)
        kept = []
        for row in rows:
            if row["actual_open"] is None and not time_engine.exchange_had_session(exchange, date.fromisoformat(row["target_date"])):
                deleted.append((row["id"],))
            else:
                kept.append(row)
        path = contained_ticker_path(HISTORICAL_DIR, ticker, ".parquet")
        if path is None or not os.path.exists(path):
            continue
        try:
            bars = pd.read_parquet(path)
            bars = bars[bars["Close"].notna()].sort_index()
            closes = _closes_before_dividends(bars)
        except Exception as e:
            logger.error("[MIGRATION] ETF forecasts of %s not checked, its history cannot be read: %s", ticker, e)
            complete = False
            continue
        for row in kept:
            base = row["last_etf_close"]
            run_at = datetime.strptime(row["run_at"], "%Y-%m-%d %H:%M UTC").replace(tzinfo=timezone.utc)
            day = time_engine.utc_to_exchange_local(run_at, exchange).date()
            if time_engine.exchange_had_session(exchange, day):
                if time_engine.session_open_utc(exchange, day) <= run_at < time_engine.session_close_utc(exchange, day):
                    continue
                last = day if run_at >= time_engine.session_close_utc(exchange, day) else time_engine.session_before(exchange, day, 1)
            else:
                last = time_engine.session_before(exchange, day, 1)
            if not base or last not in closes or _same_price(base, closes[last]):
                continue
            earlier = [time_engine.session_before(exchange, last, back) for back in range(1, 6)]
            if any(d in closes and _same_price(base, closes[d]) for d in earlier):
                marked.append((row["id"],))
    cursor.executemany("DELETE FROM etf_predictor_predictions WHERE id = ?", deleted)
    cursor.executemany("UPDATE etf_predictor_predictions SET wrong_base = 1 WHERE id = ?", marked)
    return len(deleted), len(marked), complete


def _same_price(a: float, b: float) -> bool:
    return abs(a - b) <= max(0.011, b * 0.0003)


def _rank_anomaly_scores(cursor) -> int:
    """Replaces each stored anomaly score by the share of the ticker's earlier stored days with a lower one, NULL with too few of them; returns the rows written."""
    from helpers.percentile_helpers import expanding_percentiles
    by_ticker: dict = {}
    for row in cursor.execute("SELECT ticker, date, anomaly_score FROM quant_signals WHERE anomaly_score IS NOT NULL ORDER BY ticker, date").fetchall():
        by_ticker.setdefault(row["ticker"], []).append((row["date"], row["anomaly_score"]))
    updates = [
        (percentile, ticker, day)
        for ticker, series in by_ticker.items()
        for (day, _), percentile in zip(series, expanding_percentiles([score for _, score in series], ANOMALY_MIN_PAST_DAYS))
    ]
    cursor.executemany("UPDATE quant_signals SET anomaly_score = ? WHERE ticker = ? AND date = ?", updates)
    return len(updates)


def migrate_db(conn, cursor) -> None:
    _rename_freetrade_listings(cursor)
    # quant_scan_states PK normalization
    try:
        cursor.execute("PRAGMA table_info(quant_scan_states)")
        existing_state_columns = [info['name'] for info in cursor.fetchall()]
        if 'scan_type' not in existing_state_columns:
            logger.info("[MIGRATION] Normalizing quant_scan_states schema (Recreating for Composite PK)...")
            cursor.execute("DROP TABLE quant_scan_states")
            cursor.execute('''
                CREATE TABLE quant_scan_states (
                    scan_date TEXT,
                    scan_type TEXT,
                    last_processed_ticker TEXT,
                    status TEXT,
                    PRIMARY KEY (scan_date, scan_type)
                )
            ''')
            conn.commit()
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed on quant_scan_states recreation: %s", e)

    # market_pulse_cache TEXT→REAL column type migration
    try:
        cursor.execute("PRAGMA table_info(market_pulse_cache)")
        cache_columns = cursor.fetchall()
        for col in cache_columns:
            if col['name'] == 'price' and col['type'].upper() == 'TEXT':
                logger.info("[MIGRATION] Rebuilding market_pulse_cache to strictly enforce REAL numeric types...")
                # SQLite has no ALTER COLUMN — rename/recreate/copy/drop is the standard workaround
                cursor.execute("ALTER TABLE market_pulse_cache RENAME TO _legacy_market_pulse_cache")
                cursor.execute('''
                    CREATE TABLE market_pulse_cache (
                        ticker TEXT PRIMARY KEY,
                        name TEXT,
                        price REAL,
                        change_pts REAL,
                        change_pct REAL,
                        is_positive BOOLEAN,
                        last_updated REAL
                    )
                ''')
                cursor.execute('''
                    INSERT INTO market_pulse_cache (ticker, name, price, change_pts, change_pct, is_positive, last_updated)
                    SELECT ticker, name,
                           CAST(REPLACE(REPLACE(price, '$', ''), ',', '') AS REAL),
                           CAST(REPLACE(REPLACE(change_pts, '+', ''), ',', '') AS REAL),
                           CAST(REPLACE(REPLACE(change_pct, '%', ''), '+', '') AS REAL),
                           is_positive, last_updated
                    FROM _legacy_market_pulse_cache
                ''')
                cursor.execute("DROP TABLE _legacy_market_pulse_cache")
                conn.commit()
                break
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed on market_pulse_cache numeric enforcement: %s", e)

    cursor.execute("PRAGMA table_info(market_pulse_cache)")
    existing_pulse_columns = [info['name'] for info in cursor.fetchall()]
    if 'market_state' not in existing_pulse_columns:
        try:
            logger.info("[MIGRATION] Adding column: market_state to market_pulse_cache...")
            cursor.execute("ALTER TABLE market_pulse_cache ADD COLUMN market_state TEXT")
        except Exception as e:
            logger.error("[MIGRATION ERROR] Failed on market_pulse_cache: %s", e)

    cursor.execute("PRAGMA table_info(market_pulse_cache)")
    existing_pulse_columns = [info['name'] for info in cursor.fetchall()]
    for extended_col, col_type in (
        ('extended_price', 'REAL'), ('extended_change_pts', 'REAL'),
        ('extended_change_pct', 'REAL'), ('extended_session', 'TEXT'), ('extended_quote_time', 'REAL'),
        ('regular_quote_time', 'REAL'), ('fx_rate', 'REAL'), ('fx_updated_at', 'REAL'),
        ('market_state_updated_at', 'REAL'),
    ):
        if extended_col not in existing_pulse_columns:
            try:
                logger.info("[MIGRATION] Adding column: %s to market_pulse_cache...", extended_col)
                cursor.execute(f"ALTER TABLE market_pulse_cache ADD COLUMN {extended_col} {col_type}")
            except Exception as e:
                logger.error("[MIGRATION ERROR] Failed on market_pulse_cache.%s: %s", extended_col, e)

    cursor.execute("PRAGMA table_info(profile_empty_strikes)")
    existing_strike_columns = {info['name'] for info in cursor.fetchall()}
    for strike_col, strike_type in (("history_strikes", "INTEGER NOT NULL DEFAULT 0"), ("last_history_empty_at", "TIMESTAMP")):
        if strike_col not in existing_strike_columns:
            try:
                logger.info("[MIGRATION] Adding column: %s to profile_empty_strikes...", strike_col)
                cursor.execute(f"ALTER TABLE profile_empty_strikes ADD COLUMN {strike_col} {strike_type}")
            except Exception as e:
                logger.error("[MIGRATION ERROR] Failed on profile_empty_strikes.%s: %s", strike_col, e)

    for risk_table, risk_columns in (
        ("xray_risk_cache", {"base_currency": "TEXT"}), ("xray_correlation_matrix", {"daily_matrix_json": "TEXT", "base_currency": "TEXT"}),
        ("portfolio_heat_index", {"weighted_correlation": "REAL", "raw_tier": "TEXT", "fund_contents_unknown": "TEXT", "method_version": "INTEGER"}),
        ("portfolio_heat_index_history", {"weighted_correlation": "REAL", "raw_tier": "TEXT", "method_version": "INTEGER"}),
        ("pretrade_check_log", {"weighted_correlation": "REAL"}),
        ("sector_volatility", {"multi_day_beta": "REAL"}),
    ):
        cursor.execute(f"PRAGMA table_info({risk_table})")
        existing_risk_columns = {info['name'] for info in cursor.fetchall()}
        for risk_column, column_type in risk_columns.items():
            if risk_column not in existing_risk_columns:
                try:
                    logger.info("[MIGRATION] Adding column: %s to %s...", risk_column, risk_table)
                    cursor.execute(f"ALTER TABLE {risk_table} ADD COLUMN {risk_column} {column_type}")
                except Exception as e:
                    logger.error("[MIGRATION ERROR] Failed on %s.%s: %s", risk_table, risk_column, e)

    cursor.execute("PRAGMA table_info(data_source_symbols)")
    if "redirected_at" not in {info['name'] for info in cursor.fetchall()}:
        try:
            logger.info("[MIGRATION] Adding column: redirected_at to data_source_symbols...")
            cursor.execute("ALTER TABLE data_source_symbols ADD COLUMN redirected_at TEXT")
        except Exception as e:
            logger.error("[MIGRATION ERROR] Failed on data_source_symbols.redirected_at: %s", e)

    cursor.execute("PRAGMA table_info(fundamentals_snapshots)")
    if "events_seen_at" not in {info['name'] for info in cursor.fetchall()}:
        try:
            logger.info("[MIGRATION] Adding column: events_seen_at to fundamentals_snapshots...")
            cursor.execute("ALTER TABLE fundamentals_snapshots ADD COLUMN events_seen_at TEXT")
            cursor.execute("UPDATE fundamentals_snapshots SET events_seen_at = last_seen_at")
        except Exception as e:
            logger.error("[MIGRATION ERROR] Failed on fundamentals_snapshots.events_seen_at: %s", e)

    cursor.execute("PRAGMA table_info(data_source_outages)")
    if "signals_rebuilt_at" not in {info['name'] for info in cursor.fetchall()}:
        try:
            logger.info("[MIGRATION] Adding column: signals_rebuilt_at to data_source_outages...")
            cursor.execute("ALTER TABLE data_source_outages ADD COLUMN signals_rebuilt_at TEXT")
        except Exception as e:
            logger.error("[MIGRATION ERROR] Failed on data_source_outages.signals_rebuilt_at: %s", e)

    cursor.execute("PRAGMA table_info(data_source_call_log)")
    call_log_columns = {info['name'] for info in cursor.fetchall()}
    if call_log_columns and "rows" not in call_log_columns:
        try:
            logger.info("[MIGRATION] Adding column: rows to data_source_call_log...")
            cursor.execute("ALTER TABLE data_source_call_log ADD COLUMN rows INTEGER NOT NULL DEFAULT 0")
        except Exception as e:
            logger.error("[MIGRATION ERROR] Failed on data_source_call_log.rows: %s", e)

    cursor.execute("PRAGMA table_info(data_source_state)")
    state_columns = {info['name'] for info in cursor.fetchall()}
    for state_col, state_type in (("consecutive_failures", "INTEGER NOT NULL DEFAULT 0"), ("last_failure_at", "TEXT"), ("last_failure", "TEXT")):
        if state_columns and state_col not in state_columns:
            try:
                logger.info("[MIGRATION] Adding column: %s to data_source_state...", state_col)
                cursor.execute(f"ALTER TABLE data_source_state ADD COLUMN {state_col} {state_type}")
            except Exception as e:
                logger.error("[MIGRATION ERROR] Failed on data_source_state.%s: %s", state_col, e)

    try:
        cursor.execute("PRAGMA table_info(intraday_volume_coverage)")
        if 'dispersion' not in {info['name'] for info in cursor.fetchall()}:
            logger.info("[MIGRATION] Adding column dispersion to intraday_volume_coverage and clearing pooled-ratio rows for relearning")
            cursor.execute("ALTER TABLE intraday_volume_coverage ADD COLUMN dispersion REAL")
            cursor.execute("DELETE FROM intraday_volume_coverage")
            conn.commit()
    except Exception as e:
        conn.rollback()
        logger.error("[MIGRATION ERROR] Failed on intraday_volume_coverage.dispersion: %s", e)

    cursor.execute("PRAGMA table_info(mcp_audit_log)")
    audit_columns = [info['name'] for info in cursor.fetchall()]
    for audit_column, audit_type in (('protocol_version', 'TEXT'), ('form_elicitation', 'INTEGER')):
        if audit_column not in audit_columns:
            try:
                logger.info("[MIGRATION] Adding column: %s to mcp_audit_log...", audit_column)
                cursor.execute(f"ALTER TABLE mcp_audit_log ADD COLUMN {audit_column} {audit_type}")
            except Exception as e:
                logger.error("[MIGRATION ERROR] Failed on mcp_audit_log.%s: %s", audit_column, e)

    for table in ("mcp_api_keys", "mcp_oauth_grants"):
        cursor.execute(f"PRAGMA table_info({table})")
        existing_columns = [info['name'] for info in cursor.fetchall()]
        for flag_column in ('write_allowed', 'talk_allowed', 'research_allowed'):
            if flag_column not in existing_columns:
                try:
                    logger.info("[MIGRATION] Adding column: %s to %s...", flag_column, table)
                    cursor.execute(f"ALTER TABLE {table} ADD COLUMN {flag_column} INTEGER NOT NULL DEFAULT 0")
                except Exception as e:
                    logger.error("[MIGRATION ERROR] Failed on %s.%s: %s", table, flag_column, e)

    for table in ("mcp_oauth_requests", "mcp_oauth_grants"):
        cursor.execute(f"PRAGMA table_info({table})")
        if 'name' not in [info['name'] for info in cursor.fetchall()]:
            try:
                logger.info("[MIGRATION] Adding column: name to %s...", table)
                cursor.execute(f"ALTER TABLE {table} ADD COLUMN name TEXT")
            except Exception as e:
                logger.error("[MIGRATION ERROR] Failed on %s: %s", table, e)

    cursor.execute("PRAGMA table_info(gfetcher_publishers)")
    if 'recent' not in [info['name'] for info in cursor.fetchall()]:
        try:
            logger.info("[MIGRATION] Adding column: recent to gfetcher_publishers...")
            cursor.execute("ALTER TABLE gfetcher_publishers ADD COLUMN recent TEXT NOT NULL DEFAULT ''")
        except Exception as e:
            logger.error("[MIGRATION ERROR] Failed on gfetcher_publishers: %s", e)

    cursor.execute("PRAGMA table_info(backup_history)")
    if 'sha256' not in [info['name'] for info in cursor.fetchall()]:
        try:
            logger.info("[MIGRATION] Adding column: sha256 to backup_history...")
            cursor.execute("ALTER TABLE backup_history ADD COLUMN sha256 TEXT")
        except Exception as e:
            logger.error("[MIGRATION ERROR] Failed on backup_history: %s", e)

    cursor.execute("PRAGMA table_info(accounts)")
    existing_account_columns = [info['name'] for info in cursor.fetchall()]
    if 'opened_date' not in existing_account_columns:
        try:
            logger.info("[MIGRATION] Adding column: opened_date to accounts...")
            cursor.execute("ALTER TABLE accounts ADD COLUMN opened_date TEXT")
        except Exception as e:
            logger.error("[MIGRATION ERROR] Failed on accounts: %s", e)

    if 'account_type' not in existing_account_columns:
        try:
            logger.info("[MIGRATION] Adding column: account_type to accounts...")
            cursor.execute("ALTER TABLE accounts ADD COLUMN account_type TEXT NOT NULL DEFAULT 'Trading'")
        except Exception as e:
            logger.error("[MIGRATION ERROR] Failed on accounts: %s", e)

    for col, ddl in (
        ('scraper_url', "ALTER TABLE accounts ADD COLUMN scraper_url TEXT"),
        ('scraper_selector', "ALTER TABLE accounts ADD COLUMN scraper_selector TEXT"),
        ('scraper_headers', "ALTER TABLE accounts ADD COLUMN scraper_headers TEXT NOT NULL DEFAULT '{}'"),
        ('scrape_time', "ALTER TABLE accounts ADD COLUMN scrape_time TEXT NOT NULL DEFAULT '02:00'"),
        ('scrape_interval_hours', "ALTER TABLE accounts ADD COLUMN scrape_interval_hours INTEGER"),
        ('scraper_enabled', "ALTER TABLE accounts ADD COLUMN scraper_enabled INTEGER NOT NULL DEFAULT 0"),
        ('pension_start_date', "ALTER TABLE accounts ADD COLUMN pension_start_date TEXT"),
        ('opening_balance_units', "ALTER TABLE accounts ADD COLUMN opening_balance_units REAL"),
        ('opening_balance_txn_id', "ALTER TABLE accounts ADD COLUMN opening_balance_txn_id INTEGER"),
        ('pension_ticker_label', "ALTER TABLE accounts ADD COLUMN pension_ticker_label TEXT"),
        ('autotopup_enabled', "ALTER TABLE accounts ADD COLUMN autotopup_enabled INTEGER NOT NULL DEFAULT 0"),
        ('autotopup_amount', "ALTER TABLE accounts ADD COLUMN autotopup_amount REAL"),
        ('autotopup_frequency', "ALTER TABLE accounts ADD COLUMN autotopup_frequency TEXT"),
        ('autotopup_day_of_month', "ALTER TABLE accounts ADD COLUMN autotopup_day_of_month INTEGER"),
        ('autotopup_day_of_week', "ALTER TABLE accounts ADD COLUMN autotopup_day_of_week INTEGER"),
        ('autotopup_notes', "ALTER TABLE accounts ADD COLUMN autotopup_notes TEXT"),
        ('benchmark_cpi_target_pct', "ALTER TABLE accounts ADD COLUMN benchmark_cpi_target_pct REAL NOT NULL DEFAULT 4.0"),
    ):
        if col not in existing_account_columns:
            try:
                logger.info("[MIGRATION] Adding column: %s to accounts...", col)
                cursor.execute(ddl)
            except Exception as e:
                logger.error("[MIGRATION ERROR] Failed on accounts: %s", e)

    cursor.execute("PRAGMA table_info(account_transactions)")
    existing_account_txn_columns = [info['name'] for info in cursor.fetchall()]
    if 'linked_txn_id' not in existing_account_txn_columns:
        try:
            logger.info("[MIGRATION] Adding column: linked_txn_id to account_transactions...")
            cursor.execute("ALTER TABLE account_transactions ADD COLUMN linked_txn_id INTEGER")
        except Exception as e:
            logger.error("[MIGRATION ERROR] Failed on account_transactions: %s", e)
    if 'isin' not in existing_account_txn_columns:
        try:
            logger.info("[MIGRATION] Adding column: isin to account_transactions...")
            cursor.execute("ALTER TABLE account_transactions ADD COLUMN isin TEXT")
        except Exception as e:
            logger.error("[MIGRATION ERROR] Failed on account_transactions: %s", e)
    if 'is_adjustment' not in existing_account_txn_columns:
        try:
            logger.info("[MIGRATION] Adding column: is_adjustment to account_transactions...")
            cursor.execute("ALTER TABLE account_transactions ADD COLUMN is_adjustment INTEGER NOT NULL DEFAULT 0")
        except Exception as e:
            logger.error("[MIGRATION ERROR] Failed on account_transactions: %s", e)
    if 'fee_currency' not in existing_account_txn_columns:
        try:
            logger.info("[MIGRATION] Adding column: fee_currency to account_transactions...")
            cursor.execute("ALTER TABLE account_transactions ADD COLUMN fee_currency TEXT")
        except Exception as e:
            logger.error("[MIGRATION ERROR] Failed on account_transactions: %s", e)
    if 'fee_exchange_rate' not in existing_account_txn_columns:
        try:
            logger.info("[MIGRATION] Adding column: fee_exchange_rate to account_transactions...")
            cursor.execute("ALTER TABLE account_transactions ADD COLUMN fee_exchange_rate REAL")
        except Exception as e:
            logger.error("[MIGRATION ERROR] Failed on account_transactions: %s", e)

    try:
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_account_transactions_account_date ON account_transactions(account_id, txn_date)')
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed on account_transactions index: %s", e)

    cursor.execute("PRAGMA table_info(account_value_history)")
    existing_account_value_columns = [info['name'] for info in cursor.fetchall()]
    if 'net_contributions' not in existing_account_value_columns:
        try:
            logger.info("[MIGRATION] Adding column: net_contributions to account_value_history...")
            cursor.execute("ALTER TABLE account_value_history ADD COLUMN net_contributions REAL")
        except Exception as e:
            logger.error("[MIGRATION ERROR] Failed on account_value_history: %s", e)

    cursor.execute("PRAGMA table_info(account_performance_cache)")
    existing_performance_cache_columns = [info['name'] for info in cursor.fetchall()]
    for col, ddl in (
        ('realized_pnl', "ALTER TABLE account_performance_cache ADD COLUMN realized_pnl REAL"),
        ('dividend_income', "ALTER TABLE account_performance_cache ADD COLUMN dividend_income REAL"),
        ('interest_income', "ALTER TABLE account_performance_cache ADD COLUMN interest_income REAL"),
        ('priced_at_cost_count', "ALTER TABLE account_performance_cache ADD COLUMN priced_at_cost_count INTEGER"),
    ):
        if col not in existing_performance_cache_columns:
            try:
                logger.info("[MIGRATION] Adding column: %s to account_performance_cache...", col)
                cursor.execute(ddl)
            except Exception as e:
                logger.error("[MIGRATION ERROR] Failed on account_performance_cache: %s", e)

    cursor.execute("PRAGMA table_info(stock_signals)")
    existing_stock_columns = [info['name'] for info in cursor.fetchall()]

    required_stock_columns = {
        'company_name': 'TEXT', 'sector': 'TEXT', 'currency': 'TEXT',
        'country': 'TEXT', 'quote_type': 'TEXT',
        'ma_50_day': 'REAL', 'ma_200_day': 'REAL',
        'trend_50d': 'TEXT', 'trend_200d': 'TEXT',
        'fifty_two_week_low': 'REAL', 'fifty_two_week_high': 'REAL',
        'trailing_pe': 'REAL', 'forward_pe': 'REAL',
        'peter_lynch_peg': 'REAL', 'price_to_book': 'REAL',
        'price_to_sales': 'REAL', 'free_cash_flow': 'REAL', 'market_cap': 'REAL',
        'profit_margin': 'REAL', 'roe': 'REAL', 'revenue_growth': 'REAL',
        'debt_to_equity': 'REAL', 'current_ratio': 'REAL', 'operating_cash_flow': 'REAL',
        'ytd_return': 'REAL', 'total_assets': 'REAL', 'nav_price': 'REAL',
        'expense_ratio': 'REAL', 'top_holdings': 'TEXT', 'sector_weightings': 'TEXT',
        'holdings_updated_at': 'TEXT',
        'dividend_yield': 'REAL', 'ex_dividend_date': 'TEXT', 'target_price': 'REAL',
        'analyst_rating': 'TEXT', 'next_earnings_date': 'TEXT', 'next_earnings_is_estimate': 'INTEGER', 'price_time': 'TEXT',
        'short_interest': 'REAL', 'institutional_ownership': 'REAL', 'beta': 'REAL',
        'yield_correlation': 'REAL', 'setup_tags': 'TEXT',
        'ml_confidence': 'REAL', 'score_method': 'TEXT DEFAULT "HARDCODED"',
        'piotroski_f_score': 'REAL', 'altman_z_score': 'REAL',
        'beneish_m_score': 'REAL', 'forensic_last_updated': 'TEXT',
        'piotroski_checks': 'INTEGER', 'forensic_flags': 'TEXT', 'forensic_unsuited': 'TEXT', 'forensic_period_end': 'TEXT'
    }

    for col_name, data_type in required_stock_columns.items():
        if col_name not in existing_stock_columns:
            try:
                logger.info("[MIGRATION] Adding column: %s to stock_signals...", col_name)
                cursor.execute(f"ALTER TABLE stock_signals ADD COLUMN {col_name} {data_type}")
            except Exception as e:
                logger.error("[MIGRATION ERROR] Failed on stock_signals: %s", e)
                continue

    cursor.execute("PRAGMA table_info(quant_signals)")
    existing_quant_columns = [info['name'] for info in cursor.fetchall()]

    required_quant_columns = {
        'ml_confidence_score': 'REAL',
        'ml_scored_at': 'TEXT',
        'ml_raw_score': 'REAL',
        'sentiment_score': 'REAL',
        'sentiment_scored_at': 'TEXT',
        'sentiment_checked_at': 'TEXT',
        'var_95': 'REAL',
        'cvar_95': 'REAL',
        'mom_1m': 'REAL',
        'mom_3m': 'REAL',
        'mom_6m': 'REAL',
        'mom_12m_skip1m': 'REAL',
        'atr_pct': 'REAL',
        'hist_vol_20': 'REAL',
        'rel_strength_5d': 'REAL',
        'rel_strength_20d': 'REAL',
        'composite_score': 'INTEGER',
        'overall_signal': 'TEXT',
        'week52_pct': 'REAL',
        'split_suspect': 'INTEGER',
        'anomaly_score': 'REAL',
        'vp_poc': 'REAL',
        'vp_val': 'REAL',
        'vp_vah': 'REAL',
        'vp_entry_zone': 'REAL',
        'vp_exit_zone': 'REAL',
        'kc_z_score': 'REAL',
        'kc_entry_signal': 'INTEGER',
        'kc_exit_signal': 'INTEGER',
        'price_q10': 'REAL',
        'price_q90': 'REAL',
        'price_q50': 'REAL',
        'quantile_scored_at': 'TEXT',
    }

    for col_name, data_type in required_quant_columns.items():
        if col_name not in existing_quant_columns:
            try:
                logger.info("[MIGRATION] Adding column: %s to quant_signals...", col_name)
                cursor.execute(f"ALTER TABLE quant_signals ADD COLUMN {col_name} {data_type}")
            except Exception as e:
                logger.error("[MIGRATION ERROR] Failed on quant_signals: %s", e)
                continue

    # The scan wrote Yahoo's retired-news-endpoint empty answer as a 0.0 score from 2026-10-02; rows the
    # fixed scan wrote carry sentiment_scored_at, so this only ever touches those outage rows.
    try:
        cursor.execute(
            "UPDATE quant_signals SET sentiment_score = NULL "
            "WHERE sentiment_score = 0 AND sentiment_scored_at IS NULL AND date >= '2026-10-01'"
        )
        if cursor.rowcount:
            logger.info("[MIGRATION] Cleared %d sentiment scores written while Yahoo news was unavailable.", cursor.rowcount)
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed clearing outage sentiment scores: %s", e)

    cursor.execute("PRAGMA table_info(market_universe)")
    existing_universe_columns = [info['name'] for info in cursor.fetchall()]

    required_universe_columns = {
        'country': 'TEXT',
        'exchange': 'TEXT',
        'is_freetrade': 'BOOLEAN DEFAULT 0',
        'is_index': 'BOOLEAN DEFAULT 0',
        'index_membership': 'TEXT',
        'freetrade_subtitle': 'TEXT',
        'freetrade_url': 'TEXT',
        'quote_type': 'TEXT',
        'isin': 'TEXT',
        'freetrade_enriched_at': 'TEXT',
        'freetrade_page_missing_at': 'TEXT',
        'index_added_at': 'TEXT',
        'market_cap': 'REAL',
        'market_cap_currency': 'TEXT',
        'market_cap_at': 'TEXT'
    }

    for col_name, data_type in required_universe_columns.items():
        if col_name not in existing_universe_columns:
            try:
                logger.info("[MIGRATION] Adding column: %s to market_universe...", col_name)
                cursor.execute(f"ALTER TABLE market_universe ADD COLUMN {col_name} {data_type}")
            except Exception as e:
                logger.error("[MIGRATION ERROR] Failed on market_universe: %s", e)
                continue
            if col_name == 'freetrade_enriched_at':
                # Rows flagged before enrichment carry the Google sheet's name, subtitle and KIID; they count as
                # enriched from today so the Freetrade pages are fetched only once those values reach the refresh age.
                cursor.execute(
                    "UPDATE market_universe SET freetrade_enriched_at = datetime('now') WHERE is_freetrade = 1"
                )

    cursor.execute("PRAGMA table_info(market_regimes)")
    existing_regime_columns = [info['name'] for info in cursor.fetchall()]

    required_regime_columns = {
        'vix_close': 'REAL',
        'spy_volatility': 'REAL',
        'us_turbulence': 'REAL',
        'us_regime_label': 'TEXT',
        'ftse_volatility': 'REAL',
        'uk_turbulence': 'REAL',
        'uk_regime_label': 'TEXT',
        'ai_hmm_state': 'INTEGER',
        'price_hmm_state': 'INTEGER',
        'price_hmm_label': 'TEXT',
        'price_hmm_prob': 'REAL',
        'price_hmm_mean_return': 'REAL',
        'market_stress_score': 'REAL',
        'market_stress_features': 'TEXT',
    }

    for col_name, data_type in required_regime_columns.items():
        if col_name not in existing_regime_columns:
            try:
                logger.info("[MIGRATION] Expanding market_regimes schema: %s...", col_name)
                cursor.execute(f"ALTER TABLE market_regimes ADD COLUMN {col_name} {data_type}")
            except Exception as e:
                logger.error("[MIGRATION ERROR] Failed on market_regimes: %s", e)
                continue

    cursor.execute("PRAGMA table_info(macro_regimes)")
    existing_macro_columns = [info['name'] for info in cursor.fetchall()]

    required_macro_columns = {
        'us_yield_velocity': 'REAL',
        'us_threat_level': 'TEXT',
        'uk_yield_velocity': 'REAL',
        'uk_threat_level': 'TEXT',
        'yield_curve_inverted': 'INTEGER',
        'days_inverted': 'INTEGER',
        'regime_label': 'TEXT'
    }

    for col_name, data_type in required_macro_columns.items():
        if col_name not in existing_macro_columns:
            try:
                logger.info("[MIGRATION] Adding dual-region risk column %s...", col_name)
                cursor.execute(f"ALTER TABLE macro_regimes ADD COLUMN {col_name} {data_type}")
            except Exception as e:
                logger.error("[MIGRATION ERROR] Failed on macro_regimes: %s", e)
                continue

    cursor.execute("PRAGMA table_info(macro_calendar)")
    existing_calendar_columns = [info['name'] for info in cursor.fetchall()]

    required_calendar_columns = {
        'event_date': 'TIMESTAMP', 'currency': 'TEXT', 'impact': 'TEXT',
        'event_name': 'TEXT', 'forecast_val': 'REAL', 'previous_val': 'REAL',
        'actual_val': 'REAL', 'post_event_spy_gap': 'REAL',
        'is_event_passed': 'BOOLEAN DEFAULT 0', 'alert_dispatched': 'BOOLEAN DEFAULT 0',
        'forecast_text': 'TEXT', 'previous_text': 'TEXT', 'actual_text': 'TEXT'
    }

    for col_name, data_type in required_calendar_columns.items():
        if col_name not in existing_calendar_columns:
            try:
                logger.info("[MIGRATION] Adding column %s to macro_calendar...", col_name)
                cursor.execute(f"ALTER TABLE macro_calendar ADD COLUMN {col_name} {data_type}")
            except Exception as e:
                logger.error("[MIGRATION ERROR] Failed on macro_calendar: %s", e)
                continue

    for col_name in ('ai_volatility_warning', 'ai_consensus_miss_prob'):
        if col_name in existing_calendar_columns:
            try:
                logger.info("[MIGRATION] Dropping column %s from macro_calendar...", col_name)
                cursor.execute(f"ALTER TABLE macro_calendar DROP COLUMN {col_name}")
            except Exception as e:
                logger.error("[MIGRATION ERROR] Failed to drop %s from macro_calendar: %s", col_name, e)

    cursor.execute("PRAGMA table_info(macro_indicators)")
    existing_indicator_columns = [info['name'] for info in cursor.fetchall()]

    required_indicator_columns = {
        'us_m2': 'REAL', 'us_jobless_claims': 'REAL', 'us_high_yield_spread': 'REAL',
        'us_yield_curve': 'REAL', 'uk_m4': 'REAL', 'uk_corporate_spread': 'REAL',
        'uk_cpi_inflation': 'REAL', 'uk_claimant_count': 'REAL',
        'us_cpi_inflation': 'REAL',
        'us_fed_funds_rate': 'REAL',
        'us_real_yield_10y': 'REAL',
        'uk_base_rate': 'REAL',
        'us_nominal_gdp_yoy': 'REAL',
        'uk_nominal_gdp_yoy': 'REAL'
    }

    for col_name, data_type in required_indicator_columns.items():
        if col_name not in existing_indicator_columns:
            try:
                logger.info("[MIGRATION] Adding Phase 1 Yield Curve column %s to macro_indicators...", col_name)
                cursor.execute(f"ALTER TABLE macro_indicators ADD COLUMN {col_name} {data_type}")
            except Exception as e:
                logger.error("[MIGRATION ERROR] Failed on macro_indicators: %s", e)
                continue

    # news_articles — add later columns if not present
    try:
        cursor.execute("PRAGMA table_info(news_articles)")
        news_cols = [c['name'] for c in cursor.fetchall()]
        for col, dtype in [("sentiment_score", "REAL"), ("sentiment_label", "TEXT"),
                           ("feed_source", "TEXT NOT NULL DEFAULT 'yahoo'"), ("published_precision", "TEXT"),
                           ("on_finviz", "INTEGER NOT NULL DEFAULT 0")]:
            if col not in news_cols:
                cursor.execute(f"ALTER TABLE news_articles ADD COLUMN {col} {dtype}")
                logger.info("[MIGRATION] Added column %s to news_articles.", col)
        conn.commit()
    except Exception as e:
        logger.error("[MIGRATION ERROR] news_articles columns: %s", e)

    # price_hmm_states (guard for pre-feature DBs)
    try:
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS price_hmm_states (
                date        TEXT PRIMARY KEY,
                state       INTEGER NOT NULL,
                label       TEXT NOT NULL,
                probability REAL NOT NULL
            )
        ''')
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to create price_hmm_states: %s", e)

    try:
        cursor.execute("PRAGMA table_info(price_hmm_states)")
        if "mean_return" not in {info["name"] for info in cursor.fetchall()}:
            cursor.execute("ALTER TABLE price_hmm_states ADD COLUMN mean_return REAL")
        cursor.execute("UPDATE price_hmm_states SET label = 'High Volatility' WHERE label = 'Crash'")
        renamed = cursor.rowcount
        cursor.execute("UPDATE market_regimes SET price_hmm_label = 'High Volatility' WHERE price_hmm_label = 'Crash'")
        renamed += cursor.rowcount
        conn.commit()
        if renamed:
            logger.info("[MIGRATION] Renamed the Price-Action HMM top-volatility state to High Volatility on %d row(s).", renamed)
    except Exception as e:
        conn.rollback()
        logger.error("[MIGRATION ERROR] Failed to rename the Price-Action HMM Crash state: %s", e)

    try:
        converted = 0
        for column in ("us_regime_label", "uk_regime_label"):
            for old, new in (("Volatile", "Raised"), ("Crash", "Extreme")):
                cursor.execute(f"UPDATE market_regimes SET {column} = ? WHERE {column} = ?", (new, old))
                converted += cursor.rowcount
        conn.commit()
        if converted:
            logger.info("[MIGRATION] Converted %d stored Market Volatility label(s) to Raised or Extreme.", converted)
    except Exception as e:
        conn.rollback()
        logger.error("[MIGRATION ERROR] Failed to convert the Market Volatility labels: %s", e)

    try:
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS market_stress_states (
                date  TEXT PRIMARY KEY,
                score REAL NOT NULL
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS vix_percentiles (
                date          TEXT PRIMARY KEY,
                close         REAL NOT NULL,
                percentile    REAL,
                percentile_1y REAL
            )
        ''')
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to create market_stress_states or vix_percentiles: %s", e)

    try:
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS fear_greed_history (
                date       TEXT PRIMARY KEY,
                value      REAL NOT NULL,
                fetched_at TEXT NOT NULL
            )
        ''')
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to create fear_greed_history: %s", e)

    # ai_contagion_snapshots (guard for pre-feature DBs)
    try:
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS ai_contagion_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scan_ts TEXT NOT NULL,
                leader_count INTEGER NOT NULL DEFAULT 0,
                etf_count INTEGER NOT NULL DEFAULT 0,
                alert_fired INTEGER NOT NULL DEFAULT 0,
                payload_json TEXT
            )
        ''')
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to create ai_contagion_snapshots: %s", e)

    # intraday dip radar tables (guard for pre-feature DBs)
    try:
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS intraday_monitors (
                ticker       TEXT PRIMARY KEY,
                date_added   DATE NOT NULL,
                expire_date  DATE NOT NULL DEFAULT (date('now')),
                is_active    INTEGER NOT NULL DEFAULT 1,
                activated_by TEXT
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS intraday_monitor_results (
                ticker          TEXT PRIMARY KEY,
                scan_ts         DATETIME NOT NULL,
                current_price   REAL,
                reversal_score  INTEGER,
                is_bottoming    INTEGER,
                reasons_json    TEXT,
                rsi             REAL,
                bb_lower        REAL,
                vwap            REAL,
                vwap_lower      REAL,
                vwap_deviation  REAL,
                vol_climax      INTEGER
            )
        ''')
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to create intraday dip radar tables: %s", e)

    # intraday_monitors — add expire_date if missing (pre-feature DBs)
    cursor.execute("PRAGMA table_info(intraday_monitors)")
    _im_cols = [r['name'] for r in cursor.fetchall()]
    if 'expire_date' not in _im_cols:
        try:
            cursor.execute("ALTER TABLE intraday_monitors ADD COLUMN expire_date DATE")
            cursor.execute("UPDATE intraday_monitors SET expire_date = date_added WHERE expire_date IS NULL")
            logger.info("[MIGRATION] Added expire_date to intraday_monitors.")
        except Exception as e:
            logger.error("[MIGRATION ERROR] Failed adding expire_date to intraday_monitors: %s", e)

    # intraday_monitor_results — add bb_lower, vwap_lower, vol_climax if missing
    cursor.execute("PRAGMA table_info(intraday_monitor_results)")
    existing_imr_columns = [info['name'] for info in cursor.fetchall()]
    required_imr_columns = {
        'bb_lower':   'REAL',
        'vwap_lower': 'REAL',
        'vol_climax': 'INTEGER',
    }
    for col_name, data_type in required_imr_columns.items():
        if col_name not in existing_imr_columns:
            try:
                logger.info("[MIGRATION] Adding column %s to intraday_monitor_results...", col_name)
                cursor.execute(f"ALTER TABLE intraday_monitor_results ADD COLUMN {col_name} {data_type}")
            except Exception as e:
                logger.error("[MIGRATION ERROR] Failed adding %s to intraday_monitor_results: %s", col_name, e)

    cursor.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'ticker_metadata'")
    if cursor.fetchone():
        try:
            logger.info("[MIGRATION] Dropping table ticker_metadata...")
            cursor.execute("DROP TABLE IF EXISTS ticker_metadata")
        except Exception as e:
            logger.error("[MIGRATION ERROR] Failed dropping ticker_metadata: %s", e)

    # model_training_log (guard for DBs that pre-date init_db ownership of this table)
    try:
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS model_training_log (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                model_name      TEXT    NOT NULL,
                trained_at      TEXT    NOT NULL,
                n_samples       INTEGER,
                cv_score_mean   REAL,
                cv_score_std    REAL,
                score_metric    TEXT
            )
        ''')
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to create model_training_log: %s", e)

    # idx_qs_ticker_date exactly duplicates the quant_signals(ticker, date) PK index — drop it
    try:
        cursor.execute("DROP INDEX IF EXISTS idx_qs_ticker_date")
        logger.info("[MIGRATION] Dropped redundant index idx_qs_ticker_date (duplicates PK).")
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to drop idx_qs_ticker_date: %s", e)

    # macro_calendar: event_date is range-filtered in 6+ call sites and was unindexed
    try:
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_macro_event_date
            ON macro_calendar(event_date)
        """)
        logger.info("[MIGRATION] Verified index idx_macro_event_date on macro_calendar(event_date).")
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to create idx_macro_event_date: %s", e)

    # stock_signals.ex_dividend_date: the Quant Scan stored Yahoo's raw epoch while the Universe Fundamentals sync stored YYYY-MM-DD
    try:
        cursor.execute("""
            UPDATE stock_signals
            SET ex_dividend_date = strftime('%Y-%m-%d', CAST(ex_dividend_date AS REAL), 'unixepoch')
            WHERE ex_dividend_date GLOB '[0-9]*'
              AND ex_dividend_date NOT LIKE '____-__-__'
              AND CAST(ex_dividend_date AS REAL) > 946684800
        """)
        if cursor.rowcount:
            logger.info("[MIGRATION] Converted %d stock_signals.ex_dividend_date epoch values to YYYY-MM-DD.", cursor.rowcount)
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to normalise stock_signals.ex_dividend_date: %s", e)

    # Same rule as utils.ex_dividend_iso_date(): a non-payer's ex-date over a year old is Yahoo's leftover, not a dividend date
    try:
        from constants import EX_DIVIDEND_STALE_DAYS
        cursor.execute("""
            UPDATE stock_signals SET ex_dividend_date = NULL
            WHERE ex_dividend_date LIKE '____-__-__'
              AND ex_dividend_date < date('now', ?)
              AND COALESCE(dividend_yield, 0) <= 0
        """, (f"-{EX_DIVIDEND_STALE_DAYS} days",))
        if cursor.rowcount:
            logger.info("[MIGRATION] Cleared %d stale stock_signals.ex_dividend_date values on tickers with no dividend yield.", cursor.rowcount)
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to clear stale stock_signals.ex_dividend_date values: %s", e)

    try:
        cursor.execute("UPDATE stock_signals SET next_earnings_date = NULL WHERE next_earnings_date = 'Unknown'")
        if cursor.rowcount:
            logger.info("[MIGRATION] Set %d 'Unknown' stock_signals.next_earnings_date values to NULL.", cursor.rowcount)
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to clear stock_signals.next_earnings_date placeholders: %s", e)

    try:
        cleared = 0
        for column in ("sector", "industry", "country", "exchange"):
            cursor.execute(f"UPDATE asset_profiles SET {column} = NULL WHERE {column} IN ('Unclassified', 'Unknown')")
            cleared += cursor.rowcount
        for table in ("asset_profiles", "stock_signals"):
            cursor.execute(f"UPDATE {table} SET company_name = NULL WHERE UPPER(TRIM(company_name)) = UPPER(ticker)")
            cleared += cursor.rowcount
        if cleared:
            logger.info("[MIGRATION] Set %d asset_profiles/stock_signals placeholder or ticker-equal name/sector/industry/country/exchange values to NULL.", cleared)
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to clear asset_profiles/stock_signals placeholders: %s", e)

    try:
        cleared = 0
        for column in ("sector", "industry"):
            cursor.execute(f"UPDATE asset_profiles SET {column} = NULL WHERE TRIM({column}) = ''")
            cleared += cursor.rowcount
        if cleared:
            logger.info("[MIGRATION] Set %d empty asset_profiles sector/industry values to NULL.", cleared)
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to clear empty asset_profiles sector/industry values: %s", e)

    try:
        cursor.execute("SELECT 1 FROM data_migrations WHERE name = 'gfetcher_empty_streak_reset'")
        if cursor.fetchone() is None:
            # Streaks counted answers with no cards under an earlier news call; they now count only unreadable news items.
            cursor.execute("UPDATE gfetcher_ticker_state SET empty_streak = 0 WHERE empty_streak != 0")
            reset = cursor.rowcount
            cursor.execute("INSERT INTO data_migrations (name) VALUES ('gfetcher_empty_streak_reset')")
            conn.commit()
            logger.info("[MIGRATION] Reset %d Google News Fetcher empty streaks.", reset)
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to reset Google News Fetcher empty streaks: %s", e)

    try:
        cursor.execute("SELECT 1 FROM data_migrations WHERE name = 'asset_profiles_nameless_requeued'")
        if cursor.fetchone() is None:
            # Nulling ticker-equal names left the rows inside the Fundamentals Profiler's 90-day window; Yahoo's longName fills most on a fresh fetch.
            cursor.execute("UPDATE asset_profiles SET last_verified_date = NULL WHERE company_name IS NULL AND last_verified_date IS NOT NULL")
            requeued = cursor.rowcount
            cursor.execute("INSERT INTO data_migrations (name) VALUES ('asset_profiles_nameless_requeued')")
            conn.commit()
            logger.info("[MIGRATION] Queued %d nameless asset profiles for the next Fundamentals Profiler run.", requeued)
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to queue nameless asset profiles: %s", e)

    try:
        cleared = 0
        for column in ("sector", "country"):
            cursor.execute(f"UPDATE stock_signals SET {column} = NULL WHERE {column} IN ('Unclassified', 'Unknown')")
            cleared += cursor.rowcount
        cursor.execute("UPDATE stock_signals SET trailing_pe = NULL WHERE quote_type IN ('ETF', 'MUTUALFUND') AND trailing_pe IS NOT NULL")
        cleared += cursor.rowcount
        cursor.execute("UPDATE asset_profiles SET business_summary = NULL WHERE business_summary = 'No business summary available.'")
        cleared += cursor.rowcount
        if cleared:
            logger.info("[MIGRATION] Set %d stock_signals sector/country placeholders, fund trailing P/E values and placeholder business summaries to NULL.", cleared)
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to clear stock_signals sector/country, fund P/E and summary placeholders: %s", e)

    # smgb_predictions: add prediction_type column + composite unique (target_date, prediction_type)
    try:
        cursor.execute("PRAGMA table_info(smgb_predictions)")
        existing_sp_cols = {row['name'] for row in cursor.fetchall()}
        if 'prediction_type' not in existing_sp_cols:
            logger.info("[MIGRATION] Rebuilding smgb_predictions to add prediction_type column...")
            cursor.execute("""
                CREATE TABLE smgb_predictions_new (
                    id                       INTEGER PRIMARY KEY AUTOINCREMENT,
                    prediction_date          TEXT NOT NULL,
                    target_date              TEXT NOT NULL,
                    prediction_type          TEXT NOT NULL DEFAULT 'next_open',
                    predicted_price          REAL,
                    actual_open              REAL,
                    predicted_change_pct     REAL,
                    actual_change_pct        REAL,
                    last_smgb_close          REAL,
                    holdings_predicted_price REAL,
                    regression_predicted_price REAL,
                    signal_source            TEXT,
                    data_source              TEXT,
                    fx_rate                  REAL,
                    r_squared                REAL,
                    absolute_error           REAL,
                    pct_error                REAL,
                    direction_correct        INTEGER,
                    created_at               TEXT DEFAULT (datetime('now')),
                    UNIQUE(target_date, prediction_type)
                )
            """)
            cursor.execute("""
                INSERT INTO smgb_predictions_new (
                    id, prediction_date, target_date, prediction_type,
                    predicted_price, actual_open, predicted_change_pct, actual_change_pct,
                    last_smgb_close, holdings_predicted_price, regression_predicted_price,
                    signal_source, data_source, fx_rate, r_squared,
                    absolute_error, pct_error, direction_correct, created_at
                )
                SELECT
                    id, prediction_date, target_date, 'next_open',
                    predicted_price, actual_open, predicted_change_pct, actual_change_pct,
                    last_smgb_close, holdings_predicted_price, regression_predicted_price,
                    signal_source, data_source, fx_rate, r_squared,
                    absolute_error, pct_error, direction_correct, created_at
                FROM smgb_predictions
            """)
            cursor.execute("DROP TABLE smgb_predictions")
            cursor.execute("ALTER TABLE smgb_predictions_new RENAME TO smgb_predictions")
            logger.info("[MIGRATION] smgb_predictions rebuilt with prediction_type column.")
    except Exception as e:
        logger.error("[MIGRATION ERROR] smgb_predictions rebuild failed: %s", e)

    # DATA MIGRATION: nullify legacy raw CPIAUCSL index values stored in us_cpi_inflation.
    # Commit c1761b3 introduced YoY% conversion but lacked 12-month lookback for the first
    # ~12 months of the 730-day fetch window, leaving raw index values (~313-320) in those
    # rows instead of YoY% (~2-4%). CPI YoY% has never exceeded 20% in the modern era;
    # anything above 20 is a corrupt artefact. Rows nullified here are re-downloaded with
    # correct values on the next macro_data_engine run.
    try:
        cursor.execute("SELECT COUNT(*) FROM macro_indicators WHERE us_cpi_inflation > 20")
        bad_count = cursor.fetchone()[0]
        if bad_count > 0:
            logger.info("[MIGRATION] Nullifying %s corrupted us_cpi_inflation rows (raw index values > 20).", bad_count)
            cursor.execute("UPDATE macro_indicators SET us_cpi_inflation=NULL WHERE us_cpi_inflation > 20")
    except Exception as e:
        logger.error("[MIGRATION ERROR] CPI corruption cleanup: %s", e)

    try:
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS data_source_state (
                source               TEXT PRIMARY KEY,
                cooldown_until       TEXT,
                reason               TEXT,
                consecutive_refusals INTEGER NOT NULL DEFAULT 0,
                auth_failed_at       TEXT,
                last_success_at      TEXT,
                consecutive_failures INTEGER NOT NULL DEFAULT 0,
                last_failure_at      TEXT,
                last_failure         TEXT
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS data_source_outages (
                source      TEXT NOT NULL,
                started_at  TEXT NOT NULL,
                declared_at TEXT NOT NULL,
                good_checks INTEGER NOT NULL DEFAULT 0,
                ended_at    TEXT,
                repaired_at TEXT,
                signals_rebuilt_at TEXT,
                PRIMARY KEY (source, started_at)
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS data_source_call_stats (
                date              TEXT NOT NULL,
                source            TEXT NOT NULL,
                interface         TEXT NOT NULL,
                calls             INTEGER NOT NULL DEFAULT 0,
                ok                INTEGER NOT NULL DEFAULT 0,
                rate_limited      INTEGER NOT NULL DEFAULT 0,
                failed            INTEGER NOT NULL DEFAULT 0,
                lib_logged_errors INTEGER NOT NULL DEFAULT 0,
                rows              INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (date, source, interface)
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS data_source_call_log (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                call_time         TEXT NOT NULL,
                date              TEXT NOT NULL,
                source            TEXT NOT NULL,
                interface         TEXT NOT NULL,
                status            TEXT NOT NULL,
                job_id            TEXT,
                action_context    TEXT,
                dataset           TEXT,
                lib_logged_errors INTEGER NOT NULL DEFAULT 0,
                rows              INTEGER NOT NULL DEFAULT 0
            )
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_data_source_call_log_date ON data_source_call_log(date)")
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS data_provenance (
                dataset    TEXT NOT NULL,
                key        TEXT NOT NULL,
                field      TEXT NOT NULL,
                source     TEXT NOT NULL,
                fetched_at TEXT NOT NULL,
                as_of      TEXT,
                PRIMARY KEY (dataset, key, field)
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS data_source_symbols (
                ticker        TEXT NOT NULL,
                source        TEXT NOT NULL,
                source_symbol TEXT,
                currency      TEXT,
                status        TEXT NOT NULL,
                checked_at    TEXT NOT NULL,
                verified_at   TEXT,
                redirected_at TEXT,
                PRIMARY KEY (ticker, source)
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS fundamentals_snapshots (
                ticker       TEXT NOT NULL,
                source       TEXT NOT NULL,
                as_of_date   TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                payload_hash TEXT NOT NULL,
                fetched_at   TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                events_seen_at TEXT,
                PRIMARY KEY (ticker, source, as_of_date)
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS fundamentals_sweep (
                ticker       TEXT NOT NULL,
                swept_on     TEXT NOT NULL,
                fetched_at   TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                yahoo_json   TEXT,
                yahoo_at     TEXT,
                statement_json TEXT,
                PRIMARY KEY (ticker, swept_on)
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS figure_gaps (
                measured_on TEXT NOT NULL,
                figure      TEXT NOT NULL,
                source      TEXT NOT NULL,
                version     TEXT NOT NULL,
                companies   TEXT NOT NULL,
                n           INTEGER NOT NULL,
                typical     REAL,
                p90         REAL,
                over        INTEGER NOT NULL,
                PRIMARY KEY (measured_on, figure, source, version, companies)
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS data_source_check_runs (
                run_id       INTEGER PRIMARY KEY AUTOINCREMENT,
                started_at   TEXT NOT NULL,
                checked_on   TEXT NOT NULL,
                finished_at  TEXT,
                tickers      INTEGER,
                compared     INTEGER,
                agreed       INTEGER,
                disagreed    INTEGER,
                not_compared INTEGER,
                opened       INTEGER,
                stopped      TEXT
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS data_source_checks (
                run_id      INTEGER NOT NULL,
                checked_on  TEXT NOT NULL,
                ticker      TEXT NOT NULL,
                source      TEXT NOT NULL,
                field       TEXT NOT NULL,
                as_of       TEXT NOT NULL,
                value       NUMERIC,
                yahoo_value NUMERIC,
                diff        REAL,
                tolerance   REAL,
                verdict     TEXT NOT NULL,
                notifies    INTEGER NOT NULL,
                PRIMARY KEY (run_id, ticker, source, field, as_of)
            )
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_data_source_checks_key ON data_source_checks (source, ticker, field, run_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_data_source_checks_checked_on ON data_source_checks (checked_on)")
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS analyst_actions (
                ticker        TEXT NOT NULL,
                source        TEXT NOT NULL,
                action_date   TEXT NOT NULL,
                firm          TEXT NOT NULL,
                action        TEXT NOT NULL,
                rating_from   TEXT,
                rating_to     TEXT,
                pt_from       REAL,
                pt_to         REAL,
                first_seen_at TEXT NOT NULL,
                PRIMARY KEY (ticker, action_date, firm, action, source)
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS analyst_ratings (
                ticker      TEXT PRIMARY KEY,
                strong_buy  INTEGER,
                buy         INTEGER,
                hold        INTEGER,
                sell        INTEGER,
                strong_sell INTEGER,
                fetched_at  TEXT NOT NULL
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS eps_quarters (
                ticker        TEXT NOT NULL,
                period_end    TEXT NOT NULL,
                fiscal_period TEXT,
                eps_est       REAL,
                eps_act       REAL,
                currency      TEXT,
                rev_est       REAL,
                rev_currency  TEXT,
                PRIMARY KEY (ticker, period_end)
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS insider_transactions (
                ticker        TEXT NOT NULL,
                source        TEXT NOT NULL,
                trade_date    TEXT NOT NULL,
                insider       TEXT NOT NULL,
                txn_type      TEXT NOT NULL,
                shares        REAL NOT NULL,
                relationship  TEXT,
                price         REAL,
                value         REAL,
                shares_after  REAL,
                filed_at      TEXT,
                filing_url    TEXT,
                first_seen_at TEXT NOT NULL,
                PRIMARY KEY (ticker, trade_date, insider, txn_type, shares, source)
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS daily_bar_fills (
                ticker          TEXT NOT NULL,
                bar_date        TEXT NOT NULL,
                source          TEXT NOT NULL,
                close           REAL NOT NULL,
                close_ratio     REAL NOT NULL,
                volume_ratio    REAL NOT NULL,
                dividend_factor REAL,
                filled_at       TEXT NOT NULL,
                replaced_at     TEXT,
                yahoo_close     REAL,
                rebuilt_at      TEXT,
                PRIMARY KEY (ticker, bar_date)
            )
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS earnings_events (
                ticker          TEXT NOT NULL,
                source          TEXT NOT NULL,
                report_date     TEXT NOT NULL,
                timing          TEXT,
                fiscal_period   TEXT,
                fiscal_end_date TEXT,
                eps_est         REAL,
                eps_act         REAL,
                eps_surprise    REAL,
                rev_est         REAL,
                rev_act         REAL,
                currency        TEXT,
                fetched_at      TEXT NOT NULL,
                PRIMARY KEY (ticker, report_date, source)
            )
        """)
        cursor.execute("PRAGMA table_info(data_source_call_stats)")
        if "rows" not in [info["name"] for info in cursor.fetchall()]:
            logger.info("[MIGRATION] Adding column: rows to data_source_call_stats...")
            cursor.execute("ALTER TABLE data_source_call_stats ADD COLUMN rows INTEGER NOT NULL DEFAULT 0")
        conn.commit()
    except Exception as e:
        logger.error("[MIGRATION ERROR] Data Sources tables: %s", e)

    _migrate_yahoo_call_stats(conn, cursor)

    # account_value_history_currency (guard for pre-feature DBs)
    try:
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS account_value_history_currency (
                account_id            INTEGER NOT NULL,
                snapshot_date         TEXT NOT NULL,
                currency              TEXT NOT NULL,
                equity_value_native   REAL NOT NULL,
                equity_value_base     REAL NOT NULL,
                fx_rate               REAL NOT NULL,
                PRIMARY KEY (account_id, snapshot_date, currency)
            )
        ''')
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to create account_value_history_currency: %s", e)

    # holding_price_limits (guard for pre-feature DBs)
    try:
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS holding_price_limits (
                account_id  INTEGER NOT NULL,
                ticker      TEXT NOT NULL,
                low_limit   REAL,
                high_limit  REAL,
                updated_at  TEXT,
                low_reset_on_reach  INTEGER NOT NULL DEFAULT 1,
                high_reset_on_reach INTEGER NOT NULL DEFAULT 1,
                PRIMARY KEY (account_id, ticker)
            )
        ''')
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to create holding_price_limits: %s", e)

    try:
        cursor.execute("PRAGMA table_info(holding_price_limits)")
        limit_columns = {info['name'] for info in cursor.fetchall()}
        for column in ("low_reset_on_reach", "high_reset_on_reach"):
            if column not in limit_columns:
                logger.info("[MIGRATION] Adding column: %s to holding_price_limits...", column)
                cursor.execute(f"ALTER TABLE holding_price_limits ADD COLUMN {column} INTEGER NOT NULL DEFAULT 1")
        conn.commit()
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to add Reset when reached columns to holding_price_limits: %s", e)

    # ticker_notes (guard for pre-feature DBs)
    try:
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS ticker_notes (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                ticker      TEXT NOT NULL,
                note_text   TEXT NOT NULL,
                created_at  TEXT NOT NULL,
                updated_at  TEXT
            )
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_ticker_notes_ticker ON ticker_notes(ticker)')
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to create ticker_notes: %s", e)

    # treasury_bills (guard for pre-feature DBs)
    try:
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS treasury_bills (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id      INTEGER NOT NULL,
                buy_txn_id      INTEGER NOT NULL,
                ticker          TEXT NOT NULL UNIQUE,
                face_value      REAL NOT NULL,
                purchase_price  REAL NOT NULL,
                indicative_ytm  REAL,
                ytm_confirmed   INTEGER NOT NULL DEFAULT 0,
                purchase_date   TEXT NOT NULL,
                maturity_date   TEXT NOT NULL,
                auto_reinvest   INTEGER NOT NULL DEFAULT 0,
                status          TEXT NOT NULL DEFAULT 'Open',
                maturity_txn_id INTEGER,
                rolled_into_bill_id INTEGER,
                notes           TEXT,
                created_at      TEXT DEFAULT (datetime('now'))
            )
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_treasury_bills_account ON treasury_bills(account_id)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_treasury_bills_status_maturity ON treasury_bills(status, maturity_date)')
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to create treasury_bills: %s", e)

    try:
        cursor.execute("PRAGMA table_info(treasury_bills)")
        existing_tbill_columns = [info['name'] for info in cursor.fetchall()]
        if 'indicative_ytm' not in existing_tbill_columns:
            logger.info("[MIGRATION] Adding column: indicative_ytm to treasury_bills...")
            cursor.execute("ALTER TABLE treasury_bills ADD COLUMN indicative_ytm REAL")
        if 'ytm_confirmed' not in existing_tbill_columns:
            logger.info("[MIGRATION] Adding column: ytm_confirmed to treasury_bills...")
            cursor.execute("ALTER TABLE treasury_bills ADD COLUMN ytm_confirmed INTEGER NOT NULL DEFAULT 0")
        if 'rolled_into_bill_id' not in existing_tbill_columns:
            logger.info("[MIGRATION] Adding column: rolled_into_bill_id to treasury_bills...")
            cursor.execute("ALTER TABLE treasury_bills ADD COLUMN rolled_into_bill_id INTEGER")
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to add indicative_ytm/ytm_confirmed/rolled_into_bill_id to treasury_bills: %s", e)

    # account_benchmark_tickers (guard for pre-feature DBs)
    try:
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS account_benchmark_tickers (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id    INTEGER NOT NULL,
                ticker        TEXT NOT NULL,
                display_name  TEXT NOT NULL,
                sort_order    INTEGER NOT NULL DEFAULT 0,
                created_at    TEXT DEFAULT (datetime('now')),
                UNIQUE(account_id, ticker)
            )
        ''')
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to create account_benchmark_tickers: %s", e)

    try:
        _seed_pension_benchmark_defaults(cursor)
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to seed pension benchmark defaults: %s", e)

    cursor.execute("PRAGMA table_info(etf_predictor_predictions)")
    existing_etf_prediction_columns = [info['name'] for info in cursor.fetchall()]
    for col, ddl in (
        ('bias_corrected_price', "ALTER TABLE etf_predictor_predictions ADD COLUMN bias_corrected_price REAL"),
        ('bias_corrected_change_pct', "ALTER TABLE etf_predictor_predictions ADD COLUMN bias_corrected_change_pct REAL"),
        ('blended_price', "ALTER TABLE etf_predictor_predictions ADD COLUMN blended_price REAL"),
        ('blended_change_pct', "ALTER TABLE etf_predictor_predictions ADD COLUMN blended_change_pct REAL"),
        ('wrong_base', "ALTER TABLE etf_predictor_predictions ADD COLUMN wrong_base INTEGER NOT NULL DEFAULT 0"),
    ):
        if col not in existing_etf_prediction_columns:
            try:
                logger.info("[MIGRATION] Adding column: %s to etf_predictor_predictions...", col)
                cursor.execute(ddl)
            except Exception as e:
                logger.error("[MIGRATION ERROR] Failed on etf_predictor_predictions: %s", e)

    cursor.execute("PRAGMA table_info(learn_cards)")
    existing_learn_card_columns = [info['name'] for info in cursor.fetchall()]
    for col, ddl in (
        ('explanation', "ALTER TABLE learn_cards ADD COLUMN explanation TEXT NOT NULL DEFAULT ''"),
        ('candle_html', "ALTER TABLE learn_cards ADD COLUMN candle_html TEXT"),
    ):
        if col not in existing_learn_card_columns:
            try:
                logger.info("[MIGRATION] Adding column: %s to learn_cards...", col)
                cursor.execute(ddl)
            except Exception as e:
                logger.error("[MIGRATION ERROR] Failed on learn_cards: %s", e)

    try:
        cursor.execute("PRAGMA table_info(pairs_spread_results)")
        existing_pairs_spread_columns = [info['name'] for info in cursor.fetchall()]
        if 'scope' not in existing_pairs_spread_columns:
            logger.info("[MIGRATION] Adding column: scope to pairs_spread_results...")
            cursor.execute("ALTER TABLE pairs_spread_results ADD COLUMN scope TEXT NOT NULL DEFAULT 'portfolio_watchlist'")
        # A z-score is no valuation, and Universe rows stay until someone starts that scan again, so the stored text is cleared here.
        cleared = cursor.execute("UPDATE pairs_spread_results SET direction = NULL WHERE direction LIKE '% rich vs %'").rowcount
        if cleared:
            logger.info("[MIGRATION] Cleared the direction text of %d Pairs Spread Monitor row(s).", cleared)
        for col in ('cheap_ticker', 'rich_ticker'):
            if col in existing_pairs_spread_columns:
                logger.info("[MIGRATION] Dropping column: %s from pairs_spread_results...", col)
                cursor.execute(f"ALTER TABLE pairs_spread_results DROP COLUMN {col}")
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to migrate pairs_spread_results: %s", e)

    try:
        cursor.execute("PRAGMA table_info(earnings_volatility)")
        existing_earnings_vol_columns = [info['name'] for info in cursor.fetchall()]
        for col, ddl in (
            ('drift_avg_pct_1d', "ALTER TABLE earnings_volatility ADD COLUMN drift_avg_pct_1d REAL"),
            ('drift_up_count_1d', "ALTER TABLE earnings_volatility ADD COLUMN drift_up_count_1d INTEGER"),
            ('drift_sample_size_1d', "ALTER TABLE earnings_volatility ADD COLUMN drift_sample_size_1d INTEGER"),
            ('drift_avg_pct_5d', "ALTER TABLE earnings_volatility ADD COLUMN drift_avg_pct_5d REAL"),
            ('drift_up_count_5d', "ALTER TABLE earnings_volatility ADD COLUMN drift_up_count_5d INTEGER"),
            ('drift_sample_size_5d', "ALTER TABLE earnings_volatility ADD COLUMN drift_sample_size_5d INTEGER"),
            ('drift_avg_pct_20d', "ALTER TABLE earnings_volatility ADD COLUMN drift_avg_pct_20d REAL"),
            ('drift_up_count_20d', "ALTER TABLE earnings_volatility ADD COLUMN drift_up_count_20d INTEGER"),
            ('drift_sample_size_20d', "ALTER TABLE earnings_volatility ADD COLUMN drift_sample_size_20d INTEGER"),
            ('implied_move_reason', "ALTER TABLE earnings_volatility ADD COLUMN implied_move_reason TEXT"),
            ('past_move_min_pct', "ALTER TABLE earnings_volatility ADD COLUMN past_move_min_pct REAL"),
            ('past_move_max_pct', "ALTER TABLE earnings_volatility ADD COLUMN past_move_max_pct REAL"),
            ('past_move_count', "ALTER TABLE earnings_volatility ADD COLUMN past_move_count INTEGER"),
            ('move_sessions', "ALTER TABLE earnings_volatility ADD COLUMN move_sessions INTEGER"),
        ):
            if col not in existing_earnings_vol_columns:
                try:
                    logger.info("[MIGRATION] Adding column: %s to earnings_volatility...", col)
                    cursor.execute(ddl)
                except Exception as e:
                    logger.error("[MIGRATION ERROR] Failed on earnings_volatility: %s", e)
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to add drift columns to earnings_volatility: %s", e)

    try:
        cursor.execute("PRAGMA table_info(earnings_volatility_history)")
        existing_history_columns = {info['name'] for info in cursor.fetchall()}
        for col, data_type in (('earnings_date', 'TEXT'), ('underlying_price', 'REAL'), ('strike', 'REAL'), ('straddle_price', 'REAL'), ('options_expiry', 'TEXT')):
            if col not in existing_history_columns:
                logger.info("[MIGRATION] Adding column: %s to earnings_volatility_history...", col)
                cursor.execute(f"ALTER TABLE earnings_volatility_history ADD COLUMN {col} {data_type}")
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to add columns to earnings_volatility_history: %s", e)

    try:
        cursor.execute("PRAGMA table_info(trap_phase_history)")
        existing_trap_phase_columns = [info['name'] for info in cursor.fetchall()]
        for col, ddl in (
            ('rsi', "ALTER TABLE trap_phase_history ADD COLUMN rsi REAL"),
            ('ema_distance', "ALTER TABLE trap_phase_history ADD COLUMN ema_distance REAL"),
            ('bull_trap_vol_ratio', "ALTER TABLE trap_phase_history ADD COLUMN bull_trap_vol_ratio REAL"),
            ('cap_vol_zscore', "ALTER TABLE trap_phase_history ADD COLUMN cap_vol_zscore REAL"),
            ('wyckoff_bb_width', "ALTER TABLE trap_phase_history ADD COLUMN wyckoff_bb_width REAL"),
        ):
            if col not in existing_trap_phase_columns:
                try:
                    logger.info("[MIGRATION] Adding column: %s to trap_phase_history...", col)
                    cursor.execute(ddl)
                except Exception as e:
                    logger.error("[MIGRATION ERROR] Failed on trap_phase_history: %s", e)
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to add feature columns to trap_phase_history: %s", e)

    try:
        cursor.execute("PRAGMA table_info(reverse_dcf)")
        reverse_dcf_columns = {info['name'] for info in cursor.fetchall()}
        for column, kind in (("recent_first_period", "TEXT"), ("recent_last_period", "TEXT"), ("long_term_cagr", "REAL"),
                             ("long_term_anchor_type", "TEXT"), ("long_term_gap", "REAL"), ("long_term_verdict", "TEXT"),
                             ("long_term_years", "INTEGER"), ("long_term_first_period", "TEXT"), ("long_term_last_period", "TEXT"),
                             ("long_term_na_reason", "TEXT")):
            if column not in reverse_dcf_columns:
                logger.info("[MIGRATION] Adding column: %s to reverse_dcf...", column)
                cursor.execute(f"ALTER TABLE reverse_dcf ADD COLUMN {column} {kind}")
        cursor.execute("DROP TABLE IF EXISTS reverse_dcf_shadow")
        conn.commit()
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to migrate reverse_dcf: %s", e)

    try:
        cursor.execute("PRAGMA table_info(mcp_problem_log)")
        problem_columns = {info['name'] for info in cursor.fetchall()}
        for column, ddl in (("ticker", "ticker TEXT"), ("field", "field TEXT"), ("status", "status TEXT NOT NULL DEFAULT 'open'"),
                            ("resolution", "resolution TEXT"), ("resolved_at", "resolved_at TEXT")):
            if column not in problem_columns:
                logger.info("[MIGRATION] Adding column: %s to mcp_problem_log...", column)
                cursor.execute(f"ALTER TABLE mcp_problem_log ADD COLUMN {ddl}")
        renamed = cursor.execute("UPDATE mcp_problem_log SET kind = 'assistant_report' WHERE kind = 'claude_report'").rowcount
        if renamed:
            logger.info("[MIGRATION] Renamed %d mcp_problem_log rows of kind claude_report to assistant_report", renamed)
        conn.commit()
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to migrate mcp_problem_log: %s", e)

    try:
        # Runs before _seed_learn_cards(), which deletes progress rows whose key is no longer seeded.
        cursor.execute(
            "UPDATE learn_term_state SET term_key = 'mcp-server' WHERE term_key = 'claude-mcp-server' "
            "AND NOT EXISTS (SELECT 1 FROM learn_term_state WHERE term_key = 'mcp-server')"
        )
        conn.commit()
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to rename the MCP Server learn card key: %s", e)

    try:
        cursor.execute("PRAGMA table_info(predicted_movers_history)")
        if 'scope' not in {info['name'] for info in cursor.fetchall()}:
            logger.info("[MIGRATION] Adding column: scope to predicted_movers_history...")
            cursor.execute("ALTER TABLE predicted_movers_history ADD COLUMN scope TEXT")
            conn.commit()
            _tag_predicted_movers_history_scope()
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to add scope column to predicted_movers_history: %s", e)

    for table, columns in (
        ('predicted_movers_history', ('price_q50', 'hist_vol_20')),
        ('price_band_accuracy', ('plain_inside', 'plain_below', 'plain_above', 'plain_pinball_loss', 'q50_error', 'no_change_error',
                                 'usual_return_error', 'q50_vs_no_change_se', 'q50_vs_usual_return_se')),
    ):
        try:
            cursor.execute(f"PRAGMA table_info({table})")
            existing = {info['name'] for info in cursor.fetchall()}
            for column in columns:
                if column not in existing:
                    logger.info("[MIGRATION] Adding column: %s to %s...", column, table)
                    cursor.execute(f"ALTER TABLE {table} ADD COLUMN {column} REAL")
            conn.commit()
        except Exception as e:
            logger.error("[MIGRATION ERROR] Failed to add columns to %s: %s", table, e)

    # One-time copy: head_shoulders_results/_history -> generic pattern_detection_results/_history,
    # folding Head & Shoulders in as the first pattern_family under the unified Pattern Detection
    # tool. The old tables are left in place as inert historical artifacts; nothing writes to them
    # after this migration ships. INSERT OR IGNORE against the new tables' UNIQUE constraints makes
    # repeat boot-time calls a no-op.
    try:
        cursor.execute("SELECT COUNT(*) FROM head_shoulders_results")
        if cursor.fetchone()[0]:
            logger.info("[MIGRATION] Copying head_shoulders_results into pattern_detection_results...")
            cursor.execute("SELECT * FROM head_shoulders_results")
            for row in [dict(r) for r in cursor.fetchall()]:
                points = [
                    {"label": "L Shoulder", "date": row["l_shoulder_date"], "price": row["l_shoulder_price"]},
                    {"label": "L Armpit", "date": row["l_armpit_date"], "price": row["l_armpit_price"]},
                    {"label": "Head", "date": row["head_date"], "price": row["head_price"]},
                    {"label": "R Armpit", "date": row["r_armpit_date"], "price": row["r_armpit_price"]},
                    {"label": "R Shoulder", "date": row["r_shoulder_date"], "price": row["r_shoulder_price"]},
                ]
                lines = [{
                    "label": "Neckline",
                    "date_from": row["l_armpit_date"], "price_from": row["l_armpit_price"],
                    "date_to": row["r_armpit_date"], "price_to": row["r_armpit_price"],
                    "dash": True,
                }]
                cursor.execute(
                    """INSERT OR IGNORE INTO pattern_detection_results
                       (ticker, pattern_family, pattern_type, phase, points_json, lines_json,
                        breakout_date, breakout_price, measured_target,
                        volume_confirms, rsi_divergence, pattern_r2, prior_trend_pct, scan_ts)
                       VALUES (?, 'head_shoulders', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (row["ticker"], row["pattern_type"], row["phase"],
                     json.dumps(points), json.dumps(lines),
                     row["breakout_date"], row["breakout_price"], row["measured_target"],
                     row["volume_confirms"], row["rsi_divergence"], row["pattern_r2"],
                     row["prior_trend_pct"], row["scan_ts"]),
                )
            conn.commit()
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to copy head_shoulders_results: %s", e)

    try:
        cursor.execute("SELECT COUNT(*) FROM head_shoulders_history")
        if cursor.fetchone()[0]:
            logger.info("[MIGRATION] Copying head_shoulders_history into pattern_detection_history...")
            cursor.execute("SELECT * FROM head_shoulders_history")
            for row in [dict(r) for r in cursor.fetchall()]:
                cursor.execute(
                    """INSERT OR IGNORE INTO pattern_detection_history
                       (ticker, pattern_family, pattern_type, phase, scan_date, scan_ts, close_price,
                        measured_target, volume_confirms, rsi_divergence, pattern_r2, prior_trend_pct,
                        actual_price_14d, actual_date_14d, direction_correct_14d,
                        actual_price_30d, actual_date_30d, direction_correct_30d)
                       VALUES (?, 'head_shoulders', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (row["ticker"], row["pattern_type"], row["phase"], row["scan_date"], row["scan_ts"], row["close_price"],
                     row["measured_target"], row["volume_confirms"], row["rsi_divergence"], row["pattern_r2"], row["prior_trend_pct"],
                     row["actual_price_14d"], row["actual_date_14d"], row["direction_correct_14d"],
                     row["actual_price_30d"], row["actual_date_30d"], row["direction_correct_30d"]),
                )
            conn.commit()
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to copy head_shoulders_history: %s", e)

    # The old fetch ignored its date filter and stored announced auctions with NULL results under
    # un-pooled maturity labels. The table is a pure copy of a public API, so the next Sovereign
    # Debt Auction Monitor run rebuilds it from the catch-up window.
    try:
        cursor.execute("SELECT COUNT(*) FROM treasury_auction_results WHERE bid_to_cover IS NULL")
        if cursor.fetchone()[0]:
            logger.info("[MIGRATION] Clearing treasury_auction_results holding empty placeholder rows...")
            cursor.execute("DELETE FROM treasury_auction_results")
            conn.commit()
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to clear treasury_auction_results: %s", e)

    try:
        cursor.execute(
            "UPDATE market_ticker_registry SET exchange = 'LSE', updated_at = CURRENT_TIMESTAMP "
            "WHERE ticker = 'UK10YG' AND exchange IS NULL"
        )
        if cursor.rowcount:
            logger.info("[MIGRATION] Set the UK10YG registry exchange to LSE...")
            conn.commit()
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to set the UK10YG registry exchange: %s", e)

    try:
        cursor.execute("PRAGMA table_info(mcp_write_log)")
        write_log_columns = cursor.fetchall()
        if any(col['name'] == 'ticker' and col['notnull'] for col in write_log_columns):
            logger.info("[MIGRATION] Rebuilding mcp_write_log with a nullable ticker...")
            names = ", ".join(col['name'] for col in write_log_columns)
            cursor.execute(_MCP_WRITE_LOG_DDL.format(table="mcp_write_log_new"))
            cursor.execute(f"INSERT INTO mcp_write_log_new ({names}) SELECT {names} FROM mcp_write_log")
            cursor.execute("DROP TABLE mcp_write_log")
            cursor.execute("ALTER TABLE mcp_write_log_new RENAME TO mcp_write_log")
            for index_sql in _MCP_WRITE_LOG_INDEXES:
                cursor.execute(index_sql)
            conn.commit()
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to rebuild mcp_write_log: %s", e)

    # Heat Index score/tier are NULL when an input is unavailable; rebuild tables created with NOT NULL on them
    # and clear scores an earlier scan computed from a missing input (it counted that input as zero risk).
    for table, ddl, score_col, tier_col, input_cols in (
        ("portfolio_heat_index", _PORTFOLIO_HEAT_INDEX_DDL, "phi_score", "tier",
         ("var_pct_of_equity", "weighted_correlation", "drawdown_pct")),
        ("ticker_risk_contribution", _TICKER_RISK_CONTRIBUTION_DDL, "risk_score", "risk_tier",
         ("marginal_var_contribution_pct", "max_pairwise_correlation", "stop_distance_pct")),
    ):
        try:
            cursor.execute(f"PRAGMA table_info({table})")
            columns = cursor.fetchall()
            if any(col['name'] == score_col and col['notnull'] for col in columns):
                logger.info("[MIGRATION] Rebuilding %s with a nullable %s/%s...", table, score_col, tier_col)
                names = ", ".join(col['name'] for col in columns)
                cursor.execute(ddl.format(table=f"{table}_new"))
                cursor.execute(f"INSERT INTO {table}_new ({names}) SELECT {names} FROM {table}")
                cursor.execute(f"DROP TABLE {table}")
                cursor.execute(f"ALTER TABLE {table}_new RENAME TO {table}")
            missing_input = " OR ".join(f"{col} IS NULL" for col in input_cols)
            cursor.execute(f"UPDATE {table} SET {score_col} = NULL, {tier_col} = NULL WHERE {score_col} IS NOT NULL AND ({missing_input})")
            if cursor.rowcount:
                logger.info("[MIGRATION] Cleared %d %s score(s) computed with an input missing.", cursor.rowcount, table)
            if table == "portfolio_heat_index":
                for value_col, sub_tier_col in (
                    ("var_pct_of_equity", "var_tier"), ("weighted_correlation", "correlation_tier"), ("drawdown_pct", "drawdown_tier"),
                ):
                    cursor.execute(f"UPDATE {table} SET {sub_tier_col} = NULL WHERE {value_col} IS NULL AND {sub_tier_col} IS NOT NULL")
            conn.commit()
        except Exception as e:
            logger.error("[MIGRATION ERROR] %s nullable score migration failed: %s", table, e)

    # Exchange test symbols stored before the Nasdaq listing sync skipped the Test Issue flag; they can
    # never be fetched, and nothing else removes a universe row that stops qualifying.
    test_symbols = (
        "ATEST", "ATEST-A", "ATEST-C", "CBO", "CBX", "CTEST", "CTEST-E", "CTEST-G", "CTEST-L", "CTEST-O",
        "CTEST-V", "IGZ", "MTEST",
    )
    try:
        removed = 0
        for table in ("market_universe", "stock_signals", "asset_profiles"):
            cursor.execute(f"DELETE FROM {table} WHERE ticker IN ({','.join('?' * len(test_symbols))})", test_symbols)
            removed += cursor.rowcount
        if removed:
            logger.info("[MIGRATION] Removed %d exchange test-symbol row(s) from the universe tables.", removed)
            conn.commit()
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to remove exchange test symbols: %s", e)

    # The quant scan seeds stock_signals from every stored history file, so a surviving file brings the row back.
    files_removed = 0
    for directory, suffix in ((HISTORICAL_DIR, ".parquet"), (FUNDAMENTALS_DIR, ".json")):
        for symbol in test_symbols:
            path = contained_ticker_path(directory, symbol, suffix)
            try:
                if path and os.path.exists(path):
                    os.remove(path)
                    files_removed += 1
            except OSError as e:
                logger.warning("[MIGRATION] Failed to delete %s: %s", path, e)
    if files_removed:
        logger.info("[MIGRATION] Removed %d exchange test-symbol history/fundamentals file(s).", files_removed)

    try:
        cursor.execute("SELECT 1 FROM data_migrations WHERE name = 'macro_calendar_utc_event_times'")
        if cursor.fetchone() is None:
            conn.commit()
            from macro.macro_calendar_engine import correct_eastern_event_times
            corrected = correct_eastern_event_times()
            cursor.execute("INSERT INTO data_migrations (name) VALUES ('macro_calendar_utc_event_times')")
            conn.commit()
            if corrected:
                logger.info("[MIGRATION] Corrected the UTC time of %d stored macro calendar event(s) and cleared their SPY gap.", corrected)
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to correct macro calendar event times: %s", e)

    try:
        cursor.execute("SELECT 1 FROM data_migrations WHERE name = 'macro_calendar_synthetic_rows_removed'")
        if cursor.fetchone() is None:
            conn.commit()
            from macro.macro_calendar_engine import remove_synthetic_seed_rows
            removed = remove_synthetic_seed_rows()
            cursor.execute("INSERT INTO data_migrations (name) VALUES ('macro_calendar_synthetic_rows_removed')")
            conn.commit()
            logger.info("[MIGRATION] Removed %d synthetic macro calendar row(s).", removed)
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to remove the synthetic macro calendar rows: %s", e)

    try:
        cursor.execute("SELECT 1 FROM data_migrations WHERE name = 'macro_calendar_unmeasured_spy_gaps_cleared'")
        if cursor.fetchone() is None:
            conn.commit()
            from macro.macro_calendar_engine import clear_unmeasured_spy_gaps
            cleared = clear_unmeasured_spy_gaps()
            cursor.execute("INSERT INTO data_migrations (name) VALUES ('macro_calendar_unmeasured_spy_gaps_cleared')")
            conn.commit()
            logger.info("[MIGRATION] Cleared %d macro calendar SPY gap(s) stored as 0.0.", cleared)
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to clear the unmeasured macro calendar SPY gaps: %s", e)

    try:
        cursor.execute("SELECT 1 FROM data_migrations WHERE name = 'macro_calendar_usd_actuals_first_print'")
        if cursor.fetchone() is None:
            conn.commit()
            # The BLS reader stored the latest revision for releases filled after release day; the daily run refills
            # these from the FRED vintage published on the release day (the first print).
            cursor.execute(
                "UPDATE macro_calendar SET actual_val = NULL WHERE currency = 'USD' AND event_name IN "
                "('CPI m/m', 'Core CPI m/m', 'CPI y/y', 'Core CPI y/y', 'Unemployment Rate', "
                "'Non-Farm Employment Change', 'Average Hourly Earnings m/m')"
            )
            cleared = cursor.rowcount
            cursor.execute("INSERT INTO data_migrations (name) VALUES ('macro_calendar_usd_actuals_first_print')")
            conn.commit()
            if cleared:
                logger.info("[MIGRATION] Cleared %d USD macro calendar actual(s) for a first-print refill.", cleared)
    except Exception as e:
        conn.rollback()
        logger.error("[MIGRATION ERROR] Failed to clear the USD macro calendar actuals: %s", e)

    try:
        cursor.execute("SELECT 1 FROM data_migrations WHERE name = 'macro_calendar_revised_actuals_cleared'")
        if cursor.fetchone() is None:
            conn.commit()
            # ONS serves only today's figures and an unchanged GDP estimate has no FRED vintage of its own, so releases
            # filled weeks late hold revised or later figures; the daily run refills them, LSE Data's first print first.
            cursor.execute(
                "UPDATE macro_calendar SET actual_val = NULL WHERE (currency = 'GBP' AND event_name IN ('GDP m/m', 'Claimant Count Change')) "
                "OR (currency = 'USD' AND event_name IN ('Advance GDP q/q', 'Prelim GDP q/q', 'Final GDP q/q'))"
            )
            cleared = cursor.rowcount
            cursor.execute("INSERT INTO data_migrations (name) VALUES ('macro_calendar_revised_actuals_cleared')")
            conn.commit()
            if cleared:
                logger.info("[MIGRATION] Cleared %d UK and US macro calendar actual(s) for a first-print refill.", cleared)
    except Exception as e:
        conn.rollback()
        logger.error("[MIGRATION ERROR] Failed to clear the revised macro calendar actuals: %s", e)

    try:
        cursor.execute("SELECT 1 FROM data_migrations WHERE name = 'macro_indicators_future_rows_removed'")
        if cursor.fetchone() is None:
            conn.commit()
            cursor.execute("DELETE FROM macro_indicators WHERE date > ?", (time_engine.now_local().strftime("%Y-%m-%d"),))
            removed = cursor.rowcount
            cursor.execute("INSERT INTO data_migrations (name) VALUES ('macro_indicators_future_rows_removed')")
            conn.commit()
            if removed:
                logger.info("[MIGRATION] Removed %d macro indicator row(s) dated after today by a publication-lag shift.", removed)
    except Exception as e:
        conn.rollback()
        logger.error("[MIGRATION ERROR] Failed to remove the future-dated macro indicator rows: %s", e)

    try:
        cursor.execute("SELECT 1 FROM data_migrations WHERE name = 'stored_bar_artifacts'")
        if cursor.fetchone() is None:
            conn.commit()
            from ops.price_repair_engine import clean_stored_bar_artifacts
            rewritten = clean_stored_bar_artifacts(HISTORICAL_DIR)
            cursor.execute("INSERT INTO data_migrations (name) VALUES ('stored_bar_artifacts')")
            conn.commit()
            if rewritten:
                logger.info("[MIGRATION] Corrected unit flips and listing breaks in %d stored daily-history file(s) and rebuilt their quant_signals rows.", rewritten)
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to correct stored daily-history bars: %s", e)

    try:
        cursor.execute("SELECT 1 FROM data_migrations WHERE name = 'stored_bar_dead_quotes'")
        if cursor.fetchone() is None:
            conn.commit()
            from ops.price_repair_engine import clean_stored_bar_artifacts
            rewritten = clean_stored_bar_artifacts(HISTORICAL_DIR)
            cursor.execute("INSERT INTO data_migrations (name) VALUES ('stored_bar_dead_quotes')")
            conn.commit()
            if rewritten:
                logger.info("[MIGRATION] Dropped dead-quote runs from %d stored daily-history file(s) and rebuilt their quant_signals rows.", rewritten)
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to drop dead-quote runs from stored daily-history bars: %s", e)

    try:
        cursor.execute("SELECT 1 FROM data_migrations WHERE name = 'stored_bar_off_scale'")
        if cursor.fetchone() is None:
            conn.commit()
            from ops.price_repair_engine import clean_stored_bar_artifacts
            rewritten = clean_stored_bar_artifacts(HISTORICAL_DIR)
            cursor.execute("INSERT INTO data_migrations (name) VALUES ('stored_bar_off_scale')")
            conn.commit()
            if rewritten:
                logger.info("[MIGRATION] Dropped off-scale bars from %d stored daily-history file(s) and rebuilt their quant_signals rows.", rewritten)
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to drop off-scale bars from stored daily-history bars: %s", e)

    try:
        cursor.execute("SELECT 1 FROM data_migrations WHERE name = 'stored_bar_off_scale_traded'")
        if cursor.fetchone() is None:
            conn.commit()
            from ops.price_repair_engine import clean_stored_bar_artifacts
            rewritten = clean_stored_bar_artifacts(HISTORICAL_DIR)
            cursor.execute("INSERT INTO data_migrations (name) VALUES ('stored_bar_off_scale_traded')")
            conn.commit()
            if rewritten:
                logger.info("[MIGRATION] Dropped off-scale traded bars from %d stored daily-history file(s) and rebuilt their quant_signals rows.", rewritten)
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to drop off-scale traded bars from stored daily-history bars: %s", e)

    try:
        cursor.execute("SELECT 1 FROM data_migrations WHERE name = 'stored_bar_closed_days'")
        if cursor.fetchone() is None:
            conn.commit()
            from ops.price_repair_engine import clean_stored_bar_artifacts
            rewritten = clean_stored_bar_artifacts(HISTORICAL_DIR)
            cursor.execute("INSERT INTO data_migrations (name) VALUES ('stored_bar_closed_days')")
            conn.commit()
            if rewritten:
                logger.info("[MIGRATION] Dropped bars of days without a session from %d stored daily-history file(s) and rebuilt their quant_signals rows.", rewritten)
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to drop bars of days without a session from stored daily-history bars: %s", e)

    try:
        cursor.execute("SELECT 1 FROM data_migrations WHERE name = 'quant_signals_misdated_rows'")
        if cursor.fetchone() is None:
            conn.commit()
            from ops.price_repair_engine import delete_misdated_quant_rows
            deleted = delete_misdated_quant_rows(HISTORICAL_DIR)
            cursor.execute("INSERT INTO data_migrations (name) VALUES ('quant_signals_misdated_rows')")
            conn.commit()
            if deleted:
                logger.info("[MIGRATION] Deleted %d quant_signals row(s) dated on a day without a session or holding the next session's bar.", deleted)
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to delete the misdated quant_signals rows: %s", e)

    try:
        columns = {row[1] for row in cursor.execute("PRAGMA table_info(account_history_state)")}
        for column, kind in (("problem", "TEXT"), ("failed_nights", "INTEGER NOT NULL DEFAULT 0"), ("ledger_days", "TEXT")):
            if columns and column not in columns:
                cursor.execute(f"ALTER TABLE account_history_state ADD COLUMN {column} {kind}")
        cursor.execute("SELECT 1 FROM data_migrations WHERE name = 'account_history_full_prices'")
        if cursor.fetchone() is None:
            # Past values were built from two years of dividend-adjusted closes; the next nightly snapshot rebuilds them from full histories.
            cursor.execute("""INSERT INTO account_history_state (account_id, rebuild_due) SELECT id, 1 FROM accounts WHERE account_type <> 'House'
                              ON CONFLICT(account_id) DO UPDATE SET rebuild_due = 1""")
            cursor.execute("INSERT INTO data_migrations (name) VALUES ('account_history_full_prices')")
        conn.commit()
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to schedule the rebuild of the accounts' past values: %s", e)

    try:
        cursor.execute("SELECT 1 FROM data_migrations WHERE name = 'position_targets_follow_positions'")
        if cursor.fetchone() is None:
            conn.commit()
            from accounts.accounts_engine import clear_orphaned_position_targets
            clear_orphaned_position_targets()
            cursor.execute("INSERT INTO data_migrations (name) VALUES ('position_targets_follow_positions')")
            conn.commit()
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to clear orphaned Position Targets: %s", e)

    try:
        cursor.execute("SELECT 1 FROM data_migrations WHERE name = 'holding_limit_alert_presence_ledger'")
        if cursor.fetchone() is None:
            from alerts.intraday_orchestrator import restamp_holding_limit_alert_state
            restamped = restamp_holding_limit_alert_state(cursor)
            cursor.execute("INSERT INTO data_migrations (name) VALUES ('holding_limit_alert_presence_ledger')")
            conn.commit()
            if restamped:
                logger.info("[MIGRATION] Stamped %d fired Position Target alert(s) with their target.", restamped)
    except Exception as e:
        conn.rollback()
        logger.error("[MIGRATION ERROR] Failed to stamp fired Position Target alerts with their target: %s", e)

    try:
        cursor.execute("SELECT 1 FROM data_migrations WHERE name = 'crash_moonshot_trigger_kind_fingerprint'")
        if cursor.fetchone() is None:
            from alerts.intraday_orchestrator import restamp_trigger_kind_alert_state
            restamped = restamp_trigger_kind_alert_state(cursor)
            cursor.execute("INSERT INTO data_migrations (name) VALUES ('crash_moonshot_trigger_kind_fingerprint')")
            conn.commit()
            if restamped:
                logger.info("[MIGRATION] Stamped %d fired Crash/Moonshot alert(s) with their trigger kinds.", restamped)
    except Exception as e:
        conn.rollback()
        logger.error("[MIGRATION ERROR] Failed to stamp fired Crash/Moonshot alerts with their trigger kinds: %s", e)

    try:
        cursor.execute("SELECT 1 FROM data_migrations WHERE name = 'price_hmm_history_clean_input'")
        if cursor.fetchone() is None:
            conn.commit()
            cursor.execute("DELETE FROM price_hmm_states")
            cursor.execute(
                "UPDATE market_regimes SET price_hmm_state = NULL, price_hmm_label = NULL, price_hmm_prob = NULL "
                "WHERE price_hmm_state IS NOT NULL OR price_hmm_label IS NOT NULL OR price_hmm_prob IS NOT NULL"
            )
            cleared = cursor.rowcount
            cursor.execute("INSERT INTO data_migrations (name) VALUES ('price_hmm_history_clean_input')")
            conn.commit()
            if cleared:
                logger.info("[MIGRATION] Cleared the Price-Action HMM state of %d market_regimes row(s) fitted on an invalid SPY cache; the next Market Regime (HMM) run refits.", cleared)
    except Exception as e:
        conn.rollback()
        logger.error("[MIGRATION ERROR] Failed to clear the Price-Action HMM history: %s", e)

    try:
        cursor.execute("SELECT 1 FROM data_migrations WHERE name = 'market_stress_history_from_daily_history'")
        if cursor.fetchone() is None:
            conn.commit()
            cursor.execute("DELETE FROM market_stress_states")
            cursor.execute("INSERT INTO data_migrations (name) VALUES ('market_stress_history_from_daily_history')")
            conn.commit()
            logger.info("[MIGRATION] Cleared the market stress history fitted on gapped inputs; the next Market Stress run rewrites it.")
    except Exception as e:
        conn.rollback()
        logger.error("[MIGRATION ERROR] Failed to clear the market stress history: %s", e)

    try:
        cursor.execute("SELECT 1 FROM data_migrations WHERE name = 'quant_signals_scores_from_score_history'")
        if cursor.fetchone() is None:
            conn.commit()
            history_score = "(SELECT sh.score FROM score_history sh WHERE sh.ticker = quant_signals.ticker AND sh.date = quant_signals.date)"
            history_signal = "(SELECT sh.signal FROM score_history sh WHERE sh.ticker = quant_signals.ticker AND sh.date = quant_signals.date)"
            cursor.execute(
                f"UPDATE quant_signals SET composite_score = {history_score}, overall_signal = {history_signal} "
                f"WHERE composite_score IS NOT {history_score} OR overall_signal IS NOT {history_signal}"
            )
            restamped = cursor.rowcount
            cursor.execute("INSERT INTO data_migrations (name) VALUES ('quant_signals_scores_from_score_history')")
            conn.commit()
            logger.info("[MIGRATION] Set the composite score and signal of %d quant_signals row(s) to the score_history values of the same date (NULL where score_history has none).", restamped)
    except Exception as e:
        conn.rollback()
        logger.error("[MIGRATION ERROR] Failed to rebuild the quant_signals scores from score_history: %s", e)

    try:
        cursor.execute("SELECT 1 FROM data_migrations WHERE name = 'market_pulse_unstamped_market_state_cleared'")
        if cursor.fetchone() is None:
            conn.commit()
            cursor.execute("UPDATE market_pulse_cache SET market_state = NULL WHERE market_state IS NOT NULL AND market_state_updated_at IS NULL")
            cleared = cursor.rowcount
            cursor.execute("INSERT INTO data_migrations (name) VALUES ('market_pulse_unstamped_market_state_cleared')")
            conn.commit()
            logger.info("[MIGRATION] Cleared the market_state of %d market_pulse_cache row(s) that carry no market_state_updated_at.", cleared)
    except Exception as e:
        conn.rollback()
        logger.error("[MIGRATION ERROR] Failed to clear the unstamped market_pulse_cache market_state values: %s", e)

    for migration, earlier_label, current_label in (
        ("ml_confidence_relative_label", ">3%", "beat-the-median"),
        ("ml_confidence_market_median_label", "pooled-median", "beat-its-exchange's-median"),
        ("ml_confidence_rank_beta_calibration", "isotonic-calibrated", "exchange-rank Beta-calibrated"),
    ):
        try:
            cursor.execute("SELECT 1 FROM data_migrations WHERE name = ?", (migration,))
            if cursor.fetchone() is None:
                conn.commit()
                cursor.execute(
                    "UPDATE quant_signals SET ml_confidence_score = NULL, ml_scored_at = NULL "
                    "WHERE ml_confidence_score IS NOT NULL OR ml_scored_at IS NOT NULL"
                )
                cleared = cursor.rowcount
                cursor.execute("UPDATE stock_signals SET ml_confidence = NULL WHERE ml_confidence IS NOT NULL")
                cursor.execute("INSERT INTO data_migrations (name) VALUES (?)", (migration,))
                conn.commit()
                if cleared:
                    logger.info("[MIGRATION] Cleared %d ML Confidence score(s) from the earlier %s label; Global Model Training (Walk-Forward) retrains on the %s label.", cleared, earlier_label, current_label)
        except Exception as e:
            conn.rollback()
            logger.error("[MIGRATION ERROR] Failed to clear ML Confidence scores from the earlier %s label: %s", earlier_label, e)

    try:
        cursor.execute("SELECT 1 FROM data_migrations WHERE name = 'alert_referee_retired'")
        if cursor.fetchone() is None:
            conn.commit()
            for table in ("alert_referee_log", "alert_referee_models"):
                cursor.execute(f"DROP TABLE IF EXISTS {table}")
            dropped = 0
            for table in ("trap_phase_history", "pattern_detection_history"):
                existing = {row[1] for row in cursor.execute(f"PRAGMA table_info({table})").fetchall()}
                for column in ("pillar_technical", "pillar_statistical", "pillar_ml", "regime_weighted_score", "confluence_features_ts"):
                    if column in existing:
                        cursor.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
                        dropped += 1
            from ml.model_compatibility_engine import remove_sklearn_artifact
            for model_file in ("alert_referee_trapmonitor.joblib", "alert_referee_confluence.joblib"):
                remove_sklearn_artifact(MODELS_DIR / model_file)
            cursor.execute("INSERT INTO data_migrations (name) VALUES ('alert_referee_retired')")
            conn.commit()
            logger.info("[MIGRATION] Retired the Alert Confidence Referee: dropped its 2 tables, %d history column(s) and its 2 model files.", dropped)
    except Exception as e:
        conn.rollback()
        logger.error("[MIGRATION ERROR] Failed to retire the Alert Confidence Referee: %s", e)

    try:
        stock_signals_columns = [row[1] for row in cursor.execute("PRAGMA table_info(stock_signals)").fetchall()]
        if "peg_ratio" in stock_signals_columns:
            cursor.execute("ALTER TABLE stock_signals DROP COLUMN peg_ratio")
            conn.commit()
            logger.info("[MIGRATION] Dropped the retired Yahoo PEG column stock_signals.peg_ratio.")
    except Exception as e:
        conn.rollback()
        logger.error("[MIGRATION ERROR] Failed to drop stock_signals.peg_ratio: %s", e)

    try:
        bubble_columns = [row[1] for row in cursor.execute("PRAGMA table_info(bubble_radar_metrics)").fetchall()]
        if "peg_ratio" in bubble_columns:
            cursor.execute("ALTER TABLE bubble_radar_metrics DROP COLUMN peg_ratio")
            if "peter_lynch_peg" not in bubble_columns:
                cursor.execute("ALTER TABLE bubble_radar_metrics ADD COLUMN peter_lynch_peg REAL")
            conn.commit()
            logger.info("[MIGRATION] Replaced bubble_radar_metrics.peg_ratio (Yahoo PEG) with peter_lynch_peg; earlier rows keep it empty.")
    except Exception as e:
        conn.rollback()
        logger.error("[MIGRATION ERROR] Failed to replace bubble_radar_metrics.peg_ratio: %s", e)

    try:
        cursor.execute("SELECT 1 FROM data_migrations WHERE name = 'news_articles_feed_text_repaired'")
        if cursor.fetchone() is None:
            conn.commit()
            repaired = 0
            for row in cursor.execute("SELECT id, summary, publisher, url FROM news_articles").fetchall():
                summary = repair_feed_summary(row["summary"]) if row["summary"] else row["summary"]
                publisher = row["publisher"] or publisher_from_url(row["url"])
                if summary != row["summary"] or publisher != row["publisher"]:
                    conn.execute("UPDATE news_articles SET summary = ?, publisher = ? WHERE id = ?", (summary, publisher, row["id"]))
                    repaired += 1
            cursor.execute("INSERT INTO data_migrations (name) VALUES ('news_articles_feed_text_repaired')")
            conn.commit()
            if repaired:
                logger.info("[MIGRATION] Repaired the summary or publisher of %d stored news article(s).", repaired)
    except Exception as e:
        conn.rollback()
        logger.error("[MIGRATION ERROR] Failed to repair stored news article text: %s", e)

    try:
        cursor.execute("SELECT 1 FROM data_migrations WHERE name = 'news_articles_repeated_summary_unscored'")
        if cursor.fetchone() is None:
            from db.helpers import REPEATED_NEWS_SUMMARY_SQL
            from constants import NEWS_REPEATED_SUMMARY_MIN_HEADLINES
            cursor.execute(
                "UPDATE news_articles SET sentiment_score = NULL, sentiment_label = NULL "
                f"WHERE (lower(COALESCE(publisher, '')), summary) IN ({REPEATED_NEWS_SUMMARY_SQL})",
                (NEWS_REPEATED_SUMMARY_MIN_HEADLINES,),
            )
            requeued = cursor.rowcount
            cursor.execute("INSERT INTO data_migrations (name) VALUES ('news_articles_repeated_summary_unscored')")
            conn.commit()
            if requeued:
                logger.info("[MIGRATION] Queued %d stored news article(s) with a repeated publisher summary for headline-only sentiment scoring.", requeued)
    except Exception as e:
        conn.rollback()
        logger.error("[MIGRATION ERROR] Failed to queue repeated-summary news articles for re-scoring: %s", e)

    try:
        cursor.execute("SELECT 1 FROM data_migrations WHERE name = 'news_articles_yahoo_off_topic_removed'")
        if cursor.fetchone() is None:
            from db.helpers import article_summary, get_repeated_news_summaries
            from news.news_feed_engine import mentions_ticker
            repeated = get_repeated_news_summaries(conn)
            rows = cursor.execute(
                "SELECT id, ticker, company_name, headline, summary, publisher FROM news_articles WHERE feed_source = 'yahoo'"
            ).fetchall()
            off_topic = [
                (r["id"],) for r in rows
                if not mentions_ticker(r["ticker"], r["company_name"], r["headline"], article_summary(r["publisher"], r["summary"], repeated))
            ]
            cursor.executemany("DELETE FROM news_articles WHERE id = ?", off_topic)
            cursor.execute("INSERT INTO data_migrations (name) VALUES ('news_articles_yahoo_off_topic_removed')")
            conn.commit()
            logger.info("[MIGRATION] Removed %d stored Yahoo news article(s) that name neither their ticker's symbol nor its company.", len(off_topic))
    except Exception as e:
        conn.rollback()
        logger.error("[MIGRATION ERROR] Failed to remove off-topic Yahoo news articles: %s", e)

    try:
        cursor.execute("SELECT 1 FROM data_migrations WHERE name = 'news_articles_block_pages_cleared'")
        if cursor.fetchone() is None:
            from helpers.outbound_fetch_helpers import is_block_page
            rows = cursor.execute("SELECT id, summary, full_text FROM news_articles WHERE summary LIKE '%Incapsula incident ID%' OR full_text LIKE '%Incapsula incident ID%'").fetchall()
            blocked = [(is_block_page(r["summary"]), is_block_page(r["full_text"]), r["id"]) for r in rows]
            blocked = [b for b in blocked if b[0] or b[1]]
            cursor.executemany(
                "UPDATE news_articles SET summary = CASE WHEN ? THEN NULL ELSE summary END, "
                "full_text = CASE WHEN ? THEN NULL ELSE full_text END, "
                "body_fetched = CASE WHEN ? THEN 0 ELSE body_fetched END, sentiment_score = NULL, sentiment_label = NULL WHERE id = ?",
                [(s_, f_, f_, i) for s_, f_, i in blocked],
            )
            cursor.execute(
                "UPDATE gfetcher_publishers SET policy = 'block_bots', reason = 'bot-protection page instead of the article' "
                "WHERE domain = 'zacks.com' AND policy = 'allow' AND source = 'manual' AND reason = 'full text'"
            )
            cursor.execute("INSERT INTO data_migrations (name) VALUES ('news_articles_block_pages_cleared')")
            conn.commit()
            if blocked:
                logger.info("[MIGRATION] Cleared the bot-protection page stored as text of %d news article(s) and queued them for headline-only sentiment scoring.", len(blocked))
    except Exception as e:
        conn.rollback()
        logger.error("[MIGRATION ERROR] Failed to clear bot-protection pages from news articles: %s", e)

    try:
        cursor.execute("SELECT 1 FROM data_migrations WHERE name = 'trap_history_off_scale_bar_removed'")
        if cursor.fetchone() is None:
            # Both phases were scored on an 18 Dec close of twice the real price, which is out of the stored bars.
            removed = cursor.execute(
                "DELETE FROM trap_phase_history WHERE ticker = 'LCJP.L' AND scan_date IN ('2026-12-22', '2026-12-23') AND ema_distance < -5"
            ).rowcount
            cursor.execute("INSERT INTO data_migrations (name) VALUES ('trap_history_off_scale_bar_removed')")
            conn.commit()
            if removed:
                logger.info("[MIGRATION] Removed %d Market Trap & Recovery Monitor history row(s) scored on an off-scale bar.", removed)
    except Exception as e:
        conn.rollback()
        logger.error("[MIGRATION ERROR] Failed to remove trap history rows scored on an off-scale bar: %s", e)

    try:
        cursor.execute("SELECT 1 FROM data_migrations WHERE name = 'stock_signals_impossible_values_cleared'")
        if cursor.fetchone() is None:
            # A 52-week low of 0 or less is no price, and free cash flow cannot be above operating cash flow. Rows no scan rewrites keep both.
            lows = cursor.execute("UPDATE stock_signals SET fifty_two_week_low = NULL WHERE fifty_two_week_low <= 0").rowcount
            flows = cursor.execute("UPDATE stock_signals SET free_cash_flow = NULL WHERE free_cash_flow > 0 AND free_cash_flow > operating_cash_flow").rowcount
            cursor.execute("INSERT INTO data_migrations (name) VALUES ('stock_signals_impossible_values_cleared')")
            conn.commit()
            if lows or flows:
                logger.info("[MIGRATION] Cleared %d 52-week low(s) of 0 or less and %d free cash flow(s) above the operating cash flow.", lows, flows)
    except Exception as e:
        conn.rollback()
        logger.error("[MIGRATION ERROR] Failed to clear impossible stock_signals values: %s", e)

    try:
        cursor.execute("SELECT 1 FROM data_migrations WHERE name = 'stock_signals_free_cash_flow_estimates_cleared'")
        if cursor.fetchone() is None:
            # Yahoo's freeCashflow estimate is another figure than the statement's free cash flow the next scan stores; a row no scan rewrites would keep it for good.
            cleared = cursor.execute("UPDATE stock_signals SET free_cash_flow = NULL WHERE free_cash_flow IS NOT NULL").rowcount
            cursor.execute("INSERT INTO data_migrations (name) VALUES ('stock_signals_free_cash_flow_estimates_cleared')")
            conn.commit()
            if cleared:
                logger.info("[MIGRATION] Cleared %d free cash flow estimate(s); the next scan stores the cash flow statement's figure.", cleared)
    except Exception as e:
        conn.rollback()
        logger.error("[MIGRATION ERROR] Failed to clear free cash flow estimates: %s", e)

    try:
        cursor.execute("SELECT 1 FROM data_migrations WHERE name = 'insider_yahoo_bought_sold_types'")
        if cursor.fetchone() is None:
            renamed = 0
            for stored, canonical in (("Bought", "Buy"), ("Sold", "Sale")):
                renamed += cursor.execute(
                    "UPDATE OR REPLACE insider_transactions SET txn_type = ? WHERE source = 'yahoo' AND txn_type = ?", (canonical, stored)
                ).rowcount
            cursor.execute("INSERT INTO data_migrations (name) VALUES ('insider_yahoo_bought_sold_types')")
            conn.commit()
            if renamed:
                logger.info("[MIGRATION] Renamed the type of %d stored Yahoo insider trade(s) from Bought or Sold to Buy or Sale.", renamed)
    except Exception as e:
        conn.rollback()
        logger.error("[MIGRATION ERROR] Failed to rename Yahoo insider trade types: %s", e)

    try:
        cursor.execute("SELECT 1 FROM data_migrations WHERE name = 'index_signal_currency_from_profile'")
        if cursor.fetchone() is None:
            # Yahoo sends no currency for some foreign indices, and their rows were stored as USD.
            cursor.execute(
                "UPDATE stock_signals SET currency = (SELECT p.currency FROM asset_profiles p WHERE p.ticker = stock_signals.ticker) "
                "WHERE ticker LIKE '^%' AND EXISTS (SELECT 1 FROM asset_profiles p WHERE p.ticker = stock_signals.ticker "
                "AND p.currency IS NOT NULL AND p.currency <> '' AND p.currency IS NOT stock_signals.currency)"
            )
            corrected = cursor.rowcount
            cursor.execute("INSERT INTO data_migrations (name) VALUES ('index_signal_currency_from_profile')")
            conn.commit()
            if corrected:
                logger.info("[MIGRATION] Took the currency of %d index row(s) from the profile.", corrected)
    except Exception as e:
        conn.rollback()
        logger.error("[MIGRATION ERROR] Failed to correct the currency of index rows: %s", e)

    try:
        cursor.execute("SELECT 1 FROM data_migrations WHERE name = 'macro_models_removed'")
        if cursor.fetchone() is None:
            from macro.regime_engine import recompute_macro_regime_labels
            from ml.model_compatibility_engine import remove_sklearn_artifact
            cursor.execute("UPDATE market_regimes SET ai_hmm_state = NULL WHERE ai_hmm_state IS NOT NULL")
            relabelled = recompute_macro_regime_labels(cursor)
            for model_file in ("macro_hmm.joblib", "macro_rf.joblib", "macro_xgb.joblib"):
                remove_sklearn_artifact(MODELS_DIR / model_file)
            cursor.execute("INSERT INTO data_migrations (name) VALUES ('macro_models_removed')")
            conn.commit()
            if relabelled:
                logger.info("[MIGRATION] Cleared the macro model outputs and recomputed %d Macro Regime label(s).", relabelled)
    except Exception as e:
        conn.rollback()
        logger.error("[MIGRATION ERROR] Failed to clear the macro model outputs: %s", e)

    try:
        cursor.execute("SELECT 1 FROM data_migrations WHERE name = 'earnings_edge_score_cleared'")
        if cursor.fetchone() is None:
            # The straddle and its expiry were never stored, so the implied moves cannot be recalculated.
            cleared = cursor.execute(
                "UPDATE earnings_volatility SET implied_move_pct = NULL, historical_avg_move_pct = NULL, edge_score = NULL, "
                "options_volume = NULL, implied_move_reason = 'pending'"
            ).rowcount
            cursor.execute("DELETE FROM data_provenance WHERE dataset = 'options_chain' AND field IN ('implied_move_pct', 'options_volume')")
            history = cursor.execute("UPDATE earnings_volatility_history SET edge_score = NULL WHERE edge_score IS NOT NULL").rowcount
            cursor.execute("INSERT INTO data_migrations (name) VALUES ('earnings_edge_score_cleared')")
            conn.commit()
            if cleared or history:
                logger.info("[MIGRATION] Cleared the implied moves of %d earnings row(s) and %d stored Earnings Edge Score(s); the next Earnings Volatility Engine run recalculates the implied moves.", cleared, history)
    except Exception as e:
        conn.rollback()
        logger.error("[MIGRATION ERROR] Failed to clear the Earnings Edge Scores: %s", e)

    try:
        cursor.execute("SELECT 1 FROM data_migrations WHERE name = 'quant_score_band_labels'")
        if cursor.fetchone() is None:
            converted = 0
            for table, column in (("score_history", "signal"), ("quant_signals", "overall_signal"), ("stock_signals", "overall_signal")):
                cursor.execute(
                    f"UPDATE {table} SET {column} = CASE {column} WHEN 'STRONG BUY' THEN 'HIGH TECHNICAL SCORE' "
                    "WHEN 'BULLISH / HOLD' THEN 'MODERATE TECHNICAL SCORE' WHEN 'NEUTRAL' THEN 'LOW TECHNICAL SCORE' ELSE 'NEGATIVE TECHNICAL SCORE' END "
                    f"WHERE {column} IN ('STRONG BUY', 'BULLISH / HOLD', 'NEUTRAL', 'BEARISH / CAUTION', 'STRONG SELL', 'TOXIC / AVOID')"
                )
                converted += cursor.rowcount
            cursor.execute("INSERT INTO data_migrations (name) VALUES ('quant_score_band_labels')")
            conn.commit()
            if converted:
                logger.info("[MIGRATION] Converted %d stored score label(s) to the Quant Score Band names.", converted)
    except Exception as e:
        conn.rollback()
        logger.error("[MIGRATION ERROR] Failed to convert the stored score labels: %s", e)

    try:
        cursor.execute("SELECT 1 FROM data_migrations WHERE name = 'anomaly_score_percentiles'")
        if cursor.fetchone() is None:
            conn.commit()
            ranked = _rank_anomaly_scores(cursor)
            cursor.execute("INSERT INTO data_migrations (name) VALUES ('anomaly_score_percentiles')")
            conn.commit()
            logger.info("[MIGRATION] Converted %d stored anomaly score(s) to percentiles of the ticker's earlier days.", ranked)
    except Exception as e:
        conn.rollback()
        logger.error("[MIGRATION ERROR] Failed to convert the anomaly scores: %s", e)

    try:
        cursor.execute("SELECT 1 FROM data_migrations WHERE name = 'market_stress_model_removed'")
        if cursor.fetchone() is None:
            from ml.model_compatibility_engine import remove_sklearn_artifact
            remove_sklearn_artifact(HISTORICAL_DIR / "market_stress_if.joblib")
            cursor.execute("INSERT INTO data_migrations (name) VALUES ('market_stress_model_removed')")
            conn.commit()
    except Exception as e:
        conn.rollback()
        logger.error("[MIGRATION ERROR] Failed to remove the unused market stress model file: %s", e)

    try:
        cursor.execute("SELECT 1 FROM data_migrations WHERE name = 'uk_volatility_own_session_date'")
        if cursor.fetchone() is None:
            stored = [row["date"] for row in cursor.execute(
                "SELECT date FROM market_regimes WHERE ftse_volatility IS NOT NULL OR uk_turbulence IS NOT NULL OR uk_regime_label IS NOT NULL").fetchall()]
            closed = [(day,) for day in stored if not time_engine.exchange_had_session("LSE", date.fromisoformat(day))]
            cursor.executemany("UPDATE market_regimes SET ftse_volatility = NULL, uk_turbulence = NULL, uk_regime_label = NULL WHERE date = ?", closed)
            cursor.execute("INSERT INTO data_migrations (name) VALUES ('uk_volatility_own_session_date')")
            conn.commit()
            if closed:
                logger.info("[MIGRATION] Cleared the UK Market Volatility of %d day(s) on which London was shut; each was a copy of its last session's.", len(closed))
    except Exception as e:
        conn.rollback()
        logger.error("[MIGRATION ERROR] Failed to clear the UK Market Volatility of days without a London session: %s", e)

    try:
        cursor.execute("SELECT 1 FROM data_migrations WHERE name = 'range_outcomes_on_logged_scale'")
        if cursor.fetchone() is None:
            corrected, complete = _rescale_range_outcomes(cursor)
            if complete:
                cursor.execute("INSERT INTO data_migrations (name) VALUES ('range_outcomes_on_logged_scale')")
            conn.commit()
            if corrected:
                logger.info("[MIGRATION] Corrected the outcome of %d price range(s) compared across a split.", corrected)
    except Exception as e:
        conn.rollback()
        logger.error("[MIGRATION ERROR] Failed to correct price range outcomes across a split: %s", e)

    try:
        cursor.execute("SELECT 1 FROM data_migrations WHERE name = 'etf_forecasts_on_session_dates'")
        if cursor.fetchone() is None:
            deleted, marked, complete = _check_etf_forecasts(cursor)
            if complete:
                cursor.execute("INSERT INTO data_migrations (name) VALUES ('etf_forecasts_on_session_dates')")
            conn.commit()
            if deleted or marked:
                logger.info("[MIGRATION] ETF Price Predictor: deleted %d forecast(s) for days without a session and marked %d that started from an older close.", deleted, marked)
    except Exception as e:
        conn.rollback()
        logger.error("[MIGRATION ERROR] Failed to check the stored ETF forecasts: %s", e)

    try:
        from db.helpers import refresh_job_average_duration
        refresh_job_average_duration(cursor)
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to recompute scheduler job average durations: %s", e)

    try:
        conn.commit()
    except Exception as e:
        logger.error("[MIGRATION ERROR] Failed to commit migration changes: %s", e)
        conn.rollback()

    _correct_momentum_history(conn, cursor)
