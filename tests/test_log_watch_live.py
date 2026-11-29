"""Live log-watching list, the new-container prompt, and recovery after a muted crash.

Streams are faked as real follow streams behave: iteration blocks until the
socket is closed, so a removed container whose stream is never closed keeps
its thread forever. Docker events go through ``_event_loop`` in the shape
dockerd sends them.
"""

import asyncio
import queue
import threading
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import docker
import yaml
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from src.alerts.manager import AlertManager, ChatIdStore
from src.alerts.mute_manager import MuteManager
from src.alerts.rate_limiter import RateLimiter
from src.bot.manage_command import (
    ContainerSelectionState,
    feat_logs_open_callback,
    feat_logs_save_callback,
    feat_logs_toggle_callback,
    log_watch_add_callback,
    log_watch_skip_callback,
)
from src.config import _read_log_watching, _Section
from src.models import ContainerInfo
from src.monitors.docker_events import DockerEventMonitor
from src.monitors.log_watcher import LogWatcher
from src.services.log_watch_control import LogWatchControl, NewContainerPrompter
from src.state import ContainerStateManager


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FollowStream:
    """A `docker logs -f` stream: blocks for lines until closed."""

    def __init__(self) -> None:
        self.lines: queue.Queue[bytes] = queue.Queue()
        self.closed = threading.Event()
        self.finished = threading.Event()  # the reading thread left the loop

    def __iter__(self) -> "FollowStream":
        return self

    def __next__(self) -> bytes:
        while not self.closed.is_set():
            try:
                return self.lines.get(timeout=0.02)
            except queue.Empty:
                continue
        self.finished.set()
        raise StopIteration

    def close(self) -> None:
        self.closed.set()


class FakeDocker:
    """containers.get(name).logs(...) hands out one FollowStream per open."""

    def __init__(self) -> None:
        self.streams: dict[str, list[FollowStream]] = {}
        self.containers = MagicMock()
        self.containers.get.side_effect = self._get

    def _get(self, name: str) -> Any:
        container = MagicMock()

        def logs(**_: Any) -> FollowStream:
            stream = FollowStream()
            self.streams.setdefault(name, []).append(stream)
            return stream

        container.logs.side_effect = logs
        return container

    def latest(self, name: str) -> FollowStream:
        return self.streams[name][-1]


async def _until(predicate: Any, timeout: float = 3.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.01)


async def _started_watcher(names: list[str], on_error: Any = None) -> tuple[LogWatcher, FakeDocker, asyncio.Task]:
    fake = FakeDocker()
    watcher = LogWatcher(containers=names, error_patterns=["error"], ignore_patterns=[], on_error=on_error)
    watcher._client = fake  # type: ignore[assignment]
    task = asyncio.create_task(watcher.start())
    await _until(lambda: all(n in fake.streams for n in names))
    return watcher, fake, task


async def _shutdown(watcher: LogWatcher, task: asyncio.Task) -> None:
    watcher.stop()
    await asyncio.wait_for(task, timeout=3)


def _callback(data: str, message: Any = None) -> Any:
    cb = MagicMock(spec=CallbackQuery)
    cb.data = data
    cb.answer = AsyncMock()
    cb.message = message
    cb.from_user = SimpleNamespace(id=1)
    return cb


def _message() -> Any:
    msg = MagicMock(spec=Message)
    msg.edit_text = AsyncMock()
    msg.edit_reply_markup = AsyncMock()
    return msg


def _state(*names: str) -> ContainerStateManager:
    state = ContainerStateManager()
    for n in names:
        state.update(ContainerInfo(n, "running", None, "img:latest", None))
    return state


def _config_file(tmp_path: Any, containers: list[str]) -> str:
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({
        "log_watching": {
            "containers": containers,
            "error_patterns": ["error", "panic"],
            "cooldown_seconds": 600,
        },
        "auto_heal": {"containers": ["plex"]},
    }))
    return str(path)


# ---------------------------------------------------------------------------
# Item 1: LogWatcher.set_containers
# ---------------------------------------------------------------------------


