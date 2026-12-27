#!/usr/bin/env bash
# Quick CI runner performance report from VictoriaMetrics
set -euo pipefail

VM="http://127.0.0.1:8428"
WINDOW="${1:-24h}"

echo "═══════════════════════════════════════════════════════════"
echo "CI Runner Performance Report (last $WINDOW)"
echo "═══════════════════════════════════════════════════════════"
echo

query() {
  local q="$1"
  curl -s "$VM/api/v1/query?query=$q" | python3 -c '
import sys, json
try:
  r = json.load(sys.stdin)
  if r.get("status") == "success" and r.get("data", {}).get("result"):
    print(r["data"]["result"][0]["value"][1])
  else:
    print("N/A")
except:
  print("N/A")'
}

query_label() {
  local q="$1"
  curl -s "$VM/api/v1/query?query=$q" | python3 -c '
import sys, json
try:
  r = json.load(sys.stdin)
  if r.get("status") == "success":
    for item in r.get("data", {}).get("result", []):
      m = item.get("metric", {})
      v = item.get("value", [0, "0"])[1]
      print(f"{m.get(\"runner\", \"?\")} {m.get(\"workflow\", \"?\")} {v}")
except:
  pass'
}

# Runner Status
echo "🤖 Runner Status"
echo "────────────────"
online=$(query 'sum(pi_ci_runner_online)')
busy=$(query 'sum(pi_ci_runner_busy)')
waiting=$(query 'sum(pi_ci_jobs_waiting)')
echo "  Online: $online"
echo "  Busy now: $busy"
echo "  Jobs waiting: $waiting"
echo

# Performance Metrics
echo "⏱️  Performance (last $WINDOW)"
echo "────────────────────────────────"
wait_p90=$(query 'max(pi_ci_window_wait_seconds{stat="p90"})')
wait_avg=$(query 'max(pi_ci_window_wait_seconds{stat="avg"})')
job_p90=$(query 'max(pi_ci_window_job_seconds{stat="p90"})')
job_avg=$(query 'max(pi_ci_window_job_seconds{stat="avg"})')

if [[ "$wait_p90" != "N/A" ]]; then
  wait_p90_min=$(python3 -c "print(f'{float($wait_p90)/60:.1f}')")
  wait_avg_min=$(python3 -c "print(f'{float($wait_avg)/60:.1f}')")
  echo "  Wait time (p90): ${wait_p90_min}min"
  echo "  Wait time (avg): ${wait_avg_min}min"
fi

if [[ "$job_p90" != "N/A" ]]; then
  job_p90_min=$(python3 -c "print(f'{float($job_p90)/60:.1f}')")
  job_avg_min=$(python3 -c "print(f'{float($job_avg)/60:.1f}')")
  echo "  Job runtime (p90): ${job_p90_min}min"
  echo "  Job runtime (avg): ${job_avg_min}min"
fi
echo

# Success Rate
echo "✅ Success Rate"
echo "────────────────"
success=$(query 'sum(pi_ci_window_jobs{conclusion="success"})')
failure=$(query 'sum(pi_ci_window_jobs{conclusion="failure"})')
if [[ "$success" != "N/A" && "$failure" != "N/A" ]]; then
  total=$(python3 -c "print(int(float($success) + float($failure)))")
  rate=$(python3 -c "print(f'{100*float($success)/float($total):.1f}%' if float($total) > 0 else 'N/A')")
  echo "  Success: $success / $total jobs ($rate)"
  echo "  Failed: $failure"
else
  echo "  No data available"
fi
echo

# Resource Usage
echo "💾 Runner Resource Usage"
echo "────────────────────────"
mem_pct=$(query '100 * max(container_memory_usage_bytes{name=~".*runner.*"}) / max(container_memory_limit_bytes{name=~".*runner.*"})')
if [[ "$mem_pct" != "N/A" ]]; then
  mem_pct_int=$(python3 -c "print(f'{float($mem_pct):.0f}%')")
  echo "  Memory: $mem_pct_int of 1GB limit"
  if (( $(python3 -c "print(1 if float($mem_pct) > 85 else 0)") )); then
    echo "  ⚠️  Consider increasing memory limit to 1.5GB"
  fi
else
  echo "  No data available"
fi
echo

# Top Workflows by Runtime
echo "🐢 Slowest Workflows (p90 runtime)"
echo "────────────────────────────────────"
query_label 'topk(5, pi_ci_window_job_seconds{stat="p90"})' | while read -r runner workflow seconds; do
  if [[ -n "$runner" && "$seconds" != "N/A" ]]; then
    min=$(python3 -c "print(f'{float($seconds)/60:.1f}')")
    echo "  $runner / $workflow: ${min}min"
  fi
done
echo

# System Impact
echo "🖥️  System Impact During Jobs"
echo "──────────────────────────────"
load=$(query 'node_load5')
cores=$(query 'count(count by (cpu) (node_cpu_seconds_total{mode="idle"}))')
if [[ "$load" != "N/A" && "$cores" != "N/A" ]]; then
  load_ratio=$(python3 -c "print(f'{float($load)/float($cores):.2f}')")
  echo "  Current load: $load (${load_ratio}× $cores cores)"
  if (( $(python3 -c "print(1 if float($load)/float($cores) > 1.5 else 0)") )); then
    echo "  ⚠️  System is overloaded"
  fi
else
  echo "  No data available"
fi

temp=$(query 'max(node_thermal_zone_temp)')
if [[ "$temp" != "N/A" ]]; then
  temp_int=$(python3 -c "print(f'{float($temp):.0f}°C')")
  echo "  CPU temperature: $temp_int"
  if (( $(python3 -c "print(1 if float($temp) > 75 else 0)") )); then
    echo "  ⚠️  Running hot, may throttle"
  fi
fi
echo

echo "═══════════════════════════════════════════════════════════"
echo "Dashboards:"
echo "  Grafana:  http://$(hostname -I | awk '{print $1}'):3000"
echo "  Runners:  /d/pi-ci-runners"
echo "  Performance: /d/pi-runner-perf"
echo "  System:   /d/pi-overview"
echo "═══════════════════════════════════════════════════════════"
