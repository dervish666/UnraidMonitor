"""/manage panels and pickers, /status, /help and setup-mode copy.

Each test starts from the state that went wrong: memory management on (the
system monitor never checks memory), a NUT server that never answered, a
container added to the watched list while the picker was open, a stopped
container still carrying its last "unhealthy", a wizard in progress.
"""

import html
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml
from aiogram import Dispatcher
from aiogram.types import CallbackQuery, Message

from src.alerts.ignore_manager import IgnoreManager
from src.alerts.manager import ChatIdStore
from src.alerts.mute_manager import MuteManager
from src.alerts.recent_errors import RecentErrorsBuffer
from src.alerts.server_mute_manager import ServerMuteManager
from src.bot.commands import _section_body, help_section_callback, status_command, status_summary_view
from src.bot.diagnose_command import render_facts_html
from src.bot.manage_command import (
    ContainerSelectionState,
    feat_heal_open_callback,
    feat_heal_save_callback,
    feat_logs_open_callback,
    feat_logs_save_callback,
    feat_logs_toggle_callback,
)
from src.bot.setup_wizard import SETUP_HELP_IN_PROGRESS, SetupModeMiddleware, SetupWizard
from src.bot.telegram_bot import create_dispatcher, register_commands
from src.config import AutoHealConfig, MemoryConfig, NutConfig, UnraidConfig
from src.models import ContainerInfo
from src.monitors.log_watcher import LogWatcher
from src.nut.client import NutUnavailable
from src.nut.monitor import UpsMonitor
from src.services.diagnostic import DiagnosticContext
from src.services.log_watch_control import LogWatchControl, NewContainerPrompter
from src.state import ContainerStateManager
from src.utils.telegram_format import strip_html_tags


def _message(text: str = "", user_id: int = 1) -> Any:
    msg = MagicMock(spec=Message)
    msg.text = text
    msg.answer = AsyncMock()
    msg.edit_text = AsyncMock()
    msg.edit_reply_markup = AsyncMock()
    msg.from_user = SimpleNamespace(id=user_id)
    return msg


def _callback(data: str, message: Any = None, user_id: int = 1) -> Any:
    cb = MagicMock(spec=CallbackQuery)
    cb.data = data
    cb.answer = AsyncMock()
    cb.message = message if message is not None else _message()
    cb.from_user = SimpleNamespace(id=user_id)
    return cb


def _buttons(markup: Any) -> list[Any]:
    return [b for row in markup.inline_keyboard for b in row] if markup else []


def _callback_handler_for(dp: Dispatcher, data: str) -> Any:
    event = SimpleNamespace(data=data)
    for handler in dp.callback_query.handlers:
        filters = handler.filters or []
        if filters and all(bool(f.callback(event)) for f in filters):
            return handler
    return None


def _memory_config(enabled: bool) -> MemoryConfig:
    return MemoryConfig(
        enabled=enabled, warning_threshold=90, critical_threshold=95, safe_threshold=80,
        kill_delay_seconds=60, stabilization_wait=180, priority_containers=[],
        killable_containers=["tdarr"] if enabled else [],
    )


def _dispatcher(tmp_path: Any, *, memory_enabled: bool = False, ups_monitor: Any = None) -> Dispatcher:
    dp = create_dispatcher(allowed_users=[1])
    server_mutes = ServerMuteManager(json_path=str(tmp_path / "srv.json"))
    register_commands(
        dp, ContainerStateManager(),
        docker_client=MagicMock(),
        ignore_manager=IgnoreManager({}, str(tmp_path / "ignores.json")),
        recent_errors_buffer=RecentErrorsBuffer(),
        mute_manager=MuteManager(json_path=str(tmp_path / "mutes.json")),
        unraid_system_monitor=MagicMock(),
        server_mute_manager=server_mutes,
        array_mute_manager=server_mutes,
        array_monitor=MagicMock(),
        unraid_config=UnraidConfig(enabled=True),
        nut_config=NutConfig(enabled=True, host="127.0.0.1"),
        ups_monitor=ups_monitor,
        memory_monitor=MagicMock(),
        memory_config=_memory_config(memory_enabled),
        auto_heal_config=AutoHealConfig(),
    )
    return dp


async def _panel(dp: Dispatcher) -> tuple[str, list[str]]:
    msg = _message()
    await _callback_handler_for(dp, "manage:thresholds").callback(_callback("manage:thresholds", msg))
    call = msg.edit_text.call_args
    return call.args[0], [b.callback_data for b in _buttons(call.kwargs.get("reply_markup"))]


# ---------------------------------------------------------------------------
# C3. No Memory threshold when the system monitor does not check memory
# ---------------------------------------------------------------------------


async def test_memory_management_on_drops_the_memory_threshold(tmp_path):
    """The wizard turns memory management on whenever a killable container
    is picked; the system monitor then never reads memory_usage."""
    text, data = await _panel(_dispatcher(tmp_path, memory_enabled=True))
    assert not any(d.startswith("srv_thresh:memory_usage") for d in data)
    assert "Memory Usage" not in text
    assert any(d.startswith("srv_thresh:cpu_usage") for d in data)


