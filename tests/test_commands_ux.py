"""Commands, /help, /status and /manage panels (council v0.24, stream D2).

Each test starts from the state that used to go wrong: a hyphenated command
tapped from /help, a feature that is off, a first run with no config, a
container with a 60-character name, a picker message left over from before a
restart.
"""

from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml
from aiogram import Dispatcher
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from src.alerts.ignore_manager import IgnoreManager
from src.alerts.mute_manager import MuteManager
from src.alerts.recent_errors import RecentErrorsBuffer
from src.alerts.server_mute_manager import ServerMuteManager
from src.bot.alert_callbacks import (
    mute_callback,
    server_mute_callback,
    server_set_threshold_callback,
    server_threshold_callback,
    ups_set_threshold_callback,
    ups_threshold_callback,
    array_set_threshold_callback,
    array_threshold_callback,
)
from src.bot.command_menu import collect_registered_commands, registered_command_names
from src.bot.commands import status_command, status_detail_callback
from src.bot.manage_command import (
    ContainerSelectionState,
    _build_features_view,
    build_thresholds_view,
    feat_heal_save_callback,
    feat_heal_toggle_callback,
    feat_memres_save_callback,
    feat_memres_toggle_callback,
    manage_delete_mute_callback,
)
from src.bot.setup_wizard import SetupWizard, WizardState
from src.bot.telegram_bot import (
    create_dispatcher,
    register_commands,
    register_setup_wizard,
)
from src.config import AutoHealConfig, MemoryConfig, NutConfig, UnraidConfig
from src.constants import STATUS_DRILL_DOWN_MAX
from src.models import ContainerInfo
from src.state import ContainerStateManager
from src.utils.formatting import escape_markdown

LONG = "binhex-qbittorrentvpn-wireguard-media-stack-primary-0001-xyz"
NEIGHBOUR = "binhex-qbittorrentvpn"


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
    cb.message = message
    cb.from_user = SimpleNamespace(id=user_id)
    return cb


def _buttons(markup: Any) -> list[Any]:
    return [b for row in markup.inline_keyboard for b in row] if markup else []


def _reply_markup(mock: Any) -> Any:
    return mock.call_args.kwargs.get("reply_markup")


def _dispatcher(
    tmp_path: Any,
    *,
    unraid: bool = True,
    ups: bool = True,
    memory_enabled: bool = True,
    state: ContainerStateManager | None = None,
) -> tuple[Dispatcher, dict[str, Any]]:
    """A dispatcher wired the way start_monitoring wires it."""
    dp = create_dispatcher(allowed_users=[1])
    server_mutes = ServerMuteManager(json_path=str(tmp_path / "srv.json")) if (unraid or ups) else None
    world: dict[str, Any] = {
        "state": state or ContainerStateManager(),
        "mutes": MuteManager(json_path=str(tmp_path / "mutes.json")),
        "server_mutes": server_mutes,
        "unraid_config": UnraidConfig(enabled=True) if unraid else None,
        "nut_config": NutConfig(),
    }
    register_commands(
        dp, world["state"],
        docker_client=MagicMock(),
        ignore_manager=IgnoreManager({}, str(tmp_path / "ignores.json")),
        recent_errors_buffer=RecentErrorsBuffer(),
        mute_manager=world["mutes"],
        unraid_system_monitor=MagicMock() if unraid else None,
        server_mute_manager=server_mutes,
        array_mute_manager=server_mutes if unraid else None,
        array_monitor=MagicMock() if unraid else None,
        unraid_config=world["unraid_config"],
        nut_config=world["nut_config"],
        ups_monitor=MagicMock() if ups else None,
        memory_monitor=MagicMock(),
        memory_config=MemoryConfig(
            enabled=memory_enabled, warning_threshold=90, critical_threshold=95, safe_threshold=80,
            kill_delay_seconds=60, stabilization_wait=180, priority_containers=[],
            killable_containers=[],
        ),
        auto_heal_config=AutoHealConfig(),
    )
    return dp, world


