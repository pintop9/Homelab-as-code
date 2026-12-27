#!/usr/bin/env bash
# Wakes a merge gate that is waiting for checks (.github/workflows/ci-alert.yml, job resume-gate).
# The gate (ai-review-gate.sh) doesn't hold the Pi's only gate runner while a PR's crucial checks wait in the
# Pi's queue: it ends with the commit status `ai-review-gate` pending. When a check workflow finishes on that
# commit, this re-runs the gate job of the commit's newest ai-review run, once that run has finished (a run
# still going sees the new results itself). The re-run keeps the review's result and decides again.
# A call GitHub doesn't answer (a timeout on a busy Pi, a dropped line) is tried three times: a gate that isn't
# woken here waits until another check finishes on the commit, or for good when this was the last one.
# Env: GH_TOKEN REPO SHA. RESUME_GATE_RETRY_SECONDS (default 5): the pause between tries.
set -euo pipefail
API="repos/$REPO"
CONTEXT="ai-review-gate"
PAUSE="${RESUME_GATE_RETRY_SECONDS:-5}"

# gh api, tried up to three times. Only a try that worked prints: a failed one's error body never mixes in.
api() {
  local try out
  for try in 1 2 3; do
    if out=$(gh api "$@"); then
      printf '%s\n' "$out"; return 0
    fi
    [ "$try" = 3 ] || { echo "GitHub didn't answer (try $try of 3); trying again in ${PAUSE}s." >&2; sleep "$PAUSE"; }
  done
  return 1
}

state=$(api "$API/commits/$SHA/statuses?per_page=100" --jq "[.[] | select(.context == \"$CONTEXT\")][0].state // \"\"")
if [ "$state" != pending ]; then
  echo "No gate is waiting on ${SHA:0:7} (status: ${state:-none})."; exit 0
fi
# the PR must still be open with this commit as its head; an older commit's gate has nothing to decide
open=$(api "$API/commits/$SHA/pulls" --jq "[.[] | select(.state == \"open\" and .head.sha == \"$SHA\")] | length")
if [ "${open:-0}" = 0 ]; then
  echo "${SHA:0:7} is no longer the head of an open PR; nothing to wake."; exit 0
fi
run=$(api "$API/actions/workflows/ai-review.yml/runs?head_sha=$SHA&event=pull_request_target&per_page=1" \
  --jq '.workflow_runs[0] // {} | [(.id // ""), (.status // "")] | @tsv')
run_id=$(cut -f1 <<<"$run"); run_status=$(cut -f2 <<<"$run")
if [ -z "$run_id" ]; then
  echo "No ai-review run for ${SHA:0:7}."; exit 0
fi
if [ "$run_status" != completed ]; then
  echo "ai-review run $run_id is $run_status: its gate sees the new results itself."; exit 0
fi
job=$(api "$API/actions/runs/$run_id/jobs?per_page=100" --jq '[.jobs[] | select(.name == "ai-review-gate")][0].id // ""')
if [ -z "$job" ]; then
  echo "::warning::ai-review run $run_id has no ai-review-gate job."; exit 0
fi
api -X POST "$API/actions/jobs/$job/rerun" >/dev/null
echo "Re-ran the merge gate for ${SHA:0:7} (ai-review run $run_id, job $job)."
