"""Every early unmute re-arms the array and UPS monitors it lifts.

Both monitors skip their checks while muted, so what they remember is from
before the mute. A disk that was announced hot, then cooled and overheated
again under the mute, or a second power cut under the mute, matched the
remembered state and was never announced. Only /unmute-array used to re-arm;
/unmute-server and /manage -> Mutes did not.
"""

from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from aiogram.types import CallbackQuery, Message

from src.alerts.mute_manager import MuteManager
from src.alerts.server_mute_manager import ServerMuteManager
from src.bot.manage_command import manage_delete_mute_callback
from src.bot.unraid_commands import unmute_array_command, unmute_server_command
from src.config import NutConfig
from src.nut.monitor import UpsMonitor
from src.unraid.monitors.array_monitor import ArrayMonitor

HOT = {
    "state": "STARTED",
    "disks": [{"name": "disk1", "temp": 58, "status": "DISK_OK"}],
    "parities": [],
    "caches": [],
    "capacity": {"kilobytes": {"used": "1000", "total": "10000"}},
}
COOL = {**HOT, "disks": [{"name": "disk1", "temp": 30, "status": "DISK_OK"}]}

ONLINE = {"ups.status": "OL", "battery.charge": "100", "battery.runtime": "3600", "ups.load": "20"}
ON_BATTERY = {"ups.status": "OB DISCHRG", "battery.charge": "80", "battery.runtime": "900", "ups.load": "20"}


class Recorder:
    def __init__(self) -> None:
        self.titles: list[str] = []

    async def __call__(
        self, title: str, message: str, alert_type: str, kind: str | None = None, loudness: Any = None,
        severity: Any = None,
    ) -> bool:
        self.titles.append(title)
        return True


class QueuedUps:
    target = "127.0.0.1:3493"

    def __init__(self, readings: list[dict[str, str]]) -> None:
        self._readings = list(readings)

    async def fetch(self, ups_name: str | None = None) -> tuple[str, dict[str, str]]:
        return "myups", self._readings.pop(0)


def _array(mutes: ServerMuteManager, readings: list[dict]) -> tuple[ArrayMonitor, Recorder]:
    client = MagicMock()
    client.get_array_status = AsyncMock(side_effect=readings)
    config = SimpleNamespace(disk_temp_threshold=50, array_usage_threshold=85)
    rec = Recorder()

    async def on_alert(
        title: str, message: str, alert_type: str, kind: str | None = None, loudness: Any = None,
        severity: Any = None,
    ) -> bool:
        return await rec(title, message, alert_type)

    return ArrayMonitor(client, config, on_alert, mutes), rec  # type: ignore[arg-type]


def _ups(mutes: ServerMuteManager, readings: list[dict[str, str]]) -> tuple[UpsMonitor, Recorder]:
    rec = Recorder()
    monitor = UpsMonitor(
        client=QueuedUps(readings),  # type: ignore[arg-type]
        config=NutConfig(enabled=True, host="127.0.0.1"),
        on_alert=rec,
        mute_manager=mutes,
    )
    return monitor, rec


def _message() -> MagicMock:
    msg = MagicMock(spec=Message)
    msg.answer = AsyncMock()
    msg.edit_text = AsyncMock()
    return msg


async def _unmute_via_manage(tmp_path, mutes, category, array_monitor=None, ups_monitor=None) -> None:
    handler = manage_delete_mute_callback(
        MuteManager(json_path=str(tmp_path / "mutes.json")), mutes, mutes, array_monitor, ups_monitor,
    )
    cb = MagicMock(spec=CallbackQuery)
    cb.data = f"mdm:{category}:{category}"
    cb.answer = AsyncMock()
    cb.message = _message()
    await handler(cb)


