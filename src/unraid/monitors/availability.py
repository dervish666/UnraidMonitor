"""Shared "is the Unraid API answering" ladder for the system and array monitors.

Same shape as UpsMonitor's: alert once after N consecutive failed polls, once
when polls succeed again. A monitor that cannot reach its source and says
nothing is indistinguishable from one watching a healthy server.

Each poller keeps its own streak. A single shared counter let the 30-second
system poll reset it, so an array query failing every time (a GraphQL error
on that query alone) never alerted and /health read fresh.

The pollers are separate tasks, and an announcement is committed only after
its send returns, which can take seconds of Telegram retries. Two pollers
deciding inside that window both sent: two outage alerts when both crossed
the threshold, or two "Restored" when the second poller succeeded while the
first's was still going out. One announcement is in flight at a time, and a
poller that finds one going out leaves the decision to its next poll.
"""

import logging
from typing import Any, Awaitable, Callable, TYPE_CHECKING

from src.alerts.loudness import Loudness
from src.alerts.severity import Severity
from src.constants import UNRAID_UNAVAILABLE_AFTER_FAILURES
from src.utils.poll_health import PollHealth

if TYPE_CHECKING:
    from src.alerts.server_mute_manager import ServerMuteManager

logger = logging.getLogger(__name__)


class UnraidAvailability:
    """Per-poller failure streaks, one deduplicated outage alert and recovery."""

    def __init__(
        self,
        on_alert: Callable[..., Awaitable[bool]],
        mute_manager: "ServerMuteManager",
        threshold: int = UNRAID_UNAVAILABLE_AFTER_FAILURES,
    ) -> None:
        self._on_alert = on_alert
        self._mute_manager = mute_manager
        self._threshold = threshold
        self.pollers: dict[str, PollHealth] = {}
        # Set only once the outage alert was actually delivered, so a send
        # that failed (or a mute) leaves the next poll to try again.
        self._outage_announced = False
        # An outage or recovery send is awaiting Telegram.
        self._announcing = False

    def poll(self, poller: str) -> PollHealth:
        return self.pollers.setdefault(poller, PollHealth())

    def failing(self) -> list[str]:
        """Pollers whose streak has reached the threshold, in first-seen order."""
        return [
            name for name, health in self.pollers.items()
            if health.consecutive_failures >= self._threshold
        ]

    @property
    def available(self) -> bool:
        return not self.failing()

    async def record_success(self, poller: str) -> None:
        self.poll(poller).ok()
        if self._announcing or not self._outage_announced or not self.available:
            return
        if self._mute_manager.is_server_muted():
            return
        await self._announce(
            False, "Unraid API restored", "Talking to the Unraid API again.", Loudness.SILENT,
        )

    async def record_failure(self, poller: str, error: Any) -> None:
        health = self.poll(poller)
        health.failed(error)
        if health.consecutive_failures < self._threshold or self._outage_announced:
            return
        if self._announcing or self._mute_manager.is_server_muted():
            return
        logger.warning(
            f"Unraid {poller} poll unavailable after {health.consecutive_failures} tries: {error}"
        )
        await self._announce(
            True,
            "Unraid API unavailable",
            f"{health.consecutive_failures} {poller} polls in a row failed.\n"
            f"Last error: {error}\n\n"
            f"Array, disk and system state are unknown, not healthy.",
            # Nothing on the server is being watched: rings through quiet hours.
            Loudness.URGENT,
        )

    async def _announce(self, outage: bool, title: str, message: str, loudness: Loudness) -> None:
        """Send one outage or recovery message; commit the state only if delivered.

        No await separates a caller's test of _announcing from the set here,
        so on one event loop a second announcement cannot start.
        """
        self._announcing = True
        try:
            # Nothing being watched is a fault; talking again is good news.
            severity = Severity.URGENT if outage else Severity.GOOD
            if await self._send(title, message, loudness, severity):
                self._outage_announced = outage
        finally:
            self._announcing = False

    async def _send(
        self, title: str, message: str, loudness: Loudness, severity: Severity,
    ) -> bool:
        try:
            return bool(await self._on_alert(
                title=title, message=message, alert_type="server", loudness=loudness,
                severity=severity,
            ))
        except Exception as e:
            logger.error(f"Failed to send Unraid availability alert: {e}")
            return False
