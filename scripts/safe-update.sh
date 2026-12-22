#!/usr/bin/env bash
# ==============================================================================
#  safe-update.sh — update containers one at a time, check each, roll back a broken one
#
#  For every compose service that runs on this machine, in a safe order:
#    1. remember the image the container runs now (its image id + registry digest)
#    2. docker compose pull <service>; no new image → nothing to do
#    3. recreate only that service (and, for gluetun, the containers behind the VPN)
#    4. check it: running, Docker healthcheck healthy, ports answer, no restart loop,
#       plus a real test for the critical ones:
#         pihole       a DNS lookup through it
#         gluetun      the VPN's public IP is not the home IP
#         cloudflared  the tunnel registered, and Jellyfin's public URL answers
#    5. broken → put the old image back, recreate, check again, stop the run (the
#       rest keep their old images) and tell the owner on Telegram
#  Least critical first; gluetun, cloudflared, pihole last (SAFE_UPDATE_LAST).
#
#  Usage: safe-update.sh                 update everything (as above)
#         safe-update.sh --dry-run       show the order and what would be looked at, change nothing
#         safe-update.sh --only "a b"    only these services
#         safe-update.sh --exclude "a b" skip these services (default: SAFE_UPDATE_EXCLUDE)
#         safe-update.sh --rollback svc  put back the image svc ran before its last update
#         safe-update.sh --status        last run + the image each service runs (known good)
#
#  State (for picc and the bot; JSON, one place): $SAFE_UPDATE_STATE_DIR
#    history.jsonl     one line per service per run (updated / unchanged / rolled_back / …)
#    known-good.json   per service: current and previous good image (id, digest, time)
#    last-run.json     summary of the last run
#    updates.log       readable: when, which container, old → new image, result (kept to ~2000 lines)
#
#  Env: PI_REPO_DIR (default: the repo this script is in), COMPOSE_FILE (its docker-compose.yml),
#       SAFE_UPDATE_STATE_DIR (/opt/logs/safe-update, else ~/.local/state/safe-update),
#       SAFE_UPDATE_EXCLUDE ("kometa"), SAFE_UPDATE_LAST ("gluetun cloudflared pihole"),
#       SAFE_UPDATE_TIMEOUT (240 s to become ready), SAFE_UPDATE_SETTLE (30 s it must stay up),
#       SAFE_UPDATE_TUNNEL_URL (default: jellyfin's JELLYFIN_PublishedServerUrl; "none" = skip),
#       SAFE_UPDATE_NOTIFY (1 = Telegram via scripts/gsbot/.env)
#  Exit: 0 all good · 1 a service broke and was rolled back · 2 rollback failed or bad usage
#        3 nothing broke, but some images couldn't be pulled (those weren't updated)
# ==============================================================================
set -euo pipefail

DIR="${PI_REPO_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
COMPOSE_FILE="${COMPOSE_FILE:-$DIR/docker-compose.yml}"
COMPOSE_DIR=$(dirname "$COMPOSE_FILE")
# the machine's own override (e.g. Quick Sync devices) is part of every compose call, as in pi-deploy.sh
COMPOSE=(docker compose --project-directory "$COMPOSE_DIR" -f "$COMPOSE_FILE")
[[ -f "$COMPOSE_DIR/docker-compose.override.yml" ]] && COMPOSE+=(-f "$COMPOSE_DIR/docker-compose.override.yml")

EXCLUDE="${SAFE_UPDATE_EXCLUDE:-kometa}"
LAST="${SAFE_UPDATE_LAST:-gluetun cloudflared pihole}"
TIMEOUT="${SAFE_UPDATE_TIMEOUT:-240}"
SETTLE="${SAFE_UPDATE_SETTLE:-30}"
NOTIFY="${SAFE_UPDATE_NOTIFY:-1}"
TUNNEL_URL="${SAFE_UPDATE_TUNNEL_URL:-}"

STATE_DIR="${SAFE_UPDATE_STATE_DIR:-/opt/logs/safe-update}"
if ! mkdir -p "$STATE_DIR" 2>/dev/null || [[ ! -w "$STATE_DIR" ]]; then
  STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/safe-update"; mkdir -p "$STATE_DIR"
fi

