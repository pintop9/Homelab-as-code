#!/usr/bin/env bash
# Gate after the AI review (.github/workflows/ai-review.yml).
#   issues found / review failed / checks failed / Codex comments open -> PR comment + Telegram, no merge
#   clean review + eligible PR + every mandatory check passed + all other checks green
#     + no unresolved Codex comment + (on a Codex-risky PR) a finished Codex review of its commit -> merge
# Mandatory checks per changed path: .github/scripts/required-checks.tsv, each crucial or optional.
#   crucial (they run on the Pi, which is always on): must run and pass, the gate waits for them.
#   optional, and every check not in the list (they run on the PC, which isn't always on): when one
#   hasn't started OPTIONAL_START_MINUTES after the gate began, the PC is taken to be off and the
#   check is skipped (named in the merge comment and on Telegram; .github/workflows/ci-alert.yml
#   tells you if it fails once it runs). One that started must finish and pass.
# Runs from the default branch's copy, so a PR can't loosen its own gate.
# While a crucial check is still queued or running, the gate doesn't sit on the Pi's one gate runner for it
# (GATE_PARK, default on): it sets the commit status `ai-review-gate` to pending ("Waiting for: ...") and ends.
# It ends by cancelling its own run, so the PR shows the job as cancelled (grey), not a green tick that reads
# as "the gate passed" while it is still waiting (PR 624 was merged by hand 20 s after such a tick, 2026-12-25).
# ci-alert.yml re-runs this job when one of those checks finishes, and the next run sets the status to success.
# In conflict with main, or after one of its own merges: starts .github/workflows/pr-update.yml, which merges
# main into the open PRs and fixes conflicts (PR_UPDATE=off: a PR in conflict goes to the owner instead).
# Env: GH_TOKEN REPO OWNER PR HEAD_SHA PR_AUTHOR PR_TITLE PR_URL REVIEW_RESULT REVIEW_JSON RUN_URL
#      optional TELEGRAM_BOT_TOKEN TELEGRAM_CHAT_ID
#      optional CODEX_REVIEW (risky|required|off, default risky), CODEX_MAX_REQUESTS (default 2),
#      CODEX_BOT (default chatgpt-codex-connector), CODEX_BACKUP (on|off, default on),
#      GEMINI_API_KEY + CODEX_TRIAGE (on|off, default on) + CODEX_TRIAGE_MODEL (see codex-triage.py)
#      CODEX_REASK (on|off, default on), CODEX_SILENT_MINUTES (default 15), PR_UPDATE (off stops pr-update)
#      GATE_PARK (on|off, default on), RUN_ID (this workflow run, for when it first started)
#      GATE_CANCEL_WAIT (seconds a parked run waits for its own cancel to land, default 30)
set -euo pipefail

API="repos/$REPO"
MAX_CHANGED_LINES="${MAX_CHANGED_LINES:-600}"   # bigger diffs may be clipped to fit the model
CHECK_WAIT_MINUTES="${CHECK_WAIT_MINUTES:-30}"
OPTIONAL_START_MINUTES="${OPTIONAL_START_MINUTES:-15}"   # an optional check not started by then is skipped
OPT_OUT_LABEL="no-automerge"
SELF_CHECKS='^(ai-review|ai-review-gate)$'      # this workflow's own jobs
RULES="$(dirname "$0")/required-checks.tsv"     # mandatory checks, read from the default branch
# Paths that always need the owner: CI, review config, deploy path, secrets and their templates.
# These also make a PR Codex-risky; being in OWNER_FILES or OWNER_DIRS below doesn't.
PROTECTED='^\.github/|^\.pr_agent\.toml$|^\.gitignore$|^\.gitattributes$|(^|/)\.env|\.env\.example$|^scripts/pi-deploy\.sh$|^scripts/install-auto-update\.sh$|^scripts/steps/|^scripts/boot/|^scripts/(ci/)?install-[^/]*\.sh$|^scripts/offsite/install\.sh$|^picc/install\.sh$|^whatsapp-bot/install\.sh$|^scripts/gsbot/rootsteps\.py$|^scripts/gsbot/install-service\.sh$|^pc/pc-step\.ps1$|^pc/install-pc-steps\.(ps1|sh)$|^hermes/ci/(install-(ci|pc)-runner|hermes-heal|os)\.sh$|^hermes/wsl/keep-wsl-running\.ps1$|^cloudflared/|^qbittorrent/vpn|secret|credential|token'
# More files with real power over the Pi, the PC or the safeguards. Kept apart from PROTECTED so they don't use up
# Codex reviews. scripts/tests/test_ai_review_gate.py (OwnerFilesTest) lists what must and mustn't match.
OWNER_FILES='^(docker-)?compose[^/]*\.ya?ml$|^media/docker-compose|^qbittorrent/custom-cont-init\.d/'   # containers
OWNER_FILES+='|^scripts/(github_webhook|deploy_health|ci_switch|pihole_check|dora|sd_cleanup|pihole_list_health|pihole_list_vet|public_docs_sync)\.py$'
OWNER_FILES+='|^scripts/(roles|safe-update|pi-weekly-maintenance|pi-recovery-setup|drive-onboard|pihole-allowlist|pihole-adlists|pihole-backup|healthchecks-ping)\.sh$'
OWNER_FILES+='|^scripts/post-merge/|^scripts/offsite/offsite_sync\.py$|^config/kometa/apply-config\.sh$|^kagentdb/(backup\.sh$|setup)|^whatsapp-bot/index\.js$'
OWNER_FILES+='|(^|/)install[^/]*\.(sh|ps1)$|^hermes/wsl/(setup|ollama-relay)\.sh$|^hermes/host-dns\.sh$|^watchsync/setup\.sh$|^pc/(auto-update\.(sh|ps1)|firmware\.ps1)$|^pc/ansible/.*\.ya?ml$|^handheld/save-backup\.sh$'
OWNER_FILES+='|^\.gitleaks(\.toml|ignore)$|^config/pihole/(allowlist|never-block)\.txt$'   # leak guards, Pi-hole
OWNER_FILES+='|(^|/)(CLAUDE|AGENTS)(\.[^/]*)?\.md$|(^|/)\.claude/|(^|/)\.mcp\.json$|^hermes/ssh-mcp/playbooks/'   # what the AI agents are told
OWNER_FILES+='|^helm/[^/]+/templates/'   # Helm renders every file here, .md too
OWNER_FILES+='|^scripts/gsbot/(owner_gate|claude_chat|codex_chat|fixer|docker_api)\.py$'
OWNER_FILES+='|(^|/)(requirements[^/]*\.txt|package(-lock)?\.json|Dockerfile)$'   # packages
# Whole folders, except their docs and tests (OWNER_DIRS_FREE never frees an OWNER_FILES match).
OWNER_DIRS='^helm/|^scripts/ci/|^hermes/(ssh-mcp|manifests|npu-agent|kagent|argocd|terraform|systemd|ci)/'
OWNER_DIRS_FREE='^(helm|hermes)/.*\.md$|^(hermes|scripts/ci)/(.*/)?tests/'
owner_only() {   # stdin: file names; prints the ones only the owner may merge
  local f; f=$(cat)
  { grep -iE "$PROTECTED|$OWNER_FILES" <<<"$f" || true
    grep -iE "$OWNER_DIRS" <<<"$f" | grep -viE "$OWNER_DIRS_FREE" || true; } | sort -u
}
# Changed lines that look like secrets handling also need the owner.
SECRET_WORDS='secret|token|passw|api[_-]?key|private[_-]?key|credential|ALLOWED_USER'
# Codex (chatgpt.com/codex) reviews PRs here too. It keeps one summary comment with a hidden
# "codex-review-state:v1 {json}" line (reviewed commit + status) and posts findings as inline
# review comments. It reviews when a PR is opened or marked ready, or on an "@codex review" comment;
# it does NOT re-review new pushes, so a later commit needs an "@codex review" comment.
# The gate asks for it (CODEX_REASK, default on): on a Codex-risky PR whose newest commit came after
# Codex's last finished review, it comments "@codex review" once per commit, within the
# CODEX_MAX_REQUESTS budget and never while Codex is at its limit. A PR the gate could merge is asked
# only once every other check is green, so a failing push doesn't spend an ask; a PR that needs the
# owner's merge is asked as soon as its AI review is clean.
# Codex reviews are few (a plan's limit runs out in hours), so they go where they matter:
#   risky    (default) wait for Codex only on a Codex-risky PR: one that touches PROTECTED or
#            CODEX_RISKY paths, is over MAX_CHANGED_LINES, or changes secrets-looking lines.
#            Other PRs don't wait for it (an unresolved Codex comment still holds them).
#   required wait for Codex on every PR (the old rule).   off: never wait, never hold.
# When Codex is at its usage limit, or a PR has had CODEX_MAX_REQUESTS "@codex review" requests and
# its newest commit still has no review, Codex reviews it on the Pi instead (codex-backup-review.sh:
# the CLI signed in with the ChatGPT plan, no API key, the plan's general allowance). A clean review
# counts as Codex's; findings or no review hand the PR to the owner at once (CODEX_BACKUP=off: always).
# When Codex on the Pi can't review either (its plan allowance is used up too, or it isn't set up),
# Claude Code on the Pi reviews it the same way (claude-backup-review.sh: the CLI signed in with the
# Claude plan, no API key). CLAUDE_BACKUP=off skips that step.
# Either one installed but signed out (or failing on an expired sign-in) sends one Telegram message with the
# command that signs it in again, at most once a day per reviewer (backup-signin-check.sh).
# CODEX_GITHUB=off (repo variable, set by scripts/ci_switch.py on the Pi when Codex posts its usage-limit
# notice, and back to on once it finishes a review again) treats Codex as at its limit on every PR, so the
# gate goes straight to the review on the Pi instead of waiting for Codex to say so on each PR. A Codex
# review that is already in for HEAD_SHA, or still running on it, counts as before.
# A PR that goes to the owner anyway (protected files, secrets lines, the AI review's findings...) gets that review too, to read.
# Codex can also go quiet without a limit notice. When the checks wait runs out (CHECK_WAIT_MINUTES), every other
# check is green and Codex hasn't even started on HEAD_SHA for CODEX_SILENT_MINUTES since the commit or the
# newest "@codex review" ask, the review on the Pi runs too, instead of handing the PR to the owner unreviewed.
# Merging main into a PR (pr-update.yml) makes a new commit without changing the PR's own changes. When
# pr-diff-id.sh gives HEAD_SHA the same id as a commit Codex (or the review on the Pi) already reviewed, that
# review counts for HEAD_SHA: no new "@codex review" ask, no new review on the Pi. REVIEW_REUSE=off stops that.
# Codex comments nobody has answered yet are answered first (.github/scripts/codex-triage.py, free
# Gemini, owner's PRs only): a false finding gets the reason as a reply and its thread is resolved, so
# it no longer holds the merge; a real or unclear one gets a reply and stays open. CODEX_TRIAGE=off stops it.
CODEX_REVIEW="${CODEX_REVIEW:-risky}"
CODEX_MAX_REQUESTS="${CODEX_MAX_REQUESTS:-2}"
CODEX_BOT="${CODEX_BOT:-chatgpt-codex-connector}"
# Not protected, but code that runs with SSH keys, on runners or as root installs.
CODEX_RISKY='^hermes/ssh-mcp/|^hermes/ci/|^scripts/ci/|(^|/)install[^/]*\.(sh|ps1)$|^scripts/github_webhook\.py$'
CODEX_SKIP_AUTHORS='^(dependabot|github-actions|renovate)(\[bot\])?$'   # never ask Codex for these
CODEX_LIMIT_TEXT='reached your Codex usage limits'
codex_needed=1   # set in step 3
CODEX_BACKUP="${CODEX_BACKUP:-on}"
CLAUDE_BACKUP="${CLAUDE_BACKUP:-on}"
CODEX_REASK="${CODEX_REASK:-on}"
CODEX_GITHUB="${CODEX_GITHUB:-on}"
CODEX_SILENT_MINUTES="${CODEX_SILENT_MINUTES:-15}"
codex_asked_note=""   # set when the gate asked Codex for a review of HEAD_SHA
codex_backup_sha=""; codex_backup_rc=""; codex_backup_why=""; codex_backup_used=0; codex_silent_used=0
codex_backup_who="Codex on the Pi"   # or "Claude on the Pi" when Claude Code did the backup review
codex_raw=""; codex_tried="[]"; codex_cleared=""   # Codex threads, those sent to codex-triage, those it cleared
codex_reused_from=""   # set when Codex's review of an older commit with the same changes counts for HEAD_SHA

