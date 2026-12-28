# Architecture: the bot, Hermes and the local LLM

[Open the interactive homelab guide](homelab.html) to explore computers, services, and request paths.

For every machine in the lab with its OS and apps on one map, see [HOMELAB.md](HOMELAB.md).

How the Telegram bot on the Pi, the Hermes IT agent and the local LLM on the PC fit together.
The diagrams are Mermaid, so GitHub draws them.

## 1. The big picture

Two machines on the home LAN, plus GitHub:

- **The Pi** (`192.168.1.3`, always on): the media stack in `docker-compose.yml` and the
  Telegram bot `gsbot` (a systemd service, not a container).
- **The LAN PC** (`192.168.1.2`, the gaming PC, dual-boots Omarchy and Windows, often off):
  the GPU. Ollama serves the models, and Hermes (kagent on minikube) uses them. On Windows,
  Hermes runs in WSL (section 8).
- **GitHub:** the source of truth. The Pi and Hermes both deploy themselves from `main`.

```mermaid
flowchart LR
    you(["📱 the owner<br/>Telegram"])

    subgraph PI["🍓 Raspberry Pi · always on"]
        bot["gsbot<br/>Telegram bot<br/>(systemd)"]
        stack["Media stack<br/>docker-compose.yml<br/>Plex · Jellyfin · *arr<br/>qBittorrent via Gluetun VPN"]
        claude_pi["Claude Code<br/>(/claude, Agent SDK)"]
    end

    subgraph PC["💻 LAN PC · GPU · often off"]
        ollama["Ollama :11434<br/>qwen3.5:9b (Hermes + Coder)"]
        subgraph MK["minikube"]
            kagent["kagent 1.0<br/>Agent hermes<br/>A2A :8083"]
            tools["MCP tool servers<br/>hermes-ssh · playwright"]
        end
    end

    anthropic[("☁️ Anthropic API<br/>Claude")]
    gh[("🐙 GitHub<br/>your-github-user/homelab-as-code")]

    you <--> bot
    bot -- "/ai, AI features<br/>HTTP :11434" --> ollama
    bot -. "PC off → fallback" .-> anthropic
    bot -- "/hermes, alerts<br/>A2A JSON-RPC :8083" --> kagent
    bot --> claude_pi
    claude_pi --> anthropic
    bot -- "docker, logs, /diag" --> stack
    kagent -- "model calls" --> ollama
    kagent --> tools
    tools -- "SSH (key, read-only by default)" --> PI
    tools -- "GitHub MCP, issues" --> gh
    gh -- "pi-deploy.sh every 5 min" --> PI
    gh -- "Argo CD sync" --> kagent
```

## 2. Three ways to get AI, from cheap to powerful

| | `/ai` and AI features | `/hermes` and Hermes alerts | `/claude` |
|---|---|---|---|
| Module | `scripts/gsbot/local_ai.py` | `scripts/gsbot/hermes.py` | `scripts/gsbot/claude_chat.py` |
| Runs on | Ollama on the PC | kagent on the PC (model in Ollama) | the Pi, model in the cloud |
| Model | auto (e.g. `qwen3:8b`) | `qwen3:8b` | Claude |
| Can do | answer text, no tools | fixed tools: diagnose, read logs, restart, file issues | anything: files, shell, git |
| Changes the Pi? | no | only after your ✅ Allow | only after your ✅ Allow (by default) |
| Cost | free | free | paid |
| When the PC is off | falls back to Claude | stays quiet; normal alerts still come | not affected |

The rule in `CLAUDE.md`: a feature that needs AI calls `text, source = await local_ai.ask(prompt)`,
never an API directly. That keeps it free when the PC is up.

## 3. The bot (`scripts/gsbot/`)

One process, `gsbot2.py`, built on python-telegram-bot. Each feature is a module with
`register(app)`, which adds its commands and a callback prefix for its buttons.