MODE=update; ONLY=""; ROLLBACK_SVC=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run)  MODE=dry ;;
    --only)     ONLY="${2:-}"; shift ;;
    --exclude)  EXCLUDE="${2:-}"; shift ;;
    --rollback) MODE=rollback; ROLLBACK_SVC="${2:-}"; shift ;;
    --status)   MODE=status ;;
    -h|--help)  sed -n '2,36p' "${BASH_SOURCE[0]}" | sed 's/^#  \{0,1\}//'; exit 0 ;;
    *) echo "unknown option: $1 (see --help)" >&2; exit 2 ;;
  esac
  shift
done

GREEN='\033[0;32m'; YELLOW='\033[1;33m'; RED='\033[0;31m'; NC='\033[0m'
[[ -t 1 ]] || { GREEN=""; YELLOW=""; RED=""; NC=""; }
log()  { echo -e "▸ $*"; }
ok()   { echo -e "${GREEN}  ✔ $*${NC}"; }
warn() { echo -e "${YELLOW}  ⚠ $*${NC}"; }
bad()  { echo -e "${RED}  ✘ $*${NC}"; }

notify() {   # Telegram message to the owner, using the bot's own .env (same as pi-deploy.sh)
  [[ "$NOTIFY" == 1 ]] || return 0
  local envf="$DIR/scripts/gsbot/.env" token chat
  [[ -f "$envf" ]] || return 0
  token=$(grep -E '^TELEGRAM_BOT_TOKEN=' "$envf" | head -1 | cut -d= -f2- | tr -d '"'"'"' \r')
  chat=$(grep -E '^TELEGRAM_ALLOWED_USER_ID=' "$envf" | head -1 | cut -d= -f2- | tr -d '"'"'"' \r')
  # only well-formed values (bot token "123:abc…", numeric chat id); anything else: no message
  [[ "$token" =~ ^[0-9]+:[A-Za-z0-9_-]+$ && "$chat" =~ ^-?[0-9]+$ ]] || return 0
  curl -s -m 15 "https://api.telegram.org/bot${token}/sendMessage" \
    --data-urlencode "chat_id=${chat}" --data-urlencode "text=$1" >/dev/null || true
}

# ── updates.log: one readable line per event ─────────────────────────────────
short() { local d="${1##*:}"; echo "${d:0:12}"; }   # repo@sha256:abc… or sha256:abc… → abc…
ulog() {   # ulog <service or "run"> <result> <details>
  local f="$STATE_DIR/updates.log"
  printf '%s  %-13s %-16s %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$1" "$2" "$3" >> "$f" 2>/dev/null || return 0
  if [[ $(wc -l < "$f") -gt 2000 ]]; then tail -n 1000 "$f" > "$f.tmp" && mv "$f.tmp" "$f"; fi
  return 0
}

# ── State files (JSON) ───────────────────────────────────────────────────────
# state history  run svc result reason image old_id new_id old_digest new_digest
# state good     svc image id digest          → current good (old current becomes previous)
# state previous svc                          → "image<TAB>id<TAB>digest" of the previous good one
# state current  svc                          → same, for the current good one
# state lastrun  run start result updated unchanged failed reason
# state status                                → readable summary
state() {
  python3 - "$STATE_DIR" "$@" <<'PY'
import json, os, sys, time
d, cmd, *a = sys.argv[1:]
hist, good, last = (os.path.join(d, f) for f in ("history.jsonl", "known-good.json", "last-run.json"))
now = time.strftime("%Y-%m-%dT%H:%M:%S%z")
def load(p, default):
    try:
        with open(p) as f: return json.load(f)
    except (OSError, ValueError): return default
def save(p, obj):
    tmp = p + ".tmp"
    with open(tmp, "w") as f: json.dump(obj, f, indent=1, sort_keys=True)
    os.replace(tmp, p)
if cmd == "history":
    keys = ("run", "service", "result", "reason", "image", "old_id", "new_id", "old_digest", "new_digest")
    rec = {"ts": now, **dict(zip(keys, a))}
    with open(hist, "a") as f: f.write(json.dumps(rec) + "\n")
elif cmd == "good":
    svc, image, iid, digest = a
    g = load(good, {})
    cur = g.get(svc, {}).get("current")
    entry = {"image": image, "id": iid, "digest": digest, "since": now}
    if not (cur and cur.get("id") == iid):  # same image: keep its first "since"
        g[svc] = {"current": entry, "previous": cur} if cur else {"current": entry}
        save(good, g)
elif cmd in ("previous", "current"):
    e = (load(good, {}).get(a[0]) or {}).get(cmd) or {}
    if e: print("\t".join((e.get("image", ""), e.get("id", ""), e.get("digest", ""))))
elif cmd == "lastrun":
    keys = ("run", "start", "result", "updated", "unchanged", "failed", "reason")
    r = dict(zip(keys, a)); r["end"] = now
    for k in ("updated", "unchanged"): r[k] = r[k].split()
    save(last, r)
elif cmd == "status":
    r = load(last, None)
    if r:
        print(f"Last run {r.get('run')}: {r.get('result')} (started {r.get('start')}, ended {r.get('end')})")
        print(f"  updated:   {' '.join(r.get('updated', [])) or '-'}")
        print(f"  unchanged: {' '.join(r.get('unchanged', [])) or '-'}")
        if r.get("failed"): print(f"  failed:    {r['failed']}: {r.get('reason', '')}")
    else:
        print("No safe update has run yet.")
    g = load(good, {})
    if g:
        print("\nKnown good images (current · previous):")
        for svc in sorted(g):
            c, p = g[svc].get("current") or {}, g[svc].get("previous") or {}
            short = lambda e: (e.get("digest") or e.get("id") or "-").split(":")[-1][:12] if e else "-"
            print(f"  {svc:<14} {short(c)} since {c.get('since', '?')[:10]} · {short(p)}")
    print(f"\nState: {d}")
PY
}

