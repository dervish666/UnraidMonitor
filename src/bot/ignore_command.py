import asyncio
import logging
import time
from typing import Any, Callable, Awaitable, Iterable, TYPE_CHECKING, cast

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, MaybeInaccessibleMessage, Message,
)

from src.utils.formatting import (
    escape_markdown, extract_container_from_alert, format_uptime, safe_edit, safe_reply,
    strip_log_timestamps, truncate_message, resolve_cut_name,
)
from src.constants import IGNORE_ANALYSIS_CONCURRENCY
from src.utils.sanitize import redact_secrets
from src.alerts.severity import bold_markdown

if TYPE_CHECKING:
    from src.alerts.recent_errors import RecentErrorsBuffer
    from src.alerts.ignore_manager import IgnoreManager
    from src.analysis.pattern_analyzer import PatternAnalyzer

logger = logging.getLogger(__name__)

# TTL for pending selections (10 minutes)
_SELECTION_TTL = 600


class IgnoreSelectionState:
    """Shared state for ignore selections across handlers."""

    def __init__(self) -> None:
        # user_id -> (timestamp, container, errors, selected_indices)
        self.pending_selections: dict[int, tuple[float, str, list[str], set[int]]] = {}

    def has_pending(self, user_id: int) -> bool:
        entry = self.pending_selections.get(user_id)
        if entry is None:
            return False
        if time.monotonic() - entry[0] > _SELECTION_TTL:
            del self.pending_selections[user_id]
            return False
        return True

    def get_pending(self, user_id: int) -> tuple[str, list[str]] | None:
        entry = self.pending_selections.get(user_id)
        if entry is None:
            return None
        if time.monotonic() - entry[0] > _SELECTION_TTL:
            del self.pending_selections[user_id]
            return None
        return entry[1], entry[2]

    def get_selected(self, user_id: int) -> set[int]:
        """Get the set of selected indices for this user."""
        entry = self.pending_selections.get(user_id)
        if entry is None:
            return set()
        if time.monotonic() - entry[0] > _SELECTION_TTL:
            del self.pending_selections[user_id]
            return set()
        return entry[3]

    def toggle_selection(self, user_id: int, index: int) -> None:
        """Toggle a single index in the user's selection."""
        entry = self.pending_selections.get(user_id)
        if entry is None:
            return
        selected = entry[3]
        if index in selected:
            selected.discard(index)
        else:
            selected.add(index)

    def select_all(self, user_id: int) -> None:
        """Select all or deselect all (toggles between all-selected and none)."""
        entry = self.pending_selections.get(user_id)
        if entry is None:
            return
        errors = entry[2]
        selected = entry[3]
        all_indices = set(range(len(errors)))
        if selected == all_indices:
            selected.clear()
        else:
            selected.clear()
            selected.update(all_indices)

    def set_pending(self, user_id: int, container: str, errors: list[str]) -> None:
        self._cleanup()
        self.pending_selections[user_id] = (time.monotonic(), container, errors, set())

    def clear_pending(self, user_id: int) -> None:
        self.pending_selections.pop(user_id, None)

    def _cleanup(self) -> None:
        """Remove expired entries."""
        now = time.monotonic()
        expired = [uid for uid, entry in self.pending_selections.items() if now - entry[0] > _SELECTION_TTL]
        for uid in expired:
            del self.pending_selections[uid]


def _answerable(message: "MaybeInaccessibleMessage") -> Message:
    """The button's message, typed for safe_reply.

    An alert over 48 hours old arrives as InaccessibleMessage, which still has
    answer() (all safe_reply calls), so a reply to an old alert keeps working.
    """
    return cast(Message, message)


def _build_ignore_keyboard(errors: list[str], selected: set[int]) -> InlineKeyboardMarkup:
    """Build inline keyboard with toggle buttons for error selection.

    Toggle buttons shown in rows of 4, plus Select All, Done, and Cancel.
    """
    buttons: list[list[InlineKeyboardButton]] = []

    # Toggle buttons in rows of 4
    row: list[InlineKeyboardButton] = []
    for i, _error in enumerate(errors):
        check = "\u2611" if i in selected else "\u2610"  # ☑ or ☐
        row.append(InlineKeyboardButton(
            text=f"{check} {i + 1}",
            callback_data=f"ign_toggle:{i}",
        ))
        if len(row) == 4:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)

    # Select All / Deselect All
    all_selected = selected == set(range(len(errors)))
    all_label = "Deselect All" if all_selected else "Select All"
    buttons.append([InlineKeyboardButton(text=all_label, callback_data="ign_all")])

    # Done + Cancel row
    buttons.append([
        InlineKeyboardButton(text="\u2705 Ignore Selected", callback_data="ign_done"),
        InlineKeyboardButton(text="\u274c Cancel", callback_data="ign_cancel"),
    ])

    return InlineKeyboardMarkup(inline_keyboard=buttons)


