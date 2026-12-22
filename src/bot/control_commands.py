import logging
from typing import Callable, Awaitable

from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.enums import ChatAction

from src.alerts.severity import bold_markdown
from src.models import ContainerInfo
from src.state import ContainerStateManager
from src.services.container_control import ContainerController
from src.utils.formatting import (
    escape_markdown, fit_callback, resolve_cut_name, safe_edit, safe_reply, validate_container_name,
)

logger = logging.getLogger(__name__)

# Emoji mapping for control actions
ACTION_EMOJI = {
    "restart": "🔄",
    "stop": "🛑",
    "start": "▶️",
    "pull": "⬇️",
}

VALID_ACTIONS = {"restart", "stop", "start", "pull"}


def pull_progress_text(container_name: str) -> str:
    """Markdown shown while /pull runs. A pull waits for the new container to
    prove it stays up, so say what the wait is for. Shared with NL chat."""
    return (
        f"{ACTION_EMOJI['pull']} Updating {bold_markdown(container_name)}: pulling the image, "
        f"then checking the new container stays up. This can take a few minutes."
    )


def resolve_container(
    state: ContainerStateManager, query: str
) -> tuple[ContainerInfo | None, str | None]:
    """Resolve a partial name to one container: (container, None) or (None, error).

    The error is Markdown for safe_reply, with names escaped so an underscore
    in a container name can't break the parse.
    """
    matches = state.find_by_name(query)

    if not matches:
        return None, f"❌ No container found matching '{escape_markdown(query)}'"

    if len(matches) > 1:
        names = ", ".join(escape_markdown(m.name) for m in matches)
        return None, f"Multiple matches found: {names}\n\n_Be more specific_"

    return matches[0], None


_MAX_CLAIMED = 200


class PromptClaims:
    """Confirmation prompts already answered, each by its first tap.

    Two taps arrive as two updates before the keyboard is edited away, so
    Confirm and Cancel share one of these: a Confirm that is handled after a
    Cancel would otherwise still act.
    """

    def __init__(self) -> None:
        self._answers: dict[tuple[int, int], str] = {}

    def claim(self, callback: CallbackQuery, answer: str) -> str | None:
        """Record *answer* for the tapped prompt, or return the one it already has.

        No await in here, so of two taps only one can pass.
        """
        ref = _message_ref(callback)
        if ref is None:
            return None
        earlier = self._answers.get(ref)
        if earlier is None:
            self._answers[ref] = answer
            while len(self._answers) > _MAX_CLAIMED:
                del self._answers[next(iter(self._answers))]
        return earlier


def _message_ref(callback: CallbackQuery) -> tuple[int, int] | None:
    """(chat, message) of the tapped confirmation, or None when Telegram sent none."""
    chat_id = getattr(getattr(callback.message, "chat", None), "id", None)
    message_id = getattr(callback.message, "message_id", None)
    if isinstance(chat_id, int) and isinstance(message_id, int):
        return chat_id, message_id
    return None


def build_confirmation(action: str, container_name: str, status: str) -> tuple[str, InlineKeyboardMarkup]:
    """Build confirmation message and inline keyboard.

    The heading renders the full name as plain text. The Confirm handler
    checks a cut button name against it, so keep the name whole there.
    """
    emoji = ACTION_EMOJI.get(action, "⚠️")

    text = f"""{emoji} {bold_markdown(f"{action.capitalize()} {container_name}?")}

Current status: {escape_markdown(status)}"""
    if action == "pull":
        text += (
            "\n\nThis downloads the latest image, then stops the container and recreates it. "
            "The old one is kept until the new one stays up."
        )

    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅ Confirm", callback_data=fit_callback(f"ctrl_confirm:{action}:", container_name)),
            InlineKeyboardButton(text="❌ Cancel", callback_data="ctrl_cancel"),
        ]
    ])

    return text, keyboard


def _control_command(
    action: str,
    state: ContainerStateManager,
    controller: ContainerController,
) -> Callable[[Message], Awaitable[None]]:
    """Generic factory for container control command handlers."""
    async def handler(message: Message) -> None:
        text = message.text or ""
        parts = text.strip().split()

        if len(parts) < 2:
            await safe_reply(
                message,
                f"Usage: `/{action} <container>`\n\n"
                f"Example: `/{action} radarr`\n"
                f"_Partial names work: /{action} rad → radarr_",
            )
            return

        query = parts[1]
        container, error = resolve_container(state, query)
        container_name = container.name if container else None

        if error:
            await safe_reply(message, error)
            return

        if container_name is None:
            return

        if controller.is_protected(container_name):
            await message.answer(f"🔒 {container_name} is protected and cannot be controlled via Telegram")
            return

        container_info = state.get(container_name)
        status = container_info.status if container_info else "unknown"

        confirm_msg, keyboard = build_confirmation(action, container_name, status)
        await safe_reply(message, confirm_msg, reply_markup=keyboard)

    return handler


def restart_command(
    state: ContainerStateManager,
    controller: ContainerController,
) -> Callable[[Message], Awaitable[None]]:
    """Factory for /restart command handler."""
    return _control_command("restart", state, controller)


def stop_command(
    state: ContainerStateManager,
    controller: ContainerController,
) -> Callable[[Message], Awaitable[None]]:
    """Factory for /stop command handler."""
    return _control_command("stop", state, controller)


