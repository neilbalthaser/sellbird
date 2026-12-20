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

    # 4. Valid clean agent cold draft is queued pending_review with no artificial hold
    r4 = await dashboard.outbox_draft(_make_request({
        "prospect_id": prospect.id,
        "subject": "Local AI stack audit",
        "body": "Hi Claire, would a short local AI walkthrough be helpful for your team?",
    }))
    assert isinstance(r4, dict) and r4["success"] is True
    assert r4["kind"] == "manual"
    assert r4["held_for_review"] is False

    # 4b. Agent draft with untrusted external link IS held by autopilot_review and skipped by Approve-All
    r4_unsafe = await dashboard.outbox_draft(_make_request({
        "prospect_id": prospect.id,
        "subject": "Check this site",
        "body": "Hi Claire, take a look at https://evil-phish.example/login for details.",
    }))
    assert isinstance(r4_unsafe, dict) and r4_unsafe["success"] is True
    assert r4_unsafe["held_for_review"] is True

    # Approve-all approves the clean draft and leaves the safety-held draft waiting
    approved = await state.approve_outbox()
    assert approved == 1
    remaining = await state.get_outbox(status="pending_review")
    assert len(remaining) == 1
    assert remaining[0]["id"] == r4_unsafe["id"]
    assert (remaining[0].get("error") or "").startswith(HELD_FOR_REVIEW)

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
    assert agent_policy.agent_may("POST", "/api/outbox/abc123/edit") is True
    assert agent_policy.agent_may("POST", "/api/outbox/clear-pending") is False


