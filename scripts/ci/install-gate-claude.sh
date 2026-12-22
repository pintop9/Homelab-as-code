#!/usr/bin/env bash
# ==============================================================================
#  install-gate-claude.sh: Claude Code for the Pi's gate runner (user ghgate), so the AI review gate
#  can have Claude review a PR on the Pi when Codex can't, neither on GitHub nor on the Pi (both at
#  their usage limits). See .github/scripts/claude-backup-review.sh.
#  No API key: you sign in with your Claude account, and the reviews use your Claude plan's allowance
#  (the same one the bot's /claude uses). The review script removes any API key from its environment.
#
#  Usage (on the Pi, from the repo folder, after scripts/ci/install-pi-gate-runner.sh):
#      sudo bash scripts/ci/install-gate-claude.sh            install / update, then sign in if needed
#      sudo bash scripts/ci/install-gate-claude.sh --status   version and sign-in state
#      sudo bash scripts/ci/install-gate-claude.sh --remove   sign out and uninstall
#
#  Sign-in: it shows a link; open it on your phone or PC, approve, and paste the code it gives you back
#  here. The sign-in is kept in /home/ghgate/.claude, which only ghgate (and root) can read; the gate
#  runner's jobs only run main's own workflows (see install-pi-gate-runner.sh). This is a separate
#  sign-in from the bot's /claude, so signing out of one leaves the other.
#  Turn this step off without uninstalling: repo variable CLAUDE_BACKUP=off.
# ==============================================================================
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Run with sudo: sudo bash $0"; exit 1; }

RUSER=ghgate
RHOME=/home/$RUSER
PREFIX=$RHOME/.local
CLAUDE=$PREFIX/bin/claude
MODE=install
for a in "$@"; do
  case "$a" in
    --status) MODE=status ;;
    --remove) MODE=remove ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    *) echo "unknown option: $a"; exit 2 ;;
  esac
done

id $RUSER >/dev/null 2>&1 || { echo "✘ no $RUSER user: install the gate runner first (sudo bash scripts/ci/install-pi-gate-runner.sh)"; exit 1; }
# no API key ever reaches the CLI here: it signs in with the Claude plan only
as_gate() { runuser -u $RUSER -- env -u ANTHROPIC_API_KEY -u ANTHROPIC_AUTH_TOKEN HOME="$RHOME" \
              PATH="$PREFIX/bin:/usr/local/bin:/usr/bin:/bin" "$@"; }
signed_in() { as_gate "$CLAUDE" auth status --json 2>/dev/null | grep -q '"loggedIn": *true'; }

if [[ $MODE == status ]]; then
  [[ -x $CLAUDE ]] || { echo "✘ Claude Code isn't installed for $RUSER"; exit 1; }
  echo "✔ $(as_gate "$CLAUDE" --version)"
  signed_in || { echo "✘ not signed in: sudo bash $0"; exit 1; }
  echo "✔ signed in: $(as_gate "$CLAUDE" auth status --text 2>/dev/null | head -3 | paste -sd' ')"
  exit 0
fi

if [[ $MODE == remove ]]; then
  [[ -x $CLAUDE ]] && as_gate "$CLAUDE" auth logout || true
  as_gate npm uninstall -g --prefix "$PREFIX" @anthropic-ai/claude-code >/dev/null 2>&1 || true
  echo "✔ Claude Code signed out and removed for $RUSER (the gate hands PRs Codex can't review to you again)"
  exit 0
fi

# 1) Node.js (Claude Code ships through npm). The Codex step or the bot may already have installed it.
if ! command -v npm >/dev/null || [[ "$(node -v 2>/dev/null | tr -dc '0-9.' | cut -d. -f1)" -lt 18 ]]; then
  echo "▸ installing Node.js + npm"
  apt-get update -qq && apt-get install -y -qq nodejs npm >/dev/null
fi
echo "✔ node $(node -v)"

# 2) the CLI into ghgate's own home (its runner can't read any other home folder)
echo "▸ installing / updating @anthropic-ai/claude-code for $RUSER"
as_gate npm install -g --prefix "$PREFIX" --no-audit --no-fund @anthropic-ai/claude-code >/dev/null
echo "✔ $(as_gate "$CLAUDE" --version)  →  $CLAUDE"

# 3) sign in with your Claude account (the plan, not the API console)
if signed_in; then
  echo "✔ already signed in"
else
  echo "▸ sign in with your Claude account: open the link below on any device, approve, then paste the code here"
  as_gate "$CLAUDE" auth login --claudeai
  signed_in || { echo "✘ sign-in didn't finish; run this again"; exit 1; }
  echo "✔ signed in"
fi
chmod 700 "$RHOME/.claude" 2>/dev/null || true

echo
echo "✔ Done. When Codex can't review a PR on GitHub or on the Pi, the gate now has Claude review it on the Pi."
echo "  Check any time: sudo bash $0 --status"
