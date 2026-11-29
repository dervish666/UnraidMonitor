from unittest.mock import AsyncMock, MagicMock

from src.config import AutoHealConfig
from src.services.auto_healer import AutoHealer


def _make(config=None, restart_result="✅ radarr restarted successfully"):
    controller = MagicMock()
    controller.is_protected.return_value = False
    controller.restart_if_unhealthy = AsyncMock(return_value=restart_result)
    config = config or AutoHealConfig(enabled=True, containers=["radarr"], max_restarts=3, window_minutes=60)
    alert = MagicMock()
    alert.send_autoheal_alert = AsyncMock()
    return AutoHealer(config=config, controller=controller, alert_manager=alert), controller, alert


async def test_heals_opted_in_container():
    healer, controller, alert = _make()
    assert healer.is_enabled("radarr") is True
    outcome = await healer.heal("radarr")
    assert outcome == "restarted"
    controller.restart_if_unhealthy.assert_awaited_once_with("radarr")
    alert.send_autoheal_alert.assert_awaited_once()
    assert alert.send_autoheal_alert.call_args.kwargs["gave_up"] is False
    assert alert.send_autoheal_alert.call_args.kwargs["failed"] is False


def test_not_enabled_for_unlisted_container():
    healer, _, _ = _make()
    assert healer.is_enabled("plex") is False


def test_not_enabled_for_protected_container():
    healer, controller, _ = _make()
    controller.is_protected.return_value = True
    assert healer.is_enabled("radarr") is False


def test_disabled_globally():
    healer, _, _ = _make(config=AutoHealConfig(enabled=False, containers=["radarr"], max_restarts=3, window_minutes=60))
    assert healer.is_enabled("radarr") is False


async def test_storm_guard_gives_up_after_max():
    healer, controller, alert = _make()
    for _ in range(3):
        await healer.heal("radarr")
    assert controller.restart_if_unhealthy.await_count == 3
    assert await healer.heal("radarr") == "gave_up"
    assert controller.restart_if_unhealthy.await_count == 3
    assert alert.send_autoheal_alert.call_args.kwargs["gave_up"] is True


async def test_gives_up_alert_sent_once():
    healer, controller, alert = _make()
    for _ in range(5):
        await healer.heal("radarr")
    gave_up_calls = [c for c in alert.send_autoheal_alert.call_args_list if c.kwargs["gave_up"]]
    assert len(gave_up_calls) == 1


async def test_failed_restart_sends_failure_alert():
    healer, controller, alert = _make(restart_result="❌ Failed to restart radarr. Check logs for details.")
    outcome = await healer.heal("radarr")
    assert outcome == "failed"
    kwargs = alert.send_autoheal_alert.call_args.kwargs
    assert kwargs["failed"] is True
    assert kwargs["gave_up"] is False


async def test_failed_restarts_count_toward_storm_guard():
    healer, controller, alert = _make(restart_result="❌ Failed to restart radarr. Check logs for details.")
    for _ in range(3):
        assert await healer.heal("radarr") == "failed"
    assert await healer.heal("radarr") == "gave_up"
    assert controller.restart_if_unhealthy.await_count == 3
    assert alert.send_autoheal_alert.call_args.kwargs["gave_up"] is True


