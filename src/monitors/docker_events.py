import asyncio
import logging
import threading
import time
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable, TYPE_CHECKING

import docker
from docker.models.containers import Container

from src.models import ContainerInfo
from src.state import ContainerStateManager
from src.services.docker_client import SharedDockerClient
from src.utils.json_store import atomic_write_json, load_json, log_rejected, quarantine
from src.utils.poll_health import PollHealth

if TYPE_CHECKING:
    from src.alerts.manager import AlertSender
    from src.alerts.rate_limiter import RateLimiter
    from src.alerts.mute_manager import MuteManager
    from src.services.auto_healer import AutoHealer

logger = logging.getLogger(__name__)


def split_event_action(action: str) -> tuple[str, str]:
    """Split a Docker event Action into (verb, detail).

    Docker sends health events as ``"health_status: unhealthy"`` (verb and
    status in one string, no ``health_status`` attribute), and exec events as
    ``"exec_start: sh -c ..."``. Comparing the raw Action to ``"health_status"``
    matched nothing, so unhealthy alerts and auto-heal never fired.
    """
    verb, _, detail = action.partition(":")
    return verb.strip(), detail.strip()


class CrashTracker:
    """Tracks crash events per container to detect restart loops.

    Records all crashes (regardless of mute/rate-limit status) and sends
    an escalated "restart loop" alert when a container exceeds the crash
    threshold within the time window.  Also tracks recovery — when a
    previously-crashed container starts successfully.
    """

    LOOP_THRESHOLD = 5  # Crashes in window to trigger escalation
    LOOP_WINDOW_SECONDS = 600  # 10-minute window
    ESCALATION_COOLDOWN_SECONDS = 600  # Don't re-escalate within 10 min
    RECOVERY_COOLDOWN_SECONDS = 300  # Don't spam recovery alerts

    _CLEANUP_INTERVAL = 100

    def __init__(self) -> None:
        self._crashes: dict[str, list[datetime]] = {}
        self._last_escalation: dict[str, datetime] = {}
        self._last_recovery_alert: dict[str, datetime] = {}
        self._record_count = 0

    def _cleanup_stale(self) -> None:
        """Remove entries for containers with no recent activity."""
        now = datetime.now()
        stale_cutoff = now - timedelta(hours=24)
        loop_cutoff = now - timedelta(seconds=self.LOOP_WINDOW_SECONDS)
        for name in list(self._crashes):
            # Trimmed only on the next crash, so a list never empties itself.
            if not any(t > loop_cutoff for t in self._crashes[name]):
                del self._crashes[name]
        for d in (self._last_escalation, self._last_recovery_alert):
            for name in [k for k, v in d.items() if v < stale_cutoff]:
                del d[name]

    def record_crash(self, container_name: str) -> None:
        """Record a crash event (called for ALL non-zero exit crashes)."""
        now = datetime.now()
        if container_name not in self._crashes:
            self._crashes[container_name] = []
        self._crashes[container_name].append(now)
        cutoff = now - timedelta(seconds=self.LOOP_WINDOW_SECONDS)
        self._crashes[container_name] = [
            t for t in self._crashes[container_name] if t > cutoff
        ]
        self._record_count += 1
        if self._record_count % self._CLEANUP_INTERVAL == 0:
            self._cleanup_stale()

    def check_restart_loop(self, container_name: str) -> tuple[bool, int]:
        """Check if container is in a restart loop.

        Returns:
            Tuple of (should_escalate, crash_count_in_window).
        """
        now = datetime.now()
        cutoff = now - timedelta(seconds=self.LOOP_WINDOW_SECONDS)
        recent = [t for t in self._crashes.get(container_name, []) if t > cutoff]
        count = len(recent)

        if count < self.LOOP_THRESHOLD:
            return False, count

        # Check escalation cooldown
        last = self._last_escalation.get(container_name)
        if last and (now - last).total_seconds() < self.ESCALATION_COOLDOWN_SECONDS:
            return False, count

        return True, count

    def record_escalation(self, container_name: str) -> None:
        """Record that an escalation alert was sent."""
        self._last_escalation[container_name] = datetime.now()

    def get_crash_count(self, container_name: str) -> int:
        """Get recent crash count for a container."""
        cutoff = datetime.now() - timedelta(seconds=self.LOOP_WINDOW_SECONDS)
        return len([t for t in self._crashes.get(container_name, []) if t > cutoff])

    def should_send_recovery(self, container_name: str) -> bool:
        """Check if a recovery alert should be sent for this container.

        Returns True if the container had recent crashes and hasn't had
        a recovery alert sent within the cooldown period.
        """
        # Only send recovery if the container crashed recently, and only once:
        # a second crash in the window means it is looping, not recovering.
        if self.get_crash_count(container_name) != 1:
            return False

        now = datetime.now()
        last = self._last_recovery_alert.get(container_name)
        if last and (now - last).total_seconds() < self.RECOVERY_COOLDOWN_SECONDS:
            return False

        return True

    def record_recovery_alert(self, container_name: str) -> None:
        """Record that a recovery alert was sent.

        Crash history is left to age out of the window. Clearing it here reset
        the count on every recovery alert, so a container crashing every 90s
        never reached the restart-loop threshold.
        """
        self._last_recovery_alert[container_name] = datetime.now()

    def get_active_crash_loops(self, min_count: int = 3) -> list[tuple[str, int]]:
        """Return containers with crash counts >= min_count."""
        result: list[tuple[str, int]] = []
        for name in self._crashes:
            count = self.get_crash_count(name)
            if count >= min_count:
                result.append((name, count))
        return result


def container_id(container: Any) -> str | None:
    """The container's full ID, or None when the object does not carry one."""
    cid = getattr(container, "id", None)
    return cid if isinstance(cid, str) and cid else None


def event_container_id(event: dict[str, Any]) -> str | None:
    """The container ID a Docker event is about (``Actor.ID``), or None."""
    actor = event.get("Actor")
    cid = actor.get("ID") if isinstance(actor, dict) else None
    if not cid:
        cid = event.get("id")
    return cid if isinstance(cid, str) and cid else None


