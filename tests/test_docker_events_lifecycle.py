"""What the Docker event monitor sees at connect, and what a stop, OOM or
Telegram outage leaves behind.

Events go through ``_event_loop`` in dockerd's wire shape and the retry pass
through ``_process_alerts``, as in production. Each test starts from the
dangerous state: the container already unhealthy, the send failing, the stop
mark still set.
"""

import asyncio
import time
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import docker
import pytest

from src.alerts.manager import AlertManager
from src.alerts.mute_manager import MuteManager
from src.alerts.rate_limiter import RateLimiter
from src.config import AutoHealConfig
from src.monitors.docker_events import DockerEventMonitor
from src.services.auto_healer import AutoHealer
from src.services.container_control import ContainerController
from src.state import ContainerStateManager
from src.utils.json_store import atomic_write_json


class FakeBot:
    def __init__(self) -> None:
        self.down = False
        self.texts: list[str] = []
        self.send_message = AsyncMock(side_effect=self._send)

    async def _send(self, **kwargs):
        if self.down:
            raise RuntimeError("telegram unreachable")
        self.texts.append(kwargs["text"])
        return MagicMock()


def _event(name: str, action: str, cid: str = "aaa111", **attrs: str) -> dict:
    """A container event as dockerd sends it on /events."""
    attributes = {"image": "linuxserver/sonarr:latest", "name": name, **attrs}
    return {
        "status": action, "id": cid, "from": "linuxserver/sonarr:latest",
        "Type": "container", "Action": action,
        "Actor": {"ID": cid, "Attributes": attributes},
        "scope": "local", "time": 1790000000, "timeNano": 1790000000000000000,
    }


def _die(name: str, exit_code: str, cid: str = "aaa111") -> dict:
    return _event(name, "die", cid, exitCode=exit_code, execDuration="42")


def _kill(name: str, signal: str = "15", cid: str = "aaa111") -> dict:
    return _event(name, "kill", cid, signal=signal)


def _health(name: str, status: str, cid: str = "aaa111") -> dict:
    return _event(name, f"health_status: {status}", cid)


class FakeDocker:
    """Containers by name, as containers.get and containers.list return them."""

    def __init__(self) -> None:
        self.by_name: dict[str, MagicMock] = {}
        self.client = MagicMock()
        self.client.containers.get.side_effect = self._get
        self.client.containers.list.side_effect = lambda all=False, **_: list(self.by_name.values())

    def put(self, name: str, status: str = "running", health: str | None = None,
            cid: str = "aaa111", oom: bool = False) -> None:
        c = MagicMock()
        c.name, c.id, c.status = name, cid, status
        c.image.tags = ["linuxserver/sonarr:latest"]
        state: dict = {
            "Status": status, "Running": status == "running", "OOMKilled": oom,
            "StartedAt": "2026-11-29T09:00:00.123456789Z",
        }
        if health:
            state["Health"] = {"Status": health, "FailingStreak": 3, "Log": []}
        c.attrs = {"Id": cid, "Name": f"/{name}", "State": state}
        self.by_name[name] = c

    def _get(self, name: str) -> MagicMock:
        if name not in self.by_name:
            raise docker.errors.NotFound(f"No such container: {name}")
        return self.by_name[name]


def _monitor(tmp_path, heal: tuple[str, ...] = (), alerted_path: str | None = None):
    bot = FakeBot()
    alerts = AlertManager(bot, chat_id=1)  # type: ignore[arg-type]
    mutes = MuteManager(json_path=str(tmp_path / "mutes.json"))
    monitor = DockerEventMonitor(
        state_manager=ContainerStateManager(),
        alert_manager=alerts,
        rate_limiter=RateLimiter(cooldown_seconds=900),
        mute_manager=mutes,
        unhealthy_alerted_path=alerted_path,
    )
    fake = FakeDocker()
    monitor._client = fake.client
    # The real check-then-restart against the fake daemon, so a container the
    # fake says is stopped is refused the way Docker would refuse it.
    real = ContainerController(fake.client, [])
    controller = MagicMock()
    controller.is_protected.return_value = False
    controller.restart_if_unhealthy = AsyncMock(side_effect=real.restart_if_unhealthy)
    config = AutoHealConfig(enabled=True, containers=list(heal), max_restarts=3, window_minutes=60)
    monitor.set_auto_healer(AutoHealer(config=config, controller=controller, alert_manager=alerts))
    return monitor, bot, mutes, fake, controller


