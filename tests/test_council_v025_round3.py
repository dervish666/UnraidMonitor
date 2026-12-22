"""Fixes from the third council round on 0.25."""

import asyncio
import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.types import Message

import src.unraid.monitors.notification_monitor as relay
from src.bot.alert_callbacks import (
    mem_cancel_kill_callback, mem_restart_no_callback, mem_restart_yes_callback,
)
from src.bot.control_commands import (
    PromptClaims, create_ctrl_cancel_callback, create_ctrl_confirm_callback,
)
from src.constants import MEMORY_MAX_OWED_RESULTS, PARITY_STATUS_GAP_POLLS
from src.monitor_callbacks import make_memory_alert_handler
from src.monitors.memory_monitor import MemoryState, _OwedResult
from src.state import ContainerStateManager
from src.utils.formatting import escape_markdown, keyed_callback
from src.utils.sanitize import redact_secrets
from tests.test_council_v025_gaps import _info, _run_events
from tests.test_council_v025_memory import Host, results_sent
from tests.test_council_v025_monitors import _clock, _lifecycle, _paged_client
from tests.test_council_v025_round2 import _array
from tests.test_event_sequences import _container, _docker_monitor, _health_event
from tests.test_notification_monitor import _monitor, _notification
from tests.test_ups_monitor import ONLINE, build


# --- Confirm and Cancel -----------------------------------------------------------


def _prompt_tap(data: str) -> SimpleNamespace:
    message = SimpleNamespace(chat=SimpleNamespace(id=1), message_id=2, text="Stop app?")
    return SimpleNamespace(data=data, message=message, answer=AsyncMock())


def _prompt():
    controller = MagicMock()
    controller.is_protected.return_value = False
    controller.stop = AsyncMock(return_value="Stopped app")
    claims = PromptClaims()
    return (
        create_ctrl_confirm_callback(ContainerStateManager(), controller, claims),
        create_ctrl_cancel_callback(claims),
        controller,
    )


async def test_a_confirm_handled_after_a_cancel_does_nothing():
    confirm, cancel, controller = _prompt()
    await cancel(_prompt_tap("ctrl_cancel"))
    late = _prompt_tap("ctrl_confirm:stop:app")
    await confirm(late)
    controller.stop.assert_not_awaited()
    assert "cancelled" in late.answer.await_args.args[0]


async def test_a_cancel_handled_after_a_confirm_does_not_claim_to_have_cancelled():
    confirm, cancel, controller = _prompt()
    await confirm(_prompt_tap("ctrl_confirm:stop:app"))
    controller.stop.assert_awaited_once_with("app")
    late = _prompt_tap("ctrl_cancel")
    await cancel(late)
    assert "Too late" in late.answer.await_args.args[0]


def test_the_bot_registers_confirm_and_cancel_over_the_same_claims(monkeypatch):
    import src.bot.telegram_bot as telegram_bot

    given = []
    monkeypatch.setattr(
        telegram_bot, "create_ctrl_confirm_callback",
        lambda state, controller, claims: given.append(claims) or AsyncMock(),
    )
    monkeypatch.setattr(
        telegram_bot, "create_ctrl_cancel_callback",
        lambda claims: given.append(claims) or AsyncMock(),
    )
    telegram_bot.register_commands(MagicMock(), ContainerStateManager(), docker_client=MagicMock())
    assert len(given) == 2 and given[0] is given[1] and given[0] is not None


# --- A Telegram that hangs --------------------------------------------------------


async def _until(done, seconds: float = 2) -> None:
    async def poll():
        while not done():
            await asyncio.sleep(0.001)
    await asyncio.wait_for(poll(), seconds)


class _Loop:
    """The production loop of a Host, stopped on exit."""

    def __init__(self, host: Host):
        self.host = host
        host.monitor._check_interval = 0.001

    async def __aenter__(self):
        self.task = asyncio.create_task(self.host.monitor.start())

    async def __aexit__(self, *_):
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)


async def test_a_hanging_result_does_not_hold_back_the_next_stop():
    host, release = Host("a", "b"), asyncio.Event()
    host.percent = 97

    async def alert(title, *_):
        if title == "Container Stopped":
            await release.wait()
        host.alerts.append((title, ""))
        return True

    host.monitor._on_alert = alert
    async with _Loop(host):
        await _until(lambda: not host.running)
        assert "Container Stopped" not in host.titles
        release.set()
        await _until(lambda: host.titles.count("Container Stopped") == 2)


