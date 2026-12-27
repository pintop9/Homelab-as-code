#!/usr/bin/env bash
# Start the stack's containers on a throwaway Linux machine (Claude's cloud computer, a spare VM)
# and check each one really works, as the Pi's own arm64 images by default.
#
#   scripts/ci/sandbox-test.sh                  # containers this branch touches (vs origin/main)
#   scripts/ci/sandbox-test.sh sonarr radarr    # these (plus what they need)
#   scripts/ci/sandbox-test.sh --all            # every container CI can start
#   scripts/ci/sandbox-test.sh --native ...     # the machine's own architecture (faster, not the Pi's)
#
# It sets up what it needs itself, each time (a cloud computer starts fresh): Docker's daemon if none
# answers (through the machine's HTTPS proxy, when it has one) and, for arm64 on an x86 machine,
# qemu-user-static and its binfmt entry, so Docker runs arm64 images by emulation. Emulated containers
# start many times slower than on the Pi: this shows whether they start and work, not how fast.
# The checks themselves are scripts/ci/smoke.sh's (dummy env files, empty folders, no secret read).
#
# Never on the Pi or any machine with the real stack or its data: smoke.sh creates /mnt/HDD and
# /storage folders and chowns them, so this refuses to start when those are real mounts, when a
# real-stack container exists, or when the bot's real settings are in this checkout.
#
# Settings: SANDBOX_BASE (ref to compare with, default origin/main), SANDBOX_BATCH (containers started
# per round, default 6), SMOKE_WAIT (seconds a container gets to come up: 900 emulated, 240 native).
set -uo pipefail
cd "$(dirname "$0")/../.."

ARCH=arm64
ALL=0
args=()
for a in "$@"; do
  case "$a" in
    --native) ARCH=native ;;
    --all)    ALL=1 ;;
    -h|--help) sed -n '2,21p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    -*)       echo "unknown option: $a" >&2; exit 2 ;;
    *)        args+=("$a") ;;
  esac
done
BASE=${SANDBOX_BASE:-origin/main}
BATCH=${SANDBOX_BATCH:-6}

die() { echo "::error::$*" >&2; exit 1; }

# --- never where the real stack lives -------------------------------------------------------------
refuse_real_machine() {
  local d
  for d in /mnt/HDD /mnt/Giant /storage; do
    if mountpoint -q "$d" && [ "$(findmnt -no FSTYPE "$d" 2>/dev/null)" != tmpfs ]; then
      die "$d is a real mount here: this looks like the Pi (or a machine with its drives). Run this on a throwaway machine."
    fi
  done
  [ -f scripts/gsbot/.env ] && die "scripts/gsbot/.env exists in this checkout: this looks like the Pi. Run this on a throwaway machine."
  [ -d /etc/gsbot-ci ] && die "/etc/gsbot-ci exists: this is the Pi's CI runner. Run this on a throwaway machine."
  return 0
}

# --- Docker ----------------------------------------------------------------------------------------
start_docker() {
  docker info >/dev/null 2>&1 && return 0
  command -v dockerd >/dev/null || die "no Docker here (dockerd missing)"
  echo "▸ starting Docker's daemon"
  sudo -n true 2>/dev/null || die "starting Docker needs sudo without a password"
  # the daemon pulls images itself, so it needs the proxy settings too
  sudo env HTTPS_PROXY="${HTTPS_PROXY:-${https_proxy:-}}" HTTP_PROXY="${HTTP_PROXY:-${http_proxy:-}}" \
    NO_PROXY="${NO_PROXY:-${no_proxy:-}}" nohup dockerd >/tmp/sandbox-dockerd.log 2>&1 &
  local pid=$! i
  for i in $(seq 1 30); do
    kill -0 "$pid" 2>/dev/null || break       # dockerd (or sudo) already exited: no point waiting
    [ -S /var/run/docker.sock ] && sudo docker info >/dev/null 2>&1 && break
    sleep 1
  done
  if ! sudo docker info >/dev/null 2>&1; then
    # stop the half-started daemon, so a failed start leaves nothing running behind it
    sudo pkill -TERM -P "$pid" 2>/dev/null; sudo kill -TERM "$pid" 2>/dev/null
    tail -20 /tmp/sandbox-dockerd.log
    die "Docker's daemon didn't start (log: /tmp/sandbox-dockerd.log)"
  fi
  # this machine is throwaway: let this user reach the socket without sudo, as smoke.sh expects
  sudo chmod 666 /var/run/docker.sock
  docker info >/dev/null 2>&1 || die "can't reach Docker's socket"
}

