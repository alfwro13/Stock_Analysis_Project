import re

# `label` MUST match how the job is named in the Settings GUI (panel/card header) so
# the same wording is searchable in both places — never use code-style names here.
# Jobs that share one Settings panel use that panel's name plus a parenthetical.
JOB_GRAPH: dict[str, dict] = {
    "cached_navigation_source": {"label": "Cached Navigation", "category": "manual", "engine": "pages/page_routes_portfolio.py / pages/page_routes_stock.py", "produces": ["market_pulse_cache", "historical_parquet", "intraday_parquet", "data_source_stores"], "consumes": ["portfolio", "watchlist_items", "stock_signals", "data_source_stores", "market_pulse_cache", "historical_parquet", "intraday_parquet", "yahoo_price_data", "lsedata_data", "finviz_data", "price_repairs"], "non_job": True, "settings_anchor": None},
    "price_repair_source": {"label": "Repair Data", "category": "manual", "engine": "ops/price_repair_engine.py", "produces": ["price_repairs", "historical_parquet", "quant_signals", "stock_signals", "score_history", "xray_caches", "portfolio_heat_index", "ticker_risk_contribution", "account_performance_cache"], "consumes": ["historical_parquet", "yahoo_price_data", "portfolio"], "non_job": True, "settings_anchor": None},
    "refresh_values_source": {"label": "Refresh Values", "category": "manual", "engine": "data_engine.py", "produces": ["asset_profiles", "intraday_parquet", "historical_parquet", "fundamentals", "quant_signals", "stock_signals", "ml_predictions", "tail_risk", "sentiment", "market_pulse_cache", "news_articles", "forensic_quarterly_cache", "forensic_scores", "reverse_dcf", "data_source_stores"], "consumes": ["data_source_stores", "yahoo_price_data", "lsedata_data", "finviz_data", "ml_model", "news_articles", "lsedata_statements"], "non_job": True, "settings_anchor": None},
    # External data sources — not scheduled jobs; rendered with distinct styling in the graph.
    "yahoo_finance_source":           {"label": "Yahoo Finance",                                  "category": "external",    "engine": "data_sources/yahoo_engine.py",               "produces": ["yahoo_price_data"],                                           "consumes": [],                                                                   "settings_anchor": "data-sources-card"},
    "finviz_source":                  {"label": "Finviz",                                         "category": "external",    "engine": "data_sources/finviz.py",                     "produces": ["finviz_data"],                                                "consumes": [],                                                                   "settings_anchor": "data-sources-card"},
    "lsedata_source":                 {"label": "LSE Data (London Strategic Edge)",               "category": "external",    "engine": "data_sources/lsedata.py",                    "produces": ["lsedata_data"],                                               "consumes": [],                                                                   "settings_anchor": "data-sources-card"},
    # Not a job: one thread holding LSE Data's websockets open while prices are looked at, or for whole sessions (LIVE_PRICE_STREAM).
    "live_price_stream_source":       {"label": "Live Price Stream",                              "category": "manual",      "engine": "markets/live_price_stream.py",               "produces": ["market_pulse_cache"],                                         "consumes": ["lsedata_data", "portfolio", "watchlist_items"],                     "non_job": True, "settings_anchor": "data-sources-card"},
    "google_finance_source":          {"label": "Google Finance",                                 "category": "external",    "engine": "news/gfetcher/client.py",       "produces": ["google_finance_news"],                                        "consumes": [],                                                                   "settings_anchor": None},

    # MCP Server (mcp_server/, mounted at /mcp) — an external client that reads Dashboard artifacts and writes only its logs, the confirmed Watchlist and Position Target changes, and the live quotes get_ticker_snapshot, get_holdings and get_accounts fetch; the id is a code name, the label is what the operator sees.
    "mcp_server_source":       {"label": "MCP Server",                                     "category": "external",    "engine": "mcp_server/",                   "produces": ["mcp_audit_log", "mcp_problem_log", "mcp_report_log", "mcp_oauth_requests", "mcp_write_log", "watchlist_items", "holding_price_limits", "watchlist_target_changes", "market_pulse_cache", "intraday_monitors", "asset_profiles", "intraday_parquet", "historical_parquet", "fundamentals", "quant_signals", "stock_signals", "ml_predictions", "tail_risk", "sentiment", "news_articles", "forensic_quarterly_cache", "forensic_scores", "reverse_dcf", "data_source_stores"],                                                           "consumes": ["account_performance_cache", "universe_market_caps", "portfolio", "pension_account_data", "house_account_data", "market_pulse_cache", "stock_signals", "asset_profiles", "xray_caches", "portfolio_heat_index", "ticker_risk_contribution", "market_regimes", "macro_regimes", "treasury_auction_results", "fear_greed_history", "investment_policy", "quant_signals", "fundamentals", "ml_predictions", "watchlist_items", "yahoo_price_data", "finviz_data", "system_notifications", "trap_monitor_results", "news_articles", "pattern_detection_results", "pattern_detection_history", "trap_phase_history", "score_history", "earnings_volatility_history", "historical_parquet", "macro_calendar", "holding_price_limits", "market_universe", "earnings_volatility", "sector_relative_momentum_results", "reverse_dcf", "portfolio_heat_index_history", "buy_recommendation_history", "watchlist_target_changes", "price_hmm_states", "market_stress_states", "account_value_history", "account_transactions", "intraday_monitor_results", "tail_risk", "sentiment", "ml_model", "lsedata_data", "lsedata_statements", "seasonal_window_stats", "data_source_stores", "insider_transactions", "analyst_actions", "sector_performance"], "settings_anchor": None},
    "investment_policy_source":       {"label": "MCP Investment Policy",                            "category": "manual",      "engine": "mcp_server/",                   "produces": ["investment_policy"],                                          "consumes": [],                                                                   "non_job": True, "settings_anchor": None},

    # Built-in Accounts — not scheduled jobs either; the data originates from the operator
    # hand-entering transactions/prices rather than a job run, but it still flows into the
    # same downstream artifacts (e.g. "portfolio") so it must appear on the graph too.
    "manual_account_entry_source":    {"label": "Manual Account Entry",                           "category": "manual",      "engine": "accounts/accounts_engine.py",   "produces": ["manual_account_entries"],                                     "consumes": [],                                                                   "non_job": True, "settings_anchor": None},
    "trading_accounts_node":          {"label": "Trading Account(s)",                             "category": "manual",      "engine": "accounts/accounts_engine.py",   "produces": ["portfolio", "watchlist_target_changes"],                                                  "consumes": ["manual_account_entries", "account_autotopup_pending"],              "non_job": True, "settings_anchor": None},
    "pension_accounts_node":          {"label": "Pension Account(s)",                              "category": "manual",      "engine": "accounts/accounts_engine.py",   "produces": ["pension_account_data"],                                       "consumes": ["manual_account_entries", "account_reminder_pending"],               "non_job": True, "settings_anchor": None},
    "house_accounts_node":            {"label": "House Account(s)",                                "category": "manual",      "engine": "accounts/accounts_engine.py",   "produces": ["house_account_data"],                                         "consumes": ["manual_account_entries"],                                           "non_job": True, "settings_anchor": None},
    "position_targets_source":        {"label": "Position Targets",                               "category": "manual",      "engine": "api/routes_accounts.py",        "produces": ["holding_price_limits", "watchlist_target_changes"],                                       "consumes": ["portfolio", "watchlist_items"],                                     "non_job": True, "settings_anchor": None},

    "ghostfolio_sync_job":            {"label": "Ghostfolio Sync",                                "category": "data",        "engine": "accounts/ghostfolio_sync.py",   "produces": ["portfolio"],                                                  "consumes": [],                                                                   "settings_anchor": "ghostfolio-integration-card"},
    "freetrade_sync_job":             {"label": "Freetrade Broker Integration",                   "category": "data",        "engine": "accounts/freetrade_engine.py",  "produces": ["market_universe", "portfolio", "freetrade_listings"],      "consumes": [],                                                                   "settings_anchor": "market-universe-card"},
    # started by the Freetrade sync (or Run Enrichment Now) on its own thread, outside Active Jobs, so slow paced page requests never hold back a restart.
    "freetrade_enrichment_source":    {"label": "Freetrade Data Enrichment",                      "category": "manual",      "engine": "accounts/freetrade_engine.py",  "produces": ["market_universe", "freetrade_listings"],                   "consumes": ["market_universe", "freetrade_listings"],                         "non_job": True, "settings_anchor": "market-universe-card"},
    "index_scraper_job":              {"label": "Index Constituents Scraper",                     "category": "data",        "engine": "markets/index_engine.py",               "produces": ["index_constituents"],                                         "consumes": [],                                                                   "settings_anchor": "market-universe-card"},
    "universe_routine_job":           {"label": "Weekend Universe Routine",                       "category": "universe",    "engine": "universe/universe_engine.py",   "produces": ["market_universe", "quant_signals", "sentiment", "ml_features"], "consumes": ["historical_parquet", "index_constituents", "news_articles"],            "settings_anchor": "market-universe-card"},
    "universe_deep_sync_job":         {"label": "Universe Deep Sync Pipeline",                    "category": "universe",    "engine": "universe/universe_deep_sync_engine.py", "produces": ["fundamentals", "quant_signals", "ml_predictions", "tail_risk"], "consumes": ["market_universe", "historical_parquet", "ml_model", "yahoo_price_data", "lsedata_data", "data_source_stores"], "settings_anchor": "market-universe-card"},
    "fundamentals_profiler_job":      {"label": "Fundamentals Data Profiler",                     "category": "data",        "engine": "universe/profile_engine.py",    "produces": ["fundamentals", "asset_profiles", "data_source_stores"],                             "consumes": ["market_universe", "yahoo_price_data", "lsedata_data", "finviz_data", "portfolio", "watchlist_items"],                              "settings_anchor": "market-universe-card"},
    "data_source_collector_job":      {"label": "Data Source Collector",                          "category": "data",        "engine": "data_sources/collector.py",          "produces": ["data_source_stores", "historical_parquet", "lsedata_statements", "stock_signals", "forensic_scores"],                  "consumes": ["finviz_data", "lsedata_data", "yahoo_price_data", "portfolio", "watchlist_items", "historical_parquet", "forensic_quarterly_cache", "fundamentals"],  "settings_anchor": "data-sources-card"},
    "data_source_check_job":          {"label": "Data Source Check",                              "category": "data",        "engine": "data_sources/check.py",              "produces": ["data_source_checks"],                                         "consumes": ["data_source_stores", "lsedata_data", "stock_signals", "historical_parquet", "portfolio", "watchlist_items"],  "settings_anchor": "data-sources-card"},
    "overnight_quant_scan_job":       {"label": "Daily Quant Screener (Portfolio & Watchlist)",   "category": "quant",       "engine": "quant/quant_engine.py",               "produces": ["quant_signals", "tail_risk", "earnings_drift_predictions"],  "consumes": ["historical_parquet"],                                               "settings_anchor": "automation-schedulers-card"},
    "quant_analysis_job":             {"label": "Quantamental Analysis Engine",                   "category": "quant",       "engine": "quant/quant_signals.py",              "produces": ["historical_parquet", "stock_signals", "quant_signals", "market_regimes", "price_hmm_states", "market_stress_states", "macro_regimes", "etf_holdings_cache", "fundamentals", "fundamentals_refresh_runs", "reverse_dcf", "forensic_quarterly_cache", "universe_market_caps"], "consumes": ["portfolio", "stock_signals", "macro_indicators", "yahoo_price_data", "price_repairs", "market_universe", "forensic_quarterly_cache", "data_source_stores", "lsedata_statements", "lsedata_data"], "settings_anchor": "automation-schedulers-card"},
    "sector_performance_job":         {"label": "Sector & Industry Performance",                  "category": "data",        "engine": "markets/sector_performance_engine.py", "produces": ["sector_performance"],                                         "consumes": ["finviz_data", "asset_profiles"],                                   "settings_anchor": "markets-registry-card"},
    "seasonality_job":                {"label": "Seasonal Windows",                               "category": "data",        "engine": "markets/seasonality_engine.py", "produces": ["seasonal_history_parquet", "seasonal_window_stats"],          "consumes": ["yahoo_price_data"],                                                 "settings_anchor": "seasonality-settings"},
    "weekend_earnings_vol_scan_job":  {"label": "Earnings Volatility Engine",                     "category": "quant",       "engine": "risk/earnings_vol_engine.py",        "produces": ["earnings_volatility", "earnings_volatility_history"],        "consumes": ["historical_parquet", "yahoo_price_data", "finviz_data"],                           "settings_anchor": "automation-schedulers-card"},
    "earnings_vol_retry_job":         {"label": "Earnings Volatility Retry",                      "category": "quant",       "engine": "risk/earnings_vol_engine.py",        "produces": ["earnings_volatility", "earnings_volatility_history"],        "consumes": ["historical_parquet", "yahoo_price_data", "finviz_data"],                           "settings_anchor": "automation-schedulers-card"},
    "ml_backfill_job":                {"label": "Historical Data Backfill & Sync",                "category": "ml",          "engine": "ml/ml_backfill_engine.py",         "produces": ["ml_features"],                                                "consumes": ["historical_parquet", "quant_signals"],                              "settings_anchor": "ml-ai-card"},
    "ml_training_job":                {"label": "Global Model Training (Walk-Forward)",           "category": "ml",          "engine": "ml/ml_training_engine.py",         "produces": ["ml_model"],                                                   "consumes": ["ml_features"],                                                      "settings_anchor": "ml-ai-card"},
    "ml_inference_job":               {"label": "Daily ML Inference",                             "category": "ml",          "engine": "ml/ml_inference_engine.py",        "produces": ["ml_predictions", "predicted_movers_history", "quant_signals", "buy_recommendation_history"], "consumes": ["quant_signals", "ml_model", "historical_parquet", "stock_signals", "pattern_detection_results", "market_regimes", "portfolio", "watchlist_items"],                                      "settings_anchor": "ml-ai-card"},
    "anomaly_training_job":           {"label": "Isolation Forest Anomaly Detection",             "category": "ml",          "engine": "ml/anomaly_engine.py",             "produces": ["anomaly_models"],                                             "consumes": ["historical_parquet"],                                               "settings_anchor": "ml-ai-card"},
    "xray_risk_cache_job":            {"label": "Portfolio X-ray Risk Cache",                     "category": "risk",        "engine": "risk/xray_engine.py",                "produces": ["xray_caches"],                                                "consumes": ["historical_parquet", "portfolio", "yahoo_price_data"],              "settings_anchor": "automation-schedulers-card"},
    "risk_orchestrator_job":          {"label": "Risk Orchestrator Scan",                         "category": "risk",        "engine": "risk/risk_orchestrator_engine.py",   "produces": ["portfolio_heat_index", "ticker_risk_contribution", "portfolio_heat_index_history"],          "consumes": ["xray_caches", "quant_signals", "stock_signals", "portfolio"],       "settings_anchor": "risk-orchestrator-card"},
    "risk_orchestrator_digest_job":   {"label": "Risk Orchestrator Daily Rollup",                 "category": "risk",        "engine": "risk/risk_orchestrator_engine.py",   "produces": [],                                                             "consumes": ["portfolio_heat_index", "atr_stop_history"],                        "settings_anchor": "risk-orchestrator-card"},
    "sentiment_scan_job":             {"label": "NLP Market Sentiment Engine",                    "category": "sentiment",   "engine": "news/huggingface_engine.py",         "produces": ["sentiment"],                                                  "consumes": ["news_articles"],                                                    "settings_anchor": "ml-ai-card"},
    "news_feed_job":                  {"label": "News Feed",                                      "category": "sentiment",   "engine": "news/news_feed_engine.py",           "produces": ["news_articles", "sentiment"],                                 "consumes": ["yahoo_price_data"],                                                 "settings_anchor": "news-rss-card"},
    "gfetcher_job":                   {"label": "Google News Fetcher",                            "category": "sentiment",   "engine": "news/gfetcher/",                "produces": ["news_articles", "sentiment"],                                 "consumes": ["google_finance_news", "portfolio", "watchlist_items", "asset_profiles"],             "settings_anchor": "news-rss-card"},
    "finviz_news_job":                {"label": "Finviz News Fetcher",                            "category": "sentiment",   "engine": "news/finviz_news.py",            "produces": ["news_articles", "sentiment"],                                 "consumes": ["finviz_data", "portfolio", "watchlist_items", "data_source_stores"], "settings_anchor": "news-rss-card"},
    "gfetcher_probe_source":          {"label": "Google News Fetcher (Symbol Probe)",             "category": "manual",      "engine": "news/gfetcher/pipeline.py",     "produces": ["gfetcher_symbol_map"],                                        "consumes": ["google_finance_news", "portfolio", "watchlist_items", "asset_profiles"],             "non_job": True, "settings_anchor": "news-rss-card"},
    "market_sentiment_job":           {"label": "Market Sentiment (Fear & Greed)",                "category": "alert",       "engine": "news/sentiment_engine.py",           "produces": ["fear_greed_history"],                                         "consumes": ["sentiment", "market_regimes"],                                      "settings_anchor": "alerts-briefings-card"},
    "cb_nlp_alert_job":               {"label": "Central Bank NLP Alert",                         "category": "alert",       "engine": "news/huggingface_engine.py",         "produces": [],                                                             "consumes": ["macro_calendar"],                                                   "settings_anchor": "ml-ai-card"},
    "macro_calendar_job":             {"label": "Macroeconomic Automation Schedulers (Calendar)", "category": "macro",       "engine": "macro/macro_calendar_engine.py",      "produces": ["macro_calendar", "market_regimes"],                           "consumes": ["macro_ai_models", "macro_indicators", "lsedata_data"],                                                                   "settings_anchor": "macro-data-card"},
    "macro_data_job":                 {"label": "Macroeconomic Automation Schedulers (Data)",     "category": "macro",       "engine": "macro/macro_data_engine.py",          "produces": ["macro_indicators"],                                           "consumes": [],                                                                   "settings_anchor": "macro-data-card"},
    "macro_model_training_job":       {"label": "Macroeconomic Automation Schedulers (Model Training)", "category": "macro",  "engine": "macro/macro_ai_engine.py",            "produces": ["macro_ai_models"],                                           "consumes": ["macro_calendar", "macro_indicators"],                               "settings_anchor": "macro-data-card"},
    "macro_actuals_job":              {"label": "Macro Actuals Fill",                             "category": "macro",       "engine": "macro/macro_actuals_engine.py",       "produces": ["macro_calendar"],                                             "consumes": ["macro_calendar", "lsedata_data"],                                                   "settings_anchor": "macro-data-card"},
    "earnings_alert_job":             {"label": "Portfolio Earnings Alerts",                      "category": "alert",       "engine": "alerts/earnings_engine.py",            "produces": [],                                                             "consumes": ["portfolio", "yahoo_price_data"],                                    "settings_anchor": "alerts-briefings-card"},
    "mcp_pairing_window_check_job":   {"label": "MCP Pairing Window Check",                       "category": "alert",       "engine": "mcp_server/oauth.py",           "produces": [],                                                             "consumes": ["mcp_oauth_requests"],                                               "settings_anchor": "mcp-server-card"},
    "insider_alert_job":              {"label": "Insider Trading Alerts",                         "category": "alert",       "engine": "alerts/insider_engine.py",             "produces": ["insider_transactions"],                                        "consumes": ["data_source_stores", "portfolio", "watchlist_items", "yahoo_price_data"],                                    "settings_anchor": "alerts-briefings-card"},
    "analyst_alert_job":              {"label": "Analyst Action Alerts",                          "category": "alert",       "engine": "alerts/analyst_engine.py",             "produces": ["analyst_actions"],                                        "consumes": ["data_source_stores", "portfolio", "watchlist_items", "yahoo_price_data"],                                    "settings_anchor": "alerts-briefings-card"},
    "intraday_orchestrator_job":      {"label": "Crash & Moonshot Alerts",                        "category": "intraday",    "engine": "alerts/intraday_orchestrator.py",      "produces": ["intraday_parquet", "market_pulse_cache", "account_performance_cache", "intraday_volume_coverage", "holding_price_limits", "watchlist_target_changes"],  "consumes": ["yahoo_price_data", "lsedata_data", "etf_holdings_cache", "holding_price_limits"],   "settings_anchor": "crash-moonshot-card"},
    "intraday_dip_scan_job":          {"label": "Dip Radar — Intraday Bottom Finder",             "category": "intraday",    "engine": "alerts/intraday_bottom_engine.py",     "produces": ["intraday_monitor_results", "market_pulse_cache"],             "consumes": ["intraday_parquet", "intraday_monitors"],                                                 "settings_anchor": "dip-radar-settings-card"},
    "intraday_dip_reset_lse_job":     {"label": "Dip Radar — Intraday Bottom Finder (LSE reset)", "category": "intraday",    "engine": "alerts/intraday_bottom_engine.py",     "produces": ["intraday_monitor_results"],                                   "consumes": [],                                                                   "settings_anchor": "dip-radar-settings-card"},
    "intraday_dip_reset_nyse_job":    {"label": "Dip Radar — Intraday Bottom Finder (NYSE reset)","category": "intraday",    "engine": "alerts/intraday_bottom_engine.py",     "produces": ["intraday_monitor_results"],                                   "consumes": [],                                                                   "settings_anchor": "dip-radar-settings-card"},
    "ai_contagion_job":               {"label": "AI Sector Contagion Monitor",                    "category": "intraday",    "engine": "alerts/ai_contagion_engine.py",        "produces": ["ai_contagion_snapshots"],                                     "consumes": ["intraday_parquet"],                                                 "settings_anchor": "ai-contagion-card"},
    "trap_monitor_job":               {"label": "Market Trap & Recovery Monitor",                 "category": "intraday",    "engine": "alerts/bull_bear_trap_engine.py",      "produces": ["trap_monitor_results"],  "consumes": ["historical_parquet"],                                               "settings_anchor": "trap-monitor-card"},
    "trap_accuracy_fill_job":         {"label": "Market Trap & Recovery Monitor (accuracy fill)", "category": "intraday",    "engine": "alerts/bull_bear_trap_engine.py",      "produces": ["trap_phase_history"],                                         "consumes": ["trap_phase_history", "historical_parquet"],                         "settings_anchor": "trap-monitor-card"},
    "etf_predictor_actual_fill_job":  {"label": "ETF Price Predictors (actual fill)",             "category": "predictor",   "engine": "ml/etf_predictor_engine.py",       "produces": ["etf_predictions"],                                            "consumes": ["etf_predictions"],                                                  "settings_anchor": "tools-card"},
    "maintenance_job":                {"label": "Database & File Maintenance",                    "category": "maintenance", "engine": "ops/maintenance_engine.py",         "produces": ["watchlist_items", "ticker_notes", "watchlist_target_changes"],                                "consumes": ["watchlist_items", "ticker_notes", "mcp_audit_log", "mcp_problem_log", "mcp_report_log", "mcp_write_log", "nextcloud_talk_stats", "fundamentals_refresh_runs", "portfolio_heat_index_history", "buy_recommendation_history", "watchlist_target_changes", "data_source_checks"],                                                              "settings_anchor": "diagnostics-panel"},
    "system_check_job":               {"label": "System Configuration Check",                     "category": "maintenance", "engine": "ops/system_check_engine.py",        "produces": [],                                                             "consumes": [],                                                                   "settings_anchor": "diagnostics-panel"},
    "etf_predictor_dynamic":          {"label": "ETF Price Predictors",                           "category": "predictor",   "engine": "ml/etf_predictor_engine.py",       "produces": ["etf_predictions"],                                            "consumes": [],                        "dynamic": True,                          "settings_anchor": "tools-card"},
    "bubble_radar_job":               {"label": "Bubble Radar Scan",                              "category": "quant",       "engine": "risk/bubble_radar_engine.py",        "produces": ["bubble_radar_metrics", "bubble_radar_history"],               "consumes": ["quant_signals", "stock_signals", "macro_indicators", "yahoo_price_data", "finviz_data"],               "settings_anchor": "tools-card"},
    "pairs_spread_monitor_job":       {"label": "Pairs Spread Monitor",                           "category": "quant",       "engine": "tools/pairs_spread_engine.py",        "produces": ["pairs_spread_results"],                                       "consumes": ["historical_parquet", "portfolio", "stock_signals"],                 "settings_anchor": "tools-card"},
    "sector_relative_momentum_job":   {"label": "Sector-Relative Momentum",                       "category": "quant",       "engine": "quant/sector_relative_momentum_engine.py", "produces": ["sector_relative_momentum_results"],                       "consumes": ["historical_parquet", "stock_signals"],                              "chained_from": "quant_analysis_job", "settings_anchor": "sector-relative-momentum-card"},
    "stable_shortlist_job":           {"label": "Stable Shortlist",                               "category": "quant",       "engine": "backtesting/stable_shortlist_engine.py",    "produces": ["stable_shortlist_snapshots"],                                 "consumes": ["quant_signals", "ml_predictions", "portfolio", "stock_signals"],    "settings_anchor": "stable-shortlist-card"},

    # Pairs Spread Monitor's Universe scope — not a scheduled job; an operator-triggered,
    # on-demand-only full market-universe correlation scan (too expensive to run nightly).
    "pairs_spread_universe_source":   {"label": "Pairs Spread Monitor (Universe)",                "category": "manual",      "engine": "tools/pairs_spread_engine.py",        "produces": ["pairs_spread_results"],                                       "consumes": ["historical_parquet", "market_universe", "stock_signals"],           "non_job": True, "settings_anchor": None},
    "pattern_detection_backfill_source": {"label": "Pattern Detection (historical backfill)",   "category": "manual",      "engine": "patterns/pattern_detection_engine.py",   "produces": ["pattern_detection_history"],                                  "consumes": ["historical_parquet", "portfolio"],                                  "non_job": True, "settings_anchor": "tools-card"},
    "market_regime_hmm_source":       {"label": "Market Regime (HMM)",                            "category": "manual",      "engine": "macro/regime_engine.py",              "produces": ["market_regimes", "price_hmm_states"],                                             "consumes": ["yahoo_price_data"],                                                 "non_job": True, "settings_anchor": None},
    "universe_csv_import_source":     {"label": "Manual Local File Import",                       "category": "manual",      "engine": "api/routes_triggers.py / quant/quant_engine.py", "produces": ["market_universe", "quant_signals"],            "consumes": ["historical_parquet"],                                               "non_job": True, "settings_anchor": "market-universe-card"},
    "pattern_detection_job":           {"label": "Pattern Detection",                              "category": "quant",       "engine": "patterns/pattern_detection_engine.py",   "produces": ["pattern_detection_results", "pattern_detection_history"],     "consumes": ["historical_parquet", "portfolio"],                                  "settings_anchor": "tools-card"},
    "pattern_detection_accuracy_fill_job": {"label": "Pattern Detection (accuracy fill)",          "category": "quant",       "engine": "patterns/pattern_detection_engine.py",   "produces": ["pattern_detection_history"],                                  "consumes": ["pattern_detection_history", "historical_parquet"],                  "settings_anchor": "tools-card"},
    "forensic_quarterly_fetch_job":   {"label": "Forensic Quarterly Data Fetch",                  "category": "quant",       "engine": "universe/forensic_engine.py",   "produces": ["forensic_quarterly_cache"],                                   "consumes": ["portfolio", "yahoo_price_data"],                                    "settings_anchor": "forensic-screener-card"},
    "forensic_scores_job":            {"label": "Forensic Accounting Scores",                     "category": "quant",       "engine": "universe/forensic_engine.py",   "produces": ["stock_signals", "forensic_scores"],                           "consumes": ["forensic_quarterly_cache", "fundamentals", "lsedata_statements"],                         "settings_anchor": "forensic-screener-card"},
    "macro_auction_job_am":           {"label": "Sovereign Debt Auction Monitor (AM)",             "category": "macro",       "engine": "macro/treasury_auction_engine.py",    "produces": ["treasury_auction_results"],                                   "consumes": [],                                                                   "settings_anchor": "macro-data-card"},
    "macro_auction_job_pm":           {"label": "Sovereign Debt Auction Monitor (PM)",             "category": "macro",       "engine": "macro/treasury_auction_engine.py",    "produces": ["treasury_auction_results"],                                   "consumes": [],                                                                   "settings_anchor": "macro-data-card"},
    "account_value_snapshot_job":     {"label": "Account Value Snapshot",                         "category": "portfolio",   "engine": "accounts/accounts_engine.py",   "produces": ["account_value_history", "account_performance_cache"],        "consumes": ["stock_signals"],                                                    "settings_anchor": "automation-schedulers-card"},
    "account_performance_refresh_job":{"label": "Account Performance Refresh",                    "category": "intraday",    "engine": "accounts/accounts_engine.py",   "produces": ["account_performance_cache"],                                  "consumes": ["market_pulse_cache", "stock_signals"],                              "settings_anchor": None},
    "extended_hours_quote_refresh_job":{"label": "Extended-Hours Quote Refresh",                "category": "intraday",    "engine": "markets/market_pulse_write.py",         "produces": ["market_pulse_cache", "market_pulse_sparkline"],               "consumes": ["portfolio", "yahoo_price_data", "finviz_data"],                                    "settings_anchor": None},
    "memory_telemetry_job":           {"label": "Process Memory Telemetry",                       "category": "maintenance", "engine": "memory_helpers.py",             "produces": [],                                                             "consumes": [],                                                                    "settings_anchor": "diagnostics-panel"},
    "account_scraper_dynamic":        {"label": "Account Price Scraper",                          "category": "portfolio",   "engine": "accounts/account_scraper_engine.py", "produces": ["account_price_history"],                                      "consumes": [],                        "dynamic": True,                          "settings_anchor": None},
    "account_autotopup_dynamic":      {"label": "Account Auto Top-up",                            "category": "portfolio",   "engine": "accounts/accounts_engine.py",   "produces": ["account_autotopup_pending"],                                  "consumes": [],                        "dynamic": True,                          "settings_anchor": None},
    "account_reminder_dynamic":       {"label": "Pension Reminders",                              "category": "portfolio",   "engine": "accounts/account_reminders_engine.py", "produces": ["account_reminder_pending"],                                   "consumes": [],                        "dynamic": True,                          "settings_anchor": None},
    "treasury_bill_maturity_sweep_job": {"label": "UK Treasury Bill Maturity Sweep",              "category": "portfolio",   "engine": "accounts/treasury_bill_engine.py", "produces": ["account_transactions", "treasury_bills"],                    "consumes": ["treasury_bills"],                                                   "settings_anchor": "automation-schedulers-card"},
    "scheduled_dependency_update_job": {"label": "Scheduled Dependency Update", "category": "maintenance", "engine": "ops/dependency_update.py", "produces": [], "consumes": [], "settings_anchor": None},
    "backup_job":                     {"label": "Automated Backup",                               "category": "maintenance", "engine": "ops/backup_engine.py",              "produces": ["backup_archive"],                                             "consumes": ["analysis.db", "data", "models"],                                    "settings_anchor": "backup-recovery-card"},

    # Notifications — every job's status row and every alert reaches system_notifications through notify(), so the
    # log is one producer node rather than a produces entry on each alert job.
    "notifications_source":          {"label": "Notifications",                                  "category": "manual",      "engine": "notifications/notification_engine.py",        "produces": ["system_notifications", "nextcloud_talk_stats"],                   "consumes": [],                                                                   "non_job": True, "settings_anchor": None},

    # Home Assistant "Refresh Data" button — not a scheduled job; an on-demand HTTP trigger that
    # rides the same market_pulse_cache/account_performance_cache artifacts as the intraday scan.
    "ha_refresh_now_source":         {"label": "Home Assistant Refresh Now",                     "category": "manual",      "engine": "api/routes_accounts.py",        "produces": ["market_pulse_cache", "market_pulse_sparkline", "account_performance_cache"],  "consumes": ["yahoo_price_data", "historical_parquet", "lsedata_data", "finviz_data"],                                                 "non_job": True, "settings_anchor": None},

    # Markets page — not a scheduled job; refresh is page-traffic-driven (same pattern as Market
    # Pulse itself), triggered inline from GET /api/markets whenever a tile's cache is stale.
    "markets_page_source":           {"label": "Markets Page",                                   "category": "manual",      "engine": "markets/markets_engine.py",             "produces": ["market_pulse_cache", "market_pulse_sparkline"],              "consumes": ["yahoo_price_data", "finviz_data", "data_source_stores", "sector_performance", "seasonal_window_stats", "historical_parquet"],                           "non_job": True, "settings_anchor": "markets-registry-card"},
    "insider_activity_source":       {"label": "Insider Activity",                               "category": "manual",      "engine": "reports/insider_activity.py",           "produces": [],                                                             "consumes": ["data_source_stores", "insider_transactions", "portfolio", "watchlist_items"],             "non_job": True, "settings_anchor": "data-sources-card"},
    "seasonal_calendar_source":      {"label": "Seasonal Calendar",                              "category": "manual",      "engine": "markets/seasonality_reads.py",          "produces": [],                                                             "consumes": ["seasonal_window_stats", "historical_parquet"],                     "non_job": True, "settings_anchor": None},

    # Home Assistant's passive coordinator poll of GET /api/system/market-status — not a scheduled
    # job, but the only reliable background warm-up for the Markets registry on installs that never
    # press "Refresh Data" and never have /markets open in a browser tab (added 2026-07-10, since
    # the coordinator's normal poll otherwise never touched these tickers at all).
    "ha_market_status_source":       {"label": "Home Assistant Market Status Poll",              "category": "manual",      "engine": "api/routes_system.py",          "produces": ["market_pulse_cache"],                                         "consumes": ["yahoo_price_data", "finviz_data"],                                                 "non_job": True, "settings_anchor": None},

    # Monte Carlo Wealth Simulator — not a scheduled job; pure on-demand computation over
    # already-cached X-ray artifacts (correlation matrix, risk cache), quote currencies and the
    # stored risk-free rate series, no new artifact produced.
    "monte_carlo_source":             {"label": "Monte Carlo Wealth Simulator",                   "category": "manual",      "engine": "tools/monte_carlo_engine.py",         "produces": [],                                                             "consumes": ["xray_caches", "portfolio", "stock_signals", "historical_parquet"],                                         "non_job": True, "settings_anchor": None},

    # Portfolio Tearsheet — not a scheduled job; pure on-demand computation over the same
    # xray_returns_cache-derived return series X-ray uses, no new artifact produced.
    "performance_analytics_source":  {"label": "Portfolio Tearsheet",                            "category": "manual",      "engine": "risk/performance_analytics_engine.py", "produces": [],                                                           "consumes": ["xray_caches", "portfolio"],                                         "non_job": True, "settings_anchor": None},

    # Predicted Movers — not a scheduled job; the leaderboard is a live SELECT over
    # already-computed quant_signals quantile bands, and the accuracy page reads the
    # predicted_movers_history the ml_inference_job entry above writes.
    "predicted_movers_leaderboard_source": {"label": "Predicted Movers",                          "category": "manual",      "engine": "ml/predicted_movers_engine.py",    "produces": [],                                                             "consumes": ["quant_signals", "portfolio", "market_universe", "predicted_movers_history"], "non_job": True, "settings_anchor": None},

    # Signal Pillar Confluence — not a scheduled job; a read-only per-ticker check over
    # already-persisted Pattern Detection/Trap Monitor/Earnings Volatility/ML rows, rendered
    # inline on Portfolio/Watchlist/Stock Detail with no new artifact produced.
    "pillar_confluence_source":       {"label": "Signal Pillar Confluence",                       "category": "manual",      "engine": "quant/score_analysis.py",             "produces": [],                                                             "consumes": ["pattern_detection_history", "trap_phase_history", "earnings_volatility_history", "quant_signals"], "non_job": True, "settings_anchor": None},

    # Regime-Weighted Conviction Score — not a scheduled job; a read-only per-ticker blend of
    # stock_signals/quant_signals/Pattern Detection/Trap Monitor, reweighted by the current
    # market regime, rendered inline on Portfolio/Watchlist/Stock Detail with no new artifact
    # produced.
    "regime_weighted_score_source":   {"label": "Regime-Weighted Conviction Score",               "category": "manual",      "engine": "quant/score_analysis.py",             "produces": [],                                                             "consumes": ["stock_signals", "quant_signals", "market_regimes", "price_hmm_states", "market_stress_states", "pattern_detection_history", "trap_phase_history"], "non_job": True, "settings_anchor": "meta-scoring-card"},

    # Earnings Volatility Accuracy — not a scheduled job; the leaderboard is a live read over
    # earnings_drift_predictions (written by overnight_quant_scan_job above).
    "earnings_drift_accuracy_source": {"label": "Earnings Volatility Accuracy",                    "category": "manual",      "engine": "risk/earnings_vol_engine.py",        "produces": [],                                                             "consumes": ["earnings_drift_predictions"],                                       "non_job": True, "settings_anchor": None},

    # Portfolio Optimizer — not a scheduled job; on-demand calculation over the same
    # xray_returns_cache-derived return series X-ray uses (plus a parquet fallback for
    # never-held Watchlist tickers), no new artifact produced.
    "portfolio_optimizer_source":    {"label": "Portfolio Optimizer",                            "category": "manual",      "engine": "backtesting/portfolio_optimizer_engine.py",   "produces": [],                                                           "consumes": ["xray_caches", "portfolio"],                                         "non_job": True, "settings_anchor": None},
    # Strategy Backtester — not a scheduled job; on-demand historical replay of the Portfolio
    # Optimizer's allocation rules plus simple rebalancing rules over cached (or separately
    # prepared extended) daily history. Saves each run under data/strategy_backtests/.
    "strategy_backtester_source":    {"label": "Strategy Backtester",                            "category": "manual",      "engine": "backtesting/strategy_backtest_engine.py",     "produces": ["strategy_backtest_runs"],                                   "consumes": ["historical_parquet", "portfolio", "stable_shortlist_snapshots"],     "non_job": True, "settings_anchor": None},

    # Pre-Trade Gatekeeper (Pillar A) — not a scheduled job; on-demand what-if VaR/correlation
    # simulation from the Stock Detail Position Sizing panel, using the same X-ray caches
    # Risk Orchestrator reads. Every call logs a row to pretrade_check_log.
    "pretrade_gatekeeper_source":    {"label": "Pre-Trade Check",                                 "category": "manual",      "engine": "risk/risk_orchestrator_engine.py",   "produces": ["pretrade_check_log"],                                        "consumes": ["xray_caches", "portfolio"],                                         "non_job": True, "settings_anchor": None},
}

