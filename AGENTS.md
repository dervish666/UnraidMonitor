# AGENTS.md

This file provides guidance to Codex when working with code in this repository. It is generated from CLAUDE.md; edit that file and regenerate this one.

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
src/services/docker_client.py - SharedDockerClient wrapper for reconnectable Docker access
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
src/utils/sanitize.py - Prompt injection prevention, sensitive data redaction
src/utils/telegram_format.py - markdown_to_telegram_html: escape-first rendering of LLM output for HTML parse mode
src/utils/telegram_retry.py - Telegram API retry logic for rate limit handling
src/utils/version_store.py - read/write data/announced_version.json for startup What's new gate (atomic)
src/utils/json_store.py - atomic_write_json (fsync + rename + dir fsync), load_json (quarantines unreadable files as .corrupt-<ts>), quarantined_files() for the startup message

## Project Overview

Unraid Server Monitor Bot - A Docker-based Telegram bot for monitoring Unraid servers. Monitors Docker containers (events, logs, resources), Unraid server health (CPU, memory, disks, array) and UPS state over NUT. Uses multi-provider LLM support (Anthropic, OpenAI, Ollama) for AI-powered diagnostics and natural language interaction. Sends alerts via Telegram with quick-action buttons.

UPS has a history worth knowing: the README once advertised UPS alerts that did not exist (removed in v0.19.0), and v0.21.0 built them for real against a NUT server (`src/nut/`). Do not reintroduce the "UPS was never implemented" line.

**Version string lives in TWO places** — `pyproject.toml` (`version`) and `src/__init__.py` (`__version__`). Both must be bumped together on release; `tests/test_version.py` guards against drift. `BOT_VERSION` (in `src/bot/health_command.py`) resolves from installed package metadata when available, else falls back to `src.__version__` — the package is not installed in the Docker image, so the `__version__` fallback is what runs in production.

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