summary() { printf '%s\n' "$*" >> "${GITHUB_STEP_SUMMARY:-/dev/null}"; echo "$*"; }

# ---- Parking: free the Pi's gate runner while crucial checks wait in the Pi's queue ----
GATE_PARK="${GATE_PARK:-on}"
GATE_CONTEXT="ai-review-gate"   # the commit status a parked gate leaves; ci-alert.yml looks for it
parked=0; was_parked=0
gate_status() {   # $1 state, $2 description
  gh api -X POST "$API/statuses/$HEAD_SHA" -f state="$1" -f context="$GATE_CONTEXT" \
    -f description="$(head -c 140 <<<"$2")" -f target_url="$RUN_URL" >/dev/null 2>&1 \
    || echo "::warning::couldn't set the $GATE_CONTEXT status"
}
if [ "$GATE_PARK" != off ] && [ "$(gh api "$API/commits/$HEAD_SHA/statuses?per_page=100" \
     --jq "[.[] | select(.context == \"$GATE_CONTEXT\")][0].state // \"\"" 2>/dev/null)" = pending ]; then
  was_parked=1
fi
# a run that parked earlier leaves the status pending: clear it however this run ends, so ci-alert.yml
# stops waking the gate (a run that parks again keeps it pending)
gate_done() {
  local rc=$?
  if [ "$parked" = 0 ] && [ "$was_parked" = 1 ]; then
    if [ "$rc" = 0 ]; then gate_status success "Done"; else gate_status error "The gate failed; see its run"; fi
  fi
}
trap gate_done EXIT
park() {   # $1 the checks still waited for, one per line
  local names
  names=$(sed '/^$/d' <<<"$1" | paste -sd' ')
  parked=1
  gate_status pending "Waiting for: $names"
  summary "Waiting for: $(sed 's/[^ ]*/`&`/g' <<<"$names"). This job ends here so the Pi's gate runner is free for other PRs; ci-alert.yml runs it again when one of them finishes. It shows as cancelled, not passed, until then."
  cancel_own_run
  exit 0
}
# A parked job that just ended (exit 0) shows a green tick on the PR next to the pending status, and the tick
# reads as "the gate passed". Cancelling its own run makes the job show as cancelled instead. The run has only
# the review job and this one, and this one `needs: review`, so the review has always finished by now and
# nothing else is cancelled. ci-alert.yml's resume-gate re-runs a cancelled job like a finished one, and the
# review job's result is kept. It has to be force-cancel: this job's `if:` holds always(), and GitHub lets a
# running always() job finish after a plain cancel, so the job still ended green (2026-12-25, PR 633: the
# cancel was made, the job ran its 30 s and ended green, and only the run as a whole showed cancelled).
# A cancel lands in seconds; if it can't be made or doesn't land in GATE_CANCEL_WAIT seconds, the job ends
# as before (green, status pending), so the runner is held 30 s at most.
cancel_own_run() {
  [ -n "${RUN_ID:-}" ] || return 0
  if ! gh api -X POST "$API/actions/runs/$RUN_ID/force-cancel" >/dev/null 2>&1 \
     && ! gh api -X POST "$API/actions/runs/$RUN_ID/cancel" >/dev/null 2>&1; then
    echo "::warning::couldn't cancel this run: the job ends green although the gate is still waiting"
    return 0
  fi
  echo "Cancelling this run so the PR doesn't show a passed gate while it waits."
  sleep "${GATE_CANCEL_WAIT:-30}"
  echo "::warning::the cancel didn't land in ${GATE_CANCEL_WAIT:-30}s: the job ends green although the gate is still waiting"
}
# when this PR's gate first started (a re-run counts from the first attempt), for OPTIONAL_START_MINUTES
first_start() {
  local t=""
  [ -z "${RUN_ID:-}" ] || t=$(gh api "$API/actions/runs/$RUN_ID" --jq '.created_at // empty' 2>/dev/null || true)
  t=$( [ -n "$t" ] && date -d "$t" +%s 2>/dev/null || true)
  if [ -n "$t" ] && [ "$t" -le "$(date +%s)" ]; then echo "$t"; else date +%s; fi
}

telegram() {
  if [ -z "${TELEGRAM_BOT_TOKEN:-}" ] || [ -z "${TELEGRAM_CHAT_ID:-}" ]; then
    echo "Telegram secrets not set; skipping Telegram."; return 0
  fi
  curl -sS --fail -o /dev/null --max-time 20 \
    "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
    --data-urlencode "chat_id=${TELEGRAM_CHAT_ID}" \
    --data-urlencode "text=$1" \
    --data-urlencode "disable_web_page_preview=true" \
    || echo "::warning::Telegram message failed"
}

comment() { gh api "$API/issues/$PR/comments" -f body="$1" >/dev/null; }

# Tell the owner: PR comment (mention = GitHub notification) + Telegram. Never merges.
# GATE_NEEDS_YOU=off (repo variable, 🎛 Features → 🔎 "PR needs you" messages) drops the Telegram message;
# the PR comment still mentions the owner, so GitHub still notifies.
needs_owner() {   # $1 short reason, $2 markdown details
  summary "Not merged: $1"
  comment "@$OWNER **AI review gate: not merged.** $1

$2

[Gate run]($RUN_URL)"
  if [ "${GATE_NEEDS_YOU:-on}" = off ]; then
    echo "GATE_NEEDS_YOU is off: no Telegram message."
  else
    telegram "🔎 PR #$PR needs you: $1
$PR_TITLE
$(printf '%s' "$2" | sed -e 's/\*\*//g' -e 's/`//g' | head -c 2500)
$PR_URL"
  fi
  exit 0
}

# Codex is at its usage limit: its newest comment is the limit notice and nobody has asked again since
# (or CODEX_GITHUB=off: the switch on the Pi saw the limit on another PR).
codex_limited() {
  [ "$CODEX_GITHUB" != off ] || return 0
  gh api --paginate "$API/issues/$PR/comments?per_page=100" \
    | jq -es --arg bot "${CODEX_BOT}[bot]" --arg lim "$CODEX_LIMIT_TEXT" '
        (add // []) as $c
        | ([$c[] | select(.user.login == $bot)] | max_by(.created_at)) as $last
        | $last != null and ($last.body | contains($lim))
          and ([$c[] | select((.body | test("^\\s*@codex\\s+review")) and .created_at > $last.created_at)] | length == 0)' >/dev/null
}

# "@codex review" requests on this PR: how many, and whether one came after the PR's newest commit.
codex_requests() {
  local since
  since=$(gh api "$API/commits/$HEAD_SHA" --jq '.commit.committer.date // ""')
  gh api --paginate "$API/issues/$PR/comments?per_page=100" \
    | jq -rs --arg since "$since" '[add // [] | .[] | select(.body | test("^\\s*@codex\\s+review"))]
        | "\(length) \(any(.[]; .created_at >= $since))"'
}

# When Codex was last given the chance to review HEAD_SHA, in epoch seconds: the commit's time, or a later
# "@codex review" ask. Empty when it can't tell.
codex_quiet_since() {
  local since
  since=$(gh api "$API/commits/$HEAD_SHA" --jq '.commit.committer.date // ""')
  gh api --paginate "$API/issues/$PR/comments?per_page=100" \
    | jq -rs --arg since "$since" '[add // [] | .[] | select(.body | test("^\\s*@codex\\s+review")) | .created_at]
        + [$since] | map(select(. != "") | fromdateiso8601? // empty) | max // empty'
}

# Codex's GitHub review can't do HEAD_SHA: Codex on the Pi reviews it, once per commit, and when it
# can't, Claude Code on the Pi does. Returns 0 when it found nothing (Codex counts as done); holds on
# findings; returns 1 when neither could review (codex_backup_why says why).
backup_review() {   # backup_review <script> <out file>: runs it, prints "rc" then its reason / findings
  local rc=0 lock="${GATE_REVIEW_LOCK:-$HOME/.cache/gate-backup-review.lock}"
  # One review CLI at a time across the Pi's gate runners (install-pi-gate-runner.sh --second): they
  # share one Codex / Claude sign-in and the Pi's memory. Waits up to 20 minutes for the other one;
  # no flock or no lock file: run as before.
  if command -v flock >/dev/null 2>&1 && mkdir -p "$(dirname "$lock")" 2>/dev/null && : >> "$lock" 2>/dev/null; then
    CODEX_BACKUP_OUT="$2" CLAUDE_BACKUP_OUT="$2" flock -w 1200 "$lock" bash "$(dirname "$0")/$1" >&2 || rc=$?
  else
    CODEX_BACKUP_OUT="$2" CLAUDE_BACKUP_OUT="$2" bash "$(dirname "$0")/$1" >&2 || rc=$?
  fi
  local why; why="$(cat "$2" 2>/dev/null || true)"
  [ -n "$why" ] || [ "$rc" = 0 ] || why="the review stopped without saying why (exit $rc; see the gate run's log)."
  printf '%s\n%s.' "$rc" "$why"   # the dot keeps $(...) from eating the reason's last newline
}
backup_rc()  { printf '%s' "${1%%$'\n'*}"; }
backup_why() { local w="${1#*$'\n'}"; w="${w%.}"; printf '%s' "${w%$'\n'}"; }
codex_backup_run() {   # runs the backup review once per commit; sets codex_backup_rc / _why / _who
  [ "$CODEX_BACKUP" != off ] || return 1
  if [ "$codex_backup_sha" != "$HEAD_SHA" ]; then
    local res
    export BACKUP_SIGNIN_STATE="${RUNNER_TEMP:-/tmp}/backup-signin-state"
    : > "$BACKUP_SIGNIN_STATE"
    res=$(backup_review codex-backup-review.sh "${RUNNER_TEMP:-/tmp}/codex-backup.out")
    codex_backup_rc=$(backup_rc "$res"); codex_backup_why=$(backup_why "$res"); codex_backup_who="Codex on the Pi"
    if [ "$codex_backup_rc" != 0 ] && [ "$codex_backup_rc" != 1 ] && [ "$CLAUDE_BACKUP" != off ]; then
      res=$(backup_review claude-backup-review.sh "${RUNNER_TEMP:-/tmp}/claude-backup.out")
      case "$(backup_rc "$res")" in
        0|1) codex_backup_rc=$(backup_rc "$res"); codex_backup_why=$(backup_why "$res"); codex_backup_who="Claude on the Pi" ;;
        *) codex_backup_why="$codex_backup_why Claude on the Pi couldn't either: $(backup_why "$res")" ;;
      esac
    fi
    backup_signin_check
    codex_backup_sha="$HEAD_SHA"
  fi
}
# A backup reviewer whose sign-in lapsed gets you one Telegram message with the fix (backup-signin-check.sh).
backup_signin_check() {
  local args=() what n
  while read -r what n; do
    case "$what" in lapsed|ran) [ -z "$n" ] || args+=("--$what" "$n") ;; esac
  done < <(sort -u "$BACKUP_SIGNIN_STATE" 2>/dev/null)
  bash "$(dirname "$0")/backup-signin-check.sh" "${args[@]}" >&2 || true
}
codex_backup_ok() {
  codex_backup_run || return 1
  case "$codex_backup_rc" in
    0) codex_backup_used=1; codex_wait=""; codex_status="$codex_backup_who reviewed \`${HEAD_SHA:0:7}\`, no issues"
       codex_threads_check; return 0 ;;
    1) needs_owner "$codex_backup_who found possible issues." "$codex_backup_why

