"""Severity-first headlines and the buttons on server, array and health alerts.

A lock screen shows the headline and nothing else, so it has to say a fault
from good news before anything: 🔴 urgent, ⚠️ warning, ℹ️ progress, ✅ good
news. Each producer picks the mark from facts it has, so these tests drive the
real monitors and read what they chose. Container headlines stay as they were
(reply-to-alert extraction reads them), covered in test_alert_reply_extraction.
"""

import ast
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml
from aiogram.types import CallbackQuery, Message

from src.alerts.episodes import EpisodeTracker
from src.alerts.loudness import Loudness
from src.alerts.manager import AlertManager, ChatIdStore
from src.alerts.mute_manager import MuteManager
from src.alerts.severity import Severity, bold_markdown, default_severity, headline
from src.bot.alert_actions import (
    HealOffer,
    disks_view_callback,
    heal_add_callback,
    heal_no_callback,
    heal_yes_callback,
)
from src.bot.alert_callbacks import mute_callback
from src.config import AutoHealConfig, NutConfig, UnraidConfig
from src.constants import ALERT_REMINDER_SECONDS
from src.models import ContainerInfo
from src.monitor_callbacks import make_server_alert_handler
from src.nut.monitor import UpsMonitor
from src.services.auto_healer import AutoHealer
from src.state import ContainerStateManager
from src.unraid.monitors.array_monitor import (
    ArrayMonitor,
    disk_label,
    disk_status_words,
    parity_outcome,
)
from src.unraid.monitors.availability import UnraidAvailability
from src.unraid.monitors.notification_monitor import notification_severity
from src.unraid.monitors.system_monitor import UnraidSystemMonitor
from src.utils.formatting import escape_markdown

SRC = Path(__file__).resolve().parent.parent / "src"
LONG = "binhex-qbittorrentvpn-wireguard-media-stack-primary-0001-xyz"


class Sent:
    """A server-alert callback that records what each producer chose."""

    def __init__(self) -> None:
        self.calls: list[SimpleNamespace] = []

    async def __call__(
        self, title: str, message: str, alert_type: str, kind: str | None = None,
        loudness: Loudness | None = None, severity: Severity | None = None,
    ) -> bool:
        self.calls.append(SimpleNamespace(
            title=title, message=message, alert_type=alert_type, kind=kind,
            loudness=loudness, severity=severity,
        ))
        return True

    def pairs(self) -> list[tuple[str, Severity | None]]:
        return [(c.title, c.severity) for c in self.calls]


def _mutes(**muted: bool) -> MagicMock:
    mutes = MagicMock()
    mutes.is_server_muted.return_value = muted.get("server", False)
    mutes.is_array_muted.return_value = muted.get("array", False)
    mutes.is_ups_muted.return_value = muted.get("ups", False)
    return mutes


def _later(episodes: EpisodeTracker, seconds: float) -> None:
    moved = episodes.clock() + seconds
    episodes.clock = lambda: moved


def _callback(data: str, message: Any = None) -> Any:
    cb = MagicMock(spec=CallbackQuery)
    cb.data = data
    cb.answer = AsyncMock()
    cb.message = message
    cb.from_user = SimpleNamespace(id=1)
    return cb


def _message() -> Any:
    msg = MagicMock(spec=Message)
    msg.answer = AsyncMock()
    msg.edit_text = AsyncMock()
    return msg


def _text(mock: AsyncMock) -> str:
    call = mock.call_args
    return call.args[0] if call.args else call.kwargs["text"]


def _data(keyboard: Any) -> list[list[str]]:
    return [[b.callback_data for b in row] for row in keyboard.inline_keyboard]