async def test_a_hanging_late_notice_does_not_stop_the_readings():
    host = Host("a", "b")
    host.telegram_down = True
    await host.at(97)
    assert await host.stop_next()
    host.percent = 60
    sends = []

    async def alert(title, message, *_):
        sends.append(message)
        if "Sent late" in message:
            await asyncio.Event().wait()
        return True

    host.monitor._on_alert = alert
    async with _Loop(host):
        await _until(lambda: any("Sent late" in m for m in sends))
        host.percent = 99
        await _until(lambda: not host.running)
    assert sum("Sent late" in m for m in sends) == 1, "one send at a time"


@pytest.mark.parametrize("percent", [92, 60])
async def test_a_hanging_warning_or_question_does_not_stop_the_readings(percent):
    host = Host("a", "b")
    if percent == 60:
        await host.at(97)
        await host.stop_next()
    host.percent, hung = percent, []

    async def hang(what, *_):
        if what in ("Memory Warning", "a"):
            hung.append(what)
            await asyncio.Event().wait()
        return True

    host.monitor._on_alert = host.monitor._on_ask_restart = hang
    async with _Loop(host):
        await _until(lambda: hung)
        host.percent = 97
        await _until(lambda: not host.running)


async def test_an_alert_that_fails_late_is_sent_again():
    host, release = Host("a"), asyncio.Event()
    host.monitor._check_interval = 0.001
    sends = []

    async def fail_late(title, *_):
        sends.append(title)
        if len(sends) == 1:
            await release.wait()
            return False
        return True

    host.monitor._on_alert = fail_late
    await host.at(92, times=2)
    assert sends == ["Memory Warning"], "still under way: not sent twice"
    release.set()
    await _until(lambda: not host.monitor._late_sends)
    await host.at(92, times=2)
    assert sends == ["Memory Warning"] * 2


async def test_a_send_that_raises_is_owed_like_one_refused():
    host = Host("a")
    answers = [RuntimeError("bad"), True, True, RuntimeError("bad"), True]
    host.monitor._on_alert = AsyncMock(side_effect=answers)
    await host.at(92, times=2)
    assert host.monitor._on_alert.await_count == 2, "the warning, twice"
    await host.at(97)
    assert await host.stop_next()
    await host.at(92)
    assert "Sent late" in host.monitor._on_alert.await_args.args[1]
    assert not host.monitor._owed_results


async def test_a_result_dropped_by_the_bound_during_its_send_takes_no_other_with_it():
    host, release, got = Host("a"), asyncio.Event(), []

    async def alert(_title, message, *_):
        await release.wait()
        got.append(message)
        return True

    host.monitor._on_alert = alert
    results = [f"stop {i}" for i in range(MEMORY_MAX_OWED_RESULTS + 1)]
    host.monitor._report("Container Stopped", results[0])
    await asyncio.sleep(0)
    for result in results[1:]:
        host.monitor._report("Container Stopped", result)
    release.set()
    await host.monitor._result_sender
    assert got == results


async def test_an_old_alert_that_fails_late_does_not_undo_a_no():
    host, release = Host("a"), asyncio.Event()
    host.monitor._check_interval = 0.001

    async def alert(title, *_):
        if "Docker Not Answering" in title:
            await release.wait()
            return False
        return True

    host.monitor._on_alert = alert
    host.docker_down = True
    await host.at(97)
    host.docker_down = False
    await host.at(97)
    assert await host.monitor.cancel_pending_kill(host.monitor._countdown_token)
    assert not await host.stop_next()
    release.set()
    await _until(lambda: not host.monitor._late_sends)
    await host.at(97, times=2)
    assert host.monitor.get_pending_kill() is None and host.running == {"a"}


async def test_a_critical_alert_still_going_out_is_withdrawn_when_the_countdown_ends(monkeypatch):
    host, release, delivered = Host("a"), asyncio.Event(), []

    async def slow(title, *_):
        if title == "Memory Critical":
            await release.wait()
        delivered.append(title)
        return True

    host.monitor._on_alert = slow
    real_wait = asyncio.wait
    monkeypatch.setattr(
        "src.monitors.memory_monitor.asyncio.wait",
        lambda tasks, timeout: real_wait(tasks, timeout=0.01),
    )
    await host.at(97)
    assert await host.stop_next()
    release.set()
    await _until(lambda: not host.monitor._late_sends)
    assert delivered == ["Container Stopped"]


