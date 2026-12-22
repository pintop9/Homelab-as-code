#!/usr/bin/env bash
# ==============================================================================
#  install-service.sh — run gsbot as a service that starts whatever state the
#  drives are in. Telling you that a drive is missing is the bot's job, so a
#  missing drive must never keep it (or Docker) from starting.
#
#  Usage (on the Pi):  sudo bash scripts/gsbot/install-service.sh [--fix-fstab]
#
#  1. /etc/systemd/system/gsbot.service: no dependency on drives, Docker or the
#     VPN; restarts by itself (every 10 s, forever) if it ever stops. The old unit
#     is kept as gsbot.service.bak.<date>; gsbot.service.d drop-ins that make it
#     wait for drives are disabled (renamed *.disabled).
#  2. Docker: the "wait for the storage pools" rule (from fix-plex-mergerfs.sh)
#     becomes soft. Docker still starts AFTER the pools when they're there, but
#     also starts when one is missing (before: no Docker at all, so no Pi-hole,
#     no VPN, nothing).
#  3. /etc/fstab: drives without "nofail" can stop the whole Pi from booting when
#     they're unplugged. Listed as a warning; --fix-fstab adds nofail (backup
#     first, and put back if the result doesn't check out).
#
#  It doesn't restart the bot. Afterwards: sudo systemctl restart gsbot
# ==============================================================================
set -euo pipefail

[[ $EUID -eq 0 ]] || { echo "Run with sudo: sudo bash $0"; exit 1; }
FIX_FSTAB=false
for a in "$@"; do
  case "$a" in
    --fix-fstab) FIX_FSTAB=true ;;
    -h|--help) sed -n '2,24p' "$0"; exit 0 ;;
    *) echo "unknown option: $a"; exit 2 ;;
  esac
done

BOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
USER_NAME="$(stat -c %U "$BOT")"
PY="$BOT/venv/bin/python"; [[ -x "$PY" ]] || PY="$(command -v python3)"
UNIT=/etc/systemd/system/gsbot.service
DOCKER_DROPIN=/etc/systemd/system/docker.service.d/10-wait-for-storage-pools.conf
STAMP=$(date +%Y%m%d_%H%M%S)
[[ "$USER_NAME" != "root" ]] || { echo "✘ $BOT belongs to root; it should belong to your normal user."; exit 1; }

# ------------------------------------------------------------------ 1) the bot
echo "▸ bot folder: $BOT   user: $USER_NAME   python: $PY"
if ! sudo -u "$USER_NAME" "$PY" -c "import telegram" 2>/dev/null; then
  echo "✘ $PY can't load python-telegram-bot. Create the venv first (scripts/gsbot/README.md → 1)):"
  echo "    cd $BOT && python3 -m venv venv && venv/bin/pip install \"python-telegram-bot[job-queue]\""
  exit 1
fi
if [[ -f "$UNIT" ]] && ! grep -qF "$BOT" "$UNIT"; then
  echo "⚠ the current gsbot.service runs the bot from somewhere else:"
  grep -E '^(ExecStart|WorkingDirectory)=' "$UNIT" | sed 's/^/    /'
  echo "  After this it runs from $BOT (its .env and state files are used)."
  read -r -p "  Continue? [y/N] " ans
  [[ "$ans" =~ ^[Yy] ]] || { echo "Nothing changed."; exit 1; }
fi
if [[ -f "$UNIT" ]]; then
  cp "$UNIT" "$UNIT.bak.$STAMP"
  echo "▸ old unit saved as $UNIT.bak.$STAMP"
  grep -E '^(Requires|RequiresMountsFor|BindsTo|After|Wants|ExecStart|User)=' "$UNIT" | sed 's/^/    was: /' || true
fi
GROUPS_LINE=""
getent group docker >/dev/null && GROUPS_LINE="SupplementaryGroups=docker"
cat > "$UNIT" <<EOF
[Unit]
Description=gsbot Telegram bot (monitoring, alerts, downloads)
# Starts no matter what: no drives, no Docker, no VPN. Telling you about those is its job.
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
Type=simple
User=$USER_NAME
$GROUPS_LINE
WorkingDirectory=$BOT
# gsbot2.py reads .env itself (also after /fix → Restart)
ExecStart=$PY $BOT/gsbot2.py
Environment=PYTHONUNBUFFERED=1
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF
echo "✔ $UNIT written"