Codex's GitHub review couldn't do this commit, so $codex_backup_who reviewed it (its review comment is above). Fix the real ones and push; where it's wrong, merge it yourself (or ask Claude to check)." ;;
  esac
  return 1
}

# Codex's GitHub review can't do HEAD_SHA: it's at its usage limit, or it reviewed an older commit
# and the PR's "@codex review" budget is spent. Used for PRs that go to the owner anyway.
codex_github_out() {
  local n asked
  codex_state_get
  if codex_limited; then
    [ "$codex_sha" != "$HEAD_SHA" ] && return 0
    case "$codex_review_status" in failed|error|cancelled|canceled|timed_out) return 0 ;; esac
  fi
  [ -n "$codex_sha" ] && [ "$codex_sha" != "$HEAD_SHA" ] || return 1
  read -r n asked < <(codex_requests)
  [ "$asked" != "true" ] && [ "${n:-0}" -ge "$CODEX_MAX_REQUESTS" ]
}

# A PR that goes to the owner anyway still gets Codex's review on the Pi when its GitHub review is out,
# so the owner has it to read before merging. Prints the line for the owner's comment (or nothing).
codex_owner_backup_note() {
  [ "$CODEX_BACKUP" != off ] && codex_github_out || return 0
  codex_backup_run || return 0
  case "$codex_backup_rc" in
    0) printf '%s reviewed `%s` (its GitHub review is out): no issues found.' "$codex_backup_who" "${HEAD_SHA:0:7}" ;;
    1) printf '%s reviewed `%s` (its GitHub review is out) and found possible issues (its review comment is above):\n%s' "$codex_backup_who" "${HEAD_SHA:0:7}" "$codex_backup_why" ;;
    *) printf "Codex's GitHub review is out, and Codex on the Pi couldn't review it either: %s" "$codex_backup_why" ;;
  esac
}

