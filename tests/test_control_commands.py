import pytest
from unittest.mock import MagicMock, AsyncMock

from aiogram.types import Message


@pytest.mark.asyncio
async def test_restart_command_shows_confirmation_buttons():
    """Test that /restart shows inline confirmation buttons."""
    from src.bot.control_commands import restart_command
    from src.state import ContainerStateManager
    from src.models import ContainerInfo

    state = ContainerStateManager()
    state.update(ContainerInfo("radarr", "running", None, "linuxserver/radarr", None))

    controller = MagicMock()
    controller.is_protected.return_value = False

    handler = restart_command(state, controller)

    message = MagicMock()
    message.text = "/restart radarr"
    message.from_user.id = 123
    message.answer = AsyncMock()

    await handler(message)

    # Should respond with confirmation message and inline keyboard
    message.answer.assert_called_once()
    call_kwargs = message.answer.call_args
    response = call_kwargs[0][0]
    assert "Restart radarr?" in response

    # Should have inline keyboard with Confirm and Cancel buttons
    reply_markup = call_kwargs[1].get("reply_markup") if len(call_kwargs) > 1 else call_kwargs.kwargs.get("reply_markup")
    assert reply_markup is not None
    buttons = reply_markup.inline_keyboard[0]
    assert any("Confirm" in b.text for b in buttons)
    assert any("Cancel" in b.text for b in buttons)


@pytest.mark.asyncio
async def test_restart_command_rejects_protected():
    """Test that protected containers cannot be restarted."""
    from src.bot.control_commands import restart_command
    from src.state import ContainerStateManager
    from src.models import ContainerInfo

    state = ContainerStateManager()
    state.update(ContainerInfo("mariadb", "running", None, "mariadb:latest", None))

    controller = MagicMock()
    controller.is_protected.return_value = True

    handler = restart_command(state, controller)

    message = MagicMock()
    message.text = "/restart mariadb"
    message.from_user.id = 123
    message.answer = AsyncMock()

    await handler(message)

    response = message.answer.call_args[0][0]
    assert "protected" in response.lower()


@pytest.mark.asyncio
async def test_restart_command_container_not_found():
    """Test error when container not found."""
    from src.bot.control_commands import restart_command
    from src.state import ContainerStateManager

    state = ContainerStateManager()
    controller = MagicMock()

    handler = restart_command(state, controller)

    message = MagicMock()
    message.text = "/restart nonexistent"
    message.from_user.id = 123
    message.answer = AsyncMock()

    await handler(message)

    response = message.answer.call_args[0][0]
    assert "No container found" in response


@pytest.mark.asyncio
async def test_ctrl_confirm_callback_executes_restart():
    """Test that ctrl_confirm callback executes the action."""
    from src.bot.control_commands import create_ctrl_confirm_callback
    from src.state import ContainerStateManager
    from src.models import ContainerInfo

    state = ContainerStateManager()
    state.update(ContainerInfo("radarr", "running", None, "linuxserver/radarr", None))

    controller = MagicMock()
    controller.is_protected.return_value = False
    controller.restart = AsyncMock(return_value="✅ radarr restarted successfully")

    handler = create_ctrl_confirm_callback(state, controller)

    callback = MagicMock()
    callback.data = "ctrl_confirm:restart:radarr"
    callback.from_user.id = 123
    callback.answer = AsyncMock()
    callback.message = MagicMock(spec=Message)
    callback.message.edit_text = AsyncMock()
    callback.message.chat = MagicMock()
    callback.message.chat.id = 12345
    callback.message.bot = MagicMock()
    callback.message.bot.send_chat_action = AsyncMock()

    await handler(callback)

    controller.restart.assert_called_once_with("radarr")
    # Should have edited the message with the result
    assert callback.message.edit_text.call_count >= 1


