# 🤖 gsbot: the Telegram bot that runs the Pi

Downloads, alerts, VPN, streams, fixes and AI helpers, all from Telegram. Every command is also a
button in `/menu`. Each section below is a short summary: click **▸ Details** for the full text.

<table>
<tr>
<td width="50%"><img src="../../docs/images/bot-downloads.png" alt="/downloads in demo mode"></td>
<td width="50%"><img src="../../docs/images/bot-vpn.png" alt="/vpn in demo mode"></td>
</tr>
<tr><td colspan="2" align="center"><sub><code>/downloads</code> and <code>/vpn</code> in the <code>/demo</code> showcase, for showing the bot to people (made-up data, rendered from <code>tgsim.py</code>). The real menu has fewer buttons.</sub></td></tr>
</table>

## ⚡ Quick start

```bash
cd scripts/gsbot
python3 -m venv venv && venv/bin/pip install "python-telegram-bot[job-queue]"
cp .env.example .env && chmod 600 .env && nano .env    # TELEGRAM_BOT_TOKEN, TELEGRAM_ALLOWED_USER_ID
sudo bash install-service.sh                          # runs it as gsbot.service
```

Then send `/menu` to the bot. Try it without Telegram: `python3 tgsim.py /menu`.

## 🧭 Commands at a glance

The same groups as `/menu` (from `SECTIONS` in `menu.py`):

| Group | Commands |
|---|---|
| ⬇️ Get media | `/dl` search and download · `/ab` audiobook · `/magnet` · `/discover` · `/tonight` · `/plexwl` · `/downloads` · `/rename` · `/trackers` · `/freeleech` · `/hunt` · `/ratio` · `/trtest` |
| 📺 Watch | `/watchlist` · `/follow` · `/unfollow` · `/checknow` · `/stream` · `/tvsubs` · `/mediacheck` · `/watchsync` · `/librarysort` · `/brokenfiles` · `/clean` · `/avprofile` · `/avsetup` |
| 🛡 VPN & network | `/vpn` status, country, reconnect · `/dns` Pi-hole · `/speedtest` · `/speedtest device` · `/speedtest offsite` |
| 🍓 Pi health | `/status` · `/docker` (`/logs`) · `/diag` · `/fix` · `/top` · `/whatsnew` · `/updates` · `/schedule` · `/keys` · `/apilogs` · `/ghr` · `/uplink` · `/whatsapp` · `/features` · `/steps` · typed only: `/services` · `/mounts` · `/temps` |
| 🤖 Local AI & Hermes | `/ai` local AI · `/hermes` IT agent · `/pc` · `/exit` |
| 🟠 Claude & Codex | `/claude` · `/btw` · `/codex` · `/usage` |
| 🔔 Alerts & help | `/alerts` · `/snooze` · `/recent` · `/help` · `/demo` |

<details>
<summary><b>Files in this folder</b></summary>

