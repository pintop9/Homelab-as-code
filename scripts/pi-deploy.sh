#!/usr/bin/env bash
# ==============================================================================
#  pi-deploy.sh — update the Pi's checkout to origin/main and apply what changed
#
#  Run by pi-github-webhook on the Pi when main changes: on a signed GitHub push, and by
#  its fallback check every 5 minutes when the Pi is behind
#  (install: sudo bash scripts/install-auto-update.sh), or by hand:
#  bash scripts/pi-deploy.sh. Does nothing when main hasn't changed.
#
#  1. refuses if the checkout has local edits to tracked files (nothing is lost)
#  2. fast-forwards to origin/main (never merges, never force-resets); if that changed this
#     script, the new copy carries on, so a step a merge adds runs on that same deploy
#  3. if bot code changed: compiles it first; a syntax error rolls back
#  4. docker compose up -d for whichever compose files changed; Pi-hole separately: its new
#     definition is tested on spare ports first (scripts/ci/pihole-test.sh), a failure keeps the
#     live one, and no DNS after the swap brings the old one back
#     and adds any Pi-hole blocklist in config/pihole/adlists.txt that's missing (checked every run)
#     and any domain in config/pihole/allowlist.txt missing from Pi-hole's allowlist (same)
#     and, when scripts/ci/ changed, starts the CI runner's refresh (it waits for a running test)
#     and restarts the status page or an exporter whose Python file in monitoring/ changed
#  5. re-applies Kometa's libraries.yml if it changed
#  6. restarts the bot if its files changed (docs alone don't count; not if you already restarted it on this commit)
#  6a. same for the WhatsApp bot (whatsapp-bot/): npm install if its package files changed,
#     node --check, restart; a failure leaves the old bot running and is reported
#  6b. health check (scripts/deploy_health.py): what ran before must still run; if not, goes back to
#     the commit before, starts it again, and skips the bad commit until main moves on (PI_DEPLOY_HEALTH).
#     Health checks that only timed out while the Pi was overloaded are no reason to go back: you're
#     told which containers couldn't be checked
#  6c. Pi-hole check (scripts/pihole_check.py): it answers, blocks an ad domain and holds every list in
#     config/pihole/adlists.txt. What worked before and broke on an update that touched the containers
#     rolls back like 6b; anything else gets a Telegram alert (PI_DEPLOY_PIHOLE_CHECK)
#  6d. Pi-hole lookup speed (pihole_check.py speed): times a cached and a new lookup against the last
#     10 deploys; a slowdown gets a Telegram alert, never a rollback (PI_DEPLOY_PIHOLE_SPEED)
#  7. tells you on Telegram what happened
#
#  One deploy at a time: a second one waits for the first (15 min at most, then exit 4), then runs
#  from the top.
#
#  Env: PI_REPO_DIR (default: the repo this script lives in), GSBOT_SERVICE (gsbot),
#       BOT_PYTHON (default: scripts/gsbot/venv/bin/python, else python3)
# ==============================================================================
set -euo pipefail

DIR="${PI_REPO_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
# the machine's own docker-compose.override.yml (git-ignored, e.g. the media PC's Quick Sync
# devices from media/docker-compose.quicksync.yml) is part of every compose call, as with a plain
# `docker compose up -d`; without it an update would recreate Plex/Jellyfin without the GPU
COMPOSE=(docker compose -f "$DIR/docker-compose.yml")
[[ -f "$DIR/docker-compose.override.yml" ]] && COMPOSE+=(-f "$DIR/docker-compose.override.yml")
SERVICE="${GSBOT_SERVICE:-gsbot}"
BOT="$DIR/scripts/gsbot"
PY="${BOT_PYTHON:-$BOT/venv/bin/python}"
[[ -x "$PY" ]] || PY=python3
SUDO=""; [[ $EUID -ne 0 ]] && SUDO="sudo -n"

cd "$DIR"
log() { echo "▸ $*"; }
lan_ip() {
  local a; a=$(ip -4 route get 1.1.1.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -1)
  [[ -n "$a" ]] || a=$(hostname -I 2>/dev/null | awk '{print $1}')
  echo "$a"
}

notify() {   # Telegram message to the owner, using the bot's own .env
  [[ -f "$BOT/.env" ]] || return 0
  local token chat
  token=$(grep -E '^TELEGRAM_BOT_TOKEN=' "$BOT/.env" | head -1 | cut -d= -f2- | tr -d '"'"'"' \r')
  chat=$(grep -E '^TELEGRAM_ALLOWED_USER_ID=' "$BOT/.env" | head -1 | cut -d= -f2- | tr -d '"'"'"' \r')
  [[ -n "$token" && -n "$chat" ]] || return 0
  curl -s -m 15 "https://api.telegram.org/bot${token}/sendMessage" \
    --data-urlencode "chat_id=${chat}" --data-urlencode "text=$1" >/dev/null || true
}

# The same failure is sent to Telegram once (and again after 6 h), not every 5 minutes.
STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}"; mkdir -p "$STATE_DIR" 2>/dev/null || true
LAST_ERR="$STATE_DIR/pi-deploy-last-error"
fail() {
  log "✘ $1"
  local sig; sig=$(printf '%s' "$1" | md5sum | cut -c1-16)
  if [[ ! -f "$LAST_ERR" || "$(cut -d' ' -f1 "$LAST_ERR" 2>/dev/null)" != "$sig" \
        || $(( $(date +%s) - $(cut -d' ' -f2 "$LAST_ERR" 2>/dev/null || echo 0) )) -gt 21600 ]]; then
    notify "🚀❌ Pi auto-update failed: $1"
    echo "$sig $(date +%s)" > "$LAST_ERR" 2>/dev/null || true
  fi
  exit "${FAIL_EXIT:-1}"
}
# One deploy at a time (by hand, the bot, the webhook): a lock on the repo folder itself, held through
# fd 9 until this script and everything it started are done. A re-exec keeps fd 9, and with it the lock;
# locking it again then changes nothing.
LOCK_SECONDS="${PI_DEPLOY_LOCK_SECONDS:-900}"
[[ "$LOCK_SECONDS" =~ ^[0-9]+$ ]] || LOCK_SECONDS=900
if ! command -v flock >/dev/null; then
  log "flock isn't installed: running without the lock against a second deploy"
else
  [[ "/proc/$$/fd/9" -ef "$DIR" ]] || exec 9<"$DIR"
  if ! flock -n 9; then
    log "another deploy is running: waiting for it (up to ${LOCK_SECONDS}s)"
    if ! flock -w "$LOCK_SECONDS" 9; then
      FAIL_EXIT=4   # nothing changed: the receiver tries again at its next check
      fail "another deploy is still running after ${LOCK_SECONDS}s of waiting, so this one didn't start."
    fi
    # that deploy may have pulled a new copy of this script: start over with what's there now
    unset PI_DEPLOY_REEXEC PI_DEPLOY_OLD
    exec bash "$DIR/scripts/pi-deploy.sh" "$@"
  fi
fi
# A `docker compose up` has a time limit, so a stalled image download ends as a failed update (health
# check, rollback) and not as a deploy that never ends.
UP_SECONDS="${PI_DEPLOY_UP_SECONDS:-1200}"
[[ "$UP_SECONDS" =~ ^[0-9]+$ && "$UP_SECONDS" -gt 0 ]] || UP_SECONDS=1200
limited() {   # limited <command>...: its own exit code, 124 or 137 when it was cut off
  local rc=0
  timeout -k 30 "$UP_SECONDS" "$@" || rc=$?
  if ((rc == 124 || rc == 137)); then echo "docker compose took longer than ${UP_SECONDS}s and was stopped" >&2; fi
  return "$rc"
}
# Full output of a failed `docker compose up`: Telegram only gets its tail, so keep all of it
# on the Pi (and in the journal) to find out later what went wrong.
COMPOSE_ERR="$STATE_DIR/pi-deploy-compose-error.log"
save_compose_error() {   # save_compose_error <what> <output>
  { echo "$(date '+%F %T') $1"; printf '%s\n' "$2"; } > "$COMPOSE_ERR" 2>/dev/null || true
  printf '%s\n' "$2" | tail -n 40 | sed 's/^/    compose: /'
}
recovered() {   # a later run worked: say so once
  if [[ -f "$LAST_ERR" ]]; then rm -f "$LAST_ERR"; notify "✅ Pi auto-update works again."; fi
}
# DORA metrics (scripts/dora.py): each deploy's result, for Grafana. A copy, so a rollback to a
# commit without the script still records itself. Never stops a deploy.
DORA_PY="$STATE_DIR/dora.py"
# made here before any `docker compose up`, which would otherwise create it owned by root
mkdir -p "$DIR/.deploys" 2>/dev/null || true
# Docker makes a missing bind folder as root (an older deploy, or compose run by hand): take it back,
# or dora.py could never write there and `|| true` would hide that for good
[[ -w "$DIR/.deploys" ]] || $SUDO chown "$(id -u):$(id -g)" "$DIR/.deploys" 2>/dev/null || true
[[ -f "$DIR/scripts/dora.py" ]] && { cp -f "$DIR/scripts/dora.py" "$DORA_PY" 2>/dev/null || true; }
# Kept in .deploys/ in the repo (git-ignored), where node-exporter reads it.
dora() { [[ -f "$DORA_PY" ]] && DORA_DIR="$DIR/.deploys" timeout 60 python3 "$DORA_PY" "$@" --repo "$DIR" >/dev/null 2>&1 || true; }
dora_metrics() { [[ -f "$DORA_PY" ]] && DORA_DIR="$DIR/.deploys" timeout 60 python3 "$DORA_PY" metrics >/dev/null 2>&1 || true; }

# Plex mounts /mnt/Giant at /media/Giant inside its read-only /storage bind, where Docker can't
# make the folder itself: make it on the pool, or in a plain /storage folder (a machine without
# mergerfs). Never makes /storage itself: no /storage means no media here.
if [[ -d /storage && ! -d /storage/Giant ]]; then
  mkdir -p /storage/Giant 2>/dev/null || $SUDO mkdir -p /storage/Giant 2>/dev/null || true
