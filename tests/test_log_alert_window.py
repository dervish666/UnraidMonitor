"""A log alert's "Found N errors in the last ..." uses log_watching.cooldown_seconds.

AlertManagerProxy never forwarded the setting to AlertManager, so the alert
said 15m whatever the user configured.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock


async def test_log_alert_window_follows_configured_cooldown(tmp_path, monkeypatch):
    from src.alerts.manager import ChatIdStore
    from src.startup import _init_alert_infrastructure

    monkeypatch.chdir(tmp_path)  # the helper opens data/*.json relative to cwd
    config = SimpleNamespace(
        log_watching={"cooldown_seconds": 300, "container_ignores": {}},
        bot=SimpleNamespace(error_display_max_chars=200),
    )
    bot = MagicMock()
    bot.send_message = AsyncMock()
    store = ChatIdStore()
    store.set_chat_id(42)

    *_, recent_errors, _mutes, proxy = _init_alert_infrastructure(config, bot, store)
    proxy._SEND_DELAY = 0

    assert await proxy.send_log_error_alert("plex", "ERROR: db locked", suppressed_count=4)

    text = bot.send_message.await_args.kwargs["text"]
    assert "Found 5 errors in the last 5m" in text
    assert "15m" not in text
    # /ignore reads the same window from the buffer
    assert recent_errors.max_age_seconds == 300
