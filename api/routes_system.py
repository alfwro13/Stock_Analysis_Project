import asyncio
import json
import logging
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Any, List, Literal, Optional

import time_engine
from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field, StringConstraints, field_validator

from api.deps import FiniteModel, job_busy_response, limiter, reject_non_finite, require_step_up, restore_busy_response, _error_500
from ops import dependency_update
from ops.backup_engine import check_local_backup_path, check_nfs_path, check_nfs_server

from config import (
    BASE_DIR, DATA_DIR, DB_PATH, FUNDAMENTALS_DIR, HISTORICAL_DIR,
    INTRADAY_DIR, PORTFOLIO_PATH, WATCHLIST_PATH, load_config,
    mcp_public_host_overlaps_allowed_hosts, merged_settings, update_config_atomic, validate_mcp_public_host, validate_mcp_remote_cidrs, validate_data_sources, validate_finviz_insider_feed,
    validate_xray_targets,
)
from constants import (
    ACCOUNT_SCOPE_MAX_CHARS, CPU_RESERVED_CORES_MAX,
    DATA_SOURCE_CHECK_FILTER_MAX_CHARS, DEPENDENCY_INSTALL_RESUME_RETRIES, DEPENDENCY_INSTALL_TIMEOUT_SECONDS, GFETCHER_MAX_DELAY_SECONDS, GFETCHER_MAX_PER_TICKER,
    GFETCHER_MAX_REQUESTS_PER_DAY, GFETCHER_MAX_TICKERS_PER_CALL, GFETCHER_MAX_TICKERS_PER_RUN, GFETCHER_MIN_DELAY_SECONDS,
    LIVE_PRICE_STREAM_MODES, MARKET_PULSE_MAX_TICKERS, POSITION_SIZING_GROUP_MAX_CHARS, POSITION_SIZING_INDEX_FUNDS_MAX, RESTART_WAIT_MAX_SEC, RESTART_WAIT_POLL_SEC, TICKER_SEARCH_MAX_CHARS, TIMELINE_OVERRIDES_MAX_CHARS,
)
from db.database import get_connection, get_nextcloud_talk_today, get_ticker_registry, get_ticker_registry_row, upsert_ticker_registry_row, soft_delete_ticker_registry_row
from accounts.ghostfolio_sync import purge_ghostfolio_files
from log_config import configure_file_logging as _configure_file_logging, resolve_log_dir
from markets.live_price_stream import STREAM
from markets.market_pulse import get_cached_pulse_from_db, proxy_tickers_needing_refresh, registry_tickers_needing_refresh, reload_ticker_registry
from markets.market_pulse_write import fetch_and_save_pulse
from markets.market_session_helpers import is_exchange_open
from markets import markets_engine
import memory_helpers
from notifications.notification_engine import notify, validate_routing_map
from scheduling.scheduler_engine import (
    build_schedule_timeline, build_workflow_graph, detect_workflow_conflicts, get_all_job_last_runs,
    get_job_run_history, timeline_days, timeline_window_start, job_label, reload_scheduler, run_xray_risk_cache_job, window_schedule_problem,
    CONFIG_KEY_TO_JOB, _resolve_manifest,
)
from scheduling.schedule_resolver import resolve_schedule_conflicts
from news.sentiment_engine import run_nextcloud_alert
from alerts.earnings_engine import run_earnings_alert
from alerts.insider_engine import run_insider_alert
from alerts.analyst_engine import run_analyst_alert
from tools.network_engine import GLOBAL_IPV6_STATUS, network_routing
from utils import INVALID_TICKER_MESSAGE, TICKER_FORMAT_RULE, check_requirements_drift, git_head, is_valid_ticker, normalize_ticker, pip_install_command, requirements_lock_path, running_commit
from data_sources.yahoo_engine import yahoo_engine
from curl_cffi import requests as cffi_requests

logger = logging.getLogger(__name__)

system_router = APIRouter()


# --- SHARED PYDANTIC SCHEMAS (also used by other sub-routers / main api/routes.py) ---

class PulseRequest(BaseModel):
    tickers: Optional[List[Annotated[str, Field(max_length=TICKER_SEARCH_MAX_CHARS)]]] = Field(default=[], max_length=MARKET_PULSE_MAX_TICKERS)
    period_anchors: bool = False

class TickerRegistryBody(BaseModel):
    ticker: Optional[str] = None
    display_name: str
    region: str
    asset_type: str
    exchange: Optional[str] = None
    currency: str = "USD"
    future_ticker: Optional[str] = None
    future_display_name: Optional[str] = None
    invert_color: bool = False
    is_pulse_tile: bool = False
    pulse_sort_order: int = 0
    is_pulse_mobile: bool = True
    sort_order: int = 0
    context_blurb: Optional[str] = None

class IPv6TestRequest(BaseModel):
    ipv6_address: str

class GhostfolioAccountsConfig(FiniteModel):
    discovered: Optional[List[Any]] = None
    active: Optional[List[str]] = None

    _finite_discovered = field_validator("discovered")(reject_non_finite)

class UIPreferencesConfig(FiniteModel):
    LIVE_PORTFOLIO: Optional[bool] = None
    LIVE_WATCHLIST: Optional[bool] = None
    LIVE_DETAILS: Optional[bool] = None
    REFRESH_RATE: Optional[int] = None
    FREETRADE_ONLY_MODE: Optional[bool] = None
    MARKET_PULSE_DYNAMIC: Optional[bool] = None
    MARKET_PULSE_DESKTOP_COUNT: Optional[int] = None
    MARKET_PULSE_MOBILE_COUNT: Optional[int] = None
    SETTINGS_AUTO_COLLAPSE: Optional[bool] = None
    PORTFOLIO_HIDDEN_CORE_COLUMNS: Optional[List[str]] = None
    PORTFOLIO_SHOWN_OPTIONAL_COLUMNS: Optional[List[str]] = None
    WATCHLIST_HIDDEN_CORE_COLUMNS: Optional[List[str]] = None
    WATCHLIST_SHOWN_OPTIONAL_COLUMNS: Optional[List[str]] = None
    PORTFOLIO_VIEWS: Optional[List[Any]] = None
    WATCHLIST_VIEWS: Optional[List[Any]] = None
    FONT_SIZE_NAV: Optional[int] = None
    FONT_SIZE_TABLE: Optional[int] = None
    FONT_SIZE_DT_TABLE: Optional[int] = None
    FONT_SIZE_FORM: Optional[int] = None
    FONT_SIZE_BTN: Optional[int] = None
    FONT_SIZE_SECTION: Optional[int] = None
    FONT_SIZE_BODY: Optional[int] = None
    FONT_SIZE_H1: Optional[int] = None
    FONT_SIZE_H2: Optional[int] = None
    FONT_SIZE_H3: Optional[int] = None
    FONT_SIZE_BADGE: Optional[int] = None
    FONT_SIZE_SECONDARY: Optional[int] = None
    FONT_SIZE_METRIC: Optional[int] = None
    FONT_SIZE_HERO: Optional[int] = None

    _finite_views = field_validator("PORTFOLIO_VIEWS", "WATCHLIST_VIEWS")(reject_non_finite)

class IndexFund(BaseModel):
    TICKER: str
    GROUP: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=POSITION_SIZING_GROUP_MAX_CHARS)]

    @field_validator("TICKER")
    @classmethod
    def _valid_ticker(cls, value):
        ticker = normalize_ticker(value)
        if not is_valid_ticker(ticker):
            raise ValueError(INVALID_TICKER_MESSAGE)
        return ticker

class PositionSizingConfig(FiniteModel):
    DEFAULT_ACCOUNT: Optional[str] = Field(default=None, max_length=ACCOUNT_SCOPE_MAX_CHARS)
    RISK_PER_POSITION_PCT: Optional[float] = Field(default=None, gt=0, le=100)
    STOP_MULTIPLE: Optional[float] = Field(default=None, gt=0, le=20)
    GAP_PCT: Optional[float] = Field(default=None, gt=0, le=100)
    PURCHASE_CAP_PCT: Optional[float] = Field(default=None, gt=0, le=100)
    SHARE_CAP_PCT: Optional[float] = Field(default=None, gt=0, le=100)
    FUND_CAP_PCT: Optional[float] = Field(default=None, gt=0, le=100)
    INDEX_FUNDS: Optional[List[IndexFund]] = Field(default=None, max_length=POSITION_SIZING_INDEX_FUNDS_MAX)

    @field_validator("INDEX_FUNDS")
    @classmethod
    def _one_group_per_fund(cls, funds):
        tickers = [fund.TICKER for fund in funds or []]
        if len(tickers) != len(set(tickers)):
            raise ValueError("A fund can be in one index group only.")
        return funds

# An empty time is stored as the default of that schedule.
TimeOfDay = Annotated[Optional[str], Field(pattern=r"^(([01][0-9]|2[0-3]):[0-5][0-9])?$")]


class ScheduleItemConfig(FiniteModel):
    ENABLED: Optional[bool] = None
    DAYS: Optional[List[str]] = None
    TIME: TimeOfDay = None
    INDICES: Optional[List[str]] = None
    BATCH_SIZE: Optional[int] = None
    ENRICH_ENABLED: Optional[bool] = None
    FREQUENCY: Optional[str] = None
    INTERVAL_HOURS: Optional[int] = None
    START_TIME: TimeOfDay = None
    END_TIME: TimeOfDay = None
    INTERVAL_MINUTES: Optional[int] = None
    FLASH_CRASH_THRESHOLD: Optional[float] = None
    INITIALIZED: Optional[bool] = None
    CALENDAR_TIME: TimeOfDay = None
    CALENDAR_SUNDAY_TIME: TimeOfDay = None
    DATA_DAY: Optional[str] = None
    DATA_TIME: TimeOfDay = None
    DAY_OF_WEEK: Optional[str] = None
    DAYS_TO_KEEP_FILES: Optional[int] = None
    MAX_PER_TICKER: Optional[int] = None
    MAX_AGE_DAYS: Optional[int] = None
    MAX_NEWS_AGE_DAYS: Optional[int] = None
    PRE_US_OPEN_TIME: TimeOfDay = None
    POST_US_CLOSE_TIME: TimeOfDay = None
    AM_TIME: TimeOfDay = None
    PM_TIME: TimeOfDay = None
    ACTUALS_ENABLED: Optional[bool] = None
    ACTUALS_AM_TIME: TimeOfDay = None
    ACTUALS_PM_TIME: TimeOfDay = None
    BULL_TRAP: Optional[bool] = None
    BEAR_TRAP: Optional[bool] = None
    CAPITULATION: Optional[bool] = None
    WYCKOFF: Optional[bool] = None
    MONITOR_PORTFOLIO: Optional[bool] = None
    MONITOR_WATCHLIST: Optional[bool] = None
    WATCH_THRESHOLD: Optional[int] = None
    FLAG_THRESHOLD: Optional[int] = None
    LOCATION: Optional[str] = None
    LOCAL_PATH: Optional[str] = None
    NFS_SERVER: Optional[str] = None
    NFS_PATH: Optional[str] = None
    INCLUDE_DATA: Optional[bool] = None
    INCLUDE_MODELS: Optional[bool] = None
    INCLUDE_DATABASE: Optional[bool] = None
    RETENTION_COUNT: Optional[int] = None
    MODE: Optional[str] = None
    VETO_THRESHOLD: Optional[float] = None
    MIN_TRAINING_SAMPLES: Optional[int] = None
    CORRELATION_THRESHOLD: Optional[float] = None
    ZSCORE_THRESHOLD: Optional[float] = None
    REGULAR_ENABLED: Optional[bool] = None
    INVERSE_ENABLED: Optional[bool] = None

    @field_validator("LOCATION")
    @classmethod
    def _valid_backup_location(cls, v):
        if v is not None and v not in ("local", "nfs"):
            raise ValueError("LOCATION must be 'local' or 'nfs'")
        return v

    @field_validator("LOCAL_PATH")
    @classmethod
    def _valid_backup_local_path(cls, v):
        if v is not None:
            check_local_backup_path(v)
        return v

    @field_validator("NFS_SERVER")
    @classmethod
    def _valid_backup_nfs_server(cls, v):
        return v if v is None else check_nfs_server(v)

    @field_validator("NFS_PATH")
    @classmethod
    def _valid_backup_nfs_path(cls, v):
        return v if v is None else check_nfs_path(v)

    @field_validator("RETENTION_COUNT")
    @classmethod
    def _valid_backup_retention(cls, v):
        if v is not None and not 1 <= v <= 365:
            raise ValueError("RETENTION_COUNT must be between 1 and 365")
        return v

