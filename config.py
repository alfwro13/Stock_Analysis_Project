# config.py
import os
import re
import json
import copy
import ipaddress
import math
import pickle
from pathlib import Path
from dotenv import load_dotenv

from constants import (
    DATA_SOURCE_API_KEY_ENV, YAHOO_COOKIE_ENV, DATA_SOURCE_LIMIT_DEFAULTS, FINVIZ_INSIDER_FEED_DEFAULTS, LIVE_PRICE_STREAM_MODES, DATA_SOURCE_LIMIT_MAX, DATA_SOURCE_LIMIT_RANGES,
    MCP_OAUTH_ACCESS_TOKEN_SECONDS, MCP_PUBLIC_HOST_MAX_CHARS, MCP_REMOTE_CIDRS_MAX, MCP_REPORTS_PER_HOUR_BOUNDS, MCP_REPORTS_PER_HOUR_DEFAULT, MCP_RESEARCH_LIMIT_BOUNDS, MCP_RESEARCH_LIMIT_DEFAULTS, MCP_TALK_MESSAGES_PER_HOUR_BOUNDS, MCP_TALK_MESSAGES_PER_HOUR_DEFAULT, MCP_WRITE_LIMIT_BOUNDS, MCP_WRITE_LIMIT_DEFAULTS,
)

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent

# Auto-provision default dashboard credentials into .env on a fresh install only: an empty
# DASHBOARD_PASSWORD key or a stored hash means a password was already set and must not be reverted.
def _provision_default_credentials():
    from dotenv import set_key
    env_path = BASE_DIR / ".env"
    changed = False
    if not os.environ.get("DASHBOARD_USERNAME"):
        set_key(str(env_path), "DASHBOARD_USERNAME", "admin")
        os.environ["DASHBOARD_USERNAME"] = "admin"
        changed = True
    if not os.environ.get("DASHBOARD_PASSWORD_HASH") and "DASHBOARD_PASSWORD" not in os.environ:
        set_key(str(env_path), "DASHBOARD_PASSWORD", "changeme")
        os.environ["DASHBOARD_PASSWORD"] = "changeme"
        changed = True
    if changed:
        print("[INFO] Default dashboard credentials written to .env. Login: admin / changeme")

_provision_default_credentials()

DATA_DIR = BASE_DIR / "data"

HISTORICAL_DIR = DATA_DIR / "historical"
RECENT_BARS_DIR = DATA_DIR / "recent_bars"
DELISTED_HISTORY_DIR = DATA_DIR / "delisted_history"
INTRADAY_DIR = DATA_DIR / "intraday"
FUNDAMENTALS_DIR = DATA_DIR / "fundamentals"
FORENSIC_DIR = DATA_DIR / "fundamentals" / "quarterly"
LSEDATA_STATEMENTS_DIR = DATA_DIR / "fundamentals" / "lsedata_statements"
ANOMALY_MODELS_DIR = DATA_DIR / "anomaly_models"
BACKTEST_HISTORY_DIR = DATA_DIR / "backtest_history"
SEASONAL_HISTORY_DIR = DATA_DIR / "seasonal_history"
BACKTEST_RUNS_DIR = DATA_DIR / "strategy_backtests"
CANDIDATE_RETURNS_PATH = DATA_DIR / "candidate_returns.parquet"

DB_PATH = DATA_DIR / "analysis.db"
PORTFOLIO_PATH = DATA_DIR / "portfolio.json"
WATCHLIST_PATH = DATA_DIR / "watchlist.json"
SECRETS_PATH = BASE_DIR / "config.json"

HISTORICAL_DIR.mkdir(parents=True, exist_ok=True)
RECENT_BARS_DIR.mkdir(parents=True, exist_ok=True)
DELISTED_HISTORY_DIR.mkdir(parents=True, exist_ok=True)
INTRADAY_DIR.mkdir(parents=True, exist_ok=True)
FUNDAMENTALS_DIR.mkdir(parents=True, exist_ok=True)
FORENSIC_DIR.mkdir(parents=True, exist_ok=True)
LSEDATA_STATEMENTS_DIR.mkdir(parents=True, exist_ok=True)
ANOMALY_MODELS_DIR.mkdir(parents=True, exist_ok=True)
BACKTEST_HISTORY_DIR.mkdir(parents=True, exist_ok=True)
SEASONAL_HISTORY_DIR.mkdir(parents=True, exist_ok=True)
BACKTEST_RUNS_DIR.mkdir(parents=True, exist_ok=True)

PORT = 8090
BASE_CURRENCY = "GBP"

# Keys that must never be written back to config.json — sourced from .env only
SENSITIVE_KEYS: set = {"API_TOKEN", "APP_PASSWORD", "NEXTCLOUD_URL", "BOT_USERNAME", "CONVERSATION_TOKEN", "GHOSTFOLIO_URL", "FRED_API_KEY", *DATA_SOURCE_API_KEY_ENV.values(), *YAHOO_COOKIE_ENV.values()}

# Backward compat: scheduling keys removed in later releases; silently stripped on load.
DEPRECATED_SCHEDULE_KEYS: set = {"UNIVERSE_FUNDAMENTALS", "ALERT_REFEREE_TRAINING", "ALERT_REFEREE_TRAINING_CONFLUENCE"}

INTRADAY_SCAN_FIELDS = ("FREQUENCY", "START_TIME", "END_TIME", "INTERVAL_MINUTES")

# Fields dropped from a still-valid scheduling key (a chained job has no schedule of its own, two alerts of one job share INTRADAY_SCAN).
DEPRECATED_SCHEDULE_FIELDS: dict = {
    "SECTOR_RELATIVE_MOMENTUM": {"DAYS", "TIME"}, "MACRO_ENGINE": {"TRAINING_TIME"},
    "CRASH_ALERTS": set(INTRADAY_SCAN_FIELDS), "MOONSHOT_ALERTS": set(INTRADAY_SCAN_FIELDS),
}

_LOG_ONLY_SOURCES = (
    "ghostfolio_sync_job", "freetrade_sync_job", "index_scraper_job", "fundamentals_profiler_job", "universe_routine_job", "universe_deep_sync_job",
    "overnight_quant_scan_job", "weekend_earnings_vol_scan_job", "ml_backfill_job", "ml_training_job", "ml_inference_job", "anomaly_training_job",
    "xray_risk_cache_job", "sentiment_scan_job", "news_feed_job", "market_sentiment_job", "cb_nlp_alert_job", "earnings_alert_job",
    "insider_alert_job", "macro_calendar_job", "macro_data_job", "intraday_orchestrator_job", "intraday_dip_scan_job", "intraday_dip_reset_lse_job",
    "intraday_dip_reset_nyse_job", "ai_contagion_job", "ai_contagion_alert", "trap_monitor_job", "trap_monitor_alert",
    "etf_predictor_actual_fill_job", "maintenance_job", "system_check_job", "network_fault", "trap_accuracy_fill_job", "bubble_radar_job",
    "forensic_quarterly_fetch_job", "forensic_scores_job", "macro_auction_job_am", "macro_auction_job_pm", "etf_predictor",
    "account_value_snapshot_job", "accounts_csv_import", "backup_job", "backup_status", "account_value_snapshot_status", "system_update_status",
    "ha_refresh_now_status", "treasury_bill_maturity_sweep_job", "treasury_bill_maturity_status", "account_performance_refresh_job",
    "risk_orchestrator_job", "risk_orchestrator_digest_job", "mcp_pairing_window_check_job", "memory_telemetry_job",
    "yahoo_outage_check_job",
)

