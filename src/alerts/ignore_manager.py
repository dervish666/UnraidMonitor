import asyncio
import functools
import hashlib
import logging
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator, Literal

import re._constants as _sre  # stdlib regex parser, as used by re.compile
import re._parser as _sre_parse

from src.alerts.regex_worker import REGEX_MATCH_TIMEOUT_SECONDS, RegexWorkerError, regex_worker
from src.utils.formatting import strip_log_timestamps
from src.utils.json_store import atomic_write_json, load_json, log_rejected

logger = logging.getLogger(__name__)

# Maximum length for regex patterns to prevent complexity attacks
MAX_REGEX_LENGTH = 200

# Backtracking safety is judged on the parsed pattern, not its text: a text
# heuristic missed ((z|zz))+$, which took seconds on 38 characters. A repeat
# that can run more than once is refused when what it repeats can match the
# same text more than one way (an inner repeat or an alternation), except a
# small bounded repeat whose inner choices stay few, the shape of
# (\d{1,3}\.){3}\d{1,3} and (?:\d{2}:){2}\d{2}, which the 0.22 analyzer
# told the model to write.
_REPEATS = (_sre.MAX_REPEAT, _sre.MIN_REPEAT, _sre.POSSESSIVE_REPEAT)
_MAX_BOUNDED_REPEAT = 16
_MAX_BOUNDED_WAYS = 1000


def _children(op: object, av: Any) -> list[Any]:
    """Sub-patterns nested under one parsed node."""
    if op in _REPEATS:
        return [av[2]]
    if op is _sre.SUBPATTERN:
        return [av[3]]
    if op is _sre.BRANCH:
        return list(av[1])
    if op in (_sre.ASSERT, _sre.ASSERT_NOT):
        return [av[1]]
    if op is _sre.ATOMIC_GROUP:
        return [av]
    if op is _sre.GROUPREF_EXISTS:
        return [sub for sub in av[1:] if sub is not None]
    return []


def _shape(items: Any) -> tuple[bool, bool, int]:
    """(has an unbounded repeat, has an alternation, product of repeat choices)."""
    unbounded = branch = False
    ways = 1
    for op, av in items:
        if op in _REPEATS:
            lo, hi = av[0], av[1]
            if hi == _sre.MAXREPEAT:
                unbounded = True
            else:
                ways *= hi - lo + 1
        elif op is _sre.BRANCH:
            branch = True
        for sub in _children(op, av):
            sub_unbounded, sub_branch, sub_ways = _shape(sub)
            unbounded |= sub_unbounded
            branch |= sub_branch
            ways *= sub_ways
    return unbounded, branch, ways


def _backtracking_risk(items: Any) -> str:
    """Why this parsed pattern could backtrack exponentially, or ''."""
    for op, av in items:
        if op in _REPEATS and av[1] > 1:
            unbounded, branch, ways = _shape(av[2])
            if av[1] == _sre.MAXREPEAT:
                if unbounded or branch or ways > 1:
                    return "a repeated group contains another repeat or an alternation"
            elif unbounded or branch:
                return "a repeated group contains an unbounded repeat or an alternation"
            elif ways > 1 and (av[1] > _MAX_BOUNDED_REPEAT or ways ** av[1] > _MAX_BOUNDED_WAYS):
                return "a repeated group has too many ways to match"
        for sub in _children(op, av):
            why = _backtracking_risk(sub)
            if why:
                return why
    return ""


# Inputs that make common backtracking shapes blow up, tried against every
# regex before it is used, in the worker (src/alerts/regex_worker.py) so a
# probe that hangs costs its time limit and nothing more. The parse-tree check
# above refuses the exponential shapes outright; anything slower that slips
# past both is stopped by the worker's limit at match time and disabled.
_ADVERSARIAL_PROBES = (
    "a" * 3000 + "!",
    "0" * 3000 + "x",
    " " * 3000 + "x",
    "ab" * 1500 + "!",
    "a1-_." * 600 + "\x00",
)


# Global inline flags such as (?i) or (?is), which Python accepts only at the
# very start of a pattern. They add no node to the parse, so a .* after them
# is the pattern's first item.
_LEADING_FLAGS = re.compile(r"(?:\(\?[aiLmsux]+\))*")