async def test_a_warning_still_going_out_is_withdrawn_when_memory_is_safe():
    host, release, delivered = Host("a"), asyncio.Event(), []
    host.monitor._check_interval = 0.001

    async def slow(title, *_):
        await release.wait()
        delivered.append(title)
        return True

    host.monitor._on_alert = slow
    await host.at(92)
    await host.at(60)
    release.set()
    await _until(lambda: not host.monitor._late_sends)
    assert delivered == []


async def test_nothing_left_to_stop_is_said_once():
    host = Host("a")
    await host.at(97)
    await _cancelled_for(host, "a")
    await host.at(97, times=3)
    assert host.titles == ["Memory Critical", "Memory Critical - No Action Available"]


async def test_the_next_alert_after_a_failed_stop_is_not_withdrawn():
    host = Host("a", "b")
    host.stubborn = {"a"}
    await host.at(97)
    assert not await host.stop_next()
    assert host.titles.count("Memory Critical") == 2 and host.monitor.get_pending_kill() == "b"


async def test_a_second_climb_is_announced_while_docker_is_still_down():
    host = Host("a")
    host.docker_down = True
    await host.at(97)
    await host.at(92)
    await host.at(98)
    assert host.titles == ["Memory Critical - Docker Not Answering"] * 2


async def test_an_owed_alert_is_not_lost_while_an_old_question_is_open():
    host = Host("a")
    await host.at(97)
    await host.stop_next()
    await host.at(60, times=2)
    assert host.asked == ["a"]
    host.telegram_down = True
    await host.at(97)
    await host.at(91)
    host.telegram_down = False
    host.alerts.clear()
    await host.at(91, times=2)
    assert host.titles == ["Memory Warning"]


# --- What comes after a countdown -------------------------------------------------


async def _cancelled_for(host: Host, name: str) -> None:
    """The user stops *name* instead of the pending target."""
    assert (await host.monitor.kill_container(name)).success
    assert not await host.stop_next()


async def test_the_next_target_waits_for_the_last_stop_to_show():
    host = Host("a", "b")
    host.monitor._config.stabilization_wait = 180
    await host.at(97)
    await _cancelled_for(host, "b")
    await host.at(97, times=3)
    assert host.monitor.get_pending_kill() is None
    host.monitor._retarget_at = time.monotonic()
    await host.at(97)
    assert host.monitor.get_pending_kill() == "a"


async def test_a_no_after_the_next_target_was_chosen_still_means_no():
    host = Host("a", "b")
    await host.at(97)
    await _cancelled_for(host, "b")
    await host.at(97)
    assert await host.monitor.cancel_pending_kill(host.monitor._countdown_token)
    assert not await host.stop_next()
    await host.at(97, times=3)
    assert host.monitor.get_pending_kill() is None and host.running == {"a"}


async def test_a_no_after_stopping_another_container_still_means_no():
    host = Host("a", "b")
    await host.at(97)
    assert (await host.monitor.kill_container("b")).success
    assert await host.monitor.cancel_pending_kill(host.monitor._countdown_token)
    assert not await host.stop_next()
    await host.at(97, times=3)
    assert host.monitor.get_pending_kill() is None


async def test_restarting_the_target_lines_up_another():
    host = Host("a")
    real = host.monitor._docker.containers.get.side_effect

    def get(name):
        container = real(name)
        container.restart = lambda **_: None
        return container

    host.monitor._docker.containers.get.side_effect = get
    await host.at(97)
    assert (await host.monitor.restart_container("a")).success
    assert not await host.stop_next()
    await host.at(97)
    assert host.monitor.get_pending_kill() == "a"


async def test_an_owed_result_stays_behind_a_new_countdown():
    host = Host("a", "b")
    host.telegram_down = True
    await host.at(97)
    assert await host.stop_next()
    host.telegram_down = False
    await host.monitor._check_memory()
    host.monitor._state = MemoryState.NORMAL
    await results_sent(host.monitor)
    host.monitor._owed_results.append(_OwedResult("Container Stopped", "x"))
    host.alerts.clear()
    await host.at(97)
    assert host.titles == ["Memory Critical"]


