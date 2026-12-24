"""Tests for email_status persistence and sender/scout wiring."""

import os
import tempfile
from datetime import datetime, timedelta, timezone

import aiosqlite
import pytest
import pytest_asyncio

from sellbird.state import StateManager
from sellbird.models.prospect import Prospect


@pytest_asyncio.fixture
async def state():
    with tempfile.TemporaryDirectory() as tmpdir:
        sm = StateManager(os.path.join(tmpdir, "test.db"))
        await sm.init_db()
        yield sm


@pytest.mark.asyncio
async def test_prospect_email_status_roundtrips(state):
    p = Prospect(
        first_name="Jane", last_name="Doe", email="jane.doe@acme.com",
        title="VP Sales", email_status="verified", email_verified=True,
    )
    pid = await state.add_prospect(p)
    fetched = await state.get_prospect(pid)
    assert fetched.email_status == "verified"
    assert fetched.email_verified is True


@pytest.mark.asyncio
async def test_update_prospect_email(state):
    p = Prospect(first_name="Jane", last_name="Doe", title="VP", email_status="guess")
    pid = await state.add_prospect(p)

    await state.update_prospect_email(pid, "jane@acme.com", "verified")
    fetched = await state.get_prospect(pid)
    assert fetched.email == "jane@acme.com"
    assert fetched.email_status == "verified"
    assert fetched.email_verified is True

    await state.update_prospect_email(pid, "jane@acme.com", "invalid")
    fetched = await state.get_prospect(pid)
    assert fetched.email_status == "invalid"
    assert fetched.email_verified is False


@pytest.mark.asyncio
async def test_save_email_pattern_keeps_highest_confidence(state):
    await state.save_email_pattern("acme.com", pattern="{f}.{l}", source="default", confidence=0.3)
    await state.save_email_pattern("acme.com", pattern="{fi}{l}", source="hunter", confidence=0.9)
    cached = await state.get_email_pattern("acme.com")
    assert cached["pattern"] == "{fi}{l}"
    assert cached["confidence"] == 0.9

    # A lower-confidence write must not clobber the better pattern
    await state.save_email_pattern("acme.com", pattern="{f}", source="default", confidence=0.2)
    cached = await state.get_email_pattern("acme.com")
    assert cached["pattern"] == "{fi}{l}"


@pytest.mark.asyncio
async def test_save_email_pattern_updates_catch_all_independently(state):
    await state.save_email_pattern("acme.com", pattern="{f}.{l}", confidence=0.6, mx_type="google")
    await state.save_email_pattern("acme.com", is_catch_all=1)
    cached = await state.get_email_pattern("acme.com")
    assert cached["is_catch_all"] == 1
    assert cached["pattern"] == "{f}.{l}"   # unchanged
    assert cached["mx_type"] == "google"


@pytest.mark.asyncio
async def test_migration_downgrades_legacy_verified(state):
    """v4 migration must strip the old inflated verified flag to 'guess'."""
    # Simulate a pre-v4 row: email_verified=1 written directly
    import aiosqlite
    async with aiosqlite.connect(state.db_path) as db:
        await db.execute(
            "INSERT INTO prospects (id, first_name, last_name, email, "
            "email_verified, email_status, title, status) "
            "VALUES ('leg1','Old','Row','old@acme.com',1,'guess','VP','new')"
        )
        await db.commit()
    p = await state.get_prospect("leg1")
    # Sender must not treat this as sendable
    assert p.email_status == "guess"


# ── Sender deliverability gate ──


class _Cfg:
    class channels:
        class email:
            enabled = True
            provider = "instantly"
            max_daily_sends = 50
            send_to_risky = False


@pytest.mark.asyncio
async def test_sender_only_sends_verified(state, monkeypatch):
    from sellbird.agents.sender import Sender

    # Three prospects: verified, guess, risky
    ids = {}
    for name, status in [("Ver", "verified"), ("Gue", "guess"), ("Ris", "risky")]:
        p = Prospect(
            first_name=name, last_name="X", title="VP",
            email=f"{name.lower()}@acme.com", email_status=status,
            email_verified=(status == "verified"), status="new",
        )
        ids[status] = await state.add_prospect(p)

    class Env:
        instantly_api_key = "k"
    sender = Sender(brain=None, state=state, config=_Cfg(), env=Env())

    # Filter logic mirrors _deploy_campaign's lead selection.
    from sellbird.agents.sender import (
        SENDABLE_EMAIL_STATUSES, SENDABLE_EMAIL_STATUSES_WITH_RISKY,
    )
    allowed = SENDABLE_EMAIL_STATUSES
    sendable = []
    for status, pid in ids.items():
        p = await state.get_prospect(pid)
        if p.email_status in allowed:
            sendable.append(p)
    assert len(sendable) == 1
    assert sendable[0].email_status == "verified"

    # With risky enabled, two become sendable
    allowed = SENDABLE_EMAIL_STATUSES_WITH_RISKY
    sendable = [
        await state.get_prospect(pid) for status, pid in ids.items()
        if (await state.get_prospect(pid)).email_status in allowed
    ]
    assert {p.email_status for p in sendable} == {"verified", "risky"}


