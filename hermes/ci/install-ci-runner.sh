#!/usr/bin/env bash
# ==============================================================================
#  install-ci-runner.sh: GitHub Actions runners on the PC (WSL, or native Linux) for the repo's everyday checks
#  (checks, ai-review, Bot compiles, picc, docs-sync, the Pi deploy request), so they don't use
#  GitHub's paid minutes. Label: pc-ci. Separate from install-pc-runner.sh (hermes-health only).
#
#  A dual-boot PC (GamingPC: Windows + Omarchy) runs it once in each OS. Both sets carry the same labels,
#  so the checks run on whichever OS is booted, and their names differ (WSL: pc-ci-<host>-N, native:
#  pc-ci-<host>-<distro>-N), so one OS's --replace never takes over the other's runners. Natively they
#  start at boot with no sign-in; in WSL hermes/wsl/keep-wsl-running.ps1 does that.
#
#  Usage (inside WSL, or on the PC's Linux: Omarchy/Ubuntu with apt, Arch/Omarchy with pacman; repo folder):
#      sudo bash hermes/ci/install-ci-runner.sh              install / re-register (3 runners)
#      sudo bash hermes/ci/install-ci-runner.sh --count 2    another number of runners (2-6)
#      sudo bash hermes/ci/install-ci-runner.sh --dep-count 2  another number of Dependabot runners (2-6)
#      sudo bash hermes/ci/install-ci-runner.sh --refresh    re-write the hooks, the firewall rule and the services
#      sudo bash hermes/ci/install-ci-runner.sh --remove     stop and unregister them all
#      sudo bash hermes/ci/install-ci-runner.sh --reregister register them all again with a new token, under
#                                                            this OS's names: after GitHub dropped them
#                                                            (offline 14 days, the other OS booted that
#                                                            long) or to move them to the per-OS names
#      sudo bash hermes/ci/install-ci-runner.sh --pad        on NpuLaptop instead: 2 runners, label pad-ci,
#                                                            for the scripts check only (pi-checks.yml), no
#                                                            Dependabot runners. --refresh / --remove remember it
#
#  Unlike the health-check runner, these run pull-request code (yours, Claude's and, on runners of
#  their own, Dependabot's), so they're locked down:
#  - their own user "pcci": no login, no sudo, no docker, no kubeconfig; your home folder, the other
#    users' homes and the Windows drives (/mnt) are hidden. Read-only system, 2 GB memory each
#  - no LAN: 10.x, 172.16-31.x, 192.168.x (minikube, Windows, the Pi, your router) are blocked,
#    except the DNS server. The internet (GitHub, PyPI, model APIs) stays open
#  - not this PC's own services either: a firewall rule resets the CI user's connections to this
#    machine's ports 1-32767 (kagent UI 8082, Hermes 18083, hermes-status 18084, ...). Higher ports
#    stay open, so tests can still run their own little servers on a random port
#  - root-owned hooks (/etc/pcci, outside anything a branch can edit) refuse pull requests from
#    forks or Dependabot, pushes to any branch but main, and hermes-health.yml, and clear each
#    runner's downloads and cached tools around every job, so one job leaves nothing for the next
#  - several runners, because the ai-review gate waits for the other checks while it runs
#  - Dependabot's pull requests bring in outside code (new package and action versions), so they get
#    runners of their own (label pc-ci-dep, one user each: pcdep-1, pcdep-2, ...), with the same
#    sandbox and firewall rule. Each runs one job, then stops; before it starts again its home is
#    wiped and the runner is copied back from a clean root-owned copy, so nothing a job leaves behind
#    (files, caches, processes) reaches the next one. They start by themselves, no approval. The
#    pc-ci hook refuses Dependabot's PRs and the pc-ci-dep hook takes nothing else
#
#  You need a one-time registration token for each runner: GitHub → the repo → Settings → Actions →
#  Runners → New self-hosted runner → copy the token after "--token" (one token works for all of
#  them for an hour). It's asked for without echo and not stored. --remove needs a removal token
#  instead: the Runners page → a pc-ci runner → Remove → the token after "--token".
#  (the bot's /steps runs --refresh from a checked, root-only copy, never your checkout, with this file:)
# pc-steps-needs: hermes/ci/os.sh
# ==============================================================================
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Run with sudo: sudo bash $0"; exit 1; }
# what kind of Linux this is (WSL or not, apt or pacman): read from the OS, see os.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/os.sh"
REPO_URL="https://github.com/your-github-user/homelab-as-code"
REPO_NAME="your-github-user/homelab-as-code"
RUSER=pcci
RHOME=/home/$RUSER
LABEL=pc-ci
CFG=/etc/pcci
UNIT=pcci-runner
COUNT=3
DEP_COUNT=3                 # ai-review's gate holds one while it waits, like on pc-ci
DEP_LABEL=pc-ci-dep
DEP_CFG=/etc/pcdep
DEP_GROUP=pcdep
DEP_UNIT=pcdep-runner
DEP_CLEAN=/var/lib/pcdep    # the clean, root-owned copy of each Dependabot runner
MODE=install
PAD=0                       # --pad: NpuLaptop's runners for the scripts check (scripts/ci_switch.py, PAD_CI)
COUNT_SET=0
REREG=0                     # --reregister: forget the local registrations and register again
DEP_SET=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --count) COUNT="${2:-}"; COUNT_SET=1; shift ;;
    --pad) PAD=1 ;;
    --dep-count) DEP_COUNT="${2:-}"; DEP_SET=1; shift ;;
    --refresh) MODE=refresh ;;
    --remove) MODE=remove ;;
    --reregister) MODE=install REREG=1 ;;
    -h|--help) sed -n '2,49p' "$0"; exit 0 ;;
    *) echo "unknown option: $1"; exit 2 ;;
  esac
  shift