def _message_handler_for(dp: Dispatcher, command: str) -> Any:
    for handler in dp.message.handlers:
        for flt in handler.filters or []:
            if isinstance(flt.callback, Command) and command in flt.callback.commands:
                return handler
    return None


def _callback_handler_for(dp: Dispatcher, data: str) -> Any:
    event = SimpleNamespace(data=data)
    for handler in dp.callback_query.handlers:
        filters = handler.filters or []
        if filters and all(bool(f.callback(event)) for f in filters):
            return handler
    return None


# ---------------------------------------------------------------------------
# 1. Underscore aliases
# ---------------------------------------------------------------------------


ALIASES = [
    ("mute_server", "mute-server"),
    ("unmute_server", "unmute-server"),
    ("mute_array", "mute-array"),
    ("unmute_array", "unmute-array"),
    ("cancel_kill", "cancel-kill"),
]


@pytest.mark.parametrize("alias,hyphenated", ALIASES)
def test_alias_and_old_spelling_reach_the_same_handler(tmp_path, alias, hyphenated):
    dp, _ = _dispatcher(tmp_path)

    by_alias = _message_handler_for(dp, alias)
    by_old = _message_handler_for(dp, hyphenated)

    assert by_alias is not None, f"/{alias} is not registered"
    assert by_alias is by_old, f"/{alias} and /{hyphenated} go to different handlers"


def test_aliases_are_in_the_menu_and_hyphens_are_not(tmp_path):
    dp, _ = _dispatcher(tmp_path)

    names = [c.command for c in collect_registered_commands(dp)]

    for alias, hyphenated in ALIASES:
        assert alias in names
        assert hyphenated not in names


def test_cancel_kill_alias_waits_for_memory_management(tmp_path):
    """Off by default: the menu must not offer a command that cannot act."""
    dp, _ = _dispatcher(tmp_path, memory_enabled=False)

    names = registered_command_names(dp)

    assert "cancel-kill" in names  # still says why it does nothing
    assert "cancel_kill" not in names
    assert "cancel_kill" not in [c.command for c in collect_registered_commands(dp)]


async def test_alias_runs_the_command(tmp_path):
    """/mute_server really mutes, through the handler the dispatcher holds."""
    dp, world = _dispatcher(tmp_path)
    msg = _message("/mute_server 2h")

    await _message_handler_for(dp, "mute_server").callback(msg)

    assert world["server_mutes"].is_server_muted()


# ---------------------------------------------------------------------------
# 2. /help lists only what is registered
# ---------------------------------------------------------------------------


async def _help_sections(dp: Dispatcher) -> dict[str, str]:
    """Every section /help offers, as the text its button opens."""
    msg = _message("/help")
    await _message_handler_for(dp, "help").callback(msg)
    keyboard = _reply_markup(msg.answer)
    sections: dict[str, str] = {}
    for button in _buttons(keyboard):
        section_msg = _message()
        handler = _callback_handler_for(dp, button.callback_data)
        await handler.callback(_callback(button.callback_data, section_msg))
        sections[button.callback_data] = section_msg.edit_text.call_args.args[0]
    return sections


async def test_help_omits_commands_that_are_not_registered(tmp_path):
    dp, _ = _dispatcher(tmp_path, unraid=False, ups=False, memory_enabled=False)

    sections = await _help_sections(dp)
    text = "\n".join(sections.values())

    for absent in ("/server", "/array", "/disks", "/ups", "/mute\\_server", "/mute\\_array", "/cancel\\_kill"):
        assert absent not in text, f"{absent} is listed but not registered"
    assert "help:server" not in sections, "an empty section still has a button"
    assert "/status" in text and "/mute <name>" in text


async def test_help_lists_every_feature_that_is_on(tmp_path):
    dp, _ = _dispatcher(tmp_path)

    text = "\n".join((await _help_sections(dp)).values())

    for present in ("/server", "/ups", "/mute\\_server", "/unmute\\_array", "/cancel\\_kill"):
        assert present in text
    assert "/mute-server" not in text and "/cancel-kill" not in text


