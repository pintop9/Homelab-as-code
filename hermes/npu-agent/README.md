# NPU agent (NpuLaptop, Phi-4-mini on the NPU)

Hermes's small standby on the laptop (NpuLaptop, 192.168.1.11), for when the main Hermes PC
(192.168.1.2) is off. Built the same way as the main Hermes on Windows (`hermes/wsl/install.ps1`
+ `hermes/wsl/setup.sh`: Docker Engine, minikube and kagent 1.0.0 in WSL), with
`HERMES_PROFILE=npu`:

| | Main Hermes | NPU agent |
|---|---|---|
| Model | `qwen3.5:9b` in Ollama (GPU) | Phi-4-mini, int4 AWQ, in OVMS on the NPU (`ovms/README.md`) |
| Manifests | `hermes/manifests` via Argo CD | this overlay, `kubectl apply` (no Argo CD) |
| Agents | `hermes`, `coder` | `npu-agent` only (short prompt, 10 tools; A2A `/agents/kagent/npu-agent`) |
| Tools | everything | pi_checkup, system_check, log_search, network_check, media_apps, stack_info, recall, remember, hermes_help; restart_container and web_confirm (a check of an outside site) with the owner's Allow tap |
| minikube | 6 CPUs, 10 GB | 4 CPUs, 6 GB (WSL capped at 8 GB) |
| Reachable from | the Pi's bot (8083, 8084) | this laptop only (A2A on WSL's 127.0.0.1:18083) |
| kagent controller | running | **0 replicas** (standby) |

## Install

```powershell
powershell -ExecutionPolicy Bypass -File hermes\wsl\install.ps1 -NpuAgent
```

No admin needed, except once for the firewall rules it prints (OVMS from WSL and the Pi only). It registers two
logon tasks: "NPU agent OVMS" (`ovms/start-ovms.ps1`) and "NPU agent WSL" (keeps WSL running).
At the end the NPU agent works with its **own** memory (kagent's bundled DB in minikube) and its controller
is still running: that's safe, it only writes to its own database.

## Moving a PC from the old "backup Hermes" names

Earlier installs used `hermes/backup`, `install.ps1 -Backup`, the Agent `hermes`, the tasks
"Hermes backup OVMS/WSL", the firewall rule "Hermes backup OVMS (WSL)" and the unit `hermes-ovms-relay`.
To move one over (safe to re-run; admin only for the firewall rules, the WSL rule's new name and the
Pi's rule for the daily backup check, else it prints the commands):

```powershell
powershell -ExecutionPolicy Bypass -File hermes\npu-agent\rename-on-pc.ps1
```

The old Agent `hermes` is removed **without** its controller running (its finalizer is cleared first):
while this kagent points at the Pi, letting the controller finalize it would delete the main Hermes's
agent row in the shared kagent-db.

## SSH key for the Pi (by hand, only after the owner says yes)

`setup.sh` makes `~/.ssh/hermes_pi_ed25519` in WSL and prints its public key, but never copies it to the
Pi and never tries it (each rejected key counts as a failed login for the Pi's fail2ban). To add it:

```bash
# in WSL (wsl -d Debian), once the owner has said yes; asks for the Pi's password once
ssh-copy-id -o IdentitiesOnly=yes -i ~/.ssh/hermes_pi_ed25519.pub pi@192.168.1.3 && touch ~/.ssh/hermes_pi_ed25519.added
```

## Shared memory with the main Hermes (kagent-db on the Pi)

Two kagent controllers must never write to kagent-db at the same time. Each one writes its own agent
config and every chat, and kagent numbers task events per database. So the NPU agent connects only
while the main Hermes is **not** connected, and its controller ends at 0 replicas.

`shared-db.sh` enforces that:

```bash
bash hermes/npu-agent/shared-db.sh check     # read-only: who is connected to kagent-db, schema versions
bash hermes/npu-agent/shared-db.sh connect   # use-shared-db.sh, then controller -> 0
bash hermes/npu-agent/shared-db.sh test      # controller -> 1, one chat through A2A, controller -> 0
bash hermes/npu-agent/shared-db.sh stop      # controller -> 0
```

`connect` and `test` refuse to start when `pg_stat_activity` shows a kagent login from any address
other than this laptop (the main Hermes), or when the Pi's kagent schema is at a different migration
than this kagent (a different version would migrate the shared schema). They check again right
before the controller starts, and they scale it back to 0 when they exit, on errors too. While `test` runs,
a watcher checks `pg_stat_activity` every 5 s and scales the controller to 0 the moment another kagent
connects (Postgres has no lock that would keep the main Hermes out, so the check keeps repeating).

Before the very first `connect`, take a dump on the Pi (ask the owner first: it writes a file there):
`docker exec kagent-db pg_dump -U kagent -d kagent | gzip > ~/kagent-db-before-backup-$(date +%F).sql.gz`

## What to expect from it (tested 2026-12-12)

- 20-60 s per answer (one tool call + the answer), prompts about 5-5.5k tokens of the 8,192 window.
- Routes well: "is the Pi ok" → pi_checkup, VPN → network_check, downloads → media_apps, general IT
  questions → no tool.
- Weak spots of the small model: disk questions (it calls a `df`/`disk` tool that doesn't exist; ask
  "is the Pi ok" instead), it sometimes reads the wrong row of a table (asked about Plex, answered
  about Jellyfin), and "help" doesn't always call hermes_help. Fine for a stand-in, not for real work.
- The harness adds its own sandbox tools (bash, write_file, edit_file, list_files, grep_file, ask_user;
  the main Hermes has them too, minus bash: see "No bash in the sandbox" in `hermes/README.md`). They run inside the gVisor sandbox, not on the Pi; kagent 1.0's
  Harness has no field to turn them off.

## What keeps the two hard rules

- **No double Telegram replies:** the Pi's bot only talks to `HERMES_URL` (the main Hermes). The NPU agent
  opens nothing to the LAN for the agent: no 8083/8084 relay, no firewall rule for them, A2A only on WSL's
  127.0.0.1. The one LAN opening is the model server (OVMS :8765), for the Pi only: the bot's daily
  check that the backup model still answers (`scripts/gsbot/backup_check.py`).
  Nothing here touches gsbot or `HERMES_URL`. Failover is a later change.
- **One writer to the Pi's DB:** the controller stays at 0 replicas except inside `shared-db.sh
  connect/test`, which check `pg_stat_activity` first and scale back to 0 on exit.
