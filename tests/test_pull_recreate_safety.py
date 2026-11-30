"""/pull against a stateful fake Docker that behaves like the daemon.

Names are unique, create() leaves a container behind even when start() then
fails, and remove() really removes. The old tests raised from an abstract
run() call, which modelled a daemon that never exists: in the real one a port
conflict leaves the half-made replacement holding the name, and the old
rollback could not recreate the original over it.
"""

from typing import Any
from unittest.mock import MagicMock

import docker
import pytest

from src.services.container_control import (
    ContainerController,
    unsupported_recreate_settings,
)


class FakeContainer:
    def __init__(
        self, docker_: "FakeDocker", name: str, attrs: dict[str, Any], image: str, cid: str,
        tags: list[str] | None = None,
    ) -> None:
        self._docker = docker_
        self.name = name
        self.id = cid
        self.attrs = attrs
        self.image = MagicMock(tags=[image] if tags is None else tags, id="sha256:" + "e" * 64)
        self.status = "created"
        self.removed = False
        self.inspected_after_start = 0

    def stop(self, **_: Any) -> None:
        self.status = "exited"
        if (self.attrs.get("HostConfig") or {}).get("AutoRemove"):
            # --rm: the daemon deletes the container once it stops.
            self._docker.delete(self)

    def start(self) -> None:
        if self._docker.start_error and self.attrs.get("_replacement"):
            raise docker.errors.APIError("port is already allocated")
        self.status = "running"

    def inspect(self) -> dict[str, Any]:
        """GET /containers/{id}/json, with the replacement following its script.

        start() only means the process was launched. What it does next is the
        daemon's report on each later inspect, so the script is indexed by
        how many times the bot has looked.
        """
        running = self.status == "running"
        state: dict[str, Any] = {
            "Status": self.status, "Running": running, "Restarting": False,
            "ExitCode": 0, "OOMKilled": False, "StartedAt": "2026-11-29T10:00:00Z",
        }
        restart_count = 0
        if self.attrs.get("_replacement") and running:
            self.inspected_after_start += 1
            n = self.inspected_after_start
            script = self._docker.replacement_script
            if script == "exits" and n >= 2:
                self.status = "exited"
                state.update(Status="exited", Running=False, ExitCode=1)
            elif script == "oom" and n >= 2:
                self.status = "exited"
                state.update(Status="exited", Running=False, ExitCode=137, OOMKilled=True)
            elif script == "restarting" and n >= 2:
                state.update(Status="restarting", Running=True, Restarting=True, ExitCode=1)
            elif script == "restarted_before_first_look":
                # Crashed and came back before the bot's first inspect: the
                # first look is already "running", with a count of one.
                state.update(StartedAt="2026-11-29T10:00:01Z")
                restart_count = 1
            elif script == "restarted_between_polls" and n >= 2:
                # --restart unless-stopped brought it straight back: running
                # again on the next look, with a new start time.
                state.update(StartedAt="2026-11-29T10:00:03Z")
                restart_count = 1
            elif script in ("healthy", "unhealthy", "starting"):
                status = "starting"
                if script == "healthy" and n > self._docker.healthy_after:
                    status = "healthy"
                if script == "unhealthy" and n >= 3:
                    status = "unhealthy"
                state["Health"] = {"Status": status, "FailingStreak": 0, "Log": []}
        return {
            "Id": self.id, "State": state, "RestartCount": restart_count,
            "HostConfig": dict(self.attrs.get("HostConfig") or {}),
        }

    def rename(self, new_name: str) -> None:
        if self.removed:
            raise docker.errors.NotFound(self.name)
        if new_name in self._docker.by_name:
            raise docker.errors.APIError(f"Conflict: name {new_name} in use")
        del self._docker.by_name[self.name]
        self.name = new_name
        self._docker.by_name[new_name] = self

    def remove(self, force: bool = False, **_: Any) -> None:
        if self.status == "running" and not force:
            raise docker.errors.APIError("cannot remove a running container")
        self._docker.delete(self)


class FakeApi:
    """The low-level client: create_container returns only an ID."""

    _version = "1.44"

    def __init__(self, docker_: "FakeDocker") -> None:
        self._docker = docker_

    def create_container(self, image: str, name: str, **kwargs: Any) -> dict[str, str]:
        return self._docker.create(image, name, kwargs)

    def _by_id(self, cid: str) -> FakeContainer:
        match = [c for c in self._docker.by_name.values() if c.id == cid]
        if not match:
            raise docker.errors.NotFound(cid)
        return match[0]

    def remove_container(self, cid: str, force: bool = False) -> None:
        # DELETE /containers/{id} needs no inspect, so it works when inspect does not.
        self._by_id(cid).remove(force=force)

    def inspect_container(self, cid: str) -> dict[str, Any]:
        if self._docker.unreadable_after_start or cid in self._docker.inspect_errors:
            raise docker.errors.APIError("500 Server Error: context deadline exceeded")
        return self._by_id(cid).inspect()

    def update_container(
        self, cid: str, restart_policy: dict[str, Any] | None = None, **_: Any,
    ) -> dict[str, Any]:
        """POST /containers/{id}/update: changes HostConfig in place, running or not."""
        if self._docker.update_error:
            raise docker.errors.APIError("500 Server Error: update failed")
        c = self._by_id(cid)
        if restart_policy:
            c.attrs.setdefault("HostConfig", {})["RestartPolicy"] = dict(restart_policy)
        self._docker.updated.append((cid, restart_policy))
        if self._docker.update_response_lost:
            # The daemon made the change; the reply never reached the client.
            self._docker.update_response_lost = False
            raise docker.errors.APIError("500 Server Error: context deadline exceeded")
        return {"Warnings": []}

    def logs(self, cid: str, tail: int | str = "all", **_: Any) -> bytes:
        self._by_id(cid)
        self._docker.logs_read.append(cid)
        return b"Error: config.xml is not valid\nAPI_KEY=abcdef0123456789abcdef0123456789\n"