# Canonical config-key → job-id map. `config.json` SCHEDULING/NOTIFICATIONS keys and code
# identifiers are NOT user-facing; the one display name lives in JOB_GRAPH[...]["label"].
# This map is the single bridge from a config key to that canonical name (used by the
# Settings Master Matrix, the diagnostics panel, etc.). Several keys may share a job
# (CRASH_ALERTS + MOONSHOT_ALERTS → the one orchestrator).
CONFIG_KEY_TO_JOB: dict[str, str] = {
    "GHOSTFOLIO_SYNC":    "ghostfolio_sync_job",
    "QUANT_ANALYSIS":     "quant_analysis_job",
    "SENTIMENT_ENGINE":   "sentiment_scan_job",
    "CRASH_ALERTS":       "intraday_orchestrator_job",
    "MOONSHOT_ALERTS":    "intraday_orchestrator_job",
    "MAINTENANCE":        "maintenance_job",
    "QUANT_ENGINE":       "overnight_quant_scan_job",
    "EARNINGS_ENGINE":    "weekend_earnings_vol_scan_job",
    "UNIVERSE_ENGINE":    "universe_routine_job",
    "ML_BACKFILL":        "ml_backfill_job",
    "ML_TRAINING":        "ml_training_job",
    "ML_INFERENCE":       "ml_inference_job",
    "FREETRADE_SYNC":     "freetrade_sync_job",
    "MACRO_ENGINE":       "macro_calendar_job",
    "SYNC_INDICES":       "index_scraper_job",
    "PROFILER_ENGINE":    "fundamentals_profiler_job",
    "UNIVERSE_DEEP_SYNC": "universe_deep_sync_job",
    "ANOMALY_ALERTS":     "anomaly_training_job",
    "XRAY_RISK_CACHE":    "xray_risk_cache_job",
    "RISK_ORCHESTRATOR":  "risk_orchestrator_job",
    "RISK_ORCHESTRATOR_DIGEST": "risk_orchestrator_digest_job",
    "AI_CONTAGION":       "ai_contagion_job",
    "CB_NLP_ALERT":       "cb_nlp_alert_job",
    "NEWS_FEED":          "news_feed_job",
    "GFETCHER":           "gfetcher_job",
    "FINVIZ_NEWS":        "finviz_news_job",
    "SYSTEM_CHECK":       "system_check_job",
    "TRAP_MONITORS":      "trap_monitor_job",
    "BUBBLE_RADAR":       "bubble_radar_job",
    "PAIRS_SPREAD_MONITOR": "pairs_spread_monitor_job",
    "PATTERN_DETECTION":  "pattern_detection_job",
    "SECTOR_RELATIVE_MOMENTUM": "sector_relative_momentum_job",
    "STABLE_SHORTLIST":   "stable_shortlist_job",
    "MARKET_SENTIMENT":   "market_sentiment_job",
    "EARNINGS_ALERTS":          "earnings_alert_job",
    "INSIDER_TRADING":          "insider_alert_job",
    "ANALYST_ACTIONS":          "analyst_alert_job",
    "FORENSIC_QUARTERLY_FETCH": "forensic_quarterly_fetch_job",
    "FORENSIC_SCORES":          "forensic_scores_job",
    "SECTOR_PERFORMANCE":       "sector_performance_job",
    "SEASONALITY":              "seasonality_job",
    "DATA_SOURCE_COLLECTOR":    "data_source_collector_job",
    "DATA_SOURCE_CHECK":        "data_source_check_job",
    "MACRO_AUCTIONS":           "macro_auction_job_am",
    "ACCOUNT_VALUE_SNAPSHOT":   "account_value_snapshot_job",
    "BACKUP":                   "backup_job",
}

