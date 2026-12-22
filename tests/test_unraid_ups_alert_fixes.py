"""Round-1 council fixes to the Unraid, UPS and episode alerts.

Each test starts from the state that went wrong: two pools with equal
numbers, a pool whose members drift under writes, an array alert already
open when a poll comes back incomplete, an early unmute minutes into an
episode, good news going out through the real alert handler, a container
called ``my_app``. Cache payloads follow the live server's ``array.caches``
shape (one entry per pool device, fsSize/fsUsed in KiB).
"""

import copy
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.alerts.episodes import Notice
from src.alerts.loudness import Loudness
from src.alerts.manager import ChatIdStore
from src.alerts.server_mute_manager import ServerMuteManager
from src.alerts.severity import Severity
from src.bot.unraid_commands import (
    format_disks,
    format_server_detailed,
    mute_array_command,
    mute_server_command,
    rearm_unmuted,
)
from src.config import NutConfig, UnraidConfig
from src.constants import ALERT_KIND_MEMORY, ALERT_REMINDER_SECONDS
from src.monitor_callbacks import make_server_alert_handler
from src.monitors.resource_monitor import ContainerStats
from src.nut.client import NutUnavailable
from src.nut.monitor import UpsMonitor
from src.unraid.monitors.array_monitor import ArrayMonitor, cache_pools, pool_name
from src.unraid.monitors.availability import UnraidAvailability
from src.unraid.monitors.system_monitor import UnraidSystemMonitor
from src.utils.formatting import escape_markdown

POOL_KIB = 999_715_459  # the live server's cache pool fsSize


def _device(name: str, pct: float, *, size: int = POOL_KIB, drift: int = 0, **extra: Any) -> dict[str, Any]:
    used = int(size * pct / 100) + drift
    return {
        "name": name, "status": "DISK_OK", "type": "CACHE", "temp": 33,
        "fsSize": size, "fsUsed": used, "fsFree": size - used, **extra,
    }


def _array(caches: list[dict[str, Any]], *, used: Any = "1", total: Any = "1000000") -> dict[str, Any]:
    kilobytes: dict[str, Any] = {"free": "0"}
    if used is not None:
        kilobytes["used"] = used
    if total is not None:
        kilobytes["total"] = total
    return {
        "state": "STARTED", "capacity": {"kilobytes": kilobytes},
        "caches": caches, "disks": [], "parities": [],
    }


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Sent:
    def __init__(self) -> None:
        self.alerts: list[SimpleNamespace] = []

    async def __call__(self, title: str, message: str, alert_type: str, kind: str | None = None,
                       loudness: Any = None, severity: Any = None) -> bool:
        self.alerts.append(SimpleNamespace(
            title=title, message=message, alert_type=alert_type, kind=kind, severity=severity,
        ))
        return True

    @property
    def titles(self) -> list[str]:
        return [a.title for a in self.alerts]


def _mutes() -> MagicMock:
    mutes = MagicMock()
    mutes.is_server_muted.return_value = False
    mutes.is_array_muted.return_value = False
    mutes.is_ups_muted.return_value = False
    return mutes


def _array_monitor(readings: list[dict[str, Any]], mutes: Any = None) -> tuple[ArrayMonitor, Sent, Clock]:
    client = MagicMock()
    client.get_array_status = AsyncMock(side_effect=readings)
    sent = Sent()
    monitor = ArrayMonitor(client, UnraidConfig(), sent, mutes or _mutes())
    clock = Clock()
    monitor._episodes.clock = clock
    return monitor, sent, clock


# -- B1: a cache pool is its name, not its numbers ----------------------------


def test_pool_name_drops_the_slot_number():
    assert pool_name("cache") == "cache"
    assert pool_name("cache2") == "cache"
    assert pool_name("cache_nvme3") == "cache_nvme"
    # Nothing left after the digits: keep the name rather than invent one.
    assert pool_name("2") == "2"


async def test_two_pools_with_identical_numbers_are_two_pools():
    caches = [_device("cache", 95), _device("downloads", 95)]
    assert [p.name for p in cache_pools(caches)] == ["cache", "downloads"]

    monitor, sent, _ = _array_monitor([_array(caches)])
    await monitor.check_once()
    assert sent.titles == ["Cache pool cache 95% full", "Cache pool downloads 95% full"]