done
[[ -f $CFG/pad ]] && PAD=1   # installed with --pad: --refresh, --remove and --reregister stay NpuLaptop's
if (( REREG )); then
  # --reregister keeps the runners this PC already has: as many as are installed, unless told otherwise
  n=$(ls -d "$RHOME"/runner-* 2>/dev/null | wc -l || true)
  (( COUNT_SET )) || (( n == 0 )) || { COUNT=$n; COUNT_SET=1; }
  n=$(ls -d "$DEP_CLEAN"/runner-* 2>/dev/null | wc -l || true)
  (( DEP_SET )) || (( n == 0 )) || DEP_COUNT=$n
fi
# runner names: WSL keeps the ones it always had; a native install adds its distro, because a dual-boot
# PC's two OSes share a hostname and --replace would otherwise take over the other OS's runners
OS_ID=$( . /etc/os-release 2>/dev/null; echo "${ID:-linux}" | tr -cd 'a-z0-9-' )
HOST_TAG=$(hostname)
(( IS_WSL )) || HOST_TAG="$HOST_TAG-${OS_ID:-linux}"
if (( PAD )); then
  # NpuLaptop: only the scripts check (no gate waits here), so 1 is enough; no Dependabot runners
  LABEL=pad-ci DEP_COUNT=0
  (( COUNT_SET )) || COUNT=2
  [[ "$COUNT" =~ ^[1-6]$ ]] || { echo "✘ --count must be 1 to 6"; exit 2; }
else
  [[ "$COUNT" =~ ^[2-6]$ ]] || { echo "✘ --count must be 2 to 6 (the ai-review gate holds one runner while it waits)"; exit 2; }
  [[ "$DEP_COUNT" =~ ^[2-6]$ ]] || { echo "✘ --dep-count must be 2 to 6 (the ai-review gate holds one runner while it waits)"; exit 2; }
fi

token() { local t; read -rsp "${1:-Runner token (GitHub → Settings → Actions → Runners → New self-hosted runner)}: " t; echo >&2; t="${t//[$'\r\n\t ']/}"; [[ -n "$t" ]] || { echo "✘ no token" >&2; exit 1; }; printf %s "$t"; }
as_user() { local u="$1" d="$2"; shift 2; sudo -u "$u" -H bash -c 'cd "$1" && shift && "$@"' _ "$d" "$@"; }
as_runner() { as_user $RUSER "$@"; }
dirs() { ls -d "$RHOME"/runner-* 2>/dev/null || true; }
dep_dirs() { ls -d "$DEP_CLEAN"/runner-* 2>/dev/null || true; }   # one per registered Dependabot runner

