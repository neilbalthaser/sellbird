#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# update_bundle_lock.sh — Regenerate requirements-bundle.lock directly from
# pyproject.toml [project.dependencies] (excluding optional [tray]/[dev])
# using the exact pinned macOS arm64 CPython 3.12 runtime.
#
# Run this whenever [project.dependencies] in pyproject.toml changes:
#   ./scripts/update_bundle_lock.sh
# ---------------------------------------------------------------------------
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
CACHE_DIR="$HOME/Library/Caches/sellbird-bundle"
LOCK_FILE="$REPO_ROOT/requirements-bundle.lock"

if [[ "$(uname -s)" != "Darwin" || "$(uname -m)" != "arm64" ]]; then
    echo "ERROR: update_bundle_lock.sh must run on macOS Apple Silicon (arm64)." >&2
    exit 1
fi

# shellcheck source=_bundle_python.sh
source "$SCRIPT_DIR/_bundle_python.sh"

PY_TARBALL="$(ensure_pinned_python_tarball "$CACHE_DIR")"
WORK_DIR="$(mktemp -d /tmp/sellbird-lockgen.XXXXXX)"
trap 'rm -rf "$WORK_DIR"' EXIT

tar -xzf "$PY_TARBALL" -C "$WORK_DIR"
PY="$WORK_DIR/python/bin/python3"
WHEELS="$WORK_DIR/wheels"
DEPS_TXT="$WORK_DIR/pyproject-deps.txt"
mkdir -p "$WHEELS"

# Extract [project.dependencies] directly from pyproject.toml (single source of truth)
"$PY" - "$REPO_ROOT/pyproject.toml" "$DEPS_TXT" <<'PYEOF'
import pathlib, sys, tomllib

pyproject = tomllib.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
deps = pyproject["project"]["dependencies"]
assert isinstance(deps, list) and deps, "No [project.dependencies] found in pyproject.toml"
for d in deps:
    low = d.lower()
    assert not low.startswith("pystray") and not low.startswith("pillow"), f"Tray dep found in core dependencies: {d}"
pathlib.Path(sys.argv[2]).write_text("\n".join(deps) + "\n", encoding="utf-8")
print(f"==> Extracted {len(deps)} core dependencies from pyproject.toml")
PYEOF

echo "==> Resolving and downloading macOS arm64 binary wheels..."
"$PY" -m pip download --quiet --no-input --disable-pip-version-check \
    --only-binary=:all: --dest "$WHEELS" -r "$DEPS_TXT"

"$PY" - "$WHEELS" "$LOCK_FILE" "$PBS_FILENAME" <<'PYEOF'
import hashlib, pathlib, sys, zipfile
from email.parser import Parser

wheels_dir = pathlib.Path(sys.argv[1])
out_path = pathlib.Path(sys.argv[2])
pbs_name = sys.argv[3]

entries = {}
for whl in sorted(wheels_dir.glob("*.whl")):
    sha = hashlib.sha256(whl.read_bytes()).hexdigest()
    with zipfile.ZipFile(whl) as zf:
        meta_name = next(n for n in zf.namelist() if n.endswith(".dist-info/METADATA"))
        msg = Parser().parsestr(zf.read(meta_name).decode("utf-8"))
        name = msg["Name"]
        version = msg["Version"]
    key = name.lower().replace("_", "-")
    entries.setdefault(key, (name, version, []))[2].append(sha)

lines = [
    "# Hash-pinned bundle lockfile for macOS arm64 (CPython 3.12, no tray extra).",
    f"# Generated directly from pyproject.toml [project.dependencies] via {pbs_name}.",
    "# Regenerate with: ./scripts/update_bundle_lock.sh",
    "",
]
for key in sorted(entries):
    name, version, hashes = entries[key]
    assert key not in ("pystray", "pillow", "pil"), f"Unexpected tray dep: {name}"
    hash_args = " \\\n    ".join(f"--hash=sha256:{h}" for h in sorted(set(hashes)))
    lines.append(f"{name}=={version} \\\n    {hash_args}")

out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
print(f"==> Wrote {len(entries)} hash-pinned packages to {out_path}")
PYEOF

echo "==> Verifying hash-checked install and pip check..."
"$PY" -m pip install --quiet --no-input --disable-pip-version-check \
    --require-hashes --no-deps --only-binary=:all: \
    --no-index --find-links "$WHEELS" -r "$LOCK_FILE"
"$PY" -m pip check
echo "==> requirements-bundle.lock verified cleanly."
