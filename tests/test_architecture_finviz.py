"""finvizfinance is imported by one module and the finviz host is named in one, so every finviz request goes through data_sources/finviz.py and its gate."""
import ast
from pathlib import Path

PROJECT_ROOT = Path(__file__).parent.parent
HOST = "finviz.com"
ALLOWED = {"data_sources/finviz.py"}
SKIPPED_DIRS = {"tests", "venv", ".venv", ".git", "node_modules", "__pycache__", "site-packages"}


def _app_py_files():
    for path in PROJECT_ROOT.rglob("*.py"):
        relative = path.relative_to(PROJECT_ROOT)
        if not SKIPPED_DIRS & set(relative.parts):
            yield path


def _imports_finvizfinance(path):
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="ignore"))
    except SyntaxError:
        return False
    for node in ast.walk(tree):
        if isinstance(node, ast.Import) and any(a.name.split(".")[0] == "finvizfinance" for a in node.names):
            return True
        if isinstance(node, ast.ImportFrom) and node.module and node.module.split(".")[0] == "finvizfinance":
            return True
    return False


def test_finvizfinance_is_imported_only_by_the_adapter():
    files = list(_app_py_files())
    assert any(p.relative_to(PROJECT_ROOT).as_posix() == "data_sources/finviz.py" for p in files)
    offenders = {p.relative_to(PROJECT_ROOT).as_posix() for p in files if _imports_finvizfinance(p)}
    assert offenders == ALLOWED, offenders


def test_the_finviz_host_is_named_only_in_the_adapter():
    offenders = {p.relative_to(PROJECT_ROOT).as_posix() for p in _app_py_files() if HOST in p.read_text(encoding="utf-8", errors="ignore")}
    assert offenders == ALLOWED, offenders
