"""Setup wizard for first-run configuration.

Guides users through Unraid connection, container classification,
and config generation via an interactive Telegram conversation.
"""

import asyncio
import ipaddress
import logging
import os
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Awaitable, Callable, TYPE_CHECKING

import aiohttp
import yaml
from aiogram import BaseMiddleware
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    TelegramObject,
)

from src.config import ConfigWriter
from src.utils.formatting import escape_markdown, fit_callback, resolve_cut_name, safe_reply
from src.services.container_classifier import (
    ContainerClassification,
    ContainerClassifier,
    VALID_CATEGORIES,
)

if TYPE_CHECKING:
    import docker
    from src.services.llm.provider import LLMProvider

logger = logging.getLogger(__name__)

_VALID_HOSTNAME = re.compile(
    r"^[a-zA-Z0-9]([a-zA-Z0-9._-]{0,253}[a-zA-Z0-9])?$"
)

_BLOCKED_NETWORKS = [
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("0.0.0.0/32"),
    ipaddress.ip_network("::1/128"),
]


def _validate_host(host: str) -> str | None:
    """Validate a host string for SSRF safety.

    Returns None if valid, or an error message string if invalid.
    Blocks loopback, link-local (cloud metadata), and malformed inputs.
    Private LAN IPs (10.x, 172.16-31.x, 192.168.x) are allowed since
    Unraid servers typically live on the local network.
    """
    if not host or len(host) > 255:
        return "Invalid hostname (empty or too long)."

    if "://" in host or "/" in host or ":" in host or " " in host:
        return "Enter just the hostname or IP — no scheme, port, or path."

    try:
        addr = ipaddress.ip_address(host)
        for network in _BLOCKED_NETWORKS:
            if addr in network:
                return f"`{host}` is a loopback or link-local address and cannot be used."
        return None
    except ValueError:
        pass

    if not _VALID_HOSTNAME.match(host):
        return f"`{host}` doesn't look like a valid hostname."

    lower = host.lower()
    if lower in ("localhost", "metadata", "metadata.google.internal"):
        return f"`{host}` is a reserved hostname and cannot be used."

    return None


# ---------------------------------------------------------------------------
# State enum
# ---------------------------------------------------------------------------

class WizardState(Enum):
    IDLE = "idle"
    AWAITING_HOST = "awaiting_host"
    CONNECTING = "connecting"
    ASKING_RELAY = "asking_relay"
    REVIEW_CONTAINERS = "review_containers"
    ADJUSTING = "adjusting"
    SAVING = "saving"
    COMPLETE = "complete"


# ---------------------------------------------------------------------------
# Per-user session
# ---------------------------------------------------------------------------

@dataclass
class UnraidProbe:
    """How (and whether) the wizard reached the Unraid API."""

    success: bool
    port: int
    use_ssl: bool
    verify_ssl: bool
    detail: str
    # The server answered and refused the API key: another host won't help.
    key_rejected: bool = False


@dataclass
class WizardSession:
    state: WizardState = WizardState.IDLE
    unraid_host: str | None = None
    unraid_port: int = 80
    unraid_use_ssl: bool = False
    unraid_verify_ssl: bool = True
    classifications: list[ContainerClassification] = field(default_factory=list)
    adjusting_category: str | None = None
    # The user's answer to the relay question; None leaves the config alone.
    unraid_notifications: bool | None = None
    # True only once a container scan got an answer from Docker. Confirm is
    # refused without it, so a failed scan (or a stale "Looks Good" button
    # from an old session) can never save an empty container list.
    scanned: bool = False


class DockerUnavailable(Exception):
    """The container scan got no answer from Docker (not the same as no containers)."""


# ---------------------------------------------------------------------------
# Category display helpers
# ---------------------------------------------------------------------------

_CATEGORY_EMOJI = {
    "priority": "\u2b50",     # star
    "protected": "\U0001f6e1\ufe0f",  # shield
    "watched": "\U0001f440",  # eyes
    "killable": "\U0001f4a5",  # collision
    "ignored": "\U0001f6ab",  # prohibited
}

_CATEGORY_LABELS = {
    "priority": "Priority (never kill)",
    "protected": "Protected (no remote control)",
    "watched": "Watched (monitor logs)",
    "killable": "Killable (can free memory)",
    "ignored": "Ignored (not monitored)",
}

_CATEGORY_DESCRIPTIONS = {
    "priority": "These containers are never killed during memory pressure. Use for critical services like databases and media servers.",
    "protected": "These containers cannot be controlled (restart/stop/pull) via Telegram commands. Use for infrastructure you don't want accidentally disrupted.",
    "watched": "Log output from these containers is monitored for errors and you'll get alerts when problems are detected.",
    "killable": "During critical memory pressure, these containers can be automatically stopped to free RAM. Lowest priority are killed first.",
    "ignored": "These containers are completely hidden from status reports and alerts. Use for utility containers you don't need to monitor.",
}


