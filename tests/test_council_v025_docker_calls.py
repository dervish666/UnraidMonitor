"""Council round 1 (v0.25): how often the bot asks Docker, a registry or a model."""

import asyncio
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import docker
import pytest

from src.bot.ignore_command import IgnoreSelectionState, ignore_done_callback
from src.config import ImageUpdatesConfig, ResourceConfig
from src.monitors.image_update_monitor import ImageUpdateMonitor
from src.monitors.log_watcher import LogWatcher
from src.monitors.resource_monitor import ResourceMonitor
from src.services.docker_client import memory_stats, running_containers
from src.services.llm.anthropic_provider import AnthropicProvider
from src.services.llm.provider import LLMResponse, ToolCall
from src.services.nl_processor import NLProcessor

STATS = {"memory_stats": {"usage": 10, "limit": 100, "stats": {}}}


def _sparse(name: str, *aliases: str) -> MagicMock:
    """As docker-py returns it from a sparse list: no .name, names in attrs."""
    container = MagicMock(attrs={"Id": name, "Names": [*aliases, f"/{name}"], "State": "running"})
    container.name = None
    container.stats.return_value = STATS
    return container


def _client(*containers: MagicMock) -> MagicMock:
    client = MagicMock()
    client.containers.list.return_value = list(containers)
    return client


def test_a_sparse_list_is_read_by_the_containers_own_name():
    assert list(running_containers(_client(_sparse("db", "/web/database")))) == ["db"]


def test_an_old_docker_without_one_shot_still_reads_memory():
    container = _sparse("db")
    container.stats.side_effect = [docker.errors.InvalidVersion("1.41"), STATS]
    assert memory_stats(container) == STATS


async def test_two_resource_looks_in_a_row_read_docker_once():
    container = _sparse("db")
    monitor = ResourceMonitor(_client(container), ResourceConfig(), MagicMock(), MagicMock())
    first = await monitor.get_all_stats()
    assert [s.name for s in first] == ["db"]
    assert await monitor.get_all_stats() == first
    assert container.stats.call_count == 1


async def test_a_muted_container_sends_no_resource_alert():
    alerts, mutes = MagicMock(), MagicMock()
    alerts.send_resource_alert = AsyncMock(return_value=True)
    mutes.is_muted.return_value = True
    monitor = ResourceMonitor(_client(), ResourceConfig(), alerts, MagicMock(), mutes)
    violation = MagicMock(alerted_at=None)
    await monitor._send_alert(MagicMock(), violation)
    alerts.send_resource_alert.assert_not_awaited()
    assert violation.alerted_at is None, "it alerts once the mute ends"


def _image(tag: str) -> MagicMock:
    return MagicMock(attrs={"RepoDigests": [f"{tag}@sha256:old"]}, tags=[f"{tag}:latest"])


async def test_containers_on_one_image_cost_one_registry_lookup():
    def container(name: str) -> MagicMock:
        made = MagicMock(image=_image("app"), attrs={"Config": {"Image": "app:latest"}})
        made.name = name
        return made

    client = _client(container("one"), container("two"))
    client.images.get_registry_data.return_value = SimpleNamespace(id="sha256:new")
    alerts = MagicMock(send_update_alert=AsyncMock(return_value=True))
    monitor = ImageUpdateMonitor(client, ImageUpdatesConfig(), alerts)
    await monitor.check_once()
    assert len(alerts.send_update_alert.await_args.args[0]) == 2
    assert client.images.get_registry_data.call_count == 1


async def test_stopping_a_container_does_not_announce_its_update_again():
    running = MagicMock(image=_image("app"), attrs={"Config": {"Image": "app:latest"}})
    running.name = "app"
    client = MagicMock()
    up = True
    client.containers.list.side_effect = (
        lambda all=False, **_: [running] if all or up else []
    )
    client.images.get_registry_data.return_value = SimpleNamespace(id="sha256:new")
    alerts = MagicMock(send_update_alert=AsyncMock(return_value=True))
    monitor = ImageUpdateMonitor(client, ImageUpdatesConfig(), alerts)
    for up in (True, False, True):
        await monitor.check_once()
    assert alerts.send_update_alert.await_count == 1


async def test_the_image_monitor_stops_at_once():
    monitor = ImageUpdateMonitor(_client(), ImageUpdatesConfig(), MagicMock())
    task = asyncio.create_task(monitor.start())
    await asyncio.sleep(0.05)
    monitor.stop()
    await asyncio.wait_for(task, 0.5)


