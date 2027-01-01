import re
import subprocess
from pathlib import Path

import pytest

from tests import suite_speed

ROOT = Path(__file__).parent.parent


def test_ci_runs_every_part_on_every_python_version():
    workflow = (ROOT / ".github/workflows/tests.yml").read_text(encoding="utf-8")
    parts = int(re.search(r"run_tests\.sh --shard=\$\{\{ matrix\.shard \}\}/(\d+)$", workflow, re.M)[1])
    listed = [int(n) for n in re.search(r"^ +shard: \[([\d, ]+)\]$", workflow, re.M)[1].split(",")]
    assert listed == list(range(1, parts + 1))
    assert f"part ${{{{ matrix.shard }}}} of {parts}\"" in workflow
    assert "exclude:" not in workflow


def test_each_test_file_is_collected_in_exactly_one_part():
    files = sorted(Path(__file__).parent.rglob("test_*.py"))

    class Config:
        rootpath = ROOT

    collected = [
        path for part in (1, 2, 3) for path in files
        if not suite_speed.SuiteSpeed((part, 3)).pytest_ignore_collect(path, Config)
    ]
    assert sorted(collected) == files


@pytest.mark.parametrize("value", ["0/3", "4/3", "1", "1/0", "a/b", ""])
def test_a_wrong_part_is_refused(value):
    with pytest.raises(pytest.UsageError):
        suite_speed.parse_shard(value)


def test_run_tests_refuses_an_unknown_option():
    result = subprocess.run(["bash", str(ROOT / "run_tests.sh"), "--shards=1/3"], capture_output=True, text=True, timeout=30)
    assert result.returncode == 2 and "Unknown option" in result.stderr


def test_too_many_connections_fail_unless_a_reason_is_given():
    limit = suite_speed.CONNECTION_LIMIT
    assert suite_speed.connection_problem(limit, False) is None
    assert f"opened {limit + 1} database connections" in suite_speed.connection_problem(limit + 1, False)
    assert suite_speed.connection_problem(limit + 1, True) is None


def test_connections_are_counted_per_test(request):
    from db.database import get_connection
    speed = request.config.pluginmanager.getplugin("suite-speed")
    before = speed.opened
    for _ in range(3):
        get_connection().close()
    assert speed.opened - before == 3


def test_only_added_rows_count_as_left_behind():
    assert suite_speed.leftover_rows({"a": 1, "b": 2, "c": 3}, {"a": 4, "b": 2, "c": 0}) == {"a": 3}
