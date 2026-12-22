#!/usr/bin/env bash
# ==============================================================================
#  install.sh — run the seedbox sync every 2 minutes (systemd timer; SEEDBOX_EVERY_MIN in seedbox.env)
#
#  Usage (on the Pi):  sudo bash scripts/seedbox/install.sh      (or --remove)
#  Needs scripts/seedbox/seedbox.env (cp seedbox.env.example seedbox.env; chmod 600; fill it in)
#  and the SSH key on the seedbox (see the README). Checks both before installing.
#  Logs: journalctl -u seedbox-sync -n 50 · state: ~/.local/state/seedbox-sync/
# ==============================================================================
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Run with sudo: sudo bash $0"; exit 1; }
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
USER_NAME="$(stat -c %U "$HERE")"
UNIT=seedbox-sync

if [[ "${1:-}" == "--remove" ]]; then
  systemctl disable --now "$UNIT.timer" 2>/dev/null || true
  rm -f "/etc/systemd/system/$UNIT.service" "/etc/systemd/system/$UNIT.timer"
  systemctl daemon-reload; echo "✔ seedbox sync removed (settings and state kept)"; exit 0
fi
[[ "$USER_NAME" != root ]] || { echo "✘ $HERE belongs to root; it should belong to your normal user."; exit 1; }
[[ -f "$HERE/seedbox.env" ]] || { echo "✘ $HERE/seedbox.env is missing (cp seedbox.env.example seedbox.env)"; exit 1; }
# how often to look for finished torrents (a quiet run is one qBittorrent API call; a copy in
# progress holds a lock, so runs never overlap)
EVERY="$(sed -n 's/^[[:space:]]*SEEDBOX_EVERY_MIN=["'"'"']\{0,1\}\([0-9][0-9]*\).*/\1/p' "$HERE/seedbox.env" | tail -n 1)"
EVERY="$((10#${EVERY:-2}))"; [[ "$EVERY" -ge 1 ]] || EVERY=1
command -v rsync >/dev/null || apt-get install -y rsync
command -v rclone >/dev/null || apt-get install -y rclone || echo "⚠ no rclone: copies use rsync"

echo "▸ checking the seedbox as $USER_NAME"
sudo -u "$USER_NAME" python3 "$HERE/seedbox_sync.py" --check || { echo "✘ fix the above, then run this again"; exit 1; }

cat > "/etc/systemd/system/$UNIT.service" <<UNITEOF
[Unit]
Description=Copy finished downloads from the seedbox to the library; PT clean-up
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=$USER_NAME
ExecStart=/usr/bin/python3 $HERE/seedbox_sync.py
# a big first sync can take hours; the lockfile stops a second run meanwhile
TimeoutStartSec=8h
Nice=10
IOSchedulingClass=idle
UNITEOF

cat > "/etc/systemd/system/$UNIT.timer" <<UNITEOF
[Unit]
Description=Seedbox sync every $EVERY minute(s)

[Timer]
OnBootSec=5min
OnUnitActiveSec=${EVERY}min
RandomizedDelaySec=15
Persistent=true

[Install]
WantedBy=timers.target
UNITEOF

systemctl daemon-reload
systemctl enable --now "$UNIT.timer"
echo "✔ timer installed: every $EVERY minute(s)"
echo "  status:  systemctl list-timers $UNIT.timer   ·   logs: journalctl -u $UNIT -n 50"
echo "  what it sees: python3 $HERE/seedbox_sync.py --status"
