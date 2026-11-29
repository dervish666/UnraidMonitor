import pytest
from unittest.mock import MagicMock, AsyncMock
from datetime import datetime, timezone, timedelta


def test_format_uptime_iso_timestamp():
    """Test format_uptime with ISO timestamp."""
    from src.bot.unraid_commands import format_boot_uptime as format_uptime
    from unittest.mock import patch

    # Mock current time to 24 days, 5 hours after boot
    boot_time = datetime(2026, 1, 2, 18, 14, 24, 693000, tzinfo=timezone.utc)
    mock_now = boot_time + timedelta(days=24, hours=5, minutes=30)

    with patch("src.bot.unraid_commands.datetime") as mock_datetime:
        mock_datetime.now.return_value = mock_now
        mock_datetime.fromisoformat = datetime.fromisoformat

        result = format_uptime("2026-01-02T18:14:24.693Z")

        assert result == "24d 5h 30m"


def test_format_uptime_already_formatted():
    """Test format_uptime with already formatted string."""
    from src.bot.unraid_commands import format_boot_uptime as format_uptime

    result = format_uptime("5 days, 3 hours")
    assert result == "5 days, 3 hours"


def test_format_uptime_empty():
    """Test format_uptime with empty string."""
    from src.bot.unraid_commands import format_boot_uptime as format_uptime

    result = format_uptime("")
    assert result == "Unknown"


def test_format_uptime_none():
    """Test format_uptime with None."""
    from src.bot.unraid_commands import format_boot_uptime as format_uptime

    result = format_uptime(None)
    assert result == "Unknown"


@pytest.mark.asyncio
async def test_server_command_shows_metrics():
    """Test /server shows system metrics."""
    from src.bot.unraid_commands import server_command

    mock_monitor = MagicMock()
    mock_monitor.get_current_metrics = AsyncMock(return_value={
        "cpu_percent": 25.5,
        "cpu_temperature": 45.0,
        "memory_percent": 60.0,
        "memory_used": 1024 * 1024 * 1024 * 32,
        "uptime": "5 days, 3 hours",
    })

    handler = server_command(mock_monitor)

    message = MagicMock()
    message.text = "/server"
    message.answer = AsyncMock()
    message.bot.send_chat_action = AsyncMock()

    await handler(message)

    message.answer.assert_called_once()
    response = message.answer.call_args[0][0]

    assert "25.5" in response or "25.5%" in response  # CPU
    assert "45" in response  # Temp
    assert "60" in response  # Memory
    assert "5 days" in response  # Uptime


@pytest.mark.asyncio
async def test_server_command_detailed():
    """Test /server detailed shows more info."""
    from src.bot.unraid_commands import server_command

    mock_monitor = MagicMock()
    mock_monitor.get_current_metrics = AsyncMock(return_value={
        "cpu_percent": 25.5,
        "cpu_temperature": 45.0,
        "cpu_power": 55.0,
        "memory_percent": 60.0,
        "memory_used": 1024 * 1024 * 1024 * 32,
        "swap_percent": 5.0,
        "uptime": "5 days, 3 hours",
    })
    mock_monitor.get_array_status = AsyncMock(return_value={
        "state": "STARTED",
        "capacity": {
            "kilobytes": {"free": "11476754432", "used": "34729066496", "total": "46205820928"},
            "disks": {"free": "22", "used": "8", "total": "30"},
        },
        "caches": [{"name": "cache", "size": 976761560, "temp": 37, "status": "DISK_OK", "fsSize": 976761560, "fsUsed": 808000000}],
    })

    handler = server_command(mock_monitor)

    message = MagicMock()
    message.text = "/server detailed"
    message.answer = AsyncMock()
    message.bot.send_chat_action = AsyncMock()

    await handler(message)

    message.answer.assert_called_once()
    response = message.answer.call_args[0][0]

    assert "Array" in response
    assert "STARTED" in response


