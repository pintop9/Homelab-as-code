#!/usr/bin/env bash
# ==============================================================================
#  backup.sh: nightly copy of Hermes's memory (kagent-db) to the Samba drive
#
#    bash kagentdb/backup.sh            run once now
#    sudo bash kagentdb/install-backup.sh   nightly at 02:40 (systemd timer)
#
#  Writes to $KAGENT_BACKUP_DIR (default /mnt/HDD/backups/kagent-db, the "HDD" Samba
#  share, a different drive from the live data on /mnt/Giant). Per night:
#    kagent-<date>.dump          pg_dump -Fc of database kagent (all schemas, compressed)
#    kagent-globals-<date>.sql   the roles and logins kagent uses (password hashes, no plain text)
#  Keeps $KAGENT_BACKUP_KEEP days (default 14). Tells you on Telegram only when it fails.
#
#  Restore:
#    1. on the PC, stop kagent and wait until its controller pod is gone:
#         kubectl -n kagent scale deploy/kagent-controller --replicas=0
#         until ! kubectl -n kagent get pods -o name | grep -q kagent-controller; do sleep 2; done
#    2. on the Pi:
#         docker exec -i kagent-db psql -U kagent -d postgres < kagent-globals-<date>.sql   # "already exists" errors are fine
#         docker exec -i kagent-db pg_restore -U kagent -d kagent --clean --if-exists < kagent-<date>.dump
#    3. on the PC: kubectl -n kagent scale deploy/kagent-controller --replicas=1
#  The files are readable by local accounts (NTFS mount, umask 0022); over Samba only admin gets in.
# ==============================================================================
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONTAINER=${KAGENT_DB_CONTAINER:-kagent-db}
DEST=${KAGENT_BACKUP_DIR:-/mnt/HDD/backups/kagent-db}
KEEP=${KAGENT_BACKUP_KEEP:-14}
STAMP=$(date +%F)

notify() {   # Telegram message to the owner, using the bot's own .env (same as pi-deploy.sh)
  local env="$REPO/scripts/gsbot/.env" token chat
  [[ -f "$env" ]] || return 0
  token=$(grep -E '^TELEGRAM_BOT_TOKEN=' "$env" | head -1 | cut -d= -f2- | tr -d '"'"'"' \r')
  chat=$(grep -E '^TELEGRAM_ALLOWED_USER_ID=' "$env" | head -1 | cut -d= -f2- | tr -d '"'"'"' \r')
  [[ -n "$token" && -n "$chat" ]] || return 0
  curl -s -m 15 "https://api.telegram.org/bot${token}/sendMessage" \
    --data-urlencode "chat_id=${chat}" --data-urlencode "text=$1" >/dev/null || true
}
fail() { echo "✘ $*" >&2; notify "🧠❌ Hermes memory backup failed: $*"; exit 1; }

# The drive must really be mounted: otherwise the dump would fill the SD card under /mnt/HDD.
mount_root=${KAGENT_BACKUP_MOUNT:-$(cut -d/ -f1-3 <<<"$DEST")}
mountpoint -q "$mount_root" || fail "$mount_root isn't mounted"
[[ "$(docker inspect -f '{{.State.Running}}' "$CONTAINER" 2>/dev/null)" == true ]] || fail "$CONTAINER isn't running"
mkdir -p "$DEST" || fail "can't create $DEST"
# One run at a time: a manual run during the nightly one would share the .part files
exec 9>"$DEST/.backup.lock"
flock -n 9 || { echo "another backup is running; skipping"; exit 0; }
# Right after a reboot (the Persistent catch-up run) Postgres can still be starting
for _ in $(seq 60); do docker exec "$CONTAINER" pg_isready -q -U kagent -d kagent && break; sleep 2; done
docker exec "$CONTAINER" pg_isready -q -U kagent -d kagent || fail "$CONTAINER isn't accepting connections"

dump="$DEST/kagent-$STAMP.dump" globals="$DEST/kagent-globals-$STAMP.sql"
# Written under a temporary name and renamed at the end, so a half-written file never looks like a backup
docker exec "$CONTAINER" pg_dump -U kagent -d kagent -Fc > "$dump.part" \
  || { rm -f "$dump.part"; fail "pg_dump failed"; }
docker exec "$CONTAINER" pg_dumpall -U kagent --globals-only > "$globals.part" \
  || { rm -f "$dump.part" "$globals.part"; fail "pg_dumpall --globals-only failed"; }
# Read the whole archive back, every data block included (to /dev/null: no database touched)
docker exec -i "$CONTAINER" pg_restore -f /dev/null < "$dump.part" >/dev/null 2>&1 \
  || { rm -f "$dump.part" "$globals.part"; fail "the new dump can't be read back"; }
mv -f "$dump.part" "$dump"; mv -f "$globals.part" "$globals"
chmod 600 "$dump" "$globals" 2>/dev/null || true    # no-op on NTFS; admin is the Pi's only account

# Keep the last $KEEP days of files
find "$DEST" -maxdepth 1 -type f \( -name 'kagent-*.dump' -o -name 'kagent-globals-*.sql' \) \
  -mtime +"$KEEP" -delete
find "$DEST" -maxdepth 1 -type f -name '*.part' -mtime +1 -delete

echo "✔ $(du -h "$dump" | cut -f1) → $dump (+ globals); keeping $KEEP days in $DEST"
