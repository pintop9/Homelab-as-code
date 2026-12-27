#!/usr/bin/env bash
# ==============================================================================
#  install.sh — choose what this machine does, and set it up
#
#    ./install.sh                         menu: tick one or more roles
#    ./install.sh --roles media-server,downloader [--remote yes|no] [--yes]
#    ./install.sh --list                  the roles
#    ./install.sh --show                  this machine's roles
#    ./install.sh --dry-run …             only print what it would do
#
#  Roles (scripts/roles.sh):
#    agent         Telegram bot gsbot + auto-update (systemd)        — usually the Pi
#    ai-agent      Hermes IT agent on kagent/minikube + Ollama        — a PC
#    media-server  Plex, Jellyfin, Kometa (+ Cloudflare Tunnel)       — compose profile media (+ remote)
#    downloader    qBittorrent, *arr, Jackett, FlareSolverr           — profile downloader (needs vpn)
#    vpn           Gluetun                                            — profile vpn
#    dns           Pi-hole                                            — profile dns
#    ai-memory     kagent-db: Postgres + pgvector, Hermes's memory    — profile hermes
#    monitoring    Grafana + VictoriaMetrics + node-exporter           — profile monitoring
#
#  Writes PI_ROLES and COMPOSE_PROFILES into .env next to docker-compose.yml, so a
#  plain `docker compose up -d` (and the auto-update) start exactly these roles.
#  Run it as your normal user; it asks for sudo only where needed. Safe to re-run.
# ==============================================================================
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$REPO"
# shellcheck source=scripts/roles.sh
source "$REPO/scripts/roles.sh"
ROOT_ENV="$REPO/.env"
BOT="$REPO/scripts/gsbot"

ROLES_ARG="" REMOTE_ARG="" YES=false DRY=false
while [[ $# -gt 0 ]]; do
  case "$1" in
    --roles) ROLES_ARG="${2:-}"; shift 2 ;;
    --roles=*) ROLES_ARG="${1#*=}"; shift ;;
    --remote) REMOTE_ARG="${2:-}"; shift 2 ;;
    --yes|-y) YES=true; shift ;;
    --dry-run) DRY=true; shift ;;
    --list)
      for r in "${ROLE_TABLE[@]}"; do IFS='|' read -r id t p n d <<<"$r"
        printf '  %-13s %-20s %s%s\n' "$id" "$t" "$d" "${n:+ (adds: $n)}"; done; exit 0 ;;
    --show)
      echo "PI_ROLES=$(env_get "$ROOT_ENV" PI_ROLES)"; echo "COMPOSE_PROFILES=$(env_get "$ROOT_ENV" COMPOSE_PROFILES)"; exit 0 ;;
    -h|--help) sed -n '2,24p' "$0"; exit 0 ;;
    *) echo "unknown option: $1 (see --help)"; exit 2 ;;
  esac
done

[[ $EUID -ne 0 ]] || { echo "Run as your normal user (not sudo): ./install.sh — it asks for sudo when needed."; exit 1; }

# ------------------------------------------------------------------ UI helpers
UI=text
if [[ -z "$ROLES_ARG" && -t 0 && -t 1 ]] && command -v whiptail >/dev/null; then UI=whiptail; fi
TITLE="homelab-as-code stack — roles"

say()  { echo -e "\033[1;36m▸\033[0m $*"; }
ok()   { echo -e "\033[0;32m✔\033[0m $*"; }
warn() { echo -e "\033[1;33m⚠\033[0m $*"; }
run()  { if $DRY; then echo "  [dry-run] $*"; else "$@"; fi; }   # a command + its arguments, no eval

