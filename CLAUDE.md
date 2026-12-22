# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Unraid Server Monitor Bot: a Docker-based Telegram bot that watches Docker containers (events, logs, resources), Unraid server health (CPU, memory, disks, array, cache pools) and a UPS over NUT, and alerts with quick-action buttons. Optional AI (Anthropic, OpenAI, Ollama) adds diagnostics and natural-language chat; everything else works without it.

`docs/architecture.md` holds the invariants behind each subsystem and the bug each one answers. The house rules below link to it. **Read the section for an area before changing that area.**

**The version string lives in two places**, `pyproject.toml` and `src/__init__.py`, bumped together; `tests/test_version.py` guards drift. Production reads `src.__version__` (through `BOT_VERSION` in `src/bot/health_command.py`) because the package is not installed in the image. Each release also gets a `WHATS_NEW` entry in `src/constants.py`, shown once at startup, and a "What's New" section in the README.

## Commands

```bash
# Run the application
uv run python -m src.main

# Run tests (uses pytest-asyncio with auto mode, configured in pyproject.toml)
uv run pytest tests/
uv run pytest tests/test_<module>.py
uv run pytest tests/test_<module>.py -k "test_name"
uv run pytest --cov=src tests/

# Type checking (strict mode, Python 3.11)
uv run mypy src/

# Linting (line-length 100, target py311)
uv run ruff check src/

# Docker, local build only (releases are built by CI from a tag; target is linux/amd64)
docker buildx build --platform linux/amd64 -t unraidmonitorbot:dev --load .
docker-compose up -d
```

## House Rules

Each rule records a bug that shipped once. The names, edge cases and reasoning are in the linked section.

