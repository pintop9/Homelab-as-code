# 🤖 Local fix-it agent: plan

Goal: an AI agent that looks into problems on the Pi, finds the cause, and fixes them,
running on the **local model on the gaming PC (Ollama)**, so it costs nothing.

Status: **plan only.** Nothing is built yet. Your decisions are in section 8.

---

## 1. Ground rules (why it's built this way)

| Fact | So the agent… |
|---|---|
| The model is small (8B on an 8 GB GPU): fine at reading logs and choosing between options, unreliable at free-form shell work | **never gets a raw shell.** It gets a fixed set of tools with clear names (`container_logs`, `remount`…) and **playbooks** for known problems. |
| The gaming PC is a laptop on Wi-Fi, often off, and Wake-on-LAN won't work over Wi-Fi | **lives in gsbot on the Pi** (always on) and uses the gaming PC only as its "brain". When the laptop is off, it says so, and the existing buttons and checks keep working. |
| A wrong fix on a media server can lose data | Tools come in **3 risk levels**. Reading is free, safe fixes run by themselves with limits (section 5), and risky things are never done by the agent itself. |
| gsbot already *detects* problems (`/diag`, `/vpn` guard, download monitor) | The agent starts **from those alerts** with the facts already collected, instead of searching blindly. |

---

## 2. How it fits together

```
 🔔 alert (/diag, /vpn guard, download monitor)      or   💬 /agent <describe the problem>
      │  facts already collected: cause guess, evidence, logs
      ▼
 🍓 gsbot on the Pi: agent loop (max ~8 steps)
      │                    ▲
      │ "which tool next?" │ tool results (trimmed, secrets removed)
      ▼                    │
 💻 GamingPC: Ollama (qwen3:8b, tool calling)       ← free; if off: "brain offline"
      │
      ▼
 🧰 Safe tools on the Pi (pi-agent tools)
      ├─ Level 0, read-only ......... runs right away
      ├─ Level 1, safe fixes ........ ⚡ runs by itself (max 3 per problem per hour), tells you after
      └─ Level 2, risky ............. never run: written up as a proposal (→ /claude or a PR)
      │
      ▼
 ✔ verify: re-run the check that raised the alert → "✅ fixed" or try the next idea
      │  after 2 failed fixes:
      ▼
 🟠 offer "Ask Claude" (paid, stronger), never automatic
```

**SSH:** the safe tools are also made available **over SSH** to a dedicated `aiagent` user
on the Pi. Its SSH key is locked to a "forced command" that runs only the tool wrapper, never a
shell. So when you chat with a local model on the gaming PC (Open WebUI, or an agent app like
Goose that speaks MCP), it can use exactly the same tools with the same limits. The tools
are written once, as a small **MCP server**, and both gsbot and the laptop use them.

---

## 3. The tools

### Level 0: read-only (no approval)
- system: uptime, memory, CPU temperature, under-voltage (`vcgencmd get_throttled`), disk usage
- `docker ps`, `docker inspect <name>`, `container_logs <name> [lines]` (secrets removed)
- mounts: `findmnt`, the fstab entries, which drives the Pi sees (`lsblk`)
- kernel log lines about disks / USB / memory (`dmesg`, filtered)
- `journalctl -u <unit>` for an allowlist of services
- reading files from an allowlist (compose files, Kometa `libraries.yml`, `fstab`), **never** `.env`, `vpn.env`, `config.yml`
- qBittorrent downloads (API), `/vpn` status, the `/diag` report, `/plexcheck` result

### Level 1: safe fixes (run by themselves, day and night; you're told afterwards)
- restart / start a container
- mount or remount a drive or mergerfs pool listed in fstab
- VPN reconnect / change location
- qBittorrent: reannounce, pause/resume, remove a dead torrent (**always asks** before deleting files)
- free disk space: Docker image prune, trim container logs, clear a known temp/cache folder
- Plex library scan
- re-apply Kometa config

### Level 2: risky (never run by the agent)
- editing compose/config files, fstab, packages, `fsck`, deleting media, **rebooting (never, your decision)**

For these it writes **what to do and why**. You can hand that to `/claude`, or I turn it into a PR.

**Every action is logged** (`agent_log.jsonl`: time, tool, arguments, result, who approved).
Fixes run through the same `sudo` rules as the deploy, limited to exact commands.

---

## 4. Playbooks (known problems it's good at)

Each playbook: what to check → likely causes in order → the fix → how to verify.

