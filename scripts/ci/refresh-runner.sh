#!/usr/bin/env bash
# ==============================================================================
#  refresh-runner.sh: the automatic `install-pi-runner.sh --refresh` after a merge
#
#  Run by root as gsbot-ci-refresh.service (written by install-pi-runner.sh). scripts/pi-deploy.sh
#  starts that service, and may start nothing else as root, when a merge changes scripts/ci/.
#    1. waits until the runner has no job, so a running test is never cancelled
#       (up to RUNNER_IDLE_WAIT seconds, 40 min; a job is capped at 15)
#    2. stops the runner, so no job starts halfway through the refresh
#    3. runs install-pi-runner.sh --refresh, which re-applies the lockdown and starts it again
#    4. tells you on Telegram how it went (with the bot's own .env, like pi-deploy.sh)
#  A failed refresh starts the runner again on its old setup.
#
#  Env (set by the unit only): RUNNER_IDLE_WAIT (2400), RUNNER_IDLE_STEP (10),
#  RUNNER_INSTALLER (default: install-pi-runner.sh next to this file)
# ==============================================================================
set -uo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$DIR/../.." && pwd)"
RUSER=ghrunner
UNIT=gsbot-ci-runner.service
WAIT="${RUNNER_IDLE_WAIT:-2400}"
STEP="${RUNNER_IDLE_STEP:-10}"
INSTALLER="${RUNNER_INSTALLER:-$DIR/install-pi-runner.sh}"
[[ "$WAIT" =~ ^[0-9]+$ ]] || WAIT=2400
[[ "$STEP" =~ ^[0-9]+$ && "$STEP" -gt 0 ]] || STEP=10   # 0 would never end the wait
ENV_FILE="${RUNNER_NOTIFY_ENV:-$ROOT/scripts/gsbot/.env}"

notify() {   # Telegram message to the owner, using the bot's own .env
  [[ -f "$ENV_FILE" ]] || return 0
  local token chat
  token=$(grep -E '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | head -1 | cut -d= -f2- | tr -d '"'"'"' \r')
  chat=$(grep -E '^TELEGRAM_ALLOWED_USER_ID=' "$ENV_FILE" | head -1 | cut -d= -f2- | tr -d '"'"'"' \r')
  [[ -n "$token" && -n "$chat" ]] || return 0
  curl -s -m 15 "https://api.telegram.org/bot${token}/sendMessage" \
    --data-urlencode "chat_id=${chat}" --data-urlencode "text=$1" >/dev/null || true
}

# A job is running while the runner has a Runner.Worker process (one per job), or while a
# Pi-hole test it asked for is still running (a oneshot unit shows "activating" while it runs)
busy() {
  pgrep -u "$RUSER" -f 'Runner\.Worker' >/dev/null 2>&1 && return 0
  systemctl list-units --type=service --state=active,activating --no-legend --plain 'pihole-ci-test@*.service' 2>/dev/null | grep -q .
}

waited=0
if busy; then echo "▸ a test is running on the Pi runner; waiting for it to finish (up to $((WAIT / 60)) min)"; fi
while busy && ((waited < WAIT)); do sleep "$STEP"; waited=$((waited + STEP)); done
note=""
if busy; then note=" A test was still running after $((WAIT / 60)) min, so it was cancelled; re-run it from the PR."
elif ((waited > 0)); then echo "▸ runner idle after ${waited}s"; fi

systemctl stop "$UNIT" 2>/dev/null || true
if out=$(bash "$INSTALLER" --refresh 2>&1); then
  printf '%s\n' "$out"
  notify "🧪 Pi test runner refreshed after the merge.$note"
else
  rc=$?
  printf '%s\n' "$out"
  systemctl start "$UNIT" 2>/dev/null || true
  notify "🧪❌ Pi test runner refresh failed (exit $rc): $(tail -n 3 <<<"$out")
The runner is back on its old setup. By hand: sudo bash $INSTALLER --refresh"
  exit "$rc"
fi
