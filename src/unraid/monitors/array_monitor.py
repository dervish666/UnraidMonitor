"""Unraid array monitor for disk health and capacity monitoring."""

import asyncio
import logging
import re
from dataclasses import dataclass
from typing import Any, Callable, Awaitable, TYPE_CHECKING

from src.alerts.episodes import EpisodeTracker, Notice
from src.alerts.loudness import Loudness
from src.alerts.severity import Severity
from src.constants import (
    ALERT_KIND_ARRAY_CAPACITY,
    ALERT_KIND_CACHE_USAGE,
    ALERT_KIND_DISK_STATUS,
    ALERT_KIND_DISK_TEMP,
    CAPACITY_RECOVERY_MARGIN_PERCENT,
    PARITY_STATUS_GAP_POLLS,
)
from src.utils.formatting import escape_markdown

if TYPE_CHECKING:
    from src.config import UnraidConfig
    from src.unraid.client import UnraidClientWrapper
    from src.alerts.server_mute_manager import ServerMuteManager
    from src.unraid.monitors.availability import UnraidAvailability

logger = logging.getLogger(__name__)

# A parity sync or disk rebuild is *writing* to its target, so the array reports
# the target as invalid/new until it finishes. There is no per-disk "being
# rebuilt" flag in the API -- a running parity operation is the only signal that
# these are expected rather than a fault. Every other status (DISK_DSBL,
# DISK_WRONG, DISK_NP_MISSING...) still alerts, sync or no sync.
_REBUILD_EXPECTED_STATUSES = {"DISK_INVALID", "DISK_NEW"}

# Measured against a live server mid-sync on 2026-08-02: `running`, `paused` and
# `errors` all came back null while `status` correctly read RUNNING at 45%.
# Trust `status`; treat the booleans as absent.
_PARITY_ACTIVE_STATUSES = {"RUNNING", "PAUSED"}


def parity_operation_active(array_status: dict[str, Any]) -> bool:
    """True while a parity sync, check or rebuild is running or paused."""
    parity_check = array_status.get("parityCheckStatus") or {}
    return str(parity_check.get("status") or "").upper() in _PARITY_ACTIVE_STATUSES


def parity_writing(array_status: dict[str, Any]) -> bool:
    """True while a parity operation that writes is active: a sync, a rebuild or a
    correcting check. Only these excuse a disk reading DISK_INVALID.

    ``correcting: false`` is the one value that proves a read-only check; true or
    null may be a sync or rebuild, which the API does not flag separately.
    """
    parity_check = array_status.get("parityCheckStatus") or {}
    return parity_operation_active(array_status) and parity_check.get("correcting") is not False


_KIB_PER_GIB = 1024**2
_KIB_PER_TIB = 1024**3


def _kib(value: Any) -> int | None:
    """A filesystem size field (KiB) as an int, or None when absent or junk."""
    if value is None or isinstance(value, bool):
        return None
    try:
        # Live servers send integers; a float or numeric string still counts.
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return None


def _fs_scale(size_kib: int) -> tuple[int, str, str]:
    """(KiB per unit, unit, number format): TB from 1 TB up, GB below it."""
    if size_kib >= _KIB_PER_TIB:
        return _KIB_PER_TIB, "TB", ".1f"
    return _KIB_PER_GIB, "GB", ".0f"


def format_fs_amount(used_kib: int, size_kib: int) -> str:
    """``used/size UNIT``, both figures in the unit the size calls for."""
    per, unit, fmt = _fs_scale(size_kib)
    return f"{used_kib / per:{fmt}}/{size_kib / per:{fmt}} {unit}"


def format_fs_usage(used_kib: int, size_kib: int) -> str:
    """``used/size UNIT (NN%)``."""
    pct = used_kib / size_kib * 100 if size_kib > 0 else 0.0
    return f"{format_fs_amount(used_kib, size_kib)} ({pct:.0f}%)"


def format_fs_free(used_kib: int, size_kib: int) -> str:
    per, unit, fmt = _fs_scale(size_kib)
    return f"{(size_kib - used_kib) / per:{fmt}} {unit} free"