class PatternFamilyScheduleConfig(FiniteModel):
    REGULAR_ENABLED: Optional[bool] = None
    INVERSE_ENABLED: Optional[bool] = None
    TOP_ENABLED: Optional[bool] = None
    BOTTOM_ENABLED: Optional[bool] = None
    BULL_ENABLED: Optional[bool] = None
    BEAR_ENABLED: Optional[bool] = None
    ASCENDING_ENABLED: Optional[bool] = None
    DESCENDING_ENABLED: Optional[bool] = None
    RISING_ENABLED: Optional[bool] = None
    FALLING_ENABLED: Optional[bool] = None
    NR4_ENABLED: Optional[bool] = None
    NR7_ENABLED: Optional[bool] = None
    BULLISH_ENABLED: Optional[bool] = None
    BEARISH_ENABLED: Optional[bool] = None
    OVERBOUGHT_ENABLED: Optional[bool] = None
    OVERSOLD_ENABLED: Optional[bool] = None
    ENGULFING_ENABLED: Optional[bool] = None
    PIN_BAR_ENABLED: Optional[bool] = None

class PatternDetectionScheduleConfig(FiniteModel):
    ENABLED: Optional[bool] = None
    MONITOR_PORTFOLIO: Optional[bool] = None
    MONITOR_WATCHLIST: Optional[bool] = None
    DAYS: Optional[List[str]] = None
    TIME: TimeOfDay = None
    HEAD_SHOULDERS: Optional[PatternFamilyScheduleConfig] = None
    DOUBLE_TOP_BOTTOM: Optional[PatternFamilyScheduleConfig] = None
    FLAG: Optional[PatternFamilyScheduleConfig] = None
    TRIANGLE: Optional[PatternFamilyScheduleConfig] = None
    WEDGE: Optional[PatternFamilyScheduleConfig] = None
    PENNANT: Optional[PatternFamilyScheduleConfig] = None
    VOLATILITY_SQUEEZE: Optional[PatternFamilyScheduleConfig] = None
    NARROW_RANGE: Optional[PatternFamilyScheduleConfig] = None
    PARABOLIC_STRETCH: Optional[PatternFamilyScheduleConfig] = None
    MOMENTUM_DIVERGENCE: Optional[PatternFamilyScheduleConfig] = None
    CANDLESTICK_TRIGGER: Optional[PatternFamilyScheduleConfig] = None

class RiskOrchestratorWeightsConfig(FiniteModel):
    VAR: Optional[float] = None
    CORRELATION: Optional[float] = None
    DRAWDOWN: Optional[float] = None

class RiskOrchestratorThresholdsConfig(FiniteModel):
    PHI_YELLOW: Optional[float] = None
    PHI_RED: Optional[float] = None
    VAR_PCT_YELLOW: Optional[float] = None
    VAR_PCT_RED: Optional[float] = None
    VAR_PCT_INDEX_RED: Optional[float] = None
    WEIGHTED_CORR_YELLOW: Optional[float] = None
    WEIGHTED_CORR_RED: Optional[float] = None
    PORTFOLIO_DRAWDOWN_PCT_YELLOW: Optional[float] = None
    PORTFOLIO_DRAWDOWN_PCT_RED: Optional[float] = None
    MAX_CORR_YELLOW: Optional[float] = None
    MAX_CORR_RED: Optional[float] = None
    DRAWDOWN_PCT_YELLOW: Optional[float] = None
    DRAWDOWN_PCT_RED: Optional[float] = None

class RiskOrchestratorScheduleConfig(FiniteModel):
    ENABLED: Optional[bool] = None
    DAYS: Optional[List[str]] = None
    TIME: TimeOfDay = None
    WEIGHTS: Optional[RiskOrchestratorWeightsConfig] = None
    THRESHOLDS: Optional[RiskOrchestratorThresholdsConfig] = None

class DataSourceCollectorScheduleConfig(FiniteModel):
    ENABLED: Optional[bool] = None
    TIME: TimeOfDay = None


class DataSourceCheckScheduleConfig(FiniteModel):
    ENABLED: Optional[bool] = None
    AFTER_COLLECTOR: Optional[bool] = None
    TIME: TimeOfDay = None


class DailyWindowConfig(FiniteModel):
    """The daily window of an interval schedule; save_settings() checks it as it will be stored."""
    START_TIME: TimeOfDay = None
    END_TIME: TimeOfDay = None


class GfetcherScheduleConfig(DailyWindowConfig):
    ENABLED: Optional[bool] = None
    FREQUENCY: Optional[Literal["mon-fri", "*"]] = None
    INTERVAL_MINUTES: Optional[Literal[15, 20, 30, 60]] = None
    SCOPES: Optional[List[Literal["portfolio", "watchlist", "indexes"]]] = Field(default=None, max_length=3)
    MAX_TICKERS_PER_RUN: Optional[int] = Field(default=None, ge=1, le=GFETCHER_MAX_TICKERS_PER_RUN)
    TICKERS_PER_CALL: Optional[int] = Field(default=None, ge=1, le=GFETCHER_MAX_TICKERS_PER_CALL)
    MAX_REQUESTS_PER_DAY: Optional[int] = Field(default=None, ge=1, le=GFETCHER_MAX_REQUESTS_PER_DAY)
    GOOGLE_DELAY_SECONDS: Optional[float] = Field(default=None, ge=GFETCHER_MIN_DELAY_SECONDS, le=GFETCHER_MAX_DELAY_SECONDS)
    FETCH_FULL_TEXT: Optional[bool] = None
    MAX_PER_TICKER: Optional[int] = Field(default=None, ge=1, le=GFETCHER_MAX_PER_TICKER)
    MAX_AGE_DAYS: Optional[int] = Field(default=None, ge=1, le=30)


class FinvizNewsScheduleConfig(DailyWindowConfig):
    ENABLED: Optional[bool] = None
    FREQUENCY: Optional[Literal["mon-fri", "*"]] = None
    INTERVAL_HOURS: Optional[Literal[1, 2, 3, 4, 6]] = None


class WindowScheduleConfig(DailyWindowConfig, ScheduleItemConfig):
    """An every-N-minutes schedule inside a daily window, at most two hours apart."""
    INTERVAL_MINUTES: Optional[int] = Field(default=None, ge=1, le=120)


class HourlyWindowScheduleConfig(DailyWindowConfig, ScheduleItemConfig):
    """An every-N-hours schedule inside a daily window."""
    INTERVAL_HOURS: Optional[int] = Field(default=None, ge=1, le=24)


class MinuteWindowScheduleConfig(DailyWindowConfig, ScheduleItemConfig):
    """An every-N-minutes schedule inside a daily window."""
    INTERVAL_MINUTES: Optional[int] = Field(default=None, ge=1, le=1440)


class SectorPerformanceScheduleConfig(FiniteModel):
    ENABLED: Optional[bool] = None
    INTERVAL_MINUTES: Optional[Literal[15, 30, 60]] = None


class SeasonalityScheduleConfig(FiniteModel):
    ENABLED: Optional[bool] = None
    DAYS: Optional[List[str]] = None
    TIME: TimeOfDay = None


class SchedulingConfig(FiniteModel):
    SYNC_INDICES: Optional[ScheduleItemConfig] = None
    PROFILER_ENGINE: Optional[ScheduleItemConfig] = None
    UNIVERSE_DEEP_SYNC: Optional[ScheduleItemConfig] = None
    GHOSTFOLIO_SYNC: Optional[ScheduleItemConfig] = None
    QUANT_ANALYSIS: Optional[ScheduleItemConfig] = None
    SENTIMENT_ENGINE: Optional[HourlyWindowScheduleConfig] = None
    CRASH_ALERTS: Optional[ScheduleItemConfig] = None
    MOONSHOT_ALERTS: Optional[ScheduleItemConfig] = None
    INTRADAY_SCAN: Optional[WindowScheduleConfig] = None
    MAINTENANCE: Optional[ScheduleItemConfig] = None
    ACCOUNT_VALUE_SNAPSHOT: Optional[ScheduleItemConfig] = None
    FREETRADE_SYNC: Optional[ScheduleItemConfig] = None
    MACRO_ENGINE: Optional[ScheduleItemConfig] = None
    ML_BACKFILL: Optional[ScheduleItemConfig] = None
    ML_TRAINING: Optional[ScheduleItemConfig] = None
    ML_INFERENCE: Optional[ScheduleItemConfig] = None
    QUANT_ENGINE: Optional[ScheduleItemConfig] = None
    EARNINGS_ENGINE: Optional[ScheduleItemConfig] = None
    UNIVERSE_ENGINE: Optional[ScheduleItemConfig] = None
    CB_NLP_ALERT: Optional[MinuteWindowScheduleConfig] = None
    AI_CONTAGION: Optional[WindowScheduleConfig] = None
    NEWS_FEED: Optional[HourlyWindowScheduleConfig] = None
    GFETCHER: Optional[GfetcherScheduleConfig] = None
    FINVIZ_NEWS: Optional[FinvizNewsScheduleConfig] = None
    TRAP_MONITORS: Optional[WindowScheduleConfig] = None
    BUBBLE_RADAR: Optional[ScheduleItemConfig] = None
    PAIRS_SPREAD_MONITOR: Optional[ScheduleItemConfig] = None
    SECTOR_RELATIVE_MOMENTUM: Optional[ScheduleItemConfig] = None
    PATTERN_DETECTION: Optional[PatternDetectionScheduleConfig] = None
    FORENSIC_QUARTERLY_FETCH: Optional[ScheduleItemConfig] = None
    FORENSIC_SCORES: Optional[ScheduleItemConfig] = None
    SECTOR_PERFORMANCE: Optional[SectorPerformanceScheduleConfig] = None
    SEASONALITY: Optional[SeasonalityScheduleConfig] = None
    DATA_SOURCE_COLLECTOR: Optional[DataSourceCollectorScheduleConfig] = None
    DATA_SOURCE_CHECK: Optional[DataSourceCheckScheduleConfig] = None
    WEEKLY_US_FUNDAMENTALS: Optional[ScheduleItemConfig] = None
    MACRO_AUCTIONS: Optional[ScheduleItemConfig] = None
    BACKUP: Optional[ScheduleItemConfig] = None
    RISK_ORCHESTRATOR: Optional[RiskOrchestratorScheduleConfig] = None
    RISK_ORCHESTRATOR_DIGEST: Optional[ScheduleItemConfig] = None
    XRAY_RISK_CACHE: Optional[ScheduleItemConfig] = None

class ReportsDefaultsConfig(FiniteModel):
    MR_MAX_RSI: Optional[int] = None
    DIV_MIN_YIELD: Optional[float] = None
    DIV_MIN_SCORE: Optional[int] = None

