---
name: pi-doctor
description: Full check-up of the Pi media server. Review every container log, every service and the bot for errors, find each root cause, fix it, test the fix on a doctor/* branch, then deploy to main and report. Use when the owner asks to "check everything", "fix all errors", "doctor", "health check" or "go over the logs".
---

# pi-doctor: find every error on the Pi, fix it, test it, deploy it

You are on the Raspberry Pi (repo `/home/pi/Drive`). The owner reads your report on his phone in
Telegram: short plain text, no tables, no secrets. Follow these steps in order. Don't skip the
testing step: **nothing reaches `main` untested.**

## 1. Start clean
- `git fetch -q origin && git status -sb`. On `main`, up to date, no uncommitted edits.
  If there are uncommitted edits you didn't make, stop and ask the owner what they are.
- Before touching anything, check if someone is watching (`/stream` data: Plex `/status/sessions`,
  Jellyfin `/Sessions`). If so, don't restart Plex, Jellyfin, gluetun or Pi-hole until they stop.

## 2. Sweep
- `python3 -I scripts/health_sweep.py --hours 24`. Every container's state + error lines grouped
  by pattern, failed services, the bot's tracebacks, system journal errors, pools, disk space.
- Then `--hours 1`: tells you which problems are still happening vs. already over.
- Also look at what the sweep can't: `docker ps -a` (anything stopped?), `/top`-style CPU/RAM
  (`python3 -c "import sys; sys.path.insert(0,'scripts/gsbot'); import top_view; print(top_view.render())"`),
  Sonarr/Radarr/Bazarr `/api/v3/health` (API keys from their `config.xml`, never print them).

## 3. Diagnose each finding (one at a time)
For each PROBLEM, then each WARNING:
1. Read more context: `docker logs --since 24h <c> | grep -n -B5 -A15 '<message>'`, `journalctl -u <unit>`.
2. Find the root cause, with the evidence line. Not "restart and hope".
3. Put it in one bucket:
   - **Already over**: only in the 24 h window, not in the last hour, and the cause is gone. Note it, move on.
   - **Harmless**: you can say exactly why it's noise (a client hung up, hardware noise). Add it to
     `scripts/health-sweep.ignore` with a comment saying why. Unsure = not harmless.
   - **Runtime fix**: an app setting changed through its API/UI (Jellyfin/Sonarr/Radarr/qBittorrent),
     not a repo file. Back up the setting first (`~/<app>-<what>-<date>.json`), change it, verify.
   - **Repo fix**: code, compose, scripts, Hermes. Goes through step 4.
   - **Needs the owner**: anything in "Never without asking" below.

## 4. Fix repo problems on a branch, test, then deploy
- `git checkout -b doctor/$(date +%F)-<short-topic>` (one branch per sweep is fine; small commits per fix).
- Make the smallest fix for the root cause. Follow CLAUDE.md (gsbot module rules, never commit secrets,
  compose and `helm/pi-stack/values.yaml` change together).
- **Test what you touched. All must pass:**
  - gsbot: `cd scripts/gsbot && python3 -m py_compile *.py`, and `python3 tgsim.py /<command> "tap:…" "expect:…"`
    for every command/screen you changed (demo mode; add demo data in `demo.py` for new screens).
  - compose: `docker compose config -q`, `python3 helm/pi-stack/ci/check-compose-sync.py`,
    `python3 scripts/ci/affected.py origin/main` (lists services the change touches). Pi-hole:
    `scripts/ci/pihole-test.sh`.
  - shell / Python scripts: `bash -n <file>`, `python3 -m unittest discover -s scripts/tests`.
  - Hermes: `python3 hermes/ci/check-templates.py`, `python3 -m py_compile hermes/ssh-mcp/server.py`.
  - picc: `python3 -m unittest discover -s picc/tests -t .`
  - Then prove the fix: re-run the failing thing (the command, the request, `health_sweep.py --hours 1`)
    and show the error is gone. If you can't reproduce it live, say what you tested instead.
- `git push -u origin <branch>` so GitHub CI runs on it too.
- Deploy: `git checkout main && git pull --ff-only && git merge --no-ff <branch>`, re-run the quick
  checks (py_compile, compose config) on `main`, then `git push origin main`. The Pi's auto-deploy
  applies it; a bot change restarts the bot and ends a `/claude` session, so **push `main` last**,
  after your report is ready.
- If a test fails and you can't fix it: don't merge. Leave the branch pushed and tell the owner why.

## 5. Report (to the owner, short)
- Line 1: verdict (all clear / fixed N things / N need you).
- Fixed: one line each: what was wrong → cause → fix → how you tested it.
- Harmless/already over: one line total, or a few words each.
- Needs the owner: what and why, then end with the question on its own line naming each action and
  target (e.g. "Should I delete the 9 damaged Yellowstone files and have Sonarr re-download them?").
- Branch + commit that went to `main`.

## Never without asking the owner first
- Deleting media, downloads or user data; anything that can't be undone.
- Rebooting the Pi; restarting the bot yourself (`systemctl restart gsbot`); stopping gluetun, Pi-hole
  or cloudflared (house DNS, VPN and remote access depend on them).
- Changing secrets or `.env` / `vpn.env` / `tunnel.env` values, sudo commands, `/etc` files.
- Force-pushing, rewriting git history, deleting branches that aren't yours.
- Turning features off to make an error disappear (fix the cause instead).
Restarting a single non-critical container (Sonarr, Radarr, Bazarr, Jackett, Kometa, Jellyfin when
nobody watches) to apply a fix is fine; say so in the report.
