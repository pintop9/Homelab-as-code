# How the code works

A guide for someone new to this repo: what runs where, how the pieces talk to each other,
how the Pi keeps itself up to date and healthy, and where to change things.

This page describes `main` as of commit `a89728b` (10 Dec 2026). The bot, Hermes and the local
LLM have their own deep dive in [ARCHITECTURE.md](ARCHITECTURE.md); this page links there
instead of repeating it. Diagrams are Mermaid, so GitHub draws them.

> Each section is a short summary. Click **▸ Details** to expand the full text.

**Contents**

1. [The big picture](#1-the-big-picture)
2. [Repository map](#2-repository-map)
3. [Roles: which machine runs what](#3-roles-which-machine-runs-what)
4. [The containers](#4-the-containers)
5. [The VPN path](#5-the-vpn-path)
6. [Storage: drives, pools and mounts](#6-storage-drives-pools-and-mounts)
7. [The Telegram bot](#7-the-telegram-bot)
8. [Auto-update: GitHub → Pi on merge](#8-auto-update-github--pi-on-merge-with-a-5-minute-fallback)
9. [Self-healing: the layers that keep it running](#9-self-healing-the-layers-that-keep-it-running)
10. [Config and env files](#10-config-and-env-files)
11. [CI and code review](#11-ci-and-code-review)
12. [How to add or change a service](#12-how-to-add-or-change-a-service)
13. [How to add a bot command](#13-how-to-add-a-bot-command)
14. [Troubleshooting](#14-troubleshooting)

---

## 1. The big picture

The repo is a home media server kept as code. Everything that runs on the Pi is described here,
and the Pi pulls `main` within seconds of each merge (a GitHub webhook, with a 5-minute check as
backup) and applies what changed. Nobody edits the Pi by hand.

```mermaid
flowchart LR
    you(["📱 Owner on Telegram"])
    gh[("🐙 GitHub · main")]

    subgraph PI["🍓 Raspberry Pi (always on)"]
        timer["pi-github-webhook<br/>on merge, and a 5-min fallback check → scripts/pi-deploy.sh"]
        bot["gsbot (systemd)<br/>scripts/gsbot/gsbot2.py"]
        subgraph DC["docker-compose.yml"]
            vpn["gluetun (VPN)"]
            dl["qBittorrent · Jackett · FlareSolverr<br/>(inside the VPN's network)"]
            arr["Sonarr · Radarr · Bazarr"]
            media["Plex · Jellyfin · Kometa"]
            dns["Pi-hole"]
            cf["cloudflared (optional)"]
            db["kagent-db (optional)"]
        end
        drives[("USB drives<br/>/mnt/HDD · mergerfs pools /storage/*")]
    end

    subgraph PC["💻 LAN PC (GPU, often off)"]
        ollama["Ollama"]
        hermes["Hermes (kagent)"]
    end

    internet(("🌍 Internet"))
    sb["☁️ Offsite box (qBittorrent)<br/>downloads + seeds private indexers"]

    you <--> bot
    gh -- "git fetch" --> timer
    timer -- "compose up / restart bot" --> DC & bot
    bot -- "docker, logs, APIs" --> DC
    bot -- "/ai, /hermes" --> PC
    dl --> vpn --> internet
    arr -- "send torrents" --> dl
    arr & bot -- "or to the offsite box" --> sb
    sb -- "scripts/offsite: copy home over SFTP" --> drives
    arr & dl & media --> drives
    cf -- "Jellyfin from outside" --> internet
    hermes -- "SSH, read-only by default" --> PI
```

The main ideas:

- **One compose file** (`docker-compose.yml`) is the whole container stack.
- **One bot** (`scripts/gsbot/`) is the control panel and the alarm: every command, alert and
  fix goes through Telegram.
- **One deploy script** (`scripts/pi-deploy.sh`) turns a merge into a running change.
- **Roles** let the same repo run on several machines, each starting only its part.
- **Secrets never live in git.** They sit in a few git-ignored files on the Pi (section 10).

## 2. Repository map

Where everything lives: `docker-compose.yml` (every container), `scripts/pi-deploy.sh` (the auto-update), `scripts/gsbot/` (the bot), `hermes/` (the IT agent).

<details>
<summary><b>Every folder and key file</b></summary>

| Path | What it is |
|---|---|
| `docker-compose.yml` | Every container, grouped network / media / misc, with CPU and RAM limits and log caps |
| `install.sh`, `scripts/roles.sh` | Pick this machine's roles; writes `PI_ROLES` and `COMPOSE_PROFILES` to `.env` |
| `scripts/pi-deploy.sh` | The auto-update: fast-forward to `main`, apply what changed, report on Telegram |
| `scripts/install-auto-update.sh` | Installs `pi-github-webhook.service`, which runs `pi-deploy.sh` on each merge (with a 5-minute fallback check); without the `agent` role, only the check |
| `scripts/install-ci-switch.sh` | Installs `pi-ci-switch.timer`, which runs `ci_switch.py` every 10 minutes: moves GitHub-runner checks to the PC, and Codex review to the Pi, while they're out; the scripts check to NpuLaptop while it's online, else to the PC (with the `secrets` and `lists` checks) |
| `scripts/install-healthchecks-ping.sh` | Installs `healthchecks-ping.timer`, which runs `healthchecks-ping.sh` every 5 minutes: pings your Healthchecks.io check, so you hear when the Pi itself is down (URL from `scripts/gsbot/.env`); when Jellyfin hasn't answered on the Pi or from outside for 3 runs, it reports a failure instead |
| `scripts/install-inotify-limits.sh` | Raises the inotify limits (`/etc/sysctl.d/90-media-inotify.conf`) so Jellyfin and Plex can watch every media folder. Restarts Jellyfin only when it started before the limits were raised, and not while it records or plays (the next run does it). Also a `/steps` row. |
| `scripts/install-fast-boot.sh` | A faster start after a power cut: Docker no longer waits for the media drives (they are automounts, so an app that opens one too early waits for it), Plex and Jellyfin get the CPU before the background apps until they are ready (`scripts/boot/boot_priority.py`), and what was running is saved whenever Docker stops (`scripts/boot/docker-stopped.sh`). Counts from the next start. Run from `/steps` (`pi-fast-boot`); `--status` shows how long each app took last time, `--remove` undoes it. Logs: `/var/log/pi-boot`. |
| `scripts/install-docker-live-restore.sh` | Turns on Docker's `live-restore` (in `/etc/docker/daemon.json`, other settings kept) so the containers, Pi-hole included, keep running while Docker itself is down or restarting. Docker reloads, nothing is restarted. Run from `/steps` (`pi-docker-live-restore`); `--status` shows the setting, `--remove` turns it off. |
| `scripts/install-backup-uplink.sh` | Installs `pi-backup-uplink`, which moves the Pi to the phone's hotspot only while the home line doesn't answer (pings out of the Ethernet port), pauses the heavy jobs meanwhile and starts them again after. Ethernet is never touched. Set-up in `scripts/backup-uplink/hotspot.env.example`; run from `/steps` (`pi-backup-uplink`); `--remove` undoes it. |
| `scripts/install-swap.sh` | Doubles the Pi's compressed swap (zram) to 4 GB: a drop-in in `/etc/rpi/swap.conf.d/` for every boot, plus one more zram device right away, without a reboot. Run from the bot's `/steps` (`pi-swap`); `--status` shows the size, `--remove` goes back to the default at the next reboot. |
| `pc/auto-update.sh` | The PC's auto-update (Omarchy and WSL): fast-forwards its repos to `main` every 5 minutes (timer from `pc/install-auto-update.sh`) |
| `pc/auto-update.ps1` | The same for a repo Windows uses itself: fast-forwards it every 5 minutes (Task Scheduler task from `pc/install-auto-update.ps1`) |
| `scripts/safe-update.sh` | Updates containers one at a time, checks each, rolls a broken one back |
| `scripts/pi-weekly-maintenance.sh` | Weekly apt upgrade, image pulls, prune (old images, build cache), remount drives, log rotation, SD card clean-up (old logs and runner logs archived, apt and pip caches, old crash reports, journal cap, biggest files reported: `scripts/sd_cleanup.py`) |
| `scripts/pi-recovery-setup.sh` | Rebuild a Pi from a fresh SD card; installs the weekly maintenance job from `scripts/` |
| `scripts/drive-onboard.sh` | Finds every drive except the OS drive and checks it against fstab, the pools and `docker-compose.yml`; `--setup` adds new ones after asking |
| `scripts/gsbot/` | The Telegram bot. Entry point `gsbot2.py`, one module per feature, tests in `tests/` |
| `scripts/offsite/` | Sync from a remote offsite box |
| `scripts/ci/` | CI helpers: which services a change touches, the compose smoke test, the arm64 sandbox test (`sandbox-test.sh`), Pi test runner |
| `qbittorrent/` | `vpn.env` (git-ignored), its template, gluetun's server cache, the start-up script qBittorrent, Sonarr, Radarr and Bazarr share |
| `config/kometa/` | Kometa's collections (`libraries.yml`) and the script that applies them to the live config |
| `cloudflared/` | Template for the Cloudflare Tunnel token (Jellyfin from anywhere) |
| `scripts/mediapc-setup.sh` | Sets up a fresh Debian media PC step by step, with every command and its output shown, up to a tested `media-server` role; goes on after restarts, waits where a step is yours |
| `scripts/copy-tokens-from-pi.py` | Run on the media PC: copies the private settings it needs from the Pi over SSH and compares them, without showing a value |
| `media/` | The media PC's extra compose file: Intel Quick Sync and bigger memory caps. `install.sh` puts it in place |
| `helm/pi-stack/` | The same stack as a Helm chart; CI keeps it in sync with the compose file |
| `hermes/` | The Hermes IT agent for the LAN PC (kagent manifests, SSH tool server, installers) |
| `kagentdb/` | Postgres + pgvector setup for Hermes's memory |
| `picc/` | Pi Command Center, a terminal dashboard (Textual) |
| `pc/` | Power and OS switching helpers for the LAN PC, repo auto-update, plus Ansible jobs run from the handheld or a phone |
| `handheld/` | The retro handheld's save backup script (muOS): saves and states go to the Pi on every Wi-Fi connect |
| `.github/` | CI workflows and the AI review gate |
| `docs/` | This guide, ARCHITECTURE.md, the interactive `homelab.html` |

</details>

## 3. Roles: which machine runs what

Every compose service has `profiles: [<role>]`. A machine runs only the roles it was given,
so the same repo can run on the Pi, a mini PC and a desktop.

<details>
<summary><b>How roles are picked, the role table, media on a second machine</b></summary>

`./install.sh` shows a menu of roles (the table lives in `scripts/roles.sh`) and writes two
lines into the git-ignored `.env` next to `docker-compose.yml`:

```
PI_ROLES=agent,media-server,downloader,vpn,dns
COMPOSE_PROFILES=media,downloader,vpn,dns
```

Docker Compose reads `COMPOSE_PROFILES` by itself, so a plain `docker compose up -d` (and the
auto-update) starts exactly this machine's containers.

| Role | Compose profile | What it runs |
|---|---|---|
| `agent` | none (systemd) | The Telegram bot and the auto-update timer |
| `ai-agent` | none (minikube) | Hermes on kagent with Ollama (`hermes/`) |
| `media-server` | `media` (+ `remote`) | Plex, Jellyfin, Kometa; cloudflared when "from anywhere" is on (`--remote yes` also keeps it on a machine without this role) |
| `downloader` | `downloader` | qBittorrent, Sonarr, Radarr, Bazarr, Jackett, FlareSolverr. Needs `vpn` |
| `vpn` | `vpn` | gluetun |
| `dns` | `dns` | Pi-hole |
| `ai-memory` | `hermes` | kagent-db (Postgres + pgvector) |
| `monitoring` | `monitoring` | Grafana, VictoriaMetrics, node-exporter, docker-stats, ci-runners, offsite-exporter, uplink-exporter, status-page (README → "Monitoring") |

`resolve_roles` adds what a role needs (downloader brings vpn). A machine set up before roles
existed gets its roles recorded once by `pi-deploy.sh` from what is actually running, so nothing
changes for it.

**Media on a second machine.** The media containers and drives can live on another PC while the
bot stays on the Pi. Set `MEDIA_HOST` in the bot's `.env` to an SSH alias, and
`scripts/gsbot/media_host.py` routes every docker and drive command there
(`docker -H ssh://…`, `ssh … -- <cmd>`). Modules that use it: `autodiag`, `discover`,
`downloads_view`, `gsbot2`, `hermes`, `mediamounts`, `streamguard`, `vpn`. The TV recordings are the exception:
`scripts/media-recordings-mount.sh` mounts their folder on the Pi, for `recsubs`. The Cloudflare Tunnel stays on the Pi.
README → "Media on a second machine" has the setup.

</details>

## 4. The containers

All defined in `docker-compose.yml`. Each one has a memory reservation, a hard memory cap, a CPU
cap and a CPU weight (Plex is never capped and gets the highest weight), and logs capped at
3 × 10 MB. Limits only work with the memory cgroup on (README → "Resource limits").

<details>
<summary><b>Every container, where data lives, how to update gluetun</b></summary>

| Container | Role | Network | Port | What it does |
|---|---|---|---|---|
| `gluetun` | vpn | bridge | publishes 8080, 9117, and 127.0.0.1:8191 | The VPN. Starts first; the three VPN containers live inside its network |
| `qbittorrent` | downloader | inside gluetun | 8080 | Downloads torrents. No internet when the VPN is down |
| `jackett` | downloader | inside gluetun | 9117 | Searches torrent indexers for Sonarr, Radarr and the bot |
| `flaresolverr` | downloader | inside gluetun | 127.0.0.1:8191 | Gets past Cloudflare checks on indexers for Jackett |
| `sonarr` | downloader | bridge | 8989 | TV shows: finds episodes, sends them to qBittorrent, imports to `/storage/shows` |
| `radarr` | downloader | bridge | 7878 | Movies, the same way, into `/storage/movies` |
| `bazarr` | downloader | bridge | 6767 | Subtitles for what Sonarr and Radarr imported |
| `plex` | media | host | 32400 | Media server. Host network so LAN devices discover it |
| `jellyfin` | media | host | 8096 | Second media server; reachable from outside through cloudflared |
| `kometa` | media | bridge | none | Builds Plex collections and posters (runs at 03:00) |
| `cloudflared` | remote | host | none | Dials out to Cloudflare so Jellyfin works from anywhere with no open port |
| `pihole` | dns | bridge | 53, 8053 | Ad-blocking DNS for the house. Not behind the VPN on purpose |
| `kagent-db` | hermes | bridge | 5432 | Postgres + pgvector, Hermes's shared memory |
| `watchsync` | watchsync (add-on) | host | none | Copies watched state and resume points between Jellyfin and Plex both ways (every 30 minutes by default); set up once with `watchsync/setup.sh` |
| `grafana` | monitoring | host | 3000 | Dashboards for the Pi and each container, fed by VictoriaMetrics |
| `victoriametrics` | monitoring | host | 127.0.0.1:8428 | Keeps 90 days of numbers |
| `node-exporter` | monitoring | host | 127.0.0.1:9100 | The Pi's own numbers (CPU, memory, temperature, disks) |
| `docker-stats` | monitoring | bridge | 127.0.0.1:9101 | Each container's CPU, memory, health and restarts |
| `socket-proxy-ro` | monitoring | none | none | docker-stats' read-only way to Docker (container list, details and stats only), over a socket file no other container has |
| `ci-runners` | monitoring | bridge | 127.0.0.1:9102 | The repo's CI runners and jobs from GitHub's API ("CI runners" dashboard) |
| `offsite-exporter` | monitoring | bridge | 127.0.0.1:9103 | The offsite box sync's state file as numbers ("Offsite box" dashboard) |
| `uplink-exporter` | monitoring | host | 127.0.0.1:9104 | Probes the router, the internet, DNS, the tunnel and Jellyfin's public address every 30 s; `/metrics` for the "Uplink" dashboard, `/status` (JSON) for tools |
| `status-page` | monitoring | host | 127.0.0.1:9105 | The public status page: the Pi, disks, network, apps and build runners, figures only, from VictoriaMetrics through a fixed list of queries. Reaches the internet only through a Cloudflare Tunnel rule (README → "Public status page") |

App data lives in `/mnt/HDD/appdata/<app>`; media lives on mergerfs pools under `/storage`.

Two labels help filtering: `docker ps --filter label=pi.group=media` and
`docker ps --filter label=pi.network=vpn`.

**Updating gluetun**: recreating it must also restart the three containers inside its network, which
compose does. Update it with `docker compose pull gluetun && docker compose up -d`, or with
`safe-update.sh`.

</details>

### Who gets the CPU first

When the Pi is busy: CI tests first, everything else next, offsite box copies last.

<details>
<summary><b>Details</b></summary>

When the Pi is busy, systemd shares the CPU by weight between top-level groups ("slices"):

| Slice | Weight | What runs there |
|---|---|---|
| `pitests.slice` | 400 | The CI test runner and the Pi-hole test (`scripts/ci/install-pi-runner.sh`) |
| `pigate.slice` | 400 | The two gate runners: AI review and merge gate (`scripts/ci/install-pi-gate-runner.sh`) |
| everything else | 100 | The containers (Plex, Jellyfin, Pi-hole…), the bots, your own shells |
| `pidownloads.slice` | 50 | Copies from the offsite box: `offsite-sync`, `offsite-watch` (`scripts/offsite/install.sh`) |

Tests come first because a busy Pi made them time out (2026-12-23); copies from the offsite box come last,
since a copy ahead of the containers left the Pi barely usable (2026-12-28).
A weight only matters while the CPU is contended: an idle Pi gives anyone all four cores. The slice
names have no dash on purpose, since `pi-tests.slice` would sit inside `pi.slice` and only outweigh its
own siblings. Inside the default slice the containers still share by `cpu_shares` in `docker-compose.yml`.
Disk priority is not weighted: the drives use the `mq-deadline` scheduler, which ignores I/O weights.

</details>


## 5. The VPN path

qBittorrent, Jackett and FlareSolverr share gluetun's network, so their only way out is the tunnel: if the VPN drops they have no internet and your home IP can't leak.

```mermaid
flowchart LR
    sonarr["Sonarr / Radarr"] -- "add torrent :8080" --> port
    bot["gsbot /dl, /magnet"] -- ":8080, :9117" --> port
    subgraph G["gluetun's network namespace"]
        port["published ports<br/>8080 · 9117 · 8191 (this machine only)"]
        qb["qBittorrent"]
        jk["Jackett"]
        fs["FlareSolverr"]
        tun["WireGuard tunnel<br/>+ kill switch firewall"]
        port --> qb & jk & fs
        qb & jk & fs --> tun
    end
    tun --> vpnserver(("VPN provider<br/>(Surfshark)")) --> net(("Internet"))
    lan["LAN (FIREWALL_OUTBOUND_SUBNETS)"] <-. "local traffic only" .-> qb
```

<details>
<summary><b>Settings, self-healing, the guard job, VPN follows you</b></summary>

- **How the containers join it.** `qbittorrent`, `jackett` and `flaresolverr` have
  `network_mode: "service:gluetun"` and `depends_on: gluetun (healthy, restart: true)`. They share
  gluetun's network stack, so their only way out is the tunnel. If the VPN drops, they have no
  internet at all: your home IP can't leak. Their web ports are published by gluetun, not by them.
- **Settings** are in `qbittorrent/vpn.env` (git-ignored; template `vpn.env.example`):
  `VPN_SERVICE_PROVIDER`, `VPN_TYPE`, the WireGuard key and address, `SERVER_COUNTRIES` /
  `SERVER_CITIES`, and `FIREWALL_OUTBOUND_SUBNETS` for the home LAN. Any provider gluetun supports
  works; nothing in the code is Surfshark-specific.
- **gluetun heals itself first**: `HEALTH_RESTART_VPN` (on by default) restarts the tunnel inside
  the container when its health check fails.
- **`/vpn` in Telegram** (`scripts/gsbot/vpn.py`) shows whether the VPN is up, the VPN IP and
  place against the home IP, and whether qBittorrent is really behind it. Changing location
  rewrites `SERVER_COUNTRIES` / `SERVER_CITIES` in `vpn.env` and runs `docker compose up -d`; if
  the VPN doesn't come back within `VPN_WAIT` (120 s), the old location is put back.
- **The guard job** (`vpn.guard_job`, every `VPN_GUARD_INTERVAL` = 300 s) alerts once per kind of problem when the VPN
  is down or qBittorrent lost it (after two checks in a row, since restarts are normal), at once
  if the VPN IP equals the home IP, and again when it's back. Before alerting it fixes the usual
  case: with the VPN healthy, a stopped or detached Jackett / qBittorrent / FlareSolverr is
  recreated onto it (`vpn.heal`, at most once per app per `VPN_HEAL_QUIET` = 1800 s; then the alert).
  It also says "🔄 VPN reconnected" when gluetun reconnects by itself, at most once per
  `VPN_ALERT_QUIET` (1800 s). An app kept off on purpose (`/schedule`, `name=manual`) is left out.
- **Reattaching.** When gluetun is recreated, the containers inside it still point at the old
  one. `docker restart` can't fix that (the old id is gone), so `pi-deploy.sh`, `vpn.py` and
  `safe-update.sh` all use `docker compose up -d --no-deps --force-recreate <service>`.
- **The VPN follows you** (`scripts/gsbot/vpn_follow.py`). Share your location with the bot
  (once or as Live Location) and it moves the VPN to the same country, and city when the provider
  has one, using the same change-and-rollback as `/vpn`. Nothing runs on a timer. Settings:
  `VPN_FOLLOW`, `VPN_FOLLOW_CITY`, `VPN_FOLLOW_MOVE_KM`, `VPN_FOLLOW_RECHECK`.
- **Pi-hole is deliberately outside the VPN**, so the house's DNS keeps working while the VPN
  restarts. The Pi itself uses an outside DNS, so a Pi-hole problem can't stop it fixing itself.

</details>

## 6. Storage: drives, pools and mounts

- `/mnt/HDD` holds app data (`/mnt/HDD/appdata/*`).
- Media drives are joined into **mergerfs pools** under `/storage` (`/storage/shows`,
  `/storage/movies`). Every drive in `/etc/fstab` should have `nofail`, so a missing disk can't
  stop the Pi from booting (`install-service.sh` checks this).

<details>
<summary><b>The boot race, hidden folders, offsite box, broken videos, new drives</b></summary>

- **The boot race.** A Docker bind mount is a snapshot of what was mounted when the container
  started. If Plex or Jellyfin starts before the pool is mounted, or mergerfs restarts while it runs, it
  sees an empty folder. The fix in the repo: bind the parent folder with `rslave` propagation, make
  Docker start after the pools without requiring them (`install-service.sh` writes a drop-in), and
  a start-up script (`qbittorrent/custom-cont-init.d/10-pool-links.sh`) recreates the old paths as
  links inside qBittorrent, Sonarr, Radarr and Bazarr (`/shows`, `/shows_downloads`, …; `POOL_LINKS`).
- **Working folders stay hidden inside the pools.** Sonarr's and Radarr's downloads
  (`/storage/shows/.tv-sonarr`, `/storage/movies/.radarr`), the offsite box sync's copies in progress
  (`<library>/.offsite-incoming`) and its copies of Sonarr's and Radarr's grabs
  (`/storage/shows/.offsite-tv-sonarr`, `/storage/movies/.offsite-radarr`) sit on the pools' big drives, in folders whose names start with a
  dot, which Plex and Jellyfin skip. `/storage` itself is a plain folder on the SD card here, so
  nothing is saved there directly; `scripts/move-hidden-folders.py` (move them one level up) refuses
  unless `/storage` is the big drive. If a pool isn't mounted, writes to it fall through to the SD
  card (see the boot race above and `mediamounts.py`).
- **The offsite box.** Home is behind CGNAT and can't seed, so private-indexer downloads (PrivIndex,
  BookIndex, LocalIndex) happen on an offsite box. `scripts/offsite/offsite_sync.py` (the `offsite-watch`
  service, within ~15 s of a download finishing; a timer every 15 min as the fallback) copies finished ones home and asks Sonarr/Radarr to import them (a rename: their grabs land in a
  hidden folder inside their library, never on the SD card). Root README → "Offsite box sync".
- **Downloads from outside the bot.** The bot saves into `/storage/movies` and `/storage/shows`.
  qBittorrent's default folder (`/downloads` = `/mnt/HDD/downloads`) isn't mounted in Plex or
  Jellyfin, so `library_sort.py` (`/librarysort`, every 600 s) moves torrents with a video from
  there into Movies or Shows and asks Plex to scan them. The bot's own torrents and Sonarr's and
  Radarr's categories are left alone.
- **Broken videos.** `brokenfiles.py` keeps qBittorrent's `.!qB` extension for unfinished files on, so
  a half-downloaded file in the library isn't played. Every 1800 s it reads the first 16 KiB of new
  videos; an all-zero start is broken. Finished torrents get a qBittorrent re-check (downloads the
  missing pieces, deletes nothing); Sonarr/Radarr files get a re-download button (`/brokenfiles`).
- `/mediacheck` (`mediamounts.py`) compares the filesystem the host sees with the one each container
  sees and offers a one-tap restart that re-binds the live pool. Its background job checks every
  `MEDIA_CHECK_INTERVAL` (600 s).
- `scripts/drive-onboard.sh` finds every drive except the OS drive and checks it against
  `/etc/fstab`, the pools and the `/mnt/*` folders in `docker-compose.yml`; `--setup` adds new
  drives to fstab after asking, and `--install-udev` sends a Telegram line when one is plugged in.
  `install.sh` runs the check for the media-server, downloader and ai-memory roles (README → "Drives").

</details>

## 7. The Telegram bot

`scripts/gsbot/` is one Python process built on python-telegram-bot, run by systemd as `gsbot`.
It is not a container on purpose: it must keep working when Docker, the drives or the VPN don't.
The AI side (local LLM, Hermes, Claude) is explained in
[ARCHITECTURE.md → The bot](ARCHITECTURE.md#3-the-bot-scriptsgsbot).

<details>
<summary><b>How it starts, the module pattern, commands, background jobs, alerts, helpers</b></summary>

### How it starts

`gsbot2.py` → `main()`:

1. Reads `scripts/gsbot/.env` itself (so `/fix → Restart` picks up new settings).
2. Builds the app with `demo.DemoAwareBot` (falls back to the plain bot if that fails).
3. Calls each feature module's `register(app)`. **Order matters**: modules with their own
   button prefix go before the generic `on_button` handler. The order is `demo`, `menu`,
   `torrent2`, `magnet`, `watchlist`, `fixer`, `deploynews`, `updates_view`, `media_profile`,
   `trackers`, `renamer`, `mediamounts`, `vpn`, `streamguard`, `claude_chat`, `codex_chat`,
   `ai_usage`, `api_log`, `keys_view`, `alerts_view`, `autodiag`, `ai_mode`, `local_ai`,
   `hermes`, `pcpower`, `ghrunners`, `uplink`, `features`, `ai_torrents`, `discover`, `trending`, `tonight`, `arr_watchlist`, `av_interview`.
4. Adds the core commands that live in `gsbot2.py` itself: `/start`, `/menu`, `/help`,
   `/status`, `/services`, `/top`, `/temps`, `/downloads`, `/recent`, `/mounts`, `/alerts`,
   `/snooze`, then the generic button handler and the text handler.
5. Starts its two own jobs and calls `run_polling()`. After polling stops for a
   `/fix → Restart` or Update, `fixer.maybe_reexec()` re-executes the process.

### The module pattern

Every feature is one file with a `register(app)` that adds:

- its `CommandHandler`s,
- one `CallbackQueryHandler` with its own prefix (`^vp:` for vpn, `^ad:` for autodiag, `^hm:` for
  hermes…), so button presses route straight to the right module,
- optionally a background job on `app.job_queue`.

Settings come from env vars with safe defaults. Owner-only actions check
`TELEGRAM_ALLOWED_USER_ID`. State is JSON next to the code and git-ignored.

### Commands by area

The `/menu` buttons and Telegram's "/" list both come from `SECTIONS` in `menu.py`.

| Area | Commands | Module |
|---|---|---|
| Download | `/dl`, `/ab`, `/magnet`, `/discover`, `/tonight`, `/plexwl`, `/downloads`, `/rename`, `/trackers`, `/freeleech`, `/hunt`, `/trtest` | `torrent2`, `hunt`, `magnet`, `discover`, `tonight`, `arr_watchlist`, `downloads_view`, `renamer`, `trackers` |
| Watch | `/watchlist`, `/follow`, `/unfollow`, `/checknow`, `/stream`, `/tvsubs`, `/mediacheck`, `/watchsync`, `/librarysort`, `/brokenfiles`, `/clean`, `/avprofile`, `/avsetup` | `watchlist`, `streamguard`, `recsubs`, `mediamounts`, `watchsync_now`, `library_sort`, `brokenfiles`, `cleanup`, `media_profile`, `av_interview` |
| VPN | `/vpn` | `vpn` |
| Pi health | `/status`, `/services`, `/diag`, `/mounts`, `/top`, `/temps`, `/fix`, `/whatsnew`, `/updates`, `/ghr`, `/uplink`, `/whatsapp`, `/features` | `gsbot2`, `autodiag`, `fixer`, `deploynews`, `updates_view`, `ghrunners`, `uplink`, `whatsapp_watch`, `features` |
| AI | `/ai`, `/pc`, `/hermes`, `/exit`, `/claude`, `/btw`, `/codex`, `/usage`, `/keys`, `/apilogs` | `local_ai`, `pcpower`, `hermes`, `ai_mode`, `claude_chat`, `codex_chat`, `ai_usage`, `keys_view`, `api_log` |
| Alerts | `/alerts`, `/snooze` | `alerts_view`, `gsbot2` |

`scripts/gsbot/README.md` documents each command in detail.

### Background jobs

Each job reads its interval from the bot's `.env`; `0` turns most of them off.

| Job | Module | Default | What it does |
|---|---|---|---|
| `fast_plex_job` | `gsbot2` | 30 s (`PLEX_CHECK_INTERVAL`) | Plex up or down |
| `slow_alert_job` | `gsbot2` | 60 s (`ALERT_CHECK_INTERVAL`) | Mounts missing or read-only, disks filling; new videos every 300 s (`VIDEO_CHECK_INTERVAL`) |
| `availability_alert_job` | `gsbot2`, `availability_alerts` | 120 s (`AVAIL_ALERT_INTERVAL`) | A message when a service stops answering (2 checks in a row) and when it's back, with 📜 log / 🔁 Restart or 🔄 Check again buttons |
| `autodiag` | `autodiag` | 60 s | Drives in fstab mounted and answering, containers with a restart policy running |
| `deploy_news` | `deploynews` | 60 s | Posts "what's new" after an auto-update |
| `hermes_watch` | `hermes` | 60 s | Load, RAM, heat, disks, crashes → asks Hermes for a cause |
| `streamguard` | `streamguard` | 30 s | Who's streaming; slows qBittorrent, boosts Plex/Jellyfin and pauses Kometa/Bazarr (`STREAM_PAUSE`) meanwhile |
| `recguard` | `recguard` | 30 s (`RECGUARD=off` stops it) | A Jellyfin TV recording that broke off is started again, into a second file |
| `scheduler` | `scheduler` | 300 s (`SCHEDULE_CHECK_SECONDS`) | Part-time containers run only in their window (`CONTAINER_SCHEDULE`, default Kometa 02:50 to 07:00), or only when you start them (`name=manual`) |
| `rename_auto` | `renamer` | 120 s | Fixes episode names |
| `vpn_guard` | `vpn` | 300 s | VPN up, qBittorrent behind it, no leak |
| `safe_update_alerts` | `updates_view` | 300 s | Copies safe-update events into the alert history |
| `plexcheck` | `mediamounts` | 600 s | Containers still see the live pools |
| `library_sort` | `library_sort` | 600 s | Downloads from outside the bot go into Movies/Shows |
| `brokenfiles` | `brokenfiles` | 1800 s | Videos with an empty start: re-check or re-download |
| `arr_watchlist_sync` | `arr_watchlist` | 10 min | Plex watchlist → Radarr/Sonarr |
| `ai_dl_monitor` | `ai_torrents` | 900 s | Downloads the AI picked |
| watchlist `poll_job` | `watchlist` | 30 min | New episodes of followed shows |
| `hermes_trash` | `hermes` | 6 h | Empties Hermes's media trash |

### How an alert travels

```mermaid
flowchart LR
    job["a job finds a problem"] --> log["alert_log.note()<br/>(history in /alerts)"]
    job --> sub{"owner subscribed<br/>to this kind?"}
    sub -- no --> quiet["nothing sent"]
    sub -- yes --> h{"hermes.take_over()?<br/>PC up, kind on,<br/>not sent recently"}
    h -- yes --> hrep["🤖 Hermes investigates and<br/>reports, with the alert's buttons"]
    h -- no --> plain["plain alert with buttons"] --> np["hermes.notify_problem()"]
```

- Subscriptions and snooze are per chat (`/alerts`, `/snooze`), stored in the bot's JSON state.
- Most checks need a problem twice in a row before alerting, so an update's recreate and
  normal restarts stay quiet. A VPN leak is reported at once.
- Modules that hand problems to Hermes: `autodiag`, `gsbot2`, `mediamounts`, `renamer`,
  `streamguard`, `vpn`. Any fix Hermes suggests still needs your ✅.

### Shared helpers

| Module | Used for |
|---|---|
| `media_host.py` | Where a container runs (this machine or `MEDIA_HOST`); the right `docker` command |
| `local_ai.py` | `text, source = await local_ai.ask(prompt)`: Ollama on the PC, Claude as fallback. Used by `ai_torrents`, `autodiag`, `av_interview`, `deploynews`, `discover`, `tonight` |
| `alert_log.py` | The alert history behind `/alerts` |
| `api_log.py` | Counts every outgoing API call (no keys or query strings) for `/apilogs` |
| `menu.py` | The `/menu` home and the "/" command list |

</details>

## 8. Auto-update: GitHub → Pi on merge, with a 5-minute fallback

A merge to `main` reaches the Pi within seconds (`pi-github-webhook.service` runs `scripts/pi-deploy.sh`), with a check every 5 minutes as a fallback. It only touches what changed and rolls a broken update back by itself. Setup and rollback commands: [Pi deployment runbook](DEPLOYMENT.md).

<details>
<summary><b>The deploy flow, what keeps it safe, manual and image updates</b></summary>

`scripts/install-auto-update.sh` (run once with sudo) installs `pi-github-webhook.service`.
For setup, manual deploys, health checks and rollback commands, use the
[Pi deployment runbook](DEPLOYMENT.md).
A signed push to `main` runs `scripts/pi-deploy.sh` as the repo's owner within seconds. The same
service is the self-healing fallback: a minute after it starts, then every 5 minutes, it asks
GitHub for `main`'s commit with one `git ls-remote` and runs the deploy only when the Pi is behind
(a missed webhook), or when a deploy was cut off by a power cut before it finished. A commit whose deploy failed is retried at most once an hour. A deploy that only couldn't reach GitHub is different: its download gives up after 2 minutes (`PI_DEPLOY_FETCH_SECONDS`), nothing is changed, and the next 5-minute check tries again.
Webhook, fallback and a deploy by hand share one lock, so two deploys never overlap (a second one waits up to 15 minutes). A push that lands during a deploy
is queued and deployed once more when it ends (several queued pushes make one extra deploy). The Pi only pulls, with a
read-only deploy key. The old `pi-auto-update.timer` is removed by the installer. The installer also adds the user to the `docker` group and allows
`sudo systemctl restart gsbot` (and nothing else) without a password. `whatsapp-bot/install.sh` adds the same kind of rule for `sudo systemctl restart whatsapp-bot` (and `reset-failed` for it), used by auto-deploy and gsbot's WhatsApp watch.

```mermaid
flowchart TB
    start(["push to main, or the fallback check finds the Pi behind"]) --> roles["roles recorded? (else record what runs)"]
    roles --> dirty{"local edits to<br/>tracked files?"}
    dirty -- yes --> failA["🚀❌ once, fallback retries in 1 h"]
    dirty -- no --> fetch["git fetch origin main"]
    fetch -- "can't reach GitHub (exit 4)" --> failN["🚀❌ once, next 5-min check retries"]
    fetch --> same{"origin/main = last<br/>fully applied commit?"}
    same -- yes --> done0(["exit: nothing to do"])
    same -- no --> ff["git merge --ff-only"]
    ff --> bot{"scripts/gsbot/ code changed?<br/>(.md doesn't count)"}
    bot -- yes --> comp{"py_compile *.py"}
    comp -- fails --> rb["git reset --hard to old commit<br/>🚀❌ with the error"]
    comp -- ok --> cmp
    bot -- no --> cmp{"docker-compose.yml or<br/>qbittorrent/ changed?"}
    cmp -- yes --> prep["clear old containers and<br/>ports in the way"] --> up["docker compose up -d"]
    cmp -- no --> reat
    up --> reat["restart anything still on an old gluetun"]
    reat --> mon{"status page or exporter<br/>file changed?"}
    mon -- yes --> mrest["docker restart that one"] --> kom{"libraries.yml changed?"} -- yes --> apply["config/kometa/apply-config.sh"]
    mon -- no --> kom
    kom -- no --> rs
    apply --> rs{"bot code changed and bot<br/>not already on this commit?"}
    rs -- yes --> restart["sudo systemctl restart gsbot"]
    restart --> wa{"whatsapp-bot/ changed?"}
    rs -- no --> wa
    wa -- "whatsapp-bot/ code changed" --> wrestart["npm install if package files changed,<br/>node --check, sudo systemctl restart whatsapp-bot"]
    wrestart --> hc
    wa -- no --> hc{"what ran before<br/>still healthy?"}
    hc -- no --> back["git reset --hard to old commit, start it again<br/>↩️ on Telegram, skip that commit until main moves"]
    hc -- yes --> ph{"Pi-hole still answers, blocks ads<br/>and has its lists?"}
    ph -- "broke, after an update that touched it" --> back
    ph -- "ok, or already wrong (alert only)" --> rep["write deploy_state.json<br/>→ bot posts 🚀 what's new"]
```

What makes it cheap and safe:

- **A no-change run is two git commands**: `git status` and `git fetch`. Containers and the bot
  are only touched when the files that affect them changed.
- **Fast-forward only.** It never merges or force-resets. If the Pi has its own commits, it
  stops and tells you.
- **It remembers the last commit it fully applied** (`~/.local/state/pi-deploy-applied`). If a
  run fails after pulling, the next run redoes the apply steps.
- **A hung deploy ends by itself.** Each `docker compose up` gets 20 minutes, then the health check and
  rollback decide. A whole deploy is stopped after 45 minutes and counts as failed, so it can't hold up later pushes.
- **A bot syntax error never reaches the running bot**: the new code is compiled first and the
  checkout is put back if it fails. CI (`bot-check.yml`) checks the same before merge.
- **A broken update goes back by itself.** After recreating containers or restarting the bot, it
  watches them (`scripts/deploy_health.py`, compared with a snapshot taken before the update). If
  something that ran before is now stopped, crash-looping or unhealthy, it resets to the commit
  before, starts that again, remembers the rejected commit (no loop until `main` moves on) and
  sends ↩️ on Telegram. `PI_DEPLOY_HEALTH=on|report|off` in the repo's `.env`. The rollback also opens one GitHub
  issue with what broke (`scripts/rollback_issue.py`), closed once a newer update passes the health check
  (`PI_DEPLOY_ISSUE=on|off`). A new issue can also start a cloud Claude, once, off until it's set up.
- **Pi-hole is checked after every deploy** (`scripts/pihole_check.py`): it must still answer,
  resolve normal sites, block an ad domain from gravity and hold every list in
  `config/pihole/adlists.txt`. If the update broke that, it's rolled back with the rest; if it was
  already wrong (a list that never loaded), you get one alert with the fix.
  `PI_DEPLOY_PIHOLE_CHECK=on|report|off`. It also times a cached and a new lookup against the last
  10 deploys: a slowdown gets an alert, never a rollback (`PI_DEPLOY_PIHOLE_SPEED=on|off`).
- **A deploy request that never arrives is reported too**: the GitHub workflow sends a Telegram
  message when it can't reach the Pi.
- **One message per failure.** The same error is sent once, again after 6 hours, and you get
  "✅ Pi auto-update works again" when it recovers.
- **The machine's own `docker-compose.override.yml`** (git-ignored, for example Quick Sync
  devices) is included in every compose call.

**Manual updates** go through `/fix → ⬆️ Update` (`fixer.apply_update`): same refusal on local
edits, compiles every `.py` first, backs up the running files, then restarts. `/fix → ⏪ Rollback`
goes back one update (to the commit before the latest merge or manual update) and holds automatic
deploys until the next merge. `/fix → 🔁 Retry the deploy` (`fixer.retry_deploy`) runs `pi-deploy.sh`
again for a commit that was rolled back or cut off, without waiting for a newer merge.

**Container image updates** are separate from code updates: `scripts/safe-update.sh`, run by the
weekly maintenance (one container at a time, see section 9). `/updates` shows
what safe-update did.

</details>

## 9. Self-healing: the layers that keep it running

From the bottom up. The lower layers fix things without asking; the upper layers diagnose and
ask before changing anything.

<details>
<summary><b>Every layer, and what the bot won't do by itself</b></summary>

| Layer | What heals | How |
|---|---|---|
| **Docker restart policy** | A crashed container | Every service has `restart: unless-stopped`; the bot's `/schedule` sets it to `no` only while it keeps a part-time container stopped, and gives it back when it starts it |
| **Compose dependencies** | Containers inside the VPN | `depends_on: gluetun (healthy, restart: true)`: they wait for gluetun and restart with it |
| **gluetun** | A dead tunnel | `HEALTH_RESTART_VPN` restarts the VPN connection inside the container |
| **Resource caps** | One runaway app freezing the Pi | `mem_limit` and `cpus` per container; Plex uncapped |
| **systemd for the bot** | The bot crashing | `Restart=always`, `RestartSec=10`, no start limit. It starts without drives, Docker or VPN, because reporting them is its job. A crash while it starts opens rescue mode, so `/fix` still answers |
| **Boot order** | The mount race | The pools are automounts, so an app that opens one too early waits for it. Docker itself waits for the pools until `scripts/install-fast-boot.sh` is run, and starts without them if one is missing; `nofail` on every drive |
| **pi-deploy.sh** | Bad merges and half-applied updates | Compile check and rollback, health check after the update with rollback to the commit before, retry of unfinished applies, VPN reattach, clearing old containers that hold gluetun's ports |
| **safe-update.sh** | A broken new image | Updates one container at a time, checks running, health, ports, DNS through Pi-hole, VPN IP ≠ home IP, the tunnel; a broken one goes back to its old image and the run stops |
| **Weekly maintenance** | Drift | `pi-weekly-maintenance.sh` (cron, Sunday 03:00): apt upgrade, container updates one at a time via safe-update (`SAFE_UPDATE=no` for all at once), prune (old images, build cache), remount fstab drives, SD card clean-up (old logs and runner logs into `/opt/logs/archive`, apt and pip caches, old crash reports, journal capped), rotate logs |
| **Backup line** | The home line going down | `pi-backup-uplink` joins the phone's hotspot after about a minute without the home line, pauses the offsite box copies, cloudflared and Kometa, and starts them again when the line is back (README → "Backup line") |
| **Bot watchers** | Problems nobody saw | `autodiag`, `vpn_guard`, `plexcheck`, `slow_alert_job`, `fast_plex_job`, `hermes_watch` (section 7) work out the likely cause and send it with buttons: 🔌 Mount, 🔄 Restart, 📜 Logs, 🔵 Explain |
| **Hermes** | Anything else | Investigates with read-only tools on its own; any change, or a request outside the home network, needs your ✅ |
| **`/fix`** | The bot's own bugs | Records each unhandled exception, one alert per distinct error, live log, update, retry the deploy, restart, rollback |

Things the bot does **not** do by itself: restart a container, remount a drive or change the
VPN location without your tap (except rolling a failed location change back). The exceptions are
the ones you set up: `/schedule` starts and stops part-time containers in their window, and the
stream guard pauses `STREAM_PAUSE` containers while someone watches and unpauses them after.

</details>

## 10. Config and env files

Every secret sits in a git-ignored file on the machine. Each has a template in git with empty
values. **Never commit the real files, and never print them.**

<details>
<summary><b>Every env file and its template, and the rules</b></summary>

| File (git-ignored) | Template | Holds |
|---|---|---|
| `.env` (repo root) | written by `install.sh` | `PI_ROLES`, `COMPOSE_PROFILES` |
| `scripts/gsbot/.env` | `scripts/gsbot/.env.example` | Bot token, owner id, Jackett, qBittorrent, Plex, Jellyfin, Sonarr/Radarr, TMDb, Anthropic keys; `LOCAL_AI_URL`, `HERMES_URL`, `MEDIA_HOST`; every job interval |
| `qbittorrent/vpn.env` | `qbittorrent/vpn.env.example` | VPN provider, type, WireGuard key and address, countries/cities, LAN subnet |
| `cloudflared/tunnel.env` | `cloudflared/tunnel.env.example` | Cloudflare Tunnel token |
| `config/kometa/config.yml` (live copy in `/mnt/HDD/appdata/kometa/`) | `config/kometa/config.yml.template` | Plex, TMDb and other keys for Kometa |
| `scripts/offsite/offsite.env` | `scripts/offsite/offsite.env.example` | Offsite box login and SSH |
| `watchsync/watchsync.env` | `watchsync/watchsync.env.example` | Plex and Jellyfin tokens for watch sync |
| `kagentdb/db.env` | `kagentdb/db.env.example` | Hermes memory database passwords |
| `scripts/gsbot/*.json` | none | Bot state: subscribers, alerts, sessions, usage |
| `docker-compose.override.yml` | `media/docker-compose.quicksync.yml` | Machine-specific compose additions |

Rules:

- A new setting goes into the matching `.example` file with an empty value.
- Bot settings are read with safe defaults, so a missing value never stops the bot.
- `config/kometa/libraries.yml` **is** in git: it holds collections, not keys.
  `apply-config.sh` merges its `libraries:` and `settings:` into the live config and keeps the keys.
- README → "API keys: where each one goes" lists every key and where to get it.

</details>

## 11. CI and code review

Crucial checks run on the Pi's own runners; optional ones run on the PC or GitHub. The AI gate merges a clean PR by itself, except PRs that touch protected paths or other files only the owner may merge (README → "AI code review + auto-merge"), which need the owner's merge. **A merge to `main` is a deploy.**

<details>
<summary><b>Check tiers, the CI switch, every workflow, what the gate won't merge</b></summary>

The PC isn't always on, so the checks are split. **Crucial** ones guard the Pi and run on the Pi's own
runners (`scripts/ci/install-pi-runner.sh`, label `pi`): the scripts tests, the bot tests, the Pi-hole test and
picc (the scripts tests go to NpuLaptop's `pad-ci` runners while it's online, else to the PC's `pc-ci` runners while `PC_CI=on`). The AI review, merge gate and PR updater run on a second Pi runner (`scripts/ci/install-pi-gate-runner.sh`, label
`pi-gate`), from `main`'s copy only. **Optional** ones guard Hermes, the cluster and the WhatsApp bot and run on the PC's runners
(`hermes/ci/install-ci-runner.sh`, label `pc-ci`) or GitHub's (`hermes-image`, `compose-smoke`, `ps1-check`, `pihole-deploy-test`).
While the PC is away (`PC_CI=off`), a PR's `helm`, `terraform` and `compile` run on the Pi's runner instead.
Dependabot's PRs run on `pc-ci-dep`: a fresh runner for every job, so outside code can't leave anything behind.

The tier of each check is the third column of `.github/scripts/required-checks.tsv`. The gate never skips a
crucial check. An optional one that hasn't started 15 minutes into the gate (PC off) is skipped and named in
the merge comment; one that started is waited for, and one that failed still blocks. `ci-alert.yml` sends a
Telegram message if an optional check later fails on `main` or on a merged PR.

**When GitHub's runners or Codex run out.** `scripts/ci_switch.py` runs on the Pi every 10 minutes
(`sudo bash scripts/install-ci-switch.sh`, as the owner with their `gh` sign-in) and flips three repo variables:
- `HOSTED_CI`: when GitHub refuses a job for billing (spending limit reached), `off`. `build`, `smoke` and `parse`
  then run on the PC's runners as far as they can: the Hermes tests (on the image's Python version) and a check
  that the Dockerfile's files are there; the compose file check and the containers a change affects; the
  firmware tests and the PowerShell 7 parse (plus a check for syntax Windows PowerShell 5.1 can't read). What
  needs Docker or Windows (the image build, starting the containers, the 5.1 parse) is left with a "Waiting for
  GitHub's runners" warning (on `main`, `hermes-image` fails instead: `hermes/build-on-pc.sh` builds it), and the refused runs start again on the PC (`pihole-deploy-test` is skipped instead: it needs Docker). While it's off, every 3 hours `hosted-probe.yml` tries one line on GitHub's runners (a refused job costs
  nothing). Once that runs, `on`, and the waiting runs of open PRs and of `main` start again on GitHub's runners.
- `CODEX_GITHUB`: when Codex posts its usage-limit notice, `off`. The gate then treats Codex as at its limit on
  every PR and goes straight to the review on the Pi (Codex, then Claude). When Codex finishes a review again
  (it still looks at new PRs by itself), `on`.
- `PAD_CI`: `on` while a `pad-ci` runner on NpuLaptop is online, so the `scripts` check runs there and the Pi's
  runner is free. `off` when it goes offline; a scripts check still waiting for it is started again on the Pi.
  Unset until NpuLaptop's runner is set up (`sudo bash hermes/ci/install-ci-runner.sh --pad`).
- `PC_CI`: `on` while one of the PC's `pc-ci` runners is online (and `MAINTENANCE` has no `pc`). With NpuLaptop
  off, the `scripts` check then runs on the PC instead of waiting for the Pi's one runner; NpuLaptop still goes
  first when it's on. The short `secrets` and `lists` jobs go to the PC with it (never to NpuLaptop), so the
  Pi's runner keeps only the bot and Pi-hole tests. `off` when the PC goes away; a check still waiting for
  it is started again. While it's `off`, a PR's `helm`, `terraform` and `compile` run on the Pi's runner
  instead of waiting for the PC, and a run that has waited 15 minutes for the PC is started again there
  (pushes to main and `pwsh` stay on the PC).

Each flip is a Telegram message. Set a variable by hand and it sticks until something newer happens;
`CI_SWITCH=off` stops the flipping. `python3 scripts/ci_switch.py --status` shows what it sees.

| Check | Tier | Runs on |
|---|---|---|
| `scripts`, `secrets`, `pi`, `pihole`, `lists`, `test` (picc) | crucial | Pi (`scripts` on NpuLaptop while `PAD_CI=on`; `scripts`, `secrets` and `lists` on the PC while `PC_CI=on`) |
| `helm`, `terraform`, `compile` | optional | PC (a PR's on the Pi while `PC_CI=off`) |
| `build`, `smoke`, `parse` | optional | GitHub (the PC while `HOSTED_CI=off`) |
| `deploy-pihole` (`pihole-deploy-test.yml`) | optional | GitHub (skipped while `HOSTED_CI=off`) |

| Workflow | What it checks |
|---|---|
| `bot-check.yml` (Bot compiles) | Every bot module compiles and the tests pass |
| `bot-pi-test.yml` | Bot tests on a self-hosted runner on the Pi |
| `pi-checks.yml` | The scripts tests (`scripts/tests`, `hermes/ci/tests`, `hermes/status/tests`, all of them each time) and shell syntax, on the Pi (on NpuLaptop while `PAD_CI=on`, else on the PC while `PC_CI=on`). A PR that only touches the bot, whatsapp-bot, picc or docs runs just the old-script-path test (`scripts/ci/scripts_check_scope.py`). The `lists` job checks new blocklists when a PR changes `config/pihole/` (`scripts/pihole_list_vet.py`) |
| `ci-alert.yml` + `.github/scripts/resume-gate.sh` | Telegram when an optional check fails on `main` or on a merged PR; when one of the Pi's check workflows finishes on a PR whose merge gate is waiting (status `ai-review-gate` pending), re-runs that gate |
| `ci-weekly.yml` | Sundays on the Pi gate runner: one Telegram message on the week's CI: PRs the gate holds, checks failing now or often, PC checks skipped while the PC was off, runners whose jobs got no runner, Codex asks and reviews on the Pi (Run workflow → dry run to preview) |
| `compose-smoke.yml` | Starts the services a change touches (`scripts/ci/affected.py`) with dummy env files |
| `pihole-deploy-test.yml` | On GitHub's runners, only when a PR changes the deploy script or the Pi-hole scripts: the real `pi-deploy.sh` against a temp clone with real Docker (`scripts/ci/tests/test-pi-deploy-pihole.sh`): a good Pi-hole change is swapped in, a broken one keeps the live one, DNS failing after the swap rolls back. Skipped while `HOSTED_CI=off`. Not on the Pi: it needs Docker and port 53, which the live Pi-hole holds |
| `checks.yml` | Helm, Terraform and compose-sync checks, plus the PowerShell 7 parse, on the PC. Terraform and its providers are kept on the runner (`scripts/ci/terraform-check.sh`), so HashiCorp's servers being down doesn't fail it |
| `picc-check.yml` | picc's tests, on the Pi |
| `whatsapp-bot-test.yml` | The WhatsApp bot's tests (`npm test` in `whatsapp-bot/`), on the PC |
| `ps1-check.yml` | PowerShell scripts parse |
| `hosted-probe.yml` | One line on GitHub's runners: do they take jobs again? Started by `scripts/ci_switch.py` while `HOSTED_CI=off` |
| `hermes-image.yml` | Builds the Hermes SSH tool image when `hermes/ssh-mcp/` changes. Fails on `main` when no image could be built (`HOSTED_CI=off`): `bash hermes/build-on-pc.sh` on the Pi builds it on the PC |
| `hermes-health.yml` | On the PC's own runner: Hermes is Ready after each Argo CD sync (one timed question), hourly check, Telegram when down |
| `ai-review.yml` + `.github/scripts/ai-review-gate.sh` | AI review of every PR; merges a clean one by itself, after its checks pass with no open Codex comments (risky PRs also wait for a Codex review), unless it touches protected paths or other files only the owner may merge. While the Pi's checks are still queued it ends instead of holding the Pi's gate runner (its job shows as cancelled, not green), and `ci-alert.yml` wakes it (`GATE_PARK`) |
| `pr-update.yml` | On the Pi gate runner: when `main` changes, merges it into your open PRs and pushes only the ones in conflict (`PR_UPDATE=all` pushes every one); Claude on the Pi fixes a conflict (cheapest model, conflicted spots only), and one it can't fix gets a PR comment and Telegram (`PR_UPDATE=conflicts` or `off`) |
| `docs-sync.yml` | After a merge (one run per burst), a no-AI check (`scripts/docs_check.py`) finds docs pointing to things that are gone and `scripts/docs_targets.py` picks the docs to look at; Claude opens a docs-only PR when the docs no longer match and merges it (`DOCS_SYNC=off` stops the PRs, `DOCS_SYNC_AUTOMERGE=off` the merge) |
| `public-docs-sync.yml` | Last job of docs-sync when docs changed, copies the docs to the public `homelab-as-code`, cleaned (`scripts/public_docs_sync.py`) and leak-checked, as a PR there you merge (`PUBLIC_DOCS_SYNC=off` to stop) |
| `public-live-data.yml` | On the Pi gate runner, every 30 minutes: counts-only live figures (`.github/scripts/live-snapshot.py`) for the public demo site, on `homelab-as-code`'s `live-data` branch (`PUBLIC_LIVE_DATA=off` to stop) |
| `issue-first-look.yml` | On the Pi gate runner: each issue you open (the bot's `/fix` → Report too) gets one comment with a summary, the likely cause with `file:line` pointers and a next step, from free Gemini (label `no-first-look` to skip) |

**The AI gate never merges by itself** when a PR touches `.github/`, `.gitignore`, the deploy
scripts, `cloudflared/`, `qbittorrent/vpn*`, any `.env*` file or secret-looking paths, changes
lines that mention secrets, has more than 600 changed lines, or isn't opened by the repo owner.
Those need the owner's merge. Remember: **a merge to `main` is a deploy** within seconds.

</details>

## 12. How to add or change a service

Add it to `docker-compose.yml` like its neighbours, mirror it in Helm, merge: the deploy starts it.

<details>
<summary><b>The step-by-step checklist</b></summary>

1. **Add the service to `docker-compose.yml`** in the right group, following its neighbours:
   - `container_name`, an image, `profiles: ["<role's profile>"]`
   - `labels: pi.group=…`, `pi.network=…`
   - `mem_reservation`, `mem_limit`, `cpus`, `cpu_shares`, `logging: *logging`,
     `restart: unless-stopped`
   - `healthcheck:`, `security_opt: [no-new-privileges:true]` and `cap_drop: *cap_drop`, or a reason
     listed in `scripts/tests/test_compose_hardening.py` (the test fails without one)
   - config under `/mnt/HDD/appdata/<name>`, media under `/storage`
   - if it must go through the VPN: `network_mode: "service:gluetun"`, the `depends_on` block
     the other VPN containers use, and publish its port on **gluetun**, not on itself
2. **New role?** Add a line to `ROLE_TABLE` in `scripts/roles.sh` (and to `ALL_ROLES`).
3. **Secrets?** Put them in a git-ignored env file with a `.example` template, list it in
   `.gitignore` and in `CLAUDE.md`'s secrets list.
4. **Mirror it in Helm**: `helm/pi-stack/values.yaml` (the healthcheck as `probe:`, `cap_drop` as `capDrop:`). Then
   `python3 helm/pi-stack/ci/check-compose-sync.py` must pass.
5. **Check**: `docker compose config` locally; CI runs the smoke test for the services you touched, and `scripts/ci/sandbox-test.sh` (on a throwaway machine) starts them as the Pi's arm64 images before the PR opens.
6. **Should the bot watch it?** Containers with a restart policy are already covered by `/diag`.
   If it runs on the media PC, add it to `DEFAULT_MEDIA_CONTAINERS` in `media_host.py`.
7. **Document it** in README → "Docker Services" and in the table at the top of the compose file.

Merging deploys it: `pi-deploy.sh` sees `docker-compose.yml` changed and runs
`docker compose up -d`, which starts only this machine's profiles.

**Changing a service** works the same: edit the compose file, keep Helm in sync, merge. Only the
services whose definition changed are recreated.

</details>

## 13. How to add a bot command

One module with `register(app)`, called from `gsbot2.py`, plus one line in `menu.py`'s `SECTIONS`.
The full checklist is in `CLAUDE.md` → "Adding a gsbot feature".

<details>
<summary><b>The steps</b></summary>

1. New module `scripts/gsbot/<feature>.py` with `register(app)`: its `CommandHandler`s and one
   `CallbackQueryHandler` with a prefix nobody else uses
   (`grep -n 'pattern=r"\^' scripts/gsbot/*.py`).
2. Call `<feature>.register(app)` in `gsbot2.py`'s `main()`, before the generic `on_button`,
   and add a line to `HELP_TEXT`.
3. Add one line to `SECTIONS` in `menu.py`.
4. Settings from env vars with safe defaults, new ones in `.env.example`; owner-only actions check
   `TELEGRAM_ALLOWED_USER_ID`; AI through `local_ai.ask()`, never an API directly.
5. `cd scripts/gsbot && python -m py_compile *.py`. A syntax error would stop the bot, and with it
   Telegram access (the deploy rolls it back, but don't rely on that).
6. Tests in `scripts/gsbot/tests/`, docs in `scripts/gsbot/README.md`.

</details>

## 14. Troubleshooting

| Symptom | Look at | Likely fix |
|---|---|---|
| A merge didn't reach the Pi | `journalctl -u pi-github-webhook -n 50` (the fallback check also deploys within 5 min) | Local edits on the Pi (`git status`, then `git stash`), GitHub unreachable, or the Pi has its own commits |
| "🚀❌ new bot code doesn't compile" | The error in the message | Fix the code on a branch; the Pi stayed on the old commit |
| Bot silent | `systemctl status gsbot`, `journalctl -u gsbot -n 100` | A crash at start gives 🛟 rescue mode (`/fix` answers, with the error); otherwise systemd restarts it every 10 s. A missing `TELEGRAM_BOT_TOKEN` stops it at start |
| Downloads stuck, no internet in qBittorrent | `/vpn`, `docker logs gluetun --tail 50` | VPN down: check `vpn.env`, try `/vpn` → Reconnect or another country |
| "port is already allocated" on deploy | The deploy message names the program | Something outside Docker holds the port (e.g. a jackett or qbittorrent system service): `sudo systemctl disable --now <it>` |
| Plex doesn't see new files | `/mediacheck` | Container bound to an old or empty pool: restart it from the button |
| Jellyfin: "EBML header parsing failed", "0x00 at pos 0" | `/brokenfiles` → 🔍 Check the whole library | The file's start is empty (unfinished or damaged download): the bot re-checks the torrent or offers a Sonarr/Radarr re-download |
| A download that didn't come from the bot won't play | `/librarysort` → 🔄 Check now | It sat in qBittorrent's default folder; the bot moves it into Movies/Shows (not Sonarr/Radarr categories, nor tagged `no-library`) |
| A drive missing | `/diag`, `lsblk -f`, `dmesg` | USB disconnect or under-voltage; 🔌 Mount from `/diag`; filesystem errors need `fsck` |
| A container keeps restarting | `/diag` → 📜 Logs → 🔵 Summarize | Out of memory (raise its `mem_limit`), missing folder, port in use |
| A container broke after the weekly update | `/updates`, `bash scripts/safe-update.sh --status` | `bash scripts/safe-update.sh --rollback <service>` |
| Pi slow or hot | `/top`, `/temps`, `/stream` | Usually Plex or Jellyfin converting video; check the streaming client's quality setting |
| The bot itself misbehaves | `/fix` → recent errors, live log | `/fix` → Restart, or ⏪ Rollback after a bad update |
| No AI answers | `/ai status`, `/hermes status` | The PC is off or asleep; `/ai wake`. `/ai` falls back to Claude |

Logs: auto-update `journalctl -u pi-github-webhook`; bot `journalctl -u gsbot`; safe-update
`/opt/logs/safe-update/updates.log`; weekly maintenance `/opt/logs/weekly-maintenance.log`;
any container `docker logs <name> --tail 50`.