```mermaid
flowchart TB
    tg(["Telegram"]) --> main["gsbot2.py<br/>main(), on_button, alerts, HELP_TEXT"]
    main --> menu["menu.py<br/>/menu buttons, '/' list"]

    subgraph media["Media"]
        torrent["torrent2.py /dl"]
        watch["watchlist.py"]
        dlv["downloads_view.py"]
        ait["ai_torrents.py 🧠 pick"]
        disc["discover.py · discover_more.py · tonight.py · trending.py"]
        ren["renamer.py"]
        prof["media_profile.py · av_interview.py"]
        sg["streamguard.py /stream"]
    end

    subgraph ops["Pi health / ops"]
        diag["autodiag.py /diag"]
        fix["fixer.py /fix<br/>update · restart · rollback"]
        vpn["vpn.py /vpn"]
        news["deploynews.py /whatsnew"]
    end

    subgraph ai["AI"]
        lai["local_ai.py /ai<br/>ask() for everyone"]
        her["hermes.py /hermes<br/>+ watcher"]
        cc["claude_chat.py /claude"]
    end

    main --> media & ops & ai
    ait & disc & prof & diag --> lai
    diag & sg & vpn & ren --> her
    fix --> her
```

- **Settings** come from `scripts/gsbot/.env` (template `.env.example`). Owner-only actions check
  `TELEGRAM_ALLOWED_USER_ID`.
- **State** (subscribers, alerts, sessions) is JSON next to the code and git-ignored.
- **Alerts:** `/alerts` lets you subscribe to each kind. The `hermes_*` toggles decide which ones
  Hermes looks at first.

## 4. The local LLM (`local_ai.py`)

```mermaid
sequenceDiagram
    participant F as Feature (/ai, /diag Explain, 🧠 pick…)
    participant L as local_ai.ask()
    participant O as Ollama on the PC
    participant C as Claude API

    F->>L: prompt
    L->>O: /api/chat (model auto: loaded on GPU, else newest)
    alt PC up
        O-->>L: answer
        L-->>F: text, "🔵 Local · qwen3:8b"
    else PC off / timeout / error
        L->>C: same prompt (LOCAL_AI_FALLBACK=claude)
        C-->>L: answer
        L-->>F: text, "🟠 Claude · PC unavailable: …"
    end
```

- `LOCAL_AI_URL` points at Ollama. Leave it empty and every answer comes from Claude.
- `/ai wake` sends Wake-on-LAN (`LOCAL_AI_WOL_MAC`). `/ai status` shows whether the model fits on the GPU.
- The PC has an 8 GB GPU, so the model has to fit in VRAM (section 10 of `scripts/gsbot/README.md`).

## 5. Hermes (`hermes/` and `scripts/gsbot/hermes.py`)

Hermes is an IT/DevOps agent. It has **fixed tools, not a raw shell**: an 8B model is good at
reading evidence and choosing a tool, but unreliable at free-form shell work.

### Inside the PC

```mermaid
flowchart LR
    a2a["hermes-a2a.service<br/>port-forward → 192.168.1.2:8083"] --> agent

    subgraph kagent_ns["namespace kagent"]
        agent["Agent hermes<br/>05-agent.yaml"]
        tmpl["AgentTemplate<br/>04-agenttemplate.yaml<br/>prompt · topic index · tool bindings"]
        harness["Harness<br/>03-harness.yaml"]
        mc["ModelConfig hermes3-ollama<br/>01-modelconfig.yaml<br/>num_ctx 16384"]
        ghmcp["RemoteMCPServer github<br/>07 · read-only"]
    end

    subgraph tools_ns["namespace hermes-tools"]
        ssh["hermes-ssh MCP<br/>02-ssh-mcp.yaml<br/>image from CI"]
        pw["playwright MCP<br/>06-playwright-mcp.yaml"]
    end

    bridge["namespace ollama<br/>ExternalName → host.minikube.internal<br/>00-ollama-bridge.yaml"]
    ollama["Ollama on the host :11434"]

    agent --- tmpl & harness
    tmpl --> mc --> bridge --> ollama
    tmpl --> ssh & pw & ghmcp
    ssh -- SSH --> pi["🍓 Pi"]
    pw -- "HTTP: Pi web UIs" --> pi
    ghmcp --> gh[("GitHub")]
```

Tools in `hermes/ssh-mcp/server.py`:

| No approval (read-only) | Needs ✅ Allow |
|---|---|
| `list_hosts`, `pi_checkup`, `ssh_diagnose` (also the system, storage and /var/log checks), `security_audit`, `container_check`, `log_search`, `library`, `web_read` and `http_request` on home addresses, `recent_commits`, `preview_issue`, GitHub read tools, `browser_find`, read-only `ssh_run` commands | `ssh_confirm` (what `ssh_run` holds: changes, and files outside the logs and the repo), `web_confirm` (any request that leaves the home network), `browser_navigate`, `restart_container`, `remove_media`, `restore_media`, `file_issue`, `http_send` |

