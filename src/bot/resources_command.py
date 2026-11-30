from typing import Callable, Awaitable, TYPE_CHECKING

from aiogram.types import Message
from aiogram.enums import ChatAction

from src.bot.control_commands import resolve_container
from src.alerts.severity import bold_markdown
from src.utils.formatting import truncate_message, safe_reply

if TYPE_CHECKING:
    from src.monitors.resource_monitor import ResourceMonitor
    from src.state import ContainerStateManager


def format_progress_bar(percent: float, width: int = 16, max_percent: float = 100) -> str:
    """Format a progress bar for resource usage.

    CPU is summed across cores, so a full bar is ``cores * 100``, not 100.
    """
    scale = max_percent if max_percent > 0 else 100
    filled = max(0, min(width, int(percent / scale * width)))
    empty = width - filled
    return "█" * filled + "░" * empty


def format_summary_line(
    name: str,
    cpu: float,
    mem: float,
    mem_display: str,
    cpu_threshold: float = 100,
    mem_threshold: float = 100,
) -> str:
    """Format a single container line for summary view.

    The warning is relative to each container's own threshold: 70% CPU means
    nothing on an 8-core box where the alert fires at 400%.
    """
    # Pad name to 12 chars
    name_padded = name[:12].ljust(12)
    near = cpu >= cpu_threshold * 0.8 or mem >= mem_threshold * 0.8
    warning = " ⚠️" if near else ""
    return f"{name_padded} CPU: {cpu:4.0f}%  MEM: {mem:4.0f}% ({mem_display}){warning}"


async def format_resources_summary(resource_monitor: "ResourceMonitor") -> str | None:
    """Format resource summary for all containers.

    Returns:
        Formatted summary string, or None if no containers found.
    """
    stats_list = await resource_monitor.get_all_stats()

    if not stats_list:
        return None

    lines = ["📊 *Container Resources*", ""]

    for stats in sorted(stats_list, key=lambda s: s.memory_percent, reverse=True):
        cpu_threshold, mem_threshold = resource_monitor._config.get_thresholds(stats.name)
        line = format_summary_line(
            stats.name,
            stats.cpu_percent,
            stats.memory_percent,
            stats.memory_display,
            cpu_threshold,
            mem_threshold,
        )
        lines.append(f"`{line}`")

    lines.append("")
    lines.append("_⚠️ = approaching threshold_")

    return "\n".join(lines)


def resources_command(
    resource_monitor: "ResourceMonitor",
    state: "ContainerStateManager | None" = None,
) -> Callable[[Message], Awaitable[None]]:
    """Factory for /resources command handler.

    With *state*, a partial name resolves the way every other container
    command does (/resources rad -> radarr). Without it the name went to
    Docker as typed and anything short of the full name was "not found".
    """

    async def handler(message: Message) -> None:
        text = message.text or ""
        parts = text.strip().split(maxsplit=1)

        if len(parts) == 1:
            # Summary view
            if message.bot:
                await message.bot.send_chat_action(chat_id=message.chat.id, action=ChatAction.TYPING)
            summary = await format_resources_summary(resource_monitor)

            if not summary:
                await message.answer("📊 No running containers found")
                return

            await safe_reply(message, truncate_message(summary))
        else:
            # Detailed view for specific container
            container_name = parts[1].strip()
            if state is not None:
                container, error = resolve_container(state, container_name)
                if error or container is None:
                    await safe_reply(message, error or "❌ No container found")
                    return
                container_name = container.name
            stats = await resource_monitor.get_container_stats(container_name)

            if stats is None:
                await message.answer(
                    f"❌ Container '{container_name}' not found or not running"
                )
                return

            cpu_threshold, mem_threshold = resource_monitor._config.get_thresholds(
                container_name
            )

            cpu_max = stats.cpu_cores * 100
            cpu_bar = format_progress_bar(stats.cpu_percent, max_percent=cpu_max)
            mem_bar = format_progress_bar(stats.memory_percent)

            response = f"""📊 {bold_markdown(f'Resources: {stats.name}')}

CPU:    {stats.cpu_percent:5.1f}% `{cpu_bar}` of {cpu_max}% ({stats.cpu_cores} cores, threshold: {cpu_threshold}%)
Memory: {stats.memory_percent:5.1f}% `{mem_bar}` (threshold: {mem_threshold}%)
        {stats.memory_display} / {stats.memory_limit_display} limit"""

            await safe_reply(message, response)

    return handler
