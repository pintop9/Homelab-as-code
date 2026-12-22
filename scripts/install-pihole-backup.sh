#!/usr/bin/env bash
# ==============================================================================
#  install-pihole-backup.sh: back up Pi-hole's settings to another drive every week
#
#    sudo bash scripts/install-pihole-backup.sh                 install (Sundays 02:20) and run once now
#    sudo bash scripts/install-pihole-backup.sh --dir /mnt/X/backups/pihole   another backup folder
#    sudo bash scripts/install-pihole-backup.sh --remove        remove the timer (backups already made stay)
#
#  Runs scripts/pihole-backup.sh as the user who owns the repo. Default folder:
#  /mnt/Crucial_SSD/backups/pihole (must not be on /mnt/HDD, where Pi-hole lives). Status:
#    systemctl list-timers pihole-backup.timer      journalctl -u pihole-backup -n 20
# ==============================================================================
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Run with sudo: sudo bash $0"; exit 1; }

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
USER_NAME="$(stat -c %U "$REPO")"
UNIT=pihole-backup
DIR=/mnt/Crucial_SSD/backups/pihole

if [[ "${1:-}" == "--remove" ]]; then
  systemctl disable --now "$UNIT.timer" 2>/dev/null || true
  rm -f "/etc/systemd/system/$UNIT.service" "/etc/systemd/system/$UNIT.timer"
  systemctl daemon-reload
  echo "✔ weekly Pi-hole backup removed (files in the backup folder are kept)"; exit 0
fi
if [[ "${1:-}" == "--dir" ]]; then DIR=${2:-}; shift 2 || true; fi
[[ $# -eq 0 ]] || { echo "usage: sudo bash $0 [--dir FOLDER | --remove]"; exit 1; }
# systemd splits RequiresMountsFor= on spaces
[[ "$DIR" == /* && "$DIR" != *[[:space:]]* ]] || { echo "✘ --dir needs an absolute path without spaces"; exit 1; }
[[ "$DIR" != /mnt/HDD && "$DIR" != /mnt/HDD/* ]] || { echo "✘ $DIR is on the HDD Pi-hole lives on; pick another drive"; exit 1; }
[[ "$USER_NAME" != root ]] || { echo "✘ $REPO is owned by root; it should belong to your normal user."; exit 1; }

cat > "/etc/systemd/system/$UNIT.service" <<EOF
[Unit]
Description=Back up Pi-hole's settings (Teleporter) to another drive
After=docker.service local-fs.target
RequiresMountsFor=/mnt/HDD $DIR

[Service]
Type=oneshot
User=$USER_NAME
SupplementaryGroups=docker
WorkingDirectory=$REPO
Environment=PIHOLE_BACKUP_DIR=$DIR
ExecStart=/bin/bash $REPO/scripts/pihole-backup.sh
Nice=10
IOSchedulingClass=idle
TimeoutStartSec=10min
EOF

# Sunday 02:20: before the weekly maintenance (Sunday 03:00, which may upgrade Docker) and the
# nightly Hermes memory backup (02:40); Persistent catches up after a power cut
cat > "/etc/systemd/system/$UNIT.timer" <<EOF
[Unit]
Description=Weekly backup of Pi-hole's settings

[Timer]
OnCalendar=Sun *-*-* 02:20
RandomizedDelaySec=5min
Persistent=true

[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl enable --now "$UNIT.timer"
echo "✔ timer installed: every Sunday at 02:20, into $DIR"
echo "▸ running it once now…"
if systemctl start "$UNIT.service"; then
  journalctl -u "$UNIT.service" -n 5 --no-pager -o cat || true
else
  echo "✘ the first backup failed:"; journalctl -u "$UNIT.service" -n 20 --no-pager -o cat; exit 1
fi
echo
echo "Status:    systemctl list-timers $UNIT.timer"
echo "Last runs: journalctl -u $UNIT -n 20"
echo "Restore:   bash $REPO/scripts/pihole-backup.sh --restore $DIR/pihole-teleporter-<date>.zip"
