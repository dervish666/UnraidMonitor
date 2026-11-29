"""Unraid system monitor for CPU, memory, and temperature monitoring."""

import asyncio
import logging
import time
from typing import Any, Callable, Awaitable, TYPE_CHECKING

from src.alerts.episodes import EpisodeTracker, Notice
from src.alerts.loudness import Loudness
from src.alerts.severity import Severity
from src.constants import (
    ALERT_KIND_CPU_TEMP,
    ALERT_KIND_CPU_USAGE,
    ALERT_KIND_MEMORY,
    EPISODE_RECOVERY_RATIO,
)

if TYPE_CHECKING:
    from src.config import UnraidConfig
    from src.unraid.client import UnraidClientWrapper
    from src.alerts.server_mute_manager import ServerMuteManager
    from src.unraid.monitors.availability import UnraidAvailability

logger = logging.getLogger(__name__)

# Consecutive over-threshold polls before a CPU usage alert: one 30s sample is
# a compile or a scan, two in a row is load worth hearing about.
_CPU_SUSTAINED_POLLS = 2

# How long cached metrics remain valid before a fresh fetch is needed
_CACHE_TTL = 30  # seconds


class UnraidSystemMonitor:
    """Monitors Unraid system metrics and triggers alerts."""

    def __init__(
        self,
        client: "UnraidClientWrapper",
        config: "UnraidConfig",
        on_alert: Callable[..., Awaitable[bool]],
        mute_manager: "ServerMuteManager",
        availability: "UnraidAvailability | None" = None,
        memory_alerts: bool = True,
    ):
        """Initialize system monitor.

        Args:
            client: Connected UnraidClientWrapper.
            config: Unraid configuration with thresholds.
            on_alert: Async callback for sending alerts.
            mute_manager: Server mute manager.
            availability: Shared API-availability ladder (also fed by the
                array monitor), or None to skip outage alerts.
            memory_alerts: False when memory_management is on, so the
                MemoryMonitor is the only voice on memory pressure.
        """
        self._client = client
        self._config = config
        self._on_alert = on_alert
        self._mute_manager = mute_manager
        self._availability = availability
        self._running = False
        self._memory_alerts = memory_alerts
        self._episodes = EpisodeTracker()
        self._cpu_over_polls = 0
        # Set when a poll's checks were skipped by the system mute, so the
        # first poll after it (expiry or early unmute) re-arms.
        self._skipped_while_muted = False
        self._cached_metrics: dict[str, Any] | None = None
        self._cached_array: dict[str, Any] | None = None
        self._metrics_cache_time: float = 0.0
        self._array_cache_time: float = 0.0

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def availability(self) -> "UnraidAvailability | None":
        return self._availability

    async def start(self) -> None:
        """Start the monitoring loop.

        Runs as a long-lived coroutine — wrap in asyncio.create_task() from main.
        """
        if self._running:
            return

        self._running = True
        logger.info("Unraid system monitor started")

        while self._running:
            try:
                await self.check_once()
            except Exception as e:
                logger.error(f"Error in system monitor: {e}")

            await asyncio.sleep(self._config.poll_system_seconds)

    async def stop(self) -> None:
        """Stop the monitoring loop."""
        self._running = False
        logger.info("Unraid system monitor stopped")

    async def check_once(self) -> dict[str, Any] | None:
        """Check system metrics once and alert if needed.

        Returns:
            The metrics dict, or None on error.
        """
        try:
            metrics = await self._client.get_system_metrics()
        except Exception as e:
            logger.error(f"Failed to get system metrics: {e}")
            if self._availability is not None:
                await self._availability.record_failure("system", e)
            return None

        if self._availability is not None:
            await self._availability.record_success("system")
        self._cached_metrics = metrics
        self._metrics_cache_time = time.monotonic()

        # Check if muted
        if self._mute_manager.is_server_muted():
            logger.debug("Server alerts muted, skipping checks")
            self._skipped_while_muted = True
            return metrics
        if self._skipped_while_muted:
            # The mute ended, by expiry or early: what the episodes remember
            # is from before it, so re-report what is true now.
            self._skipped_while_muted = False
            self.clear_alert_state()

        # Check CPU temperature (None when not available from GraphQL schema)
        cpu_temp = metrics.get("cpu_temperature")
        if cpu_temp is not None:
            threshold = self._config.cpu_temp_threshold
            await self._episodes.observe(
                "cpu_temp", cpu_temp, threshold,
                alert=self._sender(
                    f"High CPU temperature ({cpu_temp:.0f}°C)",
                    f"Temperature: {cpu_temp:.1f}°C (threshold: {threshold}°C)\n"
                    f"Current load: {metrics.get('cpu_percent', 0):.1f}%",
                    ALERT_KIND_CPU_TEMP,
                ),
                recover=self._recovery(
                    "CPU temperature back to normal", f"CPU at {cpu_temp:.1f}°C (threshold {threshold}°C)."
                ),
            )

        # Check CPU usage
        cpu_percent = metrics.get("cpu_percent", 0)
        cpu_threshold = self._config.cpu_usage_threshold
        if cpu_percent > cpu_threshold:
            self._cpu_over_polls += 1
        else:
            self._cpu_over_polls = 0
        if self._cpu_over_polls >= _CPU_SUSTAINED_POLLS:
            temp_info = f"\nTemperature: {cpu_temp:.1f}°C" if cpu_temp is not None else ""
            await self._episodes.problem(
                "cpu_usage",
                self._sender(
                    f"High CPU usage ({cpu_percent:.0f}%)",
                    f"Usage: {cpu_percent:.1f}% (threshold: {cpu_threshold}%){temp_info}",
                    ALERT_KIND_CPU_USAGE,
                ),
            )
        elif cpu_percent <= cpu_threshold * EPISODE_RECOVERY_RATIO:
            await self._episodes.clear(
                "cpu_usage",
                self._recovery(
                    "CPU load back to normal", f"CPU at {cpu_percent:.1f}% (threshold {cpu_threshold}%)."
                ),
            )

        # Check memory usage. With memory management on, MemoryMonitor owns
        # memory pressure (its Warning fires at the same 90% this "Critical"
        # did, so the user got both with contradictory severity).
        memory_percent = metrics.get("memory_percent", 0)
        mem_threshold = self._config.memory_usage_threshold
        if self._memory_alerts:
            memory_gb = metrics.get("memory_used", 0) / (1024**3)
            memory_total_gb = metrics.get("memory_total", 0) / (1024**3)
            used_line = (
                f"Used: {memory_gb:.1f} of {memory_total_gb:.1f} GB"
                if memory_total_gb else f"Used: {memory_gb:.1f} GB"
            )
            await self._episodes.observe(
                "memory", memory_percent, mem_threshold,
                alert=self._sender(
                    f"Memory critical ({memory_percent:.0f}%)",
                    f"Usage: {memory_percent:.1f}% (threshold: {mem_threshold}%)\n{used_line}",
                    ALERT_KIND_MEMORY,
                ),
                recover=self._recovery(
                    "Memory back to normal",
                    f"Memory at {memory_percent:.1f}% (threshold {mem_threshold}%).",
                ),
            )

        return metrics

    def _sender(self, title: str, message: str, kind: str) -> Callable[[Notice], Awaitable[bool]]:
        """The send for one episode alert; a reminder says how long it has run."""
        async def send(notice: Notice) -> bool:
            body = message
            if notice.reminder:
                body += f"\n\nStill going after {notice.open_seconds / 3600:.0f}h."
            urgent = kind == ALERT_KIND_MEMORY
            return bool(await self._on_alert(
                title=title, message=body, alert_type="server", kind=kind,
                # Memory this high with memory management off can take the
                # server down before morning, so it rings through quiet hours.
                loudness=notice.loudness(Loudness.URGENT if urgent else Loudness.NORMAL),
                # A silent reminder is still the same problem.
                severity=Severity.URGENT if urgent else Severity.WARNING,
            ))
        return send

    def _recovery(self, title: str, message: str) -> Callable[[], Awaitable[bool]]:
        async def send() -> bool:
            return bool(await self._on_alert(
                title=title, message=message, alert_type="recovery", loudness=Loudness.SILENT,
                severity=Severity.GOOD,
            ))
        return send

    def clear_alert_state(self) -> None:
        """Re-arm after a mute ends, so a problem still there is announced again.

        Open episodes stay open: one that ended during the mute still gets its
        recovery message.
        """
        self._episodes.rearm_all()

    async def get_current_metrics(self) -> dict[str, Any] | None:
        """Get current metrics, using cache if fresh.

        Returns:
            Metrics dict or None on error.
        """
        if self._cached_metrics is not None and (time.monotonic() - self._metrics_cache_time) < _CACHE_TTL:
            return self._cached_metrics
        try:
            metrics = await self._client.get_system_metrics()
            self._cached_metrics = metrics
            self._metrics_cache_time = time.monotonic()
            return metrics
        except Exception as e:
            logger.error(f"Failed to get system metrics: {e}")
            return None

    async def get_array_status(self) -> dict[str, Any] | None:
        """Get array status, using cache if fresh.

        Returns:
            Array status dict or None on error.
        """
        if self._cached_array is not None and (time.monotonic() - self._array_cache_time) < _CACHE_TTL:
            return self._cached_array
        try:
            result = await self._client.get_array_status()
            self._cached_array = result
            self._array_cache_time = time.monotonic()
            return result
        except Exception as e:
            logger.error(f"Failed to get array status: {e}")
            return None
