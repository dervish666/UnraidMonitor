"""UPS monitoring on top of a NUT server.

Follows the same shape as the Unraid monitors: a long-lived poll loop, an
edge-triggered alert on each status change, and a cache the /ups command reads
so a button press does not open its own socket.

The design rule that matters here: a poll that could not reach upsd is never
reported as "UPS fine". It is tracked separately and surfaced as unavailable,
because a silent monitor is indistinguishable from a healthy one otherwise.
"""

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable, TYPE_CHECKING

from src.alerts.episodes import EpisodeTracker, Notice
from src.alerts.loudness import Loudness
from src.alerts.severity import Severity
from src.constants import (
    NUT_ALERT_FLAGS,
    NUT_UNAVAILABLE_AFTER_FAILURES,
)
from src.utils.poll_health import describe_poll
from src.nut.client import (
    STATUS_MEANINGS,
    NutAuthError,
    NutClient,
    NutConfigError,
    NutError,
)

if TYPE_CHECKING:
    from src.config import NutConfig
    from src.alerts.server_mute_manager import ServerMuteManager

logger = logging.getLogger(__name__)

# How long cached readings stay fresh for /ups before a new fetch.
_CACHE_TTL = 20  # seconds

# Replace-battery is a standing condition, not an event. Nag daily.
_REPLACE_BATTERY_COOLDOWN = 86400
# Floor between repeats of the same flag alert, so a flapping mains supply
# cannot turn into a message every poll.
_FLAG_COOLDOWN = 60
# A low battery while on battery is a countdown, not a standing condition:
# it repeats at this interval with the charge and runtime left.
_BATTERY_LOW_REPEAT_SECONDS = 300
# Flags that ring through quiet hours: the server is about to lose power.
# The rest (replace battery, overload, bypass, output off, alarm) ring
# outside quiet hours and arrive silently inside them.
_URGENT_FLAGS = frozenset({"OB", "LB", "FSD"})


def format_runtime(seconds: str | float | int | None) -> str:
    """Render battery.runtime as a human span.

    NUT hands every variable over as a string, so this takes one.
    """
    if seconds is None:
        return "unknown"
    try:
        total = int(float(seconds))
    except (TypeError, ValueError):
        return "unknown"
    if total < 0:
        return "unknown"
    hours, remainder = divmod(total, 3600)
    minutes = remainder // 60
    if hours and minutes:
        return f"{hours}h {minutes}m"
    if hours:
        return f"{hours}h"
    if minutes:
        return f"{minutes}m"
    return f"{total}s"


def format_duration(seconds: float) -> str:
    """Render an elapsed span for recovery messages."""
    total = int(seconds)
    if total < 60:
        return f"{total}s"
    minutes, secs = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m {secs}s" if secs else f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes}m" if minutes else f"{hours}h"


def parse_status(raw: str | None) -> set[str]:
    """Split ups.status into its flags.

    It is an opaque string of space-separated tokens, and several are normally
    set at once ("OL TRIM CHRG" is a healthy UPS trimming voltage).
    """
    if not raw:
        return set()
    return {token for token in raw.split() if token}


