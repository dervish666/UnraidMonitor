from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from aiogram import Bot, Dispatcher

from src.config import Settings, AppConfig, AIConfig
from src.state import ContainerStateManager
from src.monitors.docker_events import DockerEventMonitor
from src.monitors.log_watcher import LogWatcher
from src.monitors.memory_monitor import MemoryMonitor
from src.monitors.resource_monitor import ResourceMonitor, host_cpu_cores
from src.alerts.loudness import Loudness, QuietHours, bot_timezone, set_quiet_hours
from src.alerts.manager import ChatIdStore
from src.alerts.rate_limiter import RateLimiter
from src.utils.formatting import escape_markdown
from src.utils.telegram_retry import send_with_retry
from src.alerts.ignore_manager import IgnoreManager
from src.alerts.recent_errors import RecentErrorsBuffer
from src.alerts.mute_manager import MuteManager
from src.alerts.server_mute_manager import ServerMuteManager
from src.unraid.monitors.availability import UnraidAvailability
from src.bot.command_menu import publish_command_menu
from src.bot.telegram_bot import register_commands
from src.restart import restart_bot
from src.analysis.pattern_analyzer import PatternAnalyzer
from src.unraid.client import UnraidClientWrapper
from src.unraid.monitors.system_monitor import UnraidSystemMonitor
from src.unraid.monitors.array_monitor import ArrayMonitor
from src.unraid.monitors.notification_monitor import UnraidNotificationMonitor
from src.nut.client import NutClient
from src.nut.monitor import UpsMonitor
from src.alert_proxy import AlertManagerProxy
from src.background import _BackgroundTasks
from src.monitor_callbacks import (
    make_log_error_handler,
    make_server_alert_handler,
    make_memory_alert_handler,
    make_ask_restart_handler,
    make_mute_maintenance_loop,
)
from src.bot.health_command import (
    BOT_VERSION, ai_summary, build_startup_lines, collect_status, startup_hints,
)
from src.constants import (
    WHATS_NEW,
    ANNOUNCED_VERSION_PATH,
    ANNOUNCED_NOTIFICATIONS_PATH,
    ANNOUNCED_UPDATES_PATH,
    DEFAULT_OLLAMA_HOST,
    LLM_REQUEST_TIMEOUT_SECONDS,
    OLLAMA_REQUEST_TIMEOUT_SECONDS,
    MODEL_DISCOVERY_TIMEOUT_SECONDS,
    NOTIFICATION_FIRST_POLL_WAIT_SECONDS,
)
from src.utils.version_store import read_announced_version, write_announced_version
from src.utils.last_alive import LastAlive, OfflineGap, fetch_boot_time


if TYPE_CHECKING:
    from src.services.llm.registry import ProviderRegistry
    from src.utils.heartbeat import OffHostPing

logger = logging.getLogger(__name__)


class _UnraidComponents:
    __slots__ = (
        "client", "system_monitor", "array_monitor", "notification_monitor",
        "server_mute_manager", "array_mute_manager", "availability",
        "resource_monitor_ref", "ups_monitor", "server_alert_handler",
    )

    def __init__(self) -> None:
        self.client: UnraidClientWrapper | None = None
        self.system_monitor: UnraidSystemMonitor | None = None
        self.array_monitor: ArrayMonitor | None = None
        self.notification_monitor: UnraidNotificationMonitor | None = None
        self.server_mute_manager: ServerMuteManager | None = None
        # Same object as server_mute_manager: one store, array is a category.
        self.array_mute_manager: ServerMuteManager | None = None
        self.availability: UnraidAvailability | None = None
        self.resource_monitor_ref: list[ResourceMonitor | None] = [None]
        self.ups_monitor: UpsMonitor | None = None
        # Reused by the UPS monitor, which is independent of Unraid.
        self.server_alert_handler: Any | None = None


