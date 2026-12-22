#!/usr/bin/env bash
# ==============================================================================
#  install-codex.sh — OpenAI Codex CLI on the Pi, for the bot's /codex (/co)
#
#    bash scripts/gsbot/install-codex.sh            install (or update) + log in
#    bash scripts/gsbot/install-codex.sh --api-key  log in with an OpenAI API key instead
#
#  Run it as the user the bot runs as (not with sudo): the login is saved in that
#  user's ~/.codex, which the bot then uses. Asks for sudo only to install Node.js.
#  Afterwards: /fix → Restart in Telegram, then /co status.
# ==============================================================================
set -euo pipefail
[[ $EUID -ne 0 ]] || { echo "Run as the bot's user, not with sudo."; exit 1; }
PREFIX="$HOME/.local"
export PATH="$PREFIX/bin:$PATH"

say() { echo -e "\033[1;36m▸\033[0m $*"; }
ok()  { echo -e "\033[0;32m✔\033[0m $*"; }

# 1) Node.js (the Codex CLI ships through npm; it needs Node 16+)
if ! command -v npm >/dev/null || [[ "$(node -v 2>/dev/null | tr -dc '0-9.' | cut -d. -f1)" -lt 16 ]]; then
  say "installing Node.js + npm (sudo)"
  sudo apt-get update -qq && sudo apt-get install -y nodejs npm
fi
ok "node $(node -v)"

# 2) the Codex CLI into ~/.local (no sudo; the npm package includes the ARM64 build)
say "installing / updating @openai/codex into $PREFIX"
npm install -g --prefix "$PREFIX" --no-audit --no-fund @openai/codex >/dev/null
ok "$("$PREFIX/bin/codex" --version)  →  $PREFIX/bin/codex"

# 3) log in
if "$PREFIX/bin/codex" login status >/dev/null 2>&1; then
  ok "already logged in: $("$PREFIX/bin/codex" login status 2>&1 | head -1)"
elif [[ "${1:-}" == "--api-key" ]]; then
  read -r -s -p "OpenAI API key (hidden): " key; echo
  printf '%s' "$key" | "$PREFIX/bin/codex" login --with-api-key
  ok "logged in with an API key (billed per token; /usage shows no plan limits then)"
else
  say "log in with your ChatGPT account (Plus / Pro / Team): open the link it shows on any device and type the code"
  "$PREFIX/bin/codex" login --device-auth
fi

echo
ok "Codex is ready. In Telegram: /fix → Restart, then /co status, /co <task>, /usage"
