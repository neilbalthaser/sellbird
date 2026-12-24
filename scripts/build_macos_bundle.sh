#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# build_macos_bundle.sh — Build reproducible, signed macOS arm64 bundles for
# the Sellbird outreach engine and its optional LinkedIn Chromium add-on.
#
# Release usage (strict: clean tree, tag <tag-prefix><ver> on HEAD and origin):
#   ./scripts/build_macos_bundle.sh --base-url <url> --key-file <pem>
#
# Local smoke/dev build (skips git cleanliness & remote tag check):
#   ./scripts/build_macos_bundle.sh --allow-dirty --skip-sign
#
# Options:
#   --version <ver>          Override engine version (default: pyproject.toml version)
#   --artifact-prefix <pfx>  Tarball filename prefix (default: sellbird)
#   --tag-prefix <pfx>       Git release tag prefix (default: sellbird-engine-v)
#   --bundle-label <label>   Title label in THIRD_PARTY_NOTICES (default: SELLBIRD)
#   --smoke-app-name <name>  SELLBIRD_APP_NAME used in /tmp smoke test (default: Sellbird)
#   --base-url <url>         Public download base URL (default: https://example.invalid/sellbird)
#   --key-file <path>        Ed25519 private key PEM (required unless --skip-sign)
#   --out-dir <dir>          Output directory (default: ./dist)
#   --allow-dirty            Allow uncommitted working tree & untagged HEAD (dev smoke only)
#   --skip-sign              Skip Ed25519 signing of manifest.json (CI/dry-run only)
#   --skip-tests             Skip full CPython 3.12 pytest suite (local script dev only)
# ---------------------------------------------------------------------------
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

# shellcheck source=_bundle_python.sh
source "$SCRIPT_DIR/_bundle_python.sh"

ARTIFACT_PREFIX="sellbird"
TAG_PREFIX="sellbird-engine-v"
BUNDLE_LABEL="SELLBIRD"
SMOKE_APP_NAME="Sellbird"
BASE_URL="https://example.invalid/sellbird"
KEY_FILE=""
OUT_DIR="$REPO_ROOT/dist"
CACHE_DIR="$HOME/Library/Caches/sellbird-bundle"
VERSION_OVERRIDE=""
ALLOW_DIRTY=0
SKIP_SIGN=0
SKIP_TESTS=0

while [[ $# -gt 0 ]]; do
    case "$1" in
        --version) VERSION_OVERRIDE="$2"; shift 2 ;;
        --artifact-prefix) ARTIFACT_PREFIX="$2"; shift 2 ;;
        --tag-prefix) TAG_PREFIX="$2"; shift 2 ;;
        --bundle-label) BUNDLE_LABEL="$2"; shift 2 ;;
        --smoke-app-name) SMOKE_APP_NAME="$2"; shift 2 ;;
        --base-url) BASE_URL="${2%/}"; shift 2 ;;
        --key-file) KEY_FILE="$2"; shift 2 ;;
        --out-dir) OUT_DIR="$2"; shift 2 ;;
        --allow-dirty) ALLOW_DIRTY=1; shift ;;
        --skip-sign) SKIP_SIGN=1; shift ;;
        --skip-tests) SKIP_TESTS=1; shift ;;
        -h|--help)
            sed -n '2,25p' "$0"
            exit 0
            ;;
        *)
            echo "Unknown option: $1" >&2
            exit 1
            ;;
    esac
done

# Locate OpenSSL 3 (macOS /usr/bin/openssl is LibreSSL and lacks Ed25519 support)
find_openssl3() {
    for candidate in /opt/homebrew/bin/openssl /opt/homebrew/opt/openssl@3/bin/openssl /usr/local/opt/openssl@3/bin/openssl openssl; do
        if command -v "$candidate" >/dev/null 2>&1; then
            if "$candidate" version 2>/dev/null | grep -qi "^OpenSSL 3"; then
                echo "$candidate"
                return 0
            fi
        fi
    done
    return 1
}

if [[ "$(uname -s)" != "Darwin" || "$(uname -m)" != "arm64" ]]; then
    echo "ERROR: build_macos_bundle.sh must run on macOS Apple Silicon (arm64)." >&2
    exit 1
fi

if [[ "$SKIP_SIGN" -eq 0 ]]; then
    OPENSSL3="$(find_openssl3)" || {
        echo "ERROR: OpenSSL 3 is required for Ed25519 signing (brew install openssl@3)." >&2
        exit 1
    }
    if [[ -z "$KEY_FILE" || ! -f "$KEY_FILE" ]]; then
        echo "ERROR: Pass --key-file <path-to-ed25519.pem> (or --skip-sign for unsigned dry-runs)." >&2
        exit 1
    fi
fi

