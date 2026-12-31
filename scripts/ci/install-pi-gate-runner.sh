#!/usr/bin/env bash
# ==============================================================================
#  install-pi-gate-runner.sh: a second GitHub Actions runner on the Pi, only for the AI review and
#  its merge gate (.github/workflows/ai-review.yml), the alert for checks that fail after a merge
#  (.github/workflows/ci-alert.yml), the first look at new issues (.github/workflows/issue-first-look.yml)
#  the weekly CI health message (.github/workflows/ci-weekly.yml), live figures for the public demo
#  site (.github/workflows/public-live-data.yml), and PR updater (.github/workflows/pr-update.yml).
#  The Pi is always on, so PRs still get reviewed and merged while the PC (and its runners) is off.
#  Label: pi-gate.
#
#  Usage (on the Pi, from the repo folder, after scripts/ci/install-pi-runner.sh):
#      sudo bash scripts/ci/install-pi-gate-runner.sh             install / re-register
#      sudo bash scripts/ci/install-pi-gate-runner.sh --refresh   re-apply the lockdown (install-pi-runner.sh
#                                                                 --refresh, and so every merge that changes
#                                                                 scripts/ci/, does this too)
#      sudo bash scripts/ci/install-pi-gate-runner.sh --remove    stop and unregister
#      sudo bash scripts/ci/install-pi-gate-runner.sh --second    add a second runner (also a /steps row),
#                                                                 so two gate jobs run at once; with
#                                                                 --remove: take only that one away
#
#  Why a second one: a gate job holds its runner for up to 45 minutes while it waits for a PR's checks.
#  On 2026-12-22 about 30 PRs' reviews queued for the one runner for over an hour and a half. The second
#  runner is the same account, hook, firewall rule and sandbox, in its own folder (actions-runner-2).
#  Both sit in one systemd slice with a shared memory cap, and the gate lets only one review CLI
#  (Codex or Claude on the Pi) run at a time (ai-review-gate.sh: backup_review), since they share
#  one sign-in and the Pi's 4 GB.
#
#  Why its own runner and user: the gate's jobs get the merge token and the Gemini and Telegram keys,
#  so they must never share a runner or a home folder with jobs that run a branch's code.
#  How it's locked down:
#  - its own user "ghgate": no sudo, not in the docker group, no login shell, no SSH, no cron/at,
#    can't read any other home folder (so never the bot's .env)
#  - a root-owned hook (/etc/gsbot-ci-gate/job-started.sh) runs before every job and refuses anything
#    but main's ai-review.yml (event pull_request_target, never a fork, never Dependabot), main's
#    ci-alert.yml (event workflow_run) and main's issue-first-look.yml (event issues, only the repo
#    owner's issues, or workflow_dispatch), main's ci-weekly.yml and main's public-live-data.yml (event
#    schedule or workflow_dispatch).
#    All run from main, so a PR can't change what runs here, and none checks out or runs a PR's code
#    (issue-first-look, ci-weekly and public-live-data check out main only)
#  - the same firewall rule as ghrunner (gsbot-ci-netguard.service from install-pi-runner.sh): the
#    internet and DNS only, never this Pi's services, the router, the LAN or Tailscale
#  - the same sandboxed service as ghrunner: read-only system, only its own home, none of
#    /mnt /media /storage /srv /opt, other users' processes hidden
#  - one job at a time, low CPU/IO priority, 1 GB memory cap
#
#  Needs: gh, jq, git (installed here from Debian), uv (scripts/ci/install-uv.sh).
#  Registering needs a one-time token. It is fetched with the repo owner's `gh` sign-in (the owner
#  of this checkout; valid an hour, never stored or printed), so the bot's /steps can run this with no
#  keyboard. If that fails and there is a terminal, it's asked for without echo: GitHub → the repo →
#  Settings → Actions → Runners → New self-hosted runner → copy the token after "--token".
# ==============================================================================
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Run with sudo: sudo bash $0"; exit 1; }
# One copy at a time. A merge that changes this script starts it twice within seconds: the deploy's
# automatic runner refresh and the owner's tap in /steps. On 2026-12-23 the two wrote and moved the
# same *.new files and the tapped one failed ("mv: cannot stat ... pigate.slice.new").
exec 9>/run/lock/gsbot-ci-gate-install.lock
flock -w 300 9 || { echo "✘ another copy of this installer is still running; try again in a minute"; exit 1; }
REPO_URL="https://github.com/your-github-user/homelab-as-code"
RUSER=ghgate
RHOME=/home/$RUSER
RDIR=$RHOME/actions-runner
NAME="pi-gate-$(hostname)"
CFG=/etc/gsbot-ci-gate             # root-owned, read-only for ghgate: its hook
UNIT=gsbot-ci-gate-runner.service
NG_UNIT=gsbot-ci-netguard.service   # written by install-pi-runner.sh, shared with ghrunner
SSHD_DROPIN=/etc/ssh/sshd_config.d/50-gsbot-ci-gate-runner.conf
# Both gate runners: one shared memory cap and one CPU share. A top-level name on purpose (no dashes):
# "gsbot-ci-gate.slice" lived inside gsbot.slice, whose default share (100) is below the offsite box
# copies' (pidownloads.slice, 200). On 2026-12-23 an 82 GB copy starved a review job until GitHub
# gave up on the runner ("lost communication").
SLICE=pigate.slice
OLD_SLICE=gsbot-ci-gate.slice
SLICE_MEM=1536M
SLICE_CPU=400                       # like the test runner's pitests.slice: above downloads (200)
MODE=install
SECOND=0
for a in "$@"; do
  case "$a" in
    --refresh) MODE=refresh ;;
    --remove) MODE=remove ;;
    --second) SECOND=1 ;;
    -h|--help) sed -n '2,49p' "$0"; exit 0 ;;
    *) echo "unknown option: $a"; exit 2 ;;
  esac
