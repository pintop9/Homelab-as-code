# CLAUDE.md

## What this repo is

A Raspberry Pi home media server kept as code:
- `docker-compose.yml`: the whole stack in one file, grouped network / media / misc. Gluetun (VPN)
  starts first; qBittorrent, Jackett and FlareSolverr use its network (`network_mode: service:gluetun`,
  `depends_on` healthy). Every service has a `healthcheck` and `no-new-privileges`, or a reason in
  `scripts/tests/test_compose_hardening.py`, and `cap_drop: *cap_drop` unless that test lists what it keeps.
  Plex/Jellyfin mount media `:ro`; only `socket-proxy-ro` (read-only, for monitoring) mounts the Docker socket; it has no network, and only `docker-stats` may mount its `docker-ro` volume (rules: `monitoring/docker-stats/haproxy.cfg`). No Watchtower: image updates come from `scripts/safe-update.sh`, weekly.
  Mirror it in the chart (`probe:`, `allowPrivilegeEscalation`, `capDrop`, `readOnly`). `qbittorrent/` only holds `vpn.env`, its template and the start-up script that qBittorrent, Sonarr, Radarr and Bazarr share (`10-pool-links.sh`, links per `POOL_LINKS`). App data lives in
  `/mnt/HDD/appdata/*`; media is on mergerfs pools under `/storage`.
- `scripts/`: rebuild (`pi-recovery-setup.sh`) and weekly maintenance scripts. `pi/scripts/` only
  holds `fix-plex-mergerfs.sh`.
  `scripts/safe-update.sh` updates containers one at a time with checks and rollback (state in
  `/opt/logs/safe-update/*.json`); the weekly script uses it by default (asks when run by hand, default yes; `SAFE_UPDATE=no` goes back to the old update).
  `scripts/backup-uplink/backup_uplink.py` (service pi-backup-uplink, root, from `scripts/install-backup-uplink.sh`) moves the
  Pi to a phone hotspot only after the home line fails (pings out of the Ethernet port) and pauses the heavy jobs meanwhile;
  it never touches Ethernet, and the hotspot profile never autoconnects. Its `state.json` names what it paused.
- Start-up: `scripts/install-fast-boot.sh` (root, `/steps` row `pi-fast-boot`) lets Docker start before the media drives and gives
  Plex and Jellyfin the CPU first (`scripts/boot/`, copied to `/usr/local/lib/pi-boot`; start times in `/var/log/pi-boot`).