async def test_members_drifting_under_writes_stay_one_pool_and_one_episode():
    """4 KiB apart used to split the pool in two: a duplicate alert, and an
    episode keyed on the second device that never closed."""
    readings = [
        _array([_device("cache", 95), _device("cache2", 95, drift=4)]),
        _array([_device("cache", 95, drift=8), _device("cache2", 95)]),
        _array([_device("cache", 20), _device("cache2", 20, drift=4)]),
    ]
    pools = cache_pools(readings[0]["caches"])
    assert [(p.name, p.devices) for p in pools] == [("cache", ("cache", "cache2"))]
    # The fuller member speaks for the pool.
    assert pools[0].used_kib == int(POOL_KIB * 0.95) + 4

    monitor, sent, _ = _array_monitor(readings)
    for _ in readings:
        await monitor.check_once()
    assert sent.titles == ["Cache pool cache 95% full", "Cache pool cache back to normal"]
    assert monitor._episodes.open_keys() == []


async def test_reordered_members_keep_the_name_and_the_episode():
    forward = _array([_device("cache", 95), _device("cache2", 95)])
    reverse = _array([_device("cache2", 95), _device("cache", 95)])
    assert [p.name for p in cache_pools(reverse["caches"])] == ["cache"]

    monitor, sent, _ = _array_monitor([forward, reverse, forward])
    for _ in range(3):
        await monitor.check_once()
    assert sent.titles == ["Cache pool cache 95% full"]
    assert monitor._episodes.open_keys() == ["cache:cache"]


def _detailed_source(array: dict[str, Any]) -> MagicMock:
    source = MagicMock()
    source.get_array_status = AsyncMock(return_value=array)
    source.get_current_metrics = AsyncMock(return_value={
        "cpu_percent": 5.0, "memory_percent": 40.0, "uptime": "",
    })
    return source


async def test_server_detailed_shows_one_line_per_pool_whatever_the_order():
    array = _array([
        _device("cache2", 54, temp=41, status="DISK_DSBL"),
        _device("cache", 54),
    ])
    text = await format_server_detailed(_detailed_source(array))
    assert text is not None
    pool_lines = [ln for ln in text.splitlines() if ln.startswith("*Cache")]
    # Named after the pool, hottest member's temperature, and the fault on
    # cache2 is not hidden behind cache: the line names the member at fault.
    assert pool_lines == ["*Cache:* 515/953 GB (54%) • 41°C • Cache disk 2 disabled (DSBL)"]


# -- B2: an incomplete capacity reading is no reading --------------------------


@pytest.mark.parametrize("incomplete", [
    {"used": None},            # "used" absent from the reply
    {"total": None},           # "total" absent
    {"used": "not a number"},  # junk
])
async def test_incomplete_capacity_poll_sends_no_false_recovery(incomplete):
    full = _array([], used="920000", total="1000000")
    gap = _array([], **{"used": "920000", "total": "1000000", **incomplete})
    monitor, sent, _ = _array_monitor([full, gap, full])
    for _ in range(3):
        await monitor.check_once()
    assert sent.titles == ["Array 92% full"]
    assert monitor._episodes.is_open("array:capacity")


async def test_a_pool_without_a_reading_holds_its_episode():
    """fs_usage() already returns None for a missing fsUsed; the pool is
    skipped for that poll, never read as empty."""
    full = _array([_device("cache", 95)])
    gap = copy.deepcopy(full)
    del gap["caches"][0]["fsUsed"]
    monitor, sent, _ = _array_monitor([full, gap, full])
    for _ in range(3):
        await monitor.check_once()
    assert sent.titles == ["Cache pool cache 95% full"]


# -- B3: "Still over after 0h" -------------------------------------------------


@pytest.mark.parametrize("seconds,expected", [
    (0, "1 min"),
    (59, "1 min"),
    (120, "2 min"),
    (25 * 60 + 30, "25 min"),
    (3600, "1h"),
    (90 * 60, "1h 30 min"),
    (ALERT_REMINDER_SECONDS + 1, "6h"),
])
def test_open_for_is_readable_and_never_zero_hours(seconds, expected):
    assert Notice(reminder=True, open_seconds=seconds).open_for == expected