# Read project version from pyproject.toml (compatible with macOS system Python 3.9+)
ENGINE_VERSION="${VERSION_OVERRIDE:-$(python3 - "$REPO_ROOT/pyproject.toml" <<'PYEOF'
import pathlib, re, sys
text = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8")
m = re.search(r'(?m)^version\s*=\s*"([^"]+)"', text)
assert m, "version not found in pyproject.toml"
print(m.group(1))
PYEOF
)}"
RELEASE_TAG="${TAG_PREFIX}${ENGINE_VERSION}"
HEAD_COMMIT="$(git -C "$REPO_ROOT" rev-parse HEAD)"

echo "==> Building ${ARTIFACT_PREFIX} engine v${ENGINE_VERSION} (commit ${HEAD_COMMIT:0:12})"

# 1. Preconditions
if [[ -f "$REPO_ROOT/scripts/verify_guide.py" ]]; then
    python3 "$REPO_ROOT/scripts/verify_guide.py"
fi
if [[ "$ALLOW_DIRTY" -eq 0 ]]; then
    if [[ -n "$(git -C "$REPO_ROOT" status --porcelain)" ]]; then
        echo "ERROR: Working tree is dirty. Commit or stash changes before a release build (or pass --allow-dirty for local smoke)." >&2
        exit 1
    fi
    TAG_COMMIT="$(git -C "$REPO_ROOT" rev-list -n 1 "$RELEASE_TAG" 2>/dev/null || true)"
    if [[ "$TAG_COMMIT" != "$HEAD_COMMIT" ]]; then
        echo "ERROR: Release tag '$RELEASE_TAG' does not point to HEAD ($HEAD_COMMIT)." >&2
        echo "       Run: git tag -a $RELEASE_TAG -m 'Sellbird engine $ENGINE_VERSION' && git push origin $RELEASE_TAG" >&2
        exit 1
    fi
    REMOTE_TAG_CHECK="$(git -C "$REPO_ROOT" ls-remote --tags origin "refs/tags/${RELEASE_TAG}" "refs/tags/${RELEASE_TAG}^{}")"
    if [[ -z "$REMOTE_TAG_CHECK" ]] || ! grep -q "$HEAD_COMMIT" <<<"$REMOTE_TAG_CHECK"; then
        echo "ERROR: Release tag '$RELEASE_TAG' pointing to $HEAD_COMMIT is not pushed to origin (required for AGPL §6d Corresponding Source)." >&2
        exit 1
    fi
    echo "    Verified clean tree and public tag $RELEASE_TAG on origin."
else
    echo "    WARNING: --allow-dirty set; skipping git cleanliness and remote tag checks (DEV SMOKE ONLY)."
fi

WORK_DIR="$(mktemp -d /tmp/sellbird-bundle.XXXXXX)"
trap 'rm -rf "$WORK_DIR"' EXIT

SRC_STAGE="$WORK_DIR/src"
ENGINE_ROOT="$WORK_DIR/engine"
ADDON_ROOT="$WORK_DIR/linkedin"
WHEEL_DIR="$WORK_DIR/wheelhouse"
mkdir -p "$SRC_STAGE" "$ENGINE_ROOT" "$ADDON_ROOT" "$WHEEL_DIR" "$CACHE_DIR" "$OUT_DIR"

# 2. Clean source export
if [[ "$ALLOW_DIRTY" -eq 0 ]]; then
    git -C "$REPO_ROOT" archive HEAD | tar -x -C "$SRC_STAGE"
else
    rsync -a --exclude='.git' --exclude='.venv' --exclude='dist' --exclude='__pycache__' --exclude='.pytest_cache' "$REPO_ROOT/" "$SRC_STAGE/"
fi

# Embed exact build commit inside the staged source copy (never touches the repo working tree)
cat > "$SRC_STAGE/sellbird/_build_info.py" <<EOF
"""Auto-generated at bundle build time."""
COMMIT = "${HEAD_COMMIT}"
ENGINE_VERSION = "${ENGINE_VERSION}"
EOF

