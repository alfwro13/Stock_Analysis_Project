"""Workflow Monitor nodes for the MCP Server and the MCP Investment Policy input."""
from scheduling.scheduler_manifest import JOB_GRAPH
from scheduling.scheduler_monitor import _build_node, _derive_edges


class TestWorkflowEntry:
    def test_policy_is_a_manual_input_that_the_server_consumes(self):
        meta = JOB_GRAPH["investment_policy_source"]
        assert meta["label"] == "MCP Investment Policy"
        assert meta["category"] == "manual" and meta["non_job"] is True
        assert meta["produces"] == ["investment_policy"] and meta["consumes"] == []
        assert "investment_policy" in JOB_GRAPH["mcp_server_source"]["consumes"]

    def test_ticker_snapshot_artifacts_are_consumed_by_the_server(self):
        consumed = set(JOB_GRAPH["mcp_server_source"]["consumes"])
        assert {"stock_signals", "quant_signals", "market_pulse_cache", "fundamentals", "ml_predictions", "watchlist_items", "yahoo_price_data", "holding_price_limits"} <= consumed

    def test_alert_and_news_artifacts_are_consumed_and_produced_by_their_nodes(self):
        consumed = set(JOB_GRAPH["mcp_server_source"]["consumes"])
        assert {"system_notifications", "trap_monitor_results", "news_articles"} <= consumed
        assert "trap_monitor_results" in JOB_GRAPH["trap_monitor_job"]["produces"]
        assert "news_articles" in JOB_GRAPH["news_feed_job"]["produces"]

    def test_notification_log_has_one_producer_node_and_no_job_declares_it(self):
        meta = JOB_GRAPH["notifications_source"]
        assert meta["label"] == "Notifications"
        assert meta["category"] == "manual" and meta["non_job"] is True
        assert meta["produces"] == ["system_notifications", "nextcloud_talk_stats"] and meta["consumes"] == []
        producers = [job_id for job_id, other in JOB_GRAPH.items() if "system_notifications" in other["produces"]]
        assert producers == ["notifications_source"]

    def test_graph_draws_one_edge_from_the_notification_log_to_the_server(self):
        nodes = [_build_node(job_id, meta, None, {}) for job_id, meta in JOB_GRAPH.items() if not meta.get("dynamic")]
        edges = [e for e in _derive_edges(nodes) if e["via"] == "system_notifications"]
        assert edges == [{"from": "notifications_source", "to": "mcp_server_source", "via": "system_notifications"}]

    def test_watchlist_and_pretrade_artifacts_are_consumed_by_the_server(self):
        consumed = set(JOB_GRAPH["mcp_server_source"]["consumes"])
        assert {"pattern_detection_results", "pattern_detection_history", "trap_phase_history", "score_history", "earnings_volatility_history", "historical_parquet", "xray_caches", "macro_calendar"} <= consumed

    def test_dip_radar_artifacts_are_consumed_by_the_server(self):
        assert "intraday_monitor_results" in JOB_GRAPH["mcp_server_source"]["consumes"]
        assert "intraday_monitor_results" in JOB_GRAPH["intraday_dip_scan_job"]["produces"]

    def test_entry_is_an_external_node_with_the_canonical_label(self):
        meta = JOB_GRAPH["mcp_server_source"]
        assert meta["label"] == "MCP Server"
        assert meta["category"] == "external"
        assert meta["produces"] == ["mcp_audit_log", "mcp_problem_log", "mcp_report_log", "mcp_oauth_requests", "mcp_write_log", "watchlist_items", "holding_price_limits", "watchlist_target_changes", "market_pulse_cache", "intraday_monitors", "asset_profiles", "intraday_parquet", "historical_parquet", "fundamentals", "quant_signals", "stock_signals", "ml_predictions", "tail_risk", "sentiment", "news_articles", "forensic_quarterly_cache", "forensic_scores", "reverse_dcf", "data_source_stores", "reverse_dcf_shadow"]

    def test_audit_log_has_one_producer_and_the_maintenance_job_prunes_it(self):
        producers = [job_id for job_id, other in JOB_GRAPH.items() if "mcp_audit_log" in other["produces"]]
        assert producers == ["mcp_server_source"]
        assert "mcp_audit_log" in JOB_GRAPH["maintenance_job"]["consumes"]

    def test_write_log_has_one_producer_and_the_maintenance_job_prunes_it(self):
        producers = [job_id for job_id, other in JOB_GRAPH.items() if "mcp_write_log" in other["produces"]]
        assert producers == ["mcp_server_source"]
        assert "mcp_write_log" in JOB_GRAPH["maintenance_job"]["consumes"]

    def test_problem_log_has_one_producer_and_the_maintenance_job_prunes_it(self):
        producers = [job_id for job_id, other in JOB_GRAPH.items() if "mcp_problem_log" in other["produces"]]
        assert producers == ["mcp_server_source"]
        assert "mcp_problem_log" in JOB_GRAPH["maintenance_job"]["consumes"]

    def test_report_log_has_one_producer_and_the_maintenance_job_prunes_it(self):
        producers = [job_id for job_id, other in JOB_GRAPH.items() if "mcp_report_log" in other["produces"]]
        assert producers == ["mcp_server_source"]
        assert "mcp_report_log" in JOB_GRAPH["maintenance_job"]["consumes"]

    def test_node_keeps_consumes_and_every_artifact_has_a_producer(self):
        meta = JOB_GRAPH["mcp_server_source"]
        node = _build_node("mcp_server_source", meta, None, {})
        assert node["consumes"] == meta["consumes"] and node["consumes"]
        produced = {artifact for other in JOB_GRAPH.values() for artifact in other["produces"]}
        assert set(node["consumes"]) <= produced

    def test_graph_draws_an_edge_into_the_node(self):
        nodes = [_build_node(job_id, meta, None, {}) for job_id, meta in JOB_GRAPH.items() if not meta.get("dynamic")]
        edges = [e for e in _derive_edges(nodes) if e["to"] == "mcp_server_source"]
        assert {e["via"] for e in edges} == set(JOB_GRAPH["mcp_server_source"]["consumes"])

    def test_yahoo_source_still_has_no_inputs(self):
        assert _build_node("yahoo_finance_source", JOB_GRAPH["yahoo_finance_source"], None, {})["consumes"] == []


class TestPairingWindowCheckEntry:
    def test_job_is_labelled_and_consumes_what_the_server_produces(self):
        meta = JOB_GRAPH["mcp_pairing_window_check_job"]
        assert meta["label"] == "MCP Pairing Window Check"
        assert meta["produces"] == [] and meta["consumes"] == ["mcp_oauth_requests"]
        assert "mcp_oauth_requests" in JOB_GRAPH["mcp_server_source"]["produces"]

    def test_graph_draws_an_edge_from_the_server_to_the_check(self):
        nodes = [_build_node(job_id, meta, None, {}) for job_id, meta in JOB_GRAPH.items() if not meta.get("dynamic")]
        edges = [e for e in _derive_edges(nodes) if e["via"] == "mcp_oauth_requests"]
        assert edges == [{"from": "mcp_server_source", "to": "mcp_pairing_window_check_job", "via": "mcp_oauth_requests"}]
