"""Input sanitization utilities for AI prompt injection prevention."""

import base64
import re
import unicodedata
from typing import Callable


# Pre-compile patterns for performance
_INJECTION_PATTERNS = [
    # Attempts to add new instructions
    (re.compile(r"(?i)\b(ignore|disregard|forget)\s+(all\s+)?(previous|above|prior)\s+(instructions?|context|prompts?)"), "[FILTERED]"),
    # Attempts to impersonate system prompts
    (re.compile(r"(?i)^(system|assistant|human|user):\s*", re.MULTILINE), "data: "),
    # Attempts to create new roles
    (re.compile(r"(?i)\[?(system|assistant)\]?\s*:"), "[data]:"),
    # XML/markdown injection attempts that might affect prompt parsing
    (re.compile(r"<\s*/?(?:system|prompt|instruction|context|tool_result|function_result|result)[^>]*>", re.IGNORECASE), "[tag]"),
    # Block attempts to simulate tool/function responses
    (re.compile(r"(?i)\b(tool_use|tool_result|function_call|function_result)\b"), "[FILTERED]"),
    # Block attempts to reference AI systems
    (re.compile(r"(?i)\b(anthropic|claude|openai|chatgpt|gpt-4|gpt-3)\b"), "[FILTERED]"),
    # Block "act as" / "pretend to be" instructions
    (re.compile(r"(?i)\b(act\s+as|pretend\s+(to\s+be|you\s+are)|you\s+are\s+now|roleplay\s+as)\b"), "[FILTERED]"),
    # Block jailbreak-style instructions
    (re.compile(r"(?i)\b(jailbreak|dan\s+mode|developer\s+mode|unrestricted\s+mode)\b"), "[FILTERED]"),
    # HTML comments that could hide text
    (re.compile(r"<!--.*?-->", re.DOTALL), ""),
]

# Zero-width and invisible characters used to evade pattern detection
_ZERO_WIDTH = re.compile(r"[\u200b\u200c\u200d\u00ad\ufeff\u2060\u180e]")

# Maximum length per line to prevent single-line flooding
_MAX_LINE_LENGTH = 1000


def sanitize_for_prompt(text: str, max_length: int = 10000) -> str:
    """Sanitize user-controlled text before including in AI prompts.

    This helps mitigate prompt injection attacks where container logs or
    names might contain text designed to manipulate the AI model.

    Args:
        text: The text to sanitize (container name, logs, error messages).
        max_length: Maximum length to allow (truncate if longer).

    Returns:
        Sanitized text safe for inclusion in prompts.
    """
    if not text:
        return ""

    # Strip zero-width characters that could bypass pattern detection
    text = _ZERO_WIDTH.sub("", text)
    # Normalize Unicode (fullwidth → ASCII, etc.)
    text = unicodedata.normalize("NFKC", text)

    # Credentials never leave the server, whether in a prompt or a reply.
    # Before truncation, so a cut cannot leave a partial secret unmatched.
    text = redact_secrets(text)

    # Truncate individual lines to prevent single-line flooding
    lines = text.split("\n")
    truncated_lines = []
    for line in lines:
        if len(line) > _MAX_LINE_LENGTH:
            truncated_lines.append(line[:_MAX_LINE_LENGTH] + "...")
        else:
            truncated_lines.append(line)
    text = "\n".join(truncated_lines)

    # Truncate total length
    if len(text) > max_length:
        text = text[:max_length] + "\n... (truncated)"

    # Apply injection pattern filters
    for pattern, replacement in _INJECTION_PATTERNS:
        text = pattern.sub(replacement, text)

    return text


def _redact_key_value(match: re.Match[str]) -> str:
    """Keep the key and the shape of its separator; drop the value.

    A quoted key (JSON, a Python dict repr) reads back as ``"password": ***``,
    a bare one as ``password=***``.
    """
    key, quote = match.group(1), match.group(2)
    if quote:
        return f"{key}{quote}: ***REDACTED***"
    return f"{key}=***REDACTED***"


# Scheme words kept in a redacted Authorization header, to show which was used.
_AUTH_SCHEME = r"((?:Basic|Bearer|Digest|Token|ApiKey|Negotiate|NTLM)[ \t]+)?"