DEFAULT_CONFIG = {
    "SERVER_URL": "http://localhost",
    "YAHOO_IPV6_ADDRESS": "",
    "YAHOO_USE_IPV4": True,
    "YAHOO_USE_IPV6": False,
    "PORT": 8090,
    "BIND_HOST": "0.0.0.0",
    "CPU_RESERVED_CORES": 1,
    "ALLOWED_HOSTS": ["localhost", "127.0.0.1"],
    "SCRAPER_ALLOWED_HOSTS": [],
    "COOKIE_SECURE": "auto",
    "FRAME_ANCESTORS": [],
    "BASE_CURRENCY": "GBP",
    "PERFORMANCE": {
        "FX_FRESH_SECONDS": 600,
        "FX_MAX_USABLE_SECONDS": 604800,
        "HA_FX_MAX_AGE_SECONDS": 3600,
        "CACHE_REFRESH_RETRY_SECONDS": 60,
    },
    "USER_TIMEZONE": "Europe/London",   # IANA tz string — used for all display formatting
    "HOME_EXCHANGE": "LSE",             # NYSE | LSE | XETRA | TSE — drives default market-window logic
    "IGNORED_TICKERS": ["GBP", "USD", "EUR"],
    "ACCOUNT_CURRENCIES": ["GBP", "GBp", "USD", "EUR"],
    "GHOSTFOLIO_ENABLED": False,
    "MCP_LAN_ENABLED": False,
    "MCP_WRITES_ENABLED": False,
    "MCP_DIP_RADAR_ENABLED": False,
    "MCP_WRITE_LIMITS": dict(MCP_WRITE_LIMIT_DEFAULTS),
    "MCP_REPORTS_PER_HOUR": MCP_REPORTS_PER_HOUR_DEFAULT,
    "MCP_TALK_ENABLED": False,
    "MCP_TALK_MESSAGES_PER_HOUR": MCP_TALK_MESSAGES_PER_HOUR_DEFAULT,
    "MCP_RESEARCH_ENABLED": False,
    "MCP_RESEARCH_LIMITS": dict(MCP_RESEARCH_LIMIT_DEFAULTS),
    "DATA_SOURCES": {source: dict(limits) for source, limits in DATA_SOURCE_LIMIT_DEFAULTS.items()},
    "FINVIZ_INSIDER_FEED": dict(FINVIZ_INSIDER_FEED_DEFAULTS),
    "LIVE_PRICE_STREAM": LIVE_PRICE_STREAM_MODES[0],
    "MCP_DASH_MENU": [
        {"question": "Review my portfolio", "playbook": "review_portfolio"},
        {"question": "What changed since last week?", "playbook": "what_changed"},
        {"question": "What's coming up?", "playbook": "whats_coming_up"},
        {"question": "Should I sell or trim anything?", "playbook": "sell_or_trim"},
        {"question": "What should I buy next?", "playbook": "what-to-buy"},
        {"question": "Any buy ideas from the news?", "playbook": "news_buy_ideas"},
        {"question": "Anything worth watching for a bottom?", "playbook": "watch_for_a_bottom"},
        {"question": "How can I lower my Heat Index?", "playbook": "lower_heat_index"},
        {"question": "Review my policy", "playbook": "policy_review"},
    ],
    "MCP_REMOTE_ENABLED": False,
    "MCP_PUBLIC_HOST": "",
    "MCP_ACCESS_TOKEN_SECONDS": MCP_OAUTH_ACCESS_TOKEN_SECONDS,
    "MCP_ACCESS_TOKEN_BOOST_UNTIL": "",
    "MCP_REMOTE_ALLOWED_CIDRS": ["160.79.104.0/21"],
    "GHOSTFOLIO_ACCOUNTS": {
        "discovered": [],
        "active": []
    },
    "UI_PREFERENCES": {
        "LIVE_PORTFOLIO": True,
        "LIVE_WATCHLIST": True,
        "LIVE_DETAILS": True,
        "REFRESH_RATE": 60,
        "FREETRADE_ONLY_MODE": True,
        "MARKET_PULSE_DYNAMIC": True,
        "MARKET_PULSE_DESKTOP_COUNT": 10,
        "MARKET_PULSE_MOBILE_COUNT": 8,
        "GLOSSARY_LEARN_UNLOCK_ALL": True,
        "GLOSSARY_LEARN_STUDY_ALL": False,
        "SETTINGS_AUTO_COLLAPSE": True,
        "PORTFOLIO_HIDDEN_CORE_COLUMNS": ["trend_50d", "trend_200d", "pl_peg", "stop_loss", "entry_zone", "exit_target", "rsi", "ml_conf", "var_95", "sentiment", "earnings"],
        "PORTFOLIO_SHOWN_OPTIONAL_COLUMNS": ["target_price", "low_target", "high_target"],
        "WATCHLIST_HIDDEN_CORE_COLUMNS": ["target", "trend_50d", "trend_200d", "pl_peg", "stop_loss", "entry_zone", "rsi", "ml_conf", "var_95", "sentiment", "low_target", "high_target", "setup_tags", "earnings"],
        "WATCHLIST_SHOWN_OPTIONAL_COLUMNS": ["trailing_pe", "forward_pe", "price_to_book", "price_to_sales", "free_cash_flow", "roe", "debt_to_equity", "dividend_yield", "beta", "sector", "market_cap", "quality_grade", "dcf_reading", "dcf_verdict"],
        "PORTFOLIO_VIEWS": [
            {
                "name": "Fundamentals & Quality",
                "columns": ["ticker", "company_name", "price", "change", "score", "signal", "trailing_pe", "forward_pe", "price_to_book", "price_to_sales", "roe", "debt_to_equity", "dividend_yield", "free_cash_flow", "beta", "piotroski_f_score", "altman_z_score", "beneish_m_score", "quality_grade", "market_cap", "sector"]
            },
            {
                "name": "Technical Signals",
                "columns": ["ticker", "company_name", "price", "change", "rsi", "macd", "trend_50d", "trend_200d", "sma_200", "atr_pct", "entry_zone", "exit_target", "vp_poc", "kc_z_score", "ml_conf", "var_95", "mom_1m", "mom_3m", "rel_strength_5d", "score", "signal"]
            },
            {
                "name": "Position Targets",
                "columns": ["ticker", "company_name", "price", "change", "target_price", "low_target", "high_target", "stop_loss", "entry_zone", "exit_target", "shares", "position_value", "score", "signal", "setup_tags"]
            },
            {
                "name": "Default View",
                "columns": ["ticker", "company_name", "price", "change", "global_value", "global_pnl", "score", "setup_tags", "signal", "target_price", "low_target", "high_target"]
            },
            {
                "name": "At Risk",
                "columns": ["ticker", "company_name", "price", "change", "global_value", "global_pnl", "score", "setup_tags", "signal", "target_price", "low_target", "high_target"],
                "filter": {
                    "logic": "OR",
                    "conditions": [
                        {"key": "setup_tags", "operator": "contains", "value": "Head & Shoulders", "value2": ""}
                    ]
                }
            }
        ],
        "WATCHLIST_VIEWS": [
            {
                "name": "Fundamentals & Quality",
                "columns": ["ticker", "company_name", "price", "daily_change", "score", "signal", "trailing_pe", "forward_pe", "price_to_book", "price_to_sales", "roe", "debt_to_equity", "dividend_yield", "free_cash_flow", "beta", "piotroski", "altman_z", "beneish_m", "quality_grade", "market_cap", "sector"]
            },
            {
                "name": "Technical Signals",
                "columns": ["ticker", "company_name", "price", "daily_change", "rsi", "macd", "trend_50d", "trend_200d", "sma_200", "atr_pct", "entry_zone", "vp_exit_zone", "vp_poc", "kc_z_score", "ml_conf", "var_95", "mom_1m", "mom_3m", "rel_strength_5d", "score", "signal"]
            },
            {
                "name": "Market ETFs",
                "columns": ["ticker", "company_name", "price", "daily_change", "score", "signal", "trailing_pe", "forward_pe", "price_to_book", "fifty_two_week_low", "fifty_two_week_high", "sector", "quality_grade"],
                "filter": {"logic": "AND", "conditions": [
                    {"key": "ticker", "operator": "contains", "value": "XL", "value2": ""}
                ]}
            },
            {
                "name": "Position Targets",
                "columns": ["ticker", "company_name", "price", "daily_change", "target", "stop_loss", "entry_zone", "score", "low_target", "high_target", "signal", "vp_exit_zone", "position_value", "shares"],
                "filter": {
                    "logic": "OR",
                    "conditions": [
                        {"key": "low_target", "operator": "not_empty", "value": "", "value2": ""},
                        {"key": "high_target", "operator": "not_empty", "value": "", "value2": ""}
                    ]
                }
            }
        ],
        "FONT_SIZE_NAV": 13,
        "FONT_SIZE_TABLE": 12,
        "FONT_SIZE_DT_TABLE": 12,
        "FONT_SIZE_FORM": 12,
        "FONT_SIZE_BTN": 13,
        "FONT_SIZE_SECTION": 14,
        "FONT_SIZE_BODY": 12,
        "FONT_SIZE_H1": 32,
        "FONT_SIZE_H2": 14,
        "FONT_SIZE_H3": 16,
        "FONT_SIZE_BADGE": 11,
        "FONT_SIZE_SECONDARY": 13,
        "FONT_SIZE_METRIC": 22,
        "FONT_SIZE_HERO": 40,
        "WATCHLIST_COLUMN_ORDER": ["ticker", "company_name", "price", "daily_change", "target", "trend_50d", "trend_200d", "pl_peg", "stop_loss", "entry_zone", "rsi", "ml_conf", "var_95", "sentiment", "earnings", "score", "piotroski", "altman_z", "beneish_m", "low_target", "high_target", "setup_tags", "signal", "trailing_pe", "forward_pe", "price_to_book", "price_to_sales", "free_cash_flow", "roe", "debt_to_equity", "profit_margin", "revenue_growth", "current_ratio", "operating_cash_flow", "dividend_yield", "ex_dividend_date", "beta", "short_interest", "institutional_ownership", "yield_correlation", "analyst_rating", "fifty_two_week_low", "fifty_two_week_high", "ma_50_day", "ma_200_day", "sector", "country", "quote_type", "industry", "index_membership", "market_cap", "macd", "macd_signal", "macd_hist", "sma_200", "atr_pct", "cvar_95", "mom_1m", "mom_3m", "mom_6m", "mom_12m_skip1m", "rel_strength_5d", "rel_strength_20d", "hist_vol_20", "week52_pct", "anomaly_score", "vp_poc", "vp_val", "vp_vah", "kc_z_score", "kc_entry_signal", "kc_exit_signal", "price_q10", "price_q90", "volume", "quality_grade", "sector_rel_mom_63", "sector_rel_rank_63", "sector_rel_mom_126", "sector_rel_rank_126", "vp_exit_zone", "xray_beta", "xray_annualized_vol", "earnings_implied_move", "position_value", "shares", "stop_price", "risk_amount", "implied_fcf_cagr", "expectation_gap", "dcf_verdict", "dcf_reading", "implied_revenue_cagr"],
        "PORTFOLIO_COLUMN_ORDER": ["ticker", "company_name", "price", "change", "global_value", "global_pnl", "trend_50d", "trend_200d", "pl_peg", "stop_loss", "entry_zone", "exit_target", "rsi", "ml_conf", "var_95", "sentiment", "earnings", "score", "setup_tags", "signal", "trailing_pe", "forward_pe", "price_to_book", "price_to_sales", "free_cash_flow", "roe", "debt_to_equity", "profit_margin", "revenue_growth", "current_ratio", "operating_cash_flow", "dividend_yield", "ex_dividend_date", "beta", "short_interest", "institutional_ownership", "yield_correlation", "analyst_rating", "fifty_two_week_low", "fifty_two_week_high", "ma_50_day", "ma_200_day", "sector", "country", "quote_type", "industry", "index_membership", "market_cap", "macd", "macd_signal", "macd_hist", "sma_200", "atr_pct", "cvar_95", "mom_1m", "mom_3m", "mom_6m", "mom_12m_skip1m", "rel_strength_5d", "rel_strength_20d", "hist_vol_20", "week52_pct", "anomaly_score", "vp_poc", "vp_val", "vp_vah", "kc_z_score", "kc_entry_signal", "kc_exit_signal", "price_q10", "price_q90", "volume", "implied_fcf_cagr", "expectation_gap", "dcf_verdict", "implied_revenue_cagr", "quality_grade", "heat_index", "sector_rel_mom_63", "sector_rel_rank_63", "sector_rel_mom_126", "sector_rel_rank_126", "target_price", "piotroski_f_score", "altman_z_score", "beneish_m_score", "low_target", "high_target", "xray_beta", "xray_annualized_vol", "earnings_implied_move", "position_value", "shares", "stop_price", "risk_amount"]
    },
    "POSITION_SIZING": {
        "DEFAULT_ACCOUNT": "",
        "RISK_PER_POSITION_PCT": 0.2,
        "STOP_MULTIPLE": 2.0,
        "GAP_PCT": 30.0,
        "PURCHASE_CAP_PCT": 5.0,
        "SHARE_CAP_PCT": 10.0,
        "FUND_CAP_PCT": 20.0,
        "INDEX_FUNDS": []
    },
    "FREETRADE_MAPPINGS": {
        "US_MICS": ["XNAS", "XNYS", "ARCX", "BATS", "PINK"],
        "EXCHANGES": {
            "XLON": {"yf_suffix": ".L", "ui_name": "LSE"},
            "MUTUAL_FUND_EXCHANGE": {"yf_suffix": ".L", "ui_name": "UK Mutual Fund"}
        }
    },
    "SCHEDULING": {
        "SYNC_INDICES": {
            "ENABLED": True,
            "INDICES": ["SP500", "FTSE100"],
            "DAYS": ["fri"],
            "TIME": "21:00"
        },
        "PROFILER_ENGINE": {
            "ENABLED": True,
            "DAYS": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"],
            "TIME": "14:00",
            "BATCH_SIZE": 500
        },
        "UNIVERSE_DEEP_SYNC": {
            "ENABLED": True,
            "DAYS": ["sun"],
            "TIME": "23:00"
        },
        "GHOSTFOLIO_SYNC": {
            "ENABLED": False,
            "FREQUENCY": "mon-fri",
            "INTERVAL_HOURS": 0,
            "TIME": "06:00"
        },
        "QUANT_ANALYSIS": {
            "ENABLED": True,
            "FREQUENCY": "mon-fri",
            "INTERVAL_HOURS": 0,
            "TIME": "21:20"
        },
        "SENTIMENT_ENGINE": {
            "ENABLED": True,
            "FREQUENCY": "mon-fri",
            "START_TIME": "08:00",  # USER_TIMEZONE — covers LSE open
            "END_TIME": "18:00",  # USER_TIMEZONE
            "INTERVAL_HOURS": 5,
            "MAX_NEWS_AGE_DAYS": 3
        },
        "CRASH_ALERTS": {
            "ENABLED": True,
            "FLASH_CRASH_THRESHOLD": 3.0
        },
        "MOONSHOT_ALERTS": {
            "ENABLED": True
        },
        # The one schedule of the Crash & Moonshot Alerts job, which also checks Position Targets and ATR stops, so it has no off switch.
        "INTRADAY_SCAN": {
            "FREQUENCY": "mon-fri",
            "START_TIME": "08:16",  # USER_TIMEZONE — covers LSE open
            "END_TIME": "21:00",  # USER_TIMEZONE — covers NYSE close
            "INTERVAL_MINUTES": 10
        },
        "MAINTENANCE": {
            "ENABLED": True,
            "DAY_OF_WEEK": "sun",
            "TIME": "07:00",
            "DAYS_TO_KEEP_FILES": 60
        },
        "ACCOUNT_VALUE_SNAPSHOT": {
            "ENABLED": True,
            "TIME": "01:30"
        },
        "FREETRADE_SYNC": {
            "ENABLED": True,
            "FREQUENCY": "mon-fri",
            "TIME": "09:00",
            "ENRICH_ENABLED": True,
            "BATCH_SIZE": 300
        },
        "MACRO_ENGINE": {
            "ENABLED": True,
            "INITIALIZED": False,
            "CALENDAR_TIME": "04:00",
            "CALENDAR_SUNDAY_TIME": "23:00",
            "DATA_DAY": "sun",
            "DATA_TIME": "19:00",
            "ACTUALS_ENABLED": True,
            "ACTUALS_AM_TIME": "09:15",
            "ACTUALS_PM_TIME": "11:00"
        },
        "CB_NLP_ALERT": {
            "ENABLED": True,
            "FREQUENCY": "mon-fri",
            "START_TIME": "12:00",
            "END_TIME": "21:00",
            "INTERVAL_MINUTES": 30
        },
        "ML_BACKFILL": {
            "ENABLED": True,
            "DAYS": ["fri"],
            "TIME": "23:50"
        },
        "ML_TRAINING": {
            "ENABLED": True,
            "DAYS": ["sun"],
            "TIME": "04:00"
        },
        "ML_INFERENCE": {
            "ENABLED": True,
            "DAYS": ["mon", "tue", "wed", "thu", "fri"],
            "TIME": "01:40"
        },
        "SYSTEM_CHECK": {
            "ENABLED": True,
            "DAYS": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"],
            "TIME": "06:00"
        },
        "AI_CONTAGION": {
            "ENABLED": True,
            "FREQUENCY": "mon-fri",
            "START_TIME": "09:23",
            "END_TIME": "21:00",
            "INTERVAL_MINUTES": 20
        },
        "NEWS_FEED": {
            "ENABLED": True,
            "FREQUENCY": "*",
            "INTERVAL_HOURS": 1,
            "START_TIME": "06:00",
            "END_TIME": "21:30",
            "MAX_PER_TICKER": 5,
            "MAX_AGE_DAYS": 7
        },
        "GFETCHER": {
            "ENABLED": True,
            "FREQUENCY": "mon-fri",
            "START_TIME": "05:00",
            "END_TIME": "22:00",
            "INTERVAL_MINUTES": 30,
            "SCOPES": ["portfolio", "watchlist", "indexes"],
            "MAX_TICKERS_PER_RUN": 25,
            "TICKERS_PER_CALL": 10,
            "MAX_REQUESTS_PER_DAY": 2000,
            "GOOGLE_DELAY_SECONDS": 3,
            "FETCH_FULL_TEXT": True,
            "MAX_PER_TICKER": 10,
            "MAX_AGE_DAYS": 7
        },
        "FINVIZ_NEWS": {
            "ENABLED": True,
            "FREQUENCY": "mon-fri",
            "START_TIME": "07:00",
            "END_TIME": "21:00",
            "INTERVAL_HOURS": 1
        },
        "TRAP_MONITORS": {
            "ENABLED": True,
            "BULL_TRAP": True,
            "BEAR_TRAP": True,
            "CAPITULATION": True,
            "WYCKOFF": True,
            "MONITOR_PORTFOLIO": True,
            "MONITOR_WATCHLIST": True,
            "FREQUENCY": "mon-fri",
            "START_TIME": "08:00",
            "END_TIME": "19:00",
            "INTERVAL_MINUTES": 30
        },
        "BUBBLE_RADAR": {
            "ENABLED": True,
            "DAYS": ["mon", "tue", "wed", "thu", "fri"],
            "TIME": "23:00",
            "WATCH_THRESHOLD": 70,
            "FLAG_THRESHOLD": 85
        },
        "RISK_ORCHESTRATOR": {
            "ENABLED": True,
            "DAYS": ["mon", "tue", "wed", "thu", "fri"],
            "TIME": "23:10",
            "WEIGHTS": {"VAR": 0.4, "CORRELATION": 0.3, "DRAWDOWN": 0.3},
            "THRESHOLDS": {
                "PHI_YELLOW": 40, "PHI_RED": 75,
                "VAR_PCT_YELLOW": 2.0, "VAR_PCT_RED": 4.0, "VAR_PCT_INDEX_RED": 3.0,
                "WEIGHTED_CORR_YELLOW": 0.5, "WEIGHTED_CORR_RED": 0.75,
                "PORTFOLIO_DRAWDOWN_PCT_YELLOW": 10.0, "PORTFOLIO_DRAWDOWN_PCT_RED": 20.0,
                "MAX_CORR_YELLOW": 0.5, "MAX_CORR_RED": 0.75,
                "DRAWDOWN_PCT_YELLOW": 5.0, "DRAWDOWN_PCT_RED": 10.0
            }
        },
        "RISK_ORCHESTRATOR_DIGEST": {
            "ENABLED": True,
            "DAYS": ["mon", "tue", "wed", "thu", "fri"],
            "TIME": "23:20"
        },
        "XRAY_RISK_CACHE": {
            "DAYS": ["mon", "tue", "wed", "thu", "fri"],
            "TIME": "23:05"
        },
        "SECTOR_RELATIVE_MOMENTUM": {
            "ENABLED": True
        },
        "PATTERN_DETECTION": {
            "ENABLED": True,
            "MONITOR_PORTFOLIO": True,
            "MONITOR_WATCHLIST": True,
            "DAYS": ["mon", "tue", "wed", "thu", "fri"],
            "TIME": "01:35",
            "HEAD_SHOULDERS": {
                "REGULAR_ENABLED": True,
                "INVERSE_ENABLED": True
            },
            "DOUBLE_TOP_BOTTOM": {
                "TOP_ENABLED": True,
                "BOTTOM_ENABLED": True
            },
            "FLAG": {
                "BULL_ENABLED": True,
                "BEAR_ENABLED": True
            },
            "TRIANGLE": {
                "ASCENDING_ENABLED": True,
                "DESCENDING_ENABLED": True,
                "BULLISH_ENABLED": True,
                "BEARISH_ENABLED": True
            },
            "VOLATILITY_SQUEEZE": {
                "BULLISH_ENABLED": True,
                "BEARISH_ENABLED": True
            },
            "NARROW_RANGE": {
                "NR4_ENABLED": True,
                "NR7_ENABLED": True,
                "BULLISH_ENABLED": True,
                "BEARISH_ENABLED": True
            },
            "PARABOLIC_STRETCH": {
                "OVERBOUGHT_ENABLED": True,
                "OVERSOLD_ENABLED": True
            },
            "MOMENTUM_DIVERGENCE": {
                "BULLISH_ENABLED": True,
                "BEARISH_ENABLED": True
            },
            "CANDLESTICK_TRIGGER": {
                "ENGULFING_ENABLED": True,
                "PIN_BAR_ENABLED": True,
                "BULLISH_ENABLED": True,
                "BEARISH_ENABLED": True
            },
            "WEDGE": {"RISING_ENABLED": True, "FALLING_ENABLED": True},
            "PENNANT": {"BULL_ENABLED": True, "BEAR_ENABLED": True}
        },
        "FORENSIC_QUARTERLY_FETCH": {
            "ENABLED": True,
            "DAY_OF_MONTH": 1,
            "TIME": "06:00"
        },
        "FORENSIC_SCORES": {
            "ENABLED": True,
            "DAY_OF_MONTH": 1,
            "TIME": "07:00"
        },
        "SECTOR_PERFORMANCE": {
            "ENABLED": True,
            "INTERVAL_MINUTES": 60
        },
        "SEASONALITY": {
            "ENABLED": True,
            "DAYS": ["sun"],
            "TIME": "07:30"
        },
        "DATA_SOURCE_COLLECTOR": {
            "ENABLED": True,
            "TIME": "23:25"
        },
        "DATA_SOURCE_CHECK": {
            "ENABLED": True,
            "TIME": "23:55",
            "AFTER_COLLECTOR": True
        },
        "WEEKLY_US_FUNDAMENTALS": {
            "ENABLED": True,
            "DAYS": ["sat"],
            "TIME": "17:00"
        },
        "BACKUP": {
            "ENABLED": True,
            "LOCATION": "local",
            "LOCAL_PATH": "backups",
            "NFS_SERVER": "",
            "NFS_PATH": "",
            "INCLUDE_DATA": True,
            "INCLUDE_MODELS": True,
            "INCLUDE_DATABASE": True,
            "DAYS": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"],
            "TIME": "06:30",
            "RETENTION_COUNT": 14
        },
        "QUANT_ENGINE": {"DAYS": ["mon", "tue", "wed", "thu", "fri"], "TIME": "01:00"},
        "EARNINGS_ENGINE": {"DAYS": ["sat"], "TIME": "10:00"},
        "UNIVERSE_ENGINE": {"ENABLED": True, "DAYS": ["sat"], "TIME": "00:10"},
        "MACRO_AUCTIONS": {"ENABLED": True, "AM_TIME": "18:15", "PM_TIME": "20:30"},
        "PAIRS_SPREAD_MONITOR": {
            "ENABLED": True,
            "DAYS": ["mon", "tue", "wed", "thu", "fri"],
            "TIME": "23:00",
            "CORRELATION_THRESHOLD": 0.7,
            "ZSCORE_THRESHOLD": 2.0
        }
    },
    "REPORTS_DEFAULTS": {
        "MR_MAX_RSI": 30,
        "DIV_MIN_YIELD": 2.0,
        "DIV_MIN_SCORE": 50
    },
    "NOTIFICATIONS": {
        "MARKET_SENTIMENT": {
            "ENABLED": True,
            "TIME": "09:30",
            "FREQUENCY": "mon-fri"
        },
        "EARNINGS_ALERTS": {
            "ENABLED": True,
            "TIME": "09:10",
            "DAYS_AHEAD": 7,
            "ALERT_TYPE": "daily"
        },
        "INSIDER_TRADING": {
            "ENABLED_PORTFOLIO": True,
            "ENABLED_WATCHLIST": True,
            "TIME": "09:20",
            "FREQUENCY": "mon-fri",
            "MIN_VALUE": 50000,
            "DAYS_BACK": 7
        },
        "ANALYST_ACTIONS": {
            "ENABLED_PORTFOLIO": True,
            "ENABLED_WATCHLIST": True,
            "TIME": "09:10",
            "FREQUENCY": "mon-fri",
            "DAYS_BACK": 7
        },
        "CRASH_ALERTS": {
            "DROP_PERCENT": 5.0,
            "DROP_DAYS": 3,
            "SMA_LENGTH": 10,
            "SMA_GAP_PERCENT": 2.0,
            "COOLDOWN_MINUTES": 120,
            "RETRIGGER_PERCENT": 2.0,
            "REARM_PERCENT": 3.0,
            "FLASH_CRASH_THRESHOLD": 3.0
        },
        "MOONSHOT_ALERTS": {
            "SPIKE_PERCENT": 5.0,
            "SPIKE_DAYS": 3,
            "SMA_LENGTH": 10,
            "SMA_GAP_PERCENT": 3.0,
            "COOLDOWN_MINUTES": 120,
            "RETRIGGER_PERCENT": 2.0,
            "REARM_PERCENT": 3.0
        },
        "MACRO_ALERTS": {
            "COOLDOWN_MINUTES": 120,
            "RETRIGGER_PERCENT": 2.0,
            "REARM_PERCENT": 3.0
        },
        "ANOMALY_ALERTS": {
            "ENABLED": True,
            "TIME": "23:50",
            "MIN_PERCENTILE": 0.98,
            "COOLDOWN_MINUTES": 120
        },
        "RSS_FEED": {
            "ENABLED": True
        },
        "AI_CONTAGION": {
            "ENABLED": True,
            "LEADER_THRESHOLD_PCT": 4.0,
            "ETF_CONFIRMATION_THRESHOLD_PCT": 1.0,
            "VOLUME_SPIKE_MULTIPLIER": 1.8,
            "BELLWETHER_TICKERS": ["NVDA", "AMD", "MSFT", "META", "GOOGL", "AAPL", "AVGO", "MU"],
            "ETF_BASKET": ["SMH", "SOXX", "QQQ"],
            "MAX_ALERTS_PER_DAY": 1,
            "COOLDOWN_MINUTES": 60,
            "RETRIGGER_PERCENT": 1.5,
            "REARM_PERCENT": 2.5
        },
        "TRAP_MONITOR_ALERTS": {
            "COOLDOWN_MINUTES": 120,
            "RETRIGGER_PERCENT": 3.0,
            "REARM_PERCENT": 5.0,
            "BULL_TRAP_VOLUME_RATIO": 0.75,
            "BEAR_TRAP_VOLUME_RATIO": 1.20,
            "CAPITULATION_VOL_ZSCORE": 3.0,
            "WYCKOFF_BB_SQUEEZE_PCT": 2.0,
            "PROXY_TICKERS": ["NVDA", "AMD", "MSFT", "META", "GOOGL", "AAPL", "AVGO", "MU", "AMZN"]
        },
        "RISK_ORCHESTRATOR_ALERTS": {
            "ENABLED": True,
            "COOLDOWN_MINUTES": 120,
            "RETRIGGER_PERCENT": 5.0,
            "REARM_PERCENT": 10.0
        },
        "PATTERN_DETECTION_ALERTS": {
            "COOLDOWN_MINUTES": 120,
            "RETRIGGER_PERCENT": 3.0,
            "REARM_PERCENT": 5.0,
            "HEAD_SHOULDERS": {
                "PRIOR_TREND_MIN_PCT": 8.0,
                "VOLUME_CONFIRM_MULTIPLIER": 1.5
            },
            "DOUBLE_TOP_BOTTOM": {
                "PRIOR_TREND_MIN_PCT": 8.0,
                "VOLUME_CONFIRM_MULTIPLIER": 1.5,
                "BALANCE_TOLERANCE_PCT": 3.0,
                "MIN_SEPARATION_PCT": 3.0
            },
            "FLAG": {
                "SIGMA_MULTIPLIER": 1.5,
                "FLAGPOLE_LOOKBACK_DAYS": 10,
                "SIGMA_WINDOW_DAYS": 20,
                "MIN_CONSOLIDATION_DAYS": 7,
                "MAX_CONSOLIDATION_DAYS": 15,
                "MAX_CHANNEL_SLOPE_PCT": 0.75,
                "PARALLEL_TOLERANCE_PCT": 0.15
            },
            "TRIANGLE": {
                "WINDOW_DAYS": 40,
                "FLAT_SLOPE_EPSILON_PCT": 0.15,
                "MIN_SLOPE_PCT": 0.15
            },
            "VOLATILITY_SQUEEZE": {
                "WINDOW_DAYS": 20,
                "NUM_STD": 2.0,
                "KC_MULTIPLIER": 1.5,
                "MIN_SQUEEZE_DAYS": 6,
                "BREAKOUT_LOOKAHEAD_DAYS": 5,
                "VOLUME_CONFIRM_MULTIPLIER": 1.5
            },
            "NARROW_RANGE": {
                "BREAKOUT_LOOKAHEAD_DAYS": 5,
                "VOLUME_CONFIRM_MULTIPLIER": 1.5
            },
            "PARABOLIC_STRETCH": {
                "SMA_WINDOW": 200,
                "Z_WINDOW_DAYS": 252,
                "Z_THRESHOLD": 3.0,
                "CONFIRM_Z_THRESHOLD": 2.0,
                "BREAKOUT_LOOKAHEAD_DAYS": 10,
                "VOLUME_CONFIRM_MULTIPLIER": 1.5
            },
            "MOMENTUM_DIVERGENCE": {
                "MIN_PRICE_CHANGE_PCT": 1.0,
                "MIN_RSI_GAP": 3.0,
                "VOLUME_CONFIRM_MULTIPLIER": 1.5
            },
            "CANDLESTICK_TRIGGER": {
                "RSI_OVERSOLD": 30.0,
                "RSI_OVERBOUGHT": 70.0,
                "BB_WINDOW_DAYS": 20,
                "BB_NUM_STD": 2.0,
                "WICK_MULTIPLIER": 2.0,
                "OPPOSITE_WICK_MAX_PCT": 0.2,
                "VOLUME_CONFIRM_MULTIPLIER": 1.5
            },
            "WEDGE": {"WINDOW_DAYS": 40, "MIN_SLOPE_PCT": 0.15, "MIN_CONVERGENCE_DIFF_PCT": 0.1},
            "PENNANT": {
                "SIGMA_MULTIPLIER": 1.5,
                "FLAGPOLE_LOOKBACK_DAYS": 10,
                "SIGMA_WINDOW_DAYS": 20,
                "MIN_CONSOLIDATION_DAYS": 5,
                "MAX_CONSOLIDATION_DAYS": 12,
                "MIN_SLOPE_PCT": 0.15
            }
        },
        "MARKET_STRESS_ALERTS": {
            "COOLDOWN_MINUTES": 1440
        },
        "PAIRS_SPREAD_MONITOR_ALERTS": {"ENABLED": False, "COOLDOWN_MINUTES": 120, "RETRIGGER_PERCENT": 15.0, "REARM_PERCENT": 50.0}
    },
    "NOTIFICATION_ROUTING": {
        **{source: {"log_file": True, "in_app": False, "nextcloud_talk": False} for source in _LOG_ONLY_SOURCES},
        "quant_analysis_job": {"log_file": False, "in_app": False, "nextcloud_talk": False},
        "hmm_regime_alert": {"log_file": True, "in_app": True, "nextcloud_talk": True},
        "market_stress_alert": {"log_file": True, "in_app": True, "nextcloud_talk": True},
        "cb_nlp_alert": {"log_file": True, "in_app": True, "nextcloud_talk": True},
        "earnings_alert": {"log_file": True, "in_app": False, "nextcloud_talk": True},
        "insider_alert": {"log_file": True, "in_app": False, "nextcloud_talk": True},
        "crash_alert": {"log_file": True, "in_app": True, "nextcloud_talk": False},
        "anomaly_alert": {"log_file": True, "in_app": True, "nextcloud_talk": False},
        "dip_radar_alert": {"log_file": True, "in_app": True, "nextcloud_talk": True},
        "bubble_radar_alert": {"log_file": True, "in_app": True, "nextcloud_talk": True},
        "forensic_alert": {"log_file": True, "in_app": True, "nextcloud_talk": False},
        "treasury_auction_alert": {"log_file": True, "in_app": False, "nextcloud_talk": True},
        "account_autotopup_status": {"log_file": True, "in_app": False, "nextcloud_talk": True},
        "stale_price_alert": {"log_file": True, "in_app": False, "nextcloud_talk": True},
        "yahoo_intraday_gap_alert": {"log_file": True, "in_app": False, "nextcloud_talk": True},
        "yahoo_history_gap_alert": {"log_file": True, "in_app": False, "nextcloud_talk": True},
        "risk_orchestrator_correlation_spike": {"log_file": True, "in_app": True, "nextcloud_talk": False},
        "risk_orchestrator_digest": {"log_file": True, "in_app": True, "nextcloud_talk": False},
        "risk_orchestrator_stop_breach": {"log_file": True, "in_app": True, "nextcloud_talk": False},
    },
    "XRAY_TARGETS": {
        "market_development": {
            "Developed Markets": {"min": 80.0, "max": 95.0},
            "Emerging Markets":  {"min": 5.0,  "max": 20.0}
        },
        "regional_clusters": {
            "North America":    {"min": 55.0, "max": 75.0},
            "Europe":           {"min": 12.0, "max": 22.0},
            "Japan":            {"min": 3.0,  "max": 8.0},
            "Asia-Pacific":     {"min": 2.0,  "max": 8.0},
            "Emerging Markets": {"min": 5.0,  "max": 18.0}
        },
        "country_concentration": {
            "United States":  {"min": None, "max": 70.0},
            "China":          {"min": None, "max": 15.0},
            "Japan":          {"min": None, "max": 10.0},
            "United Kingdom": {"min": None, "max": 10.0}
        },
        "sector_targets": {
            "Technology":             {"min": None, "max": 35.0},
            "Financials":             {"min": None, "max": 25.0},
            "Healthcare":             {"min": None, "max": 20.0},
            "Consumer Cyclical":      {"min": None, "max": 20.0},
            "Industrials":            {"min": None, "max": 20.0},
            "Communication Services": {"min": None, "max": 15.0},
            "Consumer Staples":       {"min": None, "max": 15.0},
            "Energy":                 {"min": None, "max": 10.0},
            "Materials":              {"min": None, "max": 10.0},
            "Utilities":              {"min": None, "max": 8.0},
            "Real Estate":            {"min": None, "max": 8.0}
        },
        "asset_class_targets": {
            "ETF":          {"min": 40.0, "max": None},
            "Equity":       {"min": None, "max": 40.0},
            "Fixed Income": {"min": None, "max": 30.0},
            "Commodity":    {"min": None, "max": 10.0}
        },
        "concentration_targets": {
            "max_single_position_pct": 15.0,
            "top5_weight_max_pct": 50.0,
            "top10_weight_max_pct": 70.0,
            "hhi_max": 0.15
        },
        "risk_metric_targets": {
            "portfolio_beta_min": 0.6,
            "portfolio_beta_max": 1.4,
            "annualized_vol_max_pct": 20.0,
            "max_drawdown_max_pct": 30.0,
            "avg_correlation_max": 0.75
        },
        "income_targets": {
            "dividend_yield_min_pct": 1.5
        }
    },
    "REGIME_TARGETS": {
        "Late Cycle":  {"equities": [50.0, 65.0], "bonds": [20.0, 35.0], "commodities": [5.0, 15.0], "cash": [5.0, 15.0]},
        "Stagflation": {"equities": [30.0, 45.0], "bonds": [10.0, 25.0], "commodities": [15.0, 25.0], "cash": [15.0, 25.0]}
    },
    "FILE_LOGGING": {
        "ENABLED": True,
        "LEVEL": "INFO",
        "DAYS_TO_KEEP": 10,
        "ARCHIVE": True,
        "LOG_DIR": "logs"
    }
}