class NotificationItemConfig(FiniteModel):
    ENABLED: Optional[bool] = None
    TIME: TimeOfDay = None
    FREQUENCY: Optional[str] = None
    DAYS_AHEAD: Optional[int] = None
    ALERT_TYPE: Optional[str] = None
    ENABLED_PORTFOLIO: Optional[bool] = None
    ENABLED_WATCHLIST: Optional[bool] = None
    MIN_VALUE: Optional[float] = None
    DAYS_BACK: Optional[int] = None
    DROP_PERCENT: Optional[float] = None
    DROP_DAYS: Optional[int] = None
    FLASH_CRASH_THRESHOLD: Optional[float] = None
    SMA_LENGTH: Optional[int] = None
    SMA_GAP_PERCENT: Optional[float] = None
    SPIKE_PERCENT: Optional[float] = None
    SPIKE_DAYS: Optional[int] = None
    MIN_PERCENTILE: Optional[float] = Field(default=None, ge=0.5, lt=1)
    COOLDOWN_MINUTES: Optional[float] = None
    RETRIGGER_PERCENT: Optional[float] = None
    REARM_PERCENT: Optional[float] = None
    MAX_ALERTS_PER_DAY: Optional[int] = None
    LEADER_THRESHOLD_PCT: Optional[float] = None
    ETF_CONFIRMATION_THRESHOLD_PCT: Optional[float] = None
    VOLUME_SPIKE_MULTIPLIER: Optional[float] = None
    BELLWETHER_TICKERS: Optional[List[str]] = None
    ETF_BASKET: Optional[List[str]] = None
    PROXY_TICKERS: Optional[List[str]] = None
    PRIOR_TREND_MIN_PCT: Optional[float] = None
    VOLUME_CONFIRM_MULTIPLIER: Optional[float] = None

class PatternFamilyAlertConfig(FiniteModel):
    PRIOR_TREND_MIN_PCT: Optional[float] = None
    VOLUME_CONFIRM_MULTIPLIER: Optional[float] = None
    BALANCE_TOLERANCE_PCT: Optional[float] = None
    MIN_SEPARATION_PCT: Optional[float] = None
    SIGMA_MULTIPLIER: Optional[float] = None
    FLAGPOLE_LOOKBACK_DAYS: Optional[int] = None
    SIGMA_WINDOW_DAYS: Optional[int] = None
    MIN_CONSOLIDATION_DAYS: Optional[int] = None
    MAX_CONSOLIDATION_DAYS: Optional[int] = None
    MAX_CHANNEL_SLOPE_PCT: Optional[float] = None
    PARALLEL_TOLERANCE_PCT: Optional[float] = None
    WINDOW_DAYS: Optional[int] = None
    FLAT_SLOPE_EPSILON_PCT: Optional[float] = None
    MIN_SLOPE_PCT: Optional[float] = None
    MIN_CONVERGENCE_DIFF_PCT: Optional[float] = None
    NUM_STD: Optional[float] = None
    KC_MULTIPLIER: Optional[float] = None
    MIN_SQUEEZE_DAYS: Optional[int] = None
    BREAKOUT_LOOKAHEAD_DAYS: Optional[int] = None
    SMA_WINDOW: Optional[int] = None
    Z_WINDOW_DAYS: Optional[int] = None
    Z_THRESHOLD: Optional[float] = None
    CONFIRM_Z_THRESHOLD: Optional[float] = None
    MIN_PRICE_CHANGE_PCT: Optional[float] = None
    MIN_RSI_GAP: Optional[float] = None
    RSI_OVERSOLD: Optional[float] = None
    RSI_OVERBOUGHT: Optional[float] = None
    BB_WINDOW_DAYS: Optional[int] = None
    BB_NUM_STD: Optional[float] = None
    WICK_MULTIPLIER: Optional[float] = None
    OPPOSITE_WICK_MAX_PCT: Optional[float] = None

class PatternDetectionAlertConfig(FiniteModel):
    COOLDOWN_MINUTES: Optional[float] = None
    RETRIGGER_PERCENT: Optional[float] = None
    REARM_PERCENT: Optional[float] = None
    HEAD_SHOULDERS: Optional[PatternFamilyAlertConfig] = None
    DOUBLE_TOP_BOTTOM: Optional[PatternFamilyAlertConfig] = None
    FLAG: Optional[PatternFamilyAlertConfig] = None
    TRIANGLE: Optional[PatternFamilyAlertConfig] = None
    WEDGE: Optional[PatternFamilyAlertConfig] = None
    PENNANT: Optional[PatternFamilyAlertConfig] = None
    VOLATILITY_SQUEEZE: Optional[PatternFamilyAlertConfig] = None
    NARROW_RANGE: Optional[PatternFamilyAlertConfig] = None
    PARABOLIC_STRETCH: Optional[PatternFamilyAlertConfig] = None
    MOMENTUM_DIVERGENCE: Optional[PatternFamilyAlertConfig] = None
    CANDLESTICK_TRIGGER: Optional[PatternFamilyAlertConfig] = None

class NotificationsConfig(FiniteModel):
    MARKET_SENTIMENT: Optional[NotificationItemConfig] = None
    EARNINGS_ALERTS: Optional[NotificationItemConfig] = None
    INSIDER_TRADING: Optional[NotificationItemConfig] = None
    ANALYST_ACTIONS: Optional[NotificationItemConfig] = None
    CRASH_ALERTS: Optional[NotificationItemConfig] = None
    MOONSHOT_ALERTS: Optional[NotificationItemConfig] = None
    MACRO_ALERTS: Optional[NotificationItemConfig] = None
    ANOMALY_ALERTS: Optional[NotificationItemConfig] = None
    RSS_FEED: Optional[NotificationItemConfig] = None
    AI_CONTAGION: Optional[NotificationItemConfig] = None
    TRAP_MONITOR_ALERTS: Optional[NotificationItemConfig] = None
    PAIRS_SPREAD_MONITOR_ALERTS: Optional[NotificationItemConfig] = None
    PATTERN_DETECTION_ALERTS: Optional[PatternDetectionAlertConfig] = None
    RISK_ORCHESTRATOR_ALERTS: Optional[NotificationItemConfig] = None

class FreetradeMappingsConfig(FiniteModel):
    US_MICS: Optional[List[str]] = None
    EXCHANGES: Optional[dict] = None

    _finite_exchanges = field_validator("EXCHANGES")(reject_non_finite)

class FileLoggingConfig(FiniteModel):
    ENABLED: Optional[bool] = None
    LEVEL: Optional[str] = None
    DAYS_TO_KEEP: Optional[int] = None
    ARCHIVE: Optional[bool] = None
    LOG_DIR: Optional[str] = None

    @field_validator("LOG_DIR")
    @classmethod
    def _valid_log_dir(cls, v):
        if v is not None and resolve_log_dir(v) is None:
            raise ValueError("LOG_DIR must be a relative folder inside the project directory")
        return v

class SettingsConfig(FiniteModel):
    model_config = {"extra": "forbid"}

    SERVER_URL: Optional[str] = None
    YAHOO_IPV6_ADDRESS: Optional[str] = None
    YAHOO_USE_IPV4: Optional[bool] = None
    YAHOO_USE_IPV6: Optional[bool] = None
    PORT: Optional[int] = None
    BIND_HOST: Optional[str] = None
    CPU_RESERVED_CORES: Optional[int] = Field(default=None, ge=0, le=CPU_RESERVED_CORES_MAX)
    ALLOWED_HOSTS: Optional[List[str]] = None
    SCRAPER_ALLOWED_HOSTS: Optional[List[str]] = None
    COOKIE_SECURE: Optional[Literal["auto", "true", "false"]] = None
    FRAME_ANCESTORS: Optional[List[str]] = None
    MCP_REMOTE_ENABLED: Optional[bool] = None
    MCP_PUBLIC_HOST: Optional[str] = None
    MCP_REMOTE_ALLOWED_CIDRS: Optional[List[str]] = None
    BASE_CURRENCY: Optional[str] = None
    USER_TIMEZONE: Optional[str] = None
    HOME_EXCHANGE: Optional[str] = None
    IGNORED_TICKERS: Optional[List[str]] = None
    ACCOUNT_CURRENCIES: Optional[List[str]] = None
    GHOSTFOLIO_ENABLED: Optional[bool] = None
    GHOSTFOLIO_ACCOUNTS: Optional[GhostfolioAccountsConfig] = None
    UI_PREFERENCES: Optional[UIPreferencesConfig] = None
    POSITION_SIZING: Optional[PositionSizingConfig] = None
    FREETRADE_MAPPINGS: Optional[FreetradeMappingsConfig] = None
    SCHEDULING: Optional[SchedulingConfig] = None
    REPORTS_DEFAULTS: Optional[ReportsDefaultsConfig] = None
    NOTIFICATIONS: Optional[NotificationsConfig] = None
    NOTIFICATION_ROUTING: Optional[dict] = None
    XRAY_TARGETS: Optional[dict] = None
    DATA_SOURCES: Optional[dict] = None
    FINVIZ_INSIDER_FEED: Optional[dict] = None
    LIVE_PRICE_STREAM: Optional[Literal[LIVE_PRICE_STREAM_MODES]] = None
    FILE_LOGGING: Optional[FileLoggingConfig] = None

    _finite_free_form = field_validator("NOTIFICATION_ROUTING", "XRAY_TARGETS", "DATA_SOURCES", "FINVIZ_INSIDER_FEED")(reject_non_finite)
    _routing_shape = field_validator("NOTIFICATION_ROUTING")(validate_routing_map)
    _xray_shape = field_validator("XRAY_TARGETS")(validate_xray_targets)
    _data_sources_shape = field_validator("DATA_SOURCES")(validate_data_sources)
    _finviz_insider_feed_shape = field_validator("FINVIZ_INSIDER_FEED")(validate_finviz_insider_feed)
    _mcp_public_host = field_validator("MCP_PUBLIC_HOST")(validate_mcp_public_host)
    _mcp_remote_cidrs = field_validator("MCP_REMOTE_ALLOWED_CIDRS")(validate_mcp_remote_cidrs)

    @field_validator("BIND_HOST")
    @classmethod
    def _valid_bind_host(cls, v):
        if v is not None and not re.fullmatch(r"[A-Za-z0-9.:\-]+", v):
            raise ValueError("BIND_HOST must be an IP address or host name")
        return v

    @field_validator("ALLOWED_HOSTS")
    @classmethod
    def _valid_allowed_hosts(cls, v):
        if v is None:
            return v
        if not v:
            raise ValueError("ALLOWED_HOSTS must list at least one host")
        for host in v:
            if not re.fullmatch(r"(\*\.)?[A-Za-z0-9.\-]+|\*", host):
                raise ValueError(f"Invalid host name: {host!r}")
        return v

    @field_validator("SCRAPER_ALLOWED_HOSTS")
    @classmethod
    def _valid_scraper_allowed_hosts(cls, v):
        if v is None:
            return v
        for host in v:
            if not re.fullmatch(r"[A-Za-z0-9.\-]+|[0-9A-Fa-f:]+", host):
                raise ValueError(f"Invalid scraper host (exact host names or IP addresses only): {host!r}")
        return v

    @field_validator("FRAME_ANCESTORS")
    @classmethod
    def _valid_frame_ancestors(cls, v):
        if v is None:
            return v
        for origin in v:
            if not re.fullmatch(r"https?://[A-Za-z0-9.\-]+(:\d{1,5})?", origin):
                raise ValueError(f"Invalid origin (expected scheme://host[:port]): {origin!r}")
        return v


_requirements_changed_pending = False
_model_library_changes_pending: list[dict[str, str]] = []
_dependency_install_lock = threading.Lock()
_dependency_install: dict[str, Any] = {"state": "idle", "command": None}
_restart_wait_lock = threading.Lock()
_restart_wait_until = 0.0
# A request must not renew a wait in the moment it is given up.
_restart_deadline_lock = threading.Lock()
# Lets the Settings page tell the restarted service from the old process, which keeps answering until it exits.
_BOOT_ID = secrets.token_hex(8)


_RUNNING_HEAD = running_commit()


def _reinstall_needed() -> bool:
    return _requirements_changed_pending or bool(check_requirements_drift())


def _pip_tmp_dir() -> Path:
    return Path(sys.prefix) / ".pip_tmp"


