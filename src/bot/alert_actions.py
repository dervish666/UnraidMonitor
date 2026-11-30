"""Buttons on alerts that are not container controls.

- 💾 Disks on a disk alert: the /disks view as a new message. The /manage
  panel's ``manage:disks`` edits the message it is tapped on, which would
  overwrite the alert and its Mute buttons.
- 🩹 Auto-heal this on an unhealthy alert: adds the container to the
  auto-heal list after a confirmation, live, through the same
  ``AutoHealConfig.set_containers()`` the /manage → Features picker saves with.

``HealOffer`` is the one answer to "does this alert get the button": startup
hands the same object to the alert manager (which renders the button) and to
``register_commands`` (which registers its handlers).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Awaitable, Callable, Iterable

from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from src.alerts.severity import bold_markdown
from src.constants import HEAL_ADD_PREFIX, HEAL_NO_CALLBACK, HEAL_YES_PREFIX
from src.utils.formatting import (
    escape_markdown, fit_callback, keyed_callback, resolve_keyed_name, safe_edit, safe_reply,
    truncate_message,
)

if TYPE_CHECKING:
    from src.config import AutoHealConfig
    from src.state import ContainerStateManager
    from src.unraid.monitors.system_monitor import UnraidSystemMonitor

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 💾 Disks
# ---------------------------------------------------------------------------


def disks_view_callback(
    system_monitor: "UnraidSystemMonitor | None",
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for the Disks button on disk alerts (arr_disks)."""
    from src.bot.unraid_commands import format_disks  # local: unraid_commands imports a lot

    async def handler(callback: CallbackQuery) -> None:
        await callback.answer()
        if not isinstance(callback.message, Message):
            return
        if system_monitor is None:
            await safe_reply(callback.message, "💾 Unraid monitoring is not configured.")
            return
        response = await format_disks(system_monitor)
        await safe_reply(
            callback.message,
            truncate_message(response) if response else "💾 Disk status unavailable.",
        )

    return handler


# ---------------------------------------------------------------------------
# 🩹 Auto-heal this
# ---------------------------------------------------------------------------


class HealOffer:
    """Whether an unhealthy container is offered "Auto-heal this", and why not."""

    def __init__(self, config: "AutoHealConfig", protected: Iterable[str] | None = None) -> None:
        self.config = config
        self._protected = set(protected or [])

    def refusal(self, name: str) -> str | None:
        """Why *name* cannot be added (plain text), or None when it can."""
        if name in self._protected:
            return f"{name} is protected, so the bot never restarts it."
        if name in self.config.containers:
            return f"Auto-heal is already on for {name}."
        if not self.config.enabled and self.config.containers:
            # Adding one would set enabled again and turn the whole list on.
            return "Auto-heal is switched off in config.yaml. Turn it on from /manage → Features."
        return None

    def applies(self, name: str) -> bool:
        return self.refusal(name) is None


def _resolve(callback: CallbackQuery, prefix: str, state: "ContainerStateManager") -> str | None:
    """The container a heal_add:/heal_yes: button names, by name or ``keyed_callback()`` key.

    Never by a cut name: once the original was removed, a cut name resolved
    to the one other container sharing its prefix and enrolled that instead.
    """
    raw = (callback.data or "")[len(prefix):]
    if not raw:
        return None
    return resolve_keyed_name(raw, state.get_all_names())


# A key or cut name that matches nothing: the container was removed or
# renamed after the alert, or the button predates keys.
_GONE = "That container is gone or was renamed. Check /status."


def _is_unhealthy(state: "ContainerStateManager", name: str) -> bool:
    info = state.get(name)
    return info is not None and info.status == "running" and info.health == "unhealthy"


def heal_add_callback(
    state: "ContainerStateManager", offer: HealOffer,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for "Auto-heal this" (heal_add:<name>): asks before adding."""

    async def handler(callback: CallbackQuery) -> None:
        name = _resolve(callback, HEAL_ADD_PREFIX, state)
        if name is None:
            await callback.answer(_GONE, show_alert=True)
            return
        refusal = offer.refusal(name)
        if refusal is not None:
            await callback.answer(refusal, show_alert=True)
            return
        await callback.answer()
        if not isinstance(callback.message, Message):
            return
        config = offer.config
        text = (
            f"🩹 Auto-heal {bold_markdown(name)}?\n\n"
            f"When its health check reports unhealthy, the bot restarts it, up to "
            f"{config.max_restarts} times in {config.window_minutes} minutes, then "
            f"stops and tells you."
        )
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="✅ Confirm", callback_data=keyed_callback(HEAL_YES_PREFIX, name)),
            InlineKeyboardButton(text="❌ Cancel", callback_data=HEAL_NO_CALLBACK),
        ]])
        await safe_reply(callback.message, text, reply_markup=keyboard)

    return handler


def heal_yes_callback(
    state: "ContainerStateManager", offer: HealOffer,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for the confirm button (heal_yes:<name>): adds it, live and saved."""

    async def handler(callback: CallbackQuery) -> None:
        name = _resolve(callback, HEAL_YES_PREFIX, state)
        if name is None:
            await callback.answer(_GONE, show_alert=True)
            return
        refusal = offer.refusal(name)
        if refusal is not None:
            # Checked again: the list may have changed since the question.
            await callback.answer(refusal, show_alert=True)
            if callback.message is not None:
                await safe_edit(callback.message, escape_markdown(refusal))
            return

        config = offer.config
        saved_note = ""
        try:
            # The running AutoHealer holds this config object: live at once.
            config.set_containers([*config.containers, name])
        except Exception as e:
            # set_containers changes the live list before it writes the file.
            logger.error(f"Auto-heal for {name} applied but not saved to config.yaml: {e}")
            saved_note = "\n\n⚠️ config.yaml could not be written, so this lasts until the bot restarts."
        if name not in config.containers:
            # set_containers drops a name that fails validation.
            await callback.answer(f"Could not add {name} to auto-heal", show_alert=True)
            return
        logger.info(f"Auto-heal turned on for {name} from an unhealthy alert")
        await callback.answer(f"Auto-heal on for {name}")

        lines = [f"✅ Auto-heal on for {bold_markdown(name)}."]
        keyboard = None
        if _is_unhealthy(state, name):
            # Docker reports a health change once, and this one was already
            # alerted, so auto-heal acts from the next one.
            lines.append(
                "It acts the next time it turns unhealthy. It is unhealthy now, "
                "so restart it yourself if it needs it."
            )
            keyboard = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="🔄 Restart", callback_data=fit_callback("restart:", name)),
            ]])
        else:
            lines.append("It acts the next time it turns unhealthy.")
        lines.append("Change the list in /manage → Features.")
        if callback.message is not None:
            await safe_edit(callback.message, "\n".join(lines) + saved_note, reply_markup=keyboard)

    return handler


def heal_no_callback() -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for the cancel button (heal_no)."""

    async def handler(callback: CallbackQuery) -> None:
        await callback.answer()
        if callback.message is not None:
            await safe_edit(callback.message, "Auto-heal left as it was.")

    return handler
