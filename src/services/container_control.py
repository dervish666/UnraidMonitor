import asyncio
import inspect
import logging
import re
import time
from dataclasses import dataclass
from typing import Any

import docker
import docker.api.network
from docker.types import DeviceRequest
from docker.utils import parse_repository_tag

from src.constants import (
    PULL_FAILED_LOG_TAIL_LINES,
    PULL_HEALTHY_TIMEOUT_SECONDS,
    PULL_READY_POLL_SECONDS,
    PULL_STABLE_SECONDS,
)
from src.services.docker_client import DockerClientLike
from src.utils.restart_guard import hold_restart
from src.utils.sanitize import redact_secrets

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PullTarget:
    """The image a container follows, worked out from the reference it was run with.

    ``configured`` is what the replacement is created from (the container's own
    ``Config.Image`` when that is a name); ``repository`` and ``tag`` are what
    gets pulled, with the tag always explicit so docker-py can never be asked
    for every tag of a repository. ``refusal`` is set when there is nothing to
    pull, and says why in words a user can act on.
    """

    repository: str = ""
    tag: str = ""
    configured: str = ""
    refusal: str = ""
    pinned: bool = False

    @property
    def reference(self) -> str:
        return f"{self.repository}:{self.tag}"


_FULL_IMAGE_ID = re.compile(r"[0-9a-f]{64}")
_SHORT_IMAGE_ID = re.compile(r"[0-9a-f]{1,63}")


def _is_image_id(ref: str, image_id: str | None) -> bool:
    """True when a container was run by image ID rather than by name."""
    if ref.startswith("sha256:"):
        return True
    if _FULL_IMAGE_ID.fullmatch(ref):
        return True
    # A short ID (docker run 3f57d9401f8d) only counts when it is a prefix of
    # the image actually in use, so a short all-hex repo name still works.
    return bool(
        image_id
        and _SHORT_IMAGE_ID.fullmatch(ref)
        and image_id.removeprefix("sha256:").startswith(ref)
    )


def pull_target(configured: object, tags: object, image_id: object) -> PullTarget:
    """What /pull and the image-update check follow for one container.

    The container's ``Config.Image`` is the reference the user chose. Local
    tags are only a fallback for a container run by image ID: an image can
    carry several (``app:edge`` and ``app:stable``), and following the first
    one moved containers onto a different release channel.
    """
    ref = configured.strip() if isinstance(configured, str) else ""
    own_id = image_id if isinstance(image_id, str) else None
    if ref and not _is_image_id(ref, own_id):
        if "@" in ref:
            return PullTarget(
                configured=ref,
                pinned=True,
                refusal=(
                    f"it is pinned to a digest ({ref}), so there is never a newer image "
                    f"at that reference. Point it at a tag to follow updates"
                ),
            )
        repository, tag = parse_repository_tag(ref)
        return PullTarget(repository=repository, tag=tag or "latest", configured=ref)

    tag_list = sorted(
        {t for t in tags if isinstance(t, str) and t}
    ) if isinstance(tags, (list, tuple)) else []
    if len(tag_list) == 1:
        repository, tag = parse_repository_tag(tag_list[0])
        return PullTarget(repository=repository, tag=tag or "latest", configured=tag_list[0])
    if not tag_list:
        return PullTarget(refusal=(
            "it runs from an image ID with no tag, so there is no name to pull a newer image from"
        ))
    return PullTarget(refusal=(
        f"it runs from an image ID tagged {', '.join(tag_list)}, so the bot can't tell "
        f"which tag it should follow"
    ))


def container_image(container: Any) -> Any:
    """The container's image, or None when it was removed. One Docker call."""
    try:
        return getattr(container, "image", None)
    except docker.errors.ImageNotFound:
        return None


def container_pull_target(container: Any, image: Any = None) -> PullTarget:
    """``pull_target`` for a docker-py container model.

    Pass *image* when it has been looked up already.
    """
    attrs = getattr(container, "attrs", None)
    config = attrs.get("Config") if isinstance(attrs, dict) else None
    configured = config.get("Image") if isinstance(config, dict) else None
    if image is None:
        image = container_image(container)
    tags = getattr(image, "tags", None) if image is not None else None
    image_id = getattr(image, "id", None) if image is not None else None
    return pull_target(configured, tags, image_id)


def _replacement_failure(state: dict[str, Any]) -> str | None:
    """Why a just-started replacement is not running properly, or None if it is."""
    status = state.get("Status")
    if state.get("Restarting") or status == "restarting":
        return "the new container kept restarting"
    if state.get("Running") is not True or status in ("exited", "dead", "removing"):
        code = state.get("ExitCode")
        detail = f", exit code {code}" if isinstance(code, int) else ""
        if state.get("OOMKilled"):
            detail += ", out of memory"
        return f"the new container stopped right after starting{detail}"
    health = state.get("Health")
    if isinstance(health, dict) and health.get("Status") == "unhealthy":
        return "the new container's health check failed"
    return None

# Keyword arguments the installed docker-py accepts when connecting a container
# to a network. Network.connect() forwards **kwargs to this method, which
# rejects anything else with a TypeError.
_CONNECT_KWARGS: frozenset[str] = frozenset(
    name
    for name in inspect.signature(
        docker.api.network.NetworkApiMixin.connect_container_to_network
    ).parameters
    if name not in ("self", "container", "net_id")
)