| # | Problem | First fix it tries |
|---|---|---|
| 1 | mergerfs pool crashed ("Transport endpoint is not connected") | remount the pool → restart the containers using it |
| 2 | USB drive gone | read the kernel log for under-voltage/disconnects → explain (it can't plug cables in) → remount when it's back |
| 3 | Container stopped / crash-looping | logs + exit code → restart; if out of memory, propose raising `mem_limit` (level 2 → PR) |
| 4 | Plex doesn't see new files | `/plexcheck` → restart Plex onto the current pool → scan |
| 5 | Disk almost full | find the biggest folders → prune images and logs → list candidates for you to delete |
| 6 | VPN down / leak alert | VPN logs → reconnect → another location |
| 7 | Downloads stuck | reannounce → check the VPN → suggest another release (with `/dl`) |
| 8 | Permission errors in logs | find the folder and owner → propose the `chown` (level 2) |
| 9 | Jackett indexer failing | test the indexer → FlareSolverr status → VPN location |
| 10 | Pi hot / slow | temperature, top processes, which container → restart it or limit it |

The agent can also handle problems without a playbook, but read-only until it suggests a level-1 fix.

---

## 5. How you use it

- **On any alert:** a new **🤖 Fix it (free)** button, next to 🔵 Explain and 🟠 Ask Claude.
- **`/agent <problem>`**, e.g. `/agent Plex is slow tonight` or `/agent why didn't the new episode download`.
- **While it works:** one live message (like `/claude`): what it's checking, what it found, and the
  🔐 Allow/Deny buttons for anything that still needs you (deleting files, a 4th try).
- **At the end:** the cause, what it changed, whether the check now passes, and what to do if it didn't.
- **Autonomy (your choice: `auto`).** Level-1 fixes run by themselves, **day and night**, and you get
  one message afterwards: what broke, what it did, whether the check passes now. You can still call it
  any time with `/agent` or 🤖 Fix it. Safety brakes:
  - at most **3 automatic fixes per problem per hour**; after that it stops and asks you
  - if a fix doesn't make the check pass, it doesn't try the same fix again; it asks
  - deleting files, and everything in level 2, always needs you
  - `/agent pause` turns automatic fixes off (e.g. while you're working on the Pi yourself); `/agent resume` turns them back on
  - at night (00:00–08:00) the messages are silent notifications, plus a short morning summary
- **When the gaming PC is off** (default): known problems are still fixed automatically, because the
  playbooks (section 4) are fixed rules that need no AI. Unknown problems get the facts and the
  buttons, and 🟠 Ask Claude is offered (paid, only when you tap).

---

## 6. Making a small model reliable

- **Facts first.** The alert's evidence goes in up front, so the model picks from options instead of searching.
- **Fixed output format** (JSON schema, as `🧠 AI pick` already does): `{"next_tool", "args", "why"}` or `{"done", "cause", "fix"}`.
  Unknown tools and invalid arguments are rejected and it's told why.
- **Short context:** tool output is trimmed and old steps are summarized, to stay within ~8k tokens.
- **Memory of past fixes:** "last time `/storage/shows` crashed, a remount fixed it" goes into the prompt for the same incident.
- **Test set:** recorded incidents (the `/diag` simulations already exist) are run against the model after any
  change, scoring whether it picks the right fix in ≤ 8 steps. `auto-safe` is only allowed for playbooks that pass.
- **Model:** start with `qwen3:8b`, which handles tool calling well at this size. Compare `llama3.1:8b` on the same tests.

---

## 7. ✅ Phases

### Phase 1: safe tools (me)
- [ ] `scripts/gsbot/agent_tools.py`: the tool list with levels, argument checks, secret removal, audit log.
- [ ] sudoers lines for the level-1 commands only (mount/umount of fstab entries, `docker`), in the README.
- [ ] Tests for every tool, and for blocked paths/arguments.

### Phase 2: the agent loop (me)
- [ ] Tool calling in `local_ai.py` (Ollama `tools`), with the JSON-schema fallback.
- [ ] `scripts/gsbot/agent.py`: `/agent`, the 🤖 Fix it button on `/diag`/`/vpn`/download alerts, live progress, approvals, verification.
- [ ] "Brain offline" handling when the gaming PC is off (no paid call unless you tap 🟠).

### Phase 3: playbooks + tests (me)
- [ ] The 10 playbooks from section 4.
- [ ] An offline test set from recorded incidents, with a score per playbook.

### Phase 4: the same tools from the gaming PC over SSH (you + me, wanted)
- [ ] An `aiagent` user on the Pi, with an SSH key locked to the tool wrapper (forced command, no shell, no port forwarding).
- [ ] The tools as an MCP server over that SSH connection, plus setup notes for Open WebUI or Goose on the laptop.

### Phase 5: automatic mode (decided: on, day and night)
- [ ] The playbooks run their level-1 fix by themselves when an alert fires, with the brakes from section 5.
- [ ] Turned on per playbook as it passes the tests from phase 3, so nothing untested runs alone.

---

## 8. Decisions

| # | Question | Your answer |
|---|---|---|
| 1 | Autonomy | **auto**: fixes by itself, and can also be called (`/agent`, 🤖 Fix it) |
| 2 | Night (00:00–08:00) | **yes**, the same safe fixes, with silent messages and a morning summary |
| 3 | Reboot | **never** |
| 4 | GamingPC off | **default**: playbooks still fix known problems (no AI needed); 🟠 Claude only when you tap |
| 5 | Open WebUI on the laptop (phase 4) | **yes** |

Build order: phases 1 → 3 first (tools, loop, playbooks with tests), then phase 5 turns automatic mode on
per playbook, then phase 4.
