"""Memory pressure monitor for system-wide memory management."""

import asyncio
import logging
import secrets
import time
from dataclasses import dataclass
from enum import Enum, auto
from typing import Any, Callable, Awaitable, Iterable

import docker
import psutil

from src.config import MemoryConfig
from src.constants import (
    MEMORY_CRITICAL_EXIT_MARGIN, MEMORY_MAX_OWED_RESULTS, MEMORY_TOP_CONSUMERS,
)
from src.monitors.resource_monitor import parse_container_stats
from src.utils.formatting import escape_markdown, format_bytes
from src.services.docker_client import DockerClientLike, memory_stats, running_containers

logger = logging.getLogger(__name__)

# (name, memory_bytes | None) for each killable container offered in an alert.
# memory_bytes is None when its usage could not be read in time.
KillableEntry = tuple[str, "int | None"]


class MemoryState(Enum):
    """Current memory pressure state."""

    NORMAL = auto()
    WARNING = auto()  # Above warning threshold
    CRITICAL = auto()  # Above critical threshold
    RECOVERING = auto()  # Killed containers, waiting for safe level


@dataclass
class KillResult:
    """Outcome of stopping (or restarting) a container, with memory context for the user."""

    success: bool
    name: str
    freed_bytes: int | None = None  # container memory just before the stop/restart
    system_percent: float | None = None  # system memory % afterwards
    system_available_bytes: int | None = None  # system memory free afterwards


@dataclass(eq=False)
class _OwedResult:
    """The outcome of a stop, until a chat has it."""

    title: str
    message: str
    alert_type: str = "info"
    late: bool = False