# ---------------------------------------------------------------------------
# Core state machine
# ---------------------------------------------------------------------------

class SetupWizard:
    """Interactive setup wizard state machine."""

    def __init__(
        self,
        config_path: str,
        docker_client: "docker.DockerClient | None",
        anthropic_client: "LLMProvider | None" = None,
        unraid_api_key: str | None = None,
        docker_factory: "Callable[[], docker.DockerClient] | None" = None,
    ) -> None:
        self._config_path = config_path
        # With a factory the client is built at scan time, so /setup works
        # when Docker was down at boot and has come back since.
        self._docker_client = docker_client
        self._docker_factory = docker_factory
        self._anthropic_client = anthropic_client
        self._unraid_api_key = unraid_api_key
        self._sessions: dict[int, WizardSession] = {}
        self._classifier = ContainerClassifier(provider=anthropic_client)

    # -- session helpers --------------------------------------------------

    def _get_or_create_session(self, user_id: int) -> WizardSession:
        if user_id not in self._sessions:
            self._sessions[user_id] = WizardSession()
        return self._sessions[user_id]

    def get_state(self, user_id: int) -> WizardState:
        session = self._sessions.get(user_id)
        return session.state if session else WizardState.IDLE

    def is_active(self, user_id: int) -> bool:
        state = self.get_state(user_id)
        return state not in (WizardState.IDLE, WizardState.COMPLETE)

    def is_reviewing(self, user_id: int) -> bool:
        """A session with a scanned container list that is not saved yet."""
        session = self._sessions.get(user_id)
        return session is not None and session.scanned and self.is_active(user_id)

    def get_session_data(self, user_id: int) -> WizardSession:
        return self._get_or_create_session(user_id)

    def _active_session_owner(self) -> int | None:
        """Return user_id of active wizard session owner, or None."""
        for uid, session in self._sessions.items():
            if session.state not in (WizardState.IDLE, WizardState.COMPLETE):
                return uid
        return None

    # -- state transitions ------------------------------------------------

    def start(self, user_id: int) -> None:
        # Prevent concurrent wizard sessions that could corrupt config
        active_owner = self._active_session_owner()
        if active_owner is not None and active_owner != user_id:
            raise RuntimeError("Another user is already running the setup wizard")

        session = self._get_or_create_session(user_id)
        if self._unraid_api_key:
            session.state = WizardState.AWAITING_HOST
        else:
            session.state = WizardState.REVIEW_CONTAINERS

    def set_host(self, user_id: int, host: str) -> None:
        session = self._get_or_create_session(user_id)
        session.unraid_host = host
        session.state = WizardState.CONNECTING

    def connection_result(
        self, user_id: int, success: bool, port: int, use_ssl: bool, verify_ssl: bool = True,
    ) -> None:
        session = self._get_or_create_session(user_id)
        if success:
            session.unraid_port = port
            session.unraid_use_ssl = use_ssl
            session.unraid_verify_ssl = verify_ssl
            session.state = WizardState.REVIEW_CONTAINERS
        else:
            session.state = WizardState.AWAITING_HOST

    def ask_relay(self, user_id: int) -> None:
        self._get_or_create_session(user_id).state = WizardState.ASKING_RELAY

    def set_relay(self, user_id: int, enabled: bool) -> None:
        session = self._get_or_create_session(user_id)
        session.unraid_notifications = enabled
        session.state = WizardState.REVIEW_CONTAINERS

    def relay_already_on(self) -> bool:
        """Whether config.yaml already turns the notification relay on.

        Only "on" counts as a choice: every /manage threshold save writes
        ``enabled: false`` back, so an explicit false proves nothing.
        """
        if not os.path.exists(self._config_path):
            return False
        try:
            with open(self._config_path) as f:
                data = yaml.safe_load(f) or {}
        except Exception as e:
            logger.debug(f"Could not read existing relay setting: {e}")
            return False
        unraid = data.get("unraid") if isinstance(data, dict) else None
        notifications = unraid.get("notifications") if isinstance(unraid, dict) else None
        if not isinstance(notifications, dict):
            return False
        return notifications.get("enabled") is True

    def skip_unraid(self, user_id: int) -> None:
        """Go on without the Unraid API; an address already in the config stays."""
        session = self._get_or_create_session(user_id)
        session.unraid_host = None
        session.state = WizardState.REVIEW_CONTAINERS

    def confirm(self, user_id: int) -> None:
        session = self._get_or_create_session(user_id)
        session.state = WizardState.COMPLETE

    def cancel(self, user_id: int) -> None:
        """Reset the wizard back to idle state."""
        if user_id in self._sessions:
            del self._sessions[user_id]

    # -- existing config ---------------------------------------------------

    def get_existing_unraid_config(self) -> tuple[str, int, bool] | None:
        """Read Unraid host/port/ssl from existing config.yaml.

        Returns (host, port, use_ssl) or None if not configured.
        """
        if not os.path.exists(self._config_path):
            return None
        try:
            with open(self._config_path) as f:
                data = yaml.safe_load(f) or {}
            unraid = data.get("unraid", {})
            host = unraid.get("host")
            if not host or host == "your-unraid-ip":
                return None
            port = unraid.get("port", 443)
            use_ssl = unraid.get("use_ssl", True)
            return (host, port, use_ssl)
        except Exception as e:
            logger.debug(f"Could not read existing unraid config: {e}")
            return None

    # -- connection test --------------------------------------------------

    async def test_unraid_connection(self, host: str, api_key: str) -> "UnraidProbe":
        """Find how this server answers, safest way first.

        1. HTTPS with the certificate verified.
        2. HTTPS without verification, only when step 1 failed on the
           certificate (Unraid's default self-signed one). Saved as
           verify_ssl: false and said so.
        3. Plain HTTP on 80, only when HTTPS is not served at all. The API
           key then crosses the LAN unencrypted, and the wizard says that too.

        A reply only counts when GraphQL returns data: an invalid key comes
        back as HTTP 200 with an ``errors`` list. A rejected key over HTTPS
        stops the probe rather than resending the key over plain HTTP.
        """
        import ssl as ssl_module

        unverified = ssl_module.create_default_context()
        unverified.check_hostname = False
        unverified.verify_mode = ssl_module.CERT_NONE

        async def attempt(port: int, use_ssl: bool, ssl_arg: Any) -> tuple[str, str]:
            """("ok"|"rejected"|"cert"|"unreachable", detail)."""
            scheme = "https" if use_ssl else "http"
            url = f"{scheme}://{host}:{port}/graphql"
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.post(
                        url,
                        headers={
                            "x-api-key": api_key,
                            "Content-Type": "application/json",
                            "apollo-require-preflight": "true",
                        },
                        json={"query": "{ info { os { hostname } } }"},
                        timeout=aiohttp.ClientTimeout(total=10),
                        ssl=ssl_arg,
                    ) as resp:
                        logger.info(f"Unraid connection test {url} -> status {resp.status}")
                        if resp.status in (401, 403):
                            return "rejected", "the API key was rejected"
                        if resp.status >= 400:
                            return "unreachable", f"HTTP {resp.status}"
                        try:
                            body = await resp.json(content_type=None)
                        except Exception:
                            return "unreachable", "the reply was not GraphQL"
                        if not isinstance(body, dict):
                            return "unreachable", "the reply was not GraphQL"
                        errors = body.get("errors")
                        if errors:
                            first = errors[0] if isinstance(errors, list) and errors else errors
                            message = first.get("message") if isinstance(first, dict) else str(first)
                            return "rejected", f"Unraid said: {str(message)[:200]}"
                        if not isinstance(body.get("data"), dict) or not body["data"].get("info"):
                            return "unreachable", "the reply had no server info"
                        return "ok", ""
            except (aiohttp.ClientConnectorCertificateError, ssl_module.SSLCertVerificationError) as e:
                logger.info(f"Unraid connection test {url}: certificate not trusted ({e})")
                return "cert", "certificate not trusted"
            except Exception as e:
                logger.info(f"Unraid connection test {url} failed: {e}")
                return "unreachable", str(e)[:200] or type(e).__name__

        outcome, detail = await attempt(443, True, None)
        if outcome == "ok":
            return UnraidProbe(True, 443, True, True, "")
        if outcome == "rejected":
            return UnraidProbe(False, 443, True, True, detail, key_rejected=True)
        if outcome == "cert":
            outcome, detail = await attempt(443, True, unverified)
            if outcome == "ok":
                return UnraidProbe(
                    True, 443, True, False,
                    "HTTPS with a self-signed certificate, so it is not verified "
                    "(saved as verify_ssl: false).",
                )
            if outcome == "rejected":
                return UnraidProbe(False, 443, True, False, detail, key_rejected=True)

        outcome, http_detail = await attempt(80, False, False)
        if outcome == "ok":
            return UnraidProbe(
                True, 80, False, True,
                "⚠️ Plain HTTP: HTTPS is not available, so the API key travels "
                "unencrypted on your network. Enable SSL in Unraid to fix this.",
            )
        rejected = outcome == "rejected"
        return UnraidProbe(
            False, 0, False, True, http_detail if rejected else detail, key_rejected=rejected,
        )

    # -- docker containers ------------------------------------------------

    def get_docker_containers(self) -> list[tuple[str, str, str]]:
        """List all Docker containers as (name, image, status).

        Raises:
            DockerUnavailable: Docker did not answer. An empty list means it
                answered and has no containers; the two must never look alike,
                or confirming a failed scan wipes the watched containers.
        """
        try:
            client = self._docker_client
            if client is None:
                if self._docker_factory is None:
                    raise DockerUnavailable("no Docker client")
                client = self._docker_factory()
                self._docker_client = client
            containers = client.containers.list(all=True)
            results: list[tuple[str, str, str]] = []
            for c in containers:
                name = c.name or ""
                try:
                    img = c.image
                    if img is not None:
                        image_tags = img.tags
                        image = image_tags[0] if image_tags else str(img.id)[:20]
                    else:
                        image = c.attrs.get("Config", {}).get("Image", "unknown")
                except Exception:
                    image = c.attrs.get("Config", {}).get("Image", "unknown")
                status = c.status
                results.append((name, image, status))
            return results
        except Exception as e:
            logger.error(f"Failed to list Docker containers: {e}")
            if self._docker_factory is not None:
                # Rebuilt on the next scan, in case the socket came back.
                self._docker_client = None
            raise DockerUnavailable(str(e)) from e

    # -- classification ---------------------------------------------------

    def _read_existing_categories(self) -> dict[str, set[str]] | None:
        """Read container categories from existing config.yaml.

        Returns a dict mapping container name -> set of categories,
        or None if no config exists.
        """
        if not os.path.exists(self._config_path):
            return None
        try:
            with open(self._config_path) as f:
                data = yaml.safe_load(f) or {}
        except Exception:
            return None

        result: dict[str, set[str]] = {}
        # Map config keys to category names
        category_keys = {
            "protected_containers": "protected",
            "ignored_containers": "ignored",
        }
        for key, cat in category_keys.items():
            for name in data.get(key, []) or []:
                result.setdefault(name, set()).add(cat)

        log_watching = data.get("log_watching", {}) or {}
        for name in log_watching.get("containers", []) or []:
            result.setdefault(name, set()).add("watched")

        mem_mgmt = data.get("memory_management", {}) or {}
        for name in mem_mgmt.get("priority_containers", []) or []:
            result.setdefault(name, set()).add("priority")
        for name in mem_mgmt.get("killable_containers", []) or []:
            result.setdefault(name, set()).add("killable")

        return result if result else None

    async def classify_containers(
        self, user_id: int
    ) -> list[ContainerClassification]:
        """Fetch and classify containers, storing results in session.

        Raises:
            DockerUnavailable: the scan failed; the session is left unscanned.
        """
        session = self._get_or_create_session(user_id)
        session.scanned = False
        containers = await asyncio.to_thread(self.get_docker_containers)

        # On re-run, use existing config categories instead of re-classifying
        existing = self._read_existing_categories()
        if existing:
            classifications = []
            for name, image, _status in containers:
                cats = existing.get(name, set())
                classifications.append(
                    ContainerClassification(
                        name=name,
                        image=image,
                        categories=cats,
                    )
                )
        else:
            classifications = await self._classifier.classify_all(containers)

        session.classifications = classifications
        session.scanned = True
        return classifications

    # -- config save ------------------------------------------------------

    def save_config(self, user_id: int, merge: bool = False) -> None:
        """Save wizard results to config.yaml."""
        session = self._get_or_create_session(user_id)
        classifications = session.classifications

        # Extract containers per category
        watched: list[str] = []
        protected: list[str] = []
        ignored: list[str] = []
        priority: list[str] = []
        killable: list[str] = []

        for c in classifications:
            if "watched" in c.categories:
                watched.append(c.name)
            if "protected" in c.categories:
                protected.append(c.name)
            if "ignored" in c.categories:
                ignored.append(c.name)
            if "priority" in c.categories:
                priority.append(c.name)
            # A classifier can tag one container both ways; never-kill wins.
            if "killable" in c.categories and not c.categories & {"priority", "protected"}:
                killable.append(c.name)

        writer = ConfigWriter(self._config_path)
        if merge:
            writer.merge(
                unraid_host=session.unraid_host,
                unraid_port=session.unraid_port,
                unraid_use_ssl=session.unraid_use_ssl,
                unraid_verify_ssl=session.unraid_verify_ssl,
                watched_containers=watched,
                protected_containers=protected,
                ignored_containers=ignored,
                priority_containers=priority,
                killable_containers=killable,
                skip_unraid=session.unraid_host is None,
                unraid_notifications=session.unraid_notifications,
            )
        else:
            writer.write(
                unraid_host=session.unraid_host,
                unraid_port=session.unraid_port,
                unraid_use_ssl=session.unraid_use_ssl,
                unraid_verify_ssl=session.unraid_verify_ssl,
                watched_containers=watched,
                protected_containers=protected,
                ignored_containers=ignored,
                priority_containers=priority,
                killable_containers=killable,
                unraid_notifications=session.unraid_notifications,
            )


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------

