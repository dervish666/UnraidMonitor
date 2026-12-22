"""Unraid server monitoring commands."""

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Callable, Awaitable, Iterable, TYPE_CHECKING

from aiogram.types import Message
from aiogram.enums import ChatAction

from src.alerts.mute_manager import parse_duration
from src.utils.formatting import (
    escape_markdown,
    format_mute_expiry,
    format_uptime,
    safe_reply,
    truncate_message,
)
from src.unraid.monitors.array_monitor import (
    cache_pools,
    disk_label,
    disk_status_verdict,
    disk_status_words,
    format_fs_usage,
    fs_usage,
    parity_writing,
    pool_name,
)
from src.alerts.base_mute_manager import save_note_of
from src.alerts.severity import bold_markdown

if TYPE_CHECKING:
    from src.unraid.monitors.system_monitor import UnraidSystemMonitor
    from src.unraid.monitors.array_monitor import ArrayMonitor
    from src.alerts.server_mute_manager import ServerMuteManager
    from src.nut.monitor import UpsMonitor

logger = logging.getLogger(__name__)


def rearm_unmuted(
    categories: Iterable[str],
    array_monitor: "ArrayMonitor | None" = None,
    ups_monitor: "UpsMonitor | None" = None,
    system_monitor: "UnraidSystemMonitor | None" = None,
) -> None:
    """Re-arm the monitors of mute categories that were just lifted early.

    The monitors skip their checks while muted, so what they remember is from
    before the mute: a disk that cooled and overheated again, a second power
    cut, or a CPU that is still hot, matched the remembered state and was
    never announced. Re-arming makes the next poll report what is true now.
    Each monitor also re-arms itself on its first poll after a mute it
    skipped, which is what covers a mute that simply expires.
    """
    lifted = set(categories)
    if "server" in lifted and system_monitor is not None:
        system_monitor.clear_alert_state()
    if "array" in lifted and array_monitor is not None:
        array_monitor.clear_alert_state()
    if "ups" in lifted and ups_monitor is not None:
        ups_monitor.clear_alert_state()