fi
# Jellyfin's Live TV recordings folder (docker-compose.yml: /mnt/Giant/Recordings as /recordings).
# Made here as the deploy's own user, and only when /mnt/Giant is a mounted drive (another device than
# /): Docker would make a missing folder as root, and on the SD card when the drive isn't there.
if [[ ! -d /mnt/Giant/Recordings ]] \
   && [[ -n "$(stat -c %d /mnt/Giant/. 2>/dev/null)" && "$(stat -c %d /mnt/Giant/. 2>/dev/null)" != "$(stat -c %d /)" ]]; then
  mkdir -p /mnt/Giant/Recordings 2>/dev/null || true
fi

# 0) roles (scripts/roles.sh, ./install.sh). A machine set up before roles existed has no
#    PI_ROLES in .env, and compose would then start nothing there. Record once
#    the roles of what actually runs here, so nothing changes for it.
# shellcheck source=roles.sh
source "$DIR/scripts/roles.sh" 2>/dev/null || true
ROOT_ENV="$DIR/.env"
# PI_DEPLOY_ROLES_BOOT: the old copy of this script did this before pulling a new roles.sh (step 2),
# so the new copy does it again with the new definitions (and doesn't send the message twice)
ROLES_BOOT=""
if declare -f env_get >/dev/null \
   && [[ -z "$(env_get "$ROOT_ENV" PI_ROLES)" || -n "${PI_DEPLOY_ROLES_BOOT:-}" ]] \
   && grep -q 'profiles: \["media"\]' "$DIR/docker-compose.yml" 2>/dev/null; then
  ROLES_BOOT=1
  found="agent"                                   # this script runs here = the auto-update is installed
  running() { [[ "$(docker inspect -f '{{.State.Status}}' "$1" 2>/dev/null)" =~ ^(running|restarting)$ ]]; }
  { running plex || running jellyfin || running kometa; } && found+=",media-server"
  { running qbittorrent || running sonarr || running radarr || running jackett; } && found+=",downloader"
  running gluetun && found+=",vpn"
  running pihole && found+=",dns"
  # kagent-db's profile was already "hermes" before roles: keep it if it runs or was turned on
  { running kagent-db || [[ ",$(env_get "$ROOT_ENV" COMPOSE_PROFILES)," == *",hermes,"* ]]; } && found+=",ai-memory"
  running grafana && found+=",monitoring"
  found=$(resolve_roles "$found")
  remote=no
  { running cloudflared || [[ ",$(env_get "$ROOT_ENV" COMPOSE_PROFILES)," == *",remote,"* ]]; } && remote=yes
  env_set "$ROOT_ENV" PI_ROLES "$found"
  env_set "$ROOT_ENV" COMPOSE_PROFILES \
    "$(keep_addons "$(roles_to_profiles "$found" "$remote")" "$(env_get "$ROOT_ENV" COMPOSE_PROFILES)" "$found")"
  log "roles: none recorded yet → kept what runs here: $found (COMPOSE_PROFILES=$(env_get "$ROOT_ENV" COMPOSE_PROFILES))"
  [[ -n "${PI_DEPLOY_ROLES_BOOT:-}" ]] || notify "🧩 This machine's roles are now recorded: $found (from what was running, nothing changed). Change them any time with ./install.sh"
fi

# 1) local edits to tracked files would be overwritten → stop
if [[ -n "$(git status --porcelain --untracked-files=no)" ]]; then
  fail "local changes on the Pi block the update:
$(git status --short --untracked-files=no | head -10)
Commit or stash them (git stash); it retries by itself every 5 minutes."
fi

# The last commit that was fully APPLIED (containers up, bot restarted). If a run fails
# after pulling, HEAD has moved but this hasn't, so the next run tries again.
APPLIED_FILE="$STATE_DIR/pi-deploy-applied"
GOOD_FILE="$STATE_DIR/pi-deploy-good"           # last commit applied without failing the health check
REJECTED_FILE="$STATE_DIR/pi-deploy-rejected"   # a commit rolled back by the health check
env_get_any() {   # a setting from the repo's .env (roles.sh's env_get when it's there)
  if declare -f env_get >/dev/null; then env_get "$ROOT_ENV" "$1"
  else { grep -E "^$1=" "$ROOT_ENV" 2>/dev/null || true; } | tail -1 | cut -d= -f2- | tr -d '"'"'"' \r'; fi
}
HEALTH="${PI_DEPLOY_HEALTH:-$(env_get_any PI_DEPLOY_HEALTH)}"
HEALTH=$(tr '[:upper:]' '[:lower:]' <<<"${HEALTH:-on}")
case $HEALTH in on|report|off) ;; false|no|0|disabled) HEALTH=off ;; *) HEALTH=on ;; esac
HEALTH_IGNORE="pihole,${PI_DEPLOY_HEALTH_IGNORE:-$(env_get_any PI_DEPLOY_HEALTH_IGNORE)}"
HEALTH_WAIT="${PI_DEPLOY_HEALTH_WAIT:-$(env_get_any PI_DEPLOY_HEALTH_WAIT)}"
[[ "$HEALTH_WAIT" =~ ^[0-9]+$ ]] || HEALTH_WAIT=180
# an overloaded Pi (load average per core over BUSY_LOAD) gets up to BUSY_WAIT seconds to calm down
BUSY_WAIT="${PI_DEPLOY_HEALTH_BUSY_WAIT:-$(env_get_any PI_DEPLOY_HEALTH_BUSY_WAIT)}"
[[ "$BUSY_WAIT" =~ ^[0-9]{1,5}$ ]] || BUSY_WAIT=600
BUSY_LOAD="${PI_DEPLOY_HEALTH_BUSY_LOAD:-$(env_get_any PI_DEPLOY_HEALTH_BUSY_LOAD)}"
[[ "$BUSY_LOAD" =~ ^[0-9]+(\.[0-9]+)?$ && "$BUSY_LOAD" =~ [1-9] ]] || BUSY_LOAD=3
# when the receiver stops a whole deploy (scripts/github_webhook.py), in seconds from its start
MAX_SECONDS="${PI_DEPLOY_MAX_SECONDS:-2700}"
[[ "$MAX_SECONDS" =~ ^[0-9]+$ && "$MAX_SECONDS" -gt 0 ]] || MAX_SECONDS=2700
# Pi-hole check (step 6c): on (default) roll back what broke it, report only tell, off skip it.
# PI_DEPLOY_HEALTH=report makes it report too, and PI_DEPLOY_HEALTH=off turns it off.
PH_CHECK="${PI_DEPLOY_PIHOLE_CHECK:-$(env_get_any PI_DEPLOY_PIHOLE_CHECK)}"
PH_CHECK=$(tr '[:upper:]' '[:lower:]' <<<"${PH_CHECK:-on}")
case $PH_CHECK in on|report|off) ;; false|no|0|disabled) PH_CHECK=off ;; *) PH_CHECK=on ;; esac
[[ $HEALTH == off ]] && PH_CHECK=off
[[ $HEALTH == report && $PH_CHECK == on ]] && PH_CHECK=report
PH_WAIT="${PI_DEPLOY_PIHOLE_WAIT:-$(env_get_any PI_DEPLOY_PIHOLE_WAIT)}"
[[ "$PH_WAIT" =~ ^[0-9]+$ ]] || PH_WAIT=60
# Pi-hole lookup speed (step 6d): on (default) time lookups and alert on a slowdown, off skip it.
# Off too when the Pi-hole check is off.
PH_SPEED="${PI_DEPLOY_PIHOLE_SPEED:-$(env_get_any PI_DEPLOY_PIHOLE_SPEED)}"
PH_SPEED=$(tr '[:upper:]' '[:lower:]' <<<"${PH_SPEED:-on}")
case $PH_SPEED in off|false|no|0|disabled) PH_SPEED=off ;; *) PH_SPEED=on ;; esac
[[ $PH_CHECK == off ]] && PH_SPEED=off
HEAD_NOW=$(git rev-parse HEAD)
OLD=$HEAD_NOW
# the commit this copy of the script came from (a copy started by step 2 says which)
SCRIPT_REV="${PI_DEPLOY_REEXEC:-$HEAD_NOW}"
if [[ -f "$APPLIED_FILE" ]]; then
  a=$(tr -dc '0-9a-f' < "$APPLIED_FILE")
  if [[ -n "$a" ]] && git merge-base --is-ancestor "$a" HEAD 2>/dev/null; then OLD=$a; fi
fi
# started again by the old copy after it pulled (step 2): carry on from the commit it started at
if [[ -n "${PI_DEPLOY_REEXEC:-}" && -n "${PI_DEPLOY_OLD:-}" ]] \
   && git merge-base --is-ancestor "$PI_DEPLOY_OLD" HEAD 2>/dev/null; then OLD=$PI_DEPLOY_OLD; fi
# The download has a time limit. On 2026-12-23 the line dropped packets, this fetch sat on a dead
# connection for 16 minutes, and the receiver then waited an hour before trying again. Exit 4 tells
# the receiver "GitHub couldn't be reached", which it retries at its next check (5 minutes).
FETCH_SECONDS="${PI_DEPLOY_FETCH_SECONDS:-120}"
[[ "$FETCH_SECONDS" =~ ^[0-9]+$ && "$FETCH_SECONDS" -gt 0 ]] || FETCH_SECONDS=120
# not in /tmp: a file of that name owned by another user there would fail every fetch
FETCH_ERR="$STATE_DIR/pi-deploy-fetch.err"; rm -f "$FETCH_ERR" 2>/dev/null || true
if ! GIT_TERMINAL_PROMPT=0 timeout -k 10 "$FETCH_SECONDS" git fetch --quiet origin main 2>"$FETCH_ERR"; then
  FAIL_EXIT=4 fail "can't reach GitHub: $(tail -c 300 "$FETCH_ERR")