def format_classification_summary(
    classifications: list[ContainerClassification],
) -> str:
    """Format a grouped summary message with emoji."""
    if not classifications:
        return "No containers found."

    # Group containers by category, tracking AI-suggested ones
    groups: dict[str, list[str]] = {cat: [] for cat in VALID_CATEGORIES}
    ai_names: set[str] = set()
    uncategorised: list[str] = []

    for c in classifications:
        if c.ai_suggested:
            ai_names.add(c.name)
        if not c.categories:
            uncategorised.append(c.name)
        else:
            for cat in c.categories:
                if cat in groups:
                    groups[cat].append(c.name)

    has_ai = bool(ai_names)
    lines: list[str] = ["*Container Classifications*\n"]
    for cat in ["priority", "protected", "watched", "killable", "ignored"]:
        names = groups.get(cat, [])
        if not names:
            continue
        emoji = _CATEGORY_EMOJI.get(cat, "")
        label = _CATEGORY_LABELS.get(cat, cat)
        lines.append(f"{emoji} *{label}*")
        for name in sorted(names):
            suffix = " \\*" if name in ai_names else ""
            lines.append(f"  - {escape_markdown(name)}{suffix}")
        lines.append("")

    if uncategorised:
        lines.append("*Uncategorised*")
        for name in sorted(uncategorised):
            suffix = " \\*" if name in ai_names else ""
            lines.append(f"  - {escape_markdown(name)}{suffix}")
        lines.append("")

    if has_ai:
        lines.append("_\\* = AI-suggested classification_")

    return "\n".join(lines)


