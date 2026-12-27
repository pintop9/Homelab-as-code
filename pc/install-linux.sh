#!/usr/bin/env bash
# ==============================================================================
#  install-linux.sh: let the Pi's bot (/pc) see and switch this Linux install (Pop!_OS or Omarchy)
#
#    sudo bash pc/install-linux.sh            set up (safe to re-run)
#    sudo bash pc/install-linux.sh --remove   undo
#
#  1. OpenSSH server on port 22 (installed if missing), ufw rule for the Pi only
#  2. /usr/local/sbin/pc-power + a sudoers rule that allows only that one program
#  3. the bot's key (made on the Pi, over the Hermes SSH key) in your authorized_keys, locked to
#     pc-power and to the Pi's address
#  4. this PC's SSH host key + "linux <ip> 22 <you>" written to the Pi, so the bot checks it's
#     really this PC (no trust-on-first-use)
# ==============================================================================
set -euo pipefail
[[ $EUID -eq 0 && -n "${SUDO_USER:-}" ]] || { echo "Run with sudo as your normal user: sudo bash $0"; exit 1; }
U=$SUDO_USER; H=$(getent passwd "$U" | cut -d: -f6)
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PI_HOST=${PI_HOST:-192.168.1.3}; PI_USER=${PI_USER:-pi}
PI_KEY=${PI_KEY:-$H/.ssh/hermes_pi_ed25519}
TAG=gsbot-pc-power
AK="$H/.ssh/authorized_keys"
ok()  { echo -e "\033[0;32m✔\033[0m $*"; }
die() { echo -e "\033[0;31m✘\033[0m $*" >&2; exit 1; }
pi()  { sudo -u "$U" ssh -i "$PI_KEY" -o BatchMode=yes -o IdentitiesOnly=yes -o ConnectTimeout=8 "$PI_USER@$PI_HOST" "$@"; }

if [[ "${1:-}" == "--remove" ]]; then
  rm -f /usr/local/sbin/pc-power /etc/sudoers.d/pc-power
  [[ -f "$AK" ]] && sed -i "/ $TAG\$/d" "$AK"
  pi "sed -i '/^linux /d' ~/.ssh/pc_hosts 2>/dev/null; ssh-keygen -R '$(hostname -I | awk '{print $1}')' -f ~/.ssh/pc_known_hosts >/dev/null 2>&1" || true
  ok "removed (OpenSSH server and the ufw rule stay)"; exit 0
fi

# Pop!_OS/Ubuntu (apt) or Arch/Omarchy (pacman). pkg <apt name> <pacman name>
pkg() {
  if command -v apt-get >/dev/null; then apt-get install -y "$1" >/dev/null
  elif command -v pacman >/dev/null; then pacman -S --needed --noconfirm "$2" >/dev/null
  else die "no apt-get or pacman: install $1 yourself, then run this again"; fi
}

command -v efibootmgr >/dev/null || pkg efibootmgr efibootmgr
[[ -d /sys/firmware/efi ]] || die "this PC boots in legacy BIOS mode; 'reboot into Windows' needs UEFI"
efibootmgr | grep -q 'Windows Boot Manager' || echo "⚠ no 'Windows Boot Manager' firmware entry: /pc can restart and shut down, not switch to Windows"
[[ -f "$PI_KEY" ]] || die "no $PI_KEY (the Hermes key for the Pi). Set PI_KEY=… to another key that logs in to $PI_USER@$PI_HOST"

# 1) sshd
# The unit is ssh.service on Debian/Ubuntu and sshd.service on Arch: check for either
if ! command -v sshd >/dev/null || ! { systemctl list-unit-files ssh.service >/dev/null 2>&1 \
     || systemctl list-unit-files sshd.service >/dev/null 2>&1; }; then
  pkg openssh-server openssh