codex_limit_owner() {
  codex_backup_ok && return 0
  needs_owner "Codex is at its usage limit, so it can't review this commit." \
    "Codex is needed here ($codex_why). Review it yourself (or ask Claude to), then merge it yourself. Once Codex's limit resets, a \`@codex review\` comment asks it again; then re-run the \`ai-review-gate\` job.$( [ -z "$codex_backup_why" ] || printf '\n\nCodex on the Pi couldn'"'"'t review it either: %s' "$codex_backup_why")"
}

# Codex's newest review state (its summary comment is edited in place as reviews run):
# sets codex_state (json or ""), codex_sha and codex_review_status.
codex_state_get() {
  codex_state=$(gh api --paginate "$API/issues/$PR/comments?per_page=100" \
    | jq -cs --arg bot "${CODEX_BOT}[bot]" '[add // [] | .[] | select(.user.login == $bot) | .body
        | (capture("codex-review-state:v1 (?<s>\\{.*\\}) -->") | .s | fromjson?) // empty] | last // empty')
  codex_sha=""; codex_review_status=""
  if [ -n "$codex_state" ]; then
    codex_sha=$(jq -r '.code_review.commit_sha // ""' <<<"$codex_state" 2>/dev/null || true)
    codex_review_status=$(jq -r '.code_review.status // ""' <<<"$codex_state" 2>/dev/null || true)
  elif gh api --paginate "$API/pulls/$PR/reviews?per_page=100" \
       | jq -es --arg bot "${CODEX_BOT}[bot]" --arg sha "$HEAD_SHA" \
           'any(add // [] | .[]; .user.login == $bot and .commit_id == $sha)' >/dev/null; then
    codex_sha="$HEAD_SHA"; codex_review_status="completed"   # no summary comment, but a Codex review of this commit
  fi
  # A finished review of an older commit with the same changes (main merged in since, the PR's own lines
  # untouched: pr-diff-id.sh) covers HEAD_SHA too, so it isn't asked again or sent to the Pi. Its comments
  # on that commit still hold the merge (codex_threads_check). REVIEW_REUSE=off: only HEAD_SHA's own review.
  codex_reused_from=""
  if [ -n "$codex_sha" ] && [ "$codex_sha" != "$HEAD_SHA" ] && [ "$codex_review_status" = completed ] \
     && same_changes "$codex_sha"; then
    codex_reused_from="$codex_sha"; codex_sha="$HEAD_SHA"
    echo "Codex reviewed ${codex_reused_from:0:7}, and ${HEAD_SHA:0:7} has the same changes (only main merged in): counting that review." >&2
  fi
}

# Do <sha> and HEAD_SHA change the same lines the same way (pr-diff-id.sh)? Ids are kept per commit for the run.
declare -A diff_ids=()
same_changes() {
  local c
  for c in "$1" "$HEAD_SHA"; do
    [ -n "${diff_ids[$c]+x}" ] || diff_ids[$c]=$(bash "$(dirname "$0")/pr-diff-id.sh" "$c" 2>/dev/null || true)
  done
  [ -n "${diff_ids[$1]}" ] && [ "${diff_ids[$1]}" = "${diff_ids[$HEAD_SHA]}" ]
}

# Ask Codex to review HEAD_SHA (see CODEX_REASK above). Returns 0 when it asked.
# Only after a finished review of an older commit: the first review comes by itself when the PR opens.
codex_reask() {
  local n asked
  [ "$CODEX_REASK" != off ] && [ "$CODEX_REVIEW" != off ] && [ "$codex_needed" = 1 ] || return 1
  ! [[ "$PR_AUTHOR" =~ $CODEX_SKIP_AUTHORS ]] || return 1
  codex_state_get
  [ -n "$codex_sha" ] && [ "$codex_sha" != "$HEAD_SHA" ] || return 1
  case "$codex_review_status" in completed|failed|error|cancelled|canceled|timed_out) ;; *) return 1 ;; esac
  codex_limited && return 1
  read -r n asked < <(codex_requests)
  [ "$asked" != "true" ] && [ "${n:-0}" -lt "$CODEX_MAX_REQUESTS" ] || return 1
  still_current
  comment "@codex review

