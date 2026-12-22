"""Fixes from the fourth council round on 0.25."""

import asyncio
import json
import time
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import docker
import pytest
from aiogram.types import Message

from src.bot.alert_callbacks import mem_restart_no_callback, mem_restart_yes_callback
from src.bot.nl_handler import create_nl_confirm_callback, create_nl_handler
from src.bot.unraid_commands import _format_disk_line
from src.constants import NOTIFICATION_MAX_PAGES, NOTIFICATION_PAGE_SIZE
from src.monitor_callbacks import make_memory_alert_handler
from src.utils.sanitize import redact_secrets
from tests.test_council_v025_gaps import _info, _run_events
from tests.test_council_v025_memory import Host
from tests.test_council_v025_monitors import _lifecycle, _paged_client
from tests.test_council_v025_round2 import _array
from tests.test_council_v025_round3 import _Loop, _renamed, _until
from tests.test_event_sequences import _docker_monitor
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


async def test_a_rename_of_a_replacement_does_not_inherit_the_old_announcement(tmp_path, monkeypatch):
    monitor, bot, rename = _renamed(tmp_path, monkeypatch)
    monitor._unhealthy_alerted["old"] = "predecessor"
    await _run_events(monitor, [rename])
    await monitor._reconcile_unhealthy()
    assert len(bot.texts) == 1 and "new" in bot.texts[0]


async def test_a_rename_leaves_a_replacement_under_the_old_name_alone(tmp_path, monkeypatch):
    monitor, _, _ = _renamed(tmp_path, monkeypatch)
    monitor.state_manager.update(_info("old", "two", "running"))
    monitor._rename_state("old", "new", "one")
    assert monitor.state_manager.get("old").container_id == "two"
    assert monitor.state_manager.get("new") is None


async def test_a_renamed_announcement_survives_a_bot_restart(tmp_path, monkeypatch):
    monitor, _, rename = _renamed(tmp_path, monkeypatch)
    monitor._alerted_path = str(tmp_path / "alerted.json")
    await monitor._reconcile_unhealthy()
    await _run_events(monitor, [rename])
    assert json.loads((tmp_path / "alerted.json").read_text()) == {"new": "one"}


async def test_a_reconcile_pass_during_a_rename_does_not_lose_the_alert(tmp_path, monkeypatch):
    monitor, bot, rename = _renamed(tmp_path, monkeypatch)
    loop, renamed = asyncio.get_running_loop(), monitor._client.containers.get.return_value

    def get(_name):
        asyncio.run_coroutine_threadsafe(monitor._reconcile_unhealthy(), loop).result(2)
        return renamed

    monitor._client.containers.get.side_effect = get
    await _run_events(monitor, [rename])
    await monitor._reconcile_unhealthy()
    assert len(bot.texts) == 1 and "new" in bot.texts[0]


@pytest.mark.parametrize("cid,kept", [("one", "unhealthy"), ("two", "healthy")])
async def test_a_health_event_counts_when_its_inspect_fails(tmp_path, monkeypatch, cid, kept):
    monitor, _, _ = _renamed(tmp_path, monkeypatch, health="healthy")
    monitor._client.containers.get.side_effect = docker.errors.APIError("busy")
    await _run_events(monitor, [_lifecycle("old", "health_status: unhealthy", cid)])
    assert monitor.state_manager.get("old").health == kept


async def test_a_new_container_is_known_from_its_health_event(tmp_path, monkeypatch):
    """Every inspect since it was created failed, so the state had no entry."""
    monkeypatch.chdir(tmp_path)
    monitor, bot, mutes = _docker_monitor(tmp_path, [])
    monitor._client.containers.get.side_effect = docker.errors.APIError("busy")
    mutes.add_mute("app", timedelta(minutes=5))
    event = _lifecycle("app", "health_status: unhealthy", "two")
    event["Actor"]["Attributes"]["image"] = "repo/app"
    await _run_events(monitor, [
        _lifecycle("app", "create", "two"), _lifecycle("app", "start", "two"), event,
    ])
    known = monitor.state_manager.get("app")
    assert (known.image, known.container_id) == ("repo/app", "two")
    mutes.remove_mute("app")
    await monitor._reconcile_unhealthy()
    assert len(bot.texts) == 1