def _server_handler(bot: MagicMock, *, resource_monitor: Any = None, managers: bool = True) -> Any:
    store = ChatIdStore()
    store.set_chat_id(1)
    mutes = MagicMock() if managers else None
    return make_server_alert_handler(
        store, bot, SimpleNamespace(protected_containers=["unraid-api"]), escape_markdown,
        [resource_monitor], array_mute_manager=mutes, server_mute_manager=mutes,
        unraid_config=UnraidConfig(),
    )


def _bot() -> MagicMock:
    bot = MagicMock()
    bot.send_message = AsyncMock()
    return bot


# -- the mark and the bold ---------------------------------------------------


@pytest.mark.parametrize("alert_type,kind,loudness,expected", [
    ("recovery", None, Loudness.SILENT, Severity.GOOD),
    ("recovery", "cpu_temp", Loudness.SILENT, Severity.GOOD),
    ("server", None, Loudness.URGENT, Severity.URGENT),
    ("server", "cpu_temp", Loudness.NORMAL, Severity.WARNING),
    # A threshold reminder goes out silently but is still the same problem.
    ("server", "cpu_temp", Loudness.SILENT, Severity.WARNING),
    ("array", None, Loudness.NORMAL, Severity.WARNING),
    ("array", None, Loudness.SILENT, Severity.INFO),
])
def test_default_severity_for_a_producer_that_chose_none(alert_type, kind, loudness, expected):
    assert default_severity(alert_type, kind, loudness) is expected


@pytest.mark.parametrize("text,expected", [
    ("Disk 3 disabled", "*Disk 3 disabled*"),
    # V1 allows no escape inside an entity: close it around the underscore.
    ("Cache pool cache_nvme 92% full", "*Cache pool cache*\\_*nvme 92% full*"),
    ("_x_", "\\_*x*\\_"),
    ("a*b", "*a*\\**b*"),
])
def test_bold_markdown_keeps_every_character_renderable(text, expected):
    assert bold_markdown(text) == expected


def test_headline_is_the_mark_then_the_bold_subject():
    assert headline(Severity.URGENT, "Disk 3 disabled") == "🔴 *Disk 3 disabled*"
    assert headline(Severity.GOOD, "UPS back on mains") == "✅ *UPS back on mains*"


async def test_server_handler_leads_with_the_mark_and_falls_back_when_none_given():
    bot = _bot()
    handler = _server_handler(bot)
    await handler("Cache pool cache_nvme 92% full", "body", "array", severity=Severity.WARNING)
    assert _text(bot.send_message).startswith("⚠️ *Cache pool cache*\\_*nvme 92% full*\n\nbody")

    # A producer that forgot: a recovery still reads as good news.
    await handler("CPU load back to normal", "body", "recovery", loudness=Loudness.SILENT)
    assert _text(bot.send_message).startswith("✅ *CPU load back to normal*")
    for old in ("SERVER ALERT", "UPS ALERT", "RECOVERED"):
        assert all(old not in c.kwargs["text"] for c in bot.send_message.call_args_list)


# -- every producer chooses, from its own facts ------------------------------


async def test_system_monitor_opening_reminder_and_recovery_marks():
    sent = Sent()
    client = MagicMock()
    # CPU usage needs several polls over the line before it alerts; its
    # titles are pinned in test_signal_to_noise.
    hot = {"cpu_temperature": 90.0, "cpu_percent": 5.0, "memory_percent": 97.0}
    cool = {"cpu_temperature": 40.0, "cpu_percent": 5.0, "memory_percent": 10.0}
    client.get_system_metrics = AsyncMock(side_effect=[hot, hot, cool])
    config = UnraidConfig(cpu_temp_threshold=80, cpu_usage_threshold=95, memory_usage_threshold=90)
    monitor = UnraidSystemMonitor(client, config, sent, _mutes())

    await monitor.check_once()
    assert sorted(sent.pairs()) == sorted([
        ("High CPU temperature (90°C)", Severity.WARNING),
        ("Memory critical (97%)", Severity.URGENT),
    ])

    sent.calls.clear()
    _later(monitor._episodes, ALERT_REMINDER_SECONDS + 1)
    await monitor.check_once()
    # Reminders are silent, and keep the mark of the problem they remind of.
    assert {c.loudness for c in sent.calls} == {Loudness.SILENT}
    assert sorted(sent.pairs()) == sorted([
        ("High CPU temperature (90°C)", Severity.WARNING),
        ("Memory critical (97%)", Severity.URGENT),
    ])

    sent.calls.clear()
    await monitor.check_once()
    assert sorted(sent.pairs()) == sorted([
        ("CPU temperature back to normal", Severity.GOOD),
        ("Memory back to normal", Severity.GOOD),
    ])


