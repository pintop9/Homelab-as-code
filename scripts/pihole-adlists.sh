#!/usr/bin/env bash
# ==============================================================================
#  pihole-adlists.sh — make sure the blocklists in config/pihole/adlists.txt are on the Pi-hole
#
#  Adds each list that isn't in the running Pi-hole's gravity.db yet, then, only if it added
#  one, rebuilds gravity (pihole -g) and checks that each new list downloaded.
#  Only adds: a list that's already there (even switched off) is left exactly as it is, and
#  lists you added yourself in the admin page or picc are never touched.
#
#  Run by scripts/pi-deploy.sh on every deploy where a list is missing or this list changed, or by hand:
#    bash scripts/pihole-adlists.sh            # add what's missing
#    bash scripts/pihole-adlists.sh --check    # only say what's missing, change nothing
#
#  Exit: 0 every list is there (and the new ones downloaded), 1 a new list didn't download
#  or gravity failed, 2 couldn't run (Pi-hole not running, bad list file, no docker).
#  The last line of output is a one-line summary (pi-deploy.sh puts it in its Telegram message).
#
#  Env: PIHOLE_CONTAINER (pihole), PIHOLE_ADLISTS_FILE (config/pihole/adlists.txt),
#       PIHOLE_GRAVITY_TIMEOUT (seconds, 900)
# ==============================================================================
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CTR="${PIHOLE_CONTAINER:-pihole}"
FILE="${PIHOLE_ADLISTS_FILE:-$DIR/config/pihole/adlists.txt}"
GRAVITY_TIMEOUT="${PIHOLE_GRAVITY_TIMEOUT:-900}"
DB=/etc/pihole/gravity.db
CHECK=0
case "${1:-}" in
  "") ;;
  --check) CHECK=1 ;;
  -h|--help) sed -n '2,21p' "$0"; exit 0 ;;
  *) echo "usage: $0 [--check]" >&2; exit 2 ;;
esac

die() { echo "Pi-hole blocklists: $*"; exit 2; }

DOCKER=(docker)
if ! docker info >/dev/null 2>&1; then
  if sudo -n docker info >/dev/null 2>&1; then DOCKER=(sudo -n docker); else die "can't reach docker"; fi
fi
[[ "$("${DOCKER[@]}" inspect -f '{{.State.Running}}' "$CTR" 2>/dev/null)" == true ]] \
  || die "the $CTR container isn't running, nothing changed"
[[ -r "$FILE" ]] || die "can't read $FILE"

sql() { "${DOCKER[@]}" exec "$CTR" pihole-FTL sqlite3 "$DB" "$1"; }
lit() { local v=${1//\'/\'\'}; printf "'%s'" "$v"; }   # an SQL string literal: ' doubled

# lines: "<address> [note]"; blank lines and # comments skipped. Only https:// and file://
# addresses made of plain URL characters (no quotes or spaces); they still go into SQL quoted.
URLS=(); NOTES=()
n=0; BASE=$(basename "$FILE")
while IFS= read -r line || [[ -n "$line" ]]; do
  n=$((n + 1))
  line="${line#"${line%%[![:space:]]*}"}"
  [[ -z "$line" || "$line" == \#* ]] && continue
  url="${line%%[[:space:]]*}"
  note="${line#"$url"}"; note="${note#"${note%%[![:space:]]*}"}"
  [[ "$url" =~ ^(https|file)://[A-Za-z0-9._~:/?#@!\$\&()*+,\;=%-]+$ ]] \
    || die "line $n of $BASE: not an https:// or file:// address: $url"
  [[ "$note" =~ ^[A-Za-z0-9\ ._:/()+,-]*$ ]] \
    || die "line $n of $BASE: the note may only use letters, digits, spaces and ._:/()+,-"
  URLS+=("$url"); NOTES+=("$note")
done < "$FILE"
((${#URLS[@]})) || { echo "Pi-hole blocklists: $BASE lists none, nothing to do"; exit 0; }

have=$(sql "SELECT address FROM adlist") || die "can't read the blocklists from $CTR's gravity.db"
MISSING=(); MNOTES=()
for i in "${!URLS[@]}"; do
  grep -qxF -- "${URLS[$i]}" <<<"$have" || { MISSING+=("${URLS[$i]}"); MNOTES+=("${NOTES[$i]}"); }
done
name() { if [[ -n "$2" ]]; then echo "$2"; else echo "$1"; fi; }

if ((${#MISSING[@]} == 0)); then
  echo "Pi-hole blocklists: all ${#URLS[@]} from $BASE are already there"
  exit 0
fi
if ((CHECK)); then
  for i in "${!MISSING[@]}"; do echo "missing: ${MISSING[$i]}"; done
  echo "Pi-hole blocklists: ${#MISSING[@]} of ${#URLS[@]} missing (--check, nothing changed)"
  exit 0
fi

# the database's own trigger puts each new list in the Default group, as the admin page does
for i in "${!MISSING[@]}"; do
  note="${MNOTES[$i]:-added by the repo}"
  sql "INSERT OR IGNORE INTO adlist (address, enabled, comment) VALUES ($(lit "${MISSING[$i]}"), 1, $(lit "$note (config/pihole/adlists.txt)"))" \
    || die "couldn't add ${MISSING[$i]}"
  echo "▸ added $(name "${MISSING[$i]}" "${MNOTES[$i]}")"
done

echo "▸ rebuilding gravity (downloads every list, can take a few minutes)"
if out=$(timeout "$GRAVITY_TIMEOUT" "${DOCKER[@]}" exec "$CTR" pihole -g 2>&1); then grc=0; else grc=$?; fi
[[ $grc -eq 0 ]] || printf '%s\n' "$out" | tail -n 15

# adlist.status after gravity: 1 downloaded, 2 unchanged, 3 download failed but an older copy
# was used, 4 download failed and there's no copy (Pi-hole's own codes)
GOOD=(); BAD=()
for i in "${!MISSING[@]}"; do
  row=$(sql "SELECT status || ' ' || number FROM adlist WHERE address = $(lit "${MISSING[$i]}")" || true)
  st=${row%% *}; num=${row##* }
  label=$(name "${MISSING[$i]}" "${MNOTES[$i]}")
  if [[ "$st" =~ ^[12]$ && "$num" =~ ^[0-9]+$ && "$num" -gt 0 ]]; then GOOD+=("$label ($num domains)")
  else BAD+=("$label"); fi
done
if [[ $grc -ne 0 ]]; then
  echo "Pi-hole blocklists: added ${#MISSING[@]}, but rebuilding gravity failed (exit $grc); the old blocklists stay in use. Retry: docker exec $CTR pihole -g"
  exit 1
fi
if ((${#BAD[@]})); then
  echo "Pi-hole blocklists: added, but these didn't download: ${BAD[*]}. Pi-hole retries at its weekly gravity update, or now: docker exec $CTR pihole -g"
  exit 1
fi
echo "Pi-hole blocklists: added ${GOOD[*]}"
