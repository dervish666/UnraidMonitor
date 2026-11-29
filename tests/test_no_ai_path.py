"""Installs without an AI key, and two follow-ups that rode along.

About 2,800 installs, many with no LLM key, met a Diagnose button on every
container alert that only said an AI provider was not configured, and plain
text that got no reply at all. These tests start from that install: real
DiagnosticService over a `docker inspect`-shaped container, the real
dispatcher registration, and alert buttons built by the real AlertManager.
"""

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import SendMessage
from aiogram.types import Chat, Message, User

from src.alerts.ignore_manager import IgnoreManager
from src.alerts.manager import AlertManager
from src.alerts.mute_manager import MuteManager
from src.alerts.recent_errors import RecentErrorsBuffer
from src.bot.alert_callbacks import diagnose_callback
from src.bot.command_menu import COMMAND_DESCRIPTIONS
from src.bot.diagnose_command import diagnose_command, display_log_tail
from src.bot.ignore_command import ignore_similar_callback
from src.bot.nl_handler import (
    NO_CHAT_NO_AI,
    NO_CHAT_NO_DOCKER,
    create_nl_confirm_callback,
    create_nl_handler,
    create_no_chat_handler,
)
from src.bot.telegram_bot import create_dispatcher, register_commands, register_unknown_command
from src.models import ContainerInfo
from src.services.diagnostic import DiagnosticService
from src.services.llm.provider import LLMResponse, ToolCall
from src.services.nl_processor import NLProcessor
from src.services.nl_tools import NLToolExecutor
from src.state import ContainerStateManager

LONG = "binhex-qbittorrentvpn-wireguard-media-stack-primary-0001-xyz"


# ---------------------------------------------------------------------------
# A container as `docker inspect` returns it
# ---------------------------------------------------------------------------


def _inspect(
    status: str = "exited",
    exit_code: int = 137,
    oom: bool = False,
    health: str | None = None,
    restart_count: int = 0,
    error: str = "",
) -> dict[str, Any]:
    state: dict[str, Any] = {
        "Status": status,
        "Running": status == "running",
        "Paused": False,
        "Restarting": status == "restarting",
        "OOMKilled": oom,
        "Dead": False,
        "Pid": 0 if status != "running" else 4242,
        "ExitCode": exit_code,
        "Error": error,
        "StartedAt": "2026-11-29T08:00:00.123456789Z",
        "FinishedAt": "2026-11-29T09:00:00.987654321Z" if status != "running" else "0001-01-01T00:00:00Z",
    }
    if health:
        state["Health"] = {"Status": health, "FailingStreak": 3, "Log": []}
    return {
        "State": state,
        "RestartCount": restart_count,
        "Config": {"Image": "lscr.io/linuxserver/plex:latest", "Env": ["TZ=Europe/London"]},
        "HostConfig": {"RestartPolicy": {"Name": "unless-stopped", "MaximumRetryCount": 0}, "PortBindings": {}},
        "Mounts": [],
    }


LOG = (
    b"\x1b[32mINFO\x1b[0m starting server\r\n"
    b"\x1b[31mERROR\x1b[0m cannot reach db, pass\x1b[1mword=hunter2hunter2\x1b[0m\n"
    b"<html> is not a tag here & neither is this\n"
)


def _docker(attrs: dict[str, Any], logs: bytes = LOG) -> MagicMock:
    container = MagicMock()
    container.attrs = attrs
    container.logs = MagicMock(return_value=logs)
    client = MagicMock()
    client.containers.get = MagicMock(return_value=container)
    return client


def _state(*names: str) -> ContainerStateManager:
    state = ContainerStateManager()
    for n in names:
        state.update(ContainerInfo(n, "exited", None, "img:latest", None))
    return state


def _command_message(text: str) -> MagicMock:
    message = MagicMock()
    message.text = text
    message.from_user = SimpleNamespace(id=1)
    message.reply_to_message = None
    message.answer = AsyncMock()
    message.bot = MagicMock()
    message.bot.send_chat_action = AsyncMock()
    message.chat = SimpleNamespace(id=1)
    return message


