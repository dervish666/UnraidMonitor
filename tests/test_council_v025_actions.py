"""Council round 1 (v0.25): memory actions, /pull, redaction and what the user is told."""

import asyncio
import time
from datetime import datetime, timedelta, timezone
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.types import Message

from src.alerts.manager import AlertManager
from src.alerts.mute_manager import MuteManager
from src.bot.alert_callbacks import logs_callback, mem_cancel_kill_callback, mem_kill_callback
from src.bot.commands import format_container_details, logs_command
from src.bot.control_commands import create_ctrl_confirm_callback
from src.bot.ignore_command import IgnoreSelectionState, ignore_done_callback
from src.bot.mute_command import mute_command, unmute_command
from src.bot.nl_handler import create_nl_handler
from src.bot.setup_wizard import (
    SetupWizard, UnraidProbe, WizardState, create_adjust_callback, create_adjust_done_callback,
    create_host_handler, create_skip_unraid_callback, create_toggle_callback,
)
from src.config import MemoryConfig
from src.models import ContainerInfo
from src.monitor_callbacks import make_ask_restart_handler, make_memory_alert_handler
from src.monitors.memory_monitor import MemoryMonitor, MemoryState
from src.state import ContainerStateManager
from src.utils.formatting import fit_callback, keyed_callback
from src.utils.restart_guard import hold_restart, wait_until_safe
from src.utils.sanitize import display_log_tail, redact_secrets
from tests.test_pull_recreate_safety import FakeDocker, _attrs, _controller


def _info(name: str, **kwargs) -> ContainerInfo:
    fields = {"image": "app", "status": "running", "health": None, "started_at": None}
    return ContainerInfo(name=name, **{**fields, **kwargs})


def _message(text: str = "") -> MagicMock:
    message = MagicMock(spec=Message)
    message.text = text
    message.from_user = SimpleNamespace(id=1)
    message.chat = SimpleNamespace(id=8)
    message.message_id = 7
    message.date = datetime.now(timezone.utc)
    message.reply_to_message = None
    message.bot = None
    message.answer = AsyncMock()
    message.edit_text = AsyncMock()
    return message


def _tap(data: str, message: MagicMock | None = None) -> MagicMock:
    callback = MagicMock()
    callback.data = data
    callback.from_user = SimpleNamespace(id=1)
    callback.message = message or _message()
    callback.answer = AsyncMock()
    return callback


# --- Memory pressure ------------------------------------------------------------


def _memory(bot: MagicMock, **config) -> tuple[MemoryMonitor, MagicMock]:
    chats = MagicMock()
    chats.get_all_chat_ids.return_value = [1, 2]
    docker = MagicMock()
    target = docker.containers.get.return_value
    target.status, target.name = "running", "app"
    docker.containers.list.return_value = [target]
    settings = MemoryConfig.from_dict({"enabled": True, "killable_containers": ["app"], **config})
    settings.kill_delay_seconds = 0.001
    settings.stabilization_wait = 0
    monitor = MemoryMonitor(
        docker, settings,
        make_memory_alert_handler(chats, bot, lambda value: value),
        make_ask_restart_handler(chats, bot, lambda value: value),
    )
    monitor._container_memory_bytes = AsyncMock(return_value=0)
    monitor._system_memory = lambda: (91.0, 100)
    return monitor, target


def _texts(bot: MagicMock) -> list[str]:
    return [call.kwargs["text"] for call in bot.send_message.await_args_list]


async def test_a_stop_during_an_outage_is_reported_once_telegram_is_back():
    bot = MagicMock()
    bot.send_message = AsyncMock(side_effect=RuntimeError("down"))
    monitor, target = _memory(bot)
    monitor.get_memory_percent = lambda: 99
    await monitor._check_memory()
    assert await monitor._execute_kill_countdown()
    await monitor._result_sender
    target.stop.assert_called_once()

    bot.send_message = AsyncMock()
    monitor.get_memory_percent = lambda: 85
    await monitor._check_memory()
    await monitor._result_sender
    assert any("Container Stopped" in t and "Sent late" in t for t in _texts(bot))
    bot.send_message.reset_mock()
    await monitor._check_memory()
    assert monitor._result_sender.done() and not monitor._owed_results
    assert not any("Container Stopped" in t for t in _texts(bot))


