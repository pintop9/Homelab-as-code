#!/usr/bin/env bash
# Raise the Pi's inotify limits, so Jellyfin and Plex can watch every media folder for new files.
# The default (about 30 000 watches on a 4 GB Pi) ran out on 2026-12-22: Jellyfin alone held 30 117,
# its log said "The configured user limit (30599) on the number of inotify watches has been reached",
# and new files then didn't show up until a full library scan.
# The same two values as scripts/pi-recovery-setup.sh writes on a rebuilt Pi.
# Applied at once (no reboot). Jellyfin only sets up its folder watchers when it starts, so it is
# restarted when it started before the limits were raised: the limit was raised just now, or the limits
# file is newer than Jellyfin's start (a restart put off earlier). Not when it already started with the
# raised limits (nothing changes for it), and not while it records or plays through ffmpeg: on 2026-12-25
# this restart cut a Live TV recording in two, with 5 minutes lost. Then the step fails with a line to
# run it again later, and that run does the restart.
# Usage: sudo bash scripts/install-inotify-limits.sh [--status | --remove]
set -euo pipefail

# INOTIFY_CONF and INOTIFY_PROC: the tests' stand-ins for the two paths (scripts/tests/test_inotify_limits.py)
CONF="${INOTIFY_CONF:-/etc/sysctl.d/90-media-inotify.conf}"
PROC="${INOTIFY_PROC:-/proc/sys/fs/inotify}"
WATCHES=524288
INSTANCES=512

status() {
  echo "max_user_watches   = $(cat "$PROC/max_user_watches")"
  echo "max_user_instances = $(cat "$PROC/max_user_instances")"
  [[ -f $CONF ]] && echo "$CONF is in place" || echo "$CONF isn't installed"
}

case "${1:-}" in
  --status) status; exit 0 ;;
  ""|--remove) ;;
  *) echo "Usage: sudo bash $0 [--status | --remove]"; exit 1 ;;
esac
[[ $EUID -eq 0 || -n "${INOTIFY_CONF:-}" ]] || { echo "Run with sudo: sudo bash $0"; exit 1; }

if [[ "${1:-}" == "--remove" ]]; then
  rm -f "$CONF"
  echo "✔ $CONF removed. The running limits stay until the next reboot."; exit 0
fi

before=$(cat "$PROC/max_user_watches")

# Written under a temporary name and moved into place, so sysctl never reads half a file
tmp=$(mktemp "$CONF.XXXXXX")
trap 'rm -f "$tmp"' EXIT
cat > "$tmp" <<SYSCTL
# Jellyfin and Plex watch every media folder (scripts/install-inotify-limits.sh)
fs.inotify.max_user_watches=$WATCHES
fs.inotify.max_user_instances=$INSTANCES
SYSCTL
chmod 644 "$tmp"
# An unchanged file is left as it is: its time says when the limits were raised (see the restart below)
cmp -s "$tmp" "$CONF" || mv -f "$tmp" "$CONF"
sysctl -q -p "$CONF"
status

if command -v docker >/dev/null \
   && [[ "$(docker inspect -f '{{.State.Running}}' jellyfin 2>/dev/null)" == true ]]; then
  # Did Jellyfin start after the limits were raised? Then its watchers are already set up with them.
  started=$(date -d "$(docker inspect -f '{{.State.StartedAt}}' jellyfin 2>/dev/null)" +%s 2>/dev/null || echo 0)
  raised=$(stat -c %Y "$CONF")
  # read whole before the search: a search that stops at its first match would end `docker top` early,
  # and with pipefail that reads as "no ffmpeg"
  procs=$(docker top jellyfin 2>/dev/null || true)
  if (( before >= WATCHES && started >= raised )); then
    echo "✔ Jellyfin started with the raised limits: it is left running."
    echo "  If new files still don't show up, restart it when nobody watches: docker restart jellyfin"
  elif grep -q ffmpeg <<<"$procs"; then
    echo "✔ inotify limits raised"
    echo "! Jellyfin is recording or playing right now, so it was not restarted."
    echo "  It watches its folders again after a restart: run this step again when it is idle."
    exit 1
  elif docker restart jellyfin >/dev/null; then echo "✔ Jellyfin restarted: it watches its folders again"
  else echo "! couldn't restart Jellyfin; run: docker restart jellyfin"; fi
fi
echo "✔ inotify limits raised"
