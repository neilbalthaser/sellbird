"""Shared sequence scheduling helper used by both Writer and Sender.

Keeps delay-day accumulation, follow-up gating, and recipient send-window
alignment in one place so per-prospect drafted sequences and template-staged
sequences follow identical timing rules.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from sellbird.config import operator_timezone, send_window_of
from sellbird.send_window import next_send_time, recipient_zone

logger = logging.getLogger("sellbird.sequence_staging")


async def resolve_recipient_zone(state, prospect, config, *, country: str = "") -> str:
    """Best-effort recipient IANA timezone for send-window scheduling."""
    window = send_window_of(config)
    if window is None:
        return ""
    if window.recipient_timezone and prospect is not None:
        try:
            zone = await recipient_zone(state, prospect, config, country)
            if zone:
                return zone
        except Exception as e:
            logger.debug(
                "sequence_staging: zone lookup failed for %s (%s); using operator timezone.",
                getattr(prospect, "email", "?"),
                e,
            )
    return operator_timezone(config)


def compute_step_schedule(
    steps: list[Any],
    *,
    now: datetime,
    window=None,
    zone: str = "",
    follow_ups: bool = True,
) -> list[tuple[Any, datetime]]:
    """Return ``[(step_obj, send_at_utc), ...]`` for every stageable step."""
    scheduled: list[tuple[Any, datetime]] = []
    cumulative_days = 0
    for item in steps:
        if isinstance(item, dict):
            step_num = int(item.get("step", 1) or 1)
            delay_days = int(item.get("delay_days", 0) or 0)
        else:
            step_num = int(getattr(item, "step", 1) or 1)
            delay_days = int(getattr(item, "delay_days", 0) or 0)
        if step_num > 1 and not follow_ups:
            continue
        cumulative_days += max(0, delay_days)
        send_at = now + timedelta(days=cumulative_days)
        if window is not None:
            send_at = next_send_time(send_at, zone, window)
        scheduled.append((item, send_at))
    return scheduled


def _parse_utc_naive(value: Any) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


async def align_outbox_schedule(
    state,
    config,
    *,
    now: datetime | None = None,
    earliest: datetime | None = None,
    statuses: tuple[str, ...] = ("pending_review", "approved"),
    prospect_id: str | None = None,
    item_ids: list[str] | None = None,
    items: list[dict] | None = None,
) -> int:
    """Align unsent cold outbox rows' ``send_at`` to ``earliest`` (default ``now``)
    and ``channels.email.send_window`` when configured.

    Keeps Outbox and Calendar on one single source of truth (``outbox.send_at``)
    whenever Sending hours change, overdue drafts are approved, or the daily
    send cap rolls remaining ready cold emails to the next local day.
    Never touches replies or sent/cancelled/failed rows.
    """
    ref_now = now if now is not None else datetime.now(timezone.utc).replace(tzinfo=None)
    floor = earliest if earliest is not None else ref_now
    window = send_window_of(config)

    rows: list[dict] = []
    if items is not None:
        rows = [r for r in items if r and r.get("kind") == "sequence"]
    elif item_ids is not None:
        allowed = set(statuses)
        for oid in item_ids:
            row = await state.get_outbox_item(oid)
            if row and row.get("status") in allowed and row.get("kind") == "sequence":
                rows.append(row)
    else:
        for st in statuses:
            batch = await state.get_outbox(status=st, limit=2000, kind="sequence")
            if prospect_id:
                batch = [r for r in batch if r.get("prospect_id") == prospect_id]
            rows.extend(batch)

    if not rows:
        return 0

    zone_cache: dict[str, str] = {}
    changed = 0
    for item in rows:
        pid = str(item.get("prospect_id") or "")
        zone = ""
        if window is not None:
            if pid not in zone_cache:
                prospect = await state.get_prospect(pid) if pid else None
                zone_cache[pid] = await resolve_recipient_zone(state, prospect, config)
            zone = zone_cache[pid]

        stored = _parse_utc_naive(item.get("send_at"))
        base = stored if (stored is not None and stored >= floor) else floor
        target = next_send_time(base, zone, window) if window is not None else base

        if stored is None or abs((target - stored).total_seconds()) >= 1:
            await state.update_outbox_item(item["id"], send_at=target.isoformat())
            changed += 1
    return changed