async def test_memory_management_off_keeps_the_memory_threshold(tmp_path):
    _, data = await _panel(_dispatcher(tmp_path, memory_enabled=False))
    assert any(d.startswith("srv_thresh:memory_usage") for d in data)


# ---------------------------------------------------------------------------
# C4. UPS rows wait for a NUT server that has answered
# ---------------------------------------------------------------------------


class QueuedUps:
    target = "127.0.0.1:3493"

    def __init__(self) -> None:
        self.down = True

    async def fetch(self, ups_name: str | None = None) -> tuple[str, dict[str, str]]:
        if self.down:
            raise NutUnavailable("nothing listening on 3493")
        return "myups", {"ups.status": "OL", "battery.charge": "100", "ups.load": "20"}


async def test_ups_rows_appear_only_once_nut_has_answered(tmp_path):
    client = QueuedUps()
    monitor = UpsMonitor(
        client=client,  # type: ignore[arg-type]
        config=NutConfig(enabled=True, host="127.0.0.1"),
        on_alert=AsyncMock(return_value=True),
        mute_manager=ServerMuteManager(json_path=str(tmp_path / "ups_mutes.json")),
    )
    dp = _dispatcher(tmp_path, ups_monitor=monitor)

    await monitor.check_once()  # dormant: nothing answers
    assert not monitor.has_answered
    text, data = await _panel(dp)
    assert not any(d.startswith("ups_thresh:") for d in data)
    assert "UPS" not in text
    # The pickers stay registered: an old UPS alert's button still works.
    assert _callback_handler_for(dp, "ups_thresh:load:80") is not None

    client.down = False
    await monitor.check_once()
    assert monitor.has_answered
    _, data = await _panel(dp)
    assert any(d.startswith("ups_thresh:battery_charge") for d in data)
    assert any(d.startswith("ups_thresh:load") for d in data)


# ---------------------------------------------------------------------------
# C5. Save applies the user's toggles to the live list, not the picker's copy
# ---------------------------------------------------------------------------


class _LogWatchWorld:
    def __init__(self, tmp_path: Any, watched: list[str]) -> None:
        path = tmp_path / "config.yaml"
        path.write_text(yaml.safe_dump({"log_watching": {"containers": watched}}))
        self.state = ContainerStateManager()
        for name in ("plex", "sonarr", "newbie"):
            self.state.update(ContainerInfo(name, "running", None, "img", None))
        self.watcher = LogWatcher(containers=list(watched), error_patterns=["error"], ignore_patterns=[])
        self.control = LogWatchControl(self.watcher, {}, str(path))
        self.selection = ContainerSelectionState()
        bot = MagicMock()
        bot.send_message = AsyncMock()
        store = ChatIdStore()
        store.set_chat_id(1)
        self.prompter = NewContainerPrompter(
            self.control, bot, store, dismissed_path=str(tmp_path / "dismissed.json"),
        )

    async def open(self) -> None:
        await feat_logs_open_callback(self.state, self.control, self.selection)(_callback("feat:logs"))

    async def toggle(self, name: str) -> None:
        await feat_logs_toggle_callback(self.state, self.control, self.selection)(_callback(f"lw_tog:{name}"))

    async def save(self) -> None:
        await feat_logs_save_callback(self.control, self.selection)(_callback("lw_save"))


async def test_saving_an_untouched_picker_keeps_a_container_added_meanwhile(tmp_path):
    world = _LogWatchWorld(tmp_path, ["plex"])
    await world.open()
    added, _ = world.prompter.accept("newbie")  # "👀 Watch logs" on the new-container prompt
    assert added and world.control.is_watched("newbie")

    await world.save()

    assert sorted(world.control.containers) == ["newbie", "plex"]


async def test_the_users_own_toggles_still_apply(tmp_path):
    world = _LogWatchWorld(tmp_path, ["plex"])
    await world.open()
    await world.toggle("sonarr")
    world.prompter.accept("newbie")
    await world.toggle("plex")

    await world.save()

    assert sorted(world.control.containers) == ["newbie", "sonarr"]


async def test_a_plain_toggle_and_save(tmp_path):
    world = _LogWatchWorld(tmp_path, ["plex"])
    await world.open()
    await world.toggle("sonarr")
    await world.save()
    assert sorted(world.control.containers) == ["plex", "sonarr"]


async def test_auto_heal_save_keeps_a_container_added_by_auto_heal_this(tmp_path):
    state = ContainerStateManager()
    for name in ("plex", "radarr"):
        state.update(ContainerInfo(name, "running", None, "img", None))
    config = AutoHealConfig(enabled=True, containers=["plex"])
    config._persist = MagicMock()  # type: ignore[method-assign]
    selection = ContainerSelectionState()
    await feat_heal_open_callback(state, config, selection)(_callback("feat:heal"))
    config.set_containers([*config.containers, "radarr"])  # the alert's "Auto-heal this"

    await feat_heal_save_callback(config, selection)(_callback("fh_save"))

    assert sorted(config.containers) == ["plex", "radarr"]