done
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
RDIR2=$RHOME/actions-runner-2
UNIT2=gsbot-ci-gate-runner-2.service
if ((SECOND)); then
  [[ $MODE != refresh ]] || { echo "--refresh already covers both runners; leave out --second"; exit 2; }
  [[ $MODE == remove || -f $RDIR/.runner ]] || { echo "✘ install the first gate runner first: sudo bash $0"; exit 1; }
  RDIR=$RDIR2; NAME="$NAME-2"; UNIT=$UNIT2
fi

token() {   # token registration|remove: a one-hour runner token; never stored, never printed
  local t="" owner; owner=$(stat -c %U "$ROOT")
  if [[ $owner != root ]] && command -v gh >/dev/null; then
    t=$(sudo -u "$owner" -H gh api -X POST "repos/${REPO_URL#https://github.com/}/actions/runners/$1-token" --jq .token 2>/dev/null) || t=""
  fi
  if [[ -z $t ]]; then
    [[ -t 0 ]] || { echo "✘ couldn't get a runner token with $owner's gh sign-in (as $owner: gh auth login), and there's no keyboard to type one" >&2; exit 1; }
    read -rsp "Runner token (GitHub → Settings → Actions → Runners → New self-hosted runner): " t; echo >&2
  fi
  t="${t//[$'\r\n\t ']/}"; [[ -n "$t" ]] || { echo "✘ no token" >&2; exit 1; }; printf %s "$t"
}
as_runner() { sudo -u $RUSER -H bash -c 'cd "$1" && shift && "$@"' _ "$RDIR" "$@"; }
busy() { pgrep -u "$RUSER" -f 'Runner\.Worker' >/dev/null 2>&1; }

if [[ $MODE == remove ]] && ((SECOND)); then   # only the second runner; the first, the hook and the account stay
  systemctl disable --now "$UNIT" 2>/dev/null || true
  rm -f "/etc/systemd/system/$UNIT"; systemctl daemon-reload
  if [[ -f $RDIR/.runner ]]; then T=$(token remove); as_runner ./config.sh remove --token "$T" || true; fi
  rm -rf "$RDIR"
  echo "✔ second gate runner removed; the first one keeps running"; exit 0