XRAY_BAND_NAMES_MAX = 100
XRAY_BAND_NAME_MAX_CHARS = 64


def _check_number(path: str, value, low=None, high=None, nullable=False) -> None:
    if value is None and nullable:
        return
    ok = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    if ok and low is not None and value < low:
        ok = False
    if ok and high is not None and value > high:
        ok = False
    if not ok:
        bounds = f" between {low} and {high}" if low is not None and high is not None else ""
        raise ValueError(f"{path} must be a number{bounds}" + (" or empty" if nullable else ""))


def validate_xray_targets(value) -> dict:
    """Shape check for the Settings XRAY_TARGETS block; the allowed sections and threshold keys come from DEFAULT_CONFIG."""
    defaults = DEFAULT_CONFIG["XRAY_TARGETS"]
    if not isinstance(value, dict):
        raise ValueError("XRAY_TARGETS must be an object")
    for section, body in value.items():
        if section not in defaults:
            raise ValueError(f"Unknown XRAY_TARGETS section: {str(section)[:64]!r}")
        if not isinstance(body, dict):
            raise ValueError(f"XRAY_TARGETS.{section} must be an object")
        if all(isinstance(v, dict) for v in defaults[section].values()):
            if len(body) > XRAY_BAND_NAMES_MAX:
                raise ValueError(f"XRAY_TARGETS.{section} has more than {XRAY_BAND_NAMES_MAX} entries")
            for name, band in body.items():
                if not isinstance(name, str) or not 0 < len(name) <= XRAY_BAND_NAME_MAX_CHARS:
                    raise ValueError(f"XRAY_TARGETS.{section} entry names must be 1-{XRAY_BAND_NAME_MAX_CHARS} characters")
                if not isinstance(band, dict) or set(band) - {"min", "max"}:
                    raise ValueError(f"XRAY_TARGETS.{section}.{name} must be an object with min and max")
                for bound, number in band.items():
                    _check_number(f"XRAY_TARGETS.{section}.{name}.{bound}", number, 0, 100, nullable=True)
        else:
            for key, number in body.items():
                if key not in defaults[section]:
                    raise ValueError(f"Unknown XRAY_TARGETS.{section} key: {str(key)[:64]!r}")
                if key == "hhi_max":
                    low, high = 0, 1
                elif key.endswith("_pct"):
                    low, high = 0, 100
                else:
                    low = high = None
                _check_number(f"XRAY_TARGETS.{section}.{key}", number, low, high, nullable=True)
    return value


