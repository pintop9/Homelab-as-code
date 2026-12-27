#!/usr/bin/env bash
# ==============================================================================
#  🍓 Raspberry Pi — Full Recovery & Setup Script
#  Version   : 2.0.0
#  Author    : Generated Recovery Tool
#  Purpose   : First-boot provisioning after a fresh SD card flash.
#              Configures folders, fstab, mounts, installs software,
#              deploys Docker containers, and registers cron jobs.
# ==============================================================================
# Usage:
#   sudo bash pi-recovery-setup.sh [--dry-run] [--skip-docker] [--skip-updates]
#
# Options:
#   --dry-run        Print every action without executing it
#   --skip-docker    Skip Docker & docker-compose installation/deployment
#   --skip-updates   Skip apt update/upgrade step
# ==============================================================================

set -euo pipefail
IFS=$'\n\t'

# ──────────────────────────────────────────────────────────────────────────────
# 0.  GLOBALS & COLOUR HELPERS
# ──────────────────────────────────────────────────────────────────────────────
SCRIPT_VERSION="2.0.0"
LOGFILE="/var/log/pi-recovery-setup.log"
DRY_RUN=false
SKIP_DOCKER=false
SKIP_UPDATES=false
ERRORS=0

# Colours
RED='\033[0;31m'; YELLOW='\033[1;33m'; GREEN='\033[0;32m'
CYAN='\033[0;36m'; BOLD='\033[1m'; NC='\033[0m'

log()   { echo -e "${CYAN}[$(date '+%H:%M:%S')]${NC} $*" | tee -a "$LOGFILE"; }
ok()    { echo -e "${GREEN}  ✔  $*${NC}"  | tee -a "$LOGFILE"; }
warn()  { echo -e "${YELLOW}  ⚠  $*${NC}" | tee -a "$LOGFILE"; }
err()   { echo -e "${RED}  ✘  $*${NC}"   | tee -a "$LOGFILE"; ERRORS=$((ERRORS+1)); }
run()   {
    if $DRY_RUN; then
        echo -e "${YELLOW}  [DRY-RUN]${NC} $*" | tee -a "$LOGFILE"
    else
        eval "$@" >> "$LOGFILE" 2>&1 || { err "Command failed: $*"; return 1; }
    fi
}

# ──────────────────────────────────────────────────────────────────────────────
# 1.  ARGUMENT PARSING
# ──────────────────────────────────────────────────────────────────────────────
for arg in "$@"; do
    case $arg in
        --dry-run)       DRY_RUN=true      ;;
        --skip-docker)   SKIP_DOCKER=true  ;;
        --skip-updates)  SKIP_UPDATES=true ;;
        *)  warn "Unknown argument: $arg"  ;;
    esac
done

# ──────────────────────────────────────────────────────────────────────────────
# 2.  ROOT CHECK
# ──────────────────────────────────────────────────────────────────────────────
if [[ $EUID -ne 0 ]]; then
    echo -e "${RED}This script must be run as root (sudo).${NC}"
    exit 1
fi

# ──────────────────────────────────────────────────────────────────────────────
# 3.  USER-EDITABLE CONFIGURATION  ← edit this section before first run
# ──────────────────────────────────────────────────────────────────────────────

# ── 3a. System user that owns data directories (usually 'pi' or your username)
DATA_USER="admin"
DATA_GROUP="admin"

# ── 3a2. External AI server (Ollama running on separate machine)
AI_SERVER_IP="192.168.1.149"
AI_SERVER_PORT="11434"
AI_SERVER_URL="http://${AI_SERVER_IP}:${AI_SERVER_PORT}"

# ── 3b. Base mount points and drive labels/UUIDs
#   Format: "UUID|MOUNT_POINT|FSTYPE|MOUNT_OPTIONS"
#
#   NTFS notes:
#     - Using 'ntfs3' (kernel 5.15+ built-in) instead of 'ntfs-3g' (FUSE)
#     - 'ntfs-3g' causes "unsupported by kernel" warnings on current Pi OS
#     - x-systemd.automount = mount on first access, not at boot (avoids
#       "unreachable on boot" errors when drives aren't ready yet)
#     - Mount points match docker-compose.yml volume paths exactly
#   uid=1000,gid=1000 = admin user. Verify with: id admin
declare -a DRIVE_ENTRIES=(
    # sda2 — HDD Drive (main data partition)
    "BA4874F04874ACAF|/mnt/HDD|ntfs3|defaults,noatime,nofail,uid=1000,gid=1000,umask=0022,x-systemd.automount"

    # sdb2 — Crucial SSD
    "98363F94363F727C|/mnt/Crucial_SSD|ntfs3|defaults,noatime,nofail,uid=1000,gid=1000,umask=0022,x-systemd.automount"

    # sdc3 — extra partition 1 (DualSSD or Samsung_SSD — verify label with lsblk)
    "590272EC6A07A099|/mnt/DualSSD|ntfs3|defaults,noatime,nofail,uid=1000,gid=1000,umask=0022,x-systemd.automount"

    # sdc4 — extra partition 2
    "BCF466EAF466A5FC|/mnt/Samsung_SSD|ntfs3|defaults,noatime,nofail,uid=1000,gid=1000,umask=0022,x-systemd.automount"

    # sda1 — smaller HDD partition (uncomment if needed)
    # "7AA863F0A863A8F9|/mnt/HDD2|ntfs3|defaults,noatime,nofail,uid=1000,gid=1000,umask=0022,x-systemd.automount"
)