async def _build_provider_registry(
    config: AppConfig,
    settings: Settings,
    ai_config: AIConfig,
) -> Any:
    # The SDKs cost about 30 MB and 400 ms to import, so only the ones this
    # setup uses are loaded.
    from src.services.llm.registry import ProviderRegistry
    from src.services.llm.ollama_provider import OllamaProvider

    anthropic_client = None
    openai_client = None
    ollama_client = None
    ollama_models: list[Any] = []

    if config.anthropic_api_key:
        import anthropic

        anthropic_client = anthropic.AsyncAnthropic(
            api_key=config.anthropic_api_key, timeout=LLM_REQUEST_TIMEOUT_SECONDS
        )

    if settings.openai_api_key:
        import openai

        openai_client = openai.AsyncOpenAI(
            api_key=settings.openai_api_key, timeout=LLM_REQUEST_TIMEOUT_SECONDS
        )

    async def _discover_ollama() -> list[Any]:
        if not ai_config.ollama_host:
            return []
        try:
            import aiohttp
            async with aiohttp.ClientSession() as session:
                return await OllamaProvider.discover_models(
                    host=ai_config.ollama_host, session=session,
                )
        except Exception as e:
            logger.warning(f"Failed to discover Ollama models: {e}")
            return []

    anthropic_names: dict[str, str] = {}
    provider_problems: dict[str, str] = {}

    async def _discover_anthropic() -> list[str]:
        if anthropic_client is None:
            return []
        import anthropic

        try:
            models_page = await asyncio.wait_for(
                anthropic_client.models.list(limit=100),
                timeout=MODEL_DISCOVERY_TIMEOUT_SECONDS,
            )
            models = [m.id for m in models_page.data]
            for m in models_page.data:
                display = getattr(m, "display_name", None)
                if isinstance(display, str) and display:
                    anthropic_names[m.id] = display
            logger.info("Discovered %d Anthropic models", len(models))
            return models
        except anthropic.AuthenticationError as e:
            # A rejected key will not fix itself, and every AI call would fail
            # the same way. Record it so the startup message says so.
            logger.error("Anthropic rejected the API key: %s", e)
            provider_problems["anthropic"] = "Anthropic rejected the API key"
            return []
        except Exception as e:
            logger.info("Could not list Anthropic models (using defaults): %s", e)
            return []

    # OpenAI has no discovery call here, so a rejected OpenAI key is not
    # detected at startup; it surfaces on the first chat or /diagnose call.
    ollama_models, discovered_anthropic = await asyncio.gather(
        _discover_ollama(), _discover_anthropic(),
    )

    # The host defaults to localhost, where most setups run nothing. Offered
    # regardless, /model listed an Ollama with no models. A host the user
    # typed in stays, since it may only be slow to start.
    if ollama_models or (ai_config.ollama_host and ai_config.ollama_host != DEFAULT_OLLAMA_HOST):
        import openai

        ollama_client = openai.AsyncOpenAI(
            base_url=f"{ai_config.ollama_host}/v1",
            api_key="ollama",
            timeout=OLLAMA_REQUEST_TIMEOUT_SECONDS,
        )

    feature_models_raw = {
        "nl_processor": ai_config.nl_processor_model,
        "diagnostic": ai_config.diagnostic_model,
        "pattern_analyzer": ai_config.pattern_analyzer_model,
    }
    feature_models = {k: v for k, v in feature_models_raw.items() if v is not None}

    registry = ProviderRegistry(
        anthropic_client=anthropic_client,
        openai_client=openai_client,
        ollama_client=ollama_client,
        ollama_models=ollama_models,
        default_model=ai_config.default_model,
        feature_models=feature_models,
        config_path=settings.config_path,
        ollama_default_model=ai_config.ollama_default_model,
        discovered_anthropic_models=discovered_anthropic or None,
        model_display_names=anthropic_names,
        provider_problems=provider_problems,
    )

    providers = registry.get_available_providers()
    if providers:
        provider_names = ", ".join(p.display_name for p in providers)
        logger.info(f"LLM providers available: {provider_names}")
        logger.info("LLM models in use: %s", registry.describe_models())
    else:
        logger.warning("No LLM providers configured - AI features will be disabled")

    return registry


