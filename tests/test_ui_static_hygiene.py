"""The workspace page stays self-contained: nothing remote, nothing inline, no dangling ids."""

from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[1] / "polyfax_agent"
STATIC = PACKAGE / "static"
VENDOR = STATIC / "vendor"
SCRIPTS = sorted(STATIC.glob("*.js"))
OWN_FILES = [p for p in STATIC.rglob("*") if p.is_file() and VENDOR not in p.parents
             and p.suffix in (".html", ".css", ".js", ".svg")]
BANNED = ("biofax", "metafax", "mathfax", "artifax", "shbt", "ecoli", "sbml", "chassis_profile", "pathway_dossier",
          "synthesis_dossier", "math_dossier", "auto_fill", "auto-fill", "autofill")
TABS = ("waves", "dossier", "spec", "primal", "audit")
# Text the user reads or types against, never an address the page loads: the shape of a repository URL.
ADDRESS_EXAMPLES = {"https://github.com/", "https://github.com/owner/repo"}


class Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids: list[str] = []
        self.tags: list[tuple[str, dict]] = []
        self.inline_script = False
        self._in_script = False

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        self.tags.append((tag, values))
        if "id" in values:
            self.ids.append(values["id"])
        self._in_script = tag == "script"

    def handle_data(self, data):
        if self._in_script and data.strip():
            self.inline_script = True

    def handle_endtag(self, tag):
        self._in_script = False


@pytest.fixture(scope="module")
def page() -> Page:
    parser = Page()
    parser.feed((STATIC / "index.html").read_text(encoding="utf-8"))
    return parser


def test_no_inline_script_style_or_handler(page):
    assert not page.inline_script
    for tag, attrs in page.tags:
        assert tag != "style", "styles live in styles.css"
        assert "style" not in attrs, (tag, attrs)
        assert not [name for name in attrs if name.startswith("on")], (tag, attrs)
        if tag == "script":
            assert attrs.get("src", "").startswith("/static/"), attrs
    assert len(page.ids) == len(set(page.ids)), "duplicate ids"


def test_every_asset_is_local_and_present(page):
    references = [attrs[key] for _, attrs in page.tags for key in ("src", "href") if attrs.get(key)]
    assert references
    for reference in references:
        assert reference.startswith(("/static/", "#")), reference
        if reference.startswith("/static/"):
            assert (STATIC / reference.removeprefix("/static/")).is_file(), reference
    stylesheets = [STATIC / "styles.css", VENDOR / "katex" / "katex.min.css"]
    for sheet in stylesheets:
        for target in re.findall(r"url\(\s*['\"]?([^'\")]+)", sheet.read_text(encoding="utf-8")):
            assert not target.startswith(("http:", "https:", "//")), (sheet.name, target)
        assert "@import" not in sheet.read_text(encoding="utf-8")
    for path in OWN_FILES:
        urls = re.findall(r"https?://[^\s\"'`)<]+", path.read_text(encoding="utf-8"))
        assert all(url.startswith("http://www.w3.org/") or url in ADDRESS_EXAMPLES for url in urls), (path.name, urls)


def test_every_referenced_id_exists(page):
    ids = set(page.ids)
    for script in SCRIPTS:
        source = script.read_text(encoding="utf-8")
        literal = set(re.findall(r"""(?:\$|getElementById)\(\s*["']([A-Za-z][\w-]*)["']\s*\)""", source))
        assert literal <= ids, (script.name, sorted(literal - ids))
        for template in re.findall(r"\$\(`([^`]*)`\)", source):
            assert template == "tab-${name}", (script.name, template)
    assert {f"tab-{name}" for name in TABS} <= ids


def test_scripts_cannot_evaluate_text_or_write_style_attributes():
    sinks = []
    for script in SCRIPTS:
        source = script.read_text(encoding="utf-8")
        for pattern in (r"\beval\s*\(", r"new Function\b", r"document\.write", r"insertAdjacentHTML", r"outerHTML",
                        r"""setAttribute\(\s*["']style""", r"cssText", r"""setTimeout\(\s*["']""",
                        r"""createElement\(\s*["'](?:script|style)["']"""):
            assert not re.search(pattern, source), (script.name, pattern)
        sinks += [script.name] * len(re.findall(r"\.innerHTML\s*=", source))
    assert sinks == ["inspector.js"], "the only HTML sink is the escaping Markdown renderer"
    renderer = (STATIC / "inspector.js").read_text(encoding="utf-8")
    for kind in ("html", "image", "link"):
        assert f"renderer.{kind} = " in renderer
    assert "trust: false" in renderer


