"""Round 2 fixes to buttons, copy and display.

Each test starts from the state that broke: a stale button whose container
is gone and a same-prefix neighbour is there instead, a saved ignore that
holds a credential, a name with an underscore inside bold, a UPS reading
with no status in the middle of a power cut, an empty disk slot.
"""

from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from src.alerts.ignore_manager import IgnoreManager, ignore_key
from src.alerts.manager import AlertManager, ChatIdStore
from src.alerts.mute_manager import MuteManager
from src.alerts.server_mute_manager import ServerMuteManager
from src.bot.alert_actions import HealOffer, heal_add_callback, heal_yes_callback
from src.bot.alert_callbacks import array_mute_callback, mute_callback
from src.bot.ignore_command import IgnoreSelectionState, ignore_done_callback, ignores_command
from src.bot.manage_command import (
    confirmation_unmute_callback,
    manage_delete_ignore_callback,
    manage_delete_mute_callback,
    manage_ignores_container_callback,
    manage_mutes_callback,
)
from src.bot.resources_command import resources_command
from src.bot.telegram_bot import create_dispatcher, register_commands
from src.bot.unraid_commands import array_command, format_disks, format_server_detailed
from src.bot.ups_command import format_ups, ups_mute_callback
from src.config import AutoHealConfig, NutConfig, UnraidConfig
from src.models import ContainerInfo
from src.monitor_callbacks import make_ask_restart_handler
from src.monitors.resource_monitor import ContainerStats
from src.nut.monitor import UpsMonitor
from src.state import ContainerStateManager
from src.unraid.monitors.array_monitor import ArrayMonitor, disk_status_verdict
from src.utils.formatting import (
    escape_markdown, fit_callback, keyed_callback, name_key, resolve_keyed_name,
)

LONG = "binhex-qbittorrentvpn-wireguard-media-stack-primary-0001-xyz"
# Same length, same first 57 characters: any cut of LONG's name is a prefix of it.
NEIGHBOUR = LONG[:-3] + "abc"
assert len(LONG) == len(NEIGHBOUR) == 60

BOLD_HOME_ASSISTANT = "*home*\\_*assistant*"


def _message(text: str = "") -> Any:
    msg = MagicMock(spec=Message)
    msg.text = text
    msg.answer = AsyncMock()
    msg.edit_text = AsyncMock()
    msg.bot = None
    msg.from_user = SimpleNamespace(id=1)
    return msg


def _callback(data: str, message: Any = None) -> Any:
    cb = MagicMock(spec=CallbackQuery)
    cb.data = data
    cb.answer = AsyncMock()
    cb.message = message
    cb.from_user = SimpleNamespace(id=1)
    return cb


def _buttons(markup: Any) -> list[Any]:
    return [b for row in markup.inline_keyboard for b in row] if markup else []


def _sent_markup(mock: AsyncMock) -> Any:
    return mock.call_args.kwargs.get("reply_markup")


# ---------------------------------------------------------------------------
# E1: a stale button acts on its own container or on nothing
# ---------------------------------------------------------------------------


def test_keyed_callback_keeps_short_names_and_keys_long_ones():
    assert keyed_callback("mdu:container:", "plex") == "mdu:container:plex"
    data = keyed_callback("mdu:container:", LONG)
    assert data == f"mdu:container:#{name_key(LONG)}"
    assert len(data.encode()) <= 64
    assert resolve_keyed_name(data.split(":", 2)[2], [LONG, NEIGHBOUR]) == LONG
    assert resolve_keyed_name(data.split(":", 2)[2], [NEIGHBOUR]) is None
    # A cut name from an older button names nothing, however few candidates match.
    cut = fit_callback("mdu:container:", LONG).split(":", 2)[2]
    assert cut.endswith("…")
    assert resolve_keyed_name(cut, [NEIGHBOUR]) is None


