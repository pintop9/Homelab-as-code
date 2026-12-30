#!/usr/bin/env bash
# Give the Pi a bigger compressed swap (zram), so a big copy from the offsite box plus CI jobs no longer
# fill it. Measured on 2026-12-23: the 2 GB zram swap was 100% full (load average 52, a review job's
# runner was dropped by GitHub), yet its 1.9 GB of data took only 377 MB of real memory (about 5:1).
# Doubling it to 4 GB costs at most about 0.8 GB of RAM when completely full, and nothing while unused.
#
# Two parts:
#   1. a drop-in for Raspberry Pi OS's rpi-swap, read at every boot: the zram swap is 4 GB from then on
#   2. right now, without a reboot: one more zram swap device for the missing part. Nothing is swapped
#      off, so it is safe on a busy Pi. After a reboot part 1 covers it all and this device is gone.
# Usage: sudo bash scripts/install-swap.sh [--status | --remove]
set -euo pipefail

CONF_DIR=${SWAP_CONF_DIR:-/etc/rpi/swap.conf.d}
CONF=$CONF_DIR/50-pi-stack.conf
SIZE_MIB=4096
PROC_SWAPS=${SWAP_PROC_SWAPS:-/proc/swaps}

swap_mib() { awk 'NR > 1 { kb += $3 } END { print int(kb / 1024) }' "$PROC_SWAPS"; }

status() {
  echo "swap now: $(swap_mib) MiB (wanted: $SIZE_MIB MiB)"
  [[ -f $CONF ]] && echo "$CONF is in place" || echo "$CONF isn't installed"
}

case "${1:-}" in
  --status) status; exit 0 ;;
  ""|--remove) ;;
  *) echo "Usage: sudo bash $0 [--status | --remove]"; exit 1 ;;
esac
[[ $EUID -eq 0 || -n "${SWAP_TEST:-}" ]] || { echo "Run with sudo: sudo bash $0"; exit 1; }

if [[ "${1:-}" == "--remove" ]]; then
  rm -f "$CONF"
  echo "✔ $CONF removed. The swap goes back to its default size at the next reboot."; exit 0
fi

# 1) from the next boot on. Written under a temporary name and moved into place.
mkdir -p "$CONF_DIR"
tmp=$(mktemp "$CONF.XXXXXX")
trap 'rm -f "$tmp"' EXIT
cat > "$tmp" <<CONFEOF
# A bigger compressed swap for the Pi (scripts/install-swap.sh)
[Zram]
FixedSizeMiB=$SIZE_MIB
CONFEOF
chmod 644 "$tmp"
mv -f "$tmp" "$CONF"
echo "✔ $CONF written: the zram swap is $SIZE_MIB MiB from the next boot"

# 2) now: add what is missing as one more zram device (never swapoff: that needs the RAM we lack)
have=$(swap_mib)
missing=$((SIZE_MIB - have))
if (( missing < 64 )); then
  echo "✔ swap is already $have MiB"
elif ! command -v zramctl >/dev/null; then
  echo "! zramctl isn't installed: the bigger swap starts at the next reboot"
else
  if dev=$(zramctl --find --size "${missing}M" --algorithm zstd) && mkswap -q "$dev" && swapon -p 100 "$dev"; then
    echo "✔ $dev added: $missing MiB more swap right now (until the next reboot, then part 1 covers it)"
  else
    echo "! couldn't add a zram device now: the bigger swap starts at the next reboot"
  fi
fi
status
