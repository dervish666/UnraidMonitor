import pytest
from unittest.mock import MagicMock, AsyncMock


@pytest.mark.asyncio
async def test_resources_command_summary():
    """Test /resources shows all containers."""
    from src.bot.resources_command import resources_command
    from src.monitors.resource_monitor import ContainerStats
    from src.config import ResourceConfig

    mock_resource_monitor = MagicMock()
    mock_resource_monitor._config = ResourceConfig()
    mock_resource_monitor.get_all_stats = AsyncMock(return_value=[
        ContainerStats("plex", 65.0, 78.0, 4_200_000_000, 8_000_000_000),
        ContainerStats("radarr", 12.0, 45.0, 1_200_000_000, 4_000_000_000),
    ])

    handler = resources_command(mock_resource_monitor)

    message = MagicMock()
    message.text = "/resources"
    message.answer = AsyncMock()
    message.bot.send_chat_action = AsyncMock()

    await handler(message)

    message.answer.assert_called_once()
    response = message.answer.call_args[0][0]

    assert "Container Resources" in response
    assert "plex" in response
    assert "radarr" in response
    assert "65" in response  # CPU
    assert "78" in response  # Memory


@pytest.mark.asyncio
async def test_resources_command_specific_container():
    """Test /resources <name> shows detailed view."""
    from src.bot.resources_command import resources_command
    from src.monitors.resource_monitor import ContainerStats
    from src.config import ResourceConfig

    mock_resource_monitor = MagicMock()
    mock_resource_monitor._config = ResourceConfig()
    mock_resource_monitor.get_container_stats = AsyncMock(return_value=ContainerStats(
        "plex", 65.0, 78.0, 4_200_000_000, 8_000_000_000
    ))

    handler = resources_command(mock_resource_monitor)

    message = MagicMock()
    message.text = "/resources plex"
    message.answer = AsyncMock()

    await handler(message)

    message.answer.assert_called_once()
    response = message.answer.call_args[0][0]

    assert "Resources: plex" in response
    assert "CPU:" in response
    assert "Memory:" in response
    assert "threshold" in response


@pytest.mark.asyncio
async def test_resources_command_container_not_found():
    """Test /resources <name> with unknown container."""
    from src.bot.resources_command import resources_command

    mock_resource_monitor = MagicMock()
    mock_resource_monitor.get_container_stats = AsyncMock(return_value=None)

    handler = resources_command(mock_resource_monitor)

    message = MagicMock()
    message.text = "/resources nonexistent"
    message.answer = AsyncMock()

    await handler(message)

    message.answer.assert_called_once()
    response = message.answer.call_args[0][0]

    assert "not found" in response.lower() or "not running" in response.lower()


@pytest.mark.asyncio
async def test_resources_command_no_containers():
    """Test /resources with no running containers."""
    from src.bot.resources_command import resources_command

    mock_resource_monitor = MagicMock()
    mock_resource_monitor.get_all_stats = AsyncMock(return_value=[])

    handler = resources_command(mock_resource_monitor)

    message = MagicMock()
    message.text = "/resources"
    message.answer = AsyncMock()
    message.bot.send_chat_action = AsyncMock()

    await handler(message)

    message.answer.assert_called_once()
    response = message.answer.call_args[0][0]

    assert "no running containers" in response.lower() or "no containers" in response.lower()


def test_resources_command_in_help():
    """Test that /resources is documented in help section content."""
    from src.bot.commands import _HELP_SECTIONS
    containers_content = _HELP_SECTIONS["containers"][2]
    assert "/resources" in containers_content


async def test_resources_partial_name_resolves_to_the_container():
    """/resources rad is documented to mean radarr. The name used to go to
    Docker as typed, where only an exact name exists."""
    from src.bot.resources_command import resources_command
    from src.config import ResourceConfig
    from src.models import ContainerInfo
    from src.monitors.resource_monitor import ContainerStats
    from src.state import ContainerStateManager

    state = ContainerStateManager()
    state.update(ContainerInfo("radarr", "running", None, "linuxserver/radarr", None))
    state.update(ContainerInfo("plex", "running", None, "plexinc/pms-docker", None))
    monitor = MagicMock()
    monitor._config = ResourceConfig()

    async def stats_for(name):  # Docker knows only exact names
        if name == "radarr":
            return ContainerStats("radarr", 12.0, 45.0, 1_200_000_000, 4_000_000_000)
        return None
    monitor.get_container_stats = AsyncMock(side_effect=stats_for)

    message = MagicMock()
    message.text = "/resources rad"
    message.answer = AsyncMock()
    await resources_command(monitor, state)(message)

    monitor.get_container_stats.assert_awaited_once_with("radarr")
    assert "Resources: radarr" in message.answer.call_args[0][0]


async def test_resources_ambiguous_name_lists_the_matches():
    from src.bot.resources_command import resources_command
    from src.models import ContainerInfo
    from src.state import ContainerStateManager

    state = ContainerStateManager()
    state.update(ContainerInfo("sonarr", "running", None, "img", None))
    state.update(ContainerInfo("sonarr_4k", "running", None, "img", None))
    monitor = MagicMock()
    monitor.get_container_stats = AsyncMock()

    message = MagicMock()
    message.text = "/resources son"
    message.answer = AsyncMock()
    await resources_command(monitor, state)(message)

    monitor.get_container_stats.assert_not_awaited()
    text = message.answer.call_args[0][0]
    assert "Multiple matches" in text and "sonarr\\_4k" in text
