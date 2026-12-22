"""Regressions from the second council round on 0.25: each one ran against the
code before its fix and failed."""

import asyncio
import json
import time
from datetime import datetime, timezone
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.bot.alert_callbacks import (
    mem_restart_callback,
    mem_restart_no_callback,
    mem_restart_yes_callback,
)
from src.bot.control_commands import create_ctrl_confirm_callback
from src.config import MemoryConfig, UnraidConfig
from src.state import ContainerStateManager
from src.unraid.client import UnraidClientWrapper, UnraidConnectionError
from src.unraid.monitors.array_monitor import ArrayMonitor
from src.utils.formatting import fit_callback
from src.utils.sanitize import redact_secrets
from tests.test_council_v025_actions import _memory
from tests.test_council_v025_memory import results_sent
from tests.test_council_v025_monitors import _clock, _paged_client
from tests.test_event_sequences import _container, _docker_monitor, _health_event
from tests.test_notification_monitor import _monitor, _notification
from tests.test_ups_monitor import ONLINE, build

SECRET = "c3ludGhldGljLXRlc3Qtb25seQ=="


# --- Buttons ----------------------------------------------------------------------


@pytest.mark.parametrize("prefix", ["mem_restart:", "mem_restart_yes:", "mem_restart_no:"])
async def test_a_cut_memory_button_never_acts_on_a_lookalike(prefix):
    old, other = "app-" + "a" * 54 + "-old", "app-" + "a" * 54 + "-other"
    monitor = MagicMock(pressure_active=True, killed_containers=[other])
    for name in ("restart_container", "confirm_restart", "decline_restart"):
        setattr(monitor, name, AsyncMock())
    config = MemoryConfig.from_dict({"restart_containers": [other]})
    handler = {
        "mem_restart:": lambda: mem_restart_callback(monitor, config),
        "mem_restart_yes:": lambda: mem_restart_yes_callback(monitor),
        "mem_restart_no:": lambda: mem_restart_no_callback(monitor),
    }[prefix]()
    callback = SimpleNamespace(
        data=fit_callback(prefix, old), answer=AsyncMock(),
        message=SimpleNamespace(date=datetime.now(timezone.utc), answer=AsyncMock()),
    )
    assert callback.data.endswith("…")
    await handler(callback)
    monitor.restart_container.assert_not_awaited()
    monitor.confirm_restart.assert_not_awaited()
    monitor.decline_restart.assert_not_awaited()
    assert "older version" in callback.answer.await_args.args[0]


async def test_a_confirmed_action_runs_when_the_acknowledgement_fails():
    controller = MagicMock()
    controller.is_protected.return_value = False
    controller.restart = AsyncMock(return_value="Restarted app")
    handler = create_ctrl_confirm_callback(ContainerStateManager(), controller)
    message = SimpleNamespace(chat=SimpleNamespace(id=12), message_id=34)

    def tap(**answer):
        return SimpleNamespace(
            data="ctrl_confirm:restart:app", message=message, answer=AsyncMock(**answer),
        )

    await handler(tap(side_effect=RuntimeError("Telegram unavailable")))
    controller.restart.assert_awaited_once_with("app")
    second = tap()
    await handler(second)
    controller.restart.assert_awaited_once()
    second.answer.assert_awaited_once_with("Already on it")


# --- Redaction --------------------------------------------------------------------


@pytest.mark.parametrize("line", [
    f"Authorization: NTLM {SECRET}",
    f"authorization: VendorScheme key=1, sig={SECRET}",
    f'Authorization: Digest username="bob", response="{SECRET}"',
    f'{{"authorization": "Digest username=\\"bob\\", response=\\"{SECRET}\\""}}',
    f'{{\\"authorization\\":\\"NTLM {SECRET}\\"}}',
    f"curl -H 'Authorization: NTLM {SECRET}' http://host",
    f"[(b'Authorization', b'NTLM {SECRET}')]",
    f"Authorization: Bearer abc~{SECRET}",
])
def test_an_authorization_value_is_redacted_whole(line):
    assert SECRET not in redact_secrets(line)


