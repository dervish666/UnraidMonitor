"""Council round 1 (v0.25): monitor sequences that lost or misreported an alert."""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import docker
import pytest

from src.alerts.rate_limiter import RateLimiter
from src.bot.offline_report import build_missing_report
from src.config import UnraidConfig
from src.models import ContainerInfo
from src.nut.client import NutUnavailable
from src.unraid.client import UnraidClientWrapper, UnraidConnectionError
from src.unraid.monitors.array_monitor import ArrayMonitor
from tests.test_event_sequences import _container, _docker_monitor, _health_event, _pump
from tests.test_notification_monitor import _monitor, _notification
from tests.test_ups_monitor import ONLINE, build


# --- Docker health events ---------------------------------------------------


async def test_unhealthy_overtaken_in_the_queue_neither_alerts_nor_blocks_the_next(
    tmp_path, monkeypatch,
):
    monkeypatch.chdir(tmp_path)
    monitor, bot, _ = _docker_monitor(tmp_path, [
        _health_event("sonarr", "unhealthy"), _health_event("sonarr", "healthy"),
    ])
    monitor._client.containers.get.side_effect = [
        _container("sonarr", "unhealthy"), _container("sonarr", "healthy"),
        _container("sonarr", "unhealthy"),
    ]
    await _pump(monitor)
    assert bot.texts == []
    monitor._client.events.return_value = iter([_health_event("sonarr", "unhealthy")])
    await _pump(monitor)
    assert len(bot.texts) == 1


async def test_a_full_queue_holds_the_unhealthy_alert_for_the_reconcile_pass(
    tmp_path, monkeypatch,
):
    monkeypatch.chdir(tmp_path)
    monitor, bot, _ = _docker_monitor(tmp_path, [_health_event("sonarr", "unhealthy")])
    monitor._pending_alerts = asyncio.Queue(1)
    monitor._pending_alerts.put_nowait({"_alert_type": "recovery"})
    await _pump(monitor)
    await monitor._reconcile_unhealthy()
    assert len(bot.texts) == 1


def _lifecycle(name: str, action: str, cid: str) -> dict:
    return {"Action": action, "Actor": {"ID": cid, "Attributes": {"name": name}}}


