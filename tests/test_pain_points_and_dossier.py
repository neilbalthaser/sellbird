"""Tests for per-workspace pain-point classification, persistent research dossiers,
multi-stage per-prospect sequence drafting, local fact verification, and dashboard APIs.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from fastapi.testclient import TestClient

from sellbird import dashboard
from sellbird.agents.sender import Sender
from sellbird.agents.writer import Writer
from sellbird.collectors.qualify import build_evidence_dossier, ensure_company_research
from sellbird.config import (
    BrainConfig,
    ChannelsConfig,
    EmailChannelConfig,
    EnvConfig,
    ICPConfig,
    OfferConfig,
    PainPointConfig,
    PersonaConfig,
    ProductConfig,
    SellbirdConfig,
    WriterConfig,
)
from sellbird.models.company import Company
from sellbird.models.prospect import Prospect
from sellbird.offer import company_view, save_company
from sellbird.sequence_staging import compute_step_schedule
from sellbird.state import StateManager
from sellbird.trainer import _pain_points_from, merge_trained_config
from sellbird.workspace_cli import CONTRACT_VERSION


def _make_config(*, provider: str = "sal", email_provider: str = "gmail", pain_points=None) -> SellbirdConfig:
    return SellbirdConfig(
        brain=BrainConfig(provider=provider),
        persona=PersonaConfig(
            name="Alex Mercer",
            company="Acme Studio",
            role="Founder",
            email="alex@acmestudio.example",
            linkedin="",
            tone="direct, peer-to-peer",
        ),
        product=ProductConfig(
            name="Acme Agent",
            description="Automated local outbound and inbound sales assistant.",
            pricing="$19/month",
            key_benefits=["Automated prospecting", "Automated follow-up cadence"],
            objection_responses={},
            offer=OfferConfig(entry="a free two-week trial"),
            pain_points=pain_points or [],
        ),
        icp=ICPConfig(
            industries=["Photography", "Design"],
            company_size="1-5 employees",
            titles=["Founder", "Owner"],
            geography=["United States"],
        ),
        channels=ChannelsConfig(
            email=EmailChannelConfig(
                enabled=True,
                provider=email_provider,
                require_approval=True,
                follow_ups=True,
            )
        ),
        writer=WriterConfig(sequence_length=3),
    )


class _StubBrain:
    def __init__(self, handlers: dict[str, list]):
        self.handlers = {k: list(v) for k, v in handlers.items()}
        self.calls: list[tuple[str, str]] = []
        self.paused_reason = ""
        self.last_reply_empty = False

    def load_skills_for_agent(self, _name: str) -> str:
        return ""

    def load_skill(self, _name: str) -> str:
        return ""

    def load_prompt(self, _name: str, **_kwargs) -> str:
        return "You write concise, plain cold emails."

    async def think_json(self, prompt: str, *, session_id: str = "", agent: str = "", task: str = ""):
        self.calls.append((task, prompt))
        queue = self.handlers.get(task)
        if not queue:
            return None
        nxt = queue.pop(0)
        return nxt(prompt) if callable(nxt) else nxt


def test_pain_point_config_validation_and_yaml_save(tmp_path: Path):
    pp = PainPointConfig(
        label="Thin inbound demand",
        description="Not enough steady enquiries coming in.",
        observable_signals="Solo operator, passive contact form, no paid ads",
        question_angle="Ask whether keeping steady enquiries coming in is the main bottleneck",
        payoff_angle="Runs continuous local prospecting",
    )
    assert pp.id == "thin_inbound_demand"

    with pytest.raises(ValueError):
        PainPointConfig(id="unclear", label="Unclear")

    with pytest.raises(ValueError):
        _make_config(pain_points=[
            PainPointConfig(label="Thin inbound"),
            PainPointConfig(label="Thin inbound"),
        ])

    cfg_path = tmp_path / "sellbird.local.yaml"
    cfg = _make_config()
    cfg_path.write_text(yaml.safe_dump(cfg.model_dump(), sort_keys=False), encoding="utf-8")

    saved = save_company(cfg_path, "product", {"pain_points": [pp.model_dump()]})
    assert len(saved["pain_points"]) == 1
    assert saved["pain_points"][0]["id"] == "thin_inbound_demand"

    reloaded_data = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    reloaded = SellbirdConfig(**reloaded_data)
    view = company_view(reloaded, tmp_path)
    assert len(view["product"]["pain_points"]) == 1
    assert view["product"]["pain_points"][0]["label"] == "Thin inbound demand"


def test_trainer_pain_points_extraction_and_merge_preservation():
    extracted = _pain_points_from({
        "pain_points": [
            {"label": "Thin inbound demand", "description": "Few steady leads"},
            {"label": "Thin inbound demand", "description": "Duplicate"},
            {"id": "unclear", "label": "Unclear"},
            {"label": "Follow-up drop-off", "description": "Client delivery crowds out follow-up"},
        ]
    })
    assert [p["id"] for p in extracted] == ["thin_inbound_demand", "follow_up_drop_off"]

    existing = {
        "persona": {"name": "Sam"},
        "product": {"pain_points": [{"id": "custom_one", "label": "Custom One"}]},
    }
    learned = {"persona": {"name": "Alex"}, "product": {"pain_points": extracted}}
    merged = merge_trained_config(learned, existing)
    assert merged["product"]["pain_points"] == existing["product"]["pain_points"]

    merged_empty = merge_trained_config(learned, {"persona": {"name": "Sam"}, "product": {"pain_points": []}})
    assert [p["id"] for p in merged_empty["product"]["pain_points"]] == [
        "thin_inbound_demand", "follow_up_drop_off"
    ]


@pytest.mark.asyncio
async def test_evidence_dossier_and_on_demand_backfill(tmp_path: Path):
    state = StateManager(db_path=str(tmp_path / "test.db"))
    await state.init_db()

    html_home = """
    <html><head><title>Northlight Photo</title>
    <meta name="description" content="Editorial portrait photography in Portland.">
    </head><body>
    <h1>Editorial Portrait Photography</h1>
    <p>Solo studio specializing in founder headshots and studio sessions.</p>
    <a href="/contact">Contact</a>
    </body></html>
    """
    html_contact = """
    <html><body><h2>Get in touch</h2>
    <form><input name="email" type="email"><textarea name="message"></textarea></form>
    </body></html>
    """
    site = {
        "base": "https://northlight.example",
        "pages": [
            ("https://northlight.example", html_home),
            ("https://northlight.example/contact", html_contact),
        ],
        "challenged": False,
    }
    dossier = await build_evidence_dossier("northlight.example", site, read_ats=False)
    assert "contact/enquiry form present" in dossier.enquiry_model
    assert "online booking widget detected" not in dossier.enquiry_model
    assert dossier.source_urls == ["https://northlight.example", "https://northlight.example/contact"]

    cid = await state.add_company(Company(name="Northlight Photo", domain="northlight.example"))
    co = await state.get_company(cid)
    assert co is not None and co.research == {}

    class _FakeResp:
        def __init__(self, url: str, text: str):
            self.status_code = 200
            self.url = url
            self.text = text

    async def _fake_fetch(url: str):
        if url.endswith("/contact"):
            return _FakeResp("https://northlight.example/contact", html_contact)
        if url in ("https://northlight.example", "https://www.northlight.example"):
            return _FakeResp("https://northlight.example", html_home)
        return None

    brain = _StubBrain({
        "research_company": [{
            "summary": "Solo editorial portrait studio serving founders in Portland.",
            "verbatim_nouns": ["editorial portrait photography", "founder headshots"],
            "team_cues": "Solo studio; no sales team listed.",
            "acquisition_cues": "Passive contact form; no paid ad pixels detected.",
            "temporal_cues": "",
            "unknowns": ["Monthly shoot volume", "Referral share"],
        }]
    })
    research = await ensure_company_research(brain, state, co, _make_config(), fetch_fn=_fake_fetch, read_ats=False)
    assert research["summary"].startswith("Solo editorial")
    assert "founder headshots" in research["verbatim_nouns"]
    assert "contact/enquiry form present" in research["enquiry_model"]

    # Second call returns cached DB dossier without invoking brain again.
    cached = await ensure_company_research(brain, state, await state.get_company(cid), _make_config())
    assert cached["summary"] == research["summary"]
    assert len(brain.calls) == 1


@pytest.mark.asyncio
async def test_multi_stage_writer_classify_sequence_and_fact_check(tmp_path: Path):
    state = StateManager(db_path=str(tmp_path / "test.db"))
    await state.init_db()

    pains = [
        PainPointConfig(
            id="thin_inbound",
            label="Thin inbound demand",
            description="Not enough steady new client enquiries.",
            observable_signals="Solo operator, passive contact form, no paid traffic",
            question_angle="Ask whether bringing in steady new clients is the harder bottleneck.",
            payoff_angle="Finds prospects and runs outbound automatically.",
        ),
        PainPointConfig(
            id="follow_up_load",
            label="Follow-up bottleneck",
            description="High volume of active enquiries slipping through the cracks.",
            observable_signals="Active paid ads, online booking, busy team",
            question_angle="Ask whether keeping up with inbound follow-ups crowds out client work.",
            payoff_angle="Handles follow-up cadence automatically.",
        ),
    ]
    cfg = _make_config(provider="sal", email_provider="gmail", pain_points=pains)

    cid = await state.add_company(Company(
        name="Northlight Photo",
        domain="northlight.example",
        description="Editorial portrait photography studio.",
        company_size="1-5",
        notes="Solo portrait photographer with passive contact form.",
    ))
    await state.save_company_research(cid, {
        "summary": "Solo editorial portrait photography studio with a passive contact form.",
        "verbatim_nouns": ["editorial portrait", "founder headshots"],
        "team_cues": "Solo founder, no sales staff",
        "acquisition_cues": "Passive contact form only; no paid ads detected",
        "temporal_cues": "",
        "unknowns": ["Current monthly enquiry volume"],
        "source_urls": ["https://northlight.example"],
    })
    pid = await state.add_prospect(Prospect(
        company_id=cid,
        first_name="Maya",
        last_name="Lin",
        email="maya@northlight.example",
        email_status="verified",
        title="Founder",
        company="Northlight Photo",
        industry="Photography",
    ))

    brain = _StubBrain({
        "classify_pain_point": [{
            "pain_point_id": "thin_inbound",
            "confidence": "high",
            "evidence": ["Solo founder, no sales staff", "Passive contact form only; no paid ads detected"],
            "reasoning": "Solo studio relying on a passive contact form with no paid traffic points to thin inbound demand.",
        }],
        "personal_sequence": [[
            {
                "step": 1,
                "subject": "new portrait bookings",
                "body": "Hi Maya,\n\nSaw Northlight focuses on founder headshots with a contact form on the site. Since you have 50 enquiries a week, is steady new client flow the tougher part right now?\n\nWant a free two-week trial?",
                "delay_days": 0,
            },
            {
                "step": 2,
                "subject": "keeping shoots steady",
                "body": "Hi Maya,\n\nFollowing up on new client flow for your editorial portrait work. Automated local prospecting keeps new enquiries arriving between referrals.\n\nWant a free two-week trial?",
                "delay_days": 3,
            },
            {
                "step": 3,
                "subject": "editorial portrait outreach",
                "body": "Hi Maya,\n\nLeaving the two-week trial open if you ever want steady outbound for Northlight.",
                "delay_days": 4,
            },
        ]],
        "verify_draft_facts": [{
            "passed": False,
            "issues": [{"step": 1, "issue": "Claimed '50 enquiries a week', which is unstated in unknowns."}],
        }],
        "revise_draft_facts": [[
            {
                "step": 1,
                "subject": "new portrait bookings",
                "body": "Hi Maya,\n\nSaw Northlight focuses on founder headshots with a contact form on the site. Is keeping steady new client enquiries coming in the tougher part right now?\n\nWant a free two-week trial?",
                "delay_days": 0,
            },
            {
                "step": 2,
                "subject": "keeping shoots steady",
                "body": "Hi Maya,\n\nOne more note on bringing in editorial portrait clients. Automated local prospecting keeps new enquiries arriving between referrals.\n\nWant a free two-week trial?",
                "delay_days": 3,
            },
            {
                "step": 3,
                "subject": "editorial portrait outreach",
                "body": "Hi Maya,\n\nLeaving the two-week trial open if you want steady outbound for Northlight.",
                "delay_days": 4,
            },
        ]],
    })

    writer = Writer(brain, state, cfg)
    await writer.run()

    saved_prospect = await state.get_prospect(pid)
    assert saved_prospect is not None
    assert saved_prospect.pain_point_id == "thin_inbound"
    assert saved_prospect.pain_point_label == "Thin inbound demand"
    assert saved_prospect.pain_point_source == "agent"
    assert len(saved_prospect.pain_point_evidence) == 2

    outbox = await state.get_outbox(status="pending_review")
    assert len(outbox) == 3
    assert [row["step"] for row in outbox] == [1, 2, 3]
    assert all(row["pain_point_id"] == "thin_inbound" for row in outbox)
    # Fact-check revision removed the invented "50 enquiries a week" claim.
    assert "50 enquiries" not in outbox[0]["body"]
    fc = json.loads(outbox[0]["fact_check_json"])
    assert fc["status"] == "revised"

    # Sender staging must NOT overwrite Writer's personalized Steps 1-3.
    sender = Sender(brain, state, cfg, EnvConfig())
    campaigns = await state.get_campaigns_by_status("draft")
    assert len(campaigns) == 1
    await sender._stage_campaign_native(campaigns[0])
    outbox_after = await state.get_outbox(status="pending_review")
    assert len(outbox_after) == 3
    assert "50 enquiries" not in outbox_after[0]["body"]


@pytest.mark.asyncio
async def test_unclear_excluded_from_approve_all_and_operator_switch_redraft(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "sellbird.db"
    cfg_path = tmp_path / "sellbird.local.yaml"
    state = StateManager(db_path=str(db_path))
    await state.init_db()

    pains = [
        PainPointConfig(id="thin_inbound", label="Thin inbound demand", description="Need more leads"),
        PainPointConfig(id="follow_up_load", label="Follow-up bottleneck", description="Too many leads to chase"),
    ]
    cfg = _make_config(provider="sal", email_provider="gmail", pain_points=pains)
    cfg_path.write_text(yaml.safe_dump(cfg.model_dump(), sort_keys=False), encoding="utf-8")

    cid = await state.add_company(Company(name="Studio One", domain="studio1.example"))
    await state.save_company_research(cid, {"summary": "Small design shop.", "source_urls": ["https://studio1.example"]})
    pid_unclear = await state.add_prospect(Prospect(
        company_id=cid, first_name="Sam", last_name="Lee",
        email="sam@studio1.example", email_status="verified", title="Founder", company="Studio One",
    ))
    pid_clear = await state.add_prospect(Prospect(
        company_id=cid, first_name="Pat", last_name="Ng",
        email="pat@studio1.example", email_status="verified", title="Owner", company="Studio One",
    ))

    await state.set_prospect_pain_point(
        pid_unclear, pain_point_id="unclear", label="Unclear", confidence="unclear", source="agent"
    )
    await state.set_prospect_pain_point(
        pid_clear, pain_point_id="thin_inbound", label="Thin inbound demand", confidence="high", source="agent"
    )

    now = datetime.utcnow().isoformat()
    # One already-approved step (must never be touched by Switch & Redraft) + two pending steps.
    approved_step1 = await state.add_outbox_item(
        prospect_id=pid_unclear, campaign_id="c1", step=1, to_email="sam@studio1.example",
        subject="step one", body="Step one body", send_at=now, status="approved",
        pain_point_id="unclear",
    )
    await state.add_outbox_item(
        prospect_id=pid_unclear, campaign_id="c1", step=2, to_email="sam@studio1.example",
        subject="step two old", body="Old step two", send_at=now, status="pending_review",
        pain_point_id="unclear",
    )
    await state.add_outbox_item(
        prospect_id=pid_clear, campaign_id="c1", step=1, to_email="pat@studio1.example",
        subject="clear step one", body="Clear body", send_at=now, status="pending_review",
        pain_point_id="thin_inbound",
    )

    # Approve-all approves the clear prospect and skips the unclear one.
    approved_count = await state.approve_outbox()
    assert approved_count == 1
    assert await state.count_unclear_pending() == 1

    # Wire dashboard to temp DB + config + stub brain.
    stub_brain = _StubBrain({
        "personal_sequence": [[
            {"step": 1, "subject": "new step one", "body": "Hi Sam,\n\nSaw Studio One online. Is steady inbound demand the main constraint?\n\nWant a free two-week trial?", "delay_days": 0},
            {"step": 2, "subject": "new step two", "body": "Hi Sam,\n\nSharing how local prospecting keeps Studio One busy between referrals.\n\nWant a free two-week trial?", "delay_days": 3},
            {"step": 3, "subject": "open trial", "body": "Hi Sam,\n\nLeaving the two-week trial open if outbound becomes a priority.", "delay_days": 4},
        ]],
        "verify_draft_facts": [{"passed": True, "issues": []}],
    })

    async def _fake_offer_brain():
        return stub_brain, state, cfg

    monkeypatch.setattr(dashboard, "DB_PATH", db_path)
    monkeypatch.setattr(dashboard, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(dashboard, "_offer_brain", _fake_offer_brain)
    monkeypatch.setattr(dashboard, "_resolve_config_file", lambda: cfg_path)
    monkeypatch.setattr("sellbird.config.load_config", lambda *_a, **_kw: cfg)

    token_file = tmp_path / "dashboard-token"
    agent_token_file = tmp_path / "agent-token"
    dashboard.token_store.configure(token_file)
    dashboard.agent_token_store.configure(agent_token_file)
    user_token = dashboard.token_store.get()
    agent_token = dashboard.agent_token_store.get()

    client = TestClient(dashboard.app, base_url="http://127.0.0.1:5555")
    user_hdr = {"Authorization": f"Bearer {user_token}"}
    agent_hdr = {"Authorization": f"Bearer {agent_token}"}

    # GET /api/outbox returns configured pain points + dossier + pain point context.
    r_outbox = client.get("/api/outbox", headers=user_hdr)
    assert r_outbox.status_code == 200
    payload = r_outbox.json()
    assert len(payload["configured_pain_points"]) == 2
    assert payload["unclear_count"] == 1
    assert payload["pending"][0]["context"]["research"]["summary"] == "Small design shop."
    assert payload["pending"][0]["context"]["pain_point"]["id"] == "unclear"

    # Agent token CANNOT approve a prospect thread (human-only invariant).
    r_forbid = client.post(f"/api/outbox/prospect/{pid_unclear}/approve", headers=agent_hdr)
    assert r_forbid.status_code == 403

    # Agent token CAN switch pain point and redraft into pending_review.
    r_switch = client.post(
        f"/api/prospects/{pid_unclear}/pain-point",
        headers=agent_hdr,
        json={"pain_point_id": "thin_inbound", "redraft": True},
    )
    assert r_switch.status_code == 200
    sw = r_switch.json()
    assert sw["success"] is True
    assert sw["pain_point"]["id"] == "thin_inbound"
    assert sw["pain_point"]["source"] == "operator"
    # Step 1 was already approved (locked), so Steps 2 and 3 were redrafted into pending_review.
    assert sw["steps_drafted"] == 2

    still_approved = await state.get_outbox_item(approved_step1)
    assert still_approved is not None and still_approved["status"] == "approved"

    # User token CAN approve the whole remaining sequence in one click.
    r_approve_seq = client.post(f"/api/outbox/prospect/{pid_unclear}/approve", headers=user_hdr)
    assert r_approve_seq.status_code == 200
    assert r_approve_seq.json()["approved"] == 2

    # Agent token CAN propose workspace pain points, CANNOT dismiss or overwrite /api/company.
    proposed_payload = {
        "pain_points": [
            {
                "label": "Thin inbound demand",
                "description": "Not enough steady enquiries coming in",
                "observable_signals": "Solo studio, passive contact form",
                "question_angle": "Ask whether steady new client flow is the harder constraint",
                "payoff_angle": "Runs continuous local outbound",
            }
        ],
        "why": "Tailored for solo founders.",
    }
    r_prop = client.post("/api/pain-points/propose", headers=agent_hdr, json=proposed_payload)
    assert r_prop.status_code == 200
    assert r_prop.json()["ok"] is True
    assert r_prop.json()["count"] == 1

    r_co = client.get("/api/company", headers=user_hdr)
    assert r_co.status_code == 200
    assert r_co.json()["proposed_pain_points"]["pain_points"][0]["id"] == "thin_inbound_demand"

    assert client.delete("/api/pain-points/propose", headers=agent_hdr).status_code == 403
    assert client.post(
        "/api/company",
        headers=agent_hdr,
        json={"section": "product", "fields": {"pain_points": proposed_payload["pain_points"]}},
    ).status_code == 403

    # Human dismisses proposal cleanly.
    r_del = client.delete("/api/pain-points/propose", headers=user_hdr)
    assert r_del.status_code == 200
    assert client.get("/api/company", headers=user_hdr).json()["proposed_pain_points"] is None


def test_contract_version_bumped_and_no_rainmaker_trademark_in_new_modules():
    assert CONTRACT_VERSION == 2
    from sellbird import sequence_staging
    assert "rainmaker" not in Path(sequence_staging.__file__).read_text(encoding="utf-8").lower()
    assert compute_step_schedule(
        [{"step": 1, "delay_days": 0}, {"step": 2, "delay_days": 3}],
        now=datetime(2026, 12, 24, 10, 0, 0),
        follow_ups=True,
    )[1][1] == datetime(2026, 12, 27, 10, 0, 0)
