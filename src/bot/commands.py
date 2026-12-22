import asyncio
import logging
from typing import Callable, Awaitable, TYPE_CHECKING

from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
import docker

from src.models import ContainerInfo
from src.state import ContainerStateManager
from src.constants import STATUS_DRILL_DOWN_MAX
from src.utils.formatting import (
    escape_markdown, fit_callback, format_bytes, format_uptime, resolve_cut_name, safe_edit, safe_reply,
)
from src.utils.sanitize import sanitize_logs_for_display
from src.alerts.loudness import bot_timezone
from src.alerts.severity import bold_markdown
from src.bot.control_commands import resolve_container
from src.bot.offline_report import START_PREFIX
from src.bot.resources_command import format_progress_bar
from src.services.docker_client import DockerClientLike

if TYPE_CHECKING:
    from aiogram import Dispatcher

    from src.monitors.resource_monitor import ResourceMonitor

logger = logging.getLogger(__name__)


# Help sections. Each line names the command it documents, and /help shows a
# line only when that command is registered, so a feature that is off (no
# Unraid key, no UPS, no LLM) is not offered. A note names the command it
# depends on, None when it always applies, or _NO_AI when it is shown only
# while no AI provider is set up. Command lines are plain text (escaped on
# render); notes are Markdown.
_HelpLine = tuple[str, str]
_HelpNote = tuple[str | None, str]

_NO_AI = "!ai"

_HELP: dict[str, tuple[str, str, list[_HelpLine], list[_HelpNote]]] = {
    "containers": (
        "📦",
        "Containers",
        [
            ("status", "/status [name] · Container status summary or details"),
            ("resources", "/resources [name] · CPU & memory usage"),
            ("logs", "/logs <name> [n] · View recent container logs"),
            ("diagnose", "/diagnose <name> · Container state and recent logs (AI analysis when a provider is set up)"),
            ("restart", "/restart <name> · Restart a container"),
            ("stop", "/stop <name> · Stop a container"),
            ("start", "/start <name> · Start a container"),
            ("pull", "/pull <name> · Pull latest image & recreate"),
        ],
        [(None, "_Partial names work: /status rad → radarr_")],
    ),
    "server": (
        "🖥",
        "Unraid Server",
        [
            ("server", "/server · Quick server overview"),
            ("server", "/server detailed · Full server stats"),
            ("array", "/array · Array status and disk health"),
            ("disks", "/disks · Individual disk usage details"),
            ("ups", "/ups · UPS status (battery, load, runtime)"),
            ("cancel_kill", "/cancel_kill · Cancel pending memory kill"),
        ],
        [],
    ),
    "alerts": (
        "🔔",
        "Alerts & Ignores",
        [
            ("mute", "/mute <name> <dur> · Mute container alerts"),
            ("unmute", "/unmute <name> · Unmute container"),
            ("mute_server", "/mute_server <dur> · Mute system, array and UPS alerts"),
            ("unmute_server", "/unmute_server · Unmute all three"),
            ("mute_array", "/mute_array <dur> · Mute array alerts"),
            ("unmute_array", "/unmute_array · Unmute array"),
            ("mutes", "/mutes · List active mutes"),
            ("ignore", "/ignore · Ignore error patterns"),
            ("ignores", "/ignores · List active ignores"),
        ],
        [
            ("diagnose", "_Reply /diagnose to an alert to check that container_"),
            ("ignore", '_Tap "Ignore Similar" on alerts for smart patterns_'),
        ],
    ),
    "setup": (
        "⚙️",
        "Setup & Management",
        [
            ("setup", "/setup · Re-run the setup wizard"),
            ("cancel", "/cancel · Exit the setup wizard"),
            ("manage", "/manage · Dashboard with status, resources, ignores & mutes"),
            ("health", "/health · Bot version, uptime & monitor status"),
            ("model", "/model · Switch LLM provider and model at runtime"),
        ],
        [(_NO_AI, "_Chat and AI analysis need an Anthropic or OpenAI API key, or a local Ollama server_")],
    ),
}

HELP_OVERVIEW = "📋 *Commands*\n\nChoose a category:"


