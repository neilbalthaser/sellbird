"""Tests for modular feature guides, brand adaptation, and `workspace guide` CLI."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_packaged_guide_exists_and_strips_repo_metadata():
    guide_path = REPO_ROOT / "sellbird" / "guide" / "app_guide.json"
    if not guide_path.is_file():
        import sellbird

        guide_path = Path(sellbird.__file__).resolve().parent / "guide" / "app_guide.json"
    assert guide_path.is_file(), f"Missing packaged guide: {guide_path}"
    raw = guide_path.read_text(encoding="utf-8")
    assert '"source_files"' not in raw
    assert '"watched_roots"' not in raw
    assert '"ignored_internal_files"' not in raw
    assert "rainmaker" not in raw.lower()
    data = json.loads(raw)
    assert data["schema_version"] == 1
    roots = [n for n in data["nodes"] if n.get("parent") is None]
    assert 1 <= len(roots) <= 7


def test_brand_guide_document_replaces_without_html_escaping_or_mangling_filenames():
    from sellbird.brand import brand_guide_document

    sample = {
        "schema_version": 1,
        "nodes": [
            {
                "id": "setup.help",
                "title": "Sellbird & Help",
                "path": "Set up → Sellbird Help",
                "availability": "Available in Sellbird.",
                "summary": "Review Sellbird's limits & edit sellbird.local.yaml.",
                "details": "Ask about Sellbird settings or sellbird.yaml.",
                "intents": ["sellbird help", "pause sellbird", "sellbird.yaml config"],
                "controls": [
                    {"label": "Stop Sellbird", "effect": "Stops Sellbird & saves state."}
                ],
                "parent": "setup",
                "children": [],
                "related": ["setup"],
                "capabilities": ["workspace"],
            }
        ],
    }

    default_out = brand_guide_document(sample, name="Sellbird")
    assert default_out == sample

    branded = brand_guide_document(sample, name="Outreach & Co")
    node = branded["nodes"][0]
    assert node["id"] == "setup.help"
    assert node["parent"] == "setup"
    assert node["capabilities"] == ["workspace"]
    assert node["title"] == "Outreach & Co & Help"
    assert "&amp;" not in node["title"]
    assert node["summary"] == "Review Outreach & Co's limits & edit sellbird.local.yaml."
    assert node["details"] == "Ask about Outreach & Co settings or sellbird.yaml."
    assert node["intents"] == [
        "outreach & co help",
        "pause outreach & co",
        "sellbird.yaml config",
    ]
    assert node["controls"][0]["label"] == "Stop Outreach & Co"
    assert node["controls"][0]["effect"] == "Stops Outreach & Co & saves state."


def test_workspace_guide_cli_is_read_only_and_pure_json(tmp_path):
    ws = tmp_path / "empty_ws"
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "SELLBIRD_HOME": str(ws),
        "SELLBIRD_APP_NAME": "CustomOutreach",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    proc = subprocess.run(
        [sys.executable, "-m", "sellbird", "workspace", "guide", "--json"],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert not ws.exists(), "workspace guide must not create SELLBIRD_HOME"
    payload = json.loads(proc.stdout)
    assert payload["schema_version"] == 1
    assert len(payload["nodes"]) >= 7
    assert "CustomOutreach" in proc.stdout
    assert "source_files" not in proc.stdout
    assert "rainmaker" not in proc.stdout.lower()
