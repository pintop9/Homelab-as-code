#!/usr/bin/env bash
# ==============================================================================
#  install-pc-remote.sh: the Pi side of the handheld remote (scripts/pc_remote.py)
#
#    sudo bash scripts/install-pc-remote.sh            set up (safe to re-run)
#    sudo bash scripts/install-pc-remote.sh --remove   undo (keeps the Ansible key)
#
#  1. Ansible in ~/.local/share/pc-remote (its own venv + the ansible.windows collection)
#  2. the Ansible SSH key ~/.ssh/pc_ansible_ed25519 (the PC installers fetch its public half)
#  3. a token in /etc/gsbot-pcremote.env (root only; shown once at the end)
#  4. pc-remote.service on port 8790, answering home-network addresses only
#  5. ufw (if it's on): 8790 from the home network only
#  6. a folder for the handheld's game saves (handheld/README.md), default
#     /mnt/Crucial_SSD/backups/handheld-saves; another one:
#     sudo PC_REMOTE_SAVES_DIR=/path bash scripts/install-pc-remote.sh (re-runs keep it)
#     (--remove keeps the saves)
#
#  Then on the PC: pc/install-ansible-windows.ps1 (Windows) / pc/install-ansible-linux.sh
#  (Omarchy). Both need /pc set up first (pc/install-windows.ps1, pc/install-linux.sh).
# ==============================================================================
set -euo pipefail
[[ $EUID -eq 0 && -n "${SUDO_USER:-}" ]] || { echo "Run with sudo as your normal user: sudo bash $0"; exit 1; }
U=$SUDO_USER; H=$(getent passwd "$U" | cut -d: -f6)
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UNIT=pc-remote
ENVF=/etc/gsbot-pcremote.env
PORT=${PC_REMOTE_PORT:-8790}
BASE="$H/.local/share/pc-remote"
KEY="$H/.ssh/pc_ansible_ed25519"
TAG=gsbot-pc-ansible
SAVES_DEFAULT=/mnt/Crucial_SSD/backups/handheld-saves
SAVES=${PC_REMOTE_SAVES_DIR:-$(sed -n 's/^Environment=PC_REMOTE_SAVES_DIR=//p' "/etc/systemd/system/$UNIT.service" 2>/dev/null || true)}
SAVES=${SAVES:-$SAVES_DEFAULT}
ok()  { echo -e "\033[0;32m✔\033[0m $*"; }
die() { echo -e "\033[0;31m✘\033[0m $*" >&2; exit 1; }
as_u() { sudo -u "$U" -H "$@"; }

if [[ "${1:-}" == "--remove" ]]; then
  systemctl disable --now "$UNIT.service" 2>/dev/null || true
  rm -f "/etc/systemd/system/$UNIT.service" "$ENVF"
  systemctl daemon-reload
  if command -v ufw >/dev/null; then
    while n=$(ufw status numbered | grep "# $UNIT\$" | sed -nE 's/^\[ *([0-9]+)\].*/\1/p' | head -1); [[ -n "$n" ]]; do
      ufw --force delete "$n" >/dev/null
    done
  fi
  rm -rf "$BASE"
  ok "removed (the Ansible key $KEY stays; delete it and its lines on the PC to revoke it)"
  ok "handheld saves stay in $SAVES"; exit 0
fi

# 1) Ansible in its own venv. ansible-core 2.20+ needs Python 3.12+: use uv for that when the
#    system Python is older (Raspberry Pi OS bookworm has 3.11).
as_u mkdir -p "$BASE"
if [[ ! -x "$BASE/venv/bin/ansible-playbook" ]]; then
  UV=$(as_u bash -lc 'command -v uv' 2>/dev/null || true)
  [[ -n "$UV" || ! -x "$H/.local/bin/uv" ]] || UV="$H/.local/bin/uv"
  if [[ -n "$UV" ]]; then
    as_u "$UV" venv -q --python 3.12 "$BASE/venv"
    as_u "$UV" pip install -q --python "$BASE/venv/bin/python" "ansible-core>=2.20,<2.22"
  elif python3 -c 'import sys; sys.exit(sys.version_info < (3, 12))'; then
    as_u python3 -m venv "$BASE/venv"
    as_u "$BASE/venv/bin/pip" install -q "ansible-core>=2.20,<2.22"
  else
    die "Ansible needs Python 3.12+ and this Pi has $(python3 -V). Install uv first: curl -LsSf https://astral.sh/uv/install.sh | sh"
  fi
fi
as_u "$BASE/venv/bin/ansible-galaxy" collection install -p "$BASE/collections" "ansible.windows>=2.5,<4" >/dev/null
ok "Ansible: $("$BASE/venv/bin/ansible" --version 2>/dev/null | head -1) + ansible.windows"

