"""Quiet hours: the window maths, its config, and the /health line.

Instants are given in UTC and judged in Europe/London, so the same UTC time
lands at a different wall-clock hour in winter and summer. 2026's clock
changes in London: 29 March 01:00 UTC (00:59 GMT -> 02:00 BST) and
25 October 01:00 UTC (01:59 BST -> 01:00 GMT).
"""

from datetime import datetime, time, timezone
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest
import yaml

import src.alerts.loudness as loudness
from src.alerts.loudness import (
    Loudness, QuietHours, bot_timezone, disable_notification, parse_clock, window_contains,
)
from src.config import ConfigError, QuietHoursConfig

LONDON = ZoneInfo("Europe/London")


def _utc(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


def _window(start: str, end: str, enabled: bool = True) -> QuietHours:
    s, e = parse_clock(start), parse_clock(end)
    assert s is not None and e is not None
    return QuietHours(enabled=enabled, start=s, end=e, tz=LONDON)


# -- window_contains ----------------------------------------------------------

@pytest.mark.parametrize("start,end,at,inside", [
    # Across midnight.
    ("23:00", "07:00", "23:00", True),   # start is inside
    ("23:00", "07:00", "22:59", False),
    ("23:00", "07:00", "00:00", True),
    ("23:00", "07:00", "03:30", True),
    ("23:00", "07:00", "06:59", True),
    ("23:00", "07:00", "07:00", False),  # end is outside
    ("23:00", "07:00", "12:00", False),
    # Same day.
    ("13:00", "15:00", "13:00", True),
    ("13:00", "15:00", "14:59", True),
    ("13:00", "15:00", "15:00", False),
    ("13:00", "15:00", "02:00", False),
    # Start equal to end is an empty window, never a 24-hour one.
    ("23:00", "23:00", "23:00", False),
    ("23:00", "23:00", "03:00", False),
    ("00:00", "00:00", "12:00", False),
])
def test_window_contains(start: str, end: str, at: str, inside: bool) -> None:
    s, e, a = parse_clock(start), parse_clock(end), parse_clock(at)
    assert s is not None and e is not None and a is not None
    assert window_contains(s, e, a) is inside


# -- QuietHours.active across the seasons and the clock changes ---------------

@pytest.mark.parametrize("start,end,instant,active", [
    # Winter (GMT = UTC).
    ("23:00", "07:00", "2026-01-15T22:59", False),
    ("23:00", "07:00", "2026-01-15T23:00", True),
    ("23:00", "07:00", "2026-01-16T06:59", True),
    ("23:00", "07:00", "2026-01-16T07:00", False),
    # Summer (BST = UTC+1): the window moves an hour earlier in UTC.
    ("23:00", "07:00", "2026-07-15T21:59", False),
    ("23:00", "07:00", "2026-07-15T22:00", True),
    ("23:00", "07:00", "2026-07-16T05:59", True),
    ("23:00", "07:00", "2026-07-16T06:00", False),
    # Spring forward, 29 March: the night is an hour shorter, the window
    # still ends at 07:00 on the wall.
    ("23:00", "07:00", "2026-03-28T23:00", True),    # 23:00 GMT
    ("23:00", "07:00", "2026-03-29T00:59", True),    # 00:59 GMT
    ("23:00", "07:00", "2026-03-29T01:00", True),    # 02:00 BST
    ("23:00", "07:00", "2026-03-29T05:59", True),    # 06:59 BST
    ("23:00", "07:00", "2026-03-29T06:00", False),   # 07:00 BST
    # A start inside the skipped hour begins at the first minute after it.
    ("01:30", "03:00", "2026-03-29T00:59", False),   # 00:59 GMT
    ("01:30", "03:00", "2026-03-29T01:00", True),    # 02:00 BST
    ("01:30", "03:00", "2026-03-29T01:59", True),    # 02:59 BST
    ("01:30", "03:00", "2026-03-29T02:00", False),   # 03:00 BST
    # Fall back, 25 October: the repeated hour is inside both times round.
    ("23:00", "07:00", "2026-10-24T21:59", False),   # 22:59 BST
    ("23:00", "07:00", "2026-10-24T22:00", True),    # 23:00 BST
    ("23:00", "07:00", "2026-10-25T00:30", True),    # 01:30 BST
    ("23:00", "07:00", "2026-10-25T01:30", True),    # 01:30 GMT
    ("23:00", "07:00", "2026-10-25T06:59", True),    # 06:59 GMT
    ("23:00", "07:00", "2026-10-25T07:00", False),   # 07:00 GMT
    # An end inside the repeated hour is wall-clock: quiet again for the
    # second 01:00-01:30, as the clock on the wall reads.
    ("23:00", "01:30", "2026-10-25T00:29", True),    # 01:29 BST
    ("23:00", "01:30", "2026-10-25T00:30", False),   # 01:30 BST
    ("23:00", "01:30", "2026-10-25T01:00", True),    # 01:00 GMT
    ("23:00", "01:30", "2026-10-25T01:30", False),   # 01:30 GMT
    # Empty window: never on, whatever the hour.
    ("23:00", "23:00", "2026-01-15T23:00", False),
    ("23:00", "23:00", "2026-01-16T03:00", False),
])
def test_active_in_london(start: str, end: str, instant: str, active: bool) -> None:
    assert _window(start, end).active(_utc(instant)) is active


def test_disabled_is_never_active() -> None:
    assert _window("23:00", "07:00", enabled=False).active(_utc("2026-01-16T03:00")) is False


def test_naive_now_is_read_as_utc() -> None:
    assert _window("23:00", "07:00").active(datetime(2026, 7, 15, 22, 30)) is True


def test_bot_timezone_follows_tz_and_survives_a_bad_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "America/New_York")
    assert str(bot_timezone()) == "America/New_York"
    monkeypatch.setenv("TZ", "Not/AZone")
    assert str(bot_timezone()) == "Europe/London"
    monkeypatch.delenv("TZ")
    assert str(bot_timezone()) == "Europe/London"