def _array(parity: dict | None = None, disk: str = "DISK_OK", used: int = 5000, temp: int = 30) -> dict:
    return {
        "state": "STARTED",
        "capacity": {"kilobytes": {"used": used, "total": 10000, "free": 10000 - used}},
        "parities": [{"name": "parity", "temp": 30, "status": "DISK_OK"}],
        "disks": [{"name": "disk1", "temp": temp, "status": disk}],
        "caches": [],
        "parityCheckStatus": parity or {},
    }


async def test_array_monitor_marks_a_fault_a_warning_progress_and_a_clean_finish():
    sent = Sent()
    client = MagicMock()
    client.get_array_status = AsyncMock(side_effect=[
        _array({"status": "RUNNING", "progress": 10, "correcting": True}, disk="DISK_DSBL", used=9500),
        # The disk came back, so only the parity result speaks.
        _array({"status": "COMPLETED", "errors": 0}, used=9500),
    ])
    monitor = ArrayMonitor(client, UnraidConfig(), sent, _mutes())

    await monitor.check_once()
    by_title = {c.title: c for c in sent.calls}
    assert by_title["Disk 1 disabled"].severity is Severity.URGENT
    assert by_title["Disk 1 disabled"].kind == "disk_status"
    assert by_title["Array 95% full"].severity is Severity.WARNING
    assert by_title["Parity operation running"].severity is Severity.INFO

    sent.calls.clear()
    await monitor.check_once()
    assert sent.pairs() == [("Parity operation finished, 0 errors", Severity.GOOD)]


async def test_disk_temperature_episode_marks():
    sent = Sent()
    client = MagicMock()
    client.get_array_status = AsyncMock(side_effect=[_array(temp=55), _array(temp=30)])
    monitor = ArrayMonitor(client, UnraidConfig(disk_temp_threshold=50), sent, _mutes())
    await monitor.check_once()
    await monitor.check_once()
    assert sent.pairs() == [
        ("Disk 1 hot (55°C)", Severity.WARNING),
        ("Disk 1 temperature back to normal", Severity.GOOD),
    ]
    assert sent.calls[0].kind == "disk_temp"


@pytest.mark.parametrize("noun,state,errors,title,severity", [
    ("Parity check", "FAILED", 0, "Parity check failed", Severity.URGENT),
    ("Parity check", "CANCELLED", 0, "Parity check cancelled", Severity.WARNING),
    ("Parity operation", "COMPLETED", 0, "Parity operation finished, 0 errors", Severity.GOOD),
    ("Parity operation", "COMPLETED", "0", "Parity operation finished, 0 errors", Severity.GOOD),
    ("Parity operation", "COMPLETED", 1, "Parity operation finished, 1 error", Severity.WARNING),
    ("Parity operation", "COMPLETED", 12, "Parity operation finished, 12 errors", Severity.WARNING),
    # Null is "not reported": information, not good news.
    ("Parity operation", "COMPLETED", None, "Parity operation finished", Severity.INFO),
])
def test_parity_outcome(noun, state, errors, title, severity):
    assert parity_outcome(noun, state, errors) == (title, severity)


