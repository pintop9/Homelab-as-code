#!/usr/bin/env bash
# ==============================================================================
#  install-pc-steps.sh: let the Pi's bot run approved root steps on this Omarchy (/steps, after your tap)
#
#    Once, from the repo folder (--name says which PC this is: the steps list uses it for steps meant
#    for one PC only, like linux@gaming):
#      sudo bash pc/install-pc-steps.sh --name gaming   set up (safe to re-run)
#      sudo bash pc/install-pc-steps.sh --status        what's installed, last runs
#      sudo bash pc/install-pc-steps.sh --remove        undo
#    --refresh (what the bot's own refresh step runs) only copies the runner files again.
#    The bot runs it from a checked, root-only copy (never your checkout), with these files:
# pc-steps-needs: scripts/steps/pi_step_run.py scripts/steps/pc_step_run.py
#
#  0. Python 3 if it's missing (apt, pacman or dnf): the runner is a Python script
#  1. /usr/local/lib/pc-steps/{pc_step_run.py,pi_step_run.py} (root-owned copies) and
#     /etc/pc-steps.conf (this repo, its owner, this PC's name, KIND=linux, /var/log/pc-steps)
#  2. /usr/local/sbin/pc-step (starts the runner with the request's words), and a system user
#     `pcsteps` (no password, no other rights) whose sudoers rule allows only that one program. Your
#     own account gets no new sudo right.
#  3. OpenSSH server (installed if missing), and with ufw on, a rule for the Pi
#  4. this PC's bot key for Omarchy, made on the Pi (~/.ssh/pc_steps_<name>_linux_ed25519, the private
#     half never leaves it), in pcsteps' authorized_keys, locked to `sudo -n /usr/local/sbin/pc-step`
#     and to the Pi's address
#  5. on the Pi: this PC's SSH host key (pinned as pcsteps-<name>-linux) and
#     "<name> linux <ip> <port> pcsteps <mac> <broadcast>" in ~/.ssh/pc_steps_hosts, so the bot can
#     reach this PC and wake it
#  6. a test from the Pi: "check"
#  It logs in to the Pi with the Hermes key (~/.ssh/hermes_pi_ed25519) when you have it, otherwise
#  ssh asks for the Pi's password once. PI_HOST, PI_USER, PI_KEY change the defaults.
# ==============================================================================
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Run with sudo: sudo bash $0"; exit 1; }
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LIB=/usr/local/lib/pc-steps
CONF=/etc/pc-steps.conf
WRAP=/usr/local/sbin/pc-step
SUDOERS=/etc/sudoers.d/pc-step
TAG=gsbot-pc-steps
SU=pcsteps; SU_HOME=/var/lib/pcsteps
PI_HOST=${PI_HOST:-192.168.1.3}; PI_USER=${PI_USER:-pi}
ok()   { echo -e "\033[0;32m✔\033[0m $*"; }
warn() { echo -e "\033[0;33m⚠\033[0m $*"; }
die()  { echo -e "\033[0;31m✘\033[0m $*" >&2; exit 1; }

MODE=install; NAME=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --name) NAME=${2:-}; shift ;;
    --refresh) MODE=refresh ;;
    --status) MODE=status ;;
    --remove) MODE=remove ;;
    *) die "unknown option $1 (see the top of $0)" ;;
  esac
  shift
done
conf_get() { [[ -f $CONF ]] && sed -n "s/^$1=//p" "$CONF" | head -n 1 || true; }
[[ -n "$NAME" ]] || NAME=$(conf_get PC)

if [[ $MODE == status ]]; then
  [[ -f $CONF ]] && cat "$CONF" || echo "not installed"
  [[ -x $WRAP ]] && echo "runner: $WRAP" || echo "runner: missing"
  echo "last steps:"; tail -n 10 /var/log/pc-steps/audit.log 2>/dev/null || echo none
  exit 0
fi