# ── 3c. Application / data folders to create
declare -a APP_DIRS=(
    "/home/${DATA_USER}/docker"
    # Mount point directories (created before drives are mounted)
    "/mnt/HDD"
    "/mnt/DualSSD"
    "/mnt/Samsung_SSD"
    "/mnt/Crucial_SSD"
    # appdata folders for each container
    "/mnt/HDD/appdata/jackett/data"
    "/mnt/HDD/appdata/jackett/blob"
    "/mnt/HDD/appdata/plex"
    "/mnt/HDD/appdata/bazarr/config"
    "/mnt/HDD/appdata/sonarr/config"
    "/mnt/HDD/appdata/radarr/config"
    "/mnt/HDD/appdata/kometa"
    # Download & media folders
    "/mnt/HDD/downloads"
    "/storage"
    "/storage/movies"
    "/storage/shows"
    # Python venv base directory
    "/home/${DATA_USER}/venv"
    # Logs (the scripts themselves run from the repo checkout)
    "/opt/logs"
)

# ── 3d. APT packages to install
# ── Python version — auto-detected from system default (python3)
#     Raspberry Pi OS Trixie (Debian 13) ships python3.12 by default
#     Override only if you need a specific version
PYTHON_VERSION="python3"   # already installed on Trixie as Python 3.13.5

declare -a APT_PACKAGES=(
    # ── Core utilities
    "curl"
    "wget"
    "git"
    "vim"
    "htop"
    "net-tools"
    "tmux"
    "unzip"
    "jq"
    "rsync"
    # ── Filesystem / drive support
    "nfs-common"
    "ntfs-3g"                  # NTFS FUSE fallback
    "mergerfs"                 # Union the mounted data drives for media paths
    # exfat-progs not available on Trixie — skipped safely by apt-cache check
    # ── Python prerequisites (must be installed BEFORE venv creation)
    "python3"
    "python3-pip"
    "python3-dev"              # headers needed by some pip packages
    "python3-venv"             # venv support for system python3 (3.13.5 on Trixie)
    "python3-setuptools"       # base build tooling
    "python3-wheel"            # faster pip installs
    "build-essential"          # gcc/make — required by some pip packages
    "libssl-dev"               # needed by cryptography / telegram-bot
    "libffi-dev"               # needed by cffi / cryptography
    # ── Network & services
    "ufw"                      # firewall — installed here so Step 10 can use it
    "avahi-daemon"
    "samba"
    "samba-common-bin"
    "fail2ban"
    # Add more packages as needed
)

# ── 3e. Docker images to pull (image:tag format)
declare -a DOCKER_IMAGES=(
    "ghcr.io/flaresolverr/flaresolverr:latest"
    "lscr.io/linuxserver/jackett:latest"
    "linuxserver/plex:latest"
    "lscr.io/linuxserver/bazarr:latest"
    "lscr.io/linuxserver/sonarr:latest"
    "lscr.io/linuxserver/radarr:latest"
    "lscr.io/linuxserver/kometa:latest"
    # Add or remove images as needed
)

# ── 3f. Path to docker-compose.yml (will be created if absent)
COMPOSE_DIR="/home/${DATA_USER}/docker"
COMPOSE_FILE="${COMPOSE_DIR}/docker-compose.yml"

# ── 3g. Weekly maintenance schedule (cron runs scripts/pi-weekly-maintenance.sh from the repo)
CRON_SCHEDULE="0 3 * * 0"   # Every Sunday at 03:00

# ── 3h. The Pi's clock: the bot, the timers and cron all go by it (a zone name, so summer time follows by itself)
TIMEZONE="Etc/UTC"

