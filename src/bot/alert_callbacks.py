"""Callback handlers for alert action buttons."""

import asyncio
import html
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Callable, Awaitable, Any, Iterable, TYPE_CHECKING

from aiogram.types import CallbackQuery, Message
from aiogram.enums import ChatAction
from aiogram.exceptions import TelegramBadRequest
import docker

from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

from src.config import MemoryConfig, ResourceConfig, UnraidConfig
from src.constants import (
    MEMORY_THRESHOLD_STEPS,
    cpu_threshold_steps,
    UNRAID_ARRAY_USAGE_THRESHOLD,
    UNRAID_CACHE_USAGE_THRESHOLD,
    UNRAID_CPU_TEMP_THRESHOLD,
    UNRAID_CPU_USAGE_THRESHOLD,
    UNRAID_DISK_TEMP_THRESHOLD,
)
from src.state import ContainerStateManager
from src.services.container_control import ContainerController
from src.bot.control_commands import build_confirmation
from src.services.diagnostic import DiagnosticService
from src.utils.formatting import validate_container_name, escape_markdown, extract_alert_container, fit_callback, format_duration_minutes, format_bytes, safe_reply, resolve_cut_name
from src.bot.diagnose_command import diagnosis_keyboard
from src.utils.sanitize import sanitize_logs_for_display
from src.utils.telegram_format import markdown_to_telegram_html
from src.services.docker_client import DockerClientLike
from src.alerts.base_mute_manager import save_note_of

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
    if not validate_container_name(container_name):
        logger.warning(f"Invalid container name in callback: {container_name[:50]}")
        await callback.answer("Invalid container name")
        return None
    if state is None:
        return container_name
    matches = state.find_by_name(container_name)
    if not matches:
        await callback.answer(f"Container '{container_name}' not found")
        return None
    return matches[0].name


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
            await callback.message.answer(
                confirm_text, parse_mode="Markdown", reply_markup=keyboard
            )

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
        lines = min(lines, max_lines)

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

            # Truncate if too long for Telegram
            if len(log_text) > max_chars:
                log_text = log_text[-max_chars:]
                log_text = "...(truncated)\n" + log_text

            # Sanitize to remove sensitive data before display
            log_text = sanitize_logs_for_display(log_text)

            response = f"*Logs: {escape_markdown(actual_name)}* (last {lines} lines)\n\n```\n{log_text}\n```"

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
    """Factory for diagnose button callback handler."""

    async def handler(callback: CallbackQuery) -> None:
        if not diagnostic_service:
            await callback.answer("AI diagnostics not configured")
            return

        actual_name = await _parse_container_callback(callback, state)
        if actual_name is None:
            return

        # Extract alert context from the parent message (the alert)
        alert_context = ""
        if isinstance(callback.message, Message):
            alert_context = _extract_alert_context(callback.message)

        # Acknowledge button press
        await callback.answer(f"Analyzing {actual_name}...")

        if isinstance(callback.message, Message):
            if callback.message.bot:
                await callback.message.bot.send_chat_action(chat_id=callback.message.chat.id, action=ChatAction.TYPING)
            await callback.message.answer(f"Analyzing {actual_name}...")

        # Gather context with alert info
        context = await diagnostic_service.gather_context(
            actual_name, lines=50, alert_context=alert_context,
        )
        if not context:
            if callback.message:
                await callback.message.answer(f"Could not get container info for '{actual_name}'")
            return

        # Analyze
        analysis = await diagnostic_service.analyze(context)

        # Store context for follow-up
        user_id = callback.from_user.id if callback.from_user else 0
        context.brief_summary = analysis
        diagnostic_service.store_context(user_id, context)

        # analysis is LLM Markdown; render the whole reply as Telegram HTML.
        response = (
            f"<b>Diagnosis: {html.escape(actual_name)}</b>\n\n"
            f"{markdown_to_telegram_html(analysis)}"
        )

        if isinstance(callback.message, Message):
            await safe_reply(
                callback.message, response, parse_mode="HTML",
                reply_markup=diagnosis_keyboard(actual_name),
            )

    return handler


