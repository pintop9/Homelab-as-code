#!/usr/bin/env bash
# ==============================================================================
#  🧩 fix-plex-mergerfs.sh — make Plex / qBittorrent always see the mergerfs pools
# ==============================================================================
#  Symptom: a download lands in /storage/shows (or movies), the file is there on
#  the host, but Plex never shows it — not even after "Scan Library Files".
#
#  Cause: Docker bind mounts are a snapshot of what was mounted when the
#  container started. If Plex/qBittorrent start before the mergerfs pool is
#  mounted (boot race), or mergerfs is remounted while they run, they keep
#  looking at the empty folder underneath / a dead copy of the pool.
#  qBittorrent then even writes downloads to the SD card *under* the pool,
#  where the host can't see them.
#
#  What this script does (report only, unless --apply):
#    1. Checks every pool is a live mergerfs mount with allow_other.
#    2. Finds files hidden UNDER the pools (written while out of sync).
#    3. --apply: makes docker.service wait for the pools at boot, unless they are
#       automounts (an app that opens one too early then waits by itself)
#       (Wants+After, not Requires: a missing drive mustn't stop Docker), adds allow_other to the fstab entry if
#       missing (backup first), moves hidden files into the pool
#       (--recover), and recreates plex + qbittorrent so they use the new
#       rslave binds from docker-compose.yml.
#
#  Usage:
#    sudo bash fix-plex-mergerfs.sh                 # check only
#    sudo bash fix-plex-mergerfs.sh --apply         # fix boot order + recreate containers
#    sudo bash fix-plex-mergerfs.sh --apply --recover   # …and move hidden downloads into the pools
#
#  Env: POOLS="/storage/movies /storage/shows"   REPO=/path/to/homelab-as-code
#       PLEX_DIR=<dir with plex docker-compose.yml>  QBIT_DIR=<dir with qbittorrent's compose, default: the repo>
# ==============================================================================
set -uo pipefail

APPLY=false; RECOVER=false
for a in "$@"; do
  case "$a" in
    --apply) APPLY=true ;;
    --recover) RECOVER=true ;;
    -h|--help) sed -n '2,32p' "$0"; exit 0 ;;
    *) echo "unknown option: $a"; exit 2 ;;
  esac
done

POOLS=${POOLS:-"/storage/movies /storage/shows"}
POOL_FS=${POOL_FS:-mergerfs}   # filesystem type the pools must have
SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=${REPO:-$(cd "$SCRIPT_DIR/../.." && pwd)}
PLEX_DIR=${PLEX_DIR:-$REPO}
QBIT_DIR=${QBIT_DIR:-$REPO}   # qBittorrent is in the main docker-compose.yml
FSTAB=${FSTAB:-/etc/fstab}
DROPIN_DIR=${DROPIN_DIR:-/etc/systemd/system/docker.service.d}
PEEK=/run/fix-plex-mergerfs-peek

G='\033[0;32m'; Y='\033[1;33m'; R='\033[0;31m'; C='\033[0;36m'; B='\033[1m'; N='\033[0m'
ok()   { echo -e "${G}  ✔ $*${N}"; }
warn() { echo -e "${Y}  ⚠ $*${N}"; PROBLEMS=$((PROBLEMS+1)); }
bad()  { echo -e "${R}  ✘ $*${N}"; PROBLEMS=$((PROBLEMS+1)); }
info() { echo -e "${C}$*${N}"; }
PROBLEMS=0

[[ $EUID -eq 0 ]] || { echo "Run with sudo (needs to read mounts and the disk under the pools)."; exit 1; }

cleanup() { mountpoint -q "$PEEK" 2>/dev/null && umount "$PEEK"; rmdir "$PEEK" 2>/dev/null; true; }
trap cleanup EXIT

# ------------------------------------------------------------------------------
info "\n${B}1) Pools on the host${N}"
declare -A FSTYPE OPTS
for p in $POOLS; do
  line=$(findmnt -n -o FSTYPE,OPTIONS --mountpoint "$p" 2>/dev/null | tail -1)
  FSTYPE[$p]=$(awk '{print $1}' <<<"$line"); OPTS[$p]=$(awk '{print $2}' <<<"$line")
  if [[ -z "$line" ]]; then
    bad "$p is NOT mounted — anything saved there goes to the disk underneath"
  elif [[ "${FSTYPE[$p]}" != *"$POOL_FS"* ]]; then
    warn "$p is mounted as ${FSTYPE[$p]} (not mergerfs)"
  else
    if ! ls "$p" >/dev/null 2>&1; then
      bad "$p is a dead mergerfs mount (Transport endpoint is not connected) — remount it: sudo umount -l $p && sudo mount $p"
    elif [[ "${FSTYPE[$p]}" != fuse* || ",${OPTS[$p]}," == *",allow_other,"* ]]; then
      ok "$p — mergerfs, allow_other, $(ls -A "$p" | wc -l) item(s)"
    else
      bad "$p — mergerfs WITHOUT allow_other: Plex (uid 1000) can't read it"
    fi
  fi
