"""Named constants for configuration defaults and thresholds."""

# ---------------------------------------------------------------------------
# Log watching defaults
# ---------------------------------------------------------------------------
DEFAULT_COOLDOWN_SECONDS = 900

# ---------------------------------------------------------------------------
# Bot display defaults
# ---------------------------------------------------------------------------
LOG_MAX_LINES = 100
LOG_MAX_CHARS = 4000
NL_LOG_MAX_CHARS = 3000
DIAGNOSE_MAX_LINES = 500
ERROR_DISPLAY_MAX_CHARS = 200

# ---------------------------------------------------------------------------
# Resource monitoring defaults
# ---------------------------------------------------------------------------
RESOURCE_POLL_INTERVAL_SECONDS = 60
RESOURCE_SUSTAINED_THRESHOLD_SECONDS = 120
DEFAULT_CPU_PERCENT = 80
DEFAULT_MEMORY_PERCENT = 85

# ---------------------------------------------------------------------------
# Memory management defaults
# ---------------------------------------------------------------------------
MEMORY_WARNING_THRESHOLD = 90
MEMORY_CRITICAL_THRESHOLD = 95
MEMORY_SAFE_THRESHOLD = 80
# CRITICAL is left only this many points under the critical threshold, so a
# reading wobbling across the line does not re-alert on every poll.
MEMORY_CRITICAL_EXIT_MARGIN = 2
MEMORY_KILL_DELAY_SECONDS = 60
MEMORY_STABILIZATION_WAIT = 180
MEMORY_TOP_CONSUMERS = 5  # Containers listed in the "Top memory users" alert section

# ---------------------------------------------------------------------------
# AI / LLM token limits
# ---------------------------------------------------------------------------
PATTERN_ANALYZER_MAX_TOKENS = 500
NL_PROCESSOR_MAX_TOKENS = 1024
DIAGNOSTIC_BRIEF_MAX_TOKENS = 300
DIAGNOSTIC_DETAIL_MAX_TOKENS = 800
PATTERN_ANALYZER_CONTEXT_LINES = 30
DIAGNOSTIC_CONTEXT_EXPIRY_SECONDS = 600
NL_MAX_TOOL_ITERATIONS = 10
NL_MAX_CONVERSATION_EXCHANGES = 5
# SDK defaults are ~10 minutes; a hung cloud call shouldn't pin a chat that long.
# Ollama gets longer — local models on CPU can legitimately take minutes.
LLM_REQUEST_TIMEOUT_SECONDS = 120
OLLAMA_REQUEST_TIMEOUT_SECONDS = 300
MODEL_DISCOVERY_TIMEOUT_SECONDS = 15
# Ollama discovery asks /api/show for each model's capabilities. Each lookup
# gets its own short timeout, a few run at once, and the whole batch shares
# MODEL_DISCOVERY_TIMEOUT_SECONDS so a slow Ollama cannot hold up startup.
OLLAMA_SHOW_TIMEOUT_SECONDS = 5
OLLAMA_SHOW_CONCURRENCY = 4

# ---------------------------------------------------------------------------
# Liveness heartbeat (Docker HEALTHCHECK reads this file's mtime)
# ---------------------------------------------------------------------------
HEARTBEAT_PATH = "/tmp/unraidmonitor-heartbeat"
HEARTBEAT_INTERVAL_SECONDS = 60
# Dockerfile HEALTHCHECK fails when the file is older than this (3 missed beats).
HEARTBEAT_MAX_AGE_SECONDS = 180
# Every monitor dead: wait this long, then restart the process once.
DEAD_MONITORS_RESTART_GRACE_SECONDS = 120
# At most one such restart per this window (persisted, so execv cannot loop).
DEAD_MONITORS_RESTART_MIN_INTERVAL_SECONDS = 1800
DEAD_MONITORS_RESTART_STATE = "data/dead_monitor_restart.json"

# ---------------------------------------------------------------------------
# Unraid monitoring defaults
# ---------------------------------------------------------------------------
UNRAID_POLL_SYSTEM_SECONDS = 30
UNRAID_POLL_ARRAY_SECONDS = 300
UNRAID_POLL_NOTIFICATIONS_SECONDS = 300