def ignore_command(
    recent_buffer: "RecentErrorsBuffer",
    ignore_manager: "IgnoreManager",
    selection_state: "IgnoreSelectionState",
) -> Callable[[Message], Awaitable[None]]:
    """Factory for /ignore command handler."""

    async def handler(message: Message) -> None:
        if not message.from_user:
            return
        user_id = message.from_user.id

        # Must be replying to an error alert
        if not message.reply_to_message or not message.reply_to_message.text:
            await message.answer("Reply to an error alert to ignore errors from it.")
            return

        reply_text = message.reply_to_message.text

        # Extract container from alert
        container = extract_container_from_alert(reply_text)
        if not container:
            await message.answer("Can only ignore errors from error alerts. Reply to a \u26a0\ufe0f ERRORS IN message.")
            return

        # Get recent errors for this container
        recent_errors = recent_buffer.get_recent(container)

        if not recent_errors:
            await message.answer(f"No recent errors found for {container}.")
            return

        # The buffer keeps lines raw so a chosen one still matches the log.
        # What the chat sees is redacted, as the log-error alert is, and
        # escaped: a traceback underscore or backtick broke the parse and the
        # command failed with nothing shown.
        window = format_uptime(recent_buffer.max_age_seconds)
        lines = [f"\U0001f507 {bold_markdown(f'Recent errors in {container}')} (last {window}):\n"]
        for i, error in enumerate(recent_errors, 1):
            shown = redact_secrets(error)
            display = shown[:80] + "..." if len(shown) > 80 else shown
            lines.append(f"`{i}.` {escape_markdown(display)}")

        # Store pending selection (with empty selected set)
        selection_state.set_pending(user_id, container, recent_errors)

        keyboard = _build_ignore_keyboard(recent_errors, set())

        await safe_reply(
            message,
            truncate_message("\n".join(lines)),
            reply_markup=keyboard,
        )

    return handler