def build_summary_keyboard() -> InlineKeyboardMarkup:
    """Build inline keyboard with Adjust buttons per category + Looks Good."""
    buttons: list[list[InlineKeyboardButton]] = []

    for cat in ["priority", "protected", "watched", "killable", "ignored"]:
        emoji = _CATEGORY_EMOJI.get(cat, "")
        label = cat.capitalize()
        buttons.append([
            InlineKeyboardButton(
                text=f"{emoji} Adjust {label}",
                callback_data=f"setup:adjust:{cat}",
            )
        ])

    buttons.append([
        InlineKeyboardButton(
            text="\u2705 Looks Good",
            callback_data="setup:confirm",
        )
    ])

    return InlineKeyboardMarkup(inline_keyboard=buttons)


def build_adjust_keyboard(
    classifications: list[ContainerClassification],
    category: str,
) -> InlineKeyboardMarkup:
    """Build a toggle keyboard for a category.

    Each container shows whether it is currently in the category.
    """
    buttons: list[list[InlineKeyboardButton]] = []

    for c in sorted(classifications, key=lambda x: x.name):
        in_cat = category in c.categories
        mark = "\u2705" if in_cat else "\u274c"
        buttons.append([
            InlineKeyboardButton(
                text=f"{mark} {c.name}",
                callback_data=fit_callback(f"setup:toggle:{category}:", c.name),
            )
        ])

    buttons.append([
        InlineKeyboardButton(
            text="\u2b05\ufe0f Done",
            callback_data="setup:adjust_done",
        )
    ])

    return InlineKeyboardMarkup(inline_keyboard=buttons)