def _init_unraid(
    config: AppConfig,
    settings: Settings,
    chat_id_store: ChatIdStore,
    bot: Bot,
) -> _UnraidComponents:
    uc = _UnraidComponents()
    unraid_config = config.unraid

    if unraid_config.enabled and settings.unraid_api_key:
        logger.info("Initializing Unraid monitoring...")

        uc.server_mute_manager = ServerMuteManager(json_path="data/server_mutes.json")
        uc.server_mute_manager.import_legacy_array_mutes("data/array_mutes.json")
        uc.array_mute_manager = uc.server_mute_manager

        uc.client = UnraidClientWrapper(
            host=unraid_config.host,
            api_key=settings.unraid_api_key,
            port=unraid_config.port,
            verify_ssl=unraid_config.verify_ssl,
            use_ssl=unraid_config.use_ssl,
        )

        on_server_alert = make_server_alert_handler(
            chat_id_store, bot, config, escape_markdown, uc.resource_monitor_ref,
            array_mute_manager=uc.array_mute_manager,
            server_mute_manager=uc.server_mute_manager,
            unraid_config=config.unraid,
        )
        uc.server_alert_handler = on_server_alert

        # One ladder for both pollers: they hit the same API, and two
        # "Unraid API Unavailable" alerts for one outage is noise.
        uc.availability = UnraidAvailability(on_server_alert, uc.server_mute_manager)

        uc.system_monitor = UnraidSystemMonitor(
            client=uc.client,
            config=unraid_config,
            on_alert=on_server_alert,
            mute_manager=uc.server_mute_manager,
            availability=uc.availability,
            memory_alerts=not config.memory_management.enabled,
        )

        uc.array_monitor = ArrayMonitor(
            client=uc.client,
            config=unraid_config,
            on_alert=on_server_alert,
            mute_manager=uc.server_mute_manager,
            availability=uc.availability,
        )

        if unraid_config.notifications_enabled:
            uc.notification_monitor = UnraidNotificationMonitor(
                client=uc.client,
                config=unraid_config,
                # Plain variant (no mute/threshold buttons). It returns False
                # on a failed send, and the relay keeps that notification unseen.
                on_alert=make_server_alert_handler(
                    chat_id_store, bot, config, escape_markdown, uc.resource_monitor_ref,
                ),
                mute_manager=uc.server_mute_manager,
                state_path=ANNOUNCED_NOTIFICATIONS_PATH,
            )
            logger.info(
                f"Unraid notification relay enabled "
                f"(>= {unraid_config.notifications_min_importance})"
            )
    else:
        if not unraid_config.enabled:
            logger.info("Unraid monitoring disabled in config")
        elif not settings.unraid_api_key:
            logger.warning("UNRAID_API_KEY not set - Unraid monitoring disabled")

    return uc


def _init_nut(
    config: AppConfig,
    settings: Settings,
    chat_id_store: ChatIdStore,
    bot: Bot,
    uc: _UnraidComponents,
) -> None:
    """Build the UPS monitor when a NUT host can be worked out.

    On by default, and independent of Unraid: NUT runs over the network, so a
    plain Docker host with a UPS elsewhere on the LAN works the same. With no
    host to try, nothing is built and nothing alerts.
    """
    nut_config = config.nut
    if not nut_config.enabled:
        logger.info("UPS monitoring disabled in config")
        return

    host = nut_config.resolve_host(config.unraid.host)
    if not host:
        logger.info(
            "UPS monitoring on, but no NUT host is set and no Unraid host to "
            "fall back to. Set nut.host in config.yaml to enable it."
        )
        return

    if uc.server_mute_manager is None:
        uc.server_mute_manager = ServerMuteManager(json_path="data/server_mutes.json")

    if uc.server_alert_handler is None:
        uc.server_alert_handler = make_server_alert_handler(
            chat_id_store, bot, config, escape_markdown, uc.resource_monitor_ref,
            array_mute_manager=uc.array_mute_manager,
            server_mute_manager=uc.server_mute_manager,
            unraid_config=config.unraid,
        )

    client = NutClient(
        host=host,
        port=nut_config.port,
        username=settings.nut_username,
        password=settings.nut_password,
    )
    uc.ups_monitor = UpsMonitor(
        client=client,
        config=nut_config,
        on_alert=uc.server_alert_handler,
        mute_manager=uc.server_mute_manager,
    )
    logger.info(f"UPS monitoring configured against {client.target}")


def _init_alert_infrastructure(
    config: AppConfig,
    bot: Bot,
    chat_id_store: ChatIdStore,
) -> tuple[RateLimiter, IgnoreManager, RecentErrorsBuffer, MuteManager, AlertManagerProxy]:
    log_watching_config = config.log_watching
    bot_config = config.bot

    rate_limiter = RateLimiter(cooldown_seconds=log_watching_config["cooldown_seconds"])
    ignore_manager = IgnoreManager(
        config_ignores=log_watching_config.get("container_ignores", {}),
        json_path="data/ignored_errors.json",
    )
    recent_errors_buffer = RecentErrorsBuffer(
        max_age_seconds=log_watching_config.get("cooldown_seconds", 900),
    )
    mute_manager = MuteManager(json_path="data/mutes.json")
    alert_manager = AlertManagerProxy(
        bot, chat_id_store, error_display_max_chars=bot_config.error_display_max_chars,
        cooldown_seconds=log_watching_config["cooldown_seconds"],
    )
    return rate_limiter, ignore_manager, recent_errors_buffer, mute_manager, alert_manager


