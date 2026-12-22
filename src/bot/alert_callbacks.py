"""Callback handlers for alert action buttons."""

import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Callable, Awaitable, Any, Iterable, TYPE_CHECKING

from aiogram.types import CallbackQuery, Message
from aiogram.enums import ChatAction
from aiogram.exceptions import TelegramBadRequest
import docker

from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

from src.config import MemoryConfig, NutConfig, ResourceConfig, UnraidConfig
from src.constants import (
    MEMORY_THRESHOLD_STEPS,
    NUT_BATTERY_CHARGE_STEPS,
    NUT_BATTERY_CHARGE_THRESHOLD,
    NUT_LOAD_STEPS,
    NUT_LOAD_THRESHOLD,
    cpu_threshold_steps,
    UNRAID_ARRAY_USAGE_THRESHOLD,
    UNRAID_CACHE_USAGE_THRESHOLD,
    UNRAID_CPU_TEMP_THRESHOLD,
    UNRAID_CPU_USAGE_THRESHOLD,
    UNRAID_DISK_TEMP_THRESHOLD,
    UNRAID_MEMORY_USAGE_STEPS,
    UNRAID_MEMORY_USAGE_THRESHOLD,
)
from src.state import ContainerStateManager
from src.services.container_control import ContainerController
from src.bot.control_commands import build_confirmation
from src.services.diagnostic import DiagnosticService
from src.utils.formatting import (
    escape_markdown, validate_container_name, extract_alert_container, fit_callback,
    format_duration_minutes, format_bytes, keyed_callback, safe_edit, safe_reply, resolve_cut_name,
    resolve_keyed_name,
)
from src.bot.diagnose_command import diagnosis_reply
from src.utils.sanitize import display_log_tail
from src.services.docker_client import DockerClientLike
from src.alerts.base_mute_manager import save_note_of
from src.alerts.severity import bold_markdown
from src.utils.telegram_retry import markdown_to_plain

if TYPE_CHECKING:
    from src.alerts.server_mute_manager import ServerMuteManager
    from src.monitors.memory_monitor import MemoryMonitor

logger = logging.getLogger(__name__)


async def _validate_and_resolve(
    callback: CallbackQuery,
    container_name: str,
    state: ContainerStateManager | None,
    candidates: Callable[[], Iterable[str]] | None = None,
) -> str | None:
    """Shared tail of callback parsing: name-format check + optional state lookup.

    Answers the callback with the error itself; returns the resolved container
    name (or the validated raw name when *state* is None), else None. A name
    cut to fit the button resolves against *state*, else against *candidates*
    (the names that button could have been built for).
    """
    if container_name.endswith("…"):
        # Cut to fit the 64-byte button (fit_callback); resolve by prefix.
        pool = state.get_all_names() if state else (candidates() if candidates else None)
        resolved = resolve_cut_name(container_name, pool) if pool is not None else None
        if resolved is None:
            await callback.answer("Name too long for this button; use the command with the full name")
            return None
        container_name = resolved
    elif container_name.startswith("#"):
        # A keyed_callback() stand-in: it matches only the name it was made
        # from, where a cut prefix takes whichever container shares it now.
        pool = state.get_all_names() if state else (candidates() if candidates else ())
        resolved = resolve_keyed_name(container_name, pool)
        if resolved is None:
            await callback.answer("I can't find that container any more")
            return None
        container_name = resolved
    if not validate_container_name(container_name):
        logger.warning(f"Invalid container name in callback: {container_name[:50]}")
        await callback.answer("Invalid container name")
        return None
    if state is None:
        return container_name
    # Exact only: the button carries a whole name. The commands' partial match
    # here acted on "radarr-4k" when "radarr" had been removed.
    if not any(c.name == container_name for c in state.find_by_name(container_name)):
        await callback.answer(f"Container '{container_name}' not found")
        return None
    return container_name


async def _parse_container_callback(
    callback: CallbackQuery,
    state: ContainerStateManager | None = None,
    candidates: Callable[[], Iterable[str]] | None = None,
) -> str | None:
    """Parse ``prefix:container_name`` callback data.

    maxsplit=1 keeps container names containing colons intact. Answers the
    callback with the error itself; returns the (resolved) name or None.
    """
    if not callback.data:
        return None
    parts = callback.data.split(":", 1)
    if len(parts) < 2:
        await callback.answer("Invalid callback data")
        return None
    return await _validate_and_resolve(callback, parts[1], state, candidates)


async def _parse_valued_callback(
    callback: CallbackQuery,
    state: ContainerStateManager | None = None,
    default: int = 60,
    max_value: int | None = None,
) -> tuple[str, int] | None:
    """Parse ``prefix:container_name:value`` callback data.

    The value is split from the right so container names containing colons
    stay intact. A non-numeric value falls back to *default*; *max_value*
    clamps into [1, max_value]. Answers the callback with the error itself;
    returns (resolved_name, value) or None.
    """
    if not callback.data:
        return None
    parts = callback.data.rsplit(":", 1)
    if len(parts) < 2:
        await callback.answer("Invalid callback data")
        return None
    try:
        value = int(parts[1])
    except ValueError:
        value = default
    if max_value is not None:
        value = max(1, min(value, max_value))
    prefix_parts = parts[0].split(":", 1)
    if len(prefix_parts) < 2:
        await callback.answer("Invalid callback data")
        return None
    name = await _validate_and_resolve(callback, prefix_parts[1], state)
    if name is None:
        return None
    return name, value