async def test_a_lost_critical_alert_with_nothing_to_stop_is_repeated():
    bot = MagicMock()
    bot.send_message = AsyncMock(side_effect=RuntimeError("down"))
    monitor, _ = _memory(bot, killable_containers=[])
    monitor.get_memory_percent = lambda: 99
    await monitor._check_memory()
    bot.send_message = AsyncMock()
    await monitor._check_memory()
    await monitor._check_memory()
    assert len(_texts(bot)) == 2, "one alert, to each of the two chats"


async def test_cancel_works_while_the_alert_is_still_going_out():
    bot = MagicMock()
    monitor, target = _memory(bot)
    monitor.get_memory_percent = lambda: 99
    second_chat, finish = asyncio.Event(), asyncio.Event()

    async def send(**_kwargs):
        if bot.send_message.await_count == 2:
            second_chat.set()
            await finish.wait()

    bot.send_message = AsyncMock(side_effect=send)
    check = asyncio.create_task(monitor._check_memory())
    await second_chat.wait()
    assert await monitor.cancel_pending_kill()
    finish.set()
    await check
    assert not await monitor._execute_kill_countdown()
    target.stop.assert_not_called()


async def test_a_lost_restart_question_is_asked_again():
    bot = MagicMock()
    bot.send_message = AsyncMock(side_effect=RuntimeError("down"))
    monitor, _ = _memory(bot)
    monitor._state = MemoryState.RECOVERING
    monitor._killed_containers = ["app"]
    monitor._docker.containers.list.return_value = []
    monitor.get_memory_percent = lambda: 50
    await monitor._check_memory()
    bot.send_message = AsyncMock()
    await monitor._check_memory()
    await monitor._check_memory()
    assert len(_texts(bot)) == 2, "asked once, in each of the two chats"


async def test_a_memory_stop_button_never_reaches_a_different_container():
    prefix = "a" * 58
    old, new = prefix + "original", prefix + "replacement"
    state = ContainerStateManager()
    state.update(_info(new))
    monitor = MagicMock(pressure_active=True)
    monitor.kill_container = AsyncMock()
    for data in (keyed_callback("mem_kill:", old), fit_callback("mem_kill:", old)):
        callback = _tap(data)
        await mem_kill_callback(monitor, state=state)(callback)
        callback.answer.assert_awaited_once()
    monitor.kill_container.assert_not_awaited()


# --- /pull, confirmations and restarts --------------------------------------------


async def test_two_taps_on_one_confirmation_act_once():
    controller = MagicMock()
    controller.is_protected.return_value = False
    controller.restart = AsyncMock(return_value="ok")
    handler = create_ctrl_confirm_callback(ContainerStateManager(), controller)
    message = _message()
    await asyncio.gather(*(handler(_tap("ctrl_confirm:restart:app", message)) for _ in range(2)))
    controller.restart.assert_awaited_once()


@pytest.mark.parametrize("timeout", [120, 0])
async def test_pull_keeps_the_stop_timeout(timeout):
    docker = FakeDocker()
    attrs = _attrs()
    attrs["Config"]["StopTimeout"] = timeout
    docker.add("app", attrs)
    assert (await _controller(docker).pull_and_recreate("app")).startswith("✅")
    assert docker.created[0]["stop_timeout"] == timeout


async def test_a_cancelled_pull_still_finishes_the_swap():
    docker = FakeDocker()
    old = docker.add("app", _attrs())
    rename, started, go_on = old.rename, Event(), Event()

    def slow_rename(name):
        started.set()
        go_on.wait(timeout=2)
        rename(name)

    old.rename = slow_rename
    controller = _controller(docker)
    operation = asyncio.create_task(controller.pull_and_recreate("app"))
    assert await asyncio.to_thread(started.wait, 2)
    operation.cancel()
    with pytest.raises(asyncio.CancelledError):
        await operation
    assert "already being updated" in await controller.pull_and_recreate("app")
    assert not await wait_until_safe(0)
    go_on.set()
    assert await wait_until_safe(5)
    assert docker.get("app").status == "running"
    assert docker.get("app") is not old


async def test_the_restart_guard_does_not_yield_when_nothing_is_held():
    with pytest.raises(StopIteration) as done:
        wait_until_safe(5).send(None)
    assert done.value.value is True
    with hold_restart("x"):
        assert not await wait_until_safe(0)


# --- Redaction ------------------------------------------------------------------


@pytest.mark.parametrize("line", [
    "Authorization: Basic dXNlcjpodW50ZXIy",
    "{'Authorization': 'Basic dXNlcjpodW50ZXIy'}",
    '"proxy-authorization":"Digest dXNlcjpodW50ZXIy"',
    "authorization=dXNlcjpodW50ZXIy",
])
def test_authorization_headers_are_redacted(line):
    assert "dXNlcjpodW50ZXIy" not in redact_secrets(line)