### A request with an approval

```mermaid
sequenceDiagram
    participant U as the owner (Telegram)
    participant B as gsbot hermes.py
    participant K as kagent (Agent hermes)
    participant T as hermes-ssh MCP
    participant P as Pi

    U->>B: /hermes radarr is down
    Note over B: one queue per chat:<br/>a 2nd request waits ⏳
    B->>K: A2A message/send (+ HITL extension)
    K->>T: ssh_diagnose (read-only, no approval)
    T->>P: ssh: docker ps, logs…
    P-->>T: output (trimmed, redacted)
    T-->>K: result
    K-->>B: task input-required: restart_container(radarr)
    B->>U: reason + ✅ Allow / ❌ Deny
    U->>B: ✅ Allow
    B->>K: approval
    K->>T: restart_container(radarr)
    T->>P: docker restart radarr
    K-->>B: final answer
    B->>U: 🤖 Hermes: what it found and did
```

- **Denied twice?** The bot answers repeats of the same denied call by itself, then stops the task.
- **Replies:** replying to a Hermes message sends the quoted text along with the reply.

### Hermes alerts

The bot's watcher (`HERMES_WATCH`, every 60 s) and the existing alerts collect evidence **on the
Pi first**, then ask Hermes for the cause and a suggested fix:

```mermaid
flowchart LR
    ev["Crash / OOM · drive missing / disk full ·<br/>load, RAM, heat · stream / VPN · rename"] --> col["bot collects facts<br/>on the Pi"]
    col --> up{"PC reachable?<br/>alert on in /alerts?"}
    up -- yes --> h["Hermes explains<br/>(HERMES_ALERT_TIMEOUT)"] --> msg["🤖 report replaces the plain alert<br/>(hermes_replace)"]
    up -- "no / timeout" --> plain["plain alert"]
    msg --> fix["any fix still needs ✅"]
```

## 6. How changes get deployed

Everything is deployed from `main`. Nobody edits the Pi or the cluster by hand.

```mermaid
flowchart LR
    pr["PR"] --> ci["CI<br/>bot-check · compose-smoke ·<br/>ai-review · hermes-image"] --> main["merge to main"]
    main -- "every 5 min" --> deploy["Pi: pi-deploy.sh<br/>fast-forward · compile check ·<br/>compose up · restart bot"]
    main -- "hermes/ssh-mcp changed" --> img["hermes-image builds<br/>your-github-user/hermes-ssh-mcp:sha-…<br/>and pins it in 02-ssh-mcp.yaml"]
    main -- "hermes/manifests changed" --> argo["Argo CD on the PC<br/>selfHeal, no prune"]
    img --> argo
    deploy --> tgnews["Telegram: /whatsnew"]
```

- **Not in git** (by design): `scripts/gsbot/.env`, `qbittorrent/vpn.env`,
  `cloudflared/tunnel.env`, the bot's JSON state, and on the PC the Secrets `hermes-ssh-key`,
  `github-mcp` and the Argo deploy key. Argo never creates, changes or deletes them.

## 7. Trust boundaries

| Boundary | Guard |
|---|---|
| Telegram → bot | only `TELEGRAM_ALLOWED_USER_ID` can use owner commands |
| Bot → Hermes (`:8083`) | PC firewall: only the Pi can reach it |
| PC → Ollama (`:11434`) | PC firewall: only the Pi and minikube |
| Hermes → Pi | dedicated SSH key, pinned host key, fixed tools, ✅ for anything that changes the Pi |
| Hermes → web | `web_read` and `http_request` / `http_send` block internal IPs, output capped and redacted; everything outside the home network needs approval |
| Hermes → GitHub | fine-grained token, one repo, read-only except issues |
| Tool output → model | trimmed and redacted (tokens, passwords, WireGuard keys) |
| `/claude` on the Pi | owner only; anything beyond reading asks ✅ |

## 8. Hermes on Windows (dual boot)

The PC dual-boots Omarchy and Windows. Whichever one is running serves the same Hermes, on the
same address: `HERMES_URL=http://192.168.1.2:8083` doesn't change. On Windows, Hermes runs in
WSL 2 (Debian, systemd on, NAT networking), set up by one command:
`hermes\wsl\install.ps1`, which runs `hermes/wsl/setup.sh` inside WSL.