async def _pump(monitor: DockerEventMonitor, events: list[dict]) -> None:
    """Run events through the blocking loop, then dispatch them as the alert task does."""
    monitor._client.events.return_value = iter(events)
    monitor._running = True
    monitor._loop = asyncio.get_running_loop()
    await asyncio.to_thread(monitor._event_loop)
    await asyncio.sleep(0)
    while not monitor._pending_alerts.empty():
        event = monitor._pending_alerts.get_nowait()
        if event is None:
            continue
        kind = event.get("_alert_type")
        if kind == "recovery":
            await monitor._handle_recovery_event(event)
        elif kind == "health":
            await monitor._handle_health_event(event)
        else:
            await monitor._handle_crash_event(event)


async def _alert_task_tick(monitor: DockerEventMonitor) -> None:
    """One turn of the alert task: the retry pass if it is due, then shutdown."""
    monitor._running = True
    monitor._pending_alerts.put_nowait(None)
    await asyncio.wait_for(monitor._process_alerts(), timeout=5)


async def _retry_pass(monitor: DockerEventMonitor) -> None:
    monitor._last_reconcile = 0.0
    await _alert_task_tick(monitor)


def _count(bot: FakeBot, needle: str) -> int:
    return sum(needle in t for t in bot.texts)


# -- 1. Already unhealthy when the bot connects ---------------------------------


async def test_unhealthy_at_boot_alerts_once_and_auto_heals(tmp_path):
    monitor, bot, _, fake, controller = _monitor(tmp_path, heal=("radarr", "lidarr"))
    fake.put("sonarr", health="unhealthy")
    fake.put("radarr", health="unhealthy", cid="bbb222")
    fake.put("plex", health="healthy", cid="ccc333")
    # Stopped containers keep their last health status; that is not unhealthy.
    fake.put("lidarr", status="exited", health="unhealthy", cid="ddd444")
    monitor.RESYNC_RECONCILE_DELAY_SECONDS = 0.0

    monitor.load_initial_state()
    await _alert_task_tick(monitor)  # due at once: no 30s wait

    unhealthy = [t for t in bot.texts if "UNHEALTHY" in t]
    healed = [t for t in bot.texts if "Auto-restarted" in t]
    assert len(unhealthy) == 1 and "sonarr" in unhealthy[0]
    assert len(healed) == 1 and "radarr" in healed[0]
    controller.restart_if_unhealthy.assert_awaited_once_with("radarr")

    await _retry_pass(monitor)
    await _retry_pass(monitor)
    assert len(bot.texts) == 2
    assert controller.restart_if_unhealthy.await_count == 1


async def test_first_pass_comes_forward_only_when_something_is_unhealthy(tmp_path):
    monitor, _, _, fake, _ = _monitor(tmp_path)
    fake.put("plex", health="healthy")
    before = monitor._last_reconcile
    monitor.load_initial_state()
    assert monitor._last_reconcile == before

    fake.put("sonarr", health="unhealthy", cid="bbb222")
    monitor.load_initial_state()
    wait = monitor.RECONCILE_SECONDS - (time.monotonic() - monitor._last_reconcile)
    assert wait <= monitor.RESYNC_RECONCILE_DELAY_SECONDS


async def test_transition_missed_during_disconnect_alerts_after_reconnect(tmp_path):
    monitor, bot, _, fake, _ = _monitor(tmp_path)
    fake.put("sonarr", health="healthy")
    fake.put("plex", health="healthy", cid="bbb222")
    fake.put("lidarr", health="healthy", cid="ccc333")
    monitor.load_initial_state()

    fake.put("plex", health="unhealthy", cid="bbb222")
    fake.put("lidarr", health="unhealthy", cid="ccc333")
    await _pump(monitor, [_health("plex", "unhealthy", "bbb222"), _health("lidarr", "unhealthy", "ccc333")])
    assert _count(bot, "UNHEALTHY") == 2

    # The stream drops. sonarr goes unhealthy and lidarr recovers, both unseen;
    # plex is still unhealthy.
    fake.put("sonarr", health="unhealthy")
    fake.put("lidarr", health="healthy", cid="ccc333")
    with patch("src.monitors.docker_events.docker.DockerClient", return_value=fake.client):
        monitor._reconnect()
    await _retry_pass(monitor)

    assert _count(bot, "UNHEALTHY") == 3
    assert "sonarr" in bot.texts[-1]
    assert sum("plex" in t for t in bot.texts) == 1  # one alert per episode

    # lidarr's recovery was missed, but its next failure still alerts.
    fake.put("lidarr", health="unhealthy", cid="ccc333")
    await _pump(monitor, [_health("lidarr", "unhealthy", "ccc333")])
    assert sum("lidarr" in t for t in bot.texts) == 2