def _endpoint_connect_kwargs(endpoint: dict[str, Any], own_short_id: str) -> dict[str, Any]:
    """Translate a ``docker inspect`` network endpoint into ``Network.connect()`` kwargs.

    Inspect reports the endpoint in API shape (``Aliases``, ``Links``,
    ``IPAMConfig``, ``DriverOpts``); docker-py takes snake_case keywords and
    builds that shape itself. Passing the inspect keys through raised
    "unexpected keyword argument 'Aliases'", so every secondary network with
    an alias or a static IP was dropped after a /pull.

    ``MacAddress`` is left out: inspect reports the address Docker assigned
    even when nobody chose one, and pinning it would carry it to the new
    container as if it had been configured.
    """
    kwargs: dict[str, Any] = {}

    # Engines before API 1.45 also list the container's short ID as an alias.
    # It names the old container, so it is not carried over.
    aliases = [
        a for a in (endpoint.get("Aliases") or [])
        if isinstance(a, str) and a and a != own_short_id
    ]
    if aliases:
        kwargs["aliases"] = aliases

    # Inspect gives "name:alias" strings; docker-py wants (name, alias) pairs
    # and unpacks each item, so a plain string fails in normalize_links().
    links: list[tuple[str, str | None]] = []
    for link in endpoint.get("Links") or []:
        if isinstance(link, str) and link:
            name, _, alias = link.partition(":")
            links.append((name, alias or None))
    if links:
        kwargs["links"] = links

    ipam = endpoint.get("IPAMConfig") or {}
    if ipam.get("IPv4Address"):
        kwargs["ipv4_address"] = ipam["IPv4Address"]
    if ipam.get("IPv6Address"):
        kwargs["ipv6_address"] = ipam["IPv6Address"]
    if ipam.get("LinkLocalIPs"):
        kwargs["link_local_ips"] = list(ipam["LinkLocalIPs"])

    if endpoint.get("DriverOpts"):
        kwargs["driver_opt"] = dict(endpoint["DriverOpts"])

    unsupported = set(kwargs) - _CONNECT_KWARGS
    for name in unsupported:
        logger.warning(f"Installed docker-py cannot set {name} on a network endpoint; skipping it")
        del kwargs[name]
    return kwargs


def _attached_networks(container: Any) -> set[str]:
    """Names of the networks a container is already on, per its inspect data."""
    attrs = getattr(container, "attrs", None)
    if not isinstance(attrs, dict):
        return set()
    networks = (attrs.get("NetworkSettings") or {}).get("Networks") or {}
    return set(networks) if isinstance(networks, dict) else set()


# HostConfig fields copied straight across: inspect key -> docker-py kwarg.
_SIMPLE_HOST_FIELDS: dict[str, str] = {
    "CpusetCpus": "cpuset_cpus",
    "CpusetMems": "cpuset_mems",
    "CpuPeriod": "cpu_period",
    "CpuQuota": "cpu_quota",
    "CpuRealtimePeriod": "cpu_rt_period",
    "CpuRealtimeRuntime": "cpu_rt_runtime",
    "BlkioWeight": "blkio_weight",
    "BlkioWeightDevice": "blkio_weight_device",
    "BlkioDeviceReadBps": "device_read_bps",
    "BlkioDeviceWriteBps": "device_write_bps",
    "BlkioDeviceReadIOps": "device_read_iops",
    "BlkioDeviceWriteIOps": "device_write_iops",
    "MemorySwap": "memswap_limit",
    "MemorySwappiness": "mem_swappiness",
    "OomKillDisable": "oom_kill_disable",
    "OomScoreAdj": "oom_score_adj",
    "PublishAllPorts": "publish_all_ports",
    "UTSMode": "uts_mode",
    "UsernsMode": "userns_mode",
    "CgroupParent": "cgroup_parent",
    "CgroupnsMode": "cgroupns",
    "VolumeDriver": "volume_driver",
    "StorageOpt": "storage_opt",
    "DeviceCgroupRules": "device_cgroup_rules",
    "DnsOptions": "dns_opt",
}

# HostConfig fields _extract_run_config carries itself.
_HANDLED_HOST_FIELDS: frozenset[str] = frozenset({
    "Binds", "Mounts", "ReadonlyRootfs", "VolumesFrom", "PidsLimit", "Init",
    "PortBindings", "RestartPolicy", "NetworkMode", "Privileged", "CapAdd",
    "CapDrop", "Devices", "DeviceRequests", "Runtime", "GroupAdd", "Dns",
    "DnsSearch", "ExtraHosts", "LogConfig", "Tmpfs", "Ulimits", "Sysctls",
    "SecurityOpt", "PidMode", "IpcMode", "ShmSize", "NanoCpus", "CpuShares",
    "Memory", "MemoryReservation", "Links",
    # Refused before anything stops when true: see pull_and_recreate().
    "AutoRemove",
}) | frozenset(_SIMPLE_HOST_FIELDS)

# Filled in by the daemon (or Windows-only), not chosen by the user; a fresh
# container gets the same values on its own.
_DAEMON_HOST_FIELDS: frozenset[str] = frozenset({
    "ConsoleSize", "Isolation", "ContainerIDFile", "KernelMemory", "KernelMemoryTCP",
    "Cgroup", "CpuCount", "CpuPercent", "IOMaximumIOps", "IOMaximumBandwidth",
}) | frozenset({"MaskedPaths", "ReadonlyPaths"})

# The daemon fills these from Privileged and SecurityOpt (both carried), but
# the API also lets a user set them and docker-py cannot. Their default list
# changes between Docker releases, so instead of guessing it the replacement's
# values are checked after create, on the same daemon. Only a path the
# original had and the replacement lacks counts: Unraid keeps containers
# across Docker upgrades, and a newer default list that masks more must not
# make every /pull of an older container stop it and roll back.
_VERIFIED_AFTER_CREATE: tuple[str, ...] = ("MaskedPaths", "ReadonlyPaths")


def _lost_after_create(original: dict[str, Any], replacement: dict[str, Any]) -> list[str]:
    """Daemon-filled HostConfig fields where the replacement lost a path the original had."""
    old = original.get("HostConfig") or {}
    new = replacement.get("HostConfig") or {}
    return [
        key for key in _VERIFIED_AFTER_CREATE
        if set(old.get(key) or []) - set(new.get(key) or [])
    ]