def test_authorization_redaction_stops_at_the_quote_or_the_line_end():
    assert redact_secrets(f"curl -H 'Authorization: Basic {SECRET}' http://host") == (
        "curl -H 'Authorization: Basic ***REDACTED***' http://host"
    )
    assert redact_secrets(f'{{"authorization": "NTLM {SECRET}", "status": 401}}') == (
        '{"authorization": "NTLM ***REDACTED***", "status": 401}'
    )
    assert redact_secrets(f"Authorization: X {SECRET}\nnext line").endswith("\nnext line")


def test_authorization_redaction_is_linear_on_hostile_lines():
    for line in ("authorization:" * 20000, "'authorization:\\" * 20000,
                 'authorization\\\\":\\\\"' * 20000, "authorization " * 20000):
        started = time.perf_counter()
        redact_secrets(line)
        assert time.perf_counter() - started < 2


# --- Docker health ----------------------------------------------------------------


async def test_a_recovery_during_the_mute_check_does_not_hide_the_next_failure(
    tmp_path, monkeypatch,
):
    monkeypatch.chdir(tmp_path)
    monitor, bot, mutes = _docker_monitor(tmp_path, [])
    checking, recovered = Event(), Event()
    real = mutes.is_muted

    def is_muted(name):
        checking.set()
        assert recovered.wait(2)
        return real(name)

    monkeypatch.setattr(mutes, "is_muted", is_muted)

    def events():
        yield _health_event("sonarr", "unhealthy")
        assert checking.wait(2)
        yield _health_event("sonarr", "healthy")
        recovered.set()
        yield _health_event("sonarr", "unhealthy")

    monitor._client.events.return_value = events()
    monitor._client.containers.get.side_effect = [
        _container("sonarr", state) for state in ("unhealthy", "healthy", "unhealthy")
    ]
    monitor._running = True
    monitor._loop = asyncio.get_running_loop()
    worker = asyncio.create_task(asyncio.to_thread(monitor._event_loop))
    await monitor._handle_health_event(await asyncio.wait_for(monitor._pending_alerts.get(), 2))
    assert bot.texts == []
    # A finite stream ends in an error by design; only the queue matters here.
    await asyncio.gather(worker, return_exceptions=True)
    await monitor._handle_health_event(await asyncio.wait_for(monitor._pending_alerts.get(), 2))
    assert len(bot.texts) == 1


# --- Unraid -----------------------------------------------------------------------


async def test_the_relay_still_owes_an_old_alert_after_a_restart(tmp_path):
    path = str(tmp_path / "seen.json")
    feed = [_notification(str(i), "ALERT", title=f"alert-{i}") for i in range(30)]
    monitor, _, _ = _monitor([], state_path=path)
    monitor._client, _ = _paged_client(feed)
    monitor._on_alert = AsyncMock(side_effect=lambda **kw: kw["title"] != "alert-29")
    await monitor.check_once()
    assert "29" in json.loads((tmp_path / "seen.json").read_text())["owed"]

    restarted, sent, _ = _monitor([], state_path=path, primed=False)
    restarted._client, _ = _paged_client(feed)
    for _ in range(4):
        await restarted.check_once()
    titles = [title for title, _ in sent if title.startswith("alert-")]
    assert titles.count("alert-29") == 1
    assert len(titles) == len(set(titles))
    assert json.loads((tmp_path / "seen.json").read_text())["owed"] == []


async def test_the_relay_reads_the_older_list_file_without_replaying(tmp_path):
    path = tmp_path / "seen.json"
    path.write_text(json.dumps(["1", "2"]))
    monitor, sent, _ = _monitor([], state_path=str(path), primed=False)
    monitor._client, _ = _paged_client([_notification(i, "ALERT", title=i) for i in ("3", "2", "1")])
    await monitor.check_once()
    assert [title for title, _ in sent] == ["3"]
    assert json.loads(path.read_text()) == {"seen": ["1", "2", "3"], "owed": []}


