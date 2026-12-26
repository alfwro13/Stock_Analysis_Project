"""The buy/sell verdict labels exist nowhere in the application source but the migration that converts them."""
import os
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_SKIPPED_DIRS = {"tests", "agents", "audit", "assets", "data", "venv", "logs", "models", "node_modules", "__pycache__"}
_OLD_LABELS = re.compile("STRONG BUY|BULLISH / HOLD|BEARISH / CAUTION|STRONG SELL|TOXIC / AVOID")


def _sources():
    for folder, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in _SKIPPED_DIRS and not d.startswith(".")]
        for name in files:
            path = Path(folder, name)
            if path.suffix in (".py", ".js", ".html") or (path.suffix == ".md" and "skills" in path.parts):
                yield path


def test_old_score_labels_appear_only_in_their_migration():
    found = []
    for path in _sources():
        text = path.read_text(encoding="utf-8", errors="ignore")
        relative = path.relative_to(ROOT).as_posix()
        if relative == "db/schema.py":
            start = text.index("WHERE name = 'quant_score_band_labels'")
            end = text.index("INSERT INTO data_migrations (name) VALUES ('quant_score_band_labels')", start)
            text = text[:start] + text[end:]
        found += [f"{relative}: {match}" for match in sorted(set(_OLD_LABELS.findall(text)))]
    assert found == []


def test_retired_tags_are_built_by_no_template_or_script():
    """The screener builds its tags in the browser, so a rendered page cannot show their absence."""
    found = [
        str(path.relative_to(ROOT))
        for folder in ("templates", "static/js") for path in (ROOT / folder).rglob("*")
        if path.suffix in (".html", ".js") and "glossary" not in path.as_posix()
        and re.search("AI Buy|AI Disconnect|⚠️ Divergence|RISK PAUSED", path.read_text(encoding="utf-8", errors="ignore"))
    ]
    assert found == []