@pytest.mark.parametrize("pending_via", ["boot", "mute"])
async def test_container_stopped_while_pending_is_not_alerted_or_healed(tmp_path, pending_via):
    """A stopped container keeps its last health status; auto-heal must not start it."""
    monitor, bot, mutes, fake, controller = _monitor(tmp_path, heal=("sonarr",))
    fake.put("sonarr", health="unhealthy")
    if pending_via == "boot":
        monitor.load_initial_state()
    else:
        mutes.add_mute("sonarr", timedelta(hours=1))
        await _pump(monitor, [_health("sonarr", "unhealthy")])

    fake.put("sonarr", status="exited", health="unhealthy")
    await _pump(monitor, [_kill("sonarr"), _die("sonarr", "143"), _event("sonarr", "stop")])
    mutes.remove_mute("sonarr")
    await _retry_pass(monitor)

    assert bot.texts == []
    controller.restart_if_unhealthy.assert_not_awaited()


async def test_same_name_replacement_is_not_alerted_or_healed(tmp_path):
    """/pull recreates sonarr before the pass runs; the new one is fine."""
    monitor, bot, _, fake, controller = _monitor(tmp_path, heal=("sonarr",))
    fake.put("sonarr", health="unhealthy", cid="old111")
    monitor.load_initial_state()

    fake.put("sonarr", status="exited", health="unhealthy", cid="old111")
    await _pump(monitor, [
        _kill("sonarr", cid="old111"), _die("sonarr", "143", cid="old111"),
        _event("sonarr", "stop", cid="old111"),
    ])
    fake.put("sonarr", health="starting", cid="new222")
    await _pump(monitor, [
        _event("sonarr-old-1790000000", "rename", cid="old111", oldName="/sonarr"),
        _event("sonarr", "create", cid="new222"),
        _event("sonarr", "start", cid="new222"),
    ])
    await _retry_pass(monitor)

    assert bot.texts == []
    controller.restart_if_unhealthy.assert_not_awaited()


async def test_muted_unhealthy_at_boot_alerts_once_the_mute_ends(tmp_path):
    monitor, bot, mutes, fake, _ = _monitor(tmp_path)
    mutes.add_mute("sonarr", timedelta(hours=1))
    fake.put("sonarr", health="unhealthy")
    monitor.load_initial_state()

    await _retry_pass(monitor)
    assert bot.texts == []

    mutes.remove_mute("sonarr")
    await _retry_pass(monitor)
    await _retry_pass(monitor)
    assert len(bot.texts) == 1 and "UNHEALTHY" in bot.texts[0]


# -- 1b. The announced set survives a bot restart -----------------------------------


def _saved_ids(path) -> dict[str, str | None]:
    """The file as written: name -> ID of the container that was announced."""
    import json
    data = json.loads(path.read_text())
    assert isinstance(data, dict), data
    return data


def _saved(path) -> list[str]:
    return sorted(_saved_ids(path))


async def test_restart_does_not_reannounce_or_reheal_what_was_already_announced(tmp_path):
    """Every /manage feature toggle restarts the bot. One alert per episode
    has to hold across that, auto-heal's give-up included."""
    import json

    path = tmp_path / "unhealthy_alerted.json"
    path.write_text(json.dumps(["sonarr", "radarr"]))
    monitor, bot, _, fake, controller = _monitor(tmp_path, heal=("radarr",), alerted_path=str(path))
    fake.put("sonarr", health="unhealthy")
    fake.put("radarr", health="unhealthy", cid="bbb222")
    monitor.RESYNC_RECONCILE_DELAY_SECONDS = 0.0

    monitor.load_initial_state()
    await _retry_pass(monitor)
    await _retry_pass(monitor)

    assert bot.texts == []
    controller.restart_if_unhealthy.assert_not_awaited()
    assert sorted(_saved(path)) == ["radarr", "sonarr"]