async def test_help_reads_registrations_when_asked(tmp_path):
    """/health is registered after /help (in start_monitoring)."""
    dp, _ = _dispatcher(tmp_path)
    before = "\n".join((await _help_sections(dp)).values())
    async def health(message: Any) -> None:  # pragma: no cover - never invoked
        return None

    dp.message.register(health, Command("health"))

    after = "\n".join((await _help_sections(dp)).values())

    assert "/health" not in before
    assert "/health" in after


# ---------------------------------------------------------------------------
# 3. First run: /help gets an answer
# ---------------------------------------------------------------------------


def _wizard(tmp_path: Any) -> SetupWizard:
    return SetupWizard(
        config_path=str(tmp_path / "config.yaml"),
        docker_client=MagicMock(),
        anthropic_client=None,
        unraid_api_key=None,
    )


async def test_first_run_help_explains_how_to_finish_setup(tmp_path):
    wizard = _wizard(tmp_path)
    dp = Dispatcher()
    register_setup_wizard(dp, wizard)
    msg = _message("/help")

    await _message_handler_for(dp, "help").callback(msg)

    reply = msg.answer.call_args.args[0]
    assert "/start" in reply


async def test_first_run_help_mid_wizard_points_at_the_wizard(tmp_path):
    wizard = _wizard(tmp_path)
    wizard.start(1)
    assert wizard.get_state(1) != WizardState.IDLE
    dp = Dispatcher()
    register_setup_wizard(dp, wizard)
    msg = _message("/help")

    await _message_handler_for(dp, "help").callback(msg)

    assert "/cancel" in msg.answer.call_args.args[0]


async def test_first_run_answers_any_other_command(tmp_path):
    """Only wizard handlers exist on a first run; /status used to get silence."""
    wizard = _wizard(tmp_path)
    dp = Dispatcher()
    register_setup_wizard(dp, wizard)
    last = dp.message.handlers[-1]
    msg = _message("/status")

    assert all(bool(f.callback(msg)) for f in last.filters)
    await last.callback(msg)

    assert "/start" in msg.answer.call_args.args[0]


def test_normal_run_leaves_help_to_register_commands(tmp_path):
    """register_setup_wizard runs first on a normal boot; a help handler
    there would answer every /help with the setup note."""
    dp = Dispatcher()
    register_setup_wizard(dp, _wizard(tmp_path), register_start=False)

    assert _message_handler_for(dp, "help") is None
    # No catch-all either: unknown_command, registered later, owns that.
    assert not any(
        "startswith" in repr(f.callback) for h in dp.message.handlers for f in (h.filters or [])
    )


# ---------------------------------------------------------------------------
# 4. /status drill-down
# ---------------------------------------------------------------------------


def _state(running: int = 3, stopped: int = 0, unhealthy: int = 0, extra: list[ContainerInfo] | None = None) -> ContainerStateManager:
    state = ContainerStateManager()
    for i in range(running):
        state.update(ContainerInfo(f"up{i:02d}", "running", None, "img", None))
    for i in range(stopped):
        state.update(ContainerInfo(f"down{i:02d}", "exited", None, "img", None))
    for i in range(unhealthy):
        state.update(ContainerInfo(f"sick{i:02d}", "running", "unhealthy", "img", None))
    for info in extra or []:
        state.update(info)
    return state


async def test_status_buttons_only_for_stopped_or_unhealthy_and_capped():
    state = _state(running=4, stopped=10, unhealthy=2)
    msg = _message("/status")

    await status_command(state, drill_down=True)(msg)

    text = msg.answer.call_args.args[0]
    buttons = _buttons(_reply_markup(msg.answer))
    assert len(buttons) == STATUS_DRILL_DOWN_MAX
    names = [b.callback_data.split(":", 1)[1] for b in buttons]
    assert names[:2] == ["sick00", "sick01"], "unhealthy containers come first"
    assert not any(n.startswith("up") for n in names), "a running, healthy container got a button"
    assert f"{12 - STATUS_DRILL_DOWN_MAX} more not shown" in text


async def test_status_without_drill_down_has_no_buttons():
    state = _state(stopped=2)
    msg = _message("/status")

    await status_command(state)(msg)

    assert _reply_markup(msg.answer) is None
    assert "/status <name>" in msg.answer.call_args.args[0]