async def test_stale_unmute_button_leaves_a_same_prefix_neighbour_muted(tmp_path):
    mutes = MuteManager(json_path=str(tmp_path / "mutes.json"))
    state = ContainerStateManager()
    for name in (LONG, NEIGHBOUR):
        state.update(ContainerInfo(name, "running", None, "img", None))
    confirm = _message()
    await mute_callback(state, mutes, offer_unmute=True)(_callback(f"mute:{LONG}:60", confirm))
    [button] = _buttons(_sent_markup(confirm.answer))
    assert len(button.callback_data.encode()) <= 64

    # The original's mute ends some other way; the neighbour is muted later.
    mutes.remove_mute(LONG)
    mutes.add_mute(NEIGHBOUR, timedelta(hours=1))

    tap = _callback(button.callback_data, confirm)
    await confirmation_unmute_callback(mutes, None, None)(tap)

    assert mutes.is_muted(NEIGHBOUR)
    assert "no longer muted" in tap.answer.call_args.args[0]
    confirm.edit_text.assert_not_called()


async def test_old_cut_unmute_button_leaves_the_neighbour_muted(tmp_path):
    """A button sent before keys carries a cut name; it must not guess."""
    mutes = MuteManager(json_path=str(tmp_path / "mutes.json"))
    mutes.add_mute(NEIGHBOUR, timedelta(hours=1))
    old = fit_callback("mdu:container:", LONG)
    await confirmation_unmute_callback(mutes, None, None)(_callback(old, _message()))
    assert mutes.is_muted(NEIGHBOUR)


async def test_keyed_unmute_button_still_unmutes_its_own_container(tmp_path):
    mutes = MuteManager(json_path=str(tmp_path / "mutes.json"))
    mutes.add_mute(NEIGHBOUR, timedelta(hours=1))
    state = ContainerStateManager()
    for name in (LONG, NEIGHBOUR):
        state.update(ContainerInfo(name, "running", None, "img", None))
    confirm = _message()
    await mute_callback(state, mutes, offer_unmute=True)(_callback(f"mute:{LONG}:60", confirm))
    [button] = _buttons(_sent_markup(confirm.answer))

    await confirmation_unmute_callback(mutes, None, None)(_callback(button.callback_data, confirm))

    assert not mutes.is_muted(LONG)
    assert mutes.is_muted(NEIGHBOUR)


async def test_stale_mutes_panel_button_leaves_a_same_prefix_neighbour_muted(tmp_path):
    mutes = MuteManager(json_path=str(tmp_path / "mutes.json"))
    mutes.add_mute(LONG, timedelta(hours=1))
    panel = _message()
    await manage_mutes_callback(mutes, None, None)(_callback("manage:mutes", panel))
    [delete, _back] = _buttons(panel.edit_text.call_args.kwargs["reply_markup"])
    assert delete.callback_data.startswith("mdm:container:#")

    mutes.remove_mute(LONG)
    mutes.add_mute(NEIGHBOUR, timedelta(hours=1))
    tap = _callback(delete.callback_data, panel)
    await manage_delete_mute_callback(mutes, None, None)(tap)

    assert mutes.is_muted(NEIGHBOUR)
    assert "already gone" in tap.answer.call_args.args[0]


def _sick(*names: str) -> ContainerStateManager:
    state = ContainerStateManager()
    for name in names:
        state.update(ContainerInfo(name, "running", "unhealthy", "img", None))
    return state


async def _heal_add_button(name: str) -> str:
    bot = MagicMock()
    bot.send_message = AsyncMock()
    manager = AlertManager(bot, chat_id=1, heal_offer=HealOffer(AutoHealConfig(containers=[])).applies)
    await manager.send_health_alert(name, "unhealthy")
    data = [b.callback_data for b in _buttons(_sent_markup(bot.send_message))]
    [heal] = [d for d in data if d.startswith("heal_add:")]
    return heal


async def test_stale_auto_heal_this_does_not_ask_about_a_same_prefix_neighbour():
    heal = await _heal_add_button(LONG)
    assert len(heal.encode()) <= 64
    # The original was removed; a neighbour with the same long prefix is sick now.
    state = _sick(NEIGHBOUR)
    offer = HealOffer(AutoHealConfig(containers=[]))
    asked = _message()
    tap = _callback(heal, asked)
    await heal_add_callback(state, offer)(tap)

    asked.answer.assert_not_called()
    assert "gone" in tap.answer.call_args.args[0]


