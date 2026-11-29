"""The watched-container list as a live setting, and the new-container prompt.

Log watching used to be fixed at startup, so a container installed after
/setup was never watched until the wizard ran again. LogWatchControl edits the
running LogWatcher, the config dict the rest of the bot reads, and
config.yaml in one place. NewContainerPrompter asks once, when a container
appears while the bot runs, whether to add it.
"""

import asyncio
import logging
from typing import TYPE_CHECKING, Any, Iterable

import docker
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from src.config import save_watched_containers
from src.constants import (
    NEW_CONTAINER_DISMISSED_MAX,
    NEW_CONTAINER_DISMISSED_PATH,
    NEW_CONTAINER_PENDING_MAX,
    NEW_CONTAINER_SEEN_MAX,
)
from src.utils.formatting import fit_callback, validate_container_name
from src.utils.json_store import atomic_write_json, load_json, log_rejected
from src.alerts.loudness import Loudness
from src.alerts.severity import bold_markdown
from src.utils.telegram_retry import send_with_retry

if TYPE_CHECKING:
    from aiogram import Bot

    from src.alerts.manager import ChatIdStore
    from src.monitors.log_watcher import LogWatcher

logger = logging.getLogger(__name__)

ADD_PREFIX = "lw_add:"
SKIP_PREFIX = "lw_skip:"


class LogWatchControl:
    """One owner for the watched-container list while the bot runs."""

    def __init__(
        self,
        watcher: "LogWatcher",
        log_watching_config: dict[str, Any],
        config_path: str | None,
    ) -> None:
        self._watcher = watcher
        self._config = log_watching_config
        self._config_path = config_path

    @property
    def containers(self) -> list[str]:
        return list(self._watcher.containers)

    def is_watched(self, name: str) -> bool:
        return name in self._watcher.containers

    def set_containers(self, names: list[str]) -> bool:
        """Watch exactly *names* from now on. True when config.yaml has it too.

        The change is live whatever the disk says; a failed write is logged
        and reported so the user knows it ends at the next restart.
        """
        valid = [n for n in dict.fromkeys(names) if validate_container_name(n)]
        dropped = set(names) - set(valid)
        if dropped:
            logger.warning(f"Dropped invalid log-watching container names: {sorted(dropped)[:5]}")
        self._watcher.set_containers(valid)
        self._config["containers"] = list(valid)
        try:
            save_watched_containers(self._config_path, valid)
        except Exception as e:
            logger.error(f"Could not save log_watching.containers to config.yaml: {e}", exc_info=True)
            return False
        return True

    def add(self, name: str) -> tuple[bool, bool]:
        """Start watching one container. Returns (added, saved)."""
        if self.is_watched(name):
            return False, True
        return True, self.set_containers([*self.containers, name])


def _bounded_add(store: dict[str, None], name: str, limit: int) -> str | None:
    """Add *name* as the newest entry, dropping the oldest past *limit*."""
    store.pop(name, None)
    store[name] = None
    dropped = None
    while len(store) > limit:
        dropped = next(iter(store))
        del store[dropped]
    return dropped


