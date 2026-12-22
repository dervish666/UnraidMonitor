import asyncio
import logging
import queue
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Awaitable, Callable, TYPE_CHECKING

import docker

if TYPE_CHECKING:
    from src.alerts.ignore_manager import IgnoreManager
    from src.alerts.recent_errors import RecentErrorsBuffer

logger = logging.getLogger(__name__)

# Pause before re-following a container whose log stream ended cleanly. A
# stopped container ends a follow stream in a few milliseconds, so without
# this the watcher re-queries Docker in a tight loop until it starts again.
LOG_STREAM_RETRY_SECONDS = 10.0

# Per-container buffer between the stream thread and the event loop. Lines
# beyond it are dropped (and counted) rather than queued without bound.
LOG_QUEUE_MAX_LINES = 10000
# Lines handled per wake-up before yielding to the rest of the bot.
LOG_DRAIN_BATCH = 500
# Within a batch, yield at least this often. Added when regex ignores
# searched on the event loop (500 long lines held it for over 30s); they now
# wait on their own thread, and this still bounds the per-line work left.
LOG_DRAIN_YIELD_SECONDS = 0.05
# A single log line longer than this is cut. Error matching and alerts need
# the start of a line; a 5 MB base64 blob on one line only costs memory.
LOG_MAX_LINE_CHARS = 4000

_END = object()  # End-of-stream marker in the line buffer


class LineAssembler:
    """Turn a Docker log stream's chunks into whole lines.

    A container started with a TTY streams raw byte chunks: one line can
    arrive in pieces and one chunk can hold several lines. Docker also splits
    log messages longer than 16 KB into several frames. Matching each chunk as
    if it were a line missed errors cut across chunks and merged others.
    """

    def __init__(self, max_chars: int = LOG_MAX_LINE_CHARS) -> None:
        self._max_bytes = max_chars * 4  # worst-case UTF-8 width
        self._max_chars = max_chars
        self._pending = b""

    def _emit(self, raw: bytes) -> str | None:
        text = raw.decode("utf-8", errors="replace").strip()
        if not text:
            return None
        if len(text) > self._max_chars:
            text = text[: self._max_chars] + " …[truncated]"
        return text

    def feed(self, chunk: bytes) -> list[str]:
        """Lines completed by *chunk*; a trailing partial line is kept."""
        data = self._pending + chunk
        parts = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n").split(b"\n")
        self._pending = parts.pop()
        if len(self._pending) > self._max_bytes:
            # No newline in sight: emit what we have rather than grow forever.
            parts.append(self._pending)
            self._pending = b""
        lines = []
        for raw in parts:
            line = self._emit(raw)
            if line is not None:
                lines.append(line)
        return lines

    def flush(self) -> list[str]:
        """The partial line left when the stream ends."""
        raw, self._pending = self._pending, b""
        line = self._emit(raw)
        return [line] if line is not None else []

# Matches the bot's own Python logging output so we never alert on our own logs.
# Format: "2026-02-12 20:39:54,770 - src.some.module - LEVEL - message"
# Also matches __main__ logger (used by src/main.py when run as entry point).
_SELF_LOG_RE = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} - (?:src\.|__main__)")

# The level of one of the bot's own records, and the start of any record in the
# same format (aiogram, asyncio, ...). A record logged with embedded newlines
# arrives as several lines and only the first carries the prefix, so the rest
# would be judged on their own: v0.22.2 logged its startup message that way and
# "9 for log errors" came back as a log-error alert about the bot itself.
_SELF_LOG_LEVEL_RE = re.compile(_SELF_LOG_RE.pattern + r"[\w.]* - (\w+) - ")
_LOG_RECORD_START_RE = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} - ")
_ALERTING_LEVELS = frozenset({"ERROR", "CRITICAL"})


