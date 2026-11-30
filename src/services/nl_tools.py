"""Tool definitions for Claude API tool use in natural language chat."""

import asyncio
import logging
from typing import Any, TYPE_CHECKING

import docker

from src.state import ContainerStateManager
from src.unraid.monitors.array_monitor import disk_status_verdict, parity_writing
from src.models import ContainerInfo
from src.utils.formatting import parse_int
from src.utils.sanitize import sanitize_for_prompt, sanitize_logs
from src.services.docker_client import DockerClientLike

if TYPE_CHECKING:
    from src.services.container_control import ContainerController
    from src.monitors.resource_monitor import ResourceMonitor
    from src.alerts.recent_errors import RecentErrorsBuffer
    from src.unraid.monitors.system_monitor import UnraidSystemMonitor

logger = logging.getLogger(__name__)

# Tools that change a container. At most one per user message reaches the
# confirmation step; the processor refuses the rest.
ACTION_TOOLS = frozenset({"restart_container", "stop_container", "start_container", "pull_container"})


def get_tool_definitions() -> list[dict[str, Any]]:
    """Return tool definitions for Claude API.

    These tools allow Claude to query container/server status and perform
    actions when the user asks questions in natural language.

    Returns:
        List of tool definitions following Claude's tool-use specification.
    """
    return [
        # Read-only tools
        {
            "name": "get_container_list",
            "description": "Get a list of all Docker containers with their current status (running, stopped, etc.). Use this to see what containers exist on the server.",
            "input_schema": {
                "type": "object",
                "properties": {},
                "required": [],
            },
        },
        {
            "name": "get_container_status",
            "description": "Get detailed status information for a specific container including state, health, uptime, and restart count.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Container name or partial name to match.",
                    },
                },
                "required": ["name"],
            },
        },
        {
            "name": "get_container_logs",
            "description": "Get recent log output from a container. Useful for diagnosing issues or checking application output.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Container name or partial name to match.",
                    },
                    "lines": {
                        "type": "integer",
                        "description": "Number of log lines to retrieve. Defaults to 50.",
                    },
                },
                "required": ["name"],
            },
        },
        {
            "name": "get_resource_usage",
            "description": "Get CPU and memory usage statistics for containers. If no name is provided, returns stats for all running containers.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Optional container name to get stats for a specific container.",
                    },
                },
                "required": [],
            },
        },
        {
            "name": "get_server_stats",
            "description": "Get overall server statistics including CPU, memory, disk usage, and uptime.",
            "input_schema": {
                "type": "object",
                "properties": {},
                "required": [],
            },
        },
        {
            "name": "get_array_status",
            "description": "Get Unraid array status including disk health, parity status, and storage capacity.",
            "input_schema": {
                "type": "object",
                "properties": {},
                "required": [],
            },
        },
        {
            "name": "get_recent_errors",
            "description": "Get recent errors and warnings from container logs. If no name is provided, returns errors from all monitored containers.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Optional container name to filter errors for a specific container.",
                    },
                },
                "required": [],
            },
        },
        # Action tools (require confirmation)
        {
            "name": "restart_container",
            "description": "Restart a Docker container. This will stop and then start the container, which may cause brief downtime.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Container name or partial name to restart.",
                    },
                },
                "required": ["name"],
            },
        },
        {
            "name": "stop_container",
            "description": "Stop a running Docker container. The container will remain stopped until manually started.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Container name or partial name to stop.",
                    },
                },
                "required": ["name"],
            },
        },
        {
            "name": "start_container",
            "description": "Start a stopped Docker container.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Container name or partial name to start.",
                    },
                },
                "required": ["name"],
            },
        },
        {
            "name": "pull_container",
            "description": "Pull the latest image for a container and recreate the container on it. The container restarts, so expect brief downtime.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Container name or partial name whose image should be pulled.",
                    },
                },
                "required": ["name"],
            },
        },
    ]


_TOOL_SCHEMAS: dict[str, dict[str, Any]] = {
    tool["name"]: tool["input_schema"] for tool in get_tool_definitions()
}