def _system_monitor(temp: float) -> tuple[UnraidSystemMonitor, Sent, Any]:
    client = MagicMock()
    client.get_system_metrics = AsyncMock(return_value={
        "cpu_temperature": temp, "cpu_percent": 5.0, "memory_percent": 40.0,
        "memory_used": 0, "memory_total": 0,
    })
    sent = Sent()
    monitor = UnraidSystemMonitor(client, UnraidConfig(cpu_temp_threshold=80), sent, _mutes())
    return monitor, sent, monitor._episodes


def _array_site(payload: dict[str, Any]) -> Any:
    def build() -> tuple[ArrayMonitor, Sent, Any]:
        monitor, sent, _ = _array_monitor([copy.deepcopy(payload) for _ in range(4)])
        return monitor, sent, monitor._episodes
    return build


class _Ups:
    target = "127.0.0.1:3493"

    async def fetch(self, ups_name: str | None = None) -> tuple[str, dict[str, str]]:
        return "myups", {"ups.status": "OL", "battery.charge": "100", "ups.load": "95"}


def _ups_monitor() -> tuple[UpsMonitor, Sent, Any]:
    sent = Sent()
    monitor = UpsMonitor(
        client=_Ups(),  # type: ignore[arg-type]
        config=NutConfig(enabled=True, host="127.0.0.1"), on_alert=sent, mute_manager=_mutes(),
    )
    return monitor, sent, monitor._episodes


_HOT_DISK = _array([])
_HOT_DISK["disks"] = [{"name": "disk1", "temp": 60, "status": "DISK_OK"}]

# The five reminder bodies: system, array capacity, cache pool, disk temp, UPS load.
_SITES = {
    "system": lambda: _system_monitor(95),
    "array": _array_site(_array([], used="920000", total="1000000")),
    "cache": _array_site(_array([_device("cache", 95)])),
    "disk_temp": _array_site(_HOT_DISK),
    "ups_load": _ups_monitor,
}


@pytest.mark.parametrize("site", list(_SITES))
async def test_early_unmute_says_minutes_not_zero_hours(site):
    monitor, sent, episodes = _SITES[site]()
    clock = Clock()
    episodes.clock = clock
    await monitor.check_once()
    clock.now += 120
    monitor.clear_alert_state()  # what an early unmute does
    await monitor.check_once()
    assert len(sent.alerts) == 2, sent.titles
    assert "after 2 min." in sent.alerts[1].message
    assert "0h" not in sent.alerts[1].message


@pytest.mark.parametrize("site", list(_SITES))
async def test_six_hour_reminder_still_says_six_hours(site):
    monitor, sent, episodes = _SITES[site]()
    clock = Clock()
    episodes.clock = clock
    await monitor.check_once()
    clock.now += ALERT_REMINDER_SECONDS + 1
    await monitor.check_once()
    assert len(sent.alerts) == 2, sent.titles
    assert "after 6h." in sent.alerts[1].message


async def test_early_unmute_through_the_real_mute_store(tmp_path):
    mutes = ServerMuteManager(json_path=str(tmp_path / "server_mutes.json"))
    monitor, sent, clock = _array_monitor([_array([_device("cache", 95)])] * 3, mutes=mutes)
    await monitor.check_once()
    mutes.mute_array(timedelta(hours=1))
    clock.now += 120
    await monitor.check_once()  # muted: skipped
    assert mutes.unmute_array()
    rearm_unmuted(("array",), monitor)
    await monitor.check_once()
    assert sent.titles == ["Cache pool cache 95% full"] * 2
    assert "Still over after 2 min." in sent.alerts[1].message


# -- B4: good news carries no Mute buttons -------------------------------------


class _Bot:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.send_message = AsyncMock(side_effect=self._record)

    async def _record(self, **kwargs: Any) -> None:
        self.sent.append(kwargs)

    def markup_for(self, title: str) -> Any:
        return next(m["reply_markup"] for m in self.sent if title in m["text"])