if [[ $MODE == remove ]]; then
  T="" failed=0
  for d in $(dirs); do
    i="${d##*-}"
    systemctl disable --now "$UNIT@$i.service" 2>/dev/null || true
    if [[ -f $d/.runner ]]; then
      [[ -n "$T" ]] || T=$(token "Removal token (GitHub → Settings → Actions → Runners → a pc-ci runner → Remove)")
      if ! as_runner "$d" ./config.sh remove --token "$T"; then
        failed=1; echo "✘ GitHub didn't unregister runner $i: delete $LABEL-$HOST_TAG-$i on the Runners page"
      fi
    fi
    rm -rf "$d"   # a fresh install registers it again (--replace takes over a leftover name)
  done
  for c in $(dep_dirs); do
    i="${c##*-}" u="$DEP_GROUP-${c##*-}"
    systemctl disable --now "$DEP_UNIT@$i.service" 2>/dev/null || true
    if [[ -f $c/.runner ]] && id "$u" >/dev/null 2>&1; then
      [[ -n "$T" ]] || T=$(token "Removal token (GitHub → Settings → Actions → Runners → a pc-ci runner → Remove)")
      rm -rf "/home/$u/runner"; cp -a "$c" "/home/$u/runner"; chown -R "$u:$DEP_GROUP" "/home/$u/runner"
      if ! as_user "$u" "/home/$u/runner" ./config.sh remove --token "$T"; then
        failed=1; echo "✘ GitHub didn't unregister Dependabot runner $i: delete pc-ci-dep-$HOST_TAG-$i on the Runners page"
      fi
      rm -rf "/home/$u/runner"
    fi
    rm -rf "$c"
  done
  rm -f "/etc/systemd/system/$UNIT@.service" "/etc/systemd/system/$DEP_UNIT@.service"; systemctl daemon-reload
  rm -f "$CFG/pad"
  if (( failed )); then echo "⚠ removed on this PC, but some are still listed on GitHub (see above)"; exit 1; fi
  echo "✔ runners removed (users $RUSER and $DEP_GROUP-N kept; delete with: sudo userdel -r <user>)"; exit 0
fi

[[ -d /run/systemd/system ]] || { (( IS_WSL )) && echo "✘ systemd is off in WSL (hermes/wsl/install.ps1 turns it on)" || echo "✘ needs systemd"; exit 1; }
case "$(uname -m)" in x86_64) ARCH=x64 ;; *) echo "✘ only x86_64 is supported here ($(uname -m))"; exit 1 ;; esac

# 1) the tools the workflows expect (GitHub's own runners have them preinstalled)
if [[ $MODE == install ]]; then
  # compose-smoke.yml unpacks Docker's compose .deb with dpkg-deb (Ubuntu has it already), else bsdtar
  pkgs git jq gh curl unzip ca-certificates openssl python3 tar -- \
       git jq github-cli curl unzip ca-certificates openssl python tar dpkg libarchive
  echo "✔ $PKG on $(os_name): git jq gh curl unzip openssl python3"
fi
if ! command -v iptables >/dev/null; then
  pkgs iptables -- iptables
fi