class FakeNetwork:
    def __init__(self, docker_: "FakeDocker", name: str) -> None:
        self._docker = docker_
        self.name = name

    def connect(self, container: FakeContainer, **_: Any) -> None:
        if self.name in self._docker.broken_networks:
            raise docker.errors.APIError(f"network {self.name} not found")
        self._docker.connected.append((container.id, self.name))


class FakeDocker:
    def __init__(self) -> None:
        self.by_name: dict[str, FakeContainer] = {}
        self.start_error = False
        self.create_error = False
        self.inspect_error_after_create = False
        self.broken_networks: set[str] = set()
        self.connected: list[tuple[str, str]] = []
        # What the daemon fills into a new container's MaskedPaths.
        self.default_masked_paths: list[str] | None = None
        # What the replacement does after start(): "stays_up", "exits", "oom",
        # "restarting", "restarted_before_first_look",
        # "restarted_between_polls", "healthy" (after
        # healthy_after looks), "unhealthy", "starting" (never finishes).
        self.replacement_script = "stays_up"
        self.healthy_after = 3
        self.unreadable_after_start = False
        self.logs_read: list[str] = []
        self.update_error = False
        self.update_response_lost = False
        self.inspect_errors: set[str] = set()
        self.updated: list[tuple[str, dict[str, Any] | None]] = []
        self.created: list[dict[str, Any]] = []
        self._next_id = 0
        self.containers = MagicMock()
        self.containers.get.side_effect = self.get
        self.containers.client.api = FakeApi(self)
        self.images = MagicMock()
        self.networks = MagicMock()
        self.networks.get.side_effect = lambda name: FakeNetwork(self, name)

    def _new_id(self) -> str:
        self._next_id += 1
        return f"{self._next_id:064x}"

    def add(
        self, name: str, attrs: dict[str, Any], image: str = "app:latest",
        tags: list[str] | None = None,
    ) -> FakeContainer:
        c = FakeContainer(self, name, attrs, image, attrs.get("Id") or self._new_id(), tags)
        c.status = "running"
        self.by_name[name] = c
        return c

    def delete(self, c: FakeContainer) -> None:
        del self.by_name[c.name]
        c.removed = True

    def get(self, name_or_id: str) -> FakeContainer:
        for c in self.by_name.values():
            if name_or_id in (c.name, c.id):
                if self.inspect_error_after_create and c.attrs.get("_replacement"):
                    raise docker.errors.APIError("500 Server Error: inspect timed out")
                return c
        raise docker.errors.NotFound(name_or_id)

    def create(self, image: str, name: str, kwargs: dict[str, Any]) -> dict[str, str]:
        if self.create_error:
            raise docker.errors.APIError("invalid mount config")
        if name in self.by_name:
            raise docker.errors.APIError(f"Conflict: name {name} in use")
        self.created.append({"image": image, **kwargs})
        host_config = dict(kwargs.get("host_config") or {})
        host_config["MaskedPaths"] = self.default_masked_paths
        attrs = {"_replacement": True, "HostConfig": host_config, "NetworkSettings": {}}
        c = FakeContainer(self, name, attrs, image, self._new_id())
        self.by_name[name] = c
        return {"Id": c.id}


def _controller(fake: FakeDocker, healthy_timeout: float = 5.0) -> ContainerController:
    """Real readiness logic on a short clock: ~10ms between looks, 50ms stable window."""
    return ContainerController(
        fake, [],  # type: ignore[arg-type]
        healthy_timeout=healthy_timeout, stable_seconds=0.05, ready_poll_seconds=0.01,
    )


def _attrs(**host_config: Any) -> dict[str, Any]:
    return {
        "Id": "abcdef0123456789" + "0" * 48,
        "State": {"Running": True},
        "Config": {"Image": "app:latest", "Env": ["TZ=UTC"]},
        "HostConfig": {"NetworkMode": "bridge", **host_config},
        "NetworkSettings": {"Networks": {"bridge": {}}},
        "Mounts": [],
    }


async def test_success_replaces_the_original():
    fake = FakeDocker()
    original = fake.add("radarr", _attrs(Binds=["/mnt/user/appdata/radarr:/config"]))

    result = await _controller(fake).pull_and_recreate("radarr")

    assert result.startswith("✅ radarr updated")
    assert original.removed
    assert fake.by_name["radarr"].status == "running"
    kwargs = fake.created[0]
    assert kwargs["image"] == "app:latest"
    assert kwargs["host_config"]["Binds"] == ["/mnt/user/appdata/radarr:/config"]


