#!/usr/bin/env bash
# ==============================================================================
#  auto-update.sh: keep the PC's git repos up to date with GitHub, like the Pi's auto-update
#
#  Run every 5 minutes and shortly after boot by the systemd user timer pc-auto-update.timer
#  (install once per OS, as your normal user: bash pc/install-auto-update.sh), on Omarchy and inside
#  WSL on Windows (Hermes). Or by hand:
#      bash pc/auto-update.sh            update now
#      bash pc/auto-update.sh --status   what the last run did, and any step left for you
#      bash pc/auto-update.sh --done     you've done those steps: clear the list
#
#  Repos: this one, plus one path per line in ~/.config/pc-auto-update/repos
#  (bash pc/install-auto-update.sh --add ~/some/repo). For each one it:
#  1. leaves it alone if it's on another branch than the remote's default one (main), your work there
#     is yours: only the default branch is updated
#  2. refuses if tracked files have local edits (nothing is lost; it retries on the next run)
#  3. fetches and fast-forwards (never merges, never resets); a repo with local commits that GitHub
#     doesn't have, or that has gone a different way, is left alone and reported
#  For this repo, after an update that changed them, it also:
#  4. copies the new hermes-status.py / Ollama relay (WSL) to ~/.local/bin and restarts their units
#     (only where the Hermes installer put them)
#  5. rewrites its own timer if pc/install-auto-update.sh changed
#  6. lists the steps it doesn't do by itself because they need sudo or the installer's answers
#     (Hermes units, the CI runners, /pc power): --status shows them, and Telegram if set up
#  The cluster itself isn't touched here: Argo CD keeps Hermes equal to main from GitHub.
#
#  Telegram (optional): TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in ~/.config/pc-auto-update/env
#  (chmod 600). Failures are sent once (again after 6 h), a step for you once per update.
#
#  Env: PC_AUTO_UPDATE_CONF (~/.config/pc-auto-update), PC_AUTO_UPDATE_STATE (~/.local/state/pc-auto-update),
#       PC_AUTO_UPDATE_FETCH_TIMEOUT (120 seconds)
# ==============================================================================
set -uo pipefail

# Everything runs from main(), which bash reads whole before it starts: a fast-forward that rewrites
# this file mid-run can't make bash read half of the new copy. The next run uses the new copy.
main() {
  local self_repo conf state
  self_repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
  self_repo="$(git -C "$self_repo" rev-parse --show-toplevel 2>/dev/null || echo "$self_repo")"
  conf="${PC_AUTO_UPDATE_CONF:-${XDG_CONFIG_HOME:-$HOME/.config}/pc-auto-update}"
  state="${PC_AUTO_UPDATE_STATE:-${XDG_STATE_HOME:-$HOME/.local/state}/pc-auto-update}"
  FETCH_TIMEOUT="${PC_AUTO_UPDATE_FETCH_TIMEOUT:-120}"
  [[ "$FETCH_TIMEOUT" =~ ^[0-9]+$ && "$FETCH_TIMEOUT" -gt 0 ]] || FETCH_TIMEOUT=120
  SELF_REPO="$self_repo"; STATE="$state"; CONF="$conf"
  mkdir -p "$STATE" || { echo "✘ can't create $STATE"; exit 1; }

  case "${1:-}" in
    --status) show_status; exit 0 ;;
    --done) rm -f "$STATE/todo"; echo "✔ Steps list cleared."; exit 0 ;;
    "") ;;
    *) echo "Usage: bash $0 [--status | --done]"; exit 2 ;;
  esac

  # one run at a time (a slow fetch must not overlap the next timer run)
  exec 9>"$STATE/lock"
  if command -v flock >/dev/null && ! flock -n 9; then echo "▸ another run is still going"; exit 0; fi

  load_env
  local summary="$STATE/last-run" failed=0 repo
  : > "$summary.new"
  printf 'run %s\n' "$(date '+%F %T')" >> "$summary.new"
  while IFS= read -r repo; do
    [[ -n "$repo" ]] || continue
    if ! update_repo "$repo" >> "$summary.new"; then failed=1; fi
  done < <(repo_list)
  mv -f "$summary.new" "$summary"
  cat "$summary"
  return "$failed"
}

say() { echo "▸ $*" >&2; }

load_env() {   # Telegram settings only; any other line is ignored
  TG_TOKEN=""; TG_CHAT=""
  local f="$CONF/env"
  [[ -f "$f" ]] || return 0
  TG_TOKEN=$(grep -E '^TELEGRAM_BOT_TOKEN=' "$f" | tail -1 | cut -d= -f2- | tr -d '"'"'"' \r')
  TG_CHAT=$(grep -E '^TELEGRAM_CHAT_ID=' "$f" | tail -1 | cut -d= -f2- | tr -d '"'"'"' \r')
}

notify() {   # Telegram message, only when set up
  [[ -n "$TG_TOKEN" && -n "$TG_CHAT" ]] || return 0
  curl -s -m 15 "https://api.telegram.org/bot${TG_TOKEN}/sendMessage" \
    --data-urlencode "chat_id=${TG_CHAT}" --data-urlencode "text=$1" >/dev/null 2>&1 || true
}

