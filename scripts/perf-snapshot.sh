#!/usr/bin/env bash
# Measure how busy the Pi is over a few minutes, so a change can be compared before and after.
# Read-only: it changes nothing, needs no sudo (docker numbers need the docker group).
#
#   bash scripts/perf-snapshot.sh before          # 10-minute sample, saved as "before"
#   bash scripts/perf-snapshot.sh after           # same, after the change is live
#   bash scripts/perf-snapshot.sh compare         # newest "before" next to newest "after"
#   PERF_SECONDS=300 bash scripts/perf-snapshot.sh before   # shorter sample
#
# Run "before" and "after" at a similar time of day with nothing streaming, so they compare fairly.
# Files: $PERF_DIR (default /opt/logs/perf, or ~/perf when that isn't writable).
set -euo pipefail

LABEL="${1:-snapshot}"
SECS="${PERF_SECONDS:-600}"   # 10 min: covers the old 60 s and the new 300 s video scan
DIR="${PERF_DIR:-/opt/logs/perf}"
mkdir -p "$DIR" 2>/dev/null && [ -w "$DIR" ] || { DIR="$HOME/perf"; mkdir -p "$DIR"; }
HZ=$(getconf CLK_TCK)
NCPU=$(nproc)

# ---- compare --------------------------------------------------------------------------
if [ "$LABEL" = "compare" ]; then
  b=$(ls -1t "$DIR"/perf-*-before.txt 2>/dev/null | head -1 || true)
  a=$(ls -1t "$DIR"/perf-*-after.txt 2>/dev/null | head -1 || true)
  [ -n "$b" ] && [ -n "$a" ] || { echo "Need one 'before' and one 'after' file in $DIR first."; exit 1; }
  echo "before: $(basename "$b")"
  echo "after:  $(basename "$a")"
  echo
  printf '%-34s %12s %12s\n' "metric" "before" "after"
  # SUMMARY lines are "key=value"; show every key that either file has
  keys=$(grep -h '^SUMMARY ' "$b" "$a" | sed 's/^SUMMARY \([^=]*\)=.*/\1/' | awk '!seen[$0]++')
  for k in $keys; do
    vb=$(grep -m1 "^SUMMARY $k=" "$b" | cut -d= -f2- || true)
    va=$(grep -m1 "^SUMMARY $k=" "$a" | cut -d= -f2- || true)
    printf '%-34s %12s %12s\n' "$k" "${vb:--}" "${va:--}"
  done
  exit 0
fi

