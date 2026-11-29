"""Diagnose command handler: Docker's facts, plus an AI analysis when a provider is set up."""

import html
import logging
import re
from datetime import datetime, timezone
from typing import Callable, Awaitable

from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.enums import ChatAction

from src.bot.control_commands import resolve_container
from src.constants import (
    DIAGNOSE_FACTS_ERROR_CHARS,
    DIAGNOSE_FACTS_LOG_CHARS,
    DIAGNOSE_FACTS_LOG_LINES,
)
from src.state import ContainerStateManager
from src.services.diagnostic import DiagnosticContext, DiagnosticService
from src.utils.formatting import extract_alert_container, fit_callback, format_uptime, safe_reply
from src.utils.sanitize import redact_secrets
from src.utils.telegram_format import markdown_to_telegram_html

logger = logging.getLogger(__name__)

# Terminal colour codes and other escape sequences that containers write to
# their logs. Telegram shows them as junk characters.
_ANSI_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)?|[@-_])")
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def diagnosis_keyboard(container_name: str, details: bool = True) -> InlineKeyboardMarkup:
    """The buttons under a diagnosis: More Details (AI only), Restart, Logs.

    Shared by /diagnose and the Diagnose button on alerts. The alert button's
    reply asked "Want more details?" with no button to say yes. Without a
    provider there is no detailed analysis to ask for, so More Details is
    left off rather than offered and refused.
    """
    first_row = [
        InlineKeyboardButton(text="🔄 Restart", callback_data=fit_callback("restart:", container_name)),
    ]
    if details:
        first_row.insert(0, InlineKeyboardButton(
            text="📋 More Details", callback_data=fit_callback("diag_details:", container_name),
        ))
    return InlineKeyboardMarkup(inline_keyboard=[
        first_row,
        [
            InlineKeyboardButton(text="📋 Logs", callback_data=fit_callback("logs:", container_name, ":50")),
        ],
    ])


def display_log_tail(logs: str, lines: int, max_chars: int) -> str:
    """The last *lines* of a log, safe to show in chat.

    Escape sequences and control characters go first, so a colour code in
    the middle of ``password=...`` cannot hide it from the redaction. Then
    credentials are redacted over the whole text before anything is cut, so
    a cut can never leave half a secret the patterns no longer recognise.
    """
    text = _ANSI_ESCAPE.sub("", logs)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _CONTROL_CHARS.sub("", text)
    text = redact_secrets(text)
    kept = text.split("\n")
    while kept and not kept[-1].strip():
        kept.pop()
    tail = "\n".join(kept[-lines:]) if lines > 0 else ""
    if len(tail) > max_chars:
        tail = "…" + tail[-(max_chars - 1):]
    return tail


def _ago(moment: datetime | None) -> str:
    if moment is None:
        return ""
    seconds = int((datetime.now(timezone.utc) - moment).total_seconds())
    return f"{format_uptime(seconds)} ago" if seconds >= 0 else ""


def _state_line(context: DiagnosticContext) -> str:
    """What Docker says the container is doing, without reading anything into it.

    An exit code is reported as a number and nothing more: 137 is a SIGKILL
    from anyone (docker stop, a watchdog, the kernel), so naming a cause from
    it would be a guess dressed up as a diagnosis.
    """
    if context.running:
        if context.uptime_seconds is not None:
            return f"running, up {format_uptime(context.uptime_seconds)}"
        return "running"
    if context.status == "exited":
        line = "exited" if context.exit_code is None else f"exited with code {context.exit_code}"
        ago = _ago(context.finished_at)
        return f"{line}, {ago}" if ago else line
    if context.status == "restarting":
        return "restarting"
    if context.status == "created":
        return "created, never started"
    return html.escape(context.status or "unknown")


def render_facts_html(context: DiagnosticContext, log_lines: int = DIAGNOSE_FACTS_LOG_LINES) -> str:
    """A diagnosis without AI: Docker's own record of the container and its last log lines.

    Telegram HTML. Every value from Docker is escaped, and the log tail and
    Docker's error string are redacted first. Out of memory is claimed only
    when Docker set its OOMKilled flag.
    """
    lines = [f"<b>Diagnosis: {html.escape(context.container_name)}</b>", ""]
    lines.append(f"<b>State:</b> {_state_line(context)}")
    if context.health_status:
        lines.append(f"<b>Health check:</b> {html.escape(context.health_status)}")
    if context.oom_killed:
        lines.append("<b>Out of memory:</b> yes, Docker records that the kernel killed it (OOMKilled)")
    if context.restart_count:
        lines.append(f"<b>Restarts by Docker:</b> {context.restart_count}")
    if context.state_error:
        error = redact_secrets(context.state_error)
        if len(error) > DIAGNOSE_FACTS_ERROR_CHARS:
            error = error[:DIAGNOSE_FACTS_ERROR_CHARS] + "…"
        lines.append(f"<b>Docker error:</b> {html.escape(error)}")
    if context.restart_policy:
        lines.append(f"<b>Restart policy:</b> {html.escape(context.restart_policy)}")
    lines.append(f"<b>Image:</b> <code>{html.escape(context.image)}</code>")
    if context.alert_context:
        lines.append(f"<b>Alert:</b> {html.escape(context.alert_context)}")

    lines.append("")
    if context.logs == "(logs unavailable)":
        lines.append("<i>Docker did not return the logs.</i>")
    else:
        tail = display_log_tail(context.logs, log_lines, DIAGNOSE_FACTS_LOG_CHARS)
        if tail:
            shown = len(tail.split("\n"))
            lines.append(f"<b>Last {shown} log line{'s' if shown != 1 else ''}</b> (credentials hidden)")
            lines.append(f"<pre>{html.escape(tail, quote=False)}</pre>")
        else:
            lines.append("<i>No log output.</i>")

    lines.append("")
    lines.append(
        "<i>These are Docker's own records. For an AI reading of the logs, "
        "add an Anthropic or OpenAI API key, or point OLLAMA_HOST at an Ollama server.</i>"
    )
    return "\n".join(lines)


