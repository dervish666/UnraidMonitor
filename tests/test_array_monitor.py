import pytest
from unittest.mock import MagicMock, AsyncMock


@pytest.mark.asyncio
async def test_array_monitor_alerts_on_high_disk_temp():
    """Test array monitor alerts when disk temp exceeds threshold."""
    from src.unraid.monitors.array_monitor import ArrayMonitor

    mock_client = MagicMock()
    mock_client.get_array_status = AsyncMock(return_value={
        "state": "STARTED",
        "disks": [{"name": "disk1", "temp": 55, "status": "DISK_OK"}],
        "parities": [],
        "caches": [],
        "capacity": {"kilobytes": {"used": "1000", "total": "10000", "free": "9000"}},
    })

    mock_config = MagicMock()
    mock_config.disk_temp_threshold = 50
    mock_config.array_usage_threshold = 85
    mock_config.poll_array_seconds = 300

    mock_mute = MagicMock()
    mock_mute.is_array_muted.return_value = False

    alerts = []
    async def capture_alert(**kwargs):
        alerts.append(kwargs)
        return True

    monitor = ArrayMonitor(mock_client, mock_config, capture_alert, mock_mute)
    await monitor.check_once()

    assert len(alerts) == 1
    assert "disk1" in alerts[0]["message"]
    assert "55" in alerts[0]["message"]


@pytest.mark.asyncio
async def test_array_monitor_alerts_on_disk_problem():
    """Test array monitor alerts on disk status problem."""
    from src.unraid.monitors.array_monitor import ArrayMonitor

    mock_client = MagicMock()
    mock_client.get_array_status = AsyncMock(return_value={
        "state": "STARTED",
        "disks": [{"name": "disk1", "temp": 35, "status": "DISK_DSBL"}],
        "parities": [],
        "caches": [],
        "capacity": {"kilobytes": {"used": "1000", "total": "10000", "free": "9000"}},
    })

    mock_config = MagicMock()
    mock_config.disk_temp_threshold = 50
    mock_config.array_usage_threshold = 85
    mock_config.poll_array_seconds = 300

    mock_mute = MagicMock()
    mock_mute.is_array_muted.return_value = False

    alerts = []
    async def capture_alert(**kwargs):
        alerts.append(kwargs)
        return True

    monitor = ArrayMonitor(mock_client, mock_config, capture_alert, mock_mute)
    await monitor.check_once()

    assert len(alerts) == 1
    assert "Problem" in alerts[0]["title"]


@pytest.mark.asyncio
async def test_array_monitor_respects_mute():
    """Test array monitor doesn't alert when muted."""
    from src.unraid.monitors.array_monitor import ArrayMonitor

    mock_client = MagicMock()
    mock_client.get_array_status = AsyncMock(return_value={
        "state": "STARTED",
        "disks": [{"name": "disk1", "temp": 55, "status": "DISK_OK"}],
        "parities": [],
        "caches": [],
        "capacity": {"kilobytes": {"used": "1000", "total": "10000", "free": "9000"}},
    })

    mock_config = MagicMock()
    mock_config.disk_temp_threshold = 50
    mock_config.array_usage_threshold = 85

    mock_mute = MagicMock()
    mock_mute.is_array_muted.return_value = True  # MUTED

    alerts = []
    async def capture_alert(**kwargs):
        alerts.append(kwargs)
        return True

    monitor = ArrayMonitor(mock_client, mock_config, capture_alert, mock_mute)
    await monitor.check_once()

    assert len(alerts) == 0  # No alerts when muted


@pytest.mark.asyncio
async def test_array_monitor_tracks_alerted_disks():
    """Test that array monitor doesn't re-alert for the same disk."""
    from src.unraid.monitors.array_monitor import ArrayMonitor

    mock_client = MagicMock()
    mock_client.get_array_status = AsyncMock(return_value={
        "state": "STARTED",
        "disks": [{"name": "disk1", "temp": 55, "status": "DISK_OK"}],
        "parities": [],
        "caches": [],
        "capacity": {"kilobytes": {"used": "1000", "total": "10000", "free": "9000"}},
    })

    mock_config = MagicMock()
    mock_config.disk_temp_threshold = 50
    mock_config.array_usage_threshold = 85

    mock_mute = MagicMock()
    mock_mute.is_array_muted.return_value = False

    alerts = []
    async def capture_alert(**kwargs):
        alerts.append(kwargs)
        return True

    monitor = ArrayMonitor(mock_client, mock_config, capture_alert, mock_mute)

    # First check should alert
    await monitor.check_once()
    assert len(alerts) == 1

    # Second check should NOT alert (same disk, same problem)
    await monitor.check_once()
    assert len(alerts) == 1  # Still only 1 alert