# Settings time input of each config block whose single start time the conflict resolver may propose to change.
TIME_INPUT_IDS: dict[str, str] = {
    "GHOSTFOLIO_SYNC":          "GHOSTFOLIO_SYNC_TIME",
    "QUANT_ANALYSIS":           "QUANT_ANALYSIS_TIME",
    "MAINTENANCE":              "MAINTENANCE_TIME",
    "QUANT_ENGINE":             "QUANT_ENGINE_TIME",
    "EARNINGS_ENGINE":          "EARNINGS_ENGINE_TIME",
    "UNIVERSE_ENGINE":          "UNIVERSE_ENGINE_TIME",
    "ML_BACKFILL":              "ML_BACKFILL_TIME",
    "ML_TRAINING":              "ML_TRAINING_TIME",
    "ML_INFERENCE":             "ML_INFERENCE_TIME",
    "FREETRADE_SYNC":           "FREETRADE_SYNC_TIME",
    "SYNC_INDICES":             "SYNC_INDICES_TIME",
    "PROFILER_ENGINE":          "PROFILER_ENGINE_TIME",
    "UNIVERSE_DEEP_SYNC":       "UNIVERSE_DEEP_SYNC_TIME",
    "XRAY_RISK_CACHE":          "XRAY_RISK_CACHE_TIME",
    "RISK_ORCHESTRATOR":        "RISK_ORCHESTRATOR_TIME",
    "RISK_ORCHESTRATOR_DIGEST": "RISK_ORCHESTRATOR_DIGEST_TIME",
    "BUBBLE_RADAR":             "BUBBLE_RADAR_TIME",
    "PAIRS_SPREAD_MONITOR":     "PAIRS_SPREAD_TIME",
    "PATTERN_DETECTION":        "PATTERN_DETECTION_TIME",
    "STABLE_SHORTLIST":         "STABLE_SHORTLIST_TIME",
    "MARKET_SENTIMENT":         "FNG_TIME",
    "EARNINGS_ALERTS":          "EARNINGS_TIME",
    "ANOMALY_ALERTS":           "ANOMALY_ALERTS_TIME",
    "INSIDER_TRADING":          "INSIDER_TIME",
    "ANALYST_ACTIONS":          "ANALYST_TIME",
    "SEASONALITY":              "SEASONALITY_TIME",
    "DATA_SOURCE_COLLECTOR":    "DATA_SOURCE_COLLECTOR_TIME",
    "DATA_SOURCE_CHECK":        "DATA_SOURCE_CHECK_TIME",
    "ACCOUNT_VALUE_SNAPSHOT":   "ACCOUNT_VALUE_SNAPSHOT_TIME",
    "BACKUP":                   "BACKUP_TIME",
}

