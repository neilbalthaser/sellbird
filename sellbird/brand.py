"""Optional display-name, UI theme, and host display-font customization for embedded hosts.

Standalone installs default to ``"Sellbird"`` with zero behavior change. Embedding
hosts (such as desktop agent apps) may pass generic environment variables in the
child environment to customize the display name (``SELLBIRD_APP_NAME``), select a
bundled theme preset (``SELLBIRD_THEME``), or supply host-licensed display serif
font files (``SELLBIRD_FONT_DIR`` / ``SELLBIRD_DISPLAY_FONTS``) over loopback HTTP
without modifying upstream files or injecting DOM/CSS across a WebView boundary.
"""

from __future__ import annotations

import html
import os
import re
from pathlib import Path

DEFAULT_APP_NAME = "Sellbird"
_MAX_NAME_LEN = 48
_WEB_DIR = Path(__file__).resolve().parent / "web"
_THEMES_DIR = _WEB_DIR / "themes"
_THEME_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_FONT_SLOTS = ("light", "regular", "italic")
_ALLOWED_FONT_SUFFIXES = {
    ".woff2": ("font/woff2", "woff2"),
    ".ttf": ("font/ttf", "truetype"),
    ".otf": ("font/otf", "opentype"),
}
_MAX_HOST_FONT_BYTES = 10 * 1024 * 1024  # 10 MB safety ceiling

# Matches HTML tags or protected elements (code/script/style) so prose-level
# replacement never alters URLs, attributes, filenames in <code>, or JS/CSS.
_HTML_TOKEN_RE = re.compile(
    r"(<code\b[^>]*>.*?</code>|<script\b[^>]*>.*?</script>|<style\b[^>]*>.*?</style>|<[^>]+>)",
    re.IGNORECASE | re.DOTALL,
)
_PROSE_BRAND_RE = re.compile(r"(?<![A-Za-z0-9_./-])Sellbird(?![A-Za-z0-9_-])")
_GUIDE_BRAND_RE = re.compile(r"(?<![A-Za-z0-9_./-])(Sellbird|sellbird)(?![A-Za-z0-9_.-])")
_NEWS_SECTION_RE = re.compile(
    r'<div class="help-section">\s*<h2>News and updates</h2>.*?</div>',
    re.DOTALL,
)


def app_name() -> str:
    """Return the configured display name, defaulting to ``"Sellbird"``."""
    raw = os.environ.get("SELLBIRD_APP_NAME", "")
    cleaned = "".join(
        ch if ord(ch) >= 32 and ord(ch) != 127 else " "
        for ch in raw
    )
    cleaned = " ".join(cleaned.split()).strip()
    if not cleaned:
        return DEFAULT_APP_NAME
    return cleaned[:_MAX_NAME_LEN]


def is_custom_brand() -> bool:
    """True when an embedding host provided a custom ``SELLBIRD_APP_NAME``."""
    return app_name() != DEFAULT_APP_NAME


def brand_slug(name: str | None = None) -> str:
    """Safe lowercase filename slug derived from the active display name."""
    target = (name or app_name()).lower()
    slug = re.sub(r"[^a-z0-9]+", "-", target).strip("-")
    return slug or "sellbird"


def ui_theme() -> str:
    """Return the validated theme preset name from ``SELLBIRD_THEME``, or ``""``."""
    raw = os.environ.get("SELLBIRD_THEME", "").strip().lower()
    if not raw or not _THEME_NAME_RE.match(raw):
        return ""
    candidate = (_THEMES_DIR / f"{raw}.css").resolve()
    themes_root = _THEMES_DIR.resolve()
    if not candidate.is_file() or not candidate.is_relative_to(themes_root):
        return ""
    return raw


def _validate_font_file(root: Path, filename: str) -> Path | None:
    """Resolve a single basename strictly inside ``root`` as a regular font file."""
    cleaned = filename.strip()
    if not cleaned or "/" in cleaned or "\\" in cleaned or cleaned in (".", ".."):
        return None
    target = (root / cleaned).resolve()
    if not target.is_relative_to(root):
        return None
    if target.suffix.lower() not in _ALLOWED_FONT_SUFFIXES:
        return None
    try:
        if not target.is_file() or target.stat().st_size > _MAX_HOST_FONT_BYTES:
            return None
    except OSError:
        return None
    return target


def host_display_fonts() -> dict[str, tuple[Path, str, str]]:
    """Return validated host display font files keyed by slot (``light``/``regular``/``italic``).

    Reads ``SELLBIRD_FONT_DIR`` and optional ``SELLBIRD_DISPLAY_FONTS``
    (``"light:FileA.ttf,regular:FileB.ttf,italic:FileC.ttf"``). When only
    ``SELLBIRD_FONT_DIR`` is set, looks for generic ``display-{slot}.{woff2,ttf,otf}``
    files inside that directory.
    """
    raw_dir = os.environ.get("SELLBIRD_FONT_DIR", "").strip()
    if not raw_dir:
        return {}
    try:
        root = Path(raw_dir).expanduser().resolve()
        if not root.is_dir():
            return {}
    except OSError:
        return {}

    explicit: dict[str, str] = {}
    spec = os.environ.get("SELLBIRD_DISPLAY_FONTS", "").strip()
    if spec:
        for entry in spec.split(","):
            slot, sep, fname = entry.partition(":")
            slot_key = slot.strip().lower()
            if sep and slot_key in _FONT_SLOTS and fname.strip():
                explicit[slot_key] = fname.strip()

    resolved: dict[str, tuple[Path, str, str]] = {}
    for slot in _FONT_SLOTS:
        candidates = (
            [explicit[slot]]
            if slot in explicit
            else [f"display-{slot}{ext}" for ext in (".woff2", ".ttf", ".otf")]
        )
        for fname in candidates:
            path = _validate_font_file(root, fname)
            if path is not None:
                media_type, css_format = _ALLOWED_FONT_SUFFIXES[path.suffix.lower()]
                resolved[slot] = (path, media_type, css_format)
                break
    return resolved