@pytest.mark.asyncio
async def test_array_monitor_clear_alert_state():
    """Test that clearing alert state allows re-alerting."""
    from src.unraid.monitors.array_monitor import ArrayMonitor

    mock_client = MagicMock()
    mock_client.get_array_status = AsyncMock(return_value={
        "state": "STARTED",
        "disks": [{"name": "disk1", "temp": 55, "status": "DISK_OK"}],
        "parities": [],
        "caches": [],
        "capacity": {"kilobytes": {"used": "1000", "total": "10000", "free": "9000"}},
    })

    mock_config = MagicMock()
    mock_config.disk_temp_threshold = 50
    mock_config.array_usage_threshold = 85

    mock_mute = MagicMock()
    mock_mute.is_array_muted.return_value = False

    alerts = []
    async def capture_alert(**kwargs):
        alerts.append(kwargs)
        return True

    monitor = ArrayMonitor(mock_client, mock_config, capture_alert, mock_mute)

    # First check should alert
    await monitor.check_once()
    assert len(alerts) == 1

    # Clear alert state (simulating unmute)
    monitor.clear_alert_state()

    # Second check should alert again
    await monitor.check_once()
    assert len(alerts) == 2  # Now we have 2 alerts


@pytest.mark.asyncio
async def test_array_monitor_capacity_warning():
    """Test array monitor alerts on high capacity usage."""
    from src.unraid.monitors.array_monitor import ArrayMonitor

    mock_client = MagicMock()
    mock_client.get_array_status = AsyncMock(return_value={
        "state": "STARTED",
        "disks": [],
        "parities": [],
        "caches": [],
        "capacity": {"kilobytes": {"used": "9000", "total": "10000", "free": "1000"}},
    })

    mock_config = MagicMock()
    mock_config.disk_temp_threshold = 50
    mock_config.array_usage_threshold = 85  # 90% > 85%

    mock_mute = MagicMock()
    mock_mute.is_array_muted.return_value = False

    alerts = []
    async def capture_alert(**kwargs):
        alerts.append(kwargs)
        return True

    monitor = ArrayMonitor(mock_client, mock_config, capture_alert, mock_mute)
    await monitor.check_once()

    assert len(alerts) == 1
    assert "Capacity Warning" in alerts[0]["title"]
    assert "90.0%" in alerts[0]["message"]


@pytest.mark.asyncio
async def test_array_monitor_checks_all_disk_types():
    """Test array monitor checks data disks, parity, and cache."""
    from src.unraid.monitors.array_monitor import ArrayMonitor

    mock_client = MagicMock()
    mock_client.get_array_status = AsyncMock(return_value={
        "state": "STARTED",
        "disks": [{"name": "disk1", "temp": 55, "status": "DISK_OK"}],
        "parities": [{"name": "parity1", "temp": 60, "status": "DISK_OK"}],
        "caches": [{"name": "cache1", "temp": 45, "status": "DISK_DSBL"}],
        "capacity": {"kilobytes": {"used": "1000", "total": "10000", "free": "9000"}},
    })

    mock_config = MagicMock()
    mock_config.disk_temp_threshold = 50
    mock_config.array_usage_threshold = 85

    mock_mute = MagicMock()
    mock_mute.is_array_muted.return_value = False

    alerts = []
    async def capture_alert(**kwargs):
        alerts.append(kwargs)
        return True

    monitor = ArrayMonitor(mock_client, mock_config, capture_alert, mock_mute)
    await monitor.check_once()

    # Should have 3 alerts: disk1 temp, parity1 temp, cache1 status
    assert len(alerts) == 3

    # Verify different disk types in alerts
    titles = [alert["title"] for alert in alerts]
    assert any("Data Disk" in title for title in titles)
    assert any("Parity Disk" in title for title in titles)
    assert any("Cache Disk" in title for title in titles)


