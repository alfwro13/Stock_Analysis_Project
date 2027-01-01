import logging
import os
import time
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)
from config import (
    HISTORICAL_DIR,
    RECENT_BARS_DIR,
    INTRADAY_DIR, FUNDAMENTALS_DIR, load_config
)
from db.database import (
    add_watchlist_item, get_connection, get_watchlist_account, get_watchlist_tickers,
    log_notification as _db_log_notification,
)
from db.helpers import add_ticker_note, get_ticker_notes, prune_fundamentals_refresh_runs, prune_nextcloud_talk_stats
from accounts.ghostfolio_sync import purge_ghostfolio_files
from accounts.accounts_engine import get_combined_holdings, resolve_watchlist_metadata, in_scope_currencies
from helpers.portfolio_service import fx_pair
from markets.market_pulse import get_index_tickers
from alerts.ai_contagion_engine import AI_ECOSYSTEM_TICKERS
from db import change_history as db_change_history, data_source_checks as db_data_source_checks, data_source_stores, mcp_audit as db_mcp_audit, mcp_problems as db_mcp_problems, mcp_write_log as db_mcp_write_log
from constants import (
    CHANGE_HISTORY_RETENTION_DAYS, DATA_SOURCE_CHECK_RETENTION_DAYS, FUNDAMENTALS_REFRESH_RUNS_RETENTION_DAYS, FUNDAMENTALS_SWEEP_RETENTION_DAYS, MCP_AUDIT_RETENTION_DAYS, NEXTCLOUD_TALK_STATS_RETENTION_DAYS, PENSION_BENCHMARK_WATCHLIST_NOTE, PENSION_BENCHMARK_WATCHLIST_TICKERS, SCHEDULER_RUN_HISTORY_LIMIT,
)