def parse_container(container: Container) -> ContainerInfo:
    """Convert Docker SDK container to ContainerInfo."""
    # Get image name -- image may have been removed (e.g. after an update)
    try:
        img = container.image
        if img is not None:
            tags = img.tags
            image = tags[0] if tags else img.id
        else:
            image = container.attrs.get("Config", {}).get("Image", "unknown")
    except docker.errors.DockerException:
        # Removed (ImageNotFound, e.g. after an update) or the lookup failed.
        # connect() parses the whole snapshot before it commits, so one image
        # Docker cannot describe must not keep container monitoring off.
        image = container.attrs.get("Config", {}).get("Image", "unknown")

    # Get health status if available
    state = container.attrs.get("State", {})
    health_info = state.get("Health")
    health = health_info.get("Status") if health_info else None

    # Parse started_at timestamp
    started_at_str = state.get("StartedAt")
    started_at = None
    if started_at_str and not started_at_str.startswith("0001"):
        try:
            # Remove nanoseconds and parse
            clean_ts = started_at_str.split(".")[0] + "Z"
            started_at = datetime.fromisoformat(clean_ts.replace("Z", "+00:00"))
        except (ValueError, IndexError):
            pass

    return ContainerInfo(
        name=container.name or "",
        status=container.status,
        health=health,
        image=str(image),
        started_at=started_at,
        container_id=container_id(container),
    )