class SelfLogContinuation:
    """Tracks whether the current line continues one of the bot's own quiet records.

    Continuation lines of the bot's own INFO/WARNING/DEBUG records are skipped.
    Continuation lines of its ERROR records, and any traceback, are still
    judged, so a real failure inside the bot keeps alerting.
    """

    def __init__(self) -> None:
        self._quiet = False

    def is_quiet_continuation(self, line: str) -> bool:
        match = _SELF_LOG_LEVEL_RE.match(line)
        if match:
            self._quiet = match.group(1) not in _ALERTING_LEVELS
            return False
        if _LOG_RECORD_START_RE.match(line) or line.startswith("Traceback (most recent call last)"):
            self._quiet = False
            return False
        return self._quiet


_PATTERN_CACHE: dict[tuple[tuple[str, ...], tuple[str, ...]], tuple[list[str], list[str]]] = {}
_PATTERN_CACHE_MAX = 64


def matches_error_pattern(
    line: str,
    error_patterns: list[str],
    ignore_patterns: list[str],
) -> bool:
    """Check if a log line matches any error pattern and no ignore pattern."""
    if _SELF_LOG_RE.match(line):
        return False

    line_lower = line.lower()

    cache_key = (tuple(error_patterns), tuple(ignore_patterns))
    if cache_key not in _PATTERN_CACHE:
        if len(_PATTERN_CACHE) >= _PATTERN_CACHE_MAX:
            _PATTERN_CACHE.clear()
        _PATTERN_CACHE[cache_key] = (
            [p.lower() for p in error_patterns],
            [p.lower() for p in ignore_patterns],
        )
    error_lower, ignore_lower = _PATTERN_CACHE[cache_key]

    # Check ignore patterns first
    for pattern in ignore_lower:
        if pattern in line_lower:
            return False

    # Check error patterns
    for pattern in error_lower:
        if pattern in line_lower:
            return True

    return False


def should_alert_for_error(
    container: str,
    line: str,
    error_patterns: list[str],
    ignore_patterns: list[str],
    ignore_manager: "IgnoreManager | None" = None,
) -> bool:
    """Check if an error line should trigger an alert.

    Args:
        container: Container name.
        line: Log line to check.
        error_patterns: Patterns that indicate an error.
        ignore_patterns: Global patterns to ignore.
        ignore_manager: Optional IgnoreManager for per-container ignores.

    Returns:
        True if should alert, False if should be ignored.
    """
    # First check if it matches an error pattern
    if not matches_error_pattern(line, error_patterns, ignore_patterns):
        return False

    # Then check per-container ignores
    if ignore_manager and ignore_manager.is_ignored(container, line):
        return False

    return True


def _stopped_run(container: Any) -> tuple[str, str] | None:
    """Which finished run a stopped container is on, or None while it runs."""
    state = container.attrs.get("State") if isinstance(container.attrs, dict) else None
    if not isinstance(state, dict) or state.get("Status") not in ("exited", "dead", "created"):
        return None
    return str(container.id), str(state.get("FinishedAt"))


