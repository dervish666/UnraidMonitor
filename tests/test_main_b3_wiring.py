"""main(): /setup with Docker down at boot, the last-alive record and the off-host ping."""

import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import docker

import src.main as main_mod
from src.utils.heartbeat import OffHostPing


async def test_normal_boot_with_docker_down_still_registers_setup(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    previous = '{"timestamp": "2026-11-29T01:00:00+00:00", "containers": ["plex"]}'
    (tmp_path / "data" / "last_alive.json").write_text(previous)
    config_path = tmp_path / "config.yaml"
    config_path.write_text("unraid: {}\n")

    settings = NS(
        config_path=str(config_path), telegram_bot_token="t", telegram_allowed_users=[1],
        anthropic_api_key=None, openai_api_key=None, unraid_api_key=None,
    )
    monkeypatch.setattr(main_mod, "Settings", lambda: settings)
    monkeypatch.setattr(main_mod, "unknown_env_file_keys", lambda: [])
    config = NS(
        docker=NS(socket_path="unix:///nonexistent.sock"),
        bot=NS(heartbeat_url="https://hc-ping.com/secret-token"),
    )
    monkeypatch.setattr(main_mod, "AppConfig", lambda s: config)
    monkeypatch.setattr(main_mod, "build_wizard_provider", lambda s: None)

    def docker_down(*a, **k):
        raise docker.errors.DockerException("Error while fetching server API version")
    monkeypatch.setattr(main_mod.docker, "DockerClient", docker_down)

    bot = MagicMock()
    bot.session.close = AsyncMock()
    monkeypatch.setattr(main_mod, "create_bot", lambda token: bot)

    async def polling(_bot):
        await asyncio.sleep(0.05)

    dp = MagicMock()
    dp.start_polling = polling
    monkeypatch.setattr(main_mod, "create_dispatcher", lambda *a, **k: dp)

    registered = []
    monkeypatch.setattr(
        main_mod, "register_setup_wizard",
        lambda d, wizard, **k: registered.append((wizard, k)),
    )
    beats = {}

    async def fake_heartbeat(**kwargs):
        beats.update(kwargs)
        await asyncio.Event().wait()
    monkeypatch.setattr(main_mod, "heartbeat_loop", fake_heartbeat)
    started = AsyncMock()
    monkeypatch.setattr(main_mod, "start_monitoring", started)
    waited = AsyncMock()
    monkeypatch.setattr(main_mod, "wait_until_safe", waited)

    await main_mod.main()

    assert len(registered) == 1, "/setup was not registered with Docker down"
    wizard, kwargs = registered[0]
    assert kwargs.get("register_start") is False

    hooks = beats["on_beat"]
    assert any(isinstance(getattr(h, "__self__", None), OffHostPing) for h in hooks)
    started.assert_awaited_once()
    waited.assert_awaited_once()  # a /pull swap finishes before the process goes
    assert started.call_args.kwargs["heartbeat_ping"].target == "https://hc-ping.com/…"
    assert started.call_args.kwargs["last_alive"] is not None

    # start_monitoring (mocked) never reported the gap, so neither a beat nor
    # the clean exit may replace the previous record.
    record = json.loads((tmp_path / "data" / "last_alive.json").read_text())
    assert record == json.loads(previous)