# release_asset OWNER/REPO REGEX → "url sha256" of the newest release's asset, from GitHub's own digest
release_asset() {
  curl -fsSL "https://api.github.com/repos/$1/releases/latest" | RX="$2" python3 -c '
import json, os, re, sys
r = json.load(sys.stdin)
a = next((x for x in r.get("assets", []) if re.fullmatch(os.environ["RX"], x["name"])), None)
d = (a or {}).get("digest") or ""
print(a["browser_download_url"] if a else "-", d[7:] if d.startswith("sha256:") else "-")'
}
fetch_checked() {   # fetch_checked OWNER/REPO REGEX FILE: download the asset and check its sha256
  local url sum; read -r url sum < <(release_asset "$1" "$2")
  [[ "$url" == https://* && "$sum" =~ ^[0-9a-f]{64}$ ]] || { echo "✘ no published sha256 for $1 ($2); not installing it"; exit 1; }
  curl -fsSL -o "$3" "$url"
  echo "$sum  $3" | sha256sum -c - >/dev/null || { echo "✘ checksum mismatch for $url, not installed"; exit 1; }
  echo "✔ $(basename "$url"): sha256 matches GitHub's published hash"
}
TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT

if [[ $MODE == install ]]; then
  # uv: Python 3.11/3.12 for the bot tests and PR-Agent, whatever Python the distro has
  if ! command -v uv >/dev/null; then
    fetch_checked astral-sh/uv 'uv-x86_64-unknown-linux-gnu\.tar\.gz' "$TMP/uv.tgz"
    tar xzf "$TMP/uv.tgz" -C "$TMP" && install -m 755 "$TMP"/uv-x86_64-unknown-linux-gnu/uv "$TMP"/uv-x86_64-unknown-linux-gnu/uvx /usr/local/bin/
  fi
  # pwsh: the checks parse the .ps1 installers
  if ! command -v pwsh >/dev/null; then
    fetch_checked PowerShell/PowerShell 'powershell-[0-9.]+-linux-x64\.tar\.gz' "$TMP/pwsh.tgz"
    rm -rf /opt/pwsh && mkdir -p /opt/pwsh && tar xzf "$TMP/pwsh.tgz" -C /opt/pwsh && chmod 755 /opt/pwsh/pwsh
    ln -sf /opt/pwsh/pwsh /usr/local/bin/pwsh
  fi
  echo "✔ uv $(uv --version | cut -d' ' -f2), pwsh $(DOTNET_SYSTEM_GLOBALIZATION_INVARIANT=1 pwsh -NoProfile -c '$PSVersionTable.PSVersion.ToString()')"
fi

# 2) the account: no login shell, no password, in no admin group
id $RUSER >/dev/null 2>&1 || useradd --create-home --shell /usr/sbin/nologin $RUSER
usermod -s /usr/sbin/nologin $RUSER; passwd -l $RUSER >/dev/null 2>&1 || true
chmod 700 "$RHOME"
for g in sudo docker adm disk wheel shadow kvm libvirt; do
  if id -nG $RUSER | tr ' ' '\n' | grep -qx "$g"; then gpasswd -d $RUSER "$g" >/dev/null && echo "✔ $RUSER removed from group $g"; fi
done
echo "✔ $RUSER: no login shell, no admin groups, no docker"

# the Dependabot runners' accounts: one each, so two jobs never share files or see each other's processes
getent group $DEP_GROUP >/dev/null || groupadd --system $DEP_GROUP
dep_user() {   # dep_user N: create / lock down pcdep-N
  local u="$DEP_GROUP-$1"
  id "$u" >/dev/null 2>&1 || useradd --create-home --shell /usr/sbin/nologin -g $DEP_GROUP "$u"
  usermod -s /usr/sbin/nologin -g $DEP_GROUP "$u"; passwd -l "$u" >/dev/null 2>&1 || true
  chmod 700 "/home/$u"
  for g in sudo docker adm disk wheel shadow kvm libvirt $RUSER; do
    if id -nG "$u" | tr ' ' '\n' | grep -qx "$g"; then gpasswd -d "$u" "$g" >/dev/null; fi
  done
}
if [[ $MODE == install ]]; then for i in $(seq 1 "$DEP_COUNT"); do dep_user "$i"; done; fi

# 3) the gate, outside anything a branch can edit
install -d -o root -g $RUSER -m 750 "$CFG"
PAD_HOOK=""
if (( PAD )); then
  touch "$CFG/pad"
  # NpuLaptop's runners are for the scripts check only: any other workflow is refused
  PAD_HOOK='case "${GITHUB_WORKFLOW_REF:-}" in
  */.github/workflows/pi-checks.yml@*) ;;
  *) echo "pad-ci: only pi-checks.yml runs on NpuLaptop"; exit 1 ;;
esac'
fi
cat > "$CFG/job-started.sh.new" <<HOOKEOF
#!/usr/bin/env bash
# install-ci-runner.sh: runs before every job on the pc-ci runners (ACTIONS_RUNNER_HOOK_JOB_STARTED)
set -euo pipefail
[[ "\${GITHUB_REPOSITORY:-}" == "$REPO_NAME" ]] || { echo "pc-ci: refused repo '\${GITHUB_REPOSITORY:-?}'"; exit 1; }
case "\${GITHUB_WORKFLOW_REF:-}" in
  */.github/workflows/hermes-health.yml@*) echo "pc-ci: hermes-health runs on the hermes-pc runner only"; exit 1 ;;
esac
$PAD_HOOK
case "\${GITHUB_EVENT_NAME:-}" in
  pull_request)
    /usr/bin/python3 - "\${GITHUB_EVENT_PATH:-/nonexistent}" <<'PY' || { echo "pc-ci: refused a pull request from a fork"; exit 1; }