def _init_nl_processor(
    registry: Any,
    state: ContainerStateManager,
    monitor: DockerEventMonitor,
    resource_monitor: ResourceMonitor | None,
    recent_errors_buffer: RecentErrorsBuffer,
    uc: _UnraidComponents,
    ai_config: AIConfig,
    bot_config: Any,
    config: AppConfig,
) -> Any:
    has_nl_provider = registry.get_provider("nl_processor") is not None
    if not has_nl_provider:
        return None

    from src.services.nl_processor import NLProcessor
    from src.services.nl_tools import NLToolExecutor

    nl_executor = NLToolExecutor(
        state=state,
        docker_client=monitor.shared_client,
        protected_containers=config.protected_containers,
        controller=None,
        resource_monitor=resource_monitor,
        recent_errors_buffer=recent_errors_buffer,
        unraid_system_monitor=uc.system_monitor,
        log_max_chars=bot_config.nl_log_max_chars,
    )
    return NLProcessor(
        registry=registry,
        feature="nl_processor",
        tool_executor=nl_executor,
        max_tokens=ai_config.nl_processor_max_tokens,
        max_tool_iterations=ai_config.nl_max_tool_iterations,
        max_conversation_exchanges=ai_config.nl_max_conversation_exchanges,
    )


async def _send_startup_notification(
    bot: Bot,
    chat_id_store: ChatIdStore,
    state: ContainerStateManager,
    log_watching_config: dict[str, Any],
    uc: _UnraidComponents,
    image_update_monitor: Any = None,
    auto_heal_config: Any = None,
    resource_monitor: Any = None,
    memory_monitor: Any = None,
    log_watcher: Any = None,
    monitor: Any = None,
    registry: ProviderRegistry | None = None,
    offline_gap: OfflineGap | None = None,
) -> None:
    previous = read_announced_version(ANNOUNCED_VERSION_PATH)
    show_whats_new = previous != BOT_VERSION and BOT_VERSION in WHATS_NEW
    items = collect_status(
        monitor=monitor, log_watcher=log_watcher, resource_monitor=resource_monitor,
        memory_monitor=memory_monitor, unraid_client=uc.client,
        unraid_system_monitor=uc.system_monitor, unraid_array_monitor=uc.array_monitor,
        unraid_notification_monitor=uc.notification_monitor,
        image_update_monitor=image_update_monitor, auto_heal_config=auto_heal_config,
        ups_monitor=uc.ups_monitor,
    )
    ai_lines, ai_problems = ai_summary(registry)
    from src.utils.json_store import quarantined_files
    parts = build_startup_lines(
        items, version=BOT_VERSION, ai_lines=ai_lines, ai_problems=ai_problems,
        set_aside=quarantined_files(),
        notes=[offline_gap.describe(BOT_VERSION)] if offline_gap is not None else None,
        hints=startup_hints(uc.client, uc.notification_monitor),
    )
    if show_whats_new:
        parts.append("")
        parts.append(f"✨ *What's new in v{BOT_VERSION}*")
        parts.extend(f"  • {item}" for item in WHATS_NEW[BOT_VERSION])
    startup_msg = "\n".join(parts)
    # Header only, on one line. The bot often watches its own container's logs,
    # and the body ("9 for log errors") read back as an error and alerted.
    logger.info("Startup message: %s", parts[0])
    for cid in chat_id_store.get_all_chat_ids():
        try:
            # A restart is not news worth a sound; problems on it already
            # alert on their own.
            await send_with_retry(
                bot.send_message, chat_id=cid, text=startup_msg, parse_mode="Markdown",
                loudness=Loudness.SILENT,
            )
        except Exception as e:
            logger.warning(f"Failed to send startup notification: {e}")
    if show_whats_new:
        write_announced_version(ANNOUNCED_VERSION_PATH, BOT_VERSION)


