"""One alert per episode, shared by the threshold monitors.

A reading past its threshold opens an episode once the alert is delivered.
While the problem lasts the episode stays quiet, apart from one reminder every
``reminder_seconds``. It closes with one recovery message once the reading is
past the recovery line, which sits a gap away from the threshold so a reading
sitting on the line cannot flap alert/recovered every poll.

Every state change (open, reminder, close) happens only when the send returns
True, so an alert lost to a Telegram outage is retried on the next poll.

A scheduled reminder is delivered silently (``Notice.loudness()``): the
opening alert already rang, and a 6-hour "still going" at 3am is not worth
waking for. The first alert after a re-arm (a mute ended) keeps the opening's
loudness, because the user has heard nothing for the length of the mute.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Awaitable, Callable

from src.alerts.loudness import Loudness
from src.constants import ALERT_REMINDER_SECONDS, EPISODE_RECOVERY_RATIO


@dataclass(frozen=True)
class Notice:
    """What the alert about to be sent is, so the caller can word it."""

    # The episode was already open: a reminder, or a repeat after a re-arm.
    reminder: bool
    # Seconds since the episode opened; 0 for the opening alert.
    open_seconds: float
    # The episode was re-armed since its last message (a mute ended).
    rearmed: bool = False

    def loudness(self, opening: Loudness = Loudness.NORMAL) -> Loudness:
        """SILENT for a scheduled reminder, else the opening alert's loudness."""
        if self.reminder and not self.rearmed:
            return Loudness.SILENT
        return opening

    @property
    def open_for(self) -> str:
        """How long the episode has been open, for "Still over after ...".

        A re-arm can come minutes after the opening (an early unmute), and
        rounding that to hours printed "after 0h". Minutes under an hour,
        never fewer than one.
        """
        minutes = max(1, int(self.open_seconds // 60))
        if minutes < 60:
            return f"{minutes} min"
        hours, minutes = divmod(minutes, 60)
        return f"{hours}h {minutes} min" if minutes else f"{hours}h"


@dataclass
class _Episode:
    started: float
    # None after a re-arm: the next problem reading alerts without waiting
    # for the reminder timer.
    last_sent: float | None


AlertSend = Callable[[Notice], Awaitable[bool]]
RecoverySend = Callable[[], Awaitable[bool]]


def recovery_line(
    threshold: float,
    *,
    low_is_bad: bool = False,
    ratio: float = EPISODE_RECOVERY_RATIO,
    margin: float | None = None,
) -> float:
    """Where an open episode closes.

    ``margin`` is an absolute gap (percentage points, degrees). Without one
    the gap is the threshold's own ``1 - ratio`` share: 80 closes at 72. A
    "low is bad" reading (battery charge) closes the same gap above it.
    """
    if margin is not None:
        return threshold + margin if low_is_bad else threshold - margin
    if low_is_bad:
        return threshold + (threshold - threshold * ratio)
    return threshold * ratio


class EpisodeTracker:
    """Open episodes keyed by whatever the caller alerts on."""

    def __init__(
        self,
        reminder_seconds: float = ALERT_REMINDER_SECONDS,
        ratio: float = EPISODE_RECOVERY_RATIO,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._reminder_seconds = reminder_seconds
        self._ratio = ratio
        # Public so a test can move time forward without sleeping.
        self.clock = clock
        self._open: dict[str, _Episode] = {}

    def is_open(self, key: str) -> bool:
        return key in self._open

    def open_keys(self) -> list[str]:
        return list(self._open)

    async def observe(
        self,
        key: str,
        value: float,
        threshold: float,
        *,
        alert: AlertSend,
        recover: RecoverySend | None = None,
        low_is_bad: bool = False,
        margin: float | None = None,
    ) -> bool | None:
        """Classify one reading and act on it.

        Past the threshold is a problem; past the recovery line closes an
        open episode; anything between holds. Returns True when a message
        was delivered, False when a send failed, None when nothing was sent.
        """
        if (value < threshold) if low_is_bad else (value > threshold):
            return await self.problem(key, alert)
        line = recovery_line(threshold, low_is_bad=low_is_bad, ratio=self._ratio, margin=margin)
        if (value >= line) if low_is_bad else (value <= line):
            return await self.clear(key, recover)
        return None

    async def problem(self, key: str, alert: AlertSend) -> bool | None:
        """The condition is present now: open the episode or send its reminder.

        For callers whose "problem" is more than one reading over a line
        (the CPU alert waits for two polls in a row).
        """
        now = self.clock()
        episode = self._open.get(key)
        if (
            episode is not None
            and episode.last_sent is not None
            and now - episode.last_sent < self._reminder_seconds
        ):
            return None
        notice = Notice(
            reminder=episode is not None,
            open_seconds=now - episode.started if episode is not None else 0.0,
            rearmed=episode is not None and episode.last_sent is None,
        )
        if not await alert(notice):
            return False
        current = self._open.get(key)
        if current is None:
            self._open[key] = _Episode(started=now, last_sent=now)
        else:
            current.last_sent = now
        return True

    async def clear(self, key: str, recover: RecoverySend | None = None) -> bool | None:
        """The reading is past the recovery line: close an open episode.

        With no ``recover`` the episode closes without a message, for a
        condition another alert already reports the end of.
        """
        if key not in self._open:
            return None
        if recover is not None and not await recover():
            return False
        self._open.pop(key, None)
        return True

    def forget(self, key: str) -> None:
        """Close an episode without a message."""
        self._open.pop(key, None)

    def rearm(self, key: str) -> None:
        """Make an open episode's next problem reading alert at once.

        For an unmute: the checks were skipped while muted, so the user has
        not heard about a problem that may have ended and begun again. The
        episode stays open, so one that ended during the mute still closes
        with its recovery message.
        """
        episode = self._open.get(key)
        if episode is not None:
            episode.last_sent = None

    def rearm_all(self) -> None:
        for key in self._open:
            self.rearm(key)
