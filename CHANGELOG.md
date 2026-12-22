# Changelog

All notable changes to UnraidMonitor will be documented in this file.

## [Unreleased]

### Changed
- **Anthropic library 0.102 → 2.23** (API version 2026-10-21), with multidict 7.3, pydantic-settings 2.16.4 and charset-normalizer 3.5.3. Nothing to change in a normal setup. If you point `ANTHROPIC_BASE_URL` at your own proxy, the API key now arrives as `Authorization: Bearer` instead of `X-Api-Key`.

## [0.25.0] - 2026-12-22

A reliability release from a four-model review of the whole bot. No new settings.

### Changed
- **Memory pressure stops are easier to call off.** The countdown gives every chat that received the alert its full time to answer, and the button now says "Don't stop it". If memory has dropped back under the threshold when the countdown ends, the container is left running and the bot says so. If memory is still critical after a countdown that stopped nothing, the bot picks another container, unless you tapped "Don't stop it".
- **The restart question after a memory stop is checked against the memory at that moment.** Yes does not start the container while memory is at or above the warning threshold, and the question stays open. It is asked again if Telegram loses it, and withdrawn if memory climbs while it is still being sent.
- **Threshold buttons say what they change**, "Raise CPU threshold" or "Raise memory threshold".
- **Fewer and cheaper Docker calls.** One container list per poll, single-shot memory reads, one registry lookup per image, and a stopped container's log is read once instead of again and again. AI libraries load only when they are used.

### Fixed
- **Crash after a recovery.** A container that crashed, recovered and crashed again soon after was silent the second time.
- **Unhealthy containers.** The alert could be lost when the container recovered and failed again quickly, was renamed, when many events arrived at once, or when Docker could not be asked about it at that moment.
- **Unraid notification relay.** Unread notifications past the 25th were never relayed (it now reads up to 200), and one that Telegram refused was forgotten if the bot restarted.
- **Power cuts.** A second cut within a minute of the first could go unreported, and an "UPS back on mains" still waiting to be sent could be dropped.
- **Parity.** A check's errors were not reported when its start message had been refused, when the next run started before the result was sent, or when the error count arrived late. A rebuild straight after a read-only check is no longer reported as a disk fault.
- **Disks.** A disk whose fault changes alerts again, and a poll with no status for a disk no longer counts as recovered. /disks shows ❔ for it instead of a tick.
- **A slow or unreachable Telegram held up memory monitoring.** The memory check no longer waits for it. As before, a container you listed as killable is still stopped when no chat can be reached, and the result arrives when Telegram is back.
- **Old memory buttons could act on a different countdown or container.** Each countdown has its own button, and one from an earlier countdown is refused.
- **Docker not answering during memory pressure** was silent. It is now an alert, and the bot keeps retrying.
- **Restarting the bot in the middle of a /pull could leave the original stopped with no replacement.** A restart or shutdown waits for the swap. /pull also keeps the container's shutdown grace period (`StopTimeout`).
- **Tapping Confirm twice, or Confirm after Cancel, could act twice or act anyway.** The first tap decides.
- **Removed and recreated containers.** A deleted container could stay listed as running, and a stopped container could disappear from the bot after an update.
- **Unraid API.** Two polls reconnecting at once closed each other's session, and a timeout could leave /health showing a dead connection as connected.
- /ups gives the same answer twice in a row during a polling outage.
- The setup wizard can go on without Unraid, and an old wizard button no longer acts on a finished or expired setup.

### Security
- **More credentials are hidden in log lines** before they reach the chat, or the AI provider: `Authorization` headers of any scheme (Basic, Digest, NTLM, Negotiate and custom ones), and passwords, tokens and API keys inside escaped JSON, lists, and PHP or Ruby style dumps. One example is Caddy's access log, which writes `X-Plex-Token` as a list. Log views hide secrets before they cut a line, so half a secret no longer shows. `Cookie` headers are still not hidden.
- Log lines crafted to be slow to redact no longer stall the bot.

## [0.24.0] - 2026-11-30