def host_font_css() -> str:
    """Return inline ``@font-face`` rules for validated host display fonts, or ``""``."""
    fonts = host_display_fonts()
    if not fonts:
        return ""
    slot_meta = {
        "light": ("normal", "300"),
        "regular": ("normal", "400"),
        "italic": ("italic", "300"),
    }
    rules = []
    for slot in _FONT_SLOTS:
        if slot not in fonts:
            continue
        _, _, css_format = fonts[slot]
        style, weight = slot_meta[slot]
        rules.append(
            f"@font-face{{font-family:'HostDisplay';font-style:{style};font-weight:{weight};"
            f"font-display:swap;src:url('/static/host-font/{slot}') format('{css_format}');}}"
        )
    return "\n".join(rules)


def render_branded_html(raw_html: str, name: str | None = None) -> str:
    """Inject metadata, optional theme/font links, and custom branding when active."""
    active = (name or app_name()).strip() or DEFAULT_APP_NAME
    escaped = html.escape(active, quote=True)
    meta_tag = f'<meta name="app-display-name" content="{escaped}">'

    if '<meta name="app-display-name"' not in raw_html:
        if '<meta name="referrer" content="same-origin">' in raw_html:
            out = raw_html.replace(
                '<meta name="referrer" content="same-origin">',
                f'<meta name="referrer" content="same-origin">\n{meta_tag}',
                1,
            )
        else:
            out = raw_html.replace("</head>", f"{meta_tag}\n</head>", 1)
    else:
        out = raw_html

    theme = ui_theme()
    if theme:
        out = out.replace('<html lang="en">', f'<html lang="en" data-ui-theme="{theme}">', 1)
        theme_link = f'<link rel="stylesheet" href="/static/themes/{theme}.css">'
        if '<link rel="stylesheet" href="/static/app.css">' in out:
            out = out.replace(
                '<link rel="stylesheet" href="/static/app.css">',
                f'<link rel="stylesheet" href="/static/app.css">\n{theme_link}',
                1,
            )
        else:
            out = out.replace("</head>", f"{theme_link}\n</head>", 1)

    font_rules = host_font_css()
    if font_rules:
        style_tag = f'<style id="host-display-fonts">\n{font_rules}\n</style>'
        out = out.replace("</head>", f"{style_tag}\n</head>", 1)

    if active == DEFAULT_APP_NAME:
        return out

    slug = brand_slug(active)
    out = out.replace(
        '<span class="logo" role="img" aria-label="Sellbird"></span>',
        f'<span class="logo-text">{escaped}</span>',
        1,
    )
    out = out.replace('aria-label="Sellbird, Today"', f'aria-label="{escaped}, Today"')
    out = out.replace('aria-label="Sellbird"', f'aria-label="{escaped}"')
    out = out.replace("'sellbird-never-email.csv'", f"'{slug}-never-email.csv'")

    parts = _HTML_TOKEN_RE.split(out)
    for i in range(0, len(parts), 2):
        parts[i] = _PROSE_BRAND_RE.sub(lambda _: escaped, parts[i])
    out = "".join(parts)

    about_section = (
        '<div class="help-section">\n'
        '    <h2>About</h2>\n'
        f'    <p>{escaped} runs locally on your computer, powered by the Sellbird open-source outreach engine (AGPL-3.0). '
        '<a href="https://github.com/neilbalthaser/sellbird" target="_blank" rel="noopener">View source</a>.</p>\n'
        '  </div>'
    )
    out = _NEWS_SECTION_RE.sub(
        lambda _: about_section,
        out,
        count=1,
    )
    return out


def _replace_brand_plain(text: str, active: str) -> str:
    """Plain-text (non-HTML-escaped), boundary-safe replacement preserving case and dotted filenames."""
    def _sub(match: re.Match[str]) -> str:
        word = match.group(1)
        return active if word[0].isupper() else active.lower()
    return _GUIDE_BRAND_RE.sub(_sub, text)


def brand_guide_document(doc: dict, name: str | None = None) -> dict:
    """Return a copy of the feature-guide JSON document branded for the active display name.

    Replaces standalone ``Sellbird`` / ``sellbird`` in user-facing fields without HTML escaping
    and leaves structural identifiers (``id``, ``parent``, ``children``, ``related``,
    ``capabilities``) untouched.
    """
    active = (name if name is not None else app_name()).strip() or DEFAULT_APP_NAME
    if active == DEFAULT_APP_NAME:
        return doc

    branded_nodes = []
    for node in doc.get("nodes", []):
        copied = dict(node)
        for key in ("title", "path", "availability", "summary", "details"):
            val = copied.get(key)
            if isinstance(val, str):
                copied[key] = _replace_brand_plain(val, active)
        if isinstance(copied.get("intents"), list):
            copied["intents"] = [
                _replace_brand_plain(item, active) if isinstance(item, str) else item
                for item in copied["intents"]
            ]
        if isinstance(copied.get("controls"), list):
            copied["controls"] = [
                {
                    "label": _replace_brand_plain(c.get("label", ""), active),
                    "effect": _replace_brand_plain(c.get("effect", ""), active),
                }
                if isinstance(c, dict)
                else c
                for c in copied["controls"]
            ]
        branded_nodes.append(copied)
    return {
        "schema_version": doc.get("schema_version", 1),
        "nodes": branded_nodes,
    }
