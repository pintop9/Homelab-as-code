#!/bin/sh
# save-backup.sh: copy the handheld's RetroArch saves and save states to the Pi (muOS).
#
# Install (handheld/README.md): put this file and save-backup.conf in the SD card's
# MUOS/hook/network_connect/ folder and turn on Configuration > General > Advanced >
# User Init Scripts.
# muOS then runs it every time Wi-Fi connects. To run it by hand over SSH:
#   sh /run/muos/storage/hook/network_connect/save-backup.sh
#
# It only reads the saves: nothing on the handheld is changed or deleted, and the Pi keeps every
# older copy of a save that changes (scripts/handheld_saves.py). Each file goes once per change:
# what was already sent is remembered in .save-backup.sent next to this script (delete that file
# to send everything again; the Pi skips copies it already has).
#
# Settings, in save-backup.conf next to this script (template: save-backup.conf.example):
#   PI_URL      the Pi's pc-remote address, e.g. http://192.168.1.3:8790
#   PI_TOKEN    the token scripts/install-pc-remote.sh printed
#   DEVICE      a name for this handheld on the Pi (default rg40xxh)
#   SAVE_ROOT   default /run/muos/storage/save (muOS's RetroArch savefile/savestate folders)

HERE=$(cd "$(dirname "$0")" && pwd)
CONF=${SAVE_BACKUP_CONF:-$HERE/save-backup.conf}
[ -f "$CONF" ] && . "$CONF"
SAVE_ROOT=${SAVE_ROOT:-/run/muos/storage/save}
DEVICE=${DEVICE:-rg40xxh}
SENT=${SAVE_BACKUP_SENT:-$HERE/.save-backup.sent}
LOCK=${TMPDIR:-/tmp}/save-backup.lock

say() { printf '[save-backup] %s\n' "$*"; }

[ -n "${PI_URL:-}" ] && [ -n "${PI_TOKEN:-}" ] || { say "PI_URL and PI_TOKEN aren't set in $CONF"; exit 1; }
PI_URL=${PI_URL%/}

if command -v curl >/dev/null 2>&1; then
	HTTP=curl
elif command -v wget >/dev/null 2>&1; then
	HTTP=wget
else
	say "needs curl or wget"; exit 1
fi

mkdir "$LOCK" 2>/dev/null || { say "already running"; exit 0; }
WORK=$(mktemp -d "${TMPDIR:-/tmp}/save-backup.XXXXXX") || { rmdir "$LOCK"; exit 1; }
trap 'rm -rf "$WORK"; rmdir "$LOCK" 2>/dev/null' EXIT
# stop on Ctrl-C or a shutdown's TERM (a trap that only cleans up would let the loop go on)
trap 'exit 1' INT TERM

# every byte as %XX, so any game name survives the trip in a header
urlencode() { printf '%s' "$1" | od -An -v -tx1 | tr -d ' \n' | sed 's/../%&/g'; }

# get URL -> stdout (empty on failure)
http_get() {
	if [ "$HTTP" = curl ]; then curl -fsS -m 5 "$1" 2>/dev/null
	else wget -q -T 5 -O - "$1" 2>/dev/null; fi
}

# post FILE PATH-HEADER -> the Pi's JSON answer on stdout; non-zero on failure
post_file() {
	if [ "$HTTP" = curl ]; then
		# no "Expect: 100-continue": the Pi never answers it, so curl would wait 1 s on every file over 1 MB
		curl -fsS -m 300 -X POST -H "Expect:" -H "X-Token: $PI_TOKEN" -H "X-Device: $DEVICE" \
			-H "X-Save-Path: $2" -H "Content-Type: application/octet-stream" \
			--data-binary "@$1" "$PI_URL/api/saves/upload"
	else
		wget -q -T 300 -O - --header="X-Token: $PI_TOKEN" --header="X-Device: $DEVICE" \
			--header="X-Save-Path: $2" --header="Content-Type: application/octet-stream" \
			--post-file="$1" "$PI_URL/api/saves/upload"
	fi
}

post_json() {
	if [ "$HTTP" = curl ]; then
		curl -fsS -m 30 -X POST -H "X-Token: $PI_TOKEN" -H "X-Device: $DEVICE" \
			-H "Content-Type: application/json" --data "$1" "$PI_URL/api/saves/done" >/dev/null
	else
		wget -q -T 30 -O /dev/null --header="X-Token: $PI_TOKEN" --header="X-Device: $DEVICE" \
			--header="Content-Type: application/json" --post-data="$1" "$PI_URL/api/saves/done"
	fi
}

# Wi-Fi can report "connected" a moment before the address works: wait up to 30 s for the Pi
tries=0
until [ "$(http_get "$PI_URL/health")" = ok ]; do
	tries=$((tries + 1))
	[ "$tries" -ge 6 ] && { say "the Pi at $PI_URL doesn't answer; trying next time"; exit 0; }
	sleep 5
done

touch "$SENT" 2>/dev/null
: >"$WORK/sent"
new=0; updated=0; same=0; failed=0

for kind in file state; do
	[ -d "$SAVE_ROOT/$kind" ] || continue
	find "$SAVE_ROOT/$kind" -type f ! -name '.*' >>"$WORK/list"
done
[ -f "$WORK/list" ] || { say "no saves under $SAVE_ROOT yet"; exit 0; }

while IFS= read -r f; do
	rel=${f#"$SAVE_ROOT"/}
	case "/$rel/" in */.*) continue ;; esac   # nothing inside hidden folders
	stamp=$(stat -c '%s:%Y' "$f" 2>/dev/null) || continue
	line=$(printf '%s\t%s' "$stamp" "$rel")
	if grep -qxF "$line" "$SENT" 2>/dev/null; then
		printf '%s\n' "$line" >>"$WORK/sent"
		continue
	fi
	if answer=$(post_file "$f" "$(urlencode "$rel")"); then
		case "$answer" in
			*'"new"'*) new=$((new + 1)) ;;
			*'"updated"'*) updated=$((updated + 1)) ;;
			*) same=$((same + 1)) ;;
		esac
		printf '%s\n' "$line" >>"$WORK/sent"
	else
		failed=$((failed + 1))
		say "couldn't send $rel"
	fi
done <"$WORK/list"

# remember only what the Pi has now; a failed file is tried again next time
cp "$WORK/sent" "$SENT.tmp" && mv "$SENT.tmp" "$SENT"

say "new $new, updated $updated, already on the Pi $same, failed $failed"
if [ $((new + updated + failed)) -gt 0 ]; then
	post_json "{\"new\": $new, \"updated\": $updated, \"same\": $same, \"failed\": $failed}" ||
		say "couldn't post the summary"
fi
[ "$failed" -eq 0 ]