def _array(statuses, send):
    client, mute = MagicMock(), MagicMock()
    mute.is_array_muted.return_value = False
    client.get_array_status = AsyncMock(side_effect=statuses)
    return ArrayMonitor(client, UnraidConfig(), send, mute)


async def test_an_unsent_parity_result_survives_the_next_run():
    running = {"parityCheckStatus": {"status": "RUNNING", "correcting": True}}
    accepted, attempts = [], []

    async def send(**kw):
        attempts.append(kw["title"])
        if len(attempts) == 2:
            return False
        accepted.append(kw["message"])
        return True

    monitor = _array([
        running, {"parityCheckStatus": {"status": "COMPLETED", "errors": 9}},
        running, {"parityCheckStatus": {"status": "COMPLETED", "errors": 0}},
        {},
    ], send)
    for _ in range(5):
        await monitor.check_once()
    results = [m.splitlines()[-1] for m in accepted if "Final status" in m]
    assert results == ["Errors: 9", "Errors: 0"]
    assert "not* fully protected" in accepted[2]  # the second run's own notice


async def test_a_missing_disk_status_is_not_a_recovery():
    send = AsyncMock(return_value=True)
    monitor = _array([
        {"disks": [{"name": "disk1", "status": status}]}
        for status in ("DISK_DSBL", None, "", "DISK_DSBL", "DISK_OK")
    ], send)
    for _ in range(5):
        await monitor.check_once()
    titles = [call.kwargs["title"] for call in send.await_args_list]
    assert len(titles) == 2 and titles[1] == "Disk 1 back to normal"


async def test_a_late_failure_on_a_replaced_session_does_not_mark_the_new_one_down():
    client = UnraidClientWrapper("fake", "synthetic")
    old, new = MagicMock(), MagicMock()
    client._session, client._connected = old, True
    reading, release = asyncio.Event(), asyncio.Event()

    async def body():
        reading.set()
        await release.wait()
        return "rejected"

    old.post.return_value.__aenter__.return_value = SimpleNamespace(status=500, text=body)
    pending = asyncio.create_task(client._execute_query("{test}"))
    await asyncio.wait_for(reading.wait(), 1)
    client._session = new
    release.set()
    with pytest.raises(UnraidConnectionError):
        await pending
    assert client.is_connected and client.last_error is None


# --- UPS --------------------------------------------------------------------------


async def test_an_unsent_mains_notice_does_not_swallow_the_next_cut(monkeypatch):
    clock = _clock(monkeypatch)
    battery = {"ups.status": "OB", "battery.charge": "80"}
    monitor, alerts = build([ONLINE, battery, ONLINE, battery, ONLINE, ONLINE])
    down = True

    async def send(**kw):
        return False if down and kw["title"] == "UPS back on mains" else await alerts(**kw)

    monitor._on_alert = send
    for clock.now in (0, 10, 20, 100, 200):
        await monitor.check_once()
    assert alerts.titles == ["UPS on battery", "UPS on battery"]
    down = False
    clock.now = 300
    await monitor.check_once()
    assert alerts.titles[2:] == ["UPS back on mains"]
    assert "Mains is back after 1m" in alerts.alerts[-1][1]  # the second cut's length


# --- Memory -----------------------------------------------------------------------


async def test_a_late_stop_notice_does_not_delay_the_memory_reading():
    bot = MagicMock()
    bot.send_message = AsyncMock(side_effect=RuntimeError("down"))
    monitor, _ = _memory(bot)
    monitor.get_memory_percent = MagicMock(return_value=99)
    await monitor._check_memory()
    assert await monitor._execute_kill_countdown()
    await results_sent(monitor)
    monitor.get_memory_percent.reset_mock()
    read_before_notice = []

    async def send(**kwargs):
        if "Sent late" in kwargs["text"]:
            read_before_notice.append(monitor.get_memory_percent.call_count)
        return MagicMock()

    bot.send_message = AsyncMock(side_effect=send)
    await monitor._check_memory()
    await results_sent(monitor)
    assert set(read_before_notice) == {1}