def _run_dependency_install(command: list[str]) -> str | None:
    """Returns None on success, else the failure text; pip's temp dir sits in the venv because /tmp is RAM-backed and data/ is backed up."""
    tmp_dir = _pip_tmp_dir()
    try:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        tmp_dir.mkdir(parents=True)
        result = subprocess.run(
            command + ["--resume-retries", str(DEPENDENCY_INSTALL_RESUME_RETRIES)],
            capture_output=True, text=True, timeout=DEPENDENCY_INSTALL_TIMEOUT_SECONDS,
            cwd=str(BASE_DIR), env={**os.environ, "TMPDIR": str(tmp_dir)},
        )
    except subprocess.TimeoutExpired:
        return f"pip did not finish within {DEPENDENCY_INSTALL_TIMEOUT_SECONDS // 60} minutes."
    except OSError as e:
        return f"pip could not be started: {e}"
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    if result.returncode == 0:
        return None
    return result.stderr[-2000:] or f"pip exited with status {result.returncode}."


def _start_restart_wait(running: list[str]) -> None:
    """Hands a postponed restart to one background thread; does nothing while that thread is already waiting."""
    if not _restart_wait_lock.acquire(blocking=False):
        return
    threading.Thread(target=_restart_when_idle, name="restart-wait", daemon=True).start()
    names = ", ".join(running)
    notify(
        "system_update_status", "Warning",
        f"The service has not restarted yet because {names} started first. It restarts when no job is running, for up to {RESTART_WAIT_MAX_SEC // 3600} hours. "
        "Force Restart in Settings restarts it at once and cuts the job off.",
        level="warning",
    )


def _renew_restart_wait() -> bool:
    """True when a postponed restart is waiting; the new request gives it the full RESTART_WAIT_MAX_SEC again."""
    global _restart_wait_until
    with _restart_deadline_lock:
        if not _restart_wait_lock.locked() or _dependency_install["state"] != "postponed":
            return False
        _restart_wait_until = time.monotonic() + RESTART_WAIT_MAX_SEC
    return True


def _abandon_restart(reason: str) -> None:
    _dependency_install["state"] = "abandoned"
    logger.warning("Postponed restart given up: %s.", reason)
    notify("system_update_status", "Warning", f"The service was not restarted: {reason}. Restart it from Settings.", level="warning")


def _restart_when_idle() -> None:
    from scheduling.scheduler_engine import claim_restart, jobs_blocking_restart
    global _restart_wait_until
    _restart_wait_until = time.monotonic() + RESTART_WAIT_MAX_SEC
    try:
        while True:
            with _restart_deadline_lock:
                if time.monotonic() >= _restart_wait_until:
                    # Any other state belongs to a restart requested meanwhile, which starts its own wait if it is postponed.
                    expired = _dependency_install["state"] == "postponed"
                    if expired:
                        _dependency_install["state"] = "abandoned"
                    break
            time.sleep(RESTART_WAIT_POLL_SEC)
            state = _dependency_install["state"]
            if state == "failed":
                return
            # Any other state means a restart requested meanwhile is under way.
            if state != "postponed" or jobs_blocking_restart() or not claim_restart():
                continue
            if asyncio.run(execute_restart()):
                return
        if expired:
            _abandon_restart(f"a job was running each time for {RESTART_WAIT_MAX_SEC // 3600} hours")
    except Exception:
        logger.exception("Postponed restart failed.")
        _abandon_restart("trying it failed (see the server log)")
    finally:
        _restart_wait_lock.release()


async def execute_restart(force: bool = False) -> bool:
    """True once shutdown is signalled; a restart postponed for a running job is tried again by _restart_when_idle()."""
    from scheduling.scheduler_engine import jobs_blocking_restart, release_restart
    global _requirements_changed_pending
    killing = False
    try:
        if await asyncio.to_thread(_reinstall_needed):
            if not _dependency_install_lock.acquire(blocking=False):
                return False
            try:
                command = pip_install_command()
                shell_command = shlex.join(command)
                _dependency_install.update(state="running", command=shell_command)
                error = await asyncio.to_thread(_run_dependency_install, command)
                if error is not None:
                    _dependency_install["state"] = "failed"
                    logger.error("pip install before restart failed: %s", error)
                    notify(
                        "system_update_status", "Error",
                        "Dependency installation failed, so the service was not restarted.\n\n"
                        f"Run this in a shell on the server, then restart the service:\n{shell_command}\n\n{error}",
                        level="error",
                    )
                    return False
                _requirements_changed_pending = False
                _dependency_install["state"] = "restarting"
                notify("system_update_status", "Success", "Dependencies were reinstalled before restart.")
            finally:
                _dependency_install_lock.release()
        await asyncio.sleep(2)
        # A job can start while the dependencies install or the restart waits its turn.
        running = [] if force else jobs_blocking_restart()
        if running:
            _dependency_install["state"] = "postponed"
            logger.warning("Restart postponed: %s started before it.", ", ".join(running))
            _start_restart_wait(running)
            return False
        killing = True
        os.kill(os.getpid(), signal.SIGTERM)
        return True
    finally:
        if not killing:
            release_restart()


def _try_queue_restart(background_tasks: BackgroundTasks, force: bool = False) -> JSONResponse | None:
    """Queues execute_restart, or returns the 409 that says why it cannot run now."""
    from scheduling.scheduler_engine import claim_restart
    restoring = restore_busy_response()
    if restoring is not None:
        if _renew_restart_wait():
            return JSONResponse(status_code=409, content={
                "status": "busy",
                "message": f"A restart is already waiting because a backup restore is running. It restarts the service when the restore and all jobs have finished, for up to {RESTART_WAIT_MAX_SEC // 3600} hours from now.",
            })
        return restoring
    if _dependency_install["state"] == "running":
        return JSONResponse(status_code=409, content={
            "status": "busy",
            "message": "Dependencies are already being installed. The service restarts automatically when the installation finishes.",
        })
    if not claim_restart():
        return restore_busy_response(force=True)
    _renew_restart_wait()
    _dependency_install["state"] = "idle"
    background_tasks.add_task(execute_restart, force)
    return None


def _queue_restart(background_tasks: BackgroundTasks, message: str, force: bool = False) -> JSONResponse:
    installing = _reinstall_needed()
    refusal = _try_queue_restart(background_tasks, force)
    if refusal is not None:
        return refusal
    if installing:
        message = "Installing updated dependencies before restart. This can take several minutes; the service restarts automatically when it finishes."
    return JSONResponse(content={"status": "success", "installing": installing, "message": message})


@system_router.post("/market-pulse")
def api_market_pulse(request: PulseRequest, background_tasks: BackgroundTasks):
    config_data = load_config()
    refresh_rate = config_data.get("UI_PREFERENCES", {}).get("REFRESH_RATE", 60)
    pulse_data = get_cached_pulse_from_db(request.tickers, refresh_rate)
    all_items = pulse_data['indexes'] + pulse_data['assets']
    needs_fetch = [item['ticker'] for item in all_items if item.pop('needs_refresh', False)]
    if request.period_anchors:
        from helpers.price_history_helpers import get_period_anchor_closes
        current = {item['ticker']: item for item in pulse_data['assets'] if not item['is_stale']}
        anchors = get_period_anchor_closes(list(current), cache_only=True, queue_refresh=False, quotes=current)
        for ticker, item in current.items():
            item['period_anchors'] = anchors[ticker]
    if request.tickers:
        STREAM.touch()
    if needs_fetch:
        background_tasks.add_task(fetch_and_save_pulse, needs_fetch)
    return JSONResponse(content={"status": "success", "data": pulse_data})

@system_router.get("/market-pulse")
def api_market_pulse_get(background_tasks: BackgroundTasks):
    config_data = load_config()
    refresh_rate = config_data.get("UI_PREFERENCES", {}).get("REFRESH_RATE", 60)
    pulse_data = get_cached_pulse_from_db([], refresh_rate)
    needs_fetch = [item['ticker'] for item in pulse_data['indexes'] if item.pop('needs_refresh', False)]
    if needs_fetch:
        background_tasks.add_task(fetch_and_save_pulse, needs_fetch)
    return JSONResponse(content={"status": "success", "data": pulse_data.get("indexes", [])})


@system_router.get("/markets")
def api_markets(background_tasks: BackgroundTasks, view: str = "dynamic"):
    payload = markets_engine.assemble_markets_payload(view)
    needs_fetch = {
        tile["ticker"]
        for region in payload["regions"]
        for tile in region["tiles"]
        if tile.pop("needs_refresh", False)
    }
    # A tile's own price can be fresh (needs_refresh above) while the open/closed proxy state
    # for its exchange is separately stale — e.g. a region with no held tile ticker on this page
    # view, or a proxy whose market_state hasn't been touched since that exchange was last open.
    # Without this, a region can report "open" indefinitely once no page traffic refreshes its
    # proxy's market_state (see GET /api/system/market-status's identical self-heal).
    needs_fetch.update(proxy_tickers_needing_refresh())
    # The page draws a dual-instrument tile's spot and future as two cards, but a tile's own
    # needs_refresh only covers the one ticker resolve_tile() picked, so the other card (e.g. ES=F
    # while NYSE is open) was never fetched by page traffic and went stale.
    refresh_rate = int(load_config().get("UI_PREFERENCES", {}).get("REFRESH_RATE", 60))
    needs_fetch.update(registry_tickers_needing_refresh(markets_engine.registry_lookup_tickers(), refresh_rate))
    if needs_fetch:
        background_tasks.add_task(fetch_and_save_pulse, list(needs_fetch))
    return JSONResponse(content={"status": "success", "data": payload})


@system_router.get("/markets/sector-performance")
def get_sector_performance():
    from markets.sector_performance_engine import assemble_payload
    try:
        return JSONResponse(content={"status": "success", "data": assemble_payload()})
    except Exception as e:
        return _error_500(e)


@system_router.get("/markets/insider-buying")
def get_insider_buying():
    from constants import INSIDER_BUYING_CARD_DAYS, INSIDER_BUYING_CARD_ROWS
    from reports.insider_activity import week_top_buys
    try:
        return JSONResponse(content={"status": "success", "data": week_top_buys(INSIDER_BUYING_CARD_DAYS, INSIDER_BUYING_CARD_ROWS)})
    except Exception as e:
        return _error_500(e)


@system_router.post("/markets/sector-performance/run")
@limiter.limit("4/minute")
def trigger_sector_performance(request: Request, background_tasks: BackgroundTasks):
    from markets.sector_performance_engine import unavailable
    from scheduling.scheduler_engine import run_manual_job, run_sector_performance_job
    busy = job_busy_response("sector_performance_job")
    if busy:
        return busy
    reason = unavailable()
    if reason:
        return JSONResponse(status_code=409, content={"status": "disabled", "message": f"{reason}."})
    background_tasks.add_task(run_manual_job, "sector_performance_job", run_sector_performance_job, True)
    return JSONResponse(content={"status": "success", "message": "Sector & Industry Performance run queued."})


@system_router.get("/seasonality/radar")
def get_seasonal_radar():
    from markets.seasonality_reads import radar
    try:
        return JSONResponse(content={"status": "success", "data": radar()})
    except Exception as e:
        return _error_500(e)


@system_router.get("/seasonality/calendar")
def get_seasonal_calendar(index: str = Query("^GSPC", max_length=20)):
    from markets.seasonality_reads import UnknownSeasonalWindow, calendar
    try:
        return JSONResponse(content={"status": "success", "data": calendar(index)})
    except UnknownSeasonalWindow:
        return JSONResponse(status_code=404, content={"status": "error", "message": "No seasonal windows are measured on that index."})
    except Exception as e:
        return _error_500(e)


@system_router.get("/seasonality/window/{window_id}")
def get_seasonal_window(window_id: str, index: str = Query(..., max_length=20)):
    from markets.seasonality_reads import UnknownSeasonalWindow, window_detail
    try:
        return JSONResponse(content={"status": "success", "data": window_detail(window_id, index)})
    except UnknownSeasonalWindow:
        return JSONResponse(status_code=404, content={"status": "error", "message": "Unknown seasonal window or index."})
    except Exception as e:
        return _error_500(e)