def ignore_toggle_callback(
    selection_state: "IgnoreSelectionState",
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for ignore toggle button callback (ign_toggle:{index})."""

    async def handler(callback: CallbackQuery) -> None:
        user_id = callback.from_user.id if callback.from_user else 0

        if not selection_state.has_pending(user_id):
            await callback.answer("Selection expired. Use /ignore again.")
            return

        data = callback.data or ""
        parts = data.split(":", 1)
        if len(parts) < 2:
            await callback.answer("Invalid callback data")
            return

        try:
            index = int(parts[1])
        except ValueError:
            await callback.answer("Invalid callback data")
            return

        pending = selection_state.get_pending(user_id)
        if not pending:
            await callback.answer("Selection expired.")
            return

        _container, errors = pending

        if index < 0 or index >= len(errors):
            await callback.answer("Invalid selection")
            return

        selection_state.toggle_selection(user_id, index)
        selected = selection_state.get_selected(user_id)

        # Update keyboard only (don't change message text)
        keyboard = _build_ignore_keyboard(errors, selected)
        await callback.answer()
        if isinstance(callback.message, Message):
            try:
                await callback.message.edit_reply_markup(reply_markup=keyboard)
            except TelegramBadRequest:
                pass  # Ignore if message hasn't changed

    return handler


def ignore_all_callback(
    selection_state: "IgnoreSelectionState",
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for ignore select-all button callback (ign_all)."""

    async def handler(callback: CallbackQuery) -> None:
        user_id = callback.from_user.id if callback.from_user else 0

        if not selection_state.has_pending(user_id):
            await callback.answer("Selection expired. Use /ignore again.")
            return

        pending = selection_state.get_pending(user_id)
        if not pending:
            await callback.answer("Selection expired.")
            return

        _container, errors = pending

        selection_state.select_all(user_id)
        selected = selection_state.get_selected(user_id)

        keyboard = _build_ignore_keyboard(errors, selected)
        await callback.answer()
        if isinstance(callback.message, Message):
            try:
                await callback.message.edit_reply_markup(reply_markup=keyboard)
            except Exception:
                pass

    return handler


def ignore_done_callback(
    ignore_manager: "IgnoreManager",
    selection_state: "IgnoreSelectionState",
    pattern_analyzer: "PatternAnalyzer | None" = None,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for ignore done button callback (ign_done)."""

    async def handler(callback: CallbackQuery) -> None:
        user_id = callback.from_user.id if callback.from_user else 0

        if not selection_state.has_pending(user_id):
            await callback.answer("Selection expired. Use /ignore again.")
            return

        pending = selection_state.get_pending(user_id)
        if not pending:
            await callback.answer("Selection expired.")
            return

        container, errors = pending
        selected = selection_state.get_selected(user_id)

        if not selected:
            await callback.answer("No errors selected. Toggle some first.")
            return

        # Clear pending state
        selection_state.clear_pending(user_id)

        # Answered before the model runs: Telegram drops a callback left
        # waiting, and answering it then raised after the ignores were saved.
        await callback.answer("Working out patterns…" if pattern_analyzer else None)

        chosen = [errors[i] for i in sorted(selected)]
        results: list[Any] = [None] * len(chosen)
        if pattern_analyzer is not None:
            # A few at a time: one after another, ten errors took a minute.
            limit = asyncio.Semaphore(IGNORE_ANALYSIS_CONCURRENCY)

            async def analyze(error: str) -> Any:
                async with limit:
                    return await pattern_analyzer.analyze_error(
                        container=container, error_message=error, recent_logs=[],
                    )

            results = await asyncio.gather(*(analyze(error) for error in chosen))

        added: list[tuple[str, str]] = []
        with ignore_manager.batch_updates():
            for error, result in zip(chosen, results):
                if result:
                    success, msg = ignore_manager.add_ignore_pattern(
                        container=container,
                        pattern=result["pattern"],
                        match_type=result["match_type"],
                        explanation=result["explanation"],
                    )
                    if success:
                        added.append((result["pattern"], result["explanation"]))
                    elif msg != "Pattern already exists":
                        logger.warning(f"Failed to add pattern for {container}: {msg}")
                    continue

                # Fallback to simple substring
                if ignore_manager.add_ignore(container, error):
                    added.append((error, ""))

        if added:
            lines = [f"\u2705 {bold_markdown(f'Ignored for {container}:')}\n"]
            for pattern, explanation in added:
                shown = redact_secrets(pattern)
                display = shown[:60] + "..." if len(shown) > 60 else shown
                lines.append(f"  \u2022 `{display}`")
                if explanation:
                    # Plain, not italic: V1 reads no escapes inside an entity,
                    # so an underscore in the text broke the whole reply.
                    lines.append(f"    {escape_markdown(explanation)}")
            text = "\n".join(lines)
        else:
            text = "Those errors are already ignored."

        if callback.message:
            await safe_edit(callback.message, text, reply_markup=None)

    return handler


def ignore_cancel_callback(
    selection_state: "IgnoreSelectionState",
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for ignore cancel button callback (ign_cancel)."""

    async def handler(callback: CallbackQuery) -> None:
        user_id = callback.from_user.id if callback.from_user else 0
        selection_state.clear_pending(user_id)
        await callback.answer()
        if callback.message:
            await safe_edit(callback.message, "Cancelled.", reply_markup=None)

    return handler


def ignores_command(
    ignore_manager: "IgnoreManager",
) -> Callable[[Message], Awaitable[None]]:
    """Factory for /ignores command handler."""

    async def handler(message: Message) -> None:
        # Collect all ignores across containers
        all_containers: set[str] = set()

        # Get containers from config ignores
        all_containers.update(ignore_manager._config_ignores.keys())

        # Get containers from runtime ignores
        all_containers.update(ignore_manager._runtime_ignores.keys())

        if not all_containers:
            await message.answer("\U0001f507 No ignored errors configured.\n\nUse /ignore to add some.")
            return

        lines = ["\U0001f507 Ignored Errors\n"]

        for container in sorted(all_containers):
            ignores = ignore_manager.get_all_ignores(container)
            if ignores:
                lines.append(f"{container} ({len(ignores)}):")
                for pattern, source, explanation in ignores:
                    # A pattern is a copy of a log line and can hold the
                    # credential it printed, so redact it before cutting.
                    shown = redact_secrets(pattern)
                    display = shown[:50] + "..." if len(shown) > 50 else shown
                    source_tag = " (config)" if source == "config" else ""
                    lines.append(f"  * {display}{source_tag}")
                    if explanation:
                        lines.append(f"    ({redact_secrets(explanation)})")
                lines.append("")

        lines.append("Use /ignore to add more")

        # Don't use Markdown - patterns may contain special characters
        await message.answer(truncate_message("\n".join(lines), suffix="\n\n(truncated)"))

    return handler


def ignore_similar_callback(
    ignore_manager: "IgnoreManager",
    pattern_analyzer: "PatternAnalyzer | None",
    recent_errors_buffer: "RecentErrorsBuffer",
    known_names: "Callable[[], Iterable[str]] | None" = None,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Factory for ignore similar button callback handler.

    *known_names* is the pool a container name cut to fit the button
    (``fit_name_and_text``) resolves against.
    """

    async def handler(callback: CallbackQuery) -> None:
        data = callback.data or ""
        parts = data.split(":", 2)
        if len(parts) < 3:
            await callback.answer("Invalid callback data")
            return

        _, container, error_preview = parts
        if container.endswith("…"):
            resolved = resolve_cut_name(container, known_names() if known_names else [])
            if resolved is None:
                await callback.answer("Name too long for this button; use /ignore with the full name")
                return
            container = resolved
        # A cut preview ends with "…", which appears in no log line: drop it
        # or the lookup cannot match.
        preview_was_cut = error_preview.endswith("…")
        error_preview = error_preview.removesuffix("…")

        # Get full error from recent buffer
        # The preview has timestamps stripped (done in send_log_error_alert),
        # so strip timestamps from buffer entries too when comparing
        recent = recent_errors_buffer.get_recent(container)
        full_error = None
        for error in recent:
            # The alert redacted credentials before building the preview.
            if redact_secrets(strip_log_timestamps(error)).startswith(error_preview):
                full_error = error
                break

        if not full_error:
            if preview_was_cut:
                # The button keeps as little as 24 bytes of the line. Saving
                # that as the pattern would ignore every error starting the
                # same way, far more than the one the user picked.
                await callback.answer()
                if callback.message:
                    await safe_reply(
                        _answerable(callback.message),
                        f"⏳ This alert for {escape_markdown(container)} is too old to match "
                        "exactly. Its full error line has aged out of the recent errors, "
                        "and the button holds only the start of it, which would ignore "
                        "more than this error.\n\nWhen it shows up again, tap Ignore "
                        "Similar on the new alert, or reply /ignore to it to pick lines.",
                    )
                return
            full_error = error_preview

        # Analyze with AI if available. Answered first: Telegram drops a
        # callback left waiting on a slow model, and a late answer raises.
        if pattern_analyzer:
            await callback.answer("Working out a pattern…")
            result = await pattern_analyzer.analyze_error(
                container=container,
                error_message=full_error,
                recent_logs=recent,
            )

            if result:
                success, msg = ignore_manager.add_ignore_pattern(
                    container=container,
                    pattern=result["pattern"],
                    match_type=result["match_type"],
                    explanation=result["explanation"],
                )
                if success:
                    if callback.message:
                        # The pattern is a literal cut from the log line, so it
                        # can carry the same credential the alert redacted.
                        shown = redact_secrets(result["pattern"])
                        display = shown[:60] + "..." if len(shown) > 60 else shown
                        await safe_reply(
                            _answerable(callback.message),
                            f"\u2705 Ignoring: {escape_markdown(result['explanation'])}\n"
                            f"Pattern: `{display}`",
                        )
                elif callback.message:
                    await safe_reply(
                        _answerable(callback.message), f"Nothing added: {escape_markdown(msg)}",
                    )
                return

        # Fallback to substring — strip timestamps so the pattern matches
        # future errors regardless of when they occur
        pattern = strip_log_timestamps(full_error)
        if not ignore_manager.add_ignore(container, pattern):
            refused = "Already ignored, or nothing to match on"
            if not pattern_analyzer:
                await callback.answer(refused)
            elif callback.message:
                await safe_reply(_answerable(callback.message), refused)
            return
        shown = redact_secrets(pattern)
        display = shown[:60] + "..." if len(shown) > 60 else shown
        if callback.message:
            await safe_reply(_answerable(callback.message), f"\u2705 Ignoring: `{display}`")
        if not pattern_analyzer:
            await callback.answer("Added to ignore list")

    return handler