_HOST_LABEL = re.compile(r"[a-z0-9]([a-z0-9\-]*[a-z0-9])?")


def validate_mcp_public_host(value) -> str:
    """The one spelling of MCP_PUBLIC_HOST (lower case, no port, no trailing dot) that the guard and the trusted-host list both compare."""
    if not isinstance(value, str):
        raise ValueError("MCP_PUBLIC_HOST must be a host name")
    host = value.strip().lower().rstrip(".")
    if len(host) > MCP_PUBLIC_HOST_MAX_CHARS:
        raise ValueError(f"MCP_PUBLIC_HOST must be at most {MCP_PUBLIC_HOST_MAX_CHARS} characters")
    if host and not all(_HOST_LABEL.fullmatch(label) for label in host.split(".")):
        raise ValueError("MCP_PUBLIC_HOST must be a plain host name (no scheme, port, path or wildcard)")
    return host


def validate_mcp_write_limits(values) -> dict:
    if not isinstance(values, dict) or set(values) != set(MCP_WRITE_LIMIT_DEFAULTS):
        raise ValueError("MCP_WRITE_LIMITS must hold exactly " + ", ".join(MCP_WRITE_LIMIT_DEFAULTS))
    for key, (low, high) in MCP_WRITE_LIMIT_BOUNDS.items():
        value = values[key]
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            raise ValueError(f"{key} must be a whole number from {low} to {high}")
    if values["adds_per_day"] > values["changes_per_day"]:
        raise ValueError("adds_per_day cannot exceed changes_per_day")
    return dict(values)


