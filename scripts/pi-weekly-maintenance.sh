#!/usr/bin/env bash
# ==============================================================================
#  🍓 Raspberry Pi — Weekly Maintenance Script
#  Version   : 2.0.0
#  Schedule  : Installed by scripts/install-weekly-maintenance.sh (also run by
#              pi-recovery-setup.sh), default every Sunday 03:00, in root's crontab:
#              0 3 * * 0  /bin/bash <repo>/scripts/pi-weekly-maintenance.sh >> /opt/logs/weekly-maintenance.log 2>&1
#              It runs straight from the repo checkout, so a merge updates it too (no copies).
#  Settings  : edit /etc/default/pi-weekly-maintenance (root-owned, optional), not this file:
#              a local edit here would block the auto-update. Any variable below can go there,
#              e.g. ENABLE_TELEGRAM=true, TELEGRAM_BOT_TOKEN=..., TELEGRAM_CHAT_ID=..., SAFE_UPDATE=yes
#
#  What this script does each run:
#    1.  System apt update + upgrade + autoremove
#    2.  Pull latest Docker images (all running containers + extra list)
#    3.  Re-deploy containers via docker compose (zero-downtime rolling update),
#        or, in safe mode, one container at a time with checks and rollback
#        (scripts/safe-update.sh; see SAFE_UPDATE below)
#    4.  Prune stopped containers (not the compose stack's own), old unused images and build cache, unused networks (volumes only
#        with PRUNE_VOLUMES); the space it freed goes into the Telegram message
#    5.  Check & remount any unmounted fstab drives
#    5b. SD card clean-up (scripts/sd_cleanup.py): old rotated logs and the GitHub runners' diagnostic
#        logs gzipped into /opt/logs/archive, apt download cache cleared, systemd journal trimmed,
#        pip caches and old crash reports deleted, the 3 biggest files reported (see SD_CLEANUP below)
#    6.  Rotate old log files
#    7.  Send a summary report (to syslog / optional email / optional Telegram)
# ==============================================================================

set -euo pipefail
IFS=$'\n\t'

# ──────────────────────────────────────────────────────────────────────────────
# CONFIGURATION  ← edit these values to match your environment
# ──────────────────────────────────────────────────────────────────────────────

# The repo this script lives in (it is run from the checkout, wherever that is).
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOGFILE="/opt/logs/weekly-maintenance.log"
REPORT_FILE="/opt/logs/last-maintenance-report.txt"
# The repo's docker-compose.yml is the whole stack (VPN + qBittorrent included).
# Old separate copies (/home/pi/docker, /home/pi/qbittorrent) must NOT be used:
# they'd bring back containers that fight the repo's ones over names and ports.
MAIN_COMPOSE_FILE="${MAIN_COMPOSE_FILE:-$REPO_DIR/docker-compose.yml}"
QBIT_COMPOSE_FILE=""   # merged into the main file
# kometa: long-running/scheduled job. pihole: pinned, updated only through scripts/pi-deploy.sh,
# which tests a new Pi-hole on spare ports before it goes live (a plain `up -d` here would skip that)
EXCLUDED_UPDATE_SERVICES=("kometa" "pihole")
# ── Safe mode for container updates (scripts/safe-update.sh in the repo): one container at
#    a time, least critical first and gluetun/cloudflared/pihole last; each one is checked
#    (running, healthcheck, ports, DNS through Pi-hole, VPN IP, tunnel) and a broken one is put
#    back on its old image, the run stops there, and you get a Telegram message.
#    SAFE_UPDATE=ask  (default) asks you when you run this script by hand (Enter or no answer in
#                     2 minutes = safe mode); the scheduled (cron) run has no one to ask: safe mode
#    SAFE_UPDATE=yes  always safe mode, the cron run too (or run this script with --safe)
#    SAFE_UPDATE=no   the old way (all at once), never ask (or --no-safe)
SAFE_UPDATE="${SAFE_UPDATE:-ask}"
# safe-update.sh sits next to this script in the repo
SAFE_UPDATE_SCRIPT="${SAFE_UPDATE_SCRIPT:-$REPO_DIR/scripts/safe-update.sh}"
LOG_MAX_LINES=2000          # Truncate log after this many lines
PRUNE_IMAGES=true           # Remove old/unused Docker images and build cache after update
PRUNE_IMAGE_MAX_AGE="168h" # Keep only images used in last N hours (7 days)
PRUNE_VOLUMES=false         # WARNING: enabling this removes unnamed volumes

