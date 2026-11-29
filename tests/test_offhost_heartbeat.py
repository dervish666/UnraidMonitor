"""bot.heartbeat_url: one GET per beat, a streak logged once, the token never logged."""

import asyncio
import logging
import socket

import pytest
from aiohttp import web

from src.config import BotConfig
from src.utils.heartbeat import OffHostPing, heartbeat_loop, redact_url

TOKEN = "3f9c1e2a-secret-token-7b"


async def _server(handler):
    app = web.Application()
    app.router.add_get(f"/ping/{TOKEN}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    return runner, f"http://127.0.0.1:{port}/ping/{TOKEN}"


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_redact_url_hides_the_token():
    assert redact_url(f"https://hc-ping.com/{TOKEN}") == "https://hc-ping.com/…"
    assert redact_url(f"http://kuma.lan:3001/api/push/{TOKEN}?status=up") == "http://kuma.lan:3001/…"
    assert redact_url(f"https://user:{TOKEN}@example.com") == "https://example.com"
    assert redact_url("https://example.com/") == "https://example.com"


async def test_ping_success_records_it():
    hits = []

    async def ok(request):
        hits.append(request.path)
        return web.Response(text="OK")

    runner, url = await _server(ok)
    try:
        ping = OffHostPing(url, timeout=2)
        assert await ping.ping() is True
        assert hits == [f"/ping/{TOKEN}"]
        assert ping.health.last_success is not None
        assert "last ping" in ping.describe()
        assert TOKEN not in ping.describe()
    finally:
        await runner.cleanup()


async def test_failure_streak_logs_once_and_recovery_once_without_the_token(caplog):
    state = {"status": 500}

    async def flaky(request):
        return web.Response(status=state["status"])

    runner, url = await _server(flaky)
    try:
        ping = OffHostPing(url, timeout=2)
        with caplog.at_level(logging.DEBUG, logger="src.utils.heartbeat"):
            for _ in range(4):
                assert await ping.ping() is False
            assert ping.health.consecutive_failures == 4
            assert "HTTP 500" in ping.describe()
            state["status"] = 200
            assert await ping.ping() is True
            state["status"] = 503
            assert await ping.ping() is False
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        infos = [r for r in caplog.records if "answering again" in r.getMessage()]
        assert len(warnings) == 2  # one per streak, not one per beat
        assert len(infos) == 1 and "after 4 failed pings" in infos[0].getMessage()
        assert TOKEN not in caplog.text
        assert TOKEN not in ping.describe()
    finally:
        await runner.cleanup()


async def test_refused_connection_and_timeout_are_named_without_the_url(caplog):
    refused = OffHostPing(f"http://127.0.0.1:{_closed_port()}/ping/{TOKEN}", timeout=2)
    with caplog.at_level(logging.WARNING, logger="src.utils.heartbeat"):
        assert await refused.ping() is False
    assert refused.health.last_error == "could not connect"

    async def slow(request):
        await asyncio.sleep(2)
        return web.Response(text="late")

    runner, url = await _server(slow)
    try:
        timed = OffHostPing(url, timeout=0.2)
        with caplog.at_level(logging.WARNING, logger="src.utils.heartbeat"):
            assert await timed.ping() is False
        assert timed.health.last_error == "timed out"
    finally:
        await runner.cleanup()
    assert TOKEN not in caplog.text


# ---------------------------------------------------------------------------
# Heartbeat hooks
# ---------------------------------------------------------------------------


async def test_beat_hooks_run_each_beat_and_join_late(tmp_path):
    first, late = [], []
    hooks = []

    async def one():
        first.append(1)

    async def two():
        late.append(1)

    hooks.append(one)
    task = asyncio.create_task(heartbeat_loop(str(tmp_path / "hb"), interval=0.01, on_beat=hooks))
    await asyncio.sleep(0.03)
    hooks.append(two)  # added after config loads
    await asyncio.sleep(0.03)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(first) >= 3 and late


async def test_beat_hooks_stop_with_the_beat_and_a_raising_hook_is_survived(tmp_path):
    alive = {"v": False}
    calls = []

    async def boom():
        calls.append(1)
        raise RuntimeError("hook broke")

    task = asyncio.create_task(heartbeat_loop(
        str(tmp_path / "hb"), interval=0.01, alive=lambda: alive["v"], on_beat=[boom],
    ))
    await asyncio.sleep(0.05)
    assert calls == []  # every monitor dead: no ping, no record
    alive["v"] = True
    await asyncio.sleep(0.05)
    assert len(calls) >= 2 and not task.done()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


def test_heartbeat_url_config(caplog):
    assert BotConfig.from_dict({}).heartbeat_url is None
    assert BotConfig.from_dict({"heartbeat_url": ""}).heartbeat_url is None
    url = f"https://hc-ping.com/{TOKEN}"
    assert BotConfig.from_dict({"heartbeat_url": f"  {url} "}).heartbeat_url == url
    with caplog.at_level(logging.WARNING):
        bad = BotConfig.from_dict({"heartbeat_url": f"hc-ping.com/{TOKEN}"})
    assert bad.heartbeat_url is None
    assert "http://" in caplog.text and TOKEN not in caplog.text
