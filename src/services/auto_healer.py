import logging
import time
from typing import TYPE_CHECKING, Any, Callable, Literal

if TYPE_CHECKING:
    from src.config import AutoHealConfig
    from src.services.container_control import ContainerController
    from src.alerts.manager import AlertSender

logger = logging.getLogger(__name__)

HealOutcome = Literal["restarted", "failed", "gave_up", "skipped"]


class AutoHealer:
    """Auto-restarts opted-in containers reporting HEALTHCHECK 'unhealthy'.

    A per-container, time-windowed storm guard prevents restart loops: after
    ``max_restarts`` within ``window_minutes`` the healer gives up and sends a
    single escalation until the window clears. Failed restart attempts count
    toward the guard, so a container whose restart keeps erroring escalates
    instead of retrying forever.

    A restart notice that Telegram does not take is held, one per container,
    and resent by ``retry_notices()`` on the Docker monitor's reconcile pass.
    """

    MAX_PENDING_NOTICES = 20

    def __init__(self, config: "AutoHealConfig", controller: "ContainerController", alert_manager: "AlertSender") -> None:
        self._config = config
        self._controller = controller
        self._alert_manager = alert_manager
        # Monotonic timestamps of recent restart attempts per container —
        # immune to NTP steps and host clock changes.
        self._restarts: dict[str, list[float]] = {}
        self._gave_up: set[str] = set()
        # Undelivered restart notices (send kwargs), oldest first.
        self._unsent: dict[str, dict[str, Any]] = {}

    def is_enabled(self, container_name: str) -> bool:
        if not self._config.enabled:
            return False
        if container_name not in self._config.containers:
            return False
        if self._controller.is_protected(container_name):
            return False
        return True

    def give_up_announced(self, container_name: str) -> bool:
        """Whether the give-up alert for this window reached a chat."""
        return container_name in self._gave_up

    def notice_held(self, container_name: str) -> bool:
        """Whether this container's latest restart notice is still unsent."""
        return container_name in self._unsent

    def _hold(self, container_name: str, notice: dict[str, Any]) -> None:
        self._unsent.pop(container_name, None)
        self._unsent[container_name] = notice
        while len(self._unsent) > self.MAX_PENDING_NOTICES:
            dropped = next(iter(self._unsent))
            del self._unsent[dropped]
            logger.error(f"Dropped undelivered auto-heal notice for {dropped}: too many pending")

    async def retry_notices(self, skip: Callable[[str], bool]) -> bool:
        """Resend held restart notices, stopping at the first that still fails.

        ``skip`` names containers whose notice is dropped instead (muted since).
        """
        for name, notice in list(self._unsent.items()):
            if skip(name):
                self._unsent.pop(name, None)
                continue
            if not await self._alert_manager.send_autoheal_alert(**notice):
                return False
            if self._unsent.get(name) is notice:
                del self._unsent[name]
        return True

    def _prune_and_count(self, container_name: str, now: float) -> int:
        """Drop attempts older than the window and return how many remain.

        Mutates state: prunes ``_restarts`` and clears the container's
        gave-up flag once its window is empty.
        """
        cutoff = now - self._config.window_minutes * 60
        times = [t for t in self._restarts.get(container_name, []) if t > cutoff]
        self._restarts[container_name] = times
        if not times:
            self._gave_up.discard(container_name)
        return len(times)

    async def heal(self, container_name: str, notify: bool = True) -> HealOutcome:
        """Attempt one restart of an unhealthy container.

        With ``notify`` False (Telegram already failed this pass) the restart
        still happens and its notice is held without a send; a give-up is not
        sent and stays unannounced, so it is asked again.

        Returns:
            ``"restarted"`` on a successful restart, ``"failed"`` when the
            restart errored, ``"gave_up"`` while the storm guard is exhausted
            (the escalation alert is sent only on the first give-up per window),
            ``"skipped"`` when the container was no longer running and
            unhealthy by the time Docker was asked (no restart, no notice, and
            the attempt does not count toward the guard).
        """
        now = time.monotonic()
        count = self._prune_and_count(container_name, now)
        if count >= self._config.max_restarts:
            if container_name not in self._gave_up:
                logger.warning(
                    f"Auto-heal giving up on {container_name} after {count} restarts in {self._config.window_minutes} min"
                )
                # Recorded only once delivered, so a lost alert is resent the
                # next time heal() is asked (see give_up_announced).
                if notify and await self._alert_manager.send_autoheal_alert(
                    container_name=container_name, attempt=count, max_attempts=self._config.max_restarts, gave_up=True,
                ):
                    self._gave_up.add(container_name)
                    # It says how many restarts it took; an unsent notice adds nothing.
                    self._unsent.pop(container_name, None)
            return "gave_up"
        # Recorded before the await, so a second unhealthy event handled
        # meanwhile sees this attempt in the guard.
        self._restarts.setdefault(container_name, []).append(now)
        attempt = count + 1
        logger.info(f"Auto-restarting unhealthy container {container_name} (attempt {attempt}/{self._config.max_restarts})")
        # Re-checked inside the Docker call: the user may have stopped it
        # since the health event, and auto-heal must never start what the
        # user stopped.
        result = await self._controller.restart_if_unhealthy(container_name)
        if result is None:
            times = self._restarts.get(container_name, [])
            if now in times:
                times.remove(now)
            return "skipped"
        failed = not result.startswith("✅")
        if failed:
            logger.warning(f"Auto-heal restart of {container_name} failed: {result}")
        notice: dict[str, Any] = {
            "container_name": container_name, "attempt": attempt,
            "max_attempts": self._config.max_restarts, "gave_up": False, "failed": failed,
        }
        # This notice carries the attempt count, so it replaces an older unsent one.
        self._unsent.pop(container_name, None)
        if not (notify and await self._alert_manager.send_autoheal_alert(**notice)):
            logger.warning(f"Auto-heal notice for {container_name} not delivered; will retry")
            self._hold(container_name, notice)
        return "failed" if failed else "restarted"
