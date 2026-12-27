#!/usr/bin/env bash
# ==============================================================================
#  healthchecks-ping.sh: tell Healthchecks.io the Pi is alive, and whether it works
#
#  Run every 5 minutes by healthchecks-ping.timer (scripts/install-healthchecks-ping.sh), as the
#  repo's owner, outside Docker. When the pings stop (the Pi is off, frozen, without power or
#  without internet), Healthchecks.io messages you: the one alert that can't come from the Pi.
#
#  A Pi that is on but serves nothing counts too. On 2026-12-25 the Pi kept pinging while Jellyfin
#  didn't open at home or from outside, so no alert came. Before each ping it opens Jellyfin's
#  /health on the Pi and from outside (out to Cloudflare and back in through the tunnel, the same
#  address the uplink exporter uses). While both answer, it sends the usual ping. When one hasn't
#  answered for HEALTHCHECKS_FAIL_AFTER runs in a row (about 15 minutes: Jellyfin needs about 10 to
#  start after a power cut), it sends <ping URL>/fail with what failed, and Healthchecks.io alerts
#  at once. The next run where both answer sends the usual ping again, which ends the alert.
#
#  Settings, in scripts/gsbot/.env (git-ignored):
#    HEALTHCHECKS_PING_URL=https://hc-ping.com/<your check's id>
#      Empty or missing: nothing is sent. The URL is never printed: anyone who has it can ping
#      your check and hide a real outage.
#    HEALTHCHECKS_APP_CHECKS=on      off = only "the Pi is on", as before
#    HEALTHCHECKS_FAIL_AFTER=3       runs in a row with a check failing before /fail (5 minutes apart)
#    JELLYFIN_URL                    Jellyfin's address (default http://127.0.0.1:8096), as for the bot
#  The outside address is UPLINK_PUBLIC_URL from the repo's .env, else docker-compose.yml's default;
#  "none" skips it.
# ==============================================================================
set -uo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${HEALTHCHECKS_ENV_FILE:-$REPO/scripts/gsbot/.env}"
ROOT_ENV="${HEALTHCHECKS_ROOT_ENV:-$REPO/.env}"
COMPOSE_FILE="${HEALTHCHECKS_COMPOSE_FILE:-$REPO/docker-compose.yml}"
STATE="${HEALTHCHECKS_STATE_FILE:-${XDG_STATE_HOME:-$HOME/.local/state}/healthchecks-ping-failures}"

setting() {   # setting <file> <NAME>: its last value, quotes and spaces dropped
  [[ -r $1 ]] || return 0
  { grep -E "^$2=" "$1" || true; } | tail -n 1 | cut -d= -f2- | tr -d '"'"'"' \r'
}

url=$(setting "$ENV_FILE" HEALTHCHECKS_PING_URL)
if [[ -z $url ]]; then
  echo "HEALTHCHECKS_PING_URL isn't set in scripts/gsbot/.env: nothing sent"
  exit 0
fi
if [[ ! $url =~ ^https://[^/[:space:]]+/[^[:space:]]+$ ]]; then
  echo "✘ HEALTHCHECKS_PING_URL must be the check's https:// ping URL (not shown here)"
  exit 2
fi
url=${url%/}

# --- does it work? Any 2xx or 3xx from Jellyfin's /health counts (it answers 503 while it starts).
failed=()
checks=$(setting "$ENV_FILE" HEALTHCHECKS_APP_CHECKS | tr '[:upper:]' '[:lower:]')
if [[ ! $checks =~ ^(off|false|no|0)$ ]]; then
  answers() { curl -fsS -m 10 -o /dev/null "$1" 2>/dev/null; }
  local_url=$(setting "$ENV_FILE" JELLYFIN_URL); local_url=${local_url:-http://127.0.0.1:8096}
  answers "${local_url%/}/health" || failed+=("Jellyfin doesn't answer on the Pi")
  public=$(setting "$ROOT_ENV" UPLINK_PUBLIC_URL)
  if [[ -z $public && -r $COMPOSE_FILE ]]; then
    public=$(sed -n 's/.*UPLINK_PUBLIC_URL:-\([^}]*\)}.*/\1/p' "$COMPOSE_FILE" | head -n 1)
  fi
  if [[ -n $public && $public != none ]]; then
    answers "$public" || failed+=("Jellyfin doesn't answer from outside (internet or Cloudflare tunnel)")
  fi
fi

count=0
if ((${#failed[@]})); then
  count=$(( $(tr -dc '0-9' < "$STATE" 2>/dev/null || true) + 1 ))
  mkdir -p "$(dirname "$STATE")" 2>/dev/null; echo "$count" > "$STATE" 2>/dev/null || true
else
  rm -f "$STATE" 2>/dev/null || true
fi
after=$(setting "$ENV_FILE" HEALTHCHECKS_FAIL_AFTER)
[[ $after =~ ^[1-9][0-9]*$ ]] || after=3

target=$url; what="ping"; body="ok"
if ((${#failed[@]})); then
  for f in "${failed[@]}"; do echo "⚠ $f ($count of $after runs in a row)"; done
  if ((count >= after)); then
    target="$url/fail"; what="failure report"
    body=$(printf '%s\n' "${failed[@]}")
  fi
fi

# Retries cover a short network blip; curl's own errors stay quiet because they can repeat the URL.
if curl -fsS -m 10 --retry 3 --retry-delay 5 --retry-max-time 60 -o /dev/null --data-raw "$body" "$target" 2>/dev/null; then
  echo "✔ $what sent to Healthchecks.io"
else
  # Not a failed unit: while the internet is down this fails every time, and Healthchecks.io
  # already tells you about it. Only the journal keeps a line.
  echo "⚠ couldn't reach Healthchecks.io (no internet?): it will alert if this keeps up"
fi
exit 0