# Docker (target is Unraid x86_64 -- always build for linux/amd64)
docker buildx build --platform linux/amd64 -t dervish/unraidmonitorbot:latest --push .
docker-compose up -d
```

## Docker Deployment

The container runs as non-root via `entrypoint.sh`:
- `PUID`/`PGID` env vars control the runtime user (default: 99:100, Unraid's `nobody:users`)
- `gosu` drops privileges from root to `appuser` after fixing directory ownership
- umask is 0022 — config and data files are owner-writable only
- A failed `usermod`/`groupmod` stops the container with the reason
- The entrypoint reads the Docker socket's GID with `stat` at start and adds `appuser` to that group, so the published image works on hosts whose docker group is not 281
- Base image is `python:3.11-slim` pinned by SHA digest in the Dockerfile
- **`requirements.txt` is generated, never hand-edited.** It is `uv export --frozen --no-dev --extra ai --format requirements-txt --no-emit-project -o requirements.txt` with hashes, and the Dockerfile installs it with `--require-hashes --no-deps`. Change dependencies in `pyproject.toml`, run `uv lock`, then re-export; CI fails while the committed file differs from the lock, and pip-audits it.
- **Releases are tag-driven.** Pushing `vX.Y.Z` runs `.github/workflows/release.yml`, which refuses unless the tag equals both version strings, then pushes `:vX.Y.Z` and `:latest` for linux/amd64 using the `DOCKERHUB_USERNAME`/`DOCKERHUB_TOKEN` secrets. Workflow actions are pinned by SHA; Dependabot bumps them, the uv lock and the base image.
- **Log streams are bounded on the producer side.** Each container's stream thread fills a 10,000-line `queue.Queue` and wakes the event loop once per drain (`LOG_DRAIN_BATCH` lines), never once per line; lines over `LOG_MAX_LINE_CHARS` are cut. The watched list is live (`LogWatchControl`, `LogWatcher.set_containers()`): `start()` runs until `stop()`, and the stream pool is rebuilt bigger when the list outgrows it.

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

### Startup & Wiring

Startup is split across three files:
- **`src/main.py`** — Entry point. Creates bot/dispatcher, handles first-run wizard setup vs normal boot, signal handlers, and graceful shutdown.
- **`src/startup.py`** — `start_monitoring()` orchestrates all component initialization: LLM providers, monitors, state managers, and bot command registration.
- **`src/monitor_callbacks.py`** — Factory functions (`make_log_error_handler`, `make_server_alert_handler`, etc.) that create the async callbacks wired into monitors.

Key behaviours:
- **First-run path:** If no `config.yaml` exists, calls `register_setup_wizard()` instead of `register_commands()`. `SetupModeMiddleware` blocks all non-wizard commands during setup, and a setup-mode `/help` plus a `/` catch-all (the last message registration) say how to finish. The wizard builds its Docker client on demand (`docker_factory`), so `/setup` works when Docker was down at boot; it writes config via `ConfigWriter`, then restarts via `os.execv`.
- **Normal path:** Loads config and calls `start_monitoring()` which initializes all monitors.
- **Docker is optional at boot.** If the socket does not answer, Unraid and UPS monitoring start anyway, `DockerEventMonitor.start()` and `LogWatcher.start()` retry with backoff, and consumers hold the event monitor's one `SharedDockerClient` for its whole life (built disconnected, filled by `replace()` on connect; a call before then raises `DockerException`, handled like any daemon outage). `connect()` (boot and every reconnect) builds the client in a local, lists containers and parses the whole snapshot (`_read_snapshot()`, every Docker call) before `_apply_snapshot()` touches state, and only then sets `_client`, swaps the shared client and clears `poll_health`; a daemon that answers but fails the list leaves the monitor disconnected, so `start()` keeps retrying (after a broken stream, `_reconnect_until_done()` retries before the stream is reopened) and the census and `last_alive` (`_running_names()` returns None unless `_docker_answering()`) never read an empty state as "nothing running". Consumers are typed `DockerClientLike` (Protocol in `src/services/docker_client.py`), so no `type: ignore` hides a missing proxy.
- **Background tasks report their death.** `_BackgroundTasks.add_task()` (`src/background.py`) logs a task dying with an exception by name; `any_monitor_alive()` turns False once every monitor task has ended and one crashed, and the heartbeat stops, so Docker reports the container unhealthy (it never restarts one). After `DEAD_MONITORS_RESTART_GRACE_SECONDS` the heartbeat calls `restart_after_monitors_died()` (`src/restart.py`), which re-execs the bot at most once per 30 minutes; the last restart time is persisted in `data/dead_monitor_restart.json` before the exec so a monitor that dies on every start cannot loop. Pass `monitor=False` for tasks that are not monitors (startup, heartbeat, mute maintenance), and `idle=` for a task that runs forever but can be watching nothing (the log watcher with an empty list): an idle task does not count as alive, or it would hide the death of everything else. Shutdown isolates each stop so mutes are always flushed.
- `AlertManagerProxy` (`src/alert_proxy.py`) wraps `AlertManager` to lazily resolve chat IDs. Queues alerts until a user sends `/start`.
- `ProviderRegistry` manages LLM providers (Anthropic, OpenAI, Ollama) with per-feature model overrides and JSON persistence.
- `AuthMiddleware` on both message and callback_query dispatchers restricts access to `TELEGRAM_ALLOWED_USERS`.
- **NL chat requires Docker:** The NL handler is only registered when both `nl_processor` and `controller` (Docker client) are available. Otherwise `create_no_chat_handler()` takes its slot and answers plain text with one pointer per user per 5 minutes.

### Handler Factory Pattern (Critical)

Every bot command/callback is a **factory function** that captures dependencies via closure and returns the actual async handler. This is the primary dependency injection mechanism — there is no DI container.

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

### Callback Data Conventions

Inline keyboard buttons use `prefix:data` format, parsed with `split(":", 1)` to handle container names containing colons:
- `restart:container_name`, `logs:container_name:line_count` (e.g., `logs:plex:50`), `diagnose:container_name`, `diag_details:container_name`
- `mute:container_name:duration` (e.g., `mute:plex:60`)
- `ignore_similar:container_name:preview` (`fit_name_and_text()` cuts the preview first, to no less than 24 bytes, then the name)
- `ctrl_confirm:action:container_name`, `ctrl_cancel`
- `start:container_name` (offline report: asks first, then `ctrl_confirm:start:`), `status:container_name` (/status drill-down; a stopped container's details offer `start:`)
- `heal_add:container_name` ("Auto-heal this" on an unhealthy alert, from `keyed_callback()`), `heal_yes:container_name` (keyed too), `heal_no`; `arr_disks` (Disks button on disk alerts: /disks as a new message)
- `ign_toggle:index`, `ign_all`, `ign_done`, `ign_cancel`
- `mdi:container:key` (manage delete ignore; key is `ignore_key(pattern)`, 8 hex chars, so a stale list never deletes the wrong pattern), `mdm:type:key` (manage delete mute; type is `container`, `server` (system only), `array` or `ups`), `mdu:type:key` (the 🔔 Unmute button on a mute confirmation, same keys, the container one from `keyed_callback()`; edits the confirmation to "Unmuted X" instead of rendering the Mutes panel)
- `help:section_key`, `help:back`
- `res_limit:container_name:metric:threshold` (CPU ladder runs to `cores * 100`, from `cpu_threshold_steps()`), `res_set:container_name:metric:value` (0 = reset to default)
- `mem_kill:container_name`, `mem_restart:container_name` (both fall back to `ctrl_confirm:stop|restart:name` when the alert is stale), `mem_restart_yes:container_name`, `mem_restart_no:container_name`, `mem_cancel_kill`
- `nl_confirm:<token>`, `nl_cancel:<token>` (a `PendingAction` held by `NLProcessor`, bound to the user and message, single-use, 10-minute TTL, retired by the user's next message; never the action or container)
- `manage:section` (`status`, `resources`, `server`, `disks`, `thresholds`, `ignores`, `mutes`, `features`, `back`), plus `manage:ignores:container_name`
- `feat:notif:on|off` (relay; persists + restarts), `feat:notif:level` (cycle WARNING→ALERT→INFO, live), `feat:img:on|off`, `feat:ups:on|off` (persist + restart)
- Live container pickers from Features: `feat:heal` → `fh_tog:name`/`fh_save`, `feat:memres` → `mr_tog:name`/`mr_save`, `feat:logs` → `lw_tog:name`/`lw_save`. Every Save refuses a picker this run never opened (`require_open`), because its empty selection would wipe the list, and applies only the user's own toggles to the live list (`ContainerSelectionState.merged()`), so a container added meanwhile ("watch its logs?", "Auto-heal this") survives an untouched Save.
- `lw_add:container_name` / `lw_skip:container_name` (the new-container "watch its logs?" prompt)
- `srv_mute:`, `arr_mute:`, `ups_mute:` + minutes, one `category_mute_callback` (30-day clamp). `srv_mute:` mutes **system** alerts only, `ups_mute:` UPS only; `/mute_server` is the mute-everything command and `/unmute_server` clears all three
- Thresholds: `srv_thresh:metric:current` (`cpu_temp`, `cpu_usage`, `memory_usage`), `arr_thresh:metric:current` (`capacity`, `cache_usage`, `disk_temp`), `ups_thresh:metric:current` (`battery_charge`, `load`) open a picker; `srv_set:`/`arr_set:`/`ups_set:` + `set_key:value` apply it (`capacity` sets `array_usage`; 0 = reset to default). A trailing `:p` (`PANEL_SUFFIX`) means the /manage → Thresholds panel opened it: full ladder in both directions, edited in place, landing back on the panel
- `model:provider_name`, `model_select:provider:model` (or `model_select:provider:#<12-hex sha1>` when the id does not fit, from `model_select_data()`), `model:back`
- `setup:confirm`, `setup:toggle:category:container_name`, `setup:adjust:category`, `setup:adjust_done`, `setup:relay:on|off`
- `pull:container_name` (image-update digest -> shows pull confirmation)