class LogWatcher:
    """Watch container logs for error patterns."""

    def __init__(
        self,
        containers: list[str],
        error_patterns: list[str],
        ignore_patterns: list[str],
        on_error: Callable[[str, str], Awaitable[None]] | None = None,
        ignore_manager: "IgnoreManager | None" = None,
        recent_errors_buffer: "RecentErrorsBuffer | None" = None,
        docker_socket_path: str = "unix:///var/run/docker.sock",
    ):
        self.containers = containers
        self.error_patterns = error_patterns
        self.ignore_patterns = ignore_patterns
        self.on_error = on_error
        self.ignore_manager = ignore_manager
        self.recent_errors_buffer = recent_errors_buffer
        self._docker_socket_path = docker_socket_path
        self._client: docker.DockerClient | None = None
        self._running = False
        # One watch task per container, so a container taken off the list can
        # be stopped on its own while the rest keep streaming.
        self._tasks: dict[str, asyncio.Task[None]] = {}
        # Set when a container is taken off the list. Its stream thread checks
        # it, because cancelling the task does not reach a thread blocked in a
        # read; closing the stream does, and the flag stops it reopening.
        self._stop_flags: dict[str, threading.Event] = {}
        # True once start() has connected and launched the watch tasks. Before
        # that, set_containers() only edits the list start() will read.
        self._started = False
        self._stopped = asyncio.Event()
        self._total_drops: int = 0
        # Open follow streams, so stop() can close them. A worker thread blocked
        # reading a quiet container only wakes when its socket closes, and the
        # executor's threads are joined at interpreter exit.
        self._streams: set[Any] = set()
        self._streams_by_name: dict[str, set[Any]] = {}
        # Guards both stream maps against a thread registering a stream just
        # as its container is removed (or the watcher stopped).
        self._stream_lock = threading.Lock()
        # Wall-clock time each container's last stream ended. The re-follow
        # asks Docker for lines since then, so errors logged during the retry
        # sleep (usually the restart that explains a crash) are not skipped.
        self._stream_ended_at: dict[str, float] = {}
        # (container ID, FinishedAt) of a stopped container whose log has been
        # read to its end. Nothing new can appear there until it runs again.
        self._read_to_end: dict[str, tuple[str, str]] = {}
        # Each followed container holds a pool thread for as long as its
        # stream is open, so the pool grows with the list (see _watch).
        self._pool_size = max(len(containers), 4)
        self._thread_pool = ThreadPoolExecutor(
            max_workers=self._pool_size,
            thread_name_prefix="logwatch",
        )

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def total_drops(self) -> int:
        return self._total_drops

    def connect(self) -> None:
        """Connect to Docker socket."""
        self._client = docker.DockerClient(base_url=self._docker_socket_path)
        logger.info("LogWatcher connected to Docker socket")

    async def start(self) -> None:
        """Start watching logs for all configured containers.

        Waits (with backoff) for Docker if it was unreachable at startup, then
        runs until stop(): the list can change at any time through
        set_containers(), including from empty.
        """
        self._running = True
        delay = 5.0
        while self._running and not self._client:
            try:
                await asyncio.to_thread(self.connect)
            except Exception as e:
                logger.warning(f"LogWatcher: Docker unreachable ({e}); retrying in {delay:.0f}s")
                await asyncio.sleep(delay)
                delay = min(delay * 2, 300.0)
        if not self._running:
            return

        self._started = True
        for container_name in self.containers:
            self._watch(container_name)

        logger.info(f"Started watching logs for {len(self.containers)} containers")
        await self._stopped.wait()

    def set_containers(self, names: list[str]) -> tuple[list[str], list[str]]:
        """Watch exactly *names* from now on. Returns (added, removed).

        New names get a stream at once; a removed name's stream is closed and
        its task cancelled. Before start() has connected only the list
        changes, and start() follows whatever it holds by then.
        """
        wanted = list(dict.fromkeys(n for n in names if n))
        wanted_set = set(wanted)
        current = set(self.containers)
        added = [n for n in wanted if n not in current]
        removed = [n for n in self.containers if n not in wanted_set]
        self.containers = wanted
        if self._started and self._running:
            for name in removed:
                self._unwatch(name)
            for name in added:
                self._watch(name)
        if added or removed:
            logger.info(
                f"Log watching now covers {len(wanted)} containers "
                f"(added {added or 'none'}, removed {removed or 'none'})"
            )
        return added, removed

    def _watch(self, container_name: str) -> None:
        """Start following one container's log."""
        if container_name in self._tasks:
            return
        self._stop_flags[container_name] = threading.Event()
        if len(self._stop_flags) > self._pool_size:
            # A ThreadPoolExecutor cannot grow, and a stream queued behind a
            # full pool would never start. Streams already running keep their
            # threads in the old pool, which exits as each one ends.
            self._pool_size = max(len(self._stop_flags), self._pool_size * 2)
            old_pool = self._thread_pool
            self._thread_pool = ThreadPoolExecutor(
                max_workers=self._pool_size, thread_name_prefix="logwatch",
            )
            old_pool.shutdown(wait=False)
        self._tasks[container_name] = asyncio.create_task(
            self._watch_container(container_name), name=f"logwatch-{container_name}",
        )

    def _unwatch(self, container_name: str) -> None:
        """Stop following one container: wake its thread, cancel its task."""
        flag = self._stop_flags.pop(container_name, None)
        if flag is not None:
            flag.set()
        with self._stream_lock:
            streams = self._streams_by_name.pop(container_name, set())
            self._streams.difference_update(streams)
        for stream in streams:
            try:
                stream.close()
            except Exception as e:
                logger.debug(f"Error closing log stream for {container_name}: {e}")
        task = self._tasks.pop(container_name, None)
        if task is not None:
            task.cancel()
        # Re-added later, the container starts from new lines, not from the
        # backlog it logged while nobody was watching.
        self._stream_ended_at.pop(container_name, None)
        self._read_to_end.pop(container_name, None)

    def stop(self) -> None:
        """Stop watching logs."""
        self._running = False
        with self._stream_lock:
            streams = list(self._streams)
        for stream in streams:
            try:
                stream.close()
            except Exception as e:
                logger.debug(f"Error closing log stream: {e}")
        for flag in self._stop_flags.values():
            flag.set()
        self._thread_pool.shutdown(wait=False)
        for task in self._tasks.values():
            task.cancel()
        self._stopped.set()
        logger.info("LogWatcher stopped")

    async def _watch_container(self, container_name: str) -> None:
        """Watch logs for a single container."""
        flag = self._stop_flags.get(container_name) or threading.Event()
        while self._running and not flag.is_set():
            try:
                await self._stream_logs(container_name)
                if self._running:
                    await asyncio.sleep(LOG_STREAM_RETRY_SECONDS)
            except docker.errors.NotFound:
                logger.warning(f"Container {container_name} not found, waiting...")
                await asyncio.sleep(30)
            except Exception as e:
                logger.error(f"Error watching {container_name}: {e}")
                await asyncio.sleep(5)

    async def _stream_logs(self, container_name: str) -> None:
        """Stream and process logs from a container."""
        if not self._client:
            return

        # Looked up once: a container removed and re-added gets a new flag, and
        # this stream must keep answering to the one it started under.
        flag = self._stop_flags.get(container_name) or threading.Event()

        def _wanted() -> bool:
            return self._running and not flag.is_set()

        container = await asyncio.to_thread(self._client.containers.get, container_name)
        stopped_run = _stopped_run(container)
        if stopped_run is not None and self._read_to_end.get(container_name) == stopped_run:
            return  # read already; each retry re-read up to 10,000 lines

        # The stream thread fills a bounded, thread-safe buffer; the event loop
        # is woken at most once per drain, not once per line. A log storm used
        # to schedule one loop callback per line (call_soon_threadsafe), and
        # those callbacks, not the queue, were the unbounded part.
        buf: queue.Queue[Any] = queue.Queue(maxsize=LOG_QUEUE_MAX_LINES)
        wake = asyncio.Event()
        wake_pending = threading.Event()
        drop_lock = threading.Lock()
        log_stream = None

        loop = asyncio.get_event_loop()

        drops = {"count": 0, "last_warn": 0.0}
        continuation = SelfLogContinuation()

        def _wake_consumer() -> None:
            if not wake_pending.is_set():
                wake_pending.set()
                try:
                    loop.call_soon_threadsafe(wake.set)
                except RuntimeError:
                    pass  # Event loop closed during shutdown

        def _push(item: Any) -> None:
            """Buffer one line from the stream thread, dropping when full."""
            try:
                buf.put_nowait(item)
            except queue.Full:
                with drop_lock:
                    drops["count"] += 1
                    self._total_drops += 1
                    now = time.monotonic()
                    if now - drops["last_warn"] >= 60.0:
                        logger.warning(
                            f"Log queue full for {container_name}: "
                            f"dropped {drops['count']} lines (log storm protection)"
                        )
                        drops["count"] = 0
                        drops["last_warn"] = now
            _wake_consumer()

        def stream_to_queue() -> None:
            """Blocking function that streams logs and puts them in the queue."""
            nonlocal log_stream
            assembler = LineAssembler()
            try:
                resume_from = self._stream_ended_at.get(container_name)
                if resume_from is not None:
                    # tail bounds the read: without it docker-py sends
                    # tail="all", and dockerd decodes the whole json-file log
                    # to find the `since` point, every retry, for a stopped
                    # container that may hold gigabytes.
                    log_stream = container.logs(
                        stream=True, follow=True, since=int(resume_from), tail=LOG_QUEUE_MAX_LINES,
                    )
                else:
                    log_stream = container.logs(stream=True, follow=True, tail=0)
                with self._stream_lock:
                    # Removed (or stopped) while the request was in flight:
                    # nobody would close this stream, so do not keep it.
                    if not _wanted():
                        return
                    self._streams.add(log_stream)
                    self._streams_by_name.setdefault(container_name, set()).add(log_stream)
                for chunk in log_stream:
                    if not _wanted():
                        break
                    for line in assembler.feed(chunk):
                        _push(line)
                for line in assembler.flush():
                    _push(line)
                if stopped_run is not None and _wanted():
                    self._read_to_end[container_name] = stopped_run
            except Exception as e:
                if _wanted():
                    logger.error(f"Error streaming logs from {container_name}: {e}")
            finally:
                # Whole seconds: Docker's float `since` is not portable across
                # API versions. Rounding down re-reads at most a second of lines.
                if not flag.is_set():
                    self._stream_ended_at[container_name] = time.time()
                # Close the log stream to release resources
                if log_stream is not None:
                    with self._stream_lock:
                        self._streams.discard(log_stream)
                        named = self._streams_by_name.get(container_name)
                        if named is not None:
                            named.discard(log_stream)
                            if not named:
                                del self._streams_by_name[container_name]
                    try:
                        log_stream.close()
                    except Exception as e:
                        logger.debug(f"Error closing log stream for {container_name}: {e}")
                # Signal end of stream. Dropped if the buffer is full; the
                # done callback below wakes the consumer in that case.
                _push(_END)

        stream_future = loop.run_in_executor(self._thread_pool, stream_to_queue)
        stream_task = asyncio.ensure_future(stream_future)
        # The end-of-stream marker is dropped when the buffer is full, so the
        # finished thread wakes the consumer itself. This replaced a one-second
        # poll per watched container.
        stream_task.add_done_callback(lambda _: wake.set())

        try:
            ended = False
            while _wanted() and not ended:
                await wake.wait()
                # Clear before draining: a line pushed after this point
                # schedules a fresh wake, so none is left behind.
                wake.clear()
                wake_pending.clear()
                batch: list[Any] = []
                while len(batch) < LOG_DRAIN_BATCH:
                    try:
                        batch.append(buf.get_nowait())
                    except queue.Empty:
                        break
                if len(batch) == LOG_DRAIN_BATCH:
                    wake.set()  # More waiting; take it on the next pass

                last_yield = time.monotonic()
                for line in batch:
                    if line is _END:
                        ended = True
                        break
                    await self._handle_line(container_name, line, continuation)
                    if time.monotonic() - last_yield >= LOG_DRAIN_YIELD_SECONDS:
                        await asyncio.sleep(0)
                        last_yield = time.monotonic()
                if stream_task.done() and buf.empty():
                    break  # Stream ended and its sentinel was dropped
                # Let other containers' watchers and the bot run between batches.
                await asyncio.sleep(0)
        finally:
            stream_task.cancel()
            try:
                await stream_task
            except asyncio.CancelledError:
                pass

    async def _handle_line(
        self, container_name: str, line: str, continuation: "SelfLogContinuation",
    ) -> None:
        """Run one complete log line through the ignore and alert checks."""
        if continuation.is_quiet_continuation(line):
            return

        # should_alert_for_error, with the per-container ignores awaited: a
        # regex ignore waits on its worker for up to the time limit, and that
        # wait now happens off the event loop.
        if not matches_error_pattern(line, self.error_patterns, self.ignore_patterns):
            return
        if self.ignore_manager is not None and await self.ignore_manager.is_ignored_async(
            container_name, line,
        ):
            return

        logger.info(f"Error detected in {container_name}: {line[:100]}")

        # Store in recent errors buffer
        if self.recent_errors_buffer:
            self.recent_errors_buffer.add(container_name, line)

        if self.on_error:
            await self.on_error(container_name, line)
