#!/usr/bin/env bash
# ==============================================================================
#  install-healthchecks-ping.sh: ping Healthchecks.io every 5 minutes, so you hear when the Pi is down
#
#    sudo bash scripts/install-healthchecks-ping.sh            install the timer and ping once now
#    sudo bash scripts/install-healthchecks-ping.sh --remove   remove the timer
#
#  Runs scripts/healthchecks-ping.sh as the user who owns the repo, outside Docker, so it keeps
#  pinging while Docker or the bot has trouble. The ping URL is read at each run from
#  scripts/gsbot/.env (HEALTHCHECKS_PING_URL), never copied into the unit files.
#  On Healthchecks.io: period 5 minutes, grace 5 minutes, Telegram added under Integrations.
#  Status:  systemctl list-timers healthchecks-ping.timer    journalctl -u healthchecks-ping -n 20
# ==============================================================================
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Run with sudo: sudo bash $0"; exit 1; }

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
USER_NAME="$(stat -c %U "$REPO")"
UNIT=healthchecks-ping

if [[ "${1:-}" == "--remove" ]]; then
  systemctl disable --now "$UNIT.timer" 2>/dev/null || true
  rm -f "/etc/systemd/system/$UNIT.service" "/etc/systemd/system/$UNIT.timer"
  systemctl daemon-reload
  echo "✔ Healthchecks.io ping removed (pause the check on healthchecks.io, or it will alert)"; exit 0
fi
[[ $# -eq 0 ]] || { echo "usage: sudo bash $0 [--remove]"; exit 1; }
[[ "$USER_NAME" != root ]] || { echo "✘ $REPO is owned by root; it should belong to your normal user."; exit 1; }

cat > "/etc/systemd/system/$UNIT.service" <<UNIT_EOF
[Unit]
Description=Ping Healthchecks.io: the Pi is alive
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=$USER_NAME
WorkingDirectory=$REPO
ExecStart=/bin/bash $REPO/scripts/healthchecks-ping.sh
TimeoutStartSec=2min
NoNewPrivileges=true
UNIT_EOF

cat > "/etc/systemd/system/$UNIT.timer" <<UNIT_EOF
[Unit]
Description=Ping Healthchecks.io every 5 minutes

[Timer]
OnBootSec=1min
OnUnitActiveSec=5min
AccuracySec=30s

[Install]
WantedBy=timers.target
UNIT_EOF

systemctl daemon-reload
systemctl enable --now "$UNIT.timer"
echo "✔ timer installed: a ping every 5 minutes"
echo "▸ pinging once now…"
systemctl start "$UNIT.service" || true
journalctl -u "$UNIT.service" -n 3 --no-pager -o cat || true
echo
echo "Status:    systemctl list-timers $UNIT.timer"
echo "Last runs: journalctl -u $UNIT -n 20"