import json, sys
pr = json.load(open(sys.argv[1]))["pull_request"]
sys.exit(0 if (pr["head"]["repo"] or {}).get("full_name") == pr["base"]["repo"]["full_name"] else 1)
PY
    # Dependabot's PRs bring in outside code: they run on the pc-ci-dep runners (see the workflows).
    # After the merge (docs-sync on the closed PR) it's main's code, so that one runs here
    /usr/bin/python3 - "\${GITHUB_EVENT_PATH:-/nonexistent}" <<'PY' || { echo "pc-ci: Dependabot's pull requests run on the pc-ci-dep runners"; exit 1; }
import json, sys
ev = json.load(open(sys.argv[1]))
pr = ev["pull_request"]
merged = ev.get("action") == "closed" and pr.get("merged") is True
sys.exit(1 if (pr.get("user") or {}).get("login") == "dependabot[bot]" and not merged else 0)
PY
    ;;
  push|workflow_dispatch)
    [[ "\${GITHUB_REF:-}" == refs/heads/main ]] || { echo "pc-ci: refused ref '\${GITHUB_REF:-?}'"; exit 1; } ;;
  *) echo "pc-ci: refused event '\${GITHUB_EVENT_NAME:-?}'"; exit 1 ;;
esac
exec $CFG/clean.sh start
HOOKEOF
# what one job may leave for the next: nothing. Each runner has its own home (the unit sets HOME),
# so cleaning one runner never touches a job running on another
cat > "$CFG/clean.sh.new" <<CLEANEOF
#!/usr/bin/env bash
# install-ci-runner.sh: clears this runner's downloads and caches (job-started / job-completed hooks)
set -euo pipefail
h="\${HOME:-}"
[[ "\$h" == $RHOME/runner-*/home ]] || { echo "pc-ci: unexpected HOME '\$h', not cleaning"; exit 1; }
r="\${h%/home}"
/bin/rm -rf --one-file-system "\$h/.cache" "\$h/.local" "\$h/.config" "\$h/.npm" "\$r/_work/_tool"
# the actions a job uses are downloaded before the start hook runs, so they go after the job
if [[ "\${1:-}" == end ]]; then /bin/rm -rf --one-file-system "\$r/_work/_actions"; fi
exit 0
CLEANEOF
cat > "$CFG/job-completed.sh.new" <<DONEEOF
#!/usr/bin/env bash
# install-ci-runner.sh: runs after every job on the pc-ci runners (ACTIONS_RUNNER_HOOK_JOB_COMPLETED)
exec $CFG/clean.sh end
DONEEOF
# the CI user can't reach this machine's own services (kagent UI, Hermes, hermes-status, ...):
# TCP to ports 1-32767 over loopback is reset, as if nothing listened there. Higher ports (where a
# test's own server on port 0 lands) stay open. Applied by root before each runner starts
cat > "$CFG/lo-guard.sh.new" <<GUARDEOF
#!/usr/bin/env bash
# install-ci-runner.sh: firewall rule for the pc-ci runners (ExecStartPre of $UNIT@.service)
set -euo pipefail
# runners start together: one at a time, and never flush, so a running job is never left unguarded
exec 9>/run/pcci-lo-guard.lock
flock 9
for ipt in iptables ip6tables; do
  if ! command -v \$ipt >/dev/null; then
    [[ \$ipt == ip6tables ]] && continue
    echo "pc-ci: iptables missing"; exit 1
  fi
  \$ipt -w -N PCCI-LOCAL 2>/dev/null || true
  dns=(PCCI-LOCAL -p tcp --dport 53 -j RETURN)                     # a local DNS resolver, if any
  low=(PCCI-LOCAL -p tcp --dport 1:32767 -j REJECT --reject-with tcp-reset)
  \$ipt -w -C "\${dns[@]}" 2>/dev/null || \$ipt -w -I "\${dns[@]}"   # first, ahead of the reject
  \$ipt -w -C "\${low[@]}" 2>/dev/null || \$ipt -w -A "\${low[@]}"
  rule=(OUTPUT -o lo -m owner --uid-owner $RUSER -j PCCI-LOCAL)
  \$ipt -w -C "\${rule[@]}" 2>/dev/null || \$ipt -w -I "\${rule[@]}"
  rule=(OUTPUT -o lo -m owner --gid-owner $DEP_GROUP -j PCCI-LOCAL)   # the Dependabot runners
  \$ipt -w -C "\${rule[@]}" 2>/dev/null || \$ipt -w -I "\${rule[@]}"