# ---- helpers --------------------------------------------------------------------------
cpu_jiffies() { awk '/^cpu /{t=0; for(i=2;i<=NF;i++) t+=$i; print t, $5+$6}' /proc/stat; }   # total idle+iowait
# per pid: "pid comm own_jiffies own+children_jiffies". Children counts short-lived commands a
# process ran and waited for (the bot's find and docker calls), which never show up on their own.
proc_jiffies() {
  for f in /proc/[0-9]*/stat; do
    # comm can hold spaces, so split after the last ')'
    l=$(cat "$f" 2>/dev/null) || continue
    pid=${l%% *}; comm=${l#*(}; comm=${comm%)*}; rest=${l##*) }
    set -- $rest
    echo "$pid ${comm// /_} $(( ${12} + ${13} )) $(( ${12} + ${13} + ${14} + ${15} ))"
  done
}
temp_c() {
  if [ -r /sys/class/thermal/thermal_zone0/temp ]; then
    awk '{printf "%.1f", $1/1000}' /sys/class/thermal/thermal_zone0/temp
  else echo "-"; fi
}

OUT="$DIR/perf-$(date +%F-%H%M)-$LABEL.txt"
samples=/tmp/perf-s.$$
trap 'rm -f /tmp/perf-p0.$$ /tmp/perf-p1.$$ /tmp/perf-pp.$$ /tmp/perf-dp.$$ "$samples"' EXIT
echo "Sampling for ${SECS}s ($LABEL). Writing $OUT"

read -r t0 i0 < <(cpu_jiffies)
proc_jiffies > /tmp/perf-p0.$$
temp0=$(temp_c)
# sample load and temperature every 10 s during the window
: > "$samples"
end=$(( $(date +%s) + SECS ))
while [ "$(date +%s)" -lt "$end" ]; do
  echo "$(cut -d' ' -f1 /proc/loadavg) $(temp_c)" >> "$samples"
  sleep 10
done
read -r t1 i1 < <(cpu_jiffies)
proc_jiffies > /tmp/perf-p1.$$

{
  echo "# Pi performance snapshot: $LABEL"
  echo "# $(date '+%F %T %Z') · host $(hostname) · ${NCPU} CPUs · ${SECS}s window"
  echo "# repo commit: $(git -C "$(dirname "$0")/.." rev-parse --short HEAD 2>/dev/null || echo '?')"
  echo

  busy=$(awk -v t="$((t1-t0))" -v i="$((i1-i0))" 'BEGIN{ if (t>0) printf "%.1f", 100*(t-i)/t; else print "0" }')
  echo "SUMMARY cpu_busy_pct_avg=$busy"
  awk '{s+=$1; if($1>m)m=$1} END{ if(NR) printf "SUMMARY load1_avg=%.2f\nSUMMARY load1_max=%.2f\n", s/NR, m }' "$samples"
  awk '$2!="-"{s+=$2; n++; if($2>m)m=$2} END{ if(n) printf "SUMMARY temp_c_avg=%.1f\nSUMMARY temp_c_max=%.1f\n", s/n, m }' "$samples"
  echo "SUMMARY temp_c_start=$temp0"

  # per-process CPU over the window, as % of one core
  awk -v hz="$HZ" -v secs="$SECS" '
    NR==FNR { a[$1]=$3; b[$1]=$4; next }
    ($1 in a) { d=$3-a[$1]; c=$4-b[$1]; if (d>0 || c>0) printf "%s %s %.2f %.2f\n", $1, $2, 100*d/hz/secs, 100*c/hz/secs }
  ' /tmp/perf-p0.$$ /tmp/perf-p1.$$ | sort -k4 -nr > /tmp/perf-pp.$$

  # the processes this repo's CPU changes touch, as % of one core
  # the bot with the commands it runs (find over the library, docker inspect/stats)
  bot=$(for p in $(pgrep -f '^[^ ]*python[0-9.]*( -[^ ]+)* [^ ]*gsbot2\.py' || true); do awk -v p="$p" '$1==p{print $4}' /tmp/perf-pp.$$; done | awk '{s+=$1} END{printf "%.2f", s+0}')
  echo "SUMMARY gsbot_with_children_cpu_pct=$bot"
  for name in mergerfs dockerd containerd; do
    v=$(awk -v n="$name" '$2==n{s+=$3} END{printf "%.2f", s+0}' /tmp/perf-pp.$$)
    echo "SUMMARY ${name}_cpu_pct=$v"
  done
  echo

  echo "## Top 15 processes by CPU over the window (% of one core; own, and with what they ran)"
  head -15 /tmp/perf-pp.$$ | awk '{printf "  %6s%%  %6s%%  %-20s pid %s\n", $3, $4, $2, $1}'
  echo

  echo "## Containers (docker stats, one reading at the end)"
  if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
    # a docker hiccup here only leaves these lines out; the report is still written whole
    docker stats --no-stream --format '  {{printf "%-22s" .Name}} cpu {{printf "%7s" .CPUPerc}}  mem {{.MemUsage}}' 2>/dev/null | sort || true
    docker ps -a --format '{{.Names}} {{.Status}}' 2>/dev/null > /tmp/perf-dp.$$ || true
    echo "SUMMARY containers_running=$(grep ' Up ' /tmp/perf-dp.$$ | grep -vc '(Paused)' || true)"
    echo "SUMMARY containers_paused=$(grep -c '(Paused)' /tmp/perf-dp.$$ || true)"
  else
    echo "  (docker not reachable for $(id -un): run as a user in the docker group for container numbers)"
  fi
  echo

  echo "## Memory"
  free -m | awk 'NR==1{print "  " $0} NR==2{print "  " $0; printf "SUMMARY mem_used_mb=%s\n", $3}'
} > "$OUT"

grep '^SUMMARY ' "$OUT" | sed 's/^SUMMARY /  /'
echo "Saved: $OUT"