def _buttons(markup: Any) -> list[Any]:
    return [b for row in markup.inline_keyboard for b in row]


async def _diagnose(attrs: dict[str, Any], provider: Any = None, logs: bytes = LOG) -> tuple[str, Any, MagicMock]:
    service = DiagnosticService(_docker(attrs, logs), provider=provider)
    message = _command_message("/diagnose plex")
    await diagnose_command(_state("plex"), service)(message)
    call = message.answer.call_args_list[-1]
    return call.args[0], call.kwargs, message


# ---------------------------------------------------------------------------
# 1. Diagnose without AI
# ---------------------------------------------------------------------------


async def test_diagnose_without_provider_shows_docker_facts_and_a_redacted_tail():
    text, kwargs, message = await _diagnose(_inspect(exit_code=1, restart_count=4, health="unhealthy"))

    assert kwargs["parse_mode"] == "HTML"
    assert "<b>Diagnosis: plex</b>" in text
    assert "exited with code 1" in text
    assert "Health check:</b> unhealthy" in text
    assert "Restarts by Docker:</b> 4" in text
    assert "unless-stopped" in text
    assert "AI provider not configured" not in text
    # The tail: colour codes gone, the secret redacted even with a colour
    # code inside its key, and markup in the log escaped.
    assert "hunter2" not in text
    assert "***REDACTED***" in text
    assert "\x1b" not in text
    assert "&lt;html&gt;" in text and "&amp; neither" in text
    # Only one message: no "Analyzing..." for a reply that needs no model.
    assert message.answer.call_count == 1
    labels = [b.text for b in _buttons(kwargs["reply_markup"])]
    assert any("Restart" in t for t in labels)
    assert any("Logs" in t for t in labels)
    # More Details needs the AI; offering it only to refuse is the old bug.
    assert not any("More Details" in t for t in labels)


async def test_exit_137_without_the_flag_claims_no_memory_problem():
    text, _, _ = await _diagnose(_inspect(exit_code=137, oom=False))

    assert "exited with code 137" in text
    assert "memory" not in text.lower()
    assert "oom" not in text.lower()
    assert "sigkill" not in text.lower()


async def test_oom_is_claimed_only_from_dockers_flag():
    text, _, _ = await _diagnose(_inspect(exit_code=137, oom=True))

    assert "Out of memory:</b> yes" in text
    assert "OOMKilled" in text


async def test_docker_error_string_is_redacted_and_escaped():
    attrs = _inspect(error="mount failed: token=abcdef123456 <bad>")
    text, _, _ = await _diagnose(attrs)

    assert "abcdef123456" not in text
    assert "&lt;bad&gt;" in text


async def test_a_flood_of_log_output_still_fits_one_message():
    flood = b"".join(b"ERROR line %d " % i + b"x" * 300 + b"\n" for i in range(500))
    text, _, _ = await _diagnose(_inspect(), logs=flood)

    assert len(text) < 4096
    assert "ERROR line 499" in text  # the tail, not the head


def test_redaction_happens_before_the_cut():
    # A secret on the first kept line, cut mid-value, must not survive as a
    # fragment the patterns no longer recognise.
    logs = "password=supersecretvalue123 trailing\n" + "y" * 50
    tail = display_log_tail(logs, lines=15, max_chars=60)

    assert "supersecret" not in tail
    assert "secretvalue" not in tail
    assert len(tail) <= 60


