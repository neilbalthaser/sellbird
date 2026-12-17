"""Seed the home folder with the files the app needs before its first run.

A pipx install puts the package in site-packages and the editable defaults
(sellbird.yaml, .env.example, prompts/, skills/) in ``<prefix>/share/
Sellbird`` (pyproject's data-files). The home folder starts empty, so
every command first copies over whatever is missing. It never overwrites:
those files are the user's to edit, and a re-seed after an upgrade must not
undo their changes. A checkout is its own source, so there only data/ is
created.
"""

import os
import shutil
import sys
from pathlib import Path

from sellbird import paths

SEED_GLOBS = ("prompts/*.md", "skills/*.md", "sellbird.yaml", ".env.example")
_GENERATED_REL_PATHS = frozenset({"skills/product_knowledge.md", "skills/competitive_intel.md"})


def ensure_private_data_dir(home: Path) -> Path:
    """Create ``home/data`` and enforce owner-only 0700 permissions on POSIX."""
    data_dir = Path(home) / "data"
    if data_dir.is_symlink():
        raise OSError(f"Refusing symlinked data directory: {data_dir}")
    data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(data_dir, 0o700)
    return data_dir


def bundled_defaults() -> Path | None:
    """Where the shipped default files are, or None when there are none."""
    # The checkout is the source even when SELLBIRD_HOME moves the home.
    if paths.is_checkout(paths.PACKAGE_ROOT):
        return paths.PACKAGE_ROOT
    shared = Path(sys.prefix) / "share" / paths.APP_DIR
    return shared if shared.is_dir() else None


def _has_symlink_ancestor(path: Path, stop_at: Path) -> bool:
    cur = path
    while cur != stop_at and cur != cur.parent:
        if cur.is_symlink():
            return True
        cur = cur.parent
    return False


def seed_home(home: Path, source: Path | None) -> list[str]:
    """Create data/ and copy missing defaults; return the relative paths created."""
    home = Path(home)
    ensure_private_data_dir(home)
    if source is None or Path(source).resolve() == home.resolve():
        return []
    home_resolved = home.resolve()
    source = Path(source)
    created = []
    for pattern in SEED_GLOBS:
        for src in sorted(source.glob(pattern)):
            if not src.is_file():
                continue
            rel = src.relative_to(source)
            if rel.as_posix() in _GENERATED_REL_PATHS:
                continue
            dest = home / rel
            # Never follow a symlinked parent directory or write outside home.
            if _has_symlink_ancestor(dest.parent, home):
                continue
            # A dangling symlink counts as present: never write through it.
            if dest.exists() or dest.is_symlink():
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            if not dest.parent.resolve().is_relative_to(home_resolved):
                continue
            shutil.copyfile(src, dest)
            created.append(rel.as_posix())
    return created