class _QueuedUps:
    target = "127.0.0.1:3493"

    def __init__(self, readings: list[dict[str, str]]) -> None:
        self._readings = list(readings)

    async def fetch(self, ups_name: str | None = None) -> tuple[str, dict[str, str]]:
        return "myups", self._readings.pop(0)


async def test_ups_monitor_marks():
    on_battery = {"ups.status": "OB DISCHRG", "battery.charge": "80", "battery.runtime": "900", "ups.load": "20"}
    online = {"ups.status": "OL", "battery.charge": "100", "battery.runtime": "3600", "ups.load": "20"}
    sent = Sent()
    monitor = UpsMonitor(
        client=_QueuedUps([online, on_battery, online]),  # type: ignore[arg-type]
        config=NutConfig(enabled=True, host="127.0.0.1"),
        on_alert=sent,
        mute_manager=_mutes(),
    )
    for _ in range(3):
        await monitor.check_once()
    assert sent.pairs() == [("UPS on battery", Severity.URGENT), ("UPS back on mains", Severity.GOOD)]


async def test_unraid_availability_marks():
    sent = Sent()
    ladder = UnraidAvailability(sent, _mutes(), threshold=2)
    await ladder.record_failure("system", "boom")
    await ladder.record_failure("system", "boom")
    await ladder.record_success("system")
    assert sent.pairs() == [
        ("Unraid API unavailable", Severity.URGENT),
        ("Unraid API restored", Severity.GOOD),
    ]


@pytest.mark.parametrize("importance,severity", [
    ("INFO", Severity.INFO),
    ("WARNING", Severity.WARNING),
    ("ALERT", Severity.URGENT),
    # Something Unraid adds later is treated as loud, not quiet.
    ("CRITICAL", Severity.URGENT),
])
def test_relayed_notification_mark_follows_its_importance(importance, severity):
    assert notification_severity(importance) is severity


def _calls(path: Path, name: str) -> list[ast.Call]:
    tree = ast.parse(path.read_text())
    return [
        n for n in ast.walk(tree)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == name
    ]


@pytest.mark.parametrize("module", [
    "unraid/monitors/system_monitor.py",
    "unraid/monitors/array_monitor.py",
    "unraid/monitors/availability.py",
    "unraid/monitors/notification_monitor.py",
    "nut/monitor.py",
])
def test_every_server_alert_producer_passes_a_severity(module):
    calls = _calls(SRC / module, "_on_alert")
    assert calls
    assert [c.lineno for c in calls if not any(k.arg == "severity" for k in c.keywords)] == []


# -- disks in words -----------------------------------------------------------


@pytest.mark.parametrize("status,rebuilding,phrase", [
    ("DISK_DSBL", False, "disabled"),
    ("DISK_NP", False, "not present"),
    ("DISK_NP_MISSING", False, "missing"),
    ("DISK_NP_DSBL", False, "disabled and missing"),
    ("DISK_DSBL_NEW", False, "disabled, replacement fitted"),
    ("DISK_INVALID", False, "invalid"),
    ("DISK_INVALID", True, "being rebuilt"),
    ("DISK_WRONG", False, "is the wrong disk"),
    ("DISK_SOMETHING_NEW", False, "status DISK_SOMETHING_NEW"),
])
def test_disk_status_in_words(status, rebuilding, phrase):
    words, meaning = disk_status_words(status, rebuilding)
    assert words == phrase
    assert meaning.endswith(".")


@pytest.mark.parametrize("name,disk_type,label", [
    ("disk3", "data", "Disk 3"),
    ("parity", "parity", "Parity disk"),
    ("parity2", "parity", "Parity disk 2"),
    ("cache", "cache", "Cache disk"),
    ("nvme", "cache", "Cache nvme"),
])
def test_disk_label(name, disk_type, label):
    assert disk_label(name, disk_type) == label