def validate_tool_args(schema: dict[str, Any], args: Any) -> dict[str, Any] | str:
    """Check model-supplied tool arguments against a tool's input schema.

    Returns the cleaned arguments, or a reason string. Integers given as
    numeric strings or whole floats are coerced; anything else of the wrong
    type is refused. Unknown keys are dropped.
    """
    if args is None:
        args = {}
    if not isinstance(args, dict):
        return f"arguments must be an object, got {type(args).__name__}"
    props: dict[str, Any] = schema.get("properties", {})
    cleaned: dict[str, Any] = {}
    for key, spec in props.items():
        if key not in args or args[key] is None:
            continue
        value = args[key]
        expected = spec.get("type")
        if expected == "string":
            if not isinstance(value, str):
                return f"{key}: expected a string, got {type(value).__name__}"
        elif expected == "integer":
            if isinstance(value, bool):
                return f"{key}: expected an integer, got bool"
            if isinstance(value, float) and value.is_integer():
                value = int(value)
            elif isinstance(value, str):
                parsed = parse_int(value)
                if parsed is None:
                    return f"{key}: expected an integer, got {value[:20]!r}"
                value = parsed
            elif not isinstance(value, int):
                return f"{key}: expected an integer, got {type(value).__name__}"
        cleaned[key] = value
    for key in schema.get("required", []):
        if key not in cleaned or (isinstance(cleaned[key], str) and not cleaned[key].strip()):
            return f"missing required argument {key!r}"
    return cleaned


