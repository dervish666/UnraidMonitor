"""Fixes from the 0.25 council that nothing failed without, and the gaps the
second round found next to them."""

import asyncio
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import src.monitors.log_watcher as log_watcher
import src.utils.last_alive as last_alive
from src.bot.control_commands import resolve_container
from src.config import ResourceConfig
from src.models import ContainerInfo
from src.monitors.resource_monitor import ResourceMonitor
from src.restart import restart_bot
from src.utils.restart_guard import hold_restart
from src.utils.sanitize import redact_secrets
from tests.test_council_v025_docker_calls import _client, _sparse
from tests.test_council_v025_monitors import _array_monitor, _disk, _lifecycle
from tests.test_event_sequences import _docker_monitor, _pump


def _info(name: str, cid: str, status: str = "exited") -> ContainerInfo:
    return ContainerInfo(
        name=name, status=status, image="a", health=None, started_at=None, container_id=cid,
    )


async def _run_events(monitor, events) -> None:
    monitor._client.events.return_value = iter(events)
    try:
        await _pump(monitor)
    except ConnectionError:
        pass  # a stream that ends asks for a reconnect; only the events matter here


# --- Container state --------------------------------------------------------------


async def test_a_stopped_container_survives_an_unraid_update(tmp_path, monkeypatch):
    """Unraid updates a stopped container with rm and create, never a start."""
    monkeypatch.chdir(tmp_path)
    monitor, _, _ = _docker_monitor(tmp_path, [])
    monitor.state_manager.update(_info("app", "one"))
    await _run_events(monitor, [
        _lifecycle("app", "destroy", "one"), _lifecycle("app", "create", "two"),
    ])
    assert monitor.state_manager.get_all_names() == {"app"}
    assert resolve_container(monitor.state_manager, "app")[0] is not None