# Unraid's own notification feed, ordered least to most urgent. The relay sends
# anything at or above the configured floor.
NOTIFICATION_IMPORTANCE_LEVELS = ("INFO", "WARNING", "ALERT")
UNRAID_NOTIFICATION_MIN_IMPORTANCE = "WARNING"
# How many notification ids to remember for dedup. Unraid ids embed a unix
# timestamp so they never repeat; this only bounds the state file.
NOTIFICATION_DEDUP_HISTORY = 500
MEMORY_MAX_OWED_RESULTS = 5
# How long a restart or a shutdown waits for a running /pull to finish.
RESTART_WAIT_FOR_PULL_SECONDS = 600.0
SHUTDOWN_WAIT_FOR_PULL_SECONDS = 6.0
# Unread notifications are read in pages of this size, up to this many pages.
NOTIFICATION_PAGE_SIZE = 25
NOTIFICATION_MAX_PAGES = 8
# Cap per poll so a backlog can't produce a hundred Telegram messages at once.
NOTIFICATION_MAX_PER_POLL = 10
UNRAID_CPU_TEMP_THRESHOLD = 80
UNRAID_CPU_USAGE_THRESHOLD = 95
UNRAID_MEMORY_USAGE_THRESHOLD = 90
UNRAID_DISK_TEMP_THRESHOLD = 50
UNRAID_ARRAY_USAGE_THRESHOLD = 85

# ---------------------------------------------------------------------------
# NUT (Network UPS Tools) defaults
# ---------------------------------------------------------------------------
NUT_DEFAULT_PORT = 3493
NUT_TIMEOUT_SECONDS = 5.0
NUT_POLL_SECONDS = 60
# Warn when the battery falls below this while running on battery.
NUT_BATTERY_CHARGE_THRESHOLD = 50
# Warn when the UPS load exceeds this percentage of its rated capacity.
NUT_LOAD_THRESHOLD = 80
# Consecutive poll failures before a previously-reachable NUT server is
# reported as lost. One dropped poll is normal; three is a real outage.
NUT_UNAVAILABLE_AFTER_FAILURES = 3
# Consecutive failed Unraid API polls (system + array combined) before the
# user is told monitoring is blind. The system poll runs every 30s by default,
# so this is roughly a minute and a half.
UNRAID_UNAVAILABLE_AFTER_FAILURES = 3

# Ongoing-condition alerts (system CPU/memory/temperature, UPS load, container
# CPU/memory) fire once per episode, remind at this interval while it lasts,
# and say once when it ends. A 5-minute repeat was 288 messages a day.
ALERT_REMINDER_SECONDS = 6 * 3600
# Model calls at once when Ignore Similar works through several errors.
IGNORE_ANALYSIS_CONCURRENCY = 4
# A container stats reading this recent is reused by /resources and chat.
RESOURCE_STATS_REUSE_SECONDS = 10
# An episode ends only once the value is this fraction of its threshold or
# lower, so a reading sitting on the line does not flap alert/recovered.
EPISODE_RECOVERY_RATIO = 0.9
# Status flags that get their own alert. CAL is deliberately absent: a runtime
# calibration puts the UPS on battery on purpose, the same reasoning that keeps
# a parity sync from reading as a disk failure.
NUT_ALERT_FLAGS = ("OB", "LB", "RB", "OVER", "BYPASS", "OFF", "FSD", "ALARM")

# ---------------------------------------------------------------------------
# Threshold picker step options (used by alert callback buttons)
# ---------------------------------------------------------------------------
CPU_THRESHOLD_STEPS = [90, 120, 150, 200, 300, 400]
MEMORY_THRESHOLD_STEPS = [85, 90, 95, 99]


def cpu_threshold_steps(cores: int) -> list[int]:
    """CPU threshold options for a host with ``cores`` cores.

    Docker sums CPU across cores, so a container on an 8-core box can legitimately
    report 800%. The ladder therefore has to run to ``cores * 100``, not stop at 400.
    """
    cap = max(1, cores) * 100
    steps = [s for s in CPU_THRESHOLD_STEPS if s < cap]
    steps.extend(range(500, min(cap, 900), 100))
    steps.extend(range(1000, cap, 200))
    steps.append(cap)
    return sorted(set(steps))