RELAY_QUESTION = (
    "🔔 *Forward Unraid's own warnings?* Recommended.\n\n"
    "Unraid raises its own notifications for SMART disk errors, docker.img "
    "filling up and parity errors. I can pass the warnings and alerts on here.\n\n"
    "_You can change this later in /manage → Features._"
)

DOCKER_DOWN_TEXT = (
    "⚠️ Docker is not answering, so I can't list your containers.\n\n"
    "Nothing was saved. Run /setup again once Docker is back."
)


def build_relay_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Yes, forward them", callback_data="setup:relay:on"),
        InlineKeyboardButton(text="No thanks", callback_data="setup:relay:off"),
    ]])


SETUP_EXPIRED_TEXT = "This setup message has expired. Send /setup to change categories."


def build_skip_unraid_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="⏭ Skip Unraid for now", callback_data="setup:skip_unraid"),
    ]])


def _connection_help(probe: UnraidProbe) -> str:
    """What to do about a failed probe. The address is not always the problem."""
    if probe.key_rejected:
        return (
            "The server answered, so the address is right. Check `UNRAID_API_KEY` in the "
            "container's settings, then restart the bot. Or skip Unraid and set up your "
            "containers now."
        )
    return (
        "Send the IP or hostname again (e.g. `192.168.0.190`). If it is right, check that "
        "the Unraid API is turned on in Settings → Management Access. Or skip Unraid and "
        "set up your containers now."
    )


async def _scan_and_show(wizard: SetupWizard, user_id: int, message: Message) -> None:
    """Scan containers and show the summary, or refuse when Docker is down.

    A failed scan ends the session and offers no Confirm button: confirming
    it used to save an empty container list over the user's config.
    """
    try:
        classifications = await wizard.classify_containers(user_id)
    except DockerUnavailable:
        wizard.cancel(user_id)
        await safe_reply(message, DOCKER_DOWN_TEXT)
        return
    summary = format_classification_summary(classifications)
    await safe_reply(message, summary, reply_markup=build_summary_keyboard())