def _create_container_id(containers: Any, image: str, name: str, run_config: dict[str, Any]) -> str:
    """Create the replacement and return its ID, without the follow-up inspect.

    docker-py's ``containers.create()`` is ``api.create_container()`` then
    ``get(id)``. When that get fails the container exists, holds the name, and
    its ID is lost with the exception, so the rollback can neither remove it
    nor rename the original back. Splitting the calls keeps the ID.
    """
    from docker.models.containers import _create_container_args  # type: ignore[attr-defined]

    kwargs = dict(run_config)
    kwargs.setdefault("command", None)
    kwargs.update(image=image, name=name, version=containers.client.api._version)
    # The high-level argument builder has no stop_timeout, and refuses it.
    stop_timeout = kwargs.pop("stop_timeout", None)
    create_args = _create_container_args(kwargs)
    if stop_timeout is not None:
        create_args["stop_timeout"] = stop_timeout
    resp = containers.client.api.create_container(**create_args)
    return str(resp["Id"])

_EMPTY_VALUES: tuple[Any, ...] = (None, "", 0, False, [], {})


def unsupported_recreate_settings(attrs: dict[str, Any]) -> list[str]:
    """HostConfig settings a /pull recreate would silently drop.

    Checked before the original is stopped. Anything listed here is refused,
    because a replacement that quietly loses a setting (a memory cap, a
    capability, a mount) looks healthy and is not the container you had.
    """
    host_config = attrs.get("HostConfig") or {}
    return sorted(
        key for key, value in host_config.items()
        if key not in _HANDLED_HOST_FIELDS
        and key not in _DAEMON_HOST_FIELDS
        and value not in _EMPTY_VALUES
    )


def _primary_endpoint_config(attrs: dict[str, Any]) -> dict[str, Any]:
    """API-shape endpoint config for the primary network, or {} if none needed.

    Only user-defined networks take aliases or a static address; the built-in
    modes (bridge, host, none, container:x) are recreated by name alone.
    """
    mode = (attrs.get("HostConfig") or {}).get("NetworkMode") or ""
    if mode in ("", "default", "bridge", "host", "none") or mode.startswith("container:"):
        return {}
    networks = (attrs.get("NetworkSettings") or {}).get("Networks") or {}
    endpoint = networks.get(mode) if isinstance(networks, dict) else None
    if not endpoint:
        return {}
    kw = _endpoint_connect_kwargs(endpoint, (attrs.get("Id") or "")[:12])
    config: dict[str, Any] = {}
    if kw.get("aliases"):
        config["Aliases"] = kw["aliases"]
    if kw.get("links"):
        config["Links"] = [f"{name}:{alias}" if alias else name for name, alias in kw["links"]]
    ipam = {
        api_key: kw[kwarg]
        for api_key, kwarg in (
            ("IPv4Address", "ipv4_address"),
            ("IPv6Address", "ipv6_address"),
            ("LinkLocalIPs", "link_local_ips"),
        )
        if kw.get(kwarg)
    }
    if ipam:
        config["IPAMConfig"] = ipam
    if kw.get("driver_opt"):
        config["DriverOpts"] = kw["driver_opt"]
    return config


def _mount_targets(attrs: dict[str, Any]) -> set[str]:
    """Container paths already covered by Binds or structured HostConfig.Mounts."""
    host_config = attrs.get("HostConfig") or {}
    covered: set[str] = set()
    for bind in host_config.get("Binds") or []:
        parts = str(bind).split(":")
        if len(parts) >= 2:
            covered.add(parts[1])
    for mount in host_config.get("Mounts") or []:
        if isinstance(mount, dict) and mount.get("Target"):
            covered.add(mount["Target"])
    return covered


def _unbound_volume_binds(attrs: dict[str, Any]) -> list[str]:
    """Bind strings naming volumes that Binds/HostConfig.Mounts do not cover.

    These are the anonymous volumes Docker made for an image's VOLUME lines.
    Naming them keeps the service on its existing data.
    """
    covered = _mount_targets(attrs)
    binds: list[str] = []
    for mount in attrs.get("Mounts") or []:
        if not isinstance(mount, dict) or mount.get("Type") != "volume":
            continue
        dest, name = mount.get("Destination"), mount.get("Name")
        if dest and name and dest not in covered:
            binds.append(f"{name}:{dest}:{'rw' if mount.get('RW', True) else 'ro'}")
    return binds


def _resolved_host_mounts(attrs: dict[str, Any]) -> list[dict[str, Any]]:
    """HostConfig.Mounts with anonymous volume sources filled in by identity."""
    resolved = {
        m.get("Destination"): m.get("Name")
        for m in attrs.get("Mounts") or []
        if isinstance(m, dict) and m.get("Type") == "volume"
    }
    mounts: list[dict[str, Any]] = []
    for mount in (attrs.get("HostConfig") or {}).get("Mounts") or []:
        mount = dict(mount)
        if mount.get("Type") == "volume" and not mount.get("Source"):
            name = resolved.get(mount.get("Target"))
            if name:
                mount["Source"] = name
        mounts.append(mount)
    return mounts


def _legacy_links(links: list[str]) -> dict[str, str]:
    """HostConfig.Links ("/db:/app/db") to docker-py's {name: alias}."""
    result: dict[str, str] = {}
    for link in links:
        name, _, alias = str(link).partition(":")
        name = name.lstrip("/")
        if name:
            result[name] = alias.rsplit("/", 1)[-1] or name
    return result


def _restart_policy(attrs: dict[str, Any]) -> dict[str, Any]:
    """The container's restart policy as inspect reported it, copied."""
    policy = (attrs.get("HostConfig") or {}).get("RestartPolicy")
    return dict(policy) if isinstance(policy, dict) else {}


def _starts_on_its_own(policy: dict[str, Any]) -> bool:
    """Whether the set-aside original gets its restart policy switched to "no".

    "unless-stopped" already stays down after /pull's stop; it is switched
    too, so every kept backup and every rollback follows one rule.
    """
    return str(policy.get("Name") or "") not in ("", "no")


