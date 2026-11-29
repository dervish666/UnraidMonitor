"""Startup message: the offline note, the relay hint, and the census being armed."""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import pytest

import src.startup as startup_mod
from src.bot.health_command import (
    RELAY_HINT,
    build_startup_lines,
    collect_status,
    health_command,
    heartbeat_ping_line,
    startup_hints,
)
from src.bot.offline_report import OfflineCensus
from src.config import AutoHealConfig
from src.state import ContainerStateManager
from src.utils.heartbeat import OffHostPing
from src.utils.last_alive import LastAlive, OfflineGap

UTC = timezone.utc
START = datetime(2026, 11, 29, 3, 20, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _utc(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")


def _healthy_items():
    return collect_status(
        monitor=NS(is_running=True, state_manager=NS(get_all=lambda: list(range(5)))),
        log_watcher=NS(is_running=True, containers=[1], total_drops=0),
        resource_monitor=NS(is_running=True),
        memory_monitor=NS(is_running=True),
        image_update_monitor=NS(is_running=True),
        auto_heal_config=NS(enabled=False, containers=[]),
        ups_monitor=None,
        unraid_client=NS(is_connected=True),
        unraid_system_monitor=NS(is_running=True),
        unraid_array_monitor=NS(is_running=True),
    )


def test_offline_note_sits_under_the_header_and_is_not_a_problem():
    note = "Bot was offline 02:14 to 03:20; server booted 03:12."
    plain = build_startup_lines(_healthy_items(), version="0.24.0", ai_lines=[], ai_problems=[])
    lines = build_startup_lines(
        _healthy_items(), version="0.24.0", ai_lines=[], ai_problems=[],
        notes=[note], hints=[RELAY_HINT],
    )
    assert lines[0] == plain[0]  # same header colour and count
    assert lines[1:4] == ["", note, ""]
    assert lines[-1] == RELAY_HINT and lines[-2] == ""


def test_relay_hint_only_while_unraid_answers_and_the_relay_is_off():
    assert startup_hints(NS(is_connected=True), None) == [RELAY_HINT]
    assert startup_hints(NS(is_connected=True), NS(is_running=True)) == []
    assert startup_hints(NS(is_connected=False), None) == []
    assert startup_hints(None, None) == []


async def test_startup_message_carries_the_offline_note(tmp_path, monkeypatch):
    monkeypatch.setattr(startup_mod, "ANNOUNCED_VERSION_PATH", str(tmp_path / "v.json"))
    monkeypatch.setattr(startup_mod, "BOT_VERSION", "0.24.0")
    bot = MagicMock()
    bot.send_message = AsyncMock()
    chats = MagicMock()
    chats.get_all_chat_ids.return_value = [555]
    uc = MagicMock()
    uc.client = NS(is_connected=True)
    uc.system_monitor = uc.array_monitor = uc.notification_monitor = uc.ups_monitor = None
    gap = OfflineGap(
        datetime(2026, 11, 29, 2, 14, tzinfo=UTC), START,
        boot_time=datetime(2026, 11, 29, 3, 12, tzinfo=UTC), previous_version="0.24.0",
    )
    await startup_mod._send_startup_notification(
        bot, chats, MagicMock(), {"containers": []}, uc,
        image_update_monitor=None, auto_heal_config=AutoHealConfig(),
        resource_monitor=None, memory_monitor=None, log_watcher=None, monitor=None,
        offline_gap=gap,
    )
    text = bot.send_message.call_args.kwargs["text"]
    assert "Bot was offline 02:14 to 03:20; server booted 03:12." in text
    assert RELAY_HINT in text


async def test_open_offline_report_arms_the_census_with_the_boot_time(tmp_path):
    path = tmp_path / "last_alive.json"
    path.write_text(json.dumps({
        "timestamp": "2026-11-29T02:14:00+00:00", "version": "0.24.0", "containers": ["plex", "vpn"],
    }))
    last_alive = LastAlive(path=str(path), version="0.24.0", clock=lambda: START)
    uc = NS(client=NS(
        is_connected=True,
        get_system_metrics=AsyncMock(return_value={"uptime": "2026-11-29T03:12:00.000Z"}),
    ))
    monitor = NS(reconcile_hooks=[], shared_client=NS(connected=True))
    config = NS(protected_containers=["vpn"], ignored_containers=[])
    gap = await startup_mod._open_offline_report(
        last_alive, uc, monitor, ContainerStateManager(), MagicMock(), MagicMock(), config,
    )
    assert gap is not None and gap.boot_time == datetime(2026, 11, 29, 3, 12, tzinfo=UTC)
    assert [type(h) for h in monitor.reconcile_hooks] == [OfflineCensus]
    assert json.loads(path.read_text())["census"]["containers"] == ["plex", "vpn"]
    assert last_alive.armed  # beats may now replace the record


async def test_open_offline_report_after_a_short_restart_arms_nothing(tmp_path):
    path = tmp_path / "last_alive.json"
    path.write_text(json.dumps({
        "timestamp": (START - timedelta(minutes=2)).isoformat(), "containers": ["plex"],
    }))
    last_alive = LastAlive(path=str(path), version="0.24.0", clock=lambda: START)
    monitor = NS(reconcile_hooks=[], shared_client=NS(connected=True))
    gap = await startup_mod._open_offline_report(
        last_alive, NS(client=None), monitor, ContainerStateManager(), MagicMock(), MagicMock(),
        NS(protected_containers=[], ignored_containers=[]),
    )
    assert gap is None and monitor.reconcile_hooks == []
    assert last_alive.armed
    assert json.loads(path.read_text())["timestamp"] == START.isoformat()


async def test_health_shows_the_off_host_heartbeat():
    assert "Not set" in heartbeat_ping_line(None)
    ping = OffHostPing("https://hc-ping.com/secret-token")
    assert "secret-token" not in heartbeat_ping_line(ping)
    ping.health.ok()
    assert "✅" in heartbeat_ping_line(ping)
    ping.health.failed("timed out")
    line = heartbeat_ping_line(ping)
    assert "🔴" in line and "timed out" in line

    message = MagicMock()
    message.answer = AsyncMock()
    await health_command(datetime.now(UTC), heartbeat_ping=ping)(message)
    text = message.answer.call_args.args[0]
    assert "Off-host heartbeat" in text and "secret-token" not in text


def test_census_counts_docker_as_answering_only_while_the_event_stream_is_up():
    """shared_client.connected stays True through an outage; the census must not."""
    from src.monitors.docker_events import DockerEventMonitor

    monitor = DockerEventMonitor(state_manager=ContainerStateManager())
    assert not startup_mod._docker_answering(monitor)  # never connected

    monitor._client = MagicMock()
    monitor._shared_client.replace(monitor._client)
    monitor.poll_health.ok()
    assert startup_mod._docker_answering(monitor)

    monitor.poll_health.failed(ConnectionError("socket gone"))  # the stream broke
    assert monitor.shared_client.connected  # the old reading would still say yes
    assert not startup_mod._docker_answering(monitor)
    monitor.poll_health.failed(ConnectionError("reconnect refused"))
    assert not startup_mod._docker_answering(monitor)

    monitor.poll_health.ok()  # _reconnect reloaded the container list
    assert startup_mod._docker_answering(monitor)
