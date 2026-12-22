"""Relay of Unraid's own notification feed into Telegram.

Unraid already computes every warning it knows about -- SMART failures, disk
errors, share-full, parity results, plugin updates -- and shows them behind the
bell icon in the web UI. This forwards the ones at or above a configured
importance so they land on your phone with everything else.

Opt-in and floored at WARNING by default: the feed carries a lot of routine INFO
chatter (backup finished, parity-check tuning pausing and resuming) that would
be noise in a chat window.
"""

import asyncio
import logging
import os
from typing import Any, Awaitable, Callable, TYPE_CHECKING

from src.alerts.loudness import Loudness
from src.alerts.severity import Severity
from src.constants import (
    NOTIFICATION_DEDUP_HISTORY,
    NOTIFICATION_IMPORTANCE_LEVELS,
    NOTIFICATION_MAX_PAGES,
    NOTIFICATION_MAX_PER_POLL,
    NOTIFICATION_PAGE_SIZE,
)
from src.utils.json_store import atomic_write_json, load_json, log_rejected
from src.utils.poll_health import PollHealth

if TYPE_CHECKING:
    from src.alerts.server_mute_manager import ServerMuteManager
    from src.config import UnraidConfig
    from src.unraid.client import UnraidClientWrapper

logger = logging.getLogger(__name__)

# Not "server": that type carries the system Mute buttons, and a system mute
# does not stop the relay (it holds only while system and array are both
# muted), so those buttons silenced CPU alerts and left the relay talking.
NOTIFICATION_ALERT_TYPE = "notification"


def _importance_rank(importance: str) -> int:
    """Rank an importance, treating anything unrecognised as most urgent.

    An unknown value from a future Unraid release should reach the user rather
    than be silently dropped by a filter that has never heard of it.
    """
    try:
        return NOTIFICATION_IMPORTANCE_LEVELS.index(importance.upper())
    except ValueError:
        logger.warning(f"Unrecognised notification importance {importance!r}; treating as urgent")
        return len(NOTIFICATION_IMPORTANCE_LEVELS)


_IMPORTANCE_SEVERITY = {"INFO": Severity.INFO, "WARNING": Severity.WARNING}


def notification_severity(importance: str) -> Severity:
    """The headline mark. ALERT, and an importance Unraid has not used before,
    are urgent, matching how they ring."""
    return _IMPORTANCE_SEVERITY.get(importance.upper(), Severity.URGENT)


def notification_loudness(importance: str) -> Loudness:
    """ALERT (or an importance Unraid has not used before) rings through quiet
    hours, WARNING rings outside them, and anything below WARNING is silent."""
    rank = _importance_rank(importance)
    if rank >= _importance_rank("ALERT"):
        return Loudness.URGENT
    if rank >= _importance_rank("WARNING"):
        return Loudness.NORMAL
    return Loudness.SILENT


def _ids(path: str, data: Any) -> list[str]:
    """The usable ids in one list of the state file; the rest are logged."""
    if not isinstance(data, list):
        log_rejected(path, [repr(data)[:20]])
        return []
    rejected = [repr(x)[:20] for x in data if not isinstance(x, (str, int)) or isinstance(x, bool)]
    log_rejected(path, rejected)
    return [str(x) for x in data if isinstance(x, (str, int)) and not isinstance(x, bool)]


def _load_state(path: str) -> tuple[list[str], list[str]]:
    """(relayed ids, ids still owed); a missing file yields two empty lists.

    Before 0.25 the file was the bare list of relayed ids. Anything else is
    set aside, not overwritten.
    """
    data = load_json(path, (dict, list), "relayed notifications")
    if data is None:
        return [], []
    if isinstance(data, list):
        return _ids(path, data), []
    return _ids(path, data.get("seen", [])), _ids(path, data.get("owed", []))


def _save_state(path: str, seen: list[str], owed: list[str]) -> bool:
    """Persist both lists atomically. False (logged, never raised) on failure."""
    try:
        atomic_write_json(path, {"seen": seen, "owed": owed})
    except (OSError, TypeError) as e:
        logger.error(f"Could not persist relayed notifications to {path}: {e}")
        return False
    return True