# 3. Download and verify pinned python-build-standalone
PY_TARBALL="$(ensure_pinned_python_tarball "$CACHE_DIR")"
echo "==> Extracting verified Python runtime..."
mkdir -p "$WORK_DIR/py_extract"
tar -xzf "$PY_TARBALL" -C "$WORK_DIR/py_extract"
mv "$WORK_DIR/py_extract/python"/* "$ENGINE_ROOT/"
ENGINE_PY="$ENGINE_ROOT/bin/python3"

# 4. Install hash-pinned dependencies + sellbird wheel (no tray extra)
echo "==> Installing hash-pinned dependencies from requirements-bundle.lock..."
"$ENGINE_PY" -m pip install --quiet --no-input --disable-pip-version-check \
    --require-hashes --no-deps --only-binary=:all: \
    -r "$SRC_STAGE/requirements-bundle.lock"

echo "==> Building sellbird wheel in isolated build env..."
BUILD_VENV="$WORK_DIR/build_venv"
"$ENGINE_PY" -m venv "$BUILD_VENV"
"$BUILD_VENV/bin/python3" -m pip install --quiet --no-input --disable-pip-version-check "setuptools>=77.0,<81" "wheel>=0.45,<1"
"$BUILD_VENV/bin/python3" -m pip wheel --quiet --no-deps --no-build-isolation \
    -w "$WHEEL_DIR" "$SRC_STAGE"

SELLBIRD_WHL="$(ls "$WHEEL_DIR"/sellbird-*.whl | head -n 1)"
"$ENGINE_PY" -m pip install --quiet --no-input --disable-pip-version-check \
    --no-deps "$SELLBIRD_WHL"

# Fail immediately if pyproject.toml declares any dependency missing from requirements-bundle.lock
echo "==> Verifying dependency completeness (pip check)..."
if ! "$ENGINE_PY" -m pip check; then
    echo "ERROR: Bundled runtime has missing or incompatible dependencies! Run ./scripts/update_bundle_lock.sh." >&2
    exit 1
fi

# Verify pystray / PIL did NOT enter the bundle
if "$ENGINE_PY" -I -B -c "import importlib.util, sys; sys.exit(0 if (importlib.util.find_spec('pystray') or importlib.util.find_spec('PIL')) else 1)"; then
    echo "ERROR: pystray or Pillow leaked into the engine bundle!" >&2
    exit 1
fi

# 5. Immutable & relocatable runtime
echo "==> Hardening runtime (compileall, relative -I -B -u trampoline, strip tests/harvey)..."
SITE_PACKAGES="$ENGINE_ROOT/lib/python3.12/site-packages"
rm -rf "$SITE_PACKAGES/harvey" "$ENGINE_ROOT/bin/harvey" "$ENGINE_ROOT/share/doc"
find "$SITE_PACKAGES" -type d \( -name "tests" -o -name "test" \) -path "*/sellbird/*" -prune -exec rm -rf {} +

# Replace bin/sellbird with a relocatable POSIX sh trampoline:
# -I isolates sys.path/PYTHON* env; -B disables .pyc writes (required because -I ignores PYTHONDONTWRITEBYTECODE);
# -u keeps stdout/stderr unbuffered (required because -I ignores PYTHONUNBUFFERED).
cat > "$ENGINE_ROOT/bin/sellbird" <<'EOF'
#!/bin/sh
set -e
DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
exec "$DIR/python3" -I -B -u -m sellbird "$@"
EOF
chmod 0755 "$ENGINE_ROOT/bin/sellbird"

# Scan sellbird source for runtime calls to bare console script names ("sellbird") instead of sys.executable -m
"$ENGINE_PY" -I -B - "$SITE_PACKAGES/sellbird" <<'PYEOF'
import pathlib, re, sys
root = pathlib.Path(sys.argv[1])
bad = []
pat = re.compile(r'subprocess\.(?:run|Popen|check_output|check_call)\s*\(\s*\[\s*["\']sellbird["\']')
for py in root.rglob("*.py"):
    text = py.read_text(encoding="utf-8", errors="ignore")
    if pat.search(text):
        bad.append(str(py))
if bad:
    print("ERROR: Direct subprocess call to bare 'sellbird' console script found:", bad, file=sys.stderr)
    sys.exit(1)
print("    Console-script invocation audit: clean")
PYEOF

"$ENGINE_PY" -m compileall -q "$ENGINE_ROOT/lib/python3.12"

# Read exact version metadata from the bundled engine itself
VERSION_JSON="$(env -i PATH=/usr/bin:/bin HOME="$WORK_DIR/fakehome" SELLBIRD_HOME="$WORK_DIR/ver_ws" \
    "$ENGINE_ROOT/bin/sellbird" workspace version --json)"
echo "    Engine workspace version: $VERSION_JSON"
CONTRACT_VERSION="$(python3 -c "import json, sys; print(json.loads(sys.argv[1])['contract_version'])" "$VERSION_JSON")"
CHROMIUM_REV="$(python3 -c "import json, sys; print(json.loads(sys.argv[1])['chromium_headless_shell_revision'])" "$VERSION_JSON")"
if [[ -z "$CHROMIUM_REV" ]]; then
    echo "ERROR: Could not determine chromium_headless_shell_revision from bundled Playwright." >&2
    exit 1
fi

# 6. LinkedIn add-on (separate staging root, headless shell only, no ffmpeg)
echo "==> Installing Playwright chromium-headless-shell (revision $CHROMIUM_REV) into separate add-on root..."
mkdir -p "$ADDON_ROOT/browsers"
CACHED_SHELL="$CACHE_DIR/browsers/chromium_headless_shell-${CHROMIUM_REV}"
if [[ -d "$CACHED_SHELL" ]]; then
    echo "    Reusing cached chromium_headless_shell-${CHROMIUM_REV} from $CACHE_DIR/browsers"
    cp -a "$CACHED_SHELL" "$ADDON_ROOT/browsers/"
else
    PLAYWRIGHT_BROWSERS_PATH="$ADDON_ROOT/browsers" \
        "$ENGINE_PY" -I -B -m playwright install chromium-headless-shell
    # Playwright bundles ffmpeg alongside chromium on some releases; strip it so the add-on ships zero ffmpeg binaries.
    rm -rf "$ADDON_ROOT/browsers"/ffmpeg*
    mkdir -p "$CACHE_DIR/browsers"
    TMP_CACHE="${CACHED_SHELL}.tmp.$$"
    rm -rf "$TMP_CACHE"
    cp -a "$ADDON_ROOT/browsers/chromium_headless_shell-${CHROMIUM_REV}" "$TMP_CACHE"
    mv "$TMP_CACHE" "$CACHED_SHELL"
fi

if [[ ! -d "$ADDON_ROOT/browsers/chromium_headless_shell-${CHROMIUM_REV}" ]]; then
    echo "ERROR: Expected $ADDON_ROOT/browsers/chromium_headless_shell-${CHROMIUM_REV} after install." >&2
    exit 1
fi
# Ensure ffmpeg is absent anywhere inside the add-on bundle
if find "$ADDON_ROOT/browsers" -iname "*ffmpeg*" | grep -q .; then
    echo "ERROR: Unexpected ffmpeg artifact found in LinkedIn add-on." >&2
    exit 1
fi

# 7. Code-signature gate (verify every Mach-O, ad-hoc re-sign any invalidated binary, fail on any invalid)
verify_macho_signatures() {
    local target_dir="$1"
    local label="$2"
    local checked=0
    local resigned=0
    while IFS= read -r -d '' f; do
        if file -b "$f" | grep -q "Mach-O"; then
            checked=$((checked + 1))
            if ! codesign -v --strict "$f" >/dev/null 2>&1; then
                codesign --force --sign - "$f" >/dev/null 2>&1
                resigned=$((resigned + 1))
            fi
            if ! codesign -v --strict "$f" >/dev/null 2>&1; then
                echo "ERROR: Invalid code signature after ad-hoc sign on $f" >&2
                exit 1
            fi
        fi
    done < <(find "$target_dir" -type f -print0)
    echo "    Code-signature check ($label): $checked Mach-O binaries verified ($resigned ad-hoc re-signed)."
}

echo "==> Verifying Mach-O code signatures..."
verify_macho_signatures "$ENGINE_ROOT" "engine"
verify_macho_signatures "$ADDON_ROOT" "linkedin-addon"

# 8. Legal files (engine gets LICENSE, NOTICE, full THIRD_PARTY_NOTICES.txt; Chromium-only add-on gets THIRD_PARTY_NOTICES.txt)
echo "==> Generating LICENSE, NOTICE, and complete THIRD_PARTY_NOTICES..."
cp "$SRC_STAGE/LICENSE" "$ENGINE_ROOT/LICENSE"
cp "$SRC_STAGE/NOTICE" "$ENGINE_ROOT/NOTICE"

"$ENGINE_PY" -I -B - "$SITE_PACKAGES" "$ENGINE_ROOT/THIRD_PARTY_NOTICES.txt" "$PBS_FILENAME" "$BUNDLE_LABEL" <<'PYEOF'
import importlib.metadata as md
import pathlib, sys

site = pathlib.Path(sys.argv[1])
out_path = pathlib.Path(sys.argv[2])
pbs_name = sys.argv[3]
label = sys.argv[4]

sections = [
    f"THIRD-PARTY SOFTWARE NOTICES — {label} ENGINE BUNDLE\n"
    "======================================================\n\n"
    "This bundle contains the Sellbird outreach engine (AGPL-3.0-only; see LICENSE and NOTICE)\n"
    "packaged with a standalone CPython runtime and pinned third-party Python dependencies.\n\n"
    f"Standalone Python Runtime: {pbs_name}\n"
    "  Project: python-build-standalone (https://github.com/astral-sh/python-build-standalone)\n"
    "  Includes CPython (PSF-2.0), OpenSSL (Apache-2.0), libffi (MIT), SQLite (Public Domain),\n"
    "  zlib (Zlib), xz/lzma (0BSD), bzip2, and expat (MIT).\n"
]

dists = sorted(md.distributions(path=[str(site)]), key=lambda d: (d.metadata["Name"] or "").lower())
for dist in dists:
    name = dist.metadata.get("Name", "unknown")
    version = dist.version
    lic = (
        dist.metadata.get("License-Expression")
        or dist.metadata.get("License")
        or ", ".join(
            c.split(" :: ")[-1]
            for c in (dist.metadata.get_all("Classifier") or [])
            if c.startswith("License ::")
        )
        or "See package license"
    )
    lic_line = lic.strip().splitlines()[0][:160]
    home = dist.metadata.get("Home-page") or ""
    if not home:
        for url in dist.metadata.get_all("Project-URL") or []:
            if "," in url:
                home = url.split(",", 1)[1].strip()
                break
    sections.append(f"\n---\nPackage: {name} {version}\nLicense: {lic_line}\nURL: {home}\n")
    # Include complete bundled license/notice file text (never truncate Apache-2.0 or copyleft notices)
    dist_path = getattr(dist, "_path", None)
    if dist_path and pathlib.Path(dist_path).is_dir():
        for lf in sorted(pathlib.Path(dist_path).rglob("*")):
            if lf.is_file() and any(tok in lf.name.upper() for tok in ("LICENSE", "COPYING", "NOTICE")):
                text = lf.read_text(encoding="utf-8", errors="replace").strip()
                if text:
                    sections.append(f"\n[{lf.name}]\n{text}\n")

fonts_dir = site / "sellbird" / "web" / "fonts"
if fonts_dir.is_dir():
    for ofl in sorted(fonts_dir.glob("OFL-*.txt")):
        text = ofl.read_text(encoding="utf-8", errors="replace").strip()
        if text:
            sections.append(f"\n---\nBundled Web Font License: {ofl.name}\n\n{text}\n")

out_path.write_text("\n".join(sections), encoding="utf-8")
print(f"    Wrote engine THIRD_PARTY_NOTICES.txt ({len(dists)} packages, {out_path.stat().st_size} bytes)")
PYEOF

python3 - "$ADDON_ROOT/browsers" "$ADDON_ROOT/THIRD_PARTY_NOTICES.txt" "$CHROMIUM_REV" "$BUNDLE_LABEL" <<'PYEOF'
import pathlib, sys

browsers = pathlib.Path(sys.argv[1])
out_path = pathlib.Path(sys.argv[2])
rev = sys.argv[3]
label = sys.argv[4]

lines = [
    f"THIRD-PARTY SOFTWARE NOTICES — {label} LINKEDIN BROWSER ADD-ON\n"
    "================================================================\n\n"
    f"Contains Playwright Chromium Headless Shell (revision {rev}).\n"
    "Chromium is licensed under a BSD-style license and includes open-source third-party\n"
    "components. Full upstream Chromium licensing: https://chromium.googlesource.com/chromium/src/+/main/LICENSE\n"
    "Playwright driver & packaging: Apache-2.0 (https://github.com/microsoft/playwright)\n"
]

found_files = []
for f in sorted(browsers.rglob("*")):
    if f.is_file() and any(tok in f.name.upper() for tok in ("LICENSE", "CREDITS", "NOTICE")):
        found_files.append(f)

if found_files:
    lines.append("\nBundled license/credits files included in this archive:\n")
    for f in found_files:
        rel = f.relative_to(browsers)
        lines.append(f"  - browsers/{rel} ({f.stat().st_size} bytes)\n")
        if f.stat().st_size <= 200_000 and f.suffix.lower() in ("", ".txt", ".md"):
            lines.append(f"\n--- browsers/{rel} ---\n")
            lines.append(f.read_text(encoding="utf-8", errors="replace"))

out_path.write_text("".join(lines), encoding="utf-8")
print(f"    Wrote add-on THIRD_PARTY_NOTICES.txt ({len(found_files)} upstream notice files indexed)")
PYEOF

# Snapshot engine runtime BEFORE both pytest and /tmp smoke tests to guarantee immutability
tree_digest() {
    python3 - "$1" <<'PYEOF'
import hashlib, os, pathlib, sys
root = pathlib.Path(sys.argv[1])
h = hashlib.sha256()
for dirpath, dirnames, filenames in os.walk(root):
    dirnames.sort()
    filenames.sort()
    for name in filenames:
        p = pathlib.Path(dirpath) / name
        rel = str(p.relative_to(root))
        st = p.lstat()
        h.update(f"{rel}:{st.st_size}:{int(st.st_mtime_ns)}\n".encode("utf-8"))
print(h.hexdigest())
PYEOF
}

BEFORE_DIGEST="$(tree_digest "$ENGINE_ROOT")"

# 9. Wheel-isolated packaging verification + full CPython 3.12 test suite
if [[ "$SKIP_TESTS" -eq 0 ]]; then
    echo "==> Verifying installed wheel assets & package-data (zero source-tree shadowing)..."
    (
        cd /tmp
        env -i PATH=/usr/bin:/bin HOME="$WORK_DIR" \
            "$ENGINE_PY" -I -B - "$ENGINE_ROOT" "$SITE_PACKAGES" "$ENGINE_VERSION" "$CONTRACT_VERSION" "$HEAD_COMMIT" <<'PYEOF'
import importlib, os, pathlib, sys
import sellbird
from sellbird import _build_info, home, workspace_cli

engine_root = pathlib.Path(sys.argv[1]).resolve()
site_pkgs = pathlib.Path(sys.argv[2]).resolve()
expected_ver, expected_contract, expected_commit = sys.argv[3], int(sys.argv[4]), sys.argv[5]

pkg_dir = pathlib.Path(sellbird.__file__).resolve().parent
assert pkg_dir.is_relative_to(site_pkgs), f"sellbird imported from {pkg_dir}, expected under {site_pkgs}"
assert _build_info.ENGINE_VERSION == expected_ver, f"version mismatch: {_build_info.ENGINE_VERSION}"
assert workspace_cli.CONTRACT_VERSION == expected_contract, f"contract mismatch: {workspace_cli.CONTRACT_VERSION}"
assert _build_info.COMMIT == expected_commit, f"commit mismatch: {_build_info.COMMIT}"

# Verify package-data web assets are present inside the installed wheel
for rel in (
    "web/index.html",
    "web/app.js",
    "web/app.css",
    "web/auth.js",
    "web/card.html",
    "web/themes/editorial.css",
    "web/fonts/google-sans.woff2",
    "web/fonts/google-sans-italic.woff2",
    "web/fonts/jetbrains-mono-regular.woff2",
    "web/fonts/jetbrains-mono-medium.woff2",
    "web/fonts/OFL-GoogleSans.txt",
    "web/fonts/OFL-JetBrainsMono.txt",
    "guide/app_guide.json",
):
    p = pkg_dir / rel
    assert p.is_file(), f"Missing packaged web asset in wheel: {p}"

# Verify data-files defaults exist in <engine>/share/sellbird
defaults = home.bundled_defaults()
assert defaults is not None and defaults.resolve() == (engine_root / "share" / "sellbird"), f"Unexpected bundled_defaults: {defaults}"
for req in ("sellbird.yaml", ".env.example"):
    assert (defaults / req).is_file(), f"Missing shared default file: {defaults / req}"
assert list((defaults / "prompts").glob("*.md")), "Missing shared prompts/*.md"
assert list((defaults / "skills").glob("*.md")), "Missing shared skills/*.md"

# Verify legacy harvey shim is stripped
try:
    importlib.import_module("harvey")
    raise AssertionError("Legacy 'harvey' package should not be present in bundle")
except ModuleNotFoundError:
    pass

print(f"    Verified wheel import + package-data + share/sellbird under {site_pkgs}")
PYEOF
    )

    TEST_VENV="$WORK_DIR/test_venv"
    "$ENGINE_PY" -m venv --system-site-packages "$TEST_VENV"
    # Mirror <engine>/share into the test venv so bundled_defaults() resolves
    # the packaged wheel's share/sellbird data-files during wheel-isolated tests.
    ln -s "$ENGINE_ROOT/share" "$TEST_VENV/share"
    "$TEST_VENV/bin/python3" -m pip install --quiet --no-input --disable-pip-version-check "pytest>=8.0,<9" "pytest-asyncio>=0.23,<1"

    echo "==> Running wheel-isolated pytest against installed site-packages (no source sellbird/ on sys.path)..."
    WHEEL_TEST_RUN="$WORK_DIR/wheel_test_run"
    mkdir -p "$WHEEL_TEST_RUN/tests"
    cp "$SRC_STAGE/pyproject.toml" "$WHEEL_TEST_RUN/pyproject.toml"
    cp "$SRC_STAGE/tests/__init__.py" "$WHEEL_TEST_RUN/tests/__init__.py"
    cp "$SRC_STAGE/tests/conftest.py" "$WHEEL_TEST_RUN/tests/conftest.py"
    for tf in test_workspace_cli.py test_guide.py test_brain_provider.py test_dashboard_signals.py test_dashboard_opt_out.py test_dashboard_conversations.py; do
        [[ -f "$SRC_STAGE/tests/$tf" ]] && cp "$SRC_STAGE/tests/$tf" "$WHEEL_TEST_RUN/tests/$tf"
    done
    (
        cd "$WHEEL_TEST_RUN"
        "$TEST_VENV/bin/python3" -B - "$SITE_PACKAGES" <<'PYEOF'
import os, sys, sellbird
site = os.path.realpath(sys.argv[1])
actual = os.path.realpath(sellbird.__file__)
assert actual.startswith(site), f"sellbird imported from {actual}, expected under {site}"
print(f"    Verified wheel-isolated import path: {actual}")
PYEOF
        PYTHONDONTWRITEBYTECODE=1 "$TEST_VENV/bin/python3" -B -m pytest -q -p no:cacheprovider
    )
    echo "    Wheel-isolated pytest suite: PASSED"

    echo "==> Running full Sellbird CPython 3.12 compatibility suite against locked dependencies..."
    (
        cd "$SRC_STAGE"
        PYTHONDONTWRITEBYTECODE=1 "$TEST_VENV/bin/pytest" -q -p no:cacheprovider
    )
    echo "    Bundled CPython 3.12 full test suite: PASSED"
else
    echo "    WARNING: --skip-tests set; skipping full CPython 3.12 pytest suite."
fi

# 10. Smoke tests from /tmp with strict allowlisted env
echo "==> Running /tmp smoke tests (immutability + pure-JSON CLI + LinkedIn guard + headless-shell launch)..."
SMOKE_HOME="$WORK_DIR/smoke_home"
SMOKE_WS="$WORK_DIR/smoke_ws"
mkdir -p "$SMOKE_HOME" "$SMOKE_WS"

run_smoke_cli() {
    (
        cd /tmp
        env -i \
            PATH=/usr/bin:/bin \
            HOME="$SMOKE_HOME" \
            SELLBIRD_HOME="$SMOKE_WS" \
            SELLBIRD_APP_NAME="$SMOKE_APP_NAME" \
            SELLBIRD_DISABLE_SYSTEM_BROWSERS=1 \
            "$ENGINE_ROOT/bin/sellbird" "$@"
    )
}

VER_OUT="$(run_smoke_cli workspace version --json)"
python3 -c "import json, sys; d = json.loads(sys.argv[1]); assert d['contract_version'] == int(sys.argv[2]); assert d['commit'] == sys.argv[3]" \
    "$VER_OUT" "$CONTRACT_VERSION" "$HEAD_COMMIT"

GUIDE_OUT="$(run_smoke_cli workspace guide --json)"
python3 -c "import json, sys; d = json.loads(sys.argv[1]); assert d['schema_version'] == 1 and len(d['nodes']) >= 7; assert all('source_files' not in n for n in d['nodes'])" \
    "$GUIDE_OUT"

INIT_OUT="$(run_smoke_cli workspace init --company "Smoke Test Co" --sender "Tester" --json)"
python3 -c "import json, sys; d = json.loads(sys.argv[1]); assert d['ok'] is True" "$INIT_OUT"

CRED_OUT="$(run_smoke_cli workspace credentials --ensure --json)"
python3 -c "import json, sys; d = json.loads(sys.argv[1]); assert d['agent_token'] and d['dashboard_token']" "$CRED_OUT"

DEMO_OUT="$(run_smoke_cli workspace reset-demo --json)"
python3 -c "import json, sys; d = json.loads(sys.argv[1]); assert d['ok'] is True" "$DEMO_OUT"

# Engine alone (with SELLBIRD_DISABLE_SYSTEM_BROWSERS=1): LinkedIn start MUST raise LinkedInBrowserUnavailable cleanly
(
    cd /tmp
    env -i \
        PATH=/usr/bin:/bin \
        HOME="$SMOKE_HOME" \
        SELLBIRD_HOME="$SMOKE_WS" \
        SELLBIRD_DISABLE_SYSTEM_BROWSERS=1 \
        "$ENGINE_ROOT/bin/python3" -I -B -c "
import asyncio, sys
assert sys.dont_write_bytecode is True
from sellbird.integrations.linkedin import LinkedInAutomation, LinkedInBrowserUnavailable
try:
    asyncio.run(LinkedInAutomation('u@example.com', 'p').start())
    raise SystemExit('Expected LinkedInBrowserUnavailable')
except LinkedInBrowserUnavailable as e:
    assert e.code == 'linkedin_browser_unavailable', e.code
    print('    Engine-alone LinkedIn guard: OK (' + str(e) + ')')
"
)

# Engine + LinkedIn add-on: verify revision resolution + actual headless-shell launch & close
(
    cd /tmp
    env -i \
        PATH=/usr/bin:/bin \
        HOME="$SMOKE_HOME" \
        SELLBIRD_HOME="$SMOKE_WS" \
        SELLBIRD_DISABLE_SYSTEM_BROWSERS=1 \
        PLAYWRIGHT_BROWSERS_PATH="$ADDON_ROOT/browsers" \
        "$ENGINE_ROOT/bin/python3" -I -B -c "
import asyncio
from playwright.async_api import async_playwright
from sellbird.integrations.linkedin import find_chromium_headless_shell

exe = find_chromium_headless_shell()
assert exe is not None and exe.is_file(), f'Browser not found: {exe}'

async def check():
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        await browser.close()

asyncio.run(check())
print('    Engine + LinkedIn add-on launch check: OK (' + str(exe) + ')')
"
)

AFTER_DIGEST="$(tree_digest "$ENGINE_ROOT")"
if [[ "$BEFORE_DIGEST" != "$AFTER_DIGEST" ]]; then
    echo "ERROR: Engine runtime tree mutated during pytest or smoke test!" >&2
    exit 1
fi
echo "    Engine runtime immutability check: OK"

# 11. Package tarballs, manifest.json, and Ed25519 signature
ENGINE_TARBALL_NAME="${ARTIFACT_PREFIX}-engine-${ENGINE_VERSION}-macos-arm64.tar.gz"
ADDON_TARBALL_NAME="${ARTIFACT_PREFIX}-linkedin-${CHROMIUM_REV}-macos-arm64.tar.gz"
ENGINE_NOTICES_NAME="THIRD_PARTY_NOTICES-engine-${ENGINE_VERSION}.txt"
ADDON_NOTICES_NAME="THIRD_PARTY_NOTICES-linkedin-${CHROMIUM_REV}.txt"

ENGINE_TARBALL="$OUT_DIR/$ENGINE_TARBALL_NAME"
ADDON_TARBALL="$OUT_DIR/$ADDON_TARBALL_NAME"

echo "==> Creating compressed tarballs in $OUT_DIR..."
COPYFILE_DISABLE=1 tar -czf "$ENGINE_TARBALL" -C "$ENGINE_ROOT" .
COPYFILE_DISABLE=1 tar -czf "$ADDON_TARBALL" -C "$ADDON_ROOT" .
cp "$ENGINE_ROOT/THIRD_PARTY_NOTICES.txt" "$OUT_DIR/$ENGINE_NOTICES_NAME"
cp "$ADDON_ROOT/THIRD_PARTY_NOTICES.txt" "$OUT_DIR/$ADDON_NOTICES_NAME"

ENGINE_SHA="$(shasum -a 256 "$ENGINE_TARBALL" | awk '{print $1}')"
ENGINE_SIZE="$(stat -f%z "$ENGINE_TARBALL")"
ADDON_SHA="$(shasum -a 256 "$ADDON_TARBALL" | awk '{print $1}')"
ADDON_SIZE="$(stat -f%z "$ADDON_TARBALL")"

MANIFEST_PATH="$OUT_DIR/manifest.json"
python3 - "$MANIFEST_PATH" \
    "$CONTRACT_VERSION" \
    "$HEAD_COMMIT" \
    "$ENGINE_VERSION" \
    "$RELEASE_TAG" \
    "$BASE_URL" \
    "$ENGINE_TARBALL_NAME" "$ENGINE_SIZE" "$ENGINE_SHA" "$ENGINE_NOTICES_NAME" \
    "$CHROMIUM_REV" \
    "$ADDON_TARBALL_NAME" "$ADDON_SIZE" "$ADDON_SHA" "$ADDON_NOTICES_NAME" <<'PYEOF'
import json, pathlib, sys

(
    manifest_path,
    contract_version,
    commit,
    engine_version,
    release_tag,
    base_url,
    engine_tar, engine_size, engine_sha, engine_notices,
    chromium_rev,
    addon_tar, addon_size, addon_sha, addon_notices,
) = sys.argv[1:]

manifest = {
    "contract_version": int(contract_version),
    "license": "AGPL-3.0-only",
    "source_url": f"https://github.com/neilbalthaser/sellbird/tree/{release_tag}",
    "commit": commit,
    "components": {
        "engine": {
            "version": engine_version,
            "url": f"{base_url}/{engine_tar}",
            "size_bytes": int(engine_size),
            "sha256": engine_sha,
            "chromium_headless_shell_revision": chromium_rev,
            "third_party_notices_url": f"{base_url}/{engine_notices}",
        },
        "linkedin_browser": {
            "revision": chromium_rev,
            "url": f"{base_url}/{addon_tar}",
            "size_bytes": int(addon_size),
            "sha256": addon_sha,
            "required_by_engine_version": engine_version,
            "third_party_notices_url": f"{base_url}/{addon_notices}",
        },
    },
}

pathlib.Path(manifest_path).write_text(
    json.dumps(manifest, indent=2, sort_keys=False) + "\n",
    encoding="utf-8",
)
PYEOF

if [[ "$SKIP_SIGN" -eq 0 ]]; then
    SIG_PATH="$OUT_DIR/manifest.json.sig"
    PUB_TMP="$WORK_DIR/pub.pem"
    "$OPENSSL3" pkeyutl -sign -rawin -inkey "$KEY_FILE" -in "$MANIFEST_PATH" -out "$SIG_PATH"
    "$OPENSSL3" pkey -in "$KEY_FILE" -pubout -out "$PUB_TMP"
    "$OPENSSL3" pkeyutl -verify -rawin -pubin -inkey "$PUB_TMP" -in "$MANIFEST_PATH" -sigfile "$SIG_PATH" >/dev/null
    PUB_RAW_B64="$("$OPENSSL3" pkey -in "$KEY_FILE" -pubout -outform DER | tail -c 32 | base64)"
    echo "    Signed and verified $SIG_PATH (Ed25519 pubkey raw base64: $PUB_RAW_B64)"
else
    echo "    WARNING: --skip-sign set; manifest.json.sig not generated."
fi

echo ""
echo "==> Build complete:"
ls -lh "$ENGINE_TARBALL" "$ADDON_TARBALL" "$MANIFEST_PATH" "$OUT_DIR/$ENGINE_NOTICES_NAME" "$OUT_DIR/$ADDON_NOTICES_NAME"
[[ -f "$OUT_DIR/manifest.json.sig" ]] && ls -lh "$OUT_DIR/manifest.json.sig"
