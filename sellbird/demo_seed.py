"""Seed a clean, realistic LegalTechSkills law-firm outreach demo database.

Uses `.example` domains so nothing can ever accidentally reach a real mailbox,
while giving demos rich Outbox drafts, replies, campaigns, companies, signals,
booked meetings, and Sal (Local) $0.00 usage telemetry.
"""

from __future__ import annotations

import asyncio
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from sellbird import home
from sellbird.models import Campaign, Company, Conversation, EmailStep, Message, Prospect
from sellbird.state import StateManager

DEMO_LOCAL_CONFIG: dict = {
    "brain": {
        "provider": "sal",
        "model": "",
    },
    "persona": {
        "name": "Matt",
        "company": "LegalTechSkills",
        "role": "Founder",
        "email": "matt@legaltechskills.example",
        "linkedin": "linkedin.com/in/matt-legaltechskills",
        "tone": "direct, peer-to-peer, practical, zero hype",
    },
    "product": {
        "name": "LegalTechSkills Local AI Suite",
        "description": (
            "Local-first AI automation and outreach workflows built for mid-sized personal injury "
            "and litigation law firms using Filevine — running directly on the firm's own Macs with "
            "zero per-seat SaaS subscriptions and zero client data leaving the building."
        ),
        "pricing": "Flat firm deployment — replaces $600-$1,800/mo in per-seat prospecting and AI SaaS tools",
        "key_benefits": [
            "Runs 100% locally on your Macs via Sal — client and prospect data never hits third-party clouds",
            "Replaces per-seat Apollo, Outreach, and cloud AI subscriptions with one local workflow",
            "Built specifically for Filevine and modern litigation ops teams with human-in-the-loop approval",
        ],
        "objection_responses": {
            "we already use apollo": (
                "Most firms we talk to do — they're paying per seat for contacts plus another subscription "
                "for AI drafting. Running locally cuts the recurring bill while keeping every draft under partner approval."
            ),
            "security and confidentiality": (
                "That's the exact reason it runs locally on Apple Silicon through Sal. Nothing leaves the firm's hardware."
            ),
            "not right now": (
                "Totally fair — happy to send a 2-minute walkthrough whenever you next review your software stack."
            ),
        },
        "offer": {
            "primary": "Local AI workflow deployment for your legal ops and intake team",
            "entry": "Free 15-minute stack audit showing which per-seat AI and outreach tools your firm can replace locally",
            "goal": "book_call",
            "booking_method": "suggest_times",
            "booking_url": "",
            "meeting_duration": "15 minutes",
            "meeting_owner": "Matt",
        },
    },
    "icp": {
        "industries": [
            "Personal Injury Law Firm",
            "Litigation Law Firm",
            "Multi-Practice Law Firm",
        ],
        "company_size": "15-150 employees",
        "titles": [
            "Managing Partner",
            "Director of Legal Operations",
            "Chief Operating Officer",
            "Firm Administrator",
        ],
        "geography": ["United States"],
        "hiring_signals": [
            "Filevine Administrator",
            "Legal Operations Manager",
            "Intake Director",
        ],
    },
    "channels": {
        "email": {
            "enabled": True,
            "provider": "sal",
            "max_daily_sends": 40,
            "require_approval": True,
            "send_to_risky": False,
            "max_bounce_rate": 0.05,
            "warmup": {
                "start_date": "",
                "min_days": 14,
                "start_sends": 5,
                "daily_increase": 3,
                "dkim_selector": "",
            },
            "signature": {
                "logo": "",
                "width": 120,
                "alt": "",
                "link": "",
                "direction": "auto",
            },
        },
        "linkedin": {
            "enabled": False,
            "max_daily_connections": 20,
            "max_daily_messages": 10,
        },
    },
    "usage": {
        "max_daily_claude_percent": 80,
        "heartbeat_interval_minutes": 15,
        "quiet_hours": {
            "start": "22:00",
            "end": "07:00",
            "timezone": "America/Los_Angeles",
        },
    },
    "compliance": {
        "postal_address": "LegalTechSkills · 100 Legal Ops Way, Suite 400, Portland, OR 97204",
        "opt_out_line": "Not relevant? Just reply and I won't follow up.",
        "do_not_contact": [],
        "precleared": {
            "enabled": False,
            "sender_country": "US",
            "address_source": "published",
            "prospect_country": "US",
        },
    },
}

