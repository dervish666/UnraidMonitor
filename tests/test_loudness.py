"""Which proactive messages ring the phone.

Every alert type and kind picks a loudness at its source. The tables below
pin each one, outside quiet hours and inside them, through the real send
path down to the ``disable_notification`` Telegram receives. A new alert type
has to choose: AlertManager's ``_deliver`` requires a loudness, a new
``send_*`` method fails the coverage check, and the source scans fail any
``send_with_retry`` or server ``_on_alert`` call that does not pass one.
"""

import ast
import asyncio
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.exceptions import TelegramBadRequest

import src.alerts.loudness as loudness
from src.alerts.episodes import EpisodeTracker
from src.alerts.loudness import Loudness, QuietHours
from src.alerts.manager import AlertManager, ChatIdStore
from src.bot.health_command import build_startup_lines, collect_status
from src.config import NutConfig, UnraidConfig
from src.constants import ALERT_REMINDER_SECONDS, NOTIFICATION_MAX_PER_POLL
from src.monitor_callbacks import (
    make_ask_restart_handler, make_memory_alert_handler, make_mute_maintenance_loop,
    make_server_alert_handler,
)
from src.nut.client import NutAuthError, NutUnavailable
from src.nut.monitor import UpsMonitor
from src.unraid.monitors.array_monitor import ArrayMonitor
from src.unraid.monitors.availability import UnraidAvailability
from src.unraid.monitors.notification_monitor import UnraidNotificationMonitor
from src.unraid.monitors.system_monitor import UnraidSystemMonitor
from src.utils.formatting import escape_markdown
from src.utils.telegram_retry import send_with_retry

SRC = Path(__file__).resolve().parent.parent / "src"

# What Telegram's disable_notification should be: (outside, inside) quiet hours.
EXPECTED = {
    Loudness.SILENT: (True, True),
    Loudness.NORMAL: (False, True),
    Loudness.URGENT: (False, False),
}


@dataclass(frozen=True)
class Fixed(QuietHours):
    """Quiet hours pinned on or off, whatever the time the suite runs."""

    on: bool = False

    def active(self, now: datetime | None = None) -> bool:
        return self.on


