# 🍓 homelab-as-code: a home media server kept as code

Plex, Jellyfin, the *arr apps, qBittorrent behind a VPN, Pi-hole, a Telegram bot that runs it all,
and Hermes, a local AI agent that fixes things after you approve. Everything is in this repo:
merge to `main` and the Pi deploys it within seconds.

**[Try the interactive demo](site/index.html)**: replay a pull request through checks, AI review, deploy and rollback, explore the whole lab and its self-hosted runners, and click around a Pi dashboard. Every number in it is made up. Once GitHub Pages is on (Settings → Pages → Source: GitHub Actions), `.github/workflows/pages.yml` publishes it at `https://<user>.github.io/<repo>/`.

> Each section below is a short summary. Click **▸ Details** to expand the full instructions.

<table>
<tr>
<td width="33%"><img src="docs/images/bot-menu.png" alt="The Telegram bot's demo menu"></td>
<td width="33%"><img src="docs/images/bot-status.png" alt="The bot's /status reply in demo mode"></td>
<td width="33%"><img src="docs/images/bot-vpn.png" alt="The bot's /vpn reply in demo mode"></td>
</tr>
<tr><td colspan="3" align="center"><sub>The Telegram bot's <code>/demo</code> showcase, for showing the bot to people (made-up data, rendered from <code>scripts/gsbot/tgsim.py</code>). The real menu has fewer buttons.</sub></td></tr>
</table>

## 🗺️ How it fits together

```mermaid
flowchart LR
    you(["📱 You on Telegram"])
    gh[("🐙 GitHub · main")]
    net(("🌍 Internet"))

    subgraph PI["🍓 Raspberry Pi (always on)"]
        bot["gsbot<br/>Telegram bot"]
        deploy["pi-deploy.sh<br/>auto-update"]
        vpn["Gluetun VPN"]
        dl["qBittorrent · Jackett<br/>FlareSolverr"]
        arr["Sonarr · Radarr · Bazarr"]
        media["Plex · Jellyfin · Kometa"]
        dns["Pi-hole"]
        db[("kagent-db<br/>Hermes memory")]
    end

    sb["☁️ Offsite box<br/>downloads + seeds"]

    subgraph PC["💻 LAN PC (GPU)"]
        hermes["Hermes agent<br/>kagent + Ollama"]
    end

    you <--> bot
    gh -- "webhook on merge" --> deploy
    bot -- "manages" --> media & arr & dl
    arr --> dl --> vpn --> net
    arr & bot -- "send torrents" --> sb
    sb -- "copy home every 10 min" --> media
    media -- "Cloudflare Tunnel" --> net
    bot -- "/hermes, /ai" --> hermes
    hermes -- "SSH tools" --> PI
    hermes --- db
```

## 🚀 Quick start

```bash
git clone https://github.com/your-github-user/homelab-as-code.git ~/homelab-as-code && cd ~/homelab-as-code
./install.sh            # tick this machine's roles; it asks only for the keys those roles need
docker compose ps       # check the containers are up
```