async def test_disk_fault_body_says_it_in_words_and_keeps_the_code():
    sent = Sent()
    client = MagicMock()
    client.get_array_status = AsyncMock(return_value=_array(disk="DISK_DSBL"))
    await ArrayMonitor(client, UnraidConfig(), sent, _mutes()).check_once()
    fault = sent.calls[0]
    assert fault.title == "Disk 1 disabled"
    assert "Status: disabled (`DISK_DSBL`)" in fault.message
    assert "**" not in fault.message


async def test_parity_progress_uses_v1_bold():
    sent = Sent()
    client = MagicMock()
    client.get_array_status = AsyncMock(return_value=_array({"status": "RUNNING", "correcting": True}))
    await ArrayMonitor(client, UnraidConfig(), sent, _mutes()).check_once()
    assert "*not* fully protected" in sent.calls[0].message
    assert "**" not in sent.calls[0].message


# -- 💾 Disks on disk alerts ---------------------------------------------------


@pytest.mark.parametrize("kind,has_disks", [
    ("disk_status", True),
    ("disk_temp", True),
    ("capacity", False),
    (None, False),
])
async def test_disks_button_on_disk_alerts_only(kind, has_disks):
    bot = _bot()
    await _server_handler(bot)("Disk 1 disabled", "body", "array", kind=kind, severity=Severity.URGENT)
    rows = _data(bot.send_message.call_args.kwargs["reply_markup"])
    assert (rows[0] == ["arr_disks"]) is has_disks
    assert ["arr_mute:60", "arr_mute:1440"] in rows


async def test_no_disks_button_without_the_array_handlers():
    bot = _bot()
    await _server_handler(bot, managers=False)(
        "Disk 1 disabled", "body", "array", kind="disk_status", severity=Severity.URGENT,
    )
    assert bot.send_message.call_args.kwargs["reply_markup"] is None


async def test_disks_button_answers_with_a_new_message_and_leaves_the_alert(monkeypatch):
    import src.bot.unraid_commands as unraid_commands

    monkeypatch.setattr(unraid_commands, "format_disks", AsyncMock(return_value="💾 *Disks*\n\nDisk 1: 30°C"))
    msg = _message()
    cb = _callback("arr_disks", msg)
    await disks_view_callback(MagicMock())(cb)
    cb.answer.assert_awaited()
    assert _text(msg.answer).startswith("💾 *Disks*")
    msg.edit_text.assert_not_called()

    monkeypatch.setattr(unraid_commands, "format_disks", AsyncMock(return_value=None))
    msg = _message()
    await disks_view_callback(MagicMock())(_callback("arr_disks", msg))
    assert _text(msg.answer) == "💾 Disk status unavailable."


# -- Memory critical: a mute beneath the Stop buttons ------------------------


async def test_memory_critical_offers_the_system_mute_beneath_stop():
    stats = [
        SimpleNamespace(name="plex", memory_display="9.0GB", memory_bytes=9 << 30),
        SimpleNamespace(name="unraid-api", memory_display="1.0GB", memory_bytes=1 << 30),
    ]
    resources = MagicMock()
    resources.get_all_stats = AsyncMock(return_value=stats)
    bot = _bot()
    await _server_handler(bot, resource_monitor=resources)(
        "Memory critical (97%)", "body", "server", kind="memory",
        loudness=Loudness.URGENT, severity=Severity.URGENT,
    )
    rows = _data(bot.send_message.call_args.kwargs["reply_markup"])
    assert rows[0] == ["mem_kill:plex"]           # protected unraid-api is not offered
    assert rows[1] == ["srv_mute:60", "srv_mute:1440"]


async def test_memory_critical_keeps_the_mute_when_stats_fail():
    resources = MagicMock()
    resources.get_all_stats = AsyncMock(side_effect=RuntimeError("docker gone"))
    bot = _bot()
    await _server_handler(bot, resource_monitor=resources)(
        "Memory critical (97%)", "body", "server", kind="memory", severity=Severity.URGENT,
    )
    rows = _data(bot.send_message.call_args.kwargs["reply_markup"])
    assert rows[0] == ["srv_mute:60", "srv_mute:1440"]


