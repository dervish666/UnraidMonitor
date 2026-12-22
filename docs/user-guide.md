# UnraidMonitor User Guide

This guide walks you through everything the bot can do, from first-run setup to advanced features.

---

## Table of Contents

- [Getting Started](#getting-started)
- [Understanding Alerts](#understanding-alerts)
- [Container Management](#container-management)
- [Unraid Server Monitoring](#unraid-server-monitoring)
- [UPS Monitoring](#ups-monitoring)
- [Alert Control](#alert-control)
- [Quiet Hours and the Heartbeat](#quiet-hours-and-the-heartbeat)
- [AI Features](#ai-features)
- [Optional Features](#optional-features)
- [Tips & Best Practices](#tips--best-practices)

---

## Getting Started

### First Run

After installing the bot container (see [README](../README.md#installation) for installation steps), message your bot on Telegram and send `/start`.

The **setup wizard** will guide you through:

1. **Unraid connection** — Enter your Unraid server IP. The wizard auto-detects whether to use HTTPS or HTTP and tests the connection. It then asks whether to forward Unraid's own notifications (SMART warnings, disk errors, parity results) to Telegram; you can change that later in `/manage` → Features.

2. **Container classification** — The wizard scans your running Docker containers and sorts them into categories:
   - **Priority** — Critical containers that should never be killed during memory pressure (e.g., databases)
   - **Protected** — Cannot be controlled via Telegram commands (safety net)
   - **Watched** — Logs are actively monitored for errors
   - **Killable** — Can be killed during memory pressure events
   - **Ignored** — Hidden from status reports

   If you have an AI provider configured, unknown containers get classified automatically. Otherwise, they default to sensible categories based on name patterns (e.g., `mariadb` is auto-classified as priority).

3. **Review & adjust** — Toggle containers between categories using inline buttons, then confirm. The bot saves `config.yaml` and restarts itself.

### After Setup

Once running, the bot immediately begins:
- Watching Docker events (crashes, starts, stops)
- Streaming logs from watched containers for error detection
- Polling resource usage (CPU/memory) at configured intervals
- Monitoring Unraid server health (if configured)

You'll receive a startup message: anything that needs a look comes first, then one summary line. If the bot was offline for more than 10 minutes, or the server rebooted, it also says for how long. Once Docker has answered for five minutes and Unraid's autostart has stopped bringing containers back (usually decided within 15 minutes of Docker answering), one alert lists any container that was running before the gap and is not running now, each with a ▶️ Start button that asks before it starts anything. Protected containers are listed without a button.

### Re-Running Setup

Send `/setup` anytime to reconfigure. It merges non-destructively with your existing config — thresholds, Unraid connection details, and custom settings are preserved.

---

## Understanding Alerts

The bot sends different types of alerts, each with tappable inline buttons so you can respond instantly.

Problems ring your phone. Good news does not: recoveries, 6-hourly reminders, digests and progress messages arrive silently. A threshold alert (server CPU, memory, disk temperature, array or cache pool usage, UPS load, container resources) fires once, reminds you every 6 hours while the problem lasts, and sends one recovery when it clears.

### Crash Alerts

**What it looks like:**
```
🔴 CONTAINER CRASHED: radarr

Exit code: 137 (OOM killed)
Image: linuxserver/radarr:latest
Uptime: 2h 34m
```

**What it means:** A container stopped unexpectedly. The exit code tells you why:
- **137** — OOM killed (ran out of memory)
- **143** — Received SIGTERM (graceful shutdown signal)
- **139** — Segmentation fault (crash in the application)
- **1** — General application error

**What to do:** Tap the buttons below the alert:
- **🔄 Restart** asks for confirmation, then restarts the container
- **📋 Logs** shows recent log output, to see what happened
- **🔍 Diagnose** gives an AI analysis of what went wrong, or Docker's facts and the recent log lines without AI
- **🔕 Mute 1h / 24h** silences alerts for this container for a while

### Recovery Alerts

**What it looks like:**
```
✅ radarr recovered and is running again.
```

**What it means:** A container that previously crashed has started successfully. This closes the loop — you know the problem resolved itself (or your restart worked).

Recovery alerts arrive silently and have a 5-minute cooldown to prevent spam if a container is flapping between crashed and running states. A recovery is only sent after its crash alert got through.

### Restart Loop Alerts

**What it looks like:**
```
🔄🔴 RESTART LOOP: radarr

Crashed 5 times in the last 10 minutes!
```

**What it means:** This is an escalated alert. The container keeps crashing and restarting. Something is fundamentally wrong — maybe a config issue, missing dependency, or corrupted data.

**What to do:** Don't just keep restarting it. Tap **🔍 Diagnose** for AI analysis, or **📋 Logs** to read the full output. You may need to check the container's config or volume mounts.

### Log Error Alerts

**What it looks like:**
```
⚠️ ERRORS IN: sonarr

Found 3 errors in the last 15 minutes

Latest: Database connection failed: timeout
```

**What it means:** The container is running, but its logs contain error messages matching your configured patterns (e.g., "error", "exception", "fatal").

**What to do:**
- **🔇 Ignore Similar** stops alerts for lines like this one, for a known harmless error (see [Ignoring Errors](#ignoring-errors))
- **📋 Logs** shows more context around the error
- **🔍 Diagnose** explains what the errors mean

### Resource Alerts

**What it looks like:**
```
⚠️ HIGH MEMORY USAGE: plex

Memory: 92% (threshold: 85%)
        7.4GB / 8.0GB limit
Exceeded for: 3 minutes
```

**What it means:** A container has exceeded its CPU or memory threshold for longer than the sustained period (default: 2 minutes). This isn't necessarily a problem — Plex transcoding is expected to use lots of CPU, for example.

**What to do:** If this is expected behavior, tap **⚙️ Raise CPU threshold** (or memory) to pick a new threshold (it applies at once and is saved), or mute the container. If unexpected, diagnose or restart.

### Unhealthy Alerts

A container whose Docker HEALTHCHECK reports `unhealthy` gets an alert with Restart, Logs, Diagnose and **🔕 Mute 1h**. If auto-heal could take it on, there is also a **🩹 Auto-heal this** button that adds it to the auto-heal list after a confirmation. A container that was already unhealthy when the bot started is announced too.

---

## Container Management

### Viewing Status

**`/status`** shows all running containers with a summary of their state, plus a button for each stopped or unhealthy one (up to 8) that opens its details.

**`/status plex`** shows details for a specific container: status, health, uptime, image, start time and CPU and memory use.

Partial names work: `/status rad` matches `radarr`.

### Viewing Resources

**`/resources`** — Shows CPU and memory usage for all containers with progress bars.

**`/resources plex`** — Detailed stats for one container including configured thresholds.

### Reading Logs

**`/logs radarr`** — Shows the last 20 lines of container logs.

**`/logs radarr 100`** — Shows the last 100 lines.

You can also tap the **📋 Logs** button on any alert.

### Diagnostics

**`/diagnose radarr`** sends recent logs to your configured AI provider for analysis. Without an AI provider it shows what Docker knows instead: the health check, an OOM kill, how often Docker restarted it, the restart policy, the image and the last log lines, with credentials redacted.

With AI, the response comes in two parts:

1. **Brief analysis** — A quick summary of what's happening, shown immediately with action buttons:
   - **📋 More Details** — Tap for an in-depth analysis with root causes and fix suggestions
   - **🔄 Restart** — Quick restart if the diagnosis suggests it
   - **📋 Logs** — View the raw logs

2. **Detailed analysis** — Only loaded when you tap More Details, to save AI API costs.

**Tip:** You can reply `/diagnose` directly to any crash, error, or restart loop alert — the bot automatically extracts the container name.

### Controlling Containers

**`/restart radarr`** — Shows a confirmation prompt:

```
🔄 Restart radarr?

Current status: running

[✅ Confirm]  [❌ Cancel]
```

Tap **✅ Confirm** to proceed, or **❌ Cancel** to abort. The same pattern applies to `/stop`, `/start`, and `/pull`.

**`/pull radarr`** pulls the image tag the container follows and recreates the container with the same configuration. This is effectively an update. The bot preserves all container settings (volumes, ports, environment variables, networks, etc.) during recreation.

The old container is kept, stopped and renamed, until the new one proves itself: healthy within 90 seconds, or, without a healthcheck, still running 10 seconds later with no restarts. So a pull takes up to about 90 seconds longer than the download. If the new container exits, restarts or turns unhealthy, the bot removes it and puts the old one back. If the new one is still starting after 90 seconds, both are kept and the reply names the old one. While the old container is set aside its restart policy is `no`, so a reboot cannot start both copies; a rollback puts its own policy back. If Docker refuses to change the policy, the update stops before anything is replaced and the old container is put back; if putting it back fails, the reply says what to do. A container pinned to a digest (`image@sha256:…`) is refused, because there is no newer tag to pull, and so is one started with `--rm`, because stopping it would delete the rollback.

**Protected containers** (listed in `config.yaml`) cannot be controlled via Telegram — this prevents accidentally stopping critical services like databases.

---

## Unraid Server Monitoring

These commands require `UNRAID_API_KEY` to be configured.

### Server Overview

**`/server`** gives a quick overview of CPU usage, memory and uptime.

**`/server detailed`** adds memory used and total, the reclaimable disk cache, an array summary, and one line per cache pool with its usage, temperature and status.

Unraid's API does not report CPU temperature, so neither view shows it and the `cpu_temp` threshold has nothing to compare against yet.

### Array Status

**`/array`** shows array state (started/stopped), total capacity, usage, and a summary of disk health.

**`/disks`** lists each disk's capacity, usage, temperature and array status (`OK`, `DSBL` and so on). Disks are named the way Unraid's web UI names them ("Disk 3", "Parity disk"), and a fault is spelled out with its code, such as "🔴 Disk 3: 4.0TB • disabled (DSBL)". During a parity sync or rebuild, the disk being written shows as being rebuilt instead of a fault. A slot with no disk assigned shows as "⚪ Disk 2: empty (NP)" and never alerts; a missing or emulated disk still does. SMART attributes are not read.

### Server Alerts

The bot automatically monitors and alerts on:
- CPU usage sustained above threshold
- Memory usage exceeding threshold
- Disk temperatures exceeding threshold
- Array usage exceeding threshold
- Cache pool usage exceeding threshold (`cache_usage`, default 85%), one alert per pool
- The Unraid API not answering

The CPU, memory, temperature and capacity alerts have an **⚙️ Adjust Threshold** button, and `/manage` → **🎚️ Thresholds** lists those thresholds with buttons to change them. The server memory alert is off while memory management (`memory_management.enabled`) is on, because the memory monitor handles memory pressure then; its threshold is hidden from the panel too.

_UPS alerts are separate and come from a NUT server rather than Unraid's API. See [UPS Monitoring](#ups-monitoring)._

### Parity Operations

While a parity sync or disk rebuild is running, the target disk legitimately reports as invalid. The bot reports this as progress ("ℹ️ Parity operation running", with the percentage and speed in the message) rather than a disk fault, and sends a message when it completes, is cancelled, or fails. A genuinely failed disk still alerts normally during a sync.

### Unraid Notifications (opt-in)

The bot can forward Unraid's own notification feed — the one behind the bell icon in the web UI — into Telegram: SMART warnings, disk errors, share-full warnings, parity results, plugin updates.

Turn it on with `/manage` → ⚙️ Features → 🔔. A second button sets how much gets through:

| Level | Forwards |
|---|---|
| `WARNING` (default) | Warnings and alerts |
| `ALERT` | Alerts only — the quietest setting |
| `INFO` | Everything, including routine notices like "Backup done" |

Enabling or disabling restarts the bot; changing the level applies immediately. On first run it records what is already in the feed rather than replaying your backlog, and it remembers what it has sent across restarts.

All thresholds are configurable in the `unraid.thresholds` section of `config.yaml`, or from `/manage` → **🎚️ Thresholds**.

---

## UPS Monitoring

The bot reads your UPS from a [NUT](https://networkupstools.org/) (Network UPS Tools) server. NUT works over the network, so the UPS does not have to be plugged into the machine running the bot. That also means it works when the UPS is attached to a different box entirely.

### Setting it up

You need a NUT server somewhere on your network. On Unraid, that is the **NUT** plugin from Community Apps. Check it works there first:

```bash
upsc myups
```

Then let the bot reach it. `upsd` listens on `127.0.0.1` only by default, which a container cannot get to, so add this to `upsd.conf` and restart `upsd`:

```
LISTEN 0.0.0.0 3493
```

That one line is the most common reason UPS monitoring does not work.

If your NUT server runs on the same machine as Unraid, the bot finds it automatically from your `unraid.host` setting. Otherwise set `nut.host` in `config.yaml`. If `upsd` requires a login for reads, which most do not, put `NUT_USERNAME` and `NUT_PASSWORD` in `config/.env`.

### Checking on it

**`/ups`** shows the current state:

```
🔌 UPS Status

APC Back-UPS 1500
✅ On line, mains present (OL)

Battery: 100% • 1h 12m left
Load: 34% (about 306W of 900W)
Input: 241.0V
```

**`/ups detailed`** dumps every variable the UPS reports, which is useful when you want a value the summary does not show.

### What it alerts on

| Situation | What you get |
|---|---|
| Mains lost (`OB`) | Alert with battery percentage and runtime left |
| Mains back (`OL`) | Recovery message saying how long you ran on battery |
| Low battery (`LB`) | Separate, louder alert. This is the shut-things-down moment |
| Replace battery (`RB`) | Once a day, not every poll |
| Overloaded (`OVER`) | Alert. Runtime on battery will be shorter than you expect |
| On bypass (`BYPASS`) | Alert. There is no battery protection while this is set |
| Battery below 50% | Only while actually on battery, so recharging stays quiet |
| Load above 80% | Alert, with watts when the UPS reports its rated capacity |

A runtime calibration (`CAL`) does **not** alert. Calibration puts the UPS on battery deliberately, the same way a parity sync writes to a disk deliberately.

### When it cannot see the UPS

If the bot cannot reach `upsd`, `/ups` and `/health` both say **unavailable** and print the error. They never show a UPS the bot cannot read as healthy, because a monitor that has lost contact knows nothing, and "no alerts" would otherwise look like good news.

Losing a NUT server that was previously working sends an alert after three failed polls in a row, so one dropped poll in the middle of the night does not wake you up.

### Turning it off

UPS monitoring is on by default, but it does nothing at all until it finds a NUT server, and it never alerts about one it has never reached. If you want it off entirely, `/manage` → **⚙️ Features** → **⚪ Disable UPS monitoring**. The bot restarts to apply it.

**In `config.yaml`:**

```yaml
nut:
  enabled: true
  host: ""            # blank falls back to unraid.host
  port: 3493
  ups_name: ""        # blank auto-picks when there is only one UPS
  poll_seconds: 60
  thresholds:
    battery_charge: 50
    load: 80
```

---

## Alert Control

### Muting Alerts

Temporarily silence alerts without fixing the underlying issue.

**`/mute radarr 2h`** mutes radarr alerts for 2 hours.

Duration formats: `30m` (minutes), `2h` (hours), `1d` (days), `1w` (weeks).

Server, array and UPS alerts carry their own **🔇 Mute 1h** and **🔇 Mute 24h** buttons. Each mutes its own kind only: the server alert's button leaves array and UPS alerts alone. The confirmation has an **Unmute** button. `/mute_server` mutes everything, UPS included. `/unmute_server` clears the lot, and anything still wrong is announced again.

**`/unmute radarr`** removes the mute early.

**`/mute_server 1d`** and **`/mute_array 1d`** mute all server or array alerts. The hyphenated spellings (`/mute-server`) still work.

**`/mutes`** shows all active mutes with their expiry times.

Mute expiry is shown contextually:
- Same day: "until 14:30"
- Tomorrow: "until tomorrow 14:30"
- Further out: "until Feb 26 14:30"

You can also mute directly from alert buttons. Container alerts carry **🔕 Mute 1h**, and crash and resource alerts add **🔕 Mute 24h**.

### Ignoring Errors

For recurring harmless errors, create ignore patterns so they stop triggering alerts.

#### From an Alert

When you receive a log error alert, tap **🔇 Ignore Similar**. With AI, the model picks the part of the error that identifies it, and the bot stores that as plain text that must appear in the error; it never runs a regex a model wrote. Without AI, it ignores the error line itself with the timestamp removed. If the alert is old enough that the full line has aged out of the bot's recent errors, and the button holds only the start of it, the bot says so rather than ignore more than you picked.

#### From Recent Errors

**`/ignore`** — Shows recent errors from all watched containers as a selection UI:

```
🔇 Recent errors in radarr (last 15 min):

1. Authentication token expired
2. Database connection timeout
3. Failed to parse XML response

[☑ 1]  [☐ 2]  [☐ 3]
[Select All]  [Deselect All]
[✅ Ignore Selected]  [❌ Cancel]
```

Toggle individual errors by tapping their number buttons (☐ → ☑ and back). Use **Select All** to grab everything, then **✅ Ignore Selected** to save them. Credentials in an error line are redacted from the reply.

#### Managing Ignores

**`/ignores`** — List all active ignore patterns.

You can also manage ignores through the `/manage` dashboard (see below).

### The Manage Dashboard

**`/manage`** opens an interactive dashboard with these buttons:

- **📊 Status**, a quick container overview
- **📈 Resources**, a resource usage summary
- **🖥️ Server**, Unraid server info
- **💾 Disks**, disk status
- **📝 Manage Ignores** to browse and delete ignore patterns
- **🔕 Manage Mutes** to browse and remove active mutes
- **⚙️ Features** to turn optional monitors on or off and choose watched logs (see [Optional Features](#optional-features))
- **🎚️ Thresholds**, the server, array, cache and UPS thresholds with their current values (CPU temperature is not reported by Unraid's API, Memory is hidden while memory management is on, and UPS rows appear once a NUT server has answered). Tap one for a picker; the change applies at once and is saved. Shown when Unraid or UPS monitoring is on

Each sub-view includes per-item **🗑** delete buttons and a **⬅️ Back** button to return to the dashboard.

---

## Quiet Hours and the Heartbeat

### Quiet Hours

Off by default. Inside the window only urgent alerts make a sound: crashes, disk faults, the UPS on battery, low battery or forced shutdown, critical memory, the Unraid API down, ALERT-level Unraid notifications and auto-heal giving up. Everything else still arrives, silently, so nothing is held back or lost.

```yaml
quiet_hours:
  enabled: true
  start: "23:00"   # in the TZ timezone (default Europe/London)
  end: "07:00"     # an end before the start runs across midnight
```

`/health` shows the window and whether it is in force now.

### Off-Host Heartbeat

The container's Docker healthcheck cannot tell you the server itself died. For that, set `bot.heartbeat_url` to a push monitor such as [Healthchecks.io](https://healthchecks.io) or an Uptime Kuma push monitor:

```yaml
bot:
  heartbeat_url: "https://hc-ping.com/your-uuid"
```

The bot pings it every 60 seconds while its monitors are running. When the pings stop, because the bot, Docker or the whole server went down, that service alerts you. `/health` shows the last ping with the URL cut to its host, so the token in the path never appears in Telegram or the logs.

---

## AI Features

AI features require at least one LLM provider: Anthropic Claude, OpenAI, or Ollama. The bot works without AI. You still get every alert and command; `/diagnose` shows Docker's facts and the recent log lines instead of an analysis, Ignore Similar ignores the error line itself, and a plain-text message gets a pointer instead of a chat reply.

### What Uses AI

| Feature | Description |
|---------|-------------|
| `/diagnose` | Analyzes container logs and suggests fixes |
| Smart ignore patterns | Picks the identifying text from an error example |
| Natural language chat | Understands questions like "what's wrong with plex?" |
| Container classification | Helps categorize unknown containers during setup |

### Natural Language Chat

Instead of memorizing commands, just ask questions:

- "Is anything crashing?"
- "Why is plex using so much memory?"
- "Show me the last 50 lines from sonarr"
- "Restart radarr" — the bot will show confirmation buttons

Follow-up questions work too. After asking about a container, you can say "restart it" or "show me the logs" without repeating the name.

Chat also needs the Docker connection. Without it, or without an AI provider, a plain message gets a pointer saying what is missing (at most once every 5 minutes).

### Switching Providers

**`/model`** — Shows your configured providers with their available models:

1. Tap a provider (e.g., Anthropic, OpenAI, Ollama)
2. Choose a model from the list
3. Models without tool support are marked "(no tools)" — NL chat actions may be limited

You can also type the choice directly:

- **`/model sonnet`** — set the global default model (family names `sonnet`, `haiku`, `opus` resolve to the latest available release)
- **`/model chat sonnet`** — use a different model just for natural-language chat
- **`/model diagnose haiku`** — use a cheaper model for `/diagnose`
- **`/model analyze haiku`** — use a cheaper model for ignore-pattern generation
- **`/model chat default`** — reset a feature back to the global default

Per-feature overrides let you spend on a capable model where it matters (chat) and a cheap one where it doesn't (pattern analysis). Your selection is persisted across bot restarts.

---

## Optional Features

Two monitors are off by default and one, UPS monitoring, is on. You can toggle any of them from Telegram (open **`/manage`** and tap **⚙️ Features**) or by editing `config.yaml`. The same panel chooses which containers' logs are watched.

### Log Watching

**`/manage` → ⚙️ Features → 👀 Configure log watching** opens a picker of your containers. Tap to select, then **💾 Save**. It applies live, with no restart, and is saved to `config.yaml`.

When a container appears that the bot has never seen, it asks once: watch its logs? **Not now** is remembered. Turn the question off with `log_watching.new_container_prompt: false`.

### Image-Update Detection

Checks once a day whether a newer image is available for your containers, then sends a single digest listing what's outdated, each with a one-tap **Pull** button.

**Enable it:** `/manage` → **⚙️ Features** → **✅ Enable image updates**. Because the check only runs at startup, the bot restarts itself to apply the change.

What you'll see:

```
⬇️ Image updates available (3)

• radarr — linuxserver/radarr:latest
• sonarr — linuxserver/sonarr:latest
• plex — plexinc/pms-docker:latest

[⬇️ Pull radarr] [⬇️ Pull sonarr] [⬇️ Pull plex]
```

Tapping **Pull** runs the same confirm-then-recreate flow as `/pull`, preserving all container settings. The same update isn't re-announced after a restart.

**In `config.yaml`:**

```yaml
image_updates:
  enabled: true
  poll_interval_hours: 24   # minimum 1
```

### Auto-Heal

Automatically restarts a container when it reports an unhealthy Docker HEALTHCHECK — useful for apps that occasionally wedge but recover on a restart. A **storm guard** stops restart loops: after `max_restarts` attempts within `window_minutes`, it gives up and sends an escalation alert instead of restarting forever. Protected containers are never auto-healed.

**Enable it:** `/manage` → **⚙️ Features** → **🩹 Configure auto-heal**, then tap to select which containers should be healed. Tap **💾 Save** — this applies live, with no restart.

**In `config.yaml`:**

```yaml
auto_heal:
  enabled: true
  containers:
    - radarr
    - sonarr
  max_restarts: 3       # give up after this many restarts in the window
  window_minutes: 60    # rolling window for the restart count
```

When auto-heal gives up on a container, you get an alert so you can investigate manually rather than the bot silently looping.

---

## Tips & Best Practices

### Partial Name Matching

Most commands accept partial container names. `/logs rad` matches `radarr`. If multiple containers match, the bot shows all matches and asks you to be more specific.

### Protected Containers

Add critical containers to `protected_containers` in `config.yaml`:

```yaml
protected_containers:
  - unraid-monitor-bot  # Don't let the bot restart itself
  - mariadb
  - postgresql14
```

Protected containers cannot be restarted, stopped, started, or pulled via Telegram — even through natural language chat.

### Multiple Users

Multiple Telegram users can control the bot. Add all user IDs to `TELEGRAM_ALLOWED_USERS`:

```
TELEGRAM_ALLOWED_USERS=123456789,987654321
```

Mutes and ignores are global — if one user mutes a container, it's muted for everyone. Each user's NL chat history and pending confirmations are tracked separately.

### Memory Pressure Management

Enable with caution in `config.yaml`:

```yaml
memory_management:
  enabled: true
```

When memory passes the warning threshold, the alert shows the top 5 memory
users (largest first) with one-tap buttons: **🔄 Restart** for containers on
your memory restart list and **⏹ Stop** for killable ones, both sorted by how
much memory they'd free.

When system memory exceeds the critical threshold:
1. The bot warns you and starts a countdown
2. After the delay, it kills the lowest-priority killable container. If memory has
   dropped back under the threshold by then, it leaves the container running and says so
3. If memory is still critical, it waits and kills the next one
4. When memory drops below the safe threshold, the bot offers to restart killed containers

Tap **❌ Don't stop it** or use `/cancel_kill` during the countdown to call it off.
Nothing else is stopped until memory drops and becomes critical again. Tapping
**⏹ Stop**, or **🔄 Restart** on the container it names, also ends the countdown, but if memory is still
critical a few minutes later the bot picks the next container.

**The memory restart list** is for services that grab memory and only give it
back after a bounce (Plex is the classic case) — a restart usually fixes the
pressure without losing the service. Choose the containers from Telegram via
**/manage → Features → 🧠 Configure memory restarts**; changes apply
immediately, no bot restart needed. Restarting the container that's about to
be auto-killed also cancels the countdown.

### Keeping Noise Down

- **Raise thresholds** for containers that naturally run hot (e.g., Plex transcoding)
- **Use ignore patterns** for known harmless log errors
- **Mute during maintenance** with `/mute_server 1h` before you start working on the server
- **Set quiet hours** so only urgent alerts ring overnight (see [Quiet Hours](#quiet-hours))
- **Tune the cooldown**: `cooldown_seconds` in log watching controls how often the same container can trigger error alerts (default: 15 minutes)

### Getting Help

Send `/help` to see command categories. Tap any category button to see its commands, and use **⬅️ Back** to return. It lists only the commands your setup has, so a command for a feature you have not configured does not appear.

Send `/health` to check bot version, uptime, and whether all monitors are running correctly. It also shows the off-host heartbeat, quiet hours, when each monitor last succeeded, and a warning if regex ignores are paused because their worker could not start.