def test_prose_about_authorization_is_left_alone():
    for line in ("Basic authentication enabled", "authorization failed for user bob"):
        assert redact_secrets(line) == line


# --- Setup wizard -------------------------------------------------------------------


@pytest.mark.parametrize(("factory", "data"), [
    (create_adjust_callback, "setup:adjust:priority"),
    (create_toggle_callback, "setup:toggle:priority:plex"),
    (create_adjust_done_callback, "setup:adjust_done"),
])
async def test_an_old_wizard_button_does_not_start_a_session(tmp_path, factory, data):
    wizard = SetupWizard(str(tmp_path / "config.yaml"), MagicMock())
    callback = _tap(data)
    await factory(wizard)(callback)
    assert not wizard.is_active(1)
    assert "expired" in callback.answer.await_args.args[0]


@pytest.mark.parametrize(("rejected", "hint"), [(True, "UNRAID_API_KEY"), (False, "hostname")])
async def test_a_failed_probe_says_what_to_fix_and_can_be_skipped(tmp_path, rejected, hint):
    docker = MagicMock()
    docker.containers.list.return_value = []
    wizard = SetupWizard(str(tmp_path / "config.yaml"), docker, unraid_api_key="k")
    wizard.start(1)
    wizard.test_unraid_connection = AsyncMock(
        return_value=UnraidProbe(False, 443, True, True, "no", key_rejected=rejected),
    )
    message = _message("192.168.0.190")
    await create_host_handler(wizard)(message)
    assert hint in message.answer.await_args.args[0]
    button = message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0]

    await create_skip_unraid_callback(wizard)(_tap(button.callback_data))
    session = wizard.get_session_data(1)
    assert session.scanned and session.unraid_host is None
    assert session.state is WizardState.REVIEW_CONTAINERS


# --- Commands -----------------------------------------------------------------------


async def test_mute_and_unmute_take_an_exact_name_first(tmp_path):
    state = ContainerStateManager()
    for name in ("plex", "plex-meta-manager"):
        state.update(_info(name))
    mutes = MuteManager(str(tmp_path / "mutes.json"))
    await mute_command(state, mutes)(_message("/mute Plex 2h"))
    assert mutes.is_muted("plex") and not mutes.is_muted("plex-meta-manager")
    mutes.add_mute("plex-meta-manager", timedelta(hours=1))
    await unmute_command(state, mutes)(_message("/unmute plex"))
    assert not mutes.is_muted("plex") and mutes.is_muted("plex-meta-manager")


async def test_the_ignore_picker_answers_before_the_model_runs():
    order: list[str] = []
    selection = IgnoreSelectionState()
    selection.set_pending(1, "app", ["boom"])
    selection.toggle_selection(1, 0)
    analyzer = MagicMock()
    analyzer.analyze_error = AsyncMock(side_effect=lambda **_k: order.append("model"))
    callback = _tap("ign_done")
    callback.answer = AsyncMock(side_effect=lambda *_a, **_k: order.append("answer"))
    await ignore_done_callback(MagicMock(), selection, analyzer)(callback)
    assert order == ["answer", "model"]


async def test_status_details_show_the_start_time_in_the_bot_timezone(monkeypatch):
    monkeypatch.setenv("TZ", "America/New_York")
    text = await format_container_details(
        _info("app", started_at=datetime(2026, 12, 22, 2, 45, tzinfo=timezone.utc)),
    )
    assert "Started: 2026-12-21 21:45:00" in text


async def test_logs_never_asks_docker_for_the_whole_log():
    state = ContainerStateManager()
    state.update(_info("app"))
    docker = MagicMock()
    docker.containers.get.return_value.logs.return_value = b"line"
    await logs_command(state, docker)(_message("/logs app -5"))
    assert docker.containers.get.return_value.logs.call_args.kwargs["tail"] == 1


async def test_chat_shows_typing_while_the_model_runs():
    message = _message("hello")
    message.bot = MagicMock(send_chat_action=AsyncMock())
    processor = MagicMock()

    async def process(**_kwargs):
        await asyncio.sleep(0)
        message.bot.send_chat_action.assert_awaited_once()
        return SimpleNamespace(response="hi", pending_action=None)

    processor.process = process
    await create_nl_handler(processor)(message)
    message.answer.assert_awaited_once()