# -- tiers inside and outside the window --------------------------------------

@pytest.mark.parametrize("tier,outside,inside", [
    (Loudness.SILENT, True, True),
    (Loudness.NORMAL, False, True),
    (Loudness.URGENT, False, False),
])
def test_disable_notification_per_tier(
    monkeypatch: pytest.MonkeyPatch, tier: Loudness, outside: bool, inside: bool,
) -> None:
    monkeypatch.setattr(loudness, "_policy", _window("23:00", "07:00"))
    assert disable_notification(tier, _utc("2026-01-15T12:00")) is outside
    assert disable_notification(tier, _utc("2026-01-16T03:00")) is inside


def test_quiet_hours_are_off_until_configured() -> None:
    assert loudness.QuietHours().enabled is False
    assert disable_notification(Loudness.NORMAL, _utc("2026-01-16T03:00")) is False


# -- parsing and config -------------------------------------------------------

@pytest.mark.parametrize("value,expected", [
    ("23:00", time(23, 0)),
    ("7:05", time(7, 5)),
    (" 07:00 ", time(7, 0)),
    ("00:00", time(0, 0)),
    # YAML 1.1 reads unquoted 23:00 and 7:00 as base-60 integers.
    (1380, time(23, 0)),
    (420, time(7, 0)),
    (60, time(1, 0)),
    # Not times.
    (23, None),        # a bare number, not 00:23
    (1440, None),
    ("24:00", None),
    ("12:60", None),
    ("23", None),
    ("late", None),
    (True, None),
    (None, None),
    (7.5, None),
])
def test_parse_clock(value: object, expected: time | None) -> None:
    assert parse_clock(value) == expected


def test_config_reads_unquoted_yaml_times() -> None:
    data = yaml.safe_load("quiet_hours:\n  enabled: true\n  start: 23:00\n  end: 07:00\n")
    assert data["quiet_hours"]["start"] == 1380  # what PyYAML hands over
    config = QuietHoursConfig.from_dict(data["quiet_hours"])
    assert (config.enabled, config.start, config.end) == (True, time(23, 0), time(7, 0))


def test_config_defaults_and_string_booleans() -> None:
    empty = QuietHoursConfig.from_dict(yaml.safe_load("quiet_hours:\n")["quiet_hours"])
    assert (empty.enabled, empty.start, empty.end) == (False, time(23, 0), time(7, 0))
    off = QuietHoursConfig.from_dict({"enabled": "no", "start": "22:30"})
    assert (off.enabled, off.start) == (False, time(22, 30))


def test_config_refuses_a_value_that_is_not_a_time() -> None:
    with pytest.raises(ConfigError, match=r"quiet_hours\.end: expected a time"):
        QuietHoursConfig.from_dict({"enabled": True, "end": "seven"})


# -- /health ------------------------------------------------------------------

def test_describe_says_whether_it_is_on_now() -> None:
    window = _window("23:00", "07:00")
    assert window.describe(_utc("2026-01-16T03:00")) == (
        "🌙 23:00 to 07:00, on now: only urgent alerts ring"
    )
    assert window.describe(_utc("2026-01-15T12:00")) == "23:00 to 07:00, not on now"
    assert "Off" in _window("23:00", "07:00", enabled=False).describe()
    assert "empty window" in _window("23:00", "23:00").describe()


async def test_health_shows_the_quiet_hours_line(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.bot.health_command import health_command

    class AlwaysOn(QuietHours):
        def active(self, now: datetime | None = None) -> bool:
            return True

    monkeypatch.setattr(loudness, "_policy", AlwaysOn(enabled=True, tz=LONDON))
    handler = health_command(start_time=datetime.now(timezone.utc))
    message = MagicMock()
    message.answer = AsyncMock()
    await handler(message)
    text = message.answer.call_args.args[0]
    assert "*Quiet hours:* 🌙 23:00 to 07:00, on now: only urgent alerts ring" in text
