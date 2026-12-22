#!/usr/bin/env bash
# ==============================================================================
#  link-media-pc.sh: let the bot on the Pi manage the media PC (Plex, downloads, drives)
#
#    bash scripts/link-media-pc.sh <media-pc-ip> [user]     on the Pi, as the user the bot runs as
#    bash scripts/link-media-pc.sh --unlink                  back to everything on the Pi
#
#  README → "Media on a second machine". Once, after the media PC runs the media roles:
#  1. an SSH key for the bot (~/.ssh/gsbot_media_ed25519, never leaves the Pi), allowed on the
#     media PC only from this Pi's address (asks the media PC's password once)
#  2. the media PC's host key, shown for you to confirm, pinned in ~/.ssh/known_hosts_media
#  3. "Host gsbot-media" in ~/.ssh/config, which docker -H ssh:// and the bot use
#  4. scripts/gsbot/.env (backed up first): MEDIA_HOST=gsbot-media, and the Plex / Jellyfin /
#     qBittorrent / Jackett / Sonarr / Radarr addresses that point at this Pi → the media PC
#
#  The media PC's user must be in its docker group: docker access there is root-equivalent,
#  same as the bot has on the Pi today.
# ==============================================================================
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="$REPO/scripts/gsbot/.env"
ALIAS=gsbot-media
KEY="$HOME/.ssh/gsbot_media_ed25519"
KH="$HOME/.ssh/known_hosts_media"
CFG="$HOME/.ssh/config"
BEGIN="# >>> $ALIAS (scripts/link-media-pc.sh)"; END="# <<< $ALIAS"
ok()  { echo -e "\033[0;32m✔\033[0m $*"; }
die() { echo -e "\033[0;31m✘\033[0m $*" >&2; exit 1; }
[[ $EUID -ne 0 ]] || die "run it as the user the bot runs as, not root"

env_set() {   # env_set KEY value: replace the line or add it (values here are not secrets)
  touch "$ENV_FILE"; chmod 600 "$ENV_FILE"
  if grep -qE "^$1=" "$ENV_FILE"; then sed -i "s|^$1=.*|$1=$2|" "$ENV_FILE"; else printf '%s=%s\n' "$1" "$2" >> "$ENV_FILE"; fi
}
drop_cfg() { [[ -f "$CFG" ]] && sed -i "/^$BEGIN\$/,/^$END\$/d" "$CFG" || true; }

if [[ "${1:-}" == "--unlink" ]]; then
  [[ -f "$ENV_FILE" ]] && sed -i '/^MEDIA_HOST=/d' "$ENV_FILE"
  drop_cfg
  ok "unlinked: the bot looks for everything on this Pi again (the URLs in .env stay; see the .env.bak-* backup)"
  echo "   Telegram: /fix → Restart"; exit 0
fi