# ---------------------------------------------------------------------------
# C10. Setup-mode /help names a command the wizard lets through
# ---------------------------------------------------------------------------


async def test_setup_help_points_at_a_command_that_works_mid_wizard(tmp_path):
    wizard = SetupWizard(
        config_path=str(tmp_path / "config.yaml"), docker_client=MagicMock(),
        anthropic_client=None, unraid_api_key=None,
    )
    wizard.start(1)
    assert wizard.is_active(1)
    middleware = SetupModeMiddleware(wizard)
    handler = AsyncMock()

    start = _message("/start")
    await middleware(handler, start, {})
    handler.assert_not_called()  # /start is blocked while the wizard runs

    setup = _message("/setup")
    await middleware(handler, setup, {})
    handler.assert_awaited_once()

    assert "/setup" in SETUP_HELP_IN_PROGRESS
    assert "/start" not in SETUP_HELP_IN_PROGRESS


# ---------------------------------------------------------------------------
# C11/C12. A stopped container is stopped, whatever its last health said
# ---------------------------------------------------------------------------


def _stale_health_state() -> ContainerStateManager:
    state = ContainerStateManager()
    state.update(ContainerInfo("tdarr", "exited", "unhealthy", "img", None))
    state.update(ContainerInfo("plex", "running", "unhealthy", "img", None))
    state.update(ContainerInfo("sonarr", "running", "healthy", "img", None))
    return state


def test_a_stopped_container_with_stale_health_counts_only_as_stopped():
    state = _stale_health_state()
    assert state.get_summary() == {"running": 2, "stopped": 1, "unhealthy": 1}

    text, rows = status_summary_view(state, drill_down=True)
    assert "*Stopped:* tdarr" in text
    assert "*Unhealthy:* plex" in text
    labels = [b.text for row in rows for b in row]
    assert labels == ["⚠️ plex", "🔴 tdarr"]


async def test_stopped_details_offer_start_and_running_ones_restart():
    state = _stale_health_state()
    stopped = _message("/status tdarr")
    await status_command(state)(stopped)
    data = [b.callback_data for b in _buttons(stopped.answer.call_args.kwargs["reply_markup"])]
    assert "start:tdarr" in data and "restart:tdarr" not in data

    running = _message("/status plex")
    await status_command(state)(running)
    data = [b.callback_data for b in _buttons(running.answer.call_args.kwargs["reply_markup"])]
    assert "restart:plex" in data and not any(d.startswith("start:") for d in data)


async def test_the_start_button_has_its_ask_first_handler(tmp_path):
    dp = _dispatcher(tmp_path)
    assert _callback_handler_for(dp, "start:tdarr") is not None
    assert _callback_handler_for(dp, "status:tdarr") is not None


# ---------------------------------------------------------------------------
# C13. The no-AI diagnosis fits Telegram's limit, which counts parsed text
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("logs", ["<" * 2000, "&" * 2000, ("<&>" * 40 + "\n") * 200])
def test_no_ai_diagnosis_of_markup_heavy_logs_fits_one_message(logs):
    """Telegram counts the 4096 after entities parsing, so &lt; is one
    character. The escaped source can pass 4096; the parsed text cannot."""
    context = DiagnosticContext(
        container_name="x" * 60, logs=logs, exit_code=1, image="img:" + "y" * 100,
        uptime_seconds=None, restart_count=3, status="exited", state_error="e" * 1000,
        restart_policy="unless-stopped", health_status="unhealthy", alert_context="Crashed",
    )
    rendered = render_facts_html(context)
    assert len(strip_html_tags(rendered)) < 4096
    if logs == "<" * 2000:
        assert len(rendered) > 4096  # the source alone would have been "too long"
    assert html.escape("<" * 10, quote=False) in rendered or "&amp;" in rendered


# ---------------------------------------------------------------------------
# C15. Ollama takes a host, not a key; the note goes once AI is set up
# ---------------------------------------------------------------------------


def test_the_ai_note_names_a_host_for_ollama_and_hides_once_ai_works():
    without = _section_body("setup", None, has_ai=False)
    assert "Ollama key" not in without and "Ollama server" in without
    assert "Ollama" not in _section_body("setup", None, has_ai=True)
    assert "Ollama server" in _section_body("setup", None)  # unknown: keep it


async def test_help_section_reads_the_provider_per_tap():
    provider = {"on": False}
    handler = help_section_callback(None, has_ai=lambda: provider["on"])
    msg = _message()
    await handler(_callback("help:setup", msg))
    assert "Ollama server" in msg.edit_text.call_args.args[0]
    provider["on"] = True
    await handler(_callback("help:setup", msg))
    assert "Ollama" not in msg.edit_text.call_args.args[0]


def test_no_ai_diagnosis_footer_names_ollama_host():
    context = DiagnosticContext(
        container_name="plex", logs="ok", exit_code=None, image="img", uptime_seconds=5,
        restart_count=0, status="running", running=True,
    )
    footer = render_facts_html(context).rsplit("\n", 1)[-1]
    assert "Ollama key" not in footer and "OLLAMA_HOST" in footer