# ---------------------------------------------------------------------------
# Alert proxy
# ---------------------------------------------------------------------------
ALERT_QUEUE_MAX = 50
ALERT_SEND_DELAY = 0.1

# ---------------------------------------------------------------------------
# Mute maintenance
# ---------------------------------------------------------------------------
MUTE_MAINTENANCE_INTERVAL_SECONDS = 300

# ---------------------------------------------------------------------------
# Container name validation
# ---------------------------------------------------------------------------
MAX_CONTAINER_NAME_LENGTH = 256

# ---------------------------------------------------------------------------
# Default AI model names
# ---------------------------------------------------------------------------
DEFAULT_HAIKU_MODEL = "haiku"
DEFAULT_SONNET_MODEL = "sonnet"
DEFAULT_OLLAMA_MODEL = "qwen2.5:7b"
DEFAULT_OLLAMA_HOST = "http://localhost:11434"

# Image-update detection defaults
IMAGE_UPDATE_POLL_INTERVAL_HOURS = 24
IMAGE_UPDATE_MAX_SHOWN = 10  # cap Pull buttons per digest message
ANNOUNCED_UPDATES_PATH = "data/announced_updates.json"  # dedup map surviving restarts
ANNOUNCED_NOTIFICATIONS_PATH = "data/announced_notifications.json"  # relayed Unraid notification ids

# Auto-heal defaults
AUTOHEAL_MAX_RESTARTS = 3
AUTOHEAL_WINDOW_MINUTES = 60