@pytest.mark.asyncio
async def test_server_command_not_connected():
    """Test /server when Unraid not connected."""
    from src.bot.unraid_commands import server_command

    mock_monitor = MagicMock()
    mock_monitor.get_current_metrics = AsyncMock(return_value=None)
    mock_monitor.get_array_status = AsyncMock(return_value=None)

    handler = server_command(mock_monitor)

    message = MagicMock()
    message.text = "/server"
    message.answer = AsyncMock()
    message.bot.send_chat_action = AsyncMock()

    await handler(message)

    message.answer.assert_called_once()
    response = message.answer.call_args[0][0]

    assert "unavailable" in response.lower() or "error" in response.lower()


@pytest.mark.asyncio
async def test_mute_server_command(tmp_path):
    """Test /mute-server mutes all server alerts."""
    from src.bot.unraid_commands import mute_server_command
    from src.alerts.server_mute_manager import ServerMuteManager

    json_file = tmp_path / "server_mutes.json"
    mute_manager = ServerMuteManager(json_path=str(json_file))

    handler = mute_server_command(mute_manager)

    message = MagicMock()
    message.text = "/mute-server 2h"
    message.answer = AsyncMock()

    await handler(message)

    message.answer.assert_called_once()
    response = message.answer.call_args[0][0]

    assert "Muted" in response
    assert mute_manager.is_server_muted()


@pytest.mark.asyncio
async def test_mute_server_command_no_duration(tmp_path):
    """Test /mute-server without duration shows usage."""
    from src.bot.unraid_commands import mute_server_command
    from src.alerts.server_mute_manager import ServerMuteManager

    json_file = tmp_path / "server_mutes.json"
    mute_manager = ServerMuteManager(json_path=str(json_file))

    handler = mute_server_command(mute_manager)

    message = MagicMock()
    message.text = "/mute-server"
    message.answer = AsyncMock()

    await handler(message)

    message.answer.assert_called_once()
    response = message.answer.call_args[0][0]

    assert "Usage" in response


@pytest.mark.asyncio
async def test_unmute_server_command(tmp_path):
    """Test /unmute-server unmutes all server alerts."""
    from src.bot.unraid_commands import unmute_server_command
    from src.alerts.server_mute_manager import ServerMuteManager
    from datetime import timedelta

    json_file = tmp_path / "server_mutes.json"
    mute_manager = ServerMuteManager(json_path=str(json_file))
    mute_manager.mute_server(timedelta(hours=2))

    handler = unmute_server_command(mute_manager)

    message = MagicMock()
    message.text = "/unmute-server"
    message.answer = AsyncMock()

    await handler(message)

    message.answer.assert_called_once()
    response = message.answer.call_args[0][0]

    assert "Unmuted" in response
    assert not mute_manager.is_server_muted()


def test_unraid_commands_in_help():
    """Test that Unraid commands are in help section content."""
    from src.bot.commands import _HELP_SECTIONS
    server_content = _HELP_SECTIONS["server"][2]
    alerts_content = _HELP_SECTIONS["alerts"][2]

    assert "/server" in server_content
    assert "/array" in server_content
    assert "/disks" in server_content
    # Underscore spellings: Telegram links a tapped command only up to a hyphen.
    assert "/mute\\_server" in alerts_content
    assert "/mute\\_array" in alerts_content
    assert "/mute-server" not in alerts_content


@pytest.mark.asyncio
async def test_array_command():
    """Test /array shows array status."""
    from src.bot.unraid_commands import array_command

    mock_monitor = MagicMock()
    mock_monitor.get_array_status = AsyncMock(return_value={
        "state": "STARTED",
        "capacity": {"kilobytes": {"used": "34729066496", "total": "46205820928", "free": "11476754432"}},
        "disks": [
            {"name": "disk1", "temp": 35, "status": "DISK_OK"},
            {"name": "disk2", "temp": 37, "status": "DISK_OK"},
        ],
        "parities": [{"name": "parity", "temp": 33, "status": "DISK_OK"}],
        "caches": [{"name": "cache", "temp": 38, "status": "DISK_OK"}],
    })

    handler = array_command(mock_monitor)

    message = MagicMock()
    message.text = "/array"
    message.answer = AsyncMock()

    await handler(message)

    message.answer.assert_called_once()
    response = message.answer.call_args[0][0]

    assert "STARTED" in response
    assert "Data disks: 2" in response


