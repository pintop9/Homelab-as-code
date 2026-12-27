#!/usr/bin/env python3
"""Quick runner performance check script for the bot's /runner command."""
import json
import subprocess
import sys
from datetime import datetime

def query_vm(metric: str) -> str:
    """Query VictoriaMetrics and return the value."""
    try:
        result = subprocess.run(
            ["curl", "-s", f"http://127.0.0.1:8428/api/v1/query?query={metric}"],
            capture_output=True, text=True, timeout=5
        )
        data = json.loads(result.stdout)
        if data.get("status") == "success" and data.get("data", {}).get("result"):
            return data["data"]["result"][0]["value"][1]
        return "N/A"
    except Exception:
        return "N/A"

def main():
    """Print runner status for bot integration."""
    online = query_vm("sum(pi_ci_runner_online)")
    busy = query_vm("sum(pi_ci_runner_busy)")
    waiting = query_vm("sum(pi_ci_jobs_waiting)")
    wait_p90 = query_vm('max(pi_ci_window_wait_seconds{stat="p90"})')
    job_p90 = query_vm('max(pi_ci_window_job_seconds{stat="p90"})')
    mem_pct = query_vm('100*max(container_memory_usage_bytes{name=~".*runner.*"})/max(container_memory_limit_bytes{name=~".*runner.*"})')
    
    print(f"🤖 Runners online: {online}")
    print(f"⚙️  Busy now: {busy}")
    print(f"⏳ Jobs waiting: {waiting}")
    
    if wait_p90 != "N/A":
        wait_min = float(wait_p90) / 60
        print(f"⏱️  Wait time (p90): {wait_min:.1f}min")
    
    if job_p90 != "N/A":
        job_min = float(job_p90) / 60
        print(f"🏃 Runtime (p90): {job_min:.1f}min")
    
    if mem_pct != "N/A":
        mem_val = float(mem_pct)
        emoji = "🧠" if mem_val < 85 else "⚠️"
        print(f"{emoji} Memory: {mem_val:.0f}% of 1GB")

if __name__ == "__main__":
    main()