@pytest.fixture(params=[False, True], ids=["outside-quiet-hours", "inside-quiet-hours"])
def quiet(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> bool:
    monkeypatch.setattr(loudness, "_policy", Fixed(enabled=True, on=request.param))
    return bool(request.param)


def _expected(tier: Loudness, quiet: bool) -> bool:
    return EXPECTED[tier][1 if quiet else 0]


def _bot() -> MagicMock:
    bot = MagicMock()
    bot.send_message = AsyncMock()
    return bot


def _store() -> ChatIdStore:
    store = ChatIdStore()
    store.set_chat_id(1)
    return store


def _sent(bot: MagicMock) -> list[tuple[str, bool]]:
    """(text, disable_notification) for every message the bot sent."""
    return [
        (c.kwargs["text"], c.kwargs["disable_notification"])
        for c in bot.send_message.call_args_list
    ]


# -- container alerts (AlertManager) ------------------------------------------

_RESOURCE = dict(
    container_name="plex", metric="cpu", current_value=250.0, threshold=200,
    duration_seconds=600, memory_bytes=1, memory_limit=2, memory_percent=50.0, cpu_percent=250.0,
)

ALERT_MANAGER_TABLE: list[tuple[str, dict[str, Any], Loudness]] = [
    ("send_crash_alert", dict(container_name="plex", exit_code=1, image="img"), Loudness.URGENT),
    ("send_crash_alert", dict(container_name="plex", exit_code=1, image="img",
                              restart_loop_count=4), Loudness.URGENT),
    ("send_log_error_alert", dict(container_name="plex", error_line="ERROR boom"), Loudness.NORMAL),
    ("send_resource_alert", _RESOURCE, Loudness.NORMAL),
    ("send_resource_alert", {**_RESOURCE, "reminder": True}, Loudness.SILENT),
    ("send_resource_recovery", dict(container_name="plex", metric="cpu", current_value=40.0,
                                    threshold=200), Loudness.SILENT),
    ("send_health_alert", dict(container_name="plex", health_status="unhealthy"), Loudness.NORMAL),
    ("send_autoheal_alert", dict(container_name="plex", attempt=1, max_attempts=3,
                                 gave_up=False), Loudness.SILENT),
    ("send_autoheal_alert", dict(container_name="plex", attempt=2, max_attempts=3,
                                 gave_up=False, failed=True), Loudness.NORMAL),
    ("send_autoheal_alert", dict(container_name="plex", attempt=3, max_attempts=3,
                                 gave_up=True), Loudness.URGENT),
    ("send_update_alert", dict(updates=[("plex", "lscr.io/plex:latest")]), Loudness.SILENT),
    ("send_recovery_alert", dict(container_name="plex"), Loudness.SILENT),
]


def test_every_alert_manager_send_has_a_row() -> None:
    methods = {name for name in dir(AlertManager) if name.startswith("send_")}
    assert methods == {row[0] for row in ALERT_MANAGER_TABLE}


@pytest.mark.parametrize("method,kwargs,tier", ALERT_MANAGER_TABLE)
async def test_alert_manager_loudness(
    quiet: bool, method: str, kwargs: dict[str, Any], tier: Loudness,
) -> None:
    bot = _bot()
    assert await getattr(AlertManager(bot, chat_id=1), method)(**kwargs) is True
    assert bot.send_message.call_args.kwargs["disable_notification"] is _expected(tier, quiet)


async def test_a_resource_reminder_is_silent_end_to_end(quiet: bool) -> None:
    """The resource monitor marks its 6-hour reminder; the proxy forwards it."""
    from src.alert_proxy import AlertManagerProxy
    from src.monitors.resource_monitor import ResourceMonitor

    bot = _bot()
    proxy = AlertManagerProxy(bot, _store())
    proxy._SEND_DELAY = 0
    monitor = ResourceMonitor(
        docker_client=MagicMock(), config=MagicMock(), alert_manager=proxy,
        rate_limiter=MagicMock(), mute_manager=None,
    )
    stats = SimpleNamespace(
        name="plex", memory_bytes=1, memory_limit=2, memory_percent=50.0, cpu_percent=250.0,
    )
    violation = SimpleNamespace(
        metric="cpu", current_value=250.0, threshold=200, started_at=datetime.now(),
        alerted_at=None,
    )
    await monitor._send_alert(stats, violation)  # type: ignore[arg-type]
    violation.alerted_at = -ALERT_REMINDER_SECONDS * 2  # announced long ago
    await monitor._send_alert(stats, violation)  # type: ignore[arg-type]
    flags = [flag for _, flag in _sent(bot)]
    assert flags == [_expected(Loudness.NORMAL, quiet), True]


# -- server alerts: each producer through the real handler --------------------

def _handler(bot: MagicMock) -> Any:
    return make_server_alert_handler(
        _store(), bot, SimpleNamespace(protected_containers=[]), escape_markdown, [None],
    )


def _mutes() -> MagicMock:
    mutes = MagicMock()
    mutes.is_server_muted.return_value = False
    mutes.is_array_muted.return_value = False
    mutes.is_ups_muted.return_value = False
    return mutes


def _later(episodes: EpisodeTracker, seconds: float) -> None:
    moved = episodes.clock() + seconds
    episodes.clock = lambda: moved


def _check(bot: MagicMock, quiet: bool, expected: list[tuple[str, Loudness]]) -> None:
    sent = _sent(bot)
    assert len(sent) == len(expected), [text for text, _ in sent]
    for (text, flag), (needle, tier) in zip(sent, expected):
        assert needle in text, (needle, text)
        assert flag is _expected(tier, quiet), (needle, tier, quiet)


async def test_system_monitor_opening_reminder_rearm_recovery(quiet: bool) -> None:
    bot = _bot()
    client = MagicMock()
    hot = {"cpu_temperature": 90.0, "cpu_percent": 5.0, "memory_percent": 10.0}
    cool = {"cpu_temperature": 50.0, "cpu_percent": 5.0, "memory_percent": 10.0}
    client.get_system_metrics = AsyncMock(side_effect=[hot, hot, hot, cool])
    monitor = UnraidSystemMonitor(client, UnraidConfig(cpu_temp_threshold=80), _handler(bot), _mutes())

    await monitor.check_once()                                  # opens
    _later(monitor._episodes, ALERT_REMINDER_SECONDS + 1)
    await monitor.check_once()                                  # 6-hour reminder
    monitor.clear_alert_state()                                 # a mute ended
    await monitor.check_once()                                  # re-armed: not routine
    await monitor.check_once()                                  # recovered

    _check(bot, quiet, [
        ("High CPU temperature", Loudness.NORMAL),
        ("Still going after 6h", Loudness.SILENT),
        ("High CPU temperature", Loudness.NORMAL),
        ("CPU temperature back to normal", Loudness.SILENT),
    ])


async def test_system_memory_critical_rings_through_quiet_hours(quiet: bool) -> None:
    # With memory management off this is the only memory alert there is.
    bot = _bot()
    client = MagicMock()
    full = {"cpu_temperature": 40.0, "cpu_percent": 5.0, "memory_percent": 97.0}
    client.get_system_metrics = AsyncMock(side_effect=[full, full])
    monitor = UnraidSystemMonitor(
        client, UnraidConfig(memory_usage_threshold=90), _handler(bot), _mutes(),
    )

    await monitor.check_once()
    _later(monitor._episodes, ALERT_REMINDER_SECONDS + 1)
    await monitor.check_once()

    _check(bot, quiet, [
        ("Memory critical (97%)", Loudness.URGENT),
        ("Still going after 6h", Loudness.SILENT),
    ])


def _array(parity: dict[str, Any] | None = None, disk: str = "DISK_OK", used: int = 5000) -> dict[str, Any]:
    return {
        "capacity": {"kilobytes": {"used": used, "total": 10000}},
        "parities": [{"name": "parity", "status": "DISK_OK"}],
        "disks": [{"name": "disk1", "status": disk}],
        "caches": [],
        "parityCheckStatus": parity or {},
    }


@pytest.mark.parametrize("final,tier,title", [
    ({"status": "COMPLETED", "errors": 0}, Loudness.SILENT, "Parity operation finished, 0 errors"),
    ({"status": "COMPLETED", "errors": "0"}, Loudness.SILENT, "Parity operation finished, 0 errors"),
    # Null is "not reported", not zero: it still rings.
    ({"status": "COMPLETED", "errors": None}, Loudness.NORMAL, "Parity operation finished*"),
    ({"status": "COMPLETED", "errors": 12}, Loudness.NORMAL, "Parity operation finished, 12 errors"),
    ({"status": "CANCELLED", "errors": 0}, Loudness.NORMAL, "Parity operation cancelled"),
    ({"status": "FAILED", "errors": 0}, Loudness.NORMAL, "Parity operation failed"),
])
async def test_parity_progress_is_silent_and_completion_rings_unless_clean(
    quiet: bool, final: dict[str, Any], tier: Loudness, title: str,
) -> None:
    bot = _bot()
    client = MagicMock()
    client.get_array_status = AsyncMock(side_effect=[
        _array({"status": "RUNNING", "progress": 10, "correcting": True}),
        _array(final),
    ])
    monitor = ArrayMonitor(client, UnraidConfig(), _handler(bot), _mutes())
    await monitor.check_once()
    await monitor.check_once()
    _check(bot, quiet, [("Parity operation running", Loudness.SILENT), (title, tier)])


async def test_read_only_check_progress_is_silent(quiet: bool) -> None:
    bot = _bot()
    client = MagicMock()
    client.get_array_status = AsyncMock(return_value=_array({"status": "RUNNING", "correcting": False}))
    await ArrayMonitor(client, UnraidConfig(), _handler(bot), _mutes()).check_once()
    _check(bot, quiet, [("Parity check running", Loudness.SILENT)])


async def test_array_disk_fault_capacity_episode(quiet: bool) -> None:
    bot = _bot()
    client = MagicMock()
    client.get_array_status = AsyncMock(side_effect=[
        _array(disk="DISK_DSBL", used=9500),   # fault + capacity opens
        _array(disk="DISK_DSBL", used=9500),   # reminder (fault already told)
        _array(used=5000),                     # capacity recovers
    ])
    monitor = ArrayMonitor(client, UnraidConfig(), _handler(bot), _mutes())
    await monitor.check_once()
    _later(monitor._episodes, ALERT_REMINDER_SECONDS + 1)
    await monitor.check_once()
    await monitor.check_once()
    _check(bot, quiet, [
        ("Array 95% full", Loudness.NORMAL),
        ("Disk 1 disabled", Loudness.URGENT),
        ("Still over after 6h", Loudness.SILENT),
        ("Array usage back to normal", Loudness.SILENT),
        ("Disk 1 back to normal", Loudness.SILENT),
    ])


class _Nut:
    target = "127.0.0.1:3493"

    def __init__(self, readings: list[Any]) -> None:
        self._readings = list(readings)

    async def fetch(self, ups_name: str | None = None) -> tuple[str, dict[str, str]]:
        item = self._readings.pop(0)
        if isinstance(item, Exception):
            raise item
        return "ups", item


def _ups(status: str, charge: str = "100", load: str = "20") -> dict[str, str]:
    return {"ups.status": status, "battery.charge": charge, "ups.load": load}


async def test_ups_power_cut_sequence(quiet: bool) -> None:
    bot = _bot()
    readings = [
        _ups("OL"),
        _ups("OB DISCHRG", charge="40"),       # on battery + low charge
        _ups("OB DISCHRG LB", charge="20"),    # low battery flag
        _ups("OB LB FSD", charge="5"),         # forced shutdown, countdown repeat
        _ups("OL CHRG", charge="30"),          # back on mains
    ]
    monitor = UpsMonitor(_Nut(readings), NutConfig(enabled=True), _handler(bot), _mutes())
    for i in range(len(readings)):
        if i == 3:
            _later(monitor._battery_episodes, 301)
        await monitor.check_once()
    _check(bot, quiet, [
        ("UPS on battery", Loudness.URGENT),
        ("UPS battery low", Loudness.URGENT),
        ("UPS battery critical", Loudness.URGENT),
        ("UPS forced shutdown", Loudness.URGENT),
        ("UPS battery low", Loudness.URGENT),   # a countdown, not a reminder
        ("UPS back on mains", Loudness.SILENT),
    ])


@pytest.mark.parametrize("status,title", [
    ("OL RB", "UPS battery needs replacing"),
    ("OL OVER", "UPS overloaded"),
    ("OL BYPASS", "UPS on bypass"),
    ("OFF", "UPS output off"),
    ("OL ALARM", "UPS alarm"),
])
async def test_ups_non_power_flags_are_normal(quiet: bool, status: str, title: str) -> None:
    bot = _bot()
    monitor = UpsMonitor(_Nut([_ups(status)]), NutConfig(enabled=True), _handler(bot), _mutes())
    await monitor.check_once()
    _check(bot, quiet, [(title, Loudness.NORMAL)])


async def test_ups_load_episode_and_link_outage(quiet: bool) -> None:
    bot = _bot()
    down = NutUnavailable("connection refused")
    readings: list[Any] = [
        _ups("OL", load="95"), _ups("OL", load="95"), _ups("OL", load="20"),
        down, down, down, _ups("OL"),
    ]
    monitor = UpsMonitor(_Nut(readings), NutConfig(enabled=True), _handler(bot), _mutes())
    await monitor.check_once()
    _later(monitor._episodes, ALERT_REMINDER_SECONDS + 1)
    for _ in range(len(readings) - 1):
        await monitor.check_once()
    _check(bot, quiet, [
        ("UPS load high", Loudness.NORMAL),
        ("Still high after 6h", Loudness.SILENT),
        ("UPS load back to normal", Loudness.SILENT),
        ("UPS monitoring unavailable", Loudness.NORMAL),
        ("UPS monitoring restored", Loudness.SILENT),
    ])


async def test_ups_bad_credentials_are_normal(quiet: bool) -> None:
    bot = _bot()
    monitor = UpsMonitor(
        _Nut([NutAuthError("ERR ACCESS-DENIED")]), NutConfig(enabled=True), _handler(bot), _mutes(),
    )
    await monitor.check_once()
    _check(bot, quiet, [("UPS monitoring stopped, login rejected", Loudness.NORMAL)])


async def test_relayed_notifications_follow_their_importance(quiet: bool) -> None:
    bot = _bot()
    client = MagicMock()
    feed = [
        {"id": "1", "importance": "INFO", "title": "Backup done"},
        {"id": "2", "importance": "WARNING", "title": "Disk 3 hot"},
        {"id": "3", "importance": "ALERT", "title": "SMART failure"},
        {"id": "4", "importance": "SOMETHING_NEW", "title": "Future kind"},
    ]
    client.get_notifications = AsyncMock(side_effect=[[], list(reversed(feed))])
    relay = UnraidNotificationMonitor(
        client, UnraidConfig(notifications_min_importance="INFO"), _handler(bot),
    )
    await relay.check_once()   # primes
    await relay.check_once()
    _check(bot, quiet, [
        ("Backup done", Loudness.SILENT),
        ("Disk 3 hot", Loudness.NORMAL),
        ("SMART failure", Loudness.URGENT),
        ("Future kind", Loudness.URGENT),   # unknown is treated as most urgent
    ])


async def test_relay_overflow_notice_is_silent(quiet: bool) -> None:
    bot = _bot()
    client = MagicMock()
    feed = [{"id": str(i), "importance": "INFO", "title": f"n{i}"}
            for i in range(NOTIFICATION_MAX_PER_POLL + 2)]
    client.get_notifications = AsyncMock(side_effect=[[], feed])
    relay = UnraidNotificationMonitor(
        client, UnraidConfig(notifications_min_importance="INFO"), _handler(bot),
    )
    await relay.check_once()
    await relay.check_once()
    text, flag = _sent(bot)[-1]
    assert "More Unraid notifications" in text and flag is True


async def test_unraid_api_outage_rings_and_its_end_does_not(quiet: bool) -> None:
    bot = _bot()
    ladder = UnraidAvailability(_handler(bot), _mutes(), threshold=2)
    await ladder.record_failure("system", "timeout")
    await ladder.record_failure("system", "timeout")
    await ladder.record_success("system")
    _check(bot, quiet, [
        ("Unraid API unavailable", Loudness.URGENT),
        ("Unraid API restored", Loudness.SILENT),
    ])


@pytest.mark.parametrize("alert_type,tier", [
    ("warning", Loudness.NORMAL),
    ("critical", Loudness.URGENT),   # the kill countdown is running
    ("info", Loudness.NORMAL),
])
async def test_memory_monitor_alerts(quiet: bool, alert_type: str, tier: Loudness) -> None:
    bot = _bot()
    on_alert = make_memory_alert_handler(_store(), bot, escape_markdown)
    await on_alert("Memory Critical", "Memory at 97%", alert_type, [("plex", 1)], [])
    _check(bot, quiet, [("Memory", tier)])


async def test_memory_safe_again_prompt_is_silent(quiet: bool) -> None:
    bot = _bot()
    await make_ask_restart_handler(_store(), bot, escape_markdown)("plex")
    _check(bot, quiet, [("Memory now at safe levels", Loudness.SILENT)])


async def test_mute_expiry_notice_is_silent(quiet: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    import src.monitor_callbacks as callbacks

    bot = _bot()
    mgr = MagicMock()
    mgr.drain_expired.side_effect = [["plex"]]
    monkeypatch.setattr(
        callbacks.asyncio, "sleep", AsyncMock(side_effect=[None, asyncio.CancelledError()]),
    )
    loop = make_mute_maintenance_loop([mgr], MagicMock(), _store(), bot, escape_markdown)
    with pytest.raises(asyncio.CancelledError):
        await loop()
    _check(bot, quiet, [("Mute expired for plex", Loudness.SILENT)])


async def test_startup_card_is_silent(quiet: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    import src.startup as startup
    from src.bot.health_command import BOT_VERSION

    monkeypatch.setattr(startup, "read_announced_version", lambda path: BOT_VERSION)
    bot = _bot()
    uc = SimpleNamespace(
        client=None, system_monitor=None, array_monitor=None, notification_monitor=None,
        ups_monitor=None,
    )
    await startup._send_startup_notification(bot, _store(), MagicMock(), {}, uc)  # type: ignore[arg-type]
    _check(bot, quiet, [("Unraid Monitor is up", Loudness.SILENT)])


async def test_a_producer_that_forgets_rings(quiet: bool) -> None:
    bot = _bot()
    assert await _handler(bot)(title="Something new", message="x", alert_type="server") is True
    assert await _handler(bot)(title="Thing Normal", message="x", alert_type="recovery") is True
    _check(bot, quiet, [("Something new", Loudness.NORMAL), ("Thing Normal", Loudness.SILENT)])


# -- delivery state does not depend on loudness -------------------------------

async def test_silent_send_reports_failure_and_success_as_before(quiet: bool) -> None:
    bot = _bot()
    bot.send_message.side_effect = [RuntimeError("telegram down"), None]
    manager = AlertManager(bot, chat_id=1)
    assert await manager.send_recovery_alert("plex") is False
    assert await manager.send_recovery_alert("plex") is True


async def test_quiet_hours_do_not_hold_an_episode_open_or_shut(quiet: bool) -> None:
    """The send fails, the episode stays closed and the next poll retries;
    it succeeds, the episode opens and the next poll is quiet. Same with
    quiet hours on or off: they change the sound, nothing else."""
    bot = _bot()
    bot.send_message.side_effect = [RuntimeError("telegram down"), None, None]
    client = MagicMock()
    hot = {"cpu_temperature": 90.0, "cpu_percent": 5.0, "memory_percent": 10.0}
    client.get_system_metrics = AsyncMock(return_value=hot)
    monitor = UnraidSystemMonitor(client, UnraidConfig(cpu_temp_threshold=80), _handler(bot), _mutes())

    await monitor.check_once()
    assert not monitor._episodes.is_open("cpu_temp")
    await monitor.check_once()
    assert monitor._episodes.is_open("cpu_temp")
    await monitor.check_once()
    assert bot.send_message.await_count == 2
    assert bot.send_message.call_args.kwargs["disable_notification"] is quiet


# -- send_with_retry ----------------------------------------------------------

async def test_send_with_retry_sets_the_flag_only_when_asked() -> None:
    send = AsyncMock(return_value="ok")
    await send_with_retry(send, chat_id=1, text="x", loudness=Loudness.SILENT)
    assert send.call_args.kwargs["disable_notification"] is True
    await send_with_retry(send, chat_id=1, text="x")
    assert "disable_notification" not in send.call_args.kwargs


async def test_plain_text_resend_keeps_the_loudness() -> None:
    send = AsyncMock(side_effect=[
        TelegramBadRequest(method=MagicMock(), message="can't parse entities"), "ok",
    ])
    await send_with_retry(send, chat_id=1, text="*x", parse_mode="Markdown", loudness=Loudness.SILENT)
    assert send.call_count == 2
    assert send.call_args.kwargs["disable_notification"] is True
    assert "parse_mode" not in send.call_args.kwargs


# -- episodes know a reminder from an opening ---------------------------------

async def test_episode_notice_loudness_sequence() -> None:
    tracker = EpisodeTracker(clock=lambda: 0.0)
    seen: list[Loudness] = []

    async def alert(notice: Any) -> bool:
        seen.append(notice.loudness(Loudness.URGENT))
        return True

    await tracker.problem("k", alert)                    # opening
    _later(tracker, ALERT_REMINDER_SECONDS + 1)
    await tracker.problem("k", alert)                    # scheduled reminder
    tracker.rearm("k")
    await tracker.problem("k", alert)                    # first after a re-arm
    _later(tracker, ALERT_REMINDER_SECONDS + 1)
    await tracker.problem("k", alert)                    # reminder again
    assert seen == [Loudness.URGENT, Loudness.SILENT, Loudness.URGENT, Loudness.SILENT]


# -- source scans: a new send has to choose -----------------------------------

def _call_name(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    if isinstance(node.func, ast.Name):
        return node.func.id
    return None


def _calls(path: Path, name: str) -> list[ast.Call]:
    tree = ast.parse(path.read_text())
    return [n for n in ast.walk(tree) if isinstance(n, ast.Call) and _call_name(n) == name]


def test_every_send_with_retry_passes_a_loudness() -> None:
    missing = [
        f"{path.relative_to(SRC)}:{call.lineno}"
        for path in SRC.rglob("*.py")
        if path.name != "telegram_retry.py"   # the definition and its own resend
        for call in _calls(path, "send_with_retry")
        if not any(k.arg == "loudness" for k in call.keywords)
    ]
    assert missing == []


def test_direct_send_message_calls_are_the_known_few() -> None:
    """Anything proactive goes through send_with_retry with a loudness.

    The two left are not alerts: the notice just before a restart re-execs
    the process, and the "monitor startup failed" reply in main.py.
    """
    direct = sorted(
        str(path.relative_to(SRC))
        for path in SRC.rglob("*.py")
        for _ in _calls(path, "send_message")
    )
    assert direct == ["main.py", "restart.py"]


@pytest.mark.parametrize("module", [
    "unraid/monitors/system_monitor.py",
    "unraid/monitors/array_monitor.py",
    "unraid/monitors/availability.py",
    "unraid/monitors/notification_monitor.py",
    "nut/monitor.py",
])
def test_every_server_alert_producer_passes_a_loudness(module: str) -> None:
    calls = _calls(SRC / module, "_on_alert")
    assert calls
    assert [c.lineno for c in calls if not any(k.arg == "loudness" for k in c.keywords)] == []


# -- startup message: a relay that cannot fetch needs a look ------------------

def _unraid_items(relay: Any) -> list[Any]:
    ladder = UnraidAvailability(AsyncMock(return_value=True), _mutes())
    system = SimpleNamespace(is_running=True, availability=ladder)
    array = SimpleNamespace(is_running=True, availability=ladder)
    client = SimpleNamespace(is_connected=True, last_error=None)
    items = collect_status(
        unraid_client=client, unraid_system_monitor=system, unraid_array_monitor=array,
        unraid_notification_monitor=relay,
    )
    # Only the Unraid line: the monitors not passed in read as off.
    return [i for i in items if i.name == "Unraid"]


async def test_startup_message_lists_a_relay_that_cannot_fetch() -> None:
    client = MagicMock()
    client.get_notifications = AsyncMock(side_effect=RuntimeError("Forbidden resource"))
    relay = UnraidNotificationMonitor(client, UnraidConfig(), AsyncMock(return_value=True))
    relay._running = True   # as start() leaves it; its loop is not needed here
    assert not relay.first_poll_done.is_set()
    await relay.check_once()
    assert relay.first_poll_done.is_set()

    lines = build_startup_lines(
        _unraid_items(relay), version="0.24.0", ai_lines=[], ai_problems=[],
    )
    assert "1 thing needs a look" in lines[0]
    assert any(
        line.startswith("🔴 Unraid: connected, but the notification relay can't fetch")
        and "Forbidden resource" in line
        for line in lines
    ), lines

    # The next good fetch clears it.
    client.get_notifications = AsyncMock(return_value=[])
    await relay.check_once()
    lines = build_startup_lines(
        _unraid_items(relay), version="0.24.0", ai_lines=[], ai_problems=[],
    )
    assert "need" not in lines[0]
    assert not any("notification relay" in line for line in lines)