ask_yes() {   # ask_yes "question" default(yes|no)
  $YES && return 0
  if [[ "$UI" == whiptail ]]; then
    local d=(); [[ "${2:-yes}" == no ]] && d=(--defaultno)
    whiptail --title "$TITLE" "${d[@]}" --yesno "$1" 12 74; return
  fi
  [[ -t 0 ]] || { [[ "${2:-yes}" == yes ]]; return; }
  local a; read -r -p "$1 [$([[ ${2:-yes} == yes ]] && echo Y/n || echo y/N)] " a
  [[ -z "$a" ]] && { [[ "${2:-yes}" == yes ]]; return; }
  [[ "$a" =~ ^[Yy] ]]
}

ask_text() {   # ask_text "question" default [secret]
  local v
  if [[ "$UI" == whiptail ]]; then
    if [[ "${3:-}" == secret ]]; then v=$(whiptail --title "$TITLE" --passwordbox "$1" 10 74 3>&1 1>&2 2>&3) || return 1
    else v=$(whiptail --title "$TITLE" --inputbox "$1" 10 74 "${2:-}" 3>&1 1>&2 2>&3) || return 1; fi
  else
    if [[ "${3:-}" == secret ]]; then read -r -s -p "$1: " v; echo >&2; else read -r -p "$1 [${2:-}]: " v; fi
    v=${v:-${2:-}}
  fi
  printf '%s' "$v"
}

info_box() { if [[ "$UI" == whiptail ]]; then whiptail --title "$TITLE" --msgbox "$1" 16 76; else echo -e "$1\n"; fi; }

