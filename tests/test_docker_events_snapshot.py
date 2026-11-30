"""The Docker event monitor's state across a lost send, a reconnect and a bad list.

Each test starts from the dangerous state: an unhealthy alert cut off mid-send,
a health event queued for a container that a reconnect has since replaced, a
reconnect whose list fails, a container whose image lookup fails halfway
through the snapshot. Events go through ``_event_loop`` and the alert task's
real queue, as in production.
"""

import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import docker
import pytest

from src.alerts.manager import AlertManager
from tests.test_docker_events_lifecycle import (
    FakeDocker,
    _alert_task_tick,
    _count,
    _GatedBot,
    _health,
    _monitor,
    _pump,
)


def _saved_ids(path) -> dict[str, Any]:
    return json.loads(path.read_text()) if path.exists() else {}


# -- F2. A send that never returned is not a delivered alert ------------------------


async def test_cancelled_unhealthy_send_is_not_saved_and_is_announced_after_restart(tmp_path):
    """Shutdown cancels the alert task while sonarr's alert waits on Telegram.

    The ledger must not record it as announced: the next start would then
    stay quiet about a container nobody was told is unhealthy.
    """
    path = tmp_path / "unhealthy_alerted.json"
    monitor, _, _, fake, _ = _monitor(tmp_path, alerted_path=str(path))
    bot = _GatedBot()
    monitor.alert_manager = AlertManager(bot, chat_id=1)  # type: ignore[arg-type]
    fake.put("sonarr", health="unhealthy", cid="aaa111")

    sending = asyncio.create_task(
        monitor._handle_health_event(_health("sonarr", "unhealthy", "aaa111")),
    )
    for _ in range(100):
        await asyncio.sleep(0)
        if bot.waiting:
            break
    assert bot.waiting == 1
    sending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await sending

    assert "sonarr" not in _saved_ids(path)
    assert "sonarr" not in monitor._unhealthy_alerted
    assert monitor._unhealthy_pending == {"sonarr": "aaa111"}
    assert monitor._unhealthy_inflight == set()

    # The bot comes back; sonarr is still unhealthy and is announced once.
    again, bot2, _, fake2, _ = _monitor(tmp_path, alerted_path=str(path))
    fake2.put("sonarr", health="unhealthy", cid="aaa111")
    again.RESYNC_RECONCILE_DELAY_SECONDS = 0.0
    again.load_initial_state()
    await _alert_task_tick(again)
    assert _count(bot2, "UNHEALTHY") == 1
    assert _saved_ids(path) == {"sonarr": "aaa111"}


async def test_unhealthy_handling_that_raises_goes_back_to_pending(tmp_path):
    """Auto-heal blew up mid-way: nothing was delivered, so nothing is recorded."""
    path = tmp_path / "unhealthy_alerted.json"
    monitor, _, _, fake, _ = _monitor(tmp_path, alerted_path=str(path))
    fake.put("sonarr", health="unhealthy", cid="aaa111")
    healer = MagicMock()
    healer.is_enabled.return_value = True
    healer.heal = AsyncMock(side_effect=RuntimeError("docker socket closed"))
    monitor.set_auto_healer(healer)

    with pytest.raises(RuntimeError):
        await monitor._handle_health_event(_health("sonarr", "unhealthy", "aaa111"))

    assert "sonarr" not in _saved_ids(path)
    assert "sonarr" not in monitor._unhealthy_alerted
    assert monitor._unhealthy_pending == {"sonarr": "aaa111"}