def data_source_collector_scheduled(config: dict) -> bool:
    """The Data Source Collector has a cron job only while it is enabled and finviz or LSE Data is on."""
    sources = config.get("DATA_SOURCES", {})
    return bool(config.get("SCHEDULING", {}).get("DATA_SOURCE_COLLECTOR", {}).get("ENABLED", False)
                and any(sources.get(source, {}).get("enabled", False) for source in ("finviz", "lsedata")))


def finviz_news_scheduled(config: dict) -> bool:
    """The Finviz News Fetcher has a cron job only while it is enabled and finviz is on."""
    return bool(config.get("SCHEDULING", {}).get("FINVIZ_NEWS", {}).get("ENABLED", False)
                and config.get("DATA_SOURCES", {}).get("finviz", {}).get("enabled", False))


def sector_performance_scheduled(config: dict) -> bool:
    """Sector & Industry Performance has a cron job only while it is enabled and finviz is on."""
    return bool(config.get("SCHEDULING", {}).get("SECTOR_PERFORMANCE", {}).get("ENABLED", False)
                and config.get("DATA_SOURCES", {}).get("finviz", {}).get("enabled", False))


def chained_parent(job_id: str, config: dict) -> str | None:
    """The job a chained job runs after; the Data Source Check is chained only while it follows a scheduled collector."""
    if job_id == "data_source_check_job":
        check_cfg = config.get("SCHEDULING", {}).get("DATA_SOURCE_CHECK", {})
        if check_cfg.get("AFTER_COLLECTOR", True) and data_source_collector_scheduled(config):
            return "data_source_collector_job"
        return None
    return JOB_GRAPH.get(job_id, {}).get("chained_from")