if [[ "$MODE" == status ]]; then state status; exit 0; fi

command -v docker >/dev/null || { bad "docker not found"; exit 2; }

# ── The services: name, container, image, network_mode, published TCP ports ──
# Only services of this machine's roles (compose reads COMPOSE_PROFILES from .env).
SERVICES_TSV=$("${COMPOSE[@]}" config --format json | python3 -c '
import json, sys
cfg = json.load(sys.stdin)
for name, s in cfg.get("services", {}).items():
    ports = sorted({str(p.get("published")) for p in s.get("ports", []) or []
                    if p.get("published") and p.get("protocol", "tcp") == "tcp"})
    print("\t".join((name, s.get("container_name") or "", s.get("image") or "",
                     s.get("network_mode") or "-", ",".join(ports) or "-")))
if not cfg["services"].get("jellyfin"):
    sys.exit(0)
env = cfg["services"]["jellyfin"].get("environment") or {}
url = env.get("JELLYFIN_PublishedServerUrl") if isinstance(env, dict) else None
if url: print("\t".join(("#tunnel", url, "", "", "")))
')

declare -A CNAME IMAGE NETMODE PORTS
ORDER_ALL=()
while IFS=$'\t' read -r name cname image netmode ports; do
  [[ -z "$name" ]] && continue
  if [[ "$name" == "#tunnel" ]]; then [[ -z "$TUNNEL_URL" ]] && TUNNEL_URL="$cname"; continue; fi
  CNAME[$name]="${cname:-}"; IMAGE[$name]="$image"; NETMODE[$name]="$netmode"; PORTS[$name]="$ports"
  ORDER_ALL+=("$name")
done <<< "$SERVICES_TSV"
[[ "$TUNNEL_URL" == none ]] && TUNNEL_URL=""

container_of() {   # the container compose runs for a service (container_name, else by label)
  local svc="$1"
  if [[ -n "${CNAME[$svc]:-}" ]]; then echo "${CNAME[$svc]}"; return; fi
  docker ps -a --filter "label=com.docker.compose.service=$svc" --format '{{.Names}}' | head -1
}

dependents_of() {  # services that use this one's network (network_mode: service:<svc>)
  local svc="$1" s
  for s in "${ORDER_ALL[@]}"; do
    [[ "${NETMODE[$s]}" == "service:$svc" ]] && echo "$s"
  done
  return 0
}

in_list() { local x="$1"; shift; [[ " $* " == *" $x "* ]]; }

# Least critical first, SAFE_UPDATE_LAST at the end in that order.
plan() {
  local s
  for s in "${ORDER_ALL[@]}"; do
    in_list "$s" $LAST && continue
    echo "$s"
  done
  for s in $LAST; do [[ -n "${IMAGE[$s]:-}" ]] && echo "$s"; done
  return 0
}

# ── Checks ───────────────────────────────────────────────────────────────────
# HTTP endpoints that must answer (any status below 500). For containers behind
# the VPN the port is published by gluetun, so it isn't in their own ports list.
declare -A HTTP_PROBE=(
  [plex]="http://127.0.0.1:32400/identity"
  [jellyfin]="http://127.0.0.1:8096/health"
  [sonarr]="http://127.0.0.1:8989/ping"
  [radarr]="http://127.0.0.1:7878/ping"
  [bazarr]="http://127.0.0.1:6767/"
  [jackett]="http://127.0.0.1:9117/"
  [flaresolverr]="http://127.0.0.1:8191/"
  [qbittorrent]="http://127.0.0.1:8080/"
  [pihole]="http://127.0.0.1:8053/admin/"
)

http_ok() {
  local code; code=$(curl -s -o /dev/null -m 8 -w '%{http_code}' "$1" 2>/dev/null || true)
  [[ "$code" =~ ^[1-4][0-9][0-9]$ ]]
}
tcp_ok() { timeout 4 bash -c "exec 3<>/dev/tcp/127.0.0.1/$1" 2>/dev/null; }

dns_ok() {   # a real lookup through Pi-hole
  local ans=""
  if command -v dig >/dev/null; then
    ans=$(dig +short +time=3 +tries=2 @127.0.0.1 cloudflare.com A 2>/dev/null | grep -E '^[0-9.]+$' || true)
  fi
  if [[ -z "$ans" ]]; then
    ans=$(docker exec "$1" dig +short +time=3 +tries=2 @127.0.0.1 cloudflare.com A 2>/dev/null | grep -E '^[0-9.]+$' || true)
  fi
  [[ -n "$ans" ]]
}

HOME_IP=""
vpn_ok() {   # the VPN's public IP answers and isn't the home one
  local vip
  vip=$(docker exec "$1" wget -qO- -T 10 https://ipinfo.io/ip 2>/dev/null | tr -d '[:space:]' || true)
  [[ "$vip" =~ ^[0-9a-fA-F.:]+$ ]] || return 1
  [[ -z "$HOME_IP" ]] && HOME_IP=$(curl -s -m 10 https://ipinfo.io/ip 2>/dev/null | tr -d '[:space:]' || true)
  [[ -z "$HOME_IP" || "$vip" != "$HOME_IP" ]]
}

tunnel_ok() {   # cloudflared registered at least one connection since it started
  local started; started=$(docker inspect -f '{{.State.StartedAt}}' "$1" 2>/dev/null) || return 1
  docker logs --since "$started" "$1" 2>&1 | grep -q "Registered tunnel connection" || return 1
  [[ -z "$TUNNEL_URL" ]] || http_ok "${TUNNEL_URL%/}/health"
}

# A field of a container, or a fallback when it doesn't exist (docker inspect -f prints
# an empty line before failing, so "|| echo" alone would give two lines).
cfield() { local o; o=$(docker inspect -f "$2" "$1" 2>/dev/null) && [[ -n "$o" ]] && echo "$o" || echo "$3"; }
cstate() { cfield "$1" '{{.State.Status}}' "not created"; }

# One look at a container; prints why it isn't ready, returns 1 then.
probe() {
  local svc="$1" c="$2" st health p
  st=$(cstate "$c")
  [[ "$st" == running ]] || { echo "container is $st"; return 1; }
  health=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{end}}' "$c" 2>/dev/null || true)
  [[ -z "$health" || "$health" == healthy ]] || { echo "healthcheck: $health"; return 1; }
  # gluetun publishes its dependents' ports (8080, 9117, 8191): those are checked with the
  # dependents that run, so a VPN-only machine doesn't fail on ports nobody listens on
  if [[ "${PORTS[$svc]}" != "-" && -z "$(dependents_of "$svc")" ]]; then
    for p in ${PORTS[$svc]//,/ }; do tcp_ok "$p" || { echo "port $p doesn't answer"; return 1; }; done
  fi
  if [[ -n "${HTTP_PROBE[$svc]:-}" ]]; then
    http_ok "${HTTP_PROBE[$svc]}" || { echo "${HTTP_PROBE[$svc]} doesn't answer"; return 1; }
  fi
  case "$svc" in
    pihole)      dns_ok "$c"    || { echo "DNS lookup through Pi-hole failed"; return 1; } ;;
    gluetun)     vpn_ok "$c"    || { echo "no VPN public IP, or it is the home IP"; return 1; } ;;
    cloudflared) tunnel_ok "$c" || { echo "tunnel not registered or ${TUNNEL_URL:-the URL} doesn't answer"; return 1; } ;;
  esac
  return 0
}

