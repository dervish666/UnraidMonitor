"""Census of every inline keyboard the bot renders, short name and long.

For each button: callback_data fits Telegram's 64 bytes (one oversized button
makes Telegram refuse the whole message, so the alert is lost), a real
handler registered by register_commands() claims it (not the catch-all), and,
when the button carries a container name, the real handler acts on the full
name. A 60-character name used to break all three: ignore_similar: went to 92
bytes, res_limit: lost its ":memory:85" suffix, and mdm: was never cut.
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Awaitable, Callable
from unittest.mock import AsyncMock, MagicMock

import docker
import pytest
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from src.alerts.ignore_manager import IgnoreManager
from src.alerts.manager import AlertManager, ChatIdStore
from src.alerts.mute_manager import MuteManager
from src.alerts.recent_errors import RecentErrorsBuffer
from src.alerts.server_mute_manager import ServerMuteManager
from src.bot.alert_actions import HealOffer, disks_view_callback, heal_add_callback, heal_yes_callback
from src.bot.alert_callbacks import (
    array_mute_callback,
    array_threshold_callback,
    diagnose_callback,
    logs_callback,
    mem_cancel_kill_callback,
    mem_kill_callback,
    mem_restart_callback,
    mem_restart_no_callback,
    mem_restart_yes_callback,
    mute_callback,
    pull_callback,
    raise_limit_callback,
    restart_callback,
    server_mute_callback,
    server_threshold_callback,
    set_limit_callback,
    ups_threshold_callback,
)
from src.bot.commands import status_command, status_detail_callback
from src.bot.control_commands import build_confirmation, create_ctrl_confirm_callback
from src.bot.ignore_command import ignore_similar_callback
from src.bot.offline_report import build_missing_report, start_ask_callback
from src.bot.manage_command import (
    ContainerSelectionState,
    feat_logs_open_callback,
    feat_logs_toggle_callback,
    log_watch_add_callback,
    log_watch_skip_callback,
    feat_heal_open_callback,
    feat_heal_toggle_callback,
    feat_memres_open_callback,
    feat_memres_toggle_callback,
    manage_back_callback,
    manage_command,
    manage_delete_ignore_callback,
    manage_delete_mute_callback,
    confirmation_unmute_callback,
    manage_disks_callback,
    manage_features_callback,
    manage_ignores_callback,
    manage_ignores_container_callback,
    manage_mutes_callback,
    manage_resources_callback,
    manage_server_callback,
    manage_status_callback,
    manage_thresholds_callback,
    build_thresholds_view,
)
from src.bot.telegram_bot import create_dispatcher, register_commands
from src.bot.ups_command import ups_mute_callback
from src.config import (
    AutoHealConfig,
    ImageUpdatesConfig,
    MemoryConfig,
    NutConfig,
    ResourceConfig,
    UnraidConfig,
)
from src.models import ContainerInfo
from src.monitors.log_watcher import LogWatcher
from src.services.log_watch_control import LogWatchControl, NewContainerPrompter
from src.monitor_callbacks import (
    _expiry_notices,
    make_ask_restart_handler,
    make_memory_alert_handler,
    make_server_alert_handler,
)
from src.state import ContainerStateManager
from src.unraid.monitors.notification_monitor import NOTIFICATION_ALERT_TYPE
from src.utils.formatting import escape_markdown, fit_callback, name_key

SHORT = "sonarr"
LONG = "binhex-qbittorrentvpn-wireguard-media-stack-primary-0001-xyz"
# Shares a prefix with LONG, so a cut name has to be unique to resolve.
NEIGHBOUR = "binhex-qbittorrentvpn"
assert len(LONG) == 60

Keyboard = InlineKeyboardMarkup | None


# ---------------------------------------------------------------------------
# The world: real state and managers, recording mocks for side effects
# ---------------------------------------------------------------------------


class World:
    def __init__(self, tmp_path: Any, name: str) -> None:
        self.name = name
        self.state = ContainerStateManager()
        for n in (name, NEIGHBOUR, "plex"):
            self.state.update(ContainerInfo(n, "running", None, "img:latest", None))
        self.mute_manager = MuteManager(json_path=str(tmp_path / f"mutes-{len(name)}.json"))
        self.server_mutes = ServerMuteManager(json_path=str(tmp_path / f"srv-{len(name)}.json"))
        self.ignore_manager = IgnoreManager({}, str(tmp_path / f"ignores-{len(name)}.json"))
        self.recent_errors = RecentErrorsBuffer()
        self.unraid_config = UnraidConfig(enabled=True, notifications_enabled=True)
        self.resource_config = ResourceConfig()
        self.memory_config = MemoryConfig(
            enabled=True, warning_threshold=90, critical_threshold=95, safe_threshold=80,
            kill_delay_seconds=60, stabilization_wait=180, priority_containers=[],
            killable_containers=[name], restart_containers=[name],
        )
        self.auto_heal_config = AutoHealConfig(containers=[name])
        # A separate list, so the unhealthy alert offers "Auto-heal this" for
        # the container the picker above already holds. No config_path: the
        # probe's confirm tap writes nothing.
        self.heal_offer = HealOffer(AutoHealConfig(containers=[]))
        self.nut_config = NutConfig()
        self.image_updates_config = ImageUpdatesConfig()
        self.memory_monitor = MagicMock()
        self.memory_monitor.killed_containers = [name, "plex"]
        self.controller = MagicMock()
        self.controller.is_protected = MagicMock(return_value=True)
        self.tmp_path = tmp_path
        self.log_watch = LogWatchControl(
            LogWatcher(containers=[name], error_patterns=["error"], ignore_patterns=[]), {}, None,
        )
        self.prompter = self.new_prompter()

    def new_prompter(self, watched: list[str] | None = None) -> NewContainerPrompter:
        control = self.log_watch if watched is None else LogWatchControl(
            LogWatcher(containers=watched, error_patterns=["error"], ignore_patterns=[]), {}, None,
        )
        bot = MagicMock()
        bot.send_message = AsyncMock()
        store = ChatIdStore()
        store.set_chat_id(1)
        return NewContainerPrompter(
            control, bot, store,
            dismissed_path=str(self.tmp_path / f"dismissed-{len(self.name)}-{id(control)}.json"),
        )

    def dispatcher(self) -> Any:
        dp = create_dispatcher(allowed_users=[1])
        register_commands(
            dp, self.state,
            docker_client=MagicMock(),
            protected_containers=[],
            resource_monitor=MagicMock(),
            resource_config=self.resource_config,
            ignore_manager=self.ignore_manager,
            recent_errors_buffer=self.recent_errors,
            mute_manager=self.mute_manager,
            unraid_system_monitor=MagicMock(),
            server_mute_manager=self.server_mutes,
            array_mute_manager=self.server_mutes,
            array_monitor=MagicMock(),
            unraid_config=self.unraid_config,
            memory_monitor=self.memory_monitor,
            memory_config=self.memory_config,
            image_updates_config=self.image_updates_config,
            auto_heal_config=self.auto_heal_config,
            nut_config=self.nut_config,
            ups_monitor=MagicMock(),
            log_watch=self.log_watch,
            new_container_prompter=self.prompter,
            heal_offer=self.heal_offer,
        )
        return dp


def _rendered(markdown: str) -> str:
    """What Telegram returns in ``Message.text``: markers gone, escapes undone."""
    out, i = [], 0
    while i < len(markdown):
        if markdown[i] == "\\" and i + 1 < len(markdown):
            out.append(markdown[i + 1])
            i += 2
            continue
        if markdown[i] not in "*`":
            out.append(markdown[i])
        i += 1
    return "".join(out)


def _callback(data: str, message: Any = None) -> Any:
    cb = MagicMock(spec=CallbackQuery)
    cb.data = data
    cb.answer = AsyncMock()
    cb.message = message
    cb.from_user = SimpleNamespace(id=1)
    return cb


def _message(text: str = "") -> Any:
    msg = MagicMock(spec=Message)
    msg.text = text
    msg.answer = AsyncMock()
    msg.edit_text = AsyncMock()
    msg.edit_reply_markup = AsyncMock()
    msg.date = datetime.now(timezone.utc)
    msg.bot = None
    msg.from_user = SimpleNamespace(id=1)
    return msg


def _markups(mock: Any) -> list[Keyboard]:
    return [c.kwargs.get("reply_markup") for c in mock.call_args_list]


# ---------------------------------------------------------------------------
# Rendering every keyboard
# ---------------------------------------------------------------------------


async def _alert_manager_keyboards(world: World) -> list[tuple[str, Keyboard]]:
    bot = MagicMock()
    bot.send_message = AsyncMock()
    am = AlertManager(bot, chat_id=1, heal_offer=world.heal_offer.applies)
    n = world.name
    error = "2026-11-29T10:00:00Z ERROR: database connection refused at postgres:5432, retrying " * 2
    await am.send_crash_alert(n, 1, "img:latest", uptime_seconds=60)
    await am.send_crash_alert(n, 137, "img:latest", restart_loop_count=4)
    # The log watcher buffers the line when it alerts; Ignore Similar looks
    # it up there and refuses a cut preview once it has aged out.
    world.recent_errors.add(n, error)
    await am.send_log_error_alert(n, error)
    await am.send_resource_alert(n, "cpu", 350.0, 300, 120, 1, 2, 3.0, 350.0)
    await am.send_resource_alert(n, "memory", 95.0, 85, 120, 1, 2, 95.0, 4.0)
    await am.send_health_alert(n, "unhealthy")
    await am.send_autoheal_alert(n, 1, 3, gave_up=False)
    await am.send_autoheal_alert(n, 2, 3, gave_up=False, failed=True)
    await am.send_autoheal_alert(n, 3, 3, gave_up=True)
    await am.send_update_alert([(n, "img:latest"), ("plex", "plexinc/pms:latest")])
    labels = [
        "crash", "restart loop", "log error", "resource cpu", "resource memory",
        "health", "autoheal", "autoheal failed", "autoheal gave up", "update digest",
    ]
    return list(zip(labels, _markups(bot.send_message)))


async def _server_alert_keyboards(world: World) -> list[tuple[str, Keyboard]]:
    bot = MagicMock()
    bot.send_message = AsyncMock()
    store = ChatIdStore()
    store.set_chat_id(1)
    resource_monitor = MagicMock()
    resource_monitor.get_all_stats = AsyncMock(return_value=[
        SimpleNamespace(name=world.name, memory_display="9.0GB", memory_bytes=9 << 30),
        SimpleNamespace(name="plex", memory_display="2.0GB", memory_bytes=2 << 30),
    ])
    config = SimpleNamespace(protected_containers=[])
    handler = make_server_alert_handler(
        store, bot, config, escape_markdown, [resource_monitor],
        array_mute_manager=world.server_mutes,
        server_mute_manager=world.server_mutes,
        unraid_config=world.unraid_config,
    )
    # The kind each monitor passes picks the threshold buttons; None is what
    # producers without a threshold send.
    cases: list[tuple[str, str, str | None]] = [
        ("High CPU temperature (90°C)", "server", "cpu_temp"),
        ("High CPU usage (99%)", "server", "cpu_usage"),
        ("Memory critical (97%)", "server", "memory"),
        ("Unraid API unavailable", "server", None),
        ("Array 91% full", "array", "capacity"),
        ("Cache pool cache 92% full", "array", "cache_usage"),
        ("Disk 1 hot (55°C)", "array", "disk_temp"),
        ("Disk 1 disabled", "array", "disk_status"),
        ("Parity operation running", "array", None),
        ("UPS on battery", "ups", None),
        ("CPU load back to normal", "recovery", None),
        ("Disk High Temperature", NOTIFICATION_ALERT_TYPE, None),
    ]
    for title, alert_type, kind in cases:
        assert await handler(title, "body", alert_type, kind=kind)
    labels = [f"server alert {t!r} ({a})" for t, a, _ in cases]
    return list(zip(labels, _markups(bot.send_message)))


async def _memory_keyboards(world: World) -> list[tuple[str, Keyboard]]:
    bot = MagicMock()
    bot.send_message = AsyncMock()
    store = ChatIdStore()
    store.set_chat_id(1)
    on_memory = make_memory_alert_handler(store, bot, escape_markdown)
    killable = [(world.name, 9 << 30), ("plex", 1 << 30)]
    restartable = [(world.name, 9 << 30)]
    await on_memory("Memory Warning", "body", "warning", killable, restartable)
    await on_memory("Memory Critical", "body", "critical", killable, restartable)
    await make_ask_restart_handler(store, bot, escape_markdown)(world.name)
    labels = ["memory warning", "memory critical", "memory ask restart"]
    return list(zip(labels, _markups(bot.send_message)))


def _expiry_keyboards(world: World) -> list[tuple[str, Keyboard]]:
    out = [(f"mute expired {n}", kb) for n, kb in _expiry_notices(world.mute_manager, [world.name])]
    for category in ("server", "array", "ups"):
        out += [(f"mute expired {category}", kb) for _, kb in _expiry_notices(world.server_mutes, [category])]
    return out


def _attention_state(world: World) -> ContainerStateManager:
    """The same names as world.state, with the container stopped and plex
    unhealthy, so the /status summary offers a button for each."""
    state = ContainerStateManager()
    state.update(ContainerInfo(world.name, "exited", None, "img:latest", None))
    state.update(ContainerInfo(NEIGHBOUR, "running", None, "img:latest", None))
    state.update(ContainerInfo("plex", "running", "unhealthy", "img:latest", None))
    return state


async def _status_keyboard(world: World) -> list[tuple[str, Keyboard]]:
    msg = _message(f"/status {world.name}")
    await status_command(world.state)(msg)
    out = [("/status", kb) for kb in _markups(msg.answer)]
    summary = _message("/status")
    await status_command(_attention_state(world), drill_down=True)(summary)
    out += [("/status summary", kb) for kb in _markups(summary.answer)]
    details = _message()
    await status_detail_callback(world.state)(_callback(f"status:{world.name}", details))
    out += [("/status summary details", kb) for kb in _markups(details.answer)]
    # A stopped container's details offer Start (start:) instead of Restart.
    stopped = _message()
    await status_detail_callback(_attention_state(world))(
        _callback(fit_callback("status:", world.name), stopped),
    )
    markups = _markups(stopped.answer)
    assert markups and any(
        b.callback_data and b.callback_data.startswith("start:")
        for kb in markups if kb for row in kb.inline_keyboard for b in row
    ), "a stopped container's details offer no Start button"
    out += [("/status details, stopped", kb) for kb in markups]
    return out


async def _mute_confirmation_keyboards(world: World) -> list[tuple[str, Keyboard]]:
    """Mute confirmations carry an Unmute button (an mdu: button)."""
    out: list[tuple[str, Keyboard]] = []
    cases: list[tuple[str, Callable[[Any], Awaitable[None]], str]] = [
        ("container mute", mute_callback(world.state, world.mute_manager, offer_unmute=True), f"mute:{world.name}:60"),
        ("system mute", server_mute_callback(world.server_mutes, offer_unmute=True), "srv_mute:60"),
        ("array mute", array_mute_callback(world.server_mutes, offer_unmute=True), "arr_mute:60"),
        ("ups mute", ups_mute_callback(world.server_mutes, offer_unmute=True), "ups_mute:60"),
    ]
    for label, handler, data in cases:
        msg = _message()
        await handler(_callback(data, msg))
        markups = _markups(msg.answer)
        assert markups and markups[0] is not None, f"{label} confirmation has no Unmute button"
        out += [(f"{label} confirmation", kb) for kb in markups]
    return out


async def _new_container_keyboards(world: World) -> list[tuple[str, Keyboard]]:
    prompter = world.new_prompter(watched=[])
    assert await prompter.on_new_container(world.name)
    send = prompter._bot.send_message
    return [("new container prompt", kb) for kb in _markups(send)]


def _offline_keyboards(world: World) -> list[tuple[str, Keyboard]]:
    """The "did not come back" alert, rendered against a state where they stopped."""
    stopped = ContainerStateManager()
    for n in (world.name, "plex"):
        stopped.update(ContainerInfo(n, "exited", None, "img:latest", None))
    report = build_missing_report(
        [world.name, "plex"], datetime.now(timezone.utc) - timedelta(hours=1), stopped,
    )
    assert report is not None
    return [("did not come back", report[1])]


def _confirmation_keyboards(world: World) -> list[tuple[str, Keyboard]]:
    return [
        (f"confirm {action}", build_confirmation(action, world.name, "running")[1])
        for action in ("restart", "stop", "start", "pull")
    ]


async def _edit(handler: Callable[[Any], Awaitable[None]], data: str) -> list[Keyboard]:
    msg = _message()
    await handler(_callback(data, msg))
    return _markups(msg.edit_text) + _markups(msg.answer)


async def _manage_keyboards(world: World, tmp_path: Any) -> list[tuple[str, Keyboard]]:
    n = world.name
    world.ignore_manager.add_ignore(n, "ERROR: database connection refused")
    world.ignore_manager.add_ignore("plex", "WARN: transcoder slow")
    world.mute_manager.add_mute(n, timedelta(hours=1))
    world.server_mutes.mute_server(timedelta(hours=1))
    out: list[tuple[str, Keyboard]] = []

    msg = _message("/manage")
    await manage_command(None, show_thresholds=True)(msg)
    out += [("/manage", kb) for kb in _markups(msg.answer)]

    def thresholds() -> Any:
        return build_thresholds_view(world.unraid_config, world.nut_config, server=True, array=True, ups=True)

    selection = ContainerSelectionState()
    panels: list[tuple[str, Callable[[Any], Awaitable[None]], str]] = [
        ("manage back", manage_back_callback(), "manage:back"),
        ("manage status", manage_status_callback(world.state), "manage:status"),
        ("manage status drill-down", manage_status_callback(_attention_state(world), drill_down=True), "manage:status"),
        ("manage thresholds", manage_thresholds_callback(thresholds), "manage:thresholds"),
        ("manage resources", manage_resources_callback(None), "manage:resources"),
        ("manage server", manage_server_callback(None), "manage:server"),
        ("manage disks", manage_disks_callback(None), "manage:disks"),
        ("manage ignores", manage_ignores_callback(world.ignore_manager), "manage:ignores"),
        ("manage mutes", manage_mutes_callback(world.mute_manager, world.server_mutes, None), "manage:mutes"),
        ("manage features", manage_features_callback(
            None, world.auto_heal_config, world.memory_config, world.unraid_config, world.nut_config, None,
            world.log_watch,
        ), "manage:features"),
        ("logs picker", feat_logs_open_callback(world.state, world.log_watch, selection), "feat:logs"),
        ("heal picker", feat_heal_open_callback(world.state, world.auto_heal_config, selection), "feat:heal"),
        ("memres picker", feat_memres_open_callback(world.state, world.memory_config, selection), "feat:memres"),
    ]
    for label, handler, data in panels:
        out += [(label, kb) for kb in await _edit(handler, data)]

    # The per-container ignore list, reached through its own (maybe cut) button.
    listing = [kb for label, kb in out if label == "manage ignores"][0]
    assert listing is not None
    own = [b.callback_data for row in listing.inline_keyboard for b in row
           if b.callback_data and b.callback_data.startswith("manage:ignores:") and n[:6] in b.callback_data]
    assert own, "no ignore-list button for the container"
    out += [("ignore detail", kb) for kb in await _edit(manage_ignores_container_callback(world.ignore_manager), own[0])]

    # Empty lists still need a way back.
    empty_ignores = IgnoreManager({}, str(tmp_path / f"empty-ignores-{len(n)}.json"))
    empty_mutes = MuteManager(json_path=str(tmp_path / f"empty-mutes-{len(n)}.json"))
    out += [("empty ignores", kb) for kb in await _edit(manage_ignores_callback(empty_ignores), "manage:ignores")]
    out += [("empty mutes", kb) for kb in await _edit(manage_mutes_callback(empty_mutes, None, None), "manage:mutes")]
    return out


async def _second_level_keyboards(world: World, buttons: list[str]) -> list[tuple[str, Keyboard]]:
    """Keyboards a button's handler renders: the threshold pickers behind
    res_limit:, arr_thresh:, srv_thresh: and ups_thresh:. A picker opened
    from the Thresholds panel edits the panel; one from an alert answers."""
    out: list[tuple[str, Keyboard]] = []
    for data in buttons:
        msg = _message()
        if data.startswith("res_limit:"):
            await raise_limit_callback(world.resource_config, 8, world.state)(_callback(data, msg))
        elif data.startswith("arr_thresh:"):
            await array_threshold_callback(world.unraid_config)(_callback(data, msg))
        elif data.startswith("srv_thresh:"):
            await server_threshold_callback(world.unraid_config)(_callback(data, msg))
        elif data.startswith("ups_thresh:"):
            await ups_threshold_callback(world.nut_config)(_callback(data, msg))
        elif data.startswith("heal_add:"):
            # The confirmation, then what its Confirm tap renders for a
            # container that is unhealthy now (a Restart button).
            await heal_add_callback(world.state, world.heal_offer)(_callback(data, msg))
            confirm = [b.callback_data for kb in _markups(msg.answer) if kb
                       for row in kb.inline_keyboard for b in row
                       if b.callback_data and b.callback_data.startswith("heal_yes:")]
            assert confirm, f"{data!r} rendered no Confirm button"
            sick = ContainerStateManager()
            for n in world.state.get_all_names():
                sick.update(ContainerInfo(n, "running", "unhealthy", "img:latest", None))
            done = _message()
            offer = HealOffer(AutoHealConfig(containers=[]))
            await heal_yes_callback(sick, offer)(_callback(confirm[0], done))
            out += [(f"auto-heal added from {confirm[0]}", kb) for kb in _markups(done.edit_text)]
        elif data == "arr_disks":
            # Answers with a new message and leaves the alert alone.
            await disks_view_callback(None)(_callback(data, msg))
            assert msg.answer.called and not msg.edit_text.called
            continue
        else:
            continue
        markups = _markups(msg.answer) + _markups(msg.edit_text)
        assert markups, f"{data!r} rendered no picker"
        out += [(f"threshold picker from {data}", kb) for kb in markups]
    return out


# ---------------------------------------------------------------------------
# Probes: run the real handler, report the container it acted on
# ---------------------------------------------------------------------------


async def _probe(world: World, data: str) -> str | None:
    """Run the handler for *data* and return the container name it acted on."""
    prefix = data.split(":", 1)[0] + ":"
    cb = _callback(data)
    state = world.state

    if prefix == "status:":
        msg = _message()
        await status_detail_callback(state)(_callback(data, msg))
        texts = [c.args[0] for c in msg.answer.call_args_list]
        return world.name if any(escape_markdown(world.name) in t for t in texts) else None

    if prefix in ("restart:", "pull:"):
        controller = MagicMock()
        controller.is_protected = MagicMock(return_value=True)
        factory = restart_callback if prefix == "restart:" else pull_callback
        await factory(state, controller)(cb)
        return controller.is_protected.call_args[0][0] if controller.is_protected.called else None

    if prefix == "start:":
        controller = MagicMock()
        controller.is_protected = MagicMock(return_value=True)
        await start_ask_callback(state, controller)(cb)
        return controller.is_protected.call_args[0][0] if controller.is_protected.called else None

    if prefix == "ctrl_confirm:":
        # Tapped on the confirmation it came with: a cut name is only acted
        # on when that message names the container in full.
        action = data.split(":", 2)[1]
        question = build_confirmation(action, world.name, "running")[0]
        controller = MagicMock()
        controller.is_protected = MagicMock(return_value=True)
        await create_ctrl_confirm_callback(state, controller)(
            _callback(data, _message(_rendered(question))),
        )
        return controller.is_protected.call_args[0][0] if controller.is_protected.called else None

    if prefix == "logs:":
        client = MagicMock()
        client.containers.get = MagicMock(side_effect=docker.errors.NotFound("gone"))
        await logs_callback(state, client)(cb)
        return client.containers.get.call_args[0][0] if client.containers.get.called else None

    if prefix == "diagnose:":
        service = MagicMock()
        service.gather_context = AsyncMock(return_value=None)
        await diagnose_callback(state, service)(cb)
        return service.gather_context.call_args[0][0] if service.gather_context.called else None

    if prefix == "mute:":
        mutes = MagicMock()
        await mute_callback(state, mutes)(cb)
        return mutes.add_mute.call_args[0][0] if mutes.add_mute.called else None

    if prefix == "ignore_similar:":
        ignores = MagicMock()
        ignores.add_ignore = MagicMock(return_value=True)
        await ignore_similar_callback(ignores, None, world.recent_errors, state.get_all_names)(cb)
        return ignores.add_ignore.call_args[0][0] if ignores.add_ignore.called else None

    if prefix == "res_limit:":
        msg = _message()
        await raise_limit_callback(world.resource_config, 8, state)(_callback(data, msg))
        texts = [c.args[0] for c in msg.answer.call_args_list]
        return world.name if any(escape_markdown(world.name) in t for t in texts) else None

    if prefix == "res_set:":
        config = MagicMock()
        config.get_thresholds = MagicMock(return_value=(80, 85))
        await set_limit_callback(config, state)(cb)
        return config.set_threshold.call_args[0][0] if config.set_threshold.called else None

    if prefix in ("mem_kill:", "mem_restart:"):
        monitor = MagicMock()
        monitor.pressure_active = True
        result = SimpleNamespace(success=False)
        monitor.kill_container = AsyncMock(return_value=result)
        monitor.restart_container = AsyncMock(return_value=result)
        live = _callback(data, _message())
        if prefix == "mem_kill:":
            await mem_kill_callback(monitor, [], state)(live)
            acted = monitor.kill_container
        else:
            await mem_restart_callback(monitor, world.memory_config, [])(live)
            acted = monitor.restart_container
        return acted.call_args[0][0] if acted.called else None

    if prefix == "mem_cancel_kill:":
        monitor = MagicMock()
        monitor.get_pending_kill = MagicMock(return_value=world.name)
        monitor.cancel_pending_kill = AsyncMock(return_value=False)
        await mem_cancel_kill_callback(monitor)(cb)
        acted = monitor.cancel_pending_kill
        return acted.call_args[0][0] if acted.called else None

    if prefix in ("mem_restart_yes:", "mem_restart_no:"):
        monitor = MagicMock()
        monitor.killed_containers = world.memory_monitor.killed_containers
        monitor.confirm_restart = AsyncMock(return_value=False)
        monitor.decline_restart = AsyncMock()
        if prefix == "mem_restart_yes:":
            await mem_restart_yes_callback(monitor)(cb)
            acted = monitor.confirm_restart
        else:
            await mem_restart_no_callback(monitor)(cb)
            acted = monitor.decline_restart
        return acted.call_args[0][0] if acted.called else None

    if prefix == "mdi:":
        original = world.ignore_manager.remove_runtime_ignore_by_key
        world.ignore_manager.remove_runtime_ignore_by_key = MagicMock(return_value=False)  # type: ignore[method-assign]
        try:
            await manage_delete_ignore_callback(world.ignore_manager)(cb)
            acted = world.ignore_manager.remove_runtime_ignore_by_key
            return acted.call_args[0][0] if acted.called else None
        finally:
            world.ignore_manager.remove_runtime_ignore_by_key = original  # type: ignore[method-assign]

    if prefix == "manage:" and data.startswith("manage:ignores:"):
        seen: list[str] = []
        real = world.ignore_manager.get_runtime_ignores

        def spy(container: str) -> Any:
            seen.append(container)
            return real(container)

        world.ignore_manager.get_runtime_ignores = spy  # type: ignore[method-assign]
        try:
            await manage_ignores_container_callback(world.ignore_manager)(_callback(data, _message()))
        finally:
            world.ignore_manager.get_runtime_ignores = real  # type: ignore[method-assign]
        return seen[0] if seen else None

    if prefix == "mdm:":
        original_remove = world.mute_manager.remove_mute
        world.mute_manager.remove_mute = MagicMock(return_value=False)  # type: ignore[method-assign]
        try:
            await manage_delete_mute_callback(world.mute_manager, world.server_mutes, None)(cb)
            acted = world.mute_manager.remove_mute
            return acted.call_args[0][0] if acted.called else None
        finally:
            world.mute_manager.remove_mute = original_remove  # type: ignore[method-assign]

    if prefix == "mdu:":
        original_remove = world.mute_manager.remove_mute
        world.mute_manager.remove_mute = MagicMock(return_value=False)  # type: ignore[method-assign]
        try:
            await confirmation_unmute_callback(world.mute_manager, world.server_mutes, None)(
                _callback(data, _message()),
            )
            acted = world.mute_manager.remove_mute
            return acted.call_args[0][0] if acted.called else None
        finally:
            world.mute_manager.remove_mute = original_remove  # type: ignore[method-assign]

    if prefix in ("fh_tog:", "mr_tog:"):
        selection = ContainerSelectionState()
        factory = feat_heal_toggle_callback if prefix == "fh_tog:" else feat_memres_toggle_callback
        await factory(state, selection)(_callback(data, _message()))
        picked = selection.get(1)
        return next(iter(picked)) if len(picked) == 1 else None

    if prefix == "lw_tog:":
        selection = ContainerSelectionState()
        selection.init(1, [])
        await feat_logs_toggle_callback(state, world.log_watch, selection)(_callback(data, _message()))
        picked = selection.get(1)
        return next(iter(picked)) if len(picked) == 1 else None

    if prefix == "lw_add:":
        prompter = world.new_prompter(watched=[])
        await log_watch_add_callback(prompter, state)(_callback(data, _message()))
        added = prompter._control.containers
        return added[0] if len(added) == 1 else None

    if prefix == "lw_skip:":
        prompter = world.new_prompter(watched=[])
        await log_watch_skip_callback(prompter, state)(_callback(data, _message()))
        dismissed = list(prompter._dismissed)
        return dismissed[0] if len(dismissed) == 1 else None

    if prefix == "heal_add:":
        offer = HealOffer(AutoHealConfig(containers=[]))
        asked: list[str] = []
        real_refusal = offer.refusal

        def spy_refusal(container: str) -> str | None:
            asked.append(container)
            return real_refusal(container)

        offer.refusal = spy_refusal  # type: ignore[method-assign]
        await heal_add_callback(state, offer)(_callback(data, _message()))
        return asked[0] if asked else None

    if prefix == "heal_yes:":
        offer = HealOffer(AutoHealConfig(containers=[]))
        await heal_yes_callback(state, offer)(_callback(data, _message()))
        added = offer.config.containers
        return added[0] if len(added) == 1 else None

    raise AssertionError(f"button {data!r} carries a container name but the census has no probe for it")


def _carries(data: str, name: str) -> bool:
    """Whether *data* names this container, whole, cut ("abc…") or keyed ("#" + name_key)."""
    for field in data.split(":"):
        if field == name or field == f"#{name_key(name)}":
            return True
        if field.endswith("…") and len(field) > 6 and name.startswith(field[:-1]):
            return True
    return False


def _has_handler_for(dp: Any, data: str) -> bool:
    """Whether a registered callback handler other than the catch-all accepts *data*."""
    event = SimpleNamespace(data=data)
    for handler in dp.callback_query.handlers:
        filters = handler.filters or []
        if not filters:
            continue  # the unfiltered catch-all matches everything
        if all(bool(flt.callback(event)) for flt in filters):
            return True
    return False


async def _census(world: World, tmp_path: Any) -> list[tuple[str, Keyboard]]:
    keyboards: list[tuple[str, Keyboard]] = []
    keyboards += await _alert_manager_keyboards(world)
    keyboards += await _server_alert_keyboards(world)
    keyboards += await _memory_keyboards(world)
    keyboards += _expiry_keyboards(world)
    keyboards += await _status_keyboard(world)
    keyboards += await _mute_confirmation_keyboards(world)
    keyboards += _confirmation_keyboards(world)
    keyboards += _offline_keyboards(world)
    keyboards += await _new_container_keyboards(world)
    keyboards += await _manage_keyboards(world, tmp_path)
    first_level = [b.callback_data for _, kb in keyboards if kb
                   for row in kb.inline_keyboard for b in row if b.callback_data]
    keyboards += await _second_level_keyboards(world, first_level)
    return keyboards


@pytest.mark.parametrize("name", [SHORT, LONG], ids=["short-name", "60-char-name"])
async def test_every_button_fits_reaches_a_handler_and_names_the_full_container(tmp_path, name):
    world = World(tmp_path, name)
    dp = world.dispatcher()
    keyboards = await _census(world, tmp_path)

    problems: list[str] = []
    seen = 0
    for label, kb in keyboards:
        if kb is None:
            continue
        for row in kb.inline_keyboard:
            for button in row:
                data = button.callback_data
                if data is None:
                    continue
                seen += 1
                size = len(data.encode("utf-8"))
                if size > 64:
                    problems.append(f"{label}: {data!r} is {size} bytes")
                    continue
                if not _has_handler_for(dp, data):
                    problems.append(f"{label}: no handler registered for {data!r}")
                    continue
                if _carries(data, name):
                    try:
                        acted = await _probe(world, data)
                    except Exception as e:  # one broken handler must not hide the rest
                        problems.append(f"{label}: handler for {data!r} raised {e!r}")
                        continue
                    if acted != name:
                        problems.append(f"{label}: {data!r} acted on {acted!r}, not {name!r}")

    assert seen > 80, f"census rendered only {seen} buttons; a renderer stopped producing keyboards"
    assert not problems, "\n".join(problems)


# Buttons that act on a container long after they were sent. A cut name on
# one of these resolves to whichever container shares its prefix at tap time.
_KEYED_PREFIXES = ("mdu:container:", "mdm:container:", "heal_add:", "heal_yes:")


async def test_late_acting_buttons_carry_a_key_never_a_cut_name(tmp_path):
    world = World(tmp_path, LONG)
    keyboards = await _census(world, tmp_path)
    keyed = [
        b.callback_data for _, kb in keyboards if kb for row in kb.inline_keyboard for b in row
        if b.callback_data and b.callback_data.startswith(_KEYED_PREFIXES)
    ]
    assert {d.split(":")[0] for d in keyed} >= {"mdu", "mdm", "heal_add", "heal_yes"}
    for data in keyed:
        assert "…" not in data, data
        assert data.endswith(f"#{name_key(LONG)}"), data


async def test_relayed_notification_gets_no_system_mute_buttons(tmp_path):
    """A system mute does not hold the relay, so a Mute button there silenced
    CPU alerts and left the relay talking."""
    world = World(tmp_path, SHORT)
    labelled = dict(await _server_alert_keyboards(world))
    relayed = labelled[f"server alert {'Disk High Temperature'!r} ({NOTIFICATION_ALERT_TYPE})"]
    assert relayed is None


async def test_empty_manage_panels_keep_a_back_button(tmp_path):
    world = World(tmp_path, SHORT)
    labelled = dict(await _manage_keyboards(world, tmp_path))
    for label in ("empty ignores", "empty mutes"):
        kb = labelled[label]
        assert kb is not None, f"{label} left the user with no buttons"
        assert any(b.callback_data == "manage:back" for row in kb.inline_keyboard for b in row)


async def test_every_threshold_alert_kind_gets_its_adjust_button(tmp_path):
    """Buttons follow the kind the monitor passes, so each kind must render
    one, and its picker must open (an unknown metric renders nothing)."""
    world = World(tmp_path, SHORT)
    labelled = dict(await _server_alert_keyboards(world))
    expected = {
        "High CPU temperature (90°C)": "srv_thresh:cpu_temp:",
        "High CPU usage (99%)": "srv_thresh:cpu_usage:",
        "Memory critical (97%)": "srv_thresh:memory_usage:",
        "Array 91% full": "arr_thresh:capacity:",
        "Cache pool cache 92% full": "arr_thresh:cache_usage:",
        "Disk 1 hot (55°C)": "arr_thresh:disk_temp:",
    }
    for title, prefix in expected.items():
        kb = next(v for k, v in labelled.items() if k.startswith(f"server alert {title!r}"))
        assert kb is not None
        data = [b.callback_data for row in kb.inline_keyboard for b in row if b.callback_data]
        assert any(d.startswith(prefix) for d in data), (title, data)
        pickers = await _second_level_keyboards(world, [d for d in data if d.startswith(prefix)])
        assert pickers and pickers[0][1] is not None


@pytest.mark.parametrize("name", [SHORT, LONG], ids=["short-name", "60-char-name"])
async def test_census_reaches_the_alert_action_buttons(tmp_path, name):
    """The census above only proves what it renders; this proves it renders
    the Disks, Auto-heal and unhealthy Mute buttons and the keyboards behind them."""
    world = World(tmp_path, name)
    keyboards = await _census(world, tmp_path)
    data = [b.callback_data or "" for _, kb in keyboards if kb for row in kb.inline_keyboard for b in row]
    for prefix in ("arr_disks", "heal_add:", "heal_yes:", "heal_no"):
        assert any(d.startswith(prefix) for d in data), prefix
    health = dict(keyboards)["health"]
    assert health is not None
    health_data = [b.callback_data or "" for row in health.inline_keyboard for b in row]
    assert any(d.startswith("mute:") and d.endswith(":60") for d in health_data)
    added = [kb for label, kb in keyboards if label.startswith("auto-heal added from")]
    assert added and added[0] is not None
    assert [b.callback_data for row in added[0].inline_keyboard for b in row][0].startswith("restart:")