_DYNAMIC_ETF_RE = re.compile(r"^etf_predictor_\d+_(pre|post)_job$")
_DYNAMIC_ACCOUNT_SCRAPER_RE = re.compile(r"^account_scraper_\d+_job$")
_DYNAMIC_ACCOUNT_TOPUP_RE = re.compile(r"^account_autotopup_\d+_job$")
_DYNAMIC_ACCOUNT_REMINDER_RE = re.compile(r"^account_reminder_\d+_job$")


def etf_predictor_job_label(job_id: str) -> str:
    cfg_id = job_id.split("_")[2]
    phase = "pre-open" if job_id.endswith("pre_job") else "post-close"
    return f"ETF Price Predictor #{cfg_id} ({phase})"


def job_label(job_id: str) -> str:
    """Canonical GUI display name for a job id — the single source of truth for naming."""
    meta = JOB_GRAPH.get(job_id)
    if meta:
        return meta["label"]
    if _DYNAMIC_ETF_RE.match(job_id):
        return etf_predictor_job_label(job_id)
    return job_id


def job_id_for_label(label: str) -> str | None:
    for job_id, meta in JOB_GRAPH.items():
        if meta["label"] == label:
            return job_id
    return None


def display_name_for_config_key(config_key: str) -> str | None:
    job_id = CONFIG_KEY_TO_JOB.get(config_key)
    return job_label(job_id) if job_id else None


def scheduler_display_names() -> dict[str, str]:
    """config_key → canonical display name, for surfaces keyed by config key (e.g. the Matrix)."""
    return {key: job_label(job_id) for key, job_id in CONFIG_KEY_TO_JOB.items()}


def _resolve_manifest(job_id: str) -> dict | None:
    meta = JOB_GRAPH.get(job_id)
    if meta is not None:
        return None if meta.get("dynamic") else meta
    if _DYNAMIC_ETF_RE.match(job_id):
        return JOB_GRAPH["etf_predictor_dynamic"]
    if _DYNAMIC_ACCOUNT_SCRAPER_RE.match(job_id):
        return JOB_GRAPH["account_scraper_dynamic"]
    if _DYNAMIC_ACCOUNT_TOPUP_RE.match(job_id):
        return JOB_GRAPH["account_autotopup_dynamic"]
    if _DYNAMIC_ACCOUNT_REMINDER_RE.match(job_id):
        return JOB_GRAPH["account_reminder_dynamic"]
    return None
