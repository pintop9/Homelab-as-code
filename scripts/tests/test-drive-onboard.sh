#!/usr/bin/env bash
# Tests for scripts/drive-onboard.sh with saved lsblk/findmnt output (no real drives, no root).
#   bash scripts/tests/test-drive-onboard.sh
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT="$HERE/../drive-onboard.sh"
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
fails=0
pass() { echo "ok   $1"; }
fail() { echo "FAIL $1"; fails=$((fails + 1)); }
expect() {   # expect "name" "needle" haystack
  if grep -qF -- "$2" <<<"$3"; then pass "$1"; else fail "$1 (missing: $2)"; echo "$3" | sed 's/^/     | /'; fi
}
expect_not() { if grep -qF -- "$2" <<<"$3"; then fail "$1 (unexpected: $2)"; else pass "$1"; fi; }

OS='NAME="mmcblk0" PKNAME="" TYPE="disk" SIZE="63864569856" FSTYPE="" LABEL="" UUID="" PARTUUID="" MOUNTPOINT="" MODEL="" TRAN="" RO="0"
NAME="mmcblk0p1" PKNAME="mmcblk0" TYPE="part" SIZE="536870912" FSTYPE="vfat" LABEL="bootfs" UUID="AAAA-BBBB" PARTUUID="1234-01" MOUNTPOINT="/boot/firmware" MODEL="" TRAN="" RO="0"
NAME="mmcblk0p2" PKNAME="mmcblk0" TYPE="part" SIZE="63327698944" FSTYPE="ext4" LABEL="rootfs" UUID="r00t" PARTUUID="1234-02" MOUNTPOINT="/" MODEL="" TRAN="" RO="0"
NAME="zram0" PKNAME="" TYPE="disk" SIZE="2147483648" FSTYPE="swap" LABEL="" UUID="" PARTUUID="" MOUNTPOINT="[SWAP]" MODEL="" TRAN="" RO="0"'
DRIVES='NAME="sda" PKNAME="" TYPE="disk" SIZE="4000787030016" FSTYPE="" LABEL="" UUID="" PARTUUID="" MOUNTPOINT="" MODEL="WDC\x20WD40" TRAN="usb" RO="0"
NAME="sda1" PKNAME="sda" TYPE="part" SIZE="16777216" FSTYPE="" LABEL="" UUID="" PARTUUID="p-msr" MOUNTPOINT="" MODEL="" TRAN="" RO="0"
NAME="sda2" PKNAME="sda" TYPE="part" SIZE="4000000000000" FSTYPE="ntfs" LABEL="HDD" UUID="BA4874F04874ACAF" PARTUUID="p-hdd" MOUNTPOINT="/mnt/HDD" MODEL="" TRAN="" RO="0"
NAME="sdb" PKNAME="" TYPE="disk" SIZE="2000398934016" FSTYPE="" LABEL="" UUID="" PARTUUID="" MOUNTPOINT="" MODEL="CT2000" TRAN="usb" RO="0"
NAME="sdb1" PKNAME="sdb" TYPE="part" SIZE="2000397795328" FSTYPE="ntfs" LABEL="My\x20Crucial" UUID="98363F94363F727C" PARTUUID="p-cr" MOUNTPOINT="" MODEL="" TRAN="" RO="0"'
MOUNTS='/ /dev/mmcblk0p2 ext4 rw,noatime
/boot/firmware /dev/mmcblk0p1 vfat rw,relatime
/mnt/HDD systemd-1 autofs rw,relatime,fd=60
/mnt/HDD /dev/sda2 ntfs3 rw,noatime,uid=1000
/mnt/Samsung_SSD systemd-1 autofs rw,relatime,fd=61
/storage/movies 1:2 fuse.mergerfs rw,relatime'
FSTAB_TXT='proc  /proc  proc  defaults  0  0
PARTUUID=1234-01  /boot/firmware  vfat  defaults  0  2
PARTUUID=1234-02  /  ext4  defaults,noatime  0  1
# a comment
UUID=BA4874F04874ACAF  /mnt/HDD  ntfs3  defaults,noatime,nofail,x-systemd.automount  0  0
UUID=BCF466EAF466A5FC  /mnt/Samsung_SSD  ntfs3  defaults,noatime,nofail,x-systemd.automount  0  0
/mnt/HDD/movies:/mnt/Samsung_SSD/movies  /storage/movies  fuse.mergerfs  allow_other,nofail  0  0'
COMPOSE_TXT='services:
  plex:
    volumes:
      - /mnt/HDD/appdata/plex:/config
      - "/mnt/Giant/appdata/db:/var/lib/postgresql/data"
      - /storage:/storage:rslave'