DROPDIR=/etc/systemd/system/gsbot.service.d
if [[ -d "$DROPDIR" ]]; then
  for f in "$DROPDIR"/*.conf; do
    [[ -e "$f" ]] || continue
    if grep -qE '^(Requires|RequiresMountsFor|BindsTo|Requisite|ConditionPathIsMountPoint|AssertPathIsMountPoint)=' "$f" \
       || grep -qE '^After=.*\.mount' "$f"; then
      mv "$f" "$f.disabled"
      echo "✔ disabled $f (it made the bot wait for drives/services)"
    fi
  done
fi

# ------------------------------------------------------------------ 2) docker
if [[ -f "$DOCKER_DROPIN" ]] && grep -q '^RequiresMountsFor=' "$DOCKER_DROPIN"; then
  cp "$DOCKER_DROPIN" "$DOCKER_DROPIN.bak.$STAMP"
  POOLS=$(sed -n 's/^RequiresMountsFor=//p' "$DOCKER_DROPIN" | head -1)
  UNITS=""
  for p in $POOLS; do UNITS+=" $(systemd-escape --path --suffix=mount "$p")"; done
  cat > "$DOCKER_DROPIN" <<EOF
# Start Docker AFTER the mergerfs pools when they mount, but don't need them:
# a missing drive must not stop Pi-hole, the VPN and the rest.
# (written by scripts/gsbot/install-service.sh, was RequiresMountsFor=$POOLS)
[Unit]
Wants=$UNITS
After=$UNITS remote-fs.target local-fs.target
EOF
  echo "✔ Docker now waits for the pools but starts without them ($DOCKER_DROPIN, backup .bak.$STAMP)"
else
  echo "✔ Docker doesn't require the pools (nothing to change)"
fi

# ------------------------------------------------------------------ 3) fstab
echo "▸ /etc/fstab: drives that could stop the Pi from booting when they're missing"
MISSING_NOFAIL=$(awk '$1 !~ /^#/ && NF >= 4 && ($2 ~ /^\/(mnt|storage|media)\//) && $4 !~ /(^|,)nofail(,|$)/ {print $2}' /etc/fstab)
if [[ -z "$MISSING_NOFAIL" ]]; then
  echo "✔ every drive in /etc/fstab has nofail"
elif $FIX_FSTAB; then
  cp /etc/fstab "/etc/fstab.bak.$STAMP"
  awk 'BEGIN{OFS="\t"} $1 !~ /^#/ && NF >= 4 && ($2 ~ /^\/(mnt|storage|media)\//) && $4 !~ /(^|,)nofail(,|$)/ {$4=$4",nofail"} {print}' \
    /etc/fstab > /etc/fstab.new
  if findmnt --verify --tab-file /etc/fstab.new >/dev/null 2>&1 || ! findmnt --verify --tab-file /etc/fstab >/dev/null 2>&1; then
    mv /etc/fstab.new /etc/fstab
    systemctl daemon-reload
    echo "✔ added nofail to:"; echo "$MISSING_NOFAIL" | sed 's/^/    /'
    echo "  (backup: /etc/fstab.bak.$STAMP)"
  else
    rm -f /etc/fstab.new
    echo "✘ the changed fstab didn't check out; nothing changed. Add nofail by hand to:"
    echo "$MISSING_NOFAIL" | sed 's/^/    /'
  fi
else
  echo "⚠ no nofail (if one of these is unplugged, the Pi may hang at boot and the bot never starts):"
  echo "$MISSING_NOFAIL" | sed 's/^/    /'
  echo "  Fix: sudo bash $0 --fix-fstab"
fi

# ------------------------------------------------------------------ apply
systemctl daemon-reload
systemctl enable gsbot >/dev/null 2>&1 && echo "✔ gsbot starts at boot"
echo
echo "Now restart the bot (from a terminal, not from /claude):  sudo systemctl restart gsbot"
echo "Check:  systemctl status gsbot --no-pager   ·   journalctl -u gsbot -n 30 --no-pager"