class NewContainerPrompter:
    """Asks once per container name whether to watch its logs.

    A name is new when the Docker event monitor reports a create or start for
    a container it had no state for, and this run has not seen it either: the
    startup snapshot and every name asked about count as seen, so a container
    recreated under its old name by /pull or an Unraid template update never
    asks. "Not now" is kept on disk; a prompt Telegram did not accept is held
    and retried on the reconcile pass.
    """

    def __init__(
        self,
        control: LogWatchControl,
        bot: "Bot",
        chat_id_store: "ChatIdStore",
        *,
        enabled: bool = True,
        protected_containers: Iterable[str] = (),
        ignored_containers: Iterable[str] = (),
        known_names: Iterable[str] = (),
        docker_client: Any = None,
        dismissed_path: str = NEW_CONTAINER_DISMISSED_PATH,
    ) -> None:
        self._control = control
        self._bot = bot
        self._chat_id_store = chat_id_store
        self.enabled = enabled
        # protected_containers is accepted and not used: reading a protected
        # container's logs controls nothing, and the Features picker offers
        # them, so the prompt asks about them like any other.
        self._ignored = set(ignored_containers)
        self._docker = docker_client
        self._dismissed_path = dismissed_path
        self._seen: dict[str, None] = {}
        for name in known_names:
            _bounded_add(self._seen, name, NEW_CONTAINER_SEEN_MAX)
        # Names a prompt went out for this run, newest last: what a button
        # (maybe carrying a cut name) can refer to.
        self._asked: dict[str, None] = {}
        self._pending: dict[str, None] = {}
        self._dismissed = self._load_dismissed()

    # -- state ---------------------------------------------------------------

    def _load_dismissed(self) -> dict[str, None]:
        data = load_json(self._dismissed_path, list, "log watch dismissals")
        if data is None:
            return {}
        kept: dict[str, None] = {}
        rejected: list[str] = []
        for entry in data:
            if isinstance(entry, str) and validate_container_name(entry):
                _bounded_add(kept, entry, NEW_CONTAINER_DISMISSED_MAX)
            else:
                rejected.append(repr(entry)[:40])
        log_rejected("log watch dismissals", rejected)
        return kept

    def _save_dismissed(self) -> bool:
        try:
            atomic_write_json(self._dismissed_path, list(self._dismissed))
        except Exception as e:
            logger.error(f"Could not save {self._dismissed_path}: {e}")
            return False
        return True

    def is_dismissed(self, name: str) -> bool:
        return name in self._dismissed

    @property
    def pending(self) -> list[str]:
        return list(self._pending)

    def candidates(self, present: Iterable[str] = ()) -> list[str]:
        """Names a prompt button may name: asked, held, or present now."""
        return list(dict.fromkeys([*self._asked, *self._pending, *present]))

    def _wants_prompt(self, name: str) -> bool:
        return (
            self.enabled
            and validate_container_name(name)
            and not self._control.is_watched(name)
            and name not in self._ignored
            and name not in self._dismissed
        )

    # -- events --------------------------------------------------------------

    async def on_new_container(self, name: str) -> bool:
        """A create or first start of a name the event monitor had not seen.

        Returns False only when a prompt was owed and Telegram did not take
        it; the name is then held for retry_pending().
        """
        if not name or name in self._seen or name in self._pending:
            return True
        _bounded_add(self._seen, name, NEW_CONTAINER_SEEN_MAX)
        if not self._wants_prompt(name):
            return True
        if not await self._still_wanted(name):
            return True
        return await self._ask(name)

    async def _still_wanted(self, name: str) -> bool:
        """Skip throwaway containers: run with --rm, or gone already.

        A one-shot `docker run --rm` (a backup job, a CI step) is new every
        time and asking about it is noise. An inspect that fails for another
        reason asks anyway: a missed question costs more than a spare one.
        """
        if self._docker is None:
            return True
        try:
            container = await asyncio.to_thread(self._docker.containers.get, name)
        except docker.errors.NotFound:
            logger.info(f"New container {name} is already gone; not asking about its logs")
            return False
        except Exception as e:
            logger.warning(f"Could not inspect new container {name} ({e}); asking anyway")
            return True
        attrs = getattr(container, "attrs", None)
        host_config = attrs.get("HostConfig") if isinstance(attrs, dict) else None
        if isinstance(host_config, dict) and host_config.get("AutoRemove") is True:
            logger.info(f"New container {name} runs with --rm; not asking about its logs")
            return False
        return True

    def _prompt(self, name: str) -> tuple[str, InlineKeyboardMarkup]:
        text = (
            f"🆕 New container {bold_markdown(name)}. Watch its logs?\n"
            "_I'll alert you when an error shows up in them. "
            "You can change this any time in /manage → Features._"
        )
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="👀 Watch logs", callback_data=fit_callback(ADD_PREFIX, name)),
            InlineKeyboardButton(text="Not now", callback_data=fit_callback(SKIP_PREFIX, name)),
        ]])
        return text, keyboard

    async def _ask(self, name: str) -> bool:
        """Send the prompt; record it as asked only once a chat received it."""
        text, keyboard = self._prompt(name)
        delivered = False
        for chat_id in self._chat_id_store.get_all_chat_ids():
            try:
                await send_with_retry(
                    self._bot.send_message,
                    chat_id=chat_id, text=text, parse_mode="Markdown", reply_markup=keyboard,
                    # A question, not a problem: a compose stack of twelve
                    # rang the phone twelve times.
                    loudness=Loudness.SILENT,
                )
                delivered = True
            except Exception as e:
                logger.error(f"Failed to send new-container prompt for {name} to {chat_id}: {e}")
        if delivered:
            self._pending.pop(name, None)
            _bounded_add(self._asked, name, NEW_CONTAINER_SEEN_MAX)
            logger.info(f"Asked whether to watch logs for new container {name}")
            return True
        dropped = _bounded_add(self._pending, name, NEW_CONTAINER_PENDING_MAX)
        if dropped is not None:
            logger.error(f"Dropped new-container prompt for {dropped}: too many pending")
        logger.warning(f"New-container prompt for {name} not delivered; will retry")
        return False

    async def retry_pending(self) -> bool:
        """Reconcile hook: resend held prompts, stopping at the first failure."""
        if not self._pending or not self._chat_id_store.get_all_chat_ids():
            # No chat yet (/start never sent): nothing failed, keep them.
            return True
        for name in list(self._pending):
            if not self._wants_prompt(name):
                # Watched, dismissed or switched off since: no longer a question.
                self._pending.pop(name, None)
                continue
            if not await self._ask(name):
                return False
        return True

    # -- answers -------------------------------------------------------------

    def accept(self, name: str) -> tuple[bool, bool]:
        """The Watch logs button was tapped. Returns (added, saved)."""
        self._pending.pop(name, None)
        return self._control.add(name)

    def dismiss(self, name: str) -> bool:
        """The Not now button was tapped. Returns True once the answer is on disk."""
        self._pending.pop(name, None)
        dropped = _bounded_add(self._dismissed, name, NEW_CONTAINER_DISMISSED_MAX)
        if dropped is not None:
            logger.info(f"Forgot the oldest log-watch dismissal ({dropped}) to stay under the limit")
        return self._save_dismissed()

    def is_ignored(self, name: str) -> bool:
        return name in self._ignored