async def test_start_failure_removes_only_the_replacement_and_restores_the_original():
    """create() succeeds, start() hits a port conflict: the classic partial state."""
    fake = FakeDocker()
    fake.start_error = True
    original = fake.add("radarr", _attrs())

    result = await _controller(fake).pull_and_recreate("radarr")

    assert "restored unchanged" in result
    assert fake.by_name["radarr"] is original
    assert original.status == "running"
    assert not original.removed
    assert len(fake.by_name) == 1  # the failed replacement is gone


async def test_create_failure_restores_the_original():
    fake = FakeDocker()
    fake.create_error = True
    original = fake.add("radarr", _attrs())

    result = await _controller(fake).pull_and_recreate("radarr")

    assert "restored unchanged" in result
    assert fake.by_name["radarr"] is original and original.status == "running"


async def test_a_stopped_container_stays_stopped_on_rollback():
    fake = FakeDocker()
    fake.start_error = True
    attrs = _attrs()
    attrs["State"] = {"Running": False}
    original = fake.add("radarr", attrs)
    original.status = "exited"

    await _controller(fake).pull_and_recreate("radarr")

    assert original.status == "exited"


async def test_primary_network_static_ip_and_alias_set_at_create():
    """A br0 container with a fixed address came back on a random one."""
    fake = FakeDocker()
    attrs = _attrs(NetworkMode="br0")
    attrs["NetworkSettings"]["Networks"] = {
        "br0": {
            "Aliases": ["pihole", attrs["Id"][:12]],
            "IPAMConfig": {"IPv4Address": "192.168.0.53"},
            "MacAddress": "02:42:c0:a8:00:35",
        }
    }
    fake.add("pihole", attrs)

    await _controller(fake).pull_and_recreate("pihole")

    kwargs = fake.created[0]
    assert kwargs["host_config"]["NetworkMode"] == "br0"
    assert kwargs["networking_config"] == {"EndpointsConfig": {
        "br0": {"Aliases": ["pihole"], "IPAMConfig": {"IPv4Address": "192.168.0.53"}}
    }}


async def test_primary_endpoint_config_is_accepted_by_docker_py():
    """Run the extracted kwargs through docker-py's own create-args builder."""
    from docker.models.containers import _create_container_args

    attrs = _attrs(NetworkMode="br0", ReadonlyRootfs=True, Init=True, PidsLimit=200)
    attrs["NetworkSettings"]["Networks"] = {"br0": {"IPAMConfig": {"IPv4Address": "192.168.0.53"}}}
    run_config = ContainerController(MagicMock(), [])._extract_run_config(attrs)

    args = _create_container_args({"image": "app", "name": "x", "version": "1.44", **run_config})

    assert args["networking_config"] == {
        "EndpointsConfig": {"br0": {"IPAMConfig": {"IPv4Address": "192.168.0.53"}}}
    }
    host = args["host_config"]
    assert host["NetworkMode"] == "br0"
    assert host["ReadonlyRootfs"] is True
    assert host["Init"] is True
    assert host["PidsLimit"] == 200


async def test_anonymous_volume_is_carried_by_name():
    """An image VOLUME the user never mapped: recreating made a fresh empty one."""
    fake = FakeDocker()
    attrs = _attrs(Binds=["/mnt/user/appdata/db:/config"])
    attrs["Mounts"] = [
        {"Type": "bind", "Source": "/mnt/user/appdata/db", "Destination": "/config", "RW": True},
        {"Type": "volume", "Name": "3f9c0e1d" * 8, "Destination": "/var/lib/postgresql/data",
         "RW": True},
    ]
    fake.add("db", attrs)

    await _controller(fake).pull_and_recreate("db")

    kwargs = fake.created[0]
    assert kwargs["host_config"]["Binds"] == [
        "/mnt/user/appdata/db:/config",
        f"{'3f9c0e1d' * 8}:/var/lib/postgresql/data:rw",
    ]


async def test_structured_mounts_and_readonly_rootfs_are_kept():
    fake = FakeDocker()
    attrs = _attrs(
        ReadonlyRootfs=True,
        VolumesFrom=["data-only"],
        Mounts=[{"Type": "volume", "Source": "", "Target": "/cache", "ReadOnly": False}],
    )
    attrs["Mounts"] = [{"Type": "volume", "Name": "anonvol", "Destination": "/cache", "RW": True}]
    fake.add("app", attrs)

    await _controller(fake).pull_and_recreate("app")

    host = fake.created[0]["host_config"]
    assert host["ReadonlyRootfs"] is True
    assert host["VolumesFrom"] == ["data-only"]
    assert host["Mounts"] == [{"Type": "volume", "Source": "anonvol", "Target": "/cache",
                               "ReadOnly": False}]
    assert "Binds" not in host  # /cache is covered by the structured mount


async def test_unknown_host_setting_is_refused_before_anything_stops():
    fake = FakeDocker()
    original = fake.add("app", _attrs(Annotations={"io.example/owner": "me"}))

    result = await _controller(fake).pull_and_recreate("app")

    assert "Not updating app" in result and "Annotations" in result
    assert original.status == "running"
    fake.images.pull.assert_not_called()
    assert fake.created == []


@pytest.mark.parametrize("field,value", [
    ("CpusetCpus", "2-5"),
    ("MemorySwap", 4_294_967_296),
    ("OomKillDisable", True),
    ("ReadonlyRootfs", True),
    ("PidsLimit", 100),
])
def test_common_unraid_settings_are_carried_not_refused(field, value):
    assert unsupported_recreate_settings(_attrs(**{field: value})) == []