# Startup "What's new" - curated user-facing one-liners per version.
# Shown once when BOT_VERSION first differs from data/announced_version.json.
ANNOUNCED_VERSION_PATH = "data/announced_version.json"
WHATS_NEW: dict[str, list[str]] = {
    "0.25.0": [
        "Fewer lost alerts. Crashes, unhealthy containers, power cuts, parity errors and relayed Unraid notifications now survive a Telegram or Docker hiccup at the wrong moment",
        "Memory pressure: \"Don't stop it\" works while the alert is still going out, nothing is stopped if memory has already dropped, and Yes won't start a container while memory is still high",
        "Many more passwords, tokens and login headers in log lines are hidden before they reach this chat or the AI",
        "Restarting the bot during a /pull waits for the swap to finish, and tapping Confirm twice acts once",
        "Lighter on Docker: resource and memory checks make fewer, cheaper calls",
    ],
    "0.24.0": [
        "Good news arrives silently, and optional quiet hours in config.yaml let only urgent alerts ring overnight. Crashes, disk faults and the UPS on battery still ring",
        "A cache pool filling up now alerts, and /manage → Thresholds shows the server, array, cache and UPS thresholds with buttons to raise or lower them",
        "Choose which containers' logs are watched from /manage → Features. A container you install later gets one question: watch its logs?",
        "After the bot has been offline, this message says for how long, and a few minutes later one alert lists containers that did not come back, with Start buttons",
        "Diagnose works without AI: it shows Docker's facts and the recent log lines",
        "/pull keeps the old container until the new one has stayed up, and puts it back if the new one crashes",
    ],
    "0.23.0": [
        "Unhealthy-container alerts and auto-heal work. Docker's health events were being missed entirely",
        "An alert lost to a Telegram outage is retried instead of forgotten, and /mute-server really mutes array and UPS alerts too",
        "A problem that lasts sends one alert, one reminder every 6 hours, and one recovery message, instead of a page every 5 minutes",
        "Chat confirmation buttons work once, for the exact action shown, and expire after 10 minutes",
        "The bot starts without Docker, /health says when each monitor last succeeded, and a corrupt settings file is kept aside and named here instead of silently replaced",
    ],
    "0.22.5": [
        "Ollama models now get tools only if Ollama says they support them, so models like Gemma 2 chat normally instead of failing",
        "Pull now reconnects every network a container was on, not just the main one",
    ],
    "0.22.4": [
        "Chat on Ollama or OpenAI failed whenever a question needed a tool, such as checking a container. It works again, and newer Ollama models like Qwen 3.5 now get tools",
    ],
    "0.22.3": [
        "Unraid notifications with underscores in them (disk names, serial numbers) were being dropped. They now arrive, as plain text if the formatting won't parse",
        "No UPS? The startup message no longer flags it. It only mentions UPS if you turned it off or it stopped answering",
    ],
    "0.22.2": [
        "This message is new. It leads with anything that needs a look, then sums up the rest in a line, and names the AI model each feature uses",
        "AI features now use the newest Claude models. If you had ever picked a model with /model, the bot kept using whatever was newest that day, for good. Choosing sonnet or opus now always means the latest one, and existing choices upgrade themselves",
        "The startup message no longer claims UPS monitoring is off when it is on",
    ],
    "0.22.1": [
        "AI features now use the newest Claude models. If you had ever picked a model with /model, the bot kept using whatever was newest that day, for good. Choosing sonnet or opus now always means the latest one, and existing choices are upgraded automatically",
        "A full model ID you pick on purpose, like /model chat claude-sonnet-4-6, still stays pinned",
    ],
    "0.22.0": [
        "Stopping a watched container no longer makes the bot hammer Docker. It was re-checking hundreds of times a second until the container came back",
        "A crash alert can no longer be silenced by the error alert just before it, and \"RESTART LOOP\" now fires for containers that crash a minute or more apart",
        "Memory pressure handling can no longer get stuck and go quiet, and container memory now matches docker stats on Unraid 7 instead of counting the disk cache",
        "A power cut that starts while UPS alerts are muted is reported when the mute ends, if you're still on battery",
        "Ignore Similar now works on long error lines. It used to save a pattern that could never match",
    ],
    "0.21.3": [
        "Mute a container for a week. Resource alerts now have a 🔕 Mute 1w button next to 1h and 24h, for the jobs that legitimately hog the machine for weeks at a time. /mute <name> 1w does the same from the keyboard",
        "CPU limits now go as high as your server does. Docker counts a container using four whole cores as 400%, so an 8-core machine tops out at 800%. The Raise CPU Limit button used to stop at 400 no matter what your server had; it now offers every step up to your real ceiling and tells you what that ceiling is",
        "The CPU bar in /resources used to overflow past the end of the line on a busy multi-core container, and the \u26a0\ufe0f marker appeared at a fixed 70% even when the alert was set to fire at 400%. Both now scale to the machine you actually have",
    ],
    "0.21.1": [
        "Memory readings were wrong. The bot reported your server as using almost all its RAM when Unraid's own dashboard said about half. It was counting the disk cache as used memory, which Linux frees the moment anything needs it",
        "/server now shows the real figure and lists the reclaimable cache separately, so \"55% used but almost nothing free\" finally makes sense",
        "Memory alerts were never affected: they always used the percentage, which was correct. Only the gigabyte figure was wrong",
    ],
    "0.21.0": [
        "UPS monitoring, over the network. The bot now reads your UPS from a NUT server, so the UPS does not have to be plugged into the machine running the bot. It alerts when the mains drops, when the battery gets low, and when the UPS is overloaded or on bypass",
        "New /ups command shows battery, runtime left, load and input voltage",
        "On by default. If it cannot find a NUT server it stays quiet rather than nagging you, and you can turn it off in /manage \u2192 \u2699\ufe0f Features",
        "A UPS it cannot read is reported as \"unavailable\", never as healthy. Silence from a monitor is not the same as good news",
    ],
    "0.20.0": [
        "No more false parity alarms - a parity sync or disk rebuild is now reported as progress (\"45% complete\"), not as a disk problem, and you get a message when it finishes. A genuinely failed disk still alerts during a sync",
        "Unraid's own notifications can now reach Telegram - SMART warnings, disk errors, share-full and parity results in the same place as everything else. Off by default; turn it on in /manage → Features",
        "Set how chatty it is - the notification button cycles WARNING+ (default), ALERT only, or everything including INFO, and applies instantly",
    ],
    "0.19.0": [
        "Four broken buttons fixed - array threshold options no longer fail silently after saving, Stop buttons on memory alerts now work even with memory management off, and \"Re-mute 1h\" means 1 hour rather than 60",
        "Commands now autocomplete - type / in Telegram to see every command this bot actually has enabled",
        "/manage panels have Back and Refresh buttons, so Status, Resources, Server and Disks are no longer dead ends",
        "/pull keeps your GPU - nvidia device access, custom runtimes and extra groups now survive a container update",
        "A button that fails now says so instead of spinning forever",
    ],
    "0.18.0": [
        "Memory warnings now show your top 5 memory users, and Stop buttons are sorted so the biggest win is always the top button",
        "New memory restart list - pick containers (like Plex) that just need a bounce to give memory back, and pressure alerts offer a one-tap 🔄 Restart. Set it up in /manage → Features",
    ],
    "0.17.0": [
        "Memory pressure alerts now show how much RAM each container is using right on the Stop buttons, so you can free the most memory first",
        "When a container is stopped to free memory, the bot tells you how much it was using and how much system memory is now free",
    ],
    "0.16.0": [
        "Health check in the Unraid dashboard - the container now reports healthy/unhealthy in docker ps and the Unraid UI, no setup needed",
        "No more lost boot alerts - alerts queued before your first /start are retried if Telegram is flaky during delivery, instead of vanishing",
    ],
    "0.15.0": [
        "Auto-heal that doesn't give up - containers that stay unhealthy after a restart are now retried up to your limit, failed restarts are reported honestly, and the give-up escalation actually fires",
        "Image-update alerts remember what they've told you - restarting the bot no longer re-announces updates you've already seen",
    ],
    "0.14.3": [
        "Chattier assistant - ask for the server status as a story, a captain's log, or a haiku and it'll play along with real numbers, while still staying focused on your server",
    ],
    "0.14.2": [
        "Cleaner AI replies - chat and /diagnose answers now render bold, italics and code properly instead of showing raw ** asterisks",
    ],
    "0.14.0": [
        "Turn features on from Telegram - /manage → ⚙️ Features explains and enables image-update alerts and lets you pick auto-heal containers, no config file editing",
    ],
    "0.13.0": [
        "Smarter diagnostics - /diagnose now reads full container state (health, volumes, ports, restart policy) and knows which alert triggered it, for more accurate fixes",
    ],
    "0.12.0": [
        "Image-update detection - notified when a newer image is available (opt-in: image_updates.enabled)",
        "Auto-heal - auto-restart unhealthy containers (opt-in: auto_heal.containers)",
        "Tests now run in CI on every change",
    ],
}