run() {   # run "<lsblk>" "<findmnt>" "<fstab>" → output; exit code in RC
  printf '%s\n' "$1" > "$T/lsblk"; printf '%s\n' "$2" > "$T/findmnt"; printf '%s\n' "$3" > "$T/fstab"
  printf '%s\n' "$COMPOSE_TXT" > "$T/compose.yml"
  OUT=$(LSBLK_FILE="$T/lsblk" FINDMNT_FILE="$T/findmnt" FSTAB="$T/fstab" COMPOSE_FILE="$T/compose.yml" \
        BOT_ENV="$T/none" NO_DIAG=1 bash "$SCRIPT" 2>&1); RC=$?
}

# 1) only the OS drive → exit 2 + the steps
run "$OS" "$MOUNTS" "$FSTAB_TXT"
[[ $RC -eq 2 ]] && pass "only OS drive: exit 2" || fail "only OS drive: exit $RC"
expect "only OS drive: headline" "No drive found besides the OS drive" "$OUT"
expect "only OS drive: power step" "POWERED USB hub" "$OUT"
expect "only OS drive: dmesg step" "sudo dmesg -w" "$OUT"
expect "only OS drive: OS disk named" "OS drive (skipped): mmcblk0" "$OUT"
expect_not "only OS drive: named once" "mmcblk0 mmcblk0" "$OUT"
expect_not "zram is not a data drive" "/dev/zram0" "$OUT"

# 2) HDD set up, Crucial new, Samsung missing, Giant not set up
run "$OS"$'\n'"$DRIVES" "$MOUNTS" "$FSTAB_TXT"
[[ $RC -eq 1 ]] && pass "mixed: exit 1" || fail "mixed: exit $RC"
expect "HDD mounted, used by pool + compose" '/dev/sda2  "HDD"  3.7T  ntfs → mounted at /mnt/HDD (used by: pool /storage/movies, docker-compose.yml)' "$OUT"
expect "MSR partition skipped" "small system partition, skipped" "$OUT"
expect "label with a space decoded" '"My Crucial"' "$OUT"
expect "Crucial is new" "NEW: not set up yet" "$OUT"
expect "Samsung missing" "/mnt/Samsung_SSD  (UUID=BCF466EAF466A5FC, ntfs3)" "$OUT"
expect "pool mounted" "/storage/movies is mounted" "$OUT"
expect "pool branch on a missing drive" "branch /mnt/Samsung_SSD/movies: its drive (/mnt/Samsung_SSD) isn't plugged in" "$OUT"
expect "pool branch on a present drive" "branch /mnt/HDD/movies: ok" "$OUT"
expect "Giant not set up" "/mnt/Giant: no drive is set up there" "$OUT"
expect_not "root partition not listed" "/dev/mmcblk0p2" "$OUT"

# 3) everything fine → exit 0
FINE_FSTAB=$(grep -v Samsung <<<"$FSTAB_TXT" | sed 's#/mnt/HDD/movies:/mnt/Samsung_SSD/movies#/mnt/HDD/movies#')
FINE_FSTAB+=$'\n''UUID=98363F94363F727C  /mnt/Crucial  ntfs3  defaults,nofail,x-systemd.automount  0  0'
FINE_MOUNTS=$(grep -v Samsung <<<"$MOUNTS")$'\n''/mnt/Crucial systemd-1 autofs rw'$'\n''/mnt/Giant /dev/sdc1 ext4 rw'
run "$OS"$'\n'"$DRIVES" "$FINE_MOUNTS" "$FINE_FSTAB"
[[ $RC -eq 0 ]] && pass "all fine: exit 0" || { fail "all fine: exit $RC"; echo "$OUT" | sed 's/^/     | /'; }
expect "automount drive ok" "set up at /mnt/Crucial, mounts on first use" "$OUT"