async def test_alert_button_without_provider_shows_the_same_facts():
    service = DiagnosticService(_docker(_inspect(exit_code=1)), provider=None)
    alert = MagicMock(spec=Message)
    # What Telegram hands back for a crash alert: formatting stripped.
    alert.text = "🔴 CONTAINER CRASHED: plex\n\nExit code: 1\nImage: img:latest\nUptime: 1m"
    alert.answer = AsyncMock()
    alert.bot = MagicMock()
    alert.bot.send_chat_action = AsyncMock()
    alert.chat = SimpleNamespace(id=1)
    callback = MagicMock()
    callback.data = "diagnose:plex"
    callback.from_user = SimpleNamespace(id=1)
    callback.message = alert
    callback.answer = AsyncMock()

    await diagnose_callback(_state("plex"), service)(callback)

    callback.answer.assert_awaited_once_with("Checking plex...")
    assert alert.answer.call_count == 1
    text = alert.answer.call_args.args[0]
    assert "exited with code 1" in text
    assert "<b>Alert:</b>" in text
    assert "hunter2" not in text
    labels = [b.text for b in _buttons(alert.answer.call_args.kwargs["reply_markup"])]
    assert not any("More Details" in t for t in labels)


async def test_with_a_provider_the_ai_analysis_is_unchanged():
    provider = MagicMock()
    provider.chat = AsyncMock(return_value=LLMResponse(text="**What happened:** db down", stop_reason="end"))
    service = DiagnosticService(_docker(_inspect(exit_code=1)), provider=provider)
    message = _command_message("/diagnose plex")

    await diagnose_command(_state("plex"), service)(message)

    assert message.answer.call_args_list[0].args[0] == "Analyzing plex..."
    text = message.answer.call_args_list[-1].args[0]
    assert "<b>Diagnosis: plex</b>" in text
    assert "<b>What happened:</b> db down" in text
    assert "Docker's own records" not in text
    provider.chat.assert_awaited_once()
    assert service.has_pending(1)
    labels = [b.text for b in _buttons(message.answer.call_args_list[-1].kwargs["reply_markup"])]
    assert any("More Details" in t for t in labels)


def test_diagnose_menu_entry_does_not_promise_ai():
    description = COMMAND_DESCRIPTIONS["diagnose"]
    assert not description.lower().startswith("ai")
    assert "if set up" in description


# ---------------------------------------------------------------------------
# 2. Plain text without an NL handler
# ---------------------------------------------------------------------------


def _tg_message(text: str, user_id: int = 1) -> Message:
    return Message(
        message_id=1,
        date=datetime.now(timezone.utc),
        chat=Chat(id=user_id, type="private"),
        from_user=User(id=user_id, is_bot=False, first_name="Sam"),
        text=text,
    )


def _registered(tmp_path: Any, nl_processor: Any = None, docker: bool = True, manage: bool = True) -> Any:
    dp = create_dispatcher(allowed_users=[1])
    kwargs: dict[str, Any] = {"nl_processor": nl_processor}
    if docker:
        kwargs["docker_client"] = MagicMock()
        kwargs["protected_containers"] = []
        kwargs["recent_errors_buffer"] = RecentErrorsBuffer()
        if manage:
            kwargs["ignore_manager"] = IgnoreManager({}, str(tmp_path / "ignores.json"))
            kwargs["mute_manager"] = MuteManager(json_path=str(tmp_path / "mutes.json"))
    register_commands(dp, _state("plex"), **kwargs)
    # start_monitoring registers /health and then unknown_command after this.
    register_unknown_command(dp)
    return dp


async def _claimant(dp: Any, text: str) -> Any:
    """The first registered message handler whose filters accept *text*."""
    message = _tg_message(text)
    for handler in dp.message.handlers:
        ok, _ = await handler.check(message, bot=MagicMock())
        if ok:
            return handler.callback
    return None


def _qualname(callback: Any) -> str:
    return getattr(callback, "__qualname__", "")


async def test_without_ai_plain_text_reaches_the_no_chat_handler(tmp_path):
    dp = _registered(tmp_path)

    claimant = await _claimant(dp, "is plex ok?")
    assert _qualname(claimant).startswith("create_no_chat_handler.")
    # A typo'd command still goes to unknown_command, not to the chat note.
    assert _qualname(await _claimant(dp, "/stauts")) == "unknown_command"
    # And a real command is not stolen by either.
    assert _qualname(await _claimant(dp, "/status")).startswith("status_command.")