# Ready within TIMEOUT, then still up and not restarted after SETTLE. Prints the reason on failure.
check_service() {
  local svc="$1" c why="" deadline restarts
  c=$(container_of "$svc")
  [[ -n "$c" ]] || { echo "no container"; return 1; }
  deadline=$(( $(date +%s) + TIMEOUT ))
  while true; do
    if why=$(probe "$svc" "$c"); then break; fi
    if (( $(date +%s) >= deadline )); then echo "not ready after ${TIMEOUT}s: $why"; return 1; fi
    sleep 5
  done
  restarts=$(cfield "$c" '{{.RestartCount}}' 0)
  sleep "$SETTLE"
  if [[ "$(cfield "$c" '{{.RestartCount}}' x)" != "$restarts" ]]; then
    echo "restarted within ${SETTLE}s (restart loop)"; return 1
  fi
  why=$(probe "$svc" "$c") || { echo "stopped answering after ${SETTLE}s: $why"; return 1; }
  return 0
}

# The services behind this one (gluetun) that are RUNNING now. Taken once, before
# anything is recreated: those are recreated with it and checked; one you stopped stays stopped.
DEPS_RUNNING=()
note_running_dependents() {
  local d c
  DEPS_RUNNING=()
  for d in $(dependents_of "$1"); do
    c=$(container_of "$d")
    [[ -n "$c" && -n "$(docker ps -q --filter "name=^${c}\$")" ]] && DEPS_RUNNING+=("$d")
  done
  return 0
}

