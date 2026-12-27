#!/usr/bin/env bash
# ==============================================================================
#  install-ansible-linux.sh: let the Pi's Ansible (the handheld remote) run jobs on this Omarchy
#
#    sudo bash pc/install-ansible-linux.sh            set up (safe to re-run)
#    sudo bash pc/install-ansible-linux.sh --remove   undo
#
#  Run after pc/install-linux.sh (/pc) and after scripts/install-pc-remote.sh on the Pi.
#  1. a pc-ansible user: no password (key login only), sudo without a password, so Ansible can
#     install updates. Its key is the Pi's Ansible key, usable only from the Pi's address.
#  2. this network card's MAC address on the Pi (~/.ssh/pc_wol) for Wake-on-LAN
#  3. a test from the Pi: Ansible's ping
# ==============================================================================
set -euo pipefail
[[ $EUID -eq 0 && -n "${SUDO_USER:-}" ]] || { echo "Run with sudo as your normal user: sudo bash $0"; exit 1; }
U=$SUDO_USER; H=$(getent passwd "$U" | cut -d: -f6)
PI_HOST=${PI_HOST:-192.168.1.3}; PI_USER=${PI_USER:-pi}
PI_KEY=${PI_KEY:-$H/.ssh/hermes_pi_ed25519}
AU=pc-ansible
TAG=gsbot-pc-ansible
ok()  { echo -e "\033[0;32m✔\033[0m $*"; }
warn() { echo -e "\033[0;33m!\033[0m $*"; }
die() { echo -e "\033[0;31m✘\033[0m $*" >&2; exit 1; }
pi()  { sudo -u "$U" ssh -i "$PI_KEY" -o BatchMode=yes -o IdentitiesOnly=yes -o ConnectTimeout=8 "$PI_USER@$PI_HOST" "$@"; }

if [[ "${1:-}" == "--remove" ]]; then
  rm -f /etc/sudoers.d/pc-ansible
  id "$AU" >/dev/null 2>&1 && userdel -r "$AU" 2>/dev/null || true
  ok "removed the $AU user (the Pi's ~/.ssh/pc_wol stays; Windows' installer manages it too)"; exit 0
fi

[[ -x /usr/local/sbin/pc-power ]] || die "set up /pc first: sudo bash pc/install-linux.sh"
# the Status job counts waiting updates with checkupdates (Omarchy ships it; a trimmed install may not)
command -v checkupdates >/dev/null || pacman -S --needed --noconfirm pacman-contrib >/dev/null \
  || die "couldn't install pacman-contrib (checkupdates)"
[[ -f "$PI_KEY" ]] || die "no $PI_KEY (the Hermes key for the Pi). Set PI_KEY=… to another key that logs in to $PI_USER@$PI_HOST"

# 1) the pc-ansible user and its key
PUB=$(pi 'cat ~/.ssh/pc_ansible_ed25519.pub 2>/dev/null || echo missing') || die "couldn't log in to $PI_USER@$PI_HOST with $PI_KEY"
read -r ktype kdata _ <<<"$PUB"
[[ "$ktype" != missing ]] || die "no Ansible key on the Pi yet: run sudo bash scripts/install-pc-remote.sh there first"
[[ "$ktype" == ssh-ed25519 && -n "$kdata" ]] || die "unexpected key from the Pi: ${PUB:0:40}"
id "$AU" >/dev/null 2>&1 || useradd --create-home --shell /bin/bash --comment "Pi Ansible (handheld remote)" "$AU"
passwd -l "$AU" >/dev/null
AH=$(getent passwd "$AU" | cut -d: -f6)
install -d -o "$AU" -g "$AU" -m 700 "$AH/.ssh"
printf '%s\n' "from=\"$PI_HOST\",no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty $ktype $kdata $TAG" > "$AH/.ssh/authorized_keys"
chown "$AU:$AU" "$AH/.ssh/authorized_keys"; chmod 600 "$AH/.ssh/authorized_keys"
echo "$AU ALL=(ALL) NOPASSWD: ALL" > /etc/sudoers.d/pc-ansible
chmod 440 /etc/sudoers.d/pc-ansible; visudo -cf /etc/sudoers.d/pc-ansible >/dev/null
ok "$AU user: key from the Pi only ($PI_HOST), no password, sudo for Ansible"

# 2) Wake-on-LAN: the card that reaches the Pi
DEV=$(ip -4 route get "$PI_HOST" 2>/dev/null | sed -nE 's/.* dev ([^ ]+).*/\1/p')
[[ -n "$DEV" ]] || die "can't find the network card towards $PI_HOST"
MAC=$(cat "/sys/class/net/$DEV/address")
BCAST=$(ip -4 addr show dev "$DEV" | sed -nE 's/.* brd ([0-9.]+).*/\1/p' | head -1)
[[ "$MAC" =~ ^([0-9a-f]{2}:){5}[0-9a-f]{2}$ ]] || die "unexpected MAC address on $DEV: $MAC"
[[ "$BCAST" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || BCAST=255.255.255.255
pi "umask 077 && echo '$MAC $BCAST' > ~/.ssh/pc_wol"
ok "Wake-on-LAN on the Pi: $MAC via $BCAST ($DEV)"
[[ -d "/sys/class/net/$DEV/wireless" ]] && warn "$DEV is Wi-Fi: most PCs only wake from a cable"
if command -v ethtool >/dev/null; then
  ethtool "$DEV" 2>/dev/null | grep -qE '^\s*Wake-on: .*g' || warn "Wake-on-LAN looks off on $DEV (ethtool -s $DEV wol g; and in the BIOS)"
fi

# 3) test the way the remote will run it
if pi "~/.local/share/pc-remote/bin/pc-remote ping linux 2>&1" | grep -q SUCCESS; then
  ok "the Pi's Ansible reaches this PC. Open the remote page or the handheld app."
else
  die "the Pi's Ansible couldn't reach this PC. On the Pi: ~/.local/share/pc-remote/bin/pc-remote ping linux"
fi
