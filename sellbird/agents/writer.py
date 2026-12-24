"""Writer — crafts personalized email sequences.

With a native mail provider (Gmail/SMTP), email 1 is written PER PROSPECT
from grounded facts — the company's own description, detected tech stack,
and buying signals — instead of one merge-tag template shared by a whole
batch. Mass-templated "token-swap" mail is exactly what inbox filters now
cluster and junk; a specific, verifiable first line is what earns replies.
Steps 2-3 stay campaign-level (proof point + breakup are less personal by
design). Every draft still passes the deterministic pre-send gate.
"""

import json
import logging
import re
from datetime import datetime, timezone

from sellbird.brain import Brain
from sellbird.collectors.qualify import ensure_company_research
from sellbird.config import (
    EmailRulesError, PainPointConfig, SellbirdConfig, compliance_of,
    load_email_rules, scout_policy, send_window_of,
)
from sellbird.email_style import (
    BREAKUP_MAX_WORDS, FIRST_EMAIL_MAX_WORDS, FOLLOW_UP_MAX_WORDS,
    style_problems, tidy, with_sign_off,
)
from sellbird.humanize import humanize, humanizer_enabled
from sellbird.integrations.mail_provider import NATIVE_PROVIDERS
from sellbird.models.campaign import Campaign, EmailStep
from sellbird.sequence_staging import compute_step_schedule, resolve_recipient_zone
from sellbird.state import StateManager, writable_email_statuses
from sellbird.sending_mode import sync_sending_mode
from sellbird.site_facts import site_facts
from sellbird.startups import startup_facts
from sellbird.untrusted import UNTRUSTED_RULE, fence

# A prospect with nothing to build a tip on (writer.require_tip) is parked here.
NO_TIP_STATUS = "no_tip"

logger = logging.getLogger("sellbird.writer")

# How many times the model may fail to write a usable sequence for a
# prospect before Sellbird stops trying (status 'write_failed'). A provider
# outage never counts; only a reply that came back unusable does.
MAX_WRITE_ATTEMPTS = 3
WRITE_ATTEMPTS_KEY = "write_attempts:"

# Merge variables that name a person; a company inbox has none of them.
PERSON_VAR = re.compile(r"\{\{\s*(first_?name|last_?name|title)\s*\}\}", re.IGNORECASE)

# Which signal_playbook sections a prospect's facts call for, by heading
# prefix and the words in the facts that point to them.
_SIGNAL_SECTIONS = (
    ("### Hiring signal", ("hiring", "job post", "is hiring", "open role", "careers")),
    ("#### Using a job posting", ("hiring", "job post", "open role")),
    ("### Tech-stack signal", ("tools detected", "uses ", "built on", "shopify", "hubspot", "wordpress")),
    ("### Funding signal", ("raised", "funding", "seed", "series a", "series b", "y combinator", "accelerator")),
    ("### New-domain", ("new domain", "registered", "just launched", "new business")),
    ("### Search-rank signal", ("searched", "search", "came up", "ranks", "google", "maps", "local pack")),
)


def _sections(markdown: str) -> dict[str, str]:
    """Each heading line of ``markdown`` mapped to the text under it."""
    out, head, lines = {}, "", []
    for line in markdown.split("\n"):
        if line.startswith("#"):
            if head:
                out[head] = "\n".join(lines).strip()
            head, lines = line.strip(), []
        else:
            lines.append(line)
    if head:
        out[head] = "\n".join(lines).strip()
    return out


# Any merge variable, for checking a rewrite kept the draft's own.
MERGE_VAR = re.compile(r"\{\{\s*\w+\s*\}\}")


def _names(prospect) -> list[str]:
    """Text that belongs to the prospect (their name, their company), so the
    style rules never read "Elevate Fitness" as an AI tell."""
    return [n for n in (getattr(prospect, "company", ""), getattr(prospect, "first_name", ""),
                        getattr(prospect, "last_name", ""), getattr(prospect, "title", "")) if n]


# Native mode: one Claude call per prospect for email 1, so batches stay
# small — the rest of the 'new' pool is picked up on later cycles.
NATIVE_BATCH_CAP = 8
LEGACY_BATCH_CAP = 50

# The built-in "how" lines each prompt ends with: email 1 is an observation
# and a question, with no pitch. Operator email rules replace exactly these.
PERSONAL_SHAPE = f"""- 60 words at most, and aim for 30-50. Every word you cut raises the reply rate.
- One specific finding from the FACTS, what it likely costs them in one plain
  sentence, then YOUR OFFER below as the one question. Don't name the product.
- Write the actual text (no merge variables: you know their name/company).
- No sign-off and no name at the end: Sellbird adds the sender's first name.
- Subject: lowercase, 2-5 words."""
DEFAULT_SEQUENCE_LENGTH = 3


def follow_up_delay(step: int) -> int:
    """Days to wait before sequence step ``step`` (1-based) when nobody set one."""
    return 0 if step <= 1 else 3 if step == 2 else 4


def sequence_shape(length: int = DEFAULT_SEQUENCE_LENGTH) -> str:
    """The built-in "how" lines for a sequence of ``length`` emails.

    There is no fixed length. Email 1 is the observation and the offer. Every
    follow-up brings something new, never a nudge. From three emails up, the
    last one closes the loop in a sentence or two."""
    lines = [
        "- Email 1: One specific finding about them, what it costs them, then YOUR OFFER below as\n"
        f"  the one question. {FIRST_EMAIL_MAX_WORDS} words at most, aim for 30-50. Don't name the product."]
    for step in range(2, length + 1):
        when = "3 days later" if step == 2 else f"{follow_up_delay(step)} days after that"
        if step == length and length >= 3:
            lines.append(
                f"- Email {step}: {when}. Close the loop in one or two plain sentences, and leave\n"
                f"  the offer open. {BREAKUP_MAX_WORDS} words at most, aim for 10-20. No guilt.")
        elif step == 2:
            lines.append(
                f"- Email {step}: {when}. A different angle: one concrete proof point or result from the\n"
                "  product info, then the offer again or a short call as the ask. "
                f"{FOLLOW_UP_MAX_WORDS} words at most, aim for 20-40.")
        else:
            lines.append(
                f"- Email {step}: {when}. Something new again, never a nudge and never a repeat of an\n"
                "  earlier email: another benefit, a short answer to a likely doubt, or one useful\n"
                f"  fact. One ask. {FOLLOW_UP_MAX_WORDS} words at most, aim for 20-40.")
    lines.append("- No sign-off and no name at the end of any email: Sellbird adds the sender's first name.")
    return "\n".join(lines)


SEQUENCE_SHAPE = sequence_shape()
SEQUENCE_STYLE = """- Never be pushy or salesy. Be consultative and value-driven.
- Subject lines: lowercase, 2-5 words."""
# Why the Writer stopped: Today and `sellbird status` show it.
EMAIL_RULES_PROBLEM_KEY = "email_rules_problem"
BUILT_IN_FOOTER = "- No postal address, unsubscribe or opt-out line: Sellbird adds them when it sends."


def operator_rules_block(rules: str) -> str:
    """The operator's email rules as a prompt section ("" when there are none).

    Trusted text from the person running Sellbird, so it isn't fenced. It wins
    over the built-in style and shape rules, never over the FACTS rule."""
    if not rules:
        return ""
    return (
        "\n\nOPERATOR'S EMAIL RULES, written by the person running Sellbird. For\n"
        "length, structure, what to say about the product, links, subject lines\n"
        "and sign-off, these replace the STRICT EMAIL RULES and skills above\n"
        "wherever the two disagree. They never override the FACTS rule: what you\n"
        "say about the prospect comes only from the facts given, never invented.\n"
        "Nor do they allow a fake \"Re:\" or \"Fwd:\" subject line, or a claim of a\n"
        "conversation that never happened.\n"
        + rules
    )