async def test_stale_auto_heal_confirm_does_not_enrol_a_same_prefix_neighbour():
    heal = await _heal_add_button(LONG)
    offer = HealOffer(AutoHealConfig(containers=[]))
    asked = _message()
    await heal_add_callback(_sick(LONG), offer)(_callback(heal, asked))
    [confirm, _cancel] = _buttons(_sent_markup(asked.answer))
    assert len(confirm.callback_data.encode()) <= 64

    await heal_yes_callback(_sick(NEIGHBOUR), offer)(_callback(confirm.callback_data, _message()))
    assert offer.config.containers == []

    # And it still enrols the container it was made for.
    await heal_yes_callback(_sick(LONG, NEIGHBOUR), offer)(_callback(confirm.callback_data, _message()))
    assert offer.config.containers == [LONG]


async def test_old_cut_auto_heal_button_enrols_nothing():
    offer = HealOffer(AutoHealConfig(containers=[]))
    old = fit_callback("heal_yes:", LONG)
    await heal_yes_callback(_sick(NEIGHBOUR), offer)(_callback(old, _message()))
    assert offer.config.containers == []


# ---------------------------------------------------------------------------
# E2: saved ignores never show their credentials
# ---------------------------------------------------------------------------

SECRET = "sk-secret1234567890"
DSN_KEY = "abcdef1234567890"
TOKEN_PATTERN = f"auth failed token={SECRET} for upstream"
DSN_PATTERN = f"sentry: dsn https://{DSN_KEY}@o1.ingest.sentry.io/42 unreachable"


def _secret_ignores(tmp_path: Any) -> IgnoreManager:
    ignores = IgnoreManager({}, str(tmp_path / "ignores.json"))
    ignores.add_ignore_pattern("plex", TOKEN_PATTERN, explanation="Ignores DB_LOCK auth noise")
    ignores.add_ignore_pattern("plex", DSN_PATTERN)
    return ignores


def _assert_no_secret(text: str) -> None:
    assert SECRET not in text
    assert DSN_KEY not in text


async def test_ignores_command_redacts_saved_patterns(tmp_path):
    msg = _message("/ignores")
    await ignores_command(_secret_ignores(tmp_path))(msg)
    text = msg.answer.call_args.args[0]
    _assert_no_secret(text)
    assert "token=***REDACTED***" in text


JSON_SECRET = "hunter2xyz"
JSON_PATTERN = f'{{"password": "{JSON_SECRET}", "user": "admin"}} login rejected'


async def test_ignores_and_manage_panel_redact_a_json_password(tmp_path):
    """A JSON log line quotes its keys; the redaction must still find them."""
    ignores = IgnoreManager({}, str(tmp_path / "ignores.json"))
    ignores.add_ignore_pattern("plex", JSON_PATTERN)

    msg = _message("/ignores")
    await ignores_command(ignores)(msg)
    text = msg.answer.call_args.args[0]
    assert JSON_SECRET not in text
    assert '"password": ***REDACTED***' in text

    panel = _message()
    await manage_ignores_container_callback(ignores)(_callback("manage:ignores:plex", panel))
    assert JSON_SECRET not in panel.edit_text.call_args.args[0]
    buttons = _buttons(panel.edit_text.call_args.kwargs["reply_markup"])
    assert len(buttons) == 2  # the delete button and Back
    for button in buttons:
        assert JSON_SECRET not in button.text
        assert JSON_SECRET not in (button.callback_data or "")


async def test_manage_ignores_detail_redacts_and_still_deletes_by_key(tmp_path):
    ignores = _secret_ignores(tmp_path)
    panel = _message()
    await manage_ignores_container_callback(ignores)(_callback("manage:ignores:plex", panel))
    text = panel.edit_text.call_args.args[0]
    buttons = _buttons(panel.edit_text.call_args.kwargs["reply_markup"])
    _assert_no_secret(text)
    for button in buttons:
        _assert_no_secret(button.text)
        _assert_no_secret(button.callback_data or "")
    # The explanation is escaped, not wrapped in an italic entity it would break.
    assert "DB\\_LOCK" in text
    assert "_Ignores" not in text

    delete = next(b for b in buttons if b.callback_data == f"mdi:plex:{ignore_key(TOKEN_PATTERN)}")
    tap = _callback(delete.callback_data, panel)
    await manage_delete_ignore_callback(ignores)(tap)
    assert tap.answer.call_args.args[0] == "Ignore removed"
    assert [p for _, p, _ in ignores.get_runtime_ignores("plex")] == [DSN_PATTERN]