# ── SD card clean-up (step 5b, scripts/sd_cleanup.py, which reads these from the settings file below):
#    SD_CLEANUP=on, LOG_ARCHIVE_DAYS=7, LOG_ARCHIVE_DIR=/opt/logs/archive, LOG_ARCHIVE_KEEP_DAYS=0
#    (0 = keep the archive forever), LOG_ARCHIVE_SOURCES="...", JOURNAL_MAX_SIZE=200M,
#    RUNNER_DIAG_DIRS="..." (the runners' _diag folders; off = none), SD_CACHES=on (pip caches,
#    crash reports older than 7 days), SD_BIG_FILES=on (report the 3 biggest files, never deletes).
#    See what it would do: sudo python3 <repo>/scripts/sd_cleanup.py --dry-run
SD_CLEANUP_SCRIPT="$REPO_DIR/scripts/sd_cleanup.py"
SD_LINE=""
DOCKER_LINE=""

# ── Optional: Email notification (requires mailutils / ssmtp installed)
ENABLE_EMAIL=false
EMAIL_TO="admin@example.com"

# ── Optional: Telegram notification (fill bot token + chat id)
ENABLE_TELEGRAM=false
TELEGRAM_BOT_TOKEN="YOUR_BOT_TOKEN"
TELEGRAM_CHAT_ID="YOUR_CHAT_ID"

# ── Extra Docker images to always keep up to date (beyond what Compose uses)
declare -a EXTRA_IMAGES=(
    # "alpine:latest"
    # "busybox:latest"
)

# ── Local settings (Telegram token, safe mode, ...) live outside the repo. Only a root-owned
#    file that no one else can write is read, because this script runs as root.
SETTINGS_FILE="${PI_MAINTENANCE_SETTINGS:-/etc/default/pi-weekly-maintenance}"
if [[ -f "$SETTINGS_FILE" ]]; then
    if [[ "$(stat -c '%u' "$SETTINGS_FILE")" == 0 && "$(stat -c '%A' "$SETTINGS_FILE" | cut -c6,9)" == "--" ]]; then
        # shellcheck disable=SC1090
        source "$SETTINGS_FILE"
    else
        echo "⚠ ignoring $SETTINGS_FILE: it must be owned by root and writable only by root" >&2
    fi
fi

for arg in "$@"; do
    case "$arg" in
        --safe)    SAFE_UPDATE=yes ;;
        --no-safe) SAFE_UPDATE=no ;;
        -h|--help) sed -n '2,20p' "$0"; echo "#  Options: --safe / --no-safe (safe container updates, see SAFE_UPDATE)"; exit 0 ;;
        *) echo "unknown option: $arg (use --safe or --no-safe)" >&2; exit 2 ;;
    esac
done

# ──────────────────────────────────────────────────────────────────────────────
# GLOBALS & HELPERS
# ──────────────────────────────────────────────────────────────────────────────
START_TIME=$(date +%s)
RUN_DATE=$(date '+%Y-%m-%d %H:%M:%S')
HOSTNAME=$(hostname)
ERRORS=0
WARNINGS=0
SUMMARY=()

RED='\033[0;31m'; YELLOW='\033[1;33m'; GREEN='\033[0;32m'
CYAN='\033[0;36m'; BOLD='\033[1m'; NC='\033[0m'