@system_router.post("/seasonality/run")
@limiter.limit("4/minute")
def trigger_seasonality(request: Request, background_tasks: BackgroundTasks):
    from scheduling.scheduler_engine import run_manual_job, run_seasonality_job
    busy = job_busy_response("seasonality_job")
    if busy:
        return busy
    background_tasks.add_task(run_manual_job, "seasonality_job", run_seasonality_job)
    return JSONResponse(content={"status": "success", "message": "Seasonal Windows run queued."})


@system_router.get("/system/market-status/all")
def api_market_status_all(background_tasks: BackgroundTasks):
    """Net-new, generalized N-exchange market status — does NOT change the existing
    /system/market-status response (that contract is consumed as-is by the Home Assistant
    integration; see AGENTS.md rule on additive-only changes to that endpoint)."""
    stale_proxies = proxy_tickers_needing_refresh()
    if stale_proxies:
        background_tasks.add_task(fetch_and_save_pulse, stale_proxies)
    exchanges = sorted({r["exchange"] for r in get_ticker_registry(enabled_only=True) if r["exchange"]})
    return JSONResponse(content={
        "status": "success",
        "exchanges": {ex: is_exchange_open(ex) for ex in exchanges},
        "regions": {
            region: markets_engine.get_region_state(region)["state"]
            for region in ("US", "Europe", "Asia")
        },
    })


@system_router.get("/markets/registry")
def api_markets_registry_list():
    return JSONResponse(content={"status": "success", "registry": get_ticker_registry(enabled_only=False)})


def _invalid_exchange_error(exchange: Optional[str]):
    """A non-empty exchange that isn't a recognized time_engine.EXCHANGE_HOURS key silently
    falls back to "always open" (see markets_engine.assemble_markets_payload) instead of a real
    open/closed check — found 2026-07-09 on a manually-added ^KS200 row. Reject it loudly here
    rather than let a typo or wrong case (e.g. "krx" vs "KRX") pass through unnoticed."""
    if not exchange:
        return None
    if exchange in time_engine.EXCHANGE_HOURS:
        return None
    valid = ", ".join(sorted(time_engine.EXCHANGE_HOURS.keys()))
    return JSONResponse(status_code=422, content={
        "status": "error",
        "message": f"Unknown exchange '{exchange}' (case-sensitive). Leave blank for no open/closed status, or use one of: {valid}",
    })


def _invalid_registry_ticker_error(ticker: str, future_ticker: Optional[str]):
    for name, value in (("ticker", ticker), ("future_ticker", future_ticker)):
        if value and not is_valid_ticker(value):
            return JSONResponse(status_code=422, content={"status": "error", "message": f"{name} {TICKER_FORMAT_RULE}"})
    return None


@system_router.post("/markets/registry")
def api_markets_registry_create(body: TickerRegistryBody):
    ticker = (body.ticker or "").strip()
    if not ticker:
        return JSONResponse(status_code=422, content={"status": "error", "message": "ticker is required."})
    ticker_error = _invalid_registry_ticker_error(ticker, body.future_ticker)
    if ticker_error:
        return ticker_error
    if get_ticker_registry_row(ticker) is not None:
        return JSONResponse(status_code=409, content={"status": "error", "message": f"{ticker} already exists in the registry."})
    exchange_error = _invalid_exchange_error(body.exchange)
    if exchange_error:
        return exchange_error
    ok = upsert_ticker_registry_row(ticker=ticker, **body.model_dump(exclude={"ticker"}))
    if not ok:
        return JSONResponse(status_code=500, content={"status": "error", "message": "Failed to save ticker."})
    reload_ticker_registry()
    return JSONResponse(content={"status": "success", "message": f"{ticker} added to the Markets registry."})


@system_router.put("/markets/registry/{ticker}")
def api_markets_registry_update(ticker: str, body: TickerRegistryBody):
    if get_ticker_registry_row(ticker) is None:
        return JSONResponse(status_code=404, content={"status": "error", "message": f"{ticker} not found in the registry."})
    ticker_error = _invalid_registry_ticker_error(ticker, body.future_ticker)
    if ticker_error:
        return ticker_error
    exchange_error = _invalid_exchange_error(body.exchange)
    if exchange_error:
        return exchange_error
    ok = upsert_ticker_registry_row(ticker=ticker, **body.model_dump(exclude={"ticker"}))
    if not ok:
        return JSONResponse(status_code=500, content={"status": "error", "message": "Failed to update ticker."})
    reload_ticker_registry()
    return JSONResponse(content={"status": "success", "message": f"{ticker} updated."})


@system_router.delete("/markets/registry/{ticker}")
def api_markets_registry_delete(ticker: str):
    if get_ticker_registry_row(ticker) is None:
        return JSONResponse(status_code=404, content={"status": "error", "message": f"{ticker} not found in the registry."})
    soft_delete_ticker_registry_row(ticker)
    reload_ticker_registry()
    return JSONResponse(content={"status": "success", "message": f"{ticker} removed from the Markets registry."})

@system_router.post("/test-sentiment-alert")
async def test_sentiment_alert():
    success, msg = await asyncio.to_thread(run_nextcloud_alert)
    if success: return JSONResponse(content={"status": "success", "message": msg})
    else: return JSONResponse(status_code=500, content={"status": "error", "message": msg})

@system_router.post("/test-earnings-alert")
def test_earnings_alert():
    from scheduling.scheduler_engine import record_job_run
    success, msg = run_earnings_alert()
    record_job_run('earnings_alert_job')
    if success: return JSONResponse(content={"status": "success", "message": msg})
    else: return JSONResponse(status_code=500, content={"status": "error", "message": msg})

@system_router.post("/test-analyst-alert")
@limiter.limit("4/minute")
def test_analyst_alert(request: Request):
    """Runs Analyst Action Alerts now and waits for it (a Yahoo call per ticker without a current finviz page); refused while the job runs, so two runs never send the same digest."""
    from scheduling.scheduler_engine import run_manual_job
    busy = job_busy_response("analyst_alert_job")
    if busy:
        return busy
    outcome = run_manual_job("analyst_alert_job", run_analyst_alert)
    if outcome is None:
        return JSONResponse(status_code=409, content={"status": "busy", "message": "Analyst Action Alerts is already running."})
    success, msg = outcome
    if success: return JSONResponse(content={"status": "success", "message": msg})
    else: return JSONResponse(status_code=500, content={"status": "error", "message": msg})


@system_router.post("/test-insider-alert")
async def test_insider_alert():
    success, msg = await asyncio.to_thread(run_insider_alert)
    if success: return JSONResponse(content={"status": "success", "message": msg})
    else: return JSONResponse(status_code=500, content={"status": "error", "message": msg})


@system_router.post("/settings/test-yahoo-ipv6")
def test_yahoo_ipv6(request: IPv6TestRequest):
    """
    Diagnostic endpoint to safely verify an IPv6 socket binding.
    Executes a low-latency price fetch against Yahoo Finance edge nodes using curl_cffi.
    """
    ipv6_addr = request.ipv6_address.strip()
    if not ipv6_addr:
        return JSONResponse(status_code=400, content={"status": "error", "message": "IPv6 address cannot be empty."})

    test_session = cffi_requests.Session(impersonate="chrome", interface=ipv6_addr)

    try:
        logger.info("Executing diagnostic IPv6 socket bind test for %s...", ipv6_addr)

        original_request = test_session.request
        def timeout_request(*args, **kwargs):
            kwargs.setdefault('timeout', 10)
            return original_request(*args, **kwargs)
        test_session.request = timeout_request

        from data_sources.yahoo_engine import fetch_diagnostic_history
        df = fetch_diagnostic_history(test_session)

        if not df.empty:
            logger.info("IPv6 Diagnostic Success: Received data payload via %s.", ipv6_addr)
            return JSONResponse(content={
                "status": "success",
                "message": f"Successfully verified stable IPv6 socket connection to Yahoo Finance edge nodes via {ipv6_addr}."
            })
        else:
            logger.warning("IPv6 Diagnostic Warning: Connection succeeded but payload was empty.")
            return JSONResponse(status_code=500, content={
                "status": "error",
                "message": "Connection established, but Yahoo Finance returned empty data. The API endpoint may be restricting responses."
            })

    except Exception as e:
        error_str = str(e)
        logger.error("IPv6 Diagnostic Exception: %s", error_str)

        if "Couldn't bind" in error_str or "bind failed" in error_str.lower() or "assign requested address" in error_str.lower():
            msg = f"Socket binding failed. The address '{ipv6_addr}' is not assigned to any physical or virtual local network interface on this server."
        elif "Network is unreachable" in error_str or "unreachable" in error_str.lower():
            msg = "Network unreachable. The socket bound successfully, but your server lacks an active IPv6 upstream internet gateway."
        elif "Timeout" in error_str or "timeout" in error_str.lower():
            return JSONResponse(status_code=504, content={"status": "error", "message": "Connection timed out. The IPv6 address may be unroutable, blocked by your firewall, or lacks internet access."})
        else:
            msg = "Connection to Yahoo Finance failed during socket negotiation. See the server log for details."

        return JSONResponse(status_code=502, content={"status": "error", "message": msg})

    finally:
        test_session.close()


@system_router.get("/ui-theme.css", response_class=PlainTextResponse)
def ui_theme_css():
    ui = load_config().get("UI_PREFERENCES", {})
    props = " ".join([
        f"--font-size-nav: {ui.get('FONT_SIZE_NAV', 13)}px;",
        f"--font-size-table: {ui.get('FONT_SIZE_TABLE', 12)}px;",
        f"--font-size-dt-table: {ui.get('FONT_SIZE_DT_TABLE', 12)}px;",
        f"--font-size-form: {ui.get('FONT_SIZE_FORM', 12)}px;",
        f"--font-size-btn: {ui.get('FONT_SIZE_BTN', 13)}px;",
        f"--font-size-section: {ui.get('FONT_SIZE_SECTION', 14)}px;",
        f"--font-size-body: {ui.get('FONT_SIZE_BODY', 12)}px;",
        f"--font-size-h1: {ui.get('FONT_SIZE_H1', 32)}px;",
        f"--font-size-h2: {ui.get('FONT_SIZE_H2', 14)}px;",
        f"--font-size-h3: {ui.get('FONT_SIZE_H3', 16)}px;",
        f"--font-size-badge: {ui.get('FONT_SIZE_BADGE', 11)}px;",
        f"--font-size-secondary: {ui.get('FONT_SIZE_SECONDARY', 13)}px;",
        f"--font-size-metric: {ui.get('FONT_SIZE_METRIC', 22)}px;",
        f"--font-size-hero: {ui.get('FONT_SIZE_HERO', 40)}px;",
    ])
    return PlainTextResponse(f":root {{{props}}}", media_type="text/css")


@system_router.get("/settings/network-status")
def get_network_status():
    """Returns the current active route and health status for Yahoo Finance connections."""
    routing = network_routing(load_config(), apply_fault_latch=False)
    ipv6_addr, use_ipv4, use_ipv6 = routing.ipv6_address, routing.use_ipv4, routing.use_ipv6

    if use_ipv4 and use_ipv6:
        routing_mode = "Dual (Round-robin)"
    elif use_ipv6:
        routing_mode = "IPv6 Only"
    else:
        routing_mode = "IPv4 Only"

    if not ipv6_addr or not use_ipv6:
        return JSONResponse(content={
            "status": "success",
            "route": "IPv4 Only",
            "routing_mode": routing_mode,
            "indicator": "green",
            "message": "Using standard IPv4 routing. No IPv6 address is configured or IPv6 is disabled."
        })

    if GLOBAL_IPV6_STATUS["is_failing"]:
        fail_time_str = time_engine.fmt_datetime(datetime.fromtimestamp(GLOBAL_IPV6_STATUS["last_fail_time"], tz=timezone.utc))
        return JSONResponse(content={
            "status": "warning",
            "route": "IPv4 (Failover Rescue Active)",
            "routing_mode": routing_mode,
            "indicator": "yellow",
            "message": "IPv6 routing failed at %s. Traffic is actively being rescued via IPv4 fallback. Last Error: %s" % (fail_time_str, GLOBAL_IPV6_STATUS["last_error"])
        })

    if use_ipv4 and use_ipv6:
        return JSONResponse(content={
            "status": "success",
            "route": "Dual (Round-robin)",
            "routing_mode": routing_mode,
            "indicator": "green",
            "message": "Round-robin load balancing between IPv4 and IPv6 (%s)." % ipv6_addr
        })

    return JSONResponse(content={
        "status": "success",
        "route": "IPv6 Only",
        "routing_mode": routing_mode,
        "indicator": "green",
        "message": "Routing all Yahoo Finance traffic exclusively through IPv6 (%s)." % ipv6_addr
    })