# node-exporter mounts / with rslave, which Docker refuses unless / is a shared mount. It is on a
# normal VM; a container-based machine (Claude's cloud computer) often has it private.
shared_root() {
  [ "$(findmnt -no PROPAGATION / 2>/dev/null)" = shared ] && return 0
  sudo mount --make-rshared / || die "couldn't make / a shared mount (node-exporter needs it)"
}

# --- arm64 on an x86 machine -----------------------------------------------------------------------
setup_arm64() {
  if [ "$(uname -m)" = aarch64 ]; then echo "▸ arm64 machine: no emulation needed"; return 0; fi
  if docker run --rm --platform linux/arm64 alpine:3.20 uname -m 2>/dev/null | grep -qx aarch64; then
    echo "▸ arm64 emulation already works"; return 0
  fi
  echo "▸ setting up arm64 emulation (qemu-user-static)"
  if [ ! -f /usr/lib/binfmt.d/qemu-aarch64.conf ]; then
    sudo DEBIAN_FRONTEND=noninteractive apt-get update -qq >/dev/null &&
      sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq qemu-user-static >/dev/null ||
      die "couldn't install qemu-user-static"
  fi
  mountpoint -q /proc/sys/fs/binfmt_misc || sudo mount -t binfmt_misc binfmt_misc /proc/sys/fs/binfmt_misc ||
    die "couldn't mount binfmt_misc"
  [ -e /proc/sys/fs/binfmt_misc/qemu-aarch64 ] ||
    sudo sh -c 'cat /usr/lib/binfmt.d/qemu-aarch64.conf > /proc/sys/fs/binfmt_misc/register' ||
    die "couldn't register qemu-aarch64"
  docker run --rm --platform linux/arm64 alpine:3.20 uname -m 2>/dev/null | grep -qx aarch64 ||
    die "arm64 emulation doesn't work on this machine"
  echo "▸ arm64 emulation works"
}

# --- which containers ------------------------------------------------------------------------------
dummy_env() {   # affected.py reads the compose file, which needs these to exist (never overwrites)
  local f
  for f in qbittorrent/vpn.env cloudflared/tunnel.env kagentdb/db.env watchsync/watchsync.env; do
    [ -f "$f" ] || cp "$f.example" "$f"
  done
}