# the runner, its wrapper and the sudoers rule (also what --refresh does, with no one at the keyboard)
install_runner() {   # $1 where the runner files come from, $2 repo, $3 owner (whose checkout it is; pcsteps is who may start it)
  install -d -o root -g root -m 755 "$LIB"
  install -o root -g root -m 644 "$1/scripts/steps/pi_step_run.py" "$1/scripts/steps/pc_step_run.py" "$LIB/"
  (umask 077; printf 'REPO=%s\nOWNER=%s\nLOG_DIR=/var/log/pc-steps\nPC=%s\nKIND=linux\n' "$2" "$3" "$NAME" > "$CONF")
  install -d -o root -g root -m 700 /var/log/pc-steps
  cat > "$WRAP.new" <<'EOF'
#!/bin/bash
# pc-step: the Omarchy side of /steps (pc/install-pc-steps.sh). The bot's key for this PC can only
# run `sudo -n /usr/local/sbin/pc-step "$SSH_ORIGINAL_COMMAND"`. The words go to the runner, which
# accepts only "check" or "run <step id> <commit>" and checks the step against steps.tsv on main.
set -f
IFS=' ' read -r -a words <<<"${1:-check}"
exec /usr/bin/python3 -I /usr/local/lib/pc-steps/pc_step_run.py "${words[@]}"
EOF
  chown root:root "$WRAP.new"; chmod 755 "$WRAP.new"; mv -f "$WRAP.new" "$WRAP"
  if ! id "$SU" >/dev/null 2>&1; then
    useradd --system --home-dir "$SU_HOME" --create-home --shell /bin/sh --comment "Pi bot /steps" "$SU"
  fi
  usermod -p '*' "$SU"   # no password can ever match; its key is the only way in
  echo "$SU ALL=(root) NOPASSWD: $WRAP" > "$SUDOERS.new"
  chmod 440 "$SUDOERS.new"
  visudo -cf "$SUDOERS.new" >/dev/null || { rm -f "$SUDOERS.new"; die "sudoers rule didn't check out"; }
  mv -f "$SUDOERS.new" "$SUDOERS"
}

if [[ $MODE == refresh ]]; then
  REPO=$(conf_get REPO); OWNER=$(conf_get OWNER)
  [[ -n "$REPO" && -n "$OWNER" && -n "$NAME" ]] || die "not installed yet: sudo bash pc/install-pc-steps.sh --name <this PC>"
  install_runner "$DIR" "$REPO" "$OWNER"   # $DIR: the checked copy the bot runs this from, not the checkout
  ok "refreshed $LIB, $WRAP and the sudoers rule (SSH, the key and the Pi side left as they are)"
  exit 0
fi

[[ -n "${SUDO_USER:-}" && "$SUDO_USER" != root ]] || die "Run with sudo as your normal user: sudo bash $0 --name <this PC>"
U=$SUDO_USER; H=$(getent passwd "$U" | cut -d: -f6)
AK="$H/.ssh/authorized_keys"
PI_KEY=${PI_KEY:-$H/.ssh/hermes_pi_ed25519}
PI_OPTS=(-o ControlMaster=auto -o "ControlPath=/tmp/pc-steps-%C" -o ControlPersist=120 -o ConnectTimeout=8)
[[ -f "$PI_KEY" ]] && PI_OPTS=(-i "$PI_KEY" "${PI_OPTS[@]}") || echo "No $PI_KEY: ssh asks for $PI_USER's password on the Pi once."
pi() { sudo -u "$U" ssh "${PI_OPTS[@]}" "$PI_USER@$PI_HOST" "$@"; }

