#!/usr/bin/env bash
# ==============================================================================
#  install.sh — sync from the seedbox as soon as a download finishes (seedbox-watch service), with a
#  systemd timer as the fallback every 15 minutes (SEEDBOX_WATCH_FALLBACK_MIN). SEEDBOX_WATCH=off in
#  seedbox.env: no service, the timer every 2 minutes (SEEDBOX_EVERY_MIN), as before.
#
#  Usage (on the Pi):  sudo bash scripts/seedbox/install.sh      (or --remove)
#  Needs scripts/seedbox/seedbox.env (cp seedbox.env.example seedbox.env; chmod 600; fill it in)
#  and the SSH key on the seedbox (see the README). Checks both before installing.
#  Logs: journalctl -u seedbox-sync -u seedbox-watch -n 50 · state: ~/.local/state/seedbox-sync/
#
#  Priority: both units run in their own top-level slice (pidownloads.slice, CPUWeight=200): copies
#  from the seedbox come second on this Pi, after the CI tests (pitests.slice, 400, from
#  scripts/ci/install-pi-runner.sh) and ahead of everything else (100). The owner's order from
#  2026-12-23; until then copies ran at the lowest priority so they never slowed playback down.
# ==============================================================================
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Run with sudo: sudo bash $0"; exit 1; }
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
USER_NAME="$(stat -c %U "$HERE")"
UNIT=seedbox-sync
SLICE=pidownloads.slice      # top-level (no dash in the name): its weight counts against system.slice
WATCH_UNIT=seedbox-watch

remove_watch() {
  systemctl disable --now "$WATCH_UNIT.service" 2>/dev/null || true
  rm -f "/etc/systemd/system/$WATCH_UNIT.service"
}

if [[ "${1:-}" == "--remove" ]]; then
  systemctl disable --now "$UNIT.timer" 2>/dev/null || true
  remove_watch
  rm -f "/etc/systemd/system/$UNIT.service" "/etc/systemd/system/$UNIT.timer" "/etc/systemd/system/$SLICE"
  systemctl daemon-reload; echo "✔ seedbox sync removed (settings and state kept)"; exit 0
fi
[[ "$USER_NAME" != root ]] || { echo "✘ $HERE belongs to root; it should belong to your normal user."; exit 1; }
[[ -f "$HERE/seedbox.env" ]] || { echo "✘ $HERE/seedbox.env is missing (cp seedbox.env.example seedbox.env)"; exit 1; }
# a setting's value in seedbox.env (last one wins; quotes and "# comment" left out)
env_val() {
  sed -n "s/^[[:space:]]*$1=[\"']\{0,1\}\([^\"'#[:space:]]*\).*/\1/p" "$HERE/seedbox.env" | tail -n 1
}
# how often the timer looks for finished torrents (a quiet run is one qBittorrent API call; a copy in
# progress holds a lock, so runs never overlap). With the watcher on, the timer is only the fallback.
WATCH="$(env_val SEEDBOX_WATCH | tr '[:upper:]' '[:lower:]')"
case "$WATCH" in off|0|false|no) WATCH=off ;; *) WATCH=on ;; esac
if [[ "$WATCH" == on ]]; then
  EVERY="$(env_val SEEDBOX_WATCH_FALLBACK_MIN)"; [[ "$EVERY" =~ ^[0-9]+$ ]] || EVERY=15
else
  EVERY="$(env_val SEEDBOX_EVERY_MIN)"; [[ "$EVERY" =~ ^[0-9]+$ ]] || EVERY=2
fi
EVERY="$((10#$EVERY))"; [[ "$EVERY" -ge 1 ]] || EVERY=1
command -v rsync >/dev/null || apt-get install -y rsync
command -v rclone >/dev/null || apt-get install -y rclone || echo "⚠ no rclone: copies use rsync"

echo "▸ checking the seedbox as $USER_NAME"
sudo -u "$USER_NAME" python3 "$HERE/seedbox_sync.py" --check || { echo "✘ fix the above, then run this again"; exit 1; }

printf '%s\n' "# scripts/seedbox/install.sh: copies from the seedbox come second, after the CI tests" \
  "[Unit]" "Description=Copies from the seedbox (second in line for the CPU)" \
  "[Slice]" "CPUWeight=200" "IOWeight=200" > "/etc/systemd/system/$SLICE"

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
Slice=$SLICE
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

if [[ "$WATCH" == on ]]; then
  cat > "/etc/systemd/system/$WATCH_UNIT.service" <<UNITEOF
[Unit]
Description=Sync from the seedbox as soon as a download finishes (asks qBittorrent what changed)
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
Type=simple
User=$USER_NAME
ExecStart=/usr/bin/python3 $HERE/seedbox_sync.py --watch
Restart=on-failure
RestartSec=30
# the same priority as the timer's runs
Slice=$SLICE

[Install]
WantedBy=multi-user.target
UNITEOF
else
  remove_watch
fi

systemctl daemon-reload
systemctl enable --now "$UNIT.timer"
if [[ "$WATCH" == on ]]; then
  systemctl enable "$WATCH_UNIT.service"
  systemctl restart "$WATCH_UNIT.service"
  echo "✔ watcher on: copies start within ~15 s of a download finishing; timer as fallback every $EVERY minute(s)"
else
  echo "✔ timer installed: every $EVERY minute(s) (SEEDBOX_WATCH=off)"
fi
echo "  status:  systemctl list-timers $UNIT.timer   ·   logs: journalctl -u $UNIT -u $WATCH_UNIT -n 50"
echo "  what it sees: python3 $HERE/seedbox_sync.py --status"