async def _disk_reheats_under_a_mute(tmp_path, unmute) -> list[str]:
    mutes = ServerMuteManager(json_path=str(tmp_path / "server_mutes.json"))
    monitor, rec = _array(mutes, [HOT, COOL, HOT, HOT])
    await monitor.check_once()                # announced
    mutes.mute_server(timedelta(hours=2))
    await monitor.check_once()                # cooled, unseen
    await monitor.check_once()                # hot again, unseen
    await unmute(mutes, monitor)
    await monitor.check_once()
    return [t for t in rec.titles if t.startswith("Disk 1 hot")]


async def test_unmute_server_reannounces_a_disk_that_reheated_under_the_mute(tmp_path):
    async def unmute(mutes, monitor):
        await unmute_server_command(mutes, array_monitor=monitor)(_message())

    assert len(await _disk_reheats_under_a_mute(tmp_path, unmute)) == 2


async def test_manage_unmute_reannounces_a_disk_that_reheated_under_the_mute(tmp_path):
    async def unmute(mutes, monitor):
        await _unmute_via_manage(tmp_path, mutes, "array", array_monitor=monitor)

    assert len(await _disk_reheats_under_a_mute(tmp_path, unmute)) == 2


async def test_unmute_array_still_reannounces(tmp_path):
    async def unmute(mutes, monitor):
        await unmute_array_command(mutes, array_monitor=monitor)(_message())

    assert len(await _disk_reheats_under_a_mute(tmp_path, unmute)) == 2


async def test_manage_unmute_of_the_system_mute_leaves_the_array_alone(tmp_path):
    """Lifting one category re-arms that category only."""
    mutes = ServerMuteManager(json_path=str(tmp_path / "server_mutes.json"))
    monitor, rec = _array(mutes, [HOT, HOT])
    await monitor.check_once()
    mutes.mute_system(timedelta(hours=1))
    await _unmute_via_manage(tmp_path, mutes, "server", array_monitor=monitor)
    await monitor.check_once()
    assert len([t for t in rec.titles if t.startswith("Disk 1 hot")]) == 1


async def test_manage_unmute_reports_a_second_power_cut_under_the_mute(tmp_path):
    mutes = ServerMuteManager(json_path=str(tmp_path / "server_mutes.json"))
    ups, rec = _ups(mutes, [ONLINE, ON_BATTERY, ONLINE, ON_BATTERY, ON_BATTERY])
    await ups.check_once()
    await ups.check_once()                    # first cut, announced
    mutes.mute_ups(timedelta(hours=1))
    await ups.check_once()                    # mains back, unseen
    await ups.check_once()                    # second cut, unseen
    await _unmute_via_manage(tmp_path, mutes, "ups", ups_monitor=ups)
    await ups.check_once()
    assert rec.titles.count("UPS on battery") == 2


async def test_unmute_server_still_says_back_on_mains(tmp_path):
    """Re-arming must not swallow the end of a cut the user was told about."""
    mutes = ServerMuteManager(json_path=str(tmp_path / "server_mutes.json"))
    ups, rec = _ups(mutes, [ONLINE, ON_BATTERY, ONLINE, ONLINE])
    await ups.check_once()
    await ups.check_once()                    # cut, announced
    mutes.mute_server(timedelta(hours=1))
    await ups.check_once()                    # mains back, unseen
    await unmute_server_command(mutes, ups_monitor=ups)(_message())
    await ups.check_once()
    assert rec.titles == ["UPS on battery", "UPS back on mains"]


async def test_rearm_happens_once(tmp_path):
    """After the re-armed poll, an ongoing cut does not alert on every poll."""
    mutes = ServerMuteManager(json_path=str(tmp_path / "server_mutes.json"))
    ups, rec = _ups(mutes, [ONLINE, ON_BATTERY, ON_BATTERY, ON_BATTERY])
    await ups.check_once()
    await ups.check_once()
    ups.clear_alert_state()
    await ups.check_once()
    await ups.check_once()
    assert rec.titles.count("UPS on battery") == 2