host_label() {   # "WSL", or the Linux side's os-release NAME, for the messages
  if grep -qi microsoft /proc/version 2>/dev/null; then echo "WSL"
  else (. /etc/os-release 2>/dev/null && echo "${NAME:-Linux}") || echo Linux; fi
}

key_of() { printf '%s' "$1" | md5sum | cut -c1-16; }

# The same failure for a repo is sent once, and again after 6 h; a later good run says it works again.
report_failure() {   # repo message
  local f="$STATE/error-$(key_of "$1")" sig
  sig=$(key_of "$2")
  if [[ ! -f "$f" || "$(cut -d' ' -f1 "$f" 2>/dev/null)" != "$sig" \
        || $(( $(date +%s) - $(cut -d' ' -f2 "$f" 2>/dev/null || echo 0) )) -gt 21600 ]]; then
    notify "🔄❌ PC auto-update ($(host_label)) failed for $(basename "$1"): $2"
    echo "$sig $(date +%s)" > "$f"
  fi
}
report_ok() {   # repo
  local f="$STATE/error-$(key_of "$1")"
  if [[ -f "$f" ]]; then rm -f "$f"; notify "✅ PC auto-update ($(host_label)) works again for $(basename "$1")."; fi
}

repo_list() {   # this repo first, then the extra ones, each once
  {
    echo "$SELF_REPO"
    [[ -f "$CONF/repos" ]] && sed -e 's/#.*//' -e 's/[[:space:]]*$//' -e 's/^[[:space:]]*//' "$CONF/repos" \
      | sed "s|^~|$HOME|"
  } | awk 'NF && !seen[$0]++'
}

default_branch() {   # remote → its default branch name (origin/HEAD, else main or master)
  local r="$1" ref
  ref=$(git symbolic-ref -q --short "refs/remotes/$r/HEAD" 2>/dev/null) && { echo "${ref#"$r"/}"; return; }
  for b in main master; do
    git show-ref -q --verify "refs/remotes/$r/$b" && { echo "$b"; return; }
  done
  echo main
}

# One repo: prints one result line ("OK|SKIP|FAIL <repo>: text"); returns 1 only on FAIL.
update_repo() {
  local repo="$1" name branch upstream remote rbranch want old new out
  name="$repo"
  if ! git -C "$repo" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    echo "FAIL $name: not a git repo"; report_failure "$repo" "not a git repo (fix ~/.config/pc-auto-update/repos)"; return 1
  fi
  repo=$(git -C "$repo" rev-parse --show-toplevel)
  branch=$(git -C "$repo" symbolic-ref -q --short HEAD) || { echo "SKIP $name: detached HEAD, left alone"; return 0; }
  upstream=$(git -C "$repo" rev-parse -q --abbrev-ref --symbolic-full-name '@{u}' 2>/dev/null) \
    || { echo "SKIP $name: branch $branch tracks nothing, left alone"; return 0; }
  remote=${upstream%%/*}; rbranch=${upstream#*/}
  want=$(cd "$repo" && default_branch "$remote")
  if [[ "$rbranch" != "$want" ]]; then
    echo "SKIP $name: on $branch, not $want: left alone"; return 0
  fi

  if [[ -n "$(git -C "$repo" status --porcelain --untracked-files=no 2>/dev/null)" ]]; then
    local files; files=$(git -C "$repo" status --short --untracked-files=no | head -5 | tr '\n' ' ')
    echo "FAIL $name: local edits block the update: $files(commit or git stash them)"
    report_failure "$repo" "local edits block the update: $files
Commit or stash them (git stash); it tries again by itself."
    return 1
  fi

  if ! out=$(GIT_TERMINAL_PROMPT=0 GIT_SSH_COMMAND="${GIT_SSH_COMMAND:-ssh -o BatchMode=yes}" \
             timeout "$FETCH_TIMEOUT" git -C "$repo" fetch --quiet "$remote" "$rbranch" 2>&1); then
    out=$(printf '%s' "$out" | tail -2 | tr '\n' ' ')
    echo "FAIL $name: can't fetch $remote/$rbranch: $out"
    report_failure "$repo" "can't fetch $remote/$rbranch: $out"
    return 1
  fi

  old=$(git -C "$repo" rev-parse HEAD)
  new=$(git -C "$repo" rev-parse '@{u}')
  if [[ "$old" == "$new" ]]; then
    report_ok "$repo"; echo "OK $name: up to date ($(git -C "$repo" rev-parse --short HEAD))"; return 0
  fi
  if git -C "$repo" merge-base --is-ancestor "$new" "$old"; then
    report_ok "$repo"; echo "SKIP $name: has local commits that $upstream doesn't, left alone"; return 0
  fi
  if ! git -C "$repo" merge-base --is-ancestor "$old" "$new"; then
    echo "FAIL $name: $branch and $upstream have gone different ways: sort it out by hand (git status)"
    report_failure "$repo" "$branch and $upstream have gone different ways, so it isn't updated. Sort it out by hand."
    return 1
  fi
  if ! out=$(git -C "$repo" merge --ff-only --quiet '@{u}' 2>&1); then
    out=$(printf '%s' "$out" | tail -3 | tr '\n' ' ')
    echo "FAIL $name: fast-forward refused: $out"
    report_failure "$repo" "fast-forward refused: $out"
    return 1
  fi
  report_ok "$repo"
  local n; n=$(git -C "$repo" rev-list --count "$old..$new")
  echo "OK $name: updated ${old:0:7} → ${new:0:7} ($n commits)"
  if [[ "$repo" == "$SELF_REPO" ]]; then after_self_update "$repo" "$old" "$new"; fi
  return 0
}