async def test_healthy_status_has_no_buttons():
    msg = _message("/status")

    await status_command(_state(running=3), drill_down=True)(msg)

    assert _reply_markup(msg.answer) is None


async def test_status_button_with_a_long_name_opens_that_container():
    state = _state(extra=[
        ContainerInfo(LONG, "exited", None, "img", None),
        ContainerInfo(NEIGHBOUR, "exited", None, "img", None),
    ])
    summary = _message("/status")
    await status_command(state, drill_down=True)(summary)
    data = next(b.callback_data for b in _buttons(_reply_markup(summary.answer)) if b.callback_data.endswith("…"))
    assert len(data.encode()) <= 64

    details = _message()
    await status_detail_callback(state)(_callback(data, details))

    text = details.answer.call_args.args[0]
    assert escape_markdown(LONG) in text
    assert any(b.callback_data.startswith("logs:") for b in _buttons(_reply_markup(details.answer)))


async def test_status_button_for_a_removed_container_says_so():
    state = _state(stopped=1)
    cb = _callback("status:gone-now", _message())

    await status_detail_callback(state)(cb)

    assert "can't find" in cb.answer.call_args.args[0]
    cb.message.answer.assert_not_called()


async def test_status_buttons_are_registered_with_the_command(tmp_path):
    state = _state(stopped=1)
    dp, _ = _dispatcher(tmp_path, state=state)
    msg = _message("/status")

    await _message_handler_for(dp, "status").callback(msg)

    for button in _buttons(_reply_markup(msg.answer)):
        assert _callback_handler_for(dp, button.callback_data) is not None, button.callback_data


# ---------------------------------------------------------------------------
# 5. Thresholds panel
# ---------------------------------------------------------------------------


def _persisted_config(tmp_path: Any) -> tuple[UnraidConfig, NutConfig, Any]:
    path = tmp_path / "config.yaml"
    path.write_text("unraid:\n  enabled: true\n  thresholds: {}\nnut:\n  enabled: true\n")
    unraid = UnraidConfig(enabled=True, config_path=str(path))
    nut = NutConfig(config_path=str(path))
    return unraid, nut, path


async def test_every_panel_button_opens_its_picker_and_lands_back_on_the_panel(tmp_path):
    unraid, nut, _ = _persisted_config(tmp_path)

    def render() -> Any:
        return build_thresholds_view(unraid, nut, server=True, array=True, ups=True)

    pickers = {
        "srv_thresh": (server_threshold_callback(unraid), server_set_threshold_callback(unraid, render)),
        "arr_thresh": (array_threshold_callback(unraid), array_set_threshold_callback(unraid, render)),
        "ups_thresh": (ups_threshold_callback(nut), ups_set_threshold_callback(nut, render)),
    }
    _, panel = render()
    metric_buttons = [b for b in _buttons(panel) if b.callback_data.split(":")[0] in pickers]
    assert {b.callback_data.split(":")[1] for b in metric_buttons} == {
        "cpu_temp", "cpu_usage", "memory_usage", "capacity", "cache_usage", "disk_temp",
        "battery_charge", "load",
    }

    for button in metric_buttons:
        open_picker, apply = pickers[button.callback_data.split(":")[0]]
        msg = _message()
        await open_picker(_callback(button.callback_data, msg))
        picker = _reply_markup(msg.edit_text)
        assert picker is not None, f"{button.callback_data} opened nothing"
        msg.answer.assert_not_called()  # edited in place, not a new message
        choices = [b for b in _buttons(picker) if not b.callback_data.endswith(":0:p")
                   and b.callback_data != "manage:thresholds"]
        assert any(b.callback_data == "manage:thresholds" for b in _buttons(picker)), "no way back"

        chosen = choices[0]
        value = int(chosen.callback_data.split(":")[2])
        after = _message()
        await apply(_callback(chosen.callback_data, after))
        text = after.edit_text.call_args.args[0]
        assert f"{value}%" in text or f"{value}°C" in text, f"panel did not show {chosen.callback_data}"