def test_daemon_defaults_are_not_mistaken_for_settings():
    attrs = _attrs(
        ConsoleSize=[0, 0], CgroupnsMode="private", MaskedPaths=["/proc/kcore"],
        ReadonlyPaths=["/proc/bus"], Isolation="", KernelMemory=0,
    )
    assert unsupported_recreate_settings(attrs) == []


# -- Boundaries the round-2 review found the fake was missing ---------------


async def test_auto_remove_container_is_refused_before_anything_stops():
    """Stopping a --rm container deletes it, so the rollback would be gone."""
    fake = FakeDocker()
    original = fake.add("app", _attrs(AutoRemove=True))

    result = await _controller(fake).pull_and_recreate("app")

    assert "Not updating app" in result and "--rm" in result
    assert original.status == "running" and not original.removed
    fake.images.pull.assert_not_called()


async def test_inspect_failing_after_create_removes_that_replacement_by_id():
    """docker-py's create() raised after creating, losing the ID with the name held."""
    fake = FakeDocker()
    fake.inspect_error_after_create = True
    original = fake.add("radarr", _attrs())

    result = await _controller(fake).pull_and_recreate("radarr")

    assert "restored unchanged" in result
    assert fake.by_name == {"radarr": original}
    assert original.status == "running"


async def test_failed_secondary_network_keeps_the_original():
    fake = FakeDocker()
    fake.broken_networks = {"proxynet"}
    attrs = _attrs()
    attrs["NetworkSettings"]["Networks"] = {"bridge": {}, "proxynet": {"Aliases": ["radarr"]}}
    original = fake.add("radarr", attrs)

    result = await _controller(fake).pull_and_recreate("radarr")

    assert "restored unchanged" in result and "proxynet" in result
    assert fake.by_name == {"radarr": original}
    assert original.status == "running" and not original.removed


async def test_custom_masked_paths_the_daemon_would_not_reproduce_keep_the_original():
    fake = FakeDocker()
    fake.default_masked_paths = ["/proc/kcore"]
    original = fake.add("app", _attrs(MaskedPaths=["/proc/kcore", "/proc/custom"]))

    result = await _controller(fake).pull_and_recreate("app")

    assert "MaskedPaths" in result and "restored unchanged" in result
    assert fake.by_name == {"app": original}


async def test_daemon_default_masked_paths_do_not_block_an_update():
    fake = FakeDocker()
    fake.default_masked_paths = ["/proc/kcore"]
    fake.add("app", _attrs(MaskedPaths=["/proc/kcore"], CgroupnsMode="host"))

    result = await _controller(fake).pull_and_recreate("app")

    assert result.startswith("✅ app updated")
    assert fake.created[0]["host_config"]["CgroupnsMode"] == "host"


async def test_container_from_an_older_docker_release_still_updates():
    """Unraid keeps containers across Docker upgrades; a newer default list masks more.

    Requiring an exact match stopped and rolled back every /pull of such a
    container. Masking more than the original did is not a lost setting.
    """
    fake = FakeDocker()
    fake.default_masked_paths = ["/proc/kcore", "/proc/sys/firmware"]
    fake.add("app", _attrs(MaskedPaths=["/proc/kcore"]))

    result = await _controller(fake).pull_and_recreate("app")

    assert result.startswith("✅ app updated")


# -- The replacement has to stay up before the original is deleted ----------
#
# start() returning only means dockerd launched the process. Removing the
# original right then left a user whose new container exited a second later
# with a dead service, no rollback and a success message.


def _assert_rolled_back(fake: FakeDocker, original: FakeContainer, result: str) -> None:
    assert "restored unchanged" in result, result
    assert fake.by_name == {"radarr": original}  # replacement removed, original back
    assert original.status == "running" and not original.removed


async def test_replacement_that_exits_right_after_start_rolls_back():
    fake = FakeDocker()
    fake.replacement_script = "exits"
    original = fake.add("radarr", _attrs())

    result = await _controller(fake).pull_and_recreate("radarr")

    _assert_rolled_back(fake, original, result)
    assert "stopped right after starting, exit code 1" in result
    assert len(fake.logs_read) == 1  # its output was kept before it was removed


async def test_failed_replacement_output_is_logged_with_secrets_redacted(caplog):
    fake = FakeDocker()
    fake.replacement_script = "exits"
    fake.add("radarr", _attrs())

    await _controller(fake).pull_and_recreate("radarr")

    assert "config.xml is not valid" in caplog.text
    assert "abcdef0123456789abcdef0123456789" not in caplog.text


async def test_replacement_killed_for_memory_says_so():
    fake = FakeDocker()
    fake.replacement_script = "oom"
    original = fake.add("radarr", _attrs())

    result = await _controller(fake).pull_and_recreate("radarr")

    _assert_rolled_back(fake, original, result)
    assert "out of memory" in result


async def test_replacement_that_goes_unhealthy_rolls_back():
    fake = FakeDocker()
    fake.replacement_script = "unhealthy"
    original = fake.add("radarr", _attrs())

    result = await _controller(fake).pull_and_recreate("radarr")

    _assert_rolled_back(fake, original, result)
    assert "health check failed" in result