### Added
- **Quiet delivery and optional quiet hours.** Every proactive message now picks how loudly it arrives. Good news and routine updates arrive silently: recoveries, 6-hour reminders, the image-update digest, parity progress, auto-heal restarts that worked, mute expiry and the startup message. A new `quiet_hours` section (off by default) makes everything else silent between `start` and `end` in the bot's timezone, except urgent alerts: crashes and restart loops, disk faults, the UPS on battery, battery low or forced shutdown, critical memory, the Unraid API going down, Unraid notifications of ALERT importance and an auto-heal that gave up. Nothing is held back or delayed, so a silent alert is still in the chat when you look. /health shows the window and whether it is on now.
- **Cache pool alerts.** A cache pool past `unraid.thresholds.cache_usage` (default 85%) now alerts, with an Adjust Threshold button. Before, only the whole array's usage was checked, and a full cache pool stops Docker writes while the array can sit half empty. /disks shows how full each data disk and pool is, and /server detailed shows one line per pool.
- **/manage → Thresholds.** One panel lists the server, array, cache and UPS thresholds with their current values; tap one to raise or lower it. The Memory row is left out while memory management is on (the memory monitor handles memory then), and the UPS rows appear once a NUT server has answered. The alert pickers only ever offered higher values. Server memory usage gets a picker of its own, and the server's memory alert now has Mute and Adjust Threshold rows under its Stop buttons.
- **Log watching from /manage.** /manage → Features → Log watching picks which containers' logs are watched and applies the change at once, with no restart and no /setup rerun. A container installed while the bot runs gets one question, "watch its logs?", which arrives silently; "Not now" is remembered. `log_watching.new_container_prompt: false` turns the question off. One-shot `--rm` containers are never asked about.
- **A report after the bot has been offline.** After the server reboots, or the bot has been down for more than 10 minutes, the startup message says when the bot went offline, when it came back, when the server booted and which version it updated from. Once Docker has answered for five minutes and the list of missing containers has stopped shrinking (Unraid's autostart can take a while), one alert lists the containers that were running before and are not now, each with a Start button that asks first. It is usually decided within 15 minutes of Docker answering; it waits longer if Docker drops out, or while other alerts are still being retried after a Telegram outage. The record lives in `data/last_alive.json` and starts with this version, so the first report can come after the next restart.
- **Off-host heartbeat.** Set `bot.heartbeat_url` to a healthchecks.io or Uptime Kuma push URL and the bot calls it every minute, so a dead server or a stopped bot gets noticed by something outside it. The ping stops when every monitor has died. /health shows the last ping, with the token cut from the URL.
- **Diagnose without AI.** The Diagnose button and /diagnose show Docker's facts (state, exit code, health, restart count, when it finished) and the recent log lines with credentials hidden. With an AI provider set up (an Anthropic or OpenAI key, or an Ollama server) it shows the AI's analysis instead, with More Details. A plain message sent with no AI provider configured now gets a short note instead of silence, once per user every 5 minutes.
- **Alert buttons.** An unhealthy-container alert has Mute 1h and, for a container not yet opted in, Auto-heal this, which asks first, applies at once and saves to `config.yaml`. Disk alerts have a Disks button. Muting from an alert's Mute button gives a confirmation with an Unmute button, which turns it into "Unmuted plex". /status gives each stopped or unhealthy container a button that opens its details (up to 8); a stopped one's details offer Start.
- **Underscore spellings for the hyphenated commands.** /mute\_server, /unmute\_server, /mute\_array, /unmute\_array and /cancel\_kill can be tapped in /help and appear in the "/" menu. The hyphenated spellings still work.
- The setup wizard asks whether to forward Unraid's own notifications, and the startup message suggests the relay while it is off.

### Changed
- **Server, array, UPS and Unraid API alerts lead with a severity mark** (🔴, ⚠️, ℹ️ or ✅) and a short plain headline with the value in it, which is all a lock screen shows. Disk alerts and /disks name the disk the way Unraid's web UI does ("Disk 3", "Parity disk") and say in words what its status means. Container alert headlines are unchanged.
- **Array capacity and disk temperature alert once per problem.** Like CPU and memory in 0.23.0: one alert, one reminder every 6 hours, one back-to-normal message. Capacity closes 5 points under its threshold, so a reading wobbling at the line no longer re-alerts.
- **/pull keeps the old container until the new one has stayed up.** A replacement with a healthcheck has to report healthy within 90 seconds; one without has to stay running for 10 seconds without a restart. One that crashes, restarts or fails its healthcheck is removed and the original comes back. One whose healthcheck still says "starting" at 90 seconds is left running and the original is kept, stopped, with a message saying so. The original's restart policy is set to `no` as soon as it is set aside, so a reboot cannot start both copies even if the bot restarts mid-update, and a rollback puts its exact policy back. If Docker will not change the policy, nothing is replaced and the original goes back as it was. A pull can take up to 90 seconds longer than before, and a pull started from chat shows progress meanwhile.
- **/pull and update alerts follow the tag the container was created with.** `app:stable` stays on stable; the bot used to follow the image's first local tag. A container pinned to a digest is refused with a message, because there is never a newer image at that reference.
- /help lists only the commands your setup can run, and during first-time setup it explains how to finish setup instead of staying silent.
- Muting a container from an alert's Mute button says that its crash alerts are silenced too. Log-error alerts drop the `/logs` hint line. The system and UPS mute replies point to /manage → Mutes, because /unmute\_server lifts every server mute at once.

### Fixed
- **A container already unhealthy when the bot started was never announced.** Docker only reports a health change, so one unhealthy at boot, or one that went unhealthy while the Docker connection was down, stayed silent and was never auto-healed. It now alerts, or is restarted, within seconds of connecting. Containers already announced are remembered by container ID in `data/unhealthy_alerted.json`, so restarting the bot (every /manage feature toggle is one) does not announce them, or auto-heal them, again, while a container recreated under the same name gets its own alert.
- **A container stopped while its unhealthy alert was muted was reported, or restarted by auto-heal, when the mute ended.** Only a running container that Docker reports unhealthy at that moment is now treated as unhealthy, so auto-heal also leaves alone a container recreated without a healthcheck.
- **A real crash within 30 seconds of /restart or /pull was treated as the stop.** Docker sends its stop event after the die, so the stop mark from the restart excused the crash. Stop and OOM marks are now cleared when a container starts, so neither carries over to its next run.
- **Recovery messages ignored mutes and could arrive before their crash alert.** A recovery now needs a delivered crash alert: a crash you never saw (muted or rate-limited) gets no "recovered". A recovery lost to a Telegram outage is resent, after its crash alert. An auto-heal restart notice lost to an outage is resent too, and during an outage auto-heal still restarts straight away.
- **A slow regex ignore froze the bot while it searched.** Regex ignores now run on their own thread, and plain-text ignores are checked first, so one always hides its line even when a regex for the same container overran its limit. Regex ignores starting with flags, such as `(?i).*timeout`, get the same speed-up as `.*timeout`.
- **A bot restart left the regex worker behind as a zombie process.** The worker is closed before the bot re-execs itself (setup wizard, /manage toggles, the dead-monitor restart). A worker that cannot start now gives up after about 4 seconds instead of 20, and /health and the startup message say regex ignores are off until when.
- **One Unraid API outage could send two "unavailable" and two "restored" messages** when the system and array polls both decided while the first message was still sending. It sends one of each.
- **Long container names broke alert buttons.** Names over about 40 characters made Telegram refuse a log-error alert outright, and Raise Limit, re-mute and /manage → Mutes buttons failed. Every container button is now cut to fit and maps back to the one container it names, and Confirm acts only on the container its question names.
- **Relayed Unraid notifications carried Mute buttons that muted CPU and temperature alerts**, not the relay. They have none now. /health and the startup message show when the relay cannot fetch the feed.
- **Lifting a mute did not re-check what it had hidden.** A disk that cooled and overheated again, or a second power cut, during a mute was never reported. Ending a mute early (/unmute\_server, /manage → Mutes) or letting it expire now announces system, array and UPS problems still present, and "back on mains" still arrives. A second power cut soon after the first gets its Battery Low alert straight away.
- **A disk being rebuilt showed as a fault in /disks.** It shows as being rebuilt.
- **/ignore showed credentials from log lines** and failed on tracebacks containing underscores or backticks. It now redacts like the alerts do, escapes the text, and shows the real counting window.
- **/diagnose More Details sent passwords from environment values such as `DATABASE_URL` to the AI.** The container config is sanitized first.
- **Passwords and tokens in JSON-style log lines (`"password": "…"`) were not hidden** in alerts, /ignore and /ignores. Quoted keys and values are now redacted through the closing quote, escaped quotes included, as is a bearer token under a credential key (`token: Bearer …`), while fields that only contain a keyword (`passthrough`, `tokens_used`) are left alone. A log line packed with credential-like words no longer stalls the bot for seconds while it is redacted.
- **A Docker reconnect that failed partway left the container list stale** until the next event, and on a quiet server Docker kept reading as down. The bot now retries until it has a complete list, and a list that fails halfway changes nothing.
- **/ignores and /manage → Ignores showed saved patterns with their credentials.** They redact the same way /ignore does; the delete buttons still remove the right pattern.
- **An empty disk slot counted as a fault.** A slot with no disk assigned (`DISK_NP`) no longer alerts, shows as "empty" in /disks and is left out of /array's issues and of the disk counts in chat. A missing or emulated disk still alerts. A status code with an underscore, such as `NP_MISSING`, no longer breaks the /array reply.
- **"UPS back on mains" could arrive during a power cut**, from a reading with no status line or one where the UPS had switched its output off (`OFF`). It now waits for the UPS to report mains (`OL`).
- Container names with underscores showed a stray backslash in recovery alerts, the memory "Restart it?" prompt and `/resources <name>`.
- **The setup wizard's AI container sorting always fell back to name patterns**, including on OpenAI-only installs. It uses the configured provider now.
- **The setup wizard could save an empty container list when Docker did not answer.** It says Docker is not answering and saves nothing, and /setup is available even when Docker was down at boot.
- **Save on an auto-heal or memory-restart picker opened before a restart could wipe the saved list.** A stale picker is refused.
- **Ignore Similar on an old alert saved a pattern too short to match.** Once the full error line has aged out it asks you to use the next alert.
- **A crashed array monitor went unnoticed.** The health check and the self-restart now see it.
- **Tapping Confirm twice on /pull updated the same container twice.** A second pull of a container already being updated is refused.
- **Auto-heal could start a container you had just stopped** when its unhealthy event was still queued. It now checks the container is running and still unhealthy, in the same Docker call as the restart.
- Good news (UPS back on mains, UPS monitoring restored, Unraid API restored, a clean parity finish) no longer carries Mute buttons.
- Container names with underscores show correctly in bold text and when Telegram falls back to plain text (`home_assistant`, not `home\assistant`).
- /status no longer counts a stopped container as unhealthy.
- An empty or unknown `TZ` no longer breaks /mutes.
- Bare /start gives a welcome instead of a usage error.
- Log-error alerts count errors over the configured `cooldown_seconds`, not always 15 minutes.
- /resources accepts partial names (`/resources rad` finds radarr).
- /model keeps the case of Ollama tags such as `:Q4_K_M`.
- The Diagnose button on alerts offers More Details and understands unhealthy and auto-heal alerts.
- Empty /manage → Mutes and Ignores screens keep their Back button.

## [0.23.0] - 2026-11-05

### Fixed
- **A /pull still dropped secondary networks that had an alias, a static IP or a link.** 0.22.5 fixed the missing `networks` proxy but not the call behind it: the endpoint from `docker inspect` was passed to docker-py's `Network.connect()` as-is (`Aliases=`, `IPAMConfig=`, `Links=`), and docker-py only takes snake_case keywords, so it failed with "unexpected keyword argument". Only a secondary network with none of those settings reconnected in 0.22.5. The endpoint is now translated to `aliases`, `links` (as name/alias pairs), `ipv4_address`, `ipv6_address`, `link_local_ips` and `driver_opt`. The old container's short ID, which engines before API 1.45 list as an alias, is not carried over, and the MAC address Docker assigned is not pinned. A network the recreated container has already joined is skipped instead of reported as a failure.
- The 0.22.5 test for this asserted the broken call on a mock, so it passed. The tests now run docker-py's real `connect()` and check the request body it builds.
- **Unhealthy-container alerts and auto-heal never fired.** Docker sends health events as `health_status: unhealthy`, and the event loop compared the whole Action to `health_status`, so every health event was dropped. `/status` health went stale for the same reason. The tests built events in the shape the code expected; they now feed the real wire shape through the event loop.
- **A container that went unhealthy during a mute stayed silent after the mute.** Docker only reports a health change once, and the bot marked it alerted before checking the mute. A held-back container is now re-checked every 30 seconds and announced if it is still unhealthy once the mute ends.
- **An alert lost to a Telegram outage was gone for good.** Every send method swallowed its own error, so the queue retry never ran and the monitors recorded the alert as sent. Sends now report whether Telegram took them; disk faults, parity events, system alerts, UPS events, image-update digests and relayed Unraid notifications are retried on the next poll when they were not delivered. Crash alerts, log-error alerts, the auto-heal give-up and container CPU/memory recovery messages are held and retried every 30 seconds, and a failed send no longer starts the cooldown that would have silenced the retry. Network errors and Telegram 5xx responses are retried three times with backoff before that. During an outage each retry pass stops at its first failed send, and a new error line from a container whose alert is already held replaces the held line instead of trying Telegram again, so the retries cannot hold up auto-heal. A CPU or memory recovery that failed to send is no longer dropped by a brief spike that never became an alert of its own.
- **`/mute-server` said it muted array alerts and did not.** It wrote one mute store and the array monitor read another. There is now one store; an existing array mute is carried over once, and the old file is only retired after the new store saved it. The Mute buttons on a CPU or memory alert now mute system alerts only, where they used to silence the array and UPS as well. One `/mute-server` expiring now sends one notice instead of three.
- **A UPS outage that started during a mute was never announced.** The outage flag flipped while muted, and only the flip alerted. The bot now tracks what it has told you separately, so the outage is announced once the mute ends, and "Restored" only follows an outage you heard about.
- **An Unraid notification that arrived during an unrelated mute was lost.** The relay marked it as seen while muted. It is now held and relayed when the mute ends, and only while both system and array alerts are muted: muting a CPU alert no longer holds back a SMART warning. Notifications of ALERT importance always go through.
- **A failed automatic memory stop was announced as "Container Stopped".** It now says Docker refused, and the next killable container gets the countdown instead of the monitor sitting in critical with nothing scheduled.
- **The log watcher skipped errors logged while it reconnected.** After a stream ended it waited 10 seconds and re-followed from "now", missing the restart output that usually explains a crash. It now resumes from when the stream ended.

- **/pull could detach a container's data or change its address.** The recreate kept host-path binds but dropped anonymous volumes (an image's `VOLUME`, common for databases), structured mounts, `--read-only`, `--volumes-from`, `--pids-limit` and `--init`, and it restored only the name of the primary network, so a container on `br0` with a fixed IP or an alias came back on a random address. All of these are now carried over, along with CPU pinning, swap limits, OOM settings and the other HostConfig fields Unraid templates set. A container using a setting the bot cannot carry is refused before anything is stopped, with a note to update it from the Unraid Docker tab.
- **A failed /pull could leave the container gone.** When the new container was created but would not start (a port clash), the half-made replacement held the name and the rollback could not recreate the original. The original is now renamed aside instead of deleted, and only removed once the replacement is running; on any failure the replacement is removed and the original is renamed back and started, untouched. A secondary network that will not rejoin now counts as a failure (it used to be a warning after the original was deleted), a failure inspecting the new container no longer strands it holding the name, and a container started with `--rm` is refused before anything stops, because stopping it deletes it.
- **Automatic memory kills could stop a priority or protected container.** A container in both the priority and killable lists became the first target, and the global protected list never reached the memory monitor. Both are now excluded when the target is chosen and again just before the stop. The setup wizard refuses the contradictory choice, and a config that has it drops the container from the killable list with a warning.
- **Memory Stop and Restart buttons acted on one tap forever.** They now act at once only while the pressure event they were sent for is still open and the alert is under 10 minutes old. Otherwise they ask for confirmation, like /stop.
- **`docker stop` was reported as a crash.** Stopping a container from the Unraid UI, a script or the bot emits kill, then die with exit 143 or 137, and the die was alerted as "CRASHED (SIGTERM)". A die within 30 seconds of a kill or stop request is now treated as the stop it was. A kernel OOM kill still alerts, and is labelled "OOM killed" from Docker's `oom` event or `State.OOMKilled` instead of guessing from exit 137.
- **A sustained problem alerted every 5 minutes.** High CPU, memory and temperature on the server, UPS load, and container CPU or memory now alert once when the problem starts, remind once every 6 hours while it lasts, and send one "back to normal" message when the reading drops 10% under the threshold. A reading wobbling just under the line no longer closes the episode and opens a new one.
- **Memory pressure warnings flapped at the threshold.** The memory monitor left Warning as soon as usage dipped under the warning line, so 91/89/91 warned twice. Warning now holds until usage drops under the safe threshold, and Critical until it is 2 points under the critical line.
- **A natural-language confirmation button could be replayed or forged.** The button carried the action and container (`nl_confirm:stop:vaultwarden`), so a second tap ran it again, a cancelled request could still be confirmed, and any button data a client sent was obeyed. The button now carries a one-time token bound to you and to the message it came with; it works once, stops working when you send another message or tap Cancel, and expires after 10 minutes. The button and a bot-written line under the reply name the exact action and container, so the model's wording cannot disagree with what will run.
- **The model could ask for two actions in one reply and only one was shown.** A second action in the same turn is now refused back to the model, which tells you to ask again.
- **Telegram bot tokens inside Bot API URLs reached the AI provider.** Apps such as Sonarr log `https://api.telegram.org/bot<id>:<token>/sendMessage` when a notification fails, and the token pattern needed a word boundary that `bot123…` does not have. It is now redacted, and redaction runs before long lines are cut, so a cut can no longer leave half a secret that no pattern recognises.
- **A malformed tool call from the model ended the whole reply with an error.** Tool arguments are now checked against the tool's schema (numbers given as text are accepted), and a failing tool returns an error the model can read and explain.
- **The NL tool for Pull said it would not restart the container.** It recreates the container on the new image, and now says so to the model.
- **Credentials from container logs reached the AI provider and alert messages.** Passwords, tokens, API keys, DSNs, webhook URLs and Telegram bot tokens are now redacted from everything sent to a model and from log-error alerts. The /diagnose environment filter also drops `*_PASS*`, `*_DSN`, `*WEBHOOK*`, session, cookie and salt variables.
- **Alerts could go to a group chat.** Any message from an allowed user in a group registered that group for every alert. Only private chats are registered now, and stored chats of users no longer in `TELEGRAM_ALLOWED_USERS` are dropped at startup.
- **An AI-written ignore pattern could hang the log watcher.** Patterns from the model were compiled as regexes, and a model reading attacker-written log lines is a ReDoS source. AI patterns are now stored as plain text that must appear in the error they came from, and generic text shorter than 8 characters is refused. Hand-edited regexes in `ignored_errors.json` now run in a separate worker process with a 0.5s limit per search (a timestamped line is searched twice, with and without its timestamp), so no pattern can stall the bot: one that runs over is stopped, logged as an error and switched off until the next restart, and stays in the file for you to fix. Patterns that are slow by construction, such as `(a+)+$`, are refused on load. Patterns written by 0.22's analyzer, such as `(\d{1,3}\.){3}\d{1,3}`, keep working.
- **Ignore pattern generation kept the model it started with.** It now follows `/model`, including a provider configured after startup.
- **Chat and /array called a disk being rebuilt broken.** The NL array tool and /array now use the array monitor's parity-aware reading: during a parity sync, a disk marked invalid is shown as being rebuilt, not as a fault.
- **High memory was reported twice with different severity.** With memory management on, the Unraid system monitor's "Memory Critical" fired at the same 90% as the memory monitor's Warning. The memory monitor is now the only voice on memory pressure when it is enabled.
- **Docker down at boot took the whole bot down.** `start_monitoring` raised when the Docker socket did not answer, so Unraid and UPS monitoring, which never touch Docker, never started. They now start regardless; the Docker monitors keep retrying with backoff and come up when the daemon answers.
- **`config.yaml` read `enabled: "false"` as on, and an empty section as a crash.** Booleans and numbers written as strings are now read for what they say, a decimal such as `92.5` rounds to a whole number, a section with nothing under it takes its defaults and can be written to by /manage, threshold buttons and `/model`, a partial `log_watching` keeps the defaults it does not set, a wrong type names its path ("memory_management.warning_threshold: expected a number, got 'high'"), misspelt keys are named in the log, and the example host `your-unraid-ip` is never polled.
- **An unknown key in `config/.env` stopped the bot.** It is now named in a warning and ignored. A bad `TELEGRAM_ALLOWED_USERS` no longer echoes the value back into the log, and `LOG_LEVEL=warn` works.
- **The setup wizard sent the API key over plain HTTP without saying so, and saved TLS settings it never tested.** It now tries verified HTTPS first, then unverified HTTPS (saved as `verify_ssl: false`, and it tells you), and plain HTTP only when the server serves no HTTPS, with a warning that the key travels unencrypted. A rejected key or a GraphQL error is a failure, not a connection. Re-running `/setup` saves the transport the probe proved instead of keeping the old settings.
- **Buttons for long container names did nothing.** Telegram rejects callback data over 64 bytes, so the whole message failed to send. Names are cut to fit and resolved back to the one container they match, memory Stop and Restart buttons included. Long Ollama model tags use a short hash instead, so two quantisations of one model are both selectable.
- **A crashed monitor vanished silently.** Background tasks that die are now logged with their name, the Docker heartbeat stops once every monitor has died (Docker then shows the container unhealthy) and two minutes later the bot restarts itself, at most once every 30 minutes, and shutdown still flushes mutes when a monitor already died or fails to stop.
- **/health showed the resource monitor as fresh while every stats read failed.** A poll where no running container returned stats now counts as a failed poll; a host with nothing running still does not.
- **A malformed number could stop the bot or a chat reply.** A chat ID such as `"--1"` in `chat_ids.json` raised at startup, and the same text as a tool argument escaped the tool's error handling. Both are now refused per entry.
- **The log watcher re-read whole log files.** Resuming a stream after a container stopped asked Docker for everything since a time without a line limit, so dockerd decoded the entire log every 10 seconds. The resume is now capped at the buffer size.
- **A wrong `nut.ups_name` looked like "no NUT server".** `ERR UNKNOWN-UPS` now shows as a misconfiguration in /health and the startup message.
- **A read-only parity check was announced as a sync or rebuild.** The bot reads `correcting`: a non-correcting check is named as a check, says the array stays protected, and no longer excuses a disk marked invalid.
- **/health said "Connected" over a failing Unraid API.** Health now follows the last query, and the connection test treats a GraphQL error answer as a failure.
- **A corrupt state file was silently replaced by defaults.** A mutes, ignores, chat-ID or model-selection file that would not parse was logged once and then overwritten by the next save, losing whatever was in it. It is now moved aside as `<name>.corrupt-<timestamp>` and named on the startup message. One malformed entry no longer discards the whole file: valid entries are kept and the rejected ones are named in the log.
- **A mute that failed to save looked saved.** The save error was logged, the change was marked clean, and the mute vanished at the next restart. A failed save now stays pending and is retried every 5 minutes and at shutdown, and the reply to /mute, /unmute, the mute buttons and /manage says the change only lasts until restart.
- **State files could be left half-written by a power cut.** Every data file is now written through one helper that fsyncs the file and its directory around the atomic rename.
- **A log storm could stall the whole bot.** Every log line scheduled its own callback on the event loop, so a container printing thousands of lines a second queued callbacks faster than they ran, and alerts and commands waited behind them. Lines now collect in a bounded buffer that wakes the loop once per batch of 500. A line over 4,000 characters is cut.
- **Errors from containers started with a TTY were matched in pieces.** A TTY log stream arrives as raw chunks, so an error split across two chunks was missed and two lines in one chunk were matched as one. Chunks are now joined and split on newlines first, and a last line with no newline is still checked when the stream ends.
- **The README claimed CPU temperature alerts and per-core temperatures.** Unraid's API does not report CPU temperature, so neither has ever worked; the README now says so, and `/mute-server` is described as muting system, array and UPS alerts.
- **A stale delete button in /manage → Ignores could delete the wrong pattern.** Buttons carried a list position, which shifted after another delete. They now carry a key derived from the pattern.

