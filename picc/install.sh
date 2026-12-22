#!/usr/bin/env bash
# Install picc (Pi Command Center) for the current user: its own Python venv with Textual, and a
# `picc` command in ~/.local/bin. Works on the Pi (Debian / Raspberry Pi OS) and in WSL.
#
#   picc/install.sh              install, or update after requirements.txt changes
#   picc/install.sh --uninstall  remove it again (the repo is left alone)
#   picc/install.sh --pi pi@192.168.1.20
#                                on the PC (WSL): also set up SSH to the Pi, so `picc` shows the Pi
#
# The command runs the code straight from this repo, so merges to main (auto-deployed to the Pi)
# update picc too. No sudo needed unless python3-venv is missing.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HOME_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/picc"
VENV="$HOME_DIR/venv"
BIN="$HOME/.local/bin/picc"

PI_HOST=""
if [[ "${1:-}" == "--pi" ]]; then
  PI_HOST="${2:?usage: picc/install.sh --pi user@host}"
fi

if [[ "${1:-}" == "--uninstall" ]]; then
  rm -rf "$HOME_DIR" "$BIN"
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
