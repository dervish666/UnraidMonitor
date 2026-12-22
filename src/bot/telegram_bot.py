import logging
from typing import Any, Awaitable, Callable, TYPE_CHECKING

from aiogram import Bot, Dispatcher, BaseMiddleware, F
from aiogram.filters import Command, Filter
from aiogram.types import ErrorEvent, Message, CallbackQuery, TelegramObject

from src.constants import (
    DIAGNOSE_MAX_LINES,
    DIAGNOSTIC_BRIEF_MAX_TOKENS,
    DIAGNOSTIC_CONTEXT_EXPIRY_SECONDS,
    DIAGNOSTIC_DETAIL_MAX_TOKENS,
    LOG_MAX_CHARS,
    LOG_MAX_LINES,
)
from src.state import ContainerStateManager
from src.utils.formatting import escape_markdown, safe_reply
from src.bot.commands import (
    STATUS_DETAIL_PREFIX,
    help_command,
    help_section_callback,
    help_back_callback,
    status_command,
    status_detail_callback,
    logs_command,
)
from src.bot.control_commands import (
    restart_command,
    stop_command,
    start_command,
    pull_command,
    PromptClaims,
    create_ctrl_confirm_callback,
    create_ctrl_cancel_callback,
)
from src.bot.diagnose_command import diagnose_command, diag_details_callback
from src.bot.ignore_command import (
    ignore_command,
    ignores_command,
    IgnoreSelectionState,
    ignore_similar_callback,
    ignore_toggle_callback,
    ignore_all_callback,
    ignore_done_callback,
    ignore_cancel_callback,
)
from src.bot.alert_callbacks import (
    UNMUTE_PREFIX,
    restart_callback,
    logs_callback,
    diagnose_callback,
    mute_callback,
    pull_callback,
    raise_limit_callback,
    set_limit_callback,
    mem_kill_callback,
    mem_cancel_kill_callback,
    mem_restart_callback,
    mem_restart_yes_callback,
    mem_restart_no_callback,
    array_mute_callback,
    array_threshold_callback,
    array_set_threshold_callback,
    server_mute_callback,
    server_threshold_callback,
    server_set_threshold_callback,
    ups_threshold_callback,
    ups_set_threshold_callback,
)
from src.bot.memory_commands import cancel_kill_command
from src.bot.mute_command import mute_command, mutes_command, unmute_command
from src.bot.manage_command import (
    manage_command,
    manage_back_callback,
    manage_status_callback,
    manage_resources_callback,
    manage_server_callback,
    manage_disks_callback,
    manage_ignores_callback,
    manage_ignores_container_callback,
    manage_mutes_callback,
    manage_delete_ignore_callback,
    manage_delete_mute_callback,
    confirmation_unmute_callback,
    manage_features_callback,
    manage_thresholds_callback,
    build_thresholds_view,
    feat_image_toggle_callback,
    feat_notifications_callback,
    feat_ups_toggle_callback,
    feat_heal_open_callback,
    feat_heal_toggle_callback,
    feat_heal_save_callback,
    feat_memres_open_callback,
    feat_memres_toggle_callback,
    feat_memres_save_callback,
    feat_logs_open_callback,
    feat_logs_toggle_callback,
    feat_logs_save_callback,
    log_watch_add_callback,
    log_watch_skip_callback,
    ContainerSelectionState,
)
from src.bot.resources_command import resources_command
from src.bot.unraid_commands import (
    server_command,
    mute_server_command,
    unmute_server_command,
    array_command,
    disks_command,
    mute_array_command,
    unmute_array_command,
)
from src.bot.ups_command import (
    ups_command,
    ups_mute_callback,
)
from src.monitors.resource_monitor import host_cpu_cores
from src.services.container_control import ContainerController
from src.services.diagnostic import DiagnosticService
from src.services.docker_client import DockerClientLike

if TYPE_CHECKING:
    from src.alerts.ignore_manager import IgnoreManager
    from src.alerts.mute_manager import MuteManager
    from src.alerts.recent_errors import RecentErrorsBuffer
    from src.alerts.server_mute_manager import ServerMuteManager
    from src.analysis.pattern_analyzer import PatternAnalyzer
    from src.config import (
        AIConfig,
        AutoHealConfig,
        BotConfig,
        ImageUpdatesConfig,
        MemoryConfig,
        NutConfig,
        ResourceConfig,
        UnraidConfig,
    )
    from src.monitors.image_update_monitor import ImageUpdateMonitor
    from src.monitors.memory_monitor import MemoryMonitor
    from src.monitors.resource_monitor import ResourceMonitor
    from src.nut.monitor import UpsMonitor
    from src.services.llm.registry import ProviderRegistry
    from src.services.log_watch_control import LogWatchControl, NewContainerPrompter
    from src.services.nl_processor import NLProcessor
    from src.unraid.monitors.array_monitor import ArrayMonitor
    from src.unraid.monitors.system_monitor import UnraidSystemMonitor
    from src.bot.setup_wizard import SetupWizard
    from src.bot.alert_actions import HealOffer