# ──────────────────────────────────────────────────────────────────────────────
# 4.  BANNER
# ──────────────────────────────────────────────────────────────────────────────
clear
echo -e "${BOLD}${CYAN}"
cat << 'BANNER'
  ____  __ ____                                  
 |  _ \|  _  _ \ ___  ___ _____   _____ _ __ _   _ 
 | |_) | | | |_) / _ \/ __/ _ \ \ / / _ \ '__| | | |
 |  _ <| | |  _ <  __/ (_| (_) \ V /  __/ |  | |_| |
 |_| \_\_| |_| \_\___|\___\___/ \_/ \___|_|   \__, |
                                                |___/ 
       🍓 Raspberry Pi — Recovery & Setup Script v2.0
BANNER
echo -e "${NC}"
echo -e "${BOLD}Log file:${NC} ${LOGFILE}"
echo -e "${BOLD}Dry run :${NC} ${DRY_RUN}"
echo -e "${BOLD}Date    :${NC} $(date)"
echo "────────────────────────────────────────────────────────────"

# ──────────────────────────────────────────────────────────────────────────────
# 5.  STEP 1 — SYSTEM UPDATE & UPGRADE
# ──────────────────────────────────────────────────────────────────────────────
log "STEP 1 ▸ System update & upgrade"

run "timedatectl set-timezone $TIMEZONE" && ok "Time zone: $TIMEZONE"

if ! $SKIP_UPDATES; then
    run "apt-get update -y"
    run "apt-get upgrade -y"
    run "apt-get autoremove -y"
    ok "System packages updated"
else
    warn "Skipping system updates (--skip-updates)"
fi

# ──────────────────────────────────────────────────────────────────────────────
# 6.  STEP 2 — INSTALL APT PACKAGES
# ──────────────────────────────────────────────────────────────────────────────
log "STEP 2 ▸ Installing required APT packages"

for pkg in "${APT_PACKAGES[@]}"; do
    if dpkg -l "$pkg" &>/dev/null 2>&1; then
        ok "Already installed: $pkg"
    elif apt-cache show "$pkg" &>/dev/null 2>&1; then
        log "  Installing: $pkg"
        run "apt-get install -y $pkg"
        ok "Installed: $pkg"
    else
        warn "Package not found in apt cache, skipping: $pkg (may have been renamed or unavailable)"
    fi
done

# ──────────────────────────────────────────────────────────────────────────────
# 7.  STEP 3 — CREATE DIRECTORY STRUCTURE
# ──────────────────────────────────────────────────────────────────────────────
log "STEP 3 ▸ Creating application directories"

for dir in "${APP_DIRS[@]}"; do
    if [[ -d "$dir" ]]; then
        ok "Directory exists: $dir"
    else
        run "mkdir -p '$dir'"
        run "chown ${DATA_USER}:${DATA_GROUP} '$dir'"
        ok "Created: $dir"
    fi
done

run "chmod 755 /opt/logs"
ok "Script directories configured"

# ──────────────────────────────────────────────────────────────────────────────
# 8.  STEP 4 — CONFIGURE /etc/fstab WITH UUID-BASED MOUNTS
# ──────────────────────────────────────────────────────────────────────────────
log "STEP 4 ▸ Configuring /etc/fstab"

# Backup existing fstab
if [[ -f /etc/fstab ]]; then
    run "cp /etc/fstab /etc/fstab.bak.$(date +%Y%m%d_%H%M%S)"
    ok "fstab backed up"
fi

FSTAB_MARKER="# ── Pi Recovery Script Managed Entries ──"

# Select the NTFS driver before writing fstab so reboot uses the same driver
# as the initial mount. ntfs-3g is installed as the persistent fallback.
if grep -q 'ntfs3' /proc/filesystems 2>/dev/null; then
    NTFS_DRIVER="ntfs3"
elif ! $DRY_RUN && command -v modprobe &>/dev/null && modprobe ntfs3 2>/dev/null \
        && grep -q 'ntfs3' /proc/filesystems 2>/dev/null; then
    NTFS_DRIVER="ntfs3"
else
    NTFS_DRIVER="ntfs-3g"
fi
log "  NTFS driver selected for fstab and mounts: $NTFS_DRIVER"

# The media pool unions the roots of the configured data drives. Each
# underlying drive gets movies/ and shows/ directories after it is mounted.
MERGERFS_SOURCES=""
MERGERFS_REQUIRED_UNITS=""
for entry in "${DRIVE_ENTRIES[@]}"; do
    IFS='|' read -r uuid mpoint fstype opts <<< "$entry"
    [[ -n "$MERGERFS_SOURCES" ]] && MERGERFS_SOURCES+=":"
    MERGERFS_SOURCES+="$mpoint"
    unit=$(systemd-escape --path --suffix=mount "$mpoint")
    MERGERFS_REQUIRED_UNITS+=" $unit"
done
MERGERFS_OPTIONS="defaults,allow_other,use_ino,category.create=mfs,moveonenospc=true,x-systemd.automount,nofail"

# Remove any previously managed entries to avoid duplicates
if grep -q "$FSTAB_MARKER" /etc/fstab 2>/dev/null; then
    warn "Removing old managed fstab entries"
    if ! $DRY_RUN; then
        sed -i "/$FSTAB_MARKER/,/# ── End Managed Entries ──/d" /etc/fstab
    fi
fi

# Append new entries
if ! $DRY_RUN; then
    {
        echo ""
        echo "$FSTAB_MARKER"
        echo "# Generated: $(date)"
        echo "# WARNING: Do not manually edit between these markers."
        echo "#"
        echo "# <UUID>                                  <mount>        <type>  <options>              0  2"
        for entry in "${DRIVE_ENTRIES[@]}"; do
            IFS='|' read -r uuid mpoint fstype opts <<< "$entry"
            if [[ "$fstype" == "ntfs3" || "$fstype" == "ntfs-3g" ]]; then
                fstype="$NTFS_DRIVER"
            fi
            printf "UUID=%-38s %-20s %-8s %s 0  2\n" \
                "$uuid" "$mpoint" "$fstype" "$opts"
        done
        printf "%s\t/storage\tfuse.mergerfs\t%s\t0 0\n" "$MERGERFS_SOURCES" "$MERGERFS_OPTIONS"
        echo "# ── End Managed Entries ──"
    } >> /etc/fstab
fi

# The mergerfs mount must not activate until every configured drive is mounted.
# A drop-in is more explicit and reliable than relying on repeated fstab
# x-systemd.requires options, and prevents writes into the bare /storage folder
# if a disk is missing after reboot.
STORAGE_MOUNT_DROPIN_DIR="/etc/systemd/system/storage.mount.d"
if ! $DRY_RUN; then
    mkdir -p "$STORAGE_MOUNT_DROPIN_DIR"
    cat > "$STORAGE_MOUNT_DROPIN_DIR/10-drive-dependencies.conf" <<EOF
[Unit]
Requires=${MERGERFS_REQUIRED_UNITS}
After=${MERGERFS_REQUIRED_UNITS}
EOF
else
    log "  [DRY-RUN] Would require these drive mounts before storage.mount:${MERGERFS_REQUIRED_UNITS}"
fi

ok "fstab updated with ${#DRIVE_ENTRIES[@]} drive(s) and mergerfs pool"

# Validate fstab syntax
if ! $DRY_RUN; then
    if findmnt --verify --fstab 2>/dev/null; then
        ok "fstab syntax validated"
    else
        warn "fstab validation reported warnings (check /etc/fstab manually)"
    fi
fi

# ──────────────────────────────────────────────────────────────────────────────
# 9.  STEP 5 — MOUNT DRIVES
# ──────────────────────────────────────────────────────────────────────────────
log "STEP 5 ▸ Mounting drives"

MOUNT_FAILURES=()

# NTFS_DRIVER was selected before fstab was generated.
for entry in "${DRIVE_ENTRIES[@]}"; do
    IFS='|' read -r uuid mpoint fstype opts <<< "$entry"

    # Swap ntfs3 for actual available driver
    if [[ "$fstype" == "ntfs3" || "$fstype" == "ntfs-3g" ]]; then
        fstype="$NTFS_DRIVER"
    fi

    # Strip x-systemd.automount from opts when mounting manually —
    # it’s an fstab-only directive and causes mount errors when run directly
    opts=$(echo "$opts" | sed 's/,x-systemd\.automount//g; s/x-systemd\.automount,//g; s/x-systemd\.automount//g')

    # Create mount point if missing
    run "mkdir -p '$mpoint'"

    # Check if UUID device actually exists on this system
    if ! $DRY_RUN; then
        DEVICE=$(blkid -U "$uuid" 2>/dev/null || true)
        if [[ -z "$DEVICE" ]]; then
            warn "No device found for UUID $uuid — skipping mount of $mpoint"
            MOUNT_FAILURES+=("$mpoint (UUID $uuid not found)")
            continue
        fi

        # Already mounted? Unmount first cleanly
        if mountpoint -q "$mpoint"; then
            log "  $mpoint already mounted — unmounting first"
            umount -l "$mpoint" 2>/dev/null || true
            sleep 1
        fi

        # Also check if device is mounted elsewhere (previous run with old name)
        OLD_MOUNT=$(findmnt -n -o TARGET "$DEVICE" 2>/dev/null || true)
        if [[ -n "$OLD_MOUNT" && "$OLD_MOUNT" != "$mpoint" ]]; then
            log "  $DEVICE mounted at $OLD_MOUNT — unmounting old mount point"
            umount -l "$OLD_MOUNT" 2>/dev/null || true
            sleep 1
        fi

        if mount -t "$fstype" -o "$opts" "UUID=$uuid" "$mpoint" 2>> "$LOGFILE"; then
            ok "Mounted $mpoint (UUID: $uuid, driver: $fstype)"
            # Create media directories only on the real mounted drive, not
            # underneath a missing mount on the SD card.
            run "mkdir -p '$mpoint/movies' '$mpoint/shows'"
            run "chown -R ${DATA_USER}:${DATA_GROUP} '$mpoint'"
        else
            err "Failed to mount $mpoint"
            MOUNT_FAILURES+=("$mpoint")
        fi
    else
        echo -e "${YELLOW}  [DRY-RUN]${NC} Would mount UUID=$uuid → $mpoint (driver: $NTFS_DRIVER)" | tee -a "$LOGFILE"
        run "mkdir -p '$mpoint/movies' '$mpoint/shows'"
    fi
done

if [[ ${#MOUNT_FAILURES[@]} -gt 0 ]]; then
    warn "The following drives could not be mounted (edit UUIDs in config):"
    for f in "${MOUNT_FAILURES[@]}"; do warn "  • $f"; done
fi

# Mount the persistent mergerfs pool before Docker Compose is deployed. The
# fstab automount reactivates on reboot; its x-systemd.requires dependencies
# mount the configured drives before the pool.
STORAGE_POOL_READY=false
if ! $DRY_RUN; then
    run "systemctl daemon-reload"
    if mount /storage 2>> "$LOGFILE" \
            && [[ "$(findmnt -n -o FSTYPE --mountpoint /storage 2>/dev/null || true)" == *mergerfs* ]]; then
        STORAGE_POOL_READY=true
        ok "mergerfs storage pool mounted at /storage"
        # Plex mounts /mnt/Giant at /media/Giant inside its read-only /storage bind,
        # where Docker can't create the folder: make it on the pool now.
        mkdir -p /storage/Giant && chown "${DATA_USER}:${DATA_USER}" /storage/Giant 2>/dev/null || true
        # Jellyfin's Live TV recordings folder: only on a mounted /mnt/Giant (another device than /)
        if [[ -n "$(stat -c %d /mnt/Giant/. 2>/dev/null)" && "$(stat -c %d /mnt/Giant/. 2>/dev/null)" != "$(stat -c %d /)" ]]; then
            mkdir -p /mnt/Giant/Recordings && chown "${DATA_USER}:${DATA_USER}" /mnt/Giant/Recordings 2>/dev/null || true
        fi
    else
        err "mergerfs pool could not be mounted; Compose deployment will be skipped to protect the SD card"
    fi
else
    STORAGE_POOL_READY=true
    log "  [DRY-RUN] Would mount mergerfs pool at /storage before Compose"
fi

# ──────────────────────────────────────────────────────────────────────────────
# 10. STEP 6 — INSTALL DOCKER & DOCKER COMPOSE
# ──────────────────────────────────────────────────────────────────────────────
log "STEP 6 ▸ Docker installation"

if $SKIP_DOCKER; then
    warn "Skipping Docker (--skip-docker)"
else
    # ── Docker Engine
    if command -v docker &>/dev/null; then
        ok "Docker already installed: $(docker --version)"
    else
        log "  Installing Docker Engine via official convenience script"
        run "curl -fsSL https://get.docker.com -o /tmp/get-docker.sh"
        run "sh /tmp/get-docker.sh"
        run "rm -f /tmp/get-docker.sh"
        run "usermod -aG docker ${DATA_USER}"
        run "systemctl enable docker"
        run "systemctl start docker"
        ok "Docker installed"
    fi

    # ── Docker Compose plugin (v2 CLI plugin)
    if docker compose version &>/dev/null 2>&1; then
        ok "Docker Compose plugin already present: $(docker compose version)"
    else
        log "  Installing Docker Compose plugin"
        COMPOSE_PLUGIN_DIR="/usr/local/lib/docker/cli-plugins"
        run "mkdir -p $COMPOSE_PLUGIN_DIR"
        ARCH=$(uname -m)
        case "$ARCH" in
            aarch64|arm64) COMPOSE_ARCH="aarch64" ;;
            armv7l)        COMPOSE_ARCH="armv7"   ;;
            x86_64)        COMPOSE_ARCH="x86_64"  ;;
            *)             COMPOSE_ARCH="aarch64" ;; # default to Pi arm64
        esac
        COMPOSE_VERSION="v2.27.0"
        COMPOSE_URL="https://github.com/docker/compose/releases/download/${COMPOSE_VERSION}/docker-compose-linux-${COMPOSE_ARCH}"
        run "curl -SL '${COMPOSE_URL}' -o '${COMPOSE_PLUGIN_DIR}/docker-compose'"
        run "chmod +x '${COMPOSE_PLUGIN_DIR}/docker-compose'"
        ok "Docker Compose plugin installed (${COMPOSE_VERSION})"
    fi
