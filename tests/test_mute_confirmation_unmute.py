"""The 🔔 Unmute button on a mute confirmation, and early unmutes re-arming
the system monitor.

The button used to be an mdm: button, answered by the /manage → Mutes
handler: with plex and sonarr muted, tapping Unmute on "Muted plex" turned
that message into the Mutes panel showing sonarr, the chat kept no record
that plex was unmuted, and a stale tap said "Reopen /manage". Separately,
no early unmute (/unmute_server, /manage → Mutes, the button) re-armed the
system monitor, so a CPU still hot after the mute was never announced again.
"""

from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram import Dispatcher
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from src.alerts.ignore_manager import IgnoreManager
from src.alerts.mute_manager import MuteManager
from src.alerts.recent_errors import RecentErrorsBuffer
from src.alerts.server_mute_manager import ServerMuteManager
from src.bot.alert_callbacks import UNMUTE_PREFIX, mute_callback, server_mute_callback
from src.bot.manage_command import confirmation_unmute_callback
from src.bot.telegram_bot import create_dispatcher, register_commands
from src.config import NutConfig, UnraidConfig
from src.models import ContainerInfo
from src.state import ContainerStateManager
from src.unraid.monitors.system_monitor import UnraidSystemMonitor

LONG = "binhex-qbittorrentvpn-wireguard-media-stack-primary-0001-xyz"
NEIGHBOUR = "binhex-qbittorrentvpn"


def _message(text: str = "") -> Any:
    msg = MagicMock(spec=Message)
    msg.text = text
    msg.answer = AsyncMock()
    msg.edit_text = AsyncMock()
    msg.from_user = SimpleNamespace(id=1)
    return msg


def _callback(data: str, message: Any = None) -> Any:
    cb = MagicMock(spec=CallbackQuery)
    cb.data = data
    cb.answer = AsyncMock()
    cb.message = message
    cb.from_user = SimpleNamespace(id=1)
    return cb


def _unmute_data(confirm: Any) -> str:
    markup = confirm.answer.call_args.kwargs["reply_markup"]
    [button] = [b for row in markup.inline_keyboard for b in row]
    assert button.text == "🔔 Unmute"
    return button.callback_data


def _state(*names: str) -> ContainerStateManager:
    state = ContainerStateManager()
    for name in names:
        state.update(ContainerInfo(name, "running", None, "img", None))
    return state


def _callback_handler_for(dp: Dispatcher, data: str) -> Any:
    event = SimpleNamespace(data=data)
    for handler in dp.callback_query.handlers:
        filters = handler.filters or []
        if filters and all(bool(f.callback(event)) for f in filters):
            return handler
    return None


def _message_handler_for(dp: Dispatcher, command: str) -> Any:
    for handler in dp.message.handlers:
        for flt in handler.filters or []:
            if isinstance(flt.callback, Command) and command in flt.callback.commands:
                return handler
    return None


# ---------------------------------------------------------------------------
# The confirmation becomes the record of the unmute
# ---------------------------------------------------------------------------


async def test_unmute_edits_the_confirmation_and_leaves_other_mutes_alone(tmp_path):
    mutes = MuteManager(json_path=str(tmp_path / "mutes.json"))
    state = _state("plex", "sonarr")
    mutes.add_mute("sonarr", timedelta(hours=1))
    confirm = _message()
    await mute_callback(state, mutes, offer_unmute=True)(_callback("mute:plex:60", confirm))
    data = _unmute_data(confirm)
    assert data.startswith(UNMUTE_PREFIX)

    tap = _callback(data, confirm)
    await confirmation_unmute_callback(mutes, None, None)(tap)

    assert not mutes.is_muted("plex")
    assert mutes.is_muted("sonarr")
    tap.answer.assert_awaited_once_with("Unmuted plex")
    edited = confirm.edit_text.call_args
    assert edited.args[0] == "🔔 Unmuted *plex*."
    assert "reply_markup" not in edited.kwargs, "the Unmute button must go with the mute"
    assert "sonarr" not in edited.args[0] and "Active Mutes" not in edited.args[0]


async def test_a_second_tap_says_it_is_already_unmuted(tmp_path):
    mutes = MuteManager(json_path=str(tmp_path / "mutes.json"))
    confirm = _message()
    await mute_callback(_state("plex"), mutes, offer_unmute=True)(_callback("mute:plex:60", confirm))
    data = _unmute_data(confirm)
    handler = confirmation_unmute_callback(mutes, None, None)
    await handler(_callback(data, confirm))
    confirm.edit_text.reset_mock()

    stale = _callback(data, confirm)
    await handler(stale)

    stale.answer.assert_awaited_once_with("plex is already unmuted.")
    confirm.edit_text.assert_not_called()


async def test_a_cut_name_unmutes_its_own_container_not_the_neighbour(tmp_path):
    mutes = MuteManager(json_path=str(tmp_path / "mutes.json"))
    mutes.add_mute(NEIGHBOUR, timedelta(hours=1))
    confirm = _message()
    await mute_callback(_state(LONG, NEIGHBOUR), mutes, offer_unmute=True)(
        _callback(f"mute:{LONG}:60", confirm),
    )
    data = _unmute_data(confirm)
    assert len(data.encode()) <= 64

    await confirmation_unmute_callback(mutes, None, None)(_callback(data, confirm))

    assert not mutes.is_muted(LONG)
    assert mutes.is_muted(NEIGHBOUR)


