import re
from pathlib import Path

from config import DEFAULT_CONFIG

ROOT = Path(__file__).resolve().parents[1]
STYLES = (ROOT / "static" / "css" / "styles.css").read_text()
SETTINGS = (ROOT / "templates" / "settings" / "_system.html").read_text()
SAVE_JS = (ROOT / "static" / "js" / "settings_shared.js").read_text()

DECL = re.compile(r"(?<![-\w])font-size:\s*([^;}]+?)\s*(?:;|})([ \t]*/\*\s*fixed: icon\s*\*/)?")
ALLOWED = re.compile(r"(var\(--font-size-[a-z0-9-]+\)|var\(--reader-fs,\s*[\d.]+em\)|var\(--glossary-fs,\s*var\(--font-size-[a-z0-9-]+\)\)|calc\(var\(--font-size-[a-z0-9-]+\)[^)]*\)|[\d.]+(em|%)|inherit)(\s*!important)?")

FONT_KEYS = sorted(k for k in DEFAULT_CONFIG["UI_PREFERENCES"] if k.startswith("FONT_SIZE_"))


def _token(key):
    return "--font-size-" + key.removeprefix("FONT_SIZE_").lower().replace("_", "-")


def test_styles_font_sizes_use_settings_tokens():
    """Literal sizes ignore Settings → Font Sizes; only relative em sizes and marked glyph icons may stay literal."""
    bad = [
        (STYLES.count("\n", 0, m.start()) + 1, m.group(1))
        for m in DECL.finditer(STYLES)
        if not ALLOWED.fullmatch(m.group(1)) and not m.group(2)
    ]
    assert bad == [], f"literal font-size in styles.css (line, value): {bad}"


def test_every_font_token_is_configurable():
    used = set(re.findall(r"var\((--font-size-[a-z0-9-]+)\)", STYLES))
    configured = {_token(k) for k in FONT_KEYS}
    assert used <= configured, f"tokens with no Settings control: {sorted(used - configured)}"


def test_font_keys_wired_through_settings_and_theme(client):
    css = client.get("/api/ui-theme.css").text
    root_block = STYLES[STYLES.index(":root"):STYLES.index("}", STYLES.index(":root"))]
    for key in FONT_KEYS:
        token = _token(key)
        assert f'id="{key}"' in SETTINGS, f"{key} has no Settings dropdown"
        assert f'"{key}": parseInt(document.getElementById(\'{key}\')' in SAVE_JS, f"{key} is not saved"
        assert f"{token}: {DEFAULT_CONFIG['UI_PREFERENCES'][key]}px;" in css, f"{token} missing from /api/ui-theme.css"
        assert f"{token}:" in root_block, f"{token} has no :root fallback in styles.css"


def test_styles_do_not_redefine_bootstrap_spacing_classes():
    """Bootstrap's .mt-5 / .py-5 are 3rem !important, so a pixel meaning for the same name never applies."""
    clashes = re.findall(r"\.[mp][tbsexy]?-[1-5](?![\w-])", STYLES)
    assert clashes == [], f"styles.css redefines Bootstrap spacing classes: {clashes}"
