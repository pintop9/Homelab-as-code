#!/usr/bin/env bash
# ==============================================================================
#  drive-onboard.sh — find every data drive plugged into this machine and check
#  it is set up the way the stack expects (fstab, /mnt/*, the /storage pools)
#
#    bash scripts/drive-onboard.sh                 check only, changes nothing, no sudo needed
#    sudo bash scripts/drive-onboard.sh --setup    the same check, then offers, drive by drive, to add
#                                                  new drives to /etc/fstab and mount them. Asks before
#                                                  every change and backs up /etc/fstab first.
#    sudo bash scripts/drive-onboard.sh --install-udev   Telegram message when a drive is plugged in
#    sudo bash scripts/drive-onboard.sh --remove-udev    stop those messages
#    bash scripts/drive-onboard.sh --notify sdb1   (run by the udev rule, as the repo's owner) one Telegram line about sdb1
#
#  Never formats, partitions, wipes, repairs or unmounts a drive, and never deletes
#  anything. The only file it writes is /etc/fstab (in --setup, after you say yes,
#  backup first) and, with --install-udev, one udev rule.
#
#  Finds the OS drive (the disk holding /, /boot or /boot/firmware) and skips it.
#  If there is no other drive, it prints what to check, step by step.
#
#  Exit code: 0 all fine · 1 something needs a look · 2 no drive besides the OS drive
#
#  Tests / dry use: LSBLK_FILE, FINDMNT_FILE (saved command output), FSTAB, COMPOSE_FILE,
#  NO_DIAG=1 (skip dmesg/lsusb/vcgencmd). Sourcing the file only loads the functions.
# ==============================================================================
set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
FSTAB=${FSTAB:-/etc/fstab}
COMPOSE_FILE=${COMPOSE_FILE:-$REPO/docker-compose.yml}
BOT_ENV=${BOT_ENV:-$REPO/scripts/gsbot/.env}
UDEV_RULE=${UDEV_RULE:-/etc/udev/rules.d/99-drive-onboard.rules}
SMALL_PART=$((1024 * 1024 * 1024))   # partitions under 1 GiB with no data role (EFI, MSR, recovery) are skipped
STAMP=$(date +%Y%m%d_%H%M%S)

if [[ -t 1 ]]; then G=$'\033[0;32m' Y=$'\033[1;33m' R=$'\033[0;31m' C=$'\033[1;36m' B=$'\033[1m' N=$'\033[0m'
else G="" Y="" R="" C="" B="" N=""; fi
ok()   { echo "${G}✔${N} $*"; }
warn() { echo "${Y}⚠${N} $*"; }
bad()  { echo "${R}✘${N} $*"; }
say()  { echo "${C}▸${N} ${B}$*${N}"; }

ask_yes() {   # ask_yes "question" — default no; no terminal means no
  [[ -t 0 ]] || return 1
  local a; read -r -p "$1 [y/N] " a
  [[ "$a" =~ ^[Yy] ]]
}

human() {   # bytes → 1.8T
  if command -v numfmt >/dev/null; then numfmt --to=iec --format='%.1f' "$1" 2>/dev/null | sed 's/\.0\([A-Z]\)/\1/'
  else echo "$(( $1 / 1000000000 ))G"; fi
}

# ------------------------------------------------------------------ reading the machine
# Devices from lsblk -P (one KEY="value" pair per field; lsblk escapes odd characters as \xNN)
D_NAME=() D_PK=() D_TYPE=() D_SIZE=() D_FS=() D_LABEL=() D_UUID=() D_PARTUUID=() D_MNT=() D_MODEL=() D_TRAN=() D_RO=()
LSBLK_COLS=NAME,PKNAME,TYPE,SIZE,FSTYPE,LABEL,UUID,PARTUUID,MOUNTPOINT,MODEL,TRAN,RO

decode() {   # lsblk/findmnt write odd characters as \xNN: turn them back, interpret nothing else
  local s=$1 out="" re='^([^\\]*)\\x([0-9a-fA-F]{2})(.*)$'
  while [[ $s =~ $re ]]; do out+=${BASH_REMATCH[1]}$(printf "\\x${BASH_REMATCH[2]}"); s=${BASH_REMATCH[3]}; done
  printf '%s' "$out$s"
}

load_devices() {
  D_NAME=() D_PK=() D_TYPE=() D_SIZE=() D_FS=() D_LABEL=() D_UUID=() D_PARTUUID=() D_MNT=() D_MODEL=() D_TRAN=() D_RO=()
  local line rest re='^([A-Z:_-]+)="([^"]*)"[[:space:]]*(.*)$'
  local -A kv
  while IFS= read -r line; do
    kv=(); rest=$line
    while [[ $rest =~ $re ]]; do kv[${BASH_REMATCH[1]}]=${BASH_REMATCH[2]}; rest=${BASH_REMATCH[3]}; done
    [[ -n ${kv[NAME]:-} ]] || continue
    D_NAME+=("${kv[NAME]}"); D_PK+=("${kv[PKNAME]:-}"); D_TYPE+=("${kv[TYPE]:-}")
    D_SIZE+=("${kv[SIZE]:-0}"); D_FS+=("${kv[FSTYPE]:-}"); D_LABEL+=("$(decode "${kv[LABEL]:-}")")
    D_UUID+=("${kv[UUID]:-}"); D_PARTUUID+=("${kv[PARTUUID]:-}"); D_MNT+=("$(decode "${kv[MOUNTPOINT]:-}")")
    D_MODEL+=("$(decode "${kv[MODEL]:-}")"); D_TRAN+=("${kv[TRAN]:-}"); D_RO+=("${kv[RO]:-0}")
  done < <(if [[ -n ${LSBLK_FILE:-} ]]; then cat "$LSBLK_FILE"; else lsblk -P -b -o "$LSBLK_COLS" 2>/dev/null; fi)
}