async def _after_unraid_connected(
    wizard: SetupWizard, user_id: int, message: Message, connected: str,
) -> None:
    """Ask the relay question unless the config already has the relay on."""
    if wizard.relay_already_on():
        await message.answer(f"{connected}\n\nNow scanning Docker containers...")
        await _scan_and_show(wizard, user_id, message)
        return
    await message.answer(connected)
    wizard.ask_relay(user_id)
    await safe_reply(message, RELAY_QUESTION, reply_markup=build_relay_keyboard())


# ---------------------------------------------------------------------------
# Telegram handler factories
# ---------------------------------------------------------------------------

def create_start_handler(
    wizard: SetupWizard,
) -> Callable[[Message], Awaitable[None]]:
    """Handle /start and /setup commands -- begins the wizard."""

    async def handler(message: Message) -> None:
        if not message.from_user:
            return
        user_id = message.from_user.id

        try:
            wizard.start(user_id)
        except RuntimeError as e:
            await message.answer(f"⚠️ {e}")
            return
        state = wizard.get_state(user_id)

        welcome = (
            "Welcome to the Unraid Monitor Bot setup wizard!\n\n"
            "I'll help you configure monitoring for your Docker containers"
        )

        if state == WizardState.AWAITING_HOST:
            # Check if there's an existing Unraid config we can reuse
            existing = wizard.get_existing_unraid_config()
            if existing:
                host = existing[0]
                welcome += " and Unraid server.\n\n"
                welcome += f"Testing existing connection to `{host}`..."
                await safe_reply(message, welcome)

                api_key = wizard._unraid_api_key or ""
                probe = await wizard.test_unraid_connection(host, api_key)

                if probe.success:
                    # Save what the probe proved works. The old settings may
                    # differ (verify_ssl: true where only an unverified
                    # certificate answered), and runtime would then fail.
                    wizard.set_host(user_id, host)
                    wizard.connection_result(
                        user_id, True, probe.port, probe.use_ssl, probe.verify_ssl,
                    )
                    scheme = "HTTPS" if probe.use_ssl else "HTTP"
                    note = f"\n{probe.detail}" if probe.detail else ""
                    await _after_unraid_connected(
                        wizard, user_id, message,
                        f"Connected to Unraid via {scheme} on port {probe.port}.{note}",
                    )
                    return

                # Connection failed - fall through to ask for IP
                await safe_reply(
                    message,
                    f"Could not connect to `{host}`: {escape_markdown(probe.detail)}\n\n"
                    f"{_connection_help(probe)}",
                    parse_mode="Markdown",
                    reply_markup=build_skip_unraid_keyboard(),
                )
            else:
                welcome += " and Unraid server.\n\n"
                welcome += (
                    "First, let's connect to your Unraid server.\n"
                    "Please enter your Unraid server IP or hostname "
                    "(e.g. `192.168.0.190`):"
                )
                await safe_reply(message, welcome)
        else:
            welcome += ".\n\n"
            welcome += "Scanning Docker containers..."
            await message.answer(welcome)
            await _scan_and_show(wizard, user_id, message)

    return handler


SETUP_HELP_NOT_STARTED = (
    "👋 *Setup needed*\n\n"
    "The bot isn't configured yet, so the monitoring commands are not available. "
    "Send /start to scan your containers and choose what to watch. "
    "It takes a minute.\n\n"
    "The full command list appears in /help once setup is saved."
)

SETUP_HELP_IN_PROGRESS = (
    "⚙️ *Setup in progress*\n\n"
    "Answer the setup messages above: tap their buttons, or type your Unraid "
    "host when asked. /cancel stops the wizard and /setup starts it over.\n\n"
    "The full command list appears in /help once setup is saved."
)


def create_setup_help_handler(
    wizard: SetupWizard,
) -> Callable[[Message], Awaitable[None]]:
    """Answer /help, and any other command, before the first setup is saved.

    First run registers only the wizard's handlers, so /help (which the
    wizard itself recommends) used to get no reply at all.
    """

    async def handler(message: Message) -> None:
        user_id = message.from_user.id if message.from_user else 0
        text = SETUP_HELP_IN_PROGRESS if wizard.is_active(user_id) else SETUP_HELP_NOT_STARTED
        await safe_reply(message, text)

    return handler


def create_cancel_handler(
    wizard: SetupWizard,
) -> Callable[[Message], Awaitable[None]]:
    """Handle /cancel command -- exits the wizard."""

    async def handler(message: Message) -> None:
        if not message.from_user:
            return
        user_id = message.from_user.id

        if not wizard.is_active(user_id):
            await message.answer("No setup wizard is active.")
            return

        wizard.cancel(user_id)
        await message.answer(
            "Setup wizard cancelled. Use /setup to start again."
        )

    return handler


