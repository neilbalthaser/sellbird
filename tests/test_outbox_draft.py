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
    from unittest.mock import AsyncMock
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

    # With send_to_risky=False (default), risky prospect is neither countable nor writable
    assert await state.count_writable_prospects(send_to_risky=False) == 0
    assert await state.count_recent_unusable_prospects(send_to_risky=False) == 1
    assert (await state.get_state_summary(send_to_risky=False))["writable_prospects"] == 0

    # With send_to_risky=True, risky prospect IS countable and writable
    assert await state.count_writable_prospects(send_to_risky=True) == 1
    assert await state.count_recent_unusable_prospects(send_to_risky=True) == 0
    assert (await state.get_state_summary(send_to_risky=True))["writable_prospects"] == 1

    # Writer.run() must exit early without invoking the brain when only risky prospects exist and send_to_risky=False
    from types import SimpleNamespace
    cfg = SimpleNamespace(
        channels=SimpleNamespace(email=SimpleNamespace(send_to_risky=False, min_write_score=0))
    )
    brain = AsyncMock()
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





