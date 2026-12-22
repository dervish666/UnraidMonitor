"""What the bot was doing when it last ran, kept across restarts.

The HEALTHCHECK file lives in /tmp and goes with the container, so after a
host reboot, a power cut or an image update nothing said how long the bot had
been gone or what was running before it went. ``data/last_alive.json`` does:
written every few minutes and on a clean exit, and read once at startup,
before the first write replaces it.

The record also carries an open "did these come back?" check (``census``)
until its alert is delivered, so a restart during the grace period does not
lose it, and a delivered one is never repeated.
"""

import asyncio
import logging
import os
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from src.constants import (
    LAST_ALIVE_MAX_CONTAINERS,
    LAST_ALIVE_PATH,
    LAST_ALIVE_WRITE_SECONDS,
    OFFLINE_GAP_REPORT_SECONDS,
)
from src.utils.formatting import escape_markdown
from src.utils.json_store import atomic_write_json, load_json

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _local_tz() -> Any:
    # The same zone as every other displayed time; an unusable TZ used to
    # put this one alone in UTC.
    from src.alerts.loudness import bot_timezone

    return bot_timezone()


def format_clock(moment: datetime, now: datetime) -> str:
    """'03:12', 'yesterday 23:40', 'Nov 3 08:00' or 'Nov 3 2025 08:00', local time."""
    tz = _local_tz()
    local = moment.astimezone(tz)
    today = now.astimezone(tz).date()
    hm = local.strftime("%H:%M")
    if local.date() == today:
        return hm
    if local.date() == today - timedelta(days=1):
        return f"yesterday {hm}"
    if local.year == today.year:
        return f"{local:%b} {local.day} {hm}"
    return f"{local:%b} {local.day} {local.year} {hm}"