@pytest.mark.asyncio
async def test_disk_temp_flapping_at_threshold_alerts_once():
    """51/50/51°C around a 50°C threshold is one alert, not one per poll.

    The episode closes with one recovery message once the disk is at or under
    45°C (threshold * EPISODE_RECOVERY_RATIO); 47°C is inside the band and
    stays quiet. It used to re-arm silently at 48°C with no recovery message.
    """
    from src.unraid.monitors.array_monitor import ArrayMonitor

    temps = iter([51, 50, 51, 49, 51, 47, 51, 45, 51])

    async def status():
        return {
            "state": "STARTED",
            "disks": [{"name": "disk1", "temp": next(temps), "status": "DISK_OK"}],
            "parities": [],
            "caches": [],
            "capacity": {"kilobytes": {"used": "1000", "total": "10000", "free": "9000"}},
        }

    mock_client = MagicMock()
    mock_client.get_array_status = status
    mock_config = MagicMock()
    mock_config.disk_temp_threshold = 50
    mock_config.array_usage_threshold = 85
    mock_mute = MagicMock()
    mock_mute.is_array_muted.return_value = False
    alerts = []

    async def capture_alert(**kwargs):
        alerts.append(kwargs)
        return True

    monitor = ArrayMonitor(mock_client, mock_config, capture_alert, mock_mute)
    for _ in range(7):
        await monitor.check_once()
    assert len(alerts) == 1  # 51, 50, 51, 49, 51, 47, 51: never down to 45

    await monitor.check_once()  # 45: closes the episode
    await monitor.check_once()  # 51: a new one
    assert [a["title"] for a in alerts] == [
        "💾 Data Disk High Temperature",
        "Data Disk Temperature Normal",
        "💾 Data Disk High Temperature",
    ]
    assert alerts[1]["alert_type"] == "recovery"


async def test_array_loop_crash_is_visible_to_background_tasks():
    """The loop used to run in an untracked task while start() returned at
    boot, so the tracked 'unraid-array' task finished cleanly and a crash of
    the real loop never reached any_monitor_alive(). A bad poll interval (the
    sleep raises) is a crash the loop's own except does not catch."""
    import asyncio
    from unittest.mock import AsyncMock, MagicMock
    from src.background import _BackgroundTasks
    from src.unraid.monitors.array_monitor import ArrayMonitor

    client = MagicMock()
    client.get_array_status = AsyncMock(return_value={"state": "STARTED", "disks": []})
    config = MagicMock()
    config.poll_array_seconds = None  # asyncio.sleep(None) raises TypeError
    monitor = ArrayMonitor(client, config, on_alert=AsyncMock(return_value=True),
                           mute_manager=MagicMock(is_array_muted=MagicMock(return_value=False)))

    bg = _BackgroundTasks()
    task = asyncio.create_task(monitor.start(), name="unraid-array")
    bg.add_task(task)
    assert bg.any_monitor_alive() is True

    await asyncio.gather(task, return_exceptions=True)

    assert isinstance(task.exception(), TypeError)
    assert bg.dead_tasks == ["unraid-array"]
    assert bg.any_monitor_alive() is False
    assert monitor.is_running is False


async def test_array_stop_ends_a_sleeping_loop_and_shutdown_completes():
    import asyncio
    from unittest.mock import AsyncMock, MagicMock
    from src.background import _BackgroundTasks
    from src.unraid.monitors.array_monitor import ArrayMonitor

    client = MagicMock()
    client.get_array_status = AsyncMock(return_value={"state": "STARTED", "disks": []})
    config = MagicMock()
    config.poll_array_seconds = 3600
    monitor = ArrayMonitor(client, config, on_alert=AsyncMock(return_value=True),
                           mute_manager=MagicMock(is_array_muted=MagicMock(return_value=False)))

    bg = _BackgroundTasks()
    bg.unraid_array_monitor = monitor
    task = asyncio.create_task(monitor.start(), name="unraid-array")
    bg.add_task(task)
    for _ in range(5):
        await asyncio.sleep(0)
    assert client.get_array_status.await_count == 1
    assert not task.done()  # asleep between polls, still tracked

    await asyncio.wait_for(bg.shutdown(), timeout=2)

    assert task.done()
    assert monitor.is_running is False
    assert bg.dead_tasks == []
