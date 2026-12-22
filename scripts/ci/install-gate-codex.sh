#!/usr/bin/env bash
# ==============================================================================
#  install-gate-codex.sh: the Codex CLI for the Pi's gate runner (user ghgate), so the AI review gate
#  can have Codex review a PR on the Pi when Codex's GitHub review is at its usage limit
#  (.github/scripts/codex-backup-review.sh). No API key: you sign in with your ChatGPT account, and the
#  reviews use your plan's general Codex allowance (Codex's GitHub reviews have a separate one).
#
#  Usage (on the Pi, from the repo folder, after scripts/ci/install-pi-gate-runner.sh):
#      sudo bash scripts/ci/install-gate-codex.sh            install / update, then sign in if needed
#      sudo bash scripts/ci/install-gate-codex.sh --status   version and sign-in state
#      sudo bash scripts/ci/install-gate-codex.sh --remove   sign out and uninstall
#
#  Sign-in: it shows a link and a code; open the link on your phone or PC and type the code.
#  The sign-in is kept in /home/ghgate/.codex, which only ghgate (and root) can read; the gate
#  runner's jobs only run main's own workflows (see install-pi-gate-runner.sh). This is a separate
#  sign-in from the bot's /co, so signing out of one leaves the other.
#  Turn the backup off without uninstalling: repo variable CODEX_BACKUP=off.
# ==============================================================================
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Run with sudo: sudo bash $0"; exit 1; }
RUSER=ghgate
RHOME=/home/$RUSER
PREFIX=$RHOME/.local
CODEX=$PREFIX/bin/codex
MODE=install
for a in "$@"; do
  case "$a" in
    --status) MODE=status ;;
    --remove) MODE=remove ;;
    -h|--help) sed -n '2,19p' "$0"; exit 0 ;;
    *) echo "unknown option: $a"; exit 2 ;;
  esac
done

id $RUSER >/dev/null 2>&1 || { echo "✘ no $RUSER user: install the gate runner first (sudo bash scripts/ci/install-pi-gate-runner.sh)"; exit 1; }
as_gate() { runuser -u $RUSER -- env HOME="$RHOME" PATH="$PREFIX/bin:/usr/local/bin:/usr/bin:/bin" "$@"; }

if [[ $MODE == status ]]; then
  [[ -x $CODEX ]] || { echo "✘ Codex isn't installed for $RUSER"; exit 1; }
  echo "✔ $(as_gate "$CODEX" --version)"
  as_gate "$CODEX" login status || { echo "✘ not signed in: sudo bash $0"; exit 1; }
  exit 0
fi

if [[ $MODE == remove ]]; then
  [[ -x $CODEX ]] && as_gate "$CODEX" logout || true
  as_gate npm uninstall -g --prefix "$PREFIX" @openai/codex >/dev/null 2>&1 || true
  echo "✔ Codex signed out and removed for $RUSER (the gate hands limit-hit PRs to you again)"
  exit 0
fi

# 1) Node.js (Codex ships through npm). The bot's install-codex.sh may already have installed it.
if ! command -v npm >/dev/null || [[ "$(node -v 2>/dev/null | tr -dc '0-9.' | cut -d. -f1)" -lt 16 ]]; then
  echo "▸ installing Node.js + npm"
  apt-get update -qq && apt-get install -y -qq nodejs npm >/dev/null
fi
echo "✔ node $(node -v)"

# 2) the CLI into ghgate's own home (its runner can't read any other home folder)
echo "▸ installing / updating @openai/codex for $RUSER"
as_gate npm install -g --prefix "$PREFIX" --no-audit --no-fund @openai/codex >/dev/null
echo "✔ $(as_gate "$CODEX" --version)  →  $CODEX"

# 3) sign in with your ChatGPT account
if as_gate "$CODEX" login status >/dev/null 2>&1; then
  echo "✔ already signed in: $(as_gate "$CODEX" login status 2>&1 | head -1)"
else
  echo "▸ sign in with your ChatGPT account: open the link below on any device and type the code"
  as_gate "$CODEX" login --device-auth
  as_gate "$CODEX" login status >/dev/null 2>&1 || { echo "✘ sign-in didn't finish; run this again"; exit 1; }
  echo "✔ signed in"
fi
chmod 700 "$RHOME/.codex" 2>/dev/null || true

echo
echo "✔ Done. When Codex's GitHub review is at its limit, the gate now has Codex review the PR on the Pi."
echo "  Check any time: sudo bash $0 --status"