async def test_a_question_asked_before_is_asked_again_after_a_new_stop():
    host = Host("a")
    await host.at(97)
    await host.stop_next()
    await host.at(60, times=2)
    host.docker_down = True  # nothing notices that "a" was started again
    await host.at(92)
    host.running.add("a")
    assert (await host.monitor.kill_container("a")).success
    host.docker_down = False
    await host.at(60, times=2)
    assert host.asked == ["a", "a"]


async def test_a_question_closes_once_a_warning_sees_the_container_running():
    host = Host("a")
    await host.at(97)
    await host.stop_next()
    await host.at(60, times=2)
    host.running.add("a")
    await host.at(92)
    assert host.monitor.killed_containers == []


# --- "Don't stop it" --------------------------------------------------------------


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("next_target", ["a", "b"])
async def test_an_old_card_does_not_cancel_the_next_countdown(next_target, legacy):
    host = Host("a", "b")
    await host.at(97)
    data = "mem_cancel_kill" if legacy else f"mem_cancel_kill:{host.monitor._countdown_token}"
    assert await host.stop_next()
    if next_target == "a":
        host.running.add("a")  # started again by hand: the same name, a new countdown
    await host.monitor._handle_critical(97)
    tap = SimpleNamespace(data=data, answer=AsyncMock(), message=MagicMock(answer=AsyncMock()))
    await mem_cancel_kill_callback(host.monitor)(tap)
    said = tap.answer.await_args.args[0]
    assert f"{next_target} is next" in said and "/cancel_kill" in said
    tap.message.answer.assert_not_awaited()
    assert await host.stop_next(), "the countdown went on"


async def test_the_restart_question_follows_the_late_news_of_the_stop():
    host = Host("a")
    host.telegram_down = True
    await host.at(97)
    assert await host.stop_next()
    await host.at(60, times=2)
    host.telegram_down = False
    await host.at(60)
    assert host.titles == ["Container Stopped"] and host.asked == []
    await host.at(60)
    assert host.asked == ["a"]


async def test_a_countdown_that_ends_without_a_stop_says_so():
    host = Host("a")
    host.monitor._on_alert = AsyncMock(return_value=True)
    await host.at(97)
    host.percent = 90
    assert not await host.stop_next()
    title, message, kind, *_ = host.monitor._on_alert.await_args.args
    assert kind == "notice"
    assert title == "Container Not Stopped"
    assert "90.0%, back under the 95% limit" in message and "a was left running" in message
    assert host.running == {"a"}


async def test_a_countdown_that_came_to_nothing_is_reported_silently():
    bot, chats = MagicMock(send_message=AsyncMock()), MagicMock()
    chats.get_all_chat_ids.return_value = [1]
    send = make_memory_alert_handler(chats, bot, escape_markdown)
    for kind, silent in (("notice", True), ("info", False)):
        assert await send("Container Not Stopped", "x", kind, [], [])
        assert bot.send_message.await_args.kwargs["disable_notification"] is silent
    assert "ℹ️" in bot.send_message.await_args_list[0].kwargs["text"]


async def test_a_lost_critical_alert_does_not_hold_up_the_stop():
    host = Host("a", "b")
    host.monitor._on_alert = AsyncMock(return_value=False)
    await host.at(97, times=2)
    assert host.monitor._on_alert.await_count == 1
    assert await host.stop_next()


@pytest.mark.parametrize("factory", [mem_restart_yes_callback, mem_restart_no_callback])
@pytest.mark.parametrize("name", ["a", "a" * 70])
async def test_a_closed_restart_question_claims_nothing_and_loses_its_buttons(factory, name):
    message = MagicMock(spec=Message, edit_text=AsyncMock(), edit_reply_markup=AsyncMock())
    tap = SimpleNamespace(
        data=keyed_callback("mem_restart_x:", name), answer=AsyncMock(), message=message,
    )
    await factory(Host("a").monitor)(tap)
    tap.answer.assert_awaited_once()
    said = tap.answer.await_args.args[0]
    assert "question is closed" in said and "#" not in said
    message.edit_text.assert_not_called()
    message.edit_reply_markup.assert_awaited_once_with(reply_markup=None)


