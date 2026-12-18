"""Optional display-name customization for embedded host apps (``SELLBIRD_APP_NAME``).

Standalone installs default to ``"Sellbird"`` with zero behavior change. Embedding
hosts (such as desktop agent apps) may pass ``SELLBIRD_APP_NAME`` in the child
environment to present a host-native workspace name across the web UI and API
status messages without modifying upstream files or injecting scripts/CSS.
"""

from __future__ import annotations

import html
import os
import re

DEFAULT_APP_NAME = "Sellbird"
_MAX_NAME_LEN = 48

# Matches HTML tags or protected elements (code/script/style) so prose-level
# replacement never alters URLs, attributes, filenames in <code>, or JS/CSS.
_HTML_TOKEN_RE = re.compile(
    r"(<code\b[^>]*>.*?</code>|<script\b[^>]*>.*?</script>|<style\b[^>]*>.*?</style>|<[^>]+>)",
    re.IGNORECASE | re.DOTALL,
)
_PROSE_BRAND_RE = re.compile(r"(?<![A-Za-z0-9_./-])Sellbird(?![A-Za-z0-9_-])")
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


def render_branded_html(raw_html: str, name: str | None = None) -> str:
    """Inject ``<meta name="app-display-name">`` and apply custom branding when active."""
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