def create_host_handler(
    wizard: SetupWizard,
) -> Callable[[Message], Awaitable[None]]:
    """Handle host text input during AWAITING_HOST state."""

    async def handler(message: Message) -> None:
        if not message.from_user or not message.text:
            return
        user_id = message.from_user.id
        host = message.text.strip()

        error = _validate_host(host)
        if error:
            await safe_reply(
                message, f"{error}\n\nPlease enter a valid Unraid server IP or hostname:"
            )
            return

        wizard.set_host(user_id, host)

        await safe_reply(message, f"Testing connection to `{host}`...")

        api_key = wizard._unraid_api_key or ""
        probe = await wizard.test_unraid_connection(host, api_key)

        wizard.connection_result(
            user_id, probe.success, probe.port, probe.use_ssl, probe.verify_ssl,
        )

        if probe.success:
            scheme = "HTTPS" if probe.use_ssl else "HTTP"
            note = f"\n{probe.detail}" if probe.detail else ""
            await _after_unraid_connected(
                wizard, user_id, message,
                f"Connected to Unraid via {scheme} on port {probe.port}.{note}",
            )
        else:
            await safe_reply(
                message,
                f"Could not connect to `{host}`: {escape_markdown(probe.detail)}\n\n"
                f"{_connection_help(probe)}",
                parse_mode="Markdown",
                reply_markup=build_skip_unraid_keyboard(),
            )

    return handler


