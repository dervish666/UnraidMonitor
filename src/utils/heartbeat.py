"""Liveness heartbeat backing the Docker HEALTHCHECK.

The bot exposes no HTTP port, so liveness is signalled by touching a file
from inside the event loop: a fresh mtime proves the process exists *and*
the loop is still scheduling work. The Dockerfile HEALTHCHECK fails once
the file is older than HEARTBEAT_MAX_AGE_SECONDS (or missing).

A failing HEALTHCHECK only marks the container unhealthy; Docker Engine
does not restart it. The restart, when every monitor has died, is the
bot's own (``on_dead``).

Nothing on the host can report the host itself going away, so each beat can
also GET an off-host push URL (``bot.heartbeat_url``, healthchecks.io or an
Uptime Kuma push monitor): when the pings stop, that service raises the alarm.
"""

import asyncio
import logging
import os
import time
from typing import Awaitable, Callable, Sequence
from urllib.parse import urlsplit

import aiohttp

from src.constants import (
    DEAD_MONITORS_RESTART_GRACE_SECONDS,
    HEARTBEAT_INTERVAL_SECONDS,
    HEARTBEAT_PATH,
    HEARTBEAT_URL_TIMEOUT_SECONDS,
)
from src.utils.poll_health import PollHealth

logger = logging.getLogger(__name__)


async def heartbeat_loop(
    path: str = HEARTBEAT_PATH,
    interval: float = HEARTBEAT_INTERVAL_SECONDS,
    alive: Callable[[], bool] | None = None,
    on_dead: Callable[[], Awaitable[object]] | None = None,
    grace: float = DEAD_MONITORS_RESTART_GRACE_SECONDS,
    on_beat: Sequence[Callable[[], Awaitable[object]]] | None = None,
) -> None:
    """Touch the heartbeat file every ``interval`` seconds.

    With *alive*, the beat stops while it returns False (every monitor has
    died), so Docker shows the container unhealthy: a live event loop with
    nothing watching is not healthy. Once that has lasted *grace* seconds,
    *on_dead* runs, once (it restarts the process, rate-limited).

    *on_beat* hooks run after each beat that touched the file, and not while
    the beat is stopped, so the off-host ping and the last-alive record stop
    with it. The sequence is read on every beat, so hooks added after the
    loop started (once config is loaded) are picked up.
    """
    dead_since: float | None = None
    asked = False
    while True:
        if alive is not None and not alive():
            if dead_since is None:
                logger.critical("No monitor is running; stopping the heartbeat")
                dead_since = time.monotonic()
            if on_dead is not None and not asked and time.monotonic() - dead_since >= grace:
                asked = True
                try:
                    await on_dead()
                except Exception as e:
                    logger.error(f"Restart after every monitor died failed: {e}", exc_info=True)
            await asyncio.sleep(interval)
            continue
        dead_since = None
        asked = False
        try:
            with open(path, "w") as f:
                f.write(str(os.getpid()))
        except OSError as e:
            # Health reporting must never take the bot down with it.
            logger.warning(f"Failed to write heartbeat file {path}: {e}")
        for hook in list(on_beat or ()):
            try:
                await hook()
            except Exception as e:
                logger.error(f"Heartbeat hook failed: {e}", exc_info=True)
        await asyncio.sleep(interval)


def redact_url(url: str) -> str:
    """Scheme and host only: a push URL carries its token in the path."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or "?"
        if parts.port:
            host = f"{host}:{parts.port}"
    except ValueError:
        return "(unreadable URL)"
    tail = "/…" if parts.path not in ("", "/") or parts.query else ""
    return f"{parts.scheme}://{host}{tail}"


def _describe_error(error: BaseException) -> str:
    """A short reason that never quotes the URL (aiohttp errors often do)."""
    if isinstance(error, TimeoutError):
        return "timed out"
    if isinstance(error, aiohttp.ClientConnectorError):
        return "could not connect"
    if isinstance(error, aiohttp.InvalidURL):
        return "invalid URL"
    return type(error).__name__


class OffHostPing:
    """One GET per heartbeat to a push monitor, never retried within the beat.

    A failure streak is logged once when it starts and once when it ends: the
    off-host service is the one that alerts, and a log line every minute for
    an hour-long outage would bury everything else.
    """

    def __init__(self, url: str, timeout: float = HEARTBEAT_URL_TIMEOUT_SECONDS) -> None:
        self._url = url
        self._timeout = timeout
        self.target = redact_url(url)
        self.health = PollHealth(noun="ping")

    async def ping(self) -> bool:
        error = await self._get()
        if error is None:
            if self.health.consecutive_failures:
                n = self.health.consecutive_failures
                logger.info(
                    f"Off-host heartbeat to {self.target} is answering again "
                    f"after {n} failed ping{'' if n == 1 else 's'}"
                )
            self.health.ok()
            return True
        if not self.health.consecutive_failures:
            logger.warning(
                f"Off-host heartbeat to {self.target} failed: {error}. "
                "Logged once until it answers again."
            )
        self.health.failed(error)
        return False

    async def _get(self) -> str | None:
        try:
            timeout = aiohttp.ClientTimeout(total=self._timeout)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(self._url) as resp:
                    if resp.status >= 400:
                        return f"HTTP {resp.status}"
                    return None
        except Exception as e:
            return _describe_error(e)

    def describe(self) -> str:
        """'https://hc-ping.com/… (last ping 40s ago)' for /health."""
        return f"{self.target} ({self.health.describe()})"