pick() {
  if [ "$ALL" = 1 ]; then python3 scripts/ci/affected.py --all
  elif [ ${#args[@]} -gt 0 ]; then printf '%s\n' "${args[@]}"
  else
    git rev-parse -q --verify "$BASE" >/dev/null || git fetch -q origin main ||
      die "can't find $BASE to compare with (set SANDBOX_BASE)"
    python3 scripts/ci/affected.py "$(git merge-base "$BASE" HEAD)"
  fi
}

cleanup() {
  docker compose -p pismoke --profile '*' -f docker-compose.yml -f scripts/ci/compose.ci.yml down -v --remove-orphans >/dev/null 2>&1
  fresh_data
}

# Each round starts with empty app data, as on a fresh GitHub runner: smoke.sh mounts a small tmpfs on
# /storage and /mnt/Giant when they aren't mounts, and this puts one on /mnt/HDD. Dropping them throws
# the data away, so a half-made database from an earlier run (Postgres's, on /mnt/Giant) can't stop the
# next one. Only tmpfs is ever unmounted (refuse_real_machine stops at any other mount there).
fresh_data() {
  local d
  for d in /mnt/Giant /storage /mnt/HDD; do
    [ "$(findmnt -no FSTYPE "$d" 2>/dev/null)" = tmpfs ] && sudo umount -l "$d"
  done
  sudo mkdir -p /mnt/HDD && sudo mount -t tmpfs -o size=4g tmpfs /mnt/HDD || die "couldn't put a tmpfs on /mnt/HDD"
}

# Emulation runs qemu inside each container's cgroup, many times slower than the Pi's own CPU: with the
# Pi's caps healthy containers get killed (64 MB for the small exporters), start too slowly (Grafana's
# 0.5 CPU) or miss their health check's timeout. So, only while emulated, each container gets twice its
# memory cap plus 256 MB, every CPU of this machine, and a health check that may take a minute (10 minutes
# to start), and never under 1 GB: qemu keeps its translated code in that memory too, and Grafana's big
# binary filled 640 MB. Memory and CPU caps are only tested with --native. The containers in NATIVE_ONLY
# run as this machine's own images: FlareSolverr's Chromium can't start under qemu-user ("unable to connect
# to renderer"), and Radarr, Jackett and Jellyfin (.NET) crash at start there (segfaults, a NullReference in
# Main) while they start fine natively; Sonarr and Bazarr do run emulated.
NATIVE_ONLY="flaresolverr radarr jackett jellyfin"
emulation_room() {
  local out=$1
  docker compose --profile '*' -f docker-compose.yml -f scripts/ci/compose.ci.yml config --format json |
    NATIVE_ONLY="$NATIVE_ONLY" CPUS="$(nproc)" python3 -c '
import json, os, sys
services = json.load(sys.stdin)["services"]
native = set(os.environ["NATIVE_ONLY"].split())
print("services:")
for name, s in sorted(services.items()):
    print(f"  {name}:")
    if name in native:
        print("    platform: linux/amd64")
    limit, cpus = s.get("mem_limit"), os.environ["CPUS"]
    if limit:
        print(f"    mem_limit: {max(int(limit) * 2 + 256 * 1024 * 1024, 1024 * 1024 * 1024)}")
    if s.get("cpus"):
        print(f"    cpus: {cpus}")
    if s.get("healthcheck", {}).get("test"):
        print("    healthcheck:\n      timeout: 60s\n      start_period: 600s")
' > "$out" || die "couldn't read the caps from docker-compose.yml"
}

main() {
  refuse_real_machine
  start_docker
  shared_root
  if [ "$ARCH" = arm64 ]; then
    setup_arm64
    export DOCKER_DEFAULT_PLATFORM=linux/arm64
    export SMOKE_WAIT=${SMOKE_WAIT:-900} SMOKE_CURL_TIMEOUT=${SMOKE_CURL_TIMEOUT:-60}
    if [ "$(uname -m)" != aarch64 ]; then
      dummy_env
      EXTRA=$(mktemp --suffix=.yml)
      emulation_room "$EXTRA"
      export SMOKE_COMPOSE_EXTRA=$EXTRA
      echo "▸ emulated: more memory, CPU and health check time; caps are only tested with --native; $NATIVE_ONLY run native"
    fi
  else
    export SMOKE_WAIT=${SMOKE_WAIT:-240}
  fi
  dummy_env
  fresh_data
  local list
  mapfile -t list < <(pick | grep -v '^$' | sort -u)
  if [ ${#list[@]} -eq 0 ]; then echo "No container is affected: nothing to start."; exit 0; fi
  echo "▸ testing as ${DOCKER_DEFAULT_PLATFORM:-$(uname -m)}: ${list[*]}"
  LOG=$(mktemp)
  T0=$SECONDS
  trap 'cleanup; rm -f "$LOG" "${EXTRA:-}"' EXIT

  # every profile on, so a round can start what a container needs (qBittorrent, Jackett: gluetun)
  # even when that sits in another round; `up <names>` still starts only those and what they need
  export COMPOSE_PROFILES='*'
  local size=$BATCH fail=0 i rounds=()
  for ((i = 0; i < ${#list[@]}; i += size)); do
    local part=("${list[@]:i:size}")
    echo "::group::round: ${part[*]}"
    bash scripts/ci/smoke.sh "${part[@]}" 2>&1 | tee "$LOG"
    [ "${PIPESTATUS[0]}" = 0 ] || fail=1
    # one line per container: smoke.sh's "✅ name" or "::error title=name::name <what went wrong>"
    mapfile -t -O "${#rounds[@]}" rounds < <(sed -n -e 's/^\(✅ .*\)$/\1/p' -e 's/^::error title=[^:]*::\(.*\)$/❌ \1/p' "$LOG")
    echo "::endgroup::"
    cleanup
  done
  echo
  echo "Sandbox test (${DOCKER_DEFAULT_PLATFORM:-$(uname -m)}), $(( (SECONDS - T0) / 60 )) min:"
  printf '  %s\n' "${rounds[@]}"
  exit $fail
}

main