fi

# ──────────────────────────────────────────────────────────────────────────────
# 11. STEP 7 — CREATE docker-compose.yml (if absent)
# ──────────────────────────────────────────────────────────────────────────────
log "STEP 7 ▸ Setting up docker-compose.yml"

if $SKIP_DOCKER; then
    warn "Skipping Compose file (--skip-docker)"
else
    if [[ -f "$COMPOSE_FILE" ]]; then
        ok "docker-compose.yml already exists at $COMPOSE_FILE — not overwriting"
    else
        log "  Generating docker-compose.yml from your real service stack"
        if ! $DRY_RUN; then
            cat > "$COMPOSE_FILE" << 'COMPOSE_EOF'
---
# ==============================================================================
#  docker-compose.yml — Raspberry Pi Service Stack
#  Restored by pi-recovery-setup.sh
#  Timezone : Etc/UTC  |  PUID/PGID : 1000
# ==============================================================================
services:

  # ── FlareSolverr — Cloudflare bypass proxy ───────────────────────────────────
  flaresolverr:
    image: ghcr.io/flaresolverr/flaresolverr:latest
    container_name: flaresolverr
    environment:
      - LOG_LEVEL=${LOG_LEVEL:-info}
      - LOG_HTML=${LOG_HTML:-false}
      - CAPTCHA_SOLVER=${CAPTCHA_SOLVER:-none}
      - TZ=Etc/UTC
    ports:
      - 127.0.0.1:8191:8191
    restart: unless-stopped

  # ── Jackett — Torrent indexer proxy ─────────────────────────────────────────
  jackett:
    image: lscr.io/linuxserver/jackett:latest
    container_name: jackett
    environment:
      - PUID=1000
      - PGID=1000
      - TZ=Etc/UTC
      - AUTO_UPDATE=true
      - RUN_OPTS=
      - BIND_ADDRESS=0.0.0.0
    volumes:
      - /mnt/HDD/appdata/jackett/data:/config
      - /mnt/HDD/appdata/jackett/blob:/downloads
    ports:
      - 9117:9117
    restart: unless-stopped

  # ── Plex — Media server (host networking for discovery) ─────────────────────
  plex:
    image: linuxserver/plex:latest
    container_name: plex
    network_mode: host
    environment:
      - PUID=1000
      - PGID=1000
      - TZ=Etc/UTC
      - VERSION=latest
    volumes:
      - /mnt/HDD/appdata/plex:/config
      - /mnt/DualSSD:/media/DualSSD
      - /mnt/HDD:/media/HDD
      - /mnt/Samsung_SSD:/media/Samsung_SSD
      - /mnt/Crucial_SSD:/media/Crucial_SSD
    restart: unless-stopped

  # ── Bazarr — Subtitle manager ────────────────────────────────────────────────
  bazarr:
    image: lscr.io/linuxserver/bazarr:latest
    container_name: bazarr
    environment:
      - PUID=1000
      - PGID=1000
      - TZ=Etc/UTC
    volumes:
      - /mnt/HDD/appdata/bazarr/config:/config
      - /storage/movies:/movies
      - /storage/shows:/tv
    ports:
      - 6767:6767
    restart: unless-stopped

  # ── Sonarr — TV show manager ─────────────────────────────────────────────────
  sonarr:
    image: lscr.io/linuxserver/sonarr:latest
    container_name: sonarr
    environment:
      - PUID=1000
      - PGID=1000
      - TZ=Etc/UTC
    volumes:
      - /mnt/HDD/appdata/sonarr/config:/config
      - /storage/shows:/tv
      - /mnt/HDD/downloads:/downloads
    ports:
      - 8989:8989
    restart: unless-stopped

  # ── Radarr — Movie manager ───────────────────────────────────────────────────
  radarr:
    image: lscr.io/linuxserver/radarr:latest
    container_name: radarr
    environment:
      - PUID=1000
      - PGID=1000
      - TZ=Etc/UTC
    volumes:
      - /mnt/HDD/appdata/radarr/config:/config
      - /storage/movies:/movies
      - /mnt/HDD/downloads:/downloads
    ports:
      - 7878:7878
    restart: unless-stopped

  # ── Kometa — Plex metadata manager ──────────────────────────────────────────
  kometa:
    image: lscr.io/linuxserver/kometa:latest
    container_name: kometa
    environment:
      - PUID=1000
      - PGID=1000
      - TZ=Etc/UTC
      - KOMETA_CONFIG=/config/config.yml
      - KOMETA_RUN=False
      - KOMETA_TIMES=03:00
      - KOMETA_TESTS=False
      - KOMETA_NO_MISSING=False
    volumes:
      - /mnt/HDD/appdata/kometa:/config
    restart: unless-stopped