async def test_unhealthy_at_boot_with_no_saved_set_is_announced_and_saved(tmp_path):
    path = tmp_path / "unhealthy_alerted.json"
    monitor, bot, _, fake, _ = _monitor(tmp_path, alerted_path=str(path))
    fake.put("sonarr", health="unhealthy")
    monitor.RESYNC_RECONCILE_DELAY_SECONDS = 0.0

    monitor.load_initial_state()
    await _alert_task_tick(monitor)

    assert _count(bot, "UNHEALTHY") == 1
    assert _saved(path) == ["sonarr"]

    # The next start reads it back and stays quiet.
    again, bot2, _, fake2, _ = _monitor(tmp_path, alerted_path=str(path))
    fake2.put("sonarr", health="unhealthy")
    again.load_initial_state()
    await _retry_pass(again)
    assert bot2.texts == []


async def test_container_that_recovered_while_the_bot_was_down_leaves_the_file(tmp_path):
    import json

    path = tmp_path / "unhealthy_alerted.json"
    path.write_text(json.dumps(["plex", "sonarr"]))
    monitor, bot, _, fake, _ = _monitor(tmp_path, alerted_path=str(path))
    fake.put("plex", health="healthy")
    fake.put("sonarr", health="unhealthy", cid="bbb222")

    monitor.load_initial_state()
    assert _saved(path) == ["sonarr"]

    # plex's next failure is a new episode and alerts.
    fake.put("plex", health="unhealthy")
    await _pump(monitor, [_health("plex", "unhealthy")])
    assert _count(bot, "UNHEALTHY") == 1 and "plex" in bot.texts[0]
    assert _saved(path) == ["plex", "sonarr"]


async def test_healthy_event_clears_the_saved_entry_so_the_next_failure_alerts(tmp_path):
    path = tmp_path / "unhealthy_alerted.json"
    monitor, bot, _, fake, _ = _monitor(tmp_path, alerted_path=str(path))
    fake.put("sonarr", health="unhealthy")
    await _pump(monitor, [_health("sonarr", "unhealthy")])
    assert _saved(path) == ["sonarr"]

    fake.put("sonarr", health="healthy")
    await _pump(monitor, [_health("sonarr", "healthy")])
    assert _saved(path) == []

    again, bot2, _, fake2, _ = _monitor(tmp_path, alerted_path=str(path))
    fake2.put("sonarr", health="unhealthy")
    again.RESYNC_RECONCILE_DELAY_SECONDS = 0.0
    again.load_initial_state()
    await _alert_task_tick(again)
    assert _count(bot2, "UNHEALTHY") == 1


async def test_unchanged_set_is_not_rewritten(tmp_path):
    path = tmp_path / "unhealthy_alerted.json"
    monitor, _, _, fake, _ = _monitor(tmp_path, alerted_path=str(path))
    fake.put("plex", health="healthy")
    fake.put("sonarr", health="unhealthy", cid="bbb222")
    with patch(
        "src.monitors.docker_events.atomic_write_json",
        side_effect=atomic_write_json,
    ) as write:
        await _pump(monitor, [_health("sonarr", "unhealthy", "bbb222")])
        assert write.call_count == 1
        # Same set: a resync, a repeat event and a healthy plex change nothing.
        monitor.load_initial_state()
        await _pump(monitor, [
            _health("sonarr", "unhealthy", "bbb222"), _health("plex", "healthy"),
        ])
        assert write.call_count == 1
    assert _saved(path) == ["sonarr"]


async def test_container_recreated_while_the_bot_was_down_is_announced(tmp_path):
    """sonarr was announced, then recreated (an Unraid template edit) while the
    bot was down, and the new container is unhealthy too: a new episode."""
    import json

    path = tmp_path / "unhealthy_alerted.json"
    path.write_text(json.dumps({"sonarr": "old111", "radarr": "bbb222"}))
    monitor, bot, _, fake, _ = _monitor(tmp_path, alerted_path=str(path))
    fake.put("sonarr", health="unhealthy", cid="new222")
    fake.put("radarr", health="unhealthy", cid="bbb222")  # the same container: stays quiet
    monitor.RESYNC_RECONCILE_DELAY_SECONDS = 0.0

    monitor.load_initial_state()
    await _alert_task_tick(monitor)

    unhealthy = [t for t in bot.texts if "UNHEALTHY" in t]
    assert len(unhealthy) == 1 and "sonarr" in unhealthy[0]
    assert _saved_ids(path) == {"radarr": "bbb222", "sonarr": "new222"}


