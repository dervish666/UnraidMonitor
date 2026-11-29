"""Setup wizard: the relay question, and a failed container scan never offering Confirm."""

from unittest.mock import AsyncMock, MagicMock, patch

import docker
import yaml
from aiogram.types import CallbackQuery, Message

from src.bot.setup_wizard import (
    DOCKER_DOWN_TEXT,
    SetupWizard,
    UnraidProbe,
    WizardState,
    create_confirm_callback,
    create_host_handler,
    create_relay_callback,
    create_start_handler,
)
from src.config import AppConfig, UnraidConfig


def _container(name, status="running"):
    c = MagicMock()
    c.name = name
    c.image.tags = [f"{name}:latest"]
    c.status = status
    return c


def _docker(*names):
    client = MagicMock()
    client.containers.list.return_value = [_container(n) for n in names]
    return client


def _down_docker():
    client = MagicMock()
    client.containers.list.side_effect = docker.errors.DockerException("Error while fetching server API version")
    return client


def _message(text="", user_id=123):
    m = MagicMock(spec=Message)
    m.text = text
    m.from_user = MagicMock()
    m.from_user.id = user_id
    m.answer = AsyncMock()
    m.edit_reply_markup = AsyncMock()
    return m


def _callback(data, message, user_id=123):
    cb = MagicMock(spec=CallbackQuery)
    cb.data = data
    cb.from_user = MagicMock()
    cb.from_user.id = user_id
    cb.answer = AsyncMock()
    cb.message = message
    return cb


def _markups(msg):
    return [c.kwargs.get("reply_markup") for c in msg.answer.call_args_list]


def _texts(msg):
    return [c.args[0] for c in msg.answer.call_args_list]


async def _connect(wizard, message):
    with patch.object(wizard, "test_unraid_connection", new_callable=AsyncMock) as probe:
        probe.return_value = UnraidProbe(True, 443, True, True, "")
        await create_host_handler(wizard)(message)


async def _full_run(tmp_path, answer, existing=None):
    path = tmp_path / "config.yaml"
    if existing is not None:
        path.write_text(yaml.safe_dump(existing))
    wizard = SetupWizard(str(path), _docker("plex", "sonarr"), None, "key")
    wizard.start(123)
    msg = _message("192.168.0.190")
    if existing is not None and wizard.get_state(123) != WizardState.AWAITING_HOST:
        raise AssertionError("expected to be asked for the host")
    await _connect(wizard, msg)
    if answer is not None:
        assert wizard.get_state(123) == WizardState.ASKING_RELAY
        await create_relay_callback(wizard)(_callback(f"setup:relay:{answer}", msg))
    await create_confirm_callback(wizard)(_callback("setup:confirm", msg))
    return yaml.safe_load(path.read_text()), msg, wizard


async def test_relay_yes_is_written_on_a_fresh_config(tmp_path):
    data, msg, _ = await _full_run(tmp_path, "on")
    assert data["unraid"]["notifications"]["enabled"] is True
    assert data["unraid"]["notifications"]["min_importance"] == "WARNING"
    assert any("Forward Unraid's own warnings?" in t for t in _texts(msg))
    cfg = UnraidConfig.from_dict(data["unraid"])
    assert cfg.notifications_enabled is True


async def test_relay_no_is_written_as_off(tmp_path):
    data, _, _ = await _full_run(tmp_path, "off")
    assert data["unraid"]["notifications"]["enabled"] is False


async def test_rerun_with_relay_on_skips_the_question_and_keeps_it(tmp_path):
    existing = {
        "unraid": {"enabled": True, "host": "192.168.0.190", "notifications": {"enabled": True}},
        "log_watching": {"containers": ["plex"]},
    }
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(existing))
    wizard = SetupWizard(str(path), _docker("plex"), None, "key")
    msg = _message("/setup")
    with patch.object(wizard, "test_unraid_connection", new_callable=AsyncMock) as probe:
        probe.return_value = UnraidProbe(True, 443, True, True, "")
        await create_start_handler(wizard)(msg)
    assert wizard.get_state(123) == WizardState.REVIEW_CONTAINERS
    assert not any("Forward Unraid's own warnings?" in t for t in _texts(msg))
    await create_confirm_callback(wizard)(_callback("setup:confirm", msg))
    assert yaml.safe_load(path.read_text())["unraid"]["notifications"]["enabled"] is True


