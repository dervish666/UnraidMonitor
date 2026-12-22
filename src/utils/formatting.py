"""Shared formatting utility functions."""

import hashlib
import logging
import re
from datetime import datetime, timedelta
from typing import Any, Iterable, cast

from aiogram.types import InaccessibleMessage, Message, MaybeInaccessibleMessage
from aiogram.exceptions import TelegramBadRequest

from src.alerts.loudness import bot_timezone
from src.constants import MAX_CONTAINER_NAME_LENGTH
from src.utils.telegram_format import strip_html_tags
from src.utils.telegram_retry import markdown_to_plain

logger = logging.getLogger(__name__)

# Valid Docker container name pattern (alphanumeric, dash, underscore, dot, colon)
# Docker allows: [a-zA-Z0-9][a-zA-Z0-9_.-]* but we also allow colons for compose names
_VALID_CONTAINER_NAME = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.:-]*$")


def validate_container_name(name: str) -> bool:
    """Validate that a string looks like a valid container name."""
    if not name or len(name) > MAX_CONTAINER_NAME_LENGTH:
        return False
    return bool(_VALID_CONTAINER_NAME.match(name))


def _plain_fallback(text: str, parse_mode: str | None) -> str:
    """Reduce formatted text to plain text for the parse-failure fallback.

    Markdown goes through the same unescaping as an alert's resend: deleting
    every "_" and keeping the backslash turned ``home\\_assistant`` into
    ``home\\assistant``.
    """
    if parse_mode == "HTML":
        return strip_html_tags(text)
    return markdown_to_plain(text)


async def safe_reply(
    message: "Message | InaccessibleMessage",
    text: str,
    parse_mode: str = "Markdown",
    **kwargs: Any,
) -> Message:
    """Send a formatted message, falling back to plain text on parse failure."""
    try:
        return await message.answer(text, parse_mode=parse_mode, **kwargs)
    except TelegramBadRequest as e:
        if "can't parse entities" in str(e):
            return await message.answer(_plain_fallback(text, parse_mode), **kwargs)
        raise


async def safe_edit(
    message: "Message | MaybeInaccessibleMessage",
    text: str,
    parse_mode: str = "Markdown",
    **kwargs: Any,
) -> Message | bool:
    """Edit a message with formatting, falling back to plain text on parse failure.

    A message the bot can no longer reach (deleted, or too old) arrives as an
    InaccessibleMessage, which has no edit_text; the text goes out as a new
    message instead.
    """
    if isinstance(message, InaccessibleMessage):
        logger.debug("Message is inaccessible; sending the edit as a new message")
        return await safe_reply(message, text, parse_mode=parse_mode, **kwargs)
    target = cast(Message, message)
    try:
        return await target.edit_text(text, parse_mode=parse_mode, **kwargs)
    except TelegramBadRequest as e:
        if "can't parse entities" in str(e):
            return await target.edit_text(_plain_fallback(text, parse_mode), **kwargs)
        if "message is not modified" in str(e):
            # Benign: a Refresh that found nothing changed. The message already
            # shows what we wanted it to.
            logger.debug("Edit skipped: message content unchanged")
            return False
        raise


def format_mute_expiry(expiry: datetime) -> str:
    """Format mute expiry in a human-readable way.

    - Same day: "until 14:30"
    - Tomorrow: "until tomorrow 14:30"
    - Further: "until Feb 26 14:30"
    """
    tz = bot_timezone()
    now = datetime.now(tz)

    # Make expiry timezone-aware if naive
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=tz)
    else:
        expiry = expiry.astimezone(tz)

    time_str = expiry.strftime("%H:%M")

    if expiry.date() == now.date():
        return f"until {time_str}"
    elif expiry.date() == (now + timedelta(days=1)).date():
        return f"until tomorrow {time_str}"
    else:
        return f"until {expiry.strftime('%b %d')} {time_str}"