def validate_mcp_research_limits(values) -> dict:
    if not isinstance(values, dict) or set(values) != set(MCP_RESEARCH_LIMIT_DEFAULTS):
        raise ValueError("MCP_RESEARCH_LIMITS must hold exactly " + ", ".join(MCP_RESEARCH_LIMIT_DEFAULTS))
    for key, (low, high) in MCP_RESEARCH_LIMIT_BOUNDS.items():
        value = values[key]
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            raise ValueError(f"{key} must be a whole number from {low} to {high}")
    if not values["tickers_per_call"] <= values["tickers_per_hour"] <= values["tickers_per_day"]:
        raise ValueError("tickers_per_call cannot exceed tickers_per_hour, which cannot exceed tickers_per_day")
    return dict(values)


def validate_data_sources(values) -> dict:
    """Every source in DATA_SOURCE_LIMIT_DEFAULTS with exactly its keys: `enabled` a bool, each limit a whole number within DATA_SOURCE_LIMIT_RANGES, else from 0 (no limit) to DATA_SOURCE_LIMIT_MAX."""
    if not isinstance(values, dict) or set(values) != set(DATA_SOURCE_LIMIT_DEFAULTS):
        raise ValueError("DATA_SOURCES must hold exactly " + ", ".join(DATA_SOURCE_LIMIT_DEFAULTS))
    for source, defaults in DATA_SOURCE_LIMIT_DEFAULTS.items():
        limits = values[source]
        if not isinstance(limits, dict) or set(limits) != set(defaults):
            raise ValueError(f"DATA_SOURCES.{source} must hold exactly " + ", ".join(defaults))
        if not isinstance(limits["enabled"], bool):
            raise ValueError(f"DATA_SOURCES.{source}.enabled must be true or false")
        for key in defaults:
            value = limits[key]
            if key == "enabled":
                continue
            lowest, highest = DATA_SOURCE_LIMIT_RANGES.get(source, {}).get(key, (0, DATA_SOURCE_LIMIT_MAX))
            if isinstance(value, bool) or not isinstance(value, int) or not lowest <= value <= highest:
                raise ValueError(f"DATA_SOURCES.{source}.{key} must be a whole number from {lowest} to {highest}")
    return {source: dict(values[source]) for source in DATA_SOURCE_LIMIT_DEFAULTS}


