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


def _as_telegram_shows(markdown: str) -> str:
    """``Message.text`` for a Markdown message: markers stripped, escapes undone."""
    out, i = [], 0
    while i < len(markdown):
        if markdown[i] == "\\" and i + 1 < len(markdown):
            out.append(markdown[i + 1])
            i += 2
            continue
        if markdown[i] not in "*`":
            out.append(markdown[i])
        i += 1
    return "".join(out)


def _confirm_tap(data: str, shown: str | None) -> MagicMock:
    callback = MagicMock()
    callback.data = data
    callback.answer = AsyncMock()
    callback.message = MagicMock(spec=Message)
    callback.message.text = shown
    callback.message.edit_text = AsyncMock()
    callback.message.chat = MagicMock()
    callback.message.chat.id = 12345
    callback.message.bot = MagicMock()
    callback.message.bot.send_chat_action = AsyncMock()
    return callback


def _long_names() -> tuple[str, str]:
    """Two 60-character names that a 64-byte Confirm button cuts to the same stem."""
    stem = "linuxserver-sonarr-anime-4k-hdr-remux-library-mirror"  # 52, past every cut
    return (stem + "-primary", stem + "-replica")


@pytest.mark.parametrize("action", ["restart", "stop", "pull"])
async def test_stale_confirm_does_not_act_on_a_different_long_name(action):
    """The confirmation was for one container; it was removed and another with
    the same 40-byte start exists now. The cut name resolves to the newcomer,
    and Confirm must refuse it."""
    from src.bot.control_commands import build_confirmation, create_ctrl_confirm_callback
    from src.models import ContainerInfo
    from src.state import ContainerStateManager
    from src.utils.formatting import resolve_cut_name

    asked, other = _long_names()
    assert len(asked) == len(other) == 60
    text, keyboard = build_confirmation(action, asked, "running")
    data = keyboard.inline_keyboard[0][0].callback_data
    assert data is not None and data.endswith("…")  # the name was cut to fit

    state = ContainerStateManager()
    state.update(ContainerInfo(other, "running", None, "img:latest", None))  # asked is gone
    # The dangerous state: the cut name alone now points at the other one.
    assert resolve_cut_name(data.split(":", 2)[2], state.get_all_names()) == other
    controller = MagicMock()
    controller.is_protected.return_value = False
    controller.restart = AsyncMock()
    controller.stop = AsyncMock()
    controller.pull_and_recreate = AsyncMock()

    callback = _confirm_tap(data, _as_telegram_shows(text))
    await create_ctrl_confirm_callback(state, controller)(callback)

    controller.restart.assert_not_awaited()
    controller.stop.assert_not_awaited()
    controller.pull_and_recreate.assert_not_awaited()
    controller.is_protected.assert_not_called()
    assert "Could not match" in callback.answer.await_args.args[0]
    callback.message.edit_text.assert_not_awaited()


async def test_confirm_with_a_cut_name_acts_when_the_question_names_it():
    from src.bot.control_commands import build_confirmation, create_ctrl_confirm_callback
    from src.models import ContainerInfo
    from src.state import ContainerStateManager

    asked, other = _long_names()
    text, keyboard = build_confirmation("restart", asked, "running")
    data = keyboard.inline_keyboard[0][0].callback_data
    assert data is not None

    state = ContainerStateManager()
    state.update(ContainerInfo(asked, "running", None, "img:latest", None))
    controller = MagicMock()
    controller.is_protected.return_value = False
    controller.restart = AsyncMock(return_value=f"✅ {asked} restarted successfully")

    await create_ctrl_confirm_callback(state, controller)(
        _confirm_tap(data, _as_telegram_shows(text)),
    )
    controller.restart.assert_awaited_once_with(asked)

    # The same button on a message that no longer reads (an old message
    # Telegram can't return, or a different one) is refused.
    controller.restart.reset_mock()
    for shown in (None, "", f"🔄 Restart {other}?"):
        await create_ctrl_confirm_callback(state, controller)(_confirm_tap(data, shown))
    controller.restart.assert_not_awaited()


@pytest.mark.parametrize("action", ["restart", "stop", "start", "pull"])
def test_confirmation_heading_shows_an_underscore_name_without_a_backslash(action):
    """Markdown V1 has no escapes inside bold: ``*Restart my\\_app?*`` showed a backslash."""
    from src.bot.control_commands import build_confirmation

    text, _ = build_confirmation(action, "my_app", "running")
    heading = text.splitlines()[0]

    assert "*my\\_app" not in heading  # no escape inside a bold run
    assert f"{action.capitalize()} my_app?" in _as_telegram_shows(heading)


def test_progress_lines_bold_an_underscore_name_without_a_backslash():
    from src.bot.control_commands import pull_progress_text

    text = pull_progress_text("my_app")
    assert "*my\\_app*" not in text
    assert "Updating my_app: pulling" in _as_telegram_shows(text)