class MemoryMonitor:
    """Monitors system memory and manages container lifecycle under pressure."""

    def __init__(
        self,
        docker_client: DockerClientLike,
        config: MemoryConfig,
        on_alert: Callable[..., Awaitable[bool]],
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
                alert_type is "warning", "critical", "info" (a stop, done or
                failed) or "notice" (nothing was done, sent silently). With
                a countdown there are two more arguments: the token its
                "Don't stop it" button gives to ``cancel_pending_kill()``, and
                a function to call as each chat gets the alert.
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
        # Containers stopped for memory, each owed a restart question. Only
        # that: whether one may be stopped again is decided by it running.
        self._killed_containers: list[str] = []
        # Those of them already asked about, so an unanswered (or failed)
        # restart never holds back the question about the next one.
        self._restart_asked: set[str] = set()
        # Stops that failed in this pressure event. Skipped when choosing the
        # next target, so a container Docker will not stop cannot pin the
        # monitor on one doomed attempt, and retries stay bounded.
        self._failed_kills: set[str] = set()
        self._running = False
        self._pending_kill: str | None = None
        self._kill_cancel_event: asyncio.Event | None = None
        # Names one countdown, so an earlier alert's button cannot cancel a
        # later one, for the same container or after a bot restart either.
        self._countdown_token = ""
        # When the countdown in progress runs out (monotonic).
        self._countdown_ends: float | None = None
        # Restart questions that may still be going out, by container.
        self._question_sends: dict[str, asyncio.Future[bool]] = {}
        # Sends that outlasted the time the loop waits for one.
        self._late_sends: set[asyncio.Future[bool]] = set()
        # The latest warning or critical alert, which may still be going out.
        self._alert_send: asyncio.Future[bool] | None = None
        # A warning or critical alert no chat accepted. Repeated on the next
        # check while the pressure lasts.
        self._alert_owed = False
        # Docker could not say what is running when memory went critical, so no
        # target was chosen. Tried again on each check while it is critical.
        self._selection_failed = False
        # When (monotonic) to choose another target, if memory is critical then.
        # Set when a countdown ends without a stop and the user did not say no.
        self._retarget_at: float | None = None
        self._stats_semaphore = asyncio.Semaphore(10)
        # Results ("Container Stopped") no chat has yet, oldest first, and the
        # one task that sends them.
        self._owed_results: list[_OwedResult] = []
        self._result_sender: asyncio.Task[None] | None = None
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

    async def _list_running(self) -> dict[str, Any]:
        """Running containers by name, from one Docker call."""
        return await asyncio.to_thread(running_containers, self._docker)

    def _killable_among(self, running: Iterable[str]) -> list[str]:
        """Killable containers in *running*.

        Preserves the configured priority order (lowest priority first). One
        stopped earlier in this event counts again once it is running: someone
        started it, and it may be what is filling the memory now.
        """
        running_names = set(running)
        never = self._never_kill()
        return [
            name
            for name in self._config.killable_containers
            if name in running_names
            and name not in never
            and name not in self._failed_kills
        ]

    def _restartable_among(self, running: Iterable[str]) -> list[str]:
        """Restart-offer containers in *running*, config order."""
        running_names = set(running)
        return [name for name in self._config.restart_containers if name in running_names]

    @staticmethod
    def _sorted_by_memory(entries: list[KillableEntry]) -> list[KillableEntry]:
        """Sort (name, memory) entries largest first; unknown sizes go last."""
        return sorted(entries, key=lambda e: -1 if e[1] is None else e[1], reverse=True)

    async def _container_memory_bytes(self, name: str, listed: Any = None) -> int | None:
        """Current cache-adjusted memory usage (bytes) for a running container.

        *listed* is its entry from ``_list_running()``, when there is one, which
        saves looking it up again. Returns None if the container isn't running
        or its stats can't be read. Reuses the resource monitor's parser so the
        figure matches /resources.
        """
        try:
            def _get_stats() -> dict[str, Any] | None:
                container = listed
                if container is None:
                    container = self._docker.containers.get(name)
                    if container.status != "running":
                        return None
                return memory_stats(container)

            async with self._stats_semaphore:
                raw_stats = await asyncio.to_thread(_get_stats)
            if raw_stats is None:
                return None
            return parse_container_stats(name, raw_stats).memory_bytes
        except docker.errors.NotFound:
            return None
        except Exception as e:
            logger.debug(f"Could not read memory for {name}: {e}")
            return None

    async def _read_memory(
        self, names: list[str], running: dict[str, Any], what: str,
    ) -> list[KillableEntry]:
        """*names* with their memory, the whole batch bounded by ``stats_timeout``.

        If Docker is slow under pressure this falls back to names with no
        memory figure rather than delay the alert.
        """
        if not names:
            return []
        try:
            mems = await asyncio.wait_for(
                asyncio.gather(*(self._container_memory_bytes(n, running.get(n)) for n in names)),
                timeout=self._stats_timeout,
            )
        except asyncio.TimeoutError:
            logger.warning(f"Timed out reading {what} container memory; showing names only")
            return [(name, None) for name in names]
        return list(zip(names, mems))

    async def get_restartable_memory(
        self, running: dict[str, Any] | None = None,
    ) -> list[KillableEntry]:
        """Running restart-offer containers with current memory, largest first."""
        if running is None:
            running = await self._list_running()
        return self._sorted_by_memory(
            await self._read_memory(self._restartable_among(running), running, "restartable")
        )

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
            self._record_stopped(name)
            logger.info(f"Stopped container {name} due to memory pressure")
            return KillResult(True, name, freed)
        except docker.errors.NotFound:
            logger.warning(f"Container {name} not found when trying to stop")
        except Exception as e:
            logger.error(f"Failed to stop container {name}: {e}")
        self._failed_kills.add(name)
        return KillResult(False, name, freed)

    def _report(self, title: str, message: str, alert_type: str = "info") -> None:
        """Queue the outcome of a stop for the chat, without waiting for it.

        Protecting the priority services is the point, and neither an outage
        nor a Telegram that hangs is a reason to let the host run out of
        memory: the next stop must not wait for this one's message.
        """
        self._owed_results.append(_OwedResult(title, message, alert_type))
        del self._owed_results[:-MEMORY_MAX_OWED_RESULTS]
        self._send_owed_results()

    def _report_not_stopped(self, name: str, percent: float) -> None:
        self._report(
            "Container Not Stopped",
            f"Memory is at {percent:.1f}%, back under the {self._config.critical_threshold}% limit, "
            f"so {escape_markdown(name)} was left running. "
            "If it turns critical again, you get a new countdown.",
            alert_type="notice",
        )

    def _send_owed_results(self) -> None:
        """Start sending what is owed, unless a send is still under way."""
        if self._owed_results and (self._result_sender is None or self._result_sender.done()):
            self._result_sender = asyncio.create_task(self._deliver_results())

    async def _deliver_results(self) -> None:
        """Send owed results in order. The first failure leaves the rest to the next check."""
        while self._owed_results:
            result = self._owed_results[0]
            message = result.message
            if result.late:
                message += "\n\nSent late: Telegram could not be reached at the time."
            try:
                sent = await self._on_alert(result.title, message, result.alert_type, [], [])
            except Exception as e:
                logger.error(f"Could not send '{result.title}': {e}")
                sent = False
            if not sent:
                for owed in self._owed_results:
                    owed.late = True
                return
            # By identity: the bound may have dropped it during the send.
            if result in self._owed_results:
                self._owed_results.remove(result)

    async def _check_memory(self) -> None:
        """Check memory and act on it, then retry what an outage held back."""
        await self._check_level()
        if self._pending_kill is None:
            self._send_owed_results()

    async def _check_level(self) -> None:
        """Read memory and handle state transitions."""
        percent = self.get_memory_percent()
        if percent > self._config.safe_threshold:
            self._withdraw_questions()

        if self._state == MemoryState.NORMAL:
            if percent >= self._config.critical_threshold:
                self._state = MemoryState.CRITICAL
                await self._handle_critical(percent)
            elif percent >= self._config.warning_threshold:
                self._state = MemoryState.WARNING
                await self._handle_warning(percent)
            elif percent <= self._config.safe_threshold:
                await self._offer_restart()

        elif self._state == MemoryState.WARNING:
            if percent >= self._config.critical_threshold:
                self._state = MemoryState.CRITICAL
                await self._handle_critical(percent)
            elif percent < self._config.safe_threshold:
                # Hysteresis: hovering between safe and warning stays WARNING,
                # so a reading wobbling across the warning line alerts once.
                self._close_event()
                await self._offer_restart()
            elif self._alert_owed:
                await self._handle_warning(percent)

        elif self._state == MemoryState.CRITICAL:
            # Every state must handle both directions, or the monitor goes
            # quiet for good. Dropping out of the critical band re-arms it: a
            # later climb back re-enters CRITICAL through WARNING and alerts,
            # which it could not do while parked here after a cancelled or
            # skipped kill.
            if percent < self._config.critical_threshold - MEMORY_CRITICAL_EXIT_MARGIN:
                dropped, cancel = self._pending_kill, self._kill_cancel_event
                if dropped and not (cancel and cancel.is_set()):
                    # Its "Will stop" alert went out just before this reading.
                    self._withdraw_alert()
                    self._report_not_stopped(dropped, percent)
                self._drop_pending_kill()
                self._selection_failed = False
                if self._killed_containers:
                    self._state = MemoryState.RECOVERING
                elif percent < self._config.safe_threshold:
                    self._close_event()
                else:
                    self._state = MemoryState.WARNING
            elif (
                # Not with a target lined up: a lost alert does not hold up the stop.
                self._pending_kill is None
                and (self._alert_owed or self._selection_failed or self._retarget_due())
                and percent >= self._config.critical_threshold
            ):
                await self._handle_critical(percent)

        elif self._state == MemoryState.RECOVERING:
            if percent >= self._config.critical_threshold:
                self._state = MemoryState.CRITICAL
                await self._handle_critical(percent)
            elif percent <= self._config.safe_threshold:
                # The event is over once memory is safe, whether or not anyone
                # answers the question. Waiting for the answer left an ignored
                # prompt holding this state for good, and with it no memory
                # warnings and a container that could not be stopped again.
                self._close_event()
                await self._offer_restart()
            elif self._alert_owed and percent >= self._config.warning_threshold:
                await self._handle_warning(percent)

    def _close_event(self) -> None:
        """Memory is safe again. Containers it stopped keep their restart offer."""
        self._state = MemoryState.NORMAL
        self._failed_kills.clear()
        self._withdraw_alert()
        self._selection_failed = False
        self._retarget_at = None
        logger.info("Memory returned to normal levels")

    def _retarget_later(self) -> None:
        """Line up another target once the last action has had time to show.

        Without this the monitor sat in CRITICAL with no countdown until memory
        fell clear of the threshold, which it might never do.
        """
        self._retarget_at = time.monotonic() + self._config.stabilization_wait

    def _retarget_due(self) -> bool:
        return self._retarget_at is not None and time.monotonic() >= self._retarget_at

    def _drop_pending_kill(self) -> None:
        """Forget a target whose countdown has not started.

        Left over, it was stopped at the next critical reading, whatever that
        alert had just said.
        """
        self._pending_kill = None
        self._kill_cancel_event = None

    def _record_stopped(self, name: str) -> None:
        """Owe a restart question for *name*, a new one if it was asked before."""
        self._restart_asked.discard(name)
        if name not in self._killed_containers:
            self._killed_containers.append(name)

    def _settle_offer(self, name: str) -> None:
        """No restart question is owed for *name* any more."""
        self._restart_asked.discard(name)
        if name in self._killed_containers:
            self._killed_containers.remove(name)

    def _forget_restarted(self, running: Iterable[str]) -> None:
        """Drop stopped containers that are running again, started by someone else."""
        for name in set(running) & set(self._killed_containers):
            self._settle_offer(name)

    async def _offer_restart(self) -> None:
        """Ask about one stopped container per check, each of them once.

        After the news that it was stopped, which an outage may still hold.
        """
        if self._owed_results or set(self._killed_containers) <= self._restart_asked:
            return
        try:
            self._forget_restarted(await self._list_running())
        except Exception as e:
            logger.warning(f"Could not check which stopped containers are back: {e}")
        name = next((n for n in self._killed_containers if n not in self._restart_asked), None)
        if name is None:
            return
        # Set before the send, so an answer that arrives during it is not
        # overwritten; taken back when no chat got the question.
        self._restart_asked.add(name)
        question = asyncio.ensure_future(self._on_ask_restart(name))
        self._question_sends[name] = question
        await self._send_bounded(
            question, self._check_interval, lambda: self._restart_asked.discard(name),
        )

    def _withdraw_questions(self) -> None:
        """Take back restart questions still going out; they are asked again later.

        "Memory now at safe levels" used to arrive in the middle of the next
        pressure event, with a Yes that started the container.
        """
        for name, question in self._question_sends.items():
            if not question.done():
                question.cancel()
                self._restart_asked.discard(name)
        self._question_sends.clear()

    def restart_pressure(self) -> float | None:
        """Memory in percent when it is too high to start a stopped container."""
        percent = self.get_memory_percent()
        return percent if percent >= self._config.warning_threshold else None

    async def _handle_warning(self, percent: float) -> None:
        """Handle warning state - notify user.

        The alert lists the top memory consumers across all running containers
        and offers restart/stop buttons for the configured lists, largest
        first. Only running containers are offered -- stopped ones can't free
        any memory.
        """
        # One batch feeds the whole alert (top users plus both button lists), so
        # the figures agree and Docker is asked once.
        try:
            running = await self._list_running()
        except Exception as e:
            logger.warning(f"Could not list containers for a memory warning: {e}")
            await self._send_alert(self._on_alert(
                "Memory Warning",
                f"Memory at {percent:.0f}%.\n\n"
                "Docker did not answer, so I can't say which containers are using it.",
                "warning", [], [],
            ))
            return
        self._forget_restarted(running)
        snapshot = await self._read_memory(list(running), running, "running")
        by_name = dict(snapshot)
        killable = self._sorted_by_memory(
            [(name, by_name[name]) for name in self._killable_among(running)]
        )
        restartable = self._sorted_by_memory(
            [(name, by_name[name]) for name in self._restartable_among(running)]
        )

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
        await self._send_alert(self._on_alert(
            "Memory Warning", "\n".join(lines), "warning", killable, restartable,
        ))

    async def _handle_critical(self, percent: float) -> None:
        """Handle critical state - prepare to kill."""
        self._retarget_at = None
        self._drop_pending_kill()
        try:
            running = await self._list_running()
        except Exception as e:
            # Memory pressure is when Docker is slowest to answer. Raising here
            # left the state CRITICAL with nothing sent and nothing lined up,
            # and no later check went back to either.
            logger.error(f"Could not list containers at critical memory: {e}")
            if self._selection_failed and not self._alert_owed:
                return  # already told; keep trying
            self._selection_failed = True
            await self._send_alert(self._on_alert(
                "Memory Critical - Docker Not Answering",
                f"Memory critical ({percent:.0f}%), and Docker did not answer, "
                "so I can't stop anything yet. I'll keep trying.",
                "critical", [], [],
            ))
            return
        self._selection_failed = False
        self._forget_restarted(running)
        targets = self._killable_among(running)
        next_kill = targets[0] if targets else None
        restartable = await self.get_restartable_memory(running)
        if next_kill:
            # Cancellable from the moment the first chat can see the alert,
            # not only once every chat has been sent it.
            self._kill_cancel_event = asyncio.Event()
            self._pending_kill = next_kill
            self._countdown_token = secrets.token_hex(4)
            mem = await self._container_memory_bytes(next_kill, running[next_kill])
            using = f" (using {format_bytes(mem)})" if mem else ""
            message = (
                f"Memory critical ({percent:.0f}%). "
                f"Will stop {escape_markdown(next_kill)}{using} in {self._config.kill_delay_seconds} seconds "
                f"to protect priority services."
            )
            # The countdown starts when the alert has arrived, so the user has
            # all of it to say no. A send still hanging after one countdown is
            # given up: the time runs from the last chat that has the alert, or
            # from the start when none does. Left going, it told a later chat
            # "in 60 seconds" with ten left. A failure is not sent again, the
            # stop goes ahead and its result says so.
            started = time.monotonic()
            arrivals: list[float] = []
            finished = await self._send_alert(
                self._on_alert(
                    "Memory Critical", message, "critical", [(next_kill, mem)], restartable,
                    self._countdown_token, lambda: arrivals.append(time.monotonic()),
                ),
                limit=max(self._config.kill_delay_seconds, 1),
            )
            if finished and not self._alert_owed:
                started = time.monotonic()
            elif arrivals:
                started = arrivals[-1]
            if not finished:
                self._withdraw_alert()
            self._countdown_ends = started + self._config.kill_delay_seconds
        else:
            message = f"Memory critical ({percent:.0f}%) but no killable containers available!"
            await self._send_alert(self._on_alert(
                "Memory Critical - No Action Available", message, "critical", [], restartable,
            ))

    def _withdraw_alert(self) -> None:
        """Forget the last warning or critical alert, even one still going out.

        It describes a moment that has passed: "Will stop a in 60 seconds"
        used to arrive minutes after a was stopped.
        """
        self._alert_owed = False
        if self._alert_send is not None:
            self._alert_send.cancel()
            self._alert_send = None

    async def _send_alert(self, alert: Awaitable[bool], limit: float | None = None) -> bool:
        """Send a warning or critical alert in place of the last one.

        One that no chat accepts is sent again on the next check. False while
        it is still going out at the end of the wait.
        """
        self._withdraw_alert()

        send = self._alert_send = asyncio.ensure_future(alert)

        def failed() -> None:
            # Not for one withdrawn in the moment between its failure and this.
            if self._alert_send is send:
                self._alert_owed = True

        return await self._send_bounded(
            send, self._check_interval if limit is None else limit, failed,
        )

    async def _send_bounded(
        self, message: Awaitable[bool], limit: float, failed: Callable[[], None],
    ) -> bool:
        """Wait at most *limit* seconds for a send, which then goes on by itself.

        True when it finished in time, delivered or not.

        A Telegram that swallows packets takes minutes to fail, per chat, and
        the loop used to take no reading and stop nothing for all of it.
        *failed* is called if no chat accepted it, however late that is known.
        """
        send = asyncio.ensure_future(message)

        def finish(done: "asyncio.Future[bool]") -> None:
            self._late_sends.discard(done)
            if done.cancelled():
                return
            error = done.exception()
            if error is not None:
                logger.error(f"Memory alert failed: {error}")
            if error is not None or not done.result():
                failed()

        done, _ = await asyncio.wait({send}, timeout=limit)
        if done:
            finish(send)
            return True
        logger.warning("Telegram is slow; a memory alert is still being sent")
        self._late_sends.add(send)
        send.add_done_callback(finish)
        return False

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

        remaining: float = self._config.kill_delay_seconds
        if self._countdown_ends is not None:
            remaining = max(self._countdown_ends - time.monotonic(), 0)

        # Wait outside the lock so cancel_pending_kill can acquire it
        try:
            await asyncio.wait_for(cancel_event.wait(), timeout=remaining)
            async with self._kill_lock:
                logger.info(f"Kill of {container_name} was cancelled")
                self._pending_kill = None
                self._kill_cancel_event = None
            return False
        except asyncio.TimeoutError:
            pass
        finally:
            self._withdraw_alert()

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
                    self._report(
                        "Container Stopped",
                        f"Stopped {escape_markdown(container_name)} to free memory.{freed_note} "
                        f"System memory after that: {now_percent:.0f}% ({format_bytes(available)} free).",
                    )
                else:
                    stop_failed = True
                    self._report(
                        "Could Not Stop Container",
                        f"Tried to stop {escape_markdown(container_name)} to free memory, and Docker refused. "
                        f"System memory after that: {now_percent:.0f}% ({format_bytes(available)} free).",
                    )
            else:
                logger.info(f"Memory recovered, not killing {container_name}")
                self._retarget_later()
                self._report_not_stopped(container_name, percent)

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

    async def cancel_pending_kill(self, token: str | None = None) -> bool:
        """Cancel a pending kill, only that of one countdown when *token* is given.

        Returns True if there was one to cancel.

        On its own this is the user's no: nothing else is chosen until memory
        leaves the critical band.
        """
        async with self._kill_lock:
            if token is not None and token != self._countdown_token:
                return False
            if self._pending_kill and self._kill_cancel_event:
                self._kill_cancel_event.set()
                self._retarget_at = None
                return True
            return False

    async def _cancel_for_another(self, target: str | None = None) -> None:
        """End the countdown, only that of *target* if given, for a Stop or Restart tap.

        They mean "this one instead", so another target is lined up if that was
        not enough. Not after a "Don't stop it": that answer stands.
        """
        async with self._kill_lock:
            cancel = self._kill_cancel_event
            if cancel is None or cancel.is_set() or target not in (None, self._pending_kill):
                return
            cancel.set()
            self._retarget_later()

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
        await self._cancel_for_another()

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
            if self._state != MemoryState.NORMAL:
                self._record_stopped(name)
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
        await self._cancel_for_another(name)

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

    async def confirm_restart(self, name: str) -> bool | None:
        """Start a stopped container whose restart question was answered with Yes.

        Returns whether it started, or None when nothing was tried: another
        tap answered first, or memory is too high and the question stays open.
        """
        async with self._kill_lock:
            if name not in self._killed_containers or self.restart_pressure() is not None:
                return None
            # Before the start, which takes seconds: a No in that time used to
            # be told "It will stay stopped".
            self._settle_offer(name)

        def _do_start() -> bool:
            container = self._docker.containers.get(name)
            # Read again: a slow Docker leaves time for it to climb.
            if self.restart_pressure() is not None:
                return False
            container.start()
            return True

        outcome: bool | None = None
        try:
            if await asyncio.to_thread(_do_start):
                async with self._kill_lock:
                    logger.info(f"Restarted container {name}")
                    self._end_recovery_if_answered()
                return True
        except Exception as e:
            logger.error(f"Failed to restart container {name}: {e}")
            outcome = False
        # Still stopped by the monitor, and the question was asked.
        self._record_stopped(name)
        self._restart_asked.add(name)
        return outcome

    async def decline_restart(self, name: str) -> None:
        """Decline restart of a killed container."""
        async with self._kill_lock:
            if name in self._killed_containers:
                self._settle_offer(name)
                logger.info(f"User declined restart of {name}")
            self._end_recovery_if_answered()

    def _end_recovery_if_answered(self) -> None:
        # Only from RECOVERING: an old question answered during a new event
        # must not reset it, which would strand a countdown in progress.
        if self._state == MemoryState.RECOVERING and not self._killed_containers:
            self._close_event()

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