async def test_a_removed_container_leaves_the_state(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monitor, _, _ = _docker_monitor(
        tmp_path, [_lifecycle("app", "die", "one"), _lifecycle("app", "destroy", "one")],
    )
    monitor.state_manager.update(ContainerInfo(
        name="app", status="running", image="app", health=None, started_at=None,
        container_id="one",
    ))
    monitor._client.containers.get.side_effect = docker.errors.NotFound("already deleted")
    await _pump(monitor)
    assert monitor.state_manager.get("app") is None
    assert build_missing_report(
        ["app"], datetime.now(timezone.utc), monitor.state_manager,
    ) is not None


async def test_destroying_a_predecessor_keeps_the_replacement(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monitor, _, _ = _docker_monitor(tmp_path, [_lifecycle("app", "destroy", "old")])
    monitor.state_manager.update(ContainerInfo(
        name="app", status="running", image="app", health=None, started_at=None,
        container_id="new",
    ))
    await _pump(monitor)
    assert monitor.state_manager.get("app") is not None


# --- Unraid relay, parity and reconnect --------------------------------------


def _paged_client(feed: list[dict]) -> tuple[UnraidClientWrapper, AsyncMock]:
    client = UnraidClientWrapper("fake", "synthetic")
    query = AsyncMock(side_effect=lambda _q, v: {
        "notifications": {"list": feed[v["offset"]:v["offset"] + v["limit"]]},
    })
    client._execute_query = query
    return client, query


async def test_relay_reaches_unread_notifications_past_the_first_page():
    feed = [_notification(str(i), "ALERT", title=f"alert-{i}") for i in range(30)]
    monitor, sent, _ = _monitor([])
    monitor._client, query = _paged_client(feed)
    assert [await monitor.check_once() for _ in range(4)] == [10, 10, 10, 0]
    titles = [title for title, _ in sent]
    assert all(f"alert-{i}" in titles for i in range(30))
    query.reset_mock()
    await monitor.check_once()
    assert query.await_count == 1, "nothing owed: one page is enough"


async def test_relay_does_not_replay_unread_notifications_older_than_what_it_has_seen():
    """An install primed on one page must not announce the old ones behind it."""
    feed = [_notification(str(i), "ALERT", title=f"alert-{i}") for i in range(40)]
    monitor, sent, _ = _monitor([])
    monitor._client, _ = _paged_client(feed)
    monitor._remember([str(i) for i in range(1, 25)])
    assert await monitor.check_once() == 1
    assert [title for title, _ in sent] == ["alert-0"]


async def test_a_parity_finish_with_errors_alerts_when_the_start_notice_was_lost():
    client = MagicMock()
    client.get_array_status = AsyncMock(side_effect=[
        {"parityCheckStatus": {"status": "RUNNING", "correcting": True}},
        {"parityCheckStatus": {"status": "COMPLETED", "errors": 9}},
        {"parityCheckStatus": {"status": "COMPLETED", "errors": 9}},
    ])
    mute = MagicMock()
    mute.is_array_muted.return_value = False
    send = AsyncMock(side_effect=[False, True])
    monitor = ArrayMonitor(client, UnraidConfig(), send, mute)
    for _ in range(3):
        await monitor.check_once()
    assert send.await_count == 2
    assert "Errors: 9" in send.await_args.kwargs["message"]


async def test_concurrent_reconnects_share_one_session(monkeypatch):
    class Session:
        closed = False

        async def close(self):
            self.closed = True

        def post(self, *_args, **_kwargs):
            return self

        async def __aenter__(self):
            await asyncio.sleep(0)
            if self.closed:
                raise RuntimeError("Session is closed")
            return SimpleNamespace(
                status=200, json=AsyncMock(return_value={"data": {"info": {"os": {}}}}),
            )

        async def __aexit__(self, *_args):
            return False

    made: list[Session] = []

    def build_session(**_kwargs):
        made.append(Session())
        return made[-1]

    monkeypatch.setattr("src.unraid.client.aiohttp.TCPConnector", MagicMock())
    monkeypatch.setattr("src.unraid.client.aiohttp.ClientSession", build_session)
    client = UnraidClientWrapper("fake", "synthetic")
    await asyncio.gather(client._execute_query("{a}"), client._execute_query("{b}"))
    assert len(made) == 1 and client.is_connected


async def test_a_late_failure_on_the_old_session_keeps_the_new_one():
    client = UnraidClientWrapper("fake", "synthetic")
    old, new = MagicMock(), MagicMock()
    client._session, client._connected = old, True

    class Refused:
        status = 500
        text = AsyncMock(return_value="boom")

        async def __aenter__(self):
            client._session = new  # another poller reconnected meanwhile
            return self

        async def __aexit__(self, *_args):
            return False

    old.post.return_value = Refused()
    with pytest.raises(UnraidConnectionError):
        await client._post({})
    assert client._connected


# --- UPS ----------------------------------------------------------------------


def _clock(monkeypatch) -> SimpleNamespace:
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr("src.nut.monitor.time", SimpleNamespace(
        monotonic=lambda: clock.now, time=lambda: clock.now,
    ))
    return clock


async def test_a_second_power_cut_inside_the_cooldown_alerts_once_it_lasts(monkeypatch):
    clock = _clock(monkeypatch)
    battery = {"ups.status": "OB", "battery.charge": "80"}
    monitor, alerts = build([ONLINE, battery, ONLINE, battery, battery, ONLINE], poll_seconds=10)
    for clock.now in (0, 10, 20, 30, 100, 130):
        await monitor.check_once()
    assert alerts.titles == [
        "UPS on battery", "UPS back on mains", "UPS on battery", "UPS back on mains",
    ]


async def test_a_low_battery_alerts_while_the_on_battery_alert_is_held_back(monkeypatch):
    clock = _clock(monkeypatch)
    battery = {"ups.status": "OB", "battery.charge": "80"}
    monitor, alerts = build(
        [ONLINE, battery, ONLINE, {**battery, "battery.charge": "5"}], poll_seconds=10,
    )
    for clock.now in (0, 10, 20, 30):
        await monitor.check_once()
    assert alerts.titles[-1].startswith("UPS battery low (5%")


async def test_a_cut_too_short_to_announce_does_not_lengthen_the_next(monkeypatch):
    clock = _clock(monkeypatch)
    battery = {"ups.status": "OB", "battery.charge": "80"}
    monitor, _ = build(
        [ONLINE, battery, ONLINE, battery, ONLINE, battery], poll_seconds=10,
    )
    for clock.now in (0, 10, 20, 30, 40, 5000):
        await monitor.check_once()
    assert monitor._on_battery_since == 5000


async def test_two_ups_commands_in_a_row_agree_after_a_poll_failure():
    monitor, _ = build([NutUnavailable("down"), ONLINE])
    await monitor.check_once()
    first = await monitor.get_snapshot()
    second = await monitor.get_snapshot()
    assert first["available"] and second["available"]


# --- Crash and recovery -------------------------------------------------------


def _started(name: str) -> dict:
    return {"Action": "start", "Actor": {"ID": name, "Attributes": {"name": name}}}


def _died(name: str) -> dict:
    return {"Action": "die", "Actor": {"ID": name, "Attributes": {"name": name, "exitCode": "1"}}}


async def test_a_crash_after_an_announced_recovery_alerts_inside_the_cooldown(
    tmp_path, monkeypatch,
):
    monkeypatch.chdir(tmp_path)
    monitor, bot, _ = _docker_monitor(tmp_path, [])
    monitor.rate_limiter = RateLimiter()
    await monitor._handle_crash_event(_died("app"))
    await monitor._handle_recovery_event(_started("app"))
    await monitor._handle_crash_event(_died("app"))
    assert ["CRASHED" in t.upper() for t in bot.texts] == [True, False, True]
    # A loop still cannot spam: later crashes wait out the cooldown.
    await monitor._handle_recovery_event(_started("app"))
    await monitor._handle_crash_event(_died("app"))
    assert len(bot.texts) == 3


async def test_a_stream_that_ends_cleanly_reconnects_and_reloads(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monitor, _, _ = _docker_monitor(tmp_path, [])
    monitor._running = True
    reconnected = asyncio.Event()

    async def reconnect() -> None:
        reconnected.set()
        monitor._running = False

    monitor._reconnect_until_done = reconnect
    await asyncio.wait_for(monitor.start(), 5)
    assert reconnected.is_set()


# --- Disks --------------------------------------------------------------------


def _array_monitor(readings: list[dict], send: AsyncMock) -> ArrayMonitor:
    client = MagicMock()
    client.get_array_status = AsyncMock(side_effect=readings)
    mute = MagicMock()
    mute.is_array_muted.return_value = False
    return ArrayMonitor(client, UnraidConfig(), send, mute)


def _disk(status: str, parity: dict | None = None) -> dict:
    return {
        "disks": [{"name": "disk1", "status": status}],
        **({"parityCheckStatus": parity} if parity else {}),
    }


async def test_a_disk_that_fails_in_a_new_way_alerts_again():
    send = AsyncMock(return_value=True)
    monitor = _array_monitor([_disk("DISK_DSBL"), _disk("DISK_DSBL"), _disk("DISK_WRONG")], send)
    for _ in range(3):
        await monitor.check_once()
    assert send.await_count == 2


async def test_a_disk_still_bad_after_its_rebuild_alerts_again():
    running = {"status": "RUNNING", "correcting": True}
    done = {"status": "COMPLETED", "errors": 0}
    send = AsyncMock(return_value=True)
    monitor = _array_monitor(
        [_disk("DISK_INVALID"), _disk("DISK_INVALID", running), _disk("DISK_INVALID", done)], send,
    )
    for _ in range(3):
        await monitor.check_once()
    titles = [call.kwargs.get("title") or call.args[0] for call in send.await_args_list]
    assert len([t for t in titles if "disk1" in t.lower() or "Disk 1" in t]) == 2, titles


async def test_a_lost_parity_result_is_sent_on_the_next_poll():
    done = {"parityCheckStatus": {"status": "COMPLETED", "errors": 0}}
    send = AsyncMock(side_effect=[True, False, True])
    monitor = _array_monitor(
        [{"parityCheckStatus": {"status": "RUNNING", "correcting": True}}, done, done, done], send,
    )
    for _ in range(4):
        await monitor.check_once()
    assert send.await_count == 3


async def test_a_request_timeout_is_a_connection_error_with_words():
    client = UnraidClientWrapper("fake", "synthetic")
    session = MagicMock()
    session.post.side_effect = asyncio.TimeoutError()
    client._session = session
    with pytest.raises(UnraidConnectionError, match="timed out"):
        await client._post({})


async def test_a_repaired_disk_says_so_once():
    send = AsyncMock(side_effect=[True, False, True])
    monitor = _array_monitor([_disk("DISK_DSBL")] + [_disk("DISK_OK")] * 3, send)
    for _ in range(4):
        await monitor.check_once()
    assert send.await_count == 3, "alert, a lost recovery, its retry, then quiet"
    assert "back to normal" in str(send.await_args)
