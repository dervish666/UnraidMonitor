"""Memory pressure monitor for system-wide memory management."""

import asyncio
import logging
from dataclasses import dataclass
from enum import Enum, auto
from typing import Any, Callable, Awaitable

import docker
import psutil

from src.config import MemoryConfig
from src.constants import (
    MEMORY_CRITICAL_EXIT_MARGIN, MEMORY_MAX_OWED_RESULTS, MEMORY_TOP_CONSUMERS,
)
from src.monitors.resource_monitor import parse_container_stats
from src.utils.formatting import escape_markdown, format_bytes
from src.services.docker_client import DockerClientLike

logger = logging.getLogger(__name__)

# (name, memory_bytes | None) for each killable container offered in an alert.
# memory_bytes is None when its usage could not be read in time.
KillableEntry = tuple[str, "int | None"]


class MemoryState(Enum):
    """Current memory pressure state."""

    NORMAL = auto()
    WARNING = auto()  # Above warning threshold
    CRITICAL = auto()  # Above critical threshold
    KILLING = auto()  # Kill pending (countdown active)
    RECOVERING = auto()  # Killed containers, waiting for safe level


@dataclass
class KillResult:
    """Outcome of stopping (or restarting) a container, with memory context for the user."""

    success: bool
    name: str
    freed_bytes: int | None = None  # container memory just before the stop/restart
    system_percent: float | None = None  # system memory % afterwards
    system_available_bytes: int | None = None  # system memory free afterwards


