"""The "did not come back" alert: grace period, delivery commit, no repeat, Start buttons."""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.types import CallbackQuery, Message

from src.bot.control_commands import create_ctrl_confirm_callback
from src.bot.offline_report import (
    OfflineCensus,
    build_missing_report,
    start_ask_callback,
)
from src.models import ContainerInfo
from src.state import ContainerStateManager
from src.utils.last_alive import LastAlive

UTC = timezone.utc
START = datetime(2026, 11, 29, 3, 20, tzinfo=UTC)
LONG = "binhex-qbittorrentvpn-wireguard-media-stack-primary-0001-xyz"


@pytest.fixture(autouse=True)
def _utc(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def _state(**containers: str) -> ContainerStateManager:
    state = ContainerStateManager()
    for name, status in containers.items():
        state.update(ContainerInfo(name, status, None, "img:latest", None))
    return state


def _after_gap(tmp_path, before=("plex", "sonarr", "vpn")):
    """A LastAlive whose previous run ended an hour ago, census opened."""
    path = tmp_path / "last_alive.json"
    path.write_text(json.dumps({
        "timestamp": (START - timedelta(hours=1)).isoformat(),
        "version": "0.24.0",
        "containers": list(before),
    }))
    store = LastAlive(path=str(path), version="0.24.0", clock=lambda: START)
    gap = store.gap()
    assert gap is not None
    store.open_census(gap)
    return store, path


def _census(
    store, state, *, chats=(555,), protected=(), connected=True, clock=None, send=None,
    settle=0.0, cap=900.0, now=START,
):
    """A census on a test clock. ``settle`` 0 decides on the first pass after
    the grace period, for tests about grace, delivery and buttons; the settle
    tests pass the real 60s. ``connected`` may be a callable. ``now`` is the
    wall clock the report's "went offline" time is told against; it is fixed,
    so the text does not depend on the day the suite runs."""
    bot = MagicMock()
    bot.send_message = send or AsyncMock()
    chat_store = MagicMock()
    chat_store.get_all_chat_ids.return_value = set(chats)
    hook = OfflineCensus(
        store, state, chat_store, bot,
        protected=protected, ignored=("dozzle",),
        docker_connected=connected if callable(connected) else (lambda: connected),
        grace=300, clock=clock or Clock(), settle=settle, cap=cap, now=lambda: now,
    )
    return hook, bot


def _buttons(kb):
    return [b for row in kb.inline_keyboard for b in row] if kb else []


async def test_waits_for_the_grace_period_then_sends_one_alert(tmp_path):
    store, _ = _after_gap(tmp_path)
    clock = Clock()
    state = _state(plex="running", sonarr="exited", vpn="exited")
    hook, bot = _census(store, state, clock=clock)

    assert await hook() is True  # first pass with Docker: the grace starts here
    clock.t += 299
    assert await hook() is True
    bot.send_message.assert_not_awaited()

    clock.t += 2
    assert await hook() is True
    bot.send_message.assert_awaited_once()
    text = bot.send_message.call_args.kwargs["text"]
    assert "2 containers did not come back" in text
    assert "sonarr" in text and "vpn" in text and "plex" not in text
    assert "Running before the bot went offline (02:20), not running now:" in text


@pytest.mark.parametrize("days_later,when", [
    (1, "(yesterday 02:20)"),
    (2, "(Nov 29 02:20)"),
])
async def test_offline_time_reads_right_when_the_report_lands_days_later(tmp_path, days_later, when):
    """A bot that came back the next day, or later, says when, without "at yesterday"."""
    store, _ = _after_gap(tmp_path)
    clock = Clock()
    hook, bot = _census(
        store, _state(sonarr="exited"), clock=clock, now=START + timedelta(days=days_later),
    )

    await hook()
    clock.t += 301
    await hook()

    text = bot.send_message.call_args.kwargs["text"]
    assert f"Running before the bot went offline {when}, not running now:" in text
    assert "at yesterday" not in text


async def test_grace_starts_when_docker_first_answers(tmp_path):
    store, _ = _after_gap(tmp_path)
    clock = Clock()
    state = _state(sonarr="exited")
    hook, bot = _census(store, state, clock=clock, connected=False)
    for _ in range(20):
        clock.t += 60
        assert await hook() is True
    bot.send_message.assert_not_awaited()


async def test_failed_send_keeps_it_open_then_delivers_once_and_never_repeats(tmp_path):
    store, path = _after_gap(tmp_path)
    clock = Clock()
    state = _state(plex="running", sonarr="exited", vpn="running")
    send = AsyncMock(side_effect=[RuntimeError("telegram down"), None])
    hook, bot = _census(store, state, clock=clock, send=send)

    await hook()
    clock.t += 301
    assert await hook() is False  # the failure ends the reconcile pass
    assert "census" in json.loads(path.read_text())  # nothing committed

    assert await hook() is True
    assert send.await_count == 2
    assert "census" not in json.loads(path.read_text())

    assert await hook() is True
    assert send.await_count == 2  # done: no repeat this run

    # And none after a restart: the next start reads a closed census.
    again = LastAlive(path=str(path), version="0.24.0", clock=lambda: START + timedelta(minutes=8))
    assert again.gap() is None and again.census is None


async def test_everything_back_sends_nothing_and_closes(tmp_path):
    store, path = _after_gap(tmp_path)
    clock = Clock()
    state = _state(plex="running", sonarr="running", vpn="running")
    hook, bot = _census(store, state, clock=clock)
    await hook()
    clock.t += 301
    assert await hook() is True
    bot.send_message.assert_not_awaited()
    assert hook.done
    assert "census" not in json.loads(path.read_text())


async def test_no_chat_yet_is_not_a_failure_and_waits(tmp_path):
    store, path = _after_gap(tmp_path)
    clock = Clock()
    hook, bot = _census(store, _state(sonarr="exited"), clock=clock, chats=())
    await hook()
    clock.t += 301
    assert await hook() is True  # must not end the pass for other hooks
    bot.send_message.assert_not_awaited()
    assert "census" in json.loads(path.read_text())


async def test_protected_container_is_listed_without_a_button(tmp_path):
    store, _ = _after_gap(tmp_path, before=("sonarr", "vpn"))
    clock = Clock()
    hook, bot = _census(store, _state(sonarr="exited", vpn="exited"), clock=clock, protected=("vpn",))
    await hook()
    clock.t += 301
    await hook()
    kwargs = bot.send_message.call_args.kwargs
    assert "vpn (exited). 🛡️ Protected" in kwargs["text"]
    datas = [b.callback_data for b in _buttons(kwargs["reply_markup"])]
    assert datas == ["start:sonarr"]


def test_gone_restarting_paused_and_ignored():
    state = _state(sonarr="restarting", radarr="paused", lidarr="created", dozzle="exited")
    report = build_missing_report(
        ["sonarr", "radarr", "lidarr", "removed-one", "dozzle"], START, state, ignored=["dozzle"], now=START,
    )
    assert report is not None
    text, kb = report
    assert "2 containers did not come back" in text
    assert "lidarr (created)" in text
    assert "removed-one: no longer exists" in text
    assert "sonarr" not in text and "radarr" not in text and "dozzle" not in text
    assert [b.callback_data for b in _buttons(kb)] == ["start:lidarr"]


def test_nothing_missing_is_none():
    assert build_missing_report(["plex"], START, _state(plex="running")) is None


def test_long_name_button_fits_and_markdown_is_escaped():
    name = "my_app"
    state = _state(**{LONG: "exited", name: "exited"})
    text, kb = build_missing_report([LONG, name], START, state, now=START)
    assert "my\\_app" in text
    for b in _buttons(kb):
        assert len(b.callback_data.encode()) <= 64


# ---------------------------------------------------------------------------
# Start button: asks first, then the shared ctrl_confirm: handler starts it
# ---------------------------------------------------------------------------


def _callback(data, message=None):
    cb = MagicMock(spec=CallbackQuery)
    cb.data = data
    cb.answer = AsyncMock()
    cb.message = message
    cb.from_user = SimpleNamespace(id=1)
    return cb


def _message():
    msg = MagicMock(spec=Message)
    msg.answer = AsyncMock()
    msg.edit_text = AsyncMock()
    msg.bot = None
    return msg


@pytest.mark.parametrize("name", ["sonarr", LONG])
async def test_start_button_asks_then_ctrl_confirm_starts(name):
    state = _state(**{name: "exited", "binhex-qbittorrentvpn": "exited"})
    text, kb = build_missing_report([name], START, state, now=START)
    data = _buttons(kb)[0].callback_data

    controller = MagicMock()
    controller.is_protected = MagicMock(return_value=False)
    controller.start = AsyncMock(return_value="✅ started")

    tap = _message()
    await start_ask_callback(state, controller)(_callback(data, tap))
    controller.start.assert_not_awaited()  # one tap never acts
    confirm_kb = tap.answer.call_args.kwargs["reply_markup"]
    confirm = _buttons(confirm_kb)[0].callback_data
    assert confirm.startswith("ctrl_confirm:start:")
    assert "Start" in tap.answer.call_args.args[0]

    # Confirm is tapped on that question, which Telegram returns as plain text.
    shown = _message()
    shown.text = tap.answer.call_args.args[0].replace("*", "").replace("\\", "")
    await create_ctrl_confirm_callback(state, controller)(_callback(confirm, shown))
    controller.start.assert_awaited_once_with(name)


async def test_start_button_refuses_protected_and_running():
    state = _state(vpn="exited", plex="running")
    controller = MagicMock()
    controller.is_protected = MagicMock(side_effect=lambda n: n == "vpn")
    handler = start_ask_callback(state, controller)

    cb = _callback("start:vpn", _message())
    await handler(cb)
    assert "protected" in cb.answer.call_args.args[0]
    cb.message.answer.assert_not_awaited()

    cb = _callback("start:plex", _message())
    await handler(cb)
    assert "already running" in cb.answer.call_args.args[0]
    cb.message.answer.assert_not_awaited()


# ---------------------------------------------------------------------------
# Docker must be answering, and autostart must have finished
# ---------------------------------------------------------------------------


def _start(state: ContainerStateManager, name: str) -> None:
    state.update(ContainerInfo(name, "running", None, "img:latest", None))


async def _passes(hook, clock, seconds: float, every: float = 30.0) -> None:
    """Reconcile passes every ``every`` seconds for ``seconds``."""
    end = clock.t + seconds
    while clock.t + every <= end:
        clock.t += every
        assert await hook() is True


async def test_docker_dropping_across_the_grace_deadline_decides_nothing(tmp_path):
    """The bot's state is a snapshot from before the outage: plex looks stopped
    because the daemon went away, not because it failed to come back."""
    store, path = _after_gap(tmp_path, before=("plex", "sonarr"))
    clock = Clock()
    up = {"v": True}
    state = _state(plex="running", sonarr="exited")
    hook, bot = _census(store, state, clock=clock, connected=lambda: up["v"], settle=60)

    await hook()
    await _passes(hook, clock, 270)
    up["v"] = False  # Docker restarts just before the deadline
    state.update(ContainerInfo("plex", "exited", None, "img:latest", None))
    await _passes(hook, clock, 300)
    bot.send_message.assert_not_awaited()

    # Back, with autostart running again: a full grace from here, on fresh state.
    up["v"] = True
    clock.t += 30
    await hook()
    await _passes(hook, clock, 240)
    _start(state, "plex")
    await _passes(hook, clock, 240)
    bot.send_message.assert_awaited_once()
    text = bot.send_message.call_args.kwargs["text"]
    assert "1 container did not come back" in text and "sonarr" in text and "plex" not in text
    assert "census" not in json.loads(path.read_text())


async def test_a_container_that_starts_just_after_the_grace_period_is_not_named(tmp_path):
    store, _ = _after_gap(tmp_path, before=("plex", "sonarr", "vpn"))
    clock = Clock()
    state = _state(plex="exited", sonarr="exited", vpn="running")
    hook, bot = _census(store, state, clock=clock, settle=60)

    await hook()
    await _passes(hook, clock, 300)  # first look after the grace period
    clock.t += 10
    _start(state, "plex")  # autostart reaches plex at grace + 10s
    await _passes(hook, clock, 50)
    bot.send_message.assert_not_awaited()  # the list changed, so it waits again
    await _passes(hook, clock, 60)

    bot.send_message.assert_awaited_once()
    text = bot.send_message.call_args.kwargs["text"]
    assert "sonarr" in text and "plex" not in text


async def test_a_list_that_never_shrinks_is_sent_one_settle_after_the_grace(tmp_path):
    store, _ = _after_gap(tmp_path, before=("sonarr",))
    clock = Clock()
    hook, bot = _census(store, _state(sonarr="exited"), clock=clock, settle=60)
    start = clock.t

    await hook()
    while not bot.send_message.await_count:
        clock.t += 30
        await hook()
    assert clock.t - start == 360  # grace 300 + settle 60


async def test_a_list_that_keeps_shrinking_is_sent_at_the_cap(tmp_path):
    names = [f"app{i:02d}" for i in range(30)]
    store, _ = _after_gap(tmp_path, before=names)
    clock = Clock()
    state = _state(**{n: "exited" for n in names})
    hook, bot = _census(store, state, clock=clock, settle=60, cap=900)
    start = clock.t

    await hook()
    started = iter(names)
    while not bot.send_message.await_count:
        clock.t += 30
        if clock.t - start > 300:
            _start(state, next(started))  # a slow autostart: one per pass
        await hook()
    assert clock.t - start == 900
    text = bot.send_message.call_args.kwargs["text"]
    assert "10 containers did not come back" in text  # 20 started by then