# Common log timestamp patterns to strip for pattern matching
# Matches: 2026-02-25T11:55:11.548437Z, 2026-02-25 11:55:11,548, [2026-02-25T11:55:11]
_LOG_TIMESTAMP_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}[.,]?\d*Z?\s*"
)


def strip_log_timestamps(line: str) -> str:
    """Strip common timestamp patterns from a log line.

    Removes ISO8601, Python logging, and similar timestamp formats so that
    patterns match future errors regardless of when they occurred.
    """
    return _LOG_TIMESTAMP_RE.sub("", line).strip()


# Patterns to extract a container name from an alert the user replied to.
#
# Telegram hands back `Message.text` with formatting *stripped* -- the markup
# lives in `entities`. So an alert sent as "⚠️ *ERRORS IN:* plex" arrives here
# as "⚠️ ERRORS IN: plex". Patterns therefore match the rendered text, and
# tolerate stray asterisks only so raw-source strings still work in tests.
#
# Two rules earn their keep, both learned the hard way:
#   1. Anchor to the start of a line. Unanchored + case-insensitive "CRASHED"
#      matched "Crashed 4 times in the last 10 minutes" in the body of a
#      restart-loop alert and extracted the container name "4".
#   2. Require the colon, and match the label's real case. Same reason.
# Order matters: RESTART LOOP is checked before CONTAINER CRASHED because both
# alerts come from the same sender and share vocabulary.
_NAME = r"([\w.\\-]+)"
_ALERT_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(rf"^[^\w\n]*\**RESTART LOOP:\**\s+{_NAME}", re.M), "Restart loop alert"),
    (re.compile(rf"^[^\w\n]*\**(?:CONTAINER )?CRASHED:\**\s+{_NAME}", re.M), "Container crash alert"),
    (re.compile(rf"^[^\w\n]*\**ERRORS IN:\**\s+{_NAME}", re.M), "Error alert (container still running with errors)"),
    (re.compile(rf"^[^\w\n]*\**HIGH \w+ USAGE:\**\s+{_NAME}", re.M), "High resource usage alert"),
    (re.compile(rf"^[^\w\n]*\**UNHEALTHY:\**\s+{_NAME}", re.M), "Failing health check alert"),
    (re.compile(rf"^[^\w\n]*\**Auto-heal gave up:\**\s+{_NAME}", re.M), "Auto-heal gave up alert"),
    (re.compile(rf"^[^\w\n]*\**Auto-heal failed:\**\s+{_NAME}", re.M), "Auto-heal failed alert"),
    (re.compile(rf"^[^\w\n]*\**Auto-restarted:\**\s+{_NAME}", re.M), "Auto-heal restart alert"),
    (re.compile(rf"^[^\w\n]*\**Container:\**\s+{_NAME}", re.M), "Container status message"),
]


def extract_alert_container(text: str) -> tuple[str | None, str]:
    """Extract the container name and a description of the alert it came from.

    Args:
        text: The rendered text of the alert being replied to.

    Returns:
        (container_name, alert_description), or (None, "") if nothing matched.
    """
    if not text:
        return None, ""
    for pattern, description in _ALERT_PATTERNS:
        match = pattern.search(text)
        if match:
            # Markdown escapes survive if a caller passes raw source text.
            name = match.group(1).replace("\\", "")
            if name:
                return name, description
    return None, ""


def extract_container_from_alert(text: str) -> str | None:
    """Extract container name from any alert type message.

    Args:
        text: Alert message text.

    Returns:
        Container name if found, None otherwise.
    """
    return extract_alert_container(text)[0]


def format_bytes(bytes_val: int) -> str:
    """Format bytes as human-readable string.

    Args:
        bytes_val: Number of bytes.

    Returns:
        Human-readable string like "1.5GB" or "500MB".
    """
    gb = bytes_val / (1024**3)
    if gb >= 1.0:
        return f"{gb:.1f}GB"
    mb = bytes_val / (1024**2)
    return f"{mb:.0f}MB"


