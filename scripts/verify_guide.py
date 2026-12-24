#!/usr/bin/env python3
"""Deterministic verifier, runtime-bundle compiler, and drift-report generator
for Sellbird's modular feature guides.

Architecture:
  - Repo-only canonical sources:
      docs/guide/_index.json   (watched_roots, ignored_internal_files, schema_version)
      docs/guide/<place>.json  (one file per top-level navigation place)
  - Packaged runtime bundle:
      sellbird/guide/app_guide.json
      Minified, stripped of watched_roots / ignored_internal_files / source_files
      so zero repo paths or git SHAs ship inside built wheels or bundles.

Checks:
  1. JSON schema validity, field length caps, non-empty lowercase intents, valid kind/capabilities
  2. Bidirectional parent<->children integrity, cycle detection, <= 7 root nodes
  3. 100% file accountability across watched_roots (.py modules + web index/app assets)
  4. 100% screen accountability against `const SCREENS = { ... }` in sellbird/web/app.js
  5. Exact git blob SHA pinning on every source_files and ignored_internal_files entry
  6. Firewall check blocking host-app trademarks and host-internal identifiers
  7. Byte-for-byte parity between docs/guide/*.json and sellbird/guide/app_guide.json

Usage:
  ./scripts/verify_guide.py                 # Exit 0 if clean, exit 1 on any error/drift
  ./scripts/verify_guide.py --build-runtime # Regenerate sellbird/guide/app_guide.json
  ./scripts/verify_guide.py --report        # Emit structured JSON impact report
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_GUIDE_DIR = REPO_ROOT / "docs/guide"
DEFAULT_RUNTIME_PATH = REPO_ROOT / "sellbird/guide/app_guide.json"
APP_JS_PATH = REPO_ROOT / "sellbird/web/app.js"

VALID_KINDS = {"surface", "control", "setting", "indicator", "concept"}
VALID_CAPABILITIES = {"workspace", "people", "outreach", "social"}
MAX_TITLE_CHARS = 80
MAX_SUMMARY_CHARS = 220
MAX_DETAILS_CHARS = 900
MAX_ROOT_NODES = 7
MAX_RESPONSE_CHARS = 4000
WATCHED_EXTENSIONS = {".py", ".html", ".js"}

FORBIDDEN_FIREWALL_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("host trademark", re.compile(r"\brainmaker\b", re.IGNORECASE)),
    (
        "host-internal identifier",
        re.compile(
            r"\b(?:SalAppGuide|SalInference|verify_app_guide|open_inspector|lookup_sal_guide)\b"
        ),
    ),
]

SCREENS_BLOCK_RE = re.compile(r"const\s+SCREENS\s*=\s*\{(.*?)\n\};", re.DOTALL)
SCREEN_KEY_RE = re.compile(r"^\s*([a-z][a-z0-9_]*)\s*:\s*\{", re.MULTILINE)


def git_blob_sha(rel_path: str) -> str:
    full_path = REPO_ROOT / rel_path
    proc = subprocess.run(
        ["git", "hash-object", str(full_path)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def expand_watched_files(watched_roots: list[str]) -> set[str]:
    files: set[str] = set()
    for rel in watched_roots:
        target = REPO_ROOT / rel
        if target.is_file():
            files.add(rel)
        elif target.is_dir():
            for child in sorted(target.rglob("*")):
                if "__pycache__" in child.parts:
                    continue
                if child.is_file() and child.suffix in WATCHED_EXTENSIONS:
                    files.add(str(child.relative_to(REPO_ROOT)))
    return files


def extract_app_screens() -> set[str]:
    if not APP_JS_PATH.exists():
        return set()
    text = APP_JS_PATH.read_text(encoding="utf-8")
    block = SCREENS_BLOCK_RE.search(text)
    if not block:
        return set()
    return set(SCREEN_KEY_RE.findall(block.group(1)))


def load_guide_sources(guide_dir: Path) -> tuple[dict[str, Any], list[dict[str, Any]], list[Path]]:
    index_path = guide_dir / "_index.json"
    if not index_path.exists():
        raise FileNotFoundError(f"Guide index not found: {index_path}")
    index_data = json.loads(index_path.read_text(encoding="utf-8"))
    feature_files = sorted(
        p for p in guide_dir.glob("*.json") if p.name != "_index.json"
    )
    all_nodes: list[dict[str, Any]] = []
    for path in feature_files:
        payload = json.loads(path.read_text(encoding="utf-8"))
        nodes = payload.get("nodes", [])
        if not isinstance(nodes, list):
            raise ValueError(f"{path} must contain a JSON list under 'nodes'")
        for node in nodes:
            if isinstance(node, dict):
                node = dict(node)
                node["_guide_file"] = str(path.relative_to(REPO_ROOT))
            all_nodes.append(node)
    return index_data, all_nodes, feature_files


def build_runtime_payload(index_data: dict[str, Any], nodes: list[dict[str, Any]]) -> str:
    stripped_nodes = []
    for node in nodes:
        entry: dict[str, Any] = {
            "id": node["id"],
            "title": node["title"],
            "kind": node["kind"],
            "path": node["path"],
            "availability": node.get("availability"),
            "intents": node.get("intents", []),
            "summary": node["summary"],
            "details": node.get("details", ""),
            "controls": node.get("controls", []),
            "parent": node.get("parent"),
            "children": node.get("children", []),
            "related": node.get("related", []),
        }
        caps = node.get("capabilities")
        if caps:
            entry["capabilities"] = list(caps)
        stripped_nodes.append(entry)
    runtime_doc = {
        "schema_version": index_data["schema_version"],
        "nodes": stripped_nodes,
    }
    return json.dumps(runtime_doc, separators=(",", ":"), ensure_ascii=False) + "\n"


def _scan_firewall_text(label: str, text: str, errors: list[str]) -> None:
    for kind, pattern in FORBIDDEN_FIREWALL_PATTERNS:
        m = pattern.search(text)
        if m:
            errors.append(f"[{label}] forbidden {kind} '{m.group(0)}' detected.")


def verify_guides(
    guide_dir: Path,
    runtime_path: Path,
    check_runtime_parity: bool = True,
) -> tuple[list[str], dict[str, Any]]:
    errors: list[str] = []
    report: dict[str, Any] = {
        "guide_dir": str(guide_dir.relative_to(REPO_ROOT)),
        "runtime_path": str(runtime_path.relative_to(REPO_ROOT)),
        "status": "ok",
        "node_count": 0,
        "root_count": 0,
        "screen_count": 0,
        "unaccounted_files": [],
        "unaccounted_screens": [],
        "deleted_files": [],
        "drifted_files": [],
        "structural_errors": [],
    }

    try:
        index_data, nodes, feature_files = load_guide_sources(guide_dir)
    except Exception as exc:
        errors.append(str(exc))
        report["status"] = "error"
        report["structural_errors"] = errors
        return errors, report

    if index_data.get("schema_version") != 1:
        errors.append(
            f"Unsupported schema_version: {index_data.get('schema_version')!r} (expected 1)"
        )

    watched_roots: list[str] = index_data.get("watched_roots", [])
    ignored_entries: list[dict[str, Any]] = index_data.get("ignored_internal_files", [])
    report["node_count"] = len(nodes)
    if not nodes:
        errors.append("Guide files contain zero nodes.")

    # Firewall scan across every raw source JSON file
    for src_json in [guide_dir / "_index.json", *feature_files]:
        _scan_firewall_text(
            str(src_json.relative_to(REPO_ROOT)),
            src_json.read_text(encoding="utf-8"),
            errors,
        )

    nodes_by_id: dict[str, dict[str, Any]] = {}
    root_ids: list[str] = []
    covered_screens: set[str] = set()

    for idx, node in enumerate(nodes):
        nid = node.get("id", "")
        if not nid or not isinstance(nid, str):
            errors.append(f"Node #{idx} missing valid string 'id'.")
            continue
        if not re.match(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$", nid):
            errors.append(f"[{nid}] id must be lowercase dot-separated slug.")
            continue
        if nid in nodes_by_id:
            errors.append(f"Duplicate node id: '{nid}'.")
            continue
        nodes_by_id[nid] = node
        if node.get("parent") is None:
            root_ids.append(nid)

        for scr in node.get("screens", []):
            covered_screens.add(scr)

        title = node.get("title", "")
        if not title or len(title) > MAX_TITLE_CHARS:
            errors.append(f"[{nid}] title must be 1..{MAX_TITLE_CHARS} chars (got {len(title)}).")

        kind = node.get("kind", "")
        if kind not in VALID_KINDS:
            errors.append(f"[{nid}] invalid kind '{kind}' (expected one of {sorted(VALID_KINDS)}).")

        path_val = node.get("path", "")
        if not isinstance(path_val, str) or not path_val.strip():
            errors.append(f"[{nid}] path must be a non-empty string.")

        intents = node.get("intents", [])
        if not isinstance(intents, list) or not intents:
            errors.append(f"[{nid}] must define at least one intent phrase.")
        else:
            for phrase in intents:
                if not isinstance(phrase, str) or not phrase.strip() or phrase != phrase.lower():
                    errors.append(f"[{nid}] intent must be non-empty lowercase string: {phrase!r}.")

        summary = node.get("summary", "")
        if not summary or len(summary) > MAX_SUMMARY_CHARS:
            errors.append(
                f"[{nid}] summary must be 1..{MAX_SUMMARY_CHARS} chars (got {len(summary)})."
            )

        details = node.get("details", "")
        if len(details) > MAX_DETAILS_CHARS:
            errors.append(f"[{nid}] details exceeds {MAX_DETAILS_CHARS} chars (got {len(details)}).")

        caps = node.get("capabilities", [])
        if not isinstance(caps, list) or any(c not in VALID_CAPABILITIES for c in caps):
            errors.append(
                f"[{nid}] invalid capabilities {caps!r} (expected subset of {sorted(VALID_CAPABILITIES)})."
            )

        for ctrl in node.get("controls", []):
            if not isinstance(ctrl, dict) or not ctrl.get("label") or not ctrl.get("effect"):
                errors.append(f"[{nid}] malformed control entry: {ctrl!r}.")

        if not node.get("source_files"):
            errors.append(f"[{nid}] must pin at least one source_files entry.")

    report["root_count"] = len(root_ids)
    if len(root_ids) > MAX_ROOT_NODES:
        errors.append(
            f"Too many root nodes ({len(root_ids)} > {MAX_ROOT_NODES}): {sorted(root_ids)}."
        )

    # Bidirectional graph integrity + cycle detection
    file_to_nodes: dict[str, list[str]] = {}
    pinned_shas: dict[str, set[str]] = {}

    for nid, node in nodes_by_id.items():
        parent = node.get("parent")
        if parent is not None:
            if parent not in nodes_by_id:
                errors.append(f"[{nid}] dangling parent id '{parent}'.")
            elif nid not in nodes_by_id[parent].get("children", []):
                errors.append(
                    f"[{nid}] declares parent '{parent}', but '{parent}.children' omits '{nid}'."
                )

        visited = {nid}
        cursor = parent
        while cursor is not None and cursor in nodes_by_id:
            if cursor in visited:
                errors.append(f"[{nid}] parent cycle detected involving '{cursor}'.")
                break
            visited.add(cursor)
            cursor = nodes_by_id[cursor].get("parent")

        for child in node.get("children", []):
            if child not in nodes_by_id:
                errors.append(f"[{nid}] dangling child id '{child}'.")
            elif nodes_by_id[child].get("parent") != nid:
                errors.append(f"[{nid}] child '{child}' does not declare parent '{nid}'.")

        for rel in node.get("related", []):
            if rel not in nodes_by_id:
                errors.append(f"[{nid}] dangling related id '{rel}'.")

        for src in node.get("source_files", []):
            rel_path = src.get("path", "")
            sha = src.get("sha", "")
            if not rel_path or not sha:
                errors.append(f"[{nid}] malformed source_files entry: {src!r}.")
                continue
            file_to_nodes.setdefault(rel_path, []).append(nid)
            pinned_shas.setdefault(rel_path, set()).add(sha)

        # Conservative rendered length estimate
        approx_len = (
            len(f"[{nid}] {node.get('title', '')} ({node.get('kind', '')})\n")
            + len(f"Where: {node.get('path', '')}\n")
            + len(f"Availability: {node.get('availability') or ''}\n")
            + len(f"Summary: {node.get('summary', '')}\n")
            + len(f"Details: {node.get('details', '')}\n")
            + sum(len(f"- {c.get('label', '')}: {c.get('effect', '')}\n") for c in node.get("controls", []))
            + sum(len(c) + 32 for c in node.get("children", []))
        )
        if approx_len > MAX_RESPONSE_CHARS:
            errors.append(
                f"[{nid}] estimated rendered size {approx_len} exceeds {MAX_RESPONSE_CHARS} chars."
            )

    # Ignored files
    ignored_paths: set[str] = set()
    for entry in ignored_entries:
        rel_path = entry.get("path", "")
        sha = entry.get("sha", "")
        reason = entry.get("reason", "")
        if not rel_path or not sha or not reason:
            errors.append(f"Malformed ignored_internal_files entry: {entry!r}.")
            continue
        ignored_paths.add(rel_path)
        pinned_shas.setdefault(rel_path, set()).add(sha)

    # Screen accountability against app.js SCREENS
    app_screens = extract_app_screens()
    report["screen_count"] = len(app_screens)
    if not app_screens:
        errors.append("Failed to extract SCREENS keys from sellbird/web/app.js (fail-closed).")
    else:
        unaccounted_screens = sorted(app_screens - covered_screens)
        if unaccounted_screens:
            report["unaccounted_screens"] = unaccounted_screens
            for scr in unaccounted_screens:
                errors.append(
                    f"Unaccounted UI screen from sellbird/web/app.js SCREENS: '{scr}'"
                )

    # Watched roots file accountability
    for root in watched_roots:
        if not (REPO_ROOT / root).exists():
            errors.append(f"Watched root does not exist: '{root}'.")

    watched_files = expand_watched_files(watched_roots)
    accounted_files = set(file_to_nodes.keys()) | ignored_paths
    unaccounted_files = sorted(watched_files - accounted_files)
    if unaccounted_files:
        report["unaccounted_files"] = unaccounted_files
        for rel_path in unaccounted_files:
            errors.append(
                f"Unaccounted watched file (map to a node or ignored_internal_files): {rel_path}"
            )

    # SHA pinning & deleted file check
    for rel_path in sorted(pinned_shas.keys()):
        full_path = REPO_ROOT / rel_path
        affected = sorted(set(file_to_nodes.get(rel_path, [])))
        if not full_path.exists():
            report["deleted_files"].append({"path": rel_path, "affected_nodes": affected})
            errors.append(f"Deleted pinned file (zombie reference): {rel_path} -> nodes {affected}")
            continue
        actual_sha = git_blob_sha(rel_path)
        expected_shas = pinned_shas[rel_path]
        if expected_shas != {actual_sha}:
            report["drifted_files"].append(
                {
                    "path": rel_path,
                    "pinned_shas": sorted(expected_shas),
                    "actual_sha": actual_sha,
                    "affected_nodes": affected,
                }
            )
            errors.append(
                f"Drifted source file: {rel_path} (actual {actual_sha[:10]} != pinned "
                f"{[s[:10] for s in sorted(expected_shas)]}) -> affected nodes {affected}"
            )

    # Runtime bundle parity + firewall scan
    if check_runtime_parity:
        expected_runtime = build_runtime_payload(index_data, nodes)
        if not runtime_path.exists():
            errors.append(
                f"Compiled runtime guide missing: {runtime_path.relative_to(REPO_ROOT)} "
                "(run ./scripts/verify_guide.py --build-runtime)."
            )
        else:
            actual_runtime = runtime_path.read_text(encoding="utf-8")
            _scan_firewall_text(str(runtime_path.relative_to(REPO_ROOT)), actual_runtime, errors)
            if actual_runtime != expected_runtime:
                errors.append(
                    f"Compiled runtime guide {runtime_path.relative_to(REPO_ROOT)} is out of sync "
                    "(run ./scripts/verify_guide.py --build-runtime)."
                )

    if errors:
        report["status"] = "drifted"
        report["structural_errors"] = errors

    return errors, report


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Verify Sellbird feature guides and compile runtime bundle."
    )
    parser.add_argument("--guide-dir", type=Path, default=DEFAULT_GUIDE_DIR)
    parser.add_argument("--runtime", type=Path, default=DEFAULT_RUNTIME_PATH)
    parser.add_argument(
        "--build-runtime",
        action="store_true",
        help="Compile stripped, minified sellbird/guide/app_guide.json before verifying.",
    )
    parser.add_argument(
        "--report",
        action="store_true",
        help="Emit structured JSON drift report to stdout.",
    )
    args = parser.parse_args()

    if args.build_runtime:
        index_data, nodes, _ = load_guide_sources(args.guide_dir)
        payload = build_runtime_payload(index_data, nodes)
        args.runtime.parent.mkdir(parents=True, exist_ok=True)
        args.runtime.write_text(payload, encoding="utf-8")

    errors, report = verify_guides(args.guide_dir, args.runtime, check_runtime_parity=True)

    if args.report:
        print(json.dumps(report, indent=2))
    elif errors:
        print(f"FAIL: Feature guide verification failed ({len(errors)} issue(s)):", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
    else:
        runtime_kb = args.runtime.stat().st_size / 1024.0
        print(
            f"OK: Feature guides verified ({report['node_count']} nodes, "
            f"{report['root_count']} root places, {report['screen_count']} screens, "
            f"runtime bundle {runtime_kb:.1f} KB, all pinned SHAs clean)."
        )

    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