def test_no_foreign_domain_vocabulary_or_shortcut_approval():
    paths = OWN_FILES + list((PACKAGE / "web").rglob("*.py")) + list((PACKAGE / "service").rglob("*.py"))
    paths += [p for p in VENDOR.rglob("*") if p.is_file() and p.suffix in (".js", ".css", ".md")]
    for path in paths:
        text = path.read_text(encoding="utf-8").lower()
        # Word boundaries keep "shbt" and friends from matching inside minified vendor identifiers.
        hits = [word for word in BANNED if re.search(rf"(?<![a-z]){word}(?![a-z])", text)]
        assert not hits, (path.name, hits)


def test_vendored_files_match_their_checksums():
    listed = {}
    for line in (VENDOR / "CHECKSUMS.sha256").read_text().splitlines():
        digest, name = line.split(maxsplit=1)
        listed[name.strip()] = digest
    present = {p.relative_to(VENDOR).as_posix() for p in VENDOR.rglob("*") if p.is_file()}
    present -= {"CHECKSUMS.sha256", "LICENSES.md"}
    assert set(listed) == present
    for name, digest in listed.items():
        assert hashlib.sha256((VENDOR / name).read_bytes()).hexdigest() == digest, name


def test_brand_assets_are_vector_and_transparent():
    for name in ("polyfax-emblem.svg", "favicon.svg"):
        text = (STATIC / name).read_text(encoding="utf-8")
        assert "<image" not in text and "base64" not in text, name
        assert "#2DD4BF" in text and re.search("#5B21B6|#6D28D9", text), name
    emblem = (STATIC / "polyfax-emblem.svg").read_text(encoding="utf-8")
    widths = [float(w) for w in re.findall(r'<rect[^>]*\bwidth="([\d.]+)"', emblem)]
    assert all(width < 50 for width in widths), "no background box behind the emblem"
    assert (STATIC / "favicon.ico").read_bytes()[:4] == b"\x00\x00\x01\x00"
    assert (STATIC / "favicon-32x32.png").read_bytes()[1:4] == b"PNG"


def test_palette_rules():
    sheet = (STATIC / "styles.css").read_text(encoding="utf-8")
    assert not re.search(r"#000(?:000)?\b", sheet) and "backdrop-filter" not in sheet and "blur(" not in sheet
    for token in ("--bg-well: #070911", "--bg-canvas: #0A0D16", "--bg-chrome: #0E121F", "--bg-card: #131829",
                  "--bg-elevated: #1A2136", "--edge-dual-hairline", "@keyframes polyfax-stage-pulse"):
        assert token in sheet, token
    page_source = (STATIC / "index.html").read_text(encoding="utf-8")
    assert '<meta name="theme-color" content="#0A0D16">' in page_source


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_scripts_parse():
    for script in SCRIPTS:
        subprocess.run(["node", "--check", str(script)], check=True, capture_output=True)


def test_the_key_modal_is_masked_and_nothing_keeps_the_key_in_the_browser(page):
    fields = {attrs["id"]: (tag, attrs) for tag, attrs in page.tags if attrs.get("id", "").startswith("key-")}
    assert {"key-pill", "key-banner", "key-modal", "key-input", "key-save", "key-clear"} <= set(fields)
    assert fields["key-modal"][0] == "dialog"
    tag, attrs = fields["key-input"]
    assert tag == "input" and attrs["type"] == "password" and attrs["autocomplete"] == "off" and "value" not in attrs
    source = (STATIC / "index.html").read_text(encoding="utf-8")
    assert "Stored in server RAM for this session only; never written to disk." in source
    script = (STATIC / "app.js").read_text(encoding="utf-8")
    for sink in ("localStorage", "sessionStorage", "document.cookie", "indexedDB", "console."):
        assert sink not in script, sink