log()  {
    local ts; ts=$(date '+%H:%M:%S')
    echo -e "${CYAN}[${ts}]${NC} $*" | tee -a "$LOGFILE"
}
ok()   { echo -e "${GREEN}  ✔  $*${NC}"  | tee -a "$LOGFILE"; SUMMARY+=("✔  $*"); }
warn() { echo -e "${YELLOW}  ⚠  $*${NC}" | tee -a "$LOGFILE"; SUMMARY+=("⚠  $*"); WARNINGS=$((WARNINGS+1)); }
err()  { echo -e "${RED}  ✘  $*${NC}"   | tee -a "$LOGFILE"; SUMMARY+=("✘  $*"); ERRORS=$((ERRORS+1)); }

# Bytes used on the filesystem that holds $1 (empty when df can't tell)
used_bytes() { df -P -B1 "$1" 2>/dev/null | awk 'NR==2 {print $3}' || true; }
# 1234567 → "1.2 MB" (like sd_cleanup.py's sizes)
human_bytes() {
    awk -v b="$1" 'BEGIN { split("B KB MB GB", u, " "); i = 1
        while (b >= 1024 && i < 4) { b /= 1024; i++ }
        printf (i <= 2 ? "%.0f %s" : "%.1f %s"), b, u[i] }'
}
# Telegram's Markdown: _ * ` [ in plain text (paths) must be escaped, or the message is refused
md_escape() {
    local s=$1
    s=${s//_/\\_}; s=${s//\*/\\*}; s=${s//\`/\\\`}; s=${s//\[/\\[}
    printf '%s' "$s"
}

run_cmd() {
    if eval "$@" >> "$LOGFILE" 2>&1; then
        return 0
    else
        err "Command failed: $*"
        return 1
    fi
}

# ──────────────────────────────────────────────────────────────────────────────
# HEADER
# ──────────────────────────────────────────────────────────────────────────────
mkdir -p "$(dirname "$LOGFILE")"
echo ""                                                        | tee -a "$LOGFILE"
echo "══════════════════════════════════════════════════════" | tee -a "$LOGFILE"
echo "  🍓 Pi Weekly Maintenance — ${RUN_DATE}"               | tee -a "$LOGFILE"
echo "  Host: ${HOSTNAME}"                                    | tee -a "$LOGFILE"
echo "══════════════════════════════════════════════════════" | tee -a "$LOGFILE"

# ── Safe mode? Asked now, before the long apt step, so you can walk away after answering.
SAFE_MODE=false
case "$SAFE_UPDATE" in
    yes|true|1) SAFE_MODE=true ;;
    ask)
        if [[ -t 0 ]]; then
            echo ""
            echo "  Update containers in SAFE MODE? One at a time, each one checked, and a broken"
            echo "  one goes back to its old image (Pi-hole, Gluetun and cloudflared last)."
            answer=""
            read -r -t 120 -p "  Use safe mode? [Y/n] (Yes in 2 min) " answer || echo ""
            [[ "$answer" =~ ^[Nn] ]] || SAFE_MODE=true
        else
            SAFE_MODE=true   # cron: no one to ask
        fi ;;
esac
if $SAFE_MODE && [[ ! -f "$SAFE_UPDATE_SCRIPT" ]]; then
    SAFE_MODE=false
    warn "Safe mode asked for, but $SAFE_UPDATE_SCRIPT is missing (update the repo): using the normal update"
fi
$SAFE_MODE && log "Container updates: SAFE MODE (one at a time, checked, rollback)" \
           || log "Container updates: normal (all at once)"

# ──────────────────────────────────────────────────────────────────────────────
# STEP 1 — APT UPDATE & UPGRADE
# ──────────────────────────────────────────────────────────────────────────────
log "STEP 1 ▸ APT update + upgrade"

if run_cmd "apt-get update -y"; then
    UPGRADABLE=$(apt list --upgradable 2>/dev/null | grep -c upgradable || true)
    log "  Upgradable packages: ${UPGRADABLE}"
    run_cmd "apt-get upgrade -y"
    run_cmd "apt-get dist-upgrade -y"
    run_cmd "apt-get autoremove -y"
    run_cmd "apt-get autoclean -y"
    ok "APT: system packages updated (${UPGRADABLE} package(s) upgraded)"
else
    err "APT update failed — check network connectivity"