IP=${1:-}; USER_M=${2:-$USER}
[[ "$IP" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] || die "usage: bash $0 <media-pc-ip> [user]"
[[ "$USER_M" =~ ^[a-z_][a-z0-9_-]*$ ]] || die "odd user name: $USER_M"
PI_IP=$(ip -4 route get "$IP" 2>/dev/null | sed -nE 's/.* src ([0-9.]+).*/\1/p')
[[ -n "$PI_IP" ]] || die "can't reach $IP from here"
mkdir -p "$HOME/.ssh"; chmod 700 "$HOME/.ssh"

# 2) host key first, confirmed by you (compare with: ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub on the media PC)
HKEY=$(ssh-keyscan -t ed25519 -T 8 "$IP" 2>/dev/null | grep -v '^#' | head -1)
[[ -n "$HKEY" ]] || die "no SSH on $IP:22 (on the media PC: sudo apt install openssh-server)"
echo "The media PC's SSH host key: $(ssh-keygen -lf <(echo "$HKEY") | awk '{print $2}')"
read -r -p "Is that the media PC's key? [y/N] " a; [[ "$a" =~ ^[Yy] ]] || die "stopped, nothing changed"
echo "$HKEY" > "$KH"; chmod 600 "$KH"
ok "host key pinned in $KH"

# 3) ssh config alias, so docker -H ssh://gsbot-media and the bot use this key + host key only
drop_cfg
{ echo "$BEGIN"
  echo "Host $ALIAS"
  echo "  HostName $IP"; echo "  User $USER_M"; echo "  IdentityFile $KEY"; echo "  IdentitiesOnly yes"
  echo "  UserKnownHostsFile $KH"; echo "  StrictHostKeyChecking yes"
  echo "  ServerAliveInterval 15"; echo "  ControlMaster auto"; echo "  ControlPath ~/.ssh/cm-%r@%h:%p"
  echo "  ControlPersist 120"
  echo "$END"; } >> "$CFG"
chmod 600 "$CFG"

# 1) the bot's key, allowed on the media PC only from this Pi
[[ -f "$KEY" ]] || ssh-keygen -q -t ed25519 -N '' -C "gsbot-media@$(hostname)" -f "$KEY"
PUB=$(cut -d' ' -f1,2 "$KEY.pub")
LINE="from=\"$PI_IP\",no-agent-forwarding,no-X11-forwarding $PUB gsbot-media"
echo "Adding the bot's key on $USER_M@$IP (asks that user's password once)…"
ssh -o UserKnownHostsFile="$KH" -o StrictHostKeyChecking=yes -o PreferredAuthentications=publickey,password \
  "$USER_M@$IP" "umask 077; mkdir -p ~/.ssh && touch ~/.ssh/authorized_keys && sed -i '/ gsbot-media\$/d' ~/.ssh/authorized_keys && echo '$LINE' >> ~/.ssh/authorized_keys" \
  || die "couldn't add the key on the media PC"
ok "bot key allowed on the media PC (only from $PI_IP)"

# checks the way the bot will use it
ssh -o BatchMode=yes "$ALIAS" true || die "the key doesn't work yet: ssh $ALIAS true"
ssh -o BatchMode=yes "$ALIAS" docker version --format '{{.Server.Version}}' >/dev/null 2>&1 \
  || die "$USER_M can't use docker on the media PC: there, sudo usermod -aG docker $USER_M, log out and in, run this again"
n=$(docker -H "ssh://$ALIAS" ps -q 2>/dev/null | wc -l) || die "docker -H ssh://$ALIAS doesn't work from here"
ok "docker on the media PC answers ($n containers running)"
if ! ssh -o BatchMode=yes "$ALIAS" sudo -n true 2>/dev/null; then
  echo "⚠ $USER_M can't sudo without a password on the media PC: /diag can explain a lost drive there but not remount it."
  echo "  To allow just that, on the media PC: echo \"$USER_M ALL=(root) NOPASSWD: /usr/bin/mount, /usr/bin/umount, /usr/bin/dmesg\" | sudo tee /etc/sudoers.d/gsbot-media"
fi

# 4) the bot's settings (backup first; only addresses that point at this Pi are changed)
[[ -f "$ENV_FILE" ]] && cp -p "$ENV_FILE" "$ENV_FILE.bak-$(date +%F-%H%M)"
env_set MEDIA_HOST "$ALIAS"
changed=()
for spec in PLEX_URL:32400 JELLYFIN_URL:8096 QBIT_URL:8080 JACKETT_HOST:9117 SONARR_URL:8989 RADARR_URL:7878; do
  k=${spec%%:*}; port=${spec##*:}
  v=$(grep -E "^$k=" "$ENV_FILE" | tail -1 | cut -d= -f2- || true)
  if [[ -z "$v" ]]; then
    nv="http://$IP:$port"
  else
    nv=$(sed -E "s#(://)(127\\.0\\.0\\.1|localhost|${PI_IP//./\\.})([:/]|\\$)#\\1$IP\\3#" <<<"$v")
  fi
  [[ "$nv" != "$v" ]] && { env_set "$k" "$nv"; changed+=("$k"); }
done
ok ".env: MEDIA_HOST=$ALIAS${changed:+; now pointing at $IP: ${changed[*]}}"
echo
echo "Next: Telegram /fix → Restart, then /services (lists both machines) and /diag."
echo "Undo: bash scripts/link-media-pc.sh --unlink"
