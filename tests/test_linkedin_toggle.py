"""Tests for the explicit LinkedIn prospecting toggle in the dashboard API."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

import sellbird.config as cfg
import sellbird.dashboard as dash
from sellbird.workspace_cli import init_workspace


@pytest.fixture()
def workspace_client(tmp_path: Path, monkeypatch):
    """Isolated workspace + TestClient with dashboard auth headers."""
    home = tmp_path / "ws"
    init_workspace(home, company="TestCo", sender="Tester")
    monkeypatch.setenv("SELLBIRD_HOME", str(home))
    monkeypatch.setattr(cfg, "PROJECT_ROOT", home)
    monkeypatch.setattr(dash, "PROJECT_ROOT", home)
    monkeypatch.setattr(dash, "DB_PATH", home / "data" / "sellbird.db")
    monkeypatch.setattr(dash, "ENV_FILE", home / ".env")
    monkeypatch.setattr(dash, "CONFIG_FILE", home / "sellbird.yaml")
    monkeypatch.delenv("LINKEDIN_EMAIL", raising=False)
    monkeypatch.delenv("LINKEDIN_PASSWORD", raising=False)

    dash.token_store.configure(home / "data" / "dashboard-token")
    headers = {"Authorization": f"Bearer {dash.token_store.get()}"}

    with TestClient(dash.app, base_url="http://127.0.0.1:5555") as client:
        yield client, headers, home


def _read_local_cfg(home: Path) -> dict:
    return yaml.safe_load((home / "sellbird.local.yaml").read_text(encoding="utf-8"))


def test_linkedin_toggle_requires_browser_and_credentials(workspace_client, monkeypatch):
    client, headers, home = workspace_client

    # Default state: disabled
    r = client.get("/api/settings", headers=headers)
    assert r.status_code == 200
    assert r.json()["linkedin_enabled"] is False

    # Browser unavailable -> cannot enable
    monkeypatch.setattr("sellbird.integrations.linkedin.linkedin_browser_available", lambda *a, **kw: False)
    r = client.post("/api/settings/linkedin", json={"enabled": True}, headers=headers)
    assert r.status_code == 400
    assert r.json()["error_code"] == "linkedin_browser_unavailable"
    assert _read_local_cfg(home)["channels"]["linkedin"]["enabled"] is False

    # Browser available, but credentials missing -> cannot enable
    monkeypatch.setattr("sellbird.integrations.linkedin.linkedin_browser_available", lambda *a, **kw: True)
    r = client.post("/api/settings/linkedin", json={"enabled": True}, headers=headers)
    assert r.status_code == 400
    assert "email and password" in r.json()["message"].lower()
    assert _read_local_cfg(home)["channels"]["linkedin"]["enabled"] is False


def test_linkedin_toggle_explicit_opt_in_and_setup_status(workspace_client, monkeypatch):
    client, headers, home = workspace_client
    monkeypatch.setattr("sellbird.integrations.linkedin.linkedin_browser_available", lambda *a, **kw: True)

    # Saving credentials via /api/settings/env must NOT auto-enable LinkedIn prospecting.
    r = client.post(
        "/api/settings/env",
        json={"LINKEDIN_EMAIL": "me@example.com", "LINKEDIN_PASSWORD": "secret"},
        headers=headers,
    )
    assert r.status_code == 200
    assert r.json()["success"] is True
    assert _read_local_cfg(home)["channels"]["linkedin"]["enabled"] is False

    # Setup status reflects credentials saved but toggle still off.
    setup = client.get("/api/setup-status", headers=headers).json()
    li_check = next(c for c in setup["checks"] if c["id"] == "linkedin")
    assert li_check["done"] is False
    assert li_check["enabled"] is False
    assert "turn on" in li_check["help"].lower()

    # Explicitly enabling succeeds and persists to sellbird.local.yaml.
    r = client.post("/api/settings/linkedin", json={"enabled": True}, headers=headers)
    assert r.status_code == 200
    assert r.json() == {"success": True, "linkedin_enabled": True}
    assert _read_local_cfg(home)["channels"]["linkedin"]["enabled"] is True

    # GET /api/settings and /api/setup-status now report enabled & done.
    assert client.get("/api/settings", headers=headers).json()["linkedin_enabled"] is True
    setup = client.get("/api/setup-status", headers=headers).json()
    li_check = next(c for c in setup["checks"] if c["id"] == "linkedin")
    assert li_check["done"] is True
    assert li_check["enabled"] is True

    # Disabling always works even if the browser was later removed.
    monkeypatch.setattr("sellbird.integrations.linkedin.linkedin_browser_available", lambda *a, **kw: False)
    r = client.post("/api/settings/linkedin", json={"enabled": False}, headers=headers)
    assert r.status_code == 200
    assert r.json() == {"success": True, "linkedin_enabled": False}
    assert _read_local_cfg(home)["channels"]["linkedin"]["enabled"] is False


def test_clearing_linkedin_email_disables_prospecting(workspace_client, monkeypatch):
    client, headers, home = workspace_client
    monkeypatch.setattr("sellbird.integrations.linkedin.linkedin_browser_available", lambda *a, **kw: True)

    client.post(
        "/api/settings/env",
        json={"LINKEDIN_EMAIL": "me@example.com", "LINKEDIN_PASSWORD": "secret"},
        headers=headers,
    )
    r = client.post("/api/settings/linkedin", json={"enabled": True}, headers=headers)
    assert r.status_code == 200
    assert _read_local_cfg(home)["channels"]["linkedin"]["enabled"] is True

    # Clearing LINKEDIN_EMAIL automatically turns LinkedIn prospecting off.
    r = client.post("/api/settings/env", json={"LINKEDIN_EMAIL": ""}, headers=headers)
    assert r.status_code == 200
    assert _read_local_cfg(home)["channels"]["linkedin"]["enabled"] is False


def test_linkedin_toggle_rejects_invalid_payload(workspace_client):
    client, headers, _ = workspace_client
    for bad in ({}, {"enabled": "yes"}, {"enabled": 1}, {"enabled": None}):
        r = client.post("/api/settings/linkedin", json=bad, headers=headers)
        assert r.status_code == 400