WELCOME_TEXT = (
    "👋 *Unraid Monitor is running.*\n\n"
    "Alerts will arrive in this chat.\n"
    "/help lists the commands. /manage opens the dashboard.\n\n"
    "_To start a stopped container: /start <name>_"
)

WELCOME_GROUP_TEXT = (
    "👋 *Unraid Monitor is running.*\n\n"
    "Alerts go to private chats only. Message me directly to receive them.\n"
    "/help lists the commands."
)


def start_command(
    state: ContainerStateManager,
    controller: ContainerController,
) -> Callable[[Message], Awaitable[None]]:
    """Factory for /start: a welcome when bare, a container start with a name.

    Bare /start is the first thing a new user sends (Telegram's Start button
    sends it), and it is what registers their chat for alerts. It used to
    answer with the container usage error.
    """
    container_start = _control_command("start", state, controller)

    async def handler(message: Message) -> None:
        if len((message.text or "").split()) >= 2:
            await container_start(message)
            return
        # AuthMiddleware stores private chats only, so only there is the
        # "alerts will arrive here" promise true.
        private = message.chat.type == "private"
        await safe_reply(message, WELCOME_TEXT if private else WELCOME_GROUP_TEXT)

    return handler


def pull_command(
    state: ContainerStateManager,
    controller: ContainerController,
) -> Callable[[Message], Awaitable[None]]:
    """Factory for /pull command handler."""
    return _control_command("pull", state, controller)


def _confirmation_names(callback: CallbackQuery, name: str) -> bool:
    """Whether the message this button sits on names ``name`` in full.

    Telegram returns the rendered text with the Markdown stripped, so the
    heading from ``build_confirmation()`` reads ``Restart my_app?``.
    """
    message = callback.message
    text = message.text if isinstance(message, Message) else None
    if not isinstance(text, str) or not text:
        return False
    return any(
        token.rstrip("?") == name for line in text.splitlines()[:1] for token in line.split()
    )


async def _show_progress(message: Message, action: str, container_name: str) -> None:
    """Turn the confirmation into a progress line while the action runs."""
    if action == "pull":
        progress = pull_progress_text(container_name)
    else:
        emoji = ACTION_EMOJI.get(action, "⚠️")
        progress = f"{emoji} Executing {action} on {bold_markdown(container_name)}..."
    await safe_edit(message, progress)
    if message.bot:
        await message.bot.send_chat_action(chat_id=message.chat.id, action=ChatAction.TYPING)


def create_ctrl_confirm_callback(
    state: ContainerStateManager,
    controller: ContainerController,
    claims: PromptClaims | None = None,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for control confirmation callback handler.

    *claims* is shared with ``create_ctrl_cancel_callback()``.
    """
    claims = PromptClaims() if claims is None else claims

    async def handler(callback: CallbackQuery) -> None:
        data = callback.data or ""
        # Format: ctrl_confirm:{action}:{container_name}
        parts = data.split(":", 2)
        if len(parts) < 3:
            await callback.answer("Invalid callback data")
            return

        action = parts[1]
        container_name = parts[2]

        if action not in VALID_ACTIONS:
            await callback.answer(f"Unknown action: {action}")
            return

        if container_name.endswith("…"):
            # A long name cut to fit the 64-byte button; resolve it by prefix.
            resolved = resolve_cut_name(container_name, state.get_all_names())
            if resolved is None or not _confirmation_names(callback, resolved):
                # The prefix alone can point at a different container than the
                # one this confirmation was for: the original removed, another
                # long name with the same start added. Act only on the name
                # the user read in the question.
                await callback.answer(f"Could not match that container; use /{action} with its name")
                return
            container_name = resolved

        if not validate_container_name(container_name):
            await callback.answer("Invalid container name")
            return

        if controller.is_protected(container_name):
            await callback.answer(f"🔒 {container_name} is protected")
            return

        earlier = claims.claim(callback, "confirm")
        if earlier is not None:
            await callback.answer(
                "Already on it" if earlier == "confirm" else "This was cancelled. Send the command again"
            )
            return

        # The user has confirmed and the button is spent, so a Telegram failure
        # here must not stop the action: it would leave "Already on it" as the
        # answer to every later tap, with nothing done.
        try:
            await callback.answer()
            if isinstance(callback.message, Message):
                await _show_progress(callback.message, action, container_name)
        except Exception as e:
            logger.warning(f"Could not show progress of {action} on {container_name}: {e}")

        # Execute the action
        if action == "restart":
            result = await controller.restart(container_name)
        elif action == "stop":
            result = await controller.stop(container_name)
        elif action == "start":
            result = await controller.start(container_name)
        elif action == "pull":
            result = await controller.pull_and_recreate(container_name)
        else:
            result = f"❌ Unknown action: {action}"

        # Update with result
        if isinstance(callback.message, Message):
            await safe_edit(callback.message, result)

    return handler


def create_ctrl_cancel_callback(
    claims: PromptClaims | None = None,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for control cancel callback handler.

    *claims* is shared with ``create_ctrl_confirm_callback()``.
    """
    claims = PromptClaims() if claims is None else claims

    async def handler(callback: CallbackQuery) -> None:
        if claims.claim(callback, "cancel") == "confirm":
            await callback.answer("Too late to cancel: already confirmed")
            return
        await callback.answer("Cancelled")
        if isinstance(callback.message, Message):
            await safe_edit(callback.message, "Action cancelled.")

    return handler
