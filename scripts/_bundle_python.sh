# Shared pinned python-build-standalone definition for macOS arm64 bundles.
# Sourced by scripts/update_bundle_lock.sh and scripts/build_macos_bundle.sh.

PBS_RELEASE="20261215"
PBS_FILENAME="cpython-3.12.16+${PBS_RELEASE}-aarch64-apple-darwin-install_only.tar.gz"
PBS_URL="https://github.com/astral-sh/python-build-standalone/releases/download/${PBS_RELEASE}/cpython-3.12.16%2B${PBS_RELEASE}-aarch64-apple-darwin-install_only.tar.gz"
PBS_SHA256="8f49cf65aeaf5f9e412ba809c8fd298bdd062e51995dcbe68fc566d70495ead4"

ensure_pinned_python_tarball() {
    local cache_dir="$1"
    mkdir -p "$cache_dir"
    local tarball="$cache_dir/$PBS_FILENAME"
    if [[ ! -f "$tarball" ]]; then
        echo "==> Downloading pinned python-build-standalone ($PBS_FILENAME)..." >&2
        curl -fsSL "$PBS_URL" -o "${tarball}.tmp"
        mv "${tarball}.tmp" "$tarball"
    fi
    local actual_sha
    actual_sha="$(shasum -a 256 "$tarball" | awk '{print $1}')"
    if [[ "$actual_sha" != "$PBS_SHA256" ]]; then
        echo "ERROR: python-build-standalone SHA-256 mismatch!" >&2
        echo "       Expected: $PBS_SHA256" >&2
        echo "       Actual:   $actual_sha" >&2
        exit 1
    fi
    echo "$tarball"
}