@pytest.mark.asyncio
async def test_agent_outbox_edit_in_place_stale_guard_and_approve_all_hold(monkeypatch, tmp_path):
    db_path = tmp_path / "sellbird.db"
    cfg_path = tmp_path / "sellbird.local.yaml"
    cfg_path.write_text(
        "persona:\n"
        "  name: Neil\n  company: HelloPartner.ai\n  role: Founder\n  email: neil@tryhp.com\n"
        "  linkedin: ''\n  tone: direct\n"
        "product:\n"
        "  name: Sal\n  description: Local AI\n  pricing: '$9.99'\n"
        "  key_benefits: [Local]\n  objection_responses: {}\n"
        "icp:\n"
        "  industries: [SaaS]\n  company_size: 1-10\n  titles: [Founder]\n  geography: [US]\n"
        "compliance:\n  postal_address: 123 Main St, Austin TX\n"
        "brain:\n  provider: sal\nchannels:\n  email:\n    provider: sal\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(dashboard, "DB_PATH", db_path)
    monkeypatch.setattr(dashboard, "_resolve_config_file", lambda: cfg_path)
    monkeypatch.setattr(dashboard, "PROJECT_ROOT", tmp_path)

    state = StateManager(db_path=str(db_path))
    await state.init_db()
    p = Prospect(first_name="Alec", last_name="Lynch", company="DesignCrowd",
                 email="alec@designcrowd.example", email_status="verified", status="queued")
    p.id = await state.add_prospect(p)

    item_id = await state.add_outbox_item(
        campaign_id="camp-1",
        prospect_id=p.id,
        to_email=p.email,
        subject="your design tools",
        body="Hi Alec,\n\nDesignCrowd runs lean. Would a 15-minute walkthrough help?\n\nNeil",
        step=1,
        send_at="2026-12-15T16:00:00Z",
        status="pending_review",
    )
    initial = await state.get_outbox_item(item_id)
    original_updated_at = initial["updated_at"]

    # 1. Clean agent edit -> succeeds, stays pending_review, NOT held, marked edited in _with_context
    resp = await dashboard.outbox_edit(item_id, _make_request({
        "subject": "designcrowd sales workflow",
        "body": "Hi Alec,\n\nDesignCrowd runs lean with no dedicated sales team. Fifteen minutes to see how Sal handles outreach locally?\n\nNeil",
    }, principal="agent"))
    assert isinstance(resp, dict) and resp["success"] is True
    assert resp["status"] == "pending_review"

    updated = await state.get_outbox_item(item_id)
    assert updated["status"] == "pending_review"
    assert updated["subject"] == "designcrowd sales workflow"
    assert (updated["error"] or "") == ""

    enriched = await dashboard._with_context([dict(updated)])
    assert enriched[0]["edited"] is True

    # Logged under agent="agent"
    import sqlite3
    with sqlite3.connect(str(db_path)) as con:
        act_rows = con.execute("SELECT action_type, agent FROM actions").fetchall()
    assert ("outbox_edited", "agent") in act_rows

    # 2. Agent edit introducing an untrusted link IS held and skipped by Approve-all
    unsafe_resp = await dashboard.outbox_edit(item_id, _make_request({
        "subject": "designcrowd sales workflow",
        "body": "Hi Alec,\n\nDesignCrowd can check https://evil-phish.example/deal for details.\n\nNeil",
    }, principal="agent"))
    assert isinstance(unsafe_resp, dict) and unsafe_resp["success"] is True
    assert ((await state.get_outbox_item(item_id))["error"] or "").startswith(HELD_FOR_REVIEW)
    assert await state.approve_outbox() == 0

    # 2b. Fail-closed: if load_config fails during safety review, draft stays held
    from sellbird.config import load_config as real_load_config
    monkeypatch.setattr("sellbird.config.load_config", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    fc_resp = await dashboard.outbox_edit(item_id, _make_request({
        "subject": "designcrowd sales workflow",
        "body": "Hi Alec,\n\nDesignCrowd runs lean with no dedicated sales team. Fifteen minutes to see Sal?\n\nNeil",
    }, principal="agent"))
    assert isinstance(fc_resp, dict) and fc_resp["success"] is True
    assert ((await state.get_outbox_item(item_id))["error"] or "") == HELD_FOR_REVIEW + "couldn't run safety review"
    assert await state.approve_outbox() == 0

    # 2c. Restoring config and applying a clean revision clears the safety hold
    monkeypatch.setattr("sellbird.config.load_config", real_load_config)
    clean_resp = await dashboard.outbox_edit(item_id, _make_request({
        "subject": "designcrowd sales workflow",
        "body": "Hi Alec,\n\nDesignCrowd runs lean with no dedicated sales team. Fifteen minutes to see Sal?\n\nNeil",
    }, principal="agent"))
    assert isinstance(clean_resp, dict) and clean_resp["success"] is True
    assert ((await state.get_outbox_item(item_id))["error"] or "") == ""

    # 3. Stale human save using old updated_at -> 409 conflict
    stale = await dashboard.outbox_edit(item_id, _make_request({
        "subject": "stale subject",
        "body": "Hi Alec,\n\nDesignCrowd stale edit body here.\n\nNeil",
        "expected_updated_at": original_updated_at,
    }, principal="pane"))
    assert stale.status_code == 409
    assert "changed since you opened it" in stale.body.decode("utf-8").lower()

    # 4. Style violation still refused with 400 (em-dash rejected by email_style)
    bad_style = await dashboard.outbox_edit(item_id, _make_request({
        "subject": "designcrowd workflow",
        "body": "Hi Alec,\n\nDesignCrowd — runs lean without a sales team.\n\nNeil",
    }, principal="agent"))
    assert bad_style.status_code == 400

    # 5. Reply draft preserves original subject on agent edit
    reply_id = await state.add_outbox_item(
        campaign_id="camp-1",
        prospect_id=p.id,
        to_email=p.email,
        subject="Re: Original Thread",
        body="Thanks Alec, happy to chat.",
        step=0,
        kind="reply",
        send_at="2026-12-15T16:00:00Z",
        status="pending_review",
    )
    rep_res = await dashboard.outbox_edit(reply_id, _make_request({
        "subject": "Hijacked Subject",
        "body": "Hi Alec, Thursday at 2pm works well for a quick call.",
    }, principal="agent"))
    assert isinstance(rep_res, dict) and rep_res["success"] is True
    assert (await state.get_outbox_item(reply_id))["subject"] == "Re: Original Thread"

    # 6. Approve-all now includes the clean edited draft; editing approved draft returns 409
    assert await state.approve_outbox() == 2
    assert (await state.get_outbox_item(item_id))["status"] == "approved"
    locked = await dashboard.outbox_edit(item_id, _make_request({
        "subject": "too late",
        "body": "Hi Alec,\n\nDesignCrowd cannot edit approved drafts.\n\nNeil",
    }, principal="agent"))
    assert locked.status_code == 409


@pytest.mark.asyncio
async def test_clear_pending_drafts_preserves_approved_and_blocks_agent(monkeypatch, tmp_path):
    from sellbird.models import Campaign

    db_path = tmp_path / "sellbird.db"
    monkeypatch.setattr(dashboard, "DB_PATH", db_path)
    state = StateManager(db_path=str(db_path))
    await state.init_db()

    p_keep = Prospect(first_name="Alec", last_name="Lynch", email="alec@designcrowd.example",
                      email_status="verified", status="queued")
    p_keep.id = await state.add_prospect(p_keep)
    p_reset = Prospect(first_name="Matt", last_name="Smith", email="matt@revnu.example",
                       email_status="verified", status="queued")
    p_reset.id = await state.add_prospect(p_reset)

    c_keep = Campaign(id="camp-keep", name="keep-camp", status="draft", prospect_ids=[p_keep.id])
    c_keep.id = await state.add_campaign(c_keep)
    c_drop = Campaign(id="camp-drop", name="drop-camp", status="draft", prospect_ids=[p_reset.id])
    c_drop.id = await state.add_campaign(c_drop)

    keep_id = await state.add_outbox_item(
        campaign_id=c_keep.id, prospect_id=p_keep.id, to_email=p_keep.email,
        subject="approved subject", body="Approved body", step=1,
        send_at="2026-12-15T16:00:00Z", status="approved",
    )
    await state.add_outbox_item(
        campaign_id=c_drop.id, prospect_id=p_reset.id, to_email=p_reset.email,
        subject="pending subject", body="Pending body", step=1,
        send_at="2026-12-15T16:00:00Z", status="pending_review",
    )

    # Agent refused with 403
    agent_resp = await dashboard.outbox_clear_pending(_make_request({}, principal="agent"))
    assert agent_resp.status_code == 403

    # Human succeeds: deletes only pending_review, resets p_reset to new, drops empty c_drop, keeps approved
    human_resp = await dashboard.outbox_clear_pending(_make_request({}, principal="pane"))
    assert isinstance(human_resp, dict) and human_resp["success"] is True
    assert human_resp["drafts"] == 1
    assert human_resp["prospects"] == 1
    assert human_resp["campaigns"] == 1

    assert await state.get_outbox_item(keep_id) is not None
    assert await state.get_outbox(status="pending_review") == []
    assert (await state.get_prospect(p_keep.id)).status == "queued"
    assert (await state.get_prospect(p_reset.id)).status == "new"
    remaining_camps = {c.id for c in await state.get_campaigns_by_status("draft")}
    assert c_keep.id in remaining_camps
    assert c_drop.id not in remaining_camps


@pytest.mark.asyncio
async def test_agent_outbox_edit_pushes_live_refresh(monkeypatch, tmp_path):
    import asyncio
    from sellbird.config import SellbirdConfig

    db_path = tmp_path / "sellbird.db"
    monkeypatch.setattr(dashboard, "DB_PATH", db_path)
    monkeypatch.setattr(dashboard, "_nav", dashboard._NavBus())
    monkeypatch.setattr("sellbird.config.load_config", lambda *a, **kw: SellbirdConfig())

    state = StateManager(db_path=str(db_path))
    await state.init_db()
    prospect = Prospect(first_name="Alec", last_name="Lynch", email="alec@designcrowd.example",
                        email_status="verified", status="queued")
    prospect.id = await state.add_prospect(prospect)
    item_id = await state.add_outbox_item(
        campaign_id="camp-live", prospect_id=prospect.id, to_email=prospect.email,
        subject="old subject", body="Old body copy.", step=1,
        send_at="2026-12-15T16:00:00Z", status="pending_review",
    )

    tab = "tab_live_outbox_1"
    user_req = _make_request({}, principal="user")
    first = await dashboard.navigate_next(user_req, after=-1, tab=tab)
    assert first == {"seq": 0}

    # Human edit should not trigger an agent push
    human_res = await dashboard.outbox_edit(item_id, _make_request({
        "subject": "human subject",
        "body": "Hi Alec,\n\nHuman edited this copy cleanly.\n\nNeil",
    }, principal="user"))
    assert isinstance(human_res, dict) and human_res["success"] is True
    assert dashboard._nav.seq == 0

    # Agent edit wakes a long-polling tab immediately with refresh="outbox" + item_id
    waiter = asyncio.create_task(dashboard.navigate_next(user_req, after=0, tab=tab))
    await asyncio.sleep(0.02)
    agent_res = await dashboard.outbox_edit(item_id, _make_request({
        "subject": "sal subject",
        "body": "Hi Alec,\n\nSal revised this copy cleanly for your review.\n\nNeil",
    }, principal="agent"))
    assert isinstance(agent_res, dict) and agent_res["success"] is True

    pushed = await asyncio.wait_for(waiter, timeout=1.0)
    assert pushed == {"seq": 1, "refresh": "outbox", "item_id": item_id}


@pytest.mark.asyncio
async def test_writer_and_state_respect_send_to_risky(tmp_path):
    from unittest.mock import AsyncMock, MagicMock
    from sellbird.agents.writer import Writer
    from sellbird.config import SellbirdConfig
    from sellbird.state import writable_email_statuses

    assert writable_email_statuses(False) == ("verified",)
    assert writable_email_statuses(True) == ("verified", "risky")

    db_path = tmp_path / "sellbird.db"
    state = StateManager(db_path=str(db_path))
    await state.init_db()

    p_risky = Prospect(first_name="Matt", last_name="Aitken", email="matt@revnu.example",
                       email_status="risky", status="new")
    await state.add_prospect(p_risky)

    # With send_to_risky=False (default), risky prospect is not writable,
    # yet does NOT count as an unverified/broken-verifier unusable prospect
    assert await state.count_writable_prospects(send_to_risky=False) == 0
    assert await state.count_recent_unusable_prospects() == 0
    assert (await state.get_state_summary(send_to_risky=False))["writable_prospects"] == 0

    # With send_to_risky=True, risky prospect IS countable and writable
    assert await state.count_writable_prospects(send_to_risky=True) == 1
    assert (await state.get_state_summary(send_to_risky=True))["writable_prospects"] == 1

    # Writer.run() must exit early without invoking the brain when only risky prospects exist and send_to_risky=False
    from types import SimpleNamespace
    cfg = SimpleNamespace(
        channels=SimpleNamespace(email=SimpleNamespace(send_to_risky=False, min_write_score=0))
    )
    brain = MagicMock()
    brain.load_skills_for_agent.return_value = ""
    brain.complete = AsyncMock()
    writer = Writer(brain=brain, state=state, config=cfg)
    await writer.run()
    brain.complete.assert_not_called()
    assert await state.get_outbox(status="pending_review") == []


@pytest.mark.asyncio
async def test_email_rules_save_clear_and_validation(monkeypatch, tmp_path):
    from sellbird.agents.writer import EMAIL_RULES_PROBLEM_KEY
    from sellbird.config import MAX_EMAIL_RULES_CHARS, load_config, load_email_rules
    from sellbird.offer import company_view

    db_path = tmp_path / "sellbird.db"
    cfg_path = tmp_path / "sellbird.local.yaml"
    cfg_path.write_text(
        "persona:\n"
        "  name: Neil\n  company: HelloPartner.ai\n  role: Founder\n  email: neil@trysal.app\n"
        "  linkedin: ''\n  tone: direct\n"
        "product:\n"
        "  name: Sal\n  description: Local AI\n  pricing: '$9.99'\n"
        "  key_benefits: [Local]\n  objection_responses: {}\n"
        "icp:\n"
        "  industries: [SaaS]\n  company_size: 1-10\n  titles: [Founder]\n  geography: [US]\n"
        "compliance:\n  postal_address: 123 Main St, Austin TX\n"
        "brain:\n  provider: sal\nchannels:\n  email:\n    provider: sal\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(dashboard, "DB_PATH", db_path)
    monkeypatch.setattr(dashboard, "_offer_config_file", lambda: cfg_path)
    monkeypatch.setattr(dashboard, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr("sellbird.config.PROJECT_ROOT", tmp_path)

    state = StateManager(db_path=str(db_path))
    await state.init_db()
    await state.set_setting(EMAIL_RULES_PROBLEM_KEY, "old broken path")

    # Agent remains blocked from POST /api/company, allowed on GET /api/company
    assert agent_policy.agent_may("POST", "/api/company") is False
    assert agent_policy.agent_may("GET", "/api/company") is True

    # 1. Saving rules writes skills/email_rules.md, wires YAML, clears stale problem, visible in company_view + load_email_rules
    rules_text = "- Keep emails under 90 words.\n- Use polite CTA phrasing."
    res = await dashboard.save_company_route(_make_request(
        {"section": "email_rules", "fields": {"text": rules_text}},
        principal="user",
    ))
    assert isinstance(res, dict) and res["success"] is True and res["active"] is True
    assert (tmp_path / "skills" / "email_rules.md").read_text(encoding="utf-8").strip() == rules_text
    assert await state.get_setting(EMAIL_RULES_PROBLEM_KEY) in (None, "")

    cfg = load_config(str(cfg_path))
    assert cfg.writer.email_rules == "skills/email_rules.md"
    assert load_email_rules(cfg) == rules_text
    view = company_view(cfg, tmp_path)
    assert view["email_rules"] == rules_text
    assert view["email_rules_max_chars"] == MAX_EMAIL_RULES_CHARS

    # 2. Exceeding MAX_EMAIL_RULES_CHARS returns 400
    too_long = await dashboard.save_company_route(_make_request(
        {"section": "email_rules", "fields": {"text": "x" * (MAX_EMAIL_RULES_CHARS + 1)}},
        principal="user",
    ))
    assert too_long.status_code == 400

    # 3. Clearing rules removes file and resets writer.email_rules="" cleanly (no EmailRulesError)
    cleared = await dashboard.save_company_route(_make_request(
        {"section": "email_rules", "fields": {"text": "   "}},
        principal="user",
    ))
    assert isinstance(cleared, dict) and cleared["success"] is True and cleared["active"] is False
    assert not (tmp_path / "skills" / "email_rules.md").exists()
    cfg2 = load_config(str(cfg_path))
    assert cfg2.writer.email_rules == ""
    assert load_email_rules(cfg2) == ""


@pytest.mark.asyncio
async def test_signals_propose_moves_rejected_only_and_keeps_status_human_only(monkeypatch, tmp_path):
    from sellbird.signals import seed_signal_catalog

    db_path = tmp_path / "sellbird.db"
    monkeypatch.setattr(dashboard, "DB_PATH", db_path)
    state = StateManager(db_path=str(db_path))
    await state.init_db()
    await seed_signal_catalog(state)

    # Policy check: propose allowed for agent, direct status change stays human-only
    assert agent_policy.agent_may("POST", "/api/signals/propose") is True
    assert agent_policy.agent_may("POST", "/api/signals/status") is False

    # Set up one confirmed, one rejected, one proposed
    assert await state.set_signal_status("NO_ONLINE_BOOKING", "confirmed") is True
    assert await state.set_signal_status("HIRING_ROLE", "rejected") is True
    assert await state.set_signal_status("FUNDING_ROUND", "proposed") is True

    res = await dashboard.propose_signals(_make_request(
        {"codes": ["HIRING_ROLE", "NO_ONLINE_BOOKING", "FUNDING_ROUND", "FAKE_SIGNAL"]},
        principal="agent",
    ))
    assert isinstance(res, dict) and res["success"] is True
    assert res["proposed"] == ["HIRING_ROLE"]
    assert res["already_confirmed"] == ["NO_ONLINE_BOOKING"]
    assert res["already_proposed"] == ["FUNDING_ROUND"]
    assert res["unknown"] == ["FAKE_SIGNAL"]

    # Confirmed signal must NOT have been downgraded; rejected signal is now proposed
    by_code = {s["code"]: s["status"] for s in await state.get_signal_codes()}
    assert by_code["NO_ONLINE_BOOKING"] == "confirmed"
    assert by_code["HIRING_ROLE"] == "proposed"
    assert by_code["FUNDING_ROUND"] == "proposed"


# ── Audit v2 regression tests (P0-1, P1-3..P1-6, P2-8..P2-12) ──


@pytest.mark.asyncio
async def test_find_outbox_by_message_id_is_case_and_bracket_insensitive(tmp_path):
    state = StateManager(db_path=str(tmp_path / "sellbird.db"))
    await state.init_db()
    p = Prospect(first_name="Alec", last_name="Lynch", email="alec@example.test", email_status="verified")
    pid = await state.add_prospect(p)
    oid = await state.add_outbox_item(
        prospect_id=pid, to_email="alec@example.test", subject="hello", body="hi",
        send_at="2026-01-01T00:00:00+00:00", status="sent",
    )
    await state.update_outbox_item(oid, message_id="<CAJk9xPqR7AbC@mail.gmail.com>")

    # Lowercased (as IMAPService / ThreadStitcher emits) and unbracketed lookups all match
    for query in (
        "<CAJk9xPqR7AbC@mail.gmail.com>",
        "<cajk9xpqr7abc@mail.gmail.com>",
        "cajk9xpqr7abc@mail.gmail.com",
        " <CAJK9XPQR7ABC@MAIL.GMAIL.COM> ",
    ):
        found = await state.find_outbox_by_message_id(query)
        assert found is not None and found["id"] == oid
    assert await state.find_outbox_by_message_id("<>") is None


@pytest.mark.asyncio
async def test_clear_pending_drafts_rescues_unstaged_draft_campaigns_and_cleans_empty_active(tmp_path):
    from sellbird.models.campaign import Campaign

    state = StateManager(db_path=str(tmp_path / "sellbird.db"))
    await state.init_db()

    # 1. Unstaged draft campaign (Writer ran, Sender hasn't staged yet -> 0 outbox rows, prospect='queued')
    p_unstaged = await state.add_prospect(
        Prospect(first_name="Un", last_name="Staged", email="u@one.test", email_status="verified", status="queued")
    )
    c_draft = await state.add_campaign(Campaign(
        id="c-draft-1", name="unstaged-draft", status="draft", prospect_ids=[p_unstaged],
    ))

    # 2. Staged active campaign with only pending_review outbox row
    p_pending = await state.add_prospect(
        Prospect(first_name="Pen", last_name="Ding", email="p@two.test", email_status="verified", status="queued")
    )
    c_active_empty = await state.add_campaign(Campaign(
        id="c-active-1", name="staged-pending-only", status="active", prospect_ids=[p_pending],
    ))
    await state.add_outbox_item(
        prospect_id=p_pending, campaign_id=c_active_empty, to_email="p@two.test",
        subject="s", body="b", send_at="2026-01-01T00:00:00+00:00", status="pending_review",
    )

    # 3. Staged active campaign with an approved email (must stay untouched)
    p_approved = await state.add_prospect(
        Prospect(first_name="App", last_name="Roved", email="a@three.test", email_status="verified", status="queued")
    )
    c_keep = await state.add_campaign(Campaign(
        id="c-keep-1", name="keep-approved", status="active", prospect_ids=[p_approved],
    ))
    await state.add_outbox_item(
        prospect_id=p_approved, campaign_id=c_keep, to_email="a@three.test",
        subject="s", body="b", send_at="2026-01-01T00:00:00+00:00", status="approved",
    )

    res = await state.clear_pending_drafts()
    assert res["drafts"] == 1
    assert res["campaigns"] == 2
    assert res["prospects"] == 2

    # Unstaged prospect was rescued back to 'new' instead of orphaned in 'queued'
    assert (await state.get_prospect(p_unstaged)).status == "new"
    assert (await state.get_prospect(p_pending)).status == "new"
    assert (await state.get_prospect(p_approved)).status == "queued"

    # Both empty draft and empty active campaigns were removed; approved campaign remains
    all_camps = {c.id for c in await state.get_campaigns_by_status("draft") + await state.get_campaigns_by_status("active")}
    assert c_draft not in all_camps
    assert c_active_empty not in all_camps
    assert c_keep in all_camps


@pytest.mark.asyncio
async def test_catch_all_circuit_breaker_pauses_only_when_zero_verified_and_backlog_full(tmp_path):
    from sellbird.main import PROSPECT_BACKLOG, unusable_backlog_notice

    state = StateManager(db_path=str(tmp_path / "sellbird.db"))
    await state.init_db()

    for n in range(PROSPECT_BACKLOG):
        await state.add_prospect(Prospect(
            first_name=f"R{n}", last_name="Co", email=f"r{n}@co{n}.test",
            email_status="risky", status="new",
        ))

    # send_to_risky=False, 0 verified in last 24h, PROSPECT_BACKLOG risky -> pause with catch-all notice
    s_safe = await state.get_state_summary(send_to_risky=False)
    notice = unusable_backlog_notice(s_safe)
    assert "catch-all" in notice and str(PROSPECT_BACKLOG) in notice

    # send_to_risky=True -> writable > 0 -> no pause
    s_risky_on = await state.get_state_summary(send_to_risky=True)
    assert unusable_backlog_notice(s_risky_on) == ""

    # Adding even 1 verified contact (already drafted/queued) proves the ICP yields verified leads -> no pause
    await state.add_prospect(Prospect(
        first_name="V", last_name="Lead", email="v@verified.test",
        email_status="verified", status="queued",
    ))
    s_mixed = await state.get_state_summary(send_to_risky=False)
    assert s_mixed["recent_verified_prospects"] == 1
    assert unusable_backlog_notice(s_mixed) == ""


def test_nav_bus_preserves_page_and_acks_across_concurrent_push_refresh():
    bus = dashboard._NavBus()
    seq_nav = bus.push("outbox")
    seq_ref = bus.push_refresh("outbox", "item-123")

    assert seq_nav == 1 and seq_ref == 2
    assert seq_nav in bus.acks  # push_refresh did not wipe nav acks

    # Polling from after=0 receives the page nav first, then after=1 receives the refresh
    first = bus.next_after(0)
    assert first == {"seq": 1, "page": "outbox"}
    second = bus.next_after(1)
    assert second == {"seq": 2, "refresh": "outbox", "item_id": "item-123"}
    assert bus.next_after(2) == {"seq": 2}


@pytest.mark.asyncio
async def test_propose_signals_atomic_and_deduplicated(tmp_path, monkeypatch):
    from sellbird.signals import seed_signal_catalog

    db_path = tmp_path / "sellbird.db"
    monkeypatch.setattr(dashboard, "DB_PATH", db_path)
    state = StateManager(db_path=str(db_path))
    await state.init_db()
    await seed_signal_catalog(state)

    await state.set_signal_status("NO_ONLINE_BOOKING", "confirmed")
    await state.set_signal_status("HIRING_ROLE", "rejected")

    # Atomic SQL guard refuses to downgrade confirmed -> proposed
    assert await state.propose_rejected_signal("NO_ONLINE_BOOKING") is False
    assert await state.propose_rejected_signal("HIRING_ROLE") is True
    assert await state.propose_rejected_signal("HIRING_ROLE") is False

    # Duplicate codes in POST /api/signals/propose are deduplicated
    await state.set_signal_status("HIRING_ROLE", "rejected")
    res = await dashboard.propose_signals(_make_request(
        {"codes": ["HIRING_ROLE", "HIRING_ROLE", "NO_ONLINE_BOOKING"]},
        principal="agent",
    ))
    assert res["proposed"] == ["HIRING_ROLE"]
    assert res["already_confirmed"] == ["NO_ONLINE_BOOKING"]


@pytest.mark.asyncio
async def test_writer_reloads_cleared_email_rules_without_error(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock, MagicMock
    from sellbird.agents.writer import EMAIL_RULES_PROBLEM_KEY, Writer
    from sellbird.config import load_config
    from sellbird.offer import _read_email_rules_text, save_email_rules

    cfg_path = tmp_path / "sellbird.yaml"
    cfg_path.write_text(
        "persona:\n  name: Neil\n  company: HP\n  role: Founder\n  email: n@hp.test\n  linkedin: ''\n  tone: calm\n"
        "product:\n  name: Sal\n  description: AI\n  pricing: '$10'\n  key_benefits: [Fast]\n  objection_responses: {}\n"
        "icp:\n  industries: [SaaS]\n  company_size: 1-10\n  titles: [Founder]\n  geography: [US]\n"
        "writer:\n  email_rules: skills/email_rules.md\n",
        encoding="utf-8",
    )
    (tmp_path / "skills").mkdir()
    (tmp_path / "skills" / "email_rules.md").write_text("- Old rule\n", encoding="utf-8")
    monkeypatch.setattr("sellbird.config.PROJECT_ROOT", tmp_path)

    stale_cfg = load_config(str(cfg_path))
    assert stale_cfg.writer.email_rules == "skills/email_rules.md"

    # Now clear rules on disk via save_email_rules (removes file & clears YAML)
    save_email_rules(tmp_path, cfg_path, "")
    fresh_cfg = load_config(str(cfg_path))
    assert fresh_cfg.writer.email_rules == ""

    # Even if an untracked skills/email_rules.md file exists, _read_email_rules_text agrees with load_email_rules
    (tmp_path / "skills" / "email_rules.md").write_text("- Orphaned\n", encoding="utf-8")
    assert _read_email_rules_text(fresh_cfg, tmp_path) == ""
    (tmp_path / "skills" / "email_rules.md").unlink()

    # Writer holding stale_cfg reloads writer.email_rules before calling load_email_rules -> no EmailRulesError
    state = StateManager(db_path=str(tmp_path / "sellbird.db"))
    await state.init_db()
    brain = MagicMock()
    brain.load_skills_for_agent.return_value = ""
    brain.complete = AsyncMock()
    writer = Writer(brain=brain, state=state, config=stale_cfg)
    await writer.run()
    assert stale_cfg.writer.email_rules == ""
    assert await state.get_setting(EMAIL_RULES_PROBLEM_KEY) in (None, "")


def test_load_env_workspace_dotenv_overrides_ambient_env(tmp_path, monkeypatch):
    from sellbird import config as cfg_mod
    from sellbird.workspace_home import Home, use_home

    monkeypatch.setenv("SERPER_API_KEY", "ambient-leaked-key")
    (tmp_path / ".env").write_text("SERPER_API_KEY=workspace-scoped-key\n", encoding="utf-8")

    with use_home(Home.for_root(tmp_path)):
        env = cfg_mod.load_env()
    assert env.serper_api_key == "workspace-scoped-key"


@pytest.mark.asyncio
async def test_delete_prospect_blocks_mid_send_and_cleans_settings_and_feedback(tmp_path, monkeypatch):
    from sellbird.state import MANUAL_SEND_KEY, ProspectInFlightError

    db_path = tmp_path / "sellbird.db"
    monkeypatch.setattr(dashboard, "DB_PATH", db_path)
    state = StateManager(db_path=str(db_path))
    await state.init_db()

    pid = await state.add_prospect(Prospect(
        first_name="Sam", last_name="Test", email="sam@in-flight.test", email_status="verified",
    ))
    oid = await state.add_outbox_item(
        prospect_id=pid, to_email="sam@in-flight.test", subject="s", body="b",
        send_at="2026-01-01T00:00:00+00:00", status="sending",
    )
    await state.set_setting(f"{MANUAL_SEND_KEY}{pid}", "new")
    await state.add_feedback("prospect", pid, "good fit")

    # Mid-send delete raises ProspectInFlightError and DELETE route returns 409
    with pytest.raises(ProspectInFlightError):
        await state.delete_prospect(pid)
    resp = await dashboard.delete_person(pid, _make_request({}, principal="user"))
    assert resp.status_code == 409
    assert (await state.get_outbox_item(oid))["prospect_id"] == pid

    # Once no longer 'sending', delete cancels pending/approved with updated_at and cleans settings + feedback
    await state.update_outbox_item(oid, status="approved")
    removed = await state.delete_prospect(pid)
    assert removed is not None
    item = await state.get_outbox_item(oid)
    assert item["status"] == "cancelled" and item["updated_at"]
    assert await state.get_setting(f"{MANUAL_SEND_KEY}{pid}") in (None, "")
    assert await state.get_feedback("prospect", pid) == []


@pytest.mark.asyncio
async def test_sender_threads_step2_followup_from_step1_message_id(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock
    from sellbird.agents.sender import Sender
    from sellbird.config import SellbirdConfig

    state = StateManager(db_path=str(tmp_path / "sellbird.db"))
    await state.init_db()

    pid = await state.add_prospect(Prospect(
        first_name="Alec", last_name="Lynch", company="DesignCrowd",
        email="alec@designcrowd.test", email_status="verified", status="contacted",
    ))
    step1_id = await state.add_outbox_item(
        prospect_id=pid, campaign_id="camp-1", to_email="alec@designcrowd.test",
        subject="your design tools", body="Step 1 body\n\nNeil",
        send_at="2020-01-01T00:00:00+00:00",
        kind="sequence", step=1, status="sent",
    )
    await state.update_outbox_item(
        step1_id, message_id="<CAJkStep1@mail.gmail.com>", thread_ref="thread-abc",
    )
    await state.add_outbox_item(
        prospect_id=pid, campaign_id="camp-1", to_email="alec@designcrowd.test",
        subject="Re: your design tools", body="Step 2 body\n\nNeil\n\n123 Main St\nReply stop.",
        kind="sequence", step=2, status="approved",
        send_at="2020-01-01T00:00:00+00:00",
    )

    cfg = SellbirdConfig(
        persona={"name": "Neil", "company": "HP", "role": "Founder", "email": "n@hp.test", "linkedin": "", "tone": "calm"},
        product={"name": "Sal", "description": "AI", "pricing": "$10", "key_benefits": ["Fast"], "objection_responses": {}},
        icp={"industries": ["SaaS"], "company_size": "1-10", "titles": ["Founder"], "geography": ["US"]},
        compliance={"postal_address": "123 Main St", "opt_out_line": "Reply stop."},
        channels={"email": {"provider": "gmail", "require_approval": True, "send_window": None}},
    )
    env = SimpleNamespace(instantly_api_key="", precleared_api_key="")
    sender = Sender(brain=MagicMock(), state=state, config=cfg, env=env)
    sender.send_pacing = False
    sent_calls = []

    async def fake_send(to_email, subject, body, *, thread_ref="", in_reply_to="", **kw):
        sent_calls.append({"to": to_email, "thread_ref": thread_ref, "in_reply_to": in_reply_to})
        return SimpleNamespace(ok=True, message_id="<CAJkStep2@mail.gmail.com>", thread_ref="thread-abc", error="")

    sender.provider = SimpleNamespace(
        name="gmail",
        is_configured=lambda: True,
        send_email=fake_send,
        carries_headers=True,
    )
    await sender._drain_due()
    assert len(sent_calls) == 1
    assert sent_calls[0]["in_reply_to"] == "<CAJkStep1@mail.gmail.com>"
    assert sent_calls[0]["thread_ref"] == "thread-abc"


@pytest.mark.asyncio
async def test_api_lists_return_true_totals_and_truncation_metadata(tmp_path, monkeypatch):
    from fastapi import Response as FastAPIResponse

    db_path = tmp_path / "sellbird.db"
    monkeypatch.setattr(dashboard, "DB_PATH", db_path)
    state = StateManager(db_path=str(db_path))
    await state.init_db()

    # Seed 30 sent outbox rows (exceeding /api/outbox's 25-row UI cap) + 2 approved + 1 failed
    pids = []
    for i in range(30):
        pid = await state.add_prospect(Prospect(
            first_name=f"P{i}", last_name="Test", email=f"p{i}@example.test", email_status="verified",
        ))
        pids.append(pid)
        await state.add_outbox_item(
            prospect_id=pid, campaign_id=f"c-{i}", to_email=f"p{i}@example.test",
            subject=f"subj {i}", body="body", send_at="2026-01-01T00:00:00+00:00",
            status="sent",
        )
    await state.add_outbox_item(
        prospect_id=pids[0], campaign_id="c-app-1", to_email="p0@example.test",
        subject="app1", body="body", send_at="2026-01-01T00:00:00+00:00", status="approved",
    )
    await state.add_outbox_item(
        prospect_id=pids[1], campaign_id="c-app-2", to_email="p1@example.test",
        subject="app2", body="body", send_at="2026-01-01T00:00:00+00:00", status="sending",
    )
    await state.add_outbox_item(
        prospect_id=pids[2], campaign_id="c-fail-1", to_email="p2@example.test",
        subject="fail1", body="body", send_at="2026-01-01T00:00:00+00:00", status="failed",
    )

    outbox = await dashboard.get_outbox_api()
    assert len(outbox["sent"]) == 25
    assert outbox["sent_total"] == 30
    assert outbox["approved_total"] == 2
    assert outbox["failed_total"] == 1
    assert outbox["pending_total"] == 0

    # Array endpoints expose X-Total-Count and X-Truncated headers without altering JSON array shape
    resp_p = FastAPIResponse()
    prospects = await dashboard.get_prospects(resp_p)
    assert isinstance(prospects, list) and len(prospects) == 30
    assert resp_p.headers["X-Total-Count"] == "30"
    assert resp_p.headers["X-Truncated"] == "false"

    resp_c = FastAPIResponse()
    campaigns = await dashboard.get_campaigns(resp_c)
    assert isinstance(campaigns, list)
    assert resp_c.headers["X-Total-Count"] == "0"
    assert resp_c.headers["X-Truncated"] == "false"

    resp_conv = FastAPIResponse()
    convos = await dashboard.get_conversations(resp_conv)
    assert isinstance(convos, list)
    assert resp_conv.headers["X-Total-Count"] == "0"
    assert resp_conv.headers["X-Truncated"] == "false"

    resp_act = FastAPIResponse()
    acts = await dashboard.get_activity(resp_act)
    assert isinstance(acts, list)
    assert resp_act.headers["X-Total-Count"] == "0"
    assert resp_act.headers["X-Truncated"] == "false"

    # Dict list endpoints expose *_total and truncated
    leads = await dashboard.get_leads()
    assert leads["leads_total"] == 0 and leads["truncated"] is False
    mentions = await dashboard.get_mentions()
    assert mentions["mentions_total"] == 0 and mentions["truncated"] is False
    texting = await dashboard.get_texting()
    assert texting["texts_total"] == 0 and texting["truncated"] is False
    ev = await dashboard.get_events_api()
    assert ev["events_total"] == len(ev["events"]) == 30 and ev["truncated"] is False
    supp = await dashboard.get_suppressions()
    assert supp["total"] == 0 and supp["truncated"] is False