class DockerEventMonitor:
    # Reconnection settings
    INITIAL_BACKOFF_SECONDS = 1
    MAX_BACKOFF_SECONDS = 60
    MAX_QUEUE_SIZE = 1000  # Prevent unbounded memory growth
    RECONCILE_SECONDS = 30  # Re-check unannounced unhealthy containers and lost crash alerts
    # After a container list shows containers already unhealthy, the next pass
    # runs this soon instead of up to a full interval later.
    RESYNC_RECONCILE_DELAY_SECONDS = 5.0
    MAX_PENDING_CRASHES = 20
    MAX_PENDING_RECOVERIES = 20
    # A die within this long of a kill/stop event for the same container is an
    # intentional stop (docker stop, /restart, /pull, auto-heal, memory kill,
    # the Unraid Stop button, appdata backup), not a crash. docker stop always
    # emits kill before die, so the kill event covers the bot's own actions too.
    INTENTIONAL_STOP_WINDOW = 30.0

    def __init__(
        self,
        state_manager: ContainerStateManager,
        ignored_containers: list[str] | None = None,
        alert_manager: "AlertSender | None" = None,
        rate_limiter: "RateLimiter | None" = None,
        mute_manager: "MuteManager | None" = None,
        docker_socket_path: str = "unix:///var/run/docker.sock",
        unhealthy_alerted_path: str | None = None,
    ):
        self.state_manager = state_manager
        self.ignored_containers = set(ignored_containers or [])
        self.alert_manager = alert_manager
        self.rate_limiter = rate_limiter
        self.mute_manager = mute_manager
        self._docker_socket_path = docker_socket_path
        self._client: docker.DockerClient | None = None
        # One wrapper for the monitor's lifetime: consumers wired at startup
        # keep it, and every (re)connect swaps the client inside it.
        self._shared_client = SharedDockerClient(None)
        self._running = False
        # Use bounded queue to prevent memory issues under load
        self._pending_alerts: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(
            maxsize=self.MAX_QUEUE_SIZE
        )
        self._alert_task: asyncio.Task[None] | None = None
        self._backoff_seconds = self.INITIAL_BACKOFF_SECONDS
        self._crash_tracker = CrashTracker()
        # "last event" counts a (re)connected stream as well as each event,
        # so a quiet but healthy daemon does not read as stale.
        self.poll_health = PollHealth(noun="event")
        # Containers already announced unhealthy, one alert per episode, by
        # name with the ID of the container that was announced (None for an
        # entry in the earlier list format, from branch builds before round 2,
        # which kept names only). Kept in a file so
        # a bot restart (every /manage feature toggle is one) does not
        # announce, and auto-heal again, everything still unhealthy; the ID
        # tells a container recreated under the same name from the one that
        # was announced.
        self._alerted_path = unhealthy_alerted_path
        self._alerted_lock = threading.Lock()
        self._unhealthy_alerted: dict[str, str | None] = self._load_alerted()
        self._alerted_saved: dict[str, str | None] = dict(self._unhealthy_alerted)
        # Names marked announced while their alert (or auto-heal) is still
        # being sent. The mark dedups at once, but the file only records an
        # alert that was delivered: a save from another event mid-send would
        # otherwise persist one that a restart then never sends.
        self._unhealthy_inflight: set[str] = set()
        # Seen unhealthy but not yet announced (muted, or the send failed),
        # by name with the container ID seen. Docker only emits a health
        # event on a status change, so without this a container that stays
        # unhealthy past its mute stays silent.
        self._unhealthy_pending: dict[str, str | None] = {}
        # Bumped by every connect() that commits. A health event queued from
        # an older stream is stale: that connect's list already re-derived
        # the pending set, and the container may since have been replaced
        # under the same name.
        self._generation = 0
        # Bumped on the events thread for every health event of a name. A
        # queued unhealthy event whose number is no longer the latest has been
        # overtaken (healthy again, or a newer unhealthy): announcing it would
        # report a finished episode and mark the next real one as announced.
        self._health_seq: dict[str, int] = {}
        # Held over "is this event still the latest" plus the mark that
        # follows, and over the events thread's bump plus the clear. Without
        # it a "healthy" between the two left a mark nothing would clear, and
        # the next failure was taken for one already announced.
        self._health_lock = threading.Lock()
        # Names ever seen. The state drops a removed container, so its absence
        # there no longer means "never seen": a template update destroys and
        # recreates the same name and must not ask about a new container.
        self._known_names: set[str] = set()
        self._last_reconcile = time.monotonic()
        # Crash alerts a send failed to deliver: name -> (send kwargs, escalation).
        # Retried every reconcile pass; bounded, oldest dropped first.
        self._crash_pending: dict[str, tuple[dict[str, Any], bool]] = {}
        # Recovery alerts not yet delivered, oldest first (the values are unused).
        self._recovery_pending: dict[str, None] = {}
        # Other producers' retry passes run on the same cadence (log errors).
        # Each returns False when a send failed, which ends the pass.
        self.reconcile_hooks: list[Callable[[], Awaitable[bool]]] = []
        # monotonic time of the last kill/stop and oom event per container,
        # written and consumed on the events thread. A die uses them up and a
        # start clears them, so each one explains at most one die.
        self._stopped_at: dict[str, float] = {}
        self._oom_at: dict[str, float] = {}
        self._auto_healer: "AutoHealer | None" = None
        # Names whose latest crash alert reached the chat. "Recovered" is only
        # true news after a crash the user was told about; a crash during a
        # mute, or one the rate limiter held back, gets no recovery message.
        self._crash_announced: set[str] = set()
        # Called (on the alert task) with the name of a container that is
        # created or started while the bot runs and had no state before.
        self._on_new_container: Callable[[str], Awaitable[bool]] | None = None

    @property
    def is_running(self) -> bool:
        return self._running

    def _load_alerted(self) -> dict[str, str | None]:
        """Read name -> container ID.

        The earlier list format (branch builds before round 2) kept names
        only; those load with unknown IDs.
        """
        if not self._alerted_path:
            return {}
        label = "unhealthy_alerted.json"
        data = load_json(self._alerted_path, object, label=label)
        if data is None:
            return {}
        if isinstance(data, list):
            # Each takes the ID its container has at the first container list
            # (_resync_unhealthy), so an upgrade does not announce again.
            log_rejected(label, [repr(n) for n in data if not (isinstance(n, str) and n)])
            return {n: None for n in data if isinstance(n, str) and n}
        if isinstance(data, dict):
            def valid(name: Any, cid: Any) -> bool:
                return bool(isinstance(name, str) and name and (
                    cid is None or (isinstance(cid, str) and cid)
                ))
            log_rejected(label, [repr(n) for n, c in data.items() if not valid(n, c)])
            return {n: c for n, c in data.items() if valid(n, c)}
        quarantine(
            self._alerted_path, f"expected a JSON object or list, found {type(data).__name__}",
        )
        return {}

    def _save_alerted(self) -> None:
        """Write the delivered announcements when they differ from the file.

        Called from the events thread and the alert task, hence the lock and
        the copies (another thread may change the dict meanwhile). Names whose
        alert is still being sent are left out. A failed write is logged and
        retried on the next change; the worst case is one repeat alert after
        a restart.
        """
        if not self._alerted_path:
            return
        with self._alerted_lock:
            inflight = set(self._unhealthy_inflight)
            current = {
                name: cid for name, cid in dict(self._unhealthy_alerted).items()
                if name not in inflight
            }
            if current == self._alerted_saved:
                return
            try:
                atomic_write_json(self._alerted_path, dict(sorted(current.items())))
            except (OSError, TypeError) as e:
                logger.error(f"Could not save unhealthy_alerted.json: {e}")
                return
            self._alerted_saved = current

    def _already_announced(self, name: str, cid: str | None) -> bool:
        """Whether this container's unhealthy episode was already announced.

        An entry for a different container ID belongs to a predecessor under
        the same name (/pull, a template edit) and does not count.
        """
        if name not in self._unhealthy_alerted:
            return False
        announced = self._unhealthy_alerted.get(name)
        return announced is None or cid is None or announced == cid

    @property
    def crash_tracker(self) -> CrashTracker:
        return self._crash_tracker

    @property
    def shared_client(self) -> SharedDockerClient:
        """Get the shared Docker client wrapper for passing to other components."""
        return self._shared_client

    def set_auto_healer(self, auto_healer: "AutoHealer") -> None:
        """Late-bind the AutoHealer (created after the ContainerController exists)."""
        self._auto_healer = auto_healer

    def set_new_container_hook(self, hook: Callable[[str], Awaitable[bool]]) -> None:
        """Late-bind the new-container prompt (it needs the log watcher)."""
        self._on_new_container = hook

    def connect(self) -> None:
        """Connect to Docker and load its container list, or change nothing.

        Blocking; run it in a thread. A daemon can accept the connection and
        then fail the list. Committing the client first left an empty state
        that looked connected: ``start()`` skipped its retry loop, the
        offline census took every container for gone and the heartbeat
        recorded nothing running. So the new client stays local until its
        list is in the state; only then does it become ``_client``, go into
        the shared wrapper and clear ``poll_health``.

        On failure ``_client`` and the wrapper are left as they were (None
        and disconnected at boot), the failure is recorded on
        ``poll_health`` and the error raised; ``start()`` keeps retrying.
        Used at boot and by every reconnect.
        """
        try:
            client = docker.DockerClient(base_url=self._docker_socket_path)
        except Exception as e:
            self.poll_health.failed(e)
            raise
        try:
            # ignore_removed: one container removed mid-list (a compose
            # recreate) must not fail the whole connect.
            containers = client.containers.list(all=True, ignore_removed=True)
            # Every Docker call (one image lookup per container) happens
            # here, before anything changes: a list that fails halfway must
            # not leave a partial state at boot or strip one on a reconnect.
            snapshot = self._read_snapshot(containers)
        except Exception as e:
            self.poll_health.failed(e)
            try:
                client.close()
            except Exception as close_err:
                logger.debug(f"Error closing the unused Docker client: {close_err}")
            raise
        current_names = {c.name for c in containers}
        for name in list(self.state_manager.get_all_names()):
            if name not in current_names:
                self.state_manager.remove(name)
        # Also resyncs the unhealthy sets: transitions missed while the
        # stream was down come back through the pending set.
        self._apply_snapshot(*snapshot, total=len(containers))
        old = self._client
        self._client = client
        self._generation += 1
        # Every consumer holds the wrapper, so they all see the new client.
        self._shared_client.replace(client)
        if old is not None and old is not client:
            try:
                old.close()
            except Exception as e:
                logger.debug(f"Error closing the previous Docker client: {e}")
        self.poll_health.ok()
        logger.info("Connected to Docker socket")

    @property
    def connected(self) -> bool:
        return self._client is not None

    def load_initial_state(self, containers: list[Any] | None = None) -> None:
        """Load all containers into state manager.

        Args:
            containers: Optional pre-fetched container list to avoid a
                        duplicate ``containers.list(all=True)`` call.

        Note: This method makes blocking Docker API calls when *containers* is
        not provided. When called from an async context, wrap in
        asyncio.to_thread().
        """
        if containers is None:
            if not self._client:
                raise RuntimeError("Not connected to Docker")
            containers = self._client.containers.list(all=True)
        self._apply_snapshot(*self._read_snapshot(containers), total=len(containers))

    def _read_snapshot(
        self, containers: list[Any],
    ) -> tuple[list[ContainerInfo], dict[str, str | None]]:
        """Parse a container list without touching any state.

        Returns each watched container's info and the running, unhealthy ones
        by ID. ``parse_container`` asks Docker for each image, so this can
        raise partway; nothing has changed when it does.
        """
        infos: list[ContainerInfo] = []
        unhealthy: dict[str, str | None] = {}
        for container in containers:
            if container.name in self.ignored_containers:
                continue
            info = parse_container(container)
            infos.append(info)
            if info.status == "running" and info.health == "unhealthy":
                unhealthy[info.name] = container_id(container)
        return infos, unhealthy

    def _apply_snapshot(
        self, infos: list[ContainerInfo], unhealthy: dict[str, str | None], total: int,
    ) -> None:
        """Put a complete snapshot into the state and resync the unhealthy sets."""
        for info in infos:
            self.state_manager.update(info)
            self._known_names.add(info.name)
        logger.info(f"Loaded {total} containers into state")
        self._resync_unhealthy(unhealthy)

    def _resync_unhealthy(self, unhealthy: dict[str, str | None]) -> None:
        """Match the unhealthy bookkeeping to a fresh container list.

        *unhealthy* maps each running, unhealthy container to its ID.

        Docker reports a health change, never a standing state, so a container
        already unhealthy when the bot connects (at boot, or after a reconnect
        that missed the event) would never be announced or auto-healed. It goes
        to the pending set for the reconcile pass. The same container already
        announced and still unhealthy stays announced, one alert per episode.
        One that recovered while the stream was down is forgotten, so its next
        failure alerts, and so is one recreated under the same name (a new
        ID), which is a different container.
        """
        for name, announced in list(self._unhealthy_alerted.items()):
            if name not in unhealthy:
                self._unhealthy_alerted.pop(name, None)
                continue
            current = unhealthy[name]
            if announced is None:
                # A name from the earlier list format (branch builds before
                # round 2): take it as this container, as those builds did,
                # so the upgrade restart stays quiet. From now on the entry
                # carries the ID.
                if current is not None:
                    self._unhealthy_alerted[name] = current
            elif current is not None and current != announced:
                self._unhealthy_alerted.pop(name, None)
        self._save_alerted()
        fresh = set(unhealthy) - set(self._unhealthy_alerted) - set(self._unhealthy_pending)
        for name, cid in unhealthy.items():
            if name not in self._unhealthy_alerted:
                self._unhealthy_pending[name] = cid
        if fresh:
            logger.info(f"Already unhealthy: {', '.join(sorted(fresh))}")
            soon = time.monotonic() - self.RECONCILE_SECONDS + self.RESYNC_RECONCILE_DELAY_SECONDS
            self._last_reconcile = min(self._last_reconcile, soon)

    async def start(self) -> None:
        """Start monitoring Docker events with automatic reconnection.

        If Docker was unreachable at startup, keep trying with backoff; the
        rest of the bot runs meanwhile.
        """
        self._running = True
        self._loop = asyncio.get_event_loop()
        while self._running and not self._client:
            try:
                # connect() records its own failure and leaves _client None.
                await asyncio.to_thread(self.connect)
                self._backoff_seconds = self.INITIAL_BACKOFF_SECONDS
                logger.info("Connected to Docker after startup")
            except Exception as e:
                logger.warning(
                    f"Docker still unreachable ({e}); retrying in {self._backoff_seconds}s"
                )
                await asyncio.sleep(self._backoff_seconds)
                self._backoff_seconds = min(self._backoff_seconds * 2, self.MAX_BACKOFF_SECONDS)
        if not self._running:
            return
        logger.info("Starting Docker event monitor")

        # Start the alert processor task
        if self.alert_manager:
            self._alert_task = asyncio.create_task(self._process_alerts())

        # Run event loop with reconnection
        while self._running:
            try:
                # Run blocking event loop in thread
                await asyncio.to_thread(self._event_loop)

                # If we exit normally (stop was called), break
                if not self._running:
                    break
                # The daemon ended the stream without an error, as it does when
                # it shuts down in good order. Events until the next stream are
                # lost, so go through the reconnect, which reloads the list.
                raise ConnectionError("Docker closed the event stream")

            except Exception as e:
                if not self._running:
                    break

                self.poll_health.failed(e)
                logger.error(f"Docker event monitor error: {e}")
                await self._reconnect_until_done()

    async def _reconnect_until_done(self) -> None:
        """Retry the reconnect with backoff until it lands or ``stop()`` is called.

        Reopening the old client's stream after a failed reconnect left the
        container list unreloaded, and on a quiet daemon no event came to
        clear ``poll_health``, so the offline census and ``last_alive`` kept
        reading Docker as down.
        """
        while self._running:
            logger.info(f"Reconnecting in {self._backoff_seconds} seconds...")
            await asyncio.sleep(self._backoff_seconds)
            self._backoff_seconds = min(self._backoff_seconds * 2, self.MAX_BACKOFF_SECONDS)
            if not self._running:
                return
            try:
                # 1 + 2N blocking Docker calls; keep them off the event loop.
                await asyncio.to_thread(self._reconnect)
            except Exception as reconnect_error:
                # Recorded on poll_health by connect(); the old client stays.
                logger.error(f"Reconnection failed: {reconnect_error}")
                continue
            self._backoff_seconds = self.INITIAL_BACKOFF_SECONDS
            logger.info("Reconnected to Docker")
            return

    def _queue_alert(self, item: dict[str, Any], kind: str) -> None:
        """Hand an event to the alert queue from the events thread.

        put_nowait has to run on the loop, so QueueFull surfaces there, not
        here; the closure catches it where it actually happens.
        """
        def _put() -> None:
            try:
                self._pending_alerts.put_nowait(item)
            except asyncio.QueueFull:
                name = item.get("Actor", {}).get("Attributes", {}).get("name", "")
                if item.get("_alert_type") == "health" and name:
                    # Docker reports a health change once, never a standing
                    # state, so a dropped one is owed to the reconcile pass.
                    logger.warning(f"Alert queue full, holding unhealthy alert for {name}")
                    if self._health_is_current(item, name):
                        self._unhealthy_pending[name] = event_container_id(item)
                    return
                logger.warning(f"Alert queue full, dropping {kind} event for {name}")

        try:
            self._loop.call_soon_threadsafe(_put)
        except RuntimeError as e:
            logger.error(f"Failed to queue {kind} event: {e}")

    def _health_is_current(self, event: dict[str, Any], name: str) -> bool:
        """False once a later health event for the same name has arrived."""
        seq = event.get("_seq")
        return not isinstance(seq, int) or seq == self._health_seq.get(name, 0)

    def _reconnect(self) -> None:
        """Reconnect after the event stream broke: ``connect()``, all or nothing.

        The old client is closed only once the new one has loaded the list.
        """
        self.connect()
        logger.info("Docker reconnection successful")

    async def _process_alerts(self) -> None:
        """Process alerts from the queue - runs as async task."""
        while self._running:
            try:
                # Wait for an event with timeout to allow checking _running flag
                if time.monotonic() - self._last_reconcile >= self.RECONCILE_SECONDS:
                    try:
                        # One failed send ends the whole pass: Telegram is
                        # down, and every further try costs another ladder.
                        # Crashes before recoveries, so a held "recovered"
                        # never lands ahead of the crash it follows.
                        delivered = (
                            await self._reconcile_unhealthy()
                            and await self._retry_pending_crashes()
                            and await self._retry_pending_recoveries()
                            and await self._retry_autoheal_notices()
                        )
                        for hook in self.reconcile_hooks if delivered else []:
                            try:
                                if not await hook():
                                    break
                            except Exception as e:
                                logger.error(f"Alert retry pass failed: {e}", exc_info=True)
                    finally:
                        # Stamped after the pass, even a failed one: a pass
                        # slowed by an outage must not come due again after a
                        # single event, and one that raises must not spin.
                        self._last_reconcile = time.monotonic()
                try:
                    event = await asyncio.wait_for(
                        self._pending_alerts.get(), timeout=1.0
                    )
                except asyncio.TimeoutError:
                    continue

                if event is None:
                    break  # Sentinel: shutdown requested
                await self._dispatch_alert(event)
            except Exception as e:
                logger.error(f"Error processing alert: {e}")

    async def _dispatch_alert(self, event: dict[str, Any]) -> None:
        """Hand one queued event to its handler."""
        alert_type = event.get("_alert_type")
        if alert_type == "recovery":
            await self._handle_recovery_event(event)
        elif alert_type == "health":
            await self._handle_health_event(event)
        elif alert_type == "new_container":
            if self._on_new_container is not None:
                await self._on_new_container(
                    event.get("Actor", {}).get("Attributes", {}).get("name", ""),
                )
        else:
            await self._handle_crash_event(event)

    async def stop_async(self) -> None:
        """Stop monitoring and drain pending alerts."""
        self._running = False
        # Signal the alert processor to finish by putting a sentinel
        if self._alert_task and not self._alert_task.done():
            try:
                self._pending_alerts.put_nowait(None)
            except asyncio.QueueFull:
                pass
            try:
                await asyncio.wait_for(self._alert_task, timeout=5.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._alert_task.cancel()
        if self._client:
            try:
                self._client.close()
            except Exception as e:
                logger.debug(f"Error closing Docker client during stop: {e}")
        logger.info("Stopping Docker event monitor")

    def stop(self) -> None:
        """Stop monitoring (sync version, does not drain alerts)."""
        self._running = False
        if self._alert_task:
            self._alert_task.cancel()
        if self._client:
            try:
                self._client.close()
            except Exception as e:
                logger.debug(f"Error closing Docker client during stop: {e}")
        logger.info("Stopping Docker event monitor")

    def _event_loop(self) -> None:
        """Blocking event loop - runs in thread.

        Raises exceptions on connection errors to trigger reconnection.
        """
        if not self._client:
            return

        try:
            for event in self._client.events(decode=True, filters={"type": "container"}):
                if not self._running:
                    break
                self.poll_health.ok()

                action, detail = split_event_action(event.get("Action", ""))
                container_name = event.get("Actor", {}).get("Attributes", {}).get("name", "")

                if container_name in self.ignored_containers:
                    continue

                if action in ("kill", "stop"):
                    self._stopped_at[container_name] = time.monotonic()
                elif action == "oom":
                    self._oom_at[container_name] = time.monotonic()
                elif action in ("start", "destroy"):
                    # A new run (or no container): a stop or OOM from the last
                    # run must not excuse or label a crash in this one. docker
                    # stop emits its stop event after the die, so without this
                    # a crash within 30s of /restart read as intentional.
                    self._stopped_at.pop(container_name, None)
                    self._oom_at.pop(container_name, None)

                # Judged before _handle_event, which puts a started container
                # into the state. The startup snapshot fills the state before
                # this loop runs, and a container recreated under its old name
                # (/pull, an Unraid template update) keeps its entry, so only
                # a name never seen before gets through.
                if (
                    action in ("create", "start")
                    and self._on_new_container is not None
                    and self.alert_manager
                    and container_name
                    and container_name not in self._known_names
                    and self.state_manager.get(container_name) is None
                ):
                    self._queue_alert({
                        "Actor": {"Attributes": {"name": container_name}},
                        "_alert_type": "new_container",
                    }, "new container")

                if action in ("create", "start") and container_name:
                    self._known_names.add(container_name)
                elif action == "destroy":
                    self._forget_removed(container_name, event_container_id(event))
                elif action == "rename":
                    old = event.get("Actor", {}).get("Attributes", {}).get("oldName", "")
                    self._rename_state(old.lstrip("/"), container_name, event_container_id(event))

                # "create" too: Unraid updates a stopped container by removing
                # it and creating it again, with no start to bring it back.
                oom_killed = False
                if action in ("create", "rename", "start", "die", "health_status"):
                    oom_killed = self._handle_event(event)
                if action == "rename":
                    # After the state knows the new name, or a reconcile pass
                    # in between would drop what is carried over.
                    old = event.get("Actor", {}).get("Attributes", {}).get("oldName", "")
                    self._carry_health(old.lstrip("/"), container_name, event_container_id(event))

                # Queue start events for recovery alert processing (thread-safe)
                if action == "start" and self.alert_manager:
                    self._queue_alert({**event, "_alert_type": "recovery"}, "recovery")

                # Queue health_status events for unhealthy alerts
                if action == "health_status" and self.alert_manager:
                    with self._health_lock:
                        seq = self._health_seq.get(container_name, 0) + 1
                        self._health_seq[container_name] = seq
                        if detail == "healthy":
                            # Clear the alerted flag so we re-alert if it goes
                            # unhealthy again. An alert still in flight is then
                            # not recorded once it lands.
                            self._unhealthy_alerted.pop(container_name, None)
                            self._unhealthy_pending.pop(container_name, None)
                    if detail == "unhealthy":
                        self._queue_alert(
                            {
                                **event, "_alert_type": "health",
                                "_gen": self._generation, "_seq": seq,
                            },
                            "unhealthy",
                        )
                    elif detail == "healthy":
                        self._save_alerted()

                # Queue die events for crash alert processing (thread-safe).
                # The marks are consumed here, so the next die is judged alone.
                if action == "die":
                    now = time.monotonic()
                    stopped_at = self._stopped_at.pop(container_name, float("-inf"))
                    oom_at = self._oom_at.pop(container_name, float("-inf"))
                    if self.alert_manager:
                        self._queue_alert({
                            **event,
                            "_oom": oom_killed
                            or now - oom_at < self.INTENTIONAL_STOP_WINDOW,
                            "_intentional": now - stopped_at < self.INTENTIONAL_STOP_WINDOW,
                            # Read now: a --rm container is gone from the
                            # state by the time the queue is drained.
                            "_image": self._get_container_image(container_name),
                            "_uptime": self._get_container_uptime(container_name),
                        }, "crash")

        except docker.errors.APIError as e:
            logger.error(f"Docker API error: {e}")
            raise
        except Exception as e:
            if self._running:
                # Re-raise to trigger reconnection in start()
                raise
            logger.debug(f"Suppressed exception during shutdown: {e}")

    def _rename_state(self, old: str, new: str, cid: str | None) -> None:
        """Move what is known of a renamed container to its new name.

        The inspect that follows refreshes it. If that one fails, the reconcile
        pass still finds the container instead of dropping its owed alert.
        """
        info = self.state_manager.get(old)
        self._forget_removed(old, cid)
        if info is not None and self.state_manager.get(old) is None:
            self.state_manager.update(replace(info, name=new))

    def _carry_health(self, old: str, new: str, cid: str | None) -> None:
        """Move a renamed container's health record to its new name.

        Docker sends no health event for a rename, so an alert owed (or still
        queued) under the old name would never go out. One already announced
        stays announced. Anything else is put up for the reconcile pass, which
        drops it unless the container is running and unhealthy.
        """
        with self._health_lock:
            self._health_seq[old] = self._health_seq.get(old, 0) + 1
            announced = (
                old in self._unhealthy_alerted
                and old not in self._unhealthy_inflight
                and self._already_announced(old, cid)
            )
            self._unhealthy_alerted.pop(old, None)
            self._unhealthy_pending.pop(old, None)
            if announced:
                self._unhealthy_alerted[new] = cid
            else:
                self._unhealthy_pending[new] = cid
        self._save_alerted()

    def _forget_removed(self, name: str, cid: str | None) -> None:
        """Drop a destroyed container from the state, unless a replacement holds the name."""
        info = self.state_manager.get(name)
        if info is None:
            return
        if cid and info.container_id and info.container_id != cid:
            return
        self.state_manager.remove(name)

    def _handle_event(self, event: dict[str, Any]) -> bool:
        """Refresh the container's state. Returns State.OOMKilled for a die."""
        if not self._client:
            return False

        container_name = event.get("Actor", {}).get("Attributes", {}).get("name", "")
        action = event.get("Action", "")

        logger.info(f"Docker event: {action} for {container_name}")

        try:
            container = self._client.containers.get(container_name)
            info = parse_container(container)
            self.state_manager.update(info)
            state = container.attrs.get("State") if isinstance(container.attrs, dict) else None
            return bool(isinstance(state, dict) and state.get("OOMKilled") is True)
        except docker.errors.NotFound:
            logger.warning(f"Container {container_name} not found after event")
        except Exception as e:
            logger.error(f"Error handling event for {container_name}: {e}")
            self._note_event(event)
        return False

    def _note_event(self, event: dict[str, Any]) -> None:
        """Take health, or an exit, from the event itself when its inspect failed.

        The reconcile pass believes the state: a stale "healthy" dropped the
        alert it was holding, and a stale "running" sends one for a stopped
        container. Docker checks the health of running containers only.
        """
        action, detail = split_event_action(event.get("Action", ""))
        if action not in ("health_status", "die"):
            return
        attributes = event.get("Actor", {}).get("Attributes", {})
        name, cid = attributes.get("name", ""), event_container_id(event)
        info = self.state_manager.get(name)
        if info is None and action == "die":
            return
        if info is None:
            # A new container none of whose inspects has worked yet.
            info = ContainerInfo(
                name=name, status="running", health=detail,
                image=attributes.get("image", "unknown"), started_at=None, container_id=cid,
            )
        elif cid and info.container_id and info.container_id != cid:
            return
        if action == "die":
            self.state_manager.update(replace(info, status="exited"))
        else:
            self.state_manager.update(replace(info, status="running", health=detail))

    async def _handle_crash_event(self, event: dict[str, Any]) -> None:
        """Handle a container crash event and send alert if appropriate."""
        if not self.alert_manager:
            return

        attributes = event.get("Actor", {}).get("Attributes", {})
        container_name = attributes.get("name", "")
        exit_code_str = attributes.get("exitCode", "0")

        try:
            exit_code = int(exit_code_str)
        except ValueError:
            exit_code = 0

        # Skip if exit code is 0 (normal stop)
        if exit_code == 0:
            logger.debug(f"Container {container_name} exited normally (code 0)")
            return

        # Skip if container is in ignored list
        if container_name in self.ignored_containers:
            logger.debug(f"Ignoring crash alert for ignored container: {container_name}")
            return

        oom_killed = bool(event.get("_oom"))
        if event.get("_intentional") and not oom_killed:
            logger.info(f"{container_name} exited {exit_code} after a stop/kill request; not a crash")
            return

        # Always track the crash for restart loop detection (even if muted/rate-limited)
        self._crash_tracker.record_crash(container_name)
        # A held "recovered" for the previous crash is no longer true, and
        # this crash earns one only once its own alert is delivered.
        self._recovery_pending.pop(container_name, None)
        self._crash_announced.discard(container_name)

        # Check if muted
        if self.mute_manager and self.mute_manager.is_muted(container_name):
            logger.debug(f"Suppressed crash alert for muted container: {container_name}")
            return

        # Check for restart loop — escalated alert uses a separate rate key
        image = event.get("_image") or self._get_container_image(container_name)
        uptime = event["_uptime"] if "_uptime" in event else self._get_container_uptime(container_name)
        should_escalate, crash_count = self._crash_tracker.check_restart_loop(container_name)
        if should_escalate:
            window_min = CrashTracker.LOOP_WINDOW_SECONDS // 60
            logger.warning(
                f"Restart loop detected: {container_name} crashed {crash_count} times "
                f"in {window_min} minutes"
            )
            await self._deliver_crash(container_name, {
                "exit_code": exit_code,
                "image": image,
                "uptime_seconds": uptime,
                "restart_loop_count": crash_count,
                "oom_killed": oom_killed,
            }, escalation=True)
            return

        # Check rate limiter if available. The limiter is shared with log-error
        # alerts, which key on the bare name; a separate key stops an error
        # alert from silencing the crash that usually follows it.
        if self.rate_limiter:
            rate_key = f"{container_name}:crash"
            if not self.rate_limiter.should_alert(rate_key):
                self.rate_limiter.record_suppressed(rate_key)
                logger.debug(f"Rate-limited crash alert for {container_name}")
                return

        logger.info(f"Container {container_name} crashed with exit code {exit_code}")

        await self._deliver_crash(container_name, {
            "exit_code": exit_code,
            "image": image,
            "uptime_seconds": uptime,
            "oom_killed": oom_killed,
        }, escalation=False)

    async def _deliver_crash(
        self, container_name: str, kwargs: dict[str, Any], escalation: bool,
    ) -> bool:
        """Send a crash alert; commit cooldown/escalation state only once delivered.

        Events are handled one at a time on the alert task, so there is no
        race between the check and the commit. A send that fails is held for
        the reconcile pass instead of being recorded as sent.
        """
        assert self.alert_manager is not None
        if await self.alert_manager.send_crash_alert(container_name=container_name, **kwargs):
            self._crash_pending.pop(container_name, None)
            self._crash_announced.add(container_name)
            if escalation:
                self._crash_tracker.record_escalation(container_name)
            elif self.rate_limiter:
                self.rate_limiter.record_alert(f"{container_name}:crash")
            return True
        logger.warning(f"Crash alert for {container_name} not delivered; will retry")
        self._crash_pending.pop(container_name, None)
        self._crash_pending[container_name] = (kwargs, escalation)
        while len(self._crash_pending) > self.MAX_PENDING_CRASHES:
            dropped = next(iter(self._crash_pending))
            del self._crash_pending[dropped]
            logger.error(f"Dropped undelivered crash alert for {dropped}: too many pending")
        return False

    async def _retry_pending_crashes(self) -> bool:
        """Retry held crash alerts, stopping at the first that still fails.

        Each failed send costs the full Telegram retry ladder, and this runs on
        the event task, so one failure per pass keeps an outage from delaying
        auto-heal and health handling by minutes.
        """
        for name, (kwargs, escalation) in list(self._crash_pending.items()):
            if self.mute_manager and self.mute_manager.is_muted(name):
                del self._crash_pending[name]  # muted since: the user asked for quiet
                continue
            if not await self._deliver_crash(name, kwargs, escalation):
                return False
        return True

    async def _handle_recovery_event(self, event: dict[str, Any]) -> None:
        """Handle a container start event and send recovery alert if it previously crashed."""
        if not self.alert_manager:
            return

        container_name = event.get("Actor", {}).get("Attributes", {}).get("name", "")

        if container_name in self.ignored_containers:
            return

        if not self._crash_tracker.should_send_recovery(container_name):
            return

        if self._is_muted(container_name):
            logger.debug(f"Suppressed recovery alert for muted container: {container_name}")
            return

        if container_name in self._crash_pending:
            # The crash alert is still waiting for Telegram. Sent ahead of it,
            # "recovered" would be followed by "crashed" and read as down.
            logger.info(f"Container {container_name} recovered after crash")
            self._hold_recovery(container_name)
            return
        if container_name not in self._crash_announced:
            # Crashed during a mute, or held back by the rate limiter: the
            # user never heard of the crash, so "recovered" is noise.
            logger.debug(f"No recovery alert for {container_name}: its crash was not announced")
            return
        logger.info(f"Container {container_name} recovered after crash")
        await self._deliver_recovery(container_name)

    def _is_muted(self, container_name: str) -> bool:
        return bool(self.mute_manager and self.mute_manager.is_muted(container_name))

    def _hold_recovery(self, container_name: str) -> None:
        self._recovery_pending.pop(container_name, None)
        self._recovery_pending[container_name] = None
        while len(self._recovery_pending) > self.MAX_PENDING_RECOVERIES:
            dropped = next(iter(self._recovery_pending))
            del self._recovery_pending[dropped]
            logger.error(f"Dropped undelivered recovery alert for {dropped}: too many pending")

    async def _deliver_recovery(self, container_name: str) -> bool:
        """Send a recovery alert; start its cooldown only once delivered.

        A failed send is held for the reconcile pass: the crash alert is
        retried until it gets through, and a crash that reaches the chat
        without its recovery tells the user a running container is down.
        """
        assert self.alert_manager is not None
        if await self.alert_manager.send_recovery_alert(container_name):
            self._recovery_pending.pop(container_name, None)
            self._crash_announced.discard(container_name)
            self._crash_tracker.record_recovery_alert(container_name)
            if self.rate_limiter:
                # The user was just told it is running. The next crash is news,
                # not a repeat: left on, the first crash's cooldown hid it and
                # "recovered" stood as the last word on a dead container. A
                # loop still cannot spam, since only the first crash in the
                # loop window earns a recovery.
                self.rate_limiter.cancel_alert(f"{container_name}:crash", 0)
            return True
        logger.warning(f"Recovery alert for {container_name} not delivered; will retry")
        self._hold_recovery(container_name)
        return False

    async def _retry_pending_recoveries(self) -> bool:
        """Retry held recovery alerts, stopping at the first that still fails."""
        for name in list(self._recovery_pending):
            info = self.state_manager.get(name)
            if self._is_muted(name) or info is None or info.status != "running":
                # Muted since, or down again: "recovered" is unwanted or untrue.
                self._recovery_pending.pop(name, None)
                continue
            if name in self._crash_pending:
                continue  # still behind its crash alert
            if name not in self._crash_announced:
                # Its crash alert was dropped rather than delivered.
                self._recovery_pending.pop(name, None)
                continue
            if not await self._deliver_recovery(name):
                return False
        return True

    async def _retry_autoheal_notices(self) -> bool:
        """Resend auto-heal restart notices a Telegram outage swallowed."""
        if self._auto_healer is None:
            return True
        return await self._auto_healer.retry_notices(skip=self._is_muted)

    async def _handle_health_event(self, event: dict[str, Any], notify: bool = True) -> bool:
        """Handle a container health_status event and alert on an unhealthy transition.

        With ``notify`` False nothing is sent: an auto-heal still restarts and
        holds its notice, and a plain alert stays pending. Returns False when a
        message owed to the chat did not go out, so a retry pass can stop.
        """
        try:
            return await self._handle_unhealthy(event, notify)
        finally:
            self._save_alerted()

    async def _handle_unhealthy(self, event: dict[str, Any], notify: bool) -> bool:
        if not self.alert_manager:
            return True

        container_name = event.get("Actor", {}).get("Attributes", {}).get("name", "")
        if not container_name or container_name in self.ignored_containers:
            return True
        gen = event.get("_gen")
        if isinstance(gen, int) and gen < self._generation:
            # From a stream before the last connect, whose list re-derived the
            # pending set. Acting on it would treat a same-name replacement's
            # alert as a predecessor's and announce it again.
            logger.debug(f"Dropped a stale unhealthy event for {container_name}")
            return True
        cid = event_container_id(event)

        muted = self._is_muted(container_name)
        with self._health_lock:
            if not self._health_is_current(event, container_name):
                logger.debug(f"Dropped an overtaken unhealthy event for {container_name}")
                return True
            # Only alert once per unhealthy transition of this container. An
            # entry for another ID is a predecessor's and is dropped.
            if self._already_announced(container_name, cid):
                return True
            self._unhealthy_alerted.pop(container_name, None)
            if muted:
                # Remember it, so the reconcile pass announces it if the
                # container is still unhealthy when the mute ends.
                self._unhealthy_pending[container_name] = cid
                return True
            self._unhealthy_pending.pop(container_name, None)
            # Marked before the send so a repeat event dedups at once, and kept
            # out of the file until the send has resolved.
            self._unhealthy_inflight.add(container_name)
            self._unhealthy_alerted[container_name] = cid
        resolved = False
        try:
            outcome = await self._announce_unhealthy(container_name, cid, notify)
            resolved = True
            return outcome
        finally:
            if not resolved:
                # Cancelled (shutdown) or raised mid-send: nothing is known to
                # have reached the chat, so it is owed, not announced. The
                # outer save would otherwise record it and a restart would
                # never send it.
                self._requeue_unhealthy(container_name, cid)
            self._unhealthy_inflight.discard(container_name)

    def _drop_own_alert(self, name: str, cid: str | None) -> bool:
        """Undo this attempt's alerted mark, and say whether it was this attempt's.

        A reconnect during the send may have recorded a same-name
        replacement's ID instead; that entry stands.
        """
        if self._unhealthy_alerted.get(name, cid) != cid:
            return False
        self._unhealthy_alerted.pop(name, None)
        return True

    def _requeue_unhealthy(self, name: str, cid: str | None) -> None:
        """Put an unsent alert back for the reconcile pass, unless a replacement holds the name."""
        if self._drop_own_alert(name, cid):
            self._unhealthy_pending.setdefault(name, cid)

    async def _announce_unhealthy(self, container_name: str, cid: str | None, notify: bool) -> bool:
        """Auto-heal or alert one newly unhealthy container that ``_handle_unhealthy`` marked."""
        alert_manager = self.alert_manager
        if alert_manager is None:
            return True
        logger.info(f"Container {container_name} is unhealthy")
        healer = self._auto_healer
        if healer is not None and healer.is_enabled(container_name):
            outcome = await healer.heal(container_name, notify=notify)
            if outcome == "skipped":
                # Stopped, removed or healthy again by the time Docker was
                # asked. Nothing is owed: the next unhealthy event (after a
                # start, say) is a new episode.
                self._drop_own_alert(container_name, cid)
                if self._unhealthy_pending.get(container_name) == cid:
                    self._unhealthy_pending.pop(container_name, None)
                return True
            if outcome == "gave_up":
                if healer.give_up_announced(container_name):
                    # Keep the flag so we stay quiet until a healthy
                    # transition clears it.
                    return True
                # The give-up alert was lost: let the reconcile pass re-enter
                # heal(), which resends it while the guard is still exhausted.
                self._requeue_unhealthy(container_name, cid)
                return False
            # Let the post-restart unhealthy event re-enter heal(): the storm
            # guard bounds the retry loop, not this dedup set.
            self._drop_own_alert(container_name, cid)
            return not healer.notice_held(container_name)
        sent = notify and await alert_manager.send_health_alert(
            container_name=container_name,
            health_status="unhealthy",
        )
        if not sent:
            # Lost to a Telegram outage: let the reconcile pass try again.
            self._requeue_unhealthy(container_name, cid)
            return False
        return True

    async def _reconcile_unhealthy(self) -> bool:
        """Announce containers still unhealthy whose alert was held back.

        After the first failed send, the rest of the pass sends nothing, so an
        outage costs one failed send per pass. Auto-heal containers are still
        restarted in that pass, their notices held: a restart does not need
        Telegram. Returns False when anything was left unsent.
        """
        delivered = True
        for name in list(self._unhealthy_pending):
            if self._is_muted(name):
                continue
            # Read before the state: a recovery after this makes the event
            # below an overtaken one.
            seq = self._health_seq.get(name, 0)
            info = self.state_manager.get(name)
            # A stopped container keeps its last health status. It is not
            # unhealthy, and auto-heal must never start what the user stopped.
            if info is None or info.status != "running" or info.health != "unhealthy":
                self._unhealthy_pending.pop(name, None)
                continue
            heals = self._auto_healer is not None and self._auto_healer.is_enabled(name)
            if not delivered and not heals:
                continue  # its alert waits for the next pass
            event = {"Actor": {
                "ID": self._unhealthy_pending.get(name), "Attributes": {"name": name},
            }, "_seq": seq}
            if not await self._handle_health_event(event, notify=delivered):
                delivered = False
        return delivered

    def _get_container_image(self, container_name: str) -> str:
        """Get image name for a container from state manager."""
        info = self.state_manager.get(container_name)
        return info.image if info else "unknown"

    def _get_container_uptime(self, container_name: str) -> int | None:
        """Get uptime seconds for a container from state manager."""
        info = self.state_manager.get(container_name)
        return info.uptime_seconds if info else None