def _known_data_source(source: str) -> Optional[JSONResponse]:
    from data_sources.registry import ADAPTERS
    if source not in ADAPTERS:
        return JSONResponse(status_code=404, content={"status": "error", "message": "Unknown data source."})
    return None


@system_router.get("/data-sources/status")
def get_data_sources_status():
    from data_sources.health import source_status
    from data_sources.providers import provider_status
    try:
        return JSONResponse(content={"status": "success", "sources": source_status(), "providers": provider_status()})
    except Exception as e:
        return _error_500(e)


@system_router.post("/data-sources/collector/run")
@limiter.limit("4/minute")
def trigger_data_source_collector(request: Request, background_tasks: BackgroundTasks):
    """Runs the Data Source Collector now in the background (finviz pages are paced, so a full pass takes minutes)."""
    from data_sources.collector import unavailable
    from scheduling.scheduler_engine import run_data_source_collector_job, run_manual_job
    try:
        busy = job_busy_response("data_source_collector_job")
        if busy:
            return busy
        reason = unavailable()
        if reason:
            return JSONResponse(status_code=409, content={"status": "error", "message": reason + "."})
        background_tasks.add_task(run_manual_job, "data_source_collector_job", run_data_source_collector_job)
        return JSONResponse(content={"status": "success", "message": "Data Source Collector started."})
    except Exception as e:
        return _error_500(e)


@system_router.post("/data-sources/weekly-fundamentals/run")
@limiter.limit("4/minute")
def trigger_weekly_us_fundamentals(request: Request, background_tasks: BackgroundTasks):
    """Runs Weekly US Fundamentals now in the background (up to about 75 minutes of paced finviz requests)."""
    from data_sources.fundamentals_sweep import unavailable
    from scheduling.scheduler_engine import run_manual_job, run_weekly_us_fundamentals_job
    try:
        busy = job_busy_response("weekly_us_fundamentals_job")
        if busy:
            return busy
        reason = unavailable()
        if reason:
            return JSONResponse(status_code=409, content={"status": "error", "message": reason + "."})
        background_tasks.add_task(run_manual_job, "weekly_us_fundamentals_job", run_weekly_us_fundamentals_job)
        return JSONResponse(content={"status": "success", "message": "Weekly US Fundamentals started."})
    except Exception as e:
        return _error_500(e)


@system_router.post("/data-sources/check/run")
@limiter.limit("4/minute")
def trigger_data_source_check(request: Request, background_tasks: BackgroundTasks):
    """Runs the Data Source Check now in the background."""
    from data_sources.check import unavailable
    from scheduling.scheduler_engine import run_data_source_check_job, run_manual_job
    try:
        busy = job_busy_response("data_source_check_job")
        if busy:
            return busy
        reason = unavailable()
        if reason:
            return JSONResponse(status_code=409, content={"status": "error", "message": reason + "."})
        background_tasks.add_task(run_manual_job, "data_source_check_job", run_data_source_check_job)
        return JSONResponse(content={"status": "success", "message": "Data Source Check started."})
    except Exception as e:
        return _error_500(e)


@system_router.get("/data-sources/check/log")
def get_data_source_check_log(
    run_id: Optional[int] = Query(default=None, ge=1),
    ticker: Optional[str] = Query(default=None, min_length=1, max_length=DATA_SOURCE_CHECK_FILTER_MAX_CHARS),
    field: Optional[str] = Query(default=None, min_length=1, max_length=DATA_SOURCE_CHECK_FILTER_MAX_CHARS),
    source: Optional[Literal["yahoo", "lsedata", "finviz"]] = Query(default=None),
    verdict: Optional[Literal["agree", "disagree", "not_compared"]] = Query(default=None),
):
    from data_sources.check import FIELD_LABELS
    from db.data_source_checks import check_log, recent_runs
    try:
        rows = check_log(run_id=run_id, ticker=ticker, field=field, source=source, verdict=verdict)
        for row in rows:
            row["field_label"] = FIELD_LABELS.get(row["field"], row["field"])
        return JSONResponse(content={"status": "success", "rows": rows, "runs": recent_runs(), "fields": FIELD_LABELS})
    except Exception as e:
        return _error_500(e)


@system_router.get("/data-sources/check/disagreements")
def get_data_source_check_disagreements():
    from data_sources.check import FIELD_LABELS, NOTIFICATION_SOURCE
    from db.data_source_checks import open_disagreements
    try:
        rows = open_disagreements(NOTIFICATION_SOURCE)
        for row in rows:
            row["field_label"] = FIELD_LABELS.get(row["field"], row["field"])
        return JSONResponse(content={"status": "success", "rows": rows})
    except Exception as e:
        return _error_500(e)


@system_router.get("/data-sources/{source}/stats")
def get_data_source_stats(source: str):
    from db.data_sources import call_stats
    unknown = _known_data_source(source)
    if unknown:
        return unknown
    return JSONResponse(content={"status": "success", "source": source, "rows": call_stats(source, days=8)})