# ---------------------------------------------------------------------------
# E3: a name with an underscore keeps its bold
# ---------------------------------------------------------------------------


def _alert_bot() -> tuple[AlertManager, AsyncMock]:
    bot = MagicMock()
    bot.send_message = AsyncMock()
    return AlertManager(bot, chat_id=1), bot.send_message


async def test_recovery_alerts_bold_an_underscored_name():
    manager, send = _alert_bot()
    await manager.send_recovery_alert("home_assistant")
    assert send.call_args.kwargs["text"].startswith(f"✅ {BOLD_HOME_ASSISTANT} recovered")

    manager, send = _alert_bot()
    await manager.send_resource_recovery("home_assistant", "cpu", 40.0, 80)
    assert send.call_args.kwargs["text"].startswith(f"✅ {BOLD_HOME_ASSISTANT} CPU back to normal")


async def test_resources_detail_bolds_an_underscored_name():
    monitor = MagicMock()
    monitor.get_container_stats = AsyncMock(return_value=ContainerStats(
        name="home_assistant", cpu_percent=5.0, memory_percent=10.0,
        memory_bytes=100_000_000, memory_limit=1_000_000_000,
    ))
    monitor._config.get_thresholds = MagicMock(return_value=(80, 85))
    msg = _message("/resources home_assistant")
    await resources_command(monitor)(msg)
    assert msg.answer.call_args.args[0].startswith("📊 *Resources: home*\\_*assistant*")


async def test_ignore_done_reply_bolds_an_underscored_name(tmp_path):
    selection = IgnoreSelectionState()
    selection.set_pending(1, "home_assistant", ["connection refused"])
    selection.toggle_selection(1, 0)
    msg = _message()
    await ignore_done_callback(IgnoreManager({}, str(tmp_path / "i.json")), selection)(_callback("ign_done", msg))
    assert msg.edit_text.call_args.args[0].startswith("✅ *Ignored for home*\\_*assistant:*")


async def test_ask_restart_bolds_an_underscored_name():
    store = MagicMock(spec=ChatIdStore)
    store.get_all_chat_ids.return_value = [1]
    bot = MagicMock()
    bot.send_message = AsyncMock()
    await make_ask_restart_handler(store, bot, escape_markdown)("home_assistant")
    assert f"Restart {BOLD_HOME_ASSISTANT}?" in bot.send_message.call_args.kwargs["text"]


def test_ups_status_bolds_an_underscored_ups_name():
    snapshot = {
        "available": True, "target": "nut:3493", "ups": "ups_main",
        "variables": {"ups.status": "OL"}, "error": None, "age_seconds": 1,
    }
    assert "*ups*\\_*main*" in format_ups(snapshot)


# ---------------------------------------------------------------------------
# E4 and E5: mute confirmation copy
# ---------------------------------------------------------------------------


async def test_array_mute_reply_names_a_tappable_unmute_command(tmp_path):
    mutes = ServerMuteManager(json_path=str(tmp_path / "srv.json"))
    msg = _message()
    await array_mute_callback(mutes)(_callback("arr_mute:60", msg))
    text = msg.answer.call_args.args[0]
    assert "Use /unmute\\_array to unmute early." in text
    assert "`" not in text


async def test_ups_unmute_keeps_ups_in_capitals(tmp_path):
    mutes = ServerMuteManager(json_path=str(tmp_path / "srv.json"))
    confirm = _message()
    await ups_mute_callback(mutes, offer_unmute=True)(_callback("ups_mute:60", confirm))
    [button] = _buttons(_sent_markup(confirm.answer))
    handler = confirmation_unmute_callback(MuteManager(json_path=str(tmp_path / "m.json")), mutes, mutes)

    tap = _callback(button.callback_data, confirm)
    await handler(tap)
    assert tap.answer.call_args.args[0] == "Unmuted UPS alerts"
    assert confirm.edit_text.call_args.args[0] == "🔔 Unmuted UPS alerts."

    again = _callback(button.callback_data, confirm)
    await handler(again)
    assert again.answer.call_args.args[0] == "UPS alerts are already unmuted."