@functools.lru_cache(maxsize=512)
def search_form(pattern: str) -> str:
    """The pattern as searched: a leading greedy or lazy .* removed.

    Only whether a line matches is used, and under search() a leading .*
    cannot change that (it can match nothing), but it makes the engine
    rescan the rest of the line from every start: .*(GET|POST) /api/.* took
    about 60ms per 3000-character line, against under 1ms without it. Global
    flags in front are kept and the .* after them dropped; DOTALL changes
    what . matches, not that .* can match nothing. Verbose patterns are left
    alone, because whitespace and comments make the text unsafe to cut.

    Cached: it parses the pattern, and runs for every line a regex ignore checks.
    """
    match = _LEADING_FLAGS.match(pattern)
    flags = match.group(0) if match else ""
    if "x" in flags:
        return pattern
    body = pattern[len(flags):]
    try:
        parsed = _sre_parse.parse(pattern, re.IGNORECASE)
    except re.error:
        return pattern
    while (
        len(parsed) > 1
        and parsed[0][0] in (_sre.MAX_REPEAT, _sre.MIN_REPEAT)
        and parsed[0][1][:2] == (0, _sre.MAXREPEAT)
        and list(parsed[0][1][2]) == [(_sre.ANY, None)]
    ):
        prefix = ".*?" if body.startswith(".*?") else ".*"
        if not body.startswith(prefix):
            break  # a group or a scoped flag in front: leave it alone
        body = body[len(prefix):]
        parsed = _sre_parse.parse(flags + body, re.IGNORECASE)
    return flags + body


def validate_regex_pattern(pattern: str) -> tuple[bool, str]:
    """Validate a regex pattern for safety and correctness.

    Args:
        pattern: The regex pattern to validate.

    Returns:
        Tuple of (is_valid, error_message). If valid, error_message is empty.
    """
    if len(pattern) > MAX_REGEX_LENGTH:
        return False, f"Pattern too long (max {MAX_REGEX_LENGTH} chars)"

    try:
        re.compile(pattern, re.IGNORECASE)
        why = _backtracking_risk(_sre_parse.parse(pattern, re.IGNORECASE))
    except re.error as e:
        return False, str(e)
    if why:
        return False, f"Pattern may cause performance issues ({why})"

    # One search per probe: each probe is one line, judged against the
    # one-line limit (five in one search refused fair patterns on a slow CPU).
    try:
        for probe in _ADVERSARIAL_PROBES:
            if regex_worker().search(search_form(pattern), (probe,)) is None:
                return False, "Pattern causes excessive backtracking"
    except RegexWorkerError as e:
        # Says nothing about the pattern; the match-time limit still applies.
        logger.error(f"Could not probe regex {pattern!r}: {e}")
    return True, ""


# One thread for every regex ignore search. The worker serves one search at a
# time anyway, and asyncio's default pool also runs the Docker calls, which a
# storm of lines each waiting up to the time limit would starve.
_regex_executor: ThreadPoolExecutor | None = None
_regex_executor_lock = threading.Lock()


def _regex_thread() -> ThreadPoolExecutor:
    global _regex_executor
    with _regex_executor_lock:
        if _regex_executor is None:
            _regex_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="regex-ignore")
        return _regex_executor


def ignore_key(pattern: str) -> str:
    """Short stable id for an ignore pattern (8 hex chars), used in buttons."""
    return hashlib.sha1(pattern.encode("utf-8")).hexdigest()[:8]