@system_router.get("/data-sources/{source}/stats/{date_str}")
def get_data_source_stats_detail(source: str, date_str: str):
    from collections import defaultdict
    from db.data_sources import call_log
    from scheduling.scheduler_manifest import job_label

    unknown = _known_data_source(source)
    if unknown:
        return unknown
    try:
        datetime.strptime(date_str, "%Y-%m-%d")
    except ValueError:
        return JSONResponse(status_code=400, content={"status": "error", "message": "Invalid date, expected YYYY-MM-DD."})

    try:
        raw_rows = call_log(source, date_str)
        bucket_jobs: dict = defaultdict(lambda: defaultdict(lambda: {"count": 0, "errors": 0, "lib_errors": 0}))
        for r in raw_rows:
            local_dt = time_engine.to_local(time_engine.parse_stored_utc(r["minute_ts"]))
            bucket_minute = (local_dt.minute // 15) * 15
            bucket_label = local_dt.strftime("%H:") + "%02d" % bucket_minute
            label = job_label(r["job_id"]) if r["job_id"] else "Manual / On-Demand"
            entry = bucket_jobs[bucket_label][label]
            entry["count"] += r["call_count"]
            if r["status"] not in ("ok", "empty"):
                entry["errors"] += r["call_count"]
            entry["lib_errors"] += r["lib_logged_errors"] or 0

        all_buckets = ["%02d:%02d" % (h, m) for h in range(24) for m in (0, 15, 30, 45)]
        job_labels = sorted({label for jobs in bucket_jobs.values() for label in jobs})
        series = {
            label: [bucket_jobs.get(b, {}).get(label, {}).get("count", 0) for b in all_buckets]
            for label in job_labels
        }
        errors_by_bucket = [
            sum(job_counts["errors"] for job_counts in bucket_jobs.get(b, {}).values())
            for b in all_buckets
        ]
        # Tracked separately from errors_by_bucket: the source's library logged these internally (yfinance:
        # "possibly delisted", a 404 on an unsupported quoteSummary module) without raising, and most
        # say nothing about the source; a refusal among them is in errors_by_bucket too.
        lib_logged_errors_by_bucket = [
            sum(job_counts["lib_errors"] for job_counts in bucket_jobs.get(b, {}).values())
            for b in all_buckets
        ]
        return JSONResponse(content={
            "status": "success",
            "source": source,
            "date": date_str,
            "buckets": all_buckets,
            "job_labels": job_labels,
            "series": series,
            "errors_by_bucket": errors_by_bucket,
            "lib_logged_errors_by_bucket": lib_logged_errors_by_bucket,
        })
    except Exception as e:
        return _error_500(e)


@system_router.get("/system/metrics")
def get_system_metrics():
    """Returns a comprehensive diagnostic payload of system hardware, DB, and ML states."""
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()

        def get_cnt(query: str) -> int:
            try:
                cursor.execute(query)
                row = cursor.fetchone()
                return int(row[0]) if row else 0
            except Exception:
                return 0

        total_universe = get_cnt("SELECT COUNT(*) FROM market_universe")
        total_index = get_cnt("SELECT COUNT(*) FROM market_universe WHERE is_index = 1")
        total_ft = get_cnt("SELECT COUNT(*) FROM market_universe WHERE is_freetrade = 1")
        total_sp500 = get_cnt("SELECT COUNT(*) FROM market_universe WHERE is_index = 1 AND index_membership LIKE '%SP500%'")
        total_ftse = get_cnt("SELECT COUNT(*) FROM market_universe WHERE is_index = 1 AND index_membership LIKE '%FTSE100%'")

        coverage = {
            "stock_signals": get_cnt("SELECT COUNT(DISTINCT m.ticker) FROM market_universe m INNER JOIN stock_signals t ON m.ticker = t.ticker WHERE m.is_index = 1"),
            "quant_signals": get_cnt("SELECT COUNT(DISTINCT m.ticker) FROM market_universe m INNER JOIN quant_signals t ON m.ticker = t.ticker WHERE m.is_index = 1"),
            "asset_profiles": get_cnt("SELECT COUNT(DISTINCT m.ticker) FROM market_universe m INNER JOIN asset_profiles t ON m.ticker = t.ticker WHERE m.is_index = 1")
        }

        def get_json_len(path_obj: Path, list_key: str = None) -> int:
            if not path_obj.exists(): return 0
            try:
                with open(path_obj, 'r') as f:
                    data = json.load(f)
                    if isinstance(data, dict) and list_key:
                        return len(data.get(list_key, []))
                    elif isinstance(data, dict):
                        return len(data.keys())
                    elif isinstance(data, list):
                        return len(data)
            except Exception:
                return 0
            return 0

        blacklist_path = DATA_DIR / "freetrade_blacklist.json"
        json_trackers = {
            "portfolio": get_json_len(PORTFOLIO_PATH),
            "watchlist": get_json_len(WATCHLIST_PATH, "watchlist"),
            "blacklist": get_json_len(blacklist_path)
        }

        fundamentals_files = len(list(FUNDAMENTALS_DIR.glob("*.json"))) if FUNDAMENTALS_DIR.exists() else 0

        models_dir = BASE_DIR / "models"
        ml_model_path = models_dir / "ml_ensemble.joblib"

        def get_file_stats(path: Path) -> dict:
            if not path.exists():
                return {"exists": False, "mtime": "Not Found", "size_mb": 0.0}
            mtime = time_engine.fmt_datetime(datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc))
            size_mb = round(path.stat().st_size / (1024 * 1024), 2)
            return {"exists": True, "mtime": mtime, "size_mb": size_mb}

        ensemble_stats = get_file_stats(ml_model_path)

        feature_count = 0
        train_universe_size = 0
        from ml.ml_features import FEATURE_STATS_PATH, load_feature_stats
        f_stats = load_feature_stats(FEATURE_STATS_PATH)
        if f_stats is not None:
            feature_count = len(f_stats["features"])
            train_universe_size = int(f_stats["_meta"].get("train_universe_size") or 0)

        inference_coverage = get_cnt("""
            SELECT COUNT(DISTINCT qs.ticker) FROM quant_signals qs
            WHERE qs.mom_1m IS NOT NULL AND qs.atr_pct IS NOT NULL
              AND qs.rel_strength_5d IS NOT NULL AND qs.rel_strength_20d IS NOT NULL
              AND qs.date = (
                  SELECT MAX(qs2.date) FROM quant_signals qs2
                  WHERE qs2.ticker           = qs.ticker
                    AND qs2.mom_1m           IS NOT NULL
                    AND qs2.atr_pct          IS NOT NULL
                    AND qs2.rel_strength_5d  IS NOT NULL
                    AND qs2.rel_strength_20d IS NOT NULL
              )
        """)
        inference_threshold = max(30, int(0.25 * train_universe_size)) if train_universe_size else 0

        from ml.anomaly_engine import read_trained_at
        from config import ANOMALY_MODELS_DIR
        _stale_cutoff = datetime.now(timezone.utc) - timedelta(days=7)
        anomaly_model_cnt = 0
        anomaly_stale_cnt = 0
        if ANOMALY_MODELS_DIR.exists():
            for _jf in ANOMALY_MODELS_DIR.glob("*.joblib"):
                anomaly_model_cnt += 1
                try:
                    _trained_at = read_trained_at(_jf)
                    if not _trained_at:
                        anomaly_stale_cnt += 1
                        continue
                    _dt = datetime.fromisoformat(_trained_at)
                    if _dt.tzinfo is None:
                        _dt = _dt.replace(tzinfo=timezone.utc)
                    if _dt < _stale_cutoff:
                        anomaly_stale_cnt += 1
                except Exception:
                    anomaly_stale_cnt += 1

        cpu_load = os.getloadavg() if hasattr(os, 'getloadavg') else (0.0, 0.0, 0.0)
        total_disk, used_disk, free_disk = shutil.disk_usage(BASE_DIR)

        def get_dir_size(path: Path):
            if not path.exists(): return 0.0, 0
            files = list(path.glob("*.*"))
            size_mb = sum(f.stat().st_size for f in files if f.is_file()) / (1024 * 1024)
            return round(size_mb, 2), len(files)

        hist_size, hist_cnt = get_dir_size(HISTORICAL_DIR)
        intra_size, intra_cnt = get_dir_size(INTRADAY_DIR)
        db_size = round(os.path.getsize(DB_PATH) / (1024 * 1024), 2) if DB_PATH.exists() else 0.0

        macro_ind_cnt = get_cnt("SELECT COUNT(*) FROM macro_indicators")
        macro_cal_cnt = get_cnt("SELECT COUNT(*) FROM macro_calendar")
        pending_notes = get_cnt("SELECT COUNT(*) FROM system_notifications WHERE is_read = 0")
        sent_notes = get_cnt("SELECT COUNT(*) FROM system_notifications WHERE is_read = 1")

        from db import mcp_audit as db_mcp_audit
        from mcp_server import oauth as mcp_oauth
        mcp_requests, mcp_refused = db_mcp_audit.traffic_counts((datetime.now(timezone.utc) - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S"))

        job_last_runs = get_all_job_last_runs()
        config_key_to_job = CONFIG_KEY_TO_JOB
        scheduler_last_runs = {
            cfg_key: time_engine.fmt_stored_utc((job_last_runs.get(job_id) or {}).get("last_run"), fallback="Never")
            for cfg_key, job_id in config_key_to_job.items()
        }
        scheduler_last_runs_sort = {
            cfg_key: (job_last_runs.get(job_id) or {}).get("last_run") or ""
            for cfg_key, job_id in config_key_to_job.items()
        }
        for auction_job_id in ("macro_auction_job_am", "macro_auction_job_pm", "macro_actuals_job"):
            scheduler_last_runs[auction_job_id] = time_engine.fmt_stored_utc((job_last_runs.get(auction_job_id) or {}).get("last_run"), fallback="Never")
            scheduler_last_runs_sort[auction_job_id] = (job_last_runs.get(auction_job_id) or {}).get("last_run") or ""

        return JSONResponse(content={
            "status": "success",
            "universe": {
                "total": total_universe, "index": total_index, "freetrade": total_ft,
                "sp500": total_sp500, "ftse": total_ftse,
                "coverage": coverage, "json_trackers": json_trackers,
                "fundamentals_files": fundamentals_files
            },
            "ml": {
                "ensemble": ensemble_stats, "feature_count": feature_count,
                "anomaly_model_count": anomaly_model_cnt,
                "anomaly_stale_count": anomaly_stale_cnt,
                "inference_coverage": inference_coverage,
                "train_universe_size": train_universe_size,
                "inference_threshold": inference_threshold
            },
            "infra": {
                "cpu": [round(c, 2) for c in cpu_load],
                "disk_used_gb": round(used_disk / (1024**3), 2),
                "disk_total_gb": round(total_disk / (1024**3), 2),
                "disk_pct": round((used_disk / total_disk) * 100, 1),
                "db_size_mb": db_size,
                "hist_size_mb": hist_size, "hist_cnt": hist_cnt,
                "intra_size_mb": intra_size, "intra_cnt": intra_cnt
            },
            "memory": memory_helpers.sample(),
            "state": {
                "macro_ind": macro_ind_cnt, "macro_cal": macro_cal_cnt,
                "notes_pending": pending_notes, "notes_sent": sent_notes
            },
            "nextcloud_talk": get_nextcloud_talk_today(),
            "mcp": {**mcp_oauth.diagnostics_counts(), "requests_24h": mcp_requests, "refused_24h": mcp_refused},
            "scheduler_last_runs": scheduler_last_runs,
            "scheduler_last_runs_sort": scheduler_last_runs_sort,
            "yahoo_cache": yahoo_engine.get_stats(),
        })
    except Exception as e:
        logger.error("Failed to fetch system metrics: %s", e)
        return _error_500(e)
    finally:
        if conn:
            conn.close()


@system_router.get("/system/fundamentals-freshness")
def get_fundamentals_freshness():
    try:
        from universe.universe_fundamentals_engine import fundamentals_freshness
        return JSONResponse({"status": "success", **fundamentals_freshness()})
    except Exception as e:
        logger.error("Failed to compute fundamentals freshness: %s", e)
        return _error_500(e)


@system_router.get("/system/checks")
def get_system_checks(request: Request):
    from ops.system_check_engine import run_system_checks
    issues = run_system_checks()
    return JSONResponse(content={"status": "success", "issues": issues})


def _yahoo_ok() -> bool:
    # yahoo_engine.get_stats()'s hit_rate_pct is an in-process cache stat that reads 0% right after
    # a restart even when Yahoo itself is perfectly healthy — call_stats() is real call history,
    # so the most recent day decides whether a call brought data. A day with only empty answers
    # (the first calls after midnight UTC) says nothing, so the day before decides.
    from db.data_sources import call_stats
    for row in call_stats("yahoo", days=2):
        if row.get("ok"):
            return True
        if row.get("failed") or row.get("rate_limited"):
            return False
    return False


@system_router.get("/system/market-status")
def api_market_status(background_tasks: BackgroundTasks):
    from ops.system_check_engine import run_system_checks
    issues = run_system_checks()
    # Home Assistant's coordinator polls this endpoint unconditionally every cycle regardless of
    # market hours (see AGENTS.md "Always-on polling") — it's the only endpoint every HA install
    # is guaranteed to hit passively, so it doubles as the Markets registry's background warm-up
    # for installs that never press "Refresh Data" and never have /markets open in a browser tab.
    # Without this, the Markets page's tickers only got warmed by page traffic and stayed stale
    # (visibly "crossed over") between visits — found 2026-07-10.
    stale_tickers = set(proxy_tickers_needing_refresh())
    stale_tickers.update(registry_tickers_needing_refresh(markets_engine.registry_lookup_tickers()))
    if stale_tickers:
        background_tasks.add_task(fetch_and_save_pulse, list(stale_tickers))
    return JSONResponse(content={
        "status": "success",
        "us_market_open": is_exchange_open("NYSE"),
        "uk_market_open": is_exchange_open("LSE"),
        "yahoo_ok": _yahoo_ok(),
        "system_ok": len(issues) == 0,
    })


_NO_RESTART_PREFIXES = ("assets/", "tests/", ".github/")


def _pull_needs_restart(path: str) -> bool:
    """Templates and static files are read from disk per request, so pulled code goes live against the old process's config until it restarts."""
    return not (path.endswith(".md") or path.startswith(_NO_RESTART_PREFIXES))


_SQUASH_PR_SUBJECT = re.compile(r"^(?P<title>.+) \(#(?P<number>\d+)\)$")
_MERGE_PR_SUBJECT = re.compile(r"^Merge pull request #(?P<number>\d+) from ")


def _git_output(*args: str) -> str:
    return subprocess.run(["git", *args], capture_output=True, text=True, timeout=15, cwd=str(BASE_DIR)).stdout


def _pulled_commits(old_head: str) -> tuple[list[str], list[tuple[str, list[str]]]]:
    """Main is squash-merged, so a first-parent commit whose subject ends in '(#N)' is a PR; anything else was committed straight to main."""
    log = _git_output("log", "--first-parent", "--format=%h%x1f%s%x1f%b%x1e", f"{old_head}..HEAD")
    pull_requests, direct = [], []
    for record in log.split("\x1e"):
        fields = record.strip("\n").split("\x1f")
        if len(fields) != 3:
            continue
        sha, subject, body = fields
        squash, merge = _SQUASH_PR_SUBJECT.match(subject), _MERGE_PR_SUBJECT.match(subject)
        if squash:
            pull_requests.append(f"#{squash['number']} {squash['title']}")
        elif merge:
            title = next((line.strip() for line in body.splitlines() if line.strip()), subject)
            pull_requests.append(f"#{merge['number']} {title}")
        else:
            direct.append((f"{sha} {subject}", _git_output("diff", "--name-only", f"{sha}^1", sha).splitlines()))
    return pull_requests, direct


def _pull_summary(old_head: str, changed_files: list[str]) -> str:
    pull_requests, direct = _pulled_commits(old_head)
    lines = [f"Update successful. {len(pull_requests) + len(direct)} commit(s) pulled, {len(changed_files)} file(s) changed."]
    if pull_requests:
        lines += ["", "Pull requests:"] + [f"• {pr}" for pr in pull_requests]
    if direct:
        lines += ["", "Direct commits to main:"]
        for commit, files in direct:
            lines += [f"• {commit}"] + [f"   · {path}" for path in files]
    return "\n".join(lines)


def _held_back_for_models(old_lock: str) -> JSONResponse | None:
    """Plans the pull for a quiet stretch instead when it would change a package the persisted models depend on; None to pull now."""
    incoming = dependency_update.incoming_lock()
    if incoming is None:
        return None
    changes = dependency_update.model_package_changes(old_lock, incoming)
    if not changes:
        return None
    start = dependency_update.schedule(changes)
    return JSONResponse(content={
        "status": "success",
        "message": (
            f"Not pulled yet: this update changes {dependency_update.describe(changes)}, which makes the trained models unusable until they are retrained. "
            f"The Scheduled Dependency Update pulls it, reinstalls the dependencies, restarts the service and retrains the models at {time_engine.fmt_datetime(start)}, "
            "the first stretch long enough for Global Model Training with no other long job planned. Use Apply now to update at once instead."
        ),
        "scheduled_update": {"scheduled_for": time_engine.fmt_datetime(start), "changes": changes},
        "requirements_changed": False,
        "restarting": False,
        "installing": False,
    })


def _merge_model_library_changes(pending: list[dict[str, str]], changes: dict[str, dict[str, str]]) -> list[dict[str, str]]:
    """Pending entries updated with the new changes: the earliest from_version per package, the latest to_version; a package back at its first version is dropped."""
    merged = {entry["package"]: entry for entry in pending}
    for package, change in changes.items():
        earlier = merged.get(package)
        merged[package] = {"package": package, "from_version": earlier["from_version"] if earlier else change["from_version"], "to_version": change["to_version"]}
    return [entry for entry in merged.values() if entry["from_version"] != entry["to_version"]]


@system_router.post("/system/git-pull", dependencies=[Depends(require_step_up)])
def git_pull_update(background_tasks: BackgroundTasks, apply_now: bool = False):
    global _requirements_changed_pending, _model_library_changes_pending
    try:
        lock_path = requirements_lock_path()
        old_lock = (lock_path if lock_path.exists() else BASE_DIR / "requirements.txt").read_text()
        if apply_now:
            dependency_update.clear()
        else:
            held = _held_back_for_models(old_lock)
            if held is not None:
                return held
        old_head = git_head() or ""
        result = subprocess.run(["git", "pull"], capture_output=True, text=True, timeout=15, cwd=str(BASE_DIR))
        if result.returncode != 0:
            logger.error("git pull failed (exit %s): %s", result.returncode, result.stderr.strip())
            return JSONResponse(status_code=500, content={"status": "error", "message": "Git pull failed. See the server log for details."})
        logger.info("git pull: %s", result.stdout.strip())
        diff = subprocess.run(["git", "diff", "--name-only", old_head, "HEAD"], capture_output=True, text=True, timeout=15, cwd=str(BASE_DIR))
        changed_files = diff.stdout.splitlines()
        requirements_changed = lock_path.name in changed_files
        _requirements_changed_pending = _requirements_changed_pending or requirements_changed
        model_library_changes = dependency_update.model_package_changes(old_lock, lock_path.read_text()) if requirements_changed else {}
        if model_library_changes:
            _model_library_changes_pending = _merge_model_library_changes(_model_library_changes_pending, model_library_changes)
            model_library_changes = {c["package"]: c for c in _model_library_changes_pending if c["package"] in model_library_changes}
        if changed_files:
            message = _pull_summary(old_head, changed_files)
        elif old_head and git_head() == old_head:
            message = "Already up to date."
        else:
            message = "Update successful. Please restart the service if required."
        restarting = installing = False
        if any(_pull_needs_restart(path) for path in changed_files):
            from scheduling.scheduler_engine import jobs_blocking_restart
            active = jobs_blocking_restart()
            refusal = None
            if not active:
                installing = _reinstall_needed()
                refusal = _try_queue_restart(background_tasks)
                restarting = refusal is None
            if restarting and installing:
                message += "\n\nInstalling updated dependencies, then restarting the service so the pulled code goes live. This can take several minutes."
            elif restarting:
                message += "\n\nRestarting the service so the pulled code goes live."
            elif _renew_restart_wait():
                message += (f"\n\n⚠️ Not restarted yet: {', '.join(active) or 'a backup restore'} is running. A restart is already waiting and puts the pulled code live when no job is running, "
                            f"for up to {RESTART_WAIT_MAX_SEC // 3600} hours from now. Pages may fail until then.")
            else:
                reason = f"{', '.join(active)} is running." if active else json.loads(refusal.body)["message"]
                message += f"\n\n⚠️ Not restarted: {reason} Pages may fail until the service restarts, so restart it as soon as possible."
        elif changed_files:
            message += "\n\nNo restart needed: only documentation or tests changed."
        if requirements_changed:
            message += "\n\n⚠️ requirements.lock changed — dependencies will be reinstalled automatically before the next restart."
        if model_library_changes:
            message += (
                f"\n\n⚠️ Model libraries changed: {dependency_update.describe(model_library_changes)}. "
                "After restart, affected model retraining "
                "will begin automatically during startup, normally within seconds, and "
                "will run one model family at a time."
            )
        return JSONResponse(content={
            "status": "success",
            "message": message,
            "requirements_changed": requirements_changed,
            "model_library_changes": _model_library_changes_pending if model_library_changes else [],
            "restarting": restarting,
            "installing": installing,
        })
    except Exception as e:
        return _error_500(e)


def _scheduled_update_status() -> dict | None:
    plan = dependency_update.pending()
    if plan is None or plan["scheduled_for"] is None:
        return None
    return {"scheduled_for": time_engine.fmt_datetime(plan["scheduled_for"]), "changes": dependency_update.describe(plan["changes"])}


@system_router.get("/system/active-jobs")
def get_active_jobs_status():
    from scheduling.scheduler_engine import get_active_job_average_durations, get_active_jobs, jobs_blocking_restart, restore_in_progress
    jobs = get_active_jobs()
    current_head = git_head()
    return JSONResponse(content={
        "status": "success",
        "active_jobs": jobs,
        "active_job_avg_sec": get_active_job_average_durations(),
        "busy": bool(jobs),
        "restart_blocked_by": jobs_blocking_restart(),
        "restore_in_progress": restore_in_progress(),
        "boot_id": _BOOT_ID,
        "restart_pending": bool(_RUNNING_HEAD and current_head and _RUNNING_HEAD != current_head),
        "requirements_changed_pending": _reinstall_needed(),
        "dependency_install": dict(_dependency_install),
        "model_library_changes": _model_library_changes_pending,
        "scheduled_dependency_update": _scheduled_update_status(),
    })


@system_router.post("/system/restart", dependencies=[Depends(require_step_up)])
def restart_system(background_tasks: BackgroundTasks):
    from scheduling.scheduler_engine import jobs_blocking_restart
    active = jobs_blocking_restart()
    if active:
        names = ", ".join(active)
        if _renew_restart_wait():
            message = (f"A restart is already waiting because {names} is running. It restarts the service when no job is running, "
                       f"for up to {RESTART_WAIT_MAX_SEC // 3600} hours from now. Use Force Restart to cut the job off.")
        else:
            message = f"Cannot restart: {names} is currently running. Wait for it to finish, or use Force Restart to cut it off."
        return JSONResponse(status_code=409, content={"status": "busy", "message": message})
    return _queue_restart(background_tasks, "Restart signal sent. The dashboard will be back online in ~5-10 seconds.")


@system_router.post("/system/force-restart", dependencies=[Depends(require_step_up)])
def force_restart_system(background_tasks: BackgroundTasks):
    return _queue_restart(background_tasks, "Force restart signal sent. The dashboard will be back online in ~5-10 seconds.", force=True)


@system_router.post("/system/terminate-jobs", dependencies=[Depends(require_step_up)])
def terminate_active_jobs():
    from scheduling.scheduler_engine import get_active_jobs, force_clear_active_jobs
    cleared = get_active_jobs()
    force_clear_active_jobs()
    names = list(cleared.keys())
    return JSONResponse(content={"status": "success", "terminated": names})


def _mcp_host_overlap(incoming: dict) -> bool:
    if "MCP_PUBLIC_HOST" not in incoming and "ALLOWED_HOSTS" not in incoming:
        return False
    stored = load_config()
    host = incoming.get("MCP_PUBLIC_HOST", stored.get("MCP_PUBLIC_HOST"))
    allowed = incoming.get("ALLOWED_HOSTS", stored.get("ALLOWED_HOSTS"))
    if (host, allowed) == (stored.get("MCP_PUBLIC_HOST"), stored.get("ALLOWED_HOSTS")):
        return False
    return mcp_public_host_overlaps_allowed_hosts(host, allowed)


@system_router.post("/settings", dependencies=[Depends(require_step_up)])
def save_settings(config: SettingsConfig):
    try:
        incoming_data = config.model_dump(exclude_none=True)
        if _mcp_host_overlap(incoming_data):
            return JSONResponse(status_code=422, content={
                "status": "error",
                "message": "MCP_PUBLIC_HOST cannot be a host name the dashboard is served on (ALLOWED_HOSTS, localhost or 127.0.0.1): that host would answer only the MCP routes.",
            })
        problem = window_schedule_problem(incoming_data.get("SCHEDULING", {}), merged_settings(incoming_data))
        if problem:
            return JSONResponse(status_code=422, content={"status": "error", "message": problem})
        if incoming_data.get("GHOSTFOLIO_ENABLED") is False:
            incoming_data["GHOSTFOLIO_ACCOUNTS"] = {"discovered": [], "active": []}
            scheduling = incoming_data.setdefault("SCHEDULING", {})
            scheduling["GHOSTFOLIO_SYNC"] = {**scheduling.get("GHOSTFOLIO_SYNC", {}), "ENABLED": False}
            purge_ghostfolio_files()
        update_config_atomic(incoming_data)
        reload_scheduler()
        _configure_file_logging(load_config())
        return JSONResponse(content={"status": "success", "message": "Settings saved successfully."})
    except Exception as e:
        return _error_500(e)


@system_router.get("/notifications/latest")
def get_latest_notifications(last_id: int = 0):
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT id, message_type, message_text, timestamp FROM system_notifications WHERE id > ? AND is_read = 0 ORDER BY id ASC",
            (last_id,)
        )
        rows = cursor.fetchall()
        notifications = []
        for row in rows:
            notifications.append({
                "id": row["id"],
                "type": row["message_type"],
                "text": row["message_text"],
                "timestamp": time_engine.fmt_stored_utc(row["timestamp"], fallback=""),
            })
        return JSONResponse(content={"status": "success", "notifications": notifications})
    except Exception as e:
        return _error_500(e)
    finally:
        if conn:
            conn.close()


@system_router.get("/system/scheduler-jobs/{job_id}/runs")
def get_scheduler_job_runs(job_id: str):
    if _resolve_manifest(job_id) is None:
        return JSONResponse(
            status_code=404,
            content={"status": "error", "message": "Scheduled job not found."},
        )

    runs = get_job_run_history(job_id)
    for run in runs:
        run["started_at_display"] = time_engine.fmt_stored_utc(run["started_at"])
        run["finished_at_display"] = time_engine.fmt_stored_utc(run["finished_at"])
        run["duration_sec"] = round(run["duration_sec"], 3)

    return JSONResponse(content={
        "status": "success",
        "job_id": job_id,
        "job_label": job_label(job_id),
        "runs": runs,
    })


@system_router.get("/workflow-monitor/status")
def get_workflow_monitor_status():
    try:
        graph = build_workflow_graph()
        conflicts = detect_workflow_conflicts(graph)

        for node in graph["nodes"]:
            node["last_run_display"] = time_engine.fmt_stored_utc(node.get("last_run"))
            node["next_run_display"] = time_engine.fmt_stored_utc(node.get("next_run"))

        return JSONResponse(content={
            "status": "success",
            "nodes": graph["nodes"],
            "edges": graph["edges"],
            "conflicts": conflicts,
        })
    except Exception as e:
        return _error_500(e)


_OVERRIDE_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


@system_router.get("/workflow-monitor/timeline")
def get_job_scheduling_timeline(
    start: date | None = None,
    days: int = Query(7, ge=1, le=14),
    overrides: str | None = Query(None, max_length=TIMELINE_OVERRIDES_MAX_CHARS),
):
    parsed: dict[str, str] = {}
    if overrides:
        try:
            parsed = json.loads(overrides)
        except ValueError:
            parsed = None
        if not isinstance(parsed, dict) or not all(isinstance(k, str) and isinstance(v, str) and _OVERRIDE_TIME_RE.match(v) for k, v in parsed.items()):
            return JSONResponse(status_code=422, content={"status": "error", "message": "overrides must map job ids to HH:MM times."})
    try:
        start_utc = timeline_window_start(start)
        timeline = build_schedule_timeline(start_utc, timeline_days(start_utc, days), parsed)
        return JSONResponse(content={"status": "success", **timeline})
    except Exception as e:
        return _error_500(e)


@system_router.get("/workflow-monitor/resolve")
def get_schedule_conflict_resolution():
    try:
        return JSONResponse(content={"status": "success", **resolve_schedule_conflicts()})
    except Exception as e:
        return _error_500(e)


@system_router.post("/notifications/mark-read")
def mark_notifications_read():
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("UPDATE system_notifications SET is_read = 1 WHERE is_read = 0")
        conn.commit()
        return JSONResponse(content={"status": "success", "message": "All notifications marked as read."})
    except Exception as e:
        return _error_500(e)
    finally:
        if conn:
            conn.close()


@system_router.post("/notifications/purge")
def purge_all_notifications():
    """
    Purges all historical notifications from the SQLite database.
    """
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("DELETE FROM system_notifications")
        conn.commit()
        return JSONResponse(content={"status": "success", "message": "All notifications purged successfully."})
    except Exception as e:
        logger.error("Failed to purge notifications: %s", e)
        return _error_500(e)
    finally:
        if conn:
            conn.close()
