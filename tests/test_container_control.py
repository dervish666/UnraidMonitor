import pytest
from unittest.mock import MagicMock, patch


def test_container_controller_is_protected():
    """Test that protected containers are identified."""
    from src.services.container_control import ContainerController

    mock_client = MagicMock()
    controller = ContainerController(
        docker_client=mock_client,
        protected_containers=["mariadb", "unraid-monitor-bot"],
    )

    assert controller.is_protected("mariadb") is True
    assert controller.is_protected("unraid-monitor-bot") is True
    assert controller.is_protected("radarr") is False


@pytest.mark.asyncio
async def test_container_controller_restart():
    """Test restart stops and starts container."""
    from src.services.container_control import ContainerController

    mock_container = MagicMock()
    mock_client = MagicMock()
    mock_client.containers.get.return_value = mock_container

    controller = ContainerController(docker_client=mock_client, protected_containers=[])

    result = await controller.restart("radarr")

    mock_container.restart.assert_called_once()
    assert "restarted" in result.lower()


@pytest.mark.asyncio
async def test_container_controller_stop():
    """Test stop container."""
    from src.services.container_control import ContainerController

    mock_container = MagicMock()
    mock_container.status = "running"
    mock_client = MagicMock()
    mock_client.containers.get.return_value = mock_container

    controller = ContainerController(docker_client=mock_client, protected_containers=[])

    result = await controller.stop("radarr")

    mock_container.stop.assert_called_once()
    assert "stopped" in result.lower()


@pytest.mark.asyncio
async def test_container_controller_stop_already_stopped():
    """Test stop on already stopped container."""
    from src.services.container_control import ContainerController

    mock_container = MagicMock()
    mock_container.status = "exited"
    mock_client = MagicMock()
    mock_client.containers.get.return_value = mock_container

    controller = ContainerController(docker_client=mock_client, protected_containers=[])

    result = await controller.stop("radarr")

    mock_container.stop.assert_not_called()
    assert "already stopped" in result.lower()


@pytest.mark.asyncio
async def test_container_controller_start():
    """Test start container."""
    from src.services.container_control import ContainerController

    mock_container = MagicMock()
    mock_container.status = "exited"
    mock_client = MagicMock()
    mock_client.containers.get.return_value = mock_container

    controller = ContainerController(docker_client=mock_client, protected_containers=[])

    result = await controller.start("radarr")

    mock_container.start.assert_called_once()
    assert "started" in result.lower()


@pytest.mark.asyncio
async def test_container_controller_start_already_running():
    """Test start on already running container."""
    from src.services.container_control import ContainerController

    mock_container = MagicMock()
    mock_container.status = "running"
    mock_client = MagicMock()
    mock_client.containers.get.return_value = mock_container

    controller = ContainerController(docker_client=mock_client, protected_containers=[])

    result = await controller.start("radarr")

    mock_container.start.assert_not_called()
    assert "already running" in result.lower()


@pytest.mark.asyncio
async def test_container_controller_not_found():
    """Test handling of container not found."""
    import docker
    from src.services.container_control import ContainerController

    mock_client = MagicMock()
    mock_client.containers.get.side_effect = docker.errors.NotFound("not found")

    controller = ContainerController(docker_client=mock_client, protected_containers=[])

    result = await controller.restart("nonexistent")

    assert "not found" in result.lower()


def _docker_with(status: str | None, health: str | None = None) -> tuple[MagicMock, MagicMock]:
    import docker

    client = MagicMock()
    container = MagicMock()
    if status is None:
        client.containers.get.side_effect = docker.errors.NotFound("No such container: radarr")
        return client, container
    container.status = status
    state: dict = {"Status": status, "Running": status == "running"}
    if health:
        state["Health"] = {"Status": health}
    container.attrs = {"State": state}
    client.containers.get.return_value = container
    return client, container


@pytest.mark.parametrize("status,health", [
    ("exited", "unhealthy"),   # stopped by the user; keeps its last health status
    ("running", "healthy"),    # recovered on its own
    ("running", "starting"),   # already restarted by someone else
    ("running", None),         # recreated under the same name without a healthcheck
    (None, None),              # removed
])
async def test_restart_if_unhealthy_leaves_a_container_that_no_longer_needs_it(status, health):
    from src.services.container_control import ContainerController

    client, container = _docker_with(status, health)
    controller = ContainerController(docker_client=client, protected_containers=[])

    assert await controller.restart_if_unhealthy("radarr") is None
    container.restart.assert_not_called()
    container.start.assert_not_called()


async def test_restart_if_unhealthy_restarts_a_running_unhealthy_container():
    from src.services.container_control import ContainerController

    client, container = _docker_with("running", "unhealthy")
    controller = ContainerController(docker_client=client, protected_containers=[])

    result = await controller.restart_if_unhealthy("radarr")

    assert result is not None and result.startswith("✅")
    container.restart.assert_called_once()


async def test_restart_if_unhealthy_reports_a_docker_error_as_failed():
    from src.services.container_control import ContainerController

    client, container = _docker_with("running", "unhealthy")
    container.restart.side_effect = RuntimeError("daemon busy")
    controller = ContainerController(docker_client=client, protected_containers=[])

    result = await controller.restart_if_unhealthy("radarr")

    assert result is not None and result.startswith("❌")