async def test_replacement_stuck_restarting_rolls_back():
    fake = FakeDocker()
    fake.replacement_script = "restarting"
    original = fake.add("radarr", _attrs(RestartPolicy={"Name": "unless-stopped"}))

    result = await _controller(fake).pull_and_recreate("radarr")

    _assert_rolled_back(fake, original, result)
    assert "kept restarting" in result


async def test_replacement_restarted_between_two_looks_rolls_back():
    """A restart policy can bring a crashed container back before the next poll.

    Both looks see "running"; only the new StartedAt and RestartCount give the
    crash away.
    """
    fake = FakeDocker()
    fake.replacement_script = "restarted_between_polls"
    original = fake.add("radarr", _attrs(RestartPolicy={"Name": "unless-stopped"}))

    result = await _controller(fake).pull_and_recreate("radarr")

    _assert_rolled_back(fake, original, result)
    assert "crashed and was restarted" in result


async def test_replacement_restarted_before_the_first_look_rolls_back():
    """A count already on the first look is a crash, not the baseline.

    A new container starts at RestartCount 0. Taking a first read of 1 as the
    baseline would watch it "stay up" and delete the original.
    """
    fake = FakeDocker()
    fake.replacement_script = "restarted_before_first_look"
    original = fake.add("radarr", _attrs(RestartPolicy={"Name": "always"}))

    result = await _controller(fake).pull_and_recreate("radarr")

    _assert_rolled_back(fake, original, result)
    assert "crashed and was restarted" in result
    assert not any(c.attrs.get("_replacement") for c in fake.by_name.values())
    # Set to "no" while it was aside, and its own policy back once restored.
    assert fake.updated == [(original.id, {"Name": "no"}), (original.id, {"Name": "always"})]
    assert original.attrs["HostConfig"]["RestartPolicy"] == {"Name": "always"}


async def test_replacement_without_healthcheck_must_stay_up_for_the_window():
    fake = FakeDocker()
    original = fake.add("radarr", _attrs())

    result = await _controller(fake).pull_and_recreate("radarr")

    assert result.startswith("✅ radarr updated")
    assert original.removed
    # Looked more than once: a single look right after start proves nothing.
    assert fake.by_name["radarr"].inspected_after_start >= 2


async def test_replacement_healthy_after_a_delay_succeeds_and_removes_the_original():
    fake = FakeDocker()
    fake.replacement_script = "healthy"
    fake.healthy_after = 4
    original = fake.add("radarr", _attrs())

    result = await _controller(fake).pull_and_recreate("radarr")

    assert result.startswith("✅ radarr updated")
    assert original.removed
    assert fake.by_name["radarr"].inspected_after_start == 5


async def test_replacement_still_starting_at_the_deadline_keeps_both():
    fake = FakeDocker()
    fake.replacement_script = "starting"
    original = fake.add("radarr", _attrs())
    backup = f"radarr-pre-update-{original.id[:8]}"

    result = await _controller(fake, healthy_timeout=0.05).pull_and_recreate("radarr")

    assert result.startswith("⏳ radarr was recreated")
    assert "still said starting" in result
    assert f"The old container is still there as `{backup}`; remove it when happy." in result
    # The new one keeps running under the name; the old one is kept, stopped.
    assert fake.by_name["radarr"] is not original
    assert fake.by_name["radarr"].status == "running"
    assert fake.by_name[backup] is original
    assert original.status == "exited" and not original.removed


async def test_unreadable_replacement_state_keeps_both():
    """I looked and I cannot see is not "it stayed up"; never delete the rollback on it."""
    fake = FakeDocker()
    fake.unreadable_after_start = True
    original = fake.add("radarr", _attrs())

    result = await _controller(fake, healthy_timeout=0.05).pull_and_recreate("radarr")

    assert "could not read the new container's state" in result
    assert not original.removed
    assert fake.by_name[f"radarr-pre-update-{original.id[:8]}"] is original


def _restart_policy(c: FakeContainer) -> Any:
    return (c.attrs.get("HostConfig") or {}).get("RestartPolicy")


async def test_kept_backup_of_an_always_container_will_not_start_itself():
    """Docker restarts an "always" container on the next boot even after a stop.

    Left with its own policy, the kept backup would come back beside the
    replacement and two copies would run on the same appdata.
    """
    fake = FakeDocker()
    fake.replacement_script = "starting"
    original = fake.add("radarr", _attrs(RestartPolicy={"Name": "always"}))
    backup = f"radarr-pre-update-{original.id[:8]}"

    result = await _controller(fake, healthy_timeout=0.05).pull_and_recreate("radarr")

    assert result.startswith("⏳ radarr was recreated")
    assert "It will not start on its own" in result
    assert fake.by_name[backup] is original
    assert _restart_policy(original) == {"Name": "no"}
    replacement = fake.by_name["radarr"]
    assert replacement is not original
    assert _restart_policy(replacement)["Name"] == "always"
    assert fake.updated == [(original.id, {"Name": "no"})]


async def test_unreadable_state_keeps_a_backup_that_will_not_start_itself():
    fake = FakeDocker()
    fake.unreadable_after_start = True
    original = fake.add("radarr", _attrs(RestartPolicy={"Name": "unless-stopped"}))

    result = await _controller(fake, healthy_timeout=0.05).pull_and_recreate("radarr")

    assert "could not read the new container's state" in result
    assert "It will not start on its own" in result
    assert _restart_policy(original) == {"Name": "no"}