@pytest.mark.parametrize("replacement_state", ["pending", "announced"])
async def test_a_failed_send_does_not_overwrite_a_replacement_seen_meanwhile(
    tmp_path, replacement_state,
):
    """A's send is in flight when a reconnect finds same-name B unhealthy.

    The resync drops A's mark (another ID) and holds B as pending, or B is
    announced before A's attempt fails. A's cleanup must leave B as it is:
    writing A's ID back made the reconcile pass announce B again under A.
    """
    path = tmp_path / "unhealthy_alerted.json"
    monitor, _, _, fake, _ = _monitor(tmp_path, alerted_path=str(path))
    fake.put("sonarr", health="unhealthy", cid="aaa111")

    async def heal(name: str, notify: bool = True) -> str:
        monitor._unhealthy_alerted.pop(name, None)
        if replacement_state == "pending":
            monitor._unhealthy_pending[name] = "bbb222"
        else:
            monitor._unhealthy_alerted[name] = "bbb222"
        raise RuntimeError("docker socket closed")

    healer = MagicMock()
    healer.is_enabled.return_value = True
    healer.heal = AsyncMock(side_effect=heal)
    monitor.set_auto_healer(healer)

    with pytest.raises(RuntimeError):
        await monitor._handle_health_event(_health("sonarr", "unhealthy", "aaa111"))

    if replacement_state == "pending":
        assert monitor._unhealthy_pending == {"sonarr": "bbb222"}
        assert "sonarr" not in monitor._unhealthy_alerted
    else:
        assert monitor._unhealthy_alerted == {"sonarr": "bbb222"}
        assert monitor._unhealthy_pending == {}
        assert _saved_ids(path) == {"sonarr": "bbb222"}


@pytest.mark.parametrize("replacement_state", ["pending", "announced"])
@pytest.mark.parametrize("outcome", ["send_failed", "gave_up_unsent", "skipped"])
async def test_a_resolved_attempt_does_not_overwrite_a_replacement_seen_meanwhile(
    tmp_path, outcome, replacement_state,
):
    """Same race as above, but A's attempt returns instead of raising.

    A lost send and an unsent give-up put the name back as owed; a skip drops
    it. Each must touch only A's own entries: B, held or announced by a
    reconnect during the await, stays exactly as the reconnect left it.
    """
    path = tmp_path / "unhealthy_alerted.json"
    monitor, _, _, fake, _ = _monitor(tmp_path, alerted_path=str(path))
    fake.put("sonarr", health="unhealthy", cid="aaa111")

    def reconnect_finds_b() -> None:
        monitor._unhealthy_alerted.pop("sonarr", None)
        if replacement_state == "pending":
            monitor._unhealthy_pending["sonarr"] = "bbb222"
        else:
            monitor._unhealthy_alerted["sonarr"] = "bbb222"

    if outcome == "send_failed":
        async def send(**_: Any) -> bool:
            reconnect_finds_b()
            return False

        monitor.alert_manager = MagicMock()
        monitor.alert_manager.send_health_alert = AsyncMock(side_effect=send)
    else:
        async def heal(name: str, notify: bool = True) -> str:
            reconnect_finds_b()
            return "gave_up" if outcome == "gave_up_unsent" else "skipped"

        healer = MagicMock()
        healer.is_enabled.return_value = True
        healer.heal = AsyncMock(side_effect=heal)
        healer.give_up_announced.return_value = False
        monitor.set_auto_healer(healer)

    await monitor._handle_health_event(_health("sonarr", "unhealthy", "aaa111"))

    if replacement_state == "pending":
        assert monitor._unhealthy_pending == {"sonarr": "bbb222"}
        assert "sonarr" not in monitor._unhealthy_alerted
    else:
        assert monitor._unhealthy_alerted == {"sonarr": "bbb222"}
        assert monitor._unhealthy_pending == {}
        assert _saved_ids(path) == {"sonarr": "bbb222"}


# -- F3. A health event queued before a reconnect is stale after it -----------------


async def test_health_event_queued_before_a_reconnect_does_not_reannounce_the_replacement(
    tmp_path,
):
    """sonarr (ID A) goes unhealthy; its event is queued, then the stream breaks.

    While the bot reconnects, sonarr is recreated (ID B) and is unhealthy too.
    The reconnect's list announces B. The old event for A, still in the queue,
    must not then announce sonarr a second time and record A in the ledger.
    """
    path = tmp_path / "unhealthy_alerted.json"
    monitor, bot, _, fake, _ = _monitor(tmp_path, alerted_path=str(path))
    monitor.RESYNC_RECONCILE_DELAY_SECONDS = 0.0
    fake.put("sonarr", health="healthy", cid="aaa111")
    with patch("src.monitors.docker_events.docker.DockerClient", return_value=fake.client):
        monitor.connect()

    # A's event reaches the queue; the alert task has not got to it yet.
    fake.put("sonarr", health="unhealthy", cid="aaa111")
    monitor._client.events.return_value = iter([_health("sonarr", "unhealthy", "aaa111")])
    monitor._running = True
    monitor._loop = asyncio.get_running_loop()
    await asyncio.to_thread(monitor._event_loop)
    await asyncio.sleep(0)
    assert monitor._pending_alerts.qsize() == 1

    # The stream broke; sonarr was recreated meanwhile.
    fake.put("sonarr", health="unhealthy", cid="bbb222")
    with patch("src.monitors.docker_events.docker.DockerClient", return_value=fake.client):
        monitor._reconnect()

    # The alert task: the reconcile pass is due, then the queued event.
    await _alert_task_tick(monitor)

    assert _count(bot, "UNHEALTHY") == 1
    assert _saved_ids(path) == {"sonarr": "bbb222"}
    assert monitor._unhealthy_alerted == {"sonarr": "bbb222"}


