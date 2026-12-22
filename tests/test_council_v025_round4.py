"""Fixes from the fourth council round on 0.25."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import docker
import pytest

from src.bot.alert_callbacks import mem_restart_yes_callback
from src.bot.nl_handler import create_nl_confirm_callback, create_nl_handler
from src.bot.unraid_commands import _format_disk_line
from src.constants import NOTIFICATION_MAX_PAGES, NOTIFICATION_PAGE_SIZE
from tests.test_council_v025_gaps import _run_events
from tests.test_council_v025_memory import Host
from tests.test_council_v025_monitors import _paged_client
from tests.test_council_v025_round2 import _array
from tests.test_council_v025_round3 import _Loop, _renamed, _until
from tests.test_nl_confirmation import Chat, _ask, _controller, _end, _processor, _tool_turn
from tests.test_notification_monitor import _monitor, _notification


# --- Rename -----------------------------------------------------------------------


async def test_a_failed_inspect_after_a_rename_keeps_the_owed_alert(tmp_path, monkeypatch):
    monitor, bot, rename = _renamed(tmp_path, monkeypatch)
    monitor._client.containers.get.side_effect = docker.errors.APIError("busy")
    await _run_events(monitor, [rename])
    assert monitor.state_manager.get_all_names() == {"new"}
    await monitor._reconcile_unhealthy()
    assert len(bot.texts) == 1 and "new" in bot.texts[0]


# --- Restart questions ------------------------------------------------------------


async def test_a_restart_question_still_going_out_is_withdrawn_when_memory_climbs():
    host, release, asked = Host("a", "b"), asyncio.Event(), []
    await host.at(97)
    assert await host.stop_next()

    async def slow(name):
        await release.wait()
        asked.append(name)
        return True

    host.monitor._on_ask_restart = slow
    host.percent = 60
    async with _Loop(host):
        await _until(lambda: host.monitor._late_sends)
        host.percent = 99
        await _until(lambda: not host.running)
        release.set()
        await _until(lambda: not host.monitor._late_sends)
        assert asked == []
        host.percent = 60
        await _until(lambda: len(asked) == 2)
    assert asked == ["a", "b"], "asked again once it is true"


@pytest.mark.parametrize("percent,starts", [(99, False), (90, False), (85, True)])
async def test_yes_does_not_start_a_container_while_memory_is_high(percent, starts):
    host = Host("a")
    await host.at(97)
    assert await host.stop_next()
    await host.at(60, times=2)
    host.percent = percent
    tap = SimpleNamespace(data="mem_restart_yes:a", answer=AsyncMock(), message=MagicMock())
    await mem_restart_yes_callback(host.monitor)(tap)
    assert ("a" in host.running) is starts
    if not starts:
        assert f"{percent}% again" in tap.answer.await_args.args[0]
        assert host.monitor.killed_containers == ["a"], "the question stays open"


# --- The countdown ----------------------------------------------------------------


@pytest.mark.parametrize("arrives", [False, True])
async def test_the_countdown_runs_once_from_the_alert_or_from_a_send_that_hangs(monkeypatch, arrives):
    host, waits = Host("a", "b"), []
    host.monitor._config.kill_delay_seconds = 60
    real_wait, real_wait_for = asyncio.wait, asyncio.wait_for

    async def alert(title, *_):
        if title == "Memory Critical" and not arrives:
            await asyncio.Event().wait()
        return True

    def wait(tasks, timeout):
        return real_wait(tasks, timeout=0.01)

    def wait_for(awaitable, timeout):
        waits.append(timeout)
        return real_wait_for(awaitable, 0.001)

    host.monitor._on_alert = alert
    monkeypatch.setattr("src.monitors.memory_monitor.asyncio.wait", wait)
    await host.at(97)
    monkeypatch.setattr("src.monitors.memory_monitor.asyncio.wait_for", wait_for)
    assert await host.stop_next()
    assert waits == [60 if arrives else 0]

    # The next countdown is its own: an earlier hung alert does not shorten it.
    arrives = True
    monkeypatch.setattr("src.monitors.memory_monitor.asyncio.wait_for", real_wait_for)
    await host.monitor._handle_critical(97)
    assert host.monitor.get_pending_kill() == "b"
    assert not host.monitor._countdown_spent


# --- Notification relay -----------------------------------------------------------


async def test_a_burst_past_the_page_limit_does_not_forget_an_owed_alert(tmp_path):
    path = tmp_path / "relay.json"
    seen = [f"old-{i}" for i in range(NOTIFICATION_PAGE_SIZE - 1)]
    path.write_text(json.dumps({"seen": seen, "owed": []}))
    known = [_notification(key, "INFO") for key in seen]
    target = _notification("target", "ALERT")
    feed = [*known, target]
    monitor, _, _ = _monitor([], state_path=str(path), primed=False)
    monitor._client, _ = _paged_client(feed)
    monitor._on_alert = AsyncMock(return_value=False)
    await monitor.check_once()
    burst = [
        _notification(f"burst-{i}", "INFO")
        for i in range(NOTIFICATION_PAGE_SIZE * NOTIFICATION_MAX_PAGES)
    ]
    feed[:0] = burst
    await monitor.check_once()
    assert json.loads(path.read_text())["owed"] == ["target"]
    feed[:] = [burst[0], *known, target]
    monitor._on_alert = AsyncMock(return_value=True)
    assert await monitor.check_once() == 1
    feed[:] = known
    await monitor.check_once()
    assert json.loads(path.read_text())["owed"] == []


async def test_an_owed_notification_archived_in_unraid_is_dropped(tmp_path):
    path = tmp_path / "relay.json"
    path.write_text(json.dumps({"seen": ["old"], "owed": ["gone"]}))
    monitor, _, _ = _monitor([], state_path=str(path), primed=False)
    monitor._client, _ = _paged_client([_notification("old", "INFO")])
    await monitor.check_once()
    assert json.loads(path.read_text())["owed"] == []


# --- Parity -----------------------------------------------------------------------


@pytest.mark.parametrize("last", [None, {"status": "RUNNING", "correcting": None}])
async def test_a_check_proved_read_only_never_excuses_a_disk_fault(last):
    send = AsyncMock(return_value=True)
    fault = [{"name": "disk1", "status": "DISK_INVALID"}]
    monitor = _array([
        {"parityCheckStatus": {"status": "RUNNING", "correcting": None}},
        {"parityCheckStatus": {"status": "RUNNING", "correcting": False}},
        {"parityCheckStatus": last, "disks": fault},
    ], send)
    for _ in range(3):
        await monitor.check_once()
    assert send.await_count == 2 and "disk1" in str(send.await_args.kwargs)


@pytest.mark.parametrize("errors,follow_ups", [(9, 1), (0, 0)])
async def test_an_error_count_that_comes_after_the_finish_is_reported(errors, follow_ups):
    send = AsyncMock(return_value=True)
    finished = {"status": "COMPLETED", "correcting": False}
    monitor = _array([
        {"parityCheckStatus": {"status": "RUNNING", "correcting": False}},
        {"parityCheckStatus": {**finished, "errors": None}},
        *[{"parityCheckStatus": {**finished, "errors": errors}}] * 2,
    ], send)
    for _ in range(4):
        await monitor.check_once()
    sent = [call.kwargs["message"] for call in send.await_args_list[2:]]
    assert len(sent) == follow_ups
    assert all("Errors: 9" in message for message in sent)


async def test_a_new_run_ends_the_wait_for_the_last_count():
    send = AsyncMock(return_value=True)
    monitor = _array([
        {"parityCheckStatus": {"status": "RUNNING"}},
        {"parityCheckStatus": {"status": "COMPLETED", "errors": None}},
        {"parityCheckStatus": {"status": "RUNNING"}},
        {"parityCheckStatus": {"status": "COMPLETED", "errors": 9}},
        {"parityCheckStatus": {"status": "COMPLETED", "errors": 9}},
    ], send)
    for _ in range(5):
        await monitor.check_once()
    assert send.await_count == 4


def test_a_disk_without_a_status_gets_no_green_tick():
    line = _format_disk_line({"name": "disk1", "status": None})
    assert "UNKNOWN" in line and "✅" not in line
    assert "✅" in _format_disk_line({"name": "disk1", "status": "DISK_OK"})


# --- Chat -------------------------------------------------------------------------


async def test_a_hanging_typing_indicator_does_not_keep_the_last_confirmation_alive():
    processor = _processor(
        _tool_turn(("stop_container", {"name": "plex"})), _end("Please confirm."), _end("Fine."),
    )
    chat, controller = Chat(), _controller()
    old = await _ask(processor, chat, "stop plex")
    message = chat.incoming("show status")
    typing = asyncio.Event()

    async def hang(**_):
        typing.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            typing.clear()
            raise

    message.bot.send_chat_action = hang
    process = processor.process

    async def started(**kwargs):
        await asyncio.wait_for(typing.wait(), 1)
        return await process(**kwargs)

    processor.process = started
    await asyncio.wait_for(create_nl_handler(processor)(message), 1)
    await asyncio.sleep(0)
    assert not typing.is_set(), "typing must not go on after the answer"
    await create_nl_confirm_callback(processor, controller)(chat.tap(old, 0))
    controller.stop.assert_not_awaited()