class MaintenanceEngine:
    """Weekly housekeeping: prune notification logs, delete orphaned files, VACUUM the DB."""

    def __init__(self):
        self.days_to_keep_logs = 30
        cfg = load_config()
        self.days_to_keep_files = cfg.get("SCHEDULING", {}).get("MAINTENANCE", {}).get("DAYS_TO_KEEP_FILES", 60)
        self.protected_files = {"SP500_BASELINE.parquet", "FTSE_BASELINE.parquet"}
        self.metrics = {
            "logs_deleted": 0,
            "files_deleted": 0,
            "deleted_files": [],
            "pulse_cache_deleted": 0,
            "scheduler_runs_deleted": 0,
            "mcp_audit_deleted": 0,
            "mcp_problem_log_deleted": 0,
            "mcp_write_log_deleted": 0,
            "change_history_deleted": 0,
            "vacuum_success": False,
            "ghostfolio_files_purged": 0,
            "benchmark_watchlist_tickers_added": 0,
            "benchmark_notes_added": 0
        }

    def ensure_pension_benchmarks_on_watchlist(self):
        account = get_watchlist_account()
        if account is None:
            logger.error("Cannot restore pension benchmarks: Watchlist account is missing")
            return
        existing = set(get_watchlist_tickers())
        for ticker in PENSION_BENCHMARK_WATCHLIST_TICKERS:
            if ticker not in existing:
                metadata = resolve_watchlist_metadata(ticker)
                item_id = add_watchlist_item(account["id"], ticker, **metadata, source="maintenance")
                if item_id is None:
                    logger.error("Failed to restore pension benchmark %s to Watchlist", ticker)
                    continue
                self.metrics["benchmark_watchlist_tickers_added"] += 1
                logger.info("Restored pension benchmark %s to Watchlist", ticker)
            if not get_ticker_notes(ticker):
                if add_ticker_note(ticker, PENSION_BENCHMARK_WATCHLIST_NOTE) is None:
                    logger.error("Failed to add Pension benchmark note for %s", ticker)
                    continue
                self.metrics["benchmark_notes_added"] += 1

    def enforce_ghostfolio_disabled(self):
        """Backstop: portfolio.json/watchlist.json must not linger once Ghostfolio integration is disabled."""
        if load_config().get("GHOSTFOLIO_ENABLED", False):
            return
        self.metrics["ghostfolio_files_purged"] = purge_ghostfolio_files()
        if self.metrics["ghostfolio_files_purged"]:
            logger.info("Purged %d stale Ghostfolio file(s) (integration disabled)", self.metrics["ghostfolio_files_purged"])

    def _get_active_tickers(self) -> set:
        """Collects tickers from combined holdings, the Watchlist account, and every DB table; any hit → file must not be deleted."""
        active_tickers = set()

        try:
            active_tickers.update(get_combined_holdings().keys())
        except Exception as e:
            logger.warning("Failed to load combined holdings for active tickers: %s", e)

        active_tickers.update(get_watchlist_tickers())

        # Universe engine tracks thousands of equities not in portfolio/watchlist whose files we still want.
        ticker_tables = [
            'market_universe',
            'stock_signals',
            'quant_signals',
            'asset_profiles',
            'earnings_volatility',
            'score_history',
            'xray_risk_cache',
            'market_pulse_cache',
            'alert_state',
            'ml_score_log',
            'price_range_log',
        ]
        conn = None
        try:
            conn = get_connection()
            cursor = conn.cursor()
            for table in ticker_tables:
                try:
                    cursor.execute(f"SELECT DISTINCT ticker FROM {table}")
                    active_tickers.update(row[0] for row in cursor.fetchall() if row[0])
                except Exception:
                    logger.debug("Table %s not present, skipping ticker discovery", table)
        except Exception:
            pass
        finally:
            if conn:
                conn.close()

        return active_tickers

    def prune_database_logs(self):
        conn = None
        try:
            conn = get_connection()
            cursor = conn.cursor()
            cutoff_date = (datetime.now(timezone.utc) - timedelta(days=self.days_to_keep_logs)).strftime("%Y-%m-%d %H:%M:%S")
            cursor.execute("DELETE FROM system_notifications WHERE timestamp <= ?", (cutoff_date,))
            self.metrics["logs_deleted"] = cursor.rowcount
            conn.commit()
            logger.info("Removed %d stale notifications", self.metrics["logs_deleted"])
        except Exception as e:
            logger.error("Error pruning notification database: %s", e)
        finally:
            if conn:
                conn.close()

    def prune_scheduler_run_history(self):
        conn = None
        try:
            conn = get_connection()
            cursor = conn.cursor()
            cursor.execute(
                "DELETE FROM scheduler_run_history WHERE id IN ("
                "SELECT id FROM ("
                "SELECT id, ROW_NUMBER() OVER (PARTITION BY job_id ORDER BY started_at DESC, id DESC) AS run_number "
                "FROM scheduler_run_history"
                ") WHERE run_number > ?)",
                (SCHEDULER_RUN_HISTORY_LIMIT,),
            )
            self.metrics["scheduler_runs_deleted"] = cursor.rowcount
            conn.commit()
            logger.info("Removed %d old scheduler run records", self.metrics["scheduler_runs_deleted"])
        except Exception as e:
            logger.error("Error pruning scheduler run history: %s", e)
        finally:
            if conn:
                conn.close()

    def prune_mcp_audit_log(self):
        try:
            cutoff = (datetime.now(timezone.utc) - timedelta(days=MCP_AUDIT_RETENTION_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
            self.metrics["mcp_audit_deleted"] = db_mcp_audit.prune_older_than(cutoff)
            logger.info("Removed %d old MCP audit log entries", self.metrics["mcp_audit_deleted"])
        except Exception as e:
            logger.error("Error pruning the MCP audit log: %s", e)

    def prune_mcp_problem_log(self):
        try:
            cutoff = (datetime.now(timezone.utc) - timedelta(days=MCP_AUDIT_RETENTION_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
            self.metrics["mcp_problem_log_deleted"] = db_mcp_problems.prune_older_than(cutoff)
            logger.info("Removed %d old MCP problem log entries", self.metrics["mcp_problem_log_deleted"])
        except Exception as e:
            logger.error("Error pruning the MCP problem log: %s", e)

    def prune_mcp_write_log(self):
        try:
            cutoff = (datetime.now(timezone.utc) - timedelta(days=MCP_AUDIT_RETENTION_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
            self.metrics["mcp_write_log_deleted"] = db_mcp_write_log.prune_older_than(cutoff)
            logger.info("Removed %d old MCP write log entries", self.metrics["mcp_write_log_deleted"])
        except Exception as e:
            logger.error("Error pruning the MCP write log: %s", e)

    def prune_change_history(self):
        try:
            cutoff = (datetime.now(timezone.utc) - timedelta(days=CHANGE_HISTORY_RETENTION_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
            deleted = db_change_history.prune_older_than(cutoff)
            self.metrics["change_history_deleted"] = sum(deleted.values())
            logger.info("Removed %d old Heat Index history, recommendation history and Watchlist/Target change rows", self.metrics["change_history_deleted"])
        except Exception as e:
            logger.error("Error pruning the change history tables: %s", e)

    def prune_nextcloud_talk_stats(self):
        try:
            cutoff = (datetime.now(timezone.utc) - timedelta(days=NEXTCLOUD_TALK_STATS_RETENTION_DAYS)).strftime("%Y-%m-%d")
            logger.info("Removed %d old Nextcloud Talk daily counters", prune_nextcloud_talk_stats(cutoff))
        except Exception as e:
            logger.error("Error pruning the Nextcloud Talk counters: %s", e)

    def prune_data_source_checks(self):
        try:
            cutoff = (datetime.now(timezone.utc) - timedelta(days=DATA_SOURCE_CHECK_RETENTION_DAYS)).strftime("%Y-%m-%d")
            logger.info("Removed %d old data source check rows", db_data_source_checks.prune(cutoff))
        except Exception as e:
            logger.error("Error pruning the data source check rows: %s", e)

    def prune_fundamentals_sweep(self):
        try:
            cutoff = (datetime.now(timezone.utc) - timedelta(days=FUNDAMENTALS_SWEEP_RETENTION_DAYS)).strftime("%Y-%m-%d")
            logger.info("Removed %d old fundamentals sweep rows", data_source_stores.prune_sweep_rows(cutoff))
        except Exception as e:
            logger.error("Error pruning the fundamentals sweep rows: %s", e)

    def prune_fundamentals_refresh_runs(self):
        try:
            cutoff = (datetime.now(timezone.utc) - timedelta(days=FUNDAMENTALS_REFRESH_RUNS_RETENTION_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
            logger.info("Removed %d old fundamentals refresh run records", prune_fundamentals_refresh_runs(cutoff))
        except Exception as e:
            logger.error("Error pruning the fundamentals refresh run records: %s", e)

    def _get_pulse_active_tickers(self) -> set:
        """Every ticker any market_pulse_cache writer currently tracks (portfolio holdings,
        watchlist, the fixed index/gilt list, the AI Contagion basket, active Dip Radar
        monitors) — exempted from the age-based prune below so a currently-held ticker's last
        known daily change survives a market closure (weekend/holiday) instead of being wiped
        by the weekly maintenance run before the next session can refresh it. Deliberately not
        _get_active_tickers(): that method's own ticker_tables list includes market_pulse_cache
        itself, which would make every existing row protect itself and defeat pruning entirely."""
        active_tickers = set(get_index_tickers().keys()) | {"UK10YG"} | set(AI_ECOSYSTEM_TICKERS)
        try:
            active_tickers.update(get_combined_holdings().keys())
        except Exception as e:
            logger.warning("Failed to load combined holdings for pulse cache retention: %s", e)
        try:
            active_tickers.update(get_watchlist_tickers())
        except Exception as e:
            logger.warning("Failed to load watchlist tickers for pulse cache retention: %s", e)

        conn = None
        try:
            conn = get_connection()
            cursor = conn.cursor()
            cursor.execute("SELECT DISTINCT ticker FROM intraday_monitors WHERE is_active = 1")
            active_tickers.update(row[0] for row in cursor.fetchall() if row[0])
        except Exception as e:
            logger.warning("Failed to load Dip Radar monitors for pulse cache retention: %s", e)
        finally:
            if conn:
                conn.close()

        for currency in in_scope_currencies(active_tickers):
            for from_base in (False, True):
                pair = fx_pair(currency, from_base=from_base)
                if pair:
                    active_tickers.add(pair)
        return active_tickers

    def prune_pulse_cache(self):
        conn = None
        try:
            active_tickers = self._get_pulse_active_tickers()
            conn = get_connection()
            cursor = conn.cursor()
            placeholders = ",".join("?" * len(active_tickers))
            cursor.execute(
                f"DELETE FROM market_pulse_cache WHERE last_updated <= ? AND ticker NOT IN ({placeholders}) "
                "AND (fx_updated_at IS NULL OR fx_updated_at < ?)",
                (time.time() - 86400, *active_tickers, time.time() - load_config()["PERFORMANCE"]["FX_MAX_USABLE_SECONDS"])
            )
            self.metrics["pulse_cache_deleted"] = cursor.rowcount
            conn.commit()
            logger.info("Removed %d stale pulse records", self.metrics["pulse_cache_deleted"])
        except Exception as e:
            logger.error("Error pruning pulse cache: %s", e)
        finally:
            if conn:
                conn.close()

    def garbage_collect_files(self):
        """Deletes orphaned local files (not in portfolio/watchlist/DB and older than DAYS_TO_KEEP_FILES)."""
        active_tickers = self._get_active_tickers()

        if not active_tickers:
            logger.warning("No active tickers found; aborting file deletion for safety")
            return

        cutoff_time = time.time() - (self.days_to_keep_files * 86400)
        directories = [HISTORICAL_DIR, RECENT_BARS_DIR, INTRADAY_DIR, FUNDAMENTALS_DIR]

        for directory in directories:
            if not os.path.exists(directory):
                continue
            dir_label = os.path.basename(str(directory))

            for filename in os.listdir(directory):
                if filename in self.protected_files:
                    continue

                # Dots in ticker symbols (e.g. 0P00018XAR.L, RR.) require stripping from the correct end.
                if filename.endswith('_intraday.parquet'):
                    ticker = filename[:-len('_intraday.parquet')]
                elif filename.endswith('.parquet'):
                    ticker = filename[:-len('.parquet')]
                elif filename.endswith('.json'):
                    ticker = filename[:-len('.json')]
                else:
                    continue

                if ticker in active_tickers:
                    continue

                filepath = os.path.join(directory, filename)
                try:
                    file_mtime = os.path.getmtime(filepath)
                    if file_mtime > cutoff_time:
                        continue
                    age_days = int((time.time() - file_mtime) / 86400)
                    os.remove(filepath)
                    self.metrics["files_deleted"] += 1
                    self.metrics["deleted_files"].append(f"{dir_label}/{filename} ({age_days}d old)")
                    logger.debug("Deleted orphaned file: %s", filename)
                except Exception as e:
                    logger.warning("Failed to delete %s: %s", filename, e)

        logger.info("File GC complete; reclaimed %d files", self.metrics["files_deleted"])

    def vacuum_database(self):
        conn = None
        try:
            conn = get_connection()
            # SQLite VACUUM requires an Exclusive Lock and cannot run inside an implicit transaction.
            # Setting isolation_level to None forces Python into autocommit mode.
            conn.isolation_level = None
            conn.execute("VACUUM")
            self.metrics["vacuum_success"] = True
            logger.info("Database vacuum complete")
        except Exception as e:
            # Under heavy load, even a 20-second timeout might fail to acquire an Exclusive Lock.
            # We catch it gracefully rather than crashing the maintenance thread.
            logger.error("Error vacuuming database: %s", e)
        finally:
            if conn:
                conn.close()

    def log_notification(self):
        try:
            vac_status = "Successful" if self.metrics["vacuum_success"] else "Failed (Locked or Busy)"
            deleted = self.metrics["deleted_files"]
            if deleted:
                file_list = "\n".join(f"  ✗ {f}" for f in sorted(deleted))
                files_section = f"\n• Deleted Files ({len(deleted)}):\n{file_list}"
            else:
                files_section = "\n• Deleted Files: none"
            msg = (
                f"Automated System Maintenance completed.\n"
                f"• Stale Logs Trimmed: {self.metrics['logs_deleted']}\n"
                f"• Old Scheduler Runs Trimmed: {self.metrics['scheduler_runs_deleted']}\n"
                f"• Old MCP Audit Log Entries Trimmed: {self.metrics['mcp_audit_deleted']}\n"
                f"• Old MCP Problem Log Entries Trimmed: {self.metrics['mcp_problem_log_deleted']}\n"
                f"• Old MCP Write Log Entries Trimmed: {self.metrics['mcp_write_log_deleted']}\n"
                f"• Old Change History Rows Trimmed: {self.metrics['change_history_deleted']}\n"
                f"• Stale Pulse Cache Records Removed: {self.metrics['pulse_cache_deleted']}"
                f"{files_section}\n"
                f"• Ghostfolio Files Purged (integration disabled): {self.metrics['ghostfolio_files_purged']}\n"
                f"• Pension Benchmarks Restored to Watchlist: {self.metrics['benchmark_watchlist_tickers_added']}\n"
                f"• Pension Benchmark Notes Added: {self.metrics['benchmark_notes_added']}\n"
                f"• DB Defragmentation: {vac_status}"
            )
            _db_log_notification("Maintenance", msg)
        except Exception as e:
            logger.error("Failed to write maintenance notification: %s", e)

    def dry_run(self) -> dict:
        """Same scan as garbage_collect_files() but deletes nothing; returns what would/would-not be removed."""
        active_tickers = self._get_active_tickers()
        cutoff_time = time.time() - (self.days_to_keep_files * 86400)
        directories = [HISTORICAL_DIR, RECENT_BARS_DIR, INTRADAY_DIR, FUNDAMENTALS_DIR]

        would_delete = []
        would_keep_active = []
        would_keep_fresh = []

        for directory in directories:
            if not os.path.exists(directory):
                continue
            dir_label = os.path.basename(str(directory))
            for filename in os.listdir(directory):
                if filename in self.protected_files:
                    continue
                if filename.endswith('_intraday.parquet'):
                    ticker = filename[:-len('_intraday.parquet')]
                elif filename.endswith('.parquet'):
                    ticker = filename[:-len('.parquet')]
                elif filename.endswith('.json'):
                    ticker = filename[:-len('.json')]
                else:
                    continue

                filepath = os.path.join(directory, filename)
                try:
                    file_mtime = os.path.getmtime(filepath)
                    age_days = int((time.time() - file_mtime) / 86400)
                except OSError:
                    continue

                entry = {"file": f"{dir_label}/{filename}", "ticker": ticker, "age_days": age_days}

                if ticker in active_tickers:
                    would_keep_active.append(entry)
                elif file_mtime > cutoff_time:
                    would_keep_fresh.append({**entry, "reason": f"only {age_days}d old (threshold: {self.days_to_keep_files}d)"})
                else:
                    would_delete.append(entry)

        return {
            "days_to_keep_files": self.days_to_keep_files,
            "active_tickers_count": len(active_tickers),
            "would_delete": sorted(would_delete, key=lambda x: x["file"]),
            "would_keep_fresh": sorted(would_keep_fresh, key=lambda x: x["file"]),
            "summary": {
                "delete_count": len(would_delete),
                "keep_active_count": len(would_keep_active),
                "keep_fresh_count": len(would_keep_fresh),
            }
        }

    def run(self):
        logger.info("Maintenance engine initiated")
        self.ensure_pension_benchmarks_on_watchlist()
        self.prune_database_logs()
        self.prune_scheduler_run_history()
        self.prune_mcp_audit_log()
        self.prune_mcp_problem_log()
        self.prune_mcp_write_log()
        self.prune_change_history()
        self.prune_nextcloud_talk_stats()
        self.prune_fundamentals_refresh_runs()
        self.prune_data_source_checks()
        self.prune_fundamentals_sweep()
        self.prune_pulse_cache()
        self.garbage_collect_files()
        self.enforce_ghostfolio_disabled()
        self.vacuum_database()
        self.log_notification()
        logger.info("Maintenance engine complete")


if __name__ == "__main__":
    engine = MaintenanceEngine()
    engine.run()
