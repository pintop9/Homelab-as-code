#!/usr/bin/env bash
# Start docker-compose services on a CI runner and check each one really works.
#
#   scripts/ci/smoke.sh qbittorrent jackett     # these (plus what they need)
#   scripts/ci/smoke.sh                         # read names from stdin
#
# Uses dummy env files and empty data folders: no secret is ever needed or read.
# gluetun is a stand-in (scripts/ci/compose.ci.yml), so the VPN itself isn't tested,
# only that the containers behind it start and answer on gluetun's published ports.
set -uo pipefail
cd "$(dirname "$0")/../.."

WAIT=${SMOKE_WAIT:-240}        # seconds a service gets to come up
STABLE=${SMOKE_STABLE:-20}     # seconds it must then stay up without restarting
CT=${SMOKE_CURL_TIMEOUT:-5}     # seconds one check's request may take (sandbox-test.sh: more, emulated)
# SMOKE_PULL=0 uses images already on the machine (local runs).
# Own project name, so `down` at the end can only ever remove what this script started.
# SMOKE_COMPOSE_EXTRA: one more override file on top (scripts/ci/sandbox-test.sh: memory room for emulation).
C=(docker compose -p pismoke -f docker-compose.yml -f scripts/ci/compose.ci.yml ${SMOKE_COMPOSE_EXTRA:+-f "$SMOKE_COMPOSE_EXTRA"})

prepare() {
  # Dummy env files from the templates (only on a runner: never overwrite real ones).
  [ -f qbittorrent/vpn.env ] || cp qbittorrent/vpn.env.example qbittorrent/vpn.env
  [ -f cloudflared/tunnel.env ] || cp cloudflared/tunnel.env.example cloudflared/tunnel.env
  [ -f kagentdb/db.env ] || cp kagentdb/db.env.example kagentdb/db.env
  sed -i 's/^POSTGRES_PASSWORD=$/POSTGRES_PASSWORD=ci-only-dummy/' kagentdb/db.env   # only an empty one
  # watchsync reads no env file here: compose.ci.yml gives it dummy tokens and a dry run.
  # The host folders the compose file mounts, empty, owned by PUID 1000.
  # /storage and /mnt/Giant are mounted with rslave (like the mergerfs pools on the
  # Pi), which needs them to be their own shared mount: give each a small tmpfs.
  local d
  for d in /storage /mnt/Giant; do
    sudo mkdir -p "$d"
    mountpoint -q "$d" || sudo mount -t tmpfs -o size=64m tmpfs "$d"
    sudo mount --make-shared "$d"
  done
  # /storage/Giant: Plex mounts /mnt/Giant inside its read-only /storage, so the folder must exist
  for d in /mnt/HDD/appdata /mnt/HDD/downloads /mnt/Giant /storage/shows /storage/movies /storage/Giant \
           /mnt/HDD/appdata/grafana /mnt/HDD/appdata/victoriametrics \
           /qbittorrent/appdata /mnt/HDD/appdata/kometa; do
    sudo mkdir -p "$d"
  done
  if [ -f config/kometa/config.yml.template ] && [ ! -f /mnt/HDD/appdata/kometa/config.yml ]; then
    sudo cp config/kometa/config.yml.template /mnt/HDD/appdata/kometa/config.yml
  fi
  sudo chown -R 1000:1000 /mnt/HDD /mnt/Giant /storage /qbittorrent
}

# check <service>: 0 when it answers like it should.
check() {
  case "$1" in
    plex)         curl -fsS -m "$CT" http://localhost:32400/identity | grep -q MediaContainer ;;
    jellyfin)     curl -fsS -m "$CT" http://localhost:8096/health | grep -q Healthy ;;
    sonarr)       curl -fsS -m "$CT" http://localhost:8989/ping | grep -qi ok ;;
    radarr)       curl -fsS -m "$CT" http://localhost:7878/ping | grep -qi ok ;;
    bazarr)       http_ok http://localhost:6767/ ;;
    jackett)      http_ok http://localhost:9117/UI/Login ;;
    flaresolverr) curl -fsS -m "$CT" http://localhost:8191/ | grep -qi ready ;;
    qbittorrent)  http_ok http://localhost:8080/ &&
                  docker exec qbittorrent test -L /shows_downloads &&
                  docker exec qbittorrent test -L /movies_downloads ;;
    pihole)       http_ok http://localhost:8053/admin/ &&
                  docker exec pihole dig +short +time=3 @127.0.0.1 pi.hole >/dev/null ;;
    gluetun)      [ "$(health gluetun)" = healthy ] ;;
    socket-proxy-ro) [ "$(health "$1")" = healthy ] ;;
    victoriametrics) curl -fsS -m "$CT" http://127.0.0.1:8428/health | grep -q OK ;;
    grafana)      curl -fsS -m "$CT" http://127.0.0.1:3000/api/health | grep -q '"database": *"ok"' &&
                  # login through a curl config on stdin, so the password stays out of `ps`
                  printf 'user = "admin:%s"\n' "${GRAFANA_ADMIN_PASSWORD:-admin}" |
                    curl -fsS -m "$CT" -K - "http://127.0.0.1:3000/api/dashboards/uid/pi-overview" |
                    grep -q '"uid":"pi-overview"' ;;
    # grep -c reads the whole page: grep -q stops at the first match, and with pipefail curl's write error
    # then fails a check that found the line (seen when the page comes slowly, emulated)
    node-exporter) curl -fsS -m "$CT" http://127.0.0.1:9100/metrics | grep -c '^node_cpu_seconds_total' >/dev/null ;;
    docker-stats) curl -fsS -m 30 http://127.0.0.1:9101/metrics | grep -q '^pi_docker_stats_up 1' ;;
    ci-runners)   curl -fsS -m 10 http://127.0.0.1:9102/metrics | grep -q '^pi_ci_token_set 0' ;;   # no token on CI
    kagent-db)    docker exec kagent-db pg_isready -U kagent -d kagent >/dev/null &&
                  docker exec kagent-db psql -U kagent -d kagent -tAc \
                    "CREATE EXTENSION IF NOT EXISTS vector; SELECT '[1,2]'::vector" >/dev/null ;;
    *)            running "$1" ;;      # kometa, watchsync: no port, must just stay up
  esac
}
http_ok() { local c; c=$(curl -s -o /dev/null -m "$CT" -w '%{http_code}' "$1"); [[ $c =~ ^(200|301|302|303|307|401)$ ]]; }
state()   { docker inspect -f '{{.State.Status}}' "$1" 2>/dev/null; }
health()  { docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{end}}' "$1" 2>/dev/null; }
health_log(){ docker inspect -f '{{if .State.Health}}{{range .State.Health.Log}}{{.Output}}{{end}}{{end}}' "$1" 2>/dev/null | tail -c 300 | tr '\n' ' '; }
restarts(){ docker inspect -f '{{.RestartCount}}' "$1" 2>/dev/null || echo 0; }
running() { [ "$(state "$1")" = running ]; }