```mermaid
flowchart LR
    pi["🍓 Pi gsbot"]

    subgraph WIN["🪟 Windows · 192.168.1.2"]
        fw["Windows firewall<br/>'Hermes A2A': 8083 from the Pi only<br/>'Hermes Ollama': 11434<br/>Wi-Fi profile: Private"]
        proxy["netsh portproxy<br/>0.0.0.0:8083 → 127.0.0.1:18083<br/>(IP Helper service)"]
        ollama["Ollama for Windows :11434<br/>GPU · qwen3.5:9b"]
        task["Task Scheduler 'Hermes WSL'<br/>at startup + logon: keeps WSL running,<br/>restarts it within 5 min"]

        subgraph WSL["WSL 2 · Debian · NAT networking"]
            a2a["hermes-a2a.service<br/>port-forward 0.0.0.0:18083"]
            relay["hermes-ollama-relay.service<br/>socat 192.168.49.1:11435 → Windows :11434<br/>(Windows address picked at each start; + nat rule 11434 → 11435)"]
            subgraph MK["minikube (Docker Engine)"]
                kagent["kagent · Agent hermes"]
                argo["Argo CD<br/>own read-only deploy key"]
            end
        end
    end

    pi -- "A2A :8083" --> fw --> proxy -- "localhost" --> a2a --> kagent
    kagent -- "model calls via think-switch, then 192.168.49.1:11434" --> relay --> ollama
    pi -- "/ai :11434" --> fw --> ollama
    task -. starts .-> WSL
    argo -- "syncs hermes/manifests from main" --> kagent
```

Why it's built this way (each was found while testing on the PC):

- **NAT, not mirrored networking.** In mirrored mode WSL puts a seccomp listener on PID 1 that
  every process inherits. gVisor's systrap platform (Hermes's sandbox) can't install its own
  (`EBUSY`), and every sandbox dies with `creating process: out of memory`
  (agent-substrate/substrate#4163). Under NAT, `Seccomp_filters` on PID 1 is `0` and it works.
- **The relay on 8083.** The LAN can't reach WSL directly (under mirrored mode it timed out too,
  even with a Hyper-V firewall Allow rule), while Windows itself reaches WSL on `localhost`. So
  Hermes listens on `18083` inside WSL, and Windows relays `8083` to it behind a normal Windows
  firewall rule that only lets in the Pi.
- **Private network.** Windows had the home Wi-Fi as Public, which blocked the Pi. The installer
  switches it to Private.
- **The Ollama relay.** Git says the cluster finds Ollama at the minikube bridge
  (`00-ollama-bridge.yaml`, the same as on Omarchy, and Argo CD keeps it that way). On Windows,
  Ollama runs outside WSL, so a `socat` relay on the bridge forwards those calls to Windows.
- **Same config on both systems.** Each one has its own Argo CD, syncing `hermes/manifests`
  from `main`.

**What starts when:**

| When | What |
|---|---|
| Windows boots | Ollama server and "Hermes WSL" scheduled tasks start before sign-in; the 8083 relay (saved, IP Helper starts automatically), firewall rules, network profile |
| You sign in | Ollama (tray app), the "Hermes WSL" task → WSL → systemd starts minikube, kagent, `hermes-a2a`, the Ollama relay |
| You lock the PC (Win+L) | everything keeps running. Sleep must be **Never** when plugged in |
| Asleep or powered off | Hermes is unreachable: the bot sends the plain alerts and `/ai` falls back to Claude |

**Memory:** both systems share one memory in `kagent-db` (Postgres + pgvector) on the Pi.
`hermes/kagent/use-shared-db.sh` points each system's kagent at it: Secrets with the two
connection strings (owner for migrations, read/write at runtime) and a `helm upgrade`. On the Pi,
`kagentdb/setup-kagent.sh` creates kagent's roles, schema and pgvector (`hermes/README.md` →
"Windows (WSL) and shared memory").

## Where to read more

- The whole system (containers, VPN, auto-update, self-healing, troubleshooting): [HOW_IT_WORKS.md](HOW_IT_WORKS.md)
- Bot commands: `scripts/gsbot/README.md` (section 10 `/ai`, section 13 `/hermes`, section 8 `/claude`)
- Hermes rebuild and updates: `hermes/README.md` (Windows: "Windows (WSL) and shared memory")
- Media stack, VPN, auto-update, AI review: `README.md`
- The original design notes for the local agent: `docs/local-agent/PLAN.md`