async def test_panel_picker_offers_values_below_the_current_one(tmp_path):
    """An alert's picker only raises (the alert just fired); the panel's
    picker is the only way to lower a threshold."""
    unraid = UnraidConfig(enabled=True)
    alert_msg, panel_msg = _message(), _message()

    await server_threshold_callback(unraid)(_callback("srv_thresh:cpu_temp:80", alert_msg))
    await server_threshold_callback(unraid)(_callback("srv_thresh:cpu_temp:80:p", panel_msg))

    alert_values = [b.text for b in _buttons(_reply_markup(alert_msg.answer))]
    panel_values = [b.text for b in _buttons(_reply_markup(panel_msg.edit_text))]
    assert "70°C" not in alert_values
    assert "70°C" in panel_values


async def test_memory_usage_threshold_persists_and_reloads(tmp_path):
    unraid, _, path = _persisted_config(tmp_path)

    await server_set_threshold_callback(unraid)(_callback("srv_set:memory_usage:95", _message()))

    assert unraid.memory_usage_threshold == 95
    data = yaml.safe_load(path.read_text())
    assert data["unraid"]["thresholds"]["memory_usage"] == 95
    assert UnraidConfig.from_dict(data["unraid"]).memory_usage_threshold == 95


async def test_ups_thresholds_persist_and_reset(tmp_path):
    _, nut, path = _persisted_config(tmp_path)

    await ups_set_threshold_callback(nut)(_callback("ups_set:battery_charge:30", _message()))
    await ups_set_threshold_callback(nut)(_callback("ups_set:load:90", _message()))
    data = yaml.safe_load(path.read_text())
    assert data["nut"]["thresholds"] == {"battery_charge": 30, "load": 90}
    assert NutConfig.from_dict(data["nut"]).battery_charge_threshold == 30

    await ups_set_threshold_callback(nut)(_callback("ups_set:load:0", _message()))
    assert nut.load_threshold == NutConfig().load_threshold


async def test_panel_shows_only_registered_groups(tmp_path):
    """No UPS monitor: no UPS buttons and no ups_thresh handler. No Unraid
    and no UPS: no Thresholds button on /manage at all."""
    dp, _ = _dispatcher(tmp_path, ups=False)
    msg = _message()
    await _callback_handler_for(dp, "manage:thresholds").callback(_callback("manage:thresholds", msg))
    panel = _reply_markup(msg.edit_text)
    assert not any(b.callback_data.startswith("ups_thresh:") for b in _buttons(panel))
    assert _callback_handler_for(dp, "ups_thresh:load:80:p") is None
    for button in _buttons(panel):
        assert _callback_handler_for(dp, button.callback_data) is not None, button.callback_data

    bare, _ = _dispatcher(tmp_path, unraid=False, ups=False)
    manage = _message("/manage")
    await _message_handler_for(bare, "manage").callback(manage)
    assert "manage:thresholds" not in [b.callback_data for b in _buttons(_reply_markup(manage.answer))]


# ---------------------------------------------------------------------------
# 6. Unmute button on mute confirmations
# ---------------------------------------------------------------------------


async def test_container_unmute_button_undoes_the_mute(tmp_path):
    state = _state(extra=[ContainerInfo(LONG, "running", None, "img", None),
                          ContainerInfo(NEIGHBOUR, "running", None, "img", None)])
    mutes = MuteManager(json_path=str(tmp_path / "mutes.json"))
    mutes.add_mute(NEIGHBOUR, timedelta(hours=1))
    confirm = _message()

    await mute_callback(state, mutes, offer_unmute=True)(_callback(f"mute:{LONG}:60", confirm))
    assert mutes.is_muted(LONG)
    unmute = _buttons(_reply_markup(confirm.answer))
    assert [b.text for b in unmute] == ["🔔 Unmute"]

    await manage_delete_mute_callback(mutes, None, None)(_callback(unmute[0].callback_data, _message()))

    assert not mutes.is_muted(LONG)
    assert mutes.is_muted(NEIGHBOUR), "the cut name unmuted its neighbour"


