#!/usr/bin/env bash
# Install picc (Pi Command Center) for the current user: its own Python venv with Textual, and a
# `picc` command in ~/.local/bin. Works on the Pi (Debian / Raspberry Pi OS) and in WSL.
#
#   picc/install.sh              install, or update after requirements.txt changes
#   picc/install.sh --uninstall  remove it again (the repo is left alone)
#   picc/install.sh --smart      on the Pi: let picc read drive health (SMART) without a password
#                                (asks for your password once; adds /etc/sudoers.d/picc-smart).
#                                Also a /steps row in the bot, which runs it as root for you.
#   picc/install.sh --pi pi@192.168.1.20
#                                on the PC (WSL): also set up SSH to the Pi, so `picc` shows the Pi
#
# The command runs the code straight from this repo, so merges to main (auto-deployed to the Pi)
# update picc too. No sudo needed unless python3-venv is missing (or for --smart).
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HOME_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/picc"
VENV="$HOME_DIR/venv"
BIN="$HOME/.local/bin/picc"

PI_HOST=""
if [[ "${1:-}" == "--pi" ]]; then
  PI_HOST="${2:?usage: picc/install.sh --pi user@host}"
fi

SMART_RULE=/etc/sudoers.d/picc-smart

# The only commands the rule allows: read-only, exact arguments, one character for the disk.
# No `*` on purpose: in sudoers it would also allow extra arguments such as `-s off`.
# Keep in step with SMARTCTL / SMART_ARGS in picc/storage.py (picc/tests/test_storage.py compares them).
smart_rule() {
  cat <<RULE
# Written by picc/install.sh --smart: picc may read drive health (SMART), nothing else.
$1 ALL=(root) NOPASSWD: /usr/sbin/smartctl -j -H -A -i /dev/sd[a-z]
$1 ALL=(root) NOPASSWD: /usr/sbin/smartctl -j -d sat -H -A -i /dev/sd[a-z]
$1 ALL=(root) NOPASSWD: /usr/sbin/smartctl -j -H -A -i /dev/nvme[0-9]n[0-9]
$1 ALL=(root) NOPASSWD: /usr/sbin/smartctl -j -d sat -H -A -i /dev/nvme[0-9]n[0-9]
RULE
}

if [[ "${1:-}" == "--smart" ]]; then
  if [[ $EUID -eq 0 ]]; then     # the bot's /steps runs this as root: the rule is for the repo's owner
    WHO="$(stat -c %U "$REPO")"; SUDO=()
  else
    WHO="$(id -un)"; SUDO=(sudo)
  fi
  [[ "$WHO" != root ]] || { echo "✘ this repo belongs to root; the rule is for the user that runs picc"; exit 1; }
  # the name goes into a sudoers file: refuse anything that isn't a plain user name
  [[ "$WHO" =~ ^[a-z_][a-z0-9_-]*$ ]] || { echo "✘ user name '$WHO' has unusual characters; not writing a sudoers rule for it"; exit 1; }
  if [[ ! -x /usr/sbin/smartctl ]]; then
    echo "→ smartctl is missing; installing smartmontools (asks for your password)"
    "${SUDO[@]}" apt-get install -y smartmontools
  fi
  TMP="$(mktemp)"
  trap 'rm -f "$TMP"' EXIT
  smart_rule "$WHO" > "$TMP"
  # check it before it goes live: a broken file in /etc/sudoers.d can lock sudo
  "${SUDO[@]}" visudo -cf "$TMP" >/dev/null || { echo "✘ the rule didn't pass visudo's check; nothing changed"; exit 1; }
  # sudo skips names with a dot, so .new is not read; the rename then swaps it in at once
  "${SUDO[@]}" install -o root -g root -m 0440 "$TMP" "$SMART_RULE.new"
  "${SUDO[@]}" mv -f "$SMART_RULE.new" "$SMART_RULE"
  echo "✔ $WHO can now read drive health without a password ($SMART_RULE). picc's Storage tab shows it."
  echo "  Undo: sudo rm $SMART_RULE"
  exit 0
fi

if [[ "${1:-}" == "--uninstall" ]]; then
  rm -rf "$HOME_DIR" "$BIN"
  if [[ -e "$SMART_RULE" ]]; then
    echo "→ removing the drive health rule $SMART_RULE (asks for your password)"
    sudo rm -f "$SMART_RULE" || echo "  couldn't remove it. Run: sudo rm $SMART_RULE"
  fi
  echo "✔ picc removed"
  exit 0
fi

command -v python3 >/dev/null || { echo "✘ python3 is missing. Install it: sudo apt install python3"; exit 1; }
if ! python3 -c 'import venv, ensurepip' 2>/dev/null; then
  echo "→ Python's venv module is missing; installing python3-venv (asks for your password)"
  sudo apt-get install -y python3-venv
fi

echo "→ setting up $VENV"
python3 -m venv "$VENV"
"$VENV/bin/python" -m pip install --quiet --upgrade pip
"$VENV/bin/python" -m pip install --quiet -r "$REPO/picc/requirements.txt"

mkdir -p "$(dirname "$BIN")"
cat > "$BIN" <<LAUNCHER
#!/bin/sh
# picc launcher, written by $REPO/picc/install.sh
PYTHONPATH="$REPO\${PYTHONPATH:+:\$PYTHONPATH}" exec "$VENV/bin/python" -m picc "\$@"
LAUNCHER
chmod +x "$BIN"

"$BIN" --help >/dev/null

if [[ -n "$PI_HOST" ]]; then
  CONF="${XDG_CONFIG_HOME:-$HOME/.config}/picc/picc.env"
  mkdir -p "$(dirname "$CONF")"
  echo "PICC_PI=$PI_HOST" > "$CONF"
  echo "→ picc will show $PI_HOST (saved in $CONF; picc --local looks at this machine instead)"
  if [[ ! -f "$HOME/.ssh/id_ed25519" && ! -f "$HOME/.ssh/id_rsa" ]]; then
    echo "→ making an SSH key for this PC (~/.ssh/id_ed25519)"
    mkdir -p "$HOME/.ssh" && chmod 700 "$HOME/.ssh"
    ssh-keygen -q -t ed25519 -N "" -f "$HOME/.ssh/id_ed25519"
  fi
  if ssh -o BatchMode=yes -o ConnectTimeout=6 "$PI_HOST" true 2>/dev/null; then
    echo "✔ SSH to $PI_HOST works with your key"
  else
    echo "→ copying your key to the Pi: type the Pi user's password once"
    ssh-copy-id "$PI_HOST" && echo "✔ SSH to $PI_HOST works with your key" \
      || echo "✘ couldn't copy the key. Is the Pi on? Try: ssh $PI_HOST"
  fi
fi
echo "✔ picc installed. Start it with:  picc        (or try made-up data: picc --demo)"
case ":$PATH:" in
  *":$HOME/.local/bin:"*) ;;
  *) echo "  Note: ~/.local/bin isn't on your PATH yet. Log out and back in, or run: export PATH=\"\$HOME/.local/bin:\$PATH\"";;
esac
