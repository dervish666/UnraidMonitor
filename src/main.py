import asyncio
import logging
import signal
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Awaitable, Callable, cast

import docker
from aiogram import Dispatcher

from src.config import AppConfig, Settings, describe_settings_error, unknown_env_file_keys
from src.constants import (
    DEFAULT_HAIKU_MODEL, LLM_REQUEST_TIMEOUT_SECONDS, SHUTDOWN_WAIT_FOR_PULL_SECONDS,
)
from src.alerts.manager import ChatIdStore
from src.bot.health_command import BOT_VERSION
from src.bot.telegram_bot import create_bot, create_dispatcher, register_setup_wizard
from src.bot.setup_wizard import SetupWizard
from src.background import _BackgroundTasks
from src.restart import restart_after_monitors_died, restart_bot
from src.startup import start_monitoring
from src.utils.heartbeat import OffHostPing, heartbeat_loop
from src.utils.last_alive import LastAlive
from src.utils.restart_guard import wait_until_safe

if TYPE_CHECKING:
    from src.services.llm.provider import LLMProvider


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)


def build_wizard_provider(settings: Settings, data_dir: str = "data") -> "LLMProvider | None":
    """The provider the setup wizard classifies containers with, or None.

    Built through ProviderRegistry so the family name "haiku" resolves to a
    real model id. The wizard used to hand "haiku" itself to AnthropicProvider;
    the Messages API refused it on every run and classification quietly fell
    back to name patterns. The registry also brings OpenAI-only setups in, and
    honours a model the user already picked with /model.
    """
    from src.services.llm.registry import ProviderRegistry

    anthropic_client = None
    openai_client = None
    if settings.anthropic_api_key:
        import anthropic

        anthropic_client = anthropic.AsyncAnthropic(
            api_key=settings.anthropic_api_key, timeout=LLM_REQUEST_TIMEOUT_SECONDS,
        )
    if settings.openai_api_key:
        import openai

        openai_client = openai.AsyncOpenAI(
            api_key=settings.openai_api_key, timeout=LLM_REQUEST_TIMEOUT_SECONDS,
        )
    if anthropic_client is None and openai_client is None:
        return None
    registry = ProviderRegistry(
        anthropic_client=anthropic_client,
        openai_client=openai_client,
        default_model=DEFAULT_HAIKU_MODEL,
        data_dir=data_dir,
    )
    # Classification is the same kind of cheap one-shot job as pattern analysis.
    return registry.get_provider("pattern_analyzer")


_shutting_down = False
# Strong refs to signal-handler tasks; the loop only keeps weak ones.
_shutdown_tasks: set[asyncio.Task[None]] = set()

async def _graceful_shutdown(dp: Dispatcher) -> None:
    """Signal handler: stop polling so the finally block runs."""
    global _shutting_down
    if _shutting_down:
        return
    _shutting_down = True
    logger.info("Received shutdown signal, stopping...")
    await dp.stop_polling()