async def test_added_container_streams_and_removed_one_closes_its_thread():
    on_error = AsyncMock()
    watcher, fake, task = await _started_watcher(["plex"], on_error)
    plex_stream = fake.latest("plex")
    try:
        watcher.set_containers(["plex", "jellyfin"])
        await _until(lambda: "jellyfin" in fake.streams)
        fake.latest("jellyfin").lines.put(b"ERROR: transcoder died\n")
        await _until(lambda: on_error.await_count == 1)
        assert on_error.await_args.args == ("jellyfin", "ERROR: transcoder died")

        watcher.set_containers(["jellyfin"])
        # The blocked reader only wakes when its socket closes.
        await _until(plex_stream.finished.is_set)
        assert plex_stream.closed.is_set()
        assert "plex" not in watcher._tasks
        assert plex_stream not in watcher._streams
        assert "plex" not in watcher._streams_by_name

        # Nothing follows plex any more: no reopen, no alerts from it.
        plex_stream.lines.put(b"ERROR: should not be read\n")
        await asyncio.sleep(0.2)
        assert len(fake.streams["plex"]) == 1
        assert on_error.await_count == 1
        assert watcher.containers == ["jellyfin"]
    finally:
        await _shutdown(watcher, task)


async def test_readded_container_gets_a_fresh_stream():
    watcher, fake, task = await _started_watcher(["plex"])
    try:
        watcher.set_containers([])
        await _until(fake.latest("plex").finished.is_set)
        watcher.set_containers(["plex"])
        await _until(lambda: len(fake.streams["plex"]) == 2)
        assert not fake.latest("plex").closed.is_set()
    finally:
        await _shutdown(watcher, task)


async def test_container_removed_while_its_stream_is_opening_is_not_kept():
    """A stream that opens after its container was removed would never be closed."""
    release = threading.Event()
    opened: list[FollowStream] = []
    fake = FakeDocker()
    container = MagicMock()

    def slow_logs(**_: Any) -> FollowStream:
        release.wait(3)
        stream = FollowStream()
        opened.append(stream)
        return stream

    container.logs.side_effect = slow_logs
    fake.containers.get.side_effect = lambda name: container
    watcher = LogWatcher(containers=["sonarr"], error_patterns=["error"], ignore_patterns=[])
    watcher._client = fake  # type: ignore[assignment]
    task = asyncio.create_task(watcher.start())
    try:
        await _until(lambda: container.logs.called)
        watcher.set_containers([])
        release.set()
        await _until(lambda: bool(opened) and opened[0].closed.is_set())
        assert not watcher._streams
        assert not watcher._streams_by_name
    finally:
        release.set()
        await _shutdown(watcher, task)


async def test_pool_grows_so_every_added_container_streams():
    """Each open stream holds a pool thread. A fixed pool of 4 left the fifth
    and later containers queued behind it, silently unwatched."""
    watcher, fake, task = await _started_watcher(["a"])
    names = [f"c{i}" for i in range(9)]
    try:
        watcher.set_containers(["a", *names])
        await _until(lambda: all(n in fake.streams for n in names))
    finally:
        await _shutdown(watcher, task)


async def test_list_edited_before_docker_answers_is_what_start_follows():
    watcher = LogWatcher(containers=["plex"], error_patterns=["error"], ignore_patterns=[])
    watcher.set_containers(["jellyfin"])
    assert watcher._tasks == {}
    fake = FakeDocker()
    watcher._client = fake  # type: ignore[assignment]
    task = asyncio.create_task(watcher.start())
    try:
        await _until(lambda: "jellyfin" in fake.streams)
        assert "plex" not in fake.streams
    finally:
        await _shutdown(watcher, task)


async def test_start_keeps_running_with_an_empty_list():
    """start() used to return once it had no streams, so a list emptied at
    boot could never be filled again without a restart."""
    fake = FakeDocker()
    watcher = LogWatcher(containers=[], error_patterns=["error"], ignore_patterns=[])
    watcher._client = fake  # type: ignore[assignment]
    task = asyncio.create_task(watcher.start())
    try:
        await asyncio.sleep(0.05)
        assert not task.done()
        watcher.set_containers(["plex"])
        await _until(lambda: "plex" in fake.streams)
    finally:
        await _shutdown(watcher, task)


# ---------------------------------------------------------------------------
# Item 1: LogWatchControl and the Features picker
# ---------------------------------------------------------------------------