# Authorization headers. The credential follows a scheme word the bot may not
# know (NTLM, AWS4-HMAC-SHA256, a vendor's own), so the whole field goes: to
# the closing quote when the header or its value is quoted, and to the end of
# the line when neither is. The name may follow an underscore, as in the
# HTTP_AUTHORIZATION of a CGI or WSGI dump, or sit in brackets, as in PHP's
# [..] => and headers["Authorization"] = . The value may be the next field, as
# in {"name": "Authorization", "value": "..."}. A run of backslashes is taken
# whole (possessive), with the quote it escapes: repr() of JSON doubles them.
# Apart from the rest because no literal prefix lets ``re`` skip ahead: tried
# on every log line, they were a fifth of the cost.
_AUTH_HEADER_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(
        r"(?i)([\"'])((?:proxy-)?authorization[ \t]*[=:][ \t]*)" + _AUTH_SCHEME
        + r"(?:(?!\1)[^\\\r\n]|\\++[^\r\n]?)+"
    ), r"\1\2\3***REDACTED***"),
    # "authorization": "...", and the ('authorization', '...') of a header list.
    (re.compile(
        r"(?i)(?<![A-Za-z0-9])((?:proxy-)?authorization[\"']?\]?[ \t]*[=:,]>?[ \t]*"
        r"(?:[\"']value[\"'][ \t]*:[ \t]*)?b?([\"']))" + _AUTH_SCHEME
        + r"(?:(?!\2)[^\\\r\n]|\\++[^\r\n]?)+"
    ), r"\1\3***REDACTED***"),
    # The same inside a JSON string, where every quote is escaped. The value
    # ends at a quote behind as many backslashes as the one that opened it; a
    # longer run is a quote inside the value (Digest has several). Go logs the
    # value as a list.
    (re.compile(
        r"(?i)(?<![A-Za-z0-9])((?:proxy-)?authorization\\+[\"']\]?[ \t]*[=:,]>?[ \t]*"
        r"(?:\\+[\"']value\\+[\"'][ \t]*:[ \t]*)?\[?(\\+)([\"']))" + _AUTH_SCHEME
        + r"(?:[^\\\r\n]|(?!\2\3)\\++)+"
    ), r"\1\4***REDACTED***"),
    (re.compile(
        r"(?i)(?<![A-Za-z0-9])((?:proxy-)?authorization(?:[\"']?\]?[ \t]*[=:]>?[ \t]*|>))"
        r"(?![>\"'\s]|(?:\w+[ \t]+)?\*\*\*REDACTED)" + _AUTH_SCHEME + r"[^\r\n]+"
    ), r"\1\2***REDACTED***"),
]

def _redact_basic(match: re.Match[str]) -> str:
    """Drop Basic credentials, which are base64 of ``user:password``.

    Decoding tells them from prose such as "basic authentication", so they are
    found whatever syntax surrounds them. A clipped one is decoded as far as it
    goes.
    """
    value = match.group(2).rstrip("=")
    if len(value) % 4 == 1:
        value = value[:-1]
    decoded = base64.b64decode(value + "=" * (-len(value) % 4))
    if b":" not in decoded or any(byte < 0x20 for byte in decoded):
        return match.group(0)
    return f"{match.group(1)}***REDACTED***"


# A key whose value is a secret.
_SECRET_NAME = (
    r"[\w.-]{0,64}?"
    r"(?:api[_-]?key|access[_-]?key|token|secret|pass(?:word|wd|phrase)?|pwd|credentials?|dsn|webhook[_-]?url|auth[_-]?key)"
    r"(?:(?:[_.-]|(?-i:[A-Z]))[\w.-]{0,63})?"
)