async def test_no_chat_handler_sits_before_unknown_command(tmp_path):
    dp = _registered(tmp_path)
    names = [_qualname(h.callback) for h in dp.message.handlers]

    no_chat = next(i for i, n in enumerate(names) if n.startswith("create_no_chat_handler."))
    unknown = names.index("unknown_command")
    assert no_chat == unknown - 1


async def test_with_nl_chat_there_is_no_fallback(tmp_path):
    dp = _registered(tmp_path, nl_processor=MagicMock())
    names = [_qualname(h.callback) for h in dp.message.handlers]

    assert not any(n.startswith("create_no_chat_handler.") for n in names)
    assert _qualname(await _claimant(dp, "is plex ok?")).startswith("create_nl_handler.")


async def test_nl_configured_but_no_docker_says_so(tmp_path):
    dp = _registered(tmp_path, nl_processor=MagicMock(), docker=False)
    handler = await _claimant(dp, "is plex ok?")
    assert _qualname(handler).startswith("create_no_chat_handler.")

    message = MagicMock()
    message.from_user = SimpleNamespace(id=1)
    message.answer = AsyncMock()
    await handler(message)

    assert message.answer.call_args.args[0] == NO_CHAT_NO_DOCKER
    assert message.answer.call_args.kwargs.get("reply_markup") is None


async def test_manage_button_is_offered_only_with_its_handler(tmp_path):
    for manage in (True, False):
        dp = _registered(tmp_path, manage=manage)
        handler = await _claimant(dp, "hello")
        message = MagicMock()
        message.from_user = SimpleNamespace(id=1)
        message.answer = AsyncMock()
        await handler(message)

        assert message.answer.call_args.args[0] == NO_CHAT_NO_AI
        markup = message.answer.call_args.kwargs.get("reply_markup")
        if not manage:
            assert markup is None
            continue
        (button,) = _buttons(markup)
        event = SimpleNamespace(data=button.callback_data)
        claimed = [
            h for h in dp.callback_query.handlers
            if h.filters and all(bool(f.callback(event)) for f in h.filters)
        ]
        assert claimed, f"{button.callback_data!r} reaches only the catch-all"


async def test_one_note_per_user_per_window_and_a_refused_send_does_not_count():
    now = [1000.0]
    handler = create_no_chat_handler(chat_configured=False, cooldown_seconds=300, clock=lambda: now[0])

    def msg(user_id: int, fail: bool = False) -> MagicMock:
        m = MagicMock()
        m.from_user = SimpleNamespace(id=user_id)
        m.answer = AsyncMock(
            side_effect=TelegramNetworkError(method=SendMessage(chat_id=1, text="x"), message="down")
        ) if fail else AsyncMock()
        return m

    # Telegram refuses the first reply: the next message must still get one.
    with pytest.raises(TelegramNetworkError):
        await handler(msg(1, fail=True))
    first = msg(1)
    await handler(first)
    assert first.answer.await_count == 1

    now[0] += 10
    second = msg(1)
    await handler(second)
    assert second.answer.await_count == 0  # same user, inside the window

    other = msg(2)
    await handler(other)
    assert other.answer.await_count == 1  # each user has their own window

    now[0] += 300
    later = msg(1)
    await handler(later)
    assert later.answer.await_count == 1  # window over


# ---------------------------------------------------------------------------
# 3. Ignore Similar on an alert whose line has aged out
# ---------------------------------------------------------------------------


async def _ignore_button(container: str, line: str) -> str:
    bot = MagicMock()
    bot.send_message = AsyncMock()
    await AlertManager(bot, chat_id=1).send_log_error_alert(container, line)
    markup = bot.send_message.call_args.kwargs["reply_markup"]
    return next(b.callback_data for b in _buttons(markup) if b.callback_data.startswith("ignore_similar:"))


def _tap(data: str) -> MagicMock:
    callback = MagicMock()
    callback.data = data
    callback.answer = AsyncMock()
    callback.message = MagicMock(spec=Message)
    callback.message.answer = AsyncMock()
    return callback


LINE = "ERROR: database connection refused at postgres:5432 while running migration 0042_add_index"