@pytest.mark.parametrize("cid,alerts", [("one", 0), ("another", 1)])
async def test_a_container_that_stopped_is_not_announced_when_its_inspect_fails(
    tmp_path, monkeypatch, cid, alerts,
):
    monkeypatch.chdir(tmp_path)
    monitor, bot, mutes = _docker_monitor(tmp_path, [])
    monitor._client.containers.get.side_effect = docker.errors.APIError("busy")
    mutes.add_mute("app", timedelta(minutes=5))
    await _run_events(monitor, [_lifecycle("app", "die", "one")])
    assert monitor.state_manager.get("app") is None, "an exit makes no container known"
    await _run_events(monitor, [
        _lifecycle("app", "health_status: unhealthy", "one"), _lifecycle("app", "die", cid),
    ])
    mutes.remove_mute("app")
    await monitor._reconcile_unhealthy()
    assert len(bot.texts) == alerts


@pytest.mark.parametrize("renamed,status", [(True, "running"), (False, "running"), (False, "exited")])
async def test_a_muted_alert_survives_failed_inspects(tmp_path, monkeypatch, renamed, status):
    """It was dropped for the "healthy" the state still had."""
    monkeypatch.chdir(tmp_path)
    monitor, bot, mutes = _docker_monitor(tmp_path, [])
    monitor.state_manager.update(_info("old", "one", status))
    monitor._client.containers.get.side_effect = docker.errors.APIError("busy")
    mutes.add_mute("old", timedelta(minutes=5))
    await _run_events(monitor, [_lifecycle("old", "health_status: unhealthy", "one")])
    assert bot.texts == []
    mutes.remove_mute("old")
    if renamed:
        rename = _lifecycle("new", "rename", "one")
        rename["Actor"]["Attributes"]["oldName"] = "/old"
        await _run_events(monitor, [rename])
    await monitor._reconcile_unhealthy()
    assert len(bot.texts) == 1


# --- Restart questions ------------------------------------------------------------


async def test_every_question_still_going_out_is_withdrawn():
    host, hang = Host("a", "b"), asyncio.Event()
    await host.at(97)
    assert await host.stop_next()
    await host.monitor._handle_critical(97)
    assert await host.stop_next()
    host.monitor._on_ask_restart = lambda _name: hang.wait()
    host.monitor._check_interval = 0.001
    await host.at(60, times=3)
    assert len(host.monitor._late_sends) == 2
    await host.at(85)
    await _until(lambda: not host.monitor._late_sends)
    assert not host.monitor._restart_asked


async def test_no_while_yes_is_starting_the_container_promises_nothing():
    host = Host("a")
    await host.at(97)
    assert await host.stop_next()
    await host.at(60, times=2)
    loop = asyncio.get_running_loop()
    no = SimpleNamespace(data="mem_restart_no:a", answer=AsyncMock(), message=MagicMock())
    again = SimpleNamespace(data="mem_restart_yes:a", answer=AsyncMock(), message=MagicMock())
    get = host.monitor._docker.containers.get.side_effect

    def slow(name):
        tap = mem_restart_no_callback(host.monitor)(no)
        asyncio.run_coroutine_threadsafe(tap, loop).result(2)
        return get(name)

    host.monitor._docker.containers.get.side_effect = slow
    yes = SimpleNamespace(data="mem_restart_yes:a", answer=AsyncMock(), message=MagicMock())
    await mem_restart_yes_callback(host.monitor)(yes)
    assert "a" in host.running
    assert "question is closed" in no.answer.await_args.args[0]
    assert await host.monitor.confirm_restart("a") is None
    await mem_restart_yes_callback(host.monitor)(again)
    assert "question is closed" in again.answer.await_args.args[0]


