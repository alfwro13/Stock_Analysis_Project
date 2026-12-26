"""The Broad Index Funds text box of the Settings page, parsed in Node."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

_SOURCE = (Path(__file__).resolve().parent.parent / "static" / "js" / "settings_shared.js").read_text(encoding="utf-8")


@pytest.mark.parametrize("text, funds", [
    ("", []),
    (" AAA.L = World \n\n  \nBBB.L=Europe = small", [["AAA.L", "World"], ["BBB.L", "Europe = small"]]),
    ("AAA.L World\n= World", [["AAA.L World", ""], ["", "World"]]),
])
def test_a_line_without_a_group_is_sent_with_an_empty_one(text, funds):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required for the settings script check")
    function = re.search(r"^function parseIndexFunds\(.*?^\}", _SOURCE, re.S | re.M).group(0)
    script = f"{function}\nprocess.stdout.write(JSON.stringify(parseIndexFunds(JSON.parse(process.argv[1]))));"
    result = subprocess.run([node, "-e", script, json.dumps(text)], text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [{"TICKER": ticker, "GROUP": group} for ticker, group in funds]