def mute_callback(
    state: ContainerStateManager,
    mute_manager: Any,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for mute button callback handler."""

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
            await callback.message.answer(
                f"🔕 Muted *{escape_markdown(actual_name)}* for {duration_str}"
                f"{save_note_of(mute_manager)}",
                parse_mode="Markdown",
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
        action, container_name, "memory alert is no longer current, so this needs a confirm",
    )
    await callback.answer()
    if isinstance(callback.message, Message):
        await safe_reply(callback.message, text, reply_markup=keyboard)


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
        # Format: mem_kill:container_name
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
                lines = [f"⏹ Stopped *{escape_markdown(container_name)}* to free memory."]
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
                await callback.message.answer(" ".join(lines), parse_mode="Markdown")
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
                lines = [f"🔄 Restarted *{escape_markdown(container_name)}* to reclaim memory."]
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
                await callback.message.answer(" ".join(lines), parse_mode="Markdown")
            else:
                await callback.message.answer(
                    f"❌ Failed to restart {container_name}. Check its logs."
                )

    return handler


def mem_cancel_kill_callback(
    memory_monitor: "MemoryMonitor",
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for cancel auto-kill button callback handler."""

    async def handler(callback: CallbackQuery) -> None:
        cancelled = await memory_monitor.cancel_pending_kill()

        if cancelled:
            await callback.answer("Auto-kill cancelled")
            if callback.message:
                await callback.message.answer("❌ Auto-kill cancelled.")
        else:
            await callback.answer("No pending kill to cancel")

    return handler


def mem_restart_yes_callback(
    memory_monitor: "MemoryMonitor",
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for memory restart Yes button callback handler."""

    async def handler(callback: CallbackQuery) -> None:
        container_name = await _parse_container_callback(
            callback, candidates=lambda: memory_monitor.killed_containers,
        )
        if container_name is None:
            return

        await callback.answer(f"Restarting {container_name}...")

        success = await memory_monitor.confirm_restart(container_name)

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
        container_name = await _parse_container_callback(
            callback, candidates=lambda: memory_monitor.killed_containers,
        )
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
}

_METRIC_TO_SET_KEY: dict[str, str] = {
    "capacity": "array_usage",
    "cache_usage": "cache_usage",
    "disk_temp": "disk_temp",
    "cpu_temp": "cpu_temp",
    "cpu_usage": "cpu_usage",
}

# Buttons carry the set-key (what UnraidConfig.set_threshold expects), while
# _UNRAID_METRICS is keyed on the picker's metric name -- these differ for
# capacity/array_usage, so _apply_threshold has to map back.
_SET_KEY_TO_METRIC: dict[str, str] = {v: k for k, v in _METRIC_TO_SET_KEY.items()}


async def _show_threshold_picker(
    callback: CallbackQuery,
    metric: str,
    current: int,
    set_prefix: str,
    allowed_metrics: set[str],
) -> None:
    """Show threshold picker keyboard for any Unraid metric."""
    if metric not in allowed_metrics or metric not in _UNRAID_METRICS:
        await callback.answer("Unknown metric")
        return

    steps, unit, label, default, _ = _UNRAID_METRICS[metric]
    set_key = _METRIC_TO_SET_KEY.get(metric, metric)

    await callback.answer()

    options = [v for v in steps if v > current] or [steps[-1]]

    row = [
        InlineKeyboardButton(
            text=f"{v}{unit}", callback_data=f"{set_prefix}:{set_key}:{v}",
        )
        for v in options
    ]
    reset_row = [InlineKeyboardButton(
        text=f"↩️ Reset to default ({default}{unit})",
        callback_data=f"{set_prefix}:{set_key}:0",
    )]

    if callback.message:
        try:
            await callback.message.answer(
                f"⚙️ Set *{label}* threshold\nCurrent: {current}{unit}",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[row, reset_row]),
            )
        except TelegramBadRequest:
            await callback.message.answer(
                f"Set {label} threshold\nCurrent: {current}{unit}",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[row, reset_row]),
            )


async def _apply_threshold(
    callback: CallbackQuery,
    metric: str,
    value: int,
    unraid_config: UnraidConfig,
    allowed_metrics: set[str],
) -> None:
    """Apply a threshold and send confirmation."""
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

    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_text(msg, parse_mode="Markdown")
        except TelegramBadRequest:
            await callback.message.answer(msg.replace("*", ""))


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

        safe_name = escape_markdown(container_name)
        metric_label = "CPU" if metric == "cpu" else "Memory"
        ceiling = f"\nThis host maxes out at {cores * 100}% ({cores} cores)" if metric == "cpu" else ""

        if callback.message:
            try:
                await callback.message.answer(
                    f"⚙️ Set *{metric_label}* threshold for *{safe_name}*\nCurrent: {current_threshold}%{ceiling}",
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
        safe_name = escape_markdown(container_name)

        if value == 0:
            cpu_default, mem_default = resource_config.get_thresholds(container_name)
            default_val = cpu_default if metric == "cpu" else mem_default
            msg = f"↩️ *{metric_label}* threshold for *{safe_name}* reset to default ({default_val}%)"
        else:
            msg = f"✅ *{metric_label}* threshold for *{safe_name}* set to {value}%"

        await callback.answer(f"{'Reset' if value == 0 else 'Set'} to {value or 'default'}%")

        if isinstance(callback.message, Message):
            try:
                await callback.message.edit_text(msg, parse_mode="Markdown")
            except TelegramBadRequest:
                await callback.message.answer(msg.replace("*", ""))

    return handler


def category_mute_callback(
    mute: Callable[[timedelta], Any],
    label: str,
    unmute_command: str,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Shared handler for the array/server/UPS mute buttons (<prefix>:<minutes>)."""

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
                    f"Use `{unmute_command}` to unmute early.{note}",
                    parse_mode="Markdown",
                )
            except TelegramBadRequest:
                await callback.message.answer(
                    f"🔇 Muted {label} alerts for {duration_str}\n"
                    f"Use {unmute_command} to unmute early.{note}"
                )

    return handler


def array_mute_callback(
    array_mute_manager: "ServerMuteManager",
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for array mute button callback handler."""

    return category_mute_callback(array_mute_manager.mute_array, "array", "/unmute-array")


def _threshold_picker_callback(
    set_prefix: str, allowed: set[str],
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Shared handler for <prefix>:<metric>:<current> — shows threshold options."""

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
        await _show_threshold_picker(callback, parts[1], current, set_prefix, allowed)

    return handler


def _threshold_set_callback(
    unraid_config: UnraidConfig, allowed: set[str],
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Shared handler for <prefix>:<metric>:<value> — applies a threshold."""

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
        await _apply_threshold(callback, parts[1], value, unraid_config, allowed)

    return handler


def array_threshold_callback(
    unraid_config: UnraidConfig,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for array threshold adjustment button — shows options."""

    return _threshold_picker_callback("arr_set", {"capacity", "cache_usage", "disk_temp"})


def array_set_threshold_callback(
    unraid_config: UnraidConfig,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for applying a selected array threshold."""

    return _threshold_set_callback(unraid_config, {"array_usage", "cache_usage", "disk_temp"})


def server_mute_callback(
    server_mute_manager: Any,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for server mute button callback handler."""

    # System only: muting a noisy CPU alert must not also silence the array
    # or a power cut. /mute-server is the everything switch.
    return category_mute_callback(server_mute_manager.mute_system, "system", "/unmute-server")


def server_threshold_callback(
    unraid_config: UnraidConfig,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for server threshold adjustment button — shows options."""

    return _threshold_picker_callback("srv_set", {"cpu_temp", "cpu_usage"})


def server_set_threshold_callback(
    unraid_config: UnraidConfig,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for applying a selected server threshold."""

    return _threshold_set_callback(unraid_config, {"cpu_temp", "cpu_usage"})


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
            await callback.message.answer(text, reply_markup=keyboard, parse_mode="Markdown")

    return handler
