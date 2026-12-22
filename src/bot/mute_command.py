import logging
from typing import Callable, Awaitable, TYPE_CHECKING

from aiogram.types import Message

from src.alerts.mute_manager import parse_duration
from src.utils.formatting import extract_container_from_alert, truncate_message, safe_reply, format_mute_expiry, escape_markdown, format_uptime
from src.alerts.base_mute_manager import save_note_of
from src.alerts.severity import bold_markdown

if TYPE_CHECKING:
    from src.alerts.mute_manager import MuteManager
    from src.alerts.server_mute_manager import ServerMuteManager
    from src.state import ContainerStateManager

logger = logging.getLogger(__name__)


def _match_names(query: str, names: list[str]) -> list[str]:
    """The names a query means: an exact one alone, else every one containing it."""
    wanted = query.lower()
    return [n for n in names if n.lower() == wanted] or [n for n in names if wanted in n.lower()]


def mute_command(
    state: "ContainerStateManager",
    mute_manager: "MuteManager",
) -> Callable[[Message], Awaitable[None]]:
    """Factory for /mute command handler."""

    async def handler(message: Message) -> None:
        text = (message.text or "").strip()
        parts = text.split()

        # Parse command arguments
        container: str | None = None
        duration_str: str | None = None

        if len(parts) == 1:
            # Just /mute - need reply or show usage
            if message.reply_to_message and message.reply_to_message.text:
                container = extract_container_from_alert(message.reply_to_message.text)
                if not container:
                    await message.answer(
                        "Usage: `/mute <container> <duration>`\n"
                        "Or reply to an alert with `/mute <duration>`\n\n"
                        "Examples:\n"
                        "• `/mute plex 2h`\n"
                        "• `/mute radarr 30m`\n"
                        "• `/mute handbrake 1w` (max 7 days)\n"
                        "• Reply to alert + `/mute 1h`",
                        parse_mode="Markdown",
                    )
                    return
            else:
                await message.answer(
                    "Usage: `/mute <container> <duration>`\n"
                    "Or reply to an alert with `/mute <duration>`\n\n"
                    "Examples:\n"
                    "• `/mute plex 2h`\n"
                    "• `/mute radarr 30m`\n"
                    "• `/mute handbrake 1w` (max 7 days)\n"
                    "• Reply to alert + `/mute 1h`",
                    parse_mode="Markdown",
                )
                return

        elif len(parts) == 2:
            # /mute <duration> (replying) or /mute <container> (missing duration)
            if message.reply_to_message and message.reply_to_message.text:
                container = extract_container_from_alert(message.reply_to_message.text)
                duration_str = parts[1]
            else:
                await message.answer(
                    "Missing duration. Use `/mute <container> <duration>`\n"
                    "Examples: `2h`, `30m`, `24h`, `1w`",
                    parse_mode="Markdown",
                )
                return

        elif len(parts) >= 3:
            # /mute <container> <duration>
            container_query = parts[1]
            duration_str = parts[2]

            # Find container by partial match
            containers = [c.name for c in state.get_all()]
            matches = _match_names(container_query, containers)

            if len(matches) == 1:
                container = matches[0]
            elif len(matches) > 1:
                await safe_reply(
                    message,
                    f"Ambiguous: `{container_query}` matches "
                    f"{', '.join(escape_markdown(m) for m in matches)}",
                )
                return
            else:
                # Accept but warn — may be a typo or a container that starts later
                container = container_query
                await message.answer(
                    f"No container matches '{container_query}'. "
                    f"Muting the name anyway (will apply if it starts later)."
                )

        if not container:
            await message.answer("Could not determine container.")
            return

        if not duration_str:
            await message.answer("Missing duration.")
            return

        # Parse duration
        duration = parse_duration(duration_str)
        if not duration:
            await message.answer(
                f"Invalid duration: `{duration_str}`\n"
                "Use format like `15m`, `2h`, `24h`, `1w` (max 7 days)",
                parse_mode="Markdown",
            )
            return

        # Add mute
        expiry = mute_manager.add_mute(container, duration)

        mute_msg = (
            f"🔇 {bold_markdown(f'Muted {container}')} {format_mute_expiry(expiry)}\n\n"
            f"All alerts suppressed for {format_uptime(int(duration.total_seconds()))}.\n"
            f"Use `/unmute {container}` to unmute early."
            f"{save_note_of(mute_manager)}"
        )
        await safe_reply(message, mute_msg)

    return handler


def mutes_command(
    mute_manager: "MuteManager",
    server_mute_manager: "ServerMuteManager | None" = None,
    array_mute_manager: "ServerMuteManager | None" = None,
) -> Callable[[Message], Awaitable[None]]:
    """Factory for /mutes command handler."""

    async def handler(message: Message) -> None:
        # Collect container mutes
        container_mutes = mute_manager.get_active_mutes()

        # System, array and UPS mutes all live in the server mute store.
        store = server_mute_manager or array_mute_manager
        server_expiry = store.get_category_expiry("server") if store else None
        array_expiry = store.get_category_expiry("array") if store else None
        ups_expiry = store.get_category_expiry("ups") if store else None

        # Check if anything is muted
        if not container_mutes and not server_expiry and not array_expiry and not ups_expiry:
            await message.answer(
                "No active mutes.",
                parse_mode="Markdown",
            )
            return

        lines = ["🔇 *Active Mutes*"]

        # Container mutes section
        if container_mutes:
            lines.append("\nContainer mutes:")
            for container, expiry in sorted(container_mutes, key=lambda x: x[1]):
                lines.append(f"  {escape_markdown(container)}: {format_mute_expiry(expiry)}")

        if server_expiry or array_expiry or ups_expiry:
            lines.append("")
        if server_expiry:
            lines.append(f"🔇 *System alerts muted* {format_mute_expiry(server_expiry)}")
        if array_expiry:
            lines.append(f"🔇 *Array alerts muted* {format_mute_expiry(array_expiry)}")
        if ups_expiry:
            lines.append(f"🔇 *UPS alerts muted* {format_mute_expiry(ups_expiry)}")

        mutes_text = truncate_message("\n".join(lines))
        await safe_reply(message, mutes_text)

    return handler


def unmute_command(
    state: "ContainerStateManager",
    mute_manager: "MuteManager",
) -> Callable[[Message], Awaitable[None]]:
    """Factory for /unmute command handler."""

    async def handler(message: Message) -> None:
        text = (message.text or "").strip()
        parts = text.split()

        if len(parts) < 2:
            await message.answer(
                "Usage: `/unmute <container>`",
                parse_mode="Markdown",
            )
            return

        container_query = parts[1]

        # Find container by partial match in active mutes first
        mutes = mute_manager.get_active_mutes()
        muted_containers = [c for c, _ in mutes]
        matches = _match_names(container_query, muted_containers)

        if len(matches) == 1:
            container = matches[0]
        elif len(matches) > 1:
            await safe_reply(
                message,
                f"Ambiguous: `{container_query}` matches "
                f"{', '.join(escape_markdown(m) for m in matches)}",
            )
            return
        else:
            container = container_query

        # Try to unmute
        if mute_manager.remove_mute(container):
            await safe_reply(
                message,
                f"🔔 {bold_markdown(f'Unmuted {container}')}\n\nAlerts are now enabled."
                f"{save_note_of(mute_manager)}",
            )
        else:
            await message.answer(f"{container} is not muted.")

    return handler