# A2: /pull keeps the old container until the new one proves it stays up.
# A replacement with a healthcheck must report healthy within this long; one
# still "starting" at the deadline is left running and the old one is kept.
PULL_HEALTHY_TIMEOUT_SECONDS = 90
# A replacement without a healthcheck must stay running, unrestarted, this long.
PULL_STABLE_SECONDS = 10
PULL_READY_POLL_SECONDS = 1.0
# Output kept in the bot log from a replacement that failed, before it is removed.
PULL_FAILED_LOG_TAIL_LINES = 20

# B3: "while I was away" report, off-host heartbeat.
# The bot writes what it was doing (time, version, running containers) this
# often, so a restart can tell how long it was gone and what was running.
LAST_ALIVE_PATH = "data/last_alive.json"
LAST_ALIVE_WRITE_SECONDS = 300
# A gap between that record and the next start longer than this is reported
# on the startup message. Shorter ones are an ordinary restart or update.
OFFLINE_GAP_REPORT_SECONDS = 600
# Autostart brings containers up in order, some with delays, so the "did not
# come back" check waits this long after Docker first answers.
OFFLINE_CENSUS_GRACE_SECONDS = 300
OFFLINE_CENSUS_MAX_BUTTONS = 20
OFFLINE_CENSUS_MAX_LISTED = 30
# Bounds the container list kept in last_alive.json.
LAST_ALIVE_MAX_CONTAINERS = 500
# The server's boot time is asked for once, at startup.
BOOT_TIME_LOOKUP_TIMEOUT_SECONDS = 10
# One GET per heartbeat to bot.heartbeat_url, never retried within a beat.
HEARTBEAT_URL_TIMEOUT_SECONDS = 10

# Round 1 stream A: the "did not come back" census waits for autostart to finish.
# Unraid starts containers one after another, some with a wait between them, so
# after the grace period the list of missing containers must stay the same for
# this long (two reconcile passes) before it is sent.
OFFLINE_CENSUS_SETTLE_SECONDS = 60
# A list that keeps changing is sent anyway this long after Docker first answered.
OFFLINE_CENSUS_CAP_SECONDS = 900

