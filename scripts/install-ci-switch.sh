#!/usr/bin/env bash
# Install the CI switch on the Pi: every 10 minutes scripts/ci_switch.py
#  - moves the checks that use GitHub's own runners (compose-smoke, ps1-check, hermes-image) to the PC's
#    runners when GitHub refuses jobs for billing, and back once its runners take jobs again
#    (repo variable HOSTED_CI), starting the refused / waiting runs again;
#  - tells the merge gate to skip Codex's GitHub review while Codex is at its usage limit, and to wait
#    for it again once Codex reviews again (repo variable CODEX_GITHUB).
# It runs as the repo's owner with their `gh` sign-in, so sign in once first: gh auth login
# Usage: sudo bash scripts/install-ci-switch.sh [--remove]
#        python3 scripts/ci_switch.py --status     what it sees now (no sudo needed)
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Run with sudo: sudo bash $0"; exit 1; }

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
USER_NAME="$(stat -c %U "$REPO")"
UNIT=pi-ci-switch

if [[ "${1:-}" == "--remove" ]]; then
  systemctl disable --now "$UNIT.timer" 2>/dev/null || true
  rm -f "/etc/systemd/system/$UNIT.service" "/etc/systemd/system/$UNIT.timer"
  systemctl daemon-reload
  echo "✔ $UNIT removed (the repo variables HOSTED_CI / CODEX_GITHUB keep their last value)"; exit 0
fi

command -v gh >/dev/null || { echo "✘ gh (GitHub CLI) isn't installed"; exit 1; }
if ! sudo -u "$USER_NAME" -H gh auth status >/dev/null 2>&1; then
  echo "✘ $USER_NAME isn't signed in to GitHub. Run as $USER_NAME: gh auth login"; exit 1
fi

cat > "/etc/systemd/system/$UNIT.service" <<EOF
[Unit]
Description=CI switch: GitHub runners / Codex review on or off (scripts/ci_switch.py)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=$USER_NAME
WorkingDirectory=$REPO
ExecStart=/usr/bin/python3 $REPO/scripts/ci_switch.py
TimeoutStartSec=300
Nice=10
EOF

cat > "/etc/systemd/system/$UNIT.timer" <<EOF
[Unit]
Description=Run the CI switch every 10 minutes

[Timer]
OnBootSec=3min
OnUnitActiveSec=10min

[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl enable --now "$UNIT.timer" >/dev/null
systemctl start "$UNIT.service" || true
echo "✔ $UNIT.timer runs every 10 minutes as $USER_NAME. First run:"
journalctl -u "$UNIT.service" -n 12 --no-pager -o cat || true
