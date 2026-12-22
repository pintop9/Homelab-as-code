#!/usr/bin/env bash
# ==============================================================================
#  install-pihole-list-health.sh: check Pi-hole's blocklists every week and send the report
#
#    sudo bash scripts/install-pihole-list-health.sh            install (Sundays 09:00) and run once now
#    sudo bash scripts/install-pihole-list-health.sh --remove   remove the timer
#
#  Runs scripts/pihole_list_health.py --telegram as the user who owns the repo, so the report goes
#  to the bot's owner (token from scripts/gsbot/.env). The check only reads: it never changes a list.
#  Status:  systemctl list-timers pihole-list-health.timer    journalctl -u pihole-list-health -n 40
# ==============================================================================
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Run with sudo: sudo bash $0"; exit 1; }

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
USER_NAME="$(stat -c %U "$REPO")"
UNIT=pihole-list-health

if [[ "${1:-}" == "--remove" ]]; then
  systemctl disable --now "$UNIT.timer" 2>/dev/null || true
  rm -f "/etc/systemd/system/$UNIT.service" "/etc/systemd/system/$UNIT.timer"
  systemctl daemon-reload
  echo "✔ weekly Pi-hole blocklist check removed"; exit 0
fi
[[ $# -eq 0 ]] || { echo "usage: sudo bash $0 [--remove]"; exit 1; }
[[ "$USER_NAME" != root ]] || { echo "✘ $REPO is owned by root; it should belong to your normal user."; exit 1; }

# Exit 1 means "something to look at" (it's in the report), not a failed run, so the unit isn't
# left "failed" for the health sweep; 2 (couldn't run) still is.
cat > "/etc/systemd/system/$UNIT.service" <<EOF
[Unit]
Description=Weekly read-only check of Pi-hole's blocklists (report to Telegram)
After=docker.service network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=$USER_NAME
SupplementaryGroups=docker
WorkingDirectory=$REPO
ExecStart=/usr/bin/python3 $REPO/scripts/pihole_list_health.py --telegram
SuccessExitStatus=1
Nice=10
IOSchedulingClass=idle
TimeoutStartSec=20min
EOF

# Sunday 09:00: after Pi-hole's own weekly gravity refresh (early Sunday morning) and the weekly
# maintenance (03:00), so the report shows this week's downloads; Persistent catches up after a power cut
cat > "/etc/systemd/system/$UNIT.timer" <<EOF
[Unit]
Description=Weekly Pi-hole blocklist check

[Timer]
OnCalendar=Sun *-*-* 09:00
RandomizedDelaySec=5min
Persistent=true

[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl enable --now "$UNIT.timer"
echo "✔ timer installed: every Sunday at 09:00, report to Telegram"
echo "▸ running it once now…"
if systemctl start "$UNIT.service"; then
  journalctl -u "$UNIT.service" -n 40 --no-pager -o cat || true
else
  echo "✘ the check couldn't run:"; journalctl -u "$UNIT.service" -n 20 --no-pager -o cat; exit 1
fi
echo
echo "Status:    systemctl list-timers $UNIT.timer"
echo "Last runs: journalctl -u $UNIT -n 40"
echo "By hand:   python3 $REPO/scripts/pihole_list_health.py"