def _handler(bot: _Bot, *, resource_monitor: Any = None) -> Any:
    store = ChatIdStore()
    store.set_chat_id(1)
    return make_server_alert_handler(
        store, bot, SimpleNamespace(protected_containers=[]), escape_markdown,  # type: ignore[arg-type]
        [resource_monitor], array_mute_manager=MagicMock(), server_mute_manager=MagicMock(),
        unraid_config=UnraidConfig(),
    )


def _rows(markup: Any) -> list[list[str]]:
    return [[b.callback_data for b in row] for row in markup.inline_keyboard]


class _QueuedUps:
    target = "127.0.0.1:3493"

    def __init__(self, readings: list[Any]) -> None:
        self._readings = readings

    async def fetch(self, ups_name: str | None = None) -> tuple[str, dict[str, str]]:
        item = self._readings.pop(0)
        if isinstance(item, Exception):
            raise item
        return "myups", item


_ONLINE = {"ups.status": "OL", "battery.charge": "100", "battery.runtime": "3600", "ups.load": "20"}
_ON_BATTERY = {"ups.status": "OB DISCHRG", "battery.charge": "80", "battery.runtime": "900", "ups.load": "20"}


async def test_ups_back_on_mains_has_no_mute_row_but_on_battery_does():
    bot = _Bot()
    monitor = UpsMonitor(
        client=_QueuedUps([_ONLINE, _ON_BATTERY, _ONLINE]),  # type: ignore[arg-type]
        config=NutConfig(enabled=True, host="127.0.0.1"), on_alert=_handler(bot), mute_manager=_mutes(),
    )
    for _ in range(3):
        await monitor.check_once()
    assert ["ups_mute:60", "ups_mute:1440"] in _rows(bot.markup_for("UPS on battery"))
    assert bot.markup_for("UPS back on mains") is None


async def test_ups_monitoring_restored_has_no_mute_row_but_unavailable_does():
    bot = _Bot()
    readings: list[Any] = [_ONLINE, *[NutUnavailable("gone")] * 3, _ONLINE]
    monitor = UpsMonitor(
        client=_QueuedUps(readings),  # type: ignore[arg-type]
        config=NutConfig(enabled=True, host="127.0.0.1"), on_alert=_handler(bot), mute_manager=_mutes(),
    )
    for _ in range(5):
        await monitor.check_once()
    assert ["ups_mute:60", "ups_mute:1440"] in _rows(bot.markup_for("UPS monitoring unavailable"))
    assert bot.markup_for("UPS monitoring restored") is None


async def test_unraid_api_restored_has_no_mute_row_but_unavailable_does():
    bot = _Bot()
    ladder = UnraidAvailability(_handler(bot), _mutes(), threshold=2)
    await ladder.record_failure("system", "boom")
    await ladder.record_failure("system", "boom")
    await ladder.record_success("system")
    assert ["srv_mute:60", "srv_mute:1440"] in _rows(bot.markup_for("Unraid API unavailable"))
    assert bot.markup_for("Unraid API restored") is None


async def test_clean_parity_finish_has_no_mute_row_but_a_failed_one_does():
    def array(parity: dict[str, Any]) -> dict[str, Any]:
        return {**_array([]), "parityCheckStatus": parity}

    for end, title, has_mute in [
        ({"status": "COMPLETED", "errors": 0}, "Parity operation finished, 0 errors", False),
        ({"status": "FAILED", "errors": 3}, "Parity operation failed", True),
    ]:
        bot = _Bot()
        client = MagicMock()
        client.get_array_status = AsyncMock(side_effect=[
            array({"status": "RUNNING", "progress": 10, "correcting": True}), array(end),
        ])
        monitor = ArrayMonitor(client, UnraidConfig(), _handler(bot), _mutes())
        await monitor.check_once()
        await monitor.check_once()
        # Progress is information, not good news: it keeps its mute.
        assert ["arr_mute:60", "arr_mute:1440"] in _rows(bot.markup_for("Parity operation running"))
        markup = bot.markup_for(title)
        if has_mute:
            assert ["arr_mute:60", "arr_mute:1440"] in _rows(markup)
        else:
            assert markup is None