def _policy_label(policy: dict[str, Any]) -> str:
    """'always', 'unless-stopped', 'on-failure:5' or 'no', as `docker run --restart` takes it."""
    name = str(policy.get("Name") or "no")
    retries = policy.get("MaximumRetryCount")
    if name == "on-failure" and isinstance(retries, int) and retries > 0:
        return f"{name}:{retries}"
    return name


class ContainerController:
    """Controls Docker containers with protection support."""

    def __init__(
        self,
        docker_client: DockerClientLike,
        protected_containers: list[str],
        *,
        healthy_timeout: float = PULL_HEALTHY_TIMEOUT_SECONDS,
        stable_seconds: float = PULL_STABLE_SECONDS,
        ready_poll_seconds: float = PULL_READY_POLL_SECONDS,
    ) -> None:
        self.docker_client = docker_client
        self.protected_containers = set(protected_containers)
        self._healthy_timeout = healthy_timeout
        self._stable_seconds = stable_seconds
        self._ready_poll_seconds = ready_poll_seconds
        # One /pull per container at a time. A second tap on Confirm while the
        # first is still waiting for the new container would recreate it again.
        self._pull_locks: dict[str, asyncio.Lock] = {}
        self._pull_tasks: set[asyncio.Task[str]] = set()

    def is_protected(self, container_name: str) -> bool:
        """Check if container is protected from control commands."""
        return container_name in self.protected_containers

    async def restart(self, container_name: str) -> str:
        """Restart a container. Returns a status message."""
        try:
            def _do_restart() -> None:
                container = self.docker_client.containers.get(container_name)
                container.restart()

            await asyncio.to_thread(_do_restart)
            logger.info(f"Restarted container: {container_name}")
            return f"✅ {container_name} restarted successfully"
        except docker.errors.NotFound:
            return f"❌ Container '{container_name}' not found"
        except Exception as e:
            logger.error(f"Failed to restart {container_name}: {e}", exc_info=True)
            return f"❌ Failed to restart {container_name}. Check logs for details."

    async def restart_if_unhealthy(self, container_name: str) -> str | None:
        """Restart a container only if it is running and unhealthy right now.

        For auto-heal. The health event that asked for the restart can be
        seconds old by the time it is handled, and ``restart()`` on a stopped
        container starts it, so the check and the restart run in one Docker
        call sequence instead of trusting the event. The health status must
        read exactly "unhealthy" now: a container recreated under the same
        name without a healthcheck has none, and an old event about its
        predecessor is no reason to restart it.

        Returns None when the container is gone, stopped or no longer
        unhealthy (nothing was done), otherwise a status message as
        ``restart()`` gives.
        """
        try:
            def _do_restart() -> bool:
                container = self.docker_client.containers.get(container_name)
                if container.status != "running":
                    return False
                state = (container.attrs or {}).get("State") or {}
                health = state.get("Health")
                status = health.get("Status") if isinstance(health, dict) else None
                if status != "unhealthy":
                    return False
                container.restart()
                return True

            restarted = await asyncio.to_thread(_do_restart)
        except docker.errors.NotFound:
            logger.info(f"Not auto-restarting {container_name}: it no longer exists")
            return None
        except Exception as e:
            logger.error(f"Failed to restart {container_name}: {e}", exc_info=True)
            return f"❌ Failed to restart {container_name}. Check logs for details."
        if not restarted:
            logger.info(f"Not auto-restarting {container_name}: no longer running and unhealthy")
            return None
        logger.info(f"Restarted container: {container_name}")
        return f"✅ {container_name} restarted successfully"

    async def stop(self, container_name: str) -> str:
        """Stop a container. Returns a status message."""
        try:
            def _do_stop() -> bool:
                container = self.docker_client.containers.get(container_name)
                if container.status != "running":
                    return False
                container.stop()
                return True

            stopped = await asyncio.to_thread(_do_stop)
            if not stopped:
                return f"ℹ️ {container_name} is already stopped"
            logger.info(f"Stopped container: {container_name}")
            return f"✅ {container_name} stopped"
        except docker.errors.NotFound:
            return f"❌ Container '{container_name}' not found"
        except Exception as e:
            logger.error(f"Failed to stop {container_name}: {e}", exc_info=True)
            return f"❌ Failed to stop {container_name}. Check logs for details."

    async def start(self, container_name: str) -> str:
        """Start a container. Returns a status message."""
        try:
            def _do_start() -> bool:
                container = self.docker_client.containers.get(container_name)
                if container.status == "running":
                    return False
                container.start()
                return True

            started = await asyncio.to_thread(_do_start)
            if not started:
                return f"ℹ️ {container_name} is already running"
            logger.info(f"Started container: {container_name}")
            return f"✅ {container_name} started"
        except docker.errors.NotFound:
            return f"❌ Container '{container_name}' not found"
        except Exception as e:
            logger.error(f"Failed to start {container_name}: {e}", exc_info=True)
            return f"❌ Failed to start {container_name}. Check logs for details."

    async def pull_and_recreate(self, container_name: str) -> str:
        """Pull latest image and recreate container. Returns a status message.

        The original is never deleted until its replacement has stayed up:
        1. Refuse, before touching anything, if the container follows no tag
           (digest-pinned, or run by an untagged or ambiguous image ID), if
           inspect shows settings the extractor cannot carry (a silent drop
           is worse than no update) or AutoRemove (stopping a --rm container
           deletes the rollback).
        2. Pull the configured reference (no changes to the running container).
        3. Stop the original, rename it aside and set its restart policy to
           "no", so a bot exit or a stuck rollback never leaves two copies
           that a reboot would start. A rollback puts the policy back. If
           Docker will not turn it off, nothing is created: the original goes
           back under its name.
        4. Create the replacement by low-level ID (primary network endpoint
           included), check it kept the daemon-filled paths, join every
           secondary network, then start it. Each step that fails leaves a
           known container ID to remove, never a half-made one holding the name.
        5. Watch it: healthy if it has a healthcheck, otherwise running with
           the same StartedAt and restart count for a stable window.
        6. On any failure, a missed network or a replacement that exits,
           restarts or goes unhealthy included: remove only the replacement
           this call created, by ID, rename the original back and start it.
           Its networks, volumes and anonymous volumes were never detached.
        7. On success, remove the original. A replacement still starting at
           the deadline is left running and the original is kept, stopped.
        """
        lock = self._pull_locks.setdefault(container_name, asyncio.Lock())
        if lock.locked():
            return (
                f"⏳ {container_name} is already being updated. "
                f"Wait for that to finish before pulling again."
            )
        await lock.acquire()  # free, so this does not yield

        async def run() -> str:
            try:
                with hold_restart(f"the update of {container_name}"):
                    return await self._pull_and_recreate(container_name)
            finally:
                lock.release()

        # Its own task, so a cancelled handler does not abandon the swap
        # between two Docker calls with the original stopped and renamed.
        task = asyncio.create_task(run(), name=f"pull {container_name}")
        self._pull_tasks.add(task)
        task.add_done_callback(self._pull_tasks.discard)
        return await asyncio.shield(task)

    async def _await_replacement(self, api: Any, new_id: str) -> tuple[str, str]:
        """Watch a just-started replacement until it proves itself or fails.

        Returns ``(verdict, detail)``: "ready", "failed" (detail says why),
        "starting" (healthcheck still starting at the deadline) or "unknown"
        (its state could not be read, so neither outcome is safe to assume).
        """
        began = time.monotonic()
        health_deadline = began + self._healthy_timeout
        stable_deadline = began + self._stable_seconds
        baseline: tuple[Any, Any] | None = None
        good_reads = 0
        last_error = "no state reported"
        while True:
            try:
                info = await asyncio.to_thread(api.inspect_container, new_id)
            except Exception as e:
                info = None
                last_error = str(e)
                logger.warning(f"Could not inspect the new container {new_id[:12]}: {e}")
            state = info.get("State") if isinstance(info, dict) else None
            now = time.monotonic()
            if not isinstance(state, dict) or not isinstance(info, dict):
                if now >= health_deadline:
                    return "unknown", last_error
                await asyncio.sleep(self._ready_poll_seconds)
                continue

            failure = _replacement_failure(state)
            if failure:
                return "failed", failure
            # A restart policy brings a crashed container straight back, so
            # "running" alone can hide a crash between two polls. A new
            # container starts at RestartCount 0, so a count on the first
            # look means it crashed before we got there, and taking that look
            # as the baseline would call it stable.
            restarts = info.get("RestartCount")
            if isinstance(restarts, int) and restarts > 0:
                return "failed", "the new container crashed and was restarted"
            started = (state.get("StartedAt"), restarts)
            if baseline is None:
                baseline = started
            elif started != baseline:
                return "failed", "the new container crashed and was restarted"
            good_reads += 1

            health = state.get("Health")
            health_status = health.get("Status") if isinstance(health, dict) else None
            if health_status and health_status != "none":
                if health_status == "healthy":
                    return "ready", ""
                if now >= health_deadline:
                    return "starting", ""
            elif good_reads >= 2 and now >= stable_deadline:
                return "ready", ""
            await asyncio.sleep(self._ready_poll_seconds)

    @staticmethod
    async def _set_restart_policy(
        api: Any, container_id: str, policy: dict[str, Any], label: str,
    ) -> bool:
        """Change a container's restart policy in place. True when Docker accepted it.

        Used on the original once it is set aside (to "no") and again when a
        rollback restores it. A refusal is logged; the caller decides what it
        means, since a lost reply can hide a change Docker did make.
        """
        try:
            await asyncio.to_thread(api.update_container, container_id, restart_policy=policy)
        except Exception as e:
            logger.warning(
                f"Could not set the restart policy of {label} to {_policy_label(policy)}: {e}"
            )
            return False
        logger.info(f"Restart policy of {label} is now {_policy_label(policy)}")
        return True

    @staticmethod
    async def _read_restart_policy(api: Any, container_id: str, label: str) -> dict[str, Any] | None:
        """The restart policy Docker reports for a container, or None when it cannot be read."""
        try:
            info = await asyncio.to_thread(api.inspect_container, container_id)
        except Exception as e:
            logger.warning(f"Could not read the restart policy of {label}: {e}")
            return None
        host = info.get("HostConfig") if isinstance(info, dict) else None
        policy = host.get("RestartPolicy") if isinstance(host, dict) else None
        if not isinstance(policy, dict):
            logger.warning(f"Docker reported no restart policy for {label}")
            return None
        return dict(policy)

    @staticmethod
    async def _log_failed_replacement(api: Any, new_id: str, container_name: str) -> None:
        """Keep the failed replacement's last output; removing it deletes its logs."""
        try:
            raw = await asyncio.to_thread(api.logs, new_id, tail=PULL_FAILED_LOG_TAIL_LINES)
        except Exception as e:
            logger.warning(f"Could not read the failed new {container_name}'s output: {e}")
            return
        text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        logger.error(
            f"Last output of the new {container_name} before it was removed:\n"
            f"{redact_secrets(text.strip()) or '(no output)'}"
        )

    async def _pull_and_recreate(self, container_name: str) -> str:
        try:
            def _get_container_info() -> tuple[Any, PullTarget]:
                container = self.docker_client.containers.get(container_name)
                return container, container_pull_target(container)

            container, target = await asyncio.to_thread(_get_container_info)
            attrs = container.attrs

            if target.refusal:
                logger.warning(f"Not pulling {container_name}: {target.refusal}")
                emoji = "📌" if target.pinned else "❌"
                return f"{emoji} Not updating {container_name}: {target.refusal}. Container unchanged."
            image_name = target.reference

            if (attrs.get("HostConfig") or {}).get("AutoRemove"):
                # Stopping a --rm container deletes it, so the original this
                # recreate keeps as its rollback would be gone.
                logger.warning(f"Refusing to recreate {container_name}: AutoRemove is set")
                return (
                    f"❌ Not updating {container_name}: it was started with --rm, so stopping it "
                    f"would delete it and nothing could be restored. Container unchanged."
                )

            unsupported = unsupported_recreate_settings(attrs)
            if unsupported:
                logger.warning(
                    f"Refusing to recreate {container_name}: cannot carry {', '.join(unsupported)}"
                )
                return (
                    f"❌ Not updating {container_name}: it uses settings this bot can't carry "
                    f"over to a new container ({', '.join(unsupported)}). Container unchanged. "
                    f"Update it from the Unraid Docker tab instead."
                )

            # Step 2: Pull latest image BEFORE touching the running container
            logger.info(f"Pulling image for {container_name}: {image_name}")
            try:
                # The tag is passed on its own and never empty: docker-py
                # pulls every tag of a repository when asked to (all_tags).
                await asyncio.wait_for(
                    asyncio.to_thread(
                        self.docker_client.images.pull, target.repository, tag=target.tag,
                    ),
                    timeout=300,  # 5 minute timeout for image pulls
                )
            except asyncio.TimeoutError:
                return f"❌ Timed out pulling image for {container_name} (>5 min). Container unchanged."

            run_config = self._extract_run_config(attrs)
            secondary_networks = self._get_secondary_networks(attrs)
            was_running = (attrs.get("State") or {}).get("Running", True) is not False
            backup_name = f"{container_name}-pre-update-{(attrs.get('Id') or 'x')[:8]}"

            # Step 3: stop and set the original aside under a new name.
            await asyncio.to_thread(container.stop)
            try:
                await asyncio.to_thread(container.rename, backup_name)
            except Exception as rename_err:
                logger.error(f"Could not rename {container_name} aside: {rename_err}", exc_info=True)
                if was_running:
                    await asyncio.to_thread(container.start)
                return f"❌ Failed to update {container_name}: could not set the old container aside. Container unchanged."

            containers = self.docker_client.containers
            api = containers.client.api
            backup_id = str(attrs.get("Id") or getattr(container, "id", "") or backup_name)

            # Step 3b: the set-aside original must not start on its own. From
            # here until this call decides, the bot can exit (a restart, a
            # crash) or fail to remove a broken replacement, and a stopped
            # "always" container comes back on the next daemon start or
            # reboot: two copies on one appdata. A rollback puts it back.
            original_policy = _restart_policy(attrs)
            original_label = _policy_label(original_policy)
            policy_changed = False
            # True when Docker neither confirmed nor denied the change, so the
            # original may or may not be on "no".
            policy_unknown = False

            def _autostart_note() -> str:
                """For a CRITICAL reply that leaves the original stopped and set aside."""
                if policy_unknown:
                    return (
                        f" Docker may have set its restart policy to `no` for the update; "
                        f"check it is `{original_label}` once it is running again."
                    )
                if policy_changed:
                    return (
                        f" Its restart policy was set to `no` for the update, so a reboot will "
                        f"not start it; set it back to `{original_label}` once it is running again."
                    )
                return ""

            async def _restore(reason: str, unchanged: str | None = None) -> str:
                """Rename the original back, policy and running state included.

                ``unchanged`` is the reply when everything was put back as it was.
                """
                try:
                    await asyncio.to_thread(container.rename, container_name)
                except Exception as restore_err:
                    logger.error(
                        f"CRITICAL: could not restore {container_name} from {backup_name}: {restore_err}",
                        exc_info=True,
                    )
                    return (
                        f"❌ CRITICAL: {container_name} could not be updated or restored. "
                        f"The original is stopped as `{backup_name}`; rename it back and start it."
                        + _autostart_note()
                    )
                policy_note = ""
                if policy_changed and not await self._set_restart_policy(
                    api, backup_id, original_policy, container_name,
                ):
                    if policy_unknown:
                        policy_note = (
                            f" ⚠️ Docker would not confirm its restart policy, so it may still be "
                            f"`no` and not start on its own after a reboot; check it is "
                            f"`{original_label}` in the Docker tab."
                        )
                    else:
                        policy_note = (
                            f" ⚠️ Docker would not put its restart policy back to "
                            f"`{original_label}`; it is `no`, so it will not start on its own "
                            f"after a reboot. Set it again from the Docker tab."
                        )
                try:
                    if was_running:
                        await asyncio.to_thread(container.start)
                except Exception as start_err:
                    logger.error(
                        f"CRITICAL: restored {container_name} would not start: {start_err}",
                        exc_info=True,
                    )
                    return (
                        f"❌ CRITICAL: {container_name} could not be updated, and the original "
                        f"would not start again. Start it from the Docker tab." + policy_note
                    )
                logger.info(f"Restored original {container_name} after failed update")
                if unchanged is not None and not policy_note:
                    return unchanged
                restored = "restored unchanged" if not policy_note else "restored"
                return (
                    f"❌ Failed to update {container_name} ({reason}). "
                    f"The original container was {restored}. Check logs for details." + policy_note
                )

            if _starts_on_its_own(original_policy):
                policy_changed = await self._set_restart_policy(
                    api, backup_id, {"Name": "no"}, backup_name,
                )
                if not policy_changed:
                    # A raised update can be a lost reply to a change Docker
                    # made, so ask what the policy is now.
                    current = await self._read_restart_policy(api, backup_id, backup_name)
                    if current is not None and not _starts_on_its_own(current):
                        policy_changed = True
                    else:
                        if current is None:
                            # Put the original policy back on the way out;
                            # harmless if the change never took.
                            policy_changed = policy_unknown = True
                        logger.error(
                            f"Not replacing {container_name}: its restart policy could not be "
                            f"turned off while it is set aside"
                        )
                        return await _restore(
                            "Docker would not turn off the old container's restart policy",
                            unchanged=(
                                f"❌ Failed to update {container_name}: Docker would not turn off "
                                f"the old container's restart policy, so it was not replaced. "
                                f"Container unchanged. Update it from the Unraid Docker tab instead."
                            ),
                        )

            async def _discard_and_restore(new_id: str, reason: str) -> str:
                try:
                    # Only the container this call created, by its ID; never the original.
                    await asyncio.to_thread(api.remove_container, new_id, force=True)
                except Exception as rm_err:
                    logger.error(f"Could not remove failed replacement for {container_name}: {rm_err}")
                    return (
                        f"❌ CRITICAL: the new {container_name} failed ({reason}) and could not be "
                        f"removed. The original is stopped as `{backup_name}`." + _autostart_note()
                    )
                return await _restore(reason)

            # Step 4: create the replacement.
            try:
                # Created from the container's own reference ("app" stays "app",
                # not "app:latest"), which the pull above just refreshed.
                new_id = await asyncio.to_thread(
                    _create_container_id, containers, target.configured, container_name,
                    run_config,
                )
            except Exception as create_err:
                logger.error(f"Failed to create {container_name}: {create_err}", exc_info=True)
                return await _restore("could not create the new container")
            try:
                new_container = await asyncio.to_thread(containers.get, new_id)
            except Exception as inspect_err:
                logger.error(f"Could not inspect the new {container_name}: {inspect_err}", exc_info=True)
                return await _discard_and_restore(new_id, "could not inspect the new container")

            lost = _lost_after_create(attrs, new_container.attrs or {})
            if lost:
                logger.error(f"New {container_name} did not keep {', '.join(lost)}")
                return await _discard_and_restore(
                    new_id, f"the new container would not keep {', '.join(lost)}",
                )

            attached = _attached_networks(new_container)
            for net_name, endpoint in secondary_networks.items():
                if net_name in attached:
                    # create() already joined it, e.g. NetworkMode "default"
                    # is reported as the "bridge" network.
                    continue
                try:
                    network = await asyncio.to_thread(self.docker_client.networks.get, net_name)
                    await asyncio.to_thread(network.connect, new_container, **endpoint)
                except Exception as net_err:
                    # A container cut off from a network it relied on is not
                    # the container you had; keep the original instead.
                    logger.error(
                        f"Failed to reconnect {container_name} to network {net_name}: {net_err}"
                    )
                    return await _discard_and_restore(
                        new_id, f"could not join network {net_name}",
                    )

            try:
                await asyncio.to_thread(new_container.start)
            except Exception as start_err:
                logger.error(f"New {container_name} failed to start: {start_err}", exc_info=True)
                return await _discard_and_restore(new_id, "the new container would not start")

            # Step 5: start() returning only means the process was launched.
            # One that exits a second later must not cost the user the rollback.
            def _keep_backup() -> str:
                # Step 3b got its policy to "no" or stopped the pull, so a
                # kept backup never comes back beside the replacement.
                kept = f"\n⚠️ The old container is still there as `{backup_name}`; remove it when happy."
                now = " now" if policy_changed else ""
                return kept + f" It will not start on its own (its restart policy is{now} `no`)."

            verdict, detail = await self._await_replacement(api, new_id)
            if verdict == "failed":
                logger.error(f"New {container_name} did not stay up: {detail}")
                await self._log_failed_replacement(api, new_id, container_name)
                return await _discard_and_restore(new_id, detail)
            if verdict == "starting":
                logger.warning(
                    f"New {container_name} still starting after {self._healthy_timeout:.0f}s; "
                    f"keeping {backup_name}"
                )
                return (
                    f"⏳ {container_name} was recreated from {image_name} and is running, but its "
                    f"health check still said starting after {self._healthy_timeout:.0f}s, "
                    f"so the old container was not deleted." + _keep_backup()
                )
            if verdict == "unknown":
                logger.warning(
                    f"Could not confirm the new {container_name} stays up ({detail}); "
                    f"keeping {backup_name}"
                )
                return (
                    f"⚠️ {container_name} was recreated from {image_name}, but the bot could not "
                    f"read the new container's state to confirm it stays up, so the old "
                    f"container was not deleted." + _keep_backup()
                )

            # Step 7: the replacement stayed up; drop the original.
            leftover = ""
            try:
                await asyncio.to_thread(container.remove)
            except Exception as rm_err:
                logger.warning(f"Could not remove old {container_name} ({backup_name}): {rm_err}")
                leftover = _keep_backup()

            logger.info(f"Recreated container: {container_name}")
            return f"✅ {container_name} updated (pulled {image_name} and recreated)" + leftover

        except docker.errors.NotFound:
            return f"❌ Container '{container_name}' not found"
        except Exception as e:
            logger.error(f"Failed to pull and recreate {container_name}: {e}", exc_info=True)
            return f"❌ Failed to update {container_name}. Check logs for details."

    @staticmethod
    def _get_secondary_networks(attrs: dict[str, Any]) -> dict[str, dict[str, Any]]:
        """Extract secondary network connections (excluding the primary NetworkMode).

        Returns a dict of network_name -> keyword arguments for docker-py's
        ``Network.connect()``, for networks that need to be reconnected after
        container creation (since containers.run only connects the primary
        network).
        """
        host_config = attrs.get("HostConfig") or {}
        primary_network = host_config.get("NetworkMode", "")
        own_short_id = (attrs.get("Id") or "")[:12]

        networks = (attrs.get("NetworkSettings") or {}).get("Networks") or {}
        secondary = {}
        for net_name, net_config in networks.items():
            if net_name == primary_network:
                continue
            secondary[net_name] = _endpoint_connect_kwargs(net_config or {}, own_short_id)
        return secondary

    def _extract_run_config(self, attrs: dict[str, Any]) -> dict[str, Any]:
        """Extract comprehensive run configuration from container attributes.

        Extracts all significant container properties to ensure faithful recreation.
        """
        config = attrs.get("Config", {})
        host_config = attrs.get("HostConfig", {})
        run_config: dict[str, Any] = {}

        # From Config
        if config.get("Env"):
            run_config["environment"] = config["Env"]
        if config.get("Labels"):
            run_config["labels"] = config["Labels"]
        if config.get("Cmd"):
            run_config["command"] = config["Cmd"]
        if config.get("Entrypoint"):
            run_config["entrypoint"] = config["Entrypoint"]
        if config.get("WorkingDir"):
            run_config["working_dir"] = config["WorkingDir"]
        if config.get("User"):
            run_config["user"] = config["User"]
        if config.get("Healthcheck"):
            run_config["healthcheck"] = config["Healthcheck"]
        if config.get("StopSignal"):
            run_config["stop_signal"] = config["StopSignal"]
        if config.get("StopTimeout") is not None:
            # 0 is a choice too: kill at once.
            run_config["stop_timeout"] = config["StopTimeout"]
        if config.get("Hostname"):
            run_config["hostname"] = config["Hostname"]
        if config.get("Domainname"):
            run_config["domainname"] = config["Domainname"]
        if config.get("Tty"):
            run_config["tty"] = config["Tty"]
        if config.get("OpenStdin"):
            run_config["stdin_open"] = config["OpenStdin"]

        # From HostConfig. Volumes are carried by identity: an image-declared
        # VOLUME gets an anonymous volume, and recreating without naming it
        # would start the service on a fresh, empty one.
        volumes = list(host_config.get("Binds") or []) + _unbound_volume_binds(attrs)
        if volumes:
            run_config["volumes"] = volumes
        if host_config.get("Mounts"):
            run_config["mounts"] = _resolved_host_mounts(attrs)
        if host_config.get("ReadonlyRootfs"):
            run_config["read_only"] = True
        if host_config.get("VolumesFrom"):
            run_config["volumes_from"] = list(host_config["VolumesFrom"])
        if host_config.get("PidsLimit") and host_config["PidsLimit"] > 0:
            run_config["pids_limit"] = host_config["PidsLimit"]
        if host_config.get("Init"):
            run_config["init"] = True
        if host_config.get("Links"):
            run_config["links"] = _legacy_links(host_config["Links"])
        for api_key, kwarg in _SIMPLE_HOST_FIELDS.items():
            value = host_config.get(api_key)
            if value not in _EMPTY_VALUES:
                run_config[kwarg] = value
        if host_config.get("PortBindings"):
            run_config["ports"] = host_config["PortBindings"]
        if host_config.get("RestartPolicy"):
            run_config["restart_policy"] = host_config["RestartPolicy"]
        if host_config.get("NetworkMode"):
            mode = host_config["NetworkMode"]
            endpoint = _primary_endpoint_config(attrs)
            if endpoint:
                # A user-defined network (br0, a compose network) with a static
                # IP or aliases: set them at create time, or the replacement
                # comes up on a random address.
                run_config["network"] = mode
                run_config["networking_config"] = {mode: endpoint}
            else:
                run_config["network_mode"] = mode
        if config.get("MacAddress"):
            # Only present when someone set it; a Docker-assigned MAC lives in
            # NetworkSettings and is deliberately not pinned.
            run_config["mac_address"] = config["MacAddress"]
        if host_config.get("Privileged"):
            run_config["privileged"] = host_config["Privileged"]
        if host_config.get("CapAdd"):
            run_config["cap_add"] = host_config["CapAdd"]
        if host_config.get("CapDrop"):
            run_config["cap_drop"] = host_config["CapDrop"]
        if host_config.get("Devices"):
            run_config["devices"] = [
                f"{d['PathOnHost']}:{d['PathInContainer']}:{d.get('CgroupPermissions', 'rwm')}"
                for d in host_config["Devices"]
            ]
        if host_config.get("DeviceRequests"):
            # GPU access (nvidia et al). Distinct from Devices above, which covers
            # /dev passthrough like Intel QuickSync -- losing this silently brings
            # the container back healthy but without hardware acceleration.
            run_config["device_requests"] = [
                DeviceRequest(**req) for req in host_config["DeviceRequests"]
            ]
        if host_config.get("Runtime") and host_config["Runtime"] != "runc":
            run_config["runtime"] = host_config["Runtime"]
        if host_config.get("GroupAdd"):
            run_config["group_add"] = host_config["GroupAdd"]
        if host_config.get("Dns"):
            run_config["dns"] = host_config["Dns"]
        if host_config.get("DnsSearch"):
            run_config["dns_search"] = host_config["DnsSearch"]
        if host_config.get("ExtraHosts"):
            run_config["extra_hosts"] = host_config["ExtraHosts"]
        if host_config.get("LogConfig"):
            run_config["log_config"] = host_config["LogConfig"]
        if host_config.get("Tmpfs"):
            run_config["tmpfs"] = host_config["Tmpfs"]
        if host_config.get("Ulimits"):
            run_config["ulimits"] = host_config["Ulimits"]
        if host_config.get("Sysctls"):
            run_config["sysctls"] = host_config["Sysctls"]
        if host_config.get("SecurityOpt"):
            run_config["security_opt"] = host_config["SecurityOpt"]
        if host_config.get("PidMode"):
            run_config["pid_mode"] = host_config["PidMode"]
        if host_config.get("IpcMode") and host_config["IpcMode"] != "private":
            run_config["ipc_mode"] = host_config["IpcMode"]
        if host_config.get("ShmSize") and host_config["ShmSize"] != 67108864:  # != default 64MB
            run_config["shm_size"] = host_config["ShmSize"]

        # Resource limits
        if host_config.get("NanoCpus"):
            run_config["nano_cpus"] = host_config["NanoCpus"]
        if host_config.get("CpuShares") and host_config["CpuShares"] != 0:
            run_config["cpu_shares"] = host_config["CpuShares"]
        if host_config.get("Memory") and host_config["Memory"] != 0:
            run_config["mem_limit"] = host_config["Memory"]
        if host_config.get("MemoryReservation") and host_config["MemoryReservation"] != 0:
            run_config["mem_reservation"] = host_config["MemoryReservation"]

        return run_config