logger = logging.getLogger(__name__)


class AuthMiddleware(BaseMiddleware):
    def __init__(self, allowed_users: list[int], chat_id_store: Any = None) -> None:
        self.allowed_users = set(allowed_users)
        self.chat_id_store = chat_id_store
        super().__init__()

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user_id = None
        if isinstance(event, (Message, CallbackQuery)) and event.from_user:
            user_id = event.from_user.id

        if user_id not in self.allowed_users:
            logger.warning(f"Unauthorized access attempt from user {user_id}")
            return None

        # Capture the chat for alerts. Private chats only: an allowed user
        # typing in a group would otherwise send every alert to the group.
        if (
            self.chat_id_store is not None
            and isinstance(event, Message)
            and event.chat
            and event.chat.type == "private"
        ):
            self.chat_id_store.set_chat_id(event.chat.id)

        return await handler(event, data)


def create_auth_middleware(allowed_users: list[int], chat_id_store: Any = None) -> AuthMiddleware:
    """Factory function for auth middleware."""
    return AuthMiddleware(allowed_users, chat_id_store=chat_id_store)


def create_bot(token: str) -> Bot:
    """Create Telegram bot instance."""
    return Bot(token=token)


async def unhandled_callback(callback: CallbackQuery) -> None:
    """Answer any callback no other handler claimed.

    Telegram spins a button's progress indicator until the callback is answered,
    so an unmatched prefix (a stale keyboard, or a feature disabled since the
    message was sent) otherwise looks like the bot ignoring the tap forever.
    """
    logger.warning(f"Unhandled callback data: {callback.data!r}")
    await callback.answer("That button is no longer available.", show_alert=True)


async def unknown_command(message: Message) -> None:
    """Reply to a slash command nothing registered claimed.

    Silence read as the bot being down: a typo like /stauts got no answer at
    all, because the NL handler skips anything starting with "/".
    """
    word = (message.text or "").split(maxsplit=1)[0][:40]
    await safe_reply(message, f"I don't know {escape_markdown(word)}. /help lists the commands.")


def register_unknown_command(dp: Dispatcher) -> None:
    """Register the unknown-command reply. Call after every command handler.

    It matches any text starting with "/", so a command registered after it
    is unreachable (/health is registered in start_monitoring, hence there).
    """
    dp.message.register(unknown_command, F.text.startswith("/"))


async def on_handler_error(event: ErrorEvent) -> bool:
    """Surface handler exceptions to the user instead of failing silently.

    Returns True so aiogram treats the update as handled.
    """
    logger.error(
        f"Unhandled exception in handler: {type(event.exception).__name__}: {event.exception}",
        exc_info=event.exception,
    )

    reason = type(event.exception).__name__
    text = f"⚠️ That failed ({reason}). Check the bot logs for details."

    if event.update.callback_query is not None:
        # Answer first so the button stops spinning -- but in its own guard, or a
        # query that has already expired takes the actual explanation down with it.
        try:
            await event.update.callback_query.answer("Something went wrong")
        except Exception as e:
            logger.warning(f"Failed to answer the failed callback: {e}")

    target = event.update.message
    if event.update.callback_query is not None and isinstance(
        event.update.callback_query.message, Message
    ):
        target = event.update.callback_query.message

    if target is not None:
        try:
            await target.answer(text)
        except Exception as e:
            logger.warning(f"Failed to report handler error to the user: {e}")

    return True


def create_dispatcher(allowed_users: list[int], chat_id_store: Any = None) -> Dispatcher:
    """Create dispatcher with auth middleware and a global error handler."""
    dp = Dispatcher()
    auth = AuthMiddleware(allowed_users, chat_id_store=chat_id_store)
    dp.message.middleware(auth)
    dp.callback_query.middleware(auth)
    dp.errors.register(on_handler_error)
    return dp