@pytest.mark.parametrize("slow", ["telegram", "docker", "telegram, then docker fails"])
async def test_yes_starts_nothing_when_memory_climbs_on_the_way(slow):
    host = Host("a")
    await host.at(97)
    assert await host.stop_next()
    await host.at(60, times=2)

    get = host.monitor._docker.containers.get.side_effect

    def climb(*_, **__):
        host.percent = 99

    def slow_get(name):
        climb()
        return get(name)

    if slow == "docker":
        host.monitor._docker.containers.get.side_effect = slow_get
    elif slow != "telegram":
        host.monitor._docker.containers.get.side_effect = RuntimeError("busy")
    answer = AsyncMock(side_effect=climb if slow != "docker" else None)
    message = MagicMock(spec=Message, edit_text=AsyncMock(), answer=AsyncMock())
    tap = SimpleNamespace(data="mem_restart_yes:a", answer=answer, message=message)
    await mem_restart_yes_callback(host.monitor)(tap)
    assert not host.running
    assert host.monitor.killed_containers == ["a"], "the question stays open"
    assert "99% again" in message.answer.await_args.args[0]
    message.edit_text.assert_not_awaited()


@pytest.mark.parametrize("percent", [None, 99])
async def test_a_double_tap_on_yes_does_not_report_a_failure(percent):
    message = MagicMock(spec=Message, edit_text=AsyncMock(), answer=AsyncMock())
    monitor = MagicMock(killed_containers=["a"])
    monitor.restart_pressure.return_value = None

    async def answered_by_the_first_tap(_name):
        monitor.killed_containers = []
        monitor.restart_pressure.return_value = percent

    monitor.confirm_restart = answered_by_the_first_tap
    tap = SimpleNamespace(data="mem_restart_yes:a", answer=AsyncMock(), message=message)
    await mem_restart_yes_callback(monitor)(tap)
    message.edit_text.assert_not_awaited()
    message.answer.assert_not_awaited()


async def test_a_failed_start_keeps_the_question_open_without_asking_again():
    host = Host("a")
    await host.at(97)
    assert await host.stop_next()
    await host.at(60, times=2)
    host.monitor._docker.containers.get.side_effect = RuntimeError("busy")
    assert await host.monitor.confirm_restart("a") is False
    assert host.monitor.killed_containers == ["a"]
    await host.at(60, times=2)
    assert host.asked == ["a"]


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


@pytest.mark.parametrize("outcome,left", [
    ("delivered", 60), ("reaches two chats, hangs", 50), ("hangs", 0), ("fails", 10),
])
async def test_the_countdown_runs_from_the_last_chat_that_has_the_alert(monkeypatch, outcome, left):
    """Chats are reached after 40 and 50 s; a send that hangs is given up at 60."""
    host, waits, clock = Host("a", "b"), [], [1000.0]
    host.monitor._config.kill_delay_seconds = 60
    real_wait, real_wait_for = asyncio.wait, asyncio.wait_for

    async def alert(title, _message, _type, _killable, _restartable, _token, arrived):
        clock[0] = 1040
        if outcome in ("delivered", "reaches two chats, hangs"):
            arrived()
        clock[0] = 1050
        if "hangs" in outcome:
            if outcome != "hangs":
                arrived()  # a second chat, which gets the whole countdown too
            clock[0] = 1060
            await asyncio.Event().wait()
        return outcome == "delivered"

    def wait_for(awaitable, timeout):
        waits.append(round(timeout))
        return real_wait_for(awaitable, 0.001)

    monkeypatch.setattr("src.monitors.memory_monitor.time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(
        "src.monitors.memory_monitor.asyncio.wait",
        lambda tasks, timeout: real_wait(tasks, timeout=0.01),
    )
    host.monitor._on_alert = alert
    host.percent = 97
    await host.monitor._check_level()
    assert host.monitor._alert_send is None or host.monitor._alert_send.done(), "no chat gets it late"
    host.monitor._on_alert = host._on_alert
    monkeypatch.setattr("src.monitors.memory_monitor.asyncio.wait_for", wait_for)
    assert await host.stop_next()
    assert waits == [left]