@dataclass
class IgnorePattern:
    """Represents an ignore pattern with metadata."""

    pattern: str
    match_type: Literal["substring", "regex"] = "substring"
    explanation: str | None = None
    added: str | None = None  # ISO timestamp
    # Set when a search overran the worker's time limit; never saved.
    disabled: bool = field(default=False, init=False, repr=False, compare=False)

    def matches(self, *texts: str) -> bool:
        """Whether this pattern matches any of the texts.

        A regex runs in the worker with a time limit. One that overruns is
        disabled for the rest of this run and logged; it stays in the file.
        """
        if self.match_type != "regex":
            needle = self.pattern.lower()
            return any(needle in text.lower() for text in texts)
        if self.disabled:
            return False
        found: bool | None = False
        try:
            for text in texts:  # one limit per text, so the stripped copy does not halve it
                found = regex_worker().search(search_form(self.pattern), (text,))
                if found is not False:
                    break
        except RegexWorkerError:
            return False  # logged by the worker; the line is let through
        if found is None:
            self.disabled = True
            logger.error(
                f"Regex ignore {self.pattern!r} took over {REGEX_MATCH_TIMEOUT_SECONDS}s on one "
                "log line and is disabled until restart; simplify it in ignored_errors.json"
            )
            return False
        return found