def build_memory_monitor(
    memory_config: Any,
    docker_client: Any,
    chat_id_store: ChatIdStore,
    bot: Bot,
    protected_containers: list[str] | None = None,
) -> MemoryMonitor:
    """Build the MemoryMonitor regardless of ``memory_config.enabled``.

    The object is inert until ``start()`` is called, and the Stop/Restart buttons
    on Unraid memory alerts need something to act on even when the pressure loop
    is off -- they used to be rendered with no registered handler, so tapping one
    did nothing at all. ``bg.memory_monitor`` remains the single signal for "the
    pressure loop is running", both for starting it and for reporting the feature
    as enabled on the status card and /health.
    """
    return MemoryMonitor(
        docker_client=docker_client,
        config=memory_config,
        on_alert=make_memory_alert_handler(chat_id_store, bot, escape_markdown),
        on_ask_restart=make_ask_restart_handler(chat_id_store, bot, escape_markdown),
        protected_containers=protected_containers,
    )


async def _start_background_monitors(
    bg: _BackgroundTasks,
    resource_monitor: ResourceMonitor | None,
    uc: _UnraidComponents,
    chat_id_store: ChatIdStore,
    bot: Bot,
) -> None:
    bg.add_task(asyncio.create_task(bg.monitor.start(), name="docker-events"))  # type: ignore[union-attr]
    log_watcher = bg.log_watcher
    assert log_watcher is not None
    # With an empty list the watcher waits for one forever; that wait must not
    # read as a live monitor, or a crashed docker-events task goes unnoticed.
    bg.add_task(
        asyncio.create_task(log_watcher.start(), name="log-watcher"),
        idle=lambda: not log_watcher.containers,
    )

    if resource_monitor is not None:
        bg.add_task(asyncio.create_task(resource_monitor.start(), name="resource-monitor"))

    if bg.memory_monitor is not None:
        bg.add_task(asyncio.create_task(bg.memory_monitor.start(), name="memory-monitor"))

    if bg.image_update_monitor is not None:
        bg.add_task(asyncio.create_task(bg.image_update_monitor.start(), name="image-updates"))

    if uc.ups_monitor is not None:
        bg.add_task(asyncio.create_task(uc.ups_monitor.start(), name="ups-monitor"))

    if uc.client:
        try:
            await uc.client.connect()
            if not uc.client.is_connected:
                # connect() logs and returns rather than raising. Monitors
                # still start (they reconnect on each poll, and Unraid may
                # just be booting), but a wrong key must not stay silent.
                for cid in chat_id_store.get_all_chat_ids():
                    try:
                        await send_with_retry(
                            bot.send_message,
                            chat_id=cid,
                            text="⚠️ Can't reach the Unraid API yet. I'll keep retrying.\n"
                                 "If this keeps up, check UNRAID_API_KEY and the host setting.",
                            loudness=Loudness.NORMAL,
                        )
                    except Exception as send_err:
                        logger.error(f"Failed to send Unraid warning to {cid}: {send_err}")
            if uc.system_monitor:
                bg.add_task(asyncio.create_task(uc.system_monitor.start(), name="unraid-system"))
                logger.info("Unraid system monitoring started")
            if uc.array_monitor:
                bg.add_task(asyncio.create_task(uc.array_monitor.start(), name="unraid-array"))
                logger.info("Unraid array monitoring started")
            if uc.notification_monitor:
                bg.add_task(asyncio.create_task(uc.notification_monitor.start(), name="unraid-notifications"))
                logger.info("Unraid notification relay started")
        except Exception as e:
            logger.error(f"Failed to connect to Unraid: {e}")
            for cid in chat_id_store.get_all_chat_ids():
                try:
                    await send_with_retry(
                        bot.send_message,
                        chat_id=cid,
                        text=f"⚠️ Failed to connect to Unraid server: {e}\n"
                             f"Server monitoring is disabled. Check UNRAID_API_KEY and host settings.",
                        loudness=Loudness.NORMAL,
                    )
                except Exception as send_err:
                    logger.error(f"Failed to send Unraid error to {cid}: {send_err}")

    # Yield once so every task created above runs its synchronous prefix and
    # flips is_running=True before the startup card snapshots monitor state.
    # Each monitor's start() sets the flag before its first await, so a single
    # event-loop turn is enough. Without this the Unraid system/array monitors
    # (created after the connect() await, with nothing yielding afterwards) — and
    # all monitors when Unraid is not configured (no connect() await at all) —
    # would render red on the startup card despite running fine moments later.
    await asyncio.sleep(0)


def _docker_answering(monitor: DockerEventMonitor) -> bool:
    """The event monitor's Docker is answering now, and its state is fresh.

    ``shared_client.connected`` stays True through an outage (the wrapper keeps
    the old client), so it cannot tell. A stream error or failed reconnect
    raises the failure streak; only a reconnect that reloaded the container
    list, or an event, clears it.
    """
    return bool(monitor.connected) and monitor.poll_health.consecutive_failures == 0


