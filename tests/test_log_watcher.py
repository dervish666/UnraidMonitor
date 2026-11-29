import pytest
from unittest.mock import MagicMock, AsyncMock, patch


def test_log_watcher_matches_error_patterns():
    from src.monitors.log_watcher import matches_error_pattern

    error_patterns = ["error", "exception", "fatal"]
    ignore_patterns = ["DEBUG"]

    assert matches_error_pattern("Something error happened", error_patterns, ignore_patterns) is True
    assert matches_error_pattern("FATAL: Cannot connect", error_patterns, ignore_patterns) is True
    assert matches_error_pattern("All good here", error_patterns, ignore_patterns) is False


def test_log_watcher_respects_ignore_patterns():
    from src.monitors.log_watcher import matches_error_pattern

    error_patterns = ["error"]
    ignore_patterns = ["DeprecationWarning", "DEBUG"]

    assert matches_error_pattern("DEBUG: error in test", error_patterns, ignore_patterns) is False
    assert matches_error_pattern("DeprecationWarning: error", error_patterns, ignore_patterns) is False
    assert matches_error_pattern("Real error occurred", error_patterns, ignore_patterns) is True


def test_log_watcher_case_insensitive():
    from src.monitors.log_watcher import matches_error_pattern

    error_patterns = ["error", "fatal"]
    ignore_patterns = []

    assert matches_error_pattern("ERROR: something", error_patterns, ignore_patterns) is True
    assert matches_error_pattern("Error: something", error_patterns, ignore_patterns) is True
    assert matches_error_pattern("FATAL crash", error_patterns, ignore_patterns) is True


def test_log_watcher_init():
    from src.monitors.log_watcher import LogWatcher

    containers = ["container1", "container2"]
    error_patterns = ["error", "fatal"]
    ignore_patterns = ["DEBUG"]
    on_error = AsyncMock()

    watcher = LogWatcher(
        containers=containers,
        error_patterns=error_patterns,
        ignore_patterns=ignore_patterns,
        on_error=on_error,
    )

    assert watcher.containers == containers
    assert watcher.error_patterns == error_patterns
    assert watcher.ignore_patterns == ignore_patterns
    assert watcher.on_error == on_error
    assert watcher._client is None
    assert watcher._running is False
    assert watcher._tasks == {}


def test_log_watcher_connect():
    from src.monitors.log_watcher import LogWatcher

    watcher = LogWatcher(
        containers=["test"],
        error_patterns=["error"],
        ignore_patterns=[],
    )

    with patch("docker.DockerClient") as mock_docker:
        watcher.connect()
        mock_docker.assert_called_once_with(base_url="unix:///var/run/docker.sock")
        assert watcher._client is not None


@pytest.mark.asyncio
async def test_log_watcher_start_waits_for_docker():
    """Docker down at startup: the watcher retries instead of raising."""
    import asyncio
    from unittest.mock import patch

    import docker

    from src.monitors.log_watcher import LogWatcher

    watcher = LogWatcher(containers=[], error_patterns=["error"], ignore_patterns=[])
    attempts = iter([docker.errors.DockerException("no socket"), MagicMock()])

    def fake_client(**kwargs):
        result = next(attempts)
        if isinstance(result, Exception):
            raise result
        return result

    real_sleep = asyncio.sleep
    with patch("src.monitors.log_watcher.docker.DockerClient", side_effect=fake_client), \
         patch("src.monitors.log_watcher.asyncio.sleep", new=AsyncMock()):
        # start() now runs until stop(), so the list can be edited live.
        task = asyncio.create_task(watcher.start())
        for _ in range(500):
            if watcher._client is not None:
                break
            await real_sleep(0.01)
        assert watcher._client is not None
        assert not task.done(), "start() returned while the watcher should keep running"
        watcher.stop()
        await asyncio.wait_for(task, timeout=5)


@pytest.mark.asyncio
async def test_log_watcher_calls_on_error_for_matching_lines():
    from src.monitors.log_watcher import LogWatcher

    on_error = AsyncMock()
    watcher = LogWatcher(
        containers=["test-container"],
        error_patterns=["error", "fatal"],
        ignore_patterns=["DEBUG"],
        on_error=on_error,
    )

    # Mock the Docker client and container
    mock_client = MagicMock()
    mock_container = MagicMock()

    # Simulate log lines as an iterator (like real Docker logs)
    log_lines = [
        b"Normal log line\n",
        b"ERROR: Something went wrong\n",
        b"DEBUG: error in test\n",  # Should be ignored
        b"FATAL: Critical failure\n",
    ]

    mock_container.logs.return_value = iter(log_lines)
    mock_client.containers.get.return_value = mock_container
    watcher._client = mock_client
    watcher._running = True

    # Process logs - this will run the streaming in a thread
    await watcher._stream_logs("test-container")

    # Should be called twice (ERROR and FATAL, but not DEBUG)
    assert on_error.call_count == 2

    # Check the calls
    calls = on_error.call_args_list
    assert calls[0][0][0] == "test-container"
    assert "ERROR: Something went wrong" in calls[0][0][1]
    assert calls[1][0][0] == "test-container"
    assert "FATAL: Critical failure" in calls[1][0][1]