# ---------------------------------------------------------------------------
# E6: /help asks whether AI is set up without building a client
# ---------------------------------------------------------------------------


async def test_help_section_reads_the_route_not_a_provider():
    registry = MagicMock()
    registry.resolved_model = MagicMock(return_value=("anthropic", "claude-sonnet"))
    dp = create_dispatcher(allowed_users=[1])
    register_commands(dp, ContainerStateManager(), registry=registry)
    # start_monitoring registers /model with the registry; the Setup section
    # needs one of its commands registered to render at all.
    async def model_stub(message: Message) -> None:
        return None

    dp.message.register(model_stub, Command("model"))
    registry.get_provider.reset_mock()

    event = SimpleNamespace(data="help:setup")
    handler = next(
        h for h in dp.callback_query.handlers
        if h.filters and all(bool(f.callback(event)) for f in h.filters)
    )
    msg = _message()
    await handler.callback(_callback("help:setup", msg))
    assert "need an Anthropic or OpenAI API key" not in msg.edit_text.call_args.args[0]

    registry.resolved_model.return_value = None
    msg = _message()
    await handler.callback(_callback("help:setup", msg))
    assert "need an Anthropic or OpenAI API key" in msg.edit_text.call_args.args[0]
    registry.get_provider.assert_not_called()


# ---------------------------------------------------------------------------
# E7: a reading without ups.status is not a return to mains
# ---------------------------------------------------------------------------


class _QueuedUps:
    target = "127.0.0.1:3493"

    def __init__(self, readings: list[dict[str, str]]) -> None:
        self._readings = list(readings)

    async def fetch(self, ups_name: str | None = None) -> tuple[str, dict[str, str]]:
        return "myups", self._readings.pop(0)


async def test_missing_ups_status_mid_outage_sends_no_back_on_mains(tmp_path):
    titles: list[str] = []

    async def on_alert(title: str, message: str, alert_type: str, **_: Any) -> bool:
        titles.append(title)
        return True

    readings = [
        {"ups.status": "OB DISCHRG", "battery.charge": "90"},
        {"battery.charge": "88"},                       # the server left ups.status out
        {"ups.status": "OB DISCHRG", "battery.charge": "86"},
        {"ups.status": "OL CHRG", "battery.charge": "86"},
    ]
    monitor = UpsMonitor(
        client=_QueuedUps(readings),  # type: ignore[arg-type]
        config=NutConfig(enabled=True, host="127.0.0.1"),
        on_alert=on_alert,
        mute_manager=ServerMuteManager(json_path=str(tmp_path / "srv.json")),
    )
    await monitor.check_once()
    assert titles == ["UPS on battery"]
    await monitor.check_once()
    await monitor.check_once()
    assert titles == ["UPS on battery"], "no status read as mains back, or OB as new"
    await monitor.check_once()
    assert titles == ["UPS on battery", "UPS back on mains"]


# ---------------------------------------------------------------------------
# E8: an empty disk slot is not a fault
# ---------------------------------------------------------------------------


def _disk(name: str, status: str, **extra: Any) -> dict[str, Any]:
    return {"name": name, "status": status, "temp": 30, "size": 4_000_000_000, **extra}


def _with_disks(*disks: dict[str, Any]) -> dict[str, Any]:
    return {
        "state": "STARTED",
        "capacity": {"kilobytes": {"used": "1", "total": "1000000", "free": "0"}},
        "disks": list(disks), "parities": [_disk("parity", "DISK_OK")], "caches": [],
    }


def test_disk_np_is_empty_and_the_missing_states_are_faults():
    assert disk_status_verdict("DISK_NP", False) == "empty"
    assert disk_status_verdict("DISK_NP", True) == "empty"
    assert disk_status_verdict("DISK_NP_MISSING", False) == "fault"
    assert disk_status_verdict("DISK_NP_DSBL", False) == "fault"


