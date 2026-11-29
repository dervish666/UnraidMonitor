from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable

from aiogram import Bot

from src.alerts.manager import AlertManager, ChatIdStore
from src.constants import (
    ALERT_QUEUE_MAX, ALERT_SEND_DELAY, DEFAULT_COOLDOWN_SECONDS, ERROR_DISPLAY_MAX_CHARS,
)


logger = logging.getLogger(__name__)


class AlertManagerProxy:
    """Proxy that gets chat_id dynamically from ChatIdStore.

    Queues alerts if no chat ID is available yet, delivering them
    when the first /start command provides the chat ID.
    Includes a simple send lock to prevent Telegram rate limit abuse
    during alert storms.
    """

    MAX_QUEUED = ALERT_QUEUE_MAX
    _SEND_DELAY = ALERT_SEND_DELAY

    def __init__(
        self,
        bot: Bot,
        chat_id_store: ChatIdStore,
        error_display_max_chars: int = ERROR_DISPLAY_MAX_CHARS,
        cooldown_seconds: int = DEFAULT_COOLDOWN_SECONDS,
    ) -> None:
        self.bot = bot
        self.chat_id_store = chat_id_store
        self.error_display_max_chars = error_display_max_chars
        # log_watching.cooldown_seconds: the window a log alert's "Found N
        # errors in the last ..." counts over. Never forwarded before, so
        # every alert said 15m whatever the setting.
        self.cooldown_seconds = cooldown_seconds
        self._queued_alerts: list[tuple[str, dict[str, Any]]] = []
        # Queued alerts that failed every chat on their first flush get one
        # more attempt on the next flush before being dropped.
        self._retry_alerts: list[tuple[str, dict[str, Any]]] = []
        self._managers: dict[int, AlertManager] = {}
        self._send_lock = asyncio.Lock()
        # Set by startup where the heal_add: handler is registered.
        self.heal_offer: Callable[[str], bool] | None = None

    @property
    def queued_count(self) -> int:
        return len(self._queued_alerts) + len(self._retry_alerts)

    def _get_manager(self, chat_id: int) -> AlertManager:
        """Get or create a cached AlertManager for the given chat_id."""
        if chat_id not in self._managers:
            self._managers[chat_id] = AlertManager(
                self.bot, chat_id,
                error_display_max_chars=self.error_display_max_chars,
                cooldown_seconds=self.cooldown_seconds,
            )
        manager = self._managers[chat_id]
        # Read on every send: startup sets it after the first manager may exist.
        manager.heal_offer = self.heal_offer
        return manager

    async def _send_alert(self, method_name: str, **kwargs: Any) -> bool:
        """Generic alert sender that delegates to AlertManager.

        Sends to all known chat IDs. Uses a lock to serialize sends
        and a small delay between them, preventing Telegram rate limit
        abuse during alert storms.

        Returns True when at least one chat received the alert, or when it was
        accepted into the pre-/start queue. Callers commit dedup state on True.
        """
        chat_ids = self.chat_id_store.get_all_chat_ids()
        if not chat_ids:
            entry = (method_name, kwargs)
            if self._queued_alerts and self._queued_alerts[-1] == entry:
                logger.info(f"Skipping duplicate queued {method_name.replace('_', ' ')}")
                return True
            if len(self._queued_alerts) < self.MAX_QUEUED:
                self._queued_alerts.append(entry)
                logger.info(f"Queued {method_name.replace('_', ' ')} (no chat ID yet, {len(self._queued_alerts)} queued)")
                return True
            logger.warning(f"Alert queue full, dropping {method_name.replace('_', ' ')}")
            return False

        async with self._send_lock:
            # Flush any queued alerts first
            if self._queued_alerts or self._retry_alerts:
                await self._flush_queue(chat_ids)
            delivered = await self._deliver_to_all(chat_ids, method_name, kwargs)
            await asyncio.sleep(self._SEND_DELAY)
        return delivered

    async def _deliver_to_all(
        self, chat_ids: set[int], method_name: str, kwargs: dict[str, Any]
    ) -> bool:
        """Send to every chat; True if any accepted it."""
        delivered = False
        for chat_id in chat_ids:
            try:
                manager = self._get_manager(chat_id)
                if await getattr(manager, method_name)(**kwargs):
                    delivered = True
            except Exception as e:
                logger.error(f"Failed to send alert to {chat_id}: {e}")
        return delivered

    async def _flush_queue(self, chat_ids: set[int]) -> None:
        """Deliver all queued alerts to all chat IDs.

        An alert counts as delivered once any chat receives it. Alerts that
        fail every chat (e.g. Telegram still flaky right after /start) are
        kept for one retry on the next flush, then dropped.
        """
        retrying = self._retry_alerts
        fresh = self._queued_alerts
        self._retry_alerts = []
        self._queued_alerts = []
        logger.info(f"Flushing {len(retrying) + len(fresh)} queued alerts to {len(chat_ids)} users")
        for entry, is_retry in [(e, True) for e in retrying] + [(e, False) for e in fresh]:
            method_name, kwargs = entry
            if not await self._deliver_to_all(chat_ids, method_name, kwargs):
                if is_retry:
                    logger.warning(f"Dropping queued {method_name.replace('_', ' ')} after failed retry")
                else:
                    self._retry_alerts.append(entry)

    async def send_crash_alert(
        self,
        container_name: str,
        exit_code: int,
        image: str,
        uptime_seconds: int | None = None,
        restart_loop_count: int | None = None,
        oom_killed: bool = False,
    ) -> bool:
        return await self._send_alert(
            "send_crash_alert",
            container_name=container_name,
            exit_code=exit_code,
            image=image,
            uptime_seconds=uptime_seconds,
            restart_loop_count=restart_loop_count,
            oom_killed=oom_killed,
        )

    async def send_log_error_alert(
        self,
        container_name: str,
        error_line: str,
        suppressed_count: int = 0,
    ) -> bool:
        return await self._send_alert(
            "send_log_error_alert",
            container_name=container_name,
            error_line=error_line,
            suppressed_count=suppressed_count,
        )

    async def send_resource_alert(
        self,
        container_name: str,
        metric: str,
        current_value: float,
        threshold: int,
        duration_seconds: int,
        memory_bytes: int,
        memory_limit: int,
        memory_percent: float,
        cpu_percent: float,
        reminder: bool = False,
    ) -> bool:
        return await self._send_alert(
            "send_resource_alert",
            container_name=container_name,
            metric=metric,
            current_value=current_value,
            threshold=threshold,
            duration_seconds=duration_seconds,
            memory_bytes=memory_bytes,
            memory_limit=memory_limit,
            memory_percent=memory_percent,
            cpu_percent=cpu_percent,
            reminder=reminder,
        )

    async def send_resource_recovery(
        self, container_name: str, metric: str, current_value: float, threshold: int,
    ) -> bool:
        return await self._send_alert(
            "send_resource_recovery", container_name=container_name, metric=metric,
            current_value=current_value, threshold=threshold,
        )

    async def send_recovery_alert(self, container_name: str) -> bool:
        return await self._send_alert("send_recovery_alert", container_name=container_name)

    async def send_health_alert(self, container_name: str, health_status: str) -> bool:
        return await self._send_alert(
            "send_health_alert",
            container_name=container_name,
            health_status=health_status,
        )

    async def send_autoheal_alert(
        self, container_name: str, attempt: int, max_attempts: int, gave_up: bool, failed: bool = False
    ) -> bool:
        return await self._send_alert("send_autoheal_alert", container_name=container_name,
                               attempt=attempt, max_attempts=max_attempts, gave_up=gave_up, failed=failed)

    async def send_update_alert(self, updates: list[tuple[str, str]]) -> bool:
        return await self._send_alert("send_update_alert", updates=updates)
