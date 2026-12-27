#!/usr/bin/env bash
# ==============================================================================
#  pihole-backup.sh: weekly copy of Pi-hole's settings to a drive other than the HDD
#
#    bash scripts/pihole-backup.sh                      back up once now
#    bash scripts/pihole-backup.sh --restore FILE       put a backup back (asks first)
#    sudo bash scripts/install-pihole-backup.sh         every Sunday at 02:20 (systemd timer)
#
#  Uses Pi-hole v6's own Teleporter (pihole-FTL --teleporter): blocklists, allow/deny lists,
#  groups, clients and every setting in pihole.toml, the admin password hash included.
#  Not the query history. Writes pihole-teleporter-<date>.zip to $PIHOLE_BACKUP_DIR
#  (default /mnt/Crucial_SSD/backups/pihole) and keeps the newest $PIHOLE_BACKUP_KEEP (default 8).
#  Refuses, and tells you on Telegram, when that folder is on the same drive as Pi-hole's own
#  data (/mnt/HDD), when its drive isn't mounted, or when the pihole container isn't running.
#
#  Restore (into the running container; it can be a freshly started, empty Pi-hole):
#    bash scripts/pihole-backup.sh --restore /mnt/Crucial_SSD/backups/pihole/pihole-teleporter-<date>.zip
#  It imports the zip, then rebuilds the blocklists (pihole -g). The same by hand:
#    docker exec -i pihole sh -c 'cat > /tmp/r.zip && pihole-FTL --teleporter /tmp/r.zip; rm -f /tmp/r.zip' < FILE
#    docker exec pihole pihole -g
#  The admin password comes back too: log in with the one you had when the backup was made.
#  FTLCONF_* values in docker-compose.yml still win over the restored settings.
#
#  Env: PIHOLE_CONTAINER (pihole) · PIHOLE_BACKUP_DIR · PIHOLE_BACKUP_KEEP (8)
#       PIHOLE_BACKUP_MOUNT  the drive that must be mounted (default: first two parts of the folder)
#       PIHOLE_LIVE_DIR      Pi-hole's own data (default: the container's /etc/pihole mount)
# ==============================================================================
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONTAINER=${PIHOLE_CONTAINER:-pihole}
DEST=${PIHOLE_BACKUP_DIR:-/mnt/Crucial_SSD/backups/pihole}
KEEP=${PIHOLE_BACKUP_KEEP:-8}
STAMP=$(date +%F)

notify() {   # Telegram message to the owner, using the bot's own .env (same as kagentdb/backup.sh)
  local env="${PIHOLE_BACKUP_NOTIFY_ENV:-$REPO/scripts/gsbot/.env}" token chat
  [[ -f "$env" ]] || return 0
  token=$(grep -E '^TELEGRAM_BOT_TOKEN=' "$env" | head -1 | cut -d= -f2- | tr -d '"'"'"' \r')
  chat=$(grep -E '^TELEGRAM_ALLOWED_USER_ID=' "$env" | head -1 | cut -d= -f2- | tr -d '"'"'"' \r')
  [[ -n "$token" && -n "$chat" ]] || return 0
  curl -s -m 15 "https://api.telegram.org/bot${token}/sendMessage" \
    --data-urlencode "chat_id=${chat}" --data-urlencode "text=$1" >/dev/null || true
}
fail() { echo "✘ $*" >&2; notify "🚫❌ Pi-hole backup failed: $*"; exit 1; }
die() { echo "✘ $*" >&2; exit 1; }
running() { [[ "$(docker inspect -f '{{.State.Running}}' "$CONTAINER" 2>/dev/null)" == true ]]; }

# A real Teleporter zip: readable, every entry's CRC good, settings and lists both inside
check_zip() {
  python3 -I - "$1" <<'PY'
import sys, zipfile
try:
    with zipfile.ZipFile(sys.argv[1]) as z:
        bad = z.testzip()
        names = set(z.namelist())
except (OSError, zipfile.BadZipFile) as e:
    sys.exit(f"not a zip: {e}")
if bad:
    sys.exit(f"damaged entry {bad}")
missing = {"etc/pihole/pihole.toml", "etc/pihole/gravity.db"} - names
if missing:
    sys.exit("missing " + ", ".join(sorted(missing)))
PY
}