fi
if [[ $MODE == remove ]]; then
  if [[ -f $RDIR2/.runner ]]; then echo "✘ remove the second runner first: sudo bash $0 --second --remove"; exit 1; fi
  systemctl disable --now "$UNIT" 2>/dev/null || true
  rm -f "/etc/systemd/system/$UNIT" "/etc/systemd/system/$SLICE" "/etc/systemd/system/$OLD_SLICE"; rm -rf "$CFG"
  if [[ -f $SSHD_DROPIN ]]; then rm -f "$SSHD_DROPIN"; sshd -t 2>/dev/null && systemctl reload ssh 2>/dev/null || true; fi
  systemctl daemon-reload
  if [[ -f $RDIR/.runner ]]; then T=$(token remove); as_runner ./config.sh remove --token "$T" || true; fi
  echo "✔ gate runner removed (user $RUSER and $RHOME kept; delete with: sudo userdel -r $RUSER, then"
  echo "  sudo systemctl restart $NG_UNIT to drop its firewall rule)"; exit 0
fi

[[ -f /etc/systemd/system/$NG_UNIT ]] || { echo "✘ install the Pi's test runner first: sudo bash scripts/ci/install-pi-runner.sh"; exit 1; }

# 1) the account: no login shell, no password, in no admin group, no cron/at, refused by SSH
id $RUSER >/dev/null 2>&1 || useradd --create-home --shell /usr/sbin/nologin $RUSER
chmod 700 "$RHOME"
usermod -s /usr/sbin/nologin $RUSER; passwd -l $RUSER >/dev/null 2>&1 || true
for g in sudo docker adm disk lxd wheel shadow netdev video gpio i2c spi; do
  if id -nG $RUSER | tr ' ' '\n' | grep -qx "$g"; then gpasswd -d $RUSER "$g" >/dev/null && echo "✔ $RUSER removed from group $g"; fi
done
for f in /etc/cron.deny /etc/at.deny; do grep -qsx $RUSER "$f" || echo $RUSER >> "$f"; done
if [[ -d /etc/ssh/sshd_config.d ]] && command -v sshd >/dev/null; then
  printf '# scripts/ci/install-pi-gate-runner.sh: the gate runner account never logs in over SSH\nDenyUsers %s\n' $RUSER > "$SSHD_DROPIN.new"
  chmod 644 "$SSHD_DROPIN.new"; mv -f "$SSHD_DROPIN.new" "$SSHD_DROPIN"
  if sshd -t 2>/dev/null; then systemctl reload ssh 2>/dev/null || systemctl reload sshd 2>/dev/null || true
  else rm -f "$SSHD_DROPIN"; echo "⚠ sshd rejected the DenyUsers drop-in; removed it, SSH config unchanged"; fi
fi
echo "✔ $RUSER: no login shell, no SSH, no cron/at, no admin groups"