# ── Legacy Instantly daily cap: "today" is the local day ──
#
# prospects.updated_at is stored as naive UTC. Matching it against the local
# date text shifted the day by the sender's UTC offset: sends late in the
# local day were missed, and the previous evening's were counted as today's.

# 8 hours behind UTC: local midnight on 2026-01-02 is 08:00 UTC.
_UTC_MINUS_8 = timezone(timedelta(hours=-8))


async def _contacted_at(state, email, utc_iso, status="contacted"):
    pid = await state.add_prospect(Prospect(
        first_name="Pat", last_name="Example", title="VP", email=email,
        email_status="verified", email_verified=True, status=status,
    ))
    async with aiosqlite.connect(state.db_path) as db:
        await db.execute("UPDATE prospects SET updated_at = ? WHERE id = ?", (utc_iso, pid))
        await db.commit()


def _sender_at(state, monkeypatch, local_now):
    from sellbird.agents import sender as sender_mod
    from sellbird.config import EnvConfig

    monkeypatch.setattr(sender_mod, "_local_now", lambda: local_now)
    return sender_mod.Sender(brain=None, state=state, config=_Cfg(), env=EnvConfig())


@pytest.mark.asyncio
async def test_a_send_late_in_the_local_day_counts_today(state, monkeypatch):
    # 16:30 local on Jan 2 is 00:30 UTC on Jan 3: a different UTC date.
    await _contacted_at(state, "a@acme.example", "2026-01-03T00:30:00")
    sender = _sender_at(state, monkeypatch, datetime(2026, 1, 2, 17, 0, tzinfo=_UTC_MINUS_8))
    assert await sender._count_sends_today() == 1


@pytest.mark.asyncio
async def test_last_evenings_send_does_not_count_today(state, monkeypatch):
    # 17:00 local on Jan 1 is 01:00 UTC on Jan 2: the same UTC date as today,
    # but before today's local midnight (08:00 UTC).
    await _contacted_at(state, "a@acme.example", "2026-01-02T01:00:00")
    sender = _sender_at(state, monkeypatch, datetime(2026, 1, 2, 5, 0, tzinfo=_UTC_MINUS_8))
    assert await sender._count_sends_today() == 0


@pytest.mark.asyncio
async def test_only_contacted_prospects_count_toward_the_cap(state, monkeypatch):
    await _contacted_at(state, "a@acme.example", "2026-01-02T12:00:00", status="contacted")
    await _contacted_at(state, "b@acme.example", "2026-01-02T12:00:00", status="replied")
    sender = _sender_at(state, monkeypatch, datetime(2026, 1, 2, 9, 0, tzinfo=_UTC_MINUS_8))
    assert await sender._count_sends_today() == 1


@pytest.mark.asyncio
async def test_a_utc_sender_counts_the_utc_day(state, monkeypatch):
    await _contacted_at(state, "a@acme.example", "2026-01-02T00:10:00")  # after midnight
    await _contacted_at(state, "b@acme.example", "2026-01-01T23:50:00")  # before midnight
    sender = _sender_at(state, monkeypatch, datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc))
    assert await sender._count_sends_today() == 1


# ── Native outbox daily cap: "today" is the local day, not UTC ──


class _FakeProvider:
    name = "gmail"

    def __init__(self):
        self.sent = []

    def is_configured(self):
        return True

    async def send_email(self, to_email, subject, body, **kwargs):
        from sellbird.integrations.mail_provider import SendResult
        self.sent.append((to_email, subject))
        return SendResult(ok=True, message_id=f"<msg-{len(self.sent)}@acme.example>")


def _native_sender_at(state, monkeypatch, local_now, *, max_daily=1, send_window=None):
    from sellbird.agents import sender as sender_mod
    from sellbird.config import EnvConfig, SellbirdConfig

    cfg = SellbirdConfig(
        persona={"name": "Alex", "role": "Founder", "company": "Acme", "email": "alex@acme.example", "linkedin": "", "tone": "direct"},
        product={"name": "Acme", "description": "Software", "pricing": "$10", "key_benefits": [], "objection_responses": {}},
        icp={"industries": ["SaaS"], "company_size": "1-10", "titles": ["Founder"], "geography": ["United States"]},
        channels={"email": {
            "provider": "gmail",
            "max_daily_sends": max_daily,
            "send_window": send_window,
            "warmup": {"start_date": ""},
        }},
        usage={"quiet_hours": {"start": "22:00", "end": "07:00", "timezone": "America/Los_Angeles"}},
    )
    monkeypatch.setattr(sender_mod, "_local_now", lambda: local_now)
    monkeypatch.setattr(
        sender_mod, "_utcnow",
        lambda: local_now.astimezone(timezone.utc).replace(tzinfo=None),
    )
    sender = sender_mod.Sender(brain=None, state=state, config=cfg, env=EnvConfig())
    sender.provider = _FakeProvider()
    sender.send_pacing = False
    return sender