class MemoryMonitor:
    """Monitors system memory and manages container lifecycle under pressure."""

    def __init__(
        self,
        docker_client: DockerClientLike,
        config: MemoryConfig,
        on_alert: Callable[[str, str, str, list[KillableEntry], list[KillableEntry]], Awaitable[bool]],
        on_ask_restart: Callable[[str], Awaitable[bool]],
        check_interval: int = 10,
        error_sleep: int = 30,
        stats_timeout: float = 8.0,
        protected_containers: list[str] | None = None,
    ):
        """Initialize memory monitor.

        Args:
            docker_client: Docker client for container control.
            config: Memory management configuration.
            on_alert: Callback for sending alerts
                (title, message, alert_type, killable, restartable).
                alert_type is "warning", "critical", or "info".
                killable and restartable are lists of (name, memory_bytes | None)
                tuples for the containers relevant to kill/restart buttons.
                Returns True once a chat accepted it.
            on_ask_restart: Callback for asking to restart a container.
                Returns True once a chat accepted it.
            check_interval: Seconds between memory checks.
            error_sleep: Seconds to sleep after an error.
            stats_timeout: Max seconds to spend reading killable container memory
                before falling back to showing names without memory figures.
            protected_containers: The global protected list. Never stopped,
                even when also listed as killable.
        """
        self._docker = docker_client
        self._config = config
        self._on_alert = on_alert
        self._on_ask_restart = on_ask_restart
        self._check_interval = check_interval
        self._error_sleep = error_sleep
        self._stats_timeout = stats_timeout
        self._protected = set(protected_containers or [])
        self._state = MemoryState.NORMAL
        self._killed_containers: list[str] = []
        # Stops that failed in this pressure event. Skipped when choosing the
        # next target, so a container Docker will not stop cannot pin the
        # monitor on one doomed attempt, and retries stay bounded.
        self._failed_kills: set[str] = set()
        self._running = False
        self._pending_kill: str | None = None
        self._kill_cancel_event: asyncio.Event | None = None
        self._restart_prompted = False
        # A warning or critical alert no chat accepted. Repeated on the next
        # check while the pressure lasts.
        self._alert_owed = False
        # Results ("Container Stopped") no chat accepted, oldest first.
        self._owed_results: list[tuple[str, str]] = []
        self._kill_lock = asyncio.Lock()

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def killed_containers(self) -> list[str]:
        """Containers stopped for memory and waiting on a restart answer."""
        return list(self._killed_containers)

    @property
    def pressure_active(self) -> bool:
        """True while a pressure event is open (anything but NORMAL)."""
        return self._state != MemoryState.NORMAL

    def is_enabled(self) -> bool:
        """Check if memory monitoring is enabled."""
        return self._config.enabled

    def get_memory_percent(self) -> float:
        """Get current system memory usage percentage."""
        return float(psutil.virtual_memory().percent)

    def _never_kill(self) -> set[str]:
        """Priority and protected containers. Read live: /manage edits apply."""
        return set(self._config.priority_containers) | self._protected

    async def _get_running_killable(self) -> list[str]:
        """Return killable containers that are currently running.

        Preserves the configured priority order (lowest priority first)
        and excludes any already stopped in this pressure event.
        """
        running_names = await asyncio.to_thread(
            lambda: {c.name for c in self._docker.containers.list()}
        )
        never = self._never_kill()
        return [
            name
            for name in self._config.killable_containers
            if name in running_names
            and name not in never
            and name not in self._killed_containers
            and name not in self._failed_kills
        ]

    async def _get_next_killable(self) -> str | None:
        """Get the next container to kill from the killable list.

        Returns the first running container from killable_containers
        that hasn't already been killed in this pressure event.
        """
        running_killable = await self._get_running_killable()
        return running_killable[0] if running_killable else None

    async def _get_running_restartable(self) -> list[str]:
        """Restart-offer containers that are currently running, config order."""
        running_names = await asyncio.to_thread(
            lambda: {c.name for c in self._docker.containers.list()}
        )
        return [name for name in self._config.restart_containers if name in running_names]

    @staticmethod
    def _sorted_by_memory(entries: list[KillableEntry]) -> list[KillableEntry]:
        """Sort (name, memory) entries largest first; unknown sizes go last."""
        return sorted(entries, key=lambda e: -1 if e[1] is None else e[1], reverse=True)

    async def _container_memory_bytes(self, name: str) -> int | None:
        """Current cache-adjusted memory usage (bytes) for a running container.

        Returns None if the container isn't running or its stats can't be read.
        Reuses the resource monitor's parser so the figure matches /resources.
        """
        try:
            def _get_stats() -> dict[str, Any] | None:
                container = self._docker.containers.get(name)
                if container.status != "running":
                    return None
                stats: dict[str, Any] = container.stats(stream=False)
                return stats

            raw_stats = await asyncio.to_thread(_get_stats)
            if raw_stats is None:
                return None
            return parse_container_stats(name, raw_stats).memory_bytes
        except docker.errors.NotFound:
            return None
        except Exception as e:
            logger.debug(f"Could not read memory for {name}: {e}")
            return None

    async def get_killable_memory(self) -> list[KillableEntry]:
        """Running killable containers paired with their current memory usage.

        Only the killable containers are queried (not every running container),
        and the whole batch is bounded by ``stats_timeout`` -- if Docker is slow
        under pressure we fall back to names with no memory figure rather than
        delay the alert.
        """
        names = await self._get_running_killable()
        if not names:
            return []
        try:
            mems = await asyncio.wait_for(
                asyncio.gather(*(self._container_memory_bytes(n) for n in names)),
                timeout=self._stats_timeout,
            )
        except asyncio.TimeoutError:
            logger.warning("Timed out reading killable container memory; showing names only")
            return [(name, None) for name in names]
        return list(zip(names, mems))

    async def get_restartable_memory(self) -> list[KillableEntry]:
        """Running restart-offer containers with current memory, largest first.

        Same bounded-batch approach as ``get_killable_memory`` -- if Docker is
        slow under pressure we fall back to names with no memory figure.
        """
        names = await self._get_running_restartable()
        if not names:
            return []
        try:
            mems = await asyncio.wait_for(
                asyncio.gather(*(self._container_memory_bytes(n) for n in names)),
                timeout=self._stats_timeout,
            )
        except asyncio.TimeoutError:
            logger.warning("Timed out reading restartable container memory; showing names only")
            return [(name, None) for name in names]
        return self._sorted_by_memory(list(zip(names, mems)))

    async def _memory_snapshot(self) -> list[KillableEntry]:
        """(name, memory_bytes) for every running container, bounded by stats_timeout.

        One batch feeds the whole warning alert (top consumers plus the
        kill/restart button lists) so the figures are consistent and Docker is
        only queried once. Returns [] when Docker is too slow or errors --
        callers fall back to the cheaper names-only lists.
        """
        try:
            names = await asyncio.to_thread(
                lambda: [c.name for c in self._docker.containers.list() if c.name]
            )
            mems = await asyncio.wait_for(
                asyncio.gather(*(self._container_memory_bytes(n) for n in names)),
                timeout=self._stats_timeout,
            )
            return list(zip(names, mems))
        except asyncio.TimeoutError:
            logger.warning("Timed out reading container memory snapshot")
            return []
        except Exception as e:
            logger.warning(f"Could not snapshot container memory: {e}")
            return []

    def _system_memory(self) -> tuple[float, int]:
        """Current system memory as (percent_used, available_bytes)."""
        vm = psutil.virtual_memory()
        return float(vm.percent), int(vm.available)

    async def _stop_container(self, name: str) -> KillResult:
        """Stop a container and record it as killed (or as a failed attempt).

        freed_bytes is the container's memory just before the stop, when it
        could be read.
        """
        freed = await self._container_memory_bytes(name)
        try:
            def _do_stop() -> None:
                container = self._docker.containers.get(name)
                container.stop(timeout=10)

            await asyncio.to_thread(_do_stop)
            self._killed_containers.append(name)
            logger.info(f"Stopped container {name} due to memory pressure")
            return KillResult(True, name, freed)
        except docker.errors.NotFound:
            logger.warning(f"Container {name} not found when trying to stop")
        except Exception as e:
            logger.error(f"Failed to stop container {name}: {e}")
        self._failed_kills.add(name)
        return KillResult(False, name, freed)

    async def _report(self, title: str, message: str) -> None:
        """Send the outcome of a stop, keeping it for the next check if it fails.

        The stop itself never waits for Telegram: protecting the priority
        services is the point, and an outage is no reason to let the host run
        out of memory. What was done must still reach the user.
        """
        if not await self._on_alert(title, message, "info", [], []):
            self._owed_results.append((title, message))
            del self._owed_results[:-MEMORY_MAX_OWED_RESULTS]

    async def _send_owed_results(self) -> None:
        while self._owed_results:
            title, message = self._owed_results[0]
            late = f"{message}\n\nSent late: Telegram could not be reached at the time."
            if not await self._on_alert(title, late, "info", [], []):
                return
            self._owed_results.pop(0)

    async def _check_memory(self) -> None:
        """Check memory and handle state transitions."""
        await self._send_owed_results()
        percent = self.get_memory_percent()

        if self._state == MemoryState.NORMAL:
            if percent >= self._config.critical_threshold:
                self._state = MemoryState.CRITICAL
                await self._handle_critical(percent)
            elif percent >= self._config.warning_threshold:
                self._state = MemoryState.WARNING
                await self._handle_warning(percent)

        elif self._state == MemoryState.WARNING:
            if percent >= self._config.critical_threshold:
                self._state = MemoryState.CRITICAL
                await self._handle_critical(percent)
            elif percent < self._config.safe_threshold:
                # Hysteresis: hovering between safe and warning stays WARNING,
                # so a reading wobbling across the warning line alerts once.
                self._state = MemoryState.NORMAL
                self._killed_containers.clear()
                self._failed_kills.clear()
                self._restart_prompted = False
                self._alert_owed = False
                logger.info("Memory returned to normal levels")
            elif self._alert_owed:
                await self._handle_warning(percent)

        elif self._state == MemoryState.CRITICAL:
            # Every state must handle both directions, or the monitor goes
            # quiet for good. Dropping out of the critical band re-arms it: a
            # later climb back re-enters CRITICAL through WARNING and alerts,
            # which it could not do while parked here after a cancelled or
            # skipped kill.
            if percent < self._config.critical_threshold - MEMORY_CRITICAL_EXIT_MARGIN:
                if self._killed_containers:
                    self._state = MemoryState.RECOVERING
                elif percent < self._config.safe_threshold:
                    self._state = MemoryState.NORMAL
                    self._failed_kills.clear()
                    self._restart_prompted = False
                    self._alert_owed = False
                else:
                    self._state = MemoryState.WARNING
            elif self._alert_owed and percent >= self._config.critical_threshold:
                await self._handle_critical(percent)

        elif self._state == MemoryState.RECOVERING:
            if percent >= self._config.critical_threshold:
                self._state = MemoryState.CRITICAL
                await self._handle_critical(percent)
            elif (
                percent <= self._config.safe_threshold
                and self._killed_containers
                and not self._restart_prompted
            ):
                container = self._killed_containers[0]
                # Set before the send, so an answer that arrives during it is
                # not overwritten; taken back when no chat got the question.
                self._restart_prompted = True
                if not await self._on_ask_restart(container):
                    self._restart_prompted = False

    async def _handle_warning(self, percent: float) -> None:
        """Handle warning state - notify user.

        The alert lists the top memory consumers across all running containers
        and offers restart/stop buttons for the configured lists, largest
        first. Only running containers are offered -- stopped ones can't free
        any memory.
        """
        snapshot = await self._memory_snapshot()
        if snapshot:
            by_name = dict(snapshot)
            never = self._never_kill()
            killable = self._sorted_by_memory([
                (name, by_name[name])
                for name in self._config.killable_containers
                if name in by_name and name not in self._killed_containers and name not in never
            ])
            restartable = self._sorted_by_memory([
                (name, by_name[name])
                for name in self._config.restart_containers
                if name in by_name
            ])
        else:
            # Snapshot failed/timed out: still offer the buttons, just
            # without memory figures.
            killable = [(name, None) for name in await self._get_running_killable()]
            restartable = [(name, None) for name in await self._get_running_restartable()]

        top = sorted(
            ((name, mem) for name, mem in snapshot if mem),
            key=lambda e: e[1],
            reverse=True,
        )[:MEMORY_TOP_CONSUMERS]
        lines = [f"Memory at {percent:.0f}%."]
        if top:
            lines.append("\nTop memory users:")
            lines.extend(
                f"{i}. {escape_markdown(name)} — {format_bytes(mem)}" for i, (name, mem) in enumerate(top, 1)
            )
        if not killable and not restartable:
            lines.append("\nNo killable or restartable containers are running.")
        self._alert_owed = not await self._on_alert(
            "Memory Warning", "\n".join(lines), "warning", killable, restartable,
        )

    async def _handle_critical(self, percent: float) -> None:
        """Handle critical state - prepare to kill."""
        next_kill = await self._get_next_killable()
        restartable = await self.get_restartable_memory()
        if next_kill:
            # Cancellable from the moment the first chat can see the alert,
            # not only once every chat has been sent it.
            self._kill_cancel_event = asyncio.Event()
            self._pending_kill = next_kill
            self._alert_owed = False
            mem = await self._container_memory_bytes(next_kill)
            using = f" (using {format_bytes(mem)})" if mem else ""
            message = (
                f"Memory critical ({percent:.0f}%). "
                f"Will stop {escape_markdown(next_kill)}{using} in {self._config.kill_delay_seconds} seconds "
                f"to protect priority services."
            )
            await self._on_alert(
                "Memory Critical", message, "critical", [(next_kill, mem)], restartable,
            )
        else:
            message = f"Memory critical ({percent:.0f}%) but no killable containers available!"
            self._alert_owed = not await self._on_alert(
                "Memory Critical - No Action Available", message, "critical", [], restartable,
            )

    async def _execute_kill_countdown(self) -> bool:
        """Execute the kill countdown for pending container.

        Returns True if a container was stopped.
        """
        async with self._kill_lock:
            if not self._pending_kill:
                return False
            container_name = self._pending_kill
            if self._kill_cancel_event is None:
                self._kill_cancel_event = asyncio.Event()
            cancel_event = self._kill_cancel_event

        # Wait outside the lock so cancel_pending_kill can acquire it
        try:
            await asyncio.wait_for(
                cancel_event.wait(),
                timeout=self._config.kill_delay_seconds
            )
            async with self._kill_lock:
                logger.info(f"Kill of {container_name} was cancelled")
                self._pending_kill = None
                self._kill_cancel_event = None
            return False
        except asyncio.TimeoutError:
            pass

        async with self._kill_lock:
            if self._pending_kill != container_name:
                logger.info(f"Pending kill changed, aborting kill of {container_name}")
                self._kill_cancel_event = None
                return False

            if cancel_event.is_set():
                logger.info(f"Kill of {container_name} was cancelled (late)")
                self._pending_kill = None
                self._kill_cancel_event = None
                return False

            killed = False
            stop_failed = False
            percent = self.get_memory_percent()
            if container_name in self._never_kill():
                # Re-checked at the last moment: the lists can change during
                # the countdown, and the selection-time filter is not enough.
                logger.warning(f"Not stopping {container_name}: it is priority or protected")
                self._failed_kills.add(container_name)
                stop_failed = True
            elif percent >= self._config.critical_threshold:
                result = await self._stop_container(container_name)
                killed = result.success
                now_percent, available = self._system_memory()
                if killed:
                    freed_note = (
                        f" It was using ~{format_bytes(result.freed_bytes)}."
                        if result.freed_bytes else ""
                    )
                    await self._report(
                        "Container Stopped",
                        f"Stopped {escape_markdown(container_name)} to free memory.{freed_note} "
                        f"System memory now {now_percent:.0f}% ({format_bytes(available)} free).",
                    )
                else:
                    stop_failed = True
                    await self._report(
                        "Could Not Stop Container",
                        f"Tried to stop {escape_markdown(container_name)} to free memory, and Docker refused. "
                        f"System memory still {now_percent:.0f}% ({format_bytes(available)} free).",
                    )
            else:
                logger.info(f"Memory recovered, not killing {container_name}")

            self._pending_kill = None
            self._kill_cancel_event = None

        if stop_failed:
            # Still critical with nothing lined up: pick the next target (the
            # failed one is now excluded) instead of sitting in CRITICAL with
            # no countdown. Each container is tried at most once per event.
            percent = self.get_memory_percent()
            if percent >= self._config.critical_threshold:
                await self._handle_critical(percent)
        return killed

    async def cancel_pending_kill(self) -> bool:
        """Cancel a pending kill. Returns True if there was one to cancel."""
        async with self._kill_lock:
            if self._pending_kill and self._kill_cancel_event:
                self._kill_cancel_event.set()
                return True
            return False

    async def kill_container(self, name: str) -> KillResult:
        """Kill a container immediately (from button press).

        Cancels any pending auto-kill first, then stops the named container.
        Returns a KillResult carrying how much memory the container was using
        and the system memory level after the stop, so the user gets feedback.
        """
        if name in self._protected:
            logger.warning(f"Refusing to stop protected container {name}")
            return KillResult(False, name)

        # Cancel any pending auto-kill to avoid double-stopping
        await self.cancel_pending_kill()

        # Capture usage before stopping -- afterwards the container is gone.
        freed = await self._container_memory_bytes(name)

        try:
            def _do_kill() -> None:
                container = self._docker.containers.get(name)
                container.stop(timeout=10)

            await asyncio.to_thread(_do_kill)
            # Track it for the restart prompt only inside a pressure event.
            # Outside one (a kill button on an Unraid server alert) nothing
            # would ever clear the entry, and it would be excluded from
            # auto-kill for the life of the process.
            if self._state != MemoryState.NORMAL and name not in self._killed_containers:
                self._killed_containers.append(name)
            logger.info(f"Stopped container {name} via kill button")
            percent, available = self._system_memory()
            return KillResult(True, name, freed, percent, available)
        except docker.errors.NotFound:
            logger.warning(f"Container {name} not found when trying to kill")
            return KillResult(False, name)
        except Exception as e:
            logger.error(f"Failed to kill container {name}: {e}")
            return KillResult(False, name)

    def get_pending_kill(self) -> str | None:
        """Get the name of the container pending kill, if any."""
        return self._pending_kill

    async def restart_container(self, name: str) -> KillResult:
        """Restart a container to reclaim its memory (from button press).

        The gentle alternative to a kill, for services that grow but recover
        after a bounce (e.g. Plex). If this container is the pending auto-kill
        target the countdown is cancelled -- the restart already frees its
        memory. Returns a KillResult whose freed_bytes is what the container
        was using just before the restart.
        """
        async with self._kill_lock:
            if self._pending_kill == name and self._kill_cancel_event:
                self._kill_cancel_event.set()

        # Capture usage before restarting -- afterwards it starts fresh.
        freed = await self._container_memory_bytes(name)

        try:
            def _do_restart() -> None:
                container = self._docker.containers.get(name)
                container.restart(timeout=10)

            await asyncio.to_thread(_do_restart)
            logger.info(f"Restarted container {name} to reclaim memory")
            percent, available = self._system_memory()
            return KillResult(True, name, freed, percent, available)
        except docker.errors.NotFound:
            logger.warning(f"Container {name} not found when trying to restart")
            return KillResult(False, name)
        except Exception as e:
            logger.error(f"Failed to restart container {name}: {e}")
            return KillResult(False, name)

    async def confirm_restart(self, name: str) -> bool:
        """Confirm restart of a killed container.

        Returns True if container was started successfully.
        """
        async with self._kill_lock:
            if name not in self._killed_containers:
                return False

        try:
            def _do_start() -> None:
                container = self._docker.containers.get(name)
                container.start()

            await asyncio.to_thread(_do_start)

            async with self._kill_lock:
                self._killed_containers.remove(name)
                self._restart_prompted = False
                logger.info(f"Restarted container {name}")
                if not self._killed_containers:
                    self._state = MemoryState.NORMAL

            return True
        except Exception as e:
            logger.error(f"Failed to restart container {name}: {e}")
            return False

    async def decline_restart(self, name: str) -> None:
        """Decline restart of a killed container."""
        async with self._kill_lock:
            if name in self._killed_containers:
                self._killed_containers.remove(name)
                logger.info(f"User declined restart of {name}")

            # Re-arm so the next killed container gets its own prompt.
            self._restart_prompted = False
            if not self._killed_containers:
                self._state = MemoryState.NORMAL

    def get_killed_containers(self) -> list[str]:
        """Get list of containers killed in this pressure event."""
        return self._killed_containers.copy()

    async def start(self) -> None:
        """Start the memory monitoring loop."""
        if not self.is_enabled():
            logger.info("Memory monitoring disabled")
            return

        self._running = True
        logger.info("Memory monitor started")

        while self._running:
            try:
                await self._check_memory()

                # Handle kill countdown if in critical state with pending kill
                if self._state == MemoryState.CRITICAL and self._pending_kill:
                    if await self._execute_kill_countdown():
                        # Wait for stabilization, then either line up the
                        # next kill or start recovering.
                        await asyncio.sleep(self._config.stabilization_wait)
                        percent = self.get_memory_percent()
                        if percent >= self._config.critical_threshold:
                            await self._handle_critical(percent)
                        else:
                            self._state = MemoryState.RECOVERING
                        continue

                await asyncio.sleep(self._check_interval)

            except asyncio.CancelledError:
                logger.info("Memory monitor cancelled")
                raise
            except Exception as e:
                logger.error(f"Error in memory monitor: {e}")
                await asyncio.sleep(self._error_sleep)

    def stop(self) -> None:
        """Stop the memory monitoring loop."""
        self._running = False
        logger.info("Memory monitor stopped")