def offer_block(config) -> str:
    """What email 1 offers: ``product.offer.entry``, the free, useful thing you
    can really deliver (an audit, a mockup, a sample report).

    Without one, email 1 can only ask a question, and a question alone gives
    the reader nothing; so the writer falls back to that and says so."""
    offer = getattr(getattr(config, "product", None), "offer", None)
    entry = str(getattr(offer, "entry", "") or "").strip()
    if not entry:
        return ("\n\nYOUR OFFER: none set (product.offer.entry). End email 1 with one easy\n"
                "question about the problem you found instead.")
    return (f"\n\nYOUR OFFER for a first email: {entry}\n"
            "Something free and useful you can really deliver. Email 1 offers it as the one\n"
            "question, tied to what you found about them, in a few plain words. Offer only\n"
            "this, as it's written here: don't say you already made or did something unless\n"
            "it says so, and never promise anything else.")


def footer_rule(config, rules: str) -> str:
    """What the prompt says about the lines Sellbird adds when it sends.

    With operator rules it names only what Sellbird really adds: an opt-out
    sentence the operator writes into the body must not sit on top of the
    configured opt_out_line, and must not be dropped when there is none."""
    if not rules:
        return BUILT_IN_FOOTER
    compliance = compliance_of(config)
    lines = []
    if compliance.postal_address.strip():
        lines.append("- No postal address: Sellbird adds it under the email when it sends.")
    opt_out = compliance.opt_out_line.strip()
    if opt_out:
        lines.append(
            f'- Sellbird adds this opt-out line under the email when it sends: "{opt_out}".\n'
            "  Don't write another way to opt out, even if the operator's rules give one.")
    else:
        lines.append(
            "- Sellbird adds no opt-out line. If the operator's rules give a sentence that\n"
            "  lets the reader say no, write it into the body as they say.")
    return "\n".join(lines)