@pytest.mark.asyncio
async def test_ctrl_confirm_callback_rejects_protected():
    """Test that ctrl_confirm rejects protected containers."""
    from src.bot.control_commands import create_ctrl_confirm_callback
    from src.state import ContainerStateManager

    state = ContainerStateManager()
    controller = MagicMock()
    controller.is_protected.return_value = True

    handler = create_ctrl_confirm_callback(state, controller)

    callback = MagicMock()
    callback.data = "ctrl_confirm:restart:radarr"
    callback.from_user.id = 123
    callback.answer = AsyncMock()

    await handler(callback)

    callback.answer.assert_called_once()
    assert "protected" in callback.answer.call_args[0][0].lower()


@pytest.mark.asyncio
async def test_ctrl_confirm_callback_invalid_action():
    """Test that ctrl_confirm rejects unknown actions."""
    from src.bot.control_commands import create_ctrl_confirm_callback
    from src.state import ContainerStateManager

    state = ContainerStateManager()
    controller = MagicMock()

    handler = create_ctrl_confirm_callback(state, controller)

    callback = MagicMock()
    callback.data = "ctrl_confirm:destroy:radarr"
    callback.from_user.id = 123
    callback.answer = AsyncMock()

    await handler(callback)

    callback.answer.assert_called_once()
    assert "Unknown action" in callback.answer.call_args[0][0]


@pytest.mark.asyncio
async def test_ctrl_cancel_callback():
    """Test that ctrl_cancel shows cancellation."""
    from src.bot.control_commands import create_ctrl_cancel_callback

    handler = create_ctrl_cancel_callback()

    callback = MagicMock()
    callback.answer = AsyncMock()
    callback.message = MagicMock(spec=Message)
    callback.message.edit_text = AsyncMock()

    await handler(callback)

    callback.answer.assert_called_once_with("Cancelled")
    callback.message.edit_text.assert_called_once()
    assert "cancelled" in callback.message.edit_text.call_args[0][0].lower()


@pytest.mark.asyncio
async def test_stop_command_shows_buttons():
    """Test that /stop also uses inline buttons."""
    from src.bot.control_commands import stop_command
    from src.state import ContainerStateManager
    from src.models import ContainerInfo

    state = ContainerStateManager()
    state.update(ContainerInfo("plex", "running", None, "plexinc/plex", None))

    controller = MagicMock()
    controller.is_protected.return_value = False

    handler = stop_command(state, controller)

    message = MagicMock()
    message.text = "/stop plex"
    message.from_user.id = 123
    message.answer = AsyncMock()

    await handler(message)

    message.answer.assert_called_once()
    response = message.answer.call_args[0][0]
    assert "Stop plex?" in response

    reply_markup = message.answer.call_args.kwargs.get("reply_markup")
    assert reply_markup is not None


@pytest.mark.asyncio
async def test_ctrl_confirm_callback_executes_all_actions():
    """Test that ctrl_confirm handles all action types."""
    from src.bot.control_commands import create_ctrl_confirm_callback
    from src.state import ContainerStateManager
    from src.models import ContainerInfo

    state = ContainerStateManager()
    state.update(ContainerInfo("plex", "running", None, "plex:latest", None))

    for action, method in [("stop", "stop"), ("start", "start"), ("pull", "pull_and_recreate")]:
        controller = MagicMock()
        controller.is_protected.return_value = False
        setattr(controller, method, AsyncMock(return_value=f"✅ {action} done"))

        handler = create_ctrl_confirm_callback(state, controller)

        callback = MagicMock()
        callback.data = f"ctrl_confirm:{action}:plex"
        callback.from_user.id = 123
        callback.answer = AsyncMock()
        callback.message = MagicMock()
        callback.message.edit_text = AsyncMock()
        callback.message.bot.send_chat_action = AsyncMock()

        await handler(callback)

        getattr(controller, method).assert_called_once_with("plex")