# 4) read-only, no nofail, mounted elsewhere
RO_MOUNTS=$(sed 's#^/mnt/HDD /dev/sda2 ntfs3 rw#/mnt/HDD /dev/sda2 ntfs3 ro#' <<<"$MOUNTS")
NONOFAIL=$(sed 's#defaults,noatime,nofail,x-systemd.automount  0  0#defaults  0  0#' <<<"$FSTAB_TXT")
run "$OS"$'\n'"$DRIVES" "$RO_MOUNTS" "$NONOFAIL"
expect "read-only noticed" "READ-ONLY" "$OUT"
expect "missing nofail noticed" "has no nofail" "$OUT"
NOFAIL_POOL=$(sed 's#allow_other,nofail#allow_other#' <<<"$FSTAB_TXT")
run "$OS"$'\n'"$DRIVES" "$MOUNTS" "$NOFAIL_POOL"
expect "pool without nofail noticed" "/storage/movies: its /etc/fstab line has no nofail" "$OUT"
WRONG=$(sed 's#^/mnt/HDD /dev/sda2 ntfs3#/mnt/HDD /dev/sdz1 ntfs3#' <<<"$MOUNTS")
WRONG_DEV=$(sed 's#MOUNTPOINT="/mnt/HDD"#MOUNTPOINT=""#' <<<"$DRIVES")
run "$OS"$'\n'"$WRONG_DEV" "$WRONG" "$FSTAB_TXT"
expect "another disk at the drive's folder noticed" "but /dev/sdz1 is mounted there instead" "$OUT"
ELSE=$(sed 's#LABEL="My\\x20Crucial" UUID="98363F94363F727C" PARTUUID="p-cr" MOUNTPOINT=""#LABEL="My\\x20Crucial" UUID="98363F94363F727C" PARTUUID="p-cr" MOUNTPOINT="/media/admin/My\\x20Crucial"#' <<<"$DRIVES")
run "$OS"$'\n'"$ELSE" "$MOUNTS" "$FSTAB_TXT"
expect "mounted but not in fstab" "mounted at /media/admin/My Crucial, but not in /etc/fstab" "$OUT"

