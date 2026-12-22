#!/usr/bin/env bash
# ==============================================================================
#  install-uv.sh: uv (github.com/astral-sh/uv) for the Pi's CI runners, root-owned, so the Pi's jobs
#  run the same `uv run --python 3.12 ...` commands as the PC's runners.
#  Called by install-pi-runner.sh and install-pi-gate-runner.sh (as root); safe to re-run.
#
#  - the latest release for this CPU, checked against GitHub's published sha256 for the file
#  - installed to /usr/local/lib/gsbot-ci/uv (root:root 755); /usr/local/bin/uv points there, unless
#    another uv is already there (then that one is used and left alone)
#  - each runner keeps its own Pythons and cache in its own home (~/.local/share/uv, ~/.cache/uv)
# ==============================================================================
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Run with sudo: sudo bash $0"; exit 1; }
DIR=/usr/local/lib/gsbot-ci
BIN=$DIR/uv
LINK=/usr/local/bin/uv

case "$(uname -m)" in
  aarch64) T=aarch64-unknown-linux-gnu ;;
  armv7l)  T=armv7-unknown-linux-gnueabihf ;;
  x86_64)  T=x86_64-unknown-linux-gnu ;;
  *) echo "✘ uv: unsupported CPU $(uname -m)"; exit 1 ;;
esac
FILE="uv-$T.tar.gz"

REL=$(curl -fsSL https://api.github.com/repos/astral-sh/uv/releases/latest)
read -r VER SUM < <(FILE=$FILE python3 -c '
import json, os, sys
r = json.load(sys.stdin); f = os.environ["FILE"]
d = next((x.get("digest") or "" for x in r.get("assets", []) if x["name"] == f), "")
print(r["tag_name"], d[7:] if d.startswith("sha256:") else "-")' <<<"$REL")
[[ -n "${VER:-}" ]] || { echo "✘ uv: couldn't find the latest release"; exit 1; }
if [[ ! "$SUM" =~ ^[0-9a-f]{64}$ ]]; then
  # older releases: the hash is its own asset next to the file
  SUM=$(curl -fsSL "https://github.com/astral-sh/uv/releases/download/$VER/$FILE.sha256" | awk '{print $1}')
fi
[[ "$SUM" =~ ^[0-9a-f]{64}$ ]] || { echo "✘ uv: no published sha256 for $FILE ($VER); not installing an unverified uv"; exit 1; }

if [[ -x $BIN ]] && [[ "$("$BIN" --version 2>/dev/null | awk '{print $2}')" == "$VER" ]]; then
  echo "✔ uv $VER already installed ($BIN)"
else
  TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT
  curl -fsSL -o "$TMP/uv.tgz" "https://github.com/astral-sh/uv/releases/download/$VER/$FILE"
  echo "$SUM  $TMP/uv.tgz" | sha256sum -c - >/dev/null || { echo "✘ uv: checksum mismatch, not installed"; exit 1; }
  tar xzf "$TMP/uv.tgz" -C "$TMP"
  install -d -o root -g root -m 755 "$DIR"
  install -o root -g root -m 755 "$TMP/uv-$T/uv" "$BIN.new"
  mv -f "$BIN.new" "$BIN"
  echo "✔ uv $VER installed ($BIN), sha256 matches GitHub's published hash"
fi

if [[ -L $LINK && "$(readlink "$LINK")" == "$BIN" ]]; then :
elif [[ -e $LINK || -L $LINK ]]; then echo "⚠ $LINK is another uv; the runners use that one ($("$LINK" --version 2>/dev/null || echo '?'))"
else ln -s "$BIN" "$LINK"; echo "✔ $LINK → $BIN"; fi