async def test_a_chat_that_has_the_alert_is_counted_while_the_next_one_hangs():
    arrived, chats = asyncio.Event(), SimpleNamespace(get_all_chat_ids=lambda: [1, 2])

    async def send(chat_id, **_):
        if chat_id == 2:
            await asyncio.Event().wait()

    alert = make_memory_alert_handler(chats, SimpleNamespace(send_message=send), str)
    sending = asyncio.create_task(
        alert("Memory Critical", "", "critical", [("a", 1)], [], "token", arrived.set)
    )
    await asyncio.wait_for(arrived.wait(), 1)
    assert not sending.done()
    sending.cancel()


async def test_a_target_dropped_before_its_countdown_is_reported():
    host = Host("a", "b")
    await host.at(97)
    assert await host.stop_next()
    await host.monitor._handle_critical(97)
    await host.at(91)
    assert host.monitor.get_pending_kill() is None
    assert host.titles[-2:] == ["Memory Critical", "Container Not Stopped"]
    assert "b was left running" in host.alerts[-1][1]


async def test_a_failed_stop_alert_is_not_owed_once_its_target_is_dropped():
    host = Host("a")
    host.telegram_down = True
    await host.at(97)
    assert host.monitor._alert_owed
    await host.at(91)
    assert not host.monitor._alert_owed


async def test_restarting_another_container_leaves_the_countdown_running():
    host = Host("a", "b", killable=["a"])
    await host.at(97)
    await host.monitor.restart_container("b")
    assert await host.stop_next()


async def test_a_target_the_user_spared_is_not_reported():
    host = Host("a")
    await host.at(97)
    assert await host.monitor.cancel_pending_kill()
    await host.at(91)
    assert host.titles == ["Memory Critical"]


@pytest.mark.parametrize("act", ["kill_container", "restart_container"])
@pytest.mark.parametrize("spared", [True, False])
async def test_a_stop_or_restart_after_a_no_does_not_undo_it(act, spared):
    host = Host("a", "b")
    host.monitor._config.stabilization_wait = 0
    await host.at(97)
    if spared:
        assert await host.monitor.cancel_pending_kill()
    await getattr(host.monitor, act)("a")
    assert not await host.stop_next()
    await host.at(97)
    assert (host.monitor.get_pending_kill() is None) is spared


async def test_a_withdrawn_alert_that_had_just_failed_is_not_owed():
    host = Host("a")
    host.monitor._check_interval = 0
    failing = asyncio.Event()

    async def alert(*_):
        await failing.wait()
        return False

    await host.monitor._send_alert(alert())
    failing.set()
    while not host.monitor._alert_send.done():
        await asyncio.sleep(0)
    assert host.monitor._late_sends, "its failure is not known yet"
    host.monitor._withdraw_alert()
    await asyncio.sleep(0.001)
    assert not host.monitor._alert_owed


# --- Redaction --------------------------------------------------------------------

_BASIC = "Basic dXNlcjpodW50ZXIy"
_VALUES = [
    _BASIC, "NTLM TlRMTVNTUAADAAAAhunter2", "Vendor hunter2",
    'Digest username="hunter1", response="hunter2"',
]


@pytest.mark.parametrize("value", _VALUES)
def test_a_header_is_redacted_however_it_is_logged(value):
    header, listed = {"Authorization": value, "ok": "kept"}, {"Authorization": [value], "ok": "kept"}
    pair = {"name": "Authorization", "value": value}
    quoted = json.dumps(value)
    kept = [
        str({"body": json.dumps(header)}),
        json.dumps({"msg": json.dumps(listed)}),
        '{"HTTP_AUTHORIZATION"=>%s, "ok"=>"kept"}' % quoted,
    ]
    lines = [
        *kept, json.dumps(listed), str({"h": json.dumps(f"Authorization: {value}")}),
        json.dumps(pair), json.dumps({"msg": json.dumps(pair)}),
        f'headers["Authorization"] = {quoted}', json.dumps({"m": f'headers["Authorization"] = {quoted}'}),
        f'["HTTP_AUTHORIZATION"]=> string(22) "{value}"', f"<Authorization>{value}</Authorization>",
    ]
    for line in lines:
        redacted = redact_secrets(line)
        assert not any(part in redacted for part in ("hunter", "dXNlcj", "TlRMTV")), line
    assert all("kept" in redact_secrets(line) for line in kept)