async def diagnosis_reply(
    diagnostic_service: DiagnosticService,
    context: DiagnosticContext,
    container_name: str,
    user_id: int,
    ai: bool,
    log_lines: int = DIAGNOSE_FACTS_LOG_LINES,
) -> tuple[str, InlineKeyboardMarkup]:
    """The reply to /diagnose or the Diagnose button, as (Telegram HTML, keyboard).

    With a provider, the AI analysis as before, stored for More Details.
    Without one, Docker's facts and a log tail, which every install can use.
    """
    if not ai:
        return (
            render_facts_html(context, log_lines=log_lines),
            diagnosis_keyboard(container_name, details=False),
        )

    analysis = await diagnostic_service.analyze(context)
    context.brief_summary = analysis
    diagnostic_service.store_context(user_id, context)

    # analysis is LLM Markdown; render the whole reply as Telegram HTML.
    response = (
        f"<b>Diagnosis: {html.escape(container_name)}</b>\n\n"
        f"{markdown_to_telegram_html(analysis)}"
    )
    return response, diagnosis_keyboard(container_name)


def _extract_from_reply(reply_message: Message) -> tuple[str | None, str]:
    """Extract container name and alert context from an alert message.

    Shares one pattern list with /mute and /ignore (`utils.formatting`). The
    copy that used to live here required literal asterisks, which Telegram
    strips before handing `Message.text` back, so reply-to-alert /diagnose
    only ever worked on resource alerts.
    """
    if not reply_message or not reply_message.text:
        return None, ""

    return extract_alert_container(reply_message.text)


def diagnose_command(
    state: ContainerStateManager,
    diagnostic_service: DiagnosticService,
    max_lines: int = 500,
) -> Callable[[Message], Awaitable[None]]:
    """Factory for /diagnose command handler."""

    async def handler(message: Message) -> None:
        if not message.from_user:
            return
        text = message.text or ""
        parts = text.strip().split()
        user_id = message.from_user.id

        container_name = None
        alert_context = ""
        lines = 50

        # Check for explicit container name in command
        if len(parts) >= 2:
            container_name = parts[1]

            # Check for optional line count
            if len(parts) >= 3:
                try:
                    lines = int(parts[2])
                    lines = min(lines, max_lines)
                except ValueError:
                    pass

        # If no container name, try to extract from reply
        if not container_name and message.reply_to_message:
            container_name, alert_context = _extract_from_reply(message.reply_to_message)

        # If still no container name, show usage
        if not container_name:
            await safe_reply(
                message,
                "Usage: `/diagnose <container> [lines]`\n\n"
                "Or reply to an alert with `/diagnose`",
            )
            return

        container, error = resolve_container(state, container_name)
        if container is None:
            await safe_reply(message, error or "")
            return

        actual_name = container.name
        ai = diagnostic_service.has_ai()

        # Only the AI path is slow enough to need a "working on it" note.
        if ai:
            if message.bot:
                await message.bot.send_chat_action(chat_id=message.chat.id, action=ChatAction.TYPING)
            await message.answer(f"Analyzing {actual_name}...")

        # Gather context with alert info
        context = await diagnostic_service.gather_context(
            actual_name, lines=lines, alert_context=alert_context,
        )
        if not context:
            await message.answer(f"Could not get container info for '{actual_name}'")
            return

        response, keyboard = await diagnosis_reply(
            diagnostic_service, context, actual_name, user_id, ai,
            log_lines=min(lines, DIAGNOSE_FACTS_LOG_LINES),
        )
        await safe_reply(message, response, parse_mode="HTML", reply_markup=keyboard)

    return handler


def diag_details_callback(
    diagnostic_service: DiagnosticService,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for diagnosis details callback handler."""

    async def handler(callback: CallbackQuery) -> None:
        if not callback.from_user:
            await callback.answer("Could not identify user")
            return

        user_id = callback.from_user.id

        if not diagnostic_service.has_pending(user_id):
            await callback.answer("No pending diagnosis. Run /diagnose first.")
            return

        await callback.answer()

        if isinstance(callback.message, Message):
            if callback.message.bot:
                await callback.message.bot.send_chat_action(chat_id=callback.message.chat.id, action=ChatAction.TYPING)

        details = await diagnostic_service.get_details(user_id)
        if details:
            response = f"<b>Detailed Analysis</b>\n\n{markdown_to_telegram_html(details)}"
            if isinstance(callback.message, Message):
                await safe_reply(callback.message, response, parse_mode="HTML")
        else:
            if callback.message:
                await callback.message.answer("Could not generate detailed analysis.")

    return handler
