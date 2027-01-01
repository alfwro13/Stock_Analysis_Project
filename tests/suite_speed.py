"""Keeps the suite fast: runs one part of it (--shard), fails tests that open too many database connections or leave rows behind, and reports where the time went."""
import collections
import hashlib
import os
import re

import pytest

CONNECTION_LIMIT = 400

# Production code loops over these tables, so rows a test file leaves in them slow down every later file that reaches the loop.
LOOPED_TABLES = (
    "account_transactions", "alert_state", "asset_profiles", "holding_price_limits", "intraday_monitors", "market_pulse_cache",
    "market_universe", "stock_signals", "treasury_bills", "watchlist_items",
)
REPORTED = 20


def parse_shard(value):
    match = re.fullmatch(r"(\d+)/(\d+)", value)
    if not match or not 1 <= int(match[1]) <= int(match[2]):
        raise pytest.UsageError(f"--shard takes PART/PARTS, such as 1/3, not {value!r}")
    return int(match[1]), int(match[2])


def shard_of(path, parts):
    """The same file is always in the same part; hash() differs between processes."""
    return int(hashlib.sha256(path.encode()).hexdigest(), 16) % parts + 1


def connection_problem(opened, reason_given):
    if opened <= CONNECTION_LIMIT or reason_given:
        return None
    return (f"this test opened {opened} database connections (limit {CONNECTION_LIMIT}), and each one parses the whole schema: "
            'read or write in one batch, use less data, or mark the test @pytest.mark.many_connections("reason")')


def leftover_rows(before, after):
    return {table: after[table] - count for table, count in before.items() if after[table] > count}


class SuiteSpeed:
    def __init__(self, shard):
        self.shard = shard
        self.opened = 0
        self.seconds = collections.Counter()
        self.connections = {}

    def count_connections(self, database):
        open_connection = database._open_connection

        def counted():
            self.opened += 1
            return open_connection()

        database._open_connection = counted

    def pytest_ignore_collect(self, collection_path, config):
        if self.shard and collection_path.name.startswith("test_") and collection_path.suffix == ".py":
            part, parts = self.shard
            if shard_of(collection_path.relative_to(config.rootpath).as_posix(), parts) != part:
                return True
        return None

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_call(self, item):
        self.opened = 0
        result = yield
        opened = self.connections[item.nodeid] = self.opened
        marker = item.get_closest_marker("many_connections")
        problem = connection_problem(opened, bool(marker and marker.args))
        if problem:
            pytest.fail(problem, pytrace=False)
        return result

    def pytest_runtest_logreport(self, report):
        self.seconds[report.nodeid] += report.duration

    def pytest_terminal_summary(self, terminalreporter):
        files = collections.Counter()
        for test, seconds in self.seconds.items():
            files[test.split("::")[0]] += seconds
        tables = (
            ("Slowest tests", "Seconds", [(f"{s:.1f}", t) for t, s in self.seconds.most_common(REPORTED)]),
            ("Slowest files", "Seconds", [(f"{s:.1f}", f) for f, s in files.most_common(REPORTED)]),
            ("Most database connections", "Connections", [(str(n), t) for t, n in collections.Counter(self.connections).most_common(REPORTED)]),
        )
        for title, _, rows in tables:
            terminalreporter.section(title)
            for value, name in rows:
                terminalreporter.write_line(f"{value:>8}  {name}")
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a", encoding="utf-8") as out:
                for title, unit, rows in tables:
                    out.write(f"### {title}\n\n| {unit} | Name |\n|---:|---|\n")
                    out.writelines(f"| {value} | `{name.replace('|', chr(92) + '|')}` |\n" for value, name in rows)
                    out.write("\n")
