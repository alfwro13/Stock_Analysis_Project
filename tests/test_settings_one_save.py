"""The Settings page has one Save button; every editable control is saved by it, by a registered save group, or is excluded from the unsaved tracking."""

import re
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TEMPLATES = [ROOT / "templates" / "settings.html", *sorted((ROOT / "templates" / "settings").glob("*.html"))]
SCRIPTS = sorted((ROOT / "static" / "js").glob("settings_*.js"))
VOID = {"input", "br", "hr", "img", "meta", "link"}
CENTRAL_BUTTON_IDS = {"settings-save-btn", "unsavedLeaveSave"}


class _Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack = []
        self.buttons = []
        self.controls = []
        self._button = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "button":
            self._button = {"id": attrs.get("id"), "text": ""}
        if tag in ("input", "select", "textarea"):
            self.controls.append((tag, attrs, [dict(a) for _, a in self.stack]))
        if tag not in VOID:
            self.stack.append((tag, attrs))

    def handle_endtag(self, tag):
        if tag == "button" and self._button is not None:
            self.buttons.append(self._button)
            self._button = None
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break

    def handle_data(self, data):
        if self._button is not None:
            self._button["text"] += data


def _parse(path):
    page = _Page()
    page.feed(path.read_text(encoding="utf-8"))
    return page


def test_no_button_but_the_central_one_says_save():
    offenders = []
    for path in TEMPLATES:
        for button in _parse(path).buttons:
            if "save" in button["text"].lower() and button["id"] not in CENTRAL_BUTTON_IDS:
                offenders.append((path.name, button["text"].strip()))
    for path in SCRIPTS:
        source = path.read_text(encoding="utf-8")
        for label in re.findall(r"<button[^>]*>([^<]*)</button>", source):
            if "save" in label.lower():
                offenders.append((path.name, label))
        for name in re.findall(r"(?:const|let|var)\s+(\w+)\s*=\s*document\.createElement\('button'\)", source):
            for label in re.findall(rf"\b{name}\.(?:textContent|innerText)\s*=\s*['\"`]([^'\"`]*)", source):
                if "save" in label.lower():
                    offenders.append((path.name, label))
    assert offenders == []


def test_the_central_button_and_leave_dialog_exist_once():
    page = _parse(ROOT / "templates" / "settings.html")
    ids = [b["id"] for b in page.buttons]
    assert ids.count("settings-save-btn") == 1
    assert {"unsavedLeaveSave", "unsavedLeaveDiscard"} <= set(ids)
    assert "onclick=\"saveSettings()\"" in (ROOT / "templates" / "settings.html").read_text(encoding="utf-8")


def test_removed_per_card_save_functions_are_gone():
    removed = ("saveDataSources", "saveMcpPublicHost", "saveSmtpSettings", "dataSourceKeyAction", "data-ds-key-action")
    text = "".join(p.read_text(encoding="utf-8") for p in [*SCRIPTS, *TEMPLATES])
    assert [name for name in removed if name in text] == []


def test_every_save_group_has_a_container_and_a_registration():
    containers = set()
    for path in TEMPLATES:
        containers |= set(re.findall(r'data-save-group="([\w-]+)"', path.read_text(encoding="utf-8")))
    registered = set()
    for path in SCRIPTS:
        registered |= set(re.findall(r"registerSaveGroup\('([\w-]+)'", path.read_text(encoding="utf-8")))
    assert containers == registered and containers


def test_every_editable_control_is_saved_or_excluded_from_tracking():
    shared = (ROOT / "static" / "js" / "settings_shared.js").read_text(encoding="utf-8")
    unclaimed = []
    for path in TEMPLATES:
        for tag, attrs, ancestors in _parse(path).controls:
            if attrs.get("type") == "hidden" or "readonly" in attrs:
                continue
            if any("data-save-group" in a or "data-no-dirty" in a for a in ancestors) or "data-no-dirty" in attrs:
                continue
            ident = attrs.get("id") or ""
            klass = (attrs.get("class") or "").split()
            if "{{" in ident:
                continue
            if "data-notif-source" in attrs or ident == "STABLE_SHORTLIST_PRESET":
                continue
            if f"'{ident}'" in shared or any(f".{c}" in shared for c in klass if c.endswith(("-day", "-target", "-checkbox"))):
                continue
            unclaimed.append((path.name, tag, ident or attrs))
    assert unclaimed == []
