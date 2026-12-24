"""Shared sequence scheduling helper used by both Writer and Sender.

Keeps delay-day accumulation, follow-up gating, and recipient send-window
alignment in one place so per-prospect drafted sequences and template-staged
sequences follow identical timing rules.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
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