if [[ $MODE == remove ]]; then
  rm -rf "$LIB" "$CONF" "$WRAP" "$SUDOERS"
  if id "$SU" >/dev/null 2>&1; then userdel -r "$SU" 2>/dev/null || warn "couldn't remove user $SU"; fi
  [[ -f "$AK" ]] && sed -i "/ $TAG\$/d" "$AK"   # (the key lived here before pcsteps had it)
  if [[ "$NAME" =~ ^[a-z0-9][a-z0-9-]{0,15}$ ]]; then
    pi "sed -i '/^$NAME linux /d' ~/.ssh/pc_steps_hosts 2>/dev/null; rm -f ~/.ssh/pc_steps_${NAME}_linux_ed25519 ~/.ssh/pc_steps_${NAME}_linux_ed25519.pub; ssh-keygen -R pcsteps-$NAME-linux -f ~/.ssh/pc_known_hosts >/dev/null 2>&1; true" \
      || warn "couldn't reach the Pi: remove the '$NAME linux' line from ~/.ssh/pc_steps_hosts there yourself"
  fi
  ok "removed (OpenSSH server stays; logs in /var/log/pc-steps stay)"; exit 0
fi

[[ "$NAME" =~ ^[a-z0-9][a-z0-9-]{0,15}$ ]] || die "say which PC this is: --name gaming (the gaming PC) or --name pad (NpuLaptop)"
OWNER=$(stat -c %U "$DIR")
[[ "$OWNER" == "$U" ]] || die "the repo $DIR belongs to $OWNER, not $U"
BRANCH=$(sudo -u "$U" git -C "$DIR" symbolic-ref --short HEAD 2>/dev/null || true)
[[ "$BRANCH" == main ]] || warn "the repo is on '${BRANCH:-a detached HEAD}': steps run only while it's on main"

# the runner is Python 3, at /usr/bin/python3 (a fresh Omarchy/Arch may not have it yet)
if [[ ! -x /usr/bin/python3 ]]; then
  if command -v apt-get >/dev/null; then apt-get update -qq && apt-get install -y python3 >/dev/null
  elif command -v pacman >/dev/null; then pacman -S --needed --noconfirm python >/dev/null
  elif command -v dnf >/dev/null; then dnf install -y python3 >/dev/null
  else die "no /usr/bin/python3 here and no apt-get, pacman or dnf to install it: install Python 3, then re-run"; fi
  [[ -x /usr/bin/python3 ]] || die "Python 3 didn't install: install it, then re-run"
  ok "Python 3 installed (the step runner needs it)"
fi

# 1) + 2)
install_runner "$DIR" "$DIR" "$U"
ok "$LIB (root), $CONF (repo $DIR, PC $NAME), $WRAP, user $SU + its sudoers rule (only $WRAP)"

# 3) sshd
if ! command -v sshd >/dev/null; then   # Debian/Ubuntu, Arch/Omarchy, Fedora
  if command -v apt-get >/dev/null; then apt-get update -qq && apt-get install -y openssh-server >/dev/null
  elif command -v pacman >/dev/null; then pacman -S --needed --noconfirm openssh >/dev/null
  elif command -v dnf >/dev/null; then dnf install -y openssh-server >/dev/null
  else die "no OpenSSH server here and no apt-get, pacman or dnf to install it: install it, then re-run"; fi
fi
if ! systemctl enable --now ssh >/dev/null 2>&1; then
  systemctl enable --now sshd >/dev/null 2>&1 || die "couldn't enable OpenSSH (tried ssh and sshd systemd units)"
fi
SSHD_T=$(sshd -T 2>/dev/null || true)
PORT=$(awk '$1 == "port" {print $2; exit}' <<<"$SSHD_T"); PORT=${PORT:-22}
if grep -qiE '^(allowusers|allowgroups) ' <<<"$SSHD_T"; then
  warn "sshd has AllowUsers/AllowGroups: add $SU there, or the Pi can't log in (sshd_config, then systemctl restart ssh)"
fi
if command -v ufw >/dev/null && ufw status | grep -q '^Status: active'; then
  ufw allow from "$PI_HOST" to any port "$PORT" proto tcp comment 'Pi bot /steps' >/dev/null
fi
ok "OpenSSH server on :$PORT"

# 4) this PC's bot key, made on the Pi
KEY=pc_steps_${NAME}_linux_ed25519
PUB=$(pi "mkdir -p ~/.ssh && chmod 700 ~/.ssh && { test -f ~/.ssh/$KEY || ssh-keygen -q -t ed25519 -N '' -C $TAG-$NAME-linux -f ~/.ssh/$KEY; } && cat ~/.ssh/$KEY.pub") \
  || die "couldn't log in to $PI_USER@$PI_HOST"