def _register_ignore_commands(
    dp: Dispatcher,
    ignore_manager: "IgnoreManager",
    recent_errors_buffer: "RecentErrorsBuffer",
    pattern_analyzer: "PatternAnalyzer | None",
    state: ContainerStateManager | None = None,
) -> None:
    """Register /ignore and /ignores commands with selection callbacks."""
    selection_state = IgnoreSelectionState()
    dp.message.register(
        ignore_command(recent_errors_buffer, ignore_manager, selection_state),
        Command("ignore"),
    )
    dp.message.register(ignores_command(ignore_manager), Command("ignores"))
    dp.callback_query.register(ignore_toggle_callback(selection_state), F.data.startswith("ign_toggle:"))
    dp.callback_query.register(ignore_all_callback(selection_state), F.data == "ign_all")
    dp.callback_query.register(
        ignore_done_callback(ignore_manager, selection_state, pattern_analyzer), F.data == "ign_done",
    )
    dp.callback_query.register(ignore_cancel_callback(selection_state), F.data == "ign_cancel")
    dp.callback_query.register(
        ignore_similar_callback(
            ignore_manager, pattern_analyzer, recent_errors_buffer,
            state.get_all_names if state else None,
        ),
        F.data.startswith("ignore_similar:"),
    )


def _register_unraid_commands(
    dp: Dispatcher,
    unraid_system_monitor: "UnraidSystemMonitor | None",
    server_mute_manager: "ServerMuteManager | None",
    array_mute_manager: "ServerMuteManager | None",
    array_monitor: "ArrayMonitor | None",
    unraid_config: "UnraidConfig | None",
    ups_monitor: "UpsMonitor | None" = None,
    nut_config: "NutConfig | None" = None,
    offer_unmute: bool = False,
    render_thresholds: "Callable[[], tuple[str, Any]] | None" = None,
) -> None:
    """Register Unraid server/array/disk/UPS commands and alert button callbacks.

    Hyphenated commands also answer to an underscore spelling: Telegram
    links a tapped /mute-server only up to the hyphen, and keeps hyphens
    out of the "/" menu. *offer_unmute* says the mdu: handler is registered,
    so mute confirmations may carry an Unmute button. *render_thresholds*
    is the Thresholds panel, where its set buttons land.
    """
    if unraid_system_monitor is not None:
        dp.message.register(server_command(unraid_system_monitor), Command("server"))
        dp.message.register(array_command(unraid_system_monitor), Command("array"))
        dp.message.register(disks_command(unraid_system_monitor), Command("disks"))

    if ups_monitor is not None:
        dp.message.register(ups_command(ups_monitor), Command("ups"))

    if ups_thresholds_available(ups_monitor, nut_config):
        assert nut_config is not None
        dp.callback_query.register(ups_threshold_callback(nut_config), F.data.startswith("ups_thresh:"))
        dp.callback_query.register(
            ups_set_threshold_callback(nut_config, render_thresholds), F.data.startswith("ups_set:"),
        )

    if server_mute_manager is not None:
        dp.callback_query.register(
            ups_mute_callback(server_mute_manager, offer_unmute=offer_unmute), F.data.startswith("ups_mute:"),
        )
        dp.message.register(mute_server_command(server_mute_manager), Command("mute_server", "mute-server"))
        dp.message.register(
            unmute_server_command(server_mute_manager, array_monitor, ups_monitor, unraid_system_monitor),
            Command("unmute_server", "unmute-server"),
        )
        dp.callback_query.register(
            server_mute_callback(server_mute_manager, offer_unmute=offer_unmute), F.data.startswith("srv_mute:"),
        )

    if server_mute_manager is not None and unraid_config is not None:
        dp.callback_query.register(server_threshold_callback(unraid_config), F.data.startswith("srv_thresh:"))
        dp.callback_query.register(
            server_set_threshold_callback(unraid_config, render_thresholds), F.data.startswith("srv_set:"),
        )

    if array_mute_manager is not None:
        dp.message.register(mute_array_command(array_mute_manager), Command("mute_array", "mute-array"))
        dp.message.register(
            unmute_array_command(array_mute_manager, array_monitor=array_monitor),
            Command("unmute_array", "unmute-array"),
        )
        dp.callback_query.register(
            array_mute_callback(array_mute_manager, offer_unmute=offer_unmute), F.data.startswith("arr_mute:"),
        )
        # The Disks button renders on disk alerts beside the array mute buttons.
        from src.bot.alert_actions import disks_view_callback
        from src.constants import DISKS_VIEW_CALLBACK
        dp.callback_query.register(
            disks_view_callback(unraid_system_monitor), F.data == DISKS_VIEW_CALLBACK,
        )

    if array_mute_manager is not None and unraid_config is not None:
        dp.callback_query.register(array_threshold_callback(unraid_config), F.data.startswith("arr_thresh:"))
        dp.callback_query.register(
            array_set_threshold_callback(unraid_config, render_thresholds), F.data.startswith("arr_set:"),
        )


def ups_thresholds_available(ups_monitor: "UpsMonitor | None", nut_config: "NutConfig | None") -> bool:
    """Whether the UPS threshold pickers are registered: only with a UPS to watch."""
    return ups_monitor is not None and nut_config is not None