async def _parse_metric_callback(
    callback: CallbackQuery,
    default: int | None = None,
    candidates: Callable[[], Iterable[str]] | None = None,
) -> tuple[str, str, int] | None:
    """Parse ``prefix:container_name:metric:value`` (metric: cpu|memory).

    A non-numeric value falls back to *default*, or answers "Invalid threshold
    value" when *default* is None. A name cut to fit the button resolves
    against *candidates*. Returns (name, metric, value) or None.
    """
    if not callback.data:
        return None
    parts = callback.data.rsplit(":", 2)
    if len(parts) < 3:
        await callback.answer("Invalid callback data")
        return None
    try:
        value = int(parts[2])
    except ValueError:
        if default is None:
            await callback.answer("Invalid threshold value")
            return None
        value = default
    metric = parts[1]
    if metric not in ("cpu", "memory"):
        await callback.answer("Invalid metric")
        return None
    prefix_parts = parts[0].split(":", 1)
    if len(prefix_parts) < 2:
        await callback.answer("Invalid callback data")
        return None
    name = await _validate_and_resolve(callback, prefix_parts[1], None, candidates)
    if name is None:
        return None
    return name, metric, value


async def _parse_minutes_callback(callback: CallbackQuery) -> int | None:
    """Parse ``prefix:minutes`` mute callbacks; clamps to [1, 43200] (30 days)."""
    if not callback.data:
        return None
    parts = callback.data.split(":", 1)
    if len(parts) < 2:
        await callback.answer("Invalid callback data")
        return None
    try:
        return max(1, min(int(parts[1]), 43200))
    except ValueError:
        return 60


