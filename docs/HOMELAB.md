# Home lab: every machine, its OS and what runs on it

One map of the whole lab: the hardware, the OS on each machine, the apps on top, and how they talk.
For the bot, Hermes and the local LLM in depth, see [ARCHITECTURE.md](ARCHITECTURE.md); to click
through it, open the [interactive guide](homelab.html).

> Built from the repo (compose file, roles, installers, workflows, Hermes manifests). Anything the
> repo doesn't show is marked *(not in the repo)*. Addresses, tokens and accounts are left out on
> purpose.

## 🗺️ The whole lab

```mermaid
flowchart TB
    you(["📱 the owner · Telegram"])
    hh["🎮 Handheld<br/>Moonlight · pc-remote page"]

    subgraph HOME["🏠 Home LAN (behind CGNAT)"]
        subgraph PI["🍓 Raspberry Pi 4 · always on<br/>Raspberry Pi OS Trixie (Debian 13) · ARM64"]
            pi_sys["systemd<br/>gsbot · deploy webhook · seedbox-sync<br/>pc-remote · Samba · GitHub runners"]
            pi_dock["Docker Compose<br/>Plex · Jellyfin · *arr · qBittorrent<br/>Gluetun · Pi-hole · kagent-db"]
            pi_disk[("USB drives<br/>mergerfs /storage")]
        end

        subgraph PC["💻 GamingPC · RTX 4060 laptop · often off<br/>dual boot: Windows ⇄ Omarchy"]
            pc_win["Windows<br/>Ollama · Apollo · WSL 2 → minikube → kagent Hermes"]
            pc_omarchy["Omarchy<br/>Ollama · minikube → kagent Hermes"]
            pc_ci["WSL 2<br/>CI runners pc-ci · pc-ci-dep · hermes-pc"]
        end

        subgraph PAD["💻 NpuLaptop laptop<br/>Windows + WSL 2"]
            npu["NPU agent (standby Hermes)<br/>Phi-4-mini on OVMS"]
        end

        mini["🖥️ Mini PC · planned<br/>Debian 13 · i5 Quick Sync<br/>media-server + downloader roles"]
    end

    subgraph CLOUD["☁️ Outside"]
        gh[("🐙 GitHub<br/>repo · Actions · Codex · PR-Agent")]
        sb[("📦 seedbox<br/>qBittorrent")]
        cf[("Cloudflare Tunnel")]
        vpnp[("VPN provider<br/>WireGuard")]
        ai[("Anthropic · Claude")]
    end

    you <--> pi_sys
    pi_sys -- "manages" --> pi_dock
    pi_dock --- pi_disk
    pi_dock -- "downloads" --> vpnp
    pi_sys -- "SFTP pull" --> sb
    pi_dock -- "Jellyfin from anywhere" --> cf
    gh -- "webhook → pi-deploy.sh" --> pi_sys
    pi_sys -- "/hermes · /ai" --> pc_win & pc_omarchy
    pc_win & pc_omarchy -- "SSH tools" --> PI
    pc_win & pc_omarchy -- "memory" --> pi_dock
    pc_ci & pi_sys -- "runs jobs" --> gh
    pi_sys -. "PC off" .-> ai
    hh -- "game stream" --> pc_win
    hh -- "jobs" --> pi_sys
    mini -. "would take over media" .-> pi_dock
```

| Machine | Hardware | OS | Main job |
|---|---|---|---|
| 🍓 Raspberry Pi | Pi 4, SD card + USB drives | Raspberry Pi OS Trixie (Debian 13), ARM64 | always on: media stack, DNS, bot, deploys, CI |
| 💻 GamingPC | Gaming laptop, RTX 4060 (8 GB) | Windows (WSL 2 Debian) and Omarchy, dual boot | GPU: Ollama, Hermes, game streaming, CI |
| 💻 NpuLaptop | laptop with an NPU | Windows + WSL 2 | standby Hermes when GamingPC is off |
| 🖥️ Mini PC *(planned)* | i5 with Quick Sync, 2-bay enclosure | Debian 13 server | media apps and drives, once moved off the Pi |
| 🎮 Handheld | Anbernic RG40XX H *(model not in the repo)* | *(not in the repo)* | Moonlight client, pc-remote jobs, game save backups to the Pi |
| ☁️ Seedbox | a managed seedbox | managed | downloads and seeds private-tracker torrents |

## 🍓 Raspberry Pi

Always on. Roles `agent`, `dns`, `ai-memory`, `monitoring`, `media-server`, `downloader`, `vpn` (`scripts/roles.sh`).

<details>
<summary><b>▸ Details: everything on the Pi</b></summary>