def _running_names(monitor: DockerEventMonitor, state: ContainerStateManager) -> list[str] | None:
    """Running containers for ``last_alive.json``, or None while Docker is not answering.

    None keeps the last list in the record. An empty or stale state read
    during an outage would otherwise be written as "nothing was running",
    and the next offline census would have nothing to compare against.
    """
    if not _docker_answering(monitor):
        return None
    return [c.name for c in state.get_all() if c.status == "running"]


async def _open_offline_report(
    last_alive: LastAlive | None,
    uc: _UnraidComponents,
    monitor: DockerEventMonitor,
    state: ContainerStateManager,
    chat_id_store: ChatIdStore,
    bot: Bot,
    config: AppConfig,
) -> OfflineGap | None:
    """Work out the offline gap for the startup message and arm the census.

    The census (containers that ran before and do not now) runs on the
    Docker monitor's reconcile pass until it has delivered. One left open by
    a previous run, because the bot restarted inside its grace period or
    Telegram was down, is armed again.
    """
    if last_alive is None:
        return None
    from src.bot.offline_report import OfflineCensus
    from src.constants import BOOT_TIME_LOOKUP_TIMEOUT_SECONDS

    boot = await fetch_boot_time(uc.client, BOOT_TIME_LOOKUP_TIMEOUT_SECONDS)
    gap = last_alive.gap(boot_time=boot)
    if gap is not None:
        logger.info(f"Offline gap: {gap.since.isoformat()} to {gap.until.isoformat()}")
        last_alive.open_census(gap)
    # From here the beats may replace the previous record: the gap is known
    # and any census is on disk.
    last_alive.arm()
    last_alive.write()
    if last_alive.census is not None:
        monitor.reconcile_hooks.append(OfflineCensus(
            last_alive, state, chat_id_store, bot,
            protected=config.protected_containers or [],
            ignored=config.ignored_containers or [],
            docker_connected=lambda: _docker_answering(monitor),
        ))
    return gap