def test_upgrade_leaves_the_relay_off_and_the_file_untouched(tmp_path):
    """No wizard runs on upgrade: a config without the key stays without it, and off."""
    path = tmp_path / "config.yaml"
    original = yaml.safe_dump({"unraid": {"enabled": True, "host": "tower"}})
    path.write_text(original)
    settings = MagicMock()
    settings.config_path = str(path)
    settings.anthropic_api_key = None
    config = AppConfig(settings)
    assert config.unraid.notifications_enabled is False
    assert path.read_text() == original


async def test_merge_without_an_answer_leaves_the_relay_alone(tmp_path):
    """A re-run without Unraid asks nothing and must not write the relay."""
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"unraid": {"enabled": False}, "log_watching": {"containers": ["x"]}}))
    wizard = SetupWizard(str(path), _docker("plex"), None, None)
    msg = _message("/setup")
    await create_start_handler(wizard)(msg)
    await create_confirm_callback(wizard)(_callback("setup:confirm", msg))
    data = yaml.safe_load(path.read_text())
    assert "notifications" not in data["unraid"]


async def test_stale_relay_button_changes_nothing(tmp_path):
    wizard = SetupWizard(str(tmp_path / "config.yaml"), _docker("plex"), None, "key")
    msg = _message()
    cb = _callback("setup:relay:on", msg)
    await create_relay_callback(wizard)(cb)
    assert "expired" in cb.answer.call_args.args[0]
    assert wizard.get_session_data(123).unraid_notifications is None


# ---------------------------------------------------------------------------
# A failed scan never offers Confirm
# ---------------------------------------------------------------------------


async def test_failed_scan_refuses_and_confirm_cannot_wipe_the_config(tmp_path):
    path = tmp_path / "config.yaml"
    existing = {"log_watching": {"containers": ["plex", "sonarr"]}, "protected_containers": ["vpn"]}
    path.write_text(yaml.safe_dump(existing))
    before = path.read_text()

    wizard = SetupWizard(str(path), _down_docker(), None, None)
    msg = _message("/setup")
    await create_start_handler(wizard)(msg)

    assert DOCKER_DOWN_TEXT in _texts(msg)
    assert all(kb is None for kb in _markups(msg)), "a failed scan offered buttons"
    assert not any("No containers found" in t for t in _texts(msg))
    assert not wizard.is_active(123)  # the middleware stops blocking commands

    # A "Looks Good" button left over from an earlier summary.
    on_complete = AsyncMock()
    cb = _callback("setup:confirm", msg)
    await create_confirm_callback(wizard, on_complete=on_complete)(cb)
    assert cb.answer.call_args.kwargs.get("show_alert") is True
    on_complete.assert_not_awaited()
    assert path.read_text() == before


async def test_failed_scan_after_the_relay_answer_also_refuses(tmp_path):
    wizard = SetupWizard(str(tmp_path / "config.yaml"), _down_docker(), None, "key")
    wizard.start(123)
    msg = _message("192.168.0.190")
    await _connect(wizard, msg)
    await create_relay_callback(wizard)(_callback("setup:relay:on", msg))
    assert DOCKER_DOWN_TEXT in _texts(msg)
    assert _markups(msg)[-1] is None
    assert not (tmp_path / "config.yaml").exists()


async def test_a_real_empty_list_still_offers_confirm(tmp_path):
    wizard = SetupWizard(str(tmp_path / "config.yaml"), _docker(), None, None)
    msg = _message("/setup")
    await create_start_handler(wizard)(msg)
    assert "No containers found." in _texts(msg)
    kb = _markups(msg)[-1]
    assert kb is not None
    assert any(b.callback_data == "setup:confirm" for row in kb.inline_keyboard for b in row)


async def test_factory_client_is_built_per_scan_until_docker_answers(tmp_path):
    attempts = []

    def factory():
        attempts.append(1)
        if len(attempts) == 1:
            raise docker.errors.DockerException("socket not there yet")
        return _docker("plex")

    wizard = SetupWizard(str(tmp_path / "config.yaml"), None, None, None, docker_factory=factory)
    first = _message("/setup")
    await create_start_handler(wizard)(first)
    assert DOCKER_DOWN_TEXT in _texts(first)

    second = _message("/setup")
    await create_start_handler(wizard)(second)
    assert any("plex" in t for t in _texts(second))
    assert len(attempts) == 2
