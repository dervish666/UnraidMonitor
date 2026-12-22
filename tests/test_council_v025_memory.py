"""Memory monitor sequences from the second council round on 0.25."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.config import MemoryConfig
from src.monitors.memory_monitor import MemoryMonitor, MemoryState


class Host:
    """A memory monitor over a fake Docker whose containers really stop and start."""

    def __init__(self, *running: str, killable: list[str] | None = None):
        self.percent = 60.0
        self.running = set(running)
        self.stubborn: set[str] = set()
        self.docker_down = False
        self.telegram_down = False
        self.alerts: list[tuple[str, str]] = []
        self.asked: list[str] = []
        docker = MagicMock()
        docker.containers.list.side_effect = self._list
        docker.containers.get.side_effect = self._get
        config = MemoryConfig.from_dict({
            "enabled": True, "killable_containers": killable or list(running),
            "warning_threshold": 90, "critical_threshold": 95, "safe_threshold": 80,
        })
        config.kill_delay_seconds = 0.001
        config.stabilization_wait = 0
        self.monitor = MemoryMonitor(docker, config, self._on_alert, self._on_ask)
        self.monitor.get_memory_percent = lambda: self.percent
        self.monitor._system_memory = lambda: (self.percent, 100)
        self.monitor._container_memory_bytes = AsyncMock(return_value=0)

    def _list(self, **_):
        if self.docker_down:
            raise RuntimeError("docker is busy")
        found = []
        for name in sorted(self.running):
            container = MagicMock(status="running", attrs={"Names": [f"/{name}"]})
            container.name = name
            found.append(container)
        return found

    def _get(self, name):
        def stop(**_):
            if name in self.stubborn:
                raise RuntimeError("cannot stop")
            self.running.discard(name)

        return SimpleNamespace(stop=stop, start=lambda: self.running.add(name))

    async def _on_alert(self, title, message, *_):
        if self.telegram_down:
            return False
        self.alerts.append((title, message))
        return True

    async def _on_ask(self, name):
        if self.telegram_down:
            return False
        self.asked.append(name)
        return True

    @property
    def titles(self) -> list[str]:
        return [title for title, _ in self.alerts]

    async def at(self, percent: float, times: int = 1) -> None:
        self.percent = percent
        for _ in range(times):
            await self.monitor._check_memory()
            await results_sent(self.monitor)

    async def stop_next(self) -> bool:
        stopped = await self.monitor._execute_kill_countdown()
        await results_sent(self.monitor)
        return stopped


async def results_sent(monitor: MemoryMonitor) -> None:
    """Let the task that sends stop results finish what it was started for."""
    if monitor._result_sender is not None:
        await monitor._result_sender


# --- Restart questions ------------------------------------------------------------


async def test_every_stopped_container_gets_its_question():
    host = Host("a", "b")
    await host.at(97)
    assert await host.stop_next()
    await host.monitor._handle_critical(97)
    assert await host.stop_next()
    await host.at(60, times=3)
    assert host.asked == ["a", "b"], "each once, neither waiting for the other's answer"


async def test_a_container_started_by_hand_is_not_asked_about_and_blocks_nothing():
    host = Host("a", "b")
    await host.at(97)
    await host.stop_next()
    await host.monitor._handle_critical(97)
    await host.stop_next()
    host.running.add("a")
    await host.at(60, times=3)
    assert host.asked == ["b"]
    assert host.monitor.killed_containers == ["b"]


async def test_an_ignored_question_does_not_hold_back_the_next_event():
    host = Host("a", "b")
    await host.at(97)
    await host.stop_next()
    await host.at(60)
    await host.at(97)
    await host.stop_next()
    await host.at(60, times=3)
    assert host.asked == ["a", "b"]


async def test_a_container_stopped_again_is_asked_about_again():
    host = Host("a")
    for _ in range(2):
        host.running.add("a")
        await host.at(97)
        assert await host.stop_next()
        await host.at(60, times=2)
    assert host.asked == ["a", "a"]


async def test_a_question_no_chat_got_is_asked_again():
    host = Host("a")
    await host.at(97)
    await host.stop_next()
    host.telegram_down = True
    await host.at(60)
    host.telegram_down = False
    await host.at(60, times=2)
    assert host.asked == ["a"]


# --- What may be stopped ----------------------------------------------------------


@pytest.mark.parametrize("between", [82, 92])
async def test_a_container_started_again_mid_event_can_be_stopped_again(between):
    host = Host("a")
    await host.at(97)
    assert await host.stop_next()
    await host.at(between if between < 90 else 89)
    host.running.add("a")
    await host.at(between)
    await host.at(97)
    assert host.monitor.get_pending_kill() == "a"
    assert "Memory Critical - No Action Available" not in host.titles


async def test_docker_failing_first_does_not_protect_a_restarted_container():
    host = Host("a")
    await host.at(97)
    await host.stop_next()
    await host.at(60)
    host.running.add("a")
    host.docker_down = True
    await host.at(97)
    host.docker_down = False
    await host.at(97)
    assert host.monitor.get_pending_kill() == "a"


async def test_a_leftover_target_is_not_stopped_after_docker_stops_answering():
    host = Host("x", "y")
    host.stubborn = {"x"}
    await host.at(97)
    await host.stop_next()
    assert host.monitor.get_pending_kill() == "y"
    await host.at(60)
    assert host.monitor.get_pending_kill() is None
    host.docker_down = True
    await host.at(97)
    assert host.titles[-1] == "Memory Critical - Docker Not Answering"
    assert not await host.stop_next()
    assert "y" in host.running


async def test_docker_not_answering_is_reported_in_every_event():
    host = Host("a")
    host.docker_down = True
    for _ in range(2):
        await host.at(97, times=2)
        await host.at(60)
    assert host.titles == ["Memory Critical - Docker Not Answering"] * 2


async def test_a_failed_stop_is_tried_again_in_the_next_event():
    host = Host("x")
    host.stubborn = {"x"}
    await host.at(97)
    await host.stop_next()
    assert host.titles[-1] == "Memory Critical - No Action Available"
    host.stubborn = set()
    await host.at(60)
    await host.at(97)
    assert host.monitor.get_pending_kill() == "x"


# --- One alert per event ----------------------------------------------------------


async def test_a_warning_no_chat_got_is_sent_once_telegram_is_back():
    host = Host("a")
    host.telegram_down = True
    await host.at(92)
    host.telegram_down = False
    await host.at(92, times=3)
    assert host.titles == ["Memory Warning"]


async def test_critical_falling_straight_to_safe_ends_the_event():
    host = Host("a")
    await host.at(97)
    await host.at(60)
    assert host.monitor._state is MemoryState.NORMAL
    await host.at(92)
    assert host.titles == ["Memory Critical", "Container Not Stopped", "Memory Warning"]


@pytest.mark.parametrize("trouble", ["docker_down", "telegram_down"])
async def test_no_after_a_repeated_alert_still_means_no(trouble):
    """An alert repeated after an outage must not leave its retry armed."""
    host = Host("a", killable=["b"] if trouble == "telegram_down" else ["a"])
    setattr(host, trouble, True)
    await host.at(97)
    setattr(host, trouble, False)
    host.monitor._config.killable_containers = ["a"]
    await host.at(97)
    assert host.monitor.get_pending_kill() == "a"
    assert await host.monitor.cancel_pending_kill()
    assert not await host.stop_next()
    await host.at(97, times=3)
    assert host.monitor.get_pending_kill() is None
    assert host.titles.count("Memory Critical") == 1


@pytest.mark.parametrize("trouble", ["docker_down", "telegram_down"])
async def test_an_owed_alert_does_not_leak_into_the_next_event(trouble):
    host = Host("a", killable=["b"] if trouble == "telegram_down" else ["a"])
    setattr(host, trouble, True)
    await host.at(97)
    await host.at(60)
    setattr(host, trouble, False)
    host.alerts.clear()
    await host.at(92, times=3)
    assert host.titles == ["Memory Warning"]


# --- A stop never waits for Telegram ----------------------------------------------


async def test_a_hanging_alert_does_not_hold_up_the_countdown(monkeypatch):
    host = Host("a")
    delivered, release = [], asyncio.Event()

    async def hang(title, *_):
        await release.wait()
        delivered.append(title)
        return True

    host.monitor._on_alert = hang
    real_wait, limits = asyncio.wait, []

    def short_wait(tasks, timeout):
        limits.append(timeout)
        return real_wait(tasks, timeout=0.01)

    monkeypatch.setattr("src.monitors.memory_monitor.asyncio.wait", short_wait)
    host.monitor._config.kill_delay_seconds = 30
    await asyncio.wait_for(host.at(97), 2)
    assert limits == [30], "no longer than one countdown"
    host.monitor._config.kill_delay_seconds, host.monitor._countdown_ends = 0.001, None
    assert host.monitor.get_pending_kill() == "a"
    release.set()
    assert await host.stop_next()
    await asyncio.sleep(0)
    assert "Memory Critical" in delivered, "the alert still goes out"
    assert not host.monitor._late_sends