@pytest.mark.parametrize("credential", [
    _BASIC, _BASIC[:-1], _BASIC[:-3], "NTLM TlRMTVNTUAADAAAA", "Negotiate YIIhunter2hunter2",
])
def test_a_credential_is_known_by_its_shape(credential):
    scheme, secret = credential.split()
    assert redact_secrets(f"sent {credential} upstream") == f"sent {scheme} ***REDACTED*** upstream"


@pytest.mark.parametrize("prose", [
    "basic authentication failed", "Basic functionality works", "Negotiate connection settings",
    "Basic YWFhGjph",
])
def test_words_after_a_scheme_name_are_left_alone(prose):
    assert redact_secrets(prose) == prose


@pytest.mark.parametrize("line", [
    json.dumps({"headers": {"X-Plex-Token": ["hunter2secret"], "Accept": ["kept"]}}),
    "map[X-Plex-Token:[hunter2secret] Accept:[kept]]",
    json.dumps({"msg": json.dumps({"password": "hunter2 secret", "ok": "kept"})}),
    json.dumps({"log": json.dumps({"msg": json.dumps({"api_key": 'a"b hunter2secret', "ok": "kept"})})}),
    json.dumps({"msg": json.dumps({"X-Api-Key": ["hunter2secret"], "ok": "kept"})}),
    '{"password"=>"hunter2secret", "ok"=>"kept"}',
    "[ok] => kept [password] => hunter2secret",
    'kept = 1; cfg["password"] = "hunter2secret"',
])
def test_a_named_secret_is_redacted_in_escaped_json_lists_and_brackets(line):
    redacted = redact_secrets(line)
    assert "hunter2" not in redacted and "secret" not in redacted and "kept" in redacted


@pytest.mark.parametrize("line", [
    "[auth.token]: access_token: hunter2pass",
    '[TokenService]: password="hunter2 pass"',
    "credentials: [password: hunter2pass]",
    '"credentials": ["password": "hunter2pass"]',
    "token => password: hunter2pass",
    "'credentials' => ['password' => 'hunter2pass']",
    json.dumps({"m": '"credentials": ["password": "hunter2pass"]'}),
    "API_KEY:\nPASSWORD: hunter2pass",
    'password: "token=abc hunter2"', "password=token=hunter2pass",
])
def test_a_secret_named_right_after_another_is_redacted(line):
    redacted = redact_secrets(f"{line}\nkept")
    assert "hunter2" not in redacted and "pass\"" not in redacted and redacted.endswith("kept")