# a command for the PC installers' test and for trying jobs by hand:
#   ~/.local/share/pc-remote/bin/pc-remote ping windows|linux    .../pc-remote run <job>
as_u mkdir -p "$BASE/bin"
printf '#!/usr/bin/env bash\nexport PI_REPO_DIR=%q PC_REMOTE_VENV=%q\nexec /usr/bin/python3 %q "$@"\n' \
  "$REPO" "$BASE" "$REPO/scripts/pc_remote.py" > "$BASE/bin/pc-remote"
chown "$U:" "$BASE/bin/pc-remote"; chmod 755 "$BASE/bin/pc-remote"

# 2) the Ansible key (the private half never leaves the Pi)
as_u mkdir -p "$H/.ssh"; chmod 700 "$H/.ssh"
[[ -f "$KEY" ]] || as_u ssh-keygen -q -t ed25519 -N '' -C "$TAG" -f "$KEY"
ok "Ansible key: $KEY.pub"

# 3) the token clients send as X-Token
if ! grep -qE '^PC_REMOTE_TOKEN=.{16,}' "$ENVF" 2>/dev/null; then
  printf 'PC_REMOTE_TOKEN=%s\n' "$(openssl rand -hex 24)" > "$ENVF"
fi
chown root:root "$ENVF"; chmod 600 "$ENVF"

# 3b) the handheld's saves: only on a drive that's really there, so they never fill the SD card.
#     The service never creates this folder itself; without it, uploads get a clear error.
SAVES_ENV=""
if [[ "$SAVES" != /* || "$SAVES" == *[[:space:]]* ]]; then
  echo "! PC_REMOTE_SAVES_DIR needs an absolute path without spaces; save backups stay off"
elif [[ "$SAVES" == "$SAVES_DEFAULT" ]] && ! mountpoint -q /mnt/Crucial_SSD; then
  echo "! /mnt/Crucial_SSD isn't mounted, so save backups stay off (or set PC_REMOTE_SAVES_DIR)"
else
  mkdir -p "$SAVES"; chown "$U:" "$SAVES"; chmod 700 "$SAVES"
  SAVES_ENV="Environment=PC_REMOTE_SAVES_DIR=$SAVES"
  ok "handheld saves go to $SAVES"
fi

# 4) the service
cat > "/etc/systemd/system/$UNIT.service" <<EOF
[Unit]
Description=Handheld remote: fixed PC jobs over Ansible (scripts/pc_remote.py)
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
Type=simple
User=$U
EnvironmentFile=$ENVF
Environment=PI_REPO_DIR=$REPO
Environment=PC_REMOTE_PORT=$PORT
Environment=PC_REMOTE_VENV=$BASE
$SAVES_ENV
WorkingDirectory=$REPO
ExecStart=/usr/bin/python3 $REPO/scripts/pc_remote.py
Restart=always
RestartSec=3
UMask=0077
Nice=10

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable "$UNIT.service" >/dev/null
systemctl restart "$UNIT.service"

# 5) firewall: the home network only
DEV=$(ip -4 route show default 2>/dev/null | awk '{for (i = 1; i < NF; i++) if ($i == "dev") {print $(i + 1); exit}}')
LAN=""
[[ -z "$DEV" ]] || LAN=$(ip -4 route show dev "$DEV" scope link 2>/dev/null | awk '$1 ~ /\// {print $1; exit}')
if command -v ufw >/dev/null && ufw status | grep -q '^Status: active'; then
  [[ -n "$LAN" ]] || die "can't tell the home network's range for the ufw rule"
  ufw allow from "$LAN" to any port "$PORT" proto tcp comment "$UNIT" >/dev/null
  ok "ufw: $PORT from $LAN only"
fi

sleep 2
curl -fsS -m 5 "http://127.0.0.1:$PORT/health" >/dev/null || die "pc-remote didn't start: journalctl -u $UNIT -n 30"
IP=$(ip -4 route get 1.1.1.1 2>/dev/null | sed -nE 's/.* src ([0-9.]+).*/\1/p')
ok "pc-remote is running: http://${IP:-<pi>}:$PORT  (any phone on the home Wi-Fi can open it)"
echo
echo "Token (the page and the handheld app ask for it once):"
echo "  $(cut -d= -f2- "$ENVF")"
echo
echo "Next, on the PC (after /pc's own installer):"
echo "  Windows, PowerShell as Administrator:  powershell -ExecutionPolicy Bypass -File pc\\install-ansible-windows.ps1"
echo "  Omarchy:                               sudo bash pc/install-ansible-linux.sh"
echo "Handheld save backups (once muOS is on it): handheld/README.md"
echo "Logs: journalctl -u $UNIT -f"