read -r ktype kdata _ <<<"$(tail -n 1 <<<"$PUB")"
[[ "$ktype" == ssh-ed25519 && -n "$kdata" ]] || die "unexpected key from the Pi: ${PUB:0:40}"
[[ -f "$AK" ]] && sed -i "/ $TAG\$/d" "$AK"   # (an earlier setup put it in your own account)
SAK="$SU_HOME/.ssh/authorized_keys"
install -d -o "$SU" -g "$SU" -m 700 "$SU_HOME/.ssh"
printf '%s\n' "from=\"$PI_HOST\",restrict,command=\"sudo -n $WRAP \\\"\${SSH_ORIGINAL_COMMAND:-check}\\\"\" $ktype $kdata $TAG" > "$SAK.new"
chown "$SU:$SU" "$SAK.new"; chmod 600 "$SAK.new"; mv -f "$SAK.new" "$SAK"
ok "bot key in $SAK (user $SU: only $WRAP, only from $PI_HOST)"

# 5) tell the Pi how to reach and wake this PC, and which host key to expect
IF=$(ip -4 route get "$PI_HOST" 2>/dev/null | sed -nE 's/.* dev ([^ ]+).*/\1/p')
IP=$(ip -4 route get "$PI_HOST" 2>/dev/null | sed -nE 's/.* src ([0-9.]+).*/\1/p')
[[ -n "$IP" && -n "$IF" ]] || die "can't find this PC's address towards $PI_HOST"
MAC=$(tr 'A-F' 'a-f' < "/sys/class/net/$IF/address" 2>/dev/null || true)
[[ "$MAC" =~ ^([0-9a-f]{2}:){5}[0-9a-f]{2}$ ]] || MAC=-
BCAST=$(ip -4 -o addr show dev "$IF" | sed -nE 's/.* brd ([0-9.]+).*/\1/p' | head -n 1)
[[ "$BCAST" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] || BCAST=255.255.255.255
[[ -d "/sys/class/net/$IF/wireless" ]] && warn "this PC reaches the Pi over Wi-Fi: waking it from off usually works only over a cable"
HK=$(cut -d' ' -f1,2 /etc/ssh/ssh_host_ed25519_key.pub)
ALIAS=pcsteps-$NAME-linux   # pinned by name: Windows on the same PC answers at the same address
pi "touch ~/.ssh/pc_known_hosts ~/.ssh/pc_steps_hosts && chmod 600 ~/.ssh/pc_known_hosts ~/.ssh/pc_steps_hosts \
  && { ssh-keygen -R '$ALIAS' -f ~/.ssh/pc_known_hosts >/dev/null 2>&1; true; } && echo '$ALIAS $HK' >> ~/.ssh/pc_known_hosts \
  && sed -i '/^$NAME linux /d' ~/.ssh/pc_steps_hosts && echo '$NAME linux $IP $PORT $SU $MAC $BCAST' >> ~/.ssh/pc_steps_hosts"
ok "the Pi knows $NAME (Omarchy): $SU@$IP:$PORT, host key pinned as $ALIAS, wakes with $MAC"

# 6) test it the way the bot runs it
if OUT=$(pi "ssh -i ~/.ssh/$KEY -p $PORT -o BatchMode=yes -o IdentitiesOnly=yes -o UserKnownHostsFile=~/.ssh/pc_known_hosts -o HostKeyAlias=$ALIAS -o StrictHostKeyChecking=yes -o ConnectTimeout=5 $SU@$IP check") \
   && grep -q '^OK ready' <<<"$OUT"; then
  ok "the Pi can reach pc-step on $NAME. In Telegram: /steps ($OUT)"
else
  die "the Pi couldn't run pc-step here (firewall? sshd?): ${OUT:-no answer}"
fi