def _as_float(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class UpsMonitor:
    """Polls a NUT server and alerts on UPS status changes."""

    def __init__(
        self,
        client: NutClient,
        config: "NutConfig",
        on_alert: Callable[..., Awaitable[bool]],
        mute_manager: "ServerMuteManager",
    ) -> None:
        self._client = client
        self._config = config
        self._on_alert = on_alert
        self._mute_manager = mute_manager

        self._running = False
        # None until the first successful poll: "never reached it" and "lost
        # it" want different handling, so they are different states.
        self._available: bool | None = None
        self._consecutive_failures = 0
        self._last_error: str | None = None
        self._last_success: float | None = None  # time.time()
        # Set while upsd answers but rejects our UPS name: a setup mistake,
        # not the dormant "no NUT server here" state.
        self._misconfigured: str | None = None
        # Reality (_available) and what the user has been told are separate:
        # flipping _available during a mute used to swallow the outage alert
        # for good, since only the true->false edge alerted.
        self._outage_announced = False

        self._ups_name: str | None = None
        self._variables: dict[str, str] = {}
        self._fetched_at: float = 0.0

        self._known_flags: set[str] = set()
        # The flags as last read. _known_flags leaves out any whose alert is
        # still owed, and the battery check must not wait for that alert.
        self._live_flags: set[str] = set()
        self._on_battery_since: float | None = None
        # The first line of a "back on mains" no chat has had yet.
        self._mains_owed: str | None = None
        self._last_alert_times: dict[str, float] = {}
        # High load: one alert per episode, a reminder every
        # ALERT_REMINDER_SECONDS, then one "normal" message.
        self._episodes = EpisodeTracker()
        # Low battery on battery: same tracker shape, repeating as a countdown,
        # closed silently because "UPS Back On Mains" already says it ended.
        self._battery_episodes = EpisodeTracker(reminder_seconds=_BATTERY_LOW_REPEAT_SECONDS)
        # Set by clear_alert_state(): the next checked poll reports every
        # present flag, as if nothing were known.
        self._rearm = False
        # Set when a poll's checks were skipped by the UPS mute, so the first
        # poll after it (expiry or early unmute) re-arms.
        self._skipped_while_muted = False

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def is_available(self) -> bool:
        """True only once a poll has actually succeeded and not since failed."""
        return self._available is True

    @property
    def last_error(self) -> str | None:
        return self._last_error

    @property
    def ups_name(self) -> str | None:
        return self._ups_name

    @property
    def target(self) -> str:
        """``host:port`` of the NUT server being polled."""
        return self._client.target

    @property
    def has_polled(self) -> bool:
        """True once any poll has finished, successful or not.

        Before that, "not available" means "not asked yet", which the startup
        message must not report as a failure.
        """
        return self._available is not None or self._consecutive_failures > 0

    @property
    def never_reached(self) -> bool:
        """Polled, failed, and never once succeeded: most likely no NUT server."""
        return (
            self._available is None and self._consecutive_failures > 0
            and self._misconfigured is None
        )

    @property
    def misconfigured(self) -> str | None:
        """Why upsd rejected our UPS name, while it does; None otherwise."""
        return self._misconfigured

    @property
    def has_answered(self) -> bool:
        """True once any poll has succeeded, even if later ones failed.

        NUT is on by default and dormant where nothing answers, so a monitor
        existing says nothing about a UPS being there. This does: UPS settings
        are worth showing once a NUT server has replied at least once.
        """
        return self._last_success is not None

    def describe_poll(self) -> str:
        return describe_poll(self._last_success, self._consecutive_failures, self._last_error)

    async def start(self) -> None:
        """Run the poll loop. Wrap in asyncio.create_task() from startup."""
        if self._running:
            return
        self._running = True
        logger.info(f"UPS monitor started against {self._client.target}")

        while self._running:
            try:
                await self.check_once()
            except Exception as e:
                logger.error(f"Error in UPS monitor: {e}")
            await asyncio.sleep(self._config.poll_seconds)

    async def stop(self) -> None:
        self._running = False
        logger.info("UPS monitor stopped")

    # ------------------------------------------------------------------
    # Polling
    # ------------------------------------------------------------------

    async def check_once(self) -> dict[str, str] | None:
        """Poll once and alert on anything that changed.

        Returns:
            The variable map, or None when the server could not be read.
        """
        try:
            name, variables = await self._client.fetch(self._config.ups_name or None)
        except NutError as e:
            await self._handle_failure(e)
            return None

        self._consecutive_failures = 0
        self._last_error = None
        self._last_success = time.time()
        self._misconfigured = None
        self._ups_name = name
        self._variables = variables
        self._fetched_at = time.monotonic()

        self._available = True

        if self._mute_manager.is_ups_muted():
            # Leave _known_flags alone: a flag raised during the mute and still
            # present when it ends must count as new, or a power cut that
            # starts under a mute never alerts at all.
            logger.debug("UPS alerts muted, skipping checks")
            self._skipped_while_muted = True
            return variables
        if self._skipped_while_muted:
            self._skipped_while_muted = False
            self.clear_alert_state()

        if self._outage_announced and await self._alert(
            "UPS monitoring restored",
            f"Talking to {self._client.target} again.\n"
            f"{self._describe_now(variables)}",
            loudness=Loudness.SILENT, severity=Severity.GOOD,
        ):
            self._outage_announced = False

        status_read = await self._check_status(variables)
        await self._check_thresholds(variables)
        if status_read:
            # A re-arm waits for a poll that reports flags to compare.
            self._rearm = False
        self._prune_cooldowns()
        return variables

    async def _handle_failure(self, error: NutError) -> None:
        """Record a failed poll, and alert only if we had a working link."""
        self._consecutive_failures += 1
        self._last_error = str(error)

        if isinstance(error, NutAuthError):
            # Credentials will not fix themselves. Say so once, loudly, then
            # stop retrying so the log does not fill with the same rejection.
            logger.error(f"NUT authentication failed: {error}")
            self._available = False
            if not self._outage_announced and not self._mute_manager.is_ups_muted():
                self._outage_announced = await self._alert(
                    "UPS monitoring stopped, login rejected",
                    f"{self._client.target} rejected the credentials.\n"
                    f"Check NUT_USERNAME and NUT_PASSWORD.",
                    loudness=Loudness.NORMAL, severity=Severity.WARNING,
                )
            if self._outage_announced:
                # Only stop once the user knows; stopping while muted or
                # while Telegram was down left a dead monitor nobody heard of.
                self._running = False
            return

        if isinstance(error, NutConfigError):
            if self._misconfigured is None:
                wanted = self._config.ups_name or "(auto)"
                logger.warning(
                    f"NUT server {self._client.target} answered but rejects UPS "
                    f"name {wanted!r}: {error}. Set nut.ups_name to one it serves."
                )
            self._misconfigured = str(error)
            if self._available is None:
                return
            # Worked before (UPS renamed?): also run the outage ladder below.
        else:
            self._misconfigured = None

        if self._available is None:
            # Never connected. Most installs have no NUT server, so this is a
            # log line and nothing more.
            if self._consecutive_failures == 1:
                logger.info(
                    f"No NUT server at {self._client.target} ({error}). "
                    f"UPS monitoring stays idle; set nut.host or turn it off "
                    f"in /manage -> Features."
                )
            else:
                logger.debug(f"NUT still unreachable at {self._client.target}: {error}")
            return

        if self._consecutive_failures >= NUT_UNAVAILABLE_AFTER_FAILURES:
            if self._available is True:
                logger.warning(f"Lost contact with NUT server {self._client.target}: {error}")
            self._available = False
            # Retried every failed poll until delivered, so an outage that
            # starts under a mute is still announced once the mute ends.
            if not self._outage_announced and not self._mute_manager.is_ups_muted():
                self._outage_announced = await self._alert(
                    "UPS monitoring unavailable",
                    f"Lost contact with {self._client.target} after "
                    f"{self._consecutive_failures} attempts.\n"
                    f"Last error: {error}\n\n"
                    f"UPS status is unknown, not healthy.",
                    loudness=Loudness.NORMAL, severity=Severity.WARNING,
                )
        else:
            logger.debug(
                f"NUT poll failed ({self._consecutive_failures}/"
                f"{NUT_UNAVAILABLE_AFTER_FAILURES}): {error}"
            )

    # ------------------------------------------------------------------
    # Checks
    # ------------------------------------------------------------------

    async def _check_status(self, variables: dict[str, str]) -> bool:
        """Alert on flags that have just appeared, and on the return to mains.

        Returns False when the reading has no ``ups.status``. No status is not
        "no flags": read as an empty set, it sent "back on mains" mid-outage.
        The known flags stay as they were until a reading reports them.
        """
        raw_status = variables.get("ups.status")
        if not raw_status or not raw_status.strip():
            logger.debug("UPS reading has no ups.status; keeping the last known flags")
            return False
        flags = parse_status(raw_status)
        previous = self._known_flags
        appeared = set(flags) if self._rearm else flags - previous

        # Back on mains after a run on battery. Only OL says so: OFF (the UPS
        # cut its output) or a reading with neither flag is not mains, so OB
        # stays known and the recovery waits for OL.
        if "OB" in previous and "OB" not in flags and "OL" not in flags:
            flags = flags | {"OB"}
        elif "OB" in previous and "OB" not in flags:
            self._mains_owed = "Mains is back."
            if self._on_battery_since is not None:
                elapsed = format_duration(time.monotonic() - self._on_battery_since)
                self._mains_owed = f"Mains is back after {elapsed}."
        # Held apart from the flags: holding OB "known" until this was
        # delivered made a second cut look like the last one, still running.
        # A cut the user hears about writes a new notice when it ends. One too
        # short to announce leaves the old one owed, or "on battery" would
        # stay the last word.
        if "OB" not in flags and self._mains_owed and "OL" in flags and await self._alert(
            "UPS back on mains",
            f"{self._mains_owed}\n{self._describe_now(variables)}",
            loudness=Loudness.SILENT, severity=Severity.GOOD,
        ):
            self._mains_owed = None
        if "OB" not in flags:
            # Also ends a cut too short to be announced (inside the cooldown),
            # or the next one would count its time on battery from here.
            self._on_battery_since = None

        if "OB" in appeared and self._on_battery_since is None:
            self._on_battery_since = time.monotonic()

        undelivered: set[str] = set()
        for flag in NUT_ALERT_FLAGS:
            if flag not in appeared:
                continue
            cooldown = (
                _REPLACE_BATTERY_COOLDOWN if flag == "RB" else _FLAG_COOLDOWN
            )
            urgent = flag in _URGENT_FLAGS
            sent = await self._rate_limited(
                f"flag:{flag}",
                cooldown,
                self._flag_title(flag),
                f"{STATUS_MEANINGS.get(flag, flag)}.\n{self._describe_now(variables)}",
                Loudness.URGENT if urgent else Loudness.NORMAL,
                Severity.URGENT if urgent else Severity.WARNING,
            )
            if not sent:
                undelivered.add(flag)

        # A flag whose alert did not go out stays "new" for the next poll,
        # and so does one the cooldown held back: a second power cut within a
        # minute of the first must still alert if it lasts.
        self._live_flags = set(flags)
        self._known_flags = flags - undelivered
        return True

    async def _check_thresholds(self, variables: dict[str, str]) -> None:
        """Warn on a draining battery and on a UPS carrying too much load."""
        flags = self._live_flags

        charge = _as_float(variables.get("battery.charge"))
        battery_threshold = self._config.battery_charge_threshold
        if charge is not None and "OB" in flags:
            runtime = format_runtime(variables.get("battery.runtime"))

            async def battery_alert(notice: Notice) -> bool:
                # Every repeat of this countdown rings: it is the runtime left
                # before the server goes down, not a "still going" reminder.
                left = f", {runtime} left" if runtime != "unknown" else ""
                return await self._alert(
                    f"UPS battery low ({charge:.0f}%{left})",
                    f"Battery at {charge:.0f}% "
                    f"(threshold: {battery_threshold}%) while on battery.\n"
                    f"Runtime left: {runtime}",
                    loudness=Loudness.URGENT, severity=Severity.URGENT,
                )

            await self._battery_episodes.observe(
                "battery_charge", charge, battery_threshold,
                alert=battery_alert, low_is_bad=True,
            )
        elif "OB" not in flags:
            # Off battery: the episode is over and "Back On Mains" said so.
            self._battery_episodes.forget("battery_charge")

        load = _as_float(variables.get("ups.load"))
        threshold = self._config.load_threshold
        if load is None:
            return
        nominal_value = _as_float(variables.get("ups.realpower.nominal"))
        watts = ""
        if nominal_value:
            watts = f" (about {nominal_value * load / 100:.0f}W of {nominal_value:.0f}W)"

        async def load_alert(notice: Notice) -> bool:
            still = ""
            if notice.reminder:
                still = f"\nStill high after {notice.open_for}."
            return await self._alert(
                f"UPS load high ({load:.0f}%)",
                f"Load at {load:.0f}%{watts} "
                f"(threshold: {threshold}%).\n"
                f"Runtime on battery would be shorter than usual.{still}",
                # A silent reminder is still the same problem.
                loudness=notice.loudness(), severity=Severity.WARNING,
            )

        async def load_recovered() -> bool:
            return await self._alert(
                "UPS load back to normal",
                f"Load at {load:.0f}% (threshold: {threshold}%).",
                alert_type="recovery",
                loudness=Loudness.SILENT, severity=Severity.GOOD,
            )

        await self._episodes.observe(
            "load", load, threshold, alert=load_alert, recover=load_recovered,
        )

    # ------------------------------------------------------------------
    # Reading for /ups and the alert bodies
    # ------------------------------------------------------------------

    async def get_snapshot(self, force: bool = False) -> dict[str, Any]:
        """Current UPS reading for display.

        Always returns a dict. When the server cannot be read it says so
        explicitly rather than returning an empty set of values that would
        read as a healthy UPS.
        """
        # Availability and the failure count belong to the poll loop, which
        # alerts on their transitions. Changing them here made _handle_failure
        # skip a real outage alert and made the next good poll announce a
        # recovery nobody had been told about. This view reports its own read.
        fresh = (time.monotonic() - self._fetched_at) < _CACHE_TTL
        if force or not fresh or not self._variables:
            try:
                name, variables = await self._client.fetch(self._config.ups_name or None)
                self._ups_name = name
                self._variables = variables
                self._fetched_at = time.monotonic()
                self._last_error = None
                available = True
            except NutError as e:
                self._last_error = str(e)
                available = False
        else:
            # A cached reading is good unless a poll has failed since. The
            # poll loop's own flag can still say "down" from before this view
            # fetched it, which made two /ups in a row disagree.
            available = self._last_error is None

        return {
            "available": available,
            "target": self._client.target,
            "ups": self._ups_name,
            "variables": dict(self._variables),
            "error": self._last_error,
            "age_seconds": (
                time.monotonic() - self._fetched_at if self._fetched_at else None
            ),
            "on_battery_since": self._on_battery_since,
        }

    def _describe_now(self, variables: dict[str, str]) -> str:
        """One-line summary appended to every UPS alert."""
        parts: list[str] = []
        status = variables.get("ups.status")
        if status:
            parts.append(f"Status: {status}")
        charge = _as_float(variables.get("battery.charge"))
        if charge is not None:
            parts.append(f"Battery: {charge:.0f}%")
        runtime = variables.get("battery.runtime")
        if runtime is not None:
            parts.append(f"Runtime: {format_runtime(runtime)}")
        load = _as_float(variables.get("ups.load"))
        if load is not None:
            parts.append(f"Load: {load:.0f}%")
        return " • ".join(parts) if parts else "No readings available."

    @staticmethod
    def _flag_title(flag: str) -> str:
        titles = {
            "OB": "UPS on battery",
            "LB": "UPS battery critical",
            "RB": "UPS battery needs replacing",
            "OVER": "UPS overloaded",
            "BYPASS": "UPS on bypass",
            "OFF": "UPS output off",
            "FSD": "UPS forced shutdown",
            "ALARM": "UPS alarm",
        }
        return titles.get(flag, f"UPS status {flag}")

    # ------------------------------------------------------------------
    # Alert plumbing
    # ------------------------------------------------------------------

    async def _alert(
        self, title: str, message: str, alert_type: str = "ups", *, loudness: Loudness,
        severity: Severity,
    ) -> bool:
        """True when the alert reached at least one chat."""
        try:
            return bool(await self._on_alert(
                title=title, message=message, alert_type=alert_type, loudness=loudness,
                severity=severity,
            ))
        except Exception as e:
            logger.error(f"Failed to send UPS alert {title!r}: {e}")
            return False

    async def _rate_limited(
        self, key: str, cooldown: float, title: str, message: str, loudness: Loudness,
        severity: Severity,
    ) -> bool | None:
        """True sent, False send failed, None suppressed by the cooldown."""
        now = time.monotonic()
        # -inf, not 0: on a freshly booted host time.monotonic() can be below
        # the cooldown, and 0 would swallow the very first alert.
        last = self._last_alert_times.get(key, float("-inf"))
        if now - last < cooldown:
            logger.debug(f"Suppressing duplicate UPS alert {key} (cooldown)")
            return None
        if await self._alert(title, message, loudness=loudness, severity=severity):
            self._last_alert_times[key] = now
            return True
        return False

    def _prune_cooldowns(self) -> None:
        cutoff = time.monotonic() - (_REPLACE_BATTERY_COOLDOWN * 2)
        for key in [k for k, t in self._last_alert_times.items() if t < cutoff]:
            del self._last_alert_times[key]

    def clear_alert_state(self) -> None:
        """Re-arm after an early unmute, so the next poll re-reports reality.

        Checks are skipped while muted, so a power cut that ended and began
        again under the mute looks like one that never ended. Every present
        flag and a high load alert again. The known flags and the load episode
        are kept, not wiped: a run on battery that ended during the mute still
        gets its "back on mains", and a load that settled still gets "normal".
        """
        self._last_alert_times.clear()
        self._rearm = True
        self._episodes.rearm_all()
        self._battery_episodes.rearm_all()