def test_control_persists_the_list_and_keeps_the_rest_of_the_section(tmp_path):
    path = _config_file(tmp_path, ["plex"])
    watcher = LogWatcher(containers=["plex"], error_patterns=["error"], ignore_patterns=[])
    config = {"containers": watcher.containers, "error_patterns": ["error"]}
    control = LogWatchControl(watcher, config, path)

    assert control.set_containers(["plex", "jellyfin", "bad name!"]) is True

    data = yaml.safe_load(open(path))
    assert data["log_watching"] == {
        "containers": ["plex", "jellyfin"],
        "error_patterns": ["error", "panic"],
        "cooldown_seconds": 600,
    }
    assert data["auto_heal"] == {"containers": ["plex"]}
    assert config["containers"] == ["plex", "jellyfin"]
    assert watcher.containers == ["plex", "jellyfin"]


def test_live_edit_is_what_a_later_setup_starts_from(tmp_path):
    """/setup reads the watched list back from config.yaml before merging, so
    a container added from Features stays watched after the wizard reruns."""
    from src.bot.setup_wizard import SetupWizard

    path = _config_file(tmp_path, ["plex"])
    watcher = LogWatcher(containers=["plex"], error_patterns=["error"], ignore_patterns=[])
    LogWatchControl(watcher, {}, path).set_containers(["plex", "jellyfin"])

    categories = SetupWizard(path, docker_client=None)._read_existing_categories()
    assert categories is not None
    assert "watched" in categories["jellyfin"]


def test_failed_save_still_applies_live_and_says_so(tmp_path):
    path = tmp_path / "config.yaml"
    path.mkdir()  # a directory where the file should be: every write fails
    path_str = str(path)
    (path / "placeholder").write_text("")
    watcher = LogWatcher(containers=["plex"], error_patterns=["error"], ignore_patterns=[])
    control = LogWatchControl(watcher, {}, path_str)
    assert control.set_containers(["plex", "jellyfin"]) is False
    assert watcher.containers == ["plex", "jellyfin"]


def test_new_container_prompt_flag_reads_through_section():
    assert _read_log_watching(_Section({}, "log_watching"))["new_container_prompt"] is True
    off = _read_log_watching(_Section({"new_container_prompt": "no"}, "log_watching"))
    assert off["new_container_prompt"] is False


async def test_picker_toggle_and_save_apply_live_and_persist(tmp_path):
    path = _config_file(tmp_path, ["plex"])
    watcher, fake, task = await _started_watcher(["plex"])
    control = LogWatchControl(watcher, {"containers": ["plex"]}, path)
    state = _state("plex", "jellyfin", "binhex-qbittorrentvpn-wireguard-media-stack-primary-0001-xyz")
    selection = ContainerSelectionState()
    plex_stream = fake.latest("plex")
    try:
        msg = _message()
        await feat_logs_open_callback(state, control, selection)(_callback("feat:logs", msg))
        keyboard: InlineKeyboardMarkup = msg.edit_text.call_args.kwargs["reply_markup"]
        data = {b.callback_data for row in keyboard.inline_keyboard for b in row}
        assert "lw_tog:jellyfin" in data and "lw_save" in data
        long_button = next(d for d in data if d and d.startswith("lw_tog:binhex"))
        assert len(long_button.encode()) <= 64

        toggle = feat_logs_toggle_callback(state, control, selection)
        await toggle(_callback("lw_tog:plex", _message()))
        await toggle(_callback("lw_tog:jellyfin", _message()))
        await toggle(_callback(long_button, _message()))
        assert selection.get(1) == {"jellyfin", "binhex-qbittorrentvpn-wireguard-media-stack-primary-0001-xyz"}

        save_msg = _message()
        save_cb = _callback("lw_save", save_msg)
        await feat_logs_save_callback(control, selection)(save_cb)

        assert "on for 2 container(s)" in save_cb.answer.call_args.args[0]
        await _until(lambda: "jellyfin" in fake.streams)
        await _until(plex_stream.finished.is_set)
        assert set(yaml.safe_load(open(path))["log_watching"]["containers"]) == {
            "jellyfin", "binhex-qbittorrentvpn-wireguard-media-stack-primary-0001-xyz",
        }
        # Back on the Features panel, showing the new count.
        assert "Log watching" in save_msg.edit_text.call_args.args[0]
    finally:
        await _shutdown(watcher, task)