def _section_body(key: str, registered: set[str] | None, has_ai: bool | None = None) -> str:
    """One help section's text, keeping lines whose command is registered.

    *registered* None keeps every line (no dispatcher to ask). *has_ai*
    True drops the how-to-get-AI note; None (unknown) keeps it.
    """
    _, _, lines, notes = _HELP[key]

    def shown(command: str | None) -> bool:
        if command == _NO_AI:
            return has_ai is not True
        return command is None or registered is None or command in registered

    body = [escape_markdown(text) for command, text in lines if shown(command)]
    if not body:
        return ""
    kept_notes = [text for command, text in notes if shown(command)]
    if kept_notes:
        body.append("")
        body.extend(kept_notes)
    return "\n".join(body)


# Every line, unfiltered: what the help says when every feature is on.
_HELP_SECTIONS: dict[str, tuple[str, str, str]] = {
    key: (emoji, title, _section_body(key, None))
    for key, (emoji, title, _, _) in _HELP.items()
}


def _registered(dp: "Dispatcher | None") -> set[str] | None:
    """Commands registered on *dp*, read at call time.

    Read per call rather than at registration: /help is registered first, and
    /health only once start_monitoring() has run.
    """
    if dp is None:
        return None
    from src.bot.command_menu import registered_command_names
    return registered_command_names(dp)


def _build_help_keyboard(registered: set[str] | None = None) -> InlineKeyboardMarkup:
    """Build the help category keyboard, skipping sections with nothing to show."""
    buttons = []
    for key, (emoji, title, _, _) in _HELP.items():
        if not _section_body(key, registered):
            continue
        buttons.append([
            InlineKeyboardButton(text=f"{emoji} {title}", callback_data=f"help:{key}")
        ])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def help_command(dp: "Dispatcher | None" = None) -> Callable[[Message], Awaitable[None]]:
    """Factory for /help command handler.

    With *dp*, only registered commands are listed.
    """
    async def handler(message: Message) -> None:
        keyboard = _build_help_keyboard(_registered(dp))
        await safe_reply(message, HELP_OVERVIEW, reply_markup=keyboard)
    return handler