# Live mounts (findmnt -r escapes spaces as \x20)
M_TARGET=() M_SOURCE=() M_FS=() M_OPTS=()
load_mounts() {
  M_TARGET=() M_SOURCE=() M_FS=() M_OPTS=()
  local t s f o
  while read -r t s f o; do
    M_TARGET+=("$(decode "$t")"); M_SOURCE+=("$(decode "$s")"); M_FS+=("$f"); M_OPTS+=("$o")
  done < <(if [[ -n ${FINDMNT_FILE:-} ]]; then cat "$FINDMNT_FILE"; else findmnt -rn -o TARGET,SOURCE,FSTYPE,OPTIONS 2>/dev/null; fi)
}

fstab_unescape() {   # fstab writes odd characters as octal: \040 space, \011 tab, \012 newline, \134 backslash
  local s=$1 out="" ch re='^([^\\]*)\\([0-3][0-7][0-7])(.*)$'
  while [[ $s =~ $re ]]; do printf -v ch "\\${BASH_REMATCH[2]}"; out+=${BASH_REMATCH[1]}$ch; s=${BASH_REMATCH[3]}; done
  printf '%s' "$out$s"
}

# /etc/fstab. F_DEV: a /dev/... spec (by-id, by-path, a symlink) resolved to the device it points at now
F_SPEC=() F_TARGET=() F_FS=() F_OPTS=()
declare -gA F_DEV=()
load_fstab() {
  F_SPEC=() F_TARGET=() F_FS=() F_OPTS=() F_DEV=()
  [[ -r $FSTAB ]] || return 0
  local spec target fs opts _
  while read -r spec target fs opts _ || [[ -n ${spec:-} ]]; do   # || …: a last line without a newline
    [[ -z $spec || $spec == \#* || -z ${target:-} ]] && continue
    spec=$(fstab_unescape "$spec")
    F_SPEC+=("$spec"); F_TARGET+=("$(fstab_unescape "$target")"); F_FS+=("${fs:-}"); F_OPTS+=("${opts:-defaults}")
    [[ $spec == /dev/* && -z ${F_DEV[$spec]+x} ]] && F_DEV[$spec]=$(readlink -f -- "$spec" 2>/dev/null || echo "$spec")
  done < "$FSTAB"
}

# How a mount point is doing right now: mounted <fs> <opts> | automount | none
mount_state() {
  local i auto=false
  for i in "${!M_TARGET[@]}"; do
    [[ ${M_TARGET[$i]} == "$1" ]] || continue
    if [[ ${M_FS[$i]} == autofs ]]; then auto=true; else echo "mounted ${M_FS[$i]} ${M_OPTS[$i]}"; return; fi
  done
  $auto && echo automount || echo none
}

mount_source() {   # what is mounted at a folder (not the automount placeholder)
  local i
  for i in "${!M_TARGET[@]}"; do
    [[ ${M_TARGET[$i]} == "$1" && ${M_FS[$i]} != autofs ]] && { echo "${M_SOURCE[$i]}"; return; }
  done
}

disk_of() { if [[ ${D_TYPE[$1]} == disk ]]; then echo "${D_NAME[$1]}"; else echo "${D_PK[$1]}"; fi; }

skip_name() { [[ $1 =~ ^(zram|ram|loop|mtdblock|sr|fd|nbd) || $1 =~ ^mmcblk[0-9]+(boot[0-9]|rpmb)$ ]]; }

# Disks that hold /, /boot or /boot/firmware. Partitions of these are the OS drive.
OS_DISKS=" "
find_os_disks() {
  OS_DISKS=" "
  local i
  for i in "${!D_NAME[@]}"; do
    case ${D_MNT[$i]} in /|/boot|/boot/firmware) is_os_disk "$(disk_of "$i")" || OS_DISKS+="$(disk_of "$i") " ;; esac
  done
}
is_os_disk() { [[ $OS_DISKS == *" $1 "* ]]; }

# Does fstab spec $1 (UUID=, PARTUUID=, LABEL=, /dev/disk/by-*/, /dev/sdX1) name device $2?
spec_matches() {
  local spec=$1 i=$2 v
  case $spec in /dev/disk/by-*) v=${spec##*/} ;; *) v=${spec#*=} ;; esac
  v=${v//\"/}; v=$(decode "$v")                  # udev's by-label names write a space as \x20
  case $spec in
    UUID=*|/dev/disk/by-uuid/*)         [[ -n ${D_UUID[$i]} && ${D_UUID[$i],,} == "${v,,}" ]] ;;
    PARTUUID=*|/dev/disk/by-partuuid/*) [[ -n ${D_PARTUUID[$i]} && ${D_PARTUUID[$i],,} == "${v,,}" ]] ;;
    LABEL=*|/dev/disk/by-label/*)       [[ -n ${D_LABEL[$i]} && ${D_LABEL[$i]} == "$v" ]] ;;
    /dev/*)                             [[ $spec == "/dev/${D_NAME[$i]}" || ${F_DEV[$spec]:-} == "/dev/${D_NAME[$i]}" ]] ;;
    *) return 1 ;;
  esac
}
fstab_for_dev() {   # index of the fstab line for device $1, or nothing
  local j
  for j in "${!F_SPEC[@]}"; do spec_matches "${F_SPEC[$j]}" "$1" && { echo "$j"; return; }; done
}
# fstab spec that points at one drive (not a pool, swap, tmpfs, bind or network share)
is_drive_spec() { [[ $1 =~ ^(UUID|PARTUUID|LABEL)= || $1 == /dev/* ]]; }
spec_found() {   # is the drive behind this fstab spec plugged in?
  local i
  for i in "${!D_NAME[@]}"; do spec_matches "$1" "$i" && return 0; done
  return 1
}

# Folders the stack uses on drives: /mnt/<name> from docker-compose.yml, and the mergerfs pools' branches
COMPOSE_MNTS=()
load_compose_paths() {
  COMPOSE_MNTS=()
  [[ -r $COMPOSE_FILE ]] || return 0
  mapfile -t COMPOSE_MNTS < <(grep -oE '^[[:space:]]*-[[:space:]]*"?/mnt/[^/:"[:space:]]+' "$COMPOSE_FILE" \
    | grep -oE '/mnt/[^/:"[:space:]]+' | sort -u)
}
pool_branches() {   # fstab source of a mergerfs pool → one branch path per line (globs expanded)
  local b p
  IFS=: read -ra parts <<<"$1"
  for b in "${parts[@]}"; do
    b=${b%%=*}                                       # /mnt/disk1=RW → /mnt/disk1
    if [[ $b == *[*?[]* ]]; then for p in $b; do [[ -e $p ]] && echo "$p"; done; else echo "$b"; fi
  done
}
POOL_OF=()   # "target|pool" lines: which pool uses which branch
load_pools() {
  POOL_OF=()
  local j br
  for j in "${!F_SPEC[@]}"; do
    [[ ${F_FS[$j]} == *mergerfs* ]] || continue
    while IFS= read -r br; do [[ -n $br ]] && POOL_OF+=("$br|${F_TARGET[$j]}"); done < <(pool_branches "${F_SPEC[$j]}")
  done
}
branch_state() {   # a pool branch: ok | missing <mnt> | notmounted <mnt> | none
  local br=$1 j t best="" bj="" st x
  for j in "${!F_SPEC[@]}"; do
    is_drive_spec "${F_SPEC[$j]}" || continue
    t=${F_TARGET[$j]}; [[ $t == / ]] && continue
    [[ $br == "$t" || $br == "$t"/* ]] && (( ${#t} > ${#best} )) && { best=$t; bj=$j; }
  done
  if [[ -n $best ]]; then
    spec_found "${F_SPEC[$bj]}" || { echo "missing $best"; return; }
    st=$(mount_state "$best"); [[ $st == none ]] && { echo "notmounted $best"; return; }
    echo ok; return
  fi
  for x in "${M_TARGET[@]}"; do
    [[ $x != / && ( $br == "$x" || $br == "$x"/* ) && $(mount_state "$x") == mounted* ]] && { echo ok; return; }
  done
  echo none
}
used_by() {   # what the stack keeps on this mount point
  local t=$1 out="" x
  for x in "${POOL_OF[@]}"; do [[ ${x%%|*} == "$t" || ${x%%|*} == "$t"/* ]] && out+="${out:+, }pool ${x#*|}"; done
  for x in "${COMPOSE_MNTS[@]}"; do [[ $x == "$t" ]] && out+="${out:+, }docker-compose.yml"; done
  echo "$out"
}

# ------------------------------------------------------------------ the check
# Results for --setup and --notify
NEW_IDX=() UNMOUNTED_IDX=() ELSEWHERE_IDX=()
DATA_COUNT=0 PROBLEMS=0

describe() {   # one-line description of device i
  local i=$1 d
  d="/dev/${D_NAME[$i]}"
  [[ -n ${D_LABEL[$i]} ]] && d+="  \"${D_LABEL[$i]}\""
  d+="  $(human "${D_SIZE[$i]}")"
  d+="  ${D_FS[$i]:-no filesystem}"
  echo "$d"
}

# State of device i, as one word + detail: ok|automount|notmounted|elsewhere|unsaved|new|nofs|small|readonly
dev_state() {
  local i=$1 j t st
  j=$(fstab_for_dev "$i")
  if [[ -z ${D_FS[$i]} && -z ${D_MNT[$i]} ]]; then echo "nofs"; return; fi
  if [[ -n $j ]]; then
    t=${F_TARGET[$j]}
    st=$(mount_state "$t")
    case $st in
      mounted*) local src; src=$(mount_source "$t")
                if [[ ${D_MNT[$i]} != "$t" && $src != "/dev/${D_NAME[$i]}" ]]; then echo "wrongdrive $t $src"
                elif [[ " ${st#mounted * }" =~ (^|[ ,])ro(,|$) ]]; then echo "readonly $t"; else echo "ok $t"; fi ;;
      automount) if [[ -n ${D_MNT[$i]} && ${D_MNT[$i]} != "$t" ]]; then echo "elsewhere $t ${D_MNT[$i]}"; else echo "automount $t"; fi ;;
      *) if [[ -n ${D_MNT[$i]} ]]; then echo "elsewhere $t ${D_MNT[$i]}"; else echo "notmounted $t"; fi ;;
    esac
    return
  fi
  if [[ -n ${D_MNT[$i]} ]]; then echo "unsaved ${D_MNT[$i]}"; return; fi
  (( D_SIZE[$i] < SMALL_PART )) && [[ ${D_TYPE[$i]} == part ]] && { echo "small"; return; }
  echo "new"
}

check() {
  NEW_IDX=() UNMOUNTED_IDX=() ELSEWHERE_IDX=() DATA_COUNT=0 PROBLEMS=0
  local i j d disk st word rest t u parts

  say "Drives on $(hostname 2>/dev/null || echo this machine)"
  [[ $OS_DISKS != " " ]] && echo "  OS drive (skipped): ${OS_DISKS# }"

  for i in "${!D_NAME[@]}"; do
    [[ ${D_TYPE[$i]} == disk ]] || continue
    disk=${D_NAME[$i]}
    skip_name "$disk" && continue
    is_os_disk "$disk" && continue
    (( D_SIZE[$i] > 0 )) || continue                 # empty card reader slot
    DATA_COUNT=$((DATA_COUNT + 1))
    echo
    echo "${B}/dev/$disk${N}  $(human "${D_SIZE[$i]}")  ${D_MODEL[$i]:-unknown model}${D_TRAN[$i]:+  (${D_TRAN[$i]})}"
    parts=0
    for j in "${!D_NAME[@]}"; do [[ ${D_TYPE[$j]} == part && ${D_PK[$j]} == "$disk" ]] && parts=$((parts + 1)); done
    # a disk with no partitions is checked as itself (whole-disk filesystem, or blank)
    for j in "${!D_NAME[@]}"; do
      if (( parts == 0 )); then [[ $j == "$i" ]] || continue
      else [[ ${D_TYPE[$j]} == part && ${D_PK[$j]} == "$disk" ]] || continue; fi
      st=$(dev_state "$j"); word=${st%% *}; rest=${st#"$word"}; rest=${rest# }
      d="  $(describe "$j")"
      case $word in
        ok)         t=$rest; u=$(used_by "$t")
                    ok "${d#  } → mounted at $t${u:+ (used by: $u)}" ;;
        automount)  t=$rest; u=$(used_by "$t")
                    ok "${d#  } → set up at $t, mounts on first use${u:+ (used by: $u)}" ;;
        readonly)   t=$rest; PROBLEMS=$((PROBLEMS + 1))
                    warn "${d#  } → mounted at $t but READ-ONLY. Usually an NTFS drive that wasn't safely removed:"
                    echo "      plug it into Windows, run chkdsk on it, eject it safely, then plug it back into the Pi." ;;
        wrongdrive) PROBLEMS=$((PROBLEMS + 1))
                    warn "${d#  } → /etc/fstab wants it at ${rest%% *}, but ${rest#* } is mounted there instead."
                    echo "      Containers would use the wrong disk. Check: findmnt ${rest%% *} ; lsblk -f" ;;
        notmounted) t=$rest; PROBLEMS=$((PROBLEMS + 1)); UNMOUNTED_IDX+=("$j")
                    warn "${d#  } → in /etc/fstab for $t but NOT MOUNTED. Fix: sudo mount $t (or --setup, or /diag → 🔌 Mount)" ;;
        elsewhere)  PROBLEMS=$((PROBLEMS + 1)); ELSEWHERE_IDX+=("$j")
                    warn "${d#  } → /etc/fstab wants it at ${rest%% *}, but it is mounted at ${rest#* }."
                    echo "      Fix: sudo umount '${rest#* }' && sudo mount ${rest%% *}" ;;
        unsaved)    PROBLEMS=$((PROBLEMS + 1)); NEW_IDX+=("$j")
                    warn "${d#  } → mounted at $rest, but not in /etc/fstab, so it won't come back after a reboot. --setup can add it." ;;
        new)        PROBLEMS=$((PROBLEMS + 1)); NEW_IDX+=("$j")
                    warn "${d#  } → NEW: not set up yet. Run: sudo bash $REPO/scripts/drive-onboard.sh --setup" ;;
        small)      echo "  · ${d#  } (small system partition, skipped)" ;;
        nofs)       if (( parts > 0 && D_SIZE[$j] < SMALL_PART )); then echo "  · ${d#  } (small system partition, skipped)"
                    else PROBLEMS=$((PROBLEMS + 1))
                      warn "${d#  } → the Pi can't read a filesystem on it (blank, encrypted or damaged)."
                      echo "      This script never formats. If it should hold files, check it on another computer first."
                      echo "      Only if it's a new, empty drive: format it there (NTFS or exFAT), or on the Pi with"
                      echo "      sudo mkfs.ext4 -L <name> /dev/${D_NAME[$j]}   ← this ERASES the drive. Then run this script again."
                    fi ;;
      esac
      case $word in ok|automount|notmounted|readonly|elsewhere|wrongdrive)
        t=$(fstab_for_dev "$j")
        if [[ -n $t && ! ${F_OPTS[$t]} =~ (^|,)nofail(,|$) ]]; then
          PROBLEMS=$((PROBLEMS + 1))
          warn "  its /etc/fstab line has no nofail: if it's unplugged, the Pi can hang at boot."
          echo "      Fix: sudo bash $REPO/scripts/gsbot/install-service.sh --fix-fstab"
        fi ;;
      esac
    done
  done

  # Drives /etc/fstab expects that are not plugged in
  local missing=()
  for j in "${!F_SPEC[@]}"; do
    is_drive_spec "${F_SPEC[$j]}" || continue
    case ${F_TARGET[$j]} in /|/boot|/boot/*|none|swap) continue ;; esac
    [[ ${F_FS[$j]} == swap ]] && continue
    spec_found "${F_SPEC[$j]}" && continue
    missing+=("${F_TARGET[$j]}  (${F_SPEC[$j]}, ${F_FS[$j]})")
  done
  if ((${#missing[@]})); then
    echo; PROBLEMS=$((PROBLEMS + 1))
    warn "In /etc/fstab but not plugged in (or not seen by the Pi):"
    printf '      %s\n' "${missing[@]}"
    echo "      If you unplugged one on purpose, nothing to do (every line should have nofail). Otherwise see the steps below."
  fi

  # The mergerfs pools and the folders docker-compose.yml expects
  local x pool br st2 shown=false
  for j in "${!F_SPEC[@]}"; do
    [[ ${F_FS[$j]} == *mergerfs* ]] || continue
    $shown || { echo; say "Storage pools"; shown=true; }
    pool=${F_TARGET[$j]}; st2=$(mount_state "$pool")
    if [[ ! ${F_OPTS[$j]} =~ (^|,)nofail(,|$) ]]; then
      PROBLEMS=$((PROBLEMS + 1))
      warn "$pool: its /etc/fstab line has no nofail, so a pool that fails to mount can hold up boot."
      echo "      Fix: sudo bash $REPO/scripts/gsbot/install-service.sh --fix-fstab"
    fi
    if [[ $st2 == "mounted fuse.mergerfs"* || $st2 == "mounted mergerfs"* ]]; then ok "$pool is mounted"
    else bad "$pool is NOT mounted. Fix: sudo mount $pool (then /plexcheck in Telegram)"; PROBLEMS=$((PROBLEMS + 1)); fi
    while IFS= read -r br; do
      [[ -n $br ]] || continue
      st2=$(branch_state "$br")
      case $st2 in
        ok) echo "      branch $br: ok" ;;
        missing*) warn "  branch $br: its drive (${st2#* }) isn't plugged in"; PROBLEMS=$((PROBLEMS + 1)) ;;
        notmounted*) warn "  branch $br: its drive is plugged in but ${st2#* } isn't mounted (sudo mount ${st2#* })"; PROBLEMS=$((PROBLEMS + 1)) ;;
        *) warn "  branch $br: no drive mounted there, so it is on the OS drive"; PROBLEMS=$((PROBLEMS + 1)) ;;
      esac
    done < <(pool_branches "${F_SPEC[$j]}")
  done
  if ((${#COMPOSE_MNTS[@]})); then
    echo; say "Folders docker-compose.yml keeps on drives"
    for x in "${COMPOSE_MNTS[@]}"; do
      st2=$(mount_state "$x")
      case $st2 in
        mounted*|automount) ok "$x" ;;
        *) if printf '%s\n' "${F_TARGET[@]}" | grep -qxF "$x"; then
             warn "$x: its drive isn't mounted (see above). Containers that use it would write to the OS drive."
             PROBLEMS=$((PROBLEMS + 1))
           else   # not counted: a machine without those containers' roles never needs it, and --setup can't fix it
             echo "  · $x: no drive is set up there. Only matters if this machine runs the containers that use it."
           fi ;;
      esac
    done
  fi

  echo
  if (( DATA_COUNT == 0 )); then
    no_drive_help
    return 2
  fi
  if (( PROBLEMS == 0 )); then ok "All $DATA_COUNT drive(s) look right."; return 0; fi
  warn "$PROBLEMS thing(s) to look at (above)."
  ((${#missing[@]})) && missing_help
  return 1
}

diag() {   # what the Pi itself says about power and USB (read-only)
  [[ -n ${NO_DIAG:-} ]] && return 0
  local t
  if command -v vcgencmd >/dev/null; then
    t=$(vcgencmd get_throttled 2>/dev/null | cut -d= -f2)
    if [[ -n $t ]]; then
      if (( t & 0x1 )); then bad "Power: under-voltage RIGHT NOW ($t). The power supply is too weak for the Pi and its drives."
      elif (( t & 0x10000 )); then warn "Power: there was under-voltage since boot ($t). A weak power supply can drop USB drives."
      else ok "Power: no under-voltage since boot."; fi
    fi
  fi
  if command -v lsusb >/dev/null; then
    t=$(lsusb 2>/dev/null | grep -viE 'root hub|hub$' || true)
    if [[ -n $t ]]; then echo "  USB devices the Pi sees:"; sed 's/^/      /' <<<"$t"
    else warn "lsusb sees no USB device except the Pi's own hubs: the drive isn't reaching the Pi at all (power, cable or port)."; fi
  fi
  t=$(dmesg 2>/dev/null | grep -iE 'usb [0-9-]+|uas|sd[a-z]|under-?voltage|i/o error' | tail -n 12 || true)
  if [[ -n $t ]]; then echo "  Last USB/disk messages from the kernel (dmesg):"; sed 's/^/      /' <<<"$t"
  else echo "  (Kernel messages need sudo: sudo dmesg | tail -n 30)"; fi
}

no_drive_help() {
  bad "${B}No drive found besides the OS drive.${N}"
  echo
  echo "What the Pi itself reports:"
  diag
  cat <<EOF

Try these in order. Run this script again after each step:  bash $REPO/scripts/drive-onboard.sh

  1. Power. A hard drive needs more power than a Pi USB port gives. Use a drive with its own power
     adapter, or a POWERED USB hub, and check the drive's light is on (a spinning drive hums).
     Use the official Pi power supply (Pi 5: 5V 5A, Pi 4: 5V 3A).
  2. Cable and port. Unplug the drive, wait 10 seconds, plug it back in. Try another port (the blue
     USB 3 ports), and another cable. Skip unpowered hubs and long extension cables.
  3. Watch what happens when you plug it in:  sudo dmesg -w   (stop with Ctrl+C)
       - nothing at all             → the Pi doesn't see it: power, cable or the drive's enclosure
       - "under-voltage"            → power supply too weak (step 1)
       - "reset ... USB device" or "uas" errors, over and over
                                    → the enclosure's fast mode (UAS) doesn't work with the Pi. Note its
                                      ID from lsusb (e.g. 152d:0578) and add usb-storage.quirks=152d:0578:u
                                      at the start of the line in /boot/firmware/cmdline.txt, then reboot.
       - "I/O error"                → the drive or cable is failing: copy your files off it soon
  4. lsusb   lists the enclosure even when the disk inside fails. Listed there but not in lsblk
     means the enclosure is fine and the disk isn't answering.
  5. Plug the drive into another computer. If it doesn't show there either, the drive or its
     enclosure is the problem, not the Pi.
  6. Once lsblk shows it, run:  sudo bash $REPO/scripts/drive-onboard.sh --setup
EOF
}

missing_help() {
  cat <<EOF

For a drive that's in /etc/fstab but not seen: check its power, cable and port (the same
steps as for "no drive found": powered hub, another port, sudo dmesg -w while plugging in).
Once it's back it mounts by itself (automount), or run: sudo mount -a
If Plex then shows empty folders: /plexcheck in Telegram re-binds the pools.
EOF
}

# ------------------------------------------------------------------ --setup (writes, after a yes)
fstab_opts() {   # fstab type and options for a filesystem, in the style of pi-recovery-setup.sh
  local fs=$1 own
  own="uid=${OWNER_UID:-1000},gid=${OWNER_GID:-1000},umask=0022"
  case $fs in
    ntfs|ntfs3)
      if grep -qw ntfs3 /proc/filesystems 2>/dev/null || modinfo ntfs3 >/dev/null 2>&1; then
        echo "ntfs3 defaults,noatime,nofail,$own,x-systemd.automount"
      elif command -v ntfs-3g >/dev/null; then echo "ntfs-3g defaults,noatime,nofail,$own,x-systemd.automount"
      else return 1; fi ;;
    exfat|vfat) echo "$fs defaults,noatime,nofail,$own,x-systemd.automount" ;;
    ext4|ext3|ext2|xfs|btrfs|f2fs) echo "$fs defaults,noatime,nofail,x-systemd.automount" ;;
    *) return 1 ;;
  esac
}

PICKED=()   # mount points chosen earlier in this --setup run
default_mountpoint() {   # the folder under /mnt it's mounted at now (unsaved), else /mnt/<label>, made safe and unique
  local i=$1 n
  if [[ ${D_MNT[$i]} == /mnt/* ]] && valid_mountpoint "${D_MNT[$i]}" "${D_MNT[$i]}" >/dev/null; then echo "${D_MNT[$i]}"; return; fi
  n=$(printf '%s' "${D_LABEL[$i]}" | tr -c 'A-Za-z0-9_.-' '_' | sed 's/^[_.-]*//; s/_*$//')
  [[ -n $n ]] || n="drive-${D_UUID[$i]:0:8}"
  [[ -n ${n#drive-} ]] || n="drive-${D_NAME[$i]}"
  local p="/mnt/$n" k=2
  while ! valid_mountpoint "$p" >/dev/null && ((k < 100)); do p="/mnt/$n-$k"; k=$((k + 1)); done   # never a folder --setup would refuse
  echo "$p"
}

fstab_errors() {   # how many errors findmnt --verify finds in an fstab file
  local out
  command -v findmnt >/dev/null || { echo 0; return; }
  out=$(findmnt --verify --tab-file "$1" 2>&1 | grep -oE '[0-9]+ (parse )?errors?' | grep -oE '^[0-9]+' | paste -sd+ -)
  echo $(( ${out:-0} ))
}

valid_mountpoint() {   # valid_mountpoint <folder> [<the drive's own mount now>]: prints why not, returns 1, when it can't be used
  local p=$1 own=${2:-}
  [[ $p =~ ^/(mnt|media|storage)/[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*$ ]] || { echo "use a folder under /mnt (letters, digits, _ . -)"; return 1; }
  [[ /$p/ == */./* || /$p/ == */../* ]] && { echo "no . or .. in the path"; return 1; }
  printf '%s\n' "${F_TARGET[@]}" | grep -qxF "$p" && { echo "$p is already in /etc/fstab"; return 1; }
  printf '%s\n' "${PICKED[@]}" | grep -qxF "$p" && { echo "$p is already picked for another drive"; return 1; }
  [[ -n $own && $p == "$own" ]] && return 0      # the drive itself is mounted there: keep it where it is
  [[ $(mount_state "$p") == none ]] || { echo "something is already mounted at $p"; return 1; }
  [[ -d $p && -n $(ls -A "$p" 2>/dev/null) ]] && { echo "$p already has files in it; they would be hidden"; return 1; }
  return 0
}

fstab_append() {   # fstab_append <line>…: back up $FSTAB, then add the lines. Changes nothing unless every step worked.
  local bak="$FSTAB.bak.$STAMP" new="$FSTAB.new" add nl="" size addsize
  [[ -s $FSTAB && -n $(tail -c1 "$FSTAB") ]] && nl=$'\n'   # the old last line had no newline
  printf -v add '%s# Added by scripts/drive-onboard.sh on %s\n' "$nl" "$(date +%F)"
  printf -v add '%s%s\n' "$add" "$(printf '%s\n' "$@")"
  if ! cp -p "$FSTAB" "$bak" || ! cmp -s "$FSTAB" "$bak"; then
    bad "Couldn't back up $FSTAB to $bak (disk full or read-only?). $FSTAB is unchanged."; return 1
  fi
  # (not "if ! { …; } > file": bash doesn't apply the ! when the redirection itself fails)
  # cp -pT: the new file keeps /etc/fstab's mode and owner, whatever the umask (sudo keeps 077); -T: never into a folder
  if cp -pT "$FSTAB" "$new" && printf '%s' "$add" >> "$new"; then :; else
    rm -f "$new" 2>/dev/null; bad "Couldn't write $new (disk full or read-only?). $FSTAB is unchanged."; return 1
  fi
  # the new file must be the whole old file (as backed up) plus exactly the added lines
  size=$(stat -c %s "$bak"); addsize=$(printf '%s' "$add" | wc -c)
  if [[ $(stat -c %s "$new") != $((size + addsize)) ]] || ! cmp -s -n "$size" "$bak" "$new" \
     || [[ "$(tail -c "+$((size + 1))" "$new"; echo .)" != "$add." ]]; then
    rm -f "$new"; bad "$new didn't come out as the old $FSTAB plus the new lines. $FSTAB is unchanged."; return 1
  fi
  if (( $(fstab_errors "$new") > $(fstab_errors "$FSTAB") )); then
    rm -f "$new"; bad "The new $FSTAB has more errors than the old one (findmnt --verify). Nothing changed."; return 1
  fi
  mv "$new" "$FSTAB" || { rm -f "$new"; bad "Couldn't replace $FSTAB. It is unchanged (backup: $bak)."; return 1; }
  ok "$FSTAB updated (backup: $bak)"
}

setup() {
  [[ $EUID -eq 0 ]] || { echo "--setup changes /etc/fstab: run it with sudo."; return 1; }
  [[ -t 0 ]] || { echo "--setup asks before each change, so it needs a terminal."; return 1; }
  OWNER_UID=$(id -u "${SUDO_USER:-pi}" 2>/dev/null || echo 1000)
  OWNER_GID=$(id -g "${SUDO_USER:-pi}" 2>/dev/null || echo 1000)
  local i lines=() mps=() mp why ft fs opts used
  echo
  if ((${#NEW_IDX[@]})); then say "Set up new drives"; fi
  for i in "${NEW_IDX[@]}"; do
    echo
    echo "  $(describe "$i")${D_MNT[$i]:+  (now at ${D_MNT[$i]})}"
    if [[ -z ${D_UUID[$i]} ]]; then warn "  it has no UUID, so it can't be added safely. Skipped."; continue; fi
    if ! ft=$(fstab_opts "${D_FS[$i]}"); then warn "  the Pi can't use ${D_FS[$i]} reliably. Copy the files off on another computer. Skipped."; continue; fi
    ask_yes "  Add it to /etc/fstab so it mounts at every boot?" || { echo "  skipped"; continue; }
    mp=$(default_mountpoint "$i")
    while true; do
      read -r -p "  Mount it at [$mp] (or skip): " used || { echo; echo "  skipped"; continue 2; }   # Ctrl-D
      used=${used:-$mp}
      [[ $used == skip ]] && { echo "  skipped"; continue 2; }
      if why=$(valid_mountpoint "$used" "${D_MNT[$i]}"); then mp=$used; break; fi
      warn "  $why"
    done
    fs=${ft%% *}; opts=${ft#* }
    lines+=("UUID=${D_UUID[$i]}  $mp  $fs  $opts  0  0"); mps+=("$mp|${D_MNT[$i]}"); PICKED+=("$mp")
  done

  if ((${#lines[@]})); then
    echo; say "These lines would be added to /etc/fstab:"
    printf '    %s\n' "${lines[@]}"
    if ask_yes "Write them? (/etc/fstab is backed up first)"; then
      local x
      local made=()
      for x in "${mps[@]}"; do [[ -d ${x%%|*} ]] || { mkdir -p "${x%%|*}" && made+=("${x%%|*}"); }; done
      if fstab_append "${lines[@]}"; then
        systemctl daemon-reload
        for x in "${mps[@]}"; do
          mp=${x%%|*}
          # daemon-reload makes the .automount unit from fstab but doesn't start it (until a reboot)
          systemctl start "$(systemd-escape -p --suffix=automount "$mp")" 2>/dev/null || true
          if [[ ${x#*|} == "$mp" ]]; then ok "$mp: already mounted there, and now it comes back there after a reboot"
          elif [[ -n ${x#*|} ]]; then
            echo "  $mp: the drive is still mounted at ${x#*|}. It moves at the next reboot, or now: sudo umount '${x#*|}' && sudo mount $mp"
          elif mount "$mp" 2>/dev/null && timeout 10 ls "$mp" >/dev/null 2>&1; then ok "mounted at $mp"
          else warn "$mp is in /etc/fstab but didn't mount now. Try: sudo mount $mp ; then: sudo dmesg | tail"; fi
        done
      else
        for x in "${made[@]}"; do rmdir "$x" 2>/dev/null; done
        return 1
      fi
    else echo "Nothing written."; fi
  fi

  for i in "${UNMOUNTED_IDX[@]}"; do
    mp=${F_TARGET[$(fstab_for_dev "$i")]}
    echo
    if ask_yes "$(describe "$i") is in /etc/fstab for $mp but not mounted. Mount it now?"; then
      if mount "$mp" 2>/dev/null; then ok "mounted at $mp"; else warn "mount failed. See: sudo dmesg | tail -n 20"; fi
    fi
  done

  if [[ -f $BOT_ENV && ! -f $UDEV_RULE ]]; then
    echo
    ask_yes "Send a Telegram message when a drive is plugged in (a udev rule, no background job)?" && install_udev
  fi
  echo; echo "Check again any time:  bash $REPO/scripts/drive-onboard.sh"
  [[ -n $(printf '%s' "${POOL_OF[*]}") ]] && echo "If Plex shows empty folders after a drive change: /plexcheck in Telegram."
  return 0
}

# ------------------------------------------------------------------ udev: a message on plug-in
repo_owner() {   # uid:gid the plug-in message runs as: whoever owns the repo (or the script, or scripts/)
  local f o
  for f in "$REPO" "$REPO/scripts" "$REPO/scripts/drive-onboard.sh"; do
    o=$(stat -c '%u:%g' "$f" 2>/dev/null) || continue
    [[ $o == 0:* ]] || { echo "$o"; return; }
  done
  echo "0:0"   # all root-owned: only root can change the script, so running it as root gains nothing
}

udev_rule() {   # udev_rule <script> <uid:gid>: the rule's text
  local script=$1 uid=${2%%:*} gid=${2#*:}
  cat <<EOF
# Added by scripts/drive-onboard.sh --install-udev. Remove: sudo bash $script --remove-udev
# When a drive with a filesystem appears, tell the owner on Telegram whether it's set up.
# Runs once per plug-in, outside udev (systemd-run), so nothing waits on it, and as the repo's
# owner (uid $uid), not root: the script lives in a folder that user can change.
ACTION=="add", SUBSYSTEM=="block", KERNEL=="sd*|nvme*", ENV{ID_FS_USAGE}=="filesystem", RUN+="/usr/bin/systemd-run --no-block --collect --quiet --uid=$uid --gid=$gid -p RuntimeDirectory=drive-onboard -p RuntimeDirectoryPreserve=yes /bin/bash $script --notify %k"
EOF
}

install_udev() {
  [[ $EUID -eq 0 ]] || { echo "Run with sudo."; return 1; }
  local script="$REPO/scripts/drive-onboard.sh" owner
  owner=$(repo_owner)
  [[ -f $BOT_ENV ]] || warn "No bot settings at $BOT_ENV yet: messages start once the bot is set up."
  [[ -t 0 ]] || { echo "--install-udev asks first, so it needs a terminal."; return 1; }
  if ask_yes "Write $UDEV_RULE (runs $script --notify as uid ${owner%%:*} when a USB drive with a filesystem appears)?"; then
    udev_rule "$script" "$owner" > "$UDEV_RULE" || { bad "Couldn't write $UDEV_RULE."; rm -f "$UDEV_RULE"; return 1; }
    udevadm control --reload-rules 2>/dev/null || true
    ok "udev rule written: $UDEV_RULE"
  fi
}
remove_udev() {
  [[ $EUID -eq 0 ]] || { echo "Run with sudo."; return 1; }
  rm -f "$UDEV_RULE" && udevadm control --reload-rules 2>/dev/null; ok "udev rule removed"
}

send_telegram() {   # same as notify() in pi-deploy.sh: the bot's own .env
  [[ -f $BOT_ENV ]] || return 0
  local token chat
  token=$(grep -E '^TELEGRAM_BOT_TOKEN=' "$BOT_ENV" | head -1 | cut -d= -f2- | tr -d '"'"'"' \r')
  chat=$(grep -E '^TELEGRAM_ALLOWED_USER_ID=' "$BOT_ENV" | head -1 | cut -d= -f2- | tr -d '"'"'"' \r')
  [[ -n $token && -n $chat ]] || return 0
  curl -s -m 15 "https://api.telegram.org/bot${token}/sendMessage" \
    --data-urlencode "chat_id=${chat}" --data-urlencode "text=$1" >/dev/null || true
}

notify_msg() {   # the message for device i (no sending)
  local i=$1 st word rest u d
  st=$(dev_state "$i"); word=${st%% *}; rest=${st#"$word"}; rest=${rest# }
  d="${D_LABEL[$i]:-${D_NAME[$i]}} (${D_NAME[$i]}, $(human "${D_SIZE[$i]}"), ${D_FS[$i]:-no filesystem})"
  case $word in
    ok|automount) u=$(used_by "$rest")
      echo "🔌 Drive plugged in: $d. Mounted at $rest ✔${u:+ It holds: $u. If Plex shows empty folders: /plexcheck}" ;;
    readonly) echo "🔌 Drive plugged in: $d, but it is READ-ONLY at $rest. Usually an NTFS drive that wasn't safely removed: run chkdsk on it in Windows." ;;
    wrongdrive) echo "🔌 Drive plugged in: $d. It belongs at ${rest%% *}, but ${rest#* } is mounted there instead. On the Pi: bash $REPO/scripts/drive-onboard.sh" ;;
    notmounted) echo "🔌 Drive plugged in: $d. It belongs at $rest but didn't mount. /diag → 🔌 Mount, or on the Pi: sudo mount $rest" ;;
    elsewhere) echo "🔌 Drive plugged in: $d. It mounted at ${rest#* } instead of ${rest%% *}. On the Pi: sudo umount '${rest#* }' && sudo mount ${rest%% *}" ;;
    unsaved|new) echo "🔌 New drive plugged in: $d. Not set up yet. On the Pi: sudo bash $REPO/scripts/drive-onboard.sh --setup" ;;
    *) echo "🔌 Drive plugged in: $d. The Pi can't read a filesystem on it. On the Pi: bash $REPO/scripts/drive-onboard.sh" ;;
  esac
}

notify() {   # --notify sdb1, from the udev rule
  local name=${1:-} i up
  [[ $name =~ ^[a-z0-9]+$ ]] || return 0
  # Boot plugs every drive "in": that's not a reconnect, so stay quiet for the first 2 minutes
  up=$(cut -d. -f1 /proc/uptime 2>/dev/null || echo 999)
  (( up >= ${NOTIFY_MIN_UPTIME:-120} )) || return 0
  sleep "${NOTIFY_WAIT:-8}"   # let automount / systemd settle
  load_devices; load_mounts; load_fstab; load_compose_paths; load_pools; find_os_disks
  for i in "${!D_NAME[@]}"; do
    [[ ${D_NAME[$i]} == "$name" ]] || continue
    is_os_disk "$(disk_of "$i")" && return 0
    # an EFI / MSR / recovery partition of a drive: the drive's real partition sends its own message
    [[ $(dev_state "$i") == small* ]] && return 0
    # one message per drive per 5 minutes (a flaky cable can replug many times)
    # systemd-run makes $RUNTIME_DIRECTORY (/run/drive-onboard) for the repo's owner, who can't create it in /run
    local dir=${RUNTIME_DIRECTORY:-/run/drive-onboard} stamp
    stamp="$dir/${D_UUID[$i]:-$name}"
    mkdir -p "$dir" 2>/dev/null || true
    if [[ -f $stamp ]] && (( $(date +%s) - $(stat -c %Y "$stamp") < 300 )); then return 0; fi
    touch "$stamp" 2>/dev/null || true
    send_telegram "$(notify_msg "$i")"
    return 0
  done
}

# ------------------------------------------------------------------ main
[[ ${BASH_SOURCE[0]} != "$0" ]] && return 0

MODE=check
case ${1:-} in
  ""|--check) ;;
  --setup) MODE=setup ;;
  --install-udev) install_udev; exit ;;
  --remove-udev) remove_udev; exit ;;
  --notify) notify "${2:-}"; exit 0 ;;
  -h|--help) sed -n '2,25p' "$0"; exit 0 ;;
  *) echo "unknown option: $1 (see --help)"; exit 2 ;;
esac

load_devices; load_mounts; load_fstab; load_compose_paths; load_pools; find_os_disks
if (( ${#D_NAME[@]} == 0 )); then bad "lsblk returned nothing; is util-linux installed?"; exit 1; fi
check; rc=$?
if [[ $MODE == setup ]]; then
  if (( rc == 2 )); then exit 2; fi
  setup || exit "$rc"
  echo; load_devices; load_mounts; load_fstab; load_pools
  say "Check after setup"; check >/dev/null; rc=$?
  (( rc == 0 )) && ok "All drives look right now." || warn "Still $PROBLEMS thing(s) to look at: run the check again for details."
fi
exit "$rc"