fi

# ──────────────────────────────────────────────────────────────────────────────
# STEP 2 — PULL DOCKER IMAGES
# ──────────────────────────────────────────────────────────────────────────────
log "STEP 2 ▸ Pulling Docker images"

if ! command -v docker &>/dev/null; then
    warn "Docker not installed — skipping image pull"
else
    IMAGES_UPDATED=0
    IMAGES_FAILED=0

    # ── 2a. Pull all images currently referenced in compose files
    COMPOSE_IMAGES=""
    for compose_file in "$MAIN_COMPOSE_FILE" "$QBIT_COMPOSE_FILE"; do
        [[ -n "$compose_file" ]] || continue
        if [[ -f "$compose_file" ]]; then
            log "  Extracting images from: $compose_file"
            file_images=$(grep -E '^\s+image:' "$compose_file" \
                | awk '{print $2}' \
                | sort -u || true)

            COMPOSE_IMAGES=$(printf "%s\n%s\n" "$COMPOSE_IMAGES" "$file_images" | sed '/^$/d' | sort -u)
        else
            warn "Compose file not found at $compose_file — skipping"
        fi
    done

    if $SAFE_MODE; then
        log "  Safe mode: compose images are pulled one service at a time in step 3"
    else
        while IFS= read -r image; do
            [[ -z "$image" ]] && continue
            log "  Pulling (compose): $image"
            if docker pull "$image" >> "$LOGFILE" 2>&1; then
                ok "Pulled: $image"
                IMAGES_UPDATED=$((IMAGES_UPDATED+1))
            else
                err "Failed to pull: $image"
                IMAGES_FAILED=$((IMAGES_FAILED+1))
            fi
        done <<< "$COMPOSE_IMAGES"
    fi

    # ── 2b. Pull extra standalone images
    for image in "${EXTRA_IMAGES[@]}"; do
        [[ -z "$image" ]] && continue
        log "  Pulling (extra): $image"
        if docker pull "$image" >> "$LOGFILE" 2>&1; then
            ok "Pulled: $image"
            IMAGES_UPDATED=$((IMAGES_UPDATED+1))
        else
            err "Failed to pull: $image"
            IMAGES_FAILED=$((IMAGES_FAILED+1))
        fi
    done

    # ── 2c. Pull all currently running container images (catch any outside compose)
    log "  Pulling images for running containers"
    RUNNING_IMAGES=$(docker ps --format '{{.Image}}' | sort -u || true)
    while IFS= read -r image; do
        [[ -z "$image" ]] && continue
        # Skip if already in our compose list (already pulled above)
        if ! echo "${COMPOSE_IMAGES:-}" | grep -qF "$image"; then
            log "  Pulling (running): $image"
            if docker pull "$image" >> "$LOGFILE" 2>&1; then
                ok "Pulled: $image"
                IMAGES_UPDATED=$((IMAGES_UPDATED+1))
            else
                warn "Could not pull: $image (may be a locally built image)"
            fi
        fi
    done <<< "$RUNNING_IMAGES"

    ok "Docker: ${IMAGES_UPDATED} image(s) updated, ${IMAGES_FAILED} failed"
fi

# ──────────────────────────────────────────────────────────────────────────────
# STEP 3 — REDEPLOY CONTAINERS VIA DOCKER COMPOSE
# ──────────────────────────────────────────────────────────────────────────────
log "STEP 3 ▸ Redeploying containers via docker compose"

if ! command -v docker &>/dev/null; then
    warn "Docker not installed — skipping container redeployment"