COMPOSE_EOF
            chown "${DATA_USER}:${DATA_GROUP}" "$COMPOSE_FILE"
        fi
        ok "docker-compose.yml created at $COMPOSE_FILE"
    fi
fi

# ──────────────────────────────────────────────────────────────────────────────
# 12. STEP 8 — PULL DOCKER IMAGES
# ──────────────────────────────────────────────────────────────────────────────
log "STEP 8 ▸ Pulling Docker images"

if $SKIP_DOCKER; then
    warn "Skipping Docker image pull (--skip-docker)"
else
    for image in "${DOCKER_IMAGES[@]}"; do
        log "  Pulling: $image"
        run "docker pull $image"
        ok "Pulled: $image"
    done
fi

# ──────────────────────────────────────────────────────────────────────────────
# 13. STEP 9 — START CONTAINERS WITH DOCKER COMPOSE
# ──────────────────────────────────────────────────────────────────────────────
log "STEP 9 ▸ Deploying containers with docker compose"

if $SKIP_DOCKER; then
    warn "Skipping container deployment (--skip-docker)"
else
    if [[ "$STORAGE_POOL_READY" != true ]]; then
        warn "Skipping Compose deployment because /storage is not a live mergerfs mount"
    elif [[ -f "$COMPOSE_FILE" ]]; then
        run "cd '$COMPOSE_DIR' && docker compose pull"
        run "cd '$COMPOSE_DIR' && docker compose up -d --remove-orphans"
        ok "Containers deployed"
    else
        warn "No docker-compose.yml found at $COMPOSE_FILE — skipping compose up"
    fi