async def test_the_system_mute_really_holds_memory_critical():
    """The button is only honest if srv_mute silences this alert."""
    sent = Sent()
    client = MagicMock()
    client.get_system_metrics = AsyncMock(
        return_value={"cpu_temperature": 40.0, "cpu_percent": 5.0, "memory_percent": 97.0},
    )
    mutes = _mutes(server=True)
    monitor = UnraidSystemMonitor(client, UnraidConfig(memory_usage_threshold=90), sent, mutes)
    await monitor.check_once()
    assert sent.calls == []

    mutes.is_server_muted.return_value = False
    await monitor.check_once()
    assert sent.pairs() == [("Memory critical (97%)", Severity.URGENT)]


# -- UNHEALTHY: Mute 1h and Auto-heal this ------------------------------------


async def _health_keyboard(name: str, offer: HealOffer | None) -> list[list[str]]:
    bot = _bot()
    manager = AlertManager(bot, chat_id=1, heal_offer=offer.applies if offer else None)
    await manager.send_health_alert(name, "unhealthy")
    text = _text(bot.send_message)
    assert text.startswith(f"🏥 *UNHEALTHY:* {escape_markdown(name)}")   # unchanged headline
    return _data(bot.send_message.call_args.kwargs["reply_markup"])


async def test_unhealthy_alert_offers_mute_and_auto_heal():
    rows = await _health_keyboard("plex", HealOffer(AutoHealConfig(containers=["sonarr"])))
    assert ["mute:plex:60", "heal_add:plex"] in rows


@pytest.mark.parametrize("offer", [
    None,                                                               # no Docker controller
    HealOffer(AutoHealConfig(containers=["plex"])),                     # already opted in
    HealOffer(AutoHealConfig(containers=[]), protected=["plex"]),       # protected
    HealOffer(AutoHealConfig(enabled=False, containers=["sonarr"])),    # switched off in config
], ids=["no-offer", "already-on", "protected", "switched-off"])
async def test_unhealthy_alert_hides_auto_heal_when_it_does_not_apply(offer):
    rows = await _health_keyboard("plex", offer)
    flat = [d for row in rows for d in row]
    assert "mute:plex:60" in flat
    assert not any(d.startswith("heal_add:") for d in flat)


async def test_long_names_fit_and_resolve():
    rows = await _health_keyboard(LONG, HealOffer(AutoHealConfig(containers=[])))
    heal = next(d for row in rows for d in row if d.startswith("heal_add:"))
    assert len(heal.encode()) <= 64
    state = ContainerStateManager()
    state.update(ContainerInfo(LONG, "running", "unhealthy", "img", None))
    msg = _message()
    await heal_add_callback(state, HealOffer(AutoHealConfig(containers=[])))(_callback(heal, msg))
    confirm = _data(msg.answer.call_args.kwargs["reply_markup"])[0][0]
    assert len(confirm.encode()) <= 64
    offer = HealOffer(AutoHealConfig(containers=[]))
    await heal_yes_callback(state, offer)(_callback(confirm, _message()))
    assert offer.config.containers == [LONG]


def _sick_state() -> ContainerStateManager:
    state = ContainerStateManager()
    state.update(ContainerInfo("plex", "running", "unhealthy", "img", None))
    state.update(ContainerInfo("sonarr", "running", "healthy", "img", None))
    return state