def help_section_callback(
    dp: "Dispatcher | None" = None,
    has_ai: Callable[[], bool] | None = None,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for help section button callback.

    *has_ai* says whether an AI provider is set up now (read per tap, since
    /model can change it); without it the how-to-get-AI note is always shown.
    """
    async def handler(callback: CallbackQuery) -> None:
        data = callback.data or ""
        section_key = data.split(":", 1)[1] if ":" in data else ""

        section = _HELP.get(section_key)
        ai = has_ai() if has_ai is not None else None
        content = _section_body(section_key, _registered(dp), ai) if section else ""
        if not section or not content:
            await callback.answer("Unknown section")
            return

        emoji, title, _, _ = section
        text = f"{emoji} *{title}*\n\n{content}"

        await callback.answer()
        if callback.message:
            keyboard = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="⬅️ Back", callback_data="help:back")]
            ])
            await safe_edit(callback.message, text, reply_markup=keyboard)

    return handler


def help_back_callback(dp: "Dispatcher | None" = None) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for help back button callback."""
    async def handler(callback: CallbackQuery) -> None:
        await callback.answer()
        if callback.message:
            await safe_edit(
                callback.message, HELP_OVERVIEW, reply_markup=_build_help_keyboard(_registered(dp)),
            )

    return handler


# The details button behind each stopped or unhealthy name in /status.
STATUS_DETAIL_PREFIX = "status:"


def _is_unhealthy(c: ContainerInfo) -> bool:
    """Failing its healthcheck now. A stopped container keeps its last health
    status, so only a running one counts."""
    return c.status == "running" and c.health == "unhealthy"


def _needs_attention(state: ContainerStateManager) -> list[tuple[str, ContainerInfo]]:
    """Unhealthy containers first (running but failing), then stopped ones.

    Each container once, with the mark its button shows.
    """
    containers = sorted(state.get_all(), key=lambda c: c.name.lower())
    unhealthy = [("⚠️", c) for c in containers if _is_unhealthy(c)]
    stopped = [("🔴", c) for c in containers if c.status != "running"]
    return unhealthy + stopped


def status_summary_view(
    state: ContainerStateManager, drill_down: bool = False,
) -> tuple[str, list[list[InlineKeyboardButton]]]:
    """The /status summary and, with *drill_down*, a details button per
    stopped or unhealthy container (at most STATUS_DRILL_DOWN_MAX).

    Returns the text and the button rows, so /manage can add its own row.
    """
    summary = state.get_summary()
    all_containers = state.get_all()

    stopped = [escape_markdown(c.name) for c in all_containers if c.status != "running"]
    unhealthy = [escape_markdown(c.name) for c in all_containers if _is_unhealthy(c)]

    lines = [
        "📊 *Container Status*",
        "",
        f"✅ Running: {summary['running']}",
        f"🔴 Stopped: {summary['stopped']}",
        f"⚠️ Unhealthy: {summary['unhealthy']}",
    ]

    if stopped:
        lines.append("")
        lines.append(f"*Stopped:* {', '.join(stopped)}")

    if unhealthy:
        lines.append(f"*Unhealthy:* {', '.join(unhealthy)}")

    rows: list[list[InlineKeyboardButton]] = []
    if not stopped and not unhealthy:
        lines.append("")
        lines.append("_All containers healthy_ ✨")
    elif drill_down:
        attention = _needs_attention(state)
        shown = attention[:STATUS_DRILL_DOWN_MAX]
        buttons = [
            InlineKeyboardButton(
                text=f"{mark} {c.name}",
                callback_data=fit_callback(STATUS_DETAIL_PREFIX, c.name),
            )
            for mark, c in shown
        ]
        rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
        lines.append("")
        more = len(attention) - len(shown)
        if more:
            lines.append(f"_Tap one for details. {more} more not shown: /status <name>_")
        else:
            lines.append("_Tap one for details_")
    else:
        lines.append("")
        lines.append("_Use /status <name> for details_")

    return "\n".join(lines), rows


def format_status_summary(state: ContainerStateManager) -> str:
    """Format container status summary."""
    return status_summary_view(state)[0]


async def format_container_details(
    container: ContainerInfo,
    resource_monitor: "ResourceMonitor | None" = None,
) -> str:
    """Format detailed container info with optional resource stats."""
    health_emoji = {
        "healthy": "✅",
        "unhealthy": "⚠️",
        "starting": "🔄",
        None: "➖",
    }
    status_emoji = "🟢" if container.status == "running" else "🔴"

    lines = [
        # V1 allows no escape inside bold, and Docker names may contain "_".
        bold_markdown(container.name),
        "",
        f"Status: {status_emoji} {container.status}",
        f"Health: {health_emoji.get(container.health, '➖')} {container.health or 'no healthcheck'}",
    ]

    # Show uptime for running containers
    if container.status == "running" and container.uptime_seconds is not None:
        lines.append(f"Uptime: {format_uptime(container.uptime_seconds)}")

    lines.append(f"Image: `{container.image}`")

    if container.started_at:
        lines.append(f"Started: {container.started_at.astimezone(bot_timezone()).strftime('%Y-%m-%d %H:%M:%S')}")

    # Add resource stats for running containers
    if container.status == "running" and resource_monitor is not None:
        try:
            stats = await resource_monitor.get_container_stats(container.name)
            if stats is not None:
                cpu_max = stats.cpu_cores * 100
                cpu_bar = format_progress_bar(stats.cpu_percent, max_percent=cpu_max)
                mem_bar = format_progress_bar(stats.memory_percent)

                lines.append("")
                lines.append("📊 *Resources*")
                lines.append(
                    f"CPU:    {stats.cpu_percent:5.1f}% `{cpu_bar}` of {cpu_max}%"
                )
                lines.append(
                    f"Memory: {stats.memory_percent:5.1f}% `{mem_bar}` "
                    f"({stats.memory_display} / {stats.memory_limit_display})"
                )
                lines.append(
                    f"Net I/O: {format_bytes(stats.net_rx_bytes)} ↓ / "
                    f"{format_bytes(stats.net_tx_bytes)} ↑"
                )
                lines.append(
                    f"Block I/O: {format_bytes(stats.block_read_bytes)} read / "
                    f"{format_bytes(stats.block_write_bytes)} write"
                )
                if stats.pids > 0:
                    lines.append(f"PIDs: {stats.pids}")
        except Exception as e:
            logger.warning(f"Failed to get resource stats for {container.name}: {e}")

    return "\n".join(lines)


# Statuses where Start is the action: Restart on a container that is not
# running reads as nonsense, and its confirmation says "restart" for a start.
_STARTABLE = frozenset({"exited", "created", "dead"})


def _details_keyboard(container: ContainerInfo) -> InlineKeyboardMarkup:
    """Logs, Diagnose and Restart (or Start, when it is stopped) for one
    container: Docker-only handlers.

    Start goes through the ask-first start: handler, the same as the
    "did not come back" alert, which confirms before anything starts.
    """
    name = container.name
    if container.status in _STARTABLE:
        action = InlineKeyboardButton(text="▶️ Start", callback_data=fit_callback(START_PREFIX, name))
    else:
        action = InlineKeyboardButton(text="🔄 Restart", callback_data=fit_callback("restart:", name))
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📋 Logs", callback_data=fit_callback("logs:", name, ":50")),
                InlineKeyboardButton(text="🔍 Diagnose", callback_data=fit_callback("diagnose:", name)),
                action,
            ],
        ]
    )


