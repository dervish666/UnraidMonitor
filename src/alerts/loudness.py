"""How loudly a proactive message rings the phone.

Telegram's ``disable_notification`` delivers a message with no sound or
vibration; it still lands in the chat, unread. Every proactive send picks a
tier where it is built, from facts the code already has (a recovery, an
episode reminder, a relayed notification's importance), never from its
title text.

- SILENT: good news and routine progress. Never rings.
- NORMAL: a problem worth hearing about. Rings, except inside quiet hours.
- URGENT: cannot wait for morning (a crash, a disk fault, the UPS on
  battery). Rings even inside quiet hours.

Quiet hours change only the ``disable_notification`` flag. Nothing is held,
delayed or dropped, so every send returns True or False exactly as it would
without them and no monitor's commit-on-delivery state is affected.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, time, timezone, tzinfo
from enum import Enum
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger(__name__)

DEFAULT_TIMEZONE = "Europe/London"


class Loudness(Enum):
    SILENT = "silent"
    NORMAL = "normal"
    URGENT = "urgent"


def bot_timezone() -> tzinfo:
    """The timezone displayed times use: ``TZ``, else Europe/London.

    A ``TZ`` that names no zone (a POSIX string, a typo) falls back rather
    than stopping the bot; quiet hours would otherwise run on UTC unseen.
    """
    name = os.environ.get("TZ") or DEFAULT_TIMEZONE
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as e:
        logger.warning(f"TZ={name!r} is not a known timezone ({e}); using {DEFAULT_TIMEZONE}")
        return ZoneInfo(DEFAULT_TIMEZONE)


_CLOCK = re.compile(r"^(\d{1,2}):(\d{2})$")


def parse_clock(value: Any) -> time | None:
    """A ``HH:MM`` wall-clock time, or None when the value is not one.

    YAML 1.1 reads an unquoted ``23:00`` as the base-60 integer 1380 (while
    ``07:00``, with its leading zero, stays text), so an integer from 60 to
    1439 is taken as minutes after midnight. A smaller one can only be a bare
    number like ``23``, which is refused rather than read as 00:23.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        if 60 <= value < 24 * 60:
            return time(value // 60, value % 60)
        return None
    if not isinstance(value, str):
        return None
    match = _CLOCK.match(value.strip())
    if match is None:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour > 23 or minute > 59:
        return None
    return time(hour, minute)


def window_contains(start: time, end: time, at: time) -> bool:
    """Whether wall-clock ``at`` falls in the half-open window [start, end).

    A window whose end is earlier than its start runs across midnight. One
    whose start equals its end is empty. Wall-clock time is compared, so on
    the night the clocks go back an hour inside the window is quiet twice,
    and on the night they go forward a start time that never happens still
    begins the window at the first minute after it.
    """
    if start == end:
        return False
    if start < end:
        return start <= at < end
    return at >= start or at < end


@dataclass(frozen=True)
class QuietHours:
    """The quiet-hours window, as configured."""

    enabled: bool = False
    start: time = time(23, 0)
    end: time = time(7, 0)
    tz: tzinfo = field(default_factory=lambda: ZoneInfo(DEFAULT_TIMEZONE))

    @property
    def empty(self) -> bool:
        return self.start == self.end

    def active(self, now: datetime | None = None) -> bool:
        """Whether ``now`` (aware; default the current time) is inside the window."""
        if not self.enabled:
            return False
        moment = now if now is not None else datetime.now(timezone.utc)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        local = moment.astimezone(self.tz)
        return window_contains(self.start, self.end, local.time().replace(tzinfo=None))

    def describe(self, now: datetime | None = None) -> str:
        """One line for /health."""
        if not self.enabled:
            return "⚪ Off (quiet\\_hours in config.yaml)"
        span = f"{self.start:%H:%M} to {self.end:%H:%M}"
        if self.empty:
            return f"⚠️ {span} is an empty window, so it is never on"
        if self.active(now):
            return f"🌙 {span}, on now: only urgent alerts ring"
        return f"{span}, not on now"


_policy = QuietHours()


def set_quiet_hours(policy: QuietHours) -> None:
    """Install the window every later send is judged against (startup)."""
    global _policy
    _policy = policy
    if policy.enabled and policy.empty:
        logger.warning(
            f"quiet_hours start and end are both {policy.start:%H:%M}: the window is empty"
        )
    elif policy.enabled:
        logger.info(f"Quiet hours {policy.start:%H:%M} to {policy.end:%H:%M} ({policy.tz})")


def quiet_hours() -> QuietHours:
    return _policy


def disable_notification(loudness: Loudness, now: datetime | None = None) -> bool:
    """The ``disable_notification`` value for a message of this loudness, now."""
    if loudness is Loudness.SILENT:
        return True
    if loudness is Loudness.URGENT:
        return False
    return _policy.active(now)