async def test_backup_kept_because_removal_failed_will_not_start_itself():
    fake = FakeDocker()
    original = fake.add("radarr", _attrs(RestartPolicy={"Name": "always"}))

    def refuse_remove(**_: Any) -> None:
        raise docker.errors.APIError("device or resource busy")

    original.remove = refuse_remove  # type: ignore[method-assign]

    result = await _controller(fake).pull_and_recreate("radarr")

    assert result.startswith("✅ radarr updated")
    assert "It will not start on its own" in result
    assert _restart_policy(original) == {"Name": "no"}
    assert _restart_policy(fake.by_name["radarr"])["Name"] == "always"


async def test_a_refused_policy_change_replaces_nothing():
    """Docker keeps the set-aside original on "always" and says so on inspect.

    Carrying on would leave two "always" copies on one appdata the moment the
    bot exits mid-wait, so the pull stops before anything is created.
    """
    fake = FakeDocker()
    fake.update_error = True
    original = fake.add("radarr", _attrs(RestartPolicy={"Name": "always"}))

    result = await _controller(fake).pull_and_recreate("radarr")

    assert result == (
        "❌ Failed to update radarr: Docker would not turn off the old container's restart "
        "policy, so it was not replaced. Container unchanged. Update it from the Unraid "
        "Docker tab instead."
    )
    assert fake.created == []
    assert fake.by_name == {"radarr": original}
    assert original.status == "running" and not original.removed
    assert _restart_policy(original) == {"Name": "always"}


async def test_a_policy_change_whose_reply_was_lost_carries_on_and_rolls_back_fully():
    """The update raised, but Docker had made the change.

    Inspect reads "no", so the pull carries on; a rollback must then put
    "always" back rather than call the original unchanged with it left at "no".
    """
    fake = FakeDocker()
    fake.update_response_lost = True
    fake.replacement_script = "exits"
    original = fake.add("radarr", _attrs(RestartPolicy={"Name": "always"}))

    result = await _controller(fake).pull_and_recreate("radarr")

    assert len(fake.created) == 1
    _assert_rolled_back(fake, original, result)
    assert _restart_policy(original) == {"Name": "always"}
    assert fake.updated == [(original.id, {"Name": "no"}), (original.id, {"Name": "always"})]


async def test_a_policy_change_docker_cannot_confirm_replaces_nothing():
    """The update raised and the read-back failed too: nothing is created.

    Whether the change took is unknown, so the rollback puts the original
    policy back anyway (a no-op if it never changed).
    """
    fake = FakeDocker()
    fake.update_response_lost = True
    original = fake.add("radarr", _attrs(RestartPolicy={"Name": "always"}))
    fake.inspect_errors.add(original.id)

    result = await _controller(fake).pull_and_recreate("radarr")

    assert "Docker would not turn off the old container's restart policy" in result
    assert "Container unchanged." in result
    assert fake.created == []
    assert fake.by_name == {"radarr": original} and original.status == "running"
    assert _restart_policy(original) == {"Name": "always"}
    assert fake.updated == [(original.id, {"Name": "no"}), (original.id, {"Name": "always"})]


async def test_unconfirmed_policy_whose_restore_is_refused_says_to_check_it():
    fake = FakeDocker()
    fake.update_response_lost = True
    original = fake.add("radarr", _attrs(RestartPolicy={"Name": "always"}))
    fake.inspect_errors.add(original.id)
    api = fake.containers.client.api
    real_update = api.update_container

    def refuse_restore(cid: str, restart_policy: dict | None = None, **kw: Any) -> Any:
        if restart_policy and restart_policy.get("Name") != "no":
            raise docker.errors.APIError("500 Server Error: update failed")
        return real_update(cid, restart_policy=restart_policy, **kw)

    api.update_container = refuse_restore

    result = await _controller(fake).pull_and_recreate("radarr")

    assert fake.created == []
    assert fake.by_name == {"radarr": original} and original.status == "running"
    assert "Container unchanged" not in result
    assert "check it is `always`" in result


async def test_a_clean_update_leaves_the_replacement_policy_alone():
    """Only the set-aside original is switched to "no", and it is then removed."""
    fake = FakeDocker()
    original = fake.add("radarr", _attrs(RestartPolicy={"Name": "always"}))

    result = await _controller(fake).pull_and_recreate("radarr")

    assert result.startswith("✅ radarr updated")
    assert "pre-update" not in result
    assert original.removed
    assert _restart_policy(fake.by_name["radarr"])["Name"] == "always"
    assert [cid for cid, _ in fake.updated] == [original.id]


async def test_a_container_with_no_restart_policy_is_not_touched():
    fake = FakeDocker()
    fake.start_error = True
    original = fake.add("radarr", _attrs(RestartPolicy={"Name": "no", "MaximumRetryCount": 0}))

    result = await _controller(fake).pull_and_recreate("radarr")

    _assert_rolled_back(fake, original, result)
    assert fake.updated == []