def status_command(
    state: ContainerStateManager,
    resource_monitor: "ResourceMonitor | None" = None,
    drill_down: bool = False,
) -> Callable[[Message], Awaitable[None]]:
    """Factory for /status command handler.

    *drill_down* adds a details button per stopped or unhealthy container to
    the summary. Pass it only where status_detail_callback is registered.
    """
    async def handler(message: Message) -> None:
        text = message.text or ""
        parts = text.strip().split(maxsplit=1)

        if len(parts) == 1:
            # No argument - show summary
            response, rows = status_summary_view(state, drill_down)
            keyboard = InlineKeyboardMarkup(inline_keyboard=rows) if rows else None
            await safe_reply(message, response, reply_markup=keyboard)
            return

        # Search for container
        query = parts[1].strip()
        container, error = resolve_container(state, query)

        if container is None:
            await safe_reply(message, error or "")
            return

        response = await format_container_details(container, resource_monitor)
        await safe_reply(message, response, reply_markup=_details_keyboard(container))

    return handler


def status_detail_callback(
    state: ContainerStateManager,
    resource_monitor: "ResourceMonitor | None" = None,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for the /status summary's container buttons (status:<name>).

    Replies with the same details and buttons as /status <name>. A name cut
    to fit the button resolves against the containers the bot knows.
    """
    async def handler(callback: CallbackQuery) -> None:
        data = callback.data or ""
        value = data[len(STATUS_DETAIL_PREFIX):] if data.startswith(STATUS_DETAIL_PREFIX) else ""
        name = resolve_cut_name(value, state.get_all_names()) if value else None
        container = state.get(name) if name else None
        if container is None:
            await callback.answer("I can't find that container any more. Send /status for the current list.")
            return

        await callback.answer()
        if isinstance(callback.message, Message):
            response = await format_container_details(container, resource_monitor)
            await safe_reply(callback.message, response, reply_markup=_details_keyboard(container))

    return handler


def logs_command(
    state: ContainerStateManager,
    docker_client: DockerClientLike,
    max_lines: int = 100,
    max_chars: int = 4000,
) -> Callable[[Message], Awaitable[None]]:
    """Factory for /logs command handler."""
    async def handler(message: Message) -> None:
        text = message.text or ""
        parts = text.strip().split()

        if len(parts) < 2:
            await safe_reply(
                message,
                "Usage: `/logs <container> [lines]`\n\n"
                "Example: `/logs radarr 50`\n"
                "_Partial names work: /logs rad → radarr_",
            )
            return

        container_name = parts[1]

        # Parse optional line count
        try:
            lines = int(parts[2]) if len(parts) > 2 else 20
        except ValueError:
            lines = 20

        # Cap at reasonable limit. Docker reads a negative tail as the whole log.
        lines = max(1, min(lines, max_lines))

        # Find container
        container, error = resolve_container(state, container_name)
        if container is None:
            await safe_reply(message, error or "")
            return

        try:
            docker_container = await asyncio.to_thread(docker_client.containers.get, container.name)
            log_bytes = await asyncio.to_thread(docker_container.logs, tail=lines, timestamps=False)
            log_text = log_bytes.decode("utf-8", errors="replace")

            # Account for header/footer when truncating to stay under Telegram 4096 char limit
            header = f"📋 {bold_markdown(f'Logs: {container.name}')} (last {lines} lines)\n\n```\n"
            footer = "\n```"
            available = max_chars - len(header) - len(footer)

            # Truncate if too long for Telegram
            if len(log_text) > available:
                log_text = log_text[-available:]
                log_text = "...(truncated)\n" + log_text

            # Sanitize to remove sensitive data before display
            log_text = sanitize_logs_for_display(log_text)

            response = f"{header}{log_text}{footer}"
            await safe_reply(message, response)

        except docker.errors.NotFound:
            await message.answer(f"❌ Container '{container.name}' not found in Docker")
        except Exception as e:
            logger.error(f"Error getting logs for {container.name}: {e}", exc_info=True)
            await message.answer("❌ Error getting logs. Check bot logs for details.")

    return handler