def _register_memory_commands(
    dp: Dispatcher,
    memory_monitor: "MemoryMonitor | None",
    protected_containers: list[str] | None,
    memory_config: "MemoryConfig | None" = None,
    state: ContainerStateManager | None = None,
) -> None:
    """Register memory management commands and kill/restart button callbacks.

    The kill/restart callbacks are registered whenever a MemoryMonitor object
    exists, not only when the pressure loop is running: Unraid memory alerts
    render Stop buttons independently of ``memory_management.enabled``, and an
    unregistered prefix leaves the button spinning forever.
    """
    memory_enabled = bool(memory_config is not None and getattr(memory_config, "enabled", False))
    # /cancel-kill only has meaning when the pressure loop can schedule a kill.
    # The underscore spelling (the one /help and the "/" menu show) is
    # registered only then, so neither offers a command that cannot act; the
    # old spelling still says why it does nothing.
    names = ("cancel_kill", "cancel-kill") if memory_enabled else ("cancel-kill",)
    dp.message.register(
        cancel_kill_command(memory_monitor if memory_enabled else None), Command(*names),
    )
    if memory_monitor is not None:
        dp.callback_query.register(
            mem_kill_callback(memory_monitor, protected_containers=protected_containers, state=state),
            F.data.startswith("mem_kill:"),
        )
        dp.callback_query.register(mem_cancel_kill_callback(memory_monitor), F.data.startswith("mem_cancel_kill"))
        # "mem_restart_yes:"/"mem_restart_no:" don't match startswith("mem_restart:")
        # (underscore vs colon after the prefix), so the three handlers are disjoint.
        if memory_config is not None:
            dp.callback_query.register(
                mem_restart_callback(memory_monitor, memory_config, protected_containers),
                F.data.startswith("mem_restart:"),
            )
        dp.callback_query.register(mem_restart_yes_callback(memory_monitor), F.data.startswith("mem_restart_yes:"))
        dp.callback_query.register(mem_restart_no_callback(memory_monitor), F.data.startswith("mem_restart_no:"))