(no answer within ${FETCH_SECONDS}s, no internet, or git on the Pi has no saved login for this repo)"
fi
NEW=$(git rev-parse origin/main)
if [[ "$OLD" == "$NEW" && "$HEAD_NOW" == "$NEW" ]]; then
  echo "$NEW" > "$APPLIED_FILE" 2>/dev/null || true
  recovered
  dora_metrics        # the 7- and 30-day windows move on even without a deploy
  log "already up to date ($NEW)"; exit 0
fi

# Health check after the update (step 6b), PI_DEPLOY_HEALTH in the environment or the repo's .env:
#   on (default) watch what the update touched; if something that ran before broke, go back to the
#                commit that ran before, tell you, and leave the new commit until main moves on
#   report       watch and tell you, never roll back
#   off          no check, and a commit that was rolled back is deployed again
if [[ $HEALTH != off && "$HEAD_NOW" == "$OLD" && -f "$REJECTED_FILE" \
      && "$(tr -dc '0-9a-f' < "$REJECTED_FILE")" == "$NEW" ]]; then
  log "main is still at ${NEW:0:7}, which was rolled back after failing the health check; waiting for a newer commit"
  log "(to deploy it anyway: PI_DEPLOY_HEALTH=off bash scripts/pi-deploy.sh)"
  exit 3
fi
BEFORE=""
if [[ $HEALTH != off && -f "$DIR/scripts/deploy_health.py" ]]; then
  # a copy, so the check still runs if the update or a rollback changes or removes the file
  HEALTH_PY=$(mktemp)
  trap 'rm -f ${HEALTH_PY:+"$HEALTH_PY" "$HEALTH_PY.before"} ${PH_CHECK_PY:+"$PH_CHECK_PY" "$PH_CHECK_PY.before"}' EXIT
  cp "$DIR/scripts/deploy_health.py" "$HEALTH_PY"
  # what runs now, kept until this update is applied or rolled back: a retry after a crash or a
  # reboot compares with what ran before the first try, not with the half-updated stack
  BEFORE="$STATE_DIR/pi-deploy-before-$OLD.json"
  if [[ "$HEAD_NOW" != "$OLD" && -s "$BEFORE" ]]; then
    log "health check: comparing with what ran before the first try on ${OLD:0:7}"
  else
    rm -f "$STATE_DIR"/pi-deploy-before-*.json
    if ! python3 "$HEALTH_PY" snapshot --project-dir "$DIR" --bot-service "$SERVICE" > "$BEFORE.tmp" 2>/dev/null \
       || ! mv -f "$BEFORE.tmp" "$BEFORE"; then
      log "health check off for this run: couldn't record what runs now"; rm -f "$BEFORE.tmp"; BEFORE=""
    fi
  fi
fi
# How Pi-hole does before the update (step 6c compares with it): answers, blocks, the repo's lists.
# Kept with the other snapshot (same name pattern, so it's cleared with it).
PH_CHECK_PY=""; PH_BEFORE=""
if [[ $PH_CHECK != off && -f "$DIR/scripts/pihole_check.py" ]]; then
  PH_CHECK_PY=$(mktemp)
  trap 'rm -f ${HEALTH_PY:+"$HEALTH_PY" "$HEALTH_PY.before"} ${PH_CHECK_PY:+"$PH_CHECK_PY" "$PH_CHECK_PY.before"}' EXIT
  cp "$DIR/scripts/pihole_check.py" "$PH_CHECK_PY"
  PH_BEFORE="$STATE_DIR/pi-deploy-before-$OLD.pihole.json"
  if [[ "$HEAD_NOW" != "$OLD" && -s "$PH_BEFORE" ]]; then :   # a retry: keep the first try's
  elif ! python3 "$PH_CHECK_PY" snapshot --lan "$(lan_ip)" --lists "$DIR/config/pihole/adlists.txt" \
         > "$PH_BEFORE.tmp" 2>/dev/null || ! mv -f "$PH_BEFORE.tmp" "$PH_BEFORE"; then
    log "Pi-hole check: couldn't record how Pi-hole does now, so nothing will count as broken by this update"
    rm -f "$PH_BEFORE.tmp"; PH_BEFORE=""
  fi
fi
CHECK_CONTAINERS=0; CHECK_BOT=0; MON_RESTARTED=()
# This runs with UMask=0077 (install-auto-update.sh), so files git writes in a pull or a reset are
# owner-only. The monitoring containers read theirs as other users (docker-stats as nobody: "Permission
# denied" and a crash loop on 2026-12-18 and 2026-12-27), and these files hold no secrets: keep them readable.
monitoring_readable() { [[ ! -d "$DIR/monitoring" ]] || chmod -R go+rX "$DIR/monitoring" 2>/dev/null || true; }
reset_to_old() { git reset --hard --quiet "$OLD"; monitoring_readable; }

# 2) fast-forward only
if [[ "$HEAD_NOW" != "$NEW" ]]; then
  git merge --ff-only --quiet origin/main || fail "can't fast-forward (the Pi has its own commits). Fix by hand."
  # bash is still running the copy of this script it read before the merge (git put a new file
  # in its place), so steps this update adds would be skipped until some later deploy. When the
  # update changed this script or roles.sh (sourced above), run the new copy once: it sees HEAD
  # at NEW and carries on from OLD, with the same health check snapshot. Checked against the
  # commit this copy came from, so if main moved again before the new copy fetched, it restarts
  # once more into the newest one.
  if ! git diff --quiet "$SCRIPT_REV" "$NEW" -- scripts/pi-deploy.sh scripts/roles.sh; then
    log "this update changed the deploy script: carrying on with the new copy"
    if [[ -n "${HEALTH_PY:-}" ]]; then rm -f "$HEALTH_PY" "$HEALTH_PY.before"; fi   # exec skips the EXIT trap
    if [[ -n "${PH_CHECK_PY:-}" ]]; then rm -f "$PH_CHECK_PY" "$PH_CHECK_PY.before"; fi
    export PI_DEPLOY_REEXEC="$NEW" PI_DEPLOY_OLD="$OLD" PI_DEPLOY_ROLES_BOOT="${ROLES_BOOT:-${PI_DEPLOY_ROLES_BOOT:-}}"
    exec bash "$DIR/scripts/pi-deploy.sh" "$@"
  fi
elif [[ -n "${PI_DEPLOY_REEXEC:-}" ]]; then
  log "new deploy script running (${OLD:0:7} → ${NEW:0:7})"
else
  log "retrying the last update that didn't finish (${OLD:0:7} → ${NEW:0:7})"
fi
CHANGED=$(git diff --name-only "$OLD" "$NEW")
monitoring_readable
log "updated ${OLD:0:7} → ${NEW:0:7}"
echo "$CHANGED" | sed 's/^/    /'

changed() { echo "$CHANGED" | grep -qE "$1"; }
# code_changed <folder>: a file under it changed that is not a doc. A docs-only merge
# (docs-sync editing scripts/gsbot/README.md) used to restart the bot, twice in ten minutes on a busy day.
code_changed() { echo "$CHANGED" | grep -E "^$1/" | grep -qvE '\.md$'; }
DONE=()