@pytest.mark.asyncio
async def test_array_command_with_issues():
    """Test /array shows disk issues."""
    from src.bot.unraid_commands import array_command

    mock_monitor = MagicMock()
    mock_monitor.get_array_status = AsyncMock(return_value={
        "state": "STARTED",
        "capacity": {"kilobytes": {"used": "34729066496", "total": "46205820928", "free": "11476754432"}},
        "disks": [
            {"name": "disk1", "temp": 35, "status": "DISK_OK"},
            {"name": "disk2", "temp": 37, "status": "DISK_OK"},
            {"name": "disk3", "temp": 0, "status": "DISK_DSBL"},
        ],
        "parities": [{"name": "parity", "temp": 33, "status": "DISK_OK"}],
        "caches": [{"name": "cache", "temp": 38, "status": "DISK_OK"}],
    })

    handler = array_command(mock_monitor)

    message = MagicMock()
    message.text = "/array"
    message.answer = AsyncMock()

    await handler(message)

    message.answer.assert_called_once()
    response = message.answer.call_args[0][0]

    assert "Issues" in response or "issues" in response
    assert "disk3" in response
    assert "DSBL" in response


@pytest.mark.asyncio
async def test_disks_command():
    """Test /disks lists all disks with sizes."""
    from src.bot.unraid_commands import disks_command

    mock_monitor = MagicMock()
    # Size is in kilobytes from the API (4 TiB = 4 * 1024^3 KB)
    _1tib_kb = 1024**3
    mock_monitor.get_array_status = AsyncMock(return_value={
        "state": "STARTED",
        "disks": [
            {"name": "disk1", "temp": 35, "status": "DISK_OK", "size": 4 * _1tib_kb},
            {"name": "disk2", "temp": 37, "status": "DISK_OK", "size": 8 * _1tib_kb},
        ],
        "parities": [{"name": "parity", "temp": 33, "status": "DISK_OK", "size": 8 * _1tib_kb}],
        "caches": [{"name": "cache", "temp": 38, "status": "DISK_OK", "size": 1 * _1tib_kb}],
    })

    handler = disks_command(mock_monitor)

    message = MagicMock()
    message.text = "/disks"
    message.answer = AsyncMock()
    message.bot.send_chat_action = AsyncMock()

    await handler(message)

    response = message.answer.call_args[0][0]

    assert "Disk 1" in response
    assert "Disk 2" in response
    assert "Parity disk" in response
    assert "Cache disk" in response
    assert "35" in response  # temp
    assert "4.0TB" in response  # disk1 size (4 TiB)
    assert "8.0TB" in response  # disk2/parity size (8 TiB)


@pytest.mark.asyncio
async def test_mute_array_command(tmp_path):
    """Test /mute-array mutes array alerts."""
    from src.bot.unraid_commands import mute_array_command
    from src.alerts.server_mute_manager import ServerMuteManager

    json_file = tmp_path / "array_mutes.json"
    mute_manager = ServerMuteManager(json_path=str(json_file))

    handler = mute_array_command(mute_manager)

    message = MagicMock()
    message.text = "/mute-array 2h"
    message.answer = AsyncMock()

    await handler(message)

    response = message.answer.call_args[0][0]
    assert "Muted" in response
    assert mute_manager.is_array_muted()


@pytest.mark.asyncio
async def test_unmute_array_command(tmp_path):
    """Test /unmute-array unmutes array alerts."""
    from src.bot.unraid_commands import unmute_array_command
    from src.alerts.server_mute_manager import ServerMuteManager
    from datetime import timedelta

    json_file = tmp_path / "array_mutes.json"
    mute_manager = ServerMuteManager(json_path=str(json_file))
    mute_manager.mute_array(timedelta(hours=2))

    handler = unmute_array_command(mute_manager)

    message = MagicMock()
    message.text = "/unmute-array"
    message.answer = AsyncMock()

    await handler(message)

    response = message.answer.call_args[0][0]
    assert "Unmuted" in response
    assert not mute_manager.is_array_muted()