### Added
- **Unraid API outage alerts.** After three failed polls in a row the bot says the API is unreachable and that array and system state are unknown, then says once when it is back. The system and array monitors each keep their own streak, so a healthy system poll does not hide a failing array poll, and one outage is still one alert. /health shows each poller's last success and failures.
- /mutes and /manage → Mutes list system, array and UPS mutes separately, each with its own unmute button.
- /health shows when each monitor last succeeded, its failure streak and last error (Docker events, resources, Unraid, UPS).
- An unknown slash command gets a reply pointing at /help instead of silence. /help lists /ups.

### Changed
- **The Docker image installs exactly the locked dependency versions.** `requirements.txt` is now exported from `uv.lock` with hashes, and the image refuses anything else; it used to resolve its own ranges at build time, so the image could ship versions CI never ran. CI fails when the two disagree and audits the file the image installs.
- CI installs with `uv sync --locked`, runs on a read-only token, pins every action by commit SHA, and builds the Docker image on each push. Dependabot watches Python dependencies, actions and the base image. A new tag-triggered release workflow checks the tag against both version strings and publishes `:vX.Y.Z` and `:latest`. It runs the full CI workflow on the tagged commit first and publishes nothing unless that passes.
- The container finds the Docker socket's group at start, so the published image reaches Docker on hosts whose docker group is not Unraid's 281. A failure to switch to `PUID`/`PGID` now stops the container with the reason instead of running as the wrong user.
- Every LLM call logs its token usage at INFO (input, output and, for Anthropic, prompt-cache reads and writes), so spend shows up in the container log.
- Image-update registry failures are counted and logged as a warning ("could not reach the registry for 3 of 12 containers") instead of one debug line each, so a rate-limited registry no longer reads as "everything up to date".

## [0.22.5] - 2026-10-29

### Fixed
- **Ollama tool support is read from Ollama, not guessed.** Discovery guessed from the model family by prefix, which was wrong both ways: gemma2, gemma3, gemma and opencoder were offered tools that Ollama rejects ("does not support tools"), and models from a family not on the list had working tools withheld. Discovery now asks `/api/show` for each model's `capabilities`, caches the answer per model digest, and falls back to the family guess only for an Ollama too old to report capabilities or a lookup that fails. Lookups run four at a time with short timeouts inside the discovery budget, so a slow Ollama cannot hold up startup.
- **The host CPU count warning on every startup.** `SharedDockerClient`, the reconnectable wrapper every consumer holds, did not pass through `info()`, so reading the host core count always failed with "has no attribute 'info'" and fell back to the bot's own count. That count only sets the top of the CPU threshold buttons and was usually the same number, so the visible cost was the warning.
- **Secondary networks were dropped after a /pull.** The same wrapper did not pass through `networks`, so recreating a container after a /pull or an image-update Pull failed to reconnect every network beyond the primary one, and said so. Both are now passed through, and a test checks that every client attribute the code reads is. *Correction:* this fixed only secondary networks with no alias, static IP or link. Those still failed one step later, fixed in the next release (see Unreleased).

## [0.22.4] - 2026-10-29

### Fixed
- **Chat with tools broke on the second turn for Ollama and OpenAI.** NLProcessor keeps the assistant's tool calls in the normalized `{id, name, input}` shape, and `OpenAIProvider` passed them through unchanged, so the follow-up request carried tool calls with no `type` and no `function.arguments`. Ollama and OpenAI both reject that. They are now translated to the OpenAI shape before sending (issue #7).
- **Newer Ollama models were treated as having no tools.** Tool support was an exact match on the model's family, and Ollama versions family names (`qwen2`, `qwen3`, `qwen35`, `gemma3`), so `qwen35` missed `qwen`. Families now match by prefix, checking both `family` and `families` (issue #7).

### Security
- Floors `aiohttp` at 3.14.4 (cookie jar fixes CVE-2026-111749 and CVE-2026-111065) and `certifi` at 2026.10.19 (PYSEC-2026-4320, drops the emSign ECC Root CA - G3). Dev-only floors for `filelock` and `msgpack`, which arrive under pip-audit.

## [0.22.3] - 2026-10-07

### Fixed
- **Alerts with stray Markdown were lost.** Two Unraid disk-utilization notifications failed with "can't parse entities" because their text had bare underscores. The relay sends through the shared server-alert handler, which escapes the title but not the body, and through `send_with_retry`, which every alert type uses. `send_with_retry` now resends a markup failure once as plain text, dropping bold and code markers and unescaping, but keeping underscores so names and serials survive.
- **The bot alerted about itself on startup.** v0.22.2 logged its startup message over several lines. The log watcher already skips the bot's own prefixed log lines, but continuation lines carry no prefix, so "9 for log errors" was judged alone. Continuation lines of the bot's own records below ERROR are now skipped; its ERROR records, tracebacks and other libraries' records still alert. The startup log line is also back to one line.
- **A UPS that never answered made every startup yellow.** UPS monitoring is on by default and dormant for the majority with no NUT server, so that state is now left out of the startup message entirely. /health still shows it. A UPS turned off on purpose still reads "Off", and one that answered and then stopped is still red.

## [0.22.2] - 2026-10-07

### Changed
- **New startup message.** One header with a colour for overall health (green, yellow when anything needs a look, red when Docker events are down) and a count of things to look at. Problems come first, one line each, then a single line listing what is running, the containers being watched, and the AI model in use with any per-feature overrides grouped by model. /health keeps its full per-monitor list, unchanged.
- Model names in the startup message use the name Anthropic reports ("Claude Sonnet 5.5"), falling back to one derived from the ID.

### Fixed
- **The startup message always said UPS monitoring was off.** Startup never passed the UPS monitor to the status builder. It now does, and a UPS whose first poll has not answered yet reads "connecting" rather than unavailable.
- **A rejected Anthropic API key was logged at info level and otherwise silent.** Discovery now records it and the startup message says "Anthropic rejected the API key". OpenAI has no discovery call, so a bad OpenAI key still only shows on first use.

## [0.22.1] - 2026-10-07

Tagged but not deployed to the maintainer's server; its fixes reach it in 0.22.2.

### Fixed
- **Model families froze on the model that was newest on the day you used `/model`.** `set_feature_model` saved the resolved ID (`claude-sonnet-4-6`) instead of the family typed (`sonnet`), and every per-feature change re-saved the global default the same way. `data/model_selection.json` outranks `config.yaml` and a full ID skips family resolution, so a live install kept running Sonnet 4.6 and Opus 4.8 in October while its startup log reported resolving the families to the 5.5 models. The registry now saves what you typed and resolves it each time it is used.
- **Existing selection files upgrade themselves.** The file now carries `"version": 2`. A file without it was written by the old code, so its `claude-*` IDs are converted back to family names on load, each conversion is logged once, and the file is rewritten. In a version 2 file a full ID is a deliberate pin and is left alone.

### Added
- Startup logs the concrete model each feature uses (`LLM models in use: default=anthropic/claude-opus-5-5 (from 'opus'), nl_processor=...`). The old "Updated 'opus' family" line said which model a family meant, not which model was actually in use, which is how this went unnoticed.
- `/model` shows what a family resolves to, e.g. `sonnet` → `claude-sonnet-5-5`.

## [0.22.0] - 2026-09-22

Fixes from the seventh audit (logic, performance, maintainability). The theme: alerting that went quiet and never came back. None of these showed up in tests because every test drove one step, never a sequence.

### Fixed
- **The log watcher hammered Docker whenever a watched container was stopped.** It only paused between retries after an exception, and Docker ends a log stream on a stopped container in about 6 ms, so it re-queried in a tight loop: 498 `containers.get` calls in 3 seconds against a real daemon, each with a blocking call on the event loop, for as long as the container stayed down. It now waits 10 seconds after a stream ends cleanly. Measured after the fix: 1 call.
- **A log-error alert could silence the crash alert that followed it.** Log errors and crashes shared one `RateLimiter` keyed on the bare container name, with a 15-minute cooldown. Errors usually come just before a crash, so the crash alert was the one dropped. Crashes now use their own key and are still rate-limited.
- **The memory monitor could stop handling memory pressure for the life of the process.** Four paths: RECOVERING had no way out on renewed pressure; tapping "No" on one restart prompt left a second killed container unprompted and the monitor parked; a cancelled or skipped kill never re-armed when memory climbed back; and after one kill it moved to RECOVERING even if memory was still critical, so it never killed a second container. Every state now handles both directions. Separately, a kill button pressed outside a pressure event (on an Unraid "Memory Critical" alert) no longer excludes that container from auto-kill forever.
- **Container memory counted page cache on cgroup v2** (Unraid 7). Only the cgroup v1 `cache` key was subtracted; v2 calls it `inactive_file`. Measured on a real server: Plex read 1437 MiB against 1141 in `docker stats`, inflating resource alerts and the largest-first ordering in memory alerts.
- **"RESTART LOOP" never fired for crashes more than about a minute apart.** Each "recovered" alert wiped the crash history, so a container crashing every 90 seconds peaked at 4 of the 5 crashes needed. You got a "recovered" message every five minutes instead.
- **Running `/ups` during a network blip could hide a real NUT outage**, and make the next good poll announce a recovery nobody had been told about. `/ups` now reports its own read and leaves availability to the poll loop.
- **A power cut that started while UPS alerts were muted never alerted**, even if the UPS was still on battery when the mute ended. A condition that is still present at unmute is now reported; one that came and went during the mute is not.
- **"Ignore Similar" saved patterns that could never match** for any error long enough to be shortened on the button. The button's preview ends in "…", which is in no log line, so both the lookup for the full line and the fallback pattern failed. An empty AI-generated pattern, which would ignore every error for the container, is now rejected.
- **Model families picked old models over new ones.** The version sort read `claude-sonnet-4-20250514` as version 4.20250514 and ranked single-number IDs such as `claude-sonnet-5` below both.
- **A wrong Unraid API key was silent at startup.** The "check UNRAID_API_KEY" message existed but could never be sent. Monitors still start and keep retrying, since Unraid may just be booting.
- **The Unraid notification relay could lose notifications.** A failed send was marked as seen rather than retried, and on an empty feed the first-run priming was never saved, so every restart silently swallowed whatever had arrived meanwhile.
- **`/mutes` could swallow the "mute expired" notice** by cleaning up the expired mute before the expiry loop saw it.
- **A reset connection to the NUT server skipped the failure count**, and a failed login step leaked its socket.
- **Disk temperature alerts flapped** for a disk sitting at the threshold: it now has to cool 2°C before it can alert again. **CPU usage alerts** now need two polls in a row over the threshold, not one 30-second sample.
- **Container names with underscores broke the "Multiple matches" reply** in `/restart`, `/stop`, `/start`, `/pull` and `/diagnose`, which didn't escape them.
- Blocking Docker calls moved off the event loop on reconnect, in the log watcher and in `/diagnose`. `stop()` closes open log streams so shutdown doesn't wait on a quiet container. Alert-queue overflow is now logged instead of dropped silently.