async def test_an_old_no_button_does_not_point_at_start():
    tap = SimpleNamespace(data="mem_restart_no:abc…", answer=AsyncMock(), message=MagicMock())
    await mem_restart_no_callback(Host("a").monitor)(tap)
    assert "Nothing was restarted" in tap.answer.await_args.args[0]


# --- UPS --------------------------------------------------------------------------


@pytest.mark.parametrize("second_cut_delivered", [True, False])
async def test_a_flicker_does_not_lose_back_on_mains(monkeypatch, second_cut_delivered):
    clock = _clock(monkeypatch)
    battery = {"ups.status": "OB", "battery.charge": "80"}
    monitor, alerts = build([ONLINE, battery, ONLINE, battery, ONLINE])
    down = False

    async def send(**kw):
        return False if down else await alerts(**kw)

    monitor._on_alert = send
    for clock.now, down in ((0, False), (10, False), (20, True), (30, not second_cut_delivered), (40, False)):
        await monitor.check_once()
    assert alerts.titles == ["UPS on battery", "UPS back on mains"]


# --- Health events that overtake each other ---------------------------------------


def _live_docker(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monitor, bot, mutes = _docker_monitor(tmp_path, [])
    monitor._running, monitor._loop = True, asyncio.get_running_loop()
    health = ["unhealthy"]
    monitor._client.containers.get.side_effect = lambda _name: _container("sonarr", health[0])

    def feed(status):
        health[0] = status
        monitor._client.events.return_value = iter([_health_event("sonarr", status)])
        monitor._event_loop()

    async def next_event():
        return await asyncio.wait_for(monitor._pending_alerts.get(), 2)

    return monitor, bot, mutes, feed, next_event


async def test_a_recovery_during_a_reconcile_does_not_hide_the_next_failure(tmp_path, monkeypatch):
    monitor, bot, mutes, feed, next_event = _live_docker(tmp_path, monkeypatch)
    monitor._handle_event(_health_event("sonarr", "unhealthy"))
    monitor._unhealthy_pending["sonarr"] = "abc123"
    checks = []

    def is_muted(name):
        checks.append(name)
        if len(checks) == 2:  # past the reconcile's own check, before the mark
            feed("healthy")
        return False

    monkeypatch.setattr(mutes, "is_muted", is_muted)
    await monitor._reconcile_unhealthy()
    sent = len(bot.texts)
    feed("unhealthy")
    await monitor._handle_health_event(await next_event())
    assert len(bot.texts) == sent + 1


async def test_a_recovery_between_the_check_and_the_mark_does_not_hide_the_next_failure(
    tmp_path, monkeypatch,
):
    monitor, bot, _, feed, next_event = _live_docker(tmp_path, monkeypatch)
    feed("unhealthy")
    event = await next_event()
    real, threads = monitor._already_announced, []

    def check(name, cid):
        result = real(name, cid)
        if not threads:
            threads.append(threading.Thread(target=feed, args=("healthy",)))
            threads[0].start()
            threads[0].join(0.2)  # the lock holds it back
        return result

    monkeypatch.setattr(monitor, "_already_announced", check)
    await monitor._handle_health_event(event)
    await asyncio.to_thread(threads[0].join)
    sent = len(bot.texts)
    feed("unhealthy")
    await monitor._handle_health_event(await next_event())
    assert len(bot.texts) == sent + 1


# --- Redaction --------------------------------------------------------------------


@pytest.mark.parametrize("depth", [1, 2, 3])
def test_a_digest_header_in_nested_json_is_redacted_whole(depth):
    text = 'Digest username="admin", response="hunter2secret"'
    payload: object = {"Authorization": text, "ok": 1}
    for _ in range(depth):
        payload = {"raw": json.dumps(payload)}
    redacted = redact_secrets(json.dumps(payload))
    assert "hunter2secret" not in redacted and "admin" not in redacted
    inner = redacted
    for _ in range(depth):
        inner = json.loads(inner)["raw"]
    assert json.loads(inner) == {"Authorization": "Digest ***REDACTED***", "ok": 1}


@pytest.mark.parametrize("value", ['\\"CustomScheme hunter2secret\\"', "\\hunter2secret"])
def test_a_value_behind_a_backslash_is_redacted(value):
    assert redact_secrets(f"Authorization: {value}") == "Authorization: ***REDACTED***"


@pytest.mark.parametrize("line", [
    "ERROR 'HTTP_AUTHORIZATION': 'Basic hunter2secret'",
    "REDIRECT_HTTP_AUTHORIZATION=Basic hunter2secret",
    "proxy_authorization: Digest hunter2secret",
    "    [Authorization] => Basic hunter2secret",
    "'HTTP_AUTHORIZATION' => 'Basic hunter2secret',",
    '{"HTTP_AUTHORIZATION"=>"Basic hunter2secret", "a"=>1}',
    '{\\"HTTP_AUTHORIZATION\\"=>\\"Basic hunter2secret\\"}',
    "    [HTTP_AUTHORIZATION] => NTLM hunter2secret",
    '{\\"HTTP_AUTHORIZATION\\": \\"Basic hunter2secret\\"}',
])
def test_a_header_dumped_under_its_cgi_name_is_redacted(line):
    assert "hunter2secret" not in redact_secrets(line)


def test_a_long_run_of_backslashes_does_not_stall_the_redaction():
    for line in ('authorization\\"=\\"' + "\\" * 40000 + "x", 'authorization\\"=' + "\\" * 40000):
        started = time.perf_counter()
        redact_secrets(line)
        assert time.perf_counter() - started < 1


# --- Notification relay -----------------------------------------------------------


async def test_a_failed_write_of_what_is_owed_is_tried_again(tmp_path, monkeypatch):
    path = tmp_path / "seen.json"
    path.write_text(json.dumps({"seen": [str(i) for i in range(24)], "owed": []}))
    feed = [_notification(str(i), "ALERT", title=f"alert-{i}") for i in range(25)]
    monitor, _, _ = _monitor([], state_path=str(path), primed=False)
    monitor._client, _ = _paged_client(feed)
    monitor._on_alert = AsyncMock(return_value=False)
    write = MagicMock(side_effect=OSError("disk full"))
    with monkeypatch.context() as patched:
        patched.setattr(relay, "atomic_write_json", write)
        await monitor.check_once()
    write.assert_called_once()
    feed.insert(0, _notification("subfloor", "INFO"))
    await monitor.check_once()
    assert json.loads(path.read_text())["owed"] == ["24"]

    restarted, sent, _ = _monitor([], state_path=str(path), primed=False)
    restarted._client, _ = _paged_client(feed)
    await restarted.check_once()
    assert [title for title, _ in sent] == ["alert-24"]


async def test_what_is_owed_is_saved_when_every_send_fails(tmp_path):
    path = tmp_path / "seen.json"
    path.write_text(json.dumps(["old"]))
    monitor, _, _ = _monitor([], state_path=str(path), primed=False)
    monitor._client, _ = _paged_client([_notification(str(i), "ALERT") for i in range(30)])
    monitor._on_alert = AsyncMock(return_value=False)
    await monitor.check_once()
    assert len(json.loads(path.read_text())["owed"]) == 30


async def test_an_unchanged_relay_state_is_not_written_again(tmp_path, monkeypatch):
    path = tmp_path / "seen.json"
    monitor, _, _ = _monitor([], state_path=str(path), primed=False)
    monitor._client, _ = _paged_client([])
    await monitor.check_once()
    assert json.loads(path.read_text()) == {"seen": [], "owed": []}, "an empty feed primes too"
    write = MagicMock()
    monkeypatch.setattr(relay, "atomic_write_json", write)
    await monitor.check_once()
    write.assert_not_called()


# --- Parity -----------------------------------------------------------------------


async def test_a_missing_parity_status_does_not_end_the_run():
    send = AsyncMock(return_value=True)
    faulty = [{"name": "disk1", "status": "DISK_INVALID"}]
    monitor = _array([
        {"parityCheckStatus": {"status": "RUNNING"}, "disks": faulty},
        {"parityCheckStatus": None, "disks": faulty},
        {"parityCheckStatus": {"status": "COMPLETED", "errors": 9}},
    ], send)
    for expected in (1, 1, 2):
        await monitor.check_once()
        assert send.await_count == expected
    assert "Errors: 9" in send.await_args.kwargs["message"]


async def test_a_status_that_never_comes_back_stops_excusing_a_fault():
    send = AsyncMock(return_value=True)
    disks = [{"name": "disk1", "status": "DISK_INVALID"}]
    monitor = _array(
        [{"parityCheckStatus": {"status": "RUNNING"}, "disks": disks}]
        + [{"parityCheckStatus": None, "disks": disks}] * (PARITY_STATUS_GAP_POLLS + 1), send,
    )
    for _ in range(PARITY_STATUS_GAP_POLLS + 1):
        await monitor.check_once()
    assert send.await_count == 1
    await monitor.check_once()
    sent = [call.kwargs for call in send.await_args_list[1:]]
    assert "Final status: unknown" in sent[0]["message"] and "disk1" in str(sent[1])


async def test_a_new_parity_run_is_not_announced_before_the_last_result():
    running = {"parityCheckStatus": {"status": "RUNNING"}}
    refused, sent = 1, []

    async def send(**kw):
        nonlocal refused
        if "Final status" in kw["message"] and refused:
            refused -= 1
            return False
        sent.append(kw["message"].splitlines()[0])
        return True

    done = {"parityCheckStatus": {"status": "COMPLETED", "errors": 9}}
    monitor = _array([running, done, running, running], send)
    refused = 2
    for _ in range(3):
        await monitor.check_once()
    assert len(sent) == 1, "the new run waits for the last one's result"
    await monitor.check_once()
    assert [line.startswith("Final status") for line in sent] == [False, True, False]


# --- Rename -----------------------------------------------------------------------


def _renamed(tmp_path, monkeypatch, health="unhealthy"):
    monkeypatch.chdir(tmp_path)
    monitor, bot, _ = _docker_monitor(tmp_path, [])
    old = _info("old", "one", "running")
    old.health = health
    monitor._apply_snapshot([old], {"old": "one"} if health == "unhealthy" else {}, 1)
    renamed = _container("new", health)
    renamed.id = "one"
    monitor._client.containers.get.side_effect = None
    monitor._client.containers.get.return_value = renamed
    event = _lifecycle("new", "rename", "one")
    event["Actor"]["Attributes"]["oldName"] = "/old"
    return monitor, bot, event


async def test_a_rename_keeps_an_owed_unhealthy_alert(tmp_path, monkeypatch):
    monitor, bot, rename = _renamed(tmp_path, monkeypatch)
    await _run_events(monitor, [rename])
    await monitor._reconcile_unhealthy()
    assert len(bot.texts) == 1 and "new" in bot.texts[0]
    await monitor._reconcile_unhealthy()
    assert len(bot.texts) == 1


async def test_a_rename_does_not_announce_the_same_episode_again(tmp_path, monkeypatch):
    monitor, bot, rename = _renamed(tmp_path, monkeypatch)
    await monitor._reconcile_unhealthy()
    assert len(bot.texts) == 1
    await _run_events(monitor, [rename])
    await monitor._reconcile_unhealthy()
    assert len(bot.texts) == 1
    assert monitor._unhealthy_alerted == {"new": "one"}


async def test_a_health_event_queued_before_a_rename_alerts_under_the_new_name(tmp_path, monkeypatch):
    monitor, bot, rename = _renamed(tmp_path, monkeypatch, health="unhealthy")
    monitor._unhealthy_pending.clear()
    monitor._health_seq["old"] = 1
    queued = {**_lifecycle("old", "health_status: unhealthy", "one"), "_seq": 1}
    await _run_events(monitor, [rename])
    await monitor._handle_health_event(queued)
    assert bot.texts == []
    await monitor._reconcile_unhealthy()
    assert len(bot.texts) == 1 and "new" in bot.texts[0]


async def test_a_rename_during_the_send_still_owes_the_alert(tmp_path, monkeypatch):
    monitor, bot, rename = _renamed(tmp_path, monkeypatch)

    async def lost(**_):
        await _run_events(monitor, [rename])
        return False

    with monkeypatch.context() as patched:
        patched.setattr(monitor.alert_manager, "send_health_alert", lost)
        await monitor._reconcile_unhealthy()
    assert bot.texts == []
    await monitor._reconcile_unhealthy()
    assert len(bot.texts) == 1 and "new" in bot.texts[0]


async def test_renaming_a_healthy_container_says_nothing(tmp_path, monkeypatch):
    monitor, bot, rename = _renamed(tmp_path, monkeypatch, health="healthy")
    await _run_events(monitor, [rename])
    await monitor._reconcile_unhealthy()
    assert bot.texts == [] and not monitor._unhealthy_pending