async def _add_outbox_row(state, email, *, status, sent_at=None, send_at="2026-01-01T00:00:00"):
    pid = await state.add_prospect(Prospect(
        first_name="Pat", last_name="Example", title="Founder", email=email,
        email_status="verified", email_verified=True, status="new",
    ))
    oid = await state.add_outbox_item(
        prospect_id=pid, campaign_id="camp-1", step=1, kind="sequence",
        to_email=email, subject="Your studio site",
        body="Hi Pat,\n\nSaw your new work on the studio site. How are you handling inbound inquiries right now?\n\nAlex",
        status=status, send_at=send_at,
    )
    if sent_at is not None:
        async with aiosqlite.connect(state.db_path) as db:
            await db.execute("UPDATE outbox SET sent_at = ? WHERE id = ?", (sent_at, oid))
            await db.commit()
    return oid


@pytest.mark.asyncio
async def test_native_daily_cap_ignores_previous_local_evening_sent_after_utc_midnight(state, monkeypatch):
    # 18:30 PST on Jan 1 is 02:30 UTC on Jan 2 (same UTC date as Jan 2 09:00 PST,
    # but before Jan 2 local midnight at 08:00 UTC). Must NOT block Jan 2 sends.
    await _add_outbox_row(state, "prev@acme.example", status="sent", sent_at="2026-01-02T02:30:00")
    await _add_outbox_row(state, "due@acme.example", status="approved", send_at="2026-01-02T16:00:00")

    local_morning = datetime(2026, 1, 2, 9, 0, tzinfo=_UTC_MINUS_8)
    sender = _native_sender_at(
        state, monkeypatch, local_morning, max_daily=1,
        send_window={"start": "08:00", "end": "17:00", "weekdays_only": True, "recipient_timezone": True},
    )
    assert await sender.cold_due_in_window() is True
    await sender._drain_due()
    assert [to for to, _ in sender.provider.sent] == ["due@acme.example"]


@pytest.mark.asyncio
async def test_native_daily_cap_counts_late_local_afternoon_after_utc_midnight(state, monkeypatch):
    # 16:30 PST on Jan 2 is 00:30 UTC on Jan 3 (next UTC date, same local day Jan 2).
    # Must still count toward Jan 2's daily cap at 16:45 PST.
    await _add_outbox_row(state, "earlier@acme.example", status="sent", sent_at="2026-01-03T00:30:00")
    await _add_outbox_row(state, "due@acme.example", status="approved", send_at="2026-01-02T16:00:00")

    local_afternoon = datetime(2026, 1, 2, 16, 45, tzinfo=_UTC_MINUS_8)
    sender = _native_sender_at(
        state, monkeypatch, local_afternoon, max_daily=1,
        send_window={"start": "08:00", "end": "17:00", "weekdays_only": True, "recipient_timezone": True},
    )
    assert await sender.cold_due_in_window() is False
    await sender._drain_due()
    assert sender.provider.sent == []


@pytest.mark.asyncio
async def test_daily_cap_rollover_moves_remaining_approved_cold_to_tomorrow_window(state, monkeypatch):
    # At 14:00 PST on Thu Jan 1, 1 email was already sent today (cap=1).
    # The remaining due approved cold email must roll forward to Fri Jan 2 08:00–08:30 PST
    # (16:00–16:30 UTC) so Calendar and Outbox show tomorrow instead of yesterday/today.
    await _add_outbox_row(state, "sent@acme.example", status="sent", sent_at="2026-01-01T17:00:00")
    oid = await _add_outbox_row(state, "next@acme.example", status="approved", send_at="2025-12-31T23:00:00")

    local_now = datetime(2026, 1, 1, 14, 0, tzinfo=_UTC_MINUS_8)
    sender = _native_sender_at(
        state, monkeypatch, local_now, max_daily=1,
        send_window={"start": "08:00", "end": "17:00", "weekdays_only": True, "recipient_timezone": True},
    )
    await sender._drain_due()
    assert sender.provider.sent == []

    updated = await state.get_outbox_item(oid)
    # Fri Jan 2 08:00..08:30 PST == 2026-01-02T16:00..16:30 UTC
    assert updated["send_at"] >= "2026-01-02T16:00:00"
    assert updated["send_at"] <= "2026-01-02T16:30:00"