### Changed
- Durations read the same everywhere, in compact form: "Exceeded for: 3m", uptime "24d 5h 30m".
- The UPS mute buttons share the array/server handler and get the same 30-day cap.
- Removed three config keys nothing ever read: `bot.confirmation_timeout_seconds`, `ai.default_provider` and `ai.providers.anthropic.prompt_caching` (caching is always on). Configs that still contain them load fine. Also removed the unused default-config template.
- Internal: `register_commands()` and the `/manage` Features handlers are now fully typed, so passing the wrong manager fails type checking instead of shipping; the copy-pasted toggle, picker, mute and threshold handlers share one implementation each; config sections persist through one `update_yaml_config()` helper.

## [0.21.3] - 2026-09-21

### Added
- **Mute a container for a week.** Resource alerts carry a third mute button, `🔕 Mute 1w`, alongside 1h and 24h. Long transcodes, backups and training runs legitimately peg several cores for weeks, and a 24-hour mute meant re-muting every morning. `/mute <name> 1w` does the same from the keyboard; 7 days remains the ceiling, so `2w` is still rejected.
- Durations now read as weeks once they are whole weeks ("1 week(s)" rather than "7 day(s)").

### Fixed
- **The CPU threshold picker stopped at 400% regardless of the host.** Docker sums CPU across cores, so a container using four whole cores reports 400% and an 8-core server tops out at 800%. The `⚙️ Raise CPU Limit` ladder was a hardcoded list ending at 400, which on an 8-core box refused to offer half the available range. It is now generated from the host's core count (`cpu_threshold_steps()`), reaches `cores * 100`, and the prompt names the ceiling: "This host maxes out at 800% (8 cores)". Core count comes from Docker's `NCPU`, falling back to `os.cpu_count()`.
- **The CPU progress bar in `/resources` and `/status <name>` overflowed.** It divided by a fixed 100, so a container at 400% drew 64 blocks in a 16-block bar. It now scales to `cores * 100` and reports "412.0% of 800% (8 cores)".
- **The ⚠️ "approaching threshold" marker fired at a fixed 70%.** On a multi-core host that flagged containers using less than one core. It now compares against each container's own configured threshold.

### Notes
- Crash and log-error alerts deliberately keep 1h/24h only. Muting a crash loop for a week is worse than the noise it saves.

## [0.21.2] - 2026-08-27

Quick wins from the sixth full audit. Three of these are features that looked like they worked.

### Fixed
- **Replying to an alert picked the wrong container, or none at all.** `/mute`, `/ignore` and `/diagnose` all extract a container name from the alert you replied to, against patterns that had drifted from what `AlertManager` actually sends. Replying `/mute 1h` to a restart-loop alert muted a container called **"4"** (the crash count, matched out of "Crashed 4 times in the last 10 minutes") and cheerfully reported success. An auto-heal alert yielded **"was"**, out of "Container was unhealthy". Unhealthy alerts yielded nothing at all.
  - The patterns are now anchored to the start of a line and require the label's colon and real case, which is what kills both the "4" and the "was".
  - Every alert type that names a container is covered: crash, restart loop, log errors, CPU/memory, unhealthy, and all three auto-heal variants.
- **Reply-to-alert `/diagnose` had never worked on anything except resource alerts.** It kept its own private copy of the patterns requiring literal `*` characters. Telegram strips formatting before handing text back in `Message.text` (the markup arrives separately in `entities`), so those patterns matched nothing in production. Its tests passed the whole time, because they fed it raw source strings with the asterisks still in. There is now one shared `extract_alert_container()` and `tests/test_alert_reply_extraction.py` drives real `AlertManager` sends through a render step, so changing a headline in `manager.py` fails a test instead of quietly breaking a feature.
- **The 🔄 Restart button on an alert now asks first.** It restarted the container on a single tap, while `/restart` has always required a ✅/❌. Alerts sit in the chat for days, which makes a stale one a mis-tap waiting to happen. Same `build_confirmation()` and `ctrl_confirm:` handler as the command.
- **A full array texted you every five minutes, forever.** The capacity alert had no dedup, unlike the disk temperature and disk status checks next to it. It now alerts once per crossing and re-arms when usage drops back under the threshold.
- **The Unraid client leaked an HTTP session on every network drop.** `connect()` assigned a fresh `aiohttp.ClientSession` without closing the dead one, and only shutdown ever closed anything, so a bad afternoon on the NAS leaked one session and its sockets per reconnect on a process that runs for months.
- **`data/model_selection.json` was written non-atomically**, the one persistence site that had skipped the tempfile + `os.replace` house pattern. A crash mid-write lost your runtime `/model` choice.
- **A failed startup-failure notification left no trace.** The one message you most need was sent inside `except Exception: pass`.
- **Startup logged "Unraid array monitoring started" for the notification relay** and nothing for the array monitor, which is unhelpful in exactly the moment you are reading logs.

### Security
- **`config/.env` could be baked into a published Docker image.** `.dockerignore` excluded `.env` and `config/config.yaml` but not `config/.env`, which is where `.env.example` tells you to put your Telegram token and LLM keys, and the Dockerfile copies the whole `config/` directory. One `docker buildx build --push` from a configured machine would have shipped them to Docker Hub. Found by audit rather than by leak, and the build machine has never held a `config/.env` (checked), so nothing that shipped from here carried one. Anyone who built their own image from a configured checkout should rebuild and rotate.

## [0.21.1] - 2026-08-27

### Fixed
- **Memory usage was reported as ~98% when the real figure was ~55%.** `get_system_metrics()` took the percentage from Unraid's `percentTotal` but the byte figure from its `used` field, and those mean different things. `used` is Linux's raw "not free", so it counts the page cache; on a live Tower that was 16.2 GiB of cache, making `used` read 30.6 of 31.1 GB while `percentTotal` and Unraid's own dashboard both said 55%. Nothing in the code compared the two, so a self-contradictory `/server` line ("Memory: 55.1% (30.6 GB)" against a 31 GB total) went unnoticed through five audits.
  - `memory_used` is now derived as `total - available`, the same basis `percentTotal` uses. Verified live: 17.37 of 31.06 GiB, 55.9%, drift between the byte figure and the percentage now 0.00 points.
  - Falls back to the raw `used` field on older API versions that do not expose `available`, and derives the percentage itself if `percentTotal` is missing.
  - Fixes all three consumers at once: the `/server detailed` line, the Memory Critical alert body, and the figures handed to the LLM for natural-language answers.
- **Alert thresholds were never affected.** They read `memory_percent`, which was always correct, so no spurious Memory Critical alerts were firing. Only the displayed gigabytes were wrong.

### Added
- `/server detailed` now reports the total alongside the used figure, and names the reclaimable disk cache on its own line. Without it, "55% used" next to 0.5 GB free is baffling.
- `memory_available` and `memory_cached` on the metrics dict.

### Notes
- **Found by asking the bot for a status update as a fairy tale.** The story said "30.8 of 31.1 gigabytes occupied by the bustling townsfolk", Sam checked it against the Unraid dashboard, and the claim did not hold. Unit tests, strict mypy and five full audits had all passed over it, because every one of them checked the code against itself. Making the bot narrate its own numbers in prose turned out to be a cheap and effective smoke test.

## [0.21.0] - 2026-08-27

UPS monitoring, finally, and over the network rather than over a USB cable.

