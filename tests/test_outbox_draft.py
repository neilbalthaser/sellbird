"""Security and safety-gate tests for POST /api/outbox/draft and pane auth hardening."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from sellbird import agent_policy, dashboard
from sellbird.models import Conversation, Message, Prospect
from sellbird.state import HELD_FOR_REVIEW, StateManager


def _make_request(payload: dict, principal: str = "agent") -> Request:
    raw = json.dumps(payload).encode("utf-8")

    async def receive():
        return {"type": "http.request", "body": raw, "more_body": False}

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/outbox/draft",
        "headers": [(b"content-type", b"application/json")],
        "state": {"principal": principal},
    }
    return Request(scope, receive)


@pytest.mark.asyncio
async def test_outbox_draft_enforces_prospect_identity_gates_and_approve_all_hold(monkeypatch, tmp_path):
    db_path = tmp_path / "sellbird.db"
    cfg_path = tmp_path / "sellbird.local.yaml"
    cfg_path.write_text(
        "persona:\n"
        "  name: Neil\n  company: HelloPartner.ai\n  role: Founder\n  email: neil@tryhp.com\n"
        "  linkedin: ''\n  tone: direct\n"
        "product:\n"
        "  name: Sal\n  description: Local AI\n  pricing: '$0'\n"
        "  key_benefits: [Local]\n  objection_responses: {}\n"
        "icp:\n"
        "  industries: [Legal]\n  company_size: 10-100\n  titles: [Partner]\n  geography: [US]\n"
        "compliance:\n  postal_address: 123 Main St, Austin TX\n"
        "brain:\n  provider: sal\nchannels:\n  email:\n    provider: sal\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(dashboard, "DB_PATH", db_path)
    monkeypatch.setattr(dashboard, "_resolve_config_file", lambda: cfg_path)
    monkeypatch.setattr(dashboard, "PROJECT_ROOT", tmp_path)

    state = StateManager(db_path=str(db_path))
    await state.init_db()
    prospect = Prospect(
        first_name="Claire",
        last_name="Vance",
        email="claire@aldervance.example",
        email_status="verified",
        status="new",
    )
    prospect.id = await state.add_prospect(prospect)

    # 1. Unknown non-prospect email rejected with 400 (never queues unsendable prospect_id="")
    r1 = await dashboard.outbox_draft(_make_request({
        "to_email": "stranger@unknown.example",
        "subject": "Quick note",
        "body": "Hello there, quick question about your team.",
    }))
    assert r1.status_code == 400

    # 2. Mismatched to_email vs prospect_id rejected with 400 (prevents recipient spoofing)
    r2 = await dashboard.outbox_draft(_make_request({
        "prospect_id": prospect.id,
        "to_email": "attacker@evil.example",
        "subject": "Quick note",
        "body": "Hello Claire, quick question.",
    }))
    assert r2.status_code == 400

    # 3. Bogus conversation_id rejected with 400 (cannot spoof kind='reply')
    r3 = await dashboard.outbox_draft(_make_request({
        "prospect_id": prospect.id,
        "conversation_id": "nonexistent-conv-id",
        "subject": "Re: Hello",
        "body": "Thanks for getting back to us.",
    }))
    assert r3.status_code == 400

    # 4. Valid agent cold draft is queued pending_review AND held from Approve-All
    r4 = await dashboard.outbox_draft(_make_request({
        "prospect_id": prospect.id,
        "subject": "Local AI stack audit",
        "body": "Hi Claire, would a short local AI walkthrough be helpful for your team?",
    }))
    assert isinstance(r4, dict) and r4["success"] is True
    assert r4["kind"] == "manual"
    assert r4["held_for_review"] is True

    # Approve-all must NOT sweep agent-drafted items (held_for_review prefix blocks it)
    approved = await state.approve_outbox()
    assert approved == 0
    rows = await state.get_outbox(status="pending_review")
    assert len(rows) == 1
    assert (rows[0].get("error") or "").startswith(HELD_FOR_REVIEW)

    # 5. Valid conversation reply inherits conversation mailbox & threading
    conv = Conversation(
        id="conv-1",
        prospect_id=prospect.id,
        campaign_id="camp-1",
        thread=[Message(sender="prospect", content="Tell me more")],
    )
    conv.id = await state.add_conversation(conv)
    r5 = await dashboard.outbox_draft(_make_request({
        "prospect_id": prospect.id,
        "conversation_id": conv.id,
        "subject": "Re: Local AI stack audit",
        "body": "Happy to walk through the local architecture on Thursday.",
    }))
    assert isinstance(r5, dict) and r5["success"] is True
    assert r5["kind"] == "reply"


def test_agent_policy_blocks_pane_code_escalation():
    assert ("POST", r"/api/pane/code") not in agent_policy.AGENT_ROUTES
    assert agent_policy.agent_may("POST", "/api/pane/code") is False
    assert agent_policy.agent_may("POST", "/api/outbox/draft") is True