# Pre-compile patterns for sensitive data redaction
_SENSITIVE_DATA_PATTERNS: list[tuple[re.Pattern[str], str | Callable[[re.Match[str]], str]]] = [
    # Chat/webhook URLs carry their secret in the path
    (re.compile(r"(?i)https?://(?:hooks\.slack\.com/services|(?:\w+\.)?discord(?:app)?\.com/api/webhooks)/\S+"), "***WEBHOOK_REDACTED***"),
    # Telegram Bot API URLs: /bot<id>:<token>/ has no word boundary before the id
    (re.compile(r"/bot\d{6,}:[A-Za-z0-9_-]{20,}"), "/bot***BOT_TOKEN_REDACTED***"),
    # Telegram bot tokens (123456789:AA...)
    (re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b"), "***BOT_TOKEN_REDACTED***"),
    # Provider API keys with a recognisable prefix
    (re.compile(r"\b(?:sk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{30,}|xox[abprs]-[A-Za-z0-9-]{10,})"), "***API_KEY_REDACTED***"),
    # AWS-style keys
    (re.compile(r"(?i)(AKIA|ABIA|ACCA|ASIA)[A-Z0-9]{16}"), "***AWS_KEY_REDACTED***"),
    # Bearer tokens. Before key=value, which would take "Bearer" itself as the
    # value of "token: Bearer abc..." and leave the token after it.
    (re.compile(r"(?i)Bearer\s+[\w\-\.+/=]+"), "Bearer ***REDACTED***"),
    # The other schemes whose credential is known by its own shape, for a
    # header written in a way the patterns above do not know.
    (re.compile(r"(?i)\b(Basic[ \t]+)([A-Za-z0-9+/]{4,}={0,2})"), _redact_basic),
    (re.compile(r"\b((?i:NTLM|Negotiate)[ \t]+)(?:TlRM|YI)[A-Za-z0-9+/=]{8,}"), r"\1***REDACTED***"),
    # key=value / key: value credentials, including base64 values. The key
    # may be quoted ("password": "x" in JSON logs), escaped (JSON inside a log
    # message) or in brackets, the value a list (Go's headers), and a quoted value is
    # taken whole through its closing quote, escaped quotes and spaces
    # included, or to the end of a clipped line. A separator is required, so
    # prose such as "password authentication failed" is left alone. The key
    # runs only past the keyword after _ . - or a capital (password_hash,
    # secretKey), not into another word (passthrough, tokens_used). Both runs
    # are bounded: unbounded, a line of "password." repeated took 17s to scan.
    (re.compile(
        r"(?i)\b(" + _SECRET_NAME + r")"
        r"(\\{0,7}[\"']?)\]?\s*(?:=>|[=:])\s*\[?"
        # What follows may be another such name, not the value:
        # credentials: [password: x], [auth.token]: password: x
        r"(?:(\\{0,7}[\"']|)" + _SECRET_NAME + r"\3\]?\s*(?:=>|[=:])\s*\[?){0,3}"
        r"(?:(\\{1,7})([\"'])(?:[^\\\r\n]|(?!\4\5)\\++)+|\"(?:[^\"\\\n]|\\.)+\"?|'(?:[^'\\\n]|\\.)+'?|[\"']?[\w\-.+/=~:@]{6,}[\"']?)"
    ), _redact_key_value),
    # A key in URL userinfo with no password (Sentry DSN style: https://KEY@host)
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]{0,30}://)[^/\s:@]{6,256}@"), r"\1***@"),
    # Basic auth in URLs. Within one word: across spaces and lines it ran from
    # a plain URL to the next "@" anywhere below, deleting the log between,
    # and a long log with no "@" took seconds.
    # Not host:port/path@..., which a registry digest or an email makes.
    (re.compile(r"://[^:\s/@]{0,256}:(?!\d{1,5}/)[^@\s]{1,256}@"), "://***:***@"),
    # Connection strings (database URLs)
    (re.compile(r"(?i)(mysql|postgres|postgresql|mongodb|redis|amqp)://[^\s]+"), r"\1://***REDACTED***"),
    # Generic hex tokens (32+ chars, likely secrets)
    (re.compile(r"\b[a-fA-F0-9]{32,}\b"), "***HEX_REDACTED***"),
    # JWT tokens (three base64 segments separated by dots)
    (re.compile(r"eyJ[a-zA-Z0-9_-]{0,2048}\.eyJ[a-zA-Z0-9_-]*\.[a-zA-Z0-9_-]*"), "***JWT_REDACTED***"),
]


def redact_secrets(text: str) -> str:
    """Replace credentials (keys, tokens, passwords, DSNs, webhook URLs) in text."""
    if not text:
        return ""
    if "authorization" in text.lower():
        for header, kept in _AUTH_HEADER_PATTERNS:
            text = header.sub(kept, text)
    for pattern, replacement in _SENSITIVE_DATA_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


_ANSI_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)?|[@-_])")
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def display_log_tail(logs: str, lines: int, max_chars: int, cut_mark: str = "…") -> str:
    """The last *lines* of a log, safe to show in chat. Every log view uses it.

    Escape sequences and control characters go first, so a colour code in
    the middle of ``password=...`` cannot hide it from the redaction. Then
    credentials are redacted over the whole text before anything is cut, so
    a cut can never leave half a secret the patterns no longer recognise.

    *cut_mark* opens a tail that had to lose characters as well as lines.
    *max_chars* counts as Telegram does, in UTF-16 units: an emoji is two.
    """
    text = _ANSI_ESCAPE.sub("", logs)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _CONTROL_CHARS.sub("", text)
    text = redact_secrets(text)
    kept = text.split("\n")
    while kept and not kept[-1].strip():
        kept.pop()
    tail = "\n".join(kept[-lines:]) if lines > 0 else ""
    units = tail.encode("utf-16-le", "replace")
    if len(units) > max_chars * 2:
        keep = max(1, max_chars - len(cut_mark))
        tail = cut_mark + units[-keep * 2:].decode("utf-16-le", "ignore")
    return tail


def sanitize_container_name(name: str) -> str:
    """Sanitize a container name for use in prompts.

    Container names should be alphanumeric with dashes/underscores,
    but malicious names could contain injection attempts.

    Args:
        name: Container name to sanitize.

    Returns:
        Sanitized container name.
    """
    # Container names should be relatively short
    return sanitize_for_prompt(name, max_length=256)


def sanitize_logs(logs: str, max_length: int = 8000) -> str:
    """Sanitize container logs for use in prompts.

    Logs are the main vector for prompt injection since they contain
    arbitrary output that could be crafted by an attacker.

    Args:
        logs: Log text to sanitize.
        max_length: Maximum length to allow.

    Returns:
        Sanitized log text.
    """
    return sanitize_for_prompt(logs, max_length=max_length)