async def test_aged_out_cut_preview_is_refused(tmp_path):
    data = await _ignore_button(LONG, LINE)
    assert data.endswith("…"), "the 60-char name should force the preview to be cut"
    manager = IgnoreManager({}, str(tmp_path / "ignores.json"))
    analyzer = MagicMock()
    analyzer.analyze_error = AsyncMock()
    tap = _tap(data)

    # The buffer has aged out: nothing for this container any more.
    await ignore_similar_callback(manager, analyzer, RecentErrorsBuffer(), lambda: [LONG])(tap)

    assert manager.get_all_ignores(LONG) == []
    analyzer.analyze_error.assert_not_awaited()
    reply = tap.message.answer.call_args.args[0]
    assert "too old to match exactly" in reply
    assert "/ignore" in reply


async def test_cut_preview_with_the_line_still_buffered_ignores_the_full_line(tmp_path):
    data = await _ignore_button(LONG, LINE)
    manager = IgnoreManager({}, str(tmp_path / "ignores.json"))
    buffer = RecentErrorsBuffer()
    buffer.add(LONG, LINE)

    await ignore_similar_callback(manager, None, buffer, lambda: [LONG])(_tap(data))

    assert [entry[0] for entry in manager.get_all_ignores(LONG)] == [LINE]


async def test_aged_out_uncut_preview_still_works(tmp_path):
    line = "ERROR: disk full"
    data = await _ignore_button("plex", line)
    assert not data.endswith("…")
    manager = IgnoreManager({}, str(tmp_path / "ignores.json"))

    await ignore_similar_callback(manager, None, RecentErrorsBuffer(), lambda: ["plex"])(_tap(data))

    assert [entry[0] for entry in manager.get_all_ignores("plex")] == [line]


# ---------------------------------------------------------------------------
# 4. /pull from NL chat shows progress
# ---------------------------------------------------------------------------


def _nl_processor() -> NLProcessor:
    provider = MagicMock()
    provider.supports_tools = True
    provider.chat = AsyncMock(side_effect=[
        LLMResponse(
            text="", stop_reason="tool_use",
            tool_calls=[ToolCall(id="t0", name="pull_container", input={"name": "plex"})],
        ),
        LLMResponse(text="I can update plex.", stop_reason="end", tool_calls=None),
    ])
    executor = NLToolExecutor(_state("plex"), MagicMock())
    return NLProcessor(provider=provider, tool_executor=executor)


async def test_nl_pull_shows_progress_then_the_result():
    processor = _nl_processor()
    events: list[str] = []

    sent = MagicMock()
    sent.chat = MagicMock(id=555)
    sent.message_id = 101
    sent.bot = MagicMock()
    sent.bot.send_chat_action = AsyncMock()
    sent.edit_text = AsyncMock(side_effect=lambda text, **kw: events.append(f"edit:{text}"))

    async def _answer(text: str, **kwargs: Any) -> MagicMock:
        sent.reply_markup = kwargs.get("reply_markup")
        return sent

    incoming = MagicMock()
    incoming.text = "update plex"
    incoming.from_user = MagicMock(id=1)
    incoming.answer = AsyncMock(side_effect=_answer)
    await create_nl_handler(processor)(incoming)

    async def _pull(name: str) -> str:
        events.append(f"pull:{name}")
        return "✅ plex updated and stayed up"

    controller = MagicMock()
    controller.is_protected.return_value = False
    controller.pull_and_recreate = AsyncMock(side_effect=_pull)

    callback = MagicMock()
    callback.data = sent.reply_markup.inline_keyboard[0][0].callback_data
    callback.from_user = MagicMock(id=1)
    callback.message = sent
    callback.answer = AsyncMock(side_effect=lambda *a, **k: events.append("answer"))

    await create_nl_confirm_callback(processor, controller)(callback)

    assert events[0] == "answer", "answer before a pull that can outlast the callback"
    assert events[1].startswith("edit:") and "checking the new container stays up" in events[1]
    assert events[2] == "pull:plex"
    assert events[3] == "edit:✅ plex updated and stayed up"
    assert len(events) == 4