def test_log_watcher_stop():
    from src.monitors.log_watcher import LogWatcher

    watcher = LogWatcher(
        containers=["test"],
        error_patterns=["error"],
        ignore_patterns=[],
    )

    # Create mock tasks
    mock_task1 = MagicMock()
    mock_task2 = MagicMock()
    watcher._tasks = {"a": mock_task1, "b": mock_task2}
    watcher._running = True

    watcher.stop()

    assert watcher._running is False
    mock_task1.cancel.assert_called_once()
    mock_task2.cancel.assert_called_once()


@pytest.mark.asyncio
async def test_log_watcher_respects_ignore_manager():
    """Test that LogWatcher checks IgnoreManager before alerting."""
    from src.monitors.log_watcher import matches_error_pattern

    # This tests the existing function - we need to add ignore_manager support
    # First verify current behavior
    assert matches_error_pattern("Error occurred", ["error"], [])

    # Now test with ignore manager
    from src.alerts.ignore_manager import IgnoreManager

    ignore_manager = IgnoreManager(
        config_ignores={"plex": ["known issue"]},
        json_path="/tmp/test_ignores.json"
    )

    # This line should be ignored
    from src.monitors.log_watcher import should_alert_for_error
    assert not should_alert_for_error(
        container="plex",
        line="Error: known issue occurred",
        error_patterns=["error"],
        ignore_patterns=[],
        ignore_manager=ignore_manager,
    )

    # This line should alert
    assert should_alert_for_error(
        container="plex",
        line="Error: unknown problem",
        error_patterns=["error"],
        ignore_patterns=[],
        ignore_manager=ignore_manager,
    )


def test_self_log_filter_catches_main_logger():
    """Bot's own __main__ logger output should never trigger error detection.

    Regression test: the self-monitoring regex only matched `- src.` but
    main.py logs as `__main__`, causing a feedback loop where the bot's own
    'Alert queue full' warnings were detected as errors.
    """
    from src.monitors.log_watcher import matches_error_pattern

    error_patterns = ["error", "warning", "failed"]
    ignore_patterns = []

    # src.* logger -- already filtered
    assert matches_error_pattern(
        "2026-04-22 10:58:24,306 - src.monitors.log_watcher - INFO - Error detected",
        error_patterns, ignore_patterns,
    ) is False

    # __main__ logger -- was NOT filtered before the fix
    assert matches_error_pattern(
        "2026-04-22 09:59:43,666 - __main__ - WARNING - Alert queue full, dropping send resource alert",
        error_patterns, ignore_patterns,
    ) is False

    # Real application error should still match
    assert matches_error_pattern(
        "2026-04-22T09:58:24Z ERR failed to accept incoming stream",
        error_patterns, ignore_patterns,
    ) is True


def test_matches_error_pattern_cache_survives_list_rebuild():
    """Cache should work with new list objects containing identical patterns."""
    from src.monitors.log_watcher import matches_error_pattern

    errors1 = ["error", "fatal"]
    ignores1 = ["debug"]

    result1 = matches_error_pattern("something error happened", errors1, ignores1)
    assert result1 is True

    # Create NEW list objects with SAME content (simulates config reload)
    errors2 = list(errors1)
    ignores2 = list(ignores1)

    # id() would differ for new objects; tuple() should match
    assert id(errors1) != id(errors2)

    result2 = matches_error_pattern("something error happened", errors2, ignores2)
    assert result2 is True


def test_log_watcher_accepts_ignore_manager_and_buffer():
    """Test LogWatcher constructor accepts new parameters."""
    from src.monitors.log_watcher import LogWatcher
    from src.alerts.ignore_manager import IgnoreManager
    from src.alerts.recent_errors import RecentErrorsBuffer

    ignore_manager = IgnoreManager({}, json_path="/tmp/test.json")
    recent_buffer = RecentErrorsBuffer()

    watcher = LogWatcher(
        containers=["plex"],
        error_patterns=["error"],
        ignore_patterns=[],
        ignore_manager=ignore_manager,
        recent_errors_buffer=recent_buffer,
    )

    assert watcher.ignore_manager is ignore_manager
    assert watcher.recent_errors_buffer is recent_buffer