# -- B5: a UPS that never answered ---------------------------------------------


async def test_has_answered_only_after_a_successful_poll():
    monitor = UpsMonitor(
        client=_QueuedUps([NutUnavailable("refused")] * 3 + [_ONLINE, NutUnavailable("gone")]),  # type: ignore[arg-type]
        config=NutConfig(enabled=True, host="127.0.0.1"), on_alert=Sent(), mute_manager=_mutes(),
    )
    assert monitor.has_answered is False
    for _ in range(3):
        await monitor.check_once()
    assert monitor.has_polled and monitor.has_answered is False
    await monitor.check_once()
    assert monitor.has_answered is True
    # Losing it later does not make it a no-UPS install.
    await monitor.check_once()
    assert monitor.has_answered is True


# -- B6: container names in "Top memory" ---------------------------------------


async def test_top_memory_names_are_escaped():
    stats = [
        ContainerStats(name="my_app", cpu_percent=1, memory_percent=50,
                       memory_bytes=4 * 1024**3, memory_limit=8 * 1024**3),
        ContainerStats(name="plex", cpu_percent=1, memory_percent=10,
                       memory_bytes=1024**3, memory_limit=8 * 1024**3),
    ]
    resources = MagicMock()
    resources.get_memory_usage = AsyncMock(return_value=stats)
    bot = _Bot()
    await _handler(bot, resource_monitor=resources)(
        "Memory critical (95%)", "body", "server", kind=ALERT_KIND_MEMORY,
        loudness=Loudness.URGENT, severity=Severity.URGENT,
    )
    text = bot.sent[0]["text"]
    assert "Top memory: my\\_app (4.0GB), plex (1.0GB)" in text
    # Button labels are not Markdown and keep the real name.
    labels = [b.text for row in bot.sent[0]["reply_markup"].inline_keyboard for b in row]
    assert "⏹ Stop my_app (4.0GB)" in labels


# -- B7: commands outside code spans so they can be tapped ---------------------


def _command(text: str) -> MagicMock:
    message = MagicMock()
    message.text = text
    message.answer = AsyncMock()
    return message


@pytest.mark.parametrize("factory,mute,command", [
    (mute_server_command, "/mute_server 2h", "unmute_server"),
    (mute_array_command, "/mute_array 2h", "unmute_array"),
])
async def test_unmute_hint_is_a_tappable_command(tmp_path, factory, mute, command):
    message = _command(mute)
    await factory(ServerMuteManager(json_path=str(tmp_path / "m.json")))(message)
    text = message.answer.call_args.args[0]
    assert message.answer.call_args.kwargs["parse_mode"] == "Markdown"
    # Telegram renders \_ as _, and a bare /command is a bot_command entity.
    assert f"Use /{command.replace('_', chr(92) + '_')} to unmute early." in text
    assert f"`/{command}`" not in text


# -- B8 and B9: names in bold, the Disks view in the alert's words -------------


async def test_server_detailed_bolds_a_pool_name_with_an_underscore():
    text = await format_server_detailed(_detailed_source(_array([_device("cache_nvme", 54)])))
    assert text is not None
    # Markdown V1 allows no escape inside bold: split around the underscore.
    assert "*Cache*\\_*Nvme:* 515/953 GB (54%)" in text
    assert "*Cache\\_Nvme:*" not in text


async def test_disks_view_names_a_fault_as_the_alert_does():
    array = _array([])
    array["disks"] = [
        {"name": "disk3", "status": "DISK_DSBL", "size": 4 * 1024**3},
        {"name": "disk4", "status": "DISK_NP_MISSING"},
    ]
    text = await format_disks(_detailed_source(array))
    assert text is not None
    title, _ = ArrayMonitor._disk_fault("Data Disk", "disk3", "DISK_DSBL")
    assert title == "Disk 3 disabled"
    assert "  🔴 Disk 3: 4.0TB • disabled (DSBL)" in text
    # The code carries an underscore; escaped, so the reply keeps its Markdown.
    assert "  🔴 Disk 4: missing (NP\\_MISSING)" in text
