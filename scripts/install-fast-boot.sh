#!/usr/bin/env bash
# Make the Pi's apps come back sooner after a power cut. Measured on 2026-12-25: Pi-hole 3:12, Plex 4:20 and
# Jellyfin 9:33 after power-on, with Docker waiting 1:50 for the check of the 22 TB drive.
#  1. Docker no longer waits for the media drives. They still start mounting at the same moment. Each drive is
#     an automount: an app that opens one before it is mounted waits for it, and never sees the empty folder
#     underneath. Only done when every pool really is an automount; otherwise Docker keeps waiting.
#  2. pi-boot-priority.service: Plex and Jellyfin get the CPU first (scripts/boot/boot_priority.py).
#  3. Each time Docker stops, what was running is saved (scripts/boot/docker-stopped.sh).
# Nothing is restarted now: it all takes effect at the next start of the Pi.
# Usage: sudo bash scripts/install-fast-boot.sh [--status | --remove]
set -euo pipefail

ROOT="${FAST_BOOT_ROOT:-}"          # the tests' stand-in for /
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
POOLS=${POOLS:-"/storage/movies /storage/shows"}
DROPINS=$ROOT/etc/systemd/system/docker.service.d
WAIT=$DROPINS/10-wait-for-storage-pools.conf
TRACE=$DROPINS/20-who-stopped-docker.conf
UNIT=$ROOT/etc/systemd/system/pi-boot-priority.service
LIB=$ROOT/usr/local/lib/pi-boot
LOGS=$ROOT/var/log/pi-boot
SAVED=$LIB/10-wait-for-storage-pools.conf.before      # the old rule, for --remove

waits() { [[ -f $WAIT ]] && grep -qE '^(RequiresMountsFor=|Requires=|BindsTo=|After=.*\.mount)' "$WAIT"; }

status() {
  if waits; then echo "Docker waits for the media drives at start ($WAIT)"
  else echo "Docker doesn't wait for the media drives"; fi
  [[ -f $UNIT ]] && echo "Plex and Jellyfin get the CPU first after a start" || echo "pi-boot-priority.service isn't installed"
  [[ -f $TRACE ]] && echo "Docker's stops are recorded in $LOGS" || echo "Docker's stops aren't recorded"
  local last; last=$(ls -1 "$LOGS"/start-*.txt 2>/dev/null | tail -1 || true)
  [[ -z $last ]] || { echo; echo "Last start ($(basename "$last")):"; cat "$last"; }
}

case "${1:-}" in
  --status) status; exit 0 ;;
  ""|--remove) ;;
  *) echo "Usage: sudo bash $0 [--status | --remove]"; exit 1 ;;
esac
[[ $EUID -eq 0 || -n $ROOT ]] || { echo "Run with sudo: sudo bash $0"; exit 1; }

# Written under a temporary name and moved into place, so systemd never reads half a file
put() {   # put <path> <mode>, text on stdin
  local tmp; tmp=$(mktemp "$1.XXXXXX"); cat > "$tmp"; chmod "$2" "$tmp"; mv -f "$tmp" "$1"
}

if [[ "${1:-}" == "--remove" ]]; then
  systemctl disable --now pi-boot-priority.service 2>/dev/null || true
  rm -f "$UNIT" "$TRACE"
  if [[ -f $SAVED ]]; then put "$WAIT" 644 < "$SAVED"; echo "✔ Docker waits for the media drives again, as before"; fi
  rm -f "$SAVED" "$LIB/boot_priority.py" "$LIB/docker-stopped.sh"
  rmdir "$LIB" 2>/dev/null || true
  systemctl daemon-reload
  echo "✔ removed (the logs stay in $LOGS)"; exit 0
fi

mkdir -p "$DROPINS" "$LIB" "$LOGS"
put "$LIB/boot_priority.py" 755 < "$HERE/boot/boot_priority.py"
put "$LIB/docker-stopped.sh" 755 < "$HERE/boot/docker-stopped.sh"

# 1. the drives
mounts="" not_auto=""
for p in $POOLS; do
  unit=$(systemd-escape --path --suffix=mount "$p")
  mounts+=" $unit"
  systemctl is-active --quiet "${unit%.mount}.automount" || not_auto+=" $p"
done
if [[ -n $not_auto ]]; then
  echo "! not an automount:$not_auto. Docker keeps its rule for the drives: an app could see an empty folder."
else
  if waits && [[ ! -f $SAVED ]]; then put "$SAVED" 644 < "$WAIT"; fi
  put "$WAIT" 644 <<EOF
# scripts/install-fast-boot.sh: start mounting the pools together with Docker, but don't wait for them (no After=).
# They are automounts: an app that opens one too early waits for it and never sees the empty folder underneath.
[Unit]
Wants=${mounts# }
EOF
  echo "✔ Docker no longer waits for the media drives at start"
fi

# 2. Plex and Jellyfin first
put "$UNIT" 644 <<EOF
[Unit]
Description=After a start: Plex and Jellyfin get the CPU before the background apps
After=docker.service

[Service]
ExecStart=/usr/bin/python3 -I /usr/local/lib/pi-boot/boot_priority.py
RuntimeMaxSec=1200

[Install]
WantedBy=multi-user.target
EOF

# 3. who stopped Docker
put "$TRACE" 644 <<EOF
# scripts/install-fast-boot.sh: saves what was running when Docker stops. "-": a failure here changes nothing for Docker.
[Service]
ExecStopPost=-/usr/local/lib/pi-boot/docker-stopped.sh
EOF

systemctl daemon-reload
systemctl enable pi-boot-priority.service
echo "✔ installed. Nothing was restarted: it takes effect at the next start of the Pi."
echo "  After that start, the times are in /var/log/pi-boot (sudo bash scripts/install-fast-boot.sh --status)"