<!-- codex-reask:v1 -->
Asked by the AI review gate: \`${HEAD_SHA:0:7}\` came after Codex's last review (\`${codex_sha:0:7}\`). Ask $((n + 1)) of $CODEX_MAX_REQUESTS on this PR." \
    || { echo "::warning::couldn't ask Codex for a review"; return 1; }
  codex_asked_note="Asked Codex to review \`${HEAD_SHA:0:7}\` (ask $((n + 1)) of $CODEX_MAX_REQUESTS)."
  summary "$codex_asked_note"
}

# Codex verdict for HEAD_SHA. Holds (needs_owner) on a failed review, a spent limit or request
# budget, or an unresolved Codex comment; sets codex_wait to what is still awaited, or "" when
# Codex is done and clear. On a PR that doesn't need Codex, only the unresolved-comment hold applies.
codex_check() {
  codex_wait=""; codex_status=""
  [ "$CODEX_REVIEW" = "off" ] && return 0
  [ "$codex_needed" = 1 ] || { codex_threads_check; return 0; }
  local state sha status sec_status n asked
  codex_state_get
  state="$codex_state"; sha="$codex_sha"; status="$codex_review_status"
  if [ "$sha" != "$HEAD_SHA" ]; then
    codex_status="latest Codex review is of \`${sha:0:7}\`${status:+ ($status)}"
    [ -n "$sha" ] || codex_status="no Codex review on this PR yet"
    codex_wait="codex-review"
    [ "$CODEX_REVIEW" = "risky" ] || return 0
    if codex_limited; then codex_limit_owner; return 0; fi
    # an older commit was reviewed, nobody asked again, and the request budget is spent
    if [ -n "$sha" ]; then
      read -r n asked < <(codex_requests)
      if [ "$asked" != "true" ] && [ "${n:-0}" -ge "$CODEX_MAX_REQUESTS" ]; then
        codex_backup_ok && return 0
        needs_owner "Codex has had its $CODEX_MAX_REQUESTS re-reviews on this PR." \
          "Codex is needed here ($codex_why), and $codex_status. To save Codex's limit, a PR gets at most $CODEX_MAX_REQUESTS \`@codex review\` requests. Check the changes since then yourself (or ask Claude to), then merge it yourself.$( [ -z "$codex_backup_why" ] || printf '\n\nCodex on the Pi couldn'"'"'t review it either: %s' "$codex_backup_why")"
      fi
    fi
    return 0
  fi
  case "$status" in
    completed) ;;
    failed|error|cancelled|canceled|timed_out)
      if codex_limited; then codex_limit_owner; return 0; fi
      needs_owner "the Codex review didn't finish." \
        "Codex reports \`$status\` for \`${HEAD_SHA:0:7}\`. Comment \`@codex review\` to try again, then re-run the \`ai-review-gate\` job (or merge it yourself)." ;;
    *) codex_status="Codex review of \`${HEAD_SHA:0:7}\` is ${status:-starting}"; codex_wait="codex-review"; return 0 ;;
  esac
  # a security review counts too, when one was started on this commit
  sec_status=$(jq -r --arg sha "$HEAD_SHA" 'select(.security_review.commit_sha == $sha) | .security_review.status // ""' <<<"${state:-null}" 2>/dev/null || true)
  case "$sec_status" in
    ''|completed) ;;
    failed|error|cancelled|canceled|timed_out)
      needs_owner "the Codex security review didn't finish." \
        "Codex reports \`$sec_status\` for its security review of \`${HEAD_SHA:0:7}\`. Comment \`@codex security review\` to try again, then re-run the \`ai-review-gate\` job (or merge it yourself)." ;;
    *) codex_status="Codex security review of \`${HEAD_SHA:0:7}\` is $sec_status"; codex_wait="codex-review"; return 0 ;;
  esac
  codex_threads_check
}

# Codex comments: the PR's review threads, raw GraphQL pages, in $codex_raw.
codex_threads_fetch() {
  if ! codex_raw=$(gh api graphql --paginate -F owner="${REPO%%/*}" -F name="${REPO#*/}" -F pr="$PR" -f query='
      query($owner: String!, $name: String!, $pr: Int!, $endCursor: String) {
        repository(owner: $owner, name: $name) { pullRequest(number: $pr) {
          reviewThreads(first: 100, after: $endCursor) {
            pageInfo { hasNextPage endCursor }
            nodes { id isResolved path
              comments(first: 1) { nodes { author { login } url body databaseId } }
              replies: comments(last: 20) { nodes { author { login } body } } }
          } } } }' 2>"${RUNNER_TEMP:-/tmp}/codex-graphql.err") \
     || ! jq -es 'all(.[]; (has("errors") | not) and (.data.repository.pullRequest.reviewThreads.nodes | type) == "array")' \
          <<<"$codex_raw" >/dev/null 2>&1; then
    needs_owner "couldn't read the Codex comments." "\`$( { cat "${RUNNER_TEMP:-/tmp}/codex-graphql.err" 2>/dev/null; printf '%s' "${codex_raw:-}"; } | head -c 300 | tr '\n' ' ')\`"
  fi
}

# Open Codex threads that nobody has answered yet (only Codex has written in them), not yet tried this run.
codex_untriaged() {
  jq -cs --arg bot "$CODEX_BOT" --argjson tried "$codex_tried" '
    [.[].data.repository.pullRequest.reviewThreads.nodes[]
     | select(.isResolved | not)
     | select(.comments.nodes[0].author.login as $a | $a == $bot or $a == ($bot + "[bot]"))
     | select(all((.replies.nodes // [])[]; .author.login == $bot or .author.login == ($bot + "[bot]")))
     | select(.id as $i | $tried | index($i) | not)
     | {thread_id: .id, comment_id: .comments.nodes[0].databaseId, url: .comments.nodes[0].url,
        path: .path, body: .comments.nodes[0].body}]' <<<"$codex_raw"
}

# Answer unanswered Codex comments (.github/scripts/codex-triage.py): false findings get the reason
# and are resolved, real or unclear ones get a reply and stay open. Only on the owner's own PRs, once
# per thread, and only with the free Gemini key that PR-Agent already uses. CODEX_TRIAGE=off turns it off.
codex_triage() {
  local todo out cmd=(python3 "$(dirname "$0")/codex-triage.py")
  [ -z "${CODEX_TRIAGE_CMD:-}" ] || read -ra cmd <<<"$CODEX_TRIAGE_CMD"   # tests
  [ "${CODEX_TRIAGE:-on}" != "off" ] && [ -n "${GEMINI_API_KEY:-}" ] && [ "$PR_AUTHOR" = "$OWNER" ] || return 0
  todo=$(codex_untriaged)
  [ "$(jq length <<<"$todo")" -gt 0 ] || return 0
  codex_tried=$(jq -c --argjson t "$todo" '. + [$t[].thread_id]' <<<"$codex_tried")
  printf '%s' "$todo" > "${RUNNER_TEMP:-/tmp}/codex-triage.json"
  # codex-triage keeps to its own time budget (CODEX_TRIAGE_BUDGET); this is the hard stop behind it
  out=$(timeout 420 "${cmd[@]}" "${RUNNER_TEMP:-/tmp}/codex-triage.json") \
    || echo "::warning::codex-triage failed or ran out of time; open Codex comments stay for a person"
  out=$(grep '^{' <<<"$out" || true)
  [ -n "$out" ] || return 0
  summary "Codex comments answered: $(jq -rs 'group_by(.verdict) | map("\(length) \(.[0].verdict)") | join(", ")' <<<"$out")."
  codex_cleared+=$(jq -r 'select(.resolved) | "- [\(.title)](\(.url)) in `\(.path)`: \(.reason)"' <<<"$out")$'\n'
  codex_threads_fetch
}

# Any unresolved Codex comment holds the merge, on this commit or an earlier one.
codex_threads_check() {
  local threads
  codex_threads_fetch
  codex_triage
  threads=$(jq -rs --arg bot "$CODEX_BOT" --arg mark "codex-triage:v1" '
    [.[].data.repository.pullRequest.reviewThreads.nodes[]
     | select(.isResolved | not) | . as $t | .comments.nodes[0] // empty
     | select(.author.login == $bot or .author.login == ($bot + "[bot]"))
     | (.body | split("\n") | map(select(test("\\S"))) | first // ""
        | gsub("!\\[[^\\]]*\\]\\([^)]*\\)"; "") | gsub("<[^>]+>"; "") | gsub("\\*"; "")
        | gsub("^\\s+|\\s+$"; "") | .[0:150]) as $title
     | ([($t.replies.nodes // [])[].body | capture($mark + " (?<j>\\{[^}]*\\})") | .j | fromjson? | .verdict]
        | last // "") as $v
     | "- [\(if $title == "" then "Codex comment" else $title end)](\(.url)) in `\($t.path)`\(
         {"valid": " (auto-check: looks real)", "unsure": " (auto-check: not sure)",
          "wrong": " (auto-check: not real, but the thread is still open)"}[$v] // "")"]
    | join("\n")' <<<"$codex_raw")
  if [ -n "$threads" ]; then
    needs_owner "Codex left comments that aren't resolved." "$threads

Fix the real ones. Where Codex is wrong, reply why and resolve the comment. Then re-run the \`ai-review-gate\` job, or merge it yourself.$( [ -z "$(sed '/^$/d' <<<"$codex_cleared")" ] || printf '\n\nResolved automatically as not real (unresolve one if you disagree):\n%s' "$(sed '/^$/d' <<<"$codex_cleared")")"
  fi
}

still_current() {
  [ "$(gh api "$API/pulls/$PR" --jq .head.sha)" = "$HEAD_SHA" ] || { echo "PR moved on to a newer commit; the newer run decides."; exit 0; }
}

# ---- 0. Docs-only PRs: text only, so no review or test can be broken by them -------
# DOCS_FAST_MERGE (repo variable, default on; 🎛 Features → 📚 Docs-only merge). The owner's own PR whose
# every changed file is plain docs (DOCS_ALLOW, and none in DOCS_DENY; a rename counts its old name too, so
# code renamed to .md doesn't pass) is approved and squash-merged once the secret scan has passed (docs can
# leak keys too). It doesn't wait for the AI review's verdict, Codex or the other checks. Exceptions:
#   - Markdown that is behaviour, not docs: agent instructions (CLAUDE.md, AGENTS.md, GEMINI.md), Claude's
#     skills (.claude/), Hermes's playbooks (hermes/ssh-mcp/, read as prompts), anything under .github/.
#   - .txt only under docs/ (config/pihole/*.txt and requirements.txt are config), pictures only under docs/
#     and never SVG (it can carry script), no HTML (docs/homelab.html, site/).
#   - Any file only the owner may merge (owner_only), such as scripts/steps/README.md.
#   - README.md and pi/README.md are read by a test (test_pi_units.NoOptScriptsTest), so the `scripts`
#     check must pass too when one of them changes.
# Anything else, a fork's PR (the workflow never runs on those), someone else's PR or the no-automerge
# label: the normal gate below.
DOCS_FAST_MERGE="${DOCS_FAST_MERGE:-on}"
DOCS_ALLOW='\.(md|markdown|rst)$|^docs/(.*/)?[^/]+\.(txt|png|jpe?g|gif|webp)$'
DOCS_DENY='^\.github/|^\.claude/|(^|/)(CLAUDE|AGENTS|GEMINI)\.md$|(^|/)(playbooks|prompts|skills)/|^hermes/ssh-mcp/|^site/'
DOCS_TEST_READS='^(README\.md|pi/README\.md)$'

docs_only_files() {   # prints the PR's files (old names of renames too) when every one is plain docs
  local f
  f=$(gh api "$API/pulls/$PR/files?per_page=100" --paginate --jq '.[] | .filename, (.previous_filename // empty)' | sort -u | sed '/^$/d')
  [ -n "$f" ] || return 1
  ! grep -vqE "$DOCS_ALLOW" <<<"$f" || return 1
  ! grep -qE "$DOCS_DENY" <<<"$f" || return 1
  [ -z "$(owner_only <<<"$f")" ] || return 1
  printf '%s\n' "$f"
}

docs_fast_merge() {
  [ "$DOCS_FAST_MERGE" != off ] || return 1
  [ "$PR_AUTHOR" = "$OWNER" ] || return 1
  local pr dfiles checks deadline runs row name bad waiting out
  pr=$(gh api "$API/pulls/$PR")
  ! jq -e --arg l "$OPT_OUT_LABEL" 'any(.labels[]; .name == $l)' <<<"$pr" >/dev/null || return 1
  dfiles=$(docs_only_files) || return 1
  checks="secrets"
  ! grep -qE "$DOCS_TEST_READS" <<<"$dfiles" || checks+=$'\nscripts'
  summary "Docs-only PR ($(wc -l <<<"$dfiles") files): merges once $(paste -sd' ' <<<"$checks" | sed 's/[^ ]*/`&`/g') passed. The AI review, Codex and the other checks aren't waited for."
  deadline=$(( $(date +%s) + CHECK_WAIT_MINUTES * 60 ))
  sleep 20   # let workflows triggered by the same push register their checks
  while :; do
    still_current
    runs=$(gh api "$API/commits/$HEAD_SHA/check-runs?per_page=100" \
      --jq '.check_runs | group_by(.name) | map(max_by(.started_at // "")) | .[] | [.name, .status, (.conclusion // "")] | @tsv')
    bad=""; waiting=""
    while IFS= read -r name; do
      row=$(awk -F'\t' -v n="$name" '$1 == n' <<<"$runs")
      if [ -z "$row" ] || [ "$(cut -f2 <<<"$row")" != completed ]; then waiting+="$name"$'\n'
      elif [ "$(cut -f3 <<<"$row")" != success ]; then bad+="- \`$name\`: $(cut -f3 <<<"$row")"$'\n'; fi
    done <<<"$checks"
    [ -z "$bad" ] || needs_owner "this docs-only PR's checks didn't pass." "$bad
The secret scan (\`secrets\`) looks for keys and tokens in every commit; \`scripts\` reads README.md and pi/README.md. Fix it and push, or merge it yourself."
    [ -n "$waiting" ] || break
    if [ "$GATE_PARK" != off ] && ! grep -qxvF -f <(cut -f1 <<<"$runs") <(sed '/^$/d' <<<"$waiting"); then
      park "$waiting"   # all of them are queued or running: free the runner until one finishes
    fi
    if [ "$(date +%s)" -ge "$deadline" ]; then
      needs_owner "this docs-only PR's checks didn't finish in ${CHECK_WAIT_MINUTES} min." \
        "Still waiting for: $(sed '/^$/d; s/.*/`&`/' <<<"$waiting" | paste -sd' '). They run on the Pi; re-run the \`ai-review-gate\` job once they're done, or merge it yourself."
    fi
    sleep 30
  done
  still_current
  for _ in 1 2 3 4 5; do
    pr=$(gh api "$API/pulls/$PR")
    [ "$(jq -r '.mergeable' <<<"$pr")" != "null" ] && break
    sleep 5
  done
  [ "$(jq -r '.state' <<<"$pr")" = open ] && [ "$(jq -r '.draft' <<<"$pr")" = false ] || { echo "PR isn't open and ready; nothing to do."; exit 0; }
  if [ "$(jq -r '.mergeable' <<<"$pr")" != true ] || ! [[ "$(jq -r '.mergeable_state' <<<"$pr")" =~ ^(clean|unstable|has_hooks|blocked)$ ]]; then
    needs_owner "this docs-only PR can't be merged as is." "mergeable: \`$(jq -r '.mergeable' <<<"$pr")\`, state: \`$(jq -r '.mergeable_state' <<<"$pr")\` (conflict or out of date?)."
  fi
  # an approval shows on the PR; GitHub only allows it with "Allow GitHub Actions to create and approve pull requests"
  gh api -X POST "$API/pulls/$PR/reviews" -f event=APPROVE -f commit_id="$HEAD_SHA" \
    -f body="Docs only (text, no code), and the secret scan passed: approved by the AI review gate." >/dev/null 2>&1 \
    || echo "::warning::couldn't approve (Settings → Actions → allow GitHub Actions to approve PRs); merging anyway"
  if ! out=$(gh api -X PUT "$API/pulls/$PR/merge" -f merge_method=squash -f sha="$HEAD_SHA" \
        -f commit_title="$PR_TITLE (#$PR)" 2>&1); then
    needs_owner "this docs-only PR's merge call failed." "\`$(head -c 300 <<<"$out")\`"
  fi
  summary "Merged docs-only #$PR."
  comment "✅ **Merged automatically: docs only.** Every change is plain text or a picture under \`docs/\`, and $(paste -sd' ' <<<"$checks" | sed 's/[^ ]*/`&`/g') passed. The AI review, Codex and the other checks aren't waited for on docs-only PRs (repo variable \`DOCS_FAST_MERGE\`, 🎛 Features in the bot). [Gate run]($RUN_URL)"
  # a merge made with GITHUB_TOKEN doesn't start docs-sync; it runs the docs check and the public copy's sync
  gh api -X POST "$API/actions/workflows/docs-sync.yml/dispatches" -f ref="$(gh api "$API" --jq .default_branch)" -f "inputs[pr]=$PR" >/dev/null \
    && summary "Started docs-sync for #$PR." \
    || echo "::warning::Couldn't start docs-sync; run it by hand with this PR's number."
  telegram "📝 Merged docs-only PR #$PR (secret scan passed)
$PR_TITLE
$PR_URL"
  exit 0
}

docs_fast_merge || true

# ---- 1. Did the review produce a result? -------------------------------------------
# A review cancelled because the PR got a newer commit (a push, or pr-update merging main into every open
# PR) isn't news: that commit's own run reviews it and decides. Without this, every open PR got a
# "not merged" note mentioning the owner each time main moved.
if [ "$REVIEW_RESULT" = cancelled ] && now_head=$(gh api "$API/pulls/$PR" --jq .head.sha 2>/dev/null) \
     && [ -n "$now_head" ] && [ "$now_head" != "$HEAD_SHA" ]; then
  echo "The AI review was cancelled and the PR moved on to a newer commit; the newer run decides."
  exit 0
fi
if [ "$REVIEW_RESULT" != "success" ] || [ -z "${REVIEW_JSON:-}" ] || ! jq -e 'type == "object" and length > 0' <<<"$REVIEW_JSON" >/dev/null 2>&1; then
  needs_owner "the AI review didn't finish." \
    "No review result (job: \`$REVIEW_RESULT\`). Check the model key/quota in the review job's log. Nothing is merged without a review."
fi

# ---- 2. Verdict: zero key issues AND security_concerns == "No" ----------------------
n_issues=$(jq '.key_issues_to_review
  | if type == "array" then length
    elif . == null then 999
    elif (type == "string" and (gsub("\\s";"") | ascii_downcase | IN("", "no", "none"))) then 0
    else 1 end' <<<"$REVIEW_JSON")
security=$(jq -r '.security_concerns // "MISSING" | tostring' <<<"$REVIEW_JSON" | tr -d '[:space:]' | tr '[:upper:]' '[:lower:]')

if [ "$n_issues" != "0" ] || ! [[ "$security" =~ ^no\.?$ ]]; then
  details=$(jq -r '
    ([.key_issues_to_review[]? | objects
      | "- **\((.issue_header // "Issue") | tostring | gsub("^\\s+|\\s+$";""))** in `\((.relevant_file // "?") | tostring | gsub("\\s";""))`: \((.issue_content // "") | tostring | gsub("^\\s+|\\s+$";"") | .[0:300])"]
     | join("\n")),
    (if ((.security_concerns // "No") | tostring | gsub("^\\s+|\\s+$";"") | test("^(?i)no\\.?$")) then empty
     else "- **Security:** \(.security_concerns | tostring | gsub("^\\s+|\\s+$";"") | .[0:400])" end)
  ' <<<"$REVIEW_JSON" | sed '/^$/d')
  [ -n "$details" ] || details="The review's verdict wasn't clearly \"no issues\" (issues: $n_issues, security: $security)."
  # handed to the owner after step 3, so a Codex-risky PR still gets Codex's (or the Pi's) review to read
  ai_issues="$details"
else
  ai_issues=""
  summary "AI review: no issues, no security concerns."
fi

# ---- 3. Is this PR allowed to merge itself? -----------------------------------------
pr_json=$(gh api "$API/pulls/$PR")
files=$(gh api "$API/pulls/$PR/files?per_page=100" --paginate --jq '.[] | .filename, (.previous_filename // empty)' | sort -u)
reasons=()
[ "$PR_AUTHOR" = "$OWNER" ] || reasons+=("- opened by \`$PR_AUTHOR\`, not \`$OWNER\`")
if jq -e --arg l "$OPT_OUT_LABEL" 'any(.labels[]; .name == $l)' <<<"$pr_json" >/dev/null; then
  reasons+=("- has the \`$OPT_OUT_LABEL\` label")
fi
lines=$(jq '.additions + .deletions' <<<"$pr_json")
[ "$lines" -le "$MAX_CHANGED_LINES" ] || reasons+=("- $lines changed lines (auto-merge limit $MAX_CHANGED_LINES), so the review may not have seen it all")
prot=$(owner_only <<<"$files")
[ -z "$prot" ] || reasons+=("- touches files only you may merge (CI, deploy, containers, installers, AI instructions, secrets...): $(sed 's/.*/`&`/' <<<"$prot" | paste -sd' ')")
no_patch=$(gh api "$API/pulls/$PR/files?per_page=100" --paginate --jq '.[] | select(.patch == null and .changes > 0) | .filename')
[ -z "$no_patch" ] || reasons+=("- has files without a reviewable diff: $(sed 's/.*/`&`/' <<<"$no_patch" | paste -sd' ')")
secret_files=$(gh api "$API/pulls/$PR/files?per_page=100" --paginate \
  --jq '.[] | select((.patch // "") | split("\n") | map(select(test("^[+-]") and (test("^(\\+\\+\\+|---) ") | not))) | any(test("'"$SECRET_WORDS"'"; "i"))) | .filename')
[ -z "$secret_files" ] || reasons+=("- changes lines that look like secrets handling in: $(sed 's/.*/`&`/' <<<"$secret_files" | paste -sd' ')")

# Does a Codex review count for this PR? (see CODEX_REVIEW above)
codex_why=""
risky_files=$(grep -iE "$PROTECTED|$CODEX_RISKY" <<<"$files" || true)
[ -z "$risky_files" ] || codex_why="touches $(head -3 <<<"$risky_files" | sed 's/.*/`&`/' | paste -sd' ')$( [ "$(wc -l <<<"$risky_files")" -le 3 ] || echo ' and more')"
[ "$lines" -le "$MAX_CHANGED_LINES" ] || codex_why="${codex_why:+$codex_why, }$lines changed lines"
[ -z "$secret_files" ] || codex_why="${codex_why:+$codex_why, }secrets-looking lines"
case "$CODEX_REVIEW" in
  off) codex_needed=0 ;;
  required) codex_needed=1; codex_why="${codex_why:-CODEX_REVIEW is required}" ;;
  *) if [ -n "$codex_why" ] && ! [[ "$PR_AUTHOR" =~ $CODEX_SKIP_AUTHORS ]]; then codex_needed=1; else codex_needed=0; fi ;;