DEMO_PRODUCT_KNOWLEDGE_MD = """# LegalTechSkills — Product Knowledge

- **What we do:** LegalTechSkills helps mid-sized law firms (especially Filevine-powered personal injury and litigation firms) replace expensive per-seat outreach, intake, and AI SaaS subscriptions with local-first AI workflows powered by Sal.
- **Core advantage:** Runs 100% locally on the firm's Apple Silicon Macs. No per-seat cloud AI fees, no Apollo seat sprawl, and strict client confidentiality because model inference stays on-device.
- **Typical buyers:** Managing Partners, COOs, Firm Administrators, and Directors of Legal Operations at 15–150 person law firms.
- **Strong buying signals:** Active Filevine usage, hiring a Legal Operations Manager / Intake Director, multi-office expansion, or spending heavily on outbound referral/business development tools.
- **First-email offer:** A free 15-minute stack audit identifying which recurring per-seat outreach and AI tools the firm can replace locally.
"""


def _write_no_symlink_atomic(path: Path, text: str) -> None:
    if path.parent.is_symlink():
        raise OSError(f"Refusing symlinked directory: {path.parent}")
    if path.is_symlink():
        raise OSError(f"Refusing symlinked target: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _iso(delta_hours: float = 0.0) -> str:
    dt = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=delta_hours)
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