class UnraidNotificationMonitor:
    """Polls Unraid's notification feed and forwards new ones above a floor."""

    def __init__(
        self,
        client: "UnraidClientWrapper",
        config: "UnraidConfig",
        on_alert: Callable[..., Awaitable[bool]],
        mute_manager: "ServerMuteManager | None" = None,
        state_path: str | None = None,
    ) -> None:
        """Initialize the notification relay.

        Args:
            client: Connected UnraidClientWrapper.
            config: Unraid config; ``notifications_min_importance`` is read on
                every poll so /manage changes apply without a restart.
            on_alert: Async callback (title, message, alert_type).
            mute_manager: Server mute manager; relayed alerts respect it.
            state_path: JSON file for the relayed-id dedup list.
        """
        self._client = client
        self._config = config
        self._on_alert = on_alert
        self._mute_manager = mute_manager
        self._running = False
        self._state_path = state_path
        seen, owed = _load_state(state_path) if state_path else ([], [])
        self._seen: list[str] = seen
        self._seen_set: set[str] = set(seen)
        # Ids in the last fetch, and those of them still to be relayed (held
        # by a mute, over the per-poll cap, or refused by Telegram). Owed ids
        # are kept on disk: paging stops at the first page that is already
        # known, so after a restart an older owed one would never be read.
        self._examined: set[str] = set()
        self._owed: set[str] = set(owed) - self._seen_set
        # False when the last fetch stopped at the page limit.
        self._read_to_the_end = True
        # Owed ids the last complete fetch did not find.
        self._missing: set[str] = set()
        # Primed once a state file exists, even an empty one. Keying on a
        # non-empty list re-primed on every restart when the feed was empty,
        # silently marking anything that arrived meanwhile as seen.
        on_disk = bool(state_path and os.path.exists(state_path))
        self._primed = bool(self._seen) or on_disk
        # What the file holds, None while there is none. Only a write that
        # succeeded counts, so a failed one is tried again on the next poll.
        self._saved: tuple[list[str], list[str]] | None = (
            (list(self._seen), sorted(self._owed)) if on_disk else None
        )
        # Shown on /health. Kept out of the shared Unraid outage ladder on
        # purpose: the relay is opt-in, and a feed that fails on its own
        # (an API key without notification access) must not page "Unraid API
        # unavailable, array state unknown" or hold back the ladder's recovery.
        self.poll_health = PollHealth()
        # Set once the first fetch has finished, either way, so the startup
        # message can wait for it and list a relay that cannot fetch.
        self.first_poll_done = asyncio.Event()

    @property
    def is_running(self) -> bool:
        return self._running

    async def start(self) -> None:
        """Run the polling loop until stop() is called."""
        if self._running:
            return
        self._running = True
        logger.info(
            f"Unraid notification relay started "
            f"(>= {self._config.notifications_min_importance}, "
            f"every {self._config.poll_notifications_seconds}s)"
        )
        while self._running:
            try:
                await self.check_once()
            except Exception as e:
                logger.error(f"Notification relay check failed: {e}")
            await asyncio.sleep(self._config.poll_notifications_seconds)

    def stop(self) -> None:
        self._running = False
        logger.info("Unraid notification relay stopped")

    async def _fetch_unread(self) -> list[dict[str, Any]]:
        """Unread notifications, newest first, as far back as anything may be owed.

        One page is enough while it reaches something already examined and
        holds everything still owed. A burst of more than a page used to lose
        the oldest ones for good: relayed notifications stay unread, so the
        first page never moved on to them.
        """
        unread: list[dict[str, Any]] = []
        ids: set[str] = set()
        self._read_to_the_end = True
        for page in range(NOTIFICATION_MAX_PAGES):
            batch = await self._client.get_notifications(
                limit=NOTIFICATION_PAGE_SIZE, offset=page * NOTIFICATION_PAGE_SIZE,
            )
            # The feed can shift between pages, and a server that ignores the
            # offset would send the same page for ever.
            new = [n for n in batch if not n.get("id") or n["id"] not in ids]
            batch_ids = {str(n["id"]) for n in new if n.get("id")}
            unread.extend(new)
            ids |= batch_ids
            if len(batch) < NOTIFICATION_PAGE_SIZE or not batch_ids:
                return unread
            if batch_ids & (self._seen_set | self._examined) and self._owed <= ids:
                return unread
        self._read_to_the_end = False
        logger.warning(f"More than {len(unread)} unread Unraid notifications; reading the newest only")
        return unread

    async def check_once(self) -> int:
        """Poll once and relay anything new above the floor.

        Returns:
            The number of notifications relayed.
        """
        try:
            notifications = await self._fetch_unread()
        except Exception as e:
            logger.error(f"Failed to fetch Unraid notifications: {e}")
            self.poll_health.failed(e)
            self.first_poll_done.set()
            return 0
        self.poll_health.ok()
        self.first_poll_done.set()

        # First run on a fresh install: record what's already there rather than
        # replaying a backlog of old notifications into the chat.
        if not self._primed:
            self._primed = True
            self._remember([n.get("id", "") for n in notifications if n.get("id")])
            logger.info(f"Primed notification relay with {len(notifications)} existing notification(s)")
            await self._save()
            return 0

        self._examined = {str(n["id"]) for n in notifications if n.get("id")}
        floor = _importance_rank(self._config.notifications_min_importance)
        fresh = [
            n for n in notifications
            if n.get("id")
            and n["id"] not in self._seen_set
            and _importance_rank(str(n.get("importance") or "")) >= floor
        ]
        # Whatever is not sent below stays owed; _remember() settles each one.
        # Saved before the sends, so a stop between two of them loses nothing.
        # One the fetch did not reach is still owed: a burst on top of it can
        # be archived again, and nothing else would page as far as it. One
        # missing from a complete fetch may have moved up a page in between
        # (another was archived), so it is gone only after two of them.
        unread_owed = self._owed - self._examined
        if self._read_to_the_end:
            unread_owed, self._missing = unread_owed - self._missing, unread_owed
        else:
            self._missing = set()
        self._owed = {str(n["id"]) for n in fresh} | unread_owed
        await self._save()
        if not fresh:
            return 0

        # Oldest first, so a burst reads in chronological order.
        fresh.reverse()

        mutes = self._mute_manager
        if mutes is not None and mutes.is_server_muted() and mutes.is_array_muted():
            # Unraid's feed covers both system and disks, so hold only while
            # both are muted: a CPU mute alone used to hold SMART warnings for
            # its whole length. ALERT importance always goes through. Held
            # ones stay unseen and relay once the mute ends.
            alert_rank = _importance_rank("ALERT")
            held = [n for n in fresh if _importance_rank(str(n.get("importance") or "")) < alert_rank]
            if held:
                logger.debug(f"System and array muted, holding {len(held)} notification(s)")
            fresh = [n for n in fresh if n not in held]
            if not fresh:
                return 0

        overflow = len(fresh) - NOTIFICATION_MAX_PER_POLL
        to_send = fresh[:NOTIFICATION_MAX_PER_POLL]

        relayed = 0
        for notification in to_send:
            try:
                importance = str(notification.get("importance") or "")
                sent = await self._on_alert(
                    title=self._format_title(notification),
                    message=self._format_message(notification),
                    alert_type=NOTIFICATION_ALERT_TYPE,
                    loudness=notification_loudness(importance),
                    severity=notification_severity(importance),
                )
            except Exception as e:
                logger.error(f"Failed to relay notification {notification.get('id')}: {e}")
                sent = False
            if not sent:
                # Don't mark as seen -- a failed send is retried next poll.
                continue
            self._remember([notification["id"]])
            relayed += 1

        if overflow > 0:
            # Never drop silently. The held-back ones stay unseen and go out
            # on later polls.
            logger.warning(f"{overflow} further notification(s) held back this poll")
            try:
                await self._on_alert(
                    title="More Unraid notifications queued",
                    message=(
                        f"{overflow} further notification(s) are queued and will follow "
                        f"over the next few polls. The Unraid web UI has them all now."
                    ),
                    alert_type=NOTIFICATION_ALERT_TYPE,
                    # The held-back ones ring (or not) on their own when they go out.
                    loudness=Loudness.SILENT, severity=Severity.INFO,
                )
            except Exception as e:
                logger.error(f"Failed to send notification overflow notice: {e}")

        if relayed:
            await self._save()
        return relayed

    async def _save(self) -> None:
        """Write the state file when it differs from what it already holds."""
        state = (list(self._seen), sorted(self._owed))
        if not self._state_path or state == self._saved:
            return
        if await asyncio.to_thread(_save_state, self._state_path, *state):
            self._saved = state

    def _remember(self, ids: list[str]) -> None:
        """Record ids as relayed, keeping the history bounded."""
        for notification_id in ids:
            if notification_id in self._seen_set:
                continue
            self._owed.discard(notification_id)
            self._seen.append(notification_id)
            self._seen_set.add(notification_id)
        if len(self._seen) > NOTIFICATION_DEDUP_HISTORY:
            dropped = self._seen[:-NOTIFICATION_DEDUP_HISTORY]
            self._seen = self._seen[-NOTIFICATION_DEDUP_HISTORY:]
            self._seen_set = set(self._seen)
            logger.debug(f"Trimmed {len(dropped)} old notification id(s) from dedup history")

    @staticmethod
    def _format_title(notification: dict[str, Any]) -> str:
        # The severity mark goes in front of it, so the title is Unraid's own.
        return str(notification.get("title") or "Unraid notification")

    @staticmethod
    def _format_message(notification: dict[str, Any]) -> str:
        lines = []
        subject = (notification.get("subject") or "").strip()
        description = (notification.get("description") or "").strip()
        if subject:
            lines.append(subject)
        if description and description != subject:
            lines.append(description)
        when = notification.get("formattedTimestamp") or notification.get("timestamp")
        if when:
            lines.append(f"_{when}_")
        return "\n".join(lines) or "(no detail provided)"