elif $SAFE_MODE; then
    log "  Safe mode: $SAFE_UPDATE_SCRIPT (excluded: ${EXCLUDED_UPDATE_SERVICES[*]:-none})"
    set +e
    PI_REPO_DIR="$(dirname "$MAIN_COMPOSE_FILE")" COMPOSE_FILE="$MAIN_COMPOSE_FILE" bash "$SAFE_UPDATE_SCRIPT" \
        --exclude "$(printf '%s ' "${EXCLUDED_UPDATE_SERVICES[@]}")" 2>&1 | tee -a "$LOGFILE"
    SAFE_RC=${PIPESTATUS[0]}
    set -e
    case "$SAFE_RC" in
        0) ok "Safe update: all updated containers passed their checks" ;;
        3) warn "Safe update: some images couldn't be pulled (registry or network), those containers were not updated" ;;
        1) err "Safe update: a container failed its checks and was rolled back; the rest were not updated (see the log above)" ;;
        *) err "Safe update: failed (exit $SAFE_RC), a container may be down — check $LOGFILE" ;;
    esac
else
    for compose_file in "$MAIN_COMPOSE_FILE" "$QBIT_COMPOSE_FILE"; do
        [[ -n "$compose_file" ]] || continue
        if [[ ! -f "$compose_file" ]]; then
            warn "Compose file not found at $compose_file — skipping"
            continue
        fi

        COMPOSE_DIR=$(dirname "$compose_file")
        mapfile -t ALL_SERVICES < <(docker compose -f "$compose_file" config --services 2>/dev/null || true)

        SERVICES_TO_UPDATE=()
        for svc in "${ALL_SERVICES[@]}"; do
            [[ -z "$svc" ]] && continue

            if [[ "$compose_file" == "$MAIN_COMPOSE_FILE" ]]; then
                skip=false
                for excluded in "${EXCLUDED_UPDATE_SERVICES[@]}"; do
                    if [[ "$svc" == "$excluded" ]]; then
                        skip=true
                        break
                    fi
                done
                if $skip; then
                    log "  Skipping auto-update for service: $svc"
                    continue
                fi
            fi

            SERVICES_TO_UPDATE+=("$svc")
        done

        if [[ ${#SERVICES_TO_UPDATE[@]} -eq 0 ]]; then
            warn "No services selected for update in $compose_file — skipping"
            continue
        fi

        # Only services with a running container (a parked qBittorrent, Kometa outside its hours stay off)
        mapfile -t RUNNING_SERVICES < <(docker compose -f "$compose_file" ps --services --status running 2>/dev/null || true)
        RUNNING_TO_UPDATE=()
        for svc in "${SERVICES_TO_UPDATE[@]}"; do
            for running in "${RUNNING_SERVICES[@]}"; do
                [[ "$svc" == "$running" ]] && { RUNNING_TO_UPDATE+=("$svc"); break; }
            done
        done
        SERVICES_TO_UPDATE=("${RUNNING_TO_UPDATE[@]}")
        if [[ ${#SERVICES_TO_UPDATE[@]} -eq 0 ]]; then
            warn "No running services to update in $compose_file — skipping"
            continue
        fi

        # IFS is newline+tab here: join with spaces so all services are arguments of one command
        SERVICE_LIST=$(IFS=' '; echo "${SERVICES_TO_UPDATE[*]}")

        # Pull latest images for selected services only
        log "  Running: docker compose pull ($compose_file) [services: $SERVICE_LIST]"
        if run_cmd "cd '$COMPOSE_DIR' && docker compose -f '$compose_file' pull $SERVICE_LIST"; then
            ok "Compose: images pulled ($compose_file)"
        else
            warn "Compose pull had errors for $compose_file (some images may be unavailable)"
        fi

        # Recreate only selected services (keeps excluded services untouched)
        log "  Running: docker compose up -d --remove-orphans ($compose_file) [services: $SERVICE_LIST]"
        if run_cmd "cd '$COMPOSE_DIR' && docker compose -f '$compose_file' up -d --remove-orphans $SERVICE_LIST"; then
            ok "Compose: selected services redeployed successfully ($compose_file)"
        else
            err "Compose: container redeployment failed for $compose_file — check $LOGFILE"
        fi

        # Show current container status
        CONTAINER_STATUS=$(docker compose -f "$compose_file" ps --format table 2>/dev/null || true)
        log "  Container status after redeployment ($compose_file):"
        echo "$CONTAINER_STATUS" | tee -a "$LOGFILE"
    done
fi

# ──────────────────────────────────────────────────────────────────────────────
# STEP 4 — DOCKER PRUNE (clean up dangling resources)
# ──────────────────────────────────────────────────────────────────────────────
log "STEP 4 ▸ Docker cleanup"

if command -v docker &>/dev/null; then
    # What the step frees, from the drive Docker keeps its data on (other writes meanwhile are noise)
    DOCKER_ROOT=$(docker info --format '{{.DockerRootDir}}' 2>/dev/null || true)
    [[ -d "$DOCKER_ROOT" ]] || DOCKER_ROOT=/var/lib/docker
    DOCKER_USED_BEFORE=$(used_bytes "$DOCKER_ROOT")
    DOCKER_PRUNED=("stopped containers")

    # Remove stopped containers, but not the stack's own (qBittorrent is parked, Kometa runs at night)
    # (docker ps has no "label!=" filter, only prune does: count the ones with an empty project label)
    STOPPED=$(docker ps -a --filter status=exited --filter status=created \
        --format '{{.Label "com.docker.compose.project"}}' | grep -c '^$' || true)
    if [[ "$STOPPED" -gt 0 ]]; then
        run_cmd "docker container prune -f --filter 'label!=com.docker.compose.project'"
        ok "Docker: removed $STOPPED stopped container(s)"
    else
        ok "Docker: no stopped containers to remove"
    fi

    # Remove old/unused images
    if $PRUNE_IMAGES; then
        run_cmd "docker image prune -a -f --filter 'until=${PRUNE_IMAGE_MAX_AGE}'"
        ok "Docker: pruned old/unused images (older than ${PRUNE_IMAGE_MAX_AGE})"
        # Build cache left by `docker build` / compose builds (unused for that long)
        if run_cmd "docker builder prune -f --filter 'until=${PRUNE_IMAGE_MAX_AGE}'"; then
            ok "Docker: pruned build cache (unused for ${PRUNE_IMAGE_MAX_AGE})"
        fi
        DOCKER_PRUNED+=("old images" "build cache")
    fi

    # Remove unused volumes (optional — disabled by default)
    if $PRUNE_VOLUMES; then
        warn "Pruning unused Docker volumes — this is irreversible!"
        run_cmd "docker volume prune -f"
        ok "Docker: unused volumes pruned"
        DOCKER_PRUNED+=("unused volumes")
    fi

    # Remove unused networks
    run_cmd "docker network prune -f"
    ok "Docker: unused networks pruned"

    # Disk usage summary
    DOCKER_DISK=$(docker system df 2>/dev/null | tail -n +2 | awk '{print $1, $4}' | paste -sd ', ' || true)
    ok "Docker disk usage: $DOCKER_DISK"

    DOCKER_USED_AFTER=$(used_bytes "$DOCKER_ROOT")
    if [[ "$DOCKER_USED_BEFORE" =~ ^[0-9]+$ && "$DOCKER_USED_AFTER" =~ ^[0-9]+$ ]]; then
        DOCKER_FREED=$(( DOCKER_USED_BEFORE > DOCKER_USED_AFTER ? DOCKER_USED_BEFORE - DOCKER_USED_AFTER : 0 ))
        DOCKER_LINE="Docker: freed $(human_bytes "$DOCKER_FREED") ($(IFS=,; echo "${DOCKER_PRUNED[*]}" | sed 's/,/, /g'))"
        ok "$DOCKER_LINE"
    fi
fi

# ──────────────────────────────────────────────────────────────────────────────
# STEP 5 — CHECK & REMOUNT FSTAB DRIVES
# ──────────────────────────────────────────────────────────────────────────────
log "STEP 5 ▸ Verifying drive mounts"

FSTAB_MOUNTS=$(grep -E '^UUID=' /etc/fstab | awk '{print $2}' || true)
REMOUNTED=0
MOUNT_ERRORS=0

while IFS= read -r mpoint; do
    [[ -z "$mpoint" || "$mpoint" == "none" ]] && continue
    if mountpoint -q "$mpoint" 2>/dev/null; then
        ok "Mounted OK: $mpoint"
    else
        warn "NOT mounted: $mpoint — attempting remount"
        if mount "$mpoint" >> "$LOGFILE" 2>&1; then
            ok "Remounted: $mpoint"
            REMOUNTED=$((REMOUNTED+1))
        else
            err "Failed to remount: $mpoint (check fstab / UUID)"
            MOUNT_ERRORS=$((MOUNT_ERRORS+1))
        fi
    fi
done <<< "$FSTAB_MOUNTS"

if [[ $MOUNT_ERRORS -eq 0 ]]; then
    ok "Drive mounts: all OK ($REMOUNTED remounted)"
fi

# ──────────────────────────────────────────────────────────────────────────────
# STEP 5b — SD CARD CLEAN-UP (before the disk report, so that shows the result)
# ──────────────────────────────────────────────────────────────────────────────
log "STEP 5b ▸ SD card clean-up (old logs → archive, apt cache, journal)"

if ! command -v python3 &>/dev/null; then
    warn "SD card clean-up skipped: python3 not installed"
elif [[ ! -f "$SD_CLEANUP_SCRIPT" ]]; then
    warn "SD card clean-up skipped: $SD_CLEANUP_SCRIPT is missing (update the repo)"
else
    set +e
    SD_OUT=$(PI_MAINTENANCE_SETTINGS="$SETTINGS_FILE" python3 "$SD_CLEANUP_SCRIPT" 2>&1)
    SD_RC=$?
    set -e
    echo "$SD_OUT" >> "$LOGFILE"
    SD_LINE=$(tail -n 1 <<<"$SD_OUT")
    if [[ $SD_RC -eq 0 ]]; then
        ok "$SD_LINE"
    else
        warn "SD card clean-up had problems (exit $SD_RC): $SD_LINE (details in $LOGFILE)"
        SD_LINE="SD card clean-up had problems, see the maintenance log"   # plain text for Telegram
    fi
fi

# ──────────────────────────────────────────────────────────────────────────────
# STEP 6 — DISK SPACE REPORT
# ──────────────────────────────────────────────────────────────────────────────
log "STEP 6 ▸ Disk space check"

DISK_WARNING_THRESHOLD=85   # Percent used before warning

while IFS= read -r line; do
    USAGE=$(echo "$line" | awk '{print $5}' | tr -d '%')
    MOUNT=$(echo "$line" | awk '{print $6}')
    if [[ "$USAGE" =~ ^[0-9]+$ ]]; then
        if [[ "$USAGE" -ge "$DISK_WARNING_THRESHOLD" ]]; then
            warn "⚠ Disk ${MOUNT} is ${USAGE}% full!"
        else
            ok "Disk ${MOUNT}: ${USAGE}% used"
        fi
    fi
done < <(df -h --output=pcent,target | tail -n +2)

# ──────────────────────────────────────────────────────────────────────────────
# STEP 7 — LOG ROTATION
# ──────────────────────────────────────────────────────────────────────────────
log "STEP 7 ▸ Log rotation"

CURRENT_LINES=$(wc -l < "$LOGFILE" 2>/dev/null || echo "0")
if [[ "$CURRENT_LINES" -gt "$LOG_MAX_LINES" ]]; then
    ARCHIVE="/opt/logs/weekly-maintenance-$(date +%Y%m%d).log"
    mv "$LOGFILE" "$ARCHIVE"
    gzip -f "$ARCHIVE" && ok "Log archived: ${ARCHIVE}.gz"
    touch "$LOGFILE"
    # Keep only last 5 archives
    ls -t /opt/logs/weekly-maintenance-*.log.gz 2>/dev/null | tail -n +6 | xargs rm -f
    ok "Log rotated (was ${CURRENT_LINES} lines)"
else
    ok "Log rotation not needed (${CURRENT_LINES}/${LOG_MAX_LINES} lines)"
fi

# ──────────────────────────────────────────────────────────────────────────────
# STEP 8 — BUILD SUMMARY REPORT
# ──────────────────────────────────────────────────────────────────────────────
END_TIME=$(date +%s)
DURATION=$((END_TIME - START_TIME))
DURATION_FMT=$(printf '%dm %ds' $((DURATION/60)) $((DURATION%60)))

{
    echo "══════════════════════════════════════════════════════"
    echo "  🍓 Maintenance Report — ${RUN_DATE}"
    echo "  Host     : ${HOSTNAME}"
    echo "  Duration : ${DURATION_FMT}"
    echo "  Errors   : ${ERRORS}"
    echo "  Warnings : ${WARNINGS}"
    echo "══════════════════════════════════════════════════════"
    echo ""
    for line in "${SUMMARY[@]}"; do
        echo "  $line"
    done
    echo ""
    echo "── System Info ───────────────────────────────────────"
    echo "  Uptime   : $(uptime -p)"
    echo "  Load avg : $(cat /proc/loadavg | awk '{print $1,$2,$3}')"
    echo "  Memory   : $(free -h | awk '/^Mem/ {print $3 " used / " $2 " total"}')"
    echo "  Temp     : $(vcgencmd measure_temp 2>/dev/null || echo "N/A")"
    echo ""
    echo "── Docker Containers ─────────────────────────────────"
    docker ps --format "  {{.Names}}\t{{.Status}}\t{{.Image}}" 2>/dev/null || echo "  Docker not available"
    echo ""
    echo "── Disk Usage ────────────────────────────────────────"
    df -h --output=source,size,used,avail,pcent,target \
        | grep -v tmpfs | grep -v udev | head -20
    echo "══════════════════════════════════════════════════════"
} | tee "$REPORT_FILE" | tee -a "$LOGFILE"

# ──────────────────────────────────────────────────────────────────────────────
# STEP 9 — OPTIONAL NOTIFICATIONS
# ──────────────────────────────────────────────────────────────────────────────

REPORT_TEXT=$(cat "$REPORT_FILE")
STATUS_EMOJI="✅"
[[ $WARNINGS -gt 0 ]] && STATUS_EMOJI="⚠️"
[[ $ERRORS -gt 0 ]]   && STATUS_EMOJI="❌"

# ── Email notification
if $ENABLE_EMAIL && command -v mail &>/dev/null; then
    echo "$REPORT_TEXT" | mail -s "${STATUS_EMOJI} Pi Maintenance Report — ${RUN_DATE} (${ERRORS} errors)" "$EMAIL_TO" \
        && log "  Email report sent to $EMAIL_TO" \
        || warn "  Email notification failed"
fi

# ── Telegram notification
if $ENABLE_TELEGRAM && [[ -n "$TELEGRAM_BOT_TOKEN" && "$TELEGRAM_BOT_TOKEN" != "YOUR_BOT_TOKEN" ]]; then
    SHORT_REPORT="${STATUS_EMOJI} *Pi Maintenance — ${RUN_DATE}*
Host: \`${HOSTNAME}\`
Duration: ${DURATION_FMT}
Errors: ${ERRORS} | Warnings: ${WARNINGS}
Temp: $(vcgencmd measure_temp 2>/dev/null || echo 'N/A')
Uptime: $(uptime -p)${DOCKER_LINE:+
$(md_escape "$DOCKER_LINE")}${SD_LINE:+
$(md_escape "$SD_LINE")}"

    curl -s -m 20 -X POST \
        "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
        -d chat_id="${TELEGRAM_CHAT_ID}" \
        -d parse_mode="Markdown" \
        --data-urlencode text="${SHORT_REPORT}" >> "$LOGFILE" 2>&1 \
        && log "  Telegram notification sent" \
        || warn "  Telegram notification failed"
fi

# ──────────────────────────────────────────────────────────────────────────────
# EXIT
# ──────────────────────────────────────────────────────────────────────────────
if [[ $ERRORS -gt 0 ]]; then
    log "Maintenance completed with ${ERRORS} ERROR(S) — review log: $LOGFILE"
    exit 1
else
    log "Maintenance completed successfully in ${DURATION_FMT}"
    exit 0
fi