async def test_stale_save_after_a_restart_does_not_clear_the_list(tmp_path):
    """A Save tapped on a picker from before a restart has no selection; saving
    it would have emptied the watch list."""
    path = _config_file(tmp_path, ["plex", "sonarr"])
    watcher = LogWatcher(containers=["plex", "sonarr"], error_patterns=["error"], ignore_patterns=[])
    control = LogWatchControl(watcher, {}, path)
    cb = _callback("lw_save", _message())
    await feat_logs_save_callback(control, ContainerSelectionState())(cb)
    assert "expired" in cb.answer.call_args.args[0]
    assert watcher.containers == ["plex", "sonarr"]
    assert yaml.safe_load(open(path))["log_watching"]["containers"] == ["plex", "sonarr"]


async def test_stale_toggle_starts_from_the_saved_list(tmp_path):
    watcher = LogWatcher(containers=["plex", "sonarr"], error_patterns=["error"], ignore_patterns=[])
    control = LogWatchControl(watcher, {}, _config_file(tmp_path, ["plex", "sonarr"]))
    selection = ContainerSelectionState()
    state = _state("plex", "sonarr", "jellyfin")
    await feat_logs_toggle_callback(state, control, selection)(_callback("lw_tog:jellyfin", _message()))
    assert selection.get(1) == {"plex", "sonarr", "jellyfin"}


async def test_picker_lists_watched_names_with_no_container_so_they_can_go():
    watcher = LogWatcher(containers=["radarr"], error_patterns=["error"], ignore_patterns=[])
    control = LogWatchControl(watcher, {}, None)
    msg = _message()
    await feat_logs_open_callback(_state("plex"), control, ContainerSelectionState())(_callback("feat:logs", msg))
    labels = [b.text for row in msg.edit_text.call_args.kwargs["reply_markup"].inline_keyboard for b in row]
    assert "✅ radarr (not found)" in labels
    assert "❌ plex" in labels


# ---------------------------------------------------------------------------
# Item 2: the new-container prompt, through the real event loop
# ---------------------------------------------------------------------------


def _event(action: str, name: str, **attrs: str) -> dict:
    """What dockerd sends for a container event."""
    return {
        "status": action,
        "id": "c0ffee",
        "from": "lscr.io/linuxserver/jellyfin:latest",
        "Type": "container",
        "Action": action,
        "Actor": {"ID": "c0ffee", "Attributes": {
            "image": "lscr.io/linuxserver/jellyfin:latest", "name": name, **attrs,
        }},
        "scope": "local",
        "time": 1790000000,
        "timeNano": 1790000000000000000,
    }


class FakeBot:
    def __init__(self) -> None:
        self.down = False
        self.sent: list[dict] = []
        self.send_message = AsyncMock(side_effect=self._send)

    async def _send(self, **kwargs: Any) -> Any:
        if self.down:
            raise RuntimeError("telegram unreachable")
        self.sent.append(kwargs)
        return MagicMock()

    def prompts(self) -> list[str]:
        return [m["text"] for m in self.sent if "Watch its logs?" in m["text"]]


def _inspected(name: str, auto_remove: bool = False) -> MagicMock:
    c = MagicMock()
    c.name = name
    c.status = "running"
    c.image.tags = ["img:latest"]
    c.attrs = {"State": {"StartedAt": "0001-01-01"}, "HostConfig": {"AutoRemove": auto_remove}}
    return c


