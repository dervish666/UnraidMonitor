"""The bot starts with what it can reach.

Docker down at boot used to raise out of start_monitoring, which took the
Unraid and UPS monitors (which never touch Docker) down with it.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import docker
import pytest

from src.background import _BackgroundTasks
from src.bot.telegram_bot import create_dispatcher
from src.config import AppConfig, Settings
from src.alerts.manager import ChatIdStore
from src.monitors.docker_events import DockerEventMonitor
from src.services.docker_client import SharedDockerClient
from src.state import ContainerStateManager
from src.startup import start_monitoring


def _no_docker(*args, **kwargs):
    raise docker.errors.DockerException("Error while fetching server API version: no socket")


@pytest.fixture
def workdir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "config.yaml").write_text(
        "nut:\n  enabled: true\n  host: 127.0.0.1\n  port: 1\n"
        "resource_monitoring:\n  enabled: false\n"
    )
    return tmp_path


async def test_ups_monitoring_starts_when_docker_is_down(workdir):
    settings = Settings(  # type: ignore[call-arg]
        _env_file=None, telegram_bot_token="1:x", telegram_allowed_users="1",
        config_path=str(workdir / "config" / "config.yaml"),
    )
    config = AppConfig(settings)
    bot = MagicMock()
    bot.send_message = AsyncMock()
    bot.set_my_commands = AsyncMock()
    bot.delete_my_commands = AsyncMock()
    bg = _BackgroundTasks()

    with patch("src.monitors.docker_events.docker.DockerClient", side_effect=_no_docker), \
         patch("src.monitors.log_watcher.docker.DockerClient", side_effect=_no_docker), \
         patch("src.startup._build_provider_registry", new=AsyncMock(return_value=MagicMock(
             get_provider=MagicMock(return_value=None)))):
        await start_monitoring(config, settings, bot, create_dispatcher([1]), ChatIdStore(), bg)
        await asyncio.sleep(0)

        assert bg.ups_monitor is not None and bg.ups_monitor.is_running
        assert bg.monitor is not None and not bg.monitor.connected
        await bg.shutdown()


async def test_disconnected_shared_client_raises_a_docker_error():
    client = SharedDockerClient(None)
    assert not client.connected
    with pytest.raises(docker.errors.DockerException):
        client.containers.list()


async def test_event_monitor_connects_once_docker_answers():
    monitor = DockerEventMonitor(state_manager=ContainerStateManager())
    monitor.INITIAL_BACKOFF_SECONDS = 0  # type: ignore[misc]
    monitor._backoff_seconds = 0
    live = MagicMock()
    live.containers.list.return_value = []
    live.events.return_value = iter([])
    attempts = iter([_no_docker, _no_docker, lambda **kw: live])

    with patch("src.monitors.docker_events.docker.DockerClient",
               side_effect=lambda **kw: next(attempts)(**kw)):
        with pytest.raises(docker.errors.DockerException):
            monitor.connect()
        shared = monitor.shared_client
        assert shared is not None and not shared.connected

        task = asyncio.create_task(monitor.start())
        for _ in range(50):
            await asyncio.sleep(0.01)
            if monitor.connected:
                break
        monitor._running = False
        task.cancel()

    assert monitor.connected
    # Consumers holding the wrapper from startup now reach the live daemon.
    assert shared.client is live


# -- A daemon that answers but fails the container list ----------------------------


def _listed(name: str, cid: str) -> MagicMock:
    c = MagicMock()
    c.name, c.id, c.status = name, cid, "running"
    c.image.tags = ["img:latest"]
    c.attrs = {"Id": cid, "State": {"Status": "running", "Running": True}}
    return c


def _half_up_client(stop) -> MagicMock:
    """Builds fine (the version check answered), then the list call fails."""
    client = MagicMock()
    client.containers.list.side_effect = docker.errors.APIError("500 Server Error: context deadline exceeded")

    def events(**_):
        stop.wait(5)  # an idle stream, until the test ends
        return iter([])

    client.events.side_effect = events
    return client


async def test_docker_failing_the_list_at_boot_is_not_taken_as_up(workdir, monkeypatch):
    """The client built, the container list did not. Before, the monitor was
    left "connected" with an empty state: start() never retried, the census
    took plex and sonarr for gone and last_alive.json recorded nothing running.
    """
    import json
    import threading
    from datetime import datetime, timedelta, timezone

    import src.startup as startup_mod
    from src.bot.offline_report import OfflineCensus
    from src.utils.last_alive import LastAlive

    monkeypatch.setattr(DockerEventMonitor, "INITIAL_BACKOFF_SECONDS", 0)
    (workdir / "data").mkdir()
    record = workdir / "data" / "last_alive.json"
    record.write_text(json.dumps({
        "timestamp": (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(),
        "version": "0.24.0", "containers": ["plex", "sonarr"],
    }))
    last_alive = LastAlive(path=str(record), version="0.24.0")
    settings = Settings(  # type: ignore[call-arg]
        _env_file=None, telegram_bot_token="1:x", telegram_allowed_users="1",
        config_path=str(workdir / "config" / "config.yaml"),
    )
    config = AppConfig(settings)
    bot = MagicMock()
    bot.send_message = AsyncMock()
    bot.set_my_commands = AsyncMock()
    bot.delete_my_commands = AsyncMock()
    bg = _BackgroundTasks()
    stop = threading.Event()
    client = _half_up_client(stop)

    try:
        # Both monitors build their client from the one docker module, so a
        # single patch serves them.
        with patch("src.monitors.docker_events.docker.DockerClient", return_value=client), \
             patch("src.startup._build_provider_registry", new=AsyncMock(return_value=MagicMock(
                 get_provider=MagicMock(return_value=None)))):
            await start_monitoring(
                config, settings, bot, create_dispatcher([1]), ChatIdStore(), bg,
                last_alive=last_alive,
            )
            monitor = bg.monitor
            assert monitor is not None
            await asyncio.sleep(0.05)  # start() is retrying the list meanwhile

            assert not monitor.connected
            assert not monitor.shared_client.connected
            assert not startup_mod._docker_answering(monitor)
            assert startup_mod._running_names(monitor, monitor.state_manager) is None
            # The record keeps the list from before the gap.
            assert json.loads(record.read_text())["containers"] == ["plex", "sonarr"]
            census = [h for h in monitor.reconcile_hooks if isinstance(h, OfflineCensus)]
            assert len(census) == 1
            assert await census[0]() is True
            assert census[0]._first_seen is None  # nothing decided on an empty state
            bot.send_message.assert_not_awaited()

            # The daemon recovers; start()'s own retry loads the list.
            client.containers.list.side_effect = None
            client.containers.list.return_value = [
                _listed("plex", "a" * 64), _listed("sonarr", "b" * 64),
            ]
            for _ in range(200):
                await asyncio.sleep(0.01)
                if monitor.connected:
                    break

            assert monitor.connected and monitor.shared_client.client is client
            assert startup_mod._docker_answering(monitor)
            assert startup_mod._running_names(monitor, monitor.state_manager) == ["plex", "sonarr"]
            assert await census[0]() is True
            assert census[0]._first_seen is not None  # the grace starts now
    finally:
        stop.set()
        await bg.shutdown()


async def test_reconnect_whose_list_fails_keeps_the_old_client_and_state():
    """The stream broke and the new client cannot list: change nothing, retry later."""
    from src.state import ContainerStateManager

    state = ContainerStateManager()
    monitor = DockerEventMonitor(state_manager=state)
    old = MagicMock()
    old.containers.list.return_value = [_listed("plex", "a" * 64)]
    with patch("src.monitors.docker_events.docker.DockerClient", return_value=old):
        monitor.connect()
    assert monitor.connected and monitor.poll_health.consecutive_failures == 0
    monitor.poll_health.failed(ConnectionError("stream broke"))

    new = MagicMock()
    new.containers.list.side_effect = docker.errors.APIError("500 Server Error")
    with patch("src.monitors.docker_events.docker.DockerClient", return_value=new):
        with pytest.raises(docker.errors.APIError):
            monitor._reconnect()

    assert monitor._client is old and monitor.shared_client.client is old
    old.close.assert_not_called()
    new.close.assert_called_once()  # the unused one does not leak a socket
    assert monitor.poll_health.consecutive_failures == 2  # still not answering
    assert state.get("plex") is not None

    # The next try lists fine: switched over, the old one closed.
    new.containers.list.side_effect = None
    new.containers.list.return_value = [_listed("sonarr", "b" * 64)]
    with patch("src.monitors.docker_events.docker.DockerClient", return_value=new):
        monitor._reconnect()
    assert monitor._client is new and monitor.shared_client.client is new
    old.close.assert_called_once()
    assert monitor.poll_health.consecutive_failures == 0
    assert state.get("plex") is None and state.get("sonarr") is not None