async def test_health_event_from_the_current_stream_still_alerts(tmp_path):
    """The generation stamp only drops events from before the last connect."""
    monitor, bot, _, fake, _ = _monitor(tmp_path)
    fake.put("sonarr", health="healthy", cid="aaa111")
    with patch("src.monitors.docker_events.docker.DockerClient", return_value=fake.client):
        monitor.connect()

    fake.put("sonarr", health="unhealthy", cid="aaa111")
    await _pump(monitor, [_health("sonarr", "unhealthy", "aaa111")])

    assert _count(bot, "UNHEALTHY") == 1


# -- F4. A failed reconnect is retried before the stream reopens ---------------------


async def test_failed_reconnect_is_retried_before_the_stream_reopens(tmp_path):
    """The stream breaks and the first reconnect's list fails.

    Reopening the old client's stream there leaves poll_health failing on a
    quiet daemon (the census and last_alive read Docker as down) and the
    container list never reloaded. The monitor must reconnect first.
    """
    monitor, _, _, fake, _ = _monitor(tmp_path)
    monitor.alert_manager = None  # no alert task: this test is about the stream loop
    monitor.INITIAL_BACKOFF_SECONDS = 0
    monitor.MAX_BACKOFF_SECONDS = 0
    monitor._backoff_seconds = 0
    fake.put("sonarr", health="healthy", cid="aaa111")
    old_client = fake.client
    calls: list[str] = []

    def event_loop() -> None:
        calls.append("stream")
        if calls.count("stream") == 1:
            raise docker.errors.APIError("stream broke")
        monitor._running = False  # second stream: end the test

    broken = MagicMock()
    broken.containers.list.side_effect = docker.errors.APIError("500 list failed")
    new = FakeDocker()
    new.put("sonarr", health="healthy", cid="aaa111")
    new.put("radarr", health="healthy", cid="bbb222")
    clients = iter([broken, new.client])

    def make_client(**_: Any) -> Any:
        client = next(clients)
        calls.append("connect:fail" if client is broken else "connect:ok")
        return client

    monitor._event_loop = event_loop  # type: ignore[method-assign]
    with patch("src.monitors.docker_events.docker.DockerClient", side_effect=make_client):
        await asyncio.wait_for(monitor.start(), timeout=5)

    assert calls == ["stream", "connect:fail", "connect:ok", "stream"]
    assert monitor._client is new.client and monitor._client is not old_client
    assert monitor.poll_health.consecutive_failures == 0
    assert sorted(monitor.state_manager.get_all_names()) == ["radarr", "sonarr"]


async def test_stop_ends_the_reconnect_retries(tmp_path):
    monitor, _, _, _, _ = _monitor(tmp_path)
    monitor.alert_manager = None
    monitor.INITIAL_BACKOFF_SECONDS = 0
    monitor.MAX_BACKOFF_SECONDS = 0
    monitor._backoff_seconds = 0
    attempts = 0

    def event_loop() -> None:
        raise docker.errors.APIError("stream broke")

    def make_client(**_: Any) -> Any:
        nonlocal attempts
        attempts += 1
        if attempts == 3:
            monitor._running = False
        raise docker.errors.DockerException("connection refused")

    monitor._event_loop = event_loop  # type: ignore[method-assign]
    with patch("src.monitors.docker_events.docker.DockerClient", side_effect=make_client):
        await asyncio.wait_for(monitor.start(), timeout=5)

    assert attempts == 3
    assert monitor.poll_health.consecutive_failures >= 3