class World:
    def __init__(self, tmp_path: Any, snapshot: list[str], watched: list[str] | None = None,
                 protected: list[str] | None = None, enabled: bool = True) -> None:
        self.bot = FakeBot()
        self.store = ChatIdStore()
        self.store.set_chat_id(1)
        self.state = ContainerStateManager()
        self.mutes = MuteManager(json_path=str(tmp_path / "mutes.json"))
        self.monitor = DockerEventMonitor(
            state_manager=self.state,
            alert_manager=AlertManager(self.bot, chat_id=1),
            mute_manager=self.mutes,
            rate_limiter=RateLimiter(),
        )
        self.auto_remove: set[str] = set()
        self.gone: set[str] = set()
        client = MagicMock()

        def get(name: str) -> MagicMock:
            if name in self.gone:
                raise docker.errors.NotFound("gone")
            return _inspected(name, name in self.auto_remove)

        client.containers.get.side_effect = get
        client.containers.list.return_value = [_inspected(n) for n in snapshot]
        self.monitor._client = client
        self.monitor.load_initial_state()  # the bot's own startup snapshot
        self.watcher = LogWatcher(containers=list(watched or []), error_patterns=["error"], ignore_patterns=[])
        self.control = LogWatchControl(self.watcher, {}, _config_file(tmp_path, list(watched or [])))
        self.dismissed_path = str(tmp_path / "log_watch_dismissed.json")
        self.prompter = self.make_prompter(protected or [], enabled)
        self.monitor.set_new_container_hook(self.prompter.on_new_container)
        self.monitor.reconcile_hooks.append(self.prompter.retry_pending)

    def make_prompter(self, protected: list[str], enabled: bool = True) -> NewContainerPrompter:
        return NewContainerPrompter(
            self.control, self.bot, self.store,
            enabled=enabled,
            protected_containers=protected,
            known_names=self.state.get_all_names(),
            docker_client=self.monitor._client,
            dismissed_path=self.dismissed_path,
        )

    async def feed(self, *events: dict) -> None:
        """Run events through _event_loop, then dispatch what it queued."""
        self.monitor._running = True
        self.monitor._loop = asyncio.get_running_loop()
        self.monitor._client.events.return_value = iter(events)
        await asyncio.to_thread(self.monitor._event_loop)
        await asyncio.sleep(0)
        while not self.monitor._pending_alerts.empty():
            item = self.monitor._pending_alerts.get_nowait()
            if item is not None:
                await self.monitor._dispatch_alert(item)


async def test_container_installed_while_running_is_asked_about_once(tmp_path):
    world = World(tmp_path, snapshot=["plex"])

    # Unraid installs a template: create then start.
    await world.feed(_event("create", "jellyfin"), _event("start", "jellyfin"))

    prompts = world.bot.prompts()
    assert len(prompts) == 1 and "jellyfin" in prompts[0]
    keyboard = world.bot.sent[-1]["reply_markup"]
    data = [b.callback_data for row in keyboard.inline_keyboard for b in row]
    assert data == ["lw_add:jellyfin", "lw_skip:jellyfin"]

    # Restarted later: still not new.
    await world.feed(_event("die", "jellyfin", exitCode="0"), _event("start", "jellyfin"))
    assert len(world.bot.prompts()) == 1


async def test_start_alone_of_a_new_container_asks(tmp_path):
    world = World(tmp_path, snapshot=["plex"])
    await world.feed(_event("start", "jellyfin"))
    assert len(world.bot.prompts()) == 1


async def test_startup_snapshot_and_recreated_names_never_ask(tmp_path):
    world = World(tmp_path, snapshot=["plex", "sonarr", "radarr"])

    # Containers already there at boot restarting.
    await world.feed(_event("start", "plex"), _event("start", "sonarr"))
    # An Unraid template update / pull: same name, new container.
    await world.feed(
        _event("kill", "radarr", signal="15"), _event("die", "radarr", exitCode="0"),
        _event("destroy", "radarr"), _event("create", "radarr"), _event("start", "radarr"),
    )
    assert world.bot.prompts() == []


async def test_name_removed_from_state_by_a_reconnect_still_does_not_ask(tmp_path):
    """A Docker reconnect drops vanished names from the state; the prompter
    remembers the startup snapshot itself."""
    world = World(tmp_path, snapshot=["plex"])
    world.state.remove("plex")
    await world.feed(_event("create", "plex"))
    assert world.bot.prompts() == []


async def test_docker_down_at_boot_snapshot_taken_later_does_not_ask(tmp_path):
    """Docker answered only after the prompter was built, so it knows no names;
    the snapshot the reconnect loads into the state must still count."""
    world = World(tmp_path, snapshot=[])
    late = ["plex", "sonarr"]
    world.monitor._client.containers.list.return_value = [_inspected(n) for n in late]
    world.monitor.load_initial_state()
    await world.feed(_event("start", "plex"), _event("create", "sonarr"))
    assert world.bot.prompts() == []


async def test_watched_and_dismissed_names_do_not_ask(tmp_path):
    world = World(tmp_path, snapshot=[], watched=["jellyfin"])
    world.prompter.dismiss("tdarr")
    await world.feed(_event("create", "jellyfin"), _event("create", "tdarr"))
    assert world.bot.prompts() == []


async def test_a_new_protected_container_is_asked_about(tmp_path):
    """Protected means the bot never controls it. Reading its logs controls
    nothing, and the Features picker offers it, so the prompt asks too."""
    world = World(tmp_path, snapshot=[], protected=["vaultwarden"])
    await world.feed(_event("create", "vaultwarden"))
    assert len(world.bot.prompts()) == 1