- Roles: each machine runs one or more roles (`scripts/roles.sh`, chosen with `./install.sh`, stored as
  `PI_ROLES` + `COMPOSE_PROFILES` in the repo's `.env`). Every compose service has `profiles: [<role>]`.
- `monitoring/`: role `monitoring` (Grafana :3000, VictoriaMetrics, node-exporter, `docker-stats/exporter.py`
  behind a read-only Docker proxy). Dashboard JSON in `monitoring/grafana/dashboards/`: every `pi_*` metric it
  uses must be in the exporter's `METRICS` or `scripts/dora.py` (`scripts/tests/test_monitoring.py`). Not in the Helm chart.
  DORA metrics: `pi-deploy.sh` records each deploy with `scripts/dora.py` into the repo's git-ignored `.deploys/`,
  which node-exporter's textfile collector reads; recording never stops a deploy (always `|| true`).
  `ci-runners/exporter.py` feeds `dashboards/ci-runners.json` (GitHub runners and jobs, read-only, the bot's `/ghr`
  token from `scripts/gsbot/.env`, never printed); its `pi_ci_*` metrics are checked by `scripts/tests/test_ci_runners.py`.
  `offsite/exporter.py` (container offsite-exporter, :9103) reads the offsite box sync's `state.json` for `dashboards/offsite.json`;
  every `pi_offsite_*` the dashboard uses must be in its `METRICS` (`scripts/tests/test_monitoring.py`).
  `status/server.py` (container status-page, host network, 127.0.0.1:9105) is the public status page: figures only, through the fixed
  `QUERIES` list, nothing a visitor sends is read (its Refresh button only loads `/` again; the CSP allows its one script by hash); never add addresses, machine names, paths or library contents to it.
  `uplink/exporter.py` (container uplink-exporter, host network, 127.0.0.1:9104) probes the router, the internet, DNS, the tunnel and
  Jellyfin's public address for `dashboards/uplink.json`; its `classify()` decides the state, and `/status` gives the same as JSON.
- `helm/pi-stack/`: the same stack as a Helm chart. When you change a service in `docker-compose.yml`,
  change `helm/pi-stack/values.yaml` too: `python3 helm/pi-stack/ci/check-compose-sync.py` must pass (CI runs it).
- `hermes/`: the Hermes AI agent. Setup: `hermes/install.sh` (Linux), `hermes/wsl/install.ps1` (Windows, WSL 2),
  `hermes/terraform/` (cluster part as code).
- `scripts/gsbot/`: the Telegram bot (python-telegram-bot). `gsbot2.py` is the entry point.
  Its systemd unit comes from `install-service.sh` (`--unit-only`, `/steps` row `pi-bot-service`: just the unit, never restarts the bot).
  LocalIndex is searched by `localindex.py` itself, from the home line: never through Jackett (it's behind the VPN, which the site forbids), and its torrents
  only go to the offsite box, in `li-*` categories. Its seeding rules live in `localindex_rules.py` alone, which `offsite_sync.py` loads too.
  `localindex_api.py` answers the Jellyfin plugin about LocalIndex on 127.0.0.1:8767 (key in `localindex_api_state.json`), so the cookie and the site's rules stay in the bot: nothing else may contact the site.
- Health check-up: `scripts/health_sweep.py` (read-only: every container's state and grouped log errors,
  failed services, bot tracebacks, journal errors, pools, disks, the uplink's state and incidents; `--json` for tools). The bot
  runs it once a day and messages only what is new (`scripts/gsbot/checkup.py`). Known-harmless lines go
  in `scripts/health-sweep.ignore`, each with a reason. The `pi-doctor` skill (`.claude/skills/pi-doctor/`)
  runs it, fixes causes on a `doctor/*` branch, tests, then merges to `main`. Nothing reaches `main` untested.
- `livetv/`: free German channels for Jellyfin Live TV. `setup.py` copies `germany.m3u` into Jellyfin's config, adds it as an
  M3U tuner and adds the TV guide (the owner runs it again after the list changes; a deploy doesn't).
  A recording that breaks off (a dropped stream, a Jellyfin restart) is started again by the bot's `recguard.py`, into a second file;
  it tells that from one stopped by hand by Jellyfin's log lines, so check those when Jellyfin gets a new major version.
- `jellyfin/`: our look for Jellyfin's web client: `theme.css` (loads nothing from other sites), set as its Custom CSS by `apply-theme.py` (`--check`, `--undo`); run it again after `theme.css` changes, a deploy doesn't.
- `jellyfin/missing-titles/`: our Jellyfin plugin: search shows titles that aren't in the library, Play sends them to Radarr or Sonarr (a German show in the TV guide: to Jellyfin's own recordings; a German title that LocalIndex has: to the bot, which downloads it), and every page gets a trailer link. The DLL is in git
  and built from `src/` with `build.sh` (a PC, never the Pi; the test compares a hash), and only the owner installs it, with `install.py`; a deploy doesn't.
  It writes nothing to Jellyfin's database: keep it that way, so clean-up, watch sync and SmartLists never see a missing title. Try a change with `test/e2e.py`.
- `picc/`: Pi Command Center, a Textual terminal dashboard (`picc/install.sh`, then `picc`; `picc --demo` anywhere;
  on the PC: `picc/install.sh --pi user@host`, then every read runs over SSH via `remote.py`'s `SSHRunner`).
  Reads go through `source.py`'s Runner as shell strings; parsing lives in `parsers.py` (pure, tested).
  Actions (`actions.py`) always confirm first; anything that can take down DNS, SSH or Docker belongs in
  `IMPACT` / `DANGEROUS_STOP` there. Pi-hole's allowlist is read-only in picc: never widen
  `_WRITE_OK` in `picc/pihole.py` to allow-type domains or lists.
  Tests: `python3 -m unittest discover -s picc/tests -t .` (CI: `.github/workflows/picc-check.yml`).

- Skills live in the repo-root `.claude/skills/` only (`pi-doctor`, `run-gsbot`, `run-picc`, `add-subtitled-show`): a skill in a
  subfolder's `.claude/` is not listed in sessions started at the repo root.

## Times

Every time a person reads is Germany time: use the zone's name, `Etc/UTC`, never a fixed offset, so summer time follows by itself.
On the Pi that is its own clock (`time.localtime`, `date`); a container or pod runs on UTC unless it has `TZ=`, so name the zone there.
Stored times, API fields and anything compared or parsed stay UTC or epoch seconds. Docker's timestamps are UTC: convert them before
showing one. `live-snapshot.py` (the public demo) stays UTC on purpose: its public copy must not name the home time zone.

## Secrets and local files (never commit)

These exist only on the Pi and are git-ignored. Never add them back to git,
and never print their contents:
- `scripts/gsbot/.env` (template: `scripts/gsbot/.env.example`)
- `config/kometa/config.yml`
- `qbittorrent/vpn.env` (VPN private key / password; template `qbittorrent/vpn.env.example`)
- `cloudflared/tunnel.env` (Cloudflare Tunnel token for Jellyfin from anywhere; template `cloudflared/tunnel.env.example`)
- `watchsync/watchsync.env` (Plex token + Jellyfin API key, or a token of the synced user after `watchsync/setup.sh --user-token`; written by `watchsync/setup.sh`, template `watchsync/watchsync.env.example`)
- `scripts/offsite/offsite.env` (offsite box qBittorrent password + SSH details; template `offsite.env.example`)
- bot state: `scripts/gsbot/*.json` (subscribers, alerts, snapshots, `claude_sessions.json`, `codex_sessions.json`, `ai_usage.json`, `alert_history.json`)
- Plex/Kometa cache under `config/`

New setting → add it to `.env.example` with an empty value, never a real one.
Every PR's commits are scanned for secrets (Pi check `secrets`, `scripts/ci/secret-scan.sh`, rules in `.gitleaks.toml`);
a fake token a test needs goes in that file's allowlist.

## Adding a gsbot feature

- One feature = one module in `scripts/gsbot/` with a `register(app)` function that adds
  its `CommandHandler`s and a `CallbackQueryHandler` with its own prefix (e.g. `^wx:`).
  Pick a prefix no other module uses (`grep -n 'pattern=r"\^' scripts/gsbot/*.py`).
- Load it in `main()` in `gsbot2.py` next to the other `register(app)` calls, before the
  generic `on_button` handler, and add a line to `HELP_TEXT`, inside the folded quote of its menu section.
- Add the command to `SECTIONS` in `scripts/gsbot/menu.py` (one line), so it gets a button and an entry in Telegram's "/" list.
- Read settings from env vars with safe defaults; owner-only actions check
  `TELEGRAM_ALLOWED_USER_ID`.
- Before finishing: `cd scripts/gsbot && python -m py_compile *.py` must pass.
  A syntax error kills the bot, and with it Telegram access.
- Try the feature in a chat before finishing: `python3 tgsim.py /yourcommand "tap:Button" "expect:text"`
  runs the real bot against a fake Telegram (no token, nothing sent) and fails on replies Telegram would
  refuse. Demo mode is on unless `--real`; a feature with screens should get demo data in `demo.py` too.
- Commit the change in git (small commits, clear message). Uncommitted edits block
  `/fix` → Update.
- Do NOT restart the bot yourself (`systemctl restart gsbot` etc.). When running via
  `/claude`, that kills your own session. Tell the owner to use `/fix` → Restart.
- Document the new command in `scripts/gsbot/README.md`.
- Need AI inside a feature (summarize, pick, rename)? Use `text, source = await local_ai.ask(prompt)`:
  free on the LAN PC (Ollama), falls back to Claude when it's off. Don't call an API directly.

## Updating the Pi safely

Merges to `main` deploy automatically: a GitHub webhook runs `scripts/pi-deploy.sh` on the Pi within seconds, with a 5-minute check as backup
(`scripts/install-auto-update.sh`, README → "Auto-update the Pi on merge"). After the update `scripts/deploy_health.py` checks
that what ran before still runs (a changed status page or exporter file restarts that container first); if not, it rolls back one commit and tells the owner (`PI_DEPLOY_HEALTH=on|report|off`).
A rollback opens one GitHub issue (`scripts/rollback_issue.py`, cleaned of secrets, addresses and paths), closed once that commit or a
newer one passes the health check (`PI_DEPLOY_ISSUE=on|off`), and can start a cloud Claude once (`docs/ROLLBACK_CLAUDE_PROMPT.md`); the gate never merges a `claude/rollback-*` branch. Health checks that only hit Docker's timeout while the Pi is overloaded don't roll back: the deploy's message names what couldn't be checked. One deploy runs at a time (a lock on the repo folder; a second one waits), each `docker compose up`
gets 20 minutes and a whole deploy 45, then it's stopped and counts as failed. Then `scripts/pihole_check.py` checks Pi-hole still
answers, blocks an ad domain and has every list in `config/pihole/adlists.txt` loaded (`PI_DEPLOY_PIHOLE_CHECK=on|report|off`), and times a cached and a new lookup against the last 10 deploys (a slowdown
only alerts, `PI_DEPLOY_PIHOLE_SPEED=on|off`). Each deploy also adds any domain in `config/pihole/allowlist.txt`
missing from Pi-hole's allowlist (`scripts/pihole-allowlist.sh`; only adds, never removes). Keep changes deployable: bot code must compile,
compose files must be valid, and never commit secrets. The PC's own copies of the repo (Omarchy, WSL) fast-forward to `main` every 5 minutes
(`pc/auto-update.sh`, timer from `pc/install-auto-update.sh`), and so do Windows copies (`pc/auto-update.ps1`, task from
`pc/install-auto-update.ps1`; keep both scripts' rules the same); steps that need sudo are listed for the owner, never run. Pi-hole goes live only after `scripts/ci/pihole-test.sh` passes
(keep its image pinned, `FTLCONF_*` values must read back exactly); a manual `docker compose up -d` skips that gate. For a manual update:

Before `git pull` or `/fix` → Update on the Pi: stop the bot, back up the repo folder
(`tar czf ~/homelab-as-code-backup-$(date +%F).tgz --exclude=.git -C <parent> <repo>`),
pull, then restore missing local files with `tar xzf <backup> --skip-old-files -C <parent>`.
Files that git stops tracking are deleted on pull, so always back up first.

## Pull requests and Codex reviews

- Before opening or updating a PR that touches a container (`docker-compose.yml`, a file a service mounts, an
  image tag), run `scripts/ci/sandbox-test.sh` on a throwaway machine (Claude's cloud computer): it starts what the
  branch touches as the Pi's arm64 images, under emulation. Put its result in the PR's "Tested" line, and say
  what it can't cover (VPN, tunnel, real drives and accounts). Never run it on the Pi; it refuses to.

Codex reviews are scarce: the plan's limit can run out in a few hours. The `ai-review` gate
(`.github/scripts/ai-review-gate.sh`) waits for Codex only on a risky PR, and its PR comments say
"Codex: needed here" or "Codex: not needed here". So:
- Ask Codex (`@codex review` comment) only on a risky PR: protected paths, `hermes/ssh-mcp/`,
  `hermes/ci/`, `scripts/ci/`, `install*.sh`/`install*.ps1`, `scripts/github_webhook.py`, over 600
  changed lines, or secrets-handling lines. Never on Dependabot, docs-only or other plain PRs.
- Fix every Codex finding in one push. The gate then comments `@codex review` itself once that commit's
  other checks are green (or at once on a PR that needs the owner); ask by hand only if it didn't.
  Two asks per PR at most; after that, or when
  Codex is at its usage limit, the gate has Codex review on the Pi, and Claude Code on the Pi when that
  can't run either; if that finds issues or can't run, review the last changes yourself and leave the merge to the owner.
  The same review on the Pi stands in when Codex just stays quiet (no review started, no limit notice) by the
  end of the gate's checks wait (`CODEX_SILENT_MINUTES`, default 15).
  After `main` is merged into a PR with its own changes untouched, the older commit's Codex or Pi review counts
  for the new one (`.github/scripts/pr-diff-id.sh`, `REVIEW_REUSE=off` stops it): don't ask Codex again for that.
- Never write `@codex` in a PR's title or description: Codex answers it with a setup message.
- `scripts/ci_switch.py` (timer on the Pi) flips repo variables `CODEX_GITHUB` (off while Codex is at its limit:
  the gate goes straight to the Pi review) and `HOSTED_CI` (off while GitHub refuses jobs for billing: the
  GitHub-runner workflows run on the PC) and `PAD_CI` (on while NpuLaptop's `pad-ci` runner is online: pi-checks'
  `scripts` job runs there) and `PC_CI` (on while one of the PC's `pc-ci` runners is online: with NpuLaptop off,
  `scripts`, `secrets` and `lists` run there, else on the Pi; off: a PR's `helm`, `terraform` and `compile` run on
  the Pi, whose runner hook allows checks.yml and bot-check.yml). `python3 scripts/ci_switch.py --status` shows all four.
- Repo variable `MAINTENANCE` (set by hand or with `/features` → 🛠 Away, e.g. `pc,hermes`) pauses what's away: `pc` skips jobs on the PC's
  runners (Dependabot's PRs keep waiting for the PC), `pad` keeps the scripts check off NpuLaptop, `hermes`
  skips hermes-health. A new job on `pc-ci` needs the same `!contains(vars.MAINTENANCE, 'pc')` (test_ci_switch checks).

The scripts check runs every test (pytest) on each full run. Don't add test selection such as pytest-testmon:
about half the tests run shell or Python scripts in a separate process, which it can't see, so a broken script
would skip the tests that catch it.