class IgnoreManager:
    """Manages error ignore patterns from config and runtime JSON."""

    def __init__(self, config_ignores: dict[str, list[str]], json_path: str):
        """Initialize IgnoreManager.

        Args:
            config_ignores: Per-container ignore patterns from config.yaml.
            json_path: Path to runtime ignores JSON file.
        """
        self._config_ignores = config_ignores
        self._json_path = Path(json_path)
        self._runtime_ignores: dict[str, list[IgnorePattern]] = {}
        # Entries the loader refused (an unsafe regex, a malformed item), kept
        # raw and written back untouched by every save. Dropping them meant
        # the first save after an upgrade erased the user's patterns.
        self._preserved: dict[str, Any] = {}
        self._lock = threading.RLock()
        self._defer_save = False
        self._load_runtime_ignores()

    @contextmanager
    def batch_updates(self) -> Iterator[None]:
        """Context manager to defer saves during bulk operations.

        While inside the batch, add/remove calls skip writing to disk.
        A single save is performed when the block exits (even on error).
        """
        with self._lock:
            self._defer_save = True
        try:
            yield
        finally:
            with self._lock:
                self._defer_save = False
                self._save_runtime_ignores()

    def _substring_check(
        self, container: str, message: str,
    ) -> tuple[bool, tuple[str, ...], list[IgnorePattern]]:
        """(ignored by a substring, texts to search, regexes still to search).

        Every substring ignore is checked before any regex, so a regex that
        overruns its limit cannot let through a line that a substring, which
        costs nothing and cannot hang, would have hidden. The lock covers only
        the snapshot: a search can take the worker's limit, and /ignores or an
        add on the event loop must not wait behind it.
        """
        with self._lock:
            config = self._config_ignores.get(container, [])
            runtime = list(self._runtime_ignores.get(container, []))
        message_lower = message.lower()
        message_stripped = strip_log_timestamps(message)
        message_stripped_lower = message_stripped.lower()
        # Config ignores are always substring, case-insensitive.
        for pattern in config:
            pattern_lower = pattern.lower()
            if pattern_lower in message_lower or pattern_lower in message_stripped_lower:
                return True, (), []

        texts = (message,) if message_stripped == message else (message, message_stripped)
        regexes: list[IgnorePattern] = []
        for ignore_pattern in runtime:
            if ignore_pattern.match_type == "regex":
                if not ignore_pattern.disabled:
                    regexes.append(ignore_pattern)
            elif ignore_pattern.matches(*texts):
                return True, texts, []
        return False, texts, regexes

    @staticmethod
    def _regex_check(regexes: list[IgnorePattern], texts: tuple[str, ...]) -> bool:
        """Search the regexes in the worker; blocks up to its limit per search."""
        for ignore_pattern in regexes:
            was_disabled = ignore_pattern.disabled
            if ignore_pattern.matches(*texts):
                return True
            if ignore_pattern.disabled and not was_disabled:
                # It just overran its limit. Let this line through rather
                # than risk another limit (and worker restart) per regex.
                return False
        return False

    def is_ignored(self, container: str, message: str) -> bool:
        """Check if message should be ignored.

        Also checks against a timestamp-stripped version of the message so that
        patterns created without timestamps still match log lines that have them.
        Blocks while a regex ignore searches; on the event loop, use
        is_ignored_async.
        """
        ignored, texts, regexes = self._substring_check(container, message)
        return ignored or (bool(regexes) and self._regex_check(regexes, texts))

    async def is_ignored_async(self, container: str, message: str) -> bool:
        """is_ignored with the regex searches on their own thread.

        A search waits on the worker for up to its limit, and on the event
        loop that wait held up every alert and command. Substring ignores
        still run inline: they cost microseconds, and a thread hop per line
        would cost more than they do.
        """
        ignored, texts, regexes = self._substring_check(container, message)
        if ignored or not regexes:
            return ignored
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(_regex_thread(), self._regex_check, regexes, texts)

    def add_ignore_pattern(
        self,
        container: str,
        pattern: str,
        match_type: Literal["substring", "regex"] = "substring",
        explanation: str | None = None,
    ) -> tuple[bool, str]:
        """Add a runtime ignore pattern with optional regex support.

        Args:
            container: Container name to add ignore for.
            pattern: The pattern string (substring or regex).
            match_type: Either "substring" or "regex".
            explanation: Human-readable explanation of what this pattern matches.

        Returns:
            Tuple of (success, message). If success is False, message explains why.
        """
        # An empty pattern is a substring of every line and would silently
        # ignore every error for the container.
        if not pattern.strip():
            return False, "Pattern is empty"

        # Validate regex patterns for safety (outside lock to avoid holding it during expensive validation)
        if match_type == "regex":
            is_valid, error = validate_regex_pattern(pattern)
            if not is_valid:
                return False, f"Invalid regex: {error}"

        with self._lock:
            if container not in self._runtime_ignores:
                self._runtime_ignores[container] = []

            # Check if already exists (by pattern string, case-insensitive)
            for existing in self._runtime_ignores[container]:
                if existing.pattern.lower() == pattern.lower():
                    return False, "Pattern already exists"

            ignore_pattern = IgnorePattern(
                pattern=pattern,
                match_type=match_type,
                explanation=explanation,
                added=datetime.now().isoformat(),
            )
            self._runtime_ignores[container].append(ignore_pattern)
            if not self._defer_save:
                self._save_runtime_ignores()
            logger.info(f"Added ignore for {container}: {pattern} ({match_type})")
            return True, "Pattern added"

    def add_ignore(self, container: str, message: str) -> bool:
        """Add a runtime ignore pattern (backward compatible).

        This method maintains backward compatibility by creating a substring pattern.

        Returns:
            True if added, False if already exists.
        """
        success, _ = self.add_ignore_pattern(
            container=container,
            pattern=message,
            match_type="substring",
            explanation=None,
        )
        return success

    def get_all_ignores(self, container: str) -> list[tuple[str, str, str | None]]:
        """Get all ignores for a container as (pattern, source, explanation) tuples.

        Returns:
            List of tuples containing (pattern, source, explanation).
            source is either "config" or "runtime".
            explanation is None for config ignores.
        """
        with self._lock:
            ignores: list[tuple[str, str, str | None]] = []

            for pattern in self._config_ignores.get(container, []):
                ignores.append((pattern, "config", None))

            for ignore_pattern in self._runtime_ignores.get(container, []):
                ignores.append((ignore_pattern.pattern, "runtime", ignore_pattern.explanation))

            return ignores

    def get_runtime_ignores(self, container: str) -> list[tuple[int, str, str | None]]:
        """Get runtime ignores for a container as (index, pattern, explanation) tuples.

        Returns:
            List of tuples containing (index, pattern, explanation).
            Index is the position in the runtime ignores list.
        """
        with self._lock:
            ignores: list[tuple[int, str, str | None]] = []

            for i, ignore_pattern in enumerate(self._runtime_ignores.get(container, [])):
                ignores.append((i, ignore_pattern.pattern, ignore_pattern.explanation))

            return ignores

    def get_containers_with_runtime_ignores(self) -> list[str]:
        """Get list of containers that have runtime ignores.

        Returns:
            List of container names with at least one runtime ignore.
        """
        with self._lock:
            return [
                container
                for container, patterns in self._runtime_ignores.items()
                if patterns
            ]

    def remove_runtime_ignore_by_key(self, container: str, key: str) -> bool:
        """Remove the runtime ignore whose ``ignore_key`` is *key*.

        Buttons carry this key, not a list index: an index shifts when another
        ignore is removed first, so a stale button deleted the wrong pattern.
        """
        with self._lock:
            for i, ignore_pattern in enumerate(self._runtime_ignores.get(container, [])):
                if ignore_key(ignore_pattern.pattern) == key:
                    return self.remove_runtime_ignore(container, i)
            return False

    def remove_runtime_ignore(self, container: str, index: int) -> bool:
        """Remove a runtime ignore by index.

        Args:
            container: Container name.
            index: Index of the ignore to remove.

        Returns:
            True if removed, False if not found.
        """
        with self._lock:
            if container not in self._runtime_ignores:
                return False

            patterns = self._runtime_ignores[container]
            if index < 0 or index >= len(patterns):
                return False

            removed = patterns.pop(index)
            logger.info(f"Removed ignore for {container}: {removed.pattern}")

            # Clean up empty container entries
            if not patterns:
                del self._runtime_ignores[container]

            if not self._defer_save:
                self._save_runtime_ignores()
            return True

    def _load_runtime_ignores(self) -> None:
        """Load runtime ignores, keeping every well-formed entry.

        Handles both old format (list of strings) and new format (list of
        objects). A file that is not a JSON object is set aside.
        """
        with self._lock:
            self._runtime_ignores = {}
            self._preserved = {}
            data = load_json(self._json_path, dict, "runtime ignores")
            if data is None:
                return
            rejected: list[str] = []
            for container, patterns in data.items():
                if not isinstance(patterns, list):
                    rejected.append(str(container))
                    self._preserved[str(container)] = patterns
                    continue
                kept: list[IgnorePattern] = []
                set_aside: list[Any] = []
                for item in patterns:
                    if isinstance(item, str) and item:
                        # Old format: plain string -> substring pattern
                        kept.append(IgnorePattern(pattern=item, match_type="substring"))
                        continue
                    if not isinstance(item, dict):
                        rejected.append(f"{container}: {item!r}"[:60])
                        set_aside.append(item)
                        continue
                    pattern = item.get("pattern")
                    match_type = item.get("match_type", "substring")
                    if not isinstance(pattern, str) or not pattern or match_type not in ("substring", "regex"):
                        rejected.append(f"{container}: {pattern!r}"[:60])
                        set_aside.append(item)
                        continue
                    # A regex edited into the file by hand gets the same checks
                    # as one added at runtime. A bad one is never compiled, but
                    # stays in the file for the user to fix.
                    if match_type == "regex":
                        ok, why = validate_regex_pattern(pattern)
                        if not ok:
                            logger.error(
                                f"Not using unsafe ignore regex for {container}: {pattern!r} "
                                f"({why}). It stays in {self._json_path}; edit or delete it there."
                            )
                            set_aside.append(item)
                            continue
                    explanation = item.get("explanation")
                    added = item.get("added")
                    kept.append(IgnorePattern(
                        pattern=pattern,
                        match_type=match_type,
                        explanation=explanation if isinstance(explanation, str) else None,
                        added=added if isinstance(added, str) else None,
                    ))
                if kept:
                    self._runtime_ignores[str(container)] = kept
                if set_aside:
                    self._preserved[str(container)] = set_aside
            log_rejected(str(self._json_path), rejected)

    def _save_runtime_ignores(self) -> None:
        """Save runtime ignores atomically."""
        with self._lock:
            # Convert to serializable format (exclude _compiled_regex)
            data: dict[str, Any] = {
                container: [
                    {
                        "pattern": p.pattern,
                        "match_type": p.match_type,
                        "explanation": p.explanation,
                        "added": p.added,
                    }
                    for p in patterns
                ]
                for container, patterns in self._runtime_ignores.items()
            }
            for container, raw in self._preserved.items():
                if isinstance(raw, list):
                    data[container] = data.get(container, []) + raw
                elif container not in data:
                    data[container] = raw
            try:
                atomic_write_json(self._json_path, data, indent=2)
            except OSError as e:
                logger.error(f"Failed to save runtime ignores: {e}")
