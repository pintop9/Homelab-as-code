#!/usr/bin/env bash
# ==============================================================================
#  install-monitoring.sh — turn on the monitoring role on this machine (Grafana, VictoriaMetrics,
#  node-exporter, docker-stats, ci-runners), the same as ticking "monitoring" in ./install.sh
#
#  The bot asks for it after the merge that adds it (scripts/steps/steps.tsv, row pi-monitoring),
#  so it runs as root from the root step runner; by hand: sudo bash scripts/install-monitoring.sh
#
#  1. adds "monitoring" to PI_ROLES and COMPOSE_PROFILES in the repo's .env (keeps everything else)
#  2. writes a random GRAFANA_ADMIN_PASSWORD there if none is set (never printed)
#  3. starts only the monitoring containers (nothing else is recreated)
#
#  --remove   takes the role out again and removes its containers; the numbers kept in
#             /mnt/HDD/appdata/{grafana,victoriametrics} stay
#  Safe to re-run.
# ==============================================================================
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="$REPO/.env"
OWNER=$(stat -c %U "$REPO")
# shellcheck source=roles.sh
source "$REPO/scripts/roles.sh"
cd "$REPO"

ok()   { echo "✔ $*"; }
die()  { echo "✘ $*"; exit 1; }

[[ $EUID -eq 0 ]] || die "run it with sudo (the bot's root step does): sudo bash scripts/install-monitoring.sh"
command -v docker >/dev/null || die "Docker isn't installed here"

add_to() {   # add_to <comma list> <item>: the list with the item once
  local l="$1" i="$2"
  [[ ",$l," == *",$i,"* ]] && { echo "$l"; return; }
  echo "${l:+$l,}$i"
}
drop_from() {   # drop_from <comma list> <item>
  local out="" x
  for x in ${1//,/ }; do [[ "$x" == "$2" ]] || out+="${out:+,}$x"; done
  echo "$out"
}

# the monitoring containers, from the compose file itself
mon_services() {   # the services whose profiles include "monitoring"
  docker compose --profile monitoring config --format json 2>/dev/null | python3 -c '
import json, sys
for name, svc in json.load(sys.stdin)["services"].items():
    if "monitoring" in (svc.get("profiles") or []):
        print(name)' || true
}

ROLES=$(env_get "$ENV_FILE" PI_ROLES)
PROFILES=$(env_get "$ENV_FILE" COMPOSE_PROFILES)
[[ -n "$ROLES" ]] || die "no roles recorded in .env yet: run ./install.sh once (or wait for the next deploy, which records them)"

mapfile -t SVCS < <(mon_services)
[[ ${#SVCS[@]} -gt 0 ]] || die "docker-compose.yml has no monitoring containers (is this checkout up to date?)"

if [[ "${1:-}" == "--remove" ]]; then
  docker compose rm -sf "${SVCS[@]}"
  env_set "$ENV_FILE" PI_ROLES "$(drop_from "$ROLES" monitoring)"
  env_set "$ENV_FILE" COMPOSE_PROFILES "$(drop_from "$PROFILES" monitoring)"
  chown "$OWNER": "$ENV_FILE"
  ok "monitoring removed (its data folders stay in /mnt/HDD/appdata)"
  exit 0
fi

env_set "$ENV_FILE" PI_ROLES "$(add_to "$ROLES" monitoring)"
env_set "$ENV_FILE" COMPOSE_PROFILES "$(add_to "$PROFILES" monitoring)"
if [[ -z "$(env_get "$ENV_FILE" GRAFANA_ADMIN_PASSWORD)" ]]; then
  env_set "$ENV_FILE" GRAFANA_ADMIN_PASSWORD "$(openssl rand -hex 16)"
  ok "Grafana: a random admin password is in .env (GRAFANA_ADMIN_PASSWORD)"
else
  ok "Grafana: keeps the admin password already in .env"
fi
chown "$OWNER": "$ENV_FILE"; chmod 600 "$ENV_FILE"
ok "roles: $(env_get "$ENV_FILE" PI_ROLES)"
# Grafana and VictoriaMetrics run as 1000:1000: their data folders must be theirs, or Docker
# makes them as root and both restart in a loop (on an ext4 drive; NTFS shows everything as 1000)
for d in /mnt/HDD/appdata/grafana /mnt/HDD/appdata/victoriametrics; do
  [[ -d "$d" ]] && continue
  mkdir -p "$d" && { chown 1000:1000 "$d" 2>/dev/null || true; }
done
# DORA metrics (scripts/dora.py): node-exporter mounts .deploys; made here so Docker doesn't make it as root
[[ -d "$REPO/.deploys" ]] || { mkdir -p "$REPO/.deploys" && chown "$OWNER": "$REPO/.deploys"; }

echo "▸ starting: ${SVCS[*]}"
docker compose up -d "${SVCS[@]}"
ip=$(hostname -I 2>/dev/null | awk '{print $1}')
ok "Grafana: http://${ip:-<pi>}:3000 (user admin, password: grep GRAFANA_ADMIN_PASSWORD .env)"
