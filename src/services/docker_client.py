"""Shared Docker client wrapper for transparent reconnection.

All consumers hold a reference to this wrapper instead of the raw
``docker.DockerClient``.  When the event monitor reconnects, it calls
``replace()`` and every consumer transparently uses the new client.

Consumers are typed as ``DockerClientLike``, the surface both this wrapper and
``docker.DockerClient`` provide, so mypy sees a consumer reaching for an
attribute the wrapper does not proxy. (They used to be typed as the raw client
and handed the wrapper behind a ``type: ignore``: ``info()`` and ``networks``
went missing that way, so the host core count always came from the fallback
and every secondary-network reconnect after a /pull failed.)
``tests/test_docker_client.py`` checks the wrapper against the real client.
"""

from __future__ import annotations

from typing import Any, Protocol

import docker
from docker.errors import InvalidVersion


class DockerClientLike(Protocol):
    """What consumers may use from a Docker client."""

    @property
    def containers(self) -> Any: ...

    @property
    def images(self) -> Any: ...

    @property
    def networks(self) -> Any: ...

    def info(self) -> Any: ...


def running_containers(client: DockerClientLike) -> dict[str, Any]:
    """Every running container by name, for one Docker call. Blocking.

    A plain ``containers.list()`` inspects each container it finds, one
    request apiece. The sparse list carries the ID and the names, which is all
    a caller needs to read stats; ``.name`` is None on those objects, so use
    the keys.
    """
    listed = client.containers.list(filters={"status": "running"}, sparse=True)
    return {name: c for c in listed if (name := _listed_name(c))}


def all_container_names(client: DockerClientLike) -> set[str]:
    """Names of every container, stopped ones included, for one call. Blocking."""
    listed = client.containers.list(all=True, sparse=True)
    return {name for c in listed if (name := _listed_name(c))}


def _listed_name(container: Any) -> str:
    names = container.attrs.get("Names") if isinstance(container.attrs, dict) else None
    if not names:
        return container.name or ""
    # Links add "/other/alias" entries; the container's own name has the one
    # leading slash.
    own: str = next((n for n in names if n.count("/") == 1), names[0])
    return own.lstrip("/")


def memory_stats(container: Any) -> dict[str, Any]:
    """One stats reading, good for memory only. Blocking.

    Docker takes over a second for a normal reading because it samples twice
    to work out CPU. ``one_shot`` skips that. API versions below 1.41 do not
    have it.
    """
    try:
        stats: dict[str, Any] = container.stats(stream=False, one_shot=True)
    except InvalidVersion:
        stats = container.stats(stream=False)
    return stats


class SharedDockerClient:
    """Proxy that delegates to a replaceable Docker client.

    Built with ``None`` when Docker was unreachable at startup, so the
    Unraid and UPS side of the bot can run without it. Until the event
    monitor connects and calls ``replace()``, every Docker call raises
    ``DockerException`` (handled like any daemon outage) instead of the bot
    refusing to start.
    """

    def __init__(self, client: docker.DockerClient | None):
        self._client = client

    @property
    def connected(self) -> bool:
        return self._client is not None

    def _live(self) -> docker.DockerClient:
        if self._client is None:
            raise docker.errors.DockerException("Docker is not connected yet")
        return self._client

    @property
    def client(self) -> docker.DockerClient:
        return self._live()

    @property
    def containers(self) -> Any:
        return self._live().containers

    @property
    def images(self) -> Any:
        return self._live().images

    @property
    def networks(self) -> Any:
        return self._live().networks

    def info(self) -> dict[str, Any]:
        """Daemon-wide facts (``docker info``), e.g. ``NCPU`` for the host core count."""
        result: dict[str, Any] = self._live().info()
        return result

    def replace(self, new_client: docker.DockerClient) -> None:
        """Replace the underlying client (called on reconnect)."""
        self._client = new_client

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
