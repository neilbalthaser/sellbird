"""Tests for the ``sellbird workspace`` CLI firewall contract and hostPrompt handoff."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import yaml

from sellbird import dashboard_instance, home
from sellbird.home import seed_home as REAL_SEED_HOME
from sellbird.workspace_cli import init_workspace, read_workspace_credentials


def test_init_workspace_seeds_defaults_and_skips_generated_skills(tmp_path, monkeypatch):
    source = tmp_path / "defaults"
    (source / "prompts").mkdir(parents=True)
    (source / "skills").mkdir(parents=True)
    (source / "sellbird.yaml").write_text("brain:\n  provider: claude\n", encoding="utf-8")
    (source / ".env.example").write_text("# example\n", encoding="utf-8")
    (source / "prompts" / "writer.md").write_text("prompt", encoding="utf-8")
    (source / "skills" / "sales_methodology.md").write_text("stock", encoding="utf-8")
    (source / "skills" / "product_knowledge.md").write_text("demo-only", encoding="utf-8")
    (source / "skills" / "competitive_intel.md").write_text("demo-only", encoding="utf-8")

    monkeypatch.setattr(home, "seed_home", REAL_SEED_HOME)  # conftest stubs it out
    monkeypatch.setattr(home, "bundled_defaults", lambda: source)

    ws_home = tmp_path / "ws"
    res = init_workspace(
        ws_home,
        company="Acme Legal\nInc",
        sender="Jane Doe",
        timezone_name="America/Los_Angeles",
        brain_provider="sal",
        mail_provider="sal",
    )

    assert res["ok"] is True
    assert res["created_local_config"] is True
    assert (ws_home / "sellbird.yaml").is_file()
    assert (ws_home / "prompts" / "writer.md").is_file()
    assert (ws_home / "skills" / "sales_methodology.md").is_file()
    assert not (ws_home / "skills" / "product_knowledge.md").exists()
    assert not (ws_home / "skills" / "competitive_intel.md").exists()

    cfg = yaml.safe_load((ws_home / "sellbird.local.yaml").read_text(encoding="utf-8"))
    assert cfg["brain"]["provider"] == "sal"
    assert cfg["channels"]["email"]["provider"] == "sal"
    assert cfg["persona"]["company"] == "Acme Legal Inc"
    assert cfg["persona"]["name"] == "Jane Doe"
    assert cfg["usage"]["quiet_hours"]["timezone"] == "America/Los_Angeles"

    # Re-running init never overwrites existing sellbird.local.yaml
    (ws_home / "sellbird.local.yaml").write_text("custom: true\n", encoding="utf-8")
    res2 = init_workspace(ws_home, company="Other Co")
    assert res2["created_local_config"] is False
    assert (ws_home / "sellbird.local.yaml").read_text(encoding="utf-8") == "custom: true\n"


def test_read_workspace_credentials_creates_tokens_and_reads_instance(tmp_path):
    ws_home = tmp_path / "ws"
    creds1 = read_workspace_credentials(ws_home, ensure=True)
    assert creds1["agent_token"]
    assert creds1["dashboard_token"]
    assert creds1["agent_token"] != creds1["dashboard_token"]
    assert creds1["instance"] is None

    # Second read returns identical persisted tokens
    creds2 = read_workspace_credentials(ws_home, ensure=False)
    assert creds2["agent_token"] == creds1["agent_token"]
    assert creds2["dashboard_token"] == creds1["dashboard_token"]

    # After dashboard_instance writes dashboard.json, credentials reports it
    dashboard_instance.write(ws_home / "data", host="127.0.0.1", port=5555, instance="inst-abc123")
    creds3 = read_workspace_credentials(ws_home, ensure=False)
    assert creds3["instance"] == "inst-abc123"
    assert creds3["host"] == "127.0.0.1"
    assert creds3["port"] == 5555


def test_workspace_cli_end_to_end_subprocess(tmp_path):
    ws_home = tmp_path / "cli_ws"
    env = os.environ.copy()
    env["SELLBIRD_HOME"] = str(ws_home)

    def run_cli(*args: str) -> dict:
        proc = subprocess.run(
            [sys.executable, "-m", "sellbird", "workspace", *args],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(proc.stdout)

    init_out = run_cli(
        "init",
        "--company", "TestCo",
        "--sender", "Neil",
        "--timezone", "America/Los_Angeles",
        "--brain", "sal",
        "--mail", "sal",
        "--json",
    )
    assert init_out["ok"] is True
    assert init_out["created_local_config"] is True

    creds_out = run_cli("credentials", "--ensure", "--json")
    assert len(creds_out["agent_token"]) >= 43
    assert len(creds_out["dashboard_token"]) >= 43

    demo_out = run_cli("reset-demo", "--json")
    assert demo_out["ok"] is True
    assert Path(demo_out["db_path"]).is_file()


def test_web_app_uses_generic_host_prompt_handler():
    app_js = (Path(__file__).resolve().parent.parent / "sellbird" / "web" / "app.js").read_text(encoding="utf-8")
    assert "messageHandlers.hostPrompt" in app_js
    assert "messageHandlers.salPrompt" not in app_js