done

# ------------------------------------------------------------------------------
info "\n${B}2) Files hidden under the pools${N} (saved while a container was out of sync)"
# Bind the filesystem that holds each pool's mountpoint, non-recursively: the
# bind shows that directory WITHOUT the pool mounted on top of it.
declare -A HIDDEN_DIR
mkdir -p "$PEEK"
for p in $POOLS; do
  parent_mnt=$(findmnt -n -o TARGET -T "$(dirname "$p")" | tail -1)
  [[ -n "$parent_mnt" ]] || continue
  mountpoint -q "$PEEK" && umount "$PEEK"
  mount --bind "$parent_mnt" "$PEEK" || { warn "couldn't look under $p"; continue; }
  rel=${p#"$parent_mnt"}; rel=${rel#/}
  under="$PEEK/$rel"
  n=$( [[ -d "$under" ]] && find "$under" -mindepth 1 -type f 2>/dev/null | wc -l || echo 0)
  if [[ "$n" -gt 0 ]]; then
    size=$(du -sh "$under" 2>/dev/null | cut -f1)
    bad "$n file(s), $size hidden under $p (on $parent_mnt, invisible on the host):"
    find "$under" -mindepth 1 -maxdepth 2 2>/dev/null | sed "s#^$PEEK/$rel#    $p (hidden)#" | head -15
    HIDDEN_DIR[$p]="$rel|$parent_mnt"
  else
    ok "nothing hidden under $p"
  fi
  umount "$PEEK"
done

# ------------------------------------------------------------------------------
info "\n${B}3) Boot order${N}"
DROPIN="$DROPIN_DIR/10-wait-for-storage-pools.conf"
# An automount never shows the empty folder underneath: Docker needn't wait (scripts/install-fast-boot.sh)
AUTO=true
for p in $POOLS; do
  systemctl is-active --quiet "$(systemd-escape --path --suffix=automount "$p")" 2>/dev/null || AUTO=false
done
if [[ -f "$DROPIN" ]] && grep -q "RequiresMountsFor" "$DROPIN"; then
  warn "docker.service REQUIRES the pools: a missing drive stops Docker (Pi-hole, VPN, everything). Run --apply to make it wait without requiring them"
elif [[ -f "$DROPIN" ]] && grep -q "^After=.*\.mount" "$DROPIN"; then
  ok "docker.service waits for the pools, and starts without them if one is missing ($DROPIN)"
elif $AUTO; then
  ok "the pools are automounts: docker.service needn't wait, an app that opens one too early does"
else
  warn "docker.service may start before the pools are mounted"
fi

# ------------------------------------------------------------------------------
info "\n${B}4) Container binds${N}"
for c in plex qbittorrent; do
  if ! command -v docker >/dev/null || ! docker inspect "$c" >/dev/null 2>&1; then
    echo "  ➖ $c: not found"; continue
  fi
  docker inspect -f '{{range .Mounts}}{{.Source}} → {{.Destination}} ({{if .Propagation}}{{.Propagation}}{{else}}rprivate{{end}}){{"\n"}}{{end}}' "$c" \
    | grep -E "^/storage" | while read -r l; do
        if [[ "$l" == *rslave* || "$l" == *rshared* ]]; then echo -e "  ${G}✔ $c: $l${N}"; else echo -e "  ${Y}⚠ $c: $l${N}"; fi
      done
  for p in $POOLS; do
    dest=$(docker inspect -f "{{range .Mounts}}{{if eq .Source \"$p\"}}{{.Destination}}{{end}}{{end}}" "$c")
    if [[ -z "$dest" ]]; then
      parent=$(docker inspect -f "{{range .Mounts}}{{if eq .Source \"$(dirname "$p")\"}}{{.Destination}}{{end}}{{end}}" "$c")
      [[ -n "$parent" ]] && dest="$parent/$(basename "$p")"
    fi
    [[ -n "$dest" ]] || continue
    hd=$(stat -c %d "$p" 2>/dev/null); cd_=$(docker exec "$c" stat -c %d "$dest" 2>/dev/null)
    if [[ -n "$hd" && "$hd" == "$cd_" ]]; then ok "$c sees the live pool at $dest"
    else bad "$c sees a DIFFERENT filesystem at $dest than the host's $p (restart/recreate it)"; fi
  done
done

# ------------------------------------------------------------------------------
if ! $APPLY; then
  echo
  if [[ $PROBLEMS -eq 0 ]]; then echo -e "${G}${B}All good.${N}"
  else echo -e "${Y}${B}$PROBLEMS problem(s).${N} Fix with:  sudo bash $0 --apply$([[ ${#HIDDEN_DIR[@]} -gt 0 ]] && echo ' --recover')"; fi
  exit 0
fi

info "\n${B}Applying fixes${N}"

# a) allow_other in fstab
for p in $POOLS; do
  [[ "${FSTYPE[$p]:-}" == *"$POOL_FS"* && "${FSTYPE[$p]}" == fuse* && ",${OPTS[$p]}," != *",allow_other,"* ]] || continue
  if awk -v m="$p" '$2==m && $3 ~ /mergerfs/ {f=1} END{exit !f}' "$FSTAB"; then
    cp "$FSTAB" "$FSTAB.bak.$(date +%Y%m%d_%H%M%S)"
    awk -v m="$p" 'BEGIN{OFS="\t"} $2==m && $3 ~ /mergerfs/ && $4 !~ /(^|,)allow_other(,|$)/ {$4=$4",allow_other"} {print}' \
      "$FSTAB" > "$FSTAB.new" && mv "$FSTAB.new" "$FSTAB"
    ok "added allow_other to $p in $FSTAB (backup saved) — remounting"
    umount -l "$p" && mount "$p" && ok "$p remounted" || warn "remount $p by hand or reboot"
  else
    warn "$p isn't in $FSTAB — add allow_other to wherever it's mounted (systemd unit?)"
  fi
done

# b) docker waits for the pools
mkdir -p "$DROPIN_DIR"
POOL_UNITS=""
for p in $POOLS; do POOL_UNITS+=" $(systemd-escape --path --suffix=mount "$p")"; done
AFTER="After=$POOL_UNITS remote-fs.target local-fs.target"
if $AUTO; then AFTER="# no After=: the pools are automounts, so an app that opens one too early waits for it"; fi
cat > "$DROPIN" <<EOF
# Added by fix-plex-mergerfs.sh — start Docker (and so Plex/qBittorrent) after the
# mergerfs pools are mounted, but don't NEED them: a missing drive must not stop
# Pi-hole, the VPN and the rest (Plex's rslave binds pick a late pool up anyway).
[Unit]
Wants=$POOL_UNITS
$AFTER
EOF
if $AUTO; then DONE="docker.service starts mounting the pools and doesn't wait for them: $POOLS"
else DONE="docker.service now waits for (but doesn't require): $POOLS"; fi
systemctl daemon-reload && ok "$DONE"

# c) recover hidden downloads into the pool
if $RECOVER; then
  for p in "${!HIDDEN_DIR[@]}"; do
    IFS='|' read -r rel parent_mnt <<<"${HIDDEN_DIR[$p]}"
    if ! findmnt -n --mountpoint "$p" | grep -q "$POOL_FS"; then warn "$p isn't a live pool — not moving files"; continue; fi
    mount --bind "$parent_mnt" "$PEEK" || continue
    src="$PEEK/$rel"
    info "  moving $(find "$src" -mindepth 1 -type f | wc -l) hidden file(s) into $p …"
    if command -v rsync >/dev/null; then
      rsync -a --remove-source-files --ignore-existing "$src/" "$p/" && find "$src" -mindepth 1 -type d -empty -delete
    else
      cp -an "$src/." "$p/" && find "$src" -mindepth 1 -type f -exec sh -c 'for f; do t="$0/${f#$1/}"; [ -e "$t" ] && rm -f "$f"; done' "$p" "$src" {} +
      find "$src" -mindepth 1 -type d -empty -delete
    fi
    left=$(find "$src" -mindepth 1 -type f | wc -l)
    [[ "$left" -eq 0 ]] && ok "hidden files moved into $p" || warn "$left file(s) left under $p (same name already in the pool)"
    umount "$PEEK"
  done
  echo "  ℹ qBittorrent may show moved torrents as 'missing files' → select them → Force recheck."
fi

# d) recreate containers with the new binds
if command -v docker >/dev/null; then
  for pair in "plex|$PLEX_DIR" "qbittorrent|$QBIT_DIR"; do
    c=${pair%%|*}; d=${pair#*|}
    if [[ -f "$d/docker-compose.yml" ]] && grep -q "container_name: $c" "$d/docker-compose.yml"; then
      (cd "$d" && docker compose up -d --force-recreate "$c") && ok "$c recreated (rslave binds active)" \
        || warn "couldn't recreate $c — run: cd $d && docker compose up -d --force-recreate $c"
    fi
  done
fi
echo -e "\n${G}${B}Done.${N} In Plex: Settings → Libraries → Scan Library Files (or /plexcheck → 🔄 Scan in the bot)."