def validate_finviz_insider_feed(values) -> dict:
    """Exactly the FINVIZ_INSIDER_FEED_DEFAULTS keys, each a bool."""
    if not isinstance(values, dict) or set(values) != set(FINVIZ_INSIDER_FEED_DEFAULTS):
        raise ValueError("FINVIZ_INSIDER_FEED must hold exactly " + ", ".join(FINVIZ_INSIDER_FEED_DEFAULTS))
    for key, value in values.items():
        if not isinstance(value, bool):
            raise ValueError(f"FINVIZ_INSIDER_FEED.{key} must be true or false")
    return {key: values[key] for key in FINVIZ_INSIDER_FEED_DEFAULTS}


def validate_live_price_stream(value) -> str:
    if value not in LIVE_PRICE_STREAM_MODES:
        raise ValueError("LIVE_PRICE_STREAM must be one of " + ", ".join(LIVE_PRICE_STREAM_MODES))
    return value


def _validate_per_hour(name: str, value, bounds) -> int:
    low, high = bounds
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f"{name} must be a whole number from {low} to {high}")
    return value


def validate_mcp_reports_per_hour(value) -> int:
    return _validate_per_hour("MCP_REPORTS_PER_HOUR", value, MCP_REPORTS_PER_HOUR_BOUNDS)


def validate_mcp_talk_messages_per_hour(value) -> int:
    return _validate_per_hour("MCP_TALK_MESSAGES_PER_HOUR", value, MCP_TALK_MESSAGES_PER_HOUR_BOUNDS)


def mcp_public_host_overlaps_allowed_hosts(public_host, allowed_hosts) -> bool:
    """True when the public MCP host is a name the dashboard is served on; wildcard entries do not count, only a named host is a self-lockout."""
    if not isinstance(public_host, str) or not public_host:
        return False
    served = {"localhost", "127.0.0.1"}
    served.update(h.strip().lower().rstrip(".") for h in allowed_hosts or [] if "*" not in h)
    return public_host.strip().lower().rstrip(".") in served


def validate_mcp_remote_cidrs(value) -> list:
    if not isinstance(value, list) or not value:
        raise ValueError("MCP_REMOTE_ALLOWED_CIDRS must list at least one network; turn MCP_REMOTE_ENABLED off to close remote access")
    if len(value) > MCP_REMOTE_CIDRS_MAX:
        raise ValueError(f"MCP_REMOTE_ALLOWED_CIDRS may list at most {MCP_REMOTE_CIDRS_MAX} networks")
    networks = []
    for entry in value:
        try:
            networks.append(str(ipaddress.ip_network(entry.strip(), strict=True)))
        except (AttributeError, ValueError):
            raise ValueError("MCP_REMOTE_ALLOWED_CIDRS entries must be networks such as 160.79.104.0/21") from None
    return networks


def _open_private(path):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    return os.fdopen(fd, 'w')


_config_cache = None


def _config_signature():
    try:
        state = SECRETS_PATH.stat()
    except OSError:
        return None
    return (str(SECRETS_PATH), state.st_ino, state.st_size, state.st_mtime_ns)


def _clear_config_cache() -> None:
    global _config_cache
    _config_cache = None


def load_config() -> dict:
    # The signature is taken before the read, so a file replaced in between can only leave an entry that the next call re-reads.
    signature = _config_signature()
    cached = _config_cache
    if signature is not None and cached is not None and cached[0] == signature:
        return pickle.loads(cached[1])
    return _read_config(signature)


