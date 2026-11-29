"""The notification relay's fetch failures show on /health.

The relay used to log a failed fetch and nothing else, so /health showed
"Notifications: ✅" while every poll failed. It keeps its own PollHealth,
outside the shared Unraid outage ladder: a feed that fails on its own must
not page "Unraid API unavailable, array state unknown".
"""

from unittest.mock import AsyncMock, MagicMock

from src.bot.health_command import _unraid_status
from src.config import UnraidConfig
from src.unraid.monitors.notification_monitor import UnraidNotificationMonitor


def _relay(fetch: AsyncMock) -> UnraidNotificationMonitor:
    client = MagicMock()
    client.get_notifications = fetch
    on_alert = AsyncMock(return_value=True)
    relay = UnraidNotificationMonitor(client, UnraidConfig(enabled=True), on_alert)
    relay._running = True
    return relay


async def test_failed_fetches_build_a_streak_and_a_success_clears_it():
    fetch = AsyncMock(side_effect=[RuntimeError("Forbidden resource"), RuntimeError("Forbidden resource"), []])
    relay = _relay(fetch)

    await relay.check_once()
    await relay.check_once()
    assert relay.poll_health.consecutive_failures == 2
    assert relay.poll_health.last_error == "Forbidden resource"

    await relay.check_once()
    assert relay.poll_health.consecutive_failures == 0
    assert relay.poll_health.last_success is not None


async def test_health_shows_the_failing_relay():
    relay = _relay(AsyncMock(side_effect=RuntimeError("Forbidden resource")))
    for _ in range(3):
        await relay.check_once()
    client = MagicMock()
    client.is_connected = True
    client.last_error = None

    item = _unraid_status(client, None, None, relay)

    row = [line for line in item.health if "Notifications" in line][0]
    assert "🔴" in row
    assert "3 failed polls" in row
    assert "Forbidden resource" in row


async def test_health_shows_a_working_relay_with_its_last_poll():
    relay = _relay(AsyncMock(return_value=[]))
    await relay.check_once()
    client = MagicMock()
    client.is_connected = True
    client.last_error = None

    row = [line for line in _unraid_status(client, None, None, relay).health if "Notifications" in line][0]
    assert "✅" in row
    assert "last poll" in row