async def test_window_expiry_resets_guard(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr("src.services.auto_healer.time.monotonic", lambda: clock[0])
    healer, controller, alert = _make()
    for _ in range(3):
        await healer.heal("radarr")
    assert await healer.heal("radarr") == "gave_up"
    clock[0] += 61 * 60  # advance past the 60-minute window
    assert await healer.heal("radarr") == "restarted"
    assert controller.restart_if_unhealthy.await_count == 4


# -- Restart notices a Telegram outage swallowed ---------------------------------

def _never_skip(name: str) -> bool:
    return False


async def test_undelivered_restart_notice_is_held_and_resent():
    healer, controller, alert = _make()
    alert.send_autoheal_alert = AsyncMock(side_effect=[False, True])
    assert await healer.heal("radarr") == "restarted"  # the restart does not wait on Telegram
    assert healer.notice_held("radarr")

    assert await healer.retry_notices(skip=_never_skip) is True
    assert not healer.notice_held("radarr")
    assert alert.send_autoheal_alert.await_count == 2
    assert alert.send_autoheal_alert.call_args.kwargs["attempt"] == 1


async def test_newer_restart_notice_replaces_the_held_one():
    healer, controller, alert = _make()
    alert.send_autoheal_alert = AsyncMock(return_value=False)
    await healer.heal("radarr")
    await healer.heal("radarr")

    alert.send_autoheal_alert = AsyncMock(return_value=True)
    await healer.retry_notices(skip=_never_skip)
    alert.send_autoheal_alert.assert_awaited_once()
    assert alert.send_autoheal_alert.call_args.kwargs["attempt"] == 2


async def test_delivered_give_up_drops_the_held_restart_notice():
    healer, controller, alert = _make(config=AutoHealConfig(
        enabled=True, containers=["radarr"], max_restarts=1, window_minutes=60))
    alert.send_autoheal_alert = AsyncMock(side_effect=[False, True])
    await healer.heal("radarr")
    assert await healer.heal("radarr") == "gave_up"
    assert healer.give_up_announced("radarr")
    assert not healer.notice_held("radarr")


async def test_notify_false_restarts_and_holds_without_sending():
    healer, controller, alert = _make(config=AutoHealConfig(
        enabled=True, containers=["radarr"], max_restarts=1, window_minutes=60))
    assert await healer.heal("radarr", notify=False) == "restarted"
    controller.restart_if_unhealthy.assert_awaited_once_with("radarr")
    assert healer.notice_held("radarr")

    assert await healer.heal("radarr", notify=False) == "gave_up"
    assert not healer.give_up_announced("radarr")  # asked again next pass
    alert.send_autoheal_alert.assert_not_awaited()


async def test_retry_notices_stops_at_the_first_failed_send():
    healer, controller, alert = _make(config=AutoHealConfig(
        enabled=True, containers=["radarr", "sonarr"], max_restarts=3, window_minutes=60))
    await healer.heal("radarr", notify=False)
    await healer.heal("sonarr", notify=False)
    alert.send_autoheal_alert = AsyncMock(return_value=False)

    assert await healer.retry_notices(skip=_never_skip) is False
    alert.send_autoheal_alert.assert_awaited_once()
    assert healer.notice_held("radarr") and healer.notice_held("sonarr")


async def test_retry_notices_drops_skipped_containers_unsent():
    healer, controller, alert = _make()
    await healer.heal("radarr", notify=False)
    assert await healer.retry_notices(skip=lambda name: name == "radarr") is True
    assert not healer.notice_held("radarr")
    alert.send_autoheal_alert.assert_not_awaited()


async def test_held_notices_are_bounded_oldest_dropped():
    names = [f"app{i}" for i in range(AutoHealer.MAX_PENDING_NOTICES + 2)]
    healer, controller, alert = _make(config=AutoHealConfig(
        enabled=True, containers=names, max_restarts=3, window_minutes=60))
    for name in names:
        await healer.heal(name, notify=False)
    assert not healer.notice_held("app0") and not healer.notice_held("app1")
    assert all(healer.notice_held(n) for n in names[2:])


async def test_container_no_longer_unhealthy_is_skipped_and_not_counted():
    """The controller found it stopped or healthy: no restart, no notice, no strike."""
    healer, controller, alert = _make()
    controller.restart_if_unhealthy.return_value = None

    assert await healer.heal("radarr") == "skipped"
    assert await healer.heal("radarr") == "skipped"
    assert await healer.heal("radarr") == "skipped"
    alert.send_autoheal_alert.assert_not_awaited()
    assert not healer.notice_held("radarr")

    # Three skips left the guard untouched: the next real one is attempt 1.
    controller.restart_if_unhealthy.return_value = "✅ radarr restarted successfully"
    assert await healer.heal("radarr") == "restarted"
    assert alert.send_autoheal_alert.await_args.kwargs["attempt"] == 1