fi

# ──────────────────────────────────────────────────────────────────────────────
# 14. STEP 10 — SYSTEM HARDENING (BASIC)
# ──────────────────────────────────────────────────────────────────────────────
log "STEP 10 ▸ Basic system hardening"

# ── Firewall with UFW
# Ensure ufw is installed (may have just been installed in Step 2)
if ! command -v ufw &>/dev/null; then
    log "  ufw not in PATH yet — attempting install"
    run "apt-get install -y ufw"
fi

if command -v ufw &>/dev/null; then
    run "ufw default deny incoming"
    run "ufw default allow outgoing"
    run "ufw allow ssh"
    run "ufw allow 80/tcp"
    run "ufw allow 443/tcp"
    run "ufw allow 9117/tcp"   # Jackett
    run "ufw allow 32400/tcp"  # Plex
    run "ufw allow 6767/tcp"   # Bazarr
    run "ufw allow 8989/tcp"   # Sonarr
    run "ufw allow 7878/tcp"   # Radarr
    run "ufw allow 445/tcp"    # Samba SMB file sharing
    run "ufw --force enable"
    ok "UFW firewall configured"
else
    warn "UFW not found — skipping firewall config"
fi

# ── fail2ban
if command -v fail2ban-server &>/dev/null; then
    run "systemctl enable fail2ban"
    run "systemctl start fail2ban"
    ok "fail2ban enabled"
fi

# ── More inotify watches: Jellyfin and Plex watch every media folder for new files. The default
# (~30 000 on a 4 GB Pi) ran out on 2026-12-22 ("The configured user limit (30599) on the number of
# inotify watches has been reached"), and then new episodes didn't show up until a full scan.
cat > /etc/sysctl.d/90-media-inotify.conf <<'SYSCTL'
fs.inotify.max_user_watches=524288
fs.inotify.max_user_instances=512
SYSCTL
run "sysctl --system"
ok "inotify limits raised for Plex/Jellyfin folder watching"

# ── Disable password authentication in SSH (optional — commented out by default)
# Uncomment the lines below only if SSH key authentication is already set up!
# run "sed -i 's/^#PasswordAuthentication yes/PasswordAuthentication no/' /etc/ssh/sshd_config"
# run "systemctl restart sshd"

# ──────────────────────────────────────────────────────────────────────────────
# 14b. STEP 10b — PYTHON PREREQUISITES & VENV SETUP
# ──────────────────────────────────────────────────────────────────────────────
log "STEP 10b ▸ Python prerequisites & virtual environment"

VENV_DIR="/home/${DATA_USER}/venv"

# ── 1. Resolve Python binary ───────────────────────────────────────────────────
log "  Detecting available Python version"

# If PYTHON_VERSION is 'python3', resolve it to the actual versioned binary
if [[ "$PYTHON_VERSION" == "python3" ]]; then
    PYTHON_BIN=$(command -v python3 || true)
    PYTHON_ACTUAL=$(python3 --version 2>&1 | awk '{print $2}' | cut -d. -f1,2)
    log "  System python3 is: Python ${PYTHON_ACTUAL} at ${PYTHON_BIN}"
else
    PYTHON_BIN=$(command -v "${PYTHON_VERSION}" || true)
fi

if [[ -z "$PYTHON_BIN" ]]; then
    # Last resort: try to install the specific version via apt
    log "  ${PYTHON_VERSION} not found — trying apt install"
    run "apt-get install -y ${PYTHON_VERSION} ${PYTHON_VERSION}-venv"
    PYTHON_BIN=$(command -v "${PYTHON_VERSION}" || command -v python3 || true)
fi

if [[ -n "$PYTHON_BIN" ]]; then
    ok "Python available: $($PYTHON_BIN --version 2>&1) at $PYTHON_BIN"
else
    err "Could not find a usable Python binary — venv setup will fail"
fi

# ── 2. Create the virtual environment ────────────────────────────────────────
if [[ -d "${VENV_DIR}" ]] && [[ -f "${VENV_DIR}/bin/activate" ]]; then
    ok "Python venv already exists at ${VENV_DIR} — skipping creation"
else
    log "  Creating venv: ${PYTHON_BIN} -m venv ${VENV_DIR}"
    run "${PYTHON_BIN} -m venv '${VENV_DIR}'"
    ok "Python venv created at ${VENV_DIR}"
fi

# Set ownership so admin user can use it without sudo
run "chown -R ${DATA_USER}:${DATA_GROUP} '${VENV_DIR}'"

# ── 3. Activate venv and upgrade pip ─────────────────────────────────────────
log "  Activating venv and upgrading pip"
# We call the venv's pip directly (no need to source activate in a script)
run "${VENV_DIR}/bin/python -m pip install --upgrade pip"
ok "pip upgraded: $(${VENV_DIR}/bin/pip --version)"

# ── 4. Install required Python packages inside the venv ──────────────────────
log "  Installing python-telegram-bot (latest)"
run "${VENV_DIR}/bin/python -m pip install -U python-telegram-bot"
ok "python-telegram-bot installed"

log "  Installing additional packages"
run "${VENV_DIR}/bin/python -m pip install -U requests schedule"
ok "Python packages installed"