if [[ "${1:-}" == "--restore" ]]; then
  file=${2:-}; [[ -n "$file" ]] || die "usage: $0 --restore FILE [--yes]"
  [[ -f "$file" ]] || die "$file not found"
  why=$(check_zip "$file" 2>&1) || die "$file isn't a Pi-hole Teleporter backup ($why)"
  running || die "$CONTAINER isn't running; start it first (docker compose up -d pihole)"
  if [[ "${3:-}" != "--yes" ]]; then
    [[ -t 0 ]] || die "not a terminal: add --yes to restore without asking"
    echo "This replaces $CONTAINER's blocklists, allow/deny lists, groups, clients and settings"
    echo "(admin password included) with $file."
    read -r -p "Type yes to go on: " answer
    [[ "$answer" == yes ]] || die "cancelled, nothing changed"
  fi
  out=$(docker exec -i "$CONTAINER" sh -c \
    'd=$(mktemp -d) && cat > "$d/restore.zip" && pihole-FTL --teleporter "$d/restore.zip"; rc=$?; rm -rf "$d"; exit $rc' \
    < "$file" 2>&1) || die "the import failed: $out"
  grep -v 'FTLCONF' <<<"$out" || true
  # The import brings back the list addresses; gravity downloads them again (needs internet)
  docker exec "$CONTAINER" pihole -g >/dev/null 2>&1 \
    || { echo "! couldn't rebuild the blocklists now; run: docker exec $CONTAINER pihole -g" >&2
         docker exec "$CONTAINER" pihole reloadlists >/dev/null 2>&1 || true; }
  echo "✔ restored $file into $CONTAINER"
  exit 0
fi
[[ $# -eq 0 ]] || die "usage: $0 [--restore FILE [--yes]]"
[[ "$KEEP" =~ ^[1-9][0-9]*$ ]] || fail "PIHOLE_BACKUP_KEEP must be a whole number of 1 or more"

# The drive must really be mounted: otherwise the backup would land on the SD card under /mnt
mount_root=${PIHOLE_BACKUP_MOUNT:-$(cut -d/ -f1-3 <<<"$DEST")}
mountpoint -q "$mount_root" || fail "$mount_root isn't mounted"
running || fail "$CONTAINER isn't running"
mkdir -p "$DEST" || fail "can't create $DEST"
# A backup on the drive Pi-hole itself lives on dies with that drive: refuse it
live=${PIHOLE_LIVE_DIR:-$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/etc/pihole"}}{{.Source}}{{end}}{{end}}' "$CONTAINER" 2>/dev/null || true)}
[[ -n "$live" ]] || fail "can't tell where $CONTAINER keeps /etc/pihole"
live_dev=$(stat -c %d "$live") || fail "can't read $live"
[[ "$(stat -c %d "$DEST")" != "$live_dev" ]] || fail "$DEST is on the same drive as Pi-hole's data ($live)"
# One run at a time: a manual run during the weekly one would share the .part file
exec 9>"$DEST/.backup.lock"
flock -n 9 || { echo "another backup is running; skipping"; exit 0; }

zip="$DEST/pihole-teleporter-$STAMP.zip"
# Teleporter writes into the current directory and prints notes on stdout: make it in a fresh
# folder inside the container, stream only the zip out, and remove the folder.
# Written under a temporary name and renamed at the end, so a half-written file never looks like a backup
# A time limit well inside the unit's TimeoutStartSec (10 min): on 2026-12-20 Docker was busy recreating a
# container every few seconds, this hung, and systemd killed the backup without a word to Telegram.
EXPORT_TIMEOUT=${PIHOLE_BACKUP_EXPORT_TIMEOUT:-300}
rc=0
timeout "$EXPORT_TIMEOUT" docker exec "$CONTAINER" sh -c \
  'd=$(mktemp -d) && cd "$d" && pihole-FTL --teleporter >/dev/null && cat "$d"/*.zip; rc=$?; rm -rf "$d"; exit $rc' \
  > "$zip.part" || rc=$?   # set -e: keep going to report it
if ((rc == 124)); then rm -f "$zip.part"; fail "the export took over ${EXPORT_TIMEOUT}s (Docker busy?); the next run tries again"; fi
((rc == 0)) || { rm -f "$zip.part"; fail "pihole-FTL --teleporter failed"; }
[[ -s "$zip.part" ]] || { rm -f "$zip.part"; fail "the export is empty"; }
why=$(check_zip "$zip.part" 2>&1) || { rm -f "$zip.part"; fail "the export isn't a good zip: $why"; }
mv -f "$zip.part" "$zip"
chmod 600 "$zip" 2>/dev/null || true    # it holds the admin password hash; no-op on NTFS

# Keep the newest $KEEP backups; only this script's own files are ever deleted
find "$DEST" -maxdepth 1 -type f -name 'pihole-teleporter-[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9].zip' -printf '%f\n' \
  | sort -r | tail -n +"$((KEEP + 1))" | while read -r old; do rm -f -- "$DEST/$old"; done
find "$DEST" -maxdepth 1 -type f -name 'pihole-teleporter-*.zip.part' -mtime +1 -delete

echo "✔ $(du -h "$zip" | cut -f1) → $zip; keeping the newest $KEEP in $DEST"