def _register_manage_commands(
    dp: Dispatcher,
    state: ContainerStateManager,
    ignore_manager: "IgnoreManager",
    mute_manager: "MuteManager",
    resource_monitor: "ResourceMonitor | None",
    unraid_system_monitor: "UnraidSystemMonitor | None",
    server_mute_manager: "ServerMuteManager | None",
    array_mute_manager: "ServerMuteManager | None",
    image_update_monitor: "ImageUpdateMonitor | None" = None,
    image_updates_config: "ImageUpdatesConfig | None" = None,
    auto_heal_config: "AutoHealConfig | None" = None,
    memory_config: "MemoryConfig | None" = None,
    protected_containers: list[str] | None = None,
    restart_cb: Callable[[], Awaitable[None]] | None = None,
    unraid_config: "UnraidConfig | None" = None,
    nut_config: "NutConfig | None" = None,
    ups_monitor: "UpsMonitor | None" = None,
    array_monitor: "ArrayMonitor | None" = None,
    log_watch: "LogWatchControl | None" = None,
    render_thresholds: "Callable[[], tuple[str, Any]] | None" = None,
    status_drill_down: bool = False,
) -> None:
    """Register /manage dashboard command and all its sub-callbacks.

    *render_thresholds* is the Thresholds panel, None when no threshold
    picker is registered (the dashboard then shows no Thresholds button).
    """
    show_thresholds = render_thresholds is not None
    dp.message.register(manage_command(unraid_system_monitor, show_thresholds), Command("manage"))
    dp.callback_query.register(
        manage_back_callback(unraid_system_monitor, show_thresholds), F.data == "manage:back",
    )
    dp.callback_query.register(manage_status_callback(state, status_drill_down), F.data == "manage:status")
    if render_thresholds is not None:
        dp.callback_query.register(manage_thresholds_callback(render_thresholds), F.data == "manage:thresholds")
    dp.callback_query.register(manage_resources_callback(resource_monitor), F.data == "manage:resources")
    dp.callback_query.register(manage_server_callback(unraid_system_monitor), F.data == "manage:server")
    dp.callback_query.register(manage_disks_callback(unraid_system_monitor), F.data == "manage:disks")
    dp.callback_query.register(manage_ignores_callback(ignore_manager), F.data == "manage:ignores")
    dp.callback_query.register(manage_ignores_container_callback(ignore_manager), F.data.startswith("manage:ignores:"))
    dp.callback_query.register(
        manage_mutes_callback(mute_manager, server_mute_manager, array_mute_manager), F.data == "manage:mutes",
    )
    dp.callback_query.register(manage_delete_ignore_callback(ignore_manager), F.data.startswith("mdi:"))
    dp.callback_query.register(
        manage_delete_mute_callback(
            mute_manager, server_mute_manager, array_mute_manager, array_monitor, ups_monitor,
            unraid_system_monitor,
        ),
        F.data.startswith("mdm:"),
    )

    # Features panel: image updates / auto-heal / memory restart list
    heal_selection = ContainerSelectionState()
    memres_selection = ContainerSelectionState()
    dp.callback_query.register(
        manage_features_callback(
            image_update_monitor, auto_heal_config, memory_config, unraid_config,
            nut_config, ups_monitor, log_watch,
        ),
        F.data == "manage:features",
    )
    dp.callback_query.register(
        feat_image_toggle_callback(image_updates_config, restart_cb), F.data.startswith("feat:img:"),
    )
    dp.callback_query.register(
        feat_ups_toggle_callback(nut_config, restart_cb), F.data.startswith("feat:ups:"),
    )
    dp.callback_query.register(
        feat_notifications_callback(
            unraid_config, image_update_monitor, auto_heal_config, memory_config, restart_cb,
            nut_config, ups_monitor, log_watch,
        ),
        F.data.startswith("feat:notif:"),
    )
    dp.callback_query.register(
        feat_heal_open_callback(state, auto_heal_config, heal_selection, protected_containers),
        F.data == "feat:heal",
    )
    dp.callback_query.register(
        feat_heal_toggle_callback(state, heal_selection, protected_containers, auto_heal_config),
        F.data.startswith("fh_tog:"),
    )
    dp.callback_query.register(
        feat_heal_save_callback(
            auto_heal_config, heal_selection, image_update_monitor, memory_config,
            unraid_config, nut_config, ups_monitor, log_watch,
        ),
        F.data == "fh_save",
    )
    dp.callback_query.register(
        feat_memres_open_callback(state, memory_config, memres_selection, protected_containers),
        F.data == "feat:memres",
    )
    dp.callback_query.register(
        feat_memres_toggle_callback(state, memres_selection, protected_containers, memory_config),
        F.data.startswith("mr_tog:"),
    )
    dp.callback_query.register(
        feat_memres_save_callback(
            memory_config, memres_selection, image_update_monitor, auto_heal_config,
            unraid_config, nut_config, ups_monitor, log_watch,
        ),
        F.data == "mr_save",
    )
    # The Features panel shows its log-watching button only with a control,
    # so these are registered under exactly that condition.
    if log_watch is not None:
        logs_selection = ContainerSelectionState()
        dp.callback_query.register(
            feat_logs_open_callback(state, log_watch, logs_selection), F.data == "feat:logs",
        )
        dp.callback_query.register(
            feat_logs_toggle_callback(state, log_watch, logs_selection), F.data.startswith("lw_tog:"),
        )
        dp.callback_query.register(
            feat_logs_save_callback(
                log_watch, logs_selection, image_update_monitor, auto_heal_config,
                memory_config, unraid_config, nut_config, ups_monitor,
            ),
            F.data == "lw_save",
        )


