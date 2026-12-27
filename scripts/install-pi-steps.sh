#!/usr/bin/env bash
# ==============================================================================
#  install-pi-steps.sh: root steps that run after your tap in the bot (/steps)
#
#    sudo bash scripts/install-pi-steps.sh            install / update (safe to re-run)
#    sudo bash scripts/install-pi-steps.sh --status   is it installed, last runs
#    sudo bash scripts/install-pi-steps.sh --remove   undo (keeps the logs)
#
#  After a deploy that needs a sudo step (scripts/steps/steps.tsv), the bot asks you with a Run
#  button. Your tap sends "run <step> <commit>" to /run/pi-steps.sock; this root service checks the
#  step is in steps.tsv at that commit, that the commit is the Pi's HEAD with no local edits, and
#  runs it (scripts/steps/pi_step_run.py). Only the repo owner's account (the bot's) can reach the
#  socket; the CI runner accounts can't.
#
#  1. a root-owned copy of the runner in /usr/local/lib/pi-steps/ (the checkout's copy is never run
#     as root directly; this step re-copies it, and the bot offers it after a merge that changes it)
#  2. /etc/pi-steps.conf (root only): REPO, OWNER, LOG_DIR
#  3. pi-steps.socket + pi-steps@.service (one step at a time, logs in /var/log/pi-steps)
# ==============================================================================
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Run with sudo: sudo bash $0"; exit 1; }

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OWNER="$(stat -c %U "$REPO")"
LIB=/usr/local/lib/pi-steps
CONF=/etc/pi-steps.conf
LOGS=/var/log/pi-steps
SOCK=/run/pi-steps.sock
ok()  { echo -e "\033[0;32m✔\033[0m $*"; }
die() { echo -e "\033[0;31m✘\033[0m $*" >&2; exit 1; }

case "${1:-}" in
  --remove)
    systemctl disable --now pi-steps.socket 2>/dev/null || true
    rm -f /etc/systemd/system/pi-steps.socket /etc/systemd/system/pi-steps@.service "$CONF"
    rm -rf "$LIB"
    systemctl daemon-reload
    ok "root steps removed (logs kept in $LOGS)"; exit 0 ;;
  --status)
    systemctl is-active --quiet pi-steps.socket && ok "pi-steps.socket is listening on $SOCK" || echo "✘ pi-steps.socket isn't running"
    [[ -f $CONF ]] && sed 's/^/    /' "$CONF"
    [[ -f $LOGS/audit.log ]] && { echo "last runs:"; tail -n 10 "$LOGS/audit.log" | sed 's/^/    /'; }
    exit 0 ;;
  "") ;;
  *) echo "usage: sudo bash $0 [--status|--remove]"; exit 1 ;;
esac
[[ "$OWNER" != root ]] || die "$REPO is owned by root; it should belong to your normal user."
command -v python3 >/dev/null || die "python3 is missing"

# 1) the runner: a root-owned copy, swapped in whole (a run in progress keeps the old file)
install -d -o root -g root -m 755 "$LIB"
install -o root -g root -m 755 "$REPO/scripts/steps/pi_step_run.py" "$LIB/pi_step_run.py.new"
mv -f "$LIB/pi_step_run.py.new" "$LIB/pi_step_run.py"
ok "runner: $LIB/pi_step_run.py"

# 2) config
printf 'REPO=%s\nOWNER=%s\nLOG_DIR=%s\n' "$REPO" "$OWNER" "$LOGS" > "$CONF.new"
chown root:root "$CONF.new"; chmod 600 "$CONF.new"; mv -f "$CONF.new" "$CONF"
install -d -o root -g root -m 700 "$LOGS"
ok "config: $CONF (repo $REPO, owner $OWNER)"

# 3) the socket: only the owner may connect (mode 0600, owned by that account, in root's /run)
cat > /etc/systemd/system/pi-steps.socket <<EOF
[Unit]
Description=Root steps after your tap in the bot (scripts/install-pi-steps.sh)

[Socket]
ListenStream=$SOCK
SocketUser=$OWNER
SocketGroup=root
SocketMode=0600
Accept=yes
MaxConnections=2

[Install]
WantedBy=sockets.target
EOF
cat > /etc/systemd/system/pi-steps@.service <<EOF
[Unit]
Description=Root step asked for by the bot (scripts/steps/pi_step_run.py)
# A step cut off midway (the bot killed during a deploy, so its reply hits a broken pipe) would
# otherwise stay listed as failed until a reboot. Its log is in /var/log/pi-steps either way.
CollectMode=inactive-or-failed

[Service]
ExecStart=/usr/bin/python3 -I $LIB/pi_step_run.py
StandardInput=socket
StandardOutput=socket
StandardError=journal
# a step's own limit is at most 120 min, plus up to 15 min waiting for a deploy
TimeoutStartSec=0
RuntimeMaxSec=150min
KillMode=mixed
EOF
systemctl daemon-reload
# clear failed marks that steps cut off before this version left behind (a running step isn't touched)
systemctl reset-failed 'pi-steps@*.service' 2>/dev/null || true
systemctl enable pi-steps.socket >/dev/null 2>&1
systemctl start pi-steps.socket
if systemctl is-active --quiet pi-steps.socket; then
  ok "listening on $SOCK (only $OWNER can connect)"
else
  die "pi-steps.socket didn't start: journalctl -u pi-steps.socket -n 20"
fi
echo
echo "Done. In the bot: /steps lists the steps; after a merge that needs one, you get a Run button."