fi
systemctl enable --now ssh >/dev/null 2>&1 || systemctl enable --now sshd >/dev/null 2>&1
if command -v ufw >/dev/null && ufw status | grep -q '^Status: active'; then
  ufw allow from "$PI_HOST" to any port 22 proto tcp comment 'Pi bot /pc' >/dev/null
  if ufw status | grep -E '^(22(/tcp)?|OpenSSH)[[:space:]]+ALLOW[[:space:]]+(IN[[:space:]]+)?Anywhere' >/dev/null; then
    echo "⚠ ufw also allows SSH from anywhere (an existing rule, left as is). The bot's key only works from $PI_HOST either way."
  fi
fi
ok "OpenSSH server on :22"

# 2) pc-power, and sudo for exactly that program
install -o root -g root -m 755 "$DIR/pc-power" /usr/local/sbin/pc-power
echo "$U ALL=(root) NOPASSWD: /usr/local/sbin/pc-power" > /etc/sudoers.d/pc-power
chmod 440 /etc/sudoers.d/pc-power; visudo -cf /etc/sudoers.d/pc-power >/dev/null
ok "/usr/local/sbin/pc-power + sudoers rule"

# 3) the bot's key, made on the Pi (the private half never leaves it)
PUB=$(pi "mkdir -p ~/.ssh && chmod 700 ~/.ssh && { test -f ~/.ssh/pc_power_ed25519 || ssh-keygen -q -t ed25519 -N '' -C $TAG -f ~/.ssh/pc_power_ed25519; } && cat ~/.ssh/pc_power_ed25519.pub") \
  || die "couldn't log in to $PI_USER@$PI_HOST with $PI_KEY"
read -r ktype kdata _ <<<"$PUB"
[[ "$ktype" == ssh-ed25519 && -n "$kdata" ]] || die "unexpected key from the Pi: ${PUB:0:40}"
sudo -u "$U" mkdir -p "$H/.ssh"; sudo -u "$U" touch "$AK"; chmod 700 "$H/.ssh"; chmod 600 "$AK"
sed -i "/ $TAG\$/d" "$AK"
printf '%s\n' "from=\"$PI_HOST\",restrict,command=\"sudo -n /usr/local/sbin/pc-power \\\"\${SSH_ORIGINAL_COMMAND:-status}\\\"\" $ktype $kdata $TAG" >> "$AK"
chown "$U:" "$AK"
ok "bot key in $AK (only pc-power, only from $PI_HOST)"

# 4) tell the Pi how to reach this OS and which host key to expect
IP=$(ip -4 route get "$PI_HOST" 2>/dev/null | sed -nE 's/.* src ([0-9.]+).*/\1/p')
[[ -n "$IP" ]] || die "can't find this PC's address towards $PI_HOST"
HK=$(cut -d' ' -f1,2 /etc/ssh/ssh_host_ed25519_key.pub)
pi "touch ~/.ssh/pc_known_hosts ~/.ssh/pc_hosts && chmod 600 ~/.ssh/pc_known_hosts ~/.ssh/pc_hosts \
  && { ssh-keygen -R '$IP' -f ~/.ssh/pc_known_hosts; ssh-keygen -R '[$IP]:22' -f ~/.ssh/pc_known_hosts; } >/dev/null 2>&1; echo '$IP $HK' >> ~/.ssh/pc_known_hosts \
  && sed -i '/^linux /d' ~/.ssh/pc_hosts && echo 'linux $IP 22 $U' >> ~/.ssh/pc_hosts"
ok "the Pi knows this Linux: $U@$IP:22 (host key pinned)"

# test the way the bot will run it
if pi "ssh -i ~/.ssh/pc_power_ed25519 -o BatchMode=yes -o IdentitiesOnly=yes -o UserKnownHostsFile=~/.ssh/pc_known_hosts -o StrictHostKeyChecking=yes -o ConnectTimeout=5 $U@$IP status" | grep -q '^OK'; then
  ok "the Pi can reach pc-power. In Telegram: /pc"
else
  die "the Pi couldn't run pc-power here (firewall? sshd?). Try on the Pi: ssh -i ~/.ssh/pc_power_ed25519 -o UserKnownHostsFile=~/.ssh/pc_known_hosts $U@$IP status"
fi