async def main() -> None:
    try:
        settings = Settings()  # type: ignore[call-arg]
    except Exception as e:
        logger.error(f"Failed to load settings from environment: {describe_settings_error(e)}")
        sys.exit(1)
    for key in unknown_env_file_keys():
        logger.warning(f"Unknown key {key} in config/.env is ignored (typo?)")

    # The same path AppConfig reads, so CONFIG_PATH set in config/.env counts.
    config_path = settings.config_path
    first_run = not Path(config_path).exists()

    bot = create_bot(settings.telegram_bot_token)
    allowed_users = cast(list[int], settings.telegram_allowed_users)
    chat_id_store = ChatIdStore(json_path="data/chat_ids.json", allowed_users=allowed_users)
    dp = create_dispatcher(allowed_users, chat_id_store=chat_id_store)

    bg = _BackgroundTasks()
    # Read the previous run's record before the first beat replaces it.
    last_alive = LastAlive(version=BOT_VERSION)
    # Read on every beat, so the off-host ping can join once config is loaded.
    beat_hooks: list[Callable[[], Awaitable[object]]] = [last_alive.beat]
    # Liveness heartbeat for the Docker HEALTHCHECK — runs in wizard mode too,
    # so a container mid-setup doesn't report unhealthy.
    bg.add_task(
        asyncio.create_task(
            heartbeat_loop(
                alive=bg.any_monitor_alive,
                on_dead=lambda: restart_after_monitors_died(bot, chat_id_store),
                on_beat=beat_hooks,
            ),
            name="heartbeat",
        ),
        monitor=False,
    )

    wizard_provider = build_wizard_provider(settings)

    if first_run:
        logger.info("No config.yaml found -- starting setup wizard")
        # No monitoring run to report on; the record just starts here.
        last_alive.arm()

        # Built on each scan: a Docker that is down now may answer by the
        # time the user runs the wizard, and the wizard says so if not.
        wizard = SetupWizard(
            config_path=config_path,
            docker_client=None,
            anthropic_client=wizard_provider,
            unraid_api_key=settings.unraid_api_key,
            docker_factory=lambda: docker.DockerClient(base_url="unix:///var/run/docker.sock"),
        )

        async def on_wizard_complete() -> None:
            """Called when the wizard saves config.yaml for the first time."""
            logger.info("Setup wizard complete -- restarting to apply config")
            await restart_bot(
                bot, chat_id_store,
                notice="✅ Setup complete! Restarting to apply configuration...",
            )

        register_setup_wizard(dp, wizard, on_complete=on_wizard_complete)

        logger.info("Starting Telegram bot (setup wizard mode)...")
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, lambda: _shutdown_tasks.add(asyncio.create_task(_graceful_shutdown(dp))))
        try:
            await dp.start_polling(bot)
        finally:
            last_alive.write_on_exit()
            await bg.shutdown()
            await bot.session.close()
    else:
        try:
            config = AppConfig(settings)
        except Exception as e:
            logger.error(f"Failed to load configuration: {e}")
            sys.exit(1)

        heartbeat_ping: OffHostPing | None = None
        if config.bot.heartbeat_url:
            heartbeat_ping = OffHostPing(config.bot.heartbeat_url)
            beat_hooks.append(heartbeat_ping.ping)
            logger.info(f"Off-host heartbeat on: {heartbeat_ping.target}")

        # /setup is registered even when Docker is down at boot: the client is
        # built on each scan, and a scan that fails is refused, not saved.
        socket_path = config.docker.socket_path
        wizard = SetupWizard(
            config_path=config_path,
            docker_client=None,
            anthropic_client=wizard_provider,
            unraid_api_key=settings.unraid_api_key,
            docker_factory=lambda: docker.DockerClient(base_url=socket_path),
        )

        async def on_rerun_complete() -> None:
            """Called when a /setup re-run saves updated config."""
            logger.info("Setup wizard re-run complete -- restarting to apply config")
            await restart_bot(
                bot, chat_id_store,
                notice="✅ Configuration updated! Restarting to apply changes...",
            )

        register_setup_wizard(dp, wizard, on_complete=on_rerun_complete, register_start=False)

        async def _start_monitors_safe() -> None:
            try:
                await start_monitoring(
                    config, settings, bot, dp, chat_id_store, bg,
                    last_alive=last_alive, heartbeat_ping=heartbeat_ping,
                )
            except Exception as e:
                logger.error(f"Monitor startup failed: {e} -- bot still running, use /setup to reconfigure")
                for cid in chat_id_store.get_all_chat_ids():
                    try:
                        await bot.send_message(cid, f"⚠️ Monitor startup failed: {e}\nBot is still responsive.")
                    except Exception as notify_error:
                        logger.warning(f"Could not tell chat {cid} that monitor startup failed: {notify_error}")

        bg.add_task(asyncio.create_task(_start_monitors_safe(), name="startup"), monitor=False)

        logger.info("Starting Telegram bot...")
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, lambda: _shutdown_tasks.add(asyncio.create_task(_graceful_shutdown(dp))))
        try:
            await dp.start_polling(bot)
        finally:
            last_alive.write_on_exit()
            # Docker kills the container 10s after asking it to stop.
            await wait_until_safe(SHUTDOWN_WAIT_FOR_PULL_SECONDS)
            await bg.shutdown()
            await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