# ------------------------------------------------------------------ 1) choose roles
# The compose model with every profile on: service → its profiles. Fails loudly on a broken file.
all_model() { COMPOSE_PROFILES='*' docker compose config --no-env-resolution --format json; }
# Profiles of this project's containers that run right now (installs from before PI_ROLES existed)
running_profiles() {
  # no Docker, or no access to its daemon (not in the docker group yet, or a CI user): nothing to read
  command -v docker >/dev/null && docker ps -q >/dev/null 2>&1 || return 0
  local model; model=$(all_model) || { echo "✘ docker compose can't read docker-compose.yml" >&2; exit 1; }
  docker ps --filter "label=com.docker.compose.project=$(python3 -c 'import json,sys; print(json.load(sys.stdin)["name"])' <<<"$model")" \
    --format '{{.Label "com.docker.compose.service"}}' | python3 -c '
import json, sys
svcs = json.loads(sys.argv[1])["services"]
out = sorted({p for s in sys.stdin.read().split() for p in (svcs.get(s, {}).get("profiles") or [])})
print(",".join(out))' "$model"
}
profiles_to_roles() {   # the roles whose profile is in <profiles>
  local r id p out=""
  for r in "${ROLE_TABLE[@]}"; do IFS='|' read -r id _ p _ <<<"$r"
    [[ -n "$p" && ",$1," == *",$p,"* ]] && out+="${out:+,}$id"; done
  echo "$out"
}
CURRENT=$(env_get "$ROOT_ENV" PI_ROLES)
OLD_PROFILES=$(env_get "$ROOT_ENV" COMPOSE_PROFILES)
if [[ -z "$CURRENT" ]]; then
  # nothing recorded yet: what runs now (plus profiles already in .env, e.g. remote) is the starting point
  RUNNING=$(running_profiles)
  for p in ${RUNNING//,/ }; do [[ ",$OLD_PROFILES," == *",$p,"* ]] || OLD_PROFILES+="${OLD_PROFILES:+,}$p"; done
  CURRENT=$(profiles_to_roles "$OLD_PROFILES")
  [[ -f scripts/gsbot/.env ]] && CURRENT+="${CURRENT:+,}agent"
fi
if [[ -n "$ROLES_ARG" ]]; then
  CHOSEN="$ROLES_ARG"
elif [[ "$UI" == whiptail ]]; then
  items=()
  for r in "${ROLE_TABLE[@]}"; do IFS='|' read -r id t p n d <<<"$r"
    on=OFF; [[ ",$CURRENT," == *",$id,"* ]] && on=ON
    items+=("$id" "$t — ${d%%.*}" "$on"); done
  CHOSEN=$(whiptail --title "$TITLE" --separate-output --checklist \
    "What should THIS machine do? (space = tick, enter = OK)\nNow: ${CURRENT:-nothing recorded}" 20 100 8 \
    "${items[@]}" 3>&1 1>&2 2>&3) || { echo "Cancelled, nothing changed."; exit 0; }
  CHOSEN=$(tr '\n' ',' <<<"$CHOSEN" | sed 's/,$//')
else
  echo "Roles:"; "$0" --list
  CHOSEN=$(ask_text "Roles for this machine, comma separated" "${CURRENT:-agent}")
fi
for r in ${CHOSEN//,/ }; do valid_role "$r" || { echo "✘ unknown role: $r (see --list)"; exit 2; }; done
ROLES=$(resolve_roles "$CHOSEN")
[[ -n "$ROLES" ]] || { echo "No role chosen, nothing changed."; exit 0; }
if [[ ",$ROLES," == *",vpn,"* && ",$CHOSEN," != *",vpn,"* ]]; then
  info_box "The media downloader always runs behind the VPN, so the VPN role was added too."
fi

has() { [[ ",$ROLES," == *",$1,"* ]]; }

REMOTE=no
if has media-server; then
  if [[ -n "$REMOTE_ARG" ]]; then REMOTE=$REMOTE_ARG
  else
    def=no; [[ ",$(env_get "$ROOT_ENV" COMPOSE_PROFILES)," == *",remote,"* || -f cloudflared/tunnel.env ]] && def=yes
    ask_yes "Jellyfin from anywhere through the Cloudflare Tunnel (README → \"Jellyfin from anywhere\")?" "$def" && REMOTE=yes
  fi
fi
PROFILES=$(keep_addons "$(roles_to_profiles "$ROLES" "$REMOTE")" "$OLD_PROFILES" "$ROLES")

summary="Roles: $ROLES\nContainers (compose profiles): ${PROFILES:-none}\n"
REMOVED=""
for p in ${OLD_PROFILES//,/ }; do [[ ",$PROFILES," == *",$p,"* ]] || REMOVED+="${REMOVED:+,}$p"; done
[[ -n "$REMOVED" ]] && summary+="\nNo longer here: $REMOVED (their containers are stopped and removed; settings and media stay)\n"
if [[ "$UI" == whiptail ]] && ! $YES; then
  whiptail --title "$TITLE" --yesno "$(echo -e "$summary")\nSet this machine up like this?" 14 80 || { echo "Cancelled, nothing changed."; exit 0; }
else
  echo -e "$summary"; $YES || ask_yes "Set this machine up like this?" yes || { echo "Cancelled."; exit 0; }
fi

# ------------------------------------------------------------------ 2) per-role setup
need_docker() {
  command -v docker >/dev/null && docker compose version >/dev/null 2>&1 && return 0
  warn "Docker (with the compose plugin) isn't installed."
  ask_yes "Install Docker now (official script from get.docker.com, needs sudo)?" yes || { echo "✘ needed for: $PROFILES"; exit 1; }
  run sh -c 'curl -fsSL https://get.docker.com | sudo sh'
  run sudo usermod -aG docker "$USER"
  warn "Log out and back in (docker group), then run ./install.sh again."; exit 0
}

setup_vpn() {
  [[ -f qbittorrent/vpn.env ]] && { ok "VPN settings: qbittorrent/vpn.env exists"; return; }
  say "VPN settings (qbittorrent/vpn.env, never committed)"
  if ask_yes "Surfshark over WireGuard? (No = copy the template and edit it for another provider)" yes; then
    local key country lan
    key=$(ask_text "Surfshark WireGuard PRIVATE key (Surfshark → VPN → Manual setup → Router → WireGuard)" "" secret) || exit 1
    country=$(ask_text "VPN country" "Netherlands") || exit 1
    lan=$(ip -4 route show scope link 2>/dev/null | awk '$1 ~ /\// && $1 !~ /^(172\.|169\.254)/ {print $1; exit}' || true)
    lan=$(ask_text "Your home network (so the VPN containers can still reach it)" "${lan:-192.168.1.0/24}") || exit 1
    $DRY && { echo "  [dry-run] write qbittorrent/vpn.env (surfshark, $country, $lan)"; return; }
    umask 077
    sed -e "s|^WIREGUARD_PRIVATE_KEY=.*|WIREGUARD_PRIVATE_KEY=$key|" \
        -e "s|^SERVER_COUNTRIES=.*|SERVER_COUNTRIES=$country|" \
        -e "s|^FIREWALL_OUTBOUND_SUBNETS=.*|FIREWALL_OUTBOUND_SUBNETS=$lan|" \
        qbittorrent/vpn.env.example > qbittorrent/vpn.env
    chmod 600 qbittorrent/vpn.env; umask 022
    ok "qbittorrent/vpn.env written (private)"
  else
    run install -m 600 qbittorrent/vpn.env.example qbittorrent/vpn.env
    # shellcheck disable=SC2086  # $EDITOR may carry its own arguments (code -w)
    run ${EDITOR:-nano} qbittorrent/vpn.env
  fi
}

setup_remote() {
  [[ -f cloudflared/tunnel.env ]] && { ok "Cloudflare Tunnel token: cloudflared/tunnel.env exists"; return; }
  say "Cloudflare Tunnel token (Zero Trust → Networks → Tunnels → your tunnel → the token after --token)"
  local tok; tok=$(ask_text "Tunnel token (stays in cloudflared/tunnel.env, never committed)" "" secret) || exit 1
  [[ -n "$tok" ]] || { warn "no token: Jellyfin from anywhere stays off"; PROFILES=${PROFILES/,remote/}; return; }
  $DRY && { echo "  [dry-run] write cloudflared/tunnel.env"; return; }
  umask 077; printf 'TUNNEL_TOKEN=%s\n' "$tok" > cloudflared/tunnel.env; chmod 600 cloudflared/tunnel.env; umask 022
  ok "cloudflared/tunnel.env written (private)"
}

setup_agent() {
  say "Agent: Telegram bot + auto-update"
  if [[ ! -f "$BOT/.env" ]]; then
    local tok uid
    tok=$(ask_text "Telegram bot token (from @BotFather)" "" secret) || exit 1
    uid=$(ask_text "Your Telegram user id (only you may use the bot; ask @userinfobot)" "") || exit 1
    if ! $DRY; then
      umask 077; cp "$BOT/.env.example" "$BOT/.env"
      env_set "$BOT/.env" TELEGRAM_BOT_TOKEN "$tok"; env_set "$BOT/.env" TELEGRAM_ALLOWED_USER_ID "$uid"
      chmod 600 "$BOT/.env"; umask 022
    fi
    ok "scripts/gsbot/.env created: the rest of the settings are optional (see .env.example)"
  else
    ok "bot settings: scripts/gsbot/.env exists"
  fi
  if [[ ! -x "$BOT/venv/bin/python" ]]; then
    run python3 -m venv "$BOT/venv"
    run "$BOT/venv/bin/pip" install -q --upgrade pip 'python-telegram-bot[job-queue]'
  fi
  run sudo bash "$REPO/scripts/install-auto-update.sh"
  run sudo bash "$BOT/install-service.sh"
  run sudo systemctl restart gsbot
}

setup_ai_memory() {
  [[ -f kagentdb/db.env ]] && { ok "Hermes memory DB: kagentdb/db.env exists"; return; }
  say "Hermes memory DB (kagentdb/db.env, never committed): a random password"
  $DRY && { echo "  [dry-run] write kagentdb/db.env (random POSTGRES_PASSWORD)"; return; }
  umask 077
  sed "s|^POSTGRES_PASSWORD=.*|POSTGRES_PASSWORD=$(openssl rand -hex 24)|" kagentdb/db.env.example > kagentdb/db.env
  chmod 600 kagentdb/db.env; umask 022
  ok "kagentdb/db.env written (private). Each Hermes PC asks for this password once: grep POSTGRES_PASSWORD kagentdb/db.env"
  warn "Its data folder is /mnt/Giant/appdata/kagent-db (ext4: Postgres can't use NTFS). Change it in docker-compose.yml on another machine."
}

setup_monitoring() {
  # Grafana and VictoriaMetrics run as 1000:1000: their data folders must be theirs, or Docker
  # makes them as root and both restart in a loop (on an ext4 drive; NTFS shows everything as 1000)
  local d
  for d in /mnt/HDD/appdata/grafana /mnt/HDD/appdata/victoriametrics; do
    [[ -d "$d" ]] && continue
    run sudo mkdir -p "$d" && { run sudo chown 1000:1000 "$d" 2>/dev/null || true; }
  done
  run mkdir -p "$REPO/.deploys"   # DORA metrics (scripts/dora.py): node-exporter mounts it; must not be made by Docker as root
  # Grafana's admin password, in .env (git-ignored): docker-compose.yml passes it to Grafana,
  # which reads it only the first time it starts with an empty data folder.
  if [[ -n "$(env_get "$ROOT_ENV" GRAFANA_ADMIN_PASSWORD)" ]]; then
    ok "Grafana: admin password already in .env"; return
  fi
  say "Grafana (monitoring): a random admin password in .env, never committed"
  $DRY && { echo "  [dry-run] write GRAFANA_ADMIN_PASSWORD into .env"; return; }
  env_set "$ROOT_ENV" GRAFANA_ADMIN_PASSWORD "$(openssl rand -hex 16)"
  chmod 600 "$ROOT_ENV"
  ok "Grafana: user admin, password: grep GRAFANA_ADMIN_PASSWORD .env"
}

setup_ai_agent() {
  say "AI agent Hermes (hermes/README.md)"
  if grep -qi microsoft /proc/version 2>/dev/null; then
    warn "This is WSL. On Windows, run hermes\\wsl\\install.ps1 in an Administrator PowerShell instead: it sets up WSL, Ollama on Windows and the relay for the Pi."
    return
  fi
  local miss=()
  for t in docker minikube kubectl kagent ollama; do command -v "$t" >/dev/null || miss+=("$t"); done
  if ((${#miss[@]})); then
    warn "missing: ${miss[*]}. Install them first (hermes/README.md → \"Rebuild from scratch\", step 1), then re-run."
    return
  fi
  run bash "$REPO/hermes/install.sh"
}

if [[ -n "$PROFILES" || -n "$REMOVED" ]]; then need_docker; fi
has vpn && setup_vpn
[[ "$REMOTE" == yes ]] && setup_remote
has agent && setup_agent
has ai-agent && setup_ai_agent
has ai-memory && setup_ai_memory
has monitoring && setup_monitoring

# Drives: media, downloads and Hermes's memory DB live on USB drives. Check them before the containers start
# (scripts/drive-onboard.sh: read-only check; --setup asks before every change).
if has media-server || has downloader || has ai-memory; then
  say "Drives"
  drc=0; bash "$REPO/scripts/drive-onboard.sh" || drc=$?
  # (--dry-run never stops here; with --yes, ask_yes answers yes, so it carries on)
  if [[ $drc -eq 2 ]] && ! $DRY && ! ask_yes "No drive found besides the OS drive (steps above). Carry on anyway? Containers would keep their data on the OS drive." no; then
    echo "Fix the drive, then run ./install.sh again."; exit 1
  fi
  if [[ $drc -eq 1 ]] && ! $YES && ask_yes "Set up the drives listed above now? (asks before every change, backs up /etc/fstab)" yes; then
    if ! run sudo bash "$REPO/scripts/drive-onboard.sh" --setup \
       && ! ask_yes "Some drives still need a look (above). Start the containers anyway?" yes; then
      echo "Fix the drives, then run ./install.sh again."; exit 1
    fi
  fi
fi

# ------------------------------------------------------------------ 3) record + start
# Validate compose models BEFORE writing .env, so a broken setup leaves no partial state.
if [[ -n "$REMOVED" ]] && ! $DRY; then
  svcs=$(COMPOSE_PROFILES="$OLD_PROFILES" docker compose config --no-env-resolution --services) \
    || { echo "✘ docker compose can't read the old setup ($OLD_PROFILES); roles were not changed."; exit 1; }
  keep=$(COMPOSE_PROFILES="$PROFILES" docker compose config --no-env-resolution --services) \
    || { echo "✘ docker compose can't read the new setup ($PROFILES); roles were not changed."; exit 1; }
  gone=$(comm -23 <(sort <<<"$svcs") <(sort <<<"$keep") | tr '\n' ' ')
fi

if $DRY; then
  echo "  [dry-run] .env: PI_ROLES=$ROLES COMPOSE_PROFILES=$PROFILES"
else
  env_set "$ROOT_ENV" PI_ROLES "$ROLES"
  env_set "$ROOT_ENV" COMPOSE_PROFILES "$PROFILES"
  ok ".env: PI_ROLES=$ROLES  COMPOSE_PROFILES=$PROFILES"
fi

if [[ -n "$REMOVED" ]] && ! $DRY; then
  if [[ -n "${gone// }" ]] && ask_yes "Stop and remove the containers this machine no longer runs: $gone? (settings and media stay)" yes; then
    read -ra gone_list <<<"$gone"
    run env COMPOSE_PROFILES="$OLD_PROFILES" docker compose rm -sf "${gone_list[@]}"
  fi
fi
if command -v docker >/dev/null; then
  # Plex mounts /mnt/Giant at /media/Giant inside its read-only /storage bind, where Docker can't
  # make the folder itself (it used to make /storage as root anyway): make it before Plex starts
  if has media-server && ! [[ -d /storage/Giant ]]; then
    run mkdir -p /storage/Giant 2>/dev/null || run sudo mkdir -p /storage/Giant
  fi
  # Jellyfin's Live TV recordings folder: only on a mounted /mnt/Giant (another device than /), as
  # this user, so Docker doesn't make it as root or on the SD card
  if has media-server && ! [[ -d /mnt/Giant/Recordings ]] \
     && [[ -n "$(stat -c %d /mnt/Giant/. 2>/dev/null)" && "$(stat -c %d /mnt/Giant/. 2>/dev/null)" != "$(stat -c %d /)" ]]; then
    run mkdir -p /mnt/Giant/Recordings 2>/dev/null || true
  fi
  if [[ -n "$PROFILES" ]]; then   # no roles with containers: `up` would only fail
    say "Starting this machine's containers"
    run docker compose up -d
  fi
fi

echo
ok "Done. This machine: $ROLES"
has media-server && echo "   Plex  http://$(hostname -I | awk '{print $1}'):32400/web   Jellyfin http://$(hostname -I | awk '{print $1}'):8096"
has downloader   && echo "   qBittorrent :8080   Sonarr :8989   Radarr :7878   Jackett :9117 — then /vpn in Telegram"
has dns          && echo "   Pi-hole admin :8053/admin (password: docker exec pihole pihole setpassword); router DNS → this machine"
has ai-memory    && echo "   Hermes memory DB on :5432 (kagent-db); its password: grep POSTGRES_PASSWORD kagentdb/db.env"
has monitoring   && echo "   Grafana http://$(hostname -I | awk '{print $1}'):3000 (user admin; password: grep GRAFANA_ADMIN_PASSWORD .env)"
has agent        && echo "   Telegram: /start · deploy on merge: systemctl status pi-github-webhook"
echo "   Change roles any time: ./install.sh   ·   see them: ./install.sh --show"