done
GUARDEOF
for f in job-started clean job-completed; do
  chown root:$RUSER "$CFG/$f.sh.new"; chmod 750 "$CFG/$f.sh.new"; mv -f "$CFG/$f.sh.new" "$CFG/$f.sh"
done
chown root:root "$CFG/lo-guard.sh.new"; chmod 700 "$CFG/lo-guard.sh.new"; mv -f "$CFG/lo-guard.sh.new" "$CFG/lo-guard.sh"
echo "✔ hooks: same-repo pull requests (not Dependabot's) and main only; caches cleared around each job"
"$CFG/lo-guard.sh" || { echo "✘ couldn't add the firewall rule (iptables owner match): runners not started"; exit 1; }
echo "✔ firewall: the CI users can't reach this PC's own services (ports 1-32767)"

# the Dependabot runners' hook and their wipe, outside anything a job can edit
install -d -o root -g $DEP_GROUP -m 750 "$DEP_CFG"
install -d -o root -g root -m 700 "$DEP_CLEAN"
cat > "$DEP_CFG/job-started.sh.new" <<HOOKEOF
#!/usr/bin/env bash
# install-ci-runner.sh: runs before every job on the pc-ci-dep runners (ACTIONS_RUNNER_HOOK_JOB_STARTED)
set -euo pipefail
[[ "\${GITHUB_REPOSITORY:-}" == "$REPO_NAME" ]] || { echo "pc-ci-dep: refused repo '\${GITHUB_REPOSITORY:-?}'"; exit 1; }
case "\${GITHUB_WORKFLOW_REF:-}" in
  */.github/workflows/hermes-health.yml@*) echo "pc-ci-dep: hermes-health runs on the hermes-pc runner only"; exit 1 ;;
esac
[[ "\${GITHUB_EVENT_NAME:-}" == pull_request ]] || { echo "pc-ci-dep: only Dependabot's pull requests run here"; exit 1; }
/usr/bin/python3 - "\${GITHUB_EVENT_PATH:-/nonexistent}" <<'PY' || { echo "pc-ci-dep: only Dependabot's pull requests from this repo run here"; exit 1; }
import json, sys
pr = json.load(open(sys.argv[1]))["pull_request"]
same = (pr["head"]["repo"] or {}).get("full_name") == pr["base"]["repo"]["full_name"]
sys.exit(0 if same and (pr.get("user") or {}).get("login") == "dependabot[bot]" else 1)
PY
HOOKEOF
chown root:$DEP_GROUP "$DEP_CFG/job-started.sh.new"; chmod 750 "$DEP_CFG/job-started.sh.new"
mv -f "$DEP_CFG/job-started.sh.new" "$DEP_CFG/job-started.sh"
cat > "$DEP_CFG/reset.sh.new" <<RESETEOF
#!/usr/bin/env bash
# install-ci-runner.sh: runs as root before each start of a pc-ci-dep runner (ExecStartPre=+).
# Every start gets an empty home and the runner from its clean copy: the last job left nothing behind.
set -euo pipefail
i="\${1:?runner number}"; [[ "\$i" =~ ^[0-9]+\$ ]] || exit 1
u="$DEP_GROUP-\$i" h="/home/$DEP_GROUP-\$i" c="$DEP_CLEAN/runner-\$i"
[[ -f "\$c/.runner" ]] || { echo "pc-ci-dep: runner \$i isn't registered (run install-ci-runner.sh)"; exit 1; }
[[ -d "\$h" ]] || exit 1
pkill -KILL -u "\$u" 2>/dev/null || true
/usr/bin/find "\$h" -mindepth 1 -maxdepth 1 -exec /bin/rm -rf --one-file-system {} +
cp -a "\$c" "\$h/runner"
chown -R "\$u:$DEP_GROUP" "\$h"; chmod 700 "\$h"
RESETEOF
chown root:root "$DEP_CFG/reset.sh.new"; chmod 700 "$DEP_CFG/reset.sh.new"
mv -f "$DEP_CFG/reset.sh.new" "$DEP_CFG/reset.sh"
echo "✔ Dependabot runners: their hook takes only Dependabot's same-repo PRs; home wiped before each job"

