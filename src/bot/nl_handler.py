"""Natural language message handler for Telegram bot, and the reply when chat is off."""
import asyncio
import html
import logging
import time
from typing import Any, Awaitable, Callable

from aiogram.enums import ChatAction
from aiogram.filters import BaseFilter
from aiogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton

from src.bot.control_commands import pull_progress_text
from src.constants import NO_CHAT_REPLY_COOLDOWN_SECONDS
from src.utils.formatting import safe_edit, safe_reply, truncate_message
from src.utils.telegram_format import markdown_to_telegram_html

logger = logging.getLogger(__name__)

# What plain text gets when there is no chat handler. Without one the bot
# used to say nothing at all, which reads as the bot being down.
NO_CHAT_NO_AI = (
    "💬 Chat needs an AI provider (Anthropic, OpenAI or Ollama), and none was "
    "available when the bot started. Alerts and commands work without one, "
    "and /help lists them."
)
NO_CHAT_NO_DOCKER = (
    "💬 Chat needs Docker access, which this bot was started without. "
    "/help lists the commands that work now."
)
# The pruning point for the per-user reply times. Only allowed users reach
# the handler, so this is never hit in practice; it bounds the dict anyway.
_NO_CHAT_TRACKED_MAX = 100


class NLFilter(BaseFilter):
    """Filter that matches non-command text messages."""

    async def __call__(self, message: Message) -> bool:
        if message.text is None:
            return False
        text = message.text.strip()
        if not text:
            return False
        if text.startswith("/"):
            return False
        return True


_VALID_ACTIONS = frozenset({"restart", "stop", "start", "pull"})


def _message_ref(callback: Any) -> tuple[int | None, int | None]:
    msg = getattr(callback, "message", None)
    chat = getattr(msg, "chat", None)
    chat_id = getattr(chat, "id", None)
    message_id = getattr(msg, "message_id", None)
    return (
        chat_id if isinstance(chat_id, int) else None,
        message_id if isinstance(message_id, int) else None,
    )


async def _show_typing(message: Message) -> None:
    bot = getattr(message, "bot", None)
    if bot is None:
        return
    try:
        await bot.send_chat_action(chat_id=message.chat.id, action=ChatAction.TYPING)
    except Exception as e:
        logger.debug(f"Could not show typing: {e}")


def create_nl_handler(processor: Any) -> Callable[[Message], Awaitable[None]]:
    """Create a message handler for natural language queries.

    Args:
        processor: NLProcessor instance

    Returns:
        Async handler function for aiogram
    """
    async def handler(message: Message) -> None:
        if message.text is None or message.from_user is None:
            return

        user_id = message.from_user.id
        text = message.text.strip()

        logger.debug(f"NL query from {user_id}: {text[:50]}...")

        # Beside the processing, never ahead of it: process() retires the last
        # confirmation, and a slow Telegram kept that one's button live.
        typing = asyncio.create_task(_show_typing(message))
        try:
            result = await processor.process(user_id=user_id, message=text)
        finally:
            typing.cancel()

        # The LLM returns CommonMark Markdown; render it as Telegram HTML so
        # bold/italic/headings display instead of leaking literal '*' characters.
        # Truncate after conversion so the final HTML stays within Telegram's
        # length limit (a cut tag degrades to plain text via safe_reply).
        html_response = truncate_message(
            markdown_to_telegram_html(result.response),
            suffix="\n\n<i>(truncated)</i>",
        )

        reply_markup = None
        pending = result.pending_action
        if pending:
            verb = pending.action.capitalize()
            # The model's prose can say anything; this line and the button are
            # written by the bot from the action that will actually run.
            html_response += (
                f"\n\n<b>Confirm:</b> {html.escape(pending.action)} "
                f"<code>{html.escape(pending.container)}</code>"
            )
            reply_markup = InlineKeyboardMarkup(inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=f"✅ {verb} {pending.container}"[:60],
                        callback_data=f"nl_confirm:{pending.token}",
                    ),
                    InlineKeyboardButton(
                        text="❌ Cancel",
                        callback_data=f"nl_cancel:{pending.token}",
                    ),
                ]
            ])

        sent = await safe_reply(
            message, html_response, parse_mode="HTML", reply_markup=reply_markup
        )
        sent_chat = getattr(getattr(sent, "chat", None), "id", None)
        sent_id = getattr(sent, "message_id", None)
        if pending and isinstance(sent_chat, int) and isinstance(sent_id, int):
            processor.bind_action(user_id, pending.token, sent_chat, sent_id)

    return handler