# -- F10. A list that fails halfway changes nothing ----------------------------------


def _image_fails(fake: FakeDocker, name: str) -> None:
    """containers.list answered, but this container's image lookup does not."""
    type(fake.by_name[name]).image = PropertyMock(
        side_effect=docker.errors.APIError("500 Server Error: context deadline exceeded"),
    )


def _parse_fails(fake: FakeDocker, name: str) -> None:
    """containers.list answered, but reading this container fails partway through the parse.

    An image lookup error no longer fails the snapshot (parse_container falls
    back to Config.Image), so the failure is put on the container's state.
    """
    type(fake.by_name[name]).attrs = PropertyMock(
        side_effect=docker.errors.APIError("500 Server Error: context deadline exceeded"),
    )


async def test_a_failed_image_lookup_falls_back_to_the_configured_image(tmp_path):
    """One image Docker cannot describe must not keep container monitoring off."""
    monitor, _, _, fake, _ = _monitor(tmp_path)
    monitor._client = None
    fake.put("sonarr", health="healthy", cid="aaa111")
    fake.put("radarr", health="healthy", cid="bbb222")
    _image_fails(fake, "radarr")

    with patch("src.monitors.docker_events.docker.DockerClient", return_value=fake.client):
        monitor.connect()

    assert sorted(monitor.state_manager.get_all_names()) == ["radarr", "sonarr"]
    assert monitor._client is fake.client


async def test_boot_list_failing_halfway_leaves_no_partial_state(tmp_path):
    monitor, _, _, fake, _ = _monitor(tmp_path)
    monitor._client = None
    fake.put("sonarr", health="unhealthy", cid="aaa111")
    fake.put("radarr", health="unhealthy", cid="bbb222")
    _parse_fails(fake, "radarr")

    with patch("src.monitors.docker_events.docker.DockerClient", return_value=fake.client):
        with pytest.raises(docker.errors.APIError):
            monitor.connect()

    assert not monitor.state_manager.get_all_names()
    assert monitor._unhealthy_pending == {}
    assert monitor._unhealthy_alerted == {}
    assert monitor._client is None
    assert not monitor.shared_client.connected
    assert monitor.poll_health.consecutive_failures == 1
    fake.client.close.assert_called_once()


async def test_reconnect_list_failing_halfway_changes_nothing(tmp_path):
    """The reconnect must not strip containers the bad list never got to."""
    path = tmp_path / "unhealthy_alerted.json"
    monitor, _, _, old, _ = _monitor(tmp_path, alerted_path=str(path))
    monitor._client = None
    old.put("sonarr", health="healthy", cid="aaa111")
    old.put("radarr", health="unhealthy", cid="bbb222")
    old.put("plex", health="unhealthy", cid="ccc333")
    with patch("src.monitors.docker_events.docker.DockerClient", return_value=old.client):
        monitor.connect()
    monitor._unhealthy_alerted["radarr"] = "bbb222"
    monitor._unhealthy_pending.pop("radarr", None)
    names = sorted(monitor.state_manager.get_all_names())
    alerted = dict(monitor._unhealthy_alerted)
    pending = dict(monitor._unhealthy_pending)
    sonarr_before = monitor.state_manager.get("sonarr")

    # Plex is gone, sonarr turned unhealthy, and radarr's image lookup fails.
    new = FakeDocker()
    new.put("sonarr", health="unhealthy", cid="aaa111")
    new.put("radarr", health="healthy", cid="bbb222")
    _parse_fails(new, "radarr")
    with patch("src.monitors.docker_events.docker.DockerClient", return_value=new.client):
        with pytest.raises(docker.errors.APIError):
            monitor._reconnect()

    assert sorted(monitor.state_manager.get_all_names()) == names == ["plex", "radarr", "sonarr"]
    assert monitor.state_manager.get("sonarr") == sonarr_before
    assert monitor._unhealthy_alerted == alerted
    assert monitor._unhealthy_pending == pending
    assert monitor._client is old.client
    new.client.close.assert_called_once()