def format_boot_uptime(uptime_str: str) -> str:
    """Uptime from Unraid's boot timestamp (ISO, e.g. "2026-01-02T18:14:24.693Z").

    Anything that doesn't parse is shown as given.
    """
    if not uptime_str:
        return "Unknown"
    try:
        boot_time = datetime.fromisoformat(uptime_str.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return uptime_str
    return format_uptime(int((datetime.now(timezone.utc) - boot_time).total_seconds()))


async def format_server_brief(system_monitor: "UnraidSystemMonitor") -> str | None:
    """Format brief server status.

    Returns:
        Formatted string or None if unavailable.
    """
    metrics = await system_monitor.get_current_metrics()

    if not metrics:
        return None

    cpu = metrics.get("cpu_percent") or 0
    temp = metrics.get("cpu_temperature")
    memory = metrics.get("memory_percent") or 0
    uptime = format_boot_uptime(metrics.get("uptime", ""))

    temp_str = f" ({temp:.1f}°C)" if temp is not None else ""
    return (
        f"🖥️ *Unraid Server*\n"
        f"CPU: {cpu:.1f}%{temp_str} • RAM: {memory:.1f}%\n"
        f"Uptime: {uptime}"
    )


async def format_server_detailed(system_monitor: "UnraidSystemMonitor") -> str | None:
    """Format detailed server status.

    Returns:
        Formatted string or None if unavailable.
    """
    # Fetch metrics and array status in parallel
    metrics, array = await asyncio.gather(
        system_monitor.get_current_metrics(),
        system_monitor.get_array_status(),
    )

    if not metrics:
        return None

    cpu = metrics.get("cpu_percent") or 0
    temp = metrics.get("cpu_temperature")
    memory = metrics.get("memory_percent") or 0
    memory_gb = (metrics.get("memory_used") or 0) / (1024**3)
    memory_total_gb = (metrics.get("memory_total") or 0) / (1024**3)
    memory_cached_gb = (metrics.get("memory_cached") or 0) / (1024**3)
    uptime = format_boot_uptime(metrics.get("uptime", ""))

    lines = [
        "🖥️ *Unraid Server Status*\n",
        f"*CPU:* {cpu:.1f}%",
    ]

    if temp is not None:
        lines.append(f"*CPU Temp:* {temp:.1f}°C")

    if memory_total_gb > 0:
        lines.append(f"\n*Memory:* {memory:.1f}% ({memory_gb:.1f} of {memory_total_gb:.1f} GB)")
    else:
        lines.append(f"\n*Memory:* {memory:.1f}%")
    if memory_cached_gb >= 0.1:
        # Worth naming: it is why "free" looks tiny next to this percentage.
        lines.append(f"*Disk cache:* {memory_cached_gb:.1f} GB (reclaimable)")
    lines.append(f"\n*Uptime:* {uptime}")
    if array:
        state = array.get("state", "Unknown")
        capacity_kb = array.get("capacity", {}).get("kilobytes", {})
        kb_to_tb = 1024 * 1024 * 1024
        used_tb = float(capacity_kb.get("used", 0)) / kb_to_tb
        total_tb = float(capacity_kb.get("total", 0)) / kb_to_tb
        free_tb = float(capacity_kb.get("free", 0)) / kb_to_tb

        lines.append(f"\n*Array:* {state}")
        if total_tb > 0:
            lines.append(f"*Storage:* {used_tb:.1f} / {total_tb:.1f} TB ({free_tb:.1f} TB free)")

        # One line per cache pool, not per pool device, read the way the
        # pool alert reads it: usage from cache_pools(), the hottest member's
        # temperature and the worst member's status, so a fault on cache2 is
        # not hidden behind cache.
        caches = array.get("caches") or []
        pools = {pool.name: pool for pool in cache_pools(caches)}
        rebuilding = parity_writing(array)
        members: dict[str, list[dict[str, Any]]] = {}
        for cache in caches:
            members.setdefault(pool_name(str(cache.get("name") or "cache")), []).append(cache)
        for name, devices in members.items():
            parts = []
            pool = pools.get(name)
            if pool is not None:
                parts.append(format_fs_usage(pool.used_kib, pool.size_kib))
            temps = [
                t for t in (d.get("temp") for d in devices)
                if isinstance(t, (int, float)) and not isinstance(t, bool)
            ]
            if temps:
                parts.append(f"{max(temps)}°C")
            worst = _worst_device(devices, rebuilding)
            status_text = _status_text(worst, rebuilding)
            worst_verdict = disk_status_verdict(str(worst.get("status") or ""), rebuilding)
            if len(devices) > 1 and worst_verdict not in ("ok", "empty"):
                # Name the member: "Cache: disabled (DSBL)" did not say that
                # it was cache2, the device to go and check.
                member = disk_label(str(worst.get("name") or name), "cache")
                status_text = f"{member} {status_text}"
            parts.append(escape_markdown(status_text))
            lines.append(bold_markdown(f"{name.title()}:") + " " + " • ".join(parts))

    return "\n".join(lines)


async def format_disks(system_monitor: "UnraidSystemMonitor") -> str | None:
    """Format disk status.

    Returns:
        Formatted string or None if unavailable.
    """
    array = await system_monitor.get_array_status()

    if not array:
        return None

    parities = array.get("parities", [])
    disks = array.get("disks", [])
    caches = array.get("caches", [])

    lines = ["💾 *Disk Status*\n"]
    # A disk a sync or rebuild is writing to reads DISK_INVALID; that is
    # progress, not a fault.
    rebuilding = parity_writing(array)

    # The disk types the array monitor alerts with, so a disk is named the
    # same here as in its alert ("Disk 3", "Parity disk").
    if parities:
        lines.append("*Parity:*")
        for parity in parities:
            lines.append(_format_disk_line(parity, rebuilding, "Parity Disk"))
        lines.append("")

    if disks:
        lines.append("*Data Disks:*")
        for disk in disks:
            lines.append(_format_disk_line(disk, rebuilding, "Data Disk"))
        lines.append("")

    if caches:
        lines.append("*Cache:*")
        for cache in caches:
            lines.append(_format_disk_line(cache, rebuilding, "Cache Disk"))

    return "\n".join(lines).rstrip()


def server_command(
    system_monitor: "UnraidSystemMonitor",
) -> Callable[[Message], Awaitable[None]]:
    """Factory for /server command handler."""

    async def handler(message: Message) -> None:
        text = (message.text or "").strip()
        detailed = "detailed" in text.lower()

        if message.bot:
            await message.bot.send_chat_action(chat_id=message.chat.id, action=ChatAction.TYPING)

        if detailed:
            response = await format_server_detailed(system_monitor)
        else:
            response = await format_server_brief(system_monitor)

        if response:
            await safe_reply(message, response)
        else:
            await message.answer("🖥️ Unraid server unavailable or not configured.")

    return handler


def mute_server_command(
    mute_manager: "ServerMuteManager",
) -> Callable[[Message], Awaitable[None]]:
    """Factory for /mute-server command handler."""

    async def handler(message: Message) -> None:
        text = (message.text or "").strip()
        parts = text.split()

        if len(parts) < 2:
            await message.answer(
                "Usage: `/mute_server <duration>`\n\n"
                "Examples: `2h`, `30m`, `24h`\n\n"
                "This mutes ALL server alerts (system, array, UPS).",
                parse_mode="Markdown",
            )
            return

        duration_str = parts[1]
        duration = parse_duration(duration_str)

        if not duration:
            await message.answer(
                f"Invalid duration: `{duration_str}`\n"
                "Use format like `15m`, `2h`, `24h`",
                parse_mode="Markdown",
            )
            return

        expiry = mute_manager.mute_server(duration)

        await safe_reply(
            message,
            f"🔇 *Muted all server alerts* {format_mute_expiry(expiry)}\n\n"
            f"System, array, and UPS alerts suppressed.\n"
            # Outside a code span, which Telegram copies instead of running.
            f"Use /unmute\\_server to unmute early.{save_note_of(mute_manager)}",
        )

    return handler


def unmute_server_command(
    mute_manager: "ServerMuteManager",
    array_monitor: "ArrayMonitor | None" = None,
    ups_monitor: "UpsMonitor | None" = None,
    system_monitor: "UnraidSystemMonitor | None" = None,
) -> Callable[[Message], Awaitable[None]]:
    """Factory for /unmute-server command handler."""

    async def handler(message: Message) -> None:
        if mute_manager.unmute_server():
            rearm_unmuted(("server", "array", "ups"), array_monitor, ups_monitor, system_monitor)
            await safe_reply(
                message,
                "🔔 *Unmuted all server alerts*\n\n"
                f"System, array, and UPS alerts are now enabled.{save_note_of(mute_manager)}",
            )
        else:
            await message.answer("Server alerts are not currently muted.")

    return handler


def mute_array_command(
    mute_manager: "ServerMuteManager",
) -> Callable[[Message], Awaitable[None]]:
    """Factory for /mute-array command handler."""

    async def handler(message: Message) -> None:
        text = (message.text or "").strip()
        parts = text.split()

        if len(parts) < 2:
            await message.answer(
                "Usage: `/mute_array <duration>`\n\n"
                "Examples: `2h`, `30m`, `24h`\n\n"
                "This mutes array alerts (disk/parity warnings).",
                parse_mode="Markdown",
            )
            return

        duration_str = parts[1]
        duration = parse_duration(duration_str)

        if not duration:
            await message.answer(
                f"Invalid duration: `{duration_str}`\n"
                "Use format like `15m`, `2h`, `24h`",
                parse_mode="Markdown",
            )
            return

        expiry = mute_manager.mute_array(duration)

        await safe_reply(
            message,
            f"🔇 *Muted array alerts* {format_mute_expiry(expiry)}\n\n"
            f"Disk and parity alerts suppressed.\n"
            f"Use /unmute\\_array to unmute early.{save_note_of(mute_manager)}",
        )

    return handler


def unmute_array_command(
    mute_manager: "ServerMuteManager",
    array_monitor: "ArrayMonitor | None" = None,
) -> Callable[[Message], Awaitable[None]]:
    """Factory for /unmute-array command handler."""

    async def handler(message: Message) -> None:
        if mute_manager.unmute_array():
            rearm_unmuted(("array",), array_monitor)
            await safe_reply(
                message,
                "🔔 *Unmuted array alerts*\n\n"
                f"Disk and parity alerts are now enabled.{save_note_of(mute_manager)}",
            )
        else:
            await message.answer("Array alerts are not currently muted.")

    return handler


# A fault gets the disk alert's mark, so the view and the alert agree. An
# empty slot (DISK_NP) is neither healthy nor a fault, so it gets a neutral mark,
# and ranks below OK: tied, whichever member came first stood for the pool.
_VERDICT_ICON = {"ok": "✅", "empty": "⚪", "rebuilding": "🔄", "fault": "🔴"}
_VERDICT_RANK = {"empty": 0, "ok": 1, "rebuilding": 2, "fault": 3}


def _status_text(disk: dict[str, Any], rebuilding: bool) -> str:
    """``OK``, or the disk alert's words with the short code: ``disabled (DSBL)``.

    Unescaped: the code can hold an underscore (``NP_MISSING``).
    """
    status = str(disk.get("status") or "")
    code = status.replace("DISK_", "") or "UNKNOWN"
    if disk_status_verdict(status, rebuilding) == "ok":
        return code
    phrase, _ = disk_status_words(status, rebuilding)
    # A status with no words already names its code ("status DISK_FOO").
    return phrase if status in phrase else f"{phrase} ({code})"


def _worst_device(devices: list[dict[str, Any]], rebuilding: bool) -> dict[str, Any]:
    """The member whose status says most: a fault, then a rebuild, then OK, then an empty slot."""
    return max(
        devices,
        key=lambda d: _VERDICT_RANK[disk_status_verdict(str(d.get("status") or ""), rebuilding)],
    )


def _format_disk_line(
    disk: dict[str, Any], rebuilding: bool = False, disk_type: str = "Disk",
) -> str:
    """One disk: used/size (NN%) where it has a filesystem, else its size."""
    name = escape_markdown(disk_label(str(disk.get("name") or "unknown"), disk_type))
    status = str(disk.get("status") or "")
    # No status is no all-clear: the line reads UNKNOWN.
    icon = _VERDICT_ICON[disk_status_verdict(status, rebuilding)] if status else "❔"

    parts = []
    usage = fs_usage(disk)
    if usage is not None:
        parts.append(format_fs_usage(*usage))
    else:
        try:
            size_kb = int(disk.get("size") or 0)
        except (ValueError, TypeError):
            size_kb = 0
        if size_kb > 0:
            # Size is in KiB: 1 TiB = 1024^3.
            parts.append(f"{size_kb / (1024**3):.1f}TB")
    temp = disk.get("temp")
    if temp is not None:
        parts.append(f"{temp}°C")
    parts.append(escape_markdown(_status_text(disk, rebuilding)))
    return f"  {icon} {name}: " + " • ".join(parts)


def disks_command(
    system_monitor: "UnraidSystemMonitor",
) -> Callable[[Message], Awaitable[None]]:
    """Factory for /disks command handler."""

    async def handler(message: Message) -> None:
        if message.bot:
            await message.bot.send_chat_action(chat_id=message.chat.id, action=ChatAction.TYPING)
        response = await format_disks(system_monitor)

        if response:
            await safe_reply(message, truncate_message(response))
        else:
            await message.answer("💾 Disk status unavailable.")

    return handler


def array_command(
    system_monitor: "UnraidSystemMonitor",
) -> Callable[[Message], Awaitable[None]]:
    """Factory for /array command handler."""

    async def handler(message: Message) -> None:
        array = await system_monitor.get_array_status()

        if not array:
            await message.answer("💾 Array status unavailable.")
            return

        state = array.get("state", "Unknown")
        capacity_kb = array.get("capacity", {}).get("kilobytes", {})

        # Convert kilobytes to TB
        kb_to_tb = 1024 * 1024 * 1024
        used_tb = float(capacity_kb.get("used", 0)) / kb_to_tb
        total_tb = float(capacity_kb.get("total", 0)) / kb_to_tb
        free_tb = float(capacity_kb.get("free", 0)) / kb_to_tb

        # Calculate percentage
        percent_used = (used_tb / total_tb * 100) if total_tb > 0 else 0

        # Count devices
        disks = array.get("disks", [])
        parities = array.get("parities", [])
        caches = array.get("caches", [])

        # Check for issues, with the array monitor's parity-aware verdict: a
        # disk being rebuilt reads DISK_INVALID and is not a fault.
        rebuilding = parity_writing(array)

        def assigned(devices: list[dict[str, Any]]) -> int:
            # An empty slot (DISK_NP) holds no disk, so it is not counted.
            return sum(
                1 for d in devices
                if disk_status_verdict(str(d.get("status") or ""), rebuilding) != "empty"
            )

        data_disk_count = assigned(disks)
        parity_count = assigned(parities)
        cache_count = assigned(caches)

        issues = []
        for device in [*disks, *parities, *caches]:
            d_status = str(device.get("status") or "UNKNOWN")
            verdict = disk_status_verdict(d_status, rebuilding)
            if verdict in ("ok", "empty"):
                continue
            label = d_status.replace("DISK_", "")
            icon = "🔄" if verdict == "rebuilding" else "⚠️"
            suffix = " (being rebuilt)" if verdict == "rebuilding" else ""
            # Escaped: NP_MISSING's underscore broke the Markdown of the reply.
            issues.append(
                f"  {icon} {escape_markdown(str(device.get('name', 'unknown')))}: "
                f"{escape_markdown(label)}{suffix}"
            )

        # Build response
        lines = [
            "💾 *Array Status*\n",
            f"*State:* {state}",
        ]

        if total_tb > 0:
            lines.append(f"*Storage:* {used_tb:.1f} / {total_tb:.1f} TB ({percent_used:.0f}% used)")
            lines.append(f"*Free:* {free_tb:.1f} TB")

        lines.append("\n*Devices:*")
        lines.append(f"  Data disks: {data_disk_count}")
        lines.append(f"  Parity: {parity_count}")
        lines.append(f"  Cache: {cache_count}")

        if issues:
            lines.append("\n*Issues:*")
            lines.extend(issues)

        await safe_reply(message, "\n".join(lines))

    return handler