# B1: Unraid capacity episodes and explicit alert kinds.
# A cache pool past this share of its filesystem gets an alert: a full pool
# stops Docker writes while the array can still sit half empty.
UNRAID_CACHE_USAGE_THRESHOLD = 85
# Array and cache capacity episodes close this many percentage points under
# the threshold. A ratio of the threshold (85 -> 76.5) would make the user
# free several terabytes before hearing the problem is over.
CAPACITY_RECOVERY_MARGIN_PERCENT = 5

# Array polls in a row without a parity status before an open run is closed as
# unknown (15 minutes at the default interval)
PARITY_STATUS_GAP_POLLS = 3
# What an Unraid alert is about, passed as on_alert(kind=...) so its threshold
# buttons do not depend on the headline's wording. Each value is also the
# metric key of the arr_thresh:/srv_thresh: picker it opens.
ALERT_KIND_CPU_TEMP = "cpu_temp"
ALERT_KIND_CPU_USAGE = "cpu_usage"
ALERT_KIND_MEMORY = "memory"
ALERT_KIND_ARRAY_CAPACITY = "capacity"
ALERT_KIND_DISK_TEMP = "disk_temp"
ALERT_KIND_CACHE_USAGE = "cache_usage"

# B2: live log-watching list and the new-container prompt.
NEW_CONTAINER_DISMISSED_PATH = "data/log_watch_dismissed.json"  # names answered "Not now"
# Oldest "Not now" answers are forgotten past this, so a host that churns
# through generated names cannot grow the file without bound.
NEW_CONTAINER_DISMISSED_MAX = 500
# Prompts a Telegram outage swallowed, retried on the Docker reconcile pass.
NEW_CONTAINER_PENDING_MAX = 20
# Names already asked about (or seen at startup) in this run, never asked again.
NEW_CONTAINER_SEEN_MAX = 2000

# C2: useful replies for installs without an AI key.
# /diagnose without a provider shows Docker's facts and the tail of the logs
# it already fetched: at most this many lines, cut to this many characters so
# the facts and the tail fit one Telegram message.
DIAGNOSE_FACTS_LOG_LINES = 15
DIAGNOSE_FACTS_LOG_CHARS = 1500
DIAGNOSE_FACTS_ERROR_CHARS = 300
# Plain text with no chat handler gets one pointer per user in this window,
# so someone typing several lines is not answered with the same note each time.
NO_CHAT_REPLY_COOLDOWN_SECONDS = 300

# C1: silent delivery for non-urgent messages, and quiet hours.
# Default window when quiet_hours is turned on without start/end, in the
# bot's timezone (TZ, default Europe/London).
QUIET_HOURS_DEFAULT_START = "23:00"
QUIET_HOURS_DEFAULT_END = "07:00"
# The startup message waits up to this long for the notification relay's
# first poll, so a relay that cannot fetch is listed there and not only on
# /health. Only while the relay is running.
NOTIFICATION_FIRST_POLL_WAIT_SECONDS = 5.0

# D2: command and panel UX.
# /status offers a details button for at most this many stopped or unhealthy
# containers; the rest are counted, so the keyboard stays one screen tall.
STATUS_DRILL_DOWN_MAX = 8
# Threshold ladders for /manage → Thresholds and the alert pickers.
UNRAID_MEMORY_USAGE_STEPS = [80, 85, 90, 95, 98]
NUT_BATTERY_CHARGE_STEPS = [20, 30, 40, 50, 60, 70, 80]
NUT_LOAD_STEPS = [60, 70, 80, 90, 95]

# D1: alert headlines and alert buttons.
# Disk status faults (disabled, missing, wrong disk). Picks the Disks button;
# the threshold table has no entry for it, so it gets no Adjust row.
ALERT_KIND_DISK_STATUS = "disk_status"
# Exact callback data of the Disks button on disk alerts: the /disks view as a
# new message, so the alert it was tapped on keeps its text and buttons.
DISKS_VIEW_CALLBACK = "arr_disks"
# "Auto-heal this" on an unhealthy alert, its confirm and its cancel.
HEAL_ADD_PREFIX = "heal_add:"
HEAL_YES_PREFIX = "heal_yes:"
HEAL_NO_CALLBACK = "heal_no"