class NLToolExecutor:
    """Executes NL tools using existing service code."""

    def __init__(
        self,
        state: ContainerStateManager,
        docker_client: DockerClientLike,
        protected_containers: list[str] | None = None,
        controller: "ContainerController | None" = None,
        resource_monitor: "ResourceMonitor | None" = None,
        recent_errors_buffer: "RecentErrorsBuffer | None" = None,
        unraid_system_monitor: "UnraidSystemMonitor | None" = None,
        log_max_chars: int = 3000,
    ):
        """Initialize the tool executor.

        Args:
            state: Container state manager for querying container info.
            docker_client: Docker client for container operations.
            protected_containers: List of container names that cannot be modified.
            controller: Container controller for actions (restart, stop, etc.).
            resource_monitor: Resource monitor for CPU/memory stats.
            recent_errors_buffer: Buffer of recent errors from containers.
            unraid_system_monitor: Unraid system monitor for server stats.
        """
        self._state = state
        self._docker = docker_client
        self._protected = set(protected_containers or [])
        self._controller = controller
        self._resource_monitor = resource_monitor
        self._recent_errors = recent_errors_buffer
        self._unraid = unraid_system_monitor
        self._log_max_chars = log_max_chars

    def set_controller(self, controller: "ContainerController") -> None:
        """Set the container controller (for deferred wiring at startup)."""
        self._controller = controller

    async def execute(self, tool_name: str, args: Any) -> str:
        """Execute a tool and return the result as a string.

        Model-supplied arguments are checked against the tool's schema first.
        Any failure comes back as a "Tool error:" string for the model to read,
        never as an exception that would end the user's whole reply.
        """
        schema = _TOOL_SCHEMAS.get(tool_name)
        handler = getattr(self, f"_tool_{tool_name}", None)
        if schema is None or handler is None:
            return f"Tool error: unknown tool {tool_name!r}"
        checked = validate_tool_args(schema, args)
        if isinstance(checked, str):
            return f"Tool error: {checked}"
        try:
            result: str = await handler(checked)
        except Exception as e:
            logger.error(f"NL tool {tool_name} failed: {type(e).__name__}: {e}")
            return f"Tool error: {tool_name} failed ({type(e).__name__})"
        return result

    def _resolve_container(self, name: str) -> ContainerInfo | str:
        """Resolve partial container name. Returns ContainerInfo or error string.

        Args:
            name: Full or partial container name.

        Returns:
            ContainerInfo if exactly one match, error string otherwise.
        """
        matches = self._state.find_by_name(name)
        if not matches:
            return f"No container found matching '{name}'"
        if len(matches) > 1:
            names = ", ".join(c.name for c in matches)
            return f"Multiple containers match '{name}': {names}. Please be more specific."
        return matches[0]

    async def _tool_get_container_list(self, args: dict[str, Any]) -> str:
        """Get list of all containers with status."""
        containers = self._state.get_all()
        if not containers:
            return "No containers found."
        lines = []
        running = [c for c in containers if c.status == "running"]
        stopped = [c for c in containers if c.status != "running"]
        if running:
            lines.append(f"Running ({len(running)}):")
            for c in sorted(running, key=lambda x: x.name):
                health = f" [{c.health}]" if c.health else ""
                lines.append(f"  - {c.name}{health}")
        if stopped:
            lines.append(f"\nStopped ({len(stopped)}):")
            for c in sorted(stopped, key=lambda x: x.name):
                lines.append(f"  - {c.name}")
        return "\n".join(lines)

    async def _tool_get_container_status(self, args: dict[str, Any]) -> str:
        """Get detailed status for a specific container."""
        name = args.get("name", "")
        resolved = self._resolve_container(name)
        if isinstance(resolved, str):
            return resolved
        c = resolved
        lines = [f"Container: {c.name}"]
        lines.append(f"Status: {c.status}")
        if c.health:
            lines.append(f"Health: {c.health}")
        lines.append(f"Image: {c.image}")
        if c.uptime_seconds is not None:
            hours = c.uptime_seconds // 3600
            minutes = (c.uptime_seconds % 3600) // 60
            if hours > 0:
                lines.append(f"Uptime: {hours}h {minutes}m")
            else:
                lines.append(f"Uptime: {minutes}m")
        return "\n".join(lines)

    async def _tool_get_container_logs(self, args: dict[str, Any]) -> str:
        """Get recent logs from a container."""
        name = args.get("name", "")
        lines = max(1, min(args.get("lines", 50), 200))
        resolved = self._resolve_container(name)
        if isinstance(resolved, str):
            return resolved
        try:
            container = await asyncio.to_thread(self._docker.containers.get, resolved.name)
            log_bytes = await asyncio.to_thread(container.logs, tail=lines, timestamps=False)
            logs = log_bytes.decode("utf-8", errors="replace")
            if not logs.strip():
                return f"No recent logs for {resolved.name}"
            # Sanitize logs (also truncates to max_length) to prevent prompt injection
            safe_logs = sanitize_logs(logs, max_length=self._log_max_chars)
            return f"Logs for {resolved.name}:\n{safe_logs}"
        except docker.errors.NotFound:
            return f"Container '{resolved.name}' not found"
        except Exception as e:
            return f"Error getting logs: {e}"

    async def _tool_get_resource_usage(self, args: dict[str, Any]) -> str:
        """Get CPU and memory usage for containers."""
        if self._resource_monitor is None:
            return "Resource monitoring not available."

        name = args.get("name")
        if name:
            # Get stats for specific container
            resolved = self._resolve_container(name)
            if isinstance(resolved, str):
                return resolved

            stats = await self._resource_monitor.get_container_stats(resolved.name)
            if stats is None:
                return f"Container '{resolved.name}' is not running or stats unavailable."

            return (
                f"Resource usage for {stats.name}:\n"
                f"  CPU: {stats.cpu_percent:.1f}%\n"
                f"  Memory: {stats.memory_percent:.1f}% "
                f"({stats.memory_display} / {stats.memory_limit_display})"
            )

        # Get stats for all running containers
        all_stats = await self._resource_monitor.get_all_stats()
        if not all_stats:
            return "No running containers found."

        # Sort by CPU usage descending
        all_stats.sort(key=lambda s: s.cpu_percent, reverse=True)

        lines = ["Resource usage (sorted by CPU):"]
        for stats in all_stats:
            lines.append(
                f"  {stats.name}: CPU {stats.cpu_percent:.1f}%, "
                f"Mem {stats.memory_percent:.1f}% ({stats.memory_display})"
            )
        return "\n".join(lines)

    async def _tool_get_server_stats(self, args: dict[str, Any]) -> str:
        """Get overall server statistics."""
        if self._unraid is None:
            return "Unraid monitoring not configured."

        metrics = await self._unraid.get_current_metrics()
        if metrics is None:
            return "Failed to retrieve server metrics."

        lines = ["Server Statistics:"]

        # CPU info
        cpu_percent = metrics.get("cpu_percent", 0)
        cpu_temp = metrics.get("cpu_temperature")
        lines.append(f"  CPU: {cpu_percent:.1f}%")
        if cpu_temp is not None:
            lines.append(f"  CPU Temperature: {cpu_temp:.1f}°C")

        # Memory info
        memory_percent = metrics.get("memory_percent", 0)
        memory_used = metrics.get("memory_used", 0)
        memory_total = metrics.get("memory_total", 0)
        if memory_total > 0:
            used_gb = memory_used / (1024**3)
            total_gb = memory_total / (1024**3)
            lines.append(f"  Memory: {memory_percent:.1f}% ({used_gb:.1f}GB / {total_gb:.1f}GB)")
        else:
            lines.append(f"  Memory: {memory_percent:.1f}%")

        # Uptime if available
        uptime = metrics.get("uptime")
        if uptime:
            lines.append(f"  Uptime: {uptime}")

        return "\n".join(lines)

    async def _tool_get_array_status(self, args: dict[str, Any]) -> str:
        """Get Unraid array status."""
        if self._unraid is None:
            return "Unraid monitoring not configured."

        status = await self._unraid.get_array_status()
        if status is None:
            return "Failed to retrieve array status."

        lines = ["Array Status:"]

        # Array state
        state = status.get("state", "unknown")
        lines.append(f"  State: {state}")

        # Capacity info (from GraphQL: capacity.kilobytes.{used,total,free})
        capacity_kb = status.get("capacity", {}).get("kilobytes", {})
        kb_to_tb = 1024 * 1024 * 1024  # KB -> TB
        used_kb = float(capacity_kb.get("used", 0))
        total_kb = float(capacity_kb.get("total", 0))
        free_kb = float(capacity_kb.get("free", 0))
        if total_kb > 0:
            used_tb = used_kb / kb_to_tb
            total_tb = total_kb / kb_to_tb
            free_tb = free_kb / kb_to_tb
            percent = (used_kb / total_kb) * 100
            lines.append(f"  Capacity: {used_tb:.1f}TB / {total_tb:.1f}TB ({percent:.1f}% used, {free_tb:.1f}TB free)")

        # A sync writes to its target, which reads DISK_INVALID until done;
        # the same verdict the array monitor alerts on.
        rebuilding = parity_writing(status)
        if rebuilding:
            pc = status.get("parityCheckStatus") or {}
            progress = pc.get("progress")
            lines.append(
                "  Parity operation in progress"
                + (f" ({progress}%)" if progress is not None else "")
                + ": disks marked 'being rebuilt' are expected, not faults"
            )

        def describe(disk: dict[str, Any]) -> str:
            d_status = str(disk.get("status") or "unknown")
            verdict = disk_status_verdict(d_status, rebuilding)
            label = d_status.replace("DISK_", "")
            if verdict == "rebuilding":
                label += " (being rebuilt, expected)"
            elif verdict == "empty":
                label += " (empty slot, no disk assigned, not a fault)"
            elif verdict == "fault":
                label += " (FAULT)"
            return label

        def assigned(devices: list[dict[str, Any]]) -> str:
            # Counted as /array counts them: an empty slot (DISK_NP) holds no disk.
            empty = sum(
                1 for d in devices
                if disk_status_verdict(str(d.get("status") or ""), rebuilding) == "empty"
            )
            text = f"{len(devices) - empty} assigned"
            if empty:
                text += f", {empty} empty slot" + ("s" if empty != 1 else "")
            return text

        # Parity info
        parities = status.get("parities", [])
        if parities:
            lines.append(f"  Parity Disks: {assigned(parities)}")
            for p in parities:
                name = p.get("name", "unknown")
                temp = p.get("temp", 0)
                lines.append(f"    - {name}: {describe(p)} ({temp}°C)")

        # Data disk info (status values are like "DISK_OK", "DISK_NP", etc.)
        disks = status.get("disks", [])
        if disks:
            lines.append(f"  Data Disks: {assigned(disks)}")
            flagged = [
                d for d in disks
                if disk_status_verdict(str(d.get("status") or ""), rebuilding) != "ok"
            ]
            faults = [
                d for d in flagged
                if disk_status_verdict(str(d.get("status") or ""), rebuilding) == "fault"
            ]
            if faults:
                lines.append(f"  Warning: {len(faults)} disk(s) have issues:")
            if flagged:
                for disk in flagged:
                    lines.append(f"    - {disk.get('name', 'unknown')}: {describe(disk)}")
            if not faults:
                lines.append("  No disk faults")

        # Cache info
        caches = status.get("caches", [])
        if caches:
            lines.append(f"  Cache Disks: {assigned(caches)}")
            for cache in caches:
                name = cache.get("name", "unknown")
                c_status = cache.get("status", "unknown").replace("DISK_", "")
                temp = cache.get("temp", 0)
                lines.append(f"    - {name}: {c_status} ({temp}°C)")

        return "\n".join(lines)

    async def _tool_get_recent_errors(self, args: dict[str, Any]) -> str:
        """Get recent errors from container logs."""
        if self._recent_errors is None:
            return "Error tracking not available."

        name = args.get("name")
        if name:
            # Get errors for specific container
            resolved = self._resolve_container(name)
            if isinstance(resolved, str):
                return resolved

            errors = self._recent_errors.get_recent(resolved.name)
            if not errors:
                return f"No recent errors for {resolved.name}."

            lines = [f"Recent errors for {resolved.name} ({len(errors)} unique):"]
            for i, error in enumerate(errors[:10], 1):  # Limit to 10
                error_display = sanitize_for_prompt(error, max_length=200)
                lines.append(f"  {i}. {error_display}")
            if len(errors) > 10:
                lines.append(f"  ... and {len(errors) - 10} more")
            return "\n".join(lines)

        # Get errors for all containers
        all_containers = self._state.get_all()
        containers_with_errors = []

        for container in all_containers:
            errors = self._recent_errors.get_recent(container.name)
            if errors:
                containers_with_errors.append((container.name, errors))

        if not containers_with_errors:
            return "No recent errors detected across any containers."

        lines = ["Recent errors by container:"]
        for container_name, errors in sorted(containers_with_errors, key=lambda x: -len(x[1])):
            lines.append(f"\n{container_name} ({len(errors)} errors):")
            for error in errors[:3]:  # Show first 3 per container
                error_display = sanitize_for_prompt(error, max_length=100)
                lines.append(f"  - {error_display}")
            if len(errors) > 3:
                lines.append(f"  ... and {len(errors) - 3} more")

        return "\n".join(lines)

    async def _tool_restart_container(self, args: dict[str, Any]) -> str:
        """Request container restart (requires confirmation)."""
        name = args.get("name", "")
        resolved = self._resolve_container(name)
        if isinstance(resolved, str):
            return resolved

        if resolved.name in self._protected:
            return f"Cannot restart {resolved.name} - it's a protected container."

        # Return confirmation request (actual restart happens after user confirms)
        return f"CONFIRMATION_NEEDED:restart:{resolved.name}"

    async def _tool_stop_container(self, args: dict[str, Any]) -> str:
        """Request container stop (requires confirmation)."""
        name = args.get("name", "")
        resolved = self._resolve_container(name)
        if isinstance(resolved, str):
            return resolved

        if resolved.name in self._protected:
            return f"Cannot stop {resolved.name} - it's a protected container."

        return f"CONFIRMATION_NEEDED:stop:{resolved.name}"

    async def _tool_start_container(self, args: dict[str, Any]) -> str:
        """Request container start (requires confirmation)."""
        name = args.get("name", "")
        resolved = self._resolve_container(name)
        if isinstance(resolved, str):
            return resolved

        if resolved.name in self._protected:
            return f"Cannot start {resolved.name} - it's a protected container."

        return f"CONFIRMATION_NEEDED:start:{resolved.name}"

    async def _tool_pull_container(self, args: dict[str, Any]) -> str:
        """Request container pull/update (requires confirmation)."""
        name = args.get("name", "")
        resolved = self._resolve_container(name)
        if isinstance(resolved, str):
            return resolved

        if resolved.name in self._protected:
            return f"Cannot update {resolved.name} - it's a protected container."

        return f"CONFIRMATION_NEEDED:pull:{resolved.name}"
