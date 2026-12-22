#!/usr/bin/env bash
# ==============================================================================
#  apply-config.sh — put libraries.yml into Kometa's live config.yml
#
#  Usage (on the Pi, from the repo):
#    bash config/kometa/apply-config.sh            # live config: /mnt/HDD/appdata/kometa/config.yml
#    bash config/kometa/apply-config.sh /path/to/config.yml
#
#  Keeps every section of the live config except `libraries:` and `settings:`
#  (so plex / tmdb / mdblist tokens and keys stay exactly as they are), and
#  takes `libraries:` and `settings:` from libraries.yml. Backs up first.
# ==============================================================================
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="$HERE/libraries.yml"
LIVE="${1:-/mnt/HDD/appdata/kometa/config.yml}"

[[ -f "$SRC" ]]  || { echo "✘ missing $SRC"; exit 1; }
[[ -f "$LIVE" ]] || { echo "✘ live config not found: $LIVE"; exit 1; }
grep -q '^plex:' "$LIVE" || { echo "✘ $LIVE has no plex: section, refusing"; exit 1; }

BACKUP="$LIVE.bak-$(date +%Y%m%d-%H%M%S)"
cp -p "$LIVE" "$BACKUP"
echo "✔ backup: $BACKUP"

TMP="$(mktemp)"
trap 'rm -f "$TMP"' EXIT

# 1) live config without its libraries:/settings: sections
awk '
  /^[A-Za-z_]+:/ { skip = ($1 == "libraries:" || $1 == "settings:") }
  !skip
' "$LIVE" > "$TMP"
# 2) libraries:/settings: from libraries.yml (drop its header comments)
{ echo; sed -n '/^libraries:/,$p' "$SRC"; } >> "$TMP"

# Sanity check: valid YAML with the sections Kometa needs
if python3 -c "import yaml" 2>/dev/null; then
  python3 - "$TMP" <<'EOF'
import sys, yaml
d = yaml.safe_load(open(sys.argv[1]))
for k in ("plex", "tmdb", "libraries", "settings"):
    assert k in d, f"missing {k}:"
assert d["plex"].get("token"), "plex token is empty"
print("✔ YAML OK:", ", ".join(d["libraries"]))
EOF
else
  echo "• python3-yaml not installed, skipping the YAML check"
fi

# Keep owner/permissions of the original
cat "$TMP" > "$LIVE"
echo "✔ updated $LIVE"
echo
echo "Kometa picks it up on its next run (03:00, KOMETA_TIMES in docker-compose.yml)."
echo "Undo: cp \"$BACKUP\" \"$LIVE\""