async def test_an_instant_crash_reads_as_zero_uptime_not_unknown():
    bot = MagicMock(send_message=AsyncMock())
    await AlertManager(bot, chat_id=1).send_crash_alert("app", 1, "img", uptime_seconds=0)
    assert "unknown" not in bot.send_message.await_args.kwargs["text"]


async def test_ignore_similar_answers_the_tap_before_the_model_runs():
    from src.bot.ignore_command import ignore_similar_callback

    order: list[str] = []
    analyzer = MagicMock()
    analyzer.analyze_error = AsyncMock(side_effect=lambda **_k: order.append("model"))
    recent = MagicMock()
    recent.get_recent.return_value = ["boom"]
    callback = _tap("ignore_similar:app:boom")
    callback.answer = AsyncMock(side_effect=lambda *_a, **_k: order.append("answer"))
    await ignore_similar_callback(MagicMock(), analyzer, recent)(callback)
    assert order == ["answer", "model"], "answered once, first"
    callback.message.answer.assert_awaited_once()


# --- Memory pressure, second pass ----------------------------------------------


async def test_docker_not_answering_at_critical_memory_still_alerts_then_acts():
    bot = MagicMock()
    bot.send_message = AsyncMock()
    monitor, target = _memory(bot)
    monitor.get_memory_percent = lambda: 99
    listing = monitor._docker.containers.list
    listing.side_effect = RuntimeError("docker is busy")
    await monitor._check_memory()
    await monitor._check_memory()
    assert len(_texts(bot)) == 2, "told once, in each of the two chats"
    assert "Docker did not answer" in _texts(bot)[0]
    listing.side_effect = None
    await monitor._check_memory()
    assert monitor.get_pending_kill() == "app"


async def test_docker_not_answering_at_a_memory_warning_still_alerts():
    bot = MagicMock()
    bot.send_message = AsyncMock()
    monitor, _ = _memory(bot)
    monitor.get_memory_percent = lambda: monitor._config.warning_threshold
    monitor._docker.containers.list.side_effect = RuntimeError("docker is busy")
    await monitor._check_memory()
    assert "Docker did not answer" in _texts(bot)[0]


async def test_an_ignored_restart_question_does_not_silence_the_next_event():
    bot = MagicMock()
    bot.send_message = AsyncMock()
    monitor, target = _memory(bot)
    monitor._state = MemoryState.RECOVERING
    monitor._killed_containers = ["app"]
    monitor._docker.containers.list.return_value = []
    monitor.get_memory_percent = lambda: 50
    await monitor._check_memory()
    assert not monitor.pressure_active
    assert monitor.killed_containers == ["app"], "the question can still be answered"
    # Someone starts it by hand, and memory fills up again.
    monitor._docker.containers.list.return_value = [target]
    monitor.get_memory_percent = lambda: 99
    await monitor._check_memory()
    assert monitor.get_pending_kill() == "app"


async def test_an_old_restart_answer_does_not_reset_a_running_countdown():
    bot = MagicMock()
    bot.send_message = AsyncMock()
    monitor, _ = _memory(bot)
    monitor._killed_containers = ["other"]
    monitor.get_memory_percent = lambda: 99
    await monitor._check_memory()
    await monitor.decline_restart("other")
    assert monitor._state == MemoryState.CRITICAL


async def test_memory_that_recovers_during_the_countdown_stops_nothing():
    bot = MagicMock()
    bot.send_message = AsyncMock()
    monitor, target = _memory(bot)
    monitor.get_memory_percent = lambda: 99
    await monitor._check_memory()
    monitor.get_memory_percent = lambda: 70
    assert not await monitor._execute_kill_countdown()
    target.stop.assert_not_called()


async def test_a_cancel_that_lands_as_the_countdown_expires_wins():
    bot = MagicMock()
    bot.send_message = AsyncMock()
    monitor, target = _memory(bot)
    monitor.get_memory_percent = lambda: 99
    await monitor._check_memory()
    async with monitor._kill_lock:
        countdown = asyncio.create_task(monitor._execute_kill_countdown())
        await asyncio.sleep(0)
    event = monitor._kill_cancel_event
    # The wait times out, then blocks on this lock while the cancel arrives.
    await asyncio.sleep(0)
    await monitor._kill_lock.acquire()
    await asyncio.sleep(0.05)
    event.set()
    monitor._kill_lock.release()
    assert not await countdown
    target.stop.assert_not_called()


# --- Logs and buttons ----------------------------------------------------------


def _log_docker(text: str) -> MagicMock:
    docker = MagicMock()
    docker.containers.get.return_value.logs.return_value = text.encode()
    return docker