This folder contains the Raspberry Pi Telegram bot:
- `gsbot2.py` (main bot)
- `menu.py` (`/menu`: every slash command as a button, typed-text prompts, ⭐ recent, bottom keyboard, Telegram's "/" list; section 0)
- `media_profile.py` (release parsing + 🎯 My system scoring, `/avprofile`)
- `fixer.py` (`/fix`: Hermes health check and error explanations, error capture, live log, self-test, update / restart / rollback)
- `rescue.py` (🛟 rescue mode: a small stand-in that answers `/fix` when the bot can't start)
- `deploynews.py` (`/whatsnew`: the "what's new" summary after each auto-update)
- `updates_view.py` (`/updates`: safe container updates: last run, what was updated or rolled back, log, images)
- `torrent2.py` (`/dl`, qBittorrent + Jackett integration)
- `magnet.py` (`/magnet`, or paste a magnet link: sends it straight to qBittorrent)
- `watchlist.py` (follow ongoing shows → auto-download new episodes)
- `downloads_view.py` (live Running / Past downloads views)
- `top_view.py` (`/top`: what is using the Pi right now, measured live over 2 s: a relaxed / busy / overloaded verdict, whole-Pi CPU, RAM, temperature, and apps (containers summed, Pi programs with plain names) by CPU and by memory. CPU % is a share of the whole Pi, not `ps`'s average since a process started)
- `claude_chat.py` (`/claude`, `/cl`: talk to Claude Code on the Pi, see section 8)
- `codex_chat.py` (`/codex`, `/co`: talk to OpenAI Codex on the Pi, see section 14)
- `ai_usage.py` (`/usage`: Claude + Codex usage and plan limits, section 14)
- `keys_view.py` + `keys_inventory.json` (`/keys`: every API key, token and SSH key, tracked without showing them; section 18)
- `keys_alert.py` (a daily message before a key or token expires, or when one stops working; section 18)
- `checkup.py` (🩺 a daily message, 09:07, with what the read-only check-up found that is new in the last 24 hours: problems, a container that restarted, a service that failed to start, log errors seen 20 times or more, one line per container. What was already in yesterday's message is only counted; nothing new means no message. When the uplink had an incident, the timeouts that are only its echo are folded into one line. No command: its button opens `/logs` → ⚠️ Errors everywhere. `CHECKUP=off`, `CHECKUP_HOUR`, `CHECKUP_MIN_COUNT`; state in `checkup_state.json`)
- `api_log.py` (`/apilogs`: every web API call the bot makes, per service, errors; section 18)
- `alerts_view.py` + `alert_log.py` (`/alerts`: every alert, what it watches, last fired, history; section 15)
- `autodiag.py` (`/diag`: auto-diagnose missing drives + stopped containers, section 9)
- `docker_api.py` (no command: reads the Pi's containers from the Docker socket, so container checks start no `docker` process; section 9)
- `statefile.py` (no command: the background checks save their small `*.json` state files only when something changed, so a quiet round writes nothing to the SD card; still a temp file swapped in, so a power cut never leaves a half-written one)
- `local_ai.py` (`/ai`: free local AI on a LAN PC with Claude fallback, section 10)
- `hermes.py` (`/hermes`: Hermes IT agent on the PC investigates the Pi, ✅/❌ before any fix, section 13)
- `hermes_quick.py` (no command: which Hermes asks are quick status checks, so qwen3 skips its thinking step on them; section 13)
- `ai_mode.py` (sticky `/ai` / `/hermes` chat: plain messages keep going to that AI until `/exit`, section 10)
- `speedtest.py` (`/speedtest`: internet speed straight and through the VPN, `/speedtest device`: speed between your phone/TV and the Pi; on demand only, section 19)
- `offsite_speed.py` (`/speedtest offsite`: a speedtest.net test on the offsite box with a result link that ends in a number; on demand only, section 19)
- `media_host.py` (no command: where the media containers and drives are. With `MEDIA_HOST` set the bot manages a second machine over SSH; main README → "Media on a second machine")
- `ghrunners.py` (`/ghr`: your self-hosted GitHub Actions runners, online or not, each one's last job, the failed step's log; section 22)
- `uplink.py` (`/uplink`: the Pi's way out: router, internet, DNS, tunnel, packet loss; incident reports, tunnel self-heal, outside heartbeat; section 25)
- `tunneltrace.py` (no command: when the tunnel's connections die, records where on the way data gets lost; section 25)
- `features.py` (`/features`: switch parts of the bot you don't use, like the offsite box, and the repo's CI settings on or off; section 23)
- `rootsteps.py` (`/steps`: root steps a merge needs on the Pi or the PC, run with one tap, `.env` lines to add; section 24)
- `pcpower.py` (`/pc`: PC and WSL status, start/restart/stop Hermes WSL, also when WSL is stuck; Hermes offline → ▶️ Wake button; switch OS, restart, shut down; a PC that is on but whose OS isn't set up yet (no SSH) is shown as on, with the set-up step; section 16)
- `ai_torrents.py` (🧠 AI pick on `/dl` results + download monitor, section 11)
- `hunt.py` (`/hunt`: popular PrivIndex freeleech to seed on the offsite box, most seeders first)
- `localindex.py` (no command: LocalIndex, searched from the home line and not through Jackett's VPN; login in `/trackers`, section 11) and `localindex_rules.py` (its seeding rules, shared with the offsite box sync)
- `localindex_api.py` (no command: answers Jellyfin's search about LocalIndex, on 127.0.0.1:8767 with a key; section 11)
- `ratio.py` (`/ratio`: private indexer ratio: the account's, read from PrivIndex / BookIndex with `PX_COOKIE` / `BKX_ID` and from LocalIndex with its `/trackers` login, and the offsite box qBittorrent's share)
- `discover.py` (`/discover`: genre → new, trending or acclaimed titles you don't have → 🤖 auto-download, section 11)
- `discover_more.py` (`/discover` extras: Plex history for 🎯 For you and the skips, Trakt titles for 🔥; no command, section 11)
- `trending.py` (🦄 in `/discover`: popular on the 8 big US streaming services, Sunday 10:00 report, section 11)
- `tonight.py` (`/tonight`: pick a vibe → highly rated, TMDb-checked picks → 🤖 auto-download, section 11)
- `av_interview.py` (`/avsetup`: the AI asks about your TV + sound gear, fills 🎯 My system)
- `streamguard.py` (`/stream`: who's watching Plex/Jellyfin, home or outside, upload used, alerts; slows qBittorrent and pauses Kometa/Bazarr while you watch, section 12)
- `offsite_view.py` (`/uploads`: what the offsite box sync is copying to the Pi right now: the total on top, then each file by name: progress bar, copied of real size, speed, time left; plus what waits on the offsite box and what it still downloads. 🔄 Refresh / 📡 Live 2 min. Read-only: finds the rclone/rsync copy in /proc, exact sizes from the offsite box's qBittorrent via `scripts/offsite/offsite.env`; "copied" counts bytes really written, since rclone pre-sizes big files)
- `scheduler.py` (`/schedule`: part-time containers run only in their time window, section 12b)
- `vpn.py` (`/vpn`: VPN status for downloads, change location, reconnect, leak guard, disconnect/reconnect alerts; see the main README)
- `freezewatch.py` (no command: restarts Sonarr, Radarr, Jackett, Jellyfin or Plex once when it runs but stops answering, and tells you; section 9c)
- `freezeguard.py` (no command: restarts the bot itself when it hangs, and repeats start-up jobs that failed; section 9c)
- `wa_report.py` (no command: prints the 📡 Status snapshot or the downloads in WhatsApp's formatting for the WhatsApp bot's `!pi` / `!downloads`. Read-only: `python wa_report.py status|downloads`)
- `whatsapp_watch.py` (`/whatsapp`: a message each time the WhatsApp bot restarts, with why; restarts it when it freezes or systemd gave up, at most 3 times in 6 h; section 9c)
- `dnsguard.py` (`/dns`: is Pi-hole answering, blocking and up to date; alerts when the container runs but DNS is broken, section 9b)
- `availability.py` (`/services` and 📡 Status: is every service up, checked now: containers, apps, PC, offsite box, internet)
- `availability_alerts.py` (a message when a service stops answering and when it's back; same checks, every 2 minutes)
- `vpn_follow.py` (📍 in `/vpn`, `/vpn follow on|off`: share your location in Telegram and the VPN moves to that country; loaded by `vpn.py`)
- `start.sh` (local launcher using `.env`)
- `install-service.sh` (installs `gsbot.service` so the bot starts even with drives missing, section 6)

</details>

## 0) The menu (`/menu`, `/start`)

Every command is a button. `/menu` opens seven sections; the keyboard under the text box has the everyday ones.

<details>
<summary><b>Details</b></summary>

Every command is a button, so you rarely need to type one:

- **Home:** ⭐ your last 4 commands (not the quick ones, they're always there), quick buttons (🔍 Download, 📥 Downloads, 🛡 VPN, 📡 Status, 🐳 Docker),
  and 7 sections: ⬇️ Get media · 📺 Watch · 🛡 VPN & network · 🍓 Pi health · 🤖 Local AI & Hermes ·
  🟠 Claude & Codex · 🔔 Alerts & help.
- **`/help`** lists the same sections, each folded: tap one to read its commands.
- **A button runs the real command,** exactly as if you typed it (same handler, same owner check).
- **Buttons marked ✍️ need text** (a movie name, a question, a country). The bot asks, and your next message is used.
  Typing another command, or ❌ Cancel, drops the question. It expires after 5 minutes.
- **The keyboard under the text box:** 🏠 Menu · 🔍 Download · 📥 Downloads · 📡 Status · 🛡 VPN · 🩺 Diagnose.
- **Telegram's "/" button** lists every command with a short description (set when the bot starts).
- **🐳 Docker** (on the home screen and in 🍓 Pi health, or `/docker`, `/logs`) lists every container, stopped first, on the Pi and the media PC. Tap one for its last 40 log lines (secrets blanked), the last hour, errors only, 200 lines as a file, a free local AI explanation, or a restart (asks first). **⚠️ Errors everywhere** runs `health_sweep.py` over the last 24 h.
- **🧰 More tools** (in 🍓 Pi health) holds the tools used now and then: top processes, what's new, container updates, schedule, keys, API logs, GitHub runners, 🌐 Uplink, 🎛 Features, 🔐 Root steps, folder sizes and the mount check. `/services`, `/mounts` and `/temps` have no button, since 📡 Status already shows them, but still work typed.
- **Is everything up?** 📡 Status counts every service the bot uses and lists any that is down. `/services` shows the whole list, checked right then: every container (Pi and media PC), Sonarr, Radarr, Jackett, qBittorrent, Plex, Jellyfin, Pi-hole (a real DNS lookup), Hermes, Hermes status, Ollama, the media PC over SSH, the offsite box (SSH greeting and its qBittorrent page) and Telegram, GitHub, TVmaze, PrivIndex, TMDb and Anthropic online. Each check only opens the address (no key or login is sent) and waits at most `AVAIL_TIMEOUT` seconds (default 4). Kometa and the containers in `CONTAINER_SCHEDULE` are left out, since they run on a schedule; add more names to `AVAILABILITY_SKIP` (comma-separated).
- **Down and back-up messages.** Every 2 minutes (`AVAIL_ALERT_INTERVAL`, 0 = off) the bot runs the same checks and messages you when something stops answering for 2 checks in a row (`AVAIL_ALERT_CONFIRM`), then again when it answers, with how long it was down. Everything that changed in one round comes as one message. Two switches in 🔔 `/alerts`, both on: **🚦 Service down / back** (Docker, the Pi's apps, the offsite box, the internet) and **🖥 PC down / back** (Hermes, Ollama, the media PC, which may sleep at night). Single stopped containers are left to 🩺 auto-diagnose, which already reports them with a cause; here only "Docker isn't answering" alerts, unless `AUTODIAG_INTERVAL=0`. If Telegram can't be reached, the messages wait and go out once it can. `AVAIL_ALERT_SKIP` leaves names out of the messages but keeps them in `/services`. A "not answering" message has one row of buttons per service still down (6 rows at most, the rest behind 🚦 All services): a container, or a Pi app whose container runs on the Pi, gets **📜 log** and **🔁 Restart** (the 🐳 `/docker` screens, opened as new messages; Restart asks first), anything else gets **🔄 Check again**, which runs the `/services` checks now and answers for that one service. Nothing restarts by itself here: a running app that stops answering is the freeze watch's job.

New command? Add one line to `SECTIONS` in `menu.py` and it shows up in the menu and the "/" list.

</details>

## 1) Install dependencies

Python 3 and a venv with `python-telegram-bot[job-queue]`.

<details>
<summary><b>Details</b></summary>

### System requirements
- Python 3.10+ (3.11 recommended)
- Access to Docker CLI on the host if you use `/services`, `/logs`, restarts
- Running Jackett + qBittorrent if you use torrent commands

### Python setup
```bash
cd /home/pi/gsbot
python3 -m venv venv
source venv/bin/activate
pip install --upgrade pip
pip install "python-telegram-bot[job-queue]"
```

> `job-queue` extra is important for alert polling jobs.

---

</details>

## 2) Telegram token (BotFather)

Create the bot with @BotFather and keep the token for `.env`.

<details>
<summary><b>Details</b></summary>

1. In Telegram, open **@BotFather**
2. Run `/newbot`
3. Choose bot name + username
4. Copy the token BotFather gives you (format like `123456:ABC...`)

Optional (recommended): get your Telegram numeric user id (for access control):
- Message **@userinfobot** (or similar) to get your ID.

---

</details>

## 3) Environment variables

Only `TELEGRAM_BOT_TOKEN` is required. Every other setting turns a feature on or tunes it.

<details>
<summary><b>Details</b></summary>

Create `.env` in this folder (`/home/pi/gsbot/.env`).

Start from the template: `cp .env.example .env && chmod 600 .env`. Where to get each key
(Telegram, Jackett, qBittorrent, Plex, Jellyfin, TMDb, Anthropic, GitHub) is in the main
README → [API keys: where each one goes](../../README.md#-api-keys-where-each-one-goes).
Put each value right after the `=` with nothing after it: the bot reads everything after `=`,
so a `# comment` on the same line becomes part of the value.

### Mandatory (minimum to start)

| Variable | Required for | Notes |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | Bot startup | **Hard required**. Bot exits if missing. |

### Mandatory for torrent features (`/dl`, `/trtest`, `/downloads`)

| Variable | Required for | Default |
|---|---|---|
| `JACKETT_API_KEY` | Jackett searches | none |
| `QBIT_USER` | qBittorrent login | none |
| `QBIT_PASS` | qBittorrent login | none |

No qBittorrent on the Pi? Leave both empty and fill in `scripts/offsite/offsite.env`: the bot then
downloads on the offsite box only (see "Offsite box only" under Downloads view).

These have defaults but should usually be set explicitly in real deployments:

| Variable | Default |
|---|---|
| `JACKETT_HOST` | `http://127.0.0.1:9117` |
| `QBIT_URL` | `http://127.0.0.1:8080` |

### Optional (recommended)

| Variable | Default | Purpose |
|---|---|---|
| `TELEGRAM_ALLOWED_USER_ID` | `0` | Restrict bot to one Telegram user (0 = allow any). When set, `owner_gate.py` drops every update from anyone else before any handler runs. |
| `GSBOT_DEBUG` | off | Verbose logs (`1/true/yes/on`). |
| `PLEX_CONTAINER` | `plex` | Container name for Plex checks/restart actions. |
| `PLEX_CHECK_INTERVAL` | `30` | Plex up/down check interval (seconds). |
| `PLEX_DOWN_GRACE` | `120` | Seconds Plex may be down before "🔴 Plex stopped" goes out. Back sooner in a new container (a deploy that changed Plex's settings, safe-update): one "♻️ Plex recreated" note under 🟢 Plex started. Back sooner in the same container (crash, restart): one "🔄 Plex restarted" alert under 🔴 Plex stopped. `0` = alert at the first check that sees it down. |
| `ALERT_CHECK_INTERVAL` | `60` | Mounts, read-only and disk-space checks (seconds). |
| `ALERTS_VIA_GRAFANA` | `auto` | `auto`: the read-only and disk-space checks, and Hermes's load/RAM/heat/disk watch, pause while Grafana sends those alerts (its Telegram values filled in the repo's `.env`, Grafana answering, media drives on the Pi; looked at every 5 min, 15 min without an answer hands them back). `on` = always Grafana, `off` = the bot always checks too (`grafana_alerts.py`). |
| `GRAFANA_URL` | `http://127.0.0.1:3000` | Where `grafana_alerts.py` asks Grafana's `/api/health`. |
| `DISK_EMERGENCY_REPEAT_HOURS` | `6` | The 🚨 disk EMERGENCY alert (98%+) is sent once, then again every this many hours while the disk stays that full (`0` = once only). |
| `VIDEO_CHECK_INTERVAL` | `300` | New-video scan of `VIDEO_PATHS` (seconds). It walks the whole library at low priority (`nice`, `ionice`), so it runs less often. `/brokenfiles` reads its list for new downloads. |
| `VIDEO_PATHS` | `/storage/movies,/storage/shows` | Paths scanned for new video alerts. |
| `TOP_FOLDERS_PATHS` | `/,/storage/movies,/storage/shows` | Top-folder status view. |

### Torrent tuning (optional)

| Variable | Default |
|---|---|
| `JACKETT_INDEXERS` | `1337x` |
| `JACKETT_FALLBACK_INDEXERS` | `yts,kickasstorrents.to,thepiratebay,TheRARBG` |
| `PX_INDEXER` | `privindex` — Jackett's id for PrivIndex (`/freeleech`) |
| `FREELEECH_CATEGORIES` | `2000,5000` — Torznab categories `/freeleech` lists (movies, TV) |
| `HUNT_LIMIT` | `10` — how many candidates `/hunt` shows |
| `HUNT_MAX_GB` | `30` — `/hunt` leaves out bigger torrents (`0` = no cap) |
| `HUNT_CATEGORIES` | `all,2000,5000` — one `/hunt` search each: `all` or a Torznab category |
| `HUNT_QUERY` | `tags:FREELEECH` — PrivIndex search `/hunt` sends (`off` = newest uploads) |
| `HUNT_CATEGORY` | `px-hunt` — offsite box category for `/hunt` grabs; keep it in `OFFSITE_SEED_ONLY` |
| `HUNT_FRESH_MIN` | `30` — a `/hunt` list older than this can't be grabbed from (freeleech may have ended) |
| `PX_COOKIE` | empty — your browser's PrivIndex `Cookie` header (`uid=…; pass=…`) for `/ratio`'s account ratio (PrivIndex has no API; copy a fresh one when `/ratio` says it ran out) |
| `PX_USERNAME` | empty — your PrivIndex username: `/ratio` reads your profile page |
| `PX_PROFILE_URL` | `https://www.privindex.example/profile/{user}/view` — the page `/ratio` reads |
| `BKX_ID` | empty — a BookIndex `bkx_id` made for the Pi's home IP (not the VPN's), for `/ratio` |
| `LOCALINDEX_COUNTRY` | `DE` — LocalIndex is only contacted while the Pi's own internet address is in this country, so never through a VPN (`off` = don't check) |
| `LOCALINDEX_ALLOW_DHT` | `off` — `on`: LocalIndex grabs also go to an offsite box qBittorrent with DHT on. Only when LocalIndex' staff said that's fine; its rules forbid DHT |
| `LOCALINDEX_API` | `127.0.0.1:8767` — where the bot answers Jellyfin's search about LocalIndex (`off` = don't; `0.0.0.0:8767` when Jellyfin runs on another machine at home) |
| `LOCALINDEX_API_KEY` | empty — the key for it; the bot makes one itself and keeps it in `localindex_api_state.json` |
| `RATIO_CACHE_MIN` | `15` — `/ratio` reads the trackers' sites at most this often (🔄 Refresh reads now) |
| `JACKETT_TIMEOUT` | `50` |
| `DL_MAX_RESULTS` | `8` |
| `DL_MAX_TOTAL_RESULTS` | `40` |
| `QBIT_CATEGORY` | `tg_bot` |
| `QBIT_TAG` | `tg-bot` — tag on every torrent the bot adds (🔎 Filter → 🤖 tg-bot finds them even in another category); empty = no tag |
| `QBIT_SAVE_PATH` | empty |
| `QBIT_MOVIES_PATH` | `/movies_downloads` |
| `QBIT_SHOWS_PATH` | `/shows_downloads` |
| `QBIT_PAUSED` | `false` |
| `QBIT_OFFSITE` | `off` — `on`: `/dl` and pasted magnets go to the offsite box's qBittorrent instead (login from `scripts/offsite/offsite.env`), category `sb-movies` / `sb-shows` / `sb-audiobooks` / `sb-other`; the offsite box sync copies them home. The bot still fetches the `.torrent` itself and uploads it, so private indexers (PrivIndex) work. ⬇️ Downloads lists the offsite box's torrents too, and can pause, resume and delete them |
| `DL_ASK_COPY` | `on` — with `QBIT_OFFSITE=on`, after 📥 in `/dl`, `/freeleech` or 🏹 Hunt the bot asks **📥 Copy to the Pi** or **🌱 Seed only**. `off`: no question (`/dl` copies, Hunt only seeds) |
| `DL_SEED_CATEGORY` | `seed` — offsite box category for 🌱 Seed only grabs from `/dl`; keep it in `OFFSITE_SEED_ONLY` (Hunt uses `HUNT_CATEGORY`) |
| `QBIT_TIMEOUT` | `20` |
| `QBIT_VERIFY_SECONDS` | `15` — after adding, wait up to this long for the torrent to appear in qBittorrent |
| `QBIT_EXTRA_TRACKERS` | public trackers (comma-separated) appended to magnets and pushed to torrents stuck on metadata; `none` disables |
| `DL_META_RESCUE_SECONDS` | `45` — on "fetching metadata" this long → add extra trackers + re-announce |
| `DL_META_STUCK_SECONDS` | `180` — still no metadata → flagged ⚠️ with a **remove & pick another** button |
| `DL_TRACK_INTERVAL` / `DL_TRACK_MAX_SECONDS` | `5` / `600` — live tracker refresh rate / how long it watches |
| `DL_MIN_SEEDERS` | `10` |
| `JACKETT_MAX_PARALLEL` | `12` — max concurrent Jackett requests (indexers are searched in parallel) |
| `DL_HEARTBEAT_SECONDS` | `3` — how often the `/dl` "Searching…" message refreshes |
| `DL_SEARCH_MAX_WAIT` | `JACKETT_TIMEOUT + 15` — hard cap on a `/dl` search before showing what was found |
| `TVMAZE_URL` | `https://api.tvmaze.com` — season lookup for shows (free, no key) |
| `TVMAZE_TIMEOUT` | `10` |

`/dl`, and the watch list's Hunt, never show a result a site filed as adult (Torznab categories 6000-6999).
Words in a title hide nothing.

### Downloads view (optional)

| Variable | Default | Purpose |
|---|---|---|
| `DOWNLOADS_LIVE_INTERVAL` | `5` | Seconds between live progress updates (min 3). |
| `DOWNLOADS_LIVE_MAX_MINUTES` | `15` | Auto-pause live updates after this long (tap ▶️ Go live to resume). |
| `DOWNLOADS_PAST_PAGE_SIZE` | `8` | Completed downloads per page in 📚 Past. |
| `DOWNLOADS_CATEGORY` | unset | Unset: Running and Past follow 🔀 Sources. Set: show only that qBit category (empty = every torrent) and hide 🔀 Sources. |
| `DOWNLOADS_SONARR_CATEGORIES` | `tv-sonarr,sonarr` | qBit categories counted as 📺 Sonarr (any category containing "sonarr" counts too). |
| `DOWNLOADS_RADARR_CATEGORIES` | `radarr` | qBit categories counted as 🎬 Radarr (any category containing "radarr" counts too). |
| `DOWNLOADS_BROWSE_PAGE_SIZE` | `8` | Torrents per page in 🔎 Filter and 🌱 Seeding. |

The ⬇️ Downloads screen has four tabs: **🟢 Running · 🌱 Seeding · 📚 Past · 🔎 Filter**.
Running and Past show the bot's, Sonarr's and Radarr's downloads together. **🔀 Sources** picks
which: tap a source to add or remove it, **1️⃣ Only** to see just that one, or add 👤 Other
(anything else in qBittorrent). **🔐 PrivIndex** adds PrivIndex torrents from any app (found by
their tracker), and the **🔐 PrivIndex only** button next to 🔀 Sources shows just those in one tap.
The choice is remembered per chat. 📂 Move never lists Sonarr or Radarr downloads, since those apps
place their own. Seeding and Filter show every torrent in qBittorrent (`downloads_filter.py`):

- **The offsite box is listed too** when `scripts/offsite/offsite.env` has its qBittorrent login
  (`DOWNLOADS_OFFSITE=off` hides it, except in offsite-only mode below). Its torrents are marked ☁️ offsite box, and their card's buttons
  (⚡ force start, ⏸ pause, ▶️ resume, 🔁 recheck, 📣 reannounce, 🗑 delete) act on the offsite box's
  qBittorrent. 🗑 Delete lists them too. Once the offsite box sync has copied one to the Pi, you choose where
  it goes: **☁️ Offsite box only** deletes the offsite box's torrent and files and the Pi's copy stays;
  **🗑 Offsite box + Pi** asks once more, then deletes the offsite box's torrent and files and, only after that
  worked, the copy the sync made on the Pi (the folder it copied into, straight inside one of the
  `OFFSITE_DEST` folders, and never one another torrent's copy shares). For a Sonarr/Radarr grab that
  copy is the one in `.offsite-tv-sonarr` / `.offsite-radarr`: the file Sonarr/Radarr imported into the
  library is theirs and stays (delete it in Sonarr/Radarr). With nothing on the Pi yet it's the usual
  **Delete + files** (offsite box only). The sync forgets a torrent removed from the offsite box on its next run,
  so grabbing it again copies it again. Deleting a PrivIndex or BookIndex
  torrent that is still seeding warns about hit-and-run first. 📂 Move and 🧹 Failed leave them out
  (the offsite box's category decides where the sync puts them). The bot refreshes the offsite box's list every `DOWNLOADS_OFFSITE_TTL`
  seconds (default 5), in the background and asking only for what changed, so the live view never waits on it. Every PrivIndex torrent carries a 🔐 PrivIndex badge.
  When the offsite box can't be reached, the list keeps what it last showed (marked "can't reach it"),
  and a torrent's details and files come from the copy the offsite box sync made on the Pi, shown as
  📂 On the Pi (the sync's record: `~/.local/state/offsite-sync/state.json`, or `OFFSITE_SYNC_STATE`).
  When the Pi's own qBittorrent is stopped (everything downloads on the offsite box), ⬇️ Downloads shows
  the offsite box alone with a ⏸ note instead of an error. To keep it stopped, set
  `CONTAINER_SCHEDULE` to `qbittorrent=manual` (section 12b): it stays off until you start it in `/schedule`.
- **Offsite box only.** Leave `QBIT_USER` and `QBIT_PASS` empty in the bot's `.env` while
  `scripts/offsite/offsite.env` has the offsite box's qBittorrent login, and the bot works with the offsite box
  alone and never mentions or calls a qBittorrent on the Pi:
  - `/dl`, pasted magnets, followed shows, 🧠 AI picks, `/freeleech` and 🏹 Hunt send to the offsite box
    (as with `QBIT_OFFSITE=on`, whatever it is set to). ⬇️ Downloads, 🏷 Filter & tags, 🔁 Replace slow,
    🗑 Delete and the WhatsApp report show and act on the offsite box's torrents, with no ⏸ note. If the
    offsite box can't be reached, the message says so about the offsite box.
  - The 📡 download monitor (section 11) watches the offsite box's downloads, and its buttons act there.
  - Gone, because they work through a qBittorrent next to the files: ⚡ Speed control and 📂 Move in
    ⬇️ Downloads, 🐢 slow mode in `/stream` (who is watching, the boost and the pausing stay),
    `/rename` and `/librarysort` (each says why in one line, and leaves the menu and `/help`).
  - Not checked, listed or restarted any more: the `qbittorrent` container (`QBIT_CONTAINER`) in
    `/services`, 📡 Status, `/vpn` and its guard (Jackett and FlareSolverr are still guarded),
    `/diag`'s stopped-container alert, `/mediacheck` and `/schedule` (a `qbittorrent=manual` entry still
    keeps it stopped, without a row). `/speedtest` runs its VPN test in Jackett's container, `/trtest`
    and `/fix`'s self-test check the offsite box's qBittorrent, and `/clean` joins split show folders
    without asking a qBittorrent on the Pi whether it seeds them.
  With `QBIT_USER` and `QBIT_PASS` set, everything works as before.

- **Chips** narrow the list: 📊 status (downloading, seeding, stalled, queued, paused, forced,
  completed, errored, each with a count), 🤖 source (**tg-bot** = the bot's category or its
  `QBIT_TAG`, or other), 🏷 any qBittorrent tag (or untagged), and ↕️ sort (newest, speed,
  progress, ratio, size, name). ♻️ Reset clears them. The filter is remembered per chat.
- **🌱 Seeding** shows ratio, total sent (not the upload speed: the list isn't live), peers and time
  seeding per torrent.
- **Tap a #** to open a torrent card: ⚡ Force start / 🚫 Stop forcing, ▶️ Resume / ⏸ Pause,
  🔁 Recheck, 📣 Reannounce, 🗑 Delete.
- **⚡ Force start** on Running opens the queued (else stalled) torrents; **⚡ Force all N**
  force-starts everything the filter shows, past qBittorrent's queue limits.
- **🔁 Replace slow** on Running lists the downloads slowest first (not moving, then longest
  ETA). Pick one: a normal `/dl` search opens for the same title / season / episode (site tags like
  `www.UIndex.org -` stripped), without that same torrent in the list; 🧠 AI pick works there too.
  Once you send a different release, the slow one is deleted with its partial files and you get a
  "🔁 Replaced" message. Offsite box downloads are listed too (☁️ offsite box): their partial files are
  deleted on the offsite box. If you send nothing, nothing changes. Built on `torrent2.ON_BATCH_SENT`
  (hooks that run after any results batch reaches qBittorrent).

### How `/dl` and `/downloads` behave

- **`/dl ted lasso`** → Movie/Show? → *Show* → the bot looks the show up on TVmaze and
  shows its aired seasons (🔴 = currently airing) plus **📦 Complete series** /
  **🔎 No season**. Picking `S03` searches `ted lasso S03` + `ted lasso Season 3` and lists
  **full-season packs first** (exact season → multi-season ranges → complete series). If no
  pack exists, it falls back to that season's single episodes. `/dl ted lasso s03` skips the
  season question.
- **Search card** — all sites are asked at once and the card updates every few seconds: how many of
  them answered, one line per site (⏳ waiting, ✅ torrents found, ➖ nothing, ⚠️ no answer) and the total. A
  torrent that is on two sites counts once in the total; the card says how many were repeats.
  Sites come from `JACKETT_INDEXERS` + `JACKETT_FALLBACK_INDEXERS`, plus the private ones set up in Jackett.
  **⚡ Show results now** stops waiting for slow indexers; **❌ Cancel search** aborts.
- **Picking results (multi-select)** — tap a result's **tracker name** to add it to your list
  (✅); tap it again to remove it. The selection survives paging, so a 3-movie franchise is
  three taps + **📥 Download N selected** — no re-searching. 🧹 Clear empties the list.
- **After 📥** the same message becomes a live tracker: each torrent is fetched by the bot as a
  `.torrent` (or magnet + extra trackers), uploaded, and confirmed in qBittorrent. A torrent stuck
  on *fetching metadata* gets extra trackers after 45 s and is flagged ⚠️ after 3 min with
  **🗑 remove & pick another**, which re-opens the same results (📤 marks what was already sent).
- **🧩 Plex or Jellyfin doesn't show new files — `/mediacheck`** (`/plexcheck`, its old name, still works). A Docker bind mount is a snapshot of
  what was mounted when the container started. If Plex, Jellyfin (or qBittorrent) started before the
  mergerfs pool was mounted, or mergerfs was remounted later, it keeps looking at an empty
  folder or a dead copy. Files are on disk, but the app never sees them, even after a refresh.
  - `/mediacheck` compares what the host sees at each pool with what each container sees
    (`stat` device id), checks the media user (`MEDIA_CHECK_UID`, default 1000) can read it,
    and flags pools mounted without `allow_other`. It checks Plex and Jellyfin together
    (`MEDIA_CHECK_CONTAINERS`, default Plex, Jellyfin and the Pi's qBittorrent); `/mediacheck jellyfin`
    or the 📺 Only … buttons look at one of them alone. One tap restarts the affected container
    (it re-attaches the current pool), then scans that app. 🔄 Scan libraries asks both Plex
    (`PLEX_TOKEN`) and Jellyfin (`JELLYFIN_API_KEY`).
  - A background check (`MEDIA_CHECK_INTERVAL`, 600 s) alerts you once when a container
    falls out of sync, naming the container, and again when it's fixed. A container that is
    stopped, or stops while it is being looked at, is "not running", never a storage alarm.
  - When a new download is announced, the bot asks Plex to scan that folder, because Plex's
    own change detection misses files on mergerfs. Needs `PLEX_TOKEN`; `PLEX_URL` defaults
    to `http://127.0.0.1:32400`.
  - **Permanent fix:** docker-compose now binds `/storage:/media:ro,rslave` for Plex and Jellyfin (paths inside
    the container are unchanged) and the qBittorrent pools with `:rslave`. Run
    `sudo bash pi/scripts/fix-plex-mergerfs.sh` once: it reports problems, and `--apply` makes
    Docker wait for the pools at boot and recreates both containers. `--recover` also moves
    downloads that were saved underneath a pool (invisible on the host) into it.
- **🗑 Delete + files removes everything.** qBittorrent only deletes the files that belong to
  the torrent. Anything else in its folder (.nfo/.srt added later, `.DS_Store`, empty Season
  folders) used to stay behind. The bot now removes what's left of the torrent's own folder.
  It never touches files another torrent still uses (e.g. two seasons renamed into one show
  folder) or the download root. If qBittorrent is set to move removed files to the trash, the
  bot tells you, since that space isn't freed until the trash is emptied.
- **✏️ Episode naming — `/rename`.** Show downloads get clean, correctly capitalized names
  with the real episode titles from TVmaze, e.g.
  `Ted.Lasso.S01.1080p.WEB-DL/ted.lasso.s01e01.1080p.mkv` →
  `Ted Lasso/Season 01/Ted Lasso - S01E01 - Pilot.mkv`.
  - **Options (buttons):** 🤖 auto-rename new show downloads (`RENAME_AUTO`, default on),
    📁 season folder `Season 01` / `Season 1` / `S01` / none, 🏷 `S01E01` / `s01e01` /
    `1x01`, 📝 episode titles on/off, 🗂 Show/Season folders or rename in place,
    🎬 movies on/off, 🧹 skip junk on/off.
  - **🎬 Movies** (auto, default on): a finished movie in the movies folder becomes
    `Title (Year)/Title (Year).mkv` with the official English title from TMDB (`TMDB_API_KEY`;
    without it the title is taken from the file name). Subtitles follow. Radarr's own downloads
    (`.radarr`) and multi-movie packs are left alone.
  - **🧹 Skip junk** (default on): as soon as a new torrent has its file list, `.txt` / `.nfo` /
    `.exe` / links / images / samples (e.g. "Torrent Downloaded From UIndex.org.txt", ad PNGs,
    `RARBG_DO_NOT_MIRROR.exe`) are set to "don't download". A torrent with no video, audio or book
    at all but an `.exe` / `.iso` / `.zip` gets a ⚠️ "probably fake" message.
  - **Clean names:** site tags (`www.UIndex.com -`, `UIndex.org`, `[uindex]`, `【…】`, `[EZTVx.to]`, `[TGx]`)
    and non-English letters (Chinese, Arabic, …) never make it into a new show or movie name.
    Downloads, the offsite box view and `/clean` also show names without those site tags
    (only the text shown changes; the files and torrents keep their names).
  - **Rename existing shows:** tap ✏️ #N for a preview, then ✅ Rename. If TVmaze picked
    the wrong show (e.g. The Office US vs UK), tap 📺 Not it? and the choice is remembered.
  - qBittorrent renames the files itself, so torrents keep seeding and nothing is copied.
    Subtitles follow their episode (language tag kept); samples, .nfo and images are left alone.
  - Auto-rename only touches torrents that finish after it is turned on, never your existing
    library. You get one message per show with ↩️ Undo.
  - If qBittorrent or a lookup fails halfway, the rest is tried again after 5 minutes, 15 minutes, 1 hour
    and 4 hours; files already renamed keep their names. After 5 failed tries it's left as it is, with one
    message to you.
  - Sonarr's and Radarr's grabs (categories `tv-sonarr`, `radarr`, …) are never auto-renamed:
    they import from where qBittorrent saved them, and a moved file makes them fail with
    "Unable to Import. Path matches client base download directory".
  - ↩️ Undo always restores the original names, even after renaming twice.
  - Renaming by hand doesn't trigger a new "Ready to watch" alert.
  - Unknown shows are title-cased from the file name ("law and order svu" → "Law and Order SVU").
  - Env: `RENAME_AUTO`, `RENAME_INTERVAL` (120 s), `RENAME_SKIP_CATEGORIES`, `RENAME_SETTINGS_FILE`, `RENAME_LOG_FILE`.
- **🔐 Private indexers — `/trackers`.** Log in to PrivIndex, BookIndex, or any
  other private indexer Jackett supports, straight from Telegram:
  - **PrivIndex:** username + password (+ Alt 2FA token if your account uses 2FA).
  - **BookIndex:** a `bkx_id` (bookindex.example → Preferences → Security → create a
    session for your Pi's IP, or ASN-locked if your IP changes).
  - **LocalIndex** (German movies and shows) is the one tracker that isn't in Jackett: it forbids browsing and
    torrenting through a VPN its staff didn't approve, and Jackett is behind one. The bot runs outside the VPN,
    so it asks LocalIndex itself (`localindex.py`): no second Jackett, and nothing running between searches.
    - **Login:** its login page has a captcha, so you paste your browser's cookie once. On the PC, with any
      VPN off: log in at localindex.example with "remember me" ticked → F12 → Network → reload with F5 → click the top
      line → Headers → Request Headers → copy the whole value right of `Cookie` → `/trackers` → 🔑 Log in to
      LocalIndex → paste. The bot tries it on the site, keeps it in `localindex_state.json` (git-ignored,
      owner-only) and deletes your message. When it runs out, search and `/ratio` say so.
    - **Never the VPN:** requests ignore proxy settings, go only to localindex.example, and only while the Pi's own
      address is in Germany (`LOCALINDEX_COUNTRY`). Otherwise the search card says why LocalIndex wasn't asked. A
      LocalIndex that is added to Jackett is left out of `/dl`, Sonarr and Radarr.
    - **Only your own searches ask it** (`/dl`, `/ab`, 🔁 Replace, and Jellyfin's search): one request each. The
      watchlist, Sonarr and Radarr don't.
    - **In Jellyfin's search** (`jellyfin/missing-titles/`) a German title that LocalIndex has gets a ⬇. The plugin asks
      the bot (`localindex_api.py`), which keeps each answer for 30 minutes, waits 2 seconds between two questions, skips the
      ones you typed past, and asks at most 60 an hour. Not logged in, login run out, staff not asked yet or DHT on: no ⬇
      from LocalIndex, and search works as without it. Turn it off with `LOCALINDEX_API=off`.
    - **Downloads are off until you press ✅ Staff said yes.** The offsite box is in another country, and LocalIndex
      wants to be asked before an account is used from one. After that, grabs go to the offsite box in LocalIndex' own
      categories (`li-movies`, `li-shows`, `li-audiobooks`, `li-other`, `li-seed`), never to the qBittorrent at
      home, which is behind the VPN. 📥 shows first how long it seeds and what it does to your ratio.
    - **🧪 Test LocalIndex** also shows the offsite box qBittorrent's version, DHT and PeX. Grabs are refused while DHT is on.
  - **➕ Other private indexer:** type its name (typos get suggestions), then its login fields.
  - The login is handed to Jackett's admin API. Jackett checks it with the site immediately,
    and keeps it; the bot never writes it to disk. Each message you type is deleted as soon
    as it's read and is redacted from the `/fix` log. Only `TELEGRAM_ALLOWED_USER_ID` can
    use it. The panel shows ✅/⚠️ per tracker with 🧪 Test, 🔑 Re-login and 🚪 Log out.
  - Logged-in private indexers are searched by `/dl` and the watchlist automatically
    (`DL_PRIVATE_INDEXERS=off` to stop). Each result from one starts with its name, e.g.
    **🔐 PrivIndex**, the result list counts them ("🔐 3 from PrivIndex"), and the
    sending/tracking message and watchlist grabs name it too. A tracker added in Jackett's own
    UI (as for Sonarr/Radarr) counts the same; the bot notices it within 10 minutes. Private torrents never
    get the extra public trackers added (that would break private-indexer rules).
  - Public trackers show in the same list. When it mixes PrivIndex with others, **🔐 PrivIndex
    only (n)** shows just PrivIndex's results (**🇩🇪 LocalIndex only** works the same), and **🌐 All trackers** brings the rest back. The list
    counts both ("🔐 3 from PrivIndex · 🌐 5 public"). With `QBIT_OFFSITE=on` a public grab stops
    seeding once done and is deleted from the offsite box once its copy is on the Pi (the offsite box sync).
  - **Copy to the Pi, or seed only?** With `QBIT_OFFSITE=on`, tapping 📥 asks one more question:
    **📥 Copy to the Pi** (the usual: the offsite box downloads and seeds it, and the sync copies it home)
    or **🌱 Seed only** (it stays on the offsite box to seed, category `seed`, never copied to the Pi). In
    🏹 Hunt, 🌱 Seed only is the first button. Seed-only grabs, public ones too, keep seeding and leave
    the offsite box by the PrivIndex clean-up rules minus the Pi copy (`OFFSITE_DELETE_DRY_RUN` still
    applies). Automatic grabs (followed shows, Sonarr/Radarr) don't ask: they copy. 🧠 AI pick's
    auto-send (also from `/discover` and `/tonight`) asks the same question first, on the results message.
    `DL_ASK_COPY=off` turns the question off.
    The question also says where the copy goes and why (**📂 Goes to: 📺 Shows**, "season or episode in
    the name"). **🔄 Wrong, it's a 🎬 Movie** switches it on the spot, before anything is sent; with several
    picks for different folders, each line shows its own.
  - If Jackett has an admin password, set `JACKETT_ADMIN_PASSWORD` in the bot's env.
- **🆓 PrivIndex freeleech — `/freeleech` (or `/fl`, or 🆓 PX freeleech in ⬇️ Get media).**
  Freeleech downloads don't count against your PrivIndex ratio (uploads still do, so seed them).
  - `/freeleech` lists the freeleech torrents among PrivIndex's newest movie and TV uploads;
    `/freeleech <name>` searches PrivIndex for a title and keeps only the freeleech ones.
  - It's the normal results list: tap a name to pick it, then 📥. Shows go to the shows folder and
    movies to the movies folder (from PrivIndex's category, else the title), and with
    `QBIT_OFFSITE=on` they go to the offsite box like any other PrivIndex grab.
  - In `/dl`, every freeleech PrivIndex result carries **🆓** (and ⬆️ 2x when it has the upload
    bonus), the list counts them, and **🆓 Freeleech only (n)** shows just those.
  - How it knows: Jackett gives each PrivIndex result a download factor (0 = freeleech), read from
    PrivIndex itself. Public trackers are never marked, since Jackett marks many of them 0 too.
  - Env: `PX_INDEXER` (Jackett's id, default `privindex`), `FREELEECH_CATEGORIES` (Torznab
    categories for the list, default `2000,5000` = movies, TV).
- **🏹 Freeleech hunt — `/hunt` (or 🏹 Freeleech hunt in ⬇️ Get media).** Free upload for your
  PrivIndex ratio: popular freeleech torrents to seed on the offsite box.
  - Searches PrivIndex for its freeleech tag (`HUNT_QUERY`, default `tags:FREELEECH`), once per
    entry of `HUNT_CATEGORIES` (default `all,2000,5000`: every category, then movies and TV on their
    own). Jackett gets one page of PrivIndex's newest per search, so plain newest uploads were
    mostly minutes old with a few seeders; the tag search reaches older, well-seeded freeleech. If it
    finds no freeleech (the tag isn't taken), Hunt falls back to the newest uploads.
  - Keeps the freeleech ones (same test as `/freeleech`), leaves out anything over `HUNT_MAX_GB` or
    bigger than the offsite box's free room (from the offsite box sync's last disk check, used only if under 3 hours old), and lists the best
    `HUNT_LIMIT` with the most seeders first, then leechers (who you upload to).
  - The normal results list: tap a name, then 📥. Nothing is grabbed by itself.
  - After 📥 the bot asks **🌱 Seed only** (first button) or **📥 Copy to the Pi**. Seed only goes to
    the offsite box in category `px-hunt`. The offsite box sync treats it as seed-only (`OFFSITE_SEED_ONLY`):
    never copied to the Pi, deleted by the PrivIndex clean-up rules once its hit-and-run is done and
    it's old enough or the offsite box is full (`OFFSITE_DELETE_DRY_RUN` still applies). Copy to the Pi
    sends it like any `/dl` grab. The question shows its folder (movies or shows), and 🔄 switches it.
    `DL_ASK_COPY=off`: no question, every Hunt grab only seeds.
  - Freeleech can end at any time, and then the rest of a download counts. So the list is checked
    live, a list older than `HUNT_FRESH_MIN` minutes can't be grabbed from, and the size cap keeps
    downloads short.
  - Needs `QBIT_OFFSITE=on`: the Pi can't seed from home.
  - With `PX_COOKIE` set, its notes also show your PrivIndex account ratio (from `/ratio`).
- **📊 Tracker ratio — `/ratio` (or 📊 Tracker ratio in ⬇️ Get media).** Per private indexer
  (PrivIndex, BookIndex, LocalIndex), two lines:
  - **🔐 Account**: the ratio the tracker counts, read from its own site. PrivIndex has no API, so
    the bot reads your profile page with your browser's cookie: log in at privindex.example, open
    DevTools → Network, click any request to privindex.example, copy its whole `Cookie` request header
    (`uid=…; pass=…`) into `PX_COOKIE`, and your username into `PX_USERNAME`. The cookie runs out
    now and then; `/ratio` says so, and you copy a fresh one. BookIndex: `BKX_ID`, a `bkx_id`
    made for the Pi's home IP (Preferences → Security). The bot runs outside the VPN, so one made for
    the VPN's IP (what Jackett uses) won't work here. LocalIndex: the login from `/trackers`, with the ratio
    the site asks of you next to yours. Without these, the line says what to add.
  - **☁️ Offsite box**: what the offsite box's qBittorrent uploaded and downloaded for that tracker's torrents
    still on it, with freeleech downloads left out the way the tracker leaves them out. qBittorrent
    doesn't know freeleech, so it's what was true when each torrent was grabbed: the bot's own grabs
    (`/dl`, `/freeleech`, 🏹 Hunt) get a qBittorrent tag from Jackett's download factor
    (`freeleech`, `halfleech` or `not-freeleech`); Sonarr's and Radarr's grabs are looked up in their
    history (the Freeleech / Halfleech indexer flag) by infohash; the `px-hunt` category is freeleech.
    A torrent with none of these (grabbed before the tags, or by hand in qBittorrent) is counted in
    full, and the line says how many. Only this client's share, so it's never shown as the account
    ratio.
  - Account numbers are read at most every `RATIO_CACHE_MIN` (15) minutes; 🔄 Refresh reads them now.
    Read-only on the trackers; the cookie and `bkx_id` are added to `/fix`'s log redaction. When
    BookIndex hands back a new `bkx_id`, the bot keeps it in `ratio_state.json` (git-ignored, owner-only)
    and uses it until you put a different `BKX_ID` in `.env`.
- **🎧 Audiobooks — `/ab <title or author>`.** Searches Jackett's audiobook category
  (`AB_CATEGORIES`, default `3030`) on every indexer, including BookIndex when logged in.
  Minimum seeders `AB_MIN_SEEDERS` (default 1). Saved to `QBIT_AUDIOBOOKS_PATH`
  (default `/downloads/audiobooks`; that is inside the qBittorrent container, which maps
  `/downloads` to `/mnt/HDD/downloads`).
- **🧲 Magnet links — `/magnet <link>`, or just paste one.** Any message with a
  `magnet:?xt=urn:btih:…` link (one or several) gets buttons: 🎬 Movie / 📺 Show / 🎧 Audiobook /
  📁 Default folder. The tap sends it to qBittorrent (same folders as `/dl`: `QBIT_MOVIES_PATH`,
  `QBIT_SHOWS_PATH`, `QBIT_AUDIOBOOKS_PATH`, `QBIT_SAVE_PATH`; category `QBIT_CATEGORY`) and the
  message shows what qBittorrent reports, or ♻️ if it's already there. A bare magnet gets the
  extra public trackers; a magnet with its own trackers is sent unchanged (it may be private).
  Up to 20 links per message; BitTorrent v2-only links (no `btih` hash) are skipped with a note.
  A pasted magnet wins over an open menu prompt or AI chat. Owner-only when
  `TELEGRAM_ALLOWED_USER_ID` is set.
- **No movie/show question.** The bot decides itself: `SxxEyy` / "season N" in the search →
  show; otherwise TVmaze is checked for a TV show with exactly that name (accents ignored, e.g.
  "shogun" = Shōgun). A running show wins if it's reasonably known (`DL_SHOW_WEIGHT_MIN`, 60);
  an **ended** show must be very well known (`DL_SHOW_WEIGHT_MIN_ENDED`, 90), so "barbie",
  "the batman", "titanic", "oppenheimer" are movies while "fargo", "the office", "dexter" are
  shows. A year that doesn't fit the show's air years means movie ("fargo 1996").
  The guess and its reason are shown, with a button to fix it:
  - season picker: **🔄 Wrong — it's a 🎬 movie**
  - results: **🔄 Wrong type — it's a 📺 Show / 🎬 Movie** (later picks go to the other folder)
  - after sending: **📂 Wrong folder — move to …** moves what was already sent, files included. A
    download on the offsite box gets the other category, so its copy lands in the right folder; one that's
    already copied to the Pi can't be moved this way, and the bot says so
  - a torrent named like a season or episode (`S01`, `S01E02`, `Season 1`) goes to Shows even when the
    search was taken for a movie, unless you chose movie yourself ("arcane" = *Arcane: League of Legends*)
  - `/downloads` → **📂 Move**: move any torrent between the Movies and Shows folders
    (⚠️ marks ones whose name looks like the other type).
- **No quality question.** `/dl` searches every quality; the results have three buttons:
  - **🎞 Quality** — show only 4K / 1080p / 720p / SD / unknown (pick several, or All).
  - **🔊 Audio** — show only Atmos / lossless (TrueHD, DTS-HD) / DD+ / Dolby Digital / DTS / AAC.
    Each button shows how many results match.
  - **↕️ Sort** — Default · 🌱 Seeders · 🎯 **My system** · 💾 Smallest · 💾 Largest
    (`DL_DEFAULT_SORT` sets the default). Shows keep their episode order; the sort applies inside
    each episode.
  Every result shows what it is, read from the release name:
  `📺 4K HDR HEVC WEB-DL · 🔊 DD+ 5.1 Atmos`.
- **🎯 My system** scores each release for your TV + sound system and shows why
  (`🎯 88 ✅ great fit` / `🎯 12 ⚠️ Dolby-Vision-only (wrong colours without DV)`). Edit it with
  **/avprofile** (or 🛠 in the sort menu); saved to `AV_PROFILE_FILE` (`av_profile.json`).
  Default = **Samsung 3.1 soundbar on HDMI ARC + 4K HDR10/HDR10+ TV, no Dolby Vision**:
  DD+ / Dolby Digital / DTS 5.1 rank highest (fill the centre channel), TrueHD / DTS-HD are marked
  "needs eARC", Atmos isn't a bonus, Dolby-Vision-only releases are pushed down, CAMs sink.
  Editable: TV max resolution, HDR10 / HDR10+ / Dolby Vision, HEVC / AV1, sound presets
  (3.1 soundbar · 5.1.2 Atmos receiver · TV speakers) or each format + channels, and size limits
  per movie / per episode.
- Download-all and follow use your TV's max resolution from this profile as their quality.
- **Show results in episode order** — for a show, results are grouped: season pack(s) first,
  then **S01E01, S01E02, …**, and inside each episode the best-seeded release first
  (`DL_RESULTS_PER_EPISODE`, default 3 releases per episode). Picking a season lists its packs
  *and* its single episodes this way.
- **🟢 Running** in `/downloads` shows only torrents that are still downloading, oldest
  first, so the newest one is at the bottom (each shows its 📅 added time). Failed ones are
  hidden there and counted under 🧹 Failed.
- **🗑 Delete** in `/downloads` (Running and Past) lists every download (downloading first,
  then completed). Pick one, then choose **➖ Remove only** (files stay on disk) or
  **🗑 Delete + files**.
- **🧹 Failed** in `/downloads` (shown when something failed) lists torrents that are in a
  qBittorrent error / missing-files state, have no metadata after
  `DOWNLOADS_FAILED_META_MINUTES` (10), or have no seeders and received nothing for
  `DOWNLOADS_FAILED_STALL_HOURS` (6). **🗑 Delete** (one or all, with a confirmation) removes them
  from qBittorrent **and deletes any partly downloaded files from disk**. Each one is re-checked
  just before deleting, so a torrent that started working again is kept.
- **Selected list** — while picking, every selected torrent is listed under 🧺 with its
  episode tag (`S03E05`, `S03 pack`), sorted by episode, so you can see exactly what you chose.
- **📄 Episodes %** in `/downloads` shows per-file progress inside each torrent (e.g. a
  season pack: ✅ S02E09 100% · ⬇️ S02E08 57% · ▫️ S02E12 0%).
- **`/downloads`** (or ⬇️ Downloads in the menu) opens **🟢 Running** by default, which
  updates itself live while something is downloading (progress bar, speed, ETA, peers) and
  announces finished torrents. **📚 Past** lists completed downloads (newest first, paginated).

### Followed shows / watchlist (optional)

| Variable | Default | Purpose |
|---|---|---|
| `WATCH_POLL_MINUTES` | `30` | How often followed shows are checked (min 5). |
| `WATCH_GRACE_MINUTES` | `30` | Wait this long after an episode airs before searching. |
| `WATCH_MIN_SEEDERS` | `3` | Lower than `/dl` — brand-new episodes have few seeders. |
| `WATCH_EARLY_HOURS` | `24` | A release uploaded more than this many hours before the episode aired is left out: it is a fake. |
| `WATCH_MAX_TRIES` | `96` | Give up on an episode after this many failed checks (~2 days). |
| `WATCH_MAX_PER_POLL` | `3` | Max episodes grabbed per show per check. |
| `WATCHLIST_DEFAULT_QUALITY` | `1080p` | Default quality for `/follow`. |
| `WATCH_PREFER_PUBLIC` | `on` | Among releases of the show's quality, public trackers first; PrivIndex only when no public one is found. `off`: best-seeded. |
| `WATCH_PREFER_FREELEECH` | `on` | When the pick is a normal PrivIndex release, a freeleech one of the same quality goes first (doesn't count against your ratio). `off`: as before. |
| `WATCHLIST_FILE` | `watch_list.json` | Followed shows + progress (old list files are migrated). |
| `EPISODEFEED_RSS_URL` | empty | *Optional extra source.* Items matching a followed show are grabbed too, only in that show's own quality (any quality for "any"). |
| `WATCHLIST_SEEN_FILE` | `watch_list_seen.json` | RSS de-dup history. |

**How following works:** TVmaze (free, no key) says which episodes have aired; the bot
searches Jackett for `<show> SxxEyy` in the show's quality and sends the best match to
qBittorrent's shows path, then messages you. Commands: `/follow <show> [quality]`,
`/watchlist` (manage: check now, pause, quality, unfollow), `/unfollow <show>`, `/checknow`.
**Asked before downloading.** When you tick episodes of a show (in `/dl` or `/discover`) and tap
📥 Download, the bot asks once per show before anything is queued:

- **Still running:** **🔔 Follow** = your picks, the rest of the current season that has aired, then each
  new episode as it airs; **🚫 Don't follow** = just your picks.
- **Ended:** **📺 All of Season N** (the season you picked from), **📦 The whole show**, or **✋ Just these**.
  Never follows.

What you picked is never downloaded twice (a picked season pack counts as all its episodes, and a season
you picked from is fetched episode by episode, not as a pack). It isn't asked for a show you follow, declined
or already answered: your picks just download. The question and its picks are kept in `WATCHLIST_FILE`,
so a bot restart before the tap loses nothing; a second tap queues nothing. If TVmaze doesn't answer, the
picks download as before, without a question. `/follow` and movies are unchanged.

After a `/dl` of a show that is **still airing** without that question (e.g. TVmaze was down), the bot
offers **🔔 Follow** (new episodes, or also the already-aired episodes of the current season);
**🙅 No thanks** is remembered.

**📦🔔 Download everything + follow (one tap).** Shown on the `/dl` season picker and on every
follow card. Finished seasons are fetched as **one season pack each** (no picking 10 episodes by
hand); the season that's still airing gets its aired episodes, and the show is followed so new
episodes arrive automatically. Seasons with no pack fall back to single episodes; anything
that can't be found right now is handed to the follower, which keeps retrying only the gaps.
`CATCHUP_EP_FALLBACK_MAX` (default `30`) caps episodes fetched one by one per season.

### New-video alerts (🎬 in /alerts)

"📺 Ready to watch" goes out as soon as **Plex or Jellyfin lists the file** (it plays there then),
usually within a minute of the import (`ready_watch.py`):

1. Every `READY_ARR_POLL_SECONDS` (default `60`) the bot reads Sonarr's and Radarr's history; each new
   import names the file it just put in the library (no webhook to set up). A history that can't be read
   is read again the next round, so no import is missed (up to 250 at once; the folder scan finds the rest).
2. Plex scans just that folder and Jellyfin is told about the path, right away.
3. Every `READY_POLL_SECONDS` (`20`) the bot checks Plex's and Jellyfin's newest items. The first one
   that lists the file sends the message, with ✅ per server that has it, ⏳ for one still adding it,
   and how long it took after the import. Not listed after `READY_RESCAN_SECONDS` (`120`): one more
   scan. A scan the server didn't take (starting up, unreachable) is repeated up to 3 times, that far
   apart. A server that still doesn't list it after `READY_MAX_WAIT_SECONDS` (`900`) gets one short
   ⚠️ warning; listed nowhere by then, the message goes out with ⚠️ next to each server.
4. Episodes of one show imported within `READY_GROUP_SECONDS` (`45`) are one message.

Servers checked: `READY_SERVERS=auto` (every one with a key: `PLEX_TOKEN`, `JELLYFIN_API_KEY`).
`READY_WATCH=off` brings back the old behaviour below without the Plex/Jellyfin check.

Videos that reach the library without Sonarr/Radarr (qBittorrent, by hand) still come from the
folder scan below, then go through the same scan-and-check before they're announced.

New files are grouped **per show (or movie) folder** and announced **once**, as
"📺 Ready to watch: <show> — 10 episodes: S03E01…S03E10", after nothing new has appeared there
for `VIDEO_GROUP_QUIET_SECONDS` (default `600`) **and** no torrent with that show's name is still
downloading. Queue file: `VIDEO_PENDING_FILE` (`video_pending.json`).
Files the offsite box sync is still copying (`offsite-incoming`, `.rsync-partial`) are skipped: the
show is announced once the whole copy has moved into the library, with its final path and size.
A file that drops out of a folder listing (a drive not answering) and comes back with the same path and time isn't announced again. That is remembered for 30 days in `video_gone_snapshot.json`; a new or replaced file still is.

### 📰 `/whatsnew` — what each auto-update brought

After `scripts/pi-deploy.sh` updates the Pi, the bot posts one summary instead of a bare commit
list: 🚀 old → new commit, which parts changed (🤖 bot, 🐳 containers, 🛠 Hermes setup, …), **What's
new** (each merged PR with a link), **In plain words** (2-4 lines from the local AI; skipped when the
PC is off, never a paid call), what was applied (bot restarted, containers updated) and a button to
the full diff on GitHub. `/whatsnew` (or /fix → 📰) shows it again. Switch it off in `/alerts`
(🚀 Deploy summary) or with `DEPLOY_NEWS=off`. If the bot isn't running, the deploy script sends
its short message as before.

### 🛟 `/updates` — safe container updates

What `scripts/safe-update.sh` did (main README → "Safe container updates"): the last run (when,
result, what was updated, what failed and why) and the latest changes, newest first, each with
old → new image. 📜 **Log** shows the end of `updates.log` (when, which container, old → new, result),
📦 **Images** the image each container runs now and the one before it. Read-only: it never runs an update.

Alerts: the script sends its own Telegram message when a container is rolled back, is still broken
after the rollback, can't be downloaded, or everything passed, so you get it even while the bot is
down. The bot copies those events into `/alerts` → 📜 History (🛟 Updates). State folder:
`SAFE_UPDATE_STATE_DIR` (default `/opt/logs/safe-update`).

### 🛠 `/fix` — catch and fix bugs from Telegram

Needs `TELEGRAM_ALLOWED_USER_ID` (owner only).

- Every unhandled error (including background jobs: /dl search, send + tracker, download-all,
  followed-shows poll) is recorded with its traceback. You get **one** "🐞 Bug caught" message per
  distinct bug (`FIX_ALERT_COOLDOWN`, default 600 s), with 🔍 Details / 🚑 Ask Hermes / 📝 Report it.
- `/fix` opens a menu. The top shows the build, when the Pi last auto-updated and whether Hermes
  is online. Buttons:
  - **🩺 Hermes: check the Pi**: a read-only health check (temperature, throttling, RAM, disks,
    containers) with real numbers.
  - **🚑 Hermes: explain error**: Hermes reads the latest error's traceback and the log before it
    and says what caused it (file and line) and what would fix it. Also on every error's details.
  - 🐞 Errors · 📜 Live log (last lines, secrets redacted) · ✅ Self-test (qBittorrent, Jackett,
    TVmaze, disk, all files compile).
  - **📰 What's new**: the last deploy summary (same as `/whatsnew`).
  - ⬆️ Update · 🔄 Restart · ⏪ Rollback · 🔁 Retry the deploy (only when main's newest commit isn't fully applied) (🧪 Test branch only when `GSBOT_TEST_BRANCH` is set).
- `/fix <what broke>` saves a bug report (recent errors + log) to `bug_reports/`, and opens a
  GitHub issue when `GITHUB_TOKEN` is set (`GSBOT_GITHUB_REPO`, default `your-github-user/homelab-as-code`).
- **⬆️ Update** works when the bot runs from a git clone of this repo (or `GSBOT_REPO_DIR` points
  to one): it shows the new commits, backs up the current files, pulls `GSBOT_UPDATE_BRANCH`
  (`main`), **compiles every file first** (new code that doesn't compile is reverted and nothing
  changes), then restarts. With auto-update on, merges deploy by themselves and you rarely need it.
  **🧪 Test branch** does the same for `GSBOT_TEST_BRANCH` (off unless set), so you can try a fix
  from an open PR before merging it.
  **⏪ Rollback** goes back one update: to the commit the Pi ran before its latest update, whether a
  merge's automatic deploy or ⬆️ Update brought it. The confirm screen shows the commit it is on, the
  commit it goes back to and how many commits that is. Only the code changes and the bot restarts;
  containers stay as they are. Automatic updates then wait for the next merge, and ⬆️ Update brings the
  newest code back. A second ⏪ goes one update further back.
  **🔁 Retry the deploy** shows up only when main's newest commit isn't fully applied: it was rolled
  back (by the health check or ⏪), or its deploy was cut off. After a confirm it runs
  `scripts/pi-deploy.sh` again: code, containers and restarts, with the health check on. It runs outside
  the bot (`systemd-run --user`, unit `pi-deploy-retry`), so restarting the bot doesn't stop it.
  ⬆️ Update after a rollback brings only the code, so the button stays until the whole update is in.
- Restart re-executes the bot process itself (works with systemd, tmux or start.sh), and the bot
  messages you "✅ Bot is back" with the build it's running.
- **🛟 Rescue mode** (`rescue.py`): when the bot crashes while it starts (a module that doesn't load,
  a bad setting, an error before it polls Telegram), a small stand-in takes its place, so Telegram still
  works. It messages you once per error ("🛟 Rescue mode: the bot couldn't start", what failed and where);
  `/fix` or any message shows 📜 Log · 🔁 Restart · ⏪ Rollback (the same one update back as above).
  Every `RESCUE_RETRY_MINUTES` (default 15, 0 = never) it tries the real bot again by itself, and you
  get "✅ Bot is back" once it starts. Only a crash in the first `RESCUE_WINDOW` seconds (default 300)
  of a run comes here; later crashes are restarted by systemd as before. A deploy that ends in rescue
  mode counts as broken, and the deploy's health check rolls it back (`scripts/deploy_health.py` reads
  `rescue_state.json`). A syntax error in `gsbot2.py` itself can't be caught (Python reads the whole file
  first): CI's compile check and that rollback cover it. `RESCUE=off` switches it off.

### State/metadata files (optional)

`RECENT_ALERTS_FILE`, `SNOOZE_FILE`, `SUBSCRIBERS_FILE`, `ALERT_STATE_FILE`, `MOUNT_SNAPSHOT_FILE`, `VIDEO_SNAPSHOT_FILE`

---

</details>

## 4) Example `.env`

A filled-in `.env` to copy from.

<details>
<summary><b>Details</b></summary>

```env
# Required
TELEGRAM_BOT_TOKEN=123456789:REPLACE_ME

# Strongly recommended security
TELEGRAM_ALLOWED_USER_ID=123456789

# Torrent stack
JACKETT_HOST=http://127.0.0.1:9117
JACKETT_API_KEY=REPLACE_ME
QBIT_URL=http://127.0.0.1:8080
QBIT_USER=admin
QBIT_PASS=REPLACE_ME
QBIT_CATEGORY=tg_bot
QBIT_MOVIES_PATH=/movies_downloads
QBIT_SHOWS_PATH=/shows_downloads

# Optional RSS watchlist
EPISODEFEED_RSS_URL=
```

---

</details>

## 5) Start the bot

Run it by hand for a quick test (`python gsbot2.py`), in tmux, or with `start.sh`.

<details>
<summary><b>Details</b></summary>

### Quick run (copy/paste)
```bash
cd /home/pi/gsbot
source venv/bin/activate
set -a; source .env; set +a
python gsbot2.py --debug=true
```

### Option A — existing helper script
```bash
cd /home/pi/gsbot
chmod +x start.sh
./start.sh
```

`start.sh` does:
1. `source venv/bin/activate`
2. `source .env`
3. `python gsbot2.py --debug=true`

### Option B — manual start
```bash
cd /home/pi/gsbot
source venv/bin/activate
set -a; source .env; set +a
python gsbot2.py
# or
python gsbot2.py --debug=true
```

### Option C — run in tmux (stays alive after SSH disconnect)
```bash
cd /home/pi/gsbot
tmux new -s gsbot
source venv/bin/activate
set -a; source .env; set +a
python gsbot2.py --debug=true
# Detach: Ctrl+b then d
# Re-attach later: tmux attach -t gsbot
```

---

</details>

## 6) Run as a service (recommended on Pi)

`sudo bash scripts/gsbot/install-service.sh` installs `gsbot.service`, which starts even when drives or Docker are missing.

<details>
<summary><b>Details</b></summary>

Install (or replace) the service once:
```bash
sudo bash scripts/gsbot/install-service.sh          # add --fix-fstab to also fix /etc/fstab
sudo systemctl restart gsbot
```

Only the service file, without a restart and without touching Docker or fstab: `--unit-only` (also in `/steps`).
Undo: `--restore-unit` puts the newest saved one back.

The bot's job is telling you when a drive is missing, so **nothing about the drives may stop it**:
- `gsbot.service` depends on nothing but the network: no drives, no Docker, no VPN. It restarts
  itself every 10 s, forever, if it ever stops. Old drop-ins that made it wait for drives are disabled.
- Docker still waits for the mergerfs pools at boot (until `/steps` → `pi-fast-boot`, which lets Pi-hole, the VPN and the tunnel start before the big drives), but **starts without them** if one is missing
  (it used to *require* them, so a missing drive also stopped Pi-hole, the VPN and everything else).
- Drives in `/etc/fstab` without `nofail` can make the Pi hang at boot when unplugged, before the bot
  even starts. The script lists them; `--fix-fstab` adds `nofail` (backup first).
- Inside the bot, every system command has a time limit (`CMD_TIMEOUT`, 30 s) and the drive checks
  run in the background: a drive that doesn't answer slows one check down, but the bot keeps replying.
  A library folder that suddenly looks empty counts as "not mounted", so the whole library isn't
  announced as new when the drive comes back.

If `gsbot.service` is installed:
```bash
sudo systemctl restart gsbot
sudo systemctl status gsbot --no-pager
journalctl -u gsbot -f
```

---

</details>

## 7) Quick verification in Telegram

`/menu`, `/trtest`, `/dl ubuntu`, `/downloads`. Plus `tgsim.py` to test the bot without Telegram.

<details>
<summary><b>Details</b></summary>

- `/menu` → bot responds
- `/trtest` → verifies Jackett + qBittorrent wiring, and the offsite box connection (qBittorrent login, SSH, copy tool, last copy) when `scripts/offsite/offsite.env` exists
- `/dl ubuntu` → test torrent search/add flow
- `/downloads` → bot-side qBittorrent view

If startup fails, check:
```bash
journalctl -u gsbot -n 100 --no-pager
```

---

### Test the bot without Telegram (`tgsim.py`)

`tgsim.py` runs the real bot (every handler, same order) against a fake Telegram inside one
process and prints the conversation: each message, edit and button. Nothing is sent to Telegram,
no token is needed, and it works on any computer with `python-telegram-bot` installed.

```bash
cd scripts/gsbot
python3 tgsim.py /start "tap:Downloads" "expect:qBittorrent"   # a short chat
python3 tgsim.py --crawl 400 --problems-only                   # press every button once
python3 tgsim.py --real /help                                  # the real handler, not the demo
```

| Step | What it does |
|---|---|
| `/status`, `hello` | a message from the owner |
| `reply:old\|text` | send `text` as a reply to the bot's newest message that contains `old` |
| `tap:Label` | press the newest button whose label is, or contains, `Label` |
| `cb:data` | press a button by its callback data |
| `location:32.08,34.78` | share a location |
| `as:12345` / `as:owner` | write as another user (to check the owner gate) |
| `wait:2` | wait 2 seconds |
| `expect:text` / `expect-not:text` | fail unless (or if) the bot's reply to the last step contains `text` |

The fake Telegram applies Telegram's own rules, so the run fails (exit code 1) when the real one
would refuse a reply: text over 4096 characters, empty text, HTML it can't parse, callback data
over 64 bytes, a button without a label. A crash in a handler fails the run too.

Safe by design: the bot's code is copied to a temp folder first, so the real `.env` and the live
bot's state files are never read or written, and demo mode (`/demo`) is on unless you pass `--real`.
`--real` runs the real handlers with empty settings; use it on a PC or in CI, not on the Pi.
Background jobs (alerts, monitors) don't run. `--json` prints the transcript for scripts,
`--data` shows callback data, `--raw` shows the HTML as sent.

The tests in `tests/test_tgsim.py` use it on every pull request: a demo chat, every demo button,
and `/help`.

</details>

## 8) Talk to Claude Code (`/claude`)

`/claude` (`/cl`) hands a job to Claude Code on the Pi, with live progress and ✅/❌ buttons.

<details>
<summary><b>Details</b></summary>

`claude_chat.py` lets you hand jobs to Claude Code from Telegram, such as
"why is Sonarr not importing?" or "free up space on /mnt/HDD". Claude runs
on the Pi itself and can read logs, run `docker` commands and edit config.

`/claude` (`/cl`, `/c`) runs the **Claude Code CLI installed on this computer**
(`claude`), signed in with its own login, so it uses your Claude subscription
instead of a paid API key. The bot drives that CLI through the Claude Agent SDK,
which is what gives you the live progress and ✅/❌ buttons.

**Needs:** 64-bit Raspberry Pi OS (`uname -m` → `aarch64`) and
`TELEGRAM_ALLOWED_USER_ID` set. Without the user id, `/claude` stays off.

### Install

Do this as the **same Linux user the bot runs as** (`systemctl show gsbot -p User`),
because Claude Code keeps its login and sessions in that user's `~/.claude`.

```bash
# 1. Claude Code itself (goes to ~/.local/bin/claude)
curl -fsSL https://claude.ai/install.sh | bash

# 2. The SDK the bot uses to talk to it
cd <repo>/scripts/gsbot && source venv/bin/activate   # the venv the bot service uses
pip install claude-agent-sdk
```

The bot finds `claude` on `PATH` or in `~/.local/bin`, `~/.claude/local`,
`/usr/local/bin`, `~/.npm-global/bin` (systemd's `PATH` is short, so these are
checked by hand). Installed somewhere else? Set `CLAUDE_CLI_PATH=/full/path/to/claude`.

### Sign in

```bash
claude          # then type /login and follow the link; /exit when done
```

That's it: `/claude debug` should show `Auth: the CLI's own login (~/.claude)`.
On a headless Pi where the browser login is awkward, run `claude setup-token`
on any machine and put the token in `.env` as `CLAUDE_CODE_OAUTH_TOKEN=...` instead.

`ANTHROPIC_API_KEY` in `.env` is **not** used by `/claude` any more (it's hidden
from the CLI so it can't quietly bill the API). It's still used by the `/ai`
Claude fallback. To go back to paying per token with the key, set `CLAUDE_AUTH=key`.
To use the SDK's own bundled copy of `claude` instead of the installed one, set
`CLAUDE_CLI_PATH=bundled`.

Restart the bot. The startup log should show `✅ /claude registered`.

### Use it

| Command | What it does |
|---|---|
| `/claude <message>` (or `/c`) | send one message; the conversation carries on between messages |
| `/claude` | chat mode on/off: plain messages go to Claude |
| `/claude new` | start a fresh conversation |
| `/claude stop` | interrupt the current task |
| `/btw <question>` | quick side question while Claude works; sees the conversation, doesn't interrupt it or get added to it |
| `/claude status` | session, folder, and the command to open the same conversation in an SSH terminal |
| `/claude sessions` | recent sessions, including ones you started in a terminal; tap one to switch |
| `/claude resume <id>` | switch to a session by id |
| `/claude log` | every step of the current or last run, with command output |
| `/claude debug` | which `claude` it runs, version, sign-in, Linux user, what it's waiting on, recent CLI errors |

While it works, one message updates every few seconds: elapsed time, what's
running right now, and the last steps with a line of output each. It has a ⏹ Stop button.

It runs in Claude Code's **auto mode** by default: Claude Code's own safety check
looks at each command and lets the ordinary ones run without asking you. It blocks
risky ones (for example `curl | bash`, force pushes, deleting files that were there
before) and Claude then tries another way. A 🔐 message with **✅ Allow / ❌ Deny**
buttons only comes when the check keeps blocking, or when auto mode isn't available
(an old Claude Code or model; the bot tells you once, and `claude update` usually
fixes it). If you don't answer a 🔐 within 5 minutes, it's denied.
Auto mode reduces prompts but doesn't guarantee safety. Set
`CLAUDE_PERMISSION_MODE=ask` to approve everything beyond reading files yourself.

`/claude` only works for `TELEGRAM_ALLOWED_USER_ID` in their own private chat with
the bot, never in a group.

### Replies, long jobs and restarts

- **Reply to any message** and the AI gets that message's text too ("why?" under an alert works), in `/claude`,
  `/btw`, `/codex`, `/ai`, `/hermes` and their chat modes. A reply to one of Claude's own 🟠 messages goes to Claude
  even with chat mode off.
- **Background jobs:** when Claude leaves something running, the run stays open ("✅ Answered · ⏳ still running in
  the background") and Claude reports by itself when it's done. You can keep writing meanwhile.
- **A restart of the bot** (every deploy of bot code) no longer loses the run: after the start Claude checks what was
  done and goes on, once.

### Settings (`.env`)

| Variable | Default | |
|---|---|---|
| `CLAUDE_PERMISSION_MODE` | `auto` | `auto`: Claude Code's safety check decides, ✅/❌ only when it blocks; `ask`: ✅/❌ for everything beyond reading files; `acceptEdits` auto-approves file edits; `bypassPermissions` approves everything (not recommended, the bot usually runs with Docker access) |
| `CLAUDE_CWD` | the git clone (or `GSBOT_REPO_DIR`, else the bot folder) | folder Claude starts in |
| `CLAUDE_MODEL` | Claude Code default | model override |
| `CLAUDE_MAX_TURNS` | `200` | agent steps per message |
| `CLAUDE_MAX_BUDGET_USD` | none | spend cap per message, e.g. `1.00` |
| `CLAUDE_APPROVAL_TIMEOUT` | `300` | seconds before an unanswered 🔐 is denied |
| `CLAUDE_CLI_PATH` | found automatically | path to the installed `claude`; `bundled` = the SDK's own copy |
| `CLAUDE_AUTH` | `login` | `login` uses Claude Code's own sign-in (subscription); `key` uses `ANTHROPIC_API_KEY` |
| `CLAUDE_TIMEOUT` | `1800` | seconds without any sign of life before a run is stopped (the conversation is kept) |
| `CLAUDE_BACKGROUND_TIMEOUT` | `14400` | seconds to stay with a background job after the answer |
| `CLAUDE_BTW_TIMEOUT` | `120` | seconds for a `/btw` answer |

### Troubleshooting

- **Looks stuck:** check the progress message. "🔐 Waiting for you" means a
  button is waiting further up the chat. "▶️ Running for 3m" means a command is
  still going: tap ⏹ Stop, then ask again (the conversation is kept). `/claude debug`
  shows the same plus CLI errors.
- **Commands that wait for input never finish** (Claude has no keyboard): `sudo`
  with a password, `docker logs -f`, editors. Claude is told to avoid them, and pagers
  are turned off.
- **Same session in a terminal:** `/claude status` prints the exact command. Run it
  as the same Linux user as the bot, because sessions are stored in that user's `~/.claude`.
- **Slow:** set `CLAUDE_MODEL=claude-haiku-5-5` for quick checks.

---

</details>

## 9) Auto-diagnose (`/diag`)

`/diag` and an every-minute check: missing drives and crash-looping containers, with the likely cause and buttons to fix it.

<details>
<summary><b>Details</b></summary>

`autodiag.py` checks every minute that:
- every drive and mergerfs pool in `/etc/fstab` is mounted and answering
- every container with a restart policy is running and not crash-looping (except the ones the backup line stopped on the phone's hotspot, which start again by themselves)

When something breaks, you get one message with the **likely cause**, what it
checked, and buttons. Examples:

| Problem | What it tells you |
|---|---|
| USB drive gone | the Pi doesn't see the disk; under-voltage or USB disconnects in the kernel log |
| Disk there, not mounted | filesystem errors (with the `fsck` command), wrong type in fstab |
| mergerfs pool down | which drive it's missing, or that the pool crashed ("Transport endpoint is not connected") |
| Container stopped | ran out of memory (its `mem_limit`), force-killed, crashed (exit code + matching log lines), port in use, or its folder is on a missing drive |

A container that's down because its drive is missing is listed under the drive,
not as a separate alert.

Crash-looping means 2 or more restarts since the last check, or 3 within the last 5 checks
(an app that runs ~40 s between crashes is running at every check). If the media PC can't be
reached (SSH or its Docker), you get one "media PC diagnostics unavailable" alert: the Pi's own
containers are still checked, and the media PC's open problems stay open (no false ✅ Fixed)
until it answers again.

The container read is shared: autodiag, the Hermes watch and the Plex up/down check use one
snapshot for up to 20 seconds, and the Pi's own containers are read from the Docker socket
(`docker_api.py`) instead of starting `docker ps` / `docker inspect` each time (each costs a Pi 4
about 50-150 ms of CPU). Without access to the socket, and for the media PC, it uses the `docker`
command as before. `/diag` and a restart always read afresh.

**Buttons:** 🔌 Mount now / 🔄 Restart, 📜 Logs, 🟠 Ask Claude (hands the diagnosis
to `/claude` to confirm and fix), 🔁 Check again, 🔕 Mute 24h.

A problem has to show up twice in a row (2 minutes) before it alerts, so an
update's restarts stay quiet. You get **✅ Fixed** when it recovers, and a reminder every
6 hours while it doesn't. An alert Telegram didn't take is sent again at the next check.

`/diag` runs the check right now. Settings are in `.env.example` (`AUTODIAG_*`).
Mounting needs the bot to run as root or to have passwordless `sudo` for `mount`.

---

</details>

## 9b) Pi-hole guard (`/dns`)

`/dns` and a check every 5 minutes: a message when Pi-hole stops answering, stops blocking, or its blocklists go stale.

<details>
<summary><b>Details</b></summary>

`/diag` tells you when the `pihole` container stops. `dnsguard.py` catches the quieter failures,
while the container still runs. Every `DNS_GUARD_INTERVAL` seconds (5 minutes) it checks:

| Check | How | When it fails |
|---|---|---|
| 🔎 Answers | an A lookup of `pi.hole` and of `cloudflare.com` through `127.0.0.1:53` (plain Python, no `dig`) | nothing answers = Pi-hole is down; only the outside name fails = Pi-hole can't reach the internet's DNS ("upstream") |
| 🛡 Blocking | `pihole-FTL --config dns.blocking.active` in the container (what `pihole status` reads) | ad blocking is off, also a timed "disable" from the admin page that didn't end |
| 📋 Blocklists | the `updated` time and domain count in `gravity.db` | not updated for `DNS_GUARD_GRAVITY_DAYS` (14) days, or empty |

A problem has to show up in 2 checks in a row before you get a message (a Pi-hole restart or a
short "disable for 5 minutes" stays quiet). The message says what's wrong and the one thing to try
(restart, `docker logs pihole --tail 30`, `pihole enable`, `pihole -g`), and, when the house may have
no internet, to set the router's DNS to automatic. One message per outage, then **✅ Pi-hole back**
when every check passes again. No `pihole` container, or a stopped one, sends nothing here.

`/dns` (🛡 VPN & network → 🧱 Pi-hole in `/menu`) shows the three checks now, with 🔁 Refresh. Owner only.
Settings (`.env.example`): `DNS_GUARD_INTERVAL` (300, 0 = off), `DNS_GUARD_SERVER` (`127.0.0.1:53`),
`DNS_GUARD_NAME` (`cloudflare.com`), `DNS_GUARD_GRAVITY_DAYS` (14), `DNS_GUARD_CONTAINER` (`pihole`).
State is kept in `dnsguard_state.json` (git-ignored).

</details>

## 9c) Frozen apps restart themselves

When Sonarr, Radarr, Jackett, Jellyfin or Plex is running but stops answering for about 5 minutes,
the bot restarts it once and sends you one line about it. Crashes were already covered by Docker's
`restart: unless-stopped`; this covers an app that hangs while it still looks "Up".

<details>
<summary><b>Details</b></summary>

`freezewatch.py` opens one small page of each app every 2 minutes (`/ping`, `/health`, `/identity`).
Any answer, even a login page or an error, means it's alive. While everything answers, that's all it
does: five tiny web requests, no Docker calls.

It only counts an app as frozen when its container is running, isn't paused by the stream guard,
isn't a part-time container from `/schedule`, and has been up for 5 minutes. Nothing is restarted in
the Pi's first 15 minutes (`FREEZE_BOOT_QUIET`): after a power cut Jellyfin took about 10 minutes to
answer. A container's age is counted on the Pi's uptime too, because the Pi's clock jumps at its first
time sync after a power cut. Jackett also needs the VPN healthy, because the VPN guard (`/vpn`) handles Jackett when the VPN is the problem.

| Case | What happens |
|---|---|
| 3 checks in a row with no answer | restart, then wait up to 2 minutes for it to answer, and one message with the result |
| Frozen again within 6 hours | no second restart, one message with 🔄 Restart now and 📜 Logs |
| 3 or more apps frozen together | no restarts (the Pi itself is the likely cause), one message pointing to `/diag` and `/top` |
| Stopped, paused, missing, still starting or the Pi just started | left alone (`/diag` reports stopped containers) |

Every message also goes into `/alerts` → 📜 History. Settings are in `.env.example` (`FREEZE_*`);
`FREEZE_WATCH=off` turns it off, `FREEZE_SKIP=jellyfin` leaves one app alone.

**The bot itself** (`freezeguard.py`): when the bot hangs (no command, alert or job runs) for
`GSBOT_FREEZE_MINUTES` (10, at least 3), it writes what every thread was doing to the log
(`journalctl -u gsbot`) and exits, so systemd starts it again. You get one message about it. The command
it hung on isn't run a second time. Waiting for the internet at start-up, a slow shutdown and long file
copies don't count as hanging. `GSBOT_FREEZE_GUARD=report` only writes the log, `off` turns it off.

Small jobs that run once when the bot starts (the "/" command list, "Bot is back", the first key check,
the Plex watchlist setup, picking up Hermes jobs, closing old chat bars) are tried again after 1, 5 and
15 minutes when they fail.

---

</details>

**💬 The WhatsApp bot** (`whatsapp-bot/`, a systemd service, not Docker) gets the same care from
`whatsapp_watch.py`. Every 2 minutes it reads `systemctl show whatsapp-bot` and the bot's heartbeat
(`whatsapp-bot/health.json`, written every 30 s) and messages you when:

| Case | What happens |
|---|---|
| It restarted by itself (crash, WhatsApp disconnected, offline 5 min, out of memory) | ♻️ one message with why (`last-exit.json`, else systemd's log) |
| Running, but no heartbeat for 5 minutes (Node stuck) | 🔄 restarts it and tells you |
| systemd gave up (6 starts in an hour) | 🔴 starts it again and tells you; stopped by hand = only a message |
| A QR code is waiting (unlinked on the phone) | 📱 one message: link it again, a restart won't help |

At most 3 restarts by the watcher in 6 hours (`WA_MAX_RESTARTS`, `WA_COOLDOWN_HOURS`), then only a
message with 🔄 Restart and 📜 Logs. Restarts by you, by `install.sh` or by a reboot send nothing.
`/whatsapp` shows its state now. `WA_WATCH=alert` sends messages but never restarts, `WA_WATCH=off`
(or 🎛 /features → 💬 WhatsApp bot watch) turns it off. Restarting needs the sudo rule that
`whatsapp-bot/install.sh` writes (only `systemctl restart whatsapp-bot`); without it, a frozen bot is
still restarted by ending its process, but a bot systemd gave up on needs you.

## 10) Local AI on your PC (`/ai`)

`/ai` asks Ollama on the LAN PC for free, and falls back to Claude when the PC is off.

<details>
<summary><b>Details</b></summary>

`local_ai.py` sends questions to [Ollama](https://ollama.com) on another computer
on your network (the gaming PC), so they cost nothing. When that PC is off, it
answers with Claude instead (paid), or you can wake it with `/ai wake`.

`/ai` is a **general assistant** (anything: questions, writing, ideas). It can't see the servers, so
for the Pi it points you to `/hermes`, the IT agent that logs in and checks. Hermes in turn only does
the Pi and IT, and sends everything else to `/ai`. (Other bot features that use the local AI, like
torrent picks and summaries, keep their own server-aware instructions.)

| Command | What it does |
|---|---|
| `/ai` | 💬 chat mode: from now on every plain message goes to the local AI (same conversation) |
| `/ai <question>` (or `/ask`) | ask; it remembers the last few messages, and turns chat mode on |
| `/exit` (or `/stop`, `/done`, 🚪 Exit chat) | leave chat mode (the conversation is kept for next time) |
| `/ai new` | forget the conversation |
| `/ai status` | is the PC up, which models it has, is the model fully on the GPU |
| `/ai wake` | Wake-on-LAN |
| `/ai model <name>` | switch model until the bot restarts |

**Sticky chat (`ai_mode.py`).** After `/ai` or `/hermes` (command or 🤖 Local AI & Hermes menu button, including
💬 Local AI chat / 💬 Hermes chat) you don't need to repeat the command: just type. Every plain
message goes to that AI and continues the same conversation (for Hermes, the same A2A `contextId`).
A pinned status bar shows which AI you're talking to, with 🔁 Switch and 🚪 Exit buttons; replies
stay clean and start with 🧠 (local AI) or 🤖 (Hermes). Other commands work as usual.
In Hermes chat the bar works like a model and context meter: it shows the agent in use and its model
(e.g. **🤖 Coder · qwen3.5:9b**), how full the conversation is (`context 12,340 / 24,576 (50%)`, from
the last reply's token count and the model's `num_ctx`; "new conversation" before the first reply),
and that automatic alerts still go to Hermes. It's redrawn after every reply. Buttons: 🔁 the other
agent (the same switch as `/hermes status`, refused while one is still answering), 🆕 New (a fresh
conversation, like `/hermes new`) and 🚪 Exit. Effort isn't shown: kagent has an effort setting only
for OpenAI models (`reasoningEffort`), not for Ollama ones.
It ends with `/exit`, `/stop`, `/done`, 🚪 Exit, by starting the other AI (one at a time;
it also turns off `/claude` and `/co` chat mode), or after `AI_CHAT_IDLE_MIN` idle minutes
(default 30, `0` = never). Two minutes before that, a quiet "⏳ ends in 2 min · 💬 Keep chatting"
note appears; any message or button press from you also keeps it going. When it ends, the bar is
unpinned and its buttons go away. While Hermes chat is on, ✅/❌ approvals work as before, and a plain
message while Hermes is asking you something answers its question. Owner only. The mode lives in
memory, so a bot restart (every code auto-deploy is one; docs-only deploys aren't) turns it off; the pinned bar's id is kept in
`ai_mode_state.json` (git-ignored), so a few seconds after the bot starts again that bar is unpinned
and marked "ended (bot restarted)". Without the `job-queue` extra the idle timeout and this cleanup
don't run on a timer; they happen on your next message instead.

Replies say where they came from: **🔵 Local · qwen3:8b**, or **🟠 Claude · PC unavailable: …**.
`/diag` alerts also get **🔵 Explain (free)**, and 📜 Logs gets **🔵 Summarize logs (free)**.

### Which models fit (8 GB graphics card)

The whole model has to fit in the GPU's memory, with ~1.5 GB spare for the conversation,
or it spills onto the CPU and gets several times slower.

| Model | Size | Good for |
|---|---|---|
| `qwen3:8b` (default) | ~5.2 GB | best all-rounder: follows instructions, explains errors |
| `llama3.1:8b` | ~4.9 GB | general chat |
| `qwen2.5-coder:7b` | ~4.7 GB | config files, scripts, log reading |
| `gemma3:4b` | ~3.3 GB | fastest, simpler answers |

Auto mode (`/ai model auto`) never picks a model from before 2025 (Mistral 7B, Llama 3.x, Qwen 2.5, Gemma 2, Hermes's own `hermes3`, …; `LOCAL_AI_OUTDATED`) while a newer one is installed, and `/ai model` marks them. `/ai model <name>` can still choose one on purpose. The Windows installer pulls `qwen3:8b`.

12B models and up (e.g. `gemma3:12b`, ~8 GB) don't fit in 8 GB. Newer models appear on
ollama.com/library all the time; anything under ~6.5 GB will fit. `/ai status`
shows whether the loaded model is fully on the GPU.

### Set up the gaming PC (Linux)

1. Check the NVIDIA driver works: `nvidia-smi` should list the GPU.
2. Install Ollama:
   ```bash
   curl -fsSL https://ollama.com/install.sh | sh
   ```
3. Make it listen on the network, not just the PC itself:
   ```bash
   sudo systemctl edit ollama
   ```
   Add these two lines, then save:
   ```
   [Service]
   Environment="OLLAMA_HOST=0.0.0.0:11434"
   ```
   ```bash
   sudo systemctl restart ollama
   ```
4. Download the model:
   ```bash
   ollama pull qwen3:8b
   ```
5. **Only let the Pi in.** Ollama has no password, so anyone on your Wi-Fi could use it otherwise.
   Replace `192.168.1.101` with the Pi's IP:
   ```bash
   sudo ufw allow from 192.168.1.101 to any port 11434 proto tcp
   ```
6. Give the gaming PC a fixed IP in your router (DHCP reservation).
7. Optional, Wake-on-LAN (needs a network cable, and "Wake on LAN" on in the BIOS). Find the
   connection name and MAC address, then turn it on. Replace `"Wired connection 1"` with your connection's name:
   ```bash
   nmcli -f NAME,DEVICE connection show; ip link
   ```
   ```bash
   sudo nmcli connection modify "Wired connection 1" 802-3-ethernet.wake-on-lan magic
   ```

### Connect the bot (on the Pi)

If the gaming PC also runs **Open WebUI** in Docker, its setting
`http://host.docker.internal:11434` only works *inside Docker on that PC*. The Pi
needs the PC's real address, e.g. `http://192.168.1.50:11434` (same Ollama, same
port). Open WebUI can stay as it is.

Check the Pi can reach it. Replace the IP with the gaming PC's:
```bash
curl http://192.168.1.50:11434/api/tags
```
Add to `.env`, then `/fix` → Restart:
```
LOCAL_AI_URL=http://192.168.1.50:11434
LOCAL_AI_MODEL=qwen3:8b
LOCAL_AI_WOL_MAC=a4:bb:6d:12:34:56
```
For the Claude fallback, also install the Anthropic package in the bot's venv:
```bash
pip install anthropic
```
It uses `ANTHROPIC_API_KEY` (already there for `/claude`). Turn it off with `LOCAL_AI_FALLBACK=off`.
It runs on Claude Haiku 5.5, the cheapest model. To use another, set `LOCAL_AI_FALLBACK_MODEL` (for example `claude-sonnet-5-5`).

---

</details>

## 11) AI torrent picks + download monitor

🧠 AI pick on `/dl` results, a download monitor, `/tonight`, `/discover` and Plex watchlist downloads.

<details>
<summary><b>Details</b></summary>

### 🧠 AI pick (on `/dl` results)

Tap **🧠 AI pick & download** under the results. The local AI gets the results you see (title,
size, seeders, tracker, quality and audio badges) and your **🎯 My system** profile
(`/avprofile`: TV resolution, HDR, sound system, size limits), and picks the best one.
In episode view it picks one per episode. Its rules:

1. exactly what you asked for (title, year, season, episode; no samples or extras)
2. no fakes or bad copies (CAM, TS, HDCAM, suspiciously small, 0–2 seeders)
3. fits your TV and sound system; HEVC when the TV supports it; within your size limits
4. more seeders wins among similar ones

It explains why, and sends the pick to qBittorrent right away, with the usual live
tracking on the results message (with `QBIT_OFFSITE=on` it first asks **Copy to the Pi, or seed
only?**, as 📥 Download does). Results with no seeders aren't offered to it. If the PC
is off, Claude picks instead (paid; see section 10). If no AI answers (or the answer is
unusable), the release with the best 🎯 My system score and enough seeders is downloaded
instead, and the message says so. If the AI finds no good match, nothing is downloaded and
it tells you.

Prefer to check first? Set `AI_PICK_AUTO_DOWNLOAD=0`: the pick then only becomes your
selection, **📥 Download** sends it and **↩️ Undo** puts your old selection back.

### 📡 Download monitor

Every 15 minutes it checks qBittorrent for downloads that won't finish on their own:

| Problem | When |
|---|---|
| error / files missing | right away |
| stuck fetching metadata | after 20 min |
| stalled, nobody sending data | after 45 min (says if no full copy exists online) |
| no progress | for 2 hours |
| very slow | ETA over 3 days |

It has to see a problem twice in a row before telling you, and tells you once per torrent.
The message lists each one with the AI's advice (**⏳ wait**, **🔁 replace** or **🗑 remove**)
and buttons: **📡** reannounce, **🔍 Another** (gives you a ready `/dl` command for a
new search), **🗑** remove with files (asks first), and **🔕** stop warning.

The monitor only ever uses the free local AI. If the PC is off, you still get the warning,
just without the AI's advice. Settings: `AI_DL_*` in `.env.example`.

### 🍿 Something to watch (`/tonight`)

Pick a vibe (😂 funny, 😱 tense, 🤯 mind-bending, ❤️ feel-good, 💥 action, 🌍 something different, or
✍️ in your own words), then movie / show / either and 🔥 last 3 years, 🆕 since 2015 or 🕰 any era (TMDb's year decides,
so old titles can't slip in). Hermes's model
(`local_ai`) suggests 15 titles for that vibe; the bot looks each one up on TMDb and keeps only real
titles rated ≥ `TONIGHT_MIN_RATING` (7.0) with enough votes (`TONIGHT_MIN_VOTES`, 500; shows half),
that aren't in your library or qBittorrent and weren't suggested in the last 60 days. The rating
shown is TMDb's, never the model's. You get up to `TONIGHT_PICKS` (10), each with a ▶️ Trailer link
(the official YouTube trailer from TMDb, else a YouTube search) and the same 🤖 Get / 🔎 buttons as `/discover`; nothing
downloads until you tap. Asking Hermes (`/hermes recommend a movie`, "what should I watch") opens the same
/tonight list instead of one title at a time. Needs `TMDB_API_KEY` for the rating check (without it, picks are unchecked).

### ⭐ Discover (`/discover`)

Pick **🎬 Movie** or **📺 Show**, then a genre (or **🎲 Surprise me**). You get 5
titles you don't have yet, in one of three modes (buttons switch):

- **🔥 New & trending** (default): released in the last 3 years (`DISCOVER_RECENT_YEARS`),
  what's trending on TMDb this week first (marked 🔥 trending), then the best-rated recent
  ones (200+ votes for movies, 80+ for shows, rated 6.5+). If a genre runs out of new
  titles, it's topped up with all-time best. With `TRAKT_CLIENT_ID`, Trakt's trending titles are
  mixed in (same filters).
- **🏆 All-time best:** TMDb's best-rated titles ever in that genre with plenty of votes
  (2000+ for movies, 500+ for shows).
- **🎯 For you:** TMDb's recommendations for the last 12 movies or shows played on Plex, the ones
  recommended most often first, each with *because you watched …*. Same rating floor as 🔥.
  Needs `TMDB_API_KEY` and `PLEX_TOKEN`; all accounts' plays count.
- **Ratings are real** (TMDb's). Animation is left out of other genres; talk, news,
  reality, soap and kids shows are left out of new shows.
- **Skipped:** anything already in your library folders, already in qBittorrent, played on Plex,
  a show you follow, or suggested to you in the last 60 days (🦄 too). 🔄 Other picks gives you the next ones.
- **The local AI** chooses 5 (in 🔥 mode favouring the newest and trending ones) and says in
  one line why each is worth watching, no spoilers.

Per title: **🤖 Get** searches like `/dl`, then 🧠 AI pick chooses the best release
for your system and downloads it (by the 🎯 My system rules if no AI is reachable). **🔎** just shows the results so you choose. Shows
ask which season either way and you tick the episodes; then the question below (Followed shows) asks how much more.

Add `TMDB_API_KEY` to `.env`: it's the same key as `tmdb: apikey` in Kometa's
`config.yml`. Without it, the AI suggests from its own knowledge (less reliable; the
search still checks the title exists).

**🦄 Find me something good** (top of the genre picker, `trending.py`): up to 50 titles
from Netflix, Hulu, HBO Max, Prime Video, Apple TV+, Disney+, Paramount+ and Peacock (US,
subscription only), ranked in code, no AI: TMDb popularity, Trakt watchers, how many of the 8
carry it, and rating. The top 10 show as cards with their platforms; **▶️ All results** pages
through the list (10 a page, every title has 🤖 Get / 🔎) and **➕ Another 50** gives the next
ranked slice. Same skips as above (library, qBittorrent, Plex history, followed shows, last 60 days). Every **Sunday 10:00**
(Germany time) a report with 5 movies + 5 shows arrives the same way (🎛 /features → 🧭 Discover
turns it off); nothing downloads until you tap 🤖 Get. `TRAKT_CLIENT_ID` (trakt.tv → Settings
→ API apps → Client ID, no redirect URI) is optional: without it the card says "TMDb only".
Where-to-watch data: JustWatch, through TMDb. Settings: `DISCOVER_TRENDING_*` in `.env.example`.

### 📌 Plex watchlist downloads itself (`/plexwl`)

Add a movie or show to your **Plex watchlist** (phone, TV app or plex.tv) and it downloads by itself.
Radarr (movies) and Sonarr (shows) do the work with their built-in **Plex Watchlist** list, which works
with a free Plex account (no Plex Pass): they search your Jackett indexers, pick a release by their
quality profile, send it to qBittorrent, import it into `/storage/movies` or `/storage/shows`, and skip
anything they already have. Items stay on your watchlist.

The bot only wires it up:
- **On start** it adds what's missing in each app (never changes what's already there): root folder
  (`/movies`, `/shows`), qBittorrent as download client (categories `radarr` / `tv-sonarr` under
  `/downloads`), your Jackett indexers, and the Plex Watchlist list with `PLEX_TOKEN`.
- **Every 15 minutes** it asks both apps to sync the list now (on their own they check every 6 hours).
- **New titles** from the watchlist get a Telegram message.

`/plexwl` shows each app's state, 🔄 Sync now and 🛠 Run setup again.
If every enabled torrent download client in Radarr or Sonarr has a tag (Radarr then says *No download
client was found without tags or a matching movie tag*), or the client is turned off, setup and `/plexwl` say so
with the fix. The bot doesn't change your tags itself.

When the list is first added, Radarr/Sonarr add **everything already on your watchlist** too (minus what
they have). Movies are grabbed once they're released (`minimumAvailability: released`, so no cinema copies);
shows get every season.

**Setup:** nothing beyond `PLEX_TOKEN` when the bot runs on the same machine as Radarr/Sonarr (it reads
their API keys from `/mnt/HDD/appdata/<app>/config/config.xml`). Otherwise set `RADARR_URL`, `SONARR_URL`,
`RADARR_API_KEY`, `SONARR_API_KEY` (each app → Settings → General). Optional: `ARR_WATCHLIST_MINUTES` (15,
0 = off; 🔄 Sync now in `/plexwl` for a title at once), `ARR_QUALITY_PROFILE` (default: one with "1080" in its name), `ARR_QBIT_HOST` (`gluetun:8080`),
`ARR_JACKETT_URL` (`http://gluetun:9117`), `ARR_APPDATA`.

**Public trackers first:** in the apps listed in `ARR_PREFER_PUBLIC` (default `sonarr,radarr`; `sonarr`, or
`off`), every Jackett indexer gets a priority: public ones `ARR_PUBLIC_PRIORITY` (10), private ones such as
PrivIndex `ARR_PRIVATE_PRIORITY` (40). Lower wins, so among releases Sonarr or Radarr rates the same (quality,
custom format score) it takes the public one, and PrivIndex when no public release is that good.
Checked on start and every 6 hours, changing only the priority where it differs (you get one message when
it does). Runs without `PLEX_TOKEN` too. Jackett's "all" indexer is left alone (it mixes both kinds).

**Freeleech first on the PrivIndex fallback:** in the same apps, a custom format `Freeleech` (indexer flag
Freeleech, read from Jackett's downloadvolumefactor 0) gets `ARR_FREELEECH_SCORE` (10) in every quality profile
(`ARR_PREFER_FREELEECH=off` to skip). The apps compare quality, then custom format score, then priority: a
freeleech PrivIndex release beats a normal one of the same quality, never a better quality. Most public
trackers have factor 0 in Jackett too, so they tie and still win on priority. Left alone: a profile that
upgrades by custom format score (cutoff above 0, it would re-download files) and a score you set yourself.

### 🧠 AI setup for 🎯 My system (`/avsetup`)

Instead of toggling switches in `/avprofile`, tap **🧠 Set up with AI** (or send
`/avsetup`) and answer in your own words: TV model, soundbar/receiver model and
speakers, what plays the video (TV app, Apple TV, Shield…), and how the sound is
connected (eARC, ARC, optical). The AI asks short follow-ups only where they change
the result. For example, ARC vs eARC decides whether lossless TrueHD/Atmos can reach your
receiver, and many Samsung/LG TVs from 2018–2021 don't pass DTS.

It then shows what it concluded next to your current settings. **Nothing is saved
until you tap ✅ Save.** Model knowledge can be wrong, so check it; fine-tune in
`/avprofile` afterwards. Your gear is shown at the top of `/avprofile`.

### `/dl` sorting

Results now open **🆕 Newest added first** (by the tracker's publish date, shown as
🕒 3d ago). **⇅ Oldest first** flips it. ↕️ Sort still has Seeders, 🎯 My system,
size, and the old default. Change the starting order with `DL_DEFAULT_SORT`
(`new`, `old`, `default`, `seeds`, `system`, `size_s`, `size_l`).

</details>

## 12) Streams: who's watching, and stream priority (`/stream`)

`/stream` shows who's watching, from where and at what quality, and slows downloads while you watch.

<details>
<summary><b>Details</b></summary>

Every 30 s the bot asks Plex and Jellyfin what is playing.

**`/stream` shows each viewer:** user, title, **home or outside** (device, IP), quality (1080p/4K),
**original / repackaged / ⚠️ converting**, Mbit/s and progress. Below that, your **internet upload**:
outside viewers + qBittorrent against `STREAM_UPLOAD_MBPS` (47), with a bar, and the Pi's total
outgoing traffic (home viewers included, since they use the LAN, not the internet).
**📡 Live 2 min** refreshes the message every 10 s.

**Alerts** (`STREAM_ALERTS`, default `remote`):
- 🎬 someone starts watching **from outside** (`all` = every stream, `off` = none)
- 📶 upload almost full (85 %) while someone watches from outside: buffering is likely
- ⚠️ an outside stream is being **converted**: the Pi 4 can't keep up, expect stutter

Each warning comes at most every 30 minutes; after a bot restart, streams already playing aren't re-announced.

**Stream priority:** while a video plays, qBittorrent switches to its alternative speed limits
("slow mode": 4096 KiB/s down, 512 KiB/s up by default, so outside viewers keep upload). 5 minutes
after the last stream stops, full speed comes back. It only undoes what it did: if you turned slow
mode on yourself, the bot leaves it on. Buttons: ⏸ pause the guard, 🐢 force slow mode, ▶️ Auto.
CPU priority is separate and always on (`cpu_shares` in `docker-compose.yml`: Plex 2048, Jellyfin
1024, background 512-768).

**⚡ Boost (CPU + RAM):** on top of that, while Plex or Jellyfin plays, the container being watched
gets CPU weight 4096 and 1 GB of RAM the kernel won't take back (`--memory-reservation`, i.e.
cgroup `memory.low`, capped at 75% of its `mem_limit`), and qBittorrent, Kometa, Sonarr, Radarr,
Bazarr, Jackett and FlareSolverr drop to CPU weight 128 with no RAM guarantee, so their memory is
reclaimed first. It uses `docker update` (no restarts), follows the same 5-minute release and ⏸ Pause
as slow mode, saves the previous values (also across a bot restart) and puts them back. Weights only
matter when the CPU is busy, so nothing slows down when it isn't. Settings: `STREAM_BOOST` (on/off),
`STREAM_BOOST_CPU_SHARES`, `STREAM_BOOST_RAM_MB`, `STREAM_BG_CPU_SHARES`, `STREAM_BACKGROUND`.
Jellyfin is only seen once `JELLYFIN_API_KEY` is set. While a stream goes on, the weights are
checked again every 5 minutes, not on every round, so the guard itself stays light.

**⏸ Pause background apps:** while anything plays, Kometa and Bazarr are frozen with
`docker pause` (no CPU at all; they carry on where they were), and unfrozen with the same 5-minute
release. One that is restarted mid-stream is paused again within 5 minutes. Only containers the
guard paused are unpaused, also after a bot restart. Change the list
with `STREAM_PAUSE` (`off` = none). Adding `sonarr,radarr` frees more CPU, but their imports and the
bot's Sonarr/Radarr screens then wait until the stream ends. qBittorrent is slowed (above), not paused,
so torrents keep seeding.

**Setup:** `PLEX_TOKEN` (same as `/mediacheck`) and, for Jellyfin, `JELLYFIN_API_KEY`
(Jellyfin → Dashboard → API Keys → +). `JELLYFIN_URL` defaults to `http://127.0.0.1:8096`.
Jellyfin's *Known proxies* must include `127.0.0.1` (README → "Jellyfin from anywhere"), or viewers
coming through the Cloudflare Tunnel look like they're at home. With Jellyfin on the mini PC, it's the Pi's address instead.

Settings (`.env`, all optional): `STREAM_PRIORITY` (slow-down on/off; monitoring always runs),
`STREAM_CHECK_SECONDS`, `STREAM_RELEASE_MINUTES`, `STREAM_QBIT_DL_KBPS`, `STREAM_QBIT_UL_KBPS`,
`STREAM_NOTIFY` (message when slow mode switches), `STREAM_UPLOAD_MBPS`, `STREAM_ALERTS`.

</details>

## 12b) Part-time containers (`/schedule`)

`/schedule` runs containers like Kometa only in their time window.

<details>
<summary><b>Details</b></summary>

Some containers only work at certain hours but sit in memory and wake the CPU all day. With
`CONTAINER_SCHEDULE` each one gets a time window: inside it the container runs, outside it the bot
stops it. Default: `kometa=02:50-07:00` (Kometa builds its collections at 03:00).

- Several containers and windows: `kometa=02:50-07:00; bazarr=01:00-08:00+18:00-20:00`. A window may
  cross midnight (`22:00-06:00`). `off` = no schedule.
- Off until you need it: `qbittorrent=manual` (no window). The container stays stopped, and
  `/schedule` gets a ▶️ Start button for it; once started it runs until you tap ⏹ Stop there. Made for
  the Pi's own qBittorrent while everything downloads on the offsite box: its torrents and settings stay
  where they are. While it is off the VPN guard leaves it alone, the jobs that only look at it (library
  sort, the stalled-download watch, the automatic rename check) skip their rounds, and ⬇️ Downloads says where to start
  it. It is stopped at once, without waiting for it to be idle. If `docker start` can't bring it back
  (its VPN container was recreated meanwhile), the bot makes it anew with `docker compose up -d`.
- Stopping sets the restart policy to `no` first, so Docker doesn't start it at boot and `/diag`
  doesn't report it as a stopped container. A container still busy (over `SCHEDULE_BUSY_CPU`, 10% CPU)
  is stopped once it's idle, at most `SCHEDULE_MAX_WAIT_MIN` (180) later.
- Starting: only containers the scheduler stopped itself, with their old restart policy. One you
  stopped by hand stays stopped. One paused by the stream guard is left alone until it's unpaused.
- An auto-update (`docker compose up -d`) may start a stopped one: the next check stops it again.
- Taking a container out of `CONTAINER_SCHEDULE` (or setting it to `off`) starts the ones it had
  stopped at the next check, with their old restart policy. If Docker doesn't answer, nothing is
  changed or forgotten; the next check tries again.
- `/schedule` shows each container's window, state and next change. ⏸ Turn off starts everything it
  stopped and leaves all containers alone. Checks run every `SCHEDULE_CHECK_SECONDS` (300).

</details>

## 13) Hermes: the IT agent on your PC (`/hermes`)

`/hermes` asks the IT agent on the PC to investigate the Pi. Anything that changes something waits for your ✅.

<details>
<summary><b>Details</b></summary>

Hermes is an agent that runs on the LAN PC (kagent 1.0 on minikube, model `qwen3.5:9b` in Ollama).
A second agent, the Coder (same model), makes small fixes to this bot as pull requests; pick it
in `/hermes status`.
It SSHes into the Pi with its own key and investigates: containers, mounts and mergerfs, USB errors,
temperature/under-voltage, logs. Read-only checks run on their own. **Every command that changes
something, and every request that leaves the home network, comes to Telegram first** with the exact
command or URL and Hermes's reason, and runs only if you tap ✅ Allow. ❌ Deny tells Hermes no, and it can suggest something else. If it asks for the
same thing again in that conversation, the bot denies it for you (no new buttons); after 2 such
repeats it stops the task and tells you.

Unlike `/ai` (plain chat), Hermes has tools, so it can actually look and fix.

Commands:
- `/hermes <problem>`: e.g. `/hermes Plex doesn't show the new episodes`. Keeps the conversation,
  and turns on Hermes chat: your next plain messages go to Hermes too, until `/exit` (section 10, sticky chat).
- `/hermes` alone: Hermes chat on without a question yet.
- Quick asks (a short status check like "is jellyfin up?", "what's downloading?", "help") skip
  Hermes's thinking step, other asks end `/think`. qwen3.5 has no such switch, so Hermes reaches
  Ollama through `think-switch`, a proxy that turns the mark into Ollama's `think: false` (since
  2026-12-22). The Coder gets no mark. The list is in `hermes_quick.py`; `HERMES_NO_THINK=off` turns it off.
- `/hermes new`: fresh conversation. (At 85% full the bot does this by itself, with a handover note from Hermes: `HERMES_HANDOVER_AT`, 0 = off.)
- `/hermes chats` (or 💬 Chats on Hermes chat's pinned bar): your recent conversations, newest first,
  each with its title (your first message in it), agent and model, when it was last used and how
  full it is. ▶️ continues one in this chat (switching to its agent if needed; refused while an agent
  is answering) and 🗑 drops it from the list. The list (last 30, unused for under 7 days:
  `HERMES_CHATS_KEEP_DAYS`) is kept in `hermes_convos_state.json` (git-ignored); 🗑 doesn't delete
  kagent's copy in kagent-db on the Pi. Alerts' conversations aren't listed. Opening the list again
  replaces the previous one in the chat.
- `/hermes status` (menu: 📶 Hermes status): each agent (Hermes and the Coder; the list comes from
  `hermes/manifests/05-agent.yaml`) with its model and whether it's reachable, plus what Ollama on the
  PC has loaded (with how much is on the GPU). On top, a verdict ("✅ Hermes is up" or "⚠️ not fully
  up") from hermes-status on the PC (port 8084, `HERMES_STATUS_URL`): minikube, each agent's Ready,
  pods ready per namespace (with the broken ones), and Argo CD's sync, health and revision (flagged
  when it isn't the commit the Pi is on).
  Tap an agent's button to send your messages (and
  `/hermes ...`) to it; the bot remembers it in `hermes_agent_state.json` (git-ignored). A switch
  starts a new conversation and isn't allowed while an agent is still answering. Automatic alerts
  always go to Hermes, and ✅/❌ buttons, questions and replies to older messages go back to the agent
  that sent them.
- **The Coder** (after picking it in `/hermes status`): describe a bug or a small change, e.g.
  `/hermes the /pc menu shows the wrong OS name`. It finds the code, stages an exact edit, shows you
  the diff, and asks ✅/❌ to open a pull request (a `coder/*` branch, never main). CI runs the tests on
  the PR; you merge it. Details and limits: `hermes/README.md` → "The Coder".
- `/hermes improve`: Hermes looks for **one** small security or UI problem in the repo (its read-only GitHub
  tools, up to 3 candidates), confirms it, writes the fix in its sandbox and checks the syntax. If a run on
  the Pi is needed, it asks with ✅/❌ and says why (sudo always explains itself). It then reports the
  problem, the diff and how it was tested, and files a GitHub issue with the diff only after your ✅. It
  never pushes, opens PRs or merges. Menu: 🤖 Local AI & Hermes → 🔧 Hermes: improve code.
- `/hermes answer <text>`: when Hermes asks you a question (or just reply to its message).
- `/hermes jobs` (menu: 🧾 Hermes jobs): one panel with your own requests that are active or ended in
  the last 24 h, with 🔎 details (steps, result, error, your notes), 📝 Note and ⏹ Stop for one that is
  queued, running or waiting, 🔁 Retry for one that failed or was interrupted. 👁 All (or
  `/hermes jobs all`) also shows alerts and older jobs, 🧹 Clear finished deletes every finished job.
  The buttons edit the panel in place, and opening it again replaces the old one in the chat.
  `/hermes job <id>` shows one. A job left waiting for your ✅ or answer past the buttons' 30 minutes
  ends as interrupted (🔁 Retry runs it again).
- **⏹ Stop and 📝 Add note on a running job.** The job's card has both buttons.
  `/hermes stop [#id]` does the same as ⏹ Stop (no id = this chat's running job): the bot stops
  watching at once, cancels the kagent task on the PC, and the box says you stopped it.
  `/hermes note [#id] <text>`, 📝 Add note, or simply replying to the progress box gives Hermes extra
  guidance: a running job stops its current thinking and starts again in the same conversation with
  "The owner stopped you to add a note: …" (it keeps what it already found); a queued job gets the note
  with the request; a job waiting for your ✅ or an answer drops that request and goes on with the note;
  a finished job is picked up again with it. Notes are kept in the job file (🔎 shows them).
  To save something for good, tell Hermes "remember that …" (its notes on the Pi, `recall` finds them).
- Menu: 🤖 Local AI & Hermes → 🛠 Hermes: fix a problem / 💬 Hermes chat / 📶 Hermes status / 🧾 Hermes jobs / 🚪 Exit AI chat.

**Every request is a job (`hermes_jobs.py`).** When you send Hermes something, the bot saves it as a
small JSON file in `scripts/gsbot/hermes_jobs/` (git-ignored) and answers with its number
(`🧾 Job #a1b2c3`). The file follows the job: queued → running → ✋ waiting (for your ✅ or an answer)
→ done / failed / canceled, with its steps, the kagent task id and the result. Finished jobs are
deleted after 7 days (`HERMES_JOBS_KEEP_DAYS`) or beyond the newest 50 (`HERMES_JOBS_KEEP`). That gives you:
- **One card per job, so the chat stays short.** The bot's "🤖 Hermes is looking into it… 🧾 Job #…"
  reply is the job's card: it has ⏹ Stop and 📝 Add note from the start, shows the steps as Hermes
  works, and every later turn of the same job (after ✅ Allow, an answer, ✅ Yes or a note) edits that
  same card instead of posting a new box. When the job ends the card folds into one line ("🤖 Hermes
  worked 2m · #a1b2c3 · 3 steps") with the steps in a collapsed quote. A request typically leaves your
  message, the card and the answer. The ✅ Allow / ❌ Deny request still comes as its own message so
  your phone buzzes; once you tap, it is deleted and the card shows "👍 you allowed: …". Tapped ✅ Yes /
  ❌ No and question options keep one inert button saying what you chose instead of a new "👉" message.
  Alerts have no request of yours to reply to, so their card appears after ~12 s.
- **Updates on long work.** The card's clock keeps ticking, and every 5 min (`HERMES_JOB_PING_MIN`) a
  short "⏳ still on it · Now: …" notice buzzes your phone (the previous notice is removed, the last
  one when the job ends). The result always comes as a new message.
- **No 10-minute cut-off.** After `HERMES_TIMEOUT` the bot stops streaming but keeps watching the
  task on the PC (GetTask) for up to `HERMES_JOB_MAX_MIN` (60 min), still showing its steps.
- **It survives a bot restart.** kagent keeps the task on the PC, so at start-up the bot picks up
  unfinished jobs: it watches running ones to the end, shows waiting ones' ✅ Allow buttons again,
  and sends queued ones. A job that was mid-send (no task id yet) isn't resent, so nothing runs twice:
  you get 🔁 Retry instead. Jobs older than `HERMES_JOB_RESUME_MIN` (120 min) aren't picked up.

**While it works, Hermes reports back.** One message shows each step as it happens and updates
in place (⏳ running, ✅ done, ⚠️ failed or denied, ⏸ waiting for you), with a 💭 line for what it
is thinking. Before it changes anything, Hermes tells you what it found and asks what to do (the
agent's instructions on the PC say so; if it ever uses kagent's ask_user tool, its options show up as
buttons). When its answer ends with a question you get **✅ Yes, go ahead / ❌ No** buttons; Yes
lets Hermes go on, and the actual command still shows its own ✅ Allow / ❌ Deny. **Reply to any Hermes message** (its answer, a question, the progress
box) to answer it or give it the next step in that same conversation. This uses kagent's
streaming call; if that isn't available the bot falls back to the old one-shot answer.

**Replying to an older message** (an old Hermes answer, even from before a bot restart, or an alert
with `/hermes why?` as the reply) sends Hermes that message's text along with yours, so "this" means
the message you replied to. Hermes keeps that message's conversation when the bot still knows it.

**Several requests at once are queued.** Hermes answers one at a time (one GPU, one conversation):
a second message while it works gets "⏳ Queued", then "▶️ Hermes is on this one now…" when its turn
comes, and it continues the conversation as the previous answer left it. Allow/Deny and answers
join the same queue. Automatic alerts don't wait behind you: while you have Hermes busy, an alert
goes out as the plain alert instead.

Ask one thing per message: the 8B model sometimes skips part of a multi-part request.
Approval buttons expire after 30 minutes (after a bot restart, the job shows them again).

**General questions** work too: `/hermes how do I add an indexer to Sonarr?`. Anything about
the Pi itself, it checks first. `/hermes watch` shows what the watcher sees right now.

**🗑 Library cleanup.** Ask Hermes "what old shows do I have?" or "delete Lost". It lists folders
with size and when something was last added, and removing one needs ✅ Allow like any change.
A removed show, season or movie isn't deleted: it is renamed to a hidden `.hermes-trash-<date>-<name>`
folder next to it (Plex and Jellyfin skip hidden folders), the bot rescans that Plex library and
Jellyfin right away, and "restore Lost" brings it back. After `HERMES_TRASH_DAYS` (14) the bot empties
the trash and tells you. **To delete right away**, tap 🔥 Delete now under the "Removed" message, or
use `/hermes trash` (lists what's waiting, with a 🔥 button per item and 🔥 Empty all); every delete asks
once more ("can't be undone") before anything is wiped. Sonarr/Radarr still list a removed title as missing.

**💽 Storage alerts come with evidence.** Before Hermes sees a storage alert, the bot collects on
the Pi: `df`, the mounts, the drives (`lsblk`), inode use, each mergerfs pool with how full every
branch is, fstab entries that aren't mounted, the last 48 h of kernel disk/USB/filesystem errors,
disk I/O (MB/s, busy %, I/O pressure, processes stuck on the disk) and, for a full disk, the biggest
folders on it (`du`, low priority, 60 s max). Streaming alerts get the disk I/O part too.

**🚨 Hermes jumps in by itself.** A light watcher in the bot (no AI, no SSH; reads `/proc`,
the kernel's temperature and `get_throttled` files, `statvfs` for disk space and the Docker socket for
container state, once a minute, without starting a program; `vcgencmd` only where those files are
missing, `df` only for drives on the media PC) and the existing alerts hand problems to Hermes.
It investigates read-only, then tells you the cause and what it suggests; a fix still needs ✅.
Each one can be switched off in `/alerts`:

| Alert | When |
|---|---|
| 🤖 Hermes: crashes | a container crashes/restarts or is OOM-killed, `/diag` finds one stopped, or Plex stops |
| 🤖 Hermes: storage | a drive or pool is missing or unreadable, a disk is ≥ 92 % full (or the disk-full / mount alerts fire), Plex/Jellyfin can't see part of `/storage` |
| 🤖 Hermes: CPU/RAM/heat | load above cores × 1.5, RAM under 8 %, or above 75 °C for 3 minutes; throttling or under-voltage |
| 🤖 Hermes: streaming/VPN | `/stream` warnings (buffering risk, converting) and VPN guard problems |
| 🤖 Hermes: media naming | after the auto-renamer: the bot checks each name against the Plex/Jellyfin rules (`Show/Season NN/… SxxEyy …`, `Movie (Year)/Movie (Year).ext`), Hermes tells you ✅ or which files won't be picked up |

The same problem is sent at most once an hour (`HERMES_COOLDOWN_MIN`), one investigation at a time.
The 🤖 switches are separate from your normal alerts: you can have both, only yours, or only Hermes.
**🤖 Hermes replaces plain alerts** (on by default): for `/diag`, VPN, stream, Plex↔storage and the
disk/mount/Plex alerts, you get Hermes's report *instead of* the plain message (with the same
buttons). If the PC is off, or Hermes fails midway, the plain alert is sent as before. A VPN leak
always gets the plain alert at once. Turn it off to get both.

Before asking Hermes, the bot collects the data itself (snapshot, top processes, `docker stats`,
`df`/mounts/kernel log, the container's logs), because the 8B model reads data well but is
unreliable at choosing which checks to run. Snooze (`/snooze`) pauses it.
When the PC is off, Hermes stays quiet and only the normal alerts come. Turn the watcher off
entirely with `HERMES_WATCH=off`. Thresholds: `HERMES_LOAD_FACTOR`, `HERMES_MEM_MIN_PCT`,
`HERMES_TEMP_MAX`, `HERMES_DISK_MAX`, `HERMES_DISK_PATHS`. While Grafana sends its alerts (`ALERTS_VIA_GRAFANA`),
the watch skips load, RAM, heat and disk use and keeps under-voltage, crashes and OOM kills.

**Setup on the PC** (once): kagent's API listens only inside minikube, so forward it to the LAN with a
user service, and let only the Pi in through the firewall:

```bash
mkdir -p ~/.config/systemd/user
cat > ~/.config/systemd/user/hermes-a2a.service <<'UNIT'
[Unit]
Description=Expose kagent A2A (Hermes) to the Pi
After=default.target
[Service]
ExecStart=%h/.local/bin/kubectl port-forward --address 0.0.0.0 -n kagent svc/kagent-controller 8083:8083
Restart=always
RestartSec=10
[Install]
WantedBy=default.target
UNIT
systemctl --user daemon-reload && systemctl --user enable --now hermes-a2a
sudo ufw allow from <PI_IP> to any port 8083 proto tcp   # default incoming policy must be deny
```

kagent's API has no login, so the firewall rule is what keeps others on the LAN out. Give the PC a
fixed IP (DHCP reservation in the router).

**Setup on the Pi:** in `.env`, set `HERMES_URL=http://<PC_IP>:8083`, then `/fix` → Restart.
When the PC is off, `/hermes` answers "Hermes offline" and everything else keeps working.

Settings (`.env`): `HERMES_URL`, `HERMES_AGENT` (the ops agent, `kagent/hermes`: the default, and
always the one for automatic alerts; `/hermes status` picks another for your messages), `HERMES_OLLAMA_URL` (Ollama for `/hermes status`; default `LOCAL_AI_URL`, else
`HERMES_URL`'s host on port 11434), `HERMES_TIMEOUT` (seconds
per turn, default 600), `HERMES_ALERT_TIMEOUT` (how long an automatic alert waits for Hermes
before the plain alert goes out instead, default 180), `HERMES_JOB_MAX_MIN` / `HERMES_JOB_PING_MIN` /
`HERMES_JOB_RESUME_MIN` / `HERMES_JOBS_DIR` / `HERMES_JOBS_KEEP` (jobs, see above). If Hermes is still busy with another alert,
the new one goes out as a plain alert right away instead of waiting in line.

</details>

## 14) OpenAI Codex (`/codex`, `/co`) and AI usage (`/usage`)

`/codex` (`/co`) works like `/claude`; `/usage` shows both plans' limits.

<details>
<summary><b>Details</b></summary>

Codex works next to Claude, the same way: 🟠 is Claude (`/claude`, `/cl`, `/c`), 🟢 is Codex
(`/codex`, `/co`). Both work in the repo on the Pi, owner-only.

| Command | Does |
|---|---|
| `/co <task>` | Codex does it, with live progress (commands ✅/❌, files changed), its answer, ⏹ Stop and 📜 Log buttons. Next `/co` continues the same conversation. |
| `/co` | chat mode on/off: plain text goes to Codex (turns Claude's chat mode off, and the other way round) |
| `/co new` · `stop` · `status` · `log` | fresh conversation · stop the task · login/version/sandbox · every step with output |
| `/usage` | both: 🟠 Claude tokens today / 7 days (bot + Claude Code in a terminal, from `~/.claude` transcripts) and the bot's runs + cost; 🟢 Codex **plan limits** (5-hour and weekly windows: % used, when they reset), plan, credits, tokens |
| `/claude usage`, `/co usage` | just one of them |

**Safety.** Codex can't ask "Allow?" from Telegram the way Claude does, so it runs in a **sandbox**:
`CODEX_SANDBOX=workspace-write` (default) lets it edit files in the repo and run commands there, with
no network and no writes anywhere else. `read-only` only looks. `danger-full-access` removes the
sandbox: don't.

**Plan limits.** Codex reports its own limits (`codex app-server` → `account/rateLimits/read`), when
it's logged in with a ChatGPT plan. Claude has no API for its 5-hour / weekly limits: `/usage` links
to claude.ai/settings/usage for those, and shows tokens and cost instead.

**Setup (once, on the Pi, as the bot's user, not with sudo):**
```bash
bash ~/homelab-as-code/scripts/gsbot/install-codex.sh
```
It installs Node.js if needed (asks sudo once), installs the Codex CLI into `~/.local`, and logs in with
**your ChatGPT account** (`codex login --device-auth`: open the link it prints on your phone or PC and
type the code). With an OpenAI API key instead: `install-codex.sh --api-key` (billed per token; no
plan limits then). Then in Telegram: `/fix` → Restart, `/co status`, `/co say hi`.

Settings (`.env`, all optional): `CODEX_BIN`, `CODEX_CWD`, `CODEX_SANDBOX`, `CODEX_MODEL`,
`CODEX_TIMEOUT_MIN` (30). State: `codex_sessions.json`, `ai_usage.json` (git-ignored).

</details>

## 15) The alerts screen (`/alerts`)

`/alerts`: every alert, what it watches, when it last fired, and its history.

<details>
<summary><b>Details</b></summary>

One screen for every alert the bot can send (also 🔔 in `/menu`):

- **Header:** snoozed or not, how many alerts in the last 24 h and 7 days, and the latest one.
- **📬 Your subscriptions:** the alerts you switch on/off, grouped (💾 Storage, 🎬 Media,
  🚦 Availability, 🤖 Hermes, 🚀 Updates). Each shows what it watches (disk thresholds, which paths), ✅/⬜,
  when it last fired and how often this week. Tap the buttons to switch one, or all on/off.
  A row Grafana sends now says so (📈, see `ALERTS_VIA_GRAFANA`).
- **🛰 Automatic watchers:** the checks that always message you, with on/off, how often they check
  (from `.env`), when they last fired, and the command for details: 🩺 auto-diagnose (`/diag`),
  🛡 VPN guard (`/vpn`), 🧱 Pi-hole guard (`/dns`), 🎬 streams (`/stream`), 📡 download monitor (`/downloads`),
  🧩 Plex ↔ pools (`/mediacheck`), 🔭 followed shows (`/watchlist`), ✏️ auto-rename (`/rename`),
  🔑 key expiry (`/keys check`), 🐞 bot errors (`/fix`).
- **📜 History:** the last 20 alerts from all of them, newest first, filterable by source.
  `alert_log.py` keeps 14 days in `alert_history.json` (git-ignored). The history starts when this
  version runs: older alerts weren't recorded.
- **⏸ Snooze** and 🔄 Refresh.

Every alert source records into the history where it detects or sends something (`alert_log.note`),
also when Hermes takes over the alert. A new alert source: call `alert_log.note("<source>", text)`
and add it to `watchers()` in `alerts_view.py`.

</details>

## 16) The PC: switch Windows / Omarchy (`/pc`)

`/pc`: see which OS the PC runs, reboot into the other one, restart or shut down.

<details>
<summary><b>Details</b></summary>

`/pc` shows which OS the dual-boot PC is running, by the name each OS reports about itself (🐧 Omarchy, 🪟 Windows 11 Pro; remembered in `pc_state.json` for when that OS is off), with buttons: **🔁 Reboot into the other OS**,
**♻️ Restart**, **⏻ Shut down** (each asks ✅ first). On Windows it also shows WSL's state and offers
**▶️ Start Hermes WSL**, **♻️ Restart WSL**, or **⏻ Stop WSL**. After a reboot the bot tells you which OS came up.
When the PC is off it says so: turn it on and it starts your default OS.

"Reboot into the other OS" sets the firmware's one-time boot choice (UEFI `BootNext`: `efibootmgr` on
Omarchy, `bcdedit /set {fwbootmgr} bootsequence` on Windows), so the normal boot order stays as it is.

**Set up once on each OS** (details and how it's locked down: [`pc/README.md`](../../pc/README.md)):

```bash
sudo bash pc/install-linux.sh                                   # on Omarchy
```
```powershell
powershell -ExecutionPolicy Bypass -File pc\install-windows.ps1  # on Windows, PowerShell as Administrator
```

They make the bot's SSH key on the Pi (`~/.ssh/pc_power_ed25519`), allow it on the PC for one program
only (`pc-power`, which accepts `status`, `wsl-start`, `wsl-stop`, `wsl-restart`, `reboot-linux`,
`reboot-windows`, `reboot`, `shutdown`) and only
from the Pi's address, and pin each OS's SSH host key on the Pi (`~/.ssh/pc_known_hosts`). Omarchy
answers on port 22, Windows on 2222 (same address). Nothing to add to `.env`.

</details>

## 17) Tests on the Pi for every bot PR

Every bot PR also runs its tests on the Pi itself, through a boxed-in GitHub Actions runner.

<details>
<summary><b>Details</b></summary>

Every PR that touches `scripts/gsbot/` runs the bot's tests twice: on GitHub's machines (`bot-check.yml`)
and **on the Pi itself** (`bot-pi-test.yml`), with the live bot's Python and exact library versions.

The Pi runs a GitHub Actions runner that connects **out** to github.com over HTTPS and picks up jobs, so
there are no open ports, router rules or tunnels. Set it up once, on the Pi, from the repo folder:

```bash
sudo bash scripts/ci/install-pi-runner.sh
```

It asks for a one-time token: GitHub → the repo → Settings → Actions → Runners → **New self-hosted
runner** → the value after `--token`. The runner is its own user (`ghrunner`): no sudo, no Docker, no
access to your home folder, so it never sees `.env` or the bot's state, and it never touches the live
bot. PRs from forks and any other workflow are refused by a root-owned hook on the runner (`/etc/gsbot-ci/job-started.sh`), not by the workflow file a PR could edit. After upgrading the bot's libraries: `sudo bash scripts/ci/install-pi-runner.sh --refresh`. The same runner also runs the scripts tests and picc's tests, and while the PC is away a PR's `helm`, `terraform` and `compile` checks; the AI review gate has its own Pi runner (README → "PR tests on the Pi").
Undo: `--remove`.

</details>

## 17b) Demo mode (`/demo`)

`/demo` shows every screen with made-up data, to show the bot to others.

<details>
<summary><b>Details</b></summary>

Show the bot to other people without showing your real data. `/demo` (or 🔔 Alerts & help → 🎭 Demo mode
in `/menu`) turns demo mode on for this chat; `/demo` again, or ❌ Exit demo, turns it off.

While it is on, every screen shows made-up data: the containers, qBittorrent downloads, a
`/dl` search with the 🧠 AI pick, Sonarr / Radarr / Bazarr / Jackett, Plex and Jellyfin
(who's watching, libraries), the VPN, Pi-hole (`/dns`), followed shows, alerts, `/diag`, and a sample Hermes fix.
The usual commands (`/status`, `/downloads`, `/dl dune`, `/vpn uk`…), the bottom keyboard and
the `/menu` buttons all work. Buttons that change things (pause a torrent, restart a container,
change VPN country, download a result) only change the demo's own state.

Demo mode never touches the real Pi:
- a gate in `demo.py` runs before every other handler and answers everything itself, so no real
  handler runs. Commands without a demo screen (`/claude`, `/ai`, `/pc`…) reply "not part of the demo".
- alerts the bot sends on its own (disk full, new episode, outside stream…) are held back while
  the demo runs and delivered when it ends, so real data doesn't pop up mid-demo. Background
  edits to older messages (e.g. a live `/downloads` view) are dropped meanwhile.
- it is in memory only: restarting the bot ends the demo.

</details>

## 18) Keys and API logs (`/keys`, `/apilogs`)

`/keys` checks every key and token without ever showing one; `/apilogs` lists the APIs the bot calls and which fail.

<details>
<summary><b>Details</b></summary>

Owner-only. Nothing here ever shows, logs or sends a key's value: not the key, not part of it, not its length.

### 🔑 `/keys`

`keys_inventory.json` lists every API key, token, password and SSH key the setup uses: which machine
it is on (Pi, PC/Hermes cluster, GitHub Actions), where (env file + variable, file, `~/.ssh/…`,
Kubernetes Secret, GitHub secret), what uses it, how to get a new one, and how often to rotate it.
It holds names and places only, so it is in git. `/keys` checks each one on the Pi:

| Icon | Means |
|---|---|
| 🟢 | set; shows a fingerprint (`fp 3b022cef`) and since when it has this value |
| 🟡 | rotate due (older than `rotate_days`), expires within 14 days, or its file isn't `chmod 600` |
| 🔴 | required but missing, expired, refused by its service (`keys_alert.py`), or a private SSH key readable by others |
| ⚪ | optional and not set up |
| 📍 | lives on another machine (PC, GitHub) |

- **fp** is HMAC-SHA256 of the value with a random salt that stays on the Pi (`keys_state.json`,
  git-ignored), first 8 characters. It changes when the key changes, so `/keys <id>` can say "last
  changed 2026-11-02". It can't be turned back into the key or checked against a guess anywhere else.
- **SSH keys**: type, `SHA256:` fingerprint and comment (public information, what `ssh-keygen -l` prints).
  🚪 lists who can SSH into the Pi (`~/.ssh/authorized_keys`, fingerprints only).
- **❓ Not in the inventory**: a `*_API_KEY` / `*_TOKEN` / `*_PASS` / `*_SECRET` line in a known env
  file, or a private key in `~/.ssh`, that the inventory doesn't list. Add it to `keys_inventory.json`.
  A test fails if a `.env.example` gets such a line without an inventory entry.
- **Expiry**: GitHub fine-grained tokens and Claude's `setup-token` expire. `/keys expire github_issues 2027-03-01`
  (or `off`) stores the date in `keys_local.json` (git-ignored), with the key's fingerprint: once the key
  changes, that date no longer counts (it was the old key's). GitHub tokens set on the Pi need no date:
  GitHub tells the bot (below).
- **🐙 GitHub secrets**: names and last update of the repo's Actions secrets (GitHub never returns values).
  Needs `GITHUB_TOKEN` with **Secrets: Read** besides Issues; without it the button says so.
- `/keys <id>`: one key's details. Ids are in `/keys`.

On the PC (WSL) the same script checks the cluster's Secrets with `kubectl` (created date, fingerprint)
and the Hermes SSH key, and Hermes can run it over SSH on the Pi:

```bash
python3 scripts/gsbot/keys_view.py --host pc           # on the PC
python3 scripts/gsbot/keys_view.py --github            # + GitHub secrets (GITHUB_TOKEN set)
python3 scripts/gsbot/keys_view.py github_issues       # one key
```

New key? Add a line to `keys_inventory.json` (never the value) and a `.env.example` line with an empty value.

### 🔔 Key expiry alerts (`keys_alert.py`)

Once a day (9:00 Pi time, `KEYS_ALERT_HOUR`) and a few minutes after the bot starts, the bot checks
every key and sends **one message** when something reaches a new step:

| Step | Message |
|---|---|
| 14, 7, 3 and 1 days before (`KEYS_ALERT_DAYS`) | 🟡 / 🟠 expires in N days, with the variable and file it lives in |
| the day itself | 🟠 expires today |
| expired | 🔴 expired, repeated every 3 days until replaced (`KEYS_ALERT_REPEAT_DAYS`) |
| stopped working | 🔴 its service refuses it, repeated every 3 days |
| fixed | ✅ fine again (once) |

Where the dates come from:

- **GitHub tokens on the Pi** (`GITHUB_TOKEN`, `GHR_GITHUB_TOKEN`): read by themselves. One call to
  `api.github.com/rate_limit` (free, not counted) returns the token's end date in the
  `GitHub-Authentication-Token-Expiration` header. A token with no end date has none.
- **Everything else** (GitHub Actions secrets such as `PUBLIC_REPO_TOKEN` and `PR_UPDATE_TOKEN`, the
  PC's cluster tokens, Claude's `setup-token`, …): no service tells its date, so set it once with
  `/keys expire <id> YYYY-MM-DD`. Ids are in `/keys`; `/keys check` lists the keys marked `can_expire`
  in the inventory whose date it doesn't know yet.
- **Stopped working**: keys with a `probe` in `keys_inventory.json` get one read-only sign-in call a day
  (GitHub, Anthropic `/v1/models`, Plex `plex.tv/api/v2/user`, TMDb `/configuration`). Only "refused"
  (401, or 403 at Anthropic) counts; no internet or a timeout says nothing. `KEYS_ALERT_PROBE=off`
  keeps the dates, skips these calls and forgets old "stopped working" results. A key taken out of
  `.env` loses its result too.

`/keys check` (or 🔔 **Expiry check** in `/keys`) runs it now and lists every key with a date, soonest
first; it sends no alert. Off: 🎛 `/features` → 🔑 **Key expiry alerts** (or `KEYS_ALERT=off`). What it
found and sent is in `keys_alert_state.json` (git-ignored, `chmod 600`): ids, dates, fingerprints, never a value.

### 📒 `/apilogs`

The bot counts every web API call it makes through Python's urllib (Jackett, qBittorrent, Plex,
Jellyfin, TMDb, Anthropic, GitHub, Ollama, Hermes): per service and day, calls, errors, time and HTTP codes,
plus the last 300 calls and 150 errors with their path. `/apilogs` shows today / 7 days per service,
which one is failing right now (🔴) or failed in the last day (🟡), and the slowest. Buttons:
❌ Errors · 🕘 Recent · 🔑 Keys. `/apilogs plex` shows one service.

Not kept: query strings (where Plex / Jackett / TMDb keys go), bodies, headers, `user:password@` in URLs,
and any value of a `*_KEY` / `*_TOKEN` / `*_PASS` setting (replaced by `***`, also in error messages).
Long token-like path parts become `***` too. Telegram's own traffic (httpx) and the `claude` / `codex`
CLIs are not counted: `/usage` covers those. Kept 30 days in `api_log.json` (git-ignored).

</details>

## 19) Speed tests (`/speedtest`)

`/speedtest` measures the home line and the VPN; `/speedtest device` measures your phone or TV to the Pi;
`/speedtest offsite` gives a speedtest.net result link of the offsite box that ends in a number.

<details>
<summary><b>Details</b></summary>

Streams stutter and you don't know why? Two tests, both only when you ask (no timer, so no CPU
the rest of the time). Buttons: 🛡 VPN & network → 📶 Speed test / 📱 Device speed test.

**`/speedtest`: the internet, two ways**

- 🏠 **Home line:** straight out from where Plex/Jellyfin run (the Pi, or the media PC when
  `MEDIA_HOST` is set). Its **upload** is the most that viewers outside your home can get.
- 🛡 **Through the VPN:** from inside gluetun's network (the qBittorrent container), the way
  downloads go. It also checks that the VPN test leaves with a different IP than your home line.
- Each one: ping, then download and upload with 4 connections side by side, at most 8 seconds
  each, against Cloudflare's speed test servers (`speed.cloudflare.com`) with `curl`. Nothing to
  install: the Pi has curl, and so does the linuxserver qBittorrent image. (If that container ever
  has no curl, a throwaway `curlimages/curl` container on gluetun's network is used instead.)
- The result says roughly how many 1080p (~10 Mbit/s) or 4K (~40 Mbit/s) streams your upload carries,
  how much qBittorrent was using meanwhile, and suggests a new `STREAM_UPLOAD_MBPS` when `/stream`'s
  figure is more than 25% off.
- Someone watching? It asks first (▶️ Test anyway / ✖️ Cancel): a test fills the line for about
  40 seconds. A whole test uses at most about 600 MB of data (250 MB down and 48 MB up per path),
  less on slower lines, since each direction stops after 8 seconds.

**`/speedtest device`: your phone, laptop or TV to the Pi**

At home, streams don't touch the internet, so a stutter there is usually Wi-Fi. The bot opens a small
web page on the Pi (port `SPEEDTEST_PORT`, 8765) for `SPEEDTEST_DEVICE_MINUTES` (10) and sends you its
link. Open it on the device you watch on, while it's on your home network: it measures
**Pi → device** (what a stream uses), device → Pi and ping, shows the result there and sends it to you
in Telegram. Test as many devices as you like while it's open; ⏹ closes it early. The link has a
random part, so nobody can guess it, and the port is closed again afterwards.

- No page? The Pi's firewall may block the port. With UFW:
  `sudo ufw allow from 192.168.0.0/16 to any port 8765 proto tcp` (your home network's range).
  The bot reminds you if no device has opened the page after 2 minutes.
- With `MEDIA_HOST` set, the page measures the Pi, not the media PC.
- From outside your home the page isn't reachable (nothing is opened to the internet). For outside
  viewers, the home line's upload from `/speedtest` is the number that counts.

**`/speedtest offsite`: a speedtest.net link of the offsite box** (`offsite_speed.py`)

Some tracker sign-up forms want a speedtest.net result of your offsite box and refuse the
`speedtest.net/result/c/<long code>` links that Ookla's own command-line tool gives. This test gives
`https://www.speedtest.net/result/<number>` (and the same with `.png` for a picture of it).
Buttons: 🛡 VPN & network → ☁️ Offsite box speed test, or ☁️ Offsite box link under a `/speedtest` result
(shown only when the offsite box's SSH login is set up). It asks first (☁️ Run it / ✖️ Cancel), since the
test fills the offsite box's line for about a minute.

- It logs in over the offsite box sync's SSH login (`scripts/offsite/offsite.env`), makes a temporary
  folder there, downloads `speedtest.py` from sivel/speedtest-cli v2.1.3 on GitHub, checks its SHA-256
  against the copy pinned in `offsite_speed.py` (a changed file is never run), runs one test with
  `--share` and deletes the folder. Nothing is installed or left behind, and no licence is accepted.
- The speeds come from a Python test, so on a very fast offsite box they come out lower than Ookla's own
  app shows. The link is a real speedtest.net result all the same.
- Links of the `/result/i/<number>` kind seem to come only from the Speedtest phone app; no
  command-line tool we know of makes one.
- Setting: `OFFSITE_SPEEDTEST_SECONDS` (180), the time limit on the offsite box.

**CPU:** nothing while idle. During an internet test, curl uses part of one core for about
40 seconds. The device page uses Python's built-in web server and sends plain zeros: well under a
second of CPU per test.

Settings (`.env`, all optional): `SPEEDTEST_STREAMS` (4), `SPEEDTEST_SECONDS` (8),
`SPEEDTEST_UP_MB` (12 per connection), `SPEEDTEST_PORT` (8765), `SPEEDTEST_HOST` (address in the
device link, default the Pi's LAN IP), `SPEEDTEST_DEVICE_MINUTES` (10).

</details>

## 20) Downloads from outside the bot (`/librarysort`)

`/librarysort` moves videos added outside the bot into the library so Plex and Jellyfin see them.

<details>
<summary><b>Details</b></summary>

The bot saves what it downloads straight into the library (`QBIT_MOVIES_PATH` /
`QBIT_SHOWS_PATH`, which are `/storage/movies` and `/storage/shows`). A torrent added any other
way, from qBittorrent's web UI, a `.torrent` file or another app, goes to qBittorrent's default
folder, `/downloads` (`/mnt/HDD/downloads` on the Pi). Plex and Jellyfin don't mount that folder,
so those videos never showed up and couldn't be played.

Every `LIBRARY_SORT_INTERVAL` (10 minutes) the bot asks qBittorrent for its torrents and moves each
one that holds a video and sits outside the library into 🎬 Movies or 📺 Shows (a name with
`S01E02` or "Season 1" is a show). qBittorrent does the move itself (`setLocation`), so the torrent
keeps seeding. It moves a torrent as soon as its file list is known, so the rest downloads straight
into the library (unfinished files are named `.!qB` meanwhile, see section 21, so Plex and Jellyfin
don't try to play them; with `BROKEN_QBIT_EXT=0` it waits until the torrent is complete). When a
moved torrent is complete, the bot asks Plex to scan its folder.

- **Left alone:** the bot's own torrents, Sonarr's and Radarr's categories (they import their own,
  `LIBRARY_SORT_SKIP_CATEGORIES`), anything already under `/storage` (`LIBRARY_SORT_KEEP_PATHS`),
  torrents without a video of at least `LIBRARY_SORT_MIN_MB`, and torrents you tag
  `no-library` in qBittorrent.
- **Once per torrent:** move one back by hand and it stays there.
- **Wrong guess?** The message after each move has a button per torrent to switch Movies ↔ Shows.
- **Disk space:** a move is skipped (and you're told) when the library drive would have less than
  2 GB left.
- **Off on purpose:** while the Pi's qBittorrent is parked in `/schedule` (`qbittorrent=manual`), no rounds run.
- `/librarysort` (📺 Watch → 📂 Library sort) shows the last moves and has 🔄 Check now.
- `LIBRARY_SORT=0` turns it off.

**CPU:** one qBittorrent API call every 10 minutes, plus a file list for each new torrent. No disk
scans. Moving a torrent that already finished downloading copies it from the HDD to the pool once
(qBittorrent does that), at most `LIBRARY_SORT_MAX` (5) per round.

</details>

## 21) Broken videos (`/brokenfiles`)

`/brokenfiles` finds videos that are empty at the start (unfinished downloads) and offers a re-check or re-download.

<details>
<summary><b>Details</b></summary>

Jellyfin's log says `0x00 at pos 0 … EBML header parsing failed` (Plex: the file won't play) when a
video's first bytes are empty. Here that comes from downloads that sit in the library before they're
finished: qBittorrent makes each file at full size first and fills it in piece by piece, so until
the first piece arrives the file is empty data with a video name.

- **Prevent:** the bot keeps qBittorrent's *Append .!qB extension to incomplete files* on
  (`BROKEN_QBIT_EXT=1`, checked 20 s after the bot starts and on every pass). Unfinished files are
  `name.mkv.!qB`, which Plex and Jellyfin skip; qBittorrent renames each one when it's complete.
- **Find (new downloads, automatic):** every `BROKEN_CHECK_INTERVAL` (30 minutes) one low-priority pass
  (`nice`, `ionice`) reads the first 16 KiB of each video in `BROKEN_ROOTS` (`/storage/shows`,
  `/storage/movies`, on the media machine when `MEDIA_HOST` is set) that is new or changed since the last
  pass. It doesn't walk the library: it takes those videos from the 5-minute new-video scan's list
  (`VIDEO_SNAPSHOT_FILE`). Files already known broken are read again each pass. If that list is missing,
  unreadable or its scan hasn't run for 3 × `VIDEO_CHECK_INTERVAL` (the video scan is off or failing; the list
  is only rewritten when it changes, so an unchanged one counts), the pass only
  re-reads the known broken files and the log and `/brokenfiles` say why; new videos are read once the
  list is back.
- **Find (whole library, on demand):** 🔍 Check the whole library in `/brokenfiles` walks `BROKEN_ROOTS`
  and reads the start of every video. `BROKEN_FULL_SCAN_HOURS=N` also does that every N hours
  (default `0` = only when you tap it).
- **Heal:** a file its torrent is still downloading fills in by itself. A file its torrent calls
  complete gets a qBittorrent re-check (then the torrent is started), which finds the empty pieces and
  downloads them again; nothing is deleted, at most once per torrent per 12 h
  (`BROKEN_AUTO_RECHECK=0` only reports). A file qBittorrent doesn't have but Sonarr or Radarr does
  gets a 🗑 Re-download button: after you confirm, Sonarr/Radarr deletes that one file and searches
  again. Anything else is listed with its name.
- While the Pi's qBittorrent is off on purpose (`/schedule`), it isn't asked. A broken file found then is
  reported as such, and looked at, re-checked and reported again once qBittorrent is back.
- When a broken file reads fine again, Jellyfin rescans (`JELLYFIN_API_KEY`) and Plex scans its folder.
- One message when new broken files turn up. `/brokenfiles` (📺 Watch → 🩹 Broken files) lists them,
  says when the whole library was last checked, and has 🔍 Check the whole library. `BROKEN_CHECK=0`
  turns the check off.

**CPU:** no directory walk on its own, 16 KiB per new or broken file every 30 minutes.

</details>

## 21b) Clean-up (`/clean`)

`/clean` (📺 Watch → 🧹 Clean-up) finds duplicate videos, junk files, site tags in file and folder names
(`www.UIndex.com - …`), shows split across more than one folder and public torrents on the offsite box, and
shows PrivIndex stats. You see each list first; nothing changes until you tap **Yes, delete**,
**Yes, rename** or **Yes, join**. A Yes acts only on what its own question listed, once: after
🔄 Refresh or 🔄 Look again an older question's Yes (or 🔁) changes nothing and asks you to run the check
again. One exception: a file Sonarr or
Radarr has just imported loses its site tag on its own, a minute or so after the import. `/clean` lists the
latest clean-ups, from either way, under **🕘 Recent clean-ups**.

<details>
<summary><b>Details</b></summary>

- **🔍 Duplicates, junk, names, split shows:** one low-priority walk (`nice`, `ionice`; names and sizes only, no file is read)
  of `CLEAN_ROOTS` (default `BROKEN_ROOTS`, then `/storage/shows`, `/storage/movies`), on the media machine when
  `MEDIA_HOST` is set. Hidden folders (`.offsite-incoming`, …) are skipped.
  - Duplicates: the same episode (show + `SxxEyy`) or movie (title + year) more than once. The biggest
    copy stays (same size: the one Sonarr/Radarr track, then one in their show or movie folder, then the newest). Before anything is deleted the bot
    lists every pair, what stays and what goes, six to a page, with a 🔁 button per pair to keep another copy
    instead. A copy Sonarr/Radarr track is deleted through them, and they rescan that folder after: they take the kept
    copy when it is in their show or movie folder (if it isn't, Radarr is pointed at the kept movie's folder;
    a Sonarr episode kept outside its show's folder: 🔁 that pair). A copy
    still in the Pi's qBittorrent, or a hard link, is only listed; the summary adds how much those torrent
    copies hold. Copies with one file name show their folders. A file reached by two paths (overlapping roots)
    counts once. Extras folders, `cd1`/`part2` and different years never count as the same. Sonarr/Radarr
    paths match whether they keep the library as `/shows` or as `/storage/shows`.
  - Junk: samples, `.exe` `.lnk` `.url` `.bat` `.cmd` `.scr`, `.!qB` parts older than 2 days that no torrent
    on the Pi owns, and empty folders. A Sonarr/Radarr show or movie folder is never removed.
  - Split shows: Jellyfin makes one show per top folder of Shows, so a season pack saved as its own folder
    (`Lioness.S02.1080p…` next to `Special Ops - Lioness (2023)`) is a second box (Plex joins them by its own
    match). Found by Jellyfin's ids (TVDB/TMDB/IMDb, `JELLYFIN_API_KEY`) and by name; 📂 Join split shows moves
    each extra folder into the show's main folder (Sonarr's, else the cleanest name) after Yes: a season pack
    as a subfolder (Jellyfin reads `S02` in its name), a show folder's seasons merged in. A torrent in the Pi's
    qBittorrent is moved by it (keeps seeding), the rest on the drive; nothing is overwritten, a name already
    there stays where it was. Left alone: two Sonarr shows, several downloads in one folder, the Pi's
    qBittorrent off. The join is remembered in `show_folders_state.json`, and new downloads (the renamer's
    show folders, the offsite box sync's show grabs) go into the show's existing folder (`showfolders.py`).
    A show of another year with the same title keeps its own folder.
  - A delete only removes files still the size they were in the list; Plex and Jellyfin rescan after.
  - Site tags: files and folders whose names carry `www.UIndex.com -`, `[uindex]`, `[EZTVx.to]`, `【…】` and the
    like (the renamer's `strip_site_tags`) are listed by their new name with only the part that changes
    (`✂️ [eztv.io] → removed`), in up to three sections:
    - **☁️ Remote:** copies the offsite box sync made on the Pi (its state file). Renamed on the drive, and the
      sync's record of the copy is moved to the new name, under the sync's own lock (while a sync runs, those
      wait: try again in a minute). Not shown when the offsite box isn't set up or is off in 🎛 Features.
    - **🖥 Local:** files in a torrent of the Pi's qBittorrent, renamed through qBittorrent so it keeps seeding
      (only a torrent whose own file list holds it counts). Not shown while the Pi's qBittorrent is off or not
      answering (`qbittorrent=manual` in /schedule): it is left out, and its files count as plain library files.
    - **📚 Library:** the rest. One in a Sonarr/Radarr folder is renamed on the drive, then Sonarr/Radarr rescan
      that show or movie.
    **✏️ Fix names** renames them in place, deepest first. Sonarr/Radarr's own show and movie folders, a
    torrent's download folder, a folder that holds torrent files or offsite box copies, and a name another rename
    would take are left as they are.
- **🏷 Site tags on new imports (no tap):** the bot already reads Sonarr/Radarr's history every minute for
  🍿 Ready to watch. Each newly imported file whose name has a site tag (`www.UIndex.org - Dune.2021.mkv`) is
  renamed like ✏️ Fix names does it (inside a torrent through qBittorrent, else on the drive), together with the
  files next to it that start with its name (subtitles, `.nfo`). Then Sonarr/Radarr rescan that show or movie,
  Plex and Jellyfin look again, and the ready-to-watch message follows the new name. A file outside a
  Sonarr/Radarr folder, or any file while Sonarr/Radarr can't be asked, is left as it is and listed in
  🕘 Recent clean-ups. Needs 🍿 Ready-to-watch messages on (`READY_WATCH`). Off: 🎛 Features →
  🏷 Clean names on import (`CLEAN_ON_IMPORT=off`). Names already in the library: 🔍 then ✏️ Fix names.
- **🕘 Recent clean-ups:** the last renames and deletes, on import or by your tap, newest first, with the
  files left as they are and why. Kept in `clean_state.json` next to the bot (`CLEAN_LOG_FILE`, git-ignored),
  last 100.
- **☁️ Public on offsite box:** every torrent the offsite box's qBittorrent shows is public (the same check as
  the offsite box sync: not private, real trackers, none PrivIndex/BookIndex/LocalIndex), marked ✅ on the Pi or not.
  Seed-only categories (`OFFSITE_SEED_ONLY`) aren't listed: the sync keeps them seeding.
  Delete all, or only those on the Pi, files included; each is checked again just before. Logged to the
  sync's `deletions.log`. The sync already removes public torrents by itself once the Pi has them
  (`OFFSITE_PUBLIC_DELETE`); this is for the rest.
- **🔐 PrivIndex:** read-only: each PrivIndex torrent's seeding time (time active while it
  downloads), downloaded and uploaded size, ratio, and totals. Nothing here deletes them.
- **🇩🇪 LocalIndex seeding rules:** read-only: which LocalIndex torrents are done with the site's rule (72 h, 168 h for a
  pack, or 1:1) and how long the others still have to go.

**CPU:** the walk runs only when you tap it, at the lowest priority. On import: nothing unless a new file's
name has a site tag; then one folder listing and the renames.
</details>

## 21c) Sync watch progress now (`/watchsync`)

`/watchsync` (📺 Watch → 🔁 Sync watched) copies watched state and resume points between Plex and
Jellyfin right away, instead of waiting for the next 30-minute pass of the `watchsync` container.

<details>
<summary><b>Details</b></summary>

- It restarts the `watchsync` container (the app runs a pass every time it starts), then edits its
  message when the pass ends: how long it took, what changed (the app's own "… as watched for …"
  lines, first 8 by name), any errors, and when the next automatic pass runs. 🔁 Sync again runs one
  more; 📜 Log shows the container's last 30 lines.
- A pass already running (the 30-minute one) is never cut off: the bot waits for it and reports it.
  Still running after `WATCHSYNC_WAIT` seconds (900)? It says so and offers 🔄 Start over.
- Watch sync not set up, stopped or paused: it says so and changes nothing (a stopped container may
  be off on purpose; `watchsync/setup.sh` or 🐳 Docker turn it back on).
- With `MEDIA_HOST` set, it runs Docker on the media PC, where Plex and Jellyfin are.

**CPU:** nothing until you tap it. While a pass you asked for runs, one `docker logs --since` every
`WATCHSYNC_POLL` seconds (10) that reads only the new lines. Settings: `WATCHSYNC_CONTAINER`,
`WATCHSYNC_POLL`, `WATCHSYNC_WAIT` (all optional, in `.env.example`).

</details>

## 22) Self-hosted GitHub runners (`/ghr`)

`/ghr` shows every self-hosted runner of the repo and how its last job went; tap one for the failed step's log.

<details>
<summary><b>Details</b></summary>

- **The list:** each runner with 🟢 idle, 🟠 busy or ⚪ offline, its labels, and its last job
  (✅ / ❌ / 🔄 running, workflow › job, branch or PR, how long ago). 🔄 Refresh reads GitHub again.
- **Tap a runner:** its latest job: workflow, branch or PR, when, how long it took. A failed job also shows
  which step failed, the FAIL / ERROR lines and the last 25 lines of that step's log.
  📄 **Step log (file)** sends the whole failed step as a text file, 🌐 **On GitHub** opens the job,
  and the runner's earlier jobs are buttons too.
- **Finding a runner's jobs:** GitHub has no "jobs of this runner" call, so the bot reads the newest
  25 workflow runs (`GHR_SCAN_RUNS`) and their jobs. A runner with nothing there is searched up to
  100 runs back when you tap it (`GHR_DEEP_RUNS`).
- **Secrets:** GitHub already shows the repo's secrets as `***` in logs. The bot also replaces every
  key / token / password value from its own `.env` and anything shaped like a GitHub or Telegram token.
  It only reads: it never changes a runner or re-runs a job.

**Token.** `GHR_GITHUB_TOKEN` in `scripts/gsbot/.env`, or `GITHUB_TOKEN` when that isn't set.
A fine-grained token for this repo needs **Administration: Read-only** (the runner list) and
**Actions: Read-only** (runs, jobs, logs). The `/fix` → Report token has only Issues, so either add
those two to it or make a second token for `GHR_GITHUB_TOKEN`. A classic token needs the `repo` scope.
Then /fix → Restart.

</details>

## 23) Switch features on and off (`/features`)

🧰 More tools → 🎛 Features. One screen, three parts. Tap a switch to flip it.

- 🤖 **Bot**: the offsite box, PrivIndex, Hermes, local AI, Claude, Codex, PC power, Discover, AV setup,
  ready-to-watch messages, stream priority, WhatsApp bot watch, update news, clean names on import and key expiry alerts. Off hides the feature's buttons (menu and
  Telegram's "/" list) and stops its background work. Example: offsite box off means new downloads go to the
  Pi, Downloads, `/clean`, `/status` and `/trtest` stop asking the offsite box, and 📤 Offsite box copies leaves the menu.
  Saved in `features.json` next to the bot (git-ignored, overrides the same switches in `.env`). The bot
  reads it when it starts, so tap ♻️ **Restart the bot to apply** after a change.
- 🧪 **CI**: the repo variables the pull-request workflows read: Codex review, ask Codex again after
  pushes, Codex and Claude reviewing on the Pi, answering Codex comments, docs PRs, docs auto-merge,
  docs-only merge, "PR needs you" messages, public docs PRs (to `homelab-as-code`), and
  `scripts/ci_switch.py`'s auto-switching. On removes the variable (every workflow's default is on), off
  sets it to `off`. Takes effect on the next workflow run, no restart.
  "GitHub's runners" and "Codex on GitHub" are switched by `ci_switch.py` on its own, so they are only shown.
- 🛠 **Away**: machines CI should leave alone for now (the repo variable `MAINTENANCE`). ⏸ **Pause NpuLaptop**
  (e.g. it is on a phone hotspot): the scripts check runs on the PC or the Pi instead. ⏸ **Pause PC**: jobs
  for the PC's runners are skipped (Dependabot's PRs wait for it). ⏸ **Pause Hermes**: the Hermes health
  check is skipped. Tap ▶️ **Use …** when the machine is back. Takes effect on the next workflow run;
  a job already running there is not moved.

<details><summary>Needs for the CI part</summary>

`gh` on the Pi, signed in as the user the bot runs as (`gh auth login`, the same sign-in
`scripts/ci_switch.py` uses). Without it the screen says so and still switches the bot part.
`.env`: `CI_SWITCH_REPO=owner/name` if the checkout's `origin` isn't the GitHub repo;
`FEATURES_FILE=` to keep the bot's switches somewhere else.

</details>

## 24) Root steps on the Pi and the PC (`/steps`)

Some merges need one step as root on the Pi, like restarting the deploy webhook or re-installing a
timer, or one on the PC: as root in WSL (Hermes) or as Administrator on Windows. The bot asks you
instead of you typing sudo or opening an admin PowerShell:

```
🔐 Root step for the Pi
Restart the deploy webhook so it runs its new code
Runs: systemctl restart pi-github-webhook
At: abc1234 (main) · first run
Undo: Nothing to undo: it only restarts the service
[▶️ Run]  [Not now]
[✅ I ran it myself]
```

▶️ **Run** runs that one step as root and edits the card to ✅ or ❌ with the last lines of output
(anything that looks like a secret is hidden). The full log stays on the Pi in `/var/log/pi-steps`.

- **When it asks:** after each deploy, for every step whose files changed since the last deploy it asked
  about (once per deploy; a deploy the bot missed, e.g. during a restart, is asked with the next one), and for
  every installer the merge changed (`scripts/install-*.sh`, `scripts/ci/install-*.sh`) that has no row
  in the list: that card runs `sudo bash <the file>` with no flags. Never asked this way:
  `install-pc-remote.sh` (prints a token) and the two gate sign-in installers.
  🧰 More tools → 🔐 Root steps (or `/steps`) is the overview.
- **The overview (`/steps`):** only what is still to do, grouped by machine (🍓 Pi, 🪟 Windows, 🐧 WSL,
  🎮 Omarchy, 🖐 Yours for by-hand steps and `.env` settings), each with a number, when it was asked, and
  a few words when it failed last time, didn't run, or was started and no result came back. Tap the number for its
  card. A step goes on the list before its message is sent, so one whose message couldn't go out
  (Telegram or the line was down) is still there, marked as not told. A step leaves the list by itself once it ran fine after it was asked, when nothing it installs
  changed since it last ran fine, or when the list no longer has it; the screen says once what it took
  off. A PC step asked before any PC was set up waits on each PC once they are. Below: one button per machine that opens that machine's steps, numbered, with each one's last
  run (✅ or ❌ and the date), to run any of them by hand. How to set up a PC that isn't set up for
  steps is said in that PC's menu.
- **Steps you run yourself:** run a Pi step with sudo (`sudo bash scripts/install-swap.sh`, the card's
  exact command, from the Pi's checkout) and its card turns ✅ within a minute, or as soon as you open `/steps`. It counts
  only if it ended with exit code 0 and the step hasn't changed since; a run that failed is said on the
  card, and the step stays. sudo itself keeps the record (`/var/log/pi-steps-by-hand.log`: your own sudo
  commands and their exit codes, which only you and root can read), set up by `scripts/install-pi-steps.sh`; the
  bot only looks whether that file grew. Not seen: the PCs, a root shell (`sudo -i`), and a script that
  calls sudo itself (`picc/install.sh --smart`). For those, tap **✅ I ran it myself** on the card.
- **Only these steps:** the list is `scripts/steps/steps.tsv` as committed on main, plus installers
  from the merged commit (never from an open PR). The list, the runner, this module and every
  `install*.sh` are owner-merge only, so a PR can't add a step or change an installer and have it merge
  by itself. Other scripts those call are reviewed like any code.
- **If main moves on** before you tap and the step changed, the card asks again instead of running.
  The card also says when a step's script changed since its last run.
- **`.env` settings** get a ✍️ card that says which line to add. The bot never edits `.env`.
- **PC steps** (🔐 *Root step in WSL on the gaming PC*, 🛡 *Administrator step on Windows on
  NpuLaptop*, 🔐 *Root step on Omarchy on the gaming PC*) come as one card per PC the step is for, and
  go to that PC over SSH with its own key, which can only start the step runner, and only from the
  Pi. If the PC is off, ▶️ Run wakes it (Wake-on-LAN) and waits up to 30 min. If it's in the other OS,
  the card says so and runs nothing: switch with `/pc` first. The PC's copy of the repo must be on
  main with no local edits; when it's behind, it runs `pc/auto-update.sh` once first. Logs:
  `C:\ProgramData\pc-steps\logs` (Windows) and `/var/log/pc-steps` (WSL, Omarchy).
- **🖐 Steps for you** (host `manual`): a PC script that a tap can't run (it restarts SSH, needs a
  token or runs as you) gets a card that says what to run and where, with ✅ Done. Every PC
  installer has a row, a step or a manual one (a test fails the PR otherwise).

<details><summary>Set up once</summary>

On the Pi, in the repo: `sudo bash scripts/install-pi-steps.sh` (`--status` shows it, `--remove`
takes it away). It adds a root service that listens on `/run/pi-steps.sock`, which only the bot's
user can open. Until then the card says it isn't installed. `.env`: `ROOT_STEPS=off` stops the asks
after deploys (`/steps` still works); `PI_STEPS_SOCK=` for another socket path. How the runner
checks each request: `scripts/steps/README.md`.

On each PC, once. Windows (and its WSL): PowerShell as Administrator, in the repo folder of the WSL
copy: `powershell -ExecutionPolicy Bypass -File pc\install-pc-steps.ps1 -Name gaming` (or
`-Name pad` on NpuLaptop; `-Status`, `-Remove`). Omarchy on the gaming PC:
`sudo bash pc/install-pc-steps.sh --name gaming`. Each makes that PC's own key on the Pi
for that OS (`~/.ssh/pc_steps_<pc>_<windows|linux>_ed25519`), pins its host key, writes its line in `~/.ssh/pc_steps_hosts` (address, port, user,
Wake-on-LAN) and tests it. `/steps` shows which PCs are set up. `.env`: `PC_STEPS_HOSTS=` for
another list path.

</details>

## 25) The Pi's uplink (`/uplink`)

`/uplink` shows whether the Pi's way out works, part by part, and keeps a record of when it didn't.

<details>
<summary><b>Details</b></summary>

- **The screen:** router, internet (three addresses by IP), DNS, the Cloudflare tunnel's connections,
  Jellyfin's public address fetched from the Pi itself, and the share of packets the Pi had to send
  again. One line on top names the state, worst first: the router doesn't answer, no internet, DNS
  down, tunnel down, public address down, the line is dropping packets, all good. Below: the incident
  that is running, and the last three. 📜 **Incidents** lists the last 15.
- **Where it reads:** the uplink monitor (`monitoring/uplink/exporter.py`, container
  `uplink-exporter`, role `monitoring`), once a minute. With monitoring off the screen says so.
- **Incidents:** three bad checks in a row open one (`UPLINK_BAD_ROUNDS`), two good ones close it.
  A clock set after a power cut moves an open incident's start with it, so its length stays true.
  You get a short message when it opens, if Telegram can be reached, and a report when it is over:
  from when to when, the worst state, how many packets were re-sent, how long the tunnel had no
  connection. A report that can't be sent yet is kept and sent once it can.
- **Self-healing:** when the tunnel holds no connection for 5 minutes (`UPLINK_HEAL_AFTER`) although
  router, internet and DNS work and the line is fine (under 5% of packets sent again, 80% or more of the internet checks answered), cloudflared is stuck and the bot restarts it, at most once per 30
  minutes (`UPLINK_HEAL_QUIET`); `UPLINK_HEAL=off` stops that. The 5 minutes are what the bot saw itself, so a
  clock correction after a power cut doesn't count, and nothing is restarted in the Pi's first 10 minutes.
  ♻️ **Restart tunnel** does the same by hand, after asking. Nothing else is restarted: a bad line isn't fixed by restarting things on the Pi.
- **Tunnel recorder** (`tunneltrace.py`, `TUNNEL_TRACE=off` stops it): when two or more of the tunnel's connections get stuck, or all
  are gone for 30 seconds (a restart is over sooner), it saves for about two minutes what each connection does and how many pings every step on the way answers (router,
  provider, Cloudflare; `1.1.1.1` and `8.8.8.8` to compare), and once more when the tunnel is well again. One file per incident in
  `/opt/logs/tunnel-trace`. Loss that starts at a step and stays to the end is real; one slow step in the middle is not.
- **Outside heartbeat:** the Pi can't tell you that it has no internet. Make a check at a
  dead-man's-switch service such as healthchecks.io (period 5 minutes, grace 10), put its ping
  address in `.env` as `UPLINK_HEARTBEAT_URL=` and restart the bot. The bot pings it every 5 minutes
  (`UPLINK_HEARTBEAT_SECONDS`); when the pings stop, that service alerts you by its own means. While
  an incident is open the ping goes to `<address>/fail`. The address is never printed or logged.
- **State:** `uplink_state.json` next to the bot (git-ignored): the last 50 incidents and any report
  still waiting to be sent. `UPLINK_WATCH=off` stops the background check.

</details>

## Jellyfin at night: movies' end credits, and the TV guide

No commands. `creditscan.py` runs Intro Skipper's scan for movies' end credits between 01:00 and 07:00
(`CREDITS_SCAN_HOURS`) while nobody watches: unwatched movies first, then the rest; `CREDITS_SCAN=off` stops it.
`tvguide.py` rewrites Jellyfin's TV guide file twice a day (`livetv/guide.py`) and has Jellyfin read it right away.

## A TV recording that breaks off

No command. When a channel's stream stops answering for a moment (the internet, DNS, the channel itself), Jellyfin takes
that for the end of the show and stops recording; a restart of Jellyfin does the same. `recguard.py` looks every 30
seconds and starts such a recording again, usually within half a minute, and you get one message with the times.

- **Two files.** The first part stays as it is and the rest goes into a second file next to it, ` - 1` at the end of its
  name (then ` - 1 - 2`, and so on). What was on in between is missing.
- **Stopped by you** in Jellyfin stays stopped: Jellyfin's own log tells the two apart.
- **A channel that stays down:** Jellyfin tries once a minute, ten times, and then the bot starts that over. Each round that
  brings less than 5 minutes waits longer (up to 10 minutes); after six of them it gives up and says so.
- **Not seen:** a picture that freezes while the stream goes on.
- **State:** `recguard_state.json` next to the bot (git-ignored). `RECGUARD=off` stops it.

## English subtitles for new recordings

`/tvsubs` (📺 Watch → 🔤 TV subtitles) lists the shows Jellyfin records as a series; a one-off recording doesn't count.
Tap a show to turn its English subtitles on or off, see which recordings have them, or make one now (▶️; tap again to
take it out of the line). Survivor and Shark Tank start on, any other show off.

When Jellyfin finishes recording a show that is on, `recsubs.py` sends the file to the PC, which finds the ad breaks,
reads the German off the picture and translates it. The `.en.ass` lands next to the recording and you get one message.
- **Media on the mini PC.** The recordings are there, so `link-media-pc.sh` shows their folder on the Pi
  (`scripts/media-recordings-mount.sh`). While it can't be reached, `/tvsubs` waits and nothing counts as deleted.
The recording itself isn't touched. An episode takes an hour or two and uses the PC's Claude sign-in (a few hundred
requests). When the PC is off or Claude is at its limit it waits and goes on later. Left alone: what was recorded before
the show was switched on, pieces under 20 minutes, and reruns of an episode that has subtitles (a show that broke off counts as a piece: each part
of 20 minutes and up gets its own, and a whole rerun gets them too). Delete a recording in Jellyfin and its `.en.ass` goes too, within a few minutes. `RECSUBS=off` stops it. `RECSUBS_HOST` (the PC's name in `~/.ssh/config`, default `omarchy`), `RECSUBS_DIR` (default `/mnt/Giant/Recordings`) and `RECSUBS_MIN_MINUTES` (default `20`) are in `.env.example`.

- **Windows or Omarchy.** The work runs in whichever system the PC is in. Omarchy works by itself; for Windows run
  `pc\install-subs-windows.ps1` once on the PC ([`pc/README.md`](../../pc/README.md)). There the work runs in WSL. Restart
  the PC into the other system in the middle and the bot goes on there at its next look: Claude's answers so far are also
  kept on the Pi, so only what is missing is asked (a switch while the text is still being read off the picture can ask a
  part again). It never runs in both, and subtitles that are there already are never written over.
- **Checked by itself.** Every finished file is gone over with plain code: missing lines, German showing beside the
  black box, lines too long for their time, overlaps, lines inside ad breaks. What can be put right is; the rest is one
  short 🔎 line in the message.
- **Commercials.** The breaks are marked in Jellyfin (segments of the type "Commercial", through the Intro Skipper plugin), so the
  app can skip them; nothing is cut. This goes for every recording of 10 minutes and up, also one-off ones and shows that are
  off: for those the PC only looks for the breaks, without a message. In the app, set what to do with commercials (Android TV and
  the web: Settings → Playback → media segments). `RECSUBS_BREAKS=off` stops the marking.
- **It learns.** After an episode one request asks what the show's guide should remember: new people, nicknames, terms,
  alliances. The next episode uses it. These notes are in `~/.local/state/recsubs/notes/` on the Pi, not in the repo, each
  with the air time of its episode: an earlier episode never gets a later one's notes. A rerun counts
  as its first airing when that was recorded too, or when the TV guide noted its time; otherwise it uses and adds none.
- **An empty recording.** A channel can block a show on the internet and send a "not available" card instead (Channel 13 does
  that with Survivor's first airing at 21:15, not with its daytime reruns). The bot says so once, and the rerun gets the subtitles.
  Survivor's first airing isn't recorded any more: the guide gives it a name of its own (`BLOCKED_FIRST` in `livetv/guide.py`), so the
  series recording in Jellyfin takes the reruns alone.
- **No German on screen.** The English is made from the German subtitles in the picture. Live talk often has none: the bot says so
  once and doesn't try again; its commercials are still marked. If you do see German subtitles in it, tap it in `/tvsubs`.
- **A show of its own.** A show that isn't in `shows.json` uses the general guide. To give it a good one, use the
  `add-subtitled-show` skill (`.claude/skills/`).
