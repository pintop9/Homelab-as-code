#!/usr/bin/env bash
# ==============================================================================
#  install-backup.sh: back up Hermes's memory (kagent-db) to the Samba drive every night
#
#    sudo bash kagentdb/install-backup.sh            install (02:40 every night) and run once now
#    sudo bash kagentdb/install-backup.sh --remove   remove the timer (backups already made stay)
#
#  Runs kagentdb/backup.sh as the user who owns the repo. Status:
#    systemctl list-timers kagent-backup.timer      journalctl -u kagent-backup -n 20
# ==============================================================================
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Run with sudo: sudo bash $0"; exit 1; }

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
USER_NAME="$(stat -c %U "$REPO")"
UNIT=kagent-backup

if [[ "${1:-}" == "--remove" ]]; then
  systemctl disable --now "$UNIT.timer" 2>/dev/null || true
  rm -f "/etc/systemd/system/$UNIT.service" "/etc/systemd/system/$UNIT.timer"
  systemctl daemon-reload
  echo "✔ nightly Hermes memory backup removed (files in the backup folder are kept)"; exit 0
fi
[[ "$USER_NAME" != root ]] || { echo "✘ $REPO is owned by root; it should belong to your normal user."; exit 1; }

cat > "/etc/systemd/system/$UNIT.service" <<EOF
[Unit]
Description=Back up Hermes's memory (kagent-db) to the Samba drive
After=docker.service local-fs.target
RequiresMountsFor=/mnt/HDD

[Service]
Type=oneshot
User=$USER_NAME
SupplementaryGroups=docker
WorkingDirectory=$REPO
ExecStart=/bin/bash $REPO/kagentdb/backup.sh
Nice=10
IOSchedulingClass=idle
TimeoutStartSec=30min
EOF

# 02:40: away from the weekly maintenance (Sunday 03:00); Persistent catches up after a power cut
cat > "/etc/systemd/system/$UNIT.timer" <<EOF
[Unit]
Description=Nightly backup of Hermes's memory

[Timer]
OnCalendar=*-*-* 02:40
RandomizedDelaySec=5min
Persistent=true

[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl enable --now "$UNIT.timer"
echo "✔ timer installed: every night at 02:40"
echo "▸ running it once now…"
systemctl start "$UNIT.service" && journalctl -u "$UNIT.service" -n 5 --no-pager -o cat || {
  echo "✘ the first backup failed:"; journalctl -u "$UNIT.service" -n 20 --no-pager -o cat; exit 1; }
echo
echo "Status:    systemctl list-timers $UNIT.timer"
echo "Last runs: journalctl -u $UNIT -n 20"