def restart_callback(
    state: ContainerStateManager,
    controller: ContainerController,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for restart button callback handler."""

    async def handler(callback: CallbackQuery) -> None:
        actual_name = await _parse_container_callback(callback, state)
        if actual_name is None:
            return

        # Check if container is protected
        if controller.is_protected(actual_name):
            await callback.answer(f"{actual_name} is protected", show_alert=True)
            return

        await callback.answer()

        # Ask first. Alerts stay in the chat for days, and a mis-tap on an old
        # one used to restart a container outright -- while /restart has always
        # required a ✅/❌. Same confirmation, same ctrl_confirm: handler.
        info = state.get(actual_name)
        confirm_text, keyboard = build_confirmation(
            "restart", actual_name, info.status if info else "unknown"
        )
        if callback.message:
            await safe_reply(callback.message, confirm_text, reply_markup=keyboard)

    return handler


def logs_callback(
    state: ContainerStateManager,
    docker_client: DockerClientLike,
    max_lines: int = 100,
    max_chars: int = 4000,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for logs button callback handler."""

    async def handler(callback: CallbackQuery) -> None:
        # Format: logs:container_name:lines
        parsed = await _parse_valued_callback(callback, state, default=50)
        if parsed is None:
            return
        actual_name, lines = parsed

        # Cap at reasonable limit
        lines = max(1, min(lines, max_lines))

        # Acknowledge button press
        await callback.answer(f"Fetching logs for {actual_name}...")

        try:
            docker_container = await asyncio.to_thread(
                docker_client.containers.get, actual_name
            )
            log_bytes = await asyncio.to_thread(
                docker_container.logs, tail=lines, timestamps=False
            )
            log_text = log_bytes.decode("utf-8", errors="replace")

            header = f"{bold_markdown(f'Logs: {actual_name}')} (last {lines} lines)\n\n```\n"
            footer = "\n```"
            log_text = display_log_tail(
                log_text, lines, max_chars - len(header) - len(footer), cut_mark="…(truncated)\n",
            ) or "(nothing logged)"
            response = f"{header}{log_text}{footer}"

            if callback.message:
                try:
                    await callback.message.answer(response, parse_mode="Markdown")
                except TelegramBadRequest:
                    # Fall back to plain text
                    plain_response = f"Logs: {actual_name} (last {lines} lines)\n\n{log_text}"
                    await callback.message.answer(plain_response)

        except docker.errors.NotFound:
            if callback.message:
                await callback.message.answer(f"Container '{actual_name}' not found in Docker")
        except Exception as e:
            logger.error(f"Error getting logs for {actual_name}: {e}", exc_info=True)
            if callback.message:
                await callback.message.answer(
                    f"❌ Error getting logs for {actual_name}. Check bot logs for details."
                )

    return handler


def _extract_alert_context(message: Message | None) -> str:
    """What kind of alert the Diagnose button sat under, for the prompt.

    Uses the one shared alert pattern list. A private copy here missed the
    unhealthy and auto-heal alerts, so a diagnosis started from those had no
    "Triggered by" line.
    """
    if not message or not message.text:
        return ""
    return extract_alert_container(message.text)[1]


def diagnose_callback(
    state: ContainerStateManager,
    diagnostic_service: DiagnosticService | None,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for diagnose button callback handler.

    Works with or without an AI provider: without one the reply is Docker's
    facts and a redacted log tail (``diagnosis_reply``), the same as /diagnose.
    """

    async def handler(callback: CallbackQuery) -> None:
        if not diagnostic_service:
            # Only reachable from a stale button: the service is built
            # whenever the Docker handlers are.
            await callback.answer("Diagnose is unavailable until the bot can reach Docker")
            return

        actual_name = await _parse_container_callback(callback, state)
        if actual_name is None:
            return

        # Extract alert context from the parent message (the alert)
        alert_context = ""
        if isinstance(callback.message, Message):
            alert_context = _extract_alert_context(callback.message)

        ai = diagnostic_service.has_ai()
        if ai:
            await callback.answer(f"Analyzing {actual_name}...")
            if isinstance(callback.message, Message):
                if callback.message.bot:
                    await callback.message.bot.send_chat_action(chat_id=callback.message.chat.id, action=ChatAction.TYPING)
                await callback.message.answer(f"Analyzing {actual_name}...")
        else:
            await callback.answer(f"Checking {actual_name}...")

        # Gather context with alert info
        context = await diagnostic_service.gather_context(
            actual_name, lines=50, alert_context=alert_context,
        )
        if not context:
            if callback.message:
                await callback.message.answer(f"Could not get container info for '{actual_name}'")
            return

        user_id = callback.from_user.id if callback.from_user else 0
        response, keyboard = await diagnosis_reply(
            diagnostic_service, context, actual_name, user_id, ai,
        )

        if isinstance(callback.message, Message):
            await safe_reply(callback.message, response, parse_mode="HTML", reply_markup=keyboard)

    return handler


# The 🔔 Unmute button on a mute confirmation: mdu:<type>:<key>, the same
# type and key scheme as the /manage → Mutes mdm: buttons, but its handler
# edits the confirmation into "Unmuted" instead of opening the Mutes panel.
# A container's key comes from keyed_callback(): a confirmation sits in the
# chat for days, and a cut name could unmute a different long-named container.
UNMUTE_PREFIX = "mdu:"


def unmute_keyboard(callback_data: str) -> InlineKeyboardMarkup:
    """The 🔔 Unmute button on a mute confirmation (an mdu: button)."""
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🔔 Unmute", callback_data=callback_data),
    ]])


def mute_callback(
    state: ContainerStateManager,
    mute_manager: Any,
    offer_unmute: bool = False,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for mute button callback handler.

    *offer_unmute* adds an Unmute button to the confirmation. Pass it only
    where the mdu: handler is registered, or the button does nothing.
    """

    async def handler(callback: CallbackQuery) -> None:
        if not mute_manager:
            await callback.answer("Mute manager not configured")
            return

        # Format: mute:container_name:minutes
        parsed = await _parse_valued_callback(callback, state, default=60, max_value=43200)
        if parsed is None:
            return
        actual_name, minutes = parsed

        # Mute the container
        mute_manager.add_mute(actual_name, timedelta(minutes=minutes))

        # Format duration for display
        duration_str = format_duration_minutes(minutes)

        await callback.answer(f"Muted {actual_name} for {duration_str}")

        if callback.message:
            await safe_reply(
                callback.message,
                f"🔕 Muted {bold_markdown(actual_name)} for {duration_str}\n"
                f"Every alert for it is silenced, crashes included."
                f"{save_note_of(mute_manager)}",
                reply_markup=(
                    unmute_keyboard(keyed_callback(f"{UNMUTE_PREFIX}container:", actual_name))
                    if offer_unmute else None
                ),
            )

    return handler


# A memory alert's buttons act at once only while the pressure event they were
# sent for is still open and the alert is recent. An alert sits in the chat for
# days; a one-tap Stop on yesterday's alert is a mis-tap waiting to happen.
_MEMORY_ALERT_LIVE_SECONDS = 600


def _memory_alert_is_live(callback: CallbackQuery, memory_monitor: "MemoryMonitor") -> bool:
    sent = getattr(callback.message, "date", None)
    if not isinstance(sent, datetime):
        return False
    if sent.tzinfo is None:
        sent = sent.replace(tzinfo=timezone.utc)
    age = (datetime.now(timezone.utc) - sent).total_seconds()
    return age <= _MEMORY_ALERT_LIVE_SECONDS and memory_monitor.pressure_active


async def _confirm_stale_memory_action(
    callback: CallbackQuery, action: str, container_name: str,
) -> None:
    """Route a stale memory button through the same confirmation as /stop."""
    text, keyboard = build_confirmation(
        action, container_name, "not checked, because this memory alert is out of date",
    )
    await callback.answer()
    if isinstance(callback.message, Message):
        await safe_reply(callback.message, text, reply_markup=keyboard)


async def _refuse_cut_name(callback: CallbackQuery, command: str) -> bool:
    """Refuse a memory button whose name was cut to fit, and say what to use.

    Alerts sent before keyed_callback() carry such names. The prefix can match
    a different container by now, and these buttons act without asking.
    """
    if not (callback.data or "").endswith("…"):
        return False
    await callback.answer(f"This button is from an older version; use /{command} with the name")
    return True


def mem_kill_callback(
    memory_monitor: "MemoryMonitor",
    protected_containers: list[str] | None = None,
    state: ContainerStateManager | None = None,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for memory kill button callback handler.

    *state* is only the pool a cut name resolves against: the buttons name
    whichever containers used the most memory.
    """
    _protected = set(protected_containers or [])
    known = state.get_all_names if state else None

    async def handler(callback: CallbackQuery) -> None:
        # Format: mem_kill:container_name, or its keyed_callback() key.
        if await _refuse_cut_name(callback, "stop"):
            return
        container_name = await _parse_container_callback(callback, candidates=known)
        if container_name is None:
            return

        if container_name in _protected:
            await callback.answer(f"{container_name} is a protected container")
            return

        if not _memory_alert_is_live(callback, memory_monitor):
            await _confirm_stale_memory_action(callback, "stop", container_name)
            return

        await callback.answer(f"Stopping {container_name}...")

        result = await memory_monitor.kill_container(container_name)

        if callback.message:
            if result.success:
                lines = [f"⏹ Stopped {bold_markdown(container_name)} to free memory."]
                if result.freed_bytes:
                    lines.append(f"It was using ~{format_bytes(result.freed_bytes)}.")
                if result.system_percent is not None:
                    free = (
                        format_bytes(result.system_available_bytes)
                        if result.system_available_bytes is not None
                        else "?"
                    )
                    lines.append(
                        f"System memory now {result.system_percent:.0f}% ({free} free)."
                    )
                await safe_reply(callback.message, " ".join(lines))
            else:
                await callback.message.answer(
                    f"❌ Failed to stop {container_name}. It may already be stopped."
                )

    return handler


def mem_restart_callback(
    memory_monitor: "MemoryMonitor",
    memory_config: MemoryConfig,
    protected_containers: list[str] | None = None,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for the memory restart button callback handler (mem_restart:<name>).

    The gentle alternative to a kill for services that free memory after a
    bounce. Only names currently opted in via
    memory_management.restart_containers are accepted -- the config object is
    shared with the /manage picker, so list changes apply live. Protected
    containers are rejected even if hand-edited into the restart list.
    """
    _protected = set(protected_containers or [])

    async def handler(callback: CallbackQuery) -> None:
        if await _refuse_cut_name(callback, "restart"):
            return
        container_name = await _parse_container_callback(
            callback, candidates=lambda: memory_config.restart_containers,
        )
        if container_name is None:
            return

        if container_name in _protected:
            await callback.answer(f"{container_name} is a protected container")
            return

        if container_name not in memory_config.restart_containers:
            await callback.answer(f"{container_name} is not in the memory restart list")
            return

        if not _memory_alert_is_live(callback, memory_monitor):
            await _confirm_stale_memory_action(callback, "restart", container_name)
            return

        await callback.answer(f"Restarting {container_name}...")

        result = await memory_monitor.restart_container(container_name)

        if callback.message:
            if result.success:
                lines = [f"🔄 Restarted {bold_markdown(container_name)} to reclaim memory."]
                if result.freed_bytes:
                    lines.append(f"It was using ~{format_bytes(result.freed_bytes)}.")
                if result.system_percent is not None:
                    free = (
                        format_bytes(result.system_available_bytes)
                        if result.system_available_bytes is not None
                        else "?"
                    )
                    lines.append(
                        f"System memory now {result.system_percent:.0f}% ({free} free)."
                    )
                await safe_reply(callback.message, " ".join(lines))
            else:
                await callback.message.answer(
                    f"❌ Failed to restart {container_name}. Check its logs."
                )

    return handler


def kill_cancelled_text(name: str | None) -> str:
    """The reply to "Don't stop it" and /cancel_kill, plain text."""
    return (
        f"Won't stop {name}. Nothing else will be stopped automatically unless "
        "memory drops and then becomes critical again."
    )


def mem_cancel_kill_callback(
    memory_monitor: "MemoryMonitor",
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for the "Don't stop it" button (mem_cancel_kill:<countdown token>).

    It answers only for the countdown its own alert announced. Earlier alerts
    stay on screen, and one of them may name the same container.
    """

    async def handler(callback: CallbackQuery) -> None:
        pending = memory_monitor.get_pending_kill()
        if pending is None:
            await callback.answer("Nothing is waiting to be stopped")
            return
        _, _, value = (callback.data or "").partition(":")
        if await memory_monitor.cancel_pending_kill(value):
            await callback.answer(f"Won't stop {pending}"[:200])
            if callback.message:
                await callback.message.answer(kill_cancelled_text(pending))
        elif memory_monitor.get_pending_kill() is None:
            await callback.answer("Nothing is waiting to be stopped")
        else:
            await callback.answer(
                f"This alert is out of date. {pending[:80]} is next: "
                "use the latest alert, or /cancel_kill"
            )

    return handler


async def _restart_question(
    callback: CallbackQuery, memory_monitor: "MemoryMonitor",
) -> str | None:
    """The container a "Restart it?" button asks about, while the question is open.

    It is closed once answered in another chat, once the container was started
    some other way, and by a bot restart. Answers the tap itself then.
    """
    _, _, value = (callback.data or "").partition(":")
    container_name = resolve_keyed_name(value, memory_monitor.killed_containers)
    if container_name is None:
        # A long name is only a key by now, so it cannot be shown.
        shown = "the container" if value.startswith("#") else value[:60]
        await callback.answer(
            f"This question is closed. Check {shown} with /status, start it with /start",
            show_alert=True,
        )
        if isinstance(callback.message, Message):
            try:
                await callback.message.edit_reply_markup(reply_markup=None)
            except TelegramBadRequest as e:
                logger.debug(f"Could not remove the buttons of a closed question: {e}")
        return None
    return container_name


def mem_restart_yes_callback(
    memory_monitor: "MemoryMonitor",
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for memory restart Yes button callback handler."""

    async def handler(callback: CallbackQuery) -> None:
        if await _refuse_cut_name(callback, "start"):
            return
        container_name = await _restart_question(callback, memory_monitor)
        if container_name is None:
            return

        def too_full() -> str | None:
            """The question can be hours old, or have sat in a slow Telegram."""
            percent = memory_monitor.restart_pressure()
            if percent is None:
                return None
            return (
                f"Memory is at {percent:.0f}% again, so {container_name[:60]} stays stopped for now. "
                "Tap Yes once it drops, or use /start"
            )

        refusal = too_full()
        if refusal is not None:
            await callback.answer(refusal, show_alert=True)
            return

        await callback.answer(f"Restarting {container_name}...")

        success = await memory_monitor.confirm_restart(container_name)
        if success is None:
            # A second tap, which the first one reports for, or memory that
            # climbed while Telegram took the answer above.
            refusal = too_full()
            if (
                refusal is not None and container_name in memory_monitor.killed_containers
                and isinstance(callback.message, Message)
            ):
                await callback.message.answer(refusal)
            return

        if isinstance(callback.message, Message):
            if success:
                try:
                    await callback.message.edit_text(
                        f"💾 Restarted {container_name} after memory recovery."
                    )
                except TelegramBadRequest:
                    await callback.message.answer(f"✅ Restarted {container_name}.")
            else:
                try:
                    await callback.message.edit_text(
                        f"❌ Failed to restart {container_name}. It may need manual attention."
                    )
                except TelegramBadRequest:
                    await callback.message.answer(f"❌ Failed to restart {container_name}.")

    return handler


def mem_restart_no_callback(
    memory_monitor: "MemoryMonitor",
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for memory restart No button callback handler."""

    async def handler(callback: CallbackQuery) -> None:
        if (callback.data or "").endswith("…"):
            await callback.answer("This button is from an older version. Nothing was restarted")
            return
        container_name = await _restart_question(callback, memory_monitor)
        if container_name is None:
            return

        await memory_monitor.decline_restart(container_name)
        await callback.answer(f"Won't restart {container_name}")

        if isinstance(callback.message, Message):
            try:
                await callback.message.edit_text(
                    f"💾 Declined restart of {container_name}. It will stay stopped."
                )
            except TelegramBadRequest:
                await callback.message.answer(f"Won't restart {container_name}.")

    return handler



_UNRAID_METRICS: dict[str, tuple[list[int], str, str, int, str]] = {
    # metric_key: (steps, unit, label, default, config_attr)
    "capacity":  ([80, 85, 90, 95, 98], "%", "Array Capacity", UNRAID_ARRAY_USAGE_THRESHOLD, "array_usage_threshold"),
    "cache_usage": ([75, 80, 85, 90, 95], "%", "Cache Pool Capacity", UNRAID_CACHE_USAGE_THRESHOLD, "cache_usage_threshold"),
    "disk_temp": ([45, 50, 55, 60, 65, 70], "°C", "Disk Temperature", UNRAID_DISK_TEMP_THRESHOLD, "disk_temp_threshold"),
    "cpu_temp":  ([70, 80, 85, 90, 95, 100], "°C", "CPU Temperature", UNRAID_CPU_TEMP_THRESHOLD, "cpu_temp_threshold"),
    "cpu_usage": ([80, 85, 90, 95, 98], "%", "CPU Usage", UNRAID_CPU_USAGE_THRESHOLD, "cpu_usage_threshold"),
    "memory_usage": (
        UNRAID_MEMORY_USAGE_STEPS, "%", "Memory Usage", UNRAID_MEMORY_USAGE_THRESHOLD, "memory_usage_threshold",
    ),
    # UPS: read off NutConfig, not UnraidConfig.
    "battery_charge": (
        NUT_BATTERY_CHARGE_STEPS, "%", "UPS Battery Charge", NUT_BATTERY_CHARGE_THRESHOLD, "battery_charge_threshold",
    ),
    "load": (NUT_LOAD_STEPS, "%", "UPS Load", NUT_LOAD_THRESHOLD, "load_threshold"),
}

_METRIC_TO_SET_KEY: dict[str, str] = {
    "capacity": "array_usage",
    "cache_usage": "cache_usage",
    "disk_temp": "disk_temp",
    "cpu_temp": "cpu_temp",
    "cpu_usage": "cpu_usage",
    "memory_usage": "memory_usage",
    "battery_charge": "battery_charge",
    "load": "load",
}

# Buttons carry the set-key (what UnraidConfig.set_threshold expects), while
# _UNRAID_METRICS is keyed on the picker's metric name -- these differ for
# capacity/array_usage, so _apply_threshold has to map back.
_SET_KEY_TO_METRIC: dict[str, str] = {v: k for k, v in _METRIC_TO_SET_KEY.items()}

# Said under the picker where "higher" is not obviously "fewer alerts".
_METRIC_HINTS: dict[str, str] = {
    "battery_charge": "Alerts when the battery falls below this while on battery power.",
}

# Suffix on a picker or set button opened from /manage → Thresholds. Those
# edit the panel in place and land back on it, where an alert's picker posts
# a new message under the alert.
PANEL_SUFFIX = "p"

# Every threshold metric each picker family accepts, picker key and set key.
SERVER_THRESHOLD_METRICS = ("cpu_temp", "cpu_usage", "memory_usage")
ARRAY_THRESHOLD_METRICS = ("capacity", "cache_usage", "disk_temp")
UPS_THRESHOLD_METRICS = ("battery_charge", "load")


def _set_keys(metrics: Iterable[str]) -> set[str]:
    return {_METRIC_TO_SET_KEY[m] for m in metrics}


PanelRenderer = Callable[[], tuple[str, InlineKeyboardMarkup]]


async def _show_threshold_picker(
    callback: CallbackQuery,
    metric: str,
    current: int,
    set_prefix: str,
    allowed_metrics: set[str],
    from_panel: bool = False,
) -> None:
    """Show threshold picker keyboard for any Unraid or UPS metric.

    From an alert it offers values above the current one (the alert just
    fired) in a new message. From the Thresholds panel it offers the whole
    ladder, either direction, by editing the panel in place.
    """
    if metric not in allowed_metrics or metric not in _UNRAID_METRICS:
        await callback.answer("Unknown metric")
        return

    steps, unit, label, default, _ = _UNRAID_METRICS[metric]
    set_key = _METRIC_TO_SET_KEY.get(metric, metric)
    suffix = f":{PANEL_SUFFIX}" if from_panel else ""

    await callback.answer()

    if from_panel:
        options = [v for v in steps if v != current]
    else:
        options = [v for v in steps if v > current] or [steps[-1]]

    buttons = [
        InlineKeyboardButton(
            text=f"{v}{unit}", callback_data=f"{set_prefix}:{set_key}:{v}{suffix}",
        )
        for v in options
    ]
    # An alert's picker keeps its one row; the panel shows the full ladder,
    # so it wraps at three a row to stay readable on a phone.
    rows = [buttons[i:i + 3] for i in range(0, len(buttons), 3)] if from_panel else [buttons]
    rows.append([InlineKeyboardButton(
        text=f"↩️ Reset to default ({default}{unit})",
        callback_data=f"{set_prefix}:{set_key}:0{suffix}",
    )])
    if from_panel:
        rows.append([InlineKeyboardButton(text="⬅️ Back", callback_data="manage:thresholds")])
    keyboard = InlineKeyboardMarkup(inline_keyboard=rows)

    hint = _METRIC_HINTS.get(metric)
    text = f"⚙️ Set *{label}* threshold\nCurrent: {current}{unit}" + (f"\n_{hint}_" if hint else "")

    if not callback.message:
        return
    if from_panel:
        await safe_edit(callback.message, text, reply_markup=keyboard)
        return
    try:
        await callback.message.answer(text, parse_mode="Markdown", reply_markup=keyboard)
    except TelegramBadRequest:
        await callback.message.answer(
            f"Set {label} threshold\nCurrent: {current}{unit}" + (f"\n{hint}" if hint else ""),
            reply_markup=keyboard,
        )


async def _apply_threshold(
    callback: CallbackQuery,
    metric: str,
    value: int,
    unraid_config: UnraidConfig | NutConfig,
    allowed_metrics: set[str],
    render_panel: PanelRenderer | None = None,
) -> None:
    """Apply a threshold and send confirmation.

    With *render_panel* (a button from the Thresholds panel), the message
    goes back to the panel showing the new value instead of a dead-end line.
    """
    if metric not in allowed_metrics:
        await callback.answer("Invalid metric")
        return

    # Resolve display metadata before persisting: raising after the write leaves
    # the config changed with the user told nothing, which is how the array
    # capacity button used to fail.
    metric_key = _SET_KEY_TO_METRIC.get(metric, metric)
    if metric_key not in _UNRAID_METRICS:
        logger.error(f"No display metadata for threshold metric {metric!r}")
        await callback.answer("Unknown metric")
        return

    unraid_config.set_threshold(metric, value)

    _, unit, label, _, config_attr = _UNRAID_METRICS[metric_key]
    actual = getattr(unraid_config, config_attr)

    if value == 0:
        msg = f"↩️ *{label}* threshold reset to default ({actual}{unit})"
    else:
        msg = f"✅ *{label}* threshold set to {actual}{unit}"

    await callback.answer(f"{'Reset' if value == 0 else 'Set'} to {actual}{unit}")

    if render_panel is not None and callback.message:
        text, keyboard = render_panel()
        await safe_edit(callback.message, text, reply_markup=keyboard)
        return

    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_text(msg, parse_mode="Markdown")
        except TelegramBadRequest:
            await callback.message.answer(markdown_to_plain(msg))


def raise_limit_callback(
    resource_config: ResourceConfig,
    cpu_cores: int | None = None,
    state: ContainerStateManager | None = None,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for 'Raise Limit' button — shows threshold options.

    Args:
        resource_config: Config the chosen threshold is written to.
        cpu_cores: Host core count, which sets the top of the CPU ladder
            (8 cores -> 800%). Falls back to this process's view of the host.
        state: The names a cut container name resolves against.
    """
    cores = cpu_cores if cpu_cores and cpu_cores > 0 else (os.cpu_count() or 1)
    known = state.get_all_names if state else None

    async def handler(callback: CallbackQuery) -> None:
        # Format: res_limit:container_name:metric:current_threshold
        parsed = await _parse_metric_callback(callback, default=80, candidates=known)
        if parsed is None:
            return
        container_name, metric, current_threshold = parsed

        await callback.answer()

        # Build option buttons — only show values above current threshold
        # CPU is summed across cores, so the ladder runs to cores * 100%
        steps = cpu_threshold_steps(cores) if metric == "cpu" else MEMORY_THRESHOLD_STEPS
        options = [v for v in steps if v > current_threshold]
        if not options:
            options = [steps[-1]]
        # Keep the keyboard readable on many-core hosts, but always offer the ceiling
        if len(options) > 8:
            options = options[:7] + [options[-1]]

        buttons: list[list[InlineKeyboardButton]] = []
        for i in range(0, len(options), 4):
            buttons.append([
                InlineKeyboardButton(
                    text=f"{value}%",
                    callback_data=fit_callback("res_set:", container_name, f":{metric}:{value}"),
                )
                for value in options[i:i + 4]
            ])

        # Reset to default option
        buttons.append([InlineKeyboardButton(
            text="↩️ Reset to default",
            callback_data=fit_callback("res_set:", container_name, f":{metric}:0"),
        )])

        shown = bold_markdown(container_name)
        metric_label = "CPU" if metric == "cpu" else "Memory"
        ceiling = f"\nThis host maxes out at {cores * 100}% ({cores} cores)" if metric == "cpu" else ""

        if callback.message:
            try:
                await callback.message.answer(
                    f"⚙️ Set *{metric_label}* threshold for {shown}\nCurrent: {current_threshold}%{ceiling}",
                    parse_mode="Markdown",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
                )
            except TelegramBadRequest:
                await callback.message.answer(
                    f"Set {metric_label} threshold for {container_name}\nCurrent: {current_threshold}%{ceiling}",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
                )

    return handler


def set_limit_callback(
    resource_config: ResourceConfig,
    state: ContainerStateManager | None = None,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for applying a selected threshold.

    *state* is the pool a cut container name resolves against.
    """
    known = state.get_all_names if state else None

    async def handler(callback: CallbackQuery) -> None:
        # Format: res_set:container_name:metric:value
        parsed = await _parse_metric_callback(callback, candidates=known)
        if parsed is None:
            return
        container_name, metric, value = parsed

        resource_config.set_threshold(container_name, metric, value)

        metric_label = "CPU" if metric == "cpu" else "Memory"
        shown = bold_markdown(container_name)

        if value == 0:
            cpu_default, mem_default = resource_config.get_thresholds(container_name)
            default_val = cpu_default if metric == "cpu" else mem_default
            msg = f"↩️ *{metric_label}* threshold for {shown} reset to default ({default_val}%)"
        else:
            msg = f"✅ *{metric_label}* threshold for {shown} set to {value}%"

        await callback.answer(f"{'Reset' if value == 0 else 'Set'} to {value or 'default'}%")

        if isinstance(callback.message, Message):
            try:
                await callback.message.edit_text(msg, parse_mode="Markdown")
            except TelegramBadRequest:
                await callback.message.answer(markdown_to_plain(msg))

    return handler


def category_mute_callback(
    mute: Callable[[timedelta], Any],
    label: str,
    unmute_command: str,
    unmute_data: str | None = None,
    undo_text: str | None = None,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Shared handler for the array/server/UPS mute buttons (<prefix>:<minutes>).

    *unmute_data* (an mdu: callback) adds an Unmute button to the
    confirmation; pass it only where the mdu: handler is registered.
    *undo_text* replaces the "Use <unmute_command>" line, for a category
    whose only command would undo more than this mute.
    """
    keyboard = unmute_keyboard(unmute_data) if unmute_data else None
    # Not in a code span: Telegram makes a bare /command tappable, and the
    # underscore in /unmute_array needs escaping outside one.
    undo = undo_text or f"Use {escape_markdown(unmute_command)} to unmute early."
    undo_plain = undo_text or f"Use {unmute_command} to unmute early."

    async def handler(callback: CallbackQuery) -> None:
        minutes = await _parse_minutes_callback(callback)
        if minutes is None:
            return

        mute(timedelta(minutes=minutes))
        note = save_note_of(getattr(mute, "__self__", None))
        duration_str = format_duration_minutes(minutes)
        await callback.answer(f"Muted {label} alerts for {duration_str}")

        if callback.message:
            try:
                await callback.message.answer(
                    f"🔇 *Muted {label} alerts* for {duration_str}\n"
                    f"{undo}{note}",
                    parse_mode="Markdown",
                    reply_markup=keyboard,
                )
            except TelegramBadRequest:
                await callback.message.answer(
                    f"🔇 Muted {label} alerts for {duration_str}\n"
                    f"{undo_plain}{note}",
                    reply_markup=keyboard,
                )

    return handler


def array_mute_callback(
    array_mute_manager: "ServerMuteManager",
    offer_unmute: bool = False,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for array mute button callback handler."""

    return category_mute_callback(
        array_mute_manager.mute_array, "array", "/unmute_array",
        f"{UNMUTE_PREFIX}array:array" if offer_unmute else None,
    )


def _threshold_picker_callback(
    set_prefix: str, allowed: set[str],
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Shared handler for <prefix>:<metric>:<current>[:p], showing threshold options."""

    async def handler(callback: CallbackQuery) -> None:
        if not callback.data:
            return
        parts = callback.data.split(":")
        if len(parts) < 3:
            await callback.answer("Invalid callback data")
            return
        try:
            current = int(parts[2])
        except ValueError:
            current = 0
        from_panel = len(parts) > 3 and parts[3] == PANEL_SUFFIX
        await _show_threshold_picker(callback, parts[1], current, set_prefix, allowed, from_panel)

    return handler


def _threshold_set_callback(
    unraid_config: UnraidConfig | NutConfig,
    allowed: set[str],
    render_panel: PanelRenderer | None = None,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Shared handler for <prefix>:<metric>:<value>[:p], applying a threshold."""

    async def handler(callback: CallbackQuery) -> None:
        if not callback.data:
            return
        parts = callback.data.split(":")
        if len(parts) < 3:
            await callback.answer("Invalid callback data")
            return
        try:
            value = int(parts[2])
        except ValueError:
            await callback.answer("Invalid threshold value")
            return
        from_panel = len(parts) > 3 and parts[3] == PANEL_SUFFIX
        await _apply_threshold(
            callback, parts[1], value, unraid_config, allowed,
            render_panel if from_panel else None,
        )

    return handler


def array_threshold_callback(
    unraid_config: UnraidConfig,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for array threshold adjustment button, showing options."""

    return _threshold_picker_callback("arr_set", set(ARRAY_THRESHOLD_METRICS))


def array_set_threshold_callback(
    unraid_config: UnraidConfig,
    render_panel: PanelRenderer | None = None,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for applying a selected array threshold."""

    return _threshold_set_callback(unraid_config, _set_keys(ARRAY_THRESHOLD_METRICS), render_panel)


def server_mute_callback(
    server_mute_manager: Any,
    offer_unmute: bool = False,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for server mute button callback handler."""

    # System only: muting a noisy CPU alert must not also silence the array
    # or a power cut. /mute_server is the everything switch.
    return category_mute_callback(
        server_mute_manager.mute_system, "system", "/unmute_server",
        f"{UNMUTE_PREFIX}server:server" if offer_unmute else None,
        # /unmute_server lifts the array and UPS mutes too.
        undo_text="To unmute early: /manage → Mutes.",
    )


def server_threshold_callback(
    unraid_config: UnraidConfig,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for server threshold adjustment button, showing options."""

    return _threshold_picker_callback("srv_set", set(SERVER_THRESHOLD_METRICS))


def server_set_threshold_callback(
    unraid_config: UnraidConfig,
    render_panel: PanelRenderer | None = None,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for applying a selected server threshold."""

    return _threshold_set_callback(unraid_config, _set_keys(SERVER_THRESHOLD_METRICS), render_panel)


def ups_threshold_callback(
    nut_config: NutConfig,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for the UPS threshold picker (ups_thresh:<metric>:<current>[:p])."""

    return _threshold_picker_callback("ups_set", set(UPS_THRESHOLD_METRICS))


def ups_set_threshold_callback(
    nut_config: NutConfig,
    render_panel: PanelRenderer | None = None,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for applying a UPS threshold (ups_set:<metric>:<value>[:p]).

    Applies live: the running UpsMonitor shares this config object.
    """

    return _threshold_set_callback(nut_config, _set_keys(UPS_THRESHOLD_METRICS), render_panel)


def pull_callback(
    state: ContainerStateManager,
    controller: ContainerController,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for the image-update digest 'Pull' button - shows a confirmation."""

    async def handler(callback: CallbackQuery) -> None:
        actual_name = await _parse_container_callback(callback, state)
        if actual_name is None:
            return
        if controller.is_protected(actual_name):
            await callback.answer(f"{actual_name} is protected", show_alert=True)
            return
        await callback.answer()
        info = state.get(actual_name)
        status = info.status if info else "unknown"
        from src.bot.control_commands import build_confirmation
        text, keyboard = build_confirmation("pull", actual_name, status)
        if callback.message:
            await safe_reply(callback.message, text, reply_markup=keyboard)

    return handler
