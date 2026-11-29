"""The one mark a server, array, UPS or relayed alert's headline starts with.

The headline is all a lock screen shows, so it has to say good news from a
fault before anything else. Every producer picks a severity where the alert is
built, from facts it already has (a recovery, the loudness it chose, the
parity result), never from title text. Container alerts keep their own
headlines: reply-to-alert extraction depends on them.

Severity and loudness are separate questions. A finished parity check whose
error count came back null rings (somebody should look) but is not a fault, and
a six-hour reminder is silent but still a warning.
"""

from __future__ import annotations

from enum import Enum
from typing import Callable

from src.alerts.loudness import Loudness
from src.utils.formatting import escape_markdown


class Severity(Enum):
    URGENT = "🔴"
    WARNING = "⚠️"
    INFO = "ℹ️"
    GOOD = "✅"


def default_severity(alert_type: str, kind: str | None, loudness: Loudness) -> Severity:
    """The severity for a producer that did not choose one.

    A recovery is good news. A threshold alert (it has a kind) stays a warning
    when its reminder goes out silently; anything else follows its loudness.
    """
    if alert_type == "recovery":
        return Severity.GOOD
    if loudness is Loudness.URGENT:
        return Severity.URGENT
    if kind is not None or loudness is Loudness.NORMAL:
        return Severity.WARNING
    return Severity.INFO


_V1_SPECIALS = frozenset("\\`*_[")


def bold_markdown(text: str, escape: Callable[[str], str] = escape_markdown) -> str:
    """``text`` in Telegram Markdown V1 bold, safe for any characters.

    V1 allows no escapes inside an entity, so ``*cache\\_nvme*`` does not
    render. Telegram's documented form closes the entity around each special
    character and escapes it outside: ``*cache*\\_*nvme*``.
    """
    out: list[str] = []
    run: list[str] = []
    for ch in text:
        if ch in _V1_SPECIALS:
            if run:
                out.append(f"*{''.join(run)}*")
                run = []
            out.append(escape(ch))
        else:
            run.append(ch)
    if run:
        out.append(f"*{''.join(run)}*")
    return "".join(out)


def headline(
    severity: Severity, title: str, escape: Callable[[str], str] = escape_markdown,
) -> str:
    """``🔴 *Disk 3 disabled*``: the mark, then the subject in bold."""
    return f"{severity.value} {bold_markdown(title, escape)}"