esac
if [ "$codex_needed" = 1 ]; then
  codex_hint="Codex: needed here ($codex_why). Wait for its review of the newest commit; ask again with \`@codex review\` only after fixing every finding in one push (at most $CODEX_MAX_REQUESTS asks per PR)."
  # a PR that goes to the owner is asked now; one the gate may merge, once its other checks are green (step 5)
  if [ ${#reasons[@]} -gt 0 ] || [ -n "$ai_issues" ]; then
    if codex_reask; then
      codex_hint="Codex: needed here ($codex_why). $codex_asked_note"
    else
      backup_note=$(codex_owner_backup_note)
      [ -z "$backup_note" ] || codex_hint="Codex: needed here ($codex_why). $backup_note"
    fi
  fi
else
  codex_hint="Codex: not needed here$( [ "$CODEX_REVIEW" = off ] && echo ' (the Codex wait is off)' || echo ' (no Codex-risky files)'). Don't ask it to review; Claude's or your review is enough."
fi
summary "$codex_hint"

if [ -n "$ai_issues" ]; then
  needs_owner "the AI review found possible issues." "$ai_issues

Full review: the **PR Reviewer Guide** comment above.$( [ ${#reasons[@]} -eq 0 ] || printf '\n\nIt would need your merge anyway:\n%s' "$(printf '%s\n' "${reasons[@]}")")

$codex_hint"
fi

if [ ${#reasons[@]} -gt 0 ]; then
  needs_owner "the AI review is clean, but this PR needs your merge." "$(printf '%s\n' "${reasons[@]}")

$codex_hint"
fi

# ---- 4. Mandatory checks for the changed files --------------------------------------
[ -r "$RULES" ] || needs_owner "the mandatory checks list is missing." "\`$RULES\` wasn't found, so nothing is merged automatically."
# "<name>\t<crucial|optional>"; a check listed both ways counts as crucial
rules=$(
  while IFS=$'\t' read -r pat name tier; do
    case "$pat" in ''|'#'*) continue ;; esac
    [ -n "$name" ] || continue
    [ "${tier:-crucial}" = optional ] || tier=crucial
    if grep -qE -- "$pat" <<<"$files"; then printf '%s\t%s\n' "$name" "$tier"; fi
  done < "$RULES" | sort -u
)
required=$(awk -F'\t' '$2 == "crucial" {print $1}' <<<"$rules" | sort -u)
optional_req=$(awk -F'\t' '$2 == "optional" {print $1}' <<<"$rules" | sort -u | grep -vxF -f <(printf '%s\n' "$required") || true)
summary "Mandatory checks: $( [ -n "$required" ] && paste -sd' ' <<<"$required" || echo none)$( [ -z "$optional_req" ] || echo "; optional, skipped if the PC is off: $(paste -sd' ' <<<"$optional_req")")."

# ---- 5. Wait for every check on this commit: mandatory ones must pass ---------------
gate_start=$(first_start)
deadline=$(( $(date +%s) + CHECK_WAIT_MINUTES * 60 ))
stable=0
skipped=""
sleep 20   # let workflows triggered by the same push register their checks
while :; do
  still_current
  # newest run per check name, so a re-run replaces an older result
  runs=$(gh api "$API/commits/$HEAD_SHA/check-runs?per_page=100" \
    --jq '.check_runs | group_by(.name) | map(max_by(.started_at // "")) | .[] | [.name, .status, (.conclusion // "")] | @tsv' \
    | awk -F'\t' -v self="$SELF_CHECKS" '$1 !~ self')
  statuses=$(gh api "$API/commits/$HEAD_SHA/statuses?per_page=100" --jq '[.[]] | unique_by(.context) | .[] | [.context, .state] | @tsv' \
    | awk -F'\t' -v me="$GATE_CONTEXT" '$1 != me')
  failed=$(awk -F'\t' '$2 == "completed" && $3 !~ /^(success|neutral|skipped)$/ {print "- `" $1 "`: " $3}' <<<"$runs"
           awk -F'\t' '$2 ~ /^(failure|error)$/ {print "- `" $1 "`: " $2}' <<<"$statuses")
  [ -z "$failed" ] || needs_owner "the AI review is clean, but other checks failed." "$failed"
  missing=""; req_bad=""
  while IFS= read -r name; do
    [ -n "$name" ] || continue
    row=$(awk -F'\t' -v n="$name" '$1 == n' <<<"$runs")
    if [ -z "$row" ]; then
      missing+="$name"$'\n'
    elif [ "$(cut -f2 <<<"$row")" = "completed" ] && [ "$(cut -f3 <<<"$row")" != "success" ]; then
      req_bad+="- \`$name\`: $(cut -f3 <<<"$row") (mandatory, must pass)"$'\n'
    fi
  done <<<"$required"
  [ -z "$req_bad" ] || needs_owner "a mandatory check didn't pass." "$req_bad"
  missing=$(sed '/^$/d' <<<"$missing")
  codex_check
  # optional checks: wait while one runs; one that never started (the PC is off) is skipped after
  # OPTIONAL_START_MINUTES. Crucial ones are always waited for.
  opt_late=$(( $(date +%s) - gate_start >= OPTIONAL_START_MINUTES * 60 ))
  pending=""; skipped=""
  while IFS=$'\t' read -r name status _; do
    [ -n "$name" ] && [ "$status" != "completed" ] || continue
    if grep -qxF -- "$name" <<<"$required" || [ "$status" = "in_progress" ] || [ "$opt_late" -eq 0 ]; then
      pending+="$name"$'\n'
    else
      skipped+="$name"$'\n'
    fi
  done <<<"$runs"
  while IFS= read -r name; do
    [ -n "$name" ] || continue
    awk -F'\t' -v n="$name" '$1 == n {f=1} END {exit !f}' <<<"$runs" && continue
    if [ "$opt_late" -eq 0 ]; then pending+="$name"$'\n'; else skipped+="$name"$'\n'; fi
  done <<<"$optional_req"
  pending=$(awk -F'\t' '$2 == "pending" {print $1}' <<<"$statuses"; printf '%s\n' "$pending" "$missing" "$codex_wait")
  pending=$(sed '/^$/d' <<<"$pending")
  skipped=$(sed '/^$/d' <<<"$skipped" | sort -u)
  # a crucial check is queued or running on the Pi and nothing else needs watching here: free the runner
  if [ "$GATE_PARK" != off ] && [ -n "$pending" ] && [ -z "$codex_wait" ] && [ -z "$missing" ] \
     && grep -qxF -f <(printf '%s\n' "$required" | sed '/^$/d') <<<"$pending"; then
    park "$pending"
  fi
  # everything else is green and only Codex is missing: ask it for this commit (once; see CODEX_REASK)
  [ "$pending" = "codex-review" ] && [ -z "$codex_asked_note" ] && codex_reask || true
  if [ -z "$pending" ]; then
    stable=$((stable + 1)); [ "$stable" -ge 2 ] && break
  else
    stable=0
  fi
  if [ -n "$pending" ] && [ "$(date +%s)" -ge "$deadline" ]; then
    [ -z "$missing" ] || needs_owner "a mandatory check never ran." \
      "Never started on this commit: $(sed 's/.*/`&`/' <<<"$missing" | paste -sd' '). Nothing is merged without it."
    others=$(grep -vx 'codex-review' <<<"$pending" || true)
    # only Codex is missing and it hasn't started on this commit: once it has been quiet
    # CODEX_SILENT_MINUTES, the review on the Pi stands in (see CODEX_SILENT_MINUTES above)
    if [ -n "$codex_wait" ] && [ -z "$others" ] && [ "$CODEX_BACKUP" != off ] && [ "$codex_sha" != "$HEAD_SHA" ]; then
      quiet=$(codex_quiet_since || true)
      if [ "$(date +%s)" -lt $(( ${quiet:-0} + CODEX_SILENT_MINUTES * 60 )) ]; then sleep 30; continue; fi
      summary "Codex hasn't started a review of \`${HEAD_SHA:0:7}\` (no limit notice either); the review on the Pi runs instead."
      if codex_backup_ok; then codex_silent_used=1; break; fi
    fi
    [ -z "$codex_wait" ] || needs_owner "the Codex review of this commit isn't in after ${CHECK_WAIT_MINUTES} min." \
      "Now: $codex_status.$( [ -z "$others" ] || echo " Checks also still running: $(sed 's/.*/`&`/' <<<"$others" | paste -sd' ').") Codex doesn't re-review new pushes by itself: comment \`@codex review\`, then re-run the \`ai-review-gate\` job once it's done (or merge it yourself). Nothing is merged without it.$( [ -z "$codex_backup_why" ] || printf '\n\nThe review on the Pi couldn'"'"'t stand in either: %s' "$codex_backup_why")"
    needs_owner "the AI review is clean, but checks were still running after ${CHECK_WAIT_MINUTES} min." \
      "Still running: $(sed 's/.*/`&`/' <<<"$pending" | paste -sd' '). Merge it yourself, or re-run this workflow."
  fi
  sleep 30
done
summary "Checks: all green$( [ -n "$runs" ] || echo ' (none)'), mandatory ones passed."
skip_note=""
if [ -n "$skipped" ]; then
  skip_note="Skipped (the PC's runners didn't start them in ${OPTIONAL_START_MINUTES} min, so the PC is probably off): $(sed 's/.*/`&`/' <<<"$skipped" | paste -sd' '). They run when it's back, and you get a Telegram if one fails."
  summary "$skip_note"
fi
if [ "$CODEX_REVIEW" = "off" ]; then codex_note="Codex wait is off"
elif [ "$codex_silent_used" = 1 ]; then codex_note="$codex_backup_who reviewed \`${HEAD_SHA:0:7}\` with no issues (Codex didn't start a review in time)"
elif [ "$codex_backup_used" = 1 ]; then codex_note="$codex_backup_who reviewed \`${HEAD_SHA:0:7}\` with no issues (its GitHub review was out)"
elif [ "$codex_needed" = 1 ] && [ -n "${codex_reused_from:-}" ]; then
  codex_note="Codex reviewed \`${codex_reused_from:0:7}\` with no open comments, and \`${HEAD_SHA:0:7}\` has the same changes (only main merged in)"
elif [ "$codex_needed" = 1 ]; then codex_note="Codex reviewed \`${HEAD_SHA:0:7}\` with no open comments"
else codex_note="no Codex review needed, no open Codex comments"; fi
summary "Codex: $codex_note."
codex_cleared=$(sed '/^$/d' <<<"$codex_cleared")
cleared_note=""
if [ -n "$codex_cleared" ]; then
  cleared_note="Codex comments answered and resolved automatically as not real (unresolve one if you disagree):
$codex_cleared"
  summary "$cleared_note"
fi

# ---- 6. Merge ---------------------------------------------------------------------
still_current
for _ in 1 2 3 4 5; do
  pr_json=$(gh api "$API/pulls/$PR")
  [ "$(jq -r '.mergeable' <<<"$pr_json")" != "null" ] && break
  sleep 5
done
# same reading as pr-update.py: case and spaces don't matter ("Off" stops it too)
pr_update=$(printf '%s' "${PR_UPDATE:-}" | tr -d '[:space:]' | tr '[:upper:]' '[:lower:]')
state=$(jq -r '.state' <<<"$pr_json"); draft=$(jq -r '.draft' <<<"$pr_json")
mergeable=$(jq -r '.mergeable' <<<"$pr_json"); mstate=$(jq -r '.mergeable_state' <<<"$pr_json")
[ "$state" = "open" ] && [ "$draft" = "false" ] || { echo "PR is $state (draft=$draft); nothing to do."; exit 0; }
if [ "$mergeable" != "true" ] || ! [[ "$mstate" =~ ^(clean|unstable|has_hooks)$ ]]; then
  # in conflict with main (or behind it): pr-update.yml merges main in and fixes the conflict, then this PR's
  # checks and this gate run again on its new commit. It tells you itself when it can't. PR_UPDATE=off: you.
  if [[ "$mstate" =~ ^(dirty|behind)$ ]] && [ "$pr_update" != off ] \
     && gh api -X POST "$API/actions/workflows/pr-update.yml/dispatches" \
          -f ref="$(gh api "$API" --jq .default_branch)" -f "inputs[pr]=$PR" -f "inputs[gate_head]=$HEAD_SHA" >/dev/null 2>&1; then
    summary "#$PR can't merge as is (state: \`$mstate\`): started pr-update to bring it up to date with main. Its checks and this gate run again on the new commit."
    exit 0
  fi
  needs_owner "the AI review is clean, but GitHub can't merge it as is." "mergeable: \`$mergeable\`, state: \`$mstate\` (conflict or out of date?)."
fi

if ! out=$(gh api -X PUT "$API/pulls/$PR/merge" -f merge_method=merge -f sha="$HEAD_SHA" \
      -f commit_title="Merge pull request #$PR (AI review: no issues)" 2>&1); then
  needs_owner "the AI review is clean, but the merge call failed." "\`$(head -c 300 <<<"$out")\`"
fi
summary "Merged #$PR."
comment "✅ **Merged automatically**: the AI review found no issues, the mandatory checks ($( [ -n "$required" ] && sed 's/.*/`&`/' <<<"$required" | paste -sd' ' || echo none)) passed, $( [ -n "$skipped" ] && echo "all other checks that ran" || echo "all other checks") passed and $( [ "$CODEX_REVIEW" = "off" ] && echo "the Codex wait is off" || { [ "$codex_backup_used" = 1 ] && echo "$codex_note" || { [ "$codex_needed" = 1 ] && echo "Codex reviewed it with no open comments" || echo "no Codex review was needed and none is open"; }; }). [Gate run]($RUN_URL)$( [ -z "$skip_note" ] || printf '\n\n%s' "$skip_note")$( [ -z "$cleared_note" ] || printf '\n\n%s' "$cleared_note")"

# Merges made with GITHUB_TOKEN don't fire push workflows, so start the push-only ones ourselves.
default_branch="$(gh api "$API" --jq .default_branch)"
gh api -X POST "$API/actions/workflows/pi-webhook-deploy.yml/dispatches" -f ref="$default_branch" \
  && summary "Started the Pi deploy (pi-webhook-deploy) on the default branch." \
  || echo "::warning::Couldn't start pi-webhook-deploy; the Pi won't pull this merge until the next deploy."
if grep -qE '^hermes/ssh-mcp/' <<<"$files"; then
  gh api -X POST "$API/actions/workflows/hermes-image.yml/dispatches" -f ref="$default_branch" \
    && summary "Started hermes-image on the default branch." \
    || echo "::warning::Couldn't start hermes-image; run it by hand."
fi
# docs-sync listens for merged PRs, which this merge doesn't fire either. It skips docs-only PRs itself.
if [ -f .github/workflows/docs-sync.yml ] || gh api "$API/actions/workflows/docs-sync.yml" >/dev/null 2>&1; then
  gh api -X POST "$API/actions/workflows/docs-sync.yml/dispatches" -f ref="$default_branch" -f "inputs[pr]=$PR" \
    && summary "Started docs-sync for #$PR." \
    || echo "::warning::Couldn't start docs-sync; run it by hand with this PR's number."
fi

# keep the other open PRs up to date with what just merged (pr-update.yml; push workflows don't fire here)
if [ "$pr_update" != off ]; then
  gh api -X POST "$API/actions/workflows/pr-update.yml/dispatches" -f ref="$default_branch" >/dev/null 2>&1 \
    && summary "Started pr-update for the other open PRs." \
    || echo "::warning::Couldn't start pr-update; the other open PRs catch up on the next push to main."
fi

telegram "✅ Merged PR #$PR (AI review: no issues, checks green, $codex_note)
$PR_TITLE$( [ -z "$skipped" ] || printf '\n⏭ Skipped, PC off: %s' "$(paste -sd' ' <<<"$skipped")")$( [ -z "$codex_cleared" ] || printf '\n🤖 Codex comments resolved as not real: %s' "$(grep -c . <<<"$codex_cleared")")
$PR_URL"