```mermaid
flowchart TB
    subgraph HW["Hardware"]
        sd["SD card<br/>OS"]
        hdd[("/mnt/HDD<br/>appdata · downloads")]
        ssd[("/mnt/DualSSD · Samsung_SSD<br/>Crucial_SSD")]
        pool[("mergerfs<br/>/storage/shows · /storage/movies")]
        hdd & ssd --> pool
    end

    subgraph OS["Raspberry Pi OS Trixie (Debian 13) · systemd"]
        bot["gsbot<br/>Telegram bot · /claude · /codex"]
        hook["github_webhook.py<br/>→ pi-deploy.sh · deploy_health.py"]
        upd["auto-update timer<br/>5-min backup check"]
        seed["seedbox-sync timer<br/>every 2 min"]
        remote["pc_remote.py<br/>handheld job page"]
        smb["Samba<br/>drives + Movies / Shows"]
        maint["weekly maintenance · safe-update<br/>Pi-hole backup"]
        picc["picc<br/>terminal dashboard"]
        run["GitHub runners<br/>pi · pi-gate"]
    end

    subgraph DC["Docker Compose (docker-compose.yml)"]
        subgraph VPN["profile vpn + downloader · network of gluetun"]
            gl["Gluetun<br/>WireGuard VPN, kill switch"]
            qb["qBittorrent"]
            jk["Jackett"]
            fs["FlareSolverr"]
        end
        arr["Sonarr · Radarr · Bazarr"]
        med["Plex · Jellyfin · Kometa"]
        ws["watchsync<br/>Plex ⇄ Jellyfin"]
        cfd["cloudflared"]
        ph["Pi-hole<br/>DNS for the house"]
        db[("kagent-db<br/>Postgres + pgvector")]
        wt["Watchtower"]
    end

    bot -- "docker, logs, /fix" --> DC
    hook -- "compose up" --> DC
    arr --> qb & jk
    jk --> fs
    qb & arr & med --- pool
    ws --- med
    cfd --> med
    seed --> pool
    smb --- pool
```

| Layer | What |
|---|---|
| Containers | Gluetun, qBittorrent, Jackett, FlareSolverr, Sonarr, Radarr, Bazarr, Plex, Jellyfin, Kometa, watchsync, cloudflared, Pi-hole, kagent-db, Watchtower, socket-proxy, and with the monitoring role Grafana, VictoriaMetrics, node-exporter, docker-stats, ci-runners, seedbox-exporter, uplink-exporter, status-page |
| Host services | gsbot, deploy webhook + auto-update, seedbox-sync, pc-remote, Samba, weekly maintenance, Pi-hole backup, Pi-hole list check, picc |
| CI | two self-hosted runners: `pi` (tests on the Pi) and `pi-gate` (AI review and merge gate) |
| Storage | OS on the SD card; data on USB drives, shows and movies on mergerfs pools under `/storage` |
| Also as code | the same stack as a Helm chart in `helm/pi-stack/` (kept in sync by CI) |

</details>

## 💻 GamingPC (the GPU PC)

Dual-boots Windows and Omarchy. Whichever is up serves the same Hermes on the same port.

<details>
<summary><b>▸ Details: Windows and Omarchy</b></summary>

```mermaid
flowchart TB
    subgraph WIN["🪟 Windows"]
        oll["Ollama · GPU<br/>qwen3.5:9b"]
        apollo["Apollo<br/>Moonlight host"]
        ssh["OpenSSH :2222<br/>pc-power (forced command)"]
        tasks["Task Scheduler<br/>Hermes WSL · Hermes Ollama"]
        proxy["portproxy + firewall<br/>A2A from the Pi only"]
        subgraph WSL["WSL 2 · Debian · systemd"]
            a2a["hermes-a2a · hermes-ui"]
            relay["Ollama relay (socat)"]
            upd["pc-auto-update"]
            runners["GitHub runners<br/>pc-ci · pc-ci-dep · hermes-pc"]
            subgraph MK["minikube (Docker Engine)"]
                kag["kagent<br/>agents hermes · coder"]
                mcp["MCP servers<br/>hermes-ssh · playwright · github"]
                argo["Argo CD<br/>syncs hermes/manifests"]
            end
        end
    end

    subgraph OMARCHY["🐧 Omarchy"]
        oll2["Ollama · GPU"]
        mk2["minikube → kagent · MCP · Argo CD"]
        ssh2["OpenSSH :22<br/>pc-power"]
        upd2["pc-auto-update"]
    end

    tasks -.-> WSL
    proxy --> a2a --> kag
    kag --> relay --> oll
    kag --> mcp
    argo --> kag
    mk2 --> oll2
```