async def test_the_prompt_never_rings(tmp_path):
    """A compose stack of twelve gave twelve ringing questions. It is a
    question, not a problem, so it lands silently even outside quiet hours."""
    world = World(tmp_path, snapshot=[])
    await world.feed(*[_event("create", f"stack-{i}") for i in range(3)])
    prompts = [m for m in world.bot.sent if "Watch its logs?" in m["text"]]
    assert len(prompts) == 3
    assert all(m["disable_notification"] is True for m in prompts)


async def test_the_prompt_bolds_a_name_with_underscores_without_escapes_inside(tmp_path):
    """Markdown V1 allows no escapes inside an entity: *home\\_assistant* fails."""
    world = World(tmp_path, snapshot=[])
    await world.feed(_event("create", "home_assistant"))
    assert "*home*\\_*assistant*" in world.bot.prompts()[0]


async def test_dismissal_survives_a_restart(tmp_path):
    world = World(tmp_path, snapshot=[])
    await world.feed(_event("create", "tdarr"))
    cb = _callback("lw_skip:tdarr", _message())
    await log_watch_skip_callback(world.prompter, world.state)(cb)

    # A new process: nothing in memory, the file says "Not now".
    reborn = world.make_prompter([])
    assert reborn.is_dismissed("tdarr")
    assert await reborn.on_new_container("tdarr") is True
    assert len(world.bot.prompts()) == 1


async def test_dismissals_are_bounded(tmp_path, monkeypatch):
    import src.services.log_watch_control as lwc

    monkeypatch.setattr(lwc, "NEW_CONTAINER_DISMISSED_MAX", 3)
    world = World(tmp_path, snapshot=[])
    for name in ("a1", "a2", "a3", "a4"):
        world.prompter.dismiss(name)
    import json
    assert json.load(open(world.dismissed_path)) == ["a2", "a3", "a4"]


async def test_failed_prompt_is_not_recorded_and_is_retried_on_reconcile(tmp_path):
    world = World(tmp_path, snapshot=[])
    world.bot.down = True
    await world.feed(_event("create", "jellyfin"))
    assert world.bot.prompts() == []
    assert world.prompter.pending == ["jellyfin"]
    assert "jellyfin" not in world.prompter._asked

    # Still down: the retry pass fails and keeps it.
    assert await world.prompter.retry_pending() is False
    assert world.prompter.pending == ["jellyfin"]

    world.bot.down = False
    assert await world.prompter.retry_pending() is True
    assert len(world.bot.prompts()) == 1
    assert world.prompter.pending == []
    # The next pass sends nothing more.
    assert await world.prompter.retry_pending() is True
    assert len(world.bot.prompts()) == 1


async def test_pending_prompts_are_bounded_and_dropped_when_no_longer_wanted(tmp_path, monkeypatch):
    import src.services.log_watch_control as lwc

    monkeypatch.setattr(lwc, "NEW_CONTAINER_PENDING_MAX", 2)
    world = World(tmp_path, snapshot=[])
    world.bot.down = True
    await world.feed(_event("create", "a"), _event("create", "b"), _event("create", "c"))
    assert world.prompter.pending == ["b", "c"]

    # Added from Features meanwhile: no longer a question.
    world.control.set_containers(["b"])
    world.bot.down = False
    assert await world.prompter.retry_pending() is True
    assert [t for t in world.bot.prompts() if "*b*" in t] == []
    assert len(world.bot.prompts()) == 1 and "*c*" in world.bot.prompts()[0]


async def test_no_chat_yet_keeps_the_prompt_without_failing_the_pass(tmp_path):
    world = World(tmp_path, snapshot=[])
    world.store = ChatIdStore()
    world.prompter._chat_id_store = world.store
    await world.feed(_event("create", "jellyfin"))
    assert world.prompter.pending == ["jellyfin"]
    assert await world.prompter.retry_pending() is True
    assert world.prompter.pending == ["jellyfin"]


async def test_throwaway_containers_do_not_ask(tmp_path):
    world = World(tmp_path, snapshot=[])
    world.auto_remove.add("backup-job")
    world.gone.add("blink")
    await world.feed(_event("create", "backup-job"), _event("create", "blink"))
    assert world.bot.prompts() == []