# 2) the tools the gate uses
missing=(); for c in gh jq git curl; do command -v $c >/dev/null || missing+=("$c"); done
if ((${#missing[@]})); then apt-get install -y -qq "${missing[@]}" >/dev/null; echo "✔ installed: ${missing[*]}"; fi
bash "$ROOT/scripts/ci/install-uv.sh"

# 3) the hook: before every job, outside anything a PR can edit. Only main's own workflows run here.
install -d -o root -g $RUSER -m 750 "$CFG"
cat > "$CFG/job-started.sh.new" <<'HOOKEOF'
#!/usr/bin/env bash
# install-pi-gate-runner.sh: runs before every job on the Pi's gate runner (ACTIONS_RUNNER_HOOK_JOB_STARTED)
set -euo pipefail
ev() { python3 -c 'import json,sys
d = json.load(open(sys.argv[1]))
for k in sys.argv[2].split("."): d = (d or {}).get(k) if isinstance(d, dict) else None
print(d if d is not None else "")' "$GITHUB_EVENT_PATH" "$1"; }
main="$(ev repository.default_branch)"; main="${main:-main}"
case "${GITHUB_WORKFLOW_REF:-}|${GITHUB_EVENT_NAME:-}" in
  "$GITHUB_REPOSITORY/.github/workflows/ai-review.yml@refs/heads/$main|pull_request_target")
    head=$(ev pull_request.head.repo.full_name); author=$(ev pull_request.user.login)
    [[ "$head" == "$GITHUB_REPOSITORY" ]] || { echo "Pi gate runner: refused, PR from a fork ($head)"; exit 1; }
    [[ "$author" != "dependabot[bot]" ]] || { echo "Pi gate runner: refused, Dependabot's PRs run on the PC"; exit 1; } ;;
  "$GITHUB_REPOSITORY/.github/workflows/ci-alert.yml@refs/heads/$main|workflow_run") ;;
  "$GITHUB_REPOSITORY/.github/workflows/issue-first-look.yml@refs/heads/$main|issues")
    author=$(ev issue.user.login); owner=$(ev repository.owner.login)
    [[ -n "$author" && "${author,,}" == "${owner,,}" ]] || { echo "Pi gate runner: refused, issue not opened by the repo owner ($author)"; exit 1; } ;;
  "$GITHUB_REPOSITORY/.github/workflows/issue-first-look.yml@refs/heads/$main|workflow_dispatch") ;;
  "$GITHUB_REPOSITORY/.github/workflows/ci-weekly.yml@refs/heads/$main|schedule") ;;
  "$GITHUB_REPOSITORY/.github/workflows/ci-weekly.yml@refs/heads/$main|workflow_dispatch") ;;
  "$GITHUB_REPOSITORY/.github/workflows/public-live-data.yml@refs/heads/$main|schedule") ;;
  "$GITHUB_REPOSITORY/.github/workflows/public-live-data.yml@refs/heads/$main|workflow_dispatch") ;;
  "$GITHUB_REPOSITORY/.github/workflows/pr-update.yml@refs/heads/$main|push") ;;
  "$GITHUB_REPOSITORY/.github/workflows/pr-update.yml@refs/heads/$main|workflow_dispatch") ;;
  *) echo "Pi gate runner: refused, only main's ai-review.yml (pull_request_target), ci-alert.yml (workflow_run), issue-first-look.yml (issues, workflow_dispatch), ci-weekly.yml, public-live-data.yml and pr-update.yml (schedule, push, workflow_dispatch as configured) run here (got '${GITHUB_WORKFLOW_REF:-?}', '${GITHUB_EVENT_NAME:-?}')"; exit 1 ;;
esac
HOOKEOF
chown root:$RUSER "$CFG/job-started.sh.new"; chmod 750 "$CFG/job-started.sh.new"
mv -f "$CFG/job-started.sh.new" "$CFG/job-started.sh"
echo "✔ hook: only main's ai-review.yml, ci-alert.yml, issue-first-look.yml, ci-weekly.yml, public-live-data.yml and pr-update.yml may run on this runner"

# 4) the firewall rule now covers ghgate too (the rule's script picks up every CI user that exists)
# an older rule from before the gate runner existed only knows ghrunner: refresh it first
if ! grep -qs ghgate /etc/gsbot-ci/netguard.sh; then
  echo "▸ the firewall rule predates the gate runner; refreshing the test runner's setup first"
  bash "$ROOT/scripts/ci/install-pi-runner.sh" --refresh
fi
if ! /etc/gsbot-ci/netguard.sh check 2>/dev/null; then
  if systemctl is-active --quiet $NG_UNIT; then /etc/gsbot-ci/netguard.sh apply; else systemctl restart $NG_UNIT; fi
  /etc/gsbot-ci/netguard.sh check || { echo "✘ the firewall rule doesn't cover $RUSER: journalctl -u $NG_UNIT"; exit 1; }