Callback data is capped at 64 bytes by Telegram, and an over-long one makes the whole message fail to send. Any callback carrying a container name is built with `fit_callback(prefix, name, suffix)` (`src/utils/formatting.py`), which cuts the name and marks it with `…`; its handler maps it back with `resolve_cut_name(value, candidates)`, which accepts a cut name only when exactly one candidate starts with it and is longer than the stem. Every handler needs a candidate pool: state, or the list that button was built from (`_parse_container_callback(..., candidates=...)`). Model ids use a hash key instead, because quantised Ollama tags share long prefixes and cut to the same text. **A button that acts long after it was sent uses a key, not a cut name:** a cut name resolves to whichever container shares its prefix at tap time, so a stale Unmute or "Auto-heal this" acted on a different long-named container. `keyed_callback()` carries the full name when it fits, else `#` plus `name_key()` (8 hex of sha1); `resolve_keyed_name()` accepts an exact name or a matching key, never a cut one (`mdu:container:`, `mdm:container:`, `heal_add:`, `heal_yes:`). **Every keyboard the bot renders belongs in `tests/test_button_census.py`**, which checks each button at a 60-character name: under 64 bytes, claimed by a real handler, acting on the full name.

Callback handlers are registered with `F.data.startswith("prefix:")` filters in `register_commands()` and its `_register_*` helpers (same file).