async def test_a_stopped_containers_log_is_read_once_until_it_runs_again():
    container = MagicMock(id="one", attrs={"State": {"Status": "exited", "FinishedAt": "t1"}})
    container.logs.side_effect = lambda **_: iter([b"last words\n"])
    client = MagicMock()
    client.containers.get.return_value = container
    seen: list[str] = []

    async def on_error(_name: str, line: str) -> None:
        seen.append(line)

    watcher = LogWatcher(["app"], ["words"], [], on_error=on_error)
    watcher._client, watcher._running = client, True
    for _ in range(3):
        await asyncio.wait_for(watcher._stream_logs("app"), 2)
    assert container.logs.call_count == 1
    assert seen == ["last words"]
    container.attrs = {"State": {"Status": "running"}}
    await asyncio.wait_for(watcher._stream_logs("app"), 2)
    assert container.logs.call_count == 2


async def test_an_idle_log_stream_does_not_wake_the_loop(monkeypatch):
    """A quiet container used to wake its watcher every second."""
    from threading import Event

    release = Event()

    def quiet(**_):
        release.wait(5)
        yield from ()

    container = MagicMock(attrs={"State": {"Status": "running"}})
    container.logs.side_effect = quiet
    client = MagicMock()
    client.containers.get.return_value = container
    watcher = LogWatcher(["app"], ["x"], [])
    watcher._client, watcher._running = client, True
    timed = MagicMock(side_effect=AssertionError("polled"))
    monkeypatch.setattr("src.monitors.log_watcher.asyncio.wait_for", timed)
    task = asyncio.create_task(watcher._stream_logs("app"))
    await asyncio.sleep(0.05)
    release.set()
    done, _ = await asyncio.wait([task], timeout=2)
    assert done and task.exception() is None


async def test_a_tool_conversation_is_cached_up_to_its_last_message():
    client = MagicMock()
    client.messages.create = AsyncMock(return_value=SimpleNamespace(
        content=[], stop_reason="end_turn", usage=None,
    ))
    provider = AnthropicProvider(client, "model")
    ask = [{"role": "user", "content": "hi"}]
    await provider.chat(ask, tools=[{"name": "t"}])
    assert client.messages.create.await_args.kwargs["cache_control"] == {"type": "ephemeral"}
    await provider.chat(ask)
    assert "cache_control" not in client.messages.create.await_args.kwargs


async def test_lookups_run_together_and_only_one_action_reaches_confirmation():
    calls = [
        ToolCall("", "get_container_list", {}), ToolCall("", "restart_container", {"n": 1}),
        ToolCall("", "get_server_stats", {}), ToolCall("", "stop_container", {"n": 2}),
    ]
    provider = MagicMock(supports_tools=True)
    provider.chat = AsyncMock(side_effect=[
        LLMResponse(text="", stop_reason="tool_use", tool_calls=calls),
        LLMResponse(text="done", stop_reason="end_turn", tool_calls=None),
    ])
    together = asyncio.Barrier(2) if hasattr(asyncio, "Barrier") else None
    ran: list[str] = []

    async def execute(name: str, _args: dict) -> str:
        ran.append(name)
        if name.startswith("get_"):
            if together is not None:
                await asyncio.wait_for(together.wait(), 1)
            return f"result of {name}"
        return f"CONFIRMATION_NEEDED:{name.split('_')[0]}:app"

    processor = NLProcessor.__new__(NLProcessor)
    processor._executor = SimpleNamespace(execute=execute)
    processor._max_tokens, processor._max_tool_iterations = 100, 5
    processor._cached_tools = [{}]
    messages: list[dict] = [{"role": "user", "content": "x"}]
    _, pending = await processor._call_llm(provider, messages)
    assert pending == {"action": "restart", "container": "app"}
    assert "stop_container" not in ran
    contents = [m["content"] for m in messages if m["role"] == "tool_result"]
    assert contents[0] == "result of get_container_list"
    assert contents[2] == "result of get_server_stats"
    assert contents[3].startswith("Refused")


async def test_several_errors_are_analysed_together_and_saved_once():
    selection = IgnoreSelectionState()
    errors = [f"error {i}" for i in range(4)]
    selection.set_pending(1, "app", errors)
    for i in range(4):
        selection.toggle_selection(1, i)
    running = most = 0

    async def analyze(**kwargs):
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0.01)
        running -= 1
        return None

    ignores = MagicMock()
    ignores.add_ignore.return_value = True
    tap = MagicMock(from_user=SimpleNamespace(id=1), answer=AsyncMock())
    tap.message.edit_text = AsyncMock()
    await ignore_done_callback(ignores, selection, MagicMock(analyze_error=analyze))(tap)
    assert most > 1
    ignores.batch_updates.assert_called_once()
    assert [c.args[1] for c in ignores.add_ignore.call_args_list] == errors


@pytest.mark.parametrize("module", ["src.main", "src.startup"])
def test_the_ai_sdks_load_only_when_used(module):
    code = f"import sys, {module}; print([m for m in ('anthropic', 'openai') if m in sys.modules])"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert out.stdout.strip() == "[]", out.stderr