fi
# shellcheck disable=SC2016
if runuser -u $RUSER -- timeout 6 bash -c 'exec 3<>/dev/tcp/127.0.0.1/22' 2>/dev/null; then
  echo "✘ $RUSER can still reach 127.0.0.1:22; the firewall rule isn't working"; exit 1
fi
echo "✔ $RUSER can't reach this Pi's own services or the LAN (checked on 127.0.0.1:22)"

# 5) the runner's service: the same sandbox as ghrunner's. Both gate runners share one slice, so
# together they can't take more than $SLICE_MEM of the Pi's memory (each one alone: 1 GB).
write_slice() {
  printf '%s\n' "# scripts/ci/install-pi-gate-runner.sh: the gate runners' shared memory cap and CPU share" \
    "[Unit]" "Description=The Pi's gate runners (AI review and merge gate)" \
    "[Slice]" "MemoryMax=$SLICE_MEM" "CPUWeight=$SLICE_CPU" > "/etc/systemd/system/$SLICE.new"
  if cmp -s "/etc/systemd/system/$SLICE.new" "/etc/systemd/system/$SLICE"; then rm -f "/etc/systemd/system/$SLICE.new"
  else mv -f "/etc/systemd/system/$SLICE.new" "/etc/systemd/system/$SLICE"; systemctl daemon-reload; fi
  # the old nested slice: its file goes once no runner uses it any more (a busy runner keeps it until restart)
  if [[ -f "/etc/systemd/system/$OLD_SLICE" ]] && ! systemctl is-active --quiet "$OLD_SLICE"; then
    rm -f "/etc/systemd/system/$OLD_SLICE"; systemctl daemon-reload
  fi
}
write_unit() {
  cat > "/etc/systemd/system/$UNIT.new" <<UNITEOF
[Unit]
Description=GitHub Actions runner for the AI review and merge gate (scripts/ci/install-pi-gate-runner.sh)
After=network-online.target $NG_UNIT
Wants=network-online.target
# no firewall rule, no runner
Requires=$NG_UNIT

[Service]
User=$RUSER
Slice=$SLICE
WorkingDirectory=$RDIR
ExecStart=$RDIR/run.sh
Environment=ACTIONS_RUNNER_HOOK_JOB_STARTED=$CFG/job-started.sh
Restart=always
RestartSec=15
Nice=10
IOSchedulingClass=idle
NoNewPrivileges=yes
MemoryMax=1G
TasksMax=512
UMask=0077
ProtectSystem=strict
ProtectHome=tmpfs
BindPaths=$RHOME
InaccessiblePaths=-/mnt -/media -/storage -/srv -/opt
PrivateTmp=yes
PrivateDevices=yes
ProtectProc=invisible
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectKernelLogs=yes
ProtectControlGroups=yes
ProtectClock=yes
ProtectHostname=yes
RestrictSUIDSGID=yes
RestrictRealtime=yes
RestrictNamespaces=yes
LockPersonality=yes
CapabilityBoundingSet=
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK

[Install]
WantedBy=multi-user.target
UNITEOF
  if cmp -s "/etc/systemd/system/$UNIT.new" "/etc/systemd/system/$UNIT"; then
    rm -f "/etc/systemd/system/$UNIT.new"; return 1
  fi
  mv -f "/etc/systemd/system/$UNIT.new" "/etc/systemd/system/$UNIT"; systemctl daemon-reload; return 0
}