async def start_monitoring(
    config: AppConfig,
    settings: Settings,
    bot: Bot,
    dp: Dispatcher,
    chat_id_store: ChatIdStore,
    bg: _BackgroundTasks,
    last_alive: LastAlive | None = None,
    heartbeat_ping: OffHostPing | None = None,
) -> None:
    """Start all monitors and register bot commands.

    *last_alive* is built in main.py before the heartbeat starts and holds
    the previous run's record until ``_open_offline_report`` has used it;
    *heartbeat_ping* is the off-host ping the heartbeat runs, shown on /health.
    """
    logging.getLogger().setLevel(config.log_level)
    logger.info("Configuration loaded -- starting monitors")

    # Before anything can send: every later message is judged against it.
    quiet = config.quiet_hours
    set_quiet_hours(QuietHours(
        enabled=quiet.enabled, start=quiet.start, end=quiet.end, tz=bot_timezone(),
    ))

    ai_config = config.ai
    bot_config = config.bot
    docker_config = config.docker
    log_watching_config = config.log_watching

    registry = await _build_provider_registry(config, settings, ai_config)

    # Resolved from the registry on each call, so a model picked later with
    # /model (or a provider added after startup) is used without a restart.
    pattern_analyzer = PatternAnalyzer(
        registry=registry,
        max_tokens=ai_config.pattern_analyzer_max_tokens,
        context_lines=ai_config.pattern_analyzer_context_lines,
    )

    state = ContainerStateManager()

    rate_limiter, ignore_manager, recent_errors_buffer, mute_manager, alert_manager = (
        _init_alert_infrastructure(config, bot, chat_id_store)
    )

    uc = _init_unraid(config, settings, chat_id_store, bot)
    _init_nut(config, settings, chat_id_store, bot, uc)

    monitor = DockerEventMonitor(
        state_manager=state,
        ignored_containers=config.ignored_containers,
        alert_manager=alert_manager,
        rate_limiter=rate_limiter,
        mute_manager=mute_manager,
        docker_socket_path=docker_config.socket_path,
        unhealthy_alerted_path="data/unhealthy_alerted.json",
    )

    # Docker being down must not take Unraid and UPS monitoring with it. The
    # shared client starts disconnected and the monitors connect when Docker
    # answers; Docker commands report the outage meanwhile. connect() commits
    # nothing until the container list is loaded, so a daemon that answers
    # but fails the list leaves the monitor disconnected and start() retries.
    try:
        await asyncio.to_thread(monitor.connect)
    except Exception as e:
        logger.error(
            f"Docker is not reachable ({e}). Unraid and UPS monitoring continue; "
            "container monitoring starts when Docker answers."
        )

    bg.monitor = monitor
    if last_alive is not None:
        last_alive.attach(lambda: _running_names(monitor, state))

    on_log_error = make_log_error_handler(mute_manager, rate_limiter, alert_manager)
    monitor.reconcile_hooks.append(on_log_error.retry_pending)
    log_watcher = LogWatcher(
        containers=log_watching_config["containers"],
        error_patterns=log_watching_config["error_patterns"],
        ignore_patterns=log_watching_config["ignore_patterns"],
        on_error=on_log_error,
        ignore_manager=ignore_manager,
        recent_errors_buffer=recent_errors_buffer,
        docker_socket_path=docker_config.socket_path,
    )

    try:
        await asyncio.to_thread(log_watcher.connect)
    except Exception as e:
        logger.warning(f"Log watcher will connect when Docker answers: {e}")

    bg.log_watcher = log_watcher

    # Log watching is editable live (/manage → Features), and a container
    # that appears while the bot runs asks once whether to join. The prompter
    # is built even when asking is off, so an old prompt's buttons still work.
    from src.services.log_watch_control import LogWatchControl, NewContainerPrompter
    log_watch = LogWatchControl(log_watcher, log_watching_config, settings.config_path)
    new_container_prompter = NewContainerPrompter(
        log_watch, bot, chat_id_store,
        enabled=bool(log_watching_config.get("new_container_prompt", True)),
        protected_containers=config.protected_containers,
        ignored_containers=config.ignored_containers,
        known_names=state.get_all_names(),
        docker_client=monitor.shared_client,
    )
    monitor.set_new_container_hook(new_container_prompter.on_new_container)
    monitor.reconcile_hooks.append(new_container_prompter.retry_pending)

    resource_monitor = None
    resource_config = config.resource_monitoring
    if resource_config.enabled:
        resource_monitor = ResourceMonitor(
            docker_client=monitor.shared_client,
            config=resource_config,
            alert_manager=alert_manager,
            rate_limiter=rate_limiter,
            mute_manager=mute_manager,
        )
        logger.info("Resource monitoring enabled")
    else:
        logger.info("Resource monitoring disabled")

    bg.resource_monitor = resource_monitor

    if uc.client or uc.ups_monitor is not None:
        uc.resource_monitor_ref[0] = resource_monitor

    memory_config = config.memory_management
    memory_monitor = build_memory_monitor(
        memory_config, monitor.shared_client, chat_id_store, bot,
        protected_containers=list(config.protected_containers or []),
    )

    if memory_config.enabled:
        bg.memory_monitor = memory_monitor
        logger.info("Memory monitoring enabled")

    image_update_monitor = None
    if config.image_updates.enabled:
        from src.monitors.image_update_monitor import ImageUpdateMonitor
        image_update_monitor = ImageUpdateMonitor(
            docker_client=monitor.shared_client,
            config=config.image_updates,
            alert_manager=alert_manager,
            ignored_containers=config.ignored_containers,
            state_path=ANNOUNCED_UPDATES_PATH,
        )
        logger.info("Image-update detection enabled")
    bg.image_update_monitor = image_update_monitor

    nl_processor = _init_nl_processor(
        registry, state, monitor, resource_monitor, recent_errors_buffer,
        uc, ai_config, bot_config, config,
    )

    async def _restart_to_apply() -> None:
        await restart_bot(bot, chat_id_store)

    from src.bot.alert_actions import HealOffer
    # One object answers both "does the unhealthy alert offer Auto-heal this"
    # and "is its handler registered".
    heal_offer = HealOffer(config.auto_heal, config.protected_containers)
    # A blocking Docker call, so made here off the event loop.
    cpu_cores = await asyncio.to_thread(host_cpu_cores, monitor.shared_client)
    controller, diagnostic_service = register_commands(
        dp,
        state,
        docker_client=monitor.shared_client,
        protected_containers=config.protected_containers,
        registry=registry,
        resource_monitor=resource_monitor,
        resource_config=resource_config,
        ignore_manager=ignore_manager,
        recent_errors_buffer=recent_errors_buffer,
        mute_manager=mute_manager,
        unraid_system_monitor=uc.system_monitor,
        server_mute_manager=uc.server_mute_manager,
        array_mute_manager=uc.array_mute_manager,
        array_monitor=uc.array_monitor,
        nut_config=config.nut,
        ups_monitor=uc.ups_monitor,
        unraid_config=config.unraid if uc.array_mute_manager else None,
        memory_monitor=memory_monitor,
        memory_config=config.memory_management,
        pattern_analyzer=pattern_analyzer,
        nl_processor=nl_processor,
        ai_config=ai_config,
        bot_config=bot_config,
        image_update_monitor=image_update_monitor,
        image_updates_config=config.image_updates,
        auto_heal_config=config.auto_heal,
        restart_cb=_restart_to_apply,
        log_watch=log_watch,
        new_container_prompter=new_container_prompter,
        heal_offer=heal_offer,
        cpu_cores=cpu_cores,
    )

    if nl_processor and controller:
        nl_processor.set_controller(controller)

    if controller is not None:
        from src.services.auto_healer import AutoHealer
        auto_healer = AutoHealer(config=config.auto_heal, controller=controller, alert_manager=alert_manager)
        monitor.set_auto_healer(auto_healer)
        # register_commands registered the heal_add: handlers in the same
        # Docker branch that made this controller.
        alert_manager.heal_offer = heal_offer.applies
        logger.info(
            f"Auto-heal {'enabled' if config.auto_heal.enabled else 'disabled'} "
            f"for {len(config.auto_heal.containers)} container(s)"
        )

    bg.unraid_client = uc.client
    bg.unraid_system_monitor = uc.system_monitor
    bg.unraid_array_monitor = uc.array_monitor
    bg.unraid_notification_monitor = uc.notification_monitor
    bg.ups_monitor = uc.ups_monitor

    bg.mute_managers = [mute_manager]
    if uc.server_mute_manager:
        bg.mute_managers.append(uc.server_mute_manager)

    from aiogram.filters import Command as AiogramCommand
    from src.bot.health_command import health_command
    from datetime import datetime as _dt, timezone as _tz

    _start_time = _dt.now(_tz.utc)
    dp.message.register(
        health_command(
            start_time=_start_time,
            monitor=monitor,
            log_watcher=log_watcher,
            resource_monitor=resource_monitor,
            memory_monitor=bg.memory_monitor,
            unraid_client=uc.client,
            unraid_system_monitor=uc.system_monitor,
            unraid_array_monitor=uc.array_monitor,
            unraid_notification_monitor=uc.notification_monitor,
            ups_monitor=uc.ups_monitor,
            alert_manager=alert_manager,
            image_update_monitor=image_update_monitor,
            auto_heal_config=config.auto_heal,
            heartbeat_ping=heartbeat_ping,
        ),
        AiogramCommand("health"),
    )
    # Last message handler: anything after it that starts with "/" is unreachable.
    from src.bot.telegram_bot import register_unknown_command
    register_unknown_command(dp)

    # Publish last: the menu is a snapshot of what is registered right now, and
    # /health is registered here rather than in register_commands().
    await publish_command_menu(bot, dp)

    await _start_background_monitors(bg, resource_monitor, uc, chat_id_store, bot)

    _mute_maintenance_loop = make_mute_maintenance_loop(
        bg.mute_managers, alert_manager, chat_id_store, bot, escape_markdown,
    )
    bg.add_task(asyncio.create_task(_mute_maintenance_loop(), name="mute-maintenance"), monitor=False)

    logger.info("All monitors started")

    offline_gap = await _open_offline_report(
        last_alive, uc, monitor, state, chat_id_store, bot, config,
    )

    relay = uc.notification_monitor
    if relay is not None and relay.is_running:
        # The relay keeps its own poll streak, outside the outage ladder, and
        # its first fetch is usually still in flight here. Without its answer
        # the card cannot say whether Unraid's own warnings are getting through.
        try:
            await asyncio.wait_for(
                relay.first_poll_done.wait(), NOTIFICATION_FIRST_POLL_WAIT_SECONDS,
            )
        except asyncio.TimeoutError:
            logger.info("Notification relay has not answered yet; startup message sent without it")

    await _send_startup_notification(
        bot, chat_id_store, state, log_watching_config, uc,
        image_update_monitor=image_update_monitor, auto_heal_config=config.auto_heal,
        resource_monitor=resource_monitor, memory_monitor=bg.memory_monitor,
        log_watcher=log_watcher, monitor=monitor, registry=registry,
        offline_gap=offline_gap,
    )