def create_nl_confirm_callback(processor: Any, controller: Any) -> Callable[[Any], Awaitable[None]]:
    """Create callback handler for NL confirmation buttons.

    Args:
        processor: NLProcessor instance (for memory access)
        controller: ContainerController instance

    Returns:
        Async callback handler for aiogram
    """
    async def handler(callback: Any) -> None:
        if callback.data is None or callback.from_user is None:
            return

        # nl_confirm:<token>. The token names a pending action held server
        # side; the button carries no action or container a client could forge.
        token = callback.data.split(":", 1)[1]
        chat_id, message_id = _message_ref(callback)
        pending = processor.claim_action(callback.from_user.id, token, chat_id, message_id)
        if pending is None:
            await callback.answer("This confirmation has expired or was already used.")
            return
        action, container = pending.action, pending.container
        if action not in _VALID_ACTIONS:
            await callback.answer("Invalid action")
            return

        # Check if container is protected
        if controller.is_protected(container):
            result = f"❌ {container} is a protected container and cannot be controlled via Telegram."
            if callback.message:
                await callback.message.edit_text(result)
            await callback.answer()
            return

        # Answer before running: a pull can take minutes, long after Telegram
        # stops accepting an answer to this callback.
        await callback.answer()

        if action == "pull" and callback.message:
            # Same note as the button path: the wait is the new container
            # proving it stays up, not the bot hanging.
            await safe_edit(callback.message, pull_progress_text(container))
            bot = getattr(callback.message, "bot", None)
            chat_id, _ = _message_ref(callback)
            if bot is not None and chat_id is not None:
                await bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)

        # Execute the action
        try:
            if action == "restart":
                result = await controller.restart(container)
            elif action == "stop":
                result = await controller.stop(container)
            elif action == "start":
                result = await controller.start(container)
            elif action == "pull":
                result = await controller.pull_and_recreate(container)
            else:
                result = f"Unknown action: {action}"
        except Exception as e:
            logger.error(f"Action {action} on {container} failed: {e}")
            result = f"Failed to {action} {container}: unexpected error"

        # Update the message
        if callback.message:
            await callback.message.edit_text(result)

    return handler


def create_no_chat_handler(
    chat_configured: bool,
    show_manage: bool = False,
    cooldown_seconds: float = NO_CHAT_REPLY_COOLDOWN_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> Callable[[Message], Awaitable[None]]:
    """Reply to plain text when there is no NL chat handler to take it.

    Args:
        chat_configured: True when an AI provider exists but chat was not
            registered (no Docker), so the note names the real reason.
        show_manage: Offer the /manage dashboard button. Pass True only when
            the manage:back handler is registered, or the button does nothing.
        cooldown_seconds: One reply per user per window. A reply Telegram
            refused does not start the window, so the next message gets one.
        clock: Monotonic time source, swapped in tests.
    """
    text = NO_CHAT_NO_DOCKER if chat_configured else NO_CHAT_NO_AI
    markup = None
    if show_manage:
        markup = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="📊 Open /manage", callback_data="manage:back"),
        ]])
    last_reply: dict[int, float] = {}

    async def handler(message: Message) -> None:
        if message.from_user is None:
            return
        user_id = message.from_user.id
        now = clock()
        last = last_reply.get(user_id)
        if last is not None and now - last < cooldown_seconds:
            logger.debug(f"No-chat note to {user_id} skipped, sent {now - last:.0f}s ago")
            return
        if len(last_reply) >= _NO_CHAT_TRACKED_MAX:
            for uid in [u for u, t in last_reply.items() if now - t >= cooldown_seconds]:
                del last_reply[uid]
        await safe_reply(message, text, reply_markup=markup)
        last_reply[user_id] = now

    return handler


def create_nl_cancel_callback(processor: Any) -> Callable[[Any], Awaitable[None]]:
    """Create callback handler for NL cancel buttons.

    Args:
        processor: NLProcessor instance (for memory access)

    Returns:
        Async callback handler for aiogram
    """
    async def handler(callback: Any) -> None:
        if callback.from_user is None:
            return

        data = callback.data or ""
        token = data.split(":", 1)[1] if ":" in data else ""
        chat_id, message_id = _message_ref(callback)
        if processor.claim_action(callback.from_user.id, token, chat_id, message_id) is None:
            await callback.answer("Nothing to cancel.")
            return

        if callback.message:
            await callback.message.edit_text("Action cancelled.")
        await callback.answer()

    return handler
