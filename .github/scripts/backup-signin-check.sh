#!/usr/bin/env bash
# Sign-in check for the Pi's backup reviewers (Codex and Claude Code on the gate runner). Called by
# ai-review-gate.sh each time it falls back to them for a commit. When one is installed but its sign-in
# has lapsed, it sends one Telegram message with the command that signs it in again, and stays quiet
# about that reviewer for SIGNIN_ALERT_HOURS (24) or until it's seen working again, whichever comes first:
# a lapse its status showed clears once the status is fine; one only a run showed, once a run gets an answer.
# A reviewer that isn't installed, or is turned off (CLAUDE_BACKUP=off), is left alone.
#
# Usage: backup-signin-check.sh [--lapsed codex|claude]... [--ran codex|claude]...
#   --lapsed NAME: the review run itself found NAME's sign-in expired (its status can still say signed in)
#   --ran NAME:    NAME's review run got an answer from the CLI, so its sign-in works
# Env:  optional TELEGRAM_BOT_TOKEN TELEGRAM_CHAT_ID PR PR_URL CODEX_BIN CLAUDE_BIN CLAUDE_BACKUP
#       SIGNIN_ALERT_DIR (default ~/.cache/gate-signin-alerts, kept on the Pi between gate runs)
#       SIGNIN_ALERT_HOURS (default 24)
# Always exits 0: a missed alert never holds a PR.
set -uo pipefail

DIR="${SIGNIN_ALERT_DIR:-$HOME/.cache/gate-signin-alerts}"
HOURS="${SIGNIN_ALERT_HOURS:-24}"
lapsed_flags=" "; ran_flags=" "
while [ $# -gt 0 ]; do
  case "$1" in
    --lapsed) lapsed_flags+="${2:-} "; shift 2 ;;
    --ran) ran_flags+="${2:-} "; shift 2 ;;
    *) shift ;;
  esac
done

# the CLI only ever sees the plan's sign-in: no key, no other endpoint (as in claude-backup-review.sh)
cli() { env -u ANTHROPIC_API_KEY -u ANTHROPIC_AUTH_TOKEN -u ANTHROPIC_BASE_URL -u CLAUDE_CODE_USE_BEDROCK \
            -u CLAUDE_CODE_USE_VERTEX "$@"; }

find_bin() {   # find_bin <name> <override>: the CLI the review scripts would use, or ""
  local c
  if [ -n "$2" ]; then [ -x "$2" ] && printf '%s' "$2"; return 0; fi
  for c in "$(command -v "$1" 2>/dev/null)" "$HOME/.local/bin/$1" "$HOME/.npm-global/bin/$1"; do
    [ -n "$c" ] && [ -x "$c" ] && { printf '%s' "$c"; return 0; }
  done
}

telegram() {
  if [ -z "${TELEGRAM_BOT_TOKEN:-}" ] || [ -z "${TELEGRAM_CHAT_ID:-}" ]; then
    echo "Telegram secrets not set; no sign-in alert sent."; return 1
  fi
  curl -sS --fail -o /dev/null --max-time 20 \
    "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
    --data-urlencode "chat_id=${TELEGRAM_CHAT_ID}" \
    --data-urlencode "text=$1" \
    --data-urlencode "disable_web_page_preview=true" \
    || { echo "::warning::Telegram sign-in alert failed"; return 1; }
}

alert() {   # alert <name> <who> <install script> <how it was seen> <status|run>
  local state="$DIR/$1"
  if [ -n "$(find "$state" -mmin "-$(( HOURS * 60 ))" 2>/dev/null)" ]; then
    echo "$2's sign-in has lapsed; already alerted within ${HOURS} h."
    return 0
  fi
  echo "$2's sign-in has lapsed ($4); sending a Telegram alert."
  telegram "🔑 $2 is signed out, so the PR review gate can't use it as a backup reviewer ($4).
To sign it in again, run on the Pi:
sudo bash ~/homelab-as-code/scripts/ci/$3
(add --status to that line to check it)${PR:+
Seen on PR #$PR${PR_URL:+: $PR_URL}}
I won't repeat this for ${HOURS} hours unless it's fixed and lapses again." \
    && { mkdir -p "$DIR" && printf '%s\n' "$5" > "$state"; } || true
}

signed_ok() {   # signed_ok <name>: its status is fine; a later lapse alerts at once if it's seen working again
  local state="$DIR/$1"
  [ -e "$state" ] || return 0
  # a lapse only a run showed (status still fine) is over only once a run gets an answer
  if [ "$(cat "$state" 2>/dev/null)" != run ] || [[ "$ran_flags" == *" $1 "* ]]; then rm -f "$state"; fi
}

# ---- Codex on the Pi -------------------------------------------------------------------------
codex=$(find_bin codex "${CODEX_BIN:-}")
if [ -n "$codex" ]; then
  if ! "$codex" login status >/dev/null 2>&1; then
    alert codex "Codex on the Pi" install-gate-codex.sh "its status says it isn't signed in" status
  elif [[ "$lapsed_flags" == *" codex "* ]]; then
    alert codex "Codex on the Pi" install-gate-codex.sh "its review failed with a sign-in error" run
  else
    signed_ok codex
  fi
fi

# ---- Claude Code on the Pi -------------------------------------------------------------------
if [ "${CLAUDE_BACKUP:-on}" != off ]; then
  claude=$(find_bin claude "${CLAUDE_BIN:-}")
  if [ -n "$claude" ]; then
    if ! cli "$claude" auth status --json 2>/dev/null | jq -e '.loggedIn == true' >/dev/null 2>&1; then
      alert claude "Claude Code on the Pi" install-gate-claude.sh "its status says it isn't signed in" status
    elif [[ "$lapsed_flags" == *" claude "* ]]; then
      alert claude "Claude Code on the Pi" install-gate-claude.sh "its review failed with a sign-in error" run
    else
      signed_ok claude
    fi
  fi
fi
exit 0