async def test_bot_exiting_during_the_readiness_wait_leaves_one_copy_that_starts_itself():
    """The bot restarts (or dies) while the replacement is being watched.

    Nothing after that await runs: no rollback, no keep message. The
    original was set to "no" before the replacement existed, so the next
    reboot starts the replacement only, not both on the same appdata.
    """
    import asyncio

    fake = FakeDocker()
    fake.replacement_script = "healthy"
    fake.healthy_after = 10_000
    original = fake.add("radarr", _attrs(RestartPolicy={"Name": "always"}))
    backup = f"radarr-pre-update-{original.id[:8]}"

    task = asyncio.create_task(_controller(fake, healthy_timeout=60).pull_and_recreate("radarr"))
    for _ in range(300):
        await asyncio.sleep(0.01)
        current = fake.by_name.get("radarr")
        if current is not None and current is not original and current.inspected_after_start:
            break
    else:
        pytest.fail("the replacement was never watched")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert fake.by_name[backup] is original
    assert original.status == "exited" and not original.removed
    assert _restart_policy(original) == {"Name": "no"}
    replacement = fake.by_name["radarr"]
    assert replacement.status == "running"
    assert _restart_policy(replacement)["Name"] == "always"


def _refuse_removal(fake: FakeDocker) -> None:
    def refuse(cid: str, force: bool = False) -> None:
        raise docker.errors.APIError("removal of container is already in progress")

    fake.containers.client.api.remove_container = refuse


async def test_failed_replacement_that_cannot_be_removed_leaves_the_original_off():
    """The CRITICAL path: both copies exist, and only the user can sort it out.

    Until then a reboot must not start the stopped original beside the
    replacement Docker would not remove.
    """
    fake = FakeDocker()
    fake.replacement_script = "exits"
    original = fake.add("radarr", _attrs(RestartPolicy={"Name": "always"}))
    backup = f"radarr-pre-update-{original.id[:8]}"
    _refuse_removal(fake)

    result = await _controller(fake).pull_and_recreate("radarr")

    assert result.startswith("❌ CRITICAL: the new radarr failed")
    assert f"stopped as `{backup}`" in result
    assert "restart policy was set to `no` for the update" in result
    assert "set it back to `always` once it is running again" in result
    assert fake.by_name[backup] is original and original.status == "exited"
    assert _restart_policy(original) == {"Name": "no"}


async def test_original_that_cannot_be_renamed_back_says_to_restore_its_policy():
    """The other CRITICAL reply: the user renames it back by hand, policy too."""
    fake = FakeDocker()
    fake.start_error = True
    original = fake.add(
        "radarr", _attrs(RestartPolicy={"Name": "on-failure", "MaximumRetryCount": 5}),
    )
    backup = f"radarr-pre-update-{original.id[:8]}"
    real_rename = original.rename

    def rename(new_name: str) -> None:
        if new_name == "radarr":
            raise docker.errors.APIError("Conflict: name radarr in use")
        real_rename(new_name)

    original.rename = rename  # type: ignore[method-assign]

    result = await _controller(fake).pull_and_recreate("radarr")

    assert result.startswith("❌ CRITICAL: radarr could not be updated or restored")
    assert f"stopped as `{backup}`" in result
    assert "set it back to `on-failure:5` once it is running again" in result
    assert _restart_policy(original) == {"Name": "no"}


@pytest.mark.parametrize("policy", [
    {"Name": "always", "MaximumRetryCount": 0},
    {"Name": "unless-stopped", "MaximumRetryCount": 0},
    {"Name": "on-failure", "MaximumRetryCount": 5},
])
async def test_rollback_restores_the_original_restart_policy_exactly(policy):
    fake = FakeDocker()
    fake.replacement_script = "exits"
    original = fake.add("radarr", _attrs(RestartPolicy=dict(policy)))

    result = await _controller(fake).pull_and_recreate("radarr")

    _assert_rolled_back(fake, original, result)
    assert _restart_policy(original) == policy
    assert fake.updated == [(original.id, {"Name": "no"}), (original.id, policy)]


async def test_rollback_says_so_when_docker_will_not_restore_the_policy():
    fake = FakeDocker()
    fake.replacement_script = "exits"
    original = fake.add("radarr", _attrs(RestartPolicy={"Name": "on-failure", "MaximumRetryCount": 3}))
    api = fake.containers.client.api
    real_update = api.update_container

    def refuse_restore(cid: str, restart_policy: dict | None = None, **kw: Any) -> Any:
        if restart_policy and restart_policy.get("Name") != "no":
            raise docker.errors.APIError("500 Server Error: update failed")
        return real_update(cid, restart_policy=restart_policy, **kw)

    api.update_container = refuse_restore

    result = await _controller(fake).pull_and_recreate("radarr")

    # Still started: a running original with the wrong policy beats a stopped one.
    assert fake.by_name == {"radarr": original} and original.status == "running"
    assert "restored unchanged" not in result
    assert "would not put its restart policy back to `on-failure:3`" in result
    assert _restart_policy(original) == {"Name": "no"}