async def test_system_unmute_button_names_the_category(tmp_path):
    server_mutes = ServerMuteManager(json_path=str(tmp_path / "srv.json"))
    server_mutes.mute_array(timedelta(hours=1))
    confirm = _message()
    await server_mute_callback(server_mutes, offer_unmute=True)(_callback("srv_mute:60", confirm))

    tap = _callback(_unmute_data(confirm), confirm)
    await confirmation_unmute_callback(
        MuteManager(json_path=str(tmp_path / "m.json")), server_mutes, server_mutes,
    )(tap)

    assert not server_mutes.is_server_muted()
    assert server_mutes.is_array_muted()
    assert confirm.edit_text.call_args.args[0] == "🔔 Unmuted system alerts."

    stale = _callback(_unmute_data(confirm), confirm)
    await confirmation_unmute_callback(
        MuteManager(json_path=str(tmp_path / "m.json")), server_mutes, server_mutes,
    )(stale)
    stale.answer.assert_awaited_once_with("System alerts are already unmuted.")


async def test_a_mute_confirmation_for_an_underscored_name_survives_a_parse_error(tmp_path):
    """Bold with an escape inside breaks V1, and the plain fallback used to
    print home\\assistant."""
    mutes = MuteManager(json_path=str(tmp_path / "mutes.json"))
    confirm = _message()
    bad = TelegramBadRequest(method=MagicMock(), message="Bad Request: can't parse entities")
    confirm.answer = AsyncMock(side_effect=[bad, MagicMock()])

    await mute_callback(_state("home_assistant"), mutes, offer_unmute=True)(
        _callback("mute:home_assistant:60", confirm),
    )

    first, second = confirm.answer.call_args_list
    assert "*home*\\_*assistant*" in first.args[0]
    assert "home_assistant" in second.args[0] and "\\" not in second.args[0]
    assert second.kwargs.get("reply_markup") is not None, "the fallback dropped the Unmute button"
    assert mutes.is_muted("home_assistant")


# ---------------------------------------------------------------------------
# Wired through register_commands: every early unmute re-arms the system monitor
# ---------------------------------------------------------------------------


class Recorder:
    def __init__(self) -> None:
        self.titles: list[str] = []

    async def __call__(self, title: str, message: str, alert_type: str, **_: Any) -> bool:
        self.titles.append(title)
        return True


def _hot_system(tmp_path: Any) -> tuple[Dispatcher, UnraidSystemMonitor, ServerMuteManager, Recorder]:
    server_mutes = ServerMuteManager(json_path=str(tmp_path / "server_mutes.json"))
    config = UnraidConfig(enabled=True)
    client = MagicMock()
    client.get_system_metrics = AsyncMock(return_value={
        "cpu_temperature": config.cpu_temp_threshold + 10.0, "cpu_percent": 10.0, "memory_percent": 10.0,
    })
    rec = Recorder()
    monitor = UnraidSystemMonitor(client, config, rec, server_mutes)
    dp = create_dispatcher(allowed_users=[1])
    register_commands(
        dp, _state("plex"),
        docker_client=MagicMock(),
        ignore_manager=IgnoreManager({}, str(tmp_path / "ignores.json")),
        recent_errors_buffer=RecentErrorsBuffer(),
        mute_manager=MuteManager(json_path=str(tmp_path / "mutes.json")),
        unraid_system_monitor=monitor,
        server_mute_manager=server_mutes,
        array_mute_manager=server_mutes,
        array_monitor=MagicMock(),
        unraid_config=config,
        nut_config=NutConfig(),
    )
    return dp, monitor, server_mutes, rec


async def _unmute_by_command(dp: Dispatcher, confirm: Any) -> None:
    await _message_handler_for(dp, "unmute_server").callback(_message("/unmute_server"))


async def _unmute_by_manage(dp: Dispatcher, confirm: Any) -> None:
    await _callback_handler_for(dp, "mdm:server:server").callback(_callback("mdm:server:server", _message()))


async def _unmute_by_button(dp: Dispatcher, confirm: Any) -> None:
    data = _unmute_data(confirm)
    await _callback_handler_for(dp, data).callback(_callback(data, confirm))


@pytest.mark.parametrize(
    "unmute", [_unmute_by_command, _unmute_by_manage, _unmute_by_button],
    ids=["/unmute_server", "manage mutes", "confirmation button"],
)
async def test_an_early_unmute_reannounces_a_cpu_still_hot(tmp_path, unmute):
    dp, monitor, server_mutes, rec = _hot_system(tmp_path)
    await monitor.check_once()
    assert len(rec.titles) == 1  # the episode opens

    confirm = _message()
    await _callback_handler_for(dp, "srv_mute:60").callback(_callback("srv_mute:60", confirm))
    assert server_mutes.is_server_muted()
    # No poll while muted: the monitor's own re-arm never fires.
    await unmute(dp, confirm)
    assert not server_mutes.is_server_muted()

    await monitor.check_once()
    assert len(rec.titles) == 2, rec.titles
    assert rec.titles[1].startswith("High CPU temperature")


async def test_the_confirmation_button_is_claimed_by_its_own_handler(tmp_path):
    dp, _, _, _ = _hot_system(tmp_path)
    confirm = _message()
    await _callback_handler_for(dp, "mute:plex:60").callback(_callback("mute:plex:60", confirm))
    data = _unmute_data(confirm)
    handler = _callback_handler_for(dp, data)
    assert handler is not None
    assert handler is not _callback_handler_for(dp, "mdm:container:plex")