Fresh SD card? Run the recovery script first (see [Rebuild a Pi from scratch](#-rebuild-a-pi-from-scratch-pi-recovery-setupsh)).

## 🧩 Roles

| Role | Runs | Usually on |
|---|---|---|
| `agent` | Telegram bot + auto-update (systemd) | Pi |
| `ai-agent` | Hermes on kagent/minikube + Ollama | a PC |
| `media-server` | Plex, Jellyfin, Kometa (+ Cloudflare Tunnel) | Pi today, mini PC later |
| `downloader` | qBittorrent, Sonarr, Radarr, Bazarr, Jackett, FlareSolverr (adds `vpn`) | Pi today, mini PC later |
| `vpn` | Gluetun, kill switch built in | with the downloader |
| `dns` | Pi-hole for the house | Pi |
| `ai-memory` | kagent-db (Postgres + pgvector) | Pi |
| `monitoring` | Grafana + VictoriaMetrics + node-exporter + container stats, CI runners, offsite box and uplink exporters | Pi |

## 🐳 Services

| Service | Port | What it does |
|---|---|---|
| Plex / Jellyfin | 32400 / 8096 (host network) | media servers |
| Sonarr / Radarr / Bazarr | 8989 / 7878 / 6767 | shows, movies, subtitles |
| qBittorrent / Jackett / FlareSolverr | 8080 / 9117 / 8191 (via the VPN; 8191 on the machine itself only) | downloads and indexers |
| Pi-hole | 53, 8053 | ad blocking |
| kagent-db | 5432 (password) | Hermes's memory |
| Grafana | 3000 (password) | dashboards: the Pi and each container |
| Kometa, watchsync, cloudflared, Gluetun | none | collections, watch sync, tunnel, VPN |

<details>
<summary><b>All services, with roles</b></summary>

| Service | Role | Port | Purpose |
|---|---|---|---|
| Plex | media-server | host network (32400) | media server |
| Jellyfin | media-server | host network (8096) | media server |
| Kometa | media-server | — | collections + overlays (03:00 daily) |
| cloudflared | media-server (remote), or any role with `--remote yes` | — | Jellyfin from anywhere |
| watchsync | media-server (watchsync) | — | watched + resume position Jellyfin ⇄ Plex, every 30 min |
| Sonarr / Radarr | downloader | 8989 / 7878 | shows / movies |
| Bazarr | downloader | 6767 | subtitles |
| Jackett + FlareSolverr | downloader | 9117 / 127.0.0.1:8191 | torrent indexers |
| qBittorrent | downloader | 8080 (behind the VPN) | downloads |
| Gluetun | vpn | — | the VPN; starts first, the three above wait for it |
| Pi-hole | dns | 53, 8053 | ad blocking for the house |
| Grafana | monitoring | 3000 | dashboards |
| VictoriaMetrics, node-exporter, docker-stats | monitoring | 127.0.0.1 only | keep 90 days of numbers: the Pi's, and each container's |
| socket-proxy-ro | monitoring | — (no network) | docker-stats' read-only way to Docker |
| ci-runners | monitoring | 127.0.0.1 only | the repo's CI runners and jobs, read from GitHub every minute ("CI runners" dashboard) |
| offsite-exporter | monitoring | 127.0.0.1 only | the offsite box sync's copies, disk use and errors ("Offsite box" dashboard) |
| uplink-exporter | monitoring | 127.0.0.1 only | the Pi's way out, probed every 30 s: router, internet, DNS, the Cloudflare tunnel, Jellyfin from outside, re-sent packets ("Uplink" dashboard) |
| status-page | monitoring | 127.0.0.1 only | the public status page, figures only ([section](#-public-status-page)) |

The recovery script's built-in default stack (Portainer, Pi-hole, NGINX…) is only
used when no compose file exists yet.

</details>


## 📚 Docs

| Read this | For |
|---|---|
| [site/index.html](site/index.html) | The interactive demo on made-up data (GitHub Pages) |
| [docs/HOW_IT_WORKS.md](docs/HOW_IT_WORKS.md) | Start here: every part and how they fit |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | The bot, Hermes and the local LLM, with diagrams |
| [docs/HOMELAB.md](docs/HOMELAB.md) | The whole home lab: every machine, its OS and its apps, with diagrams |
| [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) | Deploy, verify and recover the Pi |
| [scripts/gsbot/README.md](scripts/gsbot/README.md) | The Telegram bot: every command |
| [hermes/README.md](hermes/README.md) | Hermes, the IT agent |
| [picc/README.md](picc/README.md) | picc, the terminal dashboard |
| [whatsapp-bot/README.md](whatsapp-bot/README.md) | The WhatsApp translator bot (English ↔ another language) |
| [helm/pi-stack/README.md](helm/pi-stack/README.md) | The stack on Kubernetes |
| [pi/README.md](pi/README.md) | Samba shares and the Pi's own files |
| [pc/README.md](pc/README.md) | The LAN PC: power and OS switching, repo auto-update, plus Ansible jobs run from the handheld or a phone |
| [handheld/README.md](handheld/README.md) | The retro handheld (muOS): game saves backed up to the Pi on every Wi-Fi connect |

---

## ⚙️ Setup

### 🔑 API keys: where each one goes

No key ever goes in git. Each one lives in a git-ignored file next to its `.example` template: copy, fill in, `chmod 600`. Send `/keys` to the bot to see which are set or missing.

<details>
<summary><b>Every key, its file, and where to get it</b></summary>

No key is ever put in `docker-compose.yml` or committed. Each one goes in a git-ignored
file on the Pi, made by copying the `.example` template next to it. Do this once after
cloning, from the repo folder:

```bash
cp qbittorrent/vpn.env.example     qbittorrent/vpn.env        # needed before docker compose up
cp scripts/gsbot/.env.example      scripts/gsbot/.env         # the Telegram bot
cp kagentdb/db.env.example         kagentdb/db.env            # only for the Hermes memory DB
cp cloudflared/tunnel.env.example  cloudflared/tunnel.env     # only for Jellyfin from anywhere
                                                              # watchsync/watchsync.env: watchsync/setup.sh writes it
cp scripts/offsite/offsite.env.example scripts/offsite/offsite.env   # only with an offsite box
chmod 600 qbittorrent/vpn.env scripts/gsbot/.env kagentdb/db.env cloudflared/tunnel.env scripts/offsite/offsite.env
```

To see them all later (set or missing, fingerprint, age, rotate/expiry, never the values), send
`/keys` to the bot; `/apilogs` shows which APIs the bot calls and which fail. The full list is
`scripts/gsbot/keys_inventory.json` (gsbot README → section 18).

Then open each file with `nano` and fill in the lines below. Write `KEY=value` with
nothing after the value (a `# comment` on the same line becomes part of the value).

#### Docker stack (`docker compose up -d`)

| Key | File | Where to get it |
|---|---|---|
| `WIREGUARD_PRIVATE_KEY` (or `OPENVPN_USER` / `OPENVPN_PASSWORD`) | `qbittorrent/vpn.env` | Your VPN provider. Surfshark: website → VPN → Manual setup → Router → WireGuard → Generate key pair → the **private** key. See [VPN setup](#setup-surfshark). Required: the stack won't start without this file. |
| `POSTGRES_PASSWORD` | `kagentdb/db.env` | Make one up: `openssl rand -hex 24`. Only if you run Hermes. See [Hermes memory](#-hermes-memory-on-the-pi-kagent-db). |
| `JPW_SERVER_TOKENS` (Plex token + Jellyfin API key) | `watchsync/watchsync.env` | `watchsync/setup.sh` asks for both and writes the file. See [Sync watch progress](#-sync-watch-progress-between-jellyfin-and-plex). |
| `TUNNEL_TOKEN` | `cloudflared/tunnel.env` | Cloudflare dashboard → Zero Trust → Networks → Tunnels → your tunnel → the token in the `docker run … --token` command. See [Jellyfin from anywhere](#-jellyfin-from-anywhere-cloudflare-tunnel). |

Jackett, qBittorrent, Plex, Jellyfin and the *arr apps make their own keys the first
time they start. Open their web UI once, then copy the key into the bot's `.env` (below).

#### Telegram bot (`scripts/gsbot/.env`)

Only `TELEGRAM_BOT_TOKEN` is needed to start. Each other key turns on the features next to it.

| Key | Turns on | Where to get it |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | the bot (required) | Telegram → @BotFather → `/newbot` |
| `TELEGRAM_ALLOWED_USER_ID` | owner-only commands (`/fix`, `/claude`, `/vpn`…) | your numeric id: message @userinfobot |
| `JACKETT_API_KEY` | `/dl` search | Jackett web UI (`http://<pi>:9117`) → "API Key" box, top right |
| `QBIT_USER`, `QBIT_PASS` | downloads, `/downloads` | qBittorrent web UI (`http://<pi>:8080`) → Tools → Options → Web UI |
| `PLEX_TOKEN` | `/mediacheck`, `/stream`, rescans, 🎯 For you in `/discover` | Plex Web → any movie → ⋯ → Get Info → View XML → `X-Plex-Token=…` at the end of the address |
| `JELLYFIN_API_KEY` | Jellyfin in `/stream`, rescans | Jellyfin → Dashboard → API Keys → + |
| `TRAKT_CLIENT_ID` | 🦄 and 🔥 in `/discover` (`trending.py`), optional | trakt.tv → Settings → API apps → Client ID (empty = TMDb only) |
| `TMDB_API_KEY` | `/discover`, `/tonight` | themoviedb.org → Settings → API → "API Key" (same key as Kometa's `tmdb: apikey`) |
| `ANTHROPIC_API_KEY` | the Claude fallback for `/ai` (and `/claude` only with `CLAUDE_AUTH=key`) | console.anthropic.com → API Keys → Create Key (`sk-ant-…`). `/claude` normally uses the `claude` CLI installed on the Pi with its own login (`claude` → /login); see `scripts/gsbot/README.md` section 8. |
| `GITHUB_TOKEN` | `/fix` → Report opens a GitHub issue | github.com → Settings → Developer settings → Fine-grained tokens → this repo, Issues: read and write |
| `GHR_GITHUB_TOKEN` | `/ghr` (self-hosted runners, their jobs and logs; falls back to `GITHUB_TOKEN`) | same page → this repo, Administration: read-only and Actions: read-only (gsbot README → section 22) |
| `UPLINK_HEARTBEAT_URL` | `/uplink` outside heartbeat (optional; pings stop when the Pi is gone) | healthchecks.io (or similar) → new check, period 5 min → its ping URL. Secret: never printed (gsbot README → section 25) |
| `JACKETT_ADMIN_PASSWORD` | `/trackers` logins | only if you gave Jackett an admin password |
| `LOCAL_AI_URL`, `HERMES_URL` | `/ai`, `/hermes` | not keys: the address of your PC (`scripts/gsbot/README.md` → 10 and 13) |

`/codex` signs in with `bash scripts/gsbot/install-codex.sh` (no key in `.env`). The offsite box
sync reuses the Telegram, Plex and Jellyfin keys from this file. After changing `.env`, use
`/fix` → Restart in Telegram (or `sudo systemctl restart gsbot` over SSH).

#### Kometa (`/mnt/HDD/appdata/kometa/config.yml`)

Kometa reads its own YAML, not an env file. On a fresh install:

```bash
cp config/kometa/config.yml.template /mnt/HDD/appdata/kometa/config.yml
nano /mnt/HDD/appdata/kometa/config.yml       # plex: token  and  tmdb: apikey  are required
bash config/kometa/apply-config.sh            # adds this repo's libraries/settings, keeps your keys
```

Use the same Plex token and TMDb key as above. The other keys in the template (OMDb,
MDBList, Trakt…) are optional.

#### Offsite box (`scripts/offsite/offsite.env`)

`OFFSITE_QBIT_URL`, `OFFSITE_QBIT_USER`, `OFFSITE_QBIT_PASS` and the SSH details come from
the offsite box's control panel. See [Offsite box sync](#set-it-up-once-the-offsite-box-is-ordered).

#### WhatsApp translator bot (`whatsapp-bot/.env`)

`LOCAL_AI_URL` (Ollama on the PC, tried first) and `ANTHROPIC_API_KEY` (console.anthropic.com, the backup);
the installer copies both from `scripts/gsbot/.env`. `whatsapp-bot/install.sh` creates the file and fills in
`CHROMIUM_PATH`. The WhatsApp login itself is in `whatsapp-bot/session/` (git-ignored, treat it like a
password). Voice notes are optional: `WHISPER_URL` points at Whisper on the PC (pc/whisper/).
See [whatsapp-bot/README.md](whatsapp-bot/README.md).

#### GitHub repo secrets (AI code review)

Not on the Pi: GitHub → this repo → Settings → Secrets and variables → Actions.
`GEMINI_API_KEY` (free key from aistudio.google.com → Get API key) runs the review and the first look at new issues.
`CLAUDE_CODE_OAUTH_TOKEN` (or `ANTHROPIC_API_KEY`) runs the [docs sync](#-docs-sync-after-each-merge).
`TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` (your user id) are optional, for the
Telegram message. See [AI code review](#-ai-code-review--auto-merge).

#### Hermes on the PC

Hermes needs no API key (it runs on local Ollama). Its GitHub token and SSH key are
Kubernetes secrets that `hermes/install.sh` (Linux) and `hermes/wsl/setup.sh` (Windows) ask for: see [hermes/README.md](hermes/README.md).

</details>


### 🧩 Roles: what each machine does (`./install.sh`)

`./install.sh` picks this machine's roles, asks only for what they need, and starts their containers. Also covers Helm, moving media to the mini PC, and Hermes on a PC.

<details>
<summary><b>Installer options, Helm, mini PC, Hermes</b></summary>

The stack is split into **roles**. One machine can have one role or several (today the Pi has
almost all of them; later the mini PC takes media + downloads and the Pi stays the watchman).

| Role | What it runs | Usually on |
|---|---|---|
| `agent` | Telegram bot **gsbot** + **auto-update** from GitHub (systemd): monitoring, alerts, `/fix`, `/claude` | Pi |
| `ai-agent` | **Hermes** IT agent: kagent on minikube + Ollama (`hermes/`) | a PC |
| `media-server` | Plex, Jellyfin, Kometa (+ optional Cloudflare Tunnel: Jellyfin from anywhere) | PC (Pi today) |
| `downloader` | qBittorrent, Sonarr, Radarr, Bazarr, Jackett, FlareSolverr. **Always adds `vpn`.** | PC (Pi today) |
| `vpn` | Gluetun: everything of the downloader goes through it, kill switch built in | with the downloader |
| `dns` | Pi-hole for the whole house | Pi |
| `ai-memory` | **kagent-db**: Postgres + pgvector, Hermes's chats and memory (compose profile `hermes`). The installer makes its password. | Pi (always on) |
| `monitoring` | **Grafana** on :3000 fed by VictoriaMetrics: CPU, memory, temperature, disks and each container, kept 90 days. About 250 MB. The installer makes its password. | Pi |

No updater runs on any machine: image updates come from the weekly `scripts/safe-update.sh` ("Safe container updates" below).

#### The installer

```bash
cd ~/homelab-as-code && ./install.sh
```

A menu (tick with space, Enter = OK): pick the roles → it asks only what those roles need
(VPN key, Cloudflare Tunnel token, Telegram bot token: typed in hidden, saved in git-ignored files
with `chmod 600`) → installs Docker if it's missing → sets up the agent services → starts the
containers. Roles you take away: their containers are stopped and removed (settings and media stay).

```bash
./install.sh --list                                   # the roles
./install.sh --show                                   # this machine's roles
./install.sh --roles media-server,downloader --yes    # no menu (scripts, ssh)
./install.sh --roles dns --dry-run                    # only print what it would do
```

It writes `PI_ROLES` and `COMPOSE_PROFILES` into `.env` next to `docker-compose.yml`, so a plain
`docker compose up -d` and the auto-update start exactly this machine's roles.

**Machines set up before roles existed:** the auto-update records once the roles of what is
running there (Plex → media-server, Gluetun → vpn…), so nothing changes for them. You get a
Telegram message when it does.

#### Kubernetes (Helm)

`helm/pi-stack` is the same stack with the same roles for k3s/minikube (`roles.mediaServer`,
`roles.downloader`, `roles.vpn`, `roles.dns`, `roles.remote`). qBittorrent, Jackett and FlareSolverr
share one pod with Gluetun (= `network_mode: service:gluetun`), and Gluetun is a native sidecar
that must be healthy first (= `depends_on: service_healthy`). Details and install:
[helm/pi-stack/README.md](helm/pi-stack/README.md). Every PR checks that the chart still matches
`docker-compose.yml` (`helm/pi-stack/ci/check-compose-sync.py`) and renders for every role mix.

#### Media on a second machine (the mini PC)

The media apps and the media drives move to the mini PC; the Pi keeps the bot, the auto-update,
Pi-hole, Hermes's memory and the Cloudflare Tunnel. The bot on the Pi reaches the mini PC over SSH, so Telegram works as
before (`/services` lists both machines, `/diag`, `/mediacheck`, `/vpn`, `/stream`, `/watchsync`, drive alerts
and the new-video scan look at the mini PC).

| Machine | Roles |
|---|---|
| Mini PC | `media-server`, `downloader` (+ `vpn`) |
| Pi | `agent`, `dns`, `ai-memory`, `monitoring`, and the tunnel (`--remote yes`) |

**Why the tunnel stays on the Pi:** it also brings GitHub's deploy messages to the Pi and the public status page to
visitors, and the Pi's uplink monitor, `/uplink` and the hotspot backup watch it there. Only Jellyfin's route changes.
The price: Jellyfin from outside needs both machines on, and stops for the minute the Pi restarts.

**The guided way** for a fresh Debian: `scripts/mediapc-setup.sh` does steps 1, 3, 4 and 5 below on the mini PC, plus what a
machine that stays on needs (firewall, own partitions for app data and transcodes, updates, start after a power cut). Every step says why, shows its commands
and their output, and waits for Enter where something is yours; run it again after a restart and it goes on where it
stopped. It runs over Wi-Fi and asks for the cable last. The repo is private, so the PC needs its key first:
```bash
mkdir -p ~/.ssh && ssh-keygen -q -t ed25519 -N '' -f ~/.ssh/github_deploy && cat ~/.ssh/github_deploy.pub
# add that line on GitHub: the repo → Settings → Deploy keys → Add (no write access), then:
sudo apt install -y git && GIT_SSH_COMMAND='ssh -i ~/.ssh/github_deploy' git clone git@github.com:your-github-user/homelab-as-code.git ~/homelab-as-code
bash ~/homelab-as-code/scripts/mediapc-setup.sh      # --status, --again <step>, --fast
```
It never touches the media drives: it refuses to partition while any drive but Debian's own is connected. Moving the
drives (step 2), the downloader role and linking the bot (steps 6 and 7) stay by hand.

1. **Mini PC:** Debian 13 (server, no desktop), a fixed address in the router (e.g. `192.168.1.4`),
   `sudo apt install git mergerfs`. In Debian's installer leave root's password empty, so your user gets `sudo`,
   and tick "SSH server" and "standard system utilities".
2. **Drives:** only after Debian is installed on the mini PC's own drive. Stop the media containers on the Pi
   (`docker compose stop`), unmount the drives, then put an NVMe stick into each free M.2 slot of the mini PC and every
   other drive on its USB. Nothing is formatted or copied: copy the drive lines of the Pi's `/etc/fstab` (the UUIDs and the
   mergerfs pools) to the mini PC's `/etc/fstab`, create the same mount folders, `sudo mount -a`. Check: `ls /storage/shows /storage/movies /mnt/HDD/appdata`.
3. **Repo + roles on the mini PC.** The repo is private, so give the PC its own read-only key first:
   ```bash
   ssh-keygen -t ed25519 -N '' -f ~/.ssh/github_deploy
   printf 'Host github.com\n  IdentityFile ~/.ssh/github_deploy\n' >> ~/.ssh/config
   cat ~/.ssh/github_deploy.pub     # GitHub → the repo → Settings → Deploy keys → Add (no write access)
   git clone git@github.com:your-github-user/homelab-as-code.git ~/homelab-as-code && cd ~/homelab-as-code
   ./install.sh --roles media-server,downloader     # installs Docker, then asks you to log out and in
   ./install.sh --roles media-server,downloader     # again after that: asks for the VPN key, starts everything
   ```
   Copy `config/kometa/config.yml` from the Pi if you use it. Not `cloudflared/tunnel.env`: the tunnel stays on the Pi,
   and with the same token on both Cloudflare would split the visitors between them.
   The installer also makes the shared folders (`/storage/shows`, `/mnt/HDD/downloads`, …) for user 1000 when
   they're missing: Docker would make them as root, and Sonarr, Radarr and qBittorrent couldn't write there.
   The downloader role starts qBittorrent too. If the offsite box does all the downloading, keep it off: add `qbittorrent:`
   with `scale: 0` under `services:` in the mini PC's `docker-compose.override.yml`, then `docker compose up -d`.

   **The tokens and keys**, any day after the repo is there: on the mini PC,
   `python3 ~/homelab-as-code/scripts/copy-tokens-from-pi.py 192.168.1.3`. It asks for the Pi's password once, copies the VPN, watch sync
   and offsite box settings, the offsite box's SSH key and four lines of the bot's `.env`, and says for each whether it's the same as on
   the Pi. It never shows a value and starts nothing. `--check` only compares, `--help` says what stays on the Pi and why.
4. **Hardware transcoding** (the i5's Quick Sync): `./install.sh` sets it up when it finds an Intel GPU. It copies
   `media/docker-compose.quicksync.yml` to `docker-compose.override.yml` (which also raises the Pi-sized memory caps) and writes
   `RENDER_GID`, the group that may open `/dev/dri/renderD128`, into `.env`. Leave that line there: every later
   `docker compose` command needs it. Then switch Quick Sync on in Jellyfin / Plex (steps in that file).
5. **Updates on the mini PC:** `sudo bash scripts/install-auto-update.sh`, once. It checks GitHub every 5 minutes and
   deploys a merge like the Pi does; no webhook or tunnel needed there. It has no bot, so it sends no Telegram
   messages: `journalctl -u pi-github-webhook -n 50` shows what it did.
   Then **the Pi lets go of the media roles** and keeps the tunnel (the media containers are removed; settings were on
   the drives, which moved): `./install.sh --roles agent,dns,ai-memory,monitoring --remote yes` on the Pi.
   Two settings point the tunnel at the mini PC:
   - Cloudflare → Zero Trust → Networks → Tunnels → `pi` → the `jellyfin` hostname: `http://192.168.1.4:8096`
     instead of `localhost:8096`. The `dashboard` ones stay.
   - Jellyfin → Dashboard → Networking → **Known proxies:** the Pi's address (`192.168.1.3`) instead of `127.0.0.1`, then
     restart Jellyfin. Without it every viewer from outside looks like one at home.
6. **Link the bot**, on the Pi: `bash scripts/link-media-pc.sh 192.168.1.4 <user>` (asks the mini
   PC's password once, shows its host key for you to confirm, points the bot's Plex / qBittorrent /
   Jellyfin / Jackett / Sonarr / Radarr addresses at it, backs up `.env` first). Telegram:
   `/fix` → Restart, then `/services` and `/diag`. At its end it also mounts the mini PC's TV recordings on the Pi
   (`scripts/media-recordings-mount.sh`, asks for `sudo`), so `/tvsubs` keeps making English subtitles.
   If `mediapc-setup.sh` turned password logins off there, allow them for this one step, on the mini PC:
   `sudo mv /etc/ssh/sshd_config.d/10-keys-only.conf ~/ && sudo systemctl reload ssh`, and move the file back after.
   LocalIndex in Jellyfin's search: the bot stays on the Pi, so tell both sides where the other is (`jellyfin/missing-titles/README.md`, the
   end of "German titles from LocalIndex"). Without it search works, only without LocalIndex.
7. **Hermes:** on the PC that runs Hermes (each of its systems has its own key):
   `ssh-copy-id -i ~/.ssh/hermes_pi_ed25519 <user>@192.168.1.4`. Then in `hermes/manifests/02-ssh-mcp.yaml` uncomment
   the `media` host and put in its address and host key. From then on "is jellyfin up?" and the other media
   questions go to the mini PC by themselves, and the rest to the Pi.

What the bot can do there: the same as on the Pi. Its key (`~/.ssh/gsbot_media_ed25519`) only
works from the Pi's address, and docker access is root-equivalent there, as it is on the Pi. One
thing it does not do over SSH: delete leftover download files after removing a torrent
(qBittorrent deletes its own files; the bot only cleans up on its own machine). Undo:
`bash scripts/link-media-pc.sh --unlink`.

#### The AI agent (Hermes) on a PC

| How | Command |
|---|---|
| Linux, everything | `bash hermes/install.sh --install-tools --firewall` |
| Windows (e.g. the gaming PC), in WSL 2 | `powershell -ExecutionPolicy Bypass -File hermes\wsl\install.ps1` (Administrator PowerShell) |
| Terraform for the cluster part (Linux) | `hermes/install.sh --no-cluster`, then `cd hermes/terraform && terraform init && terraform apply` |

Details: [hermes/README.md](hermes/README.md).

</details>


## ✨ Features

### 🛡 VPN for downloads (always on)

qBittorrent, Jackett and FlareSolverr reach the internet only through Gluetun, with a kill switch. `/vpn` in Telegram shows the status, changes country, and can follow your location.

<details>
<summary><b>Setup, the /vpn command, and tips</b></summary>

qBittorrent, **Jackett** and **FlareSolverr** run **inside the VPN container's network**
([Gluetun](https://github.com/qdm12/gluetun), the NETWORK section of `docker-compose.yml`), so:

- **Started in the right order.** Gluetun starts first; the three wait until it's healthy, and are
  restarted with it. One `docker compose up -d` in the repo folder starts everything.

- **Every download and every search goes through the VPN.** Trackers, tracker websites and peers see the VPN's IP,
  never your home IP.
- **Always on, with a kill switch built in.** If the VPN drops, qBittorrent has no internet at all, so it
  can't fall back to your home connection. It also restarts the VPN by itself when it stops working.
- **Not tied to one provider.** Surfshark is set up by default, but Gluetun supports ~30 providers (NordVPN,
  Mullvad, ProtonVPN, PIA…) and any WireGuard config file. Changing providers is a few lines in `vpn.env`.
- **Same addresses as before.** The VPN container publishes qBittorrent (8080) and Jackett (9117),
  so you, Sonarr/Radarr and the bot use the same addresses as before. FlareSolverr (8191) answers only on the
  machine itself: it has no login, and only Jackett needs it.

#### Setup (Surfshark)

1. Get a WireGuard key: on the Surfshark website, go to **VPN → Manual setup → Router → WireGuard → "I don't have a
   key pair" → Generate**, and copy the **private key**.
2. On the Pi, from the repo folder:
   ```bash
   cp qbittorrent/vpn.env.example qbittorrent/vpn.env && chmod 600 qbittorrent/vpn.env && nano qbittorrent/vpn.env
   ```
   Paste the key into `WIREGUARD_PRIVATE_KEY=` and pick a `SERVER_COUNTRIES`.
3. Start it, from the repo folder. Running downloads resume after a short restart:
   ```bash
   docker compose up -d
   ```
4. In **Jackett** (http://&lt;pi-ip&gt;:9117) → *FlareSolverr API URL*, set `http://localhost:8191`. They now share
   the VPN's network, so "localhost" is FlareSolverr. Click *Apply server settings*.
5. In Telegram send **`/vpn`**. It should say **🛡 protected** for qBittorrent, Jackett and FlareSolverr, with a VPN
   location that isn't your home IP.

**`vpn.env` must exist before anything starts:** Docker refuses to start the stack without it,
and auto-deploy tells you on Telegram.

#### `/vpn` in Telegram

- **Status:**
  - the location and IP that downloads appear from, next to your home IP
  - whether qBittorrent really is behind the VPN
  - the provider and location setting
- **🌍 Change location:** pick a country (25 buttons: Europe, US, Canada, Australia, Japan), or type `/vpn germany`, `/vpn uk`, `/vpn city Amsterdam`. If the new place
  doesn't connect within 2 minutes, the old one is put back automatically.
- **🔄 Reconnect:** a fresh connection in the same place, for when it's slow.
- **Guard (every 5 min):** it tells you if the VPN is down, if qBittorrent lost its link to it, or if the VPN IP
  ever matches your home IP. A leak alerts at once; everything else alerts after two checks. Each kind of problem is told once, a new kind is told even while another is open, and a failed send is tried again. Plus a message when it's fixed.
  It also fixes the common case itself: if the VPN is fine but Jackett, qBittorrent or FlareSolverr is stopped or still
  on an old VPN connection (Sonarr then says *Connection refused (gluetun:9117)*), it recreates them onto the VPN
  without a message. Only if one breaks again within 30 minutes are you told (`VPN_HEAL=0` turns the fix off).
  A disconnect alert starts with **🔌 VPN disconnected**. When the VPN reconnects by itself you get **🔄 VPN reconnected**
  with the new place, at most once every 30 minutes (`VPN_ALERT_QUIET`): more reconnects in that time are counted into
  the next alert, so a flapping connection can't flood Telegram.
- **📍 Follow my location (on by default):** share your location with the bot (📎 → Location, once or as Live
  Location) and it moves the VPN to your provider's servers in the country you're in, and the same city when there is
  one. You get **📍 Moving the VPN to …** and then **✅ Connected** or **❌ … back on …** (if the new place doesn't
  connect, the old one is put back). One lookup per shared location (OpenStreetMap's Nominatim, Photon as backup), with
  the coordinates rounded to about 1 km; Live Location is looked up again only after you moved 25 km or 30 minutes
  passed, and the VPN only restarts when the country actually changes. Only the country and city are kept, never the
  coordinates. When you stop sharing, the VPN stays where it is (`/vpn <your country>` to bring it home). Turn it off with the
  📍 button or `/vpn follow off`. A move pauses downloads for a minute or two (qBittorrent resumes by itself); Plex and
  Jellyfin aren't behind the VPN, so streams aren't touched.

#### Good to know

- **Slower seeding with Surfshark.** Surfshark doesn't offer port forwarding, so other peers can't connect *to*
  you. Downloads work normally; seeding is slower. Providers with port forwarding (e.g. ProtonVPN, PIA) avoid that.
- **Some tracker sites block VPN IPs** or show more captchas. FlareSolverr handles most of those. If one keeps failing,
  try another `/vpn` location.
- **`FIREWALL_OUTBOUND_SUBNETS`** in `vpn.env` (default `192.168.1.0/24`) lets these containers still reach your home
  network, e.g. a `.torrent` link that points at the Pi itself. Change it if your network isn't 192.168.1.x.
- **Update the VPN and qBittorrent together**, because what's behind it must restart along with the VPN
  (auto-deploy and `/vpn` do this for you):
  ```bash
  docker compose pull gluetun qbittorrent && docker compose up -d
  ```

</details>


### 🚫 Pi-hole (ad blocking for the whole house)

Point the router's DNS at the Pi. Admin page: `http://<pi>:8053/admin`. Not behind the VPN, so a VPN problem never takes the house offline.

<details>
<summary><b>Settings, updates, and what to do if the house loses internet</b></summary>

Pi-hole answers DNS for every device that uses the Pi as its DNS server. It is **not behind the VPN**
on purpose: if it were, every VPN restart or crash would take the whole house offline ("network but no
internet"). The VPN stays for downloads and searches only.

- **Turn it on for the house:** router → LAN / DHCP settings → DNS server = the Pi (`192.168.1.3`).
  The router keeps handing out IP addresses; Pi-hole's own DHCP is off (`FTLCONF_dhcp_active=false`).
- **Admin page:** `http://<pi>:8053/admin`. Set the password once with `docker exec pihole pihole setpassword`.
- **Upstream DNS:** Cloudflare and Quad9 (`FTLCONF_dns_upstreams`), with DNSSEC on.
- **Tuning:** the default 10000-answer cache (`FTLCONF_dns_cache_size`, set explicitly), 30 days of query history
  (`FTLCONF_database_maxDBdays`), written to disk every 5 minutes (`FTLCONF_database_DBinterval`).
- **Blocklists:** Pi-hole's default (StevenBlack) plus those in `config/pihole/adlists.txt` (HaGeZi Multi
  NORMAL, for trackers and telemetry). Every deploy adds any missing list and rebuilds
  gravity; lists are never removed or switched back on, so changes made in the admin page or picc stay.
  Check by hand: `bash scripts/pihole-adlists.sh --check`.
- **Allowlist:** the domains in `config/pihole/allowlist.txt` (Jellyfin, Plex sign-in, the Telegram bot,
  GitHub) are exact allow entries, so no blocklist can block them. Every deploy adds any that's missing and
  has Pi-hole reload its lists (seconds, nothing downloaded). Entries are never removed or switched back on,
  and a domain on your own deny list is left alone. Check by hand: `bash scripts/pihole-allowlist.sh --check`.
- **Updates:** pinned version, bumped by Dependabot PRs and tested before they go live
  (see "Auto-update the Pi on merge").
- **The Pi itself** should use a fixed outside DNS (e.g. `1.1.1.1` in its network settings), not itself,
  so a Pi-hole problem never stops the Pi from updating or repairing itself.
- **If the house loses internet:** set the router's DNS back to automatic, then check `docker logs pihole --tail 30`.
- **Backup:** every Sunday, Pi-hole's own Teleporter export (blocklists, allow/deny lists, groups, clients,
  settings and the admin password) goes to another drive, `/mnt/Crucial_SSD/backups/pihole`, keeping the last 8.
  It refuses a folder on the HDD Pi-hole lives on, and sends a Telegram message when a backup fails
  (also when the export hangs: it gives up after 5 minutes, `PIHOLE_BACKUP_EXPORT_TIMEOUT`).
  Set it up once on the Pi (`--dir /mnt/<drive>/backups/pihole` for another folder, `--remove` to stop it):
  ```bash
  cd ~/homelab-as-code && sudo bash scripts/install-pihole-backup.sh
  ```
  Restore into the running Pi-hole (also a freshly started, empty one); it asks before it replaces anything:
  ```bash
  bash scripts/pihole-backup.sh --restore /mnt/Crucial_SSD/backups/pihole/pihole-teleporter-<date>.zip
  ```
- **Weekly blocklist check:** every Sunday at 09:00, `scripts/pihole_list_health.py` sends a short Telegram report:
  for each blocklist, whether its address still downloads, when its author last changed it, when Pi-hole last
  refreshed it, its domain count and how much of it no other list has (a list that's mostly duplicates gets flagged).
  It also checks the domains in `config/pihole/never-block.txt` (Cloudflare Tunnel, DNS, GitHub, Telegram, Plex)
  against every blocklist, your deny list and a live lookup. It only reads: it never adds, removes or switches a list.
  Set it up once on the Pi (`--remove` to stop it), or run it by hand with `python3 scripts/pihole_list_health.py`:
  ```bash
  cd ~/homelab-as-code && sudo bash scripts/install-pihole-list-health.sh
  ```
- **New blocklists are checked on the PR first:** a PR that changes `config/pihole/` runs `scripts/pihole_list_vet.py`
  (the `lists` check, on the Pi's runner or the PC's with `PC_CI`, required by the merge gate). Every list in `config/pihole/adlists.txt` must
  download as a real list (not a web page, not near empty), and none may block a domain in `config/pihole/never-block.txt`.
  It needs no Pi-hole and changes nothing. Try a list before you add it, from anywhere:
  ```bash
  python3 scripts/pihole_list_vet.py https://example.com/some-list.txt
  ```

</details>


### 🌍 Jellyfin from anywhere (Cloudflare Tunnel)

`https://jellyfin.example.com` works from any country with no open router port: the `cloudflared` container dials out to Cloudflare.

<details>
<summary><b>Cloudflare, Pi and Jellyfin setup</b></summary>

Open **`https://jellyfin.example.com`** from any country, in the browser or the apps. The Pi dials
**out** to Cloudflare (container `cloudflared`), so it works behind the ISP's CGNAT with **no open port**
on the router. Cloudflare picks the city closest to wherever you are; the real limit is your home
upload (47 Mbit/s: two 1080p streams at once). Jellyfin doesn't go through the download VPN, which would
only add a hop.

> Cloudflare's terms don't allow streaming video through their network on the free plan without
> their paid video products. A few people watching usually goes unnoticed, but if Cloudflare objects
> the tunnel can be slowed or stopped. Same domain, same Jellyfin: only the connection would change
> (for example to Tailscale).

#### 1. Cloudflare (you, in the dashboard)
1. **Domain:** `example.com`, bought in Cloudflare (Domain Registration → Register Domains).
2. **Tunnel:** Zero Trust → Networks → **Tunnels** → Create a tunnel → *Cloudflared* → name it `pi`.
   Pick *Docker*: copy only the long token after `--token`.
3. **Public hostname** (same tunnel → *Public Hostname* → Add): subdomain `jellyfin`, domain `example.com`,
   type **HTTP**, URL **`localhost:8096`**.
4. **No caching of video:** your domain → Caching → **Cache Rules** → Create rule: hostname equals
   `jellyfin.example.com` → **Bypass cache**.
5. **Login protection:** your domain → Security → WAF → **Rate limiting rules** → URI path contains
   `/Users/AuthenticateByName` → 5 requests per 10 seconds per IP → Block for 10 minutes.
6. **Deploy webhook** (optional, same tunnel): subdomain `dashboard`, path `^/github$`, URL
   **`localhost:8766`**. See [Auto-update the Pi on merge](#-auto-update-the-pi-on-merge-github-webhook).

#### 2. The Pi (you, once)
```bash
cd ~/homelab-as-code
cp cloudflared/tunnel.env.example cloudflared/tunnel.env && chmod 600 cloudflared/tunnel.env
nano cloudflared/tunnel.env                  # TUNNEL_TOKEN=<the token>
echo COMPOSE_PROFILES=remote >> .env         # keep the tunnel on, also for auto-deploy
docker compose up -d cloudflared
docker logs cloudflared --tail 20            # "Registered tunnel connection" ×4 = working
```
Never paste the token in Telegram or a chat: anyone with it can run your tunnel.

#### 3. Jellyfin (you, Dashboard → Networking)
- **Known proxies:** `127.0.0.1` (the Pi's address once Jellyfin runs on the mini PC, see "Media on a second machine"). Without it, Jellyfin thinks everyone coming through the tunnel is
  at home, so remote limits and lockouts don't work.
- **Published server URIs:** already set by `JELLYFIN_PublishedServerUrl` in the compose file
  (`https://jellyfin.example.com`).
- **Users** (Dashboard → Users → each one): *Internet streaming bitrate limit* **16 Mbit/s**, video
  transcoding **off** (the Pi 4 can't convert video in real time), *Maximum failed login attempts* 5.
  For the admin user, turn **off** "Allow remote connections": admin only from home.
- **Apps that play the original file:** Infuse or Swiftfin (iPhone / Apple TV), the official
  Jellyfin app (Android / Android TV), Jellyfin for LG / Samsung TVs.

#### Check from outside
Phone on mobile data (Wi-Fi off) → `https://jellyfin.example.com` → log in as a normal user → play a
1080p movie and seek around. `docker logs cloudflared --tail 20` shows the tunnel's state.

</details>


### 🔁 Sync watch progress between Jellyfin and Plex

The `watchsync` container copies watched state and resume points between Jellyfin and Plex every 30 minutes. Turn it on once with `watchsync/setup.sh`.

<details>
<summary><b>Setup and checks</b></summary>

Stop an episode halfway on Jellyfin and Plex offers to resume it at the same spot, and the other way
round. Finished movies and episodes are marked watched on both. Container `watchsync`
([JellyPlex-Watched](https://github.com/luigi311/JellyPlex-Watched)) talks to both servers on this
machine, copies what changed, then sleeps for 30 minutes. Light on the Pi: one pass every
30 minutes, nothing running in between, at most half a core and the lowest CPU priority, so
playback always goes first. It matches items by their IMDb/TMDB/TVDB IDs and by file path (both
servers see the same `/media/shows` and `/media/movies`).

#### Turn it on (you, once, on the Pi)
```bash
cd ~/homelab-as-code
watchsync/setup.sh
```
If the bot's `scripts/gsbot/.env` already has `PLEX_TOKEN` and `JELLYFIN_API_KEY`, it uses those and asks for neither.
Otherwise it asks for the missing ones and does the rest (writes `watchsync/watchsync.env`, adds `watchsync` to
`COMPOSE_PROFILES` in `.env` so the auto-update keeps it running, starts the container):
1. **Plex token:** press Enter and it shows a 4-letter code; type it at **plex.tv/link** while signed
   in to your Plex account. (Or paste a token you already have.)
2. **Jellyfin API key:** Jellyfin → Dashboard → **API Keys** → **+** → name it `watchsync` → copy it.

Then it shows your Plex account name and your Jellyfin users and asks which Jellyfin user is you.
Other people with the **same user name** on both servers are synced too, by themselves.
Libraries are matched by name. When your movie or TV library is named differently on the two
(Plex "TV Shows", Jellyfin "Shows"), setup pairs them up and says so; anything it can't pair it lists.

#### Check it
```bash
docker logs --tail 40 watchsync                 # the last pass: what it found and changed
cat /mnt/HDD/appdata/watchsync/mark.log          # one line per item it marked
```
The first pass can take a few minutes on a big library; after that it only copies what changed.

#### Good to know
- **Sync now:** Telegram bot → 📺 Watch → 🔁 Sync watched (`/watchsync`) runs a pass right away and
  tells you what changed.
- **More often or less often:** `echo WATCHSYNC_EVERY=900 >> .env && docker compose up -d watchsync`
  (seconds; 900 = every 15 minutes, uses a bit more CPU).
- **Without the admin key:** `watchsync/setup.sh --user-token` gives `watchsync` a Jellyfin token of the synced user
  instead of the API key, which can do everything. No password: the bot's key approves it through Quick Connect, and
  the file changes only after the token has been tried. For one synced user who isn't a Jellyfin admin
  (same name on Plex and Jellyfin: add it, `--user-token NAME`; other people then stop syncing). To revoke it:
  Jellyfin → Dashboard → Devices → `watchsync`. Back to the key: `watchsync/setup.sh --admin-key`.
- **New token / other user:** `watchsync/setup.sh --reset`.
- **Ran `./install.sh` again?** Watch sync stays on as long as the media-server role does.
  If it ever isn't running, `watchsync/setup.sh` turns it back on and keeps your tokens.
- **Off:** `docker compose stop watchsync`, and remove `watchsync` from `COMPOSE_PROFILES` in `.env`.
- Never paste the Plex token or the Jellyfin key in Telegram or a chat: they open your servers.

</details>


### 📺 German live TV in Jellyfin

Kan 11, Channel 12, Channel 13, Now 14, i24NEWS and more under **Live TV** in Jellyfin. Free: no subscription, account or TV tuner. Turn it on once with `python3 livetv/setup.py`.

<details>
<summary><b>Setup, limits and fixing a channel</b></summary>

#### Turn it on (you, once, on the Pi)
```bash
cd ~/homelab-as-code
python3 livetv/setup.py
```
It tests every channel from the Pi, copies `livetv/germany.m3u` into Jellyfin's config folder, adds it as an
M3U tuner and adds the TV guide. It uses `JELLYFIN_API_KEY` from the bot's `scripts/gsbot/.env`; when that's empty it asks for one
(Jellyfin → Dashboard → **API Keys** → **+**). Then open Jellyfin → **Live TV** → **Channels**.

By hand instead: copy `livetv/germany.m3u` to `/mnt/HDD/appdata/jellyfin/livetv/`, then Jellyfin → Dashboard →
**Live TV** → **+** next to Tuner Devices → **M3U Tuner** → File or URL: `/config/livetv/germany.m3u` → Save.

#### Good to know
- **Where it comes from:** public web streams listed by [iptv-org](https://github.com/iptv-org/iptv). Nobody
  promises they stay up, and an address can change without notice. Channel 12 and the Knesset Channel come
  from the FreeTV app's servers, not the channel's own, so they are the likeliest to stop.
- **Germany only:** some channels may be blocked outside Germany. The Pi fetches them over the home connection
  (Jellyfin isn't behind the VPN).
- **TV guide:** the setup also adds what's on now and next, about three days ahead, from a public guide feed
  (`FEED_URL` in `livetv/guide.py`). The feed's picture links don't load, so `guide.py` keeps our channels'
  programmes, gives each one a picture of its channel's logo and writes `guide.xml` into Jellyfin's config; the bot
  rewrites it twice a day and has Jellyfin read it right away. A recording without a picture gets one from the
  video. Each channel's `tvg-id` in `livetv/germany.m3u` is that feed's id for the channel, which is how Jellyfin matches them: a channel with
  the wrong id shows no programmes. `LIVETV_GUIDE_URL=none` in `.env` leaves the guide out. By hand: Dashboard →
  **Live TV** → **+** next to TV Guide Data Providers → **XMLTV** → the feed's address.
- **Recordings:** go to `/mnt/Giant/Recordings` (inside Jellyfin: `/recordings`), the one folder besides its
  config that Jellyfin may write; the library itself stays read-only. The setup points Jellyfin there
  (`LIVETV_RECORDINGS=none` leaves the setting alone). To record, your Jellyfin user needs "Allow Live TV
  recording management" (Dashboard → Users → the user). Recording copies the stream as it is, so it costs the
  Pi little; an hour is roughly 1–2 GB.
  - **Reruns:** a series recording takes new episodes only. The guide marks a rerun in its title; `guide.py` turns
    that into the mark Jellyfin understands. To record a show's reruns too, turn off "Record only new episodes" in that series'
    settings in Jellyfin. Survivor's first airing (21:15) is blocked on the internet, so the guide gives
    it a name of its own (`BLOCKED_FIRST` in `livetv/guide.py`) and a series recording takes only its reruns.
  - **Breaking off:** Jellyfin ends a recording when the stream drops for a moment. The bot starts it again within about half a
    minute, into a second file (`scripts/gsbot/recguard.py`).
  - **Deleting:** an admin can delete a recording in Jellyfin (⋮ → Delete media). For another user: Dashboard → Users → the user →
    "Allow media deletion from" → only **Recordings**. The bot removes the English subtitles it made for it.
- **Which channels work right now:** `python3 livetv/setup.py --check` (changes nothing).
- **A channel stopped, or you want another one:** change its address in `livetv/germany.m3u` (look in iptv-org's
  list), merge, and run `python3 livetv/setup.py` again. A merge alone doesn't update Jellyfin's copy.
- **Off:** `python3 livetv/setup.py --remove`.

</details>

### 🎬 Jellyfin's look

Our own dark, Netflix-like design for Jellyfin's web page: big pictures, tight rows of posters, a white Play button and one red accent. It also fits phones. Turn it on with `python3 jellyfin/apply-theme.py`.

<details>
<summary><b>On, off, and where it shows</b></summary>

```bash
cd ~/homelab-as-code
python3 jellyfin/apply-theme.py           # on, or update it after jellyfin/theme.css changed
python3 jellyfin/apply-theme.py --check   # is the current one on? (changes nothing)
python3 jellyfin/apply-theme.py --undo    # back to how it was
```
Then reload Jellyfin; on the iPhone, close the app and open it again. A merge alone doesn't update Jellyfin.

- **Where it shows:** the browser and the Jellyfin iPhone app. **Swiftfin doesn't change:** it draws its own screens. The admin dashboard keeps Jellyfin's own look.
- **What it changes:** only Dashboard → Branding → Custom CSS. The CSS that was there is saved first in
  `~/.local/state/jellyfin-theme/before.css`. It uses `JELLYFIN_API_KEY` from the bot's `scripts/gsbot/.env`, or asks for one.
- **Another colour:** change `--jt-accent` and `--jt-accent-rgb` at the top of `jellyfin/theme.css`, then run it again.
- **After a big Jellyfin update** look at a film page and the player: it was made for 12.4 and Jellyfin can rename things. Looks broken? `--undo`.

</details>

### ⬇ Search for titles you don't have yet

Search in Jellyfin and Swiftfin also shows missing titles, marked ⬇. Pressing Play sends one to Radarr or Sonarr.
A German show that is in the TV guide is marked 🔴 instead, and Play records it. Every movie's and show's page gets the app's trailer
button too, which opens YouTube. A merge alone doesn't install it.

<details>
<summary><b>Install, check, remove, and how it works</b></summary>

```bash
cd ~/homelab-as-code
python3 jellyfin/missing-titles/install.py            # Jellyfin restarts once
python3 jellyfin/missing-titles/install.py --check    # is it in, does it reach Radarr and Sonarr
python3 jellyfin/missing-titles/install.py --remove   # take it out again
```

- **Play downloads, searching doesn't.** Playing the same title twice adds it once; at most 10 new downloads and recordings an hour (`MaxPerHour`).
- **🔴 shows:** pick the next airing or every new episode. At most 2 recordings at the same time (`MaxRecordingsAtOnce`). They are ordinary Jellyfin
  recordings: same folder and names, and the bot looks after them as before. Foreign shows on German channels stay downloads.
- **German titles from LocalIndex:** once you're logged in to LocalIndex in the bot (`/trackers`), a German title that LocalIndex has gets a ⬇ too, next to the 🔴
  when it's also on TV. It goes to the offsite box by LocalIndex' own rules and is copied home like any other download. Foreign titles stay with Radarr and Sonarr.
- **Only administrators see them** until others are ticked in the plugin's settings. API keys (the bot, scripts) see the library as it is.
- **Nothing is written to Jellyfin's database**, so clean-up, SmartLists and Kometa never see a missing title.
- Details, tests and how to rebuild the DLL: `jellyfin/missing-titles/README.md`.

</details>

### 📂 Hidden download folders inside the libraries

Plex and Jellyfin scan `/storage/shows` and `/storage/movies`, and both skip any file or folder
whose name starts with a dot. So qBittorrent's working folders stay hidden inside the libraries,
on the pools' big drives (while the pools are mounted: a missing pool falls through to the SD card,
and the bot's `/mediacheck` alerts you when a container falls out of sync with its pool), and never show up as half-finished episodes:

| Folder | What's in it |
|---|---|
| `/storage/shows/.tv-sonarr` | qBittorrent's `tv-sonarr` category: Sonarr's downloads, until Sonarr imports them |
| `/storage/movies/.radarr` | qBittorrent's `radarr` category: Radarr's downloads, until Radarr imports them |
| `/storage/shows/.offsite-tv-sonarr`, `/storage/movies/.offsite-radarr` | the offsite box sync's copies of Sonarr's and Radarr's grabs, until they import them (a rename) |
| `<library>/.offsite-incoming` | the offsite box sync's copies in progress; the finished copy is renamed in at once (`OFFSITE_INCOMING` moves it, only ever to the big drive) |
| `<library>/.hermes-trash-YYYYMMDD-<name>` | Hermes's 14-day trash; restoring renames it straight back |

On this Pi `/storage` itself is a plain folder on the SD card (`/storage/shows` and
`/storage/movies` are mergerfs pools), so nothing may be saved in `/storage` directly.

**Only where `/storage` is the big drive** can the qBittorrent folders move one level up
(`/storage/tv-sonarr`, `/storage/radarr`, …). `move-hidden-folders.py` does that, and refuses when
`/storage` is on the same drive as `/`:

```bash
python3 scripts/move-hidden-folders.py           # shows what it would do
python3 scripts/move-hidden-folders.py --apply   # does it (as your user, not sudo)
```

It points qBittorrent's categories and incomplete-torrents folder at the new places, moves each
torrent with qBittorrent's own "set location" (so seeding continues), moves the leftovers, and
removes the emptied hidden folder. It holds the offsite box sync's lock while it runs and leaves
the offsite box sync's `.offsite-*` folders and Hermes's trash where they are. Sonarr and Radarr see `/storage` too
(`docker-compose.yml`), so they can follow.

### 📦 Offsite box sync (BookIndex + PrivIndex)

An offsite box downloads and seeds; Sonarr, Radarr, Jackett and the bot stay on the Pi and send to it. The Pi starts pulling a copy over SFTP within seconds of a download finishing, has Sonarr/Radarr import it with a rename (no second copy), and cleans up PrivIndex torrents once they're safe to delete.

<details>
<summary><b>How it works and setup</b></summary>

Home is behind CGNAT, so nothing at home can seed (0 KB uploaded in 3 days). Private indexers
(BookIndex, PrivIndex) need seeding, so an **offsite box** downloads and seeds, and the Pi keeps a
copy for Plex/Jellyfin. Pick one with enough monthly upload (often
SFTP on port 22 doesn't count against it, so keep `OFFSITE_TRANSFER=rclone`).

```
Sonarr / Radarr / the bot (via Jackett, on the Pi) → .torrent uploaded to the offsite box's qBittorrent
BKX / PX by hand → .torrent in the offsite box's qBittorrent → it downloads + seeds (fast, connectable)
        → the Pi notices within ~15 s and pulls a copy over SSH (outbound: CGNAT doesn't matter)
        → /storage/movies, /storage/shows, audiobooks → Plex + Jellyfin rescan
        → Sonarr / Radarr grabs: hidden folder inside their library → the app imports it with a rename
```

`scripts/offsite/offsite_sync.py`, run by the `offsite-sync` systemd timer and the `offsite-watch` service:

- **What it copies:** finished torrents (`progress = 1`) that aren't synced yet. It goes by the
  offsite box's qBittorrent **category**, or by the tracker if there's none:

  | category | goes to |
  |---|---|
  | `bkx` | `/mnt/HDD/downloads/audiobooks` (where `/ab` saves too) |
  | `px-movies` | `/storage/movies` |
  | `px-shows` | `/storage/shows` (inside the show's own folder, `OFFSITE_SHOW_FOLDERS`; one whole season lands as `<Show>/Season N`, not under its release name) |
  | `px` | `/mnt/HDD/downloads/offsite` (sort by hand) |
  | `tv-sonarr` / `radarr` | `/storage/shows/.offsite-tv-sonarr` / `/storage/movies/.offsite-radarr`, then Sonarr/Radarr import it |
  | `sb-movies` / `sb-shows` / `sb-audiobooks` / `sb-other` | sent by the bot with `QBIT_OFFSITE=on`: the library folders, or `/mnt/HDD/downloads/offsite` |
  | `li-movies` / `li-shows` / `li-audiobooks` / `li-other` | LocalIndex grabs from the bot: the same folders as `sb-*`. Nothing to add to `OFFSITE_DEST` |
  | `li-seed` | **never copied**: LocalIndex, seed only |
  | `px-hunt` / `seed` | **never copied**: seed-only (`OFFSITE_SEED_ONLY`). 🏹 Hunt grabs use `px-hunt`, the bot's 🌱 Seed only answer uses `seed` |
- **Only video comes home.** A movie, show or audiobook torrent that holds a program (`.exe`, `.scr`, `.msi`, …) is refused whole:
  stopped on the offsite box, never copied, and Telegram tells you. When Sonarr or Radarr grabbed it, the sync marks it as failed there
  (blocklisted, as Activity → Remove → Blocklist does), so they search for another release by themselves; the torrent stays on the
  offsite box (`OFFSITE_ARR_FAIL_FAKES=off` in offsite.env turns this off). Programs you download yourself are fine in `sb-other` and `px`
  (`OFFSITE_PROGRAMS_OK`); to get a refused one anyway, set its category to `sb-other` in qBittorrent; the sync then starts it seeding again. For movies and shows (`OFFSITE_VIDEO_ONLY`) only video, subtitles and archives (zip, rar)
  are copied; `.nfo`, pictures, samples and the rest stay on the offsite box. The bot's watch list also ignores releases uploaded more
  than a day before the episode aired (`WATCH_EARLY_HOURS`): those are fakes.

  Other categories stay on the offsite box. Change the table with `OFFSITE_DEST`.
- **Why Sonarr/Radarr grabs land inside the library:** Sonarr and Radarr import into `/shows` and
  `/movies` (`/storage/shows`, `/storage/movies`). A file in another folder (another drive, or just
  another container mount such as `/downloads`) is imported by copying it again on the Pi: minutes for
  a big file on the USB drives, with two copies on disk meanwhile.
  From the hidden `.offsite-tv-sonarr` / `.offsite-radarr` folders, on the same pool and the same
  mount, the import is a rename: one copy, nothing left behind.
- **When it looks:** the `offsite-watch` service asks the offsite box's qBittorrent every 15 seconds
  what changed (`/sync/maindata`: a few hundred bytes while nothing does) and starts the sync as soon
  as a torrent reaches 100 %. The offsite box can't call the Pi (CGNAT), so the Pi asks. The timer still
  runs every 15 minutes as the fallback (`OFFSITE_WATCH_FALLBACK_MIN`). `OFFSITE_WATCH=off` turns the
  watcher off and the timer back to every 2 minutes (`OFFSITE_EVERY_MIN`). After changing these, run
  `sudo bash scripts/offsite/install.sh` again (the bot's `/steps` offers it after a merge that changes
  it). The watcher starts again on its own when a deploy changes `offsite_sync.py`.
  Logs: `journalctl -u offsite-watch -u offsite-sync -n 50`.
- **How it copies:** **rclone** over SFTP by default. It copies several files, and big files in
  several streams, at once, so all 4 Pi cores share the encryption and the NL→home latency matters
  less. It also sends bigger SFTP packets (`OFFSITE_SFTP_CHUNK=255k`, rclone's own is 32k, so far
  fewer round trips) and, on a CPU without AES instructions like the Pi 4's, prefers the ChaCha20
  cipher, which that CPU encrypts much faster (`OFFSITE_SFTP_CIPHERS=auto`). An rclone too old for
  these flags just copies without them. If copies fail with "failed to send packet", set
  `OFFSITE_SFTP_CHUNK=128k` or `off`. **rsync** (`OFFSITE_TRANSFER=rsync`) uses one stream, but resumes a half-copied file.
  A copy still running after 6 hours is stopped and the next run picks it up (`OFFSITE_COPY_TIMEOUT_MIN=360`).
  - It copies into a hidden staging folder inside the destination, `<library>/.offsite-incoming`
    (same drive; `OFFSITE_INCOMING` stages elsewhere, but only ever on the big drive), and moves the
    result in when complete, so Plex and Jellyfin never see half a folder.
  - On a pooled library (mergerfs), `OFFSITE_DIRECT=/storage/shows:/mnt/Giant/Shows,…` writes new copies
    straight to that drive, staging included, which saves the pooling's CPU. It goes back to the pool when
    the drive isn't mounted, lacks room, or isn't one of the pool's folders.
  - When the Pi is busy, a copy gives way to the containers (`pidownloads.slice`, weight 50).
  - **Two at once:** two films or episodes copy side by side (`OFFSITE_COPIES=2`, the most: three
    filled the Pi 4's memory; `1` = one at a time), which helps
    when one doesn't fill the line by itself (one film alone was measured at 14 and at 50 MB/s on the same day). The second starts only while nobody watches on Plex or Jellyfin, no
    recording runs or starts within 15 minutes, no speed limit is on (one copy reaches it), and the Pi has memory and
    CPU to spare. Once started it isn't stopped. A season pack runs alone, two of its big files at a time. Under a limit that
    starts later, each of the two keeps to half.
  - Copied files aren't read again to compare checksums: SSH protects the data on its way, and the size is checked.
    `OFFSITE_CHECKSUM=on` brings that back (minutes per film, with nothing copying meanwhile).
  - Only after a successful copy and a size check does it tag the torrent `synced` on the offsite box.
  - It never copies onto the SD card: when a destination's drive or pool isn't mounted, the torrent
    waits and you get one Telegram message (`OFFSITE_SD_GUARD=off` allows it).
  - It's safe to rerun.
- **After new files:** Plex + Jellyfin rescan, and one Telegram message. Sonarr/Radarr grabs skip
  that rescan: once they're imported, the bot scans just their folder and sends "📺 Ready to watch"
  when Plex/Jellyfin list them.
- **Clean-up on the offsite box, PrivIndex only.** BookIndex torrents are **never** deleted: they
  keep seeding for bonus points. A PX torrent and its files are deleted when **all** of these hold:
  - it's synced, and the Pi's copy is there and complete
  - hit-and-run is done: seeded ≥ 10 days **or** ratio ≥ 1.0. Check PX's current rules and set
    `OFFSITE_PX_MIN_SEED_DAYS` / `OFFSITE_PX_MIN_RATIO`.
  - it's older than 30 days, **or** the offsite box is ≥ 80% full (measured with `du` over SSH;
    qBittorrent's free space is the shared disk)
  - Seed-only categories (`OFFSITE_SEED_ONLY`, default `px-hunt,seed`) have no Pi copy, so they skip
    the "synced" rule. The hit-and-run and age/disk rules still apply. Public seed-only torrents follow
    the same rules, but only when clearly public. Unclear ones (no tracker yet, a private indexer in the
    magnet) are kept, like private ones.
- **LocalIndex has rules of its own** (`scripts/gsbot/localindex_rules.py`, categories `li-*` or its tracker), apart from PrivIndex's:
  - A single torrent seeds 72 hours, a pack (a movie pack, a whole season or more, over 100 GB) 168 hours, or
    either to 1:1. The sync adds 12 hours, because the site counts from the announces it gets. Only a torrent that is
    downloaded whole collects hours; for a partial one only 1:1 counts.
  - It leaves by the same steps as a PX torrent (Pi copy complete, 30 days old or the offsite box ≥ 80% full), but only
    with that rule done **and** a ratio of its own of at least 0.8 (`OFFSITE_LI_MIN_RATIO`), or freeleech: the account
    itself needs 0.80. A full offsite box doesn't change that.
  - Every run lifts ratio and time limits on LocalIndex torrents (qBittorrent's own, or ones Sonarr or Radarr sent), and
    starts one that was stopped too early. If it's stopped again, you get one message.
- **Dry run first.** It starts with `OFFSITE_DELETE_DRY_RUN=true`: it only reports, in Telegram and
  in `~/.local/state/offsite-sync/deletions.log`. Set it to `false` once its picks look right.
- **Public downloads leave once the Pi has them.** A public torrent (bot grabs, Sonarr/Radarr grabs) is
  deleted from the offsite box with its files, once its copy is complete on the Pi (Sonarr/Radarr: once imported).
  A 🌱 Seed only grab isn't copied, so it keeps seeding and isn't stopped or deleted by this.
  `OFFSITE_PUBLIC_DELETE=on` (the default), `dry` only reports, `off` keeps them. PrivIndex and
  BookIndex aren't touched by this.
- **Nearly-full warning.** At 90% of `OFFSITE_QUOTA_GB` you get one Telegram message (again every 24 h
  while it stays that full), then ✅ once it's 5 points under. It also says what's already on the Pi and
  which switch would free space. `OFFSITE_QUOTA_WARN_PCT` changes the 90; `off` turns it off.
- **When things go wrong:**
  - an unreachable offsite box or a failed copy: one Telegram message, then ✅ when it works again
  - a torrent that can't copy yet (no path, drive not mounted): named in that message, the rest still copy
  - two runs at once: a lockfile
  - a torrent you removed by hand: forgotten
  - a torrent grabbed again after the sync deleted it from the offsite box: copies to the Pi again

#### Set it up (once the offsite box is ordered)

1. **Settings.** From the offsite box's control panel, put the qBittorrent URL, user and password, and
   the SSH host and user in:
   ```bash
   cd ~/homelab-as-code/scripts/offsite && cp offsite.env.example offsite.env && chmod 600 offsite.env && nano offsite.env
   ```
2. **SSH key for the offsite box** (asks the offsite box password once):
   ```bash
   ssh-keygen -t ed25519 -N '' -f ~/.ssh/offsite_ed25519
   ssh-copy-id -i ~/.ssh/offsite_ed25519.pub <user>@<server>.offsite.example.com
   ```
3. **Install the timer.** It checks the login and SSH first, and installs rclone:
   ```bash
   sudo bash ~/homelab-as-code/scripts/offsite/install.sh
   ```
4. **Check it:** `/trtest` in Telegram (a new **Offsite box** section), or
   `python3 scripts/offsite/offsite_sync.py --status` for what's synced, waiting, and what clean-up
   would do. Logs: `journalctl -u offsite-sync -n 50`.

#### Sonarr, Radarr and the bot → the offsite box

<details>
<summary>Point them at the offsite box's qBittorrent</summary>

Jackett stays on the Pi as it is (PrivIndex indexer included). Sonarr and Radarr fetch the `.torrent`
through it and upload it to the offsite box, which can't reach Jackett itself.

1. **Sonarr and Radarr → Settings → Download Clients → + → qBittorrent** (Show Advanced on):
   host `<user>.<server>.offsite.example.com`, port `443`, Use SSL on, URL Base `/qbittorrent`, your offsite box's
   qBittorrent user and password, category `tv-sonarr` (Sonarr) / `radarr` (Radarr). Give it priority 1
   and turn the Pi's own qBittorrent client off (or priority 50), so new grabs go to the offsite box.
2. **Same apps → Settings → Download Clients → Remote Path Mappings → +:** host the same
   `<user>.<server>.offsite.example.com`, remote path = the category's folder in the offsite box qBittorrent's save
   folder (qBittorrent → Options → Downloads, e.g. `/home/<user>/downloads/qbittorrent/`), local path =
   the hidden folder the sync copies it to, inside the library:
   - Sonarr: `/home/<user>/downloads/qbittorrent/tv-sonarr/` → `/shows/.offsite-tv-sonarr/`
   - Radarr: `/home/<user>/downloads/qbittorrent/radarr/` → `/movies/.offsite-radarr/`

   Use `/shows` and `/movies` (their library mounts), not `/storage/…` or `/downloads/…`: only on the
   same mount is the import a rename instead of a second copy.
3. **Seeding for PrivIndex:** in Sonarr/Radarr → Indexers → PrivIndex, set Seed Ratio and Seed Time
   to PrivIndex's current rules. Sonarr passes them to the offsite box's qBittorrent for each grab.
   Leave *Remove Completed* off unless every indexer has those set.
   Anything that isn't PrivIndex, BookIndex or LocalIndex (public trackers) doesn't seed: the sync stops it
   once it has finished downloading, keeping its files for the copy (`OFFSITE_STOP_PUBLIC=off` to keep it seeding).
   Seed-only categories (🌱 Seed only, `OFFSITE_SEED_ONLY`) are the exception: they keep seeding.
   Once the Pi has it, a public torrent is deleted from the offsite box, files included: a bot grab when its
   copy on the Pi is complete, a Sonarr/Radarr grab when their history says they imported it
   (`OFFSITE_PUBLIC_DELETE=on`, the default; `dry` only reports, `off` keeps them). PrivIndex and
   BookIndex never go this way, and neither does LocalIndex; PrivIndex and LocalIndex have their own clean-up (`OFFSITE_DELETE_DRY_RUN`).
4. **Public trackers first, PrivIndex as the fallback (Sonarr and Radarr):** the bot sets each Jackett
   indexer's priority in both: public ones 10, private ones (PrivIndex) 40; lower wins. It checks on start and
   every 6 hours and changes only the priority (`ARR_PREFER_PUBLIC=sonarr,radarr`, the default;
   `sonarr` for Sonarr only, `off` to leave them). To do it by hand instead: Sonarr and Radarr → Settings →
   Indexers → each public indexer → Priority `10`, PrivIndex → Priority `40` (Show Advanced on).
   What priority does: among releases Sonarr or Radarr rates the same (quality and custom format score), it takes
   the public one; PrivIndex is used when no public release of that quality turns up, or when
   PrivIndex's is better. Two limits: an RSS grab takes the first good release it sees and doesn't wait
   for a public one, and a single Jackett "all" indexer can't be split, so add the trackers one by one.
   **Freeleech first on that fallback:** the bot also adds a custom format `Freeleech` (condition: indexer flag
   Freeleech, which the apps read from Jackett) with score 10 in every quality profile. Quality still comes
   first, so a freeleech PrivIndex release only beats a normal one of the same quality; most public trackers
   carry the same flag in Jackett, so they still win on priority (a public tracker without it can lose to a
   PrivIndex freeleech copy of the same quality). A profile that upgrades by custom format score is left
   alone so nothing re-downloads, and a score you set yourself is kept (`ARR_PREFER_FREELEECH=off` to skip,
   `ARR_FREELEECH_SCORE` to change 10).
5. **The bot:** `QBIT_OFFSITE=on` in `scripts/gsbot/.env`, then `/fix` → Restart. `/dl` and pasted
   magnets then go to the offsite box (categories `sb-*`). For PrivIndex, `/dl` is better than a pasted
   magnet: the `.torrent` carries your passkey; a magnet only works if it lists PrivIndex's tracker.

**Already running the sync?** Switch Sonarr/Radarr grabs to the libraries (no second copy on import)
and to the 2-minute timer, once, in the repo folder on the Pi:

1. Check nothing is half-copied: `python3 scripts/offsite/offsite_sync.py --status` lists no
   `tv-sonarr` / `radarr` torrent waiting, and
   `ls -A /mnt/HDD/downloads/offsite/tv-sonarr/.offsite-incoming /mnt/HDD/downloads/offsite/radarr/.offsite-incoming`
   shows nothing (or "No such file").
2. Point the two categories at the libraries in `offsite.env`:
   ```bash
   cd scripts/offsite
   sed -i 's#tv-sonarr:/mnt/HDD/downloads/offsite/tv-sonarr#tv-sonarr:/storage/shows/.offsite-tv-sonarr#; s#radarr:/mnt/HDD/downloads/offsite/radarr#radarr:/storage/movies/.offsite-radarr#' offsite.env
   grep -o 'tv-sonarr:[^,]*\|radarr:[^,]*' offsite.env
   ```
3. Change the Remote Path Mapping in Sonarr and in Radarr as in step 2 above.
4. `sudo bash install.sh` (still in `scripts/offsite`: puts in the 2-minute timer).

Grabs already imported stay where Sonarr/Radarr put them; nothing else moves.

Until a copy lands, Sonarr's Activity may warn that the folder isn't there yet; the sync then asks it to
import (`OFFSITE_ARR_IMPORT`). The sync never deletes Sonarr/Radarr grabs that aren't PrivIndex. The one exception is a refused fake: it's blocklisted there (see *Only video comes home* above).

A release packed as RAR volumes (scene releases: `name.rar` plus `.r00`, `.r01`…, with only a sample video)
is unpacked on the Pi right after the copy, next to its archive, with `7z` or `unrar` at low priority (`sudo apt install 7zip`).
Sonarr/Radarr would otherwise see only the sample and never import it. The archive stays, so the copy still
matches the torrent. An unpack that fails (damaged, a password, no room) removes what it wrote and is
reported on Telegram. `OFFSITE_UNPACK=off` turns it off; `OFFSITE_UNPACK_TIMEOUT_MIN` (60) limits one archive.

</details>

**On the offsite box** (not this repo):
- In its qBittorrent, turn **off** the ratio/time seeding limits, set Options → Downloads →
  Default Torrent Management Mode to **Automatic** (each category in its own folder), and create the
  categories `bkx`, `px-movies`, `px-shows`, `tv-sonarr`, `radarr` and `sb-movies`, `sb-shows`,
  `sb-audiobooks`, `sb-other`.
- For BKX, register the offsite box's IP: BKX → Preferences → Security → create a session with
  the option to change its IP ticked, then run BKX's `dynamic-ip` `curl` with
  that `bkx_id` on the offsite box, and put it on the offsite box's cron.

</details>

### 📶 Backup line: the phone's hotspot when the home internet is down

When the home line stops answering for about a minute, the Pi joins your phone's Wi-Fi hotspot
(left on) and you get a Telegram message. The bot, merging PRs and deploys keep working. When the
home line has answered for about two minutes, the Pi leaves the hotspot and tells you how long it
lasted and how much phone data it used. Ethernet is never touched, so the LAN (Pi-hole, SSH, Plex
and Jellyfin at home) keeps working the whole time, and Wi-Fi stays off while Ethernet works.

<details>
<summary><b>Set it up, what pauses, how it works</b></summary>

**Set up (once, on the Pi):**
```
cp scripts/backup-uplink/hotspot.env.example scripts/backup-uplink/hotspot.env
nano scripts/backup-uplink/hotspot.env        # HOTSPOT_SSID and HOTSPOT_PASSWORD
sudo bash scripts/install-backup-uplink.sh    # or tap Run on the bot's card after the merge
rm scripts/backup-uplink/hotspot.env          # NetworkManager keeps them, root-only
```
The installer writes the NetworkManager profile `pi-backup-hotspot` (autoconnect off: only the
service brings it up), tries it once for a few seconds without moving the Pi's default route, and
installs the service `pi-backup-uplink`. Run it again in a terminal with no `hotspot.env` to be asked
for the details instead. Undo: `sudo bash scripts/install-backup-uplink.sh --remove`.

**Paused on the hotspot, started again afterwards** (only what was running):

| What | Why |
|---|---|
| `offsite-watch`, `offsite-sync.timer`, `offsite-sync` | no copies from the offsite box on phone data (downloading on the offsite box itself goes on) |
| cloudflared | no Jellyfin from outside (streams are gigabytes) |
| Kometa, Watchtower | no artwork or image downloads |
| the weekly maintenance | skips that week's run (apt and image downloads) |

The bot, the deploy webhook, the Pi's CI runner and Pi-hole keep running. The bot's auto-diagnose
and the health check-up know these containers are paused on purpose. Change the lists with
`BACKUP_PAUSE_UNITS` and `BACKUP_PAUSE_CONTAINERS` in `/etc/default/pi-backup-uplink` (root-owned,
optional), then `sudo systemctl restart pi-backup-uplink`.

**How it decides:** every 20 s (`BACKUP_CHECK_SECONDS`) it pings 1.1.1.1, 8.8.8.8 and 9.9.9.9
(`BACKUP_TARGETS`) out of the Ethernet port only, so it knows when the home line is back even while
the Pi is on the hotspot. 3 misses in a row (`BACKUP_FAIL_ROUNDS`) move it to the hotspot, 6 answers
in a row (`BACKUP_OK_ROUNDS`) move it back. The hotspot connects with its routes ranked below
Ethernet's (metric 1000 against 100), so Ethernet keeps every route while its addresses are checked;
only then does it take the default route (metric 50). The LAN keeps its own route on Ethernet
throughout. A hotspot whose addresses overlap the home network's would take the LAN's traffic, so
it is brought down again before it ranks above Ethernet, and tried again after 30 minutes. After a reboot during an outage it pauses again and reconnects.

Status: `python3 scripts/backup-uplink/backup_uplink.py --status` · log: `journalctl -u pi-backup-uplink -n 40`
(state in `/var/lib/pi-backup-uplink/state.json`).

</details>


## 🔧 Running it

### 🚀 Auto-update the Pi on merge (GitHub webhook)

A merge to `main` reaches the Pi within seconds through a signed GitHub webhook, which runs `scripts/pi-deploy.sh`. A check every 5 minutes catches a missed webhook, and finishes a deploy that a power cut or restart interrupted. If the bot or a container that was running breaks after the update, the Pi goes back to the commit before and tells you on Telegram.
For operator commands and recovery procedures, see the [Pi deployment runbook](docs/DEPLOYMENT.md).
The PCs (Omarchy, WSL, and Windows itself) keep their own copies of the repo up to date the same way, by fast-forward only: [pc/README.md](pc/README.md#keep-the-repos-up-to-date-omarchy-wsl-and-windows).

<details>
<summary><b>Security, one-time setup, and PR tests on the Pi</b></summary>

The Pi waits for an authenticated GitHub webhook: a push to `main` triggers `scripts/pi-deploy.sh`
within seconds. The same service heals itself if a webhook is missed (Pi off, tunnel down): every
5 minutes it checks `main`'s commit with one `git ls-remote` and deploys only when the Pi is behind, or when a deploy was cut off by a power cut before it finished.
That check costs almost nothing; set `PI_DEPLOY_FALLBACK_SECONDS=0` when installing to turn it off. The Pi still performs
the actual `git fetch` and fast-forward itself; GitHub never receives SSH access to the Pi.

**Security and behavior:**
- The receiver binds to `127.0.0.1:8766`; do not expose the port directly to the internet, and no
  firewall rule is needed (Cloudflare's `cloudflared` reaches it from inside the Pi). Port 8765 is the
  bot's `/speedtest device` page.
- GitHub's `X-Hub-Signature-256` HMAC is verified with a random 256-bit secret.
- Only signed `push` events for `your-github-user/homelab-as-code` and `refs/heads/main` are accepted.
- Deploy runs as the normal repository owner and uses the existing safe `pi-deploy.sh` checks,
  including refusal on local tracked edits, fast-forward-only updates, compile checks and Telegram notices.
- The old `pi-auto-update.timer` is removed by the installer, and its failed state is cleared.
- **A deploy that hangs ends by itself.** Each `docker compose up` gets 20 minutes (`PI_DEPLOY_UP_SECONDS`);
  after that the health check and rollback below decide. The receiver stops a whole deploy after 45 minutes
  (`PI_DEPLOY_MAX_SECONDS`), tells you on Telegram and tries again an hour later or on the next push.
- **One deploy at a time:** one you start by hand waits for the webhook's (and the other way round), then
  runs from the top. After 15 minutes of waiting it gives up with exit code 4.
- **The bot's service** starts the bot again after every crash once it has the unit from
  `sudo bash scripts/gsbot/install-service.sh --unit-only` (also in the bot's `/steps`; the bot isn't
  restarted). Undo: the same script with `--restore-unit`.
- **Status page and exporters:** when one's Python file changed, the deploy restarts just that container,
  because it keeps running the old file until then. The health check watches it too.
- **Health check and rollback** (`scripts/deploy_health.py`): after an update that recreated containers,
  restarted the bot or restarted a status page or exporter, it watches them (up to 3 minutes, usually about 40 seconds). If a container that
  was running before is now stopped, restarting over and over or unhealthy, or the bot won't stay up
  (or runs only in its rescue mode), the Pi goes back to the commit it ran before, starts that again and tells you on Telegram. That commit
  isn't tried again until a newer one reaches `main`, so it never loops, and it never goes back more
  than one commit. Containers that were already stopped (on purpose or not) never count, and Pi-hole
  keeps its own test. Set `PI_DEPLOY_HEALTH` in the repo's `.env`: `on` (default), `report` (tell only)
  or `off`; `PI_DEPLOY_HEALTH_IGNORE=a,b` skips containers, `PI_DEPLOY_HEALTH_WAIT` sets the seconds.
  When the Pi is overloaded (load average over 3 per core, `PI_DEPLOY_HEALTH_BUSY_LOAD`) and a running container's
  health checks only timed out, nothing is rolled back for it: the check waits for the Pi to calm down (10 minutes at
  most, `PI_DEPLOY_HEALTH_BUSY_WAIT` in seconds) and then decides as usual. If the Pi stays too busy, the update stays, the
  deploy's message names the containers it couldn't check, and the commit isn't recorded as good.
  To deploy a rolled-back commit anyway: `PI_DEPLOY_HEALTH=off bash scripts/pi-deploy.sh`.
  State: `~/.local/state/pi-deploy-good` (last good commit), `pi-deploy-rejected`, and while an update
  is unfinished `pi-deploy-before-<commit>.json` (what ran before, so a retry after a reboot compares with it)). A failed `docker compose up` keeps its full output in
  `pi-deploy-compose-error.log` there (Telegram and the rollback message only get its last line).
- **An issue for each rollback** (`scripts/rollback_issue.py`): a rolled-back update, or bot code that doesn't
  compile, opens one GitHub issue: what broke, whether going back helped, the pull requests in the update, and
  the failed containers' error lines. Its link is in the Telegram message. Passwords, keys, addresses and media
  paths are taken out first; if that fails, no log lines go in. The last 40 lines of each log stay on the Pi, in
  `~/.local/state/pi-deploy-rollback-logs-<commit>.json`. The same commit failing again, or a newer one that contains
  it, adds a comment (the same failure at most once every 6 hours). The issue closes by itself once that commit or a
  newer one passes the health check. If the Pi was too busy to check, it gets a note and stays open. GitHub not
  reachable: the next run sends it. It uses the bot's `GITHUB_TOKEN` and `GSBOT_GITHUB_REPO`; no token, no issue. It never
  changes the deploy itself. Turn it off with `PI_DEPLOY_ISSUE=off` in the repo's `.env` (default `on`).
  A new issue can also start a cloud Claude, once, which comments on it or opens a draft pull request with a fix. It
  is sent only the issue's number and the two commits. Off until you set it up: the steps and the prompt.
- **Pi-hole check** (`scripts/pihole_check.py`, after every deploy): Pi-hole answers DNS on 127.0.0.1 and
  the LAN address, a normal site resolves, an ad domain from gravity gets the blocked reply, and every
  list in `config/pihole/adlists.txt` is loaded in gravity. Read-only (DNS lookups and a read-only
  `gravity.db`). Something that worked before the update and broke on one that touched the containers
  is rolled back like above, Pi-hole included. Something that wasn't right before either (a list that
  never loaded, blocking switched off) gets a Telegram alert with the fix, at most once every 6 hours,
  and a ✅ once it's fixed. A swapped-in Pi-hole that stops blocking ads goes back to the previous one.
  `PI_DEPLOY_PIHOLE_CHECK=on|report|off` (follows `PI_DEPLOY_HEALTH` when that's `report` or `off`),
  `PI_DEPLOY_PIHOLE_WAIT` seconds (60).
- **Pi-hole lookup speed** (`pihole_check.py speed`, after the Pi-hole check): times a cached and a new
  lookup and puts the numbers in the deploy summary. Over twice the usual (median of the last 10 deploys)
  and over it by 10 ms cached / 75 ms new, still so 20 s later: a 🐢 Telegram alert (at most once every
  6 hours, saying whether the upstream DNS is slow from the Pi too), then ✅ when it's back. Never rolls
  back. `PI_DEPLOY_PIHOLE_SPEED=on|off` (off too when the Pi-hole check is off).
- If GitHub can't deliver the deploy request (tunnel down, Pi off), the workflow sends a Telegram
  message (secrets `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`); the 5-minute check still deploys later.
  To test it: Actions → *Deploy Raspberry Pi on main push* → Run workflow with **test_alert** ticked
  (sends only a test message, no deploy request; the run fails if a secret is missing).
- **Root steps** (`scripts/steps/`): after a deploy the bot can ask you to run one root step with a ▶️ tap
  (restart the webhook, re-install a timer), or an admin step on your PCs (`pc/README.md` → "Admin steps
  after your tap"). Only steps in `scripts/steps/steps.tsv` on `main` run.
  Set up once with `sudo bash scripts/install-pi-steps.sh`; details in the bot README, section 24.

#### One-time setup (on the Pi)

1. Make sure the Pi can fetch `main` without prompting:
   ```bash
   cd ~/homelab-as-code && GIT_TERMINAL_PROMPT=0 git fetch origin main && echo OK
   ```
   If needed, configure a read-only GitHub deploy key (Settings → Deploy keys).
2. Install the receiver:
   ```bash
   cd ~/homelab-as-code && sudo bash scripts/install-auto-update.sh
   ```
   The installer generates a secret and prints it once. Save it for the GitHub webhook form;
   it is also stored securely in `/etc/gsbot-webhook.env`.
3. Route **`dashboard.example.com`** through the same Cloudflare Tunnel as Jellyfin
   (Zero Trust → Networks → Tunnels → `pi` → *Public Hostname* → Add): subdomain `dashboard`,
   domain `example.com`, path **`^/github$`**, type **HTTP**, URL **`localhost:8766`**.
   Cloudflare creates the DNS record. The path rule keeps `/health` and everything else off the
   internet; the receiver itself listens only on localhost and refuses unsigned requests.
   `cloudflared` must be running (`COMPOSE_PROFILES=remote`, see Jellyfin from anywhere).
4. In GitHub, open **Settings → Secrets and variables → Actions → New repository secret** and add:
   - `PI_WEBHOOK_URL`: `https://dashboard.example.com` (no `/github` suffix).
   - `PI_WEBHOOK_SECRET`: the exact secret printed by the installer (also in `/etc/gsbot-webhook.env`).
   The workflow `.github/workflows/pi-webhook-deploy.yml` sends a signed request on every push to `main`.
   You do not need to create a GitHub Webhooks entry.
5. Check the receiver locally on the Pi:
   ```bash
   curl -fsS http://127.0.0.1:8766/health
   systemctl status pi-github-webhook
   journalctl -u pi-github-webhook -f
   ```
   After the next push to `main`, check the **Deploy Raspberry Pi on main push** workflow run in Actions.
   From anywhere, `curl -i -X POST https://dashboard.example.com/github -d x` should answer
   **401 invalid signature**: that means Cloudflare reaches the receiver and it refuses unsigned calls.
   A 403 or challenge page from Cloudflare in the workflow log means Bot Fight Mode is blocking
   GitHub's servers (your domain → Security → Bots).

**What gets deployed:** the receiver only triggers `scripts/pi-deploy.sh`; it does not execute
commands from the webhook payload. The deploy script fetches the current `main` branch and
retains its existing safety gates for bot code, Compose services, Pi-hole and Kometa.

**Remove the webhook receiver:**
```bash
sudo bash scripts/install-auto-update.sh --remove
```

The installer also removes the old polling timer. The receiver assumes the bot service is named
`gsbot`; override it with `sudo GSBOT_SERVICE=yourname bash scripts/install-auto-update.sh`.

#### PR tests on the Pi (self-hosted runner)

`scripts/ci/install-pi-runner.sh` puts a GitHub Actions runner on the Pi (user `ghrunner`: no sudo, no
Docker). PRs that touch the bot run its tests there (`bot-pi-test.yml`, details in `scripts/gsbot/README.md`),
and PRs that touch Pi-hole (`docker-compose.yml`, `pi-deploy.sh`, `pihole-test.sh`) run the same Pi-hole test
as the deploy (`pihole-pi-test.yml`). That's feedback on the PR: GitHub can't make it a required check on
this plan, so `pi-deploy.sh` tests again before the swap.

#### Containers tried as arm64 before a PR (`scripts/ci/sandbox-test.sh`)

The smoke test only starts containers on GitHub's runners, and the self-hosted runners have no Docker on
purpose, so while GitHub refuses jobs for billing a PR's containers were never started. `scripts/ci/sandbox-test.sh`
runs the same checks (`scripts/ci/smoke.sh`) on any throwaway Linux machine with Docker and sudo, such as
Claude's cloud computer: it starts Docker if needed and, on an x86 machine, sets up arm64 emulation
(qemu-user-static), so the containers run from the same arm64 images as on the Pi. Emulated, they start many times
slower than on the Pi: it shows whether they start and work, not how fast. Emulation also needs room, so there each container gets twice
its memory cap plus 256 MB (1 GB at least), every CPU and a minute for its health check: the caps themselves are only tested with `--native`. FlareSolverr's
Chromium can't start under emulation, and Radarr, Jackett and Jellyfin (.NET) crash at start there, so those four run as
the machine's own images (`NATIVE_ONLY`). Each round starts with empty app data (tmpfs on `/mnt/HDD`, `/mnt/Giant`, `/storage`). With no names it tests the containers
the branch touches compared with `origin/main` (`SANDBOX_BASE`); `--all` tests every container CI can start,
`SANDBOX_BATCH` (default 6) at a time; `--native` skips emulation. It refuses to run on the Pi or any machine with
its drives or the bot's settings. Not covered: the VPN (gluetun is a stand-in), the Cloudflare tunnel, real
drives, libraries and accounts, systemd units and power cuts. Claude runs it before opening or updating a PR that
touches a container (CLAUDE.md).

**Crucial checks on the Pi, optional ones on the PC:** the PC (GamingPC) isn't always on, so the checks that guard
the Pi itself run on the Pi and every PR gets them: the scripts tests (`pi-checks.yml`; NpuLaptop's `pad-ci` runners take those while it's online, `PAD_CI`; with NpuLaptop off the PC's `pc-ci` runners do, `PC_CI`), the blocklist check (`lists`, in `pi-checks.yml`), the secret scan (`secrets`, in `pi-checks.yml`; with `PC_CI` the PC's `pc-ci` runners take `scripts`, `lists` and `secrets`), the bot tests, the Pi-hole
test and the picc tests (`picc-check.yml`). Hermes, cluster and WhatsApp bot checks (`helm`, `terraform`, `build`, `compile`,
`smoke`, `parse`, the PowerShell check) stay on the PC or GitHub's runners (the PC while GitHub refuses jobs for
billing: `scripts/install-ci-switch.sh`). While the PC is away (`PC_CI=off`), a PR's `helm`, `terraform` and `compile` run on the Pi instead. They are optional: the merge gate waits
15 minutes for them to start, then skips the ones that never started (the merge comment and Telegram say which).
One that started is waited for, and one that failed still holds the merge. If an optional check later fails on
`main` or on an already-merged PR, `ci-alert.yml` tells you on Telegram. Python comes from `uv`
(`scripts/ci/install-uv.sh`, run by the installer), so the Pi tests use Python 3.12 like the PC. Tests that start a
local web server use ports 47800-47899 on 127.0.0.1, the one loopback hole the runner's firewall allows.

**The gate runner:** `scripts/ci/install-pi-gate-runner.sh` adds a second runner on the Pi (user `ghgate`, label
`pi-gate`, same lockdown) for the AI review and merge gate (`ai-review.yml`), the PR updater (`pr-update.yml`), `ci-alert.yml`, the
[first look at new issues](#-first-look-at-new-issues) (`issue-first-look.yml`) and the Sunday CI health message on
Telegram (`ci-weekly.yml`: held PRs, failing checks, skipped PC checks, quiet runners, Codex's week) and the live
figures on the public demo site (`public-live-data.yml`, counts only, every 30 minutes). It needs repo
secrets, so it only runs those workflows from `main` (`pull_request_target`, `workflow_run`, your own `issues`,
`schedule`, `push` to main, `workflow_dispatch`; its hook refuses anything else) and never checks out PR code. Dependabot's PRs keep using the PC's `pc-ci-dep` runners. One-time setup.
It gets the runner token with your `gh` sign-in; without one, it asks for a new token (Settings → Actions → Runners → New self-hosted runner):
```bash
cd ~/homelab-as-code && sudo bash scripts/ci/install-pi-gate-runner.sh
```

A gate job holds its runner for up to 45 minutes while it waits for a PR's checks, so with many PRs open
the reviews queue. `sudo bash scripts/ci/install-pi-gate-runner.sh --second` (or the bot's `/steps` →
"Add a second gate runner") adds one more runner with the same account, hook, firewall rule and sandbox,
so two gate jobs run at once. It registers itself with your `gh` sign-in, no token to paste. The two
share a memory cap (1.5 GB together), and only one of them runs a review CLI (Codex or Claude on the
Pi) at a time. Take it away again with `--second --remove`.

How the Pi-hole test stays safe: the job only writes a request (the PR's image + `FTLCONF_*` lines) to
`/var/lib/pihole-ci/<name>.env` and may start one thing, `pihole-ci-test@<name>.service` (a polkit rule), with
`<name>` picked from the run id and attempt, so each run reads only its own result. That unit runs
root's own copy `/etc/gsbot-ci/pihole-test.sh`, which reads the request without following links and refuses
anything but `pihole/pihole:<YYYY.MM.N>` and single-line `FTLCONF_*` values. Ports, volumes and Docker flags
are fixed. Settings that can make Pi-hole load files or run commands (`FTLCONF_misc_dnsmasq_lines`,
`FTLCONF_misc_etc_dnsmasq_d`, `FTLCONF_files_*`) are skipped on the runner and tested only by `pi-deploy.sh`.
The result goes to `/var/log/pihole-ci/<name>.log`, which the job prints. A root-owned hook refuses
fork PRs and every other workflow.

How the runner itself is boxed in (any job is code from a branch, so it gets as little as possible):
- **Network:** `gsbot-ci-netguard.service` adds a firewall rule for `ghrunner`'s user id: the internet over IPv4
  and DNS only, no IPv6 at all (a home network's IPv6 addresses are public, so they can't be told apart from the
  internet). It can't reach this Pi's own services (Pi-hole admin, qBittorrent, Jackett, FlareSolverr, Postgres,
  Plex, ...), the router, other LAN machines or Tailscale. No rule, no runner. Check it with
  `sudo runuser -u ghrunner -- curl -m 3 http://127.0.0.1:8053` (should fail fast).
- **Disk:** the runner's service sees none of `/mnt`, `/media`, `/storage`, `/srv`, `/opt` (app data, media, tokens)
  and no home folder but its own, writes only its home and the Pi-hole spool, and can't see other users' processes.
- **Account:** no login shell, refused by SSH (`/etc/ssh/sshd_config.d/50-gsbot-ci-runner.conf`), no cron or `at`,
  in no admin group.

**Refresh after a merge:** a merge that changes `scripts/ci/` (the Pi-hole test, this lockdown) refreshes the runner by
itself. The deploy starts `gsbot-ci-refresh.service`, which waits until no test is running, re-applies all of the above,
restarts the runner and tells you on Telegram (`--remove` stops a waiting refresh first). That unit is the only root step the deploy's account may start
(`/etc/sudoers.d/gsbot-ci-refresh`). To set it up, or to refresh by hand (e.g. after upgrading the bot's libraries):
```bash
cd ~/homelab-as-code && sudo bash scripts/ci/install-pi-runner.sh --refresh
```

</details>


### 🤖 AI code review + auto-merge

Every PR gets a free AI review. A clean review whose mandatory checks all pass, with no open Codex comments (and, on a risky PR, a Codex review of its latest commit), is merged automatically; anything else gets a PR comment and a Telegram message.

<details>
<summary><b>What blocks an auto-merge, and setup</b></summary>

Every PR gets a free AI review ([PR-Agent](https://github.com/the-pr-agent/pr-agent), open source) from
`.github/workflows/ai-review.yml`, then a gate (`.github/scripts/ai-review-gate.sh`) decides:

- **Possible issue found** (or the review failed, or another check failed) → a PR comment that mentions you,
  plus a Telegram message. Nothing is merged.
- **A review that fails or runs over 6 minutes** → tried once more by itself; the gate reads whichever try gave a result.
- **No issues and no security concerns** → it waits for every other check on the commit (up to 30 min),
  then merges the PR and starts the Pi deploy (`pi-webhook-deploy`), so the Pi has it within seconds.
- **Mandatory checks:** `.github/scripts/required-checks.tsv` lists the checks each changed path needs
  (`helm`, `terraform` and `scripts` always; `build` for `hermes/ssh-mcp/`, `pi` and `compile` for the bot,
  and so on), each marked crucial or optional. Crucial checks run on the Pi and must all run on the PR's
  commit and pass: missing, skipped or failed means no merge, and you get the comment and Telegram message.
  While one is still queued or running on the Pi, the gate doesn't hold the Pi's only gate runner for it: it
  ends, leaving the commit status `ai-review-gate` pending ("Waiting for: ..."), and `ci-alert.yml` runs the
  gate again when that check finishes. While it waits, its job shows as cancelled (grey), never as a green tick,
  so a waiting gate doesn't look passed (repo variable `GATE_PARK=off`: it waits on the runner, up to 30 min). Optional checks run on the PC: if one hasn't started within 15 minutes
  (`OPTIONAL_START_MINUTES`) because the PC is off, it's skipped and named in the merge comment; one that
  started is waited for, and one that failed still blocks.
  GitHub's own required checks aren't available on this plan, so the gate enforces them.
- **Codex review:** Codex reviews are scarce (a plan's limit can run out in hours), so the gate waits
  for one only on a *risky* PR: one that touches protected paths, `hermes/ssh-mcp/`, `hermes/ci/`,
  `scripts/ci/`, an `install*.sh`/`install*.ps1` script or `scripts/github_webhook.py`, is over 600
  changed lines, or changes lines that look like secrets handling. Dependabot's PRs never need it.
  Codex reviews when a PR is opened or marked ready, but not new pushes, so the gate asks it itself after a
  push to a risky PR: `@codex review`, once per commit, once the other checks are green (at once on a PR that
  needs your merge). Fix every finding in one push. Any unresolved Codex comment
  holds the merge on every PR. The gate answers each one first: a clearly false one gets a reply saying why
  and is resolved (free Gemini, confident calls only, never P0). Real or unsure ones stay open: fix them, or
  where Codex is wrong, reply why and resolve the comment, then re-run the `ai-review-gate` job. On a risky PR, a failed Codex review or none after
  30 min also means no merge (unless the review on the Pi stands in, see below). Its comments say whether Codex is needed.
- **Codex at its limit:** when Codex's GitHub review is at its usage limit, or the PR already had 2
  `@codex review` asks, Codex reviews the PR on the Pi instead (`.github/scripts/codex-backup-review.sh`).
  No API key: the Codex CLI signed in with your ChatGPT plan, from the plan's general Codex allowance
  (GitHub reviews have their own). It sees the diff only, never runs the PR's code, and posts its review
  as a PR comment. No issues counts as Codex's review; findings, or no review (not set up, or the plan's
  allowance is used up too), hand the PR to you at once. A PR that comes to you anyway (protected files,
  secrets-looking lines) gets the same review on the Pi, so you have it to read before you merge. One-time setup on the Pi:
  `sudo bash scripts/ci/install-gate-codex.sh` (installs Codex for the gate runner and signs you in).
- **Codex at its limit on the Pi too:** when Codex on the Pi can't review either (the plan's allowance
  is used up too, or it isn't set up), Claude Code on the Pi reviews the PR the same way
  (`.github/scripts/claude-backup-review.sh`). No API key: the Claude Code CLI signed in with your Claude
  plan (the same allowance the bot's `/claude` uses); any API key is removed before it starts. It gets the
  diff only, with no tools at all, and posts its review as a PR comment. No issues counts as Codex's review;
  findings, or no review, hand the PR to you. One-time setup on the Pi:
  `sudo bash scripts/ci/install-gate-claude.sh` (installs Claude Code for the gate runner and signs you in).
- **Codex quiet:** when Codex hasn't started on a commit and posts no limit notice, and only Codex is still
  missing when the checks wait ends, the review on the Pi runs instead (Codex, then Claude), as at its limit.
  Quiet means `CODEX_SILENT_MINUTES` (default 15) since the commit or the newest `@codex review` ask.
- **Main merged in:** when `main` is merged into a PR (pr-update) and the PR's own changed lines stay the
  same, a finished Codex review or Pi review of the older commit counts for the new one, so Codex isn't asked
  again and the Pi doesn't review again (`.github/scripts/pr-diff-id.sh`; `REVIEW_REUSE=off` stops it).
- **Docs-only PRs:** your own PR that changes only docs (Markdown anywhere, text or pictures under `docs/`;
  not `CLAUDE.md`/`AGENTS.md`, `.claude/`, Hermes's playbooks, `.github/`, HTML or SVG) is approved and
  squash-merged as soon as the secret scan (`secrets`) passes, plus `scripts` when `README.md` or
  `pi/README.md` changes (a test reads them). The AI review, Codex and the other checks aren't waited for.
  `DOCS_FAST_MERGE=off` (or 🎛 Features → 📚 Docs-only merge) sends them through the normal gate.
- **Signed-out reviewer on the Pi:** when Codex or Claude on the Pi is installed but signed out, you get one
  Telegram message with the fix command (`.github/scripts/backup-signin-check.sh`). It stays quiet about that
  reviewer for 24 hours, or until it's signed in again.

It never merges by itself when the PR:
- touches `.github/`, `.pr_agent.toml`, `.gitignore`, deploy scripts (`scripts/pi-deploy.sh`,
  `scripts/install-auto-update.sh`), `cloudflared/`, `qbittorrent/vpn*`, any `.env*` file or a path with
  `secret`/`token`/`credential` in it;
- touches another file with real power over the Pi, the PC or the safeguards (being on this list doesn't make a PR
  *risky* for Codex; the full list is `OWNER_FILES` and `OWNER_DIRS` in the gate script):
  - containers: `docker-compose.yml`, `media/docker-compose*`, `helm/`, `qbittorrent/custom-cont-init.d/`;
  - what runs on the Pi: the deploy, update, backup and Pi-hole scripts, `scripts/post-merge/`, `scripts/ci/`,
    the offsite box sync, `whatsapp-bot/index.js`;
  - every `install*.sh`/`install*.ps1`, the `setup` scripts, the PC updaters and `pc/firmware.ps1`;
  - leak guards (`.gitleaks.toml`, `.gitleaksignore`, `scripts/public_docs_sync.py`) and Pi-hole's `allowlist.txt`
    and `never-block.txt`;
  - AI agents: `CLAUDE.md`, `AGENTS.md`, `.claude/`, `.mcp.json`, and Hermes's playbooks, server, cluster, Terraform and CI files (docs-sync
    leaves its own PR open for you too when it changes `CLAUDE.md`, `AGENTS.md` or a playbook);
  - the bot's `owner_gate.py`, `claude_chat.py`, `codex_chat.py`, `fixer.py` and `docker_api.py`;
  - packages: `requirements*.txt`, `package.json`, `package-lock.json`, `Dockerfile`;
- changes lines that mention secrets, tokens, passwords, API keys or `ALLOWED_USER`;
- has more than 600 changed lines (the review may have been clipped), or files without a text diff;
- comes from a branch that starts with `claude/rollback-` (a fix for a rolled-back Pi update), docs included;
- is not opened by the repo owner, or has the `no-automerge` label.
In those cases you get "review is clean, but needs your merge" instead. `GATE_NEEDS_YOU=off` (or 🎛 Features →
🔎 "PR needs you" messages) stops the Telegram message for these; the PR comment that mentions you stays.

Setup (repo → Settings → Secrets and variables → Actions):

| Name | Kind | What |
|---|---|---|
| `GEMINI_API_KEY` | secret | Free key from [Google AI Studio](https://aistudio.google.com/apikey). Free-tier prompts (your diffs, and the issues you open) may be used by Google to improve its models. |
| `TELEGRAM_BOT_TOKEN` | secret | Optional. gsbot's bot token (same as `TELEGRAM_BOT_TOKEN` in `scripts/gsbot/.env`). |
| `TELEGRAM_CHAT_ID` | secret | Optional. Your chat id (same as `TELEGRAM_ALLOWED_USER_ID`). |
| `PR_AGENT_MODEL` | variable | Optional. LiteLLM model name, default `gemini/gemini-3.1-flash-lite` (falls back to `gemini/gemini-3.5-flash`). |
| `CODEX_REVIEW` | variable | Optional. `risky` (default) waits for Codex only on risky PRs, `required` on every PR, `off` never. |
| `CODEX_MAX_REQUESTS` | variable | Optional. How many `@codex review` asks a PR gets before the gate hands it to you (default 2). |
| `CODEX_REASK` | variable | Optional. `off` stops the gate asking Codex to review new pushes itself (default on). |
| `REVIEW_REUSE` | variable | Optional. `off`: after `main` is merged into a PR, Codex is asked again and the Pi reviews again even when the PR's own changes are the same (default on: the older review counts). |
| `CODEX_SILENT_MINUTES` | variable | Optional. When the checks wait ends with only Codex missing and Codex hasn't started on the commit for this many minutes since it or the newest `@codex review` (default 15), the review on the Pi stands in for it instead of handing the PR to you. |
| `CODEX_BACKUP` | variable | Optional. `on` (default): Codex reviews on the Pi when its GitHub review is out; `off`: hand those PRs to you. |
| `CODEX_BACKUP_MODEL` | variable | Optional. Model for the Pi's Codex review (default: Codex's own default). |
| `CLAUDE_BACKUP` | variable | Optional. `on` (default): Claude Code reviews on the Pi when Codex can't, on GitHub or on the Pi; `off`: hand those PRs to you. |
| `CLAUDE_BACKUP_MODEL` | variable | Optional. Model for the Pi's Claude review (default `sonnet`). |
| `CODEX_GITHUB` | variable | Set by the CI switch on the Pi (`scripts/install-ci-switch.sh`): `off` while Codex is at its usage limit, so the gate goes straight to the review on the Pi; `on` once Codex reviews again. |
| `HOSTED_CI` | variable | Set by the CI switch: `off` while GitHub refuses jobs for billing, so `compose-smoke`, `ps1-check` and `hermes-image` run on the PC (what needs Docker or Windows waits, and `hermes-image` fails on `main` because no image was built; `pihole-deploy-test` is skipped); `on` once GitHub's runners take jobs again. |
| `PAD_CI` | variable | Set by the CI switch: `on` while NpuLaptop's CI runner (`sudo bash hermes/ci/install-ci-runner.sh --pad` in its WSL) is online, so the `scripts` check runs there and the Pi's runner is free; `off` once it goes offline, and a check still waiting for NpuLaptop starts again on the Pi. Unset until NpuLaptop's runner is set up. |
| `PC_CI` | variable | Set by the CI switch: `on` while one of the PC's `pc-ci` runners is online and `MAINTENANCE` has no `pc`. With NpuLaptop off, the `scripts` check runs on the PC instead of waiting for the Pi's one runner, and so do the `secrets` and `lists` jobs (NpuLaptop on or off); `off` once the PC goes away, and a check still waiting for it starts again; while `off`, a PR's `helm`, `terraform` and `compile` run on the Pi instead (one that waited 15 minutes for the PC starts again there). |
| `CI_SWITCH` | variable | Optional. `off` stops the CI switch flipping `HOSTED_CI` / `CODEX_GITHUB` / `PAD_CI` / `PC_CI`; set them by hand then. |
| `MAINTENANCE` | variable | Optional, set by hand while a machine is away (e.g. `pc,hermes`): `pc` skips the jobs on the PC's runners instead of queueing them (Dependabot's PRs still wait), `pad` keeps the scripts check off NpuLaptop, `hermes` skips hermes-health. `python3 scripts/ci_switch.py --status` shows it. Delete it when the machine is back, or use the bot: `/features` → 🛠 Away. |
| `CODEX_TRIAGE` | variable | Optional. `off` stops the gate answering Codex comments itself (default on). |
| `CODEX_TRIAGE_MODEL` | variable | Optional. Gemini model for that check (default `gemini-3.5-flash`). |
| `DOCS_FAST_MERGE` | variable | Optional. `off` sends your docs-only PRs through the normal gate instead of merging them after the secret scan (default on). |
| `GATE_NEEDS_YOU` | variable | Optional. `off` stops the "PR needs you" Telegram messages; the PR comment that mentions you stays (default on). |
| `GATE_PARK` | variable | Optional. `off` makes the merge gate wait on the Pi's gate runner while the Pi's checks are still running, instead of ending and being re-run by `ci-alert.yml` when they finish (default on). |
| `PR_UPDATE_TOKEN` | secret | Needed for [keeping PRs up to date](#-keeping-prs-up-to-date-with-main). A fine-grained token for this repo only: Contents read and write, Pull requests read, Workflows read and write. |
| `PR_UPDATE` | variable | Optional. `conflicts` (default) only pushes conflict fixes; `all` also brings every clean PR up to date when `main` changes, which re-runs every open PR's checks on each merge; `off` never, and a PR in conflict goes to you. |
| `PR_UPDATE_MODEL` | variable | Optional. Model for the conflict fixes on the Pi (default `haiku`, the cheapest). |

GitHub Models (free models via `GITHUB_TOKEN`) was retired on 30 July 2026, so a provider key is needed.
Merges made by the workflow don't fire push workflows; the gate starts `hermes-image` itself when
`hermes/ssh-mcp/` changed.

</details>


### 🔀 Keeping PRs up to date with main

When `main` changes, every open PR of yours gets `main` merged in, so it's tested against the newest `main` and never sits in conflict waiting for you. A conflict is fixed by Claude Code on the Pi; one it can't fix gets a PR comment and a Telegram message.

<details>
<summary><b>How it works, and setup</b></summary>

- `.github/workflows/pr-update.yml` (`.github/scripts/pr-update.py`) runs on the Pi's gate runner after every push
  to `main`, after each of the gate's own merges, and for one PR when the gate finds it can't merge because of a
  conflict (instead of handing it to you). By hand: Actions → pr-update → Run workflow (a PR number, or empty).
  The docs bot's merges don't start it.
- Only your own PRs from this repo, not drafts, without the `no-autoupdate` label. Dependabot rebases its own.
- No conflict: the PR is left as is. Pushing it would restart all its checks, and with many PRs open each merge
  re-ran every PR's checks on the Pi's single runners, so none finished. `PR_UPDATE=all` pushes those merges too.
  A PR GitHub already says merges cleanly isn't even merged on the Pi, so a run after a merge takes seconds.
  A conflict: Claude Code on the Pi (your Claude plan, `haiku` by default, no
  API key) gets each conflicted spot as text and writes the lines that replace it, keeping both sides' changes.
  It has no tools, runs in an empty folder and never sees a token; every other line stays as git merged it.
  The fixed file must still parse (`.py`, `.json`, `.sh`, `.js`) with no conflict marker left, then it's pushed
  with a PR comment naming the files. New lines added to `.env.example` files on both sides merge by themselves
  (`merge=union` in `.gitattributes`), with no Claude at all. If both sides changed the same setting, it would be
  in the file twice, so that PR goes to you instead.
- Can't fix it (more than 8 files, a file deleted on one side, binary, Claude unsure, its plan limit or sign-in):
  one PR comment that mentions you and one Telegram message, once per PR commit and `main` commit. The same
  happens when the gate handed it a PR that then isn't updated (label, author, `PR_UPDATE=conflicts`, no token),
  so a PR that can't merge is never left waiting without a word.
- Each push runs the PR's checks, AI review and gate again, so the gate still decides the merge. Pushing to a PR
  branch means anyone working on that branch pulls before their next push.
- Setup: repo secret `PR_UPDATE_TOKEN`, a fine-grained personal access token (GitHub → Settings → Developer
  settings → Fine-grained tokens) for this repo only, with **Contents: Read and write**, **Pull requests: Read**
  and **Workflows: Read and write** (a merge from `main` can carry workflow changes). A push made with the
  workflow's own token wouldn't start the PR's checks. Without it nothing is pushed; a PR in conflict gets the
  comment instead. Claude on the gate runner is the same one the review uses (`sudo bash scripts/ci/install-gate-claude.sh`).
  The gate runner's lockdown learns to allow `pr-update` by itself when this merges: the Pi's deploy re-applies it
  whenever `scripts/ci/` changes.

</details>


### 🔐 Secret scan on every PR

The `secrets` check (in `pi-checks.yml`, on the Pi's runner or the PC's with `PC_CI`) runs [gitleaks](https://github.com/gitleaks/gitleaks) on
every commit in a PR, then on the files as they'd be merged. A token, password or key fails the check,
so the gate won't merge it. Found values are never printed, only the file, line, commit and kind of key.

<details>
<summary>Run it by hand, and fake values in tests</summary>

```bash
bash scripts/ci/secret-scan.sh --tree        # the files in the last commit (git-ignored files like .env are skipped)
bash scripts/ci/secret-scan.sh --history     # every commit on every branch (needs a full clone, not --depth)
bash scripts/ci/secret-scan.sh --pr main HEAD
```

Gitleaks is a pinned release, checked against its sha256 and kept in `~/.cache/gitleaks-<version>`.
A test that needs a fake token: add its exact value to the allowlist in `.gitleaks.toml`.
Old keys that were replaced at their provider are listed in `.gitleaksignore`, so `--history` passes.
A real key that reached git must be replaced at its provider: deleting the line doesn't remove it from history.

</details>


### 📝 Docs sync after each merge

After a PR merges, Claude checks whether the docs still match it. Only when they don't does it open a small docs-only PR (`docs/auto-pr-<N>`) and merges it right away. First, a free check with no AI looks for docs that point to anything gone.

<details>
<summary><b>Details and setup</b></summary>

- `.github/workflows/docs-sync.yml` runs after merged PRs. The AI review gate starts it after its own merges
  (merges made with `GITHUB_TOKEN` don't fire workflows).
- Skipped: its own `docs/auto-*` PRs and PRs with the `no-docs` label. Docs-only PRs get only the free check.
  Merges that only touch tests, lockfiles or `docs/images/` don't start a run.
- One run per burst of merges: while one runs, only the newest waiting run is kept, and it covers every PR
  merged since the last docs check (one docs PR for all of them).
- Claude reads only the docs `scripts/docs_targets.py` picks with no AI: the README next to the changed code,
  docs that name a changed file, setting or `/command`, the overview docs, and any the free check flagged.
- The free check: `python3 scripts/docs_check.py` lists links, `#sections`, paths and settings the docs name that
  no longer exist, in any doc. Claude fixes them in the same PR. What's left goes in the PR and run summary,
  and Telegram tells you once (only what that merge newly broke). Real exceptions go in `scripts/docs-check.ignore`.
- Claude can only read the repo and edit Markdown. The step that commits refuses anything that isn't a `.md`
  file, deletions, and `.github/` or `.claude/`. It never pushes to `main` directly and never overwrites an
  existing `docs/auto-*` branch.
- You get a Telegram message with the link (same optional secrets as the review).
- Its PRs don't start the other workflows (GitHub's rule for `GITHUB_TOKEN`), so the gate never sees them.
  Docs-only PRs need no checks, so docs-sync merges its own PR (squash) once that check has passed and deletes
  the branch. If the merge fails (a conflict), the PR stays open for you. Repo variable `DOCS_SYNC_AUTOMERGE=off`
  turns the merge off, and `DOCS_SYNC=off` stops the docs PRs (both are in the bot's 🎛 Features).
- By hand for any merged PR: Actions → docs-sync → Run workflow → the PR number.
- Runs on Claude Haiku 5.5, the cheapest model. To use another, set the repo variable `DOCS_SYNC_MODEL`
  (for example `claude-sonnet-5-5`).

Setup (repo → Settings):

| Where | What |
|---|---|
| Secrets and variables → Actions | `CLAUDE_CODE_OAUTH_TOKEN` (run `claude setup-token`, uses your Claude plan) or `ANTHROPIC_API_KEY`. Without either, only the free check runs. |
| Actions → General → Workflow permissions | Tick "Allow GitHub Actions to create and approve pull requests". Without it, the branch is still pushed and the merged PR gets a link to open the PR. |

</details>

### 🌐 Public docs sync

After each merge that changed docs (docs-sync's last job), the public copy (`homelab-as-code`) gets the same docs, cleaned first, as one PR there for you to merge. No AI.

<details>
<summary><b>Details and setup</b></summary>

- `.github/workflows/public-docs-sync.yml` runs `scripts/public_docs_sync.py` on the PC runners (`pc-ci`), here
  only: nothing runs on, or registers a runner in, the public repo.
- Only `.md` files the public copy already has are updated, cleaned with the first copy's rules (home LAN, domain,
  account and machine names, your name, ISP, time zone) and generic stand-ins for other
  private names. The WhatsApp bot's README and anything under `.github/` or `.claude/` (workflows, skills) are never copied. New or removed
  docs are listed in the PR. Links to docs the public copy hasn't got become plain text there; images aren't copied and are listed.
- A leak check, then gitleaks on the new commit, run before anything is pushed. A hit stops the sync and
  Telegram tells you the file, line and kind, never the value.
- One branch there (docs/update), rebuilt each time; the open PR is updated, never merged. Its title, body and
  commit only name the public files it changes; the full report stays in the run summary here.
- Off: repo variable `PUBLIC_DOCS_SYNC=off`, or 🎛 Features → 🌐 Public docs PRs. Actions → public-docs-sync → Run workflow still runs it.

| Where | What |
|---|---|
| Secrets and variables → Actions | `PUBLIC_REPO_TOKEN`: a fine-grained token for `homelab-as-code` only, with Contents and Pull requests: Read and write. Without it nothing is synced. |

</details>

**Live figures:** every 30 minutes `.github/workflows/public-live-data.yml` (Pi gate runner) puts a counts-only
snapshot on the public copy's `live-data` branch for its demo site: merges per day, PR lead time, CI runs passed
and their length, the Pi's uptime and temperature. No names, titles or addresses. GitHub starts scheduled
runs late, so in practice it updates a few times a day (so does the hourly `hermes-health.yml`).

<details>
<summary><b>How it stays counts-only</b></summary>

- `.github/scripts/live-snapshot.py` builds it and rejects any key, type or range outside its schema.
- Before the push, the file may hold only numbers, keys and one timestamp, and the leak check above must pass.
- One file, force-pushed as one commit with the same `PUBLIC_REPO_TOKEN`. Nothing in the public repo runs on it.
- Off: repo variable `PUBLIC_LIVE_DATA=off`, or 🎛 Features → 📊 Public live figures.

</details>

### 🔎 First look at new issues

Each issue you open, the bot's `/fix` → Report included, gets one automatic comment: a short summary, the likely cause with `file:line` pointers, and a next step.

<details>
<summary><b>Details</b></summary>

- `.github/workflows/issue-first-look.yml` + `.github/scripts/issue-first-look.py`, on the Pi gate runner, so
  it answers while the PC is off.
- Free Gemini on the review's key (`GEMINI_API_KEY`): `gemini-3.5-flash`, then `gemini-3.1-flash-lite` if it's
  busy. Repo variable `ISSUE_LOOK_MODELS` (comma list) picks others.
- Only issues opened by your account. The issue's text goes to the model as data; the model has no tools and
  the job can only read the code and comment.
- It picks the code to send by itself: files and lines the issue names, then where its rarest words appear.
- Skip one: label it `no-first-look`. Again for an open issue: Actions → issue-first-look → Run workflow →
  the issue number (one first look per issue).

</details>

### 🧠 Hermes memory on the Pi (`kagent-db`)

Hermes keeps its chats and memory in Postgres on the always-on Pi, so both OSes of the PC share one memory. Backed up nightly to the HDD.

<details>
<summary><b>Setup and backups</b></summary>

Hermes (kagent on the PC) keeps its chats, tasks and long-term memory in Postgres. The PC
dual-boots Omarchy and Windows, so the database lives here on the always-on Pi: whichever OS
is up, Hermes remembers the same things. Config comes from git (Argo CD) on both.

One-time setup on the Pi: run `./install.sh` and also tick **ai-memory** (or
`./install.sh --roles <the roles it has>,ai-memory --yes`). It writes `kagentdb/db.env` with a
random password and starts kagent-db. By hand instead:

```bash
cd ~/homelab-as-code                       # the repo folder
cp kagentdb/db.env.example kagentdb/db.env
sed -i "s/^POSTGRES_PASSWORD=$/POSTGRES_PASSWORD=$(openssl rand -hex 24)/" kagentdb/db.env
# turn the profile on for good (keep any you already have, e.g. remote):
grep -q '^COMPOSE_PROFILES=' .env && sed -i 's/^COMPOSE_PROFILES=\(.*\)/COMPOSE_PROFILES=\1,hermes/' .env \
  || echo COMPOSE_PROFILES=hermes >> .env
docker compose up -d kagent-db
```

Then, once on each OS of the PC: `bash hermes/kagent/use-shared-db.sh` (on Windows the WSL installer
does it). It prepares the database for kagent over SSH, so nothing else to type on the Pi
(hermes/README.md → "Windows (WSL) and shared memory").
Port 5432 needs the password; the data is in
`/mnt/Giant/appdata/kagent-db` (the ext4 drive: Postgres can't keep its files on the NTFS `/mnt/HDD`). It stays on Postgres 18 (a new major version needs a migration).

**Nightly backup to the Samba drive** (once, on the Pi):

```bash
sudo bash kagentdb/install-backup.sh        # --remove to stop it
```

Every night at 02:40, `kagentdb/backup.sh` writes `kagent-<date>.dump` (the whole database) and
`kagent-globals-<date>.sql` (kagent's roles and logins) to `/mnt/HDD/backups/kagent-db`. That's the
**HDD** Samba share, a different drive from the live data. It keeps 14 days, skips the run if the drive
isn't mounted, and sends a Telegram message only when a backup fails. Run one now: `bash kagentdb/backup.sh`.
Restore steps are at the top of `kagentdb/backup.sh`.

</details>


### 📊 Resource limits (CPU + RAM)

Every container has a RAM cap and a CPU limit, so one runaway container can't freeze the Pi.

<details>
<summary><b>Limits table, turning on memory limits, qBittorrent tuning</b></summary>

Every container in `docker-compose.yml` has:

| Service | RAM normal → hard cap | Max CPU cores | Priority |
|---|---|---|---|
| Plex | 512 MB → 1.5 GB | all 4 | high (2048) |
| qBittorrent | 512 MB → 1.5 GB | 2 | 768 |
| Sonarr / Radarr | 256 MB → 768 MB | 2 | 768 |
| Kometa | 256 MB → 1 GB | 1 | low (512) |
| FlareSolverr | 256 MB → 768 MB | 1 | low |
| Bazarr | 192 MB → 512 MB | 1 | low |
| Jackett | 128 MB → 384 MB | 1 | 768 |
| Jellyfin | 512 MB → 1.5 GB | 3 | normal |
| cloudflared (tunnel) | 48 → 192 MB | 1 | normal |

The caps are several times what each one used when measured (Sonarr 120 MB,
Plex 55 MB, Radarr 65 MB…), so normal use never reaches them. They only stop a
runaway container from freezing the whole Pi. Logs are capped at 3 × 10 MB per
container.

#### Turn on memory limits (one time, needs a reboot)

The Raspberry Pi kernel ships with memory control off, so Docker ignores RAM limits
(`docker stats` shows `0B / 0B`). Turn it on:

```bash
F=/boot/firmware/cmdline.txt; [ -f $F ] || F=/boot/cmdline.txt
sudo cp $F $F.bak
grep -q cgroup_memory=1 $F || sudo sed -i '1 s/$/ cgroup_enable=memory cgroup_memory=1/' $F
sudo reboot
```

After the reboot, from the repo folder:

```bash
docker compose up -d
docker stats --no-stream      # MEM USAGE / LIMIT now shows real numbers
```

#### qBittorrent (biggest CPU + RAM user)

In the Web UI (port 8080) → ⚙️ Options:

- **Advanced**: *Disk IO type* → **POSIX-compliant**. *Physical memory (RAM) usage
  limit* → **512 MiB**. The default memory-mapped mode is why it shows 1.5 GB.
- **Connection**: global max connections **200**, per torrent **50**, global upload
  slots **20**, per torrent **4**. Every peer connection costs CPU on a Pi.
- **BitTorrent**: max active downloads **3**, uploads **3**, torrents **5**.

Restart qBittorrent after changing the disk IO type.

#### Measure before and after a change (`scripts/perf-snapshot.sh`)

Samples the Pi for 10 minutes and saves CPU use, load, temperature, memory, the bot's CPU
(with the `find` and `docker` commands it runs) and per-container CPU to `/opt/logs/perf/`.
It only reads. Run it as a user in the `docker` group, with nothing streaming, at a similar
time of day both times:

```bash
bash scripts/perf-snapshot.sh before    # before you merge
bash scripts/perf-snapshot.sh after     # once the change is live
bash scripts/perf-snapshot.sh compare   # both side by side
```

`PERF_SECONDS=300` makes the sample shorter. To take "before" while the script is still on a
branch: `git fetch origin <branch> && git show FETCH_HEAD:scripts/perf-snapshot.sh | bash -s before`.

</details>


### 🩺 Health checks and container hardening

Every app that serves something has a Docker health check, and every container runs with `no-new-privileges`, so:

- `docker ps` shows **healthy** or **unhealthy**, not just "up": a hung app shows, not only a crashed one.
- The deploy check (`deploy_health.py`) rolls a merge back when an app turns unhealthy, and `safe-update.sh` waits for healthy.
- No process inside a container can gain root through a setuid file.
- Each container drops the Linux powers no app here uses (raw sockets, device nodes, chroot, ports below 1024).
- Plex and Jellyfin see the media library read-only: they play files, they don't change them.
- No container gets a way to change anything in Docker. Watchtower and its `socket-proxy` are gone: apps on the host network
  could reach that proxy, and whoever can create containers owns the machine. Only `socket-proxy-ro` (monitoring) is
  left on the Docker socket, and it only reads.
- Only docker-stats can use that proxy (and whoever already controls Docker): a container's details include its secrets. It has no network, only a
  socket file that docker-stats' user can open, and it answers just the three questions docker-stats asks.

<details><summary>Which check each app gets, the exceptions, and how it's enforced</summary>

| app | health check |
|---|---|
| Plex | `/identity` (up to 5 min to start) |
| Jellyfin | `/health` (up to 5 min to start) |
| Sonarr, Radarr | `/ping` |
| Bazarr, Jackett, qBittorrent | any HTTP answer (a login page may say 401) |
| FlareSolverr | `/health`, asked with Python (no curl in the image) |
| kagent-db | `pg_isready` |
| gluetun, Pi-hole | their image's own check |
| socket-proxy-ro | Docker's `/_ping`, asked with wget |
| Grafana, VictoriaMetrics, node-exporter, docker-stats, ci-runners, offsite-exporter, uplink-exporter, status-page | their own HTTP check (`/api/health`, `/health`, `/`), asked with wget |
| cloudflared | `tunnel ready`: healthy while at least one connection to Cloudflare is up (its image has no shell or curl) |
| Kometa, watch sync | none: no server to ask |

Checks run every 30 s (the monitoring containers: every 60 s) and every 5 s while an app starts, and 3 failures in a row mean unhealthy.
`no-new-privileges` is off only for Pi-hole (FTL gets its network rights from file capabilities)
and FlareSolverr (Chromium's sandbox helper). cloudflared also drops every Linux capability.

Dropped from every container (`x-cap-drop` at the top of `docker-compose.yml`): `AUDIT_WRITE`, `MKNOD`,
`NET_BIND_SERVICE`, `NET_RAW`, `SETFCAP`, `SYS_CHROOT`. gluetun and Pi-hole keep them (VPN firewall, DNS on
port 53); FlareSolverr keeps `SYS_CHROOT` (Chromium's sandbox). The rest that
linuxserver images need to switch to user 1000 stays.

Read-only media means a Plex "delete media" button or Jellyfin's "save artwork into media folders" can't
write there. Deleting goes through Sonarr/Radarr (the bot's cleanup), which still can. One gap: Plex and Jellyfin
bind `/storage` with `rslave` so a remounted pool shows up live, and Docker can't make such a mount read-only all
the way down. A drive mounted or remounted under `/storage` after one of them starts is writable for that app until it
restarts.

Why not run the apps as their own user? The data drives are NTFS, mounted as user 1000: NTFS has no
per-file owner on Linux, so a second user can't be given just its own folders. These three steps get most
of that protection without it.

`scripts/tests/test_compose_hardening.py` (Pi check `scripts`) fails when a service has neither the rule nor a
listed reason, so a new service has to choose. It also fails when Plex or Jellyfin mounts media writable, or
when anything but socket-proxy-ro mounts the Docker socket, or anything but docker-stats can reach that proxy. The smoke test (`scripts/ci/smoke.sh`) needs each touched app to
answer *and* be healthy. The Helm chart mirrors it: `probe:` in `values.yaml` becomes startup and liveness
probes, containers get `allowPrivilegeEscalation: false`, `capDrop:` becomes `capabilities.drop` and media
volumes get `readOnly: true` (`check-compose-sync.py` keeps them in step). The chart has no monitoring.
</details>

### 📈 Monitoring: Grafana on the Pi

Role `monitoring`. Open `http://<pi>:3000` (user `pi`, password: `grep GRAFANA_ADMIN_PASSWORD .env`):
the **Raspberry Pi** dashboard opens on its own.

- **The Pi:** CPU, memory, temperature, uptime, each drive's free space, network and disk activity.
- **Containers:** memory and CPU of each one, memory against its `mem_limit`, which are stopped or unhealthy,
  restarts in the last 24 hours.
- **What monitoring itself costs:** its memory, CPU and disk, live.
- **Deploys (DORA):** how often merges reach the Pi, how long from a commit to it running there, how many
  deploys were rolled back, and how long until the next good one. Below.

A second dashboard, **CI runners** (same folder), shows the repo's self-hosted runners: each one online or offline
and busy or idle over time, jobs waiting for a runner and for how long, jobs running per runner, and for the last
24 hours each runner's jobs, pass rate and wait before a job starts, run time per workflow, failed jobs, and which
runner ran what. **Runner Performance** (same folder) shows the Pi's CI runner's CPU and memory, job wait and run time
(p90) and the slowest workflows, for tuning (docs/runner-optimization.md).
**Offsite box** shows the offsite box sync: torrents copied (and by category), their size on the Pi, the
offsite box's disk use, how long copies take, and any sync error. `monitoring/offsite/exporter.py` only reads the
sync's `state.json`: no network calls.
**Uplink** shows the Pi's way out: router, internet, DNS, tunnel, Jellyfin's public address and re-sent packets,
probed every 30 s and named as one state (`router`, `internet`, `dns`, `tunnel`, `public`, `degraded`, `ok`).
No alert from the exporter: one can't be delivered while the internet is down. The bot's `/uplink` reports
incidents and can restart a stuck tunnel (gsbot README → section 25). Optional in `.env`: `UPLINK_PUBLIC_URL`
and `UPLINK_TARGETS`.
`monitoring/ci-runners/exporter.py` reads GitHub's API every minute, read-only, with the bot's
`/ghr` token (`GHR_GITHUB_TOKEN`, else `GITHUB_TOKEN`, in `scripts/gsbot/.env`; it needs Administration: read-only
and Actions: read-only). Its "GitHub access" tile says what's missing. Optional in `.env`:
`CI_RUNNERS_POLL_SECONDS` (60) and `CI_RUNNERS_WINDOW_HOURS` (24).

**Alerts to Telegram.** Grafana also watches a few plain numbers and messages you, once when one crosses its
line and once when it's back to normal: a disk over 90% (and over 97%), a drive gone read-only, the Pi over 75°C,
memory over 90%, load over 1.5× its cores, monitoring itself no longer collecting (each scrape job, the CI runners
and offsite box exporters included), and CI: no runner online for 10 minutes, a job waiting over 30 minutes, or the Pi's
memory over 85% while jobs run. Rules: `monitoring/grafana/provisioning/alerting/rules.yml`. Alerts with buttons
(service down or a container in a crash loop, with log / restart), the bot's self-fixing jobs and deploy news stay in the bot. Nothing is sent until you add two lines to `.env`,
then run `docker compose up -d grafana`:

```
GRAFANA_TELEGRAM_BOT_TOKEN=<a bot token: gsbot's own TELEGRAM_BOT_TOKEN works>
GRAFANA_TELEGRAM_CHAT_ID=<your Telegram user id: gsbot's TELEGRAM_ALLOWED_USER_ID>
```

Once both are filled in and Grafana answers, the bot stops doubling these checks (`scripts/gsbot/grafana_alerts.py`,
looked at every 5 minutes): its 💽 disk and 🔒 read-only alerts and Hermes's minute watch of load, RAM, heat and disk
use pause, which saves the Pi that work. If Grafana stops answering for 15 minutes, or the media drives move to
another machine (`MEDIA_HOST`), the bot checks them again. `ALERTS_VIA_GRAFANA=on|off` in `scripts/gsbot/.env`
forces either way (default `auto`). Auto-diagnose, service down / back, the freeze watch, Plex, new videos, vanished
mounts and Hermes's crash / OOM / under-voltage checks always stay in the bot.

**When the Pi itself is down.** Grafana and the bot run on the Pi, so they can't tell you that. A timer on the
Pi (`scripts/healthchecks-ping.sh`, outside Docker) pings a free [Healthchecks.io](https://healthchecks.io) check
every 5 minutes; when the pings stop (power cut, frozen Pi, no internet), Healthchecks.io messages you. Set up:
make a check there (period 5 minutes, grace 5 minutes, Telegram under Integrations), put its ping URL in
`scripts/gsbot/.env` as `HEALTHCHECKS_PING_URL=…` (keep it private: anyone with it can ping the check), then tap
**Run** on the bot's "Turn on the Pi's ping" card, or `sudo bash scripts/install-healthchecks-ping.sh`
(`--remove` to stop; pause the check first or it alerts).
A Pi that is on but serves nothing alerts too: before each ping it opens Jellyfin's `/health` on the Pi and from
outside (through Cloudflare and the tunnel, `UPLINK_PUBLIC_URL`). When one hasn't answered for 3 runs in a row
(about 15 minutes, so a start after a power cut doesn't count), it sends a failure with what failed and
Healthchecks.io alerts at once; the next run where both answer ends the alert.
`HEALTHCHECKS_APP_CHECKS=off` goes back to "the Pi is on" only, `HEALTHCHECKS_FAIL_AFTER` changes the 3.
Built light for a 4 GB Pi, about 250 MB in all. Their Docker health checks run once a minute and use `wget`, never
`python -c`: each check starts a new program, and Python had to compile its HTTP modules every time, which cost
far more CPU than collecting the numbers (measured 2026-12-27). How often numbers are collected
is a separate setting (`scrape.yml`), and the alerts depend on that one.


| part | instead of | memory cap |
|---|---|---|
| VictoriaMetrics (stores 90 days) | Prometheus: several times the memory for the same data | 256 MB |
| Grafana | — | 192 MB (Go told to stay under 140) |
| node-exporter (the Pi's numbers) | — | 64 MB |
| docker-stats (`monitoring/docker-stats/exporter.py`, each container) | cAdvisor: 100+ MB on a Pi | 64 MB |
| socket-proxy-ro (docker-stats' read-only way to Docker) | the Docker socket itself | 64 MB |
| ci-runners (`monitoring/ci-runners/exporter.py`, the CI runners dashboard) | — | 64 MB |
| offsite-exporter (`monitoring/offsite/exporter.py`, the Offsite box dashboard) | — | 64 MB |
| uplink-exporter (`monitoring/uplink/exporter.py`, the Uplink dashboard) | — | 64 MB |
| status-page (`monitoring/status/server.py`, the public status page) | — | 64 MB |

<details><summary>How it fits together, and how to change it</summary>

Only Grafana is reachable from the LAN. VictoriaMetrics, node-exporter, docker-stats, ci-runners, offsite-exporter and uplink-exporter
answer on the Pi's 127.0.0.1 (uplink-exporter on 9104; status-page on 9105; offsite-exporter on 9103, with the sync's state folder mounted read-only), and docker-stats reads Docker through its own proxy: a socket file only it can open, and only GET for the container list, details and stats (`monitoring/docker-stats/haproxy.cfg`).
ci-runners mounts the bot's folder read-only and uses only the two GitHub token lines of its `.env`; it asks GitHub with
ETags (an unchanged answer is free) and reads a finished run's jobs once, so it costs a few calls a minute out of
the token's 5000 an hour (shared with `/ghr`). Runs still queued or running are read however old they are.
Without that file the dashboard says "No token".
What is collected: `monitoring/victoriametrics/scrape.yml`. Change it and merge: the deploy restarts VictoriaMetrics to read it. The data source and dashboard come from the repo
(`monitoring/grafana/`): change `dashboards/pi.json` and merge, and the deploy brings it to the Pi within a minute.
Edits made in Grafana's own editor aren't saved. Data lives in `/mnt/HDD/appdata/victoriametrics` and
`/mnt/HDD/appdata/grafana`.

Turn it on: tap **Run** on the bot's "Turn on monitoring" card after the merge that adds it, or `/steps`
(root step `pi-monitoring`: `scripts/install-monitoring.sh`), or `./install.sh` and tick `monitoring`.
Either way it writes a random `GRAFANA_ADMIN_PASSWORD` into `.env` and starts only the monitoring containers.
`sudo bash scripts/install-monitoring.sh --remove` turns it off again (the kept numbers stay).
`scripts/tests/test_monitoring.py` checks the exporter's output and that every number the dashboard uses is one
the exporter makes; `scripts/tests/test_ci_runners.py` does the same for the CI runners dashboard. The Helm chart leaves monitoring out: a cluster uses kube-prometheus-stack.
</details>

#### 🚀 DORA metrics: how deploys are going

The four numbers DevOps teams use to judge delivery, taken from the Pi's own deploys:

| number | here |
|---|---|
| Deployment frequency | merges to `main` that went live on the Pi, last 7 and 30 days |
| Lead time for changes | from a commit to it running on the Pi (median and slowest 10%) |
| Change failure rate | deploys the Pi rolled back (health check failed, or bot code didn't compile), or left running unhealthy when it couldn't roll back |
| Time to restore | from a failed deploy to the next deploy that went through |

`scripts/pi-deploy.sh` records every deploy with `scripts/dora.py` into `.deploys/` in the repo
(git-ignored): `history.jsonl` and `dora.prom`. node-exporter's textfile collector reads that folder, so the
numbers reach Grafana with nothing else running. On the Pi, `python3 scripts/dora.py show` prints them.

<details><summary>Details</summary>

- History starts with the first deploy after this is merged; the dashboard says "no data yet" until then.
- A squash merge's commit is dated at the merge, so for squash-merged PRs lead time counts from the merge,
  not from the first commit on the branch.
- Bot code that doesn't compile is retried every 5 minutes until `main` moves on; that counts as one failure.
- Recording never stops or slows a deploy: if `dora.py` fails, the deploy goes on.
- Tests: `scripts/tests/test_dora.py`.
</details>

### 🌍 Public status page

One page anyone can open, with no login: is the Pi up, how busy and how warm it is, how full the disks are, the internet connection, which apps run, and the build runners. It refreshes itself every minute, and **Refresh** does it at once. Part of the `monitoring` role (container `status-page`).

<details>
<summary><b>What it shows, what it leaves out, and putting it online</b></summary>

- **What it shows.** CPU, memory, temperature, download and upload speed, time since the last restart; each disk and pool with how full it is; the uplink's state; each app as running, starting, unhealthy or stopped; build runners per group (online and busy) and jobs waiting; when the Pi's software was last updated. Every visitor sees the time in the home time zone (`Etc/UTC`), which follows summer time by itself.
- **What it leaves out, on purpose.** Addresses and host names, file paths, the names of runners and machines (runners are counted per group), and anything about what is in the libraries. The apps in `STATUS_HIDE` (the download tools by default) are not named: they are counted as "Other apps". An app in `STATUS_IGNORE` (`kometa`: it runs once and stops) is left out.
- **Why it is safe to expose.** `monitoring/status/server.py` answers `GET /`, `/status.json` and `/health` and nothing else; every other path is 404 and every other method 405. It reads nothing a visitor sends: the figures come from VictoriaMetrics through a fixed list of queries, kept for 10 seconds, so loading the page or pressing Refresh often, by any number of visitors, doesn't load the Pi. No cookies and no outside files; the page's one small script is allowed by its exact hash and can only load the page again; search engines are told not to index it. It listens on `127.0.0.1:9105` only.
- **The menu.** A bar with a link per section stays at the top while you scroll and marks the section you are in. A section with trouble gets the same yellow or red mark there, so you see it from anywhere on the page.
- **Refresh.** It gets the newest figures there are and changes "Updated" to that moment. The Pi takes its own readings every 30 seconds and the apps' and runners' every 60, so a second press right away can show the same numbers. If the Pi can't be reached, the page says so and keeps the last numbers with their time. It needs no new Cloudflare rule: it loads `/` again.
- **It does tell visitors when the Pi is down or busy.** If that is more than you want public, put Cloudflare Access (a login by email) in front of the address instead of leaving it open.
- **Putting it online.** `dashboard.<domain>` already carries GitHub's deploy webhook on the path `/github`; leave that rule alone and first in the list. In Cloudflare: Zero Trust → Networks → Tunnels → `pi` → *Public Hostname* → Add, twice, below the `/github` rule: subdomain `dashboard`, path **`^/$`**, type **HTTP**, URL **`localhost:9105`**; and the same with path **`^/status\.json$`** if you want the figures for tools too. Nothing else on that address becomes reachable.
- **Try it first on the Pi:** `curl -s http://127.0.0.1:9105/status.json`.
- **Settings** (optional, in `.env`): `STATUS_TITLE`, `STATUS_HIDE`, `STATUS_IGNORE`.
- **Stopped is not a fault.** An app that isn't running shows as "stopped" in grey and doesn't turn the headline yellow: an app that crashes is started again by Docker and shows as unhealthy or starting.

</details>

### 📅 Weekly maintenance and safe updates

Every Sunday at 03:00 the Pi upgrades packages, updates images, prunes Docker (old images, build cache), checks drives and frees space on the SD card (old logs into an archive, caches, the journal). The containers are updated by the **rolling update**: `scripts/safe-update.sh` updates them one at a time, checks each and rolls a broken one back. To go back to updating all at once, put `SAFE_UPDATE=no` in `/etc/default/pi-weekly-maintenance`. While the Pi is on the phone's hotspot ([backup line](#-backup-line-the-phones-hotspot-when-the-home-internet-is-down)) the run is skipped (`BACKUP_UPLINK_CHECK=off` runs it anyway).

<details>
<summary><b>The cron job and safe updates</b></summary>

```
0 3 * * 0 /bin/bash <repo>/scripts/pi-weekly-maintenance.sh >> /opt/logs/weekly-maintenance.log 2>&1
```

Every **Sunday at 03:00 AM**, straight from the repo checkout (no copy under `/opt`), so a merge
updates it too. Logs saved to `/opt/logs/weekly-maintenance.log`.

Install or repair the cron line (it also replaces an old `/opt/scripts` line and deletes the old copies):
`sudo bash scripts/install-weekly-maintenance.sh` (`--dry-run` shows what it would change).
Settings such as the Telegram report go in `/etc/default/pi-weekly-maintenance` (root-only), never in the
script: e.g. `ENABLE_TELEGRAM=true`, `TELEGRAM_BOT_TOKEN=...`, `TELEGRAM_CHAT_ID=...`, `SAFE_UPDATE=yes`.

View: `sudo tail -f /opt/logs/weekly-maintenance.log`  
Run now, from the repo: `sudo bash scripts/pi-weekly-maintenance.sh`

#### 🧹 SD card clean-up (step 5b, `scripts/sd_cleanup.py`)

The Pi boots from the SD card, and logs pile up there. Each weekly run, as root:

- **Old logs → one archive.** In `/var/log`, `/opt/logs` and qBittorrent's log folder
  (`/qbittorrent/appdata/qBittorrent/logs`), a log that was already rotated (`syslog.1`, `auth.log.2.gz`,
  `qbittorrent.log.bak1`, `weekly-maintenance-<date>.log.gz` …) and is older than 7 days is gzipped into
  `/opt/logs/archive/<YYYY-MM>/<its path>.<time>.gz`, keeping its owner, permissions and time (already
  gzipped ones are moved as they are). Never taken: a live log (`syslog`, `qbittorrent.log`, `updates.log`),
  the newest rotated log of each folder, anything changed in the last day, a file a program still has open,
  the `journal/` and `pihole/` folders, databases and configs, and folders on another drive than the archive.
  The other apps' logs (Sonarr, Radarr, Jellyfin, Plex, Jackett, Bazarr) live on the USB drive
  (`/mnt/HDD/appdata`), not the SD card, and those apps rotate them themselves, so they're left alone.
- **The GitHub runners' diagnostic logs** (`Runner_*.log`, `Worker_*.log` in
  `/home/ghrunner/actions-runner/_diag` and `/home/ghgate/actions-runner/_diag`) go into the same archive,
  with the same rules (older than 7 days, not open, not the newest; the `pages/` subfolder is left alone).
- **Caches that rebuild themselves:** `apt-get clean` (downloaded packages that are already installed),
  the systemd journal (the bot's log and every service's) trimmed to 200 MB with `journalctl --vacuum-size`,
  pip's download caches (`/root/.cache/pip`, `/home/*/.cache/pip`; skipped while a file there is open or was
  used in the last hour) and crash reports in `/var/crash` older than 7 days. Only on the SD card itself,
  never through a link.
- **Docker** (step 4, before this): stopped containers, images unused for 7 days, build cache unused for
  7 days and unused networks are pruned; volumes and running containers' images never are.
- **The archive itself is kept forever** unless you set `LOG_ARCHIVE_KEEP_DAYS` (e.g. 180).
- **What else is big (report only):** the 3 biggest files on the SD card's own filesystem (not the USB
  drives, `/proc`, `/sys`, `/dev`, `/run`, Docker's data or what's cleaned above). Nothing is deleted;
  it's there so you can see what takes the space.
- **Report:** lines in the maintenance report and the Telegram message, e.g.
  `Docker: freed 1.2 GB (stopped containers, old images, build cache)` and
  `SD card: freed 1.2 GB (logs 85.0 MB, runner logs 40.0 MB, journal 1.1 GB, apt 64.0 MB, caches 120.0 MB); free 3.1 GB → 4.3 GB; biggest: /var/swap 1.0 GB, …`.

See what it would do first, changing nothing: `sudo python3 scripts/sd_cleanup.py --dry-run`
(every file it would archive or delete, about how much each part would free, and the biggest files). `sudo python3 scripts/sd_cleanup.py` runs it now.

Settings, in `/etc/default/pi-weekly-maintenance` like the rest:

| Setting | Default | |
|---|---|---|
| `SD_CLEANUP` | `on` | `off` skips the whole step |
| `LOG_ARCHIVE_DAYS` | `7` | rotated logs older than this are archived; `off` = no archiving |
| `LOG_ARCHIVE_DIR` | `/opt/logs/archive` | where they go (only logs on the same drive are taken) |
| `LOG_ARCHIVE_SOURCES` | `"/var/log /opt/logs /qbittorrent/appdata/qBittorrent/logs"` | folders to look in (with subfolders) |
| `LOG_ARCHIVE_KEEP_DAYS` | `0` | delete archived logs older than this many days; `0` = keep forever |
| `JOURNAL_MAX_SIZE` | `200M` | the journal's size cap; `off` leaves it alone |
| `RUNNER_DIAG_DIRS` | `"/home/ghrunner/actions-runner/_diag /home/ghgate/actions-runner/_diag"` | runners' diagnostic log folders to archive from; `off` = none |
| `SD_CACHES` | `on` | `off` leaves pip caches and crash reports alone |
| `SD_BIG_FILES` | `on` | `off` skips the biggest-files report |
| `PRUNE_IMAGES` | `true` | step 4: `false` keeps old images and build cache |

#### 🛟 Safe container updates (one at a time, with rollback)

`scripts/safe-update.sh` updates the containers **one at a time** instead of all at once, and checks
each one before it moves on. A container whose new image breaks goes back to its old image, the run
stops there (everything after it keeps its current image), and you get a Telegram message.

- **Order:** least critical first; `gluetun`, `cloudflared`, `pihole` last (`SAFE_UPDATE_LAST`). Kometa is skipped.
- **Checks:** the container runs, its Docker healthcheck is healthy, its ports and web page answer, and it
  doesn't restart during the next 30 s. Plus a real test for the critical ones: a DNS lookup through
  Pi-hole, the VPN's public IP is not your home IP (gluetun), the tunnel registered and
  `https://jellyfin.<domain>/health` answers (cloudflared). Updating gluetun also recreates and checks
  qBittorrent, Jackett and FlareSolverr.
- **On by default.** The Sunday run has no one to ask, so it uses the rolling update (this script, one
  container at a time). Run by hand (`sudo bash scripts/pi-weekly-maintenance.sh`) it asks
  "Use safe mode? [Y/n]": Enter, or no answer in 2 minutes, means yes. **To go back to updating everything
  at once**, put `SAFE_UPDATE=no` in `/etc/default/pi-weekly-maintenance` (or run it with `--no-safe`).
  Force it on: `SAFE_UPDATE=yes` / `--safe`. The all-at-once way only updates services that are running
  (a parked qBittorrent or Kometa outside its hours stays off), as `safe-update.sh` does.
- **On its own:** `sudo bash scripts/safe-update.sh` (all), `--dry-run` (show the order, change nothing),
  `--only "sonarr radarr"`, `--status` (last run and the image each service runs),
  `--rollback <service>` (put back the image it ran before its last safe update).
- **Log:** `/opt/logs/safe-update/updates.log`, one readable line per event: when, which container,
  old → new image, result (`updated`, `rolled_back`, `rollback_failed`, `pull_failed`), plus a line per run.
- **Telegram:** a message when a container is rolled back, is still broken, can't be downloaded, or the run
  passed; `/updates` in the bot (🍓 Pi health → 🛟 Container updates) shows the last run, the latest changes,
  the log and the images, and the events appear in `/alerts` → 📜 History.
- **State** (for picc / the bot): `/opt/logs/safe-update/` → `history.jsonl` (one line per service per run),
  `known-good.json` (current and previous good image of each service: id + registry digest),
  `last-run.json`. Images are recorded by registry digest, so `--rollback` can pull the old one back after
  a prune, as long as the registry still has it.
- **Good to know:** the weekly run is the only thing that looks for newer images. Watchtower, which did it every night at
  04:00 without these checks, is gone. Image tags are pinned to a version, so the weekly run only brings rebuilds
  of the same version; new versions arrive as a weekly Dependabot PR. Jellyfin stays on `:latest`, so it now gets
  its new versions once a week from here, not every night. The weekly run leaves out Kometa and Pi-hole: they change
  only when their tag in `docker-compose.yml` does. On a machine without the auto-update, remove the old
  containers once: `docker rm -f watchtower socket-proxy`. Both the weekly script and `safe-update.sh` run from the repo, so auto-deploy keeps them current.

</details>


### 💽 Drives: find and set up (`scripts/drive-onboard.sh`)

Finds every drive plugged into the Pi and checks it is in `/etc/fstab`, mounted and in the pools; `--setup` adds new ones after asking. It never formats or wipes.

<details>
<summary><b>What it checks, setup and the plug-in message</b></summary>

Finds every drive plugged into the Pi, skips the OS drive (SD card or boot SSD), and checks each
one is set up the way the stack expects: in `/etc/fstab` with `nofail`, mounted where it belongs,
part of the `/storage` pools, and covering the `/mnt/*` folders `docker-compose.yml` uses.
`./install.sh` runs it for the media-server, downloader and ai-memory roles.

```bash
bash scripts/drive-onboard.sh                # check only, changes nothing, no sudo needed
sudo bash scripts/drive-onboard.sh --setup   # check, then offer to add new drives to /etc/fstab and mount them
sudo bash scripts/drive-onboard.sh --install-udev   # Telegram message when a drive is plugged in
```

- For each drive: label, size, filesystem, and one of: mounted ✔, mounts on first use ✔, **new**
  (not set up), in fstab but not mounted, mounted in the wrong place, read-only, no `nofail`.
- Drives `/etc/fstab` expects that aren't plugged in, and pool branches whose drive is missing.
- **Only the OS drive found:** it prints what the Pi reports (under-voltage, `lsusb`, kernel
  messages) and the steps to try: power and powered hub, cable and port, `sudo dmesg -w` while
  plugging in (and the UAS fix for enclosures that keep resetting), `lsusb`, another computer.
- `--setup` asks before each drive and before writing, backs up `/etc/fstab` to
  `/etc/fstab.bak.<date>`, uses the same options as `pi-recovery-setup.sh`
  (`nofail`, `x-systemd.automount`, NTFS as `ntfs3` owned by your user), and refuses a folder
  that already has files in it, except the one a drive mounted by hand is at now (it keeps it there).
- `--install-udev` adds one udev rule: no timer, no background job. When a drive appears it sends
  one line, e.g. "Drive plugged in: HDD … Mounted at /mnt/HDD ✔" or "New drive plugged in … not
  set up yet". Quiet for the first 2 minutes after boot, at most once per drive per 5 minutes.
  It runs as the repo's owner, not root. `--remove-udev` takes it out.
- **Never** formats, partitions, wipes, repairs or unmounts a drive. Exit code: 0 all fine,
  1 something to look at, 2 no drive besides the OS drive.
- Tests (no real drives needed): `bash scripts/tests/test-drive-onboard.sh`

</details>


### 🧰 Rebuild a Pi from scratch (`pi-recovery-setup.sh`)

One script turns a fresh SD card into a working Pi: packages, drives, Docker, firewall, Samba and the weekly job. Edit its settings section first.

<details>
<summary><b>Steps, flags, configuration, checklist, troubleshooting</b></summary>

#### What the scripts do

##### `pi-recovery-setup.sh`
1. System update and upgrade (`apt`)
2. Install the packages in `APT_PACKAGES` (core tools, Python, Samba, ufw, fail2ban…)
3. Create the folder tree (Docker, mount points, scripts)
4. Write UUID-based drive lines to `/etc/fstab` (backup first, between markers)
5. Mount the drives and check them with `blkid`
6. Install Docker Engine and the Compose plugin
7. Create a `docker-compose.yml` only if none exists (never overwrites)
8. Pull the images in `DOCKER_IMAGES`
9. Start the containers (`docker compose up -d --remove-orphans`)
10. Basic hardening: UFW firewall (deny in, allow SSH, web and service ports) and fail2ban; then a Python venv in `/home/<user>/venv` (alias `activate-venv`). Also raises the inotify watch limit so Plex and Jellyfin notice new files (on a Pi that is already set up: `sudo bash scripts/install-inotify-limits.sh`, or the bot's `/steps`). For a faster start after a power cut, `sudo bash scripts/install-fast-boot.sh` (or `/steps` → `pi-fast-boot`). To keep the containers, and with them the house's DNS, running while Docker itself is down or restarting, `/steps` → `pi-docker-live-restore`
11. Install the weekly maintenance cron job, then write Samba's `smb.conf`
12. Enable SSH, avahi, Samba and fail2ban
13. Print a final report

**Flags:**
| Flag | Effect |
|---|---|
| `--dry-run` | Print all actions without executing |
| `--skip-docker` | Skip Docker steps entirely |
| `--skip-updates` | Skip apt update/upgrade |

##### `pi-weekly-maintenance.sh`
- Full `apt update + upgrade + dist-upgrade + autoremove`
- Pull images from Compose file, extra list, and all running containers
- **Safe mode** (below, the default; one container at a time, checked, rolled back when broken), or with
  `SAFE_UPDATE=no` `docker compose pull && up -d --remove-orphans` for the running services at once
- Docker prune: stopped containers that are not part of the compose stack (qBittorrent, Kometa stay), images and build cache unused for 7 days, unused networks
- fstab drive mount verification + auto-remount
- SD card clean-up: old rotated logs and runner diagnostic logs gzipped into `/opt/logs/archive`, `apt-get clean`,
  journal capped at 200 MB, pip caches and old crash reports deleted, the 3 biggest files reported
  (`scripts/sd_cleanup.py`, see "SD card clean-up" above)
- Disk space check with % threshold warning (default 85%)
- Log rotation (archive + gzip when > 2000 lines)
- Full text report saved to `/opt/logs/last-maintenance-report.txt`
- Optional email notification (mailutils)
- Optional Telegram bot notification

##### `pi/index.html`: documentation site
- Dark-themed interactive documentation page
- Collapsible sidebar navigation with scroll-aware active state
- Tabbed Quick Start section (Full / Dry-run / No Docker / No Updates)
- Step-by-step visual timeline for both scripts
- Interactive post-install checklist (state persisted in `localStorage`)
- Progress bar for checklist completion
- Cron schedule visualizer
- Docker services reference with port numbers
- Copy-to-clipboard code blocks
- Package reference table
- Troubleshooting guide
- Fully responsive / mobile-friendly

#### Run it

##### On the Raspberry Pi

```bash
# 1. Flash fresh SD card, boot, SSH in
# 2. Put the repo on the Pi (the weekly cron job runs straight from this checkout)
git clone https://github.com/your-github-user/homelab-as-code.git ~/Drive && cd ~/Drive

# 3. Edit the configuration section first!
nano scripts/pi-recovery-setup.sh   # update DRIVE_ENTRIES, DATA_USER, etc.

# 4. Run
sudo bash scripts/pi-recovery-setup.sh
```

##### Flags
```bash
sudo bash scripts/pi-recovery-setup.sh --dry-run        # preview only
sudo bash scripts/pi-recovery-setup.sh --skip-docker    # no Docker
sudo bash scripts/pi-recovery-setup.sh --skip-updates   # no apt update
```

#### Configuration

Edit **Section 3** of `pi-recovery-setup.sh` before first run:

| Variable | Description | Default |
|---|---|---|
| `DATA_USER` | Linux username that owns directories | `pi` |
| `DRIVE_ENTRIES` | UUID\|mountpoint\|fstype\|options | 3 example entries |
| `APP_DIRS` | Directories to create | `/home/pi/docker/...` + mounts |
| `APT_PACKAGES` | APT packages to install | core tools, Python, Samba, ufw, fail2ban… |
| `DOCKER_IMAGES` | Images to pull | the media stack's images |
| `COMPOSE_FILE` | Path to docker-compose.yml | `/home/pi/docker/docker-compose.yml` |
| `CRON_SCHEDULE` | Cron time expression | `0 3 * * 0` (Sun 03:00) |
| `TIMEZONE` | The Pi's time zone: the bot, timers and cron go by it | `Etc/UTC` |

#### Before running: checklist

- [ ] Find drive UUIDs: `lsblk -f` or `sudo blkid`
- [ ] Update `DRIVE_ENTRIES` with real UUIDs
- [ ] Set `DATA_USER` to your username
- [ ] After Pi-hole starts, set its admin password: `docker exec pihole pihole setpassword`
- [ ] Set your time zone: `TIMEZONE` in the script and `TZ=` in the compose file
- [ ] Ensure SSH key auth is set up before enabling `PasswordAuthentication no`

#### Log files

| File | Contents |
|---|---|
| `/var/log/pi-recovery-setup.log` | Full recovery run log |
| `/opt/logs/weekly-maintenance.log` | Ongoing weekly cron log (rotated) |
| `/opt/logs/last-maintenance-report.txt` | Latest maintenance summary |
| `/opt/logs/archive/<YYYY-MM>/` | Old rotated logs, gzipped by the SD card clean-up (kept unless `LOG_ARCHIVE_KEEP_DAYS` is set) |
| `/etc/fstab.bak.*` | Timestamped fstab backups |

#### Troubleshooting

| Problem | Fix |
|---|---|
| Drive not mounting | Check UUID with `lsblk -f`, update `DRIVE_ENTRIES` |
| Docker pull fails | Check network: `ping 8.8.8.8`; re-run the script |
| Port 53 conflict (Pi-hole) | `sudo systemctl disable systemd-resolved` |
| Cron not running | `sudo crontab -l`; check script is `chmod +x` |
| Script fails mid-run | Check `/var/log/pi-recovery-setup.log` |

#### Hardening ideas

- Set up SSH key authentication, then disable password login (commented out in step 10 of the script)
- Give the Pi a fixed IP (router DHCP reservation)
- Add Fail2ban jails for SSH

</details>


### 📁 Project structure

Where everything lives in the repo.

<details>
<summary><b>The folder tree</b></summary>

```
├── install.sh                ← choose this machine's ROLES (menu) and set them up
├── docker-compose.yml        ← the whole stack; each service belongs to a role (compose profile)
├── helm/pi-stack/            ← the same stack + roles as a Helm chart (Kubernetes), kept in sync by CI
├── hermes/                   ← Hermes AI agent: install.sh (Linux), wsl/install.ps1 (Windows), terraform/
├── cloudflared/              ← tunnel.env.example (Cloudflare Tunnel token for Jellyfin from anywhere)
├── watchsync/                ← setup.sh + watchsync.env.example: watch progress Jellyfin ⇄ Plex
├── livetv/                   ← free German channels for Jellyfin Live TV: germany.m3u + setup.py + guide.py (TV guide with pictures)
├── jellyfin/                 ← Jellyfin's look: theme.css + apply-theme.py (on, --check, --undo); missing-titles/: search shows titles not in the library, Play downloads (German ones from LocalIndex too) or records them, every page has a trailer
├── qbittorrent/              ← VPN + qBittorrent files: vpn.env (git-ignored), vpn.env.example, start-up script (also Sonarr, Radarr, Bazarr)
├── config/kometa/            ← Kometa config template (real config.yml is not in git)
├── scripts/
│   ├── pi-recovery-setup.sh  ← first-boot provisioning script
│   ├── pi-weekly-maintenance.sh
│   ├── pi-deploy.sh          ← auto-update: runs on a GitHub webhook after each merge (install-auto-update.sh)
│   ├── safe-update.sh        ← one-at-a-time container updates with rollback
│   ├── sd_cleanup.py         ← weekly SD card clean-up: old logs and runner logs into /opt/logs/archive, apt and pip caches, old crash reports, journal cap, biggest files
│   ├── perf-snapshot.sh      ← measure CPU/load/temperature before and after a change
│   ├── move-hidden-folders.py ← one-time move of download folders out of the libraries
│   ├── offsite/              ← offsite box sync: copies finished downloads home (systemd timer)
│   ├── backup-uplink/        ← backup line: the phone's hotspot only while the home line is down
│   ├── ci/                   ← the Pi's PR test runner and the Pi-hole test
│   └── gsbot/                ← Telegram bot: downloads, alerts, /fix, /claude (see its README)
├── docs/HOW_IT_WORKS.md      ← start here: how the whole system works (services, VPN, auto-update, self-healing)
├── docs/ARCHITECTURE.md      ← how the bot, Hermes and the local LLM fit together (diagrams)
├── docs/HOMELAB.md           ← the whole home lab: every machine, its OS and its apps (diagrams)
├── picc/                     ← Pi Command Center: terminal dashboard (containers, services, jobs, ports)
├── kagentdb/                 ← Postgres for Hermes's memory: env template, nightly backup
├── whatsapp-bot/             ← WhatsApp group bot: tag it and it translates English ↔ another language (see its README)
├── pc/                       ← LAN PC helpers: power, Windows / Omarchy switch, Ansible jobs, repo auto-update, Whisper (voice notes)
└── pi/                       ← config/smb.conf, scripts/fix-plex-mergerfs.sh,
                                 index.html (interactive documentation site)
```

> New here? Read [docs/HOW_IT_WORKS.md](docs/HOW_IT_WORKS.md) first: one guide to every part and how they fit.

> Secrets (`scripts/gsbot/.env`, `config/kometa/config.yml`) and runtime data
> (Plex cache, Kometa logs, bot state files) are git-ignored. Every key and password
> goes in one of a few files: see [API keys: where each one goes](#-api-keys-where-each-one-goes).

</details>