### Handler Registration Order

In `register_commands()` (`src/bot/telegram_bot.py`), order matters:
1. Command handlers (`Command("status")`, etc.)
2. Callback query handlers (`F.data.startswith(...)`)
3. **NL handler (or the no-chat handler in its place) must be last**: it catches all non-command text via `NLFilter`
4. **`unknown_command` must be the last message registration.** It matches any text starting with "/" and replies with a pointer to /help. `/health` is registered in `start_monitoring()` after `register_commands()`, so `register_unknown_command(dp)` runs there, right after it.
5. **`unhandled_callback` must be the last callback registration** — it has no filter, so anything registered after it is unreachable. It answers callbacks nothing else claimed, because an unanswered callback leaves the button spinning in the client forever.

After registration, `publish_command_menu(bot, dp)` (called from `start_monitoring`) reads the dispatcher's `Command` filters and pushes them to Telegram's "/" menu. A new command shows up automatically once it has an entry in `COMMAND_DESCRIPTIONS` (`src/bot/command_menu.py`). Telegram's menu and tappable `/links` take no hyphens, so a hyphenated command is registered under its underscore name with the old spelling as an alias (`Command("mute_server", "mute-server")`); docs and replies use the underscore name. /help reads `registered_command_names(dp)` too and lists only what this setup registered.

