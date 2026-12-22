"""Manage command for ignores and mutes."""

import logging
from typing import Callable, Awaitable, Iterable, TYPE_CHECKING

from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton

from src.constants import (
    NOTIFICATION_IMPORTANCE_LEVELS,
    UNRAID_NOTIFICATION_MIN_IMPORTANCE,
)
from src.utils.formatting import (
    escape_markdown, fit_callback, format_mute_expiry, keyed_callback, resolve_cut_name,
    resolve_keyed_name, safe_edit,
)
from src.utils.sanitize import redact_secrets
from src.bot.alert_callbacks import PANEL_SUFFIX, _UNRAID_METRICS
from src.bot.commands import status_summary_view
from src.bot.resources_command import format_resources_summary
from src.bot.unraid_commands import (
    format_disks, format_server_brief, format_server_detailed, rearm_unmuted,
)

from src.alerts.base_mute_manager import save_note_of
from src.alerts.ignore_manager import ignore_key
from src.alerts.severity import bold_markdown

if TYPE_CHECKING:
    from src.alerts.ignore_manager import IgnoreManager
    from src.alerts.mute_manager import MuteManager
    from src.alerts.server_mute_manager import ServerMuteManager
    from src.state import ContainerStateManager
    from src.monitors.resource_monitor import ResourceMonitor
    from src.unraid.monitors.system_monitor import UnraidSystemMonitor
    from src.config import (
        AutoHealConfig,
        ImageUpdatesConfig,
        MemoryConfig,
        NutConfig,
        UnraidConfig,
    )
    from src.monitors.image_update_monitor import ImageUpdateMonitor
    from src.nut.monitor import UpsMonitor
    from src.services.log_watch_control import LogWatchControl, NewContainerPrompter
    from src.unraid.monitors.array_monitor import ArrayMonitor

logger = logging.getLogger(__name__)


def _build_manage_keyboard(show_thresholds: bool = False) -> InlineKeyboardMarkup:
    """Build the main /manage dashboard keyboard.

    *show_thresholds* adds the Thresholds panel, for when at least one
    threshold picker is registered.
    """
    last_row = [InlineKeyboardButton(text="⚙️ Features", callback_data="manage:features")]
    if show_thresholds:
        last_row.append(InlineKeyboardButton(text="🎚️ Thresholds", callback_data="manage:thresholds"))
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📊 Status", callback_data="manage:status"),
                InlineKeyboardButton(text="📈 Resources", callback_data="manage:resources"),
            ],
            [
                InlineKeyboardButton(text="🖥️ Server", callback_data="manage:server"),
                InlineKeyboardButton(text="💾 Disks", callback_data="manage:disks"),
            ],
            [
                InlineKeyboardButton(text="📝 Manage Ignores", callback_data="manage:ignores"),
                InlineKeyboardButton(text="🔕 Manage Mutes", callback_data="manage:mutes"),
            ],
            last_row,
        ]
    )


def _back_button() -> list[InlineKeyboardButton]:
    """Return a row with a Back button pointing to manage dashboard."""
    return [InlineKeyboardButton(text="⬅️ Back", callback_data="manage:back")]


def _back_only() -> InlineKeyboardMarkup:
    """A lone Back button, for a panel that has nothing else to offer.

    Editing without reply_markup drops the dashboard's keyboard, so an empty
    list used to leave the user on a message with no way back.
    """
    return InlineKeyboardMarkup(inline_keyboard=[_back_button()])


def _panel_keyboard(section: str) -> InlineKeyboardMarkup:
    """Return the Refresh + Back row for a read-only /manage panel.

    Editing a message without reply_markup makes Telegram drop the keyboard
    entirely, which turns a panel into a dead end -- every leaf panel needs one.
    """
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🔄 Refresh", callback_data=f"manage:{section}"),
        *_back_button(),
    ]])


def manage_command(
    system_monitor: "UnraidSystemMonitor | None" = None,
    show_thresholds: bool = False,
) -> Callable[[Message], Awaitable[None]]:
    """Factory for /manage command handler."""

    async def handler(message: Message) -> None:
        # Get brief server status if available
        server_info = ""
        if system_monitor:
            brief = await format_server_brief(system_monitor)
            if brief:
                server_info = brief + "\n\n"

        keyboard = _build_manage_keyboard(show_thresholds)

        await message.answer(
            f"{server_info}What would you like to do?",
            reply_markup=keyboard,
            parse_mode="Markdown",
        )

    return handler


def manage_back_callback(
    system_monitor: "UnraidSystemMonitor | None" = None,
    show_thresholds: bool = False,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for manage back button callback; re-renders the dashboard."""

    async def handler(callback: CallbackQuery) -> None:
        await callback.answer()

        # Get brief server status if available
        server_info = ""
        if system_monitor:
            brief = await format_server_brief(system_monitor)
            if brief:
                server_info = brief + "\n\n"

        keyboard = _build_manage_keyboard(show_thresholds)

        if callback.message:
            await safe_edit(
                callback.message,
                f"{server_info}What would you like to do?",
                reply_markup=keyboard,
            )

    return handler


def manage_status_callback(
    state: "ContainerStateManager",
    drill_down: bool = False,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for status button callback.

    *drill_down* adds the /status details buttons above Refresh and Back.
    """

    async def handler(callback: CallbackQuery) -> None:
        await callback.answer()

        summary, rows = status_summary_view(state, drill_down)
        rows += _panel_keyboard("status").inline_keyboard
        if callback.message:
            await safe_edit(callback.message, summary, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))

    return handler