def _seed_intraday_scan(saved: dict) -> dict:
    """The shared schedule for a config.json that still holds one per alert: the one the job ran on (Crash, or Moonshot when only that was on)."""
    crash = saved.get("CRASH_ALERTS") or {}
    moonshot = saved.get("MOONSHOT_ALERTS") or {}
    source = moonshot if not crash.get("ENABLED", True) and moonshot.get("ENABLED", True) else crash
    # "09:30"/"16:00" are old defaults, Eastern Time stored as if it were local.
    legacy = {("START_TIME", "09:30"): "08:00", ("END_TIME", "16:00"): "21:00"}
    return {k: legacy.get((k, source[k]), source[k]) for k in INTRADAY_SCAN_FIELDS if source.get(k) not in (None, "")}


_RETIRED_COLUMN_KEYS = {"pillar_confluence", "regime_weighted_score", "buy_recommendation", "earnings_edge_score", "quant_shortlist_member", "quant_shortlist_rank"}


_RENAMED_SCORE_LABELS = {  # a saved view filter compares its text with the label in the table
    "strong buy": "HIGH TECHNICAL SCORE", "bullish / hold": "MODERATE TECHNICAL SCORE", "neutral": "LOW TECHNICAL SCORE",
    "bearish / caution": "NEGATIVE TECHNICAL SCORE", "strong sell": "NEGATIVE TECHNICAL SCORE", "toxic / avoid": "NEGATIVE TECHNICAL SCORE",
}


def _drop_retired_settings(config: dict) -> None:
    """Removes settings and table column keys nothing reads and renames the score labels in saved filters, so the next save does not write the old ones back."""
    config.pop("META_SCORING", None)
    # Any saved value can have any type: a raise here would replace the whole saved config with the defaults.
    schedules = config.get("SCHEDULING")
    if isinstance(schedules, dict):
        schedules.pop("STABLE_SHORTLIST", None)
    sizing = config.get("POSITION_SIZING")
    if isinstance(sizing, dict):
        for key in ("MIN_RISK_REWARD", "ACCOUNT_VALUE", "RISK_PCT"):
            sizing.pop(key, None)
    notifications = config.get("NOTIFICATIONS")
    anomaly = notifications.get("ANOMALY_ALERTS") if isinstance(notifications, dict) else None
    if isinstance(anomaly, dict):
        for key in ("THRESHOLD", "RETRIGGER_PERCENT", "REARM_PERCENT"):
            anomaly.pop(key, None)

    def retired(key):
        return isinstance(key, str) and key in _RETIRED_COLUMN_KEYS

    def kept(keys):
        return [key for key in keys if not retired(key)] if isinstance(keys, list) else keys

    preferences = config.get("UI_PREFERENCES")
    if not isinstance(preferences, dict):
        return
    for page in ("PORTFOLIO", "WATCHLIST"):
        for name in (f"{page}_COLUMN_ORDER", f"{page}_HIDDEN_CORE_COLUMNS", f"{page}_SHOWN_OPTIONAL_COLUMNS"):
            if name in preferences:
                preferences[name] = kept(preferences[name])
        views = preferences.get(f"{page}_VIEWS")
        for view in views if isinstance(views, list) else []:
            if not isinstance(view, dict):
                continue
            for name in ("columns", "column_order"):
                if name in view:
                    view[name] = kept(view[name])
            saved_filter = view.get("filter")
            if isinstance(saved_filter, dict) and isinstance(saved_filter.get("conditions"), list):
                saved_filter["conditions"] = [
                    condition for condition in saved_filter["conditions"]
                    if not isinstance(condition, dict) or not retired(condition.get("key"))
                ]
                for condition in saved_filter["conditions"]:
                    if isinstance(condition, dict) and condition.get("key") == "signal":
                        value = condition.get("value")
                        condition["value"] = _RENAMED_SCORE_LABELS.get(str(value).strip().lower(), value)


def _fill_blank_times(config: dict) -> dict:
    """Gives an empty time its default, so every reader and the Settings page see the time the job runs at."""
    for section in ("SCHEDULING", "NOTIFICATIONS"):
        for name, block in config[section].items():
            defaults = DEFAULT_CONFIG[section].get(name)
            if not isinstance(block, dict) or not isinstance(defaults, dict):
                continue
            for field, value in block.items():
                if (field == "TIME" or field.endswith("_TIME")) and value in (None, "") and field in defaults:
                    block[field] = defaults[field]
    return config


def _read_config(signature) -> dict:
    global _config_cache
    if not SECRETS_PATH.exists():
        print("[INFO] config.json not found. Generating default template...")
        with _open_private(SECRETS_PATH) as f:
            json.dump(DEFAULT_CONFIG, f, indent=4)
        return copy.deepcopy(DEFAULT_CONFIG)

    try:
        with open(SECRETS_PATH, 'r') as f:
            data = json.load(f)
            
            # Use Deep Copy so we don't mutate the global defaults dictionary
            merged_config = copy.deepcopy(DEFAULT_CONFIG)
            saved_schedules = data.get("SCHEDULING")
            if isinstance(saved_schedules, dict) and "INTRADAY_SCAN" not in saved_schedules:
                saved_schedules["INTRADAY_SCAN"] = _seed_intraday_scan(saved_schedules)
            for key, val in data.items():
                if key in ["NOTIFICATIONS", "SCHEDULING", "GHOSTFOLIO_ACCOUNTS", "UI_PREFERENCES", "FREETRADE_MAPPINGS", "POSITION_SIZING", "XRAY_TARGETS", "REGIME_TARGETS", "FILE_LOGGING", "REPORTS_DEFAULTS", "NOTIFICATION_ROUTING", "PERFORMANCE", "DATA_SOURCES", "FINVIZ_INSIDER_FEED"] and isinstance(val, dict):
                    for sub_key, sub_val in val.items():
                        # Silently drop keys removed in later releases (backward compat).
                        if key == "SCHEDULING" and sub_key in DEPRECATED_SCHEDULE_KEYS:
                            continue
                        if key == "REGIME_TARGETS" and sub_key not in merged_config[key]:
                            continue
                        if key == "SCHEDULING" and sub_key in DEPRECATED_SCHEDULE_FIELDS and isinstance(sub_val, dict):
                            sub_val = {k: v for k, v in sub_val.items() if k not in DEPRECATED_SCHEDULE_FIELDS[sub_key]}
                        if sub_key in merged_config[key]:
                            if isinstance(sub_val, dict) and isinstance(merged_config[key][sub_key], dict):
                                merged_config[key][sub_key].update(sub_val)
                            else:
                                merged_config[key][sub_key] = sub_val
                        else:
                            merged_config[key][sub_key] = sub_val
                else:
                    merged_config[key] = val

            # One-time migration: HEAD_SHOULDERS folded into the unified PATTERN_DETECTION tool
            # (see AGENTS.md's Pattern Detection registry rule). Preserves the operator's existing
            # schedule/toggle values rather than silently resetting them to defaults.
            _old_sched = merged_config.get("SCHEDULING", {}).pop("HEAD_SHOULDERS", None)
            if _old_sched:
                pd_sched = merged_config["SCHEDULING"].setdefault("PATTERN_DETECTION", {})
                for _k in ("ENABLED", "MONITOR_PORTFOLIO", "MONITOR_WATCHLIST", "DAYS", "TIME"):
                    if _k in _old_sched:
                        pd_sched[_k] = _old_sched[_k]
                hs_family = pd_sched.setdefault("HEAD_SHOULDERS", {})
                if "REGULAR_ENABLED" in _old_sched:
                    hs_family["REGULAR_ENABLED"] = _old_sched["REGULAR_ENABLED"]
                if "INVERSE_ENABLED" in _old_sched:
                    hs_family["INVERSE_ENABLED"] = _old_sched["INVERSE_ENABLED"]

            _old_alerts = merged_config.get("NOTIFICATIONS", {}).pop("HEAD_SHOULDERS_ALERTS", None)
            if _old_alerts:
                pd_alerts = merged_config["NOTIFICATIONS"].setdefault("PATTERN_DETECTION_ALERTS", {})
                for _k in ("COOLDOWN_MINUTES", "RETRIGGER_PERCENT", "REARM_PERCENT"):
                    if _k in _old_alerts:
                        pd_alerts[_k] = _old_alerts[_k]
                hs_alerts = pd_alerts.setdefault("HEAD_SHOULDERS", {})
                for _k in ("PRIOR_TREND_MIN_PCT", "VOLUME_CONFIRM_MULTIPLIER"):
                    if _k in _old_alerts:
                        hs_alerts[_k] = _old_alerts[_k]

            # MCP_SERVER_ENABLED was the master switch for /mcp and the public host. Remote access stays closed
            # when the master was off, so an install that had the master off and MCP_REMOTE_ENABLED on does not open the public host.
            if "MCP_SERVER_ENABLED" in merged_config:
                legacy_master = bool(merged_config.pop("MCP_SERVER_ENABLED"))
                if "MCP_LAN_ENABLED" not in data:
                    merged_config["MCP_LAN_ENABLED"] = legacy_master
                if not legacy_master:
                    merged_config["MCP_REMOTE_ENABLED"] = False

            _drop_retired_settings(merged_config)
            _fill_blank_times(merged_config)

            performance = merged_config["PERFORMANCE"]
            invalid = [
                key for key in DEFAULT_CONFIG["PERFORMANCE"]
                if isinstance(performance[key], bool) or not isinstance(performance[key], (int, float))
                or not 0 <= performance[key] < float("inf")
            ]
            if invalid or performance["FX_MAX_USABLE_SECONDS"] < performance["FX_FRESH_SECONDS"]:
                print(f"[WARNING] Invalid PERFORMANCE settings in config.json ({', '.join(invalid) or 'FX_MAX_USABLE_SECONDS below FX_FRESH_SECONDS'}). Using PERFORMANCE defaults only.")
                merged_config["PERFORMANCE"] = copy.deepcopy(DEFAULT_CONFIG["PERFORMANCE"])
            try:
                stored_limits = merged_config["MCP_WRITE_LIMITS"]
                if isinstance(stored_limits, dict):
                    # Keys from retired limits are dropped so the saved daily caps still validate.
                    stored_limits = {**MCP_WRITE_LIMIT_DEFAULTS, **{key: value for key, value in stored_limits.items() if key in MCP_WRITE_LIMIT_DEFAULTS}}
                merged_config["MCP_WRITE_LIMITS"] = validate_mcp_write_limits(stored_limits)
            except ValueError as e:
                print(f"[WARNING] Invalid MCP_WRITE_LIMITS in config.json ({e}). Using the default write limits.")
                merged_config["MCP_WRITE_LIMITS"] = dict(MCP_WRITE_LIMIT_DEFAULTS)
            try:
                merged_config["MCP_REPORTS_PER_HOUR"] = validate_mcp_reports_per_hour(merged_config["MCP_REPORTS_PER_HOUR"])
            except ValueError as e:
                print(f"[WARNING] Invalid MCP_REPORTS_PER_HOUR in config.json ({e}). Using the default report limit.")
                merged_config["MCP_REPORTS_PER_HOUR"] = MCP_REPORTS_PER_HOUR_DEFAULT
            try:
                merged_config["MCP_TALK_MESSAGES_PER_HOUR"] = validate_mcp_talk_messages_per_hour(merged_config["MCP_TALK_MESSAGES_PER_HOUR"])
            except ValueError as e:
                print(f"[WARNING] Invalid MCP_TALK_MESSAGES_PER_HOUR in config.json ({e}). Using the default Talk message limit.")
                merged_config["MCP_TALK_MESSAGES_PER_HOUR"] = MCP_TALK_MESSAGES_PER_HOUR_DEFAULT
            try:
                stored_research = merged_config["MCP_RESEARCH_LIMITS"]
                if isinstance(stored_research, dict):
                    stored_research = {**MCP_RESEARCH_LIMIT_DEFAULTS, **{key: value for key, value in stored_research.items() if key in MCP_RESEARCH_LIMIT_DEFAULTS}}
                merged_config["MCP_RESEARCH_LIMITS"] = validate_mcp_research_limits(stored_research)
            except ValueError as e:
                print(f"[WARNING] Invalid MCP_RESEARCH_LIMITS in config.json ({e}). Using the default research limits.")
                merged_config["MCP_RESEARCH_LIMITS"] = dict(MCP_RESEARCH_LIMIT_DEFAULTS)
            try:
                # Sources no longer offered are dropped so the remaining ones still validate.
                stored_sources = {source: limits for source, limits in merged_config["DATA_SOURCES"].items() if source in DATA_SOURCE_LIMIT_DEFAULTS}
                merged_config["DATA_SOURCES"] = validate_data_sources(stored_sources)
            except ValueError as e:
                print(f"[WARNING] Invalid DATA_SOURCES in config.json ({e}). Using the default data source settings.")
                merged_config["DATA_SOURCES"] = copy.deepcopy(DEFAULT_CONFIG["DATA_SOURCES"])
            try:
                merged_config["FINVIZ_INSIDER_FEED"] = validate_finviz_insider_feed(merged_config["FINVIZ_INSIDER_FEED"])
            except ValueError as e:
                print(f"[WARNING] Invalid FINVIZ_INSIDER_FEED in config.json ({e}). Using the default insider feed settings.")
                merged_config["FINVIZ_INSIDER_FEED"] = dict(FINVIZ_INSIDER_FEED_DEFAULTS)
            try:
                merged_config["LIVE_PRICE_STREAM"] = validate_live_price_stream(merged_config["LIVE_PRICE_STREAM"])
            except ValueError as e:
                print(f"[WARNING] Invalid LIVE_PRICE_STREAM in config.json ({e}). Using on demand.")
                merged_config["LIVE_PRICE_STREAM"] = LIVE_PRICE_STREAM_MODES[0]
            if signature is not None:
                _config_cache = (signature, pickle.dumps(merged_config, pickle.HIGHEST_PROTOCOL))
            return merged_config
    except Exception as e:
        print(f"[ERROR] Failed to read config.json: {e}. Using defaults.")
        return copy.deepcopy(DEFAULT_CONFIG)