async def test_prompt_switched_off_asks_nothing_but_old_buttons_still_work(tmp_path):
    world = World(tmp_path, snapshot=["jellyfin"], enabled=False)
    await world.feed(_event("create", "tdarr"))
    assert world.bot.prompts() == []
    # A prompt from an earlier run, tapped now.
    cb = _callback("lw_add:jellyfin", _message())
    await log_watch_add_callback(world.prompter, world.state)(cb)
    assert world.watcher.containers == ["jellyfin"]


async def test_watch_button_adds_live_and_persists(tmp_path):
    world = World(tmp_path, snapshot=[])
    fake = FakeDocker()
    world.watcher._client = fake  # type: ignore[assignment]
    task = asyncio.create_task(world.watcher.start())
    try:
        await world.feed(_event("create", "jellyfin"))
        msg = _message()
        await log_watch_add_callback(world.prompter, world.state)(_callback("lw_add:jellyfin", msg))
        await _until(lambda: "jellyfin" in fake.streams)
        assert "Watching *jellyfin*" in msg.edit_text.call_args.args[0]
        path = world.control._config_path
        assert yaml.safe_load(open(path))["log_watching"]["containers"] == ["jellyfin"]
    finally:
        await _shutdown(world.watcher, task)


async def test_long_name_prompt_fits_and_resolves(tmp_path):
    name = "binhex-qbittorrentvpn-wireguard-media-stack-primary-0001-xyz"
    world = World(tmp_path, snapshot=["binhex-qbittorrentvpn"])
    await world.feed(_event("create", name))
    keyboard = world.bot.sent[-1]["reply_markup"]
    data = [b.callback_data for row in keyboard.inline_keyboard for b in row]
    assert all(len(d.encode()) <= 64 for d in data)
    await log_watch_add_callback(world.prompter, world.state)(_callback(data[0], _message()))
    assert world.watcher.containers == [name]


async def test_unknown_name_on_a_prompt_button_is_refused(tmp_path):
    world = World(tmp_path, snapshot=[])
    cb = _callback("lw_add:ghost", _message())
    await log_watch_add_callback(world.prompter, world.state)(cb)
    assert world.watcher.containers == []
    assert "can't find" in cb.answer.call_args.args[0]


# ---------------------------------------------------------------------------
# Item 3: no "recovered" for a crash the user never saw
# ---------------------------------------------------------------------------


def _recoveries(bot: FakeBot) -> list[str]:
    return [m["text"] for m in bot.sent if "recovered" in m["text"]]


def _crashes(bot: FakeBot) -> list[str]:
    return [m["text"] for m in bot.sent if "CRASHED" in m["text"].upper()]


async def test_crash_during_mute_gets_no_recovery_after_the_mute_ends(tmp_path):
    world = World(tmp_path, snapshot=["sonarr"])
    world.mutes.add_mute("sonarr", timedelta(minutes=30))
    await world.feed(_event("die", "sonarr", exitCode="1"))
    assert _crashes(world.bot) == []

    world.mutes.remove_mute("sonarr")
    await world.feed(_event("start", "sonarr"))
    assert _recoveries(world.bot) == []


async def test_rate_limited_crash_gets_no_recovery(tmp_path):
    world = World(tmp_path, snapshot=["sonarr"])
    world.monitor.rate_limiter.record_alert("sonarr:crash")  # an earlier crash alert
    await world.feed(_event("die", "sonarr", exitCode="1"), _event("start", "sonarr"))
    assert _crashes(world.bot) == []
    assert _recoveries(world.bot) == []


async def test_announced_crash_still_gets_its_recovery(tmp_path):
    world = World(tmp_path, snapshot=["sonarr"])
    await world.feed(_event("die", "sonarr", exitCode="1"), _event("start", "sonarr"))
    assert len(_crashes(world.bot)) == 1
    assert len(_recoveries(world.bot)) == 1


async def test_crash_delivered_late_gets_its_recovery_after_it(tmp_path):
    world = World(tmp_path, snapshot=["sonarr"])
    world.bot.down = True
    await world.feed(_event("die", "sonarr", exitCode="1"), _event("start", "sonarr"))
    world.bot.down = False
    assert await world.monitor._retry_pending_crashes() is True
    assert await world.monitor._retry_pending_recoveries() is True
    texts = [m["text"] for m in world.bot.sent]
    assert len(texts) == 2
    assert "recovered" in texts[1]