def fs_usage(device: dict[str, Any]) -> tuple[int, int] | None:
    """(used, size) in KiB from a disk's fs fields, or None without a usable size.

    Parity disks, unassigned slots and devices whose filesystem the API could
    not read have no fsSize; inventing 0% for them would read as "empty".
    """
    size = _kib(device.get("fsSize"))
    used = _kib(device.get("fsUsed"))
    if size is None or size <= 0 or used is None or used < 0:
        return None
    return used, size


@dataclass(frozen=True)
class PoolUsage:
    """One cache pool's filesystem, named after the pool (``pool_name()``)."""

    name: str
    used_kib: int
    size_kib: int
    devices: tuple[str, ...]

    @property
    def percent(self) -> float:
        return self.used_kib / self.size_kib * 100


_SLOT_NUMBER = re.compile(r"\d+$")


def pool_name(device_name: str) -> str:
    """The pool a cache device belongs to.

    Unraid names a multi-device pool's slots ``cache``, ``cache2``,
    ``cache3``, and refuses a pool name that ends in a digit, so the pool is
    the device name without its trailing number.
    """
    return _SLOT_NUMBER.sub("", device_name) or device_name


def cache_pools(caches: list[dict[str, Any]]) -> list[PoolUsage]:
    """Group ``array.caches`` (one entry per pool device) into pools.

    Grouped by pool name, never by matching numbers: two pools with equal
    size and used are still two pools, and members of one pool whose
    readings drift by a few KiB under writes are still one. A pool reads as
    its fullest member (largest used, smallest size), and its devices keep
    the API's order. The live server this was checked against (2026-11) has
    one single-device pool, ``cache`` (fsSize/fsUsed in KiB); a multi-device
    payload has not been seen live.
    """
    members: dict[str, list[tuple[str, int, int]]] = {}
    for device in caches:
        usage = fs_usage(device)
        if usage is None:
            continue
        used, size = usage
        name = str(device.get("name") or "cache")
        members.setdefault(pool_name(name), []).append((name, used, size))
    return [
        PoolUsage(
            name=pool,
            used_kib=max(used for _, used, _ in devices),
            size_kib=min(size for _, _, size in devices),
            devices=tuple(name for name, _, _ in devices),
        )
        for pool, devices in members.items()
    ]