async def seed(db_path: Path, *, quiet: bool = False):
    for p in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
        if p.is_symlink():
            raise OSError(f"Refusing symlinked database path: {p}")
        if p.exists():
            p.unlink()

    state = StateManager(db_path=str(db_path))
    await state.init_db()

    # Keep sending in safe approval-required mode for the live demo
    await state.set_setting("sending_paused", "")

    companies_spec = [
        (
            "Alder & Vance Trial Law",
            "aldervancelaw.example",
            "Personal Injury Law Firm",
            "45 employees",
            "Seattle, WA",
            ["Filevine", "Gravity Forms", "CallRail"],
            [
                {"type": "hiring", "detail": "Hiring Legal Operations Manager (Filevine experience required)", "found_at": _iso(-18)},
                {"type": "tech_stack", "detail": "Runs Filevine + multiple intake tools across 2 offices", "found_at": _iso(-24)},
            ],
            "Claire", "Vance", "Managing Partner", "c_suite", "claire.vance@aldervancelaw.example", 92,
            "Opened second office in Bellevue last quarter; active job post for Legal Ops Manager mentioning Filevine automation.",
            "contacted",
        ),
        (
            "Hartwell & Reyes Injury Group",
            "hartwellreyes.example",
            "Personal Injury Law Firm",
            "68 employees",
            "Denver, CO",
            ["Filevine", "LeadDocket", "HubSpot"],
            [
                {"type": "hiring", "detail": "Hiring Intake & Referral Coordinator", "found_at": _iso(-12)},
                {"type": "growth", "detail": "Added 4 trial attorneys in 2026", "found_at": _iso(-48)},
            ],
            "David", "Reyes", "Chief Operating Officer", "c_suite", "d.reyes@hartwellreyes.example", 89,
            "Rapid attorney headcount growth; runs Filevine + LeadDocket; publicly posted about controlling SaaS spend.",
            "new",
        ),
        (
            "Cascadia Litigation Partners",
            "cascadialit.example",
            "Litigation Law Firm",
            "32 employees",
            "Portland, OR",
            ["Filevine", "Microsoft 365"],
            [
                {"type": "tech_stack", "detail": "Filevine firm evaluating private AI policy for client confidentiality", "found_at": _iso(-10)},
            ],
            "Rachel", "Kim", "Director of Legal Operations", "director", "rkim@cascadialit.example", 87,
            "Spoke on a state bar panel about keeping client intake data out of public cloud LLMs.",
            "new",
        ),
        (
            "Brenner Callahan LLP",
            "brennercallahan.example",
            "Multi-Practice Law Firm",
            "95 employees",
            "Phoenix, AZ",
            ["Filevine", "Clio Manage", "Apollo"],
            [
                {"type": "expansion", "detail": "Launched dedicated commercial referral outreach team", "found_at": _iso(-36)},
            ],
            "Marcus", "Callahan", "Firm Administrator", "director", "mcallahan@brennercallahan.example", 84,
            "Managing 95-person firm software budget; renewing outreach & research licenses next month.",
            "new",
        ),
        (
            "Summit Ridge Trial Counsel",
            "summitridgetrial.example",
            "Personal Injury Law Firm",
            "28 employees",
            "Austin, TX",
            ["Filevine", "RingCentral"],
            [
                {"type": "hiring", "detail": "Hiring Filevine Systems Specialist", "found_at": _iso(-72)},
            ],
            "Elena", "Morales", "Managing Partner", "c_suite", "elena@summitridgetrial.example", 94,
            "Replied positively to stack audit offer — wants to see Sal + Sellbird running locally on Mac Studio.",
            "replied",
        ),
        (
            "Northstar Civil Litigation",
            "northstarcivil.example",
            "Litigation Law Firm",
            "54 employees",
            "Chicago, IL",
            ["Filevine", "Salesforce"],
            [
                {"type": "tech_stack", "detail": "Running Filevine + paid referral prospecting tools", "found_at": _iso(-60)},
            ],
            "Jordan", "Patel", "Chief Operating Officer", "c_suite", "jpatel@northstarcivil.example", 88,
            "Asked a technical security question about whether any prospect data leaves the firm's network.",
            "replied",
        ),
        (
            "Westbrook & Cole Attorneys",
            "westbrookcole.example",
            "Personal Injury Law Firm",
            "41 employees",
            "San Diego, CA",
            ["Filevine", "LeadDocket"],
            [
                {"type": "growth", "detail": "Expanding referral partner network across Southern California", "found_at": _iso(-96)},
            ],
            "Hannah", "Cole", "Managing Partner", "c_suite", "hcole@westbrookcole.example", 95,
            "Booked 15-minute stack audit for Tuesday afternoon.",
            "meeting",
        ),
    ]

    company_ids: dict[str, str] = {}
    prospect_ids: dict[str, str] = {}

    for (
        cname, domain, industry, size, loc, stack, signals,
        first, last, title, seniority, email, score, notes, status
    ) in companies_spec:
        cid = await state.add_company(Company(
            name=cname,
            domain=domain,
            website=f"https://{domain}",
            description=f"{industry} in {loc} ({size}).",
            industry=industry,
            company_size=size,
            location=loc,
            source="discover",
            tech_stack=stack,
            signals=signals,
        ))
        company_ids[domain] = cid
        pid = await state.add_prospect(Prospect(
            company_id=cid,
            first_name=first,
            last_name=last,
            email=email,
            email_verified=True,
            email_status="verified",
            title=title,
            seniority=seniority,
            department="Leadership" if seniority == "c_suite" else "Operations",
            source="discover",
            status=status,
            score=score,
            personalization_notes=notes,
            timezone="America/Los_Angeles",
            company=cname,
            industry=industry,
            company_size=size,
        ), lead_source="discover")
        prospect_ids[email] = pid

    # Campaigns
    camp1_id = "camp-filevine-local-ai"
    await state.add_campaign(Campaign(
        id=camp1_id,
        name="Filevine Firms — Local AI Stack Audit",
        channel="email",
        status="active",
        prospect_ids=list(prospect_ids.values())[:5],
        sequence=[
            EmailStep(
                step=1,
                subject="Filevine + local AI at {{company}}",
                body="Saw your firm is expanding legal ops — quick question about your outreach & AI tool stack.",
                delay_days=0,
            ),
            EmailStep(
                step=2,
                subject="Re: Filevine + local AI at {{company}}",
                body="Worth a 15-minute audit showing which per-seat tools can run locally on your Macs?",
                delay_days=4,
            ),
        ],
    ))

    camp2_id = "camp-managing-partners-confidentiality"
    await state.add_campaign(Campaign(
        id=camp2_id,
        name="Managing Partners — Zero-Cloud Outreach",
        channel="email",
        status="active",
        prospect_ids=list(prospect_ids.values())[4:],
        sequence=[
            EmailStep(
                step=1,
                subject="Keeping AI + outreach 100% inside {{company}}",
                body="Quick note on replacing cloud outreach seats with local Apple Silicon workflows.",
                delay_days=0,
            ),
        ],
    ))

    # Pending Outbox drafts waiting for Matt/Neil's approval
    pending_drafts = [
        (
            "d.reyes@hartwellreyes.example",
            camp1_id,
            "Quick question on Hartwell & Reyes's SaaS stack",
            (
                "Hi David,\n\n"
                "Saw Hartwell & Reyes added four trial attorneys and is hiring an Intake & Referral Coordinator "
                "on top of Filevine and LeadDocket.\n\n"
                "We've been helping Filevine firms replace per-seat outreach and cloud AI subscriptions with a "
                "local workflow that runs right on their Macs, with zero extra seat fees and no data leaving the firm.\n\n"
                "Open to a 15-minute stack audit to see which recurring tools you could drop?\n\n"
                "Matt\nLegalTechSkills"
            ),
            2.0,
        ),
        (
            "rkim@cascadialit.example",
            camp1_id,
            "Local AI for Cascadia Litigation's Filevine team",
            (
                "Hi Rachel,\n\n"
                "Loved your point on the bar panel about keeping client intake context out of public cloud LLMs.\n\n"
                "We built a local-first outreach and ops setup on Sal that runs completely on Apple Silicon "
                "alongside Filevine. Partners approve every draft, and nothing touches a third-party model API.\n\n"
                "Would a quick 15-minute look at how other 30-person firms are running it be useful?\n\n"
                "Matt\nLegalTechSkills"
            ),
            3.0,
        ),
        (
            "mcallahan@brennercallahan.example",
            camp1_id,
            "Before your Apollo renewal next month",
            (
                "Hi Marcus,\n\n"
                "Noticed Brenner Callahan built out a dedicated commercial referral outreach effort alongside Filevine.\n\n"
                "Before your next seat renewal, happy to run a free 15-minute stack audit showing how firms your size "
                "move prospecting and drafting onto a local Mac setup at $0/month in model fees.\n\n"
                "Worth a quick chat this week?\n\n"
                "Matt\nLegalTechSkills"
            ),
            4.0,
        ),
        (
            "claire.vance@aldervancelaw.example",
            camp1_id,
            "Re: Filevine ops at Alder & Vance",
            (
                "Hi Claire,\n\n"
                "Saw you're hiring a Legal Operations Manager for the Bellevue expansion. Congrats on the new office.\n\n"
                "If scaling referral outreach without adding another batch of cloud SaaS seats is on the list, "
                "I'd be glad to walk you through a 15-minute local stack audit.\n\n"
                "Matt\nLegalTechSkills"
            ),
            5.0,
        ),
    ]

    for email, cid, subj, body, offset_h in pending_drafts:
        await state.add_outbox_item(
            prospect_id=prospect_ids[email],
            to_email=email,
            subject=subj,
            body=body,
            send_at=_iso(offset_h),
            status="pending_review",
            campaign_id=cid,
            step=1,
            kind="sequence",
            provider="sal",
        )

    # Recently sent items (for realistic Numbers / Funnel / Activity)
    sent_items = [
        ("elena@summitridgetrial.example", camp2_id, "Local AI + Filevine at Summit Ridge", -30),
        ("jpatel@northstarcivil.example", camp2_id, "Replacing cloud outreach seats at Northstar", -26),
        ("hcole@westbrookcole.example", camp2_id, "15-min stack audit for Westbrook & Cole", -50),
    ]
    for email, cid, subj, offset_h in sent_items:
        item_id = await state.add_outbox_item(
            prospect_id=prospect_ids[email],
            to_email=email,
            subject=subj,
            body="Sent initial outreach note.",
            send_at=_iso(offset_h),
            status="sent",
            campaign_id=cid,
            step=1,
            kind="sequence",
            provider="sal",
        )
        if item_id:
            async with state._connect() as db:
                await db.execute(
                    "UPDATE outbox SET sent_at = ? WHERE id = ?",
                    (_iso(offset_h), item_id),
                )
                await db.commit()

    # Conversations (reply threads)
    await state.add_conversation(Conversation(
        id="convo-summit-ridge",
        prospect_id=prospect_ids["elena@summitridgetrial.example"],
        campaign_id=camp2_id,
        intent="interested",
        stage="engaged",
        status="needs_human",
        thread=[
            Message(
                sender="sellbird",
                content="Hi Elena — saw Summit Ridge is hiring a Filevine Systems Specialist. Open to a 15-minute stack audit on replacing per-seat outreach tools locally?",
                timestamp=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=30),
            ),
            Message(
                sender="prospect",
                content="Matt, timing is actually great. We're paying almost $1,100/mo across Apollo and two AI add-ons and our partners hate sending firm data to cloud tools. Can you show us how it runs on our Mac Studio Thursday morning?",
                timestamp=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=4),
            ),
        ],
    ))

    await state.add_conversation(Conversation(
        id="convo-northstar",
        prospect_id=prospect_ids["jpatel@northstarcivil.example"],
        campaign_id=camp2_id,
        intent="question",
        stage="qualifying",
        status="needs_human",
        thread=[
            Message(
                sender="sellbird",
                content="Hi Jordan — quick note on running outreach drafting locally on Apple Silicon alongside Filevine.",
                timestamp=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=26),
            ),
            Message(
                sender="prospect",
                content="Interesting — quick compliance question before we book: does the AI model ever call Anthropic or OpenAI in the background, or is inference genuinely 100% local on our Mac?",
                timestamp=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=2),
            ),
        ],
    ))

    # Booked meeting
    await state.record_booking(
        prospect_ids["hcole@westbrookcole.example"],
        starts_at=_iso(28),
        note="15-min LegalTechSkills Local AI Stack Audit with Hannah Cole",
    )

    # Sal (Local) usage history — $0.00 inference cost!
    usage_rows = [
        ("writer", "first_email", "sal-language-model", 1840, 290, 2150, -3),
        ("writer", "first_email", "sal-language-model", 1920, 310, 2340, -3),
        ("writer", "first_email", "sal-language-model", 1760, 275, 2010, -2),
        ("writer", "first_email", "sal-language-model", 1890, 285, 2190, -2),
        ("handler", "classify_reply", "sal-language-model", 1420, 145, 1180, -1),
        ("handler", "classify_reply", "sal-language-model", 1380, 160, 1210, -1),
        ("scout", "score_prospects", "sal-language-model", 2240, 380, 2890, -5),
    ]
    for agent, task, model, inp, out, dur, offset_h in usage_rows:
        await state.record_usage_event(
            agent=agent,
            task=task,
            model=model,
            input_tokens=inp,
            output_tokens=out,
            cost_usd=0.0,
            duration_ms=dur,
            num_turns=1,
            source="sal_local",
            provider="sal",
            created_at=_iso(offset_h),
        )
        await state.increment_usage(provider="sal")

    # Activity feed entries
    await state.log_action("outbox_drafted", "writer", {"prospect": "David Reyes (Hartwell & Reyes)", "brain": "Sal (Local)"})
    await state.log_action("outbox_drafted", "writer", {"prospect": "Rachel Kim (Cascadia Litigation)", "brain": "Sal (Local)"})
    await state.log_action("reply_classified", "handler", {"prospect": "Elena Morales (Summit Ridge)", "intent": "interested"})
    await state.log_action("reply_classified", "handler", {"prospect": "Jordan Patel (Northstar Civil)", "intent": "question"})

    # Seed & confirm all free buying signals so OpenStreetMap discovery + free site profiling work live
    from sellbird.signals import seed_signal_catalog
    await seed_signal_catalog(state)
    for sig in await state.get_signal_codes():
        if (sig.get("cost_note") or "").lower().startswith(("free", "included")):
            await state.set_signal_status(sig["code"], "confirmed")

    # Enable LinkedIn Social Playbooks and seed 1 realistic LinkedIn post draft waiting for approval
    from sellbird import social as social_mod
    await social_mod.set_active(state, "what_we_learned", True)
    await social_mod.set_active(state, "finished_work", True)
    await social_mod.draft(
        state,
        playbook_key="what_we_learned",
        platform="linkedin",
        body=(
            "Most 30-to-100 person law firms we audit are paying $800-$1,800/month across per-seat "
            "outreach lists and cloud AI add-ons — while partners still worry about sending firm context "
            "to third-party models.\n\n"
            "Running local AI directly on the Macs your team already owns flips both equations: "
            "$0 in per-seat model fees, human-in-the-loop approval on every draft, and client data "
            "never leaves the office.\n\n"
            "Happy to share the 15-minute stack audit checklist we use with Filevine firms — drop a comment if helpful."
        ),
        media_note="Optional screenshot of Sal + Sellbird running locally at $0.00 inference cost.",
    )

    if not quiet:
        print(f"Seeded LegalTechSkills demo database at {db_path}")


def seed_home_demo(home_dir: Path, *, quiet: bool = False) -> Path:
    """Seed stock defaults, LegalTechSkills demo config/knowledge, and DB inside ``home_dir``."""
    home_dir = Path(home_dir)
    home.seed_home(home_dir, home.bundled_defaults())
    data_dir = home.ensure_private_data_dir(home_dir)

    _write_no_symlink_atomic(
        home_dir / "sellbird.local.yaml",
        yaml.safe_dump(DEMO_LOCAL_CONFIG, sort_keys=False, allow_unicode=True),
    )
    _write_no_symlink_atomic(
        home_dir / "skills" / "product_knowledge.md",
        DEMO_PRODUCT_KNOWLEDGE_MD,
    )

    db_path = data_dir / "sellbird.db"
    asyncio.run(seed(db_path, quiet=quiet))
    return db_path