### Added
- **UPS monitoring via NUT** (`src/nut/`). The bot reads UPS state from a [Network UPS Tools](https://networkupstools.org/) server over TCP 3493, so the UPS does not have to be plugged into the machine running the bot. This is what unblocked the feature: `apcupsd` needs a local USB data link, NUT does not, and NUT covers 199 manufacturers against apcupsd's much narrower set.
  - `src/nut/client.py` speaks the protocol directly (`LIST UPS`, `LIST VAR`, optional `USERNAME`/`PASSWORD`, `LOGOUT`) in about 150 lines. **Deliberately not a dependency:** every Python NUT client on PyPI (PyNUT, nut2, pynut3) is GPLv3, and this project is MIT and ships a public Docker image, so importing one would relicense the lot. None of them are async either.
  - `src/nut/monitor.py` alerts on the status flags that mean something: `OB` (mains lost), `LB` (low battery), `RB` (replace battery, nagged daily rather than every poll), `OVER`, `BYPASS`, `OFF`, `FSD`, `ALARM`. Returning to mains sends a recovery message with how long you were on battery.
  - **`CAL` is deliberately not an alert.** A runtime calibration puts the UPS on battery on purpose, the same reasoning that stopped a parity sync reading as a failed disk in v0.20.0.
  - Threshold alerts for battery charge (only while actually on battery, so recharging after an outage stays quiet) and for UPS load, with the watts worked out from `ups.realpower.nominal` when the UPS reports it.
- **`/ups`** shows model, status, battery percentage, runtime left, load and input voltage. `/ups detailed` dumps every variable the UPS exposes.
- **UPS mute category.** Mute buttons on UPS alerts silence UPS alerts only; `/mute-server` still mutes everything, which finally makes its long-standing "system, array, and UPS" wording true. Re-adds the category removed in v0.13.0 when there was nothing behind it.
- Config: a `nut:` block with `enabled`, `host`, `port`, `ups_name`, `poll_seconds` and `thresholds.{battery_charge,load}`. Credentials go in `config/.env` as `NUT_USERNAME` / `NUT_PASSWORD`, alongside the other secrets, and are only needed if your `upsd` gates reads.
- `/manage` → ⚙️ Features gains a UPS row with an enable/disable button, and `/health` reports the UPS monitor's state.

### Changed
- **On by default, quiet by default.** With no `nut.host` set it falls back to your Unraid host, because the Unraid NUT plugin runs `upsd` on that box and the bot is usually in a container that cannot reach it as `localhost`. If nothing answers, it logs one line and never alerts: most installs have no UPS, and a default-on feature must not message them about it.
- **An unreadable UPS reports as unavailable, never as healthy.** A poll that could not reach `upsd` is tracked separately from a poll that found nothing wrong. `/ups` and `/health` both say "Unavailable" with the underlying error, and losing a previously-working server alerts after three consecutive failures rather than on the first dropped poll. An empty reading that renders as blanks would look like a healthy UPS forever.
- Bad NUT credentials stop the monitor loop after one alert instead of retrying and filling the log with the same rejection.

### Security
- **aiohttp floor raised to 3.14.3** for PYSEC-2026-3545, an out-of-bounds heap read in the C response parser that a malformed server response can trigger in the client. The bot is an aiohttp client, so this one applies. The other two in that batch do not: PYSEC-2026-3546 is server-side request smuggling and PYSEC-2026-3547 needs WebSockets, while the bot long-polls over HTTP and runs no aiohttp server. Verified by reading the advisories rather than by taking the fix-available column at face value.
- **Dev-only pins** for `cryptography>=50.0.0` (PYSEC-2026-3552, a PKCS#7 S/MIME padding oracle, reached only through `types-docker` -> `types-paramiko`) and `pip>=26.2` (PYSEC-2026-3721, needs a malicious package index). Neither package is in the Docker image. Pinned so `pip-audit` stays clean without an ignore list, which is the policy set in v0.18.1.
- `requirements.txt` aiohttp and aiogram floors realigned with `pyproject.toml`; they had drifted to 3.13.5 and 3.4.0.

### Fixed
- **The Features panel dropped rows after an unrelated save.** Saving the auto-heal or memory-restart container picker rebuilt the panel without `unraid_config`, so the Unraid notification row vanished until you reopened `/manage`. Pre-existing since v0.20.0; found while adding the UPS row, which would have had the same problem.

### Notes
- `upsd` binds to `127.0.0.1` only by default. A containerised bot needs `LISTEN 0.0.0.0 3493` in `upsd.conf` before it can connect. This is the setup step most likely to trip people up.
- The orphaned `unraid.polling.ups` and `unraid.thresholds.ups_battery` keys are still ignored. UPS settings live under `nut:` now.
- 74 new tests. The client's happy paths run against a real asyncio TCP server speaking the documented protocol rather than a mocked socket, since the parsing is the part most likely to be wrong and a mock would only replay its own assumptions.

## [0.20.0] - 2026-08-02

Both changes were designed and verified against a live Unraid server (API
introspection plus real query responses) rather than against the published
schema, which caught two things the schema alone would not have.

### Fixed
- **A parity sync was reported as a disk failure.** A sync or rebuild writes to its target, so the array reports that disk as `DISK_INVALID` until it completes — and `array_monitor.py` alerted on anything that wasn't `DISK_OK`. Confirmed live: a server 45% through a parity sync was sending "💾 Parity Disk Problem — Status: DISK_INVALID, Expected: DISK_OK", while Unraid's own feed described the same event as "Parity Sync/Data Rebuild (25.3% completed)". The monitor now requests `parityCheckStatus` (from the `array` query it was already making) and reports progress instead. Suppression is deliberately narrow — only `DISK_INVALID`/`DISK_NEW`, only while an operation is running; a `DISK_DSBL` mid-sync still alerts, and a disk still faulty *after* the sync alerts then.
- **The end of a parity operation was never announced.** `DISK_INVALID` → `DISK_OK` silently cleared the dedup flag, so you were told a rebuild started but never that it finished. Completion, cancellation and failure now each send a message with the error count — reported as "not reported" rather than `0` when the API returns null, which it does in practice.

### Added
- **Unraid notification relay** (`src/unraid/monitors/notification_monitor.py`) — forwards Unraid's own notification feed (SMART, disk errors, share-full, parity results, plugin updates) into Telegram, so there is one place to look instead of two. Opt-in, off by default.
  - **Importance floor**, default `WARNING`. The feed carries a lot of routine INFO chatter (backup finished, parity-tuning pause/resume) that would be noise in a chat window.
  - `/manage` → ⚙️ Features → 🔔 enables it (needs a restart, like image updates) and a second button cycles the floor `WARNING → ALERT → INFO`, which applies **live** — the running monitor reads it off the shared config object each poll.
  - **Primes on first run** rather than replaying the existing backlog into your chat.
  - Dedup on the notification `id` (which embeds a unix timestamp, so ids never repeat), persisted to `data/announced_notifications.json` and bounded at 500 entries, so a restart doesn't re-announce.
  - Capped at 10 relayed per poll with the remainder announced as a count — never silently dropped. A failed send is not marked as seen, so it is retried.
  - An unrecognised importance from a future Unraid release is treated as urgent and relayed, rather than dropped by a filter that has not heard of it.
- `UnraidClientWrapper.get_notifications()` and GraphQL variable support in `_execute_query`.
- Config: `unraid.notifications.{enabled,min_importance}` and `unraid.polling.notifications`. An unknown `min_importance` logs a warning and falls back to `WARNING` rather than silently disabling the filter.

### Notes
- **UPS monitoring is still not implemented and is not in this release.** The schema supports it (`upsDevices` is present on current Unraid API versions), but it is fed by `apcupsd` over USB — with no USB data link there is nothing to read, and a monitor would report "no UPS" forever. If a UPS is connected later, its events arrive through the notification relay above with no code change.

## [0.19.0] - 2026-08-02

Bug-fix release from a multi-lens audit of the inline-button surface. Four of the
fixes below are for buttons that were reachable from a default install and did
nothing — or the wrong thing — during exactly the incidents they exist for.

### Fixed
- **Array capacity threshold options failed after saving.** `_UNRAID_METRICS` is keyed on the picker's metric name (`capacity`) while the button carries the setter's key (`array_usage`), so `_apply_threshold` persisted the new value and *then* raised `KeyError` before confirming — the user saw a spinning button and no reply, with the config already changed. Added the reverse mapping plus a guard that rejects an unknown metric before writing. The whole `arr_set`/`srv_set` family was untested; it now has coverage including a picker→setter round-trip.
- **Stop buttons on Unraid "Memory Critical" alerts did nothing** unless `memory_management.enabled` was true. The alert renders them whenever Unraid monitoring is on, but the `mem_kill:` handler was registered only alongside the pressure-monitoring loop. `MemoryMonitor` is now built regardless (the object is inert until `start()`), so the buttons work in both configurations; `bg.memory_monitor` remains the single signal for starting the kill loop and for reporting the feature as enabled.
- **"Re-mute 1h" muted for 60 hours.** The container branch of `_remute_keyboard` emitted seconds (3600/86400) into `mute_callback`'s minutes API, which clamps rather than rejects — so 1h became 60h and 24h became the 30-day maximum. Now 60/1440, matching the server and array branches.
- **`/pull` silently dropped nvidia GPU access.** `_extract_run_config` preserved `Devices` (Intel QuickSync `/dev/dri`) but not `DeviceRequests`, `Runtime` or `GroupAdd`, so an nvidia container came back healthy and no longer transcoding — and the rollback path reused the same config, so it could not undo it. All three are now carried across.
- **`/manage` Status, Resources, Server and Disks were one-way doors.** Editing a message without `reply_markup` makes Telegram drop the keyboard entirely; those four panels had no way back short of re-typing `/manage`. Each now carries Refresh + Back, like Ignores, Mutes and Features already did.

### Added
- **Telegram command menu** (`src/bot/command_menu.py`) — typing `/` now autocompletes. The menu is derived from the `Command` filters actually registered on the dispatcher, so an install without Docker, Unraid or an LLM key never advertises a command it cannot run. It is published after *all* registration (including `/health`, which is registered in `start_monitoring` rather than `register_commands`), since the menu is a snapshot taken at call time. Hyphenated commands (`/mute-server`, `/cancel-kill`) still work when typed but are logged as ineligible, since Telegram rejects the whole call if any menu name contains a hyphen.
- **Global error handler** (`dp.errors`) — an exception inside a handler now logs with a traceback and replies "⚠️ That failed (…)" instead of vanishing. For a button it answers the callback first so the client stops spinning, in its own guard — an expired callback query must not take the explanation down with it.
- **Catch-all callback handler** — any callback no other handler claims is answered with "That button is no longer available." A stale keyboard or a prefix mismatch can no longer leave a button spinning indefinitely.

### Changed
- `safe_edit` treats Telegram's "message is not modified" as a benign no-op (returns `False`) rather than raising — a Refresh that finds nothing changed is not an error. Other `TelegramBadRequest` failures still propagate.
- `/cancel-kill` still reports "Memory management is not enabled" when the pressure loop is off, now that the monitor object exists either way.

### Known gaps
- **UPS monitoring does not exist** despite being documented in the README (`ups` poll interval, `ups_battery` threshold), the user guide ("UPS battery below threshold") and the server-mute confirmation text. There is no UPS query, monitor or alert in `src/`, and `config.py` does not parse either key. Unraid's GraphQL API exposes `upsDevices`; wiring it up is the obvious next release. Same for SMART, which `/disks` is documented as showing but does not.

## [0.18.1] - 2026-07-18

### Security
- **All aiohttp CVE ignores dropped** — aiogram 3.30 lifted its `aiohttp<3.14` cap, so aiohttp is now 3.14.1, which fixes the two long-ignored advisories (CVE-2026-34993, CVE-2026-47265) *and* the nine new aiohttp PYSEC advisories published 2026-07-18 that turned CI red minutes after the v0.18.0 push. CI pip-audit now runs with **no ignore flags**.
- Bumped `cryptography` (47.0.0 → 49.0.0), `msgpack` (1.1.2 → 1.2.1), and `pydantic-settings` (2.14.1 → 2.14.2) past their respective advisories. `pip-audit`: no known vulnerabilities.

### Changed
- aiogram 3.28.2 → 3.30.0 (floor raised to `>=3.30.0`); full suite re-verified on the new versions.

## [0.18.0] - 2026-07-18

### Added
- **Top memory users in pressure warnings** — the memory warning alert now lists the top 5 memory-consuming containers across *all* running containers (largest first), not just the killable ones, so you can see at a glance who is actually eating the RAM. One bounded snapshot (`_memory_snapshot`, capped by `stats_timeout`) feeds both the text and the button labels; if Docker is slow under pressure the alert falls back to names without figures rather than being delayed.
- **Memory restart list** (`memory_management.restart_containers`) — containers that hog memory but recover after a bounce (classic Plex) can be offered a one-tap "🔄 Restart" button on warning *and* critical memory alerts, as the gentle alternative to stopping. Restarting the container that is mid-countdown for an auto-kill cancels the countdown. Restart buttons are rejected for protected containers and for names not on the list, even if spoofed.
- **Configure memory restarts from Telegram** — `/manage` → ⚙️ Features → 🧠 Configure memory restarts opens a tap-to-toggle container picker (same UX as auto-heal). Saves persist to `config.yaml` and apply live — the running `MemoryMonitor` shares the config object, so no bot restart is needed.

### Changed
- **Stop/Restart buttons on memory warnings are sorted by memory usage, largest first** — the biggest win is always the top button. The *auto-kill* order is unchanged and still follows the configured `killable_containers` priority order.
- **Memory alerts fall back to plain text if Markdown parsing fails** — container names can contain Markdown special characters (underscores are common); a parse failure now resends the alert without formatting instead of silently dropping it during a memory event.

## [0.17.0] - 2026-06-28

### Added
- **Per-container memory on the kill buttons** — the memory-pressure warning/critical alerts now show how much RAM each killable container is using right on its "⏹ Stop" button (and in the alert text), so you can free the most memory first. `MemoryMonitor` now reads this itself for just the killable containers (`get_killable_memory`), so it works even when resource monitoring is disabled and is robust if Docker is slow under pressure (bounded by `stats_timeout`, falls back to names-only).
- **Memory feedback when a container is stopped** — stopping a container (via button or the auto-kill countdown) now reports how much memory it was using and the system memory level afterwards (e.g. "It was using ~1.8GB. System memory now 78% (6.2GB free)."). `kill_container` returns a new `KillResult` carrying this context.

### Changed
- The memory alert handler no longer depends on the resource monitor for button labels — memory figures are supplied by `MemoryMonitor` through the alert itself.
- The auto-kill confirmation reads system memory *after* the stop (it previously reported the pre-kill figure).

## [0.16.1] - 2026-06-25

### Fixed
- **Memory pressure warning lists only running containers** — the "Killable containers" warning alert offered a "⏹ Stop" button for every configured killable container, including ones already stopped (which can't free any memory). It now lists and offers only containers that are killable *and* currently running, and says "none running" when there are none. The running filter is shared with the critical-alert path (`_get_running_killable`), so both stay consistent.

## [0.16.0] - 2026-06-12

Remediation of the June 12 codebase audit (vault: `audits/Unraid Monitor/reports/audit-2026-06-12-0639.md`) — all actionable findings implemented.

### Added
- **Container health check** — the bot now touches a liveness heartbeat file from its event loop every 60s (`src/utils/heartbeat.py`), and the Dockerfile gained a `HEALTHCHECK` that fails when the file goes stale. Bot health shows up in `docker ps` and the Unraid dashboard with no port mapping required. The heartbeat starts before the setup wizard too, so a container mid-setup doesn't report unhealthy.
- 10 new tests (1179 total): flush retry/drop semantics, queue dedup, spoofed `model_select` rejection, heartbeat liveness.

### Fixed
- **Queued alerts are no longer lost on a failed flush** — the pre-`/start` queue was cleared *before* delivery, so a transient Telegram failure during the flush silently discarded boot-time alerts. An alert now counts as delivered once any chat receives it; alerts that fail every chat get one retry on the next flush, then are dropped with a logged warning.
- **Identical consecutive alerts dedup at queue time** — two identical crash alerts queued before `/start` no longer both deliver.
- **Auto-heal save surfaces dropped names** — if `set_containers()` ever filters an invalid name, the `/manage` save answer now says how many were skipped instead of staying silent.

### Security
- **`model_select:` callback validated against the registry** — the last callback family without input validation. A spoofed callback can no longer persist arbitrary provider/model strings into `data/model_selection.json`; unknown pairs get "Invalid selection".
- **pip-audit is now blocking in CI** — it previously ran with `|| true`, which is how the aiohttp CVEs went unnoticed. The two known aiohttp advisories (CVE-2026-34993, CVE-2026-47265; fixed only in 3.14, which aiogram caps below) are explicitly `--ignore-vuln`-ed with justification: neither is exploitable here (no `CookieJar.load()`, no per-request cookies). Any *new* CVE now fails the build. aiohttp floor raised to 3.13.5 with a comment documenting the situation.
- **Diagnostic prompt sanitizes container config** — volume mounts, env vars, and port mappings now pass through `sanitize_for_prompt()` like every other prompt input (defense-in-depth against a compromised container injecting instructions).

### Changed
- **Explicit LLM timeouts** — Anthropic/OpenAI clients are constructed with a 120s timeout (SDK default is ~10 minutes), Ollama gets 300s (local models on CPU are legitimately slow), and startup model discovery is capped at 15s so a slow API can't stall boot.

## [0.15.1] - 2026-06-08

### Changed
- **Documentation refreshed for current features** — the README's "What's New" was still pinned to v0.12.0; replaced it with a v0.15.0 summary, and updated the feature list and command table to reflect the `/manage` Features panel (server/disks/features sections) and per-feature `/model` overrides (`chat`/`diagnose`/`analyze`).
- **User guide expanded** — added an Optional Features section documenting image-update detection and auto-heal (how to enable from `/manage` → ⚙️ Features and via `config.yaml`), documented per-feature model switching, and added the Features panel to the Manage Dashboard walkthrough.
- **Data Storage docs** — listed the previously-undocumented `announced_version.json` and `announced_updates.json` files.

## [0.15.0] - 2026-06-06

Audit remediation release — all 16 items from the June 6 codebase audit (`audit-reports/audit-2026-06-06-1538.md`).

### Fixed
- **Auto-heal now actually retries containers that stay unhealthy** — the `_unhealthy_alerted` dedup set blocked the post-restart unhealthy event from re-entering `heal()`, so a persistently-broken container got exactly one restart attempt and then silence: the documented storm guard (`max_restarts` per `window_minutes`) and the give-up escalation were only reachable for *flapping* containers. The dedup flag is now cleared after each heal attempt (unless the healer has given up), so the storm guard — not the dedup set — bounds the retry loop. `heal()` also checks the result of `controller.restart()` now: a failed restart sends a distinct "❌ Auto-heal failed" alert instead of the success-implying "attempt N/M". Failed attempts count toward the storm guard so a restart that keeps erroring escalates instead of retrying forever.
- **Image-update alerts no longer repeat after a bot restart** — the dedup map (container → announced digest) was in-memory only, and the bot restarts itself routinely (setup wizard, `/manage` feature toggles, `/restart`). It now persists to `data/announced_updates.json` (atomic write, corrupt-file tolerant) and prunes entries for removed containers — never on a failed Docker poll, so a daemon outage can't wipe it.
- **`/diagnose` no longer goes silent after "Analyzing…" when Docker hiccups** — `gather_context()` only handled `NotFound`; an `APIError` from `containers.get` or any failure fetching logs crashed the handler. Daemon errors now degrade to "couldn't gather context", and unavailable logs degrade to a partial diagnosis with `(logs unavailable)`.
- **Concurrent `/restart` triggers no longer send duplicate notices** — a module-level guard with a `finally` reset (a *failed* `os.execv` clears it so retries still work).
- **Corrupted `data/announced_version.json` is removed on read** so "What's new" isn't re-shown on every boot after a bad write.

### Security
- **Unraid API error bodies are now redacted and truncated in all paths** — `_execute_query()` raised exceptions containing the full response body (the connectivity test already redacted; the query paths didn't). New `_safe_body()` helper redacts the API key *before* truncating so a key straddling the cut-off can't partially leak.
- **Auto-heal picker validates container names** — `fh_tog:` callback data is now checked against the live candidate list (every other callback family already validated), and `AutoHealConfig.set_containers()` defensively filters invalid names, so a spoofed callback can't persist junk into config.yaml.
- **Dependency CVE scanning added** (`pip-audit` in dev deps + non-blocking CI step). First run found 6 CVEs: `idna`, `requests`, `urllib3` upgraded in the lockfile. `aiohttp` 3.13.5 (CVE-2026-34993, CVE-2026-47265, fixed in 3.14.0) remains pinned by aiogram 3.28.2 (`aiohttp<3.14`) — exposure is client-only; re-check when aiogram releases.
- **Defense-in-depth**: diagnostic `alert_context` strings pass through `sanitize_for_prompt()`, and `markdown_to_telegram_html` now has explicit regression tests proving model output can't inject `<tg-spoiler>`/`<a href>` tags.

### Changed
- **AutoHealer storm-guard window uses `time.monotonic()`** instead of wall-clock, so NTP steps can't stretch or shrink it; `_recent_count` renamed to `_prune_and_count` to reflect its mutation.
- **`alert_callbacks.py` callback parsing deduplicated** — four shared helpers (`_parse_container_callback`, `_parse_valued_callback`, `_parse_metric_callback`, `_parse_minutes_callback`) replace ~230 lines of repeated parse→validate→lookup boilerplate across 12 handlers (935 → 838 lines). New alert buttons get name validation for free.
- `atomic_yaml_write()` sets 0o644 on fresh files (matching `version_store.py`); `ResourceMonitor._violation_last_seen` initialised in `__init__` instead of lazily; `extract_local_digests` properly typed.

### Added
- `send_autoheal_alert(..., failed=True)` variant across protocol, manager, and proxy with a distinct failure message.
- 23 new tests (1169 total), including an end-to-end storm-guard test (unhealthy → 3 restarts → exactly one give-up escalation → silence) and a restart-survival test for image-update dedup.

## [0.14.4] - 2026-06-05

### Fixed
- **Startup card no longer shows Unraid System/Array as red when they're actually running** — a timing race in the startup notification. Each monitor sets `is_running` synchronously at the top of its `start()` coroutine, but `asyncio.create_task()` only *schedules* that coroutine. The Unraid system/array monitors are created *after* `await client.connect()` with nothing yielding before the card is built, so their tasks hadn't run yet and rendered 🔴 (they were running fine moments later — `/health` always showed green). Also fixed the latent case where, with Unraid not configured, there's no `connect()` await at all and *every* monitor could show red. `_start_background_monitors` now yields one event-loop turn (`await asyncio.sleep(0)`) before returning, so all monitors report their real state when the card snapshots them.

## [0.14.3] - 2026-06-05

### Changed
- **Friendlier natural-language chat** — the NL assistant now plays along with creative, on-topic requests instead of refusing them. "Tell me a story about the server", "status as a captain's log", "roast my containers", "how's it doing in haiku" now get fulfilled by pulling the real stats with tools first, then answering in the requested style (grounded in actual numbers, never invented). It still declines genuinely off-topic asks (e.g. "write my essay") and stays scoped to the server, containers, array, and disks. Tone/personality guidance added to `SYSTEM_PROMPT` in `src/services/nl_processor.py`; action/tool behaviour unchanged.

## [0.14.2] - 2026-06-05

### Fixed
- **AI replies no longer show literal `*` characters** — the LLM returns standard CommonMark (`**bold**`, `### headings`, `*italic*`), but the natural-language chat handler sent it with no parse mode (so the asterisks rendered literally) and `/diagnose` sent it as Telegram legacy Markdown (which can't parse `**`, silently stripping the formatting). Model output is now converted to Telegram **HTML** before sending, so bold/italic/headings/code render correctly. HTML is the most forgiving parse target — text is escaped and only balanced tags are emitted, so an unmatched delimiter degrades to harmless text instead of breaking the whole message.

### Added
- `src/utils/telegram_format.py` — `markdown_to_telegram_html()` converter (snake_case- and math-safe emphasis rules, fenced/inline code, links, list markers) plus `strip_html_tags()` for the plain-text fallback. Applied to NL chat, `/diagnose` (+ details), and the Diagnose alert button.

## [0.14.1] - 2026-06-05

### Fixed
- **Restart-to-apply never came back** — enabling image updates (and the setup-wizard restart) called `dp.stop_polling()` before `os.execv`, which unwound `main()`'s polling loop and ran its shutdown `finally`, cancelling the restart coroutine before it re-exec'd. The bot shut down cleanly but never restarted (it only recovered if Docker's restart policy happened to be set). `restart_bot()` now re-execs directly without stopping polling or closing the session — `os.execv` replaces the whole process, and Python's close-on-exec defaults drop the in-flight long-poll so Telegram frees the getUpdates slot for the fresh process.

## [0.14.0] - 2026-06-05

### Added
- **Features panel in `/manage`** — a new ⚙️ Features section explains image-update detection and auto-heal, and lets you enable them from Telegram instead of editing `config.yaml`
- **Enable image updates from Telegram** — one tap persists `image_updates.enabled` and restarts the bot to apply it
- **Auto-heal container picker** — choose which containers get auto-restarted when unhealthy via a tappable picker (protected containers excluded); applies live with no restart, since the running `AutoHealer` shares the config object
- **Discoverability hint** — the startup card and `/health` now point to `/manage` → ⚙️ Features whenever image updates or auto-heal is off

### Changed
- `ImageUpdatesConfig` and `AutoHealConfig` gained runtime persistence (`set_enabled` / `set_containers`) mirroring the existing `ResourceConfig`/`UnraidConfig` pattern
- Extracted a reusable `restart_bot()` helper (`src/restart.py`); the setup-wizard restart paths now use it

## [0.13.0] - 2026-06-04

### Added
- **Alert-context-aware diagnostics** — `/diagnose` and the Diagnose alert button now pass the triggering alert type (crash / errors / restart-loop / high-usage) into the analysis, so the AI grounds its answer in what actually fired
- **Richer diagnostic context** — `DiagnosticService` now gathers full container state (status, running, OOM-killed, Docker error, health check, volumes, ports, restart policy) and secret-filtered environment variables, producing far more accurate root-cause analysis

### Changed
- **Status-aware diagnosis prompt** — the prompt states the container's current status (won't claim a running container exited) and instructs the model to check existing volumes/env before suggesting config changes
- **Diagnostic token limits raised** — brief 300→500, detail 800→1000 to accommodate the richer context

### Security
- **Env var redaction in diagnostics** — environment variables are filtered against a secret-name pattern (key/secret/password/token/credential/auth) before being shown to the LLM

## [0.12.0] - 2026-06-03

### Added
- **Image-update detection** (opt-in: `image_updates.enabled`) — polls registries every 24 hours (configurable via `image_updates.poll_interval_hours`), sends a batched digest alert when newer images are available, with per-container Pull buttons
- **Auto-heal** (opt-in: `auto_heal.containers`) — automatically restarts opted-in containers that report a Docker HEALTHCHECK `unhealthy` status; storm guard prevents restart loops (configurable `max_restarts` / `window_minutes`); protected containers are never touched
- **Richer startup message** — on first boot after a version upgrade, shows a "What's new" section with user-facing highlights; persists last-announced version to `data/announced_version.json`
- **CI test pipeline** — GitHub Actions workflow runs tests, ruff lint, and mypy type-check on every push and pull request

## [0.11.1] - 2026-05-17

### Changed
- **Dependencies upgraded** — aiogram 3.26→3.28, aiohttp 3.13.3→3.13.5, anthropic 0.85→0.102, openai 2.29→2.37, pydantic 2.12→2.13, mypy 1.20→2.1
- **Removed unused `unraid-api` dependency** — project uses direct GraphQL via aiohttp; removes unnecessary transitive deps
- **Tightened openai constraint** — lower bound raised from >=1.50.0 to >=2.0.0 to prevent accidental v1 downgrades
- **Added mypy to dev dependencies** — was previously installed but undeclared in pyproject.toml

## [0.11.0] - 2026-05-14

### Security
- **Prompt injection defense** — Tool results and error messages fed to LLM now sanitized via `sanitize_for_prompt()` to prevent prompt injection from container logs
- **MemoryMonitor race condition** — Kill/cancel/confirm operations now use `asyncio.Lock` to prevent TOCTOU races between concurrent button presses
- **SSRF protection in setup wizard** — Host input validated to block loopback, link-local (cloud metadata), and malformed addresses
- **File permissions** — Ignore manager files written with `0o644` instead of `0o666`
- **Mute duration cap** — Container, array, and server mute durations capped at 30 days
- **API key redaction** — Unraid API key redacted from connection error logs

### Fixed
- **ChatIdStore atomic writes** — Chat ID persistence now uses tempfile + `os.replace` to prevent corruption on crash
- **CrashTracker memory leak** — Stale entries evicted every 100 crash records; `_unhealthy_alerted` cleared on reconnect
- **Pattern cache unbounded growth** — LogWatcher regex cache now bounded to 64 entries
- **Provider re-instantiation** — LLM providers now cached by `(provider_name, model_name)` key; cache cleared on model switch
- **Thread pool exhaustion** — LogWatcher uses a dedicated `ThreadPoolExecutor` instead of the shared default pool
- **Parse duration unbounded** — Mute duration parsing capped at 7 days
- **NL processor message copying** — Fixed unnecessary list copy on each tool-use iteration

### Changed
- **`register_commands` refactored** — Split 365-line function into 4 focused helpers (`_register_ignore_commands`, `_register_unraid_commands`, `_register_memory_commands`, `_register_manage_commands`)
- **`start_monitoring` refactored** — Extracted `_init_alert_infrastructure`, `_init_nl_processor`, `_send_startup_notification` helpers
- **YAML persistence deduplicated** — Three identical atomic-write blocks replaced with shared `atomic_yaml_write()` in config.py
- **Threshold picker deduplicated** — Array and server threshold callbacks consolidated into shared `_show_threshold_picker` / `_apply_threshold` helpers
- **Monitor encapsulation** — All 6 monitors expose `is_running` property; health command no longer accesses private `_running` attributes
- **Startup parallelized** — Anthropic model discovery and Ollama model discovery now run concurrently via `asyncio.gather`
- **Private attribute encapsulation** — `NLProcessor.set_controller()` replaces direct `_executor._controller` mutation
- **Module-level mutable dict safety** — `_MODEL_FAMILIES` copied to instance level in `ProviderRegistry`
- **Threshold steps centralized** — `CPU_THRESHOLD_STEPS` and `MEMORY_THRESHOLD_STEPS` moved to `constants.py`
- **Dev dependencies** — Added `pytest-cov`, `anthropic`, and `openai` to `[project.optional-dependencies] dev`
- **Version detection** — `/health` command reads version from package metadata instead of hardcoded string

## [0.10.3] - 2026-05-14

### Fixed
- **Tool-calling chat messages rejected by API** — Assistant messages with tool calls used a normalized `tool_calls` key that the Anthropic API rejects (`Extra inputs are not permitted`). `_translate_messages` now converts these to proper Anthropic `tool_use` content blocks. This only affected messages that triggered tool use (e.g. "What containers are running?"); direct-answer messages (e.g. "What can you do?") were unaffected.

## [0.10.2] - 2026-05-14

### Fixed
- **Model alias chain resolution** — Retired model aliases (e.g. `claude-sonnet-4-5-20250929`) resolved to the family name `"sonnet"` but stopped there, sending an invalid model name to the API. `_resolve_model` now recursively chains aliases through families to concrete IDs
- **Config template** — Default config template now uses family names (`haiku`, `sonnet`) instead of dated model IDs, so new installs are resilient to model retirements

## [0.10.1] - 2026-05-14

### Fixed
- **Dynamic provider resolution** — NL processor and diagnostic service now resolve their LLM provider dynamically from the registry on each call, so `/model` changes take effect immediately without restart
- **`/model` not updating config.yaml** — Model changes via `/model` now persist to both `model_selection.json` (runtime) and `config.yaml` (permanent), keeping the config file in sync

## [0.10.0] - 2026-05-14

### Added
- **Server alert action buttons** — CPU temperature and CPU usage alerts now include Mute (1h/24h) and Adjust Threshold buttons with `srv_mute:`, `srv_thresh:`, `srv_set:` callback patterns
- **Mute expiry re-mute buttons** — Mute expiry notifications now include Re-mute 1h/24h buttons, adapting callback data to the mute type (container, array, or server)
- **Model family system** — Config and `/model` accept family names (`sonnet`, `haiku`, `opus`) instead of exact model IDs; resolved to latest available via `client.models.list()` at startup with hardcoded fallbacks
- **Per-feature model switching** — `/model chat sonnet`, `/model diagnose haiku`, `/model analyze opus` set models per AI feature; `/model <feature> default` resets to global; persisted to `model_selection.json`
- **Retired model aliases** — Automatically maps discontinued model IDs (e.g. `claude-sonnet-4-5`) to current replacements with a logged warning

### Changed
- **Default model constants** — Defaults now use family names (`haiku`, `sonnet`) instead of dated model IDs, making config resilient to model retirements
- **`/model` command** — Shows per-feature model status, supports quick-set syntax (`/model sonnet`), and displays family names in provider picker
- **UnraidConfig.set_threshold** — Extended to persist `cpu_temp` and `cpu_usage` thresholds in addition to array thresholds

## [0.9.7] - 2026-05-13

### Added
- **Array alert action buttons** - Array capacity and disk temperature alerts now include inline Mute (1h/24h) and Adjust Threshold buttons, matching the UX of container alerts
- **Runtime array threshold adjustment** - Capacity and disk temp thresholds can be changed via alert buttons and persist to config.yaml

### Changed
- **UnraidConfig persistence** - Array thresholds now support runtime modification with automatic config.yaml persistence

## [0.9.6] - 2026-04-22

### Fixed
- **Alerts lost after restart** - ChatIdStore was in-memory only; after any bot restart, all alerts silently dropped until user sent a message. Now persists chat IDs to `data/chat_ids.json` so alerts resume immediately
- **Self-monitoring feedback loop** - Log watcher's self-log filter missed `__main__` logger, causing the bot to detect its own "Alert queue full" warnings as errors, filling the queue faster

## [0.9.5] - 2026-03-18

### Changed
- **OpenAI SDK** - Bumped version pin to support v2.x (1.x → 2.29.0), enabling latest API features
- **psutil** - Bumped version pin to support v7.x (6.x → 7.2.2), improved macOS memory accuracy
- **Anthropic SDK** - Updated to v0.85.0

## [0.9.3] - 2026-03-12

### Fixed
- **Ruff lint errors** - Resolved all 20 pre-existing ruff lint violations across the codebase

### Changed
- **`.env.example` updated** - Added `OPENAI_API_KEY` and `OLLAMA_HOST` entries with improved comments reflecting multi-provider support

## [0.9.2] - 2026-03-07

### Added
- **Health check alerts** - Detects containers transitioning to unhealthy via Docker health_status events, sends alert with Restart/Logs/Diagnose buttons
- **Quick-action buttons on /status** - Single container detail view now shows Logs, Diagnose, Restart inline buttons
- **Mute expiry notifications** - Telegram notification sent when a mute expires, via periodic 5-minute flush task
- **Log drop metrics in /health** - Shows total dropped log lines when log storm protection activates
- **Alert queue depth in /health** - Shows pending alert count when alerts are queued before first /start
- **Mute non-existent warning** - Warns when muting a container name that doesn't match any known container
- **AlertManagerProxy tests** - 7 new tests covering proxy queuing, multi-user delivery, flush, and shutdown

### Fixed
- **Disk size unit conversion** - Fixed decimal-to-binary conversion for disk sizes (now uses 1024^3 for TiB)
- **IgnoreManager batch_updates race** - Moved `_save_runtime_ignores()` inside lock to prevent concurrent modification
- **Mute file permissions** - Changed from 0o666 to 0o644 for JSON persistence files
- **Defensive state copies** - `ContainerStateManager.get()`, `get_all()`, `find_by_name()` now return copies via `dataclasses.replace()`
- **Naive datetime consistency** - Strips timezone info when loading mute expiry times to prevent comparison errors
- **Graceful shutdown for alert queue** - Sentinel-based drain in DockerEventMonitor prevents alert loss during shutdown
- **Unraid auto-reconnect** - GraphQL client reconnects automatically on connection loss
- **Log drop rate limiting** - Warns once per 60s per container instead of flooding logs during storms
- **Network reconnect tracking** - ContainerController tracks failed network reconnections and appends warning to user message
- **Memory monitor decline fix** - Only resets `_restart_prompted` when no killed containers remain
- **PatternAnalyzer eviction** - Cache now evicts oldest entry by timestamp instead of arbitrary key
- **NL tool line clamping** - Line counts clamped to valid range `max(1, min(...))`
- **Config threshold clamping** - Unraid config values clamped to valid ranges at load time

### Changed
- **Removed dead code** - Removed backward-compat `handle_anthropic_error` alias and unreachable `return None` in telegram_retry
- **Narrowed exception catches** - `ignore_command.py` catches `TelegramBadRequest` specifically instead of broad `Exception`
- **Removed UPS from server mute categories** - No UPS monitoring exists; `CATEGORIES` now only `("server", "array")`
- **OpenAI version constraint** - Aligned to `>=1.50.0,<2.0.0`

## [0.9.1] - 2026-03-03

### Security
- **Pinned Docker base image** - `python:3.11-slim` now uses SHA256 digest to prevent supply chain attacks
- **Fixed overly permissive umask** - Changed from `0000` to `0022` in entrypoint.sh so created files are no longer world-writable
- **Moved AI SDKs to optional deps** - `anthropic` and `openai` are now optional dependencies under `[ai]` extra, reducing attack surface for non-AI deployments
- **Escape Markdown in container names** - All alert and command messages now use `escape_markdown()` for container names, preventing Telegram formatting injection from specially-crafted names
- **Callback data truncation** - `truncate_callback_data()` enforces Telegram's 64-byte limit on inline button callback data, preventing silent failures with long container names

### Fixed
- **Multi-user alert delivery** - Alerts are now sent to all authorized users instead of only the most recently active one. Affects server alerts, memory alerts, restart prompts, startup notifications, and wizard completion messages
- **Thread-safe RateLimiter** - Added `threading.Lock` to prevent race conditions between Docker event thread and async loop
- **Thread-safe IgnoreManager reads** - `get_all_ignores()`, `get_runtime_ignores()`, and `get_containers_with_runtime_ignores()` now hold the lock during reads; `defer_save` flag set under lock
- **Dirty flag on mute expiry** - `BaseMuteManager` now sets `_dirty = True` when cleaning expired mutes, ensuring the change is persisted
- **Memory threshold validation** - `MemoryConfig.from_dict()` validates that critical > warning > safe thresholds and falls back to defaults if misordered
- **Polling interval clamping** - Unraid system poll minimum 10s, array poll minimum 30s; prevents tight loops from misconfiguration
- **DEFAULT_LOG_WATCHING mutation** - Fixed shared mutable default dict being modified at runtime; now copies before use
- **Manage dashboard uses safe\_edit** - All manage sub-view callbacks now use `safe_edit()` instead of raw `answer()`, preventing Markdown parse failures
- **Unraid connectivity verification** - `UnraidClientWrapper.connect()` now verifies the server is reachable before setting `_connected = True`
- **Server alert formatting** - Server alerts now use `parse_mode="Markdown"` with `escape_markdown()` consistently
- **Dynamic cooldown text** - Error alerts show the configured cooldown duration instead of hardcoded "15 minutes"
- **Removed "Brisbooks" from defaults** - Removed author-specific container from default watched list

### Changed
- **Duration parser supports days** - Mute duration parser now accepts `"d"` suffix (e.g., `3d` for 3 days) in addition to `"m"` and `"h"`
- **PatternAnalyzer cache bounded** - LRU-style eviction at 256 entries prevents unbounded memory growth
- **NLProcessor user locks cleanup** - Stale (unlocked) entries pruned when dict exceeds 100 entries
- **Split SystemMonitor cache timestamps** - Each metric type (cpu, memory, temp) has its own cache timestamp for independent refresh
- **OpenAI/Ollama env vars in docker-compose** - Added `OPENAI_API_KEY` and `OLLAMA_HOST` to docker-compose.yml environment

### Removed
- Dead UPS mute methods (`mute_ups`, `unmute_ups`, `is_ups_muted`) from `ServerMuteManager` — no UPS monitoring exists

### Added
- `escape_markdown()` utility in formatting.py for safe Telegram message content
- `truncate_callback_data()` utility for safe inline button callback data
- 132 new tests: `test_formatting_utils.py` (53), `test_per_user_rate_limiter.py` (10), expanded `test_sanitize.py` (14 new), expanded `test_unraid_client.py` and `test_unraid_system_monitor.py`
- Total test count: 1020 (up from 888)

## [0.9.0] - 2026-02-25

### Added
- **Container recovery notifications** - When a previously crashed container starts successfully, the bot sends a brief "✅ recovered" alert. Includes 5-minute cooldown to prevent spam and automatically clears crash history on recovery
- **`/help` section buttons** - Help is now organized into 4 navigable categories (Containers, Server, Alerts, Setup) with inline keyboard buttons instead of a wall of text
- **Typing indicators** - Long operations (diagnose, resources, Unraid commands, control actions) show "typing..." in chat while processing
- **`safe_reply` / `safe_edit` helpers** - Centralized Markdown-safe messaging with automatic `TelegramBadRequest` fallback to plain text, used across all command handlers
- **`format_mute_expiry` helper** - Mute expiry times now show contextual dates: "until 14:30" (same day), "until tomorrow 14:30", or "until Feb 26 14:30" (further out)
- **Back button in `/manage` sub-views** - All manage sub-views (ignores, mutes, ignore details) now include a ⬅️ Back button to return to the dashboard

### Changed
- **Control confirmations use inline buttons** - `/restart`, `/stop`, `/start`, `/pull` now show ✅ Confirm / ❌ Cancel buttons instead of requiring a text "yes" reply. Removed `ConfirmationManager` and `YesFilter`
- **Diagnose "More Details" is a button** - After a `/diagnose` brief, users click a 📋 More Details button instead of typing "more details". Also shows Restart and Logs quick-action buttons. Removed `DetailsFilter`
- **Diagnose matches all alert types** - Replying `/diagnose` to an alert now works for CRASHED, ERRORS IN, and RESTART LOOP alerts (previously only matched CRASHED)
- **Ignore selection uses toggle buttons** - `/ignore` now shows ☐/☑ toggle buttons per error with Select All, Done, and Cancel instead of numbered text selection
- **Manage remove uses delete buttons** - `/manage` → Ignores and Mutes views show per-item 🗑 delete buttons instead of numbered text input
- **Styled usage messages** - `/restart`, `/stop`, `/start`, `/pull`, and `/logs` usage hints now use code formatting and show partial name examples

### Removed
- `src/bot/confirmation.py` - Replaced by inline button confirmation in control_commands.py
- `YesFilter`, `DetailsFilter`, `IgnoreSelectionFilter`, `ManageSelectionFilter` classes - All replaced by callback query handlers
- `tests/test_yes_handler.py`, `tests/test_details_handler.py`, `tests/test_confirmation.py` - Tests for removed components

## [0.8.3] - 2026-02-17

### Fixed
- **Memory restart prompt spam** - After killing a container for memory pressure, the "Restart X?" prompt was sent every 10 seconds instead of once, flooding the chat with duplicate messages
- **Memory restart buttons missing** - The restart prompt was plain text with no interactive buttons, so users couldn't actually accept or decline the restart. Added Yes/No inline keyboard buttons that properly confirm or decline the restart

## [0.8.2] - 2026-02-12

### Fixed
- **Self-monitoring loop** - Bot no longer alerts on its own internal Python log output when watching its own container, preventing feedback loops where errors trigger alerts about those same errors
- **Pattern analyzer noise** - JSON parse failures from Haiku responses now log at WARNING instead of ERROR, since they are model output quality issues, not system errors

## [0.8.1] - 2026-02-10

### Added
- **Restart loop detection** - Detects containers crashing 5+ times in 10 minutes and sends escalated alerts with crash count, separate from normal rate-limited crash alerts
- **`/health` command** - Shows bot version, uptime, all monitor statuses (running/stopped/disabled), Unraid connection state, and recent crash activity
- **Startup notification** - Bot sends a message on startup with container count, watched count, and Unraid status

### Fixed
- **Concurrent NL requests** - Per-user `asyncio.Lock` prevents interleaved Claude API calls from corrupting conversation memory
- **`signal.SIGALRM` crash on non-main thread** - Regex timeout for ignore patterns now uses daemon thread + `join(timeout)` instead of signals
- **Image pull hangs forever** - `pull_and_recreate()` now has a 5-minute timeout on Docker image pulls
- **Docker `load_initial_state()` blocking event loop** - Wrapped in `asyncio.to_thread()` on startup
- **Stale rate limiter entries** - `cleanup_stale()` called at start of each resource monitor poll cycle
- **Container names breaking Markdown** - Escaped underscores/special chars in `/status` and `/logs` multi-match responses
- **YAML parse errors crash startup** - `load_yaml_config()` catches `yaml.YAMLError` and raises descriptive `ValueError`
- **Unraid connection failure silent** - Now sends Telegram notification when Unraid connection fails on startup
- **`os.execv` restart leaking polling** - `dp.stop_polling()` called before exec in wizard completion
- **Concurrent wizard sessions corrupt state** - Only one user can run the setup wizard at a time
- **SSL verification disabled insecurely** - Replaced `ssl=False` with proper `SSLContext` in wizard connection test
- **Double signal handler shutdown** - Guard prevents re-entrant `_graceful_shutdown()` calls
- **Pattern cache XOR collision** - Changed cache key from `id() ^ id()` to tuple `(id(), id())`
- **`call_soon_threadsafe` crash during shutdown** - Wrapped with `RuntimeError` catch in log watcher threads
- **`from_user` None crash in ignore handlers** - Early return guard for channel/anonymous messages
- **Fire-and-forget startup task** - Background monitor task now tracked for graceful shutdown
- **Log watcher unbounded queue** - Added `maxsize=10000` with safe-put that drops on overflow (log storm protection)
- **Config `None` for empty YAML lists** - `ignored_containers` and `protected_containers` default to `[]` instead of `None`
- **Atomic config writes** - `save_yaml_config()` uses `tempfile` + `os.replace()` to prevent corruption on crash

## [0.8.0] - 2026-02-10

### Added
- **Telegram-based setup wizard** - On first run (no config.yaml), an interactive wizard guides users through setup via Telegram chat instead of generating a silent default config
- **Container auto-classification** - Pattern matching identifies ~30 common container types (databases, media servers, download clients, etc.) and assigns them to categories (priority, protected, watched, killable, ignored)
- **AI-assisted classification** - Unknown containers are classified by Claude Haiku when an Anthropic API key is available, with AI suggestions marked in the summary
- **Unraid connection testing** - Wizard auto-detects HTTPS/HTTP and port for the Unraid server
- **`/setup` command** - Re-run the setup wizard at any time; merges non-destructively with existing config (preserves thresholds, custom settings, and Unraid connection details)
- **`/cancel` command** - Exit the setup wizard mid-flow
- **Category descriptions** - Each adjust button in the wizard shows a description explaining what the category is for
- **Auto-restart after wizard** - Bot automatically restarts via `os.execv` after setup completes (works regardless of Docker restart policy)
- **Smart re-run behaviour** - `/setup` re-run tests existing Unraid connection and skips the IP prompt if it works; preserves existing container categories from config instead of re-classifying
- `ContainerClassifier` service with pattern rules and batch AI classification
- `ConfigWriter` with `write()` and `merge()` methods for config.yaml management
- `SetupModeMiddleware` blocks non-wizard commands during setup
- 78 new tests across 4 test files

### Fixed
- **ImageNotFound crash on startup** - Containers referencing removed Docker images (common after updates) caused crashes in event monitor, diagnostic service, container control, and wizard container listing
- **Wizard connection test failures** - Added required `apollo-require-preflight` CSRF header, valid GraphQL query with leaf fields, and logging for connection test diagnostics
- **`/setup` re-run overwrote Unraid settings** - Connection test tried HTTPS:443 first and overwrote working HTTP:80 config; now preserves existing connection settings when they work

### Changed
- **`main.py` refactored** - Extracted `start_monitoring()` function and `_BackgroundTasks` class for cleaner startup; first-run path defers all monitoring until wizard completes
- Removed `generate_default_config()` call from startup (wizard replaces it)

## [0.7.4] - 2026-02-10

### Changed
- **PUID/PGID entrypoint for Unraid permissions** - Container now starts as root and uses an entrypoint script to fix ownership of bind-mounted `/app/config` and `/app/data` directories to `PUID:PGID` (defaults to `99:100` = `nobody:users`), then drops privileges via `gosu`. Fixes root-owned appdata folders created by Community Apps on first install.
- **Permissive file creation** - Set `umask 0000` in entrypoint and added `os.fchmod(fd, 0o666)` to mute/ignore JSON writers so all created files (config.yaml, mute/ignore JSON) are `rw-rw-rw-` instead of owner-only

### Added
- `entrypoint.sh` - Privilege-drop entrypoint that sets directory ownership and runs as non-root user
- `PUID` and `PGID` environment variables (default `99`/`100`) for configurable file ownership
- `gosu` package in Docker image for secure privilege dropping

## [0.7.3] - 2026-02-06

### Security
- **Auth middleware on callback queries** - Authentication was only applied to message handlers, not inline button callbacks. Any user with a forwarded alert could invoke actions. Now enforced on all callback queries (P0-4)
- **Protected container bypass via callbacks** - NL confirm callback and alert restart button bypassed the protected container list. Added `is_protected()` checks (P0-2, P0-3)
- **Sanitized error messages** - Raw exception details from Docker SDK no longer leak to Telegram users (P1-6)
- **ReDoS prevention** - Added signal-based regex timeout for AI-generated ignore patterns (P1-14)
- **Docker socket security** - Documented root-equivalent access risk, added `docker-socket-proxy` recommendation (P1-19)

### Fixed
- **`pull_and_recreate()` redesigned with rollback** - Previously deleted the container before recreation with no recovery path and only extracted 5 config properties. Now preserves 30+ properties and rolls back on failure (P0-1)
- **Wrong method calls in manage dashboard** - `unmute()` → `unmute_array()` and `remove_mute("server")` → `unmute_server()` fixed, preventing partial unmutes and runtime crashes (P0-5, P0-8)
- **NL tool array status schema mismatch** - Was checking wrong field names (`status == "healthy"`, `used_bytes`), now matches actual GraphQL schema (`DISK_OK`, `capacity.kilobytes`) (P0-6)
- **CPU temperature always returned 0** - Changed from hardcoded `0` to `None` when unavailable, with graceful handling in display and alert code (P0-7)
- **Async Anthropic client** - All three Claude API callers switched from synchronous to async, no longer blocking the event loop for 2-30 seconds per call (P1-1)
- **Async Docker SDK calls** - Blocking Docker calls wrapped in `asyncio.to_thread()` across 4 files (P1-2)
- **Parallel Docker stats collection** - `get_all_stats()` now uses `asyncio.gather()` instead of sequential calls, reducing poll time from 20-40s to ~2s for 20 containers (P1-3)
- **Thread-unsafe asyncio.Queue** - Fixed with `call_soon_threadsafe()` in log watcher and docker events (P1-4)
- **Default config uses HTTPS** - Changed default Unraid connection from HTTP port 80 to HTTPS port 443 (P1-5)
- **Alert queuing before chat ID** - Alerts during startup are now queued and flushed when first user sends `/start` (P1-7)
- **Null safety for `from_user` and `callback.message`** - Added None guards preventing AttributeError in channel posts (P1-8, P1-9)
- **Unraid system monitor rate limiting** - No longer sends duplicate alerts every 30-second poll cycle (P1-10)
- **Cancellable log watcher threads** - Stream close mechanism prevents orphaned threads on container restarts (P1-11)
- **Async locking for mute/ignore managers** - Added `asyncio.Lock` to prevent race conditions (P1-12)
- **Unraid client HTTP timeout** - Set 10-second timeout, preventing 5-minute stalls on unresponsive server (P1-13)
- **Hardcoded IP removed** - Replaced `192.168.0.190` with `your-unraid-ip` placeholder in config template (P1-15)
- **Running containers filter** - `containers.list()` now filters by status instead of fetching all (P1-18)
- **Memory leak fixes** - TTL-based cleanup for rate_limiter, diagnostic pending dict, confirmation manager, ignore/manage selection states (P2-10 through P2-13)
- **Threading/task bugs** - Removed threading.Lock from async memory_monitor, fixed double task creation in system_monitor, added ghost container cleanup on reconnect (P2-14 through P2-16)
- **Telegram callback data overflow** - UTF-8 byte-length calculation for callback_data, colon-safe splitting, markdown escaping for container names (P2-17, P2-18, P2-26)
- **Log truncation** - Now accounts for header/footer length to stay within Telegram's 4096 char limit (P2-27)

### Changed
- **Dependencies fully declared** - Added all missing runtime deps (aiogram, pyyaml, pydantic, anthropic, psutil, aiohttp, python-dotenv) to pyproject.toml with pinned upper bounds (P1-16, P1-17, P2-19, P2-25)
- **Dockerfile base image** - Added digest pinning comment (P2-20)
- **Config template** - Added `panic` and `traceback` to default error_patterns (P2-22)
- **`unraid-api` version constraint** - Updated from `>=0.1.0,<1.0.0` to `>=1.0.0,<2.0.0` to match available releases

### Removed
- Dead code: unused imports (`asdict`, `Bot`), dead functions (`cancel`, `is_action_tool`, `is_read_only_tool`, `get_vms`, `get_ups_status`), unused variables, empty `__init__` re-exports (P3-1 through P3-9)
- Orphan UPS config fields with no UPS monitor (P3-12 through P3-14)
- Duplicate `format_uptime` and `extract_container_from_alert` implementations, consolidated into shared utils (P3-10, P3-11)

### Added
- 71 new tests covering ContainerController, DockerEventMonitor, AlertManagerProxy, control commands, NLProcessor, MemoryStore, LogWatcher, ConfirmationManager, AlertManager (P2-1 through P2-9)
- Comprehensive codebase audit report (`docs/audit-report-2026-02-06.md`)
- Shared `utils/formatting.py` module for consolidated utility functions

## [0.7.2] - 2026-02-01

### Fixed
- **Missing resource_monitoring in default config** - The auto-generated config.yaml was missing the resource_monitoring section, causing new deployments to use hardcoded defaults instead of configurable values.

### Added
- `.dockerignore` file to exclude config, tests, and dev files from Docker images
- Tests for default config generation (4 new tests verifying YAML validity and section loading)

### Security
- Added `config/config.yaml` to `.gitignore` to prevent accidental commit of user configurations

## [0.7.1] - 2026-02-01

### Fixed
- **High CPU usage from regex ignore patterns** - Regex patterns were being compiled on every log line check, causing 90%+ sustained CPU. Now pre-compiled once when pattern is created.
- Added logging to bare exception handlers in docker_events.py (previously silent failures)
- Added JSONDecodeError handling in Unraid GraphQL client
- Added debug logging for Docker timestamp parsing failures
- Removed unused `monitoring.health_check_interval` config option

### Changed
- Updated CLAUDE.md with accurate environment variables and architecture documentation
- Updated README.md storage section (removed non-existent database reference)

### Added
- Test coverage for alert_callbacks.py (30 tests) - restart, logs, diagnose, mute button handlers
- Test coverage for BaseMuteManager (25 tests) - JSON persistence, expiry logic, edge cases
- Total test count: 502 (up from 447)

## [0.7.0] - 2026-01-28

### Added
- `/manage` command - dashboard with quick access buttons for:
  - Container status overview
  - Resource usage summary
  - Manage runtime ignores (view and remove)
  - Manage active mutes (view and remove container, server, and array mutes)

## [0.6.0] - 2026-01-27

### Added
- Quick action buttons on all alerts (Restart, Logs, Diagnose, Mute)
- Memory pressure management with automatic container killing
- Smart ignore pattern generation using AI (Claude Haiku)
- Persistent storage for mutes and ignore patterns
- `/cancel-kill` command to abort pending memory pressure kills

### Changed
- Error alerts now show "Ignore Similar" button with AI-powered pattern extraction
- Crash alerts include Restart button for one-tap recovery
- All alerts include Mute buttons (1h and 24h options)

## [0.5.0] - 2026-01-26

### Added
- Unraid server monitoring via GraphQL API
- `/server` and `/server detailed` commands for system metrics
- `/array` and `/disks` commands for array/disk status
- Server temperature, memory, and UPS alerts
- Array health monitoring (disk temps, SMART status, parity)
- `/mute-server` and `/mute-array` commands
- Array mute manager for disk/parity alerts

## [0.4.0] - 2026-01-25

### Added
- `/mute` and `/unmute` commands for container alert control
- `/mutes` command to view all active mutes
- `/ignore` command to create ignore patterns from recent errors
- `/ignores` command to list all ignore patterns
- Recent errors buffer for ignore pattern selection
- Persistent mute storage in JSON files

## [0.3.0] - 2026-01-24

### Added
- Resource monitoring with CPU/memory threshold alerts
- `/resources` command for container resource stats
- Per-container threshold configuration
- Sustained threshold checking (alerts after duration exceeded)

### Changed
- Alerts now include resource context (memory/CPU usage)

## [0.2.0] - 2026-01-23

### Added
- AI-powered diagnostics with `/diagnose` command
- Log watching with configurable error patterns
- Log error alerts with rate limiting
- Container control commands (`/restart`, `/stop`, `/start`, `/pull`)
- Protected containers list to prevent accidental control
- Confirmation prompts for destructive actions

## [0.1.0] - 2026-01-22

### Added
- Initial release
- Docker container monitoring via socket
- Crash detection with exit code interpretation
- `/status` and `/logs` commands
- Telegram bot with user authentication
- Basic alert system for container events