# 3) bot code must compile, or roll back
if code_changed scripts/gsbot; then
  if ! out=$("$PY" -m py_compile "$BOT"/*.py 2>&1); then
    reset_to_old
    dora record --result rolled_back --old "$OLD" --new "$NEW"
    # like a health-check rollback: stay on OLD and don't pull NEW again until main moves on
    # (without this every later run pulled it, failed to compile and rolled back again)
    echo "$OLD" > "$APPLIED_FILE" 2>/dev/null || true
    echo "$NEW" > "$REJECTED_FILE" 2>/dev/null || true
    fail "new bot code doesn't compile, rolled back to ${OLD:0:7}:
$(printf "%s" "$out" | tail -c 600)"
  fi
fi

# 4) containers: ONE stack (docker-compose.yml). gluetun starts first; qBittorrent,
#    Jackett and FlareSolverr wait until it's healthy (depends_on) and use its network.
# Before `up`, anything else using the VPN containers' names or ports is set aside,
# or gluetun fails with "port is already allocated" / "name already in use":
#  - ours from the old separate qbittorrent/ stack → removed (compose recreates them
#    at once, with the same settings folders)
#  - same-named containers from another compose file (often network_mode: host, so
#    they hold ports without "publishing" them) → stopped, renamed <name>-old, kept
#  - any other container publishing gluetun's ports → stopped
VPN_NAMES="gluetun qbittorrent jackett flaresolverr"
port_owners() {   # "<host port> <container>" for every published port in the compose file
  "${COMPOSE[@]}" config --format json 2>/dev/null | python3 -c '
import json, sys
try:
    for name, svc in json.load(sys.stdin)["services"].items():
        for p in svc.get("ports", []):
            if str(p.get("published", "")).isdigit():
                print(p["published"], svc.get("container_name") or name)
except Exception:
    pass' || true
}
prepare_vpn() {
  local port c name dir real here who svc
  here=$(realpath -m "$DIR")
  for name in $VPN_NAMES; do
    docker inspect "$name" >/dev/null 2>&1 || continue
    dir=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project.working_dir"}}' "$name" 2>/dev/null || true)
    real=$(realpath -m "${dir:-/nonexistent}")
    [[ "$real" == "$here" ]] && continue                     # already this stack
    if [[ "$real" == "$here/qbittorrent" ]]; then            # the old separate VPN stack
      log "$name: moving from the old qbittorrent/ stack into the main one"
      docker rm -f "$name" >/dev/null && DONE+=("$name moved into the main stack")
      continue
    fi
    log "$name comes from ${dir:-outside docker compose}, not this repo: stopping it, renamed to $name-old"
    docker stop "$name" >/dev/null 2>&1 || true
    docker update --restart=no "$name" >/dev/null 2>&1 || true
    docker rm -f "$name-old" >/dev/null 2>&1 || true
    docker rename "$name" "$name-old" && DONE+=("old $name from ${dir:-another setup} stopped (kept as $name-old)")
  done
  # A port that moves to another container (e.g. 53 from gluetun to pihole) is still held
  # by the old one until it's recreated: stop whatever holds a port that isn't its owner.
  local owner
  while read -r port owner; do
    [[ "$port" =~ ^[0-9]+$ ]] || continue
    for c in $(docker ps -q --filter "publish=$port"); do
      name=$(docker inspect -f '{{.Name}}' "$c" | tr -d /)
      [[ "$name" == "$owner" ]] && continue
      log "port $port is held by $name but belongs to $owner: stopping $name (compose starts it again)"
      docker stop "$c" >/dev/null || true
    done
    # still taken? then it's not a container: say what it is instead of a bare compose error
    # (listeners on 127.x only, like systemd-resolved's 127.0.0.53:53, don't block a published port)
    if [[ -n "$(ss -Hltn "sport = :$port" 2>/dev/null | awk '$4 !~ /^(127\.|\[::1\])/')" ]] \
       && ! docker ps -q --filter name="^${owner}\$" --filter "publish=$port" | grep -q .; then
      who=$(ss -Hltnp "sport = :$port" 2>/dev/null | grep -o 'users:(("[^"]*"' | head -1 | cut -d'"' -f2 || true)
      for svc in jackett qbittorrent-nox qbittorrent flaresolverr pihole-FTL systemd-resolved; do
        systemctl is-active --quiet "$svc" 2>/dev/null && who="${who:+$who, }$svc.service (installed on the Pi, not Docker)"
      done
      PORT_BUSY+="port $port ($owner) is used by ${who:-a program that is not a container (see: sudo ss -ltnp | grep :$port)}
"
    fi
  done < <(port_owners)
}

# Pi-hole (dns role) is swapped on its own, only after scripts/ci/pihole-test.sh passed for the
# new definition on spare ports; the live one answers DNS meanwhile. A failed test keeps the live
# one and remembers the rejected definition, so later runs skip Pi-hole until its definition
# changes. If DNS doesn't answer after the swap, the old definition and image come back (no pull,
# so the rollback never needs DNS). PIHOLE: none (no dns role) same skip swap retry
PIHOLE_REJECTED="$STATE_DIR/pi-deploy-pihole-rejected"
# the commit whose Pi-hole definition runs now (after a rejection that's older than OLD)
PIHOLE_LIVE="$STATE_DIR/pi-deploy-pihole-live"
PIHOLE_UPFAIL="$STATE_DIR/pi-deploy-pihole-upfail"   # "<definition> <count>": the new one passed but wouldn't start
PH_SRC=""; [[ -f "$PIHOLE_LIVE" ]] && PH_SRC=$(tr -dc '0-9a-f' < "$PIHOLE_LIVE")
git cat-file -e "${PH_SRC:-none}:docker-compose.yml" 2>/dev/null || PH_SRC=$OLD
PIHOLE=none; PIHOLE_WHY=""; PIHOLE_DOWN=""; PIHOLE_DEF=""; PH_LIVE_ID=""; PH_PROJECT=""
EXT_NAME="${PIHOLE_TEST_NAME:-cloudflare.com}"
old_compose() {   # docker compose on the live Pi-hole's docker-compose.yml: same project, .env and override
  local c=(docker compose -p "$PH_PROJECT" --project-directory "$DIR" -f -)
  [[ -f "$DIR/docker-compose.override.yml" ]] && c+=(-f "$DIR/docker-compose.override.yml")
  git show "$PH_SRC:docker-compose.yml" 2>/dev/null | limited "${c[@]}" "$@"
}
pihole_live() { echo "$1" > "$PIHOLE_LIVE" 2>/dev/null || true; }
dns_ok() {   # dns_ok <ip> <name>: an address comes back on port 53
  local ans
  if command -v dig >/dev/null; then ans=$(dig +short +time=2 +tries=1 @"$1" "$2" A 2>/dev/null || true)
  else ans=$(bash "$DIR/scripts/ci/pihole-test.sh" --query "$1" 53 "$2" 2>/dev/null || true); fi
  grep -qE '^[0-9]+\.' <<<"$ans"
}
wait_dns() {   # wait_dns <name>...: each name answers through 127.0.0.1 and the LAN IP, ~90 s at most
  local t0=$SECONDS lan n a all; lan=$(lan_ip)
  while ((SECONDS - t0 < ${PIHOLE_DNS_WAIT:-90})); do
    all=1
    for n in "$@"; do for a in 127.0.0.1 $lan; do dns_ok "$a" "$n" || all=0; done; done
    ((all)) && return 0
    sleep 3
  done
  return 1
}
pihole_reject() {   # remember this definition as rejected
  echo "$PIHOLE_DEF" > "$PIHOLE_REJECTED" 2>/dev/null || log "pihole: can't write $PIHOLE_REJECTED"
  PIHOLE=skip
}
pihole_prepare() {   # decides PIHOLE; pulls and tests a new definition while the live one serves
  local new_cfg new_id live_cfg old_img out rc why ctr
  new_cfg=$("${COMPOSE[@]}" config --hash pihole 2>/dev/null | awk '{print $2}' || true)
  read -r PH_PROJECT PH_IMAGE < <("${COMPOSE[@]}" config --format json pihole 2>/dev/null | python3 -c '
import json, sys
d = json.load(sys.stdin); print(d["name"], d["services"]["pihole"]["image"])' 2>/dev/null) || true
  if [[ -z "$new_cfg" || -z "${PH_IMAGE:-}" ]]; then
    PIHOLE=retry; PIHOLE_WHY="can't render the pihole service"; return
  fi
  docker image inspect "$PH_IMAGE" >/dev/null 2>&1 || docker pull -q "$PH_IMAGE" >/dev/null 2>&1 || true
  new_id=$(docker image inspect -f '{{.Id}}' "$PH_IMAGE" 2>/dev/null || echo missing)
  ctr=$("${COMPOSE[@]}" ps -aq pihole 2>/dev/null | head -1 || true)
  if [[ -n "$ctr" ]]; then
    live_cfg=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.config-hash"}}' "$ctr" 2>/dev/null || true)
    PH_LIVE_ID=$(docker inspect -f '{{.Image}}' "$ctr" 2>/dev/null || true)
  fi
  if [[ "${live_cfg:-}" == "$new_cfg" && "$PH_LIVE_ID" == "$new_id" ]]; then PIHOLE=same; pihole_live "$NEW"; return; fi
  PIHOLE_DEF="$new_cfg $new_id"
  if [[ "$(cat "$PIHOLE_REJECTED" 2>/dev/null)" == "$PIHOLE_DEF" ]]; then
    log "pihole: this definition failed before; the live Pi-hole stays until the definition changes"
    PIHOLE=skip; return
  fi
  # the rollback image must be here before anything stops: the live one's (in use, so present),
  # else the previous definition's, pulled now while DNS works
  if [[ -z "$PH_LIVE_ID" ]]; then
    old_img=$(old_compose config --images pihole 2>/dev/null | head -1 || true)
    if [[ -n "$old_img" ]] && ! docker image inspect "$old_img" >/dev/null 2>&1; then
      docker pull -q "$old_img" >/dev/null 2>&1 || log "pihole: couldn't pull the previous image $old_img"
    fi
  fi
  log "pihole: testing the new definition ($PH_IMAGE) on spare ports before the swap"
  local targs=(--compose "$DIR/docker-compose.yml" --project-directory "$DIR")
  [[ -f "$DIR/docker-compose.override.yml" ]] && targs+=(--compose "$DIR/docker-compose.override.yml")
  if out=$(bash "$DIR/scripts/ci/pihole-test.sh" "${targs[@]}" 2>&1); then rc=0; else rc=$?; fi
  printf '%s\n' "$out" | sed 's/^/    /'
  why=$(grep -E '^✘' <<<"$out" | head -3 | cut -c 1-200 || true)
  [[ -n "$why" ]] || why=$(tail -1 <<<"$out" | cut -c 1-200)   # e.g. a crash with no ✘ line
  case $rc in
    0) PIHOLE=swap ;;
    1) pihole_reject ;;
    3) # only the outside lookup failed: the new definition's fault if the live Pi-hole gets through
       if [[ -n "$PH_LIVE_ID" ]] && dns_ok 127.0.0.1 "$EXT_NAME"; then pihole_reject
       else PIHOLE=retry; PIHOLE_WHY="no outside lookup works right now (internet down?)"; fi ;;
    *) PIHOLE=retry; PIHOLE_WHY="couldn't run the Pi-hole test: $(tail -1 <<<"$out")" ;;
  esac
  if [[ $PIHOLE == skip ]]; then
    DONE+=("⚠️ Pi-hole NOT updated, its test failed: $(head -1 <<<"$why")")
    notify "🚫 Pi-hole update not applied (${NEW:0:7}); the live Pi-hole keeps running.
${why}
It's retried when Pi-hole's definition in docker-compose.yml changes."
  fi
}
pihole_swap() {   # recreate only pihole; DNS must answer, else the old one comes back
  local names=(pi.hole) old_img out up_retry="" d n=0 cause="DNS didn't answer after the swap" blocked=0 brc
  # the live Pi-hole resolves outside names right now: the new one must too
  [[ -n "$PH_LIVE_ID" ]] && dns_ok 127.0.0.1 "$EXT_NAME" && names+=("$EXT_NAME")
  # and it blocks ads right now (an ad domain from its gravity gets the blocked reply): the new one must too
  if [[ -n "$PH_LIVE_ID" && -n "$PH_CHECK_PY" ]] && python3 "$PH_CHECK_PY" blocks --lan "$(lan_ip)" >/dev/null 2>&1; then
    blocked=1
  fi
  log "pihole: test passed, swapping the live Pi-hole"
  if ! out=$(limited "${COMPOSE[@]}" up -d --no-deps --pull never pihole 2>&1); then
    log "pihole: couldn't recreate it: $(tail -c 300 <<<"$out")"
    # it passed its test, so this may be temporary (a busy port, docker itself): retried on the
    # next runs, and only rejected after the 3rd failed start of the same definition
    d=$(cat "$PIHOLE_UPFAIL" 2>/dev/null || true)
    [[ -n "$d" && "${d% *}" == "$PIHOLE_DEF" ]] && n=$(tr -dc 0-9 <<<"${d##* }")
    n=$(( ${n:-0} + 1 )); echo "$PIHOLE_DEF $n" > "$PIHOLE_UPFAIL" 2>/dev/null || true
    if ((n < 3)); then up_retry=1; else cause="it wouldn't start, 3 runs in a row"; fi
  elif ! wait_dns "${names[@]}"; then
    log "pihole: DNS doesn't answer after the swap (${names[*]} through 127.0.0.1 and $(lan_ip))"
  else
    # exit 2 = couldn't tell (gravity.db unreadable...): never a reason to undo the swap
    brc=0
    if ((blocked)); then
      if out=$(python3 "$PH_CHECK_PY" blocks --lan "$(lan_ip)" --wait "${PIHOLE_DNS_WAIT:-90}" 2>&1); then brc=0; else brc=$?; fi
    fi
    if ((brc != 1)); then
      rm -f "$PIHOLE_UPFAIL"; pihole_live "$NEW"; DONE+=("Pi-hole updated (tested on spare ports first)"); return 0
    fi
    cause="it stopped blocking ads after the swap ($(tail -n 1 <<<"$out" | cut -c 1-150))"
    log "pihole: $cause"
  fi
  if [[ -n "$up_retry" ]]; then
    PIHOLE=retry; PIHOLE_WHY="the new Pi-hole passed its test but wouldn't start, the previous one is back"
  else
    pihole_reject
  fi
  old_img=$(old_compose config --images pihole 2>/dev/null | head -1 || true)
  if [[ -z "$old_img" ]]; then
    notify "🚫 Pi-hole (${NEW:0:7}): ${cause}, and there's no previous version to go back to. Check: docker logs pihole --tail 30"
    DONE+=("⚠️ Pi-hole: ${cause}, nothing to roll back to"); return 0
  fi
  log "pihole: going back to ${PH_SRC:0:7}'s Pi-hole ($old_img)"
  if [[ -n "$PH_LIVE_ID" ]]; then   # the exact image that ran before, under its definition's name
    docker tag "$PH_LIVE_ID" "$old_img" || log "pihole: couldn't tag the previous image as $old_img"
  fi
  if out=$(old_compose up -d --no-deps --pull never pihole 2>&1) && wait_dns pi.hole; then
    [[ -n "$up_retry" ]] && return 0   # told once by the end of the run (it retries)
    notify "↩️ Pi-hole: the new version (${NEW:0:7}) passed its test but ${cause}, so the previous one is back and answering. It's retried when Pi-hole's definition changes."
    DONE+=("⚠️ Pi-hole rolled back: ${cause}")
  else   # reported after the bot restart below, so the rest of this run still applies
    PIHOLE_DOWN="Pi-hole rollback didn't bring DNS back: $(tail -c 300 <<<"$out")
Check: docker logs pihole --tail 30. Meanwhile set the router's DNS to automatic. Everything else is applied."
  fi
}

# Anything on a "container:gluetun" network that still points at an OLD gluetun
# (recreated by the update) has no network: recreate it onto the current one. `docker restart`
# can't: it keeps the old gluetun id, which is gone, so the container stays down (that is
# Sonarr's "Connection refused (gluetun:9117)"). Compose resolves service:gluetun afresh.
reattach_vpn() {
  local c mode ref name svc GID
  if GID=$(docker inspect -f '{{.Id}}' gluetun 2>/dev/null); then
    for c in $(docker ps -aq); do
      mode=$(docker inspect -f '{{.HostConfig.NetworkMode}}' "$c" 2>/dev/null || true)
      ref=${mode#container:}
      [[ "$mode" == container:* && "$ref" != "gluetun" && "$GID" != "$ref"* ]] || continue
      name=$(docker inspect -f '{{.Name}}' "$c" | tr -d /)
      svc=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.service"}}' "$c" 2>/dev/null || true)
      if [[ -n "$svc" ]] && limited "${COMPOSE[@]}" up -d --no-deps --pull never --force-recreate "$svc" >/dev/null 2>&1; then
        DONE+=("$name reattached to the VPN")
      elif docker restart "$c" >/dev/null 2>&1; then
        DONE+=("$name reattached to the VPN")
      else
        DONE+=("⚠️ $name couldn't rejoin the VPN (the bot's VPN guard retries within 5 min)")
      fi
    done
  fi
}
# Services the update took out of docker-compose.yml: in OLD's file, not in HEAD's (after a rollback
# HEAD is OLD again, so none). Every profile counts, and a list that can't be read means none.
services_at() {   # services_at <commit>
  local c=(docker compose --project-directory "$DIR" -f -)
  [[ -f "$DIR/docker-compose.override.yml" ]] && c+=(-f "$DIR/docker-compose.override.yml")
  git show "$1:docker-compose.yml" 2>/dev/null | "${c[@]}" --profile '*' config --no-env-resolution --services 2>/dev/null
}
removed_services() {
  local was now
  was=$(services_at "$OLD") && now=$(services_at HEAD) && [[ -n "$was" && -n "$now" ]] || return 0
  comm -23 <(sort <<<"$was") <(sort <<<"$now")
}
drop_removed() {   # without an `up --remove-orphans` (nothing to start here), take their containers away
  local svc c
  for svc in $(removed_services); do
    for c in $(docker ps -aq --filter "label=com.docker.compose.project.working_dir=$DIR" \
                             --filter "label=com.docker.compose.service=$svc"); do
      CHECK_CONTAINERS=1   # a rollback starts it again
      if docker rm -f "$c" >/dev/null 2>&1; then DONE+=("$svc removed (no longer in docker-compose.yml)")
      else DONE+=("⚠️ couldn't remove $svc, which is no longer in docker-compose.yml: docker rm -f $svc"); fi
    done
  done
}
# Health check after the update (6b) and the rollback it can lead to; defined here because a
# `docker compose up` that fails halfway (step 4) goes through the same check first.
health_check() {   # health_check <seconds kept free at the end>: prints the findings, returns deploy_health.py's exit code
  local ran left   # an overloaded Pi gets extra time only while the whole deploy has some left
  ran=$(ps -o etimes= -p $$ 2>/dev/null | tr -dc 0-9 || true)   # since the start, a new copy (step 2) included
  left=$((MAX_SECONDS - $1 - ${ran:-$SECONDS})); ((left > 0)) || left=0
  ((left < BUSY_WAIT)) || left=$BUSY_WAIT
  local args=(check "$BEFORE" --project-dir "$DIR" --bot-service "$SERVICE" --wait "$HEALTH_WAIT"
              --interval "${PI_DEPLOY_HEALTH_INTERVAL:-10}" --ignore "$HEALTH_IGNORE"
              --busy-wait "$left" --busy-load "$BUSY_LOAD"
              --removed "$(removed_services | paste -sd, -)")
  ((CHECK_CONTAINERS || ${#MON_RESTARTED[@]})) && args+=(--containers)
  ((CHECK_BOT)) && args+=(--bot)
  python3 "$HEALTH_PY" "${args[@]}" 2>&1
}
not_checked() {   # not_checked <findings>: "a, b" = the containers an overloaded Pi couldn't check
  sed -n "s/^WARNING: \([^:]*\): couldn't be checked.*/\1/p" <<<"$1" | paste -sd, - | sed 's/,/, /g'
}
busy_load() { grep -oE 'load [0-9]+ on [0-9]+ cores' <<<"$1" | head -1 || true; }
roll_back() {   # roll_back <findings>: back to OLD, start it again, tell, exit 3
  local findings="$1" iid ref out after arc verdict list svcs rolled=() incomplete=0
  log "health check failed: going back to ${OLD:0:7}"
  reset_to_old
  if ((CHECK_CONTAINERS)); then
    # the images that ran before: a mutable tag (":latest") may point at the new image by now
    while read -r iid ref; do
      [[ -n "$iid" && -n "$ref" ]] || continue
      docker image inspect "$iid" >/dev/null 2>&1 && { docker tag "$iid" "$ref" 2>/dev/null || true; }
    done < <(python3 "$HEALTH_PY" images "$BEFORE" --ignore "$HEALTH_IGNORE" 2>/dev/null || true)
    out="nothing to start"
    # only what ran before (never a service of an inactive profile); when that isn't known
    # (Docker didn't answer before the update), the same services the update started
    if svcs=$(python3 "$HEALTH_PY" services "$BEFORE" --ignore "$HEALTH_IGNORE" 2>/dev/null); then
      mapfile -t list < <(grep . <<<"$svcs" || true)
    else
      mapfile -t list < <(grep -vx pihole <<<"${SERVICES:-}" | grep . || true)
    fi
    if ((${#list[@]})) && { out=$(limited "${COMPOSE[@]}" up -d --no-deps --pull never "${list[@]}" 2>&1) \
                            || out=$(limited "${COMPOSE[@]}" up -d --no-deps "${list[@]}" 2>&1); }; then
      rolled+=("containers back on ${OLD:0:7}, with the images that ran before")
    else
      save_compose_error "docker compose up failed while rolling back to ${OLD:0:7}" "$out"
      rolled+=("⚠️ docker compose up on ${OLD:0:7} failed: $(tail -c 300 <<<"$out") (full output: $COMPOSE_ERR)"); incomplete=1
    fi
    reattach_vpn
  fi
  for out in ${MON_RESTARTED[@]+"${MON_RESTARTED[@]}"}; do   # they still hold the new file (4a4)
    if docker restart "$out" >/dev/null 2>&1; then rolled+=("$out restarted on ${OLD:0:7}")
    else rolled+=("⚠️ couldn't restart $out"); incomplete=1; fi
  done
  if ((CHECK_BOT)); then
    if $SUDO systemctl restart "$SERVICE"; then rolled+=("bot restarted on ${OLD:0:7}")
    else rolled+=("⚠️ couldn't restart the bot: use /fix → Restart"); incomplete=1; fi
  fi
  # the Pi-hole check (6c) found Pi-hole broken: the Pi-hole that ran before, too
  if ((PH_ROLLBACK)); then
    if pihole_back; then [[ -z "$PH_BACK" ]] || rolled+=("$PH_BACK"); else rolled+=("$PH_BACK"); incomplete=1; fi
  fi
  # remember both: the Pi stays on OLD, and NEW isn't tried again (no loop) until main moves on. Not
  # before the rollback is done: one that was cut off is finished by the next run, which tries NEW again
  # against the first snapshot and rolls back.
  echo "$OLD" > "$APPLIED_FILE" 2>/dev/null || true
  echo "$NEW" > "$REJECTED_FILE" 2>/dev/null || true
  cp -f "$BEFORE" "$HEALTH_PY.before" 2>/dev/null && BEFORE="$HEALTH_PY.before"   # the check below
  if [[ -n "$PH_CHECK_PY" && -n "$PH_BEFORE" ]]; then
    cp -f "$PH_BEFORE" "$PH_CHECK_PY.before" 2>/dev/null && PH_BEFORE="$PH_CHECK_PY.before"
  fi
  rm -f "$STATE_DIR"/pi-deploy-before-*.json
  if after=$(health_check 300); then arc=0; else arc=$?; fi
  if ((arc == 0 && incomplete)); then
    # running, but maybe still on what the update started: not proof that OLD is back
    verdict="⚠️ Everything runs, but the rollback didn't fully go through (see ⚠️ above), so some of it may still be on ${NEW:0:7}: needs a look by hand."
  elif ((arc == 0)); then
    echo "$OLD" > "$GOOD_FILE" 2>/dev/null || true
    verdict="✅ Back to healthy on ${OLD:0:7}."
  elif ((arc == 3)); then
    verdict="❓ Couldn't tell if ${OLD:0:7} is healthy: the Pi is too busy ($(busy_load "$after")) to check $(not_checked "$after"). Look again once the Pi is calm."
  elif ((arc != 1)); then
    verdict="❓ Couldn't check ${OLD:0:7} after going back: $(tail -n 1 <<<"$after" | cut -c 1-200)"
  else
    verdict="❌ Still not healthy after going back, so it needs a look by hand (no further rollback):
$(grep -E '^PROBLEM: ' <<<"$after" | sed 's/^PROBLEM: /• /' | head -8 || true)"
  fi
  if ((PH_ROLLBACK)); then   # and Pi-hole, which the check above doesn't look at
    if after=$(pihole_check_run); then arc=0; else arc=$?; fi
    if ((arc == 0)); then verdict+="
✅ Pi-hole answers and blocks ads again."
    elif ((arc == 1)); then verdict+="
❌ Pi-hole is still not right after going back, so it needs a look by hand:
$(grep -E '^PROBLEM: ' <<<"$after" | sed 's/^PROBLEM: /• /' | head -8 || true)"
    else verdict+="
❓ Couldn't check Pi-hole after going back: $(tail -n 1 <<<"$after" | cut -c 1-200)"; fi
  fi
  dora record --result rolled_back --old "$OLD" --new "$NEW"
  notify "↩️ Pi update to ${NEW:0:7} rolled back to ${OLD:0:7}. After the update:
${findings}
$(printf '✔ %s\n' "${rolled[@]}")
${verdict}
The Pi stays on ${OLD:0:7} until a newer commit reaches main. To deploy ${NEW:0:7} anyway: PI_DEPLOY_HEALTH=off bash scripts/pi-deploy.sh"
  log "rolled back to ${OLD:0:7}: ${rolled[*]}"
  exit 3
}
# Pi-hole check (6c). It compares with how Pi-hole did before the update (PH_BEFORE):
#  - something that worked and broke, on an update that touched the containers or swapped Pi-hole:
#    rolled back like 6b, Pi-hole included (PI_DEPLOY_PIHOLE_CHECK=on)
#  - broke on an update that didn't touch them, or in report mode: an alert, nothing rolled back
#  - wasn't right before either (a repo blocklist that never loaded, blocking switched off):
#    an alert, since going back a commit wouldn't fix it
# Alerts with the same text go out once every 6 h at most.
PH_ROLLBACK=0; PH_BACK=""
PH_ALERT_FILE="$STATE_DIR/pi-deploy-pihole-alert"
pihole_check_run() {   # prints the findings, returns pihole_check.py's exit code
  local args=(check --lan "$(lan_ip)" --wait "$PH_WAIT" --lists "$DIR/config/pihole/adlists.txt")
  [[ -n "$PH_BEFORE" && -s "$PH_BEFORE" ]] && args+=(--before "$PH_BEFORE")
  python3 "$PH_CHECK_PY" "${args[@]}" 2>&1
}
pihole_alert() {   # pihole_alert <findings> <text>: Telegram; the same findings at most once every 6 h
  local sig; sig=$(printf '%s' "$1" | md5sum | cut -c1-16)
  if [[ ! -f "$PH_ALERT_FILE" || "$(cut -d' ' -f1 "$PH_ALERT_FILE" 2>/dev/null)" != "$sig" \
        || $(( $(date +%s) - $(cut -d' ' -f2 "$PH_ALERT_FILE" 2>/dev/null || echo 0) )) -gt 21600 ]]; then
    notify "$2"
    echo "$sig $(date +%s)" > "$PH_ALERT_FILE" 2>/dev/null || true
  fi
}
pihole_back() {   # for roll_back: the Pi-hole that ran before this update; says what it did in PH_BACK
  local old_img out=""
  PH_BACK=""
  if [[ $PIHOLE == swap ]]; then   # swapped in by this update: the previous definition and image
    old_img=$(old_compose config --images pihole 2>/dev/null | head -1 || true)
    if [[ -n "$old_img" && -n "$PH_LIVE_ID" ]]; then docker tag "$PH_LIVE_ID" "$old_img" 2>/dev/null || true; fi
    if [[ -n "$old_img" ]] && out=$(old_compose up -d --no-deps --pull never pihole 2>&1); then
      pihole_live "$PH_SRC"; pihole_reject   # its definition isn't swapped in again until it changes
      PH_BACK="Pi-hole back on ${PH_SRC:0:7}'s definition"; return 0
    fi
    PH_BACK="⚠️ couldn't bring back the previous Pi-hole: $(tail -c 200 <<<"${out:-no previous version found}")"
    return 1
  fi
  [[ "$(docker inspect -f '{{.State.Running}}' pihole 2>/dev/null)" == true ]] && return 0
  if out=$(docker start pihole 2>&1); then PH_BACK="Pi-hole started again"; return 0; fi
  PH_BACK="⚠️ couldn't start Pi-hole: $(tail -c 200 <<<"$out")"; return 1
}
pihole_gate() {
  [[ -n "$PH_CHECK_PY" ]] || return 0
  local out rc problems warnings touched=0 why
  if ((CHECK_CONTAINERS)) || [[ $PIHOLE == swap ]]; then touched=1; fi
  log "Pi-hole check: answers, blocks ads, the repo's blocklists are loaded (up to ${PH_WAIT}s)"
  if out=$(pihole_check_run); then rc=0; else rc=$?; fi
  printf '%s\n' "$out" | sed 's/^/    /'
  problems=$(grep -E '^PROBLEM: ' <<<"$out" | sed 's/^PROBLEM: /• /' | head -8 || true)
  warnings=$(grep -E '^WARNING: ' <<<"$out" | sed 's/^WARNING: /• /' | head -8 || true)
  if ((rc != 0 && rc != 1)); then   # the check itself broke: never a reason to undo a deploy
    DONE+=("⚠️ Pi-hole check couldn't run: $(tail -n 1 <<<"$out" | cut -c 1-200)"); return 0
  fi
  grep -qE '^(OK|WARNING|PROBLEM): ' <<<"$out" || return 0   # no Pi-hole on this machine
  if ((rc == 0)) && [[ -z "$warnings" ]]; then
    DONE+=("Pi-hole check passed: it answers, blocks ads and has every repo blocklist")
    if [[ -f "$PH_ALERT_FILE" ]]; then
      rm -f "$PH_ALERT_FILE"
      notify "✅ Pi-hole is all right again: it answers, blocks ads and has every blocklist in config/pihole/adlists.txt."
    fi
    return 0
  fi
  if ((rc == 0)); then
    DONE+=("⚠️ Pi-hole check: $(grep -c . <<<"$warnings") warning(s) (alert on Telegram)")
    pihole_alert "$warnings" "⚠️ Pi-hole after the update to ${NEW:0:7}:
${warnings}
Nothing was rolled back: this wasn't right before the update either, so going back wouldn't fix it."
    return 0
  fi
  if ((touched)) && [[ $PH_CHECK == on && -n "${HEALTH_PY:-}" && -n "$BEFORE" ]]; then
    HEALTH_FAILED=1; PH_ROLLBACK=1
    roll_back "${problems}${warnings:+
$warnings}"
  fi
  ((touched)) && HEALTH_FAILED=1
  if ((!touched)); then why="This update didn't touch the containers or Pi-hole, so it wasn't rolled back."
  elif [[ $PH_CHECK == report ]]; then why="Report mode (PI_DEPLOY_PIHOLE_CHECK or PI_DEPLOY_HEALTH), so nothing was rolled back."
  else why="Nothing to roll back with (no health snapshot from before the update)."; fi
  DONE+=("⚠️ Pi-hole check failed (alert on Telegram)")
  pihole_alert "${problems}${warnings}" "⚠️ Pi-hole broke during the update to ${NEW:0:7}:
${problems}${warnings:+
$warnings}
${why}"
}
# Pi-hole lookup speed (6d): a cached and a new lookup, timed and compared with the last 10 deploys
# (history in $PH_SPEED_FILE). Never rolls back: a slowdown gets an alert (at most once every 6 h)
# and a note once lookups are back to their usual speed. Each deploy's summary carries the numbers.
PH_SPEED_FILE="$STATE_DIR/pi-deploy-pihole-speed.json"
PH_SPEED_ALERT_FILE="$STATE_DIR/pi-deploy-pihole-speed-alert"
pihole_speed() {
  [[ -n "$PH_CHECK_PY" && $PH_SPEED == on ]] || return 0
  grep -q 'def slow_kinds' "$PH_CHECK_PY" || return 0   # a copy from before the timing existed
  local out rc line slow last
  log "Pi-hole lookup speed: a cached and a new lookup, compared with the last deploys"
  if out=$(python3 "$PH_CHECK_PY" speed --history "$PH_SPEED_FILE" 2>&1); then rc=0; else rc=$?; fi
  printf '%s\n' "$out" | sed 's/^/    /'
  if ((rc != 0 && rc != 1)); then
    DONE+=("⚠️ Pi-hole lookup timing couldn't run: $(tail -n 1 <<<"$out" | sed "s/^Pi-hole lookup timing couldn't run: //" | cut -c 1-200)")
    return 0
  fi
  line=$(grep -E '^SUMMARY: ' <<<"$out" | head -1 | sed 's/^SUMMARY: //' || true)
  [[ -n "$line" ]] || return 0   # no Pi-hole on this machine
  if ((rc == 0)); then
    DONE+=("Pi-hole lookups: $line")
    if [[ -f "$PH_SPEED_ALERT_FILE" ]]; then
      rm -f "$PH_SPEED_ALERT_FILE"
      notify "✅ Pi-hole lookups are back to their usual speed: $line"
    fi
    return 0
  fi
  slow=$(grep -E '^(SLOW|NOTE): ' <<<"$out" | sed -E 's/^(SLOW|NOTE): /• /' | head -6 || true)
  DONE+=("⚠️ Pi-hole lookups slower than usual: $line (alert on Telegram)")
  last=$(cat "$PH_SPEED_ALERT_FILE" 2>/dev/null || echo 0)
  [[ "$last" =~ ^[0-9]+$ ]] || last=0
  if (( $(date +%s) - last > 21600 )); then
    notify "🐢 Pi-hole lookups are slower than usual after the update to ${NEW:0:7}:
${slow}
Nothing was rolled back: a slowdown alone never undoes an update. Turn this off with PI_DEPLOY_PIHOLE_SPEED=off."
    date +%s > "$PH_SPEED_ALERT_FILE" 2>/dev/null || true
  fi
}
HEALTH_FAILED=""; HEALTH_UNSURE=""
health_gate() {   # health_gate [what went wrong]: check what the update touched; roll back if broken
  local why="${1:-}" out hrc findings
  [[ -n "$BEFORE" ]] && ((CHECK_CONTAINERS || CHECK_BOT || ${#MON_RESTARTED[@]})) || return 0
  log "health check: watching what this update touched (up to ${HEALTH_WAIT}s)"
  # 20 minutes kept free: calm at last but still unhealthy means a rollback and a second check
  if out=$(health_check 1200); then hrc=0; else hrc=$?; fi
  printf '%s\n' "$out" | sed 's/^/    /'
  findings=$(grep -E '^(PROBLEM|WARNING): ' <<<"$out" | sed -E 's/^(PROBLEM|WARNING): /• /' | head -8 || true)
  [[ -z "$why" ]] || findings="• ${why}${findings:+
$findings}"
  if ((hrc == 0)); then
    DONE+=("health check passed${findings:+ (with warnings)}")
  elif ((hrc == 3)); then   # nothing found broken, but not proof that all of it works
    HEALTH_UNSURE=1
    DONE+=("⚠️ couldn't check $(not_checked "$out"): the Pi was too busy ($(busy_load "$out")) and the health checks timed out. The update stays; look again once the Pi is calm")
  elif ((hrc != 1)); then   # the check itself broke: never a reason to undo a deploy
    DONE+=("⚠️ health check couldn't run: $(tail -n 1 <<<"$out" | cut -c 1-200)")
  elif [[ $HEALTH == report ]]; then
    HEALTH_FAILED=1
    notify "⚠️ After the Pi update to ${NEW:0:7}, not everything is healthy (PI_DEPLOY_HEALTH=report, so nothing was rolled back):
${findings}"
    DONE+=("⚠️ health check failed, left as is (report mode)")
  else
    HEALTH_FAILED=1
    roll_back "$findings"
  fi
}

PORT_BUSY=""
if changed '^docker-compose\.yml$|^qbittorrent/'; then
  prepare_vpn
  [[ -z "$PORT_BUSY" ]] || fail "containers can't start, their ports are taken:
${PORT_BUSY}Stop it (e.g. sudo systemctl disable --now jackett), the next run retries by itself."
  UP=(up -d --remove-orphans)
  if SERVICES=$("${COMPOSE[@]}" config --services 2>/dev/null); then
    [[ -n "$SERVICES" ]] || UP=()   # no container belongs to this machine's roles: `up` would only fail
  fi
  if grep -qx pihole <<<"$SERVICES"; then
    pihole_prepare
    # everything but pihole, so `up` never recreates it as a side effect. --remove-orphans stays:
    # a container whose service left docker-compose.yml would otherwise fail the deploy here too.
    # It never touches pihole (a service of this project) or the Pi-hole test container (plain
    # `docker run`, no compose labels).
    mapfile -t list < <(grep -vx pihole <<<"$SERVICES")
    [[ $PIHOLE == same ]] && list+=(pihole)
    UP=(up -d --no-deps --remove-orphans "${list[@]}")
    ((${#list[@]})) || UP=()
  fi
  if ((${#UP[@]})); then
    # Docker can't recreate a paused container ("cannot start a paused container"), which
    # stopped a deploy on 2026-12-12 (bazarr, frozen by the stream guard). Unpause first;
    # if something is still playing, the guard (/stream) pauses them again within a minute.
    mapfile -t PAUSED < <(docker ps --filter status=paused --format '{{.Names}}' 2>/dev/null)
    if ((${#PAUSED[@]})); then
      docker unpause "${PAUSED[@]}" >/dev/null 2>&1 \
        && DONE+=("unpaused ${PAUSED[*]} for the update") \
        || log "couldn't unpause ${PAUSED[*]}; compose may fail on them"
    fi
    CHECK_CONTAINERS=1
    if out=$(limited "${COMPOSE[@]}" "${UP[@]}" 2>&1); then DONE+=("containers updated")
    else
      save_compose_error "docker compose up failed on ${NEW:0:7}" "$out"
      # it may have recreated some containers before failing: if what ran before broke, go back
      health_gate "docker compose up failed: $(tail -n 1 <<<"$out" | cut -c 1-200) (full output: $COMPOSE_ERR)"
      fail "docker compose up failed:
$(printf '%s' "$out" | tail -c 500)
Full output: $COMPOSE_ERR
VPN log: docker logs gluetun --tail 20"
    fi
  fi
  ((${#UP[@]})) || drop_removed
  if [[ $PIHOLE == swap ]]; then pihole_swap; fi
fi
reattach_vpn

# 4a2) Grafana reads its alert rules and Telegram contact point (monitoring/grafana/provisioning/
# alerting/) only when it starts; dashboards it picks up by itself. Restart it when they changed.
if changed '^monitoring/grafana/provisioning/alerting/' \
   && [[ "$(docker inspect -f '{{.State.Status}}' grafana 2>/dev/null)" == running ]]; then
  if docker restart grafana >/dev/null 2>&1; then DONE+=("Grafana restarted for its new alert rules")
  else log "couldn't restart Grafana for its new alert rules"; fi
fi

# 4a3) VictoriaMetrics reads its scrape list (monitoring/victoriametrics/scrape.yml) when it starts,
# and the file is mounted on its own: git replaces it on a pull, so the running container still
# holds the old one. On 2026-12-24 the new "uplink" job was not scraped until a restart.
if changed '^monitoring/victoriametrics/' \
   && [[ "$(docker inspect -f '{{.State.Status}}' victoriametrics 2>/dev/null)" == running ]]; then
  if docker restart victoriametrics >/dev/null 2>&1; then DONE+=("VictoriaMetrics restarted for its new scrape list")
  else log "couldn't restart VictoriaMetrics for its new scrape list"; fi
fi

# 4a4) The status page and the exporters each run one Python file, and socket-proxy-ro has its rules in
# one, mounted on its own like the scrape list above: without a restart they stay on the old one
# (2026-12-26, the status page). The health check (6b) then watches them. Same list as the mounts in
# docker-compose.yml (test_pi_deploy_steps.py).
MONITORING_CODE=(
  "socket-proxy-ro monitoring/docker-stats/haproxy.cfg"
  "docker-stats monitoring/docker-stats/exporter.py"
  "offsite-exporter monitoring/offsite/exporter.py"
  "uplink-exporter monitoring/uplink/exporter.py"
  "status-page monitoring/status/server.py"
  "ci-runners monitoring/ci-runners/exporter.py"
)
for pair in "${MONITORING_CODE[@]}"; do
  read -r name file <<<"$pair"
  grep -qxF "$file" <<<"$CHANGED" || continue
  [[ "$(docker inspect -f '{{.State.Status}}' "$name" 2>/dev/null)" == running ]] || continue
  if docker restart "$name" >/dev/null 2>&1; then MON_RESTARTED+=("$name"); DONE+=("$name restarted for its new code")
  else log "couldn't restart $name"; DONE+=("⚠️ couldn't restart $name: it still runs the old code"); fi
done

# 4b) Pi-hole blocklists the repo asks for (config/pihole/adlists.txt): missing ones are added
# and gravity rebuilt; lists are never removed or switched back on. Lives in gravity.db on the
# Pi-hole's volume, so a Pi-hole swap above doesn't lose them. Checked on every deploy (a quick
# read of gravity.db), not only when the list changed, so a list a past deploy missed still lands.
adlists_due() {   # yes when a list is missing, or when the check itself fails (the run below says why)
  changed '^config/pihole/adlists\.txt$|^scripts/pihole-adlists\.sh$' && return 0
  local out
  out=$(bash "$DIR/scripts/pihole-adlists.sh" --check 2>&1) || return 0
  grep -q '^missing: ' <<<"$out"
}
if [[ "$(docker inspect -f '{{.State.Running}}' pihole 2>/dev/null)" == true ]] && adlists_due; then
  if out=$(bash "$DIR/scripts/pihole-adlists.sh" 2>&1); then DONE+=("$(tail -n 1 <<<"$out")")
  else
    log "pihole blocklists: $(tail -n 20 <<<"$out")"
    DONE+=("⚠️ $(tail -n 1 <<<"$out")")
  fi
fi

# 4b2) Pi-hole allowlist the repo asks for (config/pihole/allowlist.txt): missing exact allow entries
# are added and Pi-hole reloads its lists (seconds, nothing downloaded); entries are never removed or
# switched back on, and a domain on your own deny list is left alone. Checked on every deploy, like 4b.
allowlist_due() {   # yes when a domain is missing, or when the check itself fails (the run below says why)
  [[ -f "$DIR/scripts/pihole-allowlist.sh" ]] || return 1
  changed '^config/pihole/allowlist\.txt$|^scripts/pihole-allowlist\.sh$' && return 0
  local out
  out=$(bash "$DIR/scripts/pihole-allowlist.sh" --check 2>&1) || return 0
  grep -q '^missing: ' <<<"$out"
}
if [[ "$(docker inspect -f '{{.State.Running}}' pihole 2>/dev/null)" == true ]] && allowlist_due; then
  if out=$(bash "$DIR/scripts/pihole-allowlist.sh" 2>&1); then DONE+=("$(tail -n 1 <<<"$out")")
  else
    log "pihole allowlist: $(tail -n 20 <<<"$out")"
    DONE+=("⚠️ $(tail -n 1 <<<"$out")")
  fi
fi

# 4c) the Pi's CI runner: a merge that changes scripts/ci/ (the Pi-hole test, the runner's lockdown)
# starts gsbot-ci-refresh.service, which waits until no test is running and then re-applies it
# (scripts/ci/refresh-runner.sh). The one root step this account may start; set up by
# `sudo bash scripts/ci/install-pi-runner.sh` (install or --refresh). --no-block: never waits here.
if changed '^scripts/ci/' && systemctl cat gsbot-ci-runner.service >/dev/null 2>&1; then
  if $SUDO systemctl start --no-block gsbot-ci-refresh.service 2>/dev/null; then
    DONE+=("test runner refresh started (it waits for a running test to finish)")
  else
    DONE+=("⚠️ test runner not refreshed: once on the Pi, run sudo bash scripts/ci/install-pi-runner.sh --refresh (after that it's automatic)")
  fi
fi

# 5) Kometa collections
if changed '^config/kometa/libraries\.yml$' && [[ -f /mnt/HDD/appdata/kometa/config.yml ]]; then
  bash "$DIR/config/kometa/apply-config.sh" && DONE+=("Kometa config applied") \
    || DONE+=("⚠️ Kometa config NOT applied (see: journalctl -u pi-github-webhook -n 50)")
fi

# 6) bot restart last, so the message below comes from the new bot's token check.
# Skipped when the bot already runs this code: you pulled by hand (/fix → Update, git pull) and
# restarted it after that, so HEAD reached this commit before the bot's last start.
bot_runs_head() {   # bot_runs_head [service] (default: the Telegram bot)
  local svc="${1:-$SERVICE}" started moved
  systemctl is-active --quiet "$svc" 2>/dev/null || return 1
  started=$(systemctl show "$svc" -p ActiveEnterTimestamp --value 2>/dev/null || true)
  started=$(date -d "$started" +%s 2>/dev/null) || return 1
  moved=$(git reflog show -1 --date=unix --format='%gd' HEAD 2>/dev/null | tr -dc '0-9')   # HEAD@{<when>}
  [[ -n "$moved" && "$started" -gt "$moved" ]]
}
if code_changed scripts/gsbot; then
  # checked either way: a bot restarted by hand on the new code can crash just the same; a
  # restart that failed because the new code won't start leaves the bot down (rolled back); one
  # that failed on sudo leaves the old bot running (passes)
  CHECK_BOT=1
  if bot_runs_head; then
    log "bot was restarted after HEAD reached ${NEW:0:7}: not restarting it again"
    DONE+=("bot already on the new code (restarted by hand)")
  else
    if $SUDO systemctl restart "$SERVICE"; then DONE+=("bot restarted")
    else DONE+=("⚠️ couldn't restart the bot (sudo rule missing?): use /fix → Restart"); fi
  fi
fi

# 6a) WhatsApp translator bot (whatsapp-bot/, its own systemd service from whatsapp-bot/install.sh):
# when its files changed, npm install if package files changed, check the JS parses, restart it.
# Nothing here rolls the repo back: if a step fails, the running bot keeps its old code and you're told.
WA_SERVICE="${WHATSAPP_SERVICE:-whatsapp-bot}"
WA_DIR="$DIR/whatsapp-bot"
if code_changed whatsapp-bot && systemctl cat "$WA_SERVICE" >/dev/null 2>&1; then
  wa_ok=1
  if changed '^whatsapp-bot/package(-lock)?\.json$'; then
    log "whatsapp-bot: package files changed, running npm install"
    if ! out=$(cd "$WA_DIR" && PUPPETEER_SKIP_DOWNLOAD=true timeout 900 \
                 npm install --omit=dev --no-audit --no-fund 2>&1); then
      log "whatsapp-bot: npm install failed: $(tail -c 500 <<<"$out")"
      DONE+=("⚠️ WhatsApp bot NOT restarted: npm install failed (run whatsapp-bot/install.sh by hand)")
      wa_ok=0
    fi
  fi
  if ((wa_ok)) && command -v node >/dev/null; then
    for f in "$WA_DIR"/*.js; do
      [[ -f "$f" ]] || continue
      if ! out=$(node --check "$f" 2>&1); then
        log "whatsapp-bot: $(basename "$f") doesn't parse: $(tail -c 400 <<<"$out")"
        DONE+=("⚠️ WhatsApp bot NOT restarted: $(basename "$f") has a syntax error (old code keeps running)")
        wa_ok=0; break
      fi
    done
  fi
  if ((wa_ok)); then
    if bot_runs_head "$WA_SERVICE"; then
      DONE+=("WhatsApp bot already on the new code (restarted by hand)")
    elif $SUDO systemctl restart "$WA_SERVICE"; then
      # Restart=always hides a crash on start; give it a moment, then look
      sleep "${WHATSAPP_RESTART_WAIT:-20}"
      if systemctl is-active --quiet "$WA_SERVICE" \
         && [[ "$(systemctl show "$WA_SERVICE" -p NRestarts --value 2>/dev/null)" =~ ^0?$ ]]; then
        DONE+=("WhatsApp bot restarted")
      else
        DONE+=("⚠️ WhatsApp bot restarted but keeps crashing: journalctl -u $WA_SERVICE -n 50")
      fi
    else
      DONE+=("⚠️ couldn't restart the WhatsApp bot (sudo rule missing? run whatsapp-bot/install.sh once): sudo systemctl restart $WA_SERVICE")
    fi
  fi
fi

# 6b) health check: what ran before must still run (scripts/deploy_health.py); if not, go back
# to the commit that ran before and say so. Pi-hole has its own test and DNS check above.
health_gate

# 6c) Pi-hole check (scripts/pihole_check.py): it answers, blocks an ad domain, every list in
# config/pihole/adlists.txt is loaded. Skipped when step 4 already reports Pi-hole down or retrying.
[[ -n "$PIHOLE_DOWN" || $PIHOLE == retry ]] || pihole_gate

# 6d) Pi-hole lookup speed: times a cached and a new lookup; a slowdown only alerts
[[ -n "$PIHOLE_DOWN" || $PIHOLE == retry ]] || pihole_speed

# a Pi-hole update that couldn't be tested now (not a failed test): everything else is applied,
# NEW isn't marked applied, so the next run tries again
[[ -z "$PIHOLE_DOWN" ]] || fail "$PIHOLE_DOWN"
[[ $PIHOLE != retry ]] || fail "Pi-hole not updated yet: $PIHOLE_WHY. Everything else is applied; it retries by itself."

# 7) report
echo "$NEW" > "$APPLIED_FILE" 2>/dev/null || true
rm -f "$STATE_DIR"/pi-deploy-before-*.json   # this update is done: its snapshot is no longer needed
# the last commit that was applied and didn't fail the health check (kept across reboots); not one
# the Pi was too busy to check. For DORA that one still counts as deployed: nothing showed it failed
[[ -n "$HEALTH_FAILED$HEALTH_UNSURE" ]] || echo "$NEW" > "$GOOD_FILE" 2>/dev/null || true
recovered
# a deploy whose health check failed but that nothing rolled back (report mode, no snapshot) is a
# change failure too, not one that went through
if [[ -n "$HEALTH_FAILED" ]]; then dora record --result unhealthy --old "$OLD" --new "$NEW"
else dora record --result ok --old "$OLD" --new "$NEW"; fi
# The bot posts a "what's new" summary from this file (scripts/gsbot/deploynews.py);
# if the bot isn't running, the short message below goes out instead.
SUMMARY_OK=0
if python3 - "$OLD" "$NEW" "$BOT/deploy_state.json" "${DONE[@]}" <<'PY'
import json, sys, time
old, new, path, *done = sys.argv[1:]
with open(path + ".tmp", "w") as f:
    json.dump({"old": old, "new": new, "done": done, "ts": time.time()}, f)
import os; os.chmod(path + ".tmp", 0o664); os.replace(path + ".tmp", path)
PY
then
  systemctl is-active --quiet "$SERVICE" 2>/dev/null && SUMMARY_OK=1
fi
if [[ $SUMMARY_OK -eq 0 ]]; then
  SUBJECTS=$(git log --format='• %s' "$OLD..$NEW" | grep -v '^• Merge' | head -8)
  notify "🚀 Pi updated ${OLD:0:7} → ${NEW:0:7}
${SUBJECTS}
$( ((${#DONE[@]})) && printf '✔ %s\n' "${DONE[@]}" || echo '✔ nothing to restart')"
fi
log "done: ${DONE[*]:-nothing to restart}"