@pytest.mark.parametrize("unit", [
    "token: ", "token=[", "tokenA.", 'credentials\\": [\\"',
    'password\\\\"', 'token\\":[\\"', 'password"]', 'token=>', 'secret:[',
    'authorization"="\\', '"authorization:\\"', 'authorization","value":"', "Basic ",
    'authorization\\","\\value\\"', "authorization>",
])
def test_repeated_header_parts_do_not_stall_the_redaction(unit):
    for line in (unit * (40000 // len(unit)), unit + "\\" * 40000):
        started = time.perf_counter()
        redact_secrets(line)
        assert time.perf_counter() - started < 1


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
    assert json.loads(path.read_text())["owed"] == ["gone"], "it may have moved up a page"
    await monitor.check_once()
    assert json.loads(path.read_text())["owed"] == []


async def test_archiving_during_a_fetch_does_not_drop_another_owed_alert(tmp_path):
    path = tmp_path / "relay.json"
    known = [_notification(f"known-{i}", "INFO") for i in range(NOTIFICATION_PAGE_SIZE)]
    path.write_text(json.dumps({"seen": [n["id"] for n in known], "owed": ["target"]}))
    feed = [*known, _notification("target", "ALERT")]
    monitor, _, _ = _monitor([], state_path=str(path), primed=False)
    monitor._client, query = _paged_client(feed)
    read = query.side_effect

    def archive_after_the_first_page(q, variables):
        rows = read(q, variables)
        if variables["offset"] == 0:
            feed.pop(0)
        return rows

    query.side_effect = archive_after_the_first_page
    monitor._on_alert = AsyncMock(return_value=True)
    assert await monitor.check_once() == 0
    query.side_effect = read
    feed.insert(0, _notification("new", "INFO"))
    assert await monitor.check_once() == 1


async def test_a_complete_fetch_after_a_capped_one_counts_as_complete(tmp_path):
    monitor, _, _ = _monitor([], primed=False)
    monitor._client, _ = _paged_client([_notification("old", "INFO")])
    monitor._read_to_the_end = False
    await monitor._fetch_unread()
    assert monitor._read_to_the_end


async def test_two_misses_with_a_capped_fetch_between_do_not_drop_an_owed_alert(tmp_path, monkeypatch):
    monitor, _, _ = _monitor([], primed=False)
    monitor._primed, monitor._owed = True, {"target"}
    for complete in (True, False, True):
        async def fetch(complete=complete):
            monitor._read_to_the_end = complete
            return []
        monkeypatch.setattr(monitor, "_fetch_unread", fetch)
        await monitor.check_once()
    assert monitor._owed == {"target"}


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


@pytest.mark.parametrize("progress,excused", [
    ((42, 1, 2), True), ((42, None, 1), True), ((42, 42, 43), False), ((42, None, None), False),
    ((None, 42, 43), False),
])
async def test_progress_that_went_back_is_another_run(progress, excused):
    """A rebuild started between two polls after a read-only check ended."""
    send = AsyncMock(return_value=True)
    first, *then = progress
    monitor = _array([
        {"parityCheckStatus": {"status": "RUNNING", "correcting": False, "progress": first}},
        {"parityCheckStatus": {"status": "RUNNING", "correcting": None, "progress": then[0]}},
        {"parityCheckStatus": {"status": "RUNNING", "correcting": None, "progress": then[1]},
         "disks": [{"name": "disk1", "status": "DISK_INVALID"}]},
    ], send)
    for _ in range(3):
        await monitor.check_once()
    told = any("disk1" in str(call.kwargs) or "Disk 1" in str(call.kwargs) for call in send.await_args_list)
    assert told is not excused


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


async def test_the_last_runs_progress_says_nothing_about_the_next_one():
    send = AsyncMock(return_value=True)
    running = {"status": "RUNNING", "correcting": None}
    monitor = _array([
        {"parityCheckStatus": {"status": "RUNNING", "correcting": False, "progress": 99}},
        *[{"parityCheckStatus": {"status": "COMPLETED", "errors": 0, "progress": 100}}] * 2,
        {"parityCheckStatus": {"status": "RUNNING", "correcting": False, "progress": None}},
        {"parityCheckStatus": {**running, "progress": 12},
         "disks": [{"name": "disk1", "status": "DISK_INVALID"}]},
    ], send)
    for _ in range(5):
        await monitor.check_once()
    assert "disk1" in str(send.await_args.kwargs)


async def test_a_rebuild_after_a_finished_read_only_check_excuses_its_disk():
    send = AsyncMock(return_value=True)
    monitor = _array([
        {"parityCheckStatus": {"status": "RUNNING", "correcting": False}},
        {"parityCheckStatus": {"status": "COMPLETED", "errors": 0}},
        {"parityCheckStatus": {"status": "RUNNING", "correcting": None},
         "disks": [{"name": "disk1", "status": "DISK_INVALID"}]},
    ], send)
    for _ in range(3):
        await monitor.check_once()
    assert "disk1" not in str(send.await_args_list)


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