def register_commands(
    dp: Dispatcher,
    state: ContainerStateManager,
    docker_client: DockerClientLike | None = None,
    protected_containers: list[str] | None = None,
    registry: "ProviderRegistry | None" = None,
    resource_monitor: "ResourceMonitor | None" = None,
    resource_config: "ResourceConfig | None" = None,
    ignore_manager: "IgnoreManager | None" = None,
    recent_errors_buffer: "RecentErrorsBuffer | None" = None,
    mute_manager: "MuteManager | None" = None,
    unraid_system_monitor: "UnraidSystemMonitor | None" = None,
    server_mute_manager: "ServerMuteManager | None" = None,
    array_mute_manager: "ServerMuteManager | None" = None,
    array_monitor: "ArrayMonitor | None" = None,
    unraid_config: "UnraidConfig | None" = None,
    memory_monitor: "MemoryMonitor | None" = None,
    memory_config: "MemoryConfig | None" = None,
    pattern_analyzer: "PatternAnalyzer | None" = None,
    nl_processor: "NLProcessor | None" = None,
    ai_config: "AIConfig | None" = None,
    bot_config: "BotConfig | None" = None,
    image_update_monitor: "ImageUpdateMonitor | None" = None,
    image_updates_config: "ImageUpdatesConfig | None" = None,
    auto_heal_config: "AutoHealConfig | None" = None,
    nut_config: "NutConfig | None" = None,
    ups_monitor: "UpsMonitor | None" = None,
    restart_cb: Callable[[], Awaitable[None]] | None = None,
    log_watch: "LogWatchControl | None" = None,
    new_container_prompter: "NewContainerPrompter | None" = None,
    heal_offer: "HealOffer | None" = None,
    cpu_cores: int | None = None,
) -> tuple[ContainerController | None, DiagnosticService | None]:
    """Register all command handlers.

    Returns tuple of (ContainerController, DiagnosticService) if docker_client provided.
    """
    # /help reads the dispatcher when asked, so it lists only what is registered
    # by then, /health (registered later in start_monitoring) included.
    dp.message.register(help_command(dp), Command("help"))
    # resolved_model() only reads the route; get_provider() would build a
    # provider client just to answer whether one exists.
    has_ai = (lambda: registry.resolved_model() is not None) if registry is not None else None
    dp.callback_query.register(
        help_section_callback(dp, has_ai), F.data.startswith("help:") & (F.data != "help:back"),
    )
    dp.callback_query.register(help_back_callback(dp), F.data == "help:back")
    # The details view's Logs/Diagnose/Restart buttons need Docker's handlers,
    # so /status offers its per-container buttons under the same condition.
    status_drill_down = bool(docker_client)
    dp.message.register(status_command(state, resource_monitor, drill_down=status_drill_down), Command("status"))
    if status_drill_down:
        dp.callback_query.register(
            status_detail_callback(state, resource_monitor), F.data.startswith(STATUS_DETAIL_PREFIX),
        )

    if docker_client:
        _log_max_lines = bot_config.log_max_lines if bot_config else LOG_MAX_LINES
        _log_max_chars = bot_config.log_max_chars if bot_config else LOG_MAX_CHARS
        _diagnose_max_lines = bot_config.diagnose_max_lines if bot_config else DIAGNOSE_MAX_LINES

        dp.message.register(
            logs_command(state, docker_client, max_lines=_log_max_lines, max_chars=_log_max_chars), Command("logs"),
        )

        controller = ContainerController(docker_client, protected_containers or [])
        dp.message.register(restart_command(state, controller), Command("restart"))
        dp.message.register(stop_command(state, controller), Command("stop"))
        dp.message.register(start_command(state, controller), Command("start"))
        dp.message.register(pull_command(state, controller), Command("pull"))
        claims = PromptClaims()
        dp.callback_query.register(
            create_ctrl_confirm_callback(state, controller, claims), F.data.startswith("ctrl_confirm:"),
        )
        dp.callback_query.register(create_ctrl_cancel_callback(claims), F.data == "ctrl_cancel")

        diagnostic_service = DiagnosticService(
            docker_client,
            registry=registry,
            feature="diagnostic",
            brief_max_tokens=ai_config.diagnostic_brief_max_tokens if ai_config else DIAGNOSTIC_BRIEF_MAX_TOKENS,
            detail_max_tokens=ai_config.diagnostic_detail_max_tokens if ai_config else DIAGNOSTIC_DETAIL_MAX_TOKENS,
            context_expiry_seconds=ai_config.diagnostic_context_expiry_seconds if ai_config else DIAGNOSTIC_CONTEXT_EXPIRY_SECONDS,
        )
        dp.message.register(diagnose_command(state, diagnostic_service, max_lines=_diagnose_max_lines), Command("diagnose"))
        dp.callback_query.register(diag_details_callback(diagnostic_service), F.data.startswith("diag_details:"))

        if resource_monitor is not None:
            dp.message.register(resources_command(resource_monitor, state), Command("resources"))

        if ignore_manager is not None and recent_errors_buffer is not None:
            _register_ignore_commands(dp, ignore_manager, recent_errors_buffer, pattern_analyzer, state)

        # Alert action button callbacks
        dp.callback_query.register(restart_callback(state, controller), F.data.startswith("restart:"))
        # Start buttons on the "did not come back" alert: ask, then ctrl_confirm:.
        from src.bot.offline_report import START_PREFIX, start_ask_callback
        dp.callback_query.register(start_ask_callback(state, controller), F.data.startswith(START_PREFIX))
        dp.callback_query.register(pull_callback(state, controller), F.data.startswith("pull:"))
        dp.callback_query.register(
            logs_callback(state, docker_client, max_lines=_log_max_lines, max_chars=_log_max_chars),
            F.data.startswith("logs:"),
        )
        dp.callback_query.register(diagnose_callback(state, diagnostic_service), F.data.startswith("diagnose:"))
        # /manage needs both managers. The Unmute button on a mute
        # confirmation has its own handler (mdu:), registered with the
        # container mute store, so confirmations offer it under that condition.
        manage_registered = ignore_manager is not None and mute_manager is not None
        unmute_registered = mute_manager is not None
        if mute_manager is not None:
            dp.callback_query.register(
                mute_callback(state, mute_manager, offer_unmute=unmute_registered), F.data.startswith("mute:"),
            )
            dp.callback_query.register(
                confirmation_unmute_callback(
                    mute_manager, server_mute_manager, array_mute_manager,
                    array_monitor, ups_monitor, unraid_system_monitor,
                ),
                F.data.startswith(UNMUTE_PREFIX),
            )
        # "Auto-heal this" on unhealthy alerts. Startup gives the alert manager
        # this same offer only when Docker is wired, as it is in this block.
        if heal_offer is not None:
            from src.bot.alert_actions import heal_add_callback, heal_no_callback, heal_yes_callback
            from src.constants import HEAL_ADD_PREFIX, HEAL_NO_CALLBACK, HEAL_YES_PREFIX
            dp.callback_query.register(
                heal_add_callback(state, heal_offer), F.data.startswith(HEAL_ADD_PREFIX),
            )
            dp.callback_query.register(
                heal_yes_callback(state, heal_offer), F.data.startswith(HEAL_YES_PREFIX),
            )
            dp.callback_query.register(heal_no_callback(), F.data == HEAL_NO_CALLBACK)
        # The prompter is built whenever log watching is, prompting or not,
        # so a prompt left in the chat from an earlier run still answers.
        if new_container_prompter is not None:
            dp.callback_query.register(
                log_watch_add_callback(new_container_prompter, state), F.data.startswith("lw_add:"),
            )
            dp.callback_query.register(
                log_watch_skip_callback(new_container_prompter, state), F.data.startswith("lw_skip:"),
            )

        if resource_config is not None:
            if cpu_cores is None:
                cpu_cores = host_cpu_cores(docker_client)
            dp.callback_query.register(raise_limit_callback(resource_config, cpu_cores, state), F.data.startswith("res_limit:"))
            dp.callback_query.register(set_limit_callback(resource_config, state), F.data.startswith("res_set:"))

        if mute_manager is not None:
            dp.message.register(mute_command(state, mute_manager), Command("mute"))
            dp.message.register(mutes_command(mute_manager, server_mute_manager, array_mute_manager), Command("mutes"))
            dp.message.register(unmute_command(state, mute_manager), Command("unmute"))

        # The Thresholds panel shows a group only where its pickers are
        # registered, the same conditions _register_unraid_commands uses.
        server_thresholds = server_mute_manager is not None and unraid_config is not None
        array_thresholds = array_mute_manager is not None and unraid_config is not None
        ups_thresholds = ups_thresholds_available(ups_monitor, nut_config)
        # With memory management on, the system monitor never checks memory
        # (MemoryMonitor owns it), so a Memory threshold there would do nothing.
        memory_alerts = not (memory_config is not None and memory_config.enabled)
        render_thresholds: Callable[[], tuple[str, Any]] | None = None
        if manage_registered and (server_thresholds or array_thresholds or ups_thresholds):
            def render_thresholds() -> tuple[str, Any]:
                # Read per render: NUT is on by default and dormant where no
                # server answers, so the UPS rows wait for one that has.
                ups_seen = ups_thresholds and ups_monitor is not None and ups_monitor.has_answered
                return build_thresholds_view(
                    unraid_config, nut_config,
                    server=server_thresholds, array=array_thresholds, ups=ups_seen,
                    memory_alerts=memory_alerts,
                )

        _register_unraid_commands(
            dp, unraid_system_monitor, server_mute_manager, array_mute_manager,
            array_monitor, unraid_config, ups_monitor, nut_config,
            offer_unmute=unmute_registered, render_thresholds=render_thresholds,
        )
        _register_memory_commands(dp, memory_monitor, protected_containers, memory_config, state)

        if ignore_manager is not None and mute_manager is not None:
            _register_manage_commands(
                dp, state, ignore_manager, mute_manager,
                resource_monitor, unraid_system_monitor, server_mute_manager, array_mute_manager,
                image_update_monitor=image_update_monitor,
                image_updates_config=image_updates_config,
                auto_heal_config=auto_heal_config,
                memory_config=memory_config,
                protected_containers=protected_containers,
                restart_cb=restart_cb,
                unraid_config=unraid_config,
                nut_config=nut_config,
                ups_monitor=ups_monitor,
                array_monitor=array_monitor,
                log_watch=log_watch,
                render_thresholds=render_thresholds,
                status_drill_down=status_drill_down,
            )

        if registry is not None:
            from src.bot.model_command import (
                model_command as _model_command, model_provider_callback, model_select_callback, model_back_callback,
            )
            dp.message.register(_model_command(registry), Command("model"))
            dp.callback_query.register(
                model_provider_callback(registry),
                F.data.startswith("model:") & ~F.data.startswith("model_select:") & (F.data != "model:back"),
            )
            dp.callback_query.register(model_back_callback(registry), F.data == "model:back")
            dp.callback_query.register(model_select_callback(registry), F.data.startswith("model_select:"))

        # NL handler must be last — catches all non-command text
        if nl_processor is not None and controller is not None:
            from src.bot.nl_handler import NLFilter, create_nl_handler, create_nl_confirm_callback, create_nl_cancel_callback
            dp.callback_query.register(create_nl_confirm_callback(nl_processor, controller), F.data.startswith("nl_confirm:"))
            dp.callback_query.register(create_nl_cancel_callback(nl_processor), F.data.startswith("nl_cancel"))
            dp.message.register(create_nl_handler(nl_processor), NLFilter())
        else:
            _register_no_chat_handler(dp, chat_configured=nl_processor is not None, show_manage=manage_registered)

        # Must be last: an unfiltered handler claims every callback not matched above.
        dp.callback_query.register(unhandled_callback)

        return controller, diagnostic_service

    _register_no_chat_handler(dp, chat_configured=nl_processor is not None, show_manage=False)
    dp.callback_query.register(unhandled_callback)
    return None, None


