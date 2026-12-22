"""The "did not come back" alert after the bot was offline.

After a host reboot or power cut the bot comes back with everything else, and
a container whose autostart is off, or whose VPN dependency failed, stays
down without a word. Once autostart has had its grace period, one alert lists
the containers that ran before the gap and do not run now, each with a Start
button that asks first, same as /start.
"""

import logging
import time
from datetime import datetime, timezone
from typing import Awaitable, Callable, Iterable

from aiogram import Bot
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from src.alerts.manager import ChatIdStore
from src.bot.alert_callbacks import _parse_container_callback
from src.bot.control_commands import build_confirmation
from src.constants import (
    OFFLINE_CENSUS_CAP_SECONDS,
    OFFLINE_CENSUS_GRACE_SECONDS,
    OFFLINE_CENSUS_MAX_BUTTONS,
    OFFLINE_CENSUS_MAX_LISTED,
    OFFLINE_CENSUS_SETTLE_SECONDS,
)
from src.services.container_control import ContainerController
from src.state import ContainerStateManager
from src.utils.formatting import escape_markdown, fit_callback, safe_reply
from src.utils.last_alive import LastAlive, format_clock
from src.alerts.loudness import Loudness
from src.utils.telegram_retry import send_with_retry

logger = logging.getLogger(__name__)

START_PREFIX = "start:"

# A restarting container is already trying (crash alerts cover a loop), and a
# paused one was paused on purpose; neither is "did not come back".
_NOT_MISSING = {"running", "restarting", "paused"}


def _not_running(
    names: Iterable[str], state: ContainerStateManager, ignored: Iterable[str],
) -> tuple[list[tuple[str, str]], list[str]]:
    """(stopped as (name, status), gone) among *names*, ignored ones left out."""
    ignored_set = set(ignored)
    stopped: list[tuple[str, str]] = []
    gone: list[str] = []
    for name in sorted(set(names)):
        if name in ignored_set:
            continue
        info = state.get(name)
        if info is None:
            gone.append(name)
        elif info.status not in _NOT_MISSING:
            stopped.append((name, info.status))
    return stopped, gone


def build_missing_report(
    names: Iterable[str],
    since: datetime,
    state: ContainerStateManager,
    protected: Iterable[str] = (),
    ignored: Iterable[str] = (),
    now: datetime | None = None,
) -> tuple[str, InlineKeyboardMarkup | None] | None:
    """Text and Start buttons for containers in *names* not running now, or None."""
    protected_set = set(protected)
    stopped, gone = _not_running(names, state, ignored)
    total = len(stopped) + len(gone)
    if not total:
        return None

    when = format_clock(since, now or datetime.now(timezone.utc))
    noun = "container" if total == 1 else "containers"
    lines = [
        f"⚠️ *{total} {noun} did not come back*",
        # Parenthesised because the time can read "yesterday 23:40" or
        # "Nov 3 08:00", and "at yesterday" is not English.
        f"Running before the bot went offline ({when}), not running now:",
        "",
    ]
    entries: list[str] = []
    for name, status in stopped:
        note = ". 🛡️ Protected, start it from Unraid" if name in protected_set else ""
        entries.append(f"• {escape_markdown(name)} ({escape_markdown(status)}){note}")
    for name in gone:
        entries.append(f"• {escape_markdown(name)}: no longer exists")
    lines.extend(entries[:OFFLINE_CENSUS_MAX_LISTED])
    if len(entries) > OFFLINE_CENSUS_MAX_LISTED:
        lines.append(f"…and {len(entries) - OFFLINE_CENSUS_MAX_LISTED} more")

    buttons = [
        [InlineKeyboardButton(text=f"▶️ Start {name}", callback_data=fit_callback(START_PREFIX, name))]
        for name, _ in stopped if name not in protected_set
    ][:OFFLINE_CENSUS_MAX_BUTTONS]
    keyboard = InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None
    return "\n".join(lines), keyboard