def create_confirm_callback(
    wizard: SetupWizard,
    on_complete: Callable[[], Awaitable[None]] | None = None,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Handle 'Looks Good' button -- saves config and completes wizard."""

    async def handler(callback: CallbackQuery) -> None:
        if not callback.from_user:
            return
        user_id = callback.from_user.id

        if not wizard.get_session_data(user_id).scanned:
            # No container list from Docker in this session: saving would
            # write empty roles over the config.
            await callback.answer(
                "Nothing to save: the container scan did not finish. Run /setup again.",
                show_alert=True,
            )
            return

        await callback.answer("Saving configuration...")

        merge = os.path.exists(wizard._config_path)
        wizard.save_config(user_id, merge=merge)
        wizard.confirm(user_id)

        mode_label = "merged with existing" if merge else "saved"
        if callback.message:
            await callback.message.answer(
                f"Setup complete! Your configuration has been {mode_label}.\n\n"
                "The bot is now monitoring your containers. "
                "Use /help to see available commands."
            )

        if on_complete:
            await on_complete()

    return handler


def create_relay_callback(
    wizard: SetupWizard,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Handle ``setup:relay:on|off``, then scan containers."""

    async def handler(callback: CallbackQuery) -> None:
        if not callback.from_user or not callback.data:
            return
        user_id = callback.from_user.id
        if wizard.get_state(user_id) != WizardState.ASKING_RELAY:
            await callback.answer("This question has expired. Run /setup again.")
            return
        enabled = callback.data == "setup:relay:on"
        wizard.set_relay(user_id, enabled)
        await callback.answer("Forwarding on" if enabled else "Forwarding off")
        if not isinstance(callback.message, Message):
            return
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception as e:
            logger.debug(f"Could not remove the relay buttons: {e}")
        answer = (
            "✅ Unraid's warnings will be forwarded here."
            if enabled else "Unraid's warnings will not be forwarded."
        )
        await callback.message.answer(f"{answer}\n\nNow scanning Docker containers...")
        await _scan_and_show(wizard, user_id, callback.message)

    return handler


def create_skip_unraid_callback(
    wizard: SetupWizard,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Handle ``setup:skip_unraid``: container monitoring without the Unraid API."""

    async def handler(callback: CallbackQuery) -> None:
        if not callback.from_user:
            return
        user_id = callback.from_user.id
        if wizard.get_state(user_id) != WizardState.AWAITING_HOST:
            await callback.answer("This question has expired. Run /setup again.")
            return
        wizard.skip_unraid(user_id)
        await callback.answer("Skipping Unraid")
        if not isinstance(callback.message, Message):
            return
        await callback.message.answer(
            "Unraid skipped. Run /setup again when you want to connect it.\n\n"
            "Now scanning Docker containers..."
        )
        await _scan_and_show(wizard, user_id, callback.message)

    return handler


def create_toggle_callback(
    wizard: SetupWizard,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Handle container toggle buttons within an Adjust view."""

    async def handler(callback: CallbackQuery) -> None:
        if not callback.from_user or not callback.data:
            return
        user_id = callback.from_user.id

        # Parse callback_data: setup:toggle:<category>:<container_name>
        parts = callback.data.split(":", 3)
        if len(parts) < 4:
            await callback.answer("Invalid toggle data")
            return

        category = parts[2]
        container_name = parts[3]

        if not wizard.is_reviewing(user_id):
            await callback.answer(SETUP_EXPIRED_TEXT, show_alert=True)
            return
        session = wizard.get_session_data(user_id)
        container_name = resolve_cut_name(
            container_name, [c.name for c in session.classifications]
        ) or container_name
        target = None
        for c in session.classifications:
            if c.name == container_name:
                target = c
                break

        if target is None:
            await callback.answer("Container not found")
            return

        # Toggle the category
        never_kill = {"priority", "protected"}
        if category in target.categories:
            target.categories.discard(category)
            await callback.answer(f"Removed {container_name} from {category}")
        elif category == "killable" and target.categories & never_kill:
            clash = sorted(target.categories & never_kill)[0]
            await callback.answer(
                f"{container_name} is {clash}, so it can't be killable. Remove it from {clash} first.",
                show_alert=True,
            )
            return
        elif category in never_kill and "killable" in target.categories:
            await callback.answer(
                f"{container_name} is killable. Remove it from killable first.",
                show_alert=True,
            )
            return
        else:
            # Handle conflicts: ignored <-> watched are mutually exclusive
            if category == "ignored" and "watched" in target.categories:
                target.categories.discard("watched")
            elif category == "watched" and "ignored" in target.categories:
                target.categories.discard("ignored")
            target.categories.add(category)
            await callback.answer(f"Added {container_name} to {category}")

        # Refresh the keyboard
        keyboard = build_adjust_keyboard(session.classifications, category)
        if isinstance(callback.message, Message):
            try:
                await callback.message.edit_reply_markup(reply_markup=keyboard)
            except Exception:
                # Message might not be editable
                pass

    return handler


def create_adjust_callback(
    wizard: SetupWizard,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Handle 'Adjust <category>' buttons."""

    async def handler(callback: CallbackQuery) -> None:
        if not callback.from_user or not callback.data:
            return
        user_id = callback.from_user.id

        # Parse callback_data: setup:adjust:<category>
        parts = callback.data.split(":", 2)
        if len(parts) < 3:
            await callback.answer("Invalid adjust data")
            return

        category = parts[2]
        if not wizard.is_reviewing(user_id):
            # The summary stays in the chat after setup. Opening a session
            # from it blocked every other command until /cancel.
            await callback.answer(SETUP_EXPIRED_TEXT, show_alert=True)
            return
        session = wizard.get_session_data(user_id)
        session.adjusting_category = category
        session.state = WizardState.ADJUSTING

        emoji = _CATEGORY_EMOJI.get(category, "")
        label = _CATEGORY_LABELS.get(category, category)
        desc = _CATEGORY_DESCRIPTIONS.get(category, "")
        keyboard = build_adjust_keyboard(session.classifications, category)

        await callback.answer()
        if isinstance(callback.message, Message):
            await safe_reply(
                callback.message,
                f"{emoji} *{label}*\n_{desc}_\n\n"
                "Tap a container to toggle it in/out of this category:",
                reply_markup=keyboard,
            )

    return handler


def create_adjust_done_callback(
    wizard: SetupWizard,
) -> Callable[[CallbackQuery], Awaitable[None]]:
    """Handle 'Done' button -- returns to summary view."""

    async def handler(callback: CallbackQuery) -> None:
        if not callback.from_user:
            return
        user_id = callback.from_user.id

        if not wizard.is_reviewing(user_id):
            await callback.answer(SETUP_EXPIRED_TEXT, show_alert=True)
            return
        session = wizard.get_session_data(user_id)
        session.state = WizardState.REVIEW_CONTAINERS
        session.adjusting_category = None

        summary = format_classification_summary(session.classifications)
        keyboard = build_summary_keyboard()

        await callback.answer()
        if isinstance(callback.message, Message):
            await safe_reply(callback.message, summary, reply_markup=keyboard)

    return handler


# ---------------------------------------------------------------------------
# Setup mode middleware
# ---------------------------------------------------------------------------

class SetupModeMiddleware(BaseMiddleware):
    """Block non-wizard commands while setup is active.

    Allows /help and /setup through. Callback queries always pass through
    (for wizard buttons).
    """

    _ALLOWED_COMMANDS = {"/help", "/setup", "/cancel"}

    def __init__(self, wizard: SetupWizard) -> None:
        self._wizard = wizard
        super().__init__()

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        # Always let callback queries through (inline buttons)
        if isinstance(event, CallbackQuery):
            return await handler(event, data)

        # Only intercept Message events
        if not isinstance(event, Message):
            return await handler(event, data)

        user_id = event.from_user.id if event.from_user else 0

        if not self._wizard.is_active(user_id):
            return await handler(event, data)

        # Allow whitelisted commands through
        text = (event.text or "").strip()
        for cmd in self._ALLOWED_COMMANDS:
            if text == cmd or text.startswith(cmd + " "):
                return await handler(event, data)

        # During wizard, let non-command text through (for host input etc.)
        if not text.startswith("/"):
            return await handler(event, data)

        # Block other commands during setup
        await event.answer(
            "Setup is in progress, so other commands wait until it is done.\n"
            "Finish it with the buttons above, or send /cancel to leave it."
        )
        return None
