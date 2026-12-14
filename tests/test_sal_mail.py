"""Tests for Sellbird's Sal loopback mail provider (`channels.email.provider: sal`)."""

from __future__ import annotations

import json

import httpx
import pytest

from sellbird.config import SellbirdConfig
from sellbird.integrations.mail_provider import get_mail_provider
from sellbird.integrations.sal_mail import SalMailProvider


def _write_cfg(tmp_path, token="sal-mail-tok"):
    p = tmp_path / "inference.json"
    p.write_text(json.dumps({"host": "127.0.0.1", "port": 11435, "token": token}), encoding="utf-8")
    return p


@pytest.mark.asyncio
async def test_sal_mail_provider_send_replies_and_test(tmp_path):
    cfg_path = _write_cfg(tmp_path)
    sent_payloads = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("Authorization") == "Bearer sal-mail-tok"
        if request.url.path == "/v1/mail/test":
            return httpx.Response(200, json={"ok": True, "detail": "Connected via Sal (matt@firm.com)"})
        if request.url.path == "/v1/mail/send":
            sent_payloads.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"ok": True, "message_id": "gmail-123", "thread_ref": "thr-456"})
        if request.url.path == "/v1/mail/replies":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "messages": [
                        {
                            "provider_id": "sal-imap:acc1:42",
                            "from_email": "partner@lawfirm.com",
                            "subject": "Re: Stack audit",
                            "body": "Thursday at 10am works.",
                            "message_id": "<m42@lawfirm.com>",
                            "in_reply_to": "",
                            "thread_ref": "",
                            "date": "2026-12-12T10:00:00Z",
                        }
                    ],
                },
            )
        return httpx.Response(404)

    cfg = SellbirdConfig(
        persona={
            "name": "Matt",
            "company": "LegalTechSkills",
            "role": "Founder",
            "email": "matt@firm.com",
            "linkedin": "",
            "tone": "direct",
        },
        product={
            "name": "Local AI",
            "description": "Local workflows",
            "pricing": "$0",
            "key_benefits": ["Local"],
            "objection_responses": {},
        },
        icp={
            "industries": ["Law Firm"],
            "company_size": "15-150",
            "titles": ["Managing Partner"],
            "geography": ["US"],
        },
        channels={"email": {"provider": "sal"}},
    )
    assert isinstance(get_mail_provider(cfg, {}), SalMailProvider)

    provider = SalMailProvider(cfg, {}, endpoint_path=cfg_path, transport=httpx.MockTransport(handler))
    assert provider.is_configured() is True

    ok, detail = await provider.test_connection()
    assert ok is True
    assert "matt@firm.com" in detail

    res = await provider.send_email("partner@lawfirm.com", "Quick question", "Hi there")
    assert res.ok is True
    assert res.message_id == "gmail-123"
    assert res.thread_ref == "thr-456"
    assert sent_payloads[0]["to_email"] == "partner@lawfirm.com"

    replies = await provider.get_replies(limit=10)
    assert len(replies) == 1
    assert replies[0].from_email == "partner@lawfirm.com"
    assert replies[0].provider_id == "sal-imap:acc1:42"


@pytest.mark.asyncio
async def test_setup_status_skips_env_requirement_when_sal_managed(monkeypatch, tmp_path):
    from sellbird import dashboard

    cfg_path = tmp_path / "sellbird.local.yaml"
    cfg_path.write_text(
        "brain:\n  provider: sal\nchannels:\n  email:\n    provider: sal\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(dashboard, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setattr(dashboard, "_resolve_config_file", lambda: cfg_path)
    monkeypatch.setattr(dashboard, "PROJECT_ROOT", tmp_path)

    status = await dashboard.get_setup_status()
    by_id = {c["id"]: c for c in status["checks"]}
    assert by_id["env_file"]["done"] is True
    assert "Sal" in by_id["env_file"]["help"]


@pytest.mark.asyncio
async def test_get_settings_includes_sal_mail_status(monkeypatch, tmp_path):
    from sellbird import dashboard

    cfg_path = tmp_path / "sellbird.local.yaml"
    cfg_path.write_text(
        "brain:\n  provider: sal\nchannels:\n  email:\n    provider: sal\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(dashboard, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setattr(dashboard, "_resolve_config_file", lambda: cfg_path)
    monkeypatch.setattr(dashboard, "PROJECT_ROOT", tmp_path)

    async def fake_sal_mail():
        return {"connected": True, "mode": "dry_run", "selected_email": "", "account_count": 2}

    monkeypatch.setattr(dashboard, "_sal_mail_status", fake_sal_mail)
    data = await dashboard.get_settings()
    assert data["provider"] == "sal"
    assert data["sal_mail"]["mode"] == "dry_run"
    assert data["sal_mail"]["account_count"] == 2