# ── 5. Write an activation helper alias into admin's .bashrc ─────────────────
BASHRC="/home/${DATA_USER}/.bashrc"
ALIAS_LINE="alias activate-venv='source ${VENV_DIR}/bin/activate'"
if ! grep -qF "activate-venv" "${BASHRC}" 2>/dev/null; then
    if ! $DRY_RUN; then
        echo "" >> "${BASHRC}"
        echo "# Python venv — added by pi-recovery-setup.sh" >> "${BASHRC}"
        echo "${ALIAS_LINE}" >> "${BASHRC}"
    fi
    ok "Alias added to ${BASHRC}: type 'activate-venv' to enter the venv"
else
    ok "Alias already present in ${BASHRC}"
fi

ok "Python venv ready — activate with: source ${VENV_DIR}/bin/activate"


# ──────────────────────────────────────────────────────────────────────────────
# 15. STEP 11 — INSTALL WEEKLY MAINTENANCE SCRIPT & CRON JOB
# ──────────────────────────────────────────────────────────────────────────────
log "STEP 11 ▸ Installing weekly maintenance cron job"

# Cron runs the maintenance script straight from this repo checkout (no copies under /opt),
# so merges update it; install-weekly-maintenance.sh writes the cron line and removes old copies.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ ! -f "$SCRIPT_DIR/install-weekly-maintenance.sh" ]]; then
    warn "This script isn't running from the repo's scripts/ folder, so the weekly maintenance isn't scheduled."
    warn "Clone the repo on the Pi, then run from it: sudo bash scripts/install-weekly-maintenance.sh"
elif $DRY_RUN; then
    CRON_SCHEDULE="$CRON_SCHEDULE" bash "$SCRIPT_DIR/install-weekly-maintenance.sh" --dry-run || err "Weekly maintenance check failed"
elif CRON_SCHEDULE="$CRON_SCHEDULE" bash "$SCRIPT_DIR/install-weekly-maintenance.sh"; then
    ok "Weekly maintenance scheduled: $CRON_SCHEDULE"
else
    err "Could not schedule the weekly maintenance (scripts/install-weekly-maintenance.sh)"
fi

# ──────────────────────────────────────────────────────────────────────────────
# 15b. STEP 11b — CONFIGURE SAMBA (smb.conf)
# ──────────────────────────────────────────────────────────────────────────────
log "STEP 11b ▸ Configuring Samba shares"

SMB_CONF="/etc/samba/smb.conf"

# Backup existing smb.conf
if [[ -f "$SMB_CONF" ]]; then
    run "cp '$SMB_CONF' '${SMB_CONF}.bak.$(date +%Y%m%d_%H%M%S)'"
    ok "smb.conf backed up"
fi

# Write the full smb.conf
if ! $DRY_RUN; then
    cat > "$SMB_CONF" << 'SMB_EOF'
# ==============================================================================
#  /etc/samba/smb.conf — PISERVER
#  Restored by pi-recovery-setup.sh
#  Shares: HDD, DualSSD, Samsung_SSD, Crucial_SSD, Movies, Shows
#  Access: authenticated (admin user only)
#  Clients: Windows, macOS, Linux
# ==============================================================================

# ── Global Settings ────────────────────────────────────────────────────────────
[global]
   # Server identity
   workgroup = WORKGROUP
   server string = PISERVER
   netbios name = PISERVER

   # Security — user-level authentication
   security = user
   passdb backend = tdbsam
   encrypt passwords = yes

   # macOS compatibility (Finder, Time Machine)
   vfs objects = catia fruit streams_xattr
   fruit:model = RackMac
   fruit:metadata = stream
   fruit:posix_rename = yes
   fruit:zero_file_id = yes
   fruit:wipe_intentionally_left_blank_rfork = yes
   fruit:delete_empty_adfiles = yes

   # Windows / cross-platform compatibility
   map to guest = never
   client min protocol = SMB2
   server min protocol = SMB2
   server max protocol = SMB3

   # Character encoding
   unix charset = UTF-8
   dos charset = CP850

   # Performance tuning
   socket options = TCP_NODELAY IPTOS_LOWDELAY SO_RCVBUF=131072 SO_SNDBUF=131072
   read raw = yes
   write raw = yes
   use sendfile = yes
   aio read size = 16384
   aio write size = 16384

   # Disable printing
   load printers = no
   printing = bsd
   printcap name = /dev/null
   disable spoolss = yes

   # Logging
   log file = /var/log/samba/log.%m
   max log size = 1000
   logging = file

   # UID mapping
   wins support = no
   dns proxy = no

# ── HDD — Main Hard Drive ─────────────────────────────────────────────────────
[HDD]
   comment = HDD Drive — Main Storage
   path = /mnt/HDD
   browseable = yes
   writable = yes
   read only = no
   guest ok = no
   valid users = admin
   create mask = 0664
   directory mask = 0775
   force user = admin
   force group = admin

# ── DualSSD ───────────────────────────────────────────────────────────────────
[DualSSD]
   comment = Dual SSD
   path = /mnt/DualSSD
   browseable = yes
   writable = yes
   read only = no
   guest ok = no
   valid users = admin
   create mask = 0664
   directory mask = 0775
   force user = admin
   force group = admin

# ── Samsung SSD ───────────────────────────────────────────────────────────────
[Samsung_SSD]
   comment = Samsung SSD
   path = /mnt/Samsung_SSD
   browseable = yes
   writable = yes
   read only = no
   guest ok = no
   valid users = admin
   create mask = 0664
   directory mask = 0775
   force user = admin
   force group = admin

# ── Crucial SSD ───────────────────────────────────────────────────────────────
[Crucial_SSD]
   comment = Crucial SSD
   path = /mnt/Crucial_SSD
   browseable = yes
   writable = yes
   read only = no
   guest ok = no
   valid users = admin
   create mask = 0664
   directory mask = 0775
   force user = admin
   force group = admin