def parse_timestamp(value: Any) -> datetime | None:
    """An ISO timestamp as an aware datetime (naive means UTC), or None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _names(value: Any) -> list[str] | None:
    if not isinstance(value, list):
        return None
    return sorted({v for v in value if isinstance(v, str) and v})[:LAST_ALIVE_MAX_CONTAINERS]


@dataclass(frozen=True)
class OfflineGap:
    """The time between the last record of a previous run and this start.

    *since* is the last record, so it can be up to one write interval before
    the bot actually stopped (exact after a clean exit). It is worded as the
    bot being offline, never as a crash: an image update leaves a gap too.
    """

    since: datetime
    until: datetime
    boot_time: datetime | None = None
    previous_version: str | None = None

    def describe(self, version: str | None = None) -> str:
        """'Bot was offline 02:14 to 03:20; server booted 03:12.' (Markdown-safe)."""
        now = self.until
        text = f"Bot was offline {format_clock(self.since, now)} to {format_clock(self.until, now)}"
        if self.boot_time is not None:
            text += f"; server booted {format_clock(self.boot_time, now)}"
        if self.previous_version and version and self.previous_version != version:
            text += f"; updated from v{escape_markdown(self.previous_version)}"
        return text + "."


@dataclass(frozen=True)
class Census:
    """Containers to check once autostart has had its chance."""

    since: datetime
    containers: list[str]


def _read_census(value: Any) -> Census | None:
    if not isinstance(value, dict):
        return None
    since = parse_timestamp(value.get("since"))
    names = _names(value.get("containers"))
    if since is None or not names:
        return None
    return Census(since, names)


class LastAlive:
    """Reads the previous run's record at construction, then keeps this run's.

    Build it before the heartbeat starts. Beats and the clean-exit write hold
    off until ``arm()``, which startup calls once the offline gap is reported:
    a start that dies before then leaves the previous record in place, so the
    next start still sees the whole gap.
    """

    def __init__(
        self,
        path: str = LAST_ALIVE_PATH,
        version: str = "",
        clock: Callable[[], datetime] = _utcnow,
        write_every: float = LAST_ALIVE_WRITE_SECONDS,
    ) -> None:
        self._path = path
        self._version = version
        self._clock = clock
        self._write_every = write_every
        self._running: Callable[[], list[str] | None] | None = None
        self._last_write: float | None = None
        self._write_failing = False
        self._armed = False
        self._write_lock = threading.Lock()
        self.started_at = clock()

        data = load_json(path, dict, label=os.path.basename(path)) or {}
        self.previous_at = parse_timestamp(data.get("timestamp"))
        if data and self.previous_at is None:
            logger.warning(f"{path} has no readable timestamp; no offline report this start")
        version_raw = data.get("version")
        self.previous_version = version_raw if isinstance(version_raw, str) else None
        self.previous_containers = _names(data.get("containers"))
        # Carried forward until Docker answers: a start with Docker down must
        # not replace the last known list with an empty one.
        self._containers = self.previous_containers
        self._census = _read_census(data.get("census"))

    @property
    def armed(self) -> bool:
        return self._armed

    def arm(self) -> None:
        """The previous record has been read for good; this run may replace it."""
        self._armed = True

    def attach(self, running: Callable[[], list[str] | None]) -> None:
        """Where the running container names come from; None means unknown."""
        self._running = running

    def gap(
        self,
        boot_time: datetime | None = None,
        threshold: float = OFFLINE_GAP_REPORT_SECONDS,
    ) -> OfflineGap | None:
        """The offline gap worth reporting, or None.

        A gap counts when it is longer than *threshold*, or when the server
        booted inside it (a quick reboot is still a reboot). A boot outside it
        means the server stayed up and is not mentioned.
        """
        since = self.previous_at
        if since is None:
            return None
        until = self.started_at
        seconds = (until - since).total_seconds()
        if seconds < 0:
            # The clock moved back (no RTC battery, NTP not synced yet): the
            # length of the gap is unknown, so say nothing rather than guess.
            logger.warning(
                f"Last record is dated {since.isoformat()}, after this start "
                f"({until.isoformat()}); the clock moved back, so no offline report"
            )
            return None
        booted = boot_time if boot_time is not None and since <= boot_time <= until else None
        if seconds < threshold and booted is None:
            return None
        return OfflineGap(since, until, booted, self.previous_version)

    @property
    def census(self) -> Census | None:
        return self._census

    def open_census(self, gap: OfflineGap) -> Census | None:
        """Remember what ran before *gap*, merged with a check not yet delivered."""
        names = set(self.previous_containers or [])
        since = gap.since
        if self._census is not None:
            names |= set(self._census.containers)
            since = min(since, self._census.since)
        if not names:
            return self._census
        self._census = Census(since, sorted(names)[:LAST_ALIVE_MAX_CONTAINERS])
        self.write()
        return self._census

    async def close_census(self) -> None:
        """The check was delivered, or found nothing: never run it again.

        Written on a thread, because a beat may be holding the lock on a slow
        disk. Closed first, so whichever of the two writes last leaves it out.
        """
        self._census = None
        await asyncio.to_thread(self.write)

    async def beat(self) -> None:
        """Heartbeat hook: write when armed and the last write is older than the interval."""
        if not self._armed:
            return
        if self._last_write is not None and time.monotonic() - self._last_write < self._write_every:
            return
        # It fsyncs, and a data folder on a spinning array can take a while.
        await asyncio.to_thread(self.write)

    def write_on_exit(self) -> None:
        """A clean stop dates the record exactly, keeping the last container list.

        During a host shutdown Docker has usually stopped the other containers
        by the time the bot is told to stop, so the bot's view of them now
        would record them as stopped.
        """
        if self._armed:
            self.write(refresh_containers=False)

    def write(self, refresh_containers: bool = True) -> bool:
        """Write the record now (armed or not). True when it reached the disk.

        Locked from reading the state to the rename, so a beat on a thread
        cannot put back a census the event loop just closed.
        """
        with self._write_lock:
            return self._write_locked(refresh_containers)

    def _write_locked(self, refresh_containers: bool) -> bool:
        if refresh_containers and self._running is not None:
            try:
                names = self._running()
            except Exception as e:
                logger.warning(f"Could not list running containers for {self._path}: {e}")
                names = None
            if names is not None:
                self._containers = sorted(set(names))[:LAST_ALIVE_MAX_CONTAINERS]
        record: dict[str, Any] = {
            "timestamp": self._clock().isoformat(),
            "version": self._version,
            "containers": self._containers,
        }
        census = self._census  # the event loop may close it meanwhile
        if census is not None:
            record["census"] = {
                "since": census.since.isoformat(),
                "containers": census.containers,
            }
        try:
            atomic_write_json(self._path, record)
        except (OSError, TypeError, ValueError) as e:
            if not self._write_failing:
                logger.warning(
                    f"Could not write {self._path}: {e}. The next start cannot tell "
                    "how long the bot was offline. Logged once until it works again."
                )
                self._write_failing = True
            return False
        if self._write_failing:
            logger.info(f"{self._path} is writable again")
            self._write_failing = False
        self._last_write = time.monotonic()
        return True


async def fetch_boot_time(client: Any, timeout: float) -> datetime | None:
    """The Unraid server's boot time (``info.os.uptime``), or None.

    Only asked while the client is connected; a slow or failed answer is
    logged and costs the startup message nothing but the boot clause.
    """
    if client is None or not getattr(client, "is_connected", False):
        return None
    try:
        metrics = await asyncio.wait_for(client.get_system_metrics(), timeout=timeout)
    except Exception as e:
        logger.info(f"Could not read the server boot time for the offline report: {e}")
        return None
    raw = metrics.get("uptime") if isinstance(metrics, dict) else None
    boot = parse_timestamp(raw)
    if raw and boot is None:
        logger.info(f"Unraid boot time {raw!r} did not parse; leaving it out")
    return boot