- **Delivery state follows what Telegram accepted.** `send_*` returns `True` only when a chat received the alert. Commit dedup, cooldown and episode state only on `True`; event-driven producers hold bounded pending sets for `DockerEventMonitor`'s 30s reconcile pass, and the first failed send ends the pass. [Alert delivery](docs/architecture.md#alert-delivery-and-retries)
- **Every proactive send passes `loudness=`**, chosen by the producer from facts (`tests/test_loudness.py` enforces it), and server, array, UPS, availability and relay headlines pass `severity=`. Container headlines stay fixed for reply extraction. [Loudness](docs/architecture.md#loudness-and-severity)
- **One alert per episode**: one alert, a reminder every 6h, one recovery once the reading is under `threshold * 0.9`. A monitor muted mid-episode re-arms on its first unmuted poll. [Episodes](docs/architecture.md#episodes-and-state-transitions)
- **Every monitor state handles both directions, and shared limiters need distinct keys** (`name:crash`, `name:metric`). Test sequences (critical, kill, decline, critical again), not single steps. [Episodes](docs/architecture.md#episodes-and-state-transitions)
- **A reply arrives with the formatting stripped.** Match a replied-to alert on its rendered text through `extract_alert_container()`, anchored to the line start, with the label's colon and real case. [Replies](docs/architecture.md#replies-to-alerts)
- **A Docker health event carries its status in the Action** (`health_status: unhealthy`). Parse with `split_event_action()` and feed tests the real wire shape through `_event_loop`. The unhealthy ledger maps name to container ID and records only delivered alerts. [Health events](docs/architecture.md#docker-health-events-and-the-unhealthy-ledger)
- **A Docker that does not answer is not "nothing running".** `connect()` reads the whole snapshot before it changes any state; the offline census and `last_alive` read Docker only while `_docker_answering()`; the wizard's scan raises `DockerUnavailable` rather than returning an empty list. [Docker connection](docs/architecture.md#docker-connection), [Setup wizard](docs/architecture.md#setup-wizard)
- **A disk status needs its parity context.** `DISK_INVALID` during a parity write is a rebuild, not a fault (`parity_writing()`); `DISK_NP` is an empty slot and never alerts. A cache pool is its device name minus the slot number. [Disks](docs/architecture.md#disks-parity-and-cache-pools)
- **CPU percentages are summed across cores**, so anything that renders or bounds one needs the core count. [CPU](docs/architecture.md#cpu-percentages)
- **A rendered button needs a handler registered under the same conditions.** Threshold buttons key on the alert's `kind=`, never its title, and good news carries no buttons. [Buttons](docs/architecture.md#buttons-and-callback-data)
- **Destructive quick actions confirm**, the same as the commands, and never-kill beats killable when the memory monitor picks a target. [Buttons](docs/architecture.md#buttons-and-callback-data), [Memory pressure](docs/architecture.md#memory-pressure)
- **Model output is data, never code or authority.** AI-proposed ignores are literal substrings, NL tool arguments are checked against the schema, one container action per message reaches confirmation, and credentials go through `redact_secrets()`. [Model output](docs/architecture.md#model-output-and-redaction)
- **A regex ignore never runs in the bot's own process.** It runs in the `RegexWorker` child under a 0.5s limit per search. [Regex ignores](docs/architecture.md#regex-ignores)
- **`/pull` never deletes the original until the replacement has stayed up**, and the original's restart policy is `no` while it waits aside. Tests use the stateful fake daemon in `tests/test_pull_recreate_safety.py`. [Pull](docs/architecture.md#pull-and-recreate)
- **Background tasks report their death.** Pass `monitor=False` for a task that is not a monitor and `idle=` for one that can be watching nothing. [Background tasks](docs/architecture.md#background-tasks)
- **Data files go through `src/utils/json_store.py`** (`atomic_write_json()`, `load_json()`); never `json.dump` into `data/`. [Data files](docs/architecture.md#data-files)

## Releases and the Container

- **Releases are tag-driven.** Pushing `vX.Y.Z` runs `.github/workflows/release.yml`, which refuses unless the tag equals both version strings, then pushes `:vX.Y.Z` and `:latest` for linux/amd64 using the `DOCKERHUB_USERNAME`/`DOCKERHUB_TOKEN` secrets. Do not push images by hand.
- **`requirements.txt` is generated, never hand-edited.** It is `uv export --frozen --no-dev --extra ai --format requirements-txt --no-emit-project -o requirements.txt` with hashes, and the Dockerfile installs it with `--require-hashes --no-deps`. Change dependencies in `pyproject.toml`, run `uv lock`, then re-export; CI fails while the committed file differs from the lock, and pip-audits it.
- **Dependabot** bumps the SHA-pinned workflow actions, the uv lock and the base image's digest. Some of its uv PRs edit only `requirements.txt`, which fails CI's lock check; take those through `uv lock --upgrade-package <name>` and the export line instead. Python minor and major bumps of the base image are ignored in `.github/dependabot.yml`: aiogram caps Python below 3.15, and mypy and ruff target 3.11.
- The container runs as non-root via `entrypoint.sh`. `PUID`/`PGID` set the runtime user (default 99:100, Unraid's `nobody:users`); `gosu` drops from root to `appuser` after fixing directory ownership; umask 0022 leaves config and data files writable by their owner only; a failed `usermod`/`groupmod` stops the container with the reason. The entrypoint reads the Docker socket's GID with `stat` and adds `appuser` to that group, so hosts whose docker group is not 281 work.
- Base image `python:3.11-slim`, pinned by SHA digest in the Dockerfile.

## Codebase Structure Index

The file map below provides instant orientation. For detailed export signatures and dependencies, read the relevant `.claude/structure/*.yaml` file for the directory you're working in (files: alerts.yaml, bot.yaml, llm.yaml, monitors.yaml, nut.yaml, root.yaml, services.yaml, unraid.yaml, utils.yaml).

After adding, removing, or renaming source files or public classes/functions, update both the file map below and the relevant structure YAML file.

### File Map

<!-- One line per source file: relative path - brief description -->

# Root
src/main.py - Entry point, signal handling, wizard setup (delegates to startup.py), build_wizard_provider()
src/startup.py - start_monitoring() orchestrator, provider/monitor initialization
src/alert_proxy.py - AlertManagerProxy for multi-user alert delivery with queuing
src/background.py - _BackgroundTasks tracker for graceful shutdown of monitors; liveness for the heartbeat (add_task idle=)
src/restart.py - restart_bot() graceful in-place process restart via os.execv (applies config that needs a fresh start); closes the regex worker first
src/monitor_callbacks.py - Factory functions for monitor alert/mute callbacks; LogErrorAlerts (rate-limited log-error alerts with retry of undelivered ones)
src/constants.py - Named constants for all configuration defaults and thresholds
src/config.py - Settings, configuration loading, YAML parsing, ConfigWriter
src/models.py - ContainerInfo dataclass for Docker container state
src/state.py - ContainerStateManager for thread-safe container state tracking

# Alerts
src/alerts/manager.py - AlertManager, AlertSender protocol, ChatIdStore
src/alerts/loudness.py - Loudness (SILENT/NORMAL/URGENT), QuietHours window, disable_notification()
src/alerts/severity.py - Severity mark for server/array/UPS/relay headlines, headline(), bold_markdown()
src/alerts/episodes.py - EpisodeTracker (one alert, 6h reminder, one recovery per problem), Notice, recovery_line()
src/alerts/rate_limiter.py - RateLimiter for deduplicating container alerts
src/alerts/mute_manager.py - MuteManager for temporary container alert mutes
src/alerts/server_mute_manager.py - ServerMuteManager, the one mute store for system/array/UPS alerts (imports legacy array_mutes.json once)
src/alerts/base_mute_manager.py - BaseMuteManager with JSON persistence for mutes
src/alerts/ignore_manager.py - IgnoreManager for ignoring regex patterns in logs
src/alerts/regex_worker.py - RegexWorker: regex ignores searched in a stdlib-only child process with a hard time limit (killed, reaped and replaced on overrun; closed before os.execv)
src/alerts/recent_errors.py - RecentErrorsBuffer for tracking recent container errors

# Analysis
src/analysis/pattern_analyzer.py - AI-powered pattern generation for ignores

# LLM Providers
src/services/llm/provider.py - LLMProvider protocol, LLMResponse, ToolCall, ModelInfo
src/services/llm/anthropic_provider.py - Anthropic Claude provider (tool use, prompt caching)
src/services/llm/openai_provider.py - OpenAI GPT provider (function calling translation)
src/services/llm/ollama_provider.py - Ollama local provider with model discovery
src/services/llm/registry.py - ProviderRegistry for model selection and per-feature overrides

# Bot
src/bot/telegram_bot.py - Bot initialization, dispatcher, command registration, global error + catch-all callback handlers
src/bot/command_menu.py - Telegram "/" autocomplete menu, derived from the Command filters actually registered
src/bot/commands.py - /help (sectioned, lists only registered commands), /status with drill-down buttons, /logs command handlers
src/bot/control_commands.py - /restart, /stop, /start, /pull with inline button confirmations; bare /start welcome
src/bot/diagnose_command.py - /diagnose: AI analysis, or Docker facts and a redacted log tail without AI
src/bot/resources_command.py - /resources command for per-container CPU/memory stats
src/bot/unraid_commands.py - /server, /array, /disks commands for Unraid monitoring; rearm_unmuted() after an early unmute
src/bot/mute_command.py - /mute, /unmute, /mutes commands for alert muting
src/bot/ignore_command.py - /ignore, /ignores and the Ignore Similar button for pattern management
src/bot/manage_command.py - /manage dashboard: status, resources, thresholds, ignores, mutes, features (with container pickers)
src/bot/alert_callbacks.py - Quick-action button handlers for alert buttons, threshold pickers (alert and panel)
src/bot/alert_actions.py - Disks button and "Auto-heal this" (HealOffer) on alerts
src/bot/offline_report.py - OfflineCensus: "did not come back" alert after an offline gap (grace, settle, cap), with confirming Start buttons
src/bot/nl_handler.py - Natural language message handler with NL filter; create_no_chat_handler() when chat is unavailable
src/bot/health_command.py - /health command, collect_status() collector, collapsed startup message renderer (build_startup_lines, ai_summary)
src/bot/setup_wizard.py - Interactive first-run setup for Unraid, containers and the notification relay; setup-mode /help
src/bot/memory_commands.py - /cancel_kill command for canceling memory-based kills
src/bot/model_command.py - /model command for runtime LLM provider/model switching
src/bot/ups_command.py - /ups command and the mute buttons on UPS alerts

# Monitors
src/monitors/docker_events.py - DockerEventMonitor with CrashTracker for container events
src/monitors/log_watcher.py - LogWatcher for streaming container logs, error detection; LineAssembler turns TTY/split chunks into capped lines
src/monitors/resource_monitor.py - ResourceMonitor for per-container CPU/memory polling
src/monitors/memory_monitor.py - MemoryMonitor for system memory pressure management
src/monitors/image_update_monitor.py - ImageUpdateMonitor for daily image digest polling and batched update alerts

# NUT (UPS)
src/nut/__init__.py - NUT client and UPS monitoring exports
src/nut/client.py - Async NUT protocol client (written against the protocol, not a wrapper)
src/nut/monitor.py - UpsMonitor poll loop, alert ladder, "unavailable is not healthy" state

# Services
src/services/docker_client.py - SharedDockerClient wrapper for reconnectable Docker access; running_containers()/memory_stats() (one cheap call each)
src/services/nl_processor.py - NLProcessor for Claude-powered natural language chat
src/services/nl_tools.py - Tool definitions and executor for Claude tool use
src/services/container_control.py - ContainerController for safe restart/stop/start/pull; PullTarget/pull_target() (the tag a container follows)
src/services/container_classifier.py - ContainerClassifier using patterns and AI for roles
src/services/diagnostic.py - DiagnosticService: container context for /diagnose, AI analysis when a provider exists
src/services/auto_healer.py - AutoHealer for opt-in auto-restart of unhealthy containers with storm guard
src/services/log_watch_control.py - LogWatchControl (live watched-container list) and NewContainerPrompter ("watch its logs?")

# Unraid
src/unraid/client.py - UnraidClientWrapper with direct GraphQL API access
src/unraid/monitors/system_monitor.py - UnraidSystemMonitor for CPU/memory/temp alerts
src/unraid/monitors/array_monitor.py - ArrayMonitor for disk health and temperature, array and cache pool usage (cache_pools/pool_name), parity-operation progress
src/unraid/monitors/availability.py - UnraidAvailability: API-outage ladder with one failure streak per poller (alert once when any poller reaches N failed polls, once when none is failing)
src/unraid/monitors/notification_monitor.py - UnraidNotificationMonitor relaying Unraid's own notification feed (opt-in, importance floor)

# Utils
src/utils/api_errors.py - LLM API error handling (Anthropic + OpenAI) with user-friendly messages
src/utils/formatting.py - Bytes/uptime formatting, safe_reply/safe_edit, format_mute_expiry, fit_callback/fit_name_and_text/resolve_cut_name, keyed_callback/resolve_keyed_name/name_key
src/utils/heartbeat.py - heartbeat_loop() touching the liveness file the Docker HEALTHCHECK reads; stops while no monitor task is alive; OffHostPing for bot.heartbeat_url
src/utils/last_alive.py - LastAlive (data/last_alive.json), OfflineGap, Census, fetch_boot_time()
src/utils/poll_health.py - PollHealth/describe_poll: last success, failure streak and last error per monitor, rendered by /health
src/utils/rate_limiter.py - PerUserRateLimiter for per-user API rate limiting
src/utils/restart_guard.py - hold_restart()/wait_until_safe(): a restart or shutdown waits for a running /pull swap
src/utils/sanitize.py - Prompt injection prevention, sensitive data redaction, display_log_tail() for every raw log view
src/utils/telegram_format.py - markdown_to_telegram_html: escape-first rendering of LLM output for HTML parse mode
src/utils/telegram_retry.py - Telegram API retry logic for rate limit handling
src/utils/version_store.py - read/write data/announced_version.json for startup What's new gate (atomic)
src/utils/json_store.py - atomic_write_json (fsync + rename + dir fsync), load_json (quarantines unreadable files as .corrupt-<ts>), quarantined_files() for the startup message

## Architecture

### Data Flow
```
Docker Socket ──→ DockerEventMonitor ──→ AlertManagerProxy ──→ Telegram Bot ──→ User
                  LogWatcher ──────────→ (RateLimiter,       ↗                   ↓
                  ResourceMonitor ─────→  MuteManager,      /              Docker Actions
                                          IgnoreManager)   /
Unraid API ────→ UnraidSystemMonitor ──→ AlertManagerProxy/
                 ArrayMonitor ─────────→
```

### Startup and Wiring

- **`src/main.py`**: entry point. Creates the bot and dispatcher, chooses the first-run wizard or normal boot, handles signals and graceful shutdown.
- **`src/startup.py`**: `start_monitoring()` builds LLM providers, monitors and state managers, and registers commands.
- **`src/monitor_callbacks.py`**: factory functions (`make_log_error_handler`, `make_server_alert_handler`, etc.) for the async callbacks wired into monitors.

With no `config.yaml`, `register_setup_wizard()` runs instead of `register_commands()`: `SetupModeMiddleware` blocks every non-wizard command, and a setup-mode `/help` plus a `/` catch-all (the last message registration) say how to finish. The wizard builds its Docker client on demand (`docker_factory`), so `/setup` works when Docker was down at boot; it writes config through `ConfigWriter` and restarts with `os.execv`.

Otherwise config loads and `start_monitoring()` runs. Docker is optional at boot: Unraid and UPS monitoring start without it, and every consumer holds the event monitor's one `SharedDockerClient` (typed `DockerClientLike`), filled when Docker first answers. `AlertManagerProxy` (`src/alert_proxy.py`) resolves chat IDs lazily and queues alerts until a user sends `/start`. `ProviderRegistry` manages the LLM providers. `AuthMiddleware` on both the message and callback_query dispatchers restricts access to `TELEGRAM_ALLOWED_USERS`. The NL handler is registered only when both `nl_processor` and `controller` (Docker) exist; otherwise `create_no_chat_handler()` takes its slot and answers plain text with one pointer per user per 5 minutes.

### Handler Factory Pattern (Critical)

Every bot command/callback is a **factory function** that captures dependencies via closure and returns the actual async handler. This is the dependency injection mechanism; there is no DI container.

```python
# Pattern: factory takes deps, returns handler
def my_command(state: ContainerStateManager, controller: ContainerController) -> Callable:
    async def handler(message: Message) -> None:
        # use state, controller via closure
        ...
    return handler

# Registration in telegram_bot.py:
dp.message.register(my_command(state, controller), Command("mycommand"))
```

To add a new command: (1) create the factory in the appropriate `src/bot/*.py` file, (2) register it in `register_commands()` in `src/bot/telegram_bot.py`.

### Callback Data

Inline keyboard buttons use `prefix:data`, parsed with `split(":", 1)` because container names can contain colons, and handlers register with `F.data.startswith("prefix:")` in `register_commands()` and its `_register_*` helpers. Telegram caps callback data at 64 bytes and refuses the whole message when one is longer: build any callback that carries a container name with `fit_callback()` and map it back with `resolve_cut_name()`. A button that acts long after it was sent (Unmute, Auto-heal this) uses `keyed_callback()`/`resolve_keyed_name()` instead, because a cut name resolves to whichever container shares the prefix at tap time. **Every keyboard the bot renders belongs in `tests/test_button_census.py`.** The full prefix catalogue is in [`docs/architecture.md`](docs/architecture.md#buttons-and-callback-data).

### Handler Registration Order

In `register_commands()` (`src/bot/telegram_bot.py`), order matters:
1. Command handlers (`Command("status")`, etc.)
2. Callback query handlers (`F.data.startswith(...)`)
3. **NL handler (or the no-chat handler in its place) must be last**: it catches all non-command text via `NLFilter`
4. **`unknown_command` must be the last message registration.** It matches any text starting with "/" and replies with a pointer to /help. `/health` is registered in `start_monitoring()` after `register_commands()`, so `register_unknown_command(dp)` runs there, right after it.
5. **`unhandled_callback` must be the last callback registration**: it has no filter, so anything registered after it is unreachable. It answers callbacks nothing else claimed, because an unanswered callback leaves the button spinning in the client forever.

After registration, `publish_command_menu(bot, dp)` (called from `start_monitoring`) reads the dispatcher's `Command` filters and pushes them to Telegram's "/" menu. A new command shows up automatically once it has an entry in `COMMAND_DESCRIPTIONS` (`src/bot/command_menu.py`). Telegram's menu and tappable `/links` take no hyphens, so a hyphenated command is registered under its underscore name with the old spelling as an alias (`Command("mute_server", "mute-server")`); docs and replies use the underscore name. /help reads `registered_command_names(dp)` too and lists only what this setup registered.

### Telegram Message Formatting

Messages use Markdown parse mode. Use `safe_reply()` and `safe_edit()` from `src/utils/formatting.py` which automatically catch `TelegramBadRequest` and fall back to plain text. Use `escape_markdown()` for dynamic content.

### LLM Provider Architecture

`ProviderRegistry` is the single source of truth for which LLM provider/model to use. AI consumers call `registry.get_provider(feature="...")` and receive a ready-to-use `LLMProvider` (`src/services/llm/provider.py`: normalized `chat()` returning `LLMResponse` with `.text`, `.stop_reason`, `.tool_calls`). `AnthropicProvider`, `OpenAIProvider` and `OllamaProvider` translate it to each SDK, tool calls included (normalized via `ToolCall`).

- **Model discovery**: Ollama models discovered at startup via `/api/tags`; tool support is what `/api/show` reports in `capabilities` (cached per model digest). The family-prefix guess is only a fallback, and wrong for some models (gemma2 matches "gemma" but has no tools)
- **Per-feature overrides**: `feature_models` dict in config allows different models per AI feature
- **Model families**: config and `/model` accept family names (`sonnet`, `haiku`, `opus`) resolved to latest available model at startup via `client.models.list()` (hardcoded fallback if API unavailable)
- **Runtime switching**: `/model` sets global default; `/model <feature> <model>` sets per-feature override (features: `chat`, `diagnose`, `analyze`); `/model <feature> default` resets to global. Persisted to `data/model_selection.json`
- **Auto-selection priority**: when no default is set: anthropic (sonnet) → openai (gpt-4o) → ollama (first available)

### Patterns

- **All async** - Every component uses async/await. Tests use `pytest-asyncio` with `asyncio_mode = "auto"`
- **Partial name matching** - Container commands accept partial names (e.g., `/logs rad` matches `radarr`)
- **Graceful degradation** - Bot works without any LLM API keys: Diagnose shows Docker's facts and a redacted log tail, and plain text gets a pointer. Models without tool support get a note appended to NL responses
- **JSON persistence** - Every `data/*.json` file goes through `atomic_write_json()` and `load_json()`; an unreadable file is kept aside as `.corrupt-<ts>` and named on the startup message. See [Data files](docs/architecture.md#data-files)
- **Protected containers** - Listed in `config.yaml`, cannot be controlled via Telegram
- **Confirmation prompts** - Destructive actions (restart, stop, start, pull) require inline button confirmation (✅ Confirm / ❌ Cancel)
- **Europe/London timezone** - Default for displayed timestamps and quiet hours (`TZ` env var; `bot_timezone()`)
- **Prompt caching** - Anthropic API calls use `cache_control` on system prompts, tool definitions and, when tools are offered, the last message, so each tool round reads the previous one from cache

### Testing Conventions

- No `conftest.py`: each test file imports its own helpers and creates mocks inline for full isolation
- Mock pattern: `MagicMock` for sync objects, `AsyncMock` for async methods (e.g., `message.answer = AsyncMock()`)
- Test the factory return value directly: `handler = my_command(state); await handler(message)`
- `ContainerInfo` and `ContainerStateManager` are constructed directly in tests (no fixtures)

## Terminal Multiplexer (Orca)

This project runs inside **Orca**. Use `orca --help` for the full list, and prefer these over tmux/screen:

- `orca terminal create` / `orca terminal split` to open a pane for the bot (`uv run python -m src.main`) next to a test run (`uv run pytest tests/`)
- `orca terminal list`, `orca terminal read` and `orca terminal wait` to check output or wait for a run to finish
- `orca terminal send --terminal <handle> --text "..." --enter` to type into a live pane

Work in the main checkout on a feature branch. Do not create worktrees (`orca worktree create` or `git worktree add`), a hook blocks them.

## Environment Variables

```bash
TELEGRAM_BOT_TOKEN=           # Required - from @BotFather
TELEGRAM_ALLOWED_USERS=       # Required - comma-separated Telegram user IDs (e.g., 123456,789012)
ANTHROPIC_API_KEY=            # Optional - enables AI features via Claude models
OPENAI_API_KEY=               # Optional - enables AI features via OpenAI models
OLLAMA_HOST=                  # Optional - Ollama server URL (default: http://localhost:11434)
DEFAULT_MODEL=                # Optional - override default AI model (e.g. qwen2.5:7b, gpt-4o)
UNRAID_API_KEY=               # Optional - enables /server, /array, /disks commands
NUT_USERNAME=                 # Optional - only if your NUT server gates reads
NUT_PASSWORD=                 # Optional - only if your NUT server gates reads
CONFIG_PATH=                  # Optional - defaults to config/config.yaml
LOG_LEVEL=                    # Optional - defaults to INFO
TZ=                           # Optional - timezone for timestamps (default: Europe/London)
```

Environment variables can also be set via `config/.env` (loaded by pydantic-settings).

## Configuration

`config/config.yaml` - Created by the setup wizard (`/setup`). Every section is read through `_Section` in `src/config.py`: an empty section takes defaults, `"false"`/`"no"` are false, numeric strings are numbers, a wrong type raises `ConfigError` naming the path, unknown keys are logged by path, and the example host `your-unraid-ip` counts as unset. `config/.env` keys pydantic does not know are logged and ignored. Key sections:
- `ai` - LLM model names, token limits, NL processor settings
- `bot` - Log display limits; `heartbeat_url` (optional push URL pinged every heartbeat, never logged in full)
- `log_watching` - Watched containers (editable live from /manage → Features), error/ignore patterns, cooldown, `new_container_prompt` (default true)
- `unraid` - Host, polling intervals, alert thresholds (`cpu_temp`, `cpu_usage`, `memory_usage`, `disk_temp`, `array_usage`, `cache_usage`)
- `quiet_hours` - Off by default (enabled, start, end in TZ). PyYAML reads unquoted `23:00` as the integer 1380, so `parse_clock()` takes 60 to 1439 as minutes; start == end is an empty window
- `protected_containers` / `ignored_containers` - Safety and visibility controls
- `memory_management` - System memory pressure thresholds, kill policy, and `restart_containers` (offered a one-tap Restart button on pressure alerts; edited via /manage → Features)
- `resource_monitoring` - Per-container CPU/memory alert thresholds
- `image_updates` - Opt-in daily digest of containers with newer images (enabled, poll_interval_hours)
- `unraid.notifications` - Opt-in relay of Unraid's own notification feed (enabled, min_importance); floor cycles live from /manage → Features, enable/disable needs a restart
- `auto_heal` - Opt-in auto-restart of unhealthy containers (enabled, containers, max_restarts, window_minutes)
- `nut` - UPS monitoring over NUT (enabled, host, port, ups_name, poll_seconds, thresholds.battery_charge, thresholds.load). On by default but dormant: `host` falls back to the Unraid host, and a host that never answers is logged, not alerted about, so it stays quiet for the majority who run no UPS.


Every file in `data/` and what it holds is listed in [`docs/architecture.md`](docs/architecture.md#data-files).

## Design Context

See `.impeccable.md` for the full design system (brand personality, color palette, emotional goals, references). Key principles: clarity over cleverness, action-oriented alerts with buttons, respectful of attention (precise severity levels), professional warmth, progressive disclosure.
