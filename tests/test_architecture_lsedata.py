"""The LSE Data host appears in exactly one application file, so every request goes through data_sources/lsedata.py and its gate."""
from pathlib import Path

PROJECT_ROOT = Path(__file__).parent.parent
HOST = "download.londonstrategicedge.com"
ALLOWED = {"data_sources/lsedata.py"}
SKIPPED_DIRS = {"tests", "venv", ".venv", ".git", "node_modules", "__pycache__", "site-packages"}


def _app_py_files():
    for path in PROJECT_ROOT.rglob("*.py"):
        relative = path.relative_to(PROJECT_ROOT)
        if not SKIPPED_DIRS & set(relative.parts):
            yield path


def test_the_lsedata_host_is_named_only_in_the_adapter():
    files = list(_app_py_files())
    assert any(p.relative_to(PROJECT_ROOT).as_posix() == "data_sources/lsedata.py" for p in files)
    offenders = [p.relative_to(PROJECT_ROOT).as_posix() for p in files if HOST in p.read_text(encoding="utf-8", errors="ignore")]
    assert set(offenders) == ALLOWED, offenders