current_config = load_config()

# Sensitive values: env vars take precedence over anything in config.json
SERVER_URL = current_config.get("SERVER_URL", "http://localhost")
GHOSTFOLIO_URL = os.environ.get("GHOSTFOLIO_URL") or current_config.get("GHOSTFOLIO_URL", "")
GHOSTFOLIO_TOKEN = os.environ.get("GHOSTFOLIO_TOKEN") or current_config.get("API_TOKEN", "")
FRED_API_KEY = os.environ.get("FRED_API_KEY") or current_config.get("FRED_API_KEY", "")
NEXTCLOUD_URL = os.environ.get("NEXTCLOUD_URL") or current_config.get("NEXTCLOUD_URL", "")
BOT_USERNAME = os.environ.get("NEXTCLOUD_BOT_USERNAME") or current_config.get("BOT_USERNAME", "")
APP_PASSWORD = os.environ.get("NEXTCLOUD_APP_PASSWORD") or current_config.get("APP_PASSWORD", "")
CONVERSATION_TOKEN = os.environ.get("NEXTCLOUD_CONVERSATION_TOKEN") or current_config.get("CONVERSATION_TOKEN", "")
APP_SECRET_KEY = os.environ.get("APP_SECRET_KEY", "")

YAHOO_IPV6_ADDRESS = current_config.get("YAHOO_IPV6_ADDRESS", "")
GHOSTFOLIO_ACCOUNTS = current_config.get("GHOSTFOLIO_ACCOUNTS", {"discovered": [], "active": []})
PORT = current_config.get("PORT", 8090)
BIND_HOST = current_config.get("BIND_HOST", DEFAULT_CONFIG["BIND_HOST"])
ALLOWED_HOSTS = current_config.get("ALLOWED_HOSTS", DEFAULT_CONFIG["ALLOWED_HOSTS"])
try:
    MCP_PUBLIC_HOST = validate_mcp_public_host(current_config.get("MCP_PUBLIC_HOST", ""))
except ValueError:
    print("[WARNING] MCP_PUBLIC_HOST in config.json is not a plain host name; remote MCP access stays closed.")
    MCP_PUBLIC_HOST = ""
COOKIE_SECURE = current_config.get("COOKIE_SECURE", DEFAULT_CONFIG["COOKIE_SECURE"])
FRAME_ANCESTORS = current_config.get("FRAME_ANCESTORS", DEFAULT_CONFIG["FRAME_ANCESTORS"])
BASE_CURRENCY = current_config.get("BASE_CURRENCY", "GBP")
USER_TIMEZONE = current_config.get("USER_TIMEZONE", "Europe/London")
HOME_EXCHANGE  = current_config.get("HOME_EXCHANGE", "LSE")
IGNORED_TICKERS = current_config.get("IGNORED_TICKERS", [])
ACCOUNT_CURRENCIES = current_config.get("ACCOUNT_CURRENCIES", DEFAULT_CONFIG["ACCOUNT_CURRENCIES"])
UI_PREFERENCES = current_config.get("UI_PREFERENCES", {})
NOTIFICATIONS = current_config.get("NOTIFICATIONS", {})
SCHEDULING = current_config.get("SCHEDULING", {})
REPORTS_DEFAULTS = current_config.get("REPORTS_DEFAULTS", DEFAULT_CONFIG["REPORTS_DEFAULTS"])


def merged_settings(new_data: dict) -> dict:
    """The configuration as it will be stored once `new_data` is saved, without the sensitive keys, which live in .env."""
    def deep_merge(d, u):
        for k, v in u.items():
            if k in d and isinstance(d[k], dict) and isinstance(v, dict):
                deep_merge(d[k], v)
            else:
                d[k] = v
        return d

    current = {k: v for k, v in load_config().items() if k not in SENSITIVE_KEYS}
    return _fill_blank_times(deep_merge(current, {k: v for k, v in new_data.items() if k not in SENSITIVE_KEYS}))


def update_config_atomic(new_data: dict) -> None:
    tmp_path = SECRETS_PATH.with_suffix('.tmp')
    try:
        merged = merged_settings(new_data)

        with _open_private(tmp_path) as f:
            json.dump(merged, f, indent=4)
            f.flush()
            os.fsync(f.fileno())

        os.replace(tmp_path, SECRETS_PATH)
        _clear_config_cache()

    except Exception as e:
        print(f"[ERROR] Atomic config write failed: {e}")
        if tmp_path.exists():
            tmp_path.unlink()