# Recreate a service from the image its tag points to now (never pulls), plus DEPS_RUNNING.
recreate() {
  local svc="$1"
  "${COMPOSE[@]}" up -d --no-deps --pull never --force-recreate "$svc" || return 1
  if [[ ${#DEPS_RUNNING[@]} -gt 0 ]]; then
    "${COMPOSE[@]}" up -d --no-deps --pull never --force-recreate "${DEPS_RUNNING[@]}" || return 1
  fi
  return 0
}

check_with_dependents() {
  local svc="$1" why d
  why=$(check_service "$svc") || { echo "$why"; return 1; }
  for d in "${DEPS_RUNNING[@]}"; do
    why=$(check_service "$d") || { echo "$d (behind $svc): $why"; return 1; }
  done
  return 0
}

image_digest() {  # registry digest of a local image id ("" for a local build)
  docker image inspect -f '{{range .RepoDigests}}{{println .}}{{end}}' "$1" 2>/dev/null | head -1 || true
}

# A local name for the image a service ran before its update, so it can't vanish as an
# untagged image while the new one is being checked (and --rollback finds it later).
keep_ref() { echo "safe-update-previous/$1:latest"; }

# Put an image back under the service's tag: by id, else the kept copy, else pull it by digest.
restore_image() {
  local image="$1" iid="$2" digest="$3" svc="${4:-}" kid
  if [[ -n "$iid" ]] && docker image inspect "$iid" >/dev/null 2>&1; then
    docker tag "$iid" "$image"; return
  fi
  if [[ -n "$svc" ]]; then
    kid=$(docker image inspect -f '{{.Id}}' "$(keep_ref "$svc")" 2>/dev/null || true)
    if [[ -n "$kid" && ( -z "$iid" || "$kid" == "$iid" ) ]]; then docker tag "$kid" "$image"; return; fi
  fi
  [[ -n "$digest" ]] || return 1
  docker pull "$digest" >/dev/null && docker tag "$digest" "$image"
}

LOCKED=0
take_lock() {   # one run at a time: cron, picc, a hand run and --rollback must not overlap
  [[ "$LOCKED" == 1 ]] && return 0
  if command -v flock >/dev/null; then
    exec 9>"$STATE_DIR/lock"
    flock -n 9 || { bad "another safe update is running"; exit 2; }
  else   # no flock (util-linux): a lock folder, removed on exit
    mkdir "$STATE_DIR/lock.d" 2>/dev/null \
      || { bad "another safe update is running (or a stale lock: rmdir $STATE_DIR/lock.d)"; exit 2; }
    trap 'rmdir "$STATE_DIR/lock.d" 2>/dev/null || true' EXIT
  fi
  LOCKED=1
}

# ── Manual rollback ──────────────────────────────────────────────────────────
if [[ "$MODE" == rollback ]]; then
  svc="$ROLLBACK_SVC"
  [[ -n "$svc" && -n "${IMAGE[$svc]:-}" ]] || { bad "unknown service: '$svc'"; exit 2; }
  prev=$(state previous "$svc")
  [[ -n "$prev" ]] || { bad "$svc: no previous good image recorded (it hasn't been updated by safe mode yet)"; exit 2; }
  IFS=$'\t' read -r pimage pid pdigest <<< "$prev"
  take_lock
  note_running_dependents "$svc"
  c=$(container_of "$svc"); cur_id=$(docker inspect -f '{{.Image}}' "$c" 2>/dev/null || true)
  log "Rolling $svc back to ${pdigest:-$pid}"
  restore_image "${IMAGE[$svc]}" "$pid" "$pdigest" "$svc" || { bad "previous image not found locally or in the registry"; exit 2; }
  recreate "$svc" || { bad "docker compose couldn't recreate $svc"; exit 2; }
  run="manual-$(date +%Y%m%d-%H%M%S)"
  if why=$(check_with_dependents "$svc"); then
    ok "$svc is back on its previous image and passes its checks"
    ulog "$svc" rolled_back "manual: $(short "$cur_id") → $(short "${pdigest:-$pid}")"
    state history "$run" "$svc" rolled_back "manual" "${IMAGE[$svc]}" "$cur_id" "$pid" "" "$pdigest"
    state good "$svc" "${IMAGE[$svc]}" "$pid" "$pdigest"
    exit 0
  fi
  bad "$svc still fails after the rollback: $why"
  ulog "$svc" rollback_failed "manual: $why"
  state history "$run" "$svc" rollback_failed "manual: $why" "${IMAGE[$svc]}" "$cur_id" "$pid" "" "$pdigest"
  notify "🔁❌ Manual rollback of $svc on $(hostname) didn't help: $why"
  exit 2
fi

# ── The plan ─────────────────────────────────────────────────────────────────
mapfile -t PLAN < <(plan)
TODO=()
for svc in "${PLAN[@]}"; do
  if [[ -n "$ONLY" ]] && ! in_list "$svc" $ONLY; then continue; fi
  if in_list "$svc" $EXCLUDE; then log "skip $svc (excluded)"; continue; fi
  TODO+=("$svc")
done

if [[ "$MODE" == dry ]]; then
  log "Safe update plan (in this order; nothing is changed with --dry-run):"
  for svc in "${TODO[@]}"; do
    c=$(container_of "$svc"); st=$(cstate "$c")
    extra=""; deps=$(dependents_of "$svc" | xargs); [[ -n "$deps" ]] && extra=" · also recreates: $deps"
    echo "  $svc  [${IMAGE[$svc]}]  container: ${c:-?} ($st)${extra}"
  done
  echo "  state: $STATE_DIR"
  exit 0
fi

take_lock

RUN="$(date +%Y%m%d-%H%M%S)"; START=$(date '+%Y-%m-%dT%H:%M:%S%z')
UPDATED=(); UNCHANGED=(); PULL_FAILED=(); FAILED=""; REASON=""; RESULT=ok
log "Safe update $RUN: ${#TODO[@]} service(s), one at a time"
ulog run start "$RUN: ${TODO[*]:-nothing to do}"

for svc in "${TODO[@]}"; do
  image="${IMAGE[$svc]}"
  c=$(container_of "$svc")
  st=$(cstate "$c")
  if [[ "$st" != running ]]; then
    warn "$svc: container is $st, left alone (start it first if you want it updated)"
    state history "$RUN" "$svc" skipped "container $st" "$image" "" "" "" ""
    continue
  fi
  old_id=$(docker inspect -f '{{.Image}}' "$c")
  old_digest=$(image_digest "$old_id")
  if [[ -z "$old_digest" ]]; then   # not known locally: the digest recorded for this image id, if any
    IFS=$'\t' read -r _ kid kdigest <<< "$(state current "$svc")" || true
    [[ "${kid:-}" == "$old_id" ]] && old_digest="${kdigest:-}"
  fi

  log "$svc: pulling $image"
  if ! "${COMPOSE[@]}" pull --quiet "$svc" >/dev/null 2>&1; then
    warn "$svc: pull failed, keeps its current image"
    state history "$RUN" "$svc" pull_failed "pull failed" "$image" "$old_id" "" "$old_digest" ""
    PULL_FAILED+=("$svc")
    ulog "$svc" pull_failed "kept $(short "${old_digest:-$old_id}") (registry or network error)"
    continue
  fi
  new_id=$(docker image inspect -f '{{.Id}}' "$image" 2>/dev/null || true)
  if [[ -z "$new_id" || "$new_id" == "$old_id" ]]; then
    ok "$svc: already up to date"
    UNCHANGED+=("$svc")
    state good "$svc" "$image" "$old_id" "$old_digest"
    state history "$RUN" "$svc" unchanged "" "$image" "$old_id" "$old_id" "$old_digest" "$old_digest"
    continue
  fi
  new_digest=$(image_digest "$new_id")
  docker tag "$old_id" "$(keep_ref "$svc")" 2>/dev/null || true

  note_running_dependents "$svc"
  log "$svc: new image, recreating and checking (up to $((TIMEOUT + SETTLE))s)"
  why=""; rb_why=""
  if ! recreate "$svc"; then
    why="docker compose couldn't recreate it"
  elif ! why=$(check_with_dependents "$svc"); then
    :
  else
    why=""
  fi

  if [[ -z "$why" ]]; then
    ok "$svc: updated and healthy"
    ulog "$svc" updated "$(short "${old_digest:-$old_id}") → $(short "${new_digest:-$new_id}")"
    UPDATED+=("$svc")
    state good "$svc" "$image" "$new_id" "$new_digest"
    state history "$RUN" "$svc" updated "" "$image" "$old_id" "$new_id" "$old_digest" "$new_digest"
    continue
  fi

  # Broken: back to the old image, then stop the run.
  bad "$svc: $why"
  log "$svc: rolling back to ${old_digest:-$old_id}"
  FAILED="$svc"; REASON="$why"
  if restore_image "$image" "$old_id" "$old_digest" "$svc" && recreate "$svc" && rb_why=$(check_with_dependents "$svc"); then
    ok "$svc: rolled back, the old image works"
    RESULT=rolled_back
    ulog "$svc" rolled_back "$(short "${new_digest:-$new_id}") failed: $why; back on $(short "${old_digest:-$old_id}")"
    state history "$RUN" "$svc" rolled_back "$why" "$image" "$old_id" "$new_id" "$old_digest" "$new_digest"
    notify "🔁 Safe update on $(hostname): $svc's new image failed its checks ($why), so it's back on the old one. The update stopped there; the rest keep their current images.${UPDATED[*]:+ Updated before it: ${UPDATED[*]}.}"
  else
    rb_why="${rb_why:-the old image could not be restored}"
    bad "$svc: still broken after the rollback: $rb_why"
    RESULT=rollback_failed
    ulog "$svc" rollback_failed "$why; after rollback: $rb_why"
    state history "$RUN" "$svc" rollback_failed "$why; after rollback: $rb_why" "$image" "$old_id" "$new_id" "$old_digest" "$new_digest"
    notify "🔁❌ Safe update on $(hostname): $svc broke after its update ($why) and is STILL broken after rolling back ($rb_why). Look at it: docker logs $c"
  fi
  break
done

# Nothing broke, but some images couldn't be pulled: those services weren't updated.
if [[ "$RESULT" == ok && ${#PULL_FAILED[@]} -gt 0 ]]; then
  RESULT=pull_failed; FAILED="${PULL_FAILED[*]}"; REASON="pull failed (registry or network): not updated"
fi
state lastrun "$RUN" "$START" "$RESULT" "${UPDATED[*]:-}" "${UNCHANGED[*]:-}" "$FAILED" "$REASON"

ulog run "$RESULT" "$RUN: updated: ${UPDATED[*]:-none} · unchanged: ${#UNCHANGED[@]}${FAILED:+ · failed: $FAILED}"
echo
log "Safe update $RUN: $RESULT · updated: ${UPDATED[*]:-none} · unchanged: ${#UNCHANGED[@]}${FAILED:+ · failed: $FAILED}"
if [[ "$RESULT" != rolled_back && "$RESULT" != rollback_failed && ${#UPDATED[@]} -gt 0 ]]; then
  notify "✅ Safe update on $(hostname): ${UPDATED[*]} updated, all checks passed."
fi
if [[ "$RESULT" == pull_failed ]]; then
  notify "⚠️ Safe update on $(hostname): couldn't download the new image for ${PULL_FAILED[*]} (registry or network). They keep their current image."
fi
case "$RESULT" in
  ok) exit 0 ;;
  rolled_back) exit 1 ;;
  pull_failed) exit 3 ;;
  *) exit 2 ;;
esac