async def test_system_unmute_button_lifts_only_the_system_mute(tmp_path):
    server_mutes = ServerMuteManager(json_path=str(tmp_path / "srv.json"))
    server_mutes.mute_array(timedelta(hours=1))
    confirm = _message()

    await server_mute_callback(server_mutes, offer_unmute=True)(_callback("srv_mute:60", confirm))
    assert server_mutes.is_server_muted()
    data = _buttons(_reply_markup(confirm.answer))[0].callback_data

    await manage_delete_mute_callback(
        MuteManager(json_path=str(tmp_path / "m.json")), server_mutes, server_mutes,
    )(_callback(data, _message()))

    assert not server_mutes.is_server_muted()
    assert server_mutes.is_array_muted()


async def test_no_unmute_button_without_its_handler(tmp_path):
    mutes = MuteManager(json_path=str(tmp_path / "mutes.json"))
    state = _state(running=1)
    confirm = _message()

    await mute_callback(state, mutes)(_callback("mute:up00:60", confirm))

    assert _reply_markup(confirm.answer) is None


# ---------------------------------------------------------------------------
# 7. A picker from before a restart cannot wipe the saved list
# ---------------------------------------------------------------------------


PICKERS = [
    ("fh", lambda: AutoHealConfig(containers=["sonarr", "radarr"]),
     lambda cfg: cfg.containers, feat_heal_toggle_callback, feat_heal_save_callback),
    ("mr", lambda: MemoryConfig(
        enabled=True, warning_threshold=90, critical_threshold=95, safe_threshold=80,
        kill_delay_seconds=60, stabilization_wait=180, priority_containers=[],
        killable_containers=[], restart_containers=["sonarr", "radarr"]),
     lambda cfg: cfg.restart_containers, feat_memres_toggle_callback, feat_memres_save_callback),
]


def _picker_state() -> ContainerStateManager:
    state = ContainerStateManager()
    for name in ("sonarr", "radarr", "plex"):
        state.update(ContainerInfo(name, "running", None, "img", None))
    return state


@pytest.mark.parametrize("prefix,make,saved,_toggle,save", PICKERS, ids=["auto-heal", "memory-restart"])
async def test_save_on_a_picker_from_before_a_restart_is_refused(prefix, make, saved, _toggle, save):
    config = make()
    config._persist = MagicMock()
    fresh_after_restart = ContainerSelectionState()
    cb = _callback(f"{prefix}_save", _message())

    await save(config, fresh_after_restart)(cb)

    assert saved(config) == ["sonarr", "radarr"]
    config._persist.assert_not_called()
    assert "expired" in cb.answer.call_args.args[0]


@pytest.mark.parametrize("prefix,make,saved,toggle,save", PICKERS, ids=["auto-heal", "memory-restart"])
async def test_toggle_then_save_on_an_old_picker_keeps_the_rest(prefix, make, saved, toggle, save):
    """A toggle on the old message starts from the saved list, so the Save
    after it adds plex instead of replacing the list with plex alone."""
    config = make()
    config._persist = MagicMock()
    selection = ContainerSelectionState()
    state = _picker_state()

    await toggle(state, selection, None, config)(_callback(f"{prefix}_tog:plex", _message()))
    await save(config, selection)(_callback(f"{prefix}_save", _message()))

    assert sorted(saved(config)) == ["plex", "radarr", "sonarr"]


# ---------------------------------------------------------------------------
# 8. Features panel separators
# ---------------------------------------------------------------------------


def test_features_panel_uses_one_separator_and_no_em_dash():
    text, _ = _build_features_view(
        None, AutoHealConfig(containers=["a"]),
        MemoryConfig(
            enabled=False, warning_threshold=90, critical_threshold=95, safe_threshold=80,
            kill_delay_seconds=60, stabilization_wait=180, priority_containers=[],
            killable_containers=[], restart_containers=["a"],
        ),
        UnraidConfig(enabled=True), NutConfig(), None, None,
    )

    assert "—" not in text
    for heading in ("*Image updates* ·", "*Auto-heal* ·", "*Memory restart list* ·",
                    "*Unraid notifications* ·", "*UPS monitoring* ·"):
        assert heading in text