@pytest.mark.asyncio
async def test_restart_command_no_args_shows_styled_usage():
    """Test that /restart without args shows styled usage message."""
    from src.bot.control_commands import restart_command
    from src.state import ContainerStateManager

    state = ContainerStateManager()
    controller = MagicMock()

    handler = restart_command(state, controller)

    message = MagicMock()
    message.text = "/restart"
    message.from_user.id = 123
    message.answer = AsyncMock()

    await handler(message)

    message.answer.assert_called_once()
    response = message.answer.call_args[0][0]
    assert "Usage" in response or "`/restart" in response
    assert "Partial names" in response or "partial" in response.lower()


def test_resolve_container_escapes_ambiguous_names():
    """Underscored names in the "Multiple matches" reply must be escaped, or
    the Markdown parse fails (/restart and /diagnose didn't escape them)."""
    from src.bot.control_commands import resolve_container
    from src.models import ContainerInfo
    from src.state import ContainerStateManager

    state = ContainerStateManager()
    state.update(ContainerInfo("media_plex", "running", None, "plex", None))
    state.update(ContainerInfo("media_sonarr", "running", None, "sonarr", None))

    container, error = resolve_container(state, "media")

    assert container is None
    assert error is not None
    assert "media\\_plex" in error and "media\\_sonarr" in error


def _real_message(text: str, chat_type: str = "private"):
    from datetime import datetime, timezone
    from aiogram.types import Chat, Message, User

    return Message(
        message_id=1,
        date=datetime.now(timezone.utc),
        # A private chat's id is the user's id; a group's is negative.
        chat=Chat(id=42 if chat_type == "private" else -1001, type=chat_type),
        from_user=User(id=42, is_bot=False, first_name="Sam"),
        text=text,
    )


async def test_first_bare_start_welcomes_and_registers_the_chat(tmp_path):
    """A new user's first message is bare /start, through the auth middleware
    that stores their chat for alerts. It used to get the container usage
    error back."""
    from unittest.mock import AsyncMock, MagicMock, patch
    from aiogram.types import Message
    from src.alerts.manager import ChatIdStore
    from src.bot.control_commands import start_command
    from src.bot.telegram_bot import AuthMiddleware

    store = ChatIdStore(json_path=str(tmp_path / "chat_ids.json"), allowed_users=[42])
    middleware = AuthMiddleware([42], chat_id_store=store)
    state = MagicMock()
    controller = MagicMock()
    handler = start_command(state, controller)

    with patch.object(Message, "answer", new_callable=AsyncMock) as answer:
        await middleware(lambda event, data: handler(event), _real_message("/start"), {})

    assert store.get_all_chat_ids() == {42}
    text = answer.await_args.args[0]
    assert "Usage" not in text
    assert "Alerts will arrive in this chat" in text
    assert "/help" in text and "/manage" in text
    state.find_by_name.assert_not_called()


async def test_bare_start_in_a_group_does_not_promise_alerts():
    from unittest.mock import AsyncMock, MagicMock, patch
    from aiogram.types import Message
    from src.bot.control_commands import start_command

    handler = start_command(MagicMock(), MagicMock())
    with patch.object(Message, "answer", new_callable=AsyncMock) as answer:
        await handler(_real_message("/start", chat_type="group"))

    text = answer.await_args.args[0]
    assert "this chat" not in text
    assert "private" in text


async def test_start_with_a_name_still_asks_for_confirmation():
    from unittest.mock import AsyncMock, MagicMock, patch
    from aiogram.types import Message
    from src.bot.control_commands import start_command
    from src.models import ContainerInfo
    from src.state import ContainerStateManager

    state = ContainerStateManager()
    state.update(ContainerInfo("radarr", "exited", None, "linuxserver/radarr", None))
    controller = MagicMock()
    controller.is_protected.return_value = False
    handler = start_command(state, controller)

    with patch.object(Message, "answer", new_callable=AsyncMock) as answer:
        await handler(_real_message("/start rad"))

    text = answer.await_args.args[0]
    markup = answer.await_args.kwargs["reply_markup"]
    assert "Start radarr?" in text
    assert markup.inline_keyboard[0][0].callback_data == "ctrl_confirm:start:radarr"