# ── Movies ────────────────────────────────────────────────────────────────────
[Movies]
   comment = Movies Library
   path = /storage/movies
   browseable = yes
   writable = yes
   read only = no
   guest ok = no
   valid users = admin
   create mask = 0664
   directory mask = 0775
   force user = admin
   force group = admin

# ── TV Shows ──────────────────────────────────────────────────────────────────
[Shows]
   comment = TV Shows Library
   path = /storage/shows
   browseable = yes
   writable = yes
   read only = no
   guest ok = no
   valid users = admin
   create mask = 0664
   directory mask = 0775
   force user = admin
   force group = admin

SMB_EOF
fi

# Validate the config
if ! $DRY_RUN; then
    if testparm -s "$SMB_CONF" &>/dev/null 2>&1; then
        ok "smb.conf syntax validated (testparm OK)"
    else
        warn "smb.conf testparm reported warnings — check with: testparm /etc/samba/smb.conf"
    fi
fi

# Create smbusers mapping file if missing
if [[ ! -f /etc/samba/smbusers ]]; then
    run "echo 'admin = admin' > /etc/samba/smbusers"
    ok "smbusers mapping created"
fi

# Add admin to Samba password database
# Note: smbpasswd is interactive — we skip it here and remind the user
if ! $DRY_RUN; then
    if pdbedit -L 2>/dev/null | grep -q "^admin:"; then
        ok "Samba user 'admin' already exists in password database"
    else
        warn "Samba password not set for 'admin'"
        warn "→ Run this after setup: sudo smbpasswd -a pi"
    fi
fi

ok "Samba config restored — 6 shares: HDD, DualSSD, Samsung_SSD, Crucial_SSD, Movies, Shows"

# ──────────────────────────────────────────────────────────────────────────────
# 16. STEP 12 — ENABLE USEFUL SYSTEM SERVICES
# ──────────────────────────────────────────────────────────────────────────────
log "STEP 12 ▸ Enabling system services"

declare -a SERVICES=("ssh" "avahi-daemon" "smbd" "nmbd")

for svc in "${SERVICES[@]}"; do
    if systemctl list-unit-files --type=service | grep -q "^${svc}\.service"; then
        run "systemctl enable $svc"
        run "systemctl start $svc"
        ok "Service enabled: $svc"
    else
        warn "Service not found, skipping: $svc"
    fi
done

# Restart Samba after config is written and services are started
if ! $DRY_RUN; then
    if systemctl is-active smbd &>/dev/null; then
        run "systemctl restart smbd"
        run "systemctl restart nmbd"
        ok "Samba restarted with new config"
    fi
fi

# ──────────────────────────────────────────────────────────────────────────────
# 17. STEP 13 — FINAL REPORT
# ──────────────────────────────────────────────────────────────────────────────
echo ""
echo -e "${BOLD}${CYAN}════════════════════════════════════════════════════${NC}"
echo -e "${BOLD}  🍓 Recovery Setup Complete${NC}"
echo -e "${BOLD}${CYAN}════════════════════════════════════════════════════${NC}"
echo ""
echo -e "  Log file    : ${LOGFILE}"
echo -e "  Errors      : ${ERRORS}"
echo -e "  Compose file: ${COMPOSE_FILE}"
echo -e "  Python venv : ${VENV_DIR}"
echo -e "  Samba config: ${SMB_CONF} (6 shares)"
echo -e "  AI Server   : ${AI_SERVER_URL}"
echo -e "  Cron job    : ${CRON_SCHEDULE} → ${SCRIPT_DIR}/pi-weekly-maintenance.sh"

# ── Quick AI server reachability check ───────────────────────────────────────
if ! $DRY_RUN; then
    if curl -s --max-time 3 "${AI_SERVER_URL}" &>/dev/null; then
        echo -e "${GREEN}  ✔  AI server reachable at ${AI_SERVER_URL}${NC}"
    else
        echo -e "${YELLOW}  ⚠  AI server not reachable at ${AI_SERVER_URL}${NC}"
        echo -e "${YELLOW}     → Ensure Ollama is running on 192.168.1.149${NC}"
    fi
fi
echo ""

if [[ ${#MOUNT_FAILURES[@]} -gt 0 ]]; then
    echo -e "${YELLOW}  ⚠  Drives that could NOT be mounted:${NC}"
    for f in "${MOUNT_FAILURES[@]}"; do
        echo -e "${YELLOW}     • $f${NC}"
    done
    echo -e "${YELLOW}  → Update DRIVE_ENTRIES with correct UUIDs and re-run.${NC}"
    echo ""
fi

if [[ $ERRORS -gt 0 ]]; then
    echo -e "${RED}  ${ERRORS} error(s) encountered. Review ${LOGFILE} for details.${NC}"
    exit 1
else
    echo -e "${GREEN}  ✔  All steps completed successfully!${NC}"
    echo ""
    echo -e "  ${BOLD}Next steps:${NC}"
    echo -e "   1. Edit ${COMPOSE_FILE} — verify all volume paths exist"
    echo -e "   2. Run: ${CYAN}lsblk -f${NC} to verify UUIDs match DRIVE_ENTRIES"
    echo -e "   3. Run: ${CYAN}docker compose -f ${COMPOSE_FILE} ps${NC} to check containers"
    echo -e "   4. ${RED}Set Samba password: ${CYAN}sudo smbpasswd -a pi${NC}"
    echo -e "   5. Test shares from Windows: ${CYAN}\\\\\\\\PISERVER${NC} or ${CYAN}\\\\\\\\<pi-ip>${NC}"
    echo -e "   6. Activate venv: ${CYAN}source ${VENV_DIR}/bin/activate${NC}"
    echo -e "      Or use the alias: ${CYAN}activate-venv${NC} (after re-login)"
    echo -e "   8. Weekly report on Telegram: set ENABLE_TELEGRAM=true, TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in ${CYAN}/etc/default/pi-weekly-maintenance${NC}"
    echo -e "   9. Reboot to confirm all mounts and services start correctly"
    echo ""
fi