def format_duration_minutes(minutes: int) -> str:
    """Format a duration in minutes to human-readable string."""
    if minutes >= 10080 and minutes % 10080 == 0:
        count, unit = minutes // 10080, "week"
    elif minutes >= 1440:
        count, unit = minutes // 1440, "day"
    elif minutes >= 60:
        count, unit = minutes // 60, "hour"
    else:
        count, unit = minutes, "minute"
    return f"{count} {unit}" if count == 1 else f"{count} {unit}s"


def format_uptime(seconds: int) -> str:
    """Format seconds into human-readable uptime.

    Args:
        seconds: Uptime in seconds.

    Returns:
        Human-readable string like "3d 14h 22m" or "2h 15m" or "45m".
    """
    if seconds < 0:
        return "0m"
    days, remainder = divmod(seconds, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes = remainder // 60

    parts: list[str] = []
    if days > 0:
        parts.append(f"{days}d")
    if hours > 0:
        parts.append(f"{hours}h")
    if minutes > 0 or not parts:
        parts.append(f"{minutes}m")
    return " ".join(parts)


# Telegram message length limit
TELEGRAM_MAX_LENGTH = 4096


def truncate_message(text: str, max_length: int = TELEGRAM_MAX_LENGTH, suffix: str = "\n\n_(truncated)_") -> str:
    """Truncate a message to fit within Telegram's character limit.

    Args:
        text: The message text.
        max_length: Maximum allowed characters (default: 4096).
        suffix: Text appended when truncated.

    Returns:
        The original text if within limit, or truncated text with suffix.
    """
    if len(text) <= max_length:
        return text
    return text[:max_length - len(suffix)] + suffix


def escape_markdown(text: str) -> str:
    """Escape Telegram Markdown V1 special characters.

    Args:
        text: Raw text that may contain *, _, `, [ characters.

    Returns:
        Text with special characters escaped.
    """
    for ch in ("\\", "`", "*", "_", "["):
        text = text.replace(ch, f"\\{ch}")
    return text


_INT_TEXT = re.compile(r"-?[0-9]+")


def parse_int(text: str) -> int | None:
    """An optionally negative ASCII integer, else None.

    ``lstrip("-").isdigit()`` let "--1" through to int(), which raised, and
    isdigit() also accepts characters such as "²" that int() rejects.
    """
    stripped = text.strip()
    return int(stripped) if _INT_TEXT.fullmatch(stripped) else None


_CUT_MARK = "…"
CALLBACK_DATA_LIMIT = 64  # bytes of UTF-8; Telegram rejects the whole message above it


def _cut_bytes(text: str, limit: int) -> str:
    """The longest prefix of *text* within *limit* UTF-8 bytes (never splits a character)."""
    return text.encode("utf-8")[:max(limit, 0)].decode("utf-8", errors="ignore")


def _nbytes(text: str) -> int:
    return len(text.encode("utf-8"))


def fit_callback(prefix: str, name: str, suffix: str = "") -> str:
    """``prefix + name + suffix`` within Telegram's 64-byte limit.

    Fixed fields (prefix, suffix) are kept whole; only the name is cut, and a
    cut name ends with "…" so the handler knows to resolve it by prefix with
    ``resolve_cut_name()``. Telegram rejects the whole message when any
    button's data is over 64 bytes, so one long container or model name used
    to make an alert or picker fail to send at all.
    """
    full = f"{prefix}{name}{suffix}"
    if _nbytes(full) <= CALLBACK_DATA_LIMIT:
        return full
    room = CALLBACK_DATA_LIMIT - _nbytes(prefix) - _nbytes(suffix) - _nbytes(_CUT_MARK)
    data = f"{prefix}{_cut_bytes(name, room)}{_CUT_MARK}{suffix}"
    # Only a fixed part over 64 bytes on its own gets here: a coding error,
    # but a cut button still beats an alert Telegram refuses to deliver.
    return _cut_bytes(data, CALLBACK_DATA_LIMIT)


# A keyed button's stand-in for a name: "#" then name_key(name). Docker names
# cannot contain "#", so a key is never mistaken for a real name.
_KEY_MARK = "#"


def name_key(name: str) -> str:
    """Short stable id for a name (8 hex chars of its sha1), used in buttons."""
    return hashlib.sha1(name.encode("utf-8")).hexdigest()[:8]


def keyed_callback(prefix: str, name: str, suffix: str = "") -> str:
    """``prefix + name + suffix``, or with ``"#" + name_key(name)`` for the name past 64 bytes.

    For a button that acts on a container long after it was sent (Unmute,
    Auto-heal this). A cut name resolves to whichever container shares its
    prefix at tap time, so a stale button could unmute or enrol a different
    long-named container; a key matches only the name it was made from.
    Resolve with ``resolve_keyed_name()``.
    """
    full = f"{prefix}{name}{suffix}"
    if _nbytes(full) <= CALLBACK_DATA_LIMIT:
        return full
    return f"{prefix}{_KEY_MARK}{name_key(name)}{suffix}"


def resolve_keyed_name(value: str, candidates: Iterable[str]) -> str | None:
    """The candidate a ``keyed_callback()`` value names, or None.

    A key matches the one candidate it was made from; any other value must be
    a candidate exactly. A cut name ("abc…", on buttons sent before keys)
    resolves to nothing: it cannot say which of two same-prefix names it meant.
    """
    names = list(candidates)
    if value.startswith(_KEY_MARK):
        matches = [n for n in names if _KEY_MARK + name_key(n) == value]
        return matches[0] if len(matches) == 1 else None
    return value if value in names else None


# What an Ignore Similar button keeps of the error preview before it starts
# cutting the container name instead. After the recent-error buffer ages out
# the preview is the ignore pattern itself, so a few bytes would ignore far
# more than the user picked.
_MIN_PREVIEW_BYTES = 24


def fit_name_and_text(prefix: str, name: str, text: str) -> str:
    """``prefix + name + ":" + text`` within 64 bytes, for the Ignore Similar button.

    The text is cut first, down to ``_MIN_PREVIEW_BYTES``; past that the name
    is cut too (marked with "…" for ``resolve_cut_name()``). Each cut part ends
    in "…". The handler splits on the first colon after the prefix, so the
    name must not contain one; Docker names cannot.
    """
    full = f"{prefix}{name}:{text}"
    if _nbytes(full) <= CALLBACK_DATA_LIMIT:
        return full
    budget = CALLBACK_DATA_LIMIT - _nbytes(prefix) - 1  # the separating colon
    keep_text = min(_nbytes(text), _MIN_PREVIEW_BYTES)
    if _nbytes(name) > budget - keep_text:
        name = _cut_bytes(name, budget - keep_text - _nbytes(_CUT_MARK)) + _CUT_MARK
    room = budget - _nbytes(name)
    if _nbytes(text) > room:
        text = _cut_bytes(text, room - _nbytes(_CUT_MARK)) + _CUT_MARK
    return _cut_bytes(f"{prefix}{name}:{text}", CALLBACK_DATA_LIMIT)


def resolve_cut_name(value: str, candidates: Iterable[str]) -> str | None:
    """The candidate a (possibly cut) callback name refers to, or None.

    An exact name must be a candidate. A cut name ("abc…") resolves only when
    exactly one candidate starts with it. A candidate equal to the stem is not
    one: a name that short would have fit uncut, so "sonarr…" can only mean a
    longer name such as "sonarr-4k-anime", never "sonarr" itself.
    """
    names = list(candidates)
    if not value.endswith(_CUT_MARK):
        return value if value in names else None
    stem = value[: -len(_CUT_MARK)]
    matches = [n for n in names if n.startswith(stem) and n != stem]
    return matches[0] if len(matches) == 1 else None