async def test_auto_heal_this_asks_then_adds_live_and_saves(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"auto_heal": {"enabled": True, "containers": ["sonarr"]}}))
    config = AutoHealConfig(containers=["sonarr"], config_path=str(path))
    controller = MagicMock()
    controller.is_protected = MagicMock(return_value=False)
    healer = AutoHealer(config=config, controller=controller, alert_manager=MagicMock())
    state = _sick_state()
    offer = HealOffer(config)
    assert not healer.is_enabled("plex")

    asked = _message()
    await heal_add_callback(state, offer)(_callback("heal_add:plex", asked))
    assert config.containers == ["sonarr"]          # a question, not the change
    assert "up to 3 times in" in _text(asked.answer)
    assert _data(asked.answer.call_args.kwargs["reply_markup"]) == [["heal_yes:plex", "heal_no"]]

    done = _message()
    await heal_yes_callback(state, offer)(_callback("heal_yes:plex", done))
    assert config.containers == ["sonarr", "plex"]
    assert healer.is_enabled("plex")               # the running healer sees it at once
    assert yaml.safe_load(path.read_text())["auto_heal"]["containers"] == ["sonarr", "plex"]
    text = _text(done.edit_text)
    assert text.startswith("✅ Auto-heal on for *plex*.")
    assert "It is unhealthy now" in text
    assert _data(done.edit_text.call_args.kwargs["reply_markup"]) == [["restart:plex"]]

    # The same Confirm tapped again changes nothing and says why.
    again = _callback("heal_yes:plex", _message())
    await heal_yes_callback(state, offer)(again)
    assert config.containers == ["sonarr", "plex"]
    assert "already on" in again.answer.call_args.args[0]


async def test_auto_heal_this_for_a_healthy_container_has_no_restart_button():
    state = _sick_state()
    state.update(ContainerInfo("plex", "running", "healthy", "img", None))
    done = _message()
    await heal_yes_callback(state, HealOffer(AutoHealConfig(containers=[])))(_callback("heal_yes:plex", done))
    assert "unhealthy now" not in _text(done.edit_text)
    assert done.edit_text.call_args.kwargs["reply_markup"] is None


async def test_auto_heal_this_says_when_config_yaml_could_not_be_written(monkeypatch):
    config = AutoHealConfig(containers=[])

    def broken() -> None:
        raise OSError("read-only file system")

    monkeypatch.setattr(config, "_persist", broken)
    done = _message()
    await heal_yes_callback(_sick_state(), HealOffer(config))(_callback("heal_yes:plex", done))
    assert config.containers == ["plex"]           # live anyway
    assert "until the bot restarts" in _text(done.edit_text)


async def test_auto_heal_this_refuses_a_protected_container():
    config = AutoHealConfig(containers=[])
    offer = HealOffer(config, protected=["plex"])
    asked = _message()
    cb = _callback("heal_add:plex", asked)
    await heal_add_callback(_sick_state(), offer)(cb)
    assert "protected" in cb.answer.call_args.args[0]
    asked.answer.assert_not_called()
    await heal_yes_callback(_sick_state(), offer)(_callback("heal_yes:plex", _message()))
    assert config.containers == []


async def test_auto_heal_cancel_leaves_the_list():
    config = AutoHealConfig(containers=["sonarr"])
    msg = _message()
    await heal_no_callback()(_callback("heal_no", msg))
    assert _text(msg.edit_text) == "Auto-heal left as it was."
    assert config.containers == ["sonarr"]


# -- copy ---------------------------------------------------------------------


async def test_log_error_alert_has_no_logs_command_line():
    bot = _bot()
    await AlertManager(bot, chat_id=1).send_log_error_alert("plex", "ERROR boom", suppressed_count=0)
    text = _text(bot.send_message)
    assert text.startswith("⚠️ *ERRORS IN:* plex")
    assert "/logs" not in text


async def test_container_mute_reply_says_crashes_are_silenced_too(tmp_path):
    state = ContainerStateManager()
    state.update(ContainerInfo("plex", "running", None, "img", None))
    msg = _message()
    await mute_callback(state, MuteManager(json_path=str(tmp_path / "mutes.json")))(_callback("mute:plex:60", msg))
    text = _text(msg.answer)
    assert "Muted *plex*" in text
    assert "crashes included" in text