@pytest.mark.asyncio
async def test_stopped_container_does_not_hot_loop():
    """A stopped container ends a follow stream at once; the watcher must pause
    before re-querying Docker instead of spinning (audit 2026-09-22 L1)."""
    import asyncio
    from src.monitors import log_watcher as lw

    watcher = lw.LogWatcher(containers=["stopped"], error_patterns=["error"], ignore_patterns=[])
    mock_client = MagicMock()
    mock_container = MagicMock()
    mock_container.logs.side_effect = lambda **_: iter([])
    mock_client.containers.get.return_value = mock_container
    watcher._client = mock_client
    watcher._running = True

    with patch.object(lw, "LOG_STREAM_RETRY_SECONDS", 0.2):
        task = asyncio.create_task(watcher._watch_container("stopped"))
        await asyncio.sleep(0.5)
        watcher._running = False
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    assert mock_client.containers.get.call_count <= 4


@pytest.mark.asyncio
async def test_dropped_sentinel_does_not_strand_consumer():
    """If the end-of-stream sentinel is dropped, _stream_logs still returns
    once the stream thread has finished (audit 2026-09-22 L7)."""
    import asyncio
    from src.monitors.log_watcher import LogWatcher

    watcher = LogWatcher(containers=["c"], error_patterns=["error"], ignore_patterns=[])
    mock_client = MagicMock()
    mock_container = MagicMock()
    mock_container.logs.return_value = iter([b"hello\n"])
    mock_client.containers.get.return_value = mock_container
    watcher._client = mock_client
    watcher._running = True

    import queue
    from src.monitors.log_watcher import _END

    real_put = queue.Queue.put_nowait
    dropped = []

    def drop_sentinel(self: queue.Queue, item: object) -> None:  # type: ignore[type-arg]
        if item is _END:
            dropped.append(item)
            raise queue.Full
        real_put(self, item)

    with patch.object(queue.Queue, "put_nowait", drop_sentinel):
        await asyncio.wait_for(watcher._stream_logs("c"), timeout=5)
    assert dropped, "the sentinel was never offered, so this test proved nothing"


def test_stop_closes_open_streams():
    """stop() closes follow streams so blocked worker threads wake up."""
    from src.monitors.log_watcher import LogWatcher

    watcher = LogWatcher(containers=["c"], error_patterns=["error"], ignore_patterns=[])
    stream = MagicMock()
    watcher._streams.add(stream)
    watcher.stop()
    stream.close.assert_called_once()


@pytest.mark.asyncio
async def test_bot_watching_itself_skips_continuations_of_its_quiet_records():
    """v0.22.2 logged its startup message over several lines. Only the first
    carried the log prefix, so "9 for log errors" was judged alone and the bot
    alerted about itself. Real failures in the bot's container still alert."""
    from src.monitors.log_watcher import LogWatcher

    on_error = AsyncMock()
    watcher = LogWatcher(
        containers=["UnraidMonitorBot"],
        # Sam's live config: note INFO is an ignore pattern, which never sees
        # continuation lines because they carry no level.
        error_patterns=["error", "exception", "fatal", "failed", "critical", "panic", "traceback"],
        ignore_patterns=["DeprecationWarning", "DEBUG", "INFO"],
        on_error=on_error,
    )
    log_lines = [
        b"2026-10-07 22:16:06,713 - src.startup - INFO - Startup message:\n",
        b"\xf0\x9f\x9f\xa1 *Unraid Monitor is up* \xc2\xb7 v0.22.2\n",
        b"Watching 63 containers, 9 for log errors, 9 with auto-heal.\n",
        b"2026-10-07 22:16:06,911 - src.alerts.manager - INFO - Sent log error alert for x\n",
        b"2026-10-07 22:16:07,000 - src.monitors.memory_monitor - WARNING - Kill failed:\n",
        b"container plex refused, critical\n",
        # A real failure: an ERROR record's traceback still alerts
        b"2026-10-07 22:16:08,000 - src.startup - ERROR - Startup step failed\n",
        b"Traceback (most recent call last):\n",
        b"ValueError: config exception\n",
        # A traceback printed straight to stderr after a quiet record still alerts
        b"2026-10-07 22:16:09,000 - src.startup - INFO - All monitors started\n",
        b"Traceback (most recent call last):\n",
        # Another library's record ends the quiet run
        b"2026-10-07 22:16:10,000 - src.startup - INFO - one\n",
        b"2026-10-07 22:16:10,100 - aiogram.dispatcher - ERROR - Polling failed\n",
        b"fatal: connection reset\n",
    ]
    container = MagicMock()
    container.logs.return_value = iter(log_lines)
    client = MagicMock()
    client.containers.get.return_value = container
    watcher._client = client
    watcher._running = True

    await watcher._stream_logs("UnraidMonitorBot")

    alerted = [call.args[1] for call in on_error.call_args_list]
    assert alerted == [
        "Traceback (most recent call last):",
        "ValueError: config exception",
        "Traceback (most recent call last):",
        "2026-10-07 22:16:10,100 - aiogram.dispatcher - ERROR - Polling failed",
        "fatal: connection reset",
    ]