# Long enough to be cut in the middle of the password's own line.
_LEAKY = "start\ndb password=" + "hunter2secret" * 3 + " " + "x" * 3_930 + "\nend 🎬"


async def test_neither_log_view_shows_half_a_secret():
    state = ContainerStateManager()
    state.update(_info("plex"))
    message = _message("/logs plex")
    await logs_command(state, _log_docker(_LEAKY))(message)
    tap = _tap("logs:plex:50")
    await logs_callback(state, _log_docker(_LEAKY))(tap)
    for answer in (message.answer, tap.message.answer):
        shown = answer.await_args.args[0]
        assert "secret" not in shown
        assert "end 🎬" in shown
        assert len(shown.encode("utf-16-le")) // 2 <= 4096


@pytest.mark.parametrize("cut", range(3_900, 4_000, 7))
async def test_the_cut_never_exposes_the_tail_of_a_password(cut):
    text = "password=" + "hunter2secret" * 3 + " " + "x" * cut
    assert "secret" not in display_log_tail(text, 50, 3_960)


async def test_a_log_of_emoji_fits_telegrams_own_count():
    tail = display_log_tail("🎬" * 5_000, 50, 4_000, cut_mark="…(truncated)\n")
    assert len(tail.encode("utf-16-le")) // 2 <= 4_000


def test_a_plain_url_does_not_swallow_the_log_after_it():
    text = "listening on http://0.0.0.0:8080\nERROR disk full\nmail to admin@example.com"
    assert redact_secrets(text) == text


@pytest.mark.parametrize("url", ["http://sam:pa55@nas/", "postgres://u:p/a@db", "x://:onlypass@h"])
def test_url_passwords_are_still_redacted(url):
    redacted = redact_secrets(url)
    assert not any(secret in redacted for secret in ("pa55", "p/a", "onlypass"))


@pytest.mark.parametrize("unit", ["://a:", "a.", "eyJ", "http://h:1 ", "password.", "://", "x://aaaaaaa"])
def test_redaction_stays_fast_on_hostile_logs(unit):
    text = unit * (200_000 // len(unit))
    started = time.perf_counter()
    redact_secrets(text)
    assert time.perf_counter() - started < 5


async def test_a_button_for_a_removed_container_does_not_reach_a_similar_name():
    state = ContainerStateManager()
    state.update(_info("radarr-4k"))
    docker = _log_docker("x")
    tap = _tap("logs:radarr:50")
    tap.answer = AsyncMock()
    await logs_callback(state, docker)(tap)
    docker.containers.get.assert_not_called()
    assert "not found" in tap.answer.await_args.args[0]


async def test_a_dip_as_the_countdown_ends_does_not_park_the_monitor():
    bot = MagicMock()
    bot.send_message = AsyncMock()
    monitor, target = _memory(bot)
    monitor.get_memory_percent = lambda: 99
    await monitor._check_memory()
    critical = monitor._config.critical_threshold
    monitor.get_memory_percent = lambda: critical - 0.4
    assert not await monitor._execute_kill_countdown()
    monitor.get_memory_percent = lambda: 99
    await monitor._check_memory()
    assert monitor.get_pending_kill() == "app"


async def test_stopping_one_by_hand_still_lines_up_the_next():
    bot = MagicMock()
    bot.send_message = AsyncMock()
    monitor, first = _memory(bot, killable_containers=["app", "other"])
    other = MagicMock(status="running")
    other.name = "other"
    monitor._docker.containers.list.return_value = [first, other]
    monitor.get_memory_percent = lambda: 99
    await monitor._check_memory()
    assert (await monitor.kill_container("app")).success
    monitor._docker.containers.list.return_value = [other]
    assert not await monitor._execute_kill_countdown()
    await monitor._check_memory()
    assert monitor.get_pending_kill() == "other"


async def test_saying_no_stops_nothing_else_while_memory_stays_critical():
    bot = MagicMock()
    bot.send_message = AsyncMock()
    monitor, _ = _memory(bot)
    monitor.get_memory_percent = lambda: 99
    await monitor._check_memory()
    tap = _tap(f"mem_cancel_kill:{monitor._countdown_token}")
    tap.answer = AsyncMock()
    await mem_cancel_kill_callback(monitor)(tap)
    assert "Won't stop app. Nothing else" in tap.message.answer.await_args.args[0]
    assert not await monitor._execute_kill_countdown()
    await monitor._check_memory()
    assert monitor.get_pending_kill() is None