restart_if_active() {   # user unit: restart only if it runs now
  systemctl --user is-active --quiet "$1" 2>/dev/null || return 0
  if systemctl --user restart "$1" 2>/dev/null; then echo "  restarted $1"; else echo "  ⚠ couldn't restart $1"; fi
}

# This repo's follow-ups. Prints indented lines under its result line; steps for you start "  TODO".
after_self_update() {
  local repo="$1" old="$2" new="$3" changed bin="$HOME/.local/bin" todo=()
  changed=$(git -C "$repo" diff --name-only "$old" "$new")
  has() { grep -qE "$1" <<<"$changed"; }

  if has '^hermes/status/hermes-status\.py$' && [[ -f "$bin/hermes-status.py" ]]; then
    if install -m 755 "$repo/hermes/status/hermes-status.py" "$bin/hermes-status.py"; then echo "  copied hermes-status.py"; restart_if_active hermes-status
    else echo "  ⚠ couldn't copy hermes-status.py"
      todo+=("hermes-status.py changed but couldn't be copied: install -m 755 hermes/status/hermes-status.py ~/.local/bin/hermes-status.py && systemctl --user restart hermes-status"); fi
  fi
  if has '^hermes/wsl/ollama-relay\.sh$' && [[ -f "$bin/hermes-ollama-relay" ]]; then
    if install -m 755 "$repo/hermes/wsl/ollama-relay.sh" "$bin/hermes-ollama-relay"; then echo "  copied the Ollama relay"; restart_if_active hermes-ollama-relay
    else echo "  ⚠ couldn't copy the Ollama relay"
      todo+=("the Ollama relay changed but couldn't be copied: install -m 755 hermes/wsl/ollama-relay.sh ~/.local/bin/hermes-ollama-relay && systemctl --user restart hermes-ollama-relay"); fi
  fi
  if has '^pc/install-auto-update\.sh$'; then
    if bash "$repo/pc/install-auto-update.sh" --refresh >/dev/null 2>&1; then echo "  rewrote the auto-update timer"
    else echo "  ⚠ couldn't rewrite the auto-update timer"
      todo+=("The auto-update timer's setup changed but couldn't be rewritten: bash pc/install-auto-update.sh"); fi
  fi

  # Steps that need sudo or the installers' questions: listed, never run from here.
  if has '^hermes/(systemd/|install\.sh$|wsl/setup\.sh$)'; then
    if grep -qi microsoft /proc/version 2>/dev/null; then todo+=("Hermes's start-up units changed: bash hermes/wsl/setup.sh")
    else todo+=("Hermes's start-up units changed: bash hermes/install.sh"); fi
  fi
  if has '^hermes/ci/install-ci-runner\.sh$' && [[ -d /etc/pcci ]]; then
    todo+=("CI runners' setup changed: sudo bash hermes/ci/install-ci-runner.sh --refresh")
  fi
  if has '^hermes/ci/install-pc-runner\.sh$' && [[ -d /etc/hermes-ci ]]; then
    todo+=("Hermes health runner's setup changed: sudo bash hermes/ci/install-pc-runner.sh --refresh")
  fi
  if has '^pc/(install-linux\.sh|pc-power)$' && [[ -f /usr/local/sbin/pc-power ]]; then
    todo+=("/pc power control changed: sudo bash pc/install-linux.sh")
  fi

  local t pending="$STATE/todo"
  for t in "${todo[@]}"; do
    echo "  TODO $t"
    grep -qxF "$t" "$pending" 2>/dev/null || echo "$t" >> "$pending"
  done
  if ((${#todo[@]})); then
    notify "🔄 PC ($(host_label)) updated to ${new:0:7}. One step for you, in the repo folder:
$(printf '• %s\n' "${todo[@]}")"
  fi
}

show_status() {
  if [[ -f "$STATE/last-run" ]]; then cat "$STATE/last-run"; else echo "No run yet."; fi
  if [[ -s "$STATE/todo" ]]; then
    echo; echo "Steps for you (run them in $SELF_REPO, then: bash pc/auto-update.sh --done):"
    sed 's/^/  - /' "$STATE/todo"
  fi
  if command -v systemctl >/dev/null && systemctl --user cat pc-auto-update.timer >/dev/null 2>&1; then
    echo; systemctl --user list-timers pc-auto-update.timer --no-pager 2>/dev/null | head -2
  else
    echo; echo "Timer not installed: bash pc/install-auto-update.sh"
  fi
}

main "$@"
exit $?