in_slice() {   # the running service already sits in $SLICE (a new Slice= only takes hold at a restart)
  [[ "$(systemctl show -p ControlGroup --value "$UNIT" 2>/dev/null)" == "/$SLICE/"* ]]
}
one_busy() { pgrep -u "$RUSER" -f "^$RDIR/bin/Runner\.Worker" >/dev/null 2>&1; }   # this runner, not its twin
refresh_one() {   # refresh_one: the unit named by $UNIT / $RDIR
  local changed=0
  write_unit && changed=1
  # also when an earlier refresh wrote the unit while the runner had a job and so left it running as it was
  if ((changed)) || { systemctl is-active --quiet $UNIT && ! in_slice; }; then
    # a gate job can wait up to 45 min for checks; don't cancel it, the next refresh or reboot applies it
    if one_busy; then echo "⚠ $UNIT has a job; its new service settings apply at its next restart (run this again later)"
    else systemctl restart $UNIT; echo "✔ $UNIT restarted with its new service settings"; fi
  else
    systemctl is-active --quiet $UNIT || systemctl start $UNIT
    echo "✔ $UNIT refreshed"
  fi
}
if [[ $MODE == refresh ]]; then
  [[ -f $RDIR/.runner ]] || { echo "✔ gate runner not registered yet; nothing else to refresh"; exit 0; }
  write_slice
  refresh_one
  if [[ -f $RDIR2/.runner ]]; then RDIR=$RDIR2; UNIT=$UNIT2; refresh_one; fi
  exit 0
fi

# 6) the runner itself (latest release, checksum checked)
case "$(uname -m)" in aarch64) ARCH=arm64 ;; armv7l) ARCH=arm ;; x86_64) ARCH=x64 ;; *) echo "✘ unsupported $(uname -m)"; exit 1 ;; esac
if [[ ! -x $RDIR/run.sh ]]; then
  REL=$(curl -fsSL https://api.github.com/repos/actions/runner/releases/latest)
  read -r VER SUM < <(ARCH=$ARCH python3 -c '
import json, os, re, sys
r = json.load(sys.stdin); a = os.environ["ARCH"]; v = r["tag_name"].lstrip("v")
f = f"actions-runner-linux-{a}-{v}.tar.gz"
d = next((x.get("digest") or "" for x in r.get("assets", []) if x["name"] == f), "")
m = re.search(r"BEGIN SHA linux-" + a + r"\s*-->\s*([0-9a-f]{64})", r.get("body") or "")
print(v, d[7:] if d.startswith("sha256:") else (m.group(1) if m else "-"))' <<<"$REL")
  [[ -n "$VER" ]] || { echo "✘ couldn't find the latest runner version"; exit 1; }
  [[ "$SUM" =~ ^[0-9a-f]{64}$ ]] || { echo "✘ no published sha256 for runner $VER ($ARCH); not installing an unverified runner"; exit 1; }
  FILE="actions-runner-linux-$ARCH-$VER.tar.gz"
  TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT
  curl -fsSL -o "$TMP/runner.tgz" "https://github.com/actions/runner/releases/download/v$VER/$FILE"
  echo "$SUM  $TMP/runner.tgz" | sha256sum -c - >/dev/null || { echo "✘ checksum mismatch, not installed"; exit 1; }
  echo "✔ runner $VER downloaded, sha256 matches GitHub's published hash"
  mkdir "$TMP/r" && tar xzf "$TMP/runner.tgz" -C "$TMP/r"
  "$TMP/r/bin/installdependencies.sh" >/dev/null
  rm -rf "$RDIR"; cp -a "$TMP/r" "$RDIR"; chown -R $RUSER: "$RDIR"
fi

# 7) register (labels: self-hosted, linux, ARM64, pi-gate) and run as a service
if [[ ! -f $RDIR/.runner ]]; then
  T=$(token registration)
  as_runner ./config.sh --unattended --url "$REPO_URL" --token "$T" --name "$NAME" --labels pi-gate --replace
fi
write_slice
write_unit || true
systemctl enable --now $UNIT >/dev/null 2>&1; sleep 3
systemctl is-active --quiet $UNIT && echo "✔ gate runner '$NAME' is running ($UNIT)" || { echo "✘ gate runner service isn't running: journalctl -u $UNIT"; exit 1; }
if ((SECOND)); then echo "  Two gate jobs can now run at once. Undo: sudo bash $0 --second --remove"
else echo "  It shows under GitHub → Settings → Actions → Runners. PRs are now reviewed and merged from the Pi."; fi