def _register_no_chat_handler(dp: Dispatcher, chat_configured: bool, show_manage: bool) -> None:
    """Answer plain text when no NL handler is registered to take it.

    Registered where the NL handler would be: after every command, before
    unknown_command. The two claim the same text, so only one is registered.
    """
    from src.bot.nl_handler import NLFilter, create_no_chat_handler
    dp.message.register(
        create_no_chat_handler(chat_configured=chat_configured, show_manage=show_manage), NLFilter(),
    )


# ---------------------------------------------------------------------------
# Setup wizard registration
# ---------------------------------------------------------------------------

def register_setup_wizard(
    dp: Dispatcher,
    wizard: "SetupWizard",
    on_complete: Callable[[], Awaitable[None]] | None = None,
    register_start: bool = True,
) -> None:
    """Register setup wizard handlers on the dispatcher.

    This adds the setup mode middleware (blocks non-wizard commands during
    setup) and registers all wizard-related message/callback handlers.

    Args:
        register_start: If True (first run), also register /start to trigger
            the wizard, and answer /help and any other command with how to
            finish setup. Set to False on normal runs to avoid conflicting
            with the container /start and /help registered by register_commands.
    """
    from src.bot.setup_wizard import (
        SetupModeMiddleware,
        WizardState,
        create_setup_help_handler,
        create_start_handler,
        create_cancel_handler,
        create_host_handler,
        create_confirm_callback,
        create_toggle_callback,
        create_adjust_callback,
        create_adjust_done_callback,
        create_relay_callback,
        create_skip_unraid_callback,
    )

    # Middleware blocks non-wizard commands while setup is active
    dp.message.middleware(SetupModeMiddleware(wizard))

    # /start triggers the wizard only on first run; /setup always available
    if register_start:
        dp.message.register(create_start_handler(wizard), Command("start"))
    dp.message.register(create_start_handler(wizard), Command("setup"))
    dp.message.register(create_cancel_handler(wizard), Command("cancel"))

    # Custom filter: only match text messages when wizard is awaiting host
    class AwaitingHostFilter(Filter):
        async def __call__(self, message: Message) -> bool:
            user_id = message.from_user.id if message.from_user else 0
            return wizard.get_state(user_id) == WizardState.AWAITING_HOST

    dp.message.register(create_host_handler(wizard), AwaitingHostFilter())

    # Callback queries for wizard buttons
    dp.callback_query.register(
        create_confirm_callback(wizard, on_complete=on_complete),
        F.data == "setup:confirm",
    )
    dp.callback_query.register(
        create_adjust_callback(wizard),
        F.data.startswith("setup:adjust:"),
    )
    dp.callback_query.register(
        create_toggle_callback(wizard),
        F.data.startswith("setup:toggle:"),
    )
    dp.callback_query.register(
        create_adjust_done_callback(wizard),
        F.data == "setup:adjust_done",
    )
    dp.callback_query.register(
        create_relay_callback(wizard),
        F.data.startswith("setup:relay:"),
    )

    dp.callback_query.register(
        create_skip_unraid_callback(wizard), F.data == "setup:skip_unraid",
    )

    if register_start:
        # First run registers nothing but the wizard, so without these /help
        # (which the wizard's own replies recommend) and every other command
        # got silence. The catch-all must be the last message registration.
        setup_help = create_setup_help_handler(wizard)
        dp.message.register(setup_help, Command("help"))
        dp.message.register(setup_help, F.text.startswith("/"))