async def test_a_second_pull_of_the_same_container_is_refused_while_the_first_runs():
    import asyncio

    fake = FakeDocker()
    fake.replacement_script = "healthy"
    fake.healthy_after = 10
    fake.add("radarr", _attrs())
    fake.add("sonarr", _attrs() | {"Id": "f" * 64})
    controller = _controller(fake)

    first = asyncio.create_task(controller.pull_and_recreate("radarr"))
    await asyncio.sleep(0.03)  # the first is now watching its replacement
    second = await controller.pull_and_recreate("radarr")
    other = await controller.pull_and_recreate("sonarr")  # a different container is not held up

    assert second.startswith("⏳ radarr is already being updated")
    assert other.startswith("✅ sonarr updated")
    assert (await first).startswith("✅ radarr updated")
    assert len([c for c in fake.created if c["image"] == "app:latest"]) == 2  # radarr once, sonarr once
    # Once the first has finished, the next pull runs.
    assert (await controller.pull_and_recreate("radarr")).startswith("✅ radarr updated")


# -- /pull follows the reference the container was run with ------------------


async def test_pulls_the_configured_tag_not_the_images_first_tag():
    """Config.Image app:stable, local tags [app:edge, app:stable]: tags[0] switched channel."""
    fake = FakeDocker()
    attrs = _attrs()
    attrs["Config"]["Image"] = "app:stable"
    fake.add("radarr", attrs, tags=["app:edge", "app:stable"])

    result = await _controller(fake).pull_and_recreate("radarr")

    fake.images.pull.assert_called_once_with("app", tag="stable")
    assert fake.created[0]["image"] == "app:stable"
    assert "pulled app:stable" in result


async def test_untagged_reference_pulls_latest_and_keeps_the_reference():
    fake = FakeDocker()
    attrs = _attrs()
    attrs["Config"]["Image"] = "lscr.io/linuxserver/radarr"
    fake.add("radarr", attrs, tags=["lscr.io/linuxserver/radarr:latest", "radarr:mine"])

    await _controller(fake).pull_and_recreate("radarr")

    fake.images.pull.assert_called_once_with("lscr.io/linuxserver/radarr", tag="latest")
    assert fake.created[0]["image"] == "lscr.io/linuxserver/radarr"


def test_docker_py_pulls_one_tag_for_the_call_pull_makes():
    """Drive the installed docker-py: an explicit tag must never become all_tags."""
    client = docker.DockerClient(base_url="tcp://127.0.0.1:9", version="1.44")
    client.api.pull = MagicMock(return_value=iter([]))  # type: ignore[method-assign]
    client.api.inspect_image = MagicMock(return_value={"Id": "sha256:" + "1" * 64})  # type: ignore[method-assign]

    client.images.pull("lscr.io/linuxserver/radarr", tag="latest")

    args, kwargs = client.api.pull.call_args
    assert args == ("lscr.io/linuxserver/radarr",)
    assert kwargs["tag"] == "latest" and kwargs["all_tags"] is False


async def test_digest_pinned_container_is_not_recreated():
    fake = FakeDocker()
    attrs = _attrs()
    pinned = "app@sha256:" + "a" * 64
    attrs["Config"]["Image"] = pinned
    original = fake.add("radarr", attrs, tags=["app:latest"])

    result = await _controller(fake).pull_and_recreate("radarr")

    assert result.startswith("📌 Not updating radarr: it is pinned to a digest")
    assert pinned in result and "Container unchanged" in result
    fake.images.pull.assert_not_called()
    assert original.status == "running" and fake.created == []


@pytest.mark.parametrize("tags,expected", [
    (["app:stable"], "app:stable"),
    (["app:edge", "app:stable"], None),
    ([], None),
])
async def test_container_run_by_image_id_falls_back_to_a_single_tag(tags, expected):
    fake = FakeDocker()
    attrs = _attrs()
    attrs["Config"]["Image"] = "sha256:" + "e" * 64
    original = fake.add("radarr", attrs, tags=tags)

    result = await _controller(fake).pull_and_recreate("radarr")

    if expected:
        assert fake.created[0]["image"] == expected
        assert result.startswith("✅ radarr updated")
    else:
        assert result.startswith("❌ Not updating radarr: it runs from an image ID")
        fake.images.pull.assert_not_called()
        assert original.status == "running"


@pytest.mark.parametrize("configured,tags,image_id,expected", [
    ("app:stable", ["app:edge", "app:stable"], None, ("app", "stable", "app:stable")),
    ("app", ["app:latest"], None, ("app", "latest", "app")),
    ("registry.lan:5000/team/app", [], None, ("registry.lan:5000/team/app", "latest",
                                               "registry.lan:5000/team/app")),
    ("registry.lan:5000/app:2.1", [], None, ("registry.lan:5000/app", "2.1",
                                             "registry.lan:5000/app:2.1")),
    # docker run 3f57d9401f8d: a short ID of the image in use is an ID.
    ("3f57d9401f8d", ["app:2"], "sha256:3f57d9401f8d" + "0" * 52, ("app", "2", "app:2")),
    # An all-hex name that is not the image's ID is a name.
    ("cafe1234", ["other:1"], "sha256:" + "9" * 64, ("cafe1234", "latest", "cafe1234")),
    (None, ["app:3"], None, ("app", "3", "app:3")),
])
def test_pull_target(configured, tags, image_id, expected):
    from src.services.container_control import pull_target

    target = pull_target(configured, tags, image_id)

    assert not target.refusal
    assert (target.repository, target.tag, target.configured) == expected


def test_pull_target_with_tag_and_digest_is_pinned():
    from src.services.container_control import pull_target

    target = pull_target("app:1.2@sha256:" + "b" * 64, ["app:1.2"], None)

    assert target.pinned and "pinned to a digest" in target.refusal
