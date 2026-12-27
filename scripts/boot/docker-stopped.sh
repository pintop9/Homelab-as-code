#!/bin/sh
# Who stopped Docker? Runs as root each time docker.service stops (ExecStopPost, scripts/install-fast-boot.sh).
# On 2026-12-25 something restarted Docker 20 s after its first start and cost 47 s; the log names nobody.
# `systemctl restart docker` waits until Docker is back, so whoever asked is still in the process list here.
# Command lines can hold secrets, so only root and the docker group (root's equal already) can read the file.
# Never fails, so it can't get in Docker's way.
dir="${PI_BOOT_LOGS:-/var/log/pi-boot}"
umask 077
mkdir -p "$dir" 2>/dev/null && chmod 755 "$dir" 2>/dev/null
file="$dir/docker-stopped-$(date +%Y%m%d-%H%M%S).txt"
{
  echo "docker.service stopped: result=${SERVICE_RESULT:-?} exit=${EXIT_CODE:-?}/${EXIT_STATUS:-?}, $(cut -d' ' -f1 /proc/uptime) s after power-on"
  echo; echo "== waiting jobs"; timeout 5 systemctl list-jobs --no-pager 2>&1
  echo; echo "== programs, with their parents"; timeout 5 ps -eo pid,ppid,user,etimes,args --forest 2>&1 | grep -v '\]$' | cut -c1-300
} > "$file" 2>/dev/null
chgrp docker "$file" 2>/dev/null && chmod 640 "$file" 2>/dev/null
ls -1t "$dir"/docker-stopped-*.txt 2>/dev/null | tail -n +11 | while read -r old; do rm -f -- "$old"; done
exit 0
