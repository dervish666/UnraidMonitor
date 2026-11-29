"""Array capacity, cache pools and disk temperature on episodes; explicit-kind
buttons; re-arm when a mute ends by expiry as well as by an early unmute.

The cache payloads below are shaped like a live server's ``array`` reply
(2026-11, one single-device pool ``cache`` at 53.5%): one entry per pool
device, fsSize/fsUsed/fsFree in KiB.
"""

import copy
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import yaml

from src.alerts.manager import ChatIdStore
from src.alerts.server_mute_manager import ServerMuteManager
from src.bot.alert_callbacks import array_set_threshold_callback, array_threshold_callback
from src.bot.unraid_commands import format_disks, format_server_detailed, rearm_unmuted
from src.config import NutConfig, UnraidConfig
from src.constants import ALERT_REMINDER_SECONDS
from src.monitor_callbacks import make_server_alert_handler
from src.nut.monitor import UpsMonitor
from src.unraid.monitors.array_monitor import ArrayMonitor, cache_pools
from src.unraid.monitors.system_monitor import UnraidSystemMonitor
from src.utils.formatting import escape_markdown

LIVE_ARRAY: dict[str, Any] = {
    "state": "STARTED",
    "capacity": {"kilobytes": {"free": "5885820655", "used": "38106441723", "total": "43992262376"}},
    "caches": [{
        "name": "cache", "size": 976761560, "temp": 33, "status": "DISK_OK", "type": "CACHE",
        "fsSize": 999715459, "fsFree": 464367108, "fsUsed": 535348351,
    }],
    "disks": [
        {"name": "disk1", "status": "DISK_OK", "fsSize": 7999426171, "fsUsed": 7491339788},
        {"name": "disk2", "status": "DISK_OK", "fsSize": 7999426171, "fsUsed": 7006933602},
        {"name": "disk3", "status": "DISK_OK", "fsSize": 5999038075, "fsUsed": 5228283015},
    ],
    "parities": [],
}
POOL_KIB = 999715459