main() {
  local services=("$@")
  [ ${#services[@]} -gt 0 ] || mapfile -t services
  services=($(printf '%s\n' "${services[@]}" | grep -v '^$' | sort -u))
  if [ ${#services[@]} -eq 0 ]; then echo "No container is affected: nothing to start."; exit 0; fi

  # Never on the Pi (or any machine running the real stack): same names and ports.
  local other
  other=$(docker ps -a --filter label=pi.group --format '{{.Names}} {{.Label "com.docker.compose.project"}}' | awk '$2 != "pismoke"')
  if [ -n "$other" ]; then
    echo "::error::The real stack's containers are on this machine ($(echo "$other" | cut -d' ' -f1 | xargs)). Run this on a CI runner, not here."
    exit 1
  fi
  prepare
  "${C[@]}" config -q || { echo "::error::docker compose config failed"; exit 1; }
  if [ "${SMOKE_PULL:-1}" = 1 ]; then
    echo "::group::Pull ${services[*]}"
    # registries rate-limit bursts (toomanyrequests): retry with a pause before failing
    local try
    for try in 1 2 3 4; do
      "${C[@]}" pull -q --include-deps "${services[@]}" && break
      [ "$try" = 4 ] && { echo "::error::pull failed 4 times"; exit 1; }
      echo "pull failed (try $try), retrying in $((try * 20))s"; sleep $((try * 20))
    done
    echo "::endgroup::"
  fi
  "${C[@]}" up -d "${services[@]}" || { echo "::error::compose up failed"; "${C[@]}" ps -a; exit 1; }

  declare -A result
  local s t0 ok
  t0=$SECONDS
  for s in "${services[@]}"; do
    ok=0
    # every service is checked at least once, even when an earlier one used up the wait
    # up = the app answers AND its Docker health check (if it has one) says healthy, since
    # on the Pi deploy_health.py rolls a deploy back when a container turns unhealthy
    while true; do
      if check "$s"; then
        case "$(health "$s")" in
          ""|healthy) ok=1; break ;;
          unhealthy)  ok=2; break ;;
        esac
        # still "starting": a slow first check is only a warning, like deploy_health.py
        if (( SECONDS - t0 >= WAIT )); then
          echo "::warning title=$s::$s answers, but its health check is still starting"; ok=1; break
        fi
      fi
      [ "$(state "$s")" = exited ] && break
      (( SECONDS - t0 < WAIT )) || break
      sleep 3
    done
    case $ok in
      1) result[$s]=up ;;
      2) result[$s]="answers, but its health check says unhealthy: $(health_log "$s")" ;;
      *) result[$s]="did not come up" ;;
    esac
  done

  # Stays up: no crash loop once it answered.
  sleep "$STABLE"
  for s in "${services[@]}"; do
    [ "${result[$s]}" = up ] || continue
    if ! running "$s" || [ "$(restarts "$s")" != 0 ]; then
      result[$s]="restarted $(restarts "$s")x"
    elif ! check "$s"; then
      result[$s]="stopped answering"
    elif [ "$(health "$s")" = unhealthy ]; then
      result[$s]="health check turned unhealthy: $(health_log "$s")"
    fi
  done

  local fail=0 summary="${GITHUB_STEP_SUMMARY:-/dev/null}"
  {
    echo "### Containers checked"
    echo "| service | result |"
    echo "|---|---|"
  } >> "$summary"
  for s in "${services[@]}"; do
    if [ "${result[$s]}" = up ]; then
      echo "✅ $s"; echo "| $s | ✅ up |" >> "$summary"
    else
      fail=1
      echo "::error title=$s::$s ${result[$s]}"
      echo "| $s | ❌ ${result[$s]} |" >> "$summary"
      echo "::group::$s logs (last 80 lines)"; docker logs --tail 80 "$s" 2>&1; echo "::endgroup::"
    fi
  done
  echo "_gluetun is a stand-in in CI: the VPN connection itself isn't tested._" >> "$summary"
  # every profile: without it `down` leaves the containers it started (each service has a profile)
  "${C[@]}" --profile '*' down -v --remove-orphans >/dev/null 2>&1
  exit $fail
}

main "$@"
