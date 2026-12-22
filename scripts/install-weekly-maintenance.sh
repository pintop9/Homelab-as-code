#!/usr/bin/env bash
# ==============================================================================
#  install-weekly-maintenance.sh: schedule scripts/pi-weekly-maintenance.sh in root's crontab,
#  run straight from this repo checkout (wherever it is), so a merge updates it too.
#
#  Usage (on the Pi, from the repo folder):
#      sudo bash scripts/install-weekly-maintenance.sh            install / repair
#      sudo bash scripts/install-weekly-maintenance.sh --dry-run  show what it would change
#
#  What it does:
#  - replaces any older pi-weekly-maintenance cron line (e.g. the old /opt/scripts copy)
#    with one that runs <repo>/scripts/pi-weekly-maintenance.sh; other cron lines are kept
#  - moves Telegram/email settings found in the old /opt/scripts copy to
#    /etc/default/pi-weekly-maintenance (root-only), then deletes the stale copies
#    /opt/scripts/pi-weekly-maintenance.sh and /opt/scripts/safe-update.sh
#  Env: CRON_SCHEDULE (default "0 3 * * 0", Sunday 03:00), OLD_SCRIPTS_DIR (default /opt/scripts),
#       SETTINGS_FILE (default /etc/default/pi-weekly-maintenance), LOG_DIR (default /opt/logs),
#       CRONTAB (default crontab)
# ==============================================================================
set -euo pipefail

DRY_RUN=false
for a in "$@"; do
  case "$a" in
    --dry-run) DRY_RUN=true ;;
    -h|--help) sed -n '2,18p' "$0"; exit 0 ;;
    *) echo "unknown option: $a"; exit 2 ;;
  esac
done
# (ALLOW_NON_ROOT=1 is for the tests, which point every path at a temp folder)
$DRY_RUN || [[ $EUID -eq 0 || "${ALLOW_NON_ROOT:-}" == 1 ]] || { echo "Run with sudo: sudo bash $0"; exit 1; }

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SCRIPT="$REPO/scripts/pi-weekly-maintenance.sh"
SCHEDULE="${CRON_SCHEDULE:-0 3 * * 0}"
OLD_DIR="${OLD_SCRIPTS_DIR:-/opt/scripts}"
SETTINGS="${SETTINGS_FILE:-/etc/default/pi-weekly-maintenance}"
LOG_DIR="${LOG_DIR:-/opt/logs}"
CRONTAB_CMD="${CRONTAB:-crontab}"

[[ -f "$SCRIPT" ]] || { echo "✘ $SCRIPT not found"; exit 1; }
# bash runs it, so the file's execute bit (lost on some copies) doesn't matter
JOB="$SCHEDULE /bin/bash $SCRIPT >> $LOG_DIR/weekly-maintenance.log 2>&1"

# 1) settings from the old copy: only real values, never the placeholders
if [[ -f "$OLD_DIR/pi-weekly-maintenance.sh" && ! -e "$SETTINGS" ]]; then
  kept=$(grep -E '^(ENABLE_TELEGRAM|TELEGRAM_BOT_TOKEN|TELEGRAM_CHAT_ID|ENABLE_EMAIL|EMAIL_TO)=' \
           "$OLD_DIR/pi-weekly-maintenance.sh" \
         | grep -vE '=("?)(YOUR_BOT_TOKEN|YOUR_CHAT_ID|admin@example\.com|false)?("?)$' || true)
  if [[ -n "$kept" ]]; then
    if $DRY_RUN; then
      echo "would move these settings to $SETTINGS: $(cut -d= -f1 <<<"$kept" | tr '\n' ' ')"
    else
      install -m 600 /dev/null "$SETTINGS"
      [[ $EUID -ne 0 ]] || chown root:root "$SETTINGS"
      { echo "# pi-weekly-maintenance settings (moved from $OLD_DIR by install-weekly-maintenance.sh)"
        echo "$kept"; } > "$SETTINGS"
      echo "✔ Kept your settings in $SETTINGS ($(cut -d= -f1 <<<"$kept" | tr '\n' ' '))"
    fi
  fi
fi

# 2) the cron line: drop every older maintenance line, add the repo one
current=$("$CRONTAB_CMD" -l 2>/dev/null || true)
others=$(grep -v 'pi-weekly-maintenance\.sh' <<<"$current" || true)
new=$( { [[ -n "$others" ]] && printf '%s\n' "$others"; printf '%s\n' "$JOB"; } )
if [[ "$new" == "$current" ]]; then
  echo "✔ Cron job already runs $SCRIPT"
elif $DRY_RUN; then
  echo "would set root's crontab maintenance line to: $JOB"
  grep 'pi-weekly-maintenance\.sh' <<<"$current" | sed 's/^/would remove: /' || true
else
  printf '%s\n' "$new" | "$CRONTAB_CMD" -
  echo "✔ Cron job: $JOB"
fi

# 3) the stale copies under /opt/scripts (the folder itself goes only if it's then empty)
for f in "$OLD_DIR/pi-weekly-maintenance.sh" "$OLD_DIR/safe-update.sh"; do
  [[ -e "$f" ]] || continue
  if $DRY_RUN; then echo "would delete $f"; else rm -f "$f"; echo "✔ Deleted the old copy $f"; fi
done
$DRY_RUN || rmdir "$OLD_DIR" 2>/dev/null || true
$DRY_RUN || install -d -m 755 "$LOG_DIR"
echo "Run it now: sudo bash $SCRIPT"