async def test_container_recreated_while_the_bot_runs_is_announced(tmp_path):
    """The old sonarr's entry does not silence the replacement's first failure."""
    path = tmp_path / "unhealthy_alerted.json"
    monitor, bot, _, fake, _ = _monitor(tmp_path, alerted_path=str(path))
    fake.put("sonarr", health="unhealthy", cid="old111")
    await _pump(monitor, [_health("sonarr", "unhealthy", "old111")])
    assert _saved_ids(path) == {"sonarr": "old111"}

    fake.put("sonarr", health="unhealthy", cid="new222")
    await _pump(monitor, [
        _event("sonarr", "create", cid="new222"), _event("sonarr", "start", cid="new222"),
        _health("sonarr", "unhealthy", "new222"),
    ])

    assert _count(bot, "UNHEALTHY") == 2
    assert _saved_ids(path) == {"sonarr": "new222"}
    # And the same container repeating its status is still one episode.
    await _pump(monitor, [_health("sonarr", "unhealthy", "new222")])
    assert _count(bot, "UNHEALTHY") == 2


async def test_names_from_the_old_file_stay_quiet_once_and_then_carry_the_id(tmp_path):
    """The 0.23 file holds names only. The upgrade restart must not announce
    (or auto-heal) everything still unhealthy; from then on the ID counts."""
    import json

    path = tmp_path / "unhealthy_alerted.json"
    path.write_text(json.dumps(["sonarr"]))
    monitor, bot, _, fake, _ = _monitor(tmp_path, alerted_path=str(path))
    fake.put("sonarr", health="unhealthy", cid="aaa111")
    monitor.RESYNC_RECONCILE_DELAY_SECONDS = 0.0

    monitor.load_initial_state()
    await _alert_task_tick(monitor)
    assert bot.texts == []
    assert _saved_ids(path) == {"sonarr": "aaa111"}

    # The next start finds a different sonarr: announced.
    again, bot2, _, fake2, _ = _monitor(tmp_path, alerted_path=str(path))
    fake2.put("sonarr", health="unhealthy", cid="ccc333")
    again.RESYNC_RECONCILE_DELAY_SECONDS = 0.0
    again.load_initial_state()
    await _alert_task_tick(again)
    assert _count(bot2, "UNHEALTHY") == 1