async def test_a_renamed_container_leaves_its_old_name(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monitor, _, _ = _docker_monitor(tmp_path, [])
    monitor.state_manager.update(_info("old", "one"))
    rename = _lifecycle("new", "rename", "one")
    rename["Actor"]["Attributes"]["oldName"] = "/old"
    await _run_events(monitor, [rename])
    assert monitor.state_manager.get_all_names() == {"new"}


async def test_a_template_update_is_not_a_new_container(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monitor, _, _ = _docker_monitor(tmp_path, [])
    asked = []
    monitor._on_new_container = lambda name: None
    real = monitor._queue_alert
    monkeypatch.setattr(
        monitor, "_queue_alert",
        lambda item, kind: asked.append(item["Actor"]["Attributes"]["name"])
        if kind == "new container" else real(item, kind),
    )
    monitor._apply_snapshot([_info("known", "one")], {}, 1)
    await _run_events(monitor, [
        _lifecycle("known", "destroy", "one"), _lifecycle("known", "create", "two"),
        _lifecycle("fresh", "create", "three"),
        _lifecycle("fresh", "destroy", "three"), _lifecycle("fresh", "create", "four"),
    ])
    assert asked == ["fresh"]


# --- Restart and shutdown ---------------------------------------------------------


async def test_a_restart_waits_for_a_running_pull():
    store = MagicMock()
    store.get_all_chat_ids.return_value = []
    with patch("src.restart.os.execv") as execv:
        with hold_restart("the update of app"):
            task = asyncio.create_task(restart_bot(MagicMock(), store))
            await asyncio.sleep(0.05)
            execv.assert_not_called()
        await asyncio.wait_for(task, 5)
        execv.assert_called_once()


# --- Logs -------------------------------------------------------------------------


async def test_a_stream_ends_when_its_end_marker_was_dropped(monkeypatch):
    monkeypatch.setattr(log_watcher, "LOG_QUEUE_MAX_LINES", 5)

    class LostMarker(log_watcher.queue.Queue):
        def put_nowait(self, item):
            if item is log_watcher._END:
                raise log_watcher.queue.Full
            super().put_nowait(item)

    monkeypatch.setattr(log_watcher.queue, "Queue", LostMarker)
    container = MagicMock(attrs={"State": {"Status": "running"}})
    container.logs.side_effect = lambda **_: iter([b"x\n"])
    client = MagicMock()
    client.containers.get.return_value = container
    watcher = log_watcher.LogWatcher(["app"], ["zzz"], [])
    watcher._client, watcher._running = client, True

    class SlowToFinish(ThreadPoolExecutor):
        """The loop drains the line and waits again before the thread is done."""

        def submit(self, fn, /, *args, **kwargs):
            def run():
                fn(*args, **kwargs)
                time.sleep(0.05)
            return super().submit(run)

    watcher._thread_pool = SlowToFinish(1)
    await asyncio.wait_for(watcher._stream_logs("app"), 1)


async def test_a_second_short_run_of_a_stopped_container_is_read():
    container = MagicMock(id="one")
    container.logs.side_effect = lambda **_: iter([b"line\n"])
    client = MagicMock()
    client.containers.get.return_value = container
    watcher = log_watcher.LogWatcher(["app"], ["zzz"], [])
    watcher._client, watcher._running = client, True
    for finished in ("t1", "t1", "t2"):
        container.attrs = {"State": {"Status": "exited", "FinishedAt": finished}}
        await asyncio.wait_for(watcher._stream_logs("app"), 2)
    assert container.logs.call_count == 2


# --- Data and readings ------------------------------------------------------------


async def test_a_closed_census_is_not_put_back_by_a_beat_in_progress(tmp_path, monkeypatch):
    path = tmp_path / "last_alive.json"
    record = last_alive.LastAlive(path=str(path))
    record.arm()
    record._census = last_alive.Census(datetime.now(timezone.utc), ["x"])
    writing, go = threading.Event(), threading.Event()
    real = last_alive.atomic_write_json

    def slow(target, data):
        if not writing.is_set():
            writing.set()
            assert go.wait(2)
        real(target, data)

    monkeypatch.setattr(last_alive, "atomic_write_json", slow)
    beat = asyncio.create_task(record.beat())
    assert await asyncio.to_thread(writing.wait, 2)
    closing = asyncio.create_task(record.close_census())
    # The bot goes on working while the beat holds the lock on a slow disk.
    await asyncio.sleep(0.02)
    assert not closing.done()
    go.set()
    await asyncio.gather(beat, closing)
    assert "census" not in json.loads(path.read_text())


async def test_a_reused_resource_reading_expires(monkeypatch):
    container = _sparse("db")
    monitor = ResourceMonitor(_client(container), ResourceConfig(), MagicMock(), MagicMock())
    now = [1000.0]
    monkeypatch.setattr("src.monitors.resource_monitor.time.monotonic", lambda: now[0])
    for now[0] in (1000.0, 1009.0, 1011.0):
        await monitor.get_all_stats()
    assert container.stats.call_count == 2


# --- Array ------------------------------------------------------------------------


async def test_a_second_parity_run_has_its_own_start_notice():
    running = {"parityCheckStatus": {"status": "RUNNING", "correcting": True}}
    done = {"parityCheckStatus": {"status": "COMPLETED", "errors": 0}}
    send = AsyncMock(return_value=True)
    monitor = _array_monitor([running, done, running], send)
    for _ in range(3):
        await monitor.check_once()
    titles = [call.kwargs["title"] for call in send.await_args_list]
    assert titles[0] == titles[2] == "Parity operation running"


async def test_an_emptied_slot_is_not_back_to_normal():
    send = AsyncMock(return_value=True)
    monitor = _array_monitor([_disk("DISK_DSBL"), _disk("DISK_NP")], send)
    for _ in range(2):
        await monitor.check_once()
    assert send.await_count == 1


async def test_a_lost_back_to_normal_is_sent_again():
    send = AsyncMock(side_effect=[True, False, True])
    monitor = _array_monitor([_disk("DISK_DSBL")] + [_disk("DISK_OK")] * 3, send)
    for _ in range(4):
        await monitor.check_once()
    titles = [call.kwargs["title"] for call in send.await_args_list]
    assert len(titles) == 3 and titles[1] == titles[2] and "back to normal" in titles[1]


# --- Redaction --------------------------------------------------------------------


@pytest.mark.parametrize("line", [
    "Pulling https://registry.example.com:5000/v2/repo/app@sha256:abcdef123456",
    "GET http://192.168.1.10:8080/api/v1/users/alice@example.com 500",
])
def test_a_port_and_a_path_are_not_a_password(line):
    assert redact_secrets(line) == line


@pytest.mark.parametrize("url", [
    "http://bob:hunter22@nas", "http://bob:hun/ter22@nas", "rtsp://cam:12345@10.0.0.9/s",
])
def test_a_password_in_a_url_is_still_hidden(url):
    assert redact_secrets(f"open {url}").startswith("open ") and "***:***@" in redact_secrets(url)
