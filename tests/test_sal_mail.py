"""Tests for Sellbird's Sal loopback mail provider (`channels.email.provider: sal`)."""

from __future__ import annotations

import json

import httpx
import pytest

from sellbird.config import SellbirdConfig
from sellbird.integrations.mail_provider import get_mail_provider
from sellbird.integrations.sal_mail import SalMailProvider, SalMailReadError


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
            assert request.url.params.get("account_id") == "acc-uuid-1"
            return httpx.Response(200, json={"ok": True, "detail": "Connected via Sal (matt@firm.com)"})
        if request.url.path == "/v1/mail/send":
            sent_payloads.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"ok": True, "message_id": "gmail-123", "thread_ref": "thr-456"})
        if request.url.path == "/v1/mail/replies":
            assert request.url.params.get("account_id") == "acc-uuid-1"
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

    provider = SalMailProvider(
        cfg, {}, account_id="acc-uuid-1", endpoint_path=cfg_path, transport=httpx.MockTransport(handler)
    )
    assert provider.is_configured() is True

    ok, detail = await provider.test_connection()
    assert ok is True
    assert "matt@firm.com" in detail

    res = await provider.send_email("partner@lawfirm.com", "Quick question", "Hi there")
    assert res.ok is True
    assert res.message_id == "gmail-123"
    assert res.thread_ref == "thr-456"
    assert sent_payloads[0]["account_id"] == "acc-uuid-1"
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
    monkeypatch.setattr(dashboard, "DB_PATH", tmp_path / "sellbird.db")
    monkeypatch.setattr(dashboard, "PACKAGE_ROOT", tmp_path / "site-packages")
    for var in ("SAL_MAIL_DRY_RUN", "REOON_API_KEY", "ZEROBOUNCE_API_KEY", "HUNTER_API_KEY", "TRULYINBOX_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("SAL_MAIL_CONFIG", str(_write_cfg(tmp_path)))

    status = await dashboard.get_setup_status()
    by_id = {c["id"]: c for c in status["checks"]}
    assert by_id["venv"]["done"] is True
    assert by_id["venv"]["required"] is False
    assert by_id["env_file"]["done"] is True
    assert by_id["env_file"]["required"] is False
    assert "Sal" in by_id["env_file"]["help"]
    # Pre-handled install/.env checks do not inflate progress on a fresh Sal workspace
    assert status["completed"] == 0
    assert status["percent"] == 0
    # Without any Sal inbox added in Inboxes, Connect your email stays unchecked and points to inboxes
    assert by_id["email_provider"]["done"] is False
    assert by_id["email_provider"]["fix"] == "inboxes"

    # Even in a dev source checkout without .venv, Sal-managed brain keeps venv non-required
    checkout = tmp_path / "repo"
    (checkout / "sellbird").mkdir(parents=True)
    (checkout / "pyproject.toml").write_text("[project]\nname = 'sellbird'\n", encoding="utf-8")
    monkeypatch.setattr(dashboard, "PACKAGE_ROOT", checkout)
    checkout_status = await dashboard.get_setup_status()
    checkout_by_id = {c["id"]: c for c in checkout_status["checks"]}
    assert checkout_by_id["venv"]["required"] is False
    assert checkout_status["completed"] == 0
    assert checkout_status["percent"] == 0

    # Switching email provider away from Sal re-enables env_file requirement while keeping venv hidden
    cfg_path.write_text(
        "brain:\n  provider: sal\nchannels:\n  email:\n    provider: smtp\n",
        encoding="utf-8",
    )
    smtp_status = await dashboard.get_setup_status()
    smtp_by_id = {c["id"]: c for c in smtp_status["checks"]}
    assert smtp_by_id["venv"]["required"] is False
    assert smtp_by_id["env_file"]["required"] is True
    assert smtp_by_id["env_file"]["done"] is False


@pytest.mark.asyncio
async def test_sal_mail_get_replies_fails_closed(tmp_path):
    cfg = SellbirdConfig(
        persona={"name": "Neil", "company": "HP", "role": "Founder", "email": "", "linkedin": "", "tone": "direct"},
        product={"name": "Sal", "description": "Local AI", "pricing": "$0", "key_benefits": ["Local"], "objection_responses": {}},
        icp={"industries": ["Legal"], "company_size": "10-100", "titles": ["Partner"], "geography": ["US"]},
        channels={"email": {"provider": "sal"}},
    )
    # 1. Missing endpoint raises SalMailReadError (never returns [])
    p_missing = SalMailProvider(cfg, {}, account_id="acc-1", endpoint_path=tmp_path / "nope.json")
    with pytest.raises(SalMailReadError):
        await p_missing.get_replies()

    # 2. HTTP 502 / 409 raises SalMailReadError
    cfg_path = _write_cfg(tmp_path)
    for code in (401, 409, 502):
        def _err_handler(req: httpx.Request, status=code) -> httpx.Response:
            return httpx.Response(status, json={"ok": False, "error": f"err {status}"})

        p_err = SalMailProvider(cfg, {}, account_id="acc-1", endpoint_path=cfg_path, transport=httpx.MockTransport(_err_handler))
        with pytest.raises(SalMailReadError):
            await p_err.get_replies()

    # 3. Non-JSON body raises SalMailReadError
    p_bad = SalMailProvider(
        cfg, {}, account_id="acc-1", endpoint_path=cfg_path,
        transport=httpx.MockTransport(lambda req: httpx.Response(200, text="<html>oops</html>")),
    )
    with pytest.raises(SalMailReadError):
        await p_bad.get_replies()

    # 4. Transport error raises SalMailReadError
    def _boom(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    p_down = SalMailProvider(cfg, {}, account_id="acc-1", endpoint_path=cfg_path, transport=httpx.MockTransport(_boom))
    with pytest.raises(SalMailReadError):
        await p_down.get_replies()


@pytest.mark.asyncio
async def test_multi_inbox_sal_connect_lifecycle_and_thread_immutability(monkeypatch, tmp_path):
    from sellbird import inbox_routes
    from sellbird.mailboxes import MAIN, MailboxStore, connect_sal_mailbox, load_inboxes

    monkeypatch.delenv("SAL_MAIL_DRY_RUN", raising=False)
    monkeypatch.setenv("SAL_MAIL_CONFIG", str(_write_cfg(tmp_path)))
    cfg = SellbirdConfig(
        persona={"name": "Neil", "company": "HelloPartner.ai", "role": "Founder", "email": "", "linkedin": "", "tone": "direct"},
        product={"name": "Sal", "description": "Local AI", "pricing": "$0", "key_benefits": ["Local"], "objection_responses": {}},
        icp={"industries": ["Legal"], "company_size": "10-100", "titles": ["Partner"], "geography": ["US"]},
        channels={"email": {"provider": "sal"}},
    )
    store = MailboxStore(db_path=str(tmp_path / "sellbird.db"))
    await store.init_db()

    live_accounts = [
        {"id": "sal-1", "email": "sales1@tryhp.com", "is_managed_by_sal": False, "can_send": True, "eligible_for_outreach": True},
        {"id": "sal-2", "email": "sales2@tryhp.com", "is_managed_by_sal": False, "can_send": True, "eligible_for_outreach": True},
    ]

    async def fake_fetch_sal_accounts(**kwargs):
        return True, list(live_accounts)

    monkeypatch.setattr("sellbird.integrations.sal_mail.fetch_sal_accounts", fake_fetch_sal_accounts)

    # Live Sal workspace starts with 0 inboxes (no synthetic blank MAIN row)
    empty = await load_inboxes(store, cfg, {}, SalMailProvider(cfg, {}))
    assert list(empty.inboxes.keys()) == []

    # 1 connected Sal inbox -> several == True so Sender/Handler route via Inboxes (never bare MAIN)
    id1 = await connect_sal_mailbox(store, cfg, account_id="sal-1", address="sales1@tryhp.com", display_name="Neil", warmup_started_at="")
    one = await load_inboxes(store, cfg, {}, SalMailProvider(cfg, {}))
    assert MAIN not in one.inboxes
    assert one.several is True
    assert one.get(id1).connected is True

    # Connect second Sal inbox -> several == True
    id2 = await connect_sal_mailbox(store, cfg, account_id="sal-2", address="sales2@tryhp.com", display_name="Neil", warmup_started_at="")
    two = await load_inboxes(store, cfg, {}, SalMailProvider(cfg, {}))
    assert set(two.inboxes.keys()) == {id1, id2}
    assert two.several is True

    # Flipping sal-1 back to managed immediately marks it not connected in load_inboxes
    live_accounts[0]["is_managed_by_sal"] = True
    live_accounts[0]["eligible_for_outreach"] = False
    after_flip = await load_inboxes(store, cfg, {}, SalMailProvider(cfg, {}))
    assert after_flip.get(id1).connected is False
    assert after_flip.get(id2).connected is True

    # Thread immutability: MAIN-origin follow-up (step 2) or reply does NOT silently switch sender address
    follow_up_route = await after_flip.route({"kind": "sequence", "step": 2, "campaign_id": "c1", "prospect_id": "p1", "mailbox_id": ""})
    assert follow_up_route.action == "hold"
    manual_route = await after_flip.route({"kind": "manual", "step": 1, "campaign_id": "c1", "prospect_id": "p1", "mailbox_id": ""})
    assert manual_route.action == "send"
    assert manual_route.mailbox_id == id2

    # Demo Dry-Run holds sends cleanly (is_configured() == False)
    monkeypatch.setenv("SAL_MAIL_DRY_RUN", "1")
    assert SalMailProvider(cfg, {}, account_id="sal-1").is_configured() is False
    monkeypatch.delenv("SAL_MAIL_DRY_RUN", raising=False)

    # Route rejects managed Sal accounts via _connect_sal
    async def fake_list_sal_accounts(**kwargs):
        return [{"id": "sal-managed", "email": "me@hellopartner.ai", "is_managed_by_sal": True, "can_send": True, "eligible_for_outreach": False}]

    monkeypatch.setattr("sellbird.integrations.sal_mail.list_sal_accounts", fake_list_sal_accounts)
    resp = await inbox_routes._connect_sal({"account_id": "sal-managed"}, cfg, {})
    assert resp.status_code == 409
    assert "Sal manages this inbox" in resp.body.decode("utf-8")


@pytest.mark.asyncio
async def test_get_settings_and_real_sal_mail_status(monkeypatch, tmp_path):
    from sellbird import dashboard

    cfg_path = tmp_path / "sellbird.local.yaml"
    cfg_path.write_text(
        "brain:\n  provider: sal\nchannels:\n  email:\n    provider: sal\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(dashboard, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setattr(dashboard, "_resolve_config_file", lambda: cfg_path)
    monkeypatch.setattr(dashboard, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(dashboard, "DB_PATH", tmp_path / "sellbird.db")
    monkeypatch.delenv("SAL_MAIL_DRY_RUN", raising=False)
    monkeypatch.setenv("SAL_MAIL_CONFIG", str(_write_cfg(tmp_path)))

    async def fake_list(**kwargs):
        return [
            {"id": "a1", "email": "s1@tryhp.com", "eligible_for_outreach": True},
            {"id": "a2", "email": "me@hp.ai", "eligible_for_outreach": False},
        ]

    monkeypatch.setattr("sellbird.integrations.sal_mail.list_sal_accounts", fake_list)
    data = await dashboard.get_settings()
    assert data["provider"] == "sal"
    assert data["sal_mail"]["connected"] is True
    assert data["sal_mail"]["eligible_account_count"] == 1
    assert data["sal_mail"]["total_account_count"] == 2
    assert data["sal_mail"]["connected_inbox_count"] == 0


def test_save_company_persona_updates_company_name(tmp_path):
    from sellbird.config import load_config
    from sellbird.offer import company_view, save_company

    cfg_path = tmp_path / "sellbird.local.yaml"
    cfg_path.write_text(
        "persona:\n"
        "  name: Neil\n"
        "  role: Founder\n"
        "  company: HelloPartner.ai\n"
        "  email: ''\n"
        "  linkedin: ''\n"
        "  tone: direct\n"
        "product:\n"
        "  name: Sal\n"
        "  description: Local AI assistant\n"
        "  pricing: '$9.99/mo'\n"
        "  key_benefits: []\n"
        "  objection_responses: {}\n"
        "icp:\n"
        "  industries: []\n"
        "  company_size: '1-10'\n"
        "  titles: []\n"
        "  geography: []\n",
        encoding="utf-8",
    )

    saved = save_company(
        cfg_path,
        "persona",
        {"name": "Neil Balthaser", "role": "Founder", "company": "TrySal Inc.", "tone": "direct, peer-to-peer"},
    )
    assert saved["company"] == "TrySal Inc."

    cfg = load_config(str(cfg_path))
    view = company_view(cfg, tmp_path)
    assert view["persona"]["company"] == "TrySal Inc."
    assert view["persona"]["name"] == "Neil Balthaser"


def test_trainer_preserves_sal_persona_with_blank_email():
    from sellbird.trainer import merge_trained_config

    existing = {
        "persona": {
            "name": "Neil Balthaser",
            "company": "HelloPartner.ai",
            "role": "Founder",
            "email": "",
            "linkedin": "",
            "tone": "direct, peer-to-peer",
        },
        "channels": {"email": {"provider": "sal", "max_daily_sends": 10}},
    }
    learned = {
        "persona": {
            "name": "Alex",
            "company": "HelloPartner",
            "role": "Business Development",
            "email": "alex@hellopartner.ai",
            "linkedin": "linkedin.com/in/alex-hellopartner-ai",
            "tone": "professional",
        },
        "product": {"name": "Sal", "description": "Local AI", "pricing": "$9.99", "key_benefits": [], "objection_responses": {}},
        "icp": {"industries": ["SaaS"], "company_size": "1-10", "titles": ["Founder"], "geography": ["US"]},
    }
    merged = merge_trained_config(learned, existing)
    assert merged["persona"]["name"] == "Neil Balthaser"
    assert merged["persona"]["role"] == "Founder"
    assert merged["persona"]["email"] == ""
    assert merged["persona"]["company"] == "HelloPartner"
    assert merged["channels"]["email"]["provider"] == "sal"


def test_save_company_skills_writes_and_clears_markdown(tmp_path):
    from sellbird.offer import save_company_skills

    saved = save_company_skills(
        tmp_path,
        {"knowledge": "# Sal Knowledge\nLocal AI.", "competitors": "# vs Cloud AI\nRuns locally."},
    )
    assert "Local AI." in saved["knowledge"]
    assert (tmp_path / "skills" / "product_knowledge.md").read_text(encoding="utf-8").strip() == "# Sal Knowledge\nLocal AI."
    assert (tmp_path / "skills" / "competitive_intel.md").read_text(encoding="utf-8").strip() == "# vs Cloud AI\nRuns locally."

    save_company_skills(tmp_path, {"competitors": ""})
    assert not (tmp_path / "skills" / "competitive_intel.md").exists()

    with pytest.raises(ValueError):
        save_company_skills(tmp_path, {"evil": "../escape"})


@pytest.mark.asyncio
async def test_company_train_route_rejects_agent_and_invalid_url():
    from types import SimpleNamespace
    from sellbird import dashboard

    async def _json_body(payload):
        async def _json():
            return payload
        return SimpleNamespace(
            headers={"content-type": "application/json"},
            json=_json,
            state=SimpleNamespace(principal="pane"),
        )

    agent_req = await _json_body({"url": "https://hellopartner.ai"})
    agent_req.state.principal = "agent"
    resp = await dashboard.start_company_train(agent_req)
    assert resp.status_code == 403

    bad_req = await _json_body({"url": "not-a-domain"})
    resp2 = await dashboard.start_company_train(bad_req)
    assert resp2.status_code == 400


@pytest.mark.asyncio
async def test_save_discovery_provider_key_updates_env_and_provider_menu(tmp_path, monkeypatch):
    import os
    from types import SimpleNamespace
    from sellbird import dashboard
    from sellbird.collectors.discover import provider_menu
    from sellbird.config import load_env

    env_path = tmp_path / ".env"
    monkeypatch.setattr(dashboard, "ENV_FILE", env_path)
    monkeypatch.delenv("SERPER_API_KEY", raising=False)

    async def _json():
        return {"SERPER_API_KEY": "serper-test-key-123"}

    req = SimpleNamespace(json=_json)
    resp = await dashboard.save_env_settings(req)
    assert resp == {"success": True}
    assert os.environ.get("SERPER_API_KEY") == "serper-test-key-123"
    assert "SERPER_API_KEY=serper-test-key-123" in env_path.read_text(encoding="utf-8")

    serper = next(p for p in provider_menu(load_env().model_dump()) if p["key"] == "serper")
    assert serper["configured"] is True
    assert serper["signup_url"] == "https://serper.dev"


@pytest.mark.asyncio
async def test_single_sal_inbox_routes_through_inboxes_in_sender_and_handler(tmp_path, monkeypatch):
    from sellbird.config import SellbirdConfig
    from sellbird.integrations.sal_mail import SalMailProvider
    from sellbird.mailboxes import MailboxStore, connect_sal_mailbox, load_inboxes

    store = MailboxStore(db_path=str(tmp_path / "sellbird.db"))
    await store.init_db()

    cfg = SellbirdConfig(
        persona={"name": "Neil", "company": "HelloPartner.ai", "role": "Founder", "email": "", "linkedin": "", "tone": "direct"},
        product={"name": "Sal", "description": "Local AI", "pricing": "$9.99", "key_benefits": [], "objection_responses": {}},
        icp={"industries": ["SaaS"], "company_size": "1-10", "titles": ["Founder"], "geography": ["US"]},
        channels={"email": {"enabled": True, "provider": "sal", "max_daily_sends": 40, "warmup": {"min_days": 0}}},
    )

    monkeypatch.delenv("SAL_MAIL_DRY_RUN", raising=False)
    monkeypatch.setenv("SAL_MAIL_CONFIG", str(_write_cfg(tmp_path)))

    async def fake_fetch(**kwargs):
        return True, [{"id": "acc-1", "email": "neil@trysal.app", "is_managed_by_sal": False, "can_send": True}]

    monkeypatch.setattr("sellbird.integrations.sal_mail.fetch_sal_accounts", fake_fetch)

    await connect_sal_mailbox(store, cfg, account_id="acc-1", address="neil@trysal.app", display_name="Neil", warmup_started_at="")
    inboxes = await load_inboxes(store, cfg, {}, SalMailProvider(cfg, {}))
    # Single Sal inbox must still route through Inboxes (several=True) so Sender and Handler
    # never fall back to the unconfigured bare SalMailProvider(account_id="").
    assert inboxes.several is True
    assert len(inboxes.sendable()) == 1
    assert len(inboxes.readers()) == 1
    assert inboxes.sendable()[0].address == "neil@trysal.app"
    assert inboxes.sendable()[0].cap == 40


@pytest.mark.asyncio
async def test_delete_prospect_cancels_drafts_cleans_campaigns_and_blocks_agent(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from sellbird import dashboard
    from sellbird.models.prospect import Prospect
    from sellbird.state import StateManager

    db_path = tmp_path / "sellbird.db"
    state = StateManager(db_path=str(db_path))
    await state.init_db()
    monkeypatch.setattr(dashboard, "_state", lambda: state)

    prospect = Prospect(
        first_name="Satya",
        last_name="Nadella",
        email="satya@runlayer.com",
        title="CEO",
        company="Runlayer",
        email_status="guess",
    )
    pid = await state.add_prospect(prospect)
    await state.add_suppression("address", "satya@runlayer.com", "manual", source="test")
    await state.add_outbox_item(
        campaign_id="camp-1",
        prospect_id=pid,
        to_email="satya@runlayer.com",
        subject="Hello",
        body="Draft body",
        step=1,
        send_at="2026-12-15T00:00:00Z",
        status="pending_review",
    )

    agent_req = SimpleNamespace(state=SimpleNamespace(principal="agent"))
    resp_agent = await dashboard.delete_person(pid, agent_req)
    assert resp_agent.status_code == 403

    human_req = SimpleNamespace(state=SimpleNamespace(principal="pane"))
    resp = await dashboard.delete_person(pid, human_req)
    assert resp["success"] is True
    assert await state.get_prospect(pid) is None
    # Unsent draft cancelled and suppression preserved
    assert await state.is_suppressed("satya@runlayer.com") == "manual"
    outbox = await state.get_outbox(status="cancelled")
    assert len(outbox) == 1
    assert outbox[0]["error"] == "prospect removed"


def test_load_env_reads_workspace_project_root_dotenv(tmp_path, monkeypatch):
    from sellbird import config as cfg_mod

    (tmp_path / ".env").write_text("REOON_API_KEY=reoon-workspace-key-123\nSERPER_API_KEY=serper-ws-456\n", encoding="utf-8")
    monkeypatch.setattr(cfg_mod, "PROJECT_ROOT", tmp_path)
    monkeypatch.delenv("REOON_API_KEY", raising=False)
    monkeypatch.delenv("SERPER_API_KEY", raising=False)

    env = cfg_mod.load_env()
    assert env.reoon_api_key == "reoon-workspace-key-123"
    assert env.serper_api_key == "serper-ws-456"


@pytest.mark.asyncio
async def test_save_limits_updates_yaml_and_blocks_agent(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from sellbird import dashboard
    from sellbird.config import load_config
    from sellbird.main import in_quiet_hours

    cfg_path = tmp_path / "sellbird.local.yaml"
    cfg_path.write_text(
        "persona:\n"
        "  name: Neil\n  role: Founder\n  company: HelloPartner.ai\n  email: ''\n  linkedin: ''\n  tone: direct\n"
        "product:\n"
        "  name: Sal\n  description: Local AI\n  pricing: '$9.99'\n  key_benefits: []\n  objection_responses: {}\n"
        "icp:\n"
        "  industries: ['SaaS']\n  company_size: '1-10'\n  titles: ['Founder']\n  geography: ['US']\n"
        "channels:\n"
        "  email:\n    provider: sal\n    max_daily_sends: 10\n    send_to_risky: false\n"
        "usage:\n"
        "  quiet_hours:\n    start: '22:00'\n    end: '07:00'\n    timezone: America/Los_Angeles\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(dashboard, "_offer_config_file", lambda: cfg_path)

    async def _mk_req(payload, principal="pane"):
        async def _json():
            return payload
        return SimpleNamespace(
            headers={"content-type": "application/json"},
            json=_json,
            state=SimpleNamespace(principal=principal),
        )

    agent_resp = await dashboard.save_limits(await _mk_req({"max_daily_sends": 20}, principal="agent"))
    assert agent_resp.status_code == 403

    ok_resp = await dashboard.save_limits(await _mk_req({
        "max_daily_sends": 25,
        "per_inbox_daily_cap": 20,
        "max_bounce_rate": 0.04,
        "quiet_start": "00:00",
        "quiet_end": "00:00",
        "follow_ups": True,
        "sequence_length": 2,
        "send_to_risky": True,
        "send_window": {
            "start": "08:30",
            "end": "16:30",
            "weekdays_only": True,
            "recipient_timezone": False,
        },
    }))
    assert ok_resp["success"] is True

    cfg = load_config(str(cfg_path))
    assert cfg.channels.email.max_daily_sends == 25
    assert cfg.channels.email.per_inbox_daily_cap == 20
    assert cfg.channels.email.max_bounce_rate == 0.04
    assert cfg.channels.email.send_to_risky is True
    assert cfg.writer.sequence_length == 2
    assert in_quiet_hours(cfg) is False
    assert cfg.channels.email.send_window is not None
    assert cfg.channels.email.send_window.start == "08:30"
    assert cfg.channels.email.send_window.end == "16:30"
    assert cfg.channels.email.send_window.weekdays_only is True
    assert cfg.channels.email.send_window.recipient_timezone is False

    bad_sw = await dashboard.save_limits(await _mk_req({
        "send_window": {"start": "18:00", "end": "08:00", "weekdays_only": True, "recipient_timezone": True},
    }))
    assert bad_sw.status_code == 400

    clear_sw = await dashboard.save_limits(await _mk_req({"send_window": None}))
    assert clear_sw["success"] is True
    assert load_config(str(cfg_path)).channels.email.send_window is None


@pytest.mark.asyncio
async def test_save_limits_and_approve_align_outbox_to_send_window(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from sellbird import dashboard
    from sellbird.models.prospect import Prospect
    from sellbird.state import StateManager

    cfg_path = tmp_path / "sellbird.local.yaml"
    cfg_path.write_text(
        "persona:\n"
        "  name: Alex\n  role: Founder\n  company: Acme\n  email: ''\n  linkedin: ''\n  tone: direct\n"
        "product:\n"
        "  name: Acme\n  description: Software\n  pricing: '$10'\n  key_benefits: []\n  objection_responses: {}\n"
        "icp:\n"
        "  industries: ['SaaS']\n  company_size: '1-10'\n  titles: ['Founder']\n  geography: ['US']\n"
        "channels:\n"
        "  email:\n    provider: sal\n    max_daily_sends: 10\n"
        "usage:\n"
        "  quiet_hours:\n    start: '22:00'\n    end: '07:00'\n    timezone: America/Los_Angeles\n",
        encoding="utf-8",
    )
    sm = StateManager(str(tmp_path / "test.db"))
    await sm.init_db()
    pid = await sm.add_prospect(Prospect(
        first_name="Pat", last_name="Example", title="Founder",
        email="pat@acme.example", email_status="verified", email_verified=True,
    ))
    # Saturday 2027-01-02 18:00 PST == 2027-01-03T02:00:00 UTC (outside weekday 08:00-17:00)
    sat_oid = await sm.add_outbox_item(
        prospect_id=pid, campaign_id="c1", step=2, kind="sequence",
        to_email="pat@acme.example", subject="Follow-up", body="Checking back in.",
        status="approved", send_at="2027-01-03T02:00:00",
    )
    # Reply should never be touched by send_window rescheduling
    reply_oid = await sm.add_outbox_item(
        prospect_id=pid, campaign_id="c1", step=1, kind="reply",
        to_email="pat@acme.example", subject="Re: Hi", body="Sure thing.",
        status="approved", send_at="2027-01-03T02:00:00",
    )
    # Overdue pending draft (far in the past)
    overdue_oid = await sm.add_outbox_item(
        prospect_id=pid, campaign_id="c1", step=1, kind="sequence",
        to_email="pat@acme.example", subject="Your site", body="Hi Pat, saw your site.",
        status="pending_review", send_at="2025-01-01T02:00:00",
    )

    monkeypatch.setattr(dashboard, "_offer_config_file", lambda: cfg_path)
    monkeypatch.setattr(dashboard, "_resolve_config_file", lambda: cfg_path)
    monkeypatch.setattr(dashboard, "_state", lambda: sm)

    async def _mk_req(payload, principal="pane"):
        async def _json():
            return payload
        return SimpleNamespace(
            headers={"content-type": "application/json"},
            json=_json,
            state=SimpleNamespace(principal=principal),
        )

    res = await dashboard.save_limits(await _mk_req({
        "send_window": {
            "start": "08:00", "end": "17:00",
            "weekdays_only": True, "recipient_timezone": True,
        }
    }))
    assert res["success"] is True
    assert res["rescheduled"] == 2

    # Sat 2027-01-02 18:00 PST moved to Mon 2027-01-04 08:00-08:30 PST (16:00-16:30 UTC)
    sat_row = await sm.get_outbox_item(sat_oid)
    assert "2027-01-04T16:00:00" <= sat_row["send_at"] <= "2027-01-04T16:30:00"
    # Reply untouched
    assert (await sm.get_outbox_item(reply_oid))["send_at"] == "2027-01-03T02:00:00"

    # Approving an overdue draft aligns send_at off the stale past timestamp
    await sm.update_outbox_item(overdue_oid, send_at="2025-01-01T02:00:00")
    appr = await dashboard.outbox_approve(overdue_oid)
    assert appr["success"] is True
    appr_row = await sm.get_outbox_item(overdue_oid)
    assert appr_row["status"] == "approved"
    assert appr_row["send_at"] > "2026-01-01T00:00:00"


@pytest.mark.asyncio
async def test_flag_conversation_automated_restores_followups_and_guards_opt_out(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import aiosqlite
    from sellbird import dashboard
    from sellbird.models.conversation import Conversation, Message
    from sellbird.models.prospect import Prospect
    from sellbird.state import StateManager

    cfg_path = tmp_path / "sellbird.local.yaml"
    cfg_path.write_text(
        "persona:\n"
        "  name: Alex\n  role: Founder\n  company: Acme\n  email: ''\n  linkedin: ''\n  tone: direct\n"
        "product:\n"
        "  name: Acme\n  description: Software\n  pricing: '$10'\n  key_benefits: []\n  objection_responses: {}\n"
        "icp:\n"
        "  industries: ['SaaS']\n  company_size: '1-10'\n  titles: ['Founder']\n  geography: ['US']\n"
        "channels:\n"
        "  email:\n    provider: sal\n    max_daily_sends: 10\n"
        "    send_window:\n      start: '08:00'\n      end: '17:00'\n      weekdays_only: true\n      recipient_timezone: true\n"
        "usage:\n"
        "  quiet_hours:\n    start: '22:00'\n    end: '07:00'\n    timezone: America/Los_Angeles\n",
        encoding="utf-8",
    )
    sm = StateManager(str(tmp_path / "test.db"))
    await sm.init_db()
    pid = await sm.add_prospect(Prospect(
        first_name="Pat", last_name="Example", title="Founder",
        email="pat@acme.example", email_status="verified", email_verified=True, status="replied",
    ))
    async with aiosqlite.connect(sm.db_path) as db:
        await db.execute("UPDATE prospects SET stage = 'talking' WHERE id = ?", (pid,))
        await db.commit()
    step2 = await sm.add_outbox_item(
        prospect_id=pid, campaign_id="c1", step=2, kind="sequence",
        to_email="pat@acme.example", subject="Follow-up", body="Checking back in.",
        status="cancelled", send_at="2027-01-03T02:00:00",
    )
    await sm.update_outbox_item(step2, error="stop_on_reply")
    other_cancel = await sm.add_outbox_item(
        prospect_id=pid, campaign_id="c1", step=3, kind="sequence",
        to_email="pat@acme.example", subject="Final", body="Last note.",
        status="cancelled", send_at="2027-01-06T02:00:00",
    )
    await sm.update_outbox_item(other_cancel, error="manual_cancel")

    convo_id = await sm.add_conversation(Conversation(
        id="", prospect_id=pid, campaign_id="c1", channel="email",
        thread=[Message(sender="prospect", content="Out of the office until Monday.")],
        intent="ooo", stage="initial_outreach", status="needs_human",
    ))

    monkeypatch.setattr(dashboard, "_resolve_config_file", lambda: cfg_path)
    monkeypatch.setattr(dashboard, "_state", lambda: sm)
    monkeypatch.setattr(dashboard, "DB_PATH", tmp_path / "test.db")

    def _req(principal="pane"):
        return SimpleNamespace(state=SimpleNamespace(principal=principal))

    # Agents cannot restore sending / flag automated
    blocked = await dashboard.flag_conversation_automated(convo_id, _req("agent"))
    assert blocked.status_code == 403

    ok = await dashboard.flag_conversation_automated(convo_id, _req("pane"))
    assert ok == {"success": True, "restored": 1, "status": "closed"}

    # Step 2 restored + aligned to Mon 2027-01-04 08:00-08:30 PST; non-stop_on_reply row untouched
    row2 = await sm.get_outbox_item(step2)
    assert row2["status"] == "approved" and row2["error"] == ""
    assert "2027-01-04T16:00:00" <= row2["send_at"] <= "2027-01-04T16:30:00"
    assert (await sm.get_outbox_item(other_cancel))["status"] == "cancelled"

    # Prospect reverted to contacted; conversation closed
    p_after = await sm.get_prospect(pid)
    assert p_after.status == "contacted"
    async with aiosqlite.connect(sm.db_path) as db:
        stage_row = await (await db.execute("SELECT stage FROM prospects WHERE id = ?", (pid,))).fetchone()
        convo_row = await (await db.execute("SELECT status, intent FROM conversations WHERE id = ?", (convo_id,))).fetchone()
    assert stage_row[0] == "contacted"
    assert convo_row == ("closed", "ooo")

    # Opted-out prospect must be refused (409)
    await sm.update_prospect_status(pid, "opted_out")
    refused = await dashboard.flag_conversation_automated(convo_id, _req("pane"))
    assert refused.status_code == 409


@pytest.mark.asyncio
async def test_sal_mail_uses_dedicated_mail_config_and_ignores_proxy_env(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from sellbird.integrations.sal_mail import fetch_sal_accounts, load_mail_endpoint

    inf_cfg = tmp_path / "inference.json"
    inf_cfg.write_text(json.dumps({"host": "127.0.0.1", "port": 11435, "token": "inf-secret"}), encoding="utf-8")
    mail_cfg = tmp_path / "mail.json"
    mail_cfg.write_text(json.dumps({"host": "127.0.0.1", "port": 11435, "token": "mail-secret"}), encoding="utf-8")

    monkeypatch.setenv("SAL_INFERENCE_CONFIG", str(inf_cfg))
    monkeypatch.setenv("SAL_MAIL_CONFIG", str(mail_cfg))
    monkeypatch.setenv("HTTP_PROXY", "http://198.51.100.1:8080")
    monkeypatch.setenv("ALL_PROXY", "http://198.51.100.1:8080")

    ep = load_mail_endpoint()
    assert ep.token == "mail-secret"

    seen_auth = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_auth.append(req.headers.get("authorization"))
        return httpx.Response(200, json={"accounts": []})

    reachable, accounts = await fetch_sal_accounts(transport=httpx.MockTransport(handler))
    assert reachable is True
    assert accounts == []
    assert seen_auth == ["Bearer mail-secret"]

    provider = SalMailProvider(SimpleNamespace(), {}, account_id="acc-1")
    async with provider._http("http://127.0.0.1:11435") as client:
        assert client._trust_env is False