class _GatedBot(FakeBot):
    """A Telegram that holds every send until ``gate`` opens."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = asyncio.Event()
        self.waiting = 0

    async def _send(self, **kwargs):
        self.waiting += 1
        await self.gate.wait()
        return await super()._send(**kwargs)


@pytest.mark.parametrize("delivered", [True, False])
async def test_an_alert_still_being_sent_is_not_saved_as_announced(tmp_path, delivered):
    """Another event saves the file while sonarr's alert waits on Telegram.

    A bot restart at that moment must not find sonarr recorded as announced:
    its alert may never land.
    """
    import json

    path = tmp_path / "unhealthy_alerted.json"
    path.write_text(json.dumps({"plex": "bbb222"}))
    monitor, _, _, fake, _ = _monitor(tmp_path, alerted_path=str(path))
    bot = _GatedBot()
    monitor.alert_manager = AlertManager(bot, chat_id=1)  # type: ignore[arg-type]
    fake.put("plex", health="unhealthy", cid="bbb222")
    fake.put("sonarr", health="unhealthy", cid="aaa111")
    monitor.load_initial_state()

    sending = asyncio.create_task(monitor._handle_health_event(_health("sonarr", "unhealthy")))
    for _ in range(100):
        await asyncio.sleep(0)
        if bot.waiting:
            break
    assert bot.waiting == 1

    # plex recovers meanwhile; its healthy event rewrites the file.
    fake.put("plex", health="healthy", cid="bbb222")
    await _pump(monitor, [_health("plex", "healthy", "bbb222")])
    assert _saved_ids(path) == {}

    bot.down = not delivered
    bot.gate.set()
    await asyncio.wait_for(sending, timeout=30)

    if delivered:
        assert _saved_ids(path) == {"sonarr": "aaa111"}
    else:
        assert _saved_ids(path) == {}
        assert "sonarr" in monitor._unhealthy_pending


async def test_unreadable_saved_set_is_quarantined_and_boot_announces(tmp_path):
    path = tmp_path / "unhealthy_alerted.json"
    path.write_text("{not json")
    monitor, bot, _, fake, _ = _monitor(tmp_path, alerted_path=str(path))
    fake.put("sonarr", health="unhealthy")
    monitor.RESYNC_RECONCILE_DELAY_SECONDS = 0.0

    monitor.load_initial_state()
    await _alert_task_tick(monitor)

    assert _count(bot, "UNHEALTHY") == 1
    assert list(tmp_path.glob("unhealthy_alerted.json.corrupt-*"))


# -- 2. A stop or OOM mark explains one die only -----------------------------------


@pytest.mark.parametrize("stop_sequence", [
    # /restart: docker emits stop after the die, then start and restart.
    [_kill("sonarr"), _die("sonarr", "143"), _event("sonarr", "stop"),
     _event("sonarr", "start"), _event("sonarr", "restart")],
    # /pull: the original stops and is renamed aside, the replacement starts.
    [_kill("sonarr"), _die("sonarr", "143"), _event("sonarr", "stop"),
     _event("sonarr-old-1790000000", "rename", oldName="/sonarr"),
     _event("sonarr", "create", cid="new222"), _event("sonarr", "start", cid="new222")],
], ids=["restart", "pull"])
async def test_crash_soon_after_a_restart_alerts(tmp_path, stop_sequence):
    monitor, bot, _, fake, _ = _monitor(tmp_path)
    fake.put("sonarr")

    await _pump(monitor, stop_sequence)
    assert bot.texts == []  # the stop itself is not a crash

    await _pump(monitor, [_die("sonarr", "1", cid="new222")])
    assert len(bot.texts) == 1
    assert "CRASHED" in bot.texts[0].upper() and "OOM" not in bot.texts[0]


async def test_stop_after_an_oom_is_not_reported_as_oom(tmp_path):
    monitor, bot, _, fake, _ = _monitor(tmp_path)
    monitor.rate_limiter = None  # a cooldown would hide the wrong alert, not prevent it
    fake.put("sonarr")

    await _pump(monitor, [_event("sonarr", "oom"), _die("sonarr", "137")])
    assert len(bot.texts) == 1 and "OOM killed" in bot.texts[0]

    await _pump(monitor, [_event("sonarr", "start")])
    assert len(bot.texts) == 2 and "recovered" in bot.texts[1]

    # docker stop that timed out: SIGTERM, SIGKILL, die 137, stop.
    await _pump(monitor, [
        _kill("sonarr"), _kill("sonarr", signal="9"), _die("sonarr", "137"),
        _event("sonarr", "stop"),
    ])
    assert len(bot.texts) == 2
    assert _count(bot, "OOM") == 1
    assert monitor.crash_tracker.get_crash_count("sonarr") == 1  # the stop is not a crash


async def test_marks_are_dropped_when_a_container_is_removed(tmp_path):
    monitor, _, _, fake, _ = _monitor(tmp_path)
    fake.put("sonarr")
    await _pump(monitor, [
        _kill("sonarr"), _die("sonarr", "143"), _event("sonarr", "stop"),
        _event("sonarr", "destroy"),
    ])
    assert monitor._stopped_at == {} and monitor._oom_at == {}


# -- 3. Recovery alerts follow mutes and delivery ----------------------------------


async def test_muted_crash_then_start_sends_no_recovery(tmp_path):
    monitor, bot, mutes, fake, _ = _monitor(tmp_path)
    fake.put("sonarr")
    mutes.add_mute("sonarr", timedelta(hours=1))

    await _pump(monitor, [_die("sonarr", "1"), _event("sonarr", "start")])
    mutes.remove_mute("sonarr")
    await _retry_pass(monitor)

    assert bot.texts == []


async def test_failed_recovery_send_is_not_recorded_and_is_resent_once(tmp_path):
    monitor, bot, _, fake, _ = _monitor(tmp_path)
    fake.put("sonarr")
    await _pump(monitor, [_die("sonarr", "1")])
    assert len(bot.texts) == 1

    bot.down = True
    await _pump(monitor, [_event("sonarr", "start")])
    assert monitor.crash_tracker.should_send_recovery("sonarr")  # no cooldown started

    bot.down = False
    await _retry_pass(monitor)
    await _retry_pass(monitor)
    assert len(bot.texts) == 2 and "recovered" in bot.texts[1]


async def test_recovery_waits_behind_its_undelivered_crash_alert(tmp_path):
    monitor, bot, _, fake, _ = _monitor(tmp_path)
    fake.put("sonarr")
    bot.down = True
    await _pump(monitor, [_die("sonarr", "1")])

    bot.down = False
    await _pump(monitor, [_event("sonarr", "start")])
    assert bot.texts == []  # "recovered" alone, then "crashed", reads as down

    await _retry_pass(monitor)
    assert len(bot.texts) == 2
    assert "CRASHED" in bot.texts[0].upper() and "recovered" in bot.texts[1]


async def test_held_recovery_is_dropped_when_the_container_crashes_again(tmp_path):
    monitor, bot, _, fake, _ = _monitor(tmp_path)
    fake.put("sonarr")
    await _pump(monitor, [_die("sonarr", "1")])

    bot.down = True
    await _pump(monitor, [_event("sonarr", "start")])  # recovery held
    await _pump(monitor, [_die("sonarr", "1"), _event("sonarr", "start")])  # looping now

    bot.down = False
    await _retry_pass(monitor)
    assert len(bot.texts) == 1 and "recovered" not in bot.texts[0]


async def test_held_recovery_is_dropped_once_the_container_is_down(tmp_path):
    monitor, bot, _, fake, _ = _monitor(tmp_path)
    fake.put("sonarr")
    await _pump(monitor, [_die("sonarr", "1")])
    bot.down = True
    await _pump(monitor, [_event("sonarr", "start")])

    fake.put("sonarr", status="exited")
    await _pump(monitor, [_kill("sonarr"), _die("sonarr", "143"), _event("sonarr", "stop")])
    bot.down = False
    await _retry_pass(monitor)
    assert len(bot.texts) == 1


# -- 4. Auto-heal notices count in the retry budget --------------------------------


async def test_auto_heal_notice_lost_to_outage_is_resent_once(tmp_path):
    monitor, bot, _, fake, controller = _monitor(tmp_path, heal=("sonarr",))
    fake.put("sonarr", health="unhealthy")
    bot.down = True

    await _pump(monitor, [_health("sonarr", "unhealthy")])
    controller.restart_if_unhealthy.assert_awaited_once_with("sonarr")
    assert bot.texts == []

    bot.down = False
    await _retry_pass(monitor)
    await _retry_pass(monitor)
    assert len(bot.texts) == 1 and "Auto-restarted" in bot.texts[0]


async def test_outage_pass_heals_everything_for_one_failed_send(tmp_path):
    monitor, bot, _, fake, controller = _monitor(tmp_path, heal=("radarr", "lidarr"))
    fake.put("sonarr", health="unhealthy")
    fake.put("radarr", health="unhealthy", cid="bbb222")
    fake.put("lidarr", health="unhealthy", cid="ccc333")
    monitor.load_initial_state()
    bot.down = True

    await _retry_pass(monitor)
    assert bot.send_message.await_count == 1  # one failed send for the whole pass
    assert sorted(c.args[0] for c in controller.restart_if_unhealthy.await_args_list) == ["lidarr", "radarr"]

    bot.down = False
    await _retry_pass(monitor)
    await _retry_pass(monitor)
    assert _count(bot, "UNHEALTHY") == 1 and _count(bot, "Auto-restarted") == 2
    assert len(bot.texts) == 3
    assert controller.restart_if_unhealthy.await_count == 2


async def _queue_then_dispatch(monitor, events, between) -> None:
    """Events go through the stream thread; ``between`` runs before the alert task gets them.

    That gap is real: the alert task handles one event at a time, and a
    Telegram retry ladder ahead of this one can hold it for seconds.
    """
    monitor._client.events.return_value = iter(events)
    monitor._running = True
    monitor._loop = asyncio.get_running_loop()
    await asyncio.to_thread(monitor._event_loop)
    await asyncio.sleep(0)
    between()
    while not monitor._pending_alerts.empty():
        event = monitor._pending_alerts.get_nowait()
        if event and event.get("_alert_type") == "health":
            await monitor._handle_health_event(event)


async def test_auto_heal_does_not_start_a_container_stopped_after_its_health_event(tmp_path):
    """The user stops sonarr while its unhealthy event waits; auto-heal must not start it."""
    monitor, bot, _, fake, controller = _monitor(tmp_path, heal=("sonarr",))
    fake.put("sonarr", health="unhealthy")
    original = fake.by_name["sonarr"]

    def user_stops_it() -> None:
        original.status = "exited"
        original.attrs["State"].update(Status="exited", Running=False)

    await _queue_then_dispatch(monitor, [_health("sonarr", "unhealthy")], user_stops_it)

    controller.restart_if_unhealthy.assert_awaited_once_with("sonarr")
    original.restart.assert_not_called()
    assert bot.texts == []
    healer = monitor._auto_healer
    assert healer is not None and healer._prune_and_count("sonarr", time.monotonic()) == 0
    assert not healer.notice_held("sonarr")
    assert "sonarr" not in monitor._unhealthy_pending
    assert "sonarr" not in monitor._unhealthy_alerted

    await _retry_pass(monitor)
    original.restart.assert_not_called()
    assert bot.texts == []


async def test_auto_heal_does_not_restart_a_container_healthy_again_by_then(tmp_path):
    monitor, bot, _, fake, controller = _monitor(tmp_path, heal=("sonarr",))
    fake.put("sonarr", health="unhealthy")
    original = fake.by_name["sonarr"]

    def it_recovers() -> None:
        original.attrs["State"]["Health"]["Status"] = "healthy"

    await _queue_then_dispatch(monitor, [_health("sonarr", "unhealthy")], it_recovers)

    original.restart.assert_not_called()
    assert bot.texts == []


async def test_auto_heal_leaves_a_same_name_replacement_without_a_healthcheck(tmp_path):
    """sonarr is recreated (/pull, a template edit) while its unhealthy event waits.

    The new container has no healthcheck, so no health status at all. The old
    event is about its predecessor and is no reason to restart it.
    """
    monitor, bot, _, fake, controller = _monitor(tmp_path, heal=("sonarr",))
    fake.put("sonarr", health="unhealthy", cid="old111")

    def recreated_without_healthcheck() -> None:
        fake.put("sonarr", health=None, cid="new222")

    await _queue_then_dispatch(
        monitor, [_health("sonarr", "unhealthy", cid="old111")], recreated_without_healthcheck,
    )

    controller.restart_if_unhealthy.assert_awaited_once_with("sonarr")
    fake.by_name["sonarr"].restart.assert_not_called()
    assert bot.texts == []
    healer = monitor._auto_healer
    assert healer is not None and healer._prune_and_count("sonarr", time.monotonic()) == 0
    assert "sonarr" not in monitor._unhealthy_alerted
    assert await healer.heal("sonarr") == "skipped"


async def test_auto_heal_still_restarts_a_container_that_stays_unhealthy(tmp_path):
    monitor, bot, _, fake, controller = _monitor(tmp_path, heal=("sonarr",))
    fake.put("sonarr", health="unhealthy")
    original = fake.by_name["sonarr"]

    await _queue_then_dispatch(monitor, [_health("sonarr", "unhealthy")], lambda: None)

    original.restart.assert_called_once()
    assert _count(bot, "Auto-restarted") == 1
    healer = monitor._auto_healer
    assert healer is not None and healer._prune_and_count("sonarr", time.monotonic()) == 1


async def test_held_auto_heal_notice_is_dropped_when_muted(tmp_path):
    monitor, bot, mutes, fake, _ = _monitor(tmp_path, heal=("sonarr",))
    fake.put("sonarr", health="unhealthy")
    bot.down = True
    await _pump(monitor, [_health("sonarr", "unhealthy")])

    mutes.add_mute("sonarr", timedelta(hours=1))
    bot.down = False
    await _retry_pass(monitor)
    mutes.remove_mute("sonarr")
    await _retry_pass(monitor)
    assert bot.texts == []