def manage_resources_callback(
    resource_monitor: "ResourceMonitor | None",
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for resources button callback."""

    async def handler(callback: CallbackQuery) -> None:
        await callback.answer()

        keyboard = _panel_keyboard("resources")
        if not resource_monitor:
            if callback.message:
                await safe_edit(callback.message, "Resource monitoring not enabled.", reply_markup=keyboard)
            return

        summary = await format_resources_summary(resource_monitor)
        if summary:
            if callback.message:
                await safe_edit(callback.message, summary, reply_markup=keyboard)
        else:
            if callback.message:
                await safe_edit(callback.message, "📊 No running containers found", reply_markup=keyboard)

    return handler


def manage_server_callback(
    system_monitor: "UnraidSystemMonitor | None",
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for server button callback (shows detailed info)."""

    async def handler(callback: CallbackQuery) -> None:
        await callback.answer()

        keyboard = _panel_keyboard("server")
        if not system_monitor:
            if callback.message:
                await safe_edit(callback.message, "🖥️ Unraid monitoring not configured.", reply_markup=keyboard)
            return

        response = await format_server_detailed(system_monitor)
        if response:
            if callback.message:
                await safe_edit(callback.message, response, reply_markup=keyboard)
        else:
            if callback.message:
                await safe_edit(callback.message, "🖥️ Unraid server unavailable.", reply_markup=keyboard)

    return handler


def manage_disks_callback(
    system_monitor: "UnraidSystemMonitor | None",
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for disks button callback."""

    async def handler(callback: CallbackQuery) -> None:
        await callback.answer()

        keyboard = _panel_keyboard("disks")
        if not system_monitor:
            if callback.message:
                await safe_edit(callback.message, "💾 Unraid monitoring not configured.", reply_markup=keyboard)
            return

        response = await format_disks(system_monitor)
        if response:
            if callback.message:
                await safe_edit(callback.message, response, reply_markup=keyboard)
        else:
            if callback.message:
                await safe_edit(callback.message, "💾 Disk status unavailable.", reply_markup=keyboard)

    return handler


def manage_ignores_callback(
    ignore_manager: "IgnoreManager",
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for manage ignores button callback."""

    async def handler(callback: CallbackQuery) -> None:
        containers = ignore_manager.get_containers_with_runtime_ignores()

        if not containers:
            await callback.answer("No runtime ignores to manage")
            if callback.message:
                await safe_edit(
                    callback.message,
                    "No runtime ignores configured.\n\n"
                    "Use the 🔇 Ignore Similar button on alerts or /ignore to add some.",
                    reply_markup=_back_only(),
                )
            return

        # Build buttons for each container
        buttons = []
        for container in sorted(containers):
            count = len(ignore_manager.get_runtime_ignores(container))
            buttons.append([
                InlineKeyboardButton(
                    text=f"{container} ({count})",
                    callback_data=fit_callback("manage:ignores:", container),
                )
            ])

        # Add back button
        buttons.append(_back_button())

        keyboard = InlineKeyboardMarkup(inline_keyboard=buttons)

        await callback.answer()
        if callback.message:
            await safe_edit(
                callback.message,
                "Select a container to manage ignores:",
                reply_markup=keyboard,
            )

    return handler


def _build_ignore_detail_keyboard(
    container: str,
    ignores: list[tuple[int, str, str | None]],
) -> tuple[str, InlineKeyboardMarkup]:
    """Build text and keyboard for ignore detail view with delete buttons."""
    lines = [f"📝 {bold_markdown(f'Ignores for {container}:')}\n"]
    buttons = []

    for i, (actual_index, pattern, explanation) in enumerate(ignores, 1):
        # A pattern is a copy of a log line, so it can hold the credential the
        # line printed. Redact before cutting; the key stays on the raw
        # pattern, which is what remove_runtime_ignore_by_key() matches.
        shown = redact_secrets(pattern)
        display = shown[:60] + "..." if len(shown) > 60 else shown
        lines.append(f"`{i}.` {escape_markdown(display)}")
        if explanation:
            # Plain, not italic: V1 reads no escapes inside an entity, so an
            # underscore in the text would break the whole panel.
            lines.append(f"    {escape_markdown(redact_secrets(explanation))}")
        buttons.append([
            InlineKeyboardButton(
                text=f"❌ {i}. {display[:30]}",
                callback_data=fit_callback("mdi:", container, f":{ignore_key(pattern)}"),
            )
        ])

    buttons.append(_back_button())
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons)


def manage_ignores_container_callback(
    ignore_manager: "IgnoreManager",
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for container selection in ignore management."""

    async def handler(callback: CallbackQuery) -> None:
        data = callback.data or ""
        # Split with limit of 3 to handle container names containing colons
        parts = data.split(":", 2)
        if len(parts) < 3:
            await callback.answer("Invalid callback data")
            return

        container = resolve_cut_name(parts[2], ignore_manager.get_containers_with_runtime_ignores())
        if container is None:
            await callback.answer("No ignores found")
            return

        ignores = ignore_manager.get_runtime_ignores(container)

        if not ignores:
            await callback.answer("No ignores found")
            if callback.message:
                await safe_edit(
                    callback.message,
                    f"No runtime ignores for {escape_markdown(container)}.",
                    reply_markup=_back_only(),
                )
            return

        text, keyboard = _build_ignore_detail_keyboard(container, ignores)

        await callback.answer()
        if callback.message:
            await safe_edit(callback.message, text, reply_markup=keyboard)

    return handler


def manage_delete_ignore_callback(
    ignore_manager: "IgnoreManager",
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for delete ignore button callback (mdi:{container}:{key}).

    The key is ``ignore_key(pattern)``, so a button on a stale list deletes the
    pattern it shows or nothing, never whatever slid into its old position.
    """

    async def handler(callback: CallbackQuery) -> None:
        data = callback.data or ""
        # rsplit: container names may contain colons
        prefix, _, key = data.rpartition(":")
        if not prefix.startswith("mdi:") or not key:
            await callback.answer("Invalid callback data")
            return
        container = resolve_cut_name(prefix[4:], ignore_manager.get_containers_with_runtime_ignores())

        if container is not None and ignore_manager.remove_runtime_ignore_by_key(container, key):
            await callback.answer("Ignore removed")

            # Re-render the ignore list for this container
            ignores = ignore_manager.get_runtime_ignores(container)

            if callback.message:
                if not ignores:
                    await safe_edit(
                        callback.message,
                        f"All ignores cleared for {escape_markdown(container)}.",
                        reply_markup=_back_only(),
                    )
                else:
                    text, keyboard = _build_ignore_detail_keyboard(container, ignores)
                    await safe_edit(callback.message, text, reply_markup=keyboard)
        else:
            await callback.answer("That ignore is already gone. Reopen /manage for the current list.")

    return handler


# The system, array and UPS mute categories, as the Mutes panel names them.
_CATEGORY_LABELS = {"server": "System alerts", "array": "Array alerts", "ups": "UPS alerts"}
# The same categories mid-sentence ("Unmuted UPS alerts"). Lowercasing the
# panel labels turned UPS into "ups".
_CATEGORY_NAMES = {"server": "system alerts", "array": "array alerts", "ups": "UPS alerts"}


def _build_mutes_keyboard(
    mutes: list[tuple[str, str, str]],
) -> tuple[str, InlineKeyboardMarkup]:
    """Build text and keyboard for mutes view with delete buttons."""
    lines = ["🔕 *Active Mutes:*\n"]
    buttons = []

    for i, (mute_type, key, display) in enumerate(mutes, 1):
        lines.append(f"`{i}.` {display}")
        buttons.append([
            InlineKeyboardButton(
                text=f"❌ {display[:40]}",
                callback_data=keyed_callback(f"mdm:{mute_type}:", key),
            )
        ])

    buttons.append(_back_button())
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons)


def _collect_mutes(
    mute_manager: "MuteManager",
    server_mute_manager: "ServerMuteManager | None",
    array_mute_manager: "ServerMuteManager | None",
) -> list[tuple[str, str, str]]:
    """Collect all active mutes as (type, key, display) tuples."""
    mutes: list[tuple[str, str, str]] = []

    # Container mutes
    for container, expiry in mute_manager.get_active_mutes():
        mutes.append(("container", container, f"{container} - {format_mute_expiry(expiry)}"))

    # Server, array and UPS mutes share one store; list each category so
    # each can be cleared on its own.
    store = server_mute_manager or array_mute_manager
    if store:
        for category, expiry in store.get_active_mutes():
            if category in _CATEGORY_LABELS:
                mutes.append(
                    (category, category, f"{_CATEGORY_LABELS[category]} - {format_mute_expiry(expiry)}")
                )

    return mutes


def manage_mutes_callback(
    mute_manager: "MuteManager",
    server_mute_manager: "ServerMuteManager | None",
    array_mute_manager: "ServerMuteManager | None",
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for manage mutes button callback."""

    async def handler(callback: CallbackQuery) -> None:
        mutes = _collect_mutes(mute_manager, server_mute_manager, array_mute_manager)

        if not mutes:
            await callback.answer("No active mutes")
            if callback.message:
                await safe_edit(callback.message, "No active mutes to manage.", reply_markup=_back_only())
            return

        text, keyboard = _build_mutes_keyboard(mutes)

        await callback.answer()
        if callback.message:
            await safe_edit(callback.message, text, reply_markup=keyboard)

    return handler


def _lift_mute(
    mute_type: str,
    key: str,
    mute_manager: "MuteManager",
    server_mute_manager: "ServerMuteManager | None",
    array_mute_manager: "ServerMuteManager | None",
) -> tuple[bool, str, object]:
    """Lift one mute named by an mdm:/mdu: button. Returns (lifted, label, owner).

    A container key is the name, or its ``keyed_callback()`` key when the name
    is too long for the button; it resolves against the active container
    mutes only, so a stale button whose container is no longer muted lifts
    nothing. "server" is the system category alone, never the /mute_server
    everything switch. The label is the container name, or the category's
    mid-sentence name, for the reply ("" when the button names no container
    it can show); owner is the store, for its save note.
    """
    store = server_mute_manager or array_mute_manager
    if mute_type == "container":
        container = resolve_keyed_name(key, [name for name, _ in mute_manager.get_active_mutes()])
        if container is None:
            # A key or a cut name from an older button is no name to show.
            shown = "" if key.startswith("#") or key.endswith("…") else key
            return False, shown, mute_manager
        return mute_manager.remove_mute(container), container, mute_manager
    label = _CATEGORY_NAMES.get(mute_type, "")
    if mute_type == "server" and server_mute_manager:
        return server_mute_manager.unmute_system(), label, server_mute_manager
    if mute_type == "array" and store is not None:
        return store.unmute_array(), label, store
    if mute_type == "ups" and server_mute_manager:
        return server_mute_manager.unmute_ups(), label, server_mute_manager
    return False, label, None


async def _answer_unmuted(callback: CallbackQuery, label: str, owner: object) -> None:
    """Answer an unmute tap, as a popup when the change is not on disk."""
    note = save_note_of(owner).strip()
    if note:
        await callback.answer(f"Unmuted {label}. {note}", show_alert=True)
    else:
        await callback.answer(f"Unmuted {label}")


def manage_delete_mute_callback(
    mute_manager: "MuteManager",
    server_mute_manager: "ServerMuteManager | None",
    array_mute_manager: "ServerMuteManager | None",
    array_monitor: "ArrayMonitor | None" = None,
    ups_monitor: "UpsMonitor | None" = None,
    system_monitor: "UnraidSystemMonitor | None" = None,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for the /manage → Mutes delete buttons (mdm:{mute_type}:{key}).

    Lifting a system, array or UPS mute re-arms its monitor, exactly like
    /unmute_array and /unmute_server, and the panel is redrawn with what is
    left.
    """

    async def handler(callback: CallbackQuery) -> None:
        data = callback.data or ""
        # Parse mdm:{mute_type}:{key} with split(":", 2)
        parts = data.split(":", 2)
        if len(parts) < 3:
            await callback.answer("Invalid callback data")
            return

        mute_type, key = parts[1], parts[2]
        success, label, owner = _lift_mute(
            mute_type, key, mute_manager, server_mute_manager, array_mute_manager,
        )
        if not success:
            await callback.answer("That mute is already gone. Reopen /manage for the current list.")
            return

        rearm_unmuted((mute_type,), array_monitor, ups_monitor, system_monitor)
        await _answer_unmuted(callback, label, owner)

        mutes = _collect_mutes(mute_manager, server_mute_manager, array_mute_manager)
        if callback.message:
            if not mutes:
                await safe_edit(callback.message, "All mutes cleared.", reply_markup=_back_only())
            else:
                text, keyboard = _build_mutes_keyboard(mutes)
                await safe_edit(callback.message, text, reply_markup=keyboard)

    return handler


def confirmation_unmute_callback(
    mute_manager: "MuteManager",
    server_mute_manager: "ServerMuteManager | None",
    array_mute_manager: "ServerMuteManager | None",
    array_monitor: "ArrayMonitor | None" = None,
    ups_monitor: "UpsMonitor | None" = None,
    system_monitor: "UnraidSystemMonitor | None" = None,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for the 🔔 Unmute button on a mute confirmation (mdu:{mute_type}:{key}).

    Same unmute and re-arm as the /manage → Mutes button, but the
    confirmation becomes the record of the unmute. Turning it into the Mutes
    panel left no trace that this mute was lifted, and a stale tap pointed
    at /manage, where the user never was.
    """

    async def handler(callback: CallbackQuery) -> None:
        parts = (callback.data or "").split(":", 2)
        if len(parts) < 3:
            await callback.answer("Invalid callback data")
            return

        mute_type, key = parts[1], parts[2]
        success, label, owner = _lift_mute(
            mute_type, key, mute_manager, server_mute_manager, array_mute_manager,
        )
        if not success:
            if mute_type == "container" and label:
                await callback.answer(f"{label} is already unmuted.")
            elif mute_type == "container":
                await callback.answer(
                    "That container is no longer muted. /mutes lists the current mutes.",
                )
            else:
                subject = label[:1].upper() + label[1:] if label else "Those alerts"
                await callback.answer(f"{subject} are already unmuted.")
            return

        rearm_unmuted((mute_type,), array_monitor, ups_monitor, system_monitor)
        await _answer_unmuted(callback, label, owner)

        shown = bold_markdown(label) if mute_type == "container" else label
        if callback.message:
            # No reply_markup: the edit drops the Unmute button with the mute.
            await safe_edit(callback.message, f"🔔 Unmuted {shown}.{save_note_of(owner)}")

    return handler


# ---------------------------------------------------------------------------
# Thresholds panel: every alert threshold the pickers can change
# ---------------------------------------------------------------------------


# (picker prefix, metric, short button label), per group. The metric names
# are the pickers' keys in alert_callbacks._UNRAID_METRICS.
_THRESHOLD_GROUPS: dict[str, tuple[str, list[tuple[str, str, str]]]] = {
    # No CPU temp: the Unraid API reports none (client.py sets it to None),
    # so that threshold never fires and a picker for it would change nothing.
    "server": ("🖥️ *Server*", [
        ("srv_thresh", "cpu_usage", "CPU usage"),
        ("srv_thresh", "memory_usage", "Memory"),
    ]),
    "array": ("💾 *Array*", [
        ("arr_thresh", "capacity", "Array usage"),
        ("arr_thresh", "cache_usage", "Cache pool"),
        ("arr_thresh", "disk_temp", "Disk temp"),
    ]),
    "ups": ("\U0001f50c *UPS*", [
        ("ups_thresh", "battery_charge", "UPS battery"),
        ("ups_thresh", "load", "UPS load"),
    ]),
}


def build_thresholds_view(
    unraid_config: "UnraidConfig | None",
    nut_config: "NutConfig | None",
    server: bool = False,
    array: bool = False,
    ups: bool = False,
    memory_alerts: bool = True,
) -> tuple[str, InlineKeyboardMarkup]:
    """The Thresholds panel: current values, one picker button each.

    *server*, *array* and *ups* say which picker families are registered;
    a group is shown only with its pickers, so every button has a handler.
    *memory_alerts* False drops the Memory row: with memory management on
    the system monitor does not check memory, so its threshold does nothing.
    """
    sources: dict[str, object | None] = {
        "server": unraid_config if server else None,
        "array": unraid_config if array else None,
        "ups": nut_config if ups else None,
    }
    lines = ["🎚️ *Alert thresholds*"]
    rows: list[list[InlineKeyboardButton]] = []
    for group, (heading, metrics) in _THRESHOLD_GROUPS.items():
        config = sources[group]
        if config is None:
            continue
        lines += ["", heading]
        buttons = []
        for prefix, metric, short in metrics:
            if metric == "memory_usage" and not memory_alerts:
                continue
            _, unit, label, _, attr = _UNRAID_METRICS[metric]
            value = int(getattr(config, attr))
            when = "alerts below" if metric == "battery_charge" else "alerts above"
            lines.append(f"{label} · {when} {value}{unit}")
            buttons.append(InlineKeyboardButton(
                text=f"{short} · {value}{unit}",
                callback_data=f"{prefix}:{metric}:{value}:{PANEL_SUFFIX}",
            ))
        rows += [buttons[i:i + 2] for i in range(0, len(buttons), 2)]

    if not rows:
        lines += [
            "",
            "Nothing to set yet. Unraid thresholds show here while Unraid "
            "monitoring is on, and UPS thresholds once a NUT server has answered.",
        ]
    else:
        lines += [
            "",
            "_Tap one to change it. Alerts use the new value from their next check. "
            "Container CPU and memory limits are set from a resource alert's Raise threshold button._",
        ]
    rows.append([
        InlineKeyboardButton(text="🔄 Refresh", callback_data="manage:thresholds"),
        *_back_button(),
    ])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def manage_thresholds_callback(
    render: Callable[[], tuple[str, InlineKeyboardMarkup]],
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for the Thresholds panel (manage:thresholds).

    *render* is build_thresholds_view bound at registration, the same one
    the panel's set buttons return to.
    """

    async def handler(callback: CallbackQuery) -> None:
        await callback.answer()
        if callback.message:
            text, keyboard = render()
            await safe_edit(callback.message, text, reply_markup=keyboard)

    return handler


# ---------------------------------------------------------------------------
# Features section: enable or configure optional monitors
# ---------------------------------------------------------------------------


class ContainerSelectionState:
    """Per-user container selections while a Features picker is open.

    One instance per picker (auto-heal, memory restart, log watching).
    Mirrors the wizard's in-memory session pattern: selections are seeded from
    the current config when the picker opens and discarded once saved.

    The seed is kept as a baseline, so Save applies only what this user
    toggled. The live list can change while a picker is open (a "Watch logs"
    answer, another chat), and replacing it with the picker's copy undid that.
    """

    def __init__(self) -> None:
        self._selections: dict[int, set[str]] = {}
        self._baselines: dict[int, set[str]] = {}

    def init(self, user_id: int, containers: list[str]) -> None:
        self._selections[user_id] = set(containers)
        self._baselines[user_id] = set(containers)

    def get(self, user_id: int) -> set[str]:
        return self._selections.setdefault(user_id, set())

    def is_open(self, user_id: int) -> bool:
        """Whether this user has a picker open (its selection was seeded)."""
        return user_id in self._selections

    def toggle(self, user_id: int, container: str) -> None:
        selection = self.get(user_id)
        if container in selection:
            selection.discard(container)
        else:
            selection.add(container)

    def merged(self, user_id: int, live: Iterable[str]) -> list[str]:
        """The live list with this user's own toggles applied, sorted.

        ``(live - removed_by_user) | added_by_user``: a name that joined the
        list from elsewhere since the picker opened stays on it.
        """
        selection = self.get(user_id)
        baseline = self._baselines.get(user_id, set())
        added, removed = selection - baseline, baseline - selection
        return sorted((set(live) - removed) | added)

    def clear(self, user_id: int) -> None:
        self._selections.pop(user_id, None)
        self._baselines.pop(user_id, None)


def _image_updates_state(image_update_monitor: "ImageUpdateMonitor | None") -> str:
    """One-word state label for image-update detection."""
    return "✅ On" if image_update_monitor is not None else "⚪ Off"


def _auto_heal_state(auto_heal_config: "AutoHealConfig | None") -> str:
    """State label for auto-heal, including opted-in container count."""
    if auto_heal_config is not None and auto_heal_config.enabled and auto_heal_config.containers:
        return f"✅ {len(auto_heal_config.containers)} container(s)"
    return "⚪ Off"


def _memory_restart_state(memory_config: "MemoryConfig | None") -> str:
    """State label for the memory restart list, including container count."""
    if memory_config is not None and memory_config.restart_containers:
        return f"✅ {len(memory_config.restart_containers)} container(s)"
    return "⚪ Off"


def _log_watch_state(log_watch: "LogWatchControl | None") -> str:
    """State label for log watching, including the watched-container count."""
    if log_watch is not None and log_watch.containers:
        return f"✅ {len(log_watch.containers)} container(s)"
    return "⚪ Off"


def _notifications_state(unraid_config: "UnraidConfig | None") -> str:
    """State label for the Unraid notification relay, including its floor."""
    if unraid_config is not None and unraid_config.notifications_enabled:
        return f"✅ On ({unraid_config.notifications_min_importance}+)"
    return "⚪ Off"


def _ups_state(nut_config: "NutConfig | None", ups_monitor: "UpsMonitor | None") -> str:
    """State label for UPS monitoring, saying plainly when it cannot see a UPS."""
    if nut_config is None or not nut_config.enabled:
        return "⚪ Off"
    if ups_monitor is None:
        return "⚪ On, no NUT host set"
    if ups_monitor.is_available:
        return "✅ On"
    return "⚠️ On, server unreachable"


def _build_features_view(
    image_update_monitor: "ImageUpdateMonitor | None",
    auto_heal_config: "AutoHealConfig | None",
    memory_config: "MemoryConfig | None" = None,
    unraid_config: "UnraidConfig | None" = None,
    nut_config: "NutConfig | None" = None,
    ups_monitor: "UpsMonitor | None" = None,
    log_watch: "LogWatchControl | None" = None,
) -> tuple[str, InlineKeyboardMarkup]:
    """Build the Features panel text and keyboard."""
    image_on = image_update_monitor is not None
    text = "⚙️ *Optional Features*\n\n"
    if log_watch is not None:
        text += (
            f"👀 *Log watching* · {_log_watch_state(log_watch)}\n"
            "_Reads the logs of the containers you pick and alerts when an "
            "error line shows up. Changes apply at once._\n\n"
        )
    text += (
        f"🔄 *Image updates* · {_image_updates_state(image_update_monitor)}\n"
        "_Daily check for newer versions of your container images. You'll get a "
        "digest listing what's outdated, each with a one-tap pull button._\n\n"
        f"🩹 *Auto-heal* · {_auto_heal_state(auto_heal_config)}\n"
        "_Automatically restarts a container when it reports an unhealthy "
        "healthcheck. Opt in per-container; a storm guard stops restart loops._"
    )

    if memory_config is not None:
        text += (
            f"\n\n🧠 *Memory restart list* · {_memory_restart_state(memory_config)}\n"
            "_Containers offered a one-tap Restart button on memory pressure "
            "alerts, for services that grab memory and only give it back "
            "after a bounce._"
        )
        if not memory_config.enabled:
            text += "\n_(Memory management is disabled in config, so no alerts will fire.)_"

    if unraid_config is not None and unraid_config.enabled:
        text += (
            f"\n\n🔔 *Unraid notifications* · {_notifications_state(unraid_config)}\n"
            "_Forwards Unraid's own notification feed (SMART, disk errors, "
            "share full, parity results). Raise the level if it gets chatty._"
        )

    if nut_config is not None:
        text += (
            f"\n\n\U0001f50c *UPS monitoring* · {_ups_state(nut_config, ups_monitor)}\n"
            "_Reads your UPS from a NUT server and alerts on mains loss, low "
            "battery and overload. On by default; it stays quiet if there is no "
            "NUT server to talk to._"
        )

    if image_on:
        image_button = InlineKeyboardButton(
            text="⚪ Disable image updates", callback_data="feat:img:off",
        )
    else:
        image_button = InlineKeyboardButton(
            text="✅ Enable image updates", callback_data="feat:img:on",
        )

    rows: list[list[InlineKeyboardButton]] = []
    if log_watch is not None:
        rows.append([InlineKeyboardButton(text="👀 Configure log watching", callback_data="feat:logs")])
    rows += [
        [image_button],
        [InlineKeyboardButton(text="🩹 Configure auto-heal", callback_data="feat:heal")],
    ]
    if memory_config is not None:
        rows.append([InlineKeyboardButton(
            text="🧠 Configure memory restarts", callback_data="feat:memres",
        )])
    if unraid_config is not None and unraid_config.enabled:
        if unraid_config.notifications_enabled:
            rows.append([
                InlineKeyboardButton(
                    text="⚪ Disable notifications", callback_data="feat:notif:off",
                ),
                InlineKeyboardButton(
                    text=f"🔔 {unraid_config.notifications_min_importance}+",
                    callback_data="feat:notif:level",
                ),
            ])
        else:
            rows.append([InlineKeyboardButton(
                text="🔔 Enable Unraid notifications", callback_data="feat:notif:on",
            )])
    if nut_config is not None:
        if nut_config.enabled:
            rows.append([InlineKeyboardButton(
                text="⚪ Disable UPS monitoring", callback_data="feat:ups:off",
            )])
        else:
            rows.append([InlineKeyboardButton(
                text="\U0001f50c Enable UPS monitoring", callback_data="feat:ups:on",
            )])
    rows.append(_back_button())
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def manage_features_callback(
    image_update_monitor: "ImageUpdateMonitor | None" = None,
    auto_heal_config: "AutoHealConfig | None" = None,
    memory_config: "MemoryConfig | None" = None,
    unraid_config: "UnraidConfig | None" = None,
    nut_config: "NutConfig | None" = None,
    ups_monitor: "UpsMonitor | None" = None,
    log_watch: "LogWatchControl | None" = None,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for the Features panel (manage:features)."""

    async def handler(callback: CallbackQuery) -> None:
        await callback.answer()
        if callback.message:
            text, keyboard = _build_features_view(
                image_update_monitor, auto_heal_config, memory_config, unraid_config,
                nut_config, ups_monitor, log_watch,
            )
            await safe_edit(callback.message, text, reply_markup=keyboard)

    return handler


def _toggle_is_on(callback: CallbackQuery) -> bool:
    """True for a feat:<name>:on button, False for :off."""
    return (callback.data or "").rsplit(":", 1)[-1] == "on"


async def _restart_to_apply(
    callback: CallbackQuery,
    enable: bool,
    label: str,
    restart_cb: Callable[[], Awaitable[None]] | None,
    in_sentence: str | None = None,
) -> None:
    """Finish a Features toggle whose monitor is only built at startup.

    Restarts the bot when it can; otherwise says a restart is needed.
    in_sentence is the label as it reads mid-sentence, when that differs.
    """
    await callback.answer()
    if restart_cb is not None:
        if callback.message:
            verb = "Enabling" if enable else "Disabling"
            await safe_edit(
                callback.message,
                f"♻️ {verb} {in_sentence or label}. Restarting to apply…",
            )
        await restart_cb()
    elif callback.message:
        word = "enabled" if enable else "disabled"
        await safe_edit(callback.message, f"{label} {word}. Restart the bot to apply.")


def feat_notifications_callback(
    unraid_config: "UnraidConfig | None",
    image_update_monitor: "ImageUpdateMonitor | None" = None,
    auto_heal_config: "AutoHealConfig | None" = None,
    memory_config: "MemoryConfig | None" = None,
    restart_cb: Callable[[], Awaitable[None]] | None = None,
    nut_config: "NutConfig | None" = None,
    ups_monitor: "UpsMonitor | None" = None,
    log_watch: "LogWatchControl | None" = None,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for the notification relay buttons (feat:notif:on|off|level).

    Enabling or disabling needs a restart -- the monitor is only constructed at
    startup. Cycling the importance floor applies live, because the running
    monitor reads it off this same config object on every poll.
    """

    async def handler(callback: CallbackQuery) -> None:
        action = (callback.data or "").rsplit(":", 1)[-1]
        if unraid_config is None:
            await callback.answer("Unraid monitoring is not configured")
            return

        if action == "level":
            levels = list(NOTIFICATION_IMPORTANCE_LEVELS)
            try:
                current = levels.index(unraid_config.notifications_min_importance)
            except ValueError:
                current = levels.index(UNRAID_NOTIFICATION_MIN_IMPORTANCE)
            new_level = levels[(current + 1) % len(levels)]
            unraid_config.set_notifications_min_importance(new_level)
            await callback.answer(f"Now relaying {new_level} and above")
            if callback.message:
                text, keyboard = _build_features_view(
                    image_update_monitor, auto_heal_config, memory_config, unraid_config,
                    nut_config, ups_monitor, log_watch,
                )
                await safe_edit(callback.message, text, reply_markup=keyboard)
            return

        enable = action == "on"
        unraid_config.set_notifications_enabled(enable)
        await _restart_to_apply(callback, enable, "Unraid notifications", restart_cb)

    return handler


def feat_image_toggle_callback(
    image_updates_config: "ImageUpdatesConfig | None",
    restart_cb: Callable[[], Awaitable[None]] | None = None,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for the image-update enable/disable button (feat:img:on|off).

    The image-update monitor is only constructed at startup, so the change is
    persisted and the bot restarts to apply it.
    """

    async def handler(callback: CallbackQuery) -> None:
        enable = _toggle_is_on(callback)
        if image_updates_config is not None:
            image_updates_config.set_enabled(enable)
        await _restart_to_apply(callback, enable, "Image updates", restart_cb, "image updates")

    return handler


def _picker_candidates(
    state: "ContainerStateManager",
    protected_containers: list[str] | None,
) -> list[str]:
    """Controllable container names eligible for a Features picker, sorted."""
    protected = set(protected_containers or [])
    names = {c.name for c in state.get_all() if c.name and c.name not in protected}
    return sorted(names)


def _build_container_picker(
    intro: str,
    candidates: list[str],
    selected: set[str],
    toggle_prefix: str,
    save_data: str,
    missing: set[str] | None = None,
    empty_text: str = "_No controllable containers found._",
) -> tuple[str, InlineKeyboardMarkup]:
    """Build a container toggle-picker: one row per candidate plus Save/Back.

    Names in *missing* are listed but marked: still in the config, with no
    such container on the host.
    """
    text = intro
    buttons: list[list[InlineKeyboardButton]] = []
    if not candidates:
        text += f"\n\n{empty_text}"
    for name in candidates:
        mark = "✅" if name in selected else "❌"
        label = f"{mark} {name}" + (" (not found)" if missing and name in missing else "")
        buttons.append([
            InlineKeyboardButton(text=label, callback_data=fit_callback(f"{toggle_prefix}:", name))
        ])

    buttons.append([
        InlineKeyboardButton(text="💾 Save", callback_data=save_data),
        InlineKeyboardButton(text="⬅️ Back", callback_data="manage:features"),
    ])
    return text, InlineKeyboardMarkup(inline_keyboard=buttons)


def _build_heal_picker(
    candidates: list[str],
    selected: set[str],
) -> tuple[str, InlineKeyboardMarkup]:
    """Build the auto-heal container picker text and toggle keyboard."""
    return _build_container_picker(
        "🩹 *Auto-heal containers*\n\n"
        "Tap to choose which containers get auto-restarted when they report an "
        "unhealthy healthcheck. Protected containers are excluded.",
        candidates, selected, "fh_tog", "fh_save",
    )


def _build_memres_picker(
    candidates: list[str],
    selected: set[str],
) -> tuple[str, InlineKeyboardMarkup]:
    """Build the memory-restart container picker text and toggle keyboard."""
    return _build_container_picker(
        "🧠 *Memory restart list*\n\n"
        "Tap to choose which containers get a one-tap Restart button on memory "
        "pressure alerts. Restarting is gentler than stopping, and suits "
        "services that hog memory but recover after a bounce. Protected "
        "containers are excluded.",
        candidates, selected, "mr_tog", "mr_save",
    )


def _open_picker(
    state: "ContainerStateManager",
    selection_state: ContainerSelectionState,
    protected_containers: list[str] | None,
    build_picker: Callable[[list[str], set[str]], tuple[str, InlineKeyboardMarkup]],
    current: Callable[[], list[str]],
    candidates_fn: Callable[[], list[str]] | None = None,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Shared open handler for the Features container pickers.

    candidates_fn replaces the default list (controllable containers only).
    """

    async def handler(callback: CallbackQuery) -> None:
        user_id = callback.from_user.id if callback.from_user else 0
        selection_state.init(user_id, current())

        candidates = (
            candidates_fn() if candidates_fn is not None
            else _picker_candidates(state, protected_containers)
        )
        text, keyboard = build_picker(candidates, selection_state.get(user_id))

        await callback.answer()
        if callback.message:
            await safe_edit(callback.message, text, reply_markup=keyboard)

    return handler


def _save_picker(
    selection_state: ContainerSelectionState,
    apply: Callable[[list[str]], list[str]],
    label: str,
    off_word: str,
    render_features: Callable[[], tuple[str, InlineKeyboardMarkup]],
    live: Callable[[], list[str]],
    require_open: bool = False,
    note: Callable[[], str] | None = None,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Shared Save handler for the Features container pickers.

    apply persists the selection and returns what was actually saved. Every
    list applies live: the running service shares the config object. live
    reads the list as it is now, which the user's toggles are applied to.

    With require_open, a Save from a picker this run never opened (an old
    message, tapped after a restart) is refused: its selection is empty,
    and saving it would clear the whole list. note adds to the answer.
    """

    async def handler(callback: CallbackQuery) -> None:
        user_id = callback.from_user.id if callback.from_user else 0
        if require_open and not selection_state.is_open(user_id):
            await callback.answer("That list has expired. Open it again to make changes.", show_alert=True)
            if callback.message:
                text, keyboard = render_features()
                await safe_edit(callback.message, text, reply_markup=keyboard)
            return
        selected = selection_state.merged(user_id, live())
        saved = apply(selected)
        selection_state.clear(user_id)

        count = len(saved)
        answer = f"{label} {'on for ' + str(count) + ' container(s)' if count else off_word}"
        # The setters drop names that fail validation — unreachable via the
        # picker, but if it ever happens the user should hear about it.
        dropped = len(selected) - len(saved)
        if dropped:
            answer += f" ({dropped} invalid name(s) skipped)"
        if note is not None:
            answer += note()
        await callback.answer(answer)
        if callback.message:
            text, keyboard = render_features()
            await safe_edit(callback.message, text, reply_markup=keyboard)

    return handler


def feat_heal_open_callback(
    state: "ContainerStateManager",
    auto_heal_config: "AutoHealConfig | None",
    selection_state: ContainerSelectionState,
    protected_containers: list[str] | None = None,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory that opens the auto-heal container picker (feat:heal)."""

    return _open_picker(
        state, selection_state, protected_containers, _build_heal_picker,
        lambda: list(auto_heal_config.containers) if auto_heal_config is not None else [],
    )


def _toggle_in_picker(
    state: "ContainerStateManager",
    selection_state: ContainerSelectionState,
    protected_containers: list[str] | None,
    build_picker: Callable[[list[str], set[str]], tuple[str, InlineKeyboardMarkup]],
    list_label: str,
    candidates_fn: Callable[[], list[str]] | None = None,
    current: Callable[[], list[str]] | None = None,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Shared toggle handler for the Features container pickers.

    With *current*, a toggle on a picker this run never opened starts from
    the saved list instead of an empty one.
    """

    async def handler(callback: CallbackQuery) -> None:
        data = callback.data or ""
        # split(":", 1) keeps container names that contain colons intact
        parts = data.split(":", 1)
        if len(parts) < 2 or not parts[1]:
            await callback.answer("Invalid selection")
            return
        user_id = callback.from_user.id if callback.from_user else 0

        candidates = (
            candidates_fn() if candidates_fn is not None
            else _picker_candidates(state, protected_containers)
        )
        container = resolve_cut_name(parts[1], candidates) or parts[1]
        if container not in candidates:
            # Spoofed or stale callback data — only real, non-protected
            # containers may be toggled into the list.
            logger.warning(f"Rejected {list_label} toggle for unknown container: {container[:50]!r}")
            await callback.answer("Unknown container")
            return

        if current is not None and not selection_state.is_open(user_id):
            selection_state.init(user_id, current())
        selection_state.toggle(user_id, container)
        await callback.answer()

        _, keyboard = build_picker(candidates, selection_state.get(user_id))
        if isinstance(callback.message, Message):
            try:
                await callback.message.edit_reply_markup(reply_markup=keyboard)
            except Exception as e:
                # The toggle is held either way; the user just sees the old ticks.
                logger.debug(f"Could not redraw the {list_label} picker: {e}")

    return handler


def feat_heal_toggle_callback(
    state: "ContainerStateManager",
    selection_state: ContainerSelectionState,
    protected_containers: list[str] | None = None,
    auto_heal_config: "AutoHealConfig | None" = None,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for auto-heal picker toggle buttons (fh_tog:<container>).

    A toggle on a picker from before a restart starts from the saved list,
    so the Save after it cannot wipe the names it never showed.
    """
    return _toggle_in_picker(
        state, selection_state, protected_containers, _build_heal_picker, "auto-heal",
        current=(lambda: list(auto_heal_config.containers)) if auto_heal_config is not None else None,
    )


def feat_heal_save_callback(
    auto_heal_config: "AutoHealConfig | None",
    selection_state: ContainerSelectionState,
    image_update_monitor: "ImageUpdateMonitor | None" = None,
    memory_config: "MemoryConfig | None" = None,
    unraid_config: "UnraidConfig | None" = None,
    nut_config: "NutConfig | None" = None,
    ups_monitor: "UpsMonitor | None" = None,
    log_watch: "LogWatchControl | None" = None,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for the picker Save button (fh_save).

    Auto-heal applies live: the running AutoHealer shares this config object,
    so no restart is needed.
    """

    def apply(selected: list[str]) -> list[str]:
        if auto_heal_config is None:
            return selected
        auto_heal_config.set_containers(selected)
        return list(auto_heal_config.containers)

    return _save_picker(
        selection_state, apply, "Auto-heal", "disabled",
        lambda: _build_features_view(
            image_update_monitor, auto_heal_config, memory_config, unraid_config,
            nut_config, ups_monitor, log_watch,
        ),
        live=lambda: list(auto_heal_config.containers) if auto_heal_config is not None else [],
        require_open=True,
    )


def feat_memres_open_callback(
    state: "ContainerStateManager",
    memory_config: "MemoryConfig | None",
    selection_state: ContainerSelectionState,
    protected_containers: list[str] | None = None,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory that opens the memory-restart container picker (feat:memres)."""

    return _open_picker(
        state, selection_state, protected_containers, _build_memres_picker,
        lambda: list(memory_config.restart_containers) if memory_config is not None else [],
    )


def feat_memres_toggle_callback(
    state: "ContainerStateManager",
    selection_state: ContainerSelectionState,
    protected_containers: list[str] | None = None,
    memory_config: "MemoryConfig | None" = None,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for memory-restart picker toggle buttons (mr_tog:<container>).

    Starts from the saved list on a picker from before a restart, like
    the auto-heal picker.
    """
    return _toggle_in_picker(
        state, selection_state, protected_containers, _build_memres_picker, "memory-restart",
        current=(lambda: list(memory_config.restart_containers)) if memory_config is not None else None,
    )


def feat_memres_save_callback(
    memory_config: "MemoryConfig | None",
    selection_state: ContainerSelectionState,
    image_update_monitor: "ImageUpdateMonitor | None" = None,
    auto_heal_config: "AutoHealConfig | None" = None,
    unraid_config: "UnraidConfig | None" = None,
    nut_config: "NutConfig | None" = None,
    ups_monitor: "UpsMonitor | None" = None,
    log_watch: "LogWatchControl | None" = None,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for the memory-restart picker Save button (mr_save).

    Applies live: the running MemoryMonitor shares this config object, so the
    next pressure alert offers the updated restart buttons without a bot
    restart.
    """

    def apply(selected: list[str]) -> list[str]:
        if memory_config is None:
            return selected
        memory_config.set_restart_containers(selected)
        return list(memory_config.restart_containers)

    return _save_picker(
        selection_state, apply, "Memory restarts", "off",
        lambda: _build_features_view(
            image_update_monitor, auto_heal_config, memory_config, unraid_config,
            nut_config, ups_monitor, log_watch,
        ),
        live=lambda: list(memory_config.restart_containers) if memory_config is not None else [],
        require_open=True,
    )


def feat_ups_toggle_callback(
    nut_config: "NutConfig | None",
    restart_cb: Callable[[], Awaitable[None]] | None = None,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for the UPS monitoring toggle (feat:ups:on|off).

    The monitor is only built at startup, so the setting is persisted and the
    bot restarts to apply it, exactly like the notification relay.
    """

    async def handler(callback: CallbackQuery) -> None:
        if nut_config is None:
            await callback.answer("UPS monitoring is not configured")
            return

        enable = _toggle_is_on(callback)
        nut_config.set_enabled(enable)
        await _restart_to_apply(callback, enable, "UPS monitoring", restart_cb)

    return handler


# ---------------------------------------------------------------------------
# Log watching: the Features picker and the new-container prompt buttons
# ---------------------------------------------------------------------------


def _log_watch_candidates(
    state: "ContainerStateManager", log_watch: "LogWatchControl",
) -> list[str]:
    """Every known container, protected ones included (reading logs controls
    nothing), plus watched names with no container, so they can be removed."""
    return sorted(state.get_all_names() | set(log_watch.containers))


def _build_logs_picker(
    candidates: list[str],
    selected: set[str],
    present: set[str] | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    """Build the log-watching container picker text and toggle keyboard."""
    missing = {n for n in candidates if present is not None and n not in present}
    return _build_container_picker(
        "👀 *Log watching*\n\n"
        "Tap to choose whose logs I read. An error line in a watched "
        "container's log sends you an alert. Saving applies at once, no restart.",
        candidates, selected, "lw_tog", "lw_save",
        missing=missing, empty_text="_No containers found._",
    )


def feat_logs_open_callback(
    state: "ContainerStateManager",
    log_watch: "LogWatchControl",
    selection_state: ContainerSelectionState,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory that opens the log-watching container picker (feat:logs)."""
    return _open_picker(
        state, selection_state, None,
        lambda c, s: _build_logs_picker(c, s, state.get_all_names()),
        lambda: log_watch.containers,
        candidates_fn=lambda: _log_watch_candidates(state, log_watch),
    )


def feat_logs_toggle_callback(
    state: "ContainerStateManager",
    log_watch: "LogWatchControl",
    selection_state: ContainerSelectionState,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for log-watching picker toggle buttons (lw_tog:<container>)."""
    return _toggle_in_picker(
        state, selection_state, None,
        lambda c, s: _build_logs_picker(c, s, state.get_all_names()),
        "log-watching",
        candidates_fn=lambda: _log_watch_candidates(state, log_watch),
        current=lambda: log_watch.containers,
    )


def feat_logs_save_callback(
    log_watch: "LogWatchControl",
    selection_state: ContainerSelectionState,
    image_update_monitor: "ImageUpdateMonitor | None" = None,
    auto_heal_config: "AutoHealConfig | None" = None,
    memory_config: "MemoryConfig | None" = None,
    unraid_config: "UnraidConfig | None" = None,
    nut_config: "NutConfig | None" = None,
    ups_monitor: "UpsMonitor | None" = None,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for the log-watching picker Save button (lw_save).

    Applies live: streams start for added containers and close for removed
    ones, and the list is written to config.yaml.
    """
    saved = {"ok": True}

    def apply(selected: list[str]) -> list[str]:
        saved["ok"] = log_watch.set_containers(selected)
        return log_watch.containers

    return _save_picker(
        selection_state, apply, "Log watching", "off",
        lambda: _build_features_view(
            image_update_monitor, auto_heal_config, memory_config, unraid_config,
            nut_config, ups_monitor, log_watch,
        ),
        live=lambda: log_watch.containers,
        require_open=True,
        note=lambda: "" if saved["ok"] else ". Live now, but config.yaml could not be saved",
    )


def _prompt_target(
    callback: CallbackQuery,
    prompter: "NewContainerPrompter",
    state: "ContainerStateManager",
) -> str | None:
    """The container a prompt button names, or None if it cannot be placed."""
    parts = (callback.data or "").split(":", 1)
    if len(parts) < 2 or not parts[1]:
        return None
    return resolve_cut_name(parts[1], prompter.candidates(state.get_all_names()))


def log_watch_add_callback(
    prompter: "NewContainerPrompter",
    state: "ContainerStateManager",
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for the prompt's Watch logs button (lw_add:<container>)."""

    async def handler(callback: CallbackQuery) -> None:
        name = _prompt_target(callback, prompter, state)
        if name is None:
            await callback.answer("I can't find that container any more")
            return
        if prompter.is_ignored(name):
            await callback.answer(f"{name} is on the ignored list, so I leave it alone")
            return
        added, saved = prompter.accept(name)
        await callback.answer("Watching its logs" if added else "Already watching it")
        shown = bold_markdown(name)
        if added:
            text = f"👀 Watching {shown}. I'll alert you when an error shows up in its logs."
        else:
            text = f"👀 Already watching {shown}."
        if not saved:
            text += (
                "\n\n⚠️ Live now, but I couldn't save it to config.yaml, "
                "so it stops at the next restart."
            )
        if callback.message:
            await safe_edit(callback.message, text)

    return handler


def log_watch_skip_callback(
    prompter: "NewContainerPrompter",
    state: "ContainerStateManager",
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for the prompt's Not now button (lw_skip:<container>)."""

    async def handler(callback: CallbackQuery) -> None:
        name = _prompt_target(callback, prompter, state)
        if name is None:
            await callback.answer("I can't find that container any more")
            return
        saved = prompter.dismiss(name)
        await callback.answer()
        text = (
            f"Okay, not watching {bold_markdown(name)}. I won't ask again. "
            "You can add it any time in /manage → Features."
        )
        if not saved:
            text += "\n\n⚠️ I couldn't save that answer, so I may ask about it again."
        if callback.message:
            await safe_edit(callback.message, text)

    return handler