# 4) the services: one template, sandboxed, no LAN
write_unit() {
  # WSL often links /etc/resolv.conf to /mnt/wsl/resolv.conf: with /mnt hidden the runner can't
  # resolve github.com, so keep just that file visible, and let DNS through the LAN block
  local dns keep="" allow=""
  dns=$(readlink -f /etc/resolv.conf || true)
  [[ $dns == /mnt/* ]] && keep="BindReadOnlyPaths=-$dns"
  allow=$(awk '/^nameserver/ {print $2}' /etc/resolv.conf | tr '\n' ' ')
  # pc-ci: long-lived runners
  sandboxed_unit "$UNIT" "GitHub Actions runner %i for the repo's checks (hermes/ci/install-ci-runner.sh)" "\
User=$RUSER
WorkingDirectory=$RHOME/runner-%i
ExecStart=$RHOME/runner-%i/run.sh
Environment=ACTIONS_RUNNER_HOOK_JOB_STARTED=$CFG/job-started.sh
Environment=ACTIONS_RUNNER_HOOK_JOB_COMPLETED=$CFG/job-completed.sh
# its own home (uv, pip and tool caches), cleared around every job
Environment=HOME=$RHOME/runner-%i/home
ExecStartPre=+/usr/bin/install -d -o $RUSER -g $RUSER -m 700 $RHOME/runner-%i/home
# no reaching this PC's own services: the runner doesn't start without the rule
ExecStartPre=+$CFG/lo-guard.sh
RestartSec=15
BindPaths=$RHOME"
  # pc-ci-dep: one job per start; home wiped and the runner copied back from its clean copy first
  sandboxed_unit "$DEP_UNIT" "GitHub Actions runner %i for Dependabot's PRs, one job per start (hermes/ci/install-ci-runner.sh)" "\
User=$DEP_GROUP-%i
Group=$DEP_GROUP
WorkingDirectory=/home/$DEP_GROUP-%i
ExecStartPre=+$DEP_CFG/reset.sh %i
ExecStartPre=+$CFG/lo-guard.sh
# the listener itself, not run.sh: run.sh would restart it in place after an error, skipping the wipe
ExecStart=/home/$DEP_GROUP-%i/runner/bin/Runner.Listener run --once
Environment=ACTIONS_RUNNER_HOOK_JOB_STARTED=$DEP_CFG/job-started.sh
Environment=HOME=/home/$DEP_GROUP-%i
RestartSec=3
BindPaths=/home/$DEP_GROUP-%i"
  systemctl daemon-reload
}
sandboxed_unit() {   # sandboxed_unit NAME DESCRIPTION SERVICE-LINES
  cat > "/etc/systemd/system/$1@.service" <<UNITEOF
[Unit]
Description=$2
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
$3
Environment=DOTNET_SYSTEM_GLOBALIZATION_INVARIANT=1
Restart=always
Nice=10
IOSchedulingClass=idle
NoNewPrivileges=yes
MemoryMax=2G
TasksMax=1024
UMask=0077
ProtectSystem=strict
ProtectHome=tmpfs
# WSL mounts the Windows drives under /mnt (C: as /mnt/c): hide them all
TemporaryFileSystem=/mnt:ro
$keep
# no LAN: minikube (192.168.49.x), Windows and its Ollama (172.x), the Pi and the router (10.x)
IPAddressDeny=10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 169.254.0.0/16 100.64.0.0/10
IPAddressAllow=$allow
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
}

if [[ $MODE == refresh ]]; then
  [[ -n "$(dirs)" ]] || { echo "✘ not installed yet: run without --refresh"; exit 1; }
  write_unit
  for d in $(dirs); do systemctl restart "$UNIT@${d##*-}.service"; done
  for c in $(dep_dirs); do systemctl restart "$DEP_UNIT@${c##*-}.service"; done
  (( PAD )) || [[ -n "$(dep_dirs)" ]] || echo "⚠ no Dependabot runners yet: run it without --refresh (it asks for a token) so Dependabot's PRs get checks"
  sleep 3; systemctl --no-pager --plain list-units "$UNIT@*" "$DEP_UNIT@*" | grep -E 'running|failed' || true
  exit 0
fi

# 5) the runner itself (latest release, checksum checked), once per runner directory
fetch_checked actions/runner "actions-runner-linux-$ARCH-[0-9.]+\\.tar\\.gz" "$TMP/runner.tgz"
mkdir "$TMP/r" && tar xzf "$TMP/runner.tgz" -C "$TMP/r"
runner_deps "$TMP/r"   # its .NET libraries (os.sh: installdependencies.sh only knows apt/dnf/yum/zypper)
write_unit
if (( REREG )); then
  # GitHub drops a runner that's been offline 14 days; its copy here still thinks it's registered and
  # keeps failing. Forget the local registrations, so the loops below register every runner again
  for d in $(dirs); do
    systemctl stop "$UNIT@${d##*-}.service" 2>/dev/null || true
    rm -f "$d/.runner" "$d/.credentials" "$d/.credentials_rsaparams"
  done
  for c in $(dep_dirs); do
    systemctl stop "$DEP_UNIT@${c##*-}.service" 2>/dev/null || true
    rm -rf "$c"
  done
  echo "✔ local registrations forgotten: registering them again as $LABEL-$HOST_TAG-N"
fi
T=""
for i in $(seq 1 "$COUNT"); do
  d=$RHOME/runner-$i
  if [[ ! -x $d/run.sh ]]; then rm -rf "$d"; cp -a "$TMP/r" "$d"; chown -R $RUSER: "$d"; fi
  if [[ ! -f $d/.runner ]]; then
    [[ -n "$T" ]] || T=$(token)
    as_runner "$d" ./config.sh --unattended --url "$REPO_URL" --token "$T" --name "$LABEL-$HOST_TAG-$i" --labels $LABEL --replace
  fi
  systemctl enable --now "$UNIT@$i.service" >/dev/null 2>&1
done
# the Dependabot runners: registered once in a scratch copy, which then becomes the clean root-owned
# copy every start begins from. --disableupdate: an update would be wiped at the next start anyway
for i in $(seq 1 "$DEP_COUNT"); do
  u="$DEP_GROUP-$i" c="$DEP_CLEAN/runner-$i"
  if [[ ! -f $c/.runner ]]; then
    systemctl stop "$DEP_UNIT@$i.service" 2>/dev/null || true
    rm -rf "/home/$u/runner" "$c"; cp -a "$TMP/r" "/home/$u/runner"; chown -R "$u:$DEP_GROUP" "/home/$u/runner"
    [[ -n "$T" ]] || T=$(token)
    as_user "$u" "/home/$u/runner" ./config.sh --unattended --url "$REPO_URL" --token "$T" \
      --name "pc-ci-dep-$HOST_TAG-$i" --labels $DEP_LABEL --replace --disableupdate
    cp -a "/home/$u/runner" "$c"; chown -R root:root "$c"; chmod 700 "$c"
  fi
  systemctl enable "$DEP_UNIT@$i.service" >/dev/null 2>&1
  systemctl restart "$DEP_UNIT@$i.service"
done
sleep 3
for i in $(seq 1 "$COUNT"); do
  systemctl is-active --quiet "$UNIT@$i.service" && echo "✔ runner $LABEL-$HOST_TAG-$i is running" \
    || echo "✘ runner $i isn't running: journalctl -u $UNIT@$i"
done
for i in $(seq 1 "$DEP_COUNT"); do
  systemctl is-active --quiet "$DEP_UNIT@$i.service" && echo "✔ Dependabot runner pc-ci-dep-$HOST_TAG-$i is running" \
    || echo "✘ Dependabot runner $i isn't running: journalctl -u $DEP_UNIT@$i"
done

# 6) the sandbox does what it says
if sudo -u $RUSER curl -fsS -m 10 -o /dev/null https://api.github.com/zen 2>/dev/null; then echo "✔ $RUSER reaches GitHub"; fi
echo "  LAN block on runner 1: $(systemctl show -p IPAddressDeny --value "$UNIT@1.service")"
if (( PAD )); then
  echo "  They show under GitHub → Settings → Actions → Runners with the label $LABEL. Within 10 minutes the"
  echo "  CI switch on the Pi (scripts/ci_switch.py) sees them online and moves the scripts check here."
else
  echo "  They show under GitHub → Settings → Actions → Runners with the labels $LABEL and $DEP_LABEL."
fi
if (( IS_WSL )); then
  echo "  They run only while WSL does. Keep WSL up (once, Administrator PowerShell on Windows, repo folder):"
  echo "    powershell -ExecutionPolicy Bypass -File hermes\\wsl\\keep-wsl-running.ps1"
else
  echo "  They start at boot with $(os_name), no sign-in needed; Windows' WSL has runners of its own, with the"
  echo "  same labels. Booted into the other OS for over 14 days? GitHub drops them: run this again with"
  echo "  --reregister (asks for a new token)."
fi