# 5) functions: default mount point, notify text, fstab options
printf '%s\n' "$OS"$'\n'"$DRIVES" > "$T/lsblk"; printf '%s\n' "$MOUNTS" > "$T/findmnt"; printf '%s\n' "$FSTAB_TXT" > "$T/fstab"
FN=$(LSBLK_FILE="$T/lsblk" FINDMNT_FILE="$T/findmnt" FSTAB="$T/fstab" COMPOSE_FILE="$T/compose.yml" bash -c '
  source "$1"; load_devices; load_mounts; load_fstab; load_compose_paths; load_pools; find_os_disks
  for i in "${!D_NAME[@]}"; do
    [[ ${D_NAME[$i]} == sdb1 ]] && { echo "MP=$(default_mountpoint "$i")"; echo "MSG=$(notify_msg "$i")"; }
    [[ ${D_NAME[$i]} == sda2 ]] && echo "MSG2=$(notify_msg "$i")"
  done
  echo "EXT4=$(fstab_opts ext4)"; echo "EXFAT=$(fstab_opts exfat)"
  fstab_opts hfsplus >/dev/null || echo "HFS=refused"
  valid_mountpoint "/etc/x" >/dev/null || echo "ETC=refused"
  valid_mountpoint "/mnt/HDD" >/dev/null || echo "TAKEN=refused"
  valid_mountpoint "/mnt/../../var/lib/x" >/dev/null || echo "DOTS=refused"
' _ "$SCRIPT" 2>&1)
expect "default mount point from label" "MP=/mnt/My_Crucial" "$FN"
expect "notify: new drive" "New drive plugged in: My Crucial (sdb1, 1.9T, ntfs). Not set up yet." "$FN"
expect "notify: known drive" "Mounted at /mnt/HDD ✔" "$FN"
expect "ext4 options" "EXT4=ext4 defaults,noatime,nofail,x-systemd.automount" "$FN"
expect "exfat options own the files" "EXFAT=exfat defaults,noatime,nofail,uid=1000,gid=1000,umask=0022,x-systemd.automount" "$FN"
expect "unknown fs refused" "HFS=refused" "$FN"
expect "mount point outside /mnt refused" "ETC=refused" "$FN"
expect "mount point already in fstab refused" "TAKEN=refused" "$FN"
expect "mount point with .. refused" "DOTS=refused" "$FN"

# 5b) two new drives with the same label get different folders in one --setup run
printf '%s\n' 'NAME="sdc1" PKNAME="sdc" TYPE="part" SIZE="2000397795328" FSTYPE="exfat" LABEL="My\x20Crucial" UUID="BBBB2222" PARTUUID="" MOUNTPOINT="" MODEL="" TRAN="" RO="0"' >> "$T/lsblk"
DUP=$(LSBLK_FILE="$T/lsblk" FINDMNT_FILE="$T/findmnt" FSTAB="$T/fstab" bash -c '
  source "$1"; load_devices; load_mounts; load_fstab
  for i in "${!D_NAME[@]}"; do [[ ${D_NAME[$i]} == sd[bc]1 ]] && { p=$(default_mountpoint "$i"); PICKED+=("$p"); echo "PICK=$p"; }; done
  valid_mountpoint /mnt/My_Crucial || true' _ "$SCRIPT" 2>&1)
expect "first same-label drive" "PICK=/mnt/My_Crucial" "$DUP"
expect "second same-label drive gets its own folder" "PICK=/mnt/My_Crucial-2" "$DUP"
expect "a folder picked earlier is refused" "already picked for another drive" "$DUP"

# 5c) a drive mounted by hand at /mnt/Giant (not in fstab) can be saved at that same folder
GIANT='NAME="sdc" PKNAME="" TYPE="disk" SIZE="24000277250048" FSTYPE="" LABEL="" UUID="" PARTUUID="" MOUNTPOINT="" MODEL="WDC" TRAN="usb" RO="0"
NAME="sdc1" PKNAME="sdc" TYPE="part" SIZE="24000275152896" FSTYPE="ext4" LABEL="data" UUID="6161-giant" PARTUUID="p-g" MOUNTPOINT="/mnt/Giant" MODEL="" TRAN="" RO="0"'
printf '%s\n' "$OS"$'\n'"$DRIVES"$'\n'"$GIANT" > "$T/lsblk"
printf '%s\n' "$MOUNTS"$'\n''/mnt/Giant /dev/sdc1 ext4 rw,noatime'$'\n''/mnt/Other /dev/sdz9 ext4 rw' > "$T/findmnt"
printf '%s\n' "$FSTAB_TXT" > "$T/fstab"
OWN=$(LSBLK_FILE="$T/lsblk" FINDMNT_FILE="$T/findmnt" FSTAB="$T/fstab" bash -c '
  source "$1"; load_devices; load_mounts; load_fstab
  for i in "${!D_NAME[@]}"; do
    [[ ${D_NAME[$i]} == sdc1 ]] && { echo "MP=$(default_mountpoint "$i")"; echo "ST=$(dev_state "$i")"; }
    [[ ${D_NAME[$i]} == sdb1 ]] && echo "OTHER=$(default_mountpoint "$i")"
  done
  valid_mountpoint /mnt/Giant /mnt/Giant >/dev/null && echo "OWN=allowed"
  valid_mountpoint /mnt/Giant >/dev/null || echo "NOTOWN=refused"
  valid_mountpoint /mnt/Other /mnt/Giant >/dev/null || echo "OTHERMNT=refused"
  valid_mountpoint /mnt/HDD /mnt/HDD >/dev/null || echo "INFSTAB=refused"' _ "$SCRIPT" 2>&1)
expect "hand-mounted drive is unsaved" "ST=unsaved /mnt/Giant" "$OWN"
expect "hand-mounted drive: default is where it is now" "MP=/mnt/Giant" "$OWN"
expect "hand-mounted drive: its own folder is allowed" "OWN=allowed" "$OWN"
expect "another drive's folder is still refused" "NOTOWN=refused" "$OWN"
expect "a folder another device is mounted at is refused" "OTHERMNT=refused" "$OWN"
expect "own folder already in fstab is still refused" "INFSTAB=refused" "$OWN"
expect "a not-mounted drive still gets /mnt/<label>" "OTHER=/mnt/My_Crucial" "$OWN"

# 5d) fstab specs: LABEL with \040, /dev/disk/by-id links, a last line with no newline
LBL_FSTAB=$(grep -v Samsung <<<"$FSTAB_TXT" | sed 's#/mnt/HDD/movies:/mnt/Samsung_SSD/movies#/mnt/HDD/movies#')
LBL_FSTAB+=$'\n''LABEL=My\040Crucial  /mnt/My\040Crucial  ntfs3  defaults,nofail,x-systemd.automount  0  0'
LBL_MOUNTS=$(grep -v Samsung <<<"$MOUNTS")$'\n''/mnt/My\x20Crucial systemd-1 autofs rw'
run "$OS"$'\n'"$DRIVES" "$LBL_MOUNTS" "$LBL_FSTAB"
expect "LABEL=…\\040… matches the drive" 'set up at /mnt/My Crucial, mounts on first use' "$OUT"
expect_not "LABEL=…\\040… drive isn't new" "NEW: not set up yet" "$OUT"
expect_not "LABEL=…\\040… drive isn't missing" "not plugged in" "$OUT"
# by-id: the link points at /dev/sdb1 (readlink is faked: there is no real /dev/disk here)
readlink() { [[ ${*: -1} == /dev/disk/by-id/usb-CT2000-0:0-part1 ]] && { echo /dev/sdb1; return 0; }; command readlink "$@"; }
export -f readlink
BYID=/dev/disk/by-id/usb-CT2000-0:0-part1
ID_FSTAB=${LBL_FSTAB/LABEL=My\\040Crucial/$BYID}
run "$OS"$'\n'"$DRIVES" "$LBL_MOUNTS" "$ID_FSTAB"
export -fn readlink; unset -f readlink
expect "by-id spec matches the drive" 'set up at /mnt/My Crucial, mounts on first use' "$OUT"
expect_not "by-id drive isn't new" "NEW: not set up yet" "$OUT"
expect_not "by-id drive isn't missing" "not plugged in" "$OUT"
printf '%s\n' "$OS"$'\n'"$DRIVES" > "$T/lsblk"; printf '%s\n' "$LBL_MOUNTS" > "$T/findmnt"
printf '%s' "$LBL_FSTAB" > "$T/fstab"   # no newline at the end
NONL=$(LSBLK_FILE="$T/lsblk" FINDMNT_FILE="$T/findmnt" FSTAB="$T/fstab" COMPOSE_FILE="$T/compose.yml" \
       BOT_ENV="$T/none" NO_DIAG=1 bash "$SCRIPT" 2>&1)
expect "fstab's last line without a newline is read" 'set up at /mnt/My Crucial' "$NONL"
expect_not "fstab's last line without a newline: drive isn't new" "NEW: not set up yet" "$NONL"
UNESC=$(bash -c 'source "$1"; fstab_unescape "a\040b\011c\134d"; echo' _ "$SCRIPT")
[[ $UNESC == $'a b\tc\\d' ]] && pass "fstab octal escapes decoded" || fail "fstab octal escapes decoded (got: $UNESC)"

# 5e) writing /etc/fstab: backup first, whole old file + new lines, nothing changed when a step fails
mkdir -p "$T/etc"; printf 'proc /proc proc defaults 0 0\ntmpfs /run tmpfs nofail 0 0' > "$T/etc/fstab"   # no newline at the end
cp "$T/etc/fstab" "$T/orig"
W=$(FSTAB="$T/etc/fstab" bash -c 'source "$1"; STAMP=t1; fstab_append "tmpfs  /tmp  tmpfs  nofail  0  0" && echo "RC=0"' _ "$SCRIPT" 2>&1)
expect "fstab write: done" "RC=0" "$W"
cmp -s "$T/orig" "$T/etc/fstab.bak.t1" && pass "fstab write: backup is the old file" || fail "fstab write: backup is the old file"
{ cat "$T/orig"; printf '\n# Added by scripts/drive-onboard.sh on %s\ntmpfs  /tmp  tmpfs  nofail  0  0\n' "$(date +%F)"; } > "$T/want"
cmp -s "$T/want" "$T/etc/fstab" && pass "fstab write: old file + newline + new lines" || { fail "fstab write: content"; sed 's/^/     | /' "$T/etc/fstab"; }
[[ ! -e $T/etc/fstab.new ]] && pass "fstab write: no .new left" || fail "fstab write: .new left"
cp "$T/orig" "$T/etc/fstab"
W=$(FSTAB="$T/etc/fstab" bash -c 'source "$1"; STAMP=t2; cp() { return 1; }; fstab_append "UUID=2 /mnt/b ext4 nofail 0 0" || echo "RC=1"' _ "$SCRIPT" 2>&1)
expect "backup fails: refused" "RC=1" "$W"
expect "backup fails: says so" "Couldn't back up" "$W"
cmp -s "$T/orig" "$T/etc/fstab" && pass "backup fails: fstab unchanged" || fail "backup fails: fstab unchanged"
W=$(FSTAB="$T/etc/fstab" bash -c 'source "$1"; STAMP=t3; cp() { if [[ ${*: -1} == *.new ]]; then command head -c 12 -- "${*: -2:1}" > "${*: -1}"; else command cp "$@"; fi; }; fstab_append "UUID=2 /mnt/b ext4 nofail 0 0" || echo "RC=1"' _ "$SCRIPT" 2>&1)
expect "short .new: refused" "RC=1" "$W"
expect "short .new: says so" "didn't come out as the old" "$W"
cmp -s "$T/orig" "$T/etc/fstab" && pass "short .new: fstab unchanged" || fail "short .new: fstab unchanged"
[[ ! -e $T/etc/fstab.new ]] && pass "short .new: removed" || fail "short .new: removed"
mkdir "$T/etc/fstab.new"   # a folder in the way: the .new file can't be written
W=$(FSTAB="$T/etc/fstab" bash -c 'source "$1"; STAMP=t4; fstab_append "UUID=2 /mnt/b ext4 nofail 0 0" || echo "RC=1"' _ "$SCRIPT" 2>&1)
rmdir "$T/etc/fstab.new"
expect "write fails: refused" "RC=1" "$W"
expect "write fails: says so" "Couldn't write" "$W"
cmp -s "$T/orig" "$T/etc/fstab" && pass "write fails: fstab unchanged" || fail "write fails: fstab unchanged"

chmod 644 "$T/etc/fstab"
W=$(FSTAB="$T/etc/fstab" bash -c 'umask 077; source "$1"; STAMP=t5; fstab_append "tmpfs  /tmp  tmpfs  nofail  0  0" && echo "RC=0"' _ "$SCRIPT" 2>&1)
expect "umask 077: written" "RC=0" "$W"
[[ $(stat -c %a "$T/etc/fstab") == 644 ]] && pass "umask 077: fstab stays 644" || fail "umask 077: fstab is $(stat -c %a "$T/etc/fstab")"
cp "$T/orig" "$T/etc/fstab"

# 5f) the udev rule runs the script as the repo's owner, not root; --notify keeps its stamps in $RUNTIME_DIRECTORY
mkdir -p "$T/repo/scripts"; touch "$T/repo/scripts/drive-onboard.sh"
U=$(bash -c 'source "$1"; REPO=$2; echo "OWNER=$(repo_owner)"; udev_rule /x/scripts/drive-onboard.sh 1000:1001' _ "$SCRIPT" "$T/repo" 2>&1)
expect "udev: owner is the repo's" "OWNER=$(stat -c %u:%g "$T/repo")" "$U"
expect "udev: runs as that uid" "systemd-run --no-block --collect --quiet --uid=1000 --gid=1001 " "$U"
expect "udev: stamps dir made for that user" "-p RuntimeDirectory=drive-onboard -p RuntimeDirectoryPreserve=yes" "$U"
expect_not "udev: no root run" "--quiet /bin/bash" "$U"
printf '%s\n' "$OS"$'\n'"$DRIVES" > "$T/lsblk"; printf '%s\n' "$MOUNTS" > "$T/findmnt"; printf '%s\n' "$FSTAB_TXT" > "$T/fstab"
mkdir -p "$T/rt"
LSBLK_FILE="$T/lsblk" FINDMNT_FILE="$T/findmnt" FSTAB="$T/fstab" COMPOSE_FILE="$T/compose.yml" BOT_ENV="$T/none" \
  RUNTIME_DIRECTORY="$T/rt" NOTIFY_MIN_UPTIME=0 NOTIFY_WAIT=0 bash "$SCRIPT" --notify sdb1
[[ -f $T/rt/98363F94363F727C ]] && pass "notify: stamp in \$RUNTIME_DIRECTORY" || fail "notify: stamp in \$RUNTIME_DIRECTORY"
# an EFI / MSR partition (small) sends nothing: the drive's real partition has its own message
printf '%s\n' 'NAME="sdb2" PKNAME="sdb" TYPE="part" SIZE="104857600" FSTYPE="vfat" LABEL="EFI" UUID="EF11-0001" PARTUUID="" MOUNTPOINT="" MODEL="" TRAN="" RO="0"' >> "$T/lsblk"
N=$(LSBLK_FILE="$T/lsblk" FINDMNT_FILE="$T/findmnt" FSTAB="$T/fstab" COMPOSE_FILE="$T/compose.yml" BOT_ENV="$T/none" \
  RUNTIME_DIRECTORY="$T/rt" NOTIFY_MIN_UPTIME=0 NOTIFY_WAIT=0 bash -c 'source "$1"; send_telegram() { echo "SENT: $1"; }; notify sdb2; notify sdb1' _ "$SCRIPT" 2>&1)
expect_not "notify: small EFI partition stays quiet" "SENT: 🔌 Drive plugged in: EFI" "$N"
[[ ! -f $T/rt/EF11-0001 ]] && pass "notify: no stamp for the EFI partition" || fail "notify: stamp for the EFI partition"

# 5g) a compose folder with no drive set up (e.g. /mnt/Giant on a machine without those roles) is
#     only a note: it doesn't make the check fail, since --setup can't fix it
HDD_ONLY=$(head -3 <<<"$DRIVES")
HDD_FSTAB=$(grep -v -e Samsung -e mergerfs <<<"$FSTAB_TXT")
HDD_MOUNTS=$(grep -v -e Samsung -e mergerfs <<<"$MOUNTS")
run "$OS"$'\n'"$HDD_ONLY" "$HDD_MOUNTS" "$HDD_FSTAB"
expect "unused compose folder is noted" "/mnt/Giant: no drive is set up there" "$OUT"
[[ $RC -eq 0 ]] && pass "unused compose folder doesn't fail the check" || fail "unused compose folder: exit $RC (want 0)"$'\n'"$OUT"

# 6) the script never formats, partitions, wipes or unmounts. Look only at commands: comments,
#    quoted strings and here-documents (messages to the user) are taken out first.
CODE=$(awk '
  heredoc { if ($0 ~ "^[[:space:]]*" tag "[[:space:]]*$") heredoc = 0; next }
  { line = $0
    sub(/^[[:space:]]*#.*/, "", line)
    gsub(/"([^"\\]|\\.)*"/, "\"\"", line)
    gsub(/\047[^\047]*\047/, "\047\047", line)
    print line
    if (match($0, /<<-?[[:space:]]*["\047]?[A-Z]+/)) { tag = substr($0, RSTART, RLENGTH); gsub(/[^A-Z]/, "", tag); heredoc = 1 } }
' "$SCRIPT")
expect "command view keeps commands" "findmnt --verify" "$CODE"
expect_not "command view drops messages" "ERASES the drive" "$CODE"
for w in mkfs parted fdisk sfdisk wipefs "dd " sgdisk "rm -r" fsck umount; do
  hits=$(grep -nE "(^|[[:space:];|&(])$w" <<<"$CODE")
  if [[ -n $hits ]]; then fail "never runs $w"; sed 's/^/     | /' <<<"$hits"; else pass "never runs $w"; fi
done

echo; ((fails)) && { echo "$fails test(s) failed"; exit 1; } || echo "all passed"