def _with_cache_pct(pct: float, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    data = copy.deepcopy(payload or LIVE_ARRAY)
    for device in data["caches"]:
        device["fsUsed"] = int(POOL_KIB * pct / 100)
        device["fsFree"] = POOL_KIB - device["fsUsed"]
    return data


def _with_array_pct(pct: float) -> dict[str, Any]:
    data = copy.deepcopy(LIVE_ARRAY)
    data["caches"] = []
    data["disks"] = []
    data["capacity"] = {"kilobytes": {"used": str(int(10_000 * pct)), "total": "1000000"}}
    return data


class Sent:
    def __init__(self) -> None:
        self.alerts: list[dict[str, Any]] = []
        self.results: list[bool] = []

    async def __call__(
        self, title: str, message: str, alert_type: str, kind: str | None = None, loudness: Any = None,
        severity: Any = None,
    ) -> bool:
        self.alerts.append({"title": title, "message": message, "alert_type": alert_type, "kind": kind})
        return self.results.pop(0) if self.results else True

    @property
    def titles(self) -> list[str]:
        return [a["title"] for a in self.alerts]


class Mutes:
    def __init__(self) -> None:
        self.array = False
        self.server = False

    def is_array_muted(self) -> bool:
        return self.array

    def is_server_muted(self) -> bool:
        return self.server

    def is_ups_muted(self) -> bool:
        return False


def _config() -> UnraidConfig:
    # The live array sits at 86.6%, over the default 85%: keep the array
    # alert out of the cache and disk tests.
    return UnraidConfig(array_usage_threshold=95)


def _array_monitor(readings: list[dict[str, Any]], config: UnraidConfig | None = None,
                   mutes: Any = None) -> tuple[ArrayMonitor, Sent]:
    client = MagicMock()
    client.get_array_status = AsyncMock(side_effect=readings)
    sent = Sent()
    monitor = ArrayMonitor(client, config or _config(), sent, mutes or Mutes())
    return monitor, sent


def _later(monitor: Any, seconds: float) -> None:
    later = monitor._episodes.clock() + seconds
    monitor._episodes.clock = lambda: later


# -- Array capacity ------------------------------------------------------------


async def test_array_capacity_hovering_on_the_line_alerts_once():
    """It used to re-arm the moment usage dipped to the threshold, so 85.1 /
    84.9 / 85.1 paged twice. Now it closes 5 points under (80%)."""
    readings = [_with_array_pct(p) for p in (85.1, 84.9, 85.1, 81, 86, 80.5)]
    monitor, sent = _array_monitor(readings, config=UnraidConfig())
    for _ in readings:
        await monitor.check_once()
    assert sent.titles == ["Array 85% full"]
    assert sent.alerts[0]["kind"] == "capacity"


async def test_array_capacity_reminds_after_six_hours_then_recovers_once():
    readings = [_with_array_pct(p) for p in (90, 90, 90, 90, 79, 79)]
    monitor, sent = _array_monitor(readings, config=UnraidConfig())
    await monitor.check_once()
    await monitor.check_once()
    _later(monitor, ALERT_REMINDER_SECONDS + 1)
    await monitor.check_once()
    await monitor.check_once()
    await monitor.check_once()
    await monitor.check_once()
    assert sent.titles == [
        "Array 90% full", "Array 90% full", "Array usage back to normal",
    ]
    assert "Still over after 6h" in sent.alerts[1]["message"]
    assert sent.alerts[2]["alert_type"] == "recovery"


async def test_array_capacity_alert_lost_to_an_outage_is_retried():
    readings = [_with_array_pct(p) for p in (90, 90, 90, 79, 79)]
    monitor, sent = _array_monitor(readings, config=UnraidConfig())
    sent.results = [False, True, False, True]
    for _ in readings:
        await monitor.check_once()
    # failed alert, alert, held, failed recovery, recovery
    assert sent.titles == [
        "Array 90% full", "Array 90% full",
        "Array usage back to normal", "Array usage back to normal",
    ]


# -- Cache pools -----------------------------------------------------------------


async def test_live_payload_alerts_on_the_array_total_only():
    """Default thresholds: the array (86.6%) alerts; the 53.5% pool and the
    data disks at 87-94% (fill-up allocation) do not."""
    monitor, sent = _array_monitor([LIVE_ARRAY], config=UnraidConfig())
    await monitor.check_once()
    assert [a["kind"] for a in sent.alerts] == ["capacity"]


async def test_a_full_pool_alerts_once():
    monitor, sent = _array_monitor([LIVE_ARRAY, _with_cache_pct(92), _with_cache_pct(93)])
    await monitor.check_once()
    assert sent.alerts == []

    await monitor.check_once()
    await monitor.check_once()
    assert sent.titles == ["Cache pool cache 92% full"]
    alert = sent.alerts[0]
    assert alert["kind"] == "cache_usage" and alert["alert_type"] == "array"
    assert "Pool: cache" in alert["message"]
    assert "Usage: 92.0% (threshold: 85%)" in alert["message"]
    assert "/953 GB" in alert["message"] and "GB free" in alert["message"]


async def test_cache_pool_episode_recovers_once_after_the_mover_runs():
    readings = [_with_cache_pct(p) for p in (90, 82, 88, 20, 20)]
    monitor, sent = _array_monitor(readings)
    for _ in readings:
        await monitor.check_once()
    assert sent.titles == ["Cache pool cache 90% full", "Cache pool cache back to normal"]


async def test_cache_pool_threshold_is_read_live():
    config = _config()
    monitor, sent = _array_monitor([_with_cache_pct(88), _with_cache_pct(88)], config=config)
    config.cache_usage_threshold = 95
    await monitor.check_once()
    assert sent.alerts == []
    config.cache_usage_threshold = 85
    await monitor.check_once()
    assert sent.titles == ["Cache pool cache 88% full"]


async def test_multi_device_pool_alerts_once_naming_the_first_device():
    payload = copy.deepcopy(LIVE_ARRAY)
    first = payload["caches"][0]
    payload["caches"] = [
        {**first, "name": "cache"},
        {**first, "name": "cache2", "temp": 35},
        # A second pool with its own filesystem.
        {"name": "nvme", "status": "DISK_OK", "fsSize": 1_000_000, "fsUsed": 950_000, "fsFree": 50_000},
        # No filesystem reading: skipped, never "0% used".
        {"name": "fast", "status": "DISK_OK", "fsSize": None, "fsUsed": None},
        {"name": "empty", "status": "DISK_OK", "fsSize": 0, "fsUsed": 0},
    ]
    payload = _with_cache_pct(95, payload)
    # _with_cache_pct rewrote nvme too; give it back its own numbers.
    payload["caches"][2].update(fsSize=1_000_000, fsUsed=950_000, fsFree=50_000)
    payload["caches"][3].update(fsSize=None, fsUsed=None)
    payload["caches"][4].update(fsSize=0, fsUsed=0)

    pools = cache_pools(payload["caches"])
    assert [(p.name, p.devices) for p in pools] == [("cache", ("cache", "cache2")), ("nvme", ("nvme",))]

    monitor, sent = _array_monitor([payload, payload])
    await monitor.check_once()
    await monitor.check_once()
    pool_alerts = [a for a in sent.alerts if a["kind"] == "cache_usage"]
    assert [a["message"].splitlines()[0] for a in pool_alerts] == ["Pool: cache", "Pool: nvme"]


async def test_pool_name_with_markdown_characters_is_escaped():
    payload = _with_cache_pct(95)
    payload["caches"][0]["name"] = "cache_nvme"
    monitor, sent = _array_monitor([payload])
    await monitor.check_once()
    assert "Pool: cache\\_nvme" in sent.alerts[0]["message"]


# -- Disk temperature ------------------------------------------------------------


async def test_disk_temperature_reminder_and_recovery():
    def disk(temp: int) -> dict[str, Any]:
        data = copy.deepcopy(LIVE_ARRAY)
        data["caches"] = []
        data["disks"] = [{"name": "disk1", "temp": temp, "status": "DISK_OK"}]
        return data

    readings = [disk(t) for t in (55, 55, 55, 47, 45)]
    monitor, sent = _array_monitor(readings)
    await monitor.check_once()
    await monitor.check_once()
    _later(monitor, ALERT_REMINDER_SECONDS + 1)
    await monitor.check_once()
    await monitor.check_once()
    await monitor.check_once()
    assert sent.titles == [
        "Disk 1 hot (55°C)", "Disk 1 hot (55°C)",
        "Disk 1 temperature back to normal",
    ]
    assert sent.alerts[0]["kind"] == "disk_temp"
    assert "Still hot after 6h" in sent.alerts[1]["message"]


# -- Re-arm on mute expiry and early unmute -------------------------------------


def _expire(mutes: ServerMuteManager, category: str) -> None:
    """Move a mute's expiry into the past, as the clock would."""
    mutes._mutes[category] = datetime.now() - timedelta(seconds=1)


async def test_array_mute_expiry_reannounces_a_pool_still_full(tmp_path):
    mutes = ServerMuteManager(json_path=str(tmp_path / "server_mutes.json"))
    monitor, sent = _array_monitor([_with_cache_pct(95)] * 4, mutes=mutes)
    await monitor.check_once()
    mutes.mute_array(timedelta(hours=1))
    await monitor.check_once()  # muted
    _expire(mutes, "array")
    await monitor.check_once()  # first poll after expiry
    await monitor.check_once()  # and only once
    assert sent.titles == ["Cache pool cache 95% full"] * 2
    assert "Still over after" in sent.alerts[1]["message"]


async def test_array_mute_expiry_closes_an_episode_that_ended_under_it(tmp_path):
    mutes = ServerMuteManager(json_path=str(tmp_path / "server_mutes.json"))
    monitor, sent = _array_monitor(
        [_with_cache_pct(95), _with_cache_pct(95), _with_cache_pct(20)], mutes=mutes,
    )
    await monitor.check_once()
    mutes.mute_array(timedelta(hours=1))
    await monitor.check_once()
    _expire(mutes, "array")
    await monitor.check_once()
    assert sent.titles == ["Cache pool cache 95% full", "Cache pool cache back to normal"]


def _system_monitor(mutes: Any, temps: list[float]) -> tuple[UnraidSystemMonitor, Sent]:
    client = MagicMock()
    client.get_system_metrics = AsyncMock(side_effect=[
        {"cpu_percent": 10.0, "memory_percent": 40.0, "memory_used": 0, "memory_total": 0,
         "cpu_temperature": t}
        for t in temps
    ])
    sent = Sent()
    return UnraidSystemMonitor(client, UnraidConfig(), sent, mutes), sent


async def test_early_system_unmute_reannounces_a_cpu_still_hot(tmp_path):
    mutes = ServerMuteManager(json_path=str(tmp_path / "server_mutes.json"))
    monitor, sent = _system_monitor(mutes, [90, 90, 90, 90])
    await monitor.check_once()
    mutes.mute_system(timedelta(hours=2))
    await monitor.check_once()
    assert mutes.unmute_system()
    rearm_unmuted(("server",), system_monitor=monitor)
    await monitor.check_once()
    await monitor.check_once()
    assert sent.titles == ["High CPU temperature (90°C)", "High CPU temperature (90°C)"]
    assert sent.alerts[1]["kind"] == "cpu_temp"


async def test_system_mute_expiry_reannounces_without_any_command(tmp_path):
    mutes = ServerMuteManager(json_path=str(tmp_path / "server_mutes.json"))
    monitor, sent = _system_monitor(mutes, [90, 90, 90])
    await monitor.check_once()
    mutes.mute_server(timedelta(hours=2))
    await monitor.check_once()
    _expire(mutes, "server")
    await monitor.check_once()
    assert sent.titles == ["High CPU temperature (90°C)", "High CPU temperature (90°C)"]


async def test_a_mute_no_poll_saw_rearms_nothing(tmp_path):
    """Nothing was skipped, so the open episode keeps its reminder timer."""
    mutes = ServerMuteManager(json_path=str(tmp_path / "server_mutes.json"))
    monitor, sent = _system_monitor(mutes, [90, 90])
    await monitor.check_once()
    mutes.mute_system(timedelta(hours=1))
    mutes.unmute_system()
    await monitor.check_once()
    assert sent.titles == ["High CPU temperature (90°C)"]


class _Ups:
    target = "127.0.0.1:3493"

    async def fetch(self, ups_name: str | None = None) -> tuple[str, dict[str, str]]:
        return "ups", {"ups.status": "OL", "ups.load": "95", "battery.charge": "100"}


async def test_ups_mute_expiry_reannounces_a_load_still_high(tmp_path):
    mutes = ServerMuteManager(json_path=str(tmp_path / "server_mutes.json"))
    sent = Sent()
    ups = UpsMonitor(_Ups(), NutConfig(enabled=True, host="x"), sent, mutes)  # type: ignore[arg-type]
    await ups.check_once()
    mutes.mute_ups(timedelta(hours=1))
    await ups.check_once()
    _expire(mutes, "ups")
    await ups.check_once()
    await ups.check_once()
    assert sent.titles == ["UPS load high (95%)", "UPS load high (95%)"]
    assert "Still high after" in sent.alerts[1]["message"]


# -- Buttons keyed on the alert's kind, end to end ------------------------------


def _handler(tmp_path, unraid_config: UnraidConfig) -> tuple[Any, MagicMock]:
    bot = MagicMock()
    bot.send_message = AsyncMock()
    store = ChatIdStore()
    store.set_chat_id(1)
    mutes = ServerMuteManager(json_path=str(tmp_path / "srv.json"))
    handler = make_server_alert_handler(
        store, bot, SimpleNamespace(protected_containers=[]), escape_markdown, [None],
        array_mute_manager=mutes, server_mute_manager=mutes, unraid_config=unraid_config,
    )
    return handler, bot


def _buttons(bot: MagicMock) -> list[str]:
    markup = bot.send_message.call_args.kwargs["reply_markup"]
    return [b.callback_data for row in markup.inline_keyboard for b in row]


async def test_a_full_pool_alert_carries_mute_and_threshold_buttons(tmp_path):
    config = _config()
    handler, bot = _handler(tmp_path, config)
    client = MagicMock()
    client.get_array_status = AsyncMock(return_value=_with_cache_pct(95))
    monitor = ArrayMonitor(client, config, handler, Mutes())
    await monitor.check_once()
    assert _buttons(bot) == ["arr_mute:60", "arr_mute:1440", "arr_thresh:cache_usage:85"]


async def test_threshold_buttons_follow_the_kind_not_the_headline(tmp_path):
    handler, bot = _handler(tmp_path, UnraidConfig())
    cases = [
        ("Pool filling up", "array", "cache_usage", "arr_thresh:cache_usage:85"),
        ("Array nearly full", "array", "capacity", "arr_thresh:capacity:85"),
        ("Hot disk", "array", "disk_temp", "arr_thresh:disk_temp:50"),
        ("CPU running hot", "server", "cpu_temp", "srv_thresh:cpu_temp:80"),
        ("CPU busy", "server", "cpu_usage", "srv_thresh:cpu_usage:95"),
    ]
    for title, alert_type, kind, expected in cases:
        await handler(title, "body", alert_type, kind=kind)
        assert expected in _buttons(bot), title

    # The old headline with no kind gets mute buttons only.
    await handler("💾 Array Capacity Warning", "body", "array")
    assert _buttons(bot) == ["arr_mute:60", "arr_mute:1440"]
    await handler("High CPU temperature", "body", "server")
    assert _buttons(bot) == ["srv_mute:60", "srv_mute:1440"]


async def test_cache_threshold_picker_and_setter_round_trip(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("unraid:\n  thresholds:\n    array_usage: 85\n")
    config = UnraidConfig(config_path=str(path))

    picker = MagicMock()
    picker.data = "arr_thresh:cache_usage:85"
    picker.answer = AsyncMock()
    picker.message = MagicMock()
    picker.message.answer = AsyncMock()
    await array_threshold_callback(config)(picker)
    markup = picker.message.answer.call_args.kwargs["reply_markup"]
    options = [b.callback_data for row in markup.inline_keyboard for b in row]
    assert "arr_set:cache_usage:90" in options and "arr_set:cache_usage:0" in options
    assert all(len(o.encode()) <= 64 for o in options)

    setter = MagicMock()
    setter.data = "arr_set:cache_usage:90"
    setter.answer = AsyncMock()
    setter.message = None
    await array_set_threshold_callback(config)(setter)
    setter.answer.assert_awaited_once_with("Set to 90%")
    assert config.cache_usage_threshold == 90
    saved = yaml.safe_load(path.read_text())
    assert saved["unraid"]["thresholds"]["cache_usage"] == 90
    assert saved["unraid"]["thresholds"]["array_usage"] == 85

    config.set_threshold("cache_usage", 0)
    assert config.cache_usage_threshold == 85


def test_cache_usage_threshold_is_read_through_the_section():
    assert UnraidConfig.from_dict({}).cache_usage_threshold == 85
    assert UnraidConfig.from_dict({"thresholds": {"cache_usage": "90"}}).cache_usage_threshold == 90
    assert UnraidConfig.from_dict({"thresholds": None}).cache_usage_threshold == 85


# -- /disks and /server detailed ---------------------------------------------------


def _monitor_returning(array: dict[str, Any]) -> MagicMock:
    monitor = MagicMock()
    monitor.get_array_status = AsyncMock(return_value=array)
    monitor.get_current_metrics = AsyncMock(return_value={
        "cpu_percent": 5.0, "memory_percent": 40.0, "uptime": "",
    })
    return monitor


async def test_disks_shows_used_of_size_for_data_disks_and_pools():
    array = copy.deepcopy(LIVE_ARRAY)
    array["parities"] = [{"name": "parity", "temp": 30, "status": "DISK_OK", "size": 8 * 1024**3}]
    text = await format_disks(_monitor_returning(array))
    assert text is not None
    # Named as the disk alerts name them.
    assert "Disk 1: 7.0/7.5 TB (94%) • OK" in text
    assert "Disk 3: 4.9/5.6 TB (87%)" in text
    assert "Cache disk: 511/953 GB (54%) • 33°C • OK" in text
    assert "Parity disk: 8.0TB • 30°C • OK" in text
    assert "None" not in text  # disks without a temp reading


async def test_disks_does_not_call_a_disk_being_rebuilt_a_fault():
    array = copy.deepcopy(LIVE_ARRAY)
    array["disks"][1]["status"] = "DISK_INVALID"
    array["parityCheckStatus"] = {"status": "RUNNING", "progress": 40, "correcting": None}
    text = await format_disks(_monitor_returning(array))
    assert text is not None
    line = next(ln for ln in text.splitlines() if "Disk 2" in ln)
    assert line.strip().startswith("🔄") and "being rebuilt (INVALID)" in line

    del array["parityCheckStatus"]
    text = await format_disks(_monitor_returning(array))
    assert text is not None
    line = next(ln for ln in text.splitlines() if "Disk 2" in ln)
    # The disk alert's mark and words: "🔴 Disk 2 invalid".
    assert line.strip().startswith("🔴") and "being rebuilt" not in line
    assert "invalid (INVALID)" in line


async def test_server_detailed_lists_a_multi_device_pool_once():
    array = copy.deepcopy(LIVE_ARRAY)
    array["caches"] = [dict(array["caches"][0]), {**array["caches"][0], "name": "cache2"}]
    text = await format_server_detailed(_monitor_returning(array))
    assert text is not None
    assert "*Cache:* 511/953 GB (54%) • 33°C • OK" in text
    assert "Cache2" not in text


# -- UPS battery: a countdown on the same tracker, "low is bad" ------------------


class _QueuedUps:
    target = "127.0.0.1:3493"

    def __init__(self, readings: list[dict[str, str]]) -> None:
        self._readings = readings

    async def fetch(self, ups_name: str | None = None) -> tuple[str, dict[str, str]]:
        return "ups", self._readings.pop(0)


def _ups_reading(status: str, charge: int) -> dict[str, str]:
    return {"ups.status": status, "battery.charge": str(charge), "battery.runtime": "600", "ups.load": "20"}


async def test_low_battery_repeats_as_a_countdown_and_a_new_cut_alerts_at_once():
    readings = [
        _ups_reading("OL", 100),
        _ups_reading("OB DISCHRG", 45),
        _ups_reading("OB DISCHRG", 44),   # held: under 5 minutes since the last
        _ups_reading("OB DISCHRG", 40),   # 5 minutes on: repeats
        _ups_reading("OL CHRG", 40),      # mains back: closes without a message
        _ups_reading("OB DISCHRG", 39),   # a second cut: alerts at once
    ]
    sent = Sent()
    ups = UpsMonitor(_QueuedUps(readings), NutConfig(enabled=True, host="x"), sent, Mutes())  # type: ignore[arg-type]
    for _ in range(3):
        await ups.check_once()
    later = ups._battery_episodes.clock() + 301
    ups._battery_episodes.clock = lambda: later
    for _ in range(3):
        await ups.check_once()
    low = [a["message"] for a in sent.alerts if a["title"].startswith("UPS battery low")]
    assert [m.split("%")[0] for m in low] == ["Battery at 45", "Battery at 40", "Battery at 39"]
    assert "UPS back on mains" in sent.titles
    assert not any("battery" in t.lower() and "normal" in t.lower() for t in sent.titles)