async def _disk_alerts(*readings: dict[str, Any]) -> list[str]:
    client = MagicMock()
    client.get_array_status = AsyncMock(side_effect=list(readings))
    titles: list[str] = []

    async def on_alert(title: str, message: str, alert_type: str, **_: Any) -> bool:
        titles.append(title)
        return True

    mutes = MagicMock()
    mutes.is_array_muted.return_value = False
    mutes.is_server_muted.return_value = False
    monitor = ArrayMonitor(client, UnraidConfig(), on_alert, mutes)
    for _ in readings:
        await monitor.check_once()
    return titles


async def test_an_empty_slot_sends_no_disk_alert_and_a_missing_disk_still_does():
    empty = _with_disks(_disk("disk1", "DISK_OK"), _disk("disk2", "DISK_NP"))
    missing = _with_disks(_disk("disk1", "DISK_OK"), _disk("disk2", "DISK_NP_MISSING"))
    assert await _disk_alerts(empty, empty) == []
    assert await _disk_alerts(empty, missing) == ["Disk 2 missing"]


async def test_disks_and_array_show_an_empty_slot_neutrally():
    source = MagicMock()
    source.get_array_status = AsyncMock(
        return_value=_with_disks(_disk("disk1", "DISK_OK"), _disk("disk2", "DISK_NP")),
    )
    text = await format_disks(source)
    assert text is not None
    assert "🔴" not in text
    [slot] = [ln for ln in text.splitlines() if "Disk 2" in ln]
    assert slot.startswith("  ⚪ Disk 2:") and "empty (NP)" in slot

    msg = _message("/array")
    await array_command(source)(msg)
    reply = msg.answer.call_args.args[0]
    assert "Issues" not in reply
    assert "Data disks: 1" in reply


async def test_array_lists_a_missing_disk_with_its_code_escaped():
    source = MagicMock()
    source.get_array_status = AsyncMock(
        return_value=_with_disks(_disk("disk1", "DISK_OK"), _disk("disk2", "DISK_NP_MISSING")),
    )
    msg = _message("/array")
    await array_command(source)(msg)
    reply = msg.answer.call_args.args[0]
    assert "⚠️ disk2: NP\\_MISSING" in reply


# ---------------------------------------------------------------------------
# E9: the pool line names the member at fault
# ---------------------------------------------------------------------------


async def _detailed(*caches: dict[str, Any]) -> list[str]:
    array = {
        "state": "STARTED", "capacity": {"kilobytes": {"used": "1", "total": "1000000", "free": "0"}},
        "disks": [], "parities": [], "caches": list(caches),
    }
    source = MagicMock()
    source.get_array_status = AsyncMock(return_value=array)
    source.get_current_metrics = AsyncMock(return_value={"cpu_percent": 5.0, "memory_percent": 40.0, "uptime": ""})
    text = await format_server_detailed(source)
    assert text is not None
    return [ln for ln in text.splitlines() if ln.startswith("*Cache")]


async def test_pool_line_names_the_faulty_member_and_a_lone_device_stays_plain():
    first_bad = await _detailed(_disk("cache", "DISK_DSBL"), _disk("cache2", "DISK_OK"))
    assert first_bad[0].endswith("Cache disk disabled (DSBL)")
    lone = await _detailed(_disk("cache", "DISK_DSBL"))
    assert lone[0].endswith("30°C • disabled (DSBL)")
    healthy = await _detailed(_disk("cache", "DISK_OK"), _disk("cache2", "DISK_OK"))
    assert healthy[0].endswith("• OK")


async def test_an_empty_slot_never_stands_for_a_healthy_pool():
    """An unassigned slot (DISK_NP) beside a healthy member: the pool is OK, either order."""
    empty_first = await _detailed(_disk("cache", "DISK_NP"), _disk("cache2", "DISK_OK"))
    ok_first = await _detailed(_disk("cache", "DISK_OK"), _disk("cache2", "DISK_NP"))
    assert empty_first[0].endswith("• OK"), empty_first
    assert ok_first[0].endswith("• OK"), ok_first
    # A real fault still outranks both.
    faulty = await _detailed(
        _disk("cache", "DISK_NP"), _disk("cache2", "DISK_OK"), _disk("cache3", "DISK_DSBL"),
    )
    assert faulty[0].endswith("Cache disk 3 disabled (DSBL)"), faulty