**A disk status is not a verdict without its context.** `DISK_INVALID` means "being written to" during a parity sync and "broken" outside one; the array API has no per-disk rebuild flag, so `parityCheckStatus` is the only way to tell. Alerting on `status != DISK_OK` alone paged the user for a routine rebuild. The same payload returns `running`/`paused`/`errors` as **null** while `status` correctly reads RUNNING; verify which fields a live server actually populates before keying logic on them. `parityCheckStatus.correcting: false` is the one value that proves a read-only check, which writes nothing and so excuses no disk status; `parity_writing()` in `array_monitor.py` is the test every caller uses. `DISK_NP` is a slot with no disk assigned: `disk_status_verdict()` returns `"empty"`, which never alerts and is shown neutrally (⚪ in /disks, left out of /array's issues); `DISK_NP_MISSING` and `DISK_NP_DSBL` are faults.

**A rendered button needs a registered handler in the same conditions.** Alerts are built in `src/monitor_callbacks.py` from one set of flags and handlers are registered in `register_commands()` from another; when those disagree the button silently does nothing. `MemoryMonitor` is constructed unconditionally (inert until `start()`) so `mem_kill:` is always registered, with `bg.memory_monitor` as the sole signal for "the pressure loop is running". The button census test catches the rest.

**A Docker health event carries its status in the Action.** dockerd emits `Action: "health_status: unhealthy"` (verb, colon, status in one string; moby `daemon/health.go`) and there is no `health_status` attribute; tests that built events in the shape the code expected passed while production matched nothing. Parse with `split_event_action()` (`src/monitors/docker_events.py`), and feed tests the real wire shape through `_event_loop` (`tests/test_event_sequences.py`). Docker only emits a health event on a change, so a container that goes unhealthy during a mute, or whose alert is lost, waits in `_unhealthy_pending` for `_reconcile_unhealthy()` (every 30s). `connect()` (boot and every reconnect, through `_apply_snapshot()`) and `load_initial_state()` seed that set through `_resync_unhealthy()` and brings the pass forward, and trims `_unhealthy_alerted` to what is still unhealthy rather than clearing it. Only a running container counts: a stopped one keeps its last health status, and auto-heal must never start what the user stopped, so it restarts through `ContainerController.restart_if_unhealthy()`, which re-checks running and a health status of exactly `"unhealthy"` in the same Docker call (a same-name container recreated without a healthcheck has none); `heal()` returns `"skipped"` when it is not, and nothing is owed. `_unhealthy_alerted` is persisted in `data/unhealthy_alerted.json` as name -> container ID (trimmed against every fresh container list; an entry whose ID differs from the current container's is a predecessor and does not count), because a bot restart is routine and must not announce, or heal, every standing unhealthy container again. The earlier list format (branch builds before round 2; no release shipped the file) loads with unknown IDs and adopts the current ID at the first resync. Names whose send is still in flight (`_unhealthy_inflight`) are never written, and a send that is cancelled or raises goes back to `_unhealthy_pending`, so the file only records delivered alerts. Every committing `connect()` bumps `_generation`; a health event queued from an older stream carries the old `_gen` and is dropped, because that connect's list already re-derived the pending set and the name may now belong to a replacement.

**Delivery state follows what Telegram accepted.** `AlertManager.send_*`, `AlertManagerProxy.send_*` and the server-alert callback return `True` only when a chat received the alert (or it was queued before `/start`). Monitors commit dedup and cooldown state (disk alerts, episodes, UPS flags, image-update digests, relayed notification ids) only on `True`, so an alert lost to an outage is retried next poll. Event-driven producers have no next poll: they hold bounded pending sets retried on `DockerEventMonitor`'s 30s reconcile pass, in order unhealthy, crashes (`_crash_pending`), recoveries (`_recovery_pending`), auto-heal notices (`AutoHealer.retry_notices()`), then `reconcile_hooks` (log errors, new-container prompts, the offline census). `LogErrorAlerts` reserves the cooldown before the await and releases it with `RateLimiter.cancel_alert()` on failure. The first failed send ends the pass (stamped in a `finally`), and a new error line for a held container replaces the held line, so an outage costs one failed send per pass; auto-heal still restarts in it (`heal(notify=False)`). **A recovery needs a delivered crash alert** (`_crash_announced`) and waits behind it. `send_with_retry` retries `TelegramNetworkError` and `TelegramServerError` (both subclass `TelegramAPIError`, so they must be caught first) with 1/2/4s backoff.

**A reply arrives with the formatting stripped.** Telegram puts the plain text in `Message.text` and the markup in `entities`, so an alert sent as `*ERRORS IN:* plex` comes back as `ERRORS IN: plex`. Any pattern matching a replied-to alert must target the rendered text, never the source. One shared list lives in `extract_alert_container()` (`src/utils/formatting.py`), and `tests/test_alert_reply_extraction.py` drives real `AlertManager` sends through a render step so a headline change in `manager.py` fails a test.

Two rules that list depends on: anchor patterns to the start of a line, and require the label's colon and real case. Unanchored case-insensitive matching extracted the container name `"4"` from "Crashed 4 times in the last 10 minutes" and `"was"` from "Container was unhealthy".

**CPU percentages are summed across cores, not capped at 100.** Docker reports a container using four full cores as 400%, so an 8-core host tops out at 800%. Anything that renders or bounds a CPU figure has to know the core count: the threshold picker (`cpu_threshold_steps(cores)`), the progress bars (`format_progress_bar(..., max_percent=cores * 100)`) and the "approaching threshold" marker in `/resources`. The core count comes from `ContainerStats.cpu_cores` (Docker's `online_cpus`) where stats are at hand, and from `host_cpu_cores()` at command registration where they are not.

**Every monitor state must handle both directions, and shared limiters need distinct keys.** Alerting has gone quiet for good in ways no single-transition test saw: a state with no way out, a log-error alert silencing the crash after it on a shared `RateLimiter` key (crashes now use `name:crash`, resources `name:metric`), flags raised during a mute never alerting after it. Test sequences (critical, kill, decline, critical again), not single steps.

**One alert per episode.** A threshold alert (server CPU/memory/temperature, UPS load, array and cache capacity, disk temperature, container resources) opens an episode on delivery, stays quiet except for one reminder every `ALERT_REMINDER_SECONDS` (6h), and closes with one recovery once the reading is under `threshold * EPISODE_RECOVERY_RATIO` (0.9); capacity closes `CAPACITY_RECOVERY_MARGIN_PERCENT` (5) points under instead. `EpisodeTracker` (`src/alerts/episodes.py`) holds this for the Unraid and UPS monitors, and the UPS battery-low countdown is one whose reminder repeats every 300s on battery. The memory monitor uses hysteresis: Warning holds until under `safe_threshold`, Critical until `MEMORY_CRITICAL_EXIT_MARGIN` points under its line. A monitor that skipped polls for a mute re-arms on its first unmuted poll (`clear_alert_state()`), and an early unmute calls `rearm_unmuted()`, so a problem still there is announced again. A die within `INTENTIONAL_STOP_WINDOW` (30s) of a kill/stop event is a stop, not a crash, unless an `oom` event or `State.OOMKilled` says the kernel did it; the die consumes the marks and a start or destroy clears them.

**Every proactive send passes `loudness=`, chosen by the producer from facts** (`src/alerts/loudness.py`). SILENT: recoveries, reminders, digests, progress, the startup card. NORMAL rings outside `quiet_hours`. URGENT rings through them: crashes, disk faults, UPS OB/LB/FSD, critical memory, Unraid API down, ALERT relays, auto-heal give-up. Quiet hours change only `disable_notification` and hold nothing, so delivery state is untouched. `tests/test_loudness.py` fails on a `send_with_retry` or server `_on_alert` without it, or a direct `send_message` outside `main.py`/`restart.py`. **Severity is a separate producer choice** (`severity=`, `src/alerts/severity.py`, AST test in `tests/test_alert_headlines.py`) for server, array, UPS, availability and relay headlines; a silent reminder is still a warning. Container headlines stay fixed for reply extraction.

**A cache pool is its device name minus the slot number.** Unraid names a multi-device pool's slots `cache`, `cache2`, `cache3` and forbids pool names ending in a digit, so `pool_name()` strips trailing digits and `cache_pools()` groups by that. Grouping by matching `fsSize`/`fsUsed` merged two separate pools of equal usage and split one pool whose members drifted by a few KiB. A live multi-device payload has not been seen yet.

**Good news carries no buttons.** `make_server_alert_handler` adds no Mute or Adjust rows to a `Severity.GOOD` send (back on mains, API restored, a clean parity finish, recoveries).

**The offline census decides on a Docker that is answering.** `OfflineCensus` starts its grace only while `_docker_answering()` (connected and no failure streak) holds, restarts it when Docker drops, then waits until the missing set stops shrinking for `OFFLINE_CENSUS_SETTLE_SECONDS`, and sends at `OFFLINE_CENSUS_CAP_SECONDS` regardless: Unraid's autostart walks the list with optional waits. Its wall clock is injected (`now=`), so tests never read the real date.

**Threshold buttons key on the alert's kind, never its title.** Producers pass `on_alert(..., kind=ALERT_KIND_*)`, and `_THRESHOLD_BUTTONS` in `monitor_callbacks.py` maps it to a picker; title matching broke with every reworded headline.

**A failed scan is not an empty list.** The wizard's container scan raises `DockerUnavailable` when Docker does not answer, and nothing is saved; an empty list there offered to save a config watching nothing.

**Model output is data, never code or authority.** An AI-proposed ignore pattern is stored as a literal substring that must occur in the error it was asked about (`_literal_text()` in `pattern_analyzer.py`); no regex written by a model is ever compiled. NL tool arguments are checked against the tool schema in `NLToolExecutor.execute()`, and one container action per message reaches the confirmation step. Credentials are redacted (`redact_secrets()` in `src/utils/sanitize.py`, quoted JSON keys and values included, through an escaped quote; the key runs past the keyword only after `_` `.` `-` or a capital, and both runs are bounded to keep the scan linear) inside `sanitize_for_prompt`, in log-error alerts, /ignore replies and the saved-ignore views.

**A regex ignore never runs in the bot's own process.** `IgnorePattern.matches()` sends a hand-edited regex from `ignored_errors.json` to one child (`src/alerts/regex_worker.py`, a bare `python -I -c` stdlib loop over a pipe; multiprocessing spawn cost ~2s and 180 MiB per start) with a `REGEX_MATCH_TIMEOUT_SECONDS` (0.5s) limit per search, one search per text (the line and its timestamp-stripped copy). Python's `re` has no timeout and static analysis kept finding new polynomial shapes, so that limit is the guarantee. An overrun kills and reaps the child, disables the pattern until restart (ERROR log; the file keeps it) and lets the line through. Substring ignores are checked before any regex, and the log watcher's `is_ignored_async()` runs the searches on one `regex-ignore` thread, so the event loop never waits on the worker. A worker that fails to start twice (2s timeout each) is skipped for 5 minutes, shown on /health; `restart_bot()` closes it before `os.execv`, because the bot is PID 1 and nothing would reap it. `search_form()` (cached) drops a leading `.*` or `.*?` after any global flags, which made `.*(GET|POST) /api/.*` rescan from every start. On load `_backtracking_risk()` refuses exponential shapes from the parse tree (a small bounded repeat such as `(\d{1,3}\.){3}\d{1,3}` loads), its probes running in the worker under the same limit. A refused entry is never used, logged at ERROR, and written back untouched by every save (`IgnoreManager._preserved`).

**Destructive quick actions confirm, same as the commands.** An alert sits in the chat for days, so a one-tap Restart on a stale alert is a mis-tap waiting to happen. The `restart:` alert button routes through `build_confirmation()` and the shared `ctrl_confirm:` handler, exactly like `/restart`. `mem_kill:` and `mem_restart:` keep their one-tap fast path only while the alert is under 10 minutes old *and* `MemoryMonitor.pressure_active`; otherwise they route through the same confirmation.

**Never-kill beats killable.** Priority and globally protected containers are excluded when the memory monitor picks a target and again immediately before it stops one (the lists are live-editable). `MemoryConfig.from_dict` drops a name listed as both priority and killable, the wizard refuses the contradictory toggle, and `kill_container()` refuses a protected name.

**`/pull` never deletes the original until the replacement has stayed up.** It pulls the container's own `Config.Image` (`pull_target()`), never `image.tags[0]`, which moved `app:stable` onto `app:edge`; digest-pinned and ambiguous image-ID containers are refused, and a per-name lock allows one pull per container. It also refuses up front if `unsupported_recreate_settings()` finds a HostConfig field it cannot carry, or `AutoRemove` (stopping a `--rm` container deletes the rollback). It stops the original and renames it aside, creates the replacement with the low-level `api.create_container()` so it holds the new ID even if the follow-up inspect fails, checks it kept every `MaskedPaths`/`ReadonlyPaths` entry (compared on the same daemon, since defaults vary by release), joins every secondary network and starts it. The replacement must then be healthy within `PULL_HEALTHY_TIMEOUT_SECONDS` (90), or without a healthcheck stay running `PULL_STABLE_SECONDS` (10) with the same `StartedAt` and `RestartCount`; a fresh container starts at `RestartCount` 0, so any read above 0 is a failure, even the first. Any failure (a network that will not join, an exit, a restart, unhealthy) removes only the replacement by ID and renames the original back; "starting" at the deadline, or unreadable state, keeps both and says so. The original's restart policy is set to `no` right after it is renamed aside (`_set_restart_policy()`), because Docker restarts an `always` container on the next daemon start even after a manual stop, and the bot can exit mid-wait or fail to remove a broken replacement; `_restore` puts the exact policy back (`MaximumRetryCount` included) before starting it, and a refusal is said in the reply. A refused change to `no` is read back with `inspect_container` (a lost reply can hide one Docker made); if it is still on, or cannot be read, nothing is created and the original is restored. The policy is switched after the stop: Docker does not restart a manually stopped container except on a daemon restart, so the window is a daemon restart mid-pull, which also breaks the pull's own calls. The CRITICAL replies tell the user to set the policy back. Tests use a stateful fake daemon (`tests/test_pull_recreate_safety.py`) that behaves like the real one.

### Telegram Message Formatting

Messages use Markdown parse mode. Use `safe_reply()` and `safe_edit()` from `src/utils/formatting.py` which automatically catch `TelegramBadRequest` and fall back to plain text. Use `escape_markdown()` for dynamic content.

### LLM Provider Architecture

`ProviderRegistry` is the single source of truth for which LLM provider/model to use. AI consumers call `registry.get_provider(feature="...")` and receive a ready-to-use `LLMProvider` (`src/services/llm/provider.py`: normalized `chat()` returning `LLMResponse` with `.text`, `.stop_reason`, `.tool_calls`). `AnthropicProvider`, `OpenAIProvider` and `OllamaProvider` translate it to each SDK, tool calls included (normalized via `ToolCall`).

- **Model discovery**: Ollama models discovered at startup via `/api/tags`; tool support is what `/api/show` reports in `capabilities` (cached per model digest). The family-prefix guess is only a fallback, and wrong for some models (gemma2 matches "gemma" but has no tools)
- **Per-feature overrides**: `feature_models` dict in config allows different models per AI feature
- **Model families** — Config and `/model` accept family names (`sonnet`, `haiku`, `opus`) resolved to latest available model at startup via `client.models.list()` (hardcoded fallback if API unavailable)
- **Runtime switching** — `/model` sets global default; `/model <feature> <model>` sets per-feature override (features: `chat`, `diagnose`, `analyze`); `/model <feature> default` resets to global. Persisted to `data/model_selection.json`
- **Auto-selection priority** — When no default is set: anthropic (sonnet) → openai (gpt-4o) → ollama (first available)

### Patterns

- **All async** - Every component uses async/await. Tests use `pytest-asyncio` with `asyncio_mode = "auto"`
- **Partial name matching** - Container commands accept partial names (e.g., `/logs rad` matches `radarr`)
- **Graceful degradation** - Bot works without any LLM API keys: Diagnose shows Docker's facts and a redacted log tail, and plain text gets a pointer. Models without tool support get a note appended to NL responses
- **JSON persistence** - Every `data/*.json` file is written with `atomic_write_json()` and read with `load_json()` (`src/utils/json_store.py`); never `json.dump` to a data file directly. A file that does not parse, or has the wrong root type, is renamed `.corrupt-<ts>` and listed on the startup message instead of being overwritten by the next save; loaders keep valid entries and log rejected ones with `log_rejected()`. Mute managers set `_dirty` before saving and clear it only when the write succeeds, so a failed save is retried by `flush()`; `save_note_of(manager)` gives the line a reply appends when the change is not on disk. IgnoreManager uses `batch_updates()` to defer saves
- **Protected containers** - Listed in `config.yaml`, cannot be controlled via Telegram
- **Confirmation prompts** - Destructive actions (restart, stop, start, pull) require inline button confirmation (✅ Confirm / ❌ Cancel)
- **Europe/London timezone** - Default for displayed timestamps and quiet hours (`TZ` env var; `bot_timezone()`)
- **Prompt caching** - Anthropic API calls use `cache_control` on system prompts and tool definitions for cost savings

### Testing Conventions

- No `conftest.py` — each test file imports its own helpers and creates mocks inline for full isolation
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

Data files in `data/`: `mutes.json`, `server_mutes.json` (system, array and UPS categories; a pre-0.23 `array_mutes.json` is imported once and renamed `.migrated`), `ignored_errors.json`, `model_selection.json` (runtime LLM choice), `chat_ids.json` (persistent Telegram chat IDs for alert delivery), `announced_version.json` (last-announced bot version for startup What's new gate), `announced_updates.json` (image-update dedup map so restarts don't re-announce), `announced_notifications.json` (relayed Unraid notification ids, bounded at 500), `dead_monitor_restart.json` (time of the last self-restart after every monitor died; the 30-minute guard), `last_alive.json` (time, version and running containers every 5 minutes and on exit, plus an open offline census until delivered), `log_watch_dismissed.json` (containers answered "Not now", capped at 500), `unhealthy_alerted.json` (name -> container ID of containers already announced unhealthy, so a restart does not announce them again)

## Design Context

See `.impeccable.md` for the full design system (brand personality, color palette, emotional goals, references). Key principles: clarity over cleverness, action-oriented alerts with buttons, respectful of attention (precise severity levels), professional warmth, progressive disclosure.
