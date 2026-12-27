# shellcheck shell=bash
# ==============================================================================
#  roles.sh — what each machine runs. Sourced by install.sh and pi-deploy.sh.
#
#  A machine has one or more ROLES, stored in <repo>/.env (git-ignored):
#    PI_ROLES=agent,dns                       what install.sh set up here
#    COMPOSE_PROFILES=dns                     the compose profiles those roles need
#  docker compose reads COMPOSE_PROFILES from .env by itself, so plain
#  `docker compose up -d` in the repo starts exactly this machine's containers.
# ==============================================================================

# id | title | compose profiles | needs roles | description
ROLE_TABLE=(
  "agent|Agent (watchman)|||Telegram bot gsbot + auto-update from GitHub: monitoring, alerts, /fix, /claude. Systemd, no containers."
  "ai-agent|AI agent Hermes|||Hermes IT agent on kagent/minikube with Ollama (hermes/). For a PC with Docker, 12 GB+ RAM."
  "media-server|Media server|media||Plex, Jellyfin, Kometa. Optional: Jellyfin from anywhere via Cloudflare Tunnel."
  "downloader|Media downloader|downloader|vpn|qBittorrent, Sonarr, Radarr, Bazarr, Jackett, FlareSolverr. Always behind the VPN."
  "vpn|VPN|vpn||Gluetun: Surfshark or ~30 other providers. Downloads and searches go through it, kill switch built in."
  "dns|DNS ad blocker|dns||Pi-hole for the whole house (not behind the VPN)."
  "ai-memory|Hermes memory DB|hermes||Postgres + pgvector (kagent-db) for Hermes's chats and memory, on an always-on machine. Port 5432, password required."
  "monitoring|Monitoring (Grafana)|monitoring||Grafana on :3000 with VictoriaMetrics: CPU, memory, temperature, disks and each container, 90 days. About 250 MB."
)
ALL_ROLES="agent,ai-agent,media-server,downloader,vpn,dns,ai-memory,monitoring"
LEGACY_ROLES="agent,media-server,downloader,vpn,dns"   # what a machine set up before roles existed runs

role_field() {   # role_field <id> <n>: 2=title 3=profiles 4=needs 5=description
  local r
  for r in "${ROLE_TABLE[@]}"; do
    [[ "${r%%|*}" == "$1" ]] && { cut -d'|' -f"$2" <<<"$r"; return 0; }
  done
  return 1
}

valid_role() { role_field "$1" 2 >/dev/null; }

# add required roles (downloader → vpn), keep the table's order, drop duplicates
resolve_roles() {
  local in=",$1," r need out=""
  for r in ${1//,/ }; do
    need=$(role_field "$r" 4 2>/dev/null || true)
    [[ -n "$need" && "$in" != *",$need,"* ]] && in+="$need,"
  done
  for r in ${ALL_ROLES//,/ }; do [[ "$in" == *",$r,"* ]] && out+="${out:+,}$r"; done
  echo "$out"
}

# roles (+ "remote" if Jellyfin from anywhere is on) → COMPOSE_PROFILES
roles_to_profiles() {   # roles_to_profiles <roles> <remote:yes|no>
  local r p out=""
  for r in ${1//,/ }; do
    p=$(role_field "$r" 3 2>/dev/null || true)
    [[ -n "$p" ]] && out+="${out:+,}$p"
  done
  [[ "$2" == "yes" && ",$1," == *",media-server,"* ]] && out+="${out:+,}remote"
  echo "$out"
}

keep_addons() {   # keep_addons <new profiles> <old profiles> <roles>
  # Add-ons that their own setup script turns on (watchsync/setup.sh) stay on when the
  # roles are worked out again, as long as the role they need is still there.
  local out="$1"
  if [[ ",$2," == *",watchsync,"* && ",$3," == *",media-server,"* && ",$out," != *",watchsync,"* ]]; then
    out+="${out:+,}watchsync"
  fi
  echo "$out"
}

env_get() {   # env_get <file> <KEY>
  [[ -f "$1" ]] || return 0
  { grep -E "^$2=" "$1" || true; } | tail -1 | cut -d= -f2- | tr -d '"'"'"' \r'
}

env_set() {   # env_set <file> <KEY> <value>: replace the line, or add it
  local f="$1" k="$2" v="$3"
  touch "$f"
  if grep -qE "^$k=" "$f"; then
    sed -i "s|^$k=.*|$k=$v|" "$f"
  else
    printf '%s=%s\n' "$k" "$v" >> "$f"
  fi
}