| Layer | What |
|---|---|
| Hardware | Gaming laptop, RTX 4060 with 8 GB (the model has to fit in VRAM) |
| Windows | Ollama, Apollo (game streaming), OpenSSH for `/pc`, repo auto-update (Task Scheduler), WSL 2 Debian with minikube, kagent, MCP servers and Argo CD |
| Omarchy | the same Hermes stack natively, OpenSSH for `/pc`, repo auto-update |
| CI | runners in WSL: `pc-ci` (everyday checks), `pc-ci-dep` (Dependabot, a fresh runner per job), `hermes-pc` (Hermes health). They run only while WSL does. With NpuLaptop off, `pc-ci` also takes the `scripts` check, and it takes `secrets` and `lists` (`PC_CI`) |
| Control | `/pc` reboots into the other OS; Ansible jobs (`pc/ansible/`) from the handheld |

</details>

## 💻 NpuLaptop (the NPU laptop)

A small standby Hermes for when GamingPC is off.

<details>
<summary><b>▸ Details</b></summary>

| Layer | What |
|---|---|
| Hardware | laptop with an NPU |
| OS | Windows + WSL 2 (Debian), set up by `hermes\wsl\install.ps1 -NpuAgent` |
| Apps | OVMS serving Phi-4-mini (int4) on the NPU; minikube + kagent with one agent, `npu-agent` (10 tools), controller at 0 replicas until needed |
| Reach | local only (A2A on WSL's localhost); OVMS :8765 also from the Pi, for the bot's daily backup check |
| CI | optional `pad-ci` runners (`hermes/ci/install-ci-runner.sh --pad`) for the `scripts` check while online |

</details>

## 🔀 Main flows

<details>
<summary><b>▸ Downloads: request → library</b></summary>

```mermaid
flowchart LR
    req["/dl in Telegram<br/>or Sonarr / Radarr"] --> jk["Jackett + FlareSolverr<br/>(through the VPN)"]
    jk --> pick{"where does the<br/>torrent go?"}
    pick -- "the Pi" --> qb["qBittorrent on the Pi"] --> vpn["Gluetun VPN"] --> net(("Internet"))
    pick -- "seedbox" --> sb["seedbox<br/>downloads + seeds"]
    hand["BookTracker · PrivTracker<br/>added by hand"] --> sb
    sb -- "seedbox-sync, SFTP every 2 min" --> stage["hidden staging folder<br/>on /storage"]
    qb --> lib[("/storage/shows · /storage/movies")]
    stage -- "Sonarr / Radarr import (rename)" --> lib
    lib --> scan["Plex + Jellyfin rescan<br/>Telegram message"]
```

</details>

<details>
<summary><b>▸ Watching: library → screens</b></summary>

```mermaid
flowchart LR
    lib[("/storage")] --> plex["Plex"] & jf["Jellyfin"]
    plex <-- "watchsync every 30 min" --> jf
    jf -- "Cloudflare Tunnel" --> away(["away from home"])
    plex & jf --> tv(["TVs, phones at home"])
    lib -- "Samba" --> lan(["PCs on the LAN"])
    pc["GamingPC · Apollo"] -- "Moonlight" --> hh(["🎮 Handheld"])
```

</details>

<details>
<summary><b>▸ Code: PR → deployed</b></summary>

```mermaid
flowchart LR
    pr["PR"] --> ci["checks<br/>pc-ci · pi runners · GitHub-hosted"]
    ci --> gate["ai-review gate on pi-gate<br/>PR-Agent · Codex when risky"]
    gate --> main["merge to main"]
    main -- "webhook" --> pi["Pi: pi-deploy.sh<br/>health check, rollback"]
    main -- "every 5 min" --> pcu["GamingPC: pc-auto-update"]
    main -- "hermes/manifests" --> argo["Argo CD → kagent"]
    main -- "hermes/ssh-mcp" --> img["hermes-image build"] --> argo
    main --> docs["docs-sync (Claude)"]
```

</details>

<details>
<summary><b>▸ AI: who answers what</b></summary>

```mermaid
flowchart LR
    tg(["Telegram"]) --> bot["gsbot on the Pi"]
    bot -- "/ai" --> oll["Ollama on GamingPC"]
    bot -- "/hermes · alerts" --> her["Hermes on GamingPC<br/>(A2A)"]
    bot -- "/claude · /codex" --> cloud["Claude Code · Codex<br/>on the Pi"]
    bot -. "PC off" .-> cloud
    her --> oll
    her -- "SSH tools, ✅ before changes" --> pi["the Pi"]
    her -- "issues" --> gh["GitHub"]
    her --- db[("kagent-db on the Pi<br/>shared memory")]
    npu["NPU agent on NpuLaptop"] -. "standby, same memory" .- db
```

</details>