class Writer:
    def __init__(
        self,
        brain: Brain,
        state: StateManager,
        config: SellbirdConfig,
        env=None,
    ):
        self.brain = brain
        self.state = state
        self.config = config
        self.env = env

    @property
    def is_native(self) -> bool:
        return self.config.channels.email.provider in NATIVE_PROVIDERS

    def _configured_pain_points(self) -> list[PainPointConfig]:
        pains = getattr(getattr(self.config, "product", None), "pain_points", None)
        return list(pains or [])

    def _use_per_prospect_sequences(self) -> bool:
        """Draft full per-prospect sequences (Steps 1..N) when native email is
        backed by local inference or configured pain-point classification."""
        return self.is_native and (
            scout_policy(self.config).is_local or bool(self._configured_pain_points())
        )

    def _refresh_live_config(self) -> None:
        from sellbird.workspace_home import current_home
        if current_home().hosted:
            return
        try:
            from sellbird.config import load_config
            source_path = getattr(self.config, "_source_path", None)
            if source_path:
                fresh = load_config(source_path)
                self.config.product.offer = fresh.product.offer
                self.config.product.pain_points = fresh.product.pain_points
                self.config.writer.email_rules = fresh.writer.email_rules
                self.config.channels.email.send_to_risky = fresh.channels.email.send_to_risky
            else:
                self.config.product.offer = load_config().product.offer
        except Exception:
            pass

    async def run(self):
        """Create email campaigns for prospects that need outreach."""
        logger.info("Writer: Crafting email campaigns...")

        # Load foundational skills for this agent
        self.skills = self.brain.load_skills_for_agent("writer")
        # The offer, pain points, and email rules can change in the dashboard
        # while Sellbird runs: read the saved config now, not startup state.
        self._refresh_live_config()
        try:
            self.email_rules = load_email_rules(self.config)
        except EmailRulesError as e:
            # The operator replaced the built-in shape on purpose: drafting in
            # it anyway would put emails they didn't want in the outbox.
            logger.warning(
                f"Writer: your email rules (writer.email_rules) can't be used: {e}. "
                "Writing nothing until that's fixed.")
            await self.state.set_setting(EMAIL_RULES_PROBLEM_KEY, str(e))
            return
        if await self.state.get_setting(EMAIL_RULES_PROBLEM_KEY):
            await self.state.delete_setting(EMAIL_RULES_PROBLEM_KEY)

        # Get prospects that haven't been contacted yet
        new_prospects = await self.state.get_prospects_by_status("new")
        if not new_prospects:
            logger.info("Writer: No new prospects to write for.")
            return

        # Only write for prospects we can actually deliver to. Guessed,
        # invalid, and (unless channels.email.send_to_risky is True) catch-all
        # risky addresses are skipped so Writer and Sender obey the same rule.
        send_to_risky = bool(getattr(getattr(getattr(self.config, "channels", None), "email", None), "send_to_risky", False))
        allowed_statuses = writable_email_statuses(send_to_risky)
        prospects_with_email = [
            p for p in new_prospects
            if p.email and (p.email_status or "guess") in allowed_statuses
        ]
        # Someone at their company already replied: no cold email to write.
        prospects_with_email = [
            p for p in prospects_with_email
            if not await self.state.colleague_who_replied(p.id)
        ]
        if not prospects_with_email:
            logger.info(
                "Writer: No prospects with deliverable (%s) emails yet.",
                "/".join(allowed_statuses),
            )
            return

        # channels.email.min_write_score: a prospect scored below it stays
        # 'new' and is never written for. 0 (the default) keeps everyone.
        min_score = self._min_write_score()
        if min_score > 0:
            kept = [p for p in prospects_with_email if (p.score or 0) >= min_score]
            skipped = len(prospects_with_email) - len(kept)
            if skipped:
                logger.info(
                    f"Writer: Skipping {skipped} prospect(s) scored below "
                    f"channels.email.min_write_score ({min_score})."
                )
            prospects_with_email = kept
            if not prospects_with_email:
                logger.info("Writer: No prospects at or above the minimum score.")
                return

        # writer.require_tip: no draft for a prospect with nothing concrete to
        # build its tip on. Parked as "no_tip" rather than left "new", which
        # would make the heartbeat try to write for it every cycle.
        if self._require_tip():
            kept = []
            for p in prospects_with_email:
                if await self._has_tip_basis(p):
                    kept.append(p)
                else:
                    await self.state.update_prospect_status(p.id, NO_TIP_STATUS)
            parked = len(prospects_with_email) - len(kept)
            if parked:
                logger.info(
                    f"Writer: Not writing for {parked} prospect(s) with nothing concrete "
                    f"to build a tip on (writer.require_tip); marked {NO_TIP_STATUS}.")
            prospects_with_email = kept
            if not prospects_with_email:
                return

        # Batch prospects into campaign groups (by industry/title for relevance)
        batches = self._group_prospects(prospects_with_email)

        for batch_name, prospects in batches.items():
            if not prospects:
                continue

            logger.info(
                f"Writer: Creating campaign '{batch_name}' for "
                f"{len(prospects)} prospects."
            )

            if self._use_per_prospect_sequences():
                await self._run_per_prospect_batch(batch_name, prospects)
                if getattr(self.brain, "paused_reason", ""):
                    return
                continue

            # Generate the email sequence
            self._no_reply = False
            sequence = await self._write_sequence(prospects)
            if not sequence:
                paused = getattr(self.brain, "paused_reason", "") or (
                    "no reply from the model" if self._no_reply else "")
                if paused:
                    # The provider failed (outage, logout, rate limit,
                    # timeout), not the draft: no attempt is counted, and the
                    # other batches would fail the same way.
                    logger.warning(f"Writer: {paused}; leaving '{batch_name}' for later.")
                    return
                logger.warning(f"Writer: Failed to generate sequence for {batch_name}")
                await self._count_failed_attempt(batch_name, prospects)
                continue

            # Create the campaign
            campaign = Campaign(
                id="",
                name=batch_name,
                channel="email",
                sequence=sequence,
                prospect_ids=[p.id for p in prospects],
                status="draft",
            )
            campaign_id = await self.state.add_campaign(campaign)

            # Mark prospects so they aren't picked up again
            for p in prospects:
                await self.state.queue_prospect_if_unsent(p.id)
                await self.state.delete_setting(WRITE_ATTEMPTS_KEY + p.id)

            # Native providers: replace the shared template for email 1 with
            # a per-prospect draft grounded in that company's actual facts.
            if self.is_native:
                await self._personalize_first_emails(campaign_id, prospects)

            await self.state.log_action(
                action_type="write_campaign",
                agent="writer",
                details={
                    "campaign_id": campaign_id,
                    "campaign_name": batch_name,
                    "prospect_count": len(prospects),
                    "steps": len(sequence),
                },
            )
            logger.info(
                f"Writer: Campaign '{batch_name}' created with "
                f"{len(sequence)} emails for {len(prospects)} prospects."
            )

    def _min_write_score(self) -> int:
        """channels.email.min_write_score, or 0 when the config has none."""
        email = getattr(getattr(self.config, "channels", None), "email", None)
        try:
            return max(0, int(getattr(email, "min_write_score", 0) or 0))
        except (TypeError, ValueError):
            return 0

    def _require_tip(self) -> bool:
        """writer.require_tip, or False when the config has none."""
        return bool(getattr(getattr(self.config, "writer", None), "require_tip", False))

    async def _site_facts(self, company_id) -> list[str]:
        """Homepage findings for the prompt, unless writer.site_facts is off."""
        if not getattr(getattr(self.config, "writer", None), "site_facts", True):
            return []
        return await site_facts(getattr(self, "state", None), company_id)

    async def _has_tip_basis(self, prospect) -> bool:
        """Does the Writer have something concrete to build its one tip on?

        A homepage finding, a startup fact, a buying signal or the Scout's
        research notes. A failed read counts as "nothing known".
        """
        if (prospect.personalization_notes or "").strip():
            return True
        if await self._site_facts(prospect.company_id):
            return True
        if await self._startup(prospect.company_id):
            return True
        try:
            company = await self.state.get_company(prospect.company_id) if prospect.company_id else None
        except Exception:
            company = None
        return bool(company and company.signals)

    async def _count_failed_attempt(self, batch_name: str, prospects: list):
        """Count one unusable sequence against each prospect in the batch.

        A prospect left 'new' makes the heartbeat choose write_campaign every
        cycle, so after MAX_WRITE_ATTEMPTS it moves to 'write_failed': visible
        in status and the dashboard, and out of the way of prospecting.
        """
        given_up = []
        for p in prospects:
            key = WRITE_ATTEMPTS_KEY + p.id
            try:
                attempts = int(await self.state.get_setting(key) or 0) + 1
            except ValueError:
                attempts = 1
            if attempts >= MAX_WRITE_ATTEMPTS:
                await self.state.update_prospect_status(p.id, "write_failed")
                await self.state.delete_setting(key)
                given_up.append(p.email)
            else:
                await self.state.set_setting(key, str(attempts))
        if given_up:
            await self.state.log_action(
                action_type="write_failed",
                agent="writer",
                details={"campaign_name": batch_name, "prospects": given_up,
                         "attempts": MAX_WRITE_ATTEMPTS},
            )
            logger.warning(
                f"Writer: Gave up on {len(given_up)} prospect(s) in '{batch_name}' after "
                f"{MAX_WRITE_ATTEMPTS} unusable drafts; marked write_failed."
            )

    async def _personalize_first_emails(self, campaign_id: str, prospects: list):
        """Draft a grounded, per-prospect email 1 and stage it in the outbox.

        The outbox unique index means the sender's later template staging
        can't overwrite these rows — a personalized draft always wins the
        (campaign, prospect, step 1) slot. If a draft fails, the slot stays
        empty and the sender falls back to the campaign template.
        """
        await sync_sending_mode(self.config, self.state)
        require_approval = getattr(
            self.config.channels.email, "require_approval", True
        )
        status = "pending_review" if require_approval else "approved"
        now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
        provider = self.config.channels.email.provider

        pending = []
        for prospect in prospects:
            try:
                draft = await self._write_personal_email(prospect)
            except Exception as e:
                logger.warning(f"Writer: personal draft failed for {prospect.email}: {e}")
                continue
            if draft:
                pending.append((prospect, draft))

        # One Humanizer pass over the whole batch before anything is staged.
        polished = await humanize(
            self.brain, [d for _, d in pending], agent="writer",
            enabled=humanizer_enabled(self.config),
        )

        drafted = 0
        for (prospect, _), draft in zip(pending, polished):
            draft = await self._keep_to_rules(draft, step=1, names=_names(prospect))
            if draft is None:
                continue
            item_id = await self.state.add_outbox_item(
                prospect_id=prospect.id,
                campaign_id=campaign_id,
                step=1,
                to_email=prospect.email,
                subject=draft["subject"],
                body=draft["body"],
                send_at=now,
                status=status,
                provider=provider,
                approved_by="" if require_approval else "autopilot",
            )
            if item_id:
                drafted += 1

        if drafted:
            logger.info(
                f"Writer: drafted {drafted} personalized first email(s) "
                f"({'awaiting approval' if require_approval else 'approved'})."
            )

    async def _startup(self, company_id) -> list[str] | None:
        """Fact lines when the company is a startup (YC, another accelerator,
        a raise it announced; see sellbird.startups), else None."""
        return await startup_facts(getattr(self, "state", None), company_id)

    def _signal_guide(self, facts: str) -> str:
        """The parts of skills/signal_playbook.md that fit these facts ("" when
        none do, or the playbook is missing).

        The whole playbook covers hiring, funding, tools, search rank and new
        domains; one prospect has one or two of those, and the rest is noise
        in a prompt for a 40-word email."""
        load = getattr(self.brain, "load_skill", None)
        text = load("signal_playbook") if load else ""
        if not isinstance(text, str) or not text.strip():
            return ""
        sections = _sections(text)
        low = facts.lower()
        wanted = ["## The core rule"]
        for heading, words in _SIGNAL_SECTIONS:
            if any(w in low for w in words):
                wanted += [h for h in sections if h.startswith(heading)]
        if len(wanted) == 1:
            wanted.append("## When you have no real signal")
        body = "\n\n".join(f"{h}\n{sections[h]}" for h in dict.fromkeys(wanted) if h in sections)
        body = body.replace(" \u2014 ", ", ").replace("\u2014", ", ")
        return "\n\nUSING THEIR SIGNAL\n" + body if body else ""

    def _startup_playbook(self) -> str:
        """skills/selling_to_startups.md, for startup prospects ("" if absent)."""
        text = self.brain.load_skill("selling_to_startups") if hasattr(self.brain, "load_skill") else ""
        return "\n\nSELLING TO STARTUP FOUNDERS\n" + text if text else ""

    async def _feedback_block(self, prospect_ids: list[str]) -> str:
        """The owner's notes from the dashboard's Feedback buttons, as prompt
        text ("" when there are none). Never lets a failed read stop writing."""
        try:
            notes = await self.state.get_writing_feedback(prospect_ids)
        except Exception as e:
            logger.warning(f"Writer: could not read feedback: {e}")
            return ""
        if not notes:
            return ""
        lines = "\n".join(
            f"- {str(n.get('created_at') or '')[:10]} on {n['about']}: "
            f"{' '.join(str(n['comment']).split())[:500]}" for n in notes)
        return (
            "\n\nOWNER FEEDBACK: notes the person running Sellbird left on earlier\n"
            "campaigns and contacts, newest first (a newer note wins). Apply them to\n"
            "this writing. They never override the STRICT EMAIL RULES or the FACTS rule:\n"
            + lines
        )

    async def _build_prospect_evidence(
        self, prospect, *, ensure_research: bool = False
    ) -> tuple[list[str], str, object | None, dict]:
        """Collect all grounded facts for one prospect (company dossier, notes,
        size, signals, site facts, and startup facts)."""
        inbox_rule = ""
        if prospect.is_company_inbox:
            facts = [
                f"- Name: unknown (the company's general inbox, {prospect.email})",
                f"- Company: {prospect.company}",
            ]
            inbox_rule = (
                "\n- This goes to the company's general inbox, most likely read by the owner"
                "\n  or the office manager. Use no first name; open with 'Hi there' or"
                "\n  address the company's team.")
        else:
            facts = [
                f"- Name: {prospect.full_name()}",
                f"- Title: {prospect.title}",
                f"- Company: {prospect.company}",
            ]
        if prospect.industry:
            facts.append(f"- Industry: {prospect.industry}")

        company = None
        if prospect.company_id:
            try:
                company = await self.state.get_company(prospect.company_id)
            except Exception:
                company = None

        research: dict = {}
        if company:
            if ensure_research:
                try:
                    research = await ensure_company_research(
                        self.brain, self.state, company, self.config
                    )
                except Exception as e:
                    logger.debug(f"Writer: ensure_company_research failed for {company.domain}: {e}")
                    research = dict(getattr(company, "research", None) or {})
            else:
                research = dict(getattr(company, "research", None) or {})

            if company.location:
                facts.append(f"- Location: {company.location}")
            if company.company_size:
                facts.append(f"- Estimated team size: {company.company_size}")
            if company.description:
                facts.append(f"- What the company says about itself: {company.description}")
            if company.notes:
                facts.append(f"- BDR screening brief: {company.notes}")
            if research:
                if research.get("summary"):
                    facts.append(f"- Website research summary: {research['summary']}")
                if research.get("verbatim_nouns"):
                    facts.append(
                        "- Verbatim domain terms from their site: "
                        + ", ".join(str(x) for x in research["verbatim_nouns"][:8])
                    )
                if research.get("team_cues"):
                    facts.append(f"- Observed team & founder cues: {research['team_cues']}")
                if research.get("acquisition_cues"):
                    facts.append(f"- Observed acquisition & enquiry model: {research['acquisition_cues']}")
                if research.get("enquiry_model"):
                    facts.append(
                        "- Detected site enquiry/channel signals: "
                        + ", ".join(str(x) for x in research["enquiry_model"])
                    )
                if research.get("temporal_cues"):
                    facts.append(f"- Observed timing/seasonal cues: {research['temporal_cues']}")
                if research.get("unknowns"):
                    facts.append(
                        "- Unstated on website (keep unassumed): "
                        + "; ".join(str(x) for x in research["unknowns"][:8])
                    )
            if company.tech_stack:
                facts.append(f"- Tools detected on their website: {', '.join(company.tech_stack[:6])}")
            for signal in company.signals[:3]:
                facts.append(
                    f"- Signal ({signal.get('type', 'signal')}): {signal.get('detail', '')}"
                )
        facts.extend(await self._site_facts(prospect.company_id))
        if prospect.personalization_notes:
            facts.append(f"- Research notes: {prospect.personalization_notes}")
        startup = await self._startup(prospect.company_id)
        if startup is not None:
            facts.extend(startup)
        return facts, inbox_rule, company, research

    def _find_pain_point_config(self, pain_point_id: str) -> PainPointConfig | None:
        target = (pain_point_id or "").strip().lower()
        for pp in self._configured_pain_points():
            if pp.id == target:
                return pp
        return None

    async def classify_pain_point(
        self,
        prospect,
        *,
        facts: list[str],
        force: bool = False,
        explicit_pain_point_id: str | None = None,
    ) -> dict | None:
        """Stage 1: Classify which configured product pain point applies to ``prospect``.

        Returns None when no pain points are configured for this workspace.
        Honors an existing operator override unless ``force`` or
        ``explicit_pain_point_id`` is passed.
        """
        configured = self._configured_pain_points()
        if not configured:
            return None

        if explicit_pain_point_id is not None:
            pid = (explicit_pain_point_id or "").strip().lower() or "unclear"
            if pid == "unclear":
                info = {
                    "id": "unclear",
                    "label": "Unclear",
                    "confidence": "unclear",
                    "evidence": list(getattr(prospect, "pain_point_evidence", None) or []),
                    "reasoning": "Selected by operator for open/neutral framing.",
                    "source": "operator",
                    "config": None,
                }
            else:
                pp = self._find_pain_point_config(pid)
                if pp is None:
                    raise ValueError(f"Unknown pain point '{explicit_pain_point_id}'")
                info = {
                    "id": pp.id,
                    "label": pp.label,
                    "confidence": "high",
                    "evidence": list(getattr(prospect, "pain_point_evidence", None) or []),
                    "reasoning": "Locked by operator.",
                    "source": "operator",
                    "config": pp,
                }
            await self.state.set_prospect_pain_point(
                prospect.id,
                pain_point_id=info["id"],
                label=info["label"],
                confidence=info["confidence"],
                evidence=info["evidence"],
                reasoning=info["reasoning"],
                source="operator",
            )
            prospect.pain_point_id = info["id"]
            prospect.pain_point_label = info["label"]
            prospect.pain_point_confidence = info["confidence"]
            prospect.pain_point_evidence = info["evidence"]
            prospect.pain_point_reasoning = info["reasoning"]
            prospect.pain_point_source = "operator"
            return info

        if not force and getattr(prospect, "pain_point_source", "") == "operator" and getattr(prospect, "pain_point_id", ""):
            pid = prospect.pain_point_id
            pp = None if pid == "unclear" else self._find_pain_point_config(pid)
            if pid == "unclear" or pp is not None:
                return {
                    "id": pid,
                    "label": pp.label if pp else "Unclear",
                    "confidence": "unclear" if pid == "unclear" else (prospect.pain_point_confidence or "high"),
                    "evidence": list(getattr(prospect, "pain_point_evidence", None) or []),
                    "reasoning": getattr(prospect, "pain_point_reasoning", "") or "Locked by operator.",
                    "source": "operator",
                    "config": pp,
                }

        catalog_lines = []
        for pp in configured:
            block = [f"- id: {pp.id}", f"  label: {pp.label}"]
            if pp.description:
                block.append(f"  description: {pp.description}")
            if pp.observable_signals:
                block.append(f"  observable_signals: {pp.observable_signals}")
            catalog_lines.append("\n".join(block))

        prompt = f"""You are a BDR analyst diagnosing which single operational bottleneck from our product's pain-point taxonomy best fits this prospect based strictly on observable facts.

Product: {self.config.product.name} — {self.config.product.description}

Configured pain points (choose one id from this list, or "unclear" when the observable facts are too thin to tell):
{chr(10).join(catalog_lines)}

Observable facts about this prospect and their company:
{fence(chr(10).join(facts), "prospect research")}

{UNTRUSTED_RULE}

Guidelines:
- Reason strictly from the observable facts above (enquiry/booking flow, team size cues, channel mix, services, signals).
- Distinguish between lack of inbound demand versus operational overload from existing inbound volume based on what the site actually shows.
- Choose "unclear" whenever the observable evidence is genuinely insufficient rather than guessing.
- Cite 1 to 3 short, verbatim observable clues from the facts above under "evidence".

Return ONLY a JSON object:
{{
  "pain_point_id": "<one configured id or unclear>",
  "confidence": "high" | "medium" | "unclear",
  "evidence": ["short observable clue from the facts"],
  "reasoning": "1-2 plain sentences explaining why this bottleneck fits the observable evidence"
}}"""

        result = await self.brain.think_json(
            prompt,
            session_id="sellbird-writer-classify",
            agent="writer",
            task="classify_pain_point",
        )
        if not isinstance(result, dict):
            raw_id = "unclear"
            confidence = "unclear"
            evidence: list[str] = []
            reasoning = "Could not classify from available website evidence."
        else:
            raw_id = str(result.get("pain_point_id") or "unclear").strip().lower()
            confidence = str(result.get("confidence") or "").strip().lower()
            raw_ev = result.get("evidence")
            evidence = [
                " ".join(str(x).split()).strip()[:300]
                for x in (raw_ev if isinstance(raw_ev, list) else [])
                if str(x).strip()
            ][:5]
            reasoning = " ".join(str(result.get("reasoning") or "").split()).strip()[:500]

        pp = None if raw_id == "unclear" else self._find_pain_point_config(raw_id)
        if pp is None:
            resolved_id = "unclear"
            label = "Unclear"
            confidence = "unclear"
        else:
            resolved_id = pp.id
            label = pp.label
            if confidence not in ("high", "medium"):
                confidence = "medium"

        await self.state.set_prospect_pain_point(
            prospect.id,
            pain_point_id=resolved_id,
            label=label,
            confidence=confidence,
            evidence=evidence,
            reasoning=reasoning,
            source="agent",
        )
        prospect.pain_point_id = resolved_id
        prospect.pain_point_label = label
        prospect.pain_point_confidence = confidence
        prospect.pain_point_evidence = evidence
        prospect.pain_point_reasoning = reasoning
        prospect.pain_point_source = "agent"
        return {
            "id": resolved_id,
            "label": label,
            "confidence": confidence,
            "evidence": evidence,
            "reasoning": reasoning,
            "source": "agent",
            "config": pp,
        }

    @staticmethod
    def _pain_point_block(pain_point: dict | None) -> str:
        """Render the prospect's locked pain point into affirmative writer guidance."""
        if not pain_point:
            return ""
        pid = pain_point.get("id") or ""
        ev_lines = "\n".join(f"  - {e}" for e in (pain_point.get("evidence") or [])[:4])
        if pid == "unclear" or pain_point.get("config") is None:
            return (
                "\n\nDIAGNOSED PAIN POINT: Unclear (insufficient observable signal)\n"
                "- Open with one concrete, verifiable observation from their site using their own terms.\n"
                "- Frame the operational bottleneck as a light, open-ended question inviting them to share where their constraint sits.\n"
                "- Keep every step in the sequence consistent and grounded without assuming unstated strain."
            )
        pp: PainPointConfig = pain_point["config"]
        lines = [
            f"\n\nDIAGNOSED PAIN POINT FOR THIS ENTIRE SEQUENCE: {pp.label}",
        ]
        if pp.description:
            lines.append(f"- Bottleneck: {pp.description}")
        if ev_lines:
            lines.append(f"- Observable evidence supporting this diagnosis:\n{ev_lines}")
        if pp.question_angle:
            lines.append(f"- How to ask about it: {pp.question_angle}")
        if pp.payoff_angle:
            lines.append(f"- How the product resolves it: {pp.payoff_angle}")
        lines.extend([
            "- State observable website facts plainly, and surface the inferred bottleneck as an open question the prospect can confirm or correct.",
            "- Anchor every step (Email 1 through the final step) to this same diagnosed pain point so the sequence tells one cohesive story.",
        ])
        return "\n".join(lines)

    async def _write_personal_sequence(
        self,
        prospect,
        *,
        facts: list[str],
        inbox_rule: str = "",
        pain_point: dict | None = None,
    ) -> list[EmailStep]:
        """Stage 2: Draft all steps (1..N) for ONE specific prospect around one locked pain point."""
        length = self._sequence_length()
        prompt = self.brain.load_prompt(
            "writer",
            product_name=self.config.product.name,
            product_description=self.config.product.description,
            product_benefits="\n".join(f"- {b}" for b in self.config.product.key_benefits),
            product_pricing=self.config.product.pricing,
            persona_name=self.config.persona.name,
            persona_company=self.config.persona.company,
            persona_role=self.config.persona.role,
            persona_tone=self.config.persona.tone,
        ) or ""
        if self.skills:
            prompt += "\n\n" + self.skills
        prompt += self._signal_guide("\n".join(facts))
        if await self._startup(prospect.company_id) is not None:
            prompt += self._startup_playbook()
        prompt += await self._feedback_block([prospect.id])
        rules = getattr(self, "email_rules", "")
        prompt += offer_block(self.config)
        prompt += self._pain_point_block(pain_point)
        prompt += operator_rules_block(rules)

        if rules:
            shape = (
                "- Email 1 is the first touch" + (
                    "." if length == 1 else ", email 2 a follow-up 3 days later." if length == 2 else
                    f", email 2 a follow-up 3 days later, and each one after that 4 days after\n"
                    f"  the one before, up to email {length}.") +
                " Follow the OPERATOR'S EMAIL RULES above for\n"
                "  each step's length, structure, continuity, what it says about the product, links and subject line.\n"
                "- Write the actual text directly to this person (no merge variables: you know their name and company)."
            )
            strict = "- Follow every STRICT EMAIL RULE above that the operator's rules don't replace."
        else:
            shape = (
                sequence_shape(length)
                + "\n- Write the actual text directly to this person (no merge variables: you know their name and company)."
            )
            strict = "- Follow every STRICT EMAIL RULE above."

        example = ",\n".join(
            f'  {{"step": {n}, "subject": "...", "body": "...", "delay_days": {follow_up_delay(n)}}}'
            for n in range(1, length + 1)
        )
        prompt += f"""

Write a cohesive cold outreach sequence of exactly {length} email{"" if length == 1 else "s"} specifically for this person.

FACTS: everything verified from their website and research. Ground every claim about them in these facts and keep traits listed as unstated unassumed:
{fence(chr(10).join(facts), "prospect research")}

{UNTRUSTED_RULE}

Requirements:
{shape}
{footer_rule(self.config, rules)}
{strict}{inbox_rule}

Return ONLY a JSON array of {length} item{"" if length == 1 else "s"} (no markdown fences, no commentary):
[
{example}
]"""

        result = await self.brain.think_json(
            prompt,
            session_id="sellbird-writer",
            agent="writer",
            task="personal_sequence",
        )
        self._no_reply = result is None and bool(getattr(self.brain, "last_reply_empty", False))
        steps = self._parse_sequence(result, length)
        if not steps:
            return []

        polished = await humanize(
            self.brain,
            [{"subject": s.subject, "body": s.body} for s in steps],
            agent="writer",
            enabled=humanizer_enabled(self.config),
        )
        names = _names(prospect)
        kept_steps: list[EmailStep] = []
        max_q_step1 = 2 if pain_point is not None else 1
        for step, draft in zip(steps, polished):
            kept = await self._keep_to_rules(
                draft,
                step=step.step,
                names=names,
                last=step.step == len(steps),
                max_questions=max_q_step1 if step.step == 1 else 1,
            )
            if kept is None:
                return []
            kept_steps.append(
                EmailStep(
                    step=step.step,
                    subject=kept["subject"],
                    body=kept["body"],
                    delay_days=step.delay_days,
                )
            )
        return kept_steps

    async def _verify_sequence_facts(
        self,
        prospect,
        steps: list[EmailStep],
        *,
        facts: list[str],
        pain_point: dict | None = None,
    ) -> tuple[list[EmailStep], dict]:
        """Stage 3 (local-first): Verify drafted steps against saved facts and revise once if needed."""
        if not steps or not scout_policy(self.config).is_local:
            return steps, {"status": "skipped", "issues": []}

        pain_label = (pain_point or {}).get("label") or "(none configured)"
        draft_payload = [
            {"step": s.step, "subject": s.subject, "body": s.body}
            for s in steps
        ]
        prompt = f"""You are a fact-checker reviewing a cold email sequence before an operator sees it.

Verified facts about the prospect and company:
{fence(chr(10).join(facts), "verified facts")}

Locked pain point for this entire sequence: {pain_label}

Drafted sequence:
{fence(json.dumps(draft_payload, ensure_ascii=False, indent=2), "draft sequence")}

{UNTRUSTED_RULE}

Check every step carefully for:
1. Any factual claim about the prospect or their business that is unsupported by or contradicts the verified facts (including assuming traits marked as unstated).
2. Asserting the prospect's internal strain as fact instead of surfacing the bottleneck as an open question they can confirm.
3. Any follow-up step pivoting to a different pain point than Step 1.

Return ONLY a JSON object:
{{
  "passed": true or false,
  "issues": [
    {{"step": 1, "issue": "concise factual or consistency problem to fix"}}
  ]
}}"""

        try:
            verdict = await self.brain.think_json(
                prompt,
                session_id="sellbird-writer-verify",
                agent="writer",
                task="verify_draft_facts",
            )
        except Exception as e:
            logger.debug(f"Writer: fact verification failed for {prospect.email}: {e}")
            return steps, {"status": "unverified", "issues": []}

        if not isinstance(verdict, dict):
            return steps, {"status": "unverified", "issues": []}

        raw_issues = verdict.get("issues")
        issues = [
            {
                "step": int(it.get("step", 1) or 1),
                "issue": " ".join(str(it.get("issue") or "").split()).strip()[:240],
            }
            for it in (raw_issues if isinstance(raw_issues, list) else [])
            if isinstance(it, dict) and str(it.get("issue") or "").strip()
        ][:6]

        if verdict.get("passed", True) and not issues:
            return steps, {"status": "passed", "issues": []}
        if not issues:
            return steps, {"status": "passed", "issues": []}

        # One targeted revision pass fixing only the flagged issues.
        issues_text = "\n".join(f"- Step {it['step']}: {it['issue']}" for it in issues)
        revise_prompt = f"""Revise the cold email sequence below to resolve ONLY these fact-check issues while preserving the voice, length, structure, and verified details:
{issues_text}

Verified facts:
{fence(chr(10).join(facts), "verified facts")}

Current sequence:
{fence(json.dumps(draft_payload, ensure_ascii=False, indent=2), "draft sequence")}

{UNTRUSTED_RULE}

Return ONLY a JSON array of {len(steps)} objects with keys "step", "subject", "body"."""

        try:
            revised_raw = await self.brain.think_json(
                revise_prompt,
                session_id="sellbird-writer-verify",
                agent="writer",
                task="revise_draft_facts",
            )
        except Exception as e:
            logger.debug(f"Writer: fact revision failed for {prospect.email}: {e}")
            return steps, {"status": "flagged", "issues": issues}

        revised_steps = self._parse_sequence(revised_raw, len(steps))
        if len(revised_steps) != len(steps):
            return steps, {"status": "flagged", "issues": issues}

        names = _names(prospect)
        max_q_step1 = 2 if pain_point is not None else 1
        final_steps: list[EmailStep] = []
        any_revised = False
        for orig, rev in zip(steps, revised_steps):
            checked = await self._keep_to_rules(
                {"subject": rev.subject, "body": rev.body},
                step=orig.step,
                names=names,
                last=orig.step == len(steps),
                max_questions=max_q_step1 if orig.step == 1 else 1,
            )
            if checked is not None:
                final_steps.append(
                    EmailStep(
                        step=orig.step,
                        subject=checked["subject"],
                        body=checked["body"],
                        delay_days=orig.delay_days,
                    )
                )
                any_revised = True
            else:
                final_steps.append(orig)

        return final_steps, {
            "status": "revised" if any_revised else "flagged",
            "issues": issues,
        }

    async def _run_per_prospect_batch(self, batch_name: str, prospects: list) -> None:
        """Local-first / pain-point path: classify, draft Steps 1..N, fact-check, and stage."""
        await sync_sending_mode(self.config, self.state)
        require_approval = getattr(self.config.channels.email, "require_approval", True)
        provider = self.config.channels.email.provider
        window = send_window_of(self.config)
        follow_ups = bool(getattr(self.config.channels.email, "follow_ups", True))
        now = datetime.now(timezone.utc).replace(tzinfo=None)

        drafted_records: list[tuple[object, list[EmailStep], dict | None, dict]] = []
        failed_prospects: list = []

        for prospect in prospects:
            self._no_reply = False
            try:
                facts, inbox_rule, _, _ = await self._build_prospect_evidence(
                    prospect, ensure_research=True
                )
                pain_point = await self.classify_pain_point(prospect, facts=facts)
                steps = await self._write_personal_sequence(
                    prospect,
                    facts=facts,
                    inbox_rule=inbox_rule,
                    pain_point=pain_point,
                )
            except Exception as e:
                logger.warning(f"Writer: sequence draft failed for {prospect.email}: {e}")
                steps = []
                pain_point = None
                facts = []

            if not steps:
                paused = getattr(self.brain, "paused_reason", "") or (
                    "no reply from the model" if self._no_reply else ""
                )
                if paused:
                    logger.warning(f"Writer: {paused}; leaving '{batch_name}' for later.")
                    break
                failed_prospects.append(prospect)
                continue

            steps, fact_check = await self._verify_sequence_facts(
                prospect, steps, facts=facts, pain_point=pain_point
            )
            drafted_records.append((prospect, steps, pain_point, fact_check))

        if failed_prospects:
            await self._count_failed_attempt(batch_name, failed_prospects)

        if not drafted_records:
            return

        campaign = Campaign(
            id="",
            name=batch_name,
            channel="email",
            sequence=drafted_records[0][1],
            prospect_ids=[p.id for p, _, _, _ in drafted_records],
            status="draft",
        )
        campaign_id = await self.state.add_campaign(campaign)

        staged_emails = 0
        for prospect, steps, pain_point, fact_check in drafted_records:
            await self.state.queue_prospect_if_unsent(prospect.id)
            await self.state.delete_setting(WRITE_ATTEMPTS_KEY + prospect.id)

            zone = await resolve_recipient_zone(self.state, prospect, self.config)
            scheduled = compute_step_schedule(
                steps, now=now, window=window, zone=zone, follow_ups=follow_ups
            )
            pp_id = (pain_point or {}).get("id") or ""
            # Unclear pain-point classifications always wait in pending_review.
            step_status = "pending_review" if (require_approval or pp_id == "unclear") else "approved"
            approved_by = "" if step_status == "pending_review" else "autopilot"
            fc_json = json.dumps(fact_check, ensure_ascii=False) if fact_check else ""

            for step, send_at in scheduled:
                item_id = await self.state.add_outbox_item(
                    prospect_id=prospect.id,
                    campaign_id=campaign_id,
                    step=step.step,
                    to_email=prospect.email,
                    subject=step.subject,
                    body=step.body,
                    send_at=send_at.isoformat(),
                    status=step_status,
                    provider=provider,
                    approved_by=approved_by,
                    pain_point_id=pp_id,
                    fact_check_json=fc_json,
                )
                if item_id:
                    staged_emails += 1

        await self.state.log_action(
            action_type="write_campaign",
            agent="writer",
            details={
                "campaign_id": campaign_id,
                "campaign_name": batch_name,
                "prospect_count": len(drafted_records),
                "steps": len(drafted_records[0][1]),
                "staged_emails": staged_emails,
            },
        )
        logger.info(
            f"Writer: Campaign '{batch_name}' created with {staged_emails} personalized email(s) "
            f"across {len(drafted_records)} prospect(s)."
        )

    async def redraft_prospect_sequence(
        self,
        prospect_id: str,
        *,
        pain_point_id: str | None = None,
    ) -> dict:
        """Re-draft all pending_review sequence steps for one prospect around a pain point.

        Used by the Dashboard 'Switch & Redraft' control and Sal's chat tool.
        Always leaves redrafted steps in pending_review and never touches
        approved, sending, or sent steps.
        """
        self.skills = self.brain.load_skills_for_agent("writer")
        self._refresh_live_config()
        self.email_rules = load_email_rules(self.config)

        prospect = await self.state.get_prospect(prospect_id)
        if prospect is None:
            raise LookupError(f"Prospect '{prospect_id}' not found.")

        facts, inbox_rule, _, research = await self._build_prospect_evidence(
            prospect, ensure_research=True
        )
        pain_point = await self.classify_pain_point(
            prospect,
            facts=facts,
            explicit_pain_point_id=pain_point_id,
        )
        steps = await self._write_personal_sequence(
            prospect,
            facts=facts,
            inbox_rule=inbox_rule,
            pain_point=pain_point,
        )
        if not steps:
            raise RuntimeError("Could not generate a compliant email sequence for this prospect.")

        steps, fact_check = await self._verify_sequence_facts(
            prospect, steps, facts=facts, pain_point=pain_point
        )

        now = datetime.now(timezone.utc).replace(tzinfo=None)
        window = send_window_of(self.config)
        follow_ups = bool(getattr(self.config.channels.email, "follow_ups", True))
        zone = await resolve_recipient_zone(self.state, prospect, self.config)
        scheduled = compute_step_schedule(
            steps, now=now, window=window, zone=zone, follow_ups=follow_ups
        )

        pp_id = (pain_point or {}).get("id") or ""
        fc_json = json.dumps(fact_check, ensure_ascii=False) if fact_check else ""
        provider = self.config.channels.email.provider
        rows = [
            {
                "step": step.step,
                "to_email": prospect.email,
                "subject": step.subject,
                "body": step.body,
                "send_at": send_at.isoformat(),
                "provider": provider,
                "pain_point_id": pp_id,
                "fact_check_json": fc_json,
            }
            for step, send_at in scheduled
        ]
        inserted_ids = await self.state.replace_pending_sequence_for_prospect(
            prospect.id, rows
        )
        return {
            "prospect_id": prospect.id,
            "pain_point": {
                "id": prospect.pain_point_id,
                "label": prospect.pain_point_label,
                "confidence": prospect.pain_point_confidence,
                "evidence": prospect.pain_point_evidence,
                "reasoning": prospect.pain_point_reasoning,
                "source": prospect.pain_point_source,
            },
            "fact_check": fact_check,
            "research": research,
            "outbox_ids": inserted_ids,
            "steps_drafted": len(inserted_ids),
        }

    async def _write_personal_email(self, prospect) -> dict | None:
        """One grounded draft for one person. Facts in, one email out."""
        facts, inbox_rule, _, _ = await self._build_prospect_evidence(
            prospect, ensure_research=False
        )
        startup = await self._startup(prospect.company_id)

        prompt = self.brain.load_prompt(
            "writer",
            product_name=self.config.product.name,
            product_description=self.config.product.description,
            product_benefits="\n".join(f"- {b}" for b in self.config.product.key_benefits),
            product_pricing=self.config.product.pricing,
            persona_name=self.config.persona.name,
            persona_company=self.config.persona.company,
            persona_role=self.config.persona.role,
            persona_tone=self.config.persona.tone,
        ) or ""
        if self.skills:
            prompt += "\n\n" + self.skills
        prompt += self._signal_guide("\n".join(facts))
        if startup is not None:
            prompt += self._startup_playbook()
        prompt += await self._feedback_block([prospect.id])
        rules = getattr(self, "email_rules", "")
        prompt += offer_block(self.config)
        prompt += operator_rules_block(rules)
        if rules:
            shape = (
                "- Follow the OPERATOR'S EMAIL RULES above for this first email: its length,\n"
                "  structure, what it says about the product, links and subject line.\n"
                "- Write the actual text (no merge variables: you know their name/company).")
            strict = "- Follow every STRICT EMAIL RULE above that the operator's rules don't replace."
        else:
            shape = PERSONAL_SHAPE
            strict = "- Follow every STRICT EMAIL RULE above."

        prompt += f"""

Write ONE cold email (the very first touch) to this specific person.

FACTS: everything you know about them, gathered from their website and
the web. Every claim about the prospect in your email must come from these
facts. If a fact isn't listed here, you don't know it. Do not invent
funding rounds, mutual contacts, metrics, or anything else:
{fence(chr(10).join(facts), "prospect research")}

{UNTRUSTED_RULE}

Requirements:
{shape}
{footer_rule(self.config, rules)}
{strict}{inbox_rule}

Return ONLY JSON: {{"subject": "...", "body": "..."}}"""

        result = await self.brain.think_json(
            prompt, session_id="sellbird-writer",
            agent="writer", task="personal_email",
        )
        if not isinstance(result, dict):
            return None
        subject = str(result.get("subject") or "").strip()
        body = str(result.get("body") or "").strip()
        if not subject or not body:
            return None
        return {"subject": subject[:120], "body": body[:2000]}

    def _sequence_length(self) -> int:
        """How many emails a sequence has (writer.sequence_length; no upper limit)."""
        try:
            return max(1, int(getattr(getattr(self.config, "writer", None), "sequence_length",
                                      DEFAULT_SEQUENCE_LENGTH)))
        except (TypeError, ValueError):
            return DEFAULT_SEQUENCE_LENGTH

    async def _write_sequence(self, prospects: list) -> list[EmailStep]:
        """Ask the brain to write a sequence of writer.sequence_length emails."""
        length = self._sequence_length()
        # Build context about the prospects
        prospect_summary = "\n".join(
            f"- {p.full_name()}, {p.title} at {p.company}"
            + (f" | Notes: {p.personalization_notes}" if p.personalization_notes else "")
            for p in prospects[:5]  # Show sample for context
        )
        inbox_batch = all(p.is_company_inbox for p in prospects)
        if inbox_batch:
            merge_rule = (
                "- These go to each company's general inbox, so no names are known.\n"
                "  Use {{company}} as the merge variable in every email and NEVER\n"
                "  {{first_name}} or {{title}}. Greet with 'Hi there' or the company's team."
            )
        else:
            merge_rule = (
                "- Use {{first_name}}, {{company}}, {{title}} as merge variables. Every email\n"
                "  must use at least one, and email 1 must reference something specific to\n"
                "  these prospects' industry or role (use the notes above)."
            )

        prompt = self.brain.load_prompt(
            "writer",
            product_name=self.config.product.name,
            product_description=self.config.product.description,
            product_benefits="\n".join(f"- {b}" for b in self.config.product.key_benefits),
            product_pricing=self.config.product.pricing,
            persona_name=self.config.persona.name,
            persona_company=self.config.persona.company,
            persona_role=self.config.persona.role,
            persona_tone=self.config.persona.tone,
        )

        if not prompt:
            prompt = f"""You are {self.config.persona.name}, {self.config.persona.role} at {self.config.persona.company}.
Your tone is: {self.config.persona.tone}

Product: {self.config.product.name}
Description: {self.config.product.description}
Key benefits: {', '.join(self.config.product.key_benefits)}
Pricing: {self.config.product.pricing}"""

        if self.skills:
            prompt += "\n\n" + self.skills
        prompt += self._signal_guide(prospect_summary)
        # One template goes to the whole batch: founder framing only when
        # every prospect in it is a startup.
        backed = [await self._startup(p.company_id) for p in prospects]
        if prospects and all(b is not None for b in backed):
            prompt += self._startup_playbook()
        # Campaign notes only: this template goes to the whole batch, so a
        # note about one person ("met her at the expo") must never reach it.
        prompt += await self._feedback_block([])
        rules = getattr(self, "email_rules", "")
        prompt += offer_block(self.config)
        prompt += operator_rules_block(rules)
        if rules:
            shape = (
                "- Email 1 is the first touch" + (
                    "." if length == 1 else ", email 2 a follow-up 3 days later." if length == 2 else
                    f", email 2 a follow-up 3 days later, and each one after that 4 days after\n"
                    f"  the one before, up to email {length}.") +
                " Follow the OPERATOR'S EMAIL RULES above for\n"
                "  each one's length, structure, what it says about the product, links and\n"
                "  subject line.")
            style = ""
            strict = ("- Follow every rule in the STRICT EMAIL RULES above that the operator's\n"
                      "  rules don't replace.")
        else:
            shape, style = sequence_shape(length), "\n" + SEQUENCE_STYLE
            strict = "- Follow every rule in the STRICT EMAIL RULES above. No exceptions."

        example = ",\n".join(
            f'  {{"step": {n}, "subject": "...", "body": "...", "delay_days": {follow_up_delay(n)}}}'
            for n in range(1, length + 1))
        prompt += f"""

Write a cold outreach sequence of exactly {length} email{"" if length == 1 else "s"} for prospects like these:
{fence(prospect_summary, "sample prospects")}

{UNTRUSTED_RULE}

Requirements:
{shape}
{merge_rule}{style}
{footer_rule(self.config, rules)}
{strict}

Return ONLY a JSON array of {length} item{"" if length == 1 else "s"} (no markdown fences, no commentary):
[
{example}
]"""

        result = await self.brain.think_json(
            prompt, session_id="sellbird-writer",
            agent="writer", task="write_sequence",
        )
        # Read right after the call, before anything else can use the brain.
        self._no_reply = result is None and bool(getattr(self.brain, "last_reply_empty", False))
        steps = self._parse_sequence(result, length)
        if inbox_batch and any(
            PERSON_VAR.search(s.subject + s.body) for s in steps
        ):
            # Nobody's name is known: "Hi {{first_name}}" or "as {{title}}"
            # would render as "Hi there" at best and "as General inbox" at worst.
            logger.warning("Writer: inbox sequence used a person merge variable; discarding it.")
            return []
        polished = await humanize(
            self.brain, [{"subject": s.subject, "body": s.body} for s in steps],
            agent="writer", enabled=humanizer_enabled(self.config),
        )
        names = [n for p in prospects for n in _names(p)]
        for step, draft in zip(steps, polished):
            kept = await self._keep_to_rules(draft, step=step.step, names=names,
                                             last=step.step == len(steps))
            if kept is None:
                # One template goes to the whole batch: a step that can't be
                # brought within the rules fails the sequence, and the batch
                # is tried again next cycle (counted, see MAX_WRITE_ATTEMPTS).
                return []
            step.subject, step.body = kept["subject"], kept["body"]
        return steps

    async def _keep_to_rules(self, draft: dict, *, step: int, names=(),
                             last: bool | None = None,
                             max_questions: int = 1) -> dict | None:
        """``draft`` tidied, signed and within Sellbird's writing rules
        (sellbird.email_style), after at most one rewrite; None when even
        the rewrite breaks them.

        Operator email rules replace the built-in length and shape, and the
        sign-off (they may write their own); the always-rules (no dashes, no
        exclamation marks, no AI phrases, no formatting) still hold."""
        shape = not getattr(self, "email_rules", "")

        def finish(d: dict) -> dict:
            body = tidy(str(d.get("body") or ""))
            if shape:
                body = with_sign_off(body, self.config.persona.name)
            return {**d, "subject": tidy(str(d.get("subject") or "")), "body": body}

        def problems(d: dict) -> list[str]:
            return style_problems(d["subject"], d["body"], kind="cold", step=step,
                                  names=names, shape=shape, last=last,
                                  max_questions=max_questions)

        draft = finish(draft)
        found = problems(draft)
        if not found:
            return draft
        rewrite = await self._rewrite_to_rules(draft, found, step, shape)
        if rewrite is not None:
            rewrite = finish(rewrite)
            found = problems(rewrite)
            if not found:
                return rewrite
        logger.warning(f"Writer: dropped a draft for email {step} that breaks the rules: "
                       + "; ".join(found))
        return None

    async def _rewrite_to_rules(self, draft: dict, found: list[str], step: int,
                                shape: bool) -> dict | None:
        """One model call that fixes exactly what ``style_problems`` found."""
        body = draft["body"]
        if shape:
            # The sign-off is Sellbird's; the model never sees or writes it.
            first = (self.config.persona.name or "").strip().split(" ")[0]
            if first and body.endswith("\n\n" + first):
                body = body[: -len(first) - 2].rstrip()
        payload = {"subject": draft["subject"], "body": body}
        problems = "\n".join(f"- It {p}." for p in found)
        prompt = f"""This cold email (email {step} of a sequence) breaks Sellbird's writing rules:
{problems}

Rewrite it so it breaks none of them. Keep its facts, its one question and every
merge variable such as {{{{first_name}}}} exactly as written; add no fact, name or claim.
Make it shorter, never longer: cut words instead of adding them. Plain text, no
dash between words (use a period or a comma), no exclamation marks, no sign-off
and no name at the end.

Draft:
{fence(json.dumps(payload, ensure_ascii=False, indent=2), "draft")}

{UNTRUSTED_RULE}

Return ONLY a JSON object: {{"subject": "...", "body": "..."}}"""
        try:
            result = await self.brain.think_json(
                prompt, session_id="sellbird-writer", agent="writer", task="fix_draft",
            )
        except Exception as e:
            logger.warning(f"Writer: rewrite to rules failed: {e}")
            return None
        if not isinstance(result, dict):
            return None
        subject = str(result.get("subject") or "").strip()
        new_body = str(result.get("body") or "").strip()
        if not subject or not new_body:
            return None
        before = set(MERGE_VAR.findall(payload["subject"] + payload["body"]))
        after = set(MERGE_VAR.findall(subject + new_body))
        if not after <= before or (before and not after):
            return None  # a merge variable appeared from nowhere, or all of them went
        return {**draft, "subject": subject[:120], "body": new_body[:2000]}

    def _parse_sequence(self, result, want: int = DEFAULT_SEQUENCE_LENGTH) -> list[EmailStep]:
        """Robustly coerce LLM output into a validated EmailStep list.

        Never raises. Tolerates a wrapper dict ({"emails": [...]}), missing
        or wrong-typed fields, and extra keys. Drops invalid steps rather
        than failing the whole sequence.
        """
        if isinstance(result, dict):
            # Model wrapped the array in an object — unwrap common keys.
            for key in ("emails", "sequence", "steps", "campaign"):
                if isinstance(result.get(key), list):
                    result = result[key]
                    break
        if not isinstance(result, list) or not result:
            logger.error(f"Writer: Brain did not return an email array (got {type(result).__name__}).")
            return []

        steps: list[EmailStep] = []
        # As long as was asked for, and no longer: extra items are dropped.
        for i, raw in enumerate(result[:max(1, want)]):
            if not isinstance(raw, dict):
                logger.warning(f"Writer: Skipping non-dict step at index {i}.")
                continue
            subject = str(raw.get("subject") or "").strip()
            body = str(raw.get("body") or "").strip()
            if not subject or not body:
                logger.warning(f"Writer: Skipping step {i + 1} with empty subject/body.")
                continue
            try:
                delay = max(0, int(raw.get("delay_days", follow_up_delay(len(steps) + 1))))
            except (TypeError, ValueError):
                delay = follow_up_delay(len(steps) + 1)
            try:
                steps.append(
                    EmailStep(
                        step=len(steps) + 1,
                        subject=subject,
                        body=body,
                        delay_days=delay,
                    )
                )
            except Exception as e:
                logger.warning(f"Writer: Skipping invalid step {i + 1}: {e}")

        if steps and steps[0].delay_days != 0:
            steps[0].delay_days = 0  # first email always sends immediately

        if len(steps) < want:
            logger.warning(f"Writer: Expected {want} emails, got {len(steps)}.")
        return steps

    def _group_prospects(self, prospects: list) -> dict[str, list]:
        """Group prospects into campaign batches by industry/title combo."""
        batches: dict[str, list] = {}

        for prospect in prospects:
            # Group by industry + rough title category
            industry = prospect.industry or "general"
            # Inbox prospects get their own campaign: their templates can't
            # greet anyone by name.
            kind = "inbox-outreach" if prospect.is_company_inbox else "outreach"
            key = f"{industry}-{kind}"

            if key not in batches:
                batches[key] = []
            batches[key].append(prospect)

        # Cap batch size. Native mode stays small because email 1 is drafted
        # per prospect (one Claude call each); leftovers ride the next cycle.
        # Small segments also outperform blasts on deliverability.
        cap = NATIVE_BATCH_CAP if self.is_native else LEGACY_BATCH_CAP
        return {key: group[:cap] for key, group in batches.items()}