class OfflineCensus:
    """A one-shot ``reconcile_hooks`` entry for the "did not come back" alert.

    Runs on the Docker event monitor's reconcile pass, which keeps running
    while Docker is down, so ``docker_connected`` must mean "answering now":
    while it is False the container state is stale and nothing is decided.
    The grace period starts at the first pass that sees Docker (containers
    autostart only once Docker is up) and starts again after an outage, since
    the daemon coming back runs autostart again.

    After the grace period the census sends once the list of missing
    containers has stayed the same for ``settle`` seconds, because Unraid
    starts containers one at a time and a slow autostart is still working
    through the list at five minutes. A list still changing at ``cap`` seconds
    after Docker first answered is sent as it stands.

    Delivery closes the census on disk; a failed send returns False so the
    pass ends and the next one retries. No chat yet is not a failure: the
    census waits for /start.
    """

    def __init__(
        self,
        last_alive: LastAlive,
        state: ContainerStateManager,
        chat_id_store: ChatIdStore,
        bot: Bot,
        protected: Iterable[str] = (),
        ignored: Iterable[str] = (),
        docker_connected: Callable[[], bool] = lambda: True,
        grace: float = OFFLINE_CENSUS_GRACE_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        settle: float = OFFLINE_CENSUS_SETTLE_SECONDS,
        cap: float = OFFLINE_CENSUS_CAP_SECONDS,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self._last_alive = last_alive
        self._state = state
        self._chat_id_store = chat_id_store
        self._bot = bot
        self._protected = list(protected)
        self._ignored = list(ignored)
        self._docker_connected = docker_connected
        self._grace = grace
        self._clock = clock
        self._settle = settle
        self._cap = max(cap, grace)
        # Wall clock for "yesterday 23:40"; ``clock`` is monotonic and only
        # times the grace and settle windows.
        self._now = now
        self._first_seen: float | None = None
        # The missing list at the last pass and when it last changed.
        self._missing: frozenset[str] | None = None
        self._changed_at = 0.0
        self.done = False

    def _restart_clock(self) -> None:
        self._first_seen = None
        self._missing = None

    async def __call__(self) -> bool:
        if self.done:
            return True
        census = self._last_alive.census
        if census is None:
            self.done = True
            return True
        if not self._docker_connected():
            if self._first_seen is not None:
                logger.info("Docker stopped answering; the did-not-come-back check starts over")
            self._restart_clock()
            return True
        now = self._clock()
        if self._first_seen is None:
            self._first_seen = now
        if now - self._first_seen < self._grace:
            return True

        stopped, gone = _not_running(census.containers, self._state, self._ignored)
        missing = frozenset([name for name, _ in stopped] + gone)
        if not missing:
            logger.info("Every container that ran before the bot went offline is back")
            await self._finish()
            return True
        if missing != self._missing:
            self._missing = missing
            self._changed_at = now
        settled = now - self._changed_at >= self._settle
        if not settled and now - self._first_seen < self._cap:
            return True

        report = build_missing_report(
            census.containers, census.since, self._state, self._protected, self._ignored,
            now=self._now(),
        )
        if report is None:
            await self._finish()
            return True
        chat_ids = self._chat_id_store.get_all_chat_ids()
        if not chat_ids:
            return True
        text, keyboard = report
        delivered = 0
        for cid in chat_ids:
            try:
                await send_with_retry(
                    self._bot.send_message, chat_id=cid, text=text,
                    parse_mode="Markdown", reply_markup=keyboard, loudness=Loudness.NORMAL,
                )
                delivered += 1
            except Exception as e:
                logger.error(f"Failed to send the did-not-come-back alert to {cid}: {e}")
        if not delivered:
            return False
        logger.info("Sent the did-not-come-back alert")
        await self._finish()
        return True

    async def _finish(self) -> None:
        self.done = True
        await self._last_alive.close_census()


def start_ask_callback(
    state: ContainerStateManager,
    controller: ContainerController,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """``start:<name>``: ask first, then the shared ``ctrl_confirm:`` handler starts it.

    The alert can sit in the chat for days, so a tap never acts on its own.
    """

    async def handler(callback: CallbackQuery) -> None:
        name = await _parse_container_callback(callback, state)
        if name is None:
            return
        if controller.is_protected(name):
            await callback.answer(f"{name} is protected", show_alert=True)
            return
        info = state.get(name)
        if info is not None and info.status == "running":
            await callback.answer(f"{name} is already running")
            return
        await callback.answer()
        text, keyboard = build_confirmation("start", name, info.status if info else "unknown")
        if isinstance(callback.message, Message):
            await safe_reply(callback.message, text, reply_markup=keyboard)

    return handler