def _error_count(value: Any) -> int | None:
    """A reported parity error count, or None when it was not reported."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return None


def parity_outcome(noun: str, state: str, errors: Any) -> tuple[str, Severity]:
    """Headline and severity for a parity operation that has ended.

    Only a count the server reported is a count: a null one is "not
    reported", so a completion without one is information, not good news.
    """
    if state == "FAILED":
        return f"{noun} failed", Severity.URGENT
    if state == "CANCELLED":
        return f"{noun} cancelled", Severity.WARNING
    count = _error_count(errors)
    if state != "COMPLETED" or count is None:
        return f"{noun} finished", Severity.INFO
    if count == 0:
        return f"{noun} finished, 0 errors", Severity.GOOD
    return f"{noun} finished, {count} error{'s' if count != 1 else ''}", Severity.WARNING


def _reported_zero(value: Any) -> bool:
    """True only when an error count was reported and is zero.

    ``errors`` is often null on a live server, and null is "not reported",
    not "no errors": that completion still rings.
    """
    return _error_count(value) == 0


# Unraid's per-disk status codes (the md driver's), in words. The headline
# phrase follows the disk's name ("Disk 3 disabled"); the meaning line says
# what Unraid is doing about it. The raw code stays in the alert too, since
# it is what the Unraid forums and docs search on.
_DISK_STATUS_WORDS: dict[str, tuple[str, str]] = {
    "DISK_DSBL": (
        "disabled",
        "Unraid stopped using it after a write failed. Its contents are "
        "emulated from parity until it is rebuilt or replaced.",
    ),
    "DISK_NP": ("empty", "No disk is assigned to this slot."),
    "DISK_NP_MISSING": (
        "missing",
        "Unraid expects a disk in this slot and cannot see it. Check its "
        "cable and power.",
    ),
    "DISK_NP_DSBL": (
        "disabled and missing",
        "The disk was disabled and is no longer present.",
    ),
    "DISK_DSBL_NEW": (
        "disabled, replacement fitted",
        "A new disk is in the disabled slot, ready to be rebuilt.",
    ),
    "DISK_NEW": ("new", "A new disk is assigned and not yet part of the array."),
    "DISK_INVALID": (
        "invalid",
        "Unraid does not trust its contents. It needs a parity sync or rebuild.",
    ),
    "DISK_WRONG": (
        "is the wrong disk",
        "The disk in this slot is not the one assigned to it.",
    ),
}


def disk_status_words(status: str, rebuilding: bool = False) -> tuple[str, str]:
    """(headline phrase, meaning) for a disk status code.

    DISK_INVALID and DISK_NEW mean "being written" while a parity write is
    running, the same context disk_status_verdict() reads.
    """
    if disk_status_verdict(status, rebuilding) == "rebuilding":
        return "being rebuilt", "A parity sync or rebuild is writing to it."
    if status in _DISK_STATUS_WORDS:
        return _DISK_STATUS_WORDS[status]
    return f"status {status or 'unknown'}", "Unraid reports a status this bot has no words for."


_DISK_NAME = re.compile(r"(disk|parity|cache)(\d*)")
_DISK_BASE = {"disk": "Disk", "parity": "Parity disk", "cache": "Cache disk"}


def disk_label(name: str, disk_type: str) -> str:
    """How Unraid's web UI names a disk: ``disk3`` is "Disk 3", ``parity2``
    "Parity disk 2". A custom pool device keeps its name after its type."""
    match = _DISK_NAME.fullmatch(name.lower())
    if match:
        base = _DISK_BASE[match.group(1)]
        return f"{base} {match.group(2)}" if match.group(2) else base
    return f"{disk_type.capitalize()} {name}"


def disk_status_verdict(status: str, rebuilding: bool) -> str:
    """Classify one disk status: "ok", "empty", "rebuilding" (expected mid-sync) or "fault".

    The one interpretation shared by the array monitor, /array, /disks and
    the NL array tool, so none of them calls a disk being rebuilt broken.
    "empty" is DISK_NP, a slot with no disk assigned: not a fault, so it never
    alerts. An assigned disk that is gone is DISK_NP_MISSING or DISK_NP_DSBL,
    and those are faults.
    """
    if not status or status == "DISK_OK":
        return "ok"
    if status == "DISK_NP":
        return "empty"
    if rebuilding and status in _REBUILD_EXPECTED_STATUSES:
        return "rebuilding"
    return "fault"


class ArrayMonitor:
    """Monitors Unraid array disks and capacity, triggering alerts on problems."""

    def __init__(
        self,
        client: "UnraidClientWrapper",
        config: "UnraidConfig",
        on_alert: Callable[..., Awaitable[bool]],
        mute_manager: "ServerMuteManager",
        availability: "UnraidAvailability | None" = None,
    ):
        """Initialize array monitor.

        Args:
            client: Connected UnraidClientWrapper.
            config: Unraid configuration with thresholds.
            on_alert: Async callback for sending alerts.
            mute_manager: Server mute manager (the array category).
        """
        self._client = client
        self._config = config
        self._on_alert = on_alert
        self._mute_manager = mute_manager
        self._availability = availability
        self._running = False
        self._task: asyncio.Task[None] | None = None
        # Disk statuses already reported. A status is a state, not a reading,
        # so it alerts once and re-arms when the disk is OK again.
        # Disk key -> the fault status already reported for it.
        self._alerted_disks: dict[str, str] = {}
        # Array capacity, cache pool capacity and disk temperature episodes.
        self._episodes = EpisodeTracker()
        # Set when a poll's checks were skipped by the array mute, so the
        # first poll after it (expiry or early unmute) re-arms.
        self._skipped_while_muted = False
        self._parity_active = False  # Whether a parity op was running last poll
        self._parity_start_sent = False  # Its "running" notice reached a chat
        self._parity_read_only = False  # The running op is a non-correcting check
        self._parity_progress: float | None = None  # Last reported, to tell a new run
        self._parity_gap = 0  # Polls in a row without a status during a run
        # What a finished run was called, while its error count is not known.
        self._parity_uncounted: str | None = None
        # Finished runs whose result has not reached a chat yet, oldest first.
        self._parity_results: list[tuple[str, str, Loudness, Severity]] = []

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def availability(self) -> "UnraidAvailability | None":
        return self._availability

    async def start(self) -> None:
        """Run the monitoring loop until stop(). Wrap in a task from startup.

        The loop runs in the caller's task, like every other monitor. It used
        to run in a task of its own while start() returned at once, so the
        task _BackgroundTasks tracked finished at boot and a crashed loop was
        invisible to any_monitor_alive().
        """
        if self._running:
            return

        self._running = True
        self._task = asyncio.current_task()
        logger.info("Array monitor started")
        try:
            await self._monitor_loop()
        finally:
            # A crashed loop reads as stopped, not as running with no polls.
            self._running = False
            self._task = None

    async def stop(self) -> None:
        """Stop the monitoring loop, waking it if it is asleep between polls."""
        self._running = False
        task = self._task
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        logger.info("Array monitor stopped")

    async def _monitor_loop(self) -> None:
        """Main monitoring loop."""
        while self._running:
            try:
                await self.check_once()
            except Exception as e:
                logger.error(f"Error in array monitor: {e}")

            await asyncio.sleep(self._config.poll_array_seconds)

    async def check_once(self) -> dict[str, Any] | None:
        """Check array status once and alert if needed.

        Returns:
            The array status dict, or None on error.
        """
        try:
            status = await self._client.get_array_status()
        except Exception as e:
            logger.error(f"Failed to get array status: {e}")
            if self._availability is not None:
                await self._availability.record_failure("array", e)
            return None

        if self._availability is not None:
            await self._availability.record_success("array")

        # Check if muted
        if self._mute_manager.is_array_muted():
            logger.debug("Array alerts muted, skipping checks")
            self._skipped_while_muted = True
            return status
        if self._skipped_while_muted:
            # The mute ended, by expiry or early: re-report what is true now.
            self._skipped_while_muted = False
            self.clear_alert_state()

        await self._check_capacity(status)
        await self._check_cache_pools(status.get("caches") or [])

        # Resolve this first: a running sync/rebuild explains disk statuses that
        # would otherwise read as faults.
        rebuilding = await self._check_parity_operation(status.get("parityCheckStatus") or {})

        # Check all disk types
        await self._check_disks(status.get("disks", []), "Data Disk", rebuilding)
        await self._check_disks(status.get("parities", []), "Parity Disk", rebuilding)
        await self._check_disks(status.get("caches", []), "Cache Disk", rebuilding)

        return status

    async def _check_parity_operation(self, parity_check: dict[str, Any]) -> bool:
        """Report parity sync/check progress and completion.

        Args:
            parity_check: The ``parityCheckStatus`` dict (may be empty).

        Returns:
            True while a parity operation that writes (sync, rebuild or a
            correcting check) is running or paused. A read-only check returns
            False: it writes nothing, so it excuses no disk status.
        """
        state = str(parity_check.get("status") or "").upper()
        self._parity_gap = self._parity_gap + 1 if self._parity_active and not state else 0
        if 0 < self._parity_gap <= PARITY_STATUS_GAP_POLLS:
            # No status is no reading: the run stays open, and its result
            # waits for a status that says how it ended. Not for ever, because
            # an open run excuses a disk that Unraid reports as invalid.
            active, read_only = True, self._parity_read_only
        else:
            active = parity_operation_active({"parityCheckStatus": parity_check})
            read_only = active and not parity_writing({"parityCheckStatus": parity_check})
            progress = parity_check.get("progress")
            restarted = False
            if active and isinstance(progress, (int, float)):
                restarted = self._parity_progress is not None and progress < self._parity_progress
                self._parity_progress = progress
            if (
                active and self._parity_active and not restarted
                and parity_check.get("correcting") is None
            ):
                # Not reported this time. A run proved read-only stays so, or
                # it would excuse a disk fault. Progress that went back is
                # another run, which may be a rebuild.
                read_only = self._parity_read_only

        if self._parity_active and not active:
            self._parity_finished(state, parity_check.get("errors"))
        elif active:
            self._parity_read_only = read_only
        elif self._parity_uncounted and state and parity_check.get("errors") is not None:
            self._parity_counted(self._parity_uncounted, state, parity_check["errors"])
        # Before any new run's notice, so the two read in order.
        while self._parity_results:
            title, message, loudness, severity = self._parity_results[0]
            if not await self._on_alert(
                title=title, message=message, alert_type="array",
                loudness=loudness, severity=severity,
            ):
                break
            self._parity_results.pop(0)

        if active and not self._parity_start_sent:
            # Recorded before the send: a finish with errors has to alert even
            # when the "running" notice never got through.
            self._parity_active = True
        if active and not self._parity_start_sent and not self._parity_results:
            progress = parity_check.get("progress")
            speed = parity_check.get("speed")
            verb = "paused" if state == "PAUSED" else "running"
            if read_only:
                title = f"Parity check {verb}"
                lines = [
                    "A read-only parity check is under way.",
                    "Nothing is being written; the array stays protected.",
                ]
            else:
                title = f"Parity operation {verb}"
                lines = [
                    "A parity sync, disk rebuild or correcting check is under way.",
                    "The array is *not* fully protected until it completes.",
                ]
            if progress is not None:
                lines.insert(0, f"Progress: {progress}%")
            if speed:
                lines.insert(1 if progress is not None else 0, f"Speed: {speed} MB/s")
            if state == "PAUSED":
                lines.insert(0, "Currently PAUSED.")
            self._parity_start_sent = await self._on_alert(
                title=title,
                message="\n".join(lines),
                alert_type="array",
                # Progress, not a problem: a disk fault during it alerts on its own.
                loudness=Loudness.SILENT,
                severity=Severity.INFO,
            )

        self._parity_active = active
        return active and not read_only

    def _parity_finished(self, state: str, errors: Any) -> None:
        """Record a run's result as it is seen, to be sent until a chat has it.

        Unraid's status describes the newest run only, so a result rebuilt on
        a later poll would be the next run's.
        """
        # errors is frequently null on a live server -- "unknown" is honest,
        # "0 errors" would be an invention.
        error_line = f"Errors: {errors}" if errors is not None else "Error count: not reported"
        noun = "Parity check" if self._parity_read_only else "Parity operation"
        self._parity_uncounted = noun if errors is None else None
        title, severity = parity_outcome(noun, state, errors)
        clean = state == "COMPLETED" and _reported_zero(errors)
        self._parity_results.append((
            title,
            f"Final status: {state or 'unknown'}\n{error_line}",
            Loudness.SILENT if clean else Loudness.NORMAL,
            severity,
        ))
        # Let a genuine fault on the rebuilt disk alert now it is no longer
        # excused by the sync.
        self._alerted_disks.clear()
        self._parity_start_sent = False
        self._parity_progress = None

    def _parity_counted(self, noun: str, state: str, errors: Any) -> None:
        """The error count came after the result. Say so, unless it is zero."""
        self._parity_uncounted = None
        if _reported_zero(errors):
            return
        title, severity = parity_outcome(noun, state, errors)
        self._parity_results.append((
            title,
            f"Final status: {state}\nErrors: {errors}\nUnraid reported the count after the finish.",
            Loudness.NORMAL,
            severity,
        ))

    async def _check_capacity(self, status: dict[str, Any]) -> None:
        """Alert once per episode while the array is past its usage threshold."""
        capacity = status.get("capacity")
        kilobytes = capacity.get("kilobytes") if isinstance(capacity, dict) else None
        if not isinstance(kilobytes, dict):
            kilobytes = {}
        used = _kib(kilobytes.get("used"))
        total = _kib(kilobytes.get("total"))
        if used is None or total is None or used < 0 or total <= 0:
            # A missing "used" once read as 0%: an incomplete poll between two
            # full ones sent "back to normal" and then "92% full" again. No
            # reading is no change.
            logger.debug(f"Array capacity incomplete this poll, skipping: {kilobytes!r}")
            return

        usage_percent = used / total * 100
        threshold = self._config.array_usage_threshold
        used_tb = used / _KIB_PER_TIB
        total_tb = total / _KIB_PER_TIB
        free_tb = (total - used) / _KIB_PER_TIB

        async def alert(notice: Notice) -> bool:
            body = (
                f"Usage: {usage_percent:.1f}% (threshold: {threshold}%)\n"
                f"Used: {used_tb:.2f} TB / {total_tb:.2f} TB\n"
                f"Free: {free_tb:.2f} TB"
            )
            if notice.reminder:
                body += f"\n\nStill over after {notice.open_for}."
            return await self._send(
                f"Array {usage_percent:.0f}% full", body, kind=ALERT_KIND_ARRAY_CAPACITY,
                loudness=notice.loudness(), severity=Severity.WARNING,
            )

        async def recover() -> bool:
            return await self._send(
                "Array usage back to normal",
                f"Usage: {usage_percent:.1f}% (threshold: {threshold}%)\n"
                f"Free: {free_tb:.2f} TB",
                alert_type="recovery", loudness=Loudness.SILENT, severity=Severity.GOOD,
            )

        await self._episodes.observe(
            "array:capacity", usage_percent, threshold,
            alert=alert, recover=recover, margin=CAPACITY_RECOVERY_MARGIN_PERCENT,
        )

    async def _check_cache_pools(self, caches: list[dict[str, Any]]) -> None:
        """Alert once per episode while a cache pool is past its usage threshold.

        The array total says nothing about a pool: a full cache stops Docker
        writes while the array sits half empty. Data disks get no capacity
        alert, because Unraid's fill-up allocation runs them near full on
        purpose.
        """
        for pool in cache_pools(caches):
            await self._check_pool(pool)

    async def _check_pool(self, pool: PoolUsage) -> None:
        threshold = self._config.cache_usage_threshold
        name = escape_markdown(pool.name)
        pct = pool.percent

        async def alert(notice: Notice) -> bool:
            body = (
                f"Pool: {name}\n"
                f"Usage: {pct:.1f}% (threshold: {threshold}%)\n"
                f"Used: {format_fs_amount(pool.used_kib, pool.size_kib)}, "
                f"{format_fs_free(pool.used_kib, pool.size_kib)}\n"
                f"Containers writing to it fail once it is full. "
                f"Run the mover or free some space."
            )
            if notice.reminder:
                body += f"\n\nStill over after {notice.open_for}."
            return await self._send(
                f"Cache pool {pool.name} {pct:.0f}% full", body, kind=ALERT_KIND_CACHE_USAGE,
                loudness=notice.loudness(), severity=Severity.WARNING,
            )

        async def recover() -> bool:
            return await self._send(
                f"Cache pool {pool.name} back to normal",
                f"Pool: {name}\nUsage: {pct:.1f}% (threshold: {threshold}%)",
                alert_type="recovery", loudness=Loudness.SILENT, severity=Severity.GOOD,
            )

        await self._episodes.observe(
            f"cache:{pool.name}", pct, threshold,
            alert=alert, recover=recover, margin=CAPACITY_RECOVERY_MARGIN_PERCENT,
        )

    async def _send(
        self, title: str, message: str, alert_type: str = "array", kind: str | None = None,
        *, loudness: Loudness, severity: Severity,
    ) -> bool:
        if kind is None:
            return bool(await self._on_alert(
                title=title, message=message, alert_type=alert_type, loudness=loudness,
                severity=severity,
            ))
        return bool(await self._on_alert(
            title=title, message=message, alert_type=alert_type, kind=kind, loudness=loudness,
            severity=severity,
        ))

    async def _check_disks(
        self,
        disks: list[dict[str, Any]],
        disk_type: str,
        rebuilding: bool = False,
    ) -> None:
        """Check disk temperatures and status.

        Args:
            disks: List of disk dicts.
            disk_type: Type of disk (e.g., "Data Disk", "Parity Disk").
            rebuilding: True while a parity sync/rebuild is running, which makes
                DISK_INVALID/DISK_NEW on the target expected rather than a fault.
        """
        for disk in disks:
            disk_name = disk.get("name", "Unknown")
            disk_key = f"{disk_type}:{disk_name}"

            temp = disk.get("temp")
            if temp is not None:
                try:
                    temp_value = int(temp)
                except (ValueError, TypeError):
                    logger.warning(f"Invalid temperature for {disk_name}: {temp}")
                else:
                    await self._check_disk_temp(disk_type, disk_name, temp_value)

            # Check disk status
            status = str(disk.get("status") or "")
            if not status:
                # Not reported is not "healthy": a known fault stays known.
                continue
            status_key = f"{disk_key}:status"

            verdict = disk_status_verdict(status, rebuilding)
            if verdict == "rebuilding":
                # Expected while the sync writes to this disk. Deliberately not
                # added to _alerted_disks, so a real fault appearing later still
                # alerts.
                logger.debug(
                    f"{disk_type} {disk_name} is {status} during a parity operation - expected"
                )
                continue

            if verdict == "fault":
                # One alert per fault. A disk that goes from one fault to a
                # different one (disabled, then missing) is news.
                if self._alerted_disks.get(status_key) != status and await self._send(
                        *self._disk_fault(disk_type, disk_name, status),
                        kind=ALERT_KIND_DISK_STATUS,
                        # A failing disk rings through quiet hours.
                        loudness=Loudness.URGENT,
                        severity=Severity.URGENT,
                ):
                    self._alerted_disks[status_key] = status
            else:
                # Status recovered - allow re-alerting. Only a disk that is
                # really fine earns the message; an emptied slot is not "back".
                if verdict == "ok" and status_key in self._alerted_disks and not await self._send(
                    f"{disk_label(disk_name, disk_type)} back to normal",
                    f"Disk: {escape_markdown(disk_name)}\nUnraid reports it as healthy again.",
                    alert_type="recovery", loudness=Loudness.SILENT, severity=Severity.GOOD,
                ):
                    continue  # not delivered; the next poll tries again
                self._alerted_disks.pop(status_key, None)

    @staticmethod
    def _disk_fault(disk_type: str, disk_name: str, status: str) -> tuple[str, str]:
        """(title, body) for a disk whose status is a fault, in words."""
        phrase, meaning = disk_status_words(status)
        code = status.replace("`", "") or "none"
        body = (
            f"Disk: {escape_markdown(disk_name)}\n"
            f"Status: {phrase} (`{code}`)\n"
            f"{meaning}"
        )
        return f"{disk_label(disk_name, disk_type)} {phrase}", body

    async def _check_disk_temp(self, disk_type: str, disk_name: str, temp: int) -> None:
        """One alert per hot-disk episode, a reminder, and one "normal" message."""
        threshold = self._config.disk_temp_threshold
        name = escape_markdown(disk_name)
        label = disk_label(disk_name, disk_type)

        async def alert(notice: Notice) -> bool:
            body = f"Disk: {name}\nTemperature: {temp}°C (threshold: {threshold}°C)"
            if notice.reminder:
                body += f"\n\nStill hot after {notice.open_for}."
            return await self._send(
                f"{label} hot ({temp}°C)", body, kind=ALERT_KIND_DISK_TEMP,
                loudness=notice.loudness(), severity=Severity.WARNING,
            )

        async def recover() -> bool:
            return await self._send(
                f"{label} temperature back to normal",
                f"Disk: {name} at {temp}°C (threshold: {threshold}°C)",
                alert_type="recovery", loudness=Loudness.SILENT, severity=Severity.GOOD,
            )

        await self._episodes.observe(
            f"temp:{disk_type}:{disk_name}", temp, threshold, alert=alert, recover=recover,
        )

    def clear_alert_state(self) -> None:
        """Re-arm after a mute ends, so the next poll re-reports what is true now.

        Disk statuses alert again. Open capacity and temperature episodes stay
        open but alert at once while still over: one that ended during the
        mute still gets its recovery message.
        """
        self._alerted_disks.clear()
        self._episodes.rearm_all()
        logger.debug("Cleared array alert state")
