#!/usr/bin/env bash
# ==============================================================================
#  pihole-allowlist.sh — make sure the domains in config/pihole/allowlist.txt are on Pi-hole's allowlist
#
#  Adds each domain that isn't an exact allow entry in the running Pi-hole's gravity.db yet, then,
#  only if it added one, has Pi-hole reload its lists (pihole reloadlists: seconds, no download and
#  no gravity rebuild). An allow entry wins over every blocklist; it covers that exact name only.
#  Only adds: an entry that's already there (even switched off) is left exactly as it is, entries
#  you added yourself in the admin page are never touched, and a domain you put on your own exact
#  deny list is left alone (reported, not allowed), because that was your choice.
#
#  Run by scripts/pi-deploy.sh on every deploy where a domain is missing or this list changed, or by hand:
#    bash scripts/pihole-allowlist.sh            # add what's missing
#    bash scripts/pihole-allowlist.sh --check    # only say what's missing, change nothing
#
#  Exit: 0 every domain is there, 1 Pi-hole didn't take the new ones (reload failed), 2 couldn't run
#  (Pi-hole not running, bad list file, no docker). The last line of output is a one-line summary
#  (pi-deploy.sh puts it in its Telegram message).
#
#  Env: PIHOLE_CONTAINER (pihole), PIHOLE_ALLOWLIST_FILE (config/pihole/allowlist.txt)
# ==============================================================================
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CTR="${PIHOLE_CONTAINER:-pihole}"
FILE="${PIHOLE_ALLOWLIST_FILE:-$DIR/config/pihole/allowlist.txt}"
DB=/etc/pihole/gravity.db
CHECK=0
case "${1:-}" in
  "") ;;
  --check) CHECK=1 ;;
  -h|--help) sed -n '2,21p' "$0"; exit 0 ;;
  *) echo "usage: $0 [--check]" >&2; exit 2 ;;
esac

die() { echo "Pi-hole allowlist: $*"; exit 2; }

DOCKER=(docker)
if ! docker info >/dev/null 2>&1; then
  if sudo -n docker info >/dev/null 2>&1; then DOCKER=(sudo -n docker); else die "can't reach docker"; fi
fi
[[ "$("${DOCKER[@]}" inspect -f '{{.State.Running}}' "$CTR" 2>/dev/null)" == true ]] \
  || die "the $CTR container isn't running, nothing changed"
[[ -r "$FILE" ]] || die "can't read $FILE"

sql() { "${DOCKER[@]}" exec "$CTR" pihole-FTL sqlite3 "$DB" "$1"; }
lit() { local v=${1//\'/\'\'}; printf "'%s'" "$v"; }   # an SQL string literal: ' doubled

# lines: "<domain> [note]"; blank lines and # comments skipped. Exact domains only, written in
# lower case (international names in their xn-- form): no wildcards, regexes or addresses.
LABEL='[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?'
DOMS=(); NOTES=()
n=0; BASE=$(basename "$FILE")
while IFS= read -r line || [[ -n "$line" ]]; do
  n=$((n + 1))
  line="${line#"${line%%[![:space:]]*}"}"
  [[ -z "$line" || "$line" == \#* ]] && continue
  dom="${line%%[[:space:]]*}"
  note="${line#"$dom"}"; note="${note#"${note%%[![:space:]]*}"}"
  [[ ${#dom} -le 253 && "$dom" =~ ^$LABEL(\.$LABEL)+$ && ! "$dom" =~ ^[0-9.]+$ ]] \
    || die "line $n of $BASE: not a domain in lower case (one exact name, no * or regex): $dom"
  [[ "$note" =~ ^[A-Za-z0-9\ ._:/()+,-]*$ ]] \
    || die "line $n of $BASE: the note may only use letters, digits, spaces and ._:/()+,-"
  for d in "${DOMS[@]}"; do [[ "$d" == "$dom" ]] && die "line $n of $BASE: $dom is listed twice"; done
  DOMS+=("$dom"); NOTES+=("$note")
done < "$FILE"
((${#DOMS[@]})) || { echo "Pi-hole allowlist: $BASE lists none, nothing to do"; exit 0; }

# domainlist.type: 0 exact allow, 1 exact deny (2/3 are regex, which this script never writes)
allowed=$(sql "SELECT domain FROM domainlist WHERE type = 0") \
  || die "can't read the allowlist from $CTR's gravity.db"
denied=$(sql "SELECT domain FROM domainlist WHERE type = 1") \
  || die "can't read the deny list from $CTR's gravity.db"
MISSING=(); MNOTES=(); DENIED=()
for i in "${!DOMS[@]}"; do
  d=${DOMS[$i]}
  grep -qxF -- "$d" <<<"$allowed" && continue
  if grep -qxF -- "$d" <<<"$denied"; then DENIED+=("$d"); continue; fi
  MISSING+=("$d"); MNOTES+=("${NOTES[$i]}")
done
deny_note() { ((${#DENIED[@]})) && echo " (left alone, on your own deny list: ${DENIED[*]})" || true; }

if ((${#MISSING[@]} == 0)); then
  echo "Pi-hole allowlist: all ${#DOMS[@]} from $BASE are there$(deny_note)"
  exit 0
fi
if ((CHECK)); then
  for d in "${MISSING[@]}"; do echo "missing: $d"; done
  echo "Pi-hole allowlist: ${#MISSING[@]} of ${#DOMS[@]} missing (--check, nothing changed)$(deny_note)"
  exit 0
fi

# the database's own trigger puts each new entry in the Default group, as the admin page does
for i in "${!MISSING[@]}"; do
  note="${MNOTES[$i]:-added by the repo}"
  sql "INSERT OR IGNORE INTO domainlist (type, domain, enabled, comment) VALUES (0, $(lit "${MISSING[$i]}"), 1, $(lit "$note (config/pihole/allowlist.txt)"))" \
    || die "couldn't add ${MISSING[$i]}"
  echo "▸ allowed ${MISSING[$i]}"
done

# FTL reads the domain lists again (seconds, nothing downloaded) and drops its cached answers
if ! out=$("${DOCKER[@]}" exec "$CTR" pihole reloadlists 2>&1); then
  printf '%s\n' "$out" | tail -n 10
  echo "Pi-hole allowlist: added ${MISSING[*]}, but Pi-hole couldn't reload its lists; they apply at its next restart. Now: docker exec $CTR pihole reloadlists"
  exit 1
fi
echo "Pi-hole allowlist: added ${MISSING[*]}$(deny_note)"